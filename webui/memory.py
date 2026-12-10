"""Views and editor for each persona's long-term memory: pages (+ version history & edits), notes, dream status,
and a search probe that runs the production search_memory. GET endpoints never write to the database."""
from __future__ import annotations

import difflib
import itertools
from dataclasses import replace as dc_replace
from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from config_loader import cfg
from helper_func.long_term_memory import format_hits
from helper_func.memory_page_format import SHARED_RULES_SECTION, SHARED_RULES_SOFT_LIMIT, count_section_entries
from helper_func.prompt_preset import build_layout_segments, volatile_placeholders
from helper_func.utilFunc import UserDict
from persona_db.DatabaseModels import (
    NOTE_INTEGRATED,
    NOTE_PENDING,
    NOTE_REJECTED,
    SHARED_ARCHIVE_SUBJECT,
    SHARED_SUBJECT,
)
from persona_db.PersonaDatabase import PageConflictError
from webui.deps import StateDep, require_same_origin

if TYPE_CHECKING:
    from helper_func.chat_context_manager import ChatContextManager
    from persona_db.DatabaseModels import MemoryNote, MemoryPage, Persona

router = APIRouter(prefix="/api/memory")
write_router = APIRouter(dependencies=[Depends(require_same_origin)])

NOTE_LIMIT = 300
NOTE_STATUSES = (NOTE_PENDING, NOTE_INTEGRATED, NOTE_REJECTED)
DIFF_CAP = 8000
MAX_PAGE_EDIT_CHARS = 20000
MAX_NOTE_EDIT_CHARS = 2000


class PageEdit(BaseModel):
    content: str = Field(min_length=1, max_length=MAX_PAGE_EDIT_CHARS)
    expected_version: int = Field(ge=1)


class NoteEdit(BaseModel):
    content: str | None = Field(default=None, min_length=1, max_length=MAX_NOTE_EDIT_CHARS)
    status: Literal["pending", "rejected"] | None = None
    reason: str | None = Field(default=None, max_length=300)


class InteractionEdit(BaseModel):
    user_prompt: str | None = Field(default=None, max_length=MAX_PAGE_EDIT_CHARS)
    main_content: str | None = Field(default=None, max_length=MAX_PAGE_EDIT_CHARS)


class PersonaEdit(BaseModel):
    persona_name: str | None = Field(default=None, min_length=1, max_length=120)
    content: str | None = Field(default=None, min_length=1, max_length=40000)


class PromptPreviewRequest(BaseModel):
    persona_name: str | None = Field(default=None, max_length=120)
    content: str | None = Field(default=None, max_length=40000)
    speaker_uid: str | None = Field(default=None, pattern=r"^\d{1,20}$")
    sample_message: str = Field(default="你好呀，最近過得怎麼樣？", max_length=2000)


def _persona_or_404(state: ChatContextManager, pid: int) -> Persona:
    persona = state.db.get_persona_no_check(pid)
    if persona is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"no persona #{pid}")
    return persona


def _note_counts(state: ChatContextManager, pid: int) -> dict[str, int]:
    counts = state.db.count_memory_notes(pid)
    return {s: counts.get(s, 0) for s in NOTE_STATUSES}


def _page_label(state: ChatContextManager, page: MemoryPage) -> str:
    if page.subject_key == SHARED_SUBJECT:
        return "共用（頻道）"
    if page.subject_key == SHARED_ARCHIVE_SUBJECT:
        return "共用（較早的事件，只供搜尋）"
    return state.user_name(page.user_uid or 0)


def _uid(value: int | None) -> str | None:
    return None if value is None else str(value)  # Discord ids exceed 2^53: JS numbers would round them


def _serialize_page(page: MemoryPage, label: str) -> dict:
    return {
        "page_uid": page.page_uid,
        "subject_key": page.subject_key,
        "label": label,
        "user_uid": _uid(page.user_uid),
        "version": page.version,
        "created_at": page.created_at,
        "updated_at": page.updated_at,
        "content": page.content,
        "sources": len(page.source_msg_uids),
        # the shared page's curated tier is never trimmed by code: the dashboard flags it above the soft limit
        "rules_entries": (count_section_entries(page.content, SHARED_RULES_SECTION)
                          if page.subject_key == SHARED_SUBJECT else None),
        "rules_limit": SHARED_RULES_SOFT_LIMIT,
    }


