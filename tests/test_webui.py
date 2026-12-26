"""Tests for the admin dashboard (webui/). Offline: fake config, no Discord, no LLM, no real database.
    python -m unittest tests.test_webui
"""
from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import os
import re
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING

import config_loader
from tests import fake_config

fake_config.install()  # before anything imports helper_func.llm_agent_API

import httpx  # ruff: ignore[module-import-not-at-top-of-file]
from fastapi.testclient import TestClient  # ruff: ignore[module-import-not-at-top-of-file]
from starlette.testclient import WebSocketDenialResponse  # ruff: ignore[module-import-not-at-top-of-file]
from starlette.websockets import WebSocketDisconnect  # ruff: ignore[module-import-not-at-top-of-file]

from helper_func.chat_context_manager import ChatContextManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.long_term_memory import format_hits  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.moderation import ActionState, PendingMessage, PendingMessageManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.turn_trace import TraceRecorder  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.webui_bridge import RemotePendingMessageManager, WebUIBridge  # ruff: ignore[module-import-not-at-top-of-file]
from scripts import seed_test_persona  # ruff: ignore[module-import-not-at-top-of-file]
from webui.app import STATIC_DIR, create_app  # ruff: ignore[module-import-not-at-top-of-file]
from webui.runtime import LOCAL_HOSTS, LiveHub, WebRuntime, allowed_hosts_for  # ruff: ignore[module-import-not-at-top-of-file]
from webui.store import MemoryStore  # ruff: ignore[module-import-not-at-top-of-file]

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

    async def test_search_transcript_edit_and_delete(self):
        # Search returns transcript hits with string msg_uid + raw fields for editing
        res = await self._get(f"/api/memory/personas/{self.pid}/search", q="美式", k=10)
        hit = next(h for h in res["hits"] if h["kind"] == "transcript")
        msg_uid = hit["msg_uid"]
        self.assertIsInstance(msg_uid, str)
        self.assertIn("user_prompt", hit)
        self.assertIn("main_content", hit)

        url = f"/api/memory/personas/{self.pid}/interactions/{msg_uid}"
        # cross-origin refused, blank reply rejected
        self.assertEqual((await self.client.patch(url, json={"main_content": "改"}, headers=EVIL)).status_code, 403)
        self.assertEqual((await self.client.delete(url, headers=EVIL)).status_code, 403)
        self.assertEqual((await self.client.patch(url, json={"main_content": "   "})).status_code, 422)

        # edit the weird AI reply and verify search immediately sees the cleaned reply
        r_edit = await self.client.patch(url, json={"main_content": "清洗後的正常回覆：冰美式好了喵"})
        self.assertEqual(r_edit.status_code, 200, r_edit.text)
        self.assertEqual(r_edit.json()["main_content"], "清洗後的正常回覆：冰美式好了喵")
        after_edit = await self._get(f"/api/memory/personas/{self.pid}/search", q="清洗後的正常回覆", k=5)
        self.assertTrue(any(h.get("msg_uid") == msg_uid for h in after_edit["hits"]))

        # attach a pending note to this turn, then delete the turn -> both turn and pending note are removed
        self.state.db.create_memory_note(self.pid, 1001, "來自奇怪回覆的筆記", source_msg_uid=int(msg_uid))
        r_del = await self.client.delete(url)
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(r_del.json(), {"deleted": True, "msg_uid": msg_uid, "notes_deleted": 1})
        self.assertEqual((await self.client.delete(url)).status_code, 404)
        after_del = await self._get(f"/api/memory/personas/{self.pid}/search", q="清洗後的正常回覆", k=5)
        self.assertFalse(any(h.get("msg_uid") == msg_uid for h in after_del["hits"]))

    async def test_persona_edit_and_prompt_preview(self):
        saved_preset = copy.deepcopy(config_loader.config_toml.get("prompt_preset"))
        config_loader.config_toml["prompt_preset"] = {
            "main": "【主系統提示】",
            "before_char": "【角色前綴】",
            "after_char": "【角色後綴】",
            "depth0": "現在是 {{date}}，對象是 {{user}}",
        }
        try:
            url = f"/api/memory/personas/{self.pid}"
            # cross-origin edit refused; blank content rejected
            self.assertEqual((await self.client.patch(url, json={"content": "x"}, headers=EVIL)).status_code, 403)
            self.assertEqual((await self.client.patch(url, json={"content": "   "})).status_code, 422)

            # preview_prompt is strictly read-only and labels sys / user / bot + prompt_preset segments
            before_changes = self.state.db._conn.total_changes
            r_prev = await self.client.post(f"{url}/preview_prompt", json={
                "persona_name": "小橘草稿",
                "content": "你是{{char}}，現在{{time}}測試。",
                "speaker_uid": "1001",
                "sample_message": "你好喵",
            })
            self.assertEqual(r_prev.status_code, 200, r_prev.text)
            self.assertEqual(self.state.db._conn.total_changes, before_changes)  # preview never writes
            data = r_prev.json()
            self.assertEqual(data["volatile_placeholders"], ["time"])
            self.assertEqual(data["messages"][0]["role"], "sys")
            sys_tags = [s["tag"] for s in data["messages"][0]["segments"]]
            self.assertEqual(sys_tags, ["prompt_preset.main", "prompt_preset.before_char", "persona",
                                        "prompt_preset.after_char", "memory_index"])
            roles = {m["role"] for m in data["messages"]}
            self.assertEqual(roles, {"sys", "user", "bot"})
            latest = data["messages"][-1]
            self.assertEqual(latest["role"], "user")
            latest_tags = [s["tag"] for s in latest["segments"]]
            self.assertIn("prompt_preset.depth0", latest_tags)
            self.assertIn("speaker_memory", latest_tags)
            self.assertEqual(latest_tags[-1], "user_message")

            # edit persona name and content
            r_edit = await self.client.patch(url, json={"persona_name": "小橘改版", "content": "你是{{char}}，橘貓店長。"})
            self.assertEqual(r_edit.status_code, 200, r_edit.text)
            self.assertEqual(r_edit.json()["persona"]["name"], "小橘改版")
            self.assertEqual(r_edit.json()["persona"]["content"], "你是{{char}}，橘貓店長。")
            self.assertEqual(self.state.db.get_persona_no_check(self.pid).persona_name, "小橘改版")
        finally:
            if saved_preset is None:
                config_loader.config_toml.pop("prompt_preset", None)
            else:
                config_loader.config_toml["prompt_preset"] = saved_preset


