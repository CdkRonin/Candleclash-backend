"""
Duelo táctico — CandleClash
Modo por turnos opcional: en cada ronda el jugador elige una acción
(Atacar, Habilidad o Defender) y el rival responde con una IA simple.
TODA la resolución ocurre en el servidor, como en la batalla automática:
el cliente solo envía la acción elegida y recibe el log de la ronda.

Acciones:
- attack: un golpe normal.
- ability: la habilidad de la raza. Las de daño (damage_mult, crit,
  extra_attack) pegan en esa misma ronda; las de cura, bloqueo y
  reducción no pegan (cuestan el ataque de la ronda).
- defend: te guardas; el próximo ataque que recibas hace la mitad
  de daño. Cuesta el ataque de la ronda.

La fórmula de daño es la misma que en services/battle_service.py
(simulate_battle): si cambia allí, hay que cambiarla aquí también.
El estado del duelo vive en Mongo (colección duels) para que sobreviva
a un reinicio del servidor; cada acto usa el número de ronda como
filtro optimista para que dos actos simultáneos no pisen el estado.
"""

import logging
import random
import uuid
from datetime import datetime

from models.gladiator import Gladiator
from services.battle_service import (
    MAX_ROUNDS,
    NoEnergyError,
    _crit_mult,
    _first_attacker,
    _vel_recup_reduction,
    battle_rewards,
    generate_opponent,
)
from services.energy_service import compute_energy, refresh_energy
from services.oracle_service import OracleService
from services.tick_service import (
    charge_tick, ensure_tick_split, refund_tick, today_str,
    try_credit_farm_win,
)
from services.economy_v2 import farm_state_for_user, squad_winner
from services.kill_switch import value_routes_enabled
from services.money import tick_to_usdt_cents
from services.treasury_service import record_safe
from services.coliseum_service import record_win
from config import ability_for_race, settings
from database import get_db

logger = logging.getLogger(__name__)

ACTIONS = ("attack", "ability", "defend")

# Comisión de la casa en duelos con entrada (economía v2, 2026-11-28):
# del bote conceptual de 20 $TICK (10 del jugador + 10 del rival del
# servidor), el ganador se lleva 18 y la casa 2 $TICK = 16 centavos
# (2 × 8 centavos por $TICK) a la tesorería. Solo hay bote si hay
# ganador: en empate se devuelve la entrada y la casa no cobra.
DUEL_HOUSE_TICK = settings.DUEL_ENTRY_TICK * 2 - settings.DUEL_WIN_PRIZE_TICK  # 2
DUEL_HOUSE_CENTS = tick_to_usdt_cents(DUEL_HOUSE_TICK)  # 16 centavos


def _fighter_state(stats: dict, is_p1: bool) -> dict:
    """Estado de un luchador en el duelo. Espejo de
    battle_service._fighter_state, más la vida actual, la guardia
    (Defender) y los golpes dados (la magia cae cada 3er golpe)."""
    ability = ability_for_race(stats.get("race", "Humano"))
    return {
        "stats": stats,
        "is_p1": is_p1,
        "hp": stats["vida"],
        "max_hp": stats["vida"],
        "cd": 0,
        "cd_max": max(1, ability["cooldown"] - _vel_recup_reduction(stats)),
        "block_next": False,
        "reduce_next": False,
        "guard": False,
        "ability": ability,
        "strikes": 0,
    }


def _public_fighter(st: dict) -> dict:
    """Lo que el cliente ve de un luchador (sin los stats completos)."""
    stats = st["stats"]
    return {
        "race": stats.get("race"),
        "lineage": stats.get("lineage"),
        "hp": st["hp"],
        "max_hp": st["max_hp"],
        "cd": st["cd"],
        "cd_max": st["cd_max"],
        "ability": {
            "id": st["ability"]["id"],
            "nombre": st["ability"]["nombre"],
            "descripcion": st["ability"]["descripcion"],
            "cooldown": st["ability"]["cooldown"],
        },
    }


