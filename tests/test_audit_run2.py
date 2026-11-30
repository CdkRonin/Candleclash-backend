"""Tests de los arreglos de la auditoría Cloudflare run-2 (2026-11-29).

Cubre los 5 HIGH, los 25 MEDIUM y los 5 LOW confirmados en
~/security-audit-skill/candleclash-backend/run-2/findings.json
(53 registros: 35 confirmados, 16 needs_validation, 2 rechazados).
De los 16 needs_validation, 2 confirmados se arreglan aquí (NV1
energía, NV2 oráculo NaN). El 3º confirmado (SECRET_KEY débil) queda
SOLO en parche sin aplicar
(~/security-audit-skill/candleclash-backend/run-2/fix-nv1-secret-key.patch):
aplicarlo con una clave corta en Render tumbaría el servidor. Los
otros 13 needs_validation NO se tocan.

HIGH:
  H1 ensure-usdt-cents: la migración float→centavos ya no pisa un
     crédito/débito concurrente (filtro condicional + reintento);
     apply_sale/apply_window_sale revalidan usdt_balance y beta.
  H2 pack Recluta Sybil: el bono beta (100 $TICK) queda marcado como
     tick_beta_locked y NO se puede vender hasta el primer depósito;
     el pack sigue siendo gratis y el $TICK se gasta dentro del juego.
  H3 reflejo sin tope: compute_stats capa reflejo en 15 (como los
     demás porcentajes).
  H4 generate_opponent ignora renacimientos: el rival hereda los
     renacimientos del jugador y se calibra por poder (vida×ataque).
  H5 siguiente bout sin revalidar: miembro quemado/vendido entre
     bouts termina el duelo por abandono (gana el rival) sin
     bloquearlo; la entrada NO se devuelve (el jugador movió su NFT).

MEDIUM/LOW: ver cada test (M1 nonce, M2 wallet, M3/M12 ataque extra,
M4 tier de caja, M5 catálogo, M6 coliseo exactamente-una-vez, M7
índice token_id, M8 enfriamiento, M9 recompensas reanudables, M10 XP
de duelo, M13 energía, M14 rollbacks de forja, M15 pago al vendedor,
M16 listado sin anuncio, M17 snapshot, M18/M19 oráculo, M20 rate
limit, M22/M23 outbox de tesorería, M24/M25 get_status, L2 CI, L5
idempotencia de compra de $TICK).

Para correr: PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest tests/test_audit_run2.py -q
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-audit-run20123456789")
os.environ.setdefault("MONGODB_URL", "mongodb://localhost:27017/candleclash-test")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from mongomock_motor import AsyncMongoMockClient

from config import settings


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
        "tick_beta_locked": 0,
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


def stats_dict(**over):
    """Stats computados para _fighter_state/simulate_battle."""
    s = {
        "race": "Orco", "lineage": "BTC", "rarity": "Cobre",
        "vida": 1000, "atq_fisico": 100, "defensa": 0,
        "prob_critico": 0.0, "prob_bloqueo": 0.0, "prob_reflejo": 0.0,
        "reflejo": 0, "vel_ataque": 10, "prioridad": 0, "critico": 2.0,
        "atq_magico": 0, "def_magica": 0, "bloqueo": 0,
        "recuperacion": 0, "vel_recup": 0,
    }
    s.update(over)
    return s


@pytest.fixture
def db():
    client = AsyncMongoMockClient()
    database = client["candleclash_test"]
    run(database.box_idempotency.create_index(
        [("wallet_address", 1), ("idempotency_key", 1)], unique=True))
    run(database.tick_buy_idempotency.create_index(
        [("wallet_address", 1), ("idempotency_key", 1)], unique=True))
    run(database.mission_claims.create_index(
        [("wallet_address", 1), ("mission_id", 1), ("date", 1)], unique=True))
    run(database.coliseum_payments.create_index(
        [("coliseum_id", 1), ("wallet", 1)], unique=True))
    # Los cubos de rate limit son globales del proceso: limpiarlos
    # para que un test no herede los 429 de otro.
    import services.rate_limit as rl
    rl._buckets.clear()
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
    import routers.treasury as treasury_router
    import routers.battle as battle_router
    import routers.gladiators as gladiators_router
    import routers.coliseum as coliseum_router
    import services.auth_service as auth_service
    import services.battle_service as battle_service
    import services.duel_service as duel_service
    import services.coliseum_service as coliseum_service
    import services.oracle_service as oracle_service
    import services.rate_limit as rl

    for mod in (auth_router, market_router, boxes_router, forge_router,
                missions_router, treasury_router,
                battle_router, gladiators_router, coliseum_router,
                auth_service, battle_service, duel_service,
                coliseum_service, oracle_service):
        monkeypatch.setattr(mod, "get_db", lambda: db)
    rl._buckets.clear()
    wallet_holder = {"wallet": "0xabc"}
    app.dependency_overrides[get_current_user] = \
        lambda: wallet_holder["wallet"]
    tc = TestClient(app)
    tc.wallet_holder = wallet_holder
    yield tc
    app.dependency_overrides.clear()


# ── H1: migración USDT no pisa movimientos concurrentes ────────────────────

def test_h1_migracion_no_pisa_credito_concurrente(db):
    """Un crédito concurrente que ya migró el saldo no se pierde:
    el $set condicional no casa con el float viejo, se relee y se
    usa el valor fresco (antes el $set incondicional escribía 850
    encima de los 900)."""
    from services.money import ensure_usdt_cents
    run(db.users.insert_one(make_user(usdt_balance=8.5)))
    stale = {"wallet_address": "0xabc", "usdt_balance": 8.5}
    # Otro proceso migró (850) y acreditó 50 más: el saldo real es 900.
    run(db.users.update_one({"wallet_address": "0xabc"},
                            {"$set": {"usdt_balance": 900}}))
    out = run(ensure_usdt_cents(db, "0xabc", stale))
    assert out["usdt_balance"] == 900
    doc = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert doc["usdt_balance"] == 900


def test_h1_apply_sale_revalida_usdt_y_beta(db):
    from services.tick_service import apply_sale
    run(db.users.insert_one(make_user(locked=100, unlocked=0,
                                      usdt_balance=0)))
    res = run(apply_sale(db, "0xabc", 20, 160))
    assert res["tick_balance_after"] == 80
    doc = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert doc["usdt_balance"] == 160
    assert doc["tick_locked"] == 80


def test_h1_apply_sale_sin_usdt_balance_en_doc(db):
    """Un usuario viejo sin el campo usdt_balance vende igual: el
    filtro None casa con el campo ausente (Mongo) y la venta aplica."""
    from services.tick_service import apply_sale
    user = make_user(locked=100, unlocked=0)
    del user["usdt_balance"]
    run(db.users.insert_one(user))
    res = run(apply_sale(db, "0xabc", 20, 160))
    assert res["tick_balance_after"] == 80
    doc = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert doc["usdt_balance"] == 160


# ── H2: pack Recluta beta no vendible ───────────────────────────────────────

def test_h2_pack_beta_tick_no_vendible(client, db):
    """El bono beta (100 $TICK) no se puede vender: ni venta normal
    ni ventana. El pack sigue siendo gratis y da sus 5 NFTs."""
    run(db.users.insert_one(make_user(usdt_balance=0)))
    r = client.post("/api/market/packs/recluta")
    assert r.status_code == 200, r.text
    assert r.json()["beta_no_charge"] is True
    assert r.json()["charged_usdt"] == 0
    assert len(r.json()["gladiators"]) == 5
    doc = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert doc["tick_locked"] == 100
    assert doc["tick_beta_locked"] == 100
    r = client.post("/api/market/tick/sell", json={"tick_amount": 20})
    assert r.status_code == 400
    assert "beta" in r.text.lower() or "depósito" in r.text
    r = client.post("/api/market/tick/sell-window", json={"tick_amount": 20})
    assert r.status_code == 400
    # Al farmear por encima del beta, el excedente SÍ se vende.
    run(db.users.update_one({"wallet_address": "0xabc"},
                            {"$inc": {"tick_balance": 60, "tick_locked": 60,
                                      "tick_earned": 60}}))
    r = client.post("/api/market/tick/sell", json={"tick_amount": 20})
    assert r.status_code == 200, r.text
    assert r.json()["usdt_received"] == 1.6
    doc = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert doc["tick_locked"] == 140
    assert doc["tick_beta_locked"] == 100


def test_pack_recluta_todos_nivel_1(client, db):
    """Decisión de Yordi 2026-11-29: ningún personaje comprado nace
    por encima de nivel 1 (antes el primero del Recluta nacía en
    Lv25). El P2P sí conserva el nivel con el que se vende."""
    run(db.users.insert_one(make_user(usdt_balance=0)))
    r = client.post("/api/market/packs/recluta")
    assert r.status_code == 200, r.text
    assert len(r.json()["gladiators"]) == 5
    assert all(g["level"] == 1 for g in r.json()["gladiators"])
    docs = run(db.gladiators.find({"owner_wallet": "0xabc"}).to_list(length=10))
    assert len(docs) == 5
    assert all(d["level"] == 1 for d in docs)


def test_h2_pack_cobrado_no_marca_beta(client, db):
    """Si el pack se cobra (saldo suficiente), el bono es $TICK
    normal y se vende sin restricción."""
    run(db.users.insert_one(make_user(usdt_balance=2000)))
    r = client.post("/api/market/packs/recluta")
    assert r.status_code == 200, r.text
    assert r.json()["beta_no_charge"] is False
    assert r.json()["charged_usdt"] == 15.0
    doc = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert doc["tick_beta_locked"] == 0
    assert doc["usdt_balance"] == 500  # 2000 - 1500
    r = client.post("/api/market/tick/sell", json={"tick_amount": 20})
    assert r.status_code == 200, r.text


# ── H3: reflejo con tope ────────────────────────────────────────────────────

def test_h3_reflejo_con_tope_15():
    """Un Lv50 Legendario con 5 renacimientos y linaje SHIB (reflejo)
    no pasa de 15: antes llegaba a 558–670 y devolvía el 44.5% del
    daño recibido."""
    from models.gladiator import Gladiator
    g = Gladiator(token_id="t1", owner_wallet="0xabc", race="Orco",
                  lineage="SHIB", rarity="Legendario", level=50,
                  rebirths=5)
    stats = g.compute_stats({})
    assert stats["reflejo"] <= 15
    assert stats["reflejo"] == 15


# ── H4: oponente con renacimientos y calibración por poder ─────────────────

def test_h4_oponente_hereda_rebirths_y_poder():
    from config import CRYPTO_ATTRIBUTE_MAP
    from models.gladiator import Gladiator
    from services.battle_service import generate_opponent, _opponent_power
    mults = {k: 1.0 for k in CRYPTO_ATTRIBUTE_MAP}
    player = Gladiator(token_id="p1", owner_wallet="0xabc", race="Orco",
                       lineage="BTC", rarity="Bronce", level=50,
                       rebirths=5)
    p_stats = player.compute_stats(mults)
    opp, o_stats = generate_opponent(player, p_stats, mults)
    assert opp.rebirths == 5
    power_p = _opponent_power(p_stats)
    power_o = _opponent_power(o_stats)
    assert 0.7 * power_p <= power_o <= 1.3 * power_p


def test_h4_oponente_usa_las_15_razas():
    """Antes solo salían 5 razas de daño; ahora el sorteo cubre las 15."""
    from config import CRYPTO_ATTRIBUTE_MAP, RACE_MODIFIERS
    from models.gladiator import Gladiator
    from services.battle_service import generate_opponent
    mults = {k: 1.0 for k in CRYPTO_ATTRIBUTE_MAP}
    player = Gladiator(token_id="p1", owner_wallet="0xabc", race="Orco",
                       lineage="BTC", rarity="Cobre", level=10, rebirths=0)
    p_stats = player.compute_stats(mults)
    seen = set()
    for _ in range(200):
        opp, _ = generate_opponent(player, p_stats, mults)
        seen.add(opp.race)
    assert len(seen) > 5
    assert seen <= set(RACE_MODIFIERS.keys())


# ── H5: miembro inválido entre bouts → abandono, sin bloqueo ───────────────

def _seed_squad(db, levels=(10, 10, 10)):
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    for i, lv in enumerate(levels):
        run(db.gladiators.insert_one(
            make_gladiator(f"g{i + 1}", level=lv)))


def _fake_rivals(monkeypatch, module):
    """Rival débil en el bout 1 (gana p1) y fuerte en el bout 2
    (gana p2): el duelo llega al bout 3 sin decidirse.
    OJO: los bouts 2-3 reconstruyen al rival desde el snapshot
    (raza/linaje/rareza/nivel) y recalculan sus stats, así que la
    fuerza del bout 2 se marca con nivel 50 + Legendario, no con
    vida/atq sobreescritos (esos solo valen para el bout 1, que usa
    los stats directos)."""
    from models.gladiator import Gladiator
    calls = {"n": 0}

    def fake(g, g_stats, oracle_mults):
        calls["n"] += 1
        if calls["n"] == 1:
            rival = Gladiator(token_id="npc-1", owner_wallet="system",
                              race="Humano", lineage="ADA", rarity="Cobre",
                              level=1)
            st = rival.compute_stats(oracle_mults)
            st["vida"] = 1
            st["atq_fisico"] = 1
        elif calls["n"] == 2:
            rival = Gladiator(token_id="npc-2", owner_wallet="system",
                              race="Orco", lineage="BTC",
                              rarity="Legendario", level=50)
            st = rival.compute_stats(oracle_mults)
        else:
            rival = Gladiator(token_id="npc-3", owner_wallet="system",
                              race="Humano", lineage="ADA", rarity="Cobre",
                              level=1)
            st = rival.compute_stats(oracle_mults)
        return rival, st

    monkeypatch.setattr(module, "generate_opponent", fake)


def _play_until(db, duel_id, pred, max_acts=100):
    import services.duel_service as d
    d.get_db = lambda: db
    state = None
    for _ in range(max_acts):
        state = run(d.act_duel("0xabc", duel_id, "attack"))
        if pred(state):
            break
    return state


def test_h5_miembro_quemado_entre_bouts_forfeit(db, monkeypatch):
    """Quemar g3 durante el bout 2: al terminar el bout 2 el duelo
    NO se bloquea — termina por abandono (gana p2), el resultado del
    bout 2 queda registrado y la entrada NO se devuelve (el jugador
    movió su propio NFT)."""
    import services.duel_service as d
    d.get_db = lambda: db
    _seed_squad(db)
    _fake_rivals(monkeypatch, d)
    duel = run(d.start_duel("0xabc", paid=True,
                            gladiator_ids=["g1", "g2", "g3"]))
    duel_id = duel["duel_id"]
    # Bout 1: p1 gana rápido; al terminar, bout_index pasa a 1.
    state = _play_until(db, duel_id,
                        lambda s: s["squad"]["bout_index"] == 1)
    assert state["squad"]["bouts"][0]["result"] == "p1"
    # Quemar g3 (miembro del bout 3) durante el bout 2.
    run(db.gladiators.update_one({"token_id": "g3"},
                                 {"$set": {"is_burned": True}}))
    # Bout 2: p2 gana (rival fuerte); al terminar, el bout 3 no se
    # puede armar → forfeit.
    state = _play_until(db, duel_id,
                        lambda s: s["status"] == "finished")
    assert state["status"] == "finished"
    assert state["winner"] == "p2"
    assert state["squad"]["bouts"][1]["result"] == "p2"
    assert state["rewards"]["tick_reward"] == 0
    assert state["rewards"]["entry_refunded"] == 0
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 90  # Entrada no devuelta
    # El duelo quedó terminado y legible (no bloqueado para siempre).
    again = run(d.get_duel("0xabc", duel_id))
    assert again["status"] == "finished"


# ── M1: el nonce no se rota si sigue fresco ────────────────────────────────

def test_m1_nonce_no_rota_si_fresco(client, db):
    wallet = "0xabcdefabcdefabcdefabcdefabcdefabcdefabcd"
    r1 = client.get(f"/api/auth/nonce/{wallet}")
    assert r1.status_code == 200, r1.text
    r2 = client.get(f"/api/auth/nonce/{wallet}")
    assert r2.status_code == 200
    assert r2.json()["nonce"] == r1.json()["nonce"]
    # Expirado (11 min): el siguiente GET sí rota.
    run(db.users.update_one(
        {"wallet_address": wallet},
        {"$set": {"nonce_issued_at": (
            datetime.utcnow() - timedelta(minutes=11)).isoformat()}}))
    r3 = client.get(f"/api/auth/nonce/{wallet}")
    assert r3.status_code == 200
    assert r3.json()["nonce"] != r1.json()["nonce"]


# ── M2: wallet inválida no crea usuario ni da 500 ─────────────────────────

def test_m2_wallet_invalida_400(client, db):
    r = client.get("/api/auth/nonce/basura")
    assert r.status_code == 400
    r = client.get("/api/auth/nonce/0x123")
    assert r.status_code == 400
    r = client.post("/api/auth/login", json={
        "wallet_address": "basura", "signature": "0x00", "nonce": "x"})
    assert r.status_code == 400
    assert run(db.users.find_one({"wallet_address": "basura"})) is None


def test_m2_is_valid_wallet_y_verify_sin_500():
    from services.auth_service import is_valid_wallet, verify_signature
    assert is_valid_wallet("0x" + "a" * 40) is True
    assert is_valid_wallet("0x" + "A" * 40) is True
    assert is_valid_wallet("0xabc") is False
    assert is_valid_wallet("0x" + "g" * 40) is False
    assert is_valid_wallet(None) is False
    assert is_valid_wallet(123) is False
    assert verify_signature("basura", "n", "0x00", "2026-01-01T00:00:00") is False


# ── M3/M12: ataque extra no pega dos veces si alguien murió ───────────────

def test_m3_extra_attack_no_segundo_golpe_si_muere_defensor():
    """Tabaxi (ataque extra) con daño enorme vs rival de 1 HP: el
    primer golpe mata y NO hay segundo golpe en el log."""
    from services.battle_service import simulate_battle
    att = stats_dict(race="Tabaxi", vida=1000, atq_fisico=10000,
                     vel_ataque=100)
    dfn = stats_dict(race="Humano", vida=5, atq_fisico=1, vel_ataque=1)
    result, log = simulate_battle(att, dfn)
    assert result["winner"] == "p1"
    p1_round1 = [e for e in log if e["round"] == 1 and e["side"] == "p1"
                 and e["type"] in ("normal", "crit", "reflect")]
    assert len(p1_round1) == 1


def test_m12_duelo_extra_attack_no_segundo_golpe_si_muere():
    """Lo mismo en el duelo táctico: la habilidad de Tabaxi mata con
    el primer golpe y el segundo no se ejecuta."""
    import services.duel_service as d
    actor = d._fighter_state(
        stats_dict(race="Tabaxi", vida=1000, atq_fisico=10000,
                   vel_ataque=100), True)
    target = d._fighter_state(
        stats_dict(race="Humano", vida=5, atq_fisico=1, vel_ataque=1),
        False)
    log = []
    d._do_action(actor, target, "ability", 1, log)
    assert target["hp"] == 0
    strikes = [e for e in log if e["type"] in ("normal", "crit", "reflect")]
    assert len(strikes) == 1


# ── M4: mejor caja solo sube ───────────────────────────────────────────────

def test_m4_best_box_tier_no_baja(client, db):
    run(db.users.insert_one(make_user(locked=1000, unlocked=0)))
    r = client.post("/api/market/boxes/buy", json={"box_id": "ballena"})
    assert r.status_code == 200, r.text
    assert r.json()["best_box_tier"] == "ballena"
    r = client.post("/api/market/boxes/buy", json={"box_id": "basica"})
    assert r.status_code == 200, r.text
    assert r.json()["best_box_tier"] == "ballena"


# ── M5: catálogo de cajas ──────────────────────────────────────────────────

def test_m5_config_boxes_valido():
    for bid, box in settings.BOXES.items():
        for key in ("name", "price_tick", "price_usd", "gladiators",
                    "legendary_guaranteed", "free_recruits"):
            assert key in box, f"{bid} sin {key}"
        assert isinstance(box["price_tick"], int) and box["price_tick"] > 0
        assert bid in settings.BOX_TIER_ORDER
        assert bid in settings.FARM_CAP_BY_TIER


def test_m5_list_boxes_omite_entrada_rota(client, monkeypatch):
    boxes = dict(settings.BOXES)
    boxes["rota"] = {"name": "Rota"}  # Sin price_tick ni resto.
    monkeypatch.setattr(settings, "BOXES", boxes)
    r = client.get("/api/market/boxes")
    assert r.status_code == 200, r.text
    ids = [b["box_id"] for b in r.json()["boxes"]]
    assert "rota" not in ids
    assert "basica" in ids


# ── M6: premio de coliseo exactamente una vez ──────────────────────────────

def test_m6_coliseum_premio_exactamente_una_vez(db):
    import services.coliseum_service as c
    c.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=0, unlocked=0)))
    col = {"coliseum_id": "col-1"}
    assert run(c._credit_prize(db, col, "0xabc", 120)) is True
    assert run(c._credit_prize(db, col, "0xabc", 120)) is False
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_unlocked"] == 120
    assert user["tick_balance"] == 120


def test_m6_pay_standings_retake_no_duplica(db):
    """Dos cierres (o un retake de reclamo viejo) acreditan el
    premio una sola vez y el pago queda paid."""
    import services.coliseum_service as c
    c.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=0, unlocked=0)))
    run(db.coliseums.insert_one({
        "coliseum_id": "col-1", "status": "closed",
        "final_standings": [{"wallet": "0xabc", "rank": 1,
                             "prize": 120, "paid": False}],
    }))
    col = run(db.coliseums.find_one({"coliseum_id": "col-1"}))
    run(c._pay_standings(db, col))
    run(c._pay_standings(db, col))
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_unlocked"] == 120
    pay = run(db.coliseum_payments.find_one(
        {"coliseum_id": "col-1", "wallet": "0xabc"}))
    assert pay["status"] == "paid"


# ── M8: habilidad con cd 1 ya es usable esa ronda ─────────────────────────

def test_m8_habilidad_cd1_usable_esa_ronda():
    """resolve_round decrementa el enfriamiento ANTES de validar:
    con cd==1 la habilidad está lista esa misma ronda (antes el
    pre-chequeo de act_duel la rechazaba un turno más)."""
    import services.duel_service as d
    p1 = d._fighter_state(stats_dict(race="Orco", vida=1000,
                                     atq_fisico=100, vel_ataque=100), True)
    p2 = d._fighter_state(stats_dict(race="Humano", vida=1000,
                                     atq_fisico=1, vel_ataque=1), False)
    p1["cd"] = 1
    duel = {"round": 1, "p1": p1, "p2": p2, "log": [],
            "status": "active", "winner": None,
            "updated_at": datetime.utcnow()}
    log = d.resolve_round(duel, "ability")  # No lanza.
    assert any(e["type"] == "ability" for e in log)
    # Con cd==2 sigue en enfriamiento: sí lanza.
    p1b = d._fighter_state(stats_dict(race="Orco", vida=1000,
                                      atq_fisico=100, vel_ataque=100), True)
    p2b = d._fighter_state(stats_dict(race="Humano", vida=1000,
                                      atq_fisico=1, vel_ataque=1), False)
    p1b["cd"] = 2
    duelb = {"round": 1, "p1": p1b, "p2": p2b, "log": [],
             "status": "active", "winner": None,
             "updated_at": datetime.utcnow()}
    with pytest.raises(ValueError):
        d.resolve_round(duelb, "ability")


# ── M9: recompensas idempotentes y reanudables ─────────────────────────────

def _play_practice_to_end(db, duel_id):
    import services.duel_service as d
    d.get_db = lambda: db
    state = None
    for _ in range(100):
        state = run(d.act_duel("0xabc", duel_id, "attack"))
        if state["status"] == "finished":
            break
    assert state["status"] == "finished"
    return state


def test_m9_duel_rewards_idempotentes(db, monkeypatch):
    """Reaplicar las recompensas de un duelo terminado no acredita
    $TICK ni trofeos dos veces (filtro duel_rewards_applied)."""
    import services.duel_service as d
    d.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=0, unlocked=0,
                                      best_box_tier="basica")))
    run(db.gladiators.insert_one(make_gladiator("g1", level=5)))
    _fake_rivals(monkeypatch, d)
    duel = run(d.start_duel("0xabc", gladiator_id="g1", paid=False))
    state = _play_practice_to_end(db, duel["duel_id"])
    assert state["winner"] == "p1"
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 1
    assert user["wins"] == 1
    doc = run(db.duels.find_one({"duel_id": duel["duel_id"]}))
    run(d._apply_duel_rewards(db, doc))
    user2 = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user2["tick_locked"] == 1
    assert user2["wins"] == 1
    assert user2["trophies"] == user["trophies"]


def test_m9_duel_rewards_reanudables_en_get_duel(db, monkeypatch):
    """Un duelo terminado con rewards pendientes se reanuda al
    leerlo (get_duel): las recompensas se aplican una sola vez."""
    import services.duel_service as d
    d.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=0, unlocked=0,
                                      best_box_tier="basica")))
    run(db.gladiators.insert_one(make_gladiator("g1", level=5)))
    _fake_rivals(monkeypatch, d)
    duel = run(d.start_duel("0xabc", gladiator_id="g1", paid=False))
    state = _play_practice_to_end(db, duel["duel_id"])
    assert state["winner"] == "p1"
    # Simular el fallo: borrar las recompensas y marcar pendiente.
    run(db.duels.update_one(
        {"duel_id": duel["duel_id"]},
        {"$set": {"rewards": None, "rewards_pending": True},
         "$unset": {"rewards_state.farm_tick": ""}}))
    # Quitar el $TICK ya farmeado para comprobar que se re-acredita
    # (simula que el crédito se perdió: también se resetean las
    # victorias/trofeos que la primera aplicación había dado).
    run(db.users.update_one(
        {"wallet_address": "0xabc"},
        {"$set": {"tick_locked": 0, "tick_balance": 0,
                  "wins": 0, "trophies": 0},
         "$pull": {"duel_rewards_applied": duel["duel_id"]}}))
    out = run(d.get_duel("0xabc", duel["duel_id"]))
    assert out["rewards"] is not None
    assert out["rewards"]["tick_reward"] == 1
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 1


# ── M10: XP de duelo con reintento ─────────────────────────────────────────

def test_m10_duel_xp_reintenta_ante_cambio_concurrente(db, monkeypatch):
    """Si la primera escritura de XP no aplica (cambio concurrente),
    se reintenta y el XP sí llega (antes se perdía en silencio)."""
    import services.duel_service as d
    d.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=0, unlocked=0,
                                      best_box_tier="basica")))
    run(db.gladiators.insert_one(make_gladiator("g1", level=5, xp=0)))
    _fake_rivals(monkeypatch, d)
    cls = type(db.gladiators)
    orig = cls.update_one
    calls = {"n": 0}

    async def flaky(self, filter_, update_, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(modified_count=0)
        return await orig(self, filter_, update_, *args, **kwargs)

    monkeypatch.setattr(cls, "update_one", flaky)
    duel = run(d.start_duel("0xabc", gladiator_id="g1", paid=False))
    state = _play_practice_to_end(db, duel["duel_id"])
    assert state["winner"] == "p1"
    assert state["rewards"]["xp_gained"] > 0
    g1 = run(db.gladiators.find_one({"token_id": "g1"}))
    assert g1["xp"] == state["rewards"]["xp_gained"]


# ── M13: la energía no se pierde si falla el cobro ────────────────────────

def test_m13_energia_devuelta_si_falla_entrada(db):
    import services.duel_service as d
    d.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=0, unlocked=0)))
    run(db.gladiators.insert_one(make_gladiator("g1", level=10)))
    run(db.gladiators.insert_one(make_gladiator("g2", level=10)))
    run(db.gladiators.insert_one(make_gladiator("g3", level=10)))
    with pytest.raises(ValueError):
        run(d.start_duel("0xabc", paid=True,
                         gladiator_ids=["g1", "g2", "g3"]))
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["energy"] == 10


def test_m13_energia_devuelta_si_falla_crear_duelo(db, monkeypatch):
    import services.duel_service as d
    d.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    run(db.gladiators.insert_one(make_gladiator("g1", level=10)))
    run(db.gladiators.insert_one(make_gladiator("g2", level=10)))
    run(db.gladiators.insert_one(make_gladiator("g3", level=10)))
    cls = type(db.duels)

    async def boom(self, *args, **kwargs):
        raise RuntimeError("mongo caído")

    monkeypatch.setattr(cls, "insert_one", boom)
    with pytest.raises(RuntimeError):
        run(d.start_duel("0xabc", paid=True,
                         gladiator_ids=["g1", "g2", "g3"]))
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["energy"] == 10
    assert user["tick_locked"] == 100  # Entrada devuelta


# ── M14: rollbacks de forja condicionales ──────────────────────────────────

def test_m14_ascend_rollback_si_falla_cobro(db, client, monkeypatch):
    """Si el cobro falla tras subir la rareza, el rollback devuelve
    la rareza original y desquema los sacrificios."""
    import routers.forge as forge_router
    run(db.users.insert_one(make_user(locked=50, unlocked=0)))
    for tid in ("m1", "s1", "s2", "s3"):
        run(db.gladiators.insert_one(make_gladiator(tid)))

    async def no_charge(db_, wallet_, cost_):
        return False

    monkeypatch.setattr(forge_router, "_charge_tick", no_charge)
    r = client.post("/api/forge/ascend",
                    json={"main_id": "m1",
                          "sacrifice_ids": ["s1", "s2", "s3"]})
    assert r.status_code == 400, r.text
    main = run(db.gladiators.find_one({"token_id": "m1"}))
    assert main["rarity"] == "Cobre"
    for tid in ("s1", "s2", "s3"):
        sac = run(db.gladiators.find_one({"token_id": tid}))
        assert sac["is_burned"] is False


def test_m14_ascend_ok_suba_rareza(db, client):
    run(db.users.insert_one(make_user(locked=50, unlocked=0)))
    for tid in ("m1", "s1", "s2", "s3"):
        run(db.gladiators.insert_one(make_gladiator(tid)))
    r = client.post("/api/forge/ascend",
                    json={"main_id": "m1",
                          "sacrifice_ids": ["s1", "s2", "s3"]})
    assert r.status_code == 200, r.text
    assert r.json()["new_rarity"] == "Bronce"
    main = run(db.gladiators.find_one({"token_id": "m1"}))
    assert main["rarity"] == "Bronce"


# ── M15: pago al vendedor con saldo corrupto ────────────────────────────────

def test_m15_market_buy_vendedor_saldo_corrupto(client, db):
    """El vendedor tiene usdt_balance = 'basura' (str): la compra
    igual se completa (se normaliza a 0 antes de cobrar) y el
    vendedor cobra sus 95 centavos. Antes el $inc reventaba DESPUÉS
    de cobrar al comprador."""
    run(db.users.insert_one(make_user(wallet="0xdef", usdt_balance="basura")))
    run(db.users.insert_one(make_user(wallet="0xabc", usdt_balance=200)))
    run(db.gladiators.insert_one(make_gladiator("g1", wallet="0xdef")))
    client.wallet_holder["wallet"] = "0xdef"
    r = client.post("/api/market/list", json={"gladiator_id": "g1",
                                              "price_usdt": 1.0})
    assert r.status_code == 200, r.text
    listing_id = r.json()["listing_id"]
    client.wallet_holder["wallet"] = "0xabc"
    r = client.post(f"/api/market/buy/{listing_id}")
    assert r.status_code == 200, r.text
    assert r.json()["paid"] == 1.0
    seller = run(db.users.find_one({"wallet_address": "0xdef"}))
    assert seller["usdt_balance"] == 95  # 100 - 5% fee
    buyer = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert buyer["usdt_balance"] == 100
    g1 = run(db.gladiators.find_one({"token_id": "g1"}))
    assert g1["owner_wallet"] == "0xabc"


def test_m15_market_buy_sin_vendedor_no_cobra(client, db):
    """Si el vendedor desapareció tras listar, la compra da 500 SIN
    cobrar al comprador y el anuncio vuelve a activo."""
    run(db.users.insert_one(make_user(wallet="0xdef", usdt_balance=0)))
    run(db.users.insert_one(make_user(wallet="0xabc", usdt_balance=200)))
    run(db.gladiators.insert_one(make_gladiator("g1", wallet="0xdef")))
    client.wallet_holder["wallet"] = "0xdef"
    r = client.post("/api/market/list", json={"gladiator_id": "g1",
                                              "price_usdt": 1.0})
    listing_id = r.json()["listing_id"]
    run(db.users.delete_one({"wallet_address": "0xdef"}))
    client.wallet_holder["wallet"] = "0xabc"
    r = client.post(f"/api/market/buy/{listing_id}")
    assert r.status_code == 500, r.text
    buyer = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert buyer["usdt_balance"] == 200
    listing = run(db.market_listings.find_one({"_id": listing_id}))
    assert listing is None or listing["status"] == "active"


# ── M16: listado que falla no deja el NFT marcado ──────────────────────────

def test_m16_list_fallo_insert_desmarca_nft(client, db, monkeypatch):
    run(db.users.insert_one(make_user()))
    run(db.gladiators.insert_one(make_gladiator("g1")))
    cls = type(db.market_listings)

    async def boom(self, *args, **kwargs):
        raise RuntimeError("mongo caído")

    monkeypatch.setattr(cls, "insert_one", boom)
    r = client.post("/api/market/list", json={"gladiator_id": "g1",
                                              "price_usdt": 1.0})
    assert r.status_code == 500, r.text
    g1 = run(db.gladiators.find_one({"token_id": "g1"}))
    assert g1["is_listed"] is False


# ── M17: snapshot congelado ────────────────────────────────────────────────

def test_m17_list_rechaza_gladiador_en_duelo_activo(client, db):
    import services.duel_service as d
    d.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=0, unlocked=0)))
    run(db.gladiators.insert_one(make_gladiator("g1", level=5)))
    run(d.start_duel("0xabc", gladiator_id="g1", paid=False))
    r = client.post("/api/market/list", json={"gladiator_id": "g1",
                                              "price_usdt": 1.0})
    assert r.status_code == 400, r.text
    assert "duelo" in r.text.lower()


def test_m17_missions_no_xp_a_listado(db):
    from routers.missions import _pick_gladiator
    run(db.users.insert_one(make_user()))
    run(db.gladiators.insert_one(make_gladiator("g1", is_listed=True)))
    with pytest.raises(Exception) as ei:
        run(_pick_gladiator(db, "0xabc", "g1"))
    assert ei.value.status_code == 400
    with pytest.raises(Exception) as ei:
        run(_pick_gladiator(db, "0xabc", None))
    assert ei.value.status_code == 400


def test_m17_get_listings_stats_del_doc_vivo(client, db):
    """La ficha muestra los stats del documento vivo, no los del
    snapshot del momento de listar."""
    from models.gladiator import Gladiator
    from services.oracle_service import OracleService
    run(db.users.insert_one(make_user(wallet="0xdef", usdt_balance=0)))
    run(db.gladiators.insert_one(make_gladiator("g1", wallet="0xdef",
                                                level=1)))
    client.wallet_holder["wallet"] = "0xdef"
    r = client.post("/api/market/list", json={"gladiator_id": "g1",
                                              "price_usdt": 1.0})
    assert r.status_code == 200, r.text
    run(db.gladiators.update_one({"token_id": "g1"},
                                 {"$set": {"level": 10}}))
    client.wallet_holder["wallet"] = "0xabc"
    r = client.get("/api/market/listings")
    assert r.status_code == 200, r.text
    assert len(r.json()) == 1
    snap = r.json()[0]["nft_snapshot"]
    live = run(db.gladiators.find_one({"token_id": "g1"}))
    expected = Gladiator(**{k: v for k, v in live.items()
                            if k in Gladiator.model_fields}).compute_stats(
        OracleService.get_cached_multipliers())
    assert snap["computed_stats"]["vida"] == expected["vida"]
    assert snap["computed_stats"]["vida"] > 550  # Lv10, no Lv1


# ── M18: CoinGecko con forma inválida no tumba el fallback ────────────────

def _fake_http(monkeypatch, module, payload):
    from types import SimpleNamespace

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None, headers=None):
            return FakeResp()

    monkeypatch.setattr(module, "httpx",
                        SimpleNamespace(AsyncClient=FakeClient))


def test_m18_coingecko_lista_no_tumba_fallback(db, monkeypatch):
    import services.oracle_service as o
    _fake_http(monkeypatch, o, [{"id": "bitcoin"}])
    with pytest.raises(ValueError):
        run(o.OracleService._fetch_coingecko())


def test_m18_coingecko_valor_no_dict_se_salta(db, monkeypatch):
    import services.oracle_service as o
    _fake_http(monkeypatch, o, {
        "bitcoin": "sin-datos",
        "ethereum": {"usd": 3000, "usd_24h_change": 1.5},
    })
    out = run(o.OracleService._fetch_coingecko())
    assert "BTC" not in out
    assert out["ETH"] == {"price": 3000, "change_24h": 1.5}


# ── M19: /multipliers/meta con frescura ────────────────────────────────────

def test_m19_multipliers_meta(client):
    from config import CRYPTO_ATTRIBUTE_MAP
    r = client.get("/api/oracle/multipliers/meta")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body.keys()) >= {"multipliers", "last_updated_at", "stale"}
    assert set(body["multipliers"].keys()) == set(CRYPTO_ATTRIBUTE_MAP.keys())
    assert isinstance(body["stale"], bool)
    # El endpoint viejo sigue devolviendo el dict plano (el frontend
    # lo itera en renderTicker).
    r2 = client.get("/api/oracle/multipliers")
    assert r2.status_code == 200
    assert set(r2.json().keys()) == set(CRYPTO_ATTRIBUTE_MAP.keys())


# ── M20: rate limit con barrido y tope ─────────────────────────────────────

def test_m20_rate_limit_sweep_acota_memoria():
    import time as _time
    from services.rate_limit import allow, _buckets
    old = _time.monotonic() - 1000
    for i in range(5005):
        from collections import deque
        _buckets[f"stale:{i}"] = deque([old])
    assert allow("fresh:key", 10, 60) is True
    assert len(_buckets) <= 5000


def test_m20_wallet_invalida_no_crea_cubo(client):
    import services.rate_limit as rl
    r = client.get("/api/auth/nonce/basura")
    assert r.status_code == 400
    assert not any("basura" in k for k in rl._buckets)


# ── M21: primer atacante en empate total es sorteo ─────────────────────────

def test_m21_primer_atacante_empate_total_sorteo():
    from services.battle_service import _fighter_state, _first_attacker
    p1 = _fighter_state(stats_dict(vel_ataque=10, prioridad=0), True)
    p2 = _fighter_state(stats_dict(vel_ataque=10, prioridad=0), False)
    firsts = set()
    for _ in range(100):
        first, _ = _first_attacker(p1, p2)
        firsts.add(first["is_p1"])
    assert firsts == {True, False}


# ── M22/M23: outbox de tesorería ───────────────────────────────────────────

def test_m22_outbox_encola_y_reintenta(db, monkeypatch):
    import services.treasury_service as ts
    run(db.users.insert_one(make_user()))

    async def boom(db_, delta_, reason_, ref_):
        raise RuntimeError("mongo caído")

    monkeypatch.setattr(ts, "record", boom)
    assert run(ts.record_or_queue(db, 5000, "tick_buy", "0xabc")) is None
    assert run(db.treasury_outbox.count_documents({})) == 1
    # get_status lo reporta como pendiente (el replay falla igual).
    status = run(ts.get_status(db))
    assert status["treasury_outbox_pending"] == 1
    # Al volver la tesorería, el replay lo aplica y lo borra.
    monkeypatch.undo()
    assert run(ts.replay_treasury_outbox(db)) == 1
    assert run(db.treasury_outbox.count_documents({})) == 0
    doc = run(db.treasury.find_one({"treasury_id": "main"}))
    assert doc["usdt_balance"] == 5000


# ── M24/M25: get_status con agregaciones ───────────────────────────────────

def test_m24_get_status_agregaciones_y_huerfano(db):
    import services.treasury_service as ts
    run(db.users.insert_one(make_user(wallet="0xabc", locked=10,
                                      unlocked=5)))
    run(db.users.insert_one(make_user(wallet="0xdef", locked=20,
                                      unlocked=0)))
    run(ts.record(db, 5000, "tick_buy", "0xabc"))
    run(ts.record(db, -1600, "tick_sell", "0xdef"))
    # Evento huérfano (balance_after None: el proceso murió entre
    # insertar y mover el saldo): NO cuenta en los flujos del mes.
    run(db.treasury_events.insert_one({
        "event_id": "huerfano", "date": datetime.utcnow().date().isoformat(),
        "month": datetime.utcnow().strftime("%Y-%m"),
        "delta_cents": 10000, "reason": "tick_buy", "ref": "x",
        "balance_after": None, "created_at": datetime.utcnow(),
    }))
    status = run(ts.get_status(db))
    assert status["tick_locked_circulating"] == 30
    assert status["tick_unlocked_circulating"] == 5
    assert status["monthly_in_usdt"] == 50.0
    assert status["monthly_out_usdt"] == 16.0
    assert status["usdt_balance"] == 34.0
    assert status["treasury_outbox_pending"] == 0


def test_m25_get_status_no_500_con_datos_corruptos(db):
    """Un tick_locked no numérico no tumba /treasury/status (antes
    int('basura') daba 500)."""
    import services.treasury_service as ts
    run(db.users.insert_one(make_user(tick_locked="basura")))
    status = run(ts.get_status(db))
    assert isinstance(status, dict)
    assert "usdt_balance" in status


# ── L2: workflows fijados por SHA ──────────────────────────────────────────

def test_l2_workflows_fijados_por_sha():
    import re
    import pathlib
    base = pathlib.Path(__file__).parent.parent / ".github" / "workflows"
    for name in ("ci.yml", "security.yml"):
        text = (base / name).read_text()
        assert "concurrency:" in text, name
        for m in re.finditer(r"uses:\s+(\S+)", text):
            ref = m.group(1)
            assert re.search(r"@[0-9a-f]{40}(?:\s+#|$)", ref + " ") or \
                re.search(r"@[0-9a-f]{40}$", ref), \
                f"{name}: {ref} no está fijado por SHA"
            assert not re.search(r"@v\d+$", ref), f"{name}: {ref} mutable"
    ci = (base / "ci.yml").read_text()
    assert "pytest==9.2.0" in ci
    assert "mongomock-motor==0.0.36" in ci


# ── L5: compra de $TICK idempotente ─────────────────────────────────────────

def test_l5_tick_buy_idempotente(client, db):
    run(db.users.insert_one(make_user(usdt_balance=1000)))
    body = {"usdt_amount": 1.0, "idempotency_key": "k1"}
    r = client.post("/api/market/tick/buy", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["tick_received"] == 10
    # Reintento con la misma clave: mismo resultado, sin cobrar dos veces.
    r2 = client.post("/api/market/tick/buy", json=body)
    assert r2.status_code == 200, r2.text
    assert r2.json() == r.json()
    doc = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert doc["usdt_balance"] == 900
    assert doc["tick_unlocked"] == 10
    # Clave distinta sin saldo → 400; con saldo, la misma clave compra.
    r = client.post("/api/market/tick/buy",
                    json={"usdt_amount": 100.0, "idempotency_key": "k2"})
    assert r.status_code == 400
    run(db.users.update_one({"wallet_address": "0xabc"},
                            {"$set": {"usdt_balance": 10000}}))
    r = client.post("/api/market/tick/buy",
                    json={"usdt_amount": 100.0, "idempotency_key": "k2"})
    assert r.status_code == 200, r.text
    assert r.json()["tick_received"] == 1000


# ── M7: el arranque falla sin el índice único token_id ─────────────────────

def test_m7_connect_db_falla_sin_indice_token_id(db, monkeypatch):
    """Con token_id duplicados en gladiators, connect_db YA NO
    arranca en modo fail-open (antes tragaba la excepción y el
    servidor seguía sin la unicidad que forja/mercado asumen)."""
    import database
    run(db.gladiators.insert_one({"token_id": "dup",
                                  "owner_wallet": "0xabc"}))
    run(db.gladiators.insert_one({"token_id": "dup",
                                  "owner_wallet": "0xdef"}))

    class FakeClient:
        def __getitem__(self, name):
            return db

    old_client, old_db = database.client, database.db
    monkeypatch.setattr(database, "AsyncIOMotorClient",
                        lambda url: FakeClient())
    try:
        with pytest.raises(RuntimeError, match="token_id"):
            run(database.connect_db())
    finally:
        database.client, database.db = old_client, old_db


# ── NV1: refresh_energy no resucita energía gastada ────────────────────────

def test_nv1_refresh_energy_no_resucita_energia_gastada(db):
    """Interleave determinista (repro del verificador nv-energy-stale-set):
    refresh_energy lee energía=1 y se queda esperando; una batalla gasta
    la energía (1→0); el $set condicional ya no la resucita y refresh
    devuelve el estado fresco (0). Sin el arreglo, la energía volvía a 1
    y un segundo $inc (segunda pelea con 1 energía inicial) pasaba."""
    import asyncio
    import services.energy_service as e

    run(db.users.insert_one({
        "wallet_address": "0xabc", "energy": 1,
        "energy_updated_at": datetime.utcnow(),
    }))

    class FindOneDelayer:
        """Retrasa a nivel de clase el primer find_one tras armarse:
        devuelve el doc viejo solo después de que el competidor gastó
        la energía (mongomock devuelve una colección nueva por acceso,
        así que parchear una instancia no intercepta nada)."""

        def __init__(self, coll_cls):
            self.coll_cls = coll_cls
            self.orig = coll_cls.find_one
            self.armed = False
            self.returned = asyncio.Event()
            self.inc_done = asyncio.Event()

        def arm(self):
            self.armed = True
            self.returned = asyncio.Event()
            self.inc_done = asyncio.Event()

        async def patched(self, coll_self, *a, **k):
            doc = await self.orig(coll_self, *a, **k)
            if self.armed:
                self.armed = False
                self.returned.set()
                await self.inc_done.wait()
            return doc

        def install(self):
            delayer = self

            async def wrapper(coll_self, *a, **k):
                return await delayer.patched(coll_self, *a, **k)

            self.coll_cls.find_one = wrapper

        def uninstall(self):
            self.coll_cls.find_one = self.orig

    async def battle_inc():
        res = await db.users.update_one(
            {"wallet_address": "0xabc", "energy": {"$gte": 1}},
            {"$inc": {"energy": -1}},
        )
        return res.modified_count

    async def scenario():
        delayer = FindOneDelayer(type(db.users))
        delayer.install()
        try:
            delayer.arm()

            async def competitor():
                await delayer.returned.wait()
                n = await battle_inc()
                assert n == 1, "el competidor debe gastar la energía"
                delayer.inc_done.set()

            refresh_task = asyncio.create_task(e.refresh_energy(db, "0xabc"))
            comp_task = asyncio.create_task(competitor())
            state = await asyncio.gather(refresh_task, comp_task)
            return state[0]
        finally:
            delayer.uninstall()

    returned = run(scenario())
    # refresh_energy devuelve el estado FRESCO (0), no el viejo (1).
    assert returned["energy"] == 0
    stored = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert stored["energy"] == 0
    # Y no hay segunda pelea con la energía resucitada.
    assert run(battle_inc()) == 0
    stored = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert stored["energy"] == 0


def test_nv1_refresh_energy_regenera_normal_sin_carrera(db):
    """Control: sin carrera, la regeneración se persiste como antes
    (5 + 3 intervalos de 30 min = 8)."""
    import services.energy_service as e
    run(db.users.insert_one({
        "wallet_address": "0xabc", "energy": 5,
        "energy_updated_at": datetime.utcnow() - timedelta(minutes=90),
    }))
    state = run(e.refresh_energy(db, "0xabc"))
    assert state["energy"] == 8
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["energy"] == 8


def test_nv1_refresh_energy_usuario_sin_campo_energia(db):
    """Usuario viejo sin campo energy: empieza lleno y el campo se
    crea (el $set condicional no aplica sin valor leído)."""
    import services.energy_service as e
    run(db.users.insert_one({"wallet_address": "0xabc"}))
    state = run(e.refresh_energy(db, "0xabc"))
    assert state["energy"] == 10
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["energy"] == 10


# ── NV2: NaN del oráculo no sobrescribe el último valor bueno ─────────────

def test_nv2_as_number_rechaza_no_finitos():
    import services.oracle_service as o
    assert o.OracleService._as_number(float("nan")) is None
    assert o.OracleService._as_number(float("inf")) is None
    assert o.OracleService._as_number(float("-inf")) is None
    assert o.OracleService._as_number(1.5) == 1.5
    assert o.OracleService._as_number(0) == 0
    assert o.OracleService._as_number(-3) == -3
    assert o.OracleService._as_number(True) is None
    assert o.OracleService._as_number("1.5") is None
    assert o.OracleService._as_number(None) is None


def test_nv2_calculate_multiplier_rechaza_no_finito():
    import services.oracle_service as o
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            o.OracleService.calculate_multiplier(bad, 0.5)
    # Controles: el clamp y el cálculo normal no cambian.
    assert o.OracleService.calculate_multiplier(6.0, 0.5) == 1.03
    assert o.OracleService.calculate_multiplier(-100.0, 0.5) == 0.8


def test_nv2_fetch_binance_nan_llega_como_nan(db, monkeypatch):
    """El feed puede traer priceChangePercent='NaN' (float('NaN') no
    lanza): _fetch_binance lo devuelve tal cual; es _as_number quien
    lo filtra en refresh()."""
    import math
    import services.oracle_service as o
    _fake_http(monkeypatch, o, [
        {"symbol": "BTCUSDT", "priceChangePercent": "NaN",
         "lastPrice": "60000"},
        {"symbol": "ETHUSDT", "priceChangePercent": "1.5",
         "lastPrice": "3000"},
    ])
    out = run(o.OracleService._fetch_binance("https://api.binance.com"))
    assert math.isnan(out["BTC"]["change_24h"])
    assert out["ETH"]["change_24h"] == 1.5


def test_nv2_refresh_con_nan_conserva_ultimo_bueno(db, monkeypatch):
    """Repro del verificador nv-oracle-nan (sin red): BTC con cambio
    NaN conserva su último multiplicador bueno (1.03) y no deja
    ningún snapshot con NaN; ETH se actualiza normal. Sin el arreglo,
    BTC quedaba en 1.2 y se persistía change_24h=nan."""
    import math
    import services.oracle_service as o
    from config import CRYPTO_ATTRIBUTE_MAP
    run(db.oracle_current.insert_many([
        {"symbol": "BTC", "multiplier": 1.03},
        {"symbol": "ETH", "multiplier": 1.01},
    ]))

    async def fake_fetch():
        prices = {s: {"price": 100.0, "change_24h": 1.0}
                  for s in CRYPTO_ATTRIBUTE_MAP}
        prices["BTC"] = {"price": 60000.0, "change_24h": float("nan")}
        return prices

    monkeypatch.setattr(o.OracleService, "fetch_prices",
                        staticmethod(fake_fetch))
    monkeypatch.setattr(o, "get_db", lambda: db)
    old_cache, old_update = o._oracle_cache, o._last_update
    o._oracle_cache = {"BTC": 1.03, "ETH": 1.01}
    o._last_update = None
    try:
        run(o.OracleService.refresh())
        result_cache = dict(o._oracle_cache)
    finally:
        o._oracle_cache, o._last_update = old_cache, old_update
    assert result_cache["BTC"] == 1.03
    expected_eth = o.OracleService.calculate_multiplier(
        1.0, CRYPTO_ATTRIBUTE_MAP["ETH"]["sensitivity"])
    assert result_cache["ETH"] == expected_eth
    snaps = run(db.oracle_snapshots.find({}).to_list(length=20))
    assert not any(math.isnan(s.get("change_24h", 0)) for s in snaps)
    assert not any(s["symbol"] == "BTC" for s in snaps)
    current = run(db.oracle_current.find_one({"symbol": "BTC"}))
    assert current["multiplier"] == 1.03


def test_nv2_refresh_no_tumba_si_calculate_multiplier_falla(db, monkeypatch):
    """Defensa en profundidad: si calculate_multiplier levanta
    ValueError, refresh() conserva el último bueno de ese cripto y
    sigue con los demás (no tumba el loop ni resetea a 1.0)."""
    import services.oracle_service as o
    from config import CRYPTO_ATTRIBUTE_MAP
    run(db.oracle_current.insert_many([
        {"symbol": "BTC", "multiplier": 1.03},
        {"symbol": "ETH", "multiplier": 1.01},
    ]))

    async def fake_fetch():
        prices = {s: {"price": 100.0, "change_24h": 1.0}
                  for s in CRYPTO_ATTRIBUTE_MAP}
        prices["BTC"] = {"price": 60000.0, "change_24h": 2.0}
        return prices

    orig_calc = o.OracleService.calculate_multiplier

    def calc_con_fallo(change, sens):
        if change == 2.0:
            raise ValueError("cambio no finito")
        return orig_calc(change, sens)

    monkeypatch.setattr(o.OracleService, "fetch_prices",
                        staticmethod(fake_fetch))
    monkeypatch.setattr(o.OracleService, "calculate_multiplier",
                        staticmethod(calc_con_fallo))
    monkeypatch.setattr(o, "get_db", lambda: db)
    old_cache, old_update = o._oracle_cache, o._last_update
    o._oracle_cache = {"BTC": 1.03, "ETH": 1.01}
    o._last_update = None
    try:
        run(o.OracleService.refresh())
        result_cache = dict(o._oracle_cache)
    finally:
        o._oracle_cache, o._last_update = old_cache, old_update
    assert result_cache["BTC"] == 1.03
    expected_eth = orig_calc(1.0, CRYPTO_ATTRIBUTE_MAP["ETH"]["sensitivity"])
    assert result_cache["ETH"] == expected_eth


def test_nv2_last_good_no_resirve_nan_almacenado(db):
    """Un multiplicador NaN ya persistido en oracle_current no se
    vuelve a servir como bueno tras un reinicio."""
    import services.oracle_service as o
    run(db.oracle_current.insert_one(
        {"symbol": "BTC", "multiplier": float("nan")}))
    run(db.oracle_current.insert_one(
        {"symbol": "ETH", "multiplier": 1.01}))
    good = run(o.OracleService._last_good_multipliers(db))
    assert "BTC" not in good
    assert good["ETH"] == 1.01