class TestStandaloneStoreAndBridge(unittest.IsolatedAsyncioTestCase):
    """Decoupled architecture: standalone MemoryStore (no bot) + Bot <-> WebUI HTTP bridge."""

    async def asyncSetUp(self):
        self._saved_config = copy.deepcopy(config_loader.config_toml)
        self._tmp = tempfile.TemporaryDirectory()
        path = Path(self._tmp.name) / "standalone.db"
        self.pid, _admin = seed_test_persona.seed(path)
        self.runtime_holder: dict[str, WebRuntime] = {}
        self.store = MemoryStore(
            db_path=str(path),
            bot_status_getter=lambda: self.runtime_holder["rt"].bot_status if "rt" in self.runtime_holder else {},
        )
        seed_test_persona.add_memory_history(self.store.db, self.pid)
        self.app, self.runtime = _app(state=self.store, window=60.0)
        self.runtime_holder["rt"] = self.runtime
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=BASE)

    async def asyncTearDown(self):
        await self.client.aclose()
        self.store.close()
        self._tmp.cleanup()
        config_loader.config_toml.clear()
        config_loader.config_toml.update(self._saved_config)

    async def test_standalone_store_serves_memory_editor_and_health_without_bot(self):
        status_data = (await self.client.get("/api/status")).json()
        self.assertEqual((status_data["ready"], status_data["bot_connected"]), (True, False))

        detail = (await self.client.get(f"/api/memory/personas/{self.pid}")).json()
        self.assertEqual([p["label"] for p in detail["pages"]], ["共用（頻道）", "小明"])
        ming = detail["pages"][1]
        r_edit = await self.client.put(
            f"/api/memory/personas/{self.pid}/pages/{ming['page_uid']}",
            json={"content": "# 小明：離線手動修改\n- 芒果過敏", "expected_version": ming["version"]},
        )
        self.assertEqual(r_edit.status_code, 200)
        self.assertEqual(r_edit.json()["version"], 3)

        hits = (await self.client.get(f"/api/memory/personas/{self.pid}/search", params={"q": "芒果"})).json()
        self.assertIn("芒果", hits["formatted"])

        health = (await self.client.get("/api/health")).json()
        self.assertTrue(health["ready"])

    async def test_moderation_bypasses_when_webui_unreachable(self):
        def _refuse(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("webui offline")

        offline_client = httpx.AsyncClient(transport=httpx.MockTransport(_refuse), base_url=BASE)
        mgr = RemotePendingMessageManager(BASE, client=offline_client)
        msg = PendingMessage(uid="m1", user_id=1, user_display_name="小明", input_msg="hi", content="原文")
        result = await mgr.moderate(msg)
        self.assertEqual((result._action_state, result.content), (ActionState.COMPLETED, "原文"))
        await offline_client.aclose()

    async def test_moderation_bypasses_immediately_when_no_browser_tabs_connected(self):
        # WebUI is running with a 60 s window, but zero sockets on /ws -> returns instantly.
        mgr = RemotePendingMessageManager(BASE, client=self.client)
        msg = PendingMessage(uid="m2", user_id=1, user_display_name="小明", input_msg="hi", content="秒發內容")
        result = await asyncio.wait_for(mgr.moderate(msg), timeout=1.0)
        self.assertEqual((result._action_state, result.content), (ActionState.COMPLETED, "秒發內容"))
        self.assertEqual(self.runtime.pending.get_all(), [])

    async def test_moderation_holds_and_applies_edit_or_reject_when_browser_connected(self):
        browser = _Socket()
        self.runtime.hub.sockets.add(browser)
        mgr = RemotePendingMessageManager(BASE, client=self.client)

        # 1. Edit + Send Now
        msg1 = PendingMessage(uid="m3", user_id=1, user_display_name="小明", input_msg="hi", content="初稿")
        task1 = asyncio.create_task(mgr.moderate(msg1))
        for _ in range(30):
            if self.runtime.pending.get_all():
                break
            await asyncio.sleep(0.01)
        self.assertEqual(len(self.runtime.pending.get_all()), 1)
        await self.client.post("/action/submit_edit", json={"msg_id": "m3", "new_content": "改完的稿"})
        await self.client.post("/action/send", params={"msg_id": "m3"})
        res1 = await asyncio.wait_for(task1, timeout=1.0)
        self.assertEqual((res1._action_state, res1.content), (ActionState.COMPLETED, "改完的稿"))

        # 2. Reject
        msg2 = PendingMessage(uid="m4", user_id=1, user_display_name="小明", input_msg="hi", content="不該發")
        task2 = asyncio.create_task(mgr.moderate(msg2))
        for _ in range(30):
            if self.runtime.pending.get_all():
                break
            await asyncio.sleep(0.01)
        await self.client.post("/action/reject", params={"msg_id": "m4"})
        res2 = await asyncio.wait_for(task2, timeout=1.0)
        self.assertEqual(res2._action_state, ActionState.REJECTED)

    async def test_moderation_fails_closed_when_webui_drops_mid_request(self):
        def _drop(_request: httpx.Request) -> httpx.Response:
            raise httpx.RemoteProtocolError("server restarted mid-hold")

        drop_client = httpx.AsyncClient(transport=httpx.MockTransport(_drop), base_url=BASE)
        mgr = RemotePendingMessageManager(BASE, client=drop_client)
        msg = PendingMessage(uid="m5", user_id=1, user_display_name="小明", input_msg="hi", content="被按暫停的話")
        result = await mgr.moderate(msg)
        self.assertEqual(result._action_state, ActionState.REJECTED)
        await drop_client.aclose()

    async def test_trace_and_bot_status_bridge(self):
        browser = _Socket()
        self.runtime.hub.sockets.add(browser)
        bot_traces = TraceRecorder(limit=50)
        bridge = WebUIBridge(BASE, moderate_client=self.client, event_client=self.client)
        bridge.attach(bot_traces)

        trace = bot_traces.start("t-remote-1", persona_uid=self.pid, persona_name="小橘（測試）",
                                 user_uid=1001, user_name="小明", message="芒果好吃嗎")
        trace.set_phase("LLM request 1")
        trace.add_request("chat", "fake", "fake-model", {"prompt_tokens": 100, "cached_tokens": 75}, 0.4)
        trace.add_tool_call("search_memory", {"query": "芒果"}, "- 小明對芒果過敏")
        bot_traces.finish(trace, "ok", reply="你對芒果過敏喔")
        await bridge.drain()
        if self.runtime.hub._tasks:
            await asyncio.gather(*list(self.runtime.hub._tasks))

        listed = (await self.client.get("/api/traces")).json()
        self.assertEqual([t["trace_id"] for t in listed["traces"]], ["t-remote-1"])
        detail = (await self.client.get("/api/traces/t-remote-1")).json()
        self.assertEqual(detail["tool_call_list"][0]["name"], "search_memory")
        self.assertIn("trace", [m["type"] for m in browser.messages()])

        # Push bot status (active model + dreaming persona) and verify health + memory endpoints see it
        await self.client.post("/internal/bot_status", json={
            "main_model": "live-override-model", "main_provider": "fake",
            "dreaming_personas": [self.pid], "backoff_personas": [],
        })
        status_data = (await self.client.get("/api/status")).json()
        self.assertEqual((status_data["bot_connected"], status_data["main_model"]), (True, "live-override-model"))
        health = (await self.client.get("/api/health")).json()
        self.assertAlmostEqual(health["chat_cache_hit_1h"], 0.75)
        [persona] = (await self.client.get("/api/memory/personas")).json()
        self.assertTrue(persona["dream"]["dreaming"])
        await bridge.close()

    async def test_internal_token_guard(self):
        config_loader.config_toml.setdefault("webui", {})["internal_token"] = "s3cr3t"
        r_no = await self.client.post("/internal/bot_status", json={"main_model": "x"})
        self.assertEqual(r_no.status_code, 403)
        r_bad = await self.client.post("/internal/bot_status", json={"main_model": "x"},
                                       headers={"X-Internal-Token": "wrong"})
        self.assertEqual(r_bad.status_code, 403)
        r_ok = await self.client.post("/internal/bot_status", json={"main_model": "x"},
                                      headers={"X-Internal-Token": "s3cr3t"})
        self.assertEqual(r_ok.status_code, 200)


# What the standalone WebUI must start and run without (GEMINI.md section 4), and what each one is.
BOT_ONLY_MODULES = {
    "discord": "discord.py",
    "openai": "openai",
    "helper_func.llm_agent_API": "LLMAPI",
    "helper_func.jev_API": "JevAPI",
}
# Runs in a new Python process: this one has long since loaded all of them. argv: the modules as JSON, then
# run_webui.py's own arguments. Instead of listening on a port, "serving" sends the requests the four pages send.
WEBUI_WITHOUT_BOT_MODULES = """
import json, os, sys, traceback

root = os.environ["PYTHONPATH"] + os.sep
names = json.loads(sys.argv.pop(1))
attempts = {}  # also catches an import that somebody wraps in try/except

class Blocker:
    def find_spec(self, name, path=None, target=None):
        for blocked, label in names.items():
            if name == blocked or name.startswith(blocked + "."):
                chain = [f"{f.filename.removeprefix(root)}:{f.lineno}" for f in traceback.extract_stack()
                         if f.filename.startswith(root) and "site-packages" not in f.filename]
                attempts.setdefault(f"{label} ({blocked})", " -> ".join(chain))
                raise ModuleNotFoundError(f"{name} is blocked in this test", name=name)
        return None

sys.meta_path.insert(0, Blocker())

async def visit_pages(server):
    transport = httpx.ASGITransport(app=server.config.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        async def call(method, url, **kwargs):
            response = await client.request(method, url, **kwargs)
            assert response.status_code == 200, f"{method} {url}: {response.status_code} {response.text}"
            return response
        for url in ("/", "/api/status", "/api/health", "/api/traces", "/api/feeds", "/api/milestones"):
            await call("GET", url)
        await call("GET", "/api/milestones/search", params={"q": "test"})
        [persona] = (await call("GET", "/api/memory/personas")).json()
        memory = f"/api/memory/personas/{persona['uid']}"
        await call("GET", memory)
        found = (await call("GET", memory + "/search", params={"q": "芒果 過敏", "speaker_uid": "1001"})).json()
        assert found["hits"], "the search test found nothing"
        await call("POST", memory + "/preview_prompt", json={"speaker_uid": "1001"})
    print("PAGES OK")

try:
    import httpx
    import run_webui
    run_webui.uvicorn.Server.serve = visit_pages
    run_webui.main()
finally:
    for module, chain in attempts.items():
        print(f"The WebUI tried to load {module}. Import chain: {chain}", file=sys.stderr)
sys.exit(1 if attempts else 0)
"""


class TestRunsWithoutBotModules(unittest.TestCase):
    def test_blocked_modules_exist(self):  # after a rename the test below would block nothing and always pass
        for module in BOT_ONLY_MODULES:
            with self.subTest(module):
                self.assertIsNotNone(importlib.util.find_spec(module))

    def test_run_webui_never_loads_a_bot_only_module(self):
        root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "synthetic.db"
            seed_test_persona.seed(db)
            result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
                [sys.executable, "-c", WEBUI_WITHOUT_BOT_MODULES, json.dumps(BOT_ONLY_MODULES),
                 "--db", str(db), "--milestones-db", str(Path(tmp) / "milestones.db")],
                cwd=tmp,  # no config/config.toml there, so the real one is never read
                env={**os.environ, "PYTHONPATH": str(root), "PYTHONIOENCODING": "utf-8"},
                capture_output=True, encoding="utf-8", timeout=120, check=False,
            )
        self.assertEqual(result.returncode, 0, f"run_webui.py failed without the bot's modules:\n{result.stderr}")
        self.assertIn("PAGES OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
