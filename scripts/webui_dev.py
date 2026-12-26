"""Dashboard dev server: the real web UI and chat path on a synthetic temp-file DB, without Discord or any LLM.

    .venv/bin/python -m scripts.webui_dev                 # http://localhost:8071
    .venv/bin/python -m scripts.webui_dev --starting 10   # the "bot" takes 10 s to start: shows the starting banner
    .venv/bin/python -m scripts.webui_dev --every 8       # a synthetic chat turn every 8 s (default 20)

A fake LLM (no network) answers every turn: often a search_memory / remember round first, with random latency,
cached tokens and now and then an API error. Turns go through the real ChatContextManager.chat() and the moderation
queue, so the trace list, the in-flight lines and the moderation rail all move. One user is named
`<img src=x onerror=alert(1)>`, which must show up as plain text. Before the 5th turn the persona card changes once,
so that turn shows the prefix-changed diff. A `remember` turn answers with text next to the call, so it costs 1
request. The DB is seed_test_persona's data (plus `add_memory_history`: a second version of 小明's page and notes
in every status, for the Memory view) in a temp dir, deleted on exit. The RSS and milestone pages get made-up rows
(`seed_feeds`, `seed_milestones`: over 200 milestones, markup and very long words); nothing is fetched.
"""
from __future__ import annotations

from tests import fake_config

fake_config.install()  # before anything imports helper_func.llm_agent_API

import argparse  # ruff: ignore[module-import-not-at-top-of-file]
import asyncio  # ruff: ignore[module-import-not-at-top-of-file]
import contextlib  # ruff: ignore[module-import-not-at-top-of-file]
import itertools  # ruff: ignore[module-import-not-at-top-of-file]
import random  # ruff: ignore[module-import-not-at-top-of-file]
import shutil  # ruff: ignore[module-import-not-at-top-of-file]
import signal  # ruff: ignore[module-import-not-at-top-of-file]
import tempfile  # ruff: ignore[module-import-not-at-top-of-file]
from datetime import UTC, datetime, timedelta  # ruff: ignore[module-import-not-at-top-of-file]
from pathlib import Path  # ruff: ignore[module-import-not-at-top-of-file]
from types import SimpleNamespace  # ruff: ignore[module-import-not-at-top-of-file]
from typing import Any  # ruff: ignore[module-import-not-at-top-of-file]

import httpx  # ruff: ignore[module-import-not-at-top-of-file]
import openai  # ruff: ignore[module-import-not-at-top-of-file]

import config_loader  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func import moderation  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.chat_context_manager import ChatContextManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.milestone import Milestone  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.milestone_db import MilestoneDatabase  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.moderation import TIME_WINDOW, PendingMessageManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.turn_trace import TraceRecorder  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.utilFunc import UserDict  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.seed_test_persona import HUA, MING, add_memory_history, seed  # ruff: ignore[module-import-not-at-top-of-file]
from tests.fake_llm import resp, tool_call  # ruff: ignore[module-import-not-at-top-of-file]
from webui.app import build_server  # ruff: ignore[module-import-not-at-top-of-file]

XSS_USER = (2**60 + 7, "xss", "<img src=x onerror=alert(1)>")  # also past 2^53: must stay a string in JS
ADMIN = None  # stands for seed()'s admin user (測試主人)
SCENARIO: list[tuple[tuple[int, str, str] | None, str, tuple[str, str] | None]] = [
    # (user, message, (tool the fake model calls first, its argument) or None)
    (MING, "小明對什麼過敏？", ("search_memory", "芒果 過敏 小明")),
    (ADMIN, "我之前說我在學什麼樂器？", ("search_memory", "樂器 吉他 鋼琴 學")),
    (HUA, "記住喔，我下週六要去看演唱會", ("remember", "阿華下週六要去看演唱會")),
    (XSS_USER, "這個名字會不會把網頁弄壞？", None),
    (MING, "今天一樣來杯美式", None),
    (HUA, "豆豆幾歲了？", ("search_memory", "豆豆 柯基 生日 歲")),
]
REPLIES = ["好的，馬上來～喵", "小橘記得喔！是芒果，要小心喵", "嗯嗯，交給小橘吧", "喵？讓小橘想想…\n（第二行不會出現在列表）"]
LONG_TEXT = "<script>alert(1)</script> **不是粗體** " + "很長的字" * 40 + " " + "x" * 160
LONG_MODEL = "fake-provider/jev-model-with-a-long-name-20261226"  # does not fit its box in the top strip
CARD_CHANGE = "\n今天店裡在辦週年慶，小橘心情特別好。"


