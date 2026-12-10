"""Dreaming: offline consolidation of transcripts and notes into memory pages.

Prompts and fail-closed parsers for both modes:
  * ``ops`` (default): incremental numbered-entry CRUD, applied by exact line-span patching
  * ``rewrite``: full-page rewrite, meant for compaction

People are shown to the dream model as local aliases (P1, P2, ...), never as Discord ids: subjects are
``user:P1``, transcript speakers ``（P1）``, shared-event markers ``〔P1,P2〕``. The parsers map aliases back to
user ids and reject the whole batch on an alias they never handed out (fail closed, like unknown entry ids).

Everything here is pure (no DB, no LLM) so it can be unit tested directly.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from helper_func.long_term_memory import BULLET_RE
from helper_func.memory_page_format import (
    MARKER_RE,
    SHARED_EVENTS_SECTION,
    SHARED_RULES_SOFT_LIMIT,
    SHARED_SECTIONS,
    marker_uids,
    strip_markers,
    with_marker,
)
from persona_db.DatabaseModels import ORIGIN_PROACTIVE, SHARED_SUBJECT

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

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

_ALIAS_RULE = "人物一律用代號（P1、P2…）表示，對照表在「人物代號」；代號只用在 subject 與 who，不要寫進條目內容或標題。"

DEFAULT_DREAM_SYSTEM = """你是「{persona}」的記憶整理者。
目的：讓 {persona} 下次和每個人聊天時，記得對他們重要、而且對話當下看不到的事——近況、計畫、喜好、你們之間的約定與梗、被糾正過的事。
你會拿到現有的記憶頁、待整理的筆記、以及新的對話紀錄，請改寫需要更新的記憶頁。
""" + _ALIAS_RULE + """

原則：
- 以對話紀錄為準。筆記和對話紀錄矛盾，判定 rejected 並說明原因。
- 來源在本批對話中的筆記，若本批紀錄找不到根據也判定 rejected；來源是較早對話或舊版摘要的筆記，原始對話不在本批，只要不矛盾就納入（標為「舊摘要，未確認」）。
- 關於使用者的事實，只採信使用者親口說過或明確肯定的內容；{persona} 為了接話、玩笑或角色扮演而猜測、附和、腦補的內容，不可當成使用者的事實記下來。
- 保留原詞：專有名詞、作品名、技術術語、人名、地名與特定梗必須原字保留，不要泛化成籠統詞彙；未變動的舊條目盡量原字保留。
- 抽象整理，不要逐句抄寫；合併重複，刪掉過時或已不重要的內容。
- 居住地、工作、計畫進度等會隨時間改變的狀態，當較新的對話明確取代舊狀態時，直接以最新現況覆寫，不要讓新舊狀態並存造成矛盾；若前史有脈絡價值，簡短附註即可（例如「現居美國（2026-07 已定居，原住台灣）」）。
- 每條事實後面標註（日期，來源，已確認/未確認）：使用者親口說的是「已確認」，推測的是「未確認」。
- 有時效的事（考試、約會、出差……）要寫出日期；已經過去的改成過去式或刪除。今天是 {today}。
- 使用者頁的第一行寫「# 名字：一句話摘要」（寫名字，不寫代號）。每頁不超過 {page_chars} 字。
- shared 頁只有兩個分類：「## 群組規則與默契」（{persona} 被要求遵守的規則、群組裡反覆出現的梗、大家共同的約定；最多 {rules_limit} 條，相近的要合併）和「## 近期事件」（一次性的群組事件，每條結尾保留或加上參與者代號標記，例如〔P1,P2〕）。同一件事或同一個梗反覆出現時，整理成一條群組規則與默契。
- 只輸出 JSON，不要任何其他文字。"""

DREAM_OUTPUT_SPEC = """## 輸出格式（只輸出這個 JSON）
{"pages": [{"subject": "shared 或 user:P1", "content": "整頁新的 markdown"}],
 "notes": [{"note_id": 12, "verdict": "integrated 或 rejected", "reason": "簡短原因"}]}
