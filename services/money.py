"""Dinero en centavos — CandleClash (arreglo auditoría 3B, 2026-11-29).

Todo el USDT interno se guarda como ENTEROS (centavos) para que
las sumas/restas repetidas no pierdan ni ganen centavos por float
(p. ej. 0.1 + 0.2 != 0.3 en binario). La API sigue hablando en
dólares en el borde (contrato estable): /me devuelve usdt_balance
en dólares y los endpoints aceptan price_usdt / usdt_amount en
dólares y convierten aquí con round().

Tasas SIN tocar: 1 USDT = 10 $TICK; 10 $TICK = 0.80 USDT.
En centavos eso es exacto con enteros: 1 $TICK vendido = 8
centavos; 10 centavos compran 1 $TICK.

Migración perezosa: los saldos viejos guardados como float en
dólares (p. ej. 8.5) se convierten con round(valor*100) a centavos
y se persiste la conversión la primera vez que se leen
(ensure_usdt_cents). Un entero guardado ya son centavos.
"""

from config import settings


def dollars_to_cents(value) -> int:
    """Dólares (float o str) → centavos enteros."""
    return int(round(float(value) * 100))


def cents_to_dollars(cents) -> float:
    """Centavos enteros → dólares (float con 2 decimales)."""
    return round(int(cents) / 100, 2)


def usdt_cents_of(user: dict) -> int:
    """Saldo USDT de un documento de usuario, en centavos.

    Float legado (dólares) → round(v*100). Entero → ya son
    centavos. Ausente → 0.
    """
    value = (user or {}).get("usdt_balance", 0)
    if value is None:
        return 0
    if isinstance(value, float):
        return int(round(value * 100))
    return int(value)


def tick_to_usdt_cents(tick_amount: int) -> int:
    """USDT que se recibe por vender `tick_amount` $TICK.

    10 $TICK = 0.80 USDT → 1 $TICK = 8 centavos, exacto.
    """
    return int(tick_amount) * 8


def usdt_cents_to_tick(usdt_cents: int) -> int:
    """$TICK que se recibe por comprar con `usdt_cents` centavos.

    1 USDT = 10 $TICK → 10 centavos = 1 $TICK (trunca como el
    int() viejo: 15 centavos compran 1 $TICK, no 1.5).
    """
    return int(usdt_cents) // 10


def fee_cents(price_cents: int, pct: float = None) -> int:
    """Comisión del mercado (5%) sobre un precio en centavos.

    Redondeo half-up en enteros: 5% de 1001 centavos = 50.
    """
    pct = settings.MARKET_FEE_PCT if pct is None else pct
    # Solo se usa con 5% (pct=0.05): numerador entero exacto.
    return int(int(price_cents) * pct + 0.5)


async def ensure_usdt_cents(db, wallet: str, user: dict = None) -> dict:
    """Migración perezosa del saldo USDT a centavos enteros.

    Si el documento guarda un float (dólares, legado), lo
    convierte con round(v*100) y persiste la conversión. Si ya
    es entero (centavos) o no existe, no escribe nada. Devuelve
    el documento (con usdt_balance ya en centavos). No falla si
    el usuario no existe: devuelve None.
    """
    if user is None:
        user = await db.users.find_one({"wallet_address": wallet})
        if not user:
            return None
    value = user.get("usdt_balance", 0)
    if isinstance(value, float):
        cents = int(round(value * 100))
        await db.users.update_one(
            {"wallet_address": wallet},
            {"$set": {"usdt_balance": cents}},
        )
        user = dict(user)
        user["usdt_balance"] = cents
    return user
