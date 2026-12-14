import asyncio
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    CallbackQuery,
    InlineKeyboardButton,
    Message,
)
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

# Отслеживаем последнее открытое окно меню каждого игрока: (chat_id, user_id) -> message_id
ACTIVE_MENUS: Dict[Tuple[int, int], int] = {}


# ==============================================================================
# УТИЛИТЫ АНТИСПАМА И БЕЗОПАСНОГО РЕДАКТИРОВАНИЯ
# ==============================================================================
async def safe_answer(
    cq: CallbackQuery, text: Optional[str] = None, show_alert: bool = False
) -> None:
    """Безопасный ответ на callback (не падает при query is too old)."""
    try:
        await cq.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest:
        pass
    except Exception as exc:
        logger.debug("cq.answer error: %s", exc)


async def safe_delete(bot: Bot, chat_id: int, message_id: Optional[int]) -> None:
    if not message_id:
        return
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


def delete_later(bot: Bot, chat_id: int, message_id: int, delay: int = 25) -> None:
    async def _worker() -> None:
        await asyncio.sleep(delay)
        await safe_delete(bot, chat_id, message_id)

    asyncio.create_task(_worker())


async def delete_cmd_in_group(message: Message) -> None:
    """Удаляет команду пользователя в групповом чате, чтобы не засорять ленту."""
    if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        await safe_delete(message.bot, message.chat.id, message.message_id)


async def replace_active_menu(
    bot: Bot, chat_id: int, user_id: int, new_msg_id: int
) -> None:
    """Удаляет предыдущую открытую анкету/меню этого же игрока в чате."""
    old_id = ACTIVE_MENUS.get((chat_id, user_id))
    if old_id and old_id != new_msg_id:
        await safe_delete(bot, chat_id, old_id)
    ACTIVE_MENUS[(chat_id, user_id)] = new_msg_id


def detach_active_menu(chat_id: int, user_id: int, msg_id: Optional[int] = None) -> None:
    key = (chat_id, user_id)
    if key in ACTIVE_MENUS and (msg_id is None or ACTIVE_MENUS[key] == msg_id):
        ACTIVE_MENUS.pop(key, None)


async def safe_edit_message(
    msg: Message, text: str, reply_markup: Any = None
) -> Message:
    try:
        await msg.edit_text(text, reply_markup=reply_markup)
        return msg
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return msg
    except Exception:
        pass
    return await msg.answer(text, reply_markup=reply_markup, disable_notification=True)


async def send_temp(
    target: Message, text: str, delay: int = 20
) -> None:
    sent = await target.answer(text, disable_notification=True)
    delete_later(target.bot, target.chat.id, sent.message_id, delay=delay)


# ==============================================================================
# КОМПАКТНАЯ АНКЕТА И КЛАВИАТУРЫ (РЕЖИМ ОДНОГО ОКНА)
# ==============================================================================
async def render_profile_text(chat_id: int, p: Dict[str, Any]) -> str:
    rank_num, rank_title, next_th = get_rank_info(p["status"])
    m_zone, _, _ = mental_zone_info(p["mental"])
    items = await db.get_player_items(chat_id, p["user_id"])
    eff_v = get_effective_vibe(p, items)

    comp_name = config.COMPANIONS[p["companion"]]["name"] if p["companion"] in config.COMPANIONS else "Нет"
    car_name = config.CARS[p["car"]]["name"] if p["car"] in config.CARS else "Пешком"
    cd_left = (p["last_personal_at"] + config.PERSONAL_TURN_CD) - time.time()
    cd_str = f"⏳ {format_cd(cd_left)}" if cd_left > 0 else "✅"

    prog = f"{int(p['status'])}/{next_th}" if next_th else f"{int(p['status'])} МАКС"
    vibe_str = f"{p['vibe']:.0f}→{eff_v:.0f}" if abs(eff_v - p["vibe"]) >= 0.5 else f"{p['vibe']:.0f}"

    lines = [
        f"🪪 <b>{p['full_name']}</b> — Р{rank_num} {rank_title}",
        f"👑 {prog} | 💵 {int(p['cash'])}₽ | ⚡ {vibe_str} | 🧠 {int(p['mental'])} ({m_zone})",
        f"💘 {comp_name} | 🚗 {car_name} | 🎒 {len(items)}/{get_max_gm_slots(p['status'])} | Ход {cd_str}",
    ]
    extras: List[str] = []
    if p["badge"] and p["badge_until"] > time.time():
        extras.append(f"🏷 <i>{p['badge']}</i>")
    if p["loan_debt"] > 0:
        days_left = max(1, config.LOAN_TERM_DAYS - int(p["loan_days"]))
        extras.append(f"💳 Долг {int(p['loan_debt'])}₽ (~{days_left}д)")
    if p["duel_shield_until"] > time.time():
        extras.append(f"🛡 Щит {format_cd(p['duel_shield_until'] - time.time())}")
    if extras:
        lines.append(" | ".join(extras))
    if is_moscow_ready(p):
        lines.append("🚄 <b>Готов к переезду в Москву!</b>")
    return "\n".join(lines)


def build_profile_kb(p: Dict[str, Any]) -> Any:
    rank_num, _, _ = get_rank_info(p["status"])
    vibe_cost = int(250 + 6 * p["vibe"])
    bar_label = "🍺 Бар (250₽)" if p["cash"] >= 250 else "🪑 Лавочка (0₽)"
    uid = p["user_id"]

    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="💼 Темка (кэш)", callback_data=f"act:temka:{uid}"),
        InlineKeyboardButton(text=f"💪 Форма ({vibe_cost}₽)", callback_data=f"act:vibe:{uid}"),
    )
    if rank_num >= 3:
        kb.row(
            InlineKeyboardButton(text=bar_label, callback_data=f"act:bar:{uid}"),
            InlineKeyboardButton(text="🍸 VIP-бар (700₽)", callback_data=f"act:vipbar:{uid}"),
        )
        kb.row(
            InlineKeyboardButton(text="🎲 Движ", callback_data=f"act:dvizh:{uid}"),
            InlineKeyboardButton(text="⚔️ Вызов 1 на 1", callback_data=f"menu:duel:{uid}"),
        )
    else:
        kb.row(
            InlineKeyboardButton(text=bar_label, callback_data=f"act:bar:{uid}"),
            InlineKeyboardButton(text="🎲 Движ", callback_data=f"act:dvizh:{uid}"),
        )
        kb.row(
            InlineKeyboardButton(text="⚔️ Вызов 1 на 1", callback_data=f"menu:duel:{uid}"),
        )

    kb.row(
        InlineKeyboardButton(text="🎒 Вещи ГМ", callback_data=f"menu:items:{uid}"),
        InlineKeyboardButton(text="🚗 Активы", callback_data=f"menu:assets:{uid}"),
    )
    if p["loan_debt"] > 0:
        kb.row(
            InlineKeyboardButton(
                text=f"💳 Погасить долг ({int(p['loan_debt'])}₽)",
                callback_data=f"loan:pay:{uid}",
            )
        )
    kb.row(
        InlineKeyboardButton(text="📢 Ивент", callback_data=f"ev:launch:{uid}"),
        InlineKeyboardButton(text="✖️ Закрыть", callback_data=f"menu:close:{uid}"),
    )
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


