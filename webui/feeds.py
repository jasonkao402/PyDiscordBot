"""RSS page: browse and curate the stored news items. The feeds themselves stay in config.toml ([[rss.feed]]).

Personas read the same rows on every search, so a change counts from their next search on.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING, Annotated, Literal, NoReturn
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

from config_loader import cfg
from helper_func.rss_feed import SUMMARY_CHARS, TITLE_CHARS, feed_configs
from persona_db.FeedRepository import MANUAL_GUID
from webui.deps import StateDep, require_same_origin

if TYPE_CHECKING:
    from persona_db.FeedRepository import FeedItem

router = APIRouter(prefix="/api/feeds")
write_router = APIRouter(dependencies=[Depends(require_same_origin)])

PAGE_SIZE = 100
LINK_CHARS = 1000


class NewItem(BaseModel):
    feed_name: str
    title: str
    summary: str = ""
    link: str = ""
    date: str = ""  # YYYY-MM-DD, or empty for "no date"


class ItemEdit(BaseModel):
    """Only the fields that change."""

    title: str | None = None
    summary: str | None = None
    link: str | None = None
    date: str | None = None
    state: Literal["active", "expired"] | None = None


def _refuse(detail: str) -> NoReturn:
    raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def _text(value: str, name: str, limit: int) -> str:
    text = " ".join(value.split())  # one line, like fetched items: search results are a list with one line per hit
    length = len(text.removesuffix("…"))  # a clipped fetched text is the limit plus "…"
    if length > limit:
        _refuse(f"{name}最多 {limit} 字，現在 {length} 字")
    return text


def _title(value: str) -> str:
    title = _text(value, "標題", TITLE_CHARS)
    if not title:
        _refuse("標題不能空白")
    return title


def _link(value: str) -> str:
    link = value.strip()
    if not link:
        return ""
    if len(link) > LINK_CHARS:
        _refuse(f"連結最多 {LINK_CHARS} 字，現在 {len(link)} 字")
    try:
        parts = urlsplit(link)
        good = parts.scheme in {"http", "https"} and bool(parts.hostname) and len(link.split()) == 1
    except ValueError:
        good = False
    if not good:
        _refuse("連結必須是 http:// 或 https:// 開頭的網址")
    return link


def _published_at(value: str) -> str | None:
    if not value.strip():
        return None
    try:
        day = date.fromisoformat(value.strip())
    except ValueError:
        _refuse("日期格式要像 2026-12-25")
    return f"{day.isoformat()}T00:00:00+00:00"  # UTC, like the dates taken from a feed


def _serialize(item: FeedItem) -> dict:
    return {
        "uid": item.item_uid,
        "feed_name": item.feed_name,
        "title": item.title,
        "summary": item.summary,
        "link": item.link,
        "date": item.date,
        "dated": item.published_at is not None,  # False: `date` is the day it was stored
        "state": item.state,
        "edited": bool(item.edited),
        "manual": item.guid.startswith(MANUAL_GUID),
    }


def _item_or_404(state: StateDep, uid: int) -> FeedItem:
    item = state.db.get_feed_item(uid)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="這則新聞已經不在了，請重新整理")
    return item


@router.get("")
async def list_items(
    state: StateDep,
    feed: str | None = None,
    item_state: Annotated[Literal["active", "expired"] | None, Query(alias="state")] = None,
    offset: Annotated[int, Query(ge=0, le=10**9)] = 0,
) -> dict:
    items, total = state.db.browse_feed_items(feed, item_state, PAGE_SIZE, offset)
    feeds = []
    for config in feed_configs():
        fetched = state.db.get_feed_state(config.name)
        personas = [state.db.get_persona_no_check(uid) for uid in config.personas]
        feeds.append({
            "name": config.name,
            "personas": [p.persona_name for p in personas if p],
            "everyone": not config.personas,
            "last_fetched_at": fetched.last_fetched_at if fetched else None,
            "last_error": fetched.last_error if fetched else None,
        })
    configured = {f["name"] for f in feeds}
    return {
        "enabled": bool(cfg("rss", "enabled", False)),
        "retention_days": float(cfg("rss", "retention_days", 14)),
        "feeds": feeds,
        "old_feeds": [name for name in state.db.stored_feed_names() if name not in configured],
        "items": [_serialize(item) for item in items],
        "offset": offset,
        "total": total,
    }


@write_router.post("/items")
async def add_item(body: NewItem, state: StateDep) -> dict:
    if body.feed_name not in {feed.name for feed in feed_configs()}:
        _refuse("請選一個 config.toml 裡現有的來源")
    uid = state.db.add_manual_feed_item(body.feed_name, _title(body.title), _text(body.summary, "摘要", SUMMARY_CHARS),
                                        _link(body.link), _published_at(body.date))
    return _serialize(_item_or_404(state, uid))


@write_router.patch("/items/{uid}")
async def update_item(uid: int, body: ItemEdit, state: StateDep) -> dict:
    item = _item_or_404(state, uid)
    changes: dict = {}
    if body.title is not None:
        changes["title"] = _title(body.title)
    if body.summary is not None:
        changes["summary"] = _text(body.summary, "摘要", SUMMARY_CHARS)
    if body.link is not None:
        changes["link"] = _link(body.link)
    if body.date is not None:
        changes["published_at"] = _published_at(body.date)
    if changes:
        changes["edited"] = 1
    changes["state"] = body.state or item.state
    state.db.update_feed_item(replace(item, **changes))
    return _serialize(_item_or_404(state, uid))


@write_router.delete("/items/{uid}")
async def delete_item(uid: int, state: StateDep) -> dict:
    _item_or_404(state, uid)
    state.db.delete_feed_item(uid)
    return {"deleted": True, "uid": uid}


router.include_router(write_router)