def install_dev_config() -> None:
    """Billing modes for the health strip: chat is request-billed (count vs. a daily limit, like a quota relay),
    dreaming token-billed ($), and one provider leaves `billing` out (flagged ⚠️). Never reachable: 127.0.0.1:9."""
    config = config_loader.config_toml
    config["usage"] = {"tz_offset_hours": 8, "daily_limits": {"fake-model": 200}}
    config["api_token"]["fake"]["billing"] = "request"
    config["api_token"]["fake_dream"] = {"url": "http://127.0.0.1:9", "keys": ["sk-test"], "model": "fake-dream-model",
                                         "billing": "token"}
    config["api_token"]["fake_jev"] = {"url": "http://127.0.0.1:9", "keys": ["sk-test"], "model": LONG_MODEL}
    config["rss"] = {"enabled": True, "feed": [  # never fetched here: no bot is running
        {"name": "遊戲新聞", "url": "http://127.0.0.1:9/games"},
        {"name": "科技新聞", "url": "http://127.0.0.1:9/tech", "personas": [1]},
    ]}


def seed_usage(state: ChatContextManager) -> None:
    """Today's usage of the models the dev loop doesn't call itself, so every strip pill has numbers."""
    day = state.usage_day()
    for _ in range(3):
        state.db.record_llm_usage(day, "fake-dream-model", "dream", prompt_tokens=42_000, completion_tokens=3_100,
                                  cached_tokens=30_000, cost=0.0041)
    for _ in range(12):
        state.db.record_llm_usage(day, LONG_MODEL, "jev", prompt_tokens=900, completion_tokens=40)


def seed_feeds(state: ChatContextManager) -> None:
    now = datetime.now(UTC)
    state.db.add_feed_items("遊戲新聞", [
        (f"game-{i}", f"第 {i} 則遊戲新聞：版本更新", "新增副本與坐騎，調整職業平衡。", f"https://news.example/{i}",
         (now - timedelta(hours=i)).isoformat(timespec="seconds"))
        for i in range(1, 121)
    ])
    state.db.add_feed_items("科技新聞", [("xss", XSS_USER[2], LONG_TEXT[:500], "https://news.example/" + "a" * 300, None)])
    state.db.set_feed_state("遊戲新聞", etag=None, last_modified=None, error=None)
    state.db.set_feed_state("科技新聞", etag=None, last_modified=None, error="HTTP 503 from <b>news.example</b>")


def seed_milestones(path: Path) -> None:
    newest = int(datetime.now(UTC).timestamp() * 1000 - 1420070400000) << 22
    rows = [("<b>專案</b>" + "長" * 40, LONG_TEXT[:300], "a-very-long-machine-name-" * 2)]
    rows += [(f"示範專案 {i % 4 + 1}", f"完成第 {i} 個小功能", ("laptop", "desktop")[i % 2]) for i in range(230)]
    milestones = MilestoneDatabase(str(path))
    for age, (project, summary, machine) in enumerate(rows):
        milestones.record(Milestone(event_id=f"dev-{age}", project=project, summary=summary, announce=False,
                                    created_at=""),
                          newest - (age * 5 * 3600 * 1000 << 22), machine)
    milestones.close()


