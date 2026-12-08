"""
CandleClash Backend — FastAPI
Autoridad del servidor: todos los cálculos ocurren aquí, nunca en el cliente.
"""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from contextlib import asynccontextmanager
import asyncio

from database import connect_db, close_db
from routers import auth, gladiators, battle, coliseum, forge, market, oracle, missions, boxes, treasury
from services.oracle_service import OracleService
from config import settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup y shutdown del servidor."""
    await connect_db()
    # Iniciar el oráculo de precios en background
    oracle_task = asyncio.create_task(OracleService.run_forever())
    yield
    oracle_task.cancel()
    await close_db()


app = FastAPI(
    title="CandleClash API",
    version="1.0.0",
    description="Backend del Web3 Auto-Battler CandleClash",
    lifespan=lifespan,
    # Auditoría 2026-12-08 (docs-publicos): /docs, /redoc y
    # /openapi.json estaban abiertos en producción y documentaban
    # todas las rutas. Apagados por defecto; para explorar la API
    # en un entorno concreto, poner ENABLE_API_DOCS=true.
    docs_url="/docs" if settings.ENABLE_API_DOCS else None,
    redoc_url="/redoc" if settings.ENABLE_API_DOCS else None,
    openapi_url="/openapi.json" if settings.ENABLE_API_DOCS else None,
)


# ── Cabeceras de seguridad (auditoría 2026-12-08) ────────────────────────
# El backend no enviaba NINGUNA: ni HSTS, ni nosniff, ni
# X-Frame-Options (verificado en vivo con curl -I). La API solo
# devuelve JSON, así que la CSP es restrictiva (default-src 'none').
# Cuando /docs está activado (ENABLE_API_DOCS=true) la CSP se omite,
# porque Swagger UI carga su JS desde CDN y la CSP lo bloquearía.
class _SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers["Strict-Transport-Security"] = (
            "max-age=63072000; includeSubDomains")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = (
            "strict-origin-when-cross-origin")
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=()")
        if not settings.ENABLE_API_DOCS:
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; frame-ancestors 'none'")
        return response


app.add_middleware(_SecurityHeadersMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Rutas
app.include_router(auth.router,       prefix="/api/auth",       tags=["Auth"])
app.include_router(gladiators.router, prefix="/api/gladiators", tags=["Gladiadores"])
app.include_router(battle.router,     prefix="/api/battle",     tags=["Batalla"])
app.include_router(coliseum.router,   prefix="/api/battle/coliseum", tags=["Coliseo"])
app.include_router(forge.router,      prefix="/api/forge",      tags=["Forja"])
app.include_router(market.router,     prefix="/api/market",     tags=["Mercado"])
app.include_router(boxes.router,      prefix="/api/market",     tags=["Mercado"])
app.include_router(treasury.router,   prefix="/api/treasury",   tags=["Tesorería"])
app.include_router(missions.router,   prefix="/api/missions",   tags=["Misiones"])
app.include_router(oracle.router,     prefix="/api/oracle",     tags=["Oráculo"])


@app.get("/")
async def root():
    return {"status": "CandleClash API online", "version": "1.0.0"}
