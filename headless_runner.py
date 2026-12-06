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
import contextlib
import logging
import os
import sys
import threading

from config_loader import cfg
from helper_func import moderation
from helper_func.chat_context_manager import ChatContextManager
from helper_func.moderation import PendingMessageManager
from helper_func.turn_trace import TraceRecorder
from helper_func.utilFunc import UserDict
from persona_db.DatabaseModels import SHARED_SUBJECT, user_subject
from persona_db.PersonaDatabase import DiscordUser, Persona
from webui.app import build_server

logging.basicConfig(level=logging.INFO)

debug_persona_id = int(os.environ.get("HEADLESS_PERSONA_ID", "1"))
debug_user_id = int(os.environ.get("HEADLESS_USER_ID", "0")) or cfg("auth", "admin_list", [0])[0]


class StdinLines:
    """Terminal lines for the chat loop, without ever holding up Ctrl+C.

    Not `asyncio.to_thread(input)`: that thread belongs to the loop's default executor, which asyncio.run() and the
    interpreter's exit both wait for, so the process hung until Enter. Not input() in a daemon thread either: it
    reads through C stdio and holds the stdin FILE lock while waiting, and glibc's exit() takes every FILE lock, so
    exit deadlocks. os.read holds no lock, and a daemon thread blocked in it is simply dropped at exit.
    """

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.lines: asyncio.Queue[str | None] = asyncio.Queue()  # None = end of input
        self.encoding = sys.stdin.encoding or "utf-8"
        if os.name != "nt":  # Windows keeps plain input(): see readline()
            threading.Thread(target=self._read_forever, name="stdin-reader", daemon=True).start()

    def _read_forever(self) -> None:
        pending = b""
        while True:
            try:
                chunk = os.read(sys.stdin.fileno(), 4096)
            except OSError:
                chunk = b""
            if not chunk:  # Ctrl+D at the start of a line, or stdin closed
                self._put(None)
                return
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                self._put(line.decode(self.encoding, errors="replace").rstrip("\r"))

    def _put(self, item: str | None) -> None:
        with contextlib.suppress(RuntimeError):  # the loop is already closed: we are exiting anyway
            self.loop.call_soon_threadsafe(self.lines.put_nowait, item)

    async def readline(self, prompt: str) -> str:
        """The next line, without its newline. Raises EOFError on Ctrl+D."""
        if os.name == "nt":  # os.read on a Windows console returns code-page bytes; the glibc lock issue is Linux-only
            return await asyncio.to_thread(input, prompt)
        print(prompt, end="", flush=True)
        line = await self.lines.get()
        if line is None:
            raise EOFError
        return line


async def fake_cog_chatbot(state: ChatContextManager):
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

    stdin = StdinLines()
    while True:
        # example message: 哈基亞，你今天的日程計劃如何?
        try:
            user_prompt = (await stdin.readline(f"{user_dict.effective_name}: ")).strip()
            # user_prompt = input(f"{user_dict.effective_name}: ").strip()
        except EOFError:  # Ctrl+D
            print()
            break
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


async def main():
    pending_manager = PendingMessageManager()
    moderation.pending_manager = pending_manager
    traces = TraceRecorder(limit=int(cfg("webui", "trace_limit", 200)))
    state = ChatContextManager(db_path=os.environ.get("HEADLESS_DB") or None, traces=traces)

    bot_task = asyncio.create_task(fake_cog_chatbot(state))

    # Run the dashboard in the same event loop
    server = build_server(pending_manager, lambda: state, traces=traces, host=cfg("webui", "host", "localhost"),
                          port=cfg("webui", "port", 8070))
    api_task = asyncio.create_task(server.serve())

    try:
        done, _ = await asyncio.wait(
            {bot_task, api_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        # Re-raise if either task failed with an unexpected exception
        for task in done:
            task.result()
    except asyncio.CancelledError:
        pass
    finally:
        if not bot_task.done():
            bot_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await bot_task

        print("\nShutting down web server...")
        server.should_exit = True
        await api_task
        await state.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nProgram properly terminated.")
