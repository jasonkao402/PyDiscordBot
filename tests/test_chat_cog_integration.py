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

from discord.abc import Messageable

from tests import fake_config

fake_config.install()

from cog.llm_chat import LLMChatCog  # ruff: ignore[module-import-not-at-top-of-file]
from config_loader import config_toml  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func import moderation, rss_feed  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.chat_context_manager import ChatContextManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.utilFunc import TWTZ  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.ChatFlowRepository import REPLY_PASSIVE  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.DatabaseModels import ORIGIN_PROACTIVE, user_subject  # ruff: ignore[module-import-not-at-top-of-file]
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

    def _prepare_proactive(self) -> None:
        self.db.set_persona_flow(self.pid, proactive=True)
        self.db.set_proactive_opt_in(101, True)
        mail = self.db.add_mail(self.pid, 72, 101, "user101", "小明", None, "晚安")
        self.db.mark_mail_processed([mail.item_uid])
        today = datetime.now(TWTZ).date()
        page = f"# 小明\n## 基本與近況\n- {today.month}/{today.day} 期末考"
        self.db.commit_dream(self.pid, [(user_subject(101), page)], [], [])
        self.client.completions.script.append(resp("考試加油"))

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

    async def test_proactive_send_failure_rolls_back_turn_and_pending_state(self):
        self._prepare_proactive()
        self.channels[72].send.side_effect = PermissionError
        await self.cog.proactive_loop()
        self.channels[72].send.assert_awaited_once()
        self.assertEqual(self.db.list_chat_interactions_for_persona(self.pid), [])
        self.assertFalse(self.state.llm_api.persona_session_memory[self.pid])
        state = self.db.get_proactive_state(101, self.pid)
        self.assertIsNone(state.pending_msg_uid)
        self.assertIsNone(state.pending_since)
        self.assertIsNone(state.last_sent_at)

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
