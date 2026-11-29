"""Kill-switch de las rutas de valor — CandleClash (arreglo 1, 2026-11-29).

Variable de entorno VALUE_ROUTES_ENABLED (config.py, settings):
por defecto ON (economía activa). Acepta "true" / "1" / "yes"
(insensible a mayúsculas) como ON; CUALQUIER otro valor es OFF.
Se lee en arranque (Render reinicia al cambiar env vars, así que
leerla en arranque basta); los tests la cambian en caliente
poniendo settings.VALUE_ROUTES_ENABLED.

Cuando está OFF, las rutas que mueven valor devuelven HTTP 503
con mensaje claro en español. El servidor rechaza la llamada;
no basta esconder botones en el frontend.

Rutas cubiertas (ni una más, ni una menos):
- POST /api/market/tick/buy, /tick/sell, /tick/sell-window
- POST /api/market/list, /buy/{listing_id}, DELETE /listings/{id}
- POST /api/market/boxes/buy
- POST /api/market/packs/recluta
- POST /api/forge/ascend, /feed, /rebirth
- POST /api/battle/duel/start con paid=true (duelo con entrada)
- POST /api/battle/coliseum/enter
- Cierre del coliseo: con OFF no se acreditan premios ni la
  comisión de la casa (el cierre queda en estado "closing" y se
  reanuda al volver a ON).
- Recompensas del duelo con entrada: con OFF no se acredita el
  premio al terminar el duelo.

NO bloquea: batallas gratis, duelo gratis (práctica/táctico y
automático), misiones, /me, GET de cajas, GET /api/treasury/status,
oráculo.
"""

from fastapi import HTTPException

from config import settings

PAUSED_DETAIL = (
    "Economía pausada: las rutas de valor están desactivadas "
    "temporalmente."
)


def value_routes_enabled() -> bool:
    """True si la economía está activa (ON por defecto)."""
    raw = settings.VALUE_ROUTES_ENABLED
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("true", "1", "yes")


def require_value_routes():
    """Dependencia FastAPI: 503 si el kill-switch está OFF."""
    if not value_routes_enabled():
        raise HTTPException(status_code=503, detail=PAUSED_DETAIL)
    return True
