"""Milestones page: what cog/milestones.py has stored. Read-only, and works while the bot is off."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter

from helper_func.milestone_db import read_milestones, sent_at
from persona_db.helper_func import TWTZ
from webui.deps import RuntimeDep

router = APIRouter(prefix="/api/milestones")

LIMIT = 200


def _time(message_id: int) -> str:
    return sent_at(message_id).astimezone(TWTZ).isoformat(timespec="seconds")


@router.get("")
async def list_milestones(runtime: RuntimeDep, project: str | None = None) -> dict:
    """`status`: ok | missing (no database yet) | unreadable."""
    error = None
    try:
        overview = read_milestones(runtime.milestones_db, project=project, limit=LIMIT)
    except sqlite3.Error as e:
        overview, error = None, str(e)
    if overview is None:
        return {"status": "unreadable" if error else "missing", "error": error, "projects": [], "items": [],
                "limit": LIMIT}
    return {
        "status": "ok",
        "error": None,
        "projects": [{"project": p.project, "count": p.count, "last_at": _time(p.message_id)}
                     for p in overview.projects],
        "items": [{"message_id": str(m.message_id), "project": m.project, "summary": m.summary, "machine": m.machine,
                   "sent_at": _time(m.message_id)} for m in overview.items],
        "limit": LIMIT,
    }
