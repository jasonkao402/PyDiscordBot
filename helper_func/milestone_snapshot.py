"""Publish the public v2 projection. Only the cog's single sync worker advances versions."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from helper_func.milestone import is_slug, public_text, unique_object
from helper_func.milestone_db import sent_at
from persona_db.helper_func import TWTZ

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from typing import TextIO

    from helper_func.milestone import SnapshotSettings
    from helper_func.milestone_db import MilestoneDatabase

_LOG = logging.getLogger(__name__)
_ENVELOPE = {"schema_version", "grant_generation", "generated_at", "expires_at", "projects"}
_PROJECT = {"project_id", "display_name", "summary", "state", "as_of", "revision"}


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


def _safe_project(project_id: object, display_name: object, state: object) -> bool:
    return is_slug(project_id) and all(public_text(v) for v in (project_id, display_name, state))


def _validate(data: dict) -> None:
    """Allow only the fixed public fields, including on disk after the write."""
    error = "里程碑快照格式或公開欄位驗證失敗"
    if not isinstance(data, dict) or data.keys() != _ENVELOPE:
        raise ValueError(error)
    if (not _positive(data["schema_version"])
            or data["schema_version"] != 1 or not _positive(data["grant_generation"])
            or not isinstance(data["projects"], list)):
        raise ValueError(error)
    generated, expires = (datetime.fromisoformat(data[key]) for key in ("generated_at", "expires_at"))
    if (generated.tzinfo != TWTZ or expires.tzinfo != TWTZ or generated >= expires
            or generated.isoformat(timespec="seconds") != data["generated_at"]
            or expires.isoformat(timespec="seconds") != data["expires_at"]):
        raise ValueError(error)
    seen = set()
    for item in data["projects"]:
        if not isinstance(item, dict) or item.keys() != _PROJECT:
            raise ValueError(error)
        if (not _safe_project(item["project_id"], item["display_name"], item["state"])
                or item["project_id"] in seen or item["summary"] != item["state"]
                or not _positive(item["revision"]) or date.fromisoformat(item["as_of"]).isoformat() != item["as_of"]):
            raise ValueError(error)
        seen.add(item["project_id"])


def _projects(db: MilestoneDatabase, settings: SnapshotSettings) -> tuple[list[dict], list[tuple[str, int, str]]]:
    rows = []
    revisions = []
    for entry in settings.projects:
        candidate = db.latest_public(entry)
        if candidate is None:
            continue
        project_id, name, state = entry.project_id, entry.display_name, candidate.state
        if not _safe_project(project_id, name, state) or not _positive(candidate.message_id):
            _LOG.warning("略過里程碑快照候選，公開欄位或訊息時間不合法")
            continue
        as_of = sent_at(candidate.message_id).astimezone(TWTZ).date().isoformat()
        fingerprint = json.dumps([candidate.event_id, candidate.message_id, as_of, state, name])
        revision = db.next_revision(project_id, fingerprint)
        revisions.append((project_id, revision, fingerprint))
        rows.append((candidate.message_id, {
            "project_id": project_id, "display_name": name, "summary": state, "state": state,
            "as_of": as_of, "revision": revision,
        }))
    rows.sort(key=lambda row: (-row[0], row[1]["project_id"]))
    return [item for _, item in rows], revisions


@contextmanager
def _private_file(target: Path, db: MilestoneDatabase) -> Generator[TextIO]:
    if db.path and target.resolve() in {Path(f"{db.path}{suffix}") for suffix in ("", "-wal", "-shm", "-journal")}:
        msg = "快照路徑與里程碑資料庫衝突"
        raise ValueError(msg)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8", dir=target.parent, delete=False) as file:
        try:
            yield file
        finally:
            file.close()
            Path(file.name).unlink(missing_ok=True)


def _stage(file: TextIO, snapshot: dict) -> None:
    with file:
        json.dump(snapshot, file, ensure_ascii=False, indent=2)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())
        file.seek(0)
        persisted = json.load(file, object_pairs_hook=unique_object)
        _validate(persisted)
        if persisted != snapshot:
            msg = "里程碑快照寫入後內容不一致"
            raise ValueError(msg)


async def publish_snapshot(db: MilestoneDatabase, settings: SnapshotSettings, *, now: datetime | None = None,
                           still_current: Callable[[], bool] | None = None) -> None:
    """Keep slow file I/O off the event loop and outside the SQLite write transaction."""
    if not settings.output_path:
        return
    target = Path(settings.output_path)
    generated = (now or datetime.now(TWTZ)).astimezone(TWTZ).replace(microsecond=0)
    grant = db.next_grant(settings.projects)
    projects, revisions = _projects(db, settings)
    snapshot = {
        "schema_version": 1,
        "grant_generation": grant[0],
        "generated_at": generated.isoformat(),
        "expires_at": (generated + timedelta(hours=settings.ttl_hours)).isoformat(timespec="seconds"),
        "projects": projects,
    }
    with _private_file(target, db) as file:
        write = asyncio.create_task(asyncio.to_thread(_stage, file, snapshot))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # On Windows an open file cannot be unlinked during cog unload.
            await write
            raise
        if still_current is not None and not still_current():
            return  # /toml superseded this publication while the file was being written
        db.commit_publication(grant, revisions, Path(file.name), target)
