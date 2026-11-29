import logging
import random
import uuid

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from pymongo import ReturnDocument
from routers.auth import get_current_user
from services.rate_limit import wallet_rate_limit
from services.tick_service import (
    apply_sale, apply_window_sale, ensure_tick_split,
)
from services.treasury_service import record_safe
from database import get_db
from config import (
    settings,
    CRYPTO_ATTRIBUTE_MAP,
    RACE_MODIFIERS,
    roll_lineage_tier,
    roll_rarity,
)
from models.gladiator import Gladiator
from datetime import datetime

logger = logging.getLogger(__name__)

router = APIRouter()


class ListingCreate(BaseModel):
    gladiator_id: str
    price_usdt:   float


class BuyTick(BaseModel):
    usdt_amount: float


class SellTick(BaseModel):
    tick_amount: int


@router.get("/listings")
async def get_listings():
    """Todos los NFTs en venta en el P2P (activos).

    Serialización manual: el doc de Mongo trae ObjectId (_id) y
    datetimes, que FastAPI no puede serializar a JSON (antes este
    endpoint devolvía 500 en cuanto había un anuncio real). Se
    devuelve listing_id como string y el snapshot limpio, con los
    computed_stats del oráculo para que el frontend no recalcule.
    """
    db = get_db()
    oracle_mults = {}
    try:
        from services.oracle_service import OracleService
        oracle_mults = OracleService.get_cached_multipliers()
    except Exception:
        oracle_mults = {}
    docs = await db.market_listings.find({"status": "active"}).to_list(length=100)
    out = []
    for d in docs:
        snap = dict(d.get("nft_snapshot") or {})
        snap.pop("_id", None)
        for k in ("created_at", "updated_at"):
            if hasattr(snap.get(k), "isoformat"):
                snap[k] = snap[k].isoformat()
        try:
            g = Gladiator(**{k: v for k, v in snap.items() if k in Gladiator.model_fields})
            snap["computed_stats"] = g.compute_stats(oracle_mults)
        except Exception:
            snap["computed_stats"] = None
        created = d.get("created_at")
        out.append({
            "listing_id":    str(d["_id"]),
            "gladiator_id":  d["gladiator_id"],
            "seller_wallet": d["seller_wallet"],
            "price_usdt":    d["price_usdt"],
            "status":        d["status"],
            "created_at":    created.isoformat() if hasattr(created, "isoformat") else created,
            "nft_snapshot":  snap,
        })
    return out


@router.post("/list")
async def list_nft(
    req: ListingCreate,
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(20, 60, "market")),
):
    """Publica un NFT a la venta. El NFT se marca como is_listed=True.
    La marca es condicional (solo si sigue sin listar): dos listados
    simultáneos del mismo NFT solo crean un anuncio."""
    if req.price_usdt < 0.10:
        raise HTTPException(status_code=400, detail="Precio mínimo: 0.10 USDT")
    db = get_db()
    nft = await db.gladiators.find_one({
        "token_id": req.gladiator_id,
        "owner_wallet": wallet,
        "is_burned": False,
        "is_listed": False,
    })
    if not nft:
        raise HTTPException(status_code=404, detail="NFT no encontrado o ya listado")

    marked = await db.gladiators.update_one(
        {"token_id": req.gladiator_id, "owner_wallet": wallet,
         "is_burned": False, "is_listed": False},
        {"$set": {"is_listed": True}},
    )
    if marked.modified_count == 0:
        raise HTTPException(status_code=404, detail="NFT no encontrado o ya listado")

    listing = {
        "gladiator_id": req.gladiator_id,
        "seller_wallet": wallet,
        "price_usdt":   round(req.price_usdt, 2),
        "nft_snapshot": nft,   # Snapshot del NFT al momento de listar
        "status":       "active",
        "created_at":   datetime.utcnow(),
    }
    result = await db.market_listings.insert_one(listing)
    logger.info(
        "market list wallet=%s gladiador=%s precio=%.2f USDT listing=%s",
        wallet, req.gladiator_id, listing["price_usdt"],
        str(result.inserted_id),
    )
    return {"listing_id": str(result.inserted_id)}


