"""Mailbox: @mentions wait here and a persona answers them in batches, one LLM call per batch.

* Reactive personas answer after a short debounce (2 s by default, capped by a maximum wait), so a burst of quick
  messages becomes one turn instead of several racing turns that never see each other.
* Passive personas let mentions pile up and answer them together after a delay with some jitter, like someone
  checking their phone now and then, or earlier once enough messages are waiting.

Items live in the DB (mailbox table) so a restart never drops them; `resume()` answers leftovers. Flushes are
serialized per persona (its session memory is shared across channels), and a waiting timer is the only thing a
new message can cancel: a batch being answered is never interrupted.

    [mailbox]
    reactive_debounce_seconds = 2
    reactive_max_wait_seconds = 10
    passive_delay_seconds = 180
    passive_jitter_seconds = 60
    passive_flush_count = 5
    max_batch = 10
"""
from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass
from typing import TYPE_CHECKING

from config_loader import cfg
from helper_func.utilFunc import speaker_labels
from persona_db.ChatFlowRepository import REPLY_PASSIVE

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from persona_db.ChatFlowRepository import MailItem
    from persona_db.PersonaDatabase import PersonaDatabase

logger = logging.getLogger(__name__)

Key = tuple[int, int]  # (persona_uid, channel_id)


@dataclass(frozen=True)
class MailboxTiming:
    reactive_debounce: float = 2.0
    reactive_max_wait: float = 10.0
    passive_delay: float = 180.0
    passive_jitter: float = 60.0
    passive_flush_count: int = 5
    max_batch: int = 10

    @classmethod
    def from_config(cls) -> MailboxTiming:
        def num(key: str, default: float) -> float:
            return float(cfg("mailbox", key, default))
        return cls(num("reactive_debounce_seconds", 2), num("reactive_max_wait_seconds", 10),
                   num("passive_delay_seconds", 180), num("passive_jitter_seconds", 60),
                   int(num("passive_flush_count", 5)), int(num("max_batch", 10)))


def flush_deadline(mode: str, *, now: float, first_seen: float, count: int, timing: MailboxTiming,
                   passive_deadline: float | None) -> float:
    """When (loop time) a (persona, channel) mailbox should be answered."""
    if mode == REPLY_PASSIVE:
        if count >= timing.passive_flush_count:
            return now
        return passive_deadline if passive_deadline is not None else now + timing.passive_delay
    return min(now + timing.reactive_debounce, first_seen + timing.reactive_max_wait)


@dataclass
class Speaker:
    uid: int
    user_name: str
    display_name: str


@dataclass
class Batch:
    """What one turn sends the model for a set of mailbox items."""

    speakers: list[Speaker]  # unique, in order of their first message; speakers[0] owns the turn (FIFO)
    content: str  # single speaker: their messages; several: "A said …\nB said …" lines
    image_url: str | None  # the newest image, if any (one image per request)
    reply_to: int | None  # Discord message id of the newest item

    @property
    def multi_speaker(self) -> bool:
        return len(self.speakers) > 1


def build_batch(items: Sequence[MailItem], *, display_names: Mapping[int, str] | None = None) -> Batch:
    speakers: dict[int, Speaker] = {}
    overrides = display_names or {}
    for item in items:
        name = overrides.get(item.user_uid, item.display_name)
        speakers.setdefault(item.user_uid, Speaker(item.user_uid, item.user_name, name))
    texts = [(item.user_uid, item.content.strip() or "（傳了一張圖片）") for item in items]
    if len(speakers) > 1:
        labels = speaker_labels({uid: s.display_name for uid, s in speakers.items()}, persona_uid=items[0].persona_uid)
        content = "\n".join(f"{labels[uid]} said {text}" for uid, text in texts)
    else:
        content = "\n".join(text for _, text in texts)
    image = next((item.image_url for item in reversed(items) if item.image_url), None)
    return Batch(list(speakers.values()), content, image, items[-1].discord_msg_id if items else None)


