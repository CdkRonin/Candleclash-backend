import logging
import random
import uuid

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from routers.auth import get_current_user
from services.kill_switch import require_value_routes
from services.money import (
    cents_to_dollars,
    dollars_to_cents,
    ensure_usdt_cents,
    fee_cents,
    tick_to_usdt_cents,
    usdt_cents_of,
    usdt_cents_to_tick,
)
from services.rate_limit import wallet_rate_limit
from services.tick_service import (
    apply_sale, apply_window_sale, ensure_tick_split,
)
from services.treasury_service import record_or_queue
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
    price_usdt:   float   # Dólares en el borde; dentro se guarda en centavos


class BuyTick(BaseModel):
    usdt_amount: float    # Dólares en el borde; dentro se guarda en centavos
    idempotency_key: str | None = None  # Opcional: reintento seguro


async def _claim_tick_buy_intent(db, wallet: str, idempotency_key: str):
    """Reclama un intento de compra de $TICK (mismo protocolo que
    las cajas: índice único (wallet, idempotency_key); devuelve None
    si es el primer intento, o el documento guardado si la clave ya
    se usó). Arreglo auditoría run-2, LOW tick-buy-no-idempotency:
    antes un reintento de red cobraba el USDT dos veces."""
    try:
        await db.tick_buy_idempotency.insert_one({
            "wallet_address": wallet,
            "idempotency_key": idempotency_key,
            "status": "processing",
            "result": None,
            "created_at": datetime.utcnow(),
        })
        return None
    except DuplicateKeyError:
        return await db.tick_buy_idempotency.find_one({
            "wallet_address": wallet,
            "idempotency_key": idempotency_key,
        })


async def _complete_tick_buy_intent(db, wallet: str, idempotency_key: str,
                                    result: dict):
    await db.tick_buy_idempotency.update_one(
        {"wallet_address": wallet, "idempotency_key": idempotency_key},
        {"$set": {"status": "completed", "result": result}},
    )


async def _drop_tick_buy_intent(db, wallet: str, idempotency_key: str):
    """Borra el intento fallido para que el cliente pueda reintentar
    con la misma clave."""
    await db.tick_buy_idempotency.delete_one({
        "wallet_address": wallet, "idempotency_key": idempotency_key})


class SellTick(BaseModel):
    tick_amount: int


def _listing_price_cents(listing: dict) -> int:
    """Precio de un anuncio en centavos (campo nuevo; si falta,
    se convierte del precio viejo en dólares)."""
    if listing.get("price_usdt_cents") is not None:
        return int(listing["price_usdt_cents"])
    return dollars_to_cents(listing.get("price_usdt", 0))


