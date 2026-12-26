from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import Interaction, app_commands
from discord.app_commands import Choice
from discord.ext import commands

from helper_func.discord_util import is_admin_check, long_message_splitter
from helper_func.ui_modal import TestSelect
from persona_db.DatabaseModels import SHARED_SUBJECT, user_subject

if TYPE_CHECKING:
    from helper_func.chat_context_manager import ChatContextManager
    from helper_func.llm_agent_API import LLMAPI
    from setup_bot import MyBot


class LLMAdminCog(commands.Cog):
    def __init__(self, bot: MyBot):
        self.bot = bot
        self.state: ChatContextManager = bot.chat_state
        self.db = self.state.db
        self.llm_api: LLMAPI = self.state.llm_api

    async def cog_app_command_error(self, interaction: Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.CheckFailure):
            message = "權限不足：這個指令只有管理員可以使用。"
        else:
            print(f"App command error in {interaction.command and interaction.command.name}: {error!r}")
            message = f"發生錯誤：{error}"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    @is_admin_check()
    @app_commands.command(name="clearcache", description="Clear the persona and selection caches")
    async def clear_cache(self, interaction: Interaction):
        """Clear the persona and selection caches."""
        result = await self.state.clear_cache()
        await interaction.response.send_message(result)

    @is_admin_check()
    @app_commands.command(name="debugmode", description="Toggle debug mode for the user (for testing purposes)")
    async def toggle_debug_mode(self, interaction: Interaction):
        self.llm_api.debug_mode = not self.llm_api.debug_mode
        await interaction.response.send_message(f"Debug mode is now {'enabled' if self.llm_api.debug_mode else 'disabled'} for you.")

    @is_admin_check()
    @app_commands.command(name="refreshmodels", description="Refresh the available models in the LLM API")
    async def refresh_models(self, interaction: Interaction):
        """Refresh the available models in the LLM API."""
        await interaction.response.defer()
        await self.state.refresh_models()
        models = self.llm_api.available_models
        models_str = "\n- ".join(models) if models else "No models available."
        await long_message_splitter(
            interaction, f"Current main model: `{self.llm_api.main_model}`\nAvailable models:\n- {models_str}",
            title="Models",
        )

    async def autocomplete_persona_id(
        self,
        interaction: Interaction,
        current: str
    ) -> list[Choice[int]]:
        """Autocomplete for persona_id parameters (permission-filtered by the DB)."""
        user_roles = getattr(interaction.user, 'roles', [])
        user_role_ids = {role.id for role in user_roles}
        result = await self.state.autocomplete_persona_id(interaction.user.id, user_role_ids, current)
        return [Choice(name=f"{p.persona_name} (#{p.uid})", value=p.uid) for p in result[:25]]

    @is_admin_check()
    @app_commands.command(name="chathistory", description="Inspect the current short term memory of the bot")
    @app_commands.describe(persona_id="The ID of the persona to inspect")  # Add a description for the option
    @app_commands.autocomplete(persona_id=autocomplete_persona_id)  # Link the autocomplete function
    async def inspect_memory(self, interaction: Interaction, persona_id: int):
        persona = self.db.get_persona_no_check(persona_id)
        if persona is None:
            await interaction.response.send_message("Please provide a valid persona ID.", ephemeral=True)
            return

        self.state.ensure_session(persona_id)
        history = self.llm_api.inspect_memory(persona_id)
        history_str = "\n".join(
            f"{i}. {'✅' if e.is_memorized else '🕘'} {e.chat_text[:100]}{'...' if len(e.chat_text) > 100 else ''}"
            for i, e in enumerate(history, start=1)
        ) if history else "No chat history found."

        await long_message_splitter(
            interaction, history_str,
            title=f"Chat history for {persona.persona_name}",
        )

    @is_admin_check()
    @app_commands.command(name="usage", description="LLM request / token usage for today (or a given day)")
    @app_commands.describe(day="YYYY-MM-DD, default today")
    async def usage(self, interaction: Interaction, day: str | None = None):
        await interaction.response.send_message(self.state.usage_report(day), ephemeral=True)

    @is_admin_check()
    @app_commands.command(name="memorypage", description="Inspect a persona's long-term memory page")
    @app_commands.describe(persona_id="The persona", user="Whose page (leave empty for the shared page)")
    @app_commands.autocomplete(persona_id=autocomplete_persona_id)
    async def memory_page(self, interaction: Interaction, persona_id: int, user: discord.User | None = None):
        persona = self.db.get_persona_no_check(persona_id)
        if persona is None:
            await interaction.response.send_message("Please provide a valid persona ID.", ephemeral=True)
            return
        subject = user_subject(user.id) if user else SHARED_SUBJECT
        page = self.db.get_memory_page(persona_id, subject)
        pending = len(self.db.list_memory_notes(persona_id, status="pending"))
        unconsolidated = self.db.count_unconsolidated_interactions(persona_id)
        if page:
            history = self.db.list_memory_page_history(page.page_uid)
            header = (f"v{page.version}（更新於 {page.updated_at[:16]}，{len(history)} 個舊版本，"
                      f"來源 {len(page.source_msg_uids)} 輪對話）")
            body = f"{header}\n\n{page.content}"
        else:
            body = "（這一頁還沒有建立）"
        body += f"\n\n-# 待整理：{unconsolidated} 輪對話、{pending} 則筆記"
        await long_message_splitter(
            interaction, body, title=f"{persona.persona_name} / {user.display_name if user else 'shared'}",
            ephemeral=True,
        )

    async def model_autocomplete(
        self,
        interaction: Interaction,
        current: str
    ) -> list[Choice[str]]:
        api_models = await self.llm_api.get_available_models()  # Fetch available models from the API
        filtered_models = [model for model in api_models if current.lower() in model.lower()]
        return [Choice(name=model, value=model) for model in filtered_models[:25]]

    @is_admin_check()
    @app_commands.command(name="selectmodel", description="選擇要使用的模型")
    @app_commands.describe(model="請從列表中選擇一個模型")  # Add a description for the option
    @app_commands.autocomplete(model=model_autocomplete)   # Link the autocomplete function
    async def select_model(self, interaction: Interaction, model: str):
        # make sure the model is valid
        if model not in self.llm_api.available_models:
            await interaction.response.send_message(
                f"錯誤：無效的模型 `{model}`",
                ephemeral=True
            )
            return

        self.llm_api.main_model = model
        await interaction.response.send_message(
            f"成功，已切換模型至 `{self.llm_api.main_model}`",
        )

    @is_admin_check()
    @app_commands.command(name="testmodal", description="Test the select modal")
    async def test_modal(self, interaction: Interaction):
        modal = TestSelect(member=interaction.user)
        print(f"Opening test modal for {interaction.user.display_name} ({interaction.user.id})")
        await interaction.response.send_modal(modal)

async def setup(bot: MyBot):
    cog_instance = LLMAdminCog(bot)
    await bot.add_cog(cog_instance)
