# Knowledge Transfer: PyDiscordBot

_Last updated 2026-12-05 · see `GEMINI.md` for collaboration habits, safety rules, and dev container conventions._

## 1. Project Snapshot
- **Goal:** A Discord persona chatbot whose personas remember people across days/months without unbounded prompt growth.
- **Rollout status:** Real `config.toml` migrated, real DB backed up and backfilled via `backfill_memory_pages.py`, running live.
- **Completed milestones:**
  - **Memory hierarchy & cost routing:** `chat_interactions` → `memory_notes` → `memory_pages` (+ `memory_page_history` archive) → cacheable `<記憶索引>` + depth-0 speaker page. Provider-scoped `[api_token.<name>] model`, parallel tool calls, `remember_inline` (1 request/turn), OBS `/peek`, `/usage`.
  - **Atomic undo/wipe (2026-12-03–05):** `/goback` atomically deletes the reverted turn's `pending` notes (`revert_chat_interaction()`); `/bonk` atomically deletes all `pending` notes and unconsolidated (`is_memorized=0`) turns (`bonk_persona()`) while preserving consolidated history and pages.
  - **Two-stage Jev semantic dedupe (2026-12-03):** Replaces growing `CHANGE_MARKERS` keyword lists for `remember` deduplication when local Jev is enabled.
  - **Decoupled Bot & WebUI (2026-12-04):** Split into pure Discord bot (`setup_bot.py`) + standalone WebUI (`run_webui.py`) over SQLite WAL and one-way localhost HTTP.
  - **WebUI Developer & Memory Tools (2026-12-04–05):** Memory page editor (optimistic lock + version history + one-click restore + oversize badge), pending/rejected note manager (collapsible), search probe transcript cleaner (edit/delete `chat_interactions` + collapsible hits), Persona card editor + Prompt Structure Preview popup (`sys`/`user`/`bot` + `prompt_preset.*` segments), `Cache-Control: no-cache` on `/static`, `jieba` Python 3.12 `SyntaxWarning` silenced cleanly.
  - **Incremental `ops` dreaming (2026-12-05):** Numbered-entry CRUD ops (`[memory] dream_mode = "ops"`, default) with 5 fixed Jev-aligned sections, byte-for-byte line-span patching, fail-closed validation, and newline-safe truncation.
  - **Tests:** 177 offline unit tests (`db_unittest`, `memory_unittest`, `webui_unittest`) passing.

## 2. Owner's Thought Process & Design Philosophy
- **Empirical & iterative (game-dev / systems mindset):** Prefers verifying hypotheses on small synthetic benchmarks before hardcoding rules or committing to heavier infrastructure. Always explain the *why* and trade-offs (prompt engineering, NLP, systems mechanics), not just patches.
- **Anti-bloat / anti-whack-a-mole:** Explicitly pushed back on growing hardcoded keyword lists (`CHANGE_MARKERS`) and unbounded section names → led to reusing local Jev for semantic dedupe and locking dream sections to Jev's 5 coarse topics.
- **LSM-tree / SillyTavern MVU intuition for memory:** Runs daily dreaming on a free request-billed model via cheap incremental `ops` (zero semantic drift on untouched jargon, 2× faster); reserves full-page `rewrite` compaction on a stronger paid model only when a page genuinely grows past `page_chars`.
- **Moderation = active-inspection tool:** Realized moderation only matters when sitting at the monitor → drove the clean one-way Bot→WebUI split with 0 s bypass whenever WebUI is off or 0 browser tabs are open.
- **UX over automation:** Rejected automatic session TTL ("forgetting" after idle) because users would feel the persona suddenly forgot them; manual `/bonk` is preferred for clearing weird topics. Per-persona rehydrate toggle deferred until tool-style personas become common.

## 3. Core Architecture & Key Experiments

### Memory Hierarchy & Incremental `ops` Dreaming
- **Layers:** `chat_interactions` (transcripts) → `memory_notes` → `memory_pages` (live) + `memory_page_history` (write-only archive of prior versions) → injected context.
- **Prompt attribution & state-overwriting rules:** Real backfill revealed the dream model sometimes recorded persona roleplay banter as user facts. Dream prompts now enforce: (1) only user-stated/confirmed facts count, never persona banter/guesses; (2) newer states overwrite older ones (`住在台灣` → `現居美國（原住台灣）`); (3) domain-specific jargon must stay verbatim (crucial for BM25+grep recall).
- **Numbered-entry `ops` mode (`helper_func/long_term_memory.py`):**
  - Existing pages are rendered with `[title]` and `[1]..[N]` IDs; the LLM outputs only `set_title` / `replace` / `delete` / `add` across 5 fixed sections (`基本與近況`, `工作與技術`, `興趣與娛樂`, `情緒與關懷`, `互動與約定`).
  - Applied via exact line-span patching (untouched lines preserved byte-for-byte). Fail-closed: any unknown/duplicate ID rejects the whole batch (prevents partial merges from dropping facts).
  - **Stress test on free dream model (6 sequential passes, Kyoto/Osaka trip shifts + hallucinations + gear swap, RPM ≤ 4):** 6/6 valid (`errs=[]`), 3.3–4.3 s/pass, 141–398 output tokens, **15/15 untouched jargon anchors preserved verbatim**, 0 hallucinations.
  - Full-page `rewrite` mode (`dream(persona, mode="rewrite")` or `dream_mode = "rewrite"`) remains available for periodic compaction; truncation now cuts at newline boundaries so bullets/tags are never chopped mid-line.

