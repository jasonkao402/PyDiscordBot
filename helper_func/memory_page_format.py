"""Memory page format helpers shared by the bot, dreaming and the standalone WebUI (pure, no DB / LLM).

* Hidden attribution markers: an entry on the shared page may end with ``〔u:1001,1002〕`` (Discord user ids of
  the people the event involves). Code alone reads them to cap events per person; they never reach the chat
  model (stripped from the index, depth 0 and search) and the dream model sees them as local aliases (P1, P2).
* The shared page has two tiers: ``## 群組規則與默契`` (curated by the dream model, never removed automatically)
  and ``## 近期事件`` (one-off incidents; code keeps the newest few per person and archives the rest to the
  hidden ``shared:archive`` page, which stays searchable).
* The memory index (system prompt, cacheable): everyone the persona knows first (never cut), then the shared
  page's rules and newest events within the remaining budget.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from persona_db.DatabaseModels import SHARED_ARCHIVE_SUBJECT, SHARED_SUBJECT

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from persona_db.DatabaseModels import MemoryPage

SHARED_RULES_SECTION = "群組規則與默契"
SHARED_EVENTS_SECTION = "近期事件"
SHARED_SECTIONS: tuple[str, ...] = (SHARED_RULES_SECTION, SHARED_EVENTS_SECTION)
SHARED_RULES_SOFT_LIMIT = 12  # told to the dream model; the WebUI flags pages above it, nothing deletes rules

MARKER_RE = re.compile(r"\s*〔u:(\d+(?:,\d+)*)〕")
_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_MIN_EXCERPT_CHARS = 40  # below this the shared excerpt would not fit one entry: show only the hint
_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


# ---------------------------------------------------------------------- markers

def strip_markers(text: str) -> str:
    """Remove the hidden attribution markers (for anything a chat model or a search hit shows)."""
    return MARKER_RE.sub("", text or "")


def marker_uids(line: str) -> list[int]:
    """User ids in a line's attribution marker (empty when unmarked)."""
    match = MARKER_RE.search(line or "")
    return [int(x) for x in match.group(1).split(",")] if match else []


def with_marker(body: str, uids: Iterable[int]) -> str:
    """`body` with its marker replaced by one for `uids` (no marker when `uids` is empty). The marker is a set of
    people: they are sorted, so the same people are always written the same way."""
    body = strip_markers(body).rstrip()
    unique = sorted(set(uids))
    return f"{body}〔u:{','.join(str(u) for u in unique)}〕" if unique else body


def page_marker_uids(content: str | None) -> list[int]:
    """Every user id that appears in a page's markers, in order of first appearance."""
    seen: dict[int, None] = {}
    for match in MARKER_RE.finditer(content or ""):
        for uid in match.group(1).split(","):
            seen[int(uid)] = None
    return list(seen)


# ---------------------------------------------------------------------- generic text helpers

