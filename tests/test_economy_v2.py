"""Tests de la economía v2 — CandleClash (2026-11-28).

Cubre la lógica pura sin Mongo (topes de farmeo, ventas, sorteo
de cajas, mejor-de-3, XP) y los servicios con Mongo en memoria
(mongomock-motor, sin Atlas): apply_sale, charge_tick, ventana
mensual, farmeo diario, reclamo de misiones, compra de cajas,
tesorería y un duelo por escuadrón completo.

Para correr: pytest tests/test_economy_v2.py
(necesita pytest + mongomock-motor, solo para desarrollo).
"""
import asyncio
import os
import random
import sys
from datetime import datetime, timedelta

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-economy-v20123456789")
os.environ.setdefault("MONGODB_URL", "mongodb://localhost:27017/candleclash-test")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from mongomock_motor import AsyncMongoMockClient

from config import settings
from services.economy_v2 import (
    add_xp,
    farm_cap_for_tier,
    farm_state_for_user,
    farm_tick_for_win,
    roll_box_contents,
    squad_winner,
)
from services.tick_service import (
    apply_sale,
    apply_window_sale,
    charge_tick,
    plan_sale,
    plan_window_sale,
    refund_tick,
    split_tick,
    try_credit_farm_win,
)
from services.treasury_service import get_status, record


# ── Utilidades ──────────────────────────────────────────────────────────────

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
        "usdt_balance": 0,  # centavos enteros (3B)
        "energy": 10,
        "energy_updated_at": datetime.utcnow(),
        "trophies": 0,
        "wins": 0,
        "losses": 0,
    }
    user.update(extra)
    return user


@pytest.fixture
def db():
    client = AsyncMongoMockClient()
    database = client["candleclash_test"]
    yield database
    client.close()


@pytest.fixture
def db_with_indexes(db):
    run(db.mission_claims.create_index(
        [("wallet_address", 1), ("mission_id", 1), ("date", 1)],
        unique=True))
    return db


# ── Lógica pura: topes de farmeo ────────────────────────────────────────────

def test_farm_cap_por_tier():
    assert farm_cap_for_tier("basica") == 5
    assert farm_cap_for_tier("escuadron") == 8
    assert farm_cap_for_tier("batallon") == 12
    assert farm_cap_for_tier("ballena") == 16
    assert farm_cap_for_tier("ballena_plus") == 20


def test_farm_cap_sin_caja():
    # Cuenta nueva sin gladiadores: tope 0.
    assert farm_cap_for_tier(None, gladiator_count=0) == 0
    # Cuenta existente con gladiadores pero sin caja: tope de Básica.
    assert farm_cap_for_tier(None, gladiator_count=3) == 5


def test_farm_tick_for_win():
    # Básica (tope 5): las primeras 5 victorias dan 1, la 6ª da 0.
    assert farm_tick_for_win(5, 0) == 1
    assert farm_tick_for_win(5, 4) == 1
    assert farm_tick_for_win(5, 5) == 0
    # La 11ª victoria de Básica (tope 5, ya farmeados 10) da 0.
    assert farm_tick_for_win(5, 10) == 0
    # Ballena+ (tope 20): la 20ª da 1, la 21ª da 0.
    assert farm_tick_for_win(20, 19) == 1
    assert farm_tick_for_win(20, 20) == 0


def test_farm_state_resetea_por_dia():
    user = {"best_box_tier": "basica", "farm_date": "2026-11-27",
            "farm_locked_today": 5}
    state = farm_state_for_user(user, "2026-11-28", 1)
    assert state["farm_cap_today"] == 5
    assert state["farm_earned_today"] == 0
    assert state["farm_remaining_today"] == 5
    assert state["has_box"] is True


# ── Lógica pura: mejor-de-3 ─────────────────────────────────────────────────

def test_squad_winner():
    assert squad_winner(["p1", "p1"]) == "p1"
    assert squad_winner(["p2", "p2"]) == "p2"
    assert squad_winner(["p1", "p2", "p1"]) == "p1"
    assert squad_winner(["p1", "p2", "draw"]) == "draw"
    assert squad_winner(["draw", "draw", "draw"]) == "draw"
    assert squad_winner(["p1", "p2", "p2"]) == "p2"
    # Con 1 bout nadie tiene 2: aún no hay ganador.
    assert squad_winner(["p1"]) is None
    assert squad_winner(["p1", "p2"]) is None


