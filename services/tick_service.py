"""Separación $TICK con candado vs sin candado + límites de venta.

Decisiones del usuario (economía v2, 2026-11-28 — modelo
modelo-numeros-tick-v2.md, aprobado por Yordi; sustituyen a las
de 2026-11-26/27 sobre comprado/ganado):
- $TICK CON CANDADO (`tick_locked`): lo regala la plataforma en
  batallas automáticas gratis (1 por victoria, con tope diario por
  tier de caja) y en el bonus del pack Recluta. Para retirarlo:
  mínimo 20 $TICK por venta, SIN tope diario de retiro (lo que
  farmeen al día es su tope).
- $TICK SIN CANDADO (`tick_unlocked`): comprado con USDT o ganado
  en batallas por $TICK (duelo con entrada, coliseo). Es el $TICK
  que perdió otro jugador: se vende libre, sin límite.
- Dentro del juego los dos se gastan igual (cajas, forja,
  entradas): `charge_tick` gasta primero el de candado y luego el
  libre (misma regla que antes, con los nombres nuevos).
- Las tasas (1 USDT = 10 $TICK; 10 $TICK = 0.80 USDT) no cambian.
- La ventana mensual de 500 sigue siendo un PROCESO APARTE: vende
  solo $TICK con candado, solo con POST /api/market/tick/sell-window
  (apply_window_sale), nunca automáticamente en la venta normal.

Modelo (colección users, backfill perezoso):
- `tick_locked` / `tick_unlocked`: los dos cubos. Su suma es
  `tick_balance` (que se mantiene como total para no romper nada).
- Alias viejos `tick_earned` (= locked) y `tick_bought`
  (= unlocked): se mantienen SINCRONIZADOS en cada escritura, para
  que cualquier lector viejo siga viendo los valores correctos.
- `tick_window_month` (YYYY-MM) + `tick_window_used`: cuánto
  $TICK con candado se vendió por ventana este mes.
- Usuarios viejos sin estos campos: todo su saldo pasa a CON
  CANDADO (decisión 2026-11-28 17:42: el saldo actual es con
  candado; Yordi es el único usuario hoy).

Venta normal: mínimo 20 $TICK; se vende primero el sin candado
(libre) y luego el con candado. Todo el débito se actualiza en UNA
operación atómica (update_one condicional con reintento si otra
operación concurrente cambió el saldo: el filtro revalida saldo y
cubos leídos).

Farmeo diario (ver services/economy_v2.py para los topes por
tier): `try_credit_farm_win` acredita 1 $TICK con candado por
victoria solo si queda tope hoy. El contador es `farm_date`
(YYYY-MM-DD) + `farm_locked_today`; el incremento es atómico con
chequeo de tope en la misma operación condicional (con reintento),
mismo patrón que el resto de este módulo.
"""

from datetime import datetime

from config import settings
from services.money import ensure_usdt_cents

MONTHLY_WINDOW = settings.TICK_EARNED_MONTHLY_WINDOW  # 500/mes
MIN_SALE = settings.TICK_MIN_SALE                     # 20 $TICK
MIN_WINDOW_SALE = settings.TICK_WINDOW_MIN_SALE       # 10 $TICK

MAX_RETRIES = 5


def today_str(now: datetime = None) -> str:
    return (now or datetime.utcnow()).date().isoformat()


def month_str(now: datetime = None) -> str:
    return (now or datetime.utcnow()).strftime("%Y-%m")


def split_tick(user: dict) -> tuple:
    """(con_candado, sin_candado) con backfill perezoso.

    Lee primero los campos nuevos (`tick_locked` /
    `tick_unlocked`); si faltan, usa los alias viejos
    (`tick_earned` / `tick_bought`); si faltan los dos, todo el
    saldo es con candado (decisión 2026-11-28).
    """
    balance = int(user.get("tick_balance", 0))
    locked = user.get("tick_locked")
    unlocked = user.get("tick_unlocked")
    if locked is None:
        locked = user.get("tick_earned")
    if unlocked is None:
        unlocked = user.get("tick_bought")
    if locked is None and unlocked is None:
        return balance, 0
    if locked is None:
        locked = balance - int(unlocked)
    if unlocked is None:
        unlocked = balance - int(locked)
    return int(locked), int(unlocked)


def window_counters(user: dict, month: str = None) -> int:
    """$TICK con candado vendido por ventana este mes.

    El contador se reinicia por mes: si el mes guardado no es el
    actual, vale 0 (sin escribir en la BD: el reinicio se
    materializa en la próxima venta con ventana).
    """
    month = month or month_str()
    return (
        int(user.get("tick_window_used", 0))
        if user.get("tick_window_month") == month else 0
    )


