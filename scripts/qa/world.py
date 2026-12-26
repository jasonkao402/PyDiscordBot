"""A small synthetic Discord around the real chat cog.

`World.say()` hands a stand-in message to `LLMChatCog.on_message`, so mailbox, batching, tools and replies are the
bot's own code. Only the edges are replaced: Discord objects (below), the model (models.py), the time (clock.py),
outbound HTTP/DNS (net.py), and explicit `FakeLoop` stand-ins for every `discord.ext.tasks.Loop` on the cog.

Core knows nothing about individual features, scenarios, or loop names. Everything lives on one `SimLoop` in its
own thread (`WorldThread`), so skipping time never touches the web server.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import itertools
import re
import shutil
import sys
import tempfile
import threading
from datetime import datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import tasks

import config_loader
from cog.llm_chat import LLMChatCog
from helper_func import moderation
from helper_func.chat_context_manager import ChatContextManager
from helper_func.moderation import PendingMessageManager
from helper_func.turn_trace import TraceRecorder
from helper_func.webui_bridge import WebUIBridge
from persona_db.helper_func import TWTZ
from scripts.qa.clock import Clock, SimLoop
from scripts.qa.dashboard import DashboardController, DashboardError, dump_toml
from scripts.qa.models import REQUEST_KIND, ModelSwitch
from scripts.qa.net import OutboundGuard
from scripts.seed_test_persona import HUA, MING, seed
from tests import fake_config

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Generator

    from persona_db.ChatFlowRepository import MailItem
    from scripts.qa.scenario import Scenario, ScenarioLoadError

BOT_UID = 900_000_000_000_000_100
OWNER_UID = 900_000_000_000_000_001  # past 2^53, like real ids
IMPOSTOR_UID = 900_000_000_000_000_002
DM = "dm"
PLACES = {"lounge": (9001, "#lounge"), "test": (9002, "#測試區"), DM: (0, "私訊")}  # every user has their own DM channel
DM_BASE = 9100
STEP_S = 10.0  # how finely time is skipped for mailbox timers
MAX_SKIP_S = 72 * 3600
ACTIVITY_LIMIT = 20
_LOOP_ERR_LINE_RE = re.compile(r"^\[[^\]]+\].*(?:\bfailed\b|\berror\b|失敗)|^Traceback \(most recent call last\):", re.IGNORECASE)


class _TeeStdout(io.StringIO):
    """Capture stdout written during a loop tick while still forwarding it to the original stream."""

    def __init__(self, target: Any) -> None:
        super().__init__()
        self._target = target

    def write(self, s: str) -> int:
        if self._target is not None:
            self._target.write(s)
        return super().write(s)

    def flush(self) -> None:
        if self._target is not None:
            self._target.flush()
        super().flush()


class FakeUser(SimpleNamespace):
    """id, name, display_name, bot, label (what the page calls them)"""


USERS = {u.key: u for u in (
    FakeUser(key="owner", id=OWNER_UID, name="tester", display_name="測試主人", bot=False, label="主人"),
    FakeUser(key="ming", id=MING[0], name=MING[1], display_name=MING[2], bot=False, label="小明"),
    FakeUser(key="hua", id=HUA[0], name=HUA[1], display_name=HUA[2], bot=False, label="阿華"),
    FakeUser(key="impostor", id=IMPOSTOR_UID, name="tester2", display_name="測試主人", bot=False, label="冒名者"),
)}


def qa_config() -> dict[str, Any]:
    """The defaults of a scenario. Scenarios change single keys through `Scenario.config`."""
    channels = [cid for key, (cid, _) in PLACES.items() if key != DM] + [DM_BASE + i for i in range(len(USERS))]
    return {
        "auth": {"admin_list": [OWNER_UID], "channel_list": channels},
        "memory": {"use_jev": False, "max_tool_rounds": 2, "agent_tools": True, "auto_dream": False},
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


class WorldNotReadyError(RuntimeError):
    """Raised when no scenario is currently loaded (e.g. prepare failed or between switches)."""


class FakeLoop:
    """Explicit stand-in for a `discord.ext.tasks.Loop` on a cog.

    Replaces every `tasks.Loop` before `cog_load()` without touching `discord.ext.tasks` internals. Follows the
    cog's own `start()`, `stop()`, `cancel()`, and `change_interval()` calls and executes `await coro(cog)`
    synchronously when due during `World.advance()`.
    """

    def __init__(self, name: str, loop: tasks.Loop, cog: Any, clock: Clock) -> None:
        self.name = name
        self.coro = loop.coro
        self.cog = cog
        self.clock = clock
        self.interval_s: float = self._calc_interval(
            seconds=loop.seconds or 0.0,
            minutes=loop.minutes or 0.0,
            hours=loop.hours or 0.0,
        )
        self.running: bool = False
        self.next_due: float | None = None
        self.runs: int = 0
        self._args: tuple[Any, ...] = ()
        self._kwargs: dict[str, Any] = {}
        self._in_tick: bool = False

    @staticmethod
    def _calc_interval(*, seconds: float = 0.0, minutes: float = 0.0, hours: float = 0.0) -> float:
        total = float(seconds) + float(minutes) * 60.0 + float(hours) * 3600.0
        if total <= 0:
            msg = f"迴圈間隔必須大於 0（收到 {total} 秒）"
            raise ValueError(msg)
        return total

    def change_interval(self, *, seconds: float = 0.0, minutes: float = 0.0, hours: float = 0.0) -> None:
        self.interval_s = self._calc_interval(seconds=seconds, minutes=minutes, hours=hours)
        if self.running and not self._in_tick:
            self.next_due = self.clock.time() + self.interval_s

    def start(self, *args: Any, **kwargs: Any) -> None:
        self._args, self._kwargs = args, kwargs
        self.running = True
        self.next_due = self.clock.time() + self.interval_s

    def restart(self, *args: Any, **kwargs: Any) -> None:
        self.start(*args, **kwargs)

    def cancel(self) -> None:
        self.running = False
        self.next_due = None

    def stop(self) -> None:
        self.cancel()

    def is_running(self) -> bool:
        return self.running

    def is_due(self, now: float) -> bool:
        return self.running and self.next_due is not None and now >= self.next_due

    async def run_once(self) -> None:
        self._in_tick = True
        failed = False
        try:
            self.runs += 1
            await self.coro(self.cog, *self._args, **self._kwargs)
        except BaseException:
            failed = True
            self.cancel()
            raise
        finally:
            self._in_tick = False
            if not failed and self.running:
                self.next_due = self.clock.time() + self.interval_s


class World:
    """One scenario from its start to the next reset. Use it only on its SimLoop."""

    def __init__(
        self,
        scenario: Scenario,
        clock: Clock,
        model: ModelSwitch,
        http: OutboundGuard,
        *,
        cog_factory: Callable[[Any], LLMChatCog] | None = None,
    ) -> None:
        self.scenario, self.clock, self.model, self.http = scenario, clock, model, http
        self._cog_factory = cog_factory or LLMChatCog
        self.messages: list[dict] = []
        self.speakers: dict[str, list[dict]] = {}  # trace id -> who spoke in that turn
        self.failures: list[str] = []
        self.channels: dict[int, FakeChannel] = {}
        self.loops: dict[str, FakeLoop] = {}
        self.model_requests: dict[str, int] = {}
        self.activity: list[dict[str, Any]] = []
        self.last_advance: dict[str, Any] | None = None
        self._active_req_counts: dict[str, int] | None = None
        self._active_errors: list[str] | None = None
        self._active_debug: list[str] | None = None
        self._reported_tasks: set[int] = set()
        self._ids = itertools.count(1)
        self._folder = Path(tempfile.mkdtemp(prefix="qa_world_"))
        self.db_path = self._folder / "qa.db"
        self.config_path = self._folder / "config.toml"
        self.bridge: WebUIBridge | None = None
        self._opened = False

    async def open(self) -> None:
        self.http.clear_routes()
        fake_config.install()
        for section, values in (*qa_config().items(), *self.scenario.config.items()):
            if isinstance(values, dict):
                config_loader.config_toml.setdefault(section, {}).update(values)
            else:
                config_loader.config_toml[section] = values
        self.config_path.write_text(dump_toml(config_loader.config_toml), encoding="utf-8")
        self.clock.start_at(datetime.combine(datetime.now(TWTZ).date(), clock_time.fromisoformat(self.scenario.start), TWTZ))

        pending = PendingMessageManager()
        pending.window = 0  # nobody moderates here
        moderation.pending_manager = pending
        self.persona_uid, _ = seed(self.db_path)
        self.traces = TraceRecorder(limit=500)
        self.state = ChatContextManager(db_path=str(self.db_path), traces=self.traces)
        self.db = self.state.db
        self.state.llm_api.llm_apis = [self.model]
        self.model.on_request = self._on_model_request
        for index, user in enumerate(USERS.values()):
            self.db.create_discord_user(user.id)
            self.db.update_discord_user(user.id, preferred_name=user.display_name)
            self.db.set_selected_persona(self.persona_uid, user.id)
            self.channels[DM_BASE + index] = FakeChannel(self, DM_BASE + index, f"{user.label}的私訊", DM)
        for key, (channel_id, name) in PLACES.items():
            if key != DM:
                self.channels[channel_id] = FakeChannel(self, channel_id, name, key)

        self.cog = self._cog_factory(FakeBot(self, self.state))
        self._install_fake_loops()
        self._wrap_state_hooks()
        await self.cog.cog_load()
        self._opened = True
        if self.state._background:
            await asyncio.gather(*list(self.state._background))
        self._watch_turns()
        await self.scenario.prepare(self)

    def _install_fake_loops(self) -> None:
        seen: set[str] = set()
        for name, value in list(vars(self.cog).items()):
            if isinstance(value, tasks.Loop):
                fake = FakeLoop(name, value, self.cog, self.clock)
                setattr(self.cog, name, fake)
                self.loops[name] = fake
                seen.add(name)
        for cls in type(self.cog).__mro__:
            for name, value in vars(cls).items():
                if name in seen:
                    continue
                if isinstance(value, tasks.Loop):
                    fake = FakeLoop(name, value, self.cog, self.clock)
                    setattr(self.cog, name, fake)
                    self.loops[name] = fake
                    seen.add(name)

    def _record_error(self, message: str) -> None:
        self.failures.append(message)
        if self._active_errors is not None:
            self._active_errors.append(message)

    def _on_model_request(self, kind: str) -> None:
        self.model_requests[kind] = self.model_requests.get(kind, 0) + 1
        if self._active_req_counts is not None:
            self._active_req_counts[kind] = self._active_req_counts.get(kind, 0) + 1

    def _wrap_state_hooks(self) -> None:
        orig_complete = self.state.llm_api.complete

        async def tagged_complete(*args: Any, **kwargs: Any) -> Any:
            token = REQUEST_KIND.set(str(kwargs.get("kind", "dream")))
            try:
                return await orig_complete(*args, **kwargs)
            finally:
                REQUEST_KIND.reset(token)

        self.state.llm_api.complete = tagged_complete  # type: ignore[method-assign]

        orig_spawn = self.state.spawn

        def watched_spawn(coro: Coroutine) -> asyncio.Task:
            task = orig_spawn(coro)

            def _on_done(t: asyncio.Task) -> None:
                if not t.cancelled() and (exc := t.exception()) is not None and id(t) not in self._reported_tasks:
                    self._reported_tasks.add(id(t))
                    self._record_error(f"背景任務出錯：{exc!r}")

            task.add_done_callback(_on_done)
            return task

        self.state.spawn = watched_spawn  # type: ignore[method-assign]

        orig_dream = self.state.dream

        async def watched_dream(*args: Any, **kwargs: Any) -> Any:
            result = await orig_dream(*args, **kwargs)
            if not result.ok:
                self._record_error(f"做夢整理失敗：{result.message}")
            return result

        self.state.dream = watched_dream  # type: ignore[method-assign]

    def _watch_turns(self) -> None:
        deliver = self.cog.mailbox.deliver

        async def watched_deliver(key: tuple[int, int], items: list[MailItem]) -> None:
            before = {h["trace_id"] for h in self.traces.headers()}
            self.model.fake.heard = "\n".join(i.content for i in items)
            people = {i.user_uid: {"id": str(i.user_uid), "name": i.display_name} for i in items}
            try:
                await deliver(key, items)
            except Exception as e:
                self._record_error(f"回覆時出錯：{e!r}")
                raise
            finally:
                for header in self.traces.headers():
                    if header["trace_id"] not in before:
                        self.speakers[header["trace_id"]] = list(people.values())

        self.cog.mailbox.deliver = watched_deliver

    async def attach_dashboard(self, base_url: str, *, replay_traces: bool = True) -> None:
        if self.bridge is not None:
            await self.bridge.close()
        bridge = WebUIBridge(base_url=base_url)

        async def checked_post(path: str, body: dict[str, Any]) -> None:
            try:
                res = await bridge._get_event_client().post(path, json=body)
                if res.status_code >= 400:
                    self._record_error(f"推送資料到儀表板失敗（{path} HTTP {res.status_code}）：{res.text[:200]}")
            except Exception as e:
                self._record_error(f"推送資料到儀表板失敗（{path}）：{e!r}")

        bridge._post_quiet = checked_post  # type: ignore[method-assign]
        bridge.attach(self.traces, lambda: self.state)
        self.bridge = bridge
        if replay_traces:
            for header in reversed(self.traces.headers()):
                detail = self.traces.get_detail(header["trace_id"])
                if detail is not None:
                    await bridge._post_quiet(
                        "/internal/trace", {"kind": "trace", "header": header, "detail": detail},
                    )
        await bridge.push_status(self.state)

    async def close(self) -> None:
        try:
            self.model.on_request = None
            if self.bridge is not None:
                await self.bridge.close()
                self.bridge = None
            if self._opened:
                await self.cog.cog_unload()
            if hasattr(self, "state"):
                await self.state.cleanup()
            if hasattr(self, "db"):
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

    async def _run_loop_tick(self, loop: FakeLoop) -> None:
        captured = _TeeStdout(sys.stdout)
        try:
            with contextlib.redirect_stdout(captured):
                await loop.run_once()
        except Exception as e:
            self._record_error(f"背景迴圈 {loop.name} 因錯誤停止（正式環境也會停）：{e!r}")
        finally:
            for raw_line in captured.getvalue().splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if self._active_debug is not None:
                    self._active_debug.append(line)
                if _LOOP_ERR_LINE_RE.search(line):
                    self._record_error(f"背景迴圈 {loop.name} 回報錯誤：{line}")

    async def advance(self, seconds: float, *, stop_at_message: bool = False) -> float:
        """Skip time, firing due mailbox timers and `FakeLoop`s synchronously. Returns seconds skipped."""
        seconds = min(seconds, MAX_SKIP_S)
        await self.settle()  # never skip while a reply is being written
        start_iso = self.clock.now().isoformat(timespec="seconds")
        seen = len(self.messages)
        bot_before = sum(1 for m in self.messages if m["kind"] == "bot")
        outbound_before = len(self.http.log)
        loop_counts: dict[str, int] = {}
        req_counts: dict[str, int] = {}
        advance_errors: list[str] = []
        advance_debug: list[str] = []
        skipped = 0.0

        self._active_req_counts = req_counts
        self._active_errors = advance_errors
        self._active_debug = advance_debug
        try:
            while skipped < seconds and not (stop_at_message and len(self.messages) > seen):
                now = self.clock.time()
                due_deltas = [
                    max(0.0, loop.next_due - now)
                    for loop in self.loops.values()
                    if loop.running and loop.next_due is not None
                ]
                remaining = seconds - skipped
                step = min(STEP_S, remaining, *due_deltas) if due_deltas else min(STEP_S, remaining)
                if step > 0:
                    self.clock.skip(step)
                    skipped += step
                    await self.settle()
                if stop_at_message and len(self.messages) > seen:
                    break
                now = self.clock.time()
                for loop in list(self.loops.values()):
                    if loop.is_due(now):
                        loop_counts[loop.name] = loop_counts.get(loop.name, 0) + 1
                        await self._run_loop_tick(loop)
                        await self.settle()
                        if stop_at_message and len(self.messages) > seen:
                            break
        finally:
            self._active_req_counts = None
            self._active_errors = None
            self._active_debug = None

        bot_sent = sum(1 for m in self.messages if m["kind"] == "bot") - bot_before
        outbound_slice = [dict(e) for e in self.http.log[outbound_before:]]
        nothing = (
            not loop_counts and not req_counts and bot_sent == 0
            and not outbound_slice and not advance_errors and not advance_debug
        )
        report: dict[str, Any] = {
            "from": start_iso,
            "to": self.clock.now().isoformat(timespec="seconds"),
            "skipped_s": round(skipped, 3),
            "loops": loop_counts,
            "model_requests": req_counts,
            "messages_sent": bot_sent,
            "outbound": outbound_slice,
            "errors": advance_errors,
            "debug": advance_debug,
            "nothing_happened": nothing,
        }
        self.last_advance = report
        self.activity.insert(0, report)
        del self.activity[ACTIVITY_LIMIT:]
        if self.bridge is not None:
            await self.bridge.drain()
        return skipped

    async def settle(self) -> None:
        """Let due timers fire and wait for replies, background tasks, and dashboard pushes before skipping clock."""
        for _ in range(4):  # timer -> waiting task -> flush task
            await asyncio.sleep(0)
        while True:
            bridge_tasks = set(self.bridge._tasks) if self.bridge is not None else set()
            pending = set(self.cog.mailbox._running) | set(self.state._background) | bridge_tasks
            if not pending:
                break
            done, _ = await asyncio.wait(pending)
            for task in done:
                if not task.cancelled() and (exc := task.exception()) is not None and id(task) not in self._reported_tasks:
                    self._reported_tasks.add(id(task))
                    self._record_error(f"背景工作出錯：{exc!r}")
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
        if channel.place == "debug":
            if self._active_debug is not None:
                self._active_debug.append(content)
        else:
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
        return {
            "scenario": self.scenario.id,
            "messages": [dict(m) for m in self.messages],
            "turns": self.turns(),
            "waiting": self.waiting(),
            "failures": list(self.failures),
            "loops": {name: loop.runs for name, loop in self.loops.items()},
            "model_requests": dict(self.model_requests),
            "outbound": [dict(e) for e in self.http.log],
            "last_advance": dict(self.last_advance) if self.last_advance else None,
            "activity": [dict(a) for a in self.activity],
        }

    def snapshot(self) -> dict:
        return {
            **self._so_far(),
            "now": self.clock.now().isoformat(timespec="seconds"),
            "busy": bool(self.cog.mailbox._running),
            "model": self.model.status(),
        }

    def evidence(self) -> dict:
        """Stored with a「不過」."""
        found = self._so_far()
        return {
            **found,
            "messages": found["messages"][-30:],
            "turns": found["turns"][:5],
            "model": self.model.mode,
            "sim_time": self.clock.now().isoformat(timespec="seconds"),
        }


class WorldThread:
    """Owns the current World and optional persistent DashboardController. Every method may be awaited cross-loop."""

    def __init__(
        self,
        scenarios: list[Scenario] | tuple[Scenario, ...],
        model: ModelSwitch | None = None,
        *,
        scenario_errors: list[ScenarioLoadError] | tuple[ScenarioLoadError, ...] = (),
        dashboard: DashboardController | None = None,
        cog_factory: Callable[[Any], LLMChatCog] | None = None,
    ) -> None:
        self.scenarios = {s.id: s for s in scenarios}
        self.scenario_errors = list(scenario_errors)
        self.clock, self.model = Clock(), model or ModelSwitch()
        self.dashboard = dashboard
        self._cog_factory = cog_factory
        self.world: World | None = None
        self.last_start_error: str = ""
        self.loop = SimLoop(self.clock)
        self.http = OutboundGuard(self.loop)
        self._thread = threading.Thread(target=self._work, name="qa-world", daemon=True)

    @contextlib.contextmanager
    def running(self) -> Generator[WorldThread]:
        with self.clock.installed(), self.http.installed():
            self._thread.start()
            try:
                yield self
            finally:
                try:
                    asyncio.run_coroutine_threadsafe(self._replace(None), self.loop).result(30)
                finally:
                    if self.dashboard is not None:
                        self.dashboard.close()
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
            world = World(scenario, self.clock, self.model, self.http, cog_factory=self._cog_factory)
            try:
                await world.open()
            except Exception as e:
                self.last_start_error = f"情境 {scenario.id} 準備失敗：{e}"
                await world.close()
                raise
            self.last_start_error = ""
            self.world = world
            if self.dashboard is not None and (self.dashboard.running or self.dashboard.was_started):
                try:
                    self.dashboard.switch(world.db_path, world.config_path, self.clock.time())
                except DashboardError as e:
                    world._record_error(f"儀表板換情境失敗：{e}")
                    raise
                self.http.allowed_loopback_ports.add(self.dashboard.port)
                await world.attach_dashboard(self.dashboard.url, replay_traces=False)

    def _current(self) -> World:
        if self.world is None:
            msg = self.last_start_error or "情境還沒準備好"
            raise WorldNotReadyError(msg)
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
                world = self._current()
                skipped = await world.advance(seconds, stop_at_message=stop_at_message)
                if self.dashboard is not None and (self.dashboard.running or self.dashboard.was_started):
                    try:
                        self.dashboard.sync_clock(self.clock.time())
                    except DashboardError as e:
                        world._record_error(f"儀表板時間同步失敗：{e}")
                        raise
                return skipped
        return await self._call(work())

    async def open_dashboard(self) -> dict[str, Any]:
        async def work() -> dict[str, Any]:
            async with self._lock:
                world = self._current()
                if self.dashboard is None:
                    msg = "這個測試台實例沒有設定儀表板控制器。"
                    raise DashboardError(msg)
                status = self.dashboard.ensure_started(world.db_path, world.config_path, self.clock.time())
                self.http.allowed_loopback_ports.add(self.dashboard.port)
                await world.attach_dashboard(self.dashboard.url, replay_traces=True)
                return status
        return await self._call(work())

    async def read(self, what: str) -> dict:
        async def work() -> dict:  # ruff: ignore[unused-async] runs on the world's loop
            data = getattr(self._current(), what)()
            if what == "snapshot" and self.dashboard is not None:
                data["dashboard"] = self.dashboard.status()
            return data
        return await self._call(work())
