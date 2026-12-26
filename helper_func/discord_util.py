"""Helpers that need discord.py, for the bot's cogs only.

Kept out of utilFunc.py because the standalone WebUI (run_webui.py) imports that file and must start without discord.py.
"""
from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING

from discord import Interaction, Message, Webhook, WebhookMessage, app_commands

from config_loader import config_toml

if TYPE_CHECKING:
    from discord.abc import Messageable

DISCORD_LIMIT = 2000
TITLE_LIMIT = 50

def is_admin_check():
    ''' Check if the user is in the admin list from config_toml. Use as a decorator for commands.'''
    def predicate(interaction: Interaction) -> bool:
        return int(interaction.user.id) in config_toml.get('auth', {}).get('admin_list', [])
    return app_commands.check(predicate)

def _chunks(text: str, limit: int) -> list[str]:
    """Wrap text on word/line boundaries while respecting CJK characters."""
    if not text:
        return [""]

    wrapper = textwrap.TextWrapper(
        width=limit,
        expand_tabs=False,
        replace_whitespace=False,  # Preserve existing line breaks/newlines
        drop_whitespace=False,     # Retain spaces/newlines without stripping
        break_long_words=True,     # Hard-wrap words longer than `limit`
        break_on_hyphens=True
    )
    wrapped_lines = wrapper.wrap(text)
    return wrapped_lines or ["empty_wrapped_lines"]  # Ensure at least one line is returned

async def long_message_splitter(
    target: Interaction | Messageable | Webhook,
    text: str,
    title: str = "",
    chunk_size: int = 1900,
    *,
    ephemeral: bool = False,
) -> Message | WebhookMessage:
    """Send `text` in several messages, each within Discord's 2000-character limit.

    `target` can be:
      * an Interaction  -> first chunk uses response.send_message (or followup if you
                           already deferred/responded); the rest use followup.send
      * a Messageable   -> channel.send
      * a Webhook       -> webhook.send(wait=True)
    `ephemeral` only applies to Interactions.
    """
    title = title[:TITLE_LIMIT]
    header_room = len(f"# {title} part 99/99\n")  # keep header + chunk under 2000
    limit = max(100, min(chunk_size, DISCORD_LIMIT - header_room))
    parts = _chunks(text, limit)
    total = len(parts)

    async def _send(content: str) -> Message | WebhookMessage:
        if isinstance(target, Interaction):
            if not target.response.is_done():
                await target.response.send_message(content, ephemeral=ephemeral)
                return await target.original_response()
            return await target.followup.send(content, ephemeral=ephemeral, wait=True)
        if isinstance(target, Webhook):
            return await target.send(content, wait=True)
        return await target.send(content)

    last: Message | WebhookMessage | None = None
    for i, part in enumerate(parts, start=1):
        header = f"# {title} part {i}/{total}\n" if total > 1 else f"# {title}\n"
        last = await _send(header + part)

    if last is None:  # unreachable: _chunks always returns at least one element
        msg = "Failed to send message chunk"
        raise RuntimeError(msg)
    return last
