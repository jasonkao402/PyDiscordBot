"""Standalone SQLite-backed store for the dashboard (run_webui.py).

Satisfies the same read/write surface as ChatContextManager for webui/memory.py and webui/health.py, without
importing discord.py, openai, LLMAPI, or JevAPI. Safe alongside a running bot because SQLite runs in WAL mode
and memory page edits are version-checked (optimistic locking).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Protocol

from config_loader import cfg, config_toml
from helper_func.long_term_memory import DEFAULT_MEMORY_RULES, MemoryRetriever, SearchHit
from persona_db.DatabaseModels import SHARED_SUBJECT, user_subject
from persona_db.PersonaDatabase import DB_DEFAULT_PATH, PersonaDatabase

if TYPE_CHECKING:
    from collections.abc import Callable

    from helper_func.utilFunc import UserDict
    from persona_db.DatabaseModels import MemoryPage, Persona

BILLING_MODES = ("token", "request")


class MemoryBackend(Protocol):
    """Minimal contract shared by ChatContextManager (in-process) and MemoryStore (standalone WebUI)."""

    db: PersonaDatabase

    def user_name(self, user_uid: int, hint: str | None = None) -> str: ...
    def ensure_session(self, persona_uid: int) -> int: ...
    def memory_index(self, persona: Persona) -> str: ...
    def speaker_memory(self, persona: Persona, user_dict: UserDict) -> str: ...
    def search_memory(
        self, persona: Persona, query: str, speaker_name: str | None = None, top_k: int | None = None
    ) -> list[SearchHit]: ...
    def dream_status(self, persona_uid: int) -> dict[str, Any]: ...
    @staticmethod
    def usage_day() -> str: ...


def billing_for_provider(name: str) -> str:
    """[api_token.<name>] billing: 'token', 'request', or 'unknown'."""
    value = str(config_toml.get("api_token", {}).get(name, {}).get("billing") or "").strip().lower()
    return value if value in BILLING_MODES else "unknown"


def billing_by_model() -> dict[str, str]:
    """Model id -> 'token' | 'request' | 'mixed' | 'unknown' across [api_token.*]."""
    modes: dict[str, set[str]] = {}
    for name, section in (config_toml.get("api_token") or {}).items():
        if isinstance(section, dict) and (model := str(section.get("model") or "")):
            modes.setdefault(model, set()).add(billing_for_provider(name))
    return {m: (next(iter(s)) if len(s) == 1 else "mixed") for m, s in modes.items()}


def _truncate(text: str, budget: int, suffix: str = "…") -> str:
    text = (text or "").strip()
    if len(text) <= budget:
        return text
    cut = text.rfind("\n", budget // 2, budget)
    head = text[:cut] if cut > 0 else text[:budget]
    return head.rstrip() + ("\n" + suffix if cut > 0 else suffix)


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()
    return ""


class MemoryStore:
    """DB-only state for the standalone WebUI process."""

    def __init__(
        self,
        db_path: str | None = None,
        *,
        bot_status_getter: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.db = PersonaDatabase(db_path or cfg("database", "path", DB_DEFAULT_PATH))
        self._bot_status_getter = bot_status_getter
        self.retriever = MemoryRetriever(
            self.db,
            rrf_k=int(cfg("memory", "rrf_k", 60)),
            transcript_limit=int(cfg("memory", "search_transcript_limit", 400)),
        )

    def close(self) -> None:
        self.db._conn.close()

    def _bot_status(self) -> dict[str, Any]:
        return self._bot_status_getter() if self._bot_status_getter else {}

    @staticmethod
    def usage_day() -> str:
        tz = timezone(timedelta(hours=float(cfg("usage", "tz_offset_hours", 8))))
        return datetime.now(tz).strftime("%Y-%m-%d")

    def user_name(self, user_uid: int, hint: str | None = None) -> str:
        user = self.db.get_discord_user(user_uid)
        if user and user.preferred_name:
            return user.preferred_name
        return hint or f"User{user_uid % 10000}"

    def ensure_session(self, _persona_uid: int) -> int:
        return 0

    def _page_user_names(self, pages: list[MemoryPage]) -> dict[int, str]:
        return {p.user_uid: self.user_name(p.user_uid) for p in pages if p.user_uid is not None}

    def _session_msg_uids(self, persona_uid: int) -> set[int]:
        limit = int(cfg("llm_model", "detail_memory_range", 14))
        rows = self.db.list_recent_chat_interactions(persona_uid, limit, self.db.get_session_reset(persona_uid))
        return {ci.msg_uid for ci in rows}

    def search_memory(
        self, persona: Persona, query: str, speaker_name: str | None = None, top_k: int | None = None
    ) -> list[SearchHit]:
        pages = self.db.list_memory_pages(persona.uid)
        docs = self.retriever.corpus(
            persona.uid,
            persona.persona_name,
            exclude_msg_uids=self._session_msg_uids(persona.uid),
            user_names=self._page_user_names(pages),
        )
        k = top_k or int(cfg("llm_model", "retrieval_memory_range", 3))
        return self.retriever.search(docs, query, speaker_name=speaker_name, top_k=k,
                                     extra_names=[persona.persona_name])

    @staticmethod
    def _search_hint() -> str:
        return "…（更多內容可用 search_memory 查詢）" if cfg("memory", "agent_tools", True) else "…"

    def memory_index(self, persona: Persona) -> str:
        pages = self.db.list_memory_pages(persona.uid)
        shared = next((p for p in pages if p.subject_key == SHARED_SUBJECT), None)
        index_budget = int(cfg("memory", "inject_index_chars", 800))
        index_parts = []
        if shared:
            index_parts.append(_truncate(shared.content, index_budget // 2, self._search_hint()))
        known = [line for p in pages if p.user_uid is not None and (line := _first_line(p.content))]
        if known:
            index_parts.append("我認識的人：\n" + "\n".join(f"- {line}" for line in known))

        out = ""
        if index_parts:
            out = "<記憶索引>\n" + _truncate("\n".join(index_parts), index_budget, self._search_hint()) + "\n</記憶索引>"
        if cfg("memory", "agent_tools", True):
            rules = cfg("prompt_template", "memory_rules", "") or DEFAULT_MEMORY_RULES
            out = f"{out}\n{rules}" if out else rules
        return out

    def speaker_memory(self, persona: Persona, user_dict: UserDict) -> str:
        page = self.db.get_memory_page(persona.uid, user_subject(user_dict.uid))
        if not page:
            return ""
        budget = int(cfg("memory", "inject_user_chars", 1500))
        return f"<關於{user_dict.effective_name}的記憶>\n{_truncate(page.content, budget, self._search_hint())}\n</關於{user_dict.effective_name}的記憶>"

    def dream_status(self, persona_uid: int) -> dict[str, Any]:
        unconsolidated = self.db.count_unconsolidated_interactions(persona_uid)
        threshold = int(cfg("llm_model", "summary_memory_range", 14))
        auto_dream = bool(cfg("memory", "auto_dream", True))
        bot = self._bot_status()
        dreaming = persona_uid in set(bot.get("dreaming_personas") or ())
        backoff = persona_uid in set(bot.get("backoff_personas") or ())
        return {
            "unconsolidated": unconsolidated,
            "threshold": threshold,
            "auto_dream": auto_dream,
            "dreaming": dreaming,
            "backoff": backoff,
            "should_dream": auto_dream and not dreaming and not backoff and unconsolidated >= threshold,
        }

    def active_model_route(self) -> tuple[str, str]:
        bot = self._bot_status()
        if bot.get("main_model"):
            return str(bot.get("main_provider") or ""), str(bot["main_model"])
        provider = str(cfg("llm_model", "provider_llm", "") or "")
        model = str(config_toml.get("api_token", {}).get(provider, {}).get("model") or "")
        return provider, model