def _serialize_note(state: ChatContextManager, note: MemoryNote) -> dict:
    return {
        "note_uid": note.note_uid,
        "user_uid": _uid(note.user_uid),
        "user_name": state.user_name(note.user_uid) if note.user_uid is not None else None,
        "content": note.content,
        "status": note.status,
        "reason": note.verdict_reason,
        "created_at": note.created_at,
        "source_msg_uid": _uid(note.source_msg_uid),
    }


def _serialize_persona(persona: Persona) -> dict:
    return {
        "uid": persona.uid,
        "name": persona.persona_name,
        "content": persona.content,
        "owner_uid": _uid(persona.owner_uid),
        "is_public": bool(persona.is_public),
        "updated_at": persona.updated_at,
        "volatile_placeholders": volatile_placeholders(persona.content),
    }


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
        "reply_mode": state.db.get_persona_flow(p.uid)[0],
        "proactive": state.db.get_persona_flow(p.uid)[1],
    } for p in state.db.list_all_personas()]


@router.get("/personas/{pid}")
async def persona_memory(pid: int, state: StateDep) -> dict:
    persona = _persona_or_404(state, pid)
    labelled = [(page, _page_label(state, page)) for page in state.db.list_memory_pages(pid)]
    shared_first = {SHARED_SUBJECT: 0, SHARED_ARCHIVE_SUBJECT: 1}
    labelled.sort(key=lambda item: (shared_first.get(item[0].subject_key, 2), item[1].casefold()))
    notes = state.db.list_memory_notes(pid, limit=NOTE_LIMIT, newest_first=True)
    speakers = state.db.list_users_for_persona(pid, limit=30)
    return {
        "persona": _serialize_persona(persona),
        "memory_index": state.memory_index(persona),  # the memory part of every request's system prompt
        "page_chars": int(cfg("memory", "page_chars", 1500)),
        "dream": state.dream_status(pid),
        "pages": list(itertools.starmap(_serialize_page, labelled)),
        "note_counts": _note_counts(state, pid),
        "note_limit": NOTE_LIMIT,
        "notes": [_serialize_note(state, n) for n in notes],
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
    serialized_hits = []
    for h in hits:
        item: dict = {
            "kind": h.doc.kind,
            "label": h.doc.label,
            "date": h.doc.date,
            "who": h.doc.who,
            "topic": h.doc.topic,
            "score": round(h.score, 5),
            "text": h.doc.text,
        }
        if h.doc.kind == "transcript" and h.doc.doc_id.startswith("msg:"):
            msg_uid_str = h.doc.doc_id.removeprefix("msg:")
            if msg_uid_str.isdigit():
                ci = state.db.get_chat_interaction(int(msg_uid_str))
                if ci is not None and ci.persona_uid == pid:
                    item["msg_uid"] = msg_uid_str
                    item["user_prompt"] = ci.user_prompt
                    item["main_content"] = ci.main_content
        serialized_hits.append(item)
    return {
        "query": q.strip(),
        "speaker": speaker,
        "k": k,
        "hits": serialized_hits,
        "formatted": format_hits(hits),  # exactly the tool result the model reads
    }


@write_router.put("/personas/{pid}/pages/{page_uid}")
async def update_page(pid: int, page_uid: int, body: PageEdit, state: StateDep) -> dict:
    """Save a manual edit to a memory page (archives the prior version, checks optimistic lock)."""
    _persona_or_404(state, pid)
    if not body.content.strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="page content cannot be blank")
    try:
        updated = state.db.update_memory_page(pid, page_uid, body.content, body.expected_version)
    except PageConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(e)) from e
    if updated is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"persona #{pid} has no page {page_uid}")
    return _serialize_page(updated, _page_label(state, updated))


