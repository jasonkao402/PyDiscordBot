# 記憶、做夢與資料一致性

[回知識索引](../KNOWLEDGE_TRANSFER.md) · [檢索與去重](retrieval.md) · [對話批次](conversation.md)

## 先判斷資料在哪一層

| 資料 | 用途與寫入邊界 |
|---|---|
| `chat_interactions` | 逐輪原文、Jev 提示、參與者及整理進度。原文優先於筆記。 |
| `memory_notes` | `remember` 暫存候選，成功回合才寫入。整理時每筆都要有裁決與原因。只有 pending 進入搜尋。 |
| `memory_pages` | 目前生效的個人、共用及封存頁。標題供記憶索引，發言者內文供 depth 0。 |
| `memory_page_history` | 更新時保存先前版本，僅供版本差異與還原。搜尋與做夢讀現行頁。 |

寫入入口為 [PersonaDatabase](../persona_db/PersonaDatabase.py)、[MemoryPageRepository](../persona_db/MemoryPageRepository.py) 和 [MemoryNoteRepository](../persona_db/MemoryNoteRepository.py)。[DDL](../persona_db/DDL.txt) 可輔助閱讀，建表與遷移以程式為準。啟動用 `_ensure_column` 冪等補欄，一次性遷移由 `PRAGMA user_version` 追蹤。v1 把舊 `/memo` 摘要轉成筆記，將舊逐字稿標為已整理。

## 整理流程與失敗條件

[ChatContextManager](../helper_func/chat_context_manager.py) 在未整理輪數抵達 `summary_memory_range`、閒置達 `dream_idle_minutes` 或收到 `/memo` 時觸發整理，使用角色鎖與失敗退避。`dream()` 與 `backfill_batch()` 共用 `_consolidate`，提示詞與解析在 [dreaming.py](../helper_func/dreaming.py)。

- 整理者不帶角色卡。只採使用者陳述或確認的事實，避免把扮演台詞當成真人資料。新狀態覆蓋舊狀態，可保留變更脈絡。專有詞保持原文以便檢索。日期、來源和確認狀態標籤供模型決定語氣，舊筆記缺佐證時標未確認。
- 個人頁首行是 `# 名字：摘要`，固定順序為「基本與近況」「互動與約定」「工作與技術」「興趣與娛樂」「情緒與關懷」。固定段落避免標題碎片化，也讓約定在 `inject_user_chars` 截斷時優先保留。
- 預設 `ops` 把頁面標成 `[title]` 與編號條目，只允許 `set_title`、`replace`、`delete`、`add`。按原行範圍套用，未修改部分保留原始位元組。錯誤或重複引用條目、未知人物代號會拒絕整批。刪除後組裝時須跳過標記為 None 的行（修正 `bc0780d`）。
- `rewrite` 用於完整重整。只有完整展示的頁面能被改寫，截斷要沿換行邊界。個人頁 `page_chars` 是目標與超長提醒，沒有依字數自動刪除舊事實。整頁壓縮的操作入口仍屬待辦。
- 輸出不可用時不寫入。`commit_dream` 核對頁面版本，防止回填或整理覆蓋同時進行的人工修改。[舊資料回填](../scripts/backfill_memory_pages.py) 按時間處理 `is_memorized=1 AND consolidated_at IS NULL`，可續跑並計算用量。歷史上的真實回填已由主人執行。

## 共用頁的可見範圍

[格式與上限](../helper_func/memory_page_format.py) 由 Bot 和 [WebUI store](../webui/store.py) 共用。索引先列「我認識的人」及模型撰寫的頁名摘要，再放規則、新到舊的近期事件。舊版從共用頁開頭擷取，會讓新事件一直進不了提示詞。

- 「群組規則與默契」由做夢管理，提示詞建議約 12 條，程式不直接剪掉規則。重複的事件可提升為默契。
- 「近期事件」以隱藏標記 `〔u:1001,1002〕` 表示歸屬，暱稱改變仍可追蹤。`cap_shared_events` 預設每人保留最新 5 條。多人事件只要仍在任一人的額度內就保留。溢出移到 `shared:archive`，它是可檢索、可編輯的現行頁，排除於索引和做夢輸入。
- 顯示文字先經 `strip_markers`。做夢時 `Aliases` 把 ID 換成該批次的 P1、P2 等代號，寫回前解析回 UID，未知代號拒絕整批。新增事件沒寫 `who` 時用本批發言者。代號不跨批保存。舊共用頁曾由主人用[遷移工具](../scripts/migrate_shared_page.py)處理，預設預演，套用時重用分類結果。

## 回溯與清除

- 角色共享短期記憶，避免閒置後自動遺忘。`/goback` 和 `/bonk` 限角色擁有者或管理員。回溯或刪除逐字稿用 `revert_chat_interaction`，在同一交易內清除整輪 pending 筆記。已整理進頁面的內容需另行檢查。
- `bonk_preview` 先列影響人數、未整理回合和待整理筆記。軟清除只重設 session 視窗，資料留待做夢。硬清除由 `bonk_persona` 原子刪除未整理回合和 pending 筆記，保留已整理歷史及頁面。沒有待丟棄資料時直接軟清除。
- `/forgetme` 清除該角色下的個人頁、筆記和主動訊息狀態，保留原始逐字稿。共用頁 UID 標記如何處理仍待決策。

回歸測試見 [test_memory.py](../tests/test_memory.py)、[test_db.py](../tests/test_db.py) 及 [test_webui.py](../tests/test_webui.py)。舊壓測數據見[決策紀錄](decisions.md)。
