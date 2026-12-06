"""Build labeled dedupe pairs by construction: an LLM rewrites real memory entries in known ways.

    uv run python -m scripts.build_dedupe_set --from-db --limit 40          # seeds: page entries + pending notes
    uv run python -m scripts.build_dedupe_set --seeds seeds.tsv             # seeds: "subject<TAB>existing" lines
    uv run python -m scripts.eval_dedupe --cases output/dedupe_sets/<file>.jsonl

Each seed gets one variant per kind, and the kind fixes the label: a paraphrase or a subset is a duplicate, a
negation / plan done / changed value / cancellation is an update, an added detail is new information. No one has
to label these pairs, but the generating model can still get a variant wrong, so spot-check a sample
(`--print`) before trusting a result built on them.

* Uses the dream provider ([memory] provider_dream, else the chat provider), or --provider / --model.
  Requests are counted in llm_usage as kind "eval" (see /usage); one request per --batch seeds.
* --from-db reads the database read-only. The output may contain real memory text: it goes to the gitignored
  output/dedupe_sets/.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sqlite3
import sys
import zlib
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from config_loader import cfg
from helper_func.long_term_memory import normalize, split_page_entries
from persona_db.DedupeLogRepository import LABEL_DUPLICATE, LABEL_NEW_INFO, LABEL_UPDATE
from persona_db.PersonaDatabase import DB_DEFAULT_PATH

if TYPE_CHECKING:
    from collections.abc import Sequence

OUTPUT_DIR = Path("output/dedupe_sets")

# kind -> (label, instruction for the generating model)
KINDS: dict[str, tuple[str, str]] = {
    "paraphrase": (LABEL_DUPLICATE, "同一件事換句話說，資訊完全相同，不增不減"),
    "subset": (LABEL_DUPLICATE, "只保留原本的一部分資訊，不加任何新東西"),
    "negation": (LABEL_UPDATE, "否定或推翻原本的內容（例如不喜歡了、其實不是）"),
    "plan_done": (LABEL_UPDATE, "原本的計畫或進行中的事已經完成或有了結果；若原本不是計畫，改寫成狀態結束"),
    "value_change": (LABEL_UPDATE, "同一件事的數值、地點、對象或時間改變了"),
    "cancel": (LABEL_UPDATE, "原本的計畫、約定或狀態取消或中止了"),
    "added_detail": (LABEL_NEW_INFO, "原本的內容都還成立，再多加一個原本沒有的具體細節"),
}

SYSTEM = """你在幫忙建立「記憶去重」的測試資料。每一條既有記憶是關於某個人的事實。
請為每一條既有記憶，依照指定的類型各寫一則「新筆記」，語氣像聊天機器人隨手記下的一句話，以那個人的名字開頭。

類型：
{kinds}

規則：
- 每一則只能符合它的類型，不要混合（例如 paraphrase 不能多出任何新資訊）。
- 不要照抄既有記憶的括號標籤（日期、來源、已確認）。
- 只輸出一個 JSON 陣列，每個元素是 {{"seed": 編號, "kind": "類型", "note": "新筆記"}}，不要輸出其他文字。"""


def kinds_block(kinds: Sequence[str]) -> str:
    return "\n".join(f"- {k}：{KINDS[k][1]}" for k in kinds)


def build_prompt(seeds: Sequence[tuple[str, str]]) -> str:
    lines = [f"[{n}] 關於{subject}：{existing}" for n, (subject, existing) in enumerate(seeds, 1)]
    return "既有記憶：\n" + "\n".join(lines)


def parse_variants(text: str, seeds: Sequence[tuple[str, str]], kinds: Sequence[str], *,
                   source: str = "construct") -> list[dict]:
    """Turn the model's JSON into labeled pairs; anything malformed, unknown or identical to its seed is dropped."""
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        items = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return []
    rows, seen = [], set()
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        n, kind, note = item.get("seed"), item.get("kind"), str(item.get("note", "")).strip()
        if not isinstance(n, int) or not 1 <= n <= len(seeds) or kind not in kinds or not note or (n, kind) in seen:
            continue
        subject, existing = seeds[n - 1]
        if normalize(note).strip() == normalize(existing).strip():
            continue
        seen.add((n, kind))
        group = f"{source}:{zlib.crc32(f'{subject}|{existing}'.encode()):08x}"
        rows.append({"id": f"{group}-{kind}", "group": group, "kind": kind, "label": KINDS[kind][0],
                     "subject": subject, "existing": existing, "note": note})
    return rows


def seeds_from_file(path: Path) -> list[tuple[str, str]]:
    seeds = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if "\t" in line:
            subject, existing = line.split("\t", 1)
            if subject.strip() and existing.strip():
                seeds.append((subject.strip(), existing.strip()))
    return seeds