# ── Lógica pura: XP ─────────────────────────────────────────────────────────

def test_add_xp_curva():
    # Nv1 + 120 XP (misión battles): sube a Nv2 (80) y sobran 40.
    assert add_xp(1, 0, 120) == (2, 40)
    # Nv50: ya no sube, el XP se acumula.
    assert add_xp(50, 0, 1000) == (50, 1000)
    # Nv10 + 80 XP (misión forge): no llega (necesita 1792).
    assert add_xp(10, 0, 80) == (10, 80)


# ── Lógica pura: sorteo de cajas ────────────────────────────────────────────

def test_caja_basica_un_gladiador():
    contents = roll_box_contents("basica", rng=random.Random(1))
    assert len(contents) == 1
    assert contents[0]["level"] == 1


def test_caja_ballen_plus_dos_legendarios_btc_eth():
    for seed in range(10):
        contents = roll_box_contents("ballena_plus", rng=random.Random(seed))
        # 32 sorteados + 2 legendarios garantizados al final.
        assert len(contents) == 34, f"semilla {seed}: {len(contents)}"
        garantizados = contents[-2:]
        assert all(c["rarity"] == "Legendario" for c in garantizados)
        assert all(c["lineage"] in ("BTC", "ETH") for c in garantizados)


def test_caja_ballena_un_legendario():
    for seed in range(10):
        contents = roll_box_contents("ballena", rng=random.Random(seed))
        assert len(contents) == 17  # 16 + 1 garantizado
        legendarios = [c for c in contents if c["rarity"] == "Legendario"]
        assert len(legendarios) >= 1


def test_caja_escuadron_y_batallon():
    assert len(roll_box_contents("escuadron", rng=random.Random(2))) == 5
    assert len(roll_box_contents("batallon", rng=random.Random(3))) == 8


# ── Lógica pura: ventas ─────────────────────────────────────────────────────

def test_plan_sale_minimo_20():
    user = make_user(locked=100, unlocked=0)
    with pytest.raises(ValueError, match="Mínimo"):
        plan_sale(user, 19)
    plan = plan_sale(user, 20)
    assert plan["from_locked"] == 20
    assert plan["from_unlocked"] == 0


def test_plan_sale_vende_primero_sin_candado():
    user = make_user(locked=100, unlocked=30)
    plan = plan_sale(user, 50)
    assert plan["from_unlocked"] == 30
    assert plan["from_locked"] == 20


def test_plan_sale_vender_100_locked_de_una_vez():
    user = make_user(locked=100, unlocked=0)
    plan = plan_sale(user, 100)
    assert plan["from_locked"] == 100
    assert plan["from_unlocked"] == 0


def test_plan_sale_sin_saldo():
    user = make_user(locked=10, unlocked=0)
    with pytest.raises(ValueError):
        plan_sale(user, 50)


def test_split_tick_backfill_viejo():
    # Usuario viejo solo con los campos viejos: todo pasa a locked.
    assert split_tick({"tick_balance": 70}) == (70, 0)
    assert split_tick({"tick_balance": 70, "tick_bought": 20,
                       "tick_earned": 50}) == (50, 20)


def test_plan_window_sale_sobre_locked():
    user = make_user(locked=600, unlocked=50)
    with pytest.raises(ValueError, match="Mínimo"):
        plan_window_sale(user, 9)
    plan = plan_window_sale(user, 100)
    assert plan["from_earned_window"] == 100
    assert plan["window_remaining_after"] == 400
    with pytest.raises(ValueError):
        plan_window_sale(user, 501)


# ── Con Mongo en memoria: ventas ────────────────────────────────────────────

def test_apply_sale_100_locked_de_una_vez(db):
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    res = run(apply_sale(db, "0xabc", 100, 800))  # 100 $TICK = 800 centavos
    assert res["from_locked"] == 100
    assert res["from_unlocked"] == 0
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_balance"] == 0
    assert user["tick_locked"] == 0
    assert user["usdt_balance"] == 800  # centavos enteros


