import logging

from fastapi import APIRouter, HTTPException, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from pymongo import ReturnDocument
from services.auth_service import (
    generate_nonce, verify_signature, create_jwt,
    decode_jwt, get_or_create_user, build_login_typed_data,
    is_login_message_fresh, login_message_issued_at,
    is_valid_wallet,
)
from services.energy_service import refresh_energy
from services.rate_limit import ip_rate_limit, wallet_ip_rate_limit
from services.money import cents_to_dollars, ensure_usdt_cents
from services.tick_service import (
    ensure_tick_split, split_tick, limits_remaining, today_str,
)
from services.economy_v2 import farm_state_for_user
from database import get_db

logger = logging.getLogger(__name__)

router = APIRouter()
bearer = HTTPBearer()


class NonceRequest(BaseModel):
    wallet_address: str


class LoginRequest(BaseModel):
    wallet_address: str
    signature:      str
    nonce:          str


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
):
    """Dependencia: valida JWT y retorna el wallet del usuario."""
    try:
        payload = decode_jwt(credentials.credentials)
        return payload["sub"]
    except Exception:
        raise HTTPException(status_code=401, detail="Token inválido o expirado")


@router.get("/nonce/{wallet_address}")
async def get_nonce(
    wallet_address: str,
    _limit=Depends(wallet_ip_rate_limit(10, 60, "nonce")),
):
    """
    Paso 1 del login: el frontend pide un nonce para firmar con MetaMask.
    Límite: 10/min por wallet+IP.

    Devuelve los datos tipados EIP-712 que el usuario firma
    (eth_signTypedData_v4): el dominio (CandleClash, Polygon 137) y el
    uri quedan dentro del hash firmado, así que una firma cosechada en
    otra página no verifica aquí. Las firmas EIP-191 viejas ya no se
    aceptan.

    La dirección se pasa a minúsculas ANTES de armar los datos: /login
    la pasa a minúsculas antes de verificar la firma, así que si /nonce
    usara la dirección tal cual llega (p. ej. con checksum, mayúsculas
    y minúsculas mezcladas), el usuario firmaría unos datos y el
    servidor verificaría otros distintos → "Firma inválida".
    """
    if not is_valid_wallet(wallet_address):
        raise HTTPException(
            status_code=400, detail="Dirección de wallet inválida")
    wallet = wallet_address.lower()
    user = await get_or_create_user(wallet)
    return {
        "nonce":   user["nonce"],
        "typedData": build_login_typed_data(
            wallet, user["nonce"], user.get("nonce_issued_at")),
    }


@router.post("/login")
async def login(
    req: LoginRequest,
    _limit=Depends(ip_rate_limit(30, 60, "login")),
):
    """
    Paso 2: el frontend envía la firma EIP-712, el servidor la verifica
    y emite JWT. Límite: 30/min por IP.

    El consumo del nonce es ATÓMICO: primero se verifica la firma (cálculo
    puro, sin escribir) y luego se rota el nonce en una única actualización
    condicional (solo si el nonce guardado sigue siendo el firmado). Dos
    logins concurrentes con el mismo nonce: el primero rota el nonce y el
    segundo no encuentra el filtro → 400 "Nonce inválido o ya usado".
    Antes la verificación y la rotación eran pasos separados y dos
    peticiones simultáneas podían pasar las dos.
    El flujo no cambia (nonce → firma → JWT) ni el mensaje de firma.
    """
    db = get_db()
    if not is_valid_wallet(req.wallet_address):
        raise HTTPException(
            status_code=400, detail="Dirección de wallet inválida")
    wallet = req.wallet_address.lower()

    user = await db.users.find_one({"wallet_address": wallet})
    if not user or user.get("nonce") != req.nonce:
        raise HTTPException(status_code=400, detail="Nonce inválido o ya usado")
    issued_at = user.get("nonce_issued_at")
    if not is_login_message_fresh(issued_at):
        raise HTTPException(
            status_code=400,
            detail="Mensaje de login expirado, pide un nonce nuevo")
    if not verify_signature(wallet, req.nonce, req.signature, issued_at):
        logger.warning("login fallido (firma inválida) wallet=%s", wallet)
        raise HTTPException(status_code=401, detail="Firma inválida")

    updated = await db.users.find_one_and_update(
        {"wallet_address": wallet, "nonce": req.nonce},
        {"$set": {"nonce": generate_nonce(),
                  "nonce_issued_at": login_message_issued_at()}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        # El nonce no coincide o ya lo consumió otro login concurrente.
        raise HTTPException(
            status_code=400, detail="Nonce inválido o ya usado"
        )

    token = create_jwt(wallet)
    logger.info("login ok wallet=%s", wallet)
    return {"access_token": token, "token_type": "bearer"}


@router.get("/me")
async def get_me(wallet: str = Depends(get_current_user)):
    """Retorna el perfil del usuario autenticado, con su energía
    actualizada (regeneración calculada al leer), la separación
    $TICK con candado vs sin candado (economía v2, 2026-11-28) y
    su estado de farmeo de hoy (mejor caja, tope y cuánto lleva).
    `tick_bought` (= unlocked) y `tick_earned` (= locked) se
    devuelven como alias. Ya no hay `earned_daily_remaining`
    (la venta normal no tiene tope diario desde 2026-11-28)."""
    db = get_db()
    user = await db.users.find_one({"wallet_address": wallet}, {"_id": 0, "nonce": 0})
    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    # Backfill perezoso en BD para usuarios viejos (una sola vez).
    user = await ensure_tick_split(db, wallet, user)
    # Migración perezosa del saldo USDT a centavos enteros (arreglo
    # auditoría 3B): si era float en dólares se convierte y se
    # persiste; en la respuesta sigue en dólares (contrato estable).
    user = await ensure_usdt_cents(db, wallet, user)
    user["usdt_balance"] = cents_to_dollars(user.get("usdt_balance", 0))
    locked, unlocked = split_tick(user)
    lim = limits_remaining(user)
    user["tick_locked"] = locked
    user["tick_unlocked"] = unlocked
    # Alias viejos (= mismos valores, para el frontend actual).
    user["tick_bought"] = unlocked
    user["tick_earned"] = locked
    user["window_remaining"] = lim["window_remaining"]
    user.pop("earned_daily_remaining", None)
    # Farmeo de hoy: el tope lo marca la mejor caja; sin caja y con
    # gladiadores, tope de Básica (5/día) — ver economy_v2.
    best_tier = user.get("best_box_tier")
    glad_count = 0
    if best_tier is None:
        glad_count = await db.gladiators.count_documents(
            {"owner_wallet": wallet, "is_burned": False})
    farm = farm_state_for_user(user, today_str(), glad_count)
    user["best_box_tier"] = farm["best_box_tier"]
    user["farm_cap_today"] = farm["farm_cap_today"]
    user["farm_earned_today"] = farm["farm_earned_today"]
    user["has_box"] = farm["has_box"]
    claimed = bool(user.get("free_recruits_claimed"))
    user["free_recruits_claimed"] = claimed
    user["free_recruits_eligible"] = claimed or (
        best_tier in ("escuadron", "batallon", "ballena", "ballena_plus"))
    energy = await refresh_energy(db, wallet)
    user["energy"] = energy["energy"]
    user["energy_next_in_min"] = energy["minutes_to_next"]
    return user
