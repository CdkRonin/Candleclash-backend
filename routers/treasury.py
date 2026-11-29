"""Tesorería — CandleClash (economía v2, 2026-11-28).

GET /api/treasury/status: saldo en USDT, $TICK en circulación
(con y sin candado), salud (ok/low/critical), objetivo de fondeo
($8,000) e ingresos/egresos del mes UTC en curso. Ver
services/treasury_service.py.
"""

from fastapi import APIRouter, Depends

from routers.auth import get_current_user
from services.rate_limit import wallet_rate_limit
from services.treasury_service import get_status
from database import get_db

router = APIRouter()


@router.get("/status")
async def treasury_status(
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(20, 60, "treasury")),
):
    """Estado de la tesorería del juego (lectura con sesión).
    Límite 20/min por wallet (arreglo auditoría run-2, M24: antes
    sin límite, y cada lectura escaneaba usuarios y eventos)."""
    db = get_db()
    return await get_status(db)
