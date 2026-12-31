from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord import ButtonStyle, Color, Embed, Interaction, Message, app_commands
from discord.ext import commands, tasks

from config_loader import cfg
from helper_func.discord_util import long_message_splitter
from helper_func.mailbox import Mailbox, build_batch
from helper_func.proactive import ProactiveRunner
from helper_func.rss_feed import feed_configs, refresh_feeds
from helper_func.utilFunc import UserDict, dev_check, download_image, fetch_obs_grid
from persona_db.ChatFlowRepository import REPLY_PASSIVE, REPLY_REACTIVE
from persona_db.DatabaseModels import user_subject
from persona_db.helper_func import TWTZ

if TYPE_CHECKING:
    from discord.abc import Messageable

    from helper_func.chat_context_manager import ChatContextManager, DreamResult
    from helper_func.moderation import TrimedResponse
    from persona_db.ChatFlowRepository import MailItem
    from persona_db.DatabaseModels import ChatInteraction, Persona
    from setup_bot import MyBot

MAIL_RETENTION_DAYS = 7  # answered mailbox rows (they also tell when a user last mentioned a persona)
OFFERED_RETENTION_DAYS = 60  # proactive reasons already used

PEEK_DEFAULT_PROMPT = "這是我螢幕最近幾秒的時間軸截圖（由左到右、由上到下），你看到了什麼？"


def turn_debug_lines(persona_name: str, jump_url: str, response: TrimedResponse, usage_brief: Callable[[], str],
                     alerts: list[str], *, detailed: bool) -> list[str]:
    """The per-turn debug-channel message. `detailed` = [discord_bot] turn_debug: off leaves only quota alerts
    (the dashboard has the tool calls and numbers in full)."""
    lines: list[str] = []
    if detailed:
        lines.append(f"-# {persona_name} {jump_url}")
        lines.extend(f"-# 🔎 {name}({', '.join(f'{k}={v!r}' for k, v in args.items())}) → {result[:120]!r}"
                     for name, args, result in response.tool_log)
        lines.extend(("-# Token usage: " + ", ".join(f"{k}={v}" for k, v in response.token_usage.items()),
                      f"-# 📊 {usage_brief()}"))
    lines.extend(alerts)
    return lines


def _admin_or_owner_check[T: (commands.Command[Any, ..., Any], Callable[..., Any])]() -> Callable[[T], T]:
    async def predicate(ctx: commands.Context) -> bool:
        return dev_check(ctx.author.id) or await ctx.bot.is_owner(ctx.author)
    return commands.check(predicate)


