"""Milestones: the milestone.v1 check, storage, the backfill, the board and the announcements.

Offline: FakeChannel keeps its messages in memory, databases are :memory: or temp files.
    python -m unittest tests.test_milestones
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import tempfile
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.ext import commands

import config_loader
from tests import fake_config

fake_config.install()

from cog import milestones as cog_module  # ruff: ignore[module-import-not-at-top-of-file]
from cog.milestones import MilestonesCog  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func import milestone as ms  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.milestone_db import MilestoneDatabase, sent_at  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.helper_func import TWTZ  # ruff: ignore[module-import-not-at-top-of-file]

INGEST, BOARD, OTHER = 100, 200, 300
DESKTOP, STRANGER = 9001, 9999
BOT_USER = 1


def payload(project: str = "PyDiscordBot", summary: str = "看板完成", **changes) -> dict:
    return {"schema": "milestone.v1", "event_id": str(uuid.uuid4()), "project": project, "summary": summary,
            "announce": False, "created_at": "2026-12-23T20:37:00+08:00"} | changes


def as_content(data: object) -> str:
    """What emit_milestone.py puts in a message."""
    text = json.dumps(data, ensure_ascii=False, indent=1).replace("`", "\\u0060")
    return f"```json\n{text}\n```"


def http_error(cls: type[discord.HTTPException], status: int) -> discord.HTTPException:
    return cls(SimpleNamespace(status=status, reason="test"), "test")


class FakeMessage:
    def __init__(self, channel: FakeChannel, message_id: int, *, content: str = "", embed: discord.Embed | None = None,
                 webhook_id: int | None = None, author_id: int = BOT_USER):
        self.channel, self.id, self.content, self.embed = channel, message_id, content, embed
        self.webhook_id, self.pinned = webhook_id, False
        self.author = SimpleNamespace(id=author_id, bot=True)

    async def pin(self):
        if not self.channel.can_pin:
            raise http_error(discord.Forbidden, 403)
        self.pinned = True

    async def edit(self, *, embed: discord.Embed):
        await asyncio.sleep(0)
        if self.channel.edit_error:
            raise self.channel.edit_error
        if self.id not in self.channel.messages:
            raise http_error(discord.NotFound, 404)
        message = self.channel.messages[self.id]
        message.embed = embed
        self.channel.edits += 1
        return message


class FakeChannel(discord.abc.Messageable):
    next_number = 0

    def __init__(self, channel_id: int):
        self.id = channel_id
        self.messages: dict[int, FakeMessage] = {}
        self.sent: list[dict] = []
        self.edits = self.history_calls = self.reading = self.most_reading = 0
        self.can_pin = self.can_read_history = True
        self.send_error = self.edit_error = None
        self.on_history = lambda _index: None  # called before each message of the history
        self.guild = SimpleNamespace(me=object())

    async def _get_channel(self) -> FakeChannel:
        return self

    def permissions_for(self, _member: object):
        return discord.Permissions(read_message_history=self.can_read_history)

    def post(self, content: str = "", *, age: timedelta = timedelta(0), webhook_id: int | None = DESKTOP, **fields) -> FakeMessage:
        """A message appears in the channel. Ids carry the time, like Discord's."""
        FakeChannel.next_number += 1
        milliseconds = int((datetime.now(tz=UTC) - age).timestamp() * 1000) - 1420070400000
        message = FakeMessage(self, (milliseconds << 22) + FakeChannel.next_number, content=content,
                              webhook_id=webhook_id, author_id=webhook_id or 5, **fields)
        self.messages[message.id] = message
        return message

    async def send(self, content: str | None = None, *, embed: discord.Embed | None = None,
                   allowed_mentions: discord.AllowedMentions | None = None, suppress_embeds: bool = False,
                   nonce: int | None = None):
        if self.send_error:
            raise self.send_error
        self.sent.append({"content": content, "embed": embed, "mentions": allowed_mentions, "quiet": suppress_embeds,
                          "nonce": nonce})
        message = self.post(content or "", webhook_id=None, embed=embed)
        for _ in range(3):  # the message is already there while the answer is still on its way
            await asyncio.sleep(0)
        return message

    def get_partial_message(self, message_id: int):
        return FakeMessage(self, message_id)

    async def history(self, *, limit: int | None, after: discord.Object, oldest_first: bool):
        assert limit is None
        assert oldest_first
        self.history_calls += 1
        self.reading += 1
        self.most_reading = max(self.most_reading, self.reading)
        try:
            for index, message_id in enumerate(sorted(i for i in self.messages if i > after.id)):
                self.on_history(index)
                await asyncio.sleep(0)
                yield self.messages[message_id]
        finally:
            self.reading -= 1

    @property
    def announcements(self) -> list[str]:
        return [s["content"] for s in self.sent if s["embed"] is None]

    @property
    def boards(self) -> list[FakeMessage]:
        return [m for m in self.messages.values() if m.embed is not None]


