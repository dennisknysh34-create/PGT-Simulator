import json
import logging
import re
import time
import uuid
from typing import Any, Dict, List, Optional
import httpx
import config

logger = logging.getLogger(__name__)

OAUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
CHAT_URL = "https://gigachat.devices.sberbank.ru/api/v1/chat/completions"


def _extract_json(raw: str) -> Optional[Dict[str, Any]]:
    """Аккуратно вытаскивает JSON даже если модель обернула его в ```json ... ```."""
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fence:
        text = fence.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def _clip_btn(text: Any, fallback: str, max_len: int = 20) -> str:
    if not isinstance(text, str):
        return fallback
    cleaned = text.strip().replace("\n", " ")
    if not cleaned:
        return fallback
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


class GigaChatService:
    def __init__(self) -> None:
        self._token: Optional[str] = None
        self._expires_at: float = 0.0
        self._client = httpx.AsyncClient(
            verify=config.GIGACHAT_VERIFY_SSL,
            timeout=httpx.Timeout(25.0, connect=10.0),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _get_token(self) -> Optional[str]:
        if not config.GIGACHAT_CREDENTIALS:
            return None
        now = time.time()
        if self._token and now < self._expires_at - 60:
            return self._token

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "RqUID": str(uuid.uuid4()),
            "Authorization": f"Basic {config.GIGACHAT_CREDENTIALS}",
        }
        try:
            resp = await self._client.post(
                OAUTH_URL,
                headers=headers,
                data={"scope": config.GIGACHAT_SCOPE},
            )
            resp.raise_for_status()
            payload = resp.json()
            self._token = payload["access_token"]
            # expires_at приходит в миллисекундах
            self._expires_at = float(payload.get("expires_at", (now + 1500) * 1000)) / 1000.0
            return self._token
        except Exception as exc:
            logger.warning("GigaChat OAuth error: %s", exc)
            return None

    async def _ask_json(self, system_prompt: str, user_prompt: str, max_tokens: int = 450) -> Optional[Dict[str, Any]]:
        token = await self._get_token()
        if not token:
            return None

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body = {
            "model": config.GIGACHAT_MODEL,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.85,
            "max_tokens": max_tokens,
        }
        try:
            resp = await self._client.post(CHAT_URL, headers=headers, json=body)
            resp.raise_for_status()
            data = resp.json()
            choice = data["choices"][0]
            if choice.get("finish_reason") == "blacklist":
                logger.info("GigaChat returned blacklist; falling back to local template.")
                return None
            content = choice["message"]["content"]
            parsed = _extract_json(content)
            if not parsed:
                logger.warning("GigaChat invalid JSON: %s", content[:200])
            return parsed
        except Exception as exc:
            logger.warning("GigaChat completion error: %s", exc)
            return None

    # ------------------------------------------------------------------
    # 1. ГЕНЕРАЦИЯ ЛИЧНОГО ХОДА + ОПЦИОНАЛЬНОГО ПРЕДМЕТА ГМ
    # ------------------------------------------------------------------
    async def generate_personal_turn(
        self,
        player_name: str,
        rank_title: str,
        action_key: str,
        success: bool,
        outcome_summary: str,
        allow_item_drop: bool,
        item_effect_label: Optional[str] = None,
    ) -> Dict[str, Any]:
        action_names = {
            "temka": "намутил подработку/темку ради кэша",
            "vibe": "занялся собой (зал, стиль, луксмаксинг)",
            "bar": "сходил в локальный бар ПГТ",
            "bench": "вышел бесплатно отдохнуть на лавочку во дворе",
            "dvizh": "пошёл искать случайный движ по ПГТ",
        }
        system_prompt = (
            "Ты ведущий ироничной текстовой игры про жизнь друзей в российском ПГТ. "
            "Стиль: живой бытовой абсурд и самоирония, БЕЗ криминала, насилия, политики и пошлости. "
            "Пиши строго 2-3 коротких предложения. "
            + config.MEME_GLOSSARY
            + " Верни СТРОГО валидный JSON без лишнего текста."
        )
        item_instruction = (
            f"Также ты можешь (если ситуация располагает) выдать игроку забавный бытовой предмет/расходник "
            f"с эффектом «{item_effect_label}». Если хочешь выдать — поставь grant_item: true и заполни item_name (до 28 символов) и item_desc (до 70 символов)."
            if allow_item_drop and item_effect_label
            else "Поставь grant_item: false, item_name: null, item_desc: null."
        )
        user_prompt = (
            f"Игрок: {player_name} (ранг: {rank_title}).\n"
            f"Действие: {action_names.get(action_key, action_key)}.\n"
            f"Результат: {'УСПЕХ' if success else 'ПРОВАЛ'}. {outcome_summary}\n"
            f"{item_instruction}\n"
            'Формат JSON: {"story": "...", "grant_item": false, "item_name": null, "item_desc": null}'
        )

        res = await self._ask_json(system_prompt, user_prompt, max_tokens=320)
        fallback_text = config.FALLBACK_PERSONAL.get(action_key, config.FALLBACK_PERSONAL["dvizh"])[success]
        if not res or not isinstance(res.get("story"), str) or not res["story"].strip():
            return {"story": fallback_text, "grant_item": False, "item_name": None, "item_desc": None}

        grant = bool(res.get("grant_item")) and allow_item_drop and bool(res.get("item_name"))
        return {
            "story": res["story"].strip()[:450],
            "grant_item": grant,
            "item_name": str(res["item_name"]).strip()[:32] if grant else None,
            "item_desc": str(res.get("item_desc") or "Забавная находка с района").strip()[:80] if grant else None,
        }

    # ------------------------------------------------------------------
    # 2. ГЕНЕРАЦИЯ ГЛОБАЛЬНОГО ИВЕНТА И ПОДПИСЕЙ КНОПОК
    # ------------------------------------------------------------------
    async def generate_global_event(
        self,
        event_type: str,
        context_players: List[str],
        trophy_info: Optional[Dict[str, Any]] = None,
        owner_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        fb = config.FALLBACK_EVENTS[event_type]
        system_prompt = (
            "Ты ведущий ироничной многопользовательской игры про друзей в ПГТ. "
            "Придумывай смешные бытовые и социальные ситуации БЕЗ криминала, насилия и грубости. "
            "Заголовок: до 45 символов. Описание: 2-3 предложения. "
            "Подписи к кнопкам: СТРОГО 2-3 слова, до 18 символов, понятные по смыслу роли. "
            + config.MEME_GLOSSARY
            + " Верни СТРОГО валидный JSON."
        )

        names_str = ", ".join(context_players[:7]) if context_players else "жители ПГТ"
        if event_type == "pvp":
            role_spec = (
                "Механика: борьба за козырное место/приз на районе. "
                "Нужны ключи buttons: contend (претендовать за 300₽), support (вписаться за игрока), "
                "sabotage (сбить спесь за 350₽), watch (наблюдать со стороны)."
            )
        elif event_type == "scheme":
            role_spec = (
                "Механика: общая авантюра с дилеммой заключённого. "
                "Нужны ключи buttons: honest (вложиться честно 500₽), rat (перехитрить всех и унести кассу), "
                "disrupt (сорвать схему)."
            )
        elif event_type == "raid":
            role_spec = (
                "Механика: общий вызов ПГТ (нужно объединиться против внешней напасти/гостей/проверки). "
                "Нужны ключи buttons: join (выйти на общий отпор)."
            )
        else:
            t_desc = trophy_info["llm_desc"] if trophy_info else "редкий трофей района"
            own_part = f"Сейчас трофей у {owner_name}, остальные могут его перехватить." if owner_name else "Трофей пока ничей."
            role_spec = (
                f"Механика: борьба за уникальный трофей ({t_desc}). {own_part} "
                "Нужны ключи buttons: bid (бороться за свой кэш), loan_bid (взять микрозайм и в бой)."
            )

        user_prompt = (
            f"Активные жители чата: {names_str}.\n"
            f"{role_spec}\n"
            'Формат JSON: {"title": "...", "description": "...", "buttons": {...}}'
        )

        res = await self._ask_json(system_prompt, user_prompt, max_tokens=420)
        if not res or not isinstance(res.get("title"), str) or not isinstance(res.get("description"), str):
            return {
                "title": fb["title"],
                "description": fb["description"],
                "buttons": dict(fb["buttons"]),
            }

        raw_btns = res.get("buttons") if isinstance(res.get("buttons"), dict) else {}
        buttons = {}
        for k, default_lbl in fb["buttons"].items():
            buttons[k] = _clip_btn(raw_btns.get(k), default_lbl, max_len=19)

        return {
            "title": res["title"].strip()[:60],
            "description": res["description"].strip()[:450],
            "buttons": buttons,
        }

    # ------------------------------------------------------------------
    # 3. ГЕНЕРАЦИЯ ФИНАЛА ГЛОБАЛЬНОГО ИВЕНТА
    # ------------------------------------------------------------------
    async def generate_event_finale(
        self, title: str, event_type: str, dry_summary: str
    ) -> str:
        system_prompt = (
            "Ты ведущий игры про друзей в ПГТ. Тебе даётся сухая сводка итогов события. "
            "Напиши живой ироничный финал на 2-3 предложения с упоминанием ников из сводки, "
            "НЕ придумывай новые цифры (цифры бот выведет ниже сам). Без криминала и пошлости. "
            + config.MEME_GLOSSARY
            + ' Верни СТРОГО JSON: {"finale": "..."}'
        )
        user_prompt = f"Событие ({event_type}): {title}\nСводка: {dry_summary}"
        res = await self._ask_json(system_prompt, user_prompt, max_tokens=260)
        if res and isinstance(res.get("finale"), str) and res["finale"].strip():
            return res["finale"].strip()[:450]
        return "Разборка на районе подошла к концу — эмоции улеглись, а расклад сил в ПГТ заметно поменялся."