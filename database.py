from motor.motor_asyncio import AsyncIOMotorClient
from config import settings
import logging

logger = logging.getLogger(__name__)

client: AsyncIOMotorClient = None
db = None


async def connect_db():
    global client, db
    client = AsyncIOMotorClient(settings.MONGODB_URL)
    db = client[settings.DB_NAME]
    # Crear índices al arrancar
    await db.users.create_index("wallet_address", unique=True)
    await db.gladiators.create_index([("owner_wallet", 1), ("token_id", 1)])
    # token_id único en toda la colección: dos gladiadores no pueden
    # compartir token_id (antes solo existía el índice compuesto por
    # owner+token, así que un duplicado entre wallets distintas o por
    # un fallo de inserción no se detectaba). Si ya hubiera duplicados
    # en los datos, el índice no se crea y el ARRANQUE FALLA (arreglo
    # auditoría run-2, token_id-unique-index-fail-open): antes se
    # tragaba la excepción y el servidor seguía sin la garantía de
    # unicidad que todo el código de forja/mercado asume. Con
    # duplicados reales hay que limpiarlos a mano antes de arrancar.
    try:
        await db.gladiators.create_index("token_id", unique=True)
    except Exception as e:
        logger.error(
            "No se pudo crear el índice único token_id (¿duplicados "
            "existentes?): %s", e
        )
        raise RuntimeError(
            "Índice único token_id no creado: limpia los token_id "
            "duplicados en gladiators antes de arrancar"
        ) from e
    await db.market_listings.create_index("status")
    await db.oracle_snapshots.create_index([("symbol", 1), ("timestamp", -1)])
    # Misiones diarias: reclamo único por wallet+misión+día (UTC) y
    # verificación de progreso con datos del servidor.
    await db.mission_claims.create_index(
        [("wallet_address", 1), ("mission_id", 1), ("date", 1)], unique=True)
    await db.forge_actions.create_index([("wallet_address", 1), ("timestamp", -1)])
    await db.battles.create_index([("player_wallet", 1), ("timestamp", -1)])
    # Duelos tácticos: un documento por duelo, con su estado por rondas.
    await db.duels.create_index("duel_id", unique=True)
    await db.duels.create_index([("player_wallet", 1), ("status", 1)])
    # Coliseo táctico: un documento por evento. Solo puede haber un
    # coliseo activo a la vez (índice único parcial sobre status).
    await db.coliseums.create_index("coliseum_id", unique=True)
    await db.coliseums.create_index(
        "status", unique=True,
        partialFilterExpression={"status": "active"})
    await db.coliseums.create_index([("status", 1), ("created_at", -1)])
    # Cajas reales (economía v2): compras por wallet y día (la
    # misión 'boxes' cuenta las compras de hoy).
    await db.box_purchases.create_index(
        [("wallet_address", 1), ("date", 1)])
    await db.box_purchases.create_index(
        [("wallet_address", 1), ("created_at", -1)])
    # Idempotencia de compra de cajas (arreglo auditoría 3A): una
    # clave por wallet, un solo intento.
    await db.box_idempotency.create_index(
        [("wallet_address", 1), ("idempotency_key", 1)], unique=True)
    # Idempotencia de compra de $TICK (arreglo auditoría run-2, LOW
    # tick-buy-no-idempotency): una clave por wallet, un solo intento.
    await db.tick_buy_idempotency.create_index(
        [("wallet_address", 1), ("idempotency_key", 1)], unique=True)
    # Libro de pagos del coliseo (arreglo auditoría 3A): un premio
    # por coliseo+wallet, reclamado una sola vez.
    await db.coliseum_payments.create_index(
        [("coliseum_id", 1), ("wallet", 1)], unique=True)
    # Tesorería (economía v2): un solo documento + eventos por mes.
    await db.treasury.create_index("treasury_id", unique=True)
    await db.treasury_events.create_index(
        [("month", 1), ("created_at", -1)])
    # Outbox de tesorería (arreglo auditoría run-2, M22/M23):
    # movimientos que fallaron al registrarse, pendientes de replay.
    await db.treasury_outbox.create_index("event_id", unique=True)
    await db.treasury_outbox.create_index("created_at")
    print("✅ MongoDB conectado")


async def close_db():
    if client:
        client.close()


def get_db():
    return db
