"""FastAPI dependencies.

They are `async def` on purpose: FastAPI runs plain `def` dependencies in a threadpool, and these touch objects
that belong to the bot's event loop.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, status

# A runtime import: FastAPI inspects the dependency signatures below to inject the connection.
from fastapi.requests import HTTPConnection  # ruff: ignore[typing-only-third-party-import]

from helper_func.chat_context_manager import ChatContextManager
from webui.runtime import WebRuntime


async def get_runtime(conn: HTTPConnection) -> WebRuntime:
    return conn.app.state.runtime


RuntimeDep = Annotated[WebRuntime, Depends(get_runtime)]


async def get_state(runtime: RuntimeDep) -> ChatContextManager:
    state = runtime.get_state()
    if state is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="bot is starting")
    return state


StateDep = Annotated[ChatContextManager, Depends(get_state)]


def same_origin(conn: HTTPConnection) -> bool:
    """False when a browser says the request comes from another site.

    Websockets have no CORS, and a form POST is a "simple" cross-site request, so without this any page the owner
    visits could read the queue over ws://localhost and reject replies. Clients that send no Origin (curl) pass.
    """
    origin = conn.headers.get("origin")
    if origin is None:
        return True
    host = conn.headers.get("host", "")
    return origin in {f"http://{host}", f"https://{host}"}


async def require_same_origin(conn: HTTPConnection) -> None:
    if not same_origin(conn):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="cross-origin request refused")
