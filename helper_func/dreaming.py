"""Dreaming: offline consolidation of transcripts and notes into memory pages.

Prompts and fail-closed parsers for both modes:
  * ``ops`` (default): incremental numbered-entry CRUD, applied by exact line-span patching
  * ``rewrite``: full-page rewrite, meant for compaction

Everything here is pure (no DB, no LLM) so it can be unit tested directly.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from helper_func.long_term_memory import BULLET_RE

if TYPE_CHECKING:
    from collections.abc import Sequence

    from persona_db.DatabaseModels import ChatInteraction, MemoryNote

# Fixed coarse sections aligned with Jev's topic taxonomy (prevents section proliferation in incremental ops mode).
# Ordered by injection priority: if a page temporarily exceeds `inject_user_chars` before compaction, bio/status
# and agreements/rules stay at the top instead of getting truncated out of depth 0.
FIXED_DREAM_SECTIONS: tuple[str, ...] = (
    "基本與近況",  # life_routine + bio
    "互動與約定",  # intimacy + agreements / rules / memes (high priority: never truncated)
    "工作與技術",  # tech_work
    "興趣與娛樂",  # entertainment
    "情緒與關懷",  # venting_care
)

DEFAULT_DREAM_SYSTEM = """你是「{persona}」的記憶整理者。
目的：讓 {persona} 下次和每個人聊天時，記得對他們重要、而且對話當下看不到的事——近況、計畫、喜好、你們之間的約定與梗、被糾正過的事。
你會拿到現有的記憶頁、待整理的筆記、以及新的對話紀錄，請改寫需要更新的記憶頁。

原則：
- 以對話紀錄為準。筆記和對話紀錄矛盾，判定 rejected 並說明原因。
- 來源在本批對話中的筆記，若本批紀錄找不到根據也判定 rejected；來源是較早對話或舊版摘要的筆記，原始對話不在本批，只要不矛盾就納入（標為「舊摘要，未確認」）。
- 關於使用者的事實，只採信使用者親口說過或明確肯定的內容；{persona} 為了接話、玩笑或角色扮演而猜測、附和、腦補的內容，不可當成使用者的事實記下來。
- 保留原詞：專有名詞、作品名、技術術語、人名、地名與特定梗必須原字保留，不要泛化成籠統詞彙；未變動的舊條目盡量原字保留。
- 抽象整理，不要逐句抄寫；合併重複，刪掉過時或已不重要的內容。
- 居住地、工作、計畫進度等會隨時間改變的狀態，當較新的對話明確取代舊狀態時，直接以最新現況覆寫，不要讓新舊狀態並存造成矛盾；若前史有脈絡價值，簡短附註即可（例如「現居美國（2026-07 已定居，原住台灣）」）。
- 每條事實後面標註（日期，來源，已確認/未確認）：使用者親口說的是「已確認」，推測的是「未確認」。
- 有時效的事（考試、約會、出差……）要寫出日期；已經過去的改成過去式或刪除。今天是 {today}。
- 使用者頁的第一行寫「# 名字：一句話摘要」。每頁不超過 {page_chars} 字。
- shared 頁記錄群組共同的事件和梗，以及 {persona} 被要求遵守的規則。
- 只輸出 JSON，不要任何其他文字。"""

DREAM_OUTPUT_SPEC = """## 輸出格式（只輸出這個 JSON）
{"pages": [{"subject": "shared 或 user:<id>", "content": "整頁新的 markdown"}],
 "notes": [{"note_id": 12, "verdict": "integrated 或 rejected", "reason": "簡短原因"}]}
- pages 只列出有變動的頁；content 給空字串代表刪除該頁。
- 每一條待整理筆記都要給出 verdict。"""

DEFAULT_DREAM_OPS_SYSTEM = """你是「{persona}」的記憶整理者。
目的：讓 {persona} 下次和每個人聊天時，記得對他們重要、而且對話當下看不到的事。
你會拿到「已編號的現有記憶頁」、待整理的筆記、以及新的對話紀錄。請只輸出需要「新增、修改或刪除」的增量操作，不要重寫未變動的條目。

