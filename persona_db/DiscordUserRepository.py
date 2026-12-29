from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from persona_db.DatabaseModels import DiscordUser
from persona_db.helper_func import SQLiteRepository

if TYPE_CHECKING:
    from sqlite3 import Connection


def _discord_user_from_row(row: tuple) -> DiscordUser:
    return DiscordUser(
        user_uid=row[0],
        selected_persona_uid=row[1],
        last_interaction_send_at=row[2],
        interaction_count=row[3],
        last_payout_at=row[4],
        balance=row[5],
        preferred_name=row[6],
        descr=row[7],
    )

class DiscordUserRepository(SQLiteRepository):
    allowed_update_fields: ClassVar = {
        "selected_persona_uid",
        "last_interaction_send_at",
        "interaction_count",
        "last_payout_at",
        "balance",
        "preferred_name",
        "descr",
    }

    def create_tables(self, conn: Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS discord_users (
                user_uid INTEGER PRIMARY KEY,
                selected_persona_uid INTEGER DEFAULT NULL,
                last_interaction_send_at TEXT DEFAULT NULL,
                interaction_count INTEGER DEFAULT 0,
                last_payout_at TEXT DEFAULT NULL,
                balance INTEGER DEFAULT 0,
                preferred_name TEXT DEFAULT NULL,
                FOREIGN KEY (selected_persona_uid) REFERENCES personas (uid)
            )
            """
        )

    def migrate(self, conn: Connection) -> None:
        # migration for adding descr column
        conn.execute(
            """
            ALTER TABLE discord_users ADD COLUMN descr TEXT DEFAULT NULL
            """
        )

    def create_if_missing(self, user_uid: int) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO discord_users (user_uid, balance, interaction_count)
                VALUES (?, 0, 0)
                """,
                (user_uid,),
            )

    def fetch_by_uid(self, user_uid: int) -> DiscordUser | None:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                SELECT user_uid, selected_persona_uid, last_interaction_send_at, interaction_count, last_payout_at, balance, preferred_name, descr
                FROM discord_users
                WHERE user_uid = ?
                """,
                (user_uid,),
            )
            row = cursor.fetchone()
            return _discord_user_from_row(row) if row else None

    def update(self, user_uid: int, **updates) -> bool:
        if not updates:
            return False

        invalid_fields = set(updates) - self.allowed_update_fields
        if invalid_fields:
            msg = f"Unsupported discord user update fields: {sorted(invalid_fields)}"
            raise ValueError(msg)

        set_clause = ", ".join([f"{key} = ?" for key in updates])
        query = f"""
            UPDATE discord_users
            SET {set_clause}
            WHERE user_uid = ?
        """
        with self.connection() as conn:
            cursor = conn.execute(query, [*list(updates.values()), user_uid])
            return cursor.rowcount > 0

    def upsert_selected_persona(self, user_uid: int, persona_uid: int) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO discord_users (user_uid, selected_persona_uid)
                VALUES (?, ?)
                ON CONFLICT(user_uid) DO UPDATE SET
                    selected_persona_uid = excluded.selected_persona_uid
                """,
                (user_uid, persona_uid),
            )

    def get_selected_persona_uid(self, user_uid: int) -> int | None:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                SELECT selected_persona_uid
                FROM discord_users
                WHERE user_uid = ?
                """,
                (user_uid,),
            )
            row = cursor.fetchone()
            return row[0] if row else None

    def deselect_persona(self, user_uid: int) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                UPDATE discord_users
                SET selected_persona_uid = NULL
                WHERE user_uid = ?
                """,
                (user_uid,),
            )

    def _unbind_selected_user_for_persona(self, persona_uid: int) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                UPDATE discord_users
                SET selected_persona_uid = NULL
                WHERE selected_persona_uid = ?
                """,
                (persona_uid,),
            )
