"""Economía v2 — lógica pura (sin base de datos).

Todo lo de aquí es función pura y se puede probar sin Mongo: los
topes de farmeo por tier, el sorteo de cajas, el mejor-de-3 del
duelo por escuadrón y la matemática de XP. Las operaciones con
base de datos que usan estas reglas viven en tick_service.py
(farmeo), routers/boxes.py (cajas) y services/duel_service.py
(mejor-de-3).

Decisiones 2026-11-28 (modelo-numeros-tick-v2.md, aprobado por Yordi):
- Dos $TICK: CON CANDADO (farmeado en automáticas gratis, tope
  diario por tier, retiro mínimo 20 sin tope diario) y SIN CANDADO
  (ganado en duelo/coliseo, retirable sin límite).
- Tasas sin cambio: 1 USDT = 10 $TICK; 10 $TICK = 0.80 USDT.
- Victoria en duelo 1v1 gratis (automática o táctica, la práctica
  es la forma táctica del mismo duelo) = 1 $TICK con candado, solo
  por las primeras N victorias del día según la mejor caja, con el
  contador diario COMPARTIDO entre las dos formas. Derrota 0,
  empate 0. Misiones solo XP.
"""

import random

from config import (
    settings,
    CRYPTO_ATTRIBUTE_MAP,
    RACE_MODIFIERS,
    roll_lineage_tier,
    roll_rarity,
)

BOX_TIER_ORDER = list(settings.BOX_TIER_ORDER)
FARM_CAP_BY_TIER = dict(settings.FARM_CAP_BY_TIER)
FARM_CAP_BASICA = FARM_CAP_BY_TIER["basica"]  # 5/día


def tier_rank(tier) -> int:
    """Posición del tier en BOX_TIER_ORDER (-1 si no tiene caja)."""
    try:
        return BOX_TIER_ORDER.index(tier)
    except ValueError:
        return -1


def farm_cap_for_tier(best_box_tier, gladiator_count: int = 0) -> int:
    """Tope diario de farmeo de $TICK con candado.

    Con caja: el tope de su tier. Sin caja y con gladiadores
    (cuenta existente, p. ej. solo con pack Recluta): tope de
    Básica (5/día) — decisión del coordinador 2026-11-28. Sin caja
    y sin gladiadores (cuenta nueva): 0, no farmea nada.
    """
    cap = FARM_CAP_BY_TIER.get(best_box_tier)
    if cap is not None:
        return cap
    return FARM_CAP_BASICA if gladiator_count > 0 else 0


def farm_state_for_user(user: dict, today: str, gladiator_count: int = 0) -> dict:
    """Estado de farmeo de hoy para /me y /fight.

    `farm_earned_today` se reinicia por fecha: si el día guardado
    no es hoy, vale 0 (sin escribir en la BD: el reinicio se
    materializa en el próximo crédito de farmeo).
    """
    tier = user.get("best_box_tier")
    cap = farm_cap_for_tier(tier, gladiator_count)
    earned = (
        int(user.get("farm_locked_today", 0))
        if user.get("farm_date") == today else 0
    )
    return {
        "best_box_tier": tier,
        "farm_cap_today": cap,
        "farm_earned_today": earned,
        "farm_remaining_today": max(0, cap - earned),
        "has_box": tier is not None,
    }


def farm_tick_for_win(farm_cap_today: int, farm_earned_today: int) -> int:
    """$TICK con candado que da UNA victoria en batalla automática:
    1 si aún queda tope hoy, 0 si ya se farmeó el tope."""
    return 1 if farm_earned_today < farm_cap_today else 0


def squad_winner(bout_results: list) -> str:
    """Ganador de un duelo por escuadrón (mejor de 3 bouts 1v1).

    `bout_results` es la lista de resultados de los bouts jugados
    ("p1", "p2" o "draw"). Gana el escuadrón que gane 2 bouts; un
    bout empatado no da victoria a nadie. Si tras 3 bouts nadie
    tiene 2 (1-1-1), el duelo es empate. Con menos de 3 bouts y
    nadie en 2, aún no hay ganador: devuelve None.
    """
    p1 = sum(1 for r in bout_results if r == "p1")
    p2 = sum(1 for r in bout_results if r == "p2")
    if p1 >= 2:
        return "p1"
    if p2 >= 2:
        return "p2"
    if len(bout_results) >= 3:
        return "draw"
    return None


def add_xp(level: int, xp: int, gained: int) -> tuple:
    """Suma XP con la curva del código (80*(nivel**1.35) por nivel,
    tope nivel 50). Devuelve (nuevo_nivel, nuevo_xp). Misma fórmula
    que services/battle_service.py y services/duel_service.py."""
    new_xp = int(xp) + int(gained)
    new_level = int(level)
    while new_level < 50 and new_xp >= int(80 * (new_level ** 1.35)):
        new_xp -= int(80 * (new_level ** 1.35))
        new_level += 1
    return new_level, new_xp


def _random_lineage(rng) -> str:
    """Linaje por sorteo de tier (misma lógica que el pack Recluta):
    tier sorteado con LINEAGE_TIER_ROLL y cripto al azar de ese tier."""
    tier = roll_lineage_tier(rng.uniform(0, 100))
    pool = [k for k, v in CRYPTO_ATTRIBUTE_MAP.items() if v["tier"] == tier]
    return rng.choice(pool) if pool else "ADA"


def roll_box_gladiator(rng, forced_rarity: str = None,
                       forced_lineages: list = None) -> dict:
    """Sortea UN gladiador de caja: raza al azar, linaje por sorteo
    de tier y rareza con RARITY_ROLL. Con `forced_rarity` la rareza
    es directa (legendario garantizado); con `forced_lineages` el
    linaje se sortea solo entre esos (Ballena+: BTC o ETH). Sin
    `forced_lineages`, el legendario garantizado de Ballena tiene
    linaje uniforme entre las 15 criptos (decisión de
    implementación: "linaje aleatorio" del modelo)."""
    race = rng.choice(list(RACE_MODIFIERS.keys()))
    if forced_lineages:
        lineage = rng.choice(list(forced_lineages))
    elif forced_rarity:
        # Legendario garantizado sin linajes fijados (Ballena):
        # linaje uniforme entre las 15 criptos.
        lineage = rng.choice(list(CRYPTO_ATTRIBUTE_MAP.keys()))
    else:
        lineage = _random_lineage(rng)
    rarity = forced_rarity or roll_rarity(rng.uniform(0, 100))
    return {"race": race, "lineage": lineage, "rarity": rarity, "level": 1}


def roll_box_contents(box_id: str, rng=None) -> list:
    """Contenido completo de una caja: lista de gladiadores
    sorteados ({race, lineage, rarity, level}). Los legendarios
    garantizados van AL FINAL de la lista (después de los sorteos
    normales), con rareza Legendario directa. `rng` es un
    random.Random (inyectable para probar con semilla)."""
    if rng is None:
        rng = random
    box = settings.BOXES[box_id]  # KeyError si el box_id no existe
    contents = [
        roll_box_gladiator(rng)
        for _ in range(int(box["gladiators"]))
    ]
    for _ in range(int(box["legendary_guaranteed"])):
        contents.append(roll_box_gladiator(
            rng,
            forced_rarity="Legendario",
            forced_lineages=box.get("legendary_lineages"),
        ))
    return contents
