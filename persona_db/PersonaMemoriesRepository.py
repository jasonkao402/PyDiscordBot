from __future__ import annotations

from typing import TYPE_CHECKING

from persona_db.DatabaseModels import PersonaMemories
from persona_db.helper_func import SQLiteRepository, iso_timestamp, join_uid_list, split_uid_list

if TYPE_CHECKING:
    from sqlite3 import Connection


def _persona_memory_from_row(row: tuple) -> PersonaMemories:
    return PersonaMemories(
        memory_uid=row[0],
        memory_content=row[1],
        persona_uid=row[2],
        source_msg_uids=split_uid_list(row[3]),
        created_at=row[4],
        updated_at=row[5],
    )

class PersonaMemoriesRepository(SQLiteRepository):
    def create_tables(self, conn: Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS persona_memories (
                memory_uid INTEGER PRIMARY KEY AUTOINCREMENT,
                memory_content TEXT NOT NULL,
                persona_uid INTEGER NOT NULL,
                source_msg_uids TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (persona_uid) REFERENCES personas (uid)
            )
            """
        )

    def create(
        self,
        memory_content: str,
        persona_uid: int,
        source_msg_uids: list[int],
    ) -> int:
        _now = iso_timestamp()
        with self.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO persona_memories (
                    memory_content, persona_uid, source_msg_uids, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (memory_content, persona_uid, join_uid_list(source_msg_uids), _now, _now),
            )
            memory_uid = cursor.lastrowid
            if not memory_uid:
                msg = "Failed to retrieve the memory uid after insertion."
                raise ValueError(msg)
            return memory_uid

    def fetch_by_uid(self, memory_uid: int) -> PersonaMemories | None:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                SELECT memory_uid, memory_content, persona_uid, source_msg_uids, created_at, updated_at
                FROM persona_memories
                WHERE memory_uid = ?
                """,
                (memory_uid,),
            )
            row = cursor.fetchone()
            return _persona_memory_from_row(row) if row else None

    def list_by_persona_uid(self, persona_uid: int) -> list[PersonaMemories]:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                SELECT memory_uid, memory_content, persona_uid, source_msg_uids, created_at, updated_at
                FROM persona_memories
                WHERE persona_uid = ?
                ORDER BY updated_at DESC
                """,
                (persona_uid,),
            )
            return [_persona_memory_from_row(row) for row in cursor.fetchall()]

    def update(self, memory_uid: int, **updates) -> bool:
        if not updates:
            return False

        allowed_fields = {"memory_content", "persona_uid", "source_msg_uids"}
        invalid_fields = set(updates) - allowed_fields
        if invalid_fields:
            msg = f"Unsupported persona memory update fields: {sorted(invalid_fields)}"
            raise ValueError(msg)

        normalized_updates = dict(updates)
        normalized_updates["updated_at"] = iso_timestamp()

        set_clause = ", ".join([f"{key} = ?" for key in normalized_updates])
        query = f"""
            UPDATE persona_memories
            SET {set_clause}
            WHERE memory_uid = ?
        """

        with self.connection() as conn:
            cursor = conn.execute(query, [*list(normalized_updates.values()), memory_uid])
            return cursor.rowcount > 0

    def delete(self, memory_uid: int) -> bool:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                DELETE FROM persona_memories
                WHERE memory_uid = ?
                """,
                (memory_uid,),
            )
            return cursor.rowcount > 0