def truncate(text: str, budget: int, suffix: str = "…") -> str:
    """Cut to `budget` chars, preferring a newline boundary so bullets and tags aren't chopped mid-line."""
    text = (text or "").strip()
    if len(text) <= budget:
        return text
    cut = text.rfind("\n", budget // 2, budget)
    head = text[:cut] if cut > 0 else text[:budget]
    return head.rstrip() + ("\n" + suffix if cut > 0 else suffix)


def first_line(text: str) -> str:
    """First non-blank line without leading `#` (a page's title: 「名字：一句話摘要」)."""
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()
    return ""


def entry_date(line: str) -> str:
    """The date of an entry's tag: the last YYYY-MM-DD in the line ("" when none). The tag
    （日期，來源，已確認） closes the entry, so a date mentioned in the text itself comes earlier."""
    dates = _DATE_RE.findall(strip_markers(line))
    return "-".join(dates[-1]) if dates else ""


# ---------------------------------------------------------------------- sections

def split_sections(content: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """(lines before the first `## ` header, [(section name, its lines)]). Lines are kept verbatim."""
    head: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    for line in (content or "").splitlines():
        if line.strip().startswith("## "):
            sections.append((line.strip()[3:].strip(), []))
        elif sections:
            sections[-1][1].append(line)
        else:
            head.append(line)
    return head, sections


def _is_bullet(line: str) -> bool:
    return bool(_BULLET_RE.match(line))


def count_section_entries(content: str, section: str) -> int:
    _, sections = split_sections(content)
    return sum(1 for name, lines in sections if name == section for line in lines if _is_bullet(line))


def _newest_first(lines: Sequence[str]) -> list[str]:
    bullets = [(entry_date(line), i, line) for i, line in enumerate(lines) if _is_bullet(line)]
    bullets.sort(reverse=True)  # (date, index) is unique, so the line itself is never compared
    return [line for _, _, line in bullets]


def shared_excerpt(content: str) -> str:
    """The shared page as the index shows it: title, rules, then events newest first; markers stripped.
    Other (legacy, not yet migrated) sections follow unchanged."""
    head, sections = split_sections(content)
    order = {SHARED_RULES_SECTION: 0, SHARED_EVENTS_SECTION: 1}
    sections = sorted(sections, key=lambda s: order.get(s[0], 2))  # stable: legacy sections keep their order
    out = [line for line in head if line.strip()]
    for name, lines in sections:
        body = _newest_first(lines) if name == SHARED_EVENTS_SECTION else [line for line in lines if line.strip()]
        if body:
            out.append(f"## {name}")
            out.extend(body)
    return strip_markers("\n".join(out))


# ---------------------------------------------------------------------- per-person event cap (pure code)

def cap_shared_events(content: str, per_user: int = 5) -> tuple[str, list[str]]:
    """Keep an event of `## 近期事件` only while it is among the `per_user` newest (tag date, then line order)
    for ANY of the people in its marker; unmarked events share one pool of `per_user`.

    Returns (new content, removed lines in page order). Everything outside the events section, and the kept
    lines themselves, stay byte-for-byte; `per_user` <= 0 disables the cap.
    """
    if per_user <= 0:
        return content, []
    lines = content.splitlines()
    section = ""
    events: list[tuple[str, int]] = []  # (date, line index)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("## "):
            section = stripped[3:].strip()
        elif section == SHARED_EVENTS_SECTION and _is_bullet(line):
            events.append((entry_date(line), idx))

    kept: set[int] = set()
    counts: dict[int | None, int] = {}
    for _date, idx in sorted(events, reverse=True):
        owners: list[int | None] = list(marker_uids(lines[idx])) or [None]
        for owner in owners:
            if counts.get(owner, 0) < per_user:
                kept.add(idx)
        for owner in owners:
            counts[owner] = counts.get(owner, 0) + 1
    removed_idx = {idx for _, idx in events} - kept
    if not removed_idx:
        return content, []
    removed = [lines[i] for i in sorted(removed_idx)]
    new_lines = [line for i, line in enumerate(lines) if i not in removed_idx]
    return "\n".join(new_lines), removed


def append_to_archive(archive_content: str | None, removed: Sequence[str]) -> str:
    """The archive page with `removed` event lines appended (oldest first, markers kept for later counting)."""
    base = (archive_content or "").strip() or "# 共用記憶（較早）\n\n## 較早的事件"
    return base + "\n" + "\n".join(line.strip() for line in removed)


# ---------------------------------------------------------------------- the injected index

def build_memory_index(pages: Sequence[MemoryPage], budget: int, hint: str) -> str:
    """`<記憶索引>` body: everyone the persona knows (never cut), then the shared excerpt in what is left."""
    known = [line for p in pages if p.user_uid is not None and (line := first_line(p.content))]
    parts = []
    if known:
        parts.append("我認識的人：\n" + "\n".join(f"- {line}" for line in known))
    shared = next((p for p in pages if p.subject_key == SHARED_SUBJECT), None)
    if shared and (excerpt := shared_excerpt(shared.content)):
        remaining = budget - sum(len(p) + 1 for p in parts)
        if remaining >= _MIN_EXCERPT_CHARS:
            parts.append(truncate(excerpt, remaining, hint))
        else:
            parts.append(hint)
    return "\n".join(parts)


def render_speaker_memory(page: MemoryPage | None, name: str, budget: int, hint: str) -> str:
    """Depth-0 block for the current speaker's page."""
    if not page:
        return ""
    return f"<關於{name}的記憶>\n{truncate(strip_markers(page.content), budget, hint)}\n</關於{name}的記憶>"


def page_label(subject_key: str, user_name: str | None = None) -> str:
    """Human label for a page subject (search hits, WebUI)."""
    if subject_key == SHARED_SUBJECT:
        return "共用記憶頁"
    if subject_key == SHARED_ARCHIVE_SUBJECT:
        return "共用記憶（較早）"
    return f"{user_name}的記憶頁" if user_name else "記憶頁"
