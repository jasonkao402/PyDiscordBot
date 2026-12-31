"""Tests for the memory hierarchy (search, dreaming, tool loop) and the Phase 0 fixes.

Runs offline: an in-memory DB, a fake OpenAI client, and an in-memory config.
    python -m unittest tests.test_memory
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import pathlib
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NoReturn

import config_loader
from tests import fake_config

# Must be set before importing modules that read config at import time.
fake_config.install()

from cog.llm_chat import turn_debug_lines  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func import dreaming  # noqa: E402
from helper_func import long_term_memory as ltm  # noqa: E402
from helper_func import memory_page_format as mpf  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func import moderation  # noqa: E402
from helper_func.chat_context_manager import ChatContextManager  # noqa: E402
from helper_func.jev_API import JevAPI  # noqa: E402
from helper_func.llm_agent_API import LLMAPI, _attach_image, model_billing, provider_billing, usage_numbers  # noqa: E402
from helper_func.moderation import ActionState, PendingMessageManager, TrimedResponse  # noqa: E402
from helper_func.turn_trace import TraceRecorder, TurnTrace  # ruff: ignore[module-import-not-at-top-of-file]
from helper_func.utilFunc import UserDict  # noqa: E402
from persona_db.DatabaseModels import (  # noqa: E402
    NOTE_INTEGRATED,
    NOTE_PENDING,
    NOTE_REJECTED,
    SHARED_SUBJECT,
    MemoryNote,
    MemoryPage,
    user_subject,
)
from persona_db.PersonaDatabase import ChatInteraction, PersonaDatabase  # noqa: E402
from tests.fake_llm import FakeClient  # ruff: ignore[module-import-not-at-top-of-file]
from tests.fake_llm import resp as _resp  # ruff: ignore[module-import-not-at-top-of-file]
from tests.fake_llm import tool_call as _tool_call  # ruff: ignore[module-import-not-at-top-of-file]

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from helper_func.moderation import PendingMessage
    from persona_db.DatabaseModels import Persona

# ---------------------------------------------------------------------- fakes


def _install_moderation(reject: bool = False) -> None:
    manager = PendingMessageManager()
    manager.window = 0.01
    if reject:
        async def moderate(msg: PendingMessage) -> PendingMessage:
            msg._action_state = ActionState.REJECTED
            return msg
        manager.moderate = moderate  # type: ignore[method-assign]
    moderation.pending_manager = manager


def _persona(db: PersonaDatabase, name: str = "哈基亞") -> Persona | None:
    uid = db.create_persona(name, "你是{{user}}的貓娘女僕。", 1, True)
    return db.get_persona_no_check(uid)


# ---------------------------------------------------------------------- pure retrieval


class TestRetrieval(unittest.TestCase):
    def docs(self):
        return [
            ltm.MemoryDoc("a", "page", "石蓮下週三要考微積分期中考（2026-11-20，石蓮說的，已確認）", "2026-11-20", "石蓮的記憶頁"),
            ltm.MemoryDoc("b", "note", "石蓮最喜歡玩 Pokémon 和吃拉麵", "2026-11-21", "筆記"),
            ltm.MemoryDoc("c", "transcript", "小明：今天天氣很好\n哈基亞：對呀", "2026-11-22", "對話紀錄", "life_routine"),
        ]

    def test_tokenize_drops_stopwords_and_punct(self):
        tokens = ltm.tokenize("我的，期中考！")
        self.assertIn("期中考", tokens)
        self.assertNotIn("的", tokens)
        self.assertNotIn("，", tokens)

    def test_traditional_and_simplified_match(self):
        self.assertEqual(ltm.tokenize("下週"), ltm.tokenize("下周"))

    def test_bm25_ranks_relevant_doc_first(self):
        self.assertEqual(ltm.bm25_rank(self.docs(), "期中考")[0], "a")

    def test_grep_catches_term_jieba_splits(self):
        self.assertEqual(ltm.grep_rank(self.docs(), ltm.grep_keywords("Pokémon")), ["b"])

    def test_rrf_math(self):
        fused = dict(ltm.rrf_fuse([["a", "b"], ["b", "c"]], k=60))
        self.assertAlmostEqual(fused["b"], 1 / 62 + 1 / 61)
        self.assertAlmostEqual(fused["a"], 1 / 61)
        self.assertEqual([d for d, _ in ltm.rrf_fuse([["a", "b"], ["b", "c"]], k=60)], ["b", "a", "c"])
        self.assertEqual(ltm.rrf_fuse([[], []]), [])

    def test_search_requires_a_query_hit(self):
        retriever = ltm.MemoryRetriever(db=None)  # type: ignore[arg-type]
        # the speaker name matches doc a and b, but the query matches nothing -> no results
        self.assertEqual(retriever.search(self.docs(), "量子力學", speaker_name="石蓮"), [])
        hits = retriever.search(self.docs(), "拉麵", speaker_name="石蓮")
        self.assertEqual(hits[0].doc.doc_id, "b")

    def test_names_boost_but_do_not_qualify(self):
        docs = [
            ltm.MemoryDoc("filler1", "transcript", "阿華：今天一樣來杯美式\n小橘：好的", "2026-10-09", "對話紀錄", who="阿華"),
            ltm.MemoryDoc("dog", "transcript", "阿華：我家的柯基叫豆豆\n小橘：要吃狗狗蛋糕嗎", "2026-10-03", "對話紀錄", who="阿華"),
            ltm.MemoryDoc("filler2", "transcript", "阿華：今天一樣來杯美式（第二杯）\n小橘：好", "2026-10-10", "對話紀錄", who="阿華"),
        ]
        retriever = ltm.MemoryRetriever(db=None)  # type: ignore[arg-type]
        hits = retriever.search(docs, "阿華 狗 寵物 名字", extra_names=["小橘"])
        self.assertEqual([h.doc.doc_id for h in hits], ["dog"])  # 狗 (single char) matches 狗狗; name-only fillers dropped
        # a query that is only a name may still match by name
        self.assertEqual(len(retriever.search(docs, "阿華", top_k=5)), 3)

    def test_split_page_entries(self):
        page = "# 石蓮：資工系學生\n## 近況\n- 下週三期中考\n  考微積分\n- 最近熬夜\n\n## 喜好\n喜歡拉麵"
        entries = ltm.split_page_entries(page)
        self.assertEqual(entries, ["近況 / 下週三期中考 考微積分", "近況 / 最近熬夜", "喜好 / 喜歡拉麵"])

    def test_heading_only_matches_rank_below_content_matches(self):
        # Seen live: the page title is prefixed to every entry, so "discord" matched 喜歡吃漢堡 as well as the real hit
        page = MemoryPage(1, 1, "user:5", "# 石蓮：連接 Discord 的作者\n- 喜歡吃漢堡\n"
                          "- 是將小橘連接到 Discord 的開發者\n- 平時常喝咖啡", updated_at="2026-12-02")
        docs = ltm.docs_from_page(page, "石蓮的記憶頁", who="石蓮")
        docs.append(ltm.MemoryDoc("msg:9", "transcript", "阿華：我也想把 bot 接上 Discord\n小橘：問石蓮喵",
                                  "2026-11-30", "對話紀錄", who="阿華"))
        hits = ltm.MemoryRetriever(db=None).search(docs, "discord", top_k=3)  # type: ignore[arg-type]
        self.assertEqual([h.doc.doc_id for h in hits[:2]], ["page:1:1", "msg:9"])  # content matches first
        self.assertEqual(hits[2].doc.doc_id, "page:1:0")  # a heading-only match still qualifies, below them
        self.assertEqual(docs[0].text, "石蓮：連接 Discord 的作者 / 喜歡吃漢堡")  # the hit text keeps its context
        self.assertEqual(docs[0].body, "喜歡吃漢堡")

    def test_note_coverage(self):
        intro = "我是資工系大三學生，養了一隻叫麻糬的貓，平常喜歡吃漢堡，不吃香菜"
        names = ("石蓮", "小橘")
        for known in ("石蓮喜歡吃漢堡", "石蓮養了一隻貓叫麻糬", "石蓮不吃香菜", "石蓮是資工系大三學生"):
            self.assertGreaterEqual(ltm.note_coverage(known, intro, names), 0.7, known)
        for news in ("石蓮的貓麻糬生病了，在看獸醫", "石蓮最近在研究 parallel tool call"):
            self.assertLess(ltm.note_coverage(news, intro, names), 0.7, news)
        # 不 / 没 are stopwords: without the change-word check these would look like the facts they reverse
        for update in ("石蓮不喜歡吃漢堡了", "石蓮不是學生了", "石蓮已經畢業了", "石蓮沒有養貓了"):
            self.assertEqual(ltm.note_coverage(update, intro, names), 0.0, update)


# ---------------------------------------------------------------------- dreaming helpers


class TestDreamParsing(unittest.TestCase):
    def test_fenced_json_and_filters(self):
        text = """好的，以下是結果：