### Local Jev Deduplication Experiments
- **Problem:** Pure embedding cosine similarity conflates duplicates with negations/updates (`"準備搬去美國"` vs `"搬去美國了"` ≈ 0.90), and expanding `CHANGE_MARKERS` is unmaintainable.
- **Empirical findings (5 synthetic benchmarks, 25 cases, `http://host.docker.internal:8017`, `jev-latest`):**
  - `Choice` classification had strong prior bias toward `duplicate` (11–13/20).
  - Two short orthogonal `Noul` questions in one `system_one` call (`has_new_info` + `status_change`, ~270 ms median) separated all 8 true duplicates (`has_new_info ≤ 0.29`, `status_change ≤ 0.08`) from negations and plan→completed updates (`status_change ≥ 0.12`).
- **Live two-stage pipeline (`ChatContextManager.already_known`):**
  1. Exact normalized match → block (0 ms); else raw lexical overlap (`check_change_markers=False`) filters unrelated news (0 ms, 0 Jev calls).
  2. Top ≤ 2 high-overlap candidates → `JevAPI.check_note_duplicate()`. Blocked only if `has_new_info < 0.30` (`jev_dedupe_max_new`) AND `status_change < 0.11` (`jev_dedupe_max_change`). Fail-open on error/timeout.
  3. Offline / `use_jev = false` falls back to frozen `CHANGE_MARKERS`. Verified 9/9 end-to-end against live local Jev.

### Decoupled Bot & WebUI Architecture
- **`setup_bot.py` (pure Discord bot):** No Uvicorn. Installs `WebUIBridge` (`helper_func/webui_bridge.py`) which delegates moderation via `POST /internal/moderate` (250 ms connect timeout, `read=None` for holds) and pushes `TurnTrace` + bot status (`main_model`, `dreaming`/`backoff` personas) fire-and-forget to `/internal/trace` and `/internal/bot_status`.
- **`run_webui.py` (standalone server):** Uses `webui/store.py::MemoryStore` directly over SQLite WAL (`busy_timeout=5000`, optimistic locking) with zero import-time dependency on `discord.py`, `openai`, `LLMAPI`, `JevAPI`, or `config.toml`. Owns `PendingMessageManager`, `TraceRecorder`, and `LiveHub`.
- **Moderation semantics:** WebUI offline → 0 s bypass (`COMPLETED`); WebUI online with 0 `/ws` tabs → 0 s bypass; ≥ 1 `/ws` tab → 6 s queue (Send/Hold/Edit/Reject); WebUI drops mid-moderation → fail-closed (`REJECTED`).
- **Routing & prompt invariants:** System prompt stays byte-identical across turns/speakers (`main → before_char → card → after_char → memory_index`); depth 0 is merged into latest user message and never stored. Chat runs on OpenRouter `deepseek/deepseek-v4.1-flash-1017` (`wafer/mxfp4`, reasoning off); dreaming on free per-request Gemini proxy.

## 4. Open Items & Future Directions
1. **Compaction workflow:** When Dashboard flags a page as oversized (`> page_chars`), consider a CLI flag or one-click WebUI action to run a single `mode="rewrite"` compaction pass on a paid model.
2. **Local embedding retrieval (deferred):** If lexical BM25+grep misses persist on real chats, add a fast local embedding ranker as a 3rd RRF list (plus optional page-over-old-transcript priority).
3. **WebUI hardening (deferred):** HOLD timeout and login auth if ever exposed beyond `localhost`.
4. **Housekeeping:** `db_unittest.py::test_list_visible_for_user` ms timestamp flake; unused `cog_dev/response_parsing.py`.

## 5. Critical Gotchas
- **`memory_pages` vs `memory_page_history`:** Only `memory_pages` is live; `memory_page_history` is a write-only archive for diffs/restore.
- **Persona edits in standalone WebUI:** Updating `personas` in SQLite via `run_webui.py` requires `/clearcache` in Discord if `setup_bot.py` is running (since `persona_cache` lives in bot RAM).
- **Real DB & paid APIs:** Never read/modify `llm_character_cards.db` or call paid APIs without explicit owner approval. Use `:memory:` or `seed_test_persona.py`.
- **Config & dev container:** `model` must sit above `[api_token.<name>.extra_body]`. Local Jev needs `compression=False` and non-empty `api_key`. Call `fake_config.install()` before importing config-at-import modules when no `config/config.toml` is present. Never patch `.venv/lib/`.
- **WebUI security & frontend:** Strict CSP, zero HTML parsing sinks (`el()` + `textContent` only), `require_same_origin` on all mutating routes, loopback/token guard on `/internal/*`, stringify Discord IDs & `msg_uid` (> `2^53`), use `rem` (not nested `em`) for table textareas.
