from pydantic_settings import BaseSettings
from typing import List


class Settings(BaseSettings):
    # MongoDB
    MONGODB_URL: str = "mongodb+srv://user:pass@cluster.mongodb.net"
    DB_NAME: str = "candleclash"

    # JWT
    SECRET_KEY: str = "change-this-in-production"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 días
    LOGIN_MESSAGE_MAX_AGE_MINUTES: int = 10  # el mensaje de firma caduca a los 10 min
    # EIP-712 (arreglo auditoría 2026-11-29): el dominio de firma
    # tipada del login. chainId 137 = Polygon, la cadena del juego.
    # Cuando se despliegue el contrato real, su dirección va como
    # verifyingContract del dominio (ver services/auth_service.py).
    EIP712_CHAIN_ID: int = 137

    # CoinGecko
    COINGECKO_API_KEY: str = ""          # Vacío = free tier (50 req/min)
    ORACLE_REFRESH_SECONDS: int = 14400  # 4 horas

    # Polygon / Web3
    POLYGON_RPC_URL: str = "https://polygon-rpc.com"
    NFT_CONTRACT_ADDRESS: str = ""
    TICK_CONTRACT_ADDRESS: str = ""
    MARKET_CONTRACT_ADDRESS: str = ""
    GAME_WALLET_PRIVATE_KEY: str = ""   # Wallet del servidor para firmar txs

    # Economía
    TICK_BUY_RATE: float = 10.0     # 1 USDT = 10 $TICK
    TICK_SELL_RATE: float = 0.08    # 10 $TICK = 0.80 USDT
    # Kill-switch de las rutas de valor (arreglo auditoría 1,
    # 2026-11-29): VALUE_ROUTES_ENABLED=true (defecto, ON) /
    # "false" (OFF). Acepta "true"/"1"/"yes" como ON (insensible
    # a mayúsculas); cualquier otro valor es OFF. Se lee en
    # arranque; en Render, cambiar la variable reinicia el
    # servicio. Con OFF, las rutas que mueven valor devuelven
    # 503. Ver services/kill_switch.py.
    VALUE_ROUTES_ENABLED: str = "true"
    # Venta de $TICK (decisiones 2026-11-26 / 2026-11-27 / 2026-11-28):
    # el $TICK SIN CANDADO (comprado o ganado en duelo/coliseo) se
    # vende libre, sin tope; el $TICK CON CANDADO (farmeado) se vende
    # con mínimo de 20 $TICK por venta y SIN tope diario de retiro
    # (decisión 2026-11-28: solo el mínimo; lo que farmeen al día es
    # su tope). La ventana mensual de 500 sigue siendo un proceso
    # aparte (POST /api/market/tick/sell-window). Ver
    # services/tick_service.py.
    TICK_MIN_SALE: int = 20            # Mínimo $TICK por venta normal
    TICK_WINDOW_MIN_SALE: int = 10     # Mínimo $TICK por venta con ventana
    TICK_EARNED_MONTHLY_WINDOW: int = 500  # $TICK con candado extra vendible al mes
    FORGE_ASCEND_COST: int = 50     # $TICK para ascender rareza
    FORGE_FEED_COST: int = 0        # Gratis alimentar (solo NFT sacrificio)
    REBIRTH_COST: int = 100         # $TICK para renacimiento
    # Duelo táctico con entrada (decisión 2026-11-26): el jugador paga
    # 10 $TICK; si gana recibe 18 (pozo conceptual de 20, la casa se
    # queda 2 = 10%); si empata se le devuelven los 10; si pierde, 0.
    DUEL_ENTRY_TICK: int = 10       # Entrada del duelo con premio
    DUEL_WIN_PRIZE_TICK: int = 18   # Premio al ganador del duelo pagado
    # Coliseo táctico (decisión 2026-11-26): evento de 24 h, cupo 50,
    # entrada 10 $TICK, premio al top 10. La casa se queda el 10% del
    # pozo; el resto se reparte con las fracciones exactas de abajo
    # (para 50 jugadores el pozo de premios es 450 y da
    # 120/80/60/50/40/30/20/20/20/10).
    COLISEUM_DURATION_SECONDS: int = 86400  # 24 h por evento
    COLISEUM_MAX_PLAYERS: int = 50
    COLISEUM_ENTRY_TICK: int = 10
    COLISEUM_HOUSE_PCT: float = 0.10
    COLISEUM_PRIZE_SHARES: list = [
        (4, 15), (8, 45), (2, 15), (1, 9), (4, 45),
        (1, 15), (2, 45), (2, 45), (2, 45), (1, 45),
    ]
    MARKET_FEE_PCT: float = 0.05    # 5% plataforma en ventas P2P

    # Paquete Recluta (primera vez, 1 por cuenta): 5 NFTs + 100 $TICK,
    # el primero en Lv25. El cobro es 15 USDT del saldo del servidor
    # cuando lo hay; sin depósitos todavía, el reclamo es beta (gratis)
    # y queda registrado en el log del endpoint.
    PACK_RECLUTA_PRICE_USDT: float = 15.0
    PACK_RECLUTA_COUNT: int = 5
    PACK_RECLUTA_TICK_BONUS: int = 100

    # Tesorería del juego (economía v2, 2026-11-28): empieza en $0 y
    # crece con los ingresos del juego (compra de $TICK, pack,
    # comisiones). Objetivo: ~$80 por usuario (un mes de drenaje
    # máximo). Ver services/treasury_service.py.
    TREASURY_FUNDING_TARGET_USDT: float = 8000.0

    # Misiones diarias (día UTC, como el resto del servidor).
    # Economía v2 (2026-11-28): SOLO XP, nada de $TICK.
    # 'verified': True = el servidor comprueba el progreso con sus
    # propios datos antes de pagar. 'boxes' ya es verificable: las
    # cajas son reales (routers/boxes.py) y se cuentan las compras
    # de hoy en la colección box_purchases.
    # Premios XP calibrados con la curva del código (80*(nivel**1.35)
    # por nivel; XP_WIN=40 por victoria en batalla automática):
    #   battles (ganar 3): 120 XP = 3× XP_WIN (~1.5 niveles en Nv1,
    #     ~7% de un nivel en Nv10, ~2% en Nv25).
    #   forge (usar 1 vez): 80 XP = 2× XP_WIN.
    #   boxes (abrir 1): 40 XP = 1× XP_WIN.
    # Las 3 juntas dan 240 XP/día ≈ 6 victorias. El XP se acredita
    # al gladiador que elija el jugador (o al de menor nivel).
    MISSIONS: dict = {
        "battles": {"label": "Ganar 3 batallas", "target": 3, "reward_xp": 120, "verified": True},
        "boxes":   {"label": "Abrir 1 caja",     "target": 1, "reward_xp": 40,  "verified": True},
        "forge":   {"label": "Usar la Forja",    "target": 1, "reward_xp": 80,  "verified": True},
    }

    # Cajas reales (economía v2, 2026-11-28; precios en $TICK según
    # modelo-numeros-tick-v2.md: 1 USDT = 10 $TICK). El precio en USD
    # es solo referencia para la UI. 'gladiators': cuántos NFTs trae;
    # 'legendary_guaranteed': legendarios con rareza directa;
    # 'legendary_lineages': None = linaje aleatorio uniforme, o lista
    # de linajes entre los que se sortea cada legendario garantizado;
    # 'free_recruits': la compra (primera vez por cuenta) desbloquea
    # los 2 reclutas gratis del mint.
    BOXES: dict = {
        "basica":       {"name": "Básica",    "price_tick": 40,   "price_usd": 4.0,
                         "gladiators": 1,  "legendary_guaranteed": 0,
                         "legendary_lineages": None, "free_recruits": False},
        "escuadron":    {"name": "Escuadrón", "price_tick": 100,  "price_usd": 10.0,
                         "gladiators": 5,  "legendary_guaranteed": 0,
                         "legendary_lineages": None, "free_recruits": True},
        "batallon":     {"name": "Batallón",  "price_tick": 250,  "price_usd": 25.0,
                         "gladiators": 8,  "legendary_guaranteed": 0,
                         "legendary_lineages": None, "free_recruits": True},
        "ballena":      {"name": "Ballena",   "price_tick": 500,  "price_usd": 50.0,
                         "gladiators": 16, "legendary_guaranteed": 1,
                         "legendary_lineages": None, "free_recruits": True},
        "ballena_plus": {"name": "Ballena+",  "price_tick": 1000, "price_usd": 100.0,
                         "gladiators": 32, "legendary_guaranteed": 2,
                         "legendary_lineages": ["BTC", "ETH"], "free_recruits": True},
    }
    # Orden de tiers (de menor a mayor): la mejor caja del usuario
    # marca su tope diario de farmeo y solo sube, nunca baja.
    BOX_TIER_ORDER: list = ["basica", "escuadron", "batallon", "ballena", "ballena_plus"]
    # Tope diario de farmeo de $TICK CON CANDADO por victoria en
    # batalla automática gratis, según la mejor caja del usuario
    # (modelo-numeros-tick-v2.md). Sin caja: 0 (cuenta nueva sin
    # gladiadores); cuentas existentes con gladiadores pero sin caja:
    # tope de Básica (5/día) — decisión del coordinador 2026-11-28.
    FARM_CAP_BY_TIER: dict = {
        "basica": 5, "escuadron": 8, "batallon": 12,
        "ballena": 16, "ballena_plus": 20,
    }

    # Energía (batallas): tope 10, 1 por batalla, regenera 1 cada 30 min.
    ENERGY_MAX: int = 10
    ENERGY_REGEN_SECONDS: int = 1800
    ENERGY_PER_BATTLE: int = 1

    # CORS
    ALLOWED_ORIGINS: List[str] = [
        "https://candleclash.vercel.app",
        "http://localhost:3000",
        "http://localhost:8080",
    ]

    # Documentación OpenAPI (/docs, /redoc, /openapi.json).
    # Auditoría 2026-12-08 (docs-publicos): estaba abierta en
    # producción. Apagada por defecto; activar solo donde haga falta
    # con ENABLE_API_DOCS=true (nunca en producción salvo para
    # depurar, y volver a apagar después).
    ENABLE_API_DOCS: bool = False

    class Config:
        env_file = ".env"


