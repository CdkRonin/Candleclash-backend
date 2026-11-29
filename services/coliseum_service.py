"""
Coliseo táctico — CandleClash
Evento por tabla de posiciones (decisión 2026-11-26): un solo coliseo
activo a la vez, 24 h de duración, cupo de 50 participantes, entrada
de 10 $TICK. Cada victoria en duelo táctico CON ENTRADA mientras el
jugador está inscrito suma 1 punto (economía v2 2026-11-28: los
duelos de práctica ya no dan punto). Al cerrar, el pozo (10 $TICK
por inscrito) pierde el 10% para la casa —que va a la tesorería en
USDT (pozo × 0.10 × 0.08)— y el resto se reparte entre el top 10
con las fracciones de config.COLISEUM_PRIZE_SHARES (para 50
jugadores el pozo de premios es 450 y da 120/80/60/50/40/30/20/20/20/10).
Los premios se pagan en $TICK SIN CANDADO (tick_unlocked).

La inscripción exige un escuadrón de 3 gladiadores Nv 10+
(economía v2 2026-11-28).

El cierre se materializa al leer o entrar (sin jobs en segundo plano,
mismo patrón que la regeneración de energía): se cierra al llenarse
(50 inscritos) o al vencer las 24 h. Solo los inscritos con al menos
1 punto cobran premio; los puestos vacíos y el redondeo quedan en la
casa. Los empates en puntos se desempatan por victorias totales de la
carrera (users.wins) y luego por fecha de inscripción más temprana.

Atomicidad: el cierre se reclama con find_one_and_update (active →
closing) para que solo un proceso pague; los premios se acreditan a
tick_unlocked con $inc por ganador y quedan marcados como pagados en el
documento, así que un cierre interrumpido se puede reanudar sin pagar
dos veces (mismo compromiso que las recompensas del duelo: la ventana
entre el $inc y la marca es de milisegundos dentro de una petición
síncrona). La comisión de la casa se registra en la tesorería una
sola vez por coliseo (flag house_recorded).
"""

import logging
import uuid
from datetime import datetime, timedelta

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from config import settings
from services.kill_switch import value_routes_enabled
from services.money import tick_to_usdt_cents
from services.tick_service import charge_tick, ensure_tick_split, refund_tick
from services.treasury_service import record_or_queue
from database import get_db

logger = logging.getLogger(__name__)

DURATION = timedelta(seconds=settings.COLISEUM_DURATION_SECONDS)
MAX_PLAYERS = settings.COLISEUM_MAX_PLAYERS
ENTRY_TICK = settings.COLISEUM_ENTRY_TICK
HOUSE_PCT = settings.COLISEUM_HOUSE_PCT
PRIZE_SHARES = settings.COLISEUM_PRIZE_SHARES  # [(num, den)] x10


def _now():
    return datetime.utcnow()


def public_coliseum(col: dict, my_wallet: str = None,
                    career: dict = None) -> dict:
    """Vista pública del coliseo (sin _id de Mongo). La tabla trae el
    top 10 por puntos y, si el jugador está inscrito fuera del top 10,
    su puesto también. El desempate es el mismo que en la tabla final
    (_compute_standings): más victorias de carrera, luego inscripción
    más temprana, para que la vista en vivo nunca ordene distinto que
    el resultado que paga."""
    career = career or {}
    parts = sorted(
        col.get("participants", []),
        key=lambda p: (-p.get("points", 0),
                       -career.get(p["wallet"], 0),
                       p.get("entered_at") or datetime.min),
    )
    standings = []
    for i, p in enumerate(parts):
        standings.append({
            "rank": i + 1,
            "wallet": p["wallet"],
            "points": p.get("points", 0),
            "wins": p.get("wins", 0),
            "prize": 0,  # Solo hay premio cuando está cerrado (abajo).
        })
    # Los premios solo existen cuando está cerrado (final_standings).
    final = {s["wallet"]: s for s in (col.get("final_standings") or [])}
    for s in standings:
        s["prize"] = final.get(s["wallet"], {}).get("prize", 0) \
            if col.get("status") == "closed" else 0
    out = {
        "coliseum_id": col["coliseum_id"],
        "status": col["status"],
        "created_at": col["created_at"].isoformat(),
        "ends_at": col["ends_at"].isoformat(),
        "seconds_left": max(0, int((col["ends_at"] - _now()).total_seconds()))
        if col.get("status") == "active" else 0,
        "max_players": col.get("max_players", MAX_PLAYERS),
        "entry_tick": col.get("entry_tick", ENTRY_TICK),
        "players": len(col.get("participants", [])),
        "standings": standings[:10],
        "prize_pool": col.get("prize_pool", 0),
        "house_cut": col.get("house_cut", 0),
        "closed_reason": col.get("closed_reason"),
    }
    if my_wallet:
        mine = next((s for s in standings
                     if s["wallet"] == my_wallet.lower()), None)
        out["my_rank"] = mine["rank"] if mine else None
        out["my_points"] = mine["points"] if mine else 0
        out["enrolled"] = mine is not None
    return out


