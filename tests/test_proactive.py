"""Proactive messages: reasons found by code, AIMD-like backoff, quiet hours, and one runner tick end to end.

Offline: in-memory DB and a fake LLM.
    python -m unittest tests.test_proactive
"""
from __future__ import annotations

import contextlib
import unittest
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch

from tests import fake_config

fake_config.install()

from helper_func import moderation  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func import proactive as pa  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.chat_context_manager import ChatContextManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.llm_agent_API import LLMAPI, is_skip  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.moderation import PendingMessageManager  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.utilFunc import UserDict  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.ChatFlowRepository import ProactiveState  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.DatabaseModels import ORIGIN_PROACTIVE, user_subject  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.FeedRepository import FeedItem  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.helper_func import TWTZ  # ruff: ignore[module-import-not-at-top-of-file]
from tests.fake_llm import FakeClient  # ruff: ignore[module-import-not-at-top-of-file]
from tests.fake_llm import resp as _resp  # ruff: ignore[module-import-not-at-top-of-file]

if TYPE_CHECKING:
    from helper_func.moderation import TrimedResponse
    from persona_db.DatabaseModels import Persona

TODAY = date(2026, 12, 10)
CFG = pa.ProactiveConfig(quiet_start=time(0, 0), quiet_end=time(9, 0))
CH = 777

PAGE = """# 石蓮：寫程式的作者
## 基本與近況
- 12/11 期末考，很緊張（2026-12-01，對話，已確認）
- 2026-12-09 搬家（2026-11-30，對話，已確認）
- 下個月 1/20 去日本（2026-12-02，對話，已確認）
## 工作與技術
- 在寫 Discord bot，用 Python 和 SQLite（2026-11-01，對話，已確認）
## 興趣與娛樂
- 喜歡玩 Minecraft 和看科幻小說（2026-11-01，對話，已確認）
## 情緒與關懷
- 12/10 心情很差，想一個人靜靜（2026-12-08，對話，已確認）
"""


class TestReasons(unittest.TestCase):
    def test_dates_in_text(self):
        found = pa.dates_in_text("期末考 12/11、報告 2026年12月9日、1月2號", TODAY)
        self.assertEqual(found, [date(2026, 12, 9), date(2026, 12, 11), date(2027, 1, 2)])  # 1/2 = the nearest one

    def test_tag_date_and_care_section_are_never_reasons(self):
        reasons = pa.date_reasons(PAGE, TODAY, window_days=1)
        self.assertEqual([r.label for r in reasons], ["明天的「12/11 期末考，很緊張」", "昨天的「2026-12-09 搬家」"])
        self.assertNotIn("心情", "".join(r.detail for r in reasons))  # 情緒與關懷 is excluded
        self.assertTrue(reasons[0].key.startswith("date:2026-12-11:"))
        self.assertEqual(pa.date_reasons("## 基本與近況\n- 考完了（2026-12-10，對話，已確認）", TODAY), [])

    def test_news_matches_interests_and_is_labelled_external(self):
        def item(uid: int, title: str, day: str) -> FeedItem:
            return FeedItem(uid, "科技", f"g{uid}", title, "", f"https://example.com/{uid}", f"{day}T08:00:00+08:00", "")
        items = [item(1, "Minecraft 推出新版本 科幻 生物群系", "2026-12-09"), item(2, "股市今天大跌", "2026-12-10"),
                 item(3, "Minecraft 舊聞", "2026-11-01")]
        reasons = pa.news_reasons(items, pa.interest_text(PAGE), TODAY, days=3, min_score=0.5)
        self.assertEqual([r.key for r in reasons], ["news:1"])  # 2 doesn't match, 3 is too old
        self.assertIn("外部資料", reasons[0].detail)

    def test_skip_detection(self):
        for text in ("SKIP", " **SKIP**", "skip。", "SKIP（不適合）"):
            self.assertTrue(is_skip(text), text)
        self.assertFalse(is_skip("明天考試加油！"))


