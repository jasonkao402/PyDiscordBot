from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from persona_db.ChatFlowRepository import PERSONA_COLUMNS, USER_COLUMNS, ChatFlowRepository, MailItem, ProactiveState
from persona_db.ChatInteractionRepository import MIGRATION_COLUMNS as CHAT_MIGRATION_COLUMNS
from persona_db.ChatInteractionRepository import ChatInteractionRepository
from persona_db.DatabaseModels import (
    NOTE_INTEGRATED,
    NOTE_REJECTED,
    ChatInteraction,
    DiscordUser,
    MemoryNote,
    MemoryPage,
    Persona,
    PersonaMemories,
    user_subject,
)
from persona_db.DedupeLogRepository import DedupeLogRepository, DedupeLogRow
from persona_db.DiscordUserRepository import DiscordUserRepository
from persona_db.FeedRepository import FEED_ITEM_COLUMNS, FeedItem, FeedRepository, FeedState
from persona_db.InteractionRepository import InteractionRepository
from persona_db.MemoryNoteRepository import MemoryNoteRepository
from persona_db.MemoryPageRepository import MemoryPageRepository
from persona_db.PersonaMemoriesRepository import PersonaMemoriesRepository
from persona_db.PersonaRepository import PersonaRepository
from persona_db.UsageRepository import UsageRepository, UsageRow

if TYPE_CHECKING:
    from collections.abc import Iterable

# Re-exported so callers (headless_runner, tests) can import models from here at runtime.
__all__ = [
    "ChatInteraction",
    "DedupeLogRow",
    "FeedItem",
    "MailItem",
    "ProactiveState",
    "FeedState",
    "DiscordUser",
    "MemoryNote",
    "MemoryPage",
    "Persona",
    "PersonaDatabase",
    "PageConflictError",
    "PersonaMemories",
    "UsageRow",
]

DB_DEFAULT_PATH = "config/llm_character_cards.db"


class PageConflictError(RuntimeError):
    """A memory page changed (another process/pass wrote it) between reading it and committing a dream."""
SCHEMA_VERSION = 1  # bump when adding a one-time data migration to _run_migrations


