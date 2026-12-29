from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

from persona_db.DatabaseModels import Persona
from persona_db.helper_func import SQLiteRepository, iso_timestamp, join_uid_list, split_uid_list

if TYPE_CHECKING:
    from sqlite3 import Connection

_allowed_fields = {"persona_name", "content", "is_public", "allowed_role_ids"}

def _persona_from_row(row: tuple) -> Persona:
    return Persona(
        uid=row[0],
        persona_name=row[1],
        content=row[2],
        owner_uid=row[3],
        is_public=bool(row[4]),
        allowed_role_ids=set(split_uid_list(row[5])) if row[5] else set(),
        created_at=row[6],
        updated_at=row[7],
        last_interaction_recv_at=row[8],
        interaction_count=row[9],
    )

class PersonaRepository(SQLiteRepository):

    def create_tables(self, conn: Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS personas (
                uid INTEGER PRIMARY KEY AUTOINCREMENT,
                persona_name TEXT NOT NULL,
                content TEXT NOT NULL,
                owner_uid INTEGER NOT NULL,
                is_public INTEGER NOT NULL CHECK(is_public IN (0, 1)),
                allowed_role_ids TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_interaction_recv_at TEXT NOT NULL,
                interaction_count INTEGER DEFAULT 0,
                FOREIGN KEY (owner_uid) REFERENCES discord_users (user_uid)
            )
            """
        )

    def rename_legacy_persona_column(self, conn: Connection) -> None:
        cursor = conn.execute("PRAGMA table_info(personas)")
        columns = {row[1] for row in cursor.fetchall()}

        if "persona" in columns and "persona_name" not in columns:
            conn.execute("ALTER TABLE personas RENAME COLUMN persona TO persona_name")

    def add_is_public_column(self, conn: Connection) -> None:
        cursor = conn.execute("PRAGMA table_info(personas)")
        columns = {row[1] for row in cursor.fetchall()}
        print(f"Existing columns in personas table before migration: {columns}")
        # Only migrate if old 'visibility' exists and new 'is_public' doesn't
        if "visibility" in columns and "is_public" not in columns:
            print(f"Existing columns in personas table before migration: {columns}")
            # conn.execute("ALTER TABLE personas ADD COLUMN is_public INTEGER NOT NULL CHECK(visibility IN (0, 1)) DEFAULT 0")
            # conn.execute("ALTER TABLE personas ADD COLUMN allowed_role_ids TEXT DEFAULT ''")
            # conn.execute("UPDATE personas SET is_public = 1 WHERE visibility = 1")

            cursor = conn.execute("PRAGMA table_info(personas)")
            columns = {row[1] for row in cursor.fetchall()}
            print(f"Existing columns in personas table after migration: {columns}")

    def count_by_owner(self, owner_uid: int) -> int:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                SELECT COUNT(*)
                FROM personas
                WHERE owner_uid = ?
                """,
                (owner_uid,),
            )
            row = cursor.fetchone()
            return row[0] if row else 0

    def create(self, persona_name: str, content: str, owner_uid: int, is_public: bool, allowed_role_ids: set[int] | None = None) -> int:
        now = iso_timestamp()
        if allowed_role_ids is None:
            allowed_role_ids = set()
        with self.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO personas (persona_name, content, owner_uid, is_public, allowed_role_ids, created_at, updated_at, last_interaction_recv_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (persona_name, content, owner_uid, is_public, join_uid_list(allowed_role_ids), now, now, now),
            )
            persona_uid = cursor.lastrowid
            if not persona_uid:
                msg = "Failed to retrieve the persona uid after insertion."
                raise ValueError(msg)
        return persona_uid

    def fetch_by_uid(self, persona_uid: int) -> Persona | None:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                SELECT uid, persona_name, content, owner_uid, is_public, allowed_role_ids, created_at, updated_at, last_interaction_recv_at, interaction_count
                FROM personas
                WHERE uid = ?
                """,
                (persona_uid,),
            )
            row = cursor.fetchone()
            return _persona_from_row(row) if row else None

    def list_all(self) -> list[Persona]:
        """Every persona, no permission filter (the local admin dashboard), lowest uid first."""
        with self.connection() as conn:
            cursor = conn.execute("""
                SELECT uid, persona_name, content, owner_uid, is_public, allowed_role_ids,
                    created_at, updated_at, last_interaction_recv_at, interaction_count
                FROM personas
                ORDER BY uid
            """)
            return [_persona_from_row(row) for row in cursor.fetchall()]

    def list_visible_for_user(self, user_uid: int, user_role_ids: set[int] | None = None) -> list[Persona]:
        if user_role_ids is None:
            user_role_ids = set()
        with self.connection() as conn:
            cursor = conn.execute("""
                SELECT uid, persona_name, content, owner_uid, is_public, allowed_role_ids,
                    created_at, updated_at, last_interaction_recv_at, interaction_count
                FROM personas
                ORDER BY updated_at DESC
            """)
            rows = cursor.fetchall()

        visible = []
        for row in rows:
            # Unpack row (adapt to your _persona_from_row)
            is_public = row[4]
            owner = row[3]
            allowed_roles = set(split_uid_list(row[5])) if row[5] else set()

            if is_public or owner == user_uid or allowed_roles & user_role_ids:
                visible.append(_persona_from_row(row))
        return visible

    def update(self, persona_uid: int, **updates) -> bool:
        if not updates:
            return False

        invalid_fields = set(updates) - _allowed_fields
        if invalid_fields:
            msg = f"Unsupported persona update fields: {sorted(invalid_fields)}"
            raise ValueError(msg)

        normalized_updates = {
            key: value.value if isinstance(value, Enum) else value
            for key, value in updates.items()
        }
        normalized_updates["updated_at"] = iso_timestamp()

        set_clause = ", ".join([f"{key} = ?" for key in normalized_updates])
        query = f"""
            UPDATE personas
            SET {set_clause}
            WHERE uid = ?
        """

        with self.connection() as conn:
            cursor = conn.execute(query, [*list(normalized_updates.values()), persona_uid])
            return cursor.rowcount > 0

    def get_session_reset(self, persona_uid: int) -> int:
        """msg_uid watermark set by /bonk; session rehydration only loads turns newer than this."""
        with self.connection() as conn:
            row = conn.execute("SELECT session_reset_msg_uid FROM personas WHERE uid = ?", (persona_uid,)).fetchone()
            return int(row[0] or 0) if row else 0

    def set_session_reset(self, persona_uid: int, msg_uid: int) -> None:
        with self.connection() as conn:
            conn.execute("UPDATE personas SET session_reset_msg_uid = ? WHERE uid = ?", (msg_uid, persona_uid))

    def delete(self, persona_uid: int, owner_uid: int) -> bool:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                DELETE FROM personas
                WHERE uid = ? AND owner_uid = ?
                """,
                (persona_uid, owner_uid),
            )
            return cursor.rowcount > 0
