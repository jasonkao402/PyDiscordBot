"""Per-turn debug traces for the developer monitor page (webui): what one chat turn sent, called and got back.

Kept in memory only, since boot: a ring buffer of finished turns plus the turns still running. The chat path
(ChatContextManager.chat -> LLMAPI.llm_api_v6) fills a TurnTrace step by step; the dashboard reads the recorder and
is told about changes through `TraceRecorder.on_change`. Nothing here may ever break a chat turn.
"""
from __future__ import annotations

import difflib
import hashlib
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Callable

    from helper_func.prompt_preset import PromptLayout

logger = logging.getLogger(__name__)

TOOL_RESULT_CAP = 4000   # a search_memory result is a handful of hits; the Discord preview cuts it to 120 chars
TEXT_CAP = 20000         # depth0 / memory index / speaker memory / the user's message
DIFF_CAP = 8000
PREVIEW_CAP = 160        # header lines

Status = Literal["running", "ok", "rejected", "empty", "api_error", "timeout", "error"]
FailKind = Literal["api_error", "empty", "timeout", "error"]
PrefixState = Literal["baseline", "unchanged", "changed"]


def cap(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else f"{text[:limit]}…（截斷，共 {len(text)} 字）"


def first_line(text: str, limit: int = PREVIEW_CAP) -> str:
    for raw in (text or "").splitlines():
        if line := raw.strip():
            return line if len(line) <= limit else f"{line[:limit]}…"
    return ""


@dataclass
class RequestTrace:
    """One completion request of the turn: n = 1 is the first answer attempt, later ones follow tool calls."""

    n: int
    kind: str  # "chat" | "tool" (same labels as llm_usage)
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cost: float = 0.0
    latency_s: float = 0.0
    error: str = ""
    at: float = 0.0  # wall-clock time the response (or error) arrived

    @property
    def cache_hit(self) -> float | None:
        return self.cached_tokens / self.prompt_tokens if self.prompt_tokens and not self.error else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "n": self.n, "kind": self.kind, "provider": self.provider, "model": self.model,
            "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens, "cache_hit": self.cache_hit, "cost": self.cost,
            "latency_s": round(self.latency_s, 3), "error": self.error, "at": self.at,
        }


@dataclass
class ToolCallTrace:
    name: str
    args: dict
    result: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "args": self.args, "result": self.result}