def test_apply_sale_minimo_20(db):
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    with pytest.raises(ValueError, match="Mínimo"):
        run(apply_sale(db, "0xabc", 19, 152))


def test_apply_sale_orden_unlocked_primero(db):
    run(db.users.insert_one(make_user(locked=100, unlocked=30)))
    res = run(apply_sale(db, "0xabc", 50, 400))  # 50 $TICK = 400 centavos
    assert res["from_unlocked"] == 30
    assert res["from_locked"] == 20
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 80
    assert user["tick_unlocked"] == 0


def test_apply_window_sale(db):
    run(db.users.insert_one(make_user(locked=600, unlocked=50)))
    res = run(apply_window_sale(db, "0xabc", 100, 800))
    assert res["from_earned_window"] == 100
    assert res["window_remaining_after"] == 400
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 500
    assert user["tick_unlocked"] == 50  # La ventana no toca el sin candado
    assert user["tick_window_used"] == 100
    with pytest.raises(ValueError):
        run(apply_window_sale(db, "0xabc", 500, 4000))


def test_charge_tick_gasta_primero_locked(db):
    run(db.users.insert_one(make_user(locked=5, unlocked=100)))
    charged = run(charge_tick(db, "0xabc", 10))
    assert charged == {"from_locked": 5, "from_unlocked": 5}
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 0
    assert user["tick_unlocked"] == 95
    assert user["tick_balance"] == 95
    # Sin saldo: None.
    assert run(charge_tick(db, "0xabc", 1000)) is None


def test_refund_tick_devuelve_a_los_mismos_cubos(db):
    run(db.users.insert_one(make_user(locked=0, unlocked=0)))
    run(refund_tick(db, "0xabc", 7, 3))
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 7
    assert user["tick_unlocked"] == 3
    assert user["tick_balance"] == 10


# ── Con Mongo en memoria: farmeo diario ─────────────────────────────────────

def test_farm_win_tope_basica(db):
    run(db.users.insert_one(make_user(locked=0, unlocked=0)))
    # Tope 5: 5 créditos seguidos dan 1; el 6º ya no.
    for i in range(5):
        credited, earned = run(try_credit_farm_win(db, "0xabc", 5))
        assert credited is True, f"victoria {i + 1} debería acreditar"
        assert earned == i + 1
    credited, earned = run(try_credit_farm_win(db, "0xabc", 5))
    assert credited is False
    assert earned == 5
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 5
    assert user["farm_locked_today"] == 5


def test_farm_win_nuevo_dia_reinicia(db):
    run(db.users.insert_one(make_user(
        locked=5, unlocked=0, farm_date="2026-11-27", farm_locked_today=5)))
    credited, earned = run(
        try_credit_farm_win(db, "0xabc", 5, today="2026-11-28"))
    assert credited is True
    assert earned == 1
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["farm_date"] == "2026-11-28"
    assert user["farm_locked_today"] == 1
    assert user["tick_locked"] == 6


def test_farm_win_tope_cero_no_acredita(db):
    run(db.users.insert_one(make_user(locked=0, unlocked=0)))
    credited, earned = run(try_credit_farm_win(db, "0xabc", 0))
    assert credited is False
    assert earned == 0


# ── Con Mongo en memoria: tesorería ─────────────────────────────────────────

def test_treasury_record_y_status(db):
    assert run(record(db, 5000, "tick_buy", "0xabc")) == 5000  # centavos
    assert run(record(db, -1000, "tick_sell", "0xabc")) == 4000
    status = run(get_status(db))
    assert status["usdt_balance"] == 40.0
    assert status["health"] == "low"  # 40 <= 100
    assert status["funding_target_usdt"] == 8000
    assert status["monthly_in_usdt"] == 50.0
    assert status["monthly_out_usdt"] == 10.0
    assert run(record(db, 10000, "tick_buy", "0xabc")) == 14000
    assert run(get_status(db))["health"] == "ok"


def test_treasury_circulating(db):
    run(db.users.insert_one(make_user("0xaaa", locked=100, unlocked=30)))
    run(db.users.insert_one(make_user("0xbbb", locked=5, unlocked=0)))
    status = run(get_status(db))
    assert status["tick_locked_circulating"] == 105
    assert status["tick_unlocked_circulating"] == 30
    assert status["health"] == "critical"  # Saldo 0


