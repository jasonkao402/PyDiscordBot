"""Start the QA console.

    .venv/bin/python -m scripts.qa                       # http://localhost:8090
    .venv/bin/python -m scripts.qa --port 8091
    .venv/bin/python -m scripts.qa --dashboard-port 8092
    .venv/bin/python -m scripts.qa --claude-calls 10     # how often the「子代理」model may be used (default 40)

It never reads config/config.toml or the real databases: the process moves to an empty folder before it imports the
bot, and every default path is relative. It only listens on this machine. Ctrl+C removes the temp files and stops the
dashboard subprocess.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def stop(*_: object) -> None:
    """`kill` ends like Ctrl+C, so the temp files are removed."""
    raise KeyboardInterrupt


async def serve(port: int, dashboard_port: int, claude_calls: int) -> None:
    import uvicorn  # ruff: ignore[import-outside-top-level]

    from tests import fake_config  # ruff: ignore[import-outside-top-level]

    fake_config.install()  # the bot's API modules read the config while they are imported

    from scripts.qa.app import create_app  # ruff: ignore[import-outside-top-level]
    from scripts.qa.cards import Cards, task_home  # ruff: ignore[import-outside-top-level]
    from scripts.qa.dashboard import DashboardController  # ruff: ignore[import-outside-top-level]
    from scripts.qa.models import ClaudeModel, ModelSwitch  # ruff: ignore[import-outside-top-level]
    from scripts.qa.scenario import load_scenarios  # ruff: ignore[import-outside-top-level]
    from scripts.qa.world import WorldThread  # ruff: ignore[import-outside-top-level]

    registry = load_scenarios()
    dashboard = DashboardController(port=dashboard_port)
    thread = WorldThread(
        registry.scenarios,
        ModelSwitch(ClaudeModel(limit=claude_calls)),
        scenario_errors=registry.errors,
        dashboard=dashboard,
    )
    cards = Cards(task_home(REPO_ROOT), REPO_ROOT)
    with thread.running():
        if registry.scenarios:
            await thread.start(registry.scenarios[0].id)
        server = uvicorn.Server(uvicorn.Config(create_app(thread, cards), host="127.0.0.1", port=port, log_level="warning"))
        print(f"QA 測試台：http://localhost:{port}  （合成資料、假模型，不連 Discord；Ctrl+C 結束）")
        print(f"儀表板連接埠：{dashboard_port}（按頁面上「打開儀表板」時啟動）")
        print(f"任務卡：{cards.home}")
        for err in registry.errors:
            print(f"[qa] 情境檔載入錯誤：{err.file} — {err.error}")
        await server.serve()


def main() -> None:
    parser = argparse.ArgumentParser(description="QA console")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--dashboard-port", type=int, default=None, help="port for the persistent dashboard subprocess")
    parser.add_argument("--claude-calls", type=int, default=40, help="limit of `claude` calls for this run")
    args = parser.parse_args()
    dashboard_port = args.dashboard_port if args.dashboard_port is not None else args.port + 1
    sys.path.insert(0, str(REPO_ROOT))
    signal.signal(signal.SIGTERM, stop)
    with tempfile.TemporaryDirectory(prefix="qa_cwd_") as empty:
        os.chdir(empty)
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(serve(args.port, dashboard_port, args.claude_calls))
        os.chdir(REPO_ROOT)


if __name__ == "__main__":
    main()
