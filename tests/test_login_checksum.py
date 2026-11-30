"""Login con dirección checksum (mayúsculas y minúsculas mezcladas).

Hallazgo 2026-11-29: /nonce armaba el mensaje de firma con la dirección
tal cual llegaba, pero /login la pasaba a minúsculas antes de verificar.
Una dirección con checksum firmaba un mensaje y el servidor verificaba
otro distinto → 401 "Firma inválida". El frontend hoy manda minúsculas
y no se ve afectado, pero cualquier cliente que mande la dirección con
checksum (p. ej. otra wallet) no podía entrar. Arreglo: /nonce también
pasa la dirección a minúsculas antes de armar los datos.

Desde 2026-11-29 el login es EIP-712 (datos tipados): el chequeo es el
mismo — los datos de /nonce deben llevar la dirección en minúsculas,
igual que la reconstruye /login al verificar — pero la firma es sobre
los datos tipados, no sobre texto plano.

Para correr: PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest tests/test_login_checksum.py -q
"""
import asyncio
import os
import sys

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-checksum0123456789")
os.environ.setdefault("MONGODB_URL", "mongodb://localhost:27017/candleclash-test")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from mongomock_motor import AsyncMongoMockClient


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def db():
    client = AsyncMongoMockClient()
    database = client["candleclash_test"]
    yield database
    client.close()


@pytest.fixture
def client(db):
    from fastapi.testclient import TestClient
    from main import app
    import routers.auth as auth_router
    import services.auth_service as auth_service

    auth_router.get_db = lambda: db
    # get_or_create_user usa el get_db importado en auth_service,
    # no el del router.
    auth_service.get_db = lambda: db
    # Sin `with`: el context manager dispararía el lifespan (connect
    # real a Mongo + oráculo); sin él solo se sirven las peticiones.
    tc = TestClient(app)
    yield tc


def test_login_con_direccion_checksum(client):
    acct = Account.create()
    # eth_account devuelve la dirección con checksum (mezcla de
    # mayúsculas y minúsculas), como la mandaría otra wallet.
    assert acct.address != acct.address.lower()
    assert acct.address.startswith("0x")

    # Los datos de /nonce ya deben llevar la dirección en minúsculas,
    # igual que la reconstruye /login al verificar.
    r = client.get(f"/api/auth/nonce/{acct.address}")
    assert r.status_code == 200, r.text
    body = r.json()
    td = body["typedData"]
    assert td["message"]["wallet"] == acct.address.lower()
    assert td["message"]["wallet"] != acct.address

    enc = encode_typed_data(td["domain"], {"Login": td["types"]["Login"]},
                            td["message"])
    signed = acct.sign_message(enc)
    r = client.post("/api/auth/login", json={
        "wallet_address": acct.address,
        "signature": signed.signature.hex(),
        "nonce": body["nonce"],
    })
    assert r.status_code == 200, r.text
    assert r.json()["access_token"]
