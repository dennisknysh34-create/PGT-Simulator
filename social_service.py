import math
import random
import time
from typing import Any, Dict, List, Optional, Tuple

import config
from database import Database
from game_engine import (
    add_cash_with_loan,
    consume_status_shield,
    format_cd,
    get_effective_vibe,
    get_max_gm_slots,
    maybe_trigger_breakup_drama,
    mental_zone_info,
    msk_day_str,
    roll_combat_power,
)
from gigachat_service import GigaChatService

DUEL_TITLES = {
    "mog": "🔥 Могнуть на понт",
    "gaslight": "🧠 Задушить / Газлайт",
    "race": "🏎 Гонка на ставке",
    "steal_comp": "💘 Подкатить к спутнице",
}


# ==============================================================================
# 1. СОЗДАНИЕ И РАЗРЕШЕНИЕ ЛИЧНЫХ ВЫЗОВОВ 1 НА 1
# ==============================================================================
async def create_duel_challenge(
    db: Database,
    chat_id: int,
    challenger_id: int,
    defender_id: int,
    duel_type: str,
    bet: float = 0.0,
) -> Tuple[bool, Optional[Dict[str, Any]], str]:
    if challenger_id == defender_id:
        return False, None, "Нельзя вызвать самого себя."

    att = await db.get_player(chat_id, challenger_id)
    dfn = await db.get_player(chat_id, defender_id)
    if not att or not dfn:
        return False, None, "Один из участников ещё не создал анкету (/me)."

    now = time.time()
    # Проверка КД личного хода у нападающего
    left_turn = (att["last_personal_at"] + config.PERSONAL_TURN_CD) - now
    if left_turn > 0:
        return False, None, f"Вызов идёт в счёт личного хода. Подожди ещё <b>{format_cd(left_turn)}</b>."

    if now < att["duel_retry_until"]:
        return False, None, f"Подожди <b>{format_cd(att['duel_retry_until'] - now)}</b> перед новым вызовом."

    if await db.get_open_duel_for_user(chat_id, challenger_id):
        return False, None, "У тебя уже есть незавершённый вызов 1 на 1."

    if await db.get_open_duel_for_user(chat_id, defender_id):
        return False, None, f"{dfn['full_name']} уже занят другим вызовом 1 на 1."

    if now < dfn["duel_shield_until"]:
        return (
            False,
            None,
            f"На <b>{dfn['full_name']}</b> сейчас входящий щит от спама (ещё {format_cd(dfn['duel_shield_until'] - now)}).",
        )

    extra: Dict[str, Any] = {}
    escrow = 0.0

    if duel_type == "mog":
        if bet < 300:
            return False, None, "Минимальная ставка — 300 ₽."
        if att["cash"] < bet or dfn["cash"] < bet:
            return False, None, f"Для ставки {int(bet)} ₽ у обоих должно быть достаточно кэша."
        escrow = bet

    elif duel_type == "gaslight":
        bet = 0.0

    elif duel_type == "race":
        if not att["car"] or att["car"] == "scooter":
            return False, None, "Для гонки нужна машина (ВАЗ, Китаец или ★ Lada Vesta)."
        if not dfn["car"] or dfn["car"] == "scooter":
            return False, None, f"У {dfn['full_name']} нет машины для гонки."
        if bet < 300:
            return False, None, "Минимальная ставка — 300 ₽."
        if att["cash"] < bet or dfn["cash"] < bet:
            return False, None, f"Для ставки {int(bet)} ₽ у обоих должно быть достаточно кэша."
        escrow = bet

    elif duel_type == "steal_comp":
        comp_key = dfn["companion"]
        if comp_key not in ("gryazn", "altushka"):
            if comp_key == "chist":
                return False, None, "★ Чистюльку можно переманить только в глобальном ивенте!"
            return False, None, f"У {dfn['full_name']} нет Грязнульки или Альтушки, к которой можно подкатить."
        deposit = float(config.COMPANIONS[comp_key]["steal_deposit"])
        if att["cash"] < deposit:
            return False, None, f"На свидание-подкат нужен залог <b>{int(deposit)} ₽</b>."
        bet = deposit
        escrow = deposit
        extra["comp_key"] = comp_key
    else:
        return False, None, "Неизвестный тип вызова."

    # Блокируем ставку/залог атакующего до исхода вызова
    if escrow > 0:
        await db.update_player(chat_id, challenger_id, cash=att["cash"] - escrow)

    duel_id = await db.create_duel(chat_id, challenger_id, defender_id, duel_type, bet, extra)
    duel = await db.get_duel(duel_id)
    return True, duel, ""


