from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import starmap
from typing import TYPE_CHECKING

from persona_db.helper_func import SQLiteRepository, iso_timestamp

if TYPE_CHECKING:
    from collections.abc import Iterable
    from sqlite3 import Connection

_COLUMNS = "item_uid, feed_name, guid, title, summary, link, published_at, fetched_at, state, edited"
# Older undated items have +08:00 timestamps. Compare instants across offsets.
_DATE = "julianday(COALESCE(published_at, fetched_at))"

# Added to existing databases by PersonaDatabase.init_db.
FEED_ITEM_COLUMNS = {"state": "TEXT NOT NULL DEFAULT 'active'", "edited": "INTEGER NOT NULL DEFAULT 0"}

ACTIVE = "active"
EXPIRED = "expired"  # kept, but personas no longer see it
# Only (feed_name, guid) is left, forever: without the row the next fetch would add the item again. The retention
# period can't remove it either, because an item without a date would then come back as new.
DELETED = "deleted"
MANUAL_GUID = "webui-manual:"  # typed in by the owner: no feed can bring it back, so it is really deleted


def _utc_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class FeedItem:
    item_uid: int
    feed_name: str
    guid: str
    title: str
    summary: str
    link: str
    published_at: str | None  # ISO timestamp from the feed (None when it gave none)
    fetched_at: str
    state: str = ACTIVE
    edited: int = 0

    @property
    def date(self) -> str:
        return (self.published_at or self.fetched_at)[:10]


@dataclass
class FeedState:
    feed_name: str
    etag: str | None
    last_modified: str | None
    last_fetched_at: str | None
    last_error: str | None


