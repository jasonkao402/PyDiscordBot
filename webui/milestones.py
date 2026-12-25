"""Milestones page: what cog/milestones.py has stored. Read-only, and works while the bot is off."""
from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Query

from config_loader import cfg
from helper_func.long_term_memory import MemoryDoc, MemoryRetriever
from helper_func.milestone_db import read_milestones, sent_at
from persona_db.helper_func import TWTZ
from webui.deps import RuntimeDep

if TYPE_CHECKING:
    from helper_func.milestone_db import MilestoneOverview, StoredMilestone
    from webui.runtime import WebRuntime

router = APIRouter(prefix="/api/milestones")

LIMIT = 200
SEARCH_LIMIT = 20


def _time(message_id: int) -> str:
    return sent_at(message_id).astimezone(TWTZ).isoformat(timespec="seconds")


def _serialize(m: StoredMilestone) -> dict:
    return {"message_id": str(m.message_id), "project": m.project, "summary": m.summary, "machine": m.machine,
            "sent_at": _time(m.message_id)}


def _read(runtime: WebRuntime, project: str | None, limit: int) -> tuple[MilestoneOverview | None, dict]:
    """The milestones, and the `status` / `error` to answer with: ok | missing (no database yet) | unreadable."""
    try:
        overview = read_milestones(runtime.milestones_db, project=project, limit=limit)
    except sqlite3.Error as e:
        return None, {"status": "unreadable", "error": str(e)}
    return overview, {"status": "ok" if overview else "missing", "error": None}


@router.get("")
async def list_milestones(runtime: RuntimeDep, project: str | None = None) -> dict:
    overview, answer = _read(runtime, project, LIMIT)
    return {
        **answer,
        "projects": [{"project": p.project, "count": p.count, "last_at": _time(p.message_id)}
                     for p in overview.projects] if overview else [],
        "items": [_serialize(m) for m in overview.items] if overview else [],
        "limit": LIMIT,
    }


@router.get("/search")
async def search_milestones(runtime: RuntimeDep, q: Annotated[str, Query(min_length=1, max_length=200)]) -> dict:
    """A preview: personas can't search milestones yet, so this ranks milestones alone, with search_memory's ranking."""
    overview, answer = _read(runtime, None, -1)
    items = overview.items if overview else []
    docs = [MemoryDoc(str(i), "milestone", f"{m.project}：{m.summary}", _time(m.message_id)[:10], "里程碑", body=m.summary)
            for i, m in enumerate(items)]
    retriever = MemoryRetriever(None, rrf_k=int(cfg("memory", "rrf_k", 60)))  # search() only uses the docs it is given
    hits = retriever.search(docs, q.strip(), top_k=SEARCH_LIMIT)
    return {
        **answer,
        "total": len(items),
        "hits": [{**_serialize(items[int(h.doc.doc_id)]), "score": round(h.score, 5)} for h in hits],
        "limit": SEARCH_LIMIT,
    }
