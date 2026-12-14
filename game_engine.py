import math
import random
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import config
from database import Database
from gigachat_service import GigaChatService

MSK = ZoneInfo("Europe/Moscow")


def msk_day_str(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(ts or time.time(), tz=MSK)
    return dt.strftime("%Y-%m-%d")


def get_rank_info(status: float) -> Tuple[int, str, Optional[int]]:
    """Возвращает (номер_ранга, титул, порог_следующего_ранга_или_None)."""
    cur_num, cur_title = 1, config.RANKS[0][2]
    next_th: Optional[int] = config.RANKS[1][1]
    for idx, (num, th, title) in enumerate(config.RANKS):
        if status >= th:
            cur_num = num
            cur_title = title
            next_th = config.RANKS[idx + 1][1] if idx + 1 < len(config.RANKS) else None
    return cur_num, cur_title, next_th


def mental_zone_info(mental: float) -> Tuple[str, float, float]:
    """Возвращает (название_зоны, бонус_шанса_успеха, множитель_боевой_мощи)."""
    if mental >= 80:
        return "Прайм 🔥", 0.12, 1.12
    if mental >= 40:
        return "База 😐", 0.0, 1.00
    if mental >= 20:
        return "На грани 🫠", -0.08, 0.92
    return "Тильт / Тревожник 😵", -0.15, 0.82


def format_cd(seconds: float) -> str:
    sec = max(0, int(seconds))
    h = sec // 3600
    m = (sec % 3600) // 60
    if h > 0:
        return f"{h}ч {m}м"
    return f"{m}м"


def is_moscow_ready(player: Dict[str, Any]) -> bool:
    return (
        player["status"] >= config.MOSCOW_REQ_STATUS
        and player["cash"] >= config.MOSCOW_REQ_CASH
        and player["vibe"] >= config.MOSCOW_REQ_VIBE
        and player["loan_debt"] <= 0
    )


def get_max_gm_slots(status: float) -> int:
    rank_num, _, _ = get_rank_info(status)
    return 3 if rank_num >= 6 else 2


def get_effective_vibe(player: Dict[str, Any], items: List[Dict[str, Any]]) -> float:
    v = float(player["vibe"])
    if player["companion"] in config.COMPANIONS:
        v += config.COMPANIONS[player["companion"]]["vibe_bonus"]
    if player["car"] in config.CARS:
        v += config.CARS[player["car"]]["vibe_bonus"]
    for it in items:
        if not it["active"]:
            continue
        et = it["effect_type"]
        if et == "vibe_temp":
            v += 8.0
        elif et == "perm_vibe_c":
            v += 3.0
        elif et == "perm_vibe_u":
            v += 6.0
    return max(1.0, v)


def roll_combat_power(
    player: Dict[str, Any], items: List[Dict[str, Any]], consume_buffs: bool = True
) -> Tuple[float, Optional[int]]:
    """Боевая мощь (V3 с убывающей отдачей Вайба). Возвращает (мощь, id_использованного_баффа)."""
    _, _, m_mult = mental_zone_info(player["mental"])
    eff_v = get_effective_vibe(player, items)
    base = 10.0 * math.log(1.0 + eff_v / 8.0)
    used_item_id = None
    bonus = 0.0
    for it in items:
        if it["active"] and it["effect_type"] == "power_once":
            bonus += 8.0
            if consume_buffs:
                used_item_id = it["id"]
            break
    pw = base * m_mult + bonus + random.uniform(1.0, 18.0)
    return pw, used_item_id


async def add_cash_with_loan(
    db: Database, chat_id: int, user_id: int, amount: float
) -> Tuple[float, float, bool]:
    """
    Начисляет кэш с авто-погашением 40% в микрозайм.
    Возвращает: (чистый_кэш_на_руки, списано_в_долг, долг_полностью_закрыт).
    """
    player = await db.get_player(chat_id, user_id)
    if not player:
        return 0.0, 0.0, False
    if amount <= 0:
        new_cash = max(0.0, player["cash"] + amount)
        await db.update_player(chat_id, user_id, cash=new_cash)
        return amount, 0.0, False

    debt = float(player["loan_debt"])
    repaid = 0.0
    closed = False
    if debt > 0:
        repaid = min(debt, amount * config.LOAN_AUTO_REPAY_RATE)
        debt -= repaid
        amount -= repaid
        if debt <= 0.5:
            debt = 0.0
            closed = True
            await db.update_player(
                chat_id, user_id, cash=player["cash"] + amount, loan_debt=0.0, loan_days=0
            )
            return amount, repaid, closed

    await db.update_player(
        chat_id, user_id, cash=player["cash"] + amount, loan_debt=debt
    )
    return amount, repaid, closed


async def consume_status_shield(db: Database, chat_id: int, user_id: int) -> bool:
    items = await db.get_player_items(chat_id, user_id)
    for it in items:
        if it["active"] and it["effect_type"] == "shield_once":
            await db.delete_gm_item(it["id"])
            return True
    return False


async def pay_loan_manual(
    db: Database, chat_id: int, user_id: int
) -> Tuple[bool, str]:
    p = await db.get_player(chat_id, user_id)
    if not p or p["loan_debt"] <= 0:
        return False, "У тебя нет активного микрозайма."
    if p["cash"] <= 0:
        return False, "На счету пусто — нечем гасить долг."
    pay = min(float(p["loan_debt"]), float(p["cash"]))
    new_debt = float(p["loan_debt"]) - pay
    new_cash = float(p["cash"]) - pay
    if new_debt <= 0.5:
        await db.update_player(chat_id, user_id, cash=new_cash, loan_debt=0.0, loan_days=0)
        return True, f"Долг полностью закрыт! Списано {int(round(pay))} ₽. Коллекторы отменяются."
    await db.update_player(chat_id, user_id, cash=new_cash, loan_debt=new_debt)
    return True, f"Внесено {int(round(pay))} ₽. Остаток долга: {int(round(new_debt))} ₽."


# ==============================================================================
# ПРОВЕРКА ДРАМЫ / ИСТЕРИКИ ПРИ ЗАМЕНЕ ИЛИ РАССТАВАНИИ СО СПУТНИЦЕЙ
# ==============================================================================
async def maybe_trigger_breakup_drama(
    db: Database,
    llm: GigaChatService,
    chat_id: int,
    user_id: int,
    old_comp_key: Optional[str],
    new_comp_key: Optional[str],
) -> Optional[str]:
    if not old_comp_key or old_comp_key not in config.COMPANIONS:
        return None
    meta = config.COMPANIONS[old_comp_key]
    if random.random() >= meta["drama_chance"]:
        return None

    p = await db.get_player(chat_id, user_id)
    if not p:
        return None

    pen = meta["drama_penalty"]
    m_loss = float(pen["mental"])
    s_loss = float(pen["status"])
    c_loss = float(pen["cash"])

    shielded = False
    if s_loss > 0 and await consume_status_shield(db, chat_id, user_id):
        s_loss = 0.0
        shielded = True

    await db.update_player(
        chat_id,
        user_id,
        mental=max(0.0, p["mental"] - m_loss),
        status=max(0.0, p["status"] - s_loss),
        cash=max(0.0, p["cash"] - c_loss),
    )

    story = await llm.generate_breakup_drama(p["full_name"], old_comp_key, new_comp_key)
    parts = [f"-{int(m_loss)} Менталки"]
    if shielded:
        parts.append("🛡 щит спас Статус")
    elif s_loss > 0:
        parts.append(f"-{int(s_loss)} Статуса")
    if c_loss > 0:
        parts.append(f"-{int(c_loss)} ₽")

    return f"🎭 <b>Скандал от бывшей ({meta['name']}):</b>\n<i>{story}</i>\n({', '.join(parts)})"


# ==============================================================================
# ЛИЧНЫЙ ХОД (КД 6 ЧАСОВ) — С ПОДТВЕРЖДЕНИЕМ ДРОПОВ И ПАССИВКАМИ ГМ
# ==============================================================================
async def execute_personal_turn(
    db: Database,
    llm: GigaChatService,
    chat_id: int,
    user_id: int,
    action: str,
    vip_bar: bool = False,
) -> Tuple[bool, str, List[Dict[str, Any]]]:
    """
    Выполняет личный ход.
    Возвращает: (ok, текст_итога, список_созданных_pending_offers_для_кнопок).
    """
    p = await db.get_player(chat_id, user_id)
    if not p:
        return False, "Профиль не найден. Напиши /me.", []

    now = time.time()
    left = (p["last_personal_at"] + config.PERSONAL_TURN_CD) - now
    if left > 0:
        return False, f"Передохни! Следующий личный ход через <b>{format_cd(left)}</b>.", []

    today = msk_day_str(now)
    turns_today = p["turns_today"] if p["last_turn_day"] == today else 0
    gm_items_today = p["gm_items_today"] if p["gm_items_day"] == today else 0
    turn_mult = 0.5 if turns_today >= 3 else 1.0

    rank_num, rank_title, _ = get_rank_info(p["status"])
    chat_state = await db.ensure_chat(chat_id)
    players = await db.get_chat_players(chat_id)
    leader_status = max((x["status"] for x in players), default=0.0)
    days_running = (now - chat_state["created_at"]) / 86400.0
    catchup = 1.25 if (days_running >= 7 and leader_status > 200 and p["status"] < 0.65 * leader_status) else 1.0

    _, s_bonus, _ = mental_zone_info(p["mental"])
    vibe_cost = int(250 + 6 * p["vibe"])
    items = await db.get_player_items(chat_id, user_id)
    max_items = get_max_gm_slots(p["status"])

    actual_action = action
    if action == "vibe" and p["cash"] < vibe_cost:
        return False, f"На прокачку формы нужно <b>{vibe_cost} ₽</b>, а у тебя {int(p['cash'])} ₽.", []
    if action == "bar":
        if vip_bar:
            if rank_num < 3:
                return False, "VIP-поход в бар открывается с 3-го ранга («Ларпер на минималках»).", []
            if p["cash"] < 700:
                return False, f"На VIP-бар нужно <b>700 ₽</b>, а у тебя {int(p['cash'])} ₽.", []
        else:
            if p["cash"] < 250:
                actual_action = "bench"

    bar_help = 0.20 if (actual_action in ("bar", "bench") and p["mental"] < 35) else 0.0
    success_prob = max(0.20, min(0.95, 0.72 + s_bonus + bar_help))
    ok = True if actual_action == "bench" else (random.random() < success_prob)

    deltas: List[str] = []
    outcome_notes: List[str] = []
    created_offers: List[Dict[str, Any]] = []

    status_delta = 0.0
    mental_delta = 0.0
    vibe_delta = 0.0
    cash_gain = 0.0
    cash_spend = 0.0

    allow_gm_drop = False
    chosen_effect: Optional[str] = None
    item_kind_hint = "бытовой расходник"
    pending_comp_key: Optional[str] = None
    pending_car_key: Optional[str] = None

    if actual_action == "temka":
        if ok:
            cash_gain = random.uniform(500, 900) + 45 * rank_num
            # Постоянные пассивки на кэш с темок
            perm_mult = 1.0
            for it in items:
                if it["active"] and it["effect_type"] == "perm_cash_c":
                    perm_mult += 0.06
                elif it["active"] and it["effect_type"] == "perm_cash_u":
                    perm_mult += 0.12
            if perm_mult > 1.0:
                cash_gain *= perm_mult
            # Одноразовый расходник +25% к кэшу
            for it in items:
                if it["active"] and it["effect_type"] == "cash_once":
                    cash_gain *= 1.25
                    await db.delete_gm_item(it["id"])
                    deltas.append("🎯 Сработал расходник +25% кэша")
                    break
            status_delta = random.uniform(26, 40) * catchup * turn_mult
            mental_delta = -4.0
            outcome_notes.append("поднял кэш и немного авторитета, слегка устал")
        else:
            cash_gain = 200.0
            status_delta = 10.0 * catchup * turn_mult
            mental_delta = -6.0
            outcome_notes.append("схема забуксовала, но копейку отбил")

    elif actual_action == "vibe":
        cash_spend = float(vibe_cost)
        if ok:
            vibe_delta = random.uniform(2.0, 3.0) if p["vibe"] < 90 else random.uniform(1.0, 2.0)
            status_delta = random.uniform(22, 34) * catchup * turn_mult
            mental_delta = 6.0
            outcome_notes.append("прокачал форму и уверенность")
        else:
            vibe_delta = 0.8
            status_delta = 8.0 * catchup * turn_mult
            mental_delta = -3.0
            outcome_notes.append("тренировка вышла смазанной, но минимальный толк есть")

    elif actual_action == "bench":
        mental_delta = 22.0
        status_delta = 12.0 * catchup * turn_mult
        outcome_notes.append("бесплатно перезагрузил голову на лавочке во дворе")

    elif actual_action == "bar":
        cash_spend = 700.0 if vip_bar else 250.0
        if ok:
            mental_delta = random.uniform(25, 35)
            base_st = random.uniform(32, 48) if vip_bar else random.uniform(20, 32)
            status_delta = base_st * catchup * turn_mult
            outcome_notes.append("отлично отдохнул в баре")

            # Бросок на знакомство — теперь через подтверждение (pending_offer), без тихих списаний!
            r_c = random.random()
            rem_cash = p["cash"] - cash_spend
            cur_comp = p["companion"]
            if vip_bar and rank_num >= 4 and cur_comp not in ("altushka", "chist") and r_c < 0.14 and rem_cash >= 900:
                pending_comp_key = "altushka"
                outcome_notes.append("в баре завязался разговор с альтушкой")
            elif cur_comp in (None, "zachuh") and r_c < 0.25 and rem_cash >= 350:
                pending_comp_key = "gryazn"
                outcome_notes.append("у стойки подсела яркая тусовщица")
            elif cur_comp is None and r_c < 0.55:
                pending_comp_key = "zachuh"
                outcome_notes.append("перекинулся парой слов со знакомой из соседнего двора")
        else:
            mental_delta = 18.0
            status_delta = 8.0 * catchup * turn_mult
            cash_spend += 100.0
            outcome_notes.append("вечер вышел кринжовым и слегка дороже плана, но нервы отпустило")

    elif actual_action == "dvizh":
        if ok:
            if random.random() < 0.5:
                status_delta = random.uniform(42, 68) * catchup * turn_mult
                outcome_notes.append("круто засветился на районе и поднял статус")
            else:
                cash_gain = random.uniform(750, 1300)
                outcome_notes.append("неожиданно поднял солидный кэш")
            mental_delta = 4.0
            # Шанс на предмет от ГМ (не чаще 1 в сутки; теперь работает даже при полных слотах!)
            if gm_items_today == 0 and random.random() < 0.30:
                allow_gm_drop = True
                roll_r = random.random()
                if roll_r < 0.45:
                    chosen_effect = random.choice(config.GM_POOL_CONSUMABLE)
                    item_kind_hint = "одноразовый бытовой расходник"
                elif roll_r < 0.80:
                    chosen_effect = random.choice(config.GM_POOL_COMMON)
                    item_kind_hint = "обычную постоянную вещь-талисман (коммонка)"
                else:
                    chosen_effect = random.choice(config.GM_POOL_UNCOMMON)
                    item_kind_hint = "необычную крутую вещь с района (анкоммонка)"
        else:
            if random.random() < 0.5:
                if await consume_status_shield(db, chat_id, user_id):
                    deltas.append("🛡 Щит спас Статус от потери!")
                else:
                    status_delta = -random.uniform(12, 24)
            else:
                cash_spend = random.uniform(220, 420)
            mental_delta = -6.0
            outcome_notes.append("встрял в нелепую историю на районе")

    # Побочка от «Грязнульки» (8% на личный ход)
    clinic_hit = False
    if p["companion"] == "gryazn" and random.random() < 0.08:
        clinic_hit = True
        cash_spend += 350.0
        mental_delta -= 8.0

    # Проверка предложения машины (с учётом 50% трейд-ина старой тачки!)
    rem_after = p["cash"] - cash_spend + cash_gain
    cur_car = p["car"]
    if cur_car in (None, "scooter") and rem_after >= 1400 and random.random() < 0.20:
        pending_car_key = "vaz"
    elif cur_car == "vaz" and rank_num >= 4 and rem_after >= 3000 and random.random() < 0.15:
        pending_car_key = "china"

    new_cash = max(0.0, p["cash"] - cash_spend)
    new_status = max(0.0, p["status"] + status_delta)
    new_vibe = max(1.0, p["vibe"] + vibe_delta)
    new_mental = max(0.0, min(100.0, p["mental"] + mental_delta))

    await db.update_player(
        chat_id,
        user_id,
        status=new_status,
        cash=new_cash,
        vibe=new_vibe,
        mental=new_mental,
        last_personal_at=now,
        turns_today=turns_today + 1,
        last_turn_day=today,
        last_active_at=now,
    )

    net_gain, repaid, loan_closed = 0.0, 0.0, False
    if cash_gain > 0:
        net_gain, repaid, loan_closed = await add_cash_with_loan(db, chat_id, user_id, cash_gain)

    # Генерация истории + находки ГМ через GigaChat Max
    effect_label = config.GM_ITEM_EFFECTS[chosen_effect]["label"] if chosen_effect else None
    gen = await llm.generate_personal_turn(
        player_name=p["full_name"],
        rank_title=rank_title,
        action_key=actual_action,
        success=ok,
        outcome_summary="; ".join(outcome_notes),
        allow_item_drop=allow_gm_drop,
        item_effect_label=effect_label,
        item_kind_hint=item_kind_hint,
    )

    if gen["grant_item"] and chosen_effect:
        eff_meta = config.GM_ITEM_EFFECTS[chosen_effect]
        await db.update_player(
            chat_id, user_id, gm_items_today=gm_items_today + 1, gm_items_day=today
        )
        cur_items = await db.get_player_items(chat_id, user_id)
        if len(cur_items) < max_items:
            await db.add_gm_item(
                chat_id,
                user_id,
                gen["item_name"],
                gen["item_desc"],
                chosen_effect,
                eff_meta["consumable"],
                eff_meta["duration_h"],
                eff_meta["rarity"],
            )
            deltas.append(f"🎁 Находка: <b>{gen['item_name']}</b> ({eff_meta['label']})")
        else:
            # Слоты полны — создаём предложение на замену или слив на Авито
            oid = await db.create_pending_offer(
                chat_id,
                user_id,
                "gm_item",
                {
                    "name": gen["item_name"],
                    "description": gen["item_desc"],
                    "effect_type": chosen_effect,
                    "rarity": eff_meta["rarity"],
                    "consumable": eff_meta["consumable"],
                    "duration_h": eff_meta["duration_h"],
                    "avito": eff_meta["avito"],
                    "label": eff_meta["label"],
                },
            )
            created_offers.append({"id": oid, "type": "gm_item"})

    if pending_comp_key:
        oid = await db.create_pending_offer(
            chat_id, user_id, "companion", {"comp_key": pending_comp_key}
        )
        created_offers.append({"id": oid, "type": "companion"})

    if pending_car_key:
        oid = await db.create_pending_offer(
            chat_id, user_id, "car", {"car_key": pending_car_key}
        )
        created_offers.append({"id": oid, "type": "car"})

    # Сборка итогового текста
    if status_delta:
        sign = "+" if status_delta > 0 else ""
        deltas.insert(0, f"👑 Статус: <b>{sign}{int(round(status_delta))}</b>")
    if cash_gain > 0:
        if repaid > 0:
            deltas.append(f"💵 Кэш: <b>+{int(round(net_gain))} ₽</b> (в долг ушло {int(round(repaid))} ₽)")
        else:
            deltas.append(f"💵 Кэш: <b>+{int(round(net_gain))} ₽</b>")
    if cash_spend > 0:
        deltas.append(f"💸 Потрачено: <b>-{int(round(cash_spend))} ₽</b>")
    if vibe_delta:
        deltas.append(f"⚡ Вайб: <b>+{vibe_delta:.1f}</b>")
    if mental_delta:
        sign = "+" if mental_delta > 0 else ""
        deltas.append(f"🧠 Менталка: <b>{sign}{int(round(mental_delta))}</b>")
    if loan_closed:
        deltas.append("🎉 <b>Микрозайм полностью погашен!</b>")
    if clinic_hit:
        deltas.append("🏥 Побочка от Грязнульки: внеплановый визит в поликлинику (-350 ₽, -8 Менталки)")
    if turn_mult < 1.0:
        deltas.append("⏳ 4-й ход за сутки: Статус урезан на 50%")
    if catchup > 1.0:
        deltas.append("🚀 Бонус догоняющего: +25% к Статусу")

    new_rank, new_title, _ = get_rank_info(new_status)
    if new_rank > rank_num:
        deltas.append(f"🆙 <b>НОВЫЙ РАНГ {new_rank}: {new_title}!</b>")

    header = f"<b>{p['full_name']}</b> — личный ход:"
    text = f"{header}\n\n<i>{gen['story']}</i>\n\n" + "\n".join(deltas)
    return True, text, created_offers


# ==============================================================================
# ОБРАБОТКА ПОДТВЕРЖДЕНИЙ ДРОПОВ (СПУТНИЦА / МАШИНА С ТРЕЙД-ИНОМ / ВЕЩЬ ГМ)
# ==============================================================================
async def resolve_pending_offer(
    db: Database,
    llm: GigaChatService,
    offer_id: int,
    user_id: int,
    decision: str,
    replace_item_id: Optional[int] = None,
) -> Tuple[bool, str]:
    offer = await db.get_pending_offer(offer_id)
    if not offer or offer["status"] != "open":
        return False, "Предложение уже неактуально."
    if offer["user_id"] != user_id:
        return False, "Это предложение не для тебя!"

    chat_id = offer["chat_id"]
    p = await db.get_player(chat_id, user_id)
    if not p:
        return False, "Профиль не найден."

    payload = offer["payload"]
    otype = offer["offer_type"]
    now = time.time()

    if decision == "decline":
        await db.close_pending_offer(offer_id, "declined")
        return True, f"<b>{p['full_name']}</b> отказался от предложения."

    if otype == "companion":
        comp_key = payload["comp_key"]
        meta = config.COMPANIONS[comp_key]
        cost = float(meta["cost"])
        if p["cash"] < cost:
            return False, f"Не хватает кэша: нужно {int(cost)} ₽, а у тебя {int(p['cash'])} ₽."

        old_comp = p["companion"]
        if old_comp == "chist":
            await db.set_unique_owner(chat_id, "chist", None)

        m_bonus = 12.0 if comp_key == "gryazn" else 0.0
        await db.update_player(
            chat_id,
            user_id,
            cash=p["cash"] - cost,
            mental=min(100.0, p["mental"] + m_bonus),
            companion=comp_key,
            companion_warn=0,
            companion_acquired_at=now,
        )
        await db.close_pending_offer(offer_id, "accepted")

        msg = f"💘 <b>{p['full_name']}</b> теперь встречается с: <b>{meta['name']}</b>"
        if cost > 0:
            msg += f" (-{int(cost)} ₽)"
        if m_bonus > 0:
            msg += f", +{int(m_bonus)} Менталки"

        drama = await maybe_trigger_breakup_drama(db, llm, chat_id, user_id, old_comp, comp_key)
        if drama:
            msg += f"\n\n{drama}"
        return True, msg

    if otype == "car":
        car_key = payload["car_key"]
        new_meta = config.CARS[car_key]
        old_car = p["car"]
        tradein = 0.0
        if old_car in config.CARS and not config.CARS[old_car]["unique"]:
            tradein = config.CARS[old_car]["cost"] * 0.5
        final_cost = max(0.0, float(new_meta["cost"]) - tradein)

        if p["cash"] < final_cost:
            return False, f"Не хватает кэша: нужно {int(final_cost)} ₽, а у тебя {int(p['cash'])} ₽."

        if old_car == "vesta":
            await db.set_unique_owner(chat_id, "vesta", None)

        await db.update_player(
            chat_id,
            user_id,
            cash=p["cash"] - final_cost,
            car=car_key,
            car_warn=0,
            car_acquired_at=now,
        )
        await db.close_pending_offer(offer_id, "accepted")

        trade_note = (
            f" (сдан {config.CARS[old_car]['name']} в трейд-ин за -{int(tradein)} ₽)"
            if tradein > 0 else ""
        )
        story = await llm.generate_deal_story(
            f"{p['full_name']} пересел на {new_meta['name']} за {int(final_cost)} ₽{trade_note}."
        )
        return (
            True,
            f"🚗 <b>{p['full_name']}</b> пересел на <b>{new_meta['name']}</b> (-{int(final_cost)} ₽){trade_note}\n<i>{story}</i>",
        )

    if otype == "gm_item":
        if decision == "avito":
            avito_val = float(payload["avito"])
            net, repaid, _ = await add_cash_with_loan(db, chat_id, user_id, avito_val)
            await db.close_pending_offer(offer_id, "avito")
            extra = f" (в долг ушло {int(round(repaid))} ₽)" if repaid > 0 else ""
            return True, f"📦 <b>{p['full_name']}</b> сразу слил «{payload['name']}» на Авито (+{int(round(net))} ₽{extra})."

        if decision == "replace" and replace_item_id:
            old_it = await db.get_gm_item_by_id(replace_item_id)
            if not old_it or old_it["user_id"] != user_id or old_it["chat_id"] != chat_id:
                return False, "Выбранный предмет уже отсутствует в кармане."
            await db.delete_gm_item(replace_item_id)
            await db.add_gm_item(
                chat_id,
                user_id,
                payload["name"],
                payload["description"],
                payload["effect_type"],
                bool(payload["consumable"]),
                int(payload["duration_h"]),
                payload["rarity"],
            )
            await db.close_pending_offer(offer_id, "replaced")
            return (
                True,
                f"🎒 <b>{p['full_name']}</b> заменил «{old_it['name']}» на <b>{payload['name']}</b> ({payload['label']}).",
            )

    return False, "Неизвестное действие."


# ==============================================================================
# ПОЛУНОЧНЫЙ ТИК (00:00 МСК): СОН, ПАССИВЫ, СОДЕРЖАНИЕ, КОЛЛЕКТОРЫ
# ==============================================================================
async def run_midnight_tick(db: Database, chat_id: int) -> Optional[str]:
    today = msk_day_str()
    state = await db.ensure_chat(chat_id)
    if state["last_midnight_day"] == today:
        return None

    players = await db.get_chat_players(chat_id)
    await db.update_chat_state(chat_id, last_midnight_day=today)
    if not players:
        return None

    leader_id = players[0]["user_id"]
    news: List[str] = []

    for p in players:
        uid = p["user_id"]
        status = float(p["status"])
        cash = float(p["cash"])
        mental = float(p["mental"])
        comp = p["companion"]
        comp_warn = bool(p["companion_warn"])
        car = p["car"]
        car_warn = bool(p["car_warn"])
        loan_debt = float(p["loan_debt"])
        loan_days = int(p["loan_days"])

        # 1. Естественный сон
        if mental < 60:
            mental = min(60.0, mental + 8.0)

        # 2. Постоянные пассивки от предметов ГМ
        items = await db.get_player_items(chat_id, uid)
        upkeep_flat_disc = 0.0
        half_upkeep_id = None
        for it in items:
            if not it["active"]:
                continue
            et = it["effect_type"]
            if et == "perm_status_c":
                status += 6.0
            elif et == "perm_status_u":
                status += 12.0
            elif et == "perm_mental_u":
                mental = min(100.0, mental + 3.0)
            elif et == "perm_upkeep_c":
                upkeep_flat_disc += 50.0
            elif et == "upkeep_half" and half_upkeep_id is None:
                half_upkeep_id = it["id"]

        # 3. Пассивы от спутницы и тачки
        c_meta = config.COMPANIONS.get(comp) if comp else None
        car_meta = config.CARS.get(car) if car else None
        if c_meta:
            status += c_meta["status_daily"]
            mental = min(100.0, mental + c_meta["mental_daily"])
            if comp == "altushka" and random.random() < 0.5:
                mental = max(0.0, min(100.0, mental + random.uniform(-8, 10)))
        if car_meta:
            status += car_meta["status_daily"]
            if car == "vesta" and random.random() < 0.10:
                cash = max(0.0, cash - 350.0)
                news.append(f"🔧 <b>{p['full_name']}</b> загнал ★ Lada Vesta на внеплановое ТО (-350 ₽). «Можно, а зачем?»")

        # 4. Содержание (налог Топ-1 +20%, скидки от ГМ)
        mult = 1.20 if uid == leader_id else 1.0
        if half_upkeep_id is not None:
            mult *= 0.5
            await db.delete_gm_item(half_upkeep_id)

        rem_flat_disc = upkeep_flat_disc

        if c_meta and c_meta["upkeep"] > 0:
            raw_cost = c_meta["upkeep"] * mult
            used_disc = min(raw_cost, rem_flat_disc)
            rem_flat_disc -= used_disc
            cost = raw_cost - used_disc
            if cash >= cost:
                cash -= cost
                comp_warn = False
            else:
                if comp_warn:
                    if c_meta["unique"]:
                        await db.set_unique_owner(chat_id, comp, None)
                    news.append(f"💔 От <b>{p['full_name']}</b> ушла <b>{c_meta['name']}</b> — не потянул содержание.")
                    comp = None
                    comp_warn = False
                else:
                    comp_warn = True
                    news.append(f"⚠️ <b>{p['full_name']}</b> не хватило на содержание <b>{c_meta['name']}</b> ({int(cost)} ₽). Последнее предупреждение!")

        if car_meta and car_meta["upkeep"] > 0:
            raw_cost = car_meta["upkeep"] * mult
            used_disc = min(raw_cost, rem_flat_disc)
            cost = raw_cost - used_disc
            if cash >= cost:
                cash -= cost
                car_warn = False
            else:
                if car_warn:
                    if car_meta["unique"]:
                        await db.set_unique_owner(chat_id, car, None)
                    news.append(f"🚗 У <b>{p['full_name']}</b> забрали <b>{car_meta['name']}</b> за долги по обслуживанию.")
                    car = None
                    car_warn = False
                else:
                    car_warn = True
                    news.append(f"⚠️ <b>{p['full_name']}</b> не оплатил обслуживание <b>{car_meta['name']}</b> ({int(cost)} ₽). Завтра эвакуатор!")

        # 5. Микрозайм (пени +8%/день, на 4-й день — коллекторы)
        if loan_debt > 0:
            loan_days += 1
            loan_debt *= config.LOAN_DAILY_INTEREST
            if loan_days >= config.LOAN_TERM_DAYS:
                loan_debt = 0.0
                loan_days = 0
                mental = max(0.0, mental - 20.0)
                st_loss = min(220.0, status * 0.06)
                status = max(0.0, status - st_loss)
                seized = None
                c_val = config.COMPANIONS[comp]["cost"] if comp in config.COMPANIONS else 0
                car_val = config.CARS[car]["cost"] if car in config.CARS else 0
                if c_val >= car_val and c_val > 0:
                    seized = config.COMPANIONS[comp]["name"]
                    if config.COMPANIONS[comp]["unique"]:
                        await db.set_unique_owner(chat_id, comp, None)
                    comp = None
                elif car_val > 0:
                    seized = config.CARS[car]["name"]
                    if config.CARS[car]["unique"]:
                        await db.set_unique_owner(chat_id, car, None)
                    car = None
                seize_txt = f" и забрали <b>{seized}</b>" if seized else ""
                news.append(
                    f"🚨 К <b>{p['full_name']}</b> пришли коллекторы! -{int(st_loss)} Статуса, -20 Менталки{seize_txt}."
                )

        badge = p["badge"] if p["badge_until"] > time.time() else None
        await db.update_player(
            chat_id,
            uid,
            status=status,
            cash=cash,
            mental=mental,
            companion=comp,
            companion_warn=int(comp_warn),
            car=car,
            car_warn=int(car_warn),
            loan_debt=loan_debt,
            loan_days=loan_days,
            badge=badge,
        )

    if not news:
        return "🌙 <b>Новый день в ПГТ!</b> Все жители выспались, оплатили счета и получили пассивный Статус."
    return "🌙 <b>Сводка ПГТ за полночь:</b>\n\n" + "\n".join(news)