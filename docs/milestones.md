# 里程碑收件、看板與公開快照

[回知識索引](../KNOWLEDGE_TRANSFER.md) · [設定範例](../config/config_example.toml) · [離線 demo](../scripts/milestone_snapshot_demo.py) · [回歸測試](../tests/test_milestones.py)

## 三個介面分開看

| 介面 | 欄位與用途 |
|---|---|
| Discord webhook 收件 | `schema` 為 `milestone.v1` 或 `milestone.v2`，兩版都能進入內部看板。 |
| 內部看板、公告、WebUI | 使用內部 `project` 與 `summary`。[WebUI](../webui/milestones.py) 唯讀查詢里程碑庫。 |
| 公開快照 | `schema_mcp` 固定為整數 `1`。只發布核准的 v2 公開狀態，供 `ai-dotfiles#T010` 讀取，消費端無須存取 SQLite。 |

[parse_milestone](../helper_func/milestone.py) 一次解碼單獨的 JSON 程式碼區塊，拒絕重複、多餘、缺漏的鍵及未知版本。v1 六鍵為 `schema`、`event_id`、`project`、`summary`、`announce`、`created_at`。v2 再加 `project_id`、`state`。事件 ID 用小寫 UUID v4，專案代號是 1–40 字小寫 slug。時間要有明確 UTC 偏移。內部 `summary` 可去除首尾空白後檢查 1–200 字，`announce` 必須是布林值。`state` 是 1–80 字可列印公開文字，拒絕首尾空白、網址、斜線、Discord 提及和連續 15 位以上十進位數字。

## 補抓與公告的取捨

[MilestonesCog](../cog/milestones.py) 的 `on_message` 只收存，再喚醒單一背景工作。重連時也補抓。只有補抓能推進 `backfill:<channel>` 游標，避免即時訊息越過還沒補到的區段。重讀依 `event_id` 去重，重複事件取最早的 Discord 訊息。排序和年齡用訊息 ID 還原時間，不能信任送件端時鐘。

[MilestoneDatabase](../helper_func/milestone_db.py) 獨立於角色庫，保存看板訊息 ID。卸載時最多等 10 秒讓正在發送的看板存下 ID，丟失資料庫會忘記既有看板。公告先標完成再送。遇到結果未知的網路故障不重送，確定未送出的 403 或 404 才改回待送，超過 24 小時不再送。

## 公開契約

[快照發布器](../helper_func/milestone_snapshot.py) 嚴格檢查以下兩層。更換鍵名時同步更新 `_ENVELOPE`、`_validate`、`publish_snapshot`、`TestSnapshots.check_public` 與黃金範例。

- 封套固定五鍵。`schema_mcp` 只接受整數 1，拒絕舊鍵、混用、布林、字串及浮點數。`grant_generation` 為正整數，`generated_at`、`expires_at` 是台灣時間 ISO 8601 秒精度，`projects` 是陣列，撤回全部可為空。
- 每個專案固定六鍵。`project_id`、`display_name` 來自核准映射，`summary` 和 `state` 都取清理後的公開 state，`as_of` 是勝出訊息在 UTC+8 的日期，`revision` 是正整數。內部摘要、來源專案、機器名、事件及 Discord ID、路徑不得輸出。
- 候選必須同時匹配內部 `source_project` 與公開 `project_id`。只選最新有效 v2，沒有候選就省略。發布順序為訊息由新到舊，同時以公開代號升冪排序。`announce` 不決定發布資格。
- `revision` 從 1 起，勝出事件、訊息、日期、公開內容或顯示名稱改變才遞增。移除後保留版本紀錄。`grant_generation` 從 1 起，移除原有核准項目或改變來源映射才增加。單純新增或續期不增加。
- `[milestones.snapshot]` 未設或輸出路徑為空字串時不發布。預設有效 24 小時，每 60 分鐘續期。`/toml` 喚醒重建，以 `still_current` 防止舊設定在寫入途中生效。沒有看板頻道仍可發布。
- 同目錄私有暫存檔寫入後 flush、fsync、重讀驗證。先提交版本再原子替換檔案，避免對外露出未登記版本。替換失敗只回復發布中繼資料，保留期間新收的事件。例外訊息不能洩漏檔案路徑或原始內容。

## 交接驗證

在[隔離環境](verification.md) 執行 `.venv/bin/python -m scripts.milestone_snapshot_demo`。四段應顯示版本 1、2、重送仍為 2、清單撤空且核准世代增加。另跑 `.venv/bin/python -m unittest tests.test_milestones tests.test_webui.TestRunsWithoutBotModules`。

`golden_fixtures()` 使用固定時鐘和合成資料，回傳正常、清空、過期三個檔名及內容。T011 的本機交接資料在主目錄 `ai/T011_發布核准專案的純淨里程碑快照/`，包括 `plan.md`、`sample-snapshot.json`、`sample-snapshot-empty.json`、`sample-snapshot-expired.json`。它們未納入 Git。需要更新時用產生器重建，UTF-8、兩格縮排、保留中文、末尾換行。固定日期範例做時效判斷時須配對測試時鐘。