- pages 只列出有變動的頁；content 給空字串代表刪除該頁。
- 每一條待整理筆記都要給出 verdict。"""

DEFAULT_DREAM_OPS_SYSTEM = """你是「{persona}」的記憶整理者。
目的：讓 {persona} 下次和每個人聊天時，記得對他們重要、而且對話當下看不到的事。
你會拿到「已編號的現有記憶頁」、待整理的筆記、以及新的對話紀錄。請只輸出需要「新增、修改或刪除」的增量操作，不要重寫未變動的條目。
""" + _ALIAS_RULE + """

原則：
- 以對話紀錄為準。筆記和對話紀錄矛盾，或本批對話找不到根據，判定 rejected 並說明原因；來源是較早對話或舊版摘要的筆記，只要不矛盾就納入（標為「舊摘要，未確認」）。若該輪對話裡有新的正確事實，記得用 add/replace 補進記憶頁。
- 關於使用者的事實，只採信使用者親口說過或明確肯定的內容；{persona} 為了接話、玩笑或角色扮演而猜測、附和、腦補的內容，不可當成使用者的事實記下來。
- 保留原詞：專有名詞、作品名、航班代號、飯店名、技術術語、人名、地名與特定梗必須原字保留，不要泛化成籠統詞彙。
- 持續狀態（居住地、行程、日期、飯店、同行者、預算、喜好反轉等）被較新對話取代時，用 replace 覆寫舊條目（不要留著衝突的舊條目）；已經結束或過時的短期計畫用 delete 刪除或改為簡短過去式。
- 每條事實後面標註（日期，來源，已確認/未確認）；今天是 {today}。
- 每頁建議不超過 {page_chars} 字（頁首標有目前字數）；接近或超過時，優先合併相近條目、刪除過時內容，不要只新增。
- 使用者頁 add 的 section 必須從以下固定分類擇一：{sections}。
- 使用者頁第一行標題格式為「# 名字：一句話摘要」（寫名字，不寫代號）；只有標題過時或新建頁面時才用 set_title。
- shared 頁只有兩個分類：
  - 「群組規則與默契」：{persona} 被要求遵守的規則、群組裡反覆出現的梗、大家共同的約定。最多 {rules_limit} 條，相近的要合併；一次性的事件不要放這裡。
  - 「近期事件」：一次性的群組事件。add 時用 who 列出參與的人的代號。系統會自動只保留每個人最近幾件、把較舊的移到可搜尋的封存區，所以不用自己刪舊事件。
  - 同一件事或同一個梗反覆出現時，把它整理成一條「群組規則與默契」（add），並刪除對應的近期事件（delete）。
- 只輸出 JSON，不要任何其他文字。"""

DREAM_OPS_OUTPUT_SPEC = """## 輸出格式（只輸出這個 JSON）
{"ops": [
  {"subject": "user:P1", "op": "set_title", "text": "# 名字：一句話摘要"},
  {"subject": "user:P1", "op": "replace", "id": 1, "text": "更新後的單條內容（不加前綴 -）"},
  {"subject": "user:P1", "op": "delete", "id": 3},
  {"subject": "user:P1", "op": "add", "section": "興趣與娛樂", "text": "新增的單條內容（不加前綴 -）"},
  {"subject": "shared", "op": "add", "section": "近期事件", "text": "一次性的群組事件", "who": ["P1", "P2"]}
],
 "notes": [{"note_id": 12, "verdict": "integrated 或 rejected", "reason": "簡短原因"}]}