@router.get("/listings")
async def get_listings():
    """Todos los NFTs en venta en el P2P (activos).

    Serialización manual: el doc de Mongo trae ObjectId (_id) y
    datetimes, que FastAPI no puede serializar a JSON (antes este
    endpoint devolvía 500 en cuanto había un anuncio real). Se
    devuelve listing_id como string y el snapshot limpio, con los
    computed_stats del oráculo para que el frontend no recalcule.
    El precio se devuelve en dólares (contrato estable).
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
        # Los computed_stats se calculan del documento VIVO cuando
        # existe (arreglo auditoría run-2, stale-snapshot): el
        # snapshot es del momento de listar y puede haber quedado
        # viejo (forja posterior, etc.); la ficha muestra los stats
        # reales del NFT que se compra, no los de hace días.
        live = await db.gladiators.find_one(
            {"token_id": d["gladiator_id"]})
        source = live if live else snap
        try:
            g = Gladiator(**{k: v for k, v in source.items() if k in Gladiator.model_fields})
            snap["computed_stats"] = g.compute_stats(oracle_mults)
        except Exception:
            snap["computed_stats"] = None
        created = d.get("created_at")
        out.append({
            "listing_id":    str(d["_id"]),
            "gladiator_id":  d["gladiator_id"],
            "seller_wallet": d["seller_wallet"],
            "price_usdt":    cents_to_dollars(_listing_price_cents(d)),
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
    _guard=Depends(require_value_routes),
):
    """Publica un NFT a la venta. El NFT se marca como is_listed=True.
    La marca es condicional (solo si sigue sin listar): dos listados
    simultáneos del mismo NFT solo crean un anuncio. El precio se
    guarda en centavos enteros (price_usdt_cents); price_usdt en
    dólares se mantiene por compatibilidad de lectura."""
    price_cents = dollars_to_cents(req.price_usdt)
    if price_cents < 10:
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

    # Un gladiador en duelo táctico activo no se puede listar
    # (arreglo auditoría run-2, snapshot-freeze): venderlo a mitad
    # de duelo dejaría al duelo sin luchador y la entrada perdida.
    active_duel = await db.duels.find_one({
        "player_wallet": wallet,
        "status": "active",
        "$or": [{"gladiator_id": req.gladiator_id},
                {"gladiator_ids": req.gladiator_id}],
    })
    if active_duel:
        raise HTTPException(
            status_code=400,
            detail="El gladiador está en un duelo activo")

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
        "price_usdt":   cents_to_dollars(price_cents),
        "price_usdt_cents": price_cents,
        "nft_snapshot": nft,   # Snapshot del NFT al momento de listar
        "status":       "active",
        "created_at":   datetime.utcnow(),
    }
    try:
        result = await db.market_listings.insert_one(listing)
    except Exception:
        # El anuncio no se creó: desmarcar el NFT para que no quede
        # listado sin anuncio (arreglo auditoría run-2, M16).
        await db.gladiators.update_one(
            {"token_id": req.gladiator_id, "owner_wallet": wallet,
             "is_listed": True},
            {"$set": {"is_listed": False}},
        )
        raise HTTPException(
            status_code=500, detail="No se pudo publicar el anuncio")
    logger.info(
        "market list wallet=%s gladiador=%s precio=%.2f USDT listing=%s",
        wallet, req.gladiator_id, cents_to_dollars(price_cents),
        str(result.inserted_id),
    )
    return {"listing_id": str(result.inserted_id)}


@router.post("/buy/{listing_id}")
async def buy_nft(
    listing_id: str,
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(20, 60, "market")),
    _guard=Depends(require_value_routes),
):
    """Compra un NFT listado.

    Atómico por pasos: primero se RECLAMA el anuncio (find_one_and_update
    con status=active → sold); dos compradores simultáneos: solo uno lo
    reclama, el otro recibe 404. Después se cobra al comprador con $inc
    condicional (saldo >= precio) y se transfiere el NFT con filtro de
    vendedor+listado. Si algo falla tras el reclamo, se devuelve el
    anuncio a activo y se reembolsa lo cobrado. Todos los montos USDT
    son centavos enteros (arreglo auditoría 3B); la respuesta sigue
    en dólares.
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

    # El NFT no puede estar quemado: la forja ya no quema listados
    # (ver routers/forge.py), pero si un anuncio viejo apunta a un
    # NFT quemado, no se cobra nada y se cancela el anuncio.
    glad = await db.gladiators.find_one({"token_id": listing["gladiator_id"]})
    if not glad or glad.get("is_burned"):
        await db.market_listings.update_one(
            {"_id": oid},
            {"$set": {"status": "cancelled",
                      "cancelled_at": datetime.utcnow()}},
        )
        raise HTTPException(
            status_code=410, detail="El NFT ya no está disponible")

    price_cents = _listing_price_cents(listing)
    platform_fee_cents = fee_cents(price_cents)
    seller_receives_cents = price_cents - platform_fee_cents

    # Migrar saldos legados (float en dólares) a centavos antes de
    # comparar/cobrar: si no, el filtro $gte compararía dólares
    # contra centavos.
    await ensure_usdt_cents(db, wallet)
    await ensure_usdt_cents(db, listing["seller_wallet"])

    # Validar el saldo del vendedor ANTES de cobrar al comprador
    # (arreglo auditoría run-2, market-buy-nft-seller-payment):
    # un saldo no numérico (str/dict) haría fallar el $inc del pago
    # DESPUÉS de cobrar, dejando al comprador sin NFT y sin dinero.
    # Se normaliza a 0 con aviso (un saldo corrupto nunca se
    # interpreta como dinero).
    seller_doc = await db.users.find_one(
        {"wallet_address": listing["seller_wallet"]})
    if not seller_doc:
        await _rollback_listing()
        raise HTTPException(
            status_code=500, detail="No se pudo completar la compra")
    seller_balance = seller_doc.get("usdt_balance")
    if not isinstance(seller_balance, int) or isinstance(seller_balance, bool):
        logger.warning(
            "market buy: saldo USDT del vendedor %s no numérico "
            "(%r); se normaliza a 0",
            listing["seller_wallet"], seller_balance)
        await db.users.update_one(
            {"wallet_address": listing["seller_wallet"]},
            {"$set": {"usdt_balance": 0}},
        )

    # 2) Cobrar al comprador (solo si el saldo cubre).
    charged = await db.users.update_one(
        {"wallet_address": wallet,
         "usdt_balance": {"$gte": price_cents}},
        {"$inc": {"usdt_balance": -price_cents}},
    )
    if charged.modified_count == 0:
        await _rollback_listing()
        raise HTTPException(status_code=400, detail="Saldo USDT insuficiente")

    # 3) Pagar al vendedor y 4) transferir el NFT, con compensación:
    # si algo falla aquí, se reembolsa al comprador, se revierte el
    # pago al vendedor (best-effort) y el anuncio vuelve a activo.
    # Antes el pago al vendedor no comprobaba modified_count y un
    # fallo del $inc dejaba al comprador cobrado sin NFT.
    seller_paid = False
    try:
        paid = await db.users.update_one(
            {"wallet_address": listing["seller_wallet"]},
            {"$inc": {"usdt_balance": seller_receives_cents}},
        )
        if paid.modified_count == 0:
            raise RuntimeError("no se pudo pagar al vendedor")
        seller_paid = True
        moved = await db.gladiators.update_one(
            {"token_id": listing["gladiator_id"],
             "owner_wallet": listing["seller_wallet"], "is_listed": True,
             "is_burned": False},
            {"$set": {"owner_wallet": wallet, "is_listed": False}},
        )
        if moved.modified_count == 0:
            raise RuntimeError("no se pudo transferir el NFT")
    except Exception as e:
        logger.error(
            "market buy: falló el pago/transferencia del NFT %s "
            "tras cobrar; revirtiendo compra listing=%s (%s)",
            listing["gladiator_id"], listing_id, e,
        )
        await db.users.update_one(
            {"wallet_address": wallet},
            {"$inc": {"usdt_balance": price_cents}},
        )
        if seller_paid:
            await db.users.update_one(
                {"wallet_address": listing["seller_wallet"]},
                {"$inc": {"usdt_balance": -seller_receives_cents}},
            )
        await _rollback_listing()
        raise HTTPException(
            status_code=500, detail="No se pudo completar la compra"
        )

    logger.info(
        "market buy comprador=%s vendedor=%s gladiador=%s pagado=%.2f "
        "USDT fee=%.2f listing=%s",
        wallet, listing["seller_wallet"], listing["gladiator_id"],
        cents_to_dollars(price_cents),
        cents_to_dollars(platform_fee_cents), listing_id,
    )
    # La comisión del 5% va a la tesorería (economía v2).
    await record_or_queue(db, platform_fee_cents, "market_fee", listing_id)
    return {"success": True, "paid": cents_to_dollars(price_cents),
            "platform_fee": cents_to_dollars(platform_fee_cents)}


