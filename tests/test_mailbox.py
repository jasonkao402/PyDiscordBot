"""Mailbox batching (reactive / passive) and turns with several speakers.

Offline: in-memory DB, fake LLM, millisecond timings.
    python -m unittest tests.test_mailbox
"""
from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import fake_config

fake_config.install()

from cog.llm_chat import LLMChatCog  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func import dreaming, moderation  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.chat_context_manager import ChatContextManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.llm_agent_API import LLMAPI  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.mailbox import Mailbox, MailboxTiming, build_batch, flush_deadline  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.moderation import PendingMessageManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.prompt_preset import build_layout_segments  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.utilFunc import UserDict, speaker_labels, speaker_tag  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.ChatFlowRepository import REPLY_PASSIVE, REPLY_REACTIVE, MailItem  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.DatabaseModels import user_subject  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.PersonaDatabase import PersonaDatabase  # ruff: ignore[module-import-not-at-top-of-file]
from tests.fake_llm import FakeClient  # ruff: ignore[module-import-not-at-top-of-file]
from tests.fake_llm import resp as _resp  # ruff: ignore[module-import-not-at-top-of-file]
from tests.fake_llm import tool_call as _tool_call  # ruff: ignore[module-import-not-at-top-of-file]

FAST = MailboxTiming(reactive_debounce=0.05, reactive_max_wait=0.3, passive_delay=0.3, passive_jitter=0.0,
                     passive_flush_count=3, max_batch=10)
CH = 777


def _item(uid: int, name: str, text: str, image: str | None = None, msg: int = 1) -> MailItem:
    return MailItem(0, 1, CH, uid, name.lower(), name, msg, text, image, "")


class TestBatchShape(unittest.TestCase):
    def test_single_speaker_messages_are_joined(self):
        batch = build_batch([_item(5, "石蓮", "在嗎", msg=1), _item(5, "石蓮", "", image="u1", msg=2)])
        self.assertFalse(batch.multi_speaker)
        self.assertEqual(batch.content, "在嗎\n（傳了一張圖片）")
        self.assertEqual((batch.image_url, batch.reply_to), ("u1", 2))

    def test_several_speakers_keep_first_come_first_served_order(self):
        batch = build_batch([_item(6, "園崎信", "早"), _item(5, "石蓮", "早安"), _item(6, "園崎信", "今天打副本？")])
        self.assertEqual([s.uid for s in batch.speakers], [6, 5])  # the first sender owns the turn
        self.assertEqual(batch.content, "園崎信#0f1373b8 said 早\n石蓮#c850da22 said 早安\n園崎信#0f1373b8 said 今天打副本？")

    def test_same_names_keep_tags_across_turns_and_order(self):
        items = [_item(101, "小明", "早安"), _item(202, "小明", "請記住我週五要去看牙醫")]
        lines = ["小明#475c4e36 said 早安", "小明#6a44b07c said 請記住我週五要去看牙醫"]
        self.assertEqual(build_batch(items).content, "\n".join(lines))
        self.assertEqual(build_batch(items[::-1]).content, "\n".join(lines[::-1]))
        self.assertEqual(build_batch(items).content, "\n".join(lines))

    def test_shared_prefix_never_changes_tags_as_speakers_join_and_leave(self):
        items = [_item(198, "甲", "a"), _item(5, "丙", "c"), _item(224, "乙", "b")]
        lines = ["甲#c3445a85 said a", "丙#c850da22 said c", "乙#c3442f74 said b"]
        for size in (2, 3, 2):
            self.assertEqual(build_batch(items[:size]).content, "\n".join(lines[:size]))

    def test_deadlines(self):
        self.assertEqual(flush_deadline(REPLY_REACTIVE, now=10, first_seen=10, count=1, timing=FAST,
                                        passive_deadline=None), 10.05)
        self.assertEqual(flush_deadline(REPLY_REACTIVE, now=10.29, first_seen=10, count=9, timing=FAST,
                                        passive_deadline=None), 10.3)  # max wait caps the debounce
        self.assertEqual(flush_deadline(REPLY_PASSIVE, now=10, first_seen=9, count=1, timing=FAST,
                                        passive_deadline=12), 12)
        self.assertEqual(flush_deadline(REPLY_PASSIVE, now=10, first_seen=9, count=3, timing=FAST,
                                        passive_deadline=12), 10)  # enough mail: answer now


