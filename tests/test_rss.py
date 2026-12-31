"""RSS feeds: parsing, the public-address guard, conditional fetching, storage and news in search_memory.

Offline: HTTP goes through httpx.MockTransport and URLs use IP literals, so nothing resolves or connects.
    python -m unittest tests.test_rss
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

import config_loader
from tests import fake_config

fake_config.install()

from helper_func import rss_feed  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.chat_context_manager import ChatContextManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.long_term_memory import DEFAULT_MEMORY_RULES, format_hits  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.helper_func import TWTZ, iso_timestamp  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.PersonaDatabase import PersonaDatabase  # ruff: ignore[module-import-not-at-top-of-file]

RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>Game news</title>
<item><title>FF14 7.5 &#x7248;&#x672c;&#x66f4;&#x65b0;</title><link>https://news.example/75</link>
<guid>ff14-75</guid><pubDate>Tue, 08 Dec 2026 10:00:00 GMT</pubDate>
<description>&lt;p&gt;New raid &lt;b&gt;Dawntrail&lt;/b&gt; tier&lt;/p&gt; and more</description></item>
<item><title></title><link>https://news.example/empty</link></item>
<item><title>No date item</title><link>https://news.example/nodate</link></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Blog</title>
<entry><title>Atom post</title><id>tag:blog,2026:1</id><link href="https://blog.example/1"/>
<updated>2026-12-09T08:00:00Z</updated><summary>Short summary</summary></entry>
</feed>"""

PUBLIC = "http://8.8.8.8/feed.xml"


def _transport(routes: dict[str, httpx.Response]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return routes.get(str(request.url), httpx.Response(404))
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestParsing(unittest.TestCase):
    def test_non_feeds_and_truncated_rss_raise_value_error(self):
        for body in (
            b"<html><body><h1>502 Bad Gateway</h1></body></html>",
            b"<!DOCTYPE html><html><body>Login required</body></html>",
            b"Bad Gateway", b'{"error":"blocked"}', b"", b"<error>unavailable</error>",
            b'<rss version="2.0"><channel><title>Broken',
        ):
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, r"\S"):
                rss_feed.parse_feed(body)

    def test_empty_feeds_and_recoverable_xml_are_accepted(self):
        for body in (
            b'<rss version="2.0"><channel><title>Empty</title></channel></rss>',
            b'<feed xmlns="http://www.w3.org/2005/Atom"><title>Empty</title></feed>',
            (b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/">'
             b'<channel rdf:about="https://example.org/"><title>Empty</title></channel></rdf:RDF>'),
        ):
            with self.subTest(body=body):
                self.assertEqual(rss_feed.parse_feed(body), [])
        sloppy = (b'<rss version="2.0"><channel><title>Health & Fitness</title>'
                  b'<item><title>News</title></item></channel></rss>')
        self.assertEqual([item.title for item in rss_feed.parse_feed(sloppy)], ["News"])

    def test_rss_and_atom_become_plain_text_items(self):
        items = rss_feed.parse_feed(RSS)
        self.assertEqual([i.title for i in items], ["FF14 7.5 版本更新", "No date item"])  # untitled item skipped
        first = items[0]
        self.assertEqual((first.guid, first.link), ("ff14-75", "https://news.example/75"))
        self.assertEqual(first.summary, "New raid Dawntrail tier and more")
        self.assertEqual(first.published_at, "2026-12-08T10:00:00+00:00")
        self.assertIsNone(items[1].published_at)
        self.assertEqual(items[1].guid, "https://news.example/nodate")  # no guid: the link identifies it
        atom = rss_feed.parse_feed(ATOM)[0]
        self.assertEqual((atom.title, atom.guid, atom.summary), ("Atom post", "tag:blog,2026:1", "Short summary"))

    def test_text_is_clipped(self):
        self.assertEqual(rss_feed.plain_text("<b>abc</b>   def", 5), "abc d…")


