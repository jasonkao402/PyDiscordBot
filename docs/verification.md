# 協作與離線驗證

[回知識索引](../KNOWLEDGE_TRANSFER.md) · 先讀 [AGENTS.md](../AGENTS.md) 的權限、安全與環境規則。

## 交接與驗收

- 接手既有卡先讀 `task-handoff`，查 `roundtable report Txxx` 和任務目錄的 `events.jsonl`，再核對目前分支、提交與工作目錄。任務卡欄位可能落後。即使在 worktree 開發，卡片仍放主目錄的 `ai/`。歷史封存資料依使用者授權查閱。
- A 確認範圍後開始實作，測試、文件及功能分支提交完成後交接。B 先讀任務與差異，再核對交接說法，實跑反例，寫清楚目的、操作、觀察點、合格標準與限制。封存審查和主人接受是不同事件。
- 主人決定成本、實際 Discord 驗收、合併與推送。代理用合成資料與小型實驗驗證假設。每個提交應能獨立執行，合併後重新確認所在分支。舊實驗費用、配額或服務名稱不代表新授權。

## 避免啟動時讀到真實設定

[tests/fake_config.py](../tests/fake_config.py) 匯入 [config_loader.py](../config_loader.py) 時，模組結尾就會呼叫 `load_toml()`。即使測試一開始呼叫 `fake_config.install()`，若工作目錄有正式設定，讀取已經發生。新測試仍須在匯入模型或 Bot 模組前安裝假設定。

從專案根目錄建立本機暫存副本。以下檢查已提交的 HEAD，沿用原虛擬環境。若要驗證未提交的變更，需在執行前把**本次變更**同步到副本並核對差異，避免漏掉新增或刪除的檔案。不要複製本機設定、真實資料庫或整個工作目錄。

```bash
(
  set -eu
  python_bin="$PWD/.venv/bin/python"
  scratch=$(mktemp -d)
  git clone --quiet --no-hardlinks . "$scratch/repo"
  cd "$scratch/repo"
  git rev-parse --short HEAD
  test ! -e config/config.toml
  test -z "$(find . -type f \( -name '*.db*' -o -name '*.sqlite*' \) -print -quit)"
  "$python_bin" -m unittest discover -s tests -t .
)
```

副本保留在暫存區，以確保沒有真實設定與資料庫干擾。工作區內設定與 DB 預設路徑相對於目前目錄，從副本根目錄以 `python -m scripts.<name>` 執行專案腳本。僅限合成資料的工具也須先查匯入順序。

## 控制診斷輸出

日常指令見 [AGENTS.md 的驗證段落](../AGENTS.md#verification--environment)。先用 `--statistics` 看全庫摘要，再用 `--output-format concise` 縮到本次檔案或規則。比較基準與改動時可把 Ruff JSON 按相對路徑、規則、訊息及次數比對，避免行號位移或總數碰巧相同造成誤判。

T012 在 Ruff 0.17.6 的對照是 `7ea3a39` 到 `42576dc`。PT009、PT027 是 pytest 對 unittest 斷言風格的建議，只在測試目錄排除。[ruff.toml](../ruff.toml) 用規則全名避免 preview 模式的 RUF201。ANN001、ANN202 和 F401 透過補型別及移除未用匯入處理。五項共減少 1,225 筆，另 105 筆逐項一致。這是歷史量測，今後以當前分支為準。T013 完成 QA 測試台退役後，離線測試為 357 項（含 [test_chat_cog_integration.py](../tests/test_chat_cog_integration.py) 的 9 項整合測試，已併入 T014），全庫 Ruff 診斷由 105（T014 後 100）降至 69 筆。

- T012 第二輪通過，主人已接受（2026-12-30 查 `roundtable report T012`）。實作端的代理身分紀錄不完整，工具無法確認審查獨立性。後續用 `roundtable start` 分別記錄實作者與審查者。三筆實作已由 `36ed4ec` 合入，驗證指引由 `6e90b7c` 合入。
- 註記存在不保證能解析。對框架會讀的回呼和裝飾器，測 `typing.get_type_hints()` 及泛型限制。另比對查詢查無資料時的回傳型別與下游容器。只在 `TYPE_CHECKING` 匯入的測試型別可能需提供 `localns`。
- 全庫 Ruff 有既有診斷時退出碼仍為 1。測試、目標規則、全庫基線分開回報，無須貼整份診斷。

## 設定與環境

- 新增設定時同步更新 [config_example.toml](../config/config_example.toml)。用 [check_config.py](../scripts/check_config.py) 核對鍵路徑與型別，避免輸出設定值。缺鍵或型別不符會回傳 1。選用項目與嚴格模式的差異見腳本開頭。
- 本機 Jev 使用基底 URL，SDK 會附加 `/v1/systemone`。使用非空的本機測試用 api_key 並設 `compression=False`。舊環境的 Python 3.14 曾因 SDK 自動送出 zstd 而收到 HTTP 415。


- 主機用 unittest、Ruff。容器的虛擬環境以 Docker volume 隔離，避免 WSL 的 uv Python 路徑在容器中失效。第三方相容問題在專案處理，例如 [jieba 匯入](../helper_func/long_term_memory.py) 的警告範圍。
- 瀏覽器檢查只在 Dev Container 內跑 [page_shots.py](../scripts/page_shots.py)。檢查 1280、768、420、320 px，退出 1 代表發現問題，2 代表無法執行。過去 320 px 健康列曾溢出 9 px，需重新量測。更新 Playwright 時同步 [.devcontainer/Dockerfile](../.devcontainer/Dockerfile)、[pyproject.toml](../pyproject.toml)、[uv.lock](../uv.lock) 並重建容器，見 [test_page_shots.py](../tests/test_page_shots.py)。
- 主機 zsh 預設不拆分變數、未匹配的 glob 會報錯，優先用引號和明確路徑。腳本產物放 gitignored 的 `output/`。停止開發服務時核對自己的 PID，避免以整段命令比對而誤傷其他程序。