def format_duel_card(
    duel: Dict[str, Any], att: Dict[str, Any], dfn: Dict[str, Any]
) -> str:
    dtype = duel["duel_type"]
    title = DUEL_TITLES.get(dtype, "Вызов 1 на 1")
    lines = [
        f"⚔️ <b>{title}</b>",
        f"<b>{att['full_name']}</b> вызывает <b>{dfn['full_name']}</b>!",
        "",
    ]
    if dtype == "mog":
        lines.append(f"💰 Ставка: <b>{int(duel['bet'])} ₽</b> + 3% Статуса (симметрично)")
    elif dtype == "gaslight":
        lines.append("🧠 На кону: <b>15 Менталки</b> и <b>25 Статуса</b> (симметрично)")
    elif dtype == "race":
        c1 = config.CARS.get(att["car"], {}).get("name", "Тачка")
        c2 = config.CARS.get(dfn["car"], {}).get("name", "Тачка")
        lines.append(f"🚗 {c1} vs {c2}")
        lines.append(f"💰 Ставка: <b>{int(duel['bet'])} ₽</b> + 35 Статуса (симметрично)")
    elif dtype == "steal_comp":
        ckey = duel["extra"].get("comp_key")
        cname = config.COMPANIONS.get(ckey, {}).get("name", "Спутница")
        lines.append(f"💘 На кону: <b>{cname}</b> против залога <b>{int(duel['bet'])} ₽</b>")

    lines.append("🛡 Бонус защищающегося: <b>+15% к Мощи</b>")
    lines.append("⏳ На ответ 2 часа. Отказ не снимает статы и кэш.")
    return "\n".join(lines)


async def decline_or_expire_duel(
    db: Database, duel_id: int, actor_id: Optional[int] = None, expired: bool = False
) -> Tuple[bool, str]:
    duel = await db.get_duel(duel_id)
    if not duel or duel["status"] != "open":
        return False, "Вызов уже закрыт."
    if not expired and actor_id != duel["defender_id"]:
        return False, "Ответить на вызов может только тот, кого вызвали!"

    chat_id = duel["chat_id"]
    att = await db.get_player(chat_id, duel["challenger_id"])
    dfn = await db.get_player(chat_id, duel["defender_id"])
    now = time.time()

    # Возврат залога/ставки атакующему + анти-спам 15 мин (6ч ход НЕ сгорает)
    if att:
        await db.update_player(
            chat_id,
            att["user_id"],
            cash=att["cash"] + float(duel["bet"]),
            duel_retry_until=now + config.DUEL_DECLINE_RETRY_CD,
        )

    # Защитник получает 12ч щит и (кроме гонок) косметическое клеймо «Воздухан»
    if dfn:
        upd: Dict[str, Any] = {"duel_shield_until": now + config.DUEL_INCOMING_SHIELD_SEC}
        if duel["duel_type"] != "race":
            upd["badge"] = "Воздухан 💨"
            upd["badge_until"] = now + 12 * 3600
        await db.update_player(chat_id, dfn["user_id"], **upd)

    await db.close_duel(duel_id, "expired" if expired else "declined")
    dname = dfn["full_name"] if dfn else "Игрок"
    aname = att["full_name"] if att else "Игрок"
    reason = "не ответил за 2 часа" if expired else "отказался от вызова"
    badge_note = " и словил клеймо «Воздухан 💨» на 12ч" if duel["duel_type"] != "race" else ""
    return (
        True,
        f"💨 <b>{dname}</b> {reason}{badge_note}. Ставка возвращена <b>{aname}</b>, личный ход сохранён.",
    )


