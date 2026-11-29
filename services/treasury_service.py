"""Tesorería del juego — CandleClash (economía v2, 2026-11-28).

La tesorería es el libro contable en USDT del juego (todavía
interno, sin multisig on-chain: eso es fase posterior con los
depósitos). Empieza en $0 y crece con los ingresos del juego;
los retiros de $TICK la vacían. Si el fondeo no está completo
cuando los usuarios retiran, IGUAL se les deja retirar (decisión
2026-11-28 17:42); el endpoint /api/treasury/status existe para
monitorear que no se vacíe.

Ingresos (+) / egresos (−), todos en CENTAVOS de USDT
(arreglo auditoría 3B, 2026-11-29: el saldo interno es entero,
sin floats; la API sigue hablando en dólares en el borde):
- Compra de $TICK con USDT: +USDT gastado.
- Pack Recluta cobrado de verdad: +1500 centavos (el reclamo beta
  gratis suma 0).
- Comisión de la casa del duelo: 2 $TICK = +16 centavos por duelo
  pagado con ganador (en empate no hay bote: 0).
- Comisión del coliseo: 10% del pozo en $TICK × 8 centavos.
- Comisión 5% del mercado P2P: +fee en centavos de la venta.
- Ventas de $TICK (normal y con ventana): −USDT pagado.

Modelo: colección `treasury` con UN documento
{treasury_id: "main", usdt_balance} (centavos, entero) y
colección `treasury_events` con un evento por movimiento
(fecha, delta_cents, reason, ref, balance_after en centavos).

Atomicidad saldo+evento (arreglo auditoría 3A): sin
transacciones multi-documento (mongomock-motor, que usan los
tests, no las soporta; ver nota en el reporte), el registro es:
1) insertar el evento (balance_after None),
2) $inc atómico del saldo,
3) actualizar el evento con balance_after.
Si el paso 2 o 3 falla, se compensa: se revierte el $inc y se
borra el evento, y record() lanza (el llamador decide). Así
saldo y eventos no quedan divergentes.

`record_safe` es la vía que usan los routers/servicios: nunca
rompe la operación principal si la tesorería falla. `record_or_queue`
es la vía NUEVA (arreglo auditoría run-2, M22/M23): si el registro
falla, el movimiento se encola en `treasury_outbox` y se reintenta
en el próximo get_status, en vez de perderse en silencio.
"""

import logging
import uuid
from datetime import datetime

from pymongo import ReturnDocument

from config import settings
from services.kill_switch import value_routes_enabled
from services.money import cents_to_dollars, usdt_cents_of

logger = logging.getLogger(__name__)

TREASURY_ID = "main"
FUNDING_TARGET_USDT = settings.TREASURY_FUNDING_TARGET_USDT  # 8000


def _month_str(now: datetime = None) -> str:
    return (now or datetime.utcnow()).strftime("%Y-%m")


def health_for_balance(usdt_balance_cents: int) -> str:
    """Salud de la tesorería: ok si > 100 USDT (10000 centavos),
    low si > 0, critical si <= 0 (vacía o en negativo: se sigue
    dejando retirar, pero hay que fondear)."""
    if usdt_balance_cents > 10000:
        return "ok"
    if usdt_balance_cents > 0:
        return "low"
    return "critical"


