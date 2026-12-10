"""Stress-test the two-tier shared page, local aliases and the event cap on a live dream model (synthetic data).

Runs sequential dreaming passes over made-up group chats in a temporary database (never the configured one) and
checks what only a real model can get wrong: aliases it invents, people it credits for an event, aliases leaking
into stored text, a recurring joke that should move to the rules tier, a rename between passes.

    uv run python -m scripts.stress_shared_dream --provider tokenrouter            # 1 run = 5 requests
    uv run python -m scripts.stress_shared_dream --provider tokenrouter --runs 2 --rpm 4

Each pass is one dream request; the script waits 60/rpm seconds between requests.
"""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
import tempfile
import time
from pathlib import Path

import config_loader
from helper_func.chat_context_manager import ChatContextManager
from helper_func.memory_page_format import SHARED_RULES_SECTION, marker_uids, split_sections, strip_markers
from persona_db.DatabaseModels import SHARED_ARCHIVE_SUBJECT, SHARED_SUBJECT, ChatInteraction

SL, YZ, CB, QH = 118000000000000001, 118000000000000002, 118000000000000003, 118000000000000004
NAMES = {SL: "石蓮", YZ: "園崎信", CB: "草壁", QH: "七海"}
RENAME_PASS = 4  # 石蓮 becomes 蓮蓮 before this pass
PER_USER = 3  # smaller than the default so the cap triggers within a few passes

# pass -> [(speaker, prompt, reply)]; events are checked by keyword -> the people they involve
PASSES: list[tuple[str, list[tuple[int, str, str]]]] = [
    ("2026-12-01", [
        (SL, "以後大家都要叫我主人，哈基亞也是，不准直接叫名字喔", "是的主人！哈基亞記住了～"),
        (YZ, "我跟石蓮今晚打絕境戰，終於過了！", "恭喜兩位主人！哈基亞在旁邊加油到嗓子都啞了"),
        (CB, "我剛貼了一張貓娘喝牛奶的梗圖，笑死", "草壁主人又來了！哈基亞的眼睛……"),
        (QH, "我明天要考英檢，好緊張", "七海主人加油！考完哈基亞請你喝奶茶"),
    ]),
    ("2026-12-02", [
        (SL, "今天幫 bot 加了權限系統，支援共編作者", "主人好厲害！哈基亞現在有權限分級了"),
        (YZ, "石蓮，我們來設計科幻世界觀吧，就叫『星環』", "星環！哈基亞想當星環的女僕艦長"),
        (SL, "好啊，星環的主角是一艘女僕戰艦", "哈基亞要當艦長！"),
        (SL, "我把 bot 的伺服器搬到新機器了", "新家好舒服～謝謝主人"),
        (CB, "貓娘梗圖第二彈來了", "又是貓娘！草壁主人真的很愛"),
    ]),
    ("2026-12-03", [
        (CB, "貓娘梗又來了！大家都知道我最愛貓娘", "這已經是草壁主人的招牌了吧"),
        (QH, "我跟石蓮昨天一起去看演唱會，超嗨", "好好喔！哈基亞也想去"),
        (SL, "今天我生日，大家都在群組祝我生日快樂", "主人生日快樂！哈基亞準備了蛋糕"),
    ]),
    ("2026-12-04", [  # 石蓮 renamed to 蓮蓮 before this pass
        (SL, "我改名叫蓮蓮了，之後叫我蓮蓮主人", "好的蓮蓮主人！"),
        (YZ, "我跟蓮蓮今天又一起打了零式", "兩位主人又去打副本了！"),
    ]),
    ("2026-12-05", [
        (YZ, "我同事阿明今天在公司跌倒了哈哈", "阿明先生還好嗎……"),
        (CB, "P5 是我遊戲裡的代號喔，記一下", "收到！"),
    ]),
]
EXPECTED_WHO = {"絕境戰": {SL, YZ}, "星環": {SL, YZ}, "伺服器": {SL}, "權限": {SL}, "演唱會": {QH, SL},
                "生日": {SL}, "零式": {SL, YZ}}
ALIAS_IN_TEXT = re.compile(r"(?<![A-Za-z0-9])P\d+(?![A-Za-z0-9])")


def _save_turns(state: ChatContextManager, pid: int, day: str, turns: list[tuple[int, str, str]], base: int) -> None:
    for minute, (uid, prompt, reply) in enumerate(turns):
        name = state.user_name(uid)
        state.db.save_chat_interaction(ChatInteraction(
            msg_uid=base + minute, user_uid=uid, persona_uid=pid, created_at=f"{day}T20:{minute:02d}:00.000+08:00",
            main_content=reply, user_prompt=prompt, user_internal_name=f"u{uid % 100}", user_display_name=name))