def public_duel(duel: dict, round_log: list = None) -> dict:
    """Vista pública de un duelo (sin _id de Mongo ni stats internos).

    En duelos por escuadrón añade `squad` con los ids de ambos
    escuadrones, los bouts ganados, el índice del bout en curso y
    el resultado de cada bout jugado.
    """
    out = {
        "duel_id": duel["duel_id"],
        "status": duel["status"],
        "round": duel["round"],
        "winner": duel.get("winner"),
        "paid": duel.get("paid", False),
        "entry_tick": duel.get("entry_tick", 0),
        "prize_tick": duel.get("prize_tick", 0),
        "p1": _public_fighter(duel["p1"]),
        "p2": _public_fighter(duel["p2"]),
        "opponent": duel["opponent"],
        "round_log": round_log if round_log is not None else [],
    }
    squad = duel.get("squad")
    if squad:
        out["squad"] = {
            "player_ids": list(squad["player_ids"]),
            "rival_ids": list(squad["rival_ids"]),
            "player_bouts_won": squad["player_bouts_won"],
            "rival_bouts_won": squad["rival_bouts_won"],
            "bout_index": squad["bout_index"],
            "bouts": [
                {"player_id": b["player_id"],
                 "rival_id": b["rival_id"],
                 "result": b["result"]}
                for b in squad["bouts"]
            ],
        }
        out["gladiator_ids"] = list(squad["player_ids"])
    elif duel.get("gladiator_id"):
        out["gladiator_id"] = duel["gladiator_id"]
    if duel["status"] == "finished":
        out["rewards"] = duel.get("rewards")
    return out


def choose_rival_action(p2: dict) -> str:
    """IA simple del rival: usa la habilidad cuando está lista y conviene,
    se defiende con poca vida, y si no ataca."""
    ability = p2["ability"]
    hp_frac = p2["hp"] / max(1, p2["max_hp"])
    if p2["cd"] == 0:
        if ability["kind"] == "heal" and hp_frac < 0.7:
            return "ability"
        if ability["kind"] in ("damage_mult", "crit", "extra_attack"):
            return "ability" if random.random() < 0.5 else "attack"
        if ability["kind"] in ("block", "reduce"):
            return "ability" if random.random() < 0.4 else "attack"
    if hp_frac < 0.25 and random.random() < 0.3:
        return "defend"
    return "attack"


def _strike(att: dict, dfn: dict, rnd: int, log: list,
            force_crit: bool = False, dmg_mult: float = 1.0):
    """Un golpe de `att` contra `dfn`. Misma fórmula que el strike de
    simulate_battle en battle_service.py: crítico del atacante, bloqueo
    y reflejo del defensor, daño físico menos defensa y bloqueo (XAU),
    magia cada 3er golpe, reducción por habilidad y guardia (Defender,
    que deja el golpe a la mitad). Devuelve nada; actualiza hp en sitio
    y añade la entrada al log."""
    # Bloqueo por habilidad: protege del próximo ataque, sin sorteo.
    if dfn["block_next"]:
        dfn["block_next"] = False
        log.append({"round": rnd, "type": "block",
                    "attacker": att["stats"]["race"],
                    "side": "p1" if att["is_p1"] else "p2",
                    "defender": dfn["stats"]["race"]})
        return
    crit = force_crit or random.random() < att["stats"].get("prob_critico", 0.15)
    block = random.random() < dfn["stats"].get("prob_bloqueo", 0.10)
    reflect = random.random() < dfn["stats"].get("prob_reflejo", 0.08)
    if block:
        log.append({"round": rnd, "type": "block",
                    "attacker": att["stats"]["race"],
                    "side": "p1" if att["is_p1"] else "p2",
                    "defender": dfn["stats"]["race"]})
        return

    dmg = max(5, int(
        att["stats"]["atq_fisico"] * (0.80 + random.random() * 0.45)
        - dfn["stats"]["defensa"] * 0.55
        - dfn["stats"].get("bloqueo", 0) * 0.30
    ))
    if crit:
        dmg = int(dmg * _crit_mult(att["stats"]))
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
    if dfn["reduce_next"]:
        dfn["reduce_next"] = False
        dmg = max(1, int(dmg * (1 - dfn["ability"]["value"])))
    guarded = False
    if dfn["guard"]:
        dfn["guard"] = False
        guarded = True
        dmg = max(1, int(dmg * 0.5))

    reflected = int(dmg * dfn["stats"].get("reflejo", 0) / 100) if reflect else 0
    dfn["hp"] = max(0, dfn["hp"] - dmg)
    att["hp"] = max(0, att["hp"] - reflected)

    entry = {
        "round": rnd,
        "type": "crit" if crit else "reflect" if reflect else "normal",
        "attacker": att["stats"]["race"],
        "side": "p1" if att["is_p1"] else "p2",
        "defender": dfn["stats"]["race"],
        "damage": dmg,
        "reflected": reflected,
        "crit": crit,
    }
    if magic:
        entry["magic"] = magic
    if guarded:
        entry["guarded"] = True
    log.append(entry)


def _ability_entry(rnd: int, st: dict, log: list, **extra):
    ability = st["ability"]
    entry = {
        "round": rnd,
        "type": "ability",
        "attacker": st["stats"]["race"],
        "side": "p1" if st["is_p1"] else "p2",
        "ability": ability["nombre"],
        "ability_id": ability["id"],
        "effect": ability["kind"],
        "value": ability["value"],
    }
    entry.update(extra)
    log.append(entry)


