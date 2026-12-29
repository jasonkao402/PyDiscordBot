from __future__ import annotations

from typing import TYPE_CHECKING

from persona_db.DatabaseModels import MemoryPage
from persona_db.helper_func import SQLiteRepository, iso_timestamp, join_uid_list, split_uid_list

if TYPE_CHECKING:
    from sqlite3 import Connection

_COLUMNS = "page_uid, persona_uid, subject_key, content, version, source_msg_uids, created_at, updated_at"


def _page_from_row(row: tuple) -> MemoryPage:
    return MemoryPage(
        page_uid=row[0],
        persona_uid=row[1],
        subject_key=row[2],
        content=row[3],
        version=row[4],
        source_msg_uids=split_uid_list(row[5]),
        created_at=row[6],
        updated_at=row[7],
    )


class MemoryPageRepository(SQLiteRepository):
    """Wiki layer: one page per (persona, subject). The persona's dreaming job is the only writer."""

    def create_tables(self, conn: Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memory_pages (
                page_uid INTEGER PRIMARY KEY AUTOINCREMENT,
                persona_uid INTEGER NOT NULL,
                subject_key TEXT NOT NULL,
                content TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                source_msg_uids TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (persona_uid, subject_key),
                FOREIGN KEY (persona_uid) REFERENCES personas (uid)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memory_page_history (
                page_uid INTEGER NOT NULL,
                version INTEGER NOT NULL,
                content TEXT NOT NULL,
                source_msg_uids TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (page_uid, version)
            )
            """
        )

    def fetch(self, persona_uid: int, subject_key: str) -> MemoryPage | None:
        with self.connection() as conn:
            cursor = conn.execute(
                f"SELECT {_COLUMNS} FROM memory_pages WHERE persona_uid = ? AND subject_key = ?",
                (persona_uid, subject_key),
            )
            row = cursor.fetchone()
            return _page_from_row(row) if row else None

    def fetch_by_uid(self, page_uid: int) -> MemoryPage | None:
        with self.connection() as conn:
            cursor = conn.execute(f"SELECT {_COLUMNS} FROM memory_pages WHERE page_uid = ?", (page_uid,))
            row = cursor.fetchone()
            return _page_from_row(row) if row else None

    def list_by_persona(self, persona_uid: int) -> list[MemoryPage]:
        with self.connection() as conn:
            cursor = conn.execute(
                f"SELECT {_COLUMNS} FROM memory_pages WHERE persona_uid = ? ORDER BY updated_at DESC",
                (persona_uid,),
            )
            return [_page_from_row(row) for row in cursor.fetchall()]

    def upsert(self, persona_uid: int, subject_key: str, content: str, source_msg_uids: list[int]) -> MemoryPage:
        """Write a new version of a page. The previous version is copied into memory_page_history."""
        now = iso_timestamp()
        existing = self.fetch(persona_uid, subject_key)
        with self.connection() as conn:
            if existing is None:
                cursor = conn.execute(
                    """
                    INSERT INTO memory_pages (persona_uid, subject_key, content, version, source_msg_uids, created_at, updated_at)
                    VALUES (?, ?, ?, 1, ?, ?, ?)
                    """,
                    (persona_uid, subject_key, content, join_uid_list(source_msg_uids), now, now),
                )
                page_uid = cursor.lastrowid
                assert page_uid is not None
                return MemoryPage(page_uid, persona_uid, subject_key, content, 1, list(source_msg_uids), now, now)

            conn.execute(
                """
                INSERT OR REPLACE INTO memory_page_history (page_uid, version, content, source_msg_uids, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (existing.page_uid, existing.version, existing.content, join_uid_list(existing.source_msg_uids),
                 existing.updated_at),
            )
            # keep provenance bounded: union of old + new source ids, newest last, at most 500
            merged_sources = list(dict.fromkeys([*existing.source_msg_uids, *source_msg_uids]))[-500:]
            new_version = existing.version + 1
            conn.execute(
                """
                UPDATE memory_pages
                SET content = ?, version = ?, source_msg_uids = ?, updated_at = ?
                WHERE page_uid = ?
                """,
                (content, new_version, join_uid_list(merged_sources), now, existing.page_uid),
            )
            return MemoryPage(existing.page_uid, persona_uid, subject_key, content, new_version, merged_sources,
                              existing.created_at, now)

    def delete(self, persona_uid: int, subject_key: str) -> bool:
        """Delete a page and its history."""
        existing = self.fetch(persona_uid, subject_key)
        if existing is None:
            return False
        with self.connection() as conn:
            conn.execute("DELETE FROM memory_page_history WHERE page_uid = ?", (existing.page_uid,))
            cursor = conn.execute("DELETE FROM memory_pages WHERE page_uid = ?", (existing.page_uid,))
            return cursor.rowcount > 0

    def list_history(self, page_uid: int) -> list[tuple[int, str, str]]:
        """(version, updated_at, content) of previous versions, newest first."""
        with self.connection() as conn:
            cursor = conn.execute(
                "SELECT version, updated_at, content FROM memory_page_history WHERE page_uid = ? ORDER BY version DESC",
                (page_uid,),
            )
            return [tuple(row) for row in cursor.fetchall()]