class TestFetching(unittest.IsolatedAsyncioTestCase):
    async def test_non_public_and_non_http_urls_are_refused(self):
        for url in ("http://127.0.0.1/x", "http://10.0.0.5/x", "http://[::1]/x", "http://169.254.169.254/latest",
                    "file:///etc/passwd", "ftp://8.8.8.8/x"):
            with self.assertRaises(rss_feed.UnsafeURLError, msg=url):
                await rss_feed.assert_public_url(url)
        await rss_feed.assert_public_url(PUBLIC)

    async def test_redirect_to_a_private_address_is_refused(self):
        client = _transport({PUBLIC: httpx.Response(302, headers={"location": "http://127.0.0.1:8070/internal/x"})})
        with self.assertRaises(rss_feed.UnsafeURLError):
            await rss_feed.fetch_feed(client, PUBLIC)

    async def test_conditional_get_and_size_limit(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(request.headers)
            if request.headers.get("if-none-match") == '"v1"':
                return httpx.Response(304)
            return httpx.Response(200, content=RSS, headers={"etag": '"v1"'})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        first = await rss_feed.fetch_feed(client, PUBLIC)
        self.assertEqual((len(first.items), first.etag), (2, '"v1"'))
        second = await rss_feed.fetch_feed(client, PUBLIC, etag='"v1"')
        self.assertTrue(second.not_modified)
        with self.assertRaises(ValueError):
            await rss_feed.fetch_feed(client, PUBLIC, max_bytes=100)


class TestStorageAndSearch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fake_config.install()
        config_loader.config_toml["rss"] = {"enabled": True, "feed": [
            {"name": "Game news", "url": PUBLIC},
            {"name": "Private", "url": "http://8.8.4.4/feed.xml", "personas": [999]},
        ]}

    def tearDown(self):
        fake_config.install()

    async def test_html_errors_preserve_validators_and_do_not_block_other_feeds(self):
        db = PersonaDatabase(":memory:")
        self.addCleanup(db._conn.close)
        previous = ('"v1"', "Tue, 08 Dec 2026 10:00:00 GMT")
        db.set_feed_state("known", etag=previous[0], last_modified=previous[1], error=None)
        feeds = [rss_feed.FeedConfig(name, f"{PUBLIC}/{name}") for name in ("new", "known", "good")]
        routes = {
            feed.url: httpx.Response(200, content=b"<html><body>Login required</body></html>",
                                     headers={"ETag": '"login"', "Last-Modified": "Wed, 09 Dec 2026 01:00:00 GMT"})
            for feed in feeds[:2]
        }
        routes[feeds[2].url] = httpx.Response(200, content=RSS, headers={"Content-Type": "text/html"})
        now = datetime(2026, 12, 9, 9, tzinfo=TWTZ)
        status = await rss_feed.refresh_feeds(db, feeds, _transport(routes), now)
        for name, validators in (("new", (None, None)), ("known", previous)):
            with self.subTest(name=name):
                state = db.get_feed_state(name)
                self.assertTrue(status[name].startswith("error:"))
                self.assertTrue(state.last_error)
                self.assertEqual((state.etag, state.last_modified), validators)
                self.assertEqual(db.list_feed_items([name]), [])
        self.assertEqual(status["good"], "2 new of 2")
        self.assertIsNone(db.get_feed_state("good").last_error)
        self.assertTrue(db.get_feed_state("good").last_fetched_at.endswith("+08:00"))
        self.assertEqual({i.fetched_at for i in db.list_feed_items(["good"])}, {"2026-12-09T01:00:00+00:00"})

    async def test_refresh_stores_new_items_once_and_keeps_errors_per_feed(self):
        db = PersonaDatabase(":memory:")
        client = _transport({PUBLIC: httpx.Response(200, content=RSS)})
        now = datetime(2026, 12, 9, tzinfo=UTC)  # the day after the dated item in RSS
        status = await rss_feed.refresh_feeds(db, client=client, now=now)
        self.assertEqual(status["Game news"], "2 new of 2")
        self.assertTrue(status["Private"].startswith("error"))  # 404 for that feed; the other one still worked
        self.assertIn("404", db.get_feed_state("Private").last_error)
        client = _transport({PUBLIC: httpx.Response(200, content=RSS)})
        self.assertEqual((await rss_feed.refresh_feeds(db, client=client, now=now))["Game news"], "0 new of 2")
        self.assertEqual(len(db.list_feed_items(["Game news"])), 2)
        self.assertEqual(db.purge_feed_items("2999-01-01"), 2)

    async def test_expired_news_is_never_shown_and_never_comes_back(self):
        """A feed keeps listing an item for longer than retention_days, with or without a date."""
        state = ChatContextManager(db_path=":memory:")
        db = state.db
        self.addCleanup(db._conn.close)
        self.addAsyncCleanup(state.cleanup)
        pid = db.create_persona("哈基亞", "你是貓娘女僕。", 1, True)
        persona = db.get_persona_no_check(pid)
        seen_during_fetch = []

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) != PUBLIC:  # the second feed: what the first one just stored is already searchable
                seen_during_fetch.append([i.title for i in db.list_feed_items(["Game news"])])
                return httpx.Response(404)
            return httpx.Response(200, content=RSS)

        async def refresh(now: datetime) -> tuple[str, list[str]]:
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            status = await rss_feed.refresh_feeds(db, client=client, now=now)
            return status["Game news"], [i.title for i in db.list_feed_items(["Game news"])]

        stored = datetime(2026, 12, 24, tzinfo=UTC)
        self.assertEqual(await refresh(stored), ("1 new of 2", ["No date item"]))  # the dated one is already too old
        self.assertEqual(await refresh(stored + timedelta(days=13)), ("0 new of 2", ["No date item"]))
        expires = stored + timedelta(days=14)
        self.assertEqual(await refresh(expires - timedelta(minutes=30)), ("0 new of 2", ["No date item"]))
        self.assertIn("No date item", format_hits(state.search_memory(persona, "No date item")))
        self.assertEqual(await refresh(expires), ("0 new of 2", ["No date item"]))
        self.assertEqual(await refresh(expires + timedelta(minutes=30)), ("0 new of 2", []))
        self.assertEqual(state.search_memory(persona, "No date item"), [])
        for days in (15, 16, 40):
            self.assertEqual(await refresh(stored + timedelta(days=days)), ("0 new of 2", []), days)
        self.assertEqual(seen_during_fetch[:2], [["No date item"]] * 2)

    async def test_news_is_searchable_labelled_and_scoped_per_persona(self):
        self.assertEqual(rss_feed.feeds_for_persona(1), ["Game news"])
        self.assertEqual(rss_feed.feeds_for_persona(999), ["Game news", "Private"])
        self.assertIn("新聞", DEFAULT_MEMORY_RULES)

        state = ChatContextManager(db_path=":memory:")
        try:
            pid = state.db.create_persona("哈基亞", "你是貓娘女僕。", 1, True)
            persona = state.db.get_persona_no_check(pid)
            state.db.add_feed_items("Game news", [i.row() for i in rss_feed.parse_feed(RSS)])
            state.db.add_feed_items("Private", [("p1", "FF14 private leak", "", "", None)])
            hits = state.search_memory(persona, "FF14 版本更新")
            self.assertEqual(hits[0].doc.kind, "news")
            self.assertIn("[2026-12-08 · 新聞：Game news] FF14 7.5 版本更新 — New raid", format_hits(hits))
            self.assertNotIn("private leak", format_hits(state.search_memory(persona, "FF14", top_k=10)))

            config_loader.config_toml["rss"]["enabled"] = False  # RSS off: news is not searched at all
            self.assertEqual(state.search_memory(persona, "FF14 版本更新"), [])
        finally:
            await state.cleanup()


