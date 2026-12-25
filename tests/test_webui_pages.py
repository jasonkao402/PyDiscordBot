"""The RSS and milestones pages of the dashboard: the API, and what personas see afterwards.

Offline: fake config, synthetic databases, no Discord, no network.
    python -m unittest tests.test_webui_pages
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import config_loader
from tests import fake_config

fake_config.install()

from fastapi.testclient import TestClient  # ruff: ignore[module-import-not-at-top-of-file]

from helper_func.chat_context_manager import ChatContextManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.milestone import Milestone  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.milestone_db import MilestoneDatabase, read_milestones  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.moderation import PendingMessageManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.proactive import news_reasons  # ruff: ignore[module-import-not-at-top-of-file]
from webui.app import create_app  # ruff: ignore[module-import-not-at-top-of-file]
from webui.runtime import WebRuntime  # ruff: ignore[module-import-not-at-top-of-file]

BASE = "http://localhost"
EVIL = {"origin": "http://evil.example"}
XSS = "<img src=x onerror=alert(1)> **粗體**"
NOW = datetime.now(UTC)


def _days_ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat(timespec="seconds")


def _row(guid: str, title: str, published_at: str | None = None) -> tuple[str, str, str, str, str | None]:
    return guid, title, f"{title}的摘要", f"https://news.example/{guid}", published_at


def _client(state: ChatContextManager | None, milestones_db: str = "/nonexistent/milestones.db") -> TestClient:
    runtime = WebRuntime(pending=PendingMessageManager(), get_state=lambda: state, milestones_db=milestones_db)
    return TestClient(create_app(runtime), base_url=BASE)


class TestFeedsApi(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fake_config.install()
        config_loader.config_toml["rss"] = {"enabled": True, "retention_days": 14, "feed": [
            {"name": "遊戲", "url": "http://8.8.8.8/a"},
            {"name": "私人", "url": "http://8.8.8.8/b", "personas": [999]},
        ]}
        self.state = ChatContextManager(db_path=":memory:")
        self.db = self.state.db
        pid = self.db.create_persona("哈基亞", "你是貓娘女僕。", 1, True)
        self.persona = self.db.get_persona_no_check(pid)
        self.rows = [_row("g1", "FF14 版本更新", _days_ago(1)), _row("g2", "魔物獵人聯動", _days_ago(2))]
        self.db.add_feed_items("遊戲", self.rows)
        self.db.add_feed_items("私人", [_row("p1", XSS)])
        self.client = _client(self.state)
        self.uid = next(i.item_uid for i in self.db.list_feed_items() if i.guid == "g1")

    async def asyncTearDown(self):
        await self.state.cleanup()
        fake_config.install()

    def _titles(self, query: str = "") -> list[str]:
        return [i["title"] for i in self.client.get(f"/api/feeds{query}").json()["items"]]

    def _found(self, query: str) -> str:
        return "\n".join(hit.doc.text for hit in self.state.search_memory(self.persona, query, top_k=10))

    def _patch(self, body: dict, uid: int | None = None, status: int = 200) -> dict:
        r = self.client.patch(f"/api/feeds/items/{uid or self.uid}", json=body)
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def test_list_filters_and_pages(self):
        self.assertEqual(self._titles(), [XSS, "FF14 版本更新", "魔物獵人聯動"])  # newest first, text untouched
        self.assertEqual(self._titles("?feed=遊戲"), ["FF14 版本更新", "魔物獵人聯動"])
        self._patch({"state": "expired"})
        self.assertEqual(self._titles("?state=expired"), ["FF14 版本更新"])
        self.assertEqual(self._titles("?feed=遊戲&state=active"), ["魔物獵人聯動"])
        self.assertEqual(self.client.get("/api/feeds?state=deleted").status_code, 422)

        self.db.add_feed_items("遊戲", [_row(f"n{i}", f"第{i}則", _days_ago(3)) for i in range(150)])
        first = self.client.get("/api/feeds").json()
        second = self.client.get("/api/feeds?offset=100").json()
        self.assertEqual((len(first["items"]), len(second["items"]), first["total"]), (100, 53, 153))
        self.assertEqual(len({i["uid"] for i in first["items"] + second["items"]}), 153)

    def test_edits_reach_search_and_survive_a_refetch(self):
        self.assertIn("FF14 版本更新", self._found("FF14 版本更新"))
        item = self._patch({"title": " 水晶\n塔 重製 ", "summary": "全新 摘要", "link": "http://x.example/1", "date": "2026-12-20"})
        self.assertEqual((item["title"], item["summary"], item["link"], item["date"], item["edited"]),
                         ("水晶 塔 重製", "全新 摘要", "http://x.example/1", "2026-12-20", True))
        self.db.add_feed_items("遊戲", self.rows)
        self.assertIn("水晶 塔 重製", self._found("水晶 塔 重製"))
        self.assertNotIn("版本更新", self._found("FF14 版本更新"))
        cleared = self._patch({"date": "", "summary": "", "link": ""})
        self.assertEqual((cleared["dated"], cleared["summary"], cleared["link"]), (False, "", ""))
        self.assertEqual(cleared["title"], "水晶 塔 重製")  # fields that were not sent stay

    def test_expired_news_is_hidden_until_restored(self):
        def reasons() -> list[str]:
            news = news_reasons(self.db.list_feed_items(["遊戲"]), "FF14", NOW.date(), min_score=0.1)
            return [reason.label for reason in news]

        self.assertEqual(reasons(), ["新聞「FF14 版本更新」"])
        expired = self._patch({"state": "expired"})
        self.assertEqual((expired["state"], expired["edited"]), ("expired", False))
        self.assertNotIn("FF14", self._found("FF14 版本更新"))
        self.assertEqual(reasons(), [])
        self.assertIn("FF14 版本更新", self._titles())
        self._patch({"state": "active"})
        self.assertIn("FF14 版本更新", self._found("FF14 版本更新"))
        self.assertEqual(len(reasons()), 1)

    def test_search_probe_finds_what_the_persona_may_see(self):
        def news(query: str) -> list[str]:
            r = self.client.get(f"/api/memory/personas/{self.persona.uid}/search", params={"q": query, "k": 20})
            self.assertEqual(r.status_code, 200, r.text)
            return [hit["text"].split(" — ")[0] for hit in r.json()["hits"] if hit["kind"] == "news"]

        self.assertEqual(news("FF14 版本更新"), ["FF14 版本更新"])
        self.assertEqual(news("粗體"), [])  # in the feed that only another persona sees
        self._patch({"title": "水晶塔重製"})
        self.assertEqual(news("水晶塔"), ["水晶塔重製"])
        self._patch({"state": "expired"})
        self.assertEqual(news("水晶塔"), [])
        self.assertEqual(news("魔物獵人"), ["魔物獵人聯動"])
        config_loader.config_toml["rss"]["enabled"] = False
        self.assertEqual(news("魔物獵人"), [])

    def test_delete_is_final(self):
        self.assertEqual(self.client.delete(f"/api/feeds/items/{self.uid}").status_code, 200)
        self.db.add_feed_items("遊戲", self.rows)
        self.assertEqual(self._titles("?feed=遊戲"), ["魔物獵人聯動"])
        self.assertNotIn("FF14", self._found("FF14 版本更新"))
        self._patch({"title": "x"}, status=404)
        self.assertEqual(self.client.delete(f"/api/feeds/items/{self.uid}").status_code, 404)

    def test_adding_by_hand_follows_the_feeds_visibility(self):
        for feed, visible in (("遊戲", True), ("私人", False)):
            r = self.client.post("/api/feeds/items", json={"feed_name": feed, "title": f"寶可夢{feed}展"})
            self.assertEqual((r.status_code, r.json()["manual"]), (200, True))
            self.assertEqual(f"寶可夢{feed}展" in self._found("寶可夢"), visible)
        r = self.client.post("/api/feeds/items", json={"feed_name": "沒有這個", "title": "x"})
        self.assertEqual((r.status_code, r.json()["detail"]), (422, "請選一個 config.toml 裡現有的來源"))

    def test_bad_input_changes_nothing(self):
        before = self.client.get("/api/feeds").json()["items"]
        bad = [("title", " \n "), ("title", "長" * 201), ("summary", "長" * 501), ("date", "2026-13-01"), ("date", "昨天"),
               ("link", "javascript:alert(1)"), ("link", "ftp://a.example/x"), ("link", "news.example/1"), ("link", "https://"), ("link", "http://[x"),
               ("link", "https://a.example/ b"), ("link", "https://a.example/" + "x" * 1000)]
        for field, value in bad:
            with self.subTest(field=field, value=value[:20]):
                self.assertIsInstance(self._patch({field: value}, status=422)["detail"], str)  # the page shows it
                body = {"feed_name": "遊戲", "title": "好標題", field: value}
                self.assertEqual(self.client.post("/api/feeds/items", json=body).status_code, 422)
        self.assertEqual(self.client.get("/api/feeds").json()["items"], before)
        self._patch({"title": "長" * 200, "summary": "長" * 500 + "…"})  # what the fetcher itself may store

    def test_writes_need_the_same_origin_and_reading_writes_nothing(self):
        path = f"/api/feeds/items/{self.uid}"
        for method, url, body in (("POST", "/api/feeds/items", {"feed_name": "遊戲", "title": "x"}),
                                  ("PATCH", path, {"title": "x"}), ("DELETE", path, None)):
            self.assertEqual(self.client.request(method, url, json=body, headers=EVIL).status_code, 403, method)
        changes = self.db._conn.total_changes
        self.client.get("/api/feeds?feed=遊戲&state=active")
        self.assertEqual(self.db._conn.total_changes, changes)
        self.assertEqual(len(self._titles()), 3)

    def test_rss_off_or_without_feeds_still_lists_and_edits(self):
        config_loader.config_toml["rss"] = {"enabled": False}
        data = self.client.get("/api/feeds").json()
        self.assertEqual((data["enabled"], data["feeds"], data["old_feeds"], data["total"]), (False, [], ["私人", "遊戲"], 3))
        self._patch({"state": "expired"})
        del config_loader.config_toml["rss"]
        self.assertEqual(self.client.get("/api/feeds").json()["total"], 3)

    def test_starting_bot_is_reported(self):
        self.assertEqual(_client(None).get("/api/feeds").status_code, 503)


class TestMilestonesApi(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "milestones.db"
        self.client = _client(None, str(self.path))  # no chat state at all: this page doesn't need the bot

    def _get(self, query: str = "") -> dict:
        r = self.client.get(f"/api/milestones{query}")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    @staticmethod
    def _record(db: MilestoneDatabase, number: int, project: str, summary: str = "完成") -> None:
        # 2026-12-24 17:00 UTC is already the 25th in Taiwan
        sent = int(datetime(2026, 12, 24, 17, tzinfo=UTC).timestamp() * 1000) - 1420070400000
        db.record(Milestone(event_id=f"e{number}", project=project, summary=summary, announce=False, created_at=""),
                  (sent + number) << 22, "laptop")

    def test_no_database_is_not_created(self):
        self.assertEqual(self._get()["status"], "missing")
        self.assertFalse(self.path.exists())

    def test_search_covers_every_milestone(self):
        db = MilestoneDatabase(str(self.path))
        self._record(db, 0, "記帳工具", "可以匯出 CSV 報表")
        for number in range(1, 251):
            self._record(db, number, "甲", f"第{number}筆")
        self._record(db, 251, "報表產生器", "完成")
        db.close()

        def search(query: str) -> list[str]:
            return [hit["project"] for hit in self._get(f"/search?q={query}")["hits"]]

        self.assertNotIn("記帳工具", [i["project"] for i in self._get()["items"]])  # older than the newest 200
        self.assertEqual(search("csv"), ["記帳工具"])
        self.assertEqual(search("記帳"), ["記帳工具"])
        self.assertEqual(search("報表"), ["記帳工具", "報表產生器"])  # a match in the summary counts more
        self.assertEqual(search("企鵝"), [])
        self.assertEqual(self._get("/search?q=甲")["total"], 252)
        self.assertEqual(len(search("甲")), 20)
        self.assertEqual(self.client.get("/api/milestones/search?q=").status_code, 422)

    def test_search_without_a_usable_database(self):
        data = self._get("/search?q=x")
        self.assertEqual((data["status"], data["hits"], self.path.exists()), ("missing", [], False))
        self.path.write_bytes(b"not a database" * 100)
        data = self._get("/search?q=x")
        self.assertEqual((data["status"], data["hits"], bool(data["error"])), ("unreadable", [], True))

    def test_a_broken_file_is_reported(self):
        self.path.write_bytes(b"not a database" * 100)
        data = self._get()
        self.assertEqual(data["status"], "unreadable")
        self.assertTrue(data["error"])

    def test_reads_while_the_bot_writes_and_after_it_stopped(self):
        db = MilestoneDatabase(str(self.path))
        self.assertEqual((self._get()["status"], self._get()["items"]), ("ok", []))
        self._record(db, 1, "甲")
        self.assertEqual(len(self._get()["items"]), 1)
        db._conn.execute("BEGIN IMMEDIATE")  # the bot is in the middle of storing one
        self._record(db, 2, "甲")
        self.assertEqual(len(self._get()["items"]), 1)
        db._conn.execute("COMMIT")
        self.assertEqual(len(self._get()["items"]), 2)
        db.close()
        self.assertEqual(len(self._get()["items"]), 2)

    def test_totals_and_list_come_from_the_same_moment(self):
        db = MilestoneDatabase(str(self.path))
        self.addCleanup(db.close)
        self._record(db, 1, "甲")
        record, connect = self._record, sqlite3.connect

        class BotStoresOneAfterTheTotals(sqlite3.Connection):
            def execute(self, sql: str, *args: tuple) -> sqlite3.Cursor:
                cursor = super().execute(sql, *args)
                if "COUNT(*)" in sql:
                    record(db, 2, "乙")
                return cursor

        with mock.patch("helper_func.milestone_db.sqlite3.connect",
                        lambda *args, **kwargs: connect(*args, factory=BotStoresOneAfterTheTotals, **kwargs)):
            before = read_milestones(str(self.path))
        after = read_milestones(str(self.path))
        self.assertEqual(([p.project for p in before.projects], [i.project for i in before.items]), (["甲"], ["甲"]))
        self.assertEqual(([p.project for p in after.projects], [i.project for i in after.items]), (["乙", "甲"], ["乙", "甲"]))

    def test_newest_200_with_totals_per_project(self):
        db = MilestoneDatabase(str(self.path))
        for number in range(250):
            self._record(db, number, "甲" if number % 5 else "乙", XSS if number == 249 else f"第{number}筆")
        db.close()
        data = self._get()
        self.assertEqual(len(data["items"]), 200)
        self.assertEqual(data["items"][0]["summary"], XSS)
        self.assertEqual(data["items"][0]["sent_at"][:16], "2026-12-25T01:00")
        self.assertEqual(data["items"][-1]["summary"], "第50筆")
        self.assertIsInstance(data["items"][0]["message_id"], str)
        self.assertEqual([(p["project"], p["count"], p["last_at"][:10]) for p in data["projects"]],
                         [("甲", 200, "2026-12-25"), ("乙", 50, "2026-12-25")])
        only = self._get("?project=乙")
        self.assertEqual((len(only["items"]), {i["project"] for i in only["items"]}, len(only["projects"])), (50, {"乙"}, 2))


if __name__ == "__main__":
    unittest.main()
