"""
Autenticación Web3 — CandleClash
No hay contraseñas. El usuario firma un mensaje con MetaMask.
El servidor verifica la firma y emite un JWT.
"""

import jwt
import secrets
from datetime import datetime, timedelta
from eth_account import Account
from eth_account.messages import encode_defunct
from database import get_db
from config import settings


def generate_nonce() -> str:
    """Genera un nonce único para que el usuario lo firme."""
    return secrets.token_hex(16)


# Dominio que se muestra en el mensaje de firma. MetaMask (vía Blockaid)
# marca como sospechosas las firmas de dominios nuevos sin contexto, así
# que el mensaje debe dejar claro QUÉ se está firmando: solo un login,
# gratis y sin mover fondos. El nonce es lo que se verifica; el resto del
# texto es contexto legible para el usuario.
SIGN_MESSAGE_DOMAIN = "candleclash.vercel.app"


def login_message_issued_at() -> str:
    """Hora UTC actual en ISO (sin zona), para sellar el nonce."""
    return datetime.utcnow().isoformat(timespec="seconds")


def is_login_message_fresh(issued_at) -> bool:
    """True si el mensaje se emitió dentro de la ventana permitida
    (LOGIN_MESSAGE_MAX_AGE_MINUTES). Sin fecha, con fecha inválida
    o futura, no es válido: una firma robada por phishing no sirve
    para siempre."""
    if not issued_at:
        return False
    try:
        when = datetime.fromisoformat(str(issued_at))
    except ValueError:
        return False
    age = datetime.utcnow() - when
    return timedelta(0) <= age <= timedelta(
        minutes=settings.LOGIN_MESSAGE_MAX_AGE_MINUTES)


def build_login_message(wallet_address: str, nonce: str, issued_at: str) -> str:
    """Mensaje exacto que firma el usuario con MetaMask (EIP-191).
    Lo usan tanto /nonce (para mostrarlo) como verify_signature
    (para reconstruirlo): ambos deben coincidir byte a byte.
    issued_at es la hora UTC en que se emitió el nonce; el mensaje
    caduca a los LOGIN_MESSAGE_MAX_AGE_MINUTES."""
    return (
        "CandleClash — Inicio de sesión\n"
        f"Dominio: {SIGN_MESSAGE_DOMAIN}\n"
        "Esta firma es gratuita: no mueve fondos ni autoriza transacciones.\n"
        f"Nonce: {nonce}\n"
        f"Dirección: {wallet_address}\n"
        f"Emitido (UTC): {issued_at}"
    )


def verify_signature(wallet_address: str, nonce: str, signature: str,
                     issued_at: str) -> bool:
    """
    Verifica que la firma corresponde al wallet_address.
    El usuario firmó el mensaje con MetaMask (EIP-191).
    """
    message = build_login_message(wallet_address, nonce, issued_at)
    message_hash = encode_defunct(text=message)
    try:
        recovered = Account.recover_message(message_hash, signature=signature)
        return recovered.lower() == wallet_address.lower()
    except Exception:
        return False


def create_jwt(wallet_address: str) -> str:
    """Crea un JWT con expiración de 7 días.

    TRADE-OFF DOCUMENTADO (decisión 2026-11-25, no cambiar sin revisar):
    el token vive en localStorage del frontend, NO en cookie HttpOnly.
    Una cookie HttpOnly sería mejor contra XSS, pero el frontend está
    en Vercel y el backend en Render (dominios distintos): haría falta
    SameSite=None + Secure + CORS con credenciales, un cambio mayor y
    frágil en este despliegue. La defensa real hoy es: higiene XSS
    (nombres escapados en el frontend, sin innerHTML con datos de
    usuario), firma con dominio y nonce de un solo uso, y expiración
    de 7 días. Si algún día hay dinero real en juego, reevaluar la
    cookie HttpOnly (o un backend for frontend en el mismo dominio).
    """
    payload = {
        "sub":  wallet_address.lower(),
        "iat":  datetime.utcnow(),
        "exp":  datetime.utcnow() + timedelta(minutes=settings.JWT_EXPIRE_MINUTES),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_jwt(token: str) -> dict:
    """Decodifica y valida el JWT. Lanza excepción si es inválido/expirado."""
    return jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])


async def get_or_create_user(wallet_address: str) -> dict:
    """Retorna el usuario existente o crea uno nuevo."""
    db = get_db()
    wallet = wallet_address.lower()
    user = await db.users.find_one({"wallet_address": wallet})
    if not user:
        user = {
            "wallet_address": wallet,
            "tick_balance":   0,
            "tick_locked":    0,     # $TICK con candado (farmeado; retiro mín. 20)
            "tick_unlocked":  0,     # $TICK sin candado (comprado o ganado en duelo/coliseo)
            "tick_bought":    0,     # Alias viejo de tick_unlocked (sincronizado)
            "tick_earned":    0,     # Alias viejo de tick_locked (sincronizado)
            "tick_window_month":      None,
            "tick_window_used":       0,
            # Farmeo diario (economía v2): día UTC + $TICK con candado
            # farmeado hoy. El tope lo marca la mejor caja (ver
            # services/economy_v2.py).
            "farm_date":              None,
            "farm_locked_today":      0,
            # Mejor caja comprada (null si ninguna) y reclutas gratis
            # (solo al comprar una caja desde $10, una vez por cuenta).
            "best_box_tier":          None,
            "free_recruits_claimed":  False,
            "usdt_balance":   0,
            "trophies":       0,
            "league":         "Liga Bronce",
            "wins":           0,
            "losses":         0,
            "energy":         settings.ENERGY_MAX,  # 10: empieza lleno
            "energy_updated_at": datetime.utcnow(),
            "created_at":     datetime.utcnow(),
            "last_login":     datetime.utcnow(),
            "nonce":          generate_nonce(),
            "nonce_issued_at": login_message_issued_at(),
        }
        await db.users.insert_one(user)
    else:
        # Renovar nonce en cada login para seguridad
        new_nonce = generate_nonce()
        new_issued = login_message_issued_at()
        await db.users.update_one(
            {"wallet_address": wallet},
            {"$set": {"last_login": datetime.utcnow(), "nonce": new_nonce,
                      "nonce_issued_at": new_issued}},
        )
        user["nonce"] = new_nonce
        user["nonce_issued_at"] = new_issued
    return user