- 沒變動的條目完全不要列在 ops 裡（系統會原字保留）。
- 每一條待整理筆記都要給出 verdict。"""


def render_template(template: str, **values: object) -> str:
    """`{name}` substitution that leaves other braces (e.g. JSON examples) alone."""
    for key, value in values.items():
        template = template.replace("{" + key + "}", str(value))
    return template


def dream_system_values(*, persona: str, today: str, page_chars: int, sections: Sequence[str]) -> dict[str, object]:
    """Placeholder values for both dream system prompts (custom [prompt_template] dream/dream_ops may use them)."""
    return {"persona": persona, "today": today, "page_chars": page_chars, "sections": "、".join(sections),
            "rules_limit": SHARED_RULES_SOFT_LIMIT}


# ---------------------------------------------------------------------- local aliases

_ALIAS_TOKEN_RE = re.compile(r"^(?:user:)?(P\d+)$")
_ALIAS_MARKER_RE = re.compile(r"\s*〔\s*((?:user:)?P\d+(?:\s*[,，、]\s*(?:user:)?P\d+)*)\s*〕")
_ALIAS_SPLIT_RE = re.compile(r"\s*[,，、]\s*")


@dataclass(frozen=True)
class Aliases:
    """Local aliases for one dreaming pass: uid -> "P1".. and back."""

    by_uid: dict[int, str]
    by_alias: dict[str, int]

    @classmethod
    def build(cls, uids: Iterable[int]) -> Aliases:
        by_uid = {uid: f"P{i}" for i, uid in enumerate(dict.fromkeys(uids), start=1)}
        return cls(by_uid, {alias: uid for uid, alias in by_uid.items()})

    def subject(self, subject_key: str) -> str:
        """Stored subject -> prompt subject (user:1001 -> user:P1)."""
        if subject_key.startswith("user:") and (uid := int(subject_key.removeprefix("user:"))) in self.by_uid:
            return f"user:{self.by_uid[uid]}"
        return subject_key

    def normalize_subject(self, subject: str) -> str:
        """A subject from the model in prompt form: ``user:1001`` (the stored form, e.g. from an older custom
        prompt template) becomes ``user:P1`` when 1001 has an alias; anything else is returned unchanged."""
        tail = subject.removeprefix("user:")
        if subject.startswith("user:") and tail.isdigit() and int(tail) in self.by_uid:
            return f"user:{self.by_uid[int(tail)]}"
        return subject

    def resolve(self, token: object) -> int | None:
        """"P1" / "user:P1" -> uid; None when it is not an alias this pass handed out."""
        match = _ALIAS_TOKEN_RE.match(str(token).strip())
        return self.by_alias.get(match.group(1)) if match else None

    def show_markers(self, content: str) -> str:
        """Stored uid markers -> alias markers for the prompt (uids without an alias keep their raw marker)."""
        def repl(match: re.Match[str]) -> str:
            uids = [int(x) for x in match.group(1).split(",")]
            if not all(uid in self.by_uid for uid in uids):
                return match.group(0)
            return "〔" + ",".join(self.by_uid[uid] for uid in uids) + "〕"
        return MARKER_RE.sub(repl, content)


def pop_alias_markers(text: str, aliases: Aliases) -> tuple[str, list[int] | None]:
    """Remove an alias marker the model wrote into `text`. Returns (clean text, its uids or None when there was no
    marker). Raises ValueError on an alias that was never handed out."""
    found: list[int] | None = None
    for match in _ALIAS_MARKER_RE.finditer(text):
        found = found or []
        for token in _ALIAS_SPLIT_RE.split(match.group(1)):
            uid = aliases.resolve(token)
            if uid is None:
                raise ValueError(token)
            found.append(uid)
    return _ALIAS_MARKER_RE.sub("", text).rstrip(), found


def _who_uids(raw: object, aliases: Aliases) -> list[int] | None:
    """The op's `who` as uids (None when absent/empty). Raises ValueError on an unknown alias."""
    if raw is None:
        return None
    tokens = [raw] if isinstance(raw, str) else raw
    if not isinstance(tokens, list):
        raise ValueError(raw)  # ruff: ignore[type-check-without-type-error]  (fail-closed: caught by the parser)
    uids = []
    for token in tokens:
        uid = aliases.resolve(token)
        if uid is None:
            raise ValueError(token)
        uids.append(uid)
    return uids or None