@router.post("/buy/{listing_id}")
async def buy_nft(
    listing_id: str,
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(20, 60, "market")),
):
    """Compra un NFT listado.

    Atómico por pasos: primero se RECLAMA el anuncio (find_one_and_update
    con status=active → sold); dos compradores simultáneos: solo uno lo
    reclama, el otro recibe 404. Después se cobra al comprador con $inc
    condicional (saldo >= precio) y se transfiere el NFT con filtro de
    vendedor+listado. Si algo falla tras el reclamo, se devuelve el
    anuncio a activo y se reembolsa lo cobrado.
    """
    from bson import ObjectId
    from bson.errors import InvalidId
    db = get_db()
    try:
        oid = ObjectId(listing_id)
    except (InvalidId, TypeError):
        raise HTTPException(status_code=404, detail="Listing no encontrado")

    # 1) Reclamar el anuncio: solo uno puede pasar de active a sold.
    listing = await db.market_listings.find_one_and_update(
        {"_id": oid, "status": "active"},
        {"$set": {"status": "sold", "buyer_wallet": wallet,
                  "sold_at": datetime.utcnow()}},
        return_document=ReturnDocument.AFTER,
    )
    if not listing:
        raise HTTPException(status_code=404, detail="Listing no encontrado")

    async def _rollback_listing():
        await db.market_listings.update_one(
            {"_id": oid},
            {"$set": {"status": "active"},
             "$unset": {"buyer_wallet": "", "sold_at": ""}},
        )

    if listing["seller_wallet"] == wallet:
        await _rollback_listing()
        raise HTTPException(status_code=400, detail="No puedes comprar tu propio NFT")

    platform_fee = round(listing["price_usdt"] * settings.MARKET_FEE_PCT, 2)
    seller_receives = round(listing["price_usdt"] - platform_fee, 2)

    # 2) Cobrar al comprador (solo si el saldo cubre).
    charged = await db.users.update_one(
        {"wallet_address": wallet,
         "usdt_balance": {"$gte": listing["price_usdt"]}},
        {"$inc": {"usdt_balance": -listing["price_usdt"]}},
    )
    if charged.modified_count == 0:
        await _rollback_listing()
        raise HTTPException(status_code=400, detail="Saldo USDT insuficiente")

    # 3) Pagar al vendedor.
    await db.users.update_one(
        {"wallet_address": listing["seller_wallet"]},
        {"$inc": {"usdt_balance": seller_receives}},
    )

    # 4) Transferir el NFT (revalidando vendedor y listado).
    moved = await db.gladiators.update_one(
        {"token_id": listing["gladiator_id"],
         "owner_wallet": listing["seller_wallet"], "is_listed": True},
        {"$set": {"owner_wallet": wallet, "is_listed": False}},
    )
    if moved.modified_count == 0:
        # No debería pasar (el anuncio estaba activo), pero si pasa:
        # reembolsar al comprador, quitar el pago al vendedor y
        # devolver el anuncio a activo.
        logger.error(
            "market buy: no se pudo transferir el NFT %s tras cobrar; "
            "revirtiendo compra listing=%s", listing["gladiator_id"],
            listing_id,
        )
        await db.users.update_one(
            {"wallet_address": wallet},
            {"$inc": {"usdt_balance": listing["price_usdt"]}},
        )
        await db.users.update_one(
            {"wallet_address": listing["seller_wallet"]},
            {"$inc": {"usdt_balance": -seller_receives}},
        )
        await _rollback_listing()
        raise HTTPException(
            status_code=500, detail="No se pudo completar la compra"
        )

    logger.info(
        "market buy comprador=%s vendedor=%s gladiador=%s pagado=%.2f "
        "USDT fee=%.2f listing=%s",
        wallet, listing["seller_wallet"], listing["gladiator_id"],
        listing["price_usdt"], platform_fee, listing_id,
    )
    # La comisión del 5% va a la tesorería (economía v2).
    await record_safe(db, platform_fee, "market_fee", listing_id)
    return {"success": True, "paid": listing["price_usdt"], "platform_fee": platform_fee}