def _do_action(actor: dict, target: dict, action: str, rnd: int, log: list):
    """Resuelve la acción de un luchador en la ronda. Las habilidades de
    daño pegan en esa misma ronda; las de cura, bloqueo y reducción no
    pegan. Defender pone la guardia y no pega. Lanza ValueError si la
    acción no se puede hacer (habilidad en enfriamiento o cura con la
    vida llena); en ese caso la ronda no se consume."""
    ability = actor["ability"]
    if action == "ability" and actor["cd"] > 0:
        raise ValueError(
            f"Habilidad en enfriamiento: lista en {actor['cd']} rondas.")
    if action == "ability" and ability["kind"] == "heal" \
            and actor["hp"] >= actor["max_hp"]:
        raise ValueError("No hay nada que curar: la vida está llena.")
    if action == "defend":
        actor["guard"] = True
        log.append({"round": rnd, "type": "defend",
                    "attacker": actor["stats"]["race"],
                    "side": "p1" if actor["is_p1"] else "p2"})
        return
    if action == "attack":
        _strike(actor, target, rnd, log)
        return
    # action == "ability"
    actor["cd"] = actor["cd_max"]
    kind = ability["kind"]
    if kind == "heal":
        amount = min(int(actor["max_hp"] * ability["value"]),
                     actor["max_hp"] - actor["hp"])
        actor["hp"] = min(actor["max_hp"], actor["hp"] + amount)
        _ability_entry(rnd, actor, log, healed=amount)
    elif kind == "block":
        actor["block_next"] = True
        _ability_entry(rnd, actor, log)
    elif kind == "reduce":
        actor["reduce_next"] = True
        _ability_entry(rnd, actor, log)
    elif kind == "crit":
        _ability_entry(rnd, actor, log)
        _strike(actor, target, rnd, log, force_crit=True)
    elif kind == "damage_mult":
        _ability_entry(rnd, actor, log)
        _strike(actor, target, rnd, log, dmg_mult=ability["value"])
    elif kind == "extra_attack":
        _ability_entry(rnd, actor, log)
        _strike(actor, target, rnd, log)
        if target["hp"] > 0:
            _strike(actor, target, rnd, log)
    else:
        raise ValueError(f"Habilidad desconocida: {kind}")


def _regen(st: dict, rnd: int, log: list):
    """Regeneración (DOGE, Nv45) al empezar la ronda, igual que en la
    batalla automática. Solo se registra si cura algo."""
    amount = int(st["stats"].get("recuperacion", 0) * 0.30)
    healed = min(amount, st["max_hp"] - st["hp"]) if amount > 0 else 0
    if healed > 0:
        log.append({"round": rnd, "type": "regen",
                    "attacker": st["stats"]["race"],
                    "side": "p1" if st["is_p1"] else "p2",
                    "healed": healed})
    st["hp"] += healed


def resolve_round(duel: dict, p1_action: str) -> list:
    """Resuelve una ronda del duelo y actualiza el documento en sitio.
    Devuelve el log de la ronda. No escribe en la base de datos."""
    if p1_action not in ACTIONS:
        raise ValueError(f"Acción inválida: {p1_action}")
    rnd = duel["round"]
    p1, p2 = duel["p1"], duel["p2"]
    log = []

    for st in (p1, p2):
        if st["cd"] > 0:
            st["cd"] -= 1
    _regen(p1, rnd, log)
    _regen(p2, rnd, log)

    p2_action = choose_rival_action(p2)
    first, second = _first_attacker(p1, p2)
    first_is_p1 = first is p1
    first_action = p1_action if first_is_p1 else p2_action
    second_action = p2_action if first_is_p1 else p1_action
    # La acción del jugador se valida antes de resolver nada: si no se
    # puede hacer, la ronda no se consume y no se toca el estado.
    _validate_action(p1, p1_action)

    _do_action(first, second, first_action, rnd, log)
    if p1["hp"] > 0 and p2["hp"] > 0:
        _do_action(second, first, second_action, rnd, log)

    duel["round_log"] = log
    duel["last_rival_action"] = p2_action
    if p1["hp"] <= 0 or p2["hp"] <= 0:
        duel["status"] = "finished"
        duel["winner"] = ("p1" if p1["hp"] > p2["hp"]
                          else "p2" if p2["hp"] > p1["hp"] else "draw")
    elif rnd >= MAX_ROUNDS:
        duel["status"] = "finished"
        duel["winner"] = ("p1" if p1["hp"] > p2["hp"]
                          else "p2" if p2["hp"] > p1["hp"] else "draw")
    else:
        duel["round"] = rnd + 1
    duel["log"].extend(log)
    duel["updated_at"] = datetime.utcnow()
    return log