class TestParse(unittest.TestCase):
    def reason(self, content: str) -> str:
        with self.assertRaises(ms.MilestoneError) as caught:
            ms.parse_milestone(content)
        return str(caught.exception)

    def test_a_message_of_the_sender(self):
        data = payload(summary="修好 `ops` parser", announce=True)
        content = as_content(data)
        self.assertEqual(content.count("`"), 6)  # only the code block's own
        self.assertEqual(ms.parse_milestone(content), ms.Milestone(
            data["event_id"], "PyDiscordBot", "修好 `ops` parser", True, data["created_at"]))

    def test_the_limits_are_inclusive(self):
        ms.parse_milestone(as_content(payload(project="p" * 60, summary="摘" * 200)))
        self.assertIn("61", self.reason(as_content(payload(project="p" * 61))))
        self.assertIn("201", self.reason(as_content(payload(summary="摘" * 201))))

    def test_one_event_written_in_two_ways_has_one_id(self):
        data = payload()
        upper = data | {"event_id": data["event_id"].upper()}
        self.assertEqual(ms.parse_milestone(as_content(data)), ms.parse_milestone(as_content(upper)))

    def test_bad_messages(self):
        good = payload()
        bad = {
            "plain text": "hello",
            "no code block": json.dumps(good),
            "text around the block": "hi " + as_content(good),
            "not JSON": "```json\n{oops\n```",
            "very deep JSON": "```json\n" + "[" * 1900 + "\n```",
            "not an object": as_content([good]),
            "other schema": as_content(good | {"schema": "milestone.v2"}),
            "event_id is not a uuid": as_content(good | {"event_id": "42"}),
            "event_id is not v4": as_content(good | {"event_id": str(uuid.uuid1())}),
            "event_id is a number": as_content(good | {"event_id": 42}),
            "announce is text": as_content(good | {"announce": "false"}),
            "created_at is not a time": as_content(good | {"created_at": "yesterday"}),
            "summary is a number": as_content(good | {"summary": 5}),
            "blank": as_content(good | {"summary": "   "}),
            "newline": as_content(good | {"summary": "a\nb"}),
            "right-to-left override": as_content(good | {"project": "a\u202eb"}),
            "URL": as_content(good | {"summary": "see https://example.com"}),
        } | {f"no {key}": as_content({k: v for k, v in good.items() if k != key}) for key in good}
        for name, content in bad.items():
            with self.subTest(name):
                self.assertTrue(self.reason(content))


class TestSettings(unittest.TestCase):
    def tearDown(self):
        fake_config.install()

    def load(self, section: object) -> ms.MilestoneSettings:
        config_loader.config_toml["milestones"] = section
        return ms.load_settings()

    def test_good(self):
        settings = self.load({"ingest_channel_id": 1, "board_channel_id": 2, "webhooks": {"3": "desktop"}})
        self.assertEqual(settings, ms.MilestoneSettings(1, 2, {3: "desktop"}, []))

    def test_every_mistake_is_named_and_the_rest_still_counts(self):
        url = "https://discord.com/api/webhooks/3/SECRET"
        settings = self.load({"ingest_channel_id": "1", "board_channel_id": 2, "webhooks": {url: "a", "3": "b", "4": 5}})
        self.assertEqual((settings.ingest_channel_id, settings.board_channel_id, settings.webhooks), (None, 2, {3: "b"}))
        self.assertEqual(len(settings.problems), 3)
        self.assertIn("ingest_channel_id", settings.problems[0])
        self.assertNotIn("SECRET", "".join(settings.problems))

    def test_unusable_sections(self):
        for section in (None, 5, {}, {"webhooks": "x", "ingest_channel_id": True, "board_channel_id": -1}):
            with self.subTest(section):
                settings = self.load(section)
                self.assertTrue(settings.problems)
                self.assertIsNone(settings.ingest_channel_id)