```json
{"pages": [{"subject": "user:5", "content": "# 石蓮：學生"}, {"subject": "user:999", "content": "unseen"}, "junk"],
 "notes": [{"note_id": 1, "verdict": "rejected", "reason": "對話裡沒有提到"}]}
```"""
        plan = dreaming.parse_dream_output(text, {"shared", "user:5"}, {1, 2})
        self.assertIsNotNone(plan)
        self.assertEqual(plan.pages, [("user:5", "# 石蓮：學生")])  # user:999 was never shown -> dropped
        self.assertEqual(plan.verdicts[0], (1, False, "對話裡沒有提到"))
        self.assertEqual(plan.verdicts[1][0:2], (2, True))  # unmentioned note -> integrated

    def test_garbage_returns_none(self):
        self.assertIsNone(dreaming.parse_dream_output("I cannot do that.", {"shared"}, set()))
        self.assertIsNone(dreaming.parse_dream_output('{"pages": "oops"}', {"shared"}, set()))

    def test_page_is_capped_at_line_boundary(self):
        plan = dreaming.parse_dream_output(
            json.dumps({"pages": [{"subject": "shared", "content": "# 標題\n- 第一條\n- 第二條很長很長"}]}),
            {"shared"}, set(), max_page_chars=12,
        )
        self.assertEqual(plan.pages, [("shared", "# 標題\n- 第一條")])

    def test_ops_mode_patches_and_preserves_untouched_lines_byte_for_byte(self):
        existing = (
            "# 小明：學生\n"
            "## 基本與近況\n"
            "- 住在台灣（2026-02，對話，已確認）\n"
            "- 對芒果過敏（2026-02，對話，已確認）\n"
            "\n"
            "## 工作與技術\n"
            "- 正在開發 PyDiscordBot（2026-03，對話，已確認）"
        )
        numbered = dreaming.render_numbered_page(existing)
        self.assertIn("[title] # 小明：學生", numbered)
        self.assertIn("[1] 住在台灣", numbered)
        self.assertIn("[3] 正在開發 PyDiscordBot", numbered)

        out = json.dumps({
            "ops": [
                {"subject": "user:5", "op": "set_title", "text": "# 小明：現居西雅圖"},
                {"subject": "user:5", "op": "replace", "id": 1, "text": "現居西雅圖（原住台灣）"},
                {"subject": "user:5", "op": "add", "section": "興趣與娛樂", "text": "玩 Silksong"},
                {"subject": "user:999", "op": "add", "section": "基本與近況", "text": "unseen"},
            ],
            "notes": [{"note_id": 1, "verdict": "integrated", "reason": "ok"}],
        }, ensure_ascii=False)
        plan = dreaming.parse_dream_ops_output(
            out, pages={"user:5": existing, "shared": None}, allowed_subjects={"user:5", "shared"}, note_uids={1},
        )
        self.assertIsNotNone(plan)
        self.assertEqual(len(plan.pages), 1)
        subj, content = plan.pages[0]
        self.assertEqual(subj, "user:5")
        self.assertIn("# 小明：現居西雅圖", content)
        self.assertIn("- 現居西雅圖（原住台灣）", content)
        self.assertNotIn("住在台灣（2026-02", content)
        # Untouched lines preserved byte-for-byte
        self.assertIn("- 對芒果過敏（2026-02，對話，已確認）", content)
        self.assertIn("- 正在開發 PyDiscordBot（2026-03，對話，已確認）", content)
        self.assertIn("## 興趣與娛樂\n- 玩 Silksong", content)

        # Fail-closed on unknown ID, duplicate ID, or unknown op
        for bad_ops in (
            [{"subject": "user:5", "op": "delete", "id": 99}],
            [{"subject": "user:5", "op": "delete", "id": 1}, {"subject": "user:5", "op": "replace", "id": 1, "text": "x"}],
            [{"subject": "user:5", "op": "bogus", "id": 1}],
        ):
            bad = dreaming.parse_dream_ops_output(
                json.dumps({"ops": bad_ops, "notes": []}),
                pages={"user:5": existing}, allowed_subjects={"user:5"}, note_uids=set(),
            )
            self.assertIsNone(bad, bad_ops)

    def test_prompt_shows_jev_hints_only_as_hints(self):
        turns = [
            ChatInteraction(1, 5, 1, user_prompt="我下週三期中考", main_content="加油", user_display_name="石蓮",
                            jev_memorable=0.2, jev_impact=0.7, jev_intent="disclosure"),
            ChatInteraction(2, 5, 1, user_prompt="不要叫我主人", main_content="好的", user_display_name="石蓮",
                            jev_memorable=0.9, jev_impact=1.9, jev_intent="directive"),
        ]
        prompt = dreaming.build_dream_prompt(persona_name="哈基亞", pages={"shared": ("共用", None)}, notes=[],
                                        turns=turns, user_names={5: "石蓮"})
        self.assertIn("我下週三期中考", prompt)  # low-scored turn is still shown: Jev never filters
        self.assertIn("使用者在糾正或定規則", prompt)
        self.assertEqual(prompt.count("Jev 提示"), 1)

    def test_prompt_labels_note_sources(self):
        turns = [ChatInteraction(10, 5, 1, user_prompt="嗨", main_content="嗨", user_display_name="石蓮")]
        notes = [MemoryNote(1, 1, 5, "本輪記下的", source_msg_uid=10), MemoryNote(2, 1, None, "[舊版 /memo 摘要] 搬家"),
                 MemoryNote(3, 1, 5, "之前記下的", source_msg_uid=3)]
        prompt = dreaming.build_dream_prompt(persona_name="哈基亞", pages={}, notes=notes, turns=turns, user_names={5: "石蓮"})
        self.assertIn("note_id=1（", prompt)
        self.assertRegex(prompt, r"note_id=1[^\n]*來源：本批對話")
        self.assertRegex(prompt, r"note_id=2[^\n]*來源：舊版摘要")
        self.assertRegex(prompt, r"note_id=3[^\n]*來源：較早的對話")
        self.assertIn("只要不矛盾就納入", dreaming.DEFAULT_DREAM_SYSTEM)
        self.assertIn("腦補", dreaming.DEFAULT_DREAM_SYSTEM)
        self.assertIn("覆寫", dreaming.DEFAULT_DREAM_SYSTEM)

    def test_render_template_leaves_json_braces(self):
        self.assertEqual(dreaming.render_template('{persona} {"a": 1}', persona="哈基亞"), '哈基亞 {"a": 1}')


# ---------------------------------------------------------------------- DB layer


class TestDatabase(unittest.TestCase):
    def setUp(self):
        self.db = PersonaDatabase(":memory:")
        self.persona = _persona(self.db)

    def test_fresh_db_has_descr(self):
        self.db.create_discord_user(7)
        self.assertIsNone(self.db.get_discord_user(7).descr)

    def test_default_timestamps_are_per_instance(self):
        a = ChatInteraction(1, 1, 1)
        time.sleep(0.01)
        b = ChatInteraction(2, 1, 1)
        self.assertNotEqual(a.created_at, b.created_at)

    def test_save_and_rehydrate_keep_msg_uid(self):
        ci = ChatInteraction(123456789, 5, self.persona.uid, main_content="嗨", user_prompt="哈囉",
                             user_internal_name="shilian", user_display_name="石蓮")
        self.assertTrue(self.db.save_chat_interaction(ci))
        rows = self.db.list_recent_chat_interactions(self.persona.uid, 10)
        self.assertEqual([(r.msg_uid, r.user_display_name, r.user_internal_name) for r in rows],
                         [(123456789, "石蓮", "shilian")])

    def test_commit_dream_is_versioned_and_atomic(self):
        for uid in (1, 2):
            self.db.save_chat_interaction(ChatInteraction(uid, 5, self.persona.uid, main_content="r", user_prompt="p"))
        n1 = self.db.create_memory_note(self.persona.uid, 5, "石蓮喜歡拉麵")
        n2 = self.db.create_memory_note(self.persona.uid, 5, "石蓮是貓")
        self.db.commit_dream(self.persona.uid, [(user_subject(5), "# 石蓮 v1")], [(n1, True, ""), (n2, False, "無根據")], [1, 2])
        self.db.commit_dream(self.persona.uid, [(user_subject(5), "# 石蓮 v2")], [], [])
        page = self.db.get_memory_page(self.persona.uid, user_subject(5))
        self.assertEqual((page.version, page.content), (2, "# 石蓮 v2"))
        self.assertEqual(self.db.list_memory_page_history(page.page_uid)[0][2], "# 石蓮 v1")
        statuses = {n.note_uid: n.status for n in self.db.list_memory_notes(self.persona.uid)}
        self.assertEqual(statuses, {n1: NOTE_INTEGRATED, n2: NOTE_REJECTED})
        self.assertEqual(self.db.count_unconsolidated_interactions(self.persona.uid), 0)
        # empty content deletes
        self.db.commit_dream(self.persona.uid, [(user_subject(5), "")], [], [])
        self.assertIsNone(self.db.get_memory_page(self.persona.uid, user_subject(5)))

    def test_dream_transaction_rolls_back_on_error(self):
        with self.assertRaises(ValueError), self.db.transaction():
            self.db.memory_pages.upsert(self.persona.uid, SHARED_SUBJECT, "# shared", [])
            self.db.memory_notes.set_status(1, "bogus")  # raises inside the transaction
        self.assertIsNone(self.db.get_memory_page(self.persona.uid, SHARED_SUBJECT))

    def test_legacy_migration_runs_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.db")
            db = PersonaDatabase(path)
            pid = _persona(db).uid
            db.create_persona_memory("舊的摘要", pid, [])
            db.save_chat_interaction(ChatInteraction(1, 5, pid, main_content="r", user_prompt="p"))
            db._conn.execute("PRAGMA user_version = 0")  # pretend this DB predates the migration
            db._conn.close()

            db = PersonaDatabase(path)
            notes = db.list_memory_notes(pid, status=NOTE_PENDING)
            self.assertEqual(len(notes), 1)
            self.assertIn("舊的摘要", notes[0].content)
            self.assertEqual(db.count_unconsolidated_interactions(pid), 0)
            db._conn.close()

            db = PersonaDatabase(path)  # reopening must not duplicate notes or fail on existing columns
            self.assertEqual(len(db.list_memory_notes(pid)), 1)
            cols = {row[1] for row in db._conn.execute("PRAGMA table_info(chat_interactions)")}
            self.assertIn("jev_topic", cols)
            db._conn.close()

    def test_forget_user_keeps_transcripts(self):
        self.db.save_chat_interaction(ChatInteraction(1, 5, self.persona.uid, main_content="r", user_prompt="p"))
        self.db.create_memory_note(self.persona.uid, 5, "note")
        self.db.commit_dream(self.persona.uid, [(user_subject(5), "# 石蓮")], [], [1])
        self.assertEqual(self.db.forget_user(self.persona.uid, 5), (True, 1))
        self.assertIsNotNone(self.db.get_chat_interaction(1))


class TestAttachImage(unittest.TestCase):
    def test_does_not_mutate_input(self):
        messages = [{"role": "user", "content": "看這張圖"}]
        out = _attach_image(messages, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}})
        self.assertEqual(messages, [{"role": "user", "content": "看這張圖"}])
        self.assertIsInstance(out[-1]["content"], list)
        self.assertEqual(_attach_image(messages, None), messages)


# ---------------------------------------------------------------------- LLM tool loop + orchestration


class TestToolLoop(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _install_moderation()
        self.api = LLMAPI()
        self.db = PersonaDatabase(":memory:")
        self.persona = _persona(self.db)
        self.user = UserDict(uid=5, name="shilian", preferred_name="石蓮")

    async def test_deferred_session_uses_the_generated_interaction(self):
        self.api.llm_apis = [FakeClient([_resp(content="好")])]
        response = await self.api.persona_chat_oneshot("hi", self.persona, self.user, commit_session=False)
        self.assertIsNotNone(response.interaction)
        self.assertNotIn(self.persona.uid, self.api.persona_session_memory)
        self.api.commit_interaction(self.persona.uid, response.interaction)
        self.assertIs(self.api.inspect_memory(self.persona.uid)[0], response.interaction)

    async def test_tool_call_then_answer(self):
        fake = FakeClient([
            _resp(tool_calls=[_tool_call("c1", "search_memory", {"query": "期中考"})], reasoning="想一下"),
            _resp(content="你下週三要考微積分！"),
        ])
        self.api.llm_apis = [fake]
        seen = []

        async def executor(name: str, args: dict[str, Any]) -> str:
            seen.append((name, args))
            return "- [2026-11-20 · 筆記] 期中考是微積分"

        response = await self.api.persona_chat_oneshot("我要考什麼？", self.persona, self.user,
                                                       tools=[{"type": "function"}], tool_executor=executor, msg_uid=42)
        self.assertEqual(response._code, 200)
        self.assertEqual(seen, [("search_memory", {"query": "期中考"})])
        self.assertEqual(response.tool_log[0][0], "search_memory")
        second = fake.completions.calls[1]["messages"]
        self.assertEqual(second[-1]["role"], "tool")
        self.assertEqual(second[-2]["reasoning_content"], "想一下")  # echoed back for DeepSeek thinking mode
        self.assertEqual(response.token_usage["total_tokens"], 30)
        memory = self.api.inspect_memory(self.persona.uid)
        self.assertEqual(len(memory), 1)
        self.assertIs(memory[0], response.interaction)
        self.assertEqual((memory[0].msg_uid, memory[0].user_prompt), (42, "我要考什麼？"))
        # history expansion never contains tool messages
        roles = [m["role"] for m in self.api.expand_chat_interaction_to_messages(memory)]
        self.assertEqual(roles, ["user", "assistant"])

    async def test_tool_rounds_are_bounded(self):
        def answer_when_forced(kwargs: dict[str, Any]) -> Any:
            if kwargs.get("tool_choice") == "none":
                return _resp(content="好啦我直接回答")
            return _resp(tool_calls=[_tool_call("c", "search_memory", {"query": "x"})])

        fake = FakeClient([answer_when_forced] * 3)
        self.api.llm_apis = [fake]

        async def executor(name: str, args: dict[str, Any]) -> str:
            return "nothing"

        response = await self.api.persona_chat_oneshot("hi", self.persona, self.user, tools=[{"type": "function"}],
                                                       tool_executor=executor)
        self.assertEqual(response.response_text, "好啦我直接回答")
        self.assertEqual(len(fake.completions.calls), 3)
        self.assertEqual(fake.completions.calls[2]["tool_choice"], "none")

    async def test_failed_or_rejected_replies_are_not_remembered(self):
        self.api.llm_apis = [FakeClient([_resp(content="")])]
        empty = await self.api.persona_chat_oneshot("hi", self.persona, self.user)
        self.assertEqual(empty._code, -1)

        _install_moderation(reject=True)
        self.api.llm_apis = [FakeClient([_resp(content="不該送出的話")])]
        rejected = await self.api.persona_chat_oneshot("hi", self.persona, self.user)
        self.assertTrue(rejected.rejected)
        self.assertEqual(rejected._code, -1)

        self.api.debug_mode = True
        debug = await self.api.persona_chat_oneshot("hi", self.persona, self.user)
        self.assertEqual(debug._code, -1)
        self.assertEqual(self.api.inspect_memory(self.persona.uid), [])

    async def test_image_not_stored_in_memory(self):
        fake = FakeClient([_resp(content="好可愛的貓")])
        self.api.llm_apis = [fake]
        response = await self.api.persona_chat_oneshot("看", self.persona, self.user, encoded_image="AAAA",
                                                       image_mime="image/png")
        sent_last = fake.completions.calls[0]["messages"][-1]["content"]
        self.assertEqual(sent_last[0]["image_url"]["url"], "data:image/png;base64,AAAA")
        self.assertEqual(response.interaction.user_prompt, "看")


class TestChatContextManager(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _install_moderation()
        self.state = ChatContextManager(db_path=":memory:")
        self.db = self.state.db
        self.persona = _persona(self.db)
        self.user = UserDict(uid=5, name="shilian", preferred_name="石蓮")

    async def _chat(self, script: list[Any], text: str = "我下週三期中考，記住喔") -> TrimedResponse:
        self.state.llm_api.llm_apis = [FakeClient(script)]
        return await self.state.chat(self.persona, self.user, text)

    async def test_delivery_return_and_repeated_commit_each_publish_once(self):
        pid = self.persona.uid
        self.state.llm_api.llm_apis = [FakeClient([_resp(content="好"), _resp(content="收到")])]

        async def deliver(response: TrimedResponse, commit: Callable[[], None]) -> None:
            self.assertIsNone(self.db.get_chat_interaction(response.interaction.msg_uid))
            self.assertNotIn(response.interaction.msg_uid, self.state.llm_api.session_msg_uids(pid))
            if response.response_text == "收到":
                commit()
                commit()
                self.assertIsNotNone(self.db.get_chat_interaction(response.interaction.msg_uid))
            await asyncio.sleep(0)

        for count in (1, 2):
            await self.state.chat(self.persona, self.user, "hi", deliver=deliver)
            self.assertEqual(len(self.db.list_chat_interactions_for_persona(pid)), count)
            self.assertEqual(len(self.state.llm_api.inspect_memory(pid)), count)
            self.assertEqual(self.db.get_persona_no_check(pid).interaction_count, count)

    async def test_remember_note_is_saved_with_turn(self):
        response = await self._chat([
            _resp(tool_calls=[_tool_call("c1", "remember", {"content": "石蓮下週三期中考"})]),
            _resp(content="好，我記住了！"),
        ])
        ci = response.interaction
        self.assertEqual(self.db.get_chat_interaction(ci.msg_uid).user_display_name, "石蓮")
        notes = self.db.list_memory_notes(self.persona.uid)
        self.assertEqual([(n.content, n.source_msg_uid, n.user_uid) for n in notes], [("石蓮下週三期中考", ci.msg_uid, 5)])

    async def test_failed_turn_writes_nothing(self):
        response = await self._chat([
            _resp(tool_calls=[_tool_call("c1", "remember", {"content": "x"})]),
            _resp(content=""),
        ])
        self.assertEqual(response._code, -1)
        self.assertEqual(self.db.list_memory_notes(self.persona.uid), [])
        self.assertEqual(self.db.list_chat_interactions_for_persona(self.persona.uid), [])

    async def test_dream_writes_pages_and_consolidates(self):
        await self._chat([_resp(tool_calls=[_tool_call("c1", "remember", {"content": "石蓮下週三期中考"})]),
                          _resp(content="好！")])
        note = self.db.list_memory_notes(self.persona.uid)[0]
        dream_json = json.dumps({
            "ops": [
                {"subject": "user:5", "op": "set_title", "text": "# 石蓮：學生"},
                {"subject": "user:5", "op": "add", "section": "基本與近況",
                 "text": "2026-12-02 期中考（石蓮說的，已確認）"},
            ],
            "notes": [{"note_id": note.note_uid, "verdict": "integrated", "reason": "對話中有提到"}],
        }, ensure_ascii=False)
        dream_client = FakeClient([_resp(content=f"```json\n{dream_json}\n```")])
        self.state.llm_api.llm_apis = [dream_client]
        result = await self.state.dream(self.persona)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.turns_consolidated, 1)
        self.assertIn("石蓮下週三期中考", dream_client.completions.calls[0]["messages"][-1]["content"])
        self.assertEqual(self.db.count_unconsolidated_interactions(self.persona.uid), 0)
        self.assertTrue(all(ci.is_memorized for ci in self.state.llm_api.inspect_memory(self.persona.uid)))

        # the page is injected for this speaker and searchable
        context = self.state.build_memory_context(self.persona, self.user)
        self.assertIn("期中考", context)
        self.assertIn("search_memory", context)
        hits = self.state.search_memory(self.persona, "期中考", "石蓮")
        self.assertEqual(hits[0].doc.kind, "page")
        # another user sees only the index line, not the page body
        other = self.state.build_memory_context(self.persona, UserDict(uid=6, name="other"))
        self.assertIn("石蓮：學生", other)
        self.assertNotIn("2026-12-02", other)

        # explicit rewrite mode (used for compaction) still works
        rewrite_json = json.dumps({
            "pages": [{"subject": "user:5", "content": "# 石蓮：學生\n- 壓縮後的條目"}],
            "notes": [],
        }, ensure_ascii=False)
        await self._chat([_resp(content="嗯")], "第二輪")
        self.state.llm_api.llm_apis = [FakeClient([_resp(content=rewrite_json)])]
        res_rw = await self.state.dream(self.persona, mode="rewrite")
        self.assertTrue(res_rw.ok, res_rw.message)
        self.assertIn("壓縮後的條目", self.db.get_memory_page(self.persona.uid, user_subject(5)).content)

    async def test_bad_dream_output_writes_nothing_and_backs_off(self):
        await self._chat([_resp(content="好！")])
        self.state.llm_api.llm_apis = [FakeClient([_resp(content="抱歉我不會")])]
        result = await self.state.dream(self.persona)
        self.assertFalse(result.ok)
        self.assertEqual(self.db.count_unconsolidated_interactions(self.persona.uid), 1)
        self.assertEqual(self.db.list_memory_pages(self.persona.uid), [])
        self.assertTrue(self.state._in_backoff(self.persona.uid))
        self.assertNotIn(self.persona.uid, self.state.idle_dream_candidates())

    async def test_rehydrate_bonk_and_goback(self):
        for text in ("一", "二"):
            await self._chat([_resp(content=f"回{text}")], text)
        fresh = ChatContextManager(db_path=":memory:")
        fresh.db = self.db  # same DB, new process
        self.assertEqual(fresh.ensure_session(self.persona.uid), 2)
        self.assertEqual([c.user_prompt for c in fresh.llm_api.inspect_memory(self.persona.uid)], ["一", "二"])

        result = fresh.goback(self.persona.uid)
        self.assertIsNotNone(result)
        self.assertEqual(result.interaction.user_prompt, "二")
        self.assertEqual(result.notes_deleted, 0)
        self.assertFalse(result.was_consolidated)
        self.assertIsNone(self.db.get_chat_interaction(result.interaction.msg_uid))

        fresh.bonk(self.persona.uid)
        restarted = ChatContextManager(db_path=":memory:")
        restarted.db = self.db
        self.assertEqual(restarted.ensure_session(self.persona.uid), 0)  # bonk survives restarts

    async def test_bonk_clears_unconsolidated_turns_and_pending_notes_but_keeps_consolidated(self):
        # Turn 1 gets dreamed (consolidated) -> must survive /bonk
        await self._chat([
            _resp(content="記住了", tool_calls=[_tool_call("c1", "remember", {"content": "石蓮喜歡拉麵"})]),
        ], "我喜歡拉麵")
        n1 = self.db.list_memory_notes(self.persona.uid)[0]
        dream_json = json.dumps({
            "ops": [{"subject": "user:5", "op": "set_title", "text": "# 石蓮"},
                    {"subject": "user:5", "op": "add", "section": "基本與近況", "text": "喜歡拉麵"}],
            "notes": [{"note_id": n1.note_uid, "verdict": "integrated", "reason": "ok"}],
        }, ensure_ascii=False)
        self.state.llm_api.llm_apis = [FakeClient([_resp(content=dream_json)])]
        await self.state.dream(self.persona)

        # Turn 2 & 3 are unconsolidated (weird topic + pending note) -> /bonk must wipe them
        await self._chat([
            _resp(content="怪怪的回覆", tool_calls=[_tool_call("c2", "remember", {"content": "奇怪話題筆記"})]),
        ], "聊奇怪話題")
        await self._chat([_resp(content="繼續怪怪的")], "再聊一句")
        self.assertEqual(self.db.count_unconsolidated_interactions(self.persona.uid), 2)
        self.assertEqual(len(self.db.list_memory_notes(self.persona.uid, status=NOTE_PENDING)), 1)

        # bonk_preview reports exact blast radius without modifying the DB
        preview = self.state.bonk_preview(self.persona.uid)
        self.assertEqual((preview["turns"], preview["notes"], preview["users"]), (2, 1, ["石蓮"]))

        # soft bonk resets RAM session + watermark while keeping unconsolidated turns & pending notes
        soft = self.state.bonk(self.persona.uid, purge_unconsolidated=False)
        self.assertEqual((soft.turns_deleted, soft.notes_deleted), (0, 0))
        self.assertEqual(self.state.llm_api.inspect_memory(self.persona.uid), [])
        self.assertEqual(self.db.count_unconsolidated_interactions(self.persona.uid), 2)
        self.assertEqual(len(self.db.list_memory_notes(self.persona.uid, status=NOTE_PENDING)), 1)

        # hard bonk removes unconsolidated turns & pending notes while preserving consolidated history + page
        res = self.state.bonk(self.persona.uid, purge_unconsolidated=True)
        self.assertEqual((res.turns_deleted, res.notes_deleted), (2, 1))
        self.assertEqual(self.db.count_unconsolidated_interactions(self.persona.uid), 0)
        self.assertEqual(self.db.list_memory_notes(self.persona.uid, status=NOTE_PENDING), [])
        # Consolidated turn, integrated note, and memory page all remain intact
        self.assertEqual(len(self.db.list_chat_interactions_for_persona(self.persona.uid)), 1)
        self.assertEqual(len(self.db.list_memory_notes(self.persona.uid, status=NOTE_INTEGRATED)), 1)
        self.assertIsNotNone(self.db.get_memory_page(self.persona.uid, user_subject(5)))

    async def test_goback_deletes_turns_pending_notes_only(self):
        await self._chat([
            _resp(content="記住了", tool_calls=[_tool_call("c1", "remember", {"content": "石蓮喜歡拉麵"})]),
        ], "我喜歡拉麵")
        await self._chat([
            _resp(content="回錯了", tool_calls=[_tool_call("c2", "remember", {"content": "石蓮明天出差"})]),
        ], "我明天出差")
        self.assertEqual([n.content for n in self.db.list_memory_notes(self.persona.uid)],
                         ["石蓮喜歡拉麵", "石蓮明天出差"])

        reverted = self.state.goback(self.persona.uid)
        self.assertIsNotNone(reverted)
        self.assertEqual((reverted.notes_deleted, reverted.was_consolidated), (1, False))
        # Only the reverted turn's pending note is removed; earlier turn's note stays intact.
        self.assertEqual([n.content for n in self.db.list_memory_notes(self.persona.uid)], ["石蓮喜歡拉麵"])

        # If a turn was already consolidated by dreaming, goback reports was_consolidated=True and keeps integrated history.
        n1 = self.db.list_memory_notes(self.persona.uid)[0]
        dream_json = json.dumps({
            "ops": [{"subject": "user:5", "op": "set_title", "text": "# 石蓮"},
                    {"subject": "user:5", "op": "add", "section": "基本與近況", "text": "喜歡拉麵"}],
            "notes": [{"note_id": n1.note_uid, "verdict": "integrated", "reason": "ok"}],
        }, ensure_ascii=False)
        self.state.llm_api.llm_apis = [FakeClient([_resp(content=dream_json)])]
        await self.state.dream(self.persona)
        reverted2 = self.state.goback(self.persona.uid)
        self.assertIsNotNone(reverted2)
        self.assertEqual((reverted2.notes_deleted, reverted2.was_consolidated), (0, True))
        self.assertEqual([n.status for n in self.db.list_memory_notes(self.persona.uid)], [NOTE_INTEGRATED])

    async def test_auto_dream_threshold(self):
        for text in ("一", "二"):
            await self._chat([_resp(content="嗯")], text)
        self.assertFalse(self.state.should_dream(self.persona.uid))
        await self._chat([_resp(content="嗯")], "三")
        self.assertTrue(self.state.should_dream(self.persona.uid))  # summary_memory_range = 3


class TestUsageCounter(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _install_moderation()
        config_loader.config_toml["usage"] = {"tz_offset_hours": 8, "daily_limits": {"fake-model": 4}}
        self.state = ChatContextManager(db_path=":memory:")
        self.persona = _persona(self.state.db)
        self.user = UserDict(uid=5, name="shilian", preferred_name="石蓮")

    async def asyncTearDown(self):
        config_loader.config_toml.pop("usage", None)

    def _rows(self) -> dict[tuple[str, str], tuple[int, int]]:
        return {(r.model, r.kind): (r.requests, r.errors) for r in self.state.db.list_llm_usage(self.state.usage_day())}

    async def test_counts_each_request_by_kind(self):
        self.state.llm_api.llm_apis = [FakeClient([
            _resp(tool_calls=[_tool_call("c1", "search_memory", {"query": "x"})]), _resp(content="好"),
        ])]
        await self.state.chat(self.persona, self.user, "hi")
        self.assertEqual(self._rows(), {("fake-model", "chat"): (1, 0), ("fake-model", "tool"): (1, 0)})
        self.assertIn("2/4 request", self.state.usage_brief())

        self.state.llm_api.llm_apis = [FakeClient([_resp(content='{"pages": [], "notes": []}')])]
        await self.state.dream(self.persona)
        self.assertEqual(self._rows()[("fake-model", "dream")], (1, 0))

    async def test_errors_count_and_quota_alerts(self):
        import httpx  # noqa: PLC0415
        import openai  # noqa: PLC0415

        async def boom(**_kwargs: Any) -> NoReturn:
            raise openai.APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1:9"))

        failing = FakeClient([])
        failing.completions.create = boom  # type: ignore[method-assign]
        self.state.llm_api.llm_apis = [failing]
        for _ in range(4):
            response = await self.state.chat(self.persona, self.user, "hi")
            self.assertEqual(response._code, -1)
        self.assertEqual(self._rows(), {("fake-model", "chat"): (4, 4)})
        alerts = self.state.pop_quota_alerts()
        self.assertEqual(len(alerts), 2)  # 90% and 100%, each once
        self.assertIn("4/4", alerts[-1])
        self.assertEqual(self.state.pop_quota_alerts(), [])
        report = self.state.usage_report()
        self.assertIn("4/4 request（100%）", report)
        self.assertIn("失敗 4", report)

    def test_usage_numbers_reads_cache_fields(self):
        deepseek = SimpleNamespace(prompt_tokens=100, completion_tokens=5, prompt_cache_hit_tokens=80)
        openai_like = SimpleNamespace(prompt_tokens=100, completion_tokens=5,
                                      prompt_tokens_details=SimpleNamespace(cached_tokens=64), cost=0.01)
        self.assertEqual(usage_numbers(deepseek)["cached_tokens"], 80)
        self.assertEqual(usage_numbers(openai_like)["cached_tokens"], 64)
        self.assertEqual(usage_numbers(None)["prompt_tokens"], 0)


class TestTurnTrace(unittest.IsolatedAsyncioTestCase):
    """The dashboard's per-turn traces: what one chat turn sent, called and got back."""

    async def asyncSetUp(self):
        _install_moderation()
        self.state = ChatContextManager(db_path=":memory:")
        self.persona = _persona(self.state.db)
        self.user = UserDict(uid=5, name="shilian", preferred_name="石蓮")
        self.events: list[tuple[str, object]] = []
        self.state.traces.on_change = lambda kind, payload: self.events.append((kind, payload))

    async def _chat(self, script: list, text: str = "我要考什麼？") -> tuple[TrimedResponse, FakeClient]:
        fake = FakeClient(script)
        self.state.llm_api.llm_apis = [fake]
        return await self.state.chat(self.persona, self.user, text), fake

    async def test_tool_round_is_traced_in_full(self):
        response, fake = await self._chat([
            _resp(tool_calls=[_tool_call("c1", "search_memory", {"query": "期中考 微積分"})],
                  prompt_tokens=1000, cached_tokens=800),
            _resp(content="你下週三要考微積分！\n第二行", prompt_tokens=1100, cached_tokens=1000, cost=0.002),
        ])
        trace = self.state.traces.get(str(response.interaction.msg_uid))
        self.assertEqual(trace.status, "ok")
        self.assertEqual([(r.n, r.kind, r.provider, r.model) for r in trace.requests],
                         [(1, "chat", "fake", "fake-model"), (2, "tool", "fake", "fake-model")])
        self.assertEqual([r.cached_tokens for r in trace.requests], [800, 1000])
        self.assertTrue(all(r.latency_s >= 0 and not r.error for r in trace.requests))
        # the full tool result, exactly what the model saw (the Discord debug line only gets 120 chars of it)
        sent_tool_msg = fake.completions.calls[1]["messages"][-1]["content"]
        self.assertEqual([(t.name, t.args, t.result) for t in trace.tool_calls],
                         [("search_memory", {"query": "期中考 微積分"}, sent_tool_msg)])
        # prompt inspector: sizes match what was sent, depth0 is the block in front of the user's words
        messages = fake.completions.calls[0]["messages"]  # one list, extended in place by the tool round
        self.assertEqual(trace.prompt.system_chars, len(messages[0]["content"]))
        self.assertEqual(trace.prompt.prefix_state, "baseline")
        self.assertIn("<當下>", trace.prompt.depth0)
        latest_user = next(m for m in reversed(messages) if m["role"] == "user")
        self.assertTrue(latest_user["content"].startswith(trace.prompt.depth0))
        # the list header
        header = self.state.traces.headers()[0]
        self.assertEqual(header["trace_id"], str(response.interaction.msg_uid))
        self.assertEqual((header["user_uid"], header["user_name"], header["reply"]), ("5", "石蓮", "你下週三要考微積分！"))
        self.assertEqual((header["requests"], header["tool_calls"]), (2, 1))
        self.assertAlmostEqual(header["cache_hit"], 1800 / 2100)
        self.assertAlmostEqual(header["cost"], 0.002)
        self.assertEqual(self.state.traces.in_flight(), [])

    async def test_live_events_follow_the_turn(self):
        await self._chat([_resp(tool_calls=[_tool_call("c1", "remember", {"content": "x"})]), _resp(content="好")])
        phases = [payload[0]["phase"] for kind, payload in self.events if kind == "inflight" and payload]
        self.assertEqual(phases, ["starting", "LLM request 1", "tool remember", "LLM request 2", "moderation"])
        self.assertEqual(self.events[-2][0], "trace")
        self.assertEqual(self.events[-1], ("inflight", []))

    async def test_prefix_check_baseline_unchanged_changed(self):
        for text in ("一", "二"):
            await self._chat([_resp(content="嗯")], text)
        self.persona.content = "你是{{user}}的貓娘女僕。最喜歡甜點。"
        await self._chat([_resp(content="嗯")], "三")
        headers = self.state.traces.headers()
        self.assertEqual([h["prefix_state"] for h in reversed(headers)], ["baseline", "unchanged", "changed"])
        diff = self.state.traces.get(headers[0]["trace_id"]).prompt.system_diff
        self.assertIn("+你是石蓮的貓娘女僕。最喜歡甜點。", diff)
        self.assertIn("-你是石蓮的貓娘女僕。", diff)

    async def test_failed_turns_are_kept(self):
        import httpx  # ruff: ignore[import-outside-top-level]
        import openai  # ruff: ignore[import-outside-top-level]

        async def boom(**_kwargs: object) -> None:  # ruff: ignore[unused-async] stands in for an async create()
            raise openai.APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1:9"))

        failing = FakeClient([])
        failing.completions.create = boom  # type: ignore[method-assign]
        self.state.llm_api.llm_apis = [failing]
        await self.state.chat(self.persona, self.user, "hi")
        _install_moderation(reject=True)
        await self._chat([_resp(content="不該送出的話")])
        _install_moderation()
        await self._chat([_resp(content="")])

        headers = self.state.traces.headers()
        self.assertEqual([h["status"] for h in headers], ["empty", "rejected", "api_error"])
        api_error = self.state.traces.get(headers[2]["trace_id"])
        self.assertIn("APIConnectionError", api_error.requests[0].error)
        self.assertIn("API Error", api_error.error)
        self.assertEqual(self.state.traces.in_flight(), [])
        self.assertEqual(self.state.db.list_chat_interactions_for_persona(self.persona.uid), [])  # only the traces

    async def test_an_exception_still_finishes_the_trace(self):
        def broken(*_args: object, **_kwargs: object) -> None:
            msg = "layout exploded"
            raise RuntimeError(msg)

        self.state.build_prompt_layout = broken  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            await self._chat([])
        header = self.state.traces.headers()[0]
        self.assertEqual((header["status"], header["error"]), ("error", "RuntimeError: layout exploded"))
        self.assertEqual(self.state.traces.in_flight(), [])

    def test_ring_buffer_caps_and_a_broken_listener_is_harmless(self):
        recorder = TraceRecorder(limit=2)

        def broken(_kind: str, _payload: object) -> None:
            msg = "listener bug"
            raise ValueError(msg)

        recorder.on_change = broken
        with self.assertLogs("helper_func.turn_trace", level="ERROR"):
            for i in range(3):
                trace = recorder.start(str(i), persona_uid=1, persona_name="p", user_uid=2**60, user_name="u",
                                       message=f"m{i}")
                trace.add_tool_call("search_memory", {"query": "q"}, "x" * 5000)
                recorder.finish(trace, "ok", reply=f"r{i}")
        self.assertEqual([h["trace_id"] for h in recorder.headers()], ["2", "1"])
        self.assertIsNone(recorder.get("0"))
        self.assertEqual(recorder.headers()[0]["user_uid"], str(2**60))  # past 2^53: a string for JS
        self.assertTrue(recorder.get("2").tool_calls[0].result.startswith("x" * 4000 + "…"))

    def test_chat_cache_hit_window(self):
        now = [0.0]
        recorder = TraceRecorder(clock=lambda: now[0])
        trace = recorder.start("a", persona_uid=1, persona_name="p", user_uid=1, user_name="u", message="m")
        trace.add_request("chat", "p", "m", {"prompt_tokens": 100, "cached_tokens": 0}, 1.0)  # at t=0
        now[0] = 1000
        trace.add_request("tool", "p", "m", {"prompt_tokens": 100, "cached_tokens": 90}, 1.0)
        trace.add_request("tool", "p", "m", None, 1.0, error="boom")  # errors carry no tokens and don't count
        recorder.finish(trace, "ok")
        now[0] = 3700  # the first request is 3700 s old (outside the hour), the second 2700 s (inside)
        self.assertAlmostEqual(recorder.chat_cache_hit(3600), 0.9)
        now[0] = 10_000
        self.assertIsNone(recorder.chat_cache_hit(3600))


