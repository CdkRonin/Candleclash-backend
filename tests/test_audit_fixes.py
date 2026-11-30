"""Tests de los arreglos de la auditoría externa (2026-11-29).

Arreglo 1: kill-switch (503 en rutas de valor con OFF, ON normal).
Arreglo 2: la CI corre pytest (ver .github/workflows/ci.yml; aquí
solo se verifica que la suite se recoge: este archivo existe y
pytest tests/ lo corre).
Arreglo 3: atomicidad (forja con IDs repetidos, concurrencia en
forja y coliseo, idempotencia de cajas, tesorería saldo+evento) y
USDT en centavos (exactitud, migración perezosa de float legado).

Para correr: PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest tests/ -q
(necesita pytest + mongomock-motor, solo para desarrollo).
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-audit-fixes0123456789")
os.environ.setdefault("MONGODB_URL", "mongodb://localhost:27017/candleclash-test")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from mongomock_motor import AsyncMongoMockClient

from config import settings
from services.money import (
    cents_to_dollars,
    dollars_to_cents,
    ensure_usdt_cents,
    fee_cents,
    tick_to_usdt_cents,
    usdt_cents_of,
    usdt_cents_to_tick,
)
from services.tick_service import apply_sale, apply_window_sale
from services.treasury_service import get_status, record


def run(coro):
    return asyncio.run(coro)


def make_user(wallet="0xabc", locked=0, unlocked=0, **extra):
    user = {
        "wallet_address": wallet,
        "tick_balance": locked + unlocked,
        "tick_locked": locked,
        "tick_unlocked": unlocked,
        "tick_bought": unlocked,
        "tick_earned": locked,
        "tick_window_month": None,
        "tick_window_used": 0,
        "farm_date": None,
        "farm_locked_today": 0,
        "best_box_tier": None,
        "free_recruits_claimed": False,
        "free_mints_used": 0,
        "usdt_balance": 0,  # centavos enteros
        "energy": 10,
        "energy_updated_at": datetime.utcnow(),
        "trophies": 0,
        "wins": 0,
        "losses": 0,
    }
    user.update(extra)
    return user


def make_gladiator(token_id, wallet="0xabc", level=1, **extra):
    g = {
        "token_id": token_id, "owner_wallet": wallet, "race": "Orco",
        "lineage": "BTC", "rarity": "Cobre", "level": level, "xp": 0,
        "rebirths": 0, "is_burned": False, "is_listed": False,
        "created_at": datetime.utcnow(), "updated_at": datetime.utcnow(),
    }
    g.update(extra)
    return g


@pytest.fixture
def db():
    client = AsyncMongoMockClient()
    database = client["candleclash_test"]
    run(database.box_idempotency.create_index(
        [("wallet_address", 1), ("idempotency_key", 1)], unique=True))
    run(database.coliseum_payments.create_index(
        [("coliseum_id", 1), ("wallet", 1)], unique=True))
    yield database
    client.close()


# ── Dinero en centavos: conversiones exactas ───────────────────────────────

def test_cents_conversiones_exactas():
    assert dollars_to_cents(0.10) == 10
    assert dollars_to_cents(1.0) == 100
    assert dollars_to_cents(15.0) == 1500
    assert dollars_to_cents("0.29") == 29
    assert cents_to_dollars(80) == 0.8
    assert cents_to_dollars(1500) == 15.0
    # Tasas sin tocar, exactas en enteros.
    assert tick_to_usdt_cents(10) == 80    # 10 $TICK = 0.80 USDT
    assert tick_to_usdt_cents(1) == 8
    assert usdt_cents_to_tick(100) == 10   # 1 USDT = 10 $TICK
    assert usdt_cents_to_tick(105) == 10   # trunca como el int() viejo
    assert usdt_cents_to_tick(10) == 1
    # Comisión 5% en enteros.
    assert fee_cents(1000) == 50
    assert fee_cents(150) == 8             # 7.5 -> 8 (half-up)
    assert fee_cents(1001) == 50


def test_usdt_cents_of_legacy_float():
    # Saldo viejo guardado como float en dólares -> centavos.
    assert usdt_cents_of({"usdt_balance": 8.5}) == 850
    assert usdt_cents_of({"usdt_balance": 0.29}) == 29
    # Entero guardado ya son centavos.
    assert usdt_cents_of({"usdt_balance": 850}) == 850
    assert usdt_cents_of({}) == 0
    assert usdt_cents_of({"usdt_balance": None}) == 0


def test_ensure_usdt_cents_migra_float_y_persiste(db):
    run(db.users.insert_one(make_user(usdt_balance=8.5)))
    user = run(ensure_usdt_cents(db, "0xabc"))
    assert user["usdt_balance"] == 850
    assert isinstance(user["usdt_balance"], int)
    stored = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert stored["usdt_balance"] == 850
    # Segunda llamada: ya es entero, no escribe nada.
    user2 = run(ensure_usdt_cents(db, "0xabc", stored))
    assert user2["usdt_balance"] == 850


def test_venta_repetida_no_pierde_centavos(db):
    # 5 ventas de 20 $TICK: 5 x 160 centavos = 800 exactos.
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    for _ in range(5):
        run(apply_sale(db, "0xabc", 20, 160))
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_balance"] == 0
    assert user["usdt_balance"] == 800
    assert isinstance(user["usdt_balance"], int)


def test_comprar_10_tick_y_venderlos_deja_080_exactos(db):
    # El ejemplo del arreglo: comprar 10 $TICK por 1 USDT y
    # venderlos por 0.80 USDT deja exactamente 0.80 (80 centavos).
    run(db.users.insert_one(make_user(locked=10, unlocked=0)))
    run(apply_window_sale(db, "0xabc", 10, 80))
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["usdt_balance"] == 80
    assert user["tick_locked"] == 0


def test_me_devuelve_dolares_y_migra_legado(db):
    # /me sigue hablando en dólares aunque dentro sean centavos.
    import routers.auth as auth_router
    auth_router.get_db = lambda: db
    run(db.users.insert_one(make_user(usdt_balance=8.5)))
    me = run(auth_router.get_me(wallet="0xabc"))
    assert me["usdt_balance"] == 8.5
    stored = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert stored["usdt_balance"] == 850  # migrado y persistido


# ── Tesorería: saldo y evento juntos ───────────────────────────────────────

def test_treasury_record_evento_con_balance_after(db):
    assert run(record(db, 5000, "tick_buy", "0xabc")) == 5000
    events = run(db.treasury_events.find({}).to_list(length=10))
    assert len(events) == 1
    assert events[0]["delta_cents"] == 5000
    assert events[0]["balance_after"] == 5000
    assert run(record(db, -1000, "tick_sell", "0xabc")) == 4000
    events = run(db.treasury_events.find({}).to_list(length=10))
    assert len(events) == 2
    assert events[1]["balance_after"] == 4000
    status = run(get_status(db))
    assert status["usdt_balance"] == 40.0  # dólares en el borde
    assert status["monthly_in_usdt"] == 50.0
    assert status["monthly_out_usdt"] == 10.0


def test_treasury_record_cero_no_escribe_evento(db):
    assert run(record(db, 0, "noop", "x")) == 0
    assert run(db.treasury_events.count_documents({})) == 0


# ── Forja: IDs repetidos rechazados ────────────────────────────────────────

def test_forge_rechaza_ids_repetidos(db):
    import routers.forge as forge_router
    forge_router.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    for tid in ["main", "s1", "s2", "s3"]:
        run(db.gladiators.insert_one(make_gladiator(tid)))
    with pytest.raises(Exception) as exc:
        run(forge_router.ascend(
            forge_router.AscendRequest(
                main_id="main", sacrifice_ids=["s1", "s1", "s2"]),
            wallet="0xabc"))
    assert exc.value.status_code == 400
    with pytest.raises(Exception) as exc:
        run(forge_router.ascend(
            forge_router.AscendRequest(
                main_id="main", sacrifice_ids=["main", "s1", "s2"]),
            wallet="0xabc"))
    assert exc.value.status_code == 400
    with pytest.raises(Exception) as exc:
        run(forge_router.feed(
            forge_router.FeedRequest(main_id="main", food_ids=["s1", "s1"]),
            wallet="0xabc"))
    assert exc.value.status_code == 400
    with pytest.raises(Exception) as exc:
        run(forge_router.feed(
            forge_router.FeedRequest(main_id="main", food_ids=["main"]),
            wallet="0xabc"))
    assert exc.value.status_code == 400
    with pytest.raises(Exception) as exc:
        run(forge_router.rebirth(
            forge_router.RebirthRequest(main_id="main", sacrifice_id="main"),
            wallet="0xabc"))
    assert exc.value.status_code == 400
    # Nada se quemó ni se cobró por los intentos rechazados.
    assert run(db.gladiators.count_documents({"is_burned": True})) == 0
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_balance"] == 100


def test_forge_ascend_concurrente_solo_uno_gana(db):
    # Dos ascensos simultáneos con los mismos sacrificios: solo uno
    # pasa; el otro recibe 400 y no se quema nada dos veces.
    import routers.forge as forge_router
    forge_router.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    for tid in ["main", "s1", "s2", "s3"]:
        run(db.gladiators.insert_one(make_gladiator(tid)))

    async def both():
        return await asyncio.gather(
            forge_router.ascend(
                forge_router.AscendRequest(
                    main_id="main", sacrifice_ids=["s1", "s2", "s3"]),
                wallet="0xabc"),
            forge_router.ascend(
                forge_router.AscendRequest(
                    main_id="main", sacrifice_ids=["s1", "s2", "s3"]),
                wallet="0xabc"),
            return_exceptions=True)

    results = run(both())
    ok = [r for r in results if not isinstance(r, Exception)]
    failed = [r for r in results if isinstance(r, Exception)]
    assert len(ok) == 1
    assert len(failed) == 1
    assert failed[0].status_code == 400
    assert ok[0]["new_rarity"] == "Bronce"
    main = run(db.gladiators.find_one({"token_id": "main"}))
    assert main["rarity"] == "Bronce"  # subió una sola vez
    assert run(db.gladiators.count_documents({"is_burned": True})) == 3
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_balance"] == 50  # cobrado una sola vez (100-50)


# ── Cajas: idempotencia ────────────────────────────────────────────────────

def test_buy_box_idempotente_mismo_intento_no_cobra_dos_veces(db):
    import routers.boxes as boxes_router
    boxes_router.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    req = boxes_router.BoxBuyRequest(box_id="basica",
                                     idempotency_key="intento-1")
    res1 = run(boxes_router.buy_box(req, wallet="0xabc"))
    assert res1["success"] is True
    assert len(res1["gladiators"]) == 1
    res2 = run(boxes_router.buy_box(req, wallet="0xabc"))
    assert res2 == res1  # mismo resultado guardado
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 60  # cobrado una sola vez (100-40)
    assert run(db.gladiators.count_documents(
        {"owner_wallet": "0xabc"})) == 1
    assert run(db.box_purchases.count_documents(
        {"wallet_address": "0xabc"})) == 1


def test_buy_box_idempotente_concurrente_solo_una_compra(db):
    import routers.boxes as boxes_router
    boxes_router.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))

    async def both():
        req = boxes_router.BoxBuyRequest(box_id="basica",
                                         idempotency_key="intento-2")
        return await asyncio.gather(
            boxes_router.buy_box(req, wallet="0xabc"),
            boxes_router.buy_box(req, wallet="0xabc"),
            return_exceptions=True)

    results = run(both())
    ok = [r for r in results if not isinstance(r, Exception)]
    failed = [r for r in results if isinstance(r, Exception)]
    # mongomock-motor no siempre intercala las dos corrutinas: el
    # segundo intento puede ver la compra ya completada y devolver
    # el resultado guardado (200) en vez de 409. Lo que se exige
    # es que NO se cobre dos veces ni se creen dos cajas.
    assert len(ok) >= 1
    assert all(r == ok[0] for r in ok)
    assert all(f.status_code == 409 for f in failed)
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 60
    assert run(db.gladiators.count_documents(
        {"owner_wallet": "0xabc"})) == 1
    assert run(db.box_purchases.count_documents(
        {"wallet_address": "0xabc"})) == 1


# ── Coliseo: el premio no se acredita dos veces ───────────────────────────

def _seed_coliseo_cerrando(db):
    now = datetime.utcnow()
    run(db.coliseums.insert_one({
        "coliseum_id": "c1",
        "status": "closing",
        "created_at": now - timedelta(hours=25),
        "ends_at": now - timedelta(hours=1),
        "max_players": 50,
        "entry_tick": 10,
        "participants": [
            {"wallet": "0xabc", "points": 5, "wins": 5,
             "entered_at": now - timedelta(hours=25)},
            {"wallet": "0xdef", "points": 3, "wins": 3,
             "entered_at": now - timedelta(hours=24)},
        ],
        "pot": 20,
        "house_cut": 2,
        "prize_pool": 18,
        "final_standings": [
            {"rank": 1, "wallet": "0xabc", "points": 5, "wins": 5,
             "prize": 120, "paid": False},
            {"rank": 2, "wallet": "0xdef", "points": 3, "wins": 3,
             "prize": 80, "paid": False},
        ],
        "closed_reason": "expired",
        "closed_at": now,
    }))


def test_coliseo_pago_concurrente_no_duplica(db):
    import services.coliseum_service as c
    run(db.users.insert_one(make_user("0xabc")))
    run(db.users.insert_one(make_user("0xdef")))
    _seed_coliseo_cerrando(db)

    async def both():
        col = await db.coliseums.find_one({"coliseum_id": "c1"})
        return await asyncio.gather(
            c._pay_standings(db, col),
            c._pay_standings(db, col),
            return_exceptions=True)

    run(both())
    a = run(db.users.find_one({"wallet_address": "0xabc"}))
    d = run(db.users.find_one({"wallet_address": "0xdef"}))
    assert a["tick_unlocked"] == 120  # una sola vez
    assert a["tick_balance"] == 120
    assert d["tick_unlocked"] == 80
    assert run(db.coliseum_payments.count_documents({})) == 2
    # Un tercer pago no acredita nada más.
    col = run(db.coliseums.find_one({"coliseum_id": "c1"}))
    run(c._pay_standings(db, col))
    a = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert a["tick_unlocked"] == 120


def test_coliseo_cierre_off_no_paga_y_on_reanuda(db, monkeypatch):
    import services.coliseum_service as c
    run(db.users.insert_one(make_user("0xabc", wins=5)))
    run(db.users.insert_one(make_user("0xdef", wins=3)))
    now = datetime.utcnow()
    run(db.coliseums.insert_one({
        "coliseum_id": "c2",
        "status": "active",
        "created_at": now - timedelta(hours=25),
        "ends_at": now - timedelta(hours=1),
        "max_players": 50,
        "entry_tick": 10,
        "participants": [
            {"wallet": "0xabc", "points": 5, "wins": 5,
             "entered_at": now - timedelta(hours=25)},
            {"wallet": "0xdef", "points": 3, "wins": 3,
             "entered_at": now - timedelta(hours=24)},
        ],
        "pot": 0, "house_cut": 0, "prize_pool": 0,
        "final_standings": [],
        "closed_reason": None, "closed_at": None,
    }))
    col = run(db.coliseums.find_one({"coliseum_id": "c2"}))
    monkeypatch.setattr(settings, "VALUE_ROUTES_ENABLED", "false")
    closed = run(c.close_coliseum(db, col, "expired"))
    assert closed["status"] == "closing"  # queda en closing, sin pagar
    a = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert a["tick_unlocked"] == 0
    # Al volver a ON, el cierre se reanuda y paga una sola vez.
    monkeypatch.setattr(settings, "VALUE_ROUTES_ENABLED", "true")
    col = run(db.coliseums.find_one({"coliseum_id": "c2"}))
    closed = run(c.close_coliseum(db, col, "expired"))
    assert closed["status"] == "closed"
    a = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert a["tick_unlocked"] == 4  # pozo 20, casa 2, pool 18: 18*4//15
    d = run(db.users.find_one({"wallet_address": "0xdef"}))
    assert d["tick_unlocked"] == 3  # 18*8//45


# ── Kill-switch por HTTP (TestClient) ──────────────────────────────────────

@pytest.fixture
def client(db, monkeypatch):
    """TestClient con la BD parcheada a mongomock y auth fija."""
    from fastapi.testclient import TestClient
    from main import app
    from routers.auth import get_current_user
    import routers.auth as auth_router
    import routers.market as market_router
    import routers.boxes as boxes_router
    import routers.battle as battle_router
    import routers.coliseum as coliseum_router
    import routers.treasury as treasury_router
    import services.duel_service as duel_service
    import services.coliseum_service as coliseum_service

    wallet_holder = {"wallet": "0xabc"}
    for mod in (auth_router, market_router, boxes_router, battle_router,
                coliseum_router, treasury_router):
        mod.get_db = lambda: db
    duel_service.get_db = lambda: db
    coliseum_service.get_db = lambda: db
    app.dependency_overrides[get_current_user] = \
        lambda: wallet_holder["wallet"]
    # Sin `with`: el context manager dispararía el lifespan (connect
    # real a Mongo + oráculo); sin él solo se sirven las peticiones.
    tc = TestClient(app)
    tc.wallet_holder = wallet_holder
    yield tc
    app.dependency_overrides.clear()


def test_kill_switch_off_devuelve_503_en_rutas_de_valor(db, client, monkeypatch):
    monkeypatch.setattr(settings, "VALUE_ROUTES_ENABLED", "false")
    assert client.post("/api/market/tick/buy",
                       json={"usdt_amount": 1.0}).status_code == 503
    assert client.post("/api/market/tick/sell",
                       json={"tick_amount": 20}).status_code == 503
    assert client.post("/api/market/tick/sell-window",
                       json={"tick_amount": 10}).status_code == 503
    assert client.post("/api/market/list",
                       json={"gladiator_id": "g1",
                             "price_usdt": 1.5}).status_code == 503
    assert client.post("/api/market/buy/000000000000000000000000").status_code == 503
    assert client.delete(
        "/api/market/listings/000000000000000000000000").status_code == 503
    assert client.post("/api/market/boxes/buy",
                       json={"box_id": "basica"}).status_code == 503
    assert client.post("/api/market/packs/recluta").status_code == 503
    assert client.post("/api/battle/duel/start",
                       json={"paid": True,
                             "gladiator_ids": ["g1", "g2", "g3"]}
                       ).status_code == 503
    assert client.post("/api/battle/coliseum/enter",
                       json={"gladiator_ids": ["g1", "g2", "g3"]}
                       ).status_code == 503
    body = client.post("/api/market/tick/buy",
                       json={"usdt_amount": 1.0}).json()
    assert "pausada" in body["detail"]


def test_kill_switch_off_no_bloquea_lo_gratis(db, client, monkeypatch):
    monkeypatch.setattr(settings, "VALUE_ROUTES_ENABLED", "false")
    # GET de cajas, tesorería y duelo gratis NO son 503.
    assert client.get("/api/market/boxes").status_code == 200
    assert client.get("/api/treasury/status").status_code == 200
    assert client.get(
        "/api/treasury/status").json()["value_routes_enabled"] is False
    # Duelo de práctica: no es 503 (400 por gladiador inexistente,
    # pero la ruta no está bloqueada por el switch).
    r = client.post("/api/battle/duel/start",
                    json={"paid": False, "gladiator_id": "g1"})
    assert r.status_code != 503


def test_kill_switch_on_rutas_de_valor_funcionan(db, client, monkeypatch):
    monkeypatch.setattr(settings, "VALUE_ROUTES_ENABLED", "true")
    assert client.get(
        "/api/treasury/status").json()["value_routes_enabled"] is True
    # Compra y venta de $TICK en centavos, exactas.
    run(db.users.insert_one(make_user(usdt_balance=10000)))  # $100
    r = client.post("/api/market/tick/buy", json={"usdt_amount": 1.0})
    assert r.status_code == 200
    assert r.json()["tick_received"] == 10
    assert r.json()["usdt_spent"] == 1.0
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["usdt_balance"] == 9900  # centavos
    # Venta: hacen falta 20 $TICK; comprar 1 USDT más.
    client.post("/api/market/tick/buy", json={"usdt_amount": 1.0})
    r = client.post("/api/market/tick/sell", json={"tick_amount": 20})
    assert r.status_code == 200
    assert r.json()["usdt_received"] == 1.6  # 20 x 0.08
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["usdt_balance"] == 9960  # 10000-200+160, exacto
    # Caja con idempotencia por HTTP.
    run(db.users.update_one({"wallet_address": "0xabc"},
                            {"$set": {"tick_locked": 100,
                                      "tick_unlocked": 0,
                                      "tick_balance": 100,
                                      "tick_earned": 100,
                                      "tick_bought": 0}}))
    r = client.post("/api/market/boxes/buy",
                    json={"box_id": "basica",
                          "idempotency_key": "http-1"})
    assert r.status_code == 200
    assert len(r.json()["gladiators"]) == 1


def test_kill_switch_valores_aceptados(monkeypatch):
    from services.kill_switch import value_routes_enabled
    for on in ("true", "True", "TRUE", "1", "yes", "YES", "Yes"):
        monkeypatch.setattr(settings, "VALUE_ROUTES_ENABLED", on)
        assert value_routes_enabled() is True
    for off in ("false", "0", "no", "off", "", "banana"):
        monkeypatch.setattr(settings, "VALUE_ROUTES_ENABLED", off)
        assert value_routes_enabled() is False
    monkeypatch.setattr(settings, "VALUE_ROUTES_ENABLED", "true")


def test_p2p_compra_en_centavos_exactos(db, client, monkeypatch):
    monkeypatch.setattr(settings, "VALUE_ROUTES_ENABLED", "true")
    run(db.users.insert_one(make_user("0xabc", usdt_balance=0)))
    run(db.users.insert_one(make_user("0xbuyer", usdt_balance=10000)))
    run(db.gladiators.insert_one(make_gladiator("g1", wallet="0xabc")))
    r = client.post("/api/market/list",
                    json={"gladiator_id": "g1", "price_usdt": 1.5})
    assert r.status_code == 200
    listing_id = r.json()["listing_id"]
    listings = client.get("/api/market/listings").json()
    assert listings[0]["price_usdt"] == 1.5
    client.wallet_holder["wallet"] = "0xbuyer"
    r = client.post(f"/api/market/buy/{listing_id}")
    assert r.status_code == 200
    assert r.json()["paid"] == 1.5
    assert r.json()["platform_fee"] == 0.08  # 5% de 150 centavos = 8
    buyer = run(db.users.find_one({"wallet_address": "0xbuyer"}))
    seller = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert buyer["usdt_balance"] == 9850   # 10000 - 150
    assert seller["usdt_balance"] == 142   # 150 - 8 de comisión
    g = run(db.gladiators.find_one({"token_id": "g1"}))
    assert g["owner_wallet"] == "0xbuyer"
    assert g["is_listed"] is False