async def _fetch_career_wins(db, wallets: list) -> dict:
    """Victorias de carrera (users.wins) por wallet, para el
    desempate de la tabla (mismo criterio en vivo y al cerrar)."""
    career = {}
    if wallets:
        async for u in db.users.find(
                {"wallet_address": {"$in": wallets}},
                {"wallet_address": 1, "wins": 1}):
            career[u["wallet_address"]] = int(u.get("wins", 0))
    return career


async def _compute_standings(db, col: dict) -> list:
    """Tabla final ordenada con el premio de cada puesto. Solo cobran
    los inscritos con al menos 1 punto; los puestos vacíos no se
    pagan (su parte queda en la casa)."""
    parts = list(col.get("participants", []))
    wallets = [p["wallet"] for p in parts]
    career = await _fetch_career_wins(db, wallets)
    parts.sort(key=lambda p: (-p.get("points", 0),
                              -career.get(p["wallet"], 0),
                              p.get("entered_at") or datetime.min))
    pot = ENTRY_TICK * len(parts)
    house = int(pot * HOUSE_PCT)
    pool = pot - house
    standings = []
    for i, p in enumerate(parts):
        prize = 0
        if i < len(PRIZE_SHARES) and p.get("points", 0) > 0:
            num, den = PRIZE_SHARES[i]
            prize = pool * num // den
        standings.append({
            "rank": i + 1,
            "wallet": p["wallet"],
            "points": p.get("points", 0),
            "wins": p.get("wins", 0),
            "prize": prize,
            "paid": False,
        })
    return standings, pot, house, pool


async def _credit_prize(db, col: dict, wallet: str, prize: int) -> bool:
    """Acredita un premio de coliseo ($TICK SIN CANDADO) EXACTAMENTE
    UNA VEZ (arreglo auditoría run-2, stale-claim-recredit): el
    filtro exige que el coliseo NO esté en
    `coliseum_prizes_received` del usuario y el $addToSet lo marca
    en la MISMA actualización atómica que el $inc. Si el proceso
    original acreditó y murió antes de marcar "paid", el retake
    del reclamo viejo NO vuelve a acreditar (antes sí: el libro
    de pagos solo guardaba el reclamo, no la acreditación).
    Devuelve True si acreditó, False si ya estaba acreditado.
    Lanza si el usuario no existe (no se marca paid sin pagar)."""
    await ensure_tick_split(db, wallet)
    user = await db.users.find_one({"wallet_address": wallet})
    if not user:
        raise ValueError(f"coliseo: usuario {wallet} no existe")
    res = await db.users.update_one(
        {"wallet_address": wallet,
         "coliseum_prizes_received": {"$ne": col["coliseum_id"]}},
        {"$inc": {"tick_balance": prize,
                  "tick_unlocked": prize,
                  "tick_bought": prize},
         "$addToSet": {"coliseum_prizes_received": col["coliseum_id"]}},
    )
    return res.modified_count == 1