class TestBackoff(unittest.TestCase):
    NOW = datetime(2026, 12, 10, 15, 0, tzinfo=TWTZ)

    def _pending(self, **kw) -> ProactiveState:
        sent = self.NOW - timedelta(hours=1)
        return ProactiveState(5, 1, 12.0, sent.isoformat(), pending_since=sent.isoformat(), pending_msg_uid=9,
                              last_sent_at=sent.isoformat(), **kw)

    def test_answer_shortens_the_interval(self):
        st = pa.settle(self._pending(), self.NOW, self.NOW - timedelta(minutes=5), CFG)
        self.assertEqual((st.interval_hours, st.ignored, st.pending_since), (10.0, 0, None))
        self.assertEqual(pa.after_answer(3.0, CFG), CFG.min_hours)

    def test_silence_doubles_it_and_max_tries_stops(self):
        later = self.NOW + timedelta(hours=CFG.reply_window_hours)
        st = pa.settle(self._pending(), later, None, CFG)
        self.assertEqual((st.interval_hours, st.ignored, st.stopped), (24.0, 1, False))
        st = pa.settle(self._pending(ignored=CFG.max_tries - 1), later, None, CFG)
        self.assertTrue(st.stopped)
        self.assertEqual(pa.blocked_by(st, later, None, CFG), "stopped (ignored too often)")
        self.assertEqual(pa.after_ignore(60.0, CFG), CFG.max_hours)
        # the user talks to the persona again: back in business, the interval is kept
        back = pa.settle(st, later + timedelta(days=1), later + timedelta(hours=20), CFG)
        self.assertEqual((back.stopped, back.ignored, back.interval_hours), (False, 0, 24.0))

    def test_still_waiting(self):
        st = self._pending()
        self.assertIs(pa.settle(st, self.NOW, None, CFG), st)
        self.assertEqual(pa.blocked_by(st, self.NOW, None, CFG), "waiting for an answer")

    def test_quiet_hours_and_idle(self):
        self.assertTrue(pa.in_quiet_hours(datetime(2026, 12, 10, 3, 0, tzinfo=TWTZ), CFG))
        self.assertFalse(pa.in_quiet_hours(datetime(2026, 12, 10, 9, 0, tzinfo=TWTZ), CFG))
        wrap = replace(CFG, quiet_start=time(23, 0), quiet_end=time(8, 0))
        self.assertTrue(pa.in_quiet_hours(datetime(2026, 12, 10, 23, 30, tzinfo=TWTZ), wrap))
        due = ProactiveState(5, 1, 12.0, self.NOW.isoformat())
        self.assertEqual(pa.blocked_by(due, self.NOW, self.NOW - timedelta(minutes=10), CFG), "user is chatting")
        self.assertIsNone(pa.blocked_by(due, self.NOW, self.NOW - timedelta(hours=3), CFG))


