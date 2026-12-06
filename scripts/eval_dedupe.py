"""Measure the `remember` dedupe thresholds on labeled (existing memory, candidate note) pairs.

    uv run python -m scripts.eval_dedupe                                   # the synthetic set (scripts/data/)
    uv run python -m scripts.eval_dedupe --cases more.jsonl --repeats 3    # other labeled pairs (same JSONL fields)
    uv run python -m scripts.eval_dedupe --from-log                        # labeled rows of dedupe_log (real notes)
    uv run python -m scripts.eval_dedupe --jev-url http://host.docker.internal:8017   # Jev seen from the container

A pair is blocked like ChatContextManager.already_known blocks it: identical text, or word coverage >= the overlap
threshold AND Jev says duplicate (jev_says_duplicate). Only `duplicate` pairs should be blocked; blocking a
`new_info` or `update` pair loses a fact, so that is the error that matters most. Jev scores every pair (also those
under the overlap threshold) `--repeats` times, so the report also shows Jev alone and how noisy its scores are.

The printed summary holds only counts and scores, never note text (safe to paste). `--show-errors` prints the text
of wrongly decided pairs, for looking at locally. Results (per-pair scores, no text unless `--save-texts`) are
saved to output/dedupe_eval/.

JSONL fields: id, group (pairs in one group are not independent: same person or topic), kind (paraphrase,
negation, …), label (duplicate | new_info | update), subject (the speaker's name), existing, note.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import sqlite3
import statistics
import sys
import zlib
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import config_loader
from config_loader import cfg
from helper_func.long_term_memory import jev_says_duplicate, normalize, note_coverage
from persona_db.DedupeLogRepository import LABEL_DUPLICATE, LABELS
from persona_db.PersonaDatabase import DB_DEFAULT_PATH

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

DEFAULT_CASES = Path(__file__).resolve().parent / "data" / "dedupe_cases.jsonl"
OUTPUT_DIR = Path("output/dedupe_eval")
PERSONA_NAME = "小橘"  # names never count as content; the synthetic set's persona
NEW_GRID = [round(0.05 * i, 2) for i in range(1, 17)]  # 0.05 .. 0.80
CHANGE_GRID = [round(0.01 * i, 2) for i in range(1, 41)]  # 0.01 .. 0.40
COVERAGE_GRID = [round(0.1 * i, 1) for i in range(3, 10)]  # 0.3 .. 0.9


@dataclass
class Pair:
    id: str
    group: str
    kind: str
    label: str
    subject: str
    existing: str
    note: str
    persona: str = PERSONA_NAME
    # filled by scoring
    coverage: float = 0.0
    exact: bool = False
    runs: list[dict[str, float] | None] = field(default_factory=list)

    @property
    def is_duplicate(self) -> bool:
        return self.label == LABEL_DUPLICATE

    @property
    def scores(self) -> dict[str, float] | None:
        """Mean Jev scores over the successful runs; None if every run failed."""
        ok = [r for r in self.runs if r is not None]
        if not ok:
            return None
        return {k: statistics.fmean(r[k] for r in ok) for k in ("has_new_info", "status_change")}

    def spread(self, key: str) -> float:
        ok = [r[key] for r in self.runs if r is not None]
        return statistics.pstdev(ok) if len(ok) > 1 else 0.0


@dataclass(frozen=True)
class Limits:
    coverage: float
    max_new: float
    max_change: float


# ---------------------------------------------------------------------------------------------- decisions & stats


def blocked(pair: Pair, limits: Limits, *, jev_only: bool = False) -> bool:
    """The live decision for one pair (jev_only: ignore the overlap stage, to judge Jev by itself)."""
    if pair.exact and not jev_only:
        return True
    if not jev_only and pair.coverage < limits.coverage:
        return False
    return jev_says_duplicate(pair.scores, limits.max_new, limits.max_change)


def wilson_upper(errors: int, n: int, z: float = 1.96) -> float:
    """95% upper bound of an error rate seen as errors/n (0 errors in n gives about 3.8/n, not 0)."""
    if n == 0:
        return 1.0
    p = errors / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return min(1.0, (centre + margin) / (1 + z * z / n))


def confusion(pairs: Sequence[Pair], limits: Limits, *, jev_only: bool = False) -> dict[str, Any]:
    dups = [p for p in pairs if p.is_duplicate]
    keeps = [p for p in pairs if not p.is_duplicate]
    caught = sum(blocked(p, limits, jev_only=jev_only) for p in dups)
    false_blocks = [p for p in keeps if blocked(p, limits, jev_only=jev_only)]
    return {
        "duplicates": len(dups),
        "duplicates_blocked": caught,
        "duplicate_catch_rate": caught / len(dups) if dups else None,
        "keepers": len(keeps),
        "false_blocks": len(false_blocks),
        "false_block_rate": len(false_blocks) / len(keeps) if keeps else None,
        "false_block_rate_95_upper": wilson_upper(len(false_blocks), len(keeps)),
        "false_block_ids": [p.id for p in false_blocks],
        "missed_duplicate_ids": [p.id for p in dups if not blocked(p, limits, jev_only=jev_only)],
    }


def slack(pairs: Sequence[Pair], limits: Limits) -> float:
    """How far the closest keeper that reaches Jev (overlap >= the threshold) is from being blocked
    (larger = safer; negative = blocked; inf = no keeper reaches Jev, so the sweep is barely constrained)."""
    gaps = [max(s["has_new_info"] - limits.max_new, s["status_change"] - limits.max_change)
            for p in pairs
            if not p.is_duplicate and not p.exact and p.coverage >= limits.coverage and (s := p.scores) is not None]
    return min(gaps, default=math.inf)


def sweep(pairs: Sequence[Pair], coverages: Sequence[float], allowed_false_blocks: int = 0,
          top: int = 5) -> list[dict[str, Any]]:
    """Grid over (coverage, max_new, max_change): the settings that block the most duplicates while wrongly
    blocking at most `allowed_false_blocks` keepers; among equals the safest (largest slack), then the highest
    overlap threshold (fewer pairs depend on Jev)."""
    rows = []
    for coverage in coverages:
        for max_new in NEW_GRID:
            for max_change in CHANGE_GRID:
                limits = Limits(coverage, max_new, max_change)
                c = confusion(pairs, limits)
                if c["false_blocks"] <= allowed_false_blocks:
                    rows.append({"coverage": coverage, "max_new": max_new, "max_change": max_change,
                                 "duplicates_blocked": c["duplicates_blocked"], "false_blocks": c["false_blocks"],
                                 "slack": round(slack(pairs, limits), 3)})
    rows.sort(key=lambda r: (-r["duplicates_blocked"], r["false_blocks"], -r["slack"], -r["coverage"]))
    return rows[:top]


def best_per_coverage(pairs: Sequence[Pair], allowed_false_blocks: int = 0) -> list[dict[str, Any]]:
    """For each overlap threshold, the most duplicates any (max_new, max_change) can block without exceeding the
    allowed false blocks: shows what lowering the overlap threshold would buy, and what it would cost."""
    out = []
    for coverage in COVERAGE_GRID:
        best = sweep(pairs, [coverage], allowed_false_blocks, top=1)
        reaching = sum(1 for p in pairs if not p.is_duplicate and not p.exact and p.coverage >= coverage)
        out.append({"coverage": coverage, "keepers_reaching_jev": reaching, **(best[0] if best else {})})
    return out


def _dist(values: Iterable[float]) -> dict[str, float] | None:
    v = sorted(values)
    if not v:
        return None
    return {"n": len(v), "min": round(v[0], 3), "median": round(statistics.median(v), 3), "max": round(v[-1], 3)}


def score_table(pairs: Sequence[Pair]) -> dict[str, dict[str, Any]]:
    """Jev score distribution per label."""
    out = {}
    for label in LABELS:
        scored = [s for p in pairs if p.label == label and (s := p.scores) is not None]
        out[label] = {k: _dist(s[k] for s in scored) for k in ("has_new_info", "status_change")}
    return out


def margins(pairs: Sequence[Pair]) -> dict[str, Any]:
    """Per axis: the highest duplicate score vs the lowest score of the keepers that axis is meant to catch.
    A positive gap means a threshold between them separates the two perfectly on that axis."""
    def axis(key: str, other: str) -> dict[str, Any]:
        dup = [s[key] for p in pairs if p.is_duplicate and (s := p.scores) is not None]
        oth = [s[key] for p in pairs if p.label == other and (s := p.scores) is not None]
        if not dup or not oth:
            return {}
        return {"duplicate_max": round(max(dup), 3), f"{other}_min": round(min(oth), 3),
                "gap": round(min(oth) - max(dup), 3)}
    return {"has_new_info": axis("has_new_info", "new_info"), "status_change": axis("status_change", "update")}


def per_kind(pairs: Sequence[Pair], limits: Limits) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for p in pairs:
        row = out.setdefault(f"{p.label}/{p.kind}", {"n": 0, "blocked": 0})
        row["n"] += 1
        row["blocked"] += blocked(p, limits)
    return dict(sorted(out.items()))


def split_groups(pairs: Sequence[Pair]) -> tuple[list[Pair], list[Pair]]:
    """Two halves by group (stable across runs), so a person's or topic's pairs never sit on both sides."""
    a = [p for p in pairs if zlib.crc32(p.group.encode()) % 2 == 0]
    b = [p for p in pairs if zlib.crc32(p.group.encode()) % 2 == 1]
    return a, b


def evaluate(pairs: Sequence[Pair], limits: Limits, *, allowed_false_blocks: int = 0,
             holdout: bool = False) -> dict[str, Any]:
    scored = [p for p in pairs if p.scores is not None or p.exact]
    report: dict[str, Any] = {
        "pairs": len(pairs),
        "jev_failed_pairs": sum(1 for p in pairs if p.scores is None and not p.exact),
        "labels": {label: sum(1 for p in pairs if p.label == label) for label in LABELS},
        "limits": asdict(limits),
        "pipeline": confusion(scored, limits),
        "jev_alone": confusion([p for p in scored if p.scores is not None], limits, jev_only=True),
        "stage1": {
            "duplicates_under_overlap": sum(1 for p in pairs if p.is_duplicate and not p.exact
                                            and p.coverage < limits.coverage),
            "keepers_sent_to_jev": sum(1 for p in pairs if not p.is_duplicate and p.coverage >= limits.coverage),
        },
        "scores": score_table(scored),
        "margins": margins(scored),
        "jitter": {k: {"mean": round(statistics.fmean(p.spread(k) for p in scored), 4) if scored else None,
                       "max": round(max((p.spread(k) for p in scored), default=0.0), 4)}
                   for k in ("has_new_info", "status_change")},
        "per_kind": per_kind(scored, limits),
        "sweep": sweep(scored, [limits.coverage], allowed_false_blocks),
        "sweep_coverage": best_per_coverage(scored, allowed_false_blocks),
    }
    if holdout:
        a, b = split_groups(scored)
        report["holdout"] = []
        for tune, test in ((a, b), (b, a)):
            best = sweep(tune, [limits.coverage], allowed_false_blocks, top=1)
            if not best or not test:
                continue
            chosen = Limits(limits.coverage, best[0]["max_new"], best[0]["max_change"])
            report["holdout"].append({"tuned_on": len(tune), "tested_on": len(test), "chosen": asdict(chosen),
                                      "test": confusion(test, chosen)})
    return report


# ---------------------------------------------------------------------------------------------- input


def load_cases(path: Path) -> list[Pair]:
    pairs = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("label") not in LABELS:
            msg = f"{path}:{n}: label must be one of {LABELS}, got {row.get('label')!r}"
            raise ValueError(msg)
        pairs.append(Pair(id=str(row.get("id", f"{path.stem}-{n}")), group=str(row.get("group", row.get("id", n))),
                          kind=str(row.get("kind", "")), label=row["label"], subject=str(row.get("subject", "")),
                          existing=str(row["existing"]), note=str(row["note"]),
                          persona=str(row.get("persona", PERSONA_NAME))))
    return pairs


def load_log(db_path: str) -> list[Pair]:
    """Labeled rows of dedupe_log, read-only (the database file is never written)."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            """
            SELECT d.log_uid, d.user_uid, d.subject, d.note, d.source_text, d.stage, d.label, p.persona_name
            FROM dedupe_log d LEFT JOIN personas p ON p.uid = d.persona_uid
            WHERE d.label IS NOT NULL ORDER BY d.log_uid
            """
        ).fetchall()
    finally:
        conn.close()
    return [Pair(id=f"log:{uid}", group=f"user:{user}", kind=stage, label=label, subject=subject or "",
                 existing=source, note=note, persona=persona or "") for uid, user, subject, note, source, stage, label,
            persona in rows]


# ---------------------------------------------------------------------------------------------- Jev


def make_jev(url: str | None, model: str | None) -> Any:
    """JevAPI from the config, with --jev-url / --jev-model overriding its provider section."""
    if url or model:
        llm = config_loader.config_toml.setdefault("llm_model", {})
        provider = llm.setdefault("provider_jev", "jev_local")
        section = config_loader.config_toml.setdefault("api_token", {}).setdefault(provider, {})
        if url:
            section["url"] = url
            section["compression"] = False  # a local Jev server answers 415 to compressed bodies
        if model:
            section["model"] = model
        section.setdefault("keys", ["local"])  # the local server only needs a non-empty key
    from helper_func.jev_API import JevAPI  # ruff: ignore[import-outside-top-level]  (reads the config at import time)

    return JevAPI()


async def score_pairs(pairs: Sequence[Pair], jev: Any, *, repeats: int, concurrency: int) -> None:
    """Fill coverage / exact (stage 1, as live) and `repeats` Jev runs for every pair."""
    for p in pairs:
        p.exact = bool(normalize(p.note).strip()) and normalize(p.note).strip() == normalize(p.existing).strip()
        p.coverage = note_coverage(p.note, p.existing, (p.subject, p.persona), check_change_markers=False)
        p.runs = []
    gate = asyncio.Semaphore(concurrency)
    done = 0

    async def one(p: Pair) -> None:
        nonlocal done
        async with gate:
            p.runs.append(await jev.check_note_duplicate(p.existing, p.note, p.subject))
        done += 1
        if done % 20 == 0 or done == len(pairs) * repeats:
            print(f"  Jev {done}/{len(pairs) * repeats}", file=sys.stderr)

    await asyncio.gather(*(one(p) for p in pairs for _ in range(repeats)))


# ---------------------------------------------------------------------------------------------- output


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{100 * x:.1f}%"


def print_report(r: dict[str, Any]) -> None:
    lim = r["limits"]
    print(f"\npairs {r['pairs']} {r['labels']}  (Jev failed on {r['jev_failed_pairs']})")
    print(f"limits: coverage >= {lim['coverage']}, block if has_new_info < {lim['max_new']} "
          f"and status_change < {lim['max_change']}")
    for name in ("pipeline", "jev_alone"):
        c = r[name]
        print(f"[{name}] duplicates blocked {c['duplicates_blocked']}/{c['duplicates']} "
              f"({_pct(c['duplicate_catch_rate'])}) · false blocks {c['false_blocks']}/{c['keepers']} "
              f"({_pct(c['false_block_rate'])}, 95% upper {_pct(c['false_block_rate_95_upper'])})")
        if c["false_block_ids"]:
            print(f"    false blocks: {', '.join(c['false_block_ids'])}")
    s1 = r["stage1"]
    print(f"[stage 1] duplicates under the overlap threshold (never reach Jev): {s1['duplicates_under_overlap']} · "
          f"keepers sent to Jev: {s1['keepers_sent_to_jev']}")
    print("[scores] label: has_new_info min/median/max | status_change min/median/max")
    for label, axes in r["scores"].items():
        cells = [f"{d['min']:.2f}/{d['median']:.2f}/{d['max']:.2f}" if d else "-" for d in axes.values()]
        print(f"    {label:<9} {cells[0]:<17} | {cells[1]}")
    for axis, m in r["margins"].items():
        if m:
            other = next(k for k in m if k.endswith("_min"))
            print(f"[margin] {axis}: duplicate max {m['duplicate_max']} vs {other} {m[other]} → gap {m['gap']:+}")
    j = r["jitter"]
    print(f"[jitter] std across repeats: has_new_info mean {j['has_new_info']['mean']} max {j['has_new_info']['max']}"
          f" · status_change mean {j['status_change']['mean']} max {j['status_change']['max']}")
    print("[per kind] blocked/n: " + ", ".join(f"{k} {v['blocked']}/{v['n']}" for k, v in r["per_kind"].items()))
    print(f"[sweep] best (max_new, max_change) at coverage {lim['coverage']} with the allowed false blocks:")
    for row in r["sweep"]:
        print(f"    {row['max_new']:.2f}, {row['max_change']:.2f}: duplicates {row['duplicates_blocked']} · "
              f"false blocks {row['false_blocks']} · slack {row['slack']}")
    print("[sweep coverage] per overlap threshold: keepers reaching Jev · best duplicates blocked at (max_new, max_change)")
    for row in r["sweep_coverage"]:
        best = (f"{row['duplicates_blocked']} at ({row['max_new']:.2f}, {row['max_change']:.2f}), slack {row['slack']}"
                if "duplicates_blocked" in row else "no setting within the allowed false blocks")
        print(f"    {row['coverage']:.1f}: {row['keepers_reaching_jev']:>3} · {best}")
    for h in r.get("holdout", []):
        t, ch = h["test"], h["chosen"]
        print(f"[holdout] tuned on {h['tuned_on']} → ({ch['max_new']}, {ch['max_change']}) on {h['tested_on']} unseen: "
              f"duplicates {t['duplicates_blocked']}/{t['duplicates']} · false blocks {t['false_blocks']}/{t['keepers']}")


def show_errors(pairs: Sequence[Pair], report: dict[str, Any]) -> None:
    by_id = {p.id: p for p in pairs}
    for title, ids in (("FALSE BLOCK", report["pipeline"]["false_block_ids"]),
                       ("MISSED DUPLICATE", report["pipeline"]["missed_duplicate_ids"])):
        for pid in ids:
            p = by_id[pid]
            print(f"\n{title} {p.id} ({p.label}/{p.kind}) coverage {p.coverage:.2f} scores {p.scores}\n"
                  f"  existing: {p.existing}\n  note:     {p.note}")


def save(pairs: Sequence[Pair], report: dict[str, Any], path: Path, *, texts: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for p in pairs:
        row = {"id": p.id, "group": p.group, "kind": p.kind, "label": p.label, "coverage": round(p.coverage, 3),
               "exact": p.exact, "runs": p.runs, "scores": p.scores}
        if texts:
            row |= {"subject": p.subject, "existing": p.existing, "note": p.note}
        rows.append(row)
    path.write_text(json.dumps({"report": report, "pairs": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nsaved {path}")


async def _run(args: argparse.Namespace) -> int:
    pairs: list[Pair] = []
    for path in args.cases or ([] if args.from_log else [DEFAULT_CASES]):
        pairs += load_cases(Path(path))
    if args.from_log:
        pairs += load_log(args.db)
    if not pairs:
        print("No labeled pairs to evaluate.")
        return 1
    limits = Limits(args.coverage, args.max_new, args.max_change)
    jev = make_jev(args.jev_url, args.jev_model)
    try:
        await score_pairs(pairs, jev, repeats=args.repeats, concurrency=args.concurrency)
    finally:
        await jev.cleanup()
    report = evaluate(pairs, limits, allowed_false_blocks=args.allowed_false_blocks, holdout=args.holdout)
    print_report(report)
    if args.show_errors:
        show_errors(pairs, report)
    out = Path(args.out) if args.out else OUTPUT_DIR / f"{datetime.now().astimezone():%Y%m%d-%H%M%S}.json"
    save(pairs, report, out, texts=args.save_texts)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", action="append", help="labeled JSONL (repeatable; default: the synthetic set)")
    parser.add_argument("--from-log", action="store_true", help="add the labeled rows of dedupe_log")
    parser.add_argument("--db", default=cfg("database", "path", DB_DEFAULT_PATH), help="database for --from-log")
    parser.add_argument("--repeats", type=int, default=1,
                        help="Jev runs per pair; >1 shows score noise (jev-latest was deterministic: std 0)")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--coverage", type=float, default=float(cfg("memory", "note_dedupe_threshold", 0.7)))
    parser.add_argument("--max-new", type=float, default=float(cfg("memory", "jev_dedupe_max_new", 0.30)))
    parser.add_argument("--max-change", type=float, default=float(cfg("memory", "jev_dedupe_max_change", 0.11)))
    parser.add_argument("--allowed-false-blocks", type=int, default=0, help="for the sweep")
    parser.add_argument("--holdout", action="store_true", help="tune on half the groups, test on the other half")
    parser.add_argument("--jev-url", help="override the Jev provider's url")
    parser.add_argument("--jev-model", help="override the Jev provider's model")
    parser.add_argument("--show-errors", action="store_true", help="print the text of wrongly decided pairs")
    parser.add_argument("--save-texts", action="store_true", help="also save pair texts in the result file")
    parser.add_argument("--out", help="result file (default output/dedupe_eval/<time>.json)")
    sys.exit(asyncio.run(_run(parser.parse_args())))


if __name__ == "__main__":
    main()