class Mailbox:
    def __init__(self, db: PersonaDatabase, deliver: Callable[[Key, list[MailItem]], Awaitable[None]],
                 mode_of: Callable[[int], str],
                 timing: MailboxTiming | None = None, rng: Callable[[], float] = random.random):
        self.db, self.deliver, self.mode_of = db, deliver, mode_of
        self.timing = timing or MailboxTiming.from_config()
        self._rng = rng
        self._timers: dict[Key, asyncio.Task] = {}  # waiting only; cancelled when a new message moves the deadline
        self._running: set[asyncio.Task] = set()  # flushes in progress; never cancelled by new mail
        self._first_seen: dict[Key, float] = {}
        self._passive_deadline: dict[Key, float] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._closed = False

    def lock(self, persona_uid: int) -> asyncio.Lock:
        """Serializes every turn of a persona (mailbox flushes, /peek)."""
        return self._locks.setdefault(persona_uid, asyncio.Lock())

    def post(self, persona_uid: int, channel_id: int, user_uid: int, user_name: str, display_name: str,
             discord_msg_id: int | None, content: str, image_url: str | None = None) -> MailItem:
        item = self.db.add_mail(persona_uid, channel_id, user_uid, user_name, display_name, discord_msg_id, content,
                                image_url)
        self._schedule((persona_uid, channel_id))
        return item

    def resume(self) -> int:
        """Answer mail left over from before a restart. Returns how many mailboxes were scheduled."""
        keys = self.db.pending_mail_keys()
        for key in keys:
            self._schedule(key, immediately=True)
        return len(keys)

    def pending_count(self, key: Key) -> int:
        return len(self.db.pending_mail(*key))

    def _schedule(self, key: Key, *, immediately: bool = False) -> None:
        if self._closed:
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        first = self._first_seen.setdefault(key, now)
        mode = self.mode_of(key[0])
        if mode == REPLY_PASSIVE and key not in self._passive_deadline:
            self._passive_deadline[key] = now + self.timing.passive_delay + self.timing.passive_jitter * self._rng()
        deadline = now if immediately else flush_deadline(
            mode, now=now, first_seen=first, count=self.pending_count(key), timing=self.timing,
            passive_deadline=self._passive_deadline.get(key))
        if (old := self._timers.pop(key, None)) is not None:
            old.cancel()
        self._timers[key] = loop.create_task(self._wait(key, max(0.0, deadline - now)))

    async def _wait(self, key: Key, delay: float) -> None:
        await asyncio.sleep(delay)
        if self._closed:
            return
        if self._timers.get(key) is asyncio.current_task():
            del self._timers[key]
        await self.flush(key)  # no longer a timer, so new mail cannot cancel this batch

    async def flush(self, key: Key) -> None:
        """Answer the oldest `max_batch` waiting items of one (persona, channel)."""
        task = asyncio.current_task()
        if self._closed or task is None:
            return
        self._running.add(task)
        try:
            await self._flush_batch(key)
        finally:
            self._running.discard(task)

    async def _flush_batch(self, key: Key) -> None:
        persona_uid, channel_id = key
        async with self.lock(persona_uid):
            if self._closed:
                return
            self._first_seen.pop(key, None)
            self._passive_deadline.pop(key, None)
            items = self.db.pending_mail(persona_uid, channel_id, limit=self.timing.max_batch)
            if not items:
                return
            try:
                await self.deliver(key, items)
            except Exception:
                logger.exception("mailbox delivery failed for persona %s in channel %s", persona_uid, channel_id)
            # CancelledError bypasses this fallback. Only a confirmed first chunk can have marked
            # a cancelled batch processed. Ordinary failures and rejections must not retry.
            self.db.mark_mail_processed(item.item_uid for item in items)
        if not self._closed and key not in self._timers and self.db.pending_mail(persona_uid, channel_id, limit=1):
            self._schedule(key, immediately=len(items) >= self.timing.max_batch)

    async def close(self) -> None:
        self._closed = True
        tasks = [*self._timers.values(), *self._running]
        for task in tasks:
            task.cancel()
        self._timers.clear()
        await asyncio.gather(*tasks, return_exceptions=True)
