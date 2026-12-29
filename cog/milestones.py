"""Milestones: webhook messages in the ingest channel -> config/milestones.db -> a pinned board and announcements.

* on_message only stores. Everything that talks to Discord (reading missed messages, the board, announcements) is
  done by one background task, so there is never a second backfill or a second board at the same time.
* Only the backfill moves the "read up to here" position. A live message that moved it would hide the messages an
  interrupted backfill had not reached yet. The price: messages received live are read once more later, and ignored.
"""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from helper_func.milestone import (
    MilestoneError,
    MilestoneSettings,
    load_settings,
    parse_milestone,
    render_announcement,
    render_board,
)
from helper_func.milestone_db import DONE, MILESTONE_DB_PATH, PENDING, MilestoneDatabase, sent_at
from helper_func.milestone_snapshot import publish_snapshot

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from discord import Message
    from discord.abc import Messageable

ANNOUNCE_WITHIN = timedelta(hours=24)
RETRY_SECONDS = 300  # after a failure that may pass (Discord or network trouble, a locked database)
UNLOAD_WAIT_SECONDS = 10


def log(text: str) -> None:
    print(f"[milestones] {text}")


class MilestonesCog(commands.Cog):
    def __init__(self, bot: commands.Bot, db_path: str = MILESTONE_DB_PATH):
        self.bot = bot
        self.db_path = db_path
        self._db: MilestoneDatabase | None = None
        self._wake = asyncio.Event()
        self._backfill_due = False
        self._retry = False
        self._refresh_seconds: float | None = None
        self._settings_changed = False
        self._posting = asyncio.Lock()  # held while posting, until the result is stored
        self._worker: asyncio.Task | None = None

    async def cog_load(self):
        self._worker = asyncio.create_task(self._run())
        if self.bot.is_ready():  # loaded with /load or /reload; at startup on_ready does this
            self._request_backfill()

    async def cog_unload(self):
        # A board that was just posted must get its id stored, or the next load would post another one.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(UNLOAD_WAIT_SECONDS), self._posting:
                self._worker.cancel()
        self._worker.cancel()
        await asyncio.wait([self._worker])
        if self._db is not None:
            self._db.close()

    @property
    def db(self) -> MilestoneDatabase:
        """Opened on first use: without settings no file is created, and a broken one can't stop the bot."""
        if self._db is None:
            self._db = MilestoneDatabase(self.db_path)
        return self._db

    # ------------------------------------------------------------------ listeners

    @commands.Cog.listener()
    async def on_ready(self):  # also after a reconnect that lost events
        self._request_backfill()

    @commands.Cog.listener()
    async def on_resumed(self):
        self._request_backfill()

    @commands.Cog.listener()
    async def on_message(self, message: Message):
        if message.webhook_id is None:
            return
        settings = load_settings()
        if message.channel.id != settings.ingest_channel_id:
            return
        try:
            stored = self._receive(message, settings)
        except sqlite3.Error as e:
            log(f"存檔失敗（{e}），稍後重新讀取收件頻道")
            self._backfill_due = True
            stored = True
        if stored:
            self._wake.set()

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        self._deleted(payload.channel_id, {payload.message_id})

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        self._deleted(payload.channel_id, payload.message_ids)

    def _deleted(self, channel_id: int, message_ids: set[int]) -> None:
        if channel_id == load_settings().board_channel_id and self.db.board_message(channel_id) in message_ids:
            self._wake.set()  # updating the board notices that it is gone

    def settings_reloaded(self) -> None:
        self._settings_changed = True
        self._wake.set()

    def _request_backfill(self) -> None:
        self._backfill_due = True
        self._wake.set()

    # ------------------------------------------------------------------ receiving

    def _receive(self, message: Message, settings: MilestoneSettings) -> bool:
        """Store one message of the ingest channel if it is a milestone from a known webhook. True if stored."""
        if message.webhook_id is None or message.author.id == self.bot.user.id:
            return False
        machine = settings.webhooks.get(message.webhook_id)
        if machine is None:
            log(f"略過訊息 {message.id}：webhook {message.webhook_id} 不在 [milestones.webhooks] 白名單")
            return False
        try:
            milestone = parse_milestone(message.content)
        except MilestoneError as e:
            log(f"略過 {machine} 的訊息 {message.id}：{e}")
            return False
        return self.db.record(milestone, message.id, machine)

    async def _backfill(self, settings: MilestoneSettings) -> None:
        channel = await self._channel(settings.ingest_channel_id, "收件頻道 ingest_channel_id")
        if channel is None:
            return
        guild = getattr(channel, "guild", None)
        if guild is not None and not channel.permissions_for(guild.me).read_message_history:
            log("bot 在收件頻道沒有「讀取訊息歷史」權限，離線期間的里程碑補不回來")  # Discord would answer "no messages"
            return
        after = discord.Object(id=self.db.backfill_position(channel.id))
        async for message in channel.history(limit=None, after=after, oldest_first=True):
            self._receive(message, settings)
            self.db.set_backfill_position(channel.id, message.id)

    # ------------------------------------------------------------------ the background task

    async def _run(self) -> None:
        while True:
            timeout = self._refresh_seconds
            if self._retry:
                timeout = min(RETRY_SECONDS, timeout) if timeout is not None else RETRY_SECONDS
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(timeout):
                    await self._wake.wait()
            refresh_only = not self._wake.is_set() and not self._retry
            self._wake.clear()
            self._retry = False
            await self._sync(refresh_only=refresh_only)

    async def _sync(self, *, refresh_only: bool = False) -> None:
        settings = load_settings()
        if self._settings_changed or self._backfill_due:
            self._settings_changed = False
            for problem in settings.problems:
                log(problem)
        if self._backfill_due:
            self._backfill_due = False  # first, so that a reconnect from here on asks for another one
            if settings.ingest_channel_id and not await self._attempt("補抓收件頻道", self._backfill(settings)):
                self._backfill_due = True  # read the rest next time
        if self._settings_changed:
            return  # the queued /toml wake-up will use the new grants
        snapshot = settings.snapshot
        self._refresh_seconds = snapshot.refresh_minutes * 60 if snapshot.output_path else None
        async with asyncio.TaskGroup() as work:
            if snapshot.output_path:
                work.create_task(self._attempt("發布里程碑快照", self._snapshot(settings)))
            if not refresh_only and settings.board_channel_id:
                # Keep the board in the worker so unload cannot cancel it between sending and saving the id.
                await self._attempt("更新看板頻道", self._publish(settings.board_channel_id))

    async def _snapshot(self, settings: MilestoneSettings) -> None:
        try:
            await publish_snapshot(self.db, settings.snapshot, still_current=lambda: not self._settings_changed)
        except Exception as exc:
            # Filesystem and decode errors can contain private paths or text.
            msg = f"快照寫入或驗證失敗（{type(exc).__name__}）"
            raise RuntimeError(msg) from None

    async def _attempt(self, what: str, work: Awaitable[None]) -> bool:
        """Do one step without letting it stop the task. False if it is worth trying again soon."""
        try:
            await work
        except (discord.Forbidden, discord.NotFound) as e:
            log(f"{what}失敗：沒有權限，或頻道不存在（{e}）")
        except Exception as e:
            log(f"{what}失敗，{RETRY_SECONDS // 60} 分鐘後再試：{e!r}")
            self._retry = True
            return False
        return True

    async def _channel(self, channel_id: int, name: str) -> Messageable | None:
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.InvalidData:
                channel = None
            except discord.HTTPException as e:
                if e.status not in {400, 403, 404}:  # 400: the number can't be an id at all
                    raise
        if isinstance(channel, discord.abc.Messageable):
            return channel
        log(f"找不到{name} = {channel_id}：檢查 ID，以及 bot 看不看得到這個文字頻道")
        return None

    # ------------------------------------------------------------------ publishing

    async def _publish(self, channel_id: int) -> None:
        rows = self.db.latest_per_project()
        if not rows:
            return
        channel = await self._channel(channel_id, "看板頻道 board_channel_id")
        if channel is None:
            return
        embed = discord.Embed(title="📌 專案里程碑", description=render_board(rows), color=discord.Color.orange())
        async with self._posting:
            await self._attempt("更新看板", self._update_board(channel, embed))
            await self._announce(channel)

    async def _update_board(self, channel: Messageable, embed: discord.Embed) -> None:
        message = None
        if board_id := self.db.board_message(channel.id):
            try:
                message = await channel.get_partial_message(board_id).edit(embed=embed)
            except discord.NotFound:
                log("看板訊息不見了，重新建立一則")
        if message is None:
            # discord.py repeats a request after a 5xx; with a nonce, Discord doesn't post the repeat again
            nonce = discord.utils.time_snowflake(discord.utils.utcnow())
            message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), nonce=nonce)
            self.db.set_board_message(channel.id, message.id)
        if not message.pinned:
            try:
                await message.pin()
            except discord.HTTPException as e:
                log(f"看板已更新，但沒辦法釘選：bot 需要看板頻道的「釘選訊息」權限（{e}）")

    async def _announce(self, channel: Messageable) -> None:
        for item in self.db.pending_announcements():
            # Marked first: if the answer gets lost, a missing announcement is better than a second one.
            self.db.set_announce_state(item.event_id, DONE)
            if datetime.now(tz=UTC) - sent_at(item.message_id) > ANNOUNCE_WITHIN:
                continue
            try:
                await channel.send(render_announcement(item.project, item.summary), suppress_embeds=True,
                                   allowed_mentions=discord.AllowedMentions.none(), nonce=item.message_id)
            except (discord.Forbidden, discord.NotFound) as e:  # surely not sent
                self.db.set_announce_state(item.event_id, PENDING)
                log(f"宣布失敗，下次更新看板時再試：{e}")
                return
            except Exception as e:
                log(f"宣布訊息 {item.message_id} 時出錯，不確定有沒有送出，不會重送：{e!r}")


async def setup(bot: commands.Bot):
    await bot.add_cog(MilestonesCog(bot))