async def build_items_view(chat_id: int, user_id: int) -> Tuple[str, Any]:
    items = await db.get_player_items(chat_id, user_id)
    kb = InlineKeyboardBuilder()
    if not items:
        text = "🎒 <b>Вещи ГМ:</b> пусто.\nХоди в «🎲 Движ», чтобы находить расходники и постоянные пассивки."
    else:
        lines = ["🎒 <b>Твои вещи от ГМ:</b>"]
        for it in items:
            eff_meta = config.GM_ITEM_EFFECTS.get(it["effect_type"], {"label": it["effect_type"], "avito": 150})
            if it["consumable"]:
                state = "⚡ активен" if it["active"] else "📦 расходник"
            else:
                state = "♾ пассив"
            lines.append(f"• <b>{it['name']}</b> [{state}] — {eff_meta['label']}\n  <i>{it['description']}</i>")
            if it["consumable"] and not it["active"]:
                kb.row(InlineKeyboardButton(text=f"✨ Юзнуть: {it['name'][:18]}", callback_data=f"useitem:{it['id']}:{user_id}"))
            if not (it["consumable"] and it["active"]):
                kb.row(
                    InlineKeyboardButton(text=f"📦 Авито +{eff_meta['avito']}₽", callback_data=f"item:avito:{it['id']}:{user_id}"),
                    InlineKeyboardButton(text="🤝 Продать", callback_data=f"item:sell:{it['id']}:{user_id}"),
                )
        text = "\n".join(lines)

    kb.row(
        InlineKeyboardButton(text="⬅️ В анкету", callback_data=f"menu:home:{user_id}"),
        InlineKeyboardButton(text="✖️ Закрыть", callback_data=f"menu:close:{user_id}"),
    )
    return text, kb.as_markup()


async def build_assets_view(chat_id: int, user_id: int) -> Tuple[str, Any]:
    p = await db.get_player(chat_id, user_id)
    kb = InlineKeyboardBuilder()
    if not p:
        return "Профиль не найден.", kb.as_markup()

    comp_txt = "Нет"
    if p["companion"] in config.COMPANIONS:
        cm = config.COMPANIONS[p["companion"]]
        comp_txt = f"<b>{cm['name']}</b> ({cm['upkeep']}₽/д, риск скандала {int(cm['drama_chance']*100)}%)"
        kb.row(InlineKeyboardButton(text="💔 Расстаться со спутницей", callback_data=f"comp:breakup:{user_id}"))

    car_txt = "Пешком"
    if p["car"] in config.CARS:
        car_m = config.CARS[p["car"]]
        car_txt = f"<b>{car_m['name']}</b> ({car_m['upkeep']}₽/д)"
        row_btns = []
        if not car_m["unique"] and car_m["cost"] > 0:
            row_btns.append(InlineKeyboardButton(text=f"♻️ Трейд-ин +{int(car_m['cost']*0.5)}₽", callback_data=f"car:tradein:{user_id}"))
        if car_m["p2p_prices"]:
            row_btns.append(InlineKeyboardButton(text="🤝 Продать другу", callback_data=f"car:sell:{user_id}"))
        if row_btns:
            kb.row(*row_btns)

    kb.row(
        InlineKeyboardButton(text="⬅️ В анкету", callback_data=f"menu:home:{user_id}"),
        InlineKeyboardButton(text="✖️ Закрыть", callback_data=f"menu:close:{user_id}"),
    )
    text = (
        f"🚗 <b>Активы ({p['full_name']}):</b>\n"
        f"💘 Спутница: {comp_txt}\n"
        f"🚗 Тачка: {car_txt}"
    )
    return text, kb.as_markup()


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
        cost_txt = f"вход {meta['cost']}₽" if meta["cost"] > 0 else "бесплатно"
        up_txt = f", {meta['upkeep']}₽/д" if meta["upkeep"] > 0 else ""
        warn_txt = ""
        if p["companion"] in config.COMPANIONS:
            old_m = config.COMPANIONS[p["companion"]]
            warn_txt = f"\n⚠️ Бывшая ({old_m['name']}) уйдёт (скандал {int(old_m['drama_chance']*100)}%)."
        text = (
            f"💘 <b>{p['full_name']}</b> — знакомство: <b>{meta['name']}</b> ({cost_txt}{up_txt}).{warn_txt}\n"
            f"⏳ Выбор 10 мин."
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
        ti_txt = f" (трейд-ин -{tradein}₽)" if tradein > 0 else ""
        text = (
            f"🚗 <b>{p['full_name']}</b> — вариант на колёса: <b>{meta['name']}</b> за <b>{final_cost}₽</b>{ti_txt}, {meta['upkeep']}₽/д.\n"
            f"⏳ Выбор 10 мин."
        )
        kb.button(text=f"✅ Пересесть ({final_cost}₽)", callback_data=f"off:acc:{offer_id}")
        kb.button(text="❌ Отказаться", callback_data=f"off:dec:{offer_id}")
        kb.adjust(2)

    elif otype == "gm_item":
        cur_items = await db.get_player_items(chat_id, p["user_id"])
        text = (
            f"🎒 <b>{p['full_name']}</b> — карманы полны!\n"
            f"Находка: <b>{payload['name']}</b> ({payload['label']}) — <i>{payload['description']}</i>\n"
            f"Замени слот или слей на Авито (⏳ 10 мин):"
        )
        for it in cur_items:
            kb.button(text=f"♻️ Вместо: {it['name'][:18]}", callback_data=f"off:rep:{offer_id}:{it['id']}")
        kb.button(text=f"📦 Авито +{payload['avito']}₽", callback_data=f"off:avito:{offer_id}")
        kb.adjust(1)
    else:
        return

    sent = await bot.send_message(chat_id, text, reply_markup=kb.as_markup(), disable_notification=True)
    await db.set_pending_offer_message(offer_id, sent.message_id)


# ==============================================================================
# КОМАНДЫ
# ==============================================================================
@router.message(Command("start", "help"))
async def cmd_help(message: Message) -> None:
    await delete_cmd_in_group(message)
    uid = message.from_user.id if message.from_user else 0
    kb = InlineKeyboardBuilder()
    kb.button(text="✖️ Закрыть", callback_data=f"menu:close:{uid}")
    text = (
        "🏘 <b>Симулятор ПГТ</b>\n"
        "• /me (или /хата) — анкета, ход (КД 6ч), 1 на 1, активы\n"
        "• /event — общий ивент чата (1ч, мин. 3 чел., КД 6ч)\n"
        "• /top — рейтинг ПГТ и владельцы ★ уников\n"
        "• /items — вещи ГМ (расходники и пассивки)\n"
        "• /loan — микрозайм и погашение\n"
        "🎯 Цель: <b>12 000 Статуса, 15 000₽, 75 Вайба</b> → Москва."
    )
    await message.answer(text, reply_markup=kb.as_markup(), disable_notification=True)


@router.message(Command("me", "хата"))
async def cmd_me(message: Message) -> None:
    if not message.from_user:
        return
    await delete_cmd_in_group(message)
    p = await db.get_or_create_player(
        message.chat.id, message.from_user.id, message.from_user.username, message.from_user.full_name
    )
    text = await render_profile_text(message.chat.id, p)
    sent = await message.answer(text, reply_markup=build_profile_kb(p), disable_notification=True)
    await replace_active_menu(message.bot, message.chat.id, message.from_user.id, sent.message_id)


@router.message(Command("top"))
async def cmd_top(message: Message) -> None:
    await delete_cmd_in_group(message)
    players = await db.get_chat_players(message.chat.id)
    if not players:
        await send_temp(message, "В ПГТ пока пусто. Напиши /me, чтобы заселиться!")
        return

    lines = ["🏆 <b>Топ ПГТ:</b>"]
    medals = ["🥇", "🥈", "🥉"]
    for idx, p in enumerate(players[:15]):
        m = medals[idx] if idx < 3 else f"{idx + 1}."
        r_num, _, _ = get_rank_info(p["status"])
        tags = ""
        if p["companion"] == "chist":
            tags += "★💘"
        if p["car"] == "vesta":
            tags += "★🚗"
        tag_s = f" {tags}" if tags else ""
        lines.append(
            f"{m} <b>{p['full_name']}</b>{tag_s} — {int(p['status'])} Ст. (Р{r_num}, {int(p['cash'])}₽)"
        )

    u_parts = []
    for key, label in (("chist", "★Чистюлька"), ("vesta", "★Vesta")):
        own = await db.get_unique_owner(message.chat.id, key)
        if own["owner_user_id"]:
            op = await db.get_player(message.chat.id, own["owner_user_id"])
            oname = op["full_name"] if op else "?"
        else:
            oname = "свободна"
        u_parts.append(f"{label}: <b>{oname}</b>")
    lines.append(" | ".join(u_parts))

    uid = message.from_user.id if message.from_user else 0
    kb = InlineKeyboardBuilder()
    kb.button(text="✖️ Закрыть", callback_data=f"menu:close:{uid}")
    await message.answer("\n".join(lines), reply_markup=kb.as_markup(), disable_notification=True)


@router.message(Command("items"))
async def cmd_items(message: Message) -> None:
    if not message.from_user:
        return
    await delete_cmd_in_group(message)
    await db.get_or_create_player(
        message.chat.id, message.from_user.id, message.from_user.username, message.from_user.full_name
    )
    text, markup = await build_items_view(message.chat.id, message.from_user.id)
    sent = await message.answer(text, reply_markup=markup, disable_notification=True)
    await replace_active_menu(message.bot, message.chat.id, message.from_user.id, sent.message_id)


@router.message(Command("loan"))
async def cmd_loan(message: Message) -> None:
    if not message.from_user:
        return
    await delete_cmd_in_group(message)
    p = await db.get_or_create_player(
        message.chat.id, message.from_user.id, message.from_user.username, message.from_user.full_name
    )
    if p["loan_debt"] <= 0:
        await send_temp(
            message,
            "💳 Долгов нет. Микрозайм (до 3200₽, +25%, +8%/д, 4 суток) доступен с 5 ранга в ивенте за ★ уник.",
            delay=25,
        )
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="💸 Погасить из кэша", callback_data=f"loan:pay:{p['user_id']}")
    kb.button(text="✖️ Закрыть", callback_data=f"menu:close:{p['user_id']}")
    kb.adjust(2)
    sent = await message.answer(
        f"💳 <b>Микрозайм ({p['full_name']}):</b> долг <b>{int(p['loan_debt'])}₽</b> "
        f"(сутки {p['loan_days']}/{config.LOAN_TERM_DAYS}, автосписание 40% с дохода).",
        reply_markup=kb.as_markup(),
        disable_notification=True,
    )
    await replace_active_menu(message.bot, message.chat.id, message.from_user.id, sent.message_id)


