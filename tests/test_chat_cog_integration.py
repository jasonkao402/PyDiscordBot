"""Offline Discord boundaries around the real chat cog, mailbox and scheduled loops."""
from __future__ import annotations

import asyncio
import json
import unittest
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from discord import Interaction
from discord.abc import Messageable
from discord.ext import commands

from tests import fake_config

fake_config.install()

from cog.llm_chat import LLMChatCog  # ruff: ignore[module-import-not-at-top-of-file]
from config_loader import config_toml  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func import moderation, rss_feed  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.chat_context_manager import ChatContextManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.discord_util import long_message_splitter  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.utilFunc import TWTZ  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.ChatFlowRepository import REPLY_PASSIVE  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.DatabaseModels import ORIGIN_PROACTIVE, user_subject  # ruff: ignore[module-import-not-at-top-of-file]
from setup_bot import MyBot  # ruff: ignore[module-import-not-at-top-of-file]
from tests.fake_llm import FakeClient, resp, tool_call  # ruff: ignore[module-import-not-at-top-of-file]


def capture_reply(queue: asyncio.Queue[str]):
    def send(content: str) -> SimpleNamespace:
        queue.put_nowait(content)
        return SimpleNamespace(content=content)
    return send


class TestChatCog(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(config_toml, {
            **deepcopy(fake_config.FAKE_CONFIG),
            "auth": {"channel_list": [71, 72]},
            "mailbox": {"reactive_debounce_seconds": 0.01, "passive_delay_seconds": 600,
                        "passive_jitter_seconds": 0, "passive_flush_count": 5},
            "memory": {**fake_config.FAKE_CONFIG["memory"], "dream_mode": "ops", "auto_dream": False},
            "proactive": {"quiet_hours": ["00:00", "00:00"], "min_idle_minutes": 0},
            "discord_bot": {"turn_debug": False},
        }, clear=True))
        manager = moderation.PendingMessageManager()
        manager.window = 0.001
        self.enterContext(patch.object(moderation, "pending_manager", manager))
        self.state = ChatContextManager(db_path=":memory:")
        self.db = self.state.db
        self.addCleanup(self.db._conn.close)
        self.pid = self.db.create_persona("小綠", "你是小綠。", 101, True)
        self.users = {}
        for uid in (101, 202, 303):
            self.users[uid] = SimpleNamespace(id=uid, name=f"user{uid}", display_name="小明" if uid != 303 else "小花",
                                              bot=False)
            self.db.create_discord_user(uid)
            self.assertTrue(self.db.set_selected_persona(self.pid, uid))
        self.channels = {}
        self.replies = {}
        for channel_id in (71, 72):
            channel = MagicMock(spec=Messageable)
            channel.id = channel_id
            channel.typing.return_value = nullcontext()
            queue = asyncio.Queue()
            channel.send = AsyncMock(side_effect=capture_reply(queue))
            self.channels[channel_id] = channel
            self.replies[channel_id] = queue
        # Hold automatic startup at Discord readiness. Tests invoke loop bodies explicitly.
        bot = SimpleNamespace(chat_state=self.state, debug_channel=None, get_channel=self.channels.get,
                              get_user=self.users.get, wait_until_ready=asyncio.Event().wait,
                              user=SimpleNamespace(id=99, mention="<@99>", mentioned_in=lambda m: "<@99>" in m.content))
        self.cog = LLMChatCog(bot)
        await self.cog.cog_load()
        self.addAsyncCleanup(self._unload)
        self.client = FakeClient([])
        self.state.llm_api.llm_apis = [self.client]
        self.message_id = 0

    async def _unload(self) -> None:
        await self.cog.cog_unload()
        # _resume_mailbox is still waiting on the fake Discord ready event.
        tasks = list(self.state._background)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _mention(self, uid: int, text: str, channel: int = 71) -> None:
        self.message_id += 1
        await self.cog.on_message(SimpleNamespace(
            id=self.message_id, author=self.users[uid], channel=self.channels[channel], content=f"<@99> {text}",
            mention_everyone=False, role_mentions=[], attachments=[]))

    async def _reply(self, channel: int = 71) -> str:
        return await asyncio.wait_for(self.replies[channel].get(), timeout=3)

    def _reply_with_note(self, text: str = "好") -> None:
        self.client.completions.script.append(resp(text, [
            tool_call("c1", "remember", {"content": "週末要去看牙醫"})]))

    def _assert_no_turn(self) -> None:
        self.assertEqual(self.db.list_chat_interactions_for_persona(self.pid), [])
        self.assertEqual(self.db.list_memory_notes(self.pid), [])
        self.assertEqual(self.state.llm_api.inspect_memory(self.pid), [])
        self.assertEqual(self.db.get_persona_no_check(self.pid).interaction_count, 0)
        self.assertEqual(self.db.get_discord_user(101).interaction_count, 0)
        self.assertEqual(self.state.traces.in_flight(), [])
        [trace] = self.state.traces.headers()
        self.assertEqual((trace["status"], trace["tool_calls"]), ("error", 1))

    def _assert_committed(self, *, proactive: bool) -> None:
        [turn] = self.db.list_chat_interactions_for_persona(self.pid)
        [note] = self.db.list_memory_notes(self.pid)
        [session] = self.state.llm_api.inspect_memory(self.pid)
        self.assertEqual((session.msg_uid, note.source_msg_uid), (turn.msg_uid, turn.msg_uid))
        self.assertEqual(self.db.get_persona_no_check(self.pid).interaction_count, int(not proactive))
        self.assertEqual(self.db.get_discord_user(101).interaction_count, int(not proactive))
        self.assertEqual(self.db.pending_mail_keys(), [])
        if proactive:
            st = self.db.get_proactive_state(101, self.pid)
            self.assertEqual(st.pending_msg_uid, turn.msg_uid)
            self.assertIsNotNone(st.pending_since)
            self.assertEqual(st.pending_since, st.last_sent_at)

    async def test_mailbox_failed_first_chunk_is_processed_without_a_turn(self):
        self._reply_with_note()
        self.channels[71].send.side_effect = PermissionError
        await self._mention(101, "記住喔")
        with self.assertLogs("helper_func.mailbox", level="ERROR"):
            await self.cog.mailbox.flush((self.pid, 71))
        self.channels[71].send.assert_awaited_once()
        self.assertEqual(self.cog.mailbox.resume(), 0)
        self._assert_no_turn()

    async def test_peek_failed_first_chunk_has_no_turn(self):
        config_toml["obs_peek"] = {"enabled": True}
        self._reply_with_note()
        ctx = SimpleNamespace(author=self.users[101], channel=self.channels[71], defer=AsyncMock(),
                              typing=nullcontext, send=AsyncMock(side_effect=PermissionError))
        with patch("cog.llm_chat.fetch_obs_grid", return_value="AAAA"), self.assertRaises(PermissionError):
            await self.cog.peek.callback(self.cog, ctx, prompt="看畫面")
        ctx.send.assert_awaited_once()
        self._assert_no_turn()

    async def test_unload_cancels_first_send_and_keeps_mail_pending(self):
        entered = asyncio.Event()

        async def stall(_text: str) -> None:
            entered.set()
            await asyncio.Event().wait()

        self._reply_with_note()
        self.channels[71].send.side_effect = stall
        await self._mention(101, "記住喔")
        await asyncio.wait_for(entered.wait(), timeout=3)
        await self.cog.cog_unload()
        self.assertEqual(self.cog.mailbox.pending_count((self.pid, 71)), 1)
        self._assert_no_turn()

    async def test_unload_during_second_chunk_prevents_replay_after_reload(self):
        second = asyncio.Event()

        async def send(content: str) -> SimpleNamespace:
            if self.channels[71].send.await_count == 2:
                second.set()
                await asyncio.Event().wait()
            return SimpleNamespace(content=content)

        self._reply_with_note("好" * 2100)
        self.channels[71].send.side_effect = send
        with patch.object(self.db, "mark_mail_processed", wraps=self.db.mark_mail_processed) as mark:
            await self._mention(101, "記住喔")
            await asyncio.wait_for(second.wait(), timeout=3)
            self._assert_committed(proactive=False)
            await self.cog.cog_unload()
            mark.assert_called_once()
        self.assertEqual(self.state.traces.in_flight(), [])
        self._assert_committed(proactive=False)
        await self.cog.cog_load()
        self.assertEqual(self.cog.mailbox.resume(), 0)

    async def _partial_send(self, error: BaseException, *, proactive: bool) -> None:
        if proactive:
            self._prepare_proactive("好" * 2100)
        else:
            self.db.add_mail(self.pid, 71, 101, "user101", "小明", None, "早安")
            self._reply_with_note("好" * 2100)
        channel = self.channels[72 if proactive else 71]

        def send(content: str) -> SimpleNamespace:
            if channel.send.await_count == 2:
                self._assert_committed(proactive=proactive)
                raise error
            return SimpleNamespace(content=content)

        channel.send.side_effect = send
        with patch.object(self.state, "should_dream", return_value=False) as dream:
            with self.assertRaises(type(error)) as raised:
                if proactive:
                    await self.cog.proactive.tick()
                else:
                    await self.cog._deliver_mail((self.pid, 71), self.db.pending_mail(self.pid, 71))
            self.assertIs(raised.exception, error)
            await asyncio.sleep(0)
            dream.assert_called_once_with(self.pid)
        self.assertEqual(channel.send.await_count, 2)
        self.assertEqual(self.state.traces.in_flight(), [])
        self._assert_committed(proactive=proactive)

    async def test_mailbox_partial_failure(self):
        await self._partial_send(PermissionError(), proactive=False)

    async def test_mailbox_partial_cancellation(self):
        await self._partial_send(asyncio.CancelledError(), proactive=False)

    async def test_proactive_partial_failure(self):
        await self._partial_send(PermissionError(), proactive=True)

    async def test_proactive_partial_cancellation(self):
        await self._partial_send(asyncio.CancelledError(), proactive=True)

    async def test_interaction_commit_precedes_original_response_lookup(self):
        target = MagicMock(spec=Interaction)
        target.response.is_done.return_value = False
        target.response.send_message = AsyncMock()
        target.original_response.side_effect = asyncio.CancelledError
        commit = MagicMock()
        with self.assertRaises(asyncio.CancelledError):
            await long_message_splitter(target, "hi", on_first_chunk=commit)
        target.response.send_message.assert_awaited_once()
        commit.assert_called_once_with()

    async def test_same_name_notes_and_pages_follow_uid(self):
        self.db.commit_dream(self.pid, [(user_subject(101), "# 小明\n- 愛貓"),
                                        (user_subject(202), "# 小明\n- 愛狗")], [], [])
        note = "週五要去看牙醫"
        self.client.completions.script.append(resp("記下了", [
            tool_call("c1", "remember", {"about": "小明#6a44b07c", "content": note})]))
        await self._mention(101, "早安")
        await self._mention(202, "請記住我" + note)
        self.assertIn("-# <@101> <@202>\n記下了", await self._reply())
        self.assertEqual({uid: p.name for uid, p in self.cog.discord_user_cache.items()},
                         {101: "user101", 202: "user202"})
        [turn] = self.db.list_chat_interactions_for_persona(self.pid)
        self.assertEqual(turn.participant_uids, [101, 202])
        self.assertEqual(turn.user_prompt, "小明#475c4e36 said 早安\n小明#6a44b07c said 請記住我" + note)
        [request] = self.client.completions.calls
        sent = next(m["content"] for m in reversed(request["messages"]) if m["role"] == "user")
        for tag, fact in (("475c4e36", "愛貓"), ("6a44b07c", "愛狗")):
            marker = f"<關於小明#{tag}的記憶>"
            self.assertIn(marker, sent)
            block = sent.split(marker)[1].split("</")[0]
            self.assertIn(fact, block)
        [saved] = self.db.list_memory_notes(self.pid)
        self.assertEqual((saved.user_uid, saved.content, saved.source_msg_uid), (202, note, turn.msg_uid))

    async def test_ambiguous_name_cannot_write_to_first_speaker(self):
        # No inline answer: the model receives the tool result with or without inline retries.
        self.client.completions.script.extend([
            resp(tool_calls=[tool_call("c1", "remember", {"about": "小明", "content": "週五要去看牙醫"})]),
            resp("請確認是哪位小明"),
        ])
        await self._mention(101, "早安")
        await self._mention(202, "請記住我週五要去看牙醫")
        self.assertIn("請確認", await self._reply())
        [result] = [m for m in self.client.completions.calls[-1]["messages"] if m["role"] == "tool"]
        self.assertIn("小明#475c4e36", result["content"])
        self.assertIn("小明#6a44b07c", result["content"])
        self.assertEqual(self.db.list_memory_notes(self.pid), [])

    async def test_channels_are_independent(self):
        self.client.completions.script.extend([resp("收到"), resp("收到")])
        await self._mention(101, "早安")
        await self._mention(303, "午安", 72)
        await self._mention(202, "晚安")
        self.assertIn("-# <@101> <@202>\n收到", await self._reply())
        self.assertEqual(await self._reply(72), "# 小綠\n收到")
        turns = self.db.list_chat_interactions_for_persona(self.pid)
        self.assertCountEqual([t.user_prompt for t in turns],
                              ["小明#475c4e36 said 早安\n小明#6a44b07c said 晚安", "午安"])
        self.assertEqual(len(self.client.completions.calls), 2)

    async def test_passive_fifth_mention_wakes_mailbox(self):
        self.db.set_persona_flow(self.pid, reply_mode=REPLY_PASSIVE)
        self.client.completions.script.append(resp("一起回"))
        for i in range(1, 5):
            await self._mention(101, str(i))
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.db.pending_mail(self.pid, 71)), 4)
        self.assertEqual(self.client.completions.calls, [])
        await self._mention(101, "5")
        self.assertIn("一起回", await self._reply())
        [turn] = self.db.list_chat_interactions_for_persona(self.pid)
        self.assertEqual(turn.user_prompt, "1\n2\n3\n4\n5")
        self.assertEqual(self.db.pending_mail(self.pid, 71), [])

    def _seed_dream(self) -> dict[int, str]:
        facts = {101: "喜歡騎車", 202: "週末學畫", 303: "在養烏龜"}
        self.db.commit_dream(self.pid, [(user_subject(uid), f"# 人物\n## 基本與近況\n- 原有資料{uid}")
                                        for uid in facts], [], [])
        for uid, fact in facts.items():
            self.db.create_memory_note(self.pid, uid, fact)
        return facts

    async def test_idle_dream_applies_all_three_notes_to_their_own_pages(self):
        facts = self._seed_dream()
        notes = self.db.list_memory_notes(self.pid, status="pending")
        self.assertEqual([n.user_uid for n in notes], list(facts))
        plan = {
            "ops": [{"subject": f"user:P{i}", "op": "add", "section": "基本與近況", "text": n.content}
                    for i, n in enumerate(notes, 1)],
            "notes": [{"note_id": n.note_uid, "verdict": "integrated", "reason": "本人提供"} for n in notes],
        }
        self.client.completions.script.append(resp(json.dumps(plan, ensure_ascii=False)))
        await self.cog.idle_dream_loop()
        [request] = self.client.completions.calls
        prompt = request["messages"][-1]["content"]
        self.assertEqual([(n.user_uid, n.status) for n in self.db.list_memory_notes(self.pid)],
                         [(uid, "integrated") for uid in facts])
        for uid, fact in facts.items():
            self.assertIn(fact, prompt)
            page = self.db.get_memory_page(self.pid, user_subject(uid)).content
            self.assertIn(f"## 基本與近況\n- 原有資料{uid}", page)
            self.assertEqual([f for f in facts.values() if f in page], [fact])

    async def test_invalid_dream_keeps_notes_pending_and_pages_intact(self):
        facts = self._seed_dream()
        before = self.db.list_memory_pages(self.pid)
        self.client.completions.script.append(resp("invalid JSON"))
        await self.cog.idle_dream_loop()
        self.assertEqual(len(self.client.completions.calls), 1)
        self.assertEqual([(n.user_uid, n.status) for n in self.db.list_memory_notes(self.pid)],
                         [(uid, "pending") for uid in facts])
        self.assertEqual(self.db.list_memory_pages(self.pid), before)

    def _prepare_proactive(self, text: str = "考試加油") -> None:
        self.db.set_persona_flow(self.pid, proactive=True)
        self.db.set_proactive_opt_in(101, True)
        mail = self.db.add_mail(self.pid, 72, 101, "user101", "小明", None, "晚安")
        self.db.mark_mail_processed([mail.item_uid])
        today = datetime.now(TWTZ).date()
        page = f"# 小明\n## 基本與近況\n- {today.month}/{today.day} 期末考"
        self.db.commit_dream(self.pid, [(user_subject(101), page)], [], [])
        self._reply_with_note(text)

    async def test_proactive_posts_to_last_channel_and_tracks_turn(self):
        self._prepare_proactive()
        await self.cog.proactive_loop()
        self.channels[72].send.assert_awaited_once_with("# 小綠\n-# <@101>\n考試加油")
        self.channels[71].send.assert_not_awaited()
        [turn] = self.db.list_chat_interactions_for_persona(self.pid)
        self.assertEqual((turn.origin, turn.user_uid), (ORIGIN_PROACTIVE, 101))
        state = self.db.get_proactive_state(101, self.pid)
        self.assertEqual(state.pending_msg_uid, turn.msg_uid)
        self.assertIsNotNone(state.pending_since)

    async def _failed_proactive(self, error: BaseException) -> None:
        self._prepare_proactive()
        self.channels[72].send.side_effect = error
        with patch.object(self.state, "goback") as goback, patch.object(self.state, "should_dream") as dream:
            if isinstance(error, asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError) as raised:
                    await self.cog.proactive_loop()
                self.assertIs(raised.exception, error)
            else:
                await self.cog.proactive_loop()
            await asyncio.sleep(0)
            goback.assert_not_called()
            dream.assert_not_called()
        self.channels[72].send.assert_awaited_once()
        self._assert_no_turn()
        state = self.db.get_proactive_state(101, self.pid)
        self.assertIsNone(state.pending_msg_uid)
        self.assertIsNone(state.pending_since)
        self.assertIsNone(state.last_sent_at)

    async def test_proactive_send_failure(self):
        await self._failed_proactive(PermissionError())

    async def test_proactive_send_cancellation(self):
        await self._failed_proactive(asyncio.CancelledError())

    async def _debug_failure(self, error: BaseException, *, proactive: bool) -> None:
        def debug(*_args: object) -> None:
            self._assert_committed(proactive=proactive)
            raise error

        def check_dream(_pid: int) -> bool:
            self._assert_committed(proactive=proactive)
            return False

        self.cog._post_turn_debug = AsyncMock(side_effect=debug)
        self.state.should_dream = MagicMock(side_effect=check_dream)
        previous = self.state._background.copy()
        if proactive:
            self._prepare_proactive()
            self.assertEqual(await self.cog.proactive.tick(), [f"101@{self.pid}: sent (date)"])
        else:
            self.db.add_mail(self.pid, 71, 101, "user101", "小明", None, "早安")
            self._reply_with_note()
            await self.cog.mailbox.flush((self.pid, 71))
        tasks = self.state._background - previous
        with self.assertLogs("helper_func.chat_context_manager") if isinstance(error, Exception) else nullcontext():
            results = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual([type(r) for r in results if isinstance(r, BaseException)], [type(error)])
        self.cog._post_turn_debug.assert_awaited_once()
        self.state.should_dream.assert_called_once_with(self.pid)
        self._assert_committed(proactive=proactive)

    async def test_mailbox_debug_failure(self):
        await self._debug_failure(PermissionError(), proactive=False)

    async def test_mailbox_debug_cancellation(self):
        await self._debug_failure(asyncio.CancelledError(), proactive=False)

    async def test_proactive_debug_failure(self):
        await self._debug_failure(PermissionError(), proactive=True)

    async def test_proactive_debug_cancellation(self):
        await self._debug_failure(asyncio.CancelledError(), proactive=True)

    async def test_rss_records_failure_and_still_stores_next_feed(self):
        config_toml["rss"] = {"enabled": True, "feed": [
            {"name": name, "url": f"https://example.org/{name}"} for name in ("bad", "good")]}
        item = rss_feed.ParsedItem("1", "新文章", "摘要", "https://example.org/1", None)
        with patch.object(rss_feed, "fetch_feed", side_effect=[ValueError("broken"), rss_feed.FetchResult([item])]) as fetch:
            await self.cog.rss_loop()
        self.assertEqual([call.args[1] for call in fetch.await_args_list],
                         ["https://example.org/bad", "https://example.org/good"])
        self.assertEqual(self.db.get_feed_state("bad").last_error, "broken")
        self.assertIsNone(self.db.get_feed_state("good").last_error)
        [stored] = self.db.list_feed_items()
        self.assertEqual((stored.feed_name, stored.title), ("good", "新文章"))