class TestDashboardConfigHelpers(unittest.TestCase):
    def setUp(self):
        self._saved = copy.deepcopy(config_loader.config_toml["api_token"])
        config_loader.config_toml["api_token"].update({
            "tok": {"model": "m-shared", "billing": "token"},
            "req": {"model": "m-req", "billing": "Request"},
            "req2": {"model": "m-shared", "billing": "request"},
            "typo": {"model": "m-typo", "billing": "per_request"},
        })

    def tearDown(self):
        config_loader.config_toml["api_token"] = self._saved

    def test_billing_per_provider_and_per_model(self):
        self.assertEqual(provider_billing("tok"), "token")
        self.assertEqual(provider_billing("req"), "request")  # case-insensitive
        self.assertEqual(provider_billing("typo"), "unknown")
        self.assertEqual(provider_billing("missing"), "unknown")
        billing = model_billing()
        self.assertEqual(billing["m-req"], "request")
        self.assertEqual(billing["m-shared"], "mixed")  # token- and request-billed providers serve the same id
        self.assertEqual(billing["m-typo"], "unknown")
        self.assertEqual(billing["fake-model"], "unknown")  # the fake provider sets no billing

    def test_turn_debug_toggle(self):
        response = TrimedResponse(response_text="hi", timestamp=1, token_usage={"total_tokens": 15},
                                  tool_log=[("search_memory", {"query": "x"}, "結果")])
        briefs = []

        def brief() -> str:
            briefs.append(1)
            return "今日 fake-model: 2 request"

        full = turn_debug_lines("哈基亞", "https://jump", response, brief, ["⚠️ alert"], detailed=True)
        self.assertEqual(full[0], "-# 哈基亞 https://jump")
        self.assertIn("🔎 search_memory(query='x') → '結果'", full[1])
        self.assertEqual(full[-2:], ["-# 📊 今日 fake-model: 2 request", "⚠️ alert"])
        self.assertEqual(turn_debug_lines("哈基亞", "", response, brief, ["⚠️ alert"], detailed=False), ["⚠️ alert"])
        self.assertEqual(len(briefs), 1)  # off = no usage query either


