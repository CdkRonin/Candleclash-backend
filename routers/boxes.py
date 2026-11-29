"""Cajas reales — CandleClash (economía v2, 2026-11-28).

Precios en $TICK (modelo-numeros-tick-v2.md): Básica 40, Escuadrón
100, Batallón 250, Ballena 500, Ballena+ 1000. El pago gasta
primero el $TICK con candado y luego el sin candado (charge_tick).

Contenido (sorteos reales con RARITY_ROLL/LINEAGE_TIER_ROLL de
config.py, misma lógica que el pack Recluta): los gladiadores
nacen en Lv1. Los legendarios garantizados tienen rareza
Legendario directa (Ballena: linaje aleatorio uniforme;
Ballena+: linaje BTC o ETH al azar).

Los 2 reclutas gratis SOLO en la primera compra de una caja
desde $10 (una vez por cuenta): el flag `free_recruits_claimed`
se marca al comprar y los reclutas se canjean luego con el mint
gratis (POST /api/gladiators/mint), no se crean aquí.

Cada compra queda en la colección box_purchases (wallet, box_id,
fecha, gladiadores creados): es lo que verifica la misión diaria
'boxes'. La compra actualiza también `best_box_tier` del usuario
(solo sube: la mejor caja marca el tope diario de farmeo).
"""
import logging
import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from pymongo.errors import DuplicateKeyError

from routers.auth import get_current_user
from services.kill_switch import require_value_routes
from services.rate_limit import wallet_rate_limit
from services.tick_service import charge_tick, refund_tick, today_str
from services.economy_v2 import roll_box_contents, tier_rank
from database import get_db
from config import settings
from models.gladiator import Gladiator

logger = logging.getLogger(__name__)

router = APIRouter()


class BoxBuyRequest(BaseModel):
    box_id: str   # basica | escuadron | batallon | ballena | ballena_plus
    # Idempotencia (arreglo auditoría 3A): si el cliente reintenta
    # la misma compra con la misma clave, recibe el resultado
    # guardado sin volver a cobrar ni crear los gladiadores dos
    # veces. Opcional: sin clave, cada llamada es una compra nueva.
    idempotency_key: Optional[str] = None


async def _claim_box_intent(db, wallet: str, box_id: str,
                            idempotency_key: str):
    """Reclama un intento de compra de caja. Devuelve None si este
    intento es el primero (y queda marcado "processing"), o el
    documento guardado si la clave ya se usó (resultado anterior
    o compra en curso). El índice único (wallet, idempotency_key)
    hace que dos reclamos simultáneos con la misma clave solo
    pase uno."""
    try:
        await db.box_idempotency.insert_one({
            "wallet_address": wallet,
            "idempotency_key": idempotency_key,
            "box_id": box_id,
            "status": "processing",
            "result": None,
            "created_at": datetime.utcnow(),
        })
        return None
    except DuplicateKeyError:
        return await db.box_idempotency.find_one({
            "wallet_address": wallet,
            "idempotency_key": idempotency_key,
        })


async def _complete_box_intent(db, wallet: str, idempotency_key: str,
                               result: dict):
    await db.box_idempotency.update_one(
        {"wallet_address": wallet, "idempotency_key": idempotency_key},
        {"$set": {"status": "completed", "result": result}},
    )


async def _drop_box_intent(db, wallet: str, idempotency_key: str):
    """Borra el intento fallido para que el cliente pueda reintentar
    con la misma clave (el cobro ya se devolvió en el rollback)."""
    await db.box_idempotency.delete_one({
        "wallet_address": wallet, "idempotency_key": idempotency_key})


def _box_view(box_id: str, box: dict) -> dict:
    return {
        "box_id": box_id,
        "name": box["name"],
        "price_tick": box["price_tick"],
        "price_usd": box["price_usd"],
        "gladiators": box["gladiators"],
        "legendary_guaranteed": box["legendary_guaranteed"],
        "legendary_lineages": box.get("legendary_lineages"),
        "free_recruits": box["free_recruits"],
    }


@router.get("/boxes")
async def list_boxes():
    """Catálogo de cajas reales con precios en $TICK y contenido.
    Defensivo (arreglo auditoría run-2, boxes-catalogue): una
    entrada rota se salta con warning en vez de tumbar el catálogo
    entero con 500. La validación fail-fast de config.py ya impide
    arrancar con un catálogo roto; esto es la segunda línea."""
    boxes = []
    for bid, b in settings.BOXES.items():
        try:
            boxes.append(_box_view(bid, b))
        except Exception as e:
            logger.warning("caja %s inválida, se omite del catálogo: %s",
                           bid, e)
    return {"boxes": boxes}