@router.delete("/listings/{listing_id}")
async def cancel_listing(
    listing_id: str,
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(20, 60, "market")),
    _guard=Depends(require_value_routes),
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
    _guard=Depends(require_value_routes),
):
    """Compra $TICK con USDT a precio fijo. El cobro es condicional
    (saldo >= importe): dos compras simultáneas no pueden gastar el
    mismo USDT dos veces. El $TICK comprado va a `tick_unlocked`
    (sin candado): se vende libre, sin tope (ver
    services/tick_service.py). El USDT gastado va a la tesorería.
    Tasa sin tocar: 1 USDT = 10 $TICK (10 centavos = 1 $TICK).
    Con idempotency_key, un reintento del mismo intento devuelve el
    resultado guardado sin cobrar dos veces."""
    usdt_cents = dollars_to_cents(req.usdt_amount)
    if usdt_cents < 10:
        raise HTTPException(status_code=400, detail="Mínimo 0.10 USDT")
    db = get_db()
    if req.idempotency_key:
        prior = await _claim_tick_buy_intent(db, wallet, req.idempotency_key)
        if prior is not None:
            if prior.get("status") == "completed" and prior.get("result"):
                return prior["result"]
            raise HTTPException(
                status_code=409,
                detail="Esa compra ya está en curso, reintenta en un momento")
    tick_received = usdt_cents_to_tick(usdt_cents)
    await ensure_tick_split(db, wallet)
    await ensure_usdt_cents(db, wallet)
    res = await db.users.update_one(
        {"wallet_address": wallet,
         "usdt_balance": {"$gte": usdt_cents}},
        {"$inc": {"usdt_balance": -usdt_cents,
                  "tick_balance": tick_received,
                  "tick_unlocked": tick_received,
                  "tick_bought": tick_received}},
    )
    if res.modified_count == 0:
        if req.idempotency_key:
            await _drop_tick_buy_intent(db, wallet, req.idempotency_key)
        raise HTTPException(status_code=400, detail="Saldo USDT insuficiente")
    await record_or_queue(db, usdt_cents, "tick_buy", wallet)
    logger.info(
        "market tick/buy wallet=%s usdt=%.2f tick=+%d (sin candado)",
        wallet, cents_to_dollars(usdt_cents), tick_received,
    )
    result = {"tick_received": tick_received,
              "usdt_spent": cents_to_dollars(usdt_cents)}
    if req.idempotency_key:
        await _complete_tick_buy_intent(db, wallet, req.idempotency_key, result)
    return result


