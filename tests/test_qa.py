"""The QA console (scripts/qa): modularity, FakeLoop, persistent dashboard, outbound guard, dreaming, and cards."""
from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tests import fake_config

fake_config.install()

import httpx  # ruff: ignore[module-import-not-at-top-of-file]
import openai  # ruff: ignore[module-import-not-at-top-of-file]
from discord.ext import tasks  # ruff: ignore[module-import-not-at-top-of-file]
from fastapi.testclient import TestClient  # ruff: ignore[module-import-not-at-top-of-file]

from cog.llm_chat import LLMChatCog  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func import chat_context_manager, proactive  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db import helper_func as db_helper  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.DatabaseModels import NOTE_INTEGRATED, NOTE_PENDING, user_subject  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.qa import models, world  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.qa.app import create_app  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.qa.cards import CardError, Cards, git  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.qa.clock import Clock  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.qa.dashboard import DashboardController  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.qa.scenario import Scenario, load_scenarios  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.seed_test_persona import MING  # ruff: ignore[module-import-not-at-top-of-file]

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

DAY = 24 * 3600
QA = Path(models.__file__).parent
REGISTRY = load_scenarios()
SCENARIOS = list(REGISTRY.scenarios)

CARD = """# T901 示範

## 驗收條件
<!-- - [ ] 註解裡的不算 -->

### 使用者驗收
- [ ] 按一下 → 會動
  <!-- qa: two-people -->
- [ ] 重複的條件
- [ ] 重複的條件
* [x] 已經勾過 → 還在
- [ ] 指向不存在情境
  <!-- qa: no-such-scenario -->

### 代理驗證
- [ ] 送出空白 → 被拒絕

## 不能壞的既有行為
- [ ] 這不是驗收條件
"""

SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>測試新聞</title>
<item><title>假新聞標題</title><link>https://news.example/1</link>
<description>這是一則來自情境的假新聞摘要</description></item>
</channel></rss>"""


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "qa@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "QA"], check=True)
    (root / "README.md").write_text("temp\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "init"], check=True)


class TestClock(unittest.TestCase):
    def test_bot_modules_see_the_simulated_time_and_get_the_real_one_back(self):
        clock = Clock()
        clock.start_at(datetime(2030, 1, 2, 3, 4, tzinfo=db_helper.TWTZ))
        real_datetime, real_ns = proactive.datetime, chat_context_manager.time_ns
        with clock.installed():
            clock.skip(3600)
            self.assertTrue(db_helper.iso_timestamp().startswith("2030-01-02T04:04"))
            self.assertAlmostEqual(chat_context_manager.time_ns() / 1e9, clock.time(), delta=1)
            self.assertIsInstance(datetime.now(db_helper.TWTZ), proactive.datetime)
        self.assertIs(proactive.datetime, real_datetime)
        self.assertIs(chat_context_manager.time_ns, real_ns)
        self.assertRaises(ValueError, clock.skip, -1)


class TestModularity(unittest.TestCase):
    def test_adding_one_scenario_file_loads_it_and_card_can_reference_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "custom.py").write_text(
                "from scripts.qa.scenario import Scenario\n"
                "SCENARIO = Scenario('my-new-feature', '自訂新功能', steps=('說一句話',), expect=('收到回覆',))\n",
                encoding="utf-8",
            )
            reg = load_scenarios(folder)
            self.assertEqual(reg.errors, ())
            self.assertIn("my-new-feature", reg.by_id)
            self.assertEqual(reg.by_id["my-new-feature"].title, "自訂新功能")

    def test_broken_and_duplicate_scenario_files_are_reported_without_breaking_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "01_good.py").write_text(
                "from scripts.qa.scenario import Scenario\n"
                "SCENARIO = Scenario('alpha', '正常情境', steps=('s',), expect=('e',))\n",
                encoding="utf-8",
            )
            (folder / "02_broken.py").write_text("this is not valid python !!!\n", encoding="utf-8")
            (folder / "03_dup.py").write_text(
                "from scripts.qa.scenario import Scenario\n"
                "SCENARIO = Scenario('alpha', '重複情境', steps=('s',), expect=('e',))\n",
                encoding="utf-8",
            )
            reg = load_scenarios(folder)
            self.assertEqual([s.id for s in reg.scenarios], ["alpha"])
            self.assertEqual(reg.by_id["alpha"].title, "正常情境")
            err_files = {e.file: e.error for e in reg.errors}
            self.assertIn("02_broken.py", err_files)
            self.assertIn("03_dup.py", err_files)
            self.assertIn("重複", err_files["03_dup.py"])

    def test_core_never_imports_scenarios_or_hardcodes_loop_names(self):
        forbidden_names = ("idle_dream_loop", "proactive_loop", "rss_loop", "two-people", "four-waiting", "quiet-hours")
        for path in sorted(QA.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("scripts.qa.scenarios"),
                                         f"{path.name} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertFalse(mod.startswith("scripts.qa.scenarios") or mod == "scenarios",
                                     f"{path.name} imports from {mod}")
                    for alias in node.names:
                        full = f"{mod}.{alias.name}" if mod else alias.name
                        self.assertFalse(alias.name == "scenarios" or full.startswith("scripts.qa.scenarios"),
                                         f"{path.name} imports {alias.name} from {mod}")
            for word in forbidden_names:
                self.assertNotIn(word, source, f"{path.name} hardcodes {word!r}")


class TestWorld(unittest.TestCase):
    def play(
        self,
        steps: Callable[[world.WorldThread], Awaitable[None]],
        model: models.ModelSwitch | None = None,
        *,
        scenarios: list[Scenario] | tuple[Scenario, ...] | None = None,
        cog_factory: Callable[[Any], LLMChatCog] | None = None,
    ) -> dict[str, Any]:
        """Run `steps(thread)` against a console without a web server; returns the last snapshot."""
        thread = world.WorldThread(scenarios or SCENARIOS, model, cog_factory=cog_factory)
        self.addCleanup(fake_config.install)  # the scenarios change it

        async def run() -> dict[str, Any]:
            with thread.running():
                await steps(thread)
                return await thread.read("snapshot")
        return asyncio.run(run())

    def test_a_question_shows_who_asked_and_the_full_search_result(self):
        async def steps(t: world.WorldThread) -> None:
            await t.start("free")
            await t.say("ming", "dm", "豆豆是誰的狗？")
            await t.advance(5)
        state = self.play(steps)
        self.assertEqual([(m["kind"], m["place"]) for m in state["messages"]], [("user", "dm"), ("bot", "dm")])
        turn = state["turns"][0]
        self.assertEqual([s["name"] for s in turn["speakers"]], ["小明"])
        self.assertEqual(turn["tool_calls"][0]["args"], {"query": "豆豆是誰的狗？"})
        self.assertIn("我家的柯基叫豆豆", turn["tool_calls"][0]["result"])
        self.assertEqual(state["messages"][1]["trace_id"], turn["trace_id"])

    def test_people_in_one_channel_share_a_turn_and_other_channels_do_not(self):
        async def steps(t: world.WorldThread) -> None:
            await t.start("two-people")
            await t.say("hua", "test", "這裡是另一個頻道")
            await t.advance(5)
        state = self.play(steps)
        self.assertCountEqual([[s["name"] for s in turn["speakers"]] for turn in state["turns"]],
                              [["小明", "測試主人"], ["阿華"]])

    def test_the_impostor_has_the_owners_name_but_not_the_id(self):
        async def steps(t: world.WorldThread) -> None:
            await t.start("free")
            await t.say("impostor", "lounge", "嗨")
            await t.advance(5)
        speaker = self.play(steps)["turns"][0]["speakers"][0]
        self.assertEqual(speaker, {"id": str(world.IMPOSTOR_UID), "name": world.USERS["owner"].display_name})
        self.assertNotEqual(world.IMPOSTOR_UID, world.OWNER_UID)

    def test_passive_mail_waits_for_its_time_and_a_fifth_message_answers_at_once(self):
        seen = {}

        async def steps(t: world.WorldThread) -> None:
            await t.start("four-waiting")
            seen["waiting"] = (await t.read("snapshot"))["waiting"][0]
            await t.advance(170)
            seen["early"] = await t.read("snapshot")
            await t.advance(DAY, stop_at_message=True)
            seen["reply"] = (await t.read("snapshot"))["messages"][-1]
            await t.start("four-waiting")
            await t.say("hua", "lounge", "第五則")
            await t.advance(1)
        state = self.play(steps)
        self.assertEqual(seen["waiting"]["count"], 4)
        self.assertEqual(len(seen["early"]["messages"]), 4)  # copied before the reply
        late = datetime.fromisoformat(seen["reply"]["at"]) - datetime.fromisoformat(seen["waiting"]["due"])
        self.assertTrue(-1 <= late.total_seconds() <= world.STEP_S + 1, late)
        self.assertEqual([m["kind"] for m in state["messages"]], ["user"] * 5 + ["bot"])

    def test_proactive_messages_follow_the_simulated_time(self):
        for scenario, first, last in (("proactive", "15:00", "15:10"), ("quiet-hours", "09:00", "09:10")):
            async def steps(t: world.WorldThread, scenario: str = scenario) -> None:
                await t.start(scenario)
                await t.advance(DAY, stop_at_message=True)
                await t.advance(DAY, stop_at_message=True)
            with self.subTest(scenario):
                messages = self.play(steps)["messages"]
                self.assertEqual([m["kind"] for m in messages], ["user", "bot", "bot"])
                self.assertTrue(first <= messages[-1]["at"][11:16] <= last, messages[-1]["at"])

    def test_a_new_scenario_starts_clean_and_removes_the_old_files(self):
        folders = []

        async def steps(t: world.WorldThread) -> None:
            await t.start("four-waiting")
            folders.append(t.world._folder)
            await t.start("free")
            folders.append(t.world._folder)
            self.assertFalse(folders[0].exists())
        state = self.play(steps)
        self.assertEqual((state["messages"], state["waiting"], state["turns"]), ([], [], []))
        self.assertFalse(folders[1].exists())

    def test_a_failing_model_shows_why_and_the_console_goes_on(self):
        broken = models.ModelSwitch(models.ClaudeModel(command="/no/such/claude"))
        broken.mode = models.CLAUDE

        async def steps(t: world.WorldThread) -> None:
            await t.start("free")
            await t.say("ming", "lounge", "嗨")
            await t.advance(5)
            t.model.mode = models.FAKE
            await t.say("ming", "lounge", "嗨")
            await t.advance(5)
        state = self.play(steps, broken)
        self.assertEqual([t["status"] for t in state["turns"]], ["ok", "api_error"])
        self.assertIn("叫不動 claude 指令", state["turns"][1]["error"])

    def test_extra_and_dynamic_loops_follow_bot_decisions_and_surface_errors(self):
        ticks: list[str] = []

        class CustomCog(LLMChatCog):
            async def cog_load(self) -> None:
                await super().cog_load()
                self.extra_loop.start()
                self.resized_loop.change_interval(seconds=20)
                self.resized_loop.start()
                self.failing_loop.start()
                # idle_not_started_loop is intentionally NOT started

            @tasks.loop(seconds=30)
            async def extra_loop(self) -> None:
                ticks.append("extra")
                if ticks.count("extra") >= 2:
                    self.extra_loop.cancel()

            @tasks.loop(minutes=10)
            async def resized_loop(self) -> None:
                ticks.append("resized")

            @tasks.loop(seconds=10)
            async def idle_not_started_loop(self) -> None:
                ticks.append("never")

            @tasks.loop(seconds=45)
            async def failing_loop(self) -> None:
                msg = "boom from loop"
                raise RuntimeError(msg)

        async def steps(t: world.WorldThread) -> None:
            await t.start("free")
            await t.advance(90)

        state = self.play(steps, cog_factory=CustomCog)
        # extra_loop ran at 30s and 60s then cancelled itself (not at 90s)
        self.assertEqual(state["last_advance"]["loops"].get("extra_loop"), 2)
        # resized_loop changed from 10m to 20s -> runs at 20, 40, 60, 80 = 4 times
        self.assertEqual(state["last_advance"]["loops"].get("resized_loop"), 4)
        # idle_not_started_loop never ran
        self.assertNotIn("idle_not_started_loop", state["last_advance"]["loops"])
        # failing_loop ran once at 45s, stopped on unhandled error (did NOT run again at 90s), and reported loudly
        self.assertEqual(state["last_advance"]["loops"].get("failing_loop"), 1)
        self.assertTrue(any("boom from loop" in e and "停止" in e for e in state["last_advance"]["errors"]))
        self.assertTrue(any("boom from loop" in e and "停止" in e for e in state["failures"]))

    def test_caught_loop_stdout_errors_are_captured_in_activity_and_failures(self):
        class QuietErrorCog(LLMChatCog):
            async def cog_load(self) -> None:
                await super().cog_load()
                self.caught_loop.start()

            @tasks.loop(seconds=30)
            async def caught_loop(self) -> None:
                print("[worker] tick failed: RuntimeError('simulated caught error')")

        async def steps(t: world.WorldThread) -> None:
            await t.start("free")
            await t.advance(35)

        state = self.play(steps, cog_factory=QuietErrorCog)
        self.assertTrue(any("simulated caught error" in d for d in state["last_advance"]["debug"]))
        self.assertTrue(any("simulated caught error" in e for e in state["last_advance"]["errors"]))
        self.assertTrue(any("simulated caught error" in e for e in state["failures"]))

    def test_advance_reports_nothing_happened(self):
        async def steps(t: world.WorldThread) -> None:
            await t.start("free")
            await t.advance(30)  # shorter than idle_dream_loop's 5m interval

        state = self.play(steps)
        self.assertTrue(state["last_advance"]["nothing_happened"])
        self.assertEqual(state["last_advance"]["loops"], {})
        self.assertEqual(state["last_advance"]["messages_sent"], 0)

    def test_auto_dream_in_ops_and_rewrite_modes_writes_pages_and_fails_loudly_on_bad_prompt(self):
        for mode in ("ops", "rewrite"):
            scenario = Scenario(
                f"dream-{mode}", f"做夢 ({mode})", steps=("s",), expect=("e",),
                config={"memory": {"use_jev": False, "agent_tools": True, "auto_dream": True, "dream_mode": mode}},
            )
            seen = {}

            async def steps(t: world.WorldThread, sid: str = scenario.id) -> None:
                await t.start(sid)
                await t.say("ming", "lounge", "記住 我最喜歡喝烏龍茶")
                await t.advance(5)
                seen["notes_before"] = len(t.world.db.list_memory_notes(t.world.persona_uid, status=NOTE_PENDING))
                # idle_dream_loop triggers after 30 minutes of idle
                await t.advance(35 * 60)
                page = t.world.db.get_memory_page(t.world.persona_uid, user_subject(MING[0]))
                seen["page"] = page.content if page else ""
                seen["pending_after"] = len(t.world.db.list_memory_notes(t.world.persona_uid, status=NOTE_PENDING))
                seen["integrated_after"] = len(t.world.db.list_memory_notes(t.world.persona_uid, status=NOTE_INTEGRATED))

            with self.subTest(mode):
                state = self.play(steps, scenarios=[scenario])
                self.assertGreaterEqual(seen["notes_before"], 1)
                self.assertIn("烏龍茶", seen["page"])
                # Existing seeded sections on 小明's page must survive rewrite & ops dreaming intact
                self.assertIn("對芒果過敏", seen["page"])
                self.assertIn("美式咖啡", seen["page"])
                self.assertEqual(seen["pending_after"], 0)
                self.assertGreaterEqual(seen["integrated_after"], 1)
                self.assertGreaterEqual(state["model_requests"].get("dream", 0), 1)

        # Multi-speaker notes in one dream pass (ops mode) must all integrate without failing on ## subheadings
        multi_scenario = Scenario(
            "dream-multi", "多人做夢", steps=("s",), expect=("e",),
            config={"memory": {"use_jev": False, "agent_tools": True, "auto_dream": True, "dream_mode": "ops"}},
        )
        multi_seen = {}

        async def multi_steps(t: world.WorldThread) -> None:
            await t.start("dream-multi")
            await t.say("ming", "lounge", "記住 我喜歡喝烏龍茶")
            await t.advance(5)
            await t.say("owner", "lounge", "記住 我養了一隻貓")
            await t.advance(5)
            await t.say("hua", "lounge", "記住 豆豆三歲了")
            await t.advance(5)
            await t.advance(35 * 60)
            multi_seen["pending"] = len(t.world.db.list_memory_notes(t.world.persona_uid, status=NOTE_PENDING))
            multi_seen["integrated"] = len(t.world.db.list_memory_notes(t.world.persona_uid, status=NOTE_INTEGRATED))

        multi_state = self.play(multi_steps, scenarios=[multi_scenario])
        self.assertEqual(multi_seen["pending"], 0)
        self.assertGreaterEqual(multi_seen["integrated"], 3)
        self.assertEqual(multi_state["failures"], [])

        # Unparseable prompt fails loudly instead of pretending integrated, and surfaces in failures / last_advance
        with self.assertRaises(openai.APIError):
            models.FakeModel._dream("this is not a valid dream prompt", 10)

        bad_dream_scenario = Scenario(
            "dream-fail-visible", "做夢失敗要看得到", steps=("s",), expect=("e",),
            config={"memory": {"use_jev": False, "agent_tools": True, "auto_dream": True, "dream_mode": "ops"}},
        )

        async def fail_steps(t: world.WorldThread) -> None:
            await t.start("dream-fail-visible")
            await t.say("ming", "lounge", "記住 會失敗的筆記")
            await t.advance(5)
            orig_dream = t.model.fake._dream
            t.model.fake._dream = lambda _p, _s: (_ for _ in ()).throw(models.api_error("模擬做夢解析失敗"))
            try:
                await t.advance(35 * 60)
            finally:
                t.model.fake._dream = orig_dream

        fail_state = self.play(fail_steps, scenarios=[bad_dream_scenario])
        self.assertTrue(any("做夢整理失敗" in e for e in fail_state["last_advance"]["errors"]))
        self.assertTrue(any("做夢整理失敗" in e for e in fail_state["failures"]))

    def test_claude_mode_still_uses_fake_model_for_dreaming(self):
        claude = models.ClaudeModel(command="/no/such/claude", limit=10)
        switch = models.ModelSwitch(claude)
        scenario = Scenario(
            "dream-claude", "子代理快轉做夢", steps=("s",), expect=("e",),
            config={"memory": {"use_jev": False, "agent_tools": True, "auto_dream": True, "dream_mode": "ops"}},
        )
        seen = {}

        async def steps(t: world.WorldThread) -> None:
            await t.start("dream-claude")
            # Create a note while on fake model, then switch to claude before fast-forwarding
            await t.say("ming", "lounge", "記住 週末要去爬山")
            await t.advance(5)
            t.model.mode = models.CLAUDE
            await t.advance(35 * 60)
            page = t.world.db.get_memory_page(t.world.persona_uid, user_subject(MING[0]))
            seen["page"] = page.content if page else ""

        state = self.play(steps, switch, scenarios=[scenario])
        self.assertIn("爬山", seen["page"])
        self.assertEqual(claude.calls, 0)
        self.assertGreaterEqual(state["model_requests"].get("dream", 0), 1)

    def test_rss_fetches_fake_content_preserves_ssrf_and_blocks_other_urls(self):
        async def prep(w: world.World) -> None:
            w.http.add("https://news.example/rss.xml", body=SAMPLE_RSS, headers={"Content-Type": "application/xml"})
            w.http.add_dns("internal.example", "10.0.0.1")

        scenario = Scenario(
            "rss-test", "RSS 測試", prepare=prep, steps=("s",), expect=("e",),
            config={
                "rss": {
                    "enabled": True,
                    "fetch_minutes": 5,
                    "feed": [
                        {"name": "假新聞", "url": "https://news.example/rss.xml"},
                        {"name": "內網SSRF", "url": "https://internal.example/rss.xml"},
                        {"name": "未註冊外部", "url": "https://blocked.example/rss.xml"},
                    ],
                },
            },
        )
        seen = {}

        async def steps(t: world.WorldThread) -> None:
            await t.start("rss-test")
            await t.advance(6 * 60)
            seen["items"] = t.world.db.list_feed_items(feed_names=["假新聞"])
            seen["ssrf_state"] = t.world.db.get_feed_state("內網SSRF")
            seen["blocked_state"] = t.world.db.get_feed_state("未註冊外部")

        state = self.play(steps, scenarios=[scenario])
        self.assertEqual(len(seen["items"]), 1)
        self.assertEqual(seen["items"][0].title, "假新聞標題")
        # SSRF check preserved (non-public address rejected by assert_public_url)
        self.assertIsNotNone(seen["ssrf_state"])
        self.assertIn("non-public", seen["ssrf_state"].last_error or "")
        # Unregistered external URL rejected and recorded in outbound log
        self.assertIsNotNone(seen["blocked_state"])
        self.assertIn("拒絕外部連線", seen["blocked_state"].last_error or "")
        outbound = state["last_advance"]["outbound"]
        self.assertTrue(any(o["url"] == "https://news.example/rss.xml" and o["allowed"] for o in outbound))
        self.assertTrue(any(o["url"] == "https://blocked.example/rss.xml" and not o["allowed"] for o in outbound))


class TestDashboard(unittest.TestCase):
    def test_persistent_dashboard_switches_scenario_and_syncs_clock_same_pid_and_port(self):
        custom_b = Scenario(
            "dash-b", "儀表板情境 B", steps=("s",), expect=("e",),
            config={"llm_model": {"summary_memory_range": 99}},
        )
        dashboard = DashboardController(port=0)
        thread = world.WorldThread([*SCENARIOS, custom_b], dashboard=dashboard)
        self.addCleanup(fake_config.install)

        async def run() -> int:
            with thread.running():
                await thread.start("two-people")
                await thread.advance(5)
                info = await thread.open_dashboard()
                self.assertTrue(info["running"])
                pid1, port1, url1 = info["pid"], info["port"], info["url"]

                with httpx.Client(base_url=url1, timeout=5.0) as client:
                    personas = client.get("/api/memory/personas").json()
                    self.assertTrue(personas)
                    traces = client.get("/api/traces").json()["traces"]
                    self.assertGreaterEqual(len(traces), 1)
                    day1 = client.get("/api/health").json()["day"]

                    # Advance simulated clock by 30 hours -> dashboard's "now" moves with it
                    await thread.advance(30 * 3600)
                    day2 = client.get("/api/health").json()["day"]
                    self.assertNotEqual(day1, day2)
                    self.assertEqual(day2, thread.clock.now().strftime("%Y-%m-%d"))

                    # Switch scenario -> same PID & same port, cleared traces, new config
                    await thread.start("dash-b")
                    self.assertEqual(dashboard.pid, pid1)
                    self.assertEqual(dashboard.port, port1)
                    self.assertEqual(client.get("/api/traces").json()["traces"], [])
                    new_personas = client.get("/api/memory/personas").json()
                    self.assertEqual(new_personas[0]["dream"]["threshold"], 99)

                    # Chat + fast-forward AFTER dashboard is already open -> trace arrives on dashboard
                    await thread.say("ming", "lounge", "打開儀表板後說的話")
                    await thread.advance(3600)
                    after_traces = client.get("/api/traces").json()["traces"]
                    self.assertGreaterEqual(len(after_traces), 1)

                return pid1

        pid = asyncio.run(run())
        self.assertFalse(dashboard.running)
        with self.assertRaises(OSError):
            os.kill(pid, 0)

    def test_dashboard_crash_mid_session_reports_error_on_status_switch_and_advance(self):
        dashboard = DashboardController(port=0)
        thread = world.WorldThread(SCENARIOS, dashboard=dashboard)
        self.addCleanup(fake_config.install)

        async def run() -> None:
            with thread.running():
                await thread.start("free")
                info = await thread.open_dashboard()
                os.kill(info["pid"], 9)
                for _ in range(40):
                    if not dashboard.running:
                        break
                    await asyncio.sleep(0.05)
                snap = await thread.read("snapshot")
                self.assertFalse(snap["dashboard"]["running"])
                self.assertIn("意外中斷", snap["dashboard"]["error"])
                self.assertNotIn("config.toml not found", snap["dashboard"]["error"])
                with self.assertRaises(Exception):
                    await thread.start("two-people")
                with self.assertRaises(Exception):
                    await thread.advance(60)

        asyncio.run(run())

    def test_dashboard_port_occupied_reports_clear_error_and_chat_still_works(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        occupied_port = blocker.getsockname()[1]
        self.addCleanup(blocker.close)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "ai").mkdir()
            cards = Cards(root / "ai", root)
            thread = world.WorldThread(SCENARIOS, dashboard=DashboardController(port=occupied_port))
            self.addCleanup(fake_config.install)
            with thread.running():
                asyncio.run(thread.start("free"))
                client = TestClient(create_app(thread, cards), base_url="http://localhost:8090")
                res = client.post("/api/dashboard/open")
                self.assertEqual(res.status_code, 502)
                self.assertIn(str(occupied_port), res.json()["detail"])
                # Chat still works normally
                said = client.post("/api/say", json={"user": "ming", "place": "lounge", "text": "哈囉"})
                self.assertEqual(said.status_code, 200)
                adv = client.post("/api/advance", json={"minutes": 1})
                self.assertEqual(adv.status_code, 200)
                self.assertEqual([m["kind"] for m in adv.json()["messages"]], ["user", "bot"])


class TestClaudeModel(unittest.IsolatedAsyncioTestCase):
    """Against a stand-in `claude` that prints prepared events; the real one is never started."""

    def model(self, script: str, **options) -> models.ClaudeModel:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.seen = Path(folder.name, "seen.json")
        command = Path(folder.name, "claude")
        command.write_text(f"""#!/usr/bin/env python3
