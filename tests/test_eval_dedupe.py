"""Tests for scripts/eval_dedupe.py: the threshold evaluation of `remember` dedupe. Offline: a scripted fake Jev.
    python -m unittest tests.test_eval_dedupe
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from tests import fake_config

fake_config.install()

from persona_db.DedupeLogRepository import LABELS  # ruff: ignore[module-import-not-at-top-of-file]
from persona_db.PersonaDatabase import PersonaDatabase  # ruff: ignore[module-import-not-at-top-of-file]
from scripts import build_dedupe_set as bd  # ruff: ignore[module-import-not-at-top-of-file]
from scripts import eval_dedupe as ev  # ruff: ignore[module-import-not-at-top-of-file]


def _pair(pid: str, label: str, new: float | None, change: float | None, coverage: float = 1.0,
          group: str = "g") -> ev.Pair:
    p = ev.Pair(id=pid, group=group, kind="k", label=label, subject="石蓮", existing="e", note=f"n{pid}")
    p.coverage = coverage
    p.runs = [None if new is None else {"has_new_info": new, "status_change": change}]
    return p


class _FakeJev:
    def __init__(self, scores: dict[str, dict[str, float]]):
        self.scores = scores
        self.calls = 0

    async def check_note_duplicate(self, _existing: str, note: str, _subject: str) -> dict[str, float] | None:
        self.calls += 1
        return self.scores.get(note)


LIMITS = ev.Limits(coverage=0.7, max_new=0.30, max_change=0.11)


class TestDecisionsAndStats(unittest.TestCase):
    def test_blocked_follows_the_live_rule(self):
        self.assertTrue(ev.blocked(_pair("a", "duplicate", 0.1, 0.05), LIMITS))
        self.assertFalse(ev.blocked(_pair("b", "update", 0.1, 0.5), LIMITS))  # status change keeps it
        self.assertFalse(ev.blocked(_pair("c", "new_info", 0.5, 0.05), LIMITS))  # new info keeps it
        low = _pair("d", "duplicate", 0.1, 0.05, coverage=0.5)
        self.assertFalse(ev.blocked(low, LIMITS))  # never reaches Jev
        self.assertTrue(ev.blocked(low, LIMITS, jev_only=True))
        self.assertFalse(ev.blocked(_pair("e", "duplicate", None, None), LIMITS))  # Jev failed: fail open
        exact = _pair("f", "duplicate", None, None, coverage=0.0)
        exact.exact = True
        self.assertTrue(ev.blocked(exact, LIMITS))

    def test_confusion_counts_false_blocks_as_the_error_that_matters(self):
        pairs = [_pair("d1", "duplicate", 0.1, 0.05), _pair("d2", "duplicate", 0.4, 0.05),
                 _pair("u1", "update", 0.2, 0.08), _pair("n1", "new_info", 0.9, 0.1)]
        c = ev.confusion(pairs, LIMITS)
        self.assertEqual((c["duplicates_blocked"], c["duplicates"], c["false_blocks"], c["keepers"]), (1, 2, 1, 2))
        self.assertEqual((c["false_block_ids"], c["missed_duplicate_ids"]), (["u1"], ["d2"]))

    def test_wilson_upper_bound(self):
        self.assertAlmostEqual(ev.wilson_upper(0, 45), 0.0787, places=3)  # 0 errors is not a 0% rate
        self.assertAlmostEqual(ev.wilson_upper(0, 100), 0.037, places=3)
        self.assertEqual(ev.wilson_upper(0, 0), 1.0)
        self.assertGreater(ev.wilson_upper(1, 45), ev.wilson_upper(0, 45))

    def test_sweep_never_trades_a_false_block_for_a_duplicate(self):
        pairs = [_pair("d1", "duplicate", 0.10, 0.05), _pair("d2", "duplicate", 0.33, 0.05),
                 _pair("d3", "duplicate", 0.10, 0.15), _pair("u1", "update", 0.20, 0.14)]
        [best] = ev.sweep(pairs, [0.7], top=1)
        self.assertEqual((best["duplicates_blocked"], best["false_blocks"]), (2, 0))
        self.assertLessEqual(best["max_change"], 0.14)  # d3 (0.15) is never worth blocking u1 (0.14)
        [loose] = ev.sweep(pairs, [0.7], allowed_false_blocks=1, top=1)
        self.assertEqual(loose["duplicates_blocked"], 3)

    def test_slack_only_counts_keepers_that_reach_jev(self):
        pairs = [_pair("u1", "update", 0.1, 0.05, coverage=0.2), _pair("u2", "update", 0.5, 0.5)]
        self.assertAlmostEqual(ev.slack(pairs, LIMITS), 0.39)
        self.assertEqual(ev.slack(pairs[:1], LIMITS), float("inf"))

    def test_margins_and_holdout_split(self):
        pairs = [_pair("d1", "duplicate", 0.1, 0.05, group="a"), _pair("u1", "update", 0.8, 0.2, group="b"),
                 _pair("n1", "new_info", 0.6, 0.1, group="c")]
        m = ev.margins(pairs)
        self.assertEqual(m["status_change"]["gap"], 0.15)
        self.assertEqual(m["has_new_info"]["gap"], 0.5)
        a, b = ev.split_groups(pairs)
        self.assertEqual(sorted(p.id for p in a + b), ["d1", "n1", "u1"])
        self.assertFalse({p.group for p in a} & {p.group for p in b})


class TestInputsAndScoring(unittest.TestCase):
    def test_the_synthetic_set_is_well_formed(self):
        pairs = ev.load_cases(ev.DEFAULT_CASES)
        self.assertGreaterEqual(len(pairs), 60)
        self.assertEqual({p.label for p in pairs}, set(LABELS))
        self.assertEqual(len({p.id for p in pairs}), len(pairs))
        self.assertTrue(all(p.subject and p.existing and p.note for p in pairs))

    def test_bad_labels_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.jsonl"
            path.write_text(json.dumps({"existing": "a", "note": "b", "label": "same"}) + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                ev.load_cases(path)

    def test_score_pairs_fills_stage1_and_repeats(self):
        pairs = [ev.Pair("1", "g", "k", "duplicate", "石蓮", "石蓮養了一隻叫麻糬的貓", "石蓮養了一隻叫麻糬的貓"),
                 ev.Pair("2", "g", "k", "update", "石蓮", "石蓮養了一隻叫麻糬的貓", "石蓮又養了第二隻貓")]
        jev = _FakeJev({"石蓮又養了第二隻貓": {"has_new_info": 0.9, "status_change": 0.1}})
        asyncio.run(ev.score_pairs(pairs, jev, repeats=2, concurrency=2))
        self.assertEqual(jev.calls, 4)
        self.assertTrue(pairs[0].exact)
        self.assertLess(pairs[1].coverage, 0.7)
        self.assertIsNone(pairs[0].scores)  # every run failed (no script): not scored
        self.assertEqual(pairs[1].scores, {"has_new_info": 0.9, "status_change": 0.1})
        report = ev.evaluate(pairs, LIMITS, holdout=True)
        self.assertEqual(report["pipeline"]["duplicates_blocked"], 1)  # exact match needs no Jev
        self.assertEqual(report["jev_failed_pairs"], 0)

    def test_load_log_reads_labeled_rows_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "log.db")
            db = PersonaDatabase(path)
            pid = db.create_persona("小橘", "", 1, True)
            a = db.record_dedupe(pid, 5, "石蓮", "石蓮搬去美國了", "石蓮的記憶頁", "準備搬去美國", "jev",
                                 blocked=False, coverage=1.0, has_new_info=0.05, status_change=0.12)
            db.record_dedupe(pid, 5, "石蓮", "石蓮喜歡貓", "自我介紹", "喜歡貓", "jev", blocked=True)
            db.set_dedupe_label(a, "update")
            db._conn.close()
            before = Path(path).stat().st_mtime_ns
            [pair] = ev.load_log(path)
            self.assertEqual(Path(path).stat().st_mtime_ns, before)
        self.assertEqual((pair.id, pair.group, pair.label, pair.subject, pair.persona),
                         (f"log:{a}", "user:5", "update", "石蓮", "小橘"))
        self.assertEqual((pair.existing, pair.note), ("準備搬去美國", "石蓮搬去美國了"))


class TestBuildDedupeSet(unittest.TestCase):
    SEEDS = (("石蓮", "基本與近況 / 準備搬去美國（2026-03-02，對話，已確認）"), ("小明", "對芒果過敏"))

    def test_labels_come_from_the_kind(self):
        text = "好的：\n" + json.dumps([
            {"seed": 1, "kind": "paraphrase", "note": "石蓮打算搬到美國"},
            {"seed": 1, "kind": "plan_done", "note": "石蓮搬到美國了"},
            {"seed": 2, "kind": "added_detail", "note": "小明吃芒果會起疹子"},
        ], ensure_ascii=False) + "\n以上。"
        rows = bd.parse_variants(text, self.SEEDS, list(bd.KINDS))
        self.assertEqual([(r["kind"], r["label"], r["subject"]) for r in rows],
                         [("paraphrase", "duplicate", "石蓮"), ("plan_done", "update", "石蓮"),
                          ("added_detail", "new_info", "小明")])
        self.assertEqual(rows[0]["existing"], self.SEEDS[0][1])
        self.assertEqual(rows[0]["group"], rows[1]["group"])  # one seed = one group (not independent)
        self.assertNotEqual(rows[0]["group"], rows[2]["group"])

    def test_malformed_unknown_and_copied_variants_are_dropped(self):
        text = json.dumps([
            {"seed": 3, "kind": "paraphrase", "note": "no such seed"},
            {"seed": 1, "kind": "rhyme", "note": "unknown kind"},
            {"seed": 2, "kind": "paraphrase", "note": "對芒果過敏"},  # identical to its seed
            {"seed": 2, "kind": "negation", "note": ""},
            {"seed": "1", "kind": "negation", "note": "seed is not an int"},
            {"seed": 2, "kind": "negation", "note": "小明其實不會芒果過敏"},
            {"seed": 2, "kind": "negation", "note": "repeated kind for the same seed"},
        ], ensure_ascii=False)
        rows = bd.parse_variants(text, self.SEEDS, list(bd.KINDS))
        self.assertEqual([r["note"] for r in rows], ["小明其實不會芒果過敏"])
        self.assertEqual(bd.parse_variants("not json", self.SEEDS, list(bd.KINDS)), [])
        self.assertEqual(bd.parse_variants("[{]", self.SEEDS, list(bd.KINDS)), [])

    def test_generated_pairs_load_into_the_evaluation(self):
        rows = bd.parse_variants(json.dumps([{"seed": 1, "kind": "cancel", "note": "石蓮不搬了"}]), self.SEEDS,
                                 ["cancel"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "set.jsonl"
            path.write_text(json.dumps(rows[0], ensure_ascii=False) + "\n", encoding="utf-8")
            [pair] = ev.load_cases(path)
        self.assertEqual((pair.label, pair.kind, pair.subject), ("update", "cancel", "石蓮"))

    def test_seeds_from_db_use_user_pages_pending_notes_and_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "seeds.db")
            db = PersonaDatabase(path)
            pid = db.create_persona("小橘", "", 1, True)
            db.commit_dream(pid, [("user:5", "# 石蓮\n## 基本與近況\n- 準備搬去美國"), ("shared", "# 共用\n- 店休週一")],
                            [], [])
            db.create_discord_user(5)
            db.update_discord_user(5, preferred_name="石蓮")  # the /setname name wins
            for msg_uid, name in ((1, "ahua_old"), (2, "阿華")):  # else the latest display name
                db._conn.execute("INSERT INTO chat_interactions (msg_uid, user_uid, persona_uid, created_at, "
                                 "user_display_name) VALUES (?, 6, ?, '2026-12-01', ?)", (msg_uid, pid, name))
            db.create_memory_note(pid, 6, "阿華的柯基叫豆豆")
            db.create_memory_note(pid, 7, "沒有名字的人")
            db._conn.close()
            seeds = bd.seeds_from_db(path)
            self.assertEqual(bd.seeds_from_db(path, persona=pid + 1), [])
        self.assertEqual(sorted(seeds), sorted([("石蓮", "基本與近況 / 準備搬去美國"), ("阿華", "阿華的柯基叫豆豆"),
                                                ("user7", "沒有名字的人")]))  # the shared page is about no one

    def test_prompt_numbers_the_seeds(self):
        prompt = bd.build_prompt(self.SEEDS)
        self.assertIn("[1] 關於石蓮：基本與近況 / 準備搬去美國", prompt)
        self.assertIn("[2] 關於小明：對芒果過敏", prompt)
        self.assertIn("- negation：", bd.SYSTEM.format(kinds=bd.kinds_block(["negation"])))


if __name__ == "__main__":
    unittest.main()
