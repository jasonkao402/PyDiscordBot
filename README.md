# PyDiscordBot

A Discord bot that lets your server chat with **personas**: character cards anyone can create. Mention the bot in an allowed channel and it replies in character as the persona you selected.

Personas **remember people across days**. They take notes during chats, search older conversations when someone brings up the past, and periodically "dream": an offline pass that tidies everything they learned into one memory page per person.

Also included: LaTeX rendering, a local dashboard that traces every chat turn and lets admins hold, edit or reject replies before they're sent, request/cost counters, and an optional "look at my screen" command for OBS.

- [Quick start](#quick-start)
- [Using the bot](#using-the-bot)
- [Admin commands](#admin-and-owner-commands)
- [Writing a persona card](#writing-a-persona-card)
- [How memory works](#how-memory-works)
- [Models and cost](#models-and-cost)
- [Optional extras](#optional-extras)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

---

## Quick start

### 1. What you need
- **Python 3.12+** and [uv](https://docs.astral.sh/uv/).
- A **Discord application** with a bot token.
- An API key for any **OpenAI-compatible LLM API**. The example config uses [OpenRouter](https://openrouter.ai); DeepSeek's own API and others work too. The model should support tool calling (see [Models and cost](#models-and-cost)).

### 2. Install
```sh
git clone <your fork> && cd PyDiscordBot
uv sync
```

### 3. Create the Discord bot
1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and create an application. Under **Bot**, copy the **token**.
2. Still on the **Bot** page, turn on all three **Privileged Gateway Intents**: Presence, Server Members and Message Content. The bot uses `Intents.all()` and won't connect without them.
3. Go to **OAuth2 → URL Generator**:
   - Scopes: `bot` and `applications.commands`.
   - Permissions: Send Messages, Read Message History, Embed Links, Attach Files, and Manage Messages (only needed for `/clear`).
4. Open the generated URL and invite the bot to your server.
5. In Discord, turn on **Settings → Advanced → Developer Mode**. You can now right-click any server, channel or user and choose **Copy ID**. You'll need these IDs in the next step.

### 4. Configure
```sh
cp config/config_example.toml config/config.toml
```
Fill in at least these values in `config/config.toml`:

| Key | What to put there |
|---|---|
| `[discord_bot] token` | the bot token |
| `[api_token.openrouter] keys` | your LLM API key (or set up another provider, see [Models and cost](#models-and-cost)) |
| `[api_token.openrouter] model` | the model id exactly as this provider names it, for example `deepseek/deepseek-v4.1-flash-1017` |
| `[memory] provider_dream` | keep `"openrouter"` if you use OpenRouter; otherwise set it to `""` so dreaming uses the same provider as chat |
| `[auth] admin_list` | your Discord user ID; admins get the admin commands |
| `[auth] channel_list` | IDs of the channels where the bot is allowed to chat |
| `[discord_bot] debug_guild_id` | your server ID; slash commands show up there instantly instead of after a global sync |
| `[discord_bot] debug_channel_id` | optional: a private channel for debug output (token usage, tool calls, dream reports, Jev scores) |
| `[memory] use_jev` | set to `false` unless you run a Jev scorer (see [Optional extras](#optional-extras)) |

Every other option is commented in the example file. The config file is git-ignored; never commit your tokens.

**After every update**, check that your config has the new options:
```sh
uv run python -m scripts.check_config    # lists keys missing from config.toml, type differences and stale keys
```
It prints key names and types only, never values, so its output is safe to share. It exits with 1 when a key is missing or has another type (`--strict`: also for keys the example doesn't have).

### 5. Run
```sh
uv run python setup_bot.py     # Discord bot (runs on its own; 0 s moderation delay when WebUI is off)
uv run python run_webui.py     # Optional standalone dashboard & memory editor at http://localhost:8070
```
The console prints `Bot is online as …`. The SQLite database (`config/llm_character_cards.db`, WAL mode; set by `[database] path`) is created on first start and migrates itself in later versions, so back it up before upgrading. You can start, stop, or restart `setup_bot.py` and `run_webui.py` independently.

### 6. Say hi
In one of the allowed channels:
1. Run `/createpersona` and fill in the form: a name, the character card (see [Writing a persona card](#writing-a-persona-card)) and visibility.
2. Run `/selectpersona` and pick the persona from the list.
3. Send `@YourBot hello!`

> Want to try it without Discord first? `uv run python -m scripts.seed_test_persona` creates a made-up persona with some fake chat history. Then `uv run python -m scripts.headless_runner` lets you chat with it in the terminal. It still needs the LLM settings in your config.

---

## Using the bot

**Talking:** @mention the bot in an allowed channel. It answers as **your** selected persona. Attach an image to the message and the persona can see it.

Mentions are answered in batches: if you (or several people) send a few messages in a row, the persona answers them together in one reply and mentions everyone it is answering. A *reactive* persona answers about 2 seconds after the last message; a *passive* one waits a few minutes, like someone checking their phone now and then (`/replymode`).

Two things that surprise people:
- When the standalone dashboard (`run_webui.py`) is running **and** at least one browser tab is open on it, replies **wait about 6 seconds in the moderation queue** so admins can send, hold, edit or reject them. When the dashboard is closed (or no browser tab is open), replies bypass moderation and send immediately (0 s delay).
- **A persona's chat memory is shared by the whole channel.** Everyone who talks to the same persona is part of one conversation, and the persona knows who said what.

### Persona commands
| Command | What it does |
|---|---|
| `/createpersona` | Create a persona (max 5 per user). *Public* personas can be used by everyone. *Private* ones only by you and members of the *Allowed Roles*: comma-separated role IDs; those members can also edit the persona's name and card. |
| `/editpersona <id>` | Edit a persona you own, or one your role allows. |
| `/selectpersona <id>` | Choose the persona the bot uses when *you* talk to it. Autocompletes, also works as `%selectpersona <id>`. |
| `/listpersonas` · `/currentpersona` | Show the personas you can use · show the one you selected. |
| `/setname` | Set what personas call you, plus a short self-introduction they get to see. |
| `/scoreboard` | Who talks to the bots the most. |

### Memory commands
| Command | What it does |
|---|---|
| `/mymemory` | Privately shows what your selected persona remembers about you. |
| `/forgetme` | Deletes the persona's memory page and notes about you (raw chat logs are kept). |
| `/memo` | Makes the persona "dream" now, i.e. consolidate recent chats into its memory pages. This also happens on its own. |
| `/bonk` | Clear the persona's current conversation (persona owner or admins only). If there are not-yet-dreamed turns or pending notes, it shows who is affected and asks: clear only the conversation, or also delete those turns and notes. Consolidated history and memory pages always stay intact. |
| `/goback` | Undo the persona's last exchange and delete any pending notes it wrote (persona owner or admins only). |

### Conversation commands
| Command | What it does |
|---|---|
| `/replymode [reactive\|passive]` | Show or set how your selected persona answers mentions (setting it: persona owner or admins). |
| `/proactive me [on\|off]` | Allow your selected persona to start a conversation with you now and then. Off by default. |
| `/proactive persona [on\|off]` | Let the persona start conversations with people who allowed it (persona owner or admins). |

A persona only starts a conversation when it has something to say: a day you mentioned is today, tomorrow or yesterday, or a news item matches your interests. It writes at most one message at a time, in the channel where you last talked to it, never between midnight and 9:00 (Taiwan time), and writes less often if you don't answer. After 3 unanswered messages it waits until you talk to it again. The bot owner must also turn the feature on (`[proactive] enabled`).

### Other commands
`/latex <formula>` renders LaTeX · `/hello` · `%ping` · `%sel a b c` picks one at random. The prefix for text commands is `%`.

---

## Admin and owner commands
There are two permission levels:
- **Admin**: anyone listed in `[auth] admin_list`.
- **Owner**: the Discord application's owner, as set in the Developer Portal.

| Command | Who | What it does |
|---|---|---|
| `/usage [day]` | admin | LLM requests, tokens, cache hits and cost per model for today (or the given day) |
| `/chathistory <persona>` · `/memorypage <persona> [user]` | admin | Inspect a persona's current conversation · a memory page and its version history |
| `/debugmode` | admin | Dry run: the bot stops calling the LLM and logs prompts instead |
| `/selectmodel` · `/refreshmodels` | admin | Switch to another model on the chat provider (until restart) · reload that provider's model list |
| `/clearcache` · `/testmodal` | admin | Clear the in-memory caches · test the modal UI |
| `/peek [prompt]` | admin/owner | Let the persona look at your OBS screen (see [Optional extras](#optional-extras)) |
| `/toml` | owner | Reload `config.toml` without restarting (a new chat provider or model still needs a restart) |
| `/reload` · `/sync [guild]` · `%load` · `%unload` | owner | Reload cogs · sync slash commands · load or unload cogs (`-l` lists them, `-a` means all) |
| `/clear [n]` · `%close` | owner | Delete the last n messages · shut the bot down |

---

## Writing a persona card
The card is the character's system prompt. Write it in the language the persona should speak. For example:

```text
你是{{char}}，一隻在巷口咖啡廳當店長的橘貓，說話活潑、愛撒嬌，會叫客人的名字，句尾偶爾加「喵」。
```

**Placeholders:**

| Placeholder | Becomes | Notes |
|---|---|---|
| `{{char}}` | the persona's name | |
| `{{date}}` | today's date | |
| `{{user}}` | the current speaker's name | changes per request |
| `{{descr}}` | the speaker's `/setname` self-introduction | changes per request |
| `{{time}}` | the current time | changes per request |

Write `\{{x}}` to keep the braces literally.

**Tip:** you don't need `{{time}}`, `{{user}}` or `{{descr}}` in a card. The bot already adds the current time, the speaker and their self-introduction right before every message. Leaving those three placeholders out also keeps the card identical between requests, so the provider can cache it, which makes chats cheaper and faster (see [Models and cost](#models-and-cost)). The bot prints a warning when a card uses them.

**Shared instructions for all personas** go in `[prompt_preset]`, ordered like a SillyTavern preset:
- `main`: the system prompt
- `before_char`: world info
- the persona card itself
- `after_char`: reply rules and formatting
- `depth0`: text placed right before the user's message

---

## How memory works
The design follows Anthropic's [The components of agent memory](https://www.anthropic.com/research/components-of-agent-memory):

```
chat logs ──► notes ──► memory pages ──► what the persona sees every turn
(every turn)  (remember tool) (built by "dreaming")  (index + the current speaker's page)
```

- **During a chat**, the persona has two tools:
  - `search_memory`: searches its memory pages, notes and older chats by keyword. An entry whose own text matches ranks above one that matches only through its page or section heading.
  - `remember`: writes a note. A note the persona already has is skipped, and the tool tells the model so. When local Jev is enabled (`[memory] use_jev = true`), high-overlap candidates are checked semantically so updates and state progressions (e.g. a plan becoming completed, or a reversed preference) still get saved without relying on hardcoded keyword lists. Tune with `[memory] note_dedupe_threshold` (`0` turns it off).
- **Dreaming** is a separate LLM pass. It runs after `summary_memory_range` new turns, when the persona has been idle for `dream_idle_minutes`, or on `/memo`. It checks notes against what was actually said, ignores persona roleplay banter, rejects contradicted notes, and updates pages incrementally using numbered-entry ops (`[memory] dream_mode = "ops"`, default) across 5 fixed coarse sections so untouched entries keep exact wording; set `dream_mode = "rewrite"` for full-page compaction. Every fact gets a date and is tagged 已確認 (confirmed) or 未確認 (unconfirmed).
- **Each turn**, the persona sees a short index of everyone it knows plus the current speaker's page (every speaker's page when several people are answered together). Older details are found through `search_memory`.
- **The shared page** (what the persona knows about the group) has two parts: *group rules and in-jokes*, which dreaming keeps short and the code never deletes, and *recent events*, where the code keeps the newest few per person (`[memory] shared_events_per_user`) and moves older ones to a hidden archive page that `search_memory` still finds.
- **News (optional):** with `[rss] enabled` and some `[[rss.feed]]` entries, the bot fetches those feeds and `search_memory` can find recent items, labelled 新聞. News is outside information: it is never stored as memory and never makes a persona talk on its own.
- **After a restart**, the persona reloads its recent conversation from the database.

**Upgrading from an older version?** Chats from before the memory system don't have pages yet. Build them with:
```sh
uv run python -m scripts.backfill_memory_pages                # plan and estimate, no LLM calls
uv run python -m scripts.backfill_memory_pages --persona 21   # replay one persona's history, oldest first
```
The backfill can be resumed, stops at `[usage.daily_limits]`, and can run while the bot is running. Back up the database first. It uses the same provider and model as dreaming; for one run, `--provider <name>` switches provider (and takes its model), and `--model <id>` picks another model on the provider.

More background is in [KNOWLEDGE_TRANSFER.md](KNOWLEDGE_TRANSFER.md).

---

## Models and cost
- **Any OpenAI-compatible endpoint works.** Add an `[api_token.<name>]` section with `url`, `keys` (several keys rotate round-robin) and `model`. Then point `[llm_model] provider_llm` at it.
- **The model follows the provider.** Providers often name the same model differently, so each section holds its own `model`. Switching the chat provider means changing only `provider_llm`, then restarting. Write `model` above any `[api_token.<name>.extra_body]` header, or TOML makes it part of `extra_body`.
- **Tool calling** is what lets the persona search and take notes. If your model or endpoint doesn't support it, set `[memory] agent_tools = false`: the bot then searches on the persona's behalf and adds the results to the prompt.
- **Requests per chat turn: 1, 2 or 3.** This matters most on a provider that bills per request.
  - **1:** no tool call, or a reply plus a `remember` call. A note's result is just "noted", so the reply is sent without asking the model again (`[memory] remember_inline`, on by default).
  - **2:** one round of tools the answer depends on, such as a `search_memory` (with or without a `remember` next to it), then the answer. A `remember` with no reply text also takes 2.
  - **3:** the second round depends on the first one's result, for example an empty search retried with other words, or a search whose result the persona then takes a note about. After `max_tool_rounds` (2) rounds the model has to answer.
  - Set `parallel_tool_calls = true` in a provider's section so the model can make independent calls (search and note) in the same round. Check first with `uv run python scripts/provider_probe.py <provider>`, since some providers reject it. If you override `[prompt_template] memory_rules`, copy the two lines about combining tool calls from `DEFAULT_MEMORY_RULES` in `helper_func/chat_context_manager.py`.
- **Per-provider request options** go in `[api_token.<name>.extra_body]`, for example OpenRouter's `reasoning = { enabled = false }` or `provider = { order = [...] }`.
- **Dreaming can use a different provider**: set `[memory] provider_dream`, and dreaming uses that section's `model`. With `""`, it uses the same provider and model as chat. For a different dream model on the same service, add a second section (such as `[api_token.openrouter_dream]`) with the same `url` and `keys`. Dreams are rare but large, so a provider that bills per request, or a free daily quota, fits them well.
- **Watch spending** with `/usage`. Set `[usage.daily_limits]` to get warnings in the debug channel at 90% and 100% of a model's daily limit.

Measured on test data: `deepseek/deepseek-v4.1-flash-1017` on OpenRouter, with reasoning disabled and the default prompt layout, cost about **$0.00007 per chat turn**, with roughly 70% of the prompt served from the provider's cache. With reasoning on, it cost about 2–3× as much.

---

## Optional extras

### Dashboard & Memory Editor (`run_webui.py`, http://localhost:8070)
A standalone developer monitor and memory/persona editor that runs in its own process against SQLite WAL (works even when `setup_bot.py` is stopped):

```sh
uv run python run_webui.py                                      # uses config.toml defaults
uv run python run_webui.py --db config/llm_character_cards.db --port 8070 --window 6
```

It has six parts:

- **Turns.** Every chat turn pushed by the running bot since boot, failed ones included, newest first. Live in-flight lines show the current phase (`LLM request 1`, `tool search_memory`, `moderation`). Click a turn to inspect requests (tokens, cache hit, latency, cost, errors), full tool results, and prompt layout / prefix-cache stability diffs.
- **Health strip** (top bar). Today's requests per model against `[usage.daily_limits]`, plus the chat cache-hit rate over the last hour. Set `billing = "token"` or `"request"` on each `[api_token.<name>]`.
- **Memory & Persona Editor.** Pick a persona to view and edit:
  - **Persona card**: view/edit name and character card inline (with volatile-placeholder warnings for `{{time}}`/`{{user}}`), plus a **Preview (`預覽`)** popup that renders the exact `sys` / `user` / `bot` message sequence sent to the LLM with collapsible `prompt_preset` segments (`main`, `before_char`, `persona`, `after_char`, `memory_index`, `history`, `depth0`, `speaker_memory`) — works on unsaved drafts too. (Run `/clearcache` in Discord if the bot is running.)
  - **Consolidation status & memory index**: unconsolidated turns vs. dream threshold, pending notes, dreaming/backoff state, and the cacheable `<記憶索引>` preview.
  - **Memory pages**: inline markdown editor with `Ctrl+Enter` save, optimistic locking (`409` on concurrent dream conflict), oversize warning badge when exceeding `page_chars`, version history diffs, and two-step **one-click restore** to any prior version (old versions are always archived to `memory_page_history`).
  - **Notes**: filter by status (`pending`, `integrated`, `rejected`), click to collapse/expand long notes, and edit, reject, reopen, or delete pending/rejected notes.
  - **Search probe & transcript cleaner**: runs the persona's real `search_memory` (BM25 + grep + RRF), collapses long hits on click, and lets you **edit or delete `chat_interactions` transcript hits** directly to clean up bad historical replies.
- **RSS.** The stored news items, filtered by feed and state. Edit an item, mark it expired (personas no longer find or mention it; you can restore it), delete it for good, or add one by hand to an existing feed. Changes count from the next search on, and fetching the feed again neither undoes an edit nor brings a deleted item back. The feeds themselves are set in `config.toml` (`[[rss.feed]]`). A search test runs a persona's real `search_memory` and marks the news among the hits.
- **里程碑 (milestones).** Read-only: the newest 200 milestones, with a count and the last date per project. Reads `config/milestones.db` (another path: `--milestones-db`), also while the bot is off. Its search test ranks all milestones the way `search_memory` would; personas can't search milestones yet.
- **Moderation rail.** Appears on the right whenever a reply is waiting. Active **only when `run_webui.py` is running and at least one browser tab is connected to `/ws`** (otherwise replies send in 0 s). Admins can send immediately, hold, edit, or reject; if the WebUI drops mid-moderation, the bot fails closed (`REJECTED`) so a held reply is never accidentally sent.

Traces live in memory only (`[webui] trace_limit`, default 200 turns). Static assets are served with `Cache-Control: no-cache` so browser reloads always pick up UI edits.

The page has **no login**, so keep `[webui] host = "localhost"`. All mutating routes enforce same-origin checks, and `/internal/*` (bot → WebUI bridge) only accepts loopback clients (or a matching `[webui] internal_token` via `X-Internal-Token`).

To work on the dashboard without Discord or an LLM, run `uv run python -m scripts.webui_dev` and open http://localhost:8071.

In the dev container, `uv run python -m scripts.page_shots` takes a screenshot of every dashboard page at 1280, 768, 420 and 320 px and reports pages wider than the window and JavaScript errors. It starts `webui_dev` by itself; use `--url` for a dashboard that is already running and `--out` to choose the folder. It needs the container's headless browser: if it says the browser is missing, run **Rebuild Container** in VS Code.

### Jev scorer
An optional local classifier (it uses the `typesafe-sdk` package) that scores each turn for intent, topic and how memorable it is. Its scores are only hints for dreaming. Configure it with `[llm_model] provider_jev` and the matching `[api_token.jev_local]` section: `url` is the server's base URL and `model` is the Jev model id (such as `jev-latest`). If you don't run Jev, set `[memory] use_jev = false`.

### OBS screen peek (`/peek`)
```sh
uv sync --extra obs
uv run python scripts/peek_screen/obs_debug.py   # find the camera index of the OBS virtual camera
uv run python scripts/peek_screen/obs_peek.py    # serves a grid of recent frames on http://127.0.0.1:8900/grid
```
Then set `[obs_peek] enabled = true`. `/peek` sends the frame grid to the selected persona. Only the text `[畫面截圖] <prompt>` is remembered, never the image.

### Milestone board (`cog/milestones.py`)
Push a one-line milestone from any of your machines through a Discord webhook; the bot stores it in `config/milestones.db` and keeps one pinned board with the newest milestone of every project. Milestones sent while the bot was offline are picked up when it comes back. No LLM is involved.

1. Make a private channel for the incoming messages and create a webhook in it. The sender is not part of this repo; the message format is described in `helper_func/milestone.py`.
2. Fill in `[milestones]` in `config.toml`: `ingest_channel_id` (that channel) and `board_channel_id` (where the board goes).
3. Give the bot View Channel and Read Message History in the first channel, and Send Messages, Embed Links and Pin Messages in the second.
4. Add `"milestones"` to `[discord_bot] preload` and restart (or `/toml`, then `%load milestones`).
5. Send one milestone. The console prints the id of the unknown webhook; add it to `[milestones.webhooks]` as `"<id>" = "<machine name>"` and run `/toml`. Then send that milestone again: messages from an unknown webhook are not picked up later.

A milestone with `"announce": true` also gets its own message in the board channel, unless it is more than 24 hours old when the bot sees it. After changing a channel id, run `/toml` and then `/reload`.

### Terminal chat (`scripts/headless_runner.py`)
`uv run python -m scripts.headless_runner` runs the whole memory stack without Discord. It uses these environment variables:
- `HEADLESS_DB`: the database file.
- `HEADLESS_PERSONA_ID`: defaults to 1.
- `HEADLESS_USER_ID`: defaults to the first admin.

Besides chatting, you can type these commands:

| Command | What it does |
|---|---|
| `dream` | Run a dreaming pass now |
| `recall <query>` | Search memory and show the ranked results |
| `page [uid\|shared]` | Show a memory page |
| `notes` | List pending notes |
| `history` | Show the current conversation |
| `usage` | Show today's requests and cost |

---

## Troubleshooting
| Symptom | Fix |
|---|---|
| Bot ignores @mentions | Check that the channel is in `[auth] channel_list` and that you ran `/selectpersona`. The console prints `Ignored message from … in channel …` for channels that aren't allowed. |
| Slash commands don't show up | Set `debug_guild_id` (instant), or wait for the global sync, which can take up to an hour. `/sync` re-syncs. |
| `PrivilegedIntentsRequired` | Turn on the three intents in the Developer Portal (Quick start, step 3). |
| `ExtensionNotFound` | Names in `[discord_bot] preload` must match the file names in `cog/` exactly (case-sensitive on Linux). |
| `[api_token.x] has no url` / `Unknown LLM provider` | Every provider section needs `url` and `keys`. |
| `[api_token.x] has no model` / `is missing or has no model` | Add `model` to that section, above any `.extra_body` header. The old `model_main`, `model_dream` and `model_jev` keys are no longer read. |
| A custom cog folder is ignored after an upgrade | `[discord_bot] directory` is now `cog_directory` (the default is still `./cog`). |
| `404 Model not found` | The section's `model` has to match the provider's list exactly. `/refreshmodels` shows the chat provider's list. |
| `[Jev] disabled` / `Jev analyze_turn skipped` | Harmless if you don't use Jev; set `use_jev = false`. A `415` error from a local Jev server means request compression: leave `compression` unset for local servers. |
| A new feature does nothing after an update | Its config section is probably missing: run `uv run python -m scripts.check_config`. |
| The milestone board doesn't change | Look for `[milestones]` lines in the console: they name the missing setting or permission, and say why a message was skipped. |
| Replies feel slow | That's the 6-second moderation wait (see [Moderation](#moderation-web-page)). |
| A persona "forgot" something | Check `/mymemory` or `/memorypage`, run `/memo`, and look at the dream report in the debug channel. |

---

## Development
```sh
uv run python -m unittest discover -s tests -t .   # offline: in-memory DB, fake LLM client
uv run ruff check .
```
Run everything from the repository root: `config/config.toml` and the default database path are relative to it, and the CLIs in `scripts/` run as modules (`uv run python -m scripts.<name>`) so they can import the project packages.

| Path | What's inside |
|---|---|
| `setup_bot.py` | Pure Discord bot entry point and owner commands (delegates optional moderation & traces via `webui_bridge.py`) |
| `run_webui.py` | Standalone dashboard & memory editor server (SQLite WAL, no Discord/LLM dependency) |
| `cog/` | Discord commands. `llm_chat.py`: chatting and memory commands. `llm_debug.py`: admin commands. `persona_manager.py`: persona commands. `milestones.py`: the milestone board. `archive/`: old, unused cogs |
| `helper_func/chat_context_manager.py` | Shared state, one chat turn, dreaming (`ops` / `rewrite`), usage counters |
| `helper_func/llm_agent_API.py` | OpenAI-compatible client pools, the tool-call loop, the session window |
| `helper_func/long_term_memory.py` | Search (BM25 + grep + RRF), memory-tool rules, note-dedupe helpers |
| `helper_func/dreaming.py` | Incremental `ops` & full-page `rewrite` dream prompts, person aliases (P1, P2…), fail-closed parsers |
| `helper_func/memory_page_format.py` | Page format helpers: sections, hidden uid markers, the shared page's event cap and archive, the memory index |
| `helper_func/mailbox.py` | Batching mentions per persona and channel (reactive / passive timing) |
| `helper_func/proactive.py` | Personas starting conversations: reasons, backoff, quiet hours |
| `helper_func/rss_feed.py` | RSS / Atom fetcher (conditional GET, public addresses only) |
| `helper_func/milestone.py` · `milestone_db.py` | Milestones: settings, message check and board text · their own SQLite file |
| `helper_func/utilFunc.py` · `discord_util.py` | Shared helpers, no `discord.py` (the WebUI imports them) · helpers that need `discord.py`: splitting long messages, the admin check |
| `helper_func/prompt_preset.py` | Prompt layout (cache-friendly order, depth 0, labelled preview segments) |
| `helper_func/turn_trace.py` | Per-turn traces for the dashboard (local + remote ingestion) |
| `helper_func/webui_bridge.py` | Bot → WebUI HTTP bridge (`RemotePendingMessageManager` + best-effort trace/status push) |
| `helper_func/moderation.py` | Moderation queue (`PendingMessageManager`; the process-wide `pending_manager` is installed by each entry point) |
| `persona_db/` | SQLite repositories and schema migrations (`DDL.txt` documents the schema) |
| `webui/` | Dashboard: FastAPI app (`app.py`), standalone `store.py`, `/internal/*` bridge (`internal.py`), live websocket + moderation, `/api/traces`, `/api/health`, `/api/memory` (pages/notes/transcripts/persona editor + prompt preview), `/api/feeds` (RSS items), `/api/milestones` (read-only), static page (`static/`, no build step) |
| `tests/` | Offline unit tests (`test_memory.py`, `test_db.py`, `test_webui.py`, `test_webui_pages.py`, `test_rss.py`, `test_mailbox.py`, `test_proactive.py`, `test_eval_dedupe.py`, `test_milestones.py`) plus `fake_config.py` (fake LLM provider) and `fake_llm.py` (scripted fake OpenAI client) |
| `scripts/qa/` | QA console: `python -m scripts.qa`, http://localhost:8090 (persistent real dashboard on `--dashboard-port`, default `port + 1`). Modular scenario auto-discovery (`scripts/qa/scenarios/*.py`), explicit `FakeLoop` stand-ins, `httpx` + fake DNS outbound guard, simulated clock, and task-card verdict recording (`<!-- qa: id -->`) |
| `scripts/` | Hand-run CLIs: `seed_test_persona.py` (test data), `headless_runner.py` (terminal chat), `webui_dev.py` (dashboard on synthetic data, port 8071), `page_shots.py` (dashboard screenshots and layout check, dev container only), `backfill_memory_pages.py` (history backfill), `provider_probe.py` (provider/model feature survey), `eval_dedupe.py` · `build_dedupe_set.py` (measure the note dedupe thresholds; labeled pairs in `data/`), `jev_scoring.py` · `jev_postprocess.py` (Jev analysis), `peek_screen/` (OBS frame-grid service), `migrate_shared_page.py` (one-time split of old shared pages into the two parts), `stress_shared_dream.py` (shared-page dreaming on synthetic data), `check_config.py` (key-tree diff of `config.toml` against the example, no values shown) |
| `docs/` | Developer notes |
| `output/` | Script outputs (gitignored) |

Test with made-up data (`scripts/seed_test_persona.py`), not real users' chats.

**Measuring the note dedupe.** Every pair the `remember` dedupe compares is stored in `dedupe_log` (`[memory] dedupe_log`), with its word coverage, Jev scores and decision; blocked notes are recorded nowhere else. `scripts/eval_dedupe.py` replays labeled pairs (`duplicate` / `new_info` / `update`) through the same rule and prints catch rate, false blocks (the costly error: a lost fact) with a 95% upper bound, per-kind results and a threshold sweep. The summary contains no note text, so it is safe to share.
```sh
uv run python -m scripts.eval_dedupe                                   # the synthetic set in scripts/data/
uv run python -m scripts.build_dedupe_set --from-db --limit 40 --print # rewrite real entries in known ways (labels by construction)
uv run python -m scripts.eval_dedupe --cases output/dedupe_sets/<file>.jsonl --cases scripts/data/dedupe_cases.jsonl
uv run python -m scripts.eval_dedupe --from-log                        # labeled rows of dedupe_log
```