@router.post("/tick/sell")
async def sell_tick(
    req: SellTick,
    wallet: str = Depends(get_current_user),
    _limit=Depends(wallet_rate_limit(20, 60, "market")),
    _guard=Depends(require_value_routes),
):
    """Vende $TICK por USDT con fee del 20%.

    Economía v2 (2026-11-28): mínimo 20 $TICK por venta, SIN tope
    diario de retiro. Se vende primero el sin candado (libre) y
    luego el con candado. La ventana mensual de 500 es un proceso
    aparte (POST /api/market/tick/sell-window, ver
    services/tick_service.py). El débito se actualiza en una sola
    operación atómica (apply_sale). El USDT pagado sale de la
    tesorería. La respuesta trae window_remaining solo como dato
    informativo (la venta normal no la usa ni la toca). Tasa sin
    tocar: 10 $TICK = 0.80 USDT (1 $TICK = 8 centavos exactos)."""
    if req.tick_amount < settings.TICK_MIN_SALE:
        raise HTTPException(
            status_code=400,
            detail=f"Mínimo {settings.TICK_MIN_SALE} $TICK")
    db = get_db()
    usdt_cents = tick_to_usdt_cents(req.tick_amount)
    try:
        result = await apply_sale(db, wallet, req.tick_amount, usdt_cents)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_or_queue(db, -usdt_cents, "tick_sell", wallet)
    logger.info(
        "market tick/sell wallet=%s tick=-%d usdt=+%.2f "
        "(unlocked=%d locked=%d)",
        wallet, req.tick_amount, cents_to_dollars(usdt_cents),
        result["from_unlocked"], result["from_locked"],
    )
    return {
        "usdt_received": cents_to_dollars(usdt_cents),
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
    _guard=Depends(require_value_routes),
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
    usdt_cents = tick_to_usdt_cents(req.tick_amount)
    try:
        result = await apply_window_sale(db, wallet, req.tick_amount,
                                         usdt_cents)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_or_queue(db, -usdt_cents, "tick_sell_window", wallet)
    logger.info(
        "market tick/sell-window wallet=%s tick=-%d usdt=+%.2f "
        "(ventana=%d restante=%d)",
        wallet, req.tick_amount, cents_to_dollars(usdt_cents),
        result["from_earned_window"], result["window_remaining_after"],
    )
    return {
        "usdt_received": cents_to_dollars(usdt_cents),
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
    _guard=Depends(require_value_routes),
):
    """Paquete Recluta — PRIMERA VEZ, 1 por cuenta.

    5 NFTs generados EN EL SERVIDOR (sorteos reales de linaje y rareza,
    los mismos de config.py) + 100 $TICK; el primer NFT nace en Lv25.
    El reclamo es atómico: find_one_and_update con
    starter_pack_claimed != True, así dos reclamos simultáneos no
    pueden colarse. Si ya lo reclamó, 403.
    Cobro: 15 USDT (1500 centavos) del saldo del servidor si lo tiene.
    Si no lo tiene, se permite el reclamo UNA vez como beta (todavía
    no hay depósitos de donde cobrar) y queda en el log.
    TODO(depósitos): cuando existan depósitos, el reclamo beta debe
    desaparecer y el cobro de 15 USDT debe ser obligatorio.
    Si algo falla a mitad, se revierte TODO: reclamo, NFTs creados
    y USDT cobrado (arreglo auditoría 3A: antes el USDT cobrado no
    se devolvía en el rollback).
    """
    db = get_db()
    pack_price_cents = dollars_to_cents(settings.PACK_RECLUTA_PRICE_USDT)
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
    user = await ensure_usdt_cents(db, wallet.lower(), user)

    created_ids = []
    charged_cents = 0
    try:
        # Cobro si hay saldo; si no, reclamo beta (sin depósitos aún).
        # El cobro es condicional ($gte): si el saldo cambió entre la
        # lectura y el cobro, no se cobra y cae a beta con aviso.
        if usdt_cents_of(user) >= pack_price_cents:
            charged = await db.users.update_one(
                {"wallet_address": wallet.lower(),
                 "usdt_balance": {"$gte": pack_price_cents}},
                {"$inc": {"usdt_balance": -pack_price_cents}},
            )
            if charged.modified_count == 1:
                charged_cents = pack_price_cents
            else:
                logger.warning(
                    "Paquete Recluta: el saldo cambió antes del cobro "
                    "para %s; reclamo beta", wallet.lower())
        if charged_cents == 0:
            logger.warning(
                "Paquete Recluta beta sin cobro para %s "
                "(saldo USDT %.2f < %.2f; depósitos aún no existen)",
                wallet.lower(), cents_to_dollars(usdt_cents_of(user)),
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
                level=1,  # todos nacen en Lv1 (decisión de Yordi 2026-11-29)
                xp=0,
                rebirths=0,
            )
            doc = g.model_dump()
            await db.gladiators.insert_one(doc)
            created_ids.append(doc["token_id"])
            doc.pop("_id", None)  # insert_one añade _id (ObjectId); no se serializa
            gladiators.append({**doc, "computed_stats": g.compute_stats(oracle_mults)})

        # El bono de 100 $TICK del pack beta (sin cobro) queda
        # marcado como tick_beta_locked: NO se puede vender por
        # USDT hasta que la cuenta tenga un depósito (arreglo
        # auditoría run-2, HIGH pack-recluta-sybil: sin esto una
        # wallet fresca farmeaba 100 $TICK vendibles + 5 NFTs por
        # $0). El pack NO deja de ser gratis: el $TICK se gasta
        # igual dentro del juego (cajas, forja, entradas); solo el
        # retiro a USDT espera al primer depósito. Cuando el pack
        # se cobra (con depósitos), el bono es TICK normal.
        beta_inc = ({"tick_beta_locked": settings.PACK_RECLUTA_TICK_BONUS}
                    if charged_cents == 0 else {})
        await db.users.update_one(
            {"wallet_address": wallet.lower()},
            {"$inc": {"tick_balance": settings.PACK_RECLUTA_TICK_BONUS,
                      "tick_locked": settings.PACK_RECLUTA_TICK_BONUS,
                      "tick_earned": settings.PACK_RECLUTA_TICK_BONUS,
                      **beta_inc}},
        )
        # Si se cobró de verdad, los 15 USDT van a la tesorería
        # (el reclamo beta gratis suma 0).
        if charged_cents > 0:
            await record_or_queue(db, charged_cents, "pack_recluta", wallet.lower())
    except Exception:
        # Si algo falló a mitad: devolver el reclamo para no dejar al
        # usuario marcado sin sus NFTs, borrar los que sí se crearon
        # y DEVOLVER el USDT cobrado.
        await db.users.update_one(
            {"wallet_address": wallet.lower()},
            {"$set": {"starter_pack_claimed": False}},
        )
        if created_ids:
            await db.gladiators.delete_many({"token_id": {"$in": created_ids}})
        if charged_cents > 0:
            await db.users.update_one(
                {"wallet_address": wallet.lower()},
                {"$inc": {"usdt_balance": charged_cents}},
            )
        raise

    logger.info(
        "market pack/recluta wallet=%s gladiadores=%d tick=+%d "
        "cobrado_usdt=%.2f beta_sin_cobro=%s",
        wallet.lower(), len(gladiators), settings.PACK_RECLUTA_TICK_BONUS,
        cents_to_dollars(charged_cents), charged_cents == 0,
    )
    return {
        "gladiators": gladiators,
        "tick_bonus": settings.PACK_RECLUTA_TICK_BONUS,
        "charged_usdt": cents_to_dollars(charged_cents),
        "beta_no_charge": charged_cents == 0,
    }
