"""Shared state + the memory hierarchy orchestration used by the Discord cogs and headless_runner.

Memory layers (see "The components of agent memory", Anthropic):
  transcripts (chat_interactions)  ->  notes (memory_notes)  ->  wiki pages (memory_pages)  ->  injected context
Dreaming = an offline pass that reads the lower layers and rewrites pages, validating notes against transcripts.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from time import time_ns
from typing import TYPE_CHECKING, Any

from config_loader import cfg
from helper_func.dreaming import (
    DEFAULT_DREAM_OPS_SYSTEM,
    DEFAULT_DREAM_SYSTEM,
    FIXED_DREAM_SECTIONS,
    Aliases,
    build_dream_ops_prompt,
    build_dream_prompt,
    dream_system_values,
    parse_dream_ops_output,
    parse_dream_output,
    render_template,
)
from helper_func.jev_API import JevAPI
from helper_func.llm_agent_API import LLMAPI, provider_model
from helper_func.long_term_memory import (
    DEFAULT_MEMORY_RULES,
    MemoryRetriever,
    SearchHit,
    format_hits,
    jev_says_duplicate,
    normalize,
    note_coverage,
    split_page_entries,
)
from helper_func.memory_page_format import (
    append_to_archive,
    build_memory_index,
    cap_shared_events,
    page_marker_uids,
    render_speaker_memory,
    strip_markers,
)
from helper_func.prompt_preset import PromptLayout, build_layout, volatile_placeholders
from helper_func.rss_feed import feeds_for_persona
from helper_func.turn_trace import TraceRecorder, outcome
from helper_func.utilFunc import TWTZ, speaker_labels, speaker_tag
from persona_db.DatabaseModels import NOTE_PENDING, SHARED_ARCHIVE_SUBJECT, SHARED_SUBJECT, user_subject
from persona_db.DedupeLogRepository import STAGE_BELOW, STAGE_EXACT, STAGE_JEV, STAGE_JEV_ERROR, STAGE_LEXICAL
from persona_db.PersonaDatabase import DB_DEFAULT_PATH, PageConflictError, PersonaDatabase

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Sequence

    from helper_func.moderation import TrimedResponse
    from helper_func.turn_trace import TurnTrace
    from helper_func.utilFunc import UserDict
    from persona_db.DatabaseModels import ChatInteraction, MemoryPage, Persona

    type Deliver = Callable[[TrimedResponse, Callable[[], None]], Awaitable[None]]

logger = logging.getLogger(__name__)

MEMORY_TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "search_memory",
            "description": (
                "搜尋你的長期記憶（記憶頁、筆記、較早的對話紀錄）。使用者提到過去的事、或你不確定自己記不記得時使用。"
                "這是關鍵字比對，不懂同義詞：查不到時換一組不同的詞再查一次，再說不記得。"
            ),
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": (
                    "用空格分隔的多個關鍵字：使用者的原話，加上同義詞和可能出現的具體名稱。"
                    "例如問「我在學什麼樂器」→「樂器 吉他 鋼琴 學 練習」；問「他的狗叫什麼」→「狗 狗狗 柯基 寵物 名字」"
                )}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember",
            "description": "寫下一則筆記，之後整理記憶時會納入。使用者要你記住某件事，或某件事明顯值得記住時使用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "要記住的事，寫清楚是誰、什麼事、什麼時候"},
                    "about": {"type": "string", "description": "填對話中的名字，同名時請填完整標記（如小明#475c4e36）。不填就是第一個說話的人"},
                },
                "required": ["content"],
            },
        },
    },
]

# Tools whose result the model never needs: with reply text next to them, the turn ends without another request.
INLINE_TOOLS = frozenset({"remember"})


def mem_cfg(key: str, default: Any) -> Any:
    return cfg("memory", key, default)


@dataclass
class BonkResult:
    turns_deleted: int = 0
    notes_deleted: int = 0


@dataclass
class GobackResult:
    interaction: ChatInteraction
    notes_deleted: int = 0
    was_consolidated: bool = False
    dreaming_in_progress: bool = False


@dataclass
class DreamResult:
    ok: bool
    message: str
    pages_changed: list[str] = field(default_factory=list)
    notes_integrated: int = 0
    notes_rejected: list[tuple[int, str]] = field(default_factory=list)
    turns_consolidated: int = 0
    token_usage: dict = field(default_factory=dict)
    conflict: bool = False  # pages changed underneath (another process dreamed); safe to retry

    def summary(self) -> str:
        if not self.ok or not (self.pages_changed or self.notes_integrated or self.notes_rejected
                               or self.turns_consolidated):
            return self.message
        lines = [
            (f"整理了 {self.turns_consolidated} 輪對話，"
             f"筆記 {self.notes_integrated} 則納入、{len(self.notes_rejected)} 則退回。"),
            f"更新的記憶頁：{', '.join(self.pages_changed) if self.pages_changed else '（無）'}",
        ]
        lines.extend(f"- 退回 note#{uid}：{reason}" for uid, reason in self.notes_rejected)
        return "\n".join(lines)


class _ToolSession:
    """Executes the persona's memory tools for one chat turn. `remember` notes are buffered and only
    written if the turn succeeds (a failed/rejected reply must not leave notes behind).

    `people` are the turn's speakers in order (a mailbox batch may have several); a note belongs to the one its
    `about` names. Missing or unknown names default to the first speaker, ambiguous names are rejected."""

    def __init__(self, ctx: ChatContextManager, persona: Persona, people: Sequence[UserDict]):
        self.ctx, self.persona, self.people = ctx, persona, list(people)
        self.labels = speaker_labels({p.uid: p.effective_name for p in self.people}, persona_uid=persona.uid)
        self.notes: list[tuple[str, UserDict]] = []
        self._needs_followup = False

    def consume_followup(self) -> bool:
        """Return whether a tool rejected input and needs the model to retry, then clear the flag."""
        needs_followup, self._needs_followup = self._needs_followup, False
        return needs_followup

    def _about(self, name: object) -> UserDict | str:
        """Resolve a speaker or return a clarification for the model before buffering anything."""
        wanted = str(name or "").strip().casefold()
        if not wanted:
            return self.people[0]

        # A tag alone can collide even when the full labels differ. Never pick the first hit.
        matches = {}
        for person in self.people:
            tag = speaker_tag(self.persona.uid, person.uid)
            label = f"{person.effective_name}#{tag}".strip().casefold()
            if wanted in {label, f"#{tag}", tag}:
                matches[person.uid] = person
        if not matches:
            matches = {p.uid: p for p in self.people
                       if wanted in {p.effective_name.strip().casefold(), p.name.strip().casefold()}}
        if len(matches) == 1:
            return next(iter(matches.values()))
        if len(matches) > 1:
            choices = [self.labels[uid] for uid in matches]
            if len({label.strip().casefold() for label in choices}) < len(choices):
                return "這輪有重複的完整標記，未記下。請在 about 填寫能唯一辨識的名字，或請本人單獨發言。"
            return f"這輪有多位符合的人，未記下。請在 about 填寫完整標記：{'、'.join(choices)}。"

        # Replayed history may contain obsolete short tags, even on a single-speaker turn.
        mistyped_tag = len(wanted) == 8 and len(re.findall(r"[0-9a-f]", wanted)) == 7
        if "#" in wanted or "＃" in wanted or mistyped_tag or re.fullmatch(r"[0-9a-f]{4,}", wanted):
            return f"這輪找不到這個標記，未記下。請在 about 填寫本輪的名字或完整標記：{'、'.join(self.labels.values())}。"
        return self.people[0]

    async def __call__(self, name: str, args: dict) -> str:
        if name == "search_memory":
            query = str(args.get("query", "")).strip()
            if not query:
                return "（請提供要查詢的內容）"
            return format_hits(self.ctx.search_memory(self.persona, query, self.people[0].effective_name))
        if name == "remember":
            content = str(args.get("content", "")).strip()[:500]
            if not content:
                return "（沒有內容可以記）"
            person = self._about(args.get("about"))
            if isinstance(person, str):
                self._needs_followup = True
                return person
            buffered = [note for note, _ in self.notes]
            if known_in := await self.ctx.already_known(self.persona, person, content, buffered):
                return f"不用再記：這件事已經在{known_in}裡了。"
            self.notes.append((content, person))
            return "已記下，之後整理記憶時會納入。"
        return f"（未知的工具：{name}）"


class ChatContextManager:
    """Holds shared database, API, and cache references across multiple Cogs."""

    def __init__(self, db_path: str | None = None, traces: TraceRecorder | None = None):
        self.db = PersonaDatabase(db_path or cfg("database", "path", DB_DEFAULT_PATH))
        # Per-turn debug traces for the dashboard. Entry points that run the web UI pass the recorder it reads.
        self.traces = traces if traces is not None else TraceRecorder(limit=int(cfg("webui", "trace_limit", 200)))
        self.llm_api = LLMAPI()
        try:
            self.jev_api: JevAPI | None = JevAPI()
        except Exception as e:
            print(f"[Jev] disabled: {e!r}")
            self.jev_api = None
        self.retriever = MemoryRetriever(
            self.db,
            rrf_k=int(mem_cfg("rrf_k", 60)),
            transcript_limit=int(mem_cfg("search_transcript_limit", 400)),
        )

        # Shared caches (mutating these in one Cog updates them everywhere)
        self.persona_cache: dict[int, Persona] = {}
        self.selection_cache: dict[int, int] = {}
        self.discord_user_cache: dict[int, UserDict] = {}

        self.llm_api.usage_hook = self._record_usage
        self._quota_alerts: list[str] = []
        self._quota_alerted: set[tuple[str, str, int]] = set()

        self._volatile_warned: set[int] = set()
        self._hydrated: set[int] = set()
        self._dream_locks: dict[int, asyncio.Lock] = {}
        self._dream_failed_at: dict[int, int] = {}  # persona_uid -> time_ns of last failed dream (retry backoff)
        self._background: set[asyncio.Task] = set()

    @property
    def ban_list(self) -> list[int]:
        return cfg("auth", "ban_list", [])

    async def clear_cache(self):
        """Clear the persona and selection caches."""
        pc, sc, nc = len(self.persona_cache), len(self.selection_cache), len(self.discord_user_cache)
        self.persona_cache.clear()
        self.selection_cache.clear()
        self.discord_user_cache.clear()
        return f"Cleared caches: {pc} personas, {sc} selections, {nc} user names."

    async def refresh_models(self):
        """Refresh the available models in the LLM API."""
        await self.llm_api.get_available_models(force_refresh=True)  # Refresh the model list in the LLM API

    async def cleanup(self):
        tasks = list(self._background)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await self.llm_api.cleanup()
        finally:
            if self.jev_api:
                await self.jev_api.cleanup()

    async def autocomplete_persona_id(self, user_id: int, user_role_ids: set[int], current: str) -> list[Persona]:
        """Personas the user may see, filtered by id / name. Always from the DB, which applies permissions."""
        personas = self.db.list_personas(user_id, user_role_ids)
        current = current.lower()
        return [p for p in personas if current in str(p.uid) or current in p.persona_name.lower()]

    def spawn(self, coro: Coroutine) -> asyncio.Task:
        """Run a background task, keep a reference, and log (not swallow) its exception."""
        task = asyncio.create_task(coro)
        self._background.add(task)

        def _done(t: asyncio.Task) -> None:
            self._background.discard(t)
            if not t.cancelled() and t.exception() is not None:
                logger.error("Background task failed", exc_info=t.exception())

        task.add_done_callback(_done)
        return task

    # ------------------------------------------------------------------ usage counters

    @staticmethod
    def usage_day() -> str:
        """Today's date in the timezone the provider's daily quota resets in ([usage] tz_offset_hours)."""
        tz = timezone(timedelta(hours=float(cfg("usage", "tz_offset_hours", 8))))
        return datetime.now(tz).strftime("%Y-%m-%d")

    def _record_usage(self, model: str, kind: str, numbers: dict[str, float], error: bool) -> None:
        day = self.usage_day()
        self.db.record_llm_usage(
            day, model, kind,
            prompt_tokens=int(numbers["prompt_tokens"]), completion_tokens=int(numbers["completion_tokens"]),
            cached_tokens=int(numbers["cached_tokens"]), cost=float(numbers["cost"]), error=error,
        )
        limit = (cfg("usage", "daily_limits", {}) or {}).get(model)
        if not limit:
            return
        used = self.db.llm_requests_for(day, model)
        for threshold in (90, 100):
            key = (day, model, threshold)
            if used * 100 >= threshold * limit and key not in self._quota_alerted:
                self._quota_alerted.add(key)
                self._quota_alerts.append(f"⚠️ {model} 今日已用 {used}/{limit} request（{threshold}%）")

    def pop_quota_alerts(self) -> list[str]:
        alerts, self._quota_alerts = self._quota_alerts, []
        return alerts

    def usage_brief(self, model: str | None = None) -> str:
        """One line for the per-turn debug message, e.g. "今日 gemini: 37/200 request"."""
        model = model or self.llm_api.main_model
        used = self.db.llm_requests_for(self.usage_day(), model)
        limit = (cfg("usage", "daily_limits", {}) or {}).get(model)
        return f"今日 {model}: {used}{f'/{limit}' if limit else ''} request"

    def usage_report(self, day: str | None = None) -> str:
        day = day or self.usage_day()
        rows = self.db.list_llm_usage(day)
        if not rows:
            return f"📊 {day}：還沒有任何 request。"
        limits = cfg("usage", "daily_limits", {}) or {}
        lines = [f"📊 {day} 用量（UTC{float(cfg('usage', 'tz_offset_hours', 8)):+g}）"]
        for model in dict.fromkeys(r.model for r in rows):
            mine = [r for r in rows if r.model == model]
            total = sum(r.requests for r in mine)
            limit = limits.get(model)
            head = f"{total}/{limit} request（{total * 100 // limit}%）" if limit else f"{total} request"
            kinds = "・".join(f"{r.kind} {r.requests}" for r in mine)
            errors = sum(r.errors for r in mine)
            prompt, cached = sum(r.prompt_tokens for r in mine), sum(r.cached_tokens for r in mine)
            completion, cost = sum(r.completion_tokens for r in mine), sum(r.cost for r in mine)
            lines.extend((f"**{model}**：{head}", f"  {kinds}{f'・失敗 {errors}' if errors else ''}"))
            if prompt or completion:
                hit = f"，快取命中 {cached:,}（{cached * 100 // prompt}%）" if prompt else ""
                lines.append(f"  token：輸入 {prompt:,}{hit}・輸出 {completion:,}{f'・cost {cost:.4f}' if cost else ''}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ names / sessions

    def user_name(self, user_uid: int, hint: str | None = None) -> str:
        cached = self.discord_user_cache.get(user_uid)
        if cached:
            return cached.effective_name
        user = self.db.get_discord_user(user_uid)
        if user and user.preferred_name:
            return user.preferred_name
        return hint or f"User{user_uid % 10000}"

    def ensure_session(self, persona_uid: int) -> int:
        """Rehydrate the persona's session memory from the DB the first time it is used after a restart."""
        if persona_uid in self._hydrated:
            return 0
        self._hydrated.add(persona_uid)
        limit = int(cfg("llm_model", "detail_memory_range", 14))
        rows = self.db.list_recent_chat_interactions(persona_uid, limit, self.db.get_session_reset(persona_uid))
        loaded = self.llm_api.hydrate(persona_uid, rows) if rows else 0
        if loaded:
            print(f"Rehydrated {loaded} turns of session memory for persona #{persona_uid}")
        return loaded

    def bonk_preview(self, persona_uid: int) -> dict[str, Any]:
        """Inspect what a hard /bonk would remove (read-only): unconsolidated turns, pending notes, affected users."""
        turns = self.db.list_unconsolidated_interactions(persona_uid)
        notes = self.db.list_memory_notes(persona_uid, status=NOTE_PENDING)
        hint_names = {t.user_uid: t.user_display_name for t in turns if t.user_display_name}
        user_uids = list(dict.fromkeys([*(uid for t in turns for uid in t.speaker_uids),
                                        *(n.user_uid for n in notes if n.user_uid)]))
        users = [self.user_name(uid, hint_names.get(uid)) for uid in user_uids]
        return {"turns": len(turns), "notes": len(notes), "users": users}

    def bonk(self, persona_uid: int, *, purge_unconsolidated: bool = True) -> BonkResult:
        """Erase session memory (and optionally unconsolidated turns + pending notes); watermark survives restarts."""
        self.llm_api.reset_memory(persona_uid)
        reset_at = time_ns()
        if purge_unconsolidated:
            turns_deleted, notes_deleted = self.db.bonk_persona(persona_uid, reset_at)
        else:
            self.db.set_session_reset(persona_uid, reset_at)
            turns_deleted, notes_deleted = 0, 0
        self._hydrated.add(persona_uid)
        return BonkResult(turns_deleted=turns_deleted, notes_deleted=notes_deleted)

    def goback(self, persona_uid: int) -> GobackResult | None:
        """Revert the last turn in memory and atomically delete its transcript row and pending notes."""
        self.ensure_session(persona_uid)
        removed = self.llm_api.revert_last_interaction(persona_uid)
        if not removed:
            return None
        _deleted, notes_deleted, was_consolidated = self.db.revert_chat_interaction(removed.msg_uid)
        return GobackResult(
            interaction=removed,
            notes_deleted=notes_deleted,
            was_consolidated=was_consolidated,
            dreaming_in_progress=self.is_dreaming(persona_uid),
        )

    def forget_user(self, persona_uid: int, user_uid: int) -> tuple[bool, int]:
        return self.db.forget_user(persona_uid, user_uid)

    # ------------------------------------------------------------------ read path

    def _page_user_names(self, pages: list[MemoryPage]) -> dict[int, str]:
        return {p.user_uid: self.user_name(p.user_uid) for p in pages if p.user_uid is not None}

    def search_memory(
        self, persona: Persona, query: str, speaker_name: str | None = None, top_k: int | None = None
    ) -> list[SearchHit]:
        pages = self.db.list_memory_pages(persona.uid)
        docs = self.retriever.corpus(
            persona.uid,
            persona.persona_name,
            exclude_msg_uids=self.llm_api.session_msg_uids(persona.uid),
            user_names=self._page_user_names(pages),
            news_feeds=feeds_for_persona(persona.uid),
        )
        topic = None
        if mem_cfg("use_jev_topic", False):  # experimental: topic of the latest analyzed turn
            topic = next((ci.jev_topic for ci in reversed(self.llm_api.inspect_memory(persona.uid)) if ci.jev_topic),
                         None)
        k = top_k or int(cfg("llm_model", "retrieval_memory_range", 3))
        return self.retriever.search(docs, query, speaker_name=speaker_name, topic=topic, top_k=k,
                                     extra_names=[persona.persona_name])

    @staticmethod
    def _search_hint() -> str:
        return "…（更多內容可用 search_memory 查詢）" if mem_cfg("agent_tools", True) else "…"

    def memory_index(self, persona: Persona) -> str:
        """Speaker-independent part of the injected layer (system prompt, cacheable): everyone the persona knows
        (first line of each page, never cut), the shared page's rules and newest events, and the memory rules.
        Changes only when pages change (dreaming, WebUI edits)."""
        index = build_memory_index(self.db.list_memory_pages(persona.uid), int(mem_cfg("inject_index_chars", 800)),
                                   self._search_hint())
        out = f"<記憶索引>\n{index}\n</記憶索引>" if index else ""
        if mem_cfg("agent_tools", True):
            rules = cfg("prompt_template", "memory_rules", "") or DEFAULT_MEMORY_RULES
            out = f"{out}\n{rules}" if out else rules
        return out

    def speaker_memory(self, persona: Persona, user_dict: UserDict, participants: Sequence[UserDict] = ()) -> str:
        """The current speakers' pages (depth 0: differs per speaker in a shared channel). Several speakers of a
        mailbox batch share the `inject_user_chars` budget."""
        people = list(participants) or [user_dict]
        labels = speaker_labels({p.uid: p.effective_name for p in people}, persona_uid=persona.uid)
        budget = int(mem_cfg("inject_user_chars", 1500)) // len(people)
        blocks = [render_speaker_memory(self.db.get_memory_page(persona.uid, user_subject(p.uid)), labels[p.uid],
                                        budget, self._search_hint()) for p in people]
        return "\n".join(block for block in blocks if block)

    async def already_known(
        self, persona: Persona, user_dict: UserDict, note: str, buffered: Sequence[str] = ()
    ) -> str | None:
        """Where a new `remember` note is already known, or None if it adds something.

        The speaker's /setname self-introduction is in every request's depth 0, so the model kept noting it again on
        every turn. Compared against: that self-introduction, notes already taken this turn, the persona's pending
        notes, and the entries of the speaker's page and the shared page. [memory] note_dedupe_threshold = 0 turns
        this off.

        Two-stage when local Jev is available ([memory] use_jev = true):
          1. Cheap lexical overlap (without keyword lists) picks overlapping candidates (0 ms for unrelated news).
          2. Jev scores novelty & status-change so plan->completed updates and negations pass without growing
             CHANGE_MARKERS. On Jev failure/timeout, fails open (keeps the note).
        When Jev is disabled/unavailable, falls back to note_coverage(..., check_change_markers=True).
        """
        threshold = float(mem_cfg("note_dedupe_threshold", 0.7))
        if threshold <= 0:
            return None
        sources: list[tuple[str, str]] = []
        if user_dict.descr:
            sources.append(("自我介紹（每輪都會附上）", user_dict.descr))
        sources += [("這輪已經記下的筆記", n) for n in buffered]
        sources += [("待整理的筆記", n.content) for n in self.db.list_memory_notes(persona.uid, status=NOTE_PENDING)]
        for subject, label in ((user_subject(user_dict.uid), f"{user_dict.effective_name}的記憶頁"),
                               (SHARED_SUBJECT, "共用記憶頁")):
            page = self.db.get_memory_page(persona.uid, subject)
            if page:
                sources += [(label, entry) for entry in split_page_entries(strip_markers(page.content))]
        names = (user_dict.effective_name, persona.persona_name)
        use_jev = self.jev_api is not None and bool(mem_cfg("use_jev", True))
        # Every compared pair goes to dedupe_log ([memory] dedupe_log), so the thresholds can be evaluated on real
        # notes later (scripts/eval_dedupe.py). Written after the decision; a logging failure never changes it.
        logged: list[tuple[str, str, str, dict[str, Any]]] = []
        try:
            if not use_jev:
                return self._lexical_known(note, sources, names, threshold, logged)
            return await self._jev_known(note, sources, names, threshold, user_dict.effective_name, logged)
        finally:
            self._write_dedupe_log(persona, user_dict, note, logged)

    @staticmethod
    def _lexical_known(
        note: str, sources: list[tuple[str, str]], names: tuple[str, str], threshold: float,
        logged: list[tuple[str, str, str, dict[str, Any]]],
    ) -> str | None:
        """Offline fallback: word coverage plus the frozen CHANGE_MARKERS decide alone."""
        best: tuple[float, str, str] | None = None
        for label, text in sources:
            cov = note_coverage(note, text, names)
            if cov >= threshold:
                logged.append((label, text, STAGE_LEXICAL, {"coverage": cov, "blocked": True,
                                                            "coverage_threshold": threshold}))
                return label
            if cov > 0 and (best is None or cov > best[0]):
                best = (cov, label, text)
        if best is not None:
            logged.append((best[1], best[2], STAGE_BELOW, {"coverage": best[0], "blocked": False,
                                                          "coverage_threshold": threshold}))
        return None

    async def _jev_known(
        self, note: str, sources: list[tuple[str, str]], names: tuple[str, str], threshold: float, subject: str,
        logged: list[tuple[str, str, str, dict[str, Any]]],
    ) -> str | None:
        """Two-stage: lexical overlap picks candidates, Jev judges novelty and status change (fails open)."""
        note_norm = normalize(note).strip()
        candidates: list[tuple[float, str, str]] = []
        best_below: tuple[float, str, str] | None = None
        for label, text in sources:
            if note_norm and note_norm == normalize(text).strip():
                logged.append((label, text, STAGE_EXACT, {"coverage": 1.0, "blocked": True}))
                return label  # identical text: no need to call Jev
            cov = note_coverage(note, text, names, check_change_markers=False)
            if cov >= threshold:
                candidates.append((cov, label, text))
            elif cov > 0 and (best_below is None or cov > best_below[0]):
                best_below = (cov, label, text)
        max_new = float(mem_cfg("jev_dedupe_max_new", 0.30))
        max_change = float(mem_cfg("jev_dedupe_max_change", 0.11))
        limits = {"coverage_threshold": threshold, "max_new": max_new, "max_change": max_change}
        if best_below is not None:  # the closest pair stage 1 let through without Jev: shows paraphrases it misses
            logged.append((best_below[1], best_below[2], STAGE_BELOW,
                           {"coverage": best_below[0], "blocked": False, **limits}))

        candidates.sort(key=lambda item: -item[0])
        assert self.jev_api is not None or not candidates
        for cov, label, text in candidates[:2]:
            assert self.jev_api is not None
            scores = await self.jev_api.check_note_duplicate(text, note, subject)
            self.db.record_llm_usage(self.usage_day(), self.jev_api.jev_model or "jev", "jev", error=scores is None)
            blocked = jev_says_duplicate(scores, max_new, max_change)
            logged.append((label, text, STAGE_JEV if scores is not None else STAGE_JEV_ERROR,
                           {"coverage": cov, "blocked": blocked, **(scores or {}), **limits}))
            if blocked:
                return label
        return None

    def _write_dedupe_log(
        self, persona: Persona, user_dict: UserDict, note: str, logged: list[tuple[str, str, str, dict[str, Any]]]
    ) -> None:
        if not logged or not mem_cfg("dedupe_log", True):
            return
        try:
            for label, text, stage, values in logged:
                self.db.record_dedupe(persona.uid, user_dict.uid, user_dict.effective_name, note, label, text,
                                      stage, **values)
        except Exception:
            logger.exception("dedupe_log write failed (the dedupe decision is unaffected)")

    def build_memory_context(self, persona: Persona, user_dict: UserDict) -> str:
        """Everything memory-related that one request sees (for debugging / tests)."""
        return "\n".join(part for part in (self.memory_index(persona), self.speaker_memory(persona, user_dict)) if part)

    def build_prompt_layout(self, persona: Persona, user_dict: UserDict, retrieved: str = "", *,
                            trace: TurnTrace | None = None, participants: Sequence[UserDict] = ()) -> PromptLayout:
        if persona.uid not in self._volatile_warned and (volatile := volatile_placeholders(persona.content)):
            self._volatile_warned.add(persona.uid)
            print(f"[prompt] persona #{persona.uid} card uses {volatile} in the system prompt: the prefix changes "
                  f"per request/speaker, so provider prefix caching cannot hit. Prefer [prompt_preset] depth0 / {{{{date}}}}.")
        memory_index = self.memory_index(persona)
        speaker_memory = self.speaker_memory(persona, user_dict, participants)
        layout = build_layout(
            persona, user_dict, memory_index=memory_index, speaker_memory=speaker_memory, retrieved=retrieved,
            participants=participants,
        )
        if trace:
            self.traces.set_prompt(trace, layout, memory_index=memory_index, speaker_memory=speaker_memory,
                                   retrieved=retrieved)
        return layout

    def _previous_user_prompt(self, persona_uid: int) -> str:
        mem = self.llm_api.inspect_memory(persona_uid)
        return mem[-1].user_prompt if mem else ""

    # ------------------------------------------------------------------ chat turn

    async def chat(
        self,
        persona: Persona,
        user_dict: UserDict,
        content: str,
        *,
        image_b64: str | None = None,
        image_mime: str = "image/jpeg",
        stored_prompt: str | None = None,
        participants: Sequence[UserDict] = (),
        proactive: bool = False,
        deliver: Deliver | None = None,
    ) -> TrimedResponse:
        """Persist immediately by default. A delivery hook may commit synchronously on the first
        posted chunk. A normal return also confirms delivery, even if the hook never called commit.

        `participants`: every speaker of a mailbox batch in order (the first is `user_dict`); with several,
        `content` is already "A said …\nB said …". `proactive`: the persona starts the conversation with
        `user_dict` (helper_func/proactive.py): `content` is the instruction, `stored_prompt` the synthetic line
        kept in history, and a SKIP answer returns `skipped` with nothing stored. Every turn, failed ones included,
        leaves a trace in `self.traces` for the dashboard.
        """
        msg_uid = time_ns()
        trace = self.traces.start(
            str(msg_uid), persona_uid=persona.uid, persona_name=persona.persona_name,
            user_uid=user_dict.uid, user_name=user_dict.effective_name, message=content,
        )
        try:
            response = await self._chat(persona, user_dict, content, image_b64=image_b64, image_mime=image_mime,
                                        stored_prompt=stored_prompt, msg_uid=msg_uid, trace=trace,
                                        participants=participants, proactive=proactive, deliver=deliver)
            status, reply, error = outcome(response, trace)
        except BaseException as e:  # incl. cancellation: the trace must not stay "running" forever
            self.traces.finish(trace, "error", error=f"{type(e).__name__}: {e}")
            raise
        self.traces.finish(trace, status, reply=reply, error=error)
        return response

    async def _chat(
        self,
        persona: Persona,
        user_dict: UserDict,
        content: str,
        *,
        image_b64: str | None,
        image_mime: str,
        stored_prompt: str | None,
        msg_uid: int,
        trace: TurnTrace,
        deliver: Deliver | None,
        participants: Sequence[UserDict] = (),
        proactive: bool = False,
    ) -> TrimedResponse:
        self.ensure_session(persona.uid)
        people = list(participants) or [user_dict]
        agent_tools = bool(mem_cfg("agent_tools", True))
        tool_session = _ToolSession(self, persona, people) if agent_tools else None
        retrieved = ""
        if not agent_tools:
            # fallback when the model/endpoint has no tool calling: put top-k search results into depth 0
            query = " ".join(filter(None, [content, self._previous_user_prompt(persona.uid)]))
            hits = self.search_memory(persona, query, user_dict.effective_name)
            if hits:
                retrieved = f"<可能相關的記憶>\n{format_hits(hits)}\n</可能相關的記憶>"
        layout = self.build_prompt_layout(persona, user_dict, retrieved, trace=trace, participants=people)

        response = await self.llm_api.persona_chat_oneshot(
            content,
            persona,
            user_dict,
            encoded_image=image_b64,
            image_mime=image_mime,
            system_prompt=layout.system,
            depth0=layout.depth0,
            tools=MEMORY_TOOLS if agent_tools else None,
            tool_executor=tool_session,
            stored_prompt=stored_prompt,
            msg_uid=msg_uid,
            trace=trace,
            inline_tools=INLINE_TOOLS if mem_cfg("remember_inline", True) else frozenset(),
            participant_uids=[p.uid for p in people] if len(people) > 1 else None,
            proactive=proactive,
            commit_session=False,
        )
        ci = response.interaction
        if response._code != 200 or ci is None:
            return response

        committed = False

        def commit() -> None:
            nonlocal committed
            if committed:
                return
            committed = True
            self.llm_api.commit_interaction(persona.uid, ci)
            if not self.db.save_chat_interaction(ci):
                print(f"Failed to save chat interaction {ci.msg_uid}")
            for note, person in tool_session.notes if tool_session else []:
                self.db.create_memory_note(persona.uid, person.uid, note, source_msg_uid=ci.msg_uid)
            if not proactive:  # counts turns the user started
                for person in people:
                    self.db.increment_interaction_count(persona.uid, person.uid)

        if deliver is not None:
            await deliver(response, commit)
        commit()
        return response

    async def analyze_turn(self, persona: Persona, user_dict: UserDict, ci: ChatInteraction) -> dict | None:
        """Jev scores for one turn, stored as hints on the transcript. Never raises."""
        if self.jev_api is None or not mem_cfg("use_jev", True):
            return None
        result = await self.jev_api.analyze_turn(ci.user_prompt, ci.main_content, persona.persona_name,
                                                 user_dict.effective_name)
        self.db.record_llm_usage(self.usage_day(), self.jev_api.jev_model or "jev", "jev", error=result is None)
        if result:
            ci.jev_intent, ci.jev_topic = result["intent"], result["topic"]
            ci.jev_memorable, ci.jev_impact = result["memorable"], result["decision_impact"]
            self.db.update_chat_interaction(
                ci.msg_uid, jev_intent=ci.jev_intent, jev_topic=ci.jev_topic,
                jev_memorable=ci.jev_memorable, jev_impact=ci.jev_impact,
            )
        return result

    # ------------------------------------------------------------------ write path: dreaming

    def should_dream(self, persona_uid: int) -> bool:
        if not mem_cfg("auto_dream", True):
            return False
        if self.is_dreaming(persona_uid) or self._in_backoff(persona_uid):
            return False
        threshold = int(cfg("llm_model", "summary_memory_range", 14))
        return self.db.count_unconsolidated_interactions(persona_uid) >= threshold

    def dream_status(self, persona_uid: int) -> dict[str, Any]:
        """Where a persona's consolidation stands (the dashboard's memory page)."""
        return {
            "unconsolidated": self.db.count_unconsolidated_interactions(persona_uid),
            "threshold": int(cfg("llm_model", "summary_memory_range", 14)),
            "auto_dream": bool(mem_cfg("auto_dream", True)),
            "dreaming": self.is_dreaming(persona_uid),
            "backoff": self._in_backoff(persona_uid),
            "should_dream": self.should_dream(persona_uid),
        }

    def is_dreaming(self, persona_uid: int) -> bool:
        lock = self._dream_locks.get(persona_uid)
        return bool(lock and lock.locked())

    def _in_backoff(self, persona_uid: int) -> bool:
        failed_at = self._dream_failed_at.get(persona_uid)
        retry_ns = float(mem_cfg("dream_retry_minutes", 30)) * 60 * 1e9
        return failed_at is not None and time_ns() - failed_at < retry_ns

    def idle_dream_candidates(self) -> list[int]:
        """Personas with unconsolidated turns or pending notes and no chat for `dream_idle_minutes`."""
        idle_ns = int(float(mem_cfg("dream_idle_minutes", 30)) * 60 * 1e9)
        now = time_ns()
        recent = set()
        candidates = []
        for persona_uid, _count, newest in self.db.unconsolidated_activity():
            if now - newest >= idle_ns:
                candidates.append(persona_uid)
            else:
                recent.add(persona_uid)
        for persona_uid in self.db.personas_with_pending_notes():
            if persona_uid not in recent and persona_uid not in candidates:
                candidates.append(persona_uid)
        return [uid for uid in candidates if not self.is_dreaming(uid) and not self._in_backoff(uid)]

    async def dream(self, persona: Persona, *, mode: str | None = None) -> DreamResult:
        """One consolidation pass for a persona. Single writer per persona; writes nothing on failure."""
        lock = self._dream_locks.setdefault(persona.uid, asyncio.Lock())
        if lock.locked():
            return DreamResult(ok=False, message="這個角色正在整理記憶中，請稍後再試。")
        async with lock:
            result = await self._dream_locked(persona, mode=mode)
        if result.ok:
            self._dream_failed_at.pop(persona.uid, None)
        else:
            self._dream_failed_at[persona.uid] = time_ns()
        return result

    async def _dream_locked(self, persona: Persona, *, mode: str | None = None) -> DreamResult:
        pid = persona.uid
        turns = self.db.list_unconsolidated_interactions(pid, limit=int(mem_cfg("dream_batch_turns", 40)))
        notes = self.db.list_memory_notes(pid, status=NOTE_PENDING, limit=int(mem_cfg("dream_batch_notes", 10)))
        if not turns and not notes:
            return DreamResult(ok=True, message="沒有需要整理的內容。")
        return await self._consolidate(persona, turns, notes, kind="dream", mode=mode)

    def dream_route(self, provider: str | None = None, model: str | None = None) -> tuple[str, str]:
        """(provider, model) for dreaming. The arguments override the config (backfill's --provider / --model).

        The model follows the provider ([api_token.<provider>] model); `model` picks another one on that provider.
        Without [memory] provider_dream, dreaming uses whatever chat uses, /selectmodel included.
        The model is "" if the provider has none. Callers must fail then, not fall back: the chat provider
        may bill differently.
        """
        provider = provider or mem_cfg("provider_dream", "")
        if not provider:
            return self.llm_api.main_provider, model or self.llm_api.main_model
        return provider, model or provider_model(provider)

    async def backfill_batch(
        self, persona: Persona, turns: list[ChatInteraction], route: tuple[str, str] | None = None
    ) -> DreamResult:
        """Consolidate one batch of never-dreamed history into pages (backfill_memory_pages.py).
        Shares the persona's dream lock; page writes are additionally version-checked across processes."""
        lock = self._dream_locks.setdefault(persona.uid, asyncio.Lock())
        async with lock:
            return await self._consolidate(persona, turns, [], kind="backfill", route=route)

    def _cap_shared_page(self, pid: int, page_writes: list[tuple[str, str]], versions: dict[str, int]) -> int:
        """Keep only the newest `[memory] shared_events_per_user` events per person on a shared page this pass
        writes; the rest are appended to the searchable archive page in the same commit. Pure code: the dream
        model never decides what is forgotten. Returns how many events were archived."""
        per_user = int(mem_cfg("shared_events_per_user", 5))
        for i, (subject, content) in enumerate(page_writes):
            if subject != SHARED_SUBJECT or not content.strip():
                continue
            kept, removed = cap_shared_events(content, per_user)
            if not removed:
                return 0
            page_writes[i] = (subject, kept)
            archive = self.db.get_memory_page(pid, SHARED_ARCHIVE_SUBJECT)
            versions[SHARED_ARCHIVE_SUBJECT] = archive.version if archive else 0
            page_writes.append((SHARED_ARCHIVE_SUBJECT, append_to_archive(archive.content if archive else None,
                                                                          removed)))
            return len(removed)
        return 0

    async def _consolidate(
        self, persona: Persona, turns: list[ChatInteraction], notes: list, *, kind: str,
        route: tuple[str, str] | None = None,
        mode: str | None = None,
    ) -> DreamResult:
        """One dreaming pass over `turns` + `notes`: update pages (incremental ops or full rewrite), rule on notes,
        mark turns consolidated."""
        pid = persona.uid
        provider, model = route or self.dream_route()
        if not model:
            return DreamResult(ok=False, message=f"整理失敗（未寫入任何資料）：[api_token.{provider}] is missing or has no model")

        # Which pages may be updated: every page we show the model in full, so it never overwrites unseen text.
        user_uids = list(dict.fromkeys([*(uid for t in turns for uid in t.speaker_uids),
                                        *(n.user_uid for n in notes if n.user_uid)]))
        if any(n.user_uid is None for n in notes):
            # notes without an owner (legacy /memo summaries) may concern anyone this persona knows
            user_uids = list(dict.fromkeys([*user_uids, *self.db.list_users_for_persona(pid)]))
        shared_page = self.db.get_memory_page(pid, SHARED_SUBJECT)
        # Local aliases (P1, P2, ...) instead of Discord ids: everyone shown, plus the people in the shared page's
        # event markers (their pages are not shown, but the model must be able to read and keep the markers).
        aliases = Aliases.build([*user_uids, *page_marker_uids(shared_page.content if shared_page else "")])
        hint_names = {t.user_uid: t.user_display_name for t in turns if t.user_display_name}
        names = {uid: self.user_name(uid, hint_names.get(uid)) for uid in aliases.by_uid}
        subjects = [SHARED_SUBJECT, *(user_subject(uid) for uid in user_uids)]
        stored_subject = {aliases.subject(s): s for s in subjects}  # prompt subject -> stored subject
        pages: dict[str, tuple[str, str | None]] = {}
        versions: dict[str, int] = {}
        for subject in subjects:
            page = shared_page if subject == SHARED_SUBJECT else self.db.get_memory_page(pid, subject)
            label = "共用" if subject == SHARED_SUBJECT else names[int(subject.removeprefix("user:"))]
            pages[aliases.subject(subject)] = (label, page.content if page else None)
            versions[subject] = page.version if page else 0

        dream_mode = (mode or str(mem_cfg("dream_mode", "ops") or "ops")).strip().lower()
        page_chars = int(mem_cfg("page_chars", 1500))
        values = dream_system_values(persona=persona.persona_name, today=datetime.now(TWTZ).strftime("%Y-%m-%d (%a)"),
                                     page_chars=page_chars, sections=FIXED_DREAM_SECTIONS)
        use_hints = bool(mem_cfg("use_jev_hints", True))
        inputs = {
            "persona_name": persona.persona_name, "pages": pages, "notes": notes, "turns": turns,
            "user_names": names, "aliases": aliases,
            "jev_hint_memorable": float(mem_cfg("jev_hint_memorable", 0.55)) if use_hints else None,
            "jev_hint_impact": float(mem_cfg("jev_hint_impact", 1.70)) if use_hints else None,
        }
        if dream_mode == "ops":
            system = render_template(cfg("prompt_template", "dream_ops", "") or DEFAULT_DREAM_OPS_SYSTEM, **values)
            prompt = build_dream_ops_prompt(**inputs, page_chars=page_chars)
        else:
            system = render_template(cfg("prompt_template", "dream", "") or DEFAULT_DREAM_SYSTEM, **values)
            prompt = build_dream_prompt(**inputs)

        response = await self.llm_api.complete(
            system, prompt,
            model=model,
            provider=provider,
            max_tokens=int(mem_cfg("dream_max_tokens", 16000)),  # page updates + reasoning need headroom
            kind=kind,
        )
        if response._code != 200:
            return DreamResult(ok=False, message=f"整理失敗（未寫入任何資料）：{response.response_text[:300]}",
                               token_usage=response.token_usage)

        if dream_mode == "ops":
            plan = parse_dream_ops_output(
                response.response_text,
                pages={s: c for s, (_, c) in pages.items()},
                allowed_subjects=set(pages),
                note_uids={n.note_uid for n in notes},
                aliases=aliases,
                default_who=list(dict.fromkeys(uid for t in turns for uid in t.speaker_uids)),
            )
        else:
            plan = parse_dream_output(
                response.response_text,
                allowed_subjects=set(pages),
                note_uids={n.note_uid for n in notes},
                max_page_chars=page_chars * 2,
                aliases=aliases,
            )
        if plan is None:
            logger.warning("Unparseable dream output for persona %s:\n%s", pid, response.response_text[:2000])
            return DreamResult(ok=False, message="整理結果無法解析（未寫入任何資料）。", token_usage=response.token_usage)

        page_writes = [(stored_subject[subject], content) for subject, content in plan.pages]
        archived = self._cap_shared_page(pid, page_writes, versions)
        consolidated = [t.msg_uid for t in turns]
        try:
            self.db.commit_dream(pid, page_writes, plan.verdicts, consolidated, expected_versions=versions)
        except PageConflictError as e:
            return DreamResult(ok=False, conflict=True, token_usage=response.token_usage,
                               message=f"記憶頁在整理期間被其他程序更新（{e}），這批未寫入，可以重試。")
        self.llm_api.mark_memorized(pid, consolidated)
        return DreamResult(
            ok=True,
            message="整理完成。",
            pages_changed=[subject if subject == SHARED_SUBJECT else f"{stored_subject[subject]}（{pages[subject][0]}）"
                           for subject, _ in plan.pages] + ([f"{SHARED_ARCHIVE_SUBJECT}（+{archived} 件較早的事件）"]
                                                            if archived else []),
            notes_integrated=sum(1 for _, integrated, _ in plan.verdicts if integrated),
            notes_rejected=[(uid, reason) for uid, integrated, reason in plan.verdicts if not integrated],
            turns_consolidated=len(consolidated),
            token_usage=response.token_usage,
        )
