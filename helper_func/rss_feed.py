"""RSS / Atom feeds the developer configured, fetched in the background and stored as external data.

Feed items are never memory and never wake a persona. They are searchable through search_memory (labelled
新聞) so the persona can answer "what happened recently" from real sources instead of its training cutoff, and
(later) they are one reason a proactive persona may start a conversation.

    [rss]
    enabled = true
    fetch_minutes = 30
    retention_days = 14
    [[rss.feed]]
    name = "FFXIV 官方"
    url = "https://example.com/feed.xml"
    personas = []          # persona ids that may see this feed; empty = every persona

Fetching is defensive even though the URLs come from config: http(s) only, every hop (redirects included) must
resolve to a public address, a size and time limit apply, and ETag / Last-Modified avoid refetching. Text is
reduced to plain text and clipped before it is stored.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

import feedparser
import httpx

from config_loader import cfg

if TYPE_CHECKING:
    from persona_db.PersonaDatabase import PersonaDatabase

logger = logging.getLogger(__name__)

USER_AGENT = "PyDiscordBot-rss/1.0"
MAX_REDIRECTS = 3
SUMMARY_CHARS = 500
TITLE_CHARS = 200
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class FeedConfig:
    name: str
    url: str
    personas: tuple[int, ...] = ()  # empty = every persona

    def visible_to(self, persona_uid: int) -> bool:
        return not self.personas or persona_uid in self.personas


@dataclass
class ParsedItem:
    guid: str
    title: str
    summary: str
    link: str
    published_at: str | None

    def row(self) -> tuple[str, str, str, str, str | None]:
        return self.guid, self.title, self.summary, self.link, self.published_at


@dataclass
class FetchResult:
    items: list[ParsedItem] = field(default_factory=list)
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False


class UnsafeURLError(ValueError):
    """The URL is not http(s) or resolves to a non-public address."""


# ---------------------------------------------------------------------- config

def feed_configs() -> list[FeedConfig]:
    """[[rss.feed]] entries with a name and an http(s) url; malformed ones are skipped with a warning."""
    feeds = []
    for raw in cfg("rss", "feed", []) or []:
        if not isinstance(raw, dict) or not raw.get("name") or not raw.get("url"):
            logger.warning("[rss] skipping a feed without name/url: %r", raw)
            continue
        personas = tuple(int(p) for p in raw.get("personas") or ())
        feeds.append(FeedConfig(str(raw["name"]), str(raw["url"]), personas))
    return feeds


def feeds_for_persona(persona_uid: int) -> list[str] | None:
    """Names of the feeds this persona may search; None when RSS is off (then news is not searched at all)."""
    if not cfg("rss", "enabled", False):
        return None
    return [f.name for f in feed_configs() if f.visible_to(persona_uid)]


# ---------------------------------------------------------------------- parsing

def plain_text(raw: str | None, limit: int) -> str:
    """HTML -> one line of plain text, clipped."""
    text = _SPACE_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", raw or ""))).strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _published(entry: feedparser.FeedParserDict) -> str | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    try:
        return datetime(*parsed[:6], tzinfo=UTC).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return None


def parse_feed(content: bytes, max_items: int = 30) -> list[ParsedItem]:
    """Parse RSS or Atom in feed order. Reject non-feeds but keep entries recovered from imperfect XML."""
    parsed = feedparser.parse(BytesIO(content))  # treat the response as data, never a local path
    if not parsed.get("version"):
        msg = "unrecognized feed format"
        raise ValueError(msg)
    if parsed.get("bozo") and not parsed.entries:
        msg = "malformed feed with no readable entries"
        raise ValueError(msg)
    items = []
    for entry in parsed.entries[:max_items]:
        title = plain_text(entry.get("title"), TITLE_CHARS)
        if not title:
            continue
        link = str(entry.get("link") or "")
        summary = plain_text(entry.get("summary") or entry.get("description"), SUMMARY_CHARS)
        guid = str(entry.get("id") or link or hashlib.sha1(title.encode()).hexdigest())  # ruff: ignore[hashlib-insecure-hash-function] (an id, not security)
        items.append(ParsedItem(guid[:500], title, summary, link[:1000], _published(entry)))
    return items


# ---------------------------------------------------------------------- fetching

async def assert_public_url(url: str) -> None:
    """Raise UnsafeURLError unless `url` is http(s) and every address its host resolves to is public."""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        msg = f"not an http(s) url: {url}"
        raise UnsafeURLError(msg)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        msg = f"cannot resolve {parts.hostname}: {e}"
        raise UnsafeURLError(msg) from e
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            msg = f"{parts.hostname} resolves to a non-public address ({address})"
            raise UnsafeURLError(msg)


async def fetch_feed(
    client: httpx.AsyncClient, url: str, *, etag: str | None = None, last_modified: str | None = None,
    max_bytes: int = 2_000_000, max_items: int = 30,
) -> FetchResult:
    """GET a feed with conditional headers, following at most MAX_REDIRECTS redirects, each hop checked."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/atom+xml, application/xml, */*"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    for _ in range(MAX_REDIRECTS + 1):
        await assert_public_url(url)
        async with client.stream("GET", url, headers=headers, follow_redirects=False) as response:
            if response.is_redirect and (location := response.headers.get("location")):
                url = urljoin(url, location)
                continue
            if response.status_code == httpx.codes.NOT_MODIFIED.value:
                return FetchResult(not_modified=True)
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > max_bytes:
                    msg = f"feed larger than {max_bytes} bytes"
                    raise ValueError(msg)
            return FetchResult(parse_feed(bytes(body), max_items), response.headers.get("etag"),
                               response.headers.get("last-modified"))
    msg = f"more than {MAX_REDIRECTS} redirects"
    raise ValueError(msg)


async def refresh_feeds(
    db: PersonaDatabase, feeds: list[FeedConfig] | None = None, client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    """Fetch every configured feed once, store new items, purge old ones. Returns feed name -> short status.
    One feed failing never stops the others; its error is kept in feed_state. Feeds go on listing items that are
    past retention_days: those are not stored at all, or personas could find them until the purge."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = (now - timedelta(days=float(cfg("rss", "retention_days", 14)))).isoformat(timespec="seconds")
    fetched_at = now.isoformat(timespec="seconds")
    feeds = feed_configs() if feeds is None else feeds
    timeout = float(cfg("rss", "timeout", 15))
    max_bytes = int(cfg("rss", "max_bytes", 2_000_000))
    max_items = int(cfg("rss", "max_items_per_feed", 30))
    status: dict[str, str] = {}
    async with client or httpx.AsyncClient(timeout=timeout) as http:
        for feed in feeds:
            state = db.get_feed_state(feed.name)
            try:
                result = await fetch_feed(http, feed.url, etag=state.etag if state else None,
                                          last_modified=state.last_modified if state else None,
                                          max_bytes=max_bytes, max_items=max_items)
            except (httpx.HTTPError, UnsafeURLError, ValueError) as e:
                db.set_feed_state(feed.name, etag=None, last_modified=None, error=str(e)[:300])
                status[feed.name] = f"error: {e}"
                logger.warning("[rss] %s: %s", feed.name, e)
                continue
            fresh = [i.row() for i in result.items if i.published_at is None or i.published_at >= cutoff]
            added = 0 if result.not_modified else db.add_feed_items(feed.name, fresh, fetched_at)
            db.set_feed_state(feed.name, etag=result.etag, last_modified=result.last_modified, error=None)
            status[feed.name] = "not modified" if result.not_modified else f"{added} new of {len(result.items)}"
    db.purge_feed_items(cutoff)
    return status
