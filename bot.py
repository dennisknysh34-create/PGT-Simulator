import asyncio
import logging
import time
from typing import Any, Dict, List

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
from database import Database
from events_service import (
    format_event_card,
    launch_global_event,
    register_event_action,
    resolve_global_event,
)
from game_engine import (
    execute_personal_turn,
    format_cd,
    get_effective_vibe,
    get_max_gm_slots,
    get_rank_info,
    is_moscow_ready,
    mental_zone_info,
    pay_loan_manual,
    resolve_pending_offer,
    run_midnight_tick,
)
from gigachat_service import GigaChatService
from social_service import (
    DUEL_TITLES,
    accept_duel,
    accept_p2p_trade,
    breakup_companion,
    create_duel_challenge,
    create_p2p_trade,
    decline_or_expire_duel,
    format_duel_card,
    sell_item_avito,
    tradein_car_to_bot,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

router = Router()
db = Database()
llm = GigaChatService()


# ==============================================================================
# КЛАВИАТУРЫ
# ==============================================================================
def build_profile_kb(p: Dict[str, Any]) -> Any:
    rank_num, _, _ = get_rank_info(p["status"])
    vibe_cost = int(250 + 6 * p["vibe"])
    bar_label = "🍺 Бар (250₽)" if p["cash"] >= 250 else "🪑 Лавочка (0₽)"

    kb = InlineKeyboardBuilder()
    kb.button(text="💼 Темка (кэш)", callback_data=f"act:temka:{p['user_id']}")
    kb.button(text=f"💪 Форма ({vibe_cost}₽)", callback_data=f"act:vibe:{p['user_id']}")
    kb.button(text=bar_label, callback_data=f"act:bar:{p['user_id']}")
    if rank_num >= 3:
        kb.button(text="🍸 VIP-бар (700₽)", callback_data=f"act:vipbar:{p['user_id']}")
    kb.button(text="🎲 Поймать движ", callback_data=f"act:dvizh:{p['user_id']}")
    kb.button(text="⚔️ Вызов 1 на 1", callback_data=f"menu:duel:{p['user_id']}")
    kb.button(text="🎒 Вещи ГМ", callback_data=f"menu:items:{p['user_id']}")
    kb.button(text="🚗 Тачка / 💘 Пара", callback_data=f"menu:assets:{p['user_id']}")
    if p["loan_debt"] > 0:
        kb.button(text=f"💳 Погасить долг ({int(p['loan_debt'])}₽)", callback_data=f"loan:pay:{p['user_id']}")
    kb.button(text="📢 Запустить ивент", callback_data="ev:launch")
    kb.adjust(2)
    return kb.as_markup()


def build_event_kb(ev: Dict[str, Any]) -> Any:
    kb = InlineKeyboardBuilder()
    btns = ev["buttons"]
    eid = ev["id"]

    if ev["event_type"] == "pvp":
        kb.button(text=f"🔥 {btns['contend']} (300₽)", callback_data=f"eva:{eid}:contend")
        kb.button(text=f"🤝 {btns['support']}", callback_data=f"evpick:{eid}:support")
        kb.button(text=f"🧱 {btns['sabotage']} (350₽)", callback_data=f"evpick:{eid}:sabotage")
        kb.button(text=f"👀 {btns['watch']}", callback_data=f"eva:{eid}:watch")
        kb.adjust(2)
    elif ev["event_type"] == "scheme":
        kb.button(text=f"🤝 {btns['honest']} (500₽)", callback_data=f"eva:{eid}:honest")
        kb.button(text=f"🐀 {btns['rat']}", callback_data=f"eva:{eid}:rat")
        kb.button(text=f"💥 {btns['disrupt']}", callback_data=f"eva:{eid}:disrupt")
        kb.adjust(1)
    elif ev["event_type"] == "raid":
        kb.button(text=f"🛡 {btns['join']}", callback_data=f"eva:{eid}:join")
        kb.adjust(1)
    elif ev["event_type"] == "unique":
        kb.button(text=f"🥊 {btns['bid']}", callback_data=f"eva:{eid}:bid")
        kb.button(text=f"💳 {btns['loan_bid']}", callback_data=f"eva:{eid}:loan_bid")
        kb.adjust(1)
    return kb.as_markup()


async def send_pending_offer_card(bot: Bot, chat_id: int, offer_id: int) -> None:
    offer = await db.get_pending_offer(offer_id)
    if not offer or offer["status"] != "open":
        return
    p = await db.get_player(chat_id, offer["user_id"])
    if not p:
        return
    payload = offer["payload"]
    otype = offer["offer_type"]
    kb = InlineKeyboardBuilder()

    if otype == "companion":
        meta = config.COMPANIONS[payload["comp_key"]]
        cost_txt = f"вход {meta['cost']} ₽" if meta["cost"] > 0 else "бесплатно"
        up_txt = f", содержание {meta['upkeep']} ₽/день" if meta["upkeep"] > 0 else ""
        warn_txt = ""
        if p["companion"] in config.COMPANIONS:
            old_m = config.COMPANIONS[p["companion"]]
            warn_txt = f"\n⚠️ Текущая спутница (<b>{old_m['name']}</b>) уйдёт (шанс скандала: {int(old_m['drama_chance']*100)}%)."
        text = (
            f"💘 <b>{p['full_name']}</b>, шанс на знакомство!\n"
            f"Перед тобой: <b>{meta['name']}</b> ({cost_txt}{up_txt}).{warn_txt}\n"
            f"⏳ Выбор открыт 10 минут."
        )
        kb.button(text=f"✅ Встречаться ({meta['cost']}₽)", callback_data=f"off:acc:{offer_id}")
        kb.button(text="❌ Отказаться", callback_data=f"off:dec:{offer_id}")
        kb.adjust(2)

    elif otype == "car":
        meta = config.CARS[payload["car_key"]]
        old_car = p["car"]
        tradein = 0
        if old_car in config.CARS and not config.CARS[old_car]["unique"]:
            tradein = int(config.CARS[old_car]["cost"] * 0.5)
        final_cost = max(0, int(meta["cost"]) - tradein)
        ti_txt = f" (с учётом трейд-ина {config.CARS[old_car]['name']}: -{tradein} ₽)" if tradein > 0 else ""
        text = (
            f"🚗 <b>{p['full_name']}</b>, подвернулся вариант на колёса!\n"
            f"Тачка: <b>{meta['name']}</b> — к оплате <b>{final_cost} ₽</b>{ti_txt}, содержание {meta['upkeep']} ₽/день.\n"
            f"⏳ Выбор открыт 10 минут."
        )
        kb.button(text=f"✅ Пересесть ({final_cost}₽)", callback_data=f"off:acc:{offer_id}")
        kb.button(text="❌ Отказаться", callback_data=f"off:dec:{offer_id}")
        kb.adjust(2)

    elif otype == "gm_item":
        cur_items = await db.get_player_items(chat_id, p["user_id"])
        text = (
            f"🎒 <b>{p['full_name']}</b>, ты нашёл вещь, но все карманы забиты!\n"
            f"Новая находка: <b>{payload['name']}</b> — <i>{payload['description']}</i> ({payload['label']}).\n"
            f"Выбери, что заменить, или слей сразу на Авито (⏳ 10 мин):"
        )
        for it in cur_items:
            kb.button(text=f"♻️ Заменить: {it['name'][:18]}", callback_data=f"off:rep:{offer_id}:{it['id']}")
        kb.button(text=f"📦 Слить на Авито (+{payload['avito']}₽)", callback_data=f"off:avito:{offer_id}")
        kb.adjust(1)
    else:
        return

    sent = await bot.send_message(chat_id, text, reply_markup=kb.as_markup())
    await db.set_pending_offer_message(offer_id, sent.message_id)


async def render_profile_text(chat_id: int, p: Dict[str, Any]) -> str:
    rank_num, rank_title, next_th = get_rank_info(p["status"])
    m_zone, _, _ = mental_zone_info(p["mental"])
    items = await db.get_player_items(chat_id, p["user_id"])
    eff_v = get_effective_vibe(p, items)

    comp_name = config.COMPANIONS[p["companion"]]["name"] if p["companion"] in config.COMPANIONS else "Нет"
    car_name = config.CARS[p["car"]]["name"] if p["car"] in config.CARS else "Пешком"
    cd_left = (p["last_personal_at"] + config.PERSONAL_TURN_CD) - time.time()
    cd_str = f"через {format_cd(cd_left)}" if cd_left > 0 else "<b>ДОСТУПЕН ✅</b>"

    prog = f"{int(p['status'])} / {next_th}" if next_th else f"{int(p['status'])} (МАКС)"
    lines = [
        f"🪪 <b>Анкета жителя ПГТ: {p['full_name']}</b>",
        f"🏅 Ранг {rank_num}: <b>{rank_title}</b>",
    ]
    if p["badge"] and p["badge_until"] > time.time():
        lines.append(f"🏷 Клеймо: <i>{p['badge']}</i>")
    lines += [
        "",
        f"👑 Статус: <b>{prog}</b>",
        f"💵 Кэш: <b>{int(p['cash'])} ₽</b>",
        f"⚡ Вайб: <b>{p['vibe']:.1f}</b> (эффект.: {eff_v:.1f})",
        f"🧠 Менталка: <b>{int(p['mental'])}/100</b> ({m_zone})",
        "",
        f"💘 Спутница: <b>{comp_name}</b>",
        f"🚗 Тачка: <b>{car_name}</b>",
        f"🎒 Предметы ГМ: <b>{len(items)}/{get_max_gm_slots(p['status'])}</b>",
    ]
    if p["loan_debt"] > 0:
        days_left = max(1, config.LOAN_TERM_DAYS - int(p["loan_days"]))
        lines.append(f"💳 Микрозайм: <b>{int(p['loan_debt'])} ₽</b> (до коллекторов: ~{days_left} дн.)")
    if p["duel_shield_until"] > time.time():
        lines.append(f"🛡 Щит от вызовов 1 на 1: ещё {format_cd(p['duel_shield_until'] - time.time())}")
    if is_moscow_ready(p):
        lines.append("\n🚄 <b>ГОТОВ К ПЕРЕЕЗДУ В МОСКВУ!</b> (ждёт обнову)")
    lines.append(f"\n⏱ Личный ход: {cd_str}")
    return "\n".join(lines)


# ==============================================================================
# КОМАНДЫ
# ==============================================================================
@router.message(Command("start", "help"))
async def cmd_help(message: Message) -> None:
    text = (
        "🏘 <b>Симулятор ПГТ — правила жизни на районе</b>\n\n"
        "• /me (или /хата) — анкета, личный ход (КД 6ч), вызовы 1 на 1, управление машиной и спутницей\n"
        "• /event — общий движ на весь чат (окно 1 час, мин. 3 участника, КД 6ч)\n"
        "• /top — таблица авторитетов ПГТ и владельцы ★ Уникальных трофеев\n"
        "• /items — вещи от ГМ (расходники и постоянные пассивки), Авито и продажа друзьям\n"
        "• /loan — статус микрозайма и досрочное погашение\n\n"
        "🎯 Цель сезона: <b>10 ранг (12 000 Статуса)</b>, <b>15 000 ₽</b> и <b>75 Вайба</b> — билет на переезд в Москву!"
    )
    await message.answer(text)


@router.message(Command("me", "хата"))
async def cmd_me(message: Message) -> None:
    if not message.from_user:
        return
    p = await db.get_or_create_player(
        message.chat.id, message.from_user.id, message.from_user.username, message.from_user.full_name
    )
    text = await render_profile_text(message.chat.id, p)
    await message.answer(text, reply_markup=build_profile_kb(p))


@router.message(Command("top"))
async def cmd_top(message: Message) -> None:
    players = await db.get_chat_players(message.chat.id)
    if not players:
        await message.answer("В ПГТ пока пусто. Напиши /me, чтобы заселиться!")
        return

    lines = ["🏆 <b>Топ жителей ПГТ:</b>", ""]
    medals = ["🥇", "🥈", "🥉"]
    for idx, p in enumerate(players[:15]):
        m = medals[idx] if idx < 3 else f"{idx + 1}."
        r_num, r_title, _ = get_rank_info(p["status"])
        tags = ""
        if p["companion"] == "chist":
            tags += " ★💘"
        if p["car"] == "vesta":
            tags += " ★🚗"
        lines.append(
            f"{m} <b>{p['full_name']}</b>{tags} — {int(p['status'])} Статуса "
            f"(Р{r_num} {r_title}, {int(p['cash'])} ₽)"
        )

    lines.append("")
    for key, label in (("chist", "★ Чистюлька"), ("vesta", "★ Lada Vesta")):
        own = await db.get_unique_owner(message.chat.id, key)
        if own["owner_user_id"]:
            op = await db.get_player(message.chat.id, own["owner_user_id"])
            oname = op["full_name"] if op else "Неизвестно"
        else:
            oname = "Свободна на районе"
        lines.append(f"• {label}: <b>{oname}</b>")
    await message.answer("\n".join(lines))


@router.message(Command("items"))
async def cmd_items(message: Message) -> None:
    if not message.from_user:
        return
    await db.get_or_create_player(
        message.chat.id, message.from_user.id, message.from_user.username, message.from_user.full_name
    )
    await send_items_view(message, message.chat.id, message.from_user.id)


async def send_items_view(target: Any, chat_id: int, user_id: int) -> None:
    items = await db.get_player_items(chat_id, user_id)
    if not items:
        txt = "🎒 Карманы пусты. Ходи в «Поймать движ», чтобы находить расходники и постоянные пассивки от ГМ!"
        if isinstance(target, Message):
            await target.answer(txt)
        else:
            await target.message.answer(txt)
        return

    kb = InlineKeyboardBuilder()
    lines = ["🎒 <b>Твои вещи от ГМ:</b>", ""]
    for it in items:
        eff_meta = config.GM_ITEM_EFFECTS.get(it["effect_type"], {"label": it["effect_type"], "avito": 150})
        if it["consumable"]:
            state = "⚡ активирован" if it["active"] else "📦 расходник"
        else:
            state = "♾ пассив активен"
        lines.append(f"• <b>{it['name']}</b> [{state}] — <i>{it['description']}</i> ({eff_meta['label']})")
        if it["consumable"] and not it["active"]:
            kb.row(InlineKeyboardButton(text=f"✨ Использовать: {it['name'][:18]}", callback_data=f"useitem:{it['id']}:{user_id}"))
        if not (it["consumable"] and it["active"]):
            kb.row(
                InlineKeyboardButton(text=f"📦 Авито +{eff_meta['avito']}₽ ({it['name'][:12]})", callback_data=f"item:avito:{it['id']}:{user_id}"),
                InlineKeyboardButton(text=f"🤝 Продать другу", callback_data=f"item:sell:{it['id']}:{user_id}"),
            )

    txt = "\n".join(lines)
    if isinstance(target, Message):
        await target.answer(txt, reply_markup=kb.as_markup())
    else:
        await target.message.answer(txt, reply_markup=kb.as_markup())


@router.message(Command("loan"))
async def cmd_loan(message: Message) -> None:
    if not message.from_user:
        return
    p = await db.get_or_create_player(
        message.chat.id, message.from_user.id, message.from_user.username, message.from_user.full_name
    )
    if p["loan_debt"] <= 0:
        await message.answer(
            "💳 У тебя нет долгов. Микрозайм (до 3200 ₽ под +25% и +8%/день на 4 суток) "
            "доступен с 5-го ранга во время охоты за ★ Уникальным трофеем."
        )
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="💸 Погасить из кэша", callback_data=f"loan:pay:{p['user_id']}")
    await message.answer(
        f"💳 <b>Активный микрозайм</b>\n"
        f"Остаток долга: <b>{int(p['loan_debt'])} ₽</b>\n"
        f"Прошло суток: {p['loan_days']} / {config.LOAN_TERM_DAYS}\n"
        f"40% любого дохода автоматически уходит в погашение.",
        reply_markup=kb.as_markup(),
    )


