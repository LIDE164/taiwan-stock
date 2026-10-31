# 本機主排程與 GitHub 備援

使用現有 Windows 工作排程器，不新增付費主機或排程服務。GitHub 原排程保留作為電腦關機、斷網時的備援；但 GitHub 可能延遲，因此無法保證電腦關機時仍準時收到盤中通知。既有 Firebase 等服務用量與電腦電費仍依原來方式計算。

## 前提與安全限制

- 電腦在工作日相關時段開機、連網，Windows 時區為 `Taipei Standard Time`。
- 使用目前使用者、一般權限、**保持登入**。鎖定畫面不等於登出；此方案不儲存 Windows 密碼，不提供登出後執行。電腦關機、睡眠或離線時不會工作；腳本不改全機電源設定，也不自動喚醒。使用預設電池限制，筆電請接電源。
- 已安裝專案所需 Python 3.14 與依賴，現有 `.streamlit/secrets.toml` 已具備 Firebase、Telegram 設定。金鑰不放入任務參數、不提交、不顯示。
- 若 Telegram 設定只在目前終端機環境中，先以 `python local_credentials.py --store-from-environment` 存入目前 Windows 使用者的認證管理員；只讀狀態檢查可用 `python local_credentials.py`。設定依專案路徑隔離，不另存明文檔案、不傳給新服務。排程從認證管理員取用並僅在子程序環境中使用；換使用者或搬移專案後需重新設定。
- 任務直接使用安裝時解析出的 **Python 完整路徑**，工作目錄固定為本專案。不依賴工作排程器的 PATH，也不自動 `git pull`。修改或搬移程式／Python 後，應重新預覽及安裝。
- 本機和 GitHub 共用原 Firestore 掃描／投遞鎖與收件紀錄。不要以強制重掃或強制重送取代正常備援；送達不明須先核對，不能盲目再發。

## 先預覽，再註冊

在專案根目錄執行。預覽及安裝都先執行 `local_schedule.py --check`，只讀檢查環境與設定；不會掃描、寫入雲端或發 Telegram。

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\install_local_schedule.ps1
```

若需要指定 Python，加入 `-PythonPath 'C:\完整路徑\python.exe'`，亦可指定已安裝的 `py` 啟動器；安裝時會解析成真正的 Python 執行檔。不要把金鑰加入此命令。

確認預覽路徑、使用者及時段無誤後：

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\install_local_schedule.ps1 -Install
```

`RemoteSigned` 僅套用本次 PowerShell 程序，不修改系統永久執行原則；組織的群組原則仍有效。若被組織規則阻擋，停止並請管理者確認，不停用防護。

安裝只註冊，不立即啟動任務；預設不安裝。以下兩個名稱若已存在，只有「同一專案路徑＋同一使用者」的既有受管任務可更新，其他任務會被拒絕覆寫。兩個名稱均先檢查再註冊；若 Windows 在第二個註冊時失敗，修正原因後重跑即可安全更新已註冊的第一個。

| 任務 | 台北時間，週一至週五 | 上限 |
| --- | --- | --- |
| `TaiwanStock-DailyScan` | 08:05、15:17、16:17、22:17 | 40 分鐘 |
| `TaiwanStock-PredictionPrices` | 09:05／09:20／09:35；10–13 時各 :05／:20；13:35／13:50／14:05／14:20 | 10 分鐘 |

同一任務正在執行時忽略新觸發，不排隊堆積。休市日由專案的已驗證日曆略過；備援成功後不再重複發同一時段。缺少或延遲的公開行情會如實標示，不冒充即時／收盤價格。

行情通知使用 12 分鐘的共用寄送鎖（其他研究通知仍為 30 分鐘），讓未開始傳送就逾時的工作能由下一個 15 分鐘備援接手。若已記錄傳送意圖但無法確認收件，鎖到期也不會自動重送，須先核對實際收件。

GitHub 的手動補跑預設也不強制重掃。只有明確選取 `force_rescan` 才重算已完成日期；正常備援請維持 `false`，不要用它處理寄送狀態不明。

08:05 是有截止時間的盤前補掃：前晚電腦未開但早上已可用時，只補上一個已驗證、已完成的交易日；已完成且寄送齊全則唯讀略過。電腦須在 **08:05 前開機、登入並連網**，不另設開機即補跑。沿用 <08:30 才可開始、09:00 前才能寫入的限制，以及原始生成時間與延遲標籤；Python／啟動器內部上限讓這次工作最晚約 08:43 結束，不把隔日盤中資料補成昨晚榜單。

