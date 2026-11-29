from fastapi import APIRouter
from services.oracle_service import OracleService

router = APIRouter()


@router.get("/current")
async def get_current_prices():
    """
    Retorna el estado actual del oráculo: precio, variación 24h y multiplicador
    para los 15 criptos del juego.
    """
    snapshot = await OracleService.get_current_snapshot()
    return snapshot


@router.get("/multipliers")
async def get_multipliers():
    """
    Retorna solo los multiplicadores activos (lo que usa el motor de batalla).
    El frontend puede mostrarlo en las Barracas junto a cada stat.
    La forma NO cambia (dict plano símbolo→multiplicador): el frontend
    la itera en renderTicker. La señal de frescura vive en
    /multipliers/meta (arreglo auditoría run-2, M19).
    """
    return OracleService.get_cached_multipliers()


@router.get("/multipliers/meta")
async def get_multipliers_meta():
    """
    Multiplicadores + frescura (arreglo auditoría run-2,
    oracle-multipliers-stale): last_updated_at (ISO UTC o null si
    nunca se refrescó en este proceso) y stale (True si la última
    actualización tiene más de ORACLE_REFRESH_SECONDS). Si la cache
    está vacía o vieja, se intenta el snapshot de Mongo antes de
    servir 1.0 por defecto.
    """
    return await OracleService.get_multipliers_with_meta()
