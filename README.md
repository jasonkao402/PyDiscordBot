# PyDiscord_chat_bot

A Discord persona chat bot with a long-term memory hierarchy.

## Environment setup
```sh
uv sync                    # runtime deps (Python >= 3.12)
uv sync --extra obs        # + OBS screen peek service (opencv)
uv sync --extra analysis   # + jev_scoring.py / jev_postprocess.py (pandas, plotly, tqdm)
```
`pip install -r requirements.txt` also works for the runtime deps.

## Configure
Copy `config/config_example.toml` to `config/config.toml` and fill in the tokens.
Notable sections:
- `[llm_model]`: provider, model, and memory window sizes. `[llm_model.extra_body]` holds provider-specific request fields (e.g. OpenRouter `provider` routing).
- `[memory]`: long-term memory switches (agent tools, dreaming cadence, injection budgets, Jev hints).
- `[obs_peek]`: enables `/peek`.
- `[database] path`: SQLite file (default `llm_character_cards.db`). The schema migrates itself on start; back up the file before the first run of a new version.

## Run
```sh
uv run python setup_bot.py        # Discord bot + moderation web UI (http://localhost:8070)
uv run python headless_runner.py  # chat in the terminal (HEADLESS_PERSONA_ID / HEADLESS_USER_ID / HEADLESS_DB)
```

## Long-term memory
The layout follows Anthropic's [The components of agent memory](https://www.anthropic.com/research/components-of-agent-memory):

| Layer | Where | Written by |
|---|---|---|
| Transcripts | `chat_interactions` | every successful turn |
| Notes | `memory_notes` | the persona's `remember` tool (and migrated legacy `/memo` summaries) |
| Pages (wiki) | `memory_pages` (+ `memory_page_history`) | dreaming only; one page per user + one `shared` page per persona |
| Injected context | built per turn | persona index + the current speaker's page, size-capped |

- **Read path:** the persona calls `search_memory`. It searches pages, pending notes and older transcripts with BM25 + grep, fused with Reciprocal Rank Fusion; text is normalized with OpenCC t2s only for matching. With `agent_tools = false`, the top-k results are injected automatically instead.
- **Dreaming:** an offline consolidation pass (`/memo`, auto after `summary_memory_range` turns, or when idle). It rewrites pages with dates, sources and 已確認/未確認 tags. It rejects notes that contradict the transcripts and writes nothing if the model output is unusable.
- **Prompt layout:** a SillyTavern-style `[prompt_preset]` (main → before_char → persona card → after_char → memory index) forms a stable system prompt. Time, the speaker and the speaker's page go into a *depth 0* block in front of the latest message, and the session window is trimmed in chunks (`window_chunk`), so provider prefix caches keep hitting.
- **Providers:** `provider_dream` / `model_dream` can send dreaming (few, large requests) to a different, e.g. per-request-billed, provider. `/usage` shows requests, tokens and cache hits per model per day.
- **Jev:** analyzes each turn in the background. Its scores are hints for dreaming, never a filter.
- **User commands:** `/mymemory`, `/forgetme`. Admin: `/memorypage`, `/chathistory`.

### Backfilling old history into pages
History from before the memory hierarchy is marked consolidated by the migration, but no pages are built from it. To build them:
```sh
uv run python backfill_memory_pages.py                 # plan + estimate (no LLM calls)
uv run python backfill_memory_pages.py --persona 21    # replay one persona's history, oldest first
uv run python backfill_memory_pages.py --all --yes --max-batches 20
```
The tool can be resumed, stops at `[usage.daily_limits]`, and can run next to the bot (page writes are version-checked). Back up the DB first.

## OBS screen peek (`/peek`, admin only)
```sh
uv run python peek_screen/obs_debug.py   # find the camera index of the OBS virtual camera
uv run python peek_screen/obs_peek.py    # serves http://127.0.0.1:8900/grid
```
Then set `[obs_peek] enabled = true`. Session memory stores only `[畫面截圖] <prompt>`, never the image itself.

## Tests
```sh
uv run python -m unittest db_unittest memory_unittest
uv run python seed_test_persona.py   # synthetic persona「小橘（測試）」+ fake history for trying remember / search_memory
```
The seed script refuses to write into a database that has any non-test persona; see its docstring for test prompts.
