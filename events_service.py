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
    get_rank_info,
    roll_combat_power,
)
from gigachat_service import GigaChatService


async def launch_global_event(
    db: Database, llm: GigaChatService, chat_id: int
) -> Tuple[bool, Optional[Dict[str, Any]], str]:
    """Пытается запустить глобальный ивент. Возвращает (ok, event_dict, error_or_info)."""
    state = await db.ensure_chat(chat_id)
    now = time.time()

    open_ev = await db.get_open_event(chat_id)
    if open_ev:
        left = open_ev["closes_at"] - now
        return False, None, f"В ПГТ уже идёт событие «<b>{open_ev['title']}</b>» (до конца: {format_cd(left)})."

    if now < state["next_event_at"]:
        return False, None, f"Район переводит дух. Следующее событие можно запустить через <b>{format_cd(state['next_event_at'] - now)}</b>."

    players = await db.get_chat_players(chat_id)
    names = [p["full_name"] for p in players[:7]]

    # Выбор типа события (V3 вероятности)
    can_unique = (now - state["last_unique_event_at"]) >= config.UNIQUE_EVENT_COOLDOWN_SEC
    r = random.random()
    trophy_key: Optional[str] = None
    trophy_info: Optional[Dict[str, Any]] = None
    owner_name: Optional[str] = None

    if can_unique and r < 0.18:
        cand = random.choice(["chist", "vesta"])
        own = await db.get_unique_owner(chat_id, cand)
        if own["owner_user_id"] is None or (now - own["acquired_at"]) >= config.UNIQUE_IMMUNITY_SEC:
            event_type = "unique"
            trophy_key = cand
            trophy_info = config.COMPANIONS["chist"] if cand == "chist" else config.CARS["vesta"]
            if own["owner_user_id"]:
                owner_p = await db.get_player(chat_id, own["owner_user_id"])
                owner_name = owner_p["full_name"] if owner_p else None
        else:
            event_type = "pvp"
    elif r < 0.52:
        event_type = "pvp"
    elif r < 0.80:
        event_type = "scheme"
    else:
        event_type = "raid"

    gen = await llm.generate_global_event(
        event_type=event_type,
        context_players=names,
        trophy_info=trophy_info,
        owner_name=owner_name,
    )

    closes_at = now + config.EVENT_WINDOW_SEC
    ev_id = await db.create_event(
        chat_id=chat_id,
        event_type=event_type,
        trophy_key=trophy_key,
        title=gen["title"],
        description=gen["description"],
        buttons=gen["buttons"],
        closes_at=closes_at,
    )
    ev = await db.get_event_by_id(ev_id)
    return True, ev, ""


def format_event_card(
    ev: Dict[str, Any], actions: List[Dict[str, Any]], players_map: Dict[int, Dict[str, Any]]
) -> str:
    type_labels = {
        "pvp": "⚔️ Делёжка точки (PvP и коалиции)",
        "scheme": "💼 Мутная схема (тайный выбор)",
        "raid": "🛡 Общий движ ПГТ (кооператив + MVP)",
        "unique": "★ ОХОТА ЗА УНИКАЛЬНЫМ ТРОФЕЕМ",
    }
    left = max(0.0, ev["closes_at"] - time.time())
    lines = [
        f"<b>{type_labels.get(ev['event_type'], 'Событие ПГТ')}</b>",
        f"<b>«{ev['title']}»</b>",
        "",
        f"<i>{ev['description']}</i>",
        "",
    ]

    if ev["event_type"] == "unique" and ev["trophy_key"]:
        t_meta = config.COMPANIONS["chist"] if ev["trophy_key"] == "chist" else config.CARS["vesta"]
        lines.append(
            f"🏆 Трофей: <b>{t_meta['name']}</b> | Вход: <b>{t_meta['cost']} ₽</b> | Содержание: {t_meta['upkeep']} ₽/день"
        )
        lines.append("")

    # Скрываем конкретный выбор в «Мутной схеме», в остальных показываем открыто
    if actions:
        lines.append(f"👥 Участвуют ({len(actions)}/{config.EVENT_MIN_PARTICIPANTS} мин.):")
        for a in actions:
            pname = players_map.get(a["user_id"], {}).get("full_name", "Житель")
            if ev["event_type"] == "scheme":
                lines.append(f"• {pname} — <i>выбор скрыт 🤫</i>")
            elif a["action"] == "contend":
                lines.append(f"• {pname} — 🔥 претендует")
            elif a["action"] == "support":
                tname = players_map.get(a["target_user_id"], {}).get("full_name", "кого-то")
                lines.append(f"• {pname} — 🤝 за {tname}")
            elif a["action"] == "sabotage":
                tname = players_map.get(a["target_user_id"], {}).get("full_name", "кого-то")
                lines.append(f"• {pname} — 🧱 против {tname}")
            elif a["action"] == "watch":
                lines.append(f"• {pname} — 👀 наблюдает")
            elif a["action"] == "join":
                lines.append(f"• {pname} — 🛡 в строю")
            elif a["action"] in ("bid", "loan_bid"):
                tag = " (в микрозайм 💳)" if a["used_loan"] else ""
                lines.append(f"• {pname} — 🥊 в деле{tag}")
    else:
        lines.append(f"👥 Пока никто не вписался (нужно минимум {config.EVENT_MIN_PARTICIPANTS} чел.).")

    lines.append(f"\n⏳ До итогов: <b>{format_cd(left)}</b>")
    return "\n".join(lines)