def _validate_action(st: dict, action: str):
    """Valida la acción del jugador sin tocar el estado: la habilidad
    tiene que estar lista y la cura solo vale con la vida incompleta."""
    if action == "ability" and st["cd"] > 0:
        raise ValueError(
            f"Habilidad en enfriamiento: lista en {st['cd']} rondas.")
    if action == "ability" and st["ability"]["kind"] == "heal" \
            and st["hp"] >= st["max_hp"]:
        raise ValueError("No hay nada que curar: la vida está llena.")


def _opponent_view(opp: Gladiator, p2_stats: dict) -> dict:
    """Vista pública de un rival del servidor (misma forma que
    el campo `opponent` del duelo)."""
    return {
        "race": opp.race,
        "lineage": opp.lineage,
        "rarity": opp.rarity,
        "level": opp.level,
        "vida": p2_stats["vida"],
        "max_hp": p2_stats["vida"],
        "atq": p2_stats["atq_fisico"],
        "display_name": opp.display_name(),
        "ability": opp.ability_info(),
    }


async def _build_bout_fighters(db, player_token_id: str,
                               rival_snapshot: dict, oracle_mults: dict):
    """Estados de luchador para UN bout del escuadrón: el gladiador
    del jugador (releído de la BD) contra el rival guardado en el
    duelo (reconstruido desde su snapshot). Devuelve
    (p1_state, p2_state)."""
    nft_doc = await db.gladiators.find_one({
        "token_id": player_token_id,
        "is_burned": False,
    })
    if not nft_doc:
        raise ValueError("Gladiador del escuadrón no encontrado")
    p1_gladiator = Gladiator(**nft_doc)
    p1_stats = p1_gladiator.compute_stats(oracle_mults)
    rival = Gladiator(
        token_id="npc",
        owner_wallet="system",
        race=rival_snapshot["race"],
        lineage=rival_snapshot["lineage"],
        rarity=rival_snapshot["rarity"],
        level=rival_snapshot["level"],
    )
    p2_stats = rival.compute_stats(oracle_mults)
    return _fighter_state(p1_stats, True), _fighter_state(p2_stats, False)


async def _validate_squad(db, wallet: str, gladiator_ids: list) -> list:
    """Valida un escuadrón para duelo con entrada: exactamente 3
    token_ids distintos, del jugador, no quemados y nivel >= 10
    cada uno. Devuelve los docs. Lanza ValueError si no cumple."""
    if not gladiator_ids or len(gladiator_ids) != 3:
        raise ValueError(
            "El duelo con entrada necesita un escuadrón de 3 "
            "gladiadores (gladiator_ids)")
    if len(set(gladiator_ids)) != 3:
        raise ValueError("El escuadrón necesita 3 gladiadores distintos")
    docs = await db.gladiators.find({
        "token_id": {"$in": gladiator_ids},
        "owner_wallet": wallet.lower(),
        "is_burned": False,
    }).to_list(length=5)
    if len(docs) != 3:
        raise ValueError(
            "Uno o más gladiadores del escuadrón no existen o no te pertenecen")
    by_id = {d["token_id"]: d for d in docs}
    for tid in gladiator_ids:
        if by_id[tid].get("level", 1) < 10:
            raise ValueError(
                "Los 3 gladiadores del escuadrón deben ser nivel 10 o más")
    return [by_id[tid] for tid in gladiator_ids]


