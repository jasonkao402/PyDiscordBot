---
plan: plan-v2
from: claude-code
date: 2026-12-16
---

# 計畫 v2：獨立的 `ai-roundtable` CLI（取代「在 PyDiscordBot 內做 `/review` Cog」）

## Context

`ai/plans/plan_v1.md` 想在 PyDiscordBot 內加 `/review` Cog，讓多個模型對計畫挑錯。質詢後有兩個前提不成立：

- 正式 bot 和開發機是**不同機器**，bot 寫不到 Claude Code 讀的 `ai/`。
- 這套流程**其他 repo 也要用**，不該綁在聊天 bot 上。

v1 寫的「既有平行 API Pool」也不存在：`_ProviderPool` 做的是多把 key 輪替。

**目標**：開發機上有一支任何 repo 都能呼叫的 CLI。它先證明紅隊評審真的有用，有用才加 Discord 入口。

## 已定案的決策

| 題目 | 決定 |
|---|---|
| 目的 | 離開電腦也能送審 |
| 程式歸屬 | 獨立小 repo，PyDiscordBot 只是第一個使用者 |
| 手機入口 | 第一階段用 Claude Code 遠端控制；通過驗證後，第二階段才做開發機上的獨立小 bot（另一個 token） |
| 安裝 | repo 與設定放 WSL，掛載進 dev container |
| 模型 | 沿用 `ggchan`、`tokenrouter`，設定格式同 `[api_token.<name>]` |
| 附程式碼 | 固定核心檔＋計畫提到的檔；每個 repo 要寫 `send_code = true` 才送，否則只送計畫 |
| 用量 | CLI 自己記，欄位同 `llm_usage`，多一欄 `repo` |
| 計畫版本 | 絕不覆寫；同名但內容不同就存成下一個版號 |
| 成功標準 | 3 輪合計至少 3 條「屬實、中或高、Opus 沒抓到」，否則移除評審 |
| 判定 | Opus 附程式碼位置提建議，使用者簽核 |
| `#progress` | 保留為本機腳本，併入 CLI |
| 任務卡 | 只認主目錄的 `ai/`；worktree 放 `.worktrees/` |
| 版控 | 只進規則、範本、`roundtable.toml` 與定稿計畫 |

## 第 0 步：使用者先做（容器內做不到）

1. 在 WSL 建 `~/ai-roundtable`（`git init`）和 `~/.config/roundtable/`。**要先建好再重建容器**，bind mount 的來源不存在會讓容器起不來。
2. 在 Discord 建一個 **Forum** 頻道和它的 Webhook（Webhook 只有在 Forum 才能用 `thread_name` 開討論串），以及 `#progress` 的 Webhook。
3. A 部分改好 `devcontainer.json` 後，重建容器。

更正：我在 Q13 說「改一次所有容器都生效」並不準確。每個 repo 的 `devcontainer.json` 都要各加一次同樣的掛載。

## A. PyDiscordBot 的修改（分支 `feat/ai-roundtable`，不動 bot 程式碼）

- **`.devcontainer/devcontainer.json`**：加兩個 bind mount，`${localEnv:HOME}/ai-roundtable` → `/workspaces/ai-roundtable`，`${localEnv:HOME}/.config/roundtable` → `/home/vscode/.config/roundtable`。`postCreateCommand` 最後加 `uv tool install -e /workspaces/ai-roundtable`。
- **`ai/roundtable.toml`（新增）**：`send_code = true`、`max_context_chars = 120000`、`context_files`（`GEMINI.md`、`setup_bot.py`，約 1.5 萬字元）。其他檔案由計畫提到，或用 `--context` 補。
- **`AGENTS.md`**：
  - 開工前也要讀 `GEMINI.md`。目前 Claude 只讀得到 `AGENTS.md`，看不到「不碰真實資料庫、付費 API 要先同意、被要求才 commit」這些規則。
  - 任務卡與 `HANDOFF.md` 一律寫主目錄的絕對路徑；`agy` 在 worktree 執行時加 `--add-dir <主目錄>/ai`，結束後檢查 JSON 的 `denied_actions`。
  - `roundtable review` 會花錢，只有使用者要求時才執行。
  - 評審前先寫好 `ai/reviews/<plan>.opus.md`，寫完前不看其他評審檔。
- **`GEMINI.md`**：更正「container 內沒有 config.toml」。現在有，而且含真實金鑰，代理不可讀出內容。
- **`ai/tasks/task_template.md`**：`worktree: .worktrees/T001`。
- **`ai/reviews/review_template.md`**：移到 CLI repo 當提示詞來源，只留一份。
- **`.gitignore`**：加 `/.worktrees/`、`/ai/reviews/`、`/ai/tasks/T*.md`、`/ai/HANDOFF.md`、`/ai/plans/plan-v*.md`。定稿用 `git add -f` 加入。
- **檔名統一**為 `plan-vN.md`：`plan_v1.md` 改名為 `plan-v1.md`，本計畫存成 `ai/plans/plan-v2.md`。
- **`ai/review.py`**：搬到 CLI repo 當起點。它沒有進 git，不可直接刪。