@router.message(Command("event"))
async def cmd_event(message: Message) -> None:
    if not message.from_user:
        return
    await delete_cmd_in_group(message)
    await db.get_or_create_player(
        message.chat.id, message.from_user.id, message.from_user.username, message.from_user.full_name
    )
    await handle_launch_event(message.bot, message.chat.id, message)


@router.message(Command("debug_llm"))
async def cmd_debug_llm(message: Message) -> None:
    await delete_cmd_in_group(message)
    t0 = time.perf_counter()
    res = await llm._ask_json(
        'Верни строго JSON {"ok": true, "ping": "pong"}',
        "Проверка связи",
        max_tokens=40,
    )
    ms = int((time.perf_counter() - t0) * 1000)
    llm_status = f"✅ OK ({ms} мс)" if res else f"⚠️ Ошибка / фолбэк ({ms} мс)"
    await send_temp(
        message,
        f"🛠 <b>Диагностика</b>\n"
        f"• БД: <b>{db.backend_name}</b>\n"
        f"• Модель: <code>{config.GIGACHAT_MODEL}</code> ({llm_status})\n"
        f"• Твой ID: <code>{message.from_user.id if message.from_user else 0}</code>",
        delay=40,
    )


@router.message(Command("restore"))
async def cmd_restore(message: Message) -> None:
    if not message.from_user:
        return
    if config.ADMIN_ID == 0:
        await send_temp(
            message,
            f"⚠️ Добавь на BotHost переменную <code>ADMIN_ID={message.from_user.id}</code>.",
            delay=30,
        )
        return
    if message.from_user.id != config.ADMIN_ID:
        await send_temp(message, "⛔ Команда доступна только администратору бота.", delay=15)
        return
    if not message.reply_to_message or not message.reply_to_message.from_user:
        await send_temp(
            message,
            "Ответь (reply) на сообщение игрока: <code>/restore статус кэш вайб менталка [спутница] [тачка]</code>",
            delay=30,
        )
        return
    if message.reply_to_message.from_user.is_bot:
        await send_temp(message, "⚠️ Ты ответил на сообщение бота! Сделай reply на сообщение самого игрока.", delay=20)
        return

    parts = [tok.strip("[]") for tok in (message.text or "").split()[1:]]
    if len(parts) < 4:
        await send_temp(message, "Нужно минимум 4 числа: <code>/restore статус кэш вайб менталка [спутница] [тачка]</code>", delay=25)
        return

    try:
        st = max(0.0, float(parts[0]))
        cash = max(0.0, float(parts[1]))
        vibe = max(1.0, float(parts[2]))
        mental = max(0.0, min(100.0, float(parts[3])))
    except ValueError:
        await send_temp(message, "Статус, кэш, вайб и менталка должны быть числами.", delay=20)
        return

    target = message.reply_to_message.from_user
    upd: Dict[str, Any] = {"status": st, "cash": cash, "vibe": vibe, "mental": mental}

    if len(parts) >= 5:
        c_key = parts[4].lower()
        if c_key == "none":
            upd["companion"] = None
        elif c_key in config.COMPANIONS:
            upd["companion"] = c_key
        else:
            await send_temp(message, f"Неизвестная спутница: {c_key}", delay=20)
            return

    if len(parts) >= 6:
        car_key = parts[5].lower()
        if car_key == "none":
            upd["car"] = None
        elif car_key in config.CARS:
            upd["car"] = car_key
        else:
            await send_temp(message, f"Неизвестная тачка: {car_key}", delay=20)
            return

    p = await db.get_or_create_player(message.chat.id, target.id, target.username, target.full_name)
    if upd.get("companion") == "chist":
        await db.set_unique_owner(message.chat.id, "chist", target.id)
    if upd.get("car") == "vesta":
        await db.set_unique_owner(message.chat.id, "vesta", target.id)

    await db.update_player(message.chat.id, target.id, **upd)
    await delete_cmd_in_group(message)
    await send_temp(
        message,
        f"✅ <b>{p['full_name']}</b> восстановлен: Ст.{int(st)}, {int(cash)}₽, Вайб {vibe:.1f}, Мент.{int(mental)}.",
        delay=30,
    )