async def register_event_action(
    db: Database,
    chat_id: int,
    event_id: int,
    user_id: int,
    action: str,
    target_user_id: Optional[int] = None,
) -> Tuple[bool, str, bool]:
    """
    Регистрирует участие игрока в глобальном ивенте.
    Возвращает: (ok, feedback_text, should_resolve_now).
    """
    ev = await db.get_event_by_id(event_id)
    if not ev or ev["status"] != "open":
        return False, "Событие уже закрыто.", False

    p = await db.get_player(chat_id, user_id)
    if not p:
        return False, "Сначала создай профиль через /me.", False

    existing = [a for a in await db.get_event_actions(event_id) if a["user_id"] == user_id]
    if existing:
        return False, "Ты уже сделал ход в этом событии!", False

    used_loan = False
    # Проверка денег и условий входа
    if ev["event_type"] == "pvp":
        if action == "contend":
            if p["cash"] < 300:
                return False, "Нужно 300 ₽ для входа в борьбу.", False
            await db.update_player(chat_id, user_id, cash=p["cash"] - 300)
        elif action == "sabotage":
            if p["cash"] < 350:
                return False, "Нужно 350 ₽, чтобы сбить спесь.", False
            if target_user_id == user_id:
                return False, "Нельзя саботировать самого себя.", False
            await db.update_player(chat_id, user_id, cash=p["cash"] - 350)
        elif action == "support" and target_user_id == user_id:
            return False, "Нельзя вписаться за самого себя.", False

    elif ev["event_type"] == "scheme":
        if action == "honest":
            if p["cash"] < 500:
                return False, "Для честного вклада нужно 500 ₽.", False
            await db.update_player(chat_id, user_id, cash=p["cash"] - 500)

    elif ev["event_type"] == "unique":
        t_key = ev["trophy_key"]
        t_meta = config.COMPANIONS["chist"] if t_key == "chist" else config.CARS["vesta"]
        own = await db.get_unique_owner(chat_id, t_key)
        if own["owner_user_id"] == user_id:
            return False, "Ты уже владеешь этим трофеем и защищаешь его автоматически (+12% к Мощи)!", False
        if p["mental"] < 20:
            return False, "В состоянии Тильта (<20 Менталки) нельзя бороться за ★ Уникальный трофей!", False

        entry = float(t_meta["cost"])
        if action == "bid":
            if p["cash"] < entry:
                return False, f"Нужно {int(entry)} ₽ (у тебя {int(p['cash'])} ₽). Попробуй кнопку микрозайма!", False
            await db.update_player(chat_id, user_id, cash=p["cash"] - entry)
        elif action == "loan_bid":
            rank_num, _, _ = get_rank_info(p["status"])
            if rank_num < config.LOAN_MIN_RANK:
                return False, f"Микрозаймы выдают с {config.LOAN_MIN_RANK}-го ранга.", False
            if p["loan_debt"] > 0:
                return False, "У тебя уже висит непогашенный микрозайм!", False
            needed = max(0.0, entry - p["cash"])
            if needed <= 0:
                await db.update_player(chat_id, user_id, cash=p["cash"] - entry)
            elif needed > config.LOAN_MAX_AMOUNT:
                return False, f"Максимальный займ — {config.LOAN_MAX_AMOUNT} ₽, не хватает на вход.", False
            else:
                used_loan = True
                debt = needed * config.LOAN_INIT_FEE_MULT
                await db.update_player(
                    chat_id, user_id, cash=0.0, loan_debt=debt, loan_days=0
                )

    await db.upsert_event_action(event_id, user_id, action, target_user_id, used_loan)
    await db.update_player(chat_id, user_id, last_active_at=time.time())

    # Досрочное закрытие, если отметились все активные жители чата
    all_actions = await db.get_event_actions(event_id)
    total_players = len(await db.get_chat_players(chat_id))
    target_close = min(max(config.EVENT_MIN_PARTICIPANTS, total_players), config.CHAT_ACTIVE_SIZE)
    should_close = len(all_actions) >= target_close and total_players >= config.EVENT_MIN_PARTICIPANTS
    msg = "Ход принят! Микрозайм оформлен 💳" if used_loan else "Ход принят!"
    return True, msg, should_close