class TestRequestsPerTurn(unittest.IsolatedAsyncioTestCase):
    """How many requests one chat turn costs: 1 / 2 / 3, parallel tool calls, remember without a round trip."""

    async def asyncSetUp(self):
        _install_moderation()
        self._saved = copy.deepcopy(config_loader.config_toml)
        self.state = ChatContextManager(db_path=":memory:")
        self.persona = _persona(self.state.db)
        self.user = UserDict(uid=5, name="shilian", preferred_name="石蓮")

    async def asyncTearDown(self):
        config_loader.config_toml.clear()  # same dict object: every module holds a reference to it
        config_loader.config_toml.update(self._saved)

    async def _turn(self, script: list, text: str = "記住喔，我明天要考試") -> tuple[TrimedResponse, FakeClient]:
        fake = FakeClient(script)
        self.state.llm_api.llm_apis = [fake]
        return await self.state.chat(self.persona, self.user, text), fake

    def _newest_trace(self) -> TurnTrace | None:
        return self.state.traces.get(self.state.traces.headers()[0]["trace_id"])

    def _notes(self) -> list[str]:
        return [n.content for n in self.state.db.list_memory_notes(self.persona.uid)]

    async def test_no_tool_call_is_one_request(self):
        _, fake = await self._turn([_resp(content="嗨嗨～")], "嗨")
        self.assertEqual(len(fake.completions.calls), 1)

    async def test_reply_text_with_only_remember_is_one_request(self):
        response, fake = await self._turn([
            _resp(content="好，我記住了！", tool_calls=[_tool_call("c1", "remember", {"content": "石蓮明天考試"})]),
        ])
        self.assertEqual(len(fake.completions.calls), 1)
        self.assertEqual(response.response_text, "好，我記住了！")
        self.assertEqual(self._notes(), ["石蓮明天考試"])
        trace = self._newest_trace()
        self.assertEqual((len(trace.requests), [t.name for t in trace.tool_calls], trace.status), (1, ["remember"], "ok"))

    async def test_remember_inline_can_be_turned_off(self):
        config_loader.config_toml["memory"]["remember_inline"] = False
        response, fake = await self._turn([
            _resp(content="好，我記住了！", tool_calls=[_tool_call("c1", "remember", {"content": "石蓮明天考試"})]),
            _resp(content="記好囉"),
        ])
        self.assertEqual(len(fake.completions.calls), 2)
        self.assertEqual(response.response_text, "記好囉")

    async def test_remember_without_reply_text_is_two_requests(self):
        response, fake = await self._turn([
            _resp(tool_calls=[_tool_call("c1", "remember", {"content": "石蓮明天考試"})]),
            _resp(content="好，記住了"),
        ])
        self.assertEqual(len(fake.completions.calls), 2)  # nothing to send yet: the model has to write the answer
        self.assertEqual(response.response_text, "好，記住了")

    async def test_search_and_remember_in_one_response_are_two_requests(self):
        response, fake = await self._turn([
            _resp(content="我查一下喔", tool_calls=[_tool_call("c1", "search_memory", {"query": "考試 科目"}),
                                                  _tool_call("c2", "remember", {"content": "石蓮明天考試"})]),
            _resp(content="你明天考微積分，加油！"),
        ], "我明天考試，記住喔！我之前說過要考什麼？")
        self.assertEqual(len(fake.completions.calls), 2)  # search needs its result read: the text doesn't end it
        tool_messages = [m for m in fake.completions.calls[1]["messages"] if m["role"] == "tool"]
        self.assertEqual(len(tool_messages), 2)  # both calls answered in the same round
        self.assertEqual(response.response_text, "你明天考微積分，加油！")
        self.assertEqual(self._notes(), ["石蓮明天考試"])

    async def test_a_second_round_that_needs_the_first_is_three_requests(self):
        _, fake = await self._turn([
            _resp(tool_calls=[_tool_call("c1", "search_memory", {"query": "樂器"})]),
            _resp(tool_calls=[_tool_call("c2", "search_memory", {"query": "吉他 鋼琴 練習"})]),  # empty -> retry
            _resp(content="你在學吉他吧？"),
        ], "我之前說我在學什麼樂器？")
        self.assertEqual(len(fake.completions.calls), 3)
        self.assertEqual(fake.completions.calls[2]["tool_choice"], "none")  # max_tool_rounds = 2: answer now

    async def test_parallel_tool_calls_is_sent_only_next_to_tools(self):
        _, fake = await self._turn([_resp(content="嗨")], "嗨")
        self.assertNotIn("parallel_tool_calls", fake.completions.calls[0])  # off unless the provider opts in
        config_loader.config_toml["api_token"]["fake"]["parallel_tool_calls"] = True
        _, fake = await self._turn([_resp(content="嗨")], "嗨")
        self.assertIs(fake.completions.calls[0]["parallel_tool_calls"], True)
        dream_client = FakeClient([_resp(content='{"pages": [], "notes": []}')])
        self.state.llm_api.llm_apis = [dream_client]
        await self.state.dream(self.persona)
        self.assertEqual(len(dream_client.completions.calls), 1)
        self.assertNotIn("parallel_tool_calls", dream_client.completions.calls[0])  # a dream request has no tools