def limits_remaining(user: dict, month: str = None) -> dict:
    """Límites que le quedan al usuario este mes (solo la ventana;
    la venta normal ya no tiene tope diario desde 2026-11-28)."""
    window_used = window_counters(user, month)
    return {
        "window_remaining": max(0, MONTHLY_WINDOW - window_used),
    }


def max_sellable(user: dict) -> int:
    """Máximo $TICK vendible en la venta normal: todo el saldo
    (sin candado libre + con candado sin tope diario, solo mínimo
    de 20 por venta), MENOS el $TICK beta del pack Recluta
    (tick_beta_locked: el regalo beta no se puede vender hasta
    que la cuenta tenga un depósito — arreglo auditoría run-2,
    HIGH pack-recluta-sybil)."""
    locked, unlocked = split_tick(user)
    sellable_locked = max(0, locked - beta_locked(user))
    return sellable_locked + unlocked


def beta_locked(user: dict) -> int:
    """$TICK con candado del pack Recluta beta que NO se puede
    vender (regalo de bienvenida, no depósito). Se gasta igual
    que el resto dentro del juego (cajas, forja, entradas); solo
    el retiro a USDT lo excluye. Un depósito futuro lo pone a 0."""
    return max(0, int(user.get("tick_beta_locked", 0) or 0))


def plan_sale(user: dict, amount: int) -> dict:
    """Desglose de una venta normal: cuánto sale de sin candado
    (libre, primero) y cuánto de con candado.

    Lanza ValueError con un mensaje para el usuario si el monto es
    menor que el mínimo de 20 $TICK o si no alcanza el saldo.
    """
    if amount < MIN_SALE:
        raise ValueError(
            f"Mínimo para vender: {MIN_SALE} $TICK"
        )
    locked, unlocked = split_tick(user)
    # El $TICK beta del pack Recluta no se vende (ver max_sellable).
    sellable = unlocked + max(0, locked - beta_locked(user))
    if amount > sellable:
        if beta_locked(user) > 0 and amount <= locked + unlocked:
            raise ValueError(
                f"Solo puedes vender {sellable} $TICK: "
                f"{beta_locked(user)} $TICK son del pack Recluta beta "
                f"y no se pueden vender hasta que hagas un depósito"
            )
        raise ValueError(
            f"Saldo $TICK insuficiente: tienes {sellable} vendibles y "
            f"quieres vender {amount}"
        )
    balance = locked + unlocked
    from_unlocked = min(amount, unlocked)
    from_locked = amount - from_unlocked
    return {
        "from_unlocked": from_unlocked,
        "from_locked": from_locked,
        "max_sellable": balance,
    }


def plan_window_sale(user: dict, amount: int,
                     month: str = None) -> dict:
    """Desglose de una venta con ventana mensual: vende SOLO $TICK
    CON CANDADO, contra lo que queda de ventana (500/mes). El sin
    candado NO se vende aquí (se vende libre por la venta normal).

    Lanza ValueError si el monto es menor que el mínimo de 10, si
    no hay suficiente con candado o si supera la ventana restante.
    """
    month = month or month_str()
    if amount < MIN_WINDOW_SALE:
        raise ValueError(
            f"Mínimo para vender con la ventana: {MIN_WINDOW_SALE} $TICK"
        )
    locked, _unlocked = split_tick(user)
    lim = limits_remaining(user, month=month)
    # La ventana también excluye el $TICK beta del pack Recluta.
    sellable_locked = max(0, locked - beta_locked(user))
    if amount > sellable_locked:
        if beta_locked(user) > 0 and amount <= locked:
            raise ValueError(
                f"Solo puedes vender {sellable_locked} $TICK con "
                f"candado con la ventana: {beta_locked(user)} $TICK "
                f"son del pack Recluta beta y no se pueden vender "
                f"hasta que hagas un depósito"
            )
        raise ValueError(
            f"No tienes suficiente $TICK con candado: tienes "
            f"{sellable_locked} vendibles "
            f"y quieres vender {amount} con la ventana mensual"
        )
    if amount > lim["window_remaining"]:
        raise ValueError(
            f"Solo te quedan {lim['window_remaining']} $TICK de la "
            f"ventana mensual de {MONTHLY_WINDOW} y quieres vender "
            f"{amount}"
        )
    return {
        "from_earned_window": amount,
        "window_remaining_after": lim["window_remaining"] - amount,
    }


