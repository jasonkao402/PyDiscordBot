"""Move existing shared memory pages to the two-tier layout (群組規則與默契 + 近期事件).

Before the tiers, dreaming filed group jokes and one-off incidents under the five user-page sections, so the shared
page only grew. This tool asks the dream model once per persona to sort every existing shared entry into the rules
tier or the events tier and to name the people each event involves (as local aliases, never Discord ids). Code
then rebuilds the page with the entry text unchanged, keeps the newest [memory] shared_events_per_user events per
person, and moves the rest to the searchable shared:archive page.

    uv run python -m scripts.migrate_shared_page                    # list shared pages, no LLM calls
    uv run python -m scripts.migrate_shared_page --persona 21       # 1 request, print the result, write nothing
    uv run python -m scripts.migrate_shared_page --persona 21 --apply   # reuses that dry run's result, no request

* Fail-closed: every entry must be classified exactly once with known aliases, or nothing is written.
* The write is version-checked, so it is safe next to a running bot (a conflict means: rerun).
* Uses the dream provider ([memory] provider_dream) unless --provider / --model say otherwise.
* The dry run's classification is cached in output/migrate_shared_page/ (gitignored). --apply reuses it only while
  the shared page is unchanged (same version and content), otherwise it asks again; --fresh always asks again.
  The cache is removed after a successful --apply.
* Back up the database before --apply.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from config_loader import cfg
from helper_func.chat_context_manager import ChatContextManager
from helper_func.dreaming import Aliases, extract_json_object, pop_alias_markers, render_template
from helper_func.long_term_memory import BULLET_RE
from helper_func.memory_page_format import (
    SHARED_RULES_SOFT_LIMIT,
    SHARED_SECTIONS,
    append_to_archive,
    cap_shared_events,
    page_marker_uids,
    strip_markers,
    with_marker,
)
from persona_db.DatabaseModels import SHARED_ARCHIVE_SUBJECT, SHARED_SUBJECT
from persona_db.PersonaDatabase import DB_DEFAULT_PATH, PageConflictError

if TYPE_CHECKING:
    from collections.abc import Mapping

CACHE_DIR = Path("output/migrate_shared_page")

MIGRATE_SYSTEM = """你是「{persona}」的記憶整理者。共用記憶頁要改成兩個分類，請把每一條現有條目分類：
- rules：{persona} 被要求遵守的規則、群組裡反覆出現的梗、大家共同的約定（長期有效）。
- event：一次性的群組事件（某天發生的某件事）。
event 要用 who 列出參與的人的代號（對照表在「人物代號」，只用表裡的代號；看不出是誰就給空陣列）。
每一條都必須分類，而且只分類一次；不要改寫條目內容。
只輸出 JSON：{"entries": [{"id": 1, "tier": "rules"}, {"id": 2, "tier": "event", "who": ["P1", "P2"]}]}"""


def shared_entries(content: str) -> tuple[str | None, list[str]]:
    """(title line or None, every entry line as a bullet). Section headers are dropped (they are rebuilt);
    a plain paragraph line becomes a bullet so nothing is lost."""
    title = None
    entries = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("## "):
            continue
        if stripped.startswith("# ") and title is None and not entries:
            title = stripped
            continue
        entries.append(stripped if BULLET_RE.match(stripped) else f"- {stripped}")
    return title, entries


def build_prompt(entries: list[str], aliases: Aliases, names: Mapping[int, str]) -> str:
    legend = [f"- {alias}：{names.get(uid, f'User{uid % 10000}')}" for uid, alias in aliases.by_uid.items()]
    numbered = [f"[{i}] {aliases.show_markers(BULLET_RE.sub('', e))}" for i, e in enumerate(entries, start=1)]
    return "\n".join(["## 人物代號", *(legend or ["（無）"]), "", "## 共用記憶頁的條目", *numbered])


def parse_classification(text: str, entries: list[str], aliases: Aliases) -> list[tuple[str, list[int]]] | None:
    """[(tier, uids)] per entry in order, or None when the output is unusable (missing/duplicate/unknown id,
    unknown tier, unknown alias)."""
    data = extract_json_object(text)
    items = data.get("entries") if data else None
    if not isinstance(items, list):
        return None
    result: dict[int, tuple[str, list[int]]] = {}
    for item in items:
        if not isinstance(item, dict):
            return None
        try:
            eid = int(item.get("id"))  # pyright: ignore[reportArgumentType]
        except (TypeError, ValueError):
            return None
        tier = str(item.get("tier", "")).strip().lower()
        if eid in result or not 1 <= eid <= len(entries) or tier not in {"rules", "event"}:
            return None
        who = item.get("who") or []
        if isinstance(who, str):
            who = [who]
        if not isinstance(who, list):
            return None
        uids = [aliases.resolve(token) for token in who]
        if any(uid is None for uid in uids):
            return None
        result[eid] = (tier, [uid for uid in uids if uid is not None])
    if len(result) != len(entries):
        return None
    return [result[i] for i in range(1, len(entries) + 1)]


def rebuild(title: str | None, entries: list[str], tiers: list[tuple[str, list[int]]], aliases: Aliases) -> str:
    """The two-tier page; entry text unchanged, events marked with their people (old markers kept when the
    model named nobody)."""
    rules, events = [], []
    for entry, (tier, uids) in zip(entries, tiers, strict=True):
        body, _ = pop_alias_markers(entry, aliases)  # an alias marker never belongs in stored text
        if tier == "rules":
            rules.append(strip_markers(body))
        else:
            events.append(with_marker(body, uids or page_marker_uids(entry)))
    out = [title or "# 群組共用：大家的規則、默契與近期事件"]
    for name, lines in zip(SHARED_SECTIONS, (rules, events), strict=True):
        if lines:
            out += ["", f"## {name}", *lines]
    return "\n".join(out)


def cache_path(db_path: str, persona_uid: int) -> Path:
    return CACHE_DIR / f"{Path(db_path).stem}_persona{persona_uid}.json"


def _fingerprint(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def load_cached(path: Path, version: int, content: str, n_entries: int) -> tuple[list[tuple[str, list[int]]], str] | None:
    """(tiers, model) from a dry run of exactly this page version and content, else None."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["page_version"] != version or data["content_sha256"] != _fingerprint(content):
            return None
        tiers = [(str(tier), [int(u) for u in uids]) for tier, uids in data["tiers"]]
        if len(tiers) != n_entries:
            return None
        return tiers, str(data.get("model", "?"))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_cached(path: Path, version: int, content: str, tiers: list[tuple[str, list[int]]], model: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"page_version": version, "content_sha256": _fingerprint(content), "model": model,
               "tiers": [[tier, uids] for tier, uids in tiers]}
    path.write_text(json.dumps(payload), encoding="utf-8")


