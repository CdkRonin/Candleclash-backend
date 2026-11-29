"""
Motor de Batalla — CandleClash
TODA la lógica ocurre en el servidor. El cliente solo recibe el log de resultado.
Los atributos son calculados aquí con los multiplicadores del oráculo en tiempo real.
"""

import logging
import random
from datetime import datetime
from models.gladiator import Gladiator
from services.oracle_service import OracleService
from services.energy_service import refresh_energy, compute_energy
from services.tick_service import (
    ensure_tick_split,
    rollback_farm_win,
    today_str,
    try_credit_farm_win,
)
from services.economy_v2 import farm_state_for_user
from config import ability_for_race
from database import get_db

logger = logging.getLogger(__name__)


class NoEnergyError(ValueError):
    """Sin energía para pelear (el router lo traduce a 403)."""


MAX_ROUNDS = 25
XP_WIN  = 40
XP_LOSE = 20


def battle_rewards(winner: str) -> dict:
    """Recompensas de una batalla según el resultado.

    Victoria: +25 trofeos. Derrota: -10. Empate: 0 trofeos y no cuenta
    como derrota (antes el empate se trataba como derrota: -10 trofeos
    y una derrota en el historial)."""
    if winner == "p1":
        return {"tick": random.randint(8, 30), "xp": XP_WIN,
                "trophies": 25, "wins": 1, "losses": 0}
    if winner == "draw":
        return {"tick": 3, "xp": XP_LOSE,
                "trophies": 0, "wins": 0, "losses": 0}
    return {"tick": 3, "xp": XP_LOSE,
            "trophies": -10, "wins": 0, "losses": 1}

RARITY_ORDER = ["Cobre", "Bronce", "Plata", "Oro", "Diamante", "Legendario"]


def _opp_rarity_pool(player_rarity: str) -> list:
    """Rarezas posibles del rival: hasta la del jugador y como mucho dos
    escalones por debajo, ponderadas hacia abajo. Con el pool viejo
    (máx. Plata) un Legendario Lv42 (~12000 HP) se enfrentaba a rivales
    de ~3800 HP: el rival no puede ser mucho más débil que el jugador."""
    idx = RARITY_ORDER.index(player_rarity) if player_rarity in RARITY_ORDER else 0
    pool = RARITY_ORDER[max(0, idx - 2):idx + 1]
    return pool + pool[:-1] if len(pool) > 1 else pool