class _ForgetConfirmView(discord.ui.View):
    def __init__(self, state: ChatContextManager, persona: Persona, user_id: int):
        super().__init__(timeout=60)
        self.state, self.persona, self.user_id = state, persona, user_id

    @discord.ui.button(label="確認刪除", style=ButtonStyle.danger)
    async def confirm(self, interaction: Interaction, _button: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("這不是你的確認按鈕喔。", ephemeral=True)
            return
        page_deleted, notes_deleted = self.state.forget_user(self.persona.uid, self.user_id)
        self.stop()
        await interaction.response.edit_message(
            content=(f"已清除 {self.persona.persona_name} 關於你的記憶頁（{'有' if page_deleted else '無'}）"
                     f"與 {notes_deleted} 則筆記。原始對話紀錄仍保留。"),
            view=None,
        )


class _BonkConfirmView(discord.ui.View):
    def __init__(self, state: ChatContextManager, persona: Persona, user_id: int):
        super().__init__(timeout=60)
        self.state, self.persona, self.user_id = state, persona, user_id

    @discord.ui.button(label="只清空短期記憶（保留待整理）", style=ButtonStyle.secondary)
    async def soft_bonk(self, interaction: Interaction, _button: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("這不是你的確認按鈕喔。", ephemeral=True)
            return
        self.state.bonk(self.persona.uid, purge_unconsolidated=False)
        self.stop()
        await interaction.response.edit_message(
            content=f"已清空 {self.persona.persona_name} 的短期對話視窗（未整理對話與筆記已保留）。",
            view=None,
        )

    @discord.ui.button(label="連同未整理對話與筆記清除", style=ButtonStyle.danger)
    async def hard_bonk(self, interaction: Interaction, _button: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("這不是你的確認按鈕喔。", ephemeral=True)
            return
        result = self.state.bonk(self.persona.uid, purge_unconsolidated=True)
        self.stop()
        await interaction.response.edit_message(
            content=(f"已清除 {self.persona.persona_name} 的短期記憶，同時刪除了 "
                     f"{result.turns_deleted} 輪未整理對話與 {result.notes_deleted} 則待整理筆記。"),
            view=None,
        )


class LLMChatCog(commands.Cog):
    def __init__(self, bot: MyBot):
        self.bot = bot
        self.state = bot.chat_state
        self.db = self.state.db
        self.llm_api = self.state.llm_api

        self.persona_cache = self.state.persona_cache
        self.selection_cache = self.state.selection_cache
        self.discord_user_cache = self.state.discord_user_cache
        self.debug_channel = self.bot.debug_channel

        if self.debug_channel:
            print(f"Debug channel found: ID {getattr(self.debug_channel, 'id', 'N/A')}")
        else:
            print("Debug channel not found or invalid. Debug messages will be printed to console.")

    async def cog_load(self):
        self.mailbox = Mailbox(self.db, self._deliver_mail, lambda persona_uid: self.db.get_persona_flow(persona_uid)[0])
        self.state.spawn(self._resume_mailbox())
        self.proactive = ProactiveRunner(
            self.state, persona_of=self._persona_by_uid, user_of=self._known_user, can_send=self._can_post_in,
            send=self._send_proactive, lock=self.mailbox.lock,
        )
        self.idle_dream_loop.start()
        if cfg("proactive", "enabled", False):
            self.proactive_loop.change_interval(minutes=float(cfg("proactive", "check_minutes", 5)))
            self.proactive_loop.start()
        if cfg("rss", "enabled", False) and feed_configs():
            self.rss_loop.change_interval(minutes=float(cfg("rss", "fetch_minutes", 30)))
            self.rss_loop.start()

    async def cog_unload(self):
        loops = (self.idle_dream_loop, self.rss_loop, self.proactive_loop)
        tasks = [task for loop in loops if (task := loop.get_task()) is not None]
        for loop in loops:
            loop.cancel()
        try:
            await self.mailbox.close()
        finally:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------ helpers

    def _selected_persona(self, user_id: int) -> Persona | None:
        return self.persona_cache.get(self.selection_cache.get(user_id, -1))

    def _persona_by_uid(self, persona_uid: int) -> Persona | None:
        return self.persona_cache.get(persona_uid) or self.db.get_persona_no_check(persona_uid)

    def _known_user(self, user_uid: int) -> UserDict | None:
        """A user as the persona knows them, also after a restart (cache, then the DB + Discord's user cache)."""
        if cached := self.discord_user_cache.get(user_uid):
            return cached
        user = self.bot.get_user(user_uid)
        if user is None:
            return None
        db_user = self.db.get_discord_user(user_uid)
        preferred = db_user.preferred_name if db_user and db_user.preferred_name else user.display_name
        return UserDict(uid=user_uid, name=user.name, preferred_name=preferred)

    def _can_post_in(self, channel_id: int) -> bool:
        """Allowed by config. Whether the channel still exists is checked when sending (_channel)."""
        return channel_id in cfg("auth", "channel_list", [])

    async def _channel(self, channel_id: int) -> Messageable | None:
        """A channel to post in, DMs included: discord.py never caches a DM channel that arrives with a
        message, so get_channel() alone returns None for it. Falls back to one API call."""
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        return channel if isinstance(channel, discord.abc.Messageable) else None

    async def _persona_for(self, interaction: Interaction) -> Persona | None:
        """Selected persona for a slash-command user (loads selection from the DB after a restart)."""
        user = interaction.user
        user_dict = UserDict(uid=user.id, name=user.name, preferred_name=user.display_name)
        ch = interaction.channel
        await self.handle_cache(user_dict, ch if isinstance(ch, discord.abc.Messageable) else None)
        return self._selected_persona(user.id)

    def _can_manage(self, persona: Persona, user_id: int) -> bool:
        return persona.owner_uid == user_id or dev_check(user_id)

    async def _debug_send(self, text: str, title: str = "") -> Message | None:
        """Send to the debug channel, or print when there is none."""
        if self.debug_channel:
            if title:
                return await long_message_splitter(self.debug_channel, text, title=title)
            return await self.debug_channel.send(text[:1990])
        print(f"[debug] {title}\n{text}" if title else f"[debug] {text}")
        return None

    async def handle_cache(self, _user_dict: UserDict, _ch: Messageable | None) -> None:
        _user_id = _user_dict.uid
        if _user_id not in self.discord_user_cache:
            user_fromDB = self.db.get_discord_user(_user_id)
            if not user_fromDB:
                self.db.create_discord_user(_user_id)
                print(f"created new user {_user_id} in db")
                self.discord_user_cache[_user_id] = _user_dict
            else:
                descr = user_fromDB.descr if user_fromDB.descr and user_fromDB.descr != "None" else None
                self.discord_user_cache[_user_id] = UserDict(
                    uid=_user_id,
                    name=_user_dict.name,
                    preferred_name=user_fromDB.preferred_name or _user_dict.preferred_name,
                    descr=descr,
                )

        if _user_id not in self.selection_cache:
            persona_id = self.db.get_selected_persona_uid(_user_id) or -1
            self.selection_cache[_user_id] = persona_id

        persona_id = self.selection_cache[_user_id]
        if persona_id != -1 and persona_id not in self.persona_cache:
            db_persona = self.db.get_persona_no_check(persona_id)
            if db_persona:
                self.persona_cache[db_persona.uid] = db_persona
            elif _ch is not None:
                await _ch.send("Selected persona not found in database.\nPlease select another persona using /selectpersona.")
            else:
                print(f"Selected persona {persona_id} of user {_user_id} not found in database.")

    async def _resume_mailbox(self) -> None:
        await self.bot.wait_until_ready()
        if resumed := self.mailbox.resume():
            print(f"[mailbox] answering mail left from before the restart in {resumed} channel(s)")

    async def _deliver_mail(self, key: tuple[int, int], items: list[MailItem]) -> None:
        """Answer one mailbox batch: one turn, one reply message (mentioning the other senders)."""
        persona_uid, channel_id = key
        persona = self.persona_cache.get(persona_uid) or self.db.get_persona_no_check(persona_uid)
        channel = await self._channel(channel_id)
        if persona is None or channel is None:
            print(f"[mailbox] dropping {len(items)} item(s): persona #{persona_uid} or channel {channel_id} is gone")
            return
        # Finish I/O before taking the name snapshot: /setname may run while we wait.
        image_url = next((item.image_url for item in reversed(items) if item.image_url), None)
        image_b64, image_mime = await download_image(image_url) if image_url else (None, "image/jpeg")
        by_uid: dict[int, UserDict] = {}
        for item in items:
            uid = item.user_uid
            if uid not in by_uid:
                by_uid[uid] = self.discord_user_cache.get(uid) or UserDict(uid, item.user_name, item.display_name)
        people = list(by_uid.values())
        batch = build_batch(items, display_names={p.uid: p.effective_name for p in people})
        mentions = " ".join(f"<@{p.uid}>" for p in people) if batch.multi_speaker else ""

        def mark_processed() -> None:
            self.db.mark_mail_processed(item.item_uid for item in items)

        await self._run_persona_chat(channel, people[0], batch.content, image_b64=image_b64, image_mime=image_mime,
                                     persona=persona, participants=people, mention_line=mentions, on_commit=mark_processed)

    async def _run_persona_chat(
        self,
        target: Messageable,
        user_dict: UserDict,
        content: str,
        *,
        image_b64: str | None = None,
        image_mime: str = "image/jpeg",
        stored_prompt: str | None = None,
        persona: Persona | None = None,
        participants: list[UserDict] | None = None,
        mention_line: str = "",
        on_commit: Callable[[], None] | None = None,
    ) -> None:
        """Shared by the mailbox and /peek: memory-aware reply, then Jev + dreaming in the background.
        The caller holds the persona's turn lock (Mailbox.lock), so turns of one persona never race."""
        if persona is None:
            await self.handle_cache(user_dict, target)
            persona = self._selected_persona(user_dict.uid)
        user_dict = self.discord_user_cache.get(user_dict.uid, user_dict)
        if not persona:
            await target.send("No persona selected. Use /selectpersona to select one.")
            return

        if self.llm_api.debug_mode:
            print(f"Debug Info:\n  - User: {user_dict}\n  - Persona: {persona}")
            layout = self.state.build_prompt_layout(persona, user_dict)
            print(f"System prompt (cached prefix):\n{layout.system}\n--- depth 0 (latest message):\n{layout.depth0}")

        async def deliver(response: TrimedResponse, commit: Callable[[], None]) -> None:
            def delivered() -> None:
                commit()
                if on_commit is not None:
                    on_commit()
                self.state.spawn(self._analyze_and_report(persona, user_dict, response.interaction))

            prefix = f"-# {mention_line}\n" if mention_line else ""
            await self._send_turn(target, persona, response, prefix, delivered)

        async with target.typing():
            response = await self.state.chat(
                persona, user_dict, content, image_b64=image_b64, image_mime=image_mime, stored_prompt=stored_prompt,
                participants=participants or (), deliver=deliver,
            )

        if response.rejected:
            print(f"Reply for {user_dict.name} was rejected in moderation; nothing sent.")
            return
        if response._code != 200 or response.interaction is None:
            await target.send(f"Error from LLM API: {response.response_text[:1800]}")

    async def _send_proactive(self, persona: Persona, user_dict: UserDict, channel_id: int,
                              response: TrimedResponse, *, on_first_chunk: Callable[[], None]) -> None:
        channel = await self._channel(channel_id)
        if channel is None:
            msg = f"channel {channel_id} is gone"
            raise TypeError(msg)
        await self._send_turn(channel, persona, response, f"-# <@{user_dict.uid}>\n", on_first_chunk)

    async def _send_turn(self, target: Messageable, persona: Persona, response: TrimedResponse,
                         prefix: str, commit: Callable[[], None]) -> None:
        def delivered() -> None:
            commit()
            self.state.spawn(self._maybe_dream(persona))

        main_msg = await long_message_splitter(target, prefix + response.response_text,
                                               title=persona.persona_name, on_first_chunk=delivered)
        self.state.spawn(self._post_turn_debug(persona, response, main_msg))

    async def _maybe_dream(self, persona: Persona) -> None:
        if self.state.should_dream(persona.uid):
            await self._dream_and_report(persona, reason="auto")

    async def _post_turn_debug(self, persona: Persona, response: TrimedResponse, main_msg: Message) -> None:
        lines = turn_debug_lines(
            persona.persona_name, getattr(main_msg, "jump_url", ""), response, self.state.usage_brief,
            self.state.pop_quota_alerts(), detailed=bool(cfg("discord_bot", "turn_debug", True)),
        )
        if response.thinking_content and self.debug_channel:
            thinking_msg = await long_message_splitter(
                self.debug_channel, response.thinking_content, title=f"{persona.persona_name} Thinking"
            )
            await main_msg.edit(content=f"{main_msg.content}\n\n-# Thinking {thinking_msg.jump_url}")
        if lines:
            await self._debug_send("\n".join(lines))

    async def _analyze_and_report(self, persona: Persona, user_dict: UserDict, ci: ChatInteraction) -> None:
        result = await self.state.analyze_turn(persona, user_dict, ci)
        if result:
            await self._debug_send(
                f"-# Jev #{ci.msg_uid}: intent={result['intent']} topic={result['topic']} "
                f"memorable={result['memorable']:.2f} impact={result['decision_impact']:.2f}"
            )

    async def _dream_and_report(self, persona: Persona, reason: str) -> DreamResult:
        result = await self.state.dream(persona)
        alerts = "\n".join(self.state.pop_quota_alerts())
        await self._debug_send(f"-# 💤 Dream ({reason}) {persona.persona_name}: {result.summary()}"
                               + (f"\n{alerts}" if alerts else ""))
        return result

    # ------------------------------------------------------------------ listeners / loops

    @commands.Cog.listener()
    async def on_message(self, message: Message):
        user = message.author
        channel = message.channel
        if user.bot or user.id == self.bot.user.id:
            return

        # Use mentions to trigger bot LLM chat
        if self.bot.user.mentioned_in(message) and not message.mention_everyone and not message.role_mentions:
            if user.id in self.state.ban_list:
                print(f"Ignored message from banned user {user.name} ({user.id})")
                return
            if channel.id not in cfg("auth", "channel_list", []):
                ch_name = getattr(channel, "name", "Unknown(DM)")
                print(f"Ignored message from {user.name} ({user.id}) in channel {ch_name} ({channel.id})")
                return

            content = message.content.replace(self.bot.user.mention, "", 1).strip()
            image_url = next((a.url for a in message.attachments
                              if a.content_type and a.content_type.startswith("image/")), None)
            user_dict = UserDict(uid=user.id, name=user.name, preferred_name=user.display_name)
            await self.handle_cache(user_dict, channel)
            persona = self._selected_persona(user.id)
            if not persona:
                await channel.send("No persona selected. Use /selectpersona to select one.")
                return
            speaker = self.discord_user_cache.get(user.id, user_dict)
            # answered in a batch by the mailbox: after a short debounce (reactive) or later (passive)
            self.mailbox.post(persona.uid, channel.id, user.id, user.name, speaker.effective_name, message.id,
                              content, image_url)

    @tasks.loop(minutes=5)
    async def idle_dream_loop(self):
        now = datetime.now(tz=TWTZ)
        self.db.purge_processed_mail((now - timedelta(days=MAIL_RETENTION_DAYS)).isoformat())
        self.db.purge_offered_reasons((now - timedelta(days=OFFERED_RETENTION_DAYS)).isoformat())
        for persona_uid in self.state.idle_dream_candidates():
            persona = self.persona_cache.get(persona_uid) or self.db.get_persona_no_check(persona_uid)
            if persona:
                await self._dream_and_report(persona, reason="idle")

    @idle_dream_loop.before_loop
    async def _before_idle_dream(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=5)
    async def proactive_loop(self):
        """Personas starting conversations with users who opted in (helper_func/proactive.py)."""
        try:
            outcomes = await self.proactive.tick()
        except Exception as e:  # one bad target must never kill the loop
            print(f"[proactive] tick failed: {e!r}")
            return
        if notable := [o for o in outcomes if o.split(": ", 1)[-1].startswith(("sent", "skip", "failed"))]:
            await self._debug_send("-# 💬 proactive: " + "；".join(notable))

    @proactive_loop.before_loop
    async def _before_proactive(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=30)
    async def rss_loop(self):
        """Fetch the configured RSS feeds ([[rss.feed]]); news is only searched, it never wakes a persona."""
        try:
            status = await refresh_feeds(self.db)
        except Exception as e:  # a broken feed must never kill the loop
            print(f"[rss] refresh failed: {e!r}")
            return
        print(f"[rss] {', '.join(f'{name}: {s}' for name, s in status.items())}")

    # ------------------------------------------------------------------ commands

    @app_commands.command(name="bonk", description="Erase the current chat session memory for the selected persona")
    async def bonk(self, interaction: Interaction):
        """Erase the current chat session memory for the selected persona."""
        _persona = await self._persona_for(interaction)
        if not _persona:
            await interaction.response.send_message("No persona selected. Use /selectpersona to select one.", ephemeral=True)
            return
        if not self._can_manage(_persona, interaction.user.id):
            await interaction.response.send_message("只有角色擁有者或管理員可以清除共用的對話記憶。", ephemeral=True)
            return
        preview = self.state.bonk_preview(_persona.uid)
        if not preview["turns"] and not preview["notes"]:
            self.state.bonk(_persona.uid, purge_unconsolidated=False)
            await interaction.response.send_message(f"Session memory for {_persona.persona_name} has been erased.")
            return
        users_text = "、".join(preview["users"]) if preview["users"] else "（無）"
        await interaction.response.send_message(
            (f"⚠️ {_persona.persona_name} 的記憶為頻道共用，目前有以下尚未做夢整理的資料：\n"
             f"- 影響使用者（{len(preview['users'])} 位）：{users_text}\n"
             f"- 未整理對話：{preview['turns']} 輪\n"
             f"- 待整理筆記：{preview['notes']} 則\n"
             "（已整理進記憶頁的長期記憶不受影響）\n請選擇清除方式："),
            view=_BonkConfirmView(self.state, _persona, interaction.user.id),
            ephemeral=True,
        )

    @app_commands.command(name="goback", description="Revert the last interaction for the selected persona")
    async def goback(self, interaction: Interaction):
        """Revert the last interaction for the selected persona."""
        _persona = await self._persona_for(interaction)
        if not _persona:
            await interaction.response.send_message("No persona selected. Use /selectpersona to select one.", ephemeral=True)
            return
        if not self._can_manage(_persona, interaction.user.id):
            await interaction.response.send_message("只有角色擁有者或管理員可以回退共用的對話。", ephemeral=True)
            return
        result = self.state.goback(_persona.uid)
        if result:
            msg = f"The last interaction for {_persona.persona_name} has been reverted."
            if result.notes_deleted:
                msg += f"（同時清除了 {result.notes_deleted} 則該輪記下的筆記）"
            if result.was_consolidated or result.dreaming_in_progress:
                msg += "\n⚠️ 注意：該輪對話已進入或完成記憶整理，相關內容可能已寫入記憶頁，建議用 `/mymemory` 確認。"
            await interaction.response.send_message(msg)
        else:
            await interaction.response.send_message(f"No interactions to revert for {_persona.persona_name}.")

    @app_commands.command(name="currentpersona", description="Show the currently selected persona")
    async def current_persona(self, interaction: Interaction):
        """Show the currently selected persona."""
        _persona = await self._persona_for(interaction)
        if not _persona:
            await interaction.response.send_message("No persona selected. Use /selectpersona to select one.", ephemeral=True)
            return
        embed = Embed(title=f"Current Persona: {_persona.persona_name} (#{_persona.uid})", color=Color.blue())
        embed.add_field(name="is_public", value="Yes" if _persona.is_public else "No", inline=False)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="memo", description="Consolidate the selected persona's memory now (dreaming)")
    async def memo(self, interaction: Interaction):
        user = interaction.user
        _persona = await self._persona_for(interaction)
        if not _persona:
            await interaction.response.send_message("No persona selected. Use /selectpersona to select one.")
            return
        await interaction.response.defer(thinking=True)
        result = await self._dream_and_report(_persona, reason=f"manual by {user.name}")
        await interaction.followup.send(f"**{_persona.persona_name}**：{result.summary()}")

    @app_commands.command(name="mymemory", description="See what the selected persona remembers about you")
    async def my_memory(self, interaction: Interaction):
        _persona = await self._persona_for(interaction)
        if not _persona:
            await interaction.response.send_message("No persona selected. Use /selectpersona to select one.", ephemeral=True)
            return
        page = self.db.get_memory_page(_persona.uid, user_subject(interaction.user.id))
        pending = [n for n in self.db.list_memory_notes(_persona.uid, status="pending") if n.user_uid == interaction.user.id]
        text = page.content if page else "（還沒有關於你的記憶頁）"
        if pending:
            text += "\n\n**待整理的筆記**\n" + "\n".join(f"- {n.content}" for n in pending)
        await long_message_splitter(interaction, text, title=f"{_persona.persona_name} 記得的你", ephemeral=True)

    @app_commands.command(name="forgetme", description="Delete what the selected persona remembers about you")
    async def forget_me(self, interaction: Interaction):
        _persona = await self._persona_for(interaction)
        if not _persona:
            await interaction.response.send_message("No persona selected. Use /selectpersona to select one.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"確定要刪除 {_persona.persona_name} 關於你的記憶頁和筆記嗎？（原始對話紀錄會保留）",
            view=_ForgetConfirmView(self.state, _persona, interaction.user.id),
            ephemeral=True,
        )

    @app_commands.command(name="replymode", description="角色怎麼回覆 @：reactive 馬上回、passive 累積一陣子再一起回")
    @app_commands.describe(mode="不填就只顯示目前的設定")
    @app_commands.choices(mode=[
        app_commands.Choice(name="reactive：幾秒內回覆（同時的訊息合併成一次）", value=REPLY_REACTIVE),
        app_commands.Choice(name="passive：累積一陣子再一起回，像偶爾看一下手機", value=REPLY_PASSIVE),
    ])
    async def replymode(self, interaction: Interaction, mode: app_commands.Choice[str] | None = None):
        """Show or set how the selected persona answers mentions (mailbox mode)."""
        persona = await self._persona_for(interaction)
        if not persona:
            await interaction.response.send_message("No persona selected. Use /selectpersona to select one.", ephemeral=True)
            return
        current, _ = self.db.get_persona_flow(persona.uid)
        if mode is None:
            await interaction.response.send_message(f"{persona.persona_name} 目前是 {current}。", ephemeral=True)
            return
        if not self._can_manage(persona, interaction.user.id):
            await interaction.response.send_message("只有角色擁有者或管理員可以改回覆模式。", ephemeral=True)
            return
        self.db.set_persona_flow(persona.uid, reply_mode=mode.value)
        await interaction.response.send_message(f"{persona.persona_name} 的回覆模式：{current} → {mode.value}")

    proactive_cmd = app_commands.Group(name="proactive", description="角色主動找人聊天（雙方都要開啟）")
    _ON_OFF = (app_commands.Choice(name="開啟", value=1), app_commands.Choice(name="關閉", value=0))

    def _proactive_status(self, persona: Persona, user_uid: int) -> str:
        _, persona_on = self.db.get_persona_flow(persona.uid)
        channel_id, opted_in = self.db.get_user_flow(user_uid)
        lines = [f"- 你：{'願意' if opted_in else '不願意'}讓角色主動找你",
                 f"- {persona.persona_name}：{'會' if persona_on else '不會'}主動找人",
                 f"- 會在：{f'<#{channel_id}>' if channel_id else '（你還沒在頻道裡 @ 過角色）'}"]
        if not cfg("proactive", "enabled", False):
            lines.append("-# 目前整個功能沒有啟用（config 的 [proactive] enabled）")
        if (st := self.db.get_proactive_state(user_uid, persona.uid)) is not None:
            state = "暫停（連續沒回，等你先開口）" if st.stopped else f"間隔約 {st.interval_hours:g} 小時"
            lines.append(f"-# {state}，連續沒回 {st.ignored} 次")
        return "\n".join(lines)

    @proactive_cmd.command(name="me", description="要不要讓你選的角色偶爾主動找你聊天")
    @app_commands.describe(switch="不填就只顯示目前的設定")
    @app_commands.choices(switch=list(_ON_OFF))
    async def proactive_me(self, interaction: Interaction, switch: app_commands.Choice[int] | None = None):
        persona = await self._persona_for(interaction)
        if not persona:
            await interaction.response.send_message("No persona selected. Use /selectpersona to select one.", ephemeral=True)
            return
        if switch is not None:
            self.db.set_proactive_opt_in(interaction.user.id, bool(switch.value))
        await interaction.response.send_message(self._proactive_status(persona, interaction.user.id), ephemeral=True)

    @proactive_cmd.command(name="persona", description="選的角色會不會主動找（願意的）人聊天（擁有者或管理員）")
    @app_commands.describe(switch="不填就只顯示目前的設定")
    @app_commands.choices(switch=list(_ON_OFF))
    async def proactive_persona(self, interaction: Interaction, switch: app_commands.Choice[int] | None = None):
        persona = await self._persona_for(interaction)
        if not persona:
            await interaction.response.send_message("No persona selected. Use /selectpersona to select one.", ephemeral=True)
            return
        if switch is not None:
            if not self._can_manage(persona, interaction.user.id):
                await interaction.response.send_message("只有角色擁有者或管理員可以改這個設定。", ephemeral=True)
                return
            self.db.set_persona_flow(persona.uid, proactive=bool(switch.value))
        await interaction.response.send_message(self._proactive_status(persona, interaction.user.id), ephemeral=True)

    @commands.hybrid_command(name="peek", description="讓角色看看主人的 OBS 畫面（管理員限定）")
    @app_commands.describe(prompt="想問角色的話（可省略）")
    @_admin_or_owner_check()
    async def peek(self, ctx: commands.Context, *, prompt: str = ""):
        if not cfg("obs_peek", "enabled", False):
            await ctx.send("OBS peek 沒有啟用（config 的 [obs_peek] enabled）。", ephemeral=True)
            return
        if ctx.channel.id not in cfg("auth", "channel_list", []):
            await ctx.send("這個頻道不能使用 /peek。", ephemeral=True)
            return
        await ctx.defer()
        image_b64 = await fetch_obs_grid()
        if image_b64 is None:
            await ctx.send("看不到畫面耶…OBS peek 服務好像沒有開（scripts/peek_screen/obs_peek.py）。")
            return
        prompt = prompt.strip() or PEEK_DEFAULT_PROMPT
        user_dict = UserDict(uid=ctx.author.id, name=ctx.author.name, preferred_name=ctx.author.display_name)
        await self.handle_cache(user_dict, ctx.channel)
        persona = self._selected_persona(user_dict.uid)
        if not persona:
            await ctx.send("No persona selected. Use /selectpersona to select one.")
            return
        async with self.mailbox.lock(persona.uid):  # never races a mailbox batch of the same persona
            await self._run_persona_chat(ctx, user_dict, prompt, image_b64=image_b64, image_mime="image/jpeg",
                                         stored_prompt=f"[畫面截圖] {prompt}", persona=persona)


async def setup(bot: MyBot):
    cog_instance = LLMChatCog(bot)
    await bot.add_cog(cog_instance)


async def teardown(bot: MyBot):
    await bot.remove_cog("LLMChatCog")
    print("ai saved")