async def accept_duel(
    db: Database, llm: GigaChatService, duel_id: int, actor_id: int
) -> Tuple[bool, str]:
    duel = await db.get_duel(duel_id)
    if not duel or duel["status"] != "open":
        return False, "Вызов уже закрыт."
    if actor_id != duel["defender_id"]:
        return False, "Принять вызов может только тот, кого вызвали!"

    chat_id = duel["chat_id"]
    att = await db.get_player(chat_id, duel["challenger_id"])
    dfn = await db.get_player(chat_id, duel["defender_id"])
    if not att or not dfn:
        await db.close_duel(duel_id, "cancelled")
        return False, "Игрок не найден."

    dtype = duel["duel_type"]
    bet = float(duel["bet"])
    now = time.time()

    # Повторные проверки условий на момент принятия
    if dtype in ("mog", "race") and dfn["cash"] < bet:
        await db.update_player(chat_id, att["user_id"], cash=att["cash"] + bet)
        await db.close_duel(duel_id, "cancelled")
        return True, f"⚠️ У <b>{dfn['full_name']}</b> не хватило кэша на ставку {int(bet)} ₽ — вызов отменён, ставка возвращена."
    if dtype == "race" and (not att["car"] or att["car"] == "scooter" or not dfn["car"] or dfn["car"] == "scooter"):
        await db.update_player(chat_id, att["user_id"], cash=att["cash"] + bet)
        await db.close_duel(duel_id, "cancelled")
        return True, "⚠️ Один из участников уже без машины — гонка отменена, ставка возвращена."
    if dtype == "steal_comp" and dfn["companion"] != duel["extra"].get("comp_key"):
        await db.update_player(chat_id, att["user_id"], cash=att["cash"] + bet)
        await db.close_duel(duel_id, "cancelled")
        return True, "⚠️ Спутница уже ушла — вызов отменён, залог возвращён."

    await db.close_duel(duel_id, "accepted")

    # Засчитываем 6ч ход атакующему и ставим 12ч входящий щит защитнику
    today = msk_day_str(now)
    att_turns = (att["turns_today"] + 1) if att["last_turn_day"] == today else 1
    await db.update_player(
        chat_id,
        att["user_id"],
        last_personal_at=now,
        turns_today=att_turns,
        last_turn_day=today,
        last_active_at=now,
    )
    await db.update_player(
        chat_id,
        dfn["user_id"],
        duel_shield_until=now + config.DUEL_INCOMING_SHIELD_SEC,
        last_active_at=now,
    )

    att_items = await db.get_player_items(chat_id, att["user_id"])
    dfn_items = await db.get_player_items(chat_id, dfn["user_id"])

    # Подсчёт счёта с бонусом защитника +15%
    if dtype == "gaslight":
        _, _, m1 = mental_zone_info(att["mental"])
        _, _, m2 = mental_zone_info(dfn["mental"])
        s1 = 6.0 * math.log(1.0 + get_effective_vibe(att, att_items) / 8.0) * m1 + random.uniform(1.0, 26.0)
        s2 = (6.0 * math.log(1.0 + get_effective_vibe(dfn, dfn_items) / 8.0) * m2 + random.uniform(1.0, 26.0)) * config.DUEL_DEFENDER_BONUS
    elif dtype == "race":
        _, _, m1 = mental_zone_info(att["mental"])
        _, _, m2 = mental_zone_info(dfn["mental"])
        b1 = config.CARS[att["car"]]["race_bonus"]
        b2 = config.CARS[dfn["car"]]["race_bonus"]
        pw1, u1 = roll_combat_power(att, att_items, consume_buffs=True)
        pw2, u2 = roll_combat_power(dfn, dfn_items, consume_buffs=True)
        if u1:
            await db.delete_gm_item(u1)
        if u2:
            await db.delete_gm_item(u2)
        s1 = b1 + 0.55 * pw1 + random.uniform(1.0, 10.0)
        s2 = (b2 + 0.55 * pw2 + random.uniform(1.0, 10.0)) * config.DUEL_DEFENDER_BONUS
    else:
        pw1, u1 = roll_combat_power(att, att_items, consume_buffs=True)
        pw2, u2 = roll_combat_power(dfn, dfn_items, consume_buffs=True)
        if u1:
            await db.delete_gm_item(u1)
        if u2:
            await db.delete_gm_item(u2)
        s1 = pw1
        s2 = pw2 * config.DUEL_DEFENDER_BONUS

    att_won = s1 > s2
    winner = att if att_won else dfn
    loser = dfn if att_won else att

    lines: List[str] = []
    details_for_llm = ""
    drama_note = None

    if dtype == "mog":
        st_stake = min(att["status"], dfn["status"], max(25.0, min(180.0, min(att["status"], dfn["status"]) * 0.03)))
        # Снимаем ставку с защитника (ставка атакующего уже в эскроу)
        await db.update_player(chat_id, dfn["user_id"], cash=dfn["cash"] - bet)
        # Победитель получает возврат своей ставки + выигрыш (авто-погашение займа только с выигрыша!)
        w_now = await db.get_player(chat_id, winner["user_id"])
        await db.update_player(chat_id, winner["user_id"], cash=w_now["cash"] + bet)
        net_win, rep, _ = await add_cash_with_loan(db, chat_id, winner["user_id"], bet)

        shielded = await consume_status_shield(db, chat_id, loser["user_id"])
        if not shielded and st_stake > 0:
            await db.update_player(chat_id, loser["user_id"], status=max(0.0, loser["status"] - st_stake))
            await db.update_player(chat_id, winner["user_id"], status=winner["status"] + st_stake)
            st_txt = f"+{int(round(st_stake))} Статуса"
        else:
            st_txt = "🛡 щит спас Статус проигравшего"

        rep_txt = f" (в долг {int(round(rep))} ₽)" if rep > 0 else ""
        lines.append(f"🏆 Победил <b>{winner['full_name']}</b> ({max(s1, s2):.1f} vs {min(s1, s2):.1f})")
        lines.append(f"💰 Выигрыш: <b>+{int(round(net_win))} ₽</b>{rep_txt} | 👑 {st_txt}")
        details_for_llm = f"Ставка была {int(bet)} ₽."

    elif dtype == "gaslight":
        m_stake = min(15.0, float(loser["mental"]))
        st_stake = min(25.0, float(att["status"]), float(dfn["status"]))
        shielded = await consume_status_shield(db, chat_id, loser["user_id"])

        l_st = loser["status"] if shielded else max(0.0, loser["status"] - st_stake)
        w_st = winner["status"] if shielded else (winner["status"] + st_stake)

        await db.update_player(
            chat_id, loser["user_id"], mental=max(0.0, loser["mental"] - m_stake), status=l_st
        )
        await db.update_player(
            chat_id, winner["user_id"], mental=min(100.0, winner["mental"] + m_stake), status=w_st
        )
        st_txt = "🛡 щит спас Статус" if shielded else f"±{int(round(st_stake))} Статуса"
        lines.append(f"🏆 Передушил <b>{winner['full_name']}</b> ({max(s1, s2):.1f} vs {min(s1, s2):.1f})")
        lines.append(f"🧠 Переток: <b>±{int(round(m_stake))} Менталки</b> | 👑 {st_txt}")
        details_for_llm = f"{winner['full_name']} морально продавил {loser['full_name']}."

    elif dtype == "race":
        st_stake = min(35.0, float(att["status"]), float(dfn["status"]))
        await db.update_player(chat_id, dfn["user_id"], cash=dfn["cash"] - bet)
        w_now = await db.get_player(chat_id, winner["user_id"])
        await db.update_player(chat_id, winner["user_id"], cash=w_now["cash"] + bet)
        net_win, rep, _ = await add_cash_with_loan(db, chat_id, winner["user_id"], bet)

        shielded = await consume_status_shield(db, chat_id, loser["user_id"])
        if not shielded and st_stake > 0:
            await db.update_player(chat_id, loser["user_id"], status=max(0.0, loser["status"] - st_stake))
            await db.update_player(chat_id, winner["user_id"], status=winner["status"] + st_stake)
            st_txt = f"+{int(round(st_stake))} Статуса"
        else:
            st_txt = "🛡 щит спас Статус"

        c_win = config.CARS[winner["car"]]["name"]
        c_los = config.CARS[loser["car"]]["name"]
        rep_txt = f" (в долг {int(round(rep))} ₽)" if rep > 0 else ""
        lines.append(f"🏁 Финишировал первым <b>{winner['full_name']}</b> на {c_win} ({max(s1, s2):.1f} vs {min(s1, s2):.1f})")
        lines.append(f"💰 Выигрыш: <b>+{int(round(net_win))} ₽</b>{rep_txt} | 👑 {st_txt}")
        details_for_llm = f"Заезд {c_win} против {c_los} на {int(bet)} ₽."

    elif dtype == "steal_comp":
        comp_key = duel["extra"]["comp_key"]
        comp_name = config.COMPANIONS[comp_key]["name"]
        if att_won:
            old_att_comp = att["companion"]
            if old_att_comp == "chist":
                await db.set_unique_owner(chat_id, "chist", None)
            await db.update_player(chat_id, dfn["user_id"], companion=None, companion_warn=0)
            await db.update_player(
                chat_id, att["user_id"], companion=comp_key, companion_warn=0, companion_acquired_at=now
            )
            lines.append(f"💘 <b>{att['full_name']}</b> увёл <b>{comp_name}</b> у <b>{dfn['full_name']}</b>! (Залог {int(bet)} ₽ ушёл на свидание)")
            drama_note = await maybe_trigger_breakup_drama(db, llm, chat_id, att["user_id"], old_att_comp, comp_key)
            details_for_llm = f"{att['full_name']} успешно переманил спутницу ({config.COMPANIONS[comp_key]['llm_desc']}) у {dfn['full_name']}."
        else:
            net_win, rep, _ = await add_cash_with_loan(db, chat_id, dfn["user_id"], bet)
            st_stake = min(25.0, float(att["status"]))
            shielded = await consume_status_shield(db, chat_id, att["user_id"])
            if not shielded and st_stake > 0:
                await db.update_player(chat_id, att["user_id"], status=max(0.0, att["status"] - st_stake))
                await db.update_player(chat_id, dfn["user_id"], status=dfn["status"] + st_stake)
                st_txt = f"+{int(round(st_stake))} Статуса"
            else:
                st_txt = "🛡 щит спас Статус"
            lines.append(f"🛡 <b>{dfn['full_name']}</b> отбил <b>{comp_name}</b> и забрал залог <b>+{int(round(net_win))} ₽</b> | 👑 {st_txt}")
            details_for_llm = f"{dfn['full_name']} уверенно отбил попытку {att['full_name']} подкатить к его спутнице."

    story = await llm.generate_duel_story(
        dtype, att["full_name"], dfn["full_name"], winner["full_name"], details_for_llm
    )
    out = f"⚔️ <b>Итог вызова ({DUEL_TITLES[dtype]}):</b>\n\n<i>{story}</i>\n\n" + "\n".join(lines)
    if drama_note:
        out += f"\n\n{drama_note}"
    return True, out