async def _pay_standings(db, col: dict):
    """Paga los premios pendientes de la tabla final y los marca como
    pagados en el documento. Idempotente y a prueba de carreras
    (arreglo auditoría 3A):

    - Cada premio se RECLAMA primero en el libro de pagos
      (coliseum_payments, índice único por coliseo+wallet): dos
      cierres simultáneos solo reclaman uno; el otro ve el reclamo
      y no acredita nada.
    - Un reclamo "claimed" fresco (<60 s) es otro proceso pagando
      ahora: se salta. Un reclamo viejo ("stale", el proceso murió
      a mitad) se retoma solo por su dueño original... en la
      práctica se retoma con un reclamo nuevo si lleva >60 s sin
      pasar a "paid".
    - Tras acreditar, el pago pasa a "paid" y la entrada de la
      tabla se marca paid=True (best-effort: el libro es la
      fuente de verdad, no el flag).
    Los premios son $TICK SIN CANDADO (economía v2). Con el
    kill-switch OFF no se acredita nada.
    """
    if not value_routes_enabled():
        logger.warning("coliseo %s: kill-switch OFF, premios NO "
                       "acreditados", col["coliseum_id"])
        return
    standings = col.get("final_standings") or []
    now = _now()
    stale_after = now - timedelta(seconds=60)
    for s in standings:
        if s.get("paid") or not s.get("prize"):
            continue
        wallet = s["wallet"]
        prize = int(s["prize"])
        claim_id = uuid.uuid4().hex
        claimed = False
        try:
            await db.coliseum_payments.insert_one({
                "coliseum_id": col["coliseum_id"],
                "wallet": wallet,
                "prize": prize,
                "status": "claimed",
                "claim_id": claim_id,
                "created_at": now,
                "updated_at": now,
            })
            claimed = True
        except DuplicateKeyError:
            existing = await db.coliseum_payments.find_one({
                "coliseum_id": col["coliseum_id"], "wallet": wallet})
            if not existing:
                continue
            if existing.get("status") == "paid":
                continue  # Ya pagado: no acreditar de nuevo.
            if existing.get("updated_at") and existing["updated_at"] > stale_after:
                continue  # Otro proceso lo está pagando ahora.
            # Reclamo viejo (proceso muerto a mitad): retomarlo.
            taken = await db.coliseum_payments.find_one_and_update(
                {"coliseum_id": col["coliseum_id"], "wallet": wallet,
                 "status": "claimed",
                 "claim_id": existing.get("claim_id")},
                {"$set": {"status": "claimed", "claim_id": claim_id,
                          "updated_at": now}},
                return_document=ReturnDocument.AFTER,
            )
            if not taken:
                continue
            claim_id = taken["claim_id"]
            claimed = True
        if not claimed:
            continue
        # Si ya estaba acreditado (retake de un reclamo viejo cuyo
        # proceso original sí pagó), _credit_prize no acredita de
        # nuevo pero el pago SÍ se marca paid: el premio ya está en
        # el saldo del usuario.
        await _credit_prize(db, col, wallet, prize)
        # Marcar paid con reintento y resultado verificado (antes
        # best-effort sin comprobar: un fallo transitorio dejaba el
        # pago en "claimed" y el retake volvía a intentarlo).
        for _attempt in range(3):
            marked = await db.coliseum_payments.update_one(
                {"coliseum_id": col["coliseum_id"], "wallet": wallet,
                 "claim_id": claim_id},
                {"$set": {"status": "paid", "updated_at": _now()}},
            )
            if marked.modified_count == 1:
                break
        else:
            logger.warning("coliseo %s: no se pudo marcar paid el "
                           "pago de %s tras 3 intentos (el premio ya "
                           "está acreditado; el libro lo retomará)",
                           col["coliseum_id"], wallet)
        try:
            await db.coliseums.update_one(
                {"coliseum_id": col["coliseum_id"],
                 "final_standings.wallet": wallet},
                {"$set": {"final_standings.$.paid": True}},
            )
        except Exception as e:
            logger.warning("coliseo %s: no se pudo marcar paid=True "
                           "para %s (el libro manda): %s",
                           col["coliseum_id"], wallet, e)
        logger.info("coliseo %s premio puesto %d wallet=%s tick=+%d",
                    col["coliseum_id"], s["rank"], wallet, prize)