async def ensure_tick_split(db, wallet: str, user: dict = None) -> dict:
    """Backfill de los campos de separación para usuarios viejos.

    Una sola actualización atómica con pipeline: rellena lo que
    falta con los valores actuales del documento (con candado =
    saldo − sin candado; sin candado = alias viejo tick_bought o 0).
    Si los campos ya existen, no escribe nada. Devuelve el
    documento actualizado (o el que se pasó, si ya estaba completo).
    El filtro ($exists) hace que dos normalizaciones simultáneas no
    se pisen: solo la primera escribe. El documento devuelto excluye
    _id y nonce (igual que /me): nunca se filtra el nonce.
    """
    if user is None:
        user = await db.users.find_one({"wallet_address": wallet},
                                       {"_id": 0, "nonce": 0})
        if not user:
            return None
    if user.get("tick_locked") is not None and user.get("tick_unlocked") is not None \
            and user.get("tick_beta_locked") is not None:
        return user
    # Dos etapas: la primera calcula los cubos nuevos; la segunda
    # sincroniza los alias viejos con esos valores ya calculados
    # (dentro de una misma etapa $set, las referencias leen el
    # documento original, no lo que se acaba de fijar).
    await db.users.update_one(
        {"wallet_address": wallet,
         "$or": [{"tick_locked": {"$exists": False}},
                 {"tick_unlocked": {"$exists": False}},
                 {"tick_beta_locked": {"$exists": False}}]},
        [{"$set": {
            "tick_unlocked": {"$ifNull": ["$tick_unlocked",
                                          {"$ifNull": ["$tick_bought", 0]}]},
            "tick_locked": {"$ifNull": ["$tick_locked",
                                        {"$subtract": [
                                            "$tick_balance",
                                            {"$ifNull": ["$tick_unlocked",
                                                          {"$ifNull": ["$tick_bought", 0]}]}]}]},
            "tick_beta_locked": {"$ifNull": ["$tick_beta_locked", 0]},
            "tick_window_month": {"$ifNull": ["$tick_window_month", None]},
            "tick_window_used": {"$ifNull": ["$tick_window_used", 0]},
            "farm_date": {"$ifNull": ["$farm_date", None]},
            "farm_locked_today": {"$ifNull": ["$farm_locked_today", 0]},
            "best_box_tier": {"$ifNull": ["$best_box_tier", None]},
            "free_recruits_claimed": {"$ifNull": ["$free_recruits_claimed", False]},
        }},
         {"$set": {
            "tick_bought": "$tick_unlocked",
            "tick_earned": "$tick_locked",
         }}],
    )
    return await db.users.find_one({"wallet_address": wallet},
                                   {"_id": 0, "nonce": 0})


async def apply_sale(db, wallet: str, amount: int,
                     usdt_received_cents: int) -> dict:
    """Vende `amount` $TICK por `usdt_received_cents` CENTAVOS de
    USDT (arreglo auditoría 3B: el saldo interno es entero; el
    llamador convierte de $TICK a centavos con tick_to_usdt_cents,
    1 $TICK = 8 centavos exactos).

    Mínimo 20 $TICK por venta, sin tope diario (decisión
    2026-11-28): primero el sin candado y luego el con candado.
    El débito (saldo, cubos, USDT) se actualiza en UNA operación
    atómica: el filtro revalida el saldo y los cubos leídos, así
    que si otra operación concurrente cambió el saldo, la
    actualización no aplica y se reintenta con valores frescos
    (hasta 5 veces). La ventana mensual NO se toca aquí (proceso
    aparte: apply_window_sale). Devuelve el desglose de la venta
    y el saldo resultante. Lanza ValueError si no hay saldo o si
    el monto no cumple el mínimo.
    """
    for _ in range(MAX_RETRIES):
        user = await db.users.find_one({"wallet_address": wallet})
        if not user:
            raise ValueError("Usuario no encontrado")
        if (user.get("tick_locked") is None
                or user.get("tick_unlocked") is None
                or user.get("tick_beta_locked") is None):
            user = await ensure_tick_split(db, wallet, user)
        user = await ensure_usdt_cents(db, wallet, user)
        balance = int(user.get("tick_balance", 0))
        if balance < amount:
            raise ValueError("Saldo $TICK insuficiente")
        plan = plan_sale(user, amount)
        locked, unlocked = split_tick(user)
        window_after = limits_remaining(user)["window_remaining"]
        res = await db.users.update_one(
            {
                "wallet_address": wallet,
                "tick_balance": balance,
                "tick_locked": locked,
                "tick_unlocked": unlocked,
                # Arreglo auditoría run-2, HIGH ensure-usdt-cents:
                # el filtro también revalida el saldo USDT en
                # centavos y el $TICK beta; si otra operación movió
                # el USDT o el beta, no se aplica y se reintenta.
                "usdt_balance": user.get("usdt_balance"),
                "tick_beta_locked": user.get("tick_beta_locked", 0),
            },
            {
                "$inc": {
                    "tick_balance": -amount,
                    "tick_locked": -plan["from_locked"],
                    "tick_unlocked": -plan["from_unlocked"],
                    "tick_earned": -plan["from_locked"],
                    "tick_bought": -plan["from_unlocked"],
                    "usdt_balance": int(usdt_received_cents),
                },
            },
        )
        if res.modified_count == 1:
            return {
                **plan,
                "window_remaining_after": window_after,
                "tick_balance_after": balance - amount,
                "tick_locked_after": locked - plan["from_locked"],
                "tick_unlocked_after": unlocked - plan["from_unlocked"],
                "tick_bought_after": unlocked - plan["from_unlocked"],
                "tick_earned_after": locked - plan["from_locked"],
            }
        # Otra operación concurrente cambió el saldo: reintentar
        # con valores frescos.
    raise ValueError("No se pudo completar la venta, reintenta")


