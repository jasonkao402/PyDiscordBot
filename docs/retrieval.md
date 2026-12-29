# 記憶檢索與筆記去重

[回知識索引](../KNOWLEDGE_TRANSFER.md) · [資料層與做夢](memory.md)

## 查不到、重複命中或誤擋更新

[MemoryRetriever](../helper_func/long_term_memory.py) 的 `corpus` 納入現行頁條目（含共用封存頁）、pending 筆記、session 外的逐字稿及啟用的 RSS。已整合筆記有更新過的頁面可查，已拒絕筆記可能與逐字稿矛盾，兩者都不再直接列出。RSS 標成「新聞」，外部資料不應成為使用者筆記。

`search` 用 RRF（Reciprocal Rank Fusion，按各榜名次倒數合併）融合 BM25、關鍵字 grep、純正文 BM25，可另加主題排名。純正文榜讓內文相符的項目優先於只有標題相符的項目。混合查詢的人名只加權，純人名查詢可按名字命中。OpenCC 繁轉簡只用於比對與 jieba 斷詞，保留輸出原文。工具提示引導模型自行換詞重試，例如從「樂器」改查「吉他」。

## 寫入前的判斷

[ChatContextManager.already_known](../helper_func/chat_context_manager.py) 比較自介、本輪已緩存筆記、pending 筆記、發言者與共用頁條目。`/setname` 自介是每輪附帶的可編輯個人資料，曾因反覆寫進筆記擠掉其他命中結果。

1. `note_dedupe_threshold <= 0` 關閉去重。啟用本機 Jev 時，正規化後完全相同直接擋下。其餘用 `note_coverage(..., check_change_markers=False)` 計算詞彙覆蓋率，預設門檻 0.7。
2. 取達門檻的前兩個候選，逐一交給 [JevAPI.check_note_duplicate](../helper_func/jev_API.py)。一次 `system_one` 用兩個 Noul 問題分開問新資訊與狀態變化。預設同時滿足 `has_new_info < 0.30` 和 `status_change < 0.11` 才算重複。出錯、逾時時不以該次判定阻擋。
3. 未啟用 Jev 時改用詞彙覆蓋率與凍結的 `CHANGE_MARKERS`。不要擴充關鍵字表。Jev 另有一項任務是為逐字稿提供重要性提示，不能用它作為硬性記憶門檻。「下週三期中考」曾只得 0.22，「芒果過敏」只得 0.37。

啟用 [dedupe_log](../persona_db/DedupeLogRepository.py) 後，在判定完成時記錄候選、分數、當時門檻和決策。階段含 exact、jev、jev_error、lexical，below 代表最接近門檻但未送 Jev 的候選。記錄失敗不改決策。被擋下的筆記不會出現在頁面，歷史又跨過整頁改寫與增量整理兩種模式，無法僅靠重播舊逐字稿還原誤擋。

## 2026-12 的測量基線

以下為舊實驗，未在本輪呼叫模型。早期 5 組共 25 案，真重複的兩軸得分分別 ≤ 0.29 與 ≤ 0.08，否定或計畫完成的狀態變化 ≥ 0.12。本機 Jev 端到端 9/9，判定中位約 270 ms。單用向量餘弦會把計畫和已完成混在一起（搬家案例約 0.90），Jev Choice 也偏向重複（11–13/20）。

12 月 6 日擴為 111 對，含 [69 對手寫樣本](../scripts/data/dedupe_cases.jsonl) 與 6 個種子生成的 42 對。後者抽查有 2–3 對標籤存疑。當時 `jev-latest` 重複三次的標準差為零。

| 覆蓋率下限 | 新資訊上限 | 狀態改變上限 | 擋下重複 / 36 | 誤擋應保留 / 75 |
|---|---|---|---|---|
| 0.7 | 0.30 | 0.11 | 15 | 2 |
| 0.9 | 0.30 | 0.11 | 9 | 0 |
| 0.9 | 0.40 | 0.11 | 13 | 0 |

- 兩次誤擋是「鋼琴 C 和弦」改為「吉他 F 和弦」（覆蓋 0.80，兩軸 0.06 / 0.07），以及補充漢堡口味（覆蓋 0.81，新資訊 0.065）。分數與真重複重疊。只用 Jev 會誤擋 14/75，第一階段對新詞尤其重要。覆蓋率降至 0.4 時，在零誤擋下最多攔住 9 對。
- 0/75 的 Wilson 95% 上界仍約 4.9%。0.9、0.40 的舊掃描餘裕為 0.66，分組留出時狀態門檻在 0.06 與 0.05–0.16 間不穩。漏掉重複還能靠做夢合併，誤擋卻會丟失事實，故未依小樣本改預設。

## 下次評估

[eval_dedupe.py](../scripts/eval_dedupe.py) 共用 `jev_says_duplicate`，可比較兩階段與單用 Jev、各類誤差、門檻掃描、抖動及分組留出。舊提案為先人工標約 50 對，再累積至少 100 對應保留資料（零誤擋的 95% 上界約 3.7%）。真實資料標註與模型裁決仍待主人安排，沒有授權代理讀取正式資料或傳送內容。

[build_dedupe_set.py](../scripts/build_dedupe_set.py) 有模型成本，`--usage-db` 預設可能指向正式庫。授權的合成實驗也要顯式指定暫存庫。在容器中使用本機 Jev 時，評估腳本可指定 `--jev-url http://host.docker.internal:8017 --jev-model jev-latest`。檢查 [test_eval_dedupe.py](../tests/test_eval_dedupe.py) 與 [test_memory.py](../tests/test_memory.py)。
