from __future__ import annotations

import base64
import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import httpx
from wcwidth import wcswidth

from config_loader import cfg, config_toml

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)

TWTZ = timezone(timedelta(hours=8))

def speaker_labels(names: Mapping[int, str], *, persona_uid: int) -> dict[int, str]:
    """Use the shortest common even width that makes every speaker tag unique in this batch."""
    if len(names) < 2:
        return dict(names)
    digests = {uid: hashlib.blake2s(f"{persona_uid}:{uid}".encode(), digest_size=8).hexdigest()
               for uid in names}
    for width in range(4, 17, 2):
        if len({digest[:width] for digest in digests.values()}) == len(names):
            return {uid: f"{name}#{digests[uid][:width]}" for uid, name in names.items()}
    message = "Cannot distinguish speakers with the full 64-bit digest"
    raise ValueError(message)


def clamp(n: float, minn: float = 0, maxn: float = 100) -> float:
    '''clamp n in set range'''
    return max(min(maxn, n), minn)

def dev_check(uid: int) -> bool:
    return int(uid) in config_toml.get('auth', {}).get('admin_list', [])

def wcformat(s: str, w: int = 12, align_left: bool = True):
    if align_left:
        return s + " " * (w - wcswidth(s))
    return " " * (w - wcswidth(s)) + s

@dataclass
class UserDict:
    uid: int
    name: str
    preferred_name: str | None = None
    descr: str | None = None

    @property
    def effective_name(self):
        # Priority: preferred_name > display_name > name
        return self.preferred_name or self.name

    # discord name regex = ^[a-z0-9._]{2,32}$
    # openai api role name regex = ^[a-zA-Z0-9_-]{1,64}$
    @property
    def role_name(self):
        return re.sub(r"[^a-zA-Z0-9_-]", "_", self.name)[:64] or f"User{self.uid % 10000}"

async def fetch_obs_grid() -> str | None:
    """Fetch the OBS peek timeline grid (JPEG) as base64, or None if the service is off/unreachable."""
    url = cfg("obs_peek", "url", "http://127.0.0.1:8900/grid")
    try:
        async with httpx.AsyncClient(timeout=float(cfg("obs_peek", "timeout", 3))) as client:
            response = await client.get(url)
            response.raise_for_status()
    except httpx.HTTPError as e:
        logger.warning("OBS peek unavailable at %s: %r", url, e)
        return None
    if not response.headers.get("content-type", "").startswith("image/") or not response.content:
        logger.warning("OBS peek returned non-image content from %s", url)
        return None
    return base64.b64encode(response.content).decode("ascii")


IMAGE_MAX_BYTES = 8_000_000


async def _read_image(url: str, max_bytes: int) -> tuple[bytes, str] | None:
    async with httpx.AsyncClient(timeout=15) as client, client.stream("GET", url) as response:
        response.raise_for_status()
        mime = response.headers.get("content-type", "").split(";")[0]
        if not mime.startswith("image/"):
            return None
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > max_bytes:
                logger.warning("image larger than %s bytes skipped: %s", max_bytes, url)
                return None
        return bytes(body), mime


async def download_image(url: str, max_bytes: int = IMAGE_MAX_BYTES) -> tuple[str | None, str]:
    """(base64, mime) of a Discord attachment image, or (None, "image/jpeg") when it cannot be fetched. The mailbox
    keeps only the attachment URL, so the image is downloaded when its batch is answered."""
    try:
        result = await _read_image(url, max_bytes)
    except httpx.HTTPError as e:
        logger.warning("image download failed (%s): %r", url, e)
        return None, "image/jpeg"
    if result is None:
        return None, "image/jpeg"
    return base64.b64encode(result[0]).decode("ascii"), result[1]


# Placeholders whose value changes between requests. Inside the system prompt they break provider prefix
# caching, so prompt_preset keeps them for the depth-0 block (see helper_func/prompt_preset.py).
VOLATILE_PLACEHOLDERS = ("time", "user", "descr")


class PlaceholderReplacer:
    """{{user}} {{descr}} (current speaker), {{char}} (persona), {{time}} (minute), {{date}} (day)."""

    def __init__(self, _user_dict: UserDict, char_name: str = ""):
        self.user_dict = _user_dict
        self.converters = {
            "user": lambda: self.user_dict.effective_name,
            "descr": lambda: self.user_dict.descr or "",
            "char": lambda: char_name,
            "time": lambda: datetime.now(TWTZ).strftime("%Y/%m/%d %H:%M %a"),
            "date": lambda: datetime.now(TWTZ).strftime("%Y/%m/%d %a"),
        }

    # 支援 Unicode（包含中文、日文、數字、底線）
    def replace_placeholders(self, text: str) -> str:
        PLACEHOLDER_PATTERN = re.compile(r"\\?\{\{([\w]+)\}\}", re.UNICODE)

        def replacer(match: re.Match) -> str:
            full = match.group(0)
            var = match.group(1)
            if full.startswith("\\"):
                return f"{{{{{var}}}}}"   # 輸出 {{var}}
            if var in self.converters:
                return str(self.converters[var]())
            return full   # 未知變數保留原樣

        return PLACEHOLDER_PATTERN.sub(replacer, text)


# testing
# if __name__ == "__main__":
#     d = {"a": 1, "b": 2, "c": 3}
#     print(sepLines([f"{k}: {v}" for k, v in d.items()]))
