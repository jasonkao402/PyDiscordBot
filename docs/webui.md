# 正式 WebUI 與訊息審核

[回知識索引](../KNOWLEDGE_TRANSFER.md) · 前端與端點安全規則以 [AGENTS.md](../AGENTS.md) 為準。

## 兩個現行入口（另附已退役紀錄）

| 入口 | 用途 |
|---|---|
| [run_webui.py](../run_webui.py) 預設 8070 | 獨立儀表板。可單獨查看和編輯資料。 |
| [webui_dev.py](../scripts/webui_dev.py) 預設 8071 | 用合成資料、假模型和真實聊天路徑預覽儀表板。從[隔離環境](verification.md)啟動。 |
| [QA 測試台](qa-retirement.md)（預設 8090，已退役） | 舊情境快轉及驗收控制台，已於 T013 移除；保留連結供查閱歷史紀錄。上面兩項保留。 |

[setup_bot.py](../setup_bot.py) 只跑 Discord。Bot 與儀表板透過 SQLite WAL 共用資料，Bot 主動用 localhost HTTP 傳送待審訊息、trace 和狀態，不嵌入 Uvicorn。獨立程序透過 [MemoryStore](../webui/store.py) 操作資料，啟動匯入不能依賴 Bot 模組或設定檔。需要 Discord 的 helper 放在 [discord_util.py](../helper_func/discord_util.py)，避免讓共用的 utilFunc 引入 Discord。

## 送出還是拒絕

審核是主人開著監看頁時使用的功能。判斷故障要分清是否已送入審核。由 [RemotePendingMessageManager](../helper_func/webui_bridge.py) 呼叫 [POST /internal/moderate](../webui/internal.py)，共用 [moderation.pending_manager](../helper_func/moderation.py) 時保持單一匯入路徑，以免出現第二份程序全域物件。

| 狀況 | 行為 |
|---|---|
| 建連失敗或逾時 | 立即放行，不等審核視窗。建連逾時預設 250 ms。 |
| WebUI 在線，沒有 /ws 分頁 | 立即回覆 send。 |
| 至少一個分頁在線 | 進入佇列，可送出、暫停、編輯或拒絕。視窗預設 6 秒，可用 `--window` 或設定覆寫。 |
| 已交付審核後連線中斷 | 預設 REJECTED，避免 HELD 回覆意外送出。HOLD 可無限等待，讀取逾時停用。 |

[WebUIBridge](../helper_func/webui_bridge.py) 另以背景工作推送到 `/internal/trace` 與 `/internal/bot_status`。trace 在 WebUI 記憶體，關閉期間的回合不會補進來。儀表板仍以本機使用為假設，若要對外開放需另做登入與 HOLD 逾時設計。

## 依畫面查程式

- **回合與健康列**　[traces.py](../webui/traces.py) 顯示請求、工具結果及提示詞前綴差異。[health.py](../webui/health.py) 顯示計費與用量。長模型名稱應在固定寬度內捲動，不能擠走成本。靜態資產每次重載重新驗證。
- **記憶與角色**　[memory.py](../webui/memory.py) 提供頁面版本差異、還原、超長提醒、筆記管理、搜尋探針、逐字稿清理與角色草稿提示詞預覽。手動修改傳 `expected_version`，衝突回 409，成功時保存先前版本。預覽不寫入。編輯角色後若 Bot 還在跑，用 `/clearcache` 更新程序內的 persona cache。
- **RSS**　[feeds.py](../webui/feeds.py) 支援新增、編輯、過期、還原及刪除。頁面顯示字串型 `detail`。搜尋用角色記憶查詢，詳見[資料保留原因](conversation.md)。
- **里程碑**　[milestones.py](../webui/milestones.py) 以唯讀連線查內部資料，每次在同一讀交易內取列表與總數，檔案不存在時不建立。搜尋預覽只排里程碑，與角色記憶搜尋及[公開快照](milestones.md)分開。

回歸見 [test_webui.py](../tests/test_webui.py) 的 `TestRunsWithoutBotModules`、`TestNoHtmlParsingInFrontend`、`test_nothing_writes_to_the_database`，以及 [test_webui_pages.py](../tests/test_webui_pages.py)。終端對話工具 [headless_runner.py](../scripts/headless_runner.py) 依賴模型設定和 DB 路徑，不能當作無成本假模型預覽。