settings = Settings()


# ── Fail-fast de configuración ──────────────────────────────────────────────
# El servidor NO arranca con secretos de ejemplo: si SECRET_KEY es la de
# ejemplo (o está vacía) o MONGODB_URL es el placeholder, fallar con un
# error claro en vez de arrancar inseguro. En local el .env válido
# (nunca se sube: está en .gitignore) pone los valores reales; en
# Render los ponen las variables de entorno. Sin esto, un despliegue
# sin variables arrancaba con la clave JWT pública del ejemplo y una
# URL de Mongo que no existe.
if not settings.SECRET_KEY or settings.SECRET_KEY == "change-this-in-production":
    raise RuntimeError(
        "SECRET_KEY no válida: configura una SECRET_KEY real "
        "(variable de entorno o .env). El valor de ejemplo "
        "'change-this-in-production' no se permite."
    )
# Arreglo auditoría run-2 (config:fail-fast-no-secret-strength-check):
# una clave corta o de diccionario es tan insegura como la de ejemplo:
# HS256 con una clave de 1 carácter se rompe por fuerza bruta y un
# JWT firmado con ella se falsifica. Exigir al menos 32 caracteres
# (generar con secrets.token_hex(32)) y rechazar las débiles conocidas.
# ¡ANTES DE APLICAR ESTE PARCHE!: confirmar que la SECRET_KEY
# desplegada en Render tiene ≥32 caracteres; si es corta, rotarla
# primero — con este parche el servidor NO arranca con una clave corta.
if len(settings.SECRET_KEY) < 32 or settings.SECRET_KEY.lower() in (
    "secret", "password", "12345678",
):
    raise RuntimeError(
        "SECRET_KEY demasiado débil: debe tener al menos 32 caracteres "
        "(genera una con secrets.token_hex(32)) y no ser una clave "
        "conocida. Rota la clave desplegada antes de aplicar este cambio."
    )