async def start_duel(player_wallet: str, gladiator_id: str = None,
                     paid: bool = False, gladiator_ids: list = None) -> dict:
    """Crea un duelo táctico: carga el gladiador, genera un oponente
    calibrado como en la batalla automática y cobra 1 energía al
    empezar (si no hay energía, no se crea nada).

    Duelo con entrada (paid=True, economía v2 2026-11-28): es por
    ESCUADRÓN — 3 gladiadores Nv 10+ (gladiator_ids), mejor de 3
    bouts 1v1 secuenciales reutilizando el motor táctico (gladiador
    i contra gladiador i, en orden; gana el escuadrón que gane 2
    bouts; si tras 3 bouts nadie tiene 2, empate y se devuelve la
    entrada). Cobra 10 $TICK al empezar (con candado primero,
    igual que la forja). Si no hay saldo, no se crea nada. Si la
    creación falla tras el cobro, la entrada se devuelve.
    Duelo de práctica (paid=False): sigue 1v1 como hoy en
    mecánica; la victoria paga 1 $TICK CON CANDADO igual que la
    automática, dentro del MISMO tope diario compartido (corrección
    2026-11-28: la práctica es la forma táctica del duelo 1v1
    gratis, no un modo aparte). Derrota 0, empate 0. Sigue dando
    XP + trofeos.
    """
    db = get_db()
    oracle_mults = OracleService.get_cached_multipliers()

    squad_docs = None
    if paid:
        if gladiator_ids:
            squad_docs = await _validate_squad(db, player_wallet, gladiator_ids)
        else:
            raise ValueError(
                "El duelo con entrada necesita un escuadrón de 3 "
                "gladiadores nivel 10+ (gladiator_ids)")
    else:
        if gladiator_ids:
            raise ValueError(
                "El duelo de práctica es 1v1: usa gladiator_id, no "
                "gladiator_ids")
        if not gladiator_id:
            raise ValueError("Falta el gladiador del duelo (gladiator_id)")
        nft_doc = await db.gladiators.find_one({
            "token_id": gladiator_id,
            "owner_wallet": player_wallet.lower(),
            "is_burned": False,
        })
        if not nft_doc:
            raise ValueError("Gladiador no encontrado o no te pertenece")
        squad_docs = [nft_doc]

    # Oponentes calibrados: uno por gladiador del jugador (en el
    # duelo 1v1 es el de siempre; en escuadrón, uno por bout).
    rivals = []
    first_p1_stats = None
    first_p2_stats = None
    for doc in squad_docs:
        g = Gladiator(**doc)
        g_stats = g.compute_stats(oracle_mults)
        opp, opp_stats = generate_opponent(g, g_stats, oracle_mults)
        rivals.append(_opponent_view(opp, opp_stats))
        if first_p1_stats is None:
            first_p1_stats, first_p2_stats = g_stats, opp_stats

    energy_state = await refresh_energy(db, player_wallet)
    if energy_state["energy"] < 1:
        raise NoEnergyError(
            f"Sin energía. Próxima energía en "
            f"{energy_state['minutes_to_next']} min."
        )
    applied = await db.users.update_one(
        {"wallet_address": player_wallet.lower(), "energy": {"$gte": 1}},
        {"$inc": {"energy": -1}},
    )
    if applied.modified_count == 0:
        state = await refresh_energy(db, player_wallet)
        raise NoEnergyError(
            f"Sin energía. Próxima energía en {state['minutes_to_next']} min."
        )
    entry = settings.DUEL_ENTRY_TICK if paid else 0
    charged = None
    if paid:
        charged = await charge_tick(db, player_wallet.lower(), entry)
        if charged is None:
            raise ValueError(
                f"Necesitas {entry} $TICK para entrar al duelo con entrada")
    post_state = compute_energy({
        "energy": energy_state["energy"] - 1,
        "energy_updated_at": energy_state["energy_updated_at"],
    })

    squad = None
    if paid:
        squad = {
            "player_ids": [d["token_id"] for d in squad_docs],
            "rival_ids": [f"npc-{i + 1}" for i in range(3)],
            "player_bouts_won": 0,
            "rival_bouts_won": 0,
            "bout_index": 0,
            "bouts": [
                {"player_id": d["token_id"],
                 "rival_id": f"npc-{i + 1}",
                 "result": None}
                for i, d in enumerate(squad_docs)
            ],
            "rivals": rivals,
        }

    duel = {
        "duel_id": uuid.uuid4().hex,
        "player_wallet": player_wallet.lower(),
        "gladiator_id": gladiator_id,
        "gladiator_ids": [d["token_id"] for d in squad_docs] if paid else None,
        "status": "active",
        "round": 1,
        "winner": None,
        "paid": paid,
        "entry_tick": entry,
        "entry_from_locked": charged["from_locked"] if charged else 0,
        "entry_from_unlocked": charged["from_unlocked"] if charged else 0,
        "prize_tick": settings.DUEL_WIN_PRIZE_TICK if paid else 0,
        "p1": _fighter_state(first_p1_stats, True),
        "p2": _fighter_state(first_p2_stats, False),
        "opponent": rivals[0],
        "squad": squad,
        "log": [],
        "rewards": None,
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow(),
    }
    try:
        await db.duels.insert_one(duel)
    except Exception:
        # No se pudo crear el duelo: devolver la entrada cobrada.
        if charged is not None:
            await refund_tick(db, player_wallet.lower(),
                              charged["from_locked"], charged["from_unlocked"])
        raise
    logger.info("duelo %s creado wallet=%s gladiador=%s pagado=%s escuadron=%s",
                duel["duel_id"], player_wallet.lower(), gladiator_id, paid,
                bool(squad))
    out = public_duel(duel)
    out["energy"] = post_state["energy"]
    out["energy_next_in_min"] = post_state["minutes_to_next"]
    return out


