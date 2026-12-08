"""Tests de la auditoría de seguridad 2026-12-08.

- Cabeceras de seguridad en las respuestas del backend.
- /docs, /redoc y /openapi.json apagados por defecto.
- La IP del cliente se lee de CF-Connecting-IP (Cloudflare la
  sobrescribe: no falsificable), no del primer X-Forwarded-For.
- El nombre del gladiador rechaza caracteres que forman HTML.
"""
import os

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-ci0123456789")
os.environ.setdefault("MONGODB_URL", "mongodb://localhost:27017/candleclash-test")

from fastapi.testclient import TestClient
from starlette.requests import Request

from main import app
from services.rate_limit import _client_ip
from routers.gladiators import sanitize_name


client = TestClient(app, raise_server_exceptions=False)


def test_security_headers_en_respuesta():
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["strict-transport-security"] == (
        "max-age=63072000; includeSubDomains")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"] == (
        "strict-origin-when-cross-origin")
    assert r.headers["permissions-policy"] == (
        "camera=(), microphone=(), geolocation=()")
    assert r.headers["content-security-policy"] == (
        "default-src 'none'; frame-ancestors 'none'")


def test_docs_apagados_por_defecto():
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def _req(headers):
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(k.lower().encode(), v.encode())
                    for k, v in headers.items()],
        "client": ("127.0.0.1", 1234),
    }
    return Request(scope)


def test_client_ip_prefiere_cf_connecting_ip():
    # XFF falsificado + CF real: manda la de Cloudflare.
    req = _req({"CF-Connecting-IP": "203.0.113.7",
                "X-Forwarded-For": "198.51.100.1, 198.51.100.2"})
    assert _client_ip(req) == "203.0.113.7"


def test_client_ip_sin_cf_usa_xff():
    req = _req({"X-Forwarded-For": "198.51.100.9, 10.0.0.1"})
    assert _client_ip(req) == "198.51.100.9"


def test_client_ip_sin_cabeceras_usa_peer():
    assert _client_ip(_req({})) == "127.0.0.1"


def test_sanitize_name_rechaza_html():
    import pytest
    from fastapi import HTTPException
    for malo in ("<svg onload=x>", 'a"b', "a'b", "a<b", "a>b",
                 "x\x01y"):
        with pytest.raises(HTTPException) as exc:
            sanitize_name(malo)
        assert exc.value.status_code == 400


def test_sanitize_name_acepta_normales():
    assert sanitize_name("  Mi Héroe · BTC  ") == "Mi Héroe · BTC"
    assert sanitize_name("   ") is None
    assert sanitize_name(None) is None
    assert sanitize_name("a" * 25) == "a" * 20