if not settings.MONGODB_URL or settings.MONGODB_URL == "mongodb+srv://user:pass@cluster.mongodb.net":
    raise RuntimeError(
        "MONGODB_URL no válida: configura la URL real de MongoDB Atlas "
        "(variable de entorno o .env). El placeholder del ejemplo no se permite."
    )

# ── Validación del catálogo de cajas (fail-fast) ──────────────────────────
# Arreglo auditoría run-2 (boxes-catalogue-unvalidated-config-500):
# una entrada de BOXES incompleta o con tipos malos tumbaba el
# catálogo (500 en GET /api/market/boxes) y la compra (KeyError).
# El servidor no arranca con un catálogo roto: se valida aquí.
for _box_id, _box in settings.BOXES.items():
    if not isinstance(_box, dict):
        raise RuntimeError(f"BOXES[{_box_id!r}] no es un dict")
    for _key, _types in (
        ("name", (str,)),
        ("price_tick", (int,)),
        ("price_usd", (int, float)),
        ("gladiators", (int,)),
        ("legendary_guaranteed", (int,)),
        ("free_recruits", (bool,)),
    ):
        if _key not in _box or not isinstance(_box[_key], _types):
            raise RuntimeError(
                f"BOXES[{_box_id!r}][{_key!r}] falta o tiene tipo inválido")
    if isinstance(_box["price_tick"], bool) or _box["price_tick"] <= 0:
        raise RuntimeError(f"BOXES[{_box_id!r}]['price_tick'] debe ser > 0")
    if _box["gladiators"] <= 0 or _box["legendary_guaranteed"] < 0:
        raise RuntimeError(
            f"BOXES[{_box_id!r}] tiene gladiators/legendary_guaranteed inválidos")
    _ll = _box.get("legendary_lineages")
    if _ll is not None and (
            not isinstance(_ll, list)
            or not all(isinstance(_x, str) for _x in _ll)):
        raise RuntimeError(
            f"BOXES[{_box_id!r}]['legendary_lineages'] debe ser None o "
            f"lista de strings")
    if _box_id not in settings.BOX_TIER_ORDER:
        raise RuntimeError(
            f"BOXES[{_box_id!r}] no está en BOX_TIER_ORDER")
