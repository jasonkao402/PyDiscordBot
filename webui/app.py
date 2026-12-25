"""Dashboard app factory. The server runs in the bot's own event loop, next to discord.py."""
from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import TYPE_CHECKING

import uvicorn
from fastapi import APIRouter, FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from helper_func.milestone_db import MILESTONE_DB_PATH
from webui import feeds, health, internal, memory, milestones, moderation, traces
from webui.deps import RuntimeDep
from webui.runtime import LOCAL_HOSTS, WebRuntime, allowed_hosts_for

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.responses import Response
    from starlette.types import Scope

    from helper_func.moderation import PendingMessageManager
    from helper_func.turn_trace import TraceRecorder
    from webui.store import MemoryBackend

STATIC_DIR = Path(__file__).resolve().parent / "static"

# Only for the page itself: blocks injected scripts / inline handlers. Other responses stay without it, so /docs
# can still load Swagger UI from its CDN.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")

# Some Windows registries map .js to text/plain, and browsers refuse to run module scripts served like that.
mimetypes.add_type("text/javascript", ".js")

status_router = APIRouter(prefix="/api")


@status_router.get("/status")
async def api_status(runtime: RuntimeDep) -> dict:
    """Never 503: the page polls this to show a "bot is starting" banner."""
    state = runtime.get_state()
    main_model = runtime.bot_status.get("main_model") or None
    if main_model is None and state is not None:
        llm_api = getattr(state, "llm_api", None)
        if llm_api is not None:
            main_model = llm_api.main_model
        elif callable(route_fn := getattr(state, "active_model_route", None)):
            main_model = route_fn()[1] or None
    return {
        "ready": state is not None,
        "pending": len(runtime.pending.get_all()),
        "main_model": main_model,
        "started_at": runtime.started_at,
        "bot_connected": runtime.bot_last_seen is not None or (state is not None and hasattr(state, "llm_api")),
    }


class _NoCacheStaticFiles(StaticFiles):
    """Force browsers to revalidate ETag on every reload so edited JS/CSS never gets stuck in heuristic cache."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response


def create_app(runtime: WebRuntime) -> FastAPI:
    app = FastAPI(title="Hachia dashboard", redoc_url=None)
    app.state.runtime = runtime
    runtime.pending.update_callback = runtime.hub.push_snapshot
    runtime.traces.on_change = runtime.hub.on_trace_change
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(runtime.allowed_hosts))
    app.include_router(moderation.router)
    app.include_router(status_router)
    app.include_router(traces.router)
    app.include_router(health.router)
    app.include_router(memory.router)
    app.include_router(feeds.router)
    app.include_router(milestones.router)
    app.include_router(internal.router)
    app.mount("/static", _NoCacheStaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Content-Security-Policy": CSP})

    return app


def build_server(
    pending: PendingMessageManager,
    get_state: Callable[[], MemoryBackend | None],
    *,
    traces: TraceRecorder,
    host: str,
    port: int,
    milestones_db: str = MILESTONE_DB_PATH,
) -> uvicorn.Server:
    """The uvicorn server every entry point runs. Pass the app object: an import string would re-import modules.

    `traces` must be the recorder the ChatContextManager writes to (it is created first, like `pending`, because
    the server starts before the chat state exists).
    """
    if host not in LOCAL_HOSTS:
        print(f"[webui] warning: host={host!r} exposes the dashboard, which has no login, beyond this machine")
    runtime = WebRuntime(pending=pending, get_state=get_state, allowed_hosts=allowed_hosts_for(host), traces=traces,
                         milestones_db=milestones_db)
    return uvicorn.Server(uvicorn.Config(create_app(runtime), host=host, port=port, log_level="info"))
