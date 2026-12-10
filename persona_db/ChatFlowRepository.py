from __future__ import annotations

from dataclasses import dataclass
from itertools import starmap
from typing import TYPE_CHECKING

from persona_db.helper_func import SQLiteRepository, iso_timestamp

if TYPE_CHECKING:
    from collections.abc import Iterable
    from sqlite3 import Connection

REPLY_REACTIVE = "reactive"  # answer each burst of mentions after a short debounce
REPLY_PASSIVE = "passive"  # let mentions pile up and answer them together later, like checking one's phone
REPLY_MODES = (REPLY_REACTIVE, REPLY_PASSIVE)

# Columns added to existing tables (PersonaDatabase._ensure_column). Chat-flow state, not persona content.
PERSONA_COLUMNS = {
    "reply_mode": f"TEXT NOT NULL DEFAULT '{REPLY_REACTIVE}'",
    "proactive": "INTEGER NOT NULL DEFAULT 0",  # may start conversations (with users who opted in)
}
USER_COLUMNS = {
    "last_channel_id": "INTEGER DEFAULT NULL",  # where the user last talked to a persona (volatile)
    "proactive_opt_in": "INTEGER NOT NULL DEFAULT 0",
}

_MAIL_COLUMNS = ("item_uid, persona_uid, channel_id, user_uid, user_name, display_name, discord_msg_id, content, "
                 "image_url, created_at")


@dataclass
class MailItem:
    """One @mention waiting for its persona's reply."""

    item_uid: int
    persona_uid: int
    channel_id: int
    user_uid: int
    user_name: str  # Discord username (the API `name` field)
    display_name: str  # what the persona calls the user at send time
    discord_msg_id: int | None
    content: str
    image_url: str | None  # first image attachment (downloaded when the batch is answered)
    created_at: str


class ChatFlowRepository(SQLiteRepository):
    """The mailbox (mentions waiting for a reply) and per-persona / per-user chat-flow settings."""

    def create_tables(self, conn: Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mailbox (
                item_uid INTEGER PRIMARY KEY AUTOINCREMENT,
                persona_uid INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                user_uid INTEGER NOT NULL,
                user_name TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '',
                discord_msg_id INTEGER DEFAULT NULL,
                content TEXT NOT NULL DEFAULT '',
                image_url TEXT DEFAULT NULL,
                created_at TEXT NOT NULL,
                processed_at TEXT DEFAULT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mailbox_pending ON mailbox (processed_at, persona_uid, channel_id)")

    # ---------------------------------------------------------------- mailbox

    def add(self, persona_uid: int, channel_id: int, user_uid: int, user_name: str, display_name: str,
            discord_msg_id: int | None, content: str, image_url: str | None) -> MailItem:
        now = iso_timestamp()
        with self.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO mailbox (persona_uid, channel_id, user_uid, user_name, display_name, discord_msg_id,
                    content, image_url, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (persona_uid, channel_id, user_uid, user_name, display_name, discord_msg_id, content, image_url, now),
            )
            uid = int(cursor.lastrowid or 0)
        return MailItem(uid, persona_uid, channel_id, user_uid, user_name, display_name, discord_msg_id, content,
                        image_url, now)

    def pending(self, persona_uid: int, channel_id: int, limit: int | None = None) -> list[MailItem]:
        """Unanswered items of one (persona, channel), oldest first."""
        sql = (f"SELECT {_MAIL_COLUMNS} FROM mailbox WHERE processed_at IS NULL AND persona_uid = ? AND channel_id = ? "
               "ORDER BY item_uid")
        params: list = [persona_uid, channel_id]
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connection() as conn:
            return list(starmap(MailItem, conn.execute(sql, params).fetchall()))

    def pending_keys(self) -> list[tuple[int, int]]:
        """(persona_uid, channel_id) pairs with unanswered items (e.g. left over from before a restart)."""
        with self.connection() as conn:
            return [(int(p), int(c)) for p, c in conn.execute(
                "SELECT DISTINCT persona_uid, channel_id FROM mailbox WHERE processed_at IS NULL").fetchall()]

    def mark_processed(self, item_uids: Iterable[int]) -> int:
        uids = list(item_uids)
        if not uids:
            return 0
        with self.connection() as conn:
            cursor = conn.execute(
                f"UPDATE mailbox SET processed_at = ? WHERE item_uid IN ({','.join('?' * len(uids))})",
                [iso_timestamp(), *uids],
            )
            return cursor.rowcount

    def purge_processed_before(self, cutoff_iso: str) -> int:
        with self.connection() as conn:
            return conn.execute("DELETE FROM mailbox WHERE processed_at IS NOT NULL AND processed_at < ?",
                                (cutoff_iso,)).rowcount

    # ---------------------------------------------------------------- settings

    def get_persona_flow(self, persona_uid: int) -> tuple[str, bool]:
        """(reply_mode, proactive) of a persona; defaults when it does not exist."""
        with self.connection() as conn:
            row = conn.execute("SELECT reply_mode, proactive FROM personas WHERE uid = ?", (persona_uid,)).fetchone()
        if not row:
            return REPLY_REACTIVE, False
        mode = row[0] if row[0] in REPLY_MODES else REPLY_REACTIVE
        return mode, bool(row[1])

    def set_persona_flow(self, persona_uid: int, *, reply_mode: str | None = None,
                         proactive: bool | None = None) -> bool:
        sets, params = [], []
        if reply_mode is not None:
            if reply_mode not in REPLY_MODES:
                msg = f"reply_mode must be one of {REPLY_MODES}"
                raise ValueError(msg)
            sets.append("reply_mode = ?")
            params.append(reply_mode)
        if proactive is not None:
            sets.append("proactive = ?")
            params.append(int(proactive))
        if not sets:
            return False
        with self.connection() as conn:
            return conn.execute(f"UPDATE personas SET {', '.join(sets)} WHERE uid = ?",
                                [*params, persona_uid]).rowcount > 0

    def set_last_channel(self, user_uid: int, channel_id: int) -> None:
        with self.connection() as conn:
            conn.execute("UPDATE discord_users SET last_channel_id = ? WHERE user_uid = ?", (channel_id, user_uid))

    def get_user_flow(self, user_uid: int) -> tuple[int | None, bool]:
        """(last_channel_id, proactive_opt_in) of a user."""
        with self.connection() as conn:
            row = conn.execute("SELECT last_channel_id, proactive_opt_in FROM discord_users WHERE user_uid = ?",
                               (user_uid,)).fetchone()
        return (row[0], bool(row[1])) if row else (None, False)

    def set_proactive_opt_in(self, user_uid: int, opt_in: bool) -> None:
        with self.connection() as conn:
            conn.execute("UPDATE discord_users SET proactive_opt_in = ? WHERE user_uid = ?", (int(opt_in), user_uid))