class TestMailboxScheduling(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = PersonaDatabase(":memory:")
        self.pid = self.db.create_persona("哈基亞", "你是貓娘女僕。", 1, True)
        self.delivered: list[list[str]] = []
        self.gate: asyncio.Event | None = None

        async def deliver(_key: tuple[int, int], items: list[MailItem]) -> None:
            if self.gate is not None:
                await self.gate.wait()
            self.delivered.append([i.content for i in items])

        self.box = Mailbox(self.db, deliver, lambda pid: self.db.get_persona_flow(pid)[0], timing=FAST)

    async def asyncTearDown(self):
        await self.box.close()

    def _post(self, text: str, uid: int = 5) -> None:
        self.box.post(self.pid, CH, uid, "u", "U", None, text)

    async def test_reactive_burst_becomes_one_turn(self):
        for text in ("a", "b", "c"):
            self._post(text)
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.15)
        self.assertEqual(self.delivered, [["a", "b", "c"]])
        self.assertEqual(self.db.pending_mail(self.pid, CH), [])

    async def test_passive_waits_then_answers_early_when_mail_piles_up(self):
        self.db.set_persona_flow(self.pid, reply_mode=REPLY_PASSIVE)
        self._post("one")
        await asyncio.sleep(0.1)
        self.assertEqual(self.delivered, [])  # passive: still waiting
        self._post("two")
        self._post("three")  # passive_flush_count reached
        await asyncio.sleep(0.05)
        self.assertEqual(self.delivered, [["one", "two", "three"]])

    async def test_mail_arriving_during_a_reply_is_the_next_batch_and_never_interrupts_it(self):
        self.gate = asyncio.Event()
        self._post("first")
        await asyncio.sleep(0.1)  # the first batch is now being answered (blocked on the gate)
        self._post("second")
        await asyncio.sleep(0.1)
        self.gate.set()
        await asyncio.sleep(0.15)
        self.assertEqual(self.delivered, [["first"], ["second"]])

    async def test_failed_delivery_is_not_retried_and_resume_answers_leftovers(self):
        self.box.deliver = AsyncMock(side_effect=RuntimeError("LLM down"))
        self._post("x")
        await asyncio.sleep(0.15)
        self.assertEqual(self.db.pending_mail(self.pid, CH), [])  # marked processed, no retry loop

        self.db.add_mail(self.pid, CH, 5, "u", "U", None, "left before restart")
        fresh = Mailbox(self.db, lambda _k, items: self._record(items), lambda _pid: REPLY_PASSIVE, timing=FAST)
        self.assertEqual(fresh.resume(), 1)
        await asyncio.sleep(0.05)
        self.assertEqual(self.delivered, [["left before restart"]])  # answered at once, even when passive
        await fresh.close()

    async def _record(self, items: list[MailItem]) -> None:
        self.delivered.append([i.content for i in items])

    async def test_close_waits_for_cancelled_delivery_and_resume_replays_once(self):
        entered, finished = asyncio.Event(), asyncio.Event()

        async def blocked(_key: tuple[int, int], items: list[MailItem]) -> None:
            entered.set()
            try:
                await asyncio.Event().wait()
                await self._record(items)
            finally:
                await asyncio.sleep(0)
                finished.set()

        self.box.deliver = blocked
        self._post("waiting")
        await asyncio.wait_for(entered.wait(), timeout=2)
        with patch.object(self.db, "mark_mail_processed", wraps=self.db.mark_mail_processed) as mark:
            await self.box.close()
            mark.assert_not_called()
        self.assertTrue(finished.is_set())
        self.assertFalse(self.box._timers or self.box._running)
        self.assertEqual(self.box.pending_count((self.pid, CH)), 1)
        self.assertEqual(self.delivered, [])

        fresh = Mailbox(self.db, lambda _key, items: self._record(items), lambda _pid: REPLY_REACTIVE, timing=FAST)
        self.addAsyncCleanup(fresh.close)
        self.assertEqual(fresh.resume(), 1)
        await asyncio.gather(*fresh._timers.values())
        self.assertEqual(self.delivered, [["waiting"]])
        self.assertEqual(fresh.resume(), 0)

    async def test_closed_mailbox_persists_late_mail_without_scheduling(self):
        self._post("before")
        timer = self.box._timers[self.pid, CH]
        await self.box.close()
        self.assertTrue(timer.cancelled())
        self._post("late")
        await self.box._wait((self.pid, CH), 0)
        await self.box.flush((self.pid, CH))
        self.assertFalse(self.box._timers or self.box._running)
        self.assertEqual([m.content for m in self.db.pending_mail(self.pid, CH)], ["before", "late"])
        self.assertEqual(self.delivered, [])

    async def test_processed_timestamp_is_written_only_once(self):
        item = self.db.add_mail(self.pid, CH, 5, "u", "U", None, "hello")
        self.assertEqual(self.db.mark_mail_processed([item.item_uid]), 1)
        self.assertEqual(self.db.mark_mail_processed([item.item_uid]), 0)

    async def test_last_channel_is_remembered_per_user(self):
        self.db.create_discord_user(5)
        self._post("hi")
        self.assertEqual(self.db.get_user_flow(5), (CH, False))