def _alias_subject_unknown(subject: str, aliases: Aliases | None) -> bool:
    """A `user:P<n>` subject whose alias this pass never handed out (the model invented or misread it)."""
    if aliases is None or not subject.startswith("user:"):
        return False
    return bool(_ALIAS_TOKEN_RE.match(subject)) and aliases.resolve(subject) is None


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


# ---------------------------------------------------------------------- prompt inputs (shared by both modes)

def _person(uid: int | None, user_names: Mapping[int, str], aliases: Aliases | None) -> str:
    if uid is None:
        return "未指定"
    name = user_names.get(uid) or f"User{uid % 10000}"
    if aliases is not None and uid in aliases.by_uid:
        return f"{name}（{aliases.by_uid[uid]}）"
    return name


def _page_heading(subject: str, label: str, content: str | None, page_chars: int | None) -> str:
    if page_chars and content:
        return f"### {subject}（{label}，目前 {len(content)} 字／建議上限 {page_chars} 字）"
    return f"### {subject}（{label}）"


def _render_inputs(
    out: list[str],
    *,
    persona_name: str,
    notes: Sequence[MemoryNote],
    turns: Sequence[ChatInteraction],
    user_names: Mapping[int, str],
    aliases: Aliases | None,
    jev_hint_memorable: float | None,
    jev_hint_impact: float | None,
    turn_chars: int,
) -> None:
    out.append("\n## 待整理的筆記")
    batch_uids = {ci.msg_uid for ci in turns}
    if notes:
        for note in notes:
            who = _person(note.user_uid, user_names, aliases)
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
    if not turns:
        out.append("（無）")
    for ci in turns:
        def ref_of(uid: int) -> str:
            return aliases.by_uid.get(uid, f"user:{uid}") if aliases else f"user:{uid}"
        if ci.multi_speaker:  # a mailbox batch: the prompt already reads "A said …\nB said …"
            who = "、".join(user_names.get(uid) or f"User{uid % 10000}" for uid in ci.participant_uids)
            ref = "、".join(ref_of(uid) for uid in ci.participant_uids)
        else:
            who = ci.user_display_name or user_names.get(ci.user_uid) or f"User{ci.user_uid % 10000}"
            ref = ref_of(ci.user_uid)
        stamp = f"[{(ci.created_at or '')[:16].replace('T', ' ')}]"
        if ci.origin == ORIGIN_PROACTIVE:  # the persona spoke first: the prompt is a synthetic line, not the user's
            line = f"{stamp} {_clip(ci.user_prompt, turn_chars)}（對象：{who}（{ref}））\n"
        else:
            line = f"{stamp} {who}（{ref}）：{_clip(ci.user_prompt, turn_chars)}\n"
        line += f"  {persona_name}：{_clip(ci.main_content, turn_chars)}"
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


def _alias_legend(aliases: Aliases | None, user_names: Mapping[int, str]) -> list[str]:
    if not aliases or not aliases.by_uid:
        return []
    return ["## 人物代號", *(f"- {alias}：{user_names.get(uid) or f'User{uid % 10000}'}"
                            for uid, alias in aliases.by_uid.items()), ""]


def build_dream_prompt(
    *,
    persona_name: str,
    pages: dict[str, tuple[str, str | None]],
    notes: Sequence[MemoryNote],
    turns: Sequence[ChatInteraction],
    user_names: Mapping[int, str],
    jev_hint_memorable: float | None = 0.55,
    jev_hint_impact: float | None = 1.70,
    turn_chars: int = 600,
    aliases: Aliases | None = None,
) -> str:
    """User message for one full-rewrite dreaming pass.

    pages: prompt subject (``shared`` / ``user:P1``) -> (label, current content or None when the page does not
    exist yet). Jev scores are passed as *hints* only; the model decides what is worth keeping.
    """
    out = [*_alias_legend(aliases, user_names), "## 現有記憶頁（可以改寫的頁面）"]
    for subject, (label, content) in pages.items():
        shown = aliases.show_markers(content) if aliases and content else content
        out.append(f"### {subject}（{label}）\n{shown.strip() if shown else '（尚未建立）'}")
    _render_inputs(out, persona_name=persona_name, notes=notes, turns=turns, user_names=user_names, aliases=aliases,
                   jev_hint_memorable=jev_hint_memorable, jev_hint_impact=jev_hint_impact, turn_chars=turn_chars)
    out.append("\n" + DREAM_OUTPUT_SPEC)
    return "\n".join(out)


