from __future__ import annotations

import asyncio
import json
import logging
import os
import traceback
from pathlib import Path

import discord
from discord.ext import commands

from config_loader import cfg, config_toml, load_toml
from helper_func import moderation
from helper_func.chat_context_manager import ChatContextManager
from helper_func.turn_trace import TraceRecorder
from helper_func.webui_bridge import WebUIBridge

discord.VoiceClient.warn_nacl = False
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("setup_bot")

BASE_DIR = Path(__file__).resolve().parent
os.chdir(BASE_DIR)

def get_available_cogs() -> set[str]:
    """Return all .py files in the configured cog directory as 'cog.filename'."""
    cog_dir = Path(config_toml.get("discord_bot", {}).get("cog_directory", "./cog"))
    if not cog_dir.exists():
        return set()
    return {f"{cog_dir.name}.{f.stem}" for f in cog_dir.glob("*.py") if not f.name.startswith("_")}

def ext_name(name: str) -> str:
    """Normalize 'askAI' -> 'cog.askAI'."""
    cog_pkg = Path(config_toml.get("discord_bot", {}).get("cog_directory", "./cog")).name
    return name if "." in name else f"{cog_pkg}.{name}"

class MyBot(commands.Bot):
    def __init__(self, bridge: WebUIBridge | None = None):
        super().__init__(command_prefix="%", intents=discord.Intents.all())
        self._chat_state: ChatContextManager | None = None
        self.traces = TraceRecorder(limit=int(cfg("webui", "trace_limit", 200)))
        self.bridge = bridge
        if self.bridge is not None:
            self.bridge.attach(self.traces, self.chat_state_or_none)
        self.debug_guild_cache: discord.Guild | None = None
        self.debug_channel_cache: discord.PartialMessageable | None = None

    @property
    def chat_state(self) -> ChatContextManager:
        """Shared state for the LLM cogs. setup_hook creates it before loading any cog."""
        if self._chat_state is None:
            msg = "bot.chat_state is not ready yet: it is created in setup_hook, load cogs there or later"
            raise RuntimeError(msg)
        return self._chat_state

    def chat_state_or_none(self) -> ChatContextManager | None:
        """For the dashboard, which starts before setup_hook has created the state."""
        return self._chat_state

    @property
    def bot_config(self) -> dict:
        return config_toml.get("discord_bot", {})

    @property
    def debug_guild(self) -> discord.Guild | None:
        if self.debug_guild_cache is not None:
            return self.debug_guild_cache
        gid = self.bot_config.get("debug_guild_id", -1)
        return self.get_guild(gid) if isinstance(gid, int) and gid > 0 else None

    @property
    def debug_channel(self) -> discord.PartialMessageable | None:
        if self.debug_channel_cache is not None:
            return self.debug_channel_cache
        cid = self.bot_config.get("debug_channel_id", -1)
        return self.get_partial_messageable(cid) if isinstance(cid, int) and cid > 0 else None

    async def sync_tree(self, target_guild: discord.abc.Snowflake | None = None):
        """Sync the command tree to a specific guild or globally."""
        if target_guild:
            self.tree.copy_global_to(guild=target_guild)
            cmds = await self.tree.sync(guild=target_guild)
        else:
            cmds = await self.tree.sync()

        print(f"Synced {len(cmds)} commands")
        # print(f"Synced {len(cmds)} commands: {[c.name for c in cmds]}")

    async def setup_hook(self):
        # 1. Attach shared state singleton
        self._chat_state = ChatContextManager(traces=self.traces)
        if self.bridge is not None:
            self._chat_state.spawn(self.bridge.push_status(self._chat_state))

        # 2. Load preload cogs from config.toml
        for cog in self.bot_config.get("preload", []):
            await self.load_extension(ext_name(cog))
        print(f"Preloaded cogs: {list(self.extensions.keys())}")

        # 3. Sync slash commands to debug guild for faster iteration during development.
        #    The guild cache is still empty in setup_hook, so use a bare Snowflake instead of get_guild().
        gid = self.bot_config.get("debug_guild_id", -1)
        if isinstance(gid, int) and gid > 0:
            await self.sync_tree(target_guild=discord.Object(id=gid))
        else:
            await self.sync_tree()  # Sync globally if no debug guild is specified

    async def on_ready(self):
        activity = self.bot_config.get("activity", "正在殺蟲...(debugging...)")
        await self.change_presence(activity=discord.Game(activity))
        print(f"Bot is online as {self.user}")

    async def on_connect(self):
        print(f"Connected! Latency: {round(self.latency * 1000)} ms")

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        print(f"Command error in {ctx.command}")
        traceback.print_exception(type(error), error, error.__traceback__)

    async def close(self):
        try:
            await super().close()  # unload cogs while their clients are still usable
        finally:
            try:
                if self._chat_state is not None:  # setup_hook may never have run
                    await self._chat_state.cleanup()
            finally:
                if self.bridge is not None:
                    await self.bridge.close()


