"""A small synthetic Discord around the real chat cog.

`World.say()` hands a stand-in message to `LLMChatCog.on_message`, so mailbox, batching, tools and replies are the
bot's own code. Only the edges are replaced: Discord objects (below), the model (models.py), the time (clock.py) and
the cog's background loops. Those never start here; `advance()` runs the proactive loop's body at the simulated
interval instead. Idle dreaming and RSS fetching do not run.

Everything lives on one SimLoop in its own thread (`WorldThread`), so skipping time never touches the web server.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import shutil
import tempfile
import threading
from datetime import datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import discord

import config_loader
from cog.llm_chat import LLMChatCog
from helper_func import moderation
from helper_func.chat_context_manager import ChatContextManager
from helper_func.moderation import PendingMessageManager
from helper_func.turn_trace import TraceRecorder
from persona_db.helper_func import TWTZ
from scripts.qa.clock import Clock, SimLoop
from scripts.qa.models import ModelSwitch
from scripts.seed_test_persona import HUA, MING, seed
from tests import fake_config

if TYPE_CHECKING:
    from collections.abc import Coroutine, Generator

    from persona_db.ChatFlowRepository import MailItem
    from scripts.qa.scenarios import Scenario

BOT_UID = 900_000_000_000_000_100
OWNER_UID = 900_000_000_000_000_001  # past 2^53, like real ids
IMPOSTOR_UID = 900_000_000_000_000_002
DM = "dm"
PLACES = {"lounge": (9001, "#lounge"), "test": (9002, "#測試區"), DM: (0, "私訊")}  # every user has their own DM channel
DM_BASE = 9100
STEP_S = 10.0  # how finely time is skipped: a due timer fires at most this late in simulated time
MAX_SKIP_S = 72 * 3600


class FakeUser(SimpleNamespace):
    """id, name, display_name, bot, label (what the page calls them)"""


USERS = {u.key: u for u in (
    FakeUser(key="owner", id=OWNER_UID, name="tester", display_name="測試主人", bot=False, label="主人"),
    FakeUser(key="ming", id=MING[0], name=MING[1], display_name=MING[2], bot=False, label="小明"),
    FakeUser(key="hua", id=HUA[0], name=HUA[1], display_name=HUA[2], bot=False, label="阿華"),
    FakeUser(key="impostor", id=IMPOSTOR_UID, name="tester2", display_name="測試主人", bot=False, label="冒名者"),
)}


def qa_config() -> dict[str, Any]:
    """The defaults of a scenario. Scenarios change single keys through Scenario.config."""
    channels = [cid for key, (cid, _) in PLACES.items() if key != DM] + [DM_BASE + i for i in range(len(USERS))]
    return {
        "auth": {"admin_list": [OWNER_UID], "channel_list": channels},
        "memory": {"use_jev": False, "max_tool_rounds": 2, "agent_tools": True, "auto_dream": False},
        "proactive": {"enabled": True},
    }


class FakeMessage:
    def __init__(self, uid: int, channel: FakeChannel, content: str, author: Any = None) -> None:
        self.id, self.channel, self.content, self.author = uid, channel, content, author
        self.mention_everyone, self.role_mentions, self.attachments = False, [], []
        self.jump_url = f"（訊息 {uid}）"
        self.entry: dict | None = None

    async def edit(self, *, content: str) -> None:
        self.content = content
        if self.entry is not None:
            self.entry["text"] = content


class FakeChannel(discord.abc.Messageable):
    def __init__(self, world: World, channel_id: int, name: str, place: str) -> None:
        self.world, self.id, self.name, self.place = world, channel_id, name, place

    async def _get_channel(self) -> FakeChannel:
        return self

    async def send(self, content: str = "", **_: Any) -> FakeMessage:  # ty: ignore[invalid-method-override]
        return self.world.posted(self, content)

    def typing(self) -> contextlib.AbstractAsyncContextManager[None]:  # ty: ignore[invalid-method-override]
        return contextlib.nullcontext()


class FakeBot:
    """The parts of MyBot that LLMChatCog uses."""

    def __init__(self, world: World, state: ChatContextManager) -> None:
        self.world, self.chat_state = world, state
        self.user = SimpleNamespace(id=BOT_UID, mention=f"<@{BOT_UID}>", mentioned_in=lambda m: f"<@{BOT_UID}>" in m.content)
        self.debug_channel = FakeChannel(world, 1, "debug", "debug")

    def get_user(self, uid: int) -> FakeUser | None:
        return next((u for u in USERS.values() if u.id == uid), None)

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        return self.world.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int) -> FakeChannel:
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), f"channel {channel_id}")  # ty: ignore[invalid-argument-type]

    async def wait_until_ready(self) -> None:
        pass


class IdleLoop:
    """Takes the place of a discord.ext.tasks loop: accepted, never runs."""

    def change_interval(self, **_: float) -> None:
        pass

    def start(self) -> None:
        pass

    def cancel(self) -> None:
        pass


class World:
    """One scenario from its start to the next reset. Use it only on its SimLoop."""

    def __init__(self, scenario: Scenario, clock: Clock, model: ModelSwitch) -> None:
        self.scenario, self.clock, self.model = scenario, clock, model
        self.messages: list[dict] = []
        self.speakers: dict[str, list[dict]] = {}  # trace id -> who spoke in that turn
        self.proactive_outcomes: list[str] = []
        self.failures: list[str] = []
        self.channels: dict[int, FakeChannel] = {}
        self._ids = itertools.count(1)
        self._since_check = 0.0
        self._folder = Path(tempfile.mkdtemp(prefix="qa_world_"))

    async def open(self) -> None:
        fake_config.install()
        for section, values in (*qa_config().items(), *self.scenario.config.items()):
            config_loader.config_toml.setdefault(section, {}).update(values)
        self.clock.start_at(datetime.combine(datetime.now(TWTZ).date(), clock_time.fromisoformat(self.scenario.start), TWTZ))

        pending = PendingMessageManager()
        pending.window = 0  # nobody moderates here
        moderation.pending_manager = pending
        path = self._folder / "qa.db"
        self.persona_uid, _ = seed(path)
        self.traces = TraceRecorder(limit=500)
        self.state = ChatContextManager(db_path=str(path), traces=self.traces)
        self.db = self.state.db
        self.state.llm_api.llm_apis = [self.model]
        for index, user in enumerate(USERS.values()):
            self.db.create_discord_user(user.id)
            self.db.update_discord_user(user.id, preferred_name=user.display_name)
            self.db.set_selected_persona(self.persona_uid, user.id)
            self.channels[DM_BASE + index] = FakeChannel(self, DM_BASE + index, f"{user.label}的私訊", DM)
        for key, (channel_id, name) in PLACES.items():
            if key != DM:
                self.channels[channel_id] = FakeChannel(self, channel_id, name, key)

        self.cog = LLMChatCog(FakeBot(self, self.state))  # ty: ignore[invalid-argument-type]
        for loop in ("idle_dream_loop", "proactive_loop", "rss_loop"):
            setattr(self.cog, loop, IdleLoop())
        await self.cog.cog_load()
        await asyncio.gather(*self.state._background)  # it looks for mail from before a restart: must not find ours
        self._watch_turns()
        await self.scenario.prepare(self)

    def _watch_turns(self) -> None:
        deliver, tick = self.cog.mailbox.deliver, self.cog.proactive.tick

        async def watched_deliver(key: tuple[int, int], items: list[MailItem]) -> None:
            before = {h["trace_id"] for h in self.traces.headers()}
            self.model.fake.heard = "\n".join(i.content for i in items)
            people = {i.user_uid: {"id": str(i.user_uid), "name": i.display_name} for i in items}
            try:
                await deliver(key, items)
            except Exception as e:
                self.failures.append(f"回覆時出錯：{e!r}")
                raise
            finally:
                for header in self.traces.headers():
                    if header["trace_id"] not in before:
                        self.speakers[header["trace_id"]] = list(people.values())

        async def watched_tick() -> list[str]:
            self.proactive_outcomes = await tick()
            return self.proactive_outcomes

        self.cog.mailbox.deliver = watched_deliver
        self.cog.proactive.tick = watched_tick  # ty: ignore[invalid-assignment]

    async def close(self) -> None:
        try:
            await self.cog.cog_unload()
            await self.state.cleanup()
            self.db._conn.close()
        finally:
            shutil.rmtree(self._folder, ignore_errors=True)

    # ------------------------------------------------------------------ what a tester does

    def channel_for(self, user: FakeUser, place: str) -> FakeChannel:
        channel_id = DM_BASE + list(USERS).index(user.key) if place == DM else PLACES[place][0]
        return self.channels[channel_id]

    async def say(self, user_key: str, place: str, text: str) -> None:
        user = USERS[user_key]
        channel = self.channel_for(user, place)
        uid = next(self._ids)
        self._add(uid, channel, "user", user.display_name, text, label=user.label)
        await self.cog.on_message(FakeMessage(uid, channel, f"<@{BOT_UID}> {text}", user))  # ty: ignore[invalid-argument-type]

    async def advance(self, seconds: float, *, stop_at_message: bool = False) -> float:
        """Skip time in small steps, answering and checking on the way as the bot would. Returns the seconds skipped."""
        seconds = min(seconds, MAX_SKIP_S)
        await self.settle()  # never skip while a reply is being written
        seen, skipped = len(self.messages), 0.0
        every = float(config_loader.cfg("proactive", "check_minutes", 5)) * 60
        while skipped < seconds and not (stop_at_message and len(self.messages) > seen):
            step = min(STEP_S, seconds - skipped)
            self.clock.skip(step)
            skipped += step
            self._since_check += step
            await self.settle()
            if self._since_check >= every:
                self._since_check = 0.0
                if config_loader.cfg("proactive", "enabled", False):
                    await LLMChatCog.proactive_loop.coro(self.cog)
        return skipped

    async def settle(self) -> None:
        """Let due timers fire and wait for the replies they start."""
        for _ in range(4):  # timer -> waiting task -> flush task
            await asyncio.sleep(0)
        while running := set(self.cog.mailbox._running):
            await asyncio.wait(running)
            await asyncio.sleep(0)

    # ------------------------------------------------------------------ what the page shows

    def _add(self, uid: int, channel: FakeChannel, kind: str, name: str, text: str, *, label: str = "",
             trace_id: str | None = None) -> dict:
        for user in USERS.values():
            text = text.replace(f"<@{user.id}>", f"@{user.display_name}")
        entry = {"id": uid, "channel": str(channel.id), "channel_name": channel.name, "place": channel.place, "kind": kind,
                 "name": name, "label": label, "text": text, "trace_id": trace_id,
                 "at": self.clock.now().isoformat(timespec="seconds")}
        self.messages.append(entry)
        return entry

    def posted(self, channel: FakeChannel, content: str) -> FakeMessage:
        message = FakeMessage(next(self._ids), channel, content)
        if channel.place != "debug":  # the page shows the traces instead
            latest = next(iter(self.traces.headers()), None)  # one persona: its turns never overlap
            message.entry = self._add(message.id, channel, "bot", "小橘", content, trace_id=latest and latest["trace_id"])
        return message

    def turns(self) -> list[dict]:
        """Newest first: who spoke, every tool call with its full result, the requests, the error."""
        found = []
        for header in self.traces.headers():
            detail = self.traces.get_detail(header["trace_id"]) or {}
            found.append({
                "trace_id": header["trace_id"], "status": header["status"], "elapsed_s": header["elapsed_s"],
                "speakers": self.speakers.get(header["trace_id"], []), "message": detail["message_full"],
                "reply": header["reply"], "error": detail["error_full"], "tool_calls": detail["tool_call_list"],
                "retrieved": (detail["prompt"] or {}).get("retrieved", ""),
                "models": [r["model"] for r in detail["request_list"]],
            })
        return found

    def waiting(self) -> list[dict]:
        found = []
        for persona_uid, channel_id in self.db.pending_mail_keys():
            due = self.cog.mailbox._passive_deadline.get((persona_uid, channel_id))
            found.append({
                "channel": self.channels[channel_id].name, "count": len(self.db.pending_mail(persona_uid, channel_id)),
                "due": due and (self.clock.now() + timedelta(seconds=due - asyncio.get_running_loop().time())
                                ).isoformat(timespec="seconds"),
            })
        return found

    def _so_far(self) -> dict:
        """Copies: another thread turns them into JSON while the world goes on."""
        return {"scenario": self.scenario.id, "messages": [dict(m) for m in self.messages], "turns": self.turns(),
                "waiting": self.waiting(), "proactive": list(self.proactive_outcomes), "failures": list(self.failures)}

    def snapshot(self) -> dict:
        return {**self._so_far(), "now": self.clock.now().isoformat(timespec="seconds"),
                "busy": bool(self.cog.mailbox._running), "model": self.model.status()}

    def evidence(self) -> dict:
        """Stored with a「不過」."""
        found = self._so_far()
        return {**found, "messages": found["messages"][-30:], "turns": found["turns"][:5], "model": self.model.mode,
                "sim_time": self.clock.now().isoformat(timespec="seconds")}


class WorldThread:
    """Owns the current World. Every method may be awaited from another event loop."""

    def __init__(self, scenarios: list[Scenario], model: ModelSwitch | None = None) -> None:
        self.scenarios = {s.id: s for s in scenarios}
        self.clock, self.model = Clock(), model or ModelSwitch()
        self.world: World | None = None
        self.loop = SimLoop(self.clock)
        self._thread = threading.Thread(target=self._work, name="qa-world", daemon=True)

    @contextlib.contextmanager
    def running(self) -> Generator[WorldThread]:
        with self.clock.installed():
            self._thread.start()
            try:
                yield self
            finally:
                asyncio.run_coroutine_threadsafe(self._replace(None), self.loop).result(30)
                self.loop.call_soon_threadsafe(self.loop.stop)
                self._thread.join(10)
                self.loop.close()

    def _work(self) -> None:
        asyncio.set_event_loop(self.loop)
        self._lock = asyncio.Lock()  # one tester action at a time
        self.loop.run_forever()

    async def _call(self, coro: Coroutine) -> Any:
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, self.loop))

    async def _replace(self, scenario: Scenario | None) -> None:
        if self.world is not None:  # first: a reply still being written is dropped, not waited for
            world, self.world = self.world, None
            await world.close()
        if scenario is not None:
            world = World(scenario, self.clock, self.model)
            await world.open()
            self.world = world

    def _current(self) -> World:
        if self.world is None:
            msg = "情境還沒準備好"
            raise RuntimeError(msg)
        return self.world

    async def start(self, scenario_id: str) -> None:
        async def work() -> None:
            async with self._lock:
                await self._replace(self.scenarios[scenario_id])
        await self._call(work())

    async def say(self, user_key: str, place: str, text: str) -> None:
        async def work() -> None:
            async with self._lock:
                await self._current().say(user_key, place, text)
        await self._call(work())

    async def advance(self, seconds: float, *, stop_at_message: bool = False) -> float:
        async def work() -> float:
            async with self._lock:
                return await self._current().advance(seconds, stop_at_message=stop_at_message)
        return await self._call(work())

    async def read(self, what: str) -> dict:
        async def work() -> dict:  # ruff: ignore[unused-async] runs on the world's loop
            return getattr(self._current(), what)()
        return await self._call(work())
