# QA 測試台退役交接

[回知識索引](../KNOWLEDGE_TRANSFER.md) · 2026-12-30 決策（基準 `6e90b7c`） · 2026-12-31 完成退役（T013：`1cbd3e6`、`e1cd1b9`）

**已於 T013 完成退役。** 原先為 QA 測試台修補 13 筆 Ruff 警告的 P1 計畫已停止。這次移除前做過唯讀健檢及隔離排除實驗；未封存的本機任務目錄當時未見 `qa.json`，這不代表從未有人使用測試台。T013 採兩步提交：先以 `1cbd3e6` 移植 9 項 `LLMChatCog` 離線整合測試至 [tests/test_chat_cog_integration.py](../tests/test_chat_cog_integration.py)，再以 `e1cd1b9` 移除 `scripts/qa/`（17 檔、3,346 行）與 `tests/test_qa.py`（899 行），共 18 檔、4,245 行。完整 Git 歷史保留，如需回溯舊程式可查閱 `1cbd3e6` 或 `6e90b7c`（不建議回退分支，以免撤掉後來的里程碑、快照和驗證指引）。

## 為何退役

測試台原本讓主人快速扮演多名使用者、快轉時間、切換情境、記錄驗收。現在 Roundtable 由 B 獨立審查、提供驗收步驟，主人做最後判斷。測試台另行維護模型、時鐘、事件迴圈、儀表板同步和任務卡狀態，還需要獨立驗證這些機制會不會誤報。維護成本超過目前的手動驗收需求。

仍有價值的是透過真實 `LLMChatCog.on_message` 驗證多人的跨模組行為。Roundtable 能交接驗收方法，無法替代這些行為測試。退役依據是實測與使用需求，沒有證據可把缺陷歸因於模型刻意植入。

| 邊界 | 處理 |
|---|---|
| `scripts/qa/`（8090，已移除）及 `tests/test_qa.py`（已移除） | 已於 `e1cd1b9` 移除情境控制台、判定寫回、假時鐘、假模型與儀表板子程序等專用設施。跨模組行為改由 [tests/test_chat_cog_integration.py](../tests/test_chat_cog_integration.py) 承接。 |
| [run_webui.py](../run_webui.py)、[webui/](../webui/)（8070） | 保留正式儀表板、審核、記憶編輯及唯讀查詢。 |
| [webui_dev](../scripts/webui_dev.py)（8071）、[headless_runner](../scripts/headless_runner.py)、[page_shots](../scripts/page_shots.py)、[seed_test_persona](../scripts/seed_test_persona.py) | 保留。各工具的資料、成本與執行環境見[驗證指引](verification.md)。 |
| 任務卡、審查、既有驗收資料 | 保留。以 Roundtable 報告和事件為準，不從勾選框推斷已接受。 |

## 可重現的問題

以下為退役前在 `42576dc` 的獨立 Git 副本用假設定、合成資料與記憶體內替身驗證的歷史紀錄（對應檔案已於 `e1cd1b9` 移除，下方改以歷史路徑標示）。當時原有 376 項通過，四個額外反例都抓到問題。反例未納入主測試套件。

| 歷史位置 | 操作與觀察 |
|---|---|
| `scripts/qa/world.py` 的 `_wrap_state_hooks`、`settle` | 依序啟動 20 個會丟出不同錯誤的背景工作，等每個工作結束後釋放參照。記錄器收到 20 次，狀態 API 只列 1 筆。保留工作物件作對照時列出 20 筆。去重集合長期保存 `id(task)`，物件釋放後 ID 可能重用。比例依配置器而異。 |
| `scripts/qa/cards.py` 的 `record`、`clear` | 先通過合成任務卡，再讓第二次寫入任務卡時拋出 PermissionError。結果檔已寫成失敗或已清空，任務卡仍勾選。清除重試時已找不到紀錄，勾選留存。兩次各自原子替換仍可能分歧。 |
| `scripts/qa/world.py` 的 `WorldThread.advance` | 模擬儀表板曾啟動但已中斷。快轉一分鐘得到 HTTP 502，時鐘已前進 60 秒。重試累計 120 秒。全域失敗列表有同步錯誤，`last_advance.errors` 仍空白。 |
| `tests/test_qa.py` 的 `TestDashboard` | 在儀表板中斷測試讓 `switch` 和 `sync_clock` 分別引發 TypeError、AttributeError。兩個 `assertRaises(Exception)` 仍通過，無法區分預期的 DashboardError。 |

另有一項退役前**未實測**的前端風險：`scripts/qa/static/qa.js` 的 `drafts()` 只按條件文字保存備註，切換同文條件的任務可能帶入舊草稿。未在瀏覽器驗證。

## 退役結果與驗證

1. **已移植的整合測試（`1cbd3e6`）**　新增 [tests/test_chat_cog_integration.py](../tests/test_chat_cog_integration.py)（245 行、9 項離線測試），直接透過真實 `LLMChatCog.on_message`、信箱與排程迴圈驗證：
   - 同批同名發言者的記憶頁區塊與 `remember(about=...)` 筆記歸屬依 UID 分離（含 T014 的 8 碼去識別短碼 `小明#<hex8>`）。
   - 僅給同名 `about="小明"` 時拒絕寫入第一位發言者，並於工具結果回傳帶短碼的候選清單。
   - 同一角色跨兩個頻道的批次回合互不混入。
   - 被動信箱前 4 則維持排隊不呼叫模型，第 5 則提前合併回覆並清空待處理信件。
   - `idle_dream_loop()` 以 `ops` 模式將 3 則待處理筆記分別寫入各自記憶頁且保留原有內容。
   - 做夢回傳無法解析內容時，維持 `pending` 筆記與既有記憶頁不變。
   - `proactive_loop()` 依日期線索發送到最後互動頻道並追蹤 `ORIGIN_PROACTIVE` 回合與待回應狀態。
   - 主動訊息發送失敗（`PermissionError`）時，回滾該回合、session 記憶與待回應狀態。
   - `rss_loop()` 在第一個來源失敗時記錄 `last_error`，仍繼續抓取並儲存下一個來源。
2. **未移植的專用設施（`e1cd1b9`）**　控制台與模擬器專屬程式碼（`scenario.py`、`clock.py`、`world.py`、`net.py`、`models.py`、`dashboard.py`、`dashboard_proc.py`、`cards.py`、`static/` 等）均隨 `scripts/qa/` 與 `tests/test_qa.py` 一併移除，未搬入測試套件。
3. **退役後實測狀態（併入 T014 `241ddfe` 後的 `e1cd1b9`）**　離線全套測試 **357/357** 通過（348 項保留 + 9 項新整合測試）；全庫 Ruff 診斷由 **105**（T012 基線；併入 T014 後為 **100**）降至 **69** 筆（隨 QA 測試台減少 31 筆）。正式 WebUI 與各離線工具皆維持獨立可用；已同步更新 [README](../README.md)、[根目錄索引](../KNOWLEDGE_TRANSFER.md)、[WebUI 與審核](webui.md)、[決策與待辦](decisions.md) 與 [驗證指引](verification.md)。

**歷史排除實驗（退役前）**　在 `6e90b7c`，版本控制內的 QA 程式為 3,346 行，專屬測試為 899 行、40 項。庫內其餘 Python 程式未找到直接引用。暫存副本排除這兩個路徑並初始化 Git 後，當時剩餘 **336/336** 通過（後續因併入 T014 新增測試與移植 9 項整合測試，退役後總數為 **357**）。