@dataclass
class PromptTrace:
    """What the prompt layout looked like. The system prompt itself is only kept as size + hash (+ a diff when it
    changed): it should be byte-identical between turns of one persona, or the provider's prefix cache misses."""

    system_chars: int
    system_sha: str
    prefix_state: PrefixState
    system_diff: str
    depth0: str
    memory_index: str
    speaker_memory: str
    retrieved: str

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class TurnTrace:
    trace_id: str  # the turn's msg_uid as a string (JS numbers lose precision past 2^53)
    started_at: float
    persona_uid: int
    persona_name: str
    user_uid: str
    user_name: str
    message: str
    status: Status = "running"
    phase: str = "starting"
    finished_at: float | None = None
    reply_preview: str = ""
    error: str = ""
    fail_kind: FailKind | None = None  # set where the failure happens; finish() turns it into the status
    requests: list[RequestTrace] = field(default_factory=list)
    tool_calls: list[ToolCallTrace] = field(default_factory=list)
    prompt: PromptTrace | None = None
    _recorder: TraceRecorder | None = field(default=None, repr=False, compare=False)
    _t0: float = field(default=0.0, repr=False, compare=False)

    # -- called from the chat path (LLMAPI.llm_api_v6 / persona_chat_oneshot) --

    def set_phase(self, phase: str) -> None:
        self.phase = phase
        if self._recorder:
            self._recorder.emit_inflight()

    def add_request(self, kind: str, provider: str, model: str, numbers: dict[str, float] | None,
                    latency_s: float, *, error: str = "") -> None:
        numbers = numbers or {}
        self.requests.append(RequestTrace(
            n=len(self.requests) + 1, kind=kind, provider=provider, model=model,
            prompt_tokens=int(numbers.get("prompt_tokens", 0)),
            completion_tokens=int(numbers.get("completion_tokens", 0)),
            cached_tokens=int(numbers.get("cached_tokens", 0)),
            cost=float(numbers.get("cost", 0.0)),
            latency_s=latency_s, error=cap(error, 2000),
            at=self._recorder.clock() if self._recorder else time.time(),
        ))

    def add_tool_call(self, name: str, args: dict, result: str) -> None:
        self.tool_calls.append(ToolCallTrace(name=name, args=dict(args), result=cap(result, TOOL_RESULT_CAP)))

    def fail(self, kind: FailKind) -> None:
        self.fail_kind = kind

    # -- read by the dashboard --

    def elapsed_s(self, now: float | None = None) -> float:
        if self.finished_at is not None:
            return self.finished_at - self.started_at
        return (now if now is not None else time.time()) - self.started_at

    def header(self, now: float | None = None) -> dict[str, Any]:
        ok_requests = [r for r in self.requests if not r.error]
        prompt = sum(r.prompt_tokens for r in ok_requests)
        return {
            "trace_id": self.trace_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_s": round(self.elapsed_s(now), 3),
            "persona_uid": self.persona_uid,
            "persona_name": self.persona_name,
            "user_uid": self.user_uid,
            "user_name": self.user_name,
            "message": first_line(self.message),
            "reply": self.reply_preview,
            "status": self.status,
            "phase": self.phase,
            "error": first_line(self.error),
            "requests": len(self.requests),
            "tool_calls": len(self.tool_calls),
            "cache_hit": sum(r.cached_tokens for r in ok_requests) / prompt if prompt else None,
            "cost": sum(r.cost for r in self.requests),
            "prefix_state": self.prompt.prefix_state if self.prompt else None,
        }

    def detail(self) -> dict[str, Any]:
        return {
            **self.header(),
            "message_full": self.message,
            "error_full": self.error,
            "request_list": [r.to_dict() for r in self.requests],
            "tool_call_list": [t.to_dict() for t in self.tool_calls],
            "prompt": self.prompt.to_dict() if self.prompt else None,
        }


