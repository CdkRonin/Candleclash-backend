"""Tests del fail-fast de SECRET_KEY (parche NV config, NO aplicado a main).

Verifica que el gate de config.py rechaza claves cortas o de
diccionario y acepta una clave fuerte (64 hex, secrets.token_hex(32)).
Cada caso corre en un subproceso fresco porque el fail-fast corre al
importar config: un solo proceso por valor.

Todos los valores son INVENTADOS para el test, nunca la clave real
desplegada. El parche también alarga los SECRET_KEY dummy de los
demás archivos de tests (eran <32 caracteres y el gate nuevo los
rechazaría al importar config).
"""
import os
import secrets
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DUMMY_WALLET = "0x1111111111111111111111111111111111111111"

CHILD = """
import sys
sys.path.insert(0, ".")
from config import settings  # fail-fast runs here
from services.auth_service import create_jwt, decode_jwt
tok = create_jwt("0x1111111111111111111111111111111111111111")
dec = decode_jwt(tok)
assert dec["sub"] == "0x1111111111111111111111111111111111111111", dec
print("IMPORT_OK JWT_ROUNDTRIP_OK")
"""


def _run_one(secret):
    env = dict(os.environ)
    env["SECRET_KEY"] = secret
    # URL dummy para que solo se ejerza el gate de SECRET_KEY.
    env["MONGODB_URL"] = "mongodb://dummy:27017/test"
    env["PYTHONPATH"] = ROOT
    p = subprocess.run([sys.executable, "-c", CHILD], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout + p.stderr


@pytest.mark.parametrize(
    "weak", ["a", "password", "12345678", "secret", "x" * 31])
def test_secret_key_debil_rechazada(weak):
    rc, out = _run_one(weak)
    assert rc != 0, out
    assert "RuntimeError" in out


@pytest.mark.parametrize("control", ["change-this-in-production", ""])
def test_secret_key_ejemplo_sigue_rechazada(control):
    rc, out = _run_one(control)
    assert rc != 0, out
    assert "RuntimeError" in out


def test_secret_key_fuerte_aceptada_y_firma_jwt():
    strong = secrets.token_hex(32)
    assert len(strong) == 64
    rc, out = _run_one(strong)
    assert rc == 0, out
    assert "JWT_ROUNDTRIP_OK" in out