import json, os, sys, time
json.dump({{"args": sys.argv[1:], "prompt": sys.stdin.read(), "cwd": os.listdir("."),
           "system": open(sys.argv[sys.argv.index("--system-prompt-file") + 1]).read(),
           "keys": [k for k in os.environ if k.startswith("ANTHROPIC_")]}}, open({str(self.seen)!r}, "w"))
def say(answer, tools=("StructuredOutput",), servers=(), **more):
    print(json.dumps({{"type": "system", "subtype": "init", "tools": list(tools), "mcp_servers": list(servers)}}))
    print(json.dumps({{"type": "result", "structured_output": answer, "usage": {{"input_tokens": 3}}, **more}}))
{script}
""")
        command.chmod(0o755)
        return models.ClaudeModel(command=str(command), **options)

    async def ask(self, model: models.ClaudeModel, *, tool_choice: str | None = None) -> Any:
        return await model.create(messages=[{"role": "system", "content": "你是小橘"}, {"role": "user", "content": "嗨"}],
                                  tools=chat_context_manager.MEMORY_TOOLS, **({"tool_choice": tool_choice} if tool_choice else {}))

    async def test_a_tool_call_is_handed_to_the_bot_and_nothing_else_is_allowed(self):
        os.environ["ANTHROPIC_API_KEY"] = "sk-test"
        self.addCleanup(os.environ.pop, "ANTHROPIC_API_KEY", None)
        answer = await self.ask(self.model('say({"action": "search_memory", "query": "芒果", "text": ""})'))
        call = answer.choices[0].message.tool_calls[0]
        self.assertEqual((call.function.name, json.loads(call.function.arguments)), ("search_memory", {"query": "芒果"}))
        seen = json.loads(self.seen.read_text())
        self.assertEqual((seen["cwd"], seen["keys"]), ([], []))
        args = seen["args"]
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--setting-sources") + 1], "")
        for flag in ("--strict-mcp-config", "--safe-mode", "--no-session-persistence"):
            self.assertIn(flag, args)
        self.assertIn("你是小橘", seen["system"])
        self.assertIn("嗨", seen["prompt"])

    async def test_after_the_last_round_only_a_reply_is_possible(self):
        await self.ask(self.model('say({"action": "reply", "text": "好"})'), tool_choice="none")
        args = json.loads(self.seen.read_text())["args"]
        schema = json.loads(args[args.index("--json-schema") + 1])
        self.assertEqual(schema["properties"]["action"]["enum"], ["reply"])

    async def test_every_problem_becomes_a_failed_turn_with_a_reason(self):
        cases = {
            "不該有的工具": 'say({"action": "reply"}, tools=["StructuredOutput", "Bash"])',
            "somewhere": 'say({"action": "reply"}, servers=[{"name": "somewhere"}])',
            "沒有回報": 'print(json.dumps({"type": "result", "structured_output": {"action": "reply"}}))',
            "limit reached": 'say(None, is_error=True, result="limit reached")',
            "Please log in": 'sys.exit("Please log in")',
            "沒有給出可用的回答": 'say("not an object")',
            "無效的 action": 'say({"action": "does_not_exist", "text": "hi"})',
            "缺少必填參數": 'say({"action": "search_memory"})',
            "query": 'say({"action": "search_memory", "query": "   "})',
        }
        for reason, script in cases.items():
            with self.subTest(reason), self.assertRaisesRegex(openai.APIError, reason):
                await self.ask(self.model(script))

    async def test_a_slow_answer_is_stopped(self):
        started = time.monotonic()
        with self.assertRaisesRegex(openai.APIError, "沒有回答"):
            await self.ask(self.model("time.sleep(30)", max_wait=0.5))
        self.assertLess(time.monotonic() - started, 5)

    async def test_the_limit_stops_before_another_call(self):
        model = self.model('say({"action": "reply", "text": "好"})', limit=1)
        await self.ask(model)
        self.seen.unlink()
        with self.assertRaisesRegex(openai.APIError, "上限"):
            await self.ask(model)
        self.assertFalse(self.seen.exists())
        self.assertEqual(model.calls, 1)


class CardCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        _init_git_repo(self.root)
        self.task = self.root / "ai" / "T901_示範"
        self.task.mkdir(parents=True)
        self.path = self.task / "task.md"
        self.path.write_bytes(CARD.replace("\n", "\r\n").encode())
        self.cards = Cards(self.root / "ai", self.root)

    def review(self):
        (self.task / "state.json").write_text(json.dumps({"rounds": [{"review": "做到"}]}), encoding="utf-8")

    def text(self) -> str:
        return self.path.read_bytes().decode()


class TestCards(CardCase):
    def test_reads_both_sections_and_qa_tags_without_changing_condition_text(self):
        shown = self.cards.show("T901")["conditions"]
        self.assertEqual([(c["kind"], c["text"], c["ticked"], c["scenario"]) for c in shown], [
            ("user", "按一下 → 會動", False, "two-people"),
            ("user", "重複的條件", False, None),
            ("user", "重複的條件", False, None),
            ("user", "已經勾過 → 還在", True, None),
            ("user", "指向不存在情境", False, "no-such-scenario"),
            ("agent", "送出空白 → 被拒絕", False, None),
        ])

    def test_after_a_review_only_the_box_of_that_line_changes(self):
        self.review()
        before = self.text()
        self.path.chmod(0o640)
        self.cards.record("T901", "按一下 → 會動", "pass", "", {})
        self.assertEqual(self.text(), before.replace("- [ ] 按一下", "- [x] 按一下"))
        self.assertIn("<!-- qa: two-people -->", self.text())
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)
        self.cards.record("T901", "按一下 → 會動", "fail", "", {})
        self.assertEqual(self.text(), before)
        self.assertEqual(sorted(p.name for p in self.task.iterdir()), ["qa.json", "state.json", "task.md"])

    def test_before_the_first_review_a_pass_waits_for_apply(self):
        before = self.text()
        shown = self.cards.record("T901", "按一下 → 會動", "pass", "順", {})
        self.assertEqual(self.text(), before)
        self.assertTrue(shown["conditions"][0]["result"]["waiting"])
        with self.assertRaisesRegex(CardError, "還沒有審查過"):
            self.cards.apply("T901", "按一下 → 會動")
        self.review()
        shown = Cards(self.root / "ai", self.root).apply("T901", "按一下 → 會動")  # also after a restart
        self.assertEqual((shown["conditions"][0]["ticked"], shown["conditions"][0]["result"]["note"]), (True, "順"))

    def test_clear_goes_back_to_not_tested(self):
        self.review()
        before = self.text()
        self.cards.record("T901", "按一下 → 會動", "pass", "按錯了", {})
        shown = self.cards.clear("T901", "按一下 → 會動")
        self.assertEqual((self.text(), shown["conditions"][0]["result"]), (before, None))
        self.cards.clear("T901", "已經勾過 → 還在")  # ticked by hand, never recorded here: not ours to untick
        self.assertEqual(self.text(), before)
        with self.assertRaisesRegex(CardError, "只能看"):
            self.cards.clear("T901", "送出空白 → 被拒絕")

    def test_refuses_what_it_cannot_place(self):
        self.review()
        before = self.text()
        for condition, reason, conflict in (("送出空白 → 被拒絕", "只能看", False), ("重複的條件", "兩條一樣", True),
                                            ("不存在", "找不到這一條", True), ("這不是驗收條件", "找不到這一條", True)):
            with self.subTest(condition), self.assertRaisesRegex(CardError, reason) as caught:
                self.cards.record("T901", condition, "pass", "", {})
            self.assertEqual(caught.exception.conflict, conflict)
        for task in ("T902", "../T901", "T901_示範", "T901/..", "", "T*"):
            with self.subTest(task), self.assertRaises(CardError):
                self.cards.record(task, "按一下 → 會動", "pass", "", {})
        self.assertEqual(self.text(), before)
        self.assertFalse((self.task / "qa.json").exists())

    def test_a_fail_keeps_the_note_as_typed_and_the_evidence(self):
        note = "<script>alert(1)</script>\n" + "長" * 3000
        evidence = {
            "scenario": "free",
            "turns": [{"error": "x"}],
            "last_advance": {"loops": {"idle_dream_loop": 1}, "model_requests": {"chat": 1}, "messages_sent": 1, "outbound": []},
        }
        self.cards.record("T901", "按一下 → 會動", "fail", note, evidence)
        stored = json.loads((self.task / "qa.json").read_text(encoding="utf-8"))["results"]["按一下 → 會動"]
        self.assertEqual((stored["note"], stored["scenario"], stored["turns"]), (note, "free", [{"error": "x"}]))
        self.assertEqual(stored["last_advance"]["loops"], {"idle_dream_loop": 1})
        self.assertIn("commit", stored)
        with self.assertRaisesRegex(CardError, "最多"):
            self.cards.record("T901", "按一下 → 會動", "fail", "長" * 5001, {})

    def test_damaged_results_are_not_overwritten(self):
        (self.task / "qa.json").write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(CardError, "讀不出來"):
            self.cards.record("T901", "按一下 → 會動", "pass", "", {})
        self.assertEqual((self.task / "qa.json").read_text(encoding="utf-8"), "{")

    def test_corrupt_state_json_raises_and_git_failure_raises(self):
        (self.task / "state.json").write_text("{not valid json", encoding="utf-8")
        with self.assertRaisesRegex(CardError, "損壞"):
            self.cards.reviewed(self.task)
        with self.assertRaisesRegex(CardError, "損壞"):
            self.cards.show("T901")

        with tempfile.TemporaryDirectory() as non_git:
            with self.assertRaisesRegex(CardError, "git .*失敗"):
                git(Path(non_git), "rev-parse", "HEAD")


class TestApi(CardCase):
    def setUp(self):
        super().setUp()
        self.thread = world.WorldThread(SCENARIOS)
        running = self.thread.running()
        running.__enter__()
        self.addCleanup(fake_config.install)
        self.addCleanup(running.__exit__, None, None, None)
        asyncio.run(self.thread.start("free"))
        self.client = TestClient(create_app(self.thread, self.cards), base_url="http://localhost:8090")

    def test_claude_needs_a_confirmation(self):
        self.assertEqual(self.client.get("/api/state").json()["model"]["mode"], "fake")
        self.assertEqual(self.client.post("/api/model", json={"mode": "claude"}).status_code, 400)
        self.assertEqual(self.thread.model.mode, "fake")
        self.assertEqual(self.client.post("/api/model", json={"mode": "claude", "confirm": True}).json()["mode"], "claude")

    def test_other_sites_and_other_hosts_are_refused(self):
        self.review()
        before = self.text()
        body = {"condition": "按一下 → 會動", "verdict": "pass"}
        paths = [("/api/cards/T901/result", body), ("/api/cards/T901/apply", body), ("/api/cards/T901/clear", body),
                 ("/api/model", {"mode": "claude", "confirm": True}),
                 ("/api/dashboard/open", {}),
                 ("/api/scenario", {"scenario": "free"}), ("/api/advance", {"minutes": 1}),
                 ("/api/say", {"user": "ming", "place": "lounge", "text": "x"})]
        for path, payload in paths:
            with self.subTest(path):
                refused = self.client.post(path, json=payload, headers={"Origin": "http://evil.example"})
                self.assertEqual(refused.status_code, 403)
        self.assertEqual(self.client.get("/api/state", headers={"Host": "evil.example"}).status_code, 400)
        self.assertEqual((self.text(), self.thread.model.mode), (before, "fake"))

    def test_a_verdict_goes_to_the_card_and_agent_conditions_are_refused(self):
        self.review()
        done = self.client.post("/api/cards/T901/result", json={"condition": "按一下 → 會動", "verdict": "pass", "note": "好"})
        self.assertTrue(done.json()["conditions"][0]["ticked"])
        after = self.text()
        refused = self.client.post("/api/cards/T901/result", json={"condition": "送出空白 → 被拒絕", "verdict": "pass"})
        self.assertEqual((refused.status_code, self.text()), (400, after))
        gone = self.client.post("/api/cards/T901/result", json={"condition": "改過的字", "verdict": "pass"})
        self.assertEqual(gone.status_code, 409)

    def test_wrong_input_is_refused(self):
        for path, payload in (("/api/say", {"user": "nobody", "place": "lounge", "text": "x"}),
                              ("/api/say", {"user": "ming", "place": "lounge", "text": "  "}),
                              ("/api/scenario", {"scenario": "nope"}), ("/api/advance", {"minutes": -1}),
                              ("/api/advance", {"minutes": 1e9})):
            with self.subTest(payload):
                self.assertIn(self.client.post(path, json=payload).status_code, (400, 404, 422))

    def test_prepare_failure_returns_503_on_subsequent_actions(self):
        async def boom(_w: world.World) -> None:
            msg = "模擬準備失敗"
            raise RuntimeError(msg)

        bad_scenario = Scenario("boom", "壞情境", prepare=boom, steps=("s",), expect=("e",))
        thread = world.WorldThread([*SCENARIOS, bad_scenario])
        running = thread.running()
        running.__enter__()
        self.addCleanup(fake_config.install)
        self.addCleanup(running.__exit__, None, None, None)
        asyncio.run(thread.start("free"))
        client = TestClient(create_app(thread, self.cards), base_url="http://localhost:8090")

        res = client.post("/api/scenario", json={"scenario": "boom"})
        self.assertEqual(res.status_code, 500)
        self.assertIn("模擬準備失敗", res.json()["detail"])
        for method, path, payload in (
            ("GET", "/api/state", None),
            ("POST", "/api/say", {"user": "ming", "place": "lounge", "text": "嗨"}),
            ("POST", "/api/advance", {"minutes": 1}),
            ("POST", "/api/dashboard/open", {}),
        ):
            with self.subTest(path):
                r = client.get(path) if method == "GET" else client.post(path, json=payload)
                self.assertEqual(r.status_code, 503)
                self.assertIn("模擬準備失敗", r.json()["detail"])

    def test_the_page_has_a_strict_policy_and_never_parses_html(self):
        page = self.client.get("/")
        self.assertIn("script-src 'self'", page.headers["content-security-policy"])
        for asset in re.findall(r'(?:href|src)="(/[^"]+)"', page.text):
            self.assertEqual(self.client.get(asset).status_code, 200, asset)
        for path in (QA / "static").iterdir():
            self.assertNotRegex(path.read_text(encoding="utf-8"),
                                r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\son\w+=\"|<style|style=\"")
        js = (QA / "static" / "qa.js").read_text(encoding="utf-8")
        self.assertIn("worldBusy", js)
        self.assertIn("cardBusy", js)
        self.assertIn("cardSeq", js)
        self.assertIn("tellAction", js)
        self.assertIn("tellPoll", js)
        self.assertNotIn("NotReadyError", js)


class TestStart(unittest.TestCase):
    def test_config_toml_is_never_opened(self):
        """In a copy of the start-up: a config.toml in the repo must not be read, whatever the start folder is."""
        script = ("import sys, runpy\n"
                  "sys.addaudithook(lambda e, a: e == 'open' and str(a[0]).endswith(('config.toml', 'llm_character_cards.db'))"
                  " and not 'qa_world_' in str(a[0]) and print('OPENED', a[0]))\n"
                  "sys.addaudithook(lambda e, a: e == 'sqlite3.connect' and 'llm_character' in str(a[0]) and print('OPENED', a[0]))\n"
                  "import uvicorn\n"
                  "async def serve(self, sockets=None): print('SERVED', self.config.host)\n"
                  "uvicorn.Server.serve = serve\n"
                  "sys.argv = ['qa']\nrunpy.run_module('scripts.qa', run_name='__main__')\n")
        done = subprocess.run([sys.executable, "-c", script], cwd=QA.parents[1], capture_output=True, text=True,
                              timeout=60, check=False)
        self.assertIn("SERVED 127.0.0.1", done.stdout, done.stderr)
        self.assertNotIn("OPENED", done.stdout)


if __name__ == "__main__":
    unittest.main()