# ==============================================================================
# 2. УПРАВЛЕНИЕ СЛОТАМИ (РАССТАТЬСЯ, ТРЕЙД-ИН, АВИТО) И P2P-РЫНОК
# ==============================================================================
async def breakup_companion(
    db: Database, llm: GigaChatService, chat_id: int, user_id: int
) -> Tuple[bool, str]:
    p = await db.get_player(chat_id, user_id)
    if not p or not p["companion"]:
        return False, "У тебя и так нет спутницы."

    old_comp = p["companion"]
    meta = config.COMPANIONS[old_comp]
    if meta["unique"]:
        await db.set_unique_owner(chat_id, old_comp, None)

    await db.update_player(chat_id, user_id, companion=None, companion_warn=0)
    msg = f"💔 <b>{p['full_name']}</b> расстался с <b>{meta['name']}</b>."
    drama = await maybe_trigger_breakup_drama(db, llm, chat_id, user_id, old_comp, None)
    if drama:
        msg += f"\n\n{drama}"
    return True, msg


async def tradein_car_to_bot(
    db: Database, llm: GigaChatService, chat_id: int, user_id: int
) -> Tuple[bool, str]:
    p = await db.get_player(chat_id, user_id)
    if not p or not p["car"] or p["car"] not in config.CARS:
        return False, "У тебя нет машины."
    meta = config.CARS[p["car"]]
    if meta["unique"]:
        return False, "★ Lada Vesta в трейд-ин боту не сдаётся — продай её другу через P2P!"
    if meta["cost"] <= 0:
        return False, "Эту тачку нельзя сдать в трейд-ин."

    refund = meta["cost"] * 0.5
    await db.update_player(chat_id, user_id, car=None, car_warn=0)
    net, rep, _ = await add_cash_with_loan(db, chat_id, user_id, refund)
    story = await llm.generate_deal_story(
        f"{p['full_name']} сдал свой {meta['name']} перекупам в трейд-ин за {int(refund)} ₽."
    )
    rep_txt = f" (в долг {int(round(rep))} ₽)" if rep > 0 else ""
    return True, f"♻️ <b>{p['full_name']}</b> сдал <b>{meta['name']}</b> в трейд-ин (+{int(round(net))} ₽{rep_txt}).\n<i>{story}</i>"


