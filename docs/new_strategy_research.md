# 新制研究榜

此模組獨立研究現行新制的改善方向。舊制進場條件、舊制回測、每日預測、績效圖與四個通知入口不變；正式新制的核准條件也不因研究入榜而放寬。

## 使用方式

首頁 →「交易研究工作台」→「新制研究榜」→ 按鈕執行研究。

研究範圍是當次已完整保存的掃描候選池，**不是重新掃描全市場**。原先遭掃描前置篩選排除的股票不在此資料集，不能用這份報告估計全市場漏選比例。頁面按需取得行情，結果只留在工作階段，亦可下載 JSON。

研究以加權指數為共同基準，核對截止日及近 21 根日線，計算同一交易期間的 5 日與 20 日價格報酬、超額報酬（百分點）。上櫃股在此亦與加權指數比較，並非櫃買指數。輸入行情的還原口徑必須保留於來源紀錄；價格報酬不等於含成本實際損益。

研究指數只需要真實收盤，不假造開高低價或成交量。按鈕執行時若主要來源缺少指數收盤，會查證交所同月份市場成交資訊；重疊價格有衝突、交易日缺漏或官方來源失敗時停止比較，來源與補入日期保留在研究結果。

研究理由包括相對強勢、舊制符合但新制未符合，以及等待觸發等現有情境。名次依觀察數據排序，並非買進順序、機率或新建評分。每筆都標示研究用途；資料不完整不補零、不重造價格。保存的新制判定只是當次快照，尚未重新核准當下交易。舊制比較沿用既有函式與當次分數，並非重建舊版評分器。

## 可重現的離線輸出

`new_strategy_research_export.py` 不連網、不寫 Firebase、不發 Telegram。輸入明確的保存證據，輸出可直接開啟的 HTML 與 JSON：

```powershell
.\.venv\Scripts\python.exe new_strategy_research_export.py --input logs/new_strategy_research/evidence.json --output-dir logs/new_strategy_research
```

輸入格式：

```json
{
  "analysis_date": "YYYY-MM-DD",
  "snapshot_source": "保存快照的來源",
  "snapshot_generated_at": "含時區的原始生成時間",
  "history_source": "日線來源、還原口徑、實際取得時間",
  "records": [],
  "histories": {"股票代號": []},
  "benchmark_history": []
}
```

`records` 使用原始掃描記錄；每份個股行情為至少 21 個共同交易日的物件陣列，每筆有 `date`、`Open`、`High`、`Low`、`Close`、`Volume`。大盤 `benchmark_history` 僅需每個共同交易日的 `date`、`Close`。這裡的空陣列只是格式示意，不能當作有效行情。來源缺少資料時，報告列出缺口並容許合法空榜。

輸出同時保留分析截止日與實際生成時間，檔名包含生成時間且拒絕覆寫同名證據。今天用歷史快照重建的研究，不表示當年已發出推薦。研究列不進入現行 Top10 績效計算，避免把不同規則的報酬混合。

## 驗證

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
.\.venv\Scripts\python.exe -m ruff check . --select E9,F63,F7,F82
.\.venv\Scripts\python.exe -m mypy new_strategy_research.py new_strategy_research_export.py
```

另須執行 CI 中其餘 mypy 模組。回歸測試涵蓋輸入不變、研究不授予交易許可、日期與價格不符、缺日、重複、非有限數值、未來行情截斷、空榜、按需載入，以及資料文字跳脫與不可覆寫輸出。

## 新制資料介面

新制研究列和正式新制 Top 10 的選取結果共用 `candidate_evidence`（代號、分析日、行情日、完成日線日期、生成時間、報價來源與保存分數）。`new_strategy_decision.rule_ready` 只描述保存的新制規則結果；缺少布林旗標或與狀態不符時為未知。研究列的 `display_only` 為真、`official_selected` 為空，即使快照原本顯示符合也不當成正式入榜。只由正式 Top 10 選取結果標示 `official_selected=true`。正式選取不接受展示列或相同代號、內容互相衝突的資料，不調整現行進場條件或產業限額。

9/9 舊制規則、舊制診斷、舊制榜及原「股票預測」比較圖仍使用原資料與產圖路徑。新欄位只加在新制結果的副本，不回寫保存掃描候選。