for _tier in settings.BOX_TIER_ORDER:
    if _tier not in settings.FARM_CAP_BY_TIER:
        raise RuntimeError(
            f"FARM_CAP_BY_TIER no cubre el tier {_tier!r}")


# ── Mapeo cripto → atributo ──────────────────────────────────────────────────
# Cada cripto impacta UN atributo específico del NFT que la lleva como linaje.
# El bono = variación % a 24h × sensibilidad (0.5), clampeado a ±20%.
CRYPTO_ATTRIBUTE_MAP = {
    "BTC":  {"attribute": "atq_fisico",   "tier": "Legendario", "sensitivity": 0.5},
    "ETH":  {"attribute": "vida",         "tier": "Legendario", "sensitivity": 0.5},
    "SOL":  {"attribute": "vel_ataque",   "tier": "Epico",      "sensitivity": 0.5},
    "BNB":  {"attribute": "defensa",      "tier": "Epico",      "sensitivity": 0.5},
    "XRP":  {"attribute": "prioridad",    "tier": "Epico",      "sensitivity": 0.4},
    "DOGE": {"attribute": "recuperacion", "tier": "Epico",      "sensitivity": 0.5},
    "ADA":  {"attribute": "prob_critico", "tier": "Comun",      "sensitivity": 0.2},
    "LINK": {"attribute": "critico",      "tier": "Comun",      "sensitivity": 0.3},
    "AVAX": {"attribute": "atq_magico",   "tier": "Epico",      "sensitivity": 0.4},
    "TRX":  {"attribute": "def_magica",   "tier": "Comun",      "sensitivity": 0.3},
    "SHIB": {"attribute": "reflejo",      "tier": "Comun",      "sensitivity": 0.3},
    "LTC":  {"attribute": "vel_recup",    "tier": "Comun",      "sensitivity": 0.3},
    "DOT":  {"attribute": "prob_reflejo", "tier": "Comun",      "sensitivity": 0.2},
    "SUI":  {"attribute": "prob_bloqueo", "tier": "Comun",      "sensitivity": 0.2},
    # XAU (oro): su precio en Binance viene de PAXG (PAX Gold, oro
    # tokenizado que sigue al oro); en CoinGecko el respaldo es "gold".
    "XAU":  {"attribute": "bloqueo",      "tier": "Comun",      "sensitivity": 0.2},
}