## B. `ai-roundtable` CLI（Python 3.12，依賴只有 `openai`、`httpx`）

```text
roundtable import <file|-> --name plan-v3          存檔，絕不覆寫，印出實際檔名
roundtable review <plan> [--repo .] [--context FILE] [--dry-run] [--unscored] [--no-discord]
roundtable progress <T001> [--repo .]               讀任務卡 status，發到 #progress
roundtable usage [--day YYYY-MM-DD]                  列出用量
```

模組：`config.py`、`context.py`、`reviewers.py`、`render.py`、`discord_post.py`、`usage.py`、`cli.py`。

**設定** `~/.config/roundtable/config.toml`：`[api_token.*]` 格式與 PyDiscordBot 相同，可直接複製；`[review]` 放 `reviewers`、`timeout = 300`、`max_tokens = 16000`；`[discord]` 放兩個 Webhook。用量存在同資料夾的 `usage.db`。

**`review` 流程**
1. 沒有 `ai/reviews/<plan>.opus.md` 就拒絕執行，除非加 `--unscored`（該輪不計分）。
2. 組上下文：核心檔＋計畫內文提到的檔＋檔案清單。只取 `git ls-files` 內的檔案，拒絕 symlink 和 repo 外路徑。超過上限時先捨棄計畫提到的檔，並印出捨棄了什麼。
3. `--dry-run` 到此為止：列出會送的檔案與字數，不呼叫 API。
4. 用 `asyncio.gather` 平行呼叫，每個模型只發言一輪。設定缺漏、逾時、空回應、`finish_reason=length` 都只算該模型失敗，其他照常。
5. 模型輸出 JSON（嚴重度、類型、章節、問題、建議，最多 8 條）。解析失敗就保留原文並標示格式錯誤，不重試。
6. 每個模型寫一份 `ai/reviews/<plan>.<reviewer>.md`，用表格，每條有編號（如 `ggchan-3`），開頭附 token 數。
7. 發到 Forum 討論串：用模型名當 `username`，**用條列不用表格**，以「一條意見」為單位分段，所以不會切在中間。設 `allowed_mentions: {parse: []}`，避免計畫內文誤觸 @everyone。失敗的模型也要列出。
8. Discord 發送失敗只警告，本機檔案仍算成功；所有模型都失敗才回傳非 0。

**沿用 PyDiscordBot 的寫法**（複製邏輯，不 import）：`_ProviderPool` 的設定檢查與 `usage_numbers()`（`helper_func/llm_agent_API.py`）、`llm_usage` 的 upsert（`persona_db/UsageRepository.py`）。不複用 `long_message_splitter`：實測 2420 字的表格會切在列中間，程式碼區塊也會切斷。

## C. 收束與計分

1. Opus 寫 `<plan>.opus.md` → 執行 `review` → 寫 `<plan>.verdict.md`。每條列出：是否屬實、`檔案:行號`、Opus 是否已抓到、建議採用或駁回。
2. 使用者簽核後，才寫下一版計畫的決策紀錄。
3. 第 1 輪用 `plan-v1`：本次質詢找到的問題就是 Opus 的基準清單，要在執行評審前存檔。第 2、3 輪用之後的真實計畫。
4. 滿 3 輪結算。未達標就移除 `review`，第二階段也不做。

## D. 第二階段（通過計分才做，另開計畫）

開發機上的獨立 Discord bot，只有 `/review file: repo:`。檢查 `OWNER_ID` 與頻道後，呼叫 `import` 和 `review`。`repo` 從設定檔白名單選。必須用**另一個** bot token，因為 PyDiscordBot 啟動時的 `sync_tree` 會把不認得的指令洗掉。

已知限制：兩個階段都需要開發機開著。

## 驗證

- **單元測試（假 client，不花錢）**：一個模型拋例外時另一個照常產出；缺 key 不崩潰；JSON 壞掉保留原文；8 條長意見分段後每段不超過 2000 字且不切斷單條；`import` 不覆寫；未追蹤檔、symlink、`../` 路徑不會送出；`send_code` 未設時只送計畫；沒有基準檔時拒絕執行。
- **PyDiscordBot**：`.venv/bin/python -m unittest discover -s tests -t .` 照舊通過；`git status` 看不到 reviews 與 tasks。
- **容器重建後**：在 PyDiscordBot 內執行 `roundtable review ai/plans/plan-v1.md --dry-run`，確認清單沒有 `config.toml` 與 `.db`。
- **實際執行**：會呼叫閘道，先徵得使用者同意再跑 `plan-v1`。確認兩份評審檔、`usage.db` 有兩列、手機上 Forum 排版可讀。
- **手機**：透過遠端控制貼上一份計畫，請 Claude 執行 `import` 和 `review`，全程不碰電腦。

## 尚未查證

- `tokenrouter` 的免費模型與 `ggchan` 能否接受 5 萬字元以上的上下文，第一次實跑才知道。收不下就調低 `max_context_chars`。
- 兩個閘道是否保留送出的內容。因此私有 repo 預設不送程式碼。
