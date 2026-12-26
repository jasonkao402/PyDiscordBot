"""The QA console (scripts/qa): simulated time, the synthetic Discord, the `claude` adapter and ticking task cards."""
from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from tests import fake_config

fake_config.install()

import openai  # ruff: ignore[module-import-not-at-top-of-file]
from fastapi.testclient import TestClient  # ruff: ignore[module-import-not-at-top-of-file]

from helper_func import chat_context_manager, proactive  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db import helper_func as db_helper  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.qa import models, world  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.qa.app import create_app  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.qa.cards import CardError, Cards  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.qa.clock import Clock  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.qa.scenarios import SCENARIOS  # ruff: ignore[module-import-not-at-top-of-file]

DAY = 24 * 3600
QA = Path(models.__file__).parent

CARD = """# T901 示範

## 驗收條件
<!-- - [ ] 註解裡的不算 -->

### 使用者驗收
- [ ] 按一下 → 會動
- [ ] 重複的條件
- [ ] 重複的條件
* [x] 已經勾過 → 還在

### 代理驗證
- [ ] 送出空白 → 被拒絕

## 不能壞的既有行為
- [ ] 這不是驗收條件
"""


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


class TestWorld(unittest.TestCase):
    def play(self, steps, model=None):
        """Run `steps(thread)` against a console without a web server; returns the last snapshot."""
        thread = world.WorldThread(SCENARIOS, model)
        self.addCleanup(fake_config.install)  # the scenarios change it

        async def run():
            with thread.running():
                await steps(thread)
                return await thread.read("snapshot")
        return asyncio.run(run())

    def test_a_question_shows_who_asked_and_the_full_search_result(self):
        async def steps(t):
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
        async def steps(t):
            await t.start("two-people")
            await t.say("hua", "test", "這裡是另一個頻道")
            await t.advance(5)
        state = self.play(steps)
        self.assertCountEqual([[s["name"] for s in turn["speakers"]] for turn in state["turns"]],
                              [["小明", "測試主人"], ["阿華"]])

    def test_the_impostor_has_the_owners_name_but_not_the_id(self):
        async def steps(t):
            await t.start("free")
            await t.say("impostor", "lounge", "嗨")
            await t.advance(5)
        speaker = self.play(steps)["turns"][0]["speakers"][0]
        self.assertEqual(speaker, {"id": str(world.IMPOSTOR_UID), "name": world.USERS["owner"].display_name})
        self.assertNotEqual(world.IMPOSTOR_UID, world.OWNER_UID)

    def test_passive_mail_waits_for_its_time_and_a_fifth_message_answers_at_once(self):
        seen = {}

        async def steps(t):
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
            async def steps(t, scenario=scenario):
                await t.start(scenario)
                await t.advance(DAY, stop_at_message=True)
                await t.advance(DAY, stop_at_message=True)
            with self.subTest(scenario):
                messages = self.play(steps)["messages"]
                self.assertEqual([m["kind"] for m in messages], ["user", "bot", "bot"])
                self.assertTrue(first <= messages[-1]["at"][11:16] <= last, messages[-1]["at"])

    def test_a_new_scenario_starts_clean_and_removes_the_old_files(self):
        folders = []

        async def steps(t):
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

        async def steps(t):
            await t.start("free")
            await t.say("ming", "lounge", "嗨")
            await t.advance(5)
            t.model.mode = models.FAKE
            await t.say("ming", "lounge", "嗨")
            await t.advance(5)
        state = self.play(steps, broken)
        self.assertEqual([t["status"] for t in state["turns"]], ["ok", "api_error"])
        self.assertIn("叫不動 claude 指令", state["turns"][1]["error"])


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

    async def ask(self, model, *, tool_choice=None):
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
    def test_reads_both_sections_and_nothing_else(self):
        self.assertEqual([(c["kind"], c["text"], c["ticked"]) for c in self.cards.show("T901")["conditions"]], [
            ("user", "按一下 → 會動", False), ("user", "重複的條件", False), ("user", "重複的條件", False),
            ("user", "已經勾過 → 還在", True), ("agent", "送出空白 → 被拒絕", False)])

    def test_after_a_review_only_the_box_of_that_line_changes(self):
        self.review()
        before = self.text()
        self.path.chmod(0o640)
        self.cards.record("T901", "按一下 → 會動", "pass", "", {})
        self.assertEqual(self.text(), before.replace("- [ ] 按一下", "- [x] 按一下"))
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
        self.cards.record("T901", "按一下 → 會動", "fail", note, {"scenario": "free", "turns": [{"error": "x"}]})
        stored = json.loads((self.task / "qa.json").read_text(encoding="utf-8"))["results"]["按一下 → 會動"]
        self.assertEqual((stored["note"], stored["scenario"], stored["turns"]), (note, "free", [{"error": "x"}]))
        self.assertIn("commit", stored)
        with self.assertRaisesRegex(CardError, "最多"):
            self.cards.record("T901", "按一下 → 會動", "fail", "長" * 5001, {})

    def test_damaged_results_are_not_overwritten(self):
        (self.task / "qa.json").write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(CardError, "讀不出來"):
            self.cards.record("T901", "按一下 → 會動", "pass", "", {})
        self.assertEqual((self.task / "qa.json").read_text(encoding="utf-8"), "{")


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

    def test_the_page_has_a_strict_policy_and_never_parses_html(self):
        page = self.client.get("/")
        self.assertIn("script-src 'self'", page.headers["content-security-policy"])
        for asset in re.findall(r'(?:href|src)="(/[^"]+)"', page.text):
            self.assertEqual(self.client.get(asset).status_code, 200, asset)
        for path in (QA / "static").iterdir():
            self.assertNotRegex(path.read_text(encoding="utf-8"),
                                r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\son\w+=\"|<style|style=\"")


class TestStart(unittest.TestCase):
    def test_config_toml_is_never_opened(self):
        """In a copy of the start-up: a config.toml in the repo must not be read, whatever the start folder is."""
        script = ("import sys, runpy\n"
                  "sys.addaudithook(lambda e, a: e == 'open' and str(a[0]).endswith(('config.toml', 'llm_character_cards.db'))"
                  " and print('OPENED', a[0]))\n"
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