async def _record_house_cut(db, col: dict):
    """Registra la comisión de la casa en la tesorería (10% del pozo
    en $TICK × 8 centavos), UNA sola vez por coliseo (arreglo
    auditoría 3A: el flag house_recorded se RECLAMA primero con
    find_one_and_update condicional; dos cierres simultáneos solo
    reclaman uno y solo ese registra la comisión). Con el
    kill-switch OFF no se registra nada. Se llama tanto al cerrar
    como al reanudar un cierre interrumpido."""
    if not value_routes_enabled():
        return
    claimed = await db.coliseums.find_one_and_update(
        {"coliseum_id": col["coliseum_id"],
         "house_recorded": {"$ne": True}},
        {"$set": {"house_recorded": True}},
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        return  # Otro proceso ya lo registró.
    house_tick = int(col.get("house_cut", 0))
    if house_tick > 0:
        await record_or_queue(
            db, tick_to_usdt_cents(house_tick),
            "coliseum_house", col["coliseum_id"])


async def close_coliseum(db, col: dict, reason: str) -> dict:
    """Cierra un coliseo activo (reclamo atómico active → closing),
    calcula la tabla final, registra la comisión de la casa en la
    tesorería, paga los premios y lo marca cerrado.
    Si ya está en 'closing' (un cierre anterior se interrumpió),
    reanuda el pago con la tabla ya guardada. Devuelve el documento
    actualizado (o el que hay, si otro proceso lo cerró primero).

    Kill-switch (arreglo auditoría 1): con OFF no se acredita
    ningún premio ni la comisión de la casa. El cierre se reclama
    igual (active → closing, con la tabla final calculada) pero se
    queda en "closing": al volver a ON, el siguiente cierre lo
    reanuda y paga. Si ya estaba en "closing" y sigue OFF, se
    devuelve sin tocar nada.
    """
    if col.get("status") == "closing":
        if not value_routes_enabled():
            return await db.coliseums.find_one(
                {"coliseum_id": col["coliseum_id"]})
        # Reanudar: registrar la casa si falta, pagar lo pendiente
        # y finalizar.
        await _record_house_cut(db, col)
        await _pay_standings(db, col)
        await db.coliseums.update_one(
            {"coliseum_id": col["coliseum_id"], "status": "closing"},
            {"$set": {"status": "closed",
                      "closed_at": col.get("closed_at") or _now()}},
        )
        return await db.coliseums.find_one(
            {"coliseum_id": col["coliseum_id"]})
    if col.get("status") != "active":
        return col
    standings, pot, house, pool = await _compute_standings(db, col)
    claimed = await db.coliseums.find_one_and_update(
        {"coliseum_id": col["coliseum_id"], "status": "active"},
        {"$set": {"status": "closing",
                  "closed_reason": reason,
                  "closed_at": _now(),
                  "pot": pot,
                  "house_cut": house,
                  "prize_pool": pool,
                  "final_standings": standings}},
    )
    if not claimed:
        # Otro proceso lo cerró primero.
        return await db.coliseums.find_one(
            {"coliseum_id": col["coliseum_id"]})
    col = await db.coliseums.find_one({"coliseum_id": col["coliseum_id"]})
    if not value_routes_enabled():
        # Economía pausada: el cierre queda en "closing" con la
        # tabla calculada y sin pagar; se reanuda al volver a ON.
        logger.warning("coliseo %s cerrado (%s) con kill-switch OFF: "
                       "premios pendientes", col["coliseum_id"], reason)
        return col
    await _record_house_cut(db, col)
    await _pay_standings(db, col)
    await db.coliseums.update_one(
        {"coliseum_id": col["coliseum_id"], "status": "closing"},
        {"$set": {"status": "closed"}},
    )
    logger.info("coliseo %s cerrado (%s) inscritos=%d pozo=%d premios=%d casa=%d",
                col["coliseum_id"], reason, len(col.get("participants", [])),
                pot, pool, house)
    return await db.coliseums.find_one({"coliseum_id": col["coliseum_id"]})


async def get_or_create_active(db) -> dict:
    """Coliseo activo actual: si el que hay venció, se cierra (con
    pago de premios) y se crea uno nuevo. Un solo activo a la vez:
    lo garantiza el índice único parcial sobre status='active'."""
    col = await db.coliseums.find_one(
        {"status": {"$in": ["active", "closing"]}},
        sort=[("created_at", -1)])
    if col and col.get("status") == "closing":
        col = await close_coliseum(db, col, col.get("closed_reason") or "expired")
    if col and col.get("status") == "closing":
        # Sigue en "closing" (cierre interrumpido o kill-switch OFF
        # con premios pendientes): no crear otro activo encima.
        return col
    if col and col.get("status") == "active":
        if col["ends_at"] <= _now():
            col = await close_coliseum(db, col, "expired")
        else:
            return col
    now = _now()
    new = {
        "coliseum_id": uuid.uuid4().hex,
        "status": "active",
        "created_at": now,
        "ends_at": now + DURATION,
        "max_players": MAX_PLAYERS,
        "entry_tick": ENTRY_TICK,
        "participants": [],
        "pot": 0,
        "house_cut": 0,
        "prize_pool": 0,
        "final_standings": [],
        "closed_reason": None,
        "closed_at": None,
    }
    try:
        await db.coliseums.insert_one(new)
    except DuplicateKeyError:
        # Otro proceso creó el activo entre la lectura y la inserción.
        existing = await db.coliseums.find_one(
            {"status": "active"}, sort=[("created_at", -1)])
        if existing:
            return existing
        raise
    logger.info("coliseo %s creado, cierra %s",
                new["coliseum_id"], new["ends_at"].isoformat())
    return new


async def enter_coliseum(db, wallet: str, gladiator_ids: list = None,
                         gladiator_id: str = None) -> dict:
    """Inscribe al jugador en el coliseo activo (10 $TICK, con
    candado primero). La inscripción exige un escuadrón de 3
    gladiadores Nv 10+ (economía v2 2026-11-28): los 3 deben
    pertenecer al jugador, no estar quemados y ser nivel >= 10.
    La inscripción es atómica: si el coliseo se llenó entre el
    cobro y la inscripción, se devuelve la entrada. Si al entrar
    se llega a 50 inscritos, el coliseo se cierra en el acto."""
    wallet = wallet.lower()
    if gladiator_ids is None:
        if gladiator_id:
            raise ValueError(
                "El coliseo exige un escuadrón de 3 gladiadores "
                "nivel 10+ (gladiator_ids)")
        raise ValueError(
            "El coliseo exige un escuadrón de 3 gladiadores "
            "nivel 10+ (gladiator_ids)")
    if len(gladiator_ids) != 3 or len(set(gladiator_ids)) != 3:
        raise ValueError(
            "El escuadrón del coliseo son 3 gladiadores distintos")
    docs = await db.gladiators.find({
        "token_id": {"$in": gladiator_ids},
        "owner_wallet": wallet,
        "is_burned": False,
    }).to_list(length=5)
    if len(docs) != 3:
        raise ValueError(
            "Uno o más gladiadores del escuadrón no existen o no te pertenecen")
    for d in docs:
        if d.get("level", 1) < 10:
            raise ValueError(
                "Los 3 gladiadores del escuadrón deben ser nivel 10 o más")
    col = await get_or_create_active(db)
    if any(p["wallet"] == wallet for p in col.get("participants", [])):
        raise ValueError("Ya estás inscrito en este coliseo")
    if len(col.get("participants", [])) >= MAX_PLAYERS:
        raise ValueError("El coliseo está lleno")
    charged = await charge_tick(db, wallet, ENTRY_TICK)
    if charged is None:
        raise ValueError(f"Necesitas {ENTRY_TICK} $TICK para entrar al coliseo")
    participant = {
        "wallet": wallet,
        "gladiator_id": gladiator_ids[0],
        "gladiator_ids": list(gladiator_ids),
        "points": 0,
        "wins": 0,
        "entered_at": _now(),
    }
    applied = await db.coliseums.update_one(
        {"coliseum_id": col["coliseum_id"],
         "status": "active",
         "participants.wallet": {"$ne": wallet},
         f"participants.{MAX_PLAYERS - 1}": {"$exists": False}},
        {"$push": {"participants": participant}},
    )
    if applied.modified_count == 0:
        # Se llenó o se inscribió otro igual al mismo tiempo: devolver.
        await refund_tick(db, wallet, charged["from_locked"],
                          charged["from_unlocked"])
        fresh = await db.coliseums.find_one(
            {"coliseum_id": col["coliseum_id"]})
        if fresh and any(p["wallet"] == wallet
                         for p in fresh.get("participants", [])):
            raise ValueError("Ya estás inscrito en este coliseo")
        raise ValueError("El coliseo está lleno")
    logger.info("coliseo %s entrada wallet=%s tick=-10 escuadron=%s",
                col["coliseum_id"], wallet, gladiator_ids)
    col = await db.coliseums.find_one({"coliseum_id": col["coliseum_id"]})
    if len(col.get("participants", [])) >= MAX_PLAYERS:
        col = await close_coliseum(db, col, "full")
    return col


async def record_win(db, wallet: str) -> bool:
    """Suma 1 punto (y 1 victoria) al inscrito en el coliseo activo.
    Se llama desde las recompensas del duelo, que ya corren una sola
    vez por duelo ganado (concurrencia optimista): el punto no se
    puede acreditar dos veces. No crea coliseo si no hay uno activo
    ni falla si el jugador no está inscrito."""
    res = await db.coliseums.update_one(
        {"status": "active", "participants.wallet": wallet.lower()},
        {"$inc": {"participants.$.points": 1,
                  "participants.$.wins": 1}},
    )
    return res.modified_count == 1


async def get_active_public(db, my_wallet: str = None) -> dict:
    """Coliseo activo para mostrar (lo crea si no hay ninguno)."""
    col = await get_or_create_active(db)
    career = await _fetch_career_wins(
        db, [p["wallet"] for p in col.get("participants", [])])
    return public_coliseum(col, my_wallet, career)


async def get_coliseum_public(db, coliseum_id: str,
                              my_wallet: str = None) -> dict:
    """Un coliseo concreto (activo o cerrado con su tabla final)."""
    col = await db.coliseums.find_one({"coliseum_id": coliseum_id})
    if not col:
        raise ValueError("Coliseo no encontrado")
    if col.get("status") == "active" and col["ends_at"] <= _now():
        col = await close_coliseum(db, col, "expired")
    career = await _fetch_career_wins(
        db, [p["wallet"] for p in col.get("participants", [])])
    return public_coliseum(col, my_wallet, career)