class TestMultiSpeakerTurn(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        manager = PendingMessageManager()
        manager.window = 0.01
        moderation.pending_manager = manager
        self.state = ChatContextManager(db_path=":memory:")
        self.db = self.state.db
        pid = self.db.create_persona("哈基亞", "你是貓娘女僕。", 1, True)
        self.persona = self.db.get_persona_no_check(pid)
        self.shilian = UserDict(uid=5, name="shilian", preferred_name="石蓮", descr="寫程式的")
        self.shin = UserDict(uid=6, name="shin", preferred_name="園崎信")
        self.db.commit_dream(pid, [(user_subject(5), "# 石蓮：作者\n- 喜歡貓"), (user_subject(6), "# 園崎信：設定師\n- 喜歡科幻")],
                             [], [])

    async def test_batch_turn_sees_everyone_and_attributes_notes(self):
        client = FakeClient([
            _resp(content="兩位早安！", tool_calls=[_tool_call("c1", "remember", {"content": "園崎信下週要交稿",
                                                                               "about": "園崎信"})]),
        ])
        self.state.llm_api.llm_apis = [client]
        content = build_batch([_item(5, "石蓮", "早"), _item(6, "園崎信", "我下週要交稿")]).content
        response = await self.state.chat(self.persona, self.shilian, content, participants=[self.shilian, self.shin])
        self.assertEqual(response._code, 200, response.response_text)

        sent = next(m["content"] for m in reversed(client.completions.calls[0]["messages"]) if m["role"] == "user")
        self.assertIn("這次有好幾個人說話（依序）：石蓮#c850da22、園崎信#0f1373b8", sent)
        self.assertIn("<關於石蓮#c850da22的記憶>", sent)
        self.assertIn("<關於園崎信#0f1373b8的記憶>", sent)
        self.assertTrue(sent.endswith("石蓮#c850da22 said 早\n園崎信#0f1373b8 said 我下週要交稿"))  # no extra "石蓮 said" prefix

        ci = self.db.get_chat_interaction(response.interaction.msg_uid)
        self.assertEqual((ci.user_uid, ci.participant_uids), (5, [5, 6]))
        self.assertEqual([(n.user_uid, n.content) for n in self.db.list_memory_notes(self.persona.uid)],
                         [(6, "園崎信下週要交稿")])
        history = LLMAPI.expand_chat_interaction_to_messages([ci])
        self.assertEqual(history[0]["content"], content)

        # dreaming shows every speaker of the batch and may update all their pages
        prompt = dreaming.build_dream_ops_prompt(
            persona_name="哈基亞", pages={}, notes=[], turns=[ci], user_names={5: "石蓮", 6: "園崎信"},
            aliases=dreaming.Aliases.build([5, 6]))
        self.assertIn("石蓮、園崎信（P1、P2）：石蓮#c850da22 said 早", prompt)

        # /goback reverts the whole batch
        result = self.state.goback(self.persona.uid)
        self.assertEqual(result.interaction.msg_uid, ci.msg_uid)
        self.assertEqual(self.db.list_memory_notes(self.persona.uid), [])

    def test_single_speaker_keeps_plain_name_and_system_prefix(self):
        single = self.state.build_prompt_layout(self.persona, self.shilian)
        multi = self.state.build_prompt_layout(self.persona, self.shin, participants=[self.shin, self.shilian])
        self.assertEqual(single.system, multi.system)
        self.assertIn("正在說話的人：石蓮\n石蓮 的自我介紹", single.depth0)
        self.assertIn("<關於石蓮的記憶>", single.depth0)
        self.assertNotIn("石蓮#", single.depth0)

    async def _remember_turn(self, about: str | None = None, *, rename: bool = False,
                             followup: list | None = None) -> tuple[str, FakeClient]:
        items = [_item(101, "小明", "早安"), _item(202, "舊名" if rename else "小明", "請記住我週五要去看牙醫")]
        self.db.commit_dream(self.persona.uid, [(user_subject(101), "# 甲\n- 喜歡貓"),
                                                (user_subject(202), "# 乙\n- 喜歡狗")], [], [])
        cog = LLMChatCog(SimpleNamespace(chat_state=self.state, debug_channel=None))
        cog._channel = AsyncMock()
        cog._run_persona_chat = AsyncMock()
        # The second speaker updated the cache after enqueue. The first has no cached entry.
        self.state.discord_user_cache[202] = UserDict(202, "private_login", "小明", "喜歡看海")
        await cog._deliver_mail((self.persona.uid, CH), items)
        call = cog._run_persona_chat.call_args
        _, first, content = call.args
        people = call.kwargs["participants"]
        self.assertEqual(content, "小明#475c4e36 said 早安\n小明#6a44b07c said 請記住我週五要去看牙醫")
        args = {"content": "週五要去看牙醫"}
        if about is not None:
            args["about"] = about
        script = [_resp(content="收到", tool_calls=[_tool_call("c1", "remember", args)]), *(followup or [])]
        client = FakeClient(script)
        self.state.llm_api.llm_apis = [client]
        response = await self.state.chat(self.persona, first, content, participants=people)
        self.assertEqual(response._code, 200, response.response_text)
        sent = next(m["content"] for m in reversed(client.completions.calls[0]["messages"]) if m["role"] == "user")
        self.assertTrue(sent.endswith(content))
        self.assertIn("（依序）：小明#475c4e36、小明#6a44b07c", sent)
        self.assertIn("小明#6a44b07c 的自我介紹", sent)
        self.assertIn("<關於小明#475c4e36的記憶>", sent)
        self.assertIn("<關於小明#6a44b07c的記憶>", sent)
        self.assertNotRegex(sent, r"舊名|private_login|@|P[12]|(?<![0-9])(?:101|202)(?![0-9])")
        _, segments = build_layout_segments(self.persona, first, participants=people)
        self.assertIn("（依序）：小明#475c4e36、小明#6a44b07c", segments[0]["content"])
        return response.tool_log[0][2], client

    @staticmethod
    def _tool_messages(call_kwargs: dict) -> list[str]:
        return [m["content"] for m in call_kwargs["messages"] if m["role"] == "tool"]

    async def test_mid_queue_setname_and_full_label_target_second_speaker(self):
        _, client = await self._remember_turn("小明#6a44b07c", rename=True)
        self.assertEqual(len(client.completions.calls), 1)
        self.assertEqual([(n.user_uid, n.content) for n in self.db.list_memory_notes(self.persona.uid)],
                         [(202, "週五要去看牙醫")])

    async def test_short_tag_targets_second_speaker(self):
        _, client = await self._remember_turn("#6a44b07c")
        self.assertEqual(len(client.completions.calls), 1)
        self.assertEqual([n.user_uid for n in self.db.list_memory_notes(self.persona.uid)], [202])

    async def test_bare_tag_and_username_match_case_insensitively(self):
        for about in (" 6A44B07C ", "PRIVATE_LOGIN"):
            _, client = await self._remember_turn(about)
            self.assertEqual(len(client.completions.calls), 1)
            self.assertEqual([n.user_uid for n in self.db.list_memory_notes(self.persona.uid)], [202])
            self.state.goback(self.persona.uid)

    async def test_ambiguous_name_returns_choices_without_writing(self):
        result, client = await self._remember_turn(" 小明 ", followup=[_resp(content="請問是哪位小明？")])
        self.assertEqual(len(client.completions.calls), 2)
        tool_msgs = self._tool_messages(client.completions.calls[1])
        self.assertEqual(len(tool_msgs), 1)
        self.assertEqual(self.db.list_memory_notes(self.persona.uid), [])
        for choice in ("小明#475c4e36", "小明#6a44b07c", "about"):
            self.assertIn(choice, result)
            self.assertIn(choice, tool_msgs[0])

    async def test_casefolded_display_and_account_name_overlap_is_ambiguous(self):
        people = [UserDict(101, "first", " Alex "), UserDict(202, "alex", "乙")]
        client = FakeClient([
            _resp(content="請確認", tool_calls=[_tool_call("c1", "remember", {"content": "訂票", "about": " ALEX "})]),
            _resp(content="請問是哪一位？"),
        ])
        self.state.llm_api.llm_apis = [client]
        response = await self.state.chat(self.persona, people[0], "訂票", participants=people)
        self.assertEqual(len(client.completions.calls), 2)
        tool_msgs = self._tool_messages(client.completions.calls[1])
        self.assertEqual(len(tool_msgs), 1)
        self.assertEqual(self.db.list_memory_notes(self.persona.uid), [])
        for choice in (" Alex #475c4e36", "乙#6a44b07c"):
            self.assertIn(choice, response.tool_log[0][2])
            self.assertIn(choice, tool_msgs[0])

    async def test_stale_and_mistyped_tags_never_default_to_first(self):
        for about in ("小明#6a44", "#6a44b0", "6a44", "6a44b07d", "6a44b07x", "小明#6a44b07x", "舊名#6a44b07c"):
            with self.subTest(about=about):
                result, client = await self._remember_turn(about, followup=[_resp(content="請再確認對象")])
                self.assertEqual(len(client.completions.calls), 2)
                tool_msgs = self._tool_messages(client.completions.calls[1])
                self.assertEqual(len(tool_msgs), 1)
                self.assertIn("未記下", result)
                self.assertIn("小明#6a44b07c", result)
                self.assertIn("未記下", tool_msgs[0])
                self.assertIn("小明#475c4e36", tool_msgs[0])
                self.assertIn("小明#6a44b07c", tool_msgs[0])
                self.assertEqual(self.db.list_memory_notes(self.persona.uid), [])

    async def test_single_speaker_cannot_inherit_a_stale_tag(self):
        for about in ("園崎信#0f1373b8", "舊名#c850da22", "石蓮#c850", "c850da2x", "c850"):
            with self.subTest(about=about):
                client = FakeClient([
                    _resp(content="請確認", tool_calls=[_tool_call("c1", "remember", {"content": "訂票", "about": about})]),
                    _resp(content="請再確認對象"),
                ])
                self.state.llm_api.llm_apis = [client]
                response = await self.state.chat(self.persona, self.shilian, "訂票")
                self.assertEqual(len(client.completions.calls), 2)
                tool_msgs = self._tool_messages(client.completions.calls[1])
                self.assertEqual(len(tool_msgs), 1)
                self.assertIn("未記下", response.tool_log[0][2])
                self.assertIn("未記下", tool_msgs[0])
                self.assertIn("石蓮", tool_msgs[0])
                self.assertEqual(self.db.list_memory_notes(self.persona.uid), [])

    async def test_single_speaker_accepts_own_valid_tag_variants(self):
        expected_tag = speaker_tag(self.persona.uid, self.shilian.uid)
        self.assertEqual(expected_tag, "c850da22")
        multi_labels = speaker_labels({5: "石蓮", 6: "園崎信"}, persona_uid=self.persona.uid)
        self.assertEqual(multi_labels[5], f"石蓮#{expected_tag}")
        self.assertEqual(speaker_labels({5: "石蓮"}, persona_uid=self.persona.uid), {5: "石蓮"})
        self.assertNotIn(expected_tag, self.state.speaker_memory(self.persona, self.shilian))
        self.assertNotIn(expected_tag, build_batch([_item(5, "石蓮", "訂票")]).content)
        self.assertNotIn(expected_tag, self.state.build_prompt_layout(self.persona, self.shilian).depth0)

        for about in (f"石蓮#{expected_tag}", f"#{expected_tag}", expected_tag.upper()):
            with self.subTest(about=about):
                client = FakeClient([
                    _resp(content="記住了", tool_calls=[_tool_call("c1", "remember", {"content": "訂票", "about": about})]),
                ])
                self.state.llm_api.llm_apis = [client]
                response = await self.state.chat(self.persona, self.shilian, "訂票")
                self.assertEqual(response._code, 200, response.response_text)
                self.assertEqual(len(client.completions.calls), 1)
                self.assertEqual([(n.user_uid, n.content) for n in self.db.list_memory_notes(self.persona.uid)],
                                 [(5, "訂票")])
                self.state.goback(self.persona.uid)

    async def test_inline_remember_clarification_retries_and_writes_on_second_round(self):
        people = [UserDict(101, "u1", "小明"), UserDict(202, "u2", "小明")]
        content = build_batch([_item(101, "小明", "早安"), _item(202, "小明", "週五要去看牙醫")]).content
        for bad_about in ("小明", "小明#6a44"):
            with self.subTest(bad_about=bad_about):
                second_round_msgs: list[dict] = []

                def second_step(kwargs: dict, captured: list[dict] = second_round_msgs) -> object:
                    captured.extend(kwargs["messages"])
                    return _resp(
                        content="好的，幫這位小明記下了！",
                        tool_calls=[_tool_call("c2", "remember", {"content": "週五要去看牙醫", "about": "小明#6a44b07c"})],
                    )

                client = FakeClient([
                    _resp(content="好的，我記住了！",
                          tool_calls=[_tool_call("c1", "remember", {"content": "週五要去看牙醫", "about": bad_about})]),
                    second_step,
                ])
                self.state.llm_api.llm_apis = [client]
                response = await self.state.chat(self.persona, people[0], content, participants=people)
                self.assertEqual(response._code, 200, response.response_text)
                self.assertEqual(response.response_text, "好的，幫這位小明記下了！")
                self.assertEqual(len(client.completions.calls), 2)
                tool_msgs = [m["content"] for m in second_round_msgs if m["role"] == "tool"]
                self.assertEqual(len(tool_msgs), 1)
                self.assertIn("小明#475c4e36", tool_msgs[0])
                self.assertIn("小明#6a44b07c", tool_msgs[0])
                self.assertEqual([(n.user_uid, n.content) for n in self.db.list_memory_notes(self.persona.uid)],
                                 [(202, "週五要去看牙醫")])
                self.state.goback(self.persona.uid)

    async def test_inline_mixed_rejected_and_accepted_remember_does_not_short_circuit(self):
        people = [UserDict(101, "u1", "小明"), UserDict(202, "u2", "小明")]
        content = build_batch([_item(101, "小明", "喜歡貓"), _item(202, "小明", "喜歡狗")]).content
        bad_call = _tool_call("c_bad", "remember", {"content": "喜歡狗", "about": "小明"})
        ok_call = _tool_call("c_ok", "remember", {"content": "喜歡貓", "about": "小明#475c4e36"})
        for calls in ([bad_call, ok_call], [ok_call, bad_call]):
            with self.subTest(order=[tc.id for tc in calls]):
                client = FakeClient([
                    _resp(content="都記下了！", tool_calls=calls),
                    _resp(content="我已記下小明#475c4e36喜歡貓，另一則請確認是哪位小明？"),
                ])
                self.state.llm_api.llm_apis = [client]
                response = await self.state.chat(self.persona, people[0], content, participants=people)
                self.assertEqual(response._code, 200, response.response_text)
                self.assertEqual(len(client.completions.calls), 2)
                tool_msgs = self._tool_messages(client.completions.calls[1])
                self.assertEqual(len(tool_msgs), 2)
                self.assertTrue(any("未記下" in msg and "小明#6a44b07c" in msg for msg in tool_msgs))
                self.assertTrue(any("已記下" in msg for msg in tool_msgs))
                self.assertEqual([(n.user_uid, n.content) for n in self.db.list_memory_notes(self.persona.uid)],
                                 [(101, "喜歡貓")])
                self.state.goback(self.persona.uid)

    async def test_inline_normal_remember_and_dedupe_stay_one_request(self):
        # First call: normal write -> 1 request.
        first_client = FakeClient([
            _resp(content="好，記住了", tool_calls=[_tool_call("c1", "remember", {"content": "明天下午要開會"})]),
        ])
        self.state.llm_api.llm_apis = [first_client]
        r1 = await self.state.chat(self.persona, self.shilian, "明天下午要開會")
        self.assertEqual(r1._code, 200)
        self.assertEqual(len(first_client.completions.calls), 1)
        self.assertIn("已記下", r1.tool_log[0][2])

        # Second call: dedupe hit against the pending note -> still 1 request.
        dedupe_client = FakeClient([
            _resp(content="已經記得啦", tool_calls=[_tool_call("c2", "remember", {"content": "明天下午要開會"})]),
        ])
        self.state.llm_api.llm_apis = [dedupe_client]
        r2 = await self.state.chat(self.persona, self.shilian, "再提醒一次明天下午要開會")
        self.assertEqual(r2._code, 200)
        self.assertEqual(len(dedupe_client.completions.calls), 1)
        self.assertIn("不用再記", r2.tool_log[0][2])

    async def test_inline_repeated_clarifications_stop_at_max_tool_rounds(self):
        people = [UserDict(101, "u1", "小明"), UserDict(202, "u2", "小明")]
        content = build_batch([_item(101, "小明", "早安"), _item(202, "小明", "訂票")]).content
        client = FakeClient([
            _resp(content="記住了", tool_calls=[_tool_call("c1", "remember", {"content": "訂票", "about": "小明"})]),
            _resp(content="還是記住了", tool_calls=[_tool_call("c2", "remember", {"content": "訂票", "about": "小明"})]),
            _resp(content="抱歉，請告訴我是哪位小明"),
        ])
        self.state.llm_api.llm_apis = [client]
        response = await self.state.chat(self.persona, people[0], content, participants=people)
        self.assertEqual(response._code, 200)
        self.assertEqual(len(client.completions.calls), self.state.llm_api.max_tool_rounds + 1)
        self.assertEqual(client.completions.calls[-1].get("tool_choice"), "none")
        self.assertEqual(response.response_text, "抱歉，請告訴我是哪位小明")
        self.assertEqual(self.db.list_memory_notes(self.persona.uid), [])

    async def test_non_inline_round_clears_followup_flag(self):
        people = [UserDict(101, "u1", "小明"), UserDict(202, "u2", "小明")]
        content = build_batch([_item(101, "小明", "早安"), _item(202, "小明", "週五要看牙醫")]).content
        client = FakeClient([
            _resp(content="", tool_calls=[
                _tool_call("c1", "search_memory", {"query": "牙醫"}),
                _tool_call("c2", "remember", {"content": "週五要看牙醫", "about": "小明"}),
            ]),
            _resp(content="幫這位小明記下了！",
                  tool_calls=[_tool_call("c3", "remember", {"content": "週五要看牙醫", "about": "小明#6a44b07c"})]),
        ])
        self.state.llm_api.llm_apis = [client]
        response = await self.state.chat(self.persona, people[0], content, participants=people)
        self.assertEqual(response._code, 200)
        self.assertEqual(len(client.completions.calls), 2)
        self.assertEqual([(n.user_uid, n.content) for n in self.db.list_memory_notes(self.persona.uid)],
                         [(202, "週五要看牙醫")])

    async def test_inline_plain_tool_executor_compatible_and_exception_skips_short_circuit(self):
        tools = [{"type": "function", "function": {"name": "remember", "parameters": {"type": "object"}}}]

        async def plain_ok(_name: str, _args: dict) -> str:
            await asyncio.sleep(0)
            return "已記下"

        ok_client = FakeClient([
            _resp(content="完成", tool_calls=[_tool_call("c1", "remember", {"content": "x"})]),
        ])
        self.state.llm_api.llm_apis = [ok_client]
        r_ok = await self.state.llm_api.llm_api_v6(
            [{"role": "user", "content": "hi"}], "sys", self.shilian,
            tools=tools, tool_executor=plain_ok, moderate=False, inline_tools=frozenset({"remember"}),
        )
        self.assertEqual(r_ok._code, 200)
        self.assertEqual(len(ok_client.completions.calls), 1)

        async def plain_fail(_name: str, _args: dict) -> str:
            await asyncio.sleep(0)
            err = "boom"
            raise RuntimeError(err)

        fail_client = FakeClient([
            _resp(content="假裝完成", tool_calls=[_tool_call("c1", "remember", {"content": "x"})]),
            _resp(content="剛剛工具出錯了，沒記到"),
        ])
        self.state.llm_api.llm_apis = [fail_client]
        r_fail = await self.state.llm_api.llm_api_v6(
            [{"role": "user", "content": "hi"}], "sys", self.shilian,
            tools=tools, tool_executor=plain_fail, moderate=False, inline_tools=frozenset({"remember"}),
        )
        self.assertEqual(r_fail._code, 200)
        self.assertEqual(r_fail.response_text, "剛剛工具出錯了，沒記到")
        self.assertEqual(len(fail_client.completions.calls), 2)
        self.assertEqual(self._tool_messages(fail_client.completions.calls[1]), ["工具執行失敗：boom"])

    async def test_colliding_tags_require_unique_full_label(self):
        people = [UserDict(101, "first", "甲"), UserDict(202, "second", "乙")]
        for about in ("#abcdef01", "abcdef01", "乙#abcdef01", "甲#abcdef01"):
            with self.subTest(about=about), patch("helper_func.utilFunc.hashlib.blake2s") as digest:
                digest.return_value.hexdigest.return_value = "abcdef0123456789"
                if about == "甲#abcdef01":
                    people[1].preferred_name = "甲"
                content = build_batch([_item(p.uid, p.effective_name, "早") for p in people]).content
                script = [_resp(content="收到", tool_calls=[_tool_call("c1", "remember", {"content": "訂票", "about": about})])]
                if about != "乙#abcdef01":
                    script.append(_resp(content="請確認是哪一位"))
                client = FakeClient(script)
                self.state.llm_api.llm_apis = [client]
                response = await self.state.chat(self.persona, people[0], content, participants=people)
                self.assertEqual(response._code, 200)
                notes = self.db.list_memory_notes(self.persona.uid)
                if about == "乙#abcdef01":
                    self.assertEqual(len(client.completions.calls), 1)
                    self.assertEqual([n.user_uid for n in notes], [202])
                    self.state.goback(self.persona.uid)
                else:
                    self.assertEqual(len(client.completions.calls), 2)
                    tool_msgs = self._tool_messages(client.completions.calls[1])
                    self.assertEqual(len(tool_msgs), 1)
                    self.assertIn("未記下", response.tool_log[0][2])
                    self.assertIn("未記下", tool_msgs[0])
                    self.assertEqual(notes, [])

    async def test_omitted_blank_and_unknown_about_default_to_first_speaker(self):
        for about in (None, "  ", "路人"):
            _, client = await self._remember_turn(about)
            self.assertEqual(len(client.completions.calls), 1)
            self.assertEqual([n.user_uid for n in self.db.list_memory_notes(self.persona.uid)], [101])
            self.state.goback(self.persona.uid)

    async def test_dream_loads_every_speakers_page(self):
        self.state.llm_api.llm_apis = [FakeClient([_resp(content="好")])]
        await self.state.chat(self.persona, self.shilian, "石蓮 said a\n園崎信 said b",
                              participants=[self.shilian, self.shin])
        dream_json = json.dumps({"ops": [{"subject": "user:P2", "op": "add", "section": "基本與近況", "text": "交稿中"}],
                                 "notes": []}, ensure_ascii=False)
        self.state.llm_api.llm_apis = [FakeClient([_resp(content=dream_json)])]
        result = await self.state.dream(self.persona)
        self.assertTrue(result.ok, result.message)
        self.assertIn("交稿中", self.db.get_memory_page(self.persona.uid, user_subject(6)).content)


if __name__ == "__main__":
    unittest.main()