class TestShutdown(unittest.IsolatedAsyncioTestCase):
    async def test_close_drains_cog_and_background_before_clients_even_on_error(self):
        self.enterContext(patch.dict(config_toml, deepcopy(fake_config.FAKE_CONFIG), clear=True))
        bot = MyBot()
        state = ChatContextManager(db_path=":memory:")
        self.addCleanup(state.db._conn.close)
        bot._chat_state = state
        bot.wait_until_ready = asyncio.Event().wait
        cog = LLMChatCog(bot)
        events: list[str] = []

        async def work(name: str) -> None:
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                events.append(name)

        async def wait_loop(loop_cog: LLMChatCog) -> None:
            self.assertIs(loop_cog, cog)
            await work("loop")

        for loop in (cog.idle_dream_loop, cog.rss_loop, cog.proactive_loop):
            loop.before_loop(wait_loop)
        await bot.add_cog(cog)
        cog.rss_loop.start()
        cog.proactive_loop.start()
        state.spawn(work("background"))
        pid = state.db.create_persona("小綠", "貓", 101, True)
        state.db.add_mail(pid, 71, 101, "user", "小明", None, "hi")
        started = asyncio.Event()

        async def deliver(*_args: object) -> None:
            started.set()
            await work("mail")

        cog.mailbox.deliver = deliver
        cog.mailbox.resume()
        await asyncio.wait_for(started.wait(), timeout=3)

        def fail_llm() -> None:
            events.append("llm")
            raise OSError

        state.llm_api.cleanup = AsyncMock(side_effect=fail_llm)
        state.jev_api = SimpleNamespace(cleanup=AsyncMock(side_effect=lambda: events.append("jev")))
        bot.bridge = SimpleNamespace(close=AsyncMock(side_effect=lambda: events.append("bridge")))
        with self.assertRaises(OSError):
            await bot.close()
        self.assertCountEqual(events[:4], ["loop", "loop", "loop", "mail"])
        self.assertEqual(events[4:], ["background", "llm", "jev", "bridge"])
        self.assertFalse(state._background)
        self.assertEqual(cog.mailbox.pending_count((pid, 71)), 1)

    async def test_super_close_failure_still_cleans_up_state_and_bridge(self):
        bot = MyBot()
        bot._chat_state = SimpleNamespace(cleanup=AsyncMock())
        bot.bridge = SimpleNamespace(close=AsyncMock())
        with patch.object(commands.Bot, "close", side_effect=OSError), self.assertRaises(OSError):
            await bot.close()
        bot._chat_state.cleanup.assert_awaited_once()
        bot.bridge.close.assert_awaited_once()
