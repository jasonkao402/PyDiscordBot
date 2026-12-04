"""Tests for the admin dashboard (webui/). Offline: fake config, no Discord, no LLM, no real database.
    python -m unittest webui_unittest
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING

import config_loader
import fake_config

fake_config.install()  # before anything imports helper_func.llm_agent_API

import httpx  # ruff: ignore[module-import-not-at-top-of-file]
from fastapi.testclient import TestClient  # ruff: ignore[module-import-not-at-top-of-file]
from starlette.testclient import WebSocketDenialResponse  # ruff: ignore[module-import-not-at-top-of-file]
from starlette.websockets import WebSocketDisconnect  # ruff: ignore[module-import-not-at-top-of-file]

import seed_test_persona  # ruff: ignore[module-import-not-at-top-of-file]
from cog_dev.moderation import ActionState, PendingMessage, PendingMessageManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.chat_context_manager import ChatContextManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.long_term_memory import format_hits  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.turn_trace import TraceRecorder  # ruff: ignore[module-import-not-at-top-of-file]
from webui.app import STATIC_DIR, create_app  # ruff: ignore[module-import-not-at-top-of-file]
from webui.runtime import LOCAL_HOSTS, LiveHub, WebRuntime, allowed_hosts_for  # ruff: ignore[module-import-not-at-top-of-file]

if TYPE_CHECKING:
    from fastapi import FastAPI

BASE = "http://localhost"
WS_URL = "ws://localhost/ws"  # absolute: TestClient.websocket_connect ignores base_url and defaults to "testserver"
EVIL = {"origin": "http://evil.example"}
XSS_NAME = "<img src=x onerror=alert(1)>"


def _app(state: ChatContextManager | None = None, window: float = 60.0,
         traces: TraceRecorder | None = None) -> tuple[FastAPI, WebRuntime]:
    pending = PendingMessageManager()
    pending.window = window
    runtime = WebRuntime(pending=pending, get_state=lambda: state, traces=traces or TraceRecorder())
    return create_app(runtime), runtime


class _Socket:
    """Stands in for a websocket in hub tests."""

    def __init__(self, *, dead: bool = False) -> None:
        self.dead, self.sent = dead, []

    async def send_text(self, text: str) -> None:
        if self.dead:
            msg = "gone"
            raise RuntimeError(msg)
        self.sent.append(text)

    def messages(self) -> list[dict]:
        return [json.loads(text) for text in self.sent]


class TestPageAndSecurity(unittest.TestCase):
    def setUp(self):
        self.app, self.runtime = _app()
        self.client = TestClient(self.app, base_url=BASE)

    def test_index_is_served_with_csp(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/static/js/main.js", r.text)
        self.assertIn("script-src 'self'", r.headers["content-security-policy"])

    def test_js_is_served_as_javascript(self):
        r = self.client.get("/static/js/main.js")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/javascript"), r.headers["content-type"])

    def test_foreign_host_header_is_refused(self):  # DNS rebinding
        self.assertEqual(self.client.get("/", headers={"host": "evil.example"}).status_code, 400)

    def test_status_before_the_bot_is_ready(self):
        self.assertEqual(self.client.get("/api/status").json()["ready"], False)

    def test_ws_sends_the_current_state_on_connect(self):
        with self.client.websocket_connect(WS_URL, headers={"origin": BASE}) as ws:
            self.assertEqual(ws.receive_json(), {"type": "pending", "data": []})
            self.assertEqual(ws.receive_json(), {"type": "inflight", "data": []})
            self.assertEqual(len(self.runtime.hub.sockets), 1)
        self.assertEqual(len(self.runtime.hub.sockets), 0)

    def test_cross_site_ws_is_refused(self):
        # Host is fine here, so this exercises the Origin check, not TrustedHost
        with self.assertRaises(WebSocketDisconnect) as cm, self.client.websocket_connect(WS_URL, headers=EVIL):
            pass
        self.assertNotIsInstance(cm.exception, WebSocketDenialResponse)  # that subclass would mean TrustedHost
        self.assertEqual(cm.exception.code, 1008)
        self.assertEqual(len(self.runtime.hub.sockets), 0)

    def test_foreign_host_ws_is_refused(self):
        with self.assertRaises(WebSocketDenialResponse), self.client.websocket_connect("ws://evil.example/ws"):
            pass

    def test_cross_site_action_is_refused(self):
        self.assertEqual(self.client.post("/action/reject", params={"msg_id": "x"}, headers=EVIL).status_code, 403)
        # same-origin and Origin-less (curl) requests pass
        self.assertEqual(self.client.post("/action/reject", params={"msg_id": "x"}, headers={"origin": BASE}).status_code, 200)
        self.assertEqual(self.client.post("/action/reject", params={"msg_id": "x"}).status_code, 200)

    def test_allowed_hosts(self):
        self.assertEqual(allowed_hosts_for("0.0.0.0"), LOCAL_HOSTS)  # ruff: ignore[hardcoded-bind-all-interfaces]
        self.assertEqual(allowed_hosts_for("localhost"), LOCAL_HOSTS)
        self.assertEqual(allowed_hosts_for("mybox.lan"), (*LOCAL_HOSTS, "mybox.lan"))


class TestNoHtmlParsingInFrontend(unittest.TestCase):
    """Every LLM / Discord string must reach the page through textContent (see static/js/dom.js)."""

    SINKS = re.compile(r"\.innerHTML\b|\.outerHTML\b|insertAdjacentHTML|document\.write|\bon[a-z]+\s*=\s*[\"']")

    def test_static_files_have_no_html_sinks_or_inline_handlers(self):
        files = [p for p in Path(STATIC_DIR).rglob("*") if p.suffix in {".js", ".html"} and "vendor" not in p.parts]
        self.assertTrue(files)
        offenders = [f"{p.relative_to(STATIC_DIR)}: {m.group(0)}"
                     for p in files for m in self.SINKS.finditer(p.read_text(encoding="utf-8"))]
        self.assertEqual(offenders, [])

    def test_index_has_no_inline_script_or_style(self):
        html = (Path(STATIC_DIR) / "index.html").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>|<style\b|\sstyle=", html))


class TestModerationActions(unittest.IsolatedAsyncioTestCase):
    """/action/* through ASGITransport, so the app runs on this test's event loop like it does in the bot."""

    async def asyncSetUp(self):
        self.app, self.runtime = _app(window=60.0)
        self.pending = self.runtime.pending
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=BASE)

    async def asyncTearDown(self):
        await self.client.aclose()

    async def _enqueue(self, uid: str = "m1") -> asyncio.Task:
        msg = PendingMessage(uid=uid, user_id=2**60 + 1, user_display_name=XSS_NAME, input_msg="q", content="原文")
        task = asyncio.create_task(self.pending.moderate(msg))
        for _ in range(20):  # let moderate() take the lock and enqueue
            if self.pending.get_all():
                break
            await asyncio.sleep(0)
        self.assertEqual(len(self.pending.get_all()), 1)
        return task

    async def test_send_now(self):
        task = await self._enqueue()
        r = await self.client.post("/action/send", params={"msg_id": "m1"}, headers={"origin": BASE})
        self.assertEqual(r.json(), {"ok": True})
        msg = await asyncio.wait_for(task, 1)
        self.assertEqual(msg._action_state, ActionState.COMPLETED)
        self.assertEqual(self.pending.get_all(), [])

    async def test_hold_edit_then_send(self):
        task = await self._enqueue()
        await self.client.post("/action/hold", params={"msg_id": "m1"})
        self.assertEqual(self.pending.get_all()[0]._action_state, ActionState.HOLD)
        self.assertFalse(task.done())
        r = await self.client.post("/action/submit_edit", json={"msg_id": "m1", "new_content": "改過"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.pending.get_all()[0]._action_state, ActionState.DEFAULT)  # countdown restarted
        await self.client.post("/action/send", params={"msg_id": "m1"})
        self.assertEqual((await asyncio.wait_for(task, 1)).content, "改過")

    async def test_reject(self):
        task = await self._enqueue()
        await self.client.post("/action/reject", params={"msg_id": "m1"})
        self.assertEqual((await asyncio.wait_for(task, 1))._action_state, ActionState.REJECTED)

    async def test_snapshot_shape(self):
        task = await self._enqueue()
        [item] = self.runtime.hub.snapshot()
        self.assertEqual(item["user_id"], str(2**60 + 1))  # string: JS numbers would round it
        self.assertEqual(item["user_display_name"], XSS_NAME)  # raw; the page renders it as text
        self.assertTrue(0 < item["remaining"] <= 60)
        task.cancel()

    async def test_dead_socket_does_not_break_the_queue(self):
        hub: LiveHub = self.runtime.hub
        alive, dead = _Socket(), _Socket(dead=True)
        hub.sockets.update({alive, dead})
        task = await self._enqueue()  # moderate() pushes through update_callback
        self.assertEqual(hub.sockets, {alive})
        [message] = alive.messages()
        self.assertEqual(message["type"], "pending")
        self.assertEqual(message["data"][0]["content"], "原文")
        task.cancel()


class TestLiveTraces(unittest.IsolatedAsyncioTestCase):
    """Turn traces reach open pages in order: running list, then the finished header, then the empty running list."""

    async def asyncSetUp(self):
        self.app, self.runtime = _app()
        self.hub: LiveHub = self.runtime.hub
        self.traces = self.runtime.traces

    async def _drain(self) -> None:
        while self.hub._tasks:
            await asyncio.gather(*self.hub._tasks)

    async def test_running_then_finished_turn_is_pushed_in_order(self):
        page = _Socket()
        self.hub.sockets.add(page)
        trace = self.traces.start("1001", persona_uid=1, persona_name="小橘", user_uid=2**60 + 1, user_name=XSS_NAME,
                                  message="hi")
        trace.set_phase("LLM request 1")
        self.traces.finish(trace, "ok", reply="喵")
        await self._drain()
        kinds = [(m["type"], len(m["data"]) if m["type"] == "inflight" else m["data"]["status"]) for m in page.messages()]
        self.assertEqual(kinds, [("inflight", 1), ("inflight", 1), ("trace", "ok"), ("inflight", 0)])
        running = page.messages()[1]["data"][0]
        self.assertEqual((running["phase"], running["user_uid"], running["user_name"]),
                         ("LLM request 1", str(2**60 + 1), XSS_NAME))

    async def test_no_page_open_means_no_work_and_a_dead_page_is_dropped(self):
        trace = self.traces.start("1", persona_uid=1, persona_name="p", user_uid=1, user_name="u", message="m")
        self.assertEqual(self.hub._tasks, set())  # nobody listening: nothing scheduled
        dead = _Socket(dead=True)
        self.hub.sockets.add(dead)
        self.traces.finish(trace, "ok")
        await self._drain()
        self.assertEqual(self.hub.sockets, set())

    def test_ws_hello_includes_turns_in_flight(self):
        self.traces.start("7", persona_uid=1, persona_name="p", user_uid=1, user_name="u", message="m")
        with TestClient(self.app, base_url=BASE).websocket_connect(WS_URL) as ws:
            ws.receive_json()  # pending
            inflight = ws.receive_json()
        self.assertEqual([t["trace_id"] for t in inflight["data"]], ["7"])


class TestTraceAndHealthApi(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._saved_config = copy.deepcopy(config_loader.config_toml)
        self.app, self.runtime = _app()
        self.traces = self.runtime.traces
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=BASE)

    async def asyncTearDown(self):
        await self.client.aclose()
        config_loader.config_toml.clear()  # same dict object: every module holds a reference to it
        config_loader.config_toml.update(self._saved_config)

    def _finish(self, trace_id: str, status: str = "ok", user_uid: int = 1) -> None:
        trace = self.traces.start(trace_id, persona_uid=1, persona_name="小橘", user_uid=user_uid, user_name=XSS_NAME,
                                  message="小明對什麼過敏？")
        trace.add_request("chat", "fake", "fake-model", {"prompt_tokens": 100, "cached_tokens": 80}, 0.5)
        trace.add_tool_call("search_memory", {"query": "芒果"}, "- 小明對芒果過敏")
        self.traces.finish(trace, status, reply="喵")

    async def test_traces_need_no_ready_bot_and_list_newest_first(self):
        self.assertEqual((await self.client.get("/api/traces")).json()["traces"], [])
        self._finish("1")
        self._finish("2", status="api_error", user_uid=2**60 + 1)
        data = (await self.client.get("/api/traces")).json()
        self.assertEqual([t["trace_id"] for t in data["traces"]], ["2", "1"])
        self.assertEqual(data["traces"][0]["user_uid"], str(2**60 + 1))
        self.assertEqual(data["traces"][0]["user_name"], XSS_NAME)  # raw; the page renders it as text
        detail = (await self.client.get("/api/traces/1")).json()
        self.assertEqual(detail["tool_call_list"], [{"name": "search_memory", "args": {"query": "芒果"},
                                                     "result": "- 小明對芒果過敏"}])
        self.assertEqual(detail["request_list"][0]["cache_hit"], 0.8)
        self.assertEqual((await self.client.get("/api/traces/404")).status_code, 404)

    async def test_health_waits_for_the_bot(self):
        self.assertEqual((await self.client.get("/api/health")).status_code, 503)

    async def test_health_is_billing_aware(self):
        config = config_loader.config_toml
        config["usage"] = {"tz_offset_hours": 8, "daily_limits": {"fake-model": 200, "quota-only": 50}}
        config["api_token"]["fake"]["billing"] = "request"
        config["api_token"]["tok"] = {"model": "tok-model", "billing": "token"}
        state = ChatContextManager(db_path=":memory:", traces=self.traces)
        self.runtime.get_state = lambda: state
        day = state.usage_day()
        state.db.record_llm_usage(day, "fake-model", "chat", prompt_tokens=100, cached_tokens=50, cost=0.5)
        state.db.record_llm_usage(day, "fake-model", "tool", error=True)
        state.db.record_llm_usage(day, "tok-model", "dream", prompt_tokens=1000, cost=0.0123)
        state.db.record_llm_usage(day, "mystery-model", "jev")
        self._finish("1")

        health = (await self.client.get("/api/health")).json()
        self.assertEqual(health["day"], day)
        self.assertAlmostEqual(health["chat_cache_hit_1h"], 0.8)
        models = {m["model"]: m for m in health["models"]}
        self.assertEqual(health["models"][0]["model"], "fake-model")  # most requests first
        fake = models["fake-model"]
        self.assertEqual((fake["billing"], fake["requests"], fake["errors"], fake["limit"], fake["cost"]),
                         ("request", 2, 1, 200, None))  # request-billed: the count matters, not the cost
        self.assertEqual(fake["cache_hit"], 0.5)
        self.assertEqual((models["tok-model"]["billing"], models["tok-model"]["cost"]), ("token", 0.0123))
        self.assertEqual((models["mystery-model"]["billing"], models["mystery-model"]["cost"]), ("unknown", 0.0))
        self.assertEqual((models["quota-only"]["requests"], models["quota-only"]["limit"]), (0, 50))
        await state.cleanup()


class TestMemoryApi(unittest.IsolatedAsyncioTestCase):
    """The memory page's API on seed_test_persona's data (a temp file DB): read-only, plus the search probe."""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        path = Path(self._tmp.name) / "seed.db"
        self.pid, _admin = seed_test_persona.seed(path)
        self.state = ChatContextManager(db_path=str(path))
        seed_test_persona.add_memory_history(self.state.db, self.pid)
        self.app, self.runtime = _app(state=self.state)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=BASE)

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.state.cleanup()
        self.state.db._conn.close()
        self._tmp.cleanup()

    async def _get(self, path: str, **params: object) -> dict | list:
        r = await self.client.get(path, params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    async def test_waits_for_the_bot(self):
        app, _ = _app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
            self.assertEqual((await client.get("/api/memory/personas")).status_code, 503)

    async def test_persona_list(self):
        [persona] = await self._get("/api/memory/personas")
        self.assertEqual((persona["uid"], persona["name"], persona["pages"]), (self.pid, "小橘（測試）", 2))
        self.assertEqual(persona["notes"], {"pending": 1, "integrated": 1, "rejected": 1})
        self.assertIsInstance(persona["owner_uid"], str)
        self.assertEqual(set(persona["dream"]), {"unconsolidated", "threshold", "auto_dream", "dreaming", "backoff",
                                                 "should_dream"})

    async def test_persona_detail(self):
        detail = await self._get(f"/api/memory/personas/{self.pid}")
        self.assertEqual([p["label"] for p in detail["pages"]], ["共用（頻道）", "小明"])  # shared page first
        ming = detail["pages"][1]
        self.assertEqual((ming["user_uid"], ming["version"]), ("1001", 2))
        self.assertIn("考完微積分期中考", ming["content"])
        self.assertIn("我認識的人", detail["memory_index"])
        self.assertEqual(detail["notes"][0]["content"], "小明最喜歡吃芒果冰")  # newest first
        rejected = next(n for n in detail["notes"] if n["status"] == "rejected")
        self.assertEqual((rejected["user_name"], rejected["user_uid"]), ("小明", "1001"))
        self.assertIn("芒果過敏", rejected["reason"])
        self.assertIn("小明", [s["name"] for s in detail["speakers"]])

    async def test_page_history_newest_first_with_diffs(self):
        detail = await self._get(f"/api/memory/personas/{self.pid}")
        ming = detail["pages"][1]
        history = await self._get(f"/api/memory/personas/{self.pid}/pages/{ming['page_uid']}/history")
        self.assertEqual([(v["version"], v["current"]) for v in history], [(2, True), (1, False)])
        self.assertIn("+- 2026-12-02（三）考完微積分期中考", history[0]["diff"])
        self.assertIn("-- 2026-12-02（三）微積分期中考，最近都在準備", history[0]["diff"])
        self.assertEqual(history[1]["diff"], "")  # the first version has nothing before it

    async def test_search_probe_matches_the_tool(self):
        result = await self._get(f"/api/memory/personas/{self.pid}/search", q="小明 芒果 過敏")
        self.assertEqual(result["hits"][0]["kind"], "page")
        self.assertIn("芒果", result["hits"][0]["text"])
        persona = self.state.db.get_persona_no_check(self.pid)
        self.assertEqual(result["formatted"], format_hits(self.state.search_memory(persona, "小明 芒果 過敏")))
        self.assertLessEqual(len(result["hits"]), 3)  # production top-k (retrieval_memory_range) unless k is set
        wider = await self._get(f"/api/memory/personas/{self.pid}/search", q="美式", k=10, speaker_uid="1001")
        self.assertEqual(wider["speaker"], "小明")
        self.assertGreater(len(wider["hits"]), 3)

    async def test_bad_input(self):
        search = f"/api/memory/personas/{self.pid}/search"
        for params in ({"q": ""}, {"q": "x" * 201}, {"q": "x", "k": 0}, {"q": "x", "k": 21},
                       {"q": "x", "speaker_uid": "abc"}):
            self.assertEqual((await self.client.get(search, params=params)).status_code, 422, params)
        self.assertEqual((await self.client.get("/api/memory/personas/999")).status_code, 404)
        self.assertEqual((await self.client.get(f"/api/memory/personas/{self.pid}/pages/999/history")).status_code,
                         404)

    async def test_nothing_writes_to_the_database(self):
        before = self.state.db._conn.total_changes
        detail = await self._get(f"/api/memory/personas/{self.pid}")
        await self._get("/api/memory/personas")
        await self._get(f"/api/memory/personas/{self.pid}/pages/{detail['pages'][1]['page_uid']}/history")
        await self._get(f"/api/memory/personas/{self.pid}/search", q="吉他")
        self.assertEqual(self.state.db._conn.total_changes, before)

    async def test_edit_page_archives_history_and_checks_optimistic_lock(self):
        detail = await self._get(f"/api/memory/personas/{self.pid}")
        ming = detail["pages"][1]
        url = f"/api/memory/personas/{self.pid}/pages/{ming['page_uid']}"
        # whitespace-only content is rejected
        r_blank = await self.client.put(url, json={"content": "   \n ", "expected_version": ming["version"]})
        self.assertEqual(r_blank.status_code, 422)
        # stale version is refused with 409
        r_stale = await self.client.put(url, json={"content": "# 小明\n- 改過", "expected_version": 1})
        self.assertEqual(r_stale.status_code, 409)
        # valid edit bumps version 2 -> 3 and archives v2 into history
        r_ok = await self.client.put(url, json={"content": "# 小明：已手動修正\n- 芒果過敏", "expected_version": 2})
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertEqual(r_ok.json()["version"], 3)
        history = await self._get(f"{url}/history")
        self.assertEqual([v["version"] for v in history], [3, 2, 1])
        self.assertIn("+# 小明：已手動修正", history[0]["diff"])
        # restoring v1 creates v4 without losing v1..v3
        v1 = next(v for v in history if v["version"] == 1)
        r_restore = await self.client.put(url, json={"content": v1["content"], "expected_version": 3})
        self.assertEqual(r_restore.status_code, 200)
        self.assertEqual(r_restore.json()["version"], 4)
        self.assertEqual(r_restore.json()["content"], v1["content"])

    async def test_delete_page_checks_version_and_removes_history(self):
        detail = await self._get(f"/api/memory/personas/{self.pid}")
        ming = detail["pages"][1]
        url = f"/api/memory/personas/{self.pid}/pages/{ming['page_uid']}"
        self.assertEqual((await self.client.delete(url, params={"expected_version": 1})).status_code, 409)
        r_del = await self.client.delete(url, params={"expected_version": 2})
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(r_del.json(), {"deleted": True, "page_uid": ming["page_uid"]})
        self.assertEqual((await self.client.get(f"{url}/history")).status_code, 404)

    async def test_note_edit_reject_reopen_and_delete(self):
        detail = await self._get(f"/api/memory/personas/{self.pid}")
        pending = next(n for n in detail["notes"] if n["status"] == "pending")
        integrated = next(n for n in detail["notes"] if n["status"] == "integrated")
        p_url = f"/api/memory/personas/{self.pid}/notes/{pending['note_uid']}"
        i_url = f"/api/memory/personas/{self.pid}/notes/{integrated['note_uid']}"

        # integrated notes stay read-only
        self.assertEqual((await self.client.patch(i_url, json={"content": "改"})).status_code, 409)
        self.assertEqual((await self.client.delete(i_url)).status_code, 409)

        # edit pending note content
        r_edit = await self.client.patch(p_url, json={"content": "修正後的筆記內容"})
        self.assertEqual(r_edit.status_code, 200)
        self.assertEqual(r_edit.json()["content"], "修正後的筆記內容")

        # reject pending note (defaults reason to 手動退回)
        r_rej = await self.client.patch(p_url, json={"status": "rejected"})
        self.assertEqual(r_rej.status_code, 200)
        self.assertEqual((r_rej.json()["status"], r_rej.json()["reason"]), ("rejected", "手動退回"))

        # reopen rejected note back to pending
        r_reopen = await self.client.patch(p_url, json={"status": "pending"})
        self.assertEqual(r_reopen.status_code, 200)
        self.assertEqual((r_reopen.json()["status"], r_reopen.json()["reason"]), ("pending", None))

        # delete pending note
        self.assertEqual((await self.client.delete(p_url)).status_code, 200)
        self.assertEqual((await self.client.delete(p_url)).status_code, 404)

    async def test_cross_origin_memory_writes_are_refused(self):
        detail = await self._get(f"/api/memory/personas/{self.pid}")
        ming = detail["pages"][1]
        pending = next(n for n in detail["notes"] if n["status"] == "pending")
        p_url = f"/api/memory/personas/{self.pid}/pages/{ming['page_uid']}"
        n_url = f"/api/memory/personas/{self.pid}/notes/{pending['note_uid']}"
        self.assertEqual((await self.client.put(p_url, json={"content": "x", "expected_version": 2}, headers=EVIL)).status_code, 403)
        self.assertEqual((await self.client.delete(p_url, params={"expected_version": 2}, headers=EVIL)).status_code, 403)
        self.assertEqual((await self.client.patch(n_url, json={"status": "rejected"}, headers=EVIL)).status_code, 403)
        self.assertEqual((await self.client.delete(n_url, headers=EVIL)).status_code, 403)


if __name__ == "__main__":
    unittest.main()