class _DedupeCase(unittest.IsolatedAsyncioTestCase):
    """A persona and a speaker with a /setname self-introduction; `_remember` runs one turn of `remember` calls."""

    INTRO = "我是資工系大三學生，養了一隻叫麻糬的貓，平常喜歡吃漢堡"

    async def asyncSetUp(self) -> None:
        _install_moderation()
        self._saved = copy.deepcopy(config_loader.config_toml)
        self.state = ChatContextManager(db_path=":memory:")
        self.persona = _persona(self.state.db)
        self.user = UserDict(uid=5, name="shilian", preferred_name="石蓮", descr=self.INTRO)

    async def asyncTearDown(self) -> None:
        config_loader.config_toml.clear()
        config_loader.config_toml.update(self._saved)

    async def _remember(self, *contents: str) -> list[str]:
        """One turn whose reply notes `contents`; returns what the tool answered for each."""
        calls = [_tool_call(f"c{i}", "remember", {"content": c}) for i, c in enumerate(contents)]
        self.state.llm_api.llm_apis = [FakeClient([_resp(content="好～", tool_calls=calls)])]
        await self.state.chat(self.persona, self.user, "嗨")
        trace = self.state.traces.get(self.state.traces.headers()[0]["trace_id"])
        return [t.result for t in trace.tool_calls]

    def _notes(self) -> list[str]:
        return [n.content for n in self.state.db.list_memory_notes(self.persona.uid)]


class TestNoteDedupe(_DedupeCase):
    """Seen live: the /setname self-introduction sits in every depth 0, and the model noted it again every turn."""

    async def test_the_self_introduction_is_labelled_and_not_noted_again(self):
        depth0 = self.state.build_prompt_layout(self.persona, self.user).depth0
        self.assertIn("石蓮 的自我介紹（本人設定，每輪都會附上，不用記成筆記）：" + self.INTRO, depth0)
        for _ in range(3):  # what happened live: the same intro, every turn
            [result] = await self._remember("石蓮是資工系大三學生，養了一隻叫麻糬的貓")
            self.assertEqual(result, "不用再記：這件事已經在自我介紹（每輪都會附上）裡了。")
        self.assertEqual(self._notes(), [])

    async def test_known_notes_pages_and_this_turn_count(self):
        results = await self._remember("石蓮下週三要考微積分", "石蓮下週三要考微積分")  # twice in one reply
        self.assertEqual(results[1], "不用再記：這件事已經在這輪已經記下的筆記裡了。")
        self.assertIn("已經在待整理的筆記裡", (await self._remember("石蓮下週三考微積分"))[0])
        self.state.db.commit_dream(self.persona.uid, [(user_subject(5), "# 石蓮：學生\n- 正在學吉他，F 和弦卡關")], [], [])
        self.assertIn("已經在石蓮的記憶頁裡", (await self._remember("石蓮在學吉他，F 和弦一直卡關"))[0])
        self.assertEqual(self._notes(), ["石蓮下週三要考微積分"])

    async def test_updates_and_news_are_kept(self):
        results = await self._remember("石蓮不喜歡吃漢堡了", "石蓮的貓麻糬生病了，在看獸醫")
        self.assertEqual(results, ["已記下，之後整理記憶時會納入。"] * 2)
        self.assertEqual(self._notes(), ["石蓮不喜歡吃漢堡了", "石蓮的貓麻糬生病了，在看獸醫"])

    async def test_dedupe_can_be_turned_off(self):
        config_loader.config_toml["memory"]["note_dedupe_threshold"] = 0
        await self._remember("石蓮喜歡吃漢堡", "石蓮喜歡吃漢堡")
        self.assertEqual(self._notes(), ["石蓮喜歡吃漢堡", "石蓮喜歡吃漢堡"])

    async def test_jev_semantic_dedupe_allows_status_progression_and_fails_open(self):
        class _FakeJev:
            jev_model = "jev-fake"

            def __init__(self, script: list[dict[str, float] | None]):
                self.script = list(script)
                self.calls: list[tuple[str, str, str]] = []

            async def check_note_duplicate(self, existing: str, note: str, subject: str) -> dict[str, float] | None:
                self.calls.append((existing, note, subject))
                return self.script.pop(0)

        config_loader.config_toml["memory"]["use_jev"] = True
        self.state.db.commit_dream(
            self.persona.uid,
            [(user_subject(5), "# 石蓮\n- 拿到簽證，準備搬去美國（2026-03，對話，已確認）")],
            [],
            [],
        )
        fake_jev = _FakeJev([
            {"has_new_info": 0.05, "status_change": 0.12},  # plan -> completed: keep
            {"has_new_info": 0.06, "status_change": 0.04},  # true duplicate: block
            None,  # Jev outage: fail open (keep)
        ])
        self.state.jev_api = fake_jev  # type: ignore[assignment]

        # 1. Plan -> completed has lexical overlap 1.0 and no CHANGE_MARKERS, yet Jev keeps it.
        [r1] = await self._remember("石蓮搬去美國了")
        self.assertEqual(r1, "已記下，之後整理記憶時會納入。")
        # 2. Unrelated new note skips Jev completely (0 calls).
        calls_before = len(fake_jev.calls)
        [r2] = await self._remember("石蓮最近在研究 Rust")
        self.assertEqual(r2, "已記下，之後整理記憶時會納入。")
        self.assertEqual(len(fake_jev.calls), calls_before)
        # 3. Exact identical pending note short-circuits without calling Jev.
        [r3] = await self._remember("石蓮最近在研究 Rust")
        self.assertIn("已經在待整理的筆記裡", r3)
        self.assertEqual(len(fake_jev.calls), calls_before)
        # 4. High-overlap true duplicate is blocked by Jev.
        [r4] = await self._remember("石蓮喜歡吃漢堡")
        self.assertIn("自我介紹", r4)
        # 5. Jev failure/timeout fails open so real updates are never dropped.
        [r5] = await self._remember("石蓮是資工系大三學生")
        self.assertEqual(r5, "已記下，之後整理記憶時會納入。")
        self.assertEqual(len(fake_jev.calls), 3)
        usage = {(r.model, r.kind): (r.requests, r.errors)
                 for r in self.state.db.list_llm_usage(self.state.usage_day())}
        self.assertEqual(usage[("jev-fake", "jev")], (3, 1))


