# Knowledge Transfer: PyDiscordBot memory overhaul

_Last updated 2026-12-01 · branch `master`; the dashboard turn debugger (phases A–C below) is uncommitted_

## 1. Project snapshot
- **Goal:** a Discord persona chat bot whose personas remember people over long periods without the prompt growing without bound.
- **Phase:** the overhaul is done and tested on synthetic data. Next comes the owner's rollout on the real database.
- **Status:**
  - Phase 0, the code-review bug fixes, is done: Linux startup, DB migrations, image leak into memory, failed replies being stored, moderation reject, and others.
  - Phase 1, the long-term memory hierarchy, is done: tools, dreaming, Jev hints, usage counters, cache-friendly prompt layout, multi-provider routing.
  - Phase 2, OBS `/peek`, is done.
  - Also done: the `backfill_memory_pages.py` history tool, README rewrite, cost experiments on OpenRouter.
  - Config format change (2026-11-30): model ids moved into `[api_token.<name>] model`.
  - Dashboard as a developer monitor (2026-12-01): turn debugger, billing-aware health strip, docked moderation rail, `webui_dev.py`.
  - Fewer requests per tool turn (2026-12-02): `[api_token.<name>] parallel_tool_calls` (sent only next to `tools`) and `[memory] remember_inline` (reply text + only `remember` = 1 request). Read-only Memory page in the dashboard.
  - Duplicate notes + search crowding (2026-12-02, found by the owner with the Memory page's search probe): the `/setname` self-introduction sits in every depth 0 and the model noted it again each turn, with no check on write; duplicate pending notes then filled the search top-k. Fixed with a labelled self-intro + a rule line, and `ChatContextManager.already_known()` (word coverage ≥ `[memory] note_dedupe_threshold` 0.7 against the self-intro, this turn's notes, pending notes, the speaker's and shared page entries; a change/negation word the source lacks, e.g. 「不喜」, always counts as news). Search: page entries carry their heading, so a title word matched every entry; a content-only BM25 list now ranks real matches first. Decided: the self-intro stays a per-turn profile, not memory (it is user-editable; a copy in pages would go stale).
  - Tests: 160 offline unit tests (`db_unittest.py`, `memory_unittest.py`, `webui_unittest.py`) pass, apart from one timing flake (section 5).

## 2. Team and roles
| Who | Role | Strengths / boundaries |
|---|---|---|
| Owner (human, repo author) | Designer and decision maker. Picks models and providers, sets budgets, approves plans, tests in Discord, runs anything touching real user data, merges and pushes. | Learns by doing. Wants the reasoning behind designs, including prompt engineering. Decides cost/quality trade-offs. |
| Claude Code agent | Implementer, reviewer, tester. Plans (plan mode), implements on a branch, tests on synthetic data, measures within an explicit budget, reports numbers. | Never reads real chat data. Asks before paid API calls beyond the granted budget. Commits only when asked, split by phase. |

**Find your role, stay in it, and flag cross-role issues to the human instead of silently fixing them.**

**Flow:**
1. The agent proposes a plan or finding with evidence.
2. The owner approves or redirects.
3. The agent implements and tests on synthetic data, then reports results and anything uncertain.
4. The owner tries it for real and asks for commits.

## 3. Design intent (why things are the way they are)
- **Memory hierarchy, not "summarize then top-k".** The owner rejected the naive first plan and pointed to Anthropic's "The components of agent memory". The layers are: transcripts → notes → wiki pages → a small injected context. An offline "dreaming" pass sits between them.
- **Jev is a hint, never a filter.** Measured: "下週三期中考" scored memorable 0.22, and "芒果過敏" scored 0.37. A fixed gate would have dropped both. The article also reports that fixed salience rules over-filter.
- **The model judges salience.**
  - `remember` is described as "when the user asks or it's clearly worth remembering".
  - The dream prompt states a purpose, not a procedure.
  - Only two formats are mandatory, and each has a consumer: the page's first line `# 名字：摘要` feeds the index, and the `（日期，來源，已確認/未確認）` tags feed the "uncertain tone" rule.
- **Dreaming is fail-closed and checked against evidence.**
  - Transcripts beat notes; every note gets a verdict with a reason.
  - The model may only rewrite pages it was shown in full.
  - Unusable output means nothing is written.
  - Writes are version-checked, which makes it safe for the bot and the backfill tool to run at the same time.
  - A neutral "organizer" role, without the persona card, keeps pages factual even when chats are roleplay.
- **Lexical retrieval (owner's choice):**
  - BM25 + grep, fused with RRF; OpenCC t2s is applied only for matching, so jieba segments Traditional Chinese correctly.
  - Names (people, the persona) only boost a hit, they never qualify it.
  - The tool description tells the model about the vocabulary-mismatch weakness so it expands queries itself ("樂器" → "吉他").
  - Embeddings were deferred, not rejected. They would be a third RRF list, with the model taken from a provider section like every other model.
- **Session memory is shared per persona** (owner's choice: a persona is a channel member). Because of that, `/bonk` and `/goback` are limited to the persona owner and admins.
- **The prompt layout is designed for prefix caching** (SillyTavern-style):
  - The system prompt holds only stable text: main → before_char → card → after_char → memory index.
  - Time, speaker, the speaker's page and fallback search hits go into a depth-0 block merged into the latest user message. It is not a trailing system message, because some Gemini-compatible gateways move system messages to the front. It is never stored in history.
  - The session window is trimmed in chunks (`window_chunk`, 14→21→14) instead of sliding one turn at a time.
- **The model follows the provider (owner, 2026-11-30):** the owner switches providers often, and a new provider almost always means a new model id, while picking another model never changes the provider. So no config key names a model apart from its provider.
  - Chat: `provider_llm` + that section's `model`. `/selectmodel` picks another model on the same provider until restart.
  - Dreaming: `provider_dream` + that section's `model`, unaffected by `/selectmodel`. Empty `provider_dream` means whatever chat uses, `/selectmodel` included.
  - `model_dream` was removed on purpose. For another model on the same service, add a second provider section.
  - No fallbacks (owner chose a hard cut): a chat provider without `model` stops startup; a dream provider without one fails the dream rather than billing the chat provider. Old keys and `[llm_model.extra_body]` are not read.
  - Chat provider/model changes need a restart (owner's choice); `/toml` shows what is in use and what the file says.
- **Routing choice (owner, 2026-11-29):**
  - Chat runs on OpenRouter `deepseek/deepseek-v4.1-flash-1017`, pinned to `wafer/mxfp4`. Wafer was chosen for latency and throughput; it is not the cheapest.
  - Dreaming and backfill run on a per-request-billed Gemini proxy (`抗截断-pg-gemini-4-hydrogen`, 200 free requests a day). Few but large requests fit that billing; many small cacheable requests fit token billing.
- **Reasoning is off for chat, and the memory rules are strict.** Measured: reasoning tokens made up about half of the output, and output about 70% of the cost. With reasoning off, the old soft rule skipped `search_memory`. The strict rule "說不記得之前一定要先查過" fixed it (see section 7).

**Rejected or deferred:**

| Option | Status | Why |
|---|---|---|
| Hard Jev gate | rejected | over-filters important facts |
| Per-user sessions | rejected | owner wants a shared persona |
| Storing images in memory | rejected | base64 leaked into every later request |
| Trailing system message for depth 0 | rejected | some gateways move it to the front |
| One-by-one sliding window | rejected | defeats the prefix cache |
| Moderation HOLD timeout and web-UI auth | deferred | owner did not pick that track |
| Pre-retrieval into depth0 while keeping the tools | deferred (2026-12-02) | owner chose parallel tool calls + remember-inline first; revisit if search turns still cost too many requests |
| Jev as a pre-reply screen ("預審") | deferred (2026-12-02) | typesafe-sdk has no free-text output (can't write queries); it would sit on every reply's critical path and send other users' names to Jev |

## 4. Architecture and key mechanics
- **A chat turn:** `cog/llm_chat.py::_run_persona_chat` → `ChatContextManager.chat` (`helper_func/chat_context_manager.py`).
  1. `ensure_session` reloads recent turns from the DB if needed.
  2. `build_prompt_layout` builds the prompt (`helper_func/prompt_preset.py`).
  3. `LLMAPI.persona_chat_oneshot` runs the tool loop, at most `max_tool_rounds`, then forces an answer with `tool_choice=none`.
  4. The moderation queue holds the reply (6 s).
  5. On success only: the same `ChatInteraction` object is saved to session and DB (one `msg_uid`), and buffered notes are written.
  6. In the background: Jev `analyze_turn` runs, and auto-dream fires if `should_dream`.
- **Storage** (`persona_db/`, schema in `DDL.txt`):
  - `chat_interactions` (transcripts, Jev columns, `consolidated_at`), `memory_notes`, `memory_pages` + `memory_page_history`, `llm_usage`.
  - Migrations: an idempotent `_ensure_column` runs every start; one-time data migrations are tracked with `PRAGMA user_version`. v1 turns old `/memo` summaries into notes and marks old transcripts consolidated.
- **Search:** `helper_func/long_term_memory.py`. `MemoryRetriever.corpus` covers page entries, *pending* notes only, and transcripts outside the session window. `search` fuses BM25 and grep with `rrf_fuse`.
- **Dreaming:** `ChatContextManager._consolidate`, shared by `dream()` and `backfill_batch()`. Triggers:
  - `summary_memory_range` unconsolidated turns
  - the idle loop (`dream_idle_minutes`)
  - `/memo`

  There is a per-persona lock plus a retry backoff.
- **Providers and cost:** `_ProviderPool` per `[api_token.<name>]`, which must have a url. `model` and `extra_body` are per provider (`provider_model()`, `LLMAPI.model_for()`, `ChatContextManager.dream_route()`). A usage hook records every request into `llm_usage`; see it with `/usage` and `[usage.daily_limits]`.
- **Backfill:** `backfill_memory_pages.py`. It replays transcripts that have `is_memorized=1 AND consolidated_at IS NULL`, oldest first, can be resumed, and is quota-aware.
- **Test data:** `seed_test_persona.py` creates the persona 小橘（測試）, 3 users and fake October history, and refuses to touch DBs that contain non-test personas. `headless_runner.py` runs the whole stack in a terminal.

## 5. Current state
**Works** (verified on synthetic data with real LLMs: free hydrogen, plus about $0.0103 of OpenRouter):
- `remember` → note → dream → page.
- `search_memory`, including retrying with synonyms.
- Wrong notes are rejected; legacy notes are integrated and tagged 未確認.
- Rehydration after restart; `/bonk` stays in effect across restarts.
- Prefix caching on Wafer: 72–84% hit rate with the new layout, versus 21% with the old one.
- Backfill CLI end to end; `/usage`.
- All 5 cogs load on Linux; 27 slash commands.

**Partial / unverified:**
- Roleplay quality with reasoning off has not been judged by a human (unverified).
- The real database has not been migrated or backfilled yet. The owner runs this.
- Cache hit rate on real traffic and with real cache TTLs (unverified).
- Real persona cards may contain `{{time}}`/`{{user}}`. The bot prints a one-time warning; the agent has not seen the cards.

**Not done / known issues:**
- Moderation HOLD has no timeout, so a held reply waits forever, and the web UI has no auth.
- `cog_dev/response_parsing.py` is unused.
- `db_unittest.py::test_list_visible_for_user` is flaky: it expects the first public persona to be listed first, but the query sorts by `updated_at DESC` (millisecond timestamps), so it fails when the inserts straddle a millisecond.
- `ruff check .` with the repo's strict config reports many pre-existing style findings, mostly unittest-style assertions in the test files.
- Dashboard (`webui/`): re-scoped on 2026-12-01 (grill-me session) as a *developer monitor*. Phases A–C are done: `helper_func/turn_trace.py` records every chat turn (requests, full tool results, prompt layout + "system prompt unchanged" check), kept in memory since boot. The page has a Turns view, a billing-aware health strip (`/api/health`), a moderation rail, and (phase E, 2026-12-02) a read-only Memory view (`webui/memory.py`: pages + history diffs, notes, dream status, a search probe that runs the real `search_memory`; a test asserts the endpoints never write). Plan with the agreed decisions: `~/.claude/plans/sleepy-humming-eagle-of-1d45aaed-aa4d-44ee-b8d6-a3c52b8bde43.md`. The old plan's LLM charts / chat activity are deferred; re-grill before building them. One `TraceRecorder` is created by the entry point and shared by `ChatContextManager(traces=)` and `build_server(traces=)`. The moderation queue lives in `cog_dev.moderation.pending_manager`, read through `get_pending_manager()`.
- `setup_bot.run_discord` reads the Discord token from `[api_token] discord`, but `config_example.toml` (a94b4dd) moved it to `[discord_bot] token`. A config that follows the example fails at startup with "Missing [api_token].discord". Not fixed yet.

## 6. Open questions and next steps
1. **Owner:** migrate `config/config.toml`; the bot does not start until the chat provider has a `model`. Add `model` to each provider in use (above its `.extra_body` header), rename `[discord_bot] directory` to `cog_directory`, and delete `model_main`, `model_dream`, `model_jev`, `model_debug`, `model_embed` and `reply_format`. Also set `[usage.daily_limits]`.
2. **Owner:** back up the real DB, start the bot (the migration runs), then run `backfill_memory_pages.py` first as a dry run and then for real. About 1,271 turns, roughly 32 requests at 40 per batch.
3. **Owner:** judge persona voice with reasoning off. If it's worse, measure reasoning on or a low effort setting; budget is left on the $0.1 OpenRouter test key.
4. **Owner:** review and commit the routing change. `headless_runner.py` and `.vscode/settings.json` have separate, unrelated uncommitted edits.
5. **Agent:** if the owner wants it, the moderation track: HOLD timeout, a token for the web UI, and making `TIME_WINDOW` configurable.
6. **Agent:** if lexical misses persist, an evaluation harness ("probe": memory on vs off) and an embedding ranker as a third RRF list.

## 7. Gotchas
- `seed_test_persona.py` is the only source of database for testing.
- **Paid API calls need the owner's OK.** Test with the free hydrogen model (200 requests a day). The OpenRouter test key has a hard $0.1 limit, with about $0.0103 used.
- On Python 3.14, typesafe-sdk zstd-compresses request bodies and the local Jev server answers 415. `JevAPI` therefore sends `compression=False` unless the provider config sets it.
- Jev and typesafe urls are base urls; the SDK appends `/v1/systemone` itself.
- In `config.toml`, `model` must come before any `[api_token.<name>.extra_body]` header. After it, TOML reads it as `extra_body.model`.
- An empty provider `url` used to make the OpenAI SDK send that key to api.openai.com. It now raises; keep that check.
- Depth 0 must stay out of stored history, and the system prompt must stay byte-identical between turns. `memory_unittest.py::test_prefix_is_stable_across_turns_and_speakers` guards this.
- `memory_unittest.py` sets `config_loader.config_toml` before importing modules that read config at import time. Keep that order.
- In discord.py, `app_commands.check` (`is_admin_check`) is for slash commands; hybrid commands need `commands.check`.
- The shell is zsh: `$VAR` does not word-split (use `${=VAR}`), and an unmatched glob aborts the command (use `find … -delete`).
- Dev container (`.devcontainer/`): the container's `.venv` is a named volume mounted over the workspace `.venv`. The WSL `.venv` points at a uv Python under `/home/rabbi/.local/share/uv/python`, which the container doesn't have, so a shared `.venv` would be rebuilt by `uv sync` and break on the host side.
- No `config/config.toml` exists in the WSL checkout, so `import setup_bot` fails at import time (modules read config then). Check imports with `fake_config.install()` first.
- Don't stop `webui_dev.py` with `pkill -f "<its args>"` from a shell whose own command line contains that pattern: it kills the shell too. Use the PID. SIGTERM is handled, and the temp dir is deleted.
- The owner wants commits split by phase, with intermediate commits that still run (the agent checked them in temporary worktrees).

## 8. Glossary
| Term | Meaning |
|---|---|
| Dreaming / dream | Offline LLM pass that turns transcripts and notes into memory pages |
| Depth 0 | Volatile prompt block placed right before the user's latest words |
| Legacy turns | History marked consolidated by migration v1 but never dreamed (`consolidated_at IS NULL`) |
| Jev | Local typesafe-sdk classifier (intent, topic, memorable, decision_impact) |
| hydrogen | `抗截断-pg-gemini-4-hydrogen` on the ggchan proxy (per-request billing) |
| Wafer | The OpenRouter provider endpoint `wafer/mxfp4` used for chat |
