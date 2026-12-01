"""Read-only views of each persona's long-term memory: pages (+ version history), notes, dream status, and a
search probe that runs the production search_memory. Nothing here writes to the database."""
from __future__ import annotations

import difflib
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, HTTPException, Query, status

from helper_func.long_term_memory import format_hits
from persona_db.DatabaseModels import NOTE_INTEGRATED, NOTE_PENDING, NOTE_REJECTED, SHARED_SUBJECT
from webui.deps import StateDep

if TYPE_CHECKING:
    from helper_func.chat_context_manager import ChatContextManager
    from persona_db.DatabaseModels import MemoryPage, Persona

router = APIRouter(prefix="/api/memory")

NOTE_LIMIT = 300
NOTE_STATUSES = (NOTE_PENDING, NOTE_INTEGRATED, NOTE_REJECTED)
DIFF_CAP = 8000


def _persona_or_404(state: ChatContextManager, pid: int) -> Persona:
    persona = state.db.get_persona_no_check(pid)
    if persona is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"no persona #{pid}")
    return persona


def _note_counts(state: ChatContextManager, pid: int) -> dict[str, int]:
    counts = state.db.count_memory_notes(pid)
    return {s: counts.get(s, 0) for s in NOTE_STATUSES}


def _page_label(state: ChatContextManager, page: MemoryPage) -> str:
    return "共用（頻道）" if page.subject_key == SHARED_SUBJECT else state.user_name(page.user_uid or 0)


def _uid(value: int | None) -> str | None:
    return None if value is None else str(value)  # Discord ids exceed 2^53: JS numbers would round them


@router.get("/personas")
async def list_personas(state: StateDep) -> list[dict]:
    return [{
        "uid": p.uid,
        "name": p.persona_name,
        "owner_uid": _uid(p.owner_uid),
        "is_public": bool(p.is_public),
        "pages": len(state.db.list_memory_pages(p.uid)),
        "notes": _note_counts(state, p.uid),
        "dream": state.dream_status(p.uid),
        "last_interaction": p.last_interaction_recv_at,
    } for p in state.db.list_all_personas()]


@router.get("/personas/{pid}")
async def persona_memory(pid: int, state: StateDep) -> dict:
    persona = _persona_or_404(state, pid)
    labelled = [(page, _page_label(state, page)) for page in state.db.list_memory_pages(pid)]
    labelled.sort(key=lambda item: (item[0].subject_key != SHARED_SUBJECT, item[1].casefold()))
    notes = state.db.list_memory_notes(pid, limit=NOTE_LIMIT, newest_first=True)
    speakers = state.db.list_users_for_persona(pid, limit=30)
    return {
        "persona": {"uid": persona.uid, "name": persona.persona_name, "owner_uid": _uid(persona.owner_uid)},
        "memory_index": state.memory_index(persona),  # the memory part of every request's system prompt
        "dream": state.dream_status(pid),
        "pages": [{
            "page_uid": page.page_uid,
            "subject_key": page.subject_key,
            "label": label,
            "user_uid": _uid(page.user_uid),
            "version": page.version,
            "created_at": page.created_at,
            "updated_at": page.updated_at,
            "content": page.content,
            "sources": len(page.source_msg_uids),
        } for page, label in labelled],
        "note_counts": _note_counts(state, pid),
        "note_limit": NOTE_LIMIT,
        "notes": [{
            "note_uid": n.note_uid,
            "user_uid": _uid(n.user_uid),
            "user_name": state.user_name(n.user_uid) if n.user_uid is not None else None,
            "content": n.content,
            "status": n.status,
            "reason": n.verdict_reason,
            "created_at": n.created_at,
            "source_msg_uid": _uid(n.source_msg_uid),
        } for n in notes],
        "speakers": [{"uid": _uid(uid), "name": state.user_name(uid)} for uid in speakers],
    }


@router.get("/personas/{pid}/pages/{page_uid}/history")
async def page_history(pid: int, page_uid: int, state: StateDep) -> list[dict]:
    """Every version of one page, newest first, each with a diff against the version before it."""
    _persona_or_404(state, pid)
    page = next((p for p in state.db.list_memory_pages(pid) if p.page_uid == page_uid), None)
    if page is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"persona #{pid} has no page {page_uid}")
    versions = [(page.version, page.updated_at, page.content), *state.db.list_memory_page_history(page_uid)]
    out = []
    for i, (version, updated_at, content) in enumerate(versions):
        older = versions[i + 1] if i + 1 < len(versions) else None
        diff = ""
        if older is not None:
            diff = "\n".join(difflib.unified_diff(older[2].splitlines(), content.splitlines(),
                                                  f"v{older[0]}", f"v{version}", n=1, lineterm=""))
        out.append({"version": version, "updated_at": updated_at, "content": content, "diff": diff[:DIFF_CAP],
                    "current": i == 0})
    return out


@router.get("/personas/{pid}/search")
async def search(
    pid: int,
    state: StateDep,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    speaker_uid: Annotated[str | None, Query(pattern=r"^\d{1,20}$")] = None,
    k: Annotated[int | None, Query(ge=1, le=20)] = None,
) -> dict:
    """The persona's search_memory tool, as the model would call it. k = None uses the production top-k."""
    persona = _persona_or_404(state, pid)
    state.ensure_session(pid)  # like a real turn: turns already in the session (and the prompt) are not searched
    speaker = state.user_name(int(speaker_uid)) if speaker_uid else None
    hits = state.search_memory(persona, q.strip(), speaker, top_k=k)
    return {
        "query": q.strip(),
        "speaker": speaker,
        "k": k,
        "hits": [{
            "kind": h.doc.kind,
            "label": h.doc.label,
            "date": h.doc.date,
            "who": h.doc.who,
            "topic": h.doc.topic,
            "score": round(h.score, 5),
            "text": h.doc.text,
        } for h in hits],
        "formatted": format_hits(hits),  # exactly the tool result the model reads
    }
