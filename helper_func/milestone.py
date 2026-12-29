"""Milestones, the parts that need neither Discord nor a database: settings, v1/v2 messages, the board text.

A milestone arrives as a webhook message whose whole content is one JSON object in a json code block:

    {"schema": "milestone.v1", "event_id": "<uuid-v4>", "project": "...", "summary": "...",
     "announce": false, "created_at": "2026-12-23T20:37:00+08:00"}

Any program may post that, so everything is checked again here. cog/milestones.py receives and publishes.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from helper_func.milestone_db import BoardRow

SCHEMA = "milestone.v1"
SCHEMA_V2 = "milestone.v2"
_V1_KEYS = {"schema", "event_id", "project", "summary", "announce", "created_at"}
_V2_KEYS = _V1_KEYS | {"project_id", "state"}
MAX_SUMMARY = 200
BOARD_LIMIT = 4000  # an embed description holds 4096

_CODE_BLOCK = re.compile(r"```json\n(.*)\n```", re.DOTALL)
_EVENT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-][0-9]{2}:[0-9]{2}(:[0-9]{2})?")
_UNSAFE = re.compile(r"[/\\]|<[@#]|@everyone|@here|\d{15,}", re.IGNORECASE)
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
    schema: str = SCHEMA
    project_id: str | None = None
    state: str | None = None


@dataclass(frozen=True)
class SnapshotProject:
    source_project: str
    project_id: str
    display_name: str


@dataclass(frozen=True)
class SnapshotSettings:
    output_path: str = ""
    ttl_hours: float = 24
    refresh_minutes: float = 60
    projects: tuple[SnapshotProject, ...] = ()


@dataclass
class MilestoneSettings:
    ingest_channel_id: int | None = None
    board_channel_id: int | None = None
    webhooks: dict[int, str] = field(default_factory=dict)  # webhook id -> machine name
    problems: list[str] = field(default_factory=list)
    snapshot: SnapshotSettings = SnapshotSettings()


def is_slug(value: object) -> bool:
    return isinstance(value, str) and _SLUG.fullmatch(value) is not None


def public_text(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 80 and value == value.strip()
            and value.isprintable() and not _UNSAFE.search(value))


def _snapshot_settings(section: object, problems: list[str]) -> SnapshotSettings:
    if not isinstance(section, dict):
        problems.append("[milestones.snapshot] 必須是表格")
        return SnapshotSettings()
    path = section.get("output_path", "")
    if not isinstance(path, str) or "\x00" in path or (path and not path.strip()):
        problems.append("[milestones.snapshot] output_path 必須是檔案路徑")
        return SnapshotSettings()
    ttl = section.get("ttl_hours", 24)
    refresh = section.get("refresh_minutes", 60)
    if (not all(type(n) in {int, float} and math.isfinite(n) and n > 0 for n in (ttl, refresh))
            or refresh >= ttl * 60):
        problems.append("[milestones.snapshot] ttl_hours 與 refresh_minutes 須為正數，續期間隔須短於有效期限")
        return SnapshotSettings()

    entries = section.get("projects", [])
    if not isinstance(entries, list):
        problems.append("[milestones.snapshot] projects 必須是清單")
        entries = []
    approved = {}
    seen = set()
    for index, entry in enumerate(entries):
        label = f"[milestones.snapshot.projects] 第 {index + 1} 筆"
        if not isinstance(entry, dict) or not is_slug(entry.get("project_id")) or not public_text(entry["project_id"]):
            problems.append(f"{label} project_id 不合法")
            continue
        project_id = entry["project_id"]
        if project_id in seen:
            problems.append(f"{label} project_id 重複，排除所有同代號映射")
            approved.pop(project_id, None)
            continue
        seen.add(project_id)
        if not is_slug(entry.get("source_project")) or not public_text(entry.get("display_name")):
            problems.append(f"{label} source_project 或 display_name 不合法")
            continue
        approved[project_id] = SnapshotProject(entry["source_project"], project_id, entry["display_name"])
    return SnapshotSettings(path, ttl, refresh, tuple(approved.values()))


def load_settings() -> MilestoneSettings:
    """[milestones] as it is now, so `/toml` applies at once. Whatever is wrong is left out and described in
    `problems` (without quoting values: someone may have pasted a webhook URL)."""
    # config_loader reads config.toml on import. Parsing and publishing must also work offline.
    from config_loader import config_toml  # ruff: ignore[import-outside-top-level]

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

    settings.snapshot = _snapshot_settings(section.get("snapshot", {}), settings.problems)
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


def unique_object(pairs: list[tuple[str, object]]) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        msg = "JSON 有重複鍵"
        raise MilestoneError(msg)
    return data


def parse_milestone(content: str) -> Milestone:
    """Decode the fenced object once. Only summary permits trimming."""
    block = _CODE_BLOCK.fullmatch(content.strip()) if isinstance(content, str) else None
    if block is None:
        msg = "內容不是單獨一個 json 程式碼區塊"
        raise MilestoneError(msg)
    try:
        data = json.loads(block[1], object_pairs_hook=unique_object)
    except MilestoneError:
        raise
    except (ValueError, RecursionError):
        msg = "程式碼區塊裡不是合格的 JSON"
        raise MilestoneError(msg) from None

    schema = data.get("schema") if isinstance(data, dict) else None
    if not isinstance(schema, str) or schema not in {SCHEMA, SCHEMA_V2}:
        msg = "未知的里程碑 schema"
        raise MilestoneError(msg)
    if data.keys() != (_V2_KEYS if schema == SCHEMA_V2 else _V1_KEYS):
        msg = "里程碑欄位缺漏或多餘"
        raise MilestoneError(msg)
    if not isinstance(data["event_id"], str) or not _EVENT_ID.fullmatch(data["event_id"]):
        msg = "event_id 必須是小寫標準 UUID v4"
        raise MilestoneError(msg)
    if not is_slug(data["project"]) or (schema == SCHEMA_V2 and not is_slug(data["project_id"])):
        msg = "project 與 project_id 必須是 1–40 字的小寫 slug"
        raise MilestoneError(msg)
    if schema == SCHEMA_V2 and not public_text(data["state"]):
        msg = "state 必須是 1–80 字的安全公開文字"
        raise MilestoneError(msg)
    if not isinstance(data["announce"], bool):
        msg = "announce 必須是 true / false"
        raise MilestoneError(msg)
    created_at = data["created_at"]
    if not isinstance(created_at, str) or not _TIMESTAMP.fullmatch(created_at):
        msg = "created_at 必須是含 UTC 偏移的 ISO 8601 時間"
        raise MilestoneError(msg)
    try:
        datetime.fromisoformat(created_at)
    except ValueError:
        msg = "created_at 日期時間或偏移無效"
        raise MilestoneError(msg) from None
    data["summary"] = _one_line(data, "summary", MAX_SUMMARY)
    return Milestone(**data)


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
