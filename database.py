import json
import time
from typing import Any, Dict, List, Optional
import aiosqlite
import config


class Database:
    def __init__(self, db_path: str = config.DB_PATH):
        self.db_path = db_path
        self.conn: Optional[aiosqlite.Connection] = None

    async def init(self) -> None:
        self.conn = await aiosqlite.connect(self.db_path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL;")
        await self.conn.execute("PRAGMA foreign_keys=ON;")

        await self.conn.executescript(
            """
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

                PRIMARY KEY (chat_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS gm_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                description TEXT NOT NULL,
                effect_type TEXT NOT NULL,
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
            """
        )
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()

    # ------------------------------------------------------------------
    # CHAT STATE & UNIQUE TROPHIES
    # ------------------------------------------------------------------
    async def ensure_chat(self, chat_id: int) -> Dict[str, Any]:
        now = time.time()
        cur = await self.conn.execute(
            "SELECT * FROM chat_state WHERE chat_id = ?", (chat_id,)
        )
        row = await cur.fetchone()
        if not row:
            await self.conn.execute(
                "INSERT INTO chat_state (chat_id, created_at) VALUES (?, ?)",
                (chat_id, now),
            )
            for key in ("chist", "vesta"):
                await self.conn.execute(
                    "INSERT OR IGNORE INTO unique_trophies (chat_id, trophy_key) VALUES (?, ?)",
                    (chat_id, key),
                )
            await self.conn.commit()
            cur = await self.conn.execute(
                "SELECT * FROM chat_state WHERE chat_id = ?", (chat_id,)
            )
            row = await cur.fetchone()
        return dict(row)

    async def get_all_chats(self) -> List[Dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM chat_state")
        return [dict(r) for r in await cur.fetchall()]

    async def update_chat_state(self, chat_id: int, **kwargs: Any) -> None:
        if not kwargs:
            return
        cols = ", ".join(f"{k} = ?" for k in kwargs)
        vals = list(kwargs.values()) + [chat_id]
        await self.conn.execute(
            f"UPDATE chat_state SET {cols} WHERE chat_id = ?", vals
        )
        await self.conn.commit()

    async def get_unique_owner(self, chat_id: int, trophy_key: str) -> Dict[str, Any]:
        await self.ensure_chat(chat_id)
        cur = await self.conn.execute(
            "SELECT * FROM unique_trophies WHERE chat_id = ? AND trophy_key = ?",
            (chat_id, trophy_key),
        )
        row = await cur.fetchone()
        if not row:
            await self.conn.execute(
                "INSERT INTO unique_trophies (chat_id, trophy_key) VALUES (?, ?)",
                (chat_id, trophy_key),
            )
            await self.conn.commit()
            return {"chat_id": chat_id, "trophy_key": trophy_key, "owner_user_id": None, "acquired_at": 0.0}
        return dict(row)

    async def set_unique_owner(
        self, chat_id: int, trophy_key: str, owner_user_id: Optional[int]
    ) -> None:
        now = time.time() if owner_user_id is not None else 0.0
        await self.conn.execute(
            """
            INSERT INTO unique_trophies (chat_id, trophy_key, owner_user_id, acquired_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id, trophy_key)
            DO UPDATE SET owner_user_id = excluded.owner_user_id, acquired_at = excluded.acquired_at
            """,
            (chat_id, trophy_key, owner_user_id, now),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # PLAYERS
    # ------------------------------------------------------------------
    async def get_or_create_player(
        self, chat_id: int, user_id: int, username: Optional[str], full_name: str
    ) -> Dict[str, Any]:
        await self.ensure_chat(chat_id)
        uname = username or full_name
        cur = await self.conn.execute(
            "SELECT * FROM players WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        row = await cur.fetchone()
        now = time.time()
        if not row:
            await self.conn.execute(
                """
                INSERT INTO players (
                    chat_id, user_id, username, full_name,
                    status, cash, vibe, mental, last_active_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat_id, user_id, uname, full_name,
                    config.START_STATUS, config.START_CASH,
                    config.START_VIBE, config.START_MENTAL, now,
                ),
            )
            await self.conn.commit()
            cur = await self.conn.execute(
                "SELECT * FROM players WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            )
            row = await cur.fetchone()
        else:
            if row["username"] != uname or row["full_name"] != full_name:
                await self.conn.execute(
                    "UPDATE players SET username = ?, full_name = ? WHERE chat_id = ? AND user_id = ?",
                    (uname, full_name, chat_id, user_id),
                )
                await self.conn.commit()
                cur = await self.conn.execute(
                    "SELECT * FROM players WHERE chat_id = ? AND user_id = ?",
                    (chat_id, user_id),
                )
                row = await cur.fetchone()
        return dict(row)

    async def get_player(self, chat_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM players WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def update_player(self, chat_id: int, user_id: int, **kwargs: Any) -> None:
        if not kwargs:
            return
        cols = ", ".join(f"{k} = ?" for k in kwargs)
        vals = list(kwargs.values()) + [chat_id, user_id]
        await self.conn.execute(
            f"UPDATE players SET {cols} WHERE chat_id = ? AND user_id = ?", vals
        )
        await self.conn.commit()

    async def get_chat_players(self, chat_id: int) -> List[Dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM players WHERE chat_id = ? ORDER BY status DESC", (chat_id,)
        )
        return [dict(r) for r in await cur.fetchall()]

    # ------------------------------------------------------------------
    # GM ITEMS
    # ------------------------------------------------------------------
    async def get_player_items(self, chat_id: int, user_id: int) -> List[Dict[str, Any]]:
        now = time.time()
        await self.conn.execute(
            "DELETE FROM gm_items WHERE expires_at > 0 AND expires_at < ?", (now,)
        )
        await self.conn.commit()
        cur = await self.conn.execute(
            "SELECT * FROM gm_items WHERE chat_id = ? AND user_id = ? ORDER BY id ASC",
            (chat_id, user_id),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def add_gm_item(
        self,
        chat_id: int,
        user_id: int,
        name: str,
        description: str,
        effect_type: str,
        consumable: bool,
        duration_h: int,
    ) -> int:
        now = time.time()
        active = 0 if consumable else 1
        expires_at = (now + duration_h * 3600) if duration_h > 0 else 0.0
        cur = await self.conn.execute(
            """
            INSERT INTO gm_items (
                chat_id, user_id, name, description, effect_type,
                consumable, active, expires_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_id, user_id, name, description, effect_type, int(consumable), active, expires_at, now),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def activate_gm_item(self, item_id: int) -> None:
        await self.conn.execute("UPDATE gm_items SET active = 1 WHERE id = ?", (item_id,))
        await self.conn.commit()

    async def delete_gm_item(self, item_id: int) -> None:
        await self.conn.execute("DELETE FROM gm_items WHERE id = ?", (item_id,))
        await self.conn.commit()

    # ------------------------------------------------------------------
    # GLOBAL EVENTS
    # ------------------------------------------------------------------
    async def get_open_event(self, chat_id: int) -> Optional[Dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM global_events WHERE chat_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1",
            (chat_id,),
        )
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["buttons"] = json.loads(d["buttons_json"])
        return d

    async def get_event_by_id(self, event_id: int) -> Optional[Dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM global_events WHERE id = ?", (event_id,)
        )
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["buttons"] = json.loads(d["buttons_json"])
        return d

    async def get_due_events(self) -> List[Dict[str, Any]]:
        now = time.time()
        cur = await self.conn.execute(
            "SELECT * FROM global_events WHERE status = 'open' AND closes_at <= ?",
            (now,),
        )
        out = []
        for row in await cur.fetchall():
            d = dict(row)
            d["buttons"] = json.loads(d["buttons_json"])
            out.append(d)
        return out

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
        cur = await self.conn.execute(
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
        await self.conn.commit()
        return cur.lastrowid

    async def set_event_message_id(self, event_id: int, message_id: int) -> None:
        await self.conn.execute(
            "UPDATE global_events SET message_id = ? WHERE id = ?", (message_id, event_id)
        )
        await self.conn.commit()

    async def close_event(self, event_id: int, status: str = "closed") -> None:
        await self.conn.execute(
            "UPDATE global_events SET status = ? WHERE id = ?", (status, event_id)
        )
        await self.conn.commit()

    async def upsert_event_action(
        self,
        event_id: int,
        user_id: int,
        action: str,
        target_user_id: Optional[int] = None,
        used_loan: bool = False,
    ) -> None:
        now = time.time()
        await self.conn.execute(
            """
            INSERT INTO event_actions (event_id, user_id, action, target_user_id, used_loan, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_id, user_id)
            DO UPDATE SET action = excluded.action, target_user_id = excluded.target_user_id,
                          used_loan = excluded.used_loan, created_at = excluded.created_at
            """,
            (event_id, user_id, action, target_user_id, int(used_loan), now),
        )
        await self.conn.commit()

    async def get_event_actions(self, event_id: int) -> List[Dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM event_actions WHERE event_id = ? ORDER BY created_at ASC",
            (event_id,),
        )
        return [dict(r) for r in await cur.fetchall()]