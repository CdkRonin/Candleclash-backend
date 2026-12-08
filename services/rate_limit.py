"""
Límites de velocidad en memoria — CandleClash.

Sin Redis ni servicios nuevos: una sola instancia de Render gratis,
así que un diccionario en memoria basta. Ventana deslizante por clave
(ruta + wallet o IP). Cuando se supera el límite, la petición recibe
429 con un mensaje claro; el juego sigue igual para un humano normal.

Límites (por minuto, salvo que se diga otra cosa):
- nonce:  10 por wallet+IP — un login pide un nonce; 10 es de sobra.
- login:  30 por IP — no hay contraseñas que adivinar (firma ECDSA);
  el freno anti-abuso real es el nonce por wallet. 30/min frena
  martilleo sin molestar a un humano.
- mint:   5 por wallet — el límite total es 2 gratis por wallet.
- fight:  30 por wallet — la energía (10) limita mucho antes.
- pack:   5 por wallet — 1 reclamo por cuenta en total.
- forge:  20 por wallet — ascender/alimentar/renacer.
- market: 20 por wallet — listar, comprar, tick buy/sell.
- missions: 10 por wallet — reclamar misiones.

Nota: la clave usa la wallet cuando hay sesión (dependencia
get_current_user) y la IP en auth. La IP se lee de X-Forwarded-For
(Render está detrás de un proxy) o de client.host.
"""
import time
from collections import deque

from fastapi import HTTPException, Request, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

_bearer = HTTPBearer(auto_error=False)

_buckets: dict[str, deque] = {}
# Tope de cubos en memoria (arreglo auditoría run-2,
# rate-limit-buckets-unbounded): sin tope, cada wallet/IP nueva
# creaba un cubo que nunca se borraba (los timestamps viejos solo
# se limpiaban al reutilizar LA MISMA clave).
_MAX_BUCKETS = 5000


def _client_ip(request: Request) -> str:
    # Auditoría 2026-12-08 (rate-limit-xff-spoof): antes se tomaba el
    # PRIMER elemento de X-Forwarded-For, que lo escribe el propio
    # cliente: rotando ese valor se saltaba el límite por IP por
    # completo (verificado en vivo: 35 logins con XFF rotativo y
    # ningún 429, mientras que con XFF fijo el 429 llegaba al 31º).
    # Cloudflare (delante de Render) SOBRESCRIBE CF-Connecting-IP con
    # la IP real del cliente, así que esa cabecera no se puede
    # falsificar a través de Cloudflare y es la fuente fiable. Sin
    # ella (desarrollo local), se mantiene el comportamiento anterior.
    cf_ip = request.headers.get("cf-connecting-ip")
    if cf_ip:
        return cf_ip.strip()
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _sweep_stale_buckets(now: float, window_seconds: int):
    """Borra cubos cuyo timestamp más reciente ya expiró; si aún
    quedan demasiados (todos activos), expulsa los más viejos
    primero. Expulsar un cubo activo le regala al usuario una
    ventana limpia: es el precio de acotar la memoria sin Redis.
    Solo se llama cuando el dict supera el tope."""
    stale = [k for k, b in _buckets.items()
             if not b or b[-1] <= now - window_seconds]
    for k in stale:
        _buckets.pop(k, None)
    if len(_buckets) > _MAX_BUCKETS:
        oldest = sorted(
            _buckets.items(),
            key=lambda kv: kv[1][-1] if kv[1] else 0,
        )
        for k, _b in oldest[:len(_buckets) - _MAX_BUCKETS]:
            _buckets.pop(k, None)


def allow(key: str, limit: int, window_seconds: int) -> bool:
    """True si la petición cabe en la ventana; False si supera el límite."""
    now = time.monotonic()
    bucket = _buckets.get(key)
    if bucket is None:
        bucket = deque()
        _buckets[key] = bucket
    while bucket and bucket[0] <= now - window_seconds:
        bucket.popleft()
    if not bucket:
        # Sin entradas vivas: el cubo se recrea limpio en vez de
        # dejar un deque con timestamps muertos.
        bucket = deque()
        _buckets[key] = bucket
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    if len(_buckets) > _MAX_BUCKETS:
        _sweep_stale_buckets(now, window_seconds)
    return True


def _too_many():
    return HTTPException(
        status_code=429,
        detail="Demasiadas peticiones. Espera unos segundos e inténtalo de nuevo.",
        headers={"Retry-After": "60"},
    )


def ip_rate_limit(limit: int, window_seconds: int, scope: str):
    """Dependencia FastAPI: límite por IP (endpoints sin sesión)."""

    async def _dep(request: Request):
        if not allow(f"{scope}:{_client_ip(request)}", limit, window_seconds):
            raise _too_many()

    return _dep


def wallet_rate_limit(limit: int, window_seconds: int, scope: str):
    """Dependencia FastAPI: límite por wallet (endpoints con sesión).
    Decodifica el JWT aquí mismo (sin importar routers.auth, para no
    crear un import circular). Sin JWT válido no limita: es
    get_current_user quien responde 401."""

    async def _dep(
        credentials: HTTPAuthorizationCredentials = Depends(_bearer),
    ):
        if not credentials:
            return
        try:
            from services.auth_service import decode_jwt

            wallet = decode_jwt(credentials.credentials)["sub"]
        except Exception:
            return
        if not allow(f"{scope}:{str(wallet).lower()}", limit, window_seconds):
            raise _too_many()

    return _dep


def wallet_ip_rate_limit(limit: int, window_seconds: int, scope: str):
    """Dependencia FastAPI: límite por wallet+IP (nonce: el wallet viene
    en la ruta y aún no hay sesión). La wallet se valida ANTES de
    crear el cubo (arreglo auditoría run-2): una cadena inválida no
    debe crear entradas en el diccionario ni llegar a la BD."""

    async def _dep(request: Request, wallet_address: str):
        from services.auth_service import is_valid_wallet

        if not is_valid_wallet(wallet_address):
            raise HTTPException(
                status_code=400, detail="Dirección de wallet inválida")
        key = f"{scope}:{wallet_address.lower()}:{_client_ip(request)}"
        if not allow(key, limit, window_seconds):
            raise _too_many()

    return _dep