class TraceRecorder:
    """Ring buffer of finished turn traces + the turns in flight. Lives on the bot's event loop (not thread-safe).

    `on_change(kind, payload)` is called synchronously with ("inflight", [header, ...]) whenever a running turn
    starts / changes phase / ends, and with ("trace", header) when a turn finishes. Its exceptions are logged,
    never raised into the chat path.
    """

    def __init__(self, limit: int = 200, clock: Callable[[], float] = time.time) -> None:
        self.limit = max(1, int(limit))
        self.clock = clock
        self._done: deque[TurnTrace] = deque(maxlen=self.limit)
        self._running: dict[str, TurnTrace] = {}
        self._remote_done: deque[tuple[dict[str, Any], dict[str, Any]]] = deque(maxlen=self.limit)
        self._remote_inflight: list[dict[str, Any]] = []
        self._last_system: dict[int, tuple[str, str]] = {}  # persona_uid -> (sha256, system prompt) of the last turn
        self.on_change: Callable[[str, Any], None] = lambda _kind, _payload: None

    def start(self, trace_id: str, *, persona_uid: int, persona_name: str, user_uid: int | str, user_name: str,
              message: str) -> TurnTrace:
        trace = TurnTrace(
            trace_id=trace_id, started_at=self.clock(), persona_uid=persona_uid, persona_name=persona_name,
            user_uid=str(user_uid), user_name=user_name, message=cap(message, TEXT_CAP), _recorder=self,
        )
        self._running[trace_id] = trace
        self.emit_inflight()
        return trace

    def set_prompt(self, trace: TurnTrace, layout: PromptLayout, *, memory_index: str = "", speaker_memory: str = "",
                   retrieved: str = "") -> None:
        system = layout.system
        sha = hashlib.sha256(system.encode("utf-8")).hexdigest()
        previous = self._last_system.get(trace.persona_uid)
        diff = ""
        if previous is None:
            state: PrefixState = "baseline"
        elif previous[0] == sha:
            state = "unchanged"
        else:
            state = "changed"
            diff = "\n".join(difflib.unified_diff(previous[1].splitlines(), system.splitlines(),
                                                  "previous turn", "this turn", n=1, lineterm=""))
        self._last_system[trace.persona_uid] = (sha, system)
        trace.prompt = PromptTrace(
            system_chars=len(system), system_sha=sha[:12], prefix_state=state, system_diff=cap(diff, DIFF_CAP),
            depth0=cap(layout.depth0, TEXT_CAP), memory_index=cap(memory_index, TEXT_CAP),
            speaker_memory=cap(speaker_memory, TEXT_CAP), retrieved=cap(retrieved, TEXT_CAP),
        )

    def finish(self, trace: TurnTrace, status: Status, *, reply: str = "", error: str = "") -> None:
        if trace.finished_at is not None:
            return
        trace.status, trace.phase = status, "done"
        trace.finished_at = self.clock()
        trace.reply_preview = first_line(reply)
        trace.error = cap(error, 4000)
        self._running.pop(trace.trace_id, None)
        self._done.append(trace)
        self._emit("trace", trace.header())
        self.emit_inflight()

    # -- remote ingestion (separate bot process -> WebUI /internal/trace) --

    def ingest_inflight(self, items: list[dict[str, Any]]) -> None:
        self._remote_inflight = list(items)
        self._emit("inflight", self.in_flight())

    def ingest_trace(self, header: dict[str, Any], detail: dict[str, Any]) -> None:
        tid = str(header.get("trace_id") or detail.get("trace_id") or "")
        if tid:
            self._remote_done = deque(
                (entry for entry in self._remote_done if entry[0].get("trace_id") != tid),
                maxlen=self.limit,
            )
        self._remote_done.append((dict(header), dict(detail)))
        self._emit("trace", header)

    # -- reads --

    def in_flight(self) -> list[dict[str, Any]]:
        now = self.clock()
        return [*(t.header(now) for t in self._running.values()), *self._remote_inflight]

    def headers(self) -> list[dict[str, Any]]:
        """Finished turns, newest first."""
        local = [t.header() for t in reversed(self._done)]
        if not self._remote_done:
            return local
        remote = [header for header, _ in reversed(self._remote_done)]
        if not local:
            return remote
        return sorted([*local, *remote], key=lambda h: float(h.get("started_at") or 0), reverse=True)[: self.limit]

    def get(self, trace_id: str) -> TurnTrace | None:
        if trace_id in self._running:
            return self._running[trace_id]
        return next((t for t in self._done if t.trace_id == trace_id), None)

    def get_detail(self, trace_id: str) -> dict[str, Any] | None:
        if (local := self.get(trace_id)) is not None:
            return local.detail()
        return next((detail for header, detail in self._remote_done if header.get("trace_id") == trace_id), None)

    def chat_cache_hit(self, window_s: float = 3600) -> float | None:
        """Cached / prompt tokens over the successful chat-path requests of the last `window_s` seconds."""
        since = self.clock() - window_s
        prompt = 0
        cached = 0
        for t in (*self._done, *self._running.values()):
            for r in t.requests:
                if r.at >= since and not r.error:
                    prompt += r.prompt_tokens
                    cached += r.cached_tokens
        for _, detail in self._remote_done:
            for r in detail.get("request_list") or ():
                if float(r.get("at") or 0) >= since and not r.get("error"):
                    prompt += int(r.get("prompt_tokens") or 0)
                    cached += int(r.get("cached_tokens") or 0)
        return cached / prompt if prompt else None

    # -- change notifications --

    def emit_inflight(self) -> None:
        self._emit("inflight", self.in_flight())

    def _emit(self, kind: str, payload: Any) -> None:
        try:
            self.on_change(kind, payload)
        except Exception:
            logger.exception("[trace] on_change failed")


def outcome(response: Any, trace: TurnTrace) -> tuple[Status, str, str]:
    """(status, reply, error) of a finished chat turn, from its TrimedResponse and the failure the trace saw."""
    if getattr(response, "rejected", False):
        return "rejected", "", ""
    if getattr(response, "skipped", False):
        return "ok", response.response_text, ""
    if response._code == 200:
        return "ok", response.response_text, ""
    return trace.fail_kind or "error", "", response.response_text