async def _classify(
    state: ChatContextManager, persona_name: str, entries: list[str], aliases: Aliases, route: tuple[str, str],
) -> list[tuple[str, list[int]]] | None:
    names = {uid: state.user_name(uid) for uid in aliases.by_uid}
    provider, model = route
    response = await state.llm_api.complete(
        render_template(MIGRATE_SYSTEM, persona=persona_name), build_prompt(entries, aliases, names),
        model=model, provider=provider, max_tokens=int(cfg("memory", "dream_max_tokens", 16000)), kind="migrate",
    )
    if response._code != 200:
        print(f"request failed: {response.response_text[:300]}")
        return None
    tiers = parse_classification(response.response_text, entries, aliases)
    if tiers is None:
        print(f"unusable output, nothing written:\n{response.response_text[:2000]}")
    return tiers


async def _migrate(
    state: ChatContextManager, persona_uid: int, route: tuple[str, str], *, apply: bool, cache: Path | None = None,
    fresh: bool = False,
) -> int:
    persona = state.db.get_persona_no_check(persona_uid)
    page = state.db.get_memory_page(persona_uid, SHARED_SUBJECT)
    if persona is None or page is None:
        print(f"#{persona_uid}: no such persona or no shared page")
        return 1
    title, entries = shared_entries(page.content)
    if not entries:
        print(f"#{persona_uid}: the shared page has no entries")
        return 0
    people = [p.user_uid for p in state.db.list_memory_pages(persona_uid) if p.user_uid is not None]
    aliases = Aliases.build([*people, *page_marker_uids(page.content)])
    cached = None
    if cache is not None and not fresh:
        cached = await asyncio.to_thread(load_cached, cache, page.version, page.content, len(entries))
    if cached is not None:
        tiers, cached_model = cached
        print(f"#{persona_uid}: using the cached dry-run classification ({cached_model}, page v{page.version})")
    else:
        tiers = await _classify(state, persona.persona_name, entries, aliases, route)
        if tiers is None:
            print(f"#{persona_uid}: nothing written")
            return 2
        if cache is not None and not apply:
            await asyncio.to_thread(save_cached, cache, page.version, page.content, tiers, route[1])
    rebuilt = rebuild(title, entries, tiers, aliases)
    kept, removed = cap_shared_events(rebuilt, int(cfg("memory", "shared_events_per_user", 5)))

    rules = sum(1 for tier, _ in tiers if tier == "rules")
    print(f"#{persona_uid} {persona.persona_name}: {len(entries)} entries → {rules} rules"
          f"{f' (over the soft limit of {SHARED_RULES_SOFT_LIMIT})' if rules > SHARED_RULES_SOFT_LIMIT else ''}, "
          f"{len(entries) - rules} events, {len(removed)} archived")
    print("---- new shared page ----")
    print(strip_markers(kept))
    print("---- moved to shared:archive (still searchable) ----")
    print(strip_markers("\n".join(removed)) or "（none）")
    if not apply:
        print("(dry run: nothing written; add --apply to write)")
        return 0

    archive = state.db.get_memory_page(persona_uid, SHARED_ARCHIVE_SUBJECT)
    writes = [(SHARED_SUBJECT, kept)]
    versions = {SHARED_SUBJECT: page.version}
    if removed:
        writes.append((SHARED_ARCHIVE_SUBJECT, append_to_archive(archive.content if archive else None, removed)))
        versions[SHARED_ARCHIVE_SUBJECT] = archive.version if archive else 0
    try:
        state.db.commit_dream(persona_uid, writes, [], [], expected_versions=versions)
    except PageConflictError as e:
        print(f"#{persona_uid}: the page changed meanwhile ({e}); nothing written, rerun.")
        return 2
    if cache is not None:
        await asyncio.to_thread(cache.unlink, missing_ok=True)
    print(f"#{persona_uid}: written (previous version kept in the page history).")
    return 0