# ==============================================================================
# РАСЧЁТ ИТОГОВ ГЛОБАЛЬНОГО ИВЕНТА (БАЛАНС V3)
# ==============================================================================
async def resolve_global_event(
    db: Database, llm: GigaChatService, event_id: int
) -> Optional[Tuple[int, str]]:
    ev = await db.get_event_by_id(event_id)
    if not ev or ev["status"] != "open":
        return None

    chat_id = ev["chat_id"]
    actions = await db.get_event_actions(event_id)
    now = time.time()

    # Срыв ивента (< 3 участников): возвращаем ставки, КД 30 минут
    if len(actions) < config.EVENT_MIN_PARTICIPANTS:
        for a in actions:
            p = await db.get_player(chat_id, a["user_id"])
            if not p:
                continue
            refund = 0.0
            if ev["event_type"] == "pvp" and a["action"] == "contend":
                refund = 300.0
            elif ev["event_type"] == "pvp" and a["action"] == "sabotage":
                refund = 350.0
            elif ev["event_type"] == "scheme" and a["action"] == "honest":
                refund = 500.0
            elif ev["event_type"] == "unique":
                t_meta = config.COMPANIONS["chist"] if ev["trophy_key"] == "chist" else config.CARS["vesta"]
                if a["used_loan"]:
                    await db.update_player(chat_id, a["user_id"], loan_debt=0.0, loan_days=0)
                else:
                    refund = float(t_meta["cost"])
            if refund > 0:
                await db.update_player(chat_id, a["user_id"], cash=p["cash"] + refund)

        await db.close_event(event_id, "cancelled")
        await db.update_chat_state(chat_id, next_event_at=now + config.EVENT_CANCEL_CD)
        return (
            chat_id,
            f"💨 Событие «<b>{ev['title']}</b>» сорвалось — собралось меньше {config.EVENT_MIN_PARTICIPANTS} человек. "
            f"Все ставки возвращены, следующий запуск доступен через 30 минут.",
        )

    await db.close_event(event_id, "closed")
    updates_state = {"next_event_at": now + config.EVENT_GLOBAL_CD}
    if ev["event_type"] == "unique":
        updates_state["last_unique_event_at"] = now
    await db.update_chat_state(chat_id, **updates_state)

    players = await db.get_chat_players(chat_id)
    pmap = {p["user_id"]: p for p in players}
    leader_id = players[0]["user_id"] if players else None
    sorted_ids = [p["user_id"] for p in players]

    report_lines: List[str] = []
    dry_notes: List[str] = []

    # ------------------------------------------------------------------
    # 1. PVP: ДЕЛЁЖКА ТОЧКИ
    # ------------------------------------------------------------------
    if ev["event_type"] == "pvp":
        contenders = [a["user_id"] for a in actions if a["action"] == "contend"]
        supporters: Dict[int, List[int]] = {}
        sabotages: Dict[int, List[int]] = {}
        watchers = [a["user_id"] for a in actions if a["action"] == "watch"]

        for a in actions:
            if a["action"] == "support" and a["target_user_id"]:
                supporters.setdefault(a["target_user_id"], []).append(a["user_id"])
            elif a["action"] == "sabotage" and a["target_user_id"]:
                sabotages.setdefault(a["target_user_id"], []).append(a["user_id"])

        for uid in watchers:
            p = pmap[uid]
            await db.update_player(chat_id, uid, status=p["status"] + 20)
            report_lines.append(f"👀 <b>{p['full_name']}</b> спокойно понаблюдал (+20 Статуса)")

        if len(contenders) >= 2:
            scores: Dict[int, float] = {}
            for uid in contenders:
                p = pmap[uid]
                its = await db.get_player_items(chat_id, uid)
                pw, used_id = roll_combat_power(p, its, consume_buffs=True)
                if used_id:
                    await db.delete_gm_item(used_id)
                for sup_id in supporters.get(uid, []):
                    sup_its = await db.get_player_items(chat_id, sup_id)
                    pw += 4.0 + 0.12 * get_effective_vibe(pmap[sup_id], sup_its)
                sab_cnt = len(sabotages.get(uid, []))
                if sab_cnt > 0:
                    pw *= 0.72 ** sab_cnt
                scores[uid] = pw

            winner_id = max(contenders, key=lambda u: scores[u])
            winner = pmap[winner_id]
            winner_pos = (sorted_ids.index(winner_id) + 1) if winner_id in sorted_ids else 1

            # Саботажники получают +20 Статуса, если цель реально проиграла
            for tgt_id, sabs in sabotages.items():
                if tgt_id != winner_id:
                    for sid in sabs:
                        sp = pmap[sid]
                        await db.update_player(chat_id, sid, status=sp["status"] + 20)
                        report_lines.append(f"🧱 <b>{sp['full_name']}</b> удачно сбил спесь (+20 Статуса)")

            pot = 300.0 * len(contenders) + 300.0
            stolen_status = 40.0
            losers_names = []
            for uid in contenders:
                if uid == winner_id:
                    continue
                lp = pmap[uid]
                losers_names.append(lp["full_name"])
                if await consume_status_shield(db, chat_id, uid):
                    report_lines.append(f"🛡 <b>{lp['full_name']}</b> проиграл, но щит спас Статус!")
                    continue
                loss = min(160.0, max(20.0, lp["status"] * 0.035))
                if uid == leader_id and winner_pos > 3:
                    loss = min(200.0, loss * 1.5)
                loss = min(lp["status"], loss)
                await db.update_player(chat_id, uid, status=lp["status"] - loss)
                stolen_status += loss
                report_lines.append(f"📉 <b>{lp['full_name']}</b> уступил (-{int(round(loss))} Статуса)")

            sups = supporters.get(winner_id, [])
            if sups:
                w_cash, w_st = pot * 0.75, stolen_status * 0.75
                await add_cash_with_loan(db, chat_id, winner_id, w_cash)
                await db.update_player(chat_id, winner_id, status=winner["status"] + w_st)
                report_lines.insert(0, f"🏆 <b>{winner['full_name']}</b> забрал точку (+{int(round(w_st))} Статуса, +{int(round(w_cash))} ₽)")
                for sup_id in sups:
                    sp = pmap[sup_id]
                    s_cash, s_st = (pot * 0.25) / len(sups), (stolen_status * 0.25) / len(sups)
                    await add_cash_with_loan(db, chat_id, sup_id, s_cash)
                    await db.update_player(chat_id, sup_id, status=sp["status"] + s_st)
                    report_lines.append(f"🤝 <b>{sp['full_name']}</b> вписался за победителя (+{int(round(s_st))} Статуса, +{int(round(s_cash))} ₽)")
            else:
                await add_cash_with_loan(db, chat_id, winner_id, pot)
                await db.update_player(chat_id, winner_id, status=winner["status"] + stolen_status)
                report_lines.insert(0, f"🏆 <b>{winner['full_name']}</b> в соло забрал точку (+{int(round(stolen_status))} Статуса, +{int(round(pot))} ₽)")

            dry_notes.append(f"Победил {winner['full_name']}, перебив {', '.join(losers_names)}.")

        elif len(contenders) == 1:
            uid = contenders[0]
            p = pmap[uid]
            await add_cash_with_loan(db, chat_id, uid, 450.0)
            await db.update_player(chat_id, uid, status=p["status"] + 35)
            report_lines.insert(0, f"🏆 <b>{p['full_name']}</b> забрал точку без боя (+35 Статуса, +450 ₽)")
            dry_notes.append(f"{p['full_name']} забрал приз без конкурентов.")
        else:
            report_lines.append("🤷 Никто не решился претендовать на точку — разошлись миром.")
            dry_notes.append("Все постеснялись зайти в борьбу.")

    # ------------------------------------------------------------------
    # 2. SCHEME: МУТНАЯ СХЕМА (ДИЛЕММА ЗАКЛЮЧЁННОГО)
    # ------------------------------------------------------------------
    elif ev["event_type"] == "scheme":
        honest = [a["user_id"] for a in actions if a["action"] == "honest"]
        rats = [a["user_id"] for a in actions if a["action"] == "rat"]
        disruptors = [a["user_id"] for a in actions if a["action"] == "disrupt"]
        bank = 500.0 * len(honest)

        if len(rats) == 0:
            for uid in honest:
                p = pmap[uid]
                await add_cash_with_loan(db, chat_id, uid, 500.0 * 1.75)
                await db.update_player(chat_id, uid, status=p["status"] + 70)
                report_lines.append(f"🤝 <b>{p['full_name']}</b> вложился честно (+70 Статуса, +875 ₽)")
            for uid in disruptors:
                p = pmap[uid]
                await db.update_player(chat_id, uid, status=p["status"] + 15)
                report_lines.append(f"💥 <b>{p['full_name']}</b> зря суетился (+15 Статуса)")
            dry_notes.append("Все сработали честно без крыс и подняли отличный куш.")

        elif len(rats) < 0.5 * len(actions):
            share = (bank * 0.80 + 250.0) / len(rats)
            rat_names = []
            for uid in rats:
                p = pmap[uid]
                rat_names.append(p["full_name"])
                await add_cash_with_loan(db, chat_id, uid, share)
                await db.update_player(
                    chat_id, uid, status=p["status"] + 30, mental=max(0.0, p["mental"] - 5)
                )
                report_lines.append(f"🐀 <b>{p['full_name']}</b> унёс кассу (+{int(round(share))} ₽, +30 Статуса, -5 Менталки)")
            for uid in honest:
                p = pmap[uid]
                await db.update_player(chat_id, uid, mental=max(0.0, p["mental"] - 8))
                report_lines.append(f"🤡 <b>{p['full_name']}</b> поверил людям (-500 ₽, -8 Менталки)")
            for uid in disruptors:
                report_lines.append(f"💥 <b>{pmap[uid]['full_name']}</b> не успел сорвать схему (0)")
            dry_notes.append(f"Схему кинули {', '.join(rat_names)} и унесли почти весь общак честных.")

        else:
            fines = 0.0
            for uid in rats:
                p = pmap[uid]
                fine = min(p["cash"], 400.0)
                fines += fine
                st_loss = 0.0 if await consume_status_shield(db, chat_id, uid) else 40.0
                await db.update_player(
                    chat_id, uid, cash=p["cash"] - fine, status=max(0.0, p["status"] - st_loss)
                )
                report_lines.append(f"🔥 <b>{p['full_name']}</b> спалился на жадности (-{int(fine)} ₽, -{int(st_loss)} Статуса)")
            if disruptors:
                d_share = (fines + 350.0) / len(disruptors)
                for uid in disruptors:
                    p = pmap[uid]
                    await add_cash_with_loan(db, chat_id, uid, d_share)
                    await db.update_player(chat_id, uid, status=p["status"] + 65)
                    report_lines.append(f"💥 <b>{p['full_name']}</b> вовремя сорвал схему (+65 Статуса, +{int(round(d_share))} ₽)")
            for uid in honest:
                p = pmap[uid]
                await add_cash_with_loan(db, chat_id, uid, 250.0)
                report_lines.append(f"🤝 <b>{p['full_name']}</b> успел вернуть половину вклада (+250 ₽)")
            dry_notes.append("Желающих унести кассу оказалось слишком много — схема сгорела.")

    # ------------------------------------------------------------------
    # 3. RAID: ОБЩИЙ ДВИЖ (КООП + MVP)
    # ------------------------------------------------------------------
    elif ev["event_type"] == "raid":
        avg_v_terms = []
        for pl in players:
            its = await db.get_player_items(chat_id, pl["user_id"])
            avg_v_terms.append(10.0 * math.log(1.0 + get_effective_vibe(pl, its) / 8.0) + 9.0)
        avg_pw = sum(avg_v_terms) / max(1, len(avg_v_terms))
        threshold = avg_pw * 0.78 * len(actions)

        contribs: List[Tuple[int, float]] = []
        for a in actions:
            uid = a["user_id"]
            its = await db.get_player_items(chat_id, uid)
            pw, used_id = roll_combat_power(pmap[uid], its, consume_buffs=True)
            if used_id:
                await db.delete_gm_item(used_id)
            contribs.append((uid, pw))

        total_pw = sum(c[1] for c in contribs)
        part_ids = {c[0] for c in contribs}

        if total_pw >= threshold:
            mvp_id = max(contribs, key=lambda x: x[1])[0]
            for uid, pw in contribs:
                p = pmap[uid]
                st_add = 50 + (85 if uid == mvp_id else 0)
                await add_cash_with_loan(db, chat_id, uid, 450.0)
                await db.update_player(chat_id, uid, status=p["status"] + st_add)
                tag = " ⭐ MVP!" if uid == mvp_id else ""
                report_lines.append(f"🛡 <b>{p['full_name']}</b> внёс {pw:.1f} мощи (+{st_add} Статуса, +450 ₽){tag}")

            for pl in players:
                if pl["user_id"] not in part_ids and (now - pl["last_active_at"]) <= 86400:
                    await db.update_player(
                        chat_id,
                        pl["user_id"],
                        status=max(0.0, pl["status"] - 20),
                        badge="Воздухан ПГТ 💨",
                        badge_until=now + 86400,
                    )
                    report_lines.append(f"💨 <b>{pl['full_name']}</b> отсиделся дома (-20 Статуса, клеймо Воздухан)")
            dry_notes.append(f"Район успешно отбился! MVP стал {pmap[mvp_id]['full_name']}.")
        else:
            for pl in players:
                if (now - pl["last_active_at"]) <= 86400:
                    await db.update_player(
                        chat_id,
                        pl["user_id"],
                        status=max(0.0, pl["status"] - 30),
                        cash=max(0.0, pl["cash"] - 250),
                    )
            report_lines.append(f"💀 Не хватило сил ({total_pw:.1f} / {threshold:.1f}). Все активные жители потеряли -30 Статуса и -250 ₽.")
            dry_notes.append("Район не смог отбиться, все активные жители попали на штраф.")

    # ------------------------------------------------------------------
    # 4. UNIQUE: БОРЬБА ЗА ★ УНИКАЛЬНЫЙ ТРОФЕЙ
    # ------------------------------------------------------------------
    elif ev["event_type"] == "unique":
        t_key = ev["trophy_key"]
        t_meta = config.COMPANIONS["chist"] if t_key == "chist" else config.CARS["vesta"]
        own = await db.get_unique_owner(chat_id, t_key)
        owner_id = own["owner_user_id"]

        bidders: List[Tuple[int, float]] = []
        if owner_id and owner_id in pmap:
            its = await db.get_player_items(chat_id, owner_id)
            pw, used_id = roll_combat_power(pmap[owner_id], its, consume_buffs=True)
            if used_id:
                await db.delete_gm_item(used_id)
            bidders.append((owner_id, pw * 1.12))

        for a in actions:
            uid = a["user_id"]
            if uid == owner_id:
                continue
            p = pmap[uid]
            its = await db.get_player_items(chat_id, uid)
            pw, used_id = roll_combat_power(p, its, consume_buffs=True)
            if used_id:
                await db.delete_gm_item(used_id)
            rank_num, _, _ = get_rank_info(p["status"])
            if rank_num < 8:
                pw *= 0.88
            bidders.append((uid, pw))

        if bidders:
            winner_id, win_pw = max(bidders, key=lambda x: x[1])
            winner = pmap[winner_id]
            if owner_id == winner_id:
                report_lines.append(f"🛡 <b>{winner['full_name']}</b> защитил <b>{t_meta['name']}</b> (мощь {win_pw:.1f})!")
                dry_notes.append(f"{winner['full_name']} удержал {t_meta['name']}, отбив всех претендентов.")
            else:
                if owner_id and owner_id in pmap:
                    old_p = pmap[owner_id]
                    if t_key == "chist":
                        await db.update_player(chat_id, owner_id, companion=None, companion_warn=0)
                    else:
                        await db.update_player(chat_id, owner_id, car=None, car_warn=0)
                    report_lines.append(f"💔 <b>{old_p['full_name']}</b> потерял <b>{t_meta['name']}</b>!")
                if t_key == "chist":
                    await db.update_player(chat_id, winner_id, companion="chist", companion_warn=0, companion_acquired_at=now)
                else:
                    await db.update_player(chat_id, winner_id, car="vesta", car_warn=0, car_acquired_at=now)
                await db.set_unique_owner(chat_id, t_key, winner_id)
                report_lines.insert(0, f"🏆 <b>{winner['full_name']}</b> забрал <b>{t_meta['name']}</b> (мощь {win_pw:.1f})!")
                dry_notes.append(f"{winner['full_name']} выиграл борьбу за уникальный трофей {t_meta['name']}!")

    finale_story = await llm.generate_event_finale(
        ev["title"], ev["event_type"], " ".join(dry_notes)
    )
    text = (
        f"🏁 <b>Итоги события «{ev['title']}»</b>\n\n"
        f"<i>{finale_story}</i>\n\n"
        + "\n".join(report_lines)
    )
    return chat_id, text