async def apply_window_sale(db, wallet: str, amount: int,
                            usdt_received_cents: int) -> dict:
    """Vende `amount` $TICK CON CANDADO por `usdt_received_cents`
    CENTAVOS de USDT usando la ventana mensual (proceso aparte,
    decisión 2026-11-27). El sin candado NO se vende aquí.

    El débito (saldo, con candado, USDT) y el contador de la
    ventana se actualizan en UNA operación atómica con el mismo
    reintento optimista que apply_sale. Devuelve el desglose de la
    venta y el saldo resultante. Lanza ValueError si no hay
    suficiente con candado, si la ventana restante no alcanza o si
    el monto no cumple el mínimo de 10.
    """
    for _ in range(MAX_RETRIES):
        user = await db.users.find_one({"wallet_address": wallet})
        if not user:
            raise ValueError("Usuario no encontrado")
        if (user.get("tick_locked") is None
                or user.get("tick_unlocked") is None
                or user.get("tick_beta_locked") is None):
            user = await ensure_tick_split(db, wallet, user)
        user = await ensure_usdt_cents(db, wallet, user)
        month = month_str()
        plan = plan_window_sale(user, amount, month)
        window_used = window_counters(user, month=month)
        locked, unlocked = split_tick(user)
        balance = int(user.get("tick_balance", 0))
        res = await db.users.update_one(
            {
                "wallet_address": wallet,
                "tick_balance": balance,
                "tick_locked": locked,
                "tick_unlocked": unlocked,
                "tick_window_month": user.get("tick_window_month"),
                "tick_window_used": user.get("tick_window_used", 0),
                # Ver apply_sale: el USDT y el beta también se
                # revalidan en el filtro.
                "usdt_balance": user.get("usdt_balance"),
                "tick_beta_locked": user.get("tick_beta_locked", 0),
            },
            {
                "$inc": {
                    "tick_balance": -amount,
                    "tick_locked": -amount,
                    "tick_earned": -amount,
                    "usdt_balance": int(usdt_received_cents),
                },
                "$set": {
                    "tick_window_month": month,
                    "tick_window_used": window_used + amount,
                },
            },
        )
        if res.modified_count == 1:
            return {
                **plan,
                "tick_balance_after": balance - amount,
                "tick_locked_after": locked - amount,
                "tick_unlocked_after": unlocked,
                "tick_bought_after": unlocked,
                "tick_earned_after": locked - amount,
            }
        # Otra operación concurrente cambió el saldo o la ventana:
        # reintentar con valores frescos.
    raise ValueError("No se pudo completar la venta con ventana, reintenta")