class PersonaDatabase:
    # class variables to define allowed update fields for different permission levels
    allowed_fields_basic = frozenset({"last_interaction_recv_at"})
    allowed_fields_owner = frozenset({"persona_name", "content", "visibility", "is_public", "allowed_role_ids"})
    allowed_fields_teammember = frozenset({"persona_name", "content"})

    def __init__(self, db_path: str = DB_DEFAULT_PATH):
        self.db_path = db_path
        self._conn = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            isolation_level=None
        )

        self.personas = PersonaRepository(self._conn)
        self.users = DiscordUserRepository(self._conn)
        self.interactions = InteractionRepository(self._conn)
        self.chat_interactions = ChatInteractionRepository(self._conn)
        self.persona_memories = PersonaMemoriesRepository(self._conn)
        self.memory_pages = MemoryPageRepository(self._conn)
        self.memory_notes = MemoryNoteRepository(self._conn)
        self.usage = UsageRepository(self._conn)
        self.dedupe_log = DedupeLogRepository(self._conn)
        self.feeds = FeedRepository(self._conn)
        self.chat_flow = ChatFlowRepository(self._conn)

        self.init_db()

    @contextmanager
    def transaction(self):
        """Context manager for write/update/delete operations to ensure proper commit/rollback."""
        self._conn.execute("BEGIN IMMEDIATE;")  # acquire a write lock to ensure all changes are flushed
        try:
            yield
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def _ensure_column(self, table: str, column: str, decl: str) -> bool:
        """Idempotently add a column. Returns True when the column was added."""
        existing = {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}
        if column in existing:
            return False
        self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        return True

    def init_db(self):
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = FULL")
        # self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")

        with self.transaction():
            self.personas.create_tables(self._conn)
            self.users.create_tables(self._conn)
            self.interactions.create_tables(self._conn)
            self.chat_interactions.create_tables(self._conn)
            self.persona_memories.create_tables(self._conn)
            self.memory_pages.create_tables(self._conn)
            self.memory_notes.create_tables(self._conn)
            self.usage.create_tables(self._conn)
            self.dedupe_log.create_tables(self._conn)
            self.feeds.create_tables(self._conn)
            self.chat_flow.create_tables(self._conn)

            # Column migrations (safe on both fresh and existing databases)
            self._ensure_column("discord_users", "descr", "TEXT DEFAULT NULL")
            self._ensure_column("personas", "session_reset_msg_uid", "INTEGER DEFAULT 0")
            for column, decl in CHAT_MIGRATION_COLUMNS.items():
                self._ensure_column("chat_interactions", column, decl)
            for column, decl in PERSONA_COLUMNS.items():
                self._ensure_column("personas", column, decl)
            for column, decl in USER_COLUMNS.items():
                self._ensure_column("discord_users", column, decl)
            for column, decl in FEED_ITEM_COLUMNS.items():
                self._ensure_column("feed_items", column, decl)

            self._run_migrations()

    def _run_migrations(self) -> None:
        """One-time data migrations, tracked with PRAGMA user_version."""
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 1:
            # v1: memory hierarchy.
            # - Legacy /memo summaries become pending notes, so the first dreaming pass folds them into pages.
            # - Existing transcripts are marked consolidated: the legacy memos already summarize them, and
            #   dreaming the whole history at once would be slow and expensive. They stay searchable.
            for memory in self._all_legacy_memories():
                self.memory_notes.create(
                    persona_uid=memory.persona_uid,
                    user_uid=None,
                    content=f"[舊版 /memo 摘要]\n{memory.memory_content}",
                    created_at=memory.created_at,
                )
            self._conn.execute("UPDATE chat_interactions SET is_memorized = 1")
        if version < SCHEMA_VERSION:
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _all_legacy_memories(self) -> list[PersonaMemories]:
        persona_uids = [row[0] for row in self._conn.execute("SELECT DISTINCT persona_uid FROM persona_memories")]
        result: list[PersonaMemories] = []
        for uid in persona_uids:
            result.extend(reversed(self.persona_memories.list_by_persona_uid(uid)))  # oldest first
        return result

    def write_to_disk(self):
        """
        Manually forces a WAL checkpoint.
        Note: This is usually not required for data safety, as commit() already writes to the WAL file.
        """
        try:
            cursor = self._conn.cursor()
            cursor.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            busy, log_pages, checkpoint_pages = cursor.fetchone()

            if busy:
                print(f"Checkpoint was busy (active readers/writers). {log_pages} log pages and {checkpoint_pages} checkpoint pages remain.")
        except Exception as e:
            print(f"Failed to checkpoint WAL: {e}")
            raise
        else:
            cursor.close()

    # ------------------------------------------------------------------ personas

    def count_personas_by_owner(self, owner_uid: int) -> int:
        """Count the number of personas owned by a specific user."""
        return self.personas.count_by_owner(owner_uid)

    def create_persona(self, persona_name: str, content: str, owner_uid: int, is_public: bool, allowed_role_ids: set[int] | None = None) -> int:
        """Create a new persona"""
        with self.transaction():
            return self.personas.create(persona_name, content, owner_uid, is_public, allowed_role_ids)

    def get_persona(self, persona_uid: int, user_uid: int, role_ids: set[int] | None = None) -> Persona | None:
        """Get a persona if user has permission to basic_read it"""
        persona = self.personas.fetch_by_uid(persona_uid)
        if persona and persona.check_perm_basic(user_uid, role_ids):
            return persona
        return None

    def get_persona_no_check(self, persona_uid: int) -> Persona | None:
        """Get a persona without permission check, only for cache use"""
        return self.personas.fetch_by_uid(persona_uid)

    def list_all_personas(self) -> list[Persona]:
        """Every persona without a permission check: for the local admin dashboard only."""
        return self.personas.list_all()

    def _get_allowed_fields_for_user(self, persona_uid: int, user_uid: int, user_role_ids: set[int]) -> set[str]:
        _persona = self.personas.fetch_by_uid(persona_uid)
        if not _persona:
            msg = f"Persona with uid {persona_uid} not found."
            raise ValueError(msg)

        _allowed_fields = set(self.allowed_fields_basic)
        if _persona.owner_uid == user_uid:
            _allowed_fields |= self.allowed_fields_owner
        # any intersection between persona's allowed_role_ids and user's role_ids:
        elif (_persona.allowed_role_ids & user_role_ids):
            _allowed_fields |= self.allowed_fields_teammember

        return _allowed_fields

    def update_persona(self, persona_uid: int, user_uid: int, user_roles: set[int], **updates) -> bool:
        """Update a persona - branching logic based on whether the user is owner or has role-based permission"""
        if not updates:
            return False

        allowed_fields = self._get_allowed_fields_for_user(persona_uid, user_uid, user_roles)
        invalid_fields = set(updates) - allowed_fields
        if invalid_fields:
            # raise ValueError(f"Unsupported persona update fields: {sorted(invalid_fields)}")
            print(f"User {user_uid} attempted to update fields {sorted(invalid_fields)} which are not allowed based on their permissions.")
            return False

        with self.transaction():
            return self.personas.update(persona_uid, **updates)

    def admin_update_persona(self, persona_uid: int, **updates) -> Persona | None:
        """Local admin dashboard update without Discord role checks."""
        if not updates:
            return self.personas.fetch_by_uid(persona_uid)
        with self.transaction():
            if not self.personas.update(persona_uid, **updates):
                return None
            return self.personas.fetch_by_uid(persona_uid)

    def delete_persona(self, persona_uid: int, user_uid: int) -> bool:
        """Delete a persona - only owner can delete"""
        with self.transaction():
            self.users._unbind_selected_user_for_persona(persona_uid)
            return self.personas.delete(persona_uid, user_uid)

    def list_personas(self, user_uid: int, role_ids: set[int] | None = None) -> list[Persona]:
        """List all personas visible to user (their own + public personas)"""
        return self.personas.list_visible_for_user(user_uid, role_ids)

    def set_selected_persona(self, persona_uid: int, user_uid: int, role_ids: set[int] | None = None) -> bool:
        """Set user's selected persona"""
        persona = self.get_persona(persona_uid, user_uid, role_ids)
        if not persona:
            return False

        with self.transaction():
            self.users.upsert_selected_persona(user_uid, persona_uid)
        return True

    def get_selected_persona(self, user_uid: int) -> Persona | None:
        """Get user's currently selected persona"""
        persona_uid = self.users.get_selected_persona_uid(user_uid)
        if persona_uid is None:
            return None
        return self.personas.fetch_by_uid(persona_uid)

    def get_selected_persona_uid(self, user_uid: int) -> int | None:
        """Get user's currently selected persona uid"""
        return self.users.get_selected_persona_uid(user_uid)

    def deselect_persona(self, user_uid: int):
        """Clear user's selected persona"""
        with self.transaction():
            self.users.deselect_persona(user_uid)

    def get_session_reset(self, persona_uid: int) -> int:
        return self.personas.get_session_reset(persona_uid)

    def set_session_reset(self, persona_uid: int, msg_uid: int) -> None:
        with self.transaction():
            self.personas.set_session_reset(persona_uid, msg_uid)

    def bonk_persona(self, persona_uid: int, reset_msg_uid: int) -> tuple[int, int]:
        """Atomically advance the session watermark and delete unconsolidated turns + pending notes.

        Already-consolidated history (is_memorized=1) and memory pages are preserved.
        Returns (turns_deleted, pending_notes_deleted).
        """
        with self.transaction():
            notes_deleted = self.memory_notes.delete_pending_for_persona(persona_uid)
            turns_deleted = self.chat_interactions.delete_unconsolidated_for_persona(persona_uid)
            self.personas.set_session_reset(persona_uid, reset_msg_uid)
            return turns_deleted, notes_deleted

    # ------------------------------------------------------------------ interaction stats

    def increment_interaction_count(self, persona_uid: int, user_uid: int):
        """Increment the interaction count for a user and persona."""
        with self.transaction():
            self.interactions.increment_interaction_count(persona_uid, user_uid)

    def get_user_interaction_stats(self, user_uid: int) -> dict[str, Any] | None:
        """Get interaction statistics for a specific user."""
        return self.interactions.get_user_interaction_stats(user_uid)

    def get_top_users(self, limit: int = 5) -> list[tuple]:
        """Get top users by total interaction count."""
        return self.interactions.get_top_users(limit)

    def list_users_for_persona(self, persona_uid: int, limit: int = 30) -> list[int]:
        return self.interactions.list_users_for_persona(persona_uid, limit)

    # ------------------------------------------------------------------ transcripts

    def create_chat_interaction(
        self,
        msg_uid: int,
        user_uid: int,
        persona_uid: int,
        main_content: str,
        summary: str | None = None,
        user_prompt: str | None = None,
    ) -> bool:
        """Create a chat interaction record. returns the msg_uid if successful."""
        with self.transaction():
            return self.chat_interactions.create(
                msg_uid=msg_uid,
                user_uid=user_uid,
                persona_uid=persona_uid,
                main_content=main_content,
                summary=summary,
                user_prompt=user_prompt,
            )

    def save_chat_interaction(self, ci: ChatInteraction) -> bool:
        """Persist the same ChatInteraction object that lives in session memory (single msg_uid)."""
        with self.transaction():
            return self.chat_interactions.insert(ci)

    def get_chat_interaction(self, msg_uid: int) -> ChatInteraction | None:
        """Get a chat interaction by message uid."""
        return self.chat_interactions.fetch_by_msg_uid(msg_uid)

    def list_chat_interactions_for_persona(self, persona_uid: int, limit: int | None = None) -> list[ChatInteraction]:
        """List chat interactions for a persona."""
        return self.chat_interactions.list_by_persona_uid(persona_uid, limit=limit)

    def list_recent_chat_interactions(self, persona_uid: int, limit: int, after_msg_uid: int = 0) -> list[ChatInteraction]:
        """Newest turns (oldest -> newest), used to rehydrate session memory after a restart."""
        return self.chat_interactions.list_recent_by_persona_uid(persona_uid, limit, after_msg_uid)

    def list_unconsolidated_interactions(self, persona_uid: int, limit: int | None = None) -> list[ChatInteraction]:
        return self.chat_interactions.list_unconsolidated(persona_uid, limit)

    def list_legacy_interactions(self, persona_uid: int, limit: int | None = None) -> list[ChatInteraction]:
        return self.chat_interactions.list_legacy(persona_uid, limit)

    def legacy_interaction_stats(self) -> list[tuple[int, int, int, str, str]]:
        return self.chat_interactions.legacy_stats()

    def count_unconsolidated_interactions(self, persona_uid: int) -> int:
        return self.chat_interactions.count_unconsolidated(persona_uid)

    def unconsolidated_activity(self) -> list[tuple[int, int, int]]:
        return self.chat_interactions.unconsolidated_activity()

    def list_chat_interactions_for_user(self, user_uid: int, limit: int | None = None) -> list[ChatInteraction]:
        """List chat interactions for a user."""
        return self.chat_interactions.list_by_user_uid(user_uid, limit=limit)

    def update_chat_interaction(self, msg_uid: int, **updates) -> bool:
        """Update a chat interaction record."""
        with self.transaction():
            return self.chat_interactions.update(msg_uid, **updates)

    def mark_chat_interaction_memorized(self, msg_uid: int, summary: str | None = None) -> bool:
        """Mark a chat interaction as memorized."""
        with self.transaction():
            return self.chat_interactions.mark_memorized(msg_uid, summary=summary)

    def delete_chat_interaction(self, msg_uid: int) -> bool:
        """Delete a chat interaction record and any pending notes created by that turn."""
        with self.transaction():
            self.memory_notes.delete_by_source_msg(msg_uid)
            return self.chat_interactions.delete(msg_uid)

    def revert_chat_interaction(self, msg_uid: int) -> tuple[bool, int, bool]:
        """Atomically delete a turn and its pending notes; returns (deleted, pending_notes_deleted, was_consolidated)."""
        with self.transaction():
            row = self.chat_interactions.fetch_by_msg_uid(msg_uid)
            was_consolidated = bool(row and row.is_memorized)
            notes_deleted = self.memory_notes.delete_by_source_msg(msg_uid)
            deleted = self.chat_interactions.delete(msg_uid)
            return deleted, notes_deleted, was_consolidated

    # ------------------------------------------------------------------ legacy persona memories

    def create_persona_memory(
        self,
        memory_content: str,
        persona_uid: int,
        source_msg_uids: list[int],
    ) -> int:
        """Create a persona memory record."""
        with self.transaction():
            return self.persona_memories.create(
                memory_content=memory_content,
                persona_uid=persona_uid,
                source_msg_uids=source_msg_uids,
            )

    def get_persona_memory(self, memory_uid: int) -> PersonaMemories | None:
        """Get a persona memory by uid."""
        return self.persona_memories.fetch_by_uid(memory_uid)

    def list_persona_memories(self, persona_uid: int) -> list[PersonaMemories]:
        """List persona memories for a persona."""
        return self.persona_memories.list_by_persona_uid(persona_uid)

    def update_persona_memory(self, memory_uid: int, **updates) -> bool:
        """Update a persona memory record."""
        with self.transaction():
            return self.persona_memories.update(memory_uid, **updates)

    def delete_persona_memory(self, memory_uid: int) -> bool:
        """Delete a persona memory record."""
        with self.transaction():
            return self.persona_memories.delete(memory_uid)

    # ------------------------------------------------------------------ memory hierarchy: notes + pages

    def create_memory_note(
        self, persona_uid: int, user_uid: int | None, content: str, source_msg_uid: int | None = None
    ) -> int:
        with self.transaction():
            return self.memory_notes.create(persona_uid, user_uid, content, source_msg_uid)

    def list_memory_notes(self, persona_uid: int, status: str | None = None, limit: int | None = None,
                          *, newest_first: bool = False) -> list[MemoryNote]:
        return self.memory_notes.list_by_persona(persona_uid, status=status, limit=limit, newest_first=newest_first)

    def count_memory_notes(self, persona_uid: int) -> dict[str, int]:
        """Notes per status, e.g. {"pending": 3, "integrated": 12}."""
        return self.memory_notes.count_by_status(persona_uid)

    def personas_with_pending_notes(self) -> list[int]:
        return self.memory_notes.pending_personas()

    def get_memory_page(self, persona_uid: int, subject_key: str) -> MemoryPage | None:
        return self.memory_pages.fetch(persona_uid, subject_key)

    def list_memory_pages(self, persona_uid: int) -> list[MemoryPage]:
        return self.memory_pages.list_by_persona(persona_uid)

    def list_memory_page_history(self, page_uid: int) -> list[tuple[int, str, str]]:
        return self.memory_pages.list_history(page_uid)

    def update_memory_page(self, persona_uid: int, page_uid: int, content: str, expected_version: int) -> MemoryPage | None:
        """Manually edit a page with optimistic locking; old version is archived to memory_page_history."""
        with self.transaction():
            page = self.memory_pages.fetch_by_uid(page_uid)
            if page is None or page.persona_uid != persona_uid:
                return None
            if page.version != expected_version:
                msg = f"{page.subject_key} is now v{page.version}, expected v{expected_version}"
                raise PageConflictError(msg)
            return self.memory_pages.upsert(persona_uid, page.subject_key, content.strip(), [])

    def delete_memory_page(self, persona_uid: int, page_uid: int, expected_version: int) -> bool | None:
        """Delete a page and its history with optimistic locking. Returns None when not found."""
        with self.transaction():
            page = self.memory_pages.fetch_by_uid(page_uid)
            if page is None or page.persona_uid != persona_uid:
                return None
            if page.version != expected_version:
                msg = f"{page.subject_key} is now v{page.version}, expected v{expected_version}"
                raise PageConflictError(msg)
            return self.memory_pages.delete(persona_uid, page.subject_key)

    def get_memory_note(self, note_uid: int) -> MemoryNote | None:
        return self.memory_notes.fetch(note_uid)

    def update_memory_note(
        self,
        persona_uid: int,
        note_uid: int,
        *,
        content: str | None = None,
        status: str | None = None,
        reason: str | None = None,
    ) -> MemoryNote | None:
        with self.transaction():
            note = self.memory_notes.fetch(note_uid)
            if note is None or note.persona_uid != persona_uid:
                return None
            if content is not None:
                self.memory_notes.update_content(note_uid, content.strip())
            if status is not None:
                self.memory_notes.set_status(note_uid, status, reason)
            return self.memory_notes.fetch(note_uid)

    def delete_memory_note(self, persona_uid: int, note_uid: int) -> bool:
        with self.transaction():
            note = self.memory_notes.fetch(note_uid)
            if note is None or note.persona_uid != persona_uid:
                return False
            return self.memory_notes.delete(note_uid)

    def commit_dream(
        self,
        persona_uid: int,
        pages: Iterable[tuple[str, str]],
        note_verdicts: Iterable[tuple[int, bool, str]],
        consolidated_msg_uids: Iterable[int],
        expected_versions: dict[str, int] | None = None,
    ) -> None:
        """Atomically apply one dreaming pass.

        pages: (subject_key, content); empty content deletes the page.
        note_verdicts: (note_uid, integrated?, reason).
        consolidated_msg_uids: transcript turns this pass read; they become is_memorized=1 (+ consolidated_at).
        expected_versions: subject_key -> page version the pass read (0 = did not exist). If any page changed
            meanwhile (e.g. the bot and backfill_memory_pages.py dreaming at once) nothing is written and
            PageConflictError is raised (optimistic locking across processes).
        """
        consolidated = list(consolidated_msg_uids)
        with self.transaction():
            for subject_key, expected in (expected_versions or {}).items():
                current = self.memory_pages.fetch(persona_uid, subject_key)
                if (current.version if current else 0) != expected:
                    msg = f"{subject_key} is now v{current.version if current else 0}, expected v{expected}"
                    raise PageConflictError(msg)
            for subject_key, content in pages:
                if content.strip():
                    self.memory_pages.upsert(persona_uid, subject_key, content.strip(), consolidated)
                else:
                    self.memory_pages.delete(persona_uid, subject_key)
            for note_uid, integrated, reason in note_verdicts:
                self.memory_notes.set_status(note_uid, NOTE_INTEGRATED if integrated else NOTE_REJECTED, reason)
            self.chat_interactions.mark_memorized_many(consolidated)

    # ------------------------------------------------------------------ mailbox and chat-flow settings

    def add_mail(self, persona_uid: int, channel_id: int, user_uid: int, user_name: str, display_name: str,
                 discord_msg_id: int | None, content: str, image_url: str | None = None) -> MailItem:
        with self.transaction():
            item = self.chat_flow.add(persona_uid, channel_id, user_uid, user_name, display_name, discord_msg_id,
                                      content, image_url)
            self.chat_flow.set_last_channel(user_uid, channel_id)
            return item

    def pending_mail(self, persona_uid: int, channel_id: int, limit: int | None = None) -> list[MailItem]:
        return self.chat_flow.pending(persona_uid, channel_id, limit)

    def pending_mail_keys(self) -> list[tuple[int, int]]:
        return self.chat_flow.pending_keys()

    def mark_mail_processed(self, item_uids: Iterable[int]) -> int:
        with self.transaction():
            return self.chat_flow.mark_processed(item_uids)

    def purge_processed_mail(self, cutoff_iso: str) -> int:
        with self.transaction():
            return self.chat_flow.purge_processed_before(cutoff_iso)

    def last_mail_at(self, persona_uid: int, user_uid: int) -> str | None:
        return self.chat_flow.last_mail_at(persona_uid, user_uid)

    def proactive_targets(self) -> list[tuple[int, int, int]]:
        return self.chat_flow.proactive_targets()

    def get_proactive_state(self, user_uid: int, persona_uid: int) -> ProactiveState | None:
        return self.chat_flow.get_proactive_state(user_uid, persona_uid)

    def save_proactive_state(self, state: ProactiveState) -> None:
        with self.transaction():
            self.chat_flow.save_proactive_state(state)

    def offered_reasons(self, user_uid: int, persona_uid: int) -> set[str]:
        return self.chat_flow.offered_reasons(user_uid, persona_uid)

    def mark_offered(self, user_uid: int, persona_uid: int, keys: Iterable[str]) -> None:
        with self.transaction():
            self.chat_flow.mark_offered(user_uid, persona_uid, keys)

    def purge_offered_reasons(self, cutoff_iso: str) -> int:
        with self.transaction():
            return self.chat_flow.purge_offered_before(cutoff_iso)

    def get_persona_flow(self, persona_uid: int) -> tuple[str, bool]:
        return self.chat_flow.get_persona_flow(persona_uid)

    def set_persona_flow(self, persona_uid: int, *, reply_mode: str | None = None,
                         proactive: bool | None = None) -> bool:
        with self.transaction():
            return self.chat_flow.set_persona_flow(persona_uid, reply_mode=reply_mode, proactive=proactive)

    def get_user_flow(self, user_uid: int) -> tuple[int | None, bool]:
        return self.chat_flow.get_user_flow(user_uid)

    def set_proactive_opt_in(self, user_uid: int, opt_in: bool) -> None:
        with self.transaction():
            self.users.create_if_missing(user_uid)
            self.chat_flow.set_proactive_opt_in(user_uid, opt_in)

    # ------------------------------------------------------------------ RSS feeds (external data, not memory)

    def add_feed_items(self, feed_name: str, items: Iterable[tuple[str, str, str, str, str | None]],
                       fetched_at: str | None = None) -> int:
        with self.transaction():
            return self.feeds.add_items(feed_name, items, fetched_at)

    def list_feed_items(self, feed_names: Iterable[str] | None = None, limit: int | None = None) -> list[FeedItem]:
        return self.feeds.list_items(feed_names, limit)

    def purge_feed_items(self, cutoff_iso: str) -> int:
        with self.transaction():
            return self.feeds.purge_before(cutoff_iso)

    def browse_feed_items(self, feed_name: str | None = None, state: str | None = None, limit: int = 200,
                          offset: int = 0) -> tuple[list[FeedItem], int]:
        return self.feeds.browse(feed_name, state, limit, offset)

    def stored_feed_names(self) -> list[str]:
        return self.feeds.feed_names()

    def get_feed_item(self, item_uid: int) -> FeedItem | None:
        return self.feeds.get_item(item_uid)

    def add_manual_feed_item(self, feed_name: str, title: str, summary: str, link: str, published_at: str | None) -> int:
        with self.transaction():
            return self.feeds.add_manual(feed_name, title, summary, link, published_at)

    def update_feed_item(self, item: FeedItem) -> None:
        with self.transaction():
            self.feeds.update_item(item)

    def delete_feed_item(self, item_uid: int) -> bool:
        with self.transaction():
            return self.feeds.delete_item(item_uid)

    def get_feed_state(self, feed_name: str) -> FeedState | None:
        return self.feeds.get_state(feed_name)

    def set_feed_state(self, feed_name: str, *, etag: str | None, last_modified: str | None,
                       error: str | None) -> None:
        with self.transaction():
            self.feeds.set_state(feed_name, etag=etag, last_modified=last_modified, error=error)

    def forget_user(self, persona_uid: int, user_uid: int) -> tuple[bool, int]:
        """Delete a user's page and notes for one persona. Raw transcripts are kept."""
        with self.transaction():
            page_deleted = self.memory_pages.delete(persona_uid, user_subject(user_uid))
            notes_deleted = self.memory_notes.delete_for_user(persona_uid, user_uid)
            self.chat_flow.forget_user(persona_uid, user_uid)
        return page_deleted, notes_deleted

    # ------------------------------------------------------------------ LLM usage counters

    def record_llm_usage(self, day: str, model: str, kind: str, **numbers) -> None:
        with self.transaction():
            self.usage.record(day, model, kind, **numbers)

    def list_llm_usage(self, day: str) -> list[UsageRow]:
        return self.usage.list_day(day)

    def llm_requests_for(self, day: str, model: str) -> int:
        return self.usage.requests_for(day, model)

    # ------------------------------------------------------------------ remember dedupe log

    def record_dedupe(self, persona_uid: int, user_uid: int | None, subject: str, note: str, source_label: str,
                      source_text: str, stage: str, **values) -> int:
        """One compared pair of `remember` dedupe (see DedupeLogRepository.record for `values`)."""
        with self.transaction():
            return self.dedupe_log.record(persona_uid, user_uid, subject, note, source_label, source_text, stage,
                                          **values)

    def list_dedupe_log(self, persona_uid: int | None = None, *, labeled: bool | None = None,
                        limit: int | None = None) -> list[DedupeLogRow]:
        return self.dedupe_log.list(persona_uid, labeled=labeled, limit=limit)

    def set_dedupe_label(self, log_uid: int, label: str | None, labeled_by: str | None = "owner") -> bool:
        with self.transaction():
            return self.dedupe_log.set_label(log_uid, label, labeled_by)

    # ------------------------------------------------------------------ discord users

    def create_discord_user(self, user_uid: int) -> None:
        """Create a new Discord user if they don't already exist."""
        with self.transaction():
            self.users.create_if_missing(user_uid)

    def get_discord_user(self, user_uid: int) -> DiscordUser | None:
        """Retrieve a Discord user by their UID."""
        return self.users.fetch_by_uid(user_uid)

    def update_discord_user(self, user_uid: int, **updates) -> bool:
        """Update a Discord user's attributes."""
        with self.transaction():
            return self.users.update(user_uid, **updates)

    def get_discord_user_preferred_name(self, user_uid: int) -> str | None:
        """Get a Discord user's preferred name."""
        user = self.get_discord_user(user_uid)
        return user.preferred_name if user else None
