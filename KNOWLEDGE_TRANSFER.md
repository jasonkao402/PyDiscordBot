# PyDiscordBot 知識索引

先讀 [AGENTS.md](AGENTS.md) 的安全邊界與驗證規則。依任務選讀下表的一份文件，再開該頁列出的實作與測試。安裝、操作和指令見 [README](README.md)。

**交接重點（2026-12-31）**　同名者的筆記要記給誰？先看[請求次數範例](docs/memory_eli5.md)。歸屬不明時，即使模型已回「記住了」，仍會再請模型確認。T014 短碼已併入，T013 已移除 QA 測試台，正式 WebUI 與離線工具保留。

| 要處理的問題 | 先讀 |
|---|---|
| 接手任務、隔離測試、Ruff 輸出、Dev Container | [協作與驗證](docs/verification.md) |
| Discord 收件、多人合併、主動訊息、RSS、私訊 | [對話與排程](docs/conversation.md) · [發言者短碼實驗](docs/speaker-id-experiment.md) |
| 模型路由、提示詞快取、工具輪次、用量 | [提示詞與模型](docs/prompt-and-models.md) · [請求次數範例](docs/memory_eli5.md) |
| 記憶儲存、做夢、共用頁、回溯與清除 | [記憶與整理](docs/memory.md) |
| 搜尋品質、重複筆記、Jev 門檻和實驗數據 | [檢索與去重](docs/retrieval.md) |
| 獨立儀表板、審核、編輯鎖、開發預覽 | [WebUI 與審核](docs/webui.md) |
| 里程碑收件、看板、公告、公開給 MCP 的快照 | [里程碑契約](docs/milestones.md) |
| QA 退役紀錄、歷史反例與承接測試 | [QA 退役紀錄](docs/qa-retirement.md) |
| 先前取捨、歷史基線、尚未決定的工作 | [決策與待辦](docs/decisions.md) |

更新時把規則留在 AGENTS.md，設計理由、測量條件與待驗事項寫回對應主題。新增主題或變更交接方向時再更新此索引。