# ── Desbloqueo de stats por nivel ─────────────────────────────────────────
# Los 15 stats del gladiador, uno por cada una de las 15 criptos del
# oráculo (CRYPTO_ATTRIBUTE_MAP): cada linaje sube UN stat con el precio
# en vivo de su cripto, y cada stat se DESBLOQUEA a un nivel (máx. 50).
# Por debajo de su nivel, el stat vale 0 en compute_stats: no existe en
# la pelea. Antes solo defensa (Nv10) y vel_ataque (Nv25) estaban
# bloqueados; los otros 7 stats que la batalla no leía (atq_magico,
# def_magica, recuperacion, vel_recup, prioridad, critico, bloqueo)
# se calculaban desde Nv1 sin hacer nada. Ahora cada uno tiene su nivel
# y su efecto en el motor (services/battle_service.py), así que subir de
# nivel desbloquea mecánicas nuevas. La escalera se midió con la
# auditoría de balance: prob_bloqueo y reflejo quedan en Nv1 porque son
# el kit defensivo base (bloquearlos a Nv5 dejaba al Orco en 90% en Nv1),
# y atq_magico (Nv30) llega antes que def_magica (Nv35) para que haya
# una ventana en la que la magia pega sin resistencia.
#   Nv 1: vida (ETH), atq_fisico (BTC), prob_critico (ADA),
#         prob_bloqueo (SUI), reflejo (SHIB) — el kit base
#   Nv 5: prob_reflejo (DOT) — el reflejo entra en juego
#   Nv10: defensa (BNB) — ya existía
#   Nv15: critico (LINK) — los críticos pegan más fuerte
#   Nv20: prioridad (XRP) — decide quién pega primero en empates
#   Nv25: vel_ataque (SOL) — ya existía
#   Nv30: atq_magico (AVAX) — ataques mágicos
#   Nv35: def_magica (TRX) — resistencia a la magia
#   Nv40: bloqueo (XAU) — reducción fija por golpe
#   Nv45: recuperacion (DOGE) — regenerar vida cada ronda
#   Nv50: vel_recup (LTC) — las habilidades se recargan más rápido
STAT_UNLOCK_LEVEL = {
    "vida": 1, "atq_fisico": 1, "prob_critico": 1,
    "prob_bloqueo": 1, "reflejo": 1,
    "prob_reflejo": 5,
    "defensa": 10,
    "critico": 15,
    "prioridad": 20,
    "vel_ataque": 25,
    "atq_magico": 30,
    "def_magica": 35,
    "bloqueo": 40,
    "recuperacion": 45,
    "vel_recup": 50,
}


