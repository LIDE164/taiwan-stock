"""Pure, dated research comparisons; never approve a trade or modify a scan.

The source is the caller's saved candidate pool, not a reconstruction of the
whole market. Price returns and excess returns are observations, not win rates.
No network, storage, notification, or current-clock access belongs here.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import math
from typing import Any

import pandas as pd

from app_security import normalize_ticker
from completed_daily_bar import daily_bar_complete, drop_verified_closed_placeholders
from entry_readiness import (
    INSUFFICIENT_STATUS, LEGACY_STATUS, READY_STATUS, WAIT_PULLBACK_STATUS,
    WAIT_TRIGGER_STATUS, WAIT_VOLUME_STATUS,
)
from legacy_entry_readiness import build_legacy_entry_plan
from market_calendar import CALENDAR_LIMITATION, is_scheduled_session


SCHEMA = "new_strategy_research_v1"
MAX_RECORDS = 500
TPE = timezone(timedelta(hours=8))
OHLCV = ("Open", "High", "Low", "Close", "Volume")
RULE_COMPARISON = "新舊進場規則共用來源當期分數與候選池；不是完整新舊選股模型對戰。"
NOTICE = (
    "獨立研究名單，不是買進建議或正式可執行許可；不更動舊制、原榜單、部位、"
    "每檔 5,000 元風險設定或通知。價格及超額報酬不是勝率；不因入選而解除正式風控。"
)
_PRODUCTION_STATUSES = {
    INSUFFICIENT_STATUS, LEGACY_STATUS, READY_STATUS, WAIT_PULLBACK_STATUS,
    WAIT_TRIGGER_STATUS, WAIT_VOLUME_STATUS,
}
_PRODUCTION_FIELDS = {
    "Score", "Data_Date", "Price_Source", "Price_Completed_Bar_Date", "收盤價", "漲跌幅",
    "Market_Regime", "Market_Return", "Critical_Data_Ready", "Critical_Data_Issues",
    "Confidence", "Data_Completeness", "Data_Quality", "WinRate", "Backtest_Samples",
    "Backtest_Scope", "Backtest_Overall_Samples", "Backtest_Training_Samples",
    "Backtest_Net_Expectancy", "Validation_Samples", "Validation_WinRate",
    "Validation_Wilson_Low", "Validation_Net_Expectancy", "Financial_Risk_Level",
    "Institutional_Sell_Streak", "Whale_Net", "Foreign_Net", "Trust_Net",
}


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(str(value).replace(",", ""))
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        result = date.fromisoformat(value)
    except ValueError:
        return None
    return result if result.isoformat() == value else None


def _generated_at(value: Any, analysis_day: date) -> str | None:
    if value is None:
        return None
    try:
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    except ValueError:
        raise ValueError("研究生成時間必須是含時區的時間") from None
    if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("研究生成時間必須是含時區的時間")
    local = stamp.astimezone(TPE)
    if local.date() < analysis_day:
        raise ValueError("研究生成時間不可早於分析日")
    return local.isoformat()


def _session_window(day: date) -> list[pd.Timestamp]:
    sessions: list[pd.Timestamp] = []
    candidate = day
    for _ in range(100):
        status = is_scheduled_session(candidate)
        if status is None:
            raise ValueError("回報期間交易日曆未核實")
        if status:
            sessions.append(pd.Timestamp(candidate))
        if len(sessions) == 21:
            return list(reversed(sessions))
        candidate -= timedelta(days=1)
    raise ValueError("回報期間不足 21 個已核實交易日")


def _price_window(
    frame: Any, sessions: list[pd.Timestamp], *, close_only: bool = False,
) -> tuple[pd.DataFrame | None, str]:
    columns = ("Close",) if close_only else OHLCV
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return None, "缺少歷史日線"
    if (not isinstance(frame.index, pd.DatetimeIndex) or frame.index.hasnans
            or not frame.columns.is_unique or not set(columns).issubset(frame.columns)):
        return None, "日線索引或收盤欄位無法核實" if close_only else "日線索引或 OHLCV 欄位無法核實"
    cleaned = drop_verified_closed_placeholders(frame)
    if cleaned is None:
        return None, "缺少歷史日線"
    history = cleaned.copy(deep=True)
    dates = history.index
    if dates.tz is not None:
        dates = dates.tz_convert(TPE).tz_localize(None)
    history.index = dates.normalize()
    # Cut off future rows before inspecting prices: today's prices must never
    # become historical evidence. Older rows outside the window are irrelevant.
    history = history.loc[(history.index >= sessions[0]) & (history.index <= sessions[-1]), list(columns)]
    history = history.sort_index()
    if not history.index.is_unique:
        return None, "回報期間有重複交易日期"
    if not history.index.equals(pd.DatetimeIndex(sessions)):
        return None, "不足或未對齊同一組 21 個交易日，不能補值計算"
    numeric = history.map(_number)
    if close_only:
        # Benchmark price returns need dated closes only. Missing index Open,
        # High, Low or Volume must not be invented merely to satisfy a candle
        # contract that the calculation does not use.
        if numeric["Close"].isna().any() or (numeric["Close"] <= 0).any():
            return None, "回報期間指數收盤缺值、非有限或不是正數"
    elif numeric.isna().any().any() or not all(daily_bar_complete(row) for _, row in numeric.iterrows()):
        return None, "回報期間 OHLCV 缺值、非有限或高低價不合理"
    return numeric.astype(float), ""


def _production_snapshot(record: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: deepcopy(value) for key, value in record.items()
        if isinstance(key, str) and (key.startswith("Entry_") or key in _PRODUCTION_FIELDS)
    }


def build_new_strategy_research(
    records: Sequence[Mapping[str, Any]],
    analysis_date: str,
    *,
    histories: Mapping[str, pd.DataFrame],
    benchmark_history: pd.DataFrame | None,
    generated_at: datetime | str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Rank independently observed candidates without changing execution gates.

    Both horizons require a complete, aligned 21-session window. Stocks need
    valid OHLCV; the benchmark only needs its observed Close on every date.
    A saved close
    rounded to two decimals may differ from history by at most half a cent;
    larger differences (including later corporate-action adjustments) fail
    closed. Missing evidence is a rejected diagnostic, never a zero return.
    """
    analysis_day = _date(analysis_date)
    if analysis_day is None or is_scheduled_session(analysis_day) is not True:
        raise ValueError("分析日必須是完整 ISO 格式且已核實的交易日")
    if (not isinstance(records, Sequence) or isinstance(records, (str, bytes))
            or len(records) > MAX_RECORDS or not isinstance(histories, Mapping)):
        raise ValueError("研究僅接受最多 500 筆保存候選及其歷史資料")
    if type(limit) is not int or not 1 <= limit <= MAX_RECORDS:
        raise ValueError("研究顯示數量必須是 1 至 500 的整數")
    stamp = _generated_at(generated_at, analysis_day)
    global_issue = ""
    benchmark: pd.DataFrame | None = None
    sessions: list[pd.Timestamp] = []
    try:
        sessions = _session_window(analysis_day)
        benchmark, problem = _price_window(benchmark_history, sessions, close_only=True)
        if problem:
            global_issue = "大盤：" + problem
    except ValueError:
        global_issue = "回報期間交易日曆未核實，不能猜測交易日期"

    ticker_counts = Counter(
        normalize_ticker(record.get("代號"))
        for record in records if isinstance(record, Mapping)
    )
    candidates: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    valid_count = aligned_count = 0
    for source in records:
        record = source if isinstance(source, Mapping) else {}
        ticker = normalize_ticker(record.get("代號"))
        name = str(record.get("名稱") or ticker)
        problems: list[str] = []
        if not (ticker.isascii() and ticker.isdigit() and len(ticker) == 4 and not ticker.startswith("0")):
            problems.append("缺少有效普通股代號")
        elif ticker_counts[ticker] > 1:
            problems.append("來源候選代號重複，不能任選一筆作為證據")
        if record.get("Data_Date") != analysis_date:
            problems.append("來源榜單日期與分析日不一致")
        completed = record.get("Price_Completed_Bar_Date")
        if completed not in (None, "", analysis_date):
            problems.append("來源完整日線日期與分析日不一致")
        if record.get("Intraday_Quote_Status") == "realtime":
            problems.append("盤中報價不可冒充分析日收盤快照")
        close = _number(record.get("收盤價"))
        if close is None or close <= 0:
            problems.append("來源收盤價不是有效正數")
        if not problems:
            valid_count += 1
        if global_issue:
            problems.append(global_issue)
        window: pd.DataFrame | None = None
        if not problems:
            window, problem = _price_window(histories.get(ticker), sessions)
            if problem:
                problems.append("個股：" + problem)
            elif window is not None and close is not None:
                historical_close = float(window["Close"].iloc[-1])
                if not math.isclose(close, historical_close, rel_tol=0.0, abs_tol=0.005000001):
                    problems.append("來源收盤價與同日歷史收盤價不一致，可能價格基準不同")
        if problems or window is None or benchmark is None:
            rejected.append({"ticker": ticker, "name": name, "reasons": problems})
            continue
        aligned_count += 1
        returns = {days: (float(window["Close"].iloc[-1]) / float(window["Close"].iloc[-1-days]) - 1) * 100
                   for days in (5, 20)}
        market_returns = {days: (float(benchmark["Close"].iloc[-1]) / float(benchmark["Close"].iloc[-1-days]) - 1) * 100
                          for days in (5, 20)}
        excess = {days: returns[days] - market_returns[days] for days in (5, 20)}
        if not all(math.isfinite(value) for group in (returns, market_returns, excess) for value in group.values()):
            rejected.append({"ticker": ticker, "name": name, "reasons": ["價格比例超出有效數值範圍，不能產生報酬"]})
            continue
        try:
            legacy = build_legacy_entry_plan(deepcopy(record))
        except (TypeError, ValueError, OverflowError):
            legacy = {"Entry_Status": "待核實舊制", "Entry_Ready": False,
                      "Entry_Reason": "來源舊制判定資料無法核實，不以研究資料替代"}
        production_status = str(record.get("Entry_Status") or "未保存正式判定")
        production_known = (
            production_status in _PRODUCTION_STATUSES
            and type(record.get("Entry_Ready")) is bool
            and record.get("Entry_Ready") == (production_status == READY_STATUS)
        )
        production_ready = production_known and record.get("Entry_Ready") is True
        legacy_ready = legacy.get("Entry_Status") == READY_STATUS and legacy.get("Entry_Ready") is True
        reasons: list[str] = []
        contra = [days for days in (5, 20) if market_returns[days] < 0 < returns[days] and excess[days] > 0]
        positive_relative = [days for days in (5, 20) if returns[days] > 0 and excess[days] > 0]
        if contra:
            status = "逆勢強勢觀察"
            reasons.append("、".join(f"{days} 日" for days in contra) + "大盤下跌、個股上漲且領先大盤")
        elif positive_relative:
            status = "相對強勢觀察"
            reasons.append("、".join(f"{days} 日" for days in positive_relative) + "價格上漲且報酬高於大盤")
        else:
            status = ""
        if legacy_ready and production_known and not production_ready:
            status = status or "舊制符合／新制未符合（研究）"
            reasons.append("共用當期分數比較：舊制進場規則符合，但原正式新制未核准")
        if production_ready:
            status = status or "既有新制符合（研究對照）"
            reasons.append("原保存新制已符合；研究不新增或重算交易許可")
        if (production_known and production_status == WAIT_TRIGGER_STATUS
                and record.get("Entry_Plan_Type") == "breakout"):
            status = status or "等待突破觸發研究"
            reasons.append("原保存突破計畫等待觸發；僅研究後續是否觸價，不視為已成交")
        if not reasons:
            rejected.append({"ticker": ticker, "name": name,
                             "reasons": ["無正相對強勢或既有規則比較理由，不為湊榜納入"]})
            continue
        candidates.append({
            "ticker": ticker, "name": name, "price_date": analysis_date, "close": close,
            "research_only": True, "execution_approved": False,
            "research_status": status, "research_reasons": reasons,
            **{f"return_{days}d_pct": returns[days] for days in (5, 20)},
            **{f"benchmark_return_{days}d_pct": market_returns[days] for days in (5, 20)},
            **{f"excess_return_{days}d_pct": excess[days] for days in (5, 20)},
            "return_start_5d": sessions[-6].date().isoformat(),
            "return_start_20d": sessions[0].date().isoformat(),
            "production_status": production_status,
            "production_reason": str(record.get("Entry_Reason") or "未保存正式原因"),
            "production_comparison_available": production_known,
            "comparison_issues": [] if production_known else ["正式判定缺漏或不一致，只能研究已核實的價格變化"],
            "production_snapshot": _production_snapshot(record),
            "legacy_status": legacy.get("Entry_Status"), "legacy_reason": legacy.get("Entry_Reason"),
            "legacy_evaluation": deepcopy(legacy),
            "legacy_saved_snapshot": deepcopy(record.get("Legacy_Entry_Plan")),
        })
    candidates.sort(key=lambda row: (-row["excess_return_20d_pct"], -row["excess_return_5d_pct"],
                                     -row["return_20d_pct"], row["ticker"]))
    rows = candidates[:limit]
    for rank, row in enumerate(rows, 1):
        row["research_rank"] = rank
    rejected.sort(key=lambda row: (row["ticker"], row["name"], tuple(row["reasons"])))
    return {
        "schema": SCHEMA, "research_only": True, "analysis_date": analysis_date, "generated_at": stamp,
        "scope": {
            "source": "saved_scan_candidates", "input_count": len(records), "max_records": MAX_RECORDS,
            "description": "僅比較所提供的保存掃描候選，不代表全市場，也不是重建歷史預測",
            "ranking_basis": "20 日超額報酬、5 日超額報酬、20 日價格報酬依序遞減，代號遞增",
            "rule_comparison": RULE_COMPARISON,
            "return_basis": "同日期日線收盤價格報酬；超額報酬單位為百分點，非勝率或含息總報酬",
            "calendar_limitation": CALENDAR_LIMITATION,
        },
        "rows": rows, "rejected": rejected,
        "counts": {"input": len(records), "valid": valid_count, "aligned": aligned_count,
                   "eligible": len(candidates), "selected": len(rows), "rejected": len(rejected),
                   "limited": max(0, len(candidates) - len(rows))},
        "notice": NOTICE,
    }