class TestRender(unittest.TestCase):
    def row(self, project: str = "p", summary: str = "s", message_id: int = (1_800_000_000_000 - 1420070400000) << 22):
        return SimpleNamespace(project=project, summary=summary, date=sent_at(message_id).date().isoformat())

    def test_markdown_and_mentions_are_shown_as_typed(self):
        text = ms.plain("@everyone <@123> <#4> **b** _i_ ~~s~~ ||x|| `c` [a](b) \\")
        self.assertNotIn("@everyone", text)
        self.assertEqual(text, "@\u200beveryone \\<@\u200b123> \\<#4> \\*\\*b\\*\\* \\_i\\_ \\~\\~s\\~\\~ \\|\\|x\\|\\| "
                               "\\`c\\` \\[a\\]\\(b\\) \\\\")

    def test_no_line_starts_with_text_of_a_milestone(self):
        lines = ms.render_board([self.row("# p", "# s")]).splitlines()
        self.assertEqual([line[:2] for line in lines], ["**", "↳ "])

    def test_too_many_projects(self):
        for count, summary in ((60, "*" * 200), (300, "短"), (100, "😀" * 200)):
            with self.subTest(count=count, summary=summary[0]):
                text = ms.render_board([self.row(f"project{i}", summary) for i in range(count)])
                self.assertLessEqual(len(text.encode("utf-16-le")) // 2, ms.BOARD_LIMIT)
                shown = text.count("↳")
                self.assertGreater(shown, 0)
                self.assertIn("**project0**", text)
                self.assertTrue(text.endswith(f"還有 {count - shown} 個較舊的專案沒有列出"))

    def test_an_exact_fit_leaves_nothing_out(self):
        rows = [self.row(f"p{i}", "s" * 50) for i in range(9)]
        full = ms.render_board(rows, limit=10_000)
        self.assertEqual(ms.render_board(rows, limit=len(full)), full)
        self.assertIn("沒有列出", ms.render_board(rows, limit=len(full) - 1))


class TestDatabase(unittest.TestCase):
    def setUp(self):
        self.db = MilestoneDatabase(":memory:")
        self.addCleanup(self.db.close)

    def test_arrival_order_does_not_matter(self):
        first, other = (ms.parse_milestone(as_content(payload(summary=s))) for s in ("first", "other"))
        events = [(first, 10), (other, 20), (first, 30)]  # `first` was sent again after `other`
        for order in ([0, 1, 2], [2, 1, 0], [2, 0, 1], [1, 2, 0]):
            with self.subTest(order):
                db = MilestoneDatabase(":memory:")
                for i in order:
                    db.record(*events[i], "desktop")
                self.assertEqual([(r.summary, r.message_id) for r in db.latest_per_project()], [("other", 20)])
                self.assertEqual(db._conn.execute("SELECT COUNT(*) FROM milestones").fetchone(), (2,))
                db.close()

    def test_an_earlier_copy_does_not_announce_again(self):
        event = ms.parse_milestone(as_content(payload(announce=True)))
        self.db.record(event, 30, "desktop")
        self.db.set_announce_state(event.event_id, "done")
        self.db.record(event, 10, "desktop")
        self.assertEqual(self.db.pending_announcements(), [])

    def test_the_date_is_taiwan_time(self):
        late = datetime(2026, 12, 24, 17, 0, tzinfo=UTC)  # 01:00 on the 25th in Taiwan
        self.db.record(ms.parse_milestone(as_content(payload())),
                       (int(late.timestamp() * 1000) - 1420070400000) << 22, "desktop")
        self.assertEqual(self.db.latest_per_project()[0].date, "2026-12-25")


class CogCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fake_config.install()
        self.addCleanup(fake_config.install)
        self.settings = {"ingest_channel_id": INGEST, "board_channel_id": BOARD, "webhooks": {str(DESKTOP): "desktop"}}
        config_loader.config_toml["milestones"] = self.settings
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.db_path = str(Path(folder.name, "milestones.db"))
        self.ingest, self.board, self.other = FakeChannel(INGEST), FakeChannel(BOARD), FakeChannel(OTHER)

        self.bot = commands.Bot(command_prefix="%", intents=discord.Intents.none())
        await self.bot._async_setup_hook()
        self.bot._connection.user = SimpleNamespace(id=BOT_USER)
        channels = {c.id: c for c in (self.ingest, self.board, self.other)}
        self.bot.get_channel = channels.get
        self.fetch_error = http_error(discord.NotFound, 404)

        self.bot.fetch_channel = AsyncMock(side_effect=lambda _channel_id: self.raise_fetch_error())

        self.console = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.console))

    async def asyncTearDown(self):
        await self.bot.remove_cog("MilestonesCog")

    def raise_fetch_error(self):
        raise self.fetch_error

    async def settle(self):
        for _ in range(300):
            await asyncio.sleep(0)

    async def start(self) -> MilestonesCog:
        """The bot starts: the cog is loaded first, then Discord says ready."""
        cog = MilestonesCog(self.bot, self.db_path)
        await self.bot.add_cog(cog)
        self.bot._ready.set()
        self.bot.dispatch("ready")
        await self.settle()
        return cog

    async def stop(self):
        await self.bot.remove_cog("MilestonesCog")
        self.bot._ready.clear()

    async def live(self, data: dict | str, channel: FakeChannel | None = None, **fields) -> FakeMessage:
        content = data if isinstance(data, str) else as_content(data)
        message = (channel or self.ingest).post(content, **fields)
        self.bot.dispatch("message", message)
        await self.settle()
        return message

    @property
    def board_text(self) -> str:
        self.assertEqual(len(self.board.boards), 1)
        return self.board.boards[0].embed.description