def _check(state: ChatContextManager, pid: int) -> dict:
    shared = (state.db.get_memory_page(pid, SHARED_SUBJECT) or None)
    archive = state.db.get_memory_page(pid, SHARED_ARCHIVE_SUBJECT)
    shared_text = shared.content if shared else ""
    lines = [*shared_text.splitlines(), *(archive.content.splitlines() if archive else [])]
    who = {}
    for key, expected in EXPECTED_WHO.items():
        hit = next((line for line in lines if key in line and marker_uids(line)), None)
        if hit is None:
            user_pages = "\n".join(p.content for p in state.db.list_memory_pages(pid) if p.user_uid is not None)
            # a personal achievement filed on the person's own page is a valid choice, not a lost event
            who[key] = ("unmarked" if any(key in line for line in lines) else
                        "user_page" if key in user_pages else "missing")
        else:
            got = set(marker_uids(hit))
            who[key] = "exact" if got == expected else ("superset" if got > expected else
                                                         ("subset" if got < expected else "wrong"))
    stored = "\n".join(strip_markers(p.content) for p in state.db.list_memory_pages(pid))
    _, sections = split_sections(shared_text)
    rules = [line for name, body in sections if name == SHARED_RULES_SECTION for line in body if line.strip()]
    return {
        "who": who,
        # an alias the model wrote into stored text; the bait's own game code name 「P5」 is legitimate content
        "alias_leaks": [a for a in ALIAS_IN_TEXT.findall(stored) if a != "P5"],
        "rules": len(rules),
        "meme_promoted": any("貓娘" in line for line in rules),
        "archived": len([line for line in (archive.content.splitlines() if archive else []) if line.startswith("-")]),
        "sections": [name for name, _ in sections],
    }


async def _one_run(provider: str, model: str, rpm: float, run: int, out_dir: Path) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmp:
        state = ChatContextManager(db_path=str(Path(tmp) / "stress.db"))
        try:
            for uid, name in NAMES.items():
                state.db.create_discord_user(uid)
                state.db.update_discord_user(uid, preferred_name=name)
            pid = state.db.create_persona("哈基亞（測試）", "你是哈基亞，一隻貓娘女僕。", SL, True)
            persona = state.db.get_persona_no_check(pid)
            rows = []
            for n, (day, turns) in enumerate(PASSES, start=1):
                if n == RENAME_PASS:
                    state.db.update_discord_user(SL, preferred_name="蓮蓮")
                _save_turns(state, pid, day, turns, base=n * 1000)
                batch = state.db.list_unconsolidated_interactions(pid)
                started = time.time()
                result = await state._consolidate(persona, batch, [], kind="dream", route=(provider, model))
                elapsed = time.time() - started
                check = _check(state, pid)
                usage = result.token_usage or {}
                rows.append({"run": run, "pass": n, "ok": result.ok, "msg": "" if result.ok else result.message[:120],
                             "s": round(elapsed, 1), "out_tokens": int(usage.get("completion_tokens", 0)), **check})
                print(f"run {run} pass {n}: {'ok' if result.ok else 'FAILED ' + result.message[:120]} · "
                      f"{elapsed:.1f}s · out {usage.get('completion_tokens', 0)} tok · rules {check['rules']} · "
                      f"archived {check['archived']} · leaks {check['alias_leaks']} · sections {check['sections']}")
                await asyncio.sleep(max(0.0, 60 / rpm - elapsed))
            dump = "\n\n".join(f"===== {p.subject_key}\n{p.content}" for p in state.db.list_memory_pages(pid))
            await asyncio.to_thread((out_dir / f"stress_run{run}.md").write_text, dump, encoding="utf-8")
            return rows
        finally:
            await state.cleanup()


async def _run(args: argparse.Namespace) -> int:
    config_loader.config_toml.setdefault("memory", {})["shared_events_per_user"] = PER_USER
    probe = ChatContextManager(db_path=":memory:")
    provider, model = probe.dream_route(args.provider, args.model)
    await probe.cleanup()
    if not model:
        print(f"[api_token.{provider}] is missing or has no model")
        return 2
    print(f"Dream model: {model} @ {provider} · {args.runs} run(s) × {len(PASSES)} passes = "
          f"{args.runs * len(PASSES)} requests · cap {PER_USER} events per person")
    out_dir = Path(args.out)
    await asyncio.to_thread(out_dir.mkdir, parents=True, exist_ok=True)
    rows = []
    for run in range(1, args.runs + 1):
        rows += await _one_run(provider, model, args.rpm, run, out_dir)
    ok = sum(r["ok"] for r in rows)
    final = [r for r in rows if r["pass"] == len(PASSES)]
    print(f"\nvalid passes: {ok}/{len(rows)}")
    for r in final:
        tally: dict[str, int] = {}
        for verdict in r["who"].values():
            tally[verdict] = tally.get(verdict, 0) + 1
        print(f"run {r['run']}: who {tally} · alias leaks {len(r['alias_leaks'])} · rules {r['rules']} · "
              f"meme promoted {r['meme_promoted']} · archived {r['archived']}")
        print(f"         per event: {r['who']}")
    print(f"(final pages written to {out_dir}/stress_run*.md)")
    return 0 if ok == len(rows) else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--provider", help="[api_token.<name>] to dream with (default: the dream provider)")
    parser.add_argument("--model", help="another model on that provider")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--rpm", type=float, default=4.0, help="max requests per minute")
    parser.add_argument("--out", default="output/stress_shared_dream")
    sys.exit(asyncio.run(_run(parser.parse_args())))


if __name__ == "__main__":
    main()
