"""The live websocket (moderation queue + turns in flight) and the send / hold / edit / reject actions.
Action URLs are unchanged from cog_dev/web_api.py."""
from __future__ import annotations

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel

from webui.deps import RuntimeDep, require_same_origin, same_origin

router = APIRouter()
actions = APIRouter(prefix="/action", dependencies=[Depends(require_same_origin)])


class EditSubmit(BaseModel):
    msg_id: str
    new_content: str


@router.websocket("/ws")
async def live_ws(websocket: WebSocket, runtime: RuntimeDep) -> None:
    if not same_origin(websocket):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)  # before accept: the handshake gets a 403
        return
    await websocket.accept()
    hub = runtime.hub
    hub.sockets.add(websocket)
    try:
        await hub.send_hello(websocket)  # only the new socket needs the current state
        while True:
            await websocket.receive_text()  # keep-alive; updates are pushed by the hub
    except WebSocketDisconnect:
        pass
    finally:
        hub.sockets.discard(websocket)


# Each PendingMessageManager action calls hub.push_snapshot itself (wired in create_app).
@actions.post("/send")
async def action_send(msg_id: str, runtime: RuntimeDep) -> dict[str, bool]:
    await runtime.pending.send_immediately(msg_id)
    return {"ok": True}


@actions.post("/reject")
async def action_reject(msg_id: str, runtime: RuntimeDep) -> dict[str, bool]:
    await runtime.pending.reject(msg_id)
    return {"ok": True}


@actions.post("/hold")
async def action_hold(msg_id: str, runtime: RuntimeDep) -> dict[str, bool]:
    await runtime.pending.hold(msg_id)
    return {"ok": True}


@actions.post("/submit_edit")
async def action_submit_edit(edit: EditSubmit, runtime: RuntimeDep) -> dict[str, bool]:
    await runtime.pending.submit_edited(edit.msg_id, edit.new_content)
    return {"ok": True}


router.include_router(actions)