class DevCompletions:
    """Answers the way a chat model would, from the request it gets. `plan["tool"]` = the tool to call first."""

    def __init__(self, plan: dict) -> None:
        self.plan = plan

    async def create(self, **kwargs: Any) -> Any:
        await asyncio.sleep(random.uniform(0.4, 2.5))
        if random.random() < 0.06:
            raise openai.APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1:9/chat/completions"))
        messages = kwargs["messages"]
        prompt = sum(len(str(m.get("content", ""))) for m in messages) // 2  # roughly 2 chars per token
        cached = int(prompt * random.uniform(0.6, 0.95))
        tool = self.plan.get("tool")
        if tool and kwargs.get("tool_choice") != "none" and messages[-1]["role"] != "tool":
            name, arg = tool
            args = {"query": arg} if name == "search_memory" else {"content": arg}
            # like a model following the rules: a note comes with the answer (1 request); a search waits for hits
            content = "好～小橘記下來了喵！" if name == "remember" else None
            return resp(content=content, tool_calls=[tool_call(f"call_{len(messages)}", name, args)],
                        prompt_tokens=prompt, cached_tokens=cached, completion_tokens=12)
        return resp(content=random.choice(REPLIES), prompt_tokens=prompt, cached_tokens=cached,
                    completion_tokens=random.randint(10, 60))


class DevClient:
    def __init__(self, plan: dict) -> None:
        self.chat = SimpleNamespace(completions=DevCompletions(plan))

    async def close(self) -> None:
        pass


async def chat_forever(state: ChatContextManager, persona_uid: int, admin_uid: int, plan: dict, every: float) -> None:
    persona = state.db.get_persona_no_check(persona_uid)
    if persona is None:
        msg = f"seeded persona #{persona_uid} is missing"
        raise RuntimeError(msg)
    state.db.create_discord_user(XSS_USER[0])
    for turn in itertools.count():
        user, text, tool = SCENARIO[turn % len(SCENARIO)]
        uid, name, display = user or (admin_uid, "tester", "測試主人")
        plan["tool"] = tool
        if turn == 4:
            persona.content += CARD_CHANGE  # once: the next trace shows the prefix-changed diff
        await state.chat(persona, UserDict(uid=uid, name=name, preferred_name=display), text)
        await asyncio.sleep(every)


async def main(args: argparse.Namespace) -> None:
    main_task = asyncio.current_task()
    if main_task is not None:
        with contextlib.suppress(NotImplementedError):  # Windows has no add_signal_handler
            # `kill` / a stopped VS Code task: cancel like Ctrl+C, so `finally` still deletes the temp dir
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main_task.cancel)
    install_dev_config()
    tmp = Path(tempfile.mkdtemp(prefix="webui_dev_"))
    db_path = tmp / "dev.db"
    persona_uid, admin_uid = seed(db_path)
    seed_milestones(tmp / "milestones.db")

    traces = TraceRecorder(limit=200)
    pending = PendingMessageManager()
    pending.window = args.window
    moderation.pending_manager = pending
    holder: dict[str, ChatContextManager] = {}
    server = build_server(pending, lambda: holder.get("state"), traces=traces, host=args.host, port=args.port,
                          milestones_db=str(tmp / "milestones.db"))
    print(f"Dev dashboard: http://localhost:{args.port}  (synthetic DB in {tmp}, fake LLM, no Discord)")
    api_task = asyncio.create_task(server.serve())
    try:
        await asyncio.sleep(args.starting)
        state = ChatContextManager(db_path=str(db_path), traces=traces)
        plan: dict = {}
        state.llm_api.llm_apis = [DevClient(plan)]
        seed_usage(state)
        seed_feeds(state)
        add_memory_history(state.db, persona_uid)  # page history + notes in every status for the Memory view
        holder["state"] = state
        chat_task = asyncio.create_task(chat_forever(state, persona_uid, admin_uid, plan, args.every))
        done, _ = await asyncio.wait({api_task, chat_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()  # surface a crash instead of idling
    finally:
        server.should_exit = True
        with contextlib.suppress(asyncio.CancelledError):
            await api_task
        if "state" in holder:
            await holder["state"].cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="localhost")
    parser.add_argument("--port", type=int, default=8071)
    parser.add_argument("--every", type=float, default=20.0, help="seconds between synthetic chat turns")
    parser.add_argument("--starting", type=float, default=0.0, help="seconds before the chat state exists")
    parser.add_argument("--window", type=float, default=TIME_WINDOW, help="moderation auto-send window (s)")
    with contextlib.suppress(KeyboardInterrupt, asyncio.CancelledError):
        asyncio.run(main(parser.parse_args()))
