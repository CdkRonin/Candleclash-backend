"""Tests de los 5 arreglos de la auditoría Cloudflare (run-1, 2026-11-29).

1. Forja sin kill-switch: ascend/feed/rebirth devuelven 503 con OFF.
2. Login sin expiración: los datos tipados caducan a los 10 min
   (LOGIN_MESSAGE_MAX_AGE_MINUTES) y desde 2026-11-29 el login es
   EIP-712: una firma para otro dominio, cadena u uri no verifica, y
   la firma EIP-191 vieja se rechaza.
3. Compra de NFT quemado: la forja no puede quemar un listado y la
   compra rechaza un NFT quemado con 410 sin cobrar.
4. XP de misión perdido: reintento ante cambio concurrente y
   compensación (se borra el reclamo) si no se puede aplicar.
5. Clave de caja envenenada: una compra fallida por falta de $TICK
   suelta la clave y el reintento no da 409.

Para correr: PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest tests/test_audit_cloudflare.py -q
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-cloudflare-audit0123456789")
os.environ.setdefault("MONGODB_URL", "mongodb://localhost:27017/candleclash-test")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from mongomock_motor import AsyncMongoMockClient

from config import settings


def run(coro):
    return asyncio.run(coro)


def sign_login(acct, typed_data):
    """Firma los datos tipados EIP-712 de /nonce con la cuenta dada."""
    enc = encode_typed_data(
        typed_data["domain"], {"Login": typed_data["types"]["Login"]},
        typed_data["message"])
    return acct.sign_message(enc).signature.hex()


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
        "usdt_balance": 0,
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
    run(database.mission_claims.create_index(
        [("wallet_address", 1), ("mission_id", 1), ("date", 1)], unique=True))
    yield database
    client.close()


@pytest.fixture
def client(db, monkeypatch):
    from fastapi.testclient import TestClient
    from main import app
    from routers.auth import get_current_user
    import routers.auth as auth_router
    import routers.market as market_router
    import routers.boxes as boxes_router
    import routers.forge as forge_router
    import routers.missions as missions_router
    import services.auth_service as auth_service

    wallet_holder = {"wallet": "0xabc"}
    for mod in (auth_router, market_router, boxes_router, forge_router,
                missions_router):
        mod.get_db = lambda: db
    auth_service.get_db = lambda: db
    app.dependency_overrides[get_current_user] = \
        lambda: wallet_holder["wallet"]
    tc = TestClient(app)
    tc.wallet_holder = wallet_holder
    yield tc
    app.dependency_overrides.clear()


# ── 1. Forja con kill-switch ─────────────────────────────────────────────

def test_forge_off_503_y_on_no_bloquea(db, client, monkeypatch):
    monkeypatch.setattr(settings, "VALUE_ROUTES_ENABLED", "false")
    assert client.post("/api/forge/ascend", json={
        "main_id": "g0", "sacrifice_ids": ["g1", "g2", "g3"]}).status_code == 503
    assert client.post("/api/forge/feed", json={
        "main_id": "g0", "food_ids": ["g1"]}).status_code == 503
    assert client.post("/api/forge/rebirth", json={
        "main_id": "g0", "sacrifice_id": "g1"}).status_code == 503
    monkeypatch.setattr(settings, "VALUE_ROUTES_ENABLED", "true")
    # ON: la ruta vive (400 por NFTs inexistentes, no 503).
    assert client.post("/api/forge/ascend", json={
        "main_id": "g0", "sacrifice_ids": ["g1", "g2", "g3"]}).status_code == 400
    assert client.post("/api/forge/feed", json={
        "main_id": "g0", "food_ids": ["g1"]}).status_code == 400


# ── 2. Login con expiración ──────────────────────────────────────────────

def test_login_fresco_por_endpoints_ok(db, client):
    acct = Account.create()
    r = client.get(f"/api/auth/nonce/{acct.address}")
    assert r.status_code == 200, r.text
    body = r.json()
    td = body["typedData"]
    assert td["domain"]["name"] == "CandleClash"
    assert td["domain"]["chainId"] == 137
    assert td["message"]["uri"] == "https://candleclash.vercel.app"
    assert td["message"]["wallet"] == acct.address.lower()
    r = client.post("/api/auth/login", json={
        "wallet_address": acct.address,
        "signature": sign_login(acct, td),
        "nonce": body["nonce"],
    })
    assert r.status_code == 200, r.text
    assert r.json()["access_token"]


def test_login_expirado_400(db, client):
    from services.auth_service import build_login_typed_data
    acct = Account.create()
    wallet = acct.address.lower()
    nonce = "nonce-viejo-123"
    issued_old = (datetime.utcnow() - timedelta(minutes=11)).isoformat(
        timespec="seconds")
    run(db.users.insert_one({
        "wallet_address": wallet, "nonce": nonce,
        "nonce_issued_at": issued_old,
    }))
    td = build_login_typed_data(wallet, nonce, issued_old)
    r = client.post("/api/auth/login", json={
        "wallet_address": acct.address,
        "signature": sign_login(acct, td),
        "nonce": nonce,
    })
    assert r.status_code == 400, r.text
    assert "expirado" in r.json()["detail"]


def test_login_fecha_adulterada_401(db, client):
    from services.auth_service import build_login_typed_data
    acct = Account.create()
    wallet = acct.address.lower()
    nonce = "nonce-tamper-123"
    issued_stored = datetime.utcnow().isoformat(timespec="seconds")
    run(db.users.insert_one({
        "wallet_address": wallet, "nonce": nonce,
        "nonce_issued_at": issued_stored,
    }))
    # Se firman unos datos con otra fecha que la guardada.
    issued_other = (datetime.utcnow() - timedelta(minutes=5)).isoformat(
        timespec="seconds")
    td = build_login_typed_data(wallet, nonce, issued_other)
    r = client.post("/api/auth/login", json={
        "wallet_address": acct.address,
        "signature": sign_login(acct, td),
        "nonce": nonce,
    })
    assert r.status_code == 401, r.text


def test_login_eip191_rechazado_401(db, client):
    """La firma EIP-191 vieja (personal_sign sobre texto) ya no entra:
    el servidor solo acepta EIP-712."""
    from eth_account.messages import encode_defunct
    acct = Account.create()
    r = client.get(f"/api/auth/nonce/{acct.address}")
    body = r.json()
    # Reconstruye el mensaje EIP-191 viejo con el nonce actual.
    msg = (
        "CandleClash — Inicio de sesión\n"
        "Dominio: candleclash.vercel.app\n"
        "Esta firma es gratuita: no mueve fondos ni autoriza transacciones.\n"
        f"Nonce: {body['nonce']}\n"
        f"Dirección: {acct.address.lower()}\n"
        f"Emitido (UTC): {body['typedData']['message']['issuedAt']}"
    )
    signed = acct.sign_message(encode_defunct(text=msg))
    r = client.post("/api/auth/login", json={
        "wallet_address": acct.address,
        "signature": signed.signature.hex(),
        "nonce": body["nonce"],
    })
    assert r.status_code == 401, r.text


def test_login_uri_adulterado_401(db, client):
    """Firma EIP-712 válida pero para otro uri: no verifica."""
    from services.auth_service import build_login_typed_data
    acct = Account.create()
    wallet = acct.address.lower()
    nonce = "nonce-uri-123"
    issued = datetime.utcnow().isoformat(timespec="seconds")
    run(db.users.insert_one({
        "wallet_address": wallet, "nonce": nonce,
        "nonce_issued_at": issued,
    }))
    td = build_login_typed_data(wallet, nonce, issued)
    td["message"]["uri"] = "https://evil.example"
    r = client.post("/api/auth/login", json={
        "wallet_address": acct.address,
        "signature": sign_login(acct, td),
        "nonce": nonce,
    })
    assert r.status_code == 401, r.text


def test_login_cadena_adulterada_401(db, client):
    """Firma EIP-712 válida pero para otra cadena: no verifica."""
    from services.auth_service import build_login_typed_data
    acct = Account.create()
    wallet = acct.address.lower()
    nonce = "nonce-chain-123"
    issued = datetime.utcnow().isoformat(timespec="seconds")
    run(db.users.insert_one({
        "wallet_address": wallet, "nonce": nonce,
        "nonce_issued_at": issued,
    }))
    td = build_login_typed_data(wallet, nonce, issued)
    td["domain"]["chainId"] = 1
    r = client.post("/api/auth/login", json={
        "wallet_address": acct.address,
        "signature": sign_login(acct, td),
        "nonce": nonce,
    })
    assert r.status_code == 401, r.text


def test_login_message_fresh_ventana():
    from services.auth_service import is_login_message_fresh
    now = datetime.utcnow()
    assert is_login_message_fresh(
        now.isoformat(timespec="seconds")) is True
    assert is_login_message_fresh(
        (now - timedelta(minutes=11)).isoformat(
            timespec="seconds")) is False
    assert is_login_message_fresh(None) is False
    assert is_login_message_fresh("no-es-fecha") is False
    assert is_login_message_fresh(
        (now + timedelta(minutes=5)).isoformat(
            timespec="seconds")) is False


# ── 3. NFT quemado ───────────────────────────────────────────────────────

def test_feed_no_puede_quemar_listado(db, client):
    run(db.users.insert_one(make_user()))
    run(db.gladiators.insert_many([
        make_gladiator("g0"), make_gladiator("g1")]))
    r = client.post("/api/market/list",
                    json={"gladiator_id": "g1", "price_usdt": 1.5})
    assert r.status_code == 200, r.text
    r = client.post("/api/forge/feed",
                    json={"main_id": "g0", "food_ids": ["g1"]})
    assert r.status_code == 400, r.text
    g1 = run(db.gladiators.find_one({"token_id": "g1"}))
    assert g1["is_burned"] is False


def test_rebirth_no_puede_quemar_clon_listado(db, client):
    run(db.users.insert_one(make_user(locked=100)))
    run(db.gladiators.insert_many([
        make_gladiator("g0", level=50), make_gladiator("g1", level=50)]))
    r = client.post("/api/market/list",
                    json={"gladiator_id": "g1", "price_usdt": 1.5})
    assert r.status_code == 200, r.text
    r = client.post("/api/forge/rebirth",
                    json={"main_id": "g0", "sacrifice_id": "g1"})
    assert r.status_code == 400, r.text
    g1 = run(db.gladiators.find_one({"token_id": "g1"}))
    assert g1["is_burned"] is False


def test_market_buy_nft_quemado_410_y_sin_cobro(db, client):
    from bson import ObjectId
    run(db.users.insert_one(make_user("0xseller")))
    run(db.users.insert_one(make_user("0xabc", usdt_balance=10000)))
    run(db.gladiators.insert_many([
        make_gladiator("g1", wallet="0xseller")]))
    client.wallet_holder["wallet"] = "0xseller"
    r = client.post("/api/market/list",
                    json={"gladiator_id": "g1", "price_usdt": 1.5})
    assert r.status_code == 200, r.text
    listing_id = r.json()["listing_id"]
    # El NFT se quema por fuera (simula el hueco viejo de la forja).
    run(db.gladiators.update_one(
        {"token_id": "g1"}, {"$set": {"is_burned": True}}))
    client.wallet_holder["wallet"] = "0xabc"
    r = client.post(f"/api/market/buy/{listing_id}")
    assert r.status_code == 410, r.text
    buyer = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert buyer["usdt_balance"] == 10000
    listing = run(db.market_listings.find_one(
        {"_id": ObjectId(listing_id)}))
    assert listing["status"] == "cancelled"


# ── 4. Misión: reintento y compensación ───────────────────────────────────

def _setup_boxes_mission(db):
    run(db.users.insert_one(make_user()))
    run(db.gladiators.insert_one(make_gladiator("g1")))
    run(db.box_purchases.insert_one({
        "wallet_address": "0xabc",
        "box_id": "basica",
        "date": datetime.utcnow().date().isoformat(),
        "price_tick": 40,
        "gladiator_ids": ["g1"],
        "created_at": datetime.utcnow(),
    }))


def test_mission_claim_reintenta_y_acredita(db, client, monkeypatch):
    _setup_boxes_mission(db)
    # Parche a nivel de clase: db.gladiators devuelve un objeto
    # distinto en cada acceso, así que parchear la instancia no llega
    # al endpoint. En el reclamo, update_one solo se usa para el XP.
    cls = type(db.gladiators)
    orig_update_one = cls.update_one
    calls = {"n": 0}

    async def flaky(self, filter_, update_, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(modified_count=0)
        return await orig_update_one(self, filter_, update_, *args, **kwargs)

    monkeypatch.setattr(cls, "update_one", flaky)
    r = client.post("/api/missions/claim",
                    json={"mission_id": "boxes", "gladiator_id": "g1"})
    assert r.status_code == 200, r.text
    assert calls["n"] == 2
    g1 = run(db.gladiators.find_one({"token_id": "g1"}))
    assert g1["xp"] == 40


def test_mission_claim_sin_aplicar_borra_reclamo(db, client, monkeypatch):
    _setup_boxes_mission(db)
    cls = type(db.gladiators)

    async def never(self, filter_, update_, *args, **kwargs):
        return SimpleNamespace(modified_count=0)

    monkeypatch.setattr(cls, "update_one", never)
    r = client.post("/api/missions/claim",
                    json={"mission_id": "boxes", "gladiator_id": "g1"})
    assert r.status_code == 409, r.text
    assert run(db.mission_claims.find_one({
        "wallet_address": "0xabc", "mission_id": "boxes"})) is None
    # Sin el parche, el reclamo vuelve a funcionar: el día no se pierde.
    monkeypatch.undo()
    r = client.post("/api/missions/claim",
                    json={"mission_id": "boxes", "gladiator_id": "g1"})
    assert r.status_code == 200, r.text


# ── 5. Caja: clave reutilizable tras fallo ────────────────────────────────

def test_box_clave_reutilizable_tras_falta_de_tick(db, client):
    run(db.users.insert_one(make_user()))
    body = {"box_id": "basica", "idempotency_key": "k1"}
    r = client.post("/api/market/boxes/buy", json=body)
    assert r.status_code == 400, r.text
    # Reintento con la misma clave: 400 de nuevo, no 409.
    r = client.post("/api/market/boxes/buy", json=body)
    assert r.status_code == 400, r.text
    assert r.status_code != 409
    # Con saldo, la misma clave ya compra.
    run(db.users.update_one(
        {"wallet_address": "0xabc"},
        {"$set": {"tick_locked": 40, "tick_balance": 40}}))
    r = client.post("/api/market/boxes/buy", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["gladiators"]
    # Y el reintento devuelve el resultado guardado, sin cobrar dos veces.
    r2 = client.post("/api/market/boxes/buy", json=body)
    assert r2.status_code == 200
    assert r2.json() == r.json()
