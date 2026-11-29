"""Tesorería del juego — CandleClash (economía v2, 2026-11-28).

La tesorería es el libro contable en USDT del juego (todavía
interno, sin multisig on-chain: eso es fase posterior con los
depósitos). Empieza en $0 y crece con los ingresos del juego;
los retiros de $TICK la vacían. Si el fondeo no está completo
cuando los usuarios retiran, IGUAL se les deja retirar (decisión
2026-11-28 17:42); el endpoint /api/treasury/status existe para
monitorear que no se vacíe.

Ingresos (+) / egresos (−), todos en USDT:
- Compra de $TICK con USDT: +USDT gastado.
- Pack Recluta cobrado de verdad: +15 USDT (el reclamo beta
  gratis suma 0).
- Comisión de la casa del duelo: 2 $TICK = +0.16 USDT por duelo
  pagado con ganador (en empate no hay bote: 0).
- Comisión del coliseo: 10% del pozo en $TICK × 0.08.
- Comisión 5% del mercado P2P: +fee en USDT de la venta.
- Ventas de $TICK (normal y con ventana): −USDT pagado.

Modelo: colección `treasury` con UN documento
{treasury_id: "main", usdt_balance} y colección
`treasury_events` con un evento por movimiento (fecha, delta,
reason, ref, balance_after). El saldo se actualiza con $inc
atómico (find_one_and_update con upsert); el evento es un
registro secundario: si falla, solo queda en el log.

`record_safe` es la vía que usan los routers/servicios: nunca
rompe la operación principal si la tesorería falla.
"""

import logging
from datetime import datetime

from pymongo import ReturnDocument

from config import settings

logger = logging.getLogger(__name__)

TREASURY_ID = "main"
FUNDING_TARGET_USDT = settings.TREASURY_FUNDING_TARGET_USDT  # 8000


def _month_str(now: datetime = None) -> str:
    return (now or datetime.utcnow()).strftime("%Y-%m")


def health_for_balance(usdt_balance: float) -> str:
    """Salud de la tesorería: ok si > 100 USDT, low si > 0,
    critical si <= 0 (vacía o en negativo: se sigue dejando
    retirar, pero hay que fondear)."""
    if usdt_balance > 100:
        return "ok"
    if usdt_balance > 0:
        return "low"
    return "critical"


async def record(db, delta_usdt: float, reason: str, ref: str) -> float:
    """Registra un movimiento en la tesorería. Devuelve el saldo
    resultante. `delta_usdt` positivo = ingreso, negativo = egreso.
    El $inc es atómico; el evento se inserta después con el saldo
    resultante (si el evento falla, el saldo ya está aplicado y
    solo queda en el log)."""
    delta = round(float(delta_usdt), 2)
    if delta == 0:
        doc = await db.treasury.find_one({"treasury_id": TREASURY_ID})
        return float(doc["usdt_balance"]) if doc else 0.0
    now = datetime.utcnow()
    doc = await db.treasury.find_one_and_update(
        {"treasury_id": TREASURY_ID},
        {"$inc": {"usdt_balance": delta},
         "$setOnInsert": {"treasury_id": TREASURY_ID}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    balance_after = float(doc.get("usdt_balance", 0.0))
    try:
        await db.treasury_events.insert_one({
            "date": now.date().isoformat(),
            "month": now.strftime("%Y-%m"),
            "delta_usdt": delta,
            "reason": reason,
            "ref": ref,
            "balance_after": balance_after,
            "created_at": now,
        })
    except Exception as e:
        logger.warning("tesorería: no se pudo registrar el evento "
                       "%s %s: %s", reason, ref, e)
    return balance_after


async def record_safe(db, delta_usdt: float, reason: str, ref: str):
    """Como record(), pero nunca lanza: la tesorería es contabilidad
    secundaria y no debe romper la operación principal (venta,
    duelo, coliseo) si algo falla."""
    try:
        return await record(db, delta_usdt, reason, ref)
    except Exception as e:
        logger.warning("tesorería: no se pudo registrar %s %s "
                       "(%.2f USDT): %s", reason, ref, delta_usdt, e)
        return None


async def get_status(db) -> dict:
    """Estado de la tesorería para GET /api/treasury/status.

    `tick_locked_circulating` / `tick_unlocked_circulating` son la
    suma de los cubos de todos los usuarios (el $TICK que existe
    dentro del juego). `monthly_in_usdt` / `monthly_out_usdt` son
    los ingresos y egresos del mes UTC en curso, sumados de
    treasury_events.
    """
    doc = await db.treasury.find_one({"treasury_id": TREASURY_ID})
    usdt_balance = float(doc["usdt_balance"]) if doc else 0.0
    tick_locked = 0
    tick_unlocked = 0
    async for u in db.users.find(
            {}, {"tick_locked": 1, "tick_unlocked": 1}):
        tick_locked += int(u.get("tick_locked") or 0)
        tick_unlocked += int(u.get("tick_unlocked") or 0)
    month = _month_str()
    monthly_in = 0.0
    monthly_out = 0.0
    cursor = db.treasury_events.find({"month": month}, {"delta_usdt": 1})
    async for ev in cursor:
        delta = float(ev.get("delta_usdt", 0.0))
        if delta > 0:
            monthly_in += delta
        else:
            monthly_out += -delta
    return {
        "usdt_balance": round(usdt_balance, 2),
        "tick_locked_circulating": tick_locked,
        "tick_unlocked_circulating": tick_unlocked,
        "health": health_for_balance(usdt_balance),
        "funding_target_usdt": FUNDING_TARGET_USDT,
        "monthly_in_usdt": round(monthly_in, 2),
        "monthly_out_usdt": round(monthly_out, 2),
    }
