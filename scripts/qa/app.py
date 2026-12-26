"""The console's page and its JSON API. Local only: there is no login, and a pass edits a task card."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from scripts.qa.cards import CardError, Cards
from scripts.qa.dashboard import DashboardError
from scripts.qa.models import CLAUDE, CLAUDE_MODEL
from scripts.qa.world import MAX_SKIP_S, PLACES, USERS, WorldNotReadyError, WorldThread
from webui.app import CSP
from webui.app import STATIC_DIR as SHARED_DIR
from webui.deps import require_same_origin
from webui.runtime import LOCAL_HOSTS

if TYPE_CHECKING:
    from starlette.responses import Response

STATIC_DIR = Path(__file__).resolve().parent / "static"

read = APIRouter(prefix="/api")
act = APIRouter(prefix="/api", dependencies=[Depends(require_same_origin)])


class Start(BaseModel):
    scenario: str


class Say(BaseModel):
    user: str
    place: str
    text: str = Field(min_length=1, max_length=2000)


class Advance(BaseModel):
    minutes: float = Field(gt=0, le=MAX_SKIP_S / 60)
    stop_at_message: bool = False


class Model(BaseModel):
    mode: Literal["fake", "claude"]
    confirm: bool = False


class Verdict(BaseModel):
    condition: str
    verdict: str
    note: str = ""


class Apply(BaseModel):
    condition: str


def bad(detail: str, status: int = 400) -> HTTPException:
    return HTTPException(status, detail=detail)


@read.get("/setup")
async def setup(request: Request) -> dict:
    app = request.app.state
    return {
        "scenarios": [s.to_dict() for s in app.world.scenarios.values()],
        "scenario_errors": [e.to_dict() for e in app.world.scenario_errors],
        "users": [{"key": u.key, "label": u.label, "name": u.display_name, "id": str(u.id)} for u in USERS.values()],
        "places": [{"key": key, "name": name} for key, (_, name) in PLACES.items()],
        "tasks": app.cards.list(),
        "claude_model": CLAUDE_MODEL,
        "dashboard": app.world.dashboard.status() if app.world.dashboard else None,
    }


@read.get("/state")
async def state(request: Request) -> dict:
    return await request.app.state.world.read("snapshot")


@act.post("/scenario")
async def start(body: Start, request: Request) -> dict:
    world = request.app.state.world
    if body.scenario not in world.scenarios:
        msg = f"找不到情境「{body.scenario}」。"
        raise bad(msg, 404)
    try:
        await world.start(body.scenario)
    except DashboardError:
        raise
    except Exception as e:
        msg = f"情境「{body.scenario}」準備失敗：{e}"
        raise bad(msg, 500) from e
    return await world.read("snapshot")


@act.post("/say")
async def say(body: Say, request: Request) -> dict:
    world = request.app.state.world
    if body.user not in USERS or body.place not in PLACES or not body.text.strip():
        msg = "要選一個人和地點，並輸入文字。"
        raise bad(msg)
    await world.say(body.user, body.place, body.text.strip())
    return await world.read("snapshot")


@act.post("/advance")
async def advance(body: Advance, request: Request) -> dict:
    world = request.app.state.world
    skipped = await world.advance(body.minutes * 60, stop_at_message=body.stop_at_message)
    return {**await world.read("snapshot"), "skipped_s": skipped}


@act.post("/model")
async def model(body: Model, request: Request) -> dict:
    if body.mode == CLAUDE and not body.confirm:
        msg = "切到子代理會用掉你的 Claude 額度，要先確認。"
        raise bad(msg)
    request.app.state.world.model.mode = body.mode
    return request.app.state.world.model.status()


@act.post("/dashboard/open")
async def open_dashboard(request: Request) -> dict:
    return await request.app.state.world.open_dashboard()


@read.get("/cards/{task}")
async def card(task: str, request: Request) -> dict:
    return request.app.state.cards.show(task)


@act.post("/cards/{task}/result")
async def record(task: str, body: Verdict, request: Request) -> dict:
    app = request.app.state
    try:
        evidence = await app.world.read("evidence")
    except RuntimeError as e:
        evidence = {"scenario": None, "error": str(e)}
    return app.cards.record(task, body.condition, body.verdict, body.note, evidence)


@act.post("/cards/{task}/apply")
async def apply(task: str, body: Apply, request: Request) -> dict:
    return request.app.state.cards.apply(task, body.condition)


@act.post("/cards/{task}/clear")
async def clear(task: str, body: Apply, request: Request) -> dict:
    return request.app.state.cards.clear(task, body.condition)


async def card_error(_request: Request, error: Exception) -> Response:  # ruff: ignore[unused-async]
    conflict = isinstance(error, CardError) and error.conflict
    return JSONResponse({"detail": str(error)}, status_code=409 if conflict else 400)


async def dashboard_error(_request: Request, error: Exception) -> Response:  # ruff: ignore[unused-async]
    return JSONResponse({"detail": str(error)}, status_code=502)


async def world_not_ready(_request: Request, error: Exception) -> Response:  # ruff: ignore[unused-async]
    return JSONResponse({"detail": str(error)}, status_code=503)


def create_app(world: WorldThread, cards: Cards) -> FastAPI:
    app = FastAPI(title="QA console", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.world, app.state.cards = world, cards
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(LOCAL_HOSTS))
    app.add_exception_handler(CardError, card_error)
    app.add_exception_handler(DashboardError, dashboard_error)
    app.add_exception_handler(WorldNotReadyError, world_not_ready)
    app.include_router(read)
    app.include_router(act)
    app.mount("/shared", StaticFiles(directory=SHARED_DIR), name="shared")  # the dashboard's colours and DOM helpers
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Content-Security-Policy": CSP, "Cache-Control": "no-cache"})

    return app
