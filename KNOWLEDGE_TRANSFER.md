# Knowledge Transfer: PyDiscordBot

_Last updated 2026-12-10 · verified against the codebase. Collaboration habits, safety rules, and dev-container conventions live in `GEMINI.md`._

> **Maintenance rule:** When updating this file, edit sections in place rather than regenerating it from scratch, so historical design decisions and benchmarks are never lost.

## 1. Project snapshot
- **Goal:** a Discord persona chat bot whose personas remember people across days and months without the prompt growing without bound.
- **Phase:** the overhaul is rolled out. The real `config.toml` is migrated, the real DB was backed up, migrated, and backfilled with `scripts/backfill_memory_pages.py`, and the bot is running live.
  - 2026-12-10: the two-tier shared page and RSS are merged into `master` and live (RSS still being tried by the owner). The mailbox (reactive/passive) and proactive messages are on branch `feat/mailbox-proactive`, tested offline only.
- **Milestones (oldest first):**
  - Phase 0, code-review bug fixes: Linux startup, DB migrations, image leak into memory, failed replies being stored, moderation reject, and others.
  - Phase 1, long-term memory hierarchy: tools, dreaming, Jev hints, usage counters, cache-friendly prompt layout, multi-provider routing.
  - Phase 2, OBS `/peek`.
  - `backfill_memory_pages.py`, README rewrite, cost experiments on OpenRouter.
  - **2026-11-30 config format:** model ids moved into `[api_token.<name>] model`; `[discord_bot].token` fixed in `bf3c7d9`.
  - **2026-12-01 dashboard as a developer monitor:** turn debugger, billing-aware health strip, docked moderation rail, `webui_dev.py`.
  - **2026-12-02 fewer requests per tool turn:** `[api_token.<name>] parallel_tool_calls` (sent only next to `tools`) and `[memory] remember_inline` (reply text + only `remember` = 1 request).
  - **2026-12-02 duplicate notes + search crowding** (found by the owner with the Memory page's search probe): the `/setname` self-introduction sits in every depth 0 and the model noted it again each turn; duplicate pending notes then filled the search top-k. Fixed with a labelled self-intro + a rule line, write-time dedupe `ChatContextManager.already_known()` (upgraded on 12-03), and a content-only BM25 list so a page heading word no longer matches every entry. Decided: the self-intro stays a per-turn profile, not memory (it is user-editable; a copy in pages would go stale).
  - **2026-12-03 two-stage Jev semantic dedupe:** replaces the growing `CHANGE_MARKERS` keyword list for `remember` dedupe when local Jev is enabled.
  - **2026-12-03–05 atomic undo/wipe:** `/goback` atomically deletes the reverted turn's `pending` notes (`revert_chat_interaction()`); `/bonk` atomically deletes all `pending` notes and all unconsolidated (`is_memorized=0`) turns (`bonk_persona()`), keeping consolidated history and pages.
  - **2026-12-05 `/bonk` confirmation (`f0127af`):** because session memory is channel-shared, `/bonk` first shows a read-only `bonk_preview()` (affected users, unconsolidated turns, pending notes) and asks: *soft* (`purge_unconsolidated=False`: clear only the session window, keep the data for the next dream) or *hard* (the atomic wipe above). Nothing to lose → soft bonk without asking. Same commit: the dream sections keep their fixed order.
  - **2026-12-06 `ops` parser fix (`bc0780d`):** `parse_dream_ops_output` builds output lines from `line_map.items()`, so deleted (`None`) lines are skipped correctly.
  - **2026-12-04 bot / WebUI split:** pure Discord bot (`setup_bot.py`) + standalone WebUI (`run_webui.py`), sharing SQLite (WAL) and talking over one-way localhost HTTP.
  - **2026-12-04–05 WebUI developer & memory tools:** Memory page upgraded from read-only to full editor (pages, version restore, pending/rejected notes, search transcript cleaner, persona card editor + prompt structure preview popup, `Cache-Control: no-cache` on `/static`).
  - **2026-12-05 incremental `ops` dreaming:** numbered-entry CRUD ops (`[memory] dream_mode = "ops"`, the default) over 5 fixed Jev-aligned sections, byte-for-byte line-span patching, fail-closed validation, newline-safe truncation.
  - **2026-12-06 repo layout:** loose root files sorted by purpose (section 4, "Repo layout"): tests → `tests/` (renamed `test_*.py`), hand-run CLIs → `scripts/`, notes → `docs/`, script outputs → gitignored `output/`; `cog_dev/` dissolved (`moderation.py` → `helper_func/`, unused `response_parsing.py` deleted); the `test_list_visible_for_user` ms-timestamp flake fixed (compares sets, not order).
  - **2026-12-06 dedupe made measurable:** `dedupe_log` records every pair the `remember` dedupe compares (scores, limits, decision); `scripts/eval_dedupe.py` evaluates labeled pairs; `scripts/build_dedupe_set.py` labels pairs by construction. First finding: the current limits wrongly block high-overlap value changes and appended details (section 4).
  - **2026-12-10 grill session (Q1–Q34) → bounded shared memory, RSS grounding, mailbox, proactive personas** (design intent in section 3, mechanics in section 4):
    - `ruff.toml` excludes `cog/archive` (1160 → 761 findings, the rest are old, mostly in tests).
    - Dream prompts and parsers moved to `helper_func/dreaming.py`; page-format helpers to `helper_func/memory_page_format.py`.
    - Shared page in two tiers (`群組規則與默契` / `近期事件`), events attributed by code with hidden uid markers, capped per person, overflow moved to a searchable `shared:archive` page. The dream prompt shows people as aliases P1, P2…, never Discord ids. One-time `scripts/migrate_shared_page.py` (dry run by default, cached classification reused by `--apply`) was run by the owner.
    - Developer-picked RSS feeds (`[[rss.feed]]`), searchable as 「新聞」 through `search_memory`. Web search is postponed.
    - Mailbox: mentions are answered in batches per (persona, channel), reactive or passive (`/replymode`).
    - Proactive messages: code finds a reason, the model writes or answers SKIP, AIMD-like backoff (`/proactive me|persona`).
  - **Tests:** 237 offline unit tests (`tests/test_db.py`, `test_memory.py`, `test_webui.py`, `test_eval_dedupe.py`, `test_rss.py`, `test_mailbox.py`, `test_proactive.py`) pass.

## 2. Team and roles
| Who | Role | Strengths / boundaries |
|---|---|---|
| Owner (human, repo author) | Designer and decision maker. Picks models and providers, sets budgets, approves plans, tests in Discord, runs anything touching real user data, merges and pushes. | Learns by doing. Wants the reasoning and trade-offs behind designs (prompt engineering, NLP, systems mechanics), not just patches. Decides cost/quality trade-offs. |
| AI agent (Claude Code / Gemini) | Implementer, reviewer, tester. Plans, implements on a branch, tests on synthetic data, measures within an explicit budget, reports numbers. | Never reads real chat data. Asks before paid API calls beyond the granted budget. Commits snapshots on feature branches, split by phase; the owner merges. |

**Find your role, stay in it, and flag cross-role issues to the human instead of silently fixing them.**

**Flow:**
1. The agent proposes a plan or finding with evidence.
2. The owner approves or redirects.
3. The agent implements and tests on synthetic data, then reports results and anything uncertain.
4. The owner tries it for real and merges.

## 3. Design intent (why things are the way they are)

### Owner's working style
- **Empirical and iterative (game-dev / systems mindset):** verify a hypothesis on a small synthetic benchmark before hardcoding a rule or adding heavier infrastructure.
- **Anti-bloat, anti-whack-a-mole:** pushed back on growing hardcoded keyword lists (`CHANGE_MARKERS`) and unbounded section names → led to reusing local Jev for semantic dedupe and locking dream sections to Jev's 5 coarse topics.
- **UX over automation:** rejected automatic session TTL ("forgetting" after idle), because users would feel the persona suddenly forgot them; manual `/bonk` clears weird topics instead.

### Memory
- **A memory hierarchy, not "summarize then top-k".** The owner rejected the naive first plan and pointed to Anthropic's "The components of agent memory". Layers: `chat_interactions` (transcripts) → `memory_notes` → `memory_pages` (live) + `memory_page_history` (archive) → a small injected context (cacheable `<記憶索引>` + the speaker's page at depth 0). An offline "dreaming" pass sits between them.
- **Jev is a hint for salience, never a filter.** Measured: "下週三期中考" scored memorable 0.22 and "芒果過敏" 0.37; a fixed gate would have dropped both. (Jev's dedupe role since 12-03 is separate: it can only block a near-duplicate of something already known, and it fails open.)
- **The model judges salience.** `remember` is described as "when the user asks or it's clearly worth remembering"; the dream prompt states a purpose, not a procedure.
- **Mandatory page formats, each with a consumer:**
  - The page title (first line `# 名字：摘要`; `set_title` in `ops` mode) feeds the memory index.
  - The 5 fixed sections (12-05), ordered by depth-0 injection priority so agreements are never truncated first if a page temporarily exceeds `inject_user_chars`: `基本與近況`, `互動與約定`, `工作與技術`, `興趣與娛樂`, `情緒與關懷`. Replaced free-form section names to prevent fragmentation.
  - The `（日期，來源，已確認/未確認）` tags (enforced in both `rewrite` and `ops` prompts) feed the "uncertain tone" rule.
- **Dream content rules** (added after the real backfill showed the dream model recording persona roleplay banter as user facts):
  1. Only facts the user stated or confirmed count — never persona banter, jokes, or guesses.
  2. Newer states overwrite older ones (`住在台灣` → `現居美國（原住台灣）`).
  3. Domain-specific jargon stays verbatim (BM25 + grep recall depends on exact terms).
- **Dreaming is fail-closed and checked against evidence.**
  - Transcripts beat notes; every note gets a verdict with a reason.
  - `rewrite` mode may only rewrite pages it was shown in full; `ops` mode rejects the whole batch on any unknown or duplicate entry id, so a partial merge can never drop facts.
  - Unusable output means nothing is written. Writes are version-checked, so the bot, the backfill tool, and WebUI edits can run at the same time.
  - A neutral "organizer" role, without the persona card, keeps pages factual even when chats are roleplay.
- **LSM-tree / SillyTavern MVU intuition:** daily dreaming runs cheap incremental `ops` on the free request-billed model (zero semantic drift on untouched lines, ~2× faster). A full-page `rewrite` compaction on a stronger paid model is reserved for when a page genuinely grows past `page_chars`.
- **Dedupe is semantic, not keyword lists.** Embedding cosine alone conflates duplicates with negations and updates (`"準備搬去美國"` vs `"搬去美國了"` ≈ 0.90). Two orthogonal Jev `Noul` questions separate them (section 4).
- **Lexical retrieval (owner's choice):**
  - BM25 + grep fused with RRF; OpenCC t2s only for matching, so jieba segments Traditional Chinese correctly.
  - Names (people, the persona) only boost a hit, they never qualify it.
  - The tool description tells the model about vocabulary mismatch so it expands queries itself ("樂器" → "吉他").
  - Embeddings are deferred, not rejected: they would be a third RRF list, with the model taken from a provider section like every other model.
- **Session memory is shared per persona** (owner's choice: a persona is a channel member). So `/bonk` and `/goback` are limited to the persona owner and admins.
- **The shared page is bounded by code, not by the model (owner, 12-10).** `mem_page_example` showed the 群組共用 page growing without limit, and since `memory_index` showed its *first* (oldest) chars, new events never reached the prompt.
  - Two tiers: `## 群組規則與默契` (rules the persona must follow, recurring in-jokes, group agreements; curated by dreaming, at most ~12 by prompt, never trimmed by code) and `## 近期事件` (one-off events; dreaming promotes a recurring one to the rules tier).
  - *Who* an event involves and *which* events go are decided by code, because nicknames change and the model miscounts: a hidden marker `〔u:1001,1002〕` holds uids; each person keeps their newest `shared_events_per_user` (5) events, an event stays if it is among the newest for any of its people. Removed lines move to `shared:archive`, which is searchable but never in the index or the dream input. ("Sacrificing global knowledge is acceptable": the archive keeps it findable.)
  - Local integer aliases (owner's idea): the dream prompt never contains a Discord id. Code maps uids to P1…Pn per batch and back; an unknown alias rejects the whole batch (fail-closed, like an unknown entry id).
  - The index puts `我認識的人` (the names and the titles the model wrote) first and never cuts it; then the rules tier, then the newest events.
  - User pages get the `page_chars` budget in the ops prompt only (no code removal).
- **Grounding starts with RSS, not web search (owner, 12-10).** A misunderstood search query could pull junk into context and memory. Developer-picked feeds are fetched by code and searched through the existing `search_memory`, labelled 「新聞」 with a rule that news is external data and never a note. News never wakes a persona or enters a chat batch. Researched for later: Gemini grounding returns `groundingMetadata` (queries, chunks, supports); OpenRouter's web plugin is Exa-based at about $0.007 a request; when web search comes back it will be our own tool, SearXNG first.

### Conversation flow (2026-12-10)
- **Batching is done by the system, not a tool.** Mentions go into a DB mailbox per (persona, channel). Reactive: answer after a 2 s debounce (10 s cap). Passive: answer after 180 s + up to 60 s jitter, or early at 5 waiting messages — "like checking one's phone". One batch = one turn = one reply message, moderated once.
- **A batch is one `ChatInteraction`:** `user_uid` is the *first* sender (FIFO: the person who started the exchange owns the turn), `participant_uids` lists everyone, `user_prompt` is 「A said …\nB said …」. Every speaker's page goes into depth 0 (budget split), dreaming may update all their pages, `remember` takes `about` to say whose note it is, `/goback` undoes the whole batch.
- **Proactive = a mode toggle plus consent:** the persona's `proactive` switch (owner or admin) *and* the user's opt-in are both required. The last channel lives on `discord_users` (volatile data, owner's call).
- **Code finds the reason, the model only writes (Q13/Q24):** a date within ±1 day mentioned in an entry's text (never the tag; never `情緒與關懷`, which must not become a pretext), or recent news matching the user's interests by BM25. No reason = no LLM call. The model may answer SKIP, which is not a try. Each reason is offered once.
- **Backoff (AIMD-like):** an @mention within 6 h shortens the interval by 2 h (min 2 h); silence doubles it (max 3 d); 3 ignored in a row stop until the user speaks first; quiet hours 00:00–09:00 Taiwan time; never within 60 min of the user's last mention.
- **A proactive message is a real turn** with `origin = 'proactive'` and the synthetic prompt 「（persona 主動找 name 聊：理由）」, so history, dreaming and `/goback` treat it like any turn without pretending the user said it.

### Prompt and routing
- **Prompt layout is designed for prefix caching** (SillyTavern-style):
  - The system prompt holds only stable text: `main → before_char → card → after_char → memory index`. It stays byte-identical across turns and speakers.
  - Time, speaker, the speaker's page, and fallback search hits go into a depth-0 block merged into the latest user message. Not a trailing system message (some Gemini-compatible gateways move system messages to the front). Never stored in history.
  - The session window is trimmed in chunks (`window_chunk`, 14→21→14) instead of sliding one turn at a time.
- **The model follows the provider (owner, 2026-11-30):** a new provider almost always means a new model id, while picking another model never changes the provider. So no config key names a model apart from its provider.
  - Chat: `provider_llm` + that section's `model`. `/selectmodel` picks another model on the same provider until restart.
  - Dreaming: `provider_dream` + that section's `model`, unaffected by `/selectmodel`. Empty `provider_dream` means whatever chat uses, `/selectmodel` included.
  - `model_dream` was removed on purpose. For another model on the same service, add a second provider section.
  - No fallbacks: a chat provider without `model` stops startup; a dream provider without one fails the dream rather than billing the chat provider. Old keys and `[llm_model.extra_body]` are not read.
  - Chat provider/model changes need a restart; `/toml` shows what is in use and what the file says.
- **Routing (owner, 2026-11-29):**
  - Chat: OpenRouter `deepseek/deepseek-v4.1-flash-1017`, pinned to `wafer/mxfp4`, reasoning off. Wafer was chosen for latency and throughput, not price.
  - Dreaming and backfill: a per-request-billed Gemini proxy (200 free requests a day). Few large requests fit per-request billing; many small cacheable requests fit token billing.
- **Routing now (checked 2026-12-10):** `config.toml` sends **both chat and dreaming to `ggchan`** (`gemini-4-hydrogen`, per-request billing). `[api_token.tokenrouter]` holds a free `deepseek/deepseek-v4.1-flash-1017-free` for agent stress tests (owner's budget: 25 requests per model per session, RPM ≤ 4). Don't spend the `ggchan` quota on tests.
- **Reasoning is off for chat, so the memory rules are strict.** Measured: reasoning tokens were about half the output, and output about 70% of the cost. With reasoning off, the old soft rule skipped `search_memory`; the strict rule "說不記得之前一定要先查過" fixed it.

### Moderation
- **Moderation is an active-inspection tool:** it only matters when the owner sits at the monitor. That drove the one-way Bot → WebUI split, with a 0 s bypass whenever the WebUI is off or no browser tab is open.

### Rejected or deferred
| Option | Status | Why |
|---|---|---|
| Hard Jev salience gate | rejected | over-filters important facts |
| Per-user sessions | rejected | owner wants a shared persona |
| Storing images in memory | rejected | base64 leaked into every later request |
| Trailing system message for depth 0 | rejected | some gateways move it to the front |
| One-by-one sliding window | rejected | defeats the prefix cache |
| Growing `CHANGE_MARKERS` list | rejected (12-03) | unmaintainable; list frozen, used only as offline fallback |
| Embedding cosine for dedupe | rejected (12-03) | conflates duplicates with negations/updates |
| Jev `Choice` classification for dedupe | rejected (12-03) | strong prior bias toward `duplicate` (11–13/20) |
| Free-form dream section names | rejected (12-05) | unbounded fragmentation; locked to 5 Jev-aligned sections |
| Automatic session TTL | rejected (12-05) | users would feel the persona suddenly forgot them |
| Per-persona rehydrate toggle | deferred (12-05) | until tool-style personas become common |
| Moderation HOLD timeout and WebUI auth | deferred | only needed if WebUI is exposed beyond localhost |
| Pre-retrieval into depth 0 while keeping the tools | deferred (12-02) | parallel tool calls + remember-inline first; revisit if search turns still cost too many requests |
| Jev as a pre-reply screen ("預審") | deferred (12-02) | typesafe-sdk has no free-text output (can't write queries); would sit on every reply's critical path and send other users' names to Jev |
| Web search tool (now) | deferred (12-10) | a misread query pollutes context; RSS first. When it returns: own tool, SearXNG first (not Gemini grounding or OpenRouter's Exa plugin) |
| Jev as the search trigger | on hold (12-10) | revisit with web search |
| Names list built by code | rejected (12-10) | keep the titles the model writes; code only guarantees names are never cut |
| Model decides event attribution / removal | rejected (12-10) | nickname changes and miscounts; code owns uid markers and the cap |
| Raw Discord ids in the dream prompt | rejected (12-10) | P1…Pn aliases, mapped back by code |
| News waking a persona | rejected (12-10) | news is searched on demand only |
| Mailbox as an LLM tool | rejected (12-10) | batching is the system's job |
| Proactive message without a code-found reason | rejected (12-10) | no reason = no LLM call; SKIP allowed |
| Replaying pre-deploy history to evaluate dedupe | rejected (12-06) | dreaming switched from `rewrite` to incremental `ops` (MVU) mid-way, so page history is discontinuous; blocked notes were never stored anyway. Evaluate on `dedupe_log` (from deploy on) + constructed pairs |

## 4. Architecture and key mechanics
- **A chat turn:** `cog/llm_chat.py::on_message` → `Mailbox.post` (`helper_func/mailbox.py`) → after the debounce/delay `_deliver_mail` (holding `Mailbox.lock(persona)`) → `build_batch` → `_run_persona_chat` → `ChatContextManager.chat` (`helper_func/chat_context_manager.py`).
  0. Mailbox (`mailbox` table, `persona_db/ChatFlowRepository.py`): rows are marked processed in a `finally` even if the reply fails (no retry loop); unprocessed rows are answered on startup (`resume`); mail that arrives during a reply becomes the next batch, a running reply is never cancelled. `/peek` and proactive turns take the same lock.
  1. `ensure_session` reloads recent turns from the DB if needed.
  2. `build_prompt_layout` builds the prompt (`helper_func/prompt_preset.py`).
  3. `LLMAPI.persona_chat_oneshot` runs the tool loop (parallel tool calls allowed), at most `max_tool_rounds`, then forces an answer with `tool_choice=none`.
  4. Moderation through `WebUIBridge`: bypass if WebUI is offline or has no `/ws` tab, otherwise a 6 s queue (details below).
  5. On success only: the same `ChatInteraction` object is saved to session and DB (one `msg_uid`), and buffered notes that pass dedupe are written.
  6. In the background: Jev `analyze_turn` runs, and auto-dream fires if `should_dream`.
- **Storage** (`persona_db/`, schema in `DDL.txt`):
  - `chat_interactions` (transcripts, Jev columns, `consolidated_at`), `memory_notes`, `memory_pages` (live) + `memory_page_history` (write-only archive of prior versions, read only for diffs/restore), `llm_usage`.
  - Migrations: an idempotent `_ensure_column` runs every start; one-time data migrations are tracked with `PRAGMA user_version`. v1 turns old `/memo` summaries into notes and marks old transcripts consolidated.
- **Search:** `helper_func/long_term_memory.py`. `MemoryRetriever.corpus` covers page entries, *pending* notes only, and transcripts outside the session window. `search` fuses BM25 (with a content-only list ranking direct matches above heading-only matches) and grep with `rrf_fuse`.
- **Note dedupe** (`ChatContextManager.already_known`), checked against the self-intro, this turn's notes, pending notes, and the speaker's and shared page entries:
  1. Exact normalized match → block (0 ms). Otherwise raw lexical overlap (`check_change_markers=False`) drops unrelated candidates (0 ms, no Jev call).
  2. Top ≤ 2 high-overlap candidates → `JevAPI.check_note_duplicate()`: two short orthogonal `Noul` questions in one `system_one` call (`has_new_info`, `status_change`, ~270 ms median). Blocked only if `has_new_info < 0.30` (`jev_dedupe_max_new`) AND `status_change < 0.11` (`jev_dedupe_max_change`). Fail-open on error or timeout.
  3. Offline or `use_jev = false`: falls back to word coverage ≥ `[memory] note_dedupe_threshold` (0.7) plus the frozen `CHANGE_MARKERS` (a change/negation word the source lacks, e.g. 「不喜」, counts as news).
  - Benchmarks: 5 synthetic sets, 25 cases, local Jev `jev-latest` at `http://host.docker.internal:8017`. True duplicates scored `has_new_info ≤ 0.29`, `status_change ≤ 0.08`; negations and plan→done updates `status_change ≥ 0.12`. End to end 9/9 against live local Jev.
  - **Logging (12-06):** every compared pair goes to `dedupe_log` (`stage` exact / jev / jev_error / lexical, plus `below` = the closest pair under the overlap threshold, which never reached Jev), with the speaker name Jev saw, the scores and the limits in force. Written after the decision in a `finally`; a logging failure is logged and never changes it. `label` / `labeled_by` hold ground truth later. Blocked notes exist nowhere else, so this is the only way to see a wrongly blocked update.
  - **Evaluation (12-06, `scripts/eval_dedupe.py`):** pair-level replay of the live rule (shared `jev_says_duplicate()`); reports pipeline vs Jev-alone confusion, false-block rate with a Wilson 95% upper bound, stage-1 misses, per-label score ranges, per-axis margins, Jev jitter, per-kind results, a `(max_new, max_change)` sweep and a per-coverage sweep, optional group holdout. Printed summary has no note text.
  - **Measured (12-06, local `jev-latest`, 111 pairs = 69 hand-written in `scripts/data/dedupe_cases.jsonl` + 42 constructed by the dream model from 6 seeds):**
    - Jev is deterministic (std 0 over 3 repeats): the narrow margins are real, not noise.
    - Jev's `has_new_info` misses appended details (e.g. 「柯基很怕打雷」 0.09). Alone it would block 14/75 keepers; stage 1 (new words → coverage < 0.7) is what protects them. So the overlap stage carries "new words = new info", and Jev's real job is "same words, changed status" (negations at coverage 1.0 score `status_change` 0.77+).
    - Current limits (0.7 / 0.30 / 0.11): 15/36 duplicates blocked, **2/75 false blocks** — 「學鋼琴，C 和弦卡關」 vs 「學吉他，F 和弦卡關」 (coverage 0.80, Jev 0.06 / 0.07) and 「…漢堡，尤其是牛肉口味」 (0.81, 0.065). Their Jev scores sit among true duplicates, so no Jev threshold separates them.
    - Coverage 0.9 with the same Jev limits: 9/36 blocked, 0/75 false blocks (95% upper 4.9%); best sweep point at 0.9 is `max_new` 0.40: 13/36, 0 false blocks, slack 0.66. Lowering coverage below 0.7 sends appended details to Jev and makes things worse (0.4 → 9 blocked at best).
    - A missed duplicate only costs a pending note that dreaming merges; a false block loses a fact. Group holdout picks unstable limits (`max_change` 0.06 vs 0.05–0.16 across halves): 111 pairs are not enough to fine-tune; real labeled pairs are.
    - Spot check of the constructed pairs: about 2–3 of 42 labels are doubtful (≈5% noise), e.g. a "cancel" that introduces a rule the seed never had.
- **Shared page (`helper_func/memory_page_format.py`):** `split_sections`, `strip_markers` (every output path: index, depth 0, search docs, hits), `cap_shared_events(content, per_user)` (runs in `_consolidate` before the version-checked `commit_dream`), `append_to_archive`, `shared_excerpt` (rules, then newest events), `build_memory_index` (shared by the bot and `webui/store.py`). Aliases live in `dreaming.Aliases` (`build`, `subject`, `normalize_subject` also accepts stored `user:<uid>`, `resolve`, `show_markers`); `parse_dream_ops_output(..., aliases=, default_who=)` fills a missing `who` on a new event with the batch's speakers.
  - Stress test (`scripts/stress_shared_dream.py`, synthetic temp DB, 4 users with Discord-sized ids, a rename on pass 4, a "P5" bait, cap 3; tokenrouter free model, 10 requests): 10/10 valid, 0 unknown aliases, 0 alias leaks, attribution 10 exact + 2 whole-group supersets + 2 personal events correctly filed on the user page; a repeated meme was promoted to the rules tier in both runs; the cap archived the oldest event. 20–117 s a pass.
- **RSS (`helper_func/rss_feed.py`, `persona_db/FeedRepository.py`):** `rss_loop` every `fetch_minutes`; conditional GET (ETag / Last-Modified); every redirect hop must resolve to a public address (`assert_public_url`, max 3 hops), body size and time limits; items kept `retention_days` (14). `MemoryRetriever.corpus(news_feeds=feeds_for_persona(uid))` adds `kind="news"` docs labelled `新聞：<feed>`; `feeds_for_persona` returns None when RSS is off.
  - Curating (WebUI RSS page): `feed_items.state` is active / expired / deleted. `list_feed_items` returns active items only, so search and proactive messages share one filter; the page uses `browse_feed_items`.
  - A deleted item stays as an emptied row forever, because `add_feed_items` recognises known items by (feed, guid) and would add it again. The retention purge leaves the same row for items without a date (they would come back as new, with a new uid, and `proactive_offered` would not recognise them) and for items the owner edited or expired. Untouched items with a date leave nothing: `refresh_feeds` refuses anything older than `retention_days`. Items added by hand (guid `webui-manual:…`) are really deleted: no feed can bring them back.
- **Proactive (`helper_func/proactive.py`):** `ProactiveRunner.tick()` every `check_minutes` over `proactive_targets()` (opted-in users whose selected persona has `proactive=1` and who have a `last_channel_id`). Per target: `settle` (answer / silence / comeback → new `proactive_state`), `blocked_by` (pending, stopped, not due, quiet hours, user chatting), `find_reasons` minus `proactive_offered`, then `chat(..., proactive=True)` under the mailbox lock. `llm_api_v6(skip_token=)` returns `skipped` before moderation; a failed Discord send calls `goback`. "Answered" = a mailbox row from that user for that persona after the message (so mailbox rows are kept 7 days). At most `max_per_tick` LLM calls per tick.
- **Milestones (`cog/milestones.py`, `helper_func/milestone.py`, `helper_func/milestone_db.py`):** webhook message (`milestone.v1` JSON) in the ingest channel → `config/milestones.db` → one pinned board + optional announcements. Independent of the persona DB and the LLM; switched on by `preload`.
  - `on_message` only stores. One background task (`_run`) does the backfill, the board and the announcements in turn, woken by `_wake`; ready / resumed also ask for a backfill. So no two backfills and no two boards at once.
  - Only the backfill moves `backfill:<channel>`; a live message must not, or an interrupted backfill would lose what it had not reached. Messages received live are therefore read again once, and ignored by `event_id`.
  - Order and age come from the message id (snowflake), never from the payload's `created_at`. For a repeated `event_id` the earliest message counts, whatever arrives first.
  - Announcements are marked done before sending: after an unknown result (5xx, network) they are not repeated. A clear refusal (403/404) puts them back to pending until they are 24 hours old.
- **Dreaming:** `ChatContextManager._consolidate`, shared by `dream()` and `backfill_batch()`. Triggers: `summary_memory_range` unconsolidated turns, the idle loop (`dream_idle_minutes`), `/memo`. Per-persona lock plus retry backoff.
  - **`ops` mode (default):** existing pages are rendered with `[title]` and `[1]..[N]` entry ids; the model outputs only `set_title` / `replace` / `delete` / `add` across the 5 fixed sections. Applied by exact line-span patching, so untouched lines stay byte-for-byte. Stress test on the free dream model (6 sequential passes: Kyoto/Osaka trip changes, hallucination bait, gear swap; RPM ≤ 4): 6/6 valid (`errs=[]`), 3.3–4.3 s per pass, 141–398 output tokens, 15/15 jargon anchors preserved verbatim, 0 hallucinations.
  - **`rewrite` mode:** `dream(persona, mode="rewrite")` or `dream_mode = "rewrite"`, for periodic compaction. Truncation cuts at newline boundaries so bullets and tags are never chopped mid-line.
- **Bot / WebUI split (2026-12-04):**
  - `setup_bot.py`: pure Discord bot, no Uvicorn. Installs `WebUIBridge` (`helper_func/webui_bridge.py`), which delegates moderation via `POST /internal/moderate` (250 ms connect timeout, `read=None` so holds can wait) and pushes `TurnTrace` and bot status (`main_model`, personas in `dreaming`/`backoff`) fire-and-forget to `/internal/trace` and `/internal/bot_status`.
  - `run_webui.py`: standalone server (`--db`, `--host`, `--port`, `--window` / `[webui] moderation_window`). Uses `webui/store.py::MemoryStore` directly over SQLite WAL (`busy_timeout=5000`, optimistic locking), with no import-time dependency on `discord.py`, `openai`, `LLMAPI`, `JevAPI`, or `config.toml`. Owns `PendingMessageManager`, `TraceRecorder`, and `LiveHub`.
  - Moderation semantics: WebUI offline → 0 s bypass (`COMPLETED`); online with 0 `/ws` tabs → 0 s bypass; ≥ 1 tab → 6 s queue (Send / Hold / Edit / Reject); WebUI drops mid-moderation → fail-closed (`REJECTED`).
  - Turn traces live in WebUI memory since WebUI boot; turns while WebUI is off are not traced.
- **WebUI features:**
  - Turns view (turn debugger: requests, full tool results, prompt layout + "system prompt unchanged" check), billing-aware health strip (`/api/health`), moderation rail.
  - Memory view: page editor (optimistic lock `expected_version` → 409 on conflict, version history, one-click restore, oversize badge > `page_chars`), pending/rejected note manager (collapsible long text), search probe running the real `search_memory` with an inline transcript cleaner (edit/delete `chat_interactions`, collapsible long hits), dream status.
  - Persona card editor + Prompt Structure Preview popup (`POST /preview_prompt`, read-only, works on unsaved drafts, labels `sys`/`user`/`bot` roles and collapsible `prompt_preset.*` segments).
  - RSS view (`webui/feeds.py`): list, edit, expire / restore, delete, add. Errors carry a Chinese string in `detail`, because the page only shows string details. Milestones view (`webui/milestones.py`): read-only through `read_milestones`, which opens `config/milestones.db` with `mode=ro` per call, so it never creates the file; `WebRuntime.milestones_db` holds the path. Both queries of `read_milestones` share one read transaction, so the totals match the list.
  - Search tests on both pages (`static/js/search.js`): RSS calls the memory page's `/api/memory/personas/{pid}/search`; `/api/milestones/search` is a preview that ranks milestones alone with `MemoryRetriever.search`, until personas can search them.
  - Top strip: a model name that does not fit scrolls inside a box of fixed width (`.pill-name`, CSS only); the request count and cost beside it stay still. `webui_dev` has one long name to show it.
  - `Cache-Control: no-cache` on `/static` so browser reloads always revalidate edited JS/CSS.
- **Providers and cost:** one `_ProviderPool` per `[api_token.<name>]`, which must have a url. `model` and `extra_body` are per provider (`provider_model()`, `LLMAPI.model_for()`, `ChatContextManager.dream_route()`). A usage hook records every request into `llm_usage`; see it with `/usage` and `[usage.daily_limits]`.
- **Backfill:** `scripts/backfill_memory_pages.py` replays transcripts with `is_memorized=1 AND consolidated_at IS NULL`, oldest first; resumable and quota-aware. Already run on the real DB.
- **Test data & local runners:** `scripts/seed_test_persona.py` creates 小橘（測試）, 3 users, and fake October history, and refuses to touch DBs that contain non-test personas. `scripts/webui_dev.py` (port 8071) and `scripts/headless_runner.py` both still run in-process for synthetic/terminal workflows.
- **QA console (`scripts/qa/`, 2026-12-26):** `python -m scripts.qa` (port 8090, local only; `--dashboard-port` defaults to `port + 1`) for the owner's acceptance tests.
  - Modular scenarios (`scenario.py` + `scripts/qa/scenarios/*.py`): strict `scenarios -> core` dependency; drop a `.py` file exporting `SCENARIO` or `SCENARIOS` to auto-register. Broken files or duplicate ids are surfaced on the page without breaking other scenarios.
  - `world.py`: feeds stand-in Discord messages to the real `LLMChatCog.on_message`. Before `cog_load()`, every `discord.ext.tasks.Loop` on the cog is replaced with an explicit `FakeLoop` stand-in (no `discord.ext.tasks` monkey-patching, no hardcoded loop names). Fast-forwarding runs due loops synchronously, tracks per-advance loop runs / model requests / messages / outbound URLs / errors, and never silently swallows exceptions.
  - `dashboard.py` + `dashboard_proc.py`: single persistent dashboard subprocess listening directly on `dashboard_port` (no TCP proxy, no Uvicorn restart). Scenario switches (`switch`) and fast-forwards (`clock`) synchronize synthetic DB, synthetic `config.toml`, cleared traces, and simulated time over stdin/stdout JSON lines; stdin EOF guarantees clean exit with no orphan processes.
  - `net.py`: lightweight `httpx` + fake DNS guard on `SimLoop` (no global `sys.addaudithook`). Scenarios register fake HTTP responses and optional fake DNS entries; SSRF checks (`assert_public_url`) stay intact; unregistered external URLs are rejected and logged.
  - `clock.py`: shifts `SimLoop.time()` and `datetime` / `time_ns` inside `helper_func`, `persona_db`, `cog`, and `webui`. Turn traces keep real time on purpose.
  - `models.py`: `FakeModel` handles chat, tools, and dreaming (`ops` and `rewrite` modes, writing real pages and failing loudly on unparseable prompts). "子代理" runs `claude -p` with Haiku on the owner's subscription after confirmation, strictly validates `action` and required tool parameters, and dreaming always stays on `FakeModel` so fast-forwarding never spends Claude quota.
  - `cards.py`: parses `<!-- qa: scenario-id -->` on the line after a checkbox without altering the condition text read by `roundtable`; ticking edits only that bracket. Fails loudly on corrupt `state.json` or non-zero `git` exit codes. Verdicts, notes, and failure evidence (including background activity) are stored in `ai/Txxx_*/qa.json`. Frontend separates world and card action locks (`worldBusy` / `cardBusy` + `cardSeq`) and action vs poll error banners.
- **Repo layout (2026-12-06):**
  - Runtime, unchanged: entry points `setup_bot.py` / `run_webui.py`, `config_loader.py`, and the packages `cog/`, `helper_func/` (now also `moderation.py`), `persona_db/`, `webui/`, `config/`.
  - `tests/`: `test_*.py` plus the test doubles `fake_config.py` / `fake_llm.py`. `scripts/`: hand-run CLIs (`seed_test_persona`, `headless_runner`, `webui_dev`, `backfill_memory_pages`, `provider_probe` (ex `helper_func/probe.py`), `jev_scoring` / `jev_postprocess`, `peek_screen/`). `docs/`: notes. `output/` (gitignored): `jev/`, `provider_survey/`.
  - Light-touch on purpose (owner, 12-06): a `src/` package layout was rejected because it would rename every import and the cog extension names in `[discord_bot] preload` for an app, not a library.
  - The real DB lives in `config/llm_character_cards.db` (owner, 12-06; `[database] path` and `DB_DEFAULT_PATH`), next to the other gitignored local state (`config/.gitignore` ignores everything but the example).

## 5. Current state
**Works:**
- `remember` → note → dream → page; `search_memory`, including retrying with synonyms.
- Wrong notes are rejected; legacy notes are integrated and tagged 未確認.
- Rehydration after restart; `/bonk` and `/goback` are atomic (cleaning pending notes and, for a hard `/bonk`, unconsolidated turns).
- Two-stage Jev dedupe (9/9 live); `ops` dreaming stress test (6/6).
- Prefix caching on Wafer: 72–84% hit rate with the new layout, versus 21% with the old one (synthetic traffic).
- Backfill CLI end to end, including on the real DB; `/usage`.
- Real persona cards checked live: no `{{time}}`/`{{user}}` volatile-placeholder warnings triggered.
- All 5 cogs load on Linux; 27 slash commands (before `/replymode` and `/proactive`); Bot and WebUI run independently and live.
- Two-tier shared page + migration (owner ran it; live page fine), RSS fetch against a public feed (BBC: 30 new, then 1 on refetch).

**Partial / unverified:**
- Roleplay quality with reasoning off: owner tested live and noted it is noticeably dumber as expected, but acceptable for now on a free/cheap bot. (user verified, marginally worse than the old reasoning-on model, but still coherent and on-topic)
- Cache hit rate on real traffic and with real cache TTLs. (user verified, around 70%-90%)
- Jev dedupe limits: measured on 111 synthetic/constructed pairs (section 4) — the current limits wrongly block high-overlap value changes and appended details; raising `note_dedupe_threshold` to 0.9 removed both at the cost of fewer duplicates caught. Not changed yet: waiting for labeled real pairs from `dedupe_log` (owner's decision).

- Mailbox and proactive messages: offline tests only (`tests/test_mailbox.py`, `tests/test_proactive.py`); not yet tried in Discord. `news_min_score` (3.0) is a guess. The live config has no `[mailbox]` / `[proactive]` section yet (defaults: reactive 2 s; proactive off).

- WebUI RSS and milestones pages (branch `feat/webui-rss-milestones`): offline tests, and both pages operated in headless Chrome on `webui_dev`'s synthetic data; not yet used with the live bot.
- Milestones: offline tests (`tests/test_milestones.py`, in-memory fake channel), and the owner saw a real milestone reach the pinned board in Discord (2026-12-26).

**Not done / known issues:**
- Moderation HOLD has no timeout (a held reply waits forever), and the WebUI has no auth. Fine while localhost-only.
- `ruff check .` with the repo's strict config reports pre-existing style findings in older files/tests; keep all newly added/edited files clean.
- Oversized pages are flagged with a Dashboard badge; compaction (`mode="rewrite"`) is not yet wired to a one-click button or CLI flag.

## 6. Open items and next steps
0. **Dedupe evaluation on real data:** let `dedupe_log` collect live pairs; run `build_dedupe_set --from-db` for constructed pairs from real pages; label a gold set (~50) by hand, then let an LLM judge (the dream proxy, or local Gemma 4 ~30 tok/s) label the rest and send only judge-vs-Jev disagreements to the owner; decide `note_dedupe_threshold` / `jev_dedupe_max_*` from `eval_dedupe` on ≥100 real keepers (0 false blocks → 95% upper ≈ 3.7%). A WebUI labeling view is not built yet.
1. **Compaction workflow:** when a page is flagged oversized (`> page_chars`), add a CLI flag or one-click WebUI action to run one `mode="rewrite"` pass on a paid model.
2. **Local embedding retrieval (deferred):** if BM25 + grep misses persist on real chats, first build an evaluation harness ("probe": memory on vs off), then add a fast local embedding ranker as a third RRF list (plus optional page-over-old-transcript priority).
3. **WebUI hardening (deferred):** HOLD timeout and login/token auth if the WebUI is ever exposed beyond localhost (`--window` / `[webui] moderation_window` is already configurable).
4. ~~Housekeeping~~: done 2026-12-06 with the repo layout (flake fixed, `response_parsing.py` removed).
5. **Try the mailbox and proactive messages live** (branch `feat/mailbox-proactive`): a burst of mentions from two people (one reply, both mentioned, notes attributed with `about`), `/replymode passive`, then `[proactive] enabled = true` with one opted-in tester and a page entry that mentions tomorrow's date. Tune `news_min_score` once real feeds are in.
6. **`forget_user` and shared markers (offered, not decided):** `/forgetme` deletes the user's page, notes and proactive state, but their uid stays in shared-page markers `〔u:…〕`.
7. **Web search (deferred):** own tool, SearXNG first, with the untrusted-content rules; revisit the Jev search trigger then.

## 7. Gotchas
- **Real DB and paid APIs:** never read or modify `llm_character_cards.db` or call paid APIs without the owner's explicit OK. Test with `:memory:` or `scripts/seed_test_persona.py` (the only source of test DBs) and the free dream model (200 requests/day). The OpenRouter test key has a hard $0.1 limit (~$0.0103 used).
- **`memory_pages` vs `memory_page_history`:** only `memory_pages` is live; history is an archive used only for diffs and restore.
- **Persona edits in the standalone WebUI:** `persona_cache` lives in bot RAM, so after editing `personas` through `run_webui.py`, run `/clearcache` in Discord if `setup_bot.py` is running.
- **Prompt invariants:** depth 0 must stay out of stored history, and the system prompt must stay byte-identical between turns. `tests/test_memory.py::test_prefix_is_stable_across_turns_and_speakers` guards this.
- **Config:**
  - After pulling or adding options, run `uv run python -m scripts.check_config` (key paths and types only, never values; exit 1 on missing keys or type differences). The owner has lost time more than once to a section that never made it into `config.toml`. When adding an option, add it to `config_example.toml` too, or the check can't see it.
  - In `config.toml`, `model` must come before any `[api_token.<name>.extra_body]` header; after it, TOML reads it as `extra_body.model`.
  - An empty provider `url` used to make the OpenAI SDK send that key to api.openai.com. It now raises; keep that check.
  - Jev and typesafe urls are base urls; the SDK appends `/v1/systemone` itself.
  - Local Jev needs `compression=False` (on Python 3.14 typesafe-sdk zstd-compresses bodies and the server answers 415) and a non-empty `api_key` (e.g. `"local"`).
- **Run from the repo root:** `config/config.toml` and the default DB path are CWD-relative, and `scripts/` CLIs must run as modules (`uv run python -m scripts.<name>`; `python scripts/x.py` puts `scripts/` on `sys.path` and the project imports fail). Tests: `python -m unittest discover -s tests -t .`. Exceptions: `scripts/peek_screen/*` and `scripts/provider_probe.py` import nothing from the project, so a plain path works too.
- **Dedupe eval from the dev container:** pass `--jev-url http://host.docker.internal:8017 --jev-model jev-latest` (the config's Jev URL is the host's `localhost`; the override also turns compression off). `build_dedupe_set` counts its requests in `--usage-db` (default: the real DB); point it at a temp DB for agent-side tests.
- **One moderation module path:** `helper_func.moderation.pending_manager` is a process-wide global; importing the module under any other path would create a second copy that never sees the installed queue.
- **Offline test imports:** call `tests.fake_config.install()` before importing modules that read `config_toml` at import time (`llm_agent_API`, `jev_API`, `setup_bot`) so offline tests never depend on or touch a real `config/config.toml`.
- **Python env:** never patch `.venv/lib/`. `jieba`'s Python 3.12 `SyntaxWarning` is silenced via `warnings.catch_warnings()` around import in `helper_func/long_term_memory.py`.
- **Dev container (`.devcontainer/`):** the container's `.venv` is a named volume over the workspace `.venv`. The WSL `.venv` points at a uv Python under `/home/rabbi/.local/share/uv/python` that the container doesn't have, so a shared `.venv` would be rebuilt by `uv sync` and break on the host.
- **Headless browser (dev container only):** `scripts/page_shots.py` screenshots every dashboard view at 1280/768/420/320 px and checks for overflow and JavaScript errors (exit 1 = problems, 2 = could not run).
  - The browser and its system libraries are in the image (`/ms-playwright`, `.devcontainer/Dockerfile`), because they need root; the Python package is in the `dev` group. Playwright only starts the browser build of its own version, so `PLAYWRIGHT_VERSION` in the Dockerfile, `pyproject.toml` and `uv.lock` change together (`tests/test_page_shots.py` checks), followed by Rebuild Container.
  - The offline tests must not need Playwright or a browser: they also run on the host.
  - The dashboard overflows by 9 px at 320 px wide (a health-strip pill), so a default run currently exits with 1.
- **WebUI security and frontend:** strict CSP; zero HTML parsing sinks (`el()` + `textContent` only, enforced by `TestNoHtmlParsingInFrontend`); `require_same_origin` on all mutating routes; loopback/token guard on `/internal/*`; stringify Discord ids and `msg_uid` (> `2^53`); use `rem` (not nested `em`) for table textareas.
- **discord.py:** `app_commands.check` (`helper_func/discord_util.py::is_admin_check`) is for slash commands; hybrid commands need `commands.check`.
- **Shell is zsh on host (bash in container):** in zsh, `$VAR` does not word-split (use `${=VAR}`), and an unmatched glob aborts the command (use `find … -delete`).
- **`scripts/webui_dev.py`:** still exists and runs in-process on port 8071 (`python -m scripts.webui_dev`); don't stop it with `pkill -f "<its args>"` from a shell whose own command line contains that pattern (it kills the shell too) — use the PID. SIGTERM is handled and the temp dir is deleted.
- **Commits:** split by phase, and every intermediate commit must still run (check in temporary worktrees if needed). After the owner merges a feature branch, branch again before the next commit (12-10: two commits landed on local `master` and were moved to `feat/mailbox-proactive`).
- **Hidden markers and aliases:** shared-page lines end with `〔u:<uids>〕`. Anything that shows page text to a model or a user must go through `strip_markers` (or `render_numbered_page`, which shows aliases). `P1…` aliases exist only inside one dream prompt; never store them.
- **`shared:archive`:** a real `memory_pages` row (`SHARED_ARCHIVE_SUBJECT`), searchable and editable in the WebUI, but excluded from the index and the dream input on purpose.
- **Rendering `user_prompt`:** use `ChatInteraction.raw_prompt` (multi-speaker batch or proactive turn) to decide between the stored text and "<name> said …"; history expansion, search docs, dreaming and the WebUI prompt preview all do.
- **Mailbox:** `on_message` never calls the LLM; every persona turn must hold `Mailbox.lock(persona_uid)`. Offline mailbox tests use millisecond `MailboxTiming`. `FakeCompletions.calls` keep a reference to the message list, so later tool results get appended: find the user message instead of `[-1]`.
- **Milestones:** `cog_unload` waits (up to 10 s) for a post in progress, because a board whose message id was not stored would be posted a second time. Deleting `config/milestones.db` also forgets the board message: delete the old board by hand.
- **DM channels:** discord.py never caches a DM channel that arrives with a message, so `bot.get_channel(dm_id)` returns `None`. Resolve channels by id with `LLMChatCog._channel` (cache, then `fetch_channel`). The mailbox and proactive messages both use it.

## 8. Glossary
| Term | Meaning |
|---|---|
| Dreaming / dream | Offline LLM pass that turns transcripts and notes into memory pages |
| `ops` mode | Incremental dreaming: numbered-entry `set_title`/`replace`/`delete`/`add` ops, patched line by line |
| `rewrite` mode / compaction | Full-page dreaming; meant for shrinking pages past `page_chars` |
| Depth 0 | Volatile prompt block merged into the user's latest message; never stored |
| Legacy turns | History marked consolidated by migration v1 but never dreamed (`consolidated_at IS NULL`) |
| Jev | Local typesafe-sdk classifier (intent, topic, memorable, decision_impact; dedupe questions) |
| hydrogen | `gemini-4-hydrogen` on the `ggchan` proxy (per-request billing); since 12-10 used for chat and dreaming |
| Wafer | The OpenRouter provider endpoint `wafer/mxfp4`, used for chat until the switch to `ggchan` |
| Rules tier / events tier | The shared page's `群組規則與默契` (curated, never trimmed by code) and `近期事件` (capped per person by code) |
| Marker | Hidden `〔u:1001,1002〕` at the end of a shared-page line: who the entry involves, as uids |
| Alias | `P1`, `P2`… standing for uids inside one dream prompt |
| Mailbox | DB queue of mentions answered in batches per (persona, channel); reactive or passive |
| Proactive message | A turn the persona starts (`origin='proactive'`), sent only with a code-found reason |
| `WebUIBridge` | Bot-side client that delegates moderation to and pushes traces/status to the WebUI |