async def _apply_duel_rewards(db, duel: dict) -> dict:
    """Recompensas al terminar el duelo: trofeos y victorias/derrotas
    como la batalla automática (ver battle_rewards) y piso de
    trofeos en 0. Devuelve el resumen de recompensas.

    Economía v2 (2026-11-28):
    - Duelo con entrada (paid): el premio es $TICK SIN CANDADO —
      victoria +18 a tick_unlocked, derrota 0, empate devuelve la
      entrada (10) a los mismos cubos de los que salió. La casa se
      queda 2 $TICK (+0.16 USDT a la tesorería) cuando hay ganador.
      NO da XP a ningún gladiador. Cada victoria en duelo con
      entrada suma 1 punto en el coliseo activo si el jugador está
      inscrito (los duelos de práctica ya no dan punto: los puntos
      vienen de duelos con entrada).
    - Duelo de práctica (paid=False): sigue 1v1 como hoy en
      mecánica. La victoria paga 1 $TICK CON CANDADO, igual que la
      automática, dentro del MISMO tope diario compartido (mismo
      contador atómico: try_credit_farm_win). Derrota 0, empate 0.
      Sigue dando XP + trofeos. Corrección 2026-11-28: la práctica
      es la forma táctica del duelo 1v1 gratis, no un modo aparte;
      dejarla en 0 $TICK era un error (la v2 la dejó en 0).
    Cada victoria suma el punto del coliseo en el mismo paso que
    las recompensas, que corre una sola vez por duelo gracias a la
    concurrencia optimista de act_duel: el punto no se acredita
    dos veces."""
    wallet = duel["player_wallet"]
    rewards = battle_rewards(duel["winner"])
    paid = duel.get("paid", False)
    squad = duel.get("squad")
    # Kill-switch (arreglo auditoría 1): si la economía se pausó
    # mientras el duelo estaba en curso, al terminar NO se acredita
    # ningún premio ni se devuelve la entrada (el $TICK no se mueve
    # mientras el switch está OFF); el duelo termina igual.
    value_on = value_routes_enabled()
    if paid and not value_on:
        logger.warning("duelo %s terminado con kill-switch OFF: "
                       "premio no acreditado", duel["duel_id"])
    # Farmeo con candado (solo práctica; el duelo con entrada no
    # farmea: su premio es sin candado). Se rellena en la rama de
    # práctica; en duelo pagado queda en 0.
    farm_tick = 0
    farm_cap_today = 0
    farm_earned_today = 0
    if paid and not value_on:
        tick = 0
        tick_unlocked = 0
        entry_refunded = 0
        xp_gained = 0
    elif paid:
        if duel["winner"] == "p1":
            tick = duel.get("prize_tick", settings.DUEL_WIN_PRIZE_TICK)
            tick_unlocked = tick
            entry_refunded = 0
        elif duel["winner"] == "draw":
            tick = 0
            tick_unlocked = 0
            entry_refunded = duel.get("entry_tick", 0)
        else:
            tick = 0
            tick_unlocked = 0
            entry_refunded = 0
        xp_gained = 0  # Los duelos con entrada NO dan XP (2026-11-28).
    else:
        # Práctica (corrección 2026-11-28): la victoria paga 1
        # $TICK CON CANDADO igual que la automática, dentro del
        # MISMO tope diario compartido. Se reutiliza EXACTAMENTE
        # la misma función/contador atómico que la automática
        # (farm_state_for_user + try_credit_farm_win): si dos
        # batallas (automática o táctica) ganan a la vez, solo una
        # se lleva el último $TICK del tope. Derrota 0, empate 0.
        # El crédito ya se aplicó aparte (try_credit_farm_win):
        # NO se suma en el $inc de abajo o se pagaría dos veces.
        tick = 0
        tick_unlocked = 0
        entry_refunded = 0
        xp_gained = rewards["xp"]
        if duel["winner"] == "p1":
            await ensure_tick_split(db, wallet)
            user_doc = await db.users.find_one(
                {"wallet_address": wallet})
            glad_count = await db.gladiators.count_documents(
                {"owner_wallet": wallet, "is_burned": False})
            farm = farm_state_for_user(
                user_doc or {}, today_str(), glad_count)
            farm_cap_today = farm["farm_cap_today"]
            farm_earned_today = farm["farm_earned_today"]
            farm_credited, farm_earned_today = await try_credit_farm_win(
                db, wallet, farm_cap_today)
            farm_tick = 1 if farm_credited else 0
    # El premio del duelo pagado es SIN CANDADO; la devolución
    # del empate va a los cubos de los que salió. La práctica no
    # da $TICK (economía v2: tope diario de farmeo).
    await ensure_tick_split(db, wallet)
    refund_locked = (
        duel.get("entry_from_locked", duel.get("entry_from_earned", 0))
        if entry_refunded else 0)
    refund_unlocked = (
        duel.get("entry_from_unlocked", duel.get("entry_from_bought", 0))
        if entry_refunded else 0)
    await db.users.update_one(
        {"wallet_address": wallet},
        {"$inc": {
            "tick_balance": tick + entry_refunded,
            "tick_unlocked": tick_unlocked + refund_unlocked,
            "tick_locked": (tick - tick_unlocked) + refund_locked,
            "tick_bought": tick_unlocked + refund_unlocked,
            "tick_earned": (tick - tick_unlocked) + refund_locked,
            "trophies": rewards["trophies"],
            "wins": rewards["wins"],
            "losses": rewards["losses"],
        }},
    )
    # Piso de trofeos en 0 (arreglo 2026-11-26): segunda actualización
    # porque $inc y $max no pueden tocar el mismo campo en una sola.
    await db.users.update_one(
        {"wallet_address": wallet},
        {"$max": {"trophies": 0}},
    )
    # Comisión de la casa a la tesorería (solo duelos pagados con
    # ganador; en empate no hay bote y no se cobra nada; con el
    # kill-switch OFF no se mueve nada).
    if paid and value_on and duel["winner"] in ("p1", "p2"):
        await record_safe(db, DUEL_HOUSE_CENTS, "duel_house", duel["duel_id"])
    # Punto de coliseo: solo victorias en duelos CON ENTRADA y con
    # la economía activa.
    if paid and value_on and duel["winner"] == "p1":
        try:
            await record_win(db, wallet)
        except Exception as e:
            logger.warning("duelo: no se pudo sumar el punto del "
                           "coliseo wallet=%s: %s", wallet, e)
    # XP del gladiador (solo duelos de práctica): releyendo sus
    # valores justo antes (igual que en run_battle, para no pisar
    # una forja simultánea).
    new_level = None
    new_xp = None
    fresh = None
    if not paid:
        fresh = await db.gladiators.find_one({
            "token_id": duel["gladiator_id"],
            "owner_wallet": wallet,
            "is_burned": False,
        })
        if fresh:
            new_xp = fresh["xp"] + xp_gained
            new_level = fresh["level"]
            while new_level < 50 and new_xp >= int(80 * (new_level ** 1.35)):
                new_xp -= int(80 * (new_level ** 1.35))
                new_level += 1
            await db.gladiators.update_one(
                {"token_id": duel["gladiator_id"],
                 "owner_wallet": wallet,
                 "is_burned": False,
                 "level": fresh["level"], "xp": fresh["xp"]},
                {"$set": {"xp": new_xp, "level": new_level,
                          "updated_at": datetime.utcnow()}},
            )
    summary = {
        # tick_reward es el $TICK neto acreditado: en duelo pagado es
        # el premio (18, sin candado) o la devolución del empate (10);
        # en práctica es el farmeo con candado (1 si quedaba tope, 0
        # si no). No es el premio de batalla de 8–30 (que se
        # sustituye, no se suma).
        "tick_reward": tick + entry_refunded + farm_tick,
        "tick_locked_earned": farm_tick,
        "tick_unlocked": tick_unlocked,
        "farm_cap_today": farm_cap_today,
        "farm_earned_today": farm_earned_today,
        "xp_gained": xp_gained,
        "trophies_delta": rewards["trophies"],
        "level_after": new_level,
        "leveled_up": new_level is not None and new_level > fresh["level"]
        if fresh else False,
        "paid": paid,
        "entry_tick": duel.get("entry_tick", 0),
        "prize_tick": tick if paid and duel["winner"] == "p1" else 0,
        "entry_refunded": entry_refunded,
    }
    try:
        await db.battles.insert_one({
            "player_wallet": wallet,
            "gladiator_id": duel.get("gladiator_id") or (
                squad["player_ids"][0] if squad else None),
            "gladiator_ids": squad["player_ids"] if squad else None,
            "squad_bouts": squad["bouts"] if squad else None,
            "opponent_race": duel["opponent"]["race"],
            "opponent_lineage": duel["opponent"]["lineage"],
            "opponent_rarity": duel["opponent"]["rarity"],
            "mode": "duel",
            "result": {"winner": duel["winner"]},
            "log": duel["log"],
            "tick_reward": tick + entry_refunded + farm_tick,
            "tick_locked_earned": farm_tick,
            "farm_cap_today": farm_cap_today,
            "farm_earned_today": farm_earned_today,
            "xp_gained": xp_gained,
            "level_after": new_level,
            "timestamp": datetime.utcnow(),
        })
    except Exception as e:
        logger.warning("duelo: no se pudo guardar el documento: %s", e)
    return summary


