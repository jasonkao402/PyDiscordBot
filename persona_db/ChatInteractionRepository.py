from __future__ import annotations

from typing import TYPE_CHECKING, Any

from persona_db.DatabaseModels import ChatInteraction
from persona_db.helper_func import SQLiteRepository, iso_timestamp, join_uid_list, split_uid_list

if TYPE_CHECKING:
    from collections.abc import Iterable
    from sqlite3 import Connection

_COLUMNS = (
    "msg_uid, user_uid, persona_uid, created_at, is_memorized, main_content, summary, user_prompt, "
    "user_internal_name, user_display_name, jev_intent, jev_topic, jev_memorable, jev_impact, participant_uids, origin"
)

# Columns added after the original schema; applied with PersonaDatabase._ensure_column
MIGRATION_COLUMNS: dict[str, str] = {
    "user_internal_name": "TEXT DEFAULT NULL",
    "user_display_name": "TEXT DEFAULT NULL",
    "jev_intent": "TEXT DEFAULT NULL",
    "jev_topic": "TEXT DEFAULT NULL",
    "jev_memorable": "REAL DEFAULT NULL",
    "jev_impact": "REAL DEFAULT NULL",
    # set when a dreaming pass reads the turn; NULL + is_memorized=1 = history marked done by the v1
    # migration but never dreamed (what backfill_memory_pages.py processes)
    "consolidated_at": "TEXT DEFAULT NULL",
    # a mailbox batch with several speakers: every sender in order (user_uid is the first); NULL = one speaker
    "participant_uids": "TEXT DEFAULT NULL",
    "origin": "TEXT DEFAULT NULL",  # ORIGIN_PROACTIVE when the persona started the conversation
}


def _chat_interaction_from_row(row: tuple) -> ChatInteraction:
    return ChatInteraction(
        msg_uid=row[0],
        user_uid=row[1],
        persona_uid=row[2],
        created_at=row[3],
        is_memorized=bool(row[4]),
        main_content=row[5],
        summary=row[6],
        user_prompt=row[7],
        user_internal_name=row[8],
        user_display_name=row[9],
        jev_intent=row[10],
        jev_topic=row[11],
        jev_memorable=row[12],
        jev_impact=row[13],
        participant_uids=split_uid_list(row[14]) if row[14] else [],
        origin=row[15],
    )