class TestRunner(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        manager = PendingMessageManager()
        manager.window = 0.01
        moderation.pending_manager = manager
        self.state = ChatContextManager(db_path=":memory:")
        db = self.db = self.state.db
        self.pid = db.create_persona("哈基亞", "你是貓娘女僕。", 1, True)
        self.persona = db.get_persona_no_check(self.pid)
        self.user = UserDict(uid=5, name="shilian", preferred_name="石蓮")
        db.create_discord_user(5)
        db.set_selected_persona(self.pid, 5)
        db.set_persona_flow(self.pid, proactive=True)
        db.set_proactive_opt_in(5, True)
        db.add_mail(self.pid, CH, 5, "shilian", "石蓮", None, "晚安")  # also sets last_channel_id
        # "now" is tomorrow afternoon: long after that mention (idle), outside quiet hours
        self.clock = datetime.now(tz=TWTZ).replace(hour=15) + timedelta(days=1)
        today = self.clock.date()
        tomorrow = today + timedelta(days=1)
        db.commit_dream(self.pid, [(user_subject(5), f"# 石蓮\n## 基本與近況\n- {tomorrow.month}/{tomorrow.day} 期末考"
                                                    f"（{today.isoformat()}，對話，已確認）")], [], [])
        self.sent: list[tuple[int, str]] = []
        self.fail_send = False

        async def send(_persona: Persona, user: UserDict, channel_id: int, response: TrimedResponse) -> None:
            if self.fail_send:
                raise RuntimeError("missing permissions")
            self.sent.append((channel_id, f"<@{user.uid}> {response.response_text}"))

        self.runner = pa.ProactiveRunner(
            self.state, persona_of=lambda _uid: self.persona, user_of=lambda _uid: self.user,
            can_send=lambda channel_id: channel_id == CH, send=send, lock=lambda _uid: contextlib.nullcontext(),
            config=CFG, now=lambda: self.clock)

    def _client(self, text: str) -> FakeClient:
        client = FakeClient([_resp(content=text)])
        self.state.llm_api.llm_apis = [client]
        return client

    async def test_sends_one_message_with_a_reason_and_remembers_it_as_a_proactive_turn(self):
        client = self._client("明天期末考對吧？早點睡喵！")
        self.assertEqual(await self.runner.tick(), [f"5@{self.pid}: sent (date)"])
        self.assertEqual(self.sent, [(CH, "<@5> 明天期末考對吧？早點睡喵！")])

        sent_prompt = next(m["content"] for m in reversed(client.completions.calls[0]["messages"]) if m["role"] == "user")
        self.assertIn("（系統提示，不是石蓮說的話）", sent_prompt)
        self.assertNotIn("石蓮 said", sent_prompt)

        st = self.db.get_proactive_state(5, self.pid)
        ci = self.db.get_chat_interaction(st.pending_msg_uid)
        self.assertEqual(ci.origin, ORIGIN_PROACTIVE)
        self.assertTrue(ci.user_prompt.startswith("（哈基亞 主動找 石蓮 聊：明天的「"))
        self.assertEqual(LLMAPI.expand_chat_interaction_to_messages([ci])[0]["content"], ci.user_prompt)

        # nothing more until the user answers (or the reply window passes)
        self.assertEqual(await self.runner.tick(), [f"5@{self.pid}: waiting for an answer"])

    async def test_skip_stores_nothing_and_the_reason_is_not_offered_again(self):
        self._client("SKIP")
        self.assertEqual(await self.runner.tick(), [f"5@{self.pid}: skip (date)"])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.state.llm_api.inspect_memory(self.pid), [])
        self.assertEqual(self.db.get_proactive_state(5, self.pid).ignored, 0)  # a SKIP is not a try
        self.assertEqual(await self.runner.tick(), [f"5@{self.pid}: no reason"])  # no LLM call without a reason

    async def test_a_failed_send_never_commits_or_reverts_the_turn(self):
        self._client("明天加油！")
        self.fail_send = True
        with patch.object(self.state, "goback") as goback:
            outcome = await self.runner.tick()
            goback.assert_not_called()
        self.assertEqual(outcome, [f"5@{self.pid}: failed to send: RuntimeError('missing permissions')"])
        self.assertEqual(self.state.llm_api.inspect_memory(self.pid), [])
        self.assertEqual(self.db.list_chat_interactions_for_persona(self.pid), [])
        st = self.db.get_proactive_state(5, self.pid)
        self.assertEqual((st.pending_since, st.pending_msg_uid, st.last_sent_at), (None, None, None))

    async def test_both_switches_are_needed(self):
        self.db.set_proactive_opt_in(5, False)
        self.assertEqual(await self.runner.tick(), [])
        self.db.set_proactive_opt_in(5, True)
        self.db.set_persona_flow(self.pid, proactive=False)
        self.assertEqual(await self.runner.tick(), [])

    async def test_forget_user_clears_the_backoff(self):
        self._client("SKIP")
        await self.runner.tick()
        self.state.forget_user(self.pid, 5)
        self.assertIsNone(self.db.get_proactive_state(5, self.pid))
        self.assertEqual(self.db.offered_reasons(5, self.pid), set())


if __name__ == "__main__":
    unittest.main()