async def handle_launch_event(bot: Bot, chat_id: int, reply_target: Any) -> None:
    # Быстрая проверка КД до отправки сообщений в чат
    state = await db.ensure_chat(chat_id)
    now = time.time()
    open_ev = await db.get_open_event(chat_id)
    if open_ev:
        err = f"Уже идёт «{open_ev['title']}» (осталось {format_cd(open_ev['closes_at'] - now)})."
        if isinstance(reply_target, CallbackQuery):
            await safe_answer(reply_target, err, show_alert=True)
        else:
            await send_temp(reply_target, f"⚠️ {err}")
        return
    if now < state["next_event_at"]:
        err = f"Следующий ивент доступен через {format_cd(state['next_event_at'] - now)}."
        if isinstance(reply_target, CallbackQuery):
            await safe_answer(reply_target, err, show_alert=True)
        else:
            await send_temp(reply_target, f"⚠️ {err}")
        return

    target_msg = reply_target.message if isinstance(reply_target, CallbackQuery) else reply_target
    if isinstance(reply_target, CallbackQuery):
        await safe_answer(reply_target, "⏳ Запускаем ивент…")

    placeholder = await target_msg.answer("⏳ <i>Придумываем событие ПГТ…</i>", disable_notification=True)
    ok, ev, err = await launch_global_event(db, llm, chat_id)
    if not ok or not ev:
        await safe_edit_message(placeholder, f"⚠️ {err}")
        delete_later(bot, chat_id, placeholder.message_id, delay=20)
        return

    players = await db.get_chat_players(chat_id)
    pmap = {p["user_id"]: p for p in players}
    card = format_event_card(ev, [], pmap)
    sent = await safe_edit_message(placeholder, card, reply_markup=build_event_kb(ev))
    await db.set_event_message_id(ev["id"], sent.message_id)