async def charge_tick(db, wallet: str, cost: int):
    """Cobra `cost` $TICK del saldo total, gastando primero el CON
    CANDADO y luego el SIN CANDADO (misma regla para forja, cajas,
    duelo con entrada y coliseo: una sola implementación, sin
    duplicar la regla).

    Devuelve {"from_locked": int, "from_unlocked": int} si cobró,
    o None si no hay saldo. La actualización es condicional: el
    filtro revalida saldo y cubos leídos, así que dos cobros
    simultáneos no pueden gastar el mismo $TICK dos veces; se
    reintenta hasta 3 veces y luego devuelve None (igual que saldo
    insuficiente, el llamador revierte su operación).
    """
    for _ in range(3):
        user = await db.users.find_one({"wallet_address": wallet})
        if not user:
            return None
        if user.get("tick_locked") is None or user.get("tick_unlocked") is None:
            user = await ensure_tick_split(db, wallet, user)
        balance = int(user.get("tick_balance", 0))
        if balance < cost:
            return None
        locked, unlocked = split_tick(user)
        from_locked = min(cost, locked)
        from_unlocked = cost - from_locked
        res = await db.users.update_one(
            {"wallet_address": wallet,
             "tick_balance": balance,
             "tick_locked": locked,
             "tick_unlocked": unlocked},
            {"$inc": {"tick_balance": -cost,
                      "tick_locked": -from_locked,
                      "tick_unlocked": -from_unlocked,
                      "tick_earned": -from_locked,
                      "tick_bought": -from_unlocked}},
        )
        if res.modified_count == 1:
            return {"from_locked": from_locked, "from_unlocked": from_unlocked}
    return None


async def refund_tick(db, wallet: str, from_locked: int, from_unlocked: int):
    """Devuelve $TICK cobrado antes, a los mismos cubos de los que
    salió (para compensar un cobro cuando la operación posterior
    falla, p. ej. no se pudo crear el duelo o el coliseo se llenó
    entre el cobro y la inscripción). Suma simple: no puede fallar
    por saldo insuficiente."""
    total = int(from_locked) + int(from_unlocked)
    if total <= 0:
        return
    await db.users.update_one(
        {"wallet_address": wallet},
        {"$inc": {"tick_balance": total,
                  "tick_locked": int(from_locked),
                  "tick_unlocked": int(from_unlocked),
                  "tick_earned": int(from_locked),
                  "tick_bought": int(from_unlocked)}},
    )


async def try_credit_farm_win(db, wallet: str, farm_cap_today: int,
                              today: str = None) -> tuple:
    """Acredita 1 $TICK CON CANDADO por una victoria en batalla
    automática, SOLO si queda tope de farmeo hoy.

    Devuelve (acreditado: bool, farmeado_hoy: int). El incremento
    es atómico con chequeo de tope en la misma operación
    condicional (con reintento, mismo patrón que charge_tick):
    si el día guardado no es hoy, el contador se reinicia a 1 en
    esa misma operación; si ya está en el tope, no acredita nada.
    Con tope 0 nunca acredita.
    """
    today = today or today_str()
    if farm_cap_today <= 0:
        return False, 0
    for _ in range(MAX_RETRIES):
        user = await db.users.find_one({"wallet_address": wallet})
        if not user:
            return False, 0
        if user.get("tick_locked") is None or user.get("tick_unlocked") is None:
            user = await ensure_tick_split(db, wallet, user)
        earned = (
            int(user.get("farm_locked_today", 0))
            if user.get("farm_date") == today else 0
        )
        if earned >= farm_cap_today:
            return False, earned
        if user.get("farm_date") != today:
            # Nuevo día: reiniciar el contador a 1 en la misma
            # operación (el filtro revalida que el día siga sin
            # ser hoy: si otro proceso ya lo reinició, no aplica
            # y se reintenta por la vía del $inc).
            res = await db.users.update_one(
                {"wallet_address": wallet,
                 "farm_date": {"$ne": today}},
                {"$set": {"farm_date": today,
                          "farm_locked_today": 1},
                 "$inc": {"tick_balance": 1,
                          "tick_locked": 1,
                          "tick_earned": 1}},
            )
            if res.modified_count == 1:
                return True, 1
            continue
        res = await db.users.update_one(
            {"wallet_address": wallet,
             "farm_date": today,
             "farm_locked_today": earned},
            {"$inc": {"tick_balance": 1,
                      "tick_locked": 1,
                      "tick_earned": 1,
                      "farm_locked_today": 1}},
        )
        if res.modified_count == 1:
            return True, earned + 1
        # Otra operación concurrente cambió el contador: reintentar
        # con valores frescos.
    return False, earned


async def rollback_farm_win(db, wallet: str):
    """Deshace UN crédito de farmeo (se usa si la batalla que lo
    generó falla después de acreditarlo, p. ej. otra batalla
    simultánea se llevó la última energía). Best-effort: si no
    aplica, solo queda en el log."""
    try:
        res = await db.users.update_one(
            {"wallet_address": wallet,
             "farm_locked_today": {"$gte": 1}},
            {"$inc": {"tick_balance": -1,
                      "tick_locked": -1,
                      "tick_earned": -1,
                      "farm_locked_today": -1}},
        )
        return res.modified_count == 1
    except Exception:
        return False