# ── Con Mongo en memoria: misiones (solo XP) ────────────────────────────────

def _seed_battle_wins(db, wallet, n):
    now = datetime.utcnow()
    for _ in range(n):
        run(db.battles.insert_one({
            "player_wallet": wallet,
            "gladiator_id": "g1",
            "result": {"winner": "p1"},
            "timestamp": now,
        }))


def test_mission_claim_battles_da_xp_no_tick(db_with_indexes):
    from routers import missions as missions_router
    import routers.missions as m
    m.get_db = lambda: db_with_indexes
    run(db_with_indexes.users.insert_one(make_user(locked=50, unlocked=10)))
    run(db_with_indexes.gladiators.insert_one({
        "token_id": "g1", "owner_wallet": "0xabc", "race": "Orco",
        "lineage": "BTC", "rarity": "Cobre", "level": 1, "xp": 0,
        "rebirths": 0, "is_burned": False, "is_listed": False,
        "created_at": datetime.utcnow(), "updated_at": datetime.utcnow(),
    }))
    _seed_battle_wins(db_with_indexes, "0xabc", 3)
    res = run(missions_router.claim_mission(
        missions_router.ClaimRequest(mission_id="battles"), wallet="0xabc"))
    assert res["xp_awarded"] == 120
    assert res["tick_awarded"] == 0
    assert res["gladiator_level"] == 2  # 120 XP: Nv1->2 (80), sobran 40
    assert res["gladiator_xp"] == 40
    user = run(db_with_indexes.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 50  # El reclamo NO toca el $TICK
    assert user["tick_unlocked"] == 10
    # Doble reclamo el mismo día: 409.
    with pytest.raises(Exception) as exc:
        run(missions_router.claim_mission(
            missions_router.ClaimRequest(mission_id="battles"), wallet="0xabc"))
    assert exc.value.status_code == 409


def test_mission_claim_boxes_verificada(db_with_indexes):
    from routers import missions as missions_router
    import routers.missions as m
    m.get_db = lambda: db_with_indexes
    run(db_with_indexes.users.insert_one(make_user()))
    run(db_with_indexes.gladiators.insert_one({
        "token_id": "g1", "owner_wallet": "0xabc", "race": "Orco",
        "lineage": "BTC", "rarity": "Cobre", "level": 1, "xp": 0,
        "rebirths": 0, "is_burned": False, "is_listed": False,
        "created_at": datetime.utcnow(), "updated_at": datetime.utcnow(),
    }))
    run(db_with_indexes.box_purchases.insert_one({
        "wallet_address": "0xabc", "box_id": "basica",
        "date": datetime.utcnow().date().isoformat(),
        "price_tick": 40, "gladiator_ids": ["g1"],
        "created_at": datetime.utcnow(),
    }))
    res = run(missions_router.claim_mission(
        missions_router.ClaimRequest(mission_id="boxes"), wallet="0xabc"))
    assert res["xp_awarded"] == 40
    assert res["tick_awarded"] == 0


def test_mission_claim_sin_completar_400(db_with_indexes):
    from routers import missions as missions_router
    import routers.missions as m
    m.get_db = lambda: db_with_indexes
    run(db_with_indexes.users.insert_one(make_user()))
    run(db_with_indexes.gladiators.insert_one({
        "token_id": "g1", "owner_wallet": "0xabc", "race": "Orco",
        "lineage": "BTC", "rarity": "Cobre", "level": 1, "xp": 0,
        "rebirths": 0, "is_burned": False, "is_listed": False,
        "created_at": datetime.utcnow(), "updated_at": datetime.utcnow(),
    }))
    with pytest.raises(Exception) as exc:
        run(missions_router.claim_mission(
            missions_router.ClaimRequest(mission_id="boxes"), wallet="0xabc"))
    assert exc.value.status_code == 400


def test_mission_claim_gladiador_ajeno_400(db_with_indexes):
    from routers import missions as missions_router
    import routers.missions as m
    m.get_db = lambda: db_with_indexes
    run(db_with_indexes.users.insert_one(make_user()))
    run(db_with_indexes.gladiators.insert_one({
        "token_id": "g1", "owner_wallet": "0xabc", "race": "Orco",
        "lineage": "BTC", "rarity": "Cobre", "level": 1, "xp": 0,
        "rebirths": 0, "is_burned": False, "is_listed": False,
        "created_at": datetime.utcnow(), "updated_at": datetime.utcnow(),
    }))
    _seed_battle_wins(db_with_indexes, "0xabc", 3)
    with pytest.raises(Exception) as exc:
        run(missions_router.claim_mission(
            missions_router.ClaimRequest(
                mission_id="battles", gladiator_id="g-ajeno"),
            wallet="0xabc"))
    assert exc.value.status_code == 400


def test_mission_status_sin_tick(db_with_indexes):
    from routers import missions as missions_router
    import routers.missions as m
    m.get_db = lambda: db_with_indexes
    run(db_with_indexes.users.insert_one(make_user()))
    status = run(missions_router.mission_status(wallet="0xabc"))
    by_id = {x["mission_id"]: x for x in status["missions"]}
    assert by_id["battles"]["reward_xp"] == 120
    assert by_id["forge"]["reward_xp"] == 80
    assert by_id["boxes"]["reward_xp"] == 40
    assert all(x["reward_tick"] == 0 for x in status["missions"])
    assert all(x["verified"] is True for x in status["missions"])


# ── Con Mongo en memoria: compra de cajas ───────────────────────────────────

def test_buy_box_ballen_plus(db):
    from routers import boxes as boxes_router
    import routers.boxes as b
    b.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=2000, unlocked=0)))
    res = run(boxes_router.buy_box(
        boxes_router.BoxBuyRequest(box_id="ballena_plus"), wallet="0xabc"))
    assert res["success"] is True
    assert len(res["gladiators"]) == 34  # 32 + 2 legendarios garantizados
    garantizados = res["gladiators"][-2:]
    assert all(g["rarity"] == "Legendario" for g in garantizados)
    assert all(g["lineage"] in ("BTC", "ETH") for g in garantizados)
    assert res["free_recruits_granted"] is True
    assert res["tick_spent"] == {"from_locked": 1000, "from_unlocked": 0}
    assert res["tick_locked_after"] == 1000
    assert res["best_box_tier"] == "ballena_plus"
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["free_recruits_claimed"] is True
    assert user["best_box_tier"] == "ballena_plus"
    assert run(db.gladiators.count_documents(
        {"owner_wallet": "0xabc"})) == 34
    assert run(db.box_purchases.count_documents(
        {"wallet_address": "0xabc"})) == 1


