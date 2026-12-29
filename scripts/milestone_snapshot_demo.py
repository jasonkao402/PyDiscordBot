"""Run with python -m scripts.milestone_snapshot_demo. No bot, configuration, or persistent database."""
from __future__ import annotations

import asyncio
import json
import tempfile
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from helper_func.milestone import SnapshotProject, SnapshotSettings, parse_milestone
from helper_func.milestone_db import MilestoneDatabase
from helper_func.milestone_snapshot import publish_snapshot
from persona_db.helper_func import TWTZ

KITE = SnapshotProject("kite-dev", "kite", "Paper Kite")
SAMPLE_TIME = datetime(2026, 12, 29, 20, tzinfo=TWTZ)


def _record(db: MilestoneDatabase, number: int, sent: datetime, state: str | None, *,
            source: str = "kite-dev", project_id: str = "kite") -> None:
    data = {
        "schema": "milestone.v1", "event_id": f"00000000-0000-4000-8000-{number:012d}",
        "project": source, "summary": "內部摘要 private-build", "announce": state is None,
        "created_at": "2024-01-01T08:00:00+08:00",
    }
    if state is not None:
        data.update(schema="milestone.v2", project_id=project_id, state=state)
    event = parse_milestone(f"```json\n{json.dumps(data)}\n```")
    snowflake = (int(sent.timestamp() * 1000) - 1420070400000) << 22
    db.record(event, snowflake, "private-machine")


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


async def demo(now: datetime = SAMPLE_TIME) -> list[dict]:
    """Synthetic timeline with a fixed clock for reproducible downstream fixtures."""
    with tempfile.TemporaryDirectory() as folder, closing(MilestoneDatabase(str(Path(folder, "demo.db")))) as db:
        target = Path(folder, "public", "snapshot.json")
        settings = SnapshotSettings(str(target), projects=(KITE,))
        yesterday = now - timedelta(days=1)
        _record(db, 1, yesterday, "完成離線驗證")
        _record(db, 2, yesterday + timedelta(minutes=1), "未核准", source="unlisted", project_id="hidden")
        _record(db, 3, yesterday + timedelta(minutes=2), "冒用代號", source="unlisted")
        _record(db, 4, yesterday + timedelta(minutes=3), None)
        await publish_snapshot(db, settings, now=now)
        first = _read(target)

        _record(db, 5, now - timedelta(minutes=5), "支援唯讀快照驗證流程")
        await publish_snapshot(db, settings, now=now)
        updated = _read(target)

        _record(db, 6, now - timedelta(minutes=4), None)
        _record(db, 5, now - timedelta(minutes=3), "支援唯讀快照驗證流程")
        await publish_snapshot(db, settings, now=now)
        repeated = _read(target)

        await publish_snapshot(db, SnapshotSettings(str(target)), now=now + timedelta(minutes=1))
        return [first, updated, repeated, _read(target)]


async def golden_fixtures() -> dict[str, dict]:
    _, updated, _, empty = await demo()
    _, expired, _, _ = await demo(datetime(2025, 1, 1, 10, tzinfo=TWTZ))
    return {"sample-snapshot.json": updated, "sample-snapshot-empty.json": empty,
            "sample-snapshot-expired.json": expired}


if __name__ == "__main__":
    labels = ("混合收件後", "核准專案更新 v2", "再收 v1 並重送 v2", "清空白名單")
    for label, snapshot in zip(labels, asyncio.run(demo()), strict=True):
        print(label)
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
