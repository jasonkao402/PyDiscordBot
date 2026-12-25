"""What the dashboard needs from the running bot, plus the live websocket fan-out."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from helper_func.milestone_db import MILESTONE_DB_PATH
from helper_func.moderation import ActionState
from helper_func.turn_trace import TraceRecorder

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import WebSocket

    from helper_func.moderation import PendingMessageManager
    from webui.store import MemoryBackend

# Host headers the dashboard answers to. There is no login, so it must stay unreachable from other machines and
# from other sites in the owner's browser (DNS rebinding); TrustedHostMiddleware enforces this list.
LOCAL_HOSTS: tuple[str, ...] = ("localhost", "127.0.0.1")


def allowed_hosts_for(bind_host: str) -> tuple[str, ...]:
    """LOCAL_HOSTS plus the configured [webui] host, unless that is a wildcard bind address."""
    if bind_host in {"", "0.0.0.0", "::"} or bind_host in LOCAL_HOSTS:  # ruff: ignore[hardcoded-bind-all-interfaces] compared, not bound
        return LOCAL_HOSTS
    return (*LOCAL_HOSTS, bind_host)


def envelope(kind: str, data: Any) -> str:
    return json.dumps({"type": kind, "data": data}, ensure_ascii=False)


class LiveHub:
    """Pushes live updates to every open dashboard websocket. Lives on the bot's event loop.

    Messages are {"type": ..., "data": ...}:
      pending   the moderation queue (full list) on every change
      inflight  the chat turns still running (full list) when one starts, changes phase or ends
      trace     the header of a turn that just finished (details: GET /api/traces/{trace_id})
    """

    def __init__(self, pending: PendingMessageManager, traces: TraceRecorder) -> None:
        self.pending = pending
        self.traces = traces
        self.sockets: set[WebSocket] = set()
        self._send_lock = asyncio.Lock()  # FIFO: snapshots reach every socket in the order they were taken
        self._tasks: set[asyncio.Task] = set()

    def snapshot(self) -> list[dict]:
        now = time.monotonic()
        data = []
        for msg in self.pending.get_all():
            d = msg.to_dict()
            counting = d["actionState"] == ActionState.DEFAULT
            d["remaining"] = max(0.0, d["ttl"] - (now - d["received_at"])) if counting else 0
            data.append(d)
        return data

    async def send_hello(self, websocket: WebSocket) -> None:
        """What a newly connected page needs right away; finished turns it loads from /api/traces."""
        await websocket.send_text(envelope("pending", self.snapshot()))
        await websocket.send_text(envelope("inflight", self.traces.in_flight()))

    async def push_snapshot(self) -> None:
        """PendingMessageManager.update_callback: called on every queue change, on the chat path."""
        await self.broadcast("pending", self.snapshot())

    def on_trace_change(self, kind: str, payload: Any) -> None:
        """TraceRecorder.on_change. Synchronous and on the chat path, so it only schedules the push."""
        if not self.sockets:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.broadcast(kind, payload))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def broadcast(self, kind: str, data: Any) -> None:
        if not self.sockets:
            return
        payload = envelope(kind, data)
        async with self._send_lock:
            for websocket in list(self.sockets):
                try:
                    await websocket.send_text(payload)
                except Exception as e:  # a dead socket must never break moderation or a chat turn
                    print(f"[webui] dropping dead websocket: {e!r}")
                    self.sockets.discard(websocket)


@dataclass
class WebRuntime:
    pending: PendingMessageManager
    get_state: Callable[[], MemoryBackend | None]  # None while the bot is still starting
    allowed_hosts: tuple[str, ...] = LOCAL_HOSTS
    traces: TraceRecorder = field(default_factory=TraceRecorder)  # shared with ChatContextManager or fed via /internal/trace
    milestones_db: str = MILESTONE_DB_PATH  # written by the bot, only read here
    started_at: float = field(default_factory=time.time)
    bot_status: dict[str, Any] = field(default_factory=dict)
    bot_last_seen: float | None = None
    hub: LiveHub = field(init=False)

    def __post_init__(self) -> None:
        self.hub = LiveHub(self.pending, self.traces)

    def update_bot_status(self, data: dict[str, Any]) -> None:
        self.bot_status = dict(data)
        self.bot_last_seen = time.time()