async def sell_item_avito(
    db: Database, chat_id: int, user_id: int, item_id: int
) -> Tuple[bool, str]:
    it = await db.get_gm_item_by_id(item_id)
    if not it or it["user_id"] != user_id or it["chat_id"] != chat_id:
        return False, "Предмет не найден в твоих карманах."
    if it["consumable"] and it["active"]:
        return False, "Уже активированный расходник продать нельзя."

    meta = config.GM_ITEM_EFFECTS.get(it["effect_type"], {"avito": 150})
    price = float(meta["avito"])
    await db.delete_gm_item(item_id)
    net, rep, _ = await add_cash_with_loan(db, chat_id, user_id, price)
    rep_txt = f" (в долг {int(round(rep))} ₽)" if rep > 0 else ""
    return True, f"📦 Вещь «<b>{it['name']}</b>» ушла на Авито за <b>+{int(round(net))} ₽</b>{rep_txt}."


async def create_p2p_trade(
    db: Database,
    chat_id: int,
    seller_id: int,
    buyer_id: int,
    asset_type: str,
    asset_ref: str,
    price: float,
) -> Tuple[bool, Optional[Dict[str, Any]], str]:
    if seller_id == buyer_id:
        return False, None, "Нельзя продавать самому себе."

    seller = await db.get_player(chat_id, seller_id)
    buyer = await db.get_player(chat_id, buyer_id)
    if not seller or not buyer:
        return False, None, "Участник не найден."

    now = time.time()
    cd_left = (seller["last_trade_at"] + config.P2P_TRADE_COOLDOWN_SEC) - now
    if cd_left > 0:
        return False, None, f"Лимит рынка: 1 продажа в сутки. Подожди ещё <b>{format_cd(cd_left)}</b>."

    if asset_type == "car":
        if seller["car"] != asset_ref or asset_ref not in config.CARS:
            return False, None, "У тебя больше нет этой машины."
        if buyer["car"] == "vesta" and asset_ref != "vesta":
            return False, None, f"У {buyer['full_name']} уже есть ★ Lada Vesta — зачем ему тачка хуже?"
    elif asset_type == "gm_item":
        it = await db.get_gm_item_by_id(int(asset_ref))
        if not it or it["user_id"] != seller_id or it["chat_id"] != chat_id:
            return False, None, "Предмет не найден."
        if it["consumable"] and it["active"]:
            return False, None, "Уже активированный расходник нельзя передать."
    else:
        return False, None, "Неизвестный тип товара."

    tid = await db.create_trade_offer(chat_id, seller_id, buyer_id, asset_type, asset_ref, price)
    trade = await db.get_trade_offer(tid)
    return True, trade, ""


