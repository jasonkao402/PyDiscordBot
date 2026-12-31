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

_PROACTIVE_COLUMNS = ("user_uid, persona_uid, interval_hours, next_at, ignored, pending_since, pending_msg_uid, "
                      "stopped, last_sent_at")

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


@dataclass
class ProactiveState:
    """Backoff of proactive messages from one persona to one user (helper_func/proactive.py)."""

    user_uid: int
    persona_uid: int
    interval_hours: float
    next_at: str  # ISO; no proactive message before this
    ignored: int = 0  # proactive messages ignored in a row
    pending_since: str | None = None  # a sent message still waiting for an answer
    pending_msg_uid: int | None = None
    stopped: bool = False  # max_tries ignored in a row: wait until the user talks to the persona again
    last_sent_at: str | None = None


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
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mailbox_speaker ON mailbox (persona_uid, user_uid, created_at)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS proactive_state (
                user_uid INTEGER NOT NULL,
                persona_uid INTEGER NOT NULL,
                interval_hours REAL NOT NULL,
                next_at TEXT NOT NULL,
                ignored INTEGER NOT NULL DEFAULT 0,
                pending_since TEXT DEFAULT NULL,
                pending_msg_uid INTEGER DEFAULT NULL,
                stopped INTEGER NOT NULL DEFAULT 0,
                last_sent_at TEXT DEFAULT NULL,
                PRIMARY KEY (user_uid, persona_uid)
            )
            """
        )
        # reasons already used (or skipped) for a proactive message: each one is offered once
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS proactive_offered (
                user_uid INTEGER NOT NULL,
                persona_uid INTEGER NOT NULL,
                reason_key TEXT NOT NULL,
                offered_at TEXT NOT NULL,
                PRIMARY KEY (user_uid, persona_uid, reason_key)
            )
            """
        )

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
                f"UPDATE mailbox SET processed_at = ? WHERE item_uid IN ({','.join('?' * len(uids))}) "
                "AND processed_at IS NULL",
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

    # ---------------------------------------------------------------- proactive messages

    def last_mail_at(self, persona_uid: int, user_uid: int) -> str | None:
        """When the user last @mentioned the persona (anywhere), as ISO; None when never (or purged)."""
        with self.connection() as conn:
            row = conn.execute("SELECT MAX(created_at) FROM mailbox WHERE persona_uid = ? AND user_uid = ?",
                               (persona_uid, user_uid)).fetchone()
        return row[0] if row else None

    def proactive_targets(self) -> list[tuple[int, int, int]]:
        """(user_uid, persona_uid, channel_id): users who opted in, whose selected persona may start
        conversations, and who have talked to a persona somewhere (their last channel)."""
        with self.connection() as conn:
            return [(int(u), int(p), int(c)) for u, p, c in conn.execute(
                """
                SELECT u.user_uid, u.selected_persona_uid, u.last_channel_id
                FROM discord_users u JOIN personas p ON p.uid = u.selected_persona_uid
                WHERE u.proactive_opt_in = 1 AND u.last_channel_id IS NOT NULL AND p.proactive = 1
                ORDER BY u.user_uid
                """).fetchall()]

    def get_proactive_state(self, user_uid: int, persona_uid: int) -> ProactiveState | None:
        with self.connection() as conn:
            row = conn.execute(f"SELECT {_PROACTIVE_COLUMNS} FROM proactive_state WHERE user_uid = ? AND persona_uid = ?",
                               (user_uid, persona_uid)).fetchone()
        if not row:
            return None
        return ProactiveState(int(row[0]), int(row[1]), float(row[2]), row[3], int(row[4]), row[5], row[6],
                              bool(row[7]), row[8])

    def save_proactive_state(self, st: ProactiveState) -> None:
        with self.connection() as conn:
            conn.execute(
                f"INSERT OR REPLACE INTO proactive_state ({_PROACTIVE_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (st.user_uid, st.persona_uid, st.interval_hours, st.next_at, st.ignored, st.pending_since,
                 st.pending_msg_uid, int(st.stopped), st.last_sent_at),
            )

    def offered_reasons(self, user_uid: int, persona_uid: int) -> set[str]:
        with self.connection() as conn:
            return {r[0] for r in conn.execute(
                "SELECT reason_key FROM proactive_offered WHERE user_uid = ? AND persona_uid = ?",
                (user_uid, persona_uid)).fetchall()}

    def mark_offered(self, user_uid: int, persona_uid: int, keys: Iterable[str]) -> None:
        now = iso_timestamp()
        with self.connection() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO proactive_offered (user_uid, persona_uid, reason_key, offered_at) "
                "VALUES (?, ?, ?, ?)", [(user_uid, persona_uid, key, now) for key in keys])

    def purge_offered_before(self, cutoff_iso: str) -> int:
        with self.connection() as conn:
            return conn.execute("DELETE FROM proactive_offered WHERE offered_at < ?", (cutoff_iso,)).rowcount

    def forget_user(self, persona_uid: int, user_uid: int) -> None:
        with self.connection() as conn:
            for table in ("proactive_state", "proactive_offered"):
                conn.execute(f"DELETE FROM {table} WHERE user_uid = ? AND persona_uid = ?", (user_uid, persona_uid))