async def record(db, delta_cents: int, reason: str, ref: str) -> int:
    """Registra un movimiento en la tesorería. Devuelve el saldo
    resultante EN CENTAVOS. `delta_cents` positivo = ingreso,
    negativo = egreso.

    Saldo y evento van juntos: el evento se inserta primero, el
    saldo se mueve con $inc atómico y el evento se completa con
    balance_after. Si algo falla a mitad, se compensa (se revierte
    el $inc y se borra el evento) y se lanza la excepción.
    """
    delta = int(delta_cents)
    if delta == 0:
        doc = await db.treasury.find_one({"treasury_id": TREASURY_ID})
        return usdt_cents_of(doc) if doc else 0
    now = datetime.utcnow()
    event_id = uuid.uuid4().hex
    await db.treasury_events.insert_one({
        "event_id": event_id,
        "date": now.date().isoformat(),
        "month": now.strftime("%Y-%m"),
        "delta_cents": delta,
        "reason": reason,
        "ref": ref,
        "balance_after": None,
        "created_at": now,
    })
    try:
        doc = await db.treasury.find_one_and_update(
            {"treasury_id": TREASURY_ID},
            {"$inc": {"usdt_balance": delta},
             "$setOnInsert": {"treasury_id": TREASURY_ID}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except Exception:
        await db.treasury_events.delete_one({"event_id": event_id})
        raise
    balance_after = usdt_cents_of(doc)
    try:
        await db.treasury_events.update_one(
            {"event_id": event_id},
            {"$set": {"balance_after": balance_after}},
        )
    except Exception:
        # Compensar: revertir el $inc y borrar el evento.
        await db.treasury.update_one(
            {"treasury_id": TREASURY_ID},
            {"$inc": {"usdt_balance": -delta}},
        )
        await db.treasury_events.delete_one({"event_id": event_id})
        raise
    return balance_after


async def record_safe(db, delta_cents: int, reason: str, ref: str):
    """Como record(), pero nunca lanza: la tesorería es contabilidad
    secundaria y no debe romper la operación principal (venta,
    duelo, coliseo) si algo falla."""
    try:
        return await record(db, delta_cents, reason, ref)
    except Exception as e:
        logger.warning("tesorería: no se pudo registrar %s %s "
                       "(%d centavos): %s", reason, ref, delta_cents, e)
        return None


def _safe_int(value) -> int:
    """Entero seguro para valores que salen de Mongo: int → tal cual,
    float → int, resto (str, dict, None, bool) → 0. Nunca lanza
    (arreglo auditoría run-2, get-status-unguarded-int-conversion)."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


async def record_or_queue(db, delta_cents: int, reason: str, ref: str):
    """Como record_safe, pero si el registro falla, el movimiento se
    ENCOLA en `treasury_outbox` para reintentarlo en el próximo
    get_status (arreglo auditoría run-2, M22/M23: antes un fallo de
    tesorería tras acreditar al usuario se tragaba en silencio y el
    libro quedaba corto para siempre — p. ej. una venta de $TICK sin
    su egreso registrado). Devuelve el saldo o None."""
    result = await record_safe(db, delta_cents, reason, ref)
    if result is not None:
        return result
    try:
        await db.treasury_outbox.insert_one({
            "event_id": uuid.uuid4().hex,
            "delta_cents": int(delta_cents),
            "reason": reason,
            "ref": ref,
            "attempts": 0,
            "created_at": datetime.utcnow(),
        })
        logger.warning("tesorería: movimiento %s %s (%d centavos) "
                       "encolado en outbox", reason, ref, delta_cents)
    except Exception as e:
        logger.error("tesorería: no se pudo encolar %s %s: %s",
                     reason, ref, e)
    return None


async def replay_treasury_outbox(db, limit: int = 50) -> int:
    """Reintenta los movimientos encolados en el outbox (los que
    fallaron al registrarse). Devuelve cuántos se aplicaron. Un
    movimiento que sigue fallando queda encolado con attempts+1;
    no hay TTL: borrar registros contables sería perder historia."""
    replayed = 0
    try:
        docs = await db.treasury_outbox.find().sort(
            "created_at", 1).to_list(length=limit)
    except Exception as e:
        logger.warning("tesorería: no se pudo leer el outbox: %s", e)
        return 0
    for doc in docs:
        try:
            await record(db, doc["delta_cents"], doc["reason"], doc["ref"])
        except Exception:
            await db.treasury_outbox.update_one(
                {"event_id": doc["event_id"]},
                {"$inc": {"attempts": 1}},
            )
            continue
        await db.treasury_outbox.delete_one(
            {"event_id": doc["event_id"]})
        replayed += 1
    return replayed


async def treasury_outbox_pending(db) -> int:
    """Cuántos movimientos siguen pendientes en el outbox."""
    try:
        return await db.treasury_outbox.count_documents({})
    except Exception:
        return 0


async def get_status(db) -> dict:
    """Estado de la tesorería para GET /api/treasury/status.

    `tick_locked_circulating` / `tick_unlocked_circulating` son la
    suma de los cubos de todos los usuarios (el $TICK que existe
    dentro del juego). `monthly_in_usdt` / `monthly_out_usdt` son
    los ingresos y egresos del mes UTC en curso, sumados de
    treasury_events. Los montos USDT se devuelven en DÓLARES
    (contrato de API estable); el almacenamiento interno es en
    centavos. `value_routes_enabled` dice si el kill-switch deja
    pasar las rutas de valor (para que el frontend lo lea).

    Arreglo auditoría run-2 (M22/M23/M24): al leer se reintenta el
    outbox (best-effort) y se reporta cuántos movimientos siguen
    pendientes; las sumas se hacen con agregaciones $group en el
    servidor (antes se traían TODOS los usuarios y TODOS los
    eventos del mes a Python); los eventos huérfanos
    (balance_after None: el proceso murió entre insertar el evento
    y mover el saldo) NO cuentan en los flujos del mes.
    """
    try:
        await replay_treasury_outbox(db)
    except Exception as e:
        logger.warning("tesorería: no se pudo reintentar el outbox: %s", e)
    doc = await db.treasury.find_one({"treasury_id": TREASURY_ID})
    usdt_balance_cents = usdt_cents_of(doc) if doc else 0
    tick_locked = 0
    tick_unlocked = 0
    try:
        async for row in db.users.aggregate([{
            "$group": {
                "_id": None,
                "tick_locked": {"$sum": {"$ifNull": ["$tick_locked", 0]}},
                "tick_unlocked": {"$sum": {"$ifNull": ["$tick_unlocked", 0]}},
            }}]):
            tick_locked = _safe_int(row.get("tick_locked"))
            tick_unlocked = _safe_int(row.get("tick_unlocked"))
    except Exception as e:
        logger.warning("tesorería: no se pudo agregar el $TICK: %s", e)
    month = _month_str()
    monthly_in_cents = 0
    monthly_out_cents = 0
    try:
        pipeline = [
            {"$match": {"month": month, "balance_after": {"$ne": None}}},
            {"$addFields": {"_delta_c": {"$ifNull": [
                "$delta_cents",
                {"$multiply": [{"$ifNull": ["$delta_usdt", 0]}, 100]},
            ]}}},
            {"$group": {
                "_id": None,
                "in_cents": {"$sum": {"$cond": [
                    {"$gt": ["$_delta_c", 0]}, "$_delta_c", 0]}},
                "out_cents": {"$sum": {"$cond": [
                    {"$lt": ["$_delta_c", 0]},
                    {"$multiply": ["$_delta_c", -1]}, 0]}},
            }},
        ]
        async for row in db.treasury_events.aggregate(pipeline):
            monthly_in_cents = _safe_int(row.get("in_cents"))
            monthly_out_cents = _safe_int(row.get("out_cents"))
    except Exception as e:
        logger.warning("tesorería: no se pudo agregar los eventos: %s", e)
    return {
        "usdt_balance": cents_to_dollars(usdt_balance_cents),
        "tick_locked_circulating": tick_locked,
        "tick_unlocked_circulating": tick_unlocked,
        "health": health_for_balance(usdt_balance_cents),
        "funding_target_usdt": FUNDING_TARGET_USDT,
        "monthly_in_usdt": cents_to_dollars(monthly_in_cents),
        "monthly_out_usdt": cents_to_dollars(monthly_out_cents),
        "treasury_outbox_pending": await treasury_outbox_pending(db),
        "value_routes_enabled": value_routes_enabled(),
    }
