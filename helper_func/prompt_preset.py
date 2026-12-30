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
from helper_func.utilFunc import TWTZ, VOLATILE_PLACEHOLDERS, PlaceholderReplacer, speaker_labels

if TYPE_CHECKING:
    from collections.abc import Sequence

    from helper_func.utilFunc import UserDict
    from persona_db.DatabaseModels import Persona

PRESET_SEGMENTS = ("main", "before_char", "after_char")
_VOLATILE_RE = re.compile(r"(?<!\\)\{\{(" + "|".join(VOLATILE_PLACEHOLDERS) + r")\}\}")


@dataclass
class PromptLayout:
    system: str  # stable prefix (cacheable)
    depth0: str  # volatile block for the latest user message


def default_depth0(user_dict: UserDict, participants: Sequence[UserDict] = (), *,
                   labels: dict[int, str] | None = None) -> str:
    """Time and speaker(s). A mailbox batch with several speakers lists them all, in order."""
    people = list(participants) or [user_dict]
    if labels is None:
        labels = {p.uid: p.effective_name for p in people}
    now = f"現在時間：{datetime.now(TWTZ).strftime('%Y/%m/%d %H:%M %a')}"
    if len(people) > 1:
        lines = [now, f"這次有好幾個人說話（依序）：{'、'.join(labels[p.uid] for p in people)}；回覆時照顧到每個人"]
    else:
        lines = [now, f"正在說話的人：{user_dict.effective_name}"]
    for person in people:
        if person.descr:  # labelled, or the model notes it again every turn as if it were news
            lines.append(f"{labels[person.uid]} 的自我介紹（本人設定，每輪都會附上，不用記成筆記）：{person.descr}")
    return "\n".join(lines)


def _now_block(persona: Persona, user_dict: UserDict, participants: Sequence[UserDict],
               replacer: PlaceholderReplacer) -> str:
    template = cfg("prompt_preset", "depth0", "") or ""
    if template.strip():
        return replacer.replace_placeholders(template).strip()
    labels = speaker_labels({p.uid: p.effective_name for p in participants or [user_dict]}, persona_uid=persona.uid)
    return default_depth0(user_dict, participants, labels=labels)


def volatile_placeholders(text: str) -> list[str]:
    """Volatile placeholders used in a prefix segment (they defeat prefix caching there)."""
    return sorted(set(_VOLATILE_RE.findall(text or "")))


def build_layout_segments(
    persona: Persona,
    user_dict: UserDict,
    *,
    memory_index: str = "",
    speaker_memory: str = "",
    retrieved: str = "",
    participants: Sequence[UserDict] = (),
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Build labelled (system_segments, depth0_segments) for the WebUI prompt structure preview."""
    replacer = PlaceholderReplacer(user_dict, persona.persona_name)
    main, before_char, after_char = (cfg("prompt_preset", key, "") or "" for key in PRESET_SEGMENTS)

    system_segments: list[dict[str, str]] = []
    for tag, label, raw in (
        ("prompt_preset.main", "prompt_preset · main", main),
        ("prompt_preset.before_char", "prompt_preset · before_char", before_char),
        ("persona", f"人設卡（{persona.persona_name}）", persona.content),
        ("prompt_preset.after_char", "prompt_preset · after_char", after_char),
    ):
        if raw and raw.strip():
            text = replacer.replace_placeholders(raw).strip()
            if text:
                system_segments.append({"tag": tag, "label": label, "content": text})
    if memory_index and memory_index.strip():
        system_segments.append({"tag": "memory_index", "label": "記憶索引 + 記憶使用規則", "content": memory_index.strip()})

    now_block = _now_block(persona, user_dict, participants, replacer)
    depth0_segments: list[dict[str, str]] = [
        {"tag": "prompt_preset.depth0", "label": "prompt_preset · depth0（<當下>）", "content": f"<當下>\n{now_block}\n</當下>"},
    ]
    if speaker_memory and speaker_memory.strip():
        depth0_segments.append({
            "tag": "speaker_memory",
            "label": f"說話者記憶頁（{user_dict.effective_name}）",
            "content": speaker_memory.strip(),
        })
    if retrieved and retrieved.strip():
        depth0_segments.append({"tag": "retrieved", "label": "檢索記憶（fallback）", "content": retrieved.strip()})
    return system_segments, depth0_segments


def build_layout(
    persona: Persona,
    user_dict: UserDict,
    *,
    memory_index: str = "",
    speaker_memory: str = "",
    retrieved: str = "",
    participants: Sequence[UserDict] = (),
) -> PromptLayout:
    replacer = PlaceholderReplacer(user_dict, persona.persona_name)
    main, before_char, after_char = (cfg("prompt_preset", key, "") or "" for key in PRESET_SEGMENTS)
    system_parts = [main, before_char, persona.content, after_char]
    system = "\n\n".join(replacer.replace_placeholders(part).strip() for part in system_parts if part and part.strip())
    if memory_index:
        system = f"{system}\n\n{memory_index}" if system else memory_index

    now_block = _now_block(persona, user_dict, participants, replacer)
    depth0_parts = [f"<當下>\n{now_block}\n</當下>", speaker_memory, retrieved]
    return PromptLayout(system=system, depth0="\n".join(part for part in depth0_parts if part))