class _ScriptedJev:
    """check_note_duplicate answers from a script: a scores dict, or None for a Jev failure."""

    jev_model = "jev-fake"

    def __init__(self, script: list[dict[str, float] | None]):
        self.script = list(script)

    async def check_note_duplicate(self, *_args: str) -> dict[str, float] | None:
        return self.script.pop(0)


class TestDedupeLog(_DedupeCase):
    """Every compared pair is logged with its scores, so the thresholds can be evaluated on real notes later."""

    def _log(self) -> list[tuple]:
        return [(r.stage, r.blocked, r.source_label, r.note) for r in self.state.db.list_dedupe_log(self.persona.uid)]

    async def test_jev_pairs_are_logged_with_scores_and_limits(self):
        config_loader.config_toml["memory"].update(use_jev=True, jev_dedupe_max_new=0.3, jev_dedupe_max_change=0.11)
        self.state.db.commit_dream(self.persona.uid, [(user_subject(5), "# 石蓮\n- 拿到簽證，準備搬去美國")], [], [])
        self.state.jev_api = _ScriptedJev([  # type: ignore[assignment]
            {"has_new_info": 0.05, "status_change": 0.12},  # plan -> done: kept
            {"has_new_info": 0.06, "status_change": 0.04},  # duplicate: blocked
            None,  # Jev down: kept
        ])
        await self._remember("石蓮搬去美國了")
        await self._remember("石蓮喜歡吃漢堡")
        await self._remember("石蓮是資工系大三學生")
        rows = self.state.db.list_dedupe_log(self.persona.uid)
        jev_rows = [r for r in rows if r.stage != "below"]
        self.assertEqual([(r.stage, r.blocked) for r in jev_rows], [("jev", False), ("jev", True), ("jev_error", False)])
        self.assertEqual((jev_rows[0].has_new_info, jev_rows[0].status_change), (0.05, 0.12))
        self.assertEqual((jev_rows[0].max_new, jev_rows[0].max_change, jev_rows[0].coverage_threshold), (0.3, 0.11, 0.7))
        self.assertEqual(jev_rows[1].source_label, "自我介紹（每輪都會附上）")
        self.assertIsNone(jev_rows[2].has_new_info)
        self.assertTrue(all(r.user_uid == 5 and r.subject == "石蓮" and r.label is None for r in rows))

    async def test_exact_lexical_and_below_threshold_pairs(self):
        await self._remember("石蓮下週三要考微積分")  # no overlap with anything yet: nothing to log
        self.assertEqual(self._log(), [])
        await self._remember("石蓮下週三要考微積分")  # Jev off: lexical fallback blocks
        await self._remember("石蓮的微積分期中考延期了")  # some overlap, under 0.7: the closest pair is logged
        self.assertEqual(self._log(), [
            ("lexical", True, "待整理的筆記", "石蓮下週三要考微積分"),
            ("below", False, "待整理的筆記", "石蓮的微積分期中考延期了"),
        ])
        config_loader.config_toml["memory"]["use_jev"] = True
        self.state.jev_api = _ScriptedJev([])  # type: ignore[assignment]
        await self._remember("石蓮下週三要考微積分")  # identical text: blocked before Jev
        self.assertEqual(self._log()[-1], ("exact", True, "待整理的筆記", "石蓮下週三要考微積分"))

    async def test_logging_can_be_turned_off_and_never_changes_the_decision(self):
        config_loader.config_toml["memory"]["dedupe_log"] = False
        await self._remember("石蓮喜歡吃漢堡")
        self.assertEqual(self._log(), [])
        config_loader.config_toml["memory"]["dedupe_log"] = True

        def broken(*_args: object, **_kwargs: object) -> int:
            msg = "database is locked"
            raise sqlite3.OperationalError(msg)

        self.state.db.record_dedupe = broken  # type: ignore[method-assign]
        with self.assertLogs("helper_func.chat_context_manager", level="ERROR"):
            [result] = await self._remember("石蓮喜歡吃漢堡")
        self.assertIn("自我介紹", result)

    async def test_labels(self):
        await self._remember("石蓮喜歡吃漢堡")
        [row] = self.state.db.list_dedupe_log(self.persona.uid)
        self.assertTrue(self.state.db.set_dedupe_label(row.log_uid, "duplicate"))
        self.assertEqual(len(self.state.db.list_dedupe_log(labeled=True)), 1)
        self.assertEqual(self.state.db.list_dedupe_log(labeled=False), [])
        self.assertEqual(self.state.db.list_dedupe_log()[0].labeled_by, "owner")
        with self.assertRaises(ValueError):
            self.state.db.set_dedupe_label(row.log_uid, "maybe")
        self.state.db.set_dedupe_label(row.log_uid, None)
        self.assertIsNone(self.state.db.list_dedupe_log()[0].labeled_by)


