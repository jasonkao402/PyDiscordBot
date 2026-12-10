"""RSS feeds: parsing, the public-address guard, conditional fetching, storage and news in search_memory.

Offline: HTTP goes through httpx.MockTransport and URLs use IP literals, so nothing resolves or connects.
    python -m unittest tests.test_rss
"""
from __future__ import annotations

import unittest

import httpx

import config_loader
from tests import fake_config

fake_config.install()

from helper_func import rss_feed  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.chat_context_manager import ChatContextManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.long_term_memory import DEFAULT_MEMORY_RULES, format_hits  # ruff: ignore[module-import-not-at-top-of-file]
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

    async def test_refresh_stores_new_items_once_and_keeps_errors_per_feed(self):
        db = PersonaDatabase(":memory:")
        client = _transport({PUBLIC: httpx.Response(200, content=RSS)})
        status = await rss_feed.refresh_feeds(db, client=client)
        self.assertEqual(status["Game news"], "2 new of 2")
        self.assertTrue(status["Private"].startswith("error"))  # 404 for that feed; the other one still worked
        self.assertIn("404", db.get_feed_state("Private").last_error)
        client = _transport({PUBLIC: httpx.Response(200, content=RSS)})
        self.assertEqual((await rss_feed.refresh_feeds(db, client=client))["Game news"], "0 new of 2")
        self.assertEqual(len(db.list_feed_items(["Game news"])), 2)
        self.assertEqual(db.purge_feed_items("2999-01-01"), 2)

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


if __name__ == "__main__":
    unittest.main()
