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
rompe la operación principal si la tesorería falla.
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
    """
    doc = await db.treasury.find_one({"treasury_id": TREASURY_ID})
    usdt_balance_cents = usdt_cents_of(doc) if doc else 0
    tick_locked = 0
    tick_unlocked = 0
    async for u in db.users.find(
            {}, {"tick_locked": 1, "tick_unlocked": 1}):
        tick_locked += int(u.get("tick_locked") or 0)
        tick_unlocked += int(u.get("tick_unlocked") or 0)
    month = _month_str()
    monthly_in_cents = 0
    monthly_out_cents = 0
    cursor = db.treasury_events.find(
        {"month": month}, {"delta_cents": 1, "delta_usdt": 1})
    async for ev in cursor:
        if ev.get("delta_cents") is not None:
            delta = int(ev["delta_cents"])
        else:
            # Evento legado (delta_usdt en dólares, float).
            delta = int(round(float(ev.get("delta_usdt", 0.0)) * 100))
        if delta > 0:
            monthly_in_cents += delta
        else:
            monthly_out_cents += -delta
    return {
        "usdt_balance": cents_to_dollars(usdt_balance_cents),
        "tick_locked_circulating": tick_locked,
        "tick_unlocked_circulating": tick_unlocked,
        "health": health_for_balance(usdt_balance_cents),
        "funding_target_usdt": FUNDING_TARGET_USDT,
        "monthly_in_usdt": cents_to_dollars(monthly_in_cents),
        "monthly_out_usdt": cents_to_dollars(monthly_out_cents),
        "value_routes_enabled": value_routes_enabled(),
    }