@router.delete("/listings/{listing_id}")
async def cancel_listing(
    listing_id: str,
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(20, 60, "market")),
):
    """Cancela un anuncio propio.

    Solo el vendedor puede cancelar su anuncio (otro usuario recibe
    403). La cancelación es ATÓMICA: find_one_and_update con filtro
    _id + seller_wallet + status=active → cancelled; dos
    cancelaciones simultáneas (o una compra simultánea) solo pasan
    una vez, la otra recibe 409 porque el anuncio ya no está activo.
    El NFT vuelve a quedar sin listar (is_listed=False) para que se
    pueda vender de nuevo o usar en batalla/forja.
    """
    from bson import ObjectId
    from bson.errors import InvalidId
    db = get_db()
    try:
        oid = ObjectId(listing_id)
    except (InvalidId, TypeError):
        raise HTTPException(status_code=404, detail="Listing no encontrado")

    listing = await db.market_listings.find_one({"_id": oid})
    if not listing:
        raise HTTPException(status_code=404, detail="Listing no encontrado")
    if listing["seller_wallet"] != wallet:
        raise HTTPException(status_code=403, detail="Solo puedes cancelar tus propios anuncios")
    if listing["status"] != "active":
        raise HTTPException(status_code=409, detail="El anuncio ya no está activo")

    cancelled = await db.market_listings.find_one_and_update(
        {"_id": oid, "seller_wallet": wallet, "status": "active"},
        {"$set": {"status": "cancelled", "cancelled_at": datetime.utcnow()}},
        return_document=ReturnDocument.AFTER,
    )
    if not cancelled:
        # Perdió la carrera (compra o cancelación simultánea): re-leer
        # para devolver el error correcto.
        current = await db.market_listings.find_one({"_id": oid})
        if not current or current["status"] != "active":
            raise HTTPException(status_code=409, detail="El anuncio ya no está activo")
        raise HTTPException(status_code=404, detail="Listing no encontrado")

    # El NFT vuelve a estar disponible (no listado).
    unmarked = await db.gladiators.update_one(
        {"token_id": cancelled["gladiator_id"],
         "owner_wallet": wallet, "is_listed": True},
        {"$set": {"is_listed": False}},
    )
    if unmarked.modified_count == 0:
        logger.warning(
            "market cancel: no se pudo desmarcar is_listed del NFT %s "
            "listing=%s", cancelled["gladiator_id"], listing_id,
        )

    logger.info(
        "market cancel vendedor=%s gladiador=%s listing=%s",
        wallet, cancelled["gladiator_id"], listing_id,
    )
    return {"success": True, "listing_id": listing_id, "status": "cancelled"}


@router.post("/tick/buy")
async def buy_tick(
    req: BuyTick,
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(20, 60, "market")),
):
    """Compra $TICK con USDT a precio fijo. El cobro es condicional
    (saldo >= importe): dos compras simultáneas no pueden gastar el
    mismo USDT dos veces. El $TICK comprado va a `tick_unlocked`
    (sin candado): se vende libre, sin tope (ver
    services/tick_service.py). El USDT gastado va a la tesorería."""
    if req.usdt_amount < 0.10:
        raise HTTPException(status_code=400, detail="Mínimo 0.10 USDT")
    db = get_db()
    tick_received = int(req.usdt_amount * settings.TICK_BUY_RATE)
    await ensure_tick_split(db, wallet)
    res = await db.users.update_one(
        {"wallet_address": wallet,
         "usdt_balance": {"$gte": req.usdt_amount}},
        {"$inc": {"usdt_balance": -req.usdt_amount,
                  "tick_balance": tick_received,
                  "tick_unlocked": tick_received,
                  "tick_bought": tick_received}},
    )
    if res.modified_count == 0:
        raise HTTPException(status_code=400, detail="Saldo USDT insuficiente")
    await record_safe(db, round(req.usdt_amount, 2), "tick_buy", wallet)
    logger.info(
        "market tick/buy wallet=%s usdt=%.2f tick=+%d (sin candado)",
        wallet, req.usdt_amount, tick_received,
    )
    return {"tick_received": tick_received, "usdt_spent": req.usdt_amount}