def _days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")


def _row(guid: str, title: str, published_at: str | None = None) -> tuple[str, str, str, str, str | None]:
    return guid, title, f"{title}的摘要", f"https://news.example/{guid}", published_at


class TestCuratedItems(unittest.TestCase):
    def test_default_and_manual_fetch_times_are_utc_but_shared_clock_stays_local(self):
        db = PersonaDatabase(":memory:")
        self.addCleanup(db._conn.close)
        db.add_feed_items("A", [_row("1", "RSS")])
        db.add_manual_feed_item("A", "Manual", "", "", None)
        items = db.list_feed_items()
        self.assertEqual(len(items), 2)
        for item in items:
            self.assertTrue(item.fetched_at.endswith("+00:00"), item.fetched_at)
        self.assertTrue(iso_timestamp().endswith("+08:00"))

    def test_legacy_offset_and_utc_items_sort_and_expire_by_instant(self):
        db = PersonaDatabase(":memory:")
        self.addCleanup(db._conn.close)
        # The legacy wall clock reads later, but its instant is an hour earlier.
        db._conn.execute(
            "INSERT INTO feed_items (feed_name, guid, title, fetched_at) VALUES ('A', 'old', 'Old', ?)",
            ("2026-12-01T08:00:00.000+08:00",),
        )
        db.add_feed_items("A", [_row("new", "New")], "2026-12-01T09:00:00+08:00")
        db.add_feed_items("A", [_row("tie", "Tie")], "2026-12-01T01:00:00+00:00")
        self.assertEqual([i.guid for i in db.list_feed_items()], ["tie", "new", "old"])
        self.assertEqual([i.guid for i in db.browse_feed_items()[0]], ["tie", "new", "old"])

        now = datetime(2026, 12, 15, 0, 30, tzinfo=UTC)
        self.assertEqual(db.purge_feed_items((now - timedelta(days=14)).isoformat()), 1)
        self.assertEqual(db.add_feed_items("A", [_row("old", "Old")]), 0)
        self.assertEqual([i.guid for i in db.list_feed_items()], ["tie", "new"])
        self.assertEqual(db.purge_feed_items("2026-12-01T01:00:00Z"), 0)
        self.assertEqual(db.purge_feed_items("2026-12-01T09:00:01+08:00"), 2)

    def test_an_old_database_keeps_every_item_as_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "old.db")
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute(
                    "CREATE TABLE feed_items (item_uid INTEGER PRIMARY KEY AUTOINCREMENT, feed_name TEXT NOT NULL, "
                    "guid TEXT NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', "
                    "link TEXT NOT NULL DEFAULT '', published_at TEXT DEFAULT NULL, fetched_at TEXT NOT NULL, "
                    "UNIQUE (feed_name, guid))")
                conn.executemany("INSERT INTO feed_items (feed_name, guid, title, fetched_at) VALUES ('A', ?, ?, ?)",
                                 [("1", "一", _days_ago(1)), ("2", "二", _days_ago(2))])
            for _ in range(2):  # the second start finds the columns already there
                db = PersonaDatabase(path)
                self.assertEqual([(i.title, i.state, i.edited) for i in db.list_feed_items()],
                                 [("一", "active", 0), ("二", "active", 0)])
                db._conn.close()

    def test_deleted_and_curated_items_never_come_back(self):
        db = PersonaDatabase(":memory:")
        rows = [_row("dated", "有日期", _days_ago(20)), _row("undated", "沒日期"), _row("edited", "舊標題", _days_ago(20)),
                _row("expired", "過期", _days_ago(20)), _row("plain", "沒動過", _days_ago(20))]
        db.add_feed_items("A", rows)
        items = {i.guid: i for i in db.list_feed_items()}
        db.delete_feed_item(items["dated"].item_uid)
        db.delete_feed_item(items["undated"].item_uid)
        items["edited"].title, items["edited"].edited = "新標題", 1
        items["expired"].state = "expired"
        db.update_feed_item(items["edited"])
        db.update_feed_item(items["expired"])
        db.add_feed_items("A", rows)
        self.assertEqual({i.title for i in db.list_feed_items()}, {"新標題", "沒動過"})

        for cutoff in (_days_ago(14), "2999-01-01"):  # the second one is past every date, also the undated item's
            db.purge_feed_items(cutoff)
            db.add_feed_items("A", rows)
            self.assertEqual({i.title for i in db.list_feed_items()}, {"沒動過"})
        self.assertEqual(db.browse_feed_items()[1], 1)

    def test_manual_items_are_purged_and_leave_nothing_behind(self):
        db = PersonaDatabase(":memory:")
        old = db.add_manual_feed_item("A", "舊", "", "", _days_ago(20))
        kept = db.add_manual_feed_item("A", "新", "", "", None)
        self.assertEqual(db.purge_feed_items(_days_ago(14)), 1)
        self.assertIsNone(db.get_feed_item(old))
        self.assertTrue(db.delete_feed_item(kept))
        self.assertFalse(db.delete_feed_item(kept))
        self.assertEqual(db._conn.execute("SELECT COUNT(*) FROM feed_items").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