@router.message(Command("event"))
async def cmd_event(message: Message) -> None:
    if not message.from_user:
        return
    await db.get_or_create_player(
        message.chat.id, message.from_user.id, message.from_user.username, message.from_user.full_name
    )
    await handle_launch_event(message.bot, message.chat.id, message)


async def handle_launch_event(bot: Bot, chat_id: int, reply_target: Any) -> None:
    ok, ev, err = await launch_global_event(db, llm, chat_id)
    if not ok or not ev:
        if isinstance(reply_target, CallbackQuery):
            await reply_target.answer(err, show_alert=True)
        else:
            await reply_target.answer(err)
        return

    players = await db.get_chat_players(chat_id)
    pmap = {p["user_id"]: p for p in players}
    card = format_event_card(ev, [], pmap)
    sent = await bot.send_message(chat_id, card, reply_markup=build_event_kb(ev))
    await db.set_event_message_id(ev["id"], sent.message_id)
    if isinstance(reply_target, CallbackQuery):
        await reply_target.answer("Событие запущено!")


# ==============================================================================
# CALLBACKS: ЛИЧНЫЙ ХОД И ПОДТВЕРЖДЕНИЕ ДРОПОВ
# ==============================================================================
@router.callback_query(F.data.startswith("act:"))
async def cb_personal_action(cq: CallbackQuery) -> None:
    _, act, owner_str = cq.data.split(":")
    if cq.from_user.id != int(owner_str):
        await cq.answer("Это чужая анкета! Открой свою через /me.", show_alert=True)
        return
    await cq.answer("Считаем ход…")
    vip = act == "vipbar"
    real_act = "bar" if vip else act
    ok, text, offers = await execute_personal_turn(
        db, llm, cq.message.chat.id, cq.from_user.id, real_act, vip_bar=vip
    )
    if not ok:
        await cq.message.answer(f"⚠️ {text}")
        return
    await cq.message.answer(text)
    for off in offers:
        await send_pending_offer_card(cq.bot, cq.message.chat.id, off["id"])


