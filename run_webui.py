"""Standalone dashboard & memory editor server (decoupled from the Discord bot process).

    uv run python run_webui.py
    uv run python run_webui.py --db config/llm_character_cards.db --port 8070

* Works even when setup_bot.py is stopped: browse/edit memory pages, version history, notes, search probe, and usage.
* When setup_bot.py IS running alongside it, the bot pushes live turn traces here and delegates moderation here
  ONLY while at least one browser tab is connected to /ws (zero 6 s wait when nobody is watching).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal

import uvicorn

from config_loader import cfg
from helper_func.milestone_db import MILESTONE_DB_PATH
from helper_func.moderation import TIME_WINDOW, PendingMessageManager
from helper_func.turn_trace import TraceRecorder
from persona_db.PersonaDatabase import DB_DEFAULT_PATH
from webui.app import create_app
from webui.runtime import LOCAL_HOSTS, WebRuntime, allowed_hosts_for
from webui.store import MemoryStore


async def run_webui(args: argparse.Namespace) -> None:
    main_task = asyncio.current_task()
    if main_task is not None:
        with contextlib.suppress(NotImplementedError):  # Windows has no add_signal_handler
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main_task.cancel)

    runtime_holder: dict[str, WebRuntime] = {}
    store = MemoryStore(
        db_path=args.db,
        bot_status_getter=lambda: runtime_holder["rt"].bot_status if "rt" in runtime_holder else {},
    )
    pending = PendingMessageManager()
    pending.window = args.window
    traces = TraceRecorder(limit=int(cfg("webui", "trace_limit", 200)))

    if args.host not in LOCAL_HOSTS:
        print(f"[webui] warning: host={args.host!r} exposes the dashboard, which has no login, beyond this machine")
    runtime = WebRuntime(
        pending=pending,
        get_state=lambda: store,
        allowed_hosts=allowed_hosts_for(args.host),
        traces=traces,
        milestones_db=args.milestones_db,
    )
    runtime_holder["rt"] = runtime
    server = uvicorn.Server(uvicorn.Config(create_app(runtime), host=args.host, port=args.port, log_level="info"))
    print(f"Dashboard running at http://{args.host}:{args.port} (db: {store.db.db_path})")
    try:
        await server.serve()
    except asyncio.CancelledError:
        server.should_exit = True
    finally:
        store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=cfg("database", "path", DB_DEFAULT_PATH), help="SQLite database path")
    parser.add_argument("--milestones-db", default=MILESTONE_DB_PATH, help="milestone database path (only read)")
    parser.add_argument("--host", default=cfg("webui", "host", "localhost"))
    parser.add_argument("--port", type=int, default=int(cfg("webui", "port", 8070)))
    parser.add_argument("--window", type=float, default=float(cfg("webui", "moderation_window", TIME_WINDOW)),
                        help="auto-send moderation window in seconds when a browser tab is connected")
    with contextlib.suppress(KeyboardInterrupt, asyncio.CancelledError):
        asyncio.run(run_webui(parser.parse_args()))


if __name__ == "__main__":
    main()
