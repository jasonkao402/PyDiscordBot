"""Chat with a persona from the terminal, with the full memory hierarchy, without Discord.

Commands:
  exit | quit            leave
  dream | memo           run one consolidation (dreaming) pass now
  recall <query>         show search_memory results with RRF scores
  page [shared|<uid>]    show a memory page (default: your own)
  notes                  list pending notes
  history                show the current session memory
  usage [YYYY-MM-DD]     LLM requests / tokens used today (or that day)
Env: HEADLESS_PERSONA_ID, HEADLESS_USER_ID, HEADLESS_DB (defaults: 1, first admin, config [database] path).
"""
from __future__ import annotations

import asyncio
import logging
import os

import uvicorn

from cog_dev import web_api
from cog_dev.moderation import PendingMessageManager
from config_loader import cfg
from helper_func.chat_context_manager import ChatContextManager
from helper_func.utilFunc import UserDict
from persona_db.DatabaseModels import SHARED_SUBJECT, user_subject
from persona_db.PersonaDatabase import DiscordUser, Persona

logging.basicConfig(level=logging.INFO)

debug_persona_id = int(os.environ.get("HEADLESS_PERSONA_ID", "1"))
debug_user_id = int(os.environ.get("HEADLESS_USER_ID", "0")) or cfg("auth", "admin_list", [0])[0]


async def fake_cog_chatbot():
    state = ChatContextManager(db_path=os.environ.get("HEADLESS_DB") or None)
    db = state.db
    models = await state.llm_api.get_available_models()
    print("Available models:")
    print("\n".join([f"- {m}" for m in sorted(models)]))

    _persona = db.get_persona_no_check(debug_persona_id)
    assert isinstance(_persona, Persona), f"Persona #{debug_persona_id} not found"
    print(f"Using persona: {_persona.persona_name}")

    _user = db.get_discord_user(debug_user_id)
    assert isinstance(_user, DiscordUser), f"User {debug_user_id} not found"
    user_dict = UserDict(
        uid=_user.user_uid, name=_user.preferred_name or "User", preferred_name=_user.preferred_name, descr=_user.descr
    )
    state.discord_user_cache[user_dict.uid] = user_dict
    print(f"Using user: {user_dict.effective_name}\nFull info:\n{user_dict}")
    print(f"Rehydrated {state.ensure_session(_persona.uid)} turns of session memory.")

    while True:
        # example message: 哈基亞，你今天的日程計劃如何?
        user_prompt = (await asyncio.to_thread(input, f"{user_dict.effective_name}: ")).strip()
        command, _, arg = user_prompt.partition(" ")
        command = command.lower()
        if command in {"exit", "quit"}:
            break
        if not user_prompt:
            continue

        if command in {"dream", "memo"}:
            print("Dreaming...")
            result = await state.dream(_persona)
            print(result.summary(), f"\nTokens: {result.token_usage}")
        elif command == "recall":
            for hit in state.search_memory(_persona, arg, user_dict.effective_name, top_k=8):
                print(f"{hit.score:.4f}  [{hit.doc.kind} {hit.doc.date} {hit.doc.label}] {hit.doc.text[:160]}")
        elif command == "page":
            subject = SHARED_SUBJECT if arg == "shared" else user_subject(int(arg) if arg else user_dict.uid)
            page = db.get_memory_page(_persona.uid, subject)
            print(f"--- {subject} v{page.version}\n{page.content}" if page else f"(no page {subject})")
        elif command == "notes":
            for note in db.list_memory_notes(_persona.uid, status="pending"):
                print(f"note#{note.note_uid} user={note.user_uid}: {note.content[:200]}")
        elif command == "usage":
            print(state.usage_report(arg or None))
        elif command == "history":
            for i, ci in enumerate(state.llm_api.inspect_memory(_persona.uid), 1):
                print(f"{i:2d}. {'✅' if ci.is_memorized else '🕘'} {ci.user_display_name}: {ci.user_prompt[:60]} | {ci.main_content[:60]}")
        else:
            print("Processing...")
            response = await state.chat(_persona, user_dict, user_prompt)
            if response._code != 200 or response.interaction is None:
                print(f"Error during chat: {response.response_text}")
                continue
            for name, args, result in response.tool_log:
                print(f"🔎 {name}({args}) -> {result[:200]!r}")
            print(str(response))
            jev = await state.analyze_turn(_persona, user_dict, response.interaction)
            print(f"Jev: {jev}")
            print(f"📊 {state.usage_brief()}", *state.pop_quota_alerts(), sep="\n")
            if state.should_dream(_persona.uid):
                print("Auto-dream threshold reached, dreaming...")
                print((await state.dream(_persona)).summary())

    await state.cleanup()


async def main():
    pending_manager = PendingMessageManager(update_callback=web_api.push_update)
    web_api.pending_manager = pending_manager

    bot_task = asyncio.create_task(fake_cog_chatbot())

    # Run web API in background
    host = cfg("webui", "host", "localhost")
    port = cfg("webui", "port", 8070)
    uvicorn_config = uvicorn.Config("cog_dev.web_api:app", host=host, port=port, log_level="info")
    server = uvicorn.Server(uvicorn_config)
    api_task = asyncio.create_task(server.serve())

    try:
        # Wait until the user quits the chatbot
        await bot_task
    except asyncio.CancelledError:
        pass
    finally:
        # Gracefully shut down the web server
        print("\nShutting down web server...")
        server.should_exit = True
        await api_task


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nProgram properly terminated.")