@dataclass
class DreamPlan:
    pages: list[tuple[str, str]]  # (subject_key, new content); "" deletes the page
    verdicts: list[tuple[int, bool, str]]  # (note_uid, integrated?, reason)


def extract_json_object(text: str) -> dict | None:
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
    aliases: Aliases | None = None,
) -> DreamPlan | None:
    """Validate the dreaming model's JSON. Returns None (write nothing) when it is not usable.

    - pages for subjects that were not shown to the model are dropped (it never saw their content);
    - with `aliases`: an unknown ``user:P<n>`` subject or marker alias rejects the whole batch; the shared page's
      alias markers become uid markers, other pages lose them;
    - notes the model did not rule on are treated as integrated, so they cannot starve the queue.
    """
    data = extract_json_object(text)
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
        if not isinstance(subject, str) or not isinstance(content, str):
            continue
        if aliases is not None:
            subject = aliases.normalize_subject(subject)
        if _alias_subject_unknown(subject, aliases):
            return None
        if subject not in allowed_subjects:
            continue
        if aliases is not None:
            try:
                content = _resolve_page_markers(content, aliases, keep=subject == SHARED_SUBJECT)
            except ValueError:
                return None
        pages[subject] = _clip_lines(content, max_page_chars) if content.strip() else ""

    return DreamPlan(pages=list(pages.items()), verdicts=_parse_note_verdicts(raw_notes, note_uids))


def _resolve_page_markers(content: str, aliases: Aliases, *, keep: bool) -> str:
    """Per line: alias markers -> uid markers (`keep`) or removed. Raises ValueError on an unknown alias."""
    out = []
    for line in content.splitlines():
        body, uids = pop_alias_markers(line, aliases)
        out.append(with_marker(body, uids) if keep and uids else (body if uids is not None else line))
    return "\n".join(out)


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


def render_numbered_page(content: str | None, aliases: Aliases | None = None) -> str:
    """Render a memory page with [title] and [1]..[N] entry IDs for incremental ops dreaming
    (attribution markers shown as aliases when `aliases` is given)."""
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
            out.append(f"[{entry.entry_id}] {aliases.show_markers(entry.text) if aliases else entry.text}")
        else:
            out.append(line)
    return "\n".join(out)


def build_dream_ops_prompt(
    *,
    persona_name: str,
    pages: dict[str, tuple[str, str | None]],
    notes: Sequence[MemoryNote],
    turns: Sequence[ChatInteraction],
    user_names: Mapping[int, str],
    jev_hint_memorable: float | None = 0.55,
    jev_hint_impact: float | None = 1.70,
    turn_chars: int = 600,
    aliases: Aliases | None = None,
    page_chars: int | None = None,
) -> str:
    """User message for incremental ops dreaming: existing pages are shown with [1]..[N] IDs
    (and their current length against `page_chars`)."""
    out = [*_alias_legend(aliases, user_names), "## 現有記憶頁（已編號，未變動條目不需重寫）"]
    for subject, (label, content) in pages.items():
        out.append(f"{_page_heading(subject, label, content, page_chars)}\n{render_numbered_page(content, aliases)}")
    _render_inputs(out, persona_name=persona_name, notes=notes, turns=turns, user_names=user_names, aliases=aliases,
                   jev_hint_memorable=jev_hint_memorable, jev_hint_impact=jev_hint_impact, turn_chars=turn_chars)
    out.append("\n" + DREAM_OPS_OUTPUT_SPEC)
    return "\n".join(out)