class TestReceiving(CogCase):
    async def test_a_milestone_reaches_the_pinned_board(self):
        await self.start()
        self.assertEqual(self.board.sent, [])  # nothing to show yet
        await self.live(payload())
        self.assertIn("**PyDiscordBot**", self.board_text)
        self.assertIn("看板完成", self.board_text)
        self.assertIn(datetime.now(tz=TWTZ).date().isoformat(), self.board_text)
        self.assertTrue(self.board.boards[0].pinned)
        self.assertEqual(self.board.announcements, [])

    async def test_the_same_event_twice(self):
        cog = await self.start()
        data = payload(announce=True)
        await self.live(data)
        await self.live(data)
        self.assertEqual(cog.db._conn.execute("SELECT COUNT(*) FROM milestones").fetchone(), (1,))
        self.assertEqual(len(self.board.announcements), 1)

    async def test_others_are_ignored_and_a_strange_webhook_is_named(self):
        cog = await self.start()
        await self.live(payload(), webhook_id=None)
        await self.live(payload(), self.other)
        self.assertNotIn("略過", self.console.getvalue())
        await self.live(payload(), webhook_id=STRANGER)
        self.assertIn(str(STRANGER), self.console.getvalue())
        self.assertEqual(cog.db.latest_per_project(), [])
        self.assertEqual(self.board.sent, [])

    async def test_a_webhook_added_with_toml_counts_at_once(self):
        await self.start()
        self.settings["webhooks"][str(STRANGER)] = "laptop"
        await self.live(payload(), webhook_id=STRANGER)
        self.assertIn("看板完成", self.board_text)

    async def test_a_bad_message_is_explained_and_does_not_stop_the_next(self):
        await self.start()
        await self.live("```json\n{oops\n```")
        await self.live(payload(summary="a\nb"))
        self.assertIn("不是合格的 JSON", self.console.getvalue())
        self.assertIn("summary 必須是一行文字", self.console.getvalue())
        self.assertEqual(self.board.sent, [])
        await self.live(payload())
        self.assertIn("看板完成", self.board_text)

    async def test_newest_project_first_with_only_its_newest_milestone(self):
        await self.start()
        for project, summary in (("A", "a-old"), ("B", "b-only"), ("A", "a-new")):
            await self.live(payload(project, summary))
        self.assertLess(self.board_text.index("a-new"), self.board_text.index("b-only"))
        self.assertNotIn("a-old", self.board_text)

    async def test_nobody_is_notified(self):
        await self.start()
        await self.live(payload(summary="@everyone <@123> **x", announce=True))
        self.assertEqual(len(self.board.sent), 2)
        for sent in self.board.sent:
            self.assertEqual(sent["mentions"].to_dict(), {"parse": []})
            self.assertIsNotNone(sent["nonce"])  # discord.py may repeat a request
        self.assertNotIn("@everyone", self.board_text + self.board.announcements[0])


