# Discord 對話、排程與 RSS

[回知識索引](../KNOWLEDGE_TRANSFER.md) · 相關設定見 [config_example.toml](../config/config_example.toml) 的 mailbox、proactive、rss。

## 從提及到回覆

1. [LLMChatCog](../cog/llm_chat.py) 的 `on_message` 只把提及送進 [Mailbox.post](../helper_func/mailbox.py)。[ChatFlowRepository](../persona_db/ChatFlowRepository.py) 按角色與頻道保存待處理訊息。Bot 啟動時 `resume` 找回未處理列。
2. `/replymode` 按角色切換。預設 reactive 等最後一則後 2 秒，第一則起最多 10 秒。passive 等 180 秒加最多 60 秒隨機延遲，累積 5 則提前送出。單批上限預設 10 則，多餘留到下批。
3. `flush` 持有該角色的鎖，經 `_deliver_mail`、`build_batch`、`_run_persona_chat` 到 [ChatContextManager.chat](../helper_func/chat_context_manager.py)。回覆中的新信不取消當前工作。`finally` 將本批標為已處理，避免失敗後無限重試。`/peek` 和主動訊息共用同一把鎖。
4. `ensure_session` 按需重建近期對話，組裝[提示詞與工具](prompt-and-models.md)，每批只[審核](webui.md)一次。成功路徑使用同一個 `msg_uid` 將互動存進 session 與 DB，再寫入通過去重的筆記。失敗和取消仍要結束 trace。後台執行 Jev 提示與[做夢](memory.md)。

一批是一輪。第一位發言者是 `user_uid`，多人時 `participant_uids` 保存成員，`user_prompt` 已標記每人的發言。用 [ChatInteraction.raw_prompt](../persona_db/DatabaseModels.py) 判斷是否需再加名字，歷史、搜尋、做夢和提示詞預覽要一致。所有發言者平分 depth 0 的頁面預算，`remember(about=...)` 指定筆記歸屬，`/goback` 回溯整批。角色共用 session，所以批次和鎖的粒度不同。

**筆記歸屬（2026-12-31，`90a5f07`）**　只有一人時也接受本人的「名稱#短碼」、`#短碼` 或裸短碼。過期或打錯的短碼不能自動改記給第一人。同名時若無法唯一辨識，工具會列出候選人，讓模型[再確認一次](memory_eli5.md)。見 [歸屬判斷](../helper_func/chat_context_manager.py) 和 [回歸測試](../tests/test_mailbox.py)。

私訊頻道可能不在快取。`LLMChatCog._channel` 先查快取再 `fetch_channel`。混合指令用 `commands.check`，純斜線指令用 `app_commands.check`，見 [discord_util.py](../helper_func/discord_util.py)。

## 主動訊息

[ProactiveRunner.tick](../helper_func/proactive.py) 預設停用。啟用後仍須角色開關、使用者同意、選中該角色且有最後頻道。先由 `settle` 更新回答狀態，再由 `blocked_by` 擋下等待中、已停、未到期、安靜時段或剛說過話的目標。

- 理由由程式找。個人頁正文提及日期預設前後 1 天，略過標籤日期和「情緒與關懷」。新聞按「興趣與娛樂」「工作與技術」做 BM25 匹配。每個理由只提供一次，沒有理由就不呼叫模型。模型可回 SKIP，不算一次嘗試。每次 tick 預設最多 2 次呼叫。
- 台灣時間 00:00–09:00 安靜，最後提及後 60 分鐘內不打擾。起始間隔 12 小時，6 小時內收到提及就縮短 2 小時，最少 2 小時。沉默則加倍，最多 72 小時。連續 3 次未理會就停，直到使用者再主動說話。信箱列保留 7 天以判定後續回應。
- 成功訊息記為 `origin='proactive'`，使用描述主動理由的合成歷史文字。SKIP 在審核前結束，Discord 發送失敗會呼叫 `goback`。

## RSS 資料生命週期

[抓取器](../helper_func/rss_feed.py) 僅讀開發者配置的來源。依 ETag 和 Last-Modified 做條件請求，限制時間、大小與最多三次轉址，每跳檢查公網地址。[FeedRepository](../persona_db/FeedRepository.py) 的 active 資料供搜尋與主動理由共用，管理頁可瀏覽過期或刪除項目。新文章不直接觸發對話，也不能當作使用者記憶。

保留期預設 14 天。清除訂閱來源文章時可能仍留空列，以 `(feed, guid)` 防止下次拉回、換 UID 再被主動推薦。無日期、人工編輯或過期的文章也需要保留辨識資料。未修改且有日期的舊文可依日期拒收，手動新增的 `webui-manual:` 項目可實際刪除。

回歸入口有 [信箱](../tests/test_mailbox.py)、[私訊頻道](../tests/test_channel_lookup.py)、[主動訊息](../tests/test_proactive.py)、[RSS](../tests/test_rss.py)。測試用毫秒級 `MailboxTiming`。假模型保留訊息清單參照，工具結果會追加，請依角色找出 user 訊息。