## 執行方式與檢查

任務以隱藏 PowerShell 啟動器呼叫：

```text
<absolute-python.exe> -X utf8 local_schedule.py --job scan --run
<absolute-python.exe> -X utf8 local_schedule.py --job prices --run
```

任務不使用 `FORCE_SCAN` 或 `--resend-telegram`。Python runner 的內部截止、PowerShell 的 38／8 分鐘子程序樹截止，以及 Windows 任務的 40／10 分鐘上限分層保護，不留背景 Python 繼續跑過 Firestore 掃描鎖的有效期限。PowerShell 只在自己啟動的子程序超時時終止該子程序樹。

不啟用錯過排程後自動補跑；當下已過時段時不能用現在價格補造早前通知。程式仍依台北當下時間核對安全掃描窗口、發布截止、預測名單適用日與收件紀錄。

檢查「工作排程器」中的最後執行時間／結果，以及 `logs/local_schedule.jsonl` 的固定欄位摘要；若環境未就緒，`failed_checks` 只列出失敗項目名稱。掃描子程序失敗時另記錄白名單 `failure.stage`／`failure.category`（例如 `universe`／`runtime_error`），不保留原始子程序輸出、例外訊息、網址或金鑰。每次執行使用不同識別碼與暫存檔，拒絕沿用舊錯誤；未取得可靠分類時明示 `unknown`／`unreported_exit`。也可使用只讀命令：

```powershell
Get-ScheduledTask -TaskName 'TaiwanStock-DailyScan','TaiwanStock-PredictionPrices' | Get-ScheduledTaskInfo
```

不要為了驗證而按「執行」或手動加 `--run`：那些會在合法時段正式掃描／發送。環境檢查用 `python local_schedule.py --check`，正式驗證前須先確認日期與寄送紀錄。

若電腦關機，GitHub 備援仍可能執行；若當日所有排程都錯過交易時段，保留缺失紀錄，不捏造補發。程式測試通过、任務註冊成功、任務確實啟動、Telegram 確認收件是四件不同的事。

Windows 任務行為參考：[Microsoft ScheduledTasks 設定文件](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtasksettingsset?view=windowsserver2025-ps)。

## Yahoo 最後交易日缺值

若長期歷史查詢漏掉最後一天，掃描會另查相同 Yahoo 來源的單日完整日 K，而不是把舊收盤或即時報價改成指定日期。只允許補最後一個已完成的交易日；日期、OHLC、成交量、交易日連續性及除權息／拆股接合處皆需通過驗證，再重算技術指標。日期過期、盤中、缺多日或公司行動無法確認時仍拒絕補接。上市及上櫃的成交量排行也核對分析日。榜單記錄補取來源與日期；不改評分、樣本計算或可執行門檻。

上市 OpenAPI 更新較晚時，只切換至證交所官方指定日 MI_INDEX 報表取得當日成交量掃描範圍，核對回應日期、報表欄位與資料完整性；不拿昨日成交量排行當今日，也不把官方原始股價混入 Yahoo 調整後歷史。若備援仍過期或格式異常，保留舊榜並等待下一次排程。

上櫃 OpenAPI 也可能晚於[櫃買中心官方指定日收盤報表](https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date=2026/10/27&response=json)更新。只有 OpenAPI 日期不符時才查該報表；同時核對外層西元日期、股票表格民國日期、唯一行情表、欄位、完整筆數、各列代號與成交股數，然後沿用原普通股及正成交量篩選。任一官方來源仍過期或格式不完整即停止；不以單一市場或少於 300／500 檔產生正式榜單。

## 已核實臨時休市

2026-10-23 因颱風全日休市，已依[證交所 2026-10-22 公告](https://www.twse.com.tw/staticFiles/news/news/tsecnews/8a8216d6a0fa351b01a1638507940202.pdf)加入離線日曆覆寫。10/22 的下一交易日為 10/27；10/27 盤前核對的上一完成交易日也是 10/22。Yahoo 若仍保留 10/23 的空白占位列，僅在日期已核實休市、開高低收全部缺值且成交量缺值或為 0 時移除，避免污染大盤均線及股票日期核對。yfinance 會把空成交量轉成 0，兩種格式均須處理。任一價格有值、成交量非 0、未知日期或應交易日缺值都不套用此清理；不補造 10/23 的價格、榜單或通知。