@write_router.delete("/personas/{pid}/pages/{page_uid}")
async def delete_page(
    pid: int,
    page_uid: int,
    state: StateDep,
    expected_version: Annotated[int, Query(ge=1)],
) -> dict:
    """Delete a memory page and its version history (checks optimistic lock)."""
    _persona_or_404(state, pid)
    try:
        deleted = state.db.delete_memory_page(pid, page_uid, expected_version)
    except PageConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(e)) from e
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"persona #{pid} has no page {page_uid}")
    return {"deleted": True, "page_uid": page_uid}


@write_router.patch("/personas/{pid}/notes/{note_uid}")
async def update_note(pid: int, note_uid: int, body: NoteEdit, state: StateDep) -> dict:
    """Edit a pending/rejected note's content or toggle its status between pending and rejected."""
    _persona_or_404(state, pid)
    if body.content is None and body.status is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="provide content or status")
    if body.content is not None and not body.content.strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="note content cannot be blank")
    existing = state.db.get_memory_note(note_uid)
    if existing is None or existing.persona_uid != pid:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"persona #{pid} has no note {note_uid}")
    if existing.status == NOTE_INTEGRATED:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="integrated notes are read-only")
    reason = body.reason
    if body.status == NOTE_REJECTED and reason is None:
        reason = "手動退回"
    elif body.status == NOTE_PENDING and reason is None:
        reason = None
    updated = state.db.update_memory_note(pid, note_uid, content=body.content, status=body.status, reason=reason)
    assert updated is not None
    return _serialize_note(state, updated)


@write_router.delete("/personas/{pid}/notes/{note_uid}")
async def delete_note(pid: int, note_uid: int, state: StateDep) -> dict:
    """Delete a pending or rejected note."""
    _persona_or_404(state, pid)
    existing = state.db.get_memory_note(note_uid)
    if existing is None or existing.persona_uid != pid:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"persona #{pid} has no note {note_uid}")
    if existing.status == NOTE_INTEGRATED:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="integrated notes are read-only")
    state.db.delete_memory_note(pid, note_uid)
    return {"deleted": True, "note_uid": note_uid}


@write_router.patch("/personas/{pid}/interactions/{msg_uid}")
async def update_interaction(pid: int, msg_uid: int, body: InteractionEdit, state: StateDep) -> dict:
    """Clean/edit a stored chat transcript turn (user_prompt and/or main_content)."""
    _persona_or_404(state, pid)
    if body.user_prompt is None and body.main_content is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="provide user_prompt or main_content")
    if body.main_content is not None and not body.main_content.strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="main_content cannot be blank")
    ci = state.db.get_chat_interaction(msg_uid)
    if ci is None or ci.persona_uid != pid:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"persona #{pid} has no interaction {msg_uid}")
    updates: dict[str, str] = {}
    if body.user_prompt is not None:
        updates["user_prompt"] = body.user_prompt.strip()
    if body.main_content is not None:
        updates["main_content"] = body.main_content.strip()
    state.db.update_chat_interaction(msg_uid, **updates)
    updated = state.db.get_chat_interaction(msg_uid)
    assert updated is not None
    return {
        "msg_uid": str(updated.msg_uid),
        "user_prompt": updated.user_prompt,
        "main_content": updated.main_content,
        "created_at": updated.created_at,
        "is_memorized": updated.is_memorized,
    }


@write_router.delete("/personas/{pid}/interactions/{msg_uid}")
async def delete_interaction(pid: int, msg_uid: int, state: StateDep) -> dict:
    """Delete a stored chat transcript turn and any pending notes it produced."""
    _persona_or_404(state, pid)
    ci = state.db.get_chat_interaction(msg_uid)
    if ci is None or ci.persona_uid != pid:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"persona #{pid} has no interaction {msg_uid}")
    _deleted, notes_deleted, _was_consolidated = state.db.revert_chat_interaction(msg_uid)
    return {"deleted": True, "msg_uid": str(msg_uid), "notes_deleted": notes_deleted}