def _vel_recup_reduction(stats: dict) -> int:
    """vel_recup (LTC, Nv50): la habilidad se recarga más rápido.
    Cada 75 puntos quitan 1 ronda de enfriamiento, con tope de 2."""
    return min(2, stats.get("vel_recup", 0) // 75)


def _crit_mult(stats: dict) -> float:
    """critico (LINK, Nv30): los críticos pegan más fuerte. Con
    critico 10 (base) el multiplicador es el de siempre, ×2.1; crece
    0.01 por punto extra, con tope ×3.0."""
    return min(3.0, 2.1 + max(0, stats.get("critico", 0) - 10) / 100)


def _first_attacker(p1: dict, p2: dict) -> tuple:
    """Quién ataca primero en la ronda: mayor vel_ataque; en empate,
    mayor prioridad (XRP, Nv20); en empate total, sorteo (antes el
    jugador p1 siempre: por debajo de Nv20 ambos stats valen 0 y el
    jugador pegaba primero en TODAS las rondas — arreglo auditoría
    run-2, first-strike-below-level-20)."""
    if p1["stats"]["vel_ataque"] != p2["stats"]["vel_ataque"]:
        return (p1, p2) if p1["stats"]["vel_ataque"] > p2["stats"]["vel_ataque"] else (p2, p1)
    if p1["stats"].get("prioridad", 0) != p2["stats"].get("prioridad", 0):
        return (p1, p2) if p1["stats"]["prioridad"] > p2["stats"]["prioridad"] else (p2, p1)
    return (p1, p2) if random.random() < 0.5 else (p2, p1)


def _fighter_state(stats: dict, is_p1: bool) -> dict:
    """Estado de un luchador en la batalla: stats, habilidad de su raza
    (config.RACE_ABILITIES) y enfriamiento. El enfriamiento empieza en 0,
    así que la habilidad se dispara en el primer ataque de la ronda 1."""
    ability = ability_for_race(stats.get("race", "Humano"))
    return {
        "stats": stats,
        "is_p1": is_p1,
        "cd": 0,
        # Enfriamiento efectivo: vel_recup (Nv50) lo acorta.
        "cd_max": max(1, ability["cooldown"] - _vel_recup_reduction(stats)),
        "block_next": False,   # la habilidad de bloqueo protege del próximo ataque
        "reduce_next": False,  # la habilidad de reducción amortigua el próximo ataque
        "ability": ability,
        "max_hp": stats["vida"],
        "strikes": 0,  # golpes dados: cada 3º lleva daño mágico
    }


def simulate_battle(attacker: dict, defender: dict) -> tuple[dict, list]:
    """
    Simula una batalla completa entre dos gladiadores (stats ya computados).
    Retorna (resultado_dict, log_de_rondas).

    Habilidades (una por raza, ver config.RACE_ABILITIES): se disparan
    automáticamente en el primer ataque de la ronda en que el
    enfriamiento está listo (rondas 1, 1+cooldown, 1+2*cooldown…).
    El efecto se aplica en el servidor y queda en el log con
    type "ability" (nombre de la habilidad, quién la usó y su efecto).
    La batalla sigue siendo automática: el jugador no decide nada.

    Stats por nivel (config.STAT_UNLOCK_LEVEL, 15 stats ↔ 15 criptos):
    cada stat se desbloquea a un nivel y solo entonces actúa en pelea:
    prioridad (Nv20) desempata quién pega primero; critico (Nv30) sube
    el multiplicador de crítico; atq_magico/def_magica (Nv35) añaden
    daño mágico cada 3er golpe; bloqueo (Nv40) resta daño fijo por
    golpe; recuperacion (Nv45) regenera vida cada ronda; vel_recup
    (Nv50) acorta el enfriamiento de la habilidad. La cura de habilidad
    no se gasta con la vida llena: se guarda para cuando haya daño.

    Cada entrada del log lleva "side" ("p1" o "p2", el bando del
    atacante): el frontend NO puede deducir el bando por la raza,
    porque el rival puede ser de la misma raza que el jugador y
    entonces todos los golpes parecían del jugador, la barra del rival
    bajaba el doble de rápido y seguía recibiendo golpes tras morir.
    """
    p1 = _fighter_state(attacker, True)
    p2 = _fighter_state(defender, False)
    p1_hp = attacker["vida"]
    p2_hp = defender["vida"]
    log = []

    def regen(st, hp):
        """Regeneración (DOGE, Nv45): el luchador recupera vida al
        empezar la ronda. Solo se registra si cura algo (en ronda 1,
        con la vida llena, no hay nada que curar)."""
        amount = int(st["stats"].get("recuperacion", 0) * 0.30)
        healed = min(amount, st["max_hp"] - hp) if amount > 0 else 0
        if healed > 0:
            log.append({"round": battle_round[0], "type": "regen",
                        "attacker": st["stats"]["race"],
                        "side": "p1" if st["is_p1"] else "p2",
                        "healed": healed})
        return hp + healed

    def ability_entry(rnd, att, ability, **extra):
        entry = {
            "round": rnd,
            "type": "ability",
            "attacker": att["stats"]["race"],
            "side": "p1" if att["is_p1"] else "p2",
            "ability": ability["nombre"],
            "ability_id": ability["id"],
            "effect": ability["kind"],
            "value": ability["value"],
        }
        entry.update(extra)
        log.append(entry)

    def attack(att, dfn, hp_att, hp_dfn, allow_ability=True):
        """Un ataque de `att` contra `dfn`. Devuelve (hp_att, hp_dfn).
        Si la habilidad es de ataque extra, ataca dos veces en la ronda
        (el segundo golpe no vuelve a disparar la habilidad)."""
        rnd = battle_round[0]
        force_crit = False
        dmg_mult = 1.0
        extra = False

        # Habilidad: se dispara al atacar, si el enfriamiento está listo.
        # La cura no se desperdicia con la vida llena: si no hay nada que
        # curar, no se gasta el uso y se dispara en el próximo ataque.
        if allow_ability and att["cd"] == 0:
            ability = att["ability"]
            kind = ability["kind"]
            cast = not (kind == "heal" and hp_att >= att["max_hp"])
            if cast:
                att["cd"] = att["cd_max"]
            if kind == "heal" and cast:
                amount = min(int(att["max_hp"] * ability["value"]),
                             att["max_hp"] - hp_att)
                hp_att = min(att["max_hp"], hp_att + amount)
                ability_entry(rnd, att, ability, healed=amount)
            elif kind == "block":
                att["block_next"] = True
                ability_entry(rnd, att, ability)
            elif kind == "reduce":
                att["reduce_next"] = True
                ability_entry(rnd, att, ability)
            elif kind == "crit":
                force_crit = True
                ability_entry(rnd, att, ability)
            elif kind == "damage_mult":
                dmg_mult = ability["value"]
                ability_entry(rnd, att, ability)
            elif kind == "extra_attack":
                extra = True
                ability_entry(rnd, att, ability)

        def strike(hp_att, hp_dfn, force_crit, dmg_mult):
            # El crítico es del atacante; el bloqueo y el reflejo son del defensor.
            crit = force_crit or random.random() < att["stats"].get("prob_critico", 0.15)
            # Bloqueo por habilidad: protege del próximo ataque, sin sorteo.
            if dfn["block_next"]:
                dfn["block_next"] = False
                log.append({"round": rnd, "type": "block",
                            "attacker": att["stats"]["race"],
                            "side": "p1" if att["is_p1"] else "p2",
                            "defender": dfn["stats"]["race"]})
                return hp_att, hp_dfn
            block = random.random() < dfn["stats"].get("prob_bloqueo", 0.10)
            reflect = random.random() < dfn["stats"].get("prob_reflejo", 0.08)

            if block:
                log.append({"round": rnd, "type": "block",
                            "attacker": att["stats"]["race"],
                            "side": "p1" if att["is_p1"] else "p2",
                            "defender": dfn["stats"]["race"]})
                return hp_att, hp_dfn  # Sin daño

            # Daño físico: ataque menos defensa, y bloqueo (XAU, Nv40)
            # resta una cantidad fija por golpe.
            dmg = max(5, int(
                att["stats"]["atq_fisico"] * (0.80 + random.random() * 0.45)
                - dfn["stats"]["defensa"] * 0.55
                - dfn["stats"].get("bloqueo", 0) * 0.30
            ))
            if crit:
                dmg = int(dmg * _crit_mult(att["stats"]))
            # Daño mágico (AVAX/TRX, Nv35): cada 3er golpe del atacante
            # suma un extra mágico (atq_magico menos def_magica).
            magic = 0
            att["strikes"] += 1
            if att["strikes"] % 3 == 0 and att["stats"].get("atq_magico", 0) > 0:
                magic = max(0, int(
                    att["stats"]["atq_magico"]
                    - dfn["stats"].get("def_magica", 0) * 0.55
                ))
                dmg += magic
            if dmg_mult != 1.0:
                dmg = int(dmg * dmg_mult)
            # Reducción por habilidad: el ataque hace (1 − value) de daño.
            if dfn["reduce_next"]:
                dfn["reduce_next"] = False
                dmg = max(1, int(dmg * (1 - dfn["ability"]["value"])))

            # Reflejo: el defensor devuelve parte del daño
            reflected = int(dmg * dfn["stats"].get("reflejo", 0) / 100) if reflect else 0

            hp_dfn = max(0, hp_dfn - dmg)
            hp_att = max(0, hp_att - reflected)

            entry = {
                "round":     rnd,
                "type":      "crit" if crit else "reflect" if reflect else "normal",
                "attacker":  att["stats"]["race"],
                "side":      "p1" if att["is_p1"] else "p2",
                "defender":  dfn["stats"]["race"],
                "damage":    dmg,
                "reflected": reflected,
                "crit":      crit,
            }
            if magic:
                entry["magic"] = magic
            log.append(entry)
            return hp_att, hp_dfn

        hp_att, hp_dfn = strike(hp_att, hp_dfn, force_crit, dmg_mult)
        if extra and hp_att > 0 and hp_dfn > 0:
            # Segundo golpe: sin habilidad y sin crítico forzado.
            # El atacante tiene que seguir vivo: el primer golpe
            # puede matarlo por reflejo (arreglo auditoría run-2).
            hp_att, hp_dfn = strike(hp_att, hp_dfn, False, 1.0)
        return hp_att, hp_dfn

    battle_round = [1]
    for rnd in range(1, MAX_ROUNDS + 1):
        battle_round[0] = rnd
        # El enfriamiento baja 1 por ronda (después de la ronda 1, en la
        # que ya se disparó si estaba listo).
        for st in (p1, p2):
            if st["cd"] > 0:
                st["cd"] -= 1
        # Regeneración (DOGE, Nv45) al empezar la ronda.
        p1_hp = regen(p1, p1_hp)
        p2_hp = regen(p2, p2_hp)
        # Orden de ataque: mayor vel_ataque va primero; en empate decide
        # prioridad (XRP, Nv20) y si también empata, el jugador (p1).
        first, second = _first_attacker(p1, p2)
        first_is_p1 = first is p1

        # Primer atacante
        if first_is_p1:
            p1_hp, p2_hp = attack(p1, p2, p1_hp, p2_hp)
        else:
            p2_hp, p1_hp = attack(p2, p1, p2_hp, p1_hp)

        if p1_hp <= 0 or p2_hp <= 0:
            break

        # Segundo atacante
        if first_is_p1:
            p2_hp, p1_hp = attack(p2, p1, p2_hp, p1_hp)
        else:
            p1_hp, p2_hp = attack(p1, p2, p1_hp, p2_hp)

        if p1_hp <= 0 or p2_hp <= 0:
            break

    winner = "p1" if p1_hp > p2_hp else "p2" if p2_hp > p1_hp else "draw"
    return {
        "winner":   winner,
        "p1_hp_left": p1_hp,
        "p2_hp_left": p2_hp,
        "rounds":   max((r["round"] for r in log), default=0),
    }, log


def _opponent_power(stats: dict) -> float:
    """Poder estimado de un gladiador para calibrar al rival:
    vida × ataque físico (antes solo se miraba la vida y el ataque
    del rival variaba 0.65–1.18x — arreglo auditoría run-2, LOW
    opponent-calibration-vida-only)."""
    return max(1.0, float(stats["vida"]) * max(1.0, float(stats["atq_fisico"])))


def generate_opponent(p1_gladiator, p1_stats, oracle_mults):
    """Genera un oponente de poder SIMILAR al jugador: nivel ±5, rareza
    del pool habitual, renacimientos iguales a los del jugador y
    poder (vida × ataque) dentro del ±30% si se puede. Lo usan la
    batalla automática y el duelo táctico. Antes este bucle vivía
    dentro de run_battle; al extraerlo tal cual, la batalla
    automática no cambia (la cubren los E2E).

    Renacimientos (arreglo auditoría run-2, HIGH): el rival hereda
    los renacimientos del jugador; antes siempre era 0 y un jugador
    con 5 renacimientos (×3.5) ganaba ~99% de las batallas de farmeo.
    Razas (LOW opponent-calibration): el pool ya no es solo 5 razas
    de daño — las 15 razas pueden salir, así el rival también puede
    curar, bloquear o pegar dos veces."""
    from config import RACE_MODIFIERS
    p1_power = _opponent_power(p1_stats)
    opp = None
    p2_stats = None
    best_gap = None
    for _ in range(40):
        cand = Gladiator(
            token_id="npc",
            owner_wallet="system",
            race=random.choice(list(RACE_MODIFIERS.keys())),
            lineage=random.choice(list(oracle_mults.keys())),
            rarity=random.choice(_opp_rarity_pool(p1_gladiator.rarity)),
            level=max(1, min(50, p1_gladiator.level + random.randint(-5, 5))),
            rebirths=p1_gladiator.rebirths,
        )
        cand_stats = cand.compute_stats(oracle_mults)
        gap = abs(_opponent_power(cand_stats) - p1_power) / max(1.0, p1_power)
        if best_gap is None or gap < best_gap:
            opp, p2_stats, best_gap = cand, cand_stats, gap
        if 0.70 <= _opponent_power(cand_stats) / max(1.0, p1_power) <= 1.30:
            opp, p2_stats = cand, cand_stats
            break
    return opp, p2_stats


async def run_battle(player_wallet: str, gladiator_id: str) -> dict:
    """
    Endpoint principal de batalla:
    1. Carga el gladiador del jugador
    2. Genera un oponente automático calibrado
    3. Calcula stats con el oráculo
    4. Simula la batalla EN MEMORIA (sin escribir nada)
    5. Acredita el farmeo (solo si ganó y queda tope hoy: 1 $TICK
       con candado, atómico con chequeo de tope) y aplica en UNA
       sola actualización atómica: −1 energía + trofeos. Si la
       energía falla tras el crédito, el farmeo se deshace.
    6. Actualiza el XP del gladiador (releyendo sus valores justo antes).
    7. Guarda el documento de batalla; si ESO falla, solo queda en el
       log: el usuario ya tiene su energía descontada y sus recompensas.

    Antes la energía se descontaba en el router ANTES de simular: si
    algo fallaba después, el usuario perdía energía sin resultado.
    """
    db = get_db()
    oracle_mults = OracleService.get_cached_multipliers()

    # Cargar gladiador del jugador. Un NFT en venta no pelea: el
    # anuncio congela su nivel/stats (arreglo auditoría run-2, M17:
    # si peleara listado, el comprador pagaría por un NFT distinto
    # al anunciado).
    nft_doc = await db.gladiators.find_one({
        "token_id": gladiator_id,
        "owner_wallet": player_wallet.lower(),
        "is_burned": False,
    })
    if not nft_doc:
        raise ValueError("Gladiador no encontrado o no te pertenece")
    if nft_doc.get("is_listed"):
        raise ValueError(
            "El gladiador está en venta: retíralo del mercado para pelear")

    p1_gladiator = Gladiator(**nft_doc)
    p1_stats = p1_gladiator.compute_stats(oracle_mults)

    # Generar oponente de poder SIMILAR al jugador (ver generate_opponent:
    # nivel ±5, rareza del pool habitual, vida dentro del ±30% si se puede).
    opp, p2_stats = generate_opponent(p1_gladiator, p1_stats, oracle_mults)
    opp_lineage = opp.lineage
    opp_rarity = opp.rarity
    opp_level = opp.level

    # Simular (en memoria: no se ha escrito nada todavía)
    result, log = simulate_battle(p1_stats, p2_stats)
    player_won = result["winner"] == "p1"

    # Recompensas (ver battle_rewards: el empate no quita trofeos
    # ni cuenta como derrota). El $TICK ya NO sale de battle_rewards:
    # economía v2 (2026-11-28): la victoria da 1 $TICK CON CANDADO
    # solo por las primeras N victorias del día según la mejor caja
    # del usuario (ver try_credit_farm_win); derrota 0, empate 0.
    # El XP y los trofeos siguen siendo los de battle_rewards.
    rewards = battle_rewards(result["winner"])
    tick_reward = 0
    xp_gained = rewards["xp"]
    trophy_delta = rewards["trophies"]

    # Energía regenerada hasta ahora (lectura con persistencia, como
    # siempre: la regeneración se calcula al leer, sin jobs).
    energy_state = await refresh_energy(db, player_wallet)
    if energy_state["energy"] < 1:
        raise NoEnergyError(
            f"Sin energía. Próxima energía en "
            f"{energy_state['minutes_to_next']} min."
        )

    # Farmeo diario (economía v2): solo las victorias farmean, y
    # solo hasta el tope de hoy. El crédito es atómico con chequeo
    # de tope (try_credit_farm_win): si dos batallas simultáneas
    # ganan a la vez, solo una se lleva el último $TICK del tope.
    farm_cap_today = 0
    farm_earned_today = 0
    farm_credited = False
    if player_won:
        await ensure_tick_split(db, player_wallet)
        user_doc = await db.users.find_one(
            {"wallet_address": player_wallet.lower()})
        glad_count = await db.gladiators.count_documents(
            {"owner_wallet": player_wallet.lower(), "is_burned": False})
        farm = farm_state_for_user(user_doc or {}, today_str(), glad_count)
        farm_cap_today = farm["farm_cap_today"]
        farm_earned_today = farm["farm_earned_today"]
        farm_credited, farm_earned_today = await try_credit_farm_win(
            db, player_wallet.lower(), farm_cap_today)
        tick_reward = 1 if farm_credited else 0
    farm_remaining_today = max(0, farm_cap_today - farm_earned_today)

    # UNA sola actualización atómica: energía + trofeos juntos. El
    # $TICK ya se acreditó aparte (try_credit_farm_win): NO se suma
    # aquí o se pagaría dos veces.
    applied = await db.users.update_one(
        {"wallet_address": player_wallet.lower(), "energy": {"$gte": 1}},
        {"$inc": {
            "energy": -1,
            "trophies":     trophy_delta,
            "wins":         rewards["wins"],
            "losses":       rewards["losses"],
        }},
    )
    if applied.modified_count == 0:
        # Otra batalla simultánea ganó la última energía: deshacer
        # el crédito de farmeo (si lo hubo) para no gastar el tope
        # en una batalla que no ocurrió.
        if farm_credited:
            await rollback_farm_win(db, player_wallet.lower())
        state = await refresh_energy(db, player_wallet)
        raise NoEnergyError(
            f"Sin energía. Próxima energía en {state['minutes_to_next']} min."
        )
    # Piso de trofeos: nunca por debajo de 0. Va en una segunda
    # actualización porque $inc y $max no pueden tocar el mismo campo
    # en una sola (MongoDB lo rechaza con "conflict at 'trophies'",
    # verificado en local el 2026-11-26).
    await db.users.update_one(
        {"wallet_address": player_wallet.lower()},
        {"$max": {"trophies": 0}},
    )
    # Energía restante y minutos con la energía YA descontada (igual
    # que hacía consume_energy: con energía llena, la próxima en 30 min).
    post_state = compute_energy({
        "energy": energy_state["energy"] - 1,
        "energy_updated_at": energy_state["energy_updated_at"],
    })

    # XP del gladiador: releer sus valores justo antes de escribir,
    # para no pisar una forja simultánea con valores viejos. Con
    # reintento (arreglo auditoría run-2, LOW run_battle: antes un
    # cambio concurrente perdía el XP en silencio y la respuesta
    # igual decía xp_gained; ahora se reintenta 3 veces y, si no se
    # aplica, la respuesta dice xp_gained 0 — nunca un XP falso).
    fresh = await db.gladiators.find_one({
        "token_id": gladiator_id,
        "owner_wallet": player_wallet.lower(),
        "is_burned": False,
    })
    new_level = p1_gladiator.level
    new_xp = p1_gladiator.xp
    xp_applied = False
    if fresh:
        from services.economy_v2 import add_xp
        for _attempt in range(3):
            new_level, new_xp = add_xp(fresh["level"], fresh["xp"], xp_gained)
            xp_res = await db.gladiators.update_one(
                {"token_id": gladiator_id,
                 "owner_wallet": player_wallet.lower(),
                 "is_burned": False,
                 "level": fresh["level"], "xp": fresh["xp"]},
                {"$set": {"xp": new_xp, "level": new_level,
                          "updated_at": datetime.utcnow()}},
            )
            if xp_res.modified_count == 1:
                xp_applied = True
                break
            fresh = await db.gladiators.find_one({
                "token_id": gladiator_id,
                "owner_wallet": player_wallet.lower(),
                "is_burned": False,
            })
            if not fresh:
                break
        if not xp_applied:
            logger.warning(
                "batalla: no se pudo aplicar el XP al gladiador %s "
                "tras 3 intentos (cambio concurrente); se devuelve "
                "xp_gained 0", gladiator_id,
            )
            xp_gained = 0
            new_level = fresh["level"] if fresh else p1_gladiator.level
            new_xp = fresh["xp"] if fresh else p1_gladiator.xp
    else:
        logger.warning(
            "batalla: gladiador %s desapareció tras la pelea; "
            "recompensas ya acreditadas", gladiator_id
        )
        xp_gained = 0

    # Guardar batalla: si falla, solo queda en el log; el usuario ya
    # tiene su resultado y sus recompensas. Con reintento (arreglo
    # auditoría run-2, LOW run_battle: sin el documento la victoria
    # no contaba para la misión diaria ni aparecía en el historial).
    battle_doc = {
        "player_wallet":   player_wallet.lower(),
        "gladiator_id":    gladiator_id,
        "opponent_race":   opp.race,
        "opponent_lineage": opp_lineage,
        "opponent_rarity": opp_rarity,
        "result":          result,
        "log":             log,
        "tick_reward":     tick_reward,
        "tick_locked_earned": tick_reward,
        "farm_cap_today":  farm_cap_today,
        "farm_earned_today": farm_earned_today,
        "xp_gained":       xp_gained,
        "level_after":     new_level,
        "timestamp":       datetime.utcnow(),
    }
    saved = False
    last_err = None
    for _ in range(3):
        try:
            await db.battles.insert_one(battle_doc)
            saved = True
            break
        except Exception as e:
            last_err = e
    if not saved:
        logger.error("batalla: no se pudo guardar el documento tras "
                     "3 intentos: %s", last_err)

    logger.info(
        "batalla wallet=%s gladiador=%s resultado=%s tick=+%d xp=+%d",
        player_wallet.lower(), gladiator_id, result["winner"],
        tick_reward, xp_gained,
    )
    return {
        "result":       result["winner"],
        "rounds":       result["rounds"],
        "tick_reward":  tick_reward,
        "tick_locked_earned": tick_reward,
        "farm_cap_today": farm_cap_today,
        "farm_earned_today": farm_earned_today,
        "farm_remaining_today": farm_remaining_today,
        "xp_gained":    xp_gained,
        "level_after":  new_level,
        "leveled_up":   new_level > p1_gladiator.level,
        "energy":       post_state["energy"],
        "energy_next_in_min": post_state["minutes_to_next"],
        "opponent": {
            "race":    opp.race,
            "lineage": opp.lineage,
            "rarity":  opp.rarity,
            "level":   opp.level,
            "vida":    p2_stats["vida"],
            "max_hp":  p2_stats["vida"],
            "atq":     p2_stats["atq_fisico"],
            "display_name": opp.display_name(),
            "ability": opp.ability_info(),
        },
        "log":          log,
    }