class TestPromptLayoutAndRouting(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _install_moderation()
        self._saved = {k: copy.deepcopy(v) for k, v in config_loader.config_toml.items() if isinstance(v, dict)}
        config_loader.config_toml["prompt_preset"] = {"main": "【主提示】", "before_char": "【世界觀】", "after_char": "【回答規則】"}
        self.state = ChatContextManager(db_path=":memory:")
        db = self.state.db
        self.persona = db.get_persona_no_check(db.create_persona("小橘", "你是{{char}}，咖啡廳的橘貓店長。", 1, True))
        self.ming = UserDict(uid=5, name="xiaoming", preferred_name="小明", descr="資工系學生")
        self.hua = UserDict(uid=6, name="ahua", preferred_name="阿華")

    async def asyncTearDown(self):
        config_loader.config_toml.pop("prompt_preset", None)
        for key, value in self._saved.items():
            config_loader.config_toml[key] = value

    async def test_layout_order_and_depth0(self):
        self.state.db.commit_dream(self.persona.uid, [(user_subject(5), "# 小明：學生\n- 芒果過敏")], [], [])
        layout = self.state.build_prompt_layout(self.persona, self.ming)
        order = [layout.system.index(x) for x in ("【主提示】", "【世界觀】", "你是小橘", "【回答規則】", "我認識的人")]
        self.assertEqual(order, sorted(order))
        self.assertNotIn("現在時間", layout.system)
        self.assertNotIn("芒果過敏", layout.system)  # speaker page is volatile in a shared channel -> depth 0
        self.assertIn("現在時間", layout.depth0)
        self.assertIn("資工系學生", layout.depth0)
        self.assertIn("芒果過敏", layout.depth0)

    async def test_prefix_is_stable_across_turns_and_speakers(self):
        fake = FakeClient([_resp(content=f"回覆{i}") for i in range(3)])
        self.state.llm_api.llm_apis = [fake]
        await self.state.chat(self.persona, self.ming, "第一句")
        await self.state.chat(self.persona, self.hua, "第二句")
        await self.state.chat(self.persona, self.ming, "第三句")
        calls = [c["messages"] for c in fake.completions.calls]
        self.assertEqual(calls[0][0], calls[1][0])  # identical system message for different speakers
        for prev, nxt in zip(calls, calls[1:], strict=False):
            self.assertEqual(nxt[: len(prev) - 1], prev[:-1])  # each request extends the previous one's prefix
        self.assertIn("現在時間", calls[2][-1]["content"])
        stored = self.state.llm_api.inspect_memory(self.persona.uid)
        self.assertEqual([ci.user_prompt for ci in stored], ["第一句", "第二句", "第三句"])  # depth 0 never stored

    async def test_chunked_window(self):
        config_loader.config_toml["llm_model"]["detail_memory_range"] = 3
        config_loader.config_toml["memory"]["window_chunk"] = 2
        api = self.state.llm_api
        sizes = []
        for i in range(8):
            api._append_session(1, ChatInteraction(i, 5, 1, user_prompt="p", main_content="r"))
            sizes.append(len(api.inspect_memory(1)))
        self.assertEqual(sizes, [1, 2, 3, 4, 5, 3, 4, 5])
        config_loader.config_toml["memory"]["window_chunk"] = 0  # classic sliding window
        api._append_session(1, ChatInteraction(99, 5, 1, user_prompt="p", main_content="r"))
        self.assertEqual(len(api.inspect_memory(1)), 3)

    @staticmethod
    def _add_provider(name: str = "other", **fields: object) -> None:
        config_loader.config_toml["api_token"][name] = {"url": "http://127.0.0.1:9", "keys": ["sk-o"], **fields}

    async def test_dream_routes_to_its_own_provider(self):
        self._add_provider(model="other-model", extra_body={"thinking": "on"})
        config_loader.config_toml["memory"]["provider_dream"] = "other"  # the model comes with the provider
        chat_fake = FakeClient([_resp(content="好")])
        self.state.llm_api.llm_apis = [chat_fake]
        await self.state.chat(self.persona, self.ming, "嗨")
        dream_fake = FakeClient([_resp(content='{"pages": [], "notes": []}')])
        self.state.llm_api.pool("other").clients = [dream_fake]
        result = await self.state.dream(self.persona)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(len(chat_fake.completions.calls), 1)
        self.assertEqual(dream_fake.completions.calls[0]["model"], "other-model")
        self.assertEqual(dream_fake.completions.calls[0]["extra_body"], {"thinking": "on"})
        rows = {(r.model, r.kind) for r in self.state.db.list_llm_usage(self.state.usage_day())}
        self.assertIn(("other-model", "dream"), rows)

    async def test_request_to_another_provider_defaults_to_its_model(self):
        self._add_provider(model="other-model")
        fake = FakeClient([_resp(content="好")])
        self.state.llm_api.pool("other").clients = [fake]
        await self.state.llm_api.complete("system", "prompt", provider="other")
        self.assertEqual(fake.completions.calls[0]["model"], "other-model")

    def test_dream_route_follows_the_provider(self):
        memory = config_loader.config_toml["memory"]
        self._add_provider(model="other-model")
        self.state.llm_api.main_model = "picked-model"  # /selectmodel
        self.assertEqual(self.state.dream_route(), ("fake", "picked-model"))  # no provider_dream: same as chat
        self.assertEqual(self.state.dream_route(model="m2"), ("fake", "m2"))
        memory["provider_dream"] = "fake"  # named explicitly, even if it is the chat provider: the config's model
        self.assertEqual(self.state.dream_route(), ("fake", "fake-model"))
        memory["provider_dream"] = "other"
        self.assertEqual(self.state.dream_route(), ("other", "other-model"))
        self.assertEqual(self.state.dream_route(model="m2"), ("other", "m2"))  # --model keeps the provider
        self.assertEqual(self.state.dream_route(provider="fake"), ("fake", "fake-model"))  # --provider
        memory["model_dream"] = "stale-model"  # leftover key from the old format
        self.assertEqual(self.state.dream_route(), ("other", "other-model"))

    async def test_dream_provider_without_model_fails_instead_of_using_chat(self):
        chat_fake = FakeClient([_resp(content="好")])
        self.state.llm_api.llm_apis = [chat_fake]
        await self.state.chat(self.persona, self.ming, "嗨")
        self._add_provider()
        for name in ("other", "typo"):
            config_loader.config_toml["memory"]["provider_dream"] = name
            result = await self.state._consolidate(
                self.persona, self.state.db.list_unconsolidated_interactions(self.persona.uid), [], kind="dream")
            self.assertFalse(result.ok)
            self.assertIn(f"[api_token.{name}] is missing or has no model", result.message)
        self.assertFalse((await self.state.dream(self.persona)).ok)
        self.assertEqual(len(chat_fake.completions.calls), 1)  # only the chat turn: no fallback
        self.assertEqual(self.state.db.count_unconsolidated_interactions(self.persona.uid), 1)

    async def test_backfill_uses_the_given_route(self):
        self._add_provider(model="other-model")
        self.state.db.save_chat_interaction(ChatInteraction(300, 5, self.persona.uid, user_prompt="舊", main_content="嗯"))
        fake = FakeClient([_resp(content='{"pages": [], "notes": []}')])
        self.state.llm_api.pool("other").clients = [fake]
        result = await self.state.backfill_batch(
            self.persona, self.state.db.list_unconsolidated_interactions(self.persona.uid), ("other", "m2"))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(fake.completions.calls[0]["model"], "m2")

    def test_chat_provider_without_model_is_rejected(self):
        del config_loader.config_toml["api_token"]["fake"]["model"]
        config_loader.config_toml["llm_model"]["model_main"] = "old-format-model"  # no fallback to old keys
        with self.assertRaisesRegex(RuntimeError, r"\[api_token\.fake\] has no model"):
            LLMAPI()

    def test_extra_body_comes_only_from_the_provider_section(self):
        config_loader.config_toml["llm_model"]["extra_body"] = {"reasoning_effort": "medium"}  # old shared section
        self.assertEqual(self.state.llm_api.extra_body_for(), {})
        config_loader.config_toml["api_token"]["fake"]["extra_body"] = {"usage": {"include": True}}
        self.assertEqual(self.state.llm_api.extra_body_for(), {"usage": {"include": True}})

    async def test_jev_model_comes_from_its_provider(self):
        self._add_provider("nojev")  # fake_config's provider_jev
        with self.assertRaisesRegex(RuntimeError, r"\[api_token\.nojev\] has no model"):
            JevAPI()
        config_loader.config_toml["api_token"]["nojev"]["model"] = "jev-test"
        jev = JevAPI()
        self.assertEqual(jev.jev_model, "jev-test")
        await jev.cleanup()

    def test_routing_status_reports_pending_changes_without_secrets(self):
        api = self.state.llm_api
        self.assertEqual(api.routing_status(), "chat: `fake-model` @ `fake`")
        self._add_provider(model="other-model")
        config_loader.config_toml["llm_model"]["provider_llm"] = "other"
        status = api.routing_status()
        self.assertIn("`fake-model` @ `fake`", status)  # still in use until a restart
        self.assertIn("`other-model` @ `other`", status)
        self.assertIn("restart", status)
        for secret in ("sk-test", "sk-o", "127.0.0.1"):
            self.assertNotIn(secret, status)

    def test_provider_without_url_is_rejected(self):
        from helper_func.llm_agent_API import _ProviderPool  # noqa: PLC0415

        config_loader.config_toml["api_token"]["nourl"] = {"keys": ["sk-x"]}
        try:
            with self.assertRaisesRegex(RuntimeError, "no url"):
                _ProviderPool("nourl")
        finally:
            config_loader.config_toml["api_token"].pop("nourl")

    def test_volatile_placeholder_detection(self):
        from helper_func.prompt_preset import volatile_placeholders  # noqa: PLC0415

        self.assertEqual(volatile_placeholders("現在{{time}}，你好{{user}}，今天{{date}} \\{{descr}}"), ["time", "user"])


class TestBackfill(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _install_moderation()
        self.state = ChatContextManager(db_path=":memory:")
        self.db = self.state.db
        self.persona = _persona(self.db)
        for i in range(5):  # history from before the memory hierarchy (as the v1 migration leaves it)
            self.db.save_chat_interaction(ChatInteraction(100 + i, 5, self.persona.uid, is_memorized=True,
                                                          user_prompt=f"舊話{i}", main_content="嗯",
                                                          user_display_name="石蓮"))

    def _legacy(self) -> list[int]:
        return [ci.msg_uid for ci in self.db.list_legacy_interactions(self.persona.uid)]

    async def test_backfill_consumes_history_and_is_resumable(self):
        self.assertEqual(self._legacy(), [100, 101, 102, 103, 104])
        self.assertEqual(self.db.legacy_interaction_stats()[0][:2], (self.persona.uid, 5))
        page = json.dumps({"ops": [{"subject": "user:5", "op": "set_title", "text": "# 石蓮：老朋友"}], "notes": []})
        self.state.llm_api.llm_apis = [FakeClient([_resp(content=page), _resp(content=page)])]
        first = await self.state.backfill_batch(self.persona, self.db.list_legacy_interactions(self.persona.uid, 3))
        self.assertTrue(first.ok, first.message)
        self.assertEqual(self._legacy(), [103, 104])  # resumable: done turns are no longer legacy
        await self.state.backfill_batch(self.persona, self.db.list_legacy_interactions(self.persona.uid, 3))
        self.assertEqual(self._legacy(), [])
        self.assertEqual(self.db.get_memory_page(self.persona.uid, user_subject(5)).version, 2)
        rows = {(r.kind, r.requests) for r in self.db.list_llm_usage(self.state.usage_day())}
        self.assertIn(("backfill", 2), rows)

    async def test_normal_dream_is_not_legacy(self):
        self.db.save_chat_interaction(ChatInteraction(200, 5, self.persona.uid, user_prompt="新", main_content="好"))
        self.state.llm_api.llm_apis = [FakeClient([_resp(content='{"pages": [], "notes": []}')])]
        await self.state.dream(self.persona)
        self.assertEqual(self.db.count_unconsolidated_interactions(self.persona.uid), 0)
        self.assertNotIn(200, self._legacy())  # dreamed turns get consolidated_at, so backfill skips them

    async def test_conflicting_page_write_is_rejected(self):
        self.db.commit_dream(self.persona.uid, [(user_subject(5), "# v1")], [], [])

        def bot_writes_meanwhile(_kwargs: dict[str, Any]) -> Any:  # another process rewrites the page while this pass waits on the LLM
            self.db.commit_dream(self.persona.uid, [(user_subject(5), "# written by the bot")], [], [])
            return _resp(content=json.dumps({"ops": [{"subject": "user:5", "op": "set_title", "text": "# backfill"}], "notes": []}))

        self.state.llm_api.llm_apis = [FakeClient([bot_writes_meanwhile])]
        result = await self.state.backfill_batch(self.persona, self.db.list_legacy_interactions(self.persona.uid, 2))
        self.assertTrue(result.conflict)
        self.assertEqual(self.db.get_memory_page(self.persona.uid, user_subject(5)).content, "# written by the bot")
        self.assertEqual(len(self._legacy()), 5)  # nothing from the conflicting batch was committed

# ---------------------------------------------------------------------- shared page tiers, markers, aliases

BIG = 123456789012345678  # Discord-sized ids must never reach the dream prompt
BIG2 = 223456789012345678


def _event(text: str, day: int, *uids: int) -> str:
    return mpf.with_marker(f"- {text}（2026-06-{day:02d}，對話，已確認）", uids)


class TestSharedPageFormat(unittest.TestCase):
    def test_markers_round_trip_and_strip(self):
        line = mpf.with_marker("- 一起打副本（2026-06-01，對話，已確認）", [1, 2, 1])
        self.assertTrue(line.endswith("〔u:1,2〕"))
        self.assertEqual(mpf.marker_uids(line), [1, 2])
        self.assertEqual(mpf.with_marker(line, [2, 1]), line)  # the same people are always stored the same way
        self.assertEqual(mpf.strip_markers(line), "- 一起打副本（2026-06-01，對話，已確認）")
        self.assertEqual(mpf.with_marker(line, []), "- 一起打副本（2026-06-01，對話，已確認）")
        self.assertEqual(mpf.entry_date("- 下週 2026-12-24 聚餐（2026-06-03，對話，已確認）〔u:1〕"), "2026-06-03")

    def test_cap_keeps_newest_per_person_and_never_touches_rules(self):
        events = [_event(f"A 的事件{d}", d, 1) for d in range(1, 8)]  # 7 events of person 1
        events.append(_event("A 和 B 的舊事件", 1, 1, 2))  # B has only this one: kept for B
        events += [_event(f"沒標記{d}", d) for d in range(1, 7)]  # 6 unmarked share one pool
        content = "\n".join(["# 群組共用", "", "## 群組規則與默契", "- 不准說髒話", "", "## 近期事件", *events])
        kept, removed = mpf.cap_shared_events(content, per_user=5)
        self.assertIn("- 不准說髒話", kept)
        self.assertIn("A 和 B 的舊事件", kept)
        self.assertEqual(sorted(mpf.strip_markers(r).split("（")[0] for r in removed),
                         ["- A 的事件1", "- A 的事件2", "- 沒標記1"])
        for line in kept.splitlines():  # kept lines are byte-for-byte
            self.assertIn(line, content.splitlines())
        self.assertEqual(mpf.cap_shared_events(kept, per_user=5), (kept, []))
        self.assertEqual(mpf.cap_shared_events(content, per_user=0), (content, []))

    def test_index_lists_people_first_and_shows_newest_events(self):
        shared = "\n".join(["# 群組共用", "## 近期事件", _event("最舊的事件", 1, 1), _event("最新的事件", 9, 1),
                            "## 群組規則與默契", "- 叫主人要加敬稱"])
        pages = [MemoryPage(1, 1, SHARED_SUBJECT, shared), MemoryPage(2, 1, user_subject(5), "# 石蓮：作者\n- x"),
                 MemoryPage(3, 1, "shared:archive", "# 封存\n- 不該出現的舊事件")]
        index = mpf.build_memory_index(pages, budget=1000, hint="…")
        self.assertTrue(index.startswith("我認識的人：\n- 石蓮：作者"))
        self.assertLess(index.index("叫主人要加敬稱"), index.index("最新的事件"))
        self.assertLess(index.index("最新的事件"), index.index("最舊的事件"))
        self.assertNotIn("〔", index)
        self.assertNotIn("不該出現", index)
        # a tiny budget never cuts the names: the shared part shrinks to the hint
        tiny = mpf.build_memory_index(pages, budget=10, hint="…")
        self.assertEqual(tiny, "我認識的人：\n- 石蓮：作者\n…")


class TestDreamAliases(unittest.TestCase):
    def setUp(self):
        self.aliases = dreaming.Aliases.build([BIG, BIG2])
        self.shared = "\n".join(["# 群組共用", "## 群組規則與默契", "- 規則一", "## 近期事件",
                                 _event("舊事件", 1, BIG)])

    def _ops(
        self,
        ops: list[dict[str, Any]],
        pages: dict[str, str | None] | None = None,
        default_who: Sequence[int] = (),
    ) -> dreaming.DreamPlan | None:
        return dreaming.parse_dream_ops_output(
            json.dumps({"ops": ops, "notes": []}, ensure_ascii=False),
            pages=pages or {"shared": self.shared, "user:P1": None},
            allowed_subjects={"shared", "user:P1"}, note_uids=set(), aliases=self.aliases, default_who=default_who)

    def test_prompt_shows_aliases_never_discord_ids(self):
        ci = ChatInteraction(1, BIG, 1, user_prompt="我們剛打完副本", main_content="辛苦了", user_display_name="石蓮")
        prompt = dreaming.build_dream_ops_prompt(
            persona_name="哈基亞", pages={"shared": ("共用", self.shared), "user:P1": ("石蓮", None)}, notes=[],
            turns=[ci], user_names={BIG: "石蓮", BIG2: "園崎信"}, aliases=self.aliases, page_chars=1500)
        self.assertNotIn(str(BIG), prompt)
        self.assertIn("- P1：石蓮", prompt)
        self.assertIn("石蓮（P1）：我們剛打完副本", prompt)
        self.assertIn("舊事件（2026-06-01，對話，已確認）〔P1〕", prompt)
        self.assertIn(f"### shared（共用，目前 {len(self.shared)} 字／建議上限 1500 字）", prompt)

    def test_ops_write_uid_markers_from_who_copy_default_and_old_entry(self):
        plan = self._ops([
            {"subject": "shared", "op": "add", "section": "近期事件", "text": "一起抽卡", "who": ["P1", "user:P2"]},
            {"subject": "shared", "op": "add", "section": "近期事件", "text": "沒寫 who"},
            {"subject": "shared", "op": "add", "section": "奇怪的分類", "text": "照抄標記〔P2〕"},
            {"subject": "shared", "op": "add", "section": "群組規則與默契", "text": "新規則"},
            {"subject": "shared", "op": "replace", "id": 2, "text": "舊事件改寫"},
            {"subject": "user:P1", "op": "add", "section": "基本與近況", "text": "使用者頁不留標記〔P1〕"},
        ], default_who=[BIG])
        self.assertIsNotNone(plan)
        pages = dict(plan.pages)
        shared = pages["shared"]
        self.assertIn(f"- 一起抽卡〔u:{BIG},{BIG2}〕", shared)
        self.assertIn(f"- 沒寫 who〔u:{BIG}〕", shared)
        self.assertIn(f"- 照抄標記〔u:{BIG2}〕", shared)
        self.assertIn("- 新規則\n## 近期事件", shared)  # rules have no marker, go to their own tier
        self.assertIn(f"- 舊事件改寫〔u:{BIG}〕", shared)  # replace keeps the old entry's people
        self.assertEqual(pages["user:P1"], "## 基本與近況\n- 使用者頁不留標記")

    def test_unknown_alias_fails_closed(self):
        self.assertIsNone(self._ops([{"subject": "shared", "op": "add", "text": "x", "who": ["P9"]}]))
        self.assertIsNone(self._ops([{"subject": "shared", "op": "add", "text": "x〔P9〕"}]))
        self.assertIsNone(self._ops([{"subject": "user:P9", "op": "add", "text": "x"}]))
        # the stored form of a shown subject is still accepted (older custom prompt templates)
        plan = self._ops([{"subject": f"user:{BIG}", "op": "set_title", "text": "# 石蓮：作者"}])
        self.assertEqual(plan.pages, [("user:P1", "# 石蓮：作者")])

    def test_rewrite_mode_resolves_markers(self):
        text = json.dumps({"pages": [
            {"subject": "shared", "content": "## 近期事件\n- 事件〔P1、P2〕"},
            {"subject": "user:P1", "content": "# 石蓮：作者\n- 條目〔P1〕"},
        ]}, ensure_ascii=False)
        plan = dreaming.parse_dream_output(text, {"shared", "user:P1"}, set(), aliases=self.aliases)
        self.assertEqual(dict(plan.pages), {"shared": f"## 近期事件\n- 事件〔u:{BIG},{BIG2}〕",
                                            "user:P1": "# 石蓮：作者\n- 條目"})
        bad = json.dumps({"pages": [{"subject": "shared", "content": "- 事件〔P7〕"}]})
        self.assertIsNone(dreaming.parse_dream_output(bad, {"shared"}, set(), aliases=self.aliases))


class TestSharedEventCapAndArchive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _install_moderation()
        self.state = ChatContextManager(db_path=":memory:")
        self.db = self.state.db
        self.persona = _persona(self.db)
        self.user = UserDict(uid=5, name="shilian", preferred_name="石蓮")
        events = [_event(f"第{d}次副本", d, 5) for d in range(1, 6)]
        self.db.commit_dream(self.persona.uid, [(SHARED_SUBJECT, "# 群組共用\n## 近期事件\n" + "\n".join(events))],
                             [], [])

    async def test_dream_caps_events_into_searchable_archive(self):
        self.state.llm_api.llm_apis = [FakeClient([_resp(content="好！")])]
        await self.state.chat(self.persona, self.user, "今天又打了第六次副本")
        dream_json = json.dumps({"ops": [{"subject": "shared", "op": "add", "section": "近期事件",
                                          "text": "第6次副本，石蓮拿到坐騎（2026-06-06，對話，已確認）"}],
                                 "notes": []}, ensure_ascii=False)
        dream_client = FakeClient([_resp(content=dream_json)])
        self.state.llm_api.llm_apis = [dream_client]
        result = await self.state.dream(self.persona)
        self.assertTrue(result.ok, result.message)
        self.assertIn("石蓮（P1）：今天又打了第六次副本", dream_client.completions.calls[0]["messages"][-1]["content"])
        self.assertIn("shared:archive（+1 件較早的事件）", result.pages_changed)

        shared = self.db.get_memory_page(self.persona.uid, SHARED_SUBJECT).content
        archive = self.db.get_memory_page(self.persona.uid, "shared:archive").content
        self.assertIn("第6次副本，石蓮拿到坐騎（2026-06-06，對話，已確認）〔u:5〕", shared)  # default who = speaker
        self.assertNotIn("第1次副本", shared)
        self.assertIn("第1次副本", archive)

        index = self.state.memory_index(self.persona)
        self.assertNotIn("第1次副本", index)
        self.assertNotIn("〔", index)
        hits = self.state.search_memory(self.persona, "第1次副本", top_k=5)
        archived = [h for h in hits if h.doc.label == "共用記憶（較早）"]
        self.assertEqual([h.doc.body for h in archived], ["第1次副本（2026-06-01，對話，已確認）"])
        self.assertNotIn("〔", ltm.format_hits(hits))


class TestMigrateSharedPage(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from scripts import migrate_shared_page  # ruff: ignore[import-outside-top-level]
        self.mig = migrate_shared_page
        self.state = ChatContextManager(db_path=":memory:")
        self.db = self.state.db
        self.persona = _persona(self.db)
        self.db.commit_dream(self.persona.uid, [(user_subject(5), "# 石蓮：作者"), (user_subject(6), "# 園崎信：設定師")],
                             [], [])
        legacy = ["# 群組共用：梗", "", "## 互動與約定", "- 叫石蓮要加「主人」（2026-06-01，對話，已確認）"]
        legacy += [f"- 石蓮和園崎信第{d}次聊設定（2026-06-{d:02d}，對話，已確認）" for d in range(2, 9)]
        legacy += ["", "## 興趣與娛樂", "沒有項目符號的一行"]
        self.db.commit_dream(self.persona.uid, [(SHARED_SUBJECT, "\n".join(legacy))], [], [])

    def _client(self, entries: list[dict[str, Any]]) -> None:
        self.state.llm_api.llm_apis = [FakeClient([_resp(content=json.dumps({"entries": entries}))])]

    async def test_dry_run_writes_nothing_and_apply_rebuilds_with_archive(self):
        events = [{"id": i, "tier": "event", "who": ["P1", "P2"]} for i in range(2, 9)]
        self._client([{"id": 1, "tier": "rules"}, *events, {"id": 9, "tier": "event", "who": []}])
        before = self.db.get_memory_page(self.persona.uid, SHARED_SUBJECT)
        self.assertEqual(await self.mig._migrate(self.state, self.persona.uid, self.state.dream_route(), apply=False), 0)
        self.assertEqual(self.db.get_memory_page(self.persona.uid, SHARED_SUBJECT).version, before.version)

        self._client([{"id": 1, "tier": "rules"}, *events, {"id": 9, "tier": "event", "who": []}])
        self.assertEqual(await self.mig._migrate(self.state, self.persona.uid, self.state.dream_route(), apply=True), 0)
        shared = self.db.get_memory_page(self.persona.uid, SHARED_SUBJECT).content
        archive = self.db.get_memory_page(self.persona.uid, "shared:archive").content
        self.assertTrue(shared.startswith("# 群組共用：梗\n\n## 群組規則與默契\n- 叫石蓮要加「主人」"))
        self.assertIn("- 沒有項目符號的一行", shared)  # unmarked event, own pool
        self.assertIn("石蓮和園崎信第8次聊設定（2026-06-08，對話，已確認）〔u:5,6〕", shared)
        self.assertIn("第2次聊設定", archive)  # 7 events of the same two people: the oldest 2 move out
        self.assertNotIn("第2次聊設定", shared)
        self.assertNotIn("## 互動與約定", shared)

    async def test_apply_reuses_the_dry_run_until_the_page_changes(self):
        entries = [{"id": 1, "tier": "rules"}, *({"id": i, "tier": "event", "who": ["P1"]} for i in range(2, 10))]
        route = self.state.dream_route()
        with tempfile.TemporaryDirectory() as tmp:
            cache = pathlib.Path(tmp) / "c.json"
            self._client(entries)
            self.assertEqual(await self.mig._migrate(self.state, self.persona.uid, route, apply=False, cache=cache), 0)
            self.assertTrue(cache.exists())
            self.state.llm_api.llm_apis = [FakeClient([])]  # any request would fail the apply
            self.assertEqual(await self.mig._migrate(self.state, self.persona.uid, route, apply=True, cache=cache), 0)
            self.assertFalse(cache.exists())  # removed after a successful apply
            self.assertIn("## 群組規則與默契", self.db.get_memory_page(self.persona.uid, SHARED_SUBJECT).content)

            # a dry run of an older version of the page is never applied
            page = self.db.get_memory_page(self.persona.uid, SHARED_SUBJECT)
            self.mig.save_cached(cache, page.version - 1, page.content, [("rules", [])], "m")
            self.assertIsNone(self.mig.load_cached(cache, page.version, page.content, 1))

    async def test_incomplete_or_unknown_alias_writes_nothing(self):
        for entries in ([{"id": 1, "tier": "rules"}],  # 8 entries unclassified
                        [{"id": i, "tier": "event", "who": ["P9"]} for i in range(1, 10)]):
            self._client(entries)
            self.assertEqual(await self.mig._migrate(self.state, self.persona.uid, self.state.dream_route(), apply=True), 2)
        self.assertIsNone(self.db.get_memory_page(self.persona.uid, "shared:archive"))


class TestSqliteSanity(unittest.TestCase):
    def test_note_status_check_constraint(self):
        db = PersonaDatabase(":memory:")
        with self.assertRaises(sqlite3.IntegrityError):
            db._conn.execute(
                "INSERT INTO memory_notes (persona_uid, content, status, created_at) VALUES (1, 'x', 'bogus', 'now')"
            )
        self.assertIsInstance(MemoryNote(1, 1, None, "x").status, str)


if __name__ == "__main__":
    unittest.main()