class TestBackfill(CogCase):
    async def test_missed_messages_and_one_arriving_meanwhile(self):
        for i in range(3):
            self.ingest.post(as_content(payload(f"P{i}", f"missed-{i}")))
        arrived = []

        def arrive(index: int) -> None:
            if index == 1 and not arrived:
                arrived.append(self.ingest.post(as_content(payload("P9", "meanwhile"))))
                self.bot.dispatch("message", arrived[0])
        self.ingest.on_history = arrive
        await self.start()
        for text in ("missed-0", "missed-1", "missed-2", "meanwhile"):
            self.assertIn(text, self.board_text)

    async def test_an_interrupted_backfill_continues_where_it_stopped(self):
        """A live message that arrives during the backfill must not hide the ones the backfill did not reach."""
        missed = [self.ingest.post(as_content(payload(f"P{i}", f"missed-{i}"))) for i in range(3)]

        calls = []

        def break_off(_index: int) -> None:
            calls.append(None)
            if len(calls) == 1:
                return  # the first message gets through
            if len(calls) == 2:
                self.bot.dispatch("message", self.ingest.post(as_content(payload("P9", "live"))))
            msg = "connection lost"
            raise OSError(msg)
        self.ingest.on_history = break_off
        cog = await self.start()
        self.assertEqual(cog.db.backfill_position(INGEST), missed[0].id)
        self.assertNotIn("missed-2", self.board_text)
        await self.stop()

        self.ingest.on_history = lambda _index: None
        await self.start()
        for text in ("missed-0", "missed-1", "missed-2", "live"):
            self.assertIn(text, self.board_text)

    async def test_a_failed_backfill_is_retried_without_a_reconnect(self):
        self.ingest.post(as_content(payload()))

        def fail_once(_index: int) -> None:
            self.ingest.on_history = lambda _index: None
            msg = "connection lost"
            raise OSError(msg)
        self.ingest.on_history = fail_once
        original, cog_module.RETRY_SECONDS = cog_module.RETRY_SECONDS, 0.01
        try:
            await self.start()
            await asyncio.sleep(0.05)
            await self.settle()
        finally:
            cog_module.RETRY_SECONDS = original
        self.assertIn("看板完成", self.board_text)

    async def test_reconnects_read_again_but_never_twice_at_once(self):
        await self.start()
        self.ingest.post(as_content(payload()))  # no event: the connection was down
        for _ in range(5):
            self.bot.dispatch("ready")
            self.bot.dispatch("resumed")
        await self.settle()
        self.assertIn("看板完成", self.board_text)
        self.assertEqual(self.ingest.most_reading, 1)

    async def test_ready_without_a_gap_does_not_lose_or_repeat(self):
        await self.start()
        await self.live(payload(announce=True))
        self.bot.dispatch("ready")
        await self.settle()
        self.assertEqual(len(self.board.announcements), 1)

    async def test_only_recent_milestones_are_announced(self):
        self.ingest.post(as_content(payload("Old", "too-old", announce=True)), age=timedelta(hours=24, minutes=1))
        # the payload's own time says nothing: this one was sent just now
        self.ingest.post(as_content(payload("New", "recent", announce=True, created_at="2020-01-01T00:00:00Z")),
                         age=timedelta(hours=23, minutes=59))
        await self.start()
        self.assertIn("too-old", self.board_text)
        self.assertEqual(len(self.board.announcements), 1)
        self.assertIn("recent", self.board.announcements[0])