原則：
- 以對話紀錄為準。筆記和對話紀錄矛盾，或本批對話找不到根據，判定 rejected 並說明原因；來源是較早對話或舊版摘要的筆記，只要不矛盾就納入（標為「舊摘要，未確認」）。若該輪對話裡有新的正確事實，記得用 add/replace 補進記憶頁。
- 關於使用者的事實，只採信使用者親口說過或明確肯定的內容；{persona} 為了接話、玩笑或角色扮演而猜測、附和、腦補的內容，不可當成使用者的事實記下來。
- 保留原詞：專有名詞、作品名、航班代號、飯店名、技術術語、人名、地名與特定梗必須原字保留，不要泛化成籠統詞彙。
- 持續狀態（居住地、行程、日期、飯店、同行者、預算、喜好反轉等）被較新對話取代時，用 replace 覆寫舊條目（不要留著衝突的舊條目）；已經結束或過時的短期計畫用 delete 刪除或改為簡短過去式。
- 每條事實後面標註（日期，來源，已確認/未確認）；今天是 {today}。
- 新增條目（add）的 section 必須從以下固定分類擇一：{sections}。
- 使用者頁第一行標題格式為「# 名字：一句話摘要」；只有標題過時或新建頁面時才用 set_title。
- shared 頁記錄群組共同的事件、梗，以及 {persona} 被要求遵守的規則。
- 只輸出 JSON，不要任何其他文字。"""

DREAM_OPS_OUTPUT_SPEC = """## 輸出格式（只輸出這個 JSON）
{"ops": [
  {"subject": "user:1001", "op": "set_title", "text": "# 名字：一句話摘要"},
  {"subject": "user:1001", "op": "replace", "id": 1, "text": "更新後的單條內容（不加前綴 -）"},
  {"subject": "user:1001", "op": "delete", "id": 3},
  {"subject": "user:1001", "op": "add", "section": "興趣與娛樂", "text": "新增的單條內容（不加前綴 -）"}
],
 "notes": [{"note_id": 12, "verdict": "integrated 或 rejected", "reason": "簡短原因"}]}