class ChatInteractionRepository(SQLiteRepository):
    allowed_update_fields = frozenset({
        "user_uid", "persona_uid", "created_at", "is_memorized", "main_content", "summary", "user_prompt",
        *MIGRATION_COLUMNS,
    })

    def create_tables(self, conn: Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_interactions (
                msg_uid INTEGER PRIMARY KEY,
                user_uid INTEGER NOT NULL,
                persona_uid INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                is_memorized INTEGER NOT NULL DEFAULT 0 CHECK(is_memorized IN (0, 1)),
                main_content TEXT NOT NULL DEFAULT '',
                summary TEXT DEFAULT NULL,
                user_prompt TEXT DEFAULT NULL,
                FOREIGN KEY (user_uid) REFERENCES discord_users (user_uid),
                FOREIGN KEY (persona_uid) REFERENCES personas (uid)
            )
            """
        )

    def create(
        self,
        msg_uid: int,
        user_uid: int,
        persona_uid: int,
        main_content: str,
        summary: str | None = None,
        user_prompt: str | None = None,
    ) -> bool:
        return self.insert(
            ChatInteraction(
                msg_uid=msg_uid,
                user_uid=user_uid,
                persona_uid=persona_uid,
                main_content=main_content,
                summary=summary or "",
                user_prompt=user_prompt or "",
            )
        )

    def insert(self, ci: ChatInteraction) -> bool:
        """Persist the exact ChatInteraction object that lives in session memory (single msg_uid source)."""
        with self.connection() as conn:
            cursor = conn.execute(
                f"INSERT INTO chat_interactions ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    ci.msg_uid,
                    ci.user_uid,
                    ci.persona_uid,
                    ci.created_at,
                    int(ci.is_memorized),
                    ci.main_content,
                    ci.summary or None,
                    ci.user_prompt,
                    ci.user_internal_name,
                    ci.user_display_name,
                    ci.jev_intent,
                    ci.jev_topic,
                    ci.jev_memorable,
                    ci.jev_impact,
                    join_uid_list(ci.participant_uids) if len(ci.participant_uids) > 1 else None,
                    ci.origin,
                ),
            )
            return cursor.rowcount > 0

    def fetch_by_msg_uid(self, msg_uid: int) -> ChatInteraction | None:
        with self.connection() as conn:
            cursor = conn.execute(f"SELECT {_COLUMNS} FROM chat_interactions WHERE msg_uid = ?", (msg_uid,))
            row = cursor.fetchone()
            return _chat_interaction_from_row(row) if row else None

    def _list(self, where: str, params: list[Any], order: str, limit: int | None) -> list[ChatInteraction]:
        query = f"SELECT {_COLUMNS} FROM chat_interactions WHERE {where} ORDER BY {order}"
        if limit is not None:
            query += " LIMIT ?"
            params = [*params, limit]
        with self.connection() as conn:
            cursor = conn.execute(query, params)
            return [_chat_interaction_from_row(row) for row in cursor.fetchall()]

    def list_by_persona_uid(self, persona_uid: int, limit: int | None = None) -> list[ChatInteraction]:
        return self._list("persona_uid = ?", [persona_uid], "created_at DESC", limit)

    def list_by_user_uid(self, user_uid: int, limit: int | None = None) -> list[ChatInteraction]:
        return self._list("user_uid = ?", [user_uid], "created_at DESC", limit)

    def list_recent_by_persona_uid(self, persona_uid: int, limit: int, after_msg_uid: int = 0) -> list[ChatInteraction]:
        """Newest `limit` turns after `after_msg_uid`, returned oldest -> newest (for session rehydration)."""
        rows = self._list("persona_uid = ? AND msg_uid > ?", [persona_uid, after_msg_uid], "msg_uid DESC", limit)
        return rows[::-1]

    def list_unconsolidated(self, persona_uid: int, limit: int | None = None) -> list[ChatInteraction]:
        """Turns no dreaming pass has consolidated yet, oldest first."""
        return self._list("persona_uid = ? AND is_memorized = 0", [persona_uid], "msg_uid ASC", limit)

    def unconsolidated_activity(self) -> list[tuple[int, int, int]]:
        """(persona_uid, unconsolidated_count, newest_msg_uid) for every persona with pending turns."""
        with self.connection() as conn:
            cursor = conn.execute(
                """
                SELECT persona_uid, COUNT(*), MAX(msg_uid)
                FROM chat_interactions
                WHERE is_memorized = 0
                GROUP BY persona_uid
                """
            )
            return [tuple(row) for row in cursor.fetchall()]

    def count_unconsolidated(self, persona_uid: int) -> int:
        with self.connection() as conn:
            cursor = conn.execute(
                "SELECT COUNT(*) FROM chat_interactions WHERE persona_uid = ? AND is_memorized = 0", (persona_uid,)
            )
            return cursor.fetchone()[0]

    def update(self, msg_uid: int, **updates) -> bool:
        if not updates:
            return False

        invalid_fields = set(updates) - self.allowed_update_fields
        if invalid_fields:
            msg = f"Unsupported chat interaction update fields: {sorted(invalid_fields)}"
            raise ValueError(msg)

        normalized_updates = {
            key: int(value) if key == "is_memorized" and isinstance(value, bool) else value
            for key, value in updates.items()
        }
        set_clause = ", ".join([f"{key} = ?" for key in normalized_updates])
        query = f"""
            UPDATE chat_interactions
            SET {set_clause}
            WHERE msg_uid = ?
        """

        with self.connection() as conn:
            cursor = conn.execute(query, [*list(normalized_updates.values()), msg_uid])
            return cursor.rowcount > 0

    def mark_memorized(self, msg_uid: int, summary: str | None = None) -> bool:
        updates: dict[str, Any] = {"is_memorized": 1}
        if summary is not None:
            updates["summary"] = summary
        return self.update(msg_uid, **updates)

    def mark_memorized_many(self, msg_uids: Iterable[int]) -> int:
        now = iso_timestamp()
        with self.connection() as conn:
            cursor = conn.executemany(
                "UPDATE chat_interactions SET is_memorized = 1, consolidated_at = ? WHERE msg_uid = ?",
                [(now, uid) for uid in msg_uids],
            )
            return cursor.rowcount

    def list_legacy(self, persona_uid: int, limit: int | None = None) -> list[ChatInteraction]:
        """History that was marked consolidated by the v1 migration but never dreamed, oldest first."""
        return self._list("persona_uid = ? AND is_memorized = 1 AND consolidated_at IS NULL", [persona_uid],
                          "msg_uid ASC", limit)

    def legacy_stats(self) -> list[tuple[int, int, int, str, str]]:
        """(persona_uid, turns, total chars, first created_at, last created_at) of never-dreamed history."""
        with self.connection() as conn:
            cursor = conn.execute(
                """
                SELECT persona_uid, COUNT(*),
                       COALESCE(SUM(LENGTH(COALESCE(user_prompt, '')) + LENGTH(main_content)), 0),
                       MIN(created_at), MAX(created_at)
                FROM chat_interactions
                WHERE is_memorized = 1 AND consolidated_at IS NULL
                GROUP BY persona_uid
                ORDER BY persona_uid
                """
            )
            return [tuple(row) for row in cursor.fetchall()]

    def delete(self, msg_uid: int) -> bool:
        with self.connection() as conn:
            cursor = conn.execute(
                """
                DELETE FROM chat_interactions
                WHERE msg_uid = ?
                """,
                (msg_uid,),
            )
            return cursor.rowcount > 0

    def delete_unconsolidated_for_persona(self, persona_uid: int) -> int:
        """Delete turns that have not been consolidated by dreaming yet (used by /bonk)."""
        with self.connection() as conn:
            cursor = conn.execute(
                "DELETE FROM chat_interactions WHERE persona_uid = ? AND is_memorized = 0",
                (persona_uid,),
            )
            return cursor.rowcount