def test_buy_box_basica_sin_reclutas(db):
    from routers import boxes as boxes_router
    import routers.boxes as b
    b.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    res = run(boxes_router.buy_box(
        boxes_router.BoxBuyRequest(box_id="basica"), wallet="0xabc"))
    assert len(res["gladiators"]) == 1
    assert res["free_recruits_granted"] is False
    assert res["best_box_tier"] == "basica"
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["free_recruits_claimed"] is False


def test_buy_box_sin_saldo_400(db):
    from routers import boxes as boxes_router
    import routers.boxes as b
    b.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=10, unlocked=0)))
    with pytest.raises(Exception) as exc:
        run(boxes_router.buy_box(
            boxes_router.BoxBuyRequest(box_id="escuadron"), wallet="0xabc"))
    assert exc.value.status_code == 400
    assert run(db.gladiators.count_documents({})) == 0


def test_buy_box_mejor_caja_solo_sube(db):
    from routers import boxes as boxes_router
    import routers.boxes as b
    b.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=5000, unlocked=0,
                                      best_box_tier="ballena")))
    res = run(boxes_router.buy_box(
        boxes_router.BoxBuyRequest(box_id="escuadron"), wallet="0xabc"))
    assert res["best_box_tier"] == "ballena"  # No baja por comprar menor


# ── Con Mongo en memoria: duelo por escuadrón ───────────────────────────────

