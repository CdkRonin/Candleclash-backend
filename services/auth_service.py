"""
Autenticación Web3 — CandleClash
No hay contraseñas. El usuario firma un mensaje con MetaMask.
El servidor verifica la firma y emite un JWT.
"""

import jwt
import secrets
from datetime import datetime, timedelta
from eth_account import Account
from eth_account.messages import encode_typed_data
from pymongo.errors import DuplicateKeyError
from database import get_db
from config import settings


def generate_nonce() -> str:
    """Genera un nonce único para que el usuario lo firme."""
    return secrets.token_hex(16)


# EIP-712 (arreglo auditoría 2026-11-29): el login ya NO usa EIP-191
# (personal_sign sobre texto plano). En EIP-191 el dominio era solo
# texto dentro del mensaje y el servidor solo recuperaba la dirección:
# una firma cosechada en una página clonada era aceptada, porque nada
# ataba la firma al origen. Con EIP-712 la firma es sobre datos
# tipados: el dominio (nombre, versión, chainId) y el campo `uri`
# quedan dentro del hash firmado, MetaMask muestra el dominio y los
# campos de forma estructurada, y una firma hecha para otro dominio,
# otra cadena u otro uri NO verifica aquí. El login sigue siendo
# gratuito y sin mover fondos: solo autentica, no autoriza txs.
# verifyingContract se añade cuando se despliegue el contrato real;
# sin contrato, el dominio (nombre+versión+chainId) y el uri ya atan
# la firma a esta app y a Polygon.
LOGIN_DOMAIN_NAME = "CandleClash"
LOGIN_DOMAIN_VERSION = "1"
LOGIN_URI = "https://candleclash.vercel.app"

LOGIN_TYPES = {
    "Login": [
        {"name": "wallet", "type": "address"},
        {"name": "nonce", "type": "string"},
        {"name": "issuedAt", "type": "string"},
        {"name": "uri", "type": "string"},
    ],
}


def login_domain() -> dict:
    """Dominio EIP-712 del login (nombre, versión, chainId)."""
    return {
        "name": LOGIN_DOMAIN_NAME,
        "version": LOGIN_DOMAIN_VERSION,
        "chainId": settings.EIP712_CHAIN_ID,
    }


def build_login_typed_data(wallet_address: str, nonce: str,
                           issued_at: str) -> dict:
    """Datos tipados EIP-712 exactos que firma el usuario con MetaMask
    (eth_signTypedData_v4). Los usan tanto /nonce (para entregarlos al
    frontend) como verify_signature (para reconstruirlos): ambos deben
    coincidir byte a byte. issued_at es la hora UTC en que se emitió
    el nonce; la firma caduca a los LOGIN_MESSAGE_MAX_AGE_MINUTES."""
    return {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
            ],
            "Login": LOGIN_TYPES["Login"],
        },
        "primaryType": "Login",
        "domain": login_domain(),
        "message": {
            "wallet": wallet_address,
            "nonce": nonce,
            "issuedAt": issued_at,
            "uri": LOGIN_URI,
        },
    }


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


def verify_signature(wallet_address: str, nonce: str, signature: str,
                     issued_at: str) -> bool:
    """
    Verifica que la firma EIP-712 corresponde al wallet_address.
    El usuario firmó los datos tipados con MetaMask
    (eth_signTypedData_v4). Una firma hecha para otro dominio, otra
    cadena u otro uri no verifica: el dominio y el uri están dentro
    del hash firmado. Las firmas EIP-191 viejas ya NO se aceptan.
    """
    typed_data = build_login_typed_data(wallet_address, nonce, issued_at)
    try:
        encoded = encode_typed_data(
            typed_data["domain"], {"Login": LOGIN_TYPES["Login"]},
            typed_data["message"])
    except Exception:
        # Wallet con formato inválido u otro dato que eth_account
        # no puede codificar: no es una firma válida, no un 500.
        return False
    try:
        recovered = Account.recover_message(encoded, signature=signature)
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


def is_valid_wallet(wallet_address) -> bool:
    """Una dirección de wallet válida: 0x + 40 caracteres hex.
    Arreglo auditoría run-2 (nonce-unvalidated-wallet): antes
    cualquier cadena creaba un documento de usuario persistente
    y /login con basura daba 500 en encode_typed_data."""
    if not isinstance(wallet_address, str):
        return False
    if len(wallet_address) != 42 or not wallet_address.startswith("0x"):
        return False
    try:
        int(wallet_address[2:], 16)
    except ValueError:
        return False
    return True


async def get_or_create_user(wallet_address: str) -> dict:
    """Retorna el usuario existente o crea uno nuevo.

    El nonce NO se rota en cada llamada (arreglo auditoría run-2,
    nonce-rotation-denies-login): si el nonce almacenado sigue
    fresco (ventana de 10 min), se devuelve tal cual — rotarlo en
    cada GET /nonce permitía a cualquiera invalidar el login de
    la víctima con una petición sin autenticar. Solo se rota
    cuando expiró. La rotación atómica al hacer login (una sola
    vez por firma) sigue intacta.
    """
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
        try:
            await db.users.insert_one(user)
        except DuplicateKeyError:
            # Dos creaciones concurrentes de la misma wallet: el
            # índice único dejó pasar una; releer y seguir con ella.
            user = await db.users.find_one({"wallet_address": wallet})
    else:
        # Renovar el nonce SOLO si expiró; si sigue fresco, la
        # misma firma sigue siendo válida.
        if not is_login_message_fresh(user.get("nonce_issued_at")):
            new_nonce = generate_nonce()
            new_issued = login_message_issued_at()
            await db.users.update_one(
                {"wallet_address": wallet},
                {"$set": {"last_login": datetime.utcnow(), "nonce": new_nonce,
                          "nonce_issued_at": new_issued}},
            )
            user["nonce"] = new_nonce
            user["nonce_issued_at"] = new_issued
        else:
            await db.users.update_one(
                {"wallet_address": wallet},
                {"$set": {"last_login": datetime.utcnow()}},
            )
    return user
