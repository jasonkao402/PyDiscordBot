"""Milestones, the parts that need neither Discord nor a database: settings, the milestone.v1 message, the board text.

A milestone arrives as a webhook message whose whole content is one JSON object in a json code block:

    {"schema": "milestone.v1", "event_id": "<uuid-v4>", "project": "...", "summary": "...",
     "announce": false, "created_at": "2026-12-23T20:37:00+08:00"}

Any program may post that, so everything is checked again here. cog/milestones.py receives and publishes.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from config_loader import config_toml

if TYPE_CHECKING:
    from helper_func.milestone_db import BoardRow

SCHEMA = "milestone.v1"
MAX_PROJECT = 60
MAX_SUMMARY = 200
BOARD_LIMIT = 4000  # an embed description holds 4096

_CODE_BLOCK = re.compile(r"```json\s(.*)```", re.DOTALL)
_MARKDOWN = re.compile(r"[\\*_~|`<\[\]()]")  # what Discord reads in the middle of a line


class MilestoneError(ValueError):
    """Why a message is not a milestone. The text is safe to print: it never quotes the message."""


@dataclass(frozen=True)
class Milestone:
    event_id: str
    project: str
    summary: str
    announce: bool
    created_at: str  # written by the sender: for reference only, never used to order or to expire


@dataclass
class MilestoneSettings:
    ingest_channel_id: int | None = None
    board_channel_id: int | None = None
    webhooks: dict[int, str] = field(default_factory=dict)  # webhook id -> machine name
    problems: list[str] = field(default_factory=list)


def load_settings() -> MilestoneSettings:
    """[milestones] as it is now, so `/toml` applies at once. Whatever is wrong is left out and described in
    `problems` (without quoting values: someone may have pasted a webhook URL)."""
    settings = MilestoneSettings()
    section = config_toml.get("milestones")
    if not isinstance(section, dict):
        settings.problems.append("config.toml 沒有 [milestones]，里程碑功能不會運作（格式見 config_example.toml）")
        return settings

    def channel_id(key: str) -> int | None:
        value = section.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
        settings.problems.append(f"[milestones] {key} 沒有設定，或不是頻道 ID（要是正整數，不加引號）")
        return None

    settings.ingest_channel_id = channel_id("ingest_channel_id")
    settings.board_channel_id = channel_id("board_channel_id")

    webhooks = section.get("webhooks")
    for key, name in (webhooks if isinstance(webhooks, dict) else {}).items():
        if key.isascii() and key.isdigit() and isinstance(name, str):
            settings.webhooks[int(key)] = name
        else:
            settings.problems.append('[milestones.webhooks] 有一行格式不對，要寫成 "webhook ID" = "機器名稱"（不是網址）')
    if not settings.webhooks:
        settings.problems.append("[milestones.webhooks] 是空的，不會收任何里程碑；送一筆到收件頻道，這裡會印出 webhook ID")
    return settings


def _one_line(data: dict, key: str, limit: int) -> str:
    text = data.get(key)
    if not isinstance(text, str):
        msg = f"缺少 {key}，或它不是文字"
        raise MilestoneError(msg)
    text = text.strip()
    if not text or not text.isprintable():  # a newline is not printable; same rule as the sender
        msg = f"{key} 必須是一行文字，不能是空的，也不能有控制字元"
        raise MilestoneError(msg)
    if len(text) > limit:
        msg = f"{key} 最多 {limit} 字，收到 {len(text)} 字"
        raise MilestoneError(msg)
    if "://" in text:
        msg = f"{key} 不能有網址"
        raise MilestoneError(msg)
    return text


def parse_milestone(content: str) -> Milestone:
    """The milestone in a message, or MilestoneError with the reason."""
    block = _CODE_BLOCK.fullmatch(content.strip())
    if block is None:
        msg = "內容不是單獨一個 json 程式碼區塊"
        raise MilestoneError(msg)
    try:
        data = json.loads(block[1])
    except (ValueError, RecursionError):
        msg = "程式碼區塊裡不是合格的 JSON"
        raise MilestoneError(msg) from None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        msg = f"schema 不是 {SCHEMA}"
        raise MilestoneError(msg)

    try:
        event_id = uuid.UUID(data.get("event_id"))
    except (ValueError, TypeError, AttributeError):
        event_id = None
    if event_id is None or event_id.version != 4:
        msg = "缺少 event_id，或它不是 uuid-v4"
        raise MilestoneError(msg)

    announce = data.get("announce")
    if not isinstance(announce, bool):
        msg = "缺少 announce，或它不是 true / false"
        raise MilestoneError(msg)

    created_at = data.get("created_at")
    try:
        datetime.fromisoformat(created_at)
    except (ValueError, TypeError):
        msg = "缺少 created_at，或它不是 ISO 8601 時間"
        raise MilestoneError(msg) from None

    return Milestone(str(event_id), _one_line(data, "project", MAX_PROJECT), _one_line(data, "summary", MAX_SUMMARY),
                     announce, created_at)


def plain(text: str) -> str:
    """One line of untrusted text that Discord shows as typed. Never put it at the start of a line, where `#`,
    `-` or `>` would mean something. Sending with AllowedMentions.none() is what stops the notifications; this only
    keeps mentions from being drawn as mentions."""
    return _MARKDOWN.sub(r"\\\g<0>", text).replace("@", "@\u200b")


def _length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2  # an emoji may count as two, so count it as two


def render_board(rows: list[BoardRow], limit: int = BOARD_LIMIT) -> str:
    """The board text, newest project first. The oldest projects are left out when it gets too long."""
    entries: list[str] = []
    used = 0
    for index, row in enumerate(rows):
        entry = f"**{plain(row.project)}** · {row.date}\n↳ {plain(row.summary)}"
        rest = len(rows) - index
        note = f"…還有 {rest} 個較舊的專案沒有列出"
        # keep room for the note, unless this is the last entry and no note is needed
        room = limit - used - (0 if rest == 1 else _length(note) + 2)
        if _length(entry) > room:
            entries.append(note)
            break
        entries.append(entry)
        used += _length(entry) + 2
    return "\n\n".join(entries)


def render_announcement(project: str, summary: str) -> str:
    return f"🎉 **{plain(project)}** 有新的里程碑\n↳ {plain(summary)}"