# ==============================================================================
# CALLBACKS: НАВИГАЦИЯ ОДНОГО ОКНА И ЛИЧНЫЙ ХОД
# ==============================================================================
@router.callback_query(F.data.startswith("menu:home:"))
async def cb_menu_home(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это чужое меню! Напиши /me.", show_alert=True)
        return
    await safe_answer(cq)
    p = await db.get_player(cq.message.chat.id, owner_id)
    if not p:
        return
    text = await render_profile_text(cq.message.chat.id, p)
    await safe_edit_message(cq.message, text, reply_markup=build_profile_kb(p))


@router.callback_query(F.data.startswith("menu:close:"))
async def cb_menu_close(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if owner_id != 0 and cq.from_user.id != owner_id:
        await safe_answer(cq, "Закрыть может только владелец меню.", show_alert=True)
        return
    await safe_answer(cq)
    detach_active_menu(cq.message.chat.id, cq.from_user.id, cq.message.message_id)
    await safe_delete(cq.bot, cq.message.chat.id, cq.message.message_id)


@router.callback_query(F.data.startswith("act:"))
async def cb_personal_action(cq: CallbackQuery) -> None:
    _, act, owner_str = cq.data.split(":")
    owner_id = int(owner_str)
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это чужая анкета! Открой свою через /me.", show_alert=True)
        return

    # Быстрая предварительная проверка, чтобы не перерисовывать анкету при КД/нехватке кэша
    p = await db.get_player(cq.message.chat.id, owner_id)
    if not p:
        await safe_answer(cq, "Напиши /me.", show_alert=True)
        return
    left = (p["last_personal_at"] + config.PERSONAL_TURN_CD) - time.time()
    if left > 0:
        await safe_answer(cq, f"Передохни! Следующий ход через {format_cd(left)}.", show_alert=True)
        return
    vibe_cost = int(250 + 6 * p["vibe"])
    if act == "vibe" and p["cash"] < vibe_cost:
        await safe_answer(cq, f"На форму нужно {vibe_cost}₽, у тебя {int(p['cash'])}₽.", show_alert=True)
        return
    if act == "vipbar":
        r_num, _, _ = get_rank_info(p["status"])
        if r_num < 3:
            await safe_answer(cq, "VIP-бар открывается с 3-го ранга.", show_alert=True)
            return
        if p["cash"] < 700:
            await safe_answer(cq, f"На VIP-бар нужно 700₽, у тебя {int(p['cash'])}₽.", show_alert=True)
            return

    await safe_answer(cq, "⏳ Считаем ход…")
    # Превращаем саму карточку анкеты в ход (в чате остаётся 1 сообщение вместо 3!)
    detach_active_menu(cq.message.chat.id, owner_id, cq.message.message_id)
    await safe_edit_message(cq.message, f"⏳ <b>{cq.from_user.full_name}</b> пошёл на дело…")

    vip = act == "vipbar"
    real_act = "bar" if vip else act
    ok, text, offers = await execute_personal_turn(
        db, llm, cq.message.chat.id, owner_id, real_act, vip_bar=vip
    )
    if not ok:
        kb = InlineKeyboardBuilder()
        kb.button(text="⬅️ В анкету", callback_data=f"menu:home:{owner_id}")
        await safe_edit_message(cq.message, f"⚠️ {text}", reply_markup=kb.as_markup())
        ACTIVE_MENUS[(cq.message.chat.id, owner_id)] = cq.message.message_id
        return

    await safe_edit_message(cq.message, text, reply_markup=None)
    for off in offers:
        await send_pending_offer_card(cq.bot, cq.message.chat.id, off["id"])


@router.callback_query(F.data.startswith("off:"))
async def cb_pending_offer(cq: CallbackQuery) -> None:
    parts = cq.data.split(":")
    action = parts[1]
    offer_id = int(parts[2])
    rep_item_id = int(parts[3]) if len(parts) > 3 else None

    await safe_answer(cq, "⏳ Обрабатываем…")
    dec_map = {"acc": "accept", "dec": "decline", "avito": "avito", "rep": "replace"}
    ok, msg = await resolve_pending_offer(
        db, llm, offer_id, cq.from_user.id, dec_map.get(action, "decline"), rep_item_id
    )
    if not ok:
        await safe_answer(cq, msg, show_alert=True)
        return
    if action == "dec":
        # Отказ от дропа удаляем из чата сразу, чтобы не мусорить
        await safe_delete(cq.bot, cq.message.chat.id, cq.message.message_id)
        return
    await safe_edit_message(cq.message, msg, reply_markup=None)


# ==============================================================================
# CALLBACKS: АКТИВЫ, ВЕЩИ ГМ И P2P-РЫНОК (ВСЁ В ОДНОМ ОКНЕ)
# ==============================================================================
@router.callback_query(F.data.startswith("menu:assets:"))
async def cb_menu_assets(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это чужая анкета! Напиши /me.", show_alert=True)
        return
    await safe_answer(cq)
    text, markup = await build_assets_view(cq.message.chat.id, owner_id)
    await safe_edit_message(cq.message, text, reply_markup=markup)


@router.callback_query(F.data.startswith("comp:breakup:"))
async def cb_comp_breakup(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Не лезь в чужую личную жизнь!", show_alert=True)
        return
    await safe_answer(cq, "Оформляем расставание…")
    detach_active_menu(cq.message.chat.id, owner_id, cq.message.message_id)
    ok, msg = await breakup_companion(db, llm, cq.message.chat.id, owner_id)
    await safe_edit_message(cq.message, msg if ok else f"⚠️ {msg}", reply_markup=None)


@router.callback_query(F.data.startswith("car:tradein:"))
async def cb_car_tradein(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это чужая тачка!", show_alert=True)
        return
    await safe_answer(cq, "Едем к перекупам…")
    detach_active_menu(cq.message.chat.id, owner_id, cq.message.message_id)
    ok, msg = await tradein_car_to_bot(db, llm, cq.message.chat.id, owner_id)
    await safe_edit_message(cq.message, msg if ok else f"⚠️ {msg}", reply_markup=None)


@router.callback_query(F.data.startswith("car:sell:"))
async def cb_car_sell_pick_buyer(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это чужая тачка!", show_alert=True)
        return
    players = [x for x in await db.get_chat_players(cq.message.chat.id) if x["user_id"] != owner_id]
    if not players:
        await safe_answer(cq, "В чате пока нет других игроков!", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for pl in players[:8]:
        kb.button(text=pl["full_name"][:20], callback_data=f"car:sellto:{pl['user_id']}:{owner_id}")
    kb.adjust(2)
    kb.row(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"menu:assets:{owner_id}"))
    await safe_answer(cq)
    await safe_edit_message(cq.message, f"🤝 <b>{cq.from_user.full_name}</b>, кому продаёшь машину?", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("car:sellto:"))
async def cb_car_sell_pick_price(cq: CallbackQuery) -> None:
    _, _, buyer_str, owner_str = cq.data.split(":")
    owner_id = int(owner_str)
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это не твоя сделка!", show_alert=True)
        return
    p = await db.get_player(cq.message.chat.id, owner_id)
    if not p or p["car"] not in config.CARS:
        await safe_answer(cq, "У тебя нет машины.", show_alert=True)
        return
    prices = config.CARS[p["car"]]["p2p_prices"]
    kb = InlineKeyboardBuilder()
    for pr in prices:
        kb.button(text=f"{pr}₽", callback_data=f"car:sellp:{buyer_str}:{pr}:{owner_id}")
    kb.adjust(3)
    kb.row(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"car:sell:{owner_id}"))
    await safe_answer(cq)
    await safe_edit_message(cq.message, f"💰 Цена за <b>{config.CARS[p['car']]['name']}</b>:", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("car:sellp:"))
async def cb_car_sell_confirm(cq: CallbackQuery) -> None:
    _, _, buyer_str, price_str, owner_str = cq.data.split(":")
    owner_id, buyer_id, price = int(owner_str), int(buyer_str), float(price_str)
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это не твоя сделка!", show_alert=True)
        return
    p = await db.get_player(cq.message.chat.id, owner_id)
    buyer = await db.get_player(cq.message.chat.id, buyer_id)
    if not p or not buyer or not p["car"]:
        await safe_answer(cq, "Ошибка данных сделки.", show_alert=True)
        return

    ok, tr, err = await create_p2p_trade(db, cq.message.chat.id, owner_id, buyer_id, "car", p["car"], price)
    if not ok or not tr:
        await safe_answer(cq, err, show_alert=True)
        return

    await safe_answer(cq, "Предложение выставлено!")
    detach_active_menu(cq.message.chat.id, owner_id, cq.message.message_id)
    cname = config.CARS[p["car"]]["name"]
    kb = InlineKeyboardBuilder()
    kb.button(text=f"✅ Купить ({int(price)}₽)", callback_data=f"tr:acc:{tr['id']}")
    kb.button(text="❌ Отказаться", callback_data=f"tr:dec:{tr['id']}")
    kb.adjust(2)
    # Превращаем текущее окно в карточку сделки — 0 лишних сообщений!
    sent = await safe_edit_message(
        cq.message,
        f"🤝 <b>Сделка:</b> <b>{p['full_name']}</b> → <b>{buyer['full_name']}</b>\n"
        f"Товар: <b>{cname}</b> за <b>{int(price)}₽</b> (⏳ 10 мин).",
        reply_markup=kb.as_markup(),
    )
    await db.set_trade_message(tr["id"], sent.message_id)


@router.callback_query(F.data.startswith("menu:items:"))
async def cb_menu_items(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Открой свой инвентарь через /items.", show_alert=True)
        return
    await safe_answer(cq)
    text, markup = await build_items_view(cq.message.chat.id, owner_id)
    await safe_edit_message(cq.message, text, reply_markup=markup)


@router.callback_query(F.data.startswith("useitem:"))
async def cb_use_item(cq: CallbackQuery) -> None:
    _, item_str, owner_str = cq.data.split(":")
    owner_id = int(owner_str)
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Не трогай чужие карманы!", show_alert=True)
        return
    items = await db.get_player_items(cq.message.chat.id, owner_id)
    item = next((x for x in items if x["id"] == int(item_str)), None)
    if not item:
        await safe_answer(cq, "Предмет уже использован.", show_alert=True)
        return
    if item["effect_type"] == "mental_once":
        p = await db.get_player(cq.message.chat.id, owner_id)
        await db.update_player(cq.message.chat.id, owner_id, mental=min(100.0, p["mental"] + 15.0))
        await db.delete_gm_item(item["id"])
        await safe_answer(cq, f"Заюзал «{item['name']}»: +15 Менталки!", show_alert=True)
    else:
        await db.activate_gm_item(item["id"])
        await safe_answer(cq, f"«{item['name']}» активирован на следующий ход/бой!", show_alert=True)
    text, markup = await build_items_view(cq.message.chat.id, owner_id)
    await safe_edit_message(cq.message, text, reply_markup=markup)


@router.callback_query(F.data.startswith("item:avito:"))
async def cb_item_avito(cq: CallbackQuery) -> None:
    _, _, item_str, owner_str = cq.data.split(":")
    owner_id = int(owner_str)
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Не трогай чужой карман!", show_alert=True)
        return
    ok, msg = await sell_item_avito(db, cq.message.chat.id, owner_id, int(item_str))
    clean_alert = msg.replace("<b>", "").replace("</b>", "")
    await safe_answer(cq, clean_alert, show_alert=True)
    if ok:
        text, markup = await build_items_view(cq.message.chat.id, owner_id)
        await safe_edit_message(cq.message, text, reply_markup=markup)


@router.callback_query(F.data.startswith("item:sell:"))
async def cb_item_sell_buyer(cq: CallbackQuery) -> None:
    _, _, item_str, owner_str = cq.data.split(":")
    owner_id = int(owner_str)
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это чужая вещь!", show_alert=True)
        return
    players = [x for x in await db.get_chat_players(cq.message.chat.id) if x["user_id"] != owner_id]
    if not players:
        await safe_answer(cq, "В чате пока нет других игроков!", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for pl in players[:8]:
        kb.button(text=pl["full_name"][:20], callback_data=f"item:sellto:{item_str}:{pl['user_id']}:{owner_id}")
    kb.adjust(2)
    kb.row(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"menu:items:{owner_id}"))
    await safe_answer(cq)
    await safe_edit_message(cq.message, f"🤝 <b>{cq.from_user.full_name}</b>, кому продаёшь вещь ГМ?", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("item:sellto:"))
async def cb_item_sell_price(cq: CallbackQuery) -> None:
    _, _, item_str, buyer_str, owner_str = cq.data.split(":")
    owner_id = int(owner_str)
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это не твоя сделка!", show_alert=True)
        return
    it = await db.get_gm_item_by_id(int(item_str))
    if not it or it["user_id"] != owner_id:
        await safe_answer(cq, "Вещь не найдена.", show_alert=True)
        return
    prices = config.GM_ITEM_EFFECTS.get(it["effect_type"], {}).get("p2p", [150, 300, 500])
    kb = InlineKeyboardBuilder()
    for pr in prices:
        kb.button(text=f"{pr}₽", callback_data=f"item:sellp:{item_str}:{buyer_str}:{pr}:{owner_id}")
    kb.adjust(3)
    kb.row(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"item:sell:{item_str}:{owner_id}"))
    await safe_answer(cq)
    await safe_edit_message(cq.message, f"💰 Цена за «<b>{it['name']}</b>»:", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("item:sellp:"))
async def cb_item_sell_confirm(cq: CallbackQuery) -> None:
    _, _, item_str, buyer_str, price_str, owner_str = cq.data.split(":")
    owner_id, buyer_id, price = int(owner_str), int(buyer_str), float(price_str)
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это не твоя сделка!", show_alert=True)
        return
    it = await db.get_gm_item_by_id(int(item_str))
    buyer = await db.get_player(cq.message.chat.id, buyer_id)
    if not it or not buyer:
        await safe_answer(cq, "Данные устарели.", show_alert=True)
        return

    ok, tr, err = await create_p2p_trade(db, cq.message.chat.id, owner_id, buyer_id, "gm_item", item_str, price)
    if not ok or not tr:
        await safe_answer(cq, err, show_alert=True)
        return

    await safe_answer(cq, "Предложение выставлено!")
    detach_active_menu(cq.message.chat.id, owner_id, cq.message.message_id)
    eff_lbl = config.GM_ITEM_EFFECTS.get(it["effect_type"], {}).get("label", "")
    kb = InlineKeyboardBuilder()
    kb.button(text=f"✅ Купить ({int(price)}₽)", callback_data=f"tr:acc:{tr['id']}")
    kb.button(text="❌ Отказаться", callback_data=f"tr:dec:{tr['id']}")
    kb.adjust(2)
    sent = await safe_edit_message(
        cq.message,
        f"🤝 <b>Сделка:</b> <b>{cq.from_user.full_name}</b> → <b>{buyer['full_name']}</b>\n"
        f"Вещь: «<b>{it['name']}</b>» ({eff_lbl}) за <b>{int(price)}₽</b> (⏳ 10 мин).",
        reply_markup=kb.as_markup(),
    )
    await db.set_trade_message(tr["id"], sent.message_id)


@router.callback_query(F.data.startswith("tr:"))
async def cb_trade_decision(cq: CallbackQuery) -> None:
    _, dec, tid_str = cq.data.split(":")
    tid = int(tid_str)
    tr = await db.get_trade_offer(tid)
    if not tr or tr["status"] != "open":
        await safe_answer(cq, "Сделка уже неактуальна.", show_alert=True)
        return
    if cq.from_user.id != tr["buyer_id"]:
        await safe_answer(cq, "Ответить может только покупатель!", show_alert=True)
        return

    if dec == "dec":
        await db.close_trade_offer(tid, "declined")
        await safe_answer(cq, "Отклонено.")
        await safe_edit_message(cq.message, f"❌ <b>{cq.from_user.full_name}</b> отказался от покупки.", reply_markup=None)
        delete_later(cq.bot, cq.message.chat.id, cq.message.message_id, delay=20)
        return

    await safe_answer(cq, "⏳ Оформляем сделку…")
    ok, msg = await accept_p2p_trade(db, llm, tid, cq.from_user.id)
    if not ok:
        await safe_answer(cq, msg, show_alert=True)
        return
    await safe_edit_message(cq.message, msg, reply_markup=None)


# ==============================================================================
# CALLBACKS: ЛИЧНЫЕ ВЫЗОВЫ 1 НА 1 (ВСЯ ЦЕПОЧКА В ОДНОМ СООБЩЕНИИ)
# ==============================================================================
@router.callback_query(F.data.startswith("menu:duel:"))
async def cb_duel_menu(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Открой свою анкету через /me.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="🔥 Могнуть на понт", callback_data=f"dl:type:mog:{owner_id}")
    kb.button(text="🧠 Задушить (Менталка)", callback_data=f"dl:type:gaslight:{owner_id}")
    kb.button(text="🏎 Гонка на ставке", callback_data=f"dl:type:race:{owner_id}")
    kb.button(text="💘 Подкатить к спутнице", callback_data=f"dl:type:steal_comp:{owner_id}")
    kb.adjust(1)
    kb.row(InlineKeyboardButton(text="⬅️ В анкету", callback_data=f"menu:home:{owner_id}"))
    await safe_answer(cq)
    await safe_edit_message(
        cq.message,
        f"⚔️ <b>{cq.from_user.full_name}</b> — формат вызова 1 на 1 (в счёт 6ч хода):",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("dl:type:"))
async def cb_duel_pick_target(cq: CallbackQuery) -> None:
    _, _, dtype, owner_str = cq.data.split(":")
    owner_id = int(owner_str)
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это чужое меню!", show_alert=True)
        return
    players = [x for x in await db.get_chat_players(cq.message.chat.id) if x["user_id"] != owner_id]
    if not players:
        await safe_answer(cq, "В чате пока нет других игроков!", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for pl in players[:8]:
        kb.button(text=pl["full_name"][:20], callback_data=f"dl:tgt:{dtype}:{pl['user_id']}:{owner_id}")
    kb.adjust(2)
    kb.row(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"menu:duel:{owner_id}"))
    await safe_answer(cq)
    await safe_edit_message(cq.message, f"🎯 Цель для «<b>{DUEL_TITLES[dtype]}</b>»:", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("dl:tgt:"))
async def cb_duel_target_selected(cq: CallbackQuery) -> None:
    _, _, dtype, tgt_str, owner_str = cq.data.split(":")
    owner_id, tgt_id = int(owner_str), int(tgt_str)
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это чужой вызов!", show_alert=True)
        return

    if dtype in ("mog", "race"):
        att = await db.get_player(cq.message.chat.id, owner_id)
        dfn = await db.get_player(cq.message.chat.id, tgt_id)
        if not att or not dfn:
            await safe_answer(cq, "Игрок не найден.", show_alert=True)
            return
        max_common = min(att["cash"], dfn["cash"])
        avail = [b for b in config.DUEL_BETS if b <= max_common]
        if not avail:
            await safe_answer(cq, "У кого-то из вас меньше 300₽ для минимальной ставки!", show_alert=True)
            return
        kb = InlineKeyboardBuilder()
        for b in avail:
            kb.button(text=f"{b}₽", callback_data=f"dl:bet:{dtype}:{tgt_id}:{b}:{owner_id}")
        kb.adjust(2)
        kb.row(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"dl:type:{dtype}:{owner_id}"))
        await safe_answer(cq)
        await safe_edit_message(
            cq.message,
            f"💰 Ставка для «<b>{DUEL_TITLES[dtype]}</b>» против <b>{dfn['full_name']}</b>:",
            reply_markup=kb.as_markup(),
        )
        return

    await _send_duel_challenge(cq, dtype, owner_id, tgt_id, 0.0)


@router.callback_query(F.data.startswith("dl:bet:"))
async def cb_duel_bet_selected(cq: CallbackQuery) -> None:
    _, _, dtype, tgt_str, bet_str, owner_str = cq.data.split(":")
    owner_id, tgt_id, bet = int(owner_str), int(tgt_str), float(bet_str)
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это чужой вызов!", show_alert=True)
        return
    await _send_duel_challenge(cq, dtype, owner_id, tgt_id, bet)


async def _send_duel_challenge(
    cq: CallbackQuery, dtype: str, challenger_id: int, defender_id: int, bet: float
) -> None:
    ok, duel, err = await create_duel_challenge(
        db, cq.message.chat.id, challenger_id, defender_id, dtype, bet
    )
    if not ok or not duel:
        await safe_answer(cq, err.replace("<b>", "").replace("</b>", ""), show_alert=True)
        return

    await safe_answer(cq, "Вызов брошен!")
    detach_active_menu(cq.message.chat.id, challenger_id, cq.message.message_id)
    att = await db.get_player(cq.message.chat.id, challenger_id)
    dfn = await db.get_player(cq.message.chat.id, defender_id)
    kb = InlineKeyboardBuilder()
    kb.button(text="🔥 Принять вызов", callback_data=f"dl:acc:{duel['id']}")
    kb.button(text="💨 Слиться", callback_data=f"dl:dec:{duel['id']}")
    kb.adjust(2)

    # Вся цепочка 1 на 1 остаётся в одном и том же сообщении!
    sent = await safe_edit_message(cq.message, format_duel_card(duel, att, dfn), reply_markup=kb.as_markup())
    await db.set_duel_message(duel["id"], sent.message_id)


@router.callback_query(F.data.startswith("dl:acc:") | F.data.startswith("dl:dec:"))
async def cb_duel_decision(cq: CallbackQuery) -> None:
    _, act, did_str = cq.data.split(":")
    did = int(did_str)
    if act == "dec":
        ok, msg = await decline_or_expire_duel(db, did, actor_id=cq.from_user.id, expired=False)
        await safe_answer(cq, "Отклонено" if ok else msg, show_alert=not ok)
        if ok:
            await safe_edit_message(cq.message, msg, reply_markup=None)
            delete_later(cq.bot, cq.message.chat.id, cq.message.message_id, delay=45)
        return

    await safe_answer(cq, "⏳ Считаем исход дуэли…")
    await safe_edit_message(cq.message, "⚔️ <i>Выясняем, кто кого переиграл…</i>", reply_markup=None)
    ok, msg = await accept_duel(db, llm, did, cq.from_user.id)
    await safe_edit_message(cq.message, msg if ok else f"⚠️ {msg}", reply_markup=None)


# ==============================================================================
# CALLBACKS: ЗАЙМЫ И ГЛОБАЛЬНЫЕ ИВЕНТЫ
# ==============================================================================
@router.callback_query(F.data.startswith("loan:pay:"))
async def cb_loan_pay(cq: CallbackQuery) -> None:
    owner_id = int(cq.data.split(":")[2])
    if cq.from_user.id != owner_id:
        await safe_answer(cq, "Это чужой микрозайм!", show_alert=True)
        return
    ok, msg = await pay_loan_manual(db, cq.message.chat.id, owner_id)
    await safe_answer(cq, msg, show_alert=True)
    if ok:
        p = await db.get_player(cq.message.chat.id, owner_id)
        if p:
            text = await render_profile_text(cq.message.chat.id, p)
            await safe_edit_message(cq.message, text, reply_markup=build_profile_kb(p))


@router.callback_query(F.data.startswith("ev:launch"))
async def cb_launch_ev(cq: CallbackQuery) -> None:
    await db.get_or_create_player(
        cq.message.chat.id, cq.from_user.id, cq.from_user.username, cq.from_user.full_name
    )
    parts = cq.data.split(":")
    if len(parts) == 3 and int(parts[2]) == cq.from_user.id:
        detach_active_menu(cq.message.chat.id, cq.from_user.id, cq.message.message_id)
        await safe_delete(cq.bot, cq.message.chat.id, cq.message.message_id)
    await handle_launch_event(cq.bot, cq.message.chat.id, cq)


@router.callback_query(F.data.startswith("evpick:"))
async def cb_event_pick_target(cq: CallbackQuery) -> None:
    _, eid_str, act = cq.data.split(":")
    eid = int(eid_str)
    players = await db.get_chat_players(cq.message.chat.id)
    targets = [p for p in players if p["user_id"] != cq.from_user.id]
    if not targets:
        await safe_answer(cq, "В чате пока нет других игроков!", show_alert=True)
        return

    kb = InlineKeyboardBuilder()
    for t in targets[:8]:
        kb.button(text=t["full_name"][:20], callback_data=f"evat:{eid}:{act}:{t['user_id']}:{cq.from_user.id}")
    kb.adjust(2)
    kb.row(InlineKeyboardButton(text="✖️ Отмена", callback_data=f"menu:close:{cq.from_user.id}"))
    lbl = "кого поддержать" if act == "support" else "кому сбить спесь (350₽)"
    await safe_answer(cq)
    sent = await cq.message.answer(
        f"<b>{cq.from_user.full_name}</b>, выбери {lbl}:",
        reply_markup=kb.as_markup(),
        disable_notification=True,
    )
    delete_later(cq.bot, cq.message.chat.id, sent.message_id, delay=60)


@router.callback_query(F.data.startswith("eva:") | F.data.startswith("evat:"))
async def cb_event_action(cq: CallbackQuery) -> None:
    parts = cq.data.split(":")
    eid = int(parts[1])
    act = parts[2]
    target_uid = int(parts[3]) if len(parts) >= 4 else None
    picker_owner = int(parts[4]) if len(parts) >= 5 else None

    if picker_owner is not None and cq.from_user.id != picker_owner:
        await safe_answer(cq, "Это чужой выбор цели!", show_alert=True)
        return

    await db.get_or_create_player(
        cq.message.chat.id, cq.from_user.id, cq.from_user.username, cq.from_user.full_name
    )
    ok, msg, should_close = await register_event_action(
        db, cq.message.chat.id, eid, cq.from_user.id, act, target_uid
    )
    await safe_answer(cq, msg, show_alert=not ok)

    # Удаляем временное сообщение выбора цели сразу после нажатия
    if cq.data.startswith("evat:"):
        await safe_delete(cq.bot, cq.message.chat.id, cq.message.message_id)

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
            try:
                if ev and ev["message_id"]:
                    await cq.bot.edit_message_reply_markup(
                        chat_id=c_id, message_id=ev["message_id"], reply_markup=None
                    )
            except Exception:
                pass
            await cq.bot.send_message(c_id, summary)


# ==============================================================================
# ФОНОВЫЙ ПЛАНИРОВЩИК
# ==============================================================================
async def background_scheduler(bot: Bot) -> None:
    while True:
        try:
            for ev in await db.get_due_events():
                res = await resolve_global_event(db, llm, ev["id"])
                if res:
                    chat_id, text = res
                    updated_ev = await db.get_event_by_id(ev["id"])
                    if updated_ev and updated_ev["status"] == "cancelled" and ev["message_id"]:
                        try:
                            await bot.edit_message_text(
                                chat_id=chat_id, message_id=ev["message_id"], text=text, reply_markup=None
                            )
                            delete_later(bot, chat_id, ev["message_id"], delay=60)
                            continue
                        except Exception:
                            pass
                    try:
                        if ev["message_id"]:
                            await bot.edit_message_reply_markup(
                                chat_id=chat_id, message_id=ev["message_id"], reply_markup=None
                            )
                    except Exception:
                        pass
                    await bot.send_message(chat_id, text)

            for duel in await db.get_expired_duels():
                ok, msg = await decline_or_expire_duel(db, duel["id"], expired=True)
                if ok and duel["message_id"]:
                    try:
                        await bot.edit_message_text(
                            chat_id=duel["chat_id"], message_id=duel["message_id"], text=msg, reply_markup=None
                        )
                        delete_later(bot, duel["chat_id"], duel["message_id"], delay=60)
                    except Exception:
                        pass

            for off in await db.get_expired_offers():
                await db.close_pending_offer(off["id"], "expired")
                await safe_delete(bot, off["chat_id"], off["message_id"])

            for tr in await db.get_expired_trades():
                await db.close_trade_offer(tr["id"], "expired")
                await safe_delete(bot, tr["chat_id"], tr["message_id"])

            for ch in await db.get_all_chats():
                digest = await run_midnight_tick(db, ch["chat_id"])
                if digest:
                    try:
                        await bot.send_message(ch["chat_id"], digest, disable_notification=True)
                    except Exception as exc:
                        logger.warning("Failed midnight send to %s: %s", ch["chat_id"], exc)
        except Exception as exc:
            logger.exception("Scheduler loop error: %s", exc)

        await asyncio.sleep(30)


async def register_bot_commands(bot: Bot) -> None:
    """Регистрирует список команд в меню «/» Telegram автоматически при старте."""
    commands = [
        BotCommand(command="me", description="Моя анкета и личный ход"),
        BotCommand(command="event", description="Запустить общий ивент ПГТ"),
        BotCommand(command="top", description="Топ жителей и владельцы уников"),
        BotCommand(command="items", description="Мои вещи от ГМ"),
        BotCommand(command="loan", description="Микрозайм и погашение"),
        BotCommand(command="help", description="Правила и список команд"),
    ]
    for scope in (
        BotCommandScopeDefault(),
        BotCommandScopeAllGroupChats(),
        BotCommandScopeAllPrivateChats(),
    ):
        try:
            await bot.set_my_commands(commands=commands, scope=scope)
        except Exception as exc:
            logger.warning("set_my_commands (%s) warning: %s", scope, exc)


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

    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except Exception as exc:
        logger.warning("delete_webhook warning: %s", exc)

    await register_bot_commands(bot)

    sched_task = asyncio.create_task(background_scheduler(bot))
    logger.info("ПГТ-бот запущен! База: %s", db.backend_name)
    try:
        await dp.start_polling(bot)
    finally:
        sched_task.cancel()
        await llm.close()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())