async def accept_p2p_trade(
    db: Database, llm: GigaChatService, trade_id: int, actor_id: int
) -> Tuple[bool, str]:
    tr = await db.get_trade_offer(trade_id)
    if not tr or tr["status"] != "open":
        return False, "Предложение о сделке уже неактуально."
    if actor_id != tr["buyer_id"]:
        return False, "Подтвердить покупку может только выбранный покупатель!"

    chat_id = tr["chat_id"]
    seller = await db.get_player(chat_id, tr["seller_id"])
    buyer = await db.get_player(chat_id, tr["buyer_id"])
    if not seller or not buyer:
        await db.close_trade_offer(trade_id, "cancelled")
        return False, "Игрок не найден."

    price = float(tr["price"])
    if buyer["cash"] < price:
        return False, f"У тебя не хватает кэша ({int(buyer['cash'])} ₽ из {int(price)} ₽)."

    now = time.time()
    summary_for_llm = ""
    extra_note = ""

    if tr["asset_type"] == "car":
        car_key = tr["asset_ref"]
        if seller["car"] != car_key:
            await db.close_trade_offer(trade_id, "cancelled")
            return False, "У продавца уже нет этой машины."
        if buyer["car"] == "vesta":
            await db.close_trade_offer(trade_id, "cancelled")
            return False, "Ты уже владеешь ★ Lada Vesta!"

        meta = config.CARS[car_key]
        # Авто-трейд-ин 50% за прошлую не-уникальную машину покупателя
        cashback = 0.0
        old_b_car = buyer["car"]
        if old_b_car in config.CARS and not config.CARS[old_b_car]["unique"] and config.CARS[old_b_car]["cost"] > 0:
            cashback = config.CARS[old_b_car]["cost"] * 0.5
            extra_note = f" (старая {config.CARS[old_b_car]['name']} сдана в трейд-ин: +{int(cashback)} ₽)"

        await db.update_player(
            chat_id,
            buyer["user_id"],
            cash=buyer["cash"] - price + cashback,
            car=car_key,
            car_warn=0,
            car_acquired_at=now if not meta["unique"] else seller["car_acquired_at"],
        )
        await db.update_player(
            chat_id,
            seller["user_id"],
            car=None,
            car_warn=0,
            last_trade_at=now,
        )
        if meta["unique"]:
            # ВАЖНО: не продлеваем 48ч иммунитет ★ Lada Vesta при P2P-продаже!
            await db.set_unique_owner(chat_id, car_key, buyer["user_id"], preserve_acquired_at=True)

        net, rep, _ = await add_cash_with_loan(db, chat_id, seller["user_id"], price)
        await db.close_trade_offer(trade_id, "accepted")

        summary_for_llm = f"{seller['full_name']} продал {meta['name']} игроку {buyer['full_name']} за {int(price)} ₽."
        asset_lbl = meta["name"]

    elif tr["asset_type"] == "gm_item":
        item_id = int(tr["asset_ref"])
        it = await db.get_gm_item_by_id(item_id)
        if not it or it["user_id"] != seller["user_id"] or it["chat_id"] != chat_id:
            await db.close_trade_offer(trade_id, "cancelled")
            return False, "Предмет уже пропал у продавца."
        buyer_items = await db.get_player_items(chat_id, buyer["user_id"])
        if len(buyer_items) >= get_max_gm_slots(buyer["status"]):
            return False, "У тебя забиты все слоты под вещи ГМ! Сначала освободи место в /items."

        await db.update_player(chat_id, buyer["user_id"], cash=buyer["cash"] - price)
        await db.update_player(chat_id, seller["user_id"], last_trade_at=now)
        await db.transfer_gm_item(item_id, buyer["user_id"])
        net, rep, _ = await add_cash_with_loan(db, chat_id, seller["user_id"], price)
        await db.close_trade_offer(trade_id, "accepted")

        summary_for_llm = f"{seller['full_name']} продал находку «{it['name']}» другу {buyer['full_name']} за {int(price)} ₽."
        asset_lbl = f"«{it['name']}»"
    else:
        return False, "Ошибка типа сделки."

    story = await llm.generate_deal_story(summary_for_llm)
    rep_txt = f" (в долг продавца ушло {int(round(rep))} ₽)" if rep > 0 else ""
    return (
        True,
        f"🤝 <b>Сделка состоялась!</b>\n"
        f"<b>{buyer['full_name']}</b> купил <b>{asset_lbl}</b> у <b>{seller['full_name']}</b> за <b>{int(price)} ₽</b>{extra_note}{rep_txt}.\n\n"
        f"<i>{story}</i>",
    )