def seeds_from_db(db_path: str, *, persona: int | None = None) -> list[tuple[str, str]]:
    """Page entries of user pages and pending notes, with the person's display name (read-only)."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        names = _user_names(conn)
        where, params = "", []
        if persona is not None:
            where, params = " AND persona_uid = ?", [persona]
        seeds = []
        for subject_key, content in conn.execute(
            f"SELECT subject_key, content FROM memory_pages WHERE subject_key LIKE 'user:%'{where}", params
        ):
            uid = int(subject_key.split(":", 1)[1])
            seeds += [(names.get(uid) or f"user{uid}", entry) for entry in split_page_entries(content)]
        for user_uid, content in conn.execute(
            f"SELECT user_uid, content FROM memory_notes WHERE status = 'pending' AND user_uid IS NOT NULL{where}",
            params,
        ):
            seeds.append((names.get(user_uid) or f"user{user_uid}", content))
    finally:
        conn.close()
    return seeds


def _user_names(conn: sqlite3.Connection) -> dict[int, str]:
    """What a persona calls each person: the /setname name, else the latest Discord display name."""
    names: dict[int, str] = dict(conn.execute(  # later rows win: the latest display name
        "SELECT user_uid, user_display_name FROM chat_interactions WHERE user_display_name IS NOT NULL "
        "AND user_display_name != '' ORDER BY msg_uid"
    ).fetchall())
    names.update(conn.execute(
        "SELECT user_uid, preferred_name FROM discord_users WHERE preferred_name IS NOT NULL AND preferred_name != ''"
    ).fetchall())
    return names


async def _run(args: argparse.Namespace) -> int:
    seeds = seeds_from_file(Path(args.seeds)) if args.seeds else seeds_from_db(args.db, persona=args.persona)
    random.Random(args.seed).shuffle(seeds)
    seeds = seeds[: args.limit] if args.limit else seeds
    if not seeds:
        print("No seeds (pass --seeds FILE or --from-db with pages / pending notes in the database).")
        return 1
    kinds = args.kinds.split(",") if args.kinds else list(KINDS)
    unknown = [k for k in kinds if k not in KINDS]
    if unknown:
        sys.exit(f"unknown kinds {unknown}; choose from {list(KINDS)}")

    from helper_func.chat_context_manager import ChatContextManager  # ruff: ignore[import-outside-top-level]  (reads the config)

    state = ChatContextManager(db_path=args.usage_db)
    provider, model = state.dream_route(args.provider, args.model)
    if not model:
        await state.cleanup()
        sys.exit(f"[api_token.{provider}] is missing or has no model (add one there or pass --model)")
    batches = [seeds[i : i + args.batch] for i in range(0, len(seeds), args.batch)]
    print(f"{len(seeds)} seeds × {len(kinds)} kinds in {len(batches)} requests to {model} @ {provider}")
    out = Path(args.out) if args.out else OUTPUT_DIR / f"{datetime.now().astimezone():%Y%m%d-%H%M%S}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    system = SYSTEM.format(kinds=kinds_block(kinds))
    total = 0
    try:
        with out.open("a", encoding="utf-8") as f:
            for n, batch in enumerate(batches, 1):
                response = await state.llm_api.complete(system, build_prompt(batch), model=model, provider=provider,
                                                        max_tokens=args.max_tokens, kind="eval")
                rows = parse_variants(response.response_text, batch, kinds) if response._code == 200 else []
                f.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
                total += len(rows)
                print(f"  request {n}/{len(batches)}: {len(rows)}/{len(batch) * len(kinds)} pairs"
                      + ("" if response._code == 200 else f" (failed: {response.response_text[:200]})"))
                if args.print:
                    for r in rows:
                        print(f"    {r['label']:<9} {r['kind']:<12} {r['existing']}  →  {r['note']}")
    finally:
        await state.cleanup()
    print(f"{total} labeled pairs in {out}. {state.usage_brief(model)}")
    return 0 if total else 2


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--from-db", action="store_true", help="seeds from the database's pages and pending notes")
    src.add_argument("--seeds", help='file of "subject<TAB>existing memory" lines')
    parser.add_argument("--db", default=cfg("database", "path", DB_DEFAULT_PATH), help="database for --from-db")
    parser.add_argument("--usage-db", default=cfg("database", "path", DB_DEFAULT_PATH),
                        help="database that counts the requests (llm_usage)")
    parser.add_argument("--persona", type=int, help="only this persona's pages and notes")
    parser.add_argument("--limit", type=int, default=40, help="seeds to use (0 = all)")
    parser.add_argument("--seed", type=int, default=0, help="shuffle seed for picking the seeds")
    parser.add_argument("--kinds", help=f"comma-separated subset of {','.join(KINDS)}")
    parser.add_argument("--batch", type=int, default=10, help="seeds per request")
    parser.add_argument("--max-tokens", type=int, default=4000)
    parser.add_argument("--provider", help="use another [api_token.<name>] (and its model)")
    parser.add_argument("--model", help="use another model on the provider")
    parser.add_argument("--print", action="store_true", help="print every generated pair (to spot-check)")
    parser.add_argument("--out", help="output JSONL (default output/dedupe_sets/<time>.jsonl)")
    sys.exit(asyncio.run(_run(parser.parse_args())))


if __name__ == "__main__":
    main()