class TestBoard(CogCase):
    async def test_one_message_is_edited_also_after_a_restart(self):
        await self.start()
        await self.live(payload(summary="one"))
        board = self.board.boards[0]
        await self.live(payload(summary="two"))
        await self.stop()
        await self.start()
        await self.live(payload(summary="three"))
        self.assertIs(self.board.boards[0], board)
        self.assertIn("three", self.board_text)
        self.assertEqual(len(self.board.sent), 1)

    async def test_a_deleted_board_comes_back_pinned(self):
        await self.start()
        await self.live(payload())
        for event, field in (("raw_message_delete", "message_id"), ("raw_bulk_message_delete", "message_ids")):
            with self.subTest(event):
                gone = self.board.boards[0].id
                del self.board.messages[gone]
                value = gone if field == "message_id" else {gone}
                self.bot.dispatch(event, SimpleNamespace(channel_id=BOARD, **{field: value}))
                await self.settle()
                self.assertIn("看板完成", self.board_text)
                self.assertTrue(self.board.boards[0].pinned)

    async def test_a_board_deleted_while_offline(self):
        await self.start()
        await self.live(payload())
        await self.stop()
        self.board.messages.clear()
        await self.start()
        self.assertTrue(self.board.boards[0].pinned)

    async def test_no_permission_to_pin(self):
        self.board.can_pin = False
        await self.start()
        await self.live(payload())
        self.assertIn("釘選", self.console.getvalue())
        await self.live(payload(summary="next"))
        self.assertIn("next", self.board_text)

    async def test_reloading_during_the_post_leaves_one_board(self):
        await self.start()
        self.bot.dispatch("message", self.ingest.post(as_content(payload())))
        for steps in range(12):
            await self.bot.remove_cog("MilestonesCog")
            await self.bot.add_cog(MilestonesCog(self.bot, self.db_path))
            for _ in range(steps):
                await asyncio.sleep(0)
        await self.settle()
        self.assertIn("看板完成", self.board_text)
        self.assertEqual(len(self.bot.extra_events["on_message"]), 1)
        self.assertEqual(len([t for t in asyncio.all_tasks() if t.get_coro().__name__ == "_run"]), 1)

    async def test_an_announcement_that_was_refused_is_sent_later(self):
        await self.start()
        await self.live(payload(summary="quiet"))
        self.board.send_error = http_error(discord.Forbidden, 403)
        await self.live(payload(summary="loud", announce=True))
        self.assertEqual(self.board.announcements, [])
        self.board.send_error = None
        await self.live(payload(summary="quiet again"))
        self.assertEqual(len(self.board.announcements), 1)

    async def test_an_announcement_with_an_unknown_result_is_not_repeated(self):
        await self.start()
        await self.live(payload(summary="quiet"))
        self.board.send_error = http_error(discord.DiscordServerError, 503)
        await self.live(payload(summary="loud", announce=True))
        self.board.send_error = None
        await self.live(payload(summary="quiet again"))
        self.assertEqual(self.board.announcements, [])
        self.assertIn("不確定", self.console.getvalue())


class TestBrokenSetup(CogCase):
    def make_broken_database(self):
        Path(self.db_path).write_text("this is not a database" * 100, encoding="utf-8")

    async def test_no_section(self):
        del config_loader.config_toml["milestones"]
        await self.start()
        await self.live(payload())
        self.assertIn("沒有 [milestones]", self.console.getvalue())
        self.assertEqual(list(os.scandir(self.folder)), [])  # not even an empty database

    async def test_the_extension_loads_without_settings(self):
        del config_loader.config_toml["milestones"]
        await self.bot.load_extension("cog.milestones")
        self.assertIsNone(self.bot.get_cog("MilestonesCog")._db)
        await self.bot.unload_extension("cog.milestones")

    async def test_wrong_channel_ids(self):
        self.settings["board_channel_id"] = 404
        await self.start()
        await self.live(payload(announce=True))
        self.assertIn("board_channel_id = 404", self.console.getvalue())
        self.settings["board_channel_id"] = BOARD  # fixed: nothing was lost
        self.bot.dispatch("ready")
        await self.settle()
        self.assertIn("看板完成", self.board_text)
        self.assertEqual(len(self.board.announcements), 1)

    async def test_an_impossible_channel_id_is_not_retried(self):
        self.settings["ingest_channel_id"] = 10**30
        self.fetch_error = http_error(discord.HTTPException, 400)
        cog = await self.start()
        self.assertIn("ingest_channel_id", self.console.getvalue())
        self.assertFalse(cog._retry)

    async def test_no_permission_to_read_the_history(self):
        self.ingest.can_read_history = False
        await self.start()
        self.assertIn("讀取訊息歷史", self.console.getvalue())
        await self.live(payload())
        self.assertIn("看板完成", self.board_text)

    async def test_a_broken_database_file(self):
        self.make_broken_database()
        cog = await self.start()
        await self.live(payload())
        self.assertIn("失敗", self.console.getvalue())
        self.assertFalse(cog._worker.done())


if __name__ == "__main__":
    unittest.main()
