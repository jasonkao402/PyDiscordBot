"""What the dashboard needs from the running bot, plus the moderation websocket fan-out."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cog_dev.moderation import ActionState

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import WebSocket

    from cog_dev.moderation import PendingMessageManager
    from helper_func.chat_context_manager import ChatContextManager

# Host headers the dashboard answers to. There is no login, so it must stay unreachable from other machines and
# from other sites in the owner's browser (DNS rebinding); TrustedHostMiddleware enforces this list.
LOCAL_HOSTS: tuple[str, ...] = ("localhost", "127.0.0.1")


def allowed_hosts_for(bind_host: str) -> tuple[str, ...]:
    """LOCAL_HOSTS plus the configured [webui] host, unless that is a wildcard bind address."""
    if bind_host in {"", "0.0.0.0", "::"} or bind_host in LOCAL_HOSTS:  # ruff: ignore[hardcoded-bind-all-interfaces] compared, not bound
        return LOCAL_HOSTS
    return (*LOCAL_HOSTS, bind_host)


class ModerationHub:
    """Pushes the pending-reply list to every open moderation websocket. Lives on the bot's event loop."""

    def __init__(self, pending: PendingMessageManager) -> None:
        self.pending = pending
        self.sockets: set[WebSocket] = set()

    def snapshot(self) -> list[dict]:
        now = time.monotonic()
        data = []
        for msg in self.pending.get_all():
            d = msg.to_dict()
            counting = d["actionState"] == ActionState.DEFAULT
            d["remaining"] = max(0.0, d["ttl"] - (now - d["received_at"])) if counting else 0
            data.append(d)
        return data

    async def send_snapshot(self, websocket: WebSocket) -> None:
        await websocket.send_text(json.dumps(self.snapshot(), ensure_ascii=False))

    async def push_snapshot(self) -> None:
        """PendingMessageManager.update_callback: called on every queue change, on the chat path."""
        if not self.sockets:
            return
        payload = json.dumps(self.snapshot(), ensure_ascii=False)
        for websocket in list(self.sockets):
            try:
                await websocket.send_text(payload)
            except Exception as e:  # a dead socket must never break moderation (this runs on the chat path)
                print(f"[webui] dropping dead websocket: {e!r}")
                self.sockets.discard(websocket)


@dataclass
class WebRuntime:
    pending: PendingMessageManager
    get_state: Callable[[], ChatContextManager | None]  # None while the bot is still starting
    allowed_hosts: tuple[str, ...] = LOCAL_HOSTS
    started_at: float = field(default_factory=time.time)
    hub: ModerationHub = field(init=False)

    def __post_init__(self) -> None:
        self.hub = ModerationHub(self.pending)
