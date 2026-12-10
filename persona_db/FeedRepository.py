from __future__ import annotations

from dataclasses import dataclass
from itertools import starmap
from typing import TYPE_CHECKING

from persona_db.helper_func import SQLiteRepository, iso_timestamp

if TYPE_CHECKING:
    from collections.abc import Iterable
    from sqlite3 import Connection

_COLUMNS = "item_uid, feed_name, guid, title, summary, link, published_at, fetched_at"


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

    def add_items(self, feed_name: str, items: Iterable[tuple[str, str, str, str, str | None]]) -> int:
        """Insert (guid, title, summary, link, published_at) rows; already known guids are skipped.
        Returns how many were new."""
        now = iso_timestamp()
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
        """Newest first; `feed_names` None means every feed."""
        sql = f"SELECT {_COLUMNS} FROM feed_items"
        params: list = []
        if feed_names is not None:
            names = list(feed_names)
            if not names:
                return []
            sql += f" WHERE feed_name IN ({','.join('?' * len(names))})"
            params += names
        sql += " ORDER BY COALESCE(published_at, fetched_at) DESC, item_uid DESC"
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connection() as conn:
            return list(starmap(FeedItem, conn.execute(sql, params).fetchall()))

    def purge_before(self, cutoff_iso: str) -> int:
        """Delete items published (or, without a date, fetched) before `cutoff_iso`."""
        with self.connection() as conn:
            cursor = conn.execute("DELETE FROM feed_items WHERE COALESCE(published_at, fetched_at) < ?", (cutoff_iso,))
            return cursor.rowcount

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