# ── Modificadores por raza ──────────────────────────────────────────────────
# Cada raza sube 2 stats y baja 1, para que ninguna domine en todo y cada
# jugador pueda armar su build. Los valores son multiplicadores sobre el stat
# base (1.20 = +20%, 0.90 = -10%). Humano es la excepción equilibrada.
# Las claves deben coincidir exactamente con los nombres de raza del frontend.
# Los stats no listados quedan en 1.0 (sin cambio). Una raza desconocida
# queda en 1.0 en todo, así los gladiadores viejos siguen funcionando.
RACE_MODIFIERS = {
    # Rebalance 2026-11-25 (auditoría de balance + sistema de desbloqueo):
    # cada raza sube 2 stats que la batalla SÍ usa y baja 1 que también
    # usa, para que la ventaja y la desventaja sean reales. La tabla
    # anterior subía stats que el motor no leía (atq_magico, recuperacion,
    # vel_recup, prioridad, critico, def_magica, bloqueo): el Mediano
    # pagaba -10% de ataque por mejoras fantasma y el H.Lagarto no ganaba
    # nada. Medida en la auditoría (round-robin 200 reps/par, Lv25
    # Bronce): el rango pasó de 23–81% a 34–65% con esta tabla.
    "Humano":     {"vida": 1.10, "atq_fisico": 1.10, "vel_ataque": 0.95},
    "Elfo":       {"vel_ataque": 1.20, "prob_critico": 1.20, "vida": 0.90},
    "Enano":      {"defensa": 1.20, "prob_bloqueo": 1.20, "vel_ataque": 0.90},
    "Orco":       {"atq_fisico": 1.15, "vida": 1.10, "vel_ataque": 0.90},
    "Goblin":     {"vel_ataque": 1.20, "prob_critico": 1.20, "defensa": 0.90},
    "Mediano":    {"prob_reflejo": 1.20, "prob_bloqueo": 1.15, "vel_ataque": 0.95},
    "Gnomo":      {"vel_ataque": 1.20, "prob_critico": 1.20, "defensa": 0.90},
    "Dracónido":  {"atq_fisico": 1.15, "vida": 1.10, "vel_ataque": 0.90},
    "Tiefling":   {"prob_critico": 1.20, "vel_ataque": 1.15, "defensa": 0.90},
    "H.Lagarto":  {"vida": 1.15, "defensa": 1.10, "vel_ataque": 0.90},
    "Tabaxi":     {"vel_ataque": 1.20, "prioridad": 1.15, "defensa": 0.90},
    "Minotauro":  {"vida": 1.20, "atq_fisico": 1.10, "vel_ataque": 0.90},
    "Forjado":    {"defensa": 1.20, "vida": 1.10, "vel_ataque": 0.90},
    "Cíborg":     {"prob_bloqueo": 1.20, "defensa": 1.10, "vel_ataque": 0.95},
    "Alienígena": {"reflejo": 1.20, "prob_critico": 1.20, "defensa": 0.90},
}

# IDs de CoinGecko para cada cripto
COINGECKO_IDS = {
    "BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana",
    "BNB": "binancecoin", "XRP": "ripple", "DOGE": "dogecoin",
    "ADA": "cardano", "LINK": "chainlink", "AVAX": "avalanche-2",
    "TRX": "tron", "SHIB": "shiba-inu", "LTC": "litecoin",
    "DOT": "polkadot", "SUI": "sui", "XAU": "gold",
}

# Pares de Binance (USDT) para cada cripto. Los 15 linajes ya vienen de
# Binance: XAU (oro) usa el par PAXGUSDT (PAX Gold, oro tokenizado cuyo
# precio sigue al oro), porque el oro no cotiza como spot en Binance.
# Los futuros (perpetuos) NO sirven desde Render (EEUU): fapi.binance.com
# responde 451 "restricted location", así que oro/plata como perpetuos no
# son una opción en producción.
BINANCE_SYMBOLS = {
    "BTC": "BTCUSDT", "ETH": "ETHUSDT", "SOL": "SOLUSDT",
    "BNB": "BNBUSDT", "XRP": "XRPUSDT", "DOGE": "DOGEUSDT",
    "ADA": "ADAUSDT", "LINK": "LINKUSDT", "AVAX": "AVAXUSDT",
    "TRX": "TRXUSDT", "SHIB": "SHIBUSDT", "LTC": "LTCUSDT",
    "DOT": "DOTUSDT", "SUI": "SUIUSDT", "XAU": "PAXGUSDT",
}

