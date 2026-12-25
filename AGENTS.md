# 代理共用規則

適用於 Claude Code、Antigravity 以及任何在這個 repo 工作的代理。

## 開工前
1. 讀 `GEMINI.md`（所有代理都適用：不碰真實資料庫、付費 API 要先同意、只 commit 到功能分支、合併由使用者做），再讀指派給你的任務卡 `ai/Txxx_名稱/task.md`。返工時也要讀同一個資料夾裡最新的 `review-N.md`。
2. 只在使用者指定的 worktree 和分支裡改檔案；沒有指定就先問。
3. 任務卡「範圍」以外的檔案不要動；需要動的話，先停手問使用者。

## ai/ 只認主目錄那一份
- worktree 放在 repo 內的 `.worktrees/Txxx`。程式碼在 worktree 裡改，`ai/` 底下的檔案一律用絕對路徑寫回主目錄。
- 在 worktree 裡派工給 `agy -p` 時加上 `--add-dir <主目錄>/ai` 和 `--output-format json`。就算回 `SUCCESS`，也要檢查 `denied_actions` 是不是空的。

## 計畫評審（`roundtable`）
- 送審與複查的步驟在全域的 `roundtable` skill（來自 ai-dotfiles，不放在專案裡）。
- `roundtable review` 和 `roundtable judge` 會用掉 Antigravity 額度，只有使用者要求時才執行。
- 計畫或設計文件放在所屬任務資料夾的 `design.md`，其他任務要用就引用它的路徑，不要另開資料夾。
- 計畫要由使用者定稿，才能拆任務卡和派工。

## 任務流程（實作者 A、審查者 B，使用者居中）
- 開任務卡用 `roundtable new "<名稱>"`，不要手動建資料夾。驗收條件要由使用者確認過才開始實作，之後要改也先問。
- 事實以程式碼和測試為準。審查意見是待查的線索，先重現再動手。

**你是 A，實作完成時**
1. 跑測試，commit 到功能分支，再執行 `roundtable handoff Txxx --base <主分支>`（返工後不用 `--base`）。
2. 照它列出的缺項填 `handoff.md`，再執行一次，直到它印出給 B 的提示詞。
3. 把還沒打勾的驗收條件和那段提示詞交給使用者，然後停下來。不要自己打勾，也不要自己叫 B。

**你是 A，返工時**
- 修程式碼，不要改 `review-N.md`，也不要為了通過而放寬測試或驗收條件。修完照上面再交接一次。

**你是 B，審查時**
- 照 `review-N.md` 開頭的說明填完，再執行 `roundtable seal Txxx`。不要改專案的程式碼。

## 里程碑
- 只有使用者明確要求時，才用 `emit-milestone` skill 發；任務完成或審查通過都不會自動發。
- 只能在宿主機發。dev container 刻意沒有設定 webhook，不要去找它或環境變數。

## 不要做
- 不要改別的任務資料夾。
- 不要讀 `ai/archive/`：那是停用的舊計畫與評審，內容已經過時。使用者點名要看時才讀。
- 不要把密碼、金鑰或 token 寫進任何 `ai/` 底下的檔案。
