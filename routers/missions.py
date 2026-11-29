"""Misiones diarias — CandleClash (economía v2, 2026-11-28).

Reglas:
- Día UTC (igual que el resto del servidor, que usa datetime.utcnow()).
- Un reclamo por misión por día por wallet. La colección
  mission_claims tiene índice único (wallet_address, mission_id,
  date): el reclamo se registra ANTES de acreditar, así un doble
  reclamo no puede pagar dos veces (el segundo recibe 409).
- Verificación con datos del servidor, sin confiar en el cliente:
  'battles' cuenta victorias de hoy en la colección battles;
  'forge' cuenta acciones de forja de hoy en forge_actions
  (ascend/feed/rebirth registran ahí al tener éxito);
  'boxes' cuenta compras de caja de hoy en box_purchases
  (las cajas ya son reales: routers/boxes.py).
- Premios SOLO XP (nada de $TICK, decisión 2026-11-28): battles
  120 XP, forge 80 XP, boxes 40 XP (ver config.MISSIONS). El XP se
  acredita al gladiador que indique el jugador (debe pertenecerle
  y no estar quemado) o, si no se indica, a su gladiador activo de
  menor nivel.
"""
from datetime import datetime
import logging
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from typing import Optional
from pymongo.errors import DuplicateKeyError
from routers.auth import get_current_user
from services.rate_limit import wallet_rate_limit
from services.economy_v2 import add_xp
from database import get_db
from config import settings

logger = logging.getLogger(__name__)

router = APIRouter()


def _today_str() -> str:
    return datetime.utcnow().date().isoformat()


def _day_start() -> datetime:
    return datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)


async def _progress(db, wallet: str, mission_id: str):
    """Progreso de hoy verificado con datos del servidor.
    Devuelve (progress, completed)."""
    start = _day_start()
    if mission_id == "battles":
        wins = await db.battles.count_documents({
            "player_wallet": wallet,
            "timestamp": {"$gte": start},
            "result.winner": "p1",
        })
        return wins, wins >= settings.MISSIONS["battles"]["target"]
    if mission_id == "forge":
        n = await db.forge_actions.count_documents({
            "wallet_address": wallet,
            "timestamp": {"$gte": start},
        })
        return n, n >= settings.MISSIONS["forge"]["target"]
    if mission_id == "boxes":
        n = await db.box_purchases.count_documents({
            "wallet_address": wallet,
            "date": _today_str(),
        })
        return n, n >= settings.MISSIONS["boxes"]["target"]
    return 0, False


@router.get("/status")
async def mission_status(wallet: str = Depends(get_current_user)):
    """Estado de las misiones de hoy para esta wallet: progreso
    verificado, si ya se reclamó y el premio de XP de cada una.
    Las misiones ya no dan $TICK (reward_tick: 0)."""
    db = get_db()
    date = _today_str()
    out = []
    for mid, m in settings.MISSIONS.items():
        progress, completed = await _progress(db, wallet, mid)
        claimed = await db.mission_claims.find_one({
            "wallet_address": wallet, "mission_id": mid, "date": date,
        })
        out.append({
            "mission_id": mid,
            "label":      m["label"],
            "target":     m["target"],
            "reward_xp":  m["reward_xp"],
            "reward_tick": 0,
            "progress":   progress,
            "completed":  completed,
            "claimed":    bool(claimed),
            "verified":   m["verified"],
        })
    return {"date": date, "missions": out}


class ClaimRequest(BaseModel):
    mission_id: str
    gladiator_id: Optional[str] = None  # token_id que recibe el XP


async def _pick_gladiator(db, wallet: str, gladiator_id: Optional[str]):
    """Gladiador que recibe el XP: el indicado (debe pertenecer al
    usuario, no estar quemado ni listado) o el activo de menor nivel.
    Un gladiador listado no recibe XP (arreglo auditoría run-2,
    snapshot-freeze): está en venta y su estado no debe moverse por
    debajo del anuncio."""
    if gladiator_id:
        doc = await db.gladiators.find_one({
            "token_id": gladiator_id,
            "owner_wallet": wallet,
            "is_burned": False,
            "is_listed": False,
        })
        if not doc:
            raise HTTPException(
                status_code=400,
                detail="Gladiador no encontrado o no te pertenece")
        return doc
    doc = await db.gladiators.find_one(
        {"owner_wallet": wallet, "is_burned": False, "is_listed": False},
        sort=[("level", 1), ("created_at", 1)],
    )
    if not doc:
        raise HTTPException(
            status_code=400,
            detail="No tienes gladiadores para recibir el XP")
    return doc


