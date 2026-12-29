# This stdlib unittest suite uses its native assertion diagnostics and exception contexts.
# ruff: file-ignore[pytest-unittest-assertion, pytest-unittest-raises-assertion]
"""Milestones: v1 and v2 checks, public snapshots, storage, the backfill, the board and the announcements.

Offline: FakeChannel keeps its messages in memory, databases are :memory: or temp files.
    python -m unittest tests.test_milestones
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from discord.ext import commands

import config_loader
from tests import fake_config

fake_config.install()

from cog import milestones as cog_module  # ruff: ignore[module-import-not-at-top-of-file]
from cog.milestones import MilestonesCog  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func import milestone as ms  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func import milestone_snapshot  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.milestone_db import MilestoneDatabase, read_milestones, sent_at  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.helper_func import TWTZ  # ruff: ignore[module-import-not-at-top-of-file]
from scripts.milestone_snapshot_demo import KITE, SAMPLE_TIME, demo, golden_fixtures  # ruff: ignore[module-import-not-at-top-of-file]

BIRD = ms.SnapshotProject("bird-dev", "bird", "Blue Bird")
INGEST, BOARD, OTHER = 100, 200, 300
DESKTOP, STRANGER = 9001, 9999
BOT_USER = 1


def payload(project: str = "pydiscordbot", summary: str = "看板完成", **changes) -> dict:
    return {"schema": "milestone.v1", "event_id": str(uuid.uuid4()), "project": project, "summary": summary,
            "announce": False, "created_at": "2026-12-23T20:37:00+08:00"} | changes


def v2(**changes) -> dict:
    return payload("kite-dev", "內部摘要", schema="milestone.v2", project_id="kite", state="完成") | changes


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
            data["event_id"], "pydiscordbot", "修好 `ops` parser", True, data["created_at"]))

    def test_the_limits_are_inclusive(self):
        ms.parse_milestone(as_content(payload(project="p" * 40, summary="摘" * 200)))
        self.reason(as_content(payload(project="p" * 41)))
        self.assertIn("201", self.reason(as_content(payload(summary="摘" * 201))))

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

    def test_both_versions_are_closed_and_strict(self):
        for event in (payload(), v2()):
            self.assertEqual(ms.parse_milestone(" \n" + as_content(event) + "\n ").schema, event["schema"])
            self.assertEqual(ms.parse_milestone(as_content(event | {"summary": "  內部  "})).summary, "內部")
            self.assertEqual(ms.parse_milestone(as_content(event | {"created_at": "2024-02-29T10:12:00-05:30:10"})).project, event["project"])
            for key in event:
                with self.subTest(schema=event["schema"], key=key):
                    self.reason(as_content({k: v for k, v in event.items() if k != key}))
                    self.reason(as_content(event | {key: None}))
                    self.reason(as_content(event).replace("{", "{" + json.dumps(key) + ":null,", 1))
            bad = {
                "schema": ["milestone.v3", [], 1],
                "event_id": ["ABCDEF01-2345-4678-9123-456789ABCDEF", uuid.uuid4().hex,
                             "abcdef01-2345-1678-9123-456789abcdef", "abcdef01-2345-4678-7123-456789abcdef"],
                "project": ["", "_x", "-x", "X", " p", "p ", "p\n", "非", "x" * 41, 4],
                "created_at": ["2026-12-29T12:00:00", "2026-12-29T12:00:00Z", "2026-02-29T12:00:00+08:00",
                               "2026-12-29 12:00:00+08:00", "2026-12-29T12:00:00+24:00", "2026-12-29T12:00:00.1+08:00"],
                "summary": [" ", "a\nb", "a\x00b", "x://y", "文" * 201, False],
                "announce": [0, 1, "false"], "as_of": ["2026-01-01"], "revision": [1], "extra": [True],
            }
            if "project_id" in event:
                bad["project_id"] = bad["project"]
            for field, values in bad.items():
                for value in values:
                    with self.subTest(schema=event["schema"], field=field, value=value):
                        self.reason(as_content(event | {field: value}))
        block = as_content(payload())
        for content in (block + "x", block + block, block.replace("json\n", "json "), block.replace("\n```", "```")):
            self.reason(content)
        self.reason(as_content(v2(schema="milestone.v1")))

    def test_public_state(self):
        for state in ("字", "😀" * 80, "０" * 14):
            self.assertEqual(ms.parse_milestone(as_content(v2(state=state))).state, state)
        for state in ("", " x", "y ", "x\t", "x\ny", "a\u200bb", "a://b", "1/2", "a\\b", "<@!", "<#",
                      "@Everyone", "@HERE", "x" * 81, "０" * 15, "١" * 15, "1" * 22, 4):
            with self.subTest(state=state):
                self.reason(as_content(v2(state=state)))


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

    def test_snapshot_grants_fail_closed_without_echoing_values(self):
        section = {"ingest_channel_id": 1, "board_channel_id": 2, "webhooks": {"3": "desk"}}
        self.assertEqual(self.load(section).snapshot, ms.SnapshotSettings())
        self.assertFalse(self.load(section | {"snapshot": {"output_path": ""}}).snapshot.output_path)
        for bad in (False, {"output_path": 3}, {"ttl_hours": 0}, {"ttl_hours": True},
                    {"ttl_hours": float("inf")}, {"refresh_minutes": float("nan")}, {"refresh_minutes": -1},
                    {"ttl_hours": 1, "refresh_minutes": 60}, {"refresh_minutes": 1441}, {"projects": "SECRET"}):
            settings = self.load(section | {"snapshot": bad})
            self.assertTrue(settings.problems)
            self.assertFalse(settings.snapshot.output_path)
            self.assertNotIn("SECRET", str(settings.problems))
            self.assertEqual(settings.board_channel_id, 2)
        entries = [asdict(KITE), asdict(KITE) | {"source_project": "other"}, asdict(KITE), asdict(BIRD),
                   None, {"project_id": "Bad"}, asdict(KITE) | {"project_id": "a", "source_project": "Bad"},
                   asdict(KITE) | {"project_id": "b", "display_name": "SECRET/@here"},
                   asdict(KITE) | {"project_id": "1" * 15}]
        settings = self.load(section | {"snapshot": {"output_path": "s.json", "projects": entries,
                                                     "ttl_hours": 1.5, "refresh_minutes": 0.5}})
        self.assertEqual(settings.snapshot, ms.SnapshotSettings("s.json", 1.5, 0.5, (BIRD,)))
        self.assertEqual(len(settings.problems), 7)
        self.assertNotIn("SECRET", str(settings.problems))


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

    def test_legacy_rows_survive_migration_and_shared_event_ids(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder, "legacy.db"))
            with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
                conn.execute("""CREATE TABLE milestones (
                    event_id TEXT PRIMARY KEY, message_id INTEGER NOT NULL, project TEXT NOT NULL, summary TEXT NOT NULL,
                    machine TEXT NOT NULL, created_at TEXT NOT NULL, announce_state TEXT NOT NULL)""")
                conn.execute("INSERT INTO milestones VALUES ('legacy', 1, '舊 專案', '舊摘要', 'desk', 'old', 'done')")
            with contextlib.closing(MilestoneDatabase(path)) as db:
                self.assertIn("舊 專案", ms.render_board(db.latest_per_project()))
                self.assertEqual(db._conn.execute("SELECT schema, project_id, public_state FROM milestones").fetchone(),
                                 ("milestone.v1", None, None))
                old = ms.parse_milestone(as_content(payload(announce=True)))
                db.record(old, 30, "desk")
                db.set_announce_state(old.event_id, "done")
                new = ms.parse_milestone(as_content(v2(event_id=old.event_id, announce=True)))
                self.assertTrue(db.record(new, 10, "laptop"))
                self.assertFalse(db.record(old, 20, "desk"))
                self.assertEqual(db.latest_public(KITE).state, new.state)
                self.assertEqual(db.pending_announcements(), [])
            self.assertEqual([item.summary for item in read_milestones(path).items], ["內部摘要", "舊摘要"])


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=ms.unique_object)


class TestSnapshots(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.target = Path(folder, "public", "snapshot.json")
        self.settings = ms.SnapshotSettings(str(self.target), projects=(KITE,))
        self.path = str(Path(folder, "synthetic.db"))
        self.db = MilestoneDatabase(self.path)
        self.addCleanup(self.db.close)

    def record(self, message_id: int, machine: str = "private-machine", **changes) -> ms.Milestone:
        event = ms.parse_milestone(as_content(v2(**changes)))
        self.db.record(event, message_id, machine)
        return event

    def check_public(self, data: dict):
        self.assertEqual(set(data), {"schema_mcp", "grant_generation", "generated_at", "expires_at", "projects"})
        self.assertIs(type(data["schema_mcp"]), int)
        self.assertEqual(data["schema_mcp"], 1)
        self.assertIs(type(data["grant_generation"]), int)
        self.assertGreater(data["grant_generation"], 0)
        self.assertIsInstance(data["projects"], list)
        for key in ("generated_at", "expires_at"):
            self.assertRegex(data[key], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+08:00$")
        self.assertLess(datetime.fromisoformat(data["generated_at"]), datetime.fromisoformat(data["expires_at"]))
        for item in data["projects"]:
            self.assertEqual(set(item), {"project_id", "display_name", "summary", "state", "as_of", "revision"})
            self.assertEqual(item["summary"], item["state"])
            self.assertIs(type(item["revision"]), int)
            self.assertGreater(item["revision"], 0)
            self.assertRegex(item["as_of"], r"^\d{4}-\d\d-\d\d$")
            self.assertRegex(item["project_id"], r"^[a-z0-9][a-z0-9_-]{0,39}$")
            for field in ("display_name", "state"):
                self.assertTrue(ms.public_text(item[field]))
        self.assertNotRegex(json.dumps(data, ensure_ascii=False),
                            r"machine|private-build|message_id|source_project|event_id|內部摘要|kite-dev|bird-dev|"
                            r"unlisted|hidden|冒用代號|未核准|webhook|channel_id|user_id|[/\\]|\d{15,}|[a-f0-9]{8}-[a-f0-9]{4}-")

    async def publish(self, *entries: ms.SnapshotProject) -> dict:
        await milestone_snapshot.publish_snapshot(self.db, replace(self.settings, projects=entries), now=SAMPLE_TIME)
        data = read_json(self.target)
        self.check_public(data)
        return data

    async def test_rejects_legacy_schema_key_alone_or_with_schema_mcp(self):
        data = await self.publish()
        data["schema_version"] = 1
        with self.assertRaises(ValueError):
            milestone_snapshot._validate(data)
        del data["schema_mcp"]
        with self.assertRaises(ValueError):
            milestone_snapshot._validate(data)

    async def test_schema_mcp_requires_integer_one(self):
        data = await self.publish()
        for value in (True, 1.0, "1", 2):
            with self.subTest(value=value), self.assertRaises(ValueError):
                milestone_snapshot._validate(data | {"schema_mcp": value})

    async def test_winners_corrections_and_taiwan_midnight(self):
        midnight = (int(datetime(2026, 12, 28, 16, tzinfo=UTC).timestamp() * 1000) - 1420070400000) << 22
        self.record(midnight - 1, state="昨天")
        self.record(midnight + 1, project="unlisted", state="冒用代號")
        self.record(midnight + 2, project_id="hidden", state="未核准")
        self.db.record(ms.parse_milestone(as_content(payload("kite-dev", announce=True))), midnight + 3, "desk")
        first = await self.publish(KITE, BIRD)
        self.assertEqual(first["projects"], [{"project_id": "kite", "display_name": "Paper Kite", "summary": "昨天",
                                              "state": "昨天", "as_of": "2026-12-28", "revision": 1}])
        event = self.record(midnight, "laptop", state="今天", created_at="2020-01-01T01:00:00+00:00")
        today = await self.publish(KITE, BIRD)
        self.assertEqual(today["projects"][0]["as_of"], "2026-12-29")
        self.assertEqual(today["projects"][0]["revision"], 2)
        self.db.record(event, midnight + 4, "desktop")
        self.record(midnight - 10)
        self.assertEqual(await self.publish(KITE, BIRD), today)
        self.record(midnight + 5, state="今天")  # same text and day, distinct winning event
        self.assertEqual((await self.publish(KITE, BIRD))["projects"][0]["revision"], 3)
        winner = self.db.latest_public(KITE)
        self.record(midnight - 2, event_id=winner.event_id)
        reordered = await self.publish(KITE, BIRD)
        self.assertEqual(reordered["projects"][0]["revision"], 4)
        self.db._conn.execute("UPDATE milestones SET public_state='更正' WHERE event_id=?", (event.event_id,))
        corrected = await self.publish(KITE, BIRD)
        self.assertEqual(corrected["projects"][0]["revision"], 5)
        self.assertEqual(corrected["projects"][0]["state"], "更正")
        self.assertEqual(corrected["grant_generation"], 1)

    async def test_order_and_grants_persist_across_restart(self):
        self.record(20, event_id="ffffffff-ffff-4fff-8fff-ffffffffffff", state="勝出")
        self.record(20, event_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        self.record(20, project="bird-dev", project_id="bird")
        self.assertEqual((await self.publish(KITE))["projects"][0]["state"], "勝出")
        added = await self.publish(KITE, BIRD)
        self.assertEqual([p["project_id"] for p in added["projects"]], ["bird", "kite"])
        self.assertEqual(added["grant_generation"], 1)
        self.assertEqual(await self.publish(BIRD, KITE), added)
        self.record(21)
        renamed = replace(KITE, display_name="Kite")
        changed = await self.publish(renamed, BIRD)
        self.assertEqual([p["project_id"] for p in changed["projects"]], ["kite", "bird"])
        self.assertEqual([p["revision"] for p in changed["projects"]], [2, 1])
        self.assertEqual((await self.publish(KITE, BIRD))["projects"][0]["revision"], 3)
        removed = await self.publish(BIRD)
        self.assertEqual(removed["grant_generation"], 2)
        self.assertEqual([p["project_id"] for p in removed["projects"]], ["bird"])
        self.db.close()
        self.db = MilestoneDatabase(self.path)
        self.addCleanup(self.db.close)
        restored = await self.publish(KITE, BIRD)
        self.assertEqual(restored["grant_generation"], 2)
        self.assertEqual(restored["projects"][0]["revision"], 3)
        remapped = await self.publish(replace(KITE, source_project="other"), BIRD)
        self.assertEqual(remapped["grant_generation"], 3)
        self.assertEqual([p["project_id"] for p in remapped["projects"]], ["bird"])
        empty = await self.publish()
        self.assertEqual(empty["grant_generation"], 4)
        self.assertEqual(empty["projects"], [])
        self.assertEqual(await self.publish(), empty)
        self.record(22)
        self.assertEqual((await self.publish(KITE))["projects"][0]["revision"], 4)

    async def test_corruption_is_skipped_with_safe_warning(self):
        self.record(1)
        self.record(2, project="bird-dev", project_id="bird")
        self.db._conn.execute("UPDATE milestones SET public_state='SECRET/path' WHERE project_id='kite'")
        with self.assertLogs("helper_func.milestone_snapshot", "WARNING") as logs:
            data = await self.publish(KITE, BIRD)
        self.assertEqual([p["project_id"] for p in data["projects"]], ["bird"])
        self.assertNotIn("SECRET", str(logs.output))
        self.db._conn.execute("UPDATE milestones SET project_id='123456789012345' WHERE project_id='kite'")
        with self.assertLogs("helper_func.milestone_snapshot", "WARNING"):
            data = await self.publish(replace(KITE, project_id="123456789012345"), replace(BIRD, display_name="@here"))
        self.assertEqual(data["projects"], [])

    def check_files(self):
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])
        if os.name == "posix":
            self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.db._conn.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    async def test_failed_commit_never_exposes_an_unrecorded_revision(self):
        self.record(1)
        with patch("os.replace", side_effect=OSError), self.assertRaises(OSError):
            await self.publish(KITE)
        for table in ("snapshot_grants", "snapshot_revisions"):
            self.assertEqual(self.db._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone(), (0,))
        original = await self.publish(KITE)
        self.record(2)

        def deny_commit(action: int, arg: str, *_args) -> int:
            if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db._conn.set_authorizer(deny_commit)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                await self.publish(KITE)
        finally:
            self.db._conn.set_authorizer(None)
        self.check_files()
        self.assertEqual(self.db._conn.execute("SELECT revision FROM snapshot_revisions").fetchone(), (1,))
        self.assertEqual(read_json(self.target), original)
        self.assertEqual((await self.publish(KITE))["projects"][0]["revision"], 2)

    async def test_atomic_failures_and_recovery(self):
        self.record(1)
        original = await self.publish(KITE)
        self.record(2, state="新")
        self.check_files()

        def interrupt(_data: dict, file: io.TextIOBase, **_kwargs) -> None:
            file.write("{")
            raise OSError

        for failure in (patch("json.dump", side_effect=interrupt), patch("os.fsync", side_effect=OSError),
                        patch("json.load", return_value=original | {"machine": "SECRET"}),
                        patch("os.replace", side_effect=OSError)):
            with failure, self.assertRaises((OSError, ValueError)):
                await self.publish(KITE)
            self.check_files()
            self.assertEqual(read_json(self.target), original)
        with patch("os.replace", side_effect=OSError), self.assertRaises(OSError):
            await self.publish()
        with self.assertRaises(ValueError):
            await milestone_snapshot.publish_snapshot(self.db, replace(self.settings, output_path=self.path))
        self.assertEqual(self.db._conn.execute("SELECT COUNT(*) FROM milestones").fetchone(), (2,))
        self.assertEqual(self.db._conn.execute("SELECT revision FROM snapshot_revisions").fetchone(), (1,))
        self.check_files()
        new = await self.publish(KITE)
        self.assertEqual(new["projects"][0]["revision"], 2)
        self.assertEqual(new["grant_generation"], 1)
        self.assertEqual(new["projects"][0]["summary"], "新")

    async def test_demo_and_golden_fixtures(self):
        first, updated, repeated, empty = await demo()
        self.assertEqual(first["projects"][0]["revision"], 1)
        self.assertEqual(updated["projects"][0]["revision"], 2)
        self.assertEqual(updated, repeated)
        self.assertEqual(empty["projects"], [])
        self.assertEqual(empty["grant_generation"], updated["grant_generation"] + 1)
        fixtures = await golden_fixtures()
        self.assertEqual(fixtures["sample-snapshot.json"], updated)
        self.assertEqual(fixtures["sample-snapshot-empty.json"], empty)
        self.assertLess(fixtures["sample-snapshot-expired.json"]["expires_at"], "2026")
        self.check_fixtures(fixtures)

    def check_fixtures(self, fixtures: dict):
        root = Path(__file__).resolve().parents[1]
        if root.parent.name == ".worktrees":
            root = root.parents[1]
        card = root / "ai/T011_發布核准專案的純淨里程碑快照"
        for name, expected in fixtures.items():
            self.check_public(expected)
            # ai/ is intentionally untracked. Fresh clones still check the generated fixtures.
            if card.is_dir():
                self.assertEqual(read_json(card / name), expected)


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

        self.bot = commands.Bot(command_prefix="%", intents=discord.Intents(guilds=True, message_content=True))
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


class TestSnapshotSync(CogCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.target = Path(self.folder, "public", "snapshot.json")
        self.settings["snapshot"] = {"output_path": str(self.target), "projects": [asdict(KITE)]}

    def snapshot(self):
        return read_json(self.target)

    async def wait_for_publication(self):
        complete = asyncio.Event()

        async def notify(*args, **kwargs) -> None:
            await milestone_snapshot.publish_snapshot(*args, **kwargs)
            complete.set()

        with patch.object(cog_module, "publish_snapshot", notify):
            await asyncio.wait_for(complete.wait(), timeout=3)

    async def test_real_reload_callback_without_board(self):
        self.settings.pop("board_channel_id")
        await self.start()
        self.assertEqual(self.snapshot()["projects"], [])
        await self.live(v2())
        self.assertEqual(self.snapshot()["projects"][0]["revision"], 1)
        # setup_bot normally configures the process and changes its working directory.
        with patch("logging.basicConfig"), patch("os.chdir"):
            setup = importlib.import_module("setup_bot")
        setup.register_admin_commands(self.bot)
        self.bot.chat_state = SimpleNamespace(llm_api=SimpleNamespace(routing_status=lambda: "offline"))
        ctx = SimpleNamespace(send=AsyncMock())
        command = self.bot.get_command("toml")
        with patch.object(setup, "load_toml", side_effect=lambda: self.settings["snapshot"].update(projects=[])):
            await command.callback(ctx)
            await self.settle()
            self.assertEqual(self.snapshot()["projects"], [])
            self.assertEqual(self.snapshot()["grant_generation"], 2)
            await self.stop()
            await command.callback(ctx)  # optional cog absent
        self.assertEqual(ctx.send.await_count, 2)

    async def test_reload_during_write_discards_stale_grants(self):
        cog = await self.start()
        staged = asyncio.Event()
        release = asyncio.Event()
        original = asyncio.to_thread

        async def pause_after_write(*args, **kwargs) -> None:
            await original(*args, **kwargs)
            staged.set()
            await release.wait()

        with patch("asyncio.to_thread", pause_after_write):
            await self.live(v2())
            await asyncio.wait_for(staged.wait(), timeout=3)
            self.assertIn("內部摘要", self.board_text)
            self.settings["snapshot"]["projects"] = []
            cog.settings_reloaded()
            release.set()
            await self.wait_for_publication()
        self.assertEqual(self.snapshot()["projects"], [])
        self.assertEqual(self.snapshot()["grant_generation"], 2)
        self.assertEqual(cog.db._conn.execute("SELECT COUNT(*) FROM snapshot_revisions").fetchone(), (0,))

    async def test_backfill_and_ttl_refresh_do_not_repost_board(self):
        self.ingest.post(as_content(v2(announce=True)))
        self.ingest.post(as_content(payload("kite-dev", "只上看板")))
        self.settings["snapshot"].update(ttl_hours=0.5, refresh_minutes=0.001)
        with patch("helper_func.milestone_snapshot.datetime", wraps=datetime) as clock:
            clock.now.return_value = SAMPLE_TIME
            await self.start()
            original = self.snapshot()
            self.assertEqual(original["generated_at"], SAMPLE_TIME.isoformat())
            self.assertEqual(original["projects"][0]["summary"], "完成")
            self.assertIn("只上看板", self.board_text)
            self.assertIn("內部摘要", self.board.announcements[0])
            clock.now.return_value = SAMPLE_TIME + timedelta(minutes=1)
            await self.wait_for_publication()
            self.assertEqual(self.snapshot(), original | {"generated_at": "2026-12-29T20:01:00+08:00",
                                                         "expires_at": "2026-12-29T20:31:00+08:00"})
        self.assertEqual(self.board.edits, 0)
        self.assertEqual(len(self.board.announcements), 1)

    async def test_snapshot_failure_never_stops_board_and_is_retried(self):
        with patch.object(cog_module, "RETRY_SECONDS", 0.05):
            cog = await self.start()
            with patch("os.fsync", side_effect=OSError("SECRET")):
                await self.live(v2(announce=True))
                self.assertIn("內部摘要", self.board_text)
                self.assertEqual(len(self.board.announcements), 1)
                self.assertTrue(cog._retry)
                self.assertEqual(self.snapshot()["projects"], [])
                self.assertIn("發布里程碑快照失敗", self.console.getvalue())
                self.assertNotIn("SECRET", self.console.getvalue())
            await self.wait_for_publication()
            self.assertEqual(self.snapshot()["projects"][0]["revision"], 1)
            self.assertFalse(cog._retry)

    async def test_disabled_never_creates_output(self):
        self.settings["snapshot"]["output_path"] = ""
        await self.start()
        await self.live(v2())
        self.assertIn("內部摘要", self.board_text)
        self.assertFalse(await asyncio.to_thread(self.target.parent.exists))


class TestReceiving(CogCase):
    async def test_a_milestone_reaches_the_pinned_board(self):
        await self.start()
        self.assertEqual(self.board.sent, [])  # nothing to show yet
        await self.live(payload())
        self.assertIn("**pydiscordbot**", self.board_text)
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
        for project, summary in (("a", "a-old"), ("b", "b-only"), ("a", "a-new")):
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
            self.ingest.post(as_content(payload(f"p{i}", f"missed-{i}")))
        arrived = []

        def arrive(index: int) -> None:
            if index == 1 and not arrived:
                arrived.append(self.ingest.post(as_content(payload("p9", "meanwhile"))))
                self.bot.dispatch("message", arrived[0])
        self.ingest.on_history = arrive
        await self.start()
        for text in ("missed-0", "missed-1", "missed-2", "meanwhile"):
            self.assertIn(text, self.board_text)

    async def test_an_interrupted_backfill_continues_where_it_stopped(self):
        """A live message that arrives during the backfill must not hide the ones the backfill did not reach."""
        missed = [self.ingest.post(as_content(payload(f"p{i}", f"missed-{i}"))) for i in range(3)]

        calls = []

        def break_off(_index: int) -> None:
            calls.append(None)
            if len(calls) == 1:
                return  # the first message gets through
            if len(calls) == 2:
                self.bot.dispatch("message", self.ingest.post(as_content(payload("p9", "live"))))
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
        self.ingest.post(as_content(payload("old", "too-old", announce=True)), age=timedelta(hours=24, minutes=1))
        # the payload's own time says nothing: this one was sent just now
        self.ingest.post(as_content(payload("new", "recent", announce=True, created_at="2020-01-01T00:00:00+00:00")),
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