class FeedRepository(SQLiteRepository):
    """RSS / Atom items from feeds the developer configured ([[rss.feed]]). External data, never memory:
    searchable through search_memory (labelled 新聞) and, later, a reason to start a conversation."""

    def create_tables(self, conn: Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS feed_items (
                item_uid INTEGER PRIMARY KEY AUTOINCREMENT,
                feed_name TEXT NOT NULL,
                guid TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                link TEXT NOT NULL DEFAULT '',
                published_at TEXT DEFAULT NULL,
                fetched_at TEXT NOT NULL,
                UNIQUE (feed_name, guid)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_feed_items_date ON feed_items (COALESCE(published_at, fetched_at))"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS feed_state (
                feed_name TEXT PRIMARY KEY,
                etag TEXT DEFAULT NULL,
                last_modified TEXT DEFAULT NULL,
                last_fetched_at TEXT DEFAULT NULL,
                last_error TEXT DEFAULT NULL
            )
            """
        )

    def add_items(self, feed_name: str, items: Iterable[tuple[str, str, str, str, str | None]],
                  fetched_at: str | None = None) -> int:
        """Insert (guid, title, summary, link, published_at) rows; already known guids are skipped.
        `fetched_at` None means now. Returns how many were new."""
        now = fetched_at or _utc_timestamp()
        added = 0
        with self.connection() as conn:
            for guid, title, summary, link, published_at in items:
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO feed_items (feed_name, guid, title, summary, link, published_at, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (feed_name, guid, title, summary, link, published_at, now),
                )
                added += cursor.rowcount
        return added

    def list_items(self, feed_names: Iterable[str] | None = None, limit: int | None = None) -> list[FeedItem]:
        """What personas may see: active items, newest first; `feed_names` None means every feed."""
        sql = f"SELECT {_COLUMNS} FROM feed_items WHERE state = '{ACTIVE}'"
        params: list = []
        if feed_names is not None:
            names = list(feed_names)
            if not names:
                return []
            sql += f" AND feed_name IN ({','.join('?' * len(names))})"
            params += names
        sql += f" ORDER BY {_DATE} DESC, item_uid DESC"
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connection() as conn:
            return list(starmap(FeedItem, conn.execute(sql, params).fetchall()))

    def purge_before(self, cutoff_iso: str) -> int:
        """Remove items published (or, without a date, fetched) before `cutoff_iso`. The feed may go on listing them.
        refresh_feeds refuses one whose own date is too old, so nothing has to stay of it. The others leave a DELETED
        row: without a date an item would come back as new, and the owner may have edited or expired it."""
        with self.connection() as conn:
            old = f"{_DATE} < julianday(?) AND state != '{DELETED}'"
            untouched = f"state = '{ACTIVE}' AND edited = 0 AND published_at IS NOT NULL"
            purged = conn.execute(
                f"DELETE FROM feed_items WHERE {old} AND (({untouched}) OR guid LIKE '{MANUAL_GUID}%')", (cutoff_iso,)
            ).rowcount
            return purged + self._bury(conn, old, (cutoff_iso,))

    # ------------------------------------------------------------------ management (WebUI)

    @staticmethod
    def _bury(conn: Connection, where: str, params: tuple) -> int:
        return conn.execute(
            f"UPDATE feed_items SET state = '{DELETED}', title = '', summary = '', link = '' WHERE {where}", params
        ).rowcount

    def browse(self, feed_name: str | None, state: str | None, limit: int, offset: int) -> tuple[list[FeedItem], int]:
        """Active and expired items, newest first, and how many match in total."""
        where, params = f"state != '{DELETED}'", []
        for column, value in (("feed_name", feed_name), ("state", state)):
            if value is not None:
                where += f" AND {column} = ?"
                params.append(value)
        with self.connection() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM feed_items WHERE {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM feed_items WHERE {where} ORDER BY {_DATE} DESC, item_uid DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            )
            return list(starmap(FeedItem, rows)), total

    def feed_names(self) -> list[str]:
        """Feeds that have items, also those no longer in the config."""
        with self.connection() as conn:
            rows = conn.execute(f"SELECT DISTINCT feed_name FROM feed_items WHERE state != '{DELETED}' ORDER BY feed_name")
            return [row[0] for row in rows]

    def get_item(self, item_uid: int) -> FeedItem | None:
        with self.connection() as conn:
            row = conn.execute(f"SELECT {_COLUMNS} FROM feed_items WHERE item_uid = ? AND state != '{DELETED}'",
                               (item_uid,)).fetchone()
        return FeedItem(*row) if row else None

    def add_manual(self, feed_name: str, title: str, summary: str, link: str, published_at: str | None) -> int:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO feed_items (feed_name, guid, title, summary, link, published_at, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (feed_name, f"{MANUAL_GUID}{uuid.uuid4()}", title, summary, link, published_at, _utc_timestamp()),
            )
            return cursor.lastrowid

    def update_item(self, item: FeedItem) -> None:
        """Save title, summary, link, date and state of an item from get_item."""
        with self.connection() as conn:
            conn.execute(
                f"""
                UPDATE feed_items SET title = ?, summary = ?, link = ?, published_at = ?, state = ?, edited = ?
                WHERE item_uid = ? AND state != '{DELETED}'
                """,
                (item.title, item.summary, item.link, item.published_at, item.state, item.edited, item.item_uid),
            )

    def delete_item(self, item_uid: int) -> bool:
        with self.connection() as conn:
            deleted = conn.execute(f"DELETE FROM feed_items WHERE item_uid = ? AND guid LIKE '{MANUAL_GUID}%'",
                                   (item_uid,)).rowcount
            return bool(deleted or self._bury(conn, f"item_uid = ? AND state != '{DELETED}'", (item_uid,)))

    def get_state(self, feed_name: str) -> FeedState | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT feed_name, etag, last_modified, last_fetched_at, last_error FROM feed_state WHERE feed_name = ?",
                (feed_name,),
            ).fetchone()
        return FeedState(*row) if row else None

    def set_state(self, feed_name: str, *, etag: str | None, last_modified: str | None, error: str | None) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO feed_state (feed_name, etag, last_modified, last_fetched_at, last_error)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(feed_name) DO UPDATE SET
                    etag = COALESCE(excluded.etag, feed_state.etag),
                    last_modified = COALESCE(excluded.last_modified, feed_state.last_modified),
                    last_fetched_at = excluded.last_fetched_at,
                    last_error = excluded.last_error
                """,
                (feed_name, etag, last_modified, iso_timestamp(), error),
            )
