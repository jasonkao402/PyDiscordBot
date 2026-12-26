# GEMINI.md — Collaboration Guide & Repo Conventions

> Read this at the start of every session alongside `KNOWLEDGE_TRANSFER.md` (which holds deeper historical design decisions).

## 1. Team Roles & Collaboration Flow

- **Owner (human, repo author)**: Designer & decision maker. Picks architectures, models, and cost/quality trade-offs; tests in real Discord and runs anything touching real user data; decides when to merge and push.
  - Learns by doing — **always explain the reasoning and trade-offs** behind designs (including prompt engineering and NLP/systems mechanics), not just the final patch.
- **Agent (implementer, reviewer, tester)**:
  - **Propose before major changes**: inspect the code first, present findings/plans with exact file evidence, and wait for approval or redirection.
  - **Stay in role**: flag cross-role issues, hidden side effects, or design edge cases instead of silently working around them.
  - **Measure empirically**: verify thresholds and heuristics on synthetic benchmarks before hardcoding numbers (e.g., local Jev dedupe thresholds were calibrated on 25 synthetic cases).
  - **Communication**: concise Traditional Chinese (English for technical terms/identifiers), with clickable `file://` links for referenced files and lines.

## 2. Safety, Privacy & Cost Boundaries

- **Never read or modify real chat databases** (`llm_character_cards.db`). Always test against `:memory:` or synthetic temp DBs built with `scripts/seed_test_persona.py` (which refuses to touch DBs with non-test personas).
- **Never make paid LLM API calls without explicit owner approval.**
- **Local Jev** in the dev container is free and reachable at `http://host.docker.internal:8017` (`model = "jev-latest"`, see `jev_curl`). Remember `compression=False` for `AsyncTypeSafeClient` and pass a non-empty `api_key` (e.g. `"local"`).

## 3. Git Workflow

- Work on dedicated branches (`feat/...`, `fix/...`, `refactor/...`); do not develop directly on `master` unless asked.
- **Commit snapshots on your own** on a feature branch, once a step works and its tests pass. No need to ask; the owner reviews and tests live before merging.
- **Only the owner merges into `master`**, and only the owner rewrites existing commits (amend, rebase, reset), unless explicitly requested. A reviewing agent (B) does not commit.
- **Split commits by topological phase**, keeping every intermediate commit runnable and passing tests.
- **Merges into `master` use `--no-ff`** to preserve branch history.
- **Never push to remote** unless explicitly requested.
- Never stage or modify unrelated working-tree changes or untracked files.

## 4. Architecture & Codebase Invariants

### Decoupled Bot & WebUI
- `setup_bot.py` is a **pure Discord bot** (no Uvicorn). It connects to an optional standalone WebUI over localhost HTTP via `helper_func/webui_bridge.py` (`RemotePendingMessageManager` + `WebUIBridge`).
- `run_webui.py` runs **standalone** against SQLite WAL (`webui/store.py::MemoryStore`) with zero import-time dependency on `discord.py`, `openai`, `LLMAPI`, `JevAPI`, or `config.toml` (the four modules are enforced by `TestRunsWithoutBotModules`). Helpers that need `discord.py` go in `helper_func/discord_util.py`, never in `utilFunc.py`, which the WebUI imports.
- **Moderation behavior**:
  - WebUI unreachable (`ConnectError` / `ConnectTimeout`) → **0 s bypass** (send immediately).
  - WebUI running, **0 browser tabs on `/ws`** → WebUI immediately returns `send` (**0 s bypass**).
  - Browser tab connected on `/ws` → enters moderation queue (Send / Hold / Edit / Reject).
  - WebUI drops *mid-moderation* → **fail-closed (`REJECTED`)** by default so a HELD reply is never accidentally sent.
- Keep `scripts/webui_dev.py` and `scripts/headless_runner.py` working in-process (run them as `python -m scripts.<name>` from the repo root).

### Memory Hierarchy
- Layers: `chat_interactions` (transcripts) → `memory_notes` → `memory_pages` → injected context (`memory_index` in cacheable system prompt, speaker page in depth 0).
- `memory_pages` is the **live** table; `memory_page_history` is a **write-only archive** of prior versions (only read for dashboard version diffs/restore).
- Manual page edits use optimistic locking (`expected_version` → `409 Conflict` on mismatch) and archive the previous version via `upsert()`.
- `/goback` (and transcript deletion) atomically deletes the turn's `pending` notes via `revert_chat_interaction()` so orphaned notes cannot leak into dreaming.
- **Avoid growing hardcoded keyword lists** (like `CHANGE_MARKERS`). Live duplicate-vs-update detection uses two-stage local Jev (`note_coverage(..., check_change_markers=False)` → `JevAPI.check_note_duplicate()`, fail-open on error); `CHANGE_MARKERS` is frozen as an offline-only fallback.
- System prompt must remain byte-identical across turns/speakers for prefix caching; depth 0 is never stored in history.

### WebUI Security & Frontend Rules
- Strict CSP (`script-src 'self'`, `style-src 'self'`, no inline scripts or styles).
- **Zero HTML parsing sinks** (`innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, inline `on*=`). Always construct DOM via `webui/static/js/dom.js::el()` with `textContent` (enforced by `TestNoHtmlParsingInFrontend`).
- All mutating endpoints under `/action/*` and `/api/memory/*` require `Depends(require_same_origin)`; `/internal/*` requires loopback client or matching `[webui] internal_token` (`X-Internal-Token`).
- Every `GET` endpoint in `webui/memory.py` must never write to SQLite (`test_nothing_writes_to_the_database`).
- Serialize Discord IDs and `msg_uid` (`time_ns()`) as **strings** in JSON (they exceed JS's `2^53` safe integer limit).
- Use `rem` (not nested `em`) for textareas inside tables/cards to avoid compounded font-size shrinkage.

## 5. Dev Container & Verification

- **Offline test suite**: `.venv/bin/python -m unittest discover -s tests -t .` (currently 196 tests).
- **Lint**: run `.venv/bin/ruff check <modified files>` before finishing; keep all added/edited lines warning-free.
- **`config/config.toml` in the dev container holds real keys**: never print or copy its values (key names are fine: `scripts/check_config.py`), and don't rely on it in tests: call `tests.fake_config.install()` before importing modules that read config at import time (`llm_agent_API`, `jev_API`, `setup_bot`).
- **`.venv` isolation**: the container's `.venv` is a named Docker volume separate from host WSL; never patch third-party files under `.venv/lib/` (handle library quirks in repo code, e.g. `warnings.catch_warnings()` around `import jieba` in `helper_func/long_term_memory.py`).