@router.post("/boxes/buy")
async def buy_box(
    req: BoxBuyRequest,
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(5, 60, "boxes_buy")),
    _guard=Depends(require_value_routes),
):
    """Compra una caja con $TICK y abre sus gladiadores (Lv1).

    Atómico por pasos con rollback: primero se cobra (charge_tick);
    si algo falla después (crear los NFTs o registrar la compra),
    se borran los gladiadores creados y se devuelve el $TICK a los
    mismos cubos de los que salió. Límite: 5/min por wallet.
    Con idempotency_key, un reintento del mismo intento devuelve
    el resultado guardado sin cobrar dos veces.
    """
    box = settings.BOXES.get(req.box_id)
    if not box:
        raise HTTPException(status_code=400, detail="Caja no válida")
    db = get_db()
    wallet_l = wallet.lower()
    if req.idempotency_key:
        prior = await _claim_box_intent(
            db, wallet_l, req.box_id, req.idempotency_key)
        if prior is not None:
            if prior.get("status") == "completed" and prior.get("result"):
                return prior["result"]
            raise HTTPException(
                status_code=409,
                detail="Esa compra ya está en curso, reintenta en un momento")
    user = await db.users.find_one({"wallet_address": wallet_l})
    if not user:
        if req.idempotency_key:
            await _drop_box_intent(db, wallet_l, req.idempotency_key)
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    price = int(box["price_tick"])
    charged = await charge_tick(db, wallet_l, price)
    if charged is None:
        # Sin saldo: se suelta la clave para que el reintento no
        # quede bloqueado para siempre con 409 (antes la clave
        # quedaba envenenada: solo se soltaba si no había usuario
        # o si fallaba algo dentro del try).
        if req.idempotency_key:
            await _drop_box_intent(db, wallet_l, req.idempotency_key)
        raise HTTPException(
            status_code=400,
            detail=f"Necesitas {price} $TICK para comprar la caja {box['name']}",
        )

    created_ids = []
    created = []
    flag_set = False
    try:
        contents = roll_box_contents(req.box_id)
        for c in contents:
            g = Gladiator(
                token_id=str(uuid.uuid4()),
                owner_wallet=wallet_l,
                race=c["race"],
                lineage=c["lineage"],
                rarity=c["rarity"],
                level=1,
                xp=0,
                rebirths=0,
            )
            doc = g.model_dump()
            await db.gladiators.insert_one(doc)
            created_ids.append(doc["token_id"])
            created.append({
                "token_id": doc["token_id"],
                "race": c["race"],
                "lineage": c["lineage"],
                "rarity": c["rarity"],
                "level": 1,
            })

        # Registrar la compra (la verifica la misión 'boxes').
        await db.box_purchases.insert_one({
            "wallet_address": wallet_l,
            "box_id": req.box_id,
            "date": today_str(),
            "price_tick": price,
            "gladiator_ids": created_ids,
            "idempotency_key": req.idempotency_key,
            "created_at": datetime.utcnow(),
        })

        # Mejor caja: solo sube (la mejor marca el tope de farmeo).
        # Escritura CONDICIONAL (arreglo auditoría run-2, M4): el
        # filtro revalida el tier leído; si otra compra concurrente
        # subió el tier, este $set no aplica y NO lo baja.
        current_tier = user.get("best_box_tier")
        if tier_rank(req.box_id) > tier_rank(current_tier):
            updated = await db.users.update_one(
                {"wallet_address": wallet_l,
                 "best_box_tier": current_tier},
                {"$set": {"best_box_tier": req.box_id}},
            )
            if updated.modified_count == 1:
                current_tier = req.box_id

        # 2 reclutas gratis: solo la primera compra desde $10.
        free_recruits_granted = False
        if box["free_recruits"] and not user.get("free_recruits_claimed"):
            marked = await db.users.update_one(
                {"wallet_address": wallet_l,
                 "free_recruits_claimed": {"$ne": True}},
                {"$set": {"free_recruits_claimed": True}},
            )
            if marked.modified_count == 1:
                flag_set = True
                free_recruits_granted = True
    except Exception:
        # Rollback: borrar los gladiadores creados, devolver el
        # $TICK y quitar el flag de reclutas si se llegó a marcar.
        if created_ids:
            await db.gladiators.delete_many(
                {"token_id": {"$in": created_ids}})
        await db.box_purchases.delete_many(
            {"wallet_address": wallet_l, "box_id": req.box_id,
             "gladiator_ids": created_ids})
        if flag_set:
            await db.users.update_one(
                {"wallet_address": wallet_l},
                {"$set": {"free_recruits_claimed": False}},
            )
        await refund_tick(db, wallet_l,
                          charged["from_locked"], charged["from_unlocked"])
        if req.idempotency_key:
            await _drop_box_intent(db, wallet_l, req.idempotency_key)
        raise

    fresh = await db.users.find_one({"wallet_address": wallet_l})
    logger.info(
        "caja comprada wallet=%s caja=%s gladiadores=%d tick=-%d "
        "(locked=%d unlocked=%d) reclutas=%s mejor_caja=%s",
        wallet_l, req.box_id, len(created), price,
        charged["from_locked"], charged["from_unlocked"],
        free_recruits_granted, fresh.get("best_box_tier"),
    )
    result = {
        "success": True,
        "box_id": req.box_id,
        "gladiators": created,
        "free_recruits_granted": free_recruits_granted,
        "tick_spent": {
            "from_locked": charged["from_locked"],
            "from_unlocked": charged["from_unlocked"],
        },
        "tick_locked_after": int(fresh.get("tick_locked", 0)),
        "tick_unlocked_after": int(fresh.get("tick_unlocked", 0)),
        "best_box_tier": fresh.get("best_box_tier"),
    }
    if req.idempotency_key:
        await _complete_box_intent(db, wallet_l, req.idempotency_key, result)
    return result
