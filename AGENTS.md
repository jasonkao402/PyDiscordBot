# 代理共用規則

適用於 Claude Code、Antigravity 以及任何在這個 repo 工作的代理。

## 開工前
1. 讀 `GEMINI.md`（所有代理都適用：不碰真實資料庫、付費 API 要先同意、被要求才 commit），再讀 `ai/HANDOFF.md` 和指派給你的任務卡 `ai/tasks/Txxx.md`。
2. 只在任務卡 `worktree:` 欄位指定的 worktree 和分支裡改檔案。
3. 任務卡 `scope:` 以外的檔案不要動；需要動的話，在卡片的「卡關 / 問題」寫下原因並停手。

## ai/ 只認主目錄那一份
- worktree 放在 repo 內的 `.worktrees/Txxx`。程式碼在 worktree 裡改，任務卡和 `ai/HANDOFF.md` 一律用絕對路徑寫回主目錄的 `ai/`。
- 在 worktree 裡派工給 `agy -p` 時加上 `--add-dir <主目錄>/ai` 和 `--output-format json`。就算回 `SUCCESS`，也要檢查 `denied_actions` 是不是空的。

## 計畫評審（`roundtable`）
- `roundtable review` 會呼叫付費 API，只有使用者要求時才執行；`--dry-run` 不花錢，可以隨時用。
- 流程：讀計畫和相關程式碼 → 寫基準清單 → 挑出評審需要看的檔案 → `--dry-run` 核對清單 → 在背景執行 `roundtable review <plan> --context <檔案…>`，完成後再讀結果。
- `--context` 只放能用來查證計畫的程式碼。代理規則、其他計畫這類文件不要附。
- 評審前，Opus 先把自己找到的問題寫進 `ai/reviews/<plan>.opus.md`。寫完之前不要看其他評審檔。
- 評審後寫 `ai/reviews/<plan>.verdict.md`：逐條列出是否屬實、`檔案:行號`、Opus 是否已抓到、建議採用或駁回。由使用者簽核。
- 判定表最上面先放「需要使用者細看」：評審提出、Opus 沒抓到、而 Opus 又建議駁回（含部分駁回）的意見，並寫清楚駁回理由。Opus 在這裡等於裁決自己有沒有漏抓，最可能偏袒自己。沒有這種意見也要寫「無」。
- 使用者給的新計畫用 `roundtable import` 存檔，不要直接覆寫 `ai/plans/` 的檔案。

## 工作中
- 每完成一個子步驟，就在任務卡的「進度紀錄」加一行：時間、做了什麼、結果。
- 狀態只用這幾個值：`todo`、`doing`、`blocked`、`review`、`done`。改狀態時同步更新卡片頂端的 `status:`，再執行 `roundtable progress Txxx`。
- 事實以程式碼和測試為準。評審意見只是待查的線索，不是事實。

## 收工前
- 跑任務卡「驗收條件」列出的測試或指令，把結果貼進進度紀錄。
- 狀態改成 `review`（不是 `done`，`done` 由 Opus 或開發者審完才改）。
- 更新 `ai/HANDOFF.md`：目前狀態、未解問題、下一步。

## 不要做
- 不要改別張任務卡，也不要改 `ai/plans/` 裡已定稿的計劃。
- 不要把密碼、金鑰或 token 寫進任何 `ai/` 底下的檔案。
