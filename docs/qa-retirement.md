# QA 測試台退役交接

[回知識索引](../KNOWLEDGE_TRANSFER.md) · 2026-12-30 · 基準 `6e90b7c`

**方向已定，尚未執行移除。** 停止原先為 QA 測試台修補 13 筆 Ruff 警告的 P1 計畫。這次只做過唯讀健檢及隔離排除實驗。未封存的本機任務目錄當時未見 `qa.json`，這不代表從未有人使用測試台。後續移除需在功能分支提交可審查的差異，保留 Git 歷史。回到早期提交也會撤掉後來的里程碑、快照和驗證指引。

## 為何退役

測試台原本讓主人快速扮演多名使用者、快轉時間、切換情境、記錄驗收。現在 Roundtable 由 B 獨立審查、提供驗收步驟，主人做最後判斷。測試台另行維護模型、時鐘、事件迴圈、儀表板同步和任務卡狀態，還需要獨立驗證這些機制會不會誤報。維護成本超過目前的手動驗收需求。

仍有價值的是透過真實 `LLMChatCog.on_message` 驗證多人的跨模組行為。Roundtable 能交接驗收方法，無法替代這些行為測試。退役依據是實測與使用需求，沒有證據可把缺陷歸因於模型刻意植入。

| 邊界 | 處理 |
|---|---|
| [scripts/qa/](../scripts/qa/)（8090）及 [test_qa.py](../tests/test_qa.py) | 預定移除情境控制台、判定寫回、假時鐘、假模型與儀表板子程序等專用設施。先挑選需保留的回歸案例。 |
| [run_webui.py](../run_webui.py)、[webui/](../webui/)（8070） | 保留正式儀表板、審核、記憶編輯及唯讀查詢。 |
| [webui_dev](../scripts/webui_dev.py)（8071）、[headless_runner](../scripts/headless_runner.py)、[page_shots](../scripts/page_shots.py)、[seed_test_persona](../scripts/seed_test_persona.py) | 保留。各工具的資料、成本與執行環境見[驗證指引](verification.md)。 |
| 任務卡、審查、既有驗收資料 | 保留。以 Roundtable 報告和事件為準，不從勾選框推斷已接受。 |

## 可重現的問題

以下在 `42576dc` 的獨立 Git 副本用假設定、合成資料與記憶體內替身驗證。原有 376 項通過，四個額外反例都抓到問題。反例未納入主測試套件，重現時不要操作正式卡片。

| 位置 | 操作與觀察 |
|---|---|
| [world.py](../scripts/qa/world.py) 的 `_wrap_state_hooks`、`settle` | 依序啟動 20 個會丟出不同錯誤的背景工作，等每個工作結束後釋放參照。記錄器收到 20 次，狀態 API 只列 1 筆。保留工作物件作對照時列出 20 筆。去重集合長期保存 `id(task)`，物件釋放後 ID 可能重用。比例依配置器而異。 |
| [cards.py](../scripts/qa/cards.py) 的 `record`、`clear` | 先通過合成任務卡，再讓第二次寫入任務卡時拋出 PermissionError。結果檔已寫成失敗或已清空，任務卡仍勾選。清除重試時已找不到紀錄，勾選留存。兩次各自原子替換仍可能分歧。 |
| [world.py](../scripts/qa/world.py) 的 `WorldThread.advance` | 模擬儀表板曾啟動但已中斷。快轉一分鐘得到 HTTP 502，時鐘已前進 60 秒。重試累計 120 秒。全域失敗列表有同步錯誤，`last_advance.errors` 仍空白。 |
| [test_qa.py](../tests/test_qa.py) 的 `TestDashboard` | 在儀表板中斷測試讓 `switch` 和 `sync_clock` 分別引發 TypeError、AttributeError。兩個 `assertRaises(Exception)` 仍通過，無法區分預期的 DashboardError。 |

另有一項**未實測**的前端風險。[qa.js](../scripts/qa/static/qa.js) 的 `drafts()` 只按條件文字保存備註，切換同文條件的任務可能帶入舊草稿。沒有在瀏覽器驗證。

## 下一位實作者從這裡開始

1. 盤點 `TestWorld` 的跨模組案例，逐一對照既有測試。優先看跨頻道分批、同名不同 ID、被動信箱第五則提前回覆、主動訊息時機、兩種做夢模式與 RSS。對照 [mailbox](../tests/test_mailbox.py)、[proactive](../tests/test_proactive.py)、[memory](../tests/test_memory.py)、[rss](../tests/test_rss.py)。只移植缺少的行為，驗證刻意破壞預期時測試確實失敗。
2. 分清產品行為與控制台專用案例。舊情境由 `scenario.py` 載入，`clock.py` 和 `world.py` 模擬時間與 Discord 迴圈，`net.py` 提供假 HTTP 和 DNS，`models.py` 預設假模型、另有會消耗額度的選項。`dashboard.py` 和 `dashboard_proc.py` 同步子程序。避免把整套模擬器搬進新測試。
3. 再查相依關係，移除時同步更新 [README](../README.md) 與[根目錄索引](../KNOWLEDGE_TRANSFER.md)，確認正式 WebUI、離線工具與保留案例可獨立執行。此頁若保留為歷史紀錄，將已移除的路徑改標成歷史路徑。

**排除實驗**　在 `6e90b7c`，版本控制內的 QA 程式約 3,346 行，專屬測試 899 行、40 項。庫內其餘 Python 程式未找到直接引用。暫存副本排除這兩個路徑並初始化 Git 後，剩餘 **336/336** 通過。這只證明其餘測試能獨立跑，沒有證明被排除的 40 項全可丟棄。移植後的總數可能改變。