# Dominios de Binance a probar, en orden. Binance.com restringe IPs de
# EEUU (Render está en Virginia) con 451 "restricted location"; en ese
# caso se prueba Binance.us, que tiene el mismo formato de respuesta.
BINANCE_BASES = ["https://api.binance.com", "https://api.binance.us"]

# Símbolos que solo existen en CoinGecko (no están en BINANCE_SYMBOLS).
# Vacío: los 15 linajes ya vienen de Binance; CoinGecko queda solo como
# respaldo completo de los 15 si Binance no responde.
COINGECKO_ONLY = []

# ── Sorteos de los packs ────────────────────────────────────────────────────
# Fuente única de verdad para el servidor (el frontend replica estas
# tablas en RARITY_ROLL / LINEAGE_TIER_ROLL de index.html). Son DOS
# sorteos independientes por gladiador:
#   1. RARITY_ROLL: la rareza del gladiador (qué tan fuerte es).
#   2. LINEAGE_TIER_ROLL: el tier del linaje (qué cripto sale).
# Las probabilidades de cada tabla suman 100. El pack Batallón garantiza
# 1 NFT de rareza Plata o mejor (sorteo restringido a Plata+).
# El mint gratis NO usa estas tablas: los reclutas gratis son Cobre Lv1.
RARITY_ROLL = [
    ("Cobre", 65.0),
    ("Bronce", 25.0),
    ("Plata", 7.0),
    ("Oro", 2.0),
    ("Diamante", 0.8),
    ("Legendario", 0.2),
]

LINEAGE_TIER_ROLL = [
    ("Comun", 65.0),
    ("Epico", 25.0),
    ("Legendario", 10.0),
]


def roll_from_table(table, value: float) -> str:
    """Devuelve el ítem cuya probabilidad acumulada cubre `value` (0–100).

    Ej.: RARITY_ROLL con value=66 → Bronce (65–90); con 99.9 → Legendario.
    Si el valor cae fuera por redondeo, devuelve el último ítem.
    """
    acc = 0.0
    for name, pct in table:
        acc += pct
        if value < acc:
            return name
    return table[-1][0]


def roll_rarity(value: float) -> str:
    """Rareza sorteada para un gladiador de pack (value: 0–100)."""
    return roll_from_table(RARITY_ROLL, value)


def roll_rarity_plata_plus(value: float) -> str:
    """Rareza sorteada restringida a Plata o mejor (value: 0–10, pesos
    relativos de la tabla: Plata 7, Oro 2, Diamante 0.8, Legendario 0.2).
    Es la garantía del pack Batallón."""
    return roll_from_table(
        [("Plata", 7.0), ("Oro", 2.0), ("Diamante", 0.8), ("Legendario", 0.2)],
        value,
    )


def roll_lineage_tier(value: float) -> str:
    """Tier de linaje sorteado (value: 0–100)."""
    return roll_from_table(LINEAGE_TIER_ROLL, value)