def _seed_gladiator(db, token_id, level=10, xp=0):
    run(db.gladiators.insert_one({
        "token_id": token_id, "owner_wallet": "0xabc", "race": "Orco",
        "lineage": "BTC", "rarity": "Bronce", "level": level, "xp": xp,
        "rebirths": 0, "is_burned": False, "is_listed": False,
        "created_at": datetime.utcnow(), "updated_at": datetime.utcnow(),
    }))


def test_duelo_escuadron_mejor_de_3(db):
    import services.duel_service as d
    import services.coliseum_service as c
    d.get_db = lambda: db
    c.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    for i in range(3):
        _seed_gladiator(db, f"g{i + 1}", level=10)
    duel = run(d.start_duel("0xabc", paid=True,
                            gladiator_ids=["g1", "g2", "g3"]))
    assert duel["paid"] is True
    assert duel["squad"]["player_ids"] == ["g1", "g2", "g3"]
    assert duel["squad"]["bout_index"] == 0
    assert duel["squad"]["player_bouts_won"] == 0
    # La entrada se cobró al crear.
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 90
    # Jugar hasta terminar (máx. 3 bouts × 25 rondas + margen).
    state = duel
    for _ in range(100):
        if state["status"] == "finished":
            break
        state = run(d.act_duel("0xabc", duel["duel_id"], "attack"))
    assert state["status"] == "finished", "el duelo no terminó en 100 actos"
    squad = state["squad"]
    assert squad["bout_index"] <= 2
    assert len([b for b in squad["bouts"] if b["result"]]) >= 2
    assert state["winner"] in ("p1", "p2", "draw")
    # El ganador del escuadrón tiene 2 bouts, o es empate 1-1-1.
    if state["winner"] == "p1":
        assert squad["player_bouts_won"] == 2
    elif state["winner"] == "p2":
        assert squad["rival_bouts_won"] == 2
    else:
        assert squad["player_bouts_won"] == 1
        assert squad["rival_bouts_won"] == 1
    # Recompensas: premio sin candado o devolución; SIN XP.
    rewards = state["rewards"]
    assert rewards["xp_gained"] == 0
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    if state["winner"] == "p1":
        assert rewards["tick_reward"] == 18
        assert user["tick_unlocked"] == 18
        assert user["tick_locked"] == 90
    elif state["winner"] == "draw":
        assert rewards["tick_reward"] == 10
        assert rewards["entry_refunded"] == 10
        assert user["tick_locked"] == 100  # Entrada devuelta
    else:
        assert rewards["tick_reward"] == 0
        assert user["tick_locked"] == 90
    # Ningún gladiador ganó XP en un duelo con entrada.
    for i in range(3):
        g = run(db.gladiators.find_one({"token_id": f"g{i + 1}"}))
        assert g["xp"] == 0


def test_duelo_escuadron_rechaza_nivel_bajo(db):
    import services.duel_service as d
    d.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    _seed_gladiator(db, "g1", level=10)
    _seed_gladiator(db, "g2", level=9)  # Nivel bajo
    _seed_gladiator(db, "g3", level=10)
    with pytest.raises(ValueError, match="nivel 10"):
        run(d.start_duel("0xabc", paid=True,
                         gladiator_ids=["g1", "g2", "g3"]))


def test_duelo_practica_sigue_1v1(db):
    import services.duel_service as d
    d.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    _seed_gladiator(db, "g1", level=5)
    duel = run(d.start_duel("0xabc", gladiator_id="g1", paid=False))
    assert duel["paid"] is False
    assert duel.get("squad") is None
    assert duel["gladiator_id"] == "g1"


def _force_rival(monkeypatch, module, vida, atq):
    """Parchea generate_opponent en el módulo del duelo para
    devolver un rival con vida/ataque fijos (para forzar victoria
    o derrota sin depender del sorteo del oponente calibrado)."""
    from models.gladiator import Gladiator
    def fake(g, g_stats, oracle_mults):
        rival = Gladiator(
            token_id="npc-test", owner_wallet="system",
            race="Humano", lineage="ADA", rarity="Cobre", level=1)
        stats = rival.compute_stats(oracle_mults)
        stats["vida"] = vida
        stats["atq_fisico"] = atq
        return rival, stats
    monkeypatch.setattr(module, "generate_opponent", fake)


