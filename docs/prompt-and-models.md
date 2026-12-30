# 提示詞、模型路由與用量

[回知識索引](../KNOWLEDGE_TRANSFER.md) · [請求次數的白話例子與測試](memory_eli5.md)

## 為何有穩定前綴與 depth 0

[ChatContextManager.build_prompt_layout](../helper_func/chat_context_manager.py) 與 [prompt_preset.py](../helper_func/prompt_preset.py) 共用版面定義。記憶索引與角色設定不變時，切換發言者或推進時間都應產出逐位元組相同的 system prompt。

- 穩定段落依序是 `main`、`before_char`、角色卡、`after_char`、記憶索引。調整模板時也看 `volatile_placeholders` 是否警告時間或使用者名稱。
- depth 0 放當下時間、發言者、自介、個人頁及必要的候補搜尋結果，合併進最新 user 訊息。部分 Gemini 相容服務會把末尾的 system 訊息挪到最前面，所以不能靠追加 system 保持順序。depth 0 和圖片 base64 都不能寫進歷史。
- session 分批裁切。例如保留 14 輪、`window_chunk=7` 時可長到 21 輪才縮回 14，逐輪平移會反覆破壞快取。回歸看 [test_memory.py](../tests/test_memory.py) 的 `test_prefix_is_stable_across_turns_and_speakers`。

## 一輪為什麼有多次請求

[LLMAPI.persona_chat_oneshot 與 llm_api_v6](../helper_func/llm_agent_API.py) 執行工具迴圈。只有請求附帶 tools 時才送供應商的 `parallel_tool_calls` 選項。彼此獨立的搜尋和筆記可以同輪發出，依賴上一次結果的操作仍需下一輪。

`remember_inline` 允許模型同時給出回覆與純記錄操作時直接結束。若任一工具拋出例外，或筆記歸屬需要澄清，則取消提前結束。即使同批已有其他筆記被接受，也要讓模型看到工具結果。見 [工具迴圈](../helper_func/llm_agent_API.py) 與 [同名案例](memory_eli5.md)。若只有工具而無回覆文字，仍需下一次請求。預設最多 2 輪工具，之後用 `tool_choice=none` 要求最終答案。關閉 `agent_tools` 時改以本輪與上一輪使用者文字檢索，將結果放入 depth 0。關閉推理曾導致模型在未搜尋前就說不記得，因此保留「說不記得之前一定要先查過」規則。

## 模型與供應商

- [設定範例](../config/config_example.toml) 的 `[llm_model] provider_llm` 選聊天供應商。模型、URL 和 `extra_body` 隸屬 `[api_token.<name>]`。在 TOML 中把 `model` 寫在 `[api_token.<name>.extra_body]` 之前，否則它會變成下一節的欄位。空 URL 必須拒絕，避免 SDK 使用預設端點。
- `/selectmodel` 暫時更換同供應商的聊天模型，重啟後回到設定值。變更設定檔中的聊天路由需要重啟，`/toml` 可比較執行中與檔案設定。
- `ChatContextManager.dream_route` 有指定 `[memory] provider_dream` 時選該供應商的 `model`，未指定才跟隨當下聊天模型。範例舊註解提到的 `model_dream` 已非路由依據。同一服務想設定另一個模型時增加另一個供應商區塊。回填參數可顯式覆寫。
- 聊天供應商缺模型時啟動失敗，做夢供應商缺模型時讓當次整理失敗。自動改走別的供應商可能意外計費。每個供應商有獨立的 `_ProviderPool`。使用量寫入 `llm_usage`，見 [UsageRepository](../persona_db/UsageRepository.py)、`/usage` 與 `[usage.daily_limits]`。

## 歷史成本實驗

這些資料記錄當時的取捨。現行路由、價格及可用配額均未在這輪查證。

- 2026-11-29 的 OpenRouter 實驗使用 DeepSeek V4.1 Flash，選 Wafer 的 `wafer/mxfp4` 端點是為了延遲與吞吐量。合成流量的前綴命中率由 21% 提升至 72–84%，主人後續回報實際流量約 70–90%。推理占輸出約一半，輸出占成本約七成。主人認為關閉推理後角色表現略降但仍可用。
- 當時用按請求計費的 Gemini 代理處理少數大型做夢與回填請求，12 月 10 日的紀錄中聊天也已改用該路線（hydrogen）。另一次免費模型壓測曾限制每模型每次工作 25 個請求、每分鐘最多 4 個。這些都是舊實驗條件。
- 減少工具往返先選並行呼叫與 inline 記錄。每輪預先搜尋會加長提示詞。每輪先問 Jev 則會增加延遲、傳入其他人的名稱，且當時的結構化介面無法產生自由文字查詢，兩案均暫緩。