def parse_dream_ops_output(
    text: str,
    *,
    pages: dict[str, str | None],
    allowed_subjects: set[str],
    note_uids: set[int],
    aliases: Aliases | None = None,
    default_who: Sequence[int] = (),
) -> DreamPlan | None:
    """Validate and apply incremental ops using line-span patching.

    Fail-closed: if the JSON is unusable or ANY op references an unknown/duplicate ID, an invalid op kind or (with
    `aliases`) an alias this pass never handed out, returns None so nothing is written (prevents partial merges
    from dropping facts). Untouched lines are preserved byte-for-byte.

    Shared page (``shared``): `add` goes to 群組規則與默契 or 近期事件 (anything else -> 近期事件); entries carry a
    uid marker from `who`, else from an alias marker the model copied into the text, else (replace) the old
    entry's marker or (add to 近期事件) `default_who`, the batch's speakers. Other pages never keep markers.
    """
    data = extract_json_object(text)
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
        if isinstance(subject, str) and aliases is not None:
            subject = aliases.normalize_subject(subject)
        if isinstance(subject, str) and _alias_subject_unknown(subject, aliases):
            return None
        if not isinstance(subject, str) or subject not in allowed_subjects:
            continue  # unseen subject dropped, matching parse_dream_output
        by_subject.setdefault(subject, []).append(op)

    updated_pages: list[tuple[str, str]] = []
    try:
        for subject, subj_ops in by_subject.items():
            content = _apply_ops(pages.get(subject), subj_ops, shared=subject == SHARED_SUBJECT, aliases=aliases,
                                 default_who=default_who)
            if content is None:
                return None
            updated_pages.append((subject, content))
    except ValueError:
        return None
    return DreamPlan(pages=updated_pages, verdicts=_parse_note_verdicts(raw_notes, note_uids))


def _op_body(op: dict, aliases: Aliases | None) -> tuple[str, list[int] | None]:
    """(entry text without bullet or markers, uids from `who` or a copied alias marker, else None)."""
    body = str(op.get("text", "")).strip().lstrip("-*•").strip()
    copied: list[int] | None = None
    if aliases is not None:
        body, copied = pop_alias_markers(body, aliases)
    body = strip_markers(body).strip()
    who = _who_uids(op.get("who"), aliases) if aliases is not None else None
    return body, who if who is not None else copied


def _apply_ops(
    content: str | None, ops: list[dict], *, shared: bool, aliases: Aliases | None, default_who: Sequence[int],
) -> str | None:
    """One page's ops applied by line-span patching; None when an op is invalid. Raises ValueError on an
    unknown alias."""
    lines, title_idx, entries = parse_numbered_page(content)
    entry_by_id = {e.entry_id: e for e in entries}
    line_map: dict[int, str | None] = dict(enumerate(lines))
    new_title: str | None = None
    additions: dict[str, list[str]] = {}
    seen_ids: set[int] = set()

    for op in ops:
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
                continue
            body, uids = _op_body(op, aliases)
            if not body:
                return None
            if shared:
                body = with_marker(body, uids if uids is not None else marker_uids(entry.text))
            line_map[entry.start_line] = f"- {body}"
        elif kind == "add":
            section = str(op.get("section", "")).strip()
            if shared:
                section = section if section in SHARED_SECTIONS else SHARED_EVENTS_SECTION
            else:
                section = section or FIXED_DREAM_SECTIONS[0]
            body, uids = _op_body(op, aliases)
            if not body:
                return None
            if shared:
                if uids is None and section == SHARED_EVENTS_SECTION:
                    uids = list(default_who)
                body = with_marker(body, uids or [])
            additions.setdefault(section, []).append(f"- {body}")
        else:
            return None

    if new_title is not None:
        if title_idx is not None:
            line_map[title_idx] = new_title
        else:
            line_map[-1] = new_title

    out_lines = [line for _, line in sorted(line_map.items()) if line is not None]
    order = list(SHARED_SECTIONS) if shared else []
    for section in sorted(additions, key=lambda s: order.index(s) if s in order else len(order)):
        bullets = additions[section]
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
    return "\n".join(out_lines).strip()