@router.callback_query(F.data.startswith("off:"))
async def cb_pending_offer(cq: CallbackQuery) -> None:
    parts = cq.data.split(":")
    action = parts[1]
    offer_id = int(parts[2])
    rep_item_id = int(parts[3]) if len(parts) > 3 else None

    dec_map = {"acc": "accept", "dec": "decline", "avito": "avito", "rep": "replace"}
    ok, msg = await resolve_pending_offer(
        db, llm, offer_id, cq.from_user.id, dec_map.get(action, "decline"), rep_item_id
    )
    await cq.answer("Готово!" if ok else msg, show_alert=not ok)
    if ok:
        try:
            await cq.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await cq.message.answer(msg)


# ==============================================================================
# CALLBACKS: УПРАВЛЕНИЕ ТАЧКОЙ, СПУТНИЦЕЙ, ВЕЩАМИ И P2P-РЫНКОМ
# ==============================================================================
@router.callback_query(F.data.startswith("menu:assets:"))
async def cb_menu_assets(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await cq.answer("Это чужая анкета! Напиши /me.", show_alert=True)
        return
    p = await db.get_player(cq.message.chat.id, owner_id)
    if not p:
        await cq.answer("Профиль не найден.", show_alert=True)
        return

    kb = InlineKeyboardBuilder()
    comp_txt = "Нет"
    if p["companion"] in config.COMPANIONS:
        cm = config.COMPANIONS[p["companion"]]
        comp_txt = f"<b>{cm['name']}</b> (содержание {cm['upkeep']} ₽/день, риск скандала {int(cm['drama_chance']*100)}%)"
        kb.row(InlineKeyboardButton(text="💔 Расстаться со спутницей", callback_data=f"comp:breakup:{owner_id}"))

    car_txt = "Пешком"
    if p["car"] in config.CARS:
        car_m = config.CARS[p["car"]]
        car_txt = f"<b>{car_m['name']}</b> (содержание {car_m['upkeep']} ₽/день)"
        row_btns = []
        if not car_m["unique"] and car_m["cost"] > 0:
            row_btns.append(InlineKeyboardButton(text=f"♻️ Трейд-ин (+{int(car_m['cost']*0.5)}₽)", callback_data=f"car:tradein:{owner_id}"))
        if car_m["p2p_prices"]:
            row_btns.append(InlineKeyboardButton(text="🤝 Продать другу", callback_data=f"car:sell:{owner_id}"))
        if row_btns:
            kb.row(*row_btns)

    await cq.answer()
    await cq.message.answer(
        f"🔧 <b>Управление активами ({p['full_name']}):</b>\n\n"
        f"💘 Спутница: {comp_txt}\n"
        f"🚗 Тачка: {car_txt}",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("comp:breakup:"))
async def cb_comp_breakup(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await cq.answer("Не лезь в чужую личную жизнь!", show_alert=True)
        return
    await cq.answer("Оформляем расставание…")
    ok, msg = await breakup_companion(db, llm, cq.message.chat.id, owner_id)
    await cq.message.answer(msg)


@router.callback_query(F.data.startswith("car:tradein:"))
async def cb_car_tradein(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await cq.answer("Это чужая тачка!", show_alert=True)
        return
    await cq.answer("Едем к перекупам…")
    ok, msg = await tradein_car_to_bot(db, llm, cq.message.chat.id, owner_id)
    await cq.message.answer(msg if ok else f"⚠️ {msg}")


@router.callback_query(F.data.startswith("car:sell:"))
async def cb_car_sell_pick_buyer(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await cq.answer("Это чужая тачка!", show_alert=True)
        return
    players = [x for x in await db.get_chat_players(cq.message.chat.id) if x["user_id"] != owner_id]
    if not players:
        await cq.answer("В чате пока нет других игроков!", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for pl in players[:8]:
        kb.row(InlineKeyboardButton(text=pl["full_name"][:24], callback_data=f"car:sellto:{pl['user_id']}:{owner_id}"))
    await cq.answer()
    await cq.message.answer(f"🤝 <b>{cq.from_user.full_name}</b>, кому продаёшь машину?", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("car:sellto:"))
async def cb_car_sell_pick_price(cq: CallbackQuery) -> None:
    _, _, buyer_str, owner_str = cq.data.split(":")
    owner_id = int(owner_str)
    if cq.from_user.id != owner_id:
        await cq.answer("Это не твоя сделка!", show_alert=True)
        return
    p = await db.get_player(cq.message.chat.id, owner_id)
    if not p or p["car"] not in config.CARS:
        await cq.answer("У тебя нет машины.", show_alert=True)
        return
    prices = config.CARS[p["car"]]["p2p_prices"]
    kb = InlineKeyboardBuilder()
    for pr in prices:
        kb.button(text=f"{pr} ₽", callback_data=f"car:sellp:{buyer_str}:{pr}:{owner_id}")
    kb.adjust(3)
    await cq.answer()
    await cq.message.answer(f"💰 Выбери цену продажи за <b>{config.CARS[p['car']]['name']}</b>:", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("car:sellp:"))
async def cb_car_sell_confirm(cq: CallbackQuery) -> None:
    _, _, buyer_str, price_str, owner_str = cq.data.split(":")
    owner_id, buyer_id, price = int(owner_str), int(buyer_str), float(price_str)
    if cq.from_user.id != owner_id:
        await cq.answer("Это не твоя сделка!", show_alert=True)
        return
    p = await db.get_player(cq.message.chat.id, owner_id)
    buyer = await db.get_player(cq.message.chat.id, buyer_id)
    if not p or not buyer or not p["car"]:
        await cq.answer("Ошибка данных сделки.", show_alert=True)
        return

    ok, tr, err = await create_p2p_trade(db, cq.message.chat.id, owner_id, buyer_id, "car", p["car"], price)
    if not ok or not tr:
        await cq.answer(err, show_alert=True)
        return

    cname = config.CARS[p["car"]]["name"]
    kb = InlineKeyboardBuilder()
    kb.button(text=f"✅ Купить за {int(price)} ₽", callback_data=f"tr:acc:{tr['id']}")
    kb.button(text="❌ Отказаться", callback_data=f"tr:dec:{tr['id']}")
    kb.adjust(2)
    sent = await cq.message.answer(
        f"🤝 <b>Предложение о сделке!</b>\n"
        f"<b>{p['full_name']}</b> предлагает <b>{buyer['full_name']}</b> купить <b>{cname}</b> за <b>{int(price)} ₽</b>.\n"
        f"⏳ Действует 10 минут.",
        reply_markup=kb.as_markup(),
    )
    await db.set_trade_message(tr["id"], sent.message_id)
    await cq.answer("Предложение отправлено!")


@router.callback_query(F.data.startswith("menu:items:"))
async def cb_menu_items(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await cq.answer("Открой свой инвентарь через /items.", show_alert=True)
        return
    await cq.answer()
    await send_items_view(cq, cq.message.chat.id, cq.from_user.id)


@router.callback_query(F.data.startswith("useitem:"))
async def cb_use_item(cq: CallbackQuery) -> None:
    _, item_str, owner_str = cq.data.split(":")
    if cq.from_user.id != int(owner_str):
        await cq.answer("Не трогай чужие карманы!", show_alert=True)
        return
    items = await db.get_player_items(cq.message.chat.id, cq.from_user.id)
    item = next((x for x in items if x["id"] == int(item_str)), None)
    if not item:
        await cq.answer("Предмет уже использован.", show_alert=True)
        return
    if item["effect_type"] == "mental_once":
        p = await db.get_player(cq.message.chat.id, cq.from_user.id)
        await db.update_player(cq.message.chat.id, cq.from_user.id, mental=min(100.0, p["mental"] + 15.0))
        await db.delete_gm_item(item["id"])
        await cq.answer("Использовано! +15 Менталки", show_alert=True)
        await cq.message.answer(f"🧠 <b>{cq.from_user.full_name}</b> заюзал «{item['name']}» (+15 Менталки).")
    else:
        await db.activate_gm_item(item["id"])
        await cq.answer("Активировано на следующий ход/бой/ночь!", show_alert=True)
        await cq.message.answer(f"✨ <b>{cq.from_user.full_name}</b> активировал «{item['name']}»!")


@router.callback_query(F.data.startswith("item:avito:"))
async def cb_item_avito(cq: CallbackQuery) -> None:
    _, _, item_str, owner_str = cq.data.split(":")
    if cq.from_user.id != int(owner_str):
        await cq.answer("Не трогай чужой карман!", show_alert=True)
        return
    ok, msg = await sell_item_avito(db, cq.message.chat.id, cq.from_user.id, int(item_str))
    await cq.answer("Продано!" if ok else msg, show_alert=not ok)
    if ok:
        await cq.message.answer(f"<b>{cq.from_user.full_name}</b>: {msg}")


@router.callback_query(F.data.startswith("item:sell:"))
async def cb_item_sell_buyer(cq: CallbackQuery) -> None:
    _, _, item_str, owner_str = cq.data.split(":")
    owner_id = int(owner_str)
    if cq.from_user.id != owner_id:
        await cq.answer("Это чужая вещь!", show_alert=True)
        return
    players = [x for x in await db.get_chat_players(cq.message.chat.id) if x["user_id"] != owner_id]
    if not players:
        await cq.answer("В чате пока нет других игроков!", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for pl in players[:8]:
        kb.row(InlineKeyboardButton(text=pl["full_name"][:24], callback_data=f"item:sellto:{item_str}:{pl['user_id']}:{owner_id}"))
    await cq.answer()
    await cq.message.answer(f"🤝 <b>{cq.from_user.full_name}</b>, кому продаёшь вещь ГМ?", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("item:sellto:"))
async def cb_item_sell_price(cq: CallbackQuery) -> None:
    _, _, item_str, buyer_str, owner_str = cq.data.split(":")
    owner_id = int(owner_str)
    if cq.from_user.id != owner_id:
        await cq.answer("Это не твоя сделка!", show_alert=True)
        return
    it = await db.get_gm_item_by_id(int(item_str))
    if not it or it["user_id"] != owner_id:
        await cq.answer("Вещь не найдена.", show_alert=True)
        return
    prices = config.GM_ITEM_EFFECTS.get(it["effect_type"], {}).get("p2p", [150, 300, 500])
    kb = InlineKeyboardBuilder()
    for pr in prices:
        kb.button(text=f"{pr} ₽", callback_data=f"item:sellp:{item_str}:{buyer_str}:{pr}:{owner_id}")
    kb.adjust(3)
    await cq.answer()
    await cq.message.answer(f"💰 Выбери цену за «<b>{it['name']}</b>»:", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("item:sellp:"))
async def cb_item_sell_confirm(cq: CallbackQuery) -> None:
    _, _, item_str, buyer_str, price_str, owner_str = cq.data.split(":")
    owner_id, buyer_id, price = int(owner_str), int(buyer_str), float(price_str)
    if cq.from_user.id != owner_id:
        await cq.answer("Это не твоя сделка!", show_alert=True)
        return
    it = await db.get_gm_item_by_id(int(item_str))
    buyer = await db.get_player(cq.message.chat.id, buyer_id)
    if not it or not buyer:
        await cq.answer("Данные устарели.", show_alert=True)
        return

    ok, tr, err = await create_p2p_trade(db, cq.message.chat.id, owner_id, buyer_id, "gm_item", item_str, price)
    if not ok or not tr:
        await cq.answer(err, show_alert=True)
        return

    eff_lbl = config.GM_ITEM_EFFECTS.get(it["effect_type"], {}).get("label", "")
    kb = InlineKeyboardBuilder()
    kb.button(text=f"✅ Купить за {int(price)} ₽", callback_data=f"tr:acc:{tr['id']}")
    kb.button(text="❌ Отказаться", callback_data=f"tr:dec:{tr['id']}")
    kb.adjust(2)
    sent = await cq.message.answer(
        f"🤝 <b>Предложение о сделке!</b>\n"
        f"<b>{cq.from_user.full_name}</b> предлагает <b>{buyer['full_name']}</b> купить «<b>{it['name']}</b>» ({eff_lbl}) за <b>{int(price)} ₽</b>.\n"
        f"⏳ Действует 10 минут.",
        reply_markup=kb.as_markup(),
    )
    await db.set_trade_message(tr["id"], sent.message_id)
    await cq.answer("Предложение отправлено!")


@router.callback_query(F.data.startswith("tr:"))
async def cb_trade_decision(cq: CallbackQuery) -> None:
    _, dec, tid_str = cq.data.split(":")
    tid = int(tid_str)
    tr = await db.get_trade_offer(tid)
    if not tr or tr["status"] != "open":
        await cq.answer("Сделка уже неактуальна.", show_alert=True)
        return
    if cq.from_user.id != tr["buyer_id"]:
        await cq.answer("Ответить может только покупатель!", show_alert=True)
        return

    if dec == "dec":
        await db.close_trade_offer(tid, "declined")
        await cq.answer("Отклонено.")
        try:
            await cq.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await cq.message.answer(f"❌ <b>{cq.from_user.full_name}</b> отказался от покупки.")
        return

    await cq.answer("Оформляем сделку…")
    ok, msg = await accept_p2p_trade(db, llm, tid, cq.from_user.id)
    if not ok:
        await cq.message.answer(f"⚠️ {msg}")
        return
    try:
        await cq.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await cq.message.answer(msg)


# ==============================================================================
# CALLBACKS: ЛИЧНЫЕ ВЫЗОВЫ 1 НА 1
# ==============================================================================
@router.callback_query(F.data.startswith("menu:duel:"))
async def cb_duel_menu(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await cq.answer("Открой свою анкету через /me.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="🔥 Могнуть на понт", callback_data=f"dl:type:mog:{owner_id}")
    kb.button(text="🧠 Задушить (Менталка)", callback_data=f"dl:type:gaslight:{owner_id}")
    kb.button(text="🏎 Гонка на ставке", callback_data=f"dl:type:race:{owner_id}")
    kb.button(text="💘 Подкатить к спутнице", callback_data=f"dl:type:steal_comp:{owner_id}")
    kb.adjust(1)
    await cq.answer()
    await cq.message.answer(
        f"⚔️ <b>{cq.from_user.full_name}</b>, выбери формат вызова 1 на 1 (в счёт 6ч хода):",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("dl:type:"))
async def cb_duel_pick_target(cq: CallbackQuery) -> None:
    _, _, dtype, owner_str = cq.data.split(":")
    owner_id = int(owner_str)
    if cq.from_user.id != owner_id:
        await cq.answer("Это чужое меню!", show_alert=True)
        return
    players = [x for x in await db.get_chat_players(cq.message.chat.id) if x["user_id"] != owner_id]
    if not players:
        await cq.answer("В чате пока нет других игроков!", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for pl in players[:8]:
        kb.row(InlineKeyboardButton(text=pl["full_name"][:24], callback_data=f"dl:tgt:{dtype}:{pl['user_id']}:{owner_id}"))
    await cq.answer()
    await cq.message.answer(f"🎯 Кому кидаем вызов «<b>{DUEL_TITLES[dtype]}</b>»?", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("dl:tgt:"))
async def cb_duel_target_selected(cq: CallbackQuery) -> None:
    _, _, dtype, tgt_str, owner_str = cq.data.split(":")
    owner_id, tgt_id = int(owner_str), int(tgt_str)
    if cq.from_user.id != owner_id:
        await cq.answer("Это чужой вызов!", show_alert=True)
        return

    if dtype in ("mog", "race"):
        att = await db.get_player(cq.message.chat.id, owner_id)
        dfn = await db.get_player(cq.message.chat.id, tgt_id)
        if not att or not dfn:
            await cq.answer("Игрок не найден.", show_alert=True)
            return
        max_common = min(att["cash"], dfn["cash"])
        avail = [b for b in config.DUEL_BETS if b <= max_common]
        if not avail:
            await cq.answer("У кого-то из вас меньше 300 ₽ для минимальной ставки!", show_alert=True)
            return
        kb = InlineKeyboardBuilder()
        for b in avail:
            kb.button(text=f"{b} ₽", callback_data=f"dl:bet:{dtype}:{tgt_id}:{b}:{owner_id}")
        kb.adjust(2)
        await cq.answer()
        await cq.message.answer(
            f"💰 Выбери ставку для «<b>{DUEL_TITLES[dtype]}</b>» против <b>{dfn['full_name']}</b>:",
            reply_markup=kb.as_markup(),
        )
        return

    # Для gaslight и steal_comp сразу создаём вызов
    await _send_duel_challenge(cq, dtype, owner_id, tgt_id, 0.0)


@router.callback_query(F.data.startswith("dl:bet:"))
async def cb_duel_bet_selected(cq: CallbackQuery) -> None:
    _, _, dtype, tgt_str, bet_str, owner_str = cq.data.split(":")
    owner_id, tgt_id, bet = int(owner_str), int(tgt_str), float(bet_str)
    if cq.from_user.id != owner_id:
        await cq.answer("Это чужой вызов!", show_alert=True)
        return
    await _send_duel_challenge(cq, dtype, owner_id, tgt_id, bet)


async def _send_duel_challenge(
    cq: CallbackQuery, dtype: str, challenger_id: int, defender_id: int, bet: float
) -> None:
    ok, duel, err = await create_duel_challenge(
        db, cq.message.chat.id, challenger_id, defender_id, dtype, bet
    )
    if not ok or not duel:
        await cq.answer(err, show_alert=True)
        return

    att = await db.get_player(cq.message.chat.id, challenger_id)
    dfn = await db.get_player(cq.message.chat.id, defender_id)
    kb = InlineKeyboardBuilder()
    kb.button(text="🔥 Принять вызов", callback_data=f"dl:acc:{duel['id']}")
    kb.button(text="💨 Слиться", callback_data=f"dl:dec:{duel['id']}")
    kb.adjust(2)

    sent = await cq.message.answer(format_duel_card(duel, att, dfn), reply_markup=kb.as_markup())
    await db.set_duel_message(duel["id"], sent.message_id)
    await cq.answer("Вызов брошен!")


@router.callback_query(F.data.startswith("dl:acc:") | F.data.startswith("dl:dec:"))
async def cb_duel_decision(cq: CallbackQuery) -> None:
    _, act, did_str = cq.data.split(":")
    did = int(did_str)
    if act == "dec":
        ok, msg = await decline_or_expire_duel(db, did, actor_id=cq.from_user.id, expired=False)
        await cq.answer("Отклонено" if ok else msg, show_alert=not ok)
        if ok:
            try:
                await cq.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await cq.message.answer(msg)
        return

    await cq.answer("Считаем исход…")
    ok, msg = await accept_duel(db, llm, did, cq.from_user.id)
    if not ok:
        await cq.message.answer(f"⚠️ {msg}")
        return
    try:
        await cq.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await cq.message.answer(msg)


# ==============================================================================
# CALLBACKS: ЗАЙМЫ И ГЛОБАЛЬНЫЕ ИВЕНТЫ
# ==============================================================================
@router.callback_query(F.data.startswith("loan:pay:"))
async def cb_loan_pay(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await cq.answer("Это чужой микрозайм!", show_alert=True)
        return
    ok, msg = await pay_loan_manual(db, cq.message.chat.id, cq.from_user.id)
    await cq.answer(msg, show_alert=True)
    if ok:
        await cq.message.answer(f"💳 <b>{cq.from_user.full_name}</b>: {msg}")


@router.callback_query(F.data == "ev:launch")
async def cb_launch_ev(cq: CallbackQuery) -> None:
    await db.get_or_create_player(
        cq.message.chat.id, cq.from_user.id, cq.from_user.username, cq.from_user.full_name
    )
    await handle_launch_event(cq.bot, cq.message.chat.id, cq)


@router.callback_query(F.data.startswith("evpick:"))
async def cb_event_pick_target(cq: CallbackQuery) -> None:
    _, eid_str, act = cq.data.split(":")
    eid = int(eid_str)
    players = await db.get_chat_players(cq.message.chat.id)
    targets = [p for p in players if p["user_id"] != cq.from_user.id]
    if not targets:
        await cq.answer("В чате пока нет других игроков!", show_alert=True)
        return

    kb = InlineKeyboardBuilder()
    for t in targets[:8]:
        kb.row(InlineKeyboardButton(text=t["full_name"][:24], callback_data=f"evat:{eid}:{act}:{t['user_id']}"))
    lbl = "кого поддержать" if act == "support" else "кому сбить спесь (350₽)"
    await cq.answer()
    await cq.message.answer(f"<b>{cq.from_user.full_name}</b>, выбери, {lbl}:", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("eva:") | F.data.startswith("evat:"))
async def cb_event_action(cq: CallbackQuery) -> None:
    parts = cq.data.split(":")
    eid = int(parts[1])
    act = parts[2]
    target_uid = int(parts[3]) if len(parts) > 3 else None

    await db.get_or_create_player(
        cq.message.chat.id, cq.from_user.id, cq.from_user.username, cq.from_user.full_name
    )
    ok, msg, should_close = await register_event_action(
        db, cq.message.chat.id, eid, cq.from_user.id, act, target_uid
    )
    await cq.answer(msg, show_alert=not ok)
    if not ok:
        return

    ev = await db.get_event_by_id(eid)
    if ev and ev["message_id"]:
        players = await db.get_chat_players(cq.message.chat.id)
        pmap = {p["user_id"]: p for p in players}
        acts = await db.get_event_actions(eid)
        try:
            await cq.bot.edit_message_text(
                chat_id=ev["chat_id"],
                message_id=ev["message_id"],
                text=format_event_card(ev, acts, pmap),
                reply_markup=build_event_kb(ev),
            )
        except Exception:
            pass

    if should_close:
        res = await resolve_global_event(db, llm, eid)
        if res:
            c_id, summary = res
            await cq.bot.send_message(c_id, summary)


# ==============================================================================
# ФОНОВЫЙ ПЛАНИРОВЩИК (ивенты, таймауты 1 на 1 / офферов / сделок, полночь МСК)
# ==============================================================================
async def background_scheduler(bot: Bot) -> None:
    while True:
        try:
            # 1. Глобальные ивенты
            for ev in await db.get_due_events():
                res = await resolve_global_event(db, llm, ev["id"])
                if res:
                    chat_id, text = res
                    try:
                        if ev["message_id"]:
                            await bot.edit_message_reply_markup(chat_id=chat_id, message_id=ev["message_id"], reply_markup=None)
                    except Exception:
                        pass
                    await bot.send_message(chat_id, text)

            # 2. Истёкшие вызовы 1 на 1 (2 часа)
            for duel in await db.get_expired_duels():
                ok, msg = await decline_or_expire_duel(db, duel["id"], expired=True)
                if ok:
                    try:
                        if duel["message_id"]:
                            await bot.edit_message_reply_markup(chat_id=duel["chat_id"], message_id=duel["message_id"], reply_markup=None)
                    except Exception:
                        pass
                    try:
                        await bot.send_message(duel["chat_id"], msg)
                    except Exception:
                        pass

            # 3. Истёкшие предложения дропов (10 мин)
            for off in await db.get_expired_offers():
                await db.close_pending_offer(off["id"], "expired")
                try:
                    if off["message_id"]:
                        await bot.edit_message_reply_markup(chat_id=off["chat_id"], message_id=off["message_id"], reply_markup=None)
                except Exception:
                    pass

            # 4. Истёкшие P2P-сделки (10 мин)
            for tr in await db.get_expired_trades():
                await db.close_trade_offer(tr["id"], "expired")
                try:
                    if tr["message_id"]:
                        await bot.edit_message_reply_markup(chat_id=tr["chat_id"], message_id=tr["message_id"], reply_markup=None)
                except Exception:
                    pass

            # 5. Полуночный тик 00:00 МСК
            for ch in await db.get_all_chats():
                digest = await run_midnight_tick(db, ch["chat_id"])
                if digest:
                    try:
                        await bot.send_message(ch["chat_id"], digest)
                    except Exception as exc:
                        logger.warning("Failed midnight send to %s: %s", ch["chat_id"], exc)
        except Exception as exc:
            logger.exception("Scheduler loop error: %s", exc)

        await asyncio.sleep(30)


async def main() -> None:
    if not config.BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в .env / переменных окружения!")

    await db.init()
    bot = Bot(
        token=config.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)

    sched_task = asyncio.create_task(background_scheduler(bot))
    logger.info("ПГТ-бот запущен!")
    try:
        await dp.start_polling(bot)
    finally:
        sched_task.cancel()
        await llm.close()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())