async def _advance_squad_bout(db, duel: dict):
    """Avanza un duelo por escuadrón tras terminar un bout.

    Registra el resultado del bout en `squad.bouts`, suma los
    bouts ganados y decide: si un escuadrón llegó a 2, el duelo
    termina con ese ganador; si se jugaron los 3 bouts y nadie
    tiene 2, empate. Si el duelo sigue, prepara el siguiente bout
    (estados de luchador nuevos, ronda 1, oponente del bout).
    Devuelve True si el duelo terminó, False si sigue.
    """
    squad = duel["squad"]
    idx = squad["bout_index"]
    bout_result = duel["winner"]  # Ganador del bout ("p1"/"p2"/"draw")
    squad["bouts"][idx]["result"] = bout_result
    if bout_result == "p1":
        squad["player_bouts_won"] += 1
    elif bout_result == "p2":
        squad["rival_bouts_won"] += 1
    results = [b["result"] for b in squad["bouts"]
               if b["result"] is not None]
    winner = squad_winner(results)
    if winner is not None:
        duel["winner"] = winner
        duel["status"] = "finished"
        return True
    # Siguiente bout: gladiador i contra gladiador i, en orden.
    squad["bout_index"] = idx + 1
    oracle_mults = OracleService.get_cached_multipliers()
    next_bout = squad["bouts"][idx + 1]
    p1_state, p2_state = await _build_bout_fighters(
        db, next_bout["player_id"],
        squad["rivals"][idx + 1], oracle_mults)
    duel["p1"] = p1_state
    duel["p2"] = p2_state
    duel["opponent"] = squad["rivals"][idx + 1]
    duel["round"] = 1
    duel["winner"] = None
    duel["status"] = "active"
    return False


async def act_duel(player_wallet: str, duel_id: str, action: str) -> dict:
    """Resuelve una ronda del duelo. El filtro incluye el número de
    ronda para que dos actos simultáneos no pisen el mismo estado:
    solo uno aplica y el otro recibe el error y recarga el estado.

    En duelos por escuadrón, cuando un bout termina se registra su
    resultado y, si el duelo sigue, se prepara el siguiente bout en
    la misma actualización (el cliente ve el cambio de bout en la
    respuesta, con `squad.bout_index` nuevo)."""
    db = get_db()
    duel = await db.duels.find_one({
        "duel_id": duel_id,
        "player_wallet": player_wallet.lower(),
    })
    if not duel:
        raise ValueError("Duelo no encontrado")
    if duel["status"] != "active":
        raise ValueError("El duelo ya terminó")
    if action not in ACTIONS:
        raise ValueError(f"Acción inválida: {action}")

    current_round = duel["round"]
    _validate_action(duel["p1"], action)
    round_log = resolve_round(duel, action)

    squad = duel.get("squad")
    if squad and duel["status"] == "finished":
        # El bout terminó: marcar sus entradas de log con el bout.
        for entry in round_log:
            entry["bout"] = squad["bout_index"]
        await _advance_squad_bout(db, duel)

    update = {
        "p1": duel["p1"],
        "p2": duel["p2"],
        "round": duel["round"],
        "status": duel["status"],
        "winner": duel["winner"],
        "log": duel["log"],
        "opponent": duel["opponent"],
        "squad": squad,
        "updated_at": duel["updated_at"],
    }
    applied = await db.duels.update_one(
        {"duel_id": duel_id,
         "player_wallet": player_wallet.lower(),
         "status": "active",
         "round": current_round},
        {"$set": update},
    )
    if applied.modified_count == 0:
        raise ValueError("El duelo ya avanzó, recarga el estado")
    duel.update(update)
    # Las recompensas se aplican DESPUÉS de ganar la actualización
    # optimista: si dos actos simultáneos pelean por la misma ronda,
    # solo uno aplica y el otro no acredita nada dos veces.
    if duel["status"] == "finished":
        rewards = await _apply_duel_rewards(db, duel)
        await db.duels.update_one(
            {"duel_id": duel_id,
             "player_wallet": player_wallet.lower()},
            {"$set": {"rewards": rewards}},
        )
        duel["rewards"] = rewards
    out = public_duel(duel, round_log)
    out["rival_action"] = duel.get("last_rival_action")
    return out


async def get_duel(player_wallet: str, duel_id: str) -> dict:
    """Estado actual de un duelo del jugador (para reconectar)."""
    db = get_db()
    duel = await db.duels.find_one({
        "duel_id": duel_id,
        "player_wallet": player_wallet.lower(),
    })
    if not duel:
        raise ValueError("Duelo no encontrado")
    out = public_duel(duel, [])
    out["log"] = duel["log"]
    return out