@write_router.patch("/personas/{pid}")
async def update_persona(pid: int, body: PersonaEdit, state: StateDep) -> dict:
    """Update a persona's name and/or system card content from the admin dashboard."""
    _persona_or_404(state, pid)
    if body.persona_name is None and body.content is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="provide persona_name or content")
    updates: dict[str, str] = {}
    if body.persona_name is not None:
        name = body.persona_name.strip()
        if not name:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="persona_name cannot be blank")
        updates["persona_name"] = name
    if body.content is not None:
        content = body.content.strip()
        if not content:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="content cannot be blank")
        updates["content"] = content
    updated = state.db.admin_update_persona(pid, **updates)
    if updated is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"no persona #{pid}")
    if hasattr(state, "persona_cache") and pid in state.persona_cache:
        state.persona_cache[pid] = updated
    return {"persona": _serialize_persona(updated), "memory_index": state.memory_index(updated)}


@router.post("/personas/{pid}/preview_prompt")
async def preview_prompt(pid: int, body: PromptPreviewRequest, state: StateDep) -> dict:
    """Read-only preview of the exact message structure (sys / history / user + prompt_preset segments)."""
    saved = _persona_or_404(state, pid)
    draft = dc_replace(
        saved,
        persona_name=(body.persona_name.strip() if body.persona_name and body.persona_name.strip() else saved.persona_name),
        content=(body.content if body.content is not None else saved.content),
    )
    if body.speaker_uid:
        uid = int(body.speaker_uid)
        db_user = state.db.get_discord_user(uid)
        name = state.user_name(uid)
        descr = db_user.descr if (db_user and db_user.descr and db_user.descr != "None") else None
        user_dict = UserDict(uid=uid, name=name, preferred_name=name, descr=descr)
    else:
        user_dict = UserDict(uid=0, name="preview_user", preferred_name="預覽使用者")

    memory_index = state.memory_index(draft)
    speaker_memory = state.speaker_memory(draft, user_dict) if user_dict.uid else ""
    sys_segments, depth0_segments = build_layout_segments(
        draft, user_dict, memory_index=memory_index, speaker_memory=speaker_memory,
    )
    sys_chars = sum(len(s["content"]) for s in sys_segments)
    messages: list[dict] = [{
        "role": "sys",
        "label": "System Prompt（可快取前綴）",
        "chars": sys_chars,
        "segments": sys_segments,
    }]

    limit = int(cfg("llm_model", "detail_memory_range", 14))
    history_rows = state.db.list_recent_chat_interactions(pid, limit, state.db.get_session_reset(pid))
    for ci in history_rows:
        if not (ci.user_prompt and ci.main_content):
            continue
        who = ci.user_display_name or state.user_name(ci.user_uid)
        stamp = (ci.created_at or "")[:16].replace("T", " ")
        # same as LLMAPI.expand_chat_interaction_to_messages: batches and proactive turns are shown as stored
        raw = ci.raw_prompt or not ci.user_display_name
        user_text = ci.user_prompt if raw else f"{ci.user_display_name} said {ci.user_prompt}"
        messages.extend((
            {
                "role": "user",
                "label": f"歷史對話 · {who}",
                "chars": len(user_text),
                "segments": [{"tag": "history", "label": f"{who} · {stamp}", "content": user_text}],
            },
            {
                "role": "bot",
                "label": f"歷史回覆 · {draft.persona_name}",
                "chars": len(ci.main_content),
                "segments": [{"tag": "history", "label": f"{draft.persona_name} · {stamp}", "content": ci.main_content}],
            },
        ))

    sample_text = f"{user_dict.effective_name} said {body.sample_message}"
    latest_segments = [
        *depth0_segments,
        {"tag": "user_message", "label": "使用者最新訊息", "content": sample_text},
    ]
    messages.append({
        "role": "user",
        "label": f"最新訊息（{user_dict.effective_name}，含 depth0）",
        "chars": sum(len(s["content"]) for s in latest_segments),
        "segments": latest_segments,
    })

    return {
        "persona_name": draft.persona_name,
        "speaker_name": user_dict.effective_name,
        "volatile_placeholders": volatile_placeholders(draft.content),
        "history_turns": len(history_rows),
        "total_chars": sum(m["chars"] for m in messages),
        "messages": messages,
    }


router.include_router(write_router)
