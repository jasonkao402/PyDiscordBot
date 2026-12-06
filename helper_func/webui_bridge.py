"""Bot-side HTTP client bridging the Discord bot process to an optional standalone WebUI process.

When the WebUI process is not running, moderation returns immediately (0 s delay) and trace/status pushes are
silently dropped. When the WebUI is running, moderation is only held if a browser tab is connected to /ws.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any

import httpx

from config_loader import cfg
from helper_func.moderation import ActionState, PendingMessage

if TYPE_CHECKING:
    from helper_func.chat_context_manager import ChatContextManager
    from helper_func.turn_trace import TraceRecorder

logger = logging.getLogger(__name__)


def webui_base_url() -> str:
    """Base URL of the standalone WebUI process from [webui] config."""
    explicit = str(cfg("webui", "url", "") or "").strip().rstrip("/")
    if explicit:
        return explicit
    host = str(cfg("webui", "host", "localhost") or "localhost").strip()
    if host in {"", "0.0.0.0", "::", "localhost"}:  # ruff: ignore[hardcoded-bind-all-interfaces] normalized to loopback
        host = "127.0.0.1"
    port = int(cfg("webui", "port", 8070))
    return f"http://{host}:{port}"


def _internal_headers(token: str | None = None) -> dict[str, str]:
    tok = str(token if token is not None else (cfg("webui", "internal_token", "") or ""))
    return {"X-Internal-Token": tok} if tok else {}


class RemotePendingMessageManager:
    """Drop-in replacement for PendingMessageManager that delegates moderation to the WebUI over HTTP.

    * WebUI unreachable (ConnectError / ConnectTimeout): bypasses moderation immediately (COMPLETED, 0 s wait).
    * WebUI reachable with no open browser tabs: WebUI itself returns "send" immediately.
    * WebUI drops mid-moderation (after accepting the message): fails closed (REJECTED) by default so a message
      an admin put on HOLD is not accidentally sent if the WebUI restarts.
    """

    def __init__(
        self,
        base_url: str | None = None,
        *,
        token: str | None = None,
        connect_timeout: float = 0.25,
        fail_open_on_drop: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = (base_url or webui_base_url()).rstrip("/")
        self._headers = _internal_headers(token)
        self.connect_timeout = connect_timeout
        self.fail_open_on_drop = fail_open_on_drop
        self._owns_client = client is None
        self._client = client

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            timeout = httpx.Timeout(connect=self.connect_timeout, read=None, write=2.0, pool=2.0)
            self._client = httpx.AsyncClient(base_url=self.base_url, headers=self._headers, timeout=timeout)
        return self._client

    async def moderate(self, msg: PendingMessage) -> PendingMessage:
        payload = {
            "uid": msg.uid,
            "user_id": str(msg.user_id),
            "user_display_name": msg.user_display_name,
            "input_msg": msg.input_msg,
            "content": msg.content,
        }
        try:
            r = await self._get_client().post("/internal/moderate", json=payload)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # WebUI is not running: send immediately with zero delay.
            msg._action_state = ActionState.COMPLETED
            return msg
        except httpx.HTTPError as e:
            logger.warning("[webui] connection dropped during moderation: %r", e)
            msg._action_state = ActionState.COMPLETED if self.fail_open_on_drop else ActionState.REJECTED
            return msg

        if r.status_code != 200:
            logger.warning("[webui] /internal/moderate returned HTTP %s; sending reply unmoderated", r.status_code)
            msg._action_state = ActionState.COMPLETED
            return msg

        data = r.json()
        if "content" in data and isinstance(data["content"], str):
            msg.content = data["content"]
        msg._action_state = ActionState.REJECTED if data.get("action") == "reject" else ActionState.COMPLETED
        return msg

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None


class WebUIBridge:
    """Connects a bot process to the standalone WebUI: remote moderation + best-effort trace & status pushes."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        token: str | None = None,
        moderate_client: httpx.AsyncClient | None = None,
        event_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = (base_url or webui_base_url()).rstrip("/")
        self._headers = _internal_headers(token)
        self.moderation = RemotePendingMessageManager(
            self.base_url, token=token, client=moderate_client,
        )
        self._owns_event_client = event_client is None
        self._event_client = event_client
        self._recorder: TraceRecorder | None = None
        self._state_getter: Any = None
        self._tasks: set[asyncio.Task] = set()

    def _get_event_client(self) -> httpx.AsyncClient:
        if self._event_client is None:
            timeout = httpx.Timeout(connect=0.25, read=1.0, write=1.0, pool=1.0)
            self._event_client = httpx.AsyncClient(base_url=self.base_url, headers=self._headers, timeout=timeout)
        return self._event_client

    def attach(self, recorder: TraceRecorder, state_getter: Any = None) -> None:
        self._recorder = recorder
        self._state_getter = state_getter
        recorder.on_change = self._on_trace_change

    def _spawn(self, coro: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        task = loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_trace_change(self, kind: str, payload: Any) -> None:
        if kind == "inflight":
            body: dict[str, Any] = {"kind": "inflight", "items": payload}
        elif kind == "trace" and self._recorder is not None:
            detail = self._recorder.get_detail(str(payload.get("trace_id", "")))
            if detail is None:
                return
            body = {"kind": "trace", "header": payload, "detail": detail}
            if callable(self._state_getter) and (state := self._state_getter()) is not None:
                self._spawn(self.push_status(state))
        else:
            return
        self._spawn(self._post_quiet("/internal/trace", body))

    async def push_status(self, state: ChatContextManager) -> None:
        dreaming = [pid for pid, lock in state._dream_locks.items() if lock.locked()]
        backoff = [pid for pid in state._dream_failed_at if state._in_backoff(pid)]
        body = {
            "main_model": state.llm_api.main_model,
            "main_provider": state.llm_api.main_provider,
            "dreaming_personas": dreaming,
            "backoff_personas": backoff,
        }
        await self._post_quiet("/internal/bot_status", body)

    async def _post_quiet(self, path: str, body: dict[str, Any]) -> None:
        with contextlib.suppress(httpx.HTTPError):  # WebUI is optional: stay silent when it is not running
            await self._get_event_client().post(path, json=body)

    async def drain(self) -> None:
        """Wait for any in-flight best-effort pushes (mainly for tests)."""
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        await self.moderation.close()
        if self._owns_event_client and self._event_client is not None:
            await self._event_client.aclose()
            self._event_client = None
