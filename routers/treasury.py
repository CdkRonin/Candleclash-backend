"""Tesorería — CandleClash (economía v2, 2026-11-28).

GET /api/treasury/status: saldo en USDT, $TICK en circulación
(con y sin candado), salud (ok/low/critical), objetivo de fondeo
($8,000) e ingresos/egresos del mes UTC en curso. Ver
services/treasury_service.py.
"""

from fastapi import APIRouter, Depends

from routers.auth import get_current_user
from services.treasury_service import get_status
from database import get_db

router = APIRouter()


@router.get("/status")
async def treasury_status(wallet: str = Depends(get_current_user)):
    """Estado de la tesorería del juego (lectura con sesión)."""
    db = get_db()
    return await get_status(db)
