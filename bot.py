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
    get_rank_info,
    is_moscow_ready,
    mental_zone_info,
    pay_loan_manual,
    run_midnight_tick,
)
from gigachat_service import GigaChatService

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
    kb.button(text="🎒 Вещи ГМ", callback_data=f"menu:items:{p['user_id']}")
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
        f"🎒 Предметы ГМ: <b>{len(items)}/{3 if rank_num >= 6 else 2}</b>",
    ]
    if p["loan_debt"] > 0:
        days_left = max(1, config.LOAN_TERM_DAYS - int(p["loan_days"]))
        lines.append(f"💳 Микрозайм: <b>{int(p['loan_debt'])} ₽</b> (до коллекторов: ~{days_left} дн.)")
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
        "• /me (или /хата) — твоя анкета и кнопки личного хода (КД 6ч)\n"
        "• /event — запустить общий движ на весь чат (окно 1 час, мин. 3 участника, КД 6ч)\n"
        "• /top — таблица авторитетов ПГТ и владельцы ★ Уникальных трофеев\n"
        "• /items — твои карманные находки от ГМ\n"
        "• /loan — статус микрозайма и досрочное погашение\n\n"
        "🎯 Цель сезона: <b>10 ранг (12 000 Статуса)</b>, <b>15 000 ₽</b> и <b>75 Вайба</b> — билет на переезд в Москву!"
    )
    await message.answer(text)


@router.message(Command("me", "хата"))
async def cmd_me(message: Message) -> None:
    if not message.from_user:
        return
    p = await db.get_or_create_player(
        message.chat.id,
        message.from_user.id,
        message.from_user.username,
        message.from_user.full_name,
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
        message.chat.id,
        message.from_user.id,
        message.from_user.username,
        message.from_user.full_name,
    )
    await send_items_view(message, message.chat.id, message.from_user.id)


async def send_items_view(target: Any, chat_id: int, user_id: int) -> None:
    items = await db.get_player_items(chat_id, user_id)
    if not items:
        txt = "🎒 Карманы пусты. Ходи в «Поймать движ», чтобы находить предметы от ГМ!"
        if isinstance(target, Message):
            await target.answer(txt)
        else:
            await target.message.answer(txt)
        return

    kb = InlineKeyboardBuilder()
    lines = ["🎒 <b>Твои предметы от ГМ:</b>", ""]
    for it in items:
        eff_lbl = config.GM_ITEM_EFFECTS.get(it["effect_type"], {}).get("label", it["effect_type"])
        state = "✅ активен" if it["active"] else "📦 в кармане"
        lines.append(f"• <b>{it['name']}</b> [{state}] — <i>{it['description']}</i> ({eff_lbl})")
        if it["consumable"] and not it["active"]:
            kb.button(text=f"Использовать: {it['name'][:18]}", callback_data=f"useitem:{it['id']}:{user_id}")
    kb.adjust(1)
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
        message.chat.id,
        message.from_user.id,
        message.from_user.username,
        message.from_user.full_name,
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
        message.chat.id,
        message.from_user.id,
        message.from_user.username,
        message.from_user.full_name,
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
# CALLBACK-ОБРАБОТЧИКИ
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
    ok, text = await execute_personal_turn(
        db, llm, cq.message.chat.id, cq.from_user.id, real_act, vip_bar=vip
    )
    if not ok:
        await cq.message.answer(f"⚠️ {text}")
        return
    await cq.message.answer(text)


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
        await db.update_player(
            cq.message.chat.id, cq.from_user.id, mental=min(100.0, p["mental"] + 15.0)
        )
        await db.delete_gm_item(item["id"])
        await cq.answer("Использовано! +15 Менталки", show_alert=True)
        await cq.message.answer(f"🧠 <b>{cq.from_user.full_name}</b> заюзал «{item['name']}» (+15 Менталки).")
    else:
        await db.activate_gm_item(item["id"])
        await cq.answer("Активировано на следующий ход/ивент!", show_alert=True)
        await cq.message.answer(f"✨ <b>{cq.from_user.full_name}</b> активировал «{item['name']}»!")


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
        cq.message.chat.id,
        cq.from_user.id,
        cq.from_user.username,
        cq.from_user.full_name,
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
        kb.row(
            InlineKeyboardButton(
                text=t["full_name"][:24],
                callback_data=f"evat:{eid}:{act}:{t['user_id']}",
            )
        )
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
        cq.message.chat.id,
        cq.from_user.id,
        cq.from_user.username,
        cq.from_user.full_name,
    )
    ok, msg, should_close = await register_event_action(
        db, cq.message.chat.id, eid, cq.from_user.id, act, target_uid
    )
    await cq.answer(msg, show_alert=not ok)
    if not ok:
        return

    # Обновляем карточку ивента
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
# ФОНОВЫЙ ПЛАНИРОВЩИК (закрытие ивентов + полуночный тик 00:00 МСК)
# ==============================================================================
async def background_scheduler(bot: Bot) -> None:
    while True:
        try:
            due = await db.get_due_events()
            for ev in due:
                res = await resolve_global_event(db, llm, ev["id"])
                if res:
                    chat_id, text = res
                    try:
                        if ev["message_id"]:
                            await bot.edit_message_reply_markup(
                                chat_id=chat_id, message_id=ev["message_id"], reply_markup=None
                            )
                    except Exception:
                        pass
                    await bot.send_message(chat_id, text)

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