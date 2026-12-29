"""LLMChatCog._channel: DM channels are not in discord.py's cache, so the lookup must fall back to the API."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cog.llm_chat import LLMChatCog


def _cog(
    cached: object,
    fetched: object = None,
    error: BaseException | None = None,
) -> tuple[SimpleNamespace, AsyncMock]:
    fetch = AsyncMock(side_effect=error) if error else AsyncMock(return_value=fetched)
    bot = SimpleNamespace(get_channel=MagicMock(return_value=cached), fetch_channel=fetch)
    return SimpleNamespace(bot=bot), fetch


class ChannelLookupTest(unittest.IsolatedAsyncioTestCase):
    async def test_cached_channel_needs_no_api_call(self):
        channel = MagicMock(spec=discord.TextChannel)
        cog, fetch = _cog(channel)
        self.assertIs(await LLMChatCog._channel(cog, 1), channel)
        fetch.assert_not_awaited()

    async def test_uncached_dm_is_fetched(self):
        dm = MagicMock(spec=discord.DMChannel)
        cog, fetch = _cog(None, fetched=dm)
        self.assertIs(await LLMChatCog._channel(cog, 2), dm)
        fetch.assert_awaited_once_with(2)

    async def test_deleted_channel_is_none(self):
        response = SimpleNamespace(status=404, reason="Not Found")
        cog, _ = _cog(None, error=discord.NotFound(response, "Unknown Channel"))
        self.assertIsNone(await LLMChatCog._channel(cog, 3))

    async def test_channel_that_cannot_hold_messages_is_none(self):
        cog, _ = _cog(MagicMock(spec=discord.CategoryChannel))
        self.assertIsNone(await LLMChatCog._channel(cog, 4))


if __name__ == "__main__":
    unittest.main()