async def _run(args: argparse.Namespace) -> int:
    state = ChatContextManager(db_path=args.db)
    try:
        if not args.persona:
            for persona in state.db.list_all_personas():
                page = state.db.get_memory_page(persona.uid, SHARED_SUBJECT)
                if page:
                    _, entries = shared_entries(page.content)
                    headers = {line.strip()[3:].strip() for line in page.content.splitlines()
                               if line.strip().startswith("## ")}
                    migrated = bool(headers) and headers <= set(SHARED_SECTIONS)
                    print(f"#{persona.uid} {persona.persona_name}: {len(entries)} entries, {len(page.content)} chars"
                          f"{' (already two-tier)' if migrated else ''}")
            print("(add --persona ID to classify one page; 1 dream request each)")
            return 0
        provider, model = state.dream_route(args.provider, args.model)
        if not model:
            print(f"[api_token.{provider}] is missing or has no model (add one there or pass --model)")
            return 2
        print(f"Dream model: {model} @ {provider}")
        code = 0
        for uid in args.persona:
            code = max(code, await _migrate(state, uid, (provider, model), apply=args.apply,
                                            cache=cache_path(args.db, uid), fresh=args.fresh))
        return code
    finally:
        await state.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--persona", type=int, action="append", help="persona id (repeatable)")
    parser.add_argument("--apply", action="store_true", help="write the result (default: print only)")
    parser.add_argument("--fresh", action="store_true", help="ignore a cached dry run and ask the model again")
    parser.add_argument("--db", default=cfg("database", "path", DB_DEFAULT_PATH))
    parser.add_argument("--provider", help="use another [api_token.<name>] (and its model) for this run")
    parser.add_argument("--model", help="use another model on the dream provider for this run")
    sys.exit(asyncio.run(_run(parser.parse_args())))


if __name__ == "__main__":
    main()