# ── Habilidades por raza ────────────────────────────────────────────────────
# UNA habilidad por raza, en la batalla automática. La activa el servidor
# solo, cuando el enfriamiento está listo (ver services/battle_service.py).
# Regla simple: al empezar la batalla el enfriamiento es 0, así que la
# habilidad se dispara en el primer ataque de la ronda 1; después se
# dispara cada `cooldown` rondas (p. ej. cooldown 4 → rondas 1, 5, 9…).
# Efectos (kinds): damage_mult (daño ×value en ese ataque), crit (ese
# ataque siempre es crítico), heal (cura value × vida máxima), block
# (bloquea por completo el próximo ataque enemigo), extra_attack (un
# ataque más en la misma ronda), reduce (el próximo ataque enemigo hace
# (1 − value) de daño). Balance: daño de habilidad como mucho ×1.5 en
# una ronda y curación como mucho 15% de la vida máxima; los dos
# gladiadores tienen una habilidad cada uno, así que es simétrico.
# El frontend replica esta tabla SOLO para mostrarla y para la batalla
# demo de invitado; en batallas reales manda el servidor.
RACE_ABILITIES = {
    "Humano":     {"id": "golpe_decisivo",     "nombre": "Golpe Decisivo",     "descripcion": "Un golpe certero con +40% de daño.",              "kind": "damage_mult",  "value": 1.4,  "cooldown": 4},
    "Elfo":       {"id": "tiro_certero",       "nombre": "Tiro Certero",       "descripcion": "El próximo ataque siempre es crítico.",            "kind": "crit",         "value": None, "cooldown": 4},
    "Enano":      {"id": "muro_piedra",        "nombre": "Muro de Piedra",     "descripcion": "Bloquea por completo el próximo ataque enemigo.",  "kind": "block",        "value": None, "cooldown": 4},
    "Orco":       {"id": "furia_salvaje",      "nombre": "Furia Salvaje",      "descripcion": "Daño ×1.5 en el próximo ataque.",                  "kind": "damage_mult",  "value": 1.5,  "cooldown": 5},
    "Goblin":     {"id": "punalada_rapida",    "nombre": "Puñalada Rápida",    "descripcion": "Ataca una vez más en esta misma ronda.",           "kind": "extra_attack", "value": None, "cooldown": 5},
    "Mediano":    {"id": "suerte_mediana",     "nombre": "Suerte Mediana",     "descripcion": "Recupera 15% de su vida máxima.",                  "kind": "heal",         "value": 0.15, "cooldown": 4},
    "Gnomo":      {"id": "chispa_arcana",      "nombre": "Chispa Arcana",      "descripcion": "Daño mágico: +50% de daño en el próximo ataque.",  "kind": "damage_mult",  "value": 1.5,  "cooldown": 4},
    "Dracónido":  {"id": "aliento_dragon",     "nombre": "Aliento de Dragón",  "descripcion": "Daño ×1.5 en el próximo ataque.",                  "kind": "damage_mult",  "value": 1.5,  "cooldown": 5},
    "Tiefling":   {"id": "pacto_infernal",     "nombre": "Pacto Infernal",     "descripcion": "El próximo ataque siempre es crítico.",            "kind": "crit",         "value": None, "cooldown": 4},
    "H.Lagarto":  {"id": "regeneracion",       "nombre": "Regeneración",       "descripcion": "Recupera 15% de su vida máxima.",                  "kind": "heal",         "value": 0.15, "cooldown": 5},
    "Tabaxi":     {"id": "zarpazo_doble",      "nombre": "Zarpazo Doble",      "descripcion": "Ataca una vez más en esta misma ronda.",           "kind": "extra_attack", "value": None, "cooldown": 5},
    "Minotauro":  {"id": "embestida",          "nombre": "Embestida",          "descripcion": "Daño ×1.5 en el próximo ataque.",                  "kind": "damage_mult",  "value": 1.5,  "cooldown": 5},
    "Forjado":    {"id": "armadura_reforzada", "nombre": "Armadura Reforzada", "descripcion": "El próximo ataque enemigo hace la mitad de daño.", "kind": "reduce",       "value": 0.5,  "cooldown": 4},
    "Cíborg":     {"id": "escudo_energia",     "nombre": "Escudo de Energía",  "descripcion": "Bloquea por completo el próximo ataque enemigo.",  "kind": "block",        "value": None, "cooldown": 4},
    "Alienígena": {"id": "mente_colmena",      "nombre": "Mente Colmena",      "descripcion": "Recupera 15% de su vida máxima.",                  "kind": "heal",         "value": 0.15, "cooldown": 4},
}


def ability_for_race(race: str) -> dict:
    """Habilidad de una raza (RACE_ABILITIES). Raza desconocida →
    la de Humano, para que los gladiadores viejos sigan funcionando."""
    return RACE_ABILITIES.get(race, RACE_ABILITIES["Humano"])