@router.post("/claim")
async def claim_mission(
    req: ClaimRequest,
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(10, 60, "missions")),
):
    """Reclama el premio de XP de una misión completada hoy. Una
    sola vez por misión por día. Límite: 10/min por wallet."""
    m = settings.MISSIONS.get(req.mission_id)
    if not m:
        raise HTTPException(status_code=400, detail="Misión no válida")
    db = get_db()
    date = _today_str()

    # Verificación con datos del servidor (las 3 misiones son
    # verificables desde la economía v2).
    progress, completed = await _progress(db, wallet, req.mission_id)
    if not completed:
        if req.mission_id == "battles":
            detail = (f"Aún no completas esta misión: "
                      f"llevas {progress}/{m['target']} victorias hoy")
        elif req.mission_id == "forge":
            detail = "Aún no completas esta misión: usa la Forja hoy"
        else:
            detail = "Aún no completas esta misión: abre una caja hoy"
        raise HTTPException(status_code=400, detail=detail)

    # Gladiador que recibe el XP (antes de registrar el reclamo,
    # para no gastar el reclamo diario si no hay gladiador válido).
    target = await _pick_gladiator(db, wallet, req.gladiator_id)
    reward_xp = int(m["reward_xp"])

    # Reclamo atómico: el índice único impide dos reclamos el mismo día.
    try:
        await db.mission_claims.insert_one({
            "wallet_address": wallet,
            "mission_id":     req.mission_id,
            "date":           date,
            "reward_xp":      reward_xp,
            "gladiator_id":   target["token_id"],
            "claimed_at":     datetime.utcnow(),
        })
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="Ya reclamaste esta misión hoy")

    # Acreditar el XP releyendo los valores justo antes (igual que
    # en run_battle, para no pisar una forja simultánea). Si otro
    # cambio concurrente mueve el XP entre la lectura y la
    # escritura, se reintenta con valores frescos (3 intentos).
    # Si no se aplica, se borra el reclamo para que el usuario
    # pueda reintentarlo: antes se devolvía éxito con un XP que
    # nunca se aplicó y el día quedaba perdido.
    new_level = new_xp = None
    applied = False
    for _attempt in range(3):
        fresh = await db.gladiators.find_one({
            "token_id": target["token_id"],
            "owner_wallet": wallet,
            "is_burned": False,
        })
        if not fresh:
            break
        new_level, new_xp = add_xp(fresh["level"], fresh["xp"], reward_xp)
        res = await db.gladiators.update_one(
            {"token_id": target["token_id"],
             "owner_wallet": wallet,
             "is_burned": False,
             "level": fresh["level"], "xp": fresh["xp"]},
            {"$set": {"xp": new_xp, "level": new_level,
                      "updated_at": datetime.utcnow()}},
        )
        if res.modified_count == 1:
            applied = True
            break
    if not applied:
        logger.warning(
            "misiones: no se pudo aplicar el XP al gladiador %s; "
            "se borra el reclamo para reintento",
            target["token_id"],
        )
        await db.mission_claims.delete_one({
            "wallet_address": wallet,
            "mission_id": req.mission_id,
            "date": date,
        })
        raise HTTPException(
            status_code=409,
            detail="No se pudo aplicar el XP, reintenta el reclamo")
    logger.info(
        "misiones claim wallet=%s mision=%s xp=+%d gladiador=%s fecha=%s",
        wallet, req.mission_id, reward_xp, target["token_id"], date,
    )
    return {
        "success": True,
        "mission_id": req.mission_id,
        "xp_awarded": reward_xp,
        "gladiator_id": target["token_id"],
        "gladiator_level": new_level,
        "gladiator_xp": new_xp,
        "date": date,
        "tick_awarded": 0,
    }
