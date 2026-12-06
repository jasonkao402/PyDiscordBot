"""Internal bot -> WebUI endpoints for the decoupled multi-process architecture.

The Discord bot process calls these over localhost HTTP:
  * POST /internal/moderate    hold a reply in the WebUI's moderation queue ONLY while a browser tab is connected
                               to /ws; with zero open tabs, returns "send" immediately (0 s wait).
  * POST /internal/trace       push in-flight and finished TurnTrace payloads into WebUI's TraceRecorder + LiveHub.
  * POST /internal/bot_status  push runtime-only bot fields (active /selectmodel override, dreaming/backoff personas).

Guarded to loopback clients by default (or a matching `X-Internal-Token` header when `[webui] internal_token` is set).
"""
from __future__ import annotations

import hmac
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from config_loader import cfg
from helper_func.moderation import ActionState, PendingMessage
from webui.deps import RuntimeDep

LOOPBACK_CLIENTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


async def require_internal(request: Request) -> None:
    token = str(cfg("webui", "internal_token", "") or "")
    if token:
        given = request.headers.get("x-internal-token", "")
        if not hmac.compare_digest(given, token):
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="invalid internal token")
        return
    client_host = request.client.host if request.client else ""
    if client_host not in LOOPBACK_CLIENTS:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="internal endpoints accept loopback clients only")


router = APIRouter(prefix="/internal", dependencies=[Depends(require_internal)], include_in_schema=False)


class ModeratePayload(BaseModel):
    uid: str = Field(min_length=1, max_length=128)
    user_id: int | str
    user_display_name: str = ""
    input_msg: str = ""
    content: str


class TraceEvent(BaseModel):
    kind: Literal["inflight", "trace"]
    items: list[dict[str, Any]] | None = None
    header: dict[str, Any] | None = None
    detail: dict[str, Any] | None = None


class BotStatusPayload(BaseModel):
    main_model: str = ""
    main_provider: str = ""
    dreaming_personas: list[int] = Field(default_factory=list)
    backoff_personas: list[int] = Field(default_factory=list)


@router.post("/moderate")
async def internal_moderate(body: ModeratePayload, runtime: RuntimeDep) -> dict[str, Any]:
    """Moderate a reply only when someone has the dashboard open on /ws; otherwise send immediately."""
    if not runtime.hub.sockets:
        return {"action": "send", "content": body.content, "bypassed": True}
    msg = PendingMessage(
        uid=body.uid,
        user_id=int(body.user_id),
        user_display_name=body.user_display_name,
        input_msg=body.input_msg,
        content=body.content,
    )
    final = await runtime.pending.moderate(msg)
    action = "reject" if final._action_state == ActionState.REJECTED else "send"
    return {"action": action, "content": final.content, "bypassed": False}


@router.post("/trace")
async def internal_trace(body: TraceEvent, runtime: RuntimeDep) -> dict[str, bool]:
    if body.kind == "inflight":
        runtime.traces.ingest_inflight(body.items or [])
        return {"ok": True}
    if body.header is None or body.detail is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="trace event requires header and detail")
    runtime.traces.ingest_trace(body.header, body.detail)
    return {"ok": True}


@router.post("/bot_status")
async def internal_bot_status(body: BotStatusPayload, runtime: RuntimeDep) -> dict[str, bool]:
    runtime.update_bot_status(body.model_dump())
    return {"ok": True}