def register_admin_commands(client: MyBot):
    @client.hybrid_command(name="reload", description="Reload all loaded cogs and sync slash commands.")
    @commands.is_owner()
    async def reload(ctx: commands.Context) -> None:
        await ctx.defer()
        loaded = list(client.extensions.keys())
        for ext in loaded:
            await client.reload_extension(ext)

        await client.sync_tree()
        await ctx.send(f"Reloaded `{len(loaded)}` cogs and synced commands.")

    @client.hybrid_command(name="sync", description="Sync slash commands to a specific guild or globally.")
    @commands.is_owner()
    async def sync(ctx: commands.Context, guild_id: int | None = None) -> None:
        target_guild = discord.Object(id=guild_id) if guild_id else None
        await client.sync_tree(target_guild)
        await ctx.send(f"Synced commands to {f'guild {guild_id}' if guild_id else 'global scope'}.")

    @client.command(name="load")
    @commands.is_owner()
    async def load(ctx: commands.Context, *args: str) -> None:
        available = get_available_cogs()
        loaded = set(client.extensions.keys())

        if not args or "-l" in args:
            await ctx.send(f"**Available:** `{', '.join(available)}`\n**Loaded:** `{', '.join(loaded)}`")
            return

        targets = (available - loaded) if "-a" in args else [ext_name(a) for a in args]
        suc, fal = 0, 0
        for ext in targets:
            if ext not in loaded and ext in available:
                await client.load_extension(ext)
                suc += 1
            else:
                fal += 1
        await ctx.send(f"Load: `{suc}` done, `{fal}` failed/already loaded.")

    @client.command(name="unload")
    @commands.is_owner()
    async def unload(ctx: commands.Context, *args: str) -> None:
        loaded = list(client.extensions.keys())
        if not args or "-l" in args:
            await ctx.send(f"**Loaded:** `{', '.join(loaded)}`")
            return

        targets = loaded if "-a" in args else [ext_name(a) for a in args]
        suc, fal = 0, 0
        for ext in targets:
            if ext in client.extensions:
                await client.unload_extension(ext)
                suc += 1
            else:
                fal += 1
        await ctx.send(f"Unload: `{suc}` done, `{fal}` failed.")

    @client.hybrid_command(name="toml", description="Reload config.toml in-place.")
    @commands.is_owner()
    async def reload_toml(ctx: commands.Context) -> None:
        load_toml()
        if milestones := client.get_cog("MilestonesCog"):
            milestones.settings_reloaded()
        llm_cfg = json.dumps(config_toml.get("llm_model", {}), indent=2, ensure_ascii=False)
        routing = client.chat_state.llm_api.routing_status()
        await ctx.send(f"`config.toml` reloaded.\n```json\n{llm_cfg}```\n{routing}")

    @client.command(name="close")
    @commands.is_owner()
    async def shutdown_bot(ctx: commands.Context) -> None:
        await ctx.send(f"cya {ctx.author.mention}")
        await client.close()

async def run_discord():
    bridge = WebUIBridge()
    moderation.pending_manager = bridge.moderation  # delegates to standalone WebUI if running; 0 s bypass otherwise
    client = MyBot(bridge=bridge)
    register_admin_commands(client)

    token = config_toml.get("discord_bot", {}).get("token")
    if not token:
        msg = "Missing [discord_bot].token in config.toml"
        raise RuntimeError(msg)

    try:
        await client.start(token)
    except asyncio.CancelledError:
        pass
    finally:
        if not client.is_closed():
            await client.close()


if __name__ == "__main__":
    try:
        asyncio.run(run_discord())
    except KeyboardInterrupt:
        print("\nKeyboardInterrupt received. Shutting down...")
    finally:
        print("Application shutdown complete.")
