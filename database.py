import json
import logging
import os
import sqlite3
import ssl
import time
from typing import Any, Dict, List, Optional, Sequence

import aiosqlite
import config

try:
    import asyncpg
except ImportError:
    asyncpg = None

logger = logging.getLogger(__name__)


def _to_pg_sql(sql: str) -> str:
    """Переводит позиционные плейсхолдеры ? -> $1, $2, ... для asyncpg."""
    parts = sql.split("?")
    if len(parts) == 1:
        return sql
    out = [parts[0]]
    for idx, part in enumerate(parts[1:], start=1):
        out.append(f"${idx}")
        out.append(part)
    return "".join(out)


PG_DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS players (
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        username TEXT NOT NULL,
        full_name TEXT NOT NULL,
        status DOUBLE PRECISION NOT NULL DEFAULT 0,
        cash DOUBLE PRECISION NOT NULL DEFAULT 500,
        vibe DOUBLE PRECISION NOT NULL DEFAULT 10,
        mental DOUBLE PRECISION NOT NULL DEFAULT 65,
        location TEXT NOT NULL DEFAULT 'pgt',

        companion TEXT DEFAULT NULL,
        companion_warn INTEGER NOT NULL DEFAULT 0,
        companion_acquired_at DOUBLE PRECISION NOT NULL DEFAULT 0,

        car TEXT DEFAULT NULL,
        car_warn INTEGER NOT NULL DEFAULT 0,
        car_acquired_at DOUBLE PRECISION NOT NULL DEFAULT 0,

        loan_debt DOUBLE PRECISION NOT NULL DEFAULT 0,
        loan_days INTEGER NOT NULL DEFAULT 0,

        last_personal_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        turns_today INTEGER NOT NULL DEFAULT 0,
        last_turn_day TEXT NOT NULL DEFAULT '',
        gm_items_today INTEGER NOT NULL DEFAULT 0,
        gm_items_day TEXT NOT NULL DEFAULT '',

        badge TEXT DEFAULT NULL,
        badge_until DOUBLE PRECISION NOT NULL DEFAULT 0,
        last_active_at DOUBLE PRECISION NOT NULL DEFAULT 0,

        duel_shield_until DOUBLE PRECISION NOT NULL DEFAULT 0,
        duel_retry_until DOUBLE PRECISION NOT NULL DEFAULT 0,
        last_trade_at DOUBLE PRECISION NOT NULL DEFAULT 0,

        PRIMARY KEY (chat_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS gm_items (
        id SERIAL PRIMARY KEY,
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        name TEXT NOT NULL,
        description TEXT NOT NULL,
        effect_type TEXT NOT NULL,
        rarity TEXT NOT NULL DEFAULT 'consumable',
        consumable INTEGER NOT NULL DEFAULT 1,
        active INTEGER NOT NULL DEFAULT 0,
        expires_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        created_at DOUBLE PRECISION NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chat_state (
        chat_id BIGINT PRIMARY KEY,
        created_at DOUBLE PRECISION NOT NULL,
        next_event_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        last_unique_event_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        last_midnight_day TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS unique_trophies (
        chat_id BIGINT NOT NULL,
        trophy_key TEXT NOT NULL,
        owner_user_id BIGINT DEFAULT NULL,
        acquired_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        PRIMARY KEY (chat_id, trophy_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS global_events (
        id SERIAL PRIMARY KEY,
        chat_id BIGINT NOT NULL,
        event_type TEXT NOT NULL,
        trophy_key TEXT DEFAULT NULL,
        title TEXT NOT NULL,
        description TEXT NOT NULL,
        buttons_json TEXT NOT NULL,
        message_id BIGINT DEFAULT NULL,
        status TEXT NOT NULL DEFAULT 'open',
        created_at DOUBLE PRECISION NOT NULL,
        closes_at DOUBLE PRECISION NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_actions (
        event_id INTEGER NOT NULL REFERENCES global_events(id) ON DELETE CASCADE,
        user_id BIGINT NOT NULL,
        action TEXT NOT NULL,
        target_user_id BIGINT DEFAULT NULL,
        used_loan INTEGER NOT NULL DEFAULT 0,
        created_at DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (event_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pending_offers (
        id SERIAL PRIMARY KEY,
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        offer_type TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        message_id BIGINT DEFAULT NULL,
        status TEXT NOT NULL DEFAULT 'open',
        created_at DOUBLE PRECISION NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS duels (
        id SERIAL PRIMARY KEY,
        chat_id BIGINT NOT NULL,
        challenger_id BIGINT NOT NULL,
        defender_id BIGINT NOT NULL,
        duel_type TEXT NOT NULL,
        bet DOUBLE PRECISION NOT NULL DEFAULT 0,
        extra_json TEXT NOT NULL DEFAULT '{}',
        message_id BIGINT DEFAULT NULL,
        status TEXT NOT NULL DEFAULT 'open',
        created_at DOUBLE PRECISION NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trade_offers (
        id SERIAL PRIMARY KEY,
        chat_id BIGINT NOT NULL,
        seller_id BIGINT NOT NULL,
        buyer_id BIGINT NOT NULL,
        asset_type TEXT NOT NULL,
        asset_ref TEXT NOT NULL,
        price DOUBLE PRECISION NOT NULL,
        message_id BIGINT DEFAULT NULL,
        status TEXT NOT NULL DEFAULT 'open',
        created_at DOUBLE PRECISION NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL
    )
    """,
]

SQLITE_DDL_SCRIPT = """
CREATE TABLE IF NOT EXISTS players (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    full_name TEXT NOT NULL,
    status REAL NOT NULL DEFAULT 0,
    cash REAL NOT NULL DEFAULT 500,
    vibe REAL NOT NULL DEFAULT 10,
    mental REAL NOT NULL DEFAULT 65,
    location TEXT NOT NULL DEFAULT 'pgt',

    companion TEXT DEFAULT NULL,
    companion_warn INTEGER NOT NULL DEFAULT 0,
    companion_acquired_at REAL NOT NULL DEFAULT 0,

    car TEXT DEFAULT NULL,
    car_warn INTEGER NOT NULL DEFAULT 0,
    car_acquired_at REAL NOT NULL DEFAULT 0,

    loan_debt REAL NOT NULL DEFAULT 0,
    loan_days INTEGER NOT NULL DEFAULT 0,

    last_personal_at REAL NOT NULL DEFAULT 0,
    turns_today INTEGER NOT NULL DEFAULT 0,
    last_turn_day TEXT NOT NULL DEFAULT '',
    gm_items_today INTEGER NOT NULL DEFAULT 0,
    gm_items_day TEXT NOT NULL DEFAULT '',

    badge TEXT DEFAULT NULL,
    badge_until REAL NOT NULL DEFAULT 0,
    last_active_at REAL NOT NULL DEFAULT 0,

    duel_shield_until REAL NOT NULL DEFAULT 0,
    duel_retry_until REAL NOT NULL DEFAULT 0,
    last_trade_at REAL NOT NULL DEFAULT 0,

    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS gm_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    effect_type TEXT NOT NULL,
    rarity TEXT NOT NULL DEFAULT 'consumable',
    consumable INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS chat_state (
    chat_id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    next_event_at REAL NOT NULL DEFAULT 0,
    last_unique_event_at REAL NOT NULL DEFAULT 0,
    last_midnight_day TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS unique_trophies (
    chat_id INTEGER NOT NULL,
    trophy_key TEXT NOT NULL,
    owner_user_id INTEGER DEFAULT NULL,
    acquired_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, trophy_key)
);

CREATE TABLE IF NOT EXISTS global_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    trophy_key TEXT DEFAULT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    buttons_json TEXT NOT NULL,
    message_id INTEGER DEFAULT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    closes_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS event_actions (
    event_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    target_user_id INTEGER DEFAULT NULL,
    used_loan INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    PRIMARY KEY (event_id, user_id),
    FOREIGN KEY (event_id) REFERENCES global_events(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS pending_offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    offer_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    message_id INTEGER DEFAULT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS duels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    challenger_id INTEGER NOT NULL,
    defender_id INTEGER NOT NULL,
    duel_type TEXT NOT NULL,
    bet REAL NOT NULL DEFAULT 0,
    extra_json TEXT NOT NULL DEFAULT '{}',
    message_id INTEGER DEFAULT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS trade_offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    seller_id INTEGER NOT NULL,
    buyer_id INTEGER NOT NULL,
    asset_type TEXT NOT NULL,
    asset_ref TEXT NOT NULL,
    price REAL NOT NULL,
    message_id INTEGER DEFAULT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
"""


class Database:
    def __init__(
        self,
        database_url: str = config.DATABASE_URL,
        db_path: str = config.DB_PATH,
    ):
        self.database_url = database_url
        self.db_path = db_path
        self.use_pg = bool(database_url)
        self.pool: Any = None
        self.conn: Optional[aiosqlite.Connection] = None

    @property
    def backend_name(self) -> str:
        return "PostgreSQL (Supabase)" if self.use_pg else f"SQLite ({self.db_path})"

    async def _ensure_sqlite_column(self, table: str, column: str, col_def: str) -> None:
        cur = await self.conn.execute(f"PRAGMA table_info({table})")
        existing = {row["name"] for row in await cur.fetchall()}
        if column not in existing:
            await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")

    async def init(self) -> None:
        if self.use_pg:
            if asyncpg is None:
                raise RuntimeError("Пакет asyncpg не установлен! Обнови requirements.txt.")
            ssl_ctx = ssl.create_default_context()
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE
            # statement_cache_size=0 обеспечивает совместимость и с Session (5432), и с Transaction (6543) пулером Supabase
            self.pool = await asyncpg.create_pool(
                dsn=self.database_url,
                min_size=1,
                max_size=5,
                timeout=20.0,
                command_timeout=20.0,
                statement_cache_size=0,
                ssl=ssl_ctx,
            )
            async with self.pool.acquire() as conn:
                for stmt in PG_DDL_STATEMENTS:
                    await conn.execute(stmt)
            logger.info("База данных подключена: PostgreSQL (Supabase)")
            await self._maybe_import_sqlite_to_pg()
        else:
            self.conn = await aiosqlite.connect(self.db_path)
            self.conn.row_factory = aiosqlite.Row
            await self.conn.execute("PRAGMA journal_mode=WAL;")
            await self.conn.execute("PRAGMA foreign_keys=ON;")
            await self.conn.executescript(SQLITE_DDL_SCRIPT)
            await self._ensure_sqlite_column("players", "duel_shield_until", "REAL NOT NULL DEFAULT 0")
            await self._ensure_sqlite_column("players", "duel_retry_until", "REAL NOT NULL DEFAULT 0")
            await self._ensure_sqlite_column("players", "last_trade_at", "REAL NOT NULL DEFAULT 0")
            await self._ensure_sqlite_column("gm_items", "rarity", "TEXT NOT NULL DEFAULT 'consumable'")
            await self.conn.commit()
            logger.info("База данных подключена: SQLite (%s)", self.db_path)

    async def _maybe_import_sqlite_to_pg(self) -> None:
        """Если локальный pgt_bot.db сохранился на диске, а Supabase пустой — переносим данные автоматически."""
        if not self.use_pg or not self.db_path or not os.path.exists(self.db_path):
            return
        try:
            async with self.pool.acquire() as conn:
                existing_players = await conn.fetchval("SELECT COUNT(*) FROM players")
                if existing_players and existing_players > 0:
                    return

            src = sqlite3.connect(self.db_path)
            src.row_factory = sqlite3.Row
            try:
                cur = src.execute("SELECT name FROM sqlite_master WHERE type='table'")
                tables = {r["name"] for r in cur.fetchall()}
                if "players" not in tables:
                    return
                src_players = [dict(r) for r in src.execute("SELECT * FROM players").fetchall()]
                if not src_players:
                    return

                async with self.pool.acquire() as conn:
                    async with conn.transaction():
                        if "chat_state" in tables:
                            for r in src.execute("SELECT * FROM chat_state").fetchall():
                                d = dict(r)
                                await conn.execute(
                                    "INSERT INTO chat_state (chat_id, created_at, next_event_at, last_unique_event_at, last_midnight_day) "
                                    "VALUES ($1, $2, $3, $4, $5) ON CONFLICT (chat_id) DO NOTHING",
                                    d["chat_id"], d["created_at"], d.get("next_event_at", 0.0),
                                    d.get("last_unique_event_at", 0.0), d.get("last_midnight_day", ""),
                                )
                        if "unique_trophies" in tables:
                            for r in src.execute("SELECT * FROM unique_trophies").fetchall():
                                d = dict(r)
                                await conn.execute(
                                    "INSERT INTO unique_trophies (chat_id, trophy_key, owner_user_id, acquired_at) "
                                    "VALUES ($1, $2, $3, $4) ON CONFLICT (chat_id, trophy_key) DO NOTHING",
                                    d["chat_id"], d["trophy_key"], d.get("owner_user_id"), d.get("acquired_at", 0.0),
                                )
                        for d in src_players:
                            await conn.execute(
                                """
                                INSERT INTO players (
                                    chat_id, user_id, username, full_name, status, cash, vibe, mental, location,
                                    companion, companion_warn, companion_acquired_at,
                                    car, car_warn, car_acquired_at, loan_debt, loan_days,
                                    last_personal_at, turns_today, last_turn_day, gm_items_today, gm_items_day,
                                    badge, badge_until, last_active_at, duel_shield_until, duel_retry_until, last_trade_at
                                ) VALUES (
                                    $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24,$25,$26,$27,$28
                                ) ON CONFLICT (chat_id, user_id) DO NOTHING
                                """,
                                d["chat_id"], d["user_id"], d["username"], d["full_name"],
                                float(d.get("status", 0)), float(d.get("cash", 500)),
                                float(d.get("vibe", 10)), float(d.get("mental", 65)),
                                d.get("location", "pgt"),
                                d.get("companion"), int(d.get("companion_warn", 0)), float(d.get("companion_acquired_at", 0)),
                                d.get("car"), int(d.get("car_warn", 0)), float(d.get("car_acquired_at", 0)),
                                float(d.get("loan_debt", 0)), int(d.get("loan_days", 0)),
                                float(d.get("last_personal_at", 0)), int(d.get("turns_today", 0)), d.get("last_turn_day", ""),
                                int(d.get("gm_items_today", 0)), d.get("gm_items_day", ""),
                                d.get("badge"), float(d.get("badge_until", 0)), float(d.get("last_active_at", 0)),
                                float(d.get("duel_shield_until", 0)), float(d.get("duel_retry_until", 0)), float(d.get("last_trade_at", 0)),
                            )
                        if "gm_items" in tables:
                            for r in src.execute("SELECT * FROM gm_items").fetchall():
                                d = dict(r)
                                await conn.execute(
                                    "INSERT INTO gm_items (chat_id, user_id, name, description, effect_type, rarity, consumable, active, expires_at, created_at) "
                                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
                                    d["chat_id"], d["user_id"], d["name"], d["description"], d["effect_type"],
                                    d.get("rarity", "consumable"), int(d.get("consumable", 1)), int(d.get("active", 0)),
                                    float(d.get("expires_at", 0)), float(d.get("created_at", 0)),
                                )
                logger.info("Автоимпорт из %s в Supabase завершён: перенесено игроков = %d", self.db_path, len(src_players))
            finally:
                src.close()
        except Exception as exc:
            logger.warning("Пропущен автоимпорт из SQLite: %s", exc)

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()
        if self.conn:
            await self.conn.close()

    # ------------------------------------------------------------------
    # НИЗКОУРОВНЕВЫЕ ОБЁРТКИ (ЕДИНЫЙ ИНТЕРФЕЙС PG + SQLITE)
    # ------------------------------------------------------------------
    async def _execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        if self.use_pg:
            async with self.pool.acquire() as conn:
                await conn.execute(_to_pg_sql(sql), *params)
        else:
            await self.conn.execute(sql, params)
            await self.conn.commit()

    async def _insert_returning_id(self, sql: str, params: Sequence[Any] = ()) -> int:
        if self.use_pg:
            async with self.pool.acquire() as conn:
                val = await conn.fetchval(_to_pg_sql(sql) + " RETURNING id", *params)
                return int(val)
        else:
            cur = await self.conn.execute(sql, params)
            await self.conn.commit()
            return int(cur.lastrowid)

    async def _fetchone(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        if self.use_pg:
            async with self.pool.acquire() as conn:
                row = await conn.fetchrow(_to_pg_sql(sql), *params)
                return dict(row) if row else None
        else:
            cur = await self.conn.execute(sql, params)
            row = await cur.fetchone()
            return dict(row) if row else None

    async def _fetchall(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        if self.use_pg:
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(_to_pg_sql(sql), *params)
                return [dict(r) for r in rows]
        else:
            cur = await self.conn.execute(sql, params)
            return [dict(r) for r in await cur.fetchall()]

    # ------------------------------------------------------------------
    # CHAT STATE & UNIQUE TROPHIES
    # ------------------------------------------------------------------
    async def ensure_chat(self, chat_id: int) -> Dict[str, Any]:
        row = await self._fetchone("SELECT * FROM chat_state WHERE chat_id = ?", (chat_id,))
        if not row:
            now = time.time()
            await self._execute(
                "INSERT INTO chat_state (chat_id, created_at) VALUES (?, ?) ON CONFLICT (chat_id) DO NOTHING",
                (chat_id, now),
            )
            for key in ("chist", "vesta"):
                await self._execute(
                    "INSERT INTO unique_trophies (chat_id, trophy_key) VALUES (?, ?) ON CONFLICT (chat_id, trophy_key) DO NOTHING",
                    (chat_id, key),
                )
            row = await self._fetchone("SELECT * FROM chat_state WHERE chat_id = ?", (chat_id,))
        return row

    async def get_all_chats(self) -> List[Dict[str, Any]]:
        return await self._fetchall("SELECT * FROM chat_state")

    async def update_chat_state(self, chat_id: int, **kwargs: Any) -> None:
        if not kwargs:
            return
        cols = ", ".join(f"{k} = ?" for k in kwargs)
        vals = list(kwargs.values()) + [chat_id]
        await self._execute(f"UPDATE chat_state SET {cols} WHERE chat_id = ?", vals)

    async def get_unique_owner(self, chat_id: int, trophy_key: str) -> Dict[str, Any]:
        await self.ensure_chat(chat_id)
        row = await self._fetchone(
            "SELECT * FROM unique_trophies WHERE chat_id = ? AND trophy_key = ?",
            (chat_id, trophy_key),
        )
        if not row:
            await self._execute(
                "INSERT INTO unique_trophies (chat_id, trophy_key) VALUES (?, ?) ON CONFLICT (chat_id, trophy_key) DO NOTHING",
                (chat_id, trophy_key),
            )
            return {"chat_id": chat_id, "trophy_key": trophy_key, "owner_user_id": None, "acquired_at": 0.0}
        return row

    async def set_unique_owner(
        self,
        chat_id: int,
        trophy_key: str,
        owner_user_id: Optional[int],
        preserve_acquired_at: bool = False,
    ) -> None:
        if preserve_acquired_at and owner_user_id is not None:
            old = await self.get_unique_owner(chat_id, trophy_key)
            acq = float(old.get("acquired_at") or 0.0)
        else:
            acq = time.time() if owner_user_id is not None else 0.0
        await self._execute(
            """
            INSERT INTO unique_trophies (chat_id, trophy_key, owner_user_id, acquired_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id, trophy_key)
            DO UPDATE SET owner_user_id = excluded.owner_user_id, acquired_at = excluded.acquired_at
            """,
            (chat_id, trophy_key, owner_user_id, acq),
        )

    # ------------------------------------------------------------------
    # PLAYERS
    # ------------------------------------------------------------------
    async def get_or_create_player(
        self, chat_id: int, user_id: int, username: Optional[str], full_name: str
    ) -> Dict[str, Any]:
        await self.ensure_chat(chat_id)
        uname = username or full_name
        row = await self._fetchone(
            "SELECT * FROM players WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        now = time.time()
        if not row:
            await self._execute(
                """
                INSERT INTO players (
                    chat_id, user_id, username, full_name,
                    status, cash, vibe, mental, last_active_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, user_id) DO NOTHING
                """,
                (
                    chat_id, user_id, uname, full_name,
                    config.START_STATUS, config.START_CASH,
                    config.START_VIBE, config.START_MENTAL, now,
                ),
            )
            row = await self._fetchone(
                "SELECT * FROM players WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            )
        elif row["username"] != uname or row["full_name"] != full_name:
            await self._execute(
                "UPDATE players SET username = ?, full_name = ? WHERE chat_id = ? AND user_id = ?",
                (uname, full_name, chat_id, user_id),
            )
            row["username"] = uname
            row["full_name"] = full_name
        return row

    async def get_player(self, chat_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        return await self._fetchone(
            "SELECT * FROM players WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )

    async def update_player(self, chat_id: int, user_id: int, **kwargs: Any) -> None:
        if not kwargs:
            return
        cols = ", ".join(f"{k} = ?" for k in kwargs)
        vals = list(kwargs.values()) + [chat_id, user_id]
        await self._execute(
            f"UPDATE players SET {cols} WHERE chat_id = ? AND user_id = ?", vals
        )

    async def get_chat_players(self, chat_id: int) -> List[Dict[str, Any]]:
        return await self._fetchall(
            "SELECT * FROM players WHERE chat_id = ? ORDER BY status DESC", (chat_id,)
        )

    # ------------------------------------------------------------------
    # GM ITEMS
    # ------------------------------------------------------------------
    async def get_player_items(self, chat_id: int, user_id: int) -> List[Dict[str, Any]]:
        now = time.time()
        await self._execute(
            "DELETE FROM gm_items WHERE expires_at > 0 AND expires_at < ?", (now,)
        )
        return await self._fetchall(
            "SELECT * FROM gm_items WHERE chat_id = ? AND user_id = ? ORDER BY id ASC",
            (chat_id, user_id),
        )

    async def get_gm_item_by_id(self, item_id: int) -> Optional[Dict[str, Any]]:
        return await self._fetchone("SELECT * FROM gm_items WHERE id = ?", (item_id,))

    async def add_gm_item(
        self,
        chat_id: int,
        user_id: int,
        name: str,
        description: str,
        effect_type: str,
        consumable: bool,
        duration_h: int,
        rarity: str = "consumable",
    ) -> int:
        now = time.time()
        active = 0 if consumable else 1
        expires_at = (now + duration_h * 3600) if duration_h > 0 else 0.0
        return await self._insert_returning_id(
            """
            INSERT INTO gm_items (
                chat_id, user_id, name, description, effect_type, rarity,
                consumable, active, expires_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_id, user_id, name, description, effect_type, rarity, int(consumable), active, expires_at, now),
        )

    async def transfer_gm_item(self, item_id: int, new_user_id: int) -> None:
        await self._execute("UPDATE gm_items SET user_id = ? WHERE id = ?", (new_user_id, item_id))

    async def activate_gm_item(self, item_id: int) -> None:
        await self._execute("UPDATE gm_items SET active = 1 WHERE id = ?", (item_id,))

    async def delete_gm_item(self, item_id: int) -> None:
        await self._execute("DELETE FROM gm_items WHERE id = ?", (item_id,))

    # ------------------------------------------------------------------
    # GLOBAL EVENTS
    # ------------------------------------------------------------------
    async def get_open_event(self, chat_id: int) -> Optional[Dict[str, Any]]:
        row = await self._fetchone(
            "SELECT * FROM global_events WHERE chat_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1",
            (chat_id,),
        )
        if not row:
            return None
        row["buttons"] = json.loads(row["buttons_json"])
        return row

    async def get_event_by_id(self, event_id: int) -> Optional[Dict[str, Any]]:
        row = await self._fetchone("SELECT * FROM global_events WHERE id = ?", (event_id,))
        if not row:
            return None
        row["buttons"] = json.loads(row["buttons_json"])
        return row

    async def get_due_events(self) -> List[Dict[str, Any]]:
        rows = await self._fetchall(
            "SELECT * FROM global_events WHERE status = 'open' AND closes_at <= ?",
            (time.time(),),
        )
        for r in rows:
            r["buttons"] = json.loads(r["buttons_json"])
        return rows

    async def create_event(
        self,
        chat_id: int,
        event_type: str,
        trophy_key: Optional[str],
        title: str,
        description: str,
        buttons: Dict[str, str],
        closes_at: float,
    ) -> int:
        now = time.time()
        return await self._insert_returning_id(
            """
            INSERT INTO global_events (
                chat_id, event_type, trophy_key, title, description,
                buttons_json, status, created_at, closes_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)
            """,
            (
                chat_id, event_type, trophy_key, title, description,
                json.dumps(buttons, ensure_ascii=False), now, closes_at,
            ),
        )

    async def set_event_message_id(self, event_id: int, message_id: int) -> None:
        await self._execute(
            "UPDATE global_events SET message_id = ? WHERE id = ?", (message_id, event_id)
        )

    async def close_event(self, event_id: int, status: str = "closed") -> None:
        await self._execute(
            "UPDATE global_events SET status = ? WHERE id = ?", (status, event_id)
        )

    async def upsert_event_action(
        self,
        event_id: int,
        user_id: int,
        action: str,
        target_user_id: Optional[int] = None,
        used_loan: bool = False,
    ) -> None:
        now = time.time()
        await self._execute(
            """
            INSERT INTO event_actions (event_id, user_id, action, target_user_id, used_loan, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_id, user_id)
            DO UPDATE SET action = excluded.action, target_user_id = excluded.target_user_id,
                          used_loan = excluded.used_loan, created_at = excluded.created_at
            """,
            (event_id, user_id, action, target_user_id, int(used_loan), now),
        )

    async def get_event_actions(self, event_id: int) -> List[Dict[str, Any]]:
        return await self._fetchall(
            "SELECT * FROM event_actions WHERE event_id = ? ORDER BY created_at ASC",
            (event_id,),
        )

    # ------------------------------------------------------------------
    # PENDING OFFERS
    # ------------------------------------------------------------------
    async def create_pending_offer(
        self, chat_id: int, user_id: int, offer_type: str, payload: Dict[str, Any]
    ) -> int:
        now = time.time()
        return await self._insert_returning_id(
            """
            INSERT INTO pending_offers (chat_id, user_id, offer_type, payload_json, status, created_at, expires_at)
            VALUES (?, ?, ?, ?, 'open', ?, ?)
            """,
            (chat_id, user_id, offer_type, json.dumps(payload, ensure_ascii=False), now, now + config.OFFER_TIMEOUT_SEC),
        )

    async def get_pending_offer(self, offer_id: int) -> Optional[Dict[str, Any]]:
        row = await self._fetchone("SELECT * FROM pending_offers WHERE id = ?", (offer_id,))
        if not row:
            return None
        row["payload"] = json.loads(row["payload_json"])
        return row

    async def set_pending_offer_message(self, offer_id: int, message_id: int) -> None:
        await self._execute(
            "UPDATE pending_offers SET message_id = ? WHERE id = ?", (message_id, offer_id)
        )

    async def close_pending_offer(self, offer_id: int, status: str = "closed") -> None:
        await self._execute(
            "UPDATE pending_offers SET status = ? WHERE id = ?", (status, offer_id)
        )

    async def get_expired_offers(self) -> List[Dict[str, Any]]:
        return await self._fetchall(
            "SELECT * FROM pending_offers WHERE status = 'open' AND expires_at <= ?",
            (time.time(),),
        )

    # ------------------------------------------------------------------
    # DUELS
    # ------------------------------------------------------------------
    async def create_duel(
        self,
        chat_id: int,
        challenger_id: int,
        defender_id: int,
        duel_type: str,
        bet: float,
        extra: Optional[Dict[str, Any]] = None,
    ) -> int:
        now = time.time()
        return await self._insert_returning_id(
            """
            INSERT INTO duels (
                chat_id, challenger_id, defender_id, duel_type, bet,
                extra_json, status, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)
            """,
            (
                chat_id, challenger_id, defender_id, duel_type, bet,
                json.dumps(extra or {}, ensure_ascii=False), now, now + config.DUEL_TIMEOUT_SEC,
            ),
        )

    async def get_duel(self, duel_id: int) -> Optional[Dict[str, Any]]:
        row = await self._fetchone("SELECT * FROM duels WHERE id = ?", (duel_id,))
        if not row:
            return None
        row["extra"] = json.loads(row["extra_json"])
        return row

    async def get_open_duel_for_user(self, chat_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        return await self._fetchone(
            """
            SELECT * FROM duels
            WHERE chat_id = ? AND status = 'open' AND (challenger_id = ? OR defender_id = ?)
            LIMIT 1
            """,
            (chat_id, user_id, user_id),
        )

    async def set_duel_message(self, duel_id: int, message_id: int) -> None:
        await self._execute("UPDATE duels SET message_id = ? WHERE id = ?", (message_id, duel_id))

    async def close_duel(self, duel_id: int, status: str = "closed") -> None:
        await self._execute("UPDATE duels SET status = ? WHERE id = ?", (status, duel_id))

    async def get_expired_duels(self) -> List[Dict[str, Any]]:
        rows = await self._fetchall(
            "SELECT * FROM duels WHERE status = 'open' AND expires_at <= ?",
            (time.time(),),
        )
        for r in rows:
            r["extra"] = json.loads(r["extra_json"])
        return rows

    # ------------------------------------------------------------------
    # TRADE OFFERS
    # ------------------------------------------------------------------
    async def create_trade_offer(
        self,
        chat_id: int,
        seller_id: int,
        buyer_id: int,
        asset_type: str,
        asset_ref: str,
        price: float,
    ) -> int:
        now = time.time()
        return await self._insert_returning_id(
            """
            INSERT INTO trade_offers (
                chat_id, seller_id, buyer_id, asset_type, asset_ref, price,
                status, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)
            """,
            (chat_id, seller_id, buyer_id, asset_type, asset_ref, price, now, now + config.OFFER_TIMEOUT_SEC),
        )

    async def get_trade_offer(self, trade_id: int) -> Optional[Dict[str, Any]]:
        return await self._fetchone("SELECT * FROM trade_offers WHERE id = ?", (trade_id,))

    async def set_trade_message(self, trade_id: int, message_id: int) -> None:
        await self._execute(
            "UPDATE trade_offers SET message_id = ? WHERE id = ?", (message_id, trade_id)
        )

    async def close_trade_offer(self, trade_id: int, status: str = "closed") -> None:
        await self._execute(
            "UPDATE trade_offers SET status = ? WHERE id = ?", (status, trade_id)
        )

    async def get_expired_trades(self) -> List[Dict[str, Any]]:
        return await self._fetchall(
            "SELECT * FROM trade_offers WHERE status = 'open' AND expires_at <= ?",
            (time.time(),),
        )