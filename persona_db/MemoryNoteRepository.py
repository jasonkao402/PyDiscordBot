from __future__ import annotations

from typing import TYPE_CHECKING

from persona_db.DatabaseModels import NOTE_INTEGRATED, NOTE_PENDING, NOTE_REJECTED, MemoryNote
from persona_db.helper_func import SQLiteRepository, iso_timestamp

if TYPE_CHECKING:
    from sqlite3 import Connection

_COLUMNS = "note_uid, persona_uid, user_uid, content, source_msg_uid, status, verdict_reason, created_at"
_STATUSES = (NOTE_PENDING, NOTE_INTEGRATED, NOTE_REJECTED)


def _note_from_row(row: tuple) -> MemoryNote:
    return MemoryNote(
        note_uid=row[0],
        persona_uid=row[1],
        user_uid=row[2],
        content=row[3],
        source_msg_uid=row[4],
        status=row[5],
        verdict_reason=row[6],
        created_at=row[7],
    )


class MemoryNoteRepository(SQLiteRepository):
    """Memory-notes layer: salient observations written in the moment, consolidated later by dreaming."""

    def create_tables(self, conn: Connection) -> None:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS memory_notes (
                note_uid INTEGER PRIMARY KEY AUTOINCREMENT,
                persona_uid INTEGER NOT NULL,
                user_uid INTEGER DEFAULT NULL,
                content TEXT NOT NULL,
                source_msg_uid INTEGER DEFAULT NULL,
                status TEXT NOT NULL DEFAULT '{NOTE_PENDING}' CHECK(status IN {_STATUSES!r}),
                verdict_reason TEXT DEFAULT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (persona_uid) REFERENCES personas (uid)
            )
            """
        )

    def create(
        self,
        persona_uid: int,
        user_uid: int | None,
        content: str,
        source_msg_uid: int | None = None,
        created_at: str | None = None,
    ) -> int:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO memory_notes (persona_uid, user_uid, content, source_msg_uid, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (persona_uid, user_uid, content, source_msg_uid, NOTE_PENDING, created_at or iso_timestamp()),
            )
            note_uid = cursor.lastrowid
            assert note_uid is not None
            return note_uid

    def fetch(self, note_uid: int) -> MemoryNote | None:
        with self.connection() as conn:
            cursor = conn.execute(f"SELECT {_COLUMNS} FROM memory_notes WHERE note_uid = ?", (note_uid,))
            row = cursor.fetchone()
            return _note_from_row(row) if row else None

    def list_by_persona(self, persona_uid: int, status: str | None = None, limit: int | None = None,
                        *, newest_first: bool = False) -> list[MemoryNote]:
        query = f"SELECT {_COLUMNS} FROM memory_notes WHERE persona_uid = ?"
        params: list = [persona_uid]
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY note_uid DESC" if newest_first else " ORDER BY note_uid ASC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        with self.connection() as conn:
            cursor = conn.execute(query, params)
            return [_note_from_row(row) for row in cursor.fetchall()]

    def count_by_status(self, persona_uid: int) -> dict[str, int]:
        with self.connection() as conn:
            cursor = conn.execute(
                "SELECT status, COUNT(*) FROM memory_notes WHERE persona_uid = ? GROUP BY status", (persona_uid,))
            return dict(cursor.fetchall())

    def pending_personas(self) -> list[int]:
        with self.connection() as conn:
            cursor = conn.execute(
                "SELECT DISTINCT persona_uid FROM memory_notes WHERE status = ?", (NOTE_PENDING,)
            )
            return [row[0] for row in cursor.fetchall()]

    def set_status(self, note_uid: int, status: str, reason: str | None = None) -> bool:
        if status not in _STATUSES:
            msg = f"Unknown note status: {status}"
            raise ValueError(msg)
        with self.connection() as conn:
            cursor = conn.execute(
                "UPDATE memory_notes SET status = ?, verdict_reason = ? WHERE note_uid = ?",
                (status, reason, note_uid),
            )
            return cursor.rowcount > 0

    def update_content(self, note_uid: int, content: str) -> bool:
        with self.connection() as conn:
            cursor = conn.execute("UPDATE memory_notes SET content = ? WHERE note_uid = ?", (content, note_uid))
            return cursor.rowcount > 0

    def delete(self, note_uid: int) -> bool:
        with self.connection() as conn:
            cursor = conn.execute("DELETE FROM memory_notes WHERE note_uid = ?", (note_uid,))
            return cursor.rowcount > 0

    def delete_by_source_msg(self, source_msg_uid: int, status: str | None = NOTE_PENDING) -> int:
        """Delete notes produced by one chat turn (defaults to pending notes only, preserving integrated history)."""
        query = "DELETE FROM memory_notes WHERE source_msg_uid = ?"
        params: list = [source_msg_uid]
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        with self.connection() as conn:
            cursor = conn.execute(query, params)
            return cursor.rowcount

    def delete_for_user(self, persona_uid: int, user_uid: int) -> int:
        with self.connection() as conn:
            cursor = conn.execute(
                "DELETE FROM memory_notes WHERE persona_uid = ? AND user_uid = ?", (persona_uid, user_uid)
            )
            return cursor.rowcount

    def delete_pending_for_persona(self, persona_uid: int) -> int:
        """Delete all unconsolidated (pending) notes for a persona (used by /bonk)."""
        with self.connection() as conn:
            cursor = conn.execute(
                "DELETE FROM memory_notes WHERE persona_uid = ? AND status = ?", (persona_uid, NOTE_PENDING)
            )
            return cursor.rowcount
