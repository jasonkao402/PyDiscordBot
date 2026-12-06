"""Build memory pages from chat history that existed before the memory hierarchy.

The v1 migration marked all old transcripts as consolidated without dreaming them (only the old /memo
summaries were carried over, as notes). This tool replays that history through the normal dreaming pass,
oldest first, batch by batch, so every persona gets pages built from what was actually said.

    uv run python -m scripts.backfill_memory_pages                # plan + estimate for all personas, no LLM calls
    uv run python -m scripts.backfill_memory_pages --persona 21   # one persona (asks before starting)
    uv run python -m scripts.backfill_memory_pages --all --yes --max-batches 20

* Resumable: each batch marks its turns (consolidated_at), so a rerun continues where it stopped.
* Quota-aware: stops before exceeding [usage.daily_limits] for the dream model.
* Safe next to a running bot: page writes are version-checked; a conflicting batch is retried once.
* Uses the dream provider ([memory] provider_dream, else the chat provider) and its [api_token.<name>] model.
  --provider picks another provider (its model comes with it); --model picks another model on the provider.
* Pending notes are left to normal dreaming. Back up the database first.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
import unicodedata

from config_loader import cfg
from helper_func.chat_context_manager import ChatContextManager
from persona_db.PersonaDatabase import DB_DEFAULT_PATH

# rough budget per batch on top of the transcript text: system prompt + output spec + current pages
_OVERHEAD_CHARS = 1500

def _char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1


def _fit_col(text: str, col_width: int, max_width: int | None = None) -> str:
    limit = col_width if max_width is None else max_width
    out: list[str] = []
    w = 0
    for ch in text:
        cw = _char_width(ch)
        if w + cw > limit:
            break
        out.append(ch)
        w += cw
    return "".join(out) + " " * (col_width - w)

def _plan(state: ChatContextManager, persona_ids: set[int] | None, batch: int) -> list[dict]:
    rows = []
    for persona_uid, turns, chars, first, last in state.db.legacy_interaction_stats():
        if persona_ids and persona_uid not in persona_ids:
            continue
        persona = state.db.get_persona_no_check(persona_uid)
        if persona is None:
            continue
        batches = -(-turns // batch)
        page_chars = int(cfg("memory", "page_chars", 1500))
        rows.append({
            "persona": persona, "turns": turns, "batches": batches, "first": (first or "")[:10], "last": (last or "")[:10],
            # transcript text once + pages/overhead per batch; output ≈ rewritten pages (+ reasoning)
            "in_chars": chars + batches * (_OVERHEAD_CHARS + 2 * page_chars),
            "out_chars": batches * 2 * page_chars,
        })
    return rows


def _print_plan(rows: list[dict], model: str, provider: str) -> None:
    print(f"Dream model: {model} @ {provider}")
    print(f"{'persona':<28}{'turns':>7}{'batches':>9}  {'history':<23}{'≈in chars':>11}{'≈out chars':>11}")
    for r in rows:
        name = _fit_col(f"#{r['persona'].uid} {r['persona'].persona_name}", col_width=28, max_width=26)
        print(f"{name}{r['turns']:>7}{r['batches']:>9}  {r['first']} → {r['last']:<10}{r['in_chars']:>11,}{r['out_chars']:>11,}")
    total = sum(r["batches"] for r in rows)
    print(f"Total: {sum(r['turns'] for r in rows)} turns, {total} requests "
          f"(≈{sum(r['in_chars'] for r in rows):,} input / {sum(r['out_chars'] for r in rows):,} output chars; "
          "CJK is roughly 0.6–1 token per char)")


def _quota_left(state: ChatContextManager, model: str) -> int | None:
    limit = (cfg("usage", "daily_limits", {}) or {}).get(model)
    if not limit:
        return None
    return limit - state.db.llm_requests_for(state.usage_day(), model)


async def _run(args: argparse.Namespace) -> int:
    state = ChatContextManager(db_path=args.db)
    provider, model = state.dream_route(args.provider, args.model)
    if not model:
        await state.cleanup()
        sys.exit(f"[api_token.{provider}] is missing or has no model (add one there or pass --model)")

    if not (args.persona or args.all):
        args.dry_run = True  # no scope given: only show the plan
    rows = _plan(state, set(args.persona) if args.persona else None, args.batch)
    if not rows:
        print("Nothing to backfill: every transcript has already been dreamed.")
        await state.cleanup()
        return 0
    _print_plan(rows, model, provider)
    if args.dry_run:
        print("(dry run: add --persona ID or --all to start)")
        await state.cleanup()
        return 0
    answer = "y" if args.yes else await asyncio.to_thread(input, f"\nBack up {args.db} first. Start? [y/N] ")
    if answer.strip().lower() != "y":
        await state.cleanup()
        return 1

    done = 0
    for row in rows:
        persona = row["persona"]
        for n in range(1, row["batches"] + 1):
            if args.max_batches and done >= args.max_batches:
                print(f"Stopped after --max-batches {args.max_batches}; rerun to continue.")
                await state.cleanup()
                return 0
            left = _quota_left(state, model)
            if left is not None and left <= 0:
                print(f"Daily request limit for {model} reached; rerun tomorrow to continue.")
                await state.cleanup()
                return 0
            turns = state.db.list_legacy_interactions(persona.uid, limit=args.batch)
            if not turns:
                break
            started = time.time()
            result = await state.backfill_batch(persona, turns, (provider, model))
            if result.conflict:  # the bot dreamed this persona meanwhile: reread pages and retry once
                turns = state.db.list_legacy_interactions(persona.uid, limit=args.batch)
                result = await state.backfill_batch(persona, turns, (provider, model))
            usage = result.token_usage
            span = f"{turns[0].created_at[:10]} → {turns[-1].created_at[:10]}"
            print(f"[#{persona.uid} {persona.persona_name}] batch {n}/{row['batches']} · {len(turns)} turns ({span}) · "
                  f"{'ok' if result.ok else 'FAILED'} · pages {len(result.pages_changed)} · {time.time() - started:.1f}s · "
                  f"tokens in {int(usage.get('prompt_tokens', 0)):,} / out {int(usage.get('completion_tokens', 0)):,}")
            done += 1
            if not result.ok:
                print(f"  {result.message}\nStopping; nothing from this batch was written. Rerun to retry.")
                await state.cleanup()
                return 2
    print(f"Done: {done} batches. {state.usage_brief(model)}")
    await state.cleanup()
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--persona", type=int, action="append", help="persona id (repeatable)")
    scope.add_argument("--all", action="store_true", help="every persona with un-dreamed history")
    parser.add_argument("--dry-run", action="store_true", help="show the plan and estimate only")
    parser.add_argument("--db", default=cfg("database", "path", DB_DEFAULT_PATH))
    parser.add_argument("--batch", type=int, default=int(cfg("memory", "dream_batch_turns", 40)), help="turns per request")
    parser.add_argument("--max-batches", type=int, default=0, help="stop after this many requests (0 = no limit)")
    parser.add_argument("--provider", help="use another [api_token.<name>] (and its model) for this run")
    parser.add_argument("--model", help="use another model on the dream provider for this run")
    parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    sys.exit(asyncio.run(_run(parser.parse_args())))


if __name__ == "__main__":
    main()