@router.post("/tick/sell")
async def sell_tick(
    req: SellTick,
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(20, 60, "market")),
):
    """Vende $TICK por USDT con fee del 20%.

    Economía v2 (2026-11-28): mínimo 20 $TICK por venta, SIN tope
    diario de retiro. Se vende primero el sin candado (libre) y
    luego el con candado. La ventana mensual de 500 es un proceso
    aparte (POST /api/market/tick/sell-window, ver
    services/tick_service.py). El débito se actualiza en una sola
    operación atómica (apply_sale). El USDT pagado sale de la
    tesorería. La respuesta trae window_remaining solo como dato
    informativo (la venta normal no la usa ni la toca)."""
    if req.tick_amount < settings.TICK_MIN_SALE:
        raise HTTPException(
            status_code=400,
            detail=f"Mínimo {settings.TICK_MIN_SALE} $TICK")
    db = get_db()
    usdt_received = round(req.tick_amount * settings.TICK_SELL_RATE, 2)
    try:
        result = await apply_sale(db, wallet, req.tick_amount, usdt_received)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_safe(db, -usdt_received, "tick_sell", wallet)
    logger.info(
        "market tick/sell wallet=%s tick=-%d usdt=+%.2f "
        "(unlocked=%d locked=%d)",
        wallet, req.tick_amount, usdt_received,
        result["from_unlocked"], result["from_locked"],
    )
    return {
        "usdt_received": usdt_received,
        "tick_sold": req.tick_amount,
        "from_unlocked": result["from_unlocked"],
        "from_locked": result["from_locked"],
        "sold_from_unlocked": result["from_unlocked"],
        "sold_from_locked": result["from_locked"],
        "window_remaining": result["window_remaining_after"],
        "tick_balance": result["tick_balance_after"],
        "tick_locked": result["tick_locked_after"],
        "tick_unlocked": result["tick_unlocked_after"],
    }


@router.post("/tick/sell-window")
async def sell_tick_window(
    req: SellTick,
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(20, 60, "market")),
):
    """Vende $TICK CON CANDADO por USDT con fee del 20%, usando la
    ventana mensual (proceso aparte, decisión 2026-11-27).

    Solo vende con candado, hasta lo que queda de ventana (500/mes).
    El sin candado NO se vende aquí: se vende libre por la venta
    normal (POST /api/market/tick/sell). No toca ningún tope diario
    (ya no existe). El débito y el contador de la ventana se
    actualizan en una sola operación atómica (apply_window_sale).
    El USDT pagado sale de la tesorería."""
    if req.tick_amount < settings.TICK_WINDOW_MIN_SALE:
        raise HTTPException(
            status_code=400,
            detail=f"Mínimo {settings.TICK_WINDOW_MIN_SALE} $TICK")
    db = get_db()
    usdt_received = round(req.tick_amount * settings.TICK_SELL_RATE, 2)
    try:
        result = await apply_window_sale(db, wallet, req.tick_amount,
                                         usdt_received)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_safe(db, -usdt_received, "tick_sell_window", wallet)
    logger.info(
        "market tick/sell-window wallet=%s tick=-%d usdt=+%.2f "
        "(ventana=%d restante=%d)",
        wallet, req.tick_amount, usdt_received,
        result["from_earned_window"], result["window_remaining_after"],
    )
    return {
        "usdt_received": usdt_received,
        "tick_sold": req.tick_amount,
        "sold_from_earned_window": result["from_earned_window"],
        "window_remaining": result["window_remaining_after"],
        "tick_balance": result["tick_balance_after"],
        "tick_locked": result["tick_locked_after"],
        "tick_unlocked": result["tick_unlocked_after"],
    }


