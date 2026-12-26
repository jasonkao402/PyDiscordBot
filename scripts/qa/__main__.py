"""Start the QA console.

    .venv/bin/python -m scripts.qa                       # http://localhost:8090
    .venv/bin/python -m scripts.qa --port 8091
    .venv/bin/python -m scripts.qa --claude-calls 10     # how often the「子代理」model may be used (default 40)

It never reads config/config.toml or the real databases: the process moves to an empty folder before it imports the
bot, and every default path is relative. It only listens on this machine. Ctrl+C removes the temp files.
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


async def serve(port: int, claude_calls: int) -> None:
    import uvicorn  # ruff: ignore[import-outside-top-level]

    from tests import fake_config  # ruff: ignore[import-outside-top-level]

    fake_config.install()  # the bot's API modules read the config while they are imported

    from scripts.qa.app import create_app  # ruff: ignore[import-outside-top-level]
    from scripts.qa.cards import Cards, task_home  # ruff: ignore[import-outside-top-level]
    from scripts.qa.models import ClaudeModel, ModelSwitch  # ruff: ignore[import-outside-top-level]
    from scripts.qa.scenarios import SCENARIOS  # ruff: ignore[import-outside-top-level]
    from scripts.qa.world import WorldThread  # ruff: ignore[import-outside-top-level]

    thread = WorldThread(SCENARIOS, ModelSwitch(ClaudeModel(limit=claude_calls)))
    cards = Cards(task_home(REPO_ROOT), REPO_ROOT)
    with thread.running():
        await thread.start(SCENARIOS[0].id)
        server = uvicorn.Server(uvicorn.Config(create_app(thread, cards), host="127.0.0.1", port=port, log_level="warning"))
        print(f"QA 測試台：http://localhost:{port}  （合成資料、假模型，不連 Discord；Ctrl+C 結束）")
        print(f"任務卡：{cards.home}")
        await server.serve()


def main() -> None:
    parser = argparse.ArgumentParser(description="QA console")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--claude-calls", type=int, default=40, help="limit of `claude` calls for this run")
    args = parser.parse_args()
    sys.path.insert(0, str(REPO_ROOT))
    signal.signal(signal.SIGTERM, stop)
    with tempfile.TemporaryDirectory(prefix="qa_cwd_") as empty:
        os.chdir(empty)
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(serve(args.port, args.claude_calls))
        os.chdir(REPO_ROOT)


if __name__ == "__main__":
    main()