def _play_practice_to_end(db, duel_id):
    """Juega un duelo de práctica hasta terminar (acción attack)."""
    import services.duel_service as d
    d.get_db = lambda: db
    state = None
    for _ in range(100):
        state = run(d.act_duel("0xabc", duel_id, "attack"))
        if state["status"] == "finished":
            break
    assert state["status"] == "finished", \
        "la práctica no terminó en 100 actos"
    return state


def test_duelo_practica_victoria_farmea_1_locked(db, monkeypatch):
    # Corrección 2026-11-28: la práctica es la forma táctica del
    # duelo 1v1 gratis; la victoria paga 1 $TICK con candado igual
    # que la automática, dentro del mismo tope diario.
    import services.duel_service as d
    d.get_db = lambda: db
    _force_rival(monkeypatch, d, vida=10, atq=1)
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    _seed_gladiator(db, "g1", level=5)
    duel = run(d.start_duel("0xabc", gladiator_id="g1", paid=False))
    state = _play_practice_to_end(db, duel["duel_id"])
    assert state["winner"] == "p1"
    assert state["rewards"]["tick_reward"] == 1
    assert state["rewards"]["tick_locked_earned"] == 1
    assert state["rewards"]["xp_gained"] > 0
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 101
    assert user["tick_unlocked"] == 0
    assert user["farm_locked_today"] == 1


def test_duelo_practica_tope_compartido_con_automatica(db, monkeypatch):
    # El tope diario es COMPARTIDO entre automática y práctica:
    # si las 5 victorias de Básica ya se farmearon (aquí con la
    # misma función que usa la automática), la victoria en práctica
    # da 0 $TICK.
    import services.duel_service as d
    from services.tick_service import try_credit_farm_win
    d.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    _seed_gladiator(db, "g1", level=5)
    for _ in range(5):
        credited, _ = run(try_credit_farm_win(db, "0xabc", 5))
        assert credited is True
    _force_rival(monkeypatch, d, vida=10, atq=1)
    duel = run(d.start_duel("0xabc", gladiator_id="g1", paid=False))
    state = _play_practice_to_end(db, duel["duel_id"])
    assert state["winner"] == "p1"
    assert state["rewards"]["tick_reward"] == 0
    assert state["rewards"]["tick_locked_earned"] == 0
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 105  # 100 + 5 del tope, sin más
    assert user["farm_locked_today"] == 5


def test_duelo_practica_derrota_sin_tick(db, monkeypatch):
    # Derrota en práctica: 0 $TICK, pero sí XP (la práctica da XP).
    import services.duel_service as d
    d.get_db = lambda: db
    _force_rival(monkeypatch, d, vida=100000, atq=10000)
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    _seed_gladiator(db, "g1", level=5)
    duel = run(d.start_duel("0xabc", gladiator_id="g1", paid=False))
    state = _play_practice_to_end(db, duel["duel_id"])
    assert state["winner"] == "p2"
    assert state["rewards"]["tick_reward"] == 0
    assert state["rewards"]["tick_locked_earned"] == 0
    assert state["rewards"]["xp_gained"] > 0
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 100


def test_duelo_practica_empate_sin_tick(db):
    # Empate en práctica: 0 $TICK. Se prueba directo sobre
    # _apply_duel_rewards con un duelo terminado en empate (el
    # empate por rondas depende del sorteo y no se puede forzar
    # por el flujo completo de forma determinista).
    import services.duel_service as d
    d.get_db = lambda: db
    run(db.users.insert_one(make_user(locked=100, unlocked=0)))
    _seed_gladiator(db, "g1", level=5)
    duel = {
        "duel_id": "empate-test",
        "player_wallet": "0xabc",
        "gladiator_id": "g1",
        "winner": "draw",
        "paid": False,
        "entry_tick": 0,
        "entry_from_locked": 0,
        "entry_from_unlocked": 0,
        "opponent": {"race": "Humano", "lineage": "ADA",
                     "rarity": "Cobre", "level": 1},
        "log": [],
        "squad": None,
    }
    rewards = run(d._apply_duel_rewards(db, duel))
    assert rewards["tick_reward"] == 0
    assert rewards["tick_locked_earned"] == 0
    user = run(db.users.find_one({"wallet_address": "0xabc"}))
    assert user["tick_locked"] == 100