- 沒變動的條目完全不要列在 ops 裡（系統會原字保留）。
- 每一條待整理筆記都要給出 verdict。"""


def render_template(template: str, **values: object) -> str:
    """`{name}` substitution that leaves other braces (e.g. JSON examples) alone."""
    for key, value in values.items():
        template = template.replace("{" + key + "}", str(value))
    return template


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def build_dream_prompt(
    *,
    persona_name: str,
    pages: dict[str, tuple[str, str | None]],
    notes: Sequence[MemoryNote],
    turns: Sequence[ChatInteraction],
    user_names: dict[int, str],
    jev_hint_memorable: float | None = 0.55,
    jev_hint_impact: float | None = 1.70,
    turn_chars: int = 600,
) -> str:
    """User message for one dreaming pass.

    pages: subject_key -> (label, current content or None when the page does not exist yet).
    Jev scores are passed as *hints* only; the model decides what is worth keeping.
    """
    out = ["## 現有記憶頁（可以改寫的頁面）"]
    for subject, (label, content) in pages.items():
        out.append(f"### {subject}（{label}）\n{content.strip() if content else '（尚未建立）'}")

    out.append("\n## 待整理的筆記")
    batch_uids = {ci.msg_uid for ci in turns}
    if notes:
        for note in notes:
            who = user_names.get(note.user_uid, "未指定") if note.user_uid is not None else "未指定"
            if note.source_msg_uid is None:
                source = "舊版摘要，原始對話不在本批"
            elif note.source_msg_uid in batch_uids:
                source = "本批對話"
            else:
                source = "較早的對話，不在本批"
            out.append(f"- note_id={note.note_uid}（{(note.created_at or '')[:10]}，關於：{who}，來源：{source}）\n"
                       f"  {_clip(note.content, 1500)}")
    else:
        out.append("（無）")

    out.append("\n## 新的對話紀錄（尚未整理，依時間排序）")
    if turns:
        for ci in turns:
            who = ci.user_display_name or user_names.get(ci.user_uid) or f"User{ci.user_uid % 10000}"
            line = (
                f"[{(ci.created_at or '')[:16].replace('T', ' ')}] {who}（user:{ci.user_uid}）：{_clip(ci.user_prompt, turn_chars)}\n"
                f"  {persona_name}：{_clip(ci.main_content, turn_chars)}"
            )
            hints = []
            if jev_hint_memorable is not None and (ci.jev_memorable or 0) >= jev_hint_memorable:
                hints.append("可能值得記住")
            if jev_hint_impact is not None and (ci.jev_impact or 0) >= jev_hint_impact:
                hints.append("缺了這件事可能會答錯")
            if ci.jev_intent == "directive":
                hints.append("使用者在糾正或定規則")
            if hints:
                line += f"\n  （Jev 提示，僅供參考：{'、'.join(hints)}）"
            out.append(line)
    else:
        out.append("（無）")

    out.append("\n" + DREAM_OUTPUT_SPEC)
    return "\n".join(out)


@dataclass
class DreamPlan:
    pages: list[tuple[str, str]]  # (subject_key, new content); "" deletes the page
    verdicts: list[tuple[int, bool, str]]  # (note_uid, integrated?, reason)


def _extract_json_object(text: str) -> dict | None:
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _clip_lines(text: str, limit: int) -> str:
    """Cap markdown at `limit` chars without chopping a bullet mid-line (unless a single line exceeds `limit`)."""
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    if cut > 0:
        return text[:cut].rstrip()
    return text[:limit]


def _parse_note_verdicts(raw_notes: list, note_uids: set[int]) -> list[tuple[int, bool, str]]:
    verdicts: dict[int, tuple[bool, str]] = {}
    for item in raw_notes:
        if not isinstance(item, dict):
            continue
        try:
            note_uid = int(item.get("note_id"))  # pyright: ignore[reportArgumentType]
        except (TypeError, ValueError):
            continue
        verdict = str(item.get("verdict", "")).strip().lower()
        if note_uid in note_uids and verdict in {"integrated", "rejected"}:
            verdicts[note_uid] = (verdict == "integrated", str(item.get("reason", ""))[:300])
    for note_uid in note_uids - verdicts.keys():
        verdicts[note_uid] = (True, "（模型未回報，視為已讀）")
    return [(uid, integrated, reason) for uid, (integrated, reason) in sorted(verdicts.items())]


def parse_dream_output(
    text: str,
    allowed_subjects: set[str],
    note_uids: set[int],
    max_page_chars: int = 3000,
) -> DreamPlan | None:
    """Validate the dreaming model's JSON. Returns None (write nothing) when it is not usable.

    - pages for subjects that were not shown to the model are dropped (it never saw their content);
    - notes the model did not rule on are treated as integrated, so they cannot starve the queue.
    """
    data = _extract_json_object(text)
    if data is None:
        return None
    raw_pages = data.get("pages", [])
    raw_notes = data.get("notes", [])
    if not isinstance(raw_pages, list) or not isinstance(raw_notes, list):
        return None

    pages: dict[str, str] = {}
    for item in raw_pages:
        if not isinstance(item, dict):
            continue
        subject, content = item.get("subject"), item.get("content")
        if isinstance(subject, str) and subject in allowed_subjects and isinstance(content, str):
            pages[subject] = _clip_lines(content, max_page_chars) if content.strip() else ""

    return DreamPlan(pages=list(pages.items()), verdicts=_parse_note_verdicts(raw_notes, note_uids))


# ---------------------------------------------------------------------- incremental ops dreaming

@dataclass(frozen=True)
class NumberedEntry:
    entry_id: int
    section: str
    start_line: int
    end_line: int
    text: str


def parse_numbered_page(content: str | None) -> tuple[list[str], int | None, list[NumberedEntry]]:
    """Parse a markdown page into (raw lines, title line index, numbered bullet entries with exact line spans)."""
    if not content or not content.strip():
        return [], None, []
    lines = content.splitlines()
    title_idx: int | None = None
    section = ""
    entries: list[NumberedEntry] = []
    eid = 0
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("# ") and title_idx is None:
            title_idx = idx
            continue
        if stripped.startswith("## "):
            section = stripped[3:].strip()
            continue
        if BULLET_RE.match(line):
            eid += 1
            entries.append(NumberedEntry(eid, section, idx, idx, BULLET_RE.sub("", line).strip()))
    return lines, title_idx, entries


def render_numbered_page(content: str | None) -> str:
    """Render a memory page with [title] and [1]..[N] entry IDs for incremental ops dreaming."""
    if not content or not content.strip():
        return "（尚未建立）"
    lines, title_idx, entries = parse_numbered_page(content)
    by_line = {e.start_line: e for e in entries}
    out = []
    for idx, line in enumerate(lines):
        if idx == title_idx:
            out.append(f"[title] {line}")
        elif idx in by_line:
            entry = by_line[idx]
            out.append(f"[{entry.entry_id}] {entry.text}")
        else:
            out.append(line)
    return "\n".join(out)


def build_dream_ops_prompt(
    *,
    persona_name: str,
    pages: dict[str, tuple[str, str | None]],
    notes: Sequence[MemoryNote],
    turns: Sequence[ChatInteraction],
    user_names: dict[int, str],
    jev_hint_memorable: float | None = 0.55,
    jev_hint_impact: float | None = 1.70,
    turn_chars: int = 600,
) -> str:
    """User message for incremental ops dreaming: existing pages are shown with [1]..[N] IDs."""
    out = ["## 現有記憶頁（已編號，未變動條目不需重寫）"]
    for subject, (label, content) in pages.items():
        out.append(f"### {subject}（{label}）\n{render_numbered_page(content)}")

    out.append("\n## 待整理的筆記")
    batch_uids = {ci.msg_uid for ci in turns}
    if notes:
        for note in notes:
            who = user_names.get(note.user_uid, "未指定") if note.user_uid is not None else "未指定"
            if note.source_msg_uid is None:
                source = "舊版摘要，原始對話不在本批"
            elif note.source_msg_uid in batch_uids:
                source = "本批對話"
            else:
                source = "較早的對話，不在本批"
            out.append(f"- note_id={note.note_uid}（{(note.created_at or '')[:10]}，關於：{who}，來源：{source}）\n"
                       f"  {_clip(note.content, 1500)}")
    else:
        out.append("（無）")

    out.append("\n## 新的對話紀錄（尚未整理，依時間排序）")
    if turns:
        for ci in turns:
            who = ci.user_display_name or user_names.get(ci.user_uid) or f"User{ci.user_uid % 10000}"
            line = (
                f"[{(ci.created_at or '')[:16].replace('T', ' ')}] {who}（user:{ci.user_uid}）：{_clip(ci.user_prompt, turn_chars)}\n"
                f"  {persona_name}：{_clip(ci.main_content, turn_chars)}"
            )
            hints = []
            if jev_hint_memorable is not None and (ci.jev_memorable or 0) >= jev_hint_memorable:
                hints.append("可能值得記住")
            if jev_hint_impact is not None and (ci.jev_impact or 0) >= jev_hint_impact:
                hints.append("缺了這件事可能會答錯")
            if ci.jev_intent == "directive":
                hints.append("使用者在糾正或定規則")
            if hints:
                line += f"\n  （Jev 提示，僅供參考：{'、'.join(hints)}）"
            out.append(line)
    else:
        out.append("（無）")

    out.append("\n" + DREAM_OPS_OUTPUT_SPEC)
    return "\n".join(out)


def parse_dream_ops_output(
    text: str,
    *,
    pages: dict[str, str | None],
    allowed_subjects: set[str],
    note_uids: set[int],
) -> DreamPlan | None:
    """Validate and apply incremental ops using line-span patching.

    Fail-closed: if the JSON is unusable or ANY op references an unknown/duplicate ID or invalid op kind,
    returns None so nothing is written (prevents partial merges from dropping facts).
    Untouched lines are preserved byte-for-byte.
    """
    data = _extract_json_object(text)
    if data is None:
        return None
    raw_ops = data.get("ops", [])
    raw_notes = data.get("notes", [])
    if not isinstance(raw_ops, list) or not isinstance(raw_notes, list):
        return None

    by_subject: dict[str, list[dict]] = {}
    for op in raw_ops:
        if not isinstance(op, dict):
            return None
        subject = op.get("subject")
        if not isinstance(subject, str) or subject not in allowed_subjects:
            continue  # unseen subject dropped, matching parse_dream_output
        by_subject.setdefault(subject, []).append(op)

    updated_pages: list[tuple[str, str]] = []
    for subject, subj_ops in by_subject.items():
        lines, title_idx, entries = parse_numbered_page(pages.get(subject))
        entry_by_id = {e.entry_id: e for e in entries}
        line_map: dict[int, str | None] = dict(enumerate(lines))
        new_title: str | None = None
        additions: dict[str, list[str]] = {}
        seen_ids: set[int] = set()

        for op in subj_ops:
            kind = str(op.get("op", "")).strip().lower()
            if kind == "set_title":
                title = str(op.get("text", "")).strip()
                if not title:
                    return None
                if not title.startswith("# "):
                    title = f"# {title.lstrip('#').strip()}"
                new_title = title
            elif kind in {"replace", "delete"}:
                try:
                    eid = int(op.get("id"))  # pyright: ignore[reportArgumentType]
                except (TypeError, ValueError):
                    return None
                if eid not in entry_by_id or eid in seen_ids:
                    return None
                seen_ids.add(eid)
                entry = entry_by_id[eid]
                if kind == "delete":
                    line_map[entry.start_line] = None
                else:
                    body = str(op.get("text", "")).strip().lstrip("-*•").strip()
                    if not body:
                        return None
                    line_map[entry.start_line] = f"- {body}"
            elif kind == "add":
                section = str(op.get("section", "")).strip() or FIXED_DREAM_SECTIONS[0]
                body = str(op.get("text", "")).strip().lstrip("-*•").strip()
                if not body:
                    return None
                additions.setdefault(section, []).append(f"- {body}")
            else:
                return None

        if new_title is not None:
            if title_idx is not None:
                line_map[title_idx] = new_title
            else:
                line_map[-1] = new_title

        out_lines = [line for _, line in sorted(line_map.items()) if line is not None]
        for section, bullets in additions.items():
            header = f"## {section}"
            if header in out_lines:
                pos = out_lines.index(header) + 1
                while pos < len(out_lines) and not out_lines[pos].startswith("## "):
                    pos += 1
                if pos > 0 and not out_lines[pos - 1].strip():
                    pos -= 1
                out_lines[pos:pos] = bullets
            else:
                if out_lines and out_lines[-1].strip():
                    out_lines.append("")
                out_lines.extend([header, *bullets])
        updated_pages.append((subject, "\n".join(out_lines).strip()))

    return DreamPlan(pages=updated_pages, verdicts=_parse_note_verdicts(raw_notes, note_uids))
