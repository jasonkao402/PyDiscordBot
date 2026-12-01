"""SillyTavern-style prompt layout, ordered from most stable to most volatile.

Provider prefix caches (DeepSeek, OpenAI-compatible) only reuse the longest identical *prefix* of a request,
so everything that changes per request goes last:

    system message  = main → before_char → persona card → after_char → memory index     (stable)
    history         = session turns, trimmed in chunks (llm_agent_API.session_window)     (stable for a while)
    latest message  = depth 0: time / speaker / speaker's memory page / retrieved hits     (volatile, not stored)
                      + "<name> said <message>"

Depth 0 is merged into the latest user message instead of a trailing system message: some OpenAI-compatible
gateways (e.g. Gemini's) hoist every system message to the front, which would put the time back at the top.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from config_loader import cfg
from helper_func.utilFunc import TWTZ, VOLATILE_PLACEHOLDERS, PlaceholderReplacer

if TYPE_CHECKING:
    from helper_func.utilFunc import UserDict
    from persona_db.DatabaseModels import Persona

PRESET_SEGMENTS = ("main", "before_char", "after_char")
_VOLATILE_RE = re.compile(r"(?<!\\)\{\{(" + "|".join(VOLATILE_PLACEHOLDERS) + r")\}\}")


@dataclass
class PromptLayout:
    system: str  # stable prefix (cacheable)
    depth0: str  # volatile block for the latest user message


def default_depth0(user_dict: UserDict) -> str:
    lines = [f"現在時間：{datetime.now(TWTZ).strftime('%Y/%m/%d %H:%M %a')}", f"正在說話的人：{user_dict.effective_name}"]
    if user_dict.descr:  # labelled, or the model notes it again every turn as if it were news
        lines.append(f"{user_dict.effective_name} 的自我介紹（本人設定，每輪都會附上，不用記成筆記）：{user_dict.descr}")
    return "\n".join(lines)


def volatile_placeholders(text: str) -> list[str]:
    """Volatile placeholders used in a prefix segment (they defeat prefix caching there)."""
    return sorted(set(_VOLATILE_RE.findall(text or "")))


def build_layout(
    persona: Persona,
    user_dict: UserDict,
    *,
    memory_index: str = "",
    speaker_memory: str = "",
    retrieved: str = "",
) -> PromptLayout:
    replacer = PlaceholderReplacer(user_dict, persona.persona_name)
    main, before_char, after_char = (cfg("prompt_preset", key, "") or "" for key in PRESET_SEGMENTS)
    system_parts = [main, before_char, persona.content, after_char]
    system = "\n\n".join(replacer.replace_placeholders(part).strip() for part in system_parts if part and part.strip())
    if memory_index:
        system = f"{system}\n\n{memory_index}" if system else memory_index

    template = cfg("prompt_preset", "depth0", "") or ""
    now_block = replacer.replace_placeholders(template).strip() if template.strip() else default_depth0(user_dict)
    depth0_parts = [f"<當下>\n{now_block}\n</當下>", speaker_memory, retrieved]
    return PromptLayout(system=system, depth0="\n".join(part for part in depth0_parts if part))