@router.post("/packs/recluta")
async def claim_starter_pack(
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(5, 60, "pack")),
):
    """Paquete Recluta — PRIMERA VEZ, 1 por cuenta.

    5 NFTs generados EN EL SERVIDOR (sorteos reales de linaje y rareza,
    los mismos de config.py) + 100 $TICK; el primer NFT nace en Lv25.
    El reclamo es atómico: find_one_and_update con
    starter_pack_claimed != True, así dos reclamos simultáneos no
    pueden colarse. Si ya lo reclamó, 403.
    Cobro: 15 USDT del saldo del servidor si lo tiene. Si no lo tiene,
    se permite el reclamo UNA vez como beta (todavía no hay depósitos
    de donde cobrar) y queda en el log.
    TODO(depósitos): cuando existan depósitos, el reclamo beta debe
    desaparecer y el cobro de 15 USDT debe ser obligatorio.
    """
    db = get_db()
    user = await db.users.find_one_and_update(
        {"wallet_address": wallet.lower(), "starter_pack_claimed": {"$ne": True}},
        {"$set": {"starter_pack_claimed": True}},
        return_document=ReturnDocument.AFTER,
    )
    if not user:
        raise HTTPException(status_code=403, detail="Ya reclamaste el Paquete Recluta")

    # El bonus de 100 $TICK es CON CANDADO (ver services/tick_service.py):
    # se acredita a tick_locked, no a tick_unlocked.
    user = await ensure_tick_split(db, wallet.lower(), user)

    created_ids = []
    try:
        # Cobro si hay saldo; si no, reclamo beta (sin depósitos aún).
        charged_usdt = 0.0
        if user.get("usdt_balance", 0) >= settings.PACK_RECLUTA_PRICE_USDT:
            await db.users.update_one(
                {"wallet_address": wallet.lower()},
                {"$inc": {"usdt_balance": -settings.PACK_RECLUTA_PRICE_USDT}},
            )
            charged_usdt = settings.PACK_RECLUTA_PRICE_USDT
        else:
            logger.warning(
                "Paquete Recluta beta sin cobro para %s "
                "(saldo USDT %.2f < %.2f; depósitos aún no existen)",
                wallet.lower(), user.get("usdt_balance", 0),
                settings.PACK_RECLUTA_PRICE_USDT,
            )

        # 5 NFTs con los sorteos reales (linaje + rareza independientes).
        oracle_mults = {}
        try:
            from services.oracle_service import OracleService
            oracle_mults = OracleService.get_cached_multipliers()
        except Exception:
            oracle_mults = {}
        gladiators = []
        for i in range(settings.PACK_RECLUTA_COUNT):
            tier = roll_lineage_tier(random.uniform(0, 100))
            pool = [k for k, v in CRYPTO_ATTRIBUTE_MAP.items() if v["tier"] == tier]
            lineage = random.choice(pool) if pool else "ADA"
            race = random.choice(list(RACE_MODIFIERS.keys()))
            rarity = roll_rarity(random.uniform(0, 100))
            g = Gladiator(
                token_id=str(uuid.uuid4()),
                owner_wallet=wallet.lower(),
                race=race,
                lineage=lineage,
                rarity=rarity,
                level=25 if i == 0 else 1,  # el primero nace en Lv25
                xp=0,
                rebirths=0,
            )
            doc = g.model_dump()
            await db.gladiators.insert_one(doc)
            created_ids.append(doc["token_id"])
            doc.pop("_id", None)  # insert_one añade _id (ObjectId); no se serializa
            gladiators.append({**doc, "computed_stats": g.compute_stats(oracle_mults)})

        await db.users.update_one(
            {"wallet_address": wallet.lower()},
            {"$inc": {"tick_balance": settings.PACK_RECLUTA_TICK_BONUS,
                      "tick_locked": settings.PACK_RECLUTA_TICK_BONUS,
                      "tick_earned": settings.PACK_RECLUTA_TICK_BONUS}},
        )
        # Si se cobró de verdad, los 15 USDT van a la tesorería
        # (el reclamo beta gratis suma 0).
        if charged_usdt > 0:
            await record_safe(db, charged_usdt, "pack_recluta", wallet.lower())
    except Exception:
        # Si algo falló a mitad: devolver el reclamo para no dejar al
        # usuario marcado sin sus NFTs, y borrar los que sí se crearon.
        await db.users.update_one(
            {"wallet_address": wallet.lower()},
            {"$set": {"starter_pack_claimed": False}},
        )
        if created_ids:
            await db.gladiators.delete_many({"token_id": {"$in": created_ids}})
        raise

    logger.info(
        "market pack/recluta wallet=%s gladiadores=%d tick=+%d "
        "cobrado_usdt=%.2f beta_sin_cobro=%s",
        wallet.lower(), len(gladiators), settings.PACK_RECLUTA_TICK_BONUS,
        charged_usdt, charged_usdt == 0,
    )
    return {
        "gladiators": gladiators,
        "tick_bonus": settings.PACK_RECLUTA_TICK_BONUS,
        "charged_usdt": charged_usdt,
        "beta_no_charge": charged_usdt == 0,
    }
