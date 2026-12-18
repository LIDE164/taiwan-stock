"""Render the daily Top-10 ranking as a mobile-friendly PNG and send it to Telegram."""

from __future__ import annotations

import io
import math
import os
from collections.abc import Callable, Mapping, Sequence
from functools import lru_cache, partial
from typing import Any

import requests
from PIL import Image, ImageDraw, ImageFont

from backtest_reporting import primary_backtest_display, sample_breakdown
from entry_readiness import build_entry_summary
from execution_costs import (
    DEFAULT_TAIWAN_STOCK_COST_MODEL,
    calculate_max_odd_lot_position,
)
from market_calendar import next_scheduled_session
from ranking_comparison import build_legacy_ranking_diagnostics, comparison_display_record
from research_delivery import DeliveryRejected, DeliveryUncertain

IMAGE_WIDTH = 1080
IMAGE_HEIGHT = 1400
EXECUTABLE_IMAGE_HEIGHT = 1800
EXECUTABLE_CARD_HEIGHT = 168
EXECUTABLE_CARD_GAP = 8
CARD_LEFT = 42
CARD_WIDTH = 996
CARD_HEIGHT = 100
CARD_GAP = 10
PER_TRADE_MAX_LOSS = 5000.0
TRACKING_PERFORMANCE_START_DATE = "2026-08-27"
TRACKING_PERFORMANCE_FIRST_DATE = "2026-08-28"
EXECUTABLE_RISK_MODEL_TEXT = (
    "股數以買入區上緣估算；含雙邊手續費各 "
    f"{DEFAULT_TAIWAN_STOCK_COST_MODEL.buy_commission_rate:.4%}（每筆最低 "
    f"${DEFAULT_TAIWAN_STOCK_COST_MODEL.minimum_commission:g}）、賣出交易稅 "
    f"{DEFAULT_TAIWAN_STOCK_COST_MODEL.sell_tax_rate:.2%}、停損滑價 "
    f"{DEFAULT_TAIWAN_STOCK_COST_MODEL.stop_slippage_rate:.2%}。"
)
EXECUTABLE_GAP_RISK_TEXT = (
    "每檔模型停損淨損不超過 $5,000；跳空、流動性或實際費率差異仍可能超額。"
)


def _number(value: Any) -> float | None:
    try:
        parsed = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _clean_text(value: Any, fallback: str = "--") -> str:
    text = " ".join(str(value or "").split()).strip()
    return text or fallback


def prediction_title(analysis_date: Any) -> str:
    """Use the next officially scheduled session; never label a known holiday."""
    prediction_date = next_scheduled_session(analysis_date)
    if prediction_date is None:
        return "下一交易日股票預測"
    return f"{prediction_date.month}/{prediction_date.day}股票預測"


def legacy_empty_explanation(results: Sequence[Mapping[str, Any]]) -> list[str]:
    """Explain an empty comparison from saved inputs without filling the list."""
    report = build_legacy_ranking_diagnostics(results)
    lines = [f"保存候選 {report['candidate_count']} 檔｜舊制規則符合 {report['ready_count']} 檔"]
    if not report["candidate_count"]:
        lines.append("沒有可核對的保存候選；無法推論全市場皆不符合。")
    elif report["ready_count"]:
        lines.append("保存資料有符合舊制規則的候選，請核對本次選取結果。")
    for reason, count in list(report["reason_counts"].items())[:3]:
        lines.append(f"{count} 檔｜{_clean_text(reason)[:95]}")
    return lines


def _credibility(sample_count: int | None) -> tuple[str, str]:
    if sample_count is None:
        return "資料缺失", "#94A3B8"
    if sample_count < 10:
        return "樣本嚴重不足", "#F87171"
    if sample_count < 30:
        return "僅供參考", "#FACC15"
    if sample_count < 50:
        return "中等可信", "#60A5FA"
    return "統計較穩定", "#4ADE80"


def _record_credibility(record: Mapping[str, Any], sample_count: int | None) -> tuple[str, str]:
    """Prefer calibrated model reliability and fall back to sample-only labels."""
    label = str(record.get("Model_Confidence_Label") or "").strip()
    value = _number(record.get("Model_Confidence"))
    if not label:
        return _credibility(sample_count)
    if value is None:
        return label, "#94A3B8"
    color = "#4ADE80" if value >= 75 else ("#60A5FA" if value >= 55 else "#FACC15")
    return label, color


def _normalize_mini_kbars(value: Any, limit: int = 30) -> list[dict[str, float]]:
    """Keep only complete, internally consistent OHLC bars; never synthesize candles."""
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    bars: list[dict[str, float]] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        open_price = _number(item.get("open"))
        high_price = _number(item.get("high"))
        low_price = _number(item.get("low"))
        close_price = _number(item.get("close"))
        if (
            open_price is None or high_price is None
            or low_price is None or close_price is None
            or min(open_price, high_price, low_price, close_price) <= 0
        ):
            continue
        if high_price < max(open_price, close_price) or low_price > min(open_price, close_price):
            continue
        bars.append({
            "open": open_price,
            "high": high_price,
            "low": low_price,
            "close": close_price,
        })
    return bars[-max(1, int(limit)):]


def build_top10_display_rows(results: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Create truthful display values; missing backtests never become a 0% win rate."""
    rows: list[dict[str, Any]] = []
    for fallback_rank, record in enumerate(results[:10], start=1):
        rank_number = _number(record.get("Rank"))
        rank = int(rank_number) if rank_number is not None and rank_number > 0 else fallback_rank
        ticker = _clean_text(record.get("代號"))
        name = _clean_text(record.get("名稱"), ticker)
        score = _number(record.get("Score"))
        close = _number(record.get("收盤價"))
        change = _number(record.get("漲跌幅"))
        evidence = primary_backtest_display(record)
        samples = evidence["samples"]
        win_rate = evidence["win_rate"]
        credibility, credibility_color = evidence["credibility"], evidence["credibility_color"]
        rating = _clean_text(record.get("評級"), "觀察")
        for marker in ("🟢", "🟡", "⚪", "🔴"):
            rating = rating.replace(marker, "").strip()
        rows.append({
            "rank": rank,
            "ticker": ticker,
            "name": name,
            "industry": _clean_text(record.get("產業"), "未分類"),
            "score_text": "--" if score is None else f"{score:g} 分",
            "rating": rating,
            "close_text": "--" if close is None else f"{close:g}",
            "change_text": "--" if change is None else f"{change:+.1f}%",
            "change_value": change,
            "win_rate_text": "--" if win_rate is None else f"{win_rate:.1f}%",
            "sample_text": "--" if samples is None else str(samples),
            "sample_breakdown_text": evidence["sample_text"],
            "current_sample_text": evidence["current_compact_text"],
            "win_rate_label": evidence["label"],
            "credibility": credibility,
            "credibility_color": credibility_color,
            "entry_status": _clean_text(record.get("Entry_Status"), "條件未提供"),
        })
    return rows


def _position_size_for_max_loss(
    entry_price: float | None,
    stop_price: float | None,
    max_loss: float,
) -> tuple[int, float | None, float | None]:
    """Compatibility wrapper around the shared all-in Taiwan-equity cost model."""
    estimate = calculate_max_odd_lot_position(entry_price, stop_price, max_loss)
    if estimate is None:
        return 0, None, None
    return (
        estimate.shares,
        estimate.effective_risk_per_share,
        estimate.estimated_net_loss,
    )


def build_executable_display_rows(
    results: Sequence[Mapping[str, Any]],
    max_loss_per_trade: float = PER_TRADE_MAX_LOSS,
    *,
    comparison: bool = False,
) -> list[dict[str, Any]]:
    """Return executable records sized to a maximum NT$ loss for each individual trade."""
    executable = (
        [comparison_display_record(record) for record in results if isinstance(record, Mapping)]
        if comparison
        else [
            record for record in results
            if str(record.get("Entry_Status") or "").strip() == "現在可執行"
        ][:10]
    )
    rows: list[dict[str, Any]] = []
    for display_rank, record in enumerate(executable, start=1):
        score = _number(record.get("Score"))
        close = _number(record.get("收盤價"))
        change = _number(record.get("漲跌幅"))
        low = _number(record.get("Entry_Low"))
        high = _number(record.get("Entry_High"))
        stop = _number(record.get("Entry_Stop"))
        target = _number(record.get("Entry_Target"))
        evidence = primary_backtest_display(record)
        samples = evidence["samples"]
        win_rate = evidence["win_rate"]
        credibility, credibility_color = evidence["credibility"], evidence["credibility_color"]
        shares, risk_per_share, estimated_loss = _position_size_for_max_loss(
            high,
            stop,
            max_loss_per_trade,
        )
        versions = (
            [str(value) for value in record.get("Execution_Versions", [])]
            if comparison and isinstance(record.get("Execution_Versions"), list)
            else []
        )
        version_label = _clean_text(record.get("Execution_Version_Label"), "比較") if comparison else ""
        if versions == ["legacy"]:
            analysis = _clean_text(record.get("Entry_Reason"), "舊制符合；新制原因未提供")
            legacy_plan = record.get("Legacy_Entry_Evaluation", record.get("Legacy_Entry_Plan")) or {}
            analysis_lines = [
                _clean_text(legacy_plan.get("Entry_Reason"), "符合 9/9 舊制條件"),
                _clean_text(record.get("Comparison_New_Reason"), "新制原因未提供"),
            ]
        else:
            analysis = build_entry_summary(record)
            analysis_lines = [analysis]
        rows.append({
            "display_rank": display_rank,
            "ticker": _clean_text(record.get("代號")),
            "name": _clean_text(record.get("名稱"), _clean_text(record.get("代號"))),
            "industry": _clean_text(record.get("產業"), "未分類"),
            "score_text": "--" if score is None else f"{score:g} 分",
            "close_value": close,
            "close_change_text": (
                "--" if close is None else f"{close:g}"
            ) + (
                " / --" if change is None else f" / {change:+.1f}%"
            ),
            "change_value": change,
            "risk_entry_price": high,
            "entry_zone_text": (
                f"{low:g}–{high:g}"
                if low is not None and high is not None and low > 0 and high >= low
                else "--"
            ),
            "stop_text": "--" if stop is None or stop <= 0 else f"{stop:g}",
            "target_text": "--" if target is None or target <= 0 else f"{target:g}",
            "suggested_shares": shares,
            "suggested_shares_text": f"{shares:,} 股" if shares > 0 else "無法計算",
            "risk_per_share": risk_per_share,
            "risk_per_share_text": "--" if risk_per_share is None else f"${risk_per_share:,.2f}",
            "estimated_loss": estimated_loss,
            "estimated_loss_text": "--" if estimated_loss is None else f"${estimated_loss:,.0f}",
            "win_rate_text": "--" if win_rate is None else f"{win_rate:.1f}%",
            "sample_credibility_text": f"{evidence['sample_text']}｜{credibility}",
            "sample_breakdown_text": evidence["sample_text"],
            "current_sample_text": evidence["current_compact_text"],
            "credibility_text": credibility,
            "win_rate_label": evidence["label"],
            "credibility_color": credibility_color,
            "analysis": analysis,
            "analysis_lines": analysis_lines,
            "mini_kbars": _normalize_mini_kbars(record.get("Mini_K")),
            "execution_versions": versions,
            "version_label": version_label,
            "comparison_backtest_label": _clean_text(
                record.get("Comparison_Backtest_Label"),
                "舊制技術回測；新制獨立累積",
            ) if comparison else "",
        })
    return rows


def _comparison_version_counts(rows: Sequence[Mapping[str, Any]]) -> tuple[int, int, int]:
    new_count = sum("new" in row.get("execution_versions", []) for row in rows)
    legacy_count = sum("legacy" in row.get("execution_versions", []) for row in rows)
    overlap_count = sum(
        "new" in row.get("execution_versions", []) and "legacy" in row.get("execution_versions", [])
        for row in rows
    )
    return new_count, legacy_count, overlap_count


def _concentration_text(rows: Sequence[Mapping[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for row in rows:
        industry = _clean_text(row.get("industry"), "")
        if industry:
            counts[industry] = counts.get(industry, 0) + 1
    if not counts:
        return ""
    industry, count = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0]
    share = count / len(rows) * 100 if rows else 0
    if count < 3 or share < 50:
        return ""
    return f"產業集中提醒：{industry} {count}/{len(rows)}（{share:.0f}%）"


def _mean(values: Sequence[float]) -> float | None:
    return (sum(values) / len(values)) if values else None


def _percent_text(value: float | None, digits: int = 1) -> str:
    if value is None:
        return "--"
    return f"{value:+.{digits}f}%"


def _price_change_text(value: float | None) -> str:
    if value is None:
        return "--"
    if abs(value) < 0.005:
        return "0"
    return f"{value:+.2f}".rstrip("0").rstrip(".")


def _money_text(value: float | None) -> str:
    if value is None:
        return "--"
    return f"NT${value:+,.0f}"


_TRACKING_IMMUTABLE_FALLBACK_FIELDS = (
    "signal_date",
    "execution_schema",
    "entry_plan_type",
    "planned_entry_low",
    "planned_entry_high",
    "stop_price",
    "target_price",
    "max_risk_amount",
    "signal_score",
    "signal_rank",
    "signal_change_pct",
    "signal_industry",
    "signal_rsi",
    "signal_bias",
    "signal_volume_ratio",
    "signal_conflict",
    "signal_pattern",
    "signal_confidence",
    "entry_win_rate",
    "entry_backtest_samples",
    "entry_backtest_scope",
    "entry_backtest_status",
)


def _tracking_identity(row: Mapping[str, Any]) -> str:
    existing = str(row.get("position_id") or "").strip()
    if existing:
        return existing
    ticker = str(row.get("ticker") or "").strip()
    origin_date = str(row.get("signal_date") or row.get("entry_date") or "").strip()
    return f"{ticker}:{origin_date}"


def _tracking_action_label(row: Mapping[str, Any]) -> str:
    action = str(row.get("action") or "")
    if action == "ENTRY":
        schema = _number(row.get("execution_schema")) or 1
        return "區間成交" if schema >= 2 else "收盤進場（舊）"
    return {
        "SIGNAL": "待次日觸價",
        "WAIT_ENTRY_SESSION": "等待預定交易日",
        "ENTRY_EXPIRED": "進場訊號失效",
        "EXECUTION_UNRESOLVED": "當日順序不明",
        "EXECUTION_DATA_GAP": "持有期間行情缺漏（排除）",
        "HOLD": "持有",
        "TAKE_PROFIT": "停利",
        "STOP_LOSS": "停損",
        "DATA_MISSING": "行情缺漏",
        "EXIT": "已出場",
    }.get(action, _clean_text(action))


def _tracking_as_of_status(row: Mapping[str, Any]) -> str:
    """Recover legacy daily status only from that day's recorded action."""
    status = str(row.get("status") or "").strip()
    if status:
        return status
    return {
        "ENTRY": "OPEN",
        "HOLD": "OPEN",
        "TAKE_PROFIT": "CLOSED_TP",
        "STOP_LOSS": "CLOSED_SL",
        "SIGNAL": "PENDING",
        "ENTRY_EXPIRED": "EXPIRED",
        "EXECUTION_UNRESOLVED": "EXCLUDED_UNRESOLVED",
        "EXECUTION_DATA_GAP": "EXCLUDED_DATA_GAP",
    }.get(str(row.get("action") or ""), "")


def _decline_category(value: Any) -> str:
    text = _clean_text(value, "")
    if not text:
        return ""
    for needle, label in (
        ("觸發策略停損", "策略停損"),
        ("跳空走弱", "跳空走弱"),
        ("盤中賣壓", "盤中賣壓"),
        ("大盤同步", "大盤同步"),
        ("弱於大盤", "弱於大盤"),
        ("入榜日已漲", "入榜日偏強"),
    ):
        if needle in text:
            return label
    return "一般走弱"


def build_tracking_performance_report(
    records: Sequence[Mapping[str, Any]],
    positions: Sequence[Mapping[str, Any]],
    trading_date: str,
    *,
    cumulative_summary: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a date-faithful report from the supplied daily tracker records.

    Current positions are deliberately not a source of status, prices, or P/L: a
    later stop must never rewrite an older report.  They may only repair missing
    immutable signal-time metadata in legacy daily rows.
    """
    date_text = str(trading_date)

    def in_tracking_window(row: Mapping[str, Any]) -> bool:
        origin_date = str(row.get("signal_date") or row.get("entry_date") or "").strip()
        record_date = str(row.get("date") or date_text).strip()
        return (
            TRACKING_PERFORMANCE_START_DATE <= origin_date <= date_text
            and record_date <= date_text
        )

    position_metadata = {
        _tracking_identity(row): dict(row)
        for row in positions
        if isinstance(row, Mapping) and _tracking_identity(row) != ":"
    }

    candidate_records: list[dict[str, Any]] = []
    for source in records:
        if not isinstance(source, Mapping) or not in_tracking_window(source):
            continue
        row = dict(source)
        fallback = position_metadata.get(_tracking_identity(row), {})
        for key in _TRACKING_IMMUTABLE_FALLBACK_FIELDS:
            if row.get(key) in (None, "") and fallback.get(key) not in (None, ""):
                row[key] = fallback[key]
        candidate_records.append(row)

    daily_records = [
        row
        for row in candidate_records
        if str(row.get("entry_date") or "") < date_text
        and str(row.get("action") or "") not in {"SIGNAL", "ENTRY_EXPIRED"}
        and _tracking_as_of_status(row) not in {"PENDING", "EXPIRED"}
        and str(row.get("data_status") or "") == "ok"
        and _number(row.get("daily_return_pct")) is not None
        and _number(row.get("pnl_pct")) is not None
    ]
    valid_daily_returns = [
        value
        for row in daily_records
        if str(row.get("data_status") or "") == "ok"
        and (value := _number(row.get("daily_return_pct"))) is not None
    ]
    open_positions = [row for row in daily_records if _tracking_as_of_status(row) == "OPEN"]
    open_returns = [
        value
        for row in open_positions
        if (value := _number(row.get("pnl_pct"))) is not None
    ]
    closed_positions = [
        row for row in daily_records
        if _tracking_as_of_status(row) in {"CLOSED_TP", "CLOSED_SL"}
    ]
    closed_returns = [
        value
        for row in closed_positions
        if (value := _number(row.get("pnl_pct"))) is not None
    ]
    closed_wins = sum(value > 0 for value in closed_returns)
    display_rows: list[dict[str, Any]] = []
    for row in daily_records:
        ticker = _clean_text(row.get("ticker"))
        if ticker == "--":
            continue
        pnl = _number(row.get("pnl_pct"))
        daily_return = (
            _number(row.get("daily_return_pct"))
            if str(row.get("data_status") or "") == "ok"
            else None
        )
        entry = _number(row.get("entry_price"))
        mark = _number(row.get("mark_price")) if str(row.get("data_status") or "") == "ok" else None
        daily_price_change = _number(row.get("daily_price_change"))
        previous_mark = _number(row.get("previous_mark_price"))
        if daily_price_change is None and mark is not None and previous_mark is not None:
            daily_price_change = mark - previous_mark
        if (
            daily_price_change is None
            and mark is not None
            and entry is not None
            and str(row.get("entry_date") or "") == TRACKING_PERFORMANCE_START_DATE
            and date_text == TRACKING_PERFORMANCE_FIRST_DATE
        ):
            daily_price_change = mark - entry
        if daily_price_change is None and mark is not None and daily_return is not None:
            previous_ratio = 1 + daily_return / 100
            if previous_ratio > 0:
                daily_price_change = mark - (mark / previous_ratio)
        holding_price_change = (
            mark - entry
            if mark is not None and entry is not None
            else None
        )
        sample_number = _number(row.get("entry_backtest_samples"))
        samples = int(sample_number) if sample_number is not None and sample_number >= 0 else None
        entry_breakdown = sample_breakdown({
            "Backtest_Schema": row.get("entry_backtest_schema"),
            "Backtest_Samples": row.get("entry_backtest_samples"),
            "Backtest_Overall_Samples": row.get("entry_backtest_overall_samples"),
            "Backtest_Training_Samples": row.get("entry_backtest_training_samples"),
            "Validation_Samples": row.get("entry_backtest_validation_samples"),
        })
        win_rate = _number(row.get("entry_win_rate"))
        if samples is None or samples <= 0 or win_rate is None or not 0 <= win_rate <= 100:
            win_rate = None
        credibility, credibility_color = _credibility(samples)
        diagnostic = _clean_text(row.get("decline_diagnostic"), "")
        net_pnl = _number(row.get("net_pnl_amount"))
        estimated_cost = _number(row.get("estimated_transaction_cost"))
        benchmark_return = _number(row.get("benchmark_return_pct"))
        excess_return = _number(row.get("excess_return_pct"))
        display_rows.append({
            "ticker": ticker,
            "name": _clean_text(row.get("name"), ticker),
            "entry_date": _clean_text(row.get("entry_date")),
            "action": _tracking_action_label(row),
            "status": _tracking_as_of_status(row),
            "entry_text": "--" if entry is None else f"{entry:g}",
            "mark_text": "--" if mark is None else f"{mark:g}",
            "daily_return": daily_return,
            "daily_return_text": _percent_text(daily_return),
            "daily_price_change": daily_price_change,
            "daily_price_change_text": _price_change_text(daily_price_change),
            "pnl": pnl,
            "pnl_text": _percent_text(pnl),
            "holding_price_change": holding_price_change,
            "holding_price_change_text": _price_change_text(holding_price_change),
            "backtest_text": (
                "--"
                if win_rate is None
                else f"{win_rate:.1f}% / {samples}"
            ),
            "backtest_sample_text": entry_breakdown["compact_text"],
            "backtest_win_rate_text": "--" if win_rate is None else f"{win_rate:.1f}%",
            "strategy_label": (
                "區間策略" if (_number(row.get("execution_schema")) or 1) >= 2 else "舊制"
            ),
            "credibility": credibility,
            "credibility_color": credibility_color,
            "decline_diagnostic": diagnostic or None,
            "net_pnl_amount": net_pnl,
            "net_pnl_text": _money_text(net_pnl),
            "estimated_transaction_cost": estimated_cost,
            "estimated_cost_text": _money_text(estimated_cost),
            "benchmark_return": benchmark_return,
            "excess_return": excess_return,
            "signal_industry": _clean_text(row.get("signal_industry"), "") or None,
            "execution_schema": int(_number(row.get("execution_schema")) or 1),
            "stop_price": _number(row.get("stop_price")),
            "target_price": _number(row.get("target_price")),
            "data_status": str(row.get("data_status") or "missing"),
        })

    display_rows.sort(
        key=lambda row: row["pnl"] if row["pnl"] is not None else float("-inf"),
        reverse=True,
    )
    display_mode = "已成交且已有跨日損益的全部標的"

    missing_count = sum(
        str(row.get("entry_date") or "") < date_text
        and str(row.get("data_status") or "") != "ok"
        and _tracking_as_of_status(row) not in {"PENDING", "EXPIRED"}
        for row in candidate_records
    )
    excluded_count = len(candidate_records) - len(daily_records)
    actions: dict[str, int] = {}
    for row in candidate_records:
        action = str(row.get("action") or "UNKNOWN")
        actions[action] = actions.get(action, 0) + 1

    industry_counts: dict[str, int] = {}
    for row in daily_records:
        industry = _clean_text(row.get("signal_industry"), "")
        if industry:
            industry_counts[industry] = industry_counts.get(industry, 0) + 1
    industry_sample_count = sum(industry_counts.values())
    largest_industry = None
    largest_industry_count = 0
    if industry_counts:
        largest_industry, largest_industry_count = sorted(
            industry_counts.items(), key=lambda item: (-item[1], item[0])
        )[0]
    largest_industry_share = (
        largest_industry_count / industry_sample_count * 100
        if largest_industry and industry_sample_count
        else None
    )

    benchmark_returns = [
        value for row in daily_records
        if (value := _number(row.get("benchmark_return_pct"))) is not None
    ]
    excess_returns = [
        value for row in daily_records
        if (value := _number(row.get("excess_return_pct"))) is not None
    ]
    strategy_count = sum(int(_number(row.get("execution_schema")) or 1) >= 2 for row in daily_records)
    legacy_count = len(daily_records) - strategy_count
    decline_counts: dict[str, int] = {}
    losing_count = 0
    hot_entry_losing_count = 0
    for row in daily_records:
        daily_return = _number(row.get("daily_return_pct"))
        if daily_return is None or daily_return >= 0:
            continue
        losing_count += 1
        signal_change = _number(row.get("signal_change_pct"))
        if signal_change is not None and signal_change >= 3:
            hot_entry_losing_count += 1
        category = _decline_category(row.get("decline_diagnostic"))
        if category:
            decline_counts[category] = decline_counts.get(category, 0) + 1
    leading_decline_category = None
    leading_decline_count = 0
    if decline_counts:
        leading_decline_category, leading_decline_count = sorted(
            decline_counts.items(), key=lambda item: (-item[1], item[0])
        )[0]
    realized_win_rate = (
        closed_wins / len(closed_returns) * 100 if closed_returns else None
    )
    cumulative = cumulative_summary if isinstance(cumulative_summary, Mapping) else {}
    cumulative_strategy = cumulative.get("execution_schema_2_plus", {})
    cumulative_legacy = cumulative.get("legacy", {})
    cumulative_strategy = cumulative_strategy if isinstance(cumulative_strategy, Mapping) else {}
    cumulative_legacy = cumulative_legacy if isinstance(cumulative_legacy, Mapping) else {}
    cumulative_strategy_count = int(_number(cumulative_strategy.get("trade_count")) or 0)
    cumulative_strategy_win_rate = _number(cumulative_strategy.get("win_rate_pct"))
    cumulative_legacy_count = int(_number(cumulative_legacy.get("trade_count")) or 0)
    return {
        "date": str(trading_date),
        "start_date": TRACKING_PERFORMANCE_START_DATE,
        "tracked_count": len(daily_records),
        "valid_count": len(daily_records),
        "missing_count": missing_count,
        "excluded_count": excluded_count,
        "daily_average": _mean(valid_daily_returns),
        "daily_positive_count": sum(value > 0 for value in valid_daily_returns),
        "daily_sample_count": len(valid_daily_returns),
        "open_count": len(open_positions),
        "open_average": _mean(open_returns),
        "closed_count": len(closed_positions),
        "realized_win_rate": realized_win_rate,
        "realized_average": _mean(closed_returns),
        "cumulative_available": bool(cumulative),
        "cumulative_strategy_count": cumulative_strategy_count,
        "cumulative_strategy_win_rate": cumulative_strategy_win_rate,
        "cumulative_strategy_net_pnl": _number(
            cumulative_strategy.get("estimated_net_pnl_total")
        ),
        "cumulative_legacy_count": cumulative_legacy_count,
        "cumulative_excluded_count": int(_number(cumulative.get("excluded_count")) or 0),
        "actions": actions,
        "pending_count": sum(
            _tracking_as_of_status(row) == "PENDING" for row in candidate_records
        ),
        "expired_count": sum(
            _tracking_as_of_status(row) == "EXPIRED" for row in candidate_records
        ),
        "unresolved_count": sum(
            _tracking_as_of_status(row) in {"UNRESOLVED", "EXCLUDED_UNRESOLVED"}
            for row in candidate_records
        ),
        "data_gap_count": sum(
            _tracking_as_of_status(row) == "EXCLUDED_DATA_GAP"
            for row in candidate_records
        ),
        "strategy_count": strategy_count,
        "legacy_count": legacy_count,
        "industry_sample_count": industry_sample_count,
        "largest_industry": largest_industry,
        "largest_industry_count": largest_industry_count,
        "largest_industry_share": largest_industry_share,
        "benchmark_average": _mean(benchmark_returns),
        "benchmark_sample_count": len(benchmark_returns),
        "excess_average": _mean(excess_returns),
        "excess_sample_count": len(excess_returns),
        "losing_count": losing_count,
        "decline_categories": decline_counts,
        "leading_decline_category": leading_decline_category,
        "leading_decline_count": leading_decline_count,
        "hot_entry_losing_count": hot_entry_losing_count,
        "rows": display_rows,
        "display_mode": display_mode,
        "page_count": max(1, math.ceil(len(display_rows) / 10)),
    }


def _font_candidates(bold: bool) -> tuple[str, ...]:
    configured = os.getenv("TOP10_FONT_PATH", "").strip()
    common = (
        "C:/Windows/Fonts/msjhbd.ttc" if bold else "C:/Windows/Fonts/msjh.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc" if bold else
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc" if bold else
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/System/Library/Fonts/PingFang.ttc",
    )
    return ((configured,) if configured else ()) + common


@lru_cache(maxsize=32)
def _font(size: int, bold: bool = False):
    for candidate in _font_candidates(bold):
        if candidate and os.path.exists(candidate):
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _fit_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> str:
    value = _clean_text(text)
    if draw.textlength(value, font=font) <= max_width:
        return value
    suffix = "…"
    while value and draw.textlength(value + suffix, font=font) > max_width:
        value = value[:-1]
    return (value + suffix) if value else suffix


def _rank_colors(rank: int) -> tuple[str, str]:
    if rank == 1:
        return "#F59E0B", "#1F2937"
    if rank == 2:
        return "#CBD5E1", "#1F2937"
    if rank == 3:
        return "#D97706", "#FFF7ED"
    return "#334155", "#E2E8F0"


def _draw_mini_candles(
    draw: ImageDraw.ImageDraw,
    bars: Sequence[Mapping[str, float]],
    box: tuple[int, int, int, int],
    current_price: float | None = None,
) -> None:
    """Draw a truthful compact OHLC chart, or an explicit missing-data state."""
    left, top, right, bottom = box
    draw.rounded_rectangle(box, radius=10, fill="#0A1222", outline="#263449", width=1)
    if not bars:
        draw.text((left + 9, top + 5), "近30日 K", font=_font(11, True), fill="#64748B")
        draw.text(
            ((left + right) // 2, (top + bottom) // 2 + 7),
            "K線資料不足",
            font=_font(13, True),
            fill="#94A3B8",
            anchor="mm",
        )
        return

    lows = [float(bar["low"]) for bar in bars]
    highs = [float(bar["high"]) for bar in bars]
    low_price, high_price = min(lows), max(highs)
    high_level = f"{high_price:.2f}".rstrip("0").rstrip(".")
    low_level = f"{low_price:.2f}".rstrip("0").rstrip(".")
    period_label = "近30日 K" if len(bars) >= 30 else f"近{len(bars)}/30日 K"
    draw.text((left + 9, top + 4), period_label, font=_font(10, True), fill="#64748B")
    if current_price is not None and math.isfinite(current_price) and current_price > 0:
        current_level = f"{current_price:.2f}".rstrip("0").rstrip(".")
        draw.text(
            ((left + right) // 2, top + 3),
            f"現價 {current_level}",
            font=_font(10, True),
            fill="#60A5FA",
            anchor="ma",
        )
    draw.text((right - 9, top + 3), f"最高 {high_level}", font=_font(10, True), fill="#F87171", anchor="ra")
    draw.text((right - 9, bottom - 15), f"最低 {low_level}", font=_font(10, True), fill="#4ADE80", anchor="ra")

    chart_left, chart_top = left + 9, top + 20
    chart_right, chart_bottom = right - 9, bottom - 18
    span = high_price - low_price
    if span <= 0:
        span = max(high_price * 0.01, 0.01)
        low_price -= span / 2
        high_price += span / 2

    def y(price: float) -> int:
        ratio = (high_price - price) / (high_price - low_price)
        return int(round(chart_top + ratio * (chart_bottom - chart_top)))

    current_y: int | None = None
    if current_price is not None and math.isfinite(current_price) and current_price > 0:
        current_y = max(chart_top, min(y(current_price), chart_bottom))
        for segment_left in range(chart_left, chart_right, 10):
            draw.line(
                (segment_left, current_y, min(segment_left + 5, chart_right), current_y),
                fill="#2563EB",
                width=1,
            )

    slot = (chart_right - chart_left) / max(len(bars), 1)
    body_half_width = max(1, min(4, int(slot * 0.28)))
    centers: list[int] = []
    for index, bar in enumerate(bars):
        center_x = int(round(chart_left + slot * (index + 0.5)))
        centers.append(center_x)
        open_price = float(bar["open"])
        close_price = float(bar["close"])
        color = "#F87171" if close_price > open_price else ("#4ADE80" if close_price < open_price else "#CBD5E1")
        draw.line((center_x, y(float(bar["high"])), center_x, y(float(bar["low"]))), fill=color, width=1)
        body_top, body_bottom = sorted((y(open_price), y(close_price)))
        if body_top == body_bottom:
            draw.line((center_x - body_half_width, body_top, center_x + body_half_width, body_top), fill=color, width=2)
        else:
            draw.rectangle(
                (center_x - body_half_width, body_top, center_x + body_half_width, body_bottom),
                fill=color,
            )

    high_index = max(range(len(bars)), key=lambda index: float(bars[index]["high"]))
    low_index = min(range(len(bars)), key=lambda index: float(bars[index]["low"]))
    high_point = (centers[high_index], y(highs[high_index]))
    low_point = (centers[low_index], y(lows[low_index]))
    draw.line((chart_left, chart_top, chart_right, chart_top), fill="#4B2530", width=1)
    draw.line((chart_left, chart_bottom, chart_right, chart_bottom), fill="#164E3B", width=1)
    draw.ellipse((high_point[0] - 3, high_point[1] - 3, high_point[0] + 3, high_point[1] + 3), fill="#F87171")
    draw.ellipse((low_point[0] - 3, low_point[1] - 3, low_point[0] + 3, low_point[1] + 3), fill="#4ADE80")


def render_top10_image(results: Sequence[Mapping[str, Any]], trading_date: str) -> bytes:
    """Return a PNG report containing at most ten executable ranking rows."""
    rows = build_top10_display_rows(results)

    image = Image.new("RGB", (IMAGE_WIDTH, IMAGE_HEIGHT), "#070D1A")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((30, 26, IMAGE_WIDTH - 30, 145), radius=28, fill="#0F172A", outline="#1E293B", width=2)
    draw.text((62, 48), "TAIWAN STOCK RADAR", font=_font(18, True), fill="#60A5FA")
    draw.text((62, 76), "新制可執行 Top 10", font=_font(39, True), fill="#F8FAFC")
    draw.text((IMAGE_WIDTH - 62, 53), _clean_text(trading_date), font=_font(24, True), fill="#FBBF24", anchor="ra")
    draw.text((IMAGE_WIDTH - 62, 91), f"現在可執行 {len(rows)} 檔｜依量化分數排序", font=_font(19), fill="#94A3B8", anchor="ra")
    concentration_text = _concentration_text(rows)
    if concentration_text:
        draw.text((IMAGE_WIDTH - 62, 119), concentration_text, font=_font(14, True), fill="#FBBF24", anchor="ra")

    start_y = 168
    if not rows:
        draw.rounded_rectangle((70, 245, IMAGE_WIDTH - 70, 950), radius=36, fill="#0F172A", outline="#1E293B", width=2)
        draw.text((IMAGE_WIDTH // 2, 485), "今日沒有符合", font=_font(32, True), fill="#94A3B8", anchor="mm")
        draw.text((IMAGE_WIDTH // 2, 555), "新制完整進場條件的股票", font=_font(42, True), fill="#F8FAFC", anchor="mm")
        draw.text((IMAGE_WIDTH // 2, 645), "不會使用等待拉回、等待量能或條件不足的股票補滿 Top 10", font=_font(20), fill="#64748B", anchor="mm")
        draw.text((IMAGE_WIDTH // 2, 710), "此圖僅新制；舊制請看另附的「股票預測」PNG", font=_font(24, True), fill="#FBBF24", anchor="mm")
    else:
        for index, row in enumerate(rows):
            top = start_y + index * (CARD_HEIGHT + CARD_GAP)
            bottom = top + CARD_HEIGHT
            draw.rounded_rectangle(
                (CARD_LEFT, top, CARD_LEFT + CARD_WIDTH, bottom),
                radius=18,
                fill="#0F172A",
                outline="#1E293B",
                width=2,
            )
            badge_fill, badge_text = _rank_colors(row["rank"])
            draw.ellipse((58, top + 24, 108, top + 74), fill=badge_fill)
            draw.text((83, top + 49), str(row["rank"]), font=_font(23, True), fill=badge_text, anchor="mm")

            stock_text = _fit_text(draw, f"{row['ticker']}  {row['name']}", _font(27, True), 330)
            draw.text((128, top + 14), stock_text, font=_font(27, True), fill="#F8FAFC")

            entry_text = _fit_text(draw, row["entry_status"], _font(18, True), 220)
            draw.rounded_rectangle((470, top + 12, 716, top + 45), radius=16, fill="#172033", outline="#334155")
            draw.text((593, top + 28), entry_text, font=_font(18, True), fill="#FCA5A5", anchor="mm")

            score_color = "#F87171" if row["score_text"] != "--" else "#94A3B8"
            draw.text((1000, top + 13), row["score_text"], font=_font(29, True), fill=score_color, anchor="ra")
            draw.text((1000, top + 51), _fit_text(draw, row["rating"], _font(17, True), 155), font=_font(17, True), fill="#4ADE80", anchor="ra")

            change = row["change_value"]
            change_color = "#94A3B8" if change is None else ("#F87171" if change >= 0 else "#4ADE80")
            labels = (
                (128, "收盤", row["close_text"], "#E2E8F0"),
                (265, "漲跌", row["change_text"], change_color),
                (405, "舊制技術回測", row["win_rate_text"], "#60A5FA"),
                (576, "舊制樣本", _fit_text(draw, row["sample_breakdown_text"], _font(15, True), 185), "#E2E8F0"),
                (780, "可信度", _fit_text(draw, row["credibility"], _font(15, True), 118), row["credibility_color"]),
                (922, "產業", _fit_text(draw, row["industry"], _font(15, True), 80), "#A5B4FC"),
            )
            for x, label, value, color in labels:
                draw.text((x, top + 57), label, font=_font(14), fill="#64748B")
                draw.text((x, top + 76), value, font=_font(15, True), fill=color)

    footer_y = start_y + 10 * (CARD_HEIGHT + CARD_GAP) + 14
    draw.line((54, footer_y, IMAGE_WIDTH - 54, footer_y), fill="#1E293B", width=2)
    draw.text((54, footer_y + 18), "主欄為 9/15 舊制技術回測（非實績）；新制獨立累積，不改進場限制。", font=_font(15), fill="#94A3B8")
    draw.text((IMAGE_WIDTH - 54, footer_y + 18), "僅供研究參考", font=_font(17, True), fill="#FBBF24", anchor="ra")

    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()


def _comparison_action_lines(entry_zone_text: str) -> tuple[str, str]:
    """Action-first copy for the dated post-close comparison image only."""
    low, separator, high = entry_zone_text.partition("–")
    if not separator or not low or not high:
        return ("先觀察，不直接買", "進場區間未確認，不掛單")
    return (
        f"先等 {low} 附近回測守穩，不直接買",
        f"開盤低於 {low} 取消；高於 {high} 不追",
    )


def render_executable_image(
    results: Sequence[Mapping[str, Any]],
    trading_date: str,
    *,
    selected_results: Sequence[Mapping[str, Any]] | None = None,
    comparison_results: Sequence[Mapping[str, Any]] | None = None,
) -> bytes:
    """Render either the production Top-10 or an explicitly supplied strategy comparison."""
    comparison_mode = comparison_results is not None
    render_source = (
        comparison_results
        if comparison_results is not None
        else (selected_results if selected_results is not None else results)
    )
    rows = build_executable_display_rows(render_source, comparison=comparison_mode)
    content_bottom = 168 + len(rows) * (EXECUTABLE_CARD_HEIGHT + EXECUTABLE_CARD_GAP)
    footer_y = (content_bottom + 22 if rows else 1000) if comparison_mode else max(1670, content_bottom + 22)
    image_height = footer_y + 145 if comparison_mode else max(EXECUTABLE_IMAGE_HEIGHT, footer_y + 110)
    image = Image.new("RGB", (IMAGE_WIDTH, image_height), "#070D1A")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((30, 26, IMAGE_WIDTH - 30, 145), radius=28, fill="#0F172A", outline="#1E293B", width=2)
    draw.text(
        (62, 48),
        "新舊制可執行榜 / NEW + LEGACY" if comparison_mode else "EXECUTABLE WATCHLIST",
        font=_font(18, True),
        fill="#F87171",
    )
    draw.text((62, 76), prediction_title(trading_date), font=_font(39, True), fill="#F8FAFC")
    draw.text((IMAGE_WIDTH - 62, 53), f"分析日 {_clean_text(trading_date)}", font=_font(22, True), fill="#FBBF24", anchor="ra")
    new_count, legacy_count, overlap_count = _comparison_version_counts(rows)
    header_summary = (
        f"聯集 {len(rows)} 檔｜新制 {new_count}・舊制 {legacy_count}・重合 {overlap_count}"
        if comparison_mode
        else f"{len(rows)} 檔｜每檔模型停損淨損上限 $5,000"
    )
    draw.text(
        (IMAGE_WIDTH - 62, 91),
        header_summary,
        font=_font(19),
        fill="#94A3B8",
        anchor="ra",
    )
    concentration_text = _concentration_text(rows)
    if concentration_text:
        draw.text((IMAGE_WIDTH - 62, 119), concentration_text, font=_font(14, True), fill="#FBBF24", anchor="ra")

    if not rows:
        draw.rounded_rectangle((70, 245, IMAGE_WIDTH - 70, 950), radius=36, fill="#0F172A", outline="#1E293B", width=2)
        draw.text((IMAGE_WIDTH // 2, 345 if comparison_mode else 485), "本次沒有列入" if comparison_mode else "今日沒有符合", font=_font(32, True), fill="#94A3B8", anchor="mm")
        draw.text(
            (IMAGE_WIDTH // 2, 415 if comparison_mode else 555),
            "新制／舊制可執行榜的股票" if comparison_mode else "「現在可執行」條件的股票",
            font=_font(36 if comparison_mode else 42, True),
            fill="#F8FAFC",
            anchor="mm",
        )
        draw.text(
            (IMAGE_WIDTH // 2, 485 if comparison_mode else 645),
            "兩套規則皆不以條件不足標的補滿榜單" if comparison_mode else "系統不會把等待拉回、等待量能或條件不足的股票塞入名單",
            font=_font(20),
            fill="#64748B",
            anchor="mm",
        )
        if comparison_mode:
            for index, line in enumerate(legacy_empty_explanation(results)):
                font = _font(24 if index == 0 else 21, index == 0)
                draw.text((110, 565 + index * 49), _fit_text(draw, line, font, IMAGE_WIDTH - 220),
                          font=font, fill="#FBBF24" if index == 0 else "#CBD5E1")
            draw.text((110, 875), "舊制採 9/9 進場規則；分數沿用目前保存值。", font=_font(19), fill="#94A3B8")
    else:
        start_y = 168
        for index, row in enumerate(rows):
            top = start_y + index * (EXECUTABLE_CARD_HEIGHT + EXECUTABLE_CARD_GAP)
            bottom = top + EXECUTABLE_CARD_HEIGHT
            draw.rounded_rectangle(
                (CARD_LEFT, top, CARD_LEFT + CARD_WIDTH, bottom),
                radius=18,
                fill="#0F172A",
                outline="#3F2631",
                width=2,
            )
            draw.ellipse((58, top + 20, 108, top + 70), fill="#7F1D1D")
            draw.text((83, top + 45), str(row["display_rank"]), font=_font(23, True), fill="#FECACA", anchor="mm")
            stock_font = _font(22 if comparison_mode else 25, True)
            stock_text = _fit_text(
                draw,
                f"{row['ticker']}  {row['name']}",
                stock_font,
                185 if comparison_mode else 210,
            )
            draw.text((128, top + 10), stock_text, font=stock_font, fill="#F8FAFC")
            if comparison_mode:
                version_color = (
                    "#C4B5FD" if len(row["execution_versions"]) > 1
                    else ("#60A5FA" if "new" in row["execution_versions"] else "#FBBF24")
                )
                draw.rounded_rectangle((318, top + 10, 403, top + 38), radius=12, fill="#172033", outline=version_color)
                draw.text(
                    (360, top + 24),
                    _fit_text(draw, row["version_label"], _font(12, True), 75),
                    font=_font(12, True),
                    fill=version_color,
                    anchor="mm",
                )

            # Keep all decision evidence together directly below the stock name.
            draw.rounded_rectangle((128, top + 42, 590, top + 68), radius=7, fill="#172033")
            draw.text((138, top + 45), row["score_text"], font=_font(18, True), fill="#F87171")
            draw.text(
                (216, top + 48),
                _fit_text(draw, f"舊制技術回測 {row['win_rate_text']}", _font(15, True), 174),
                font=_font(15, True), fill="#60A5FA",
            )
            draw.text(
                (400, top + 48),
                _fit_text(draw, row["sample_credibility_text"], _font(15, True), 180),
                font=_font(15, True),
                fill=row["credibility_color"],
            )
            if comparison_mode:
                legacy_only = row["execution_versions"] == ["legacy"]
                if legacy_only:
                    lines = _comparison_action_lines(row["entry_zone_text"])
                    prefixes = ("結論｜", "條件｜")
                else:
                    lines = tuple(row["analysis_lines"][:2])
                    prefixes = ("解析｜", "新制｜")
                for line_index, (prefix, line) in enumerate(zip(prefixes, lines, strict=False)):
                    draw.text(
                        (128, top + 70 + line_index * 17),
                        _fit_text(draw, f"{prefix}{line}", _font(11, True), 455),
                        font=_font(11, True),
                        fill="#CBD5E1" if line_index == 0 else "#94A3B8",
                    )
            else:
                analysis = _fit_text(draw, f"解析｜{row['analysis']}", _font(15, True), 455)
                draw.text((128, top + 72), analysis, font=_font(15, True), fill="#CBD5E1")
            draw.text((128, top + 104), row["current_sample_text"], font=_font(11), fill="#94A3B8")
            _draw_mini_candles(
                draw,
                row["mini_kbars"],
                (600, top + 8, 1018, top + 112),
                row["close_value"],
            )

            change = row["change_value"]
            current_color = "#E2E8F0" if change is None else ("#F87171" if change >= 0 else "#4ADE80")
            labels = (
                (128, "現價 / 漲跌", row["close_change_text"], current_color),
                (275, "建議買入區間", row["entry_zone_text"], "#F8FAFC"),
                (430, "建議零股", row["suggested_shares_text"], "#FBBF24"),
                (555, "估計停損淨損", row["estimated_loss_text"], "#F8FAFC"),
                (685, "風險停損", row["stop_text"], "#4ADE80"),
                (880, "策略目標", row["target_text"], "#F87171"),
            )
            for x, label, value, color in labels:
                draw.text((x, top + 123), label, font=_font(12), fill="#64748B")
                draw.text((x, top + 143), value, font=_font(15, True), fill=color)

    draw.line((54, footer_y, IMAGE_WIDTH - 54, footer_y), fill="#1E293B", width=2)
    draw.text((54, footer_y + 14), EXECUTABLE_RISK_MODEL_TEXT, font=_font(15), fill="#94A3B8")
    draw.text((54, footer_y + 43), EXECUTABLE_GAP_RISK_TEXT, font=_font(16, True), fill="#FBBF24")
    if comparison_mode:
        draw.text((54, footer_y + 72), "舊制＝9/9 進場規則，僅比較、不納入新制自動追蹤；重合採新制區間。", font=_font(14, True), fill="#FBBF24")
        draw.text((54, footer_y + 99), "勝率／樣本採 9/15 舊制回測；新制全/訓/驗獨立累積，皆非實際獲利機率。", font=_font(14), fill="#94A3B8")
    else:
        draw.text((54, footer_y + 72), "主欄為 9/15 舊制技術回測（非實績）；新制獨立累積，不改進場限制。", font=_font(14), fill="#94A3B8")
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()


def _return_color(value: float | None) -> str:
    if value is None:
        return "#94A3B8"
    return "#F87171" if value >= 0 else "#4ADE80"


def _tracking_strategy_footer(report: Mapping[str, Any]) -> str:
    text = "區間策略僅次日觸區成交；單日圖可混列舊制。"
    if report["cumulative_available"]:
        text += " 累積模擬勝率僅計區間已結。"
    else:
        text += " 本日已結模擬勝率可能混列舊制與區間。"
    if report["legacy_count"]:
        text += " 舊制採收盤進場與固定 +15%/-10%。"
    return text


def render_tracking_performance_image(
    records: Sequence[Mapping[str, Any]],
    positions: Sequence[Mapping[str, Any]],
    trading_date: str,
    *,
    page_index: int = 0,
    cumulative_summary: Mapping[str, Any] | None = None,
) -> bytes:
    """Render one page of the daily equal-weight tracking performance."""
    report = build_tracking_performance_report(
        records,
        positions,
        trading_date,
        cumulative_summary=cumulative_summary,
    )
    page_count = report["page_count"]
    page_index = min(max(int(page_index), 0), page_count - 1)
    page_start = page_index * 10
    rows = report["rows"][page_start:page_start + 10]
    image = Image.new("RGB", (IMAGE_WIDTH, IMAGE_HEIGHT), "#070D1A")
    draw = ImageDraw.Draw(image)

    draw.rounded_rectangle(
        (30, 26, IMAGE_WIDTH - 30, 145),
        radius=28,
        fill="#0F172A",
        outline="#1E293B",
        width=2,
    )
    draw.text((62, 48), "DAILY TRACKING PERFORMANCE", font=_font(18, True), fill="#FBBF24")
    draw.text((62, 76), "每日追蹤績效", font=_font(39, True), fill="#F8FAFC")
    draw.text((IMAGE_WIDTH - 62, 53), report["date"], font=_font(24, True), fill="#FBBF24", anchor="ra")
    draw.text(
        (IMAGE_WIDTH - 62, 91),
        f"{report['start_date']} 分析名單起｜真實盤後 OHLC",
        font=_font(18),
        fill="#94A3B8",
        anchor="ra",
    )

    relative_label = "相對大盤" if report["excess_average"] is not None else "有效行情"
    relative_value = (
        _percent_text(report["excess_average"])
        if report["excess_average"] is not None
        else f"{report['valid_count']} 檔"
    )
    relative_color = (
        _return_color(report["excess_average"])
        if report["excess_average"] is not None
        else "#60A5FA"
    )
    summary_cards = (
        (42, "今日有損益", f"{report['tracked_count']} 檔", "#E2E8F0"),
        (296, relative_label, relative_value, relative_color),
        (550, "平均單日", _percent_text(report["daily_average"]), _return_color(report["daily_average"])),
        (804, "持有均報酬", _percent_text(report["open_average"]), _return_color(report["open_average"])),
    )
    for left, label, value, color in summary_cards:
        draw.rounded_rectangle((left, 168, left + 234, 275), radius=20, fill="#0F172A", outline="#1E293B", width=2)
        draw.text((left + 18, 184), label, font=_font(16), fill="#64748B")
        draw.text((left + 18, 218), value, font=_font(28, True), fill=color)

    headline_win_rate = (
        report["cumulative_strategy_win_rate"]
        if report["cumulative_available"]
        else report["realized_win_rate"]
    )
    realized_text = "--" if headline_win_rate is None else f"{headline_win_rate:.1f}%"
    action_text = "｜".join(
        f"{label} {report['actions'].get(action, 0)}"
        for action, label in (
            ("SIGNAL", "訊號"),
            ("WAIT_ENTRY_SESSION", "待交易日"),
            ("ENTRY", "成交"),
            ("EXECUTION_UNRESOLVED", "順序不明"),
            ("EXECUTION_DATA_GAP", "行情缺漏"),
            ("HOLD", "持有"),
            ("ENTRY_EXPIRED", "失效"),
            ("TAKE_PROFIT", "停利"),
            ("STOP_LOSS", "停損"),
        )
        if report["actions"].get(action, 0)
    ) or "本日沒有追蹤動作"
    draw.rounded_rectangle((42, 292, 1038, 372), radius=18, fill="#111827", outline="#1E293B", width=2)
    draw.text(
        (64, 307),
        _fit_text(draw, action_text, _font(16, True), 520),
        font=_font(16, True),
        fill="#CBD5E1",
    )
    draw.text(
        (1016, 307),
        (
            f"區間已結 {report['cumulative_strategy_count']} 筆｜模擬勝率 {realized_text}"
            if report["cumulative_available"]
            else f"本日已結 {report['closed_count']} 筆｜模擬勝率 {realized_text}"
        ),
        font=_font(18, True),
        fill="#60A5FA" if realized_text != "--" else "#94A3B8",
        anchor="ra",
    )
    context_parts = [
        f"未有跨日損益排除 {report['excluded_count']} 檔",
        f"待成交 {report['pending_count']}／失效 {report['expired_count']}",
    ]
    if report["unresolved_count"]:
        context_parts.append(f"OHLC 順序不明 {report['unresolved_count']}（績效排除）")
    if report["data_gap_count"]:
        context_parts.append(f"持有行情缺漏 {report['data_gap_count']}（績效排除）")
    if report["cumulative_available"]:
        context_parts.append(
            f"累積排除 {report['cumulative_excluded_count']}｜舊版另計 {report['cumulative_legacy_count']}"
        )
    if report["largest_industry"]:
        context_parts.append(
            f"最大產業 {report['largest_industry']} "
            f"{report['largest_industry_count']}/{report['industry_sample_count']} "
            f"({report['largest_industry_share']:.0f}%)"
        )
    if report["benchmark_average"] is not None:
        context_parts.append(f"大盤 {_percent_text(report['benchmark_average'])}")
    draw.text(
        (64, 340),
        _fit_text(draw, "｜".join(context_parts), _font(15), 940),
        font=_font(15),
        fill="#FACC15" if report["excluded_count"] else "#64748B",
    )

    if not rows:
        draw.rounded_rectangle((70, 430, IMAGE_WIDTH - 70, 1050), radius=36, fill="#0F172A", outline="#1E293B", width=2)
        draw.text((IMAGE_WIDTH // 2, 680), "目前沒有可顯示的追蹤紀錄", font=_font(36, True), fill="#F8FAFC", anchor="mm")
        draw.text((IMAGE_WIDTH // 2, 745), "當日新入榜尚無損益，將於下一交易日納入", font=_font(21), fill="#94A3B8", anchor="mm")
    else:
        start_y = 394
        row_height = 78
        row_gap = 8
        for index, row in enumerate(rows):
            top = start_y + index * (row_height + row_gap)
            bottom = top + row_height
            outline = "#3F2631" if (row["pnl"] or 0) >= 0 else "#17392C"
            draw.rounded_rectangle((42, top, 1038, bottom), radius=16, fill="#0F172A", outline=outline, width=2)
            stock_text = _fit_text(draw, f"{row['ticker']}  {row['name']}", _font(23, True), 275)
            draw.text((62, top + 9), stock_text, font=_font(23, True), fill="#F8FAFC")
            draw.rounded_rectangle((348, top + 8, 522, top + 38), radius=14, fill="#172033")
            action_and_strategy = f"{row['action']}·{row['strategy_label']}"
            draw.text((435, top + 23), _fit_text(draw, action_and_strategy, _font(14, True), 157), font=_font(14, True), fill="#CBD5E1", anchor="mm")
            detail_text = f"{row['entry_date']}｜進 {row['entry_text']} → 追蹤 {row['mark_text']}"
            if row["decline_diagnostic"]:
                detail_text += f"｜觀察：{row['decline_diagnostic']}"
            draw.text(
                (62, top + 48),
                _fit_text(draw, detail_text, _font(14), 490),
                font=_font(14),
                fill="#64748B",
            )

            performance_columns = (
                (
                    570,
                    "今日",
                    row["daily_price_change_text"],
                    row["daily_return_text"],
                    _return_color(row["daily_return"]),
                ),
                (
                    720,
                    "持有",
                    row["holding_price_change_text"],
                    row["pnl_text"],
                    _return_color(row["pnl"]),
                ),
            )
            for x, label, price_change, percent_change, color in performance_columns:
                draw.text((x, top + 5), label, font=_font(12), fill="#64748B")
                draw.text((x, top + 24), price_change, font=_font(16, True), fill=color)
                draw.text((x, top + 47), f"({percent_change})", font=_font(15, True), fill=color)
            draw.text((875, top + 7), "入榜校正回測", font=_font(12), fill="#64748B")
            draw.text((875, top + 26), row["backtest_win_rate_text"], font=_font(16, True), fill=row["credibility_color"])
            draw.text((875, top + 45), _fit_text(draw, row["backtest_sample_text"], _font(11), 145), font=_font(11), fill="#94A3B8")
            if row["net_pnl_amount"] is not None or row["estimated_transaction_cost"] is not None:
                net_text = f"淨 {row['net_pnl_text']}｜費 {row['estimated_cost_text'].replace('NT$', '')}"
                draw.text(
                    (875, top + 62),
                    _fit_text(draw, net_text, _font(11), 145),
                    font=_font(11),
                    fill=_return_color(row["net_pnl_amount"]),
                )

    footer_y = 1270
    draw.line((54, footer_y, IMAGE_WIDTH - 54, footer_y), fill="#1E293B", width=2)
    observation_footer = "平均績效採等權計算；跌幅標籤為價格觀察，不代表已證實原因。"
    if report["leading_decline_category"]:
        observation_footer = (
            f"跌幅觀察：{report['leading_decline_category']} "
            f"{report['leading_decline_count']}/{report['losing_count']}"
        )
        if report["hot_entry_losing_count"]:
            observation_footer += (
                f"；入榜日漲幅≥3% {report['hot_entry_losing_count']}/{report['losing_count']}"
            )
        observation_footer += "（僅觀察，非因果）"
    draw.text(
        (54, footer_y + 15),
        _fit_text(draw, observation_footer, _font(15), 770),
        font=_font(15),
        fill="#94A3B8",
    )
    draw.text(
        (IMAGE_WIDTH - 54, footer_y + 15),
        f"第 {page_index + 1} / {page_count} 頁",
        font=_font(16, True),
        fill="#60A5FA",
        anchor="ra",
    )
    strategy_footer = _tracking_strategy_footer(report)
    draw.text((54, footer_y + 46), _fit_text(draw, strategy_footer, _font(14, True), 970), font=_font(14, True), fill="#FBBF24")
    draw.text((54, footer_y + 73), "入榜校正回測勝率與後續已結模擬交易實績不同口徑，不可直接對比。", font=_font(14), fill="#94A3B8")
    draw.text((IMAGE_WIDTH - 54, footer_y + 96), "僅供研究參考", font=_font(16, True), fill="#FBBF24", anchor="ra")

    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()


def render_tracking_performance_images(
    records: Sequence[Mapping[str, Any]],
    positions: Sequence[Mapping[str, Any]],
    trading_date: str,
    *,
    cumulative_summary: Mapping[str, Any] | None = None,
) -> list[bytes]:
    """Render every tracked stock across readable ten-row Telegram pages."""
    report = build_tracking_performance_report(
        records,
        positions,
        trading_date,
        cumulative_summary=cumulative_summary,
    )
    return [
        render_tracking_performance_image(
            records,
            positions,
            trading_date,
            page_index=page_index,
            cumulative_summary=cumulative_summary,
        )
        for page_index in range(report["page_count"])
    ]


def _send_png_bytes(
    png: bytes,
    filename: str,
    caption: str,
    bot_token: Any,
    chat_id: Any,
    session: requests.Session | None,
    *,
    document: bool = False,
    before_send: Callable[[], None] | None = None,
) -> int:
    """Validate before intent; record intent immediately before the single POST.

    A callback failure propagates unchanged without making a request. Once POST
    begins, only an explicit Telegram rejection proves that retrying is safe.
    Never include request URLs, credentials, response bodies or provider errors
    in raised transport exceptions.
    """
    token = str(bot_token or "").strip()
    target_chat = str(chat_id or "").strip()
    if not token or not target_chat:
        raise DeliveryRejected("Telegram 設定缺少 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID")
    if (
        not isinstance(png, bytes) or not png.startswith(b"\x89PNG\r\n\x1a\n")
        or not isinstance(filename, str) or not filename.strip()
        or not isinstance(caption, str)
    ):
        raise DeliveryRejected("Telegram 圖片內容未通過發送前檢查")
    try:
        caption_length = len(caption.encode("utf-16-le")) // 2
        client = session if session is not None else requests.Session()
    except Exception:
        raise DeliveryRejected("Telegram 圖片發送前準備失敗") from None
    if caption_length > 1024:
        raise DeliveryRejected("Telegram 圖片說明超出發送長度")
    method, field = ("sendDocument", "document") if document else ("sendPhoto", "photo")
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = {"chat_id": target_chat, "caption": caption}
    files = {field: (filename, png, "image/png")}
    if before_send is not None:
        before_send()
    try:
        response = client.post(
            url,
            data=data,
            files=files,
            timeout=30,
        )
        payload = response.json()
    except Exception:
        raise DeliveryUncertain("Telegram 圖片收件狀態不明；請先確認是否已收件") from None
    if isinstance(payload, Mapping) and payload.get("ok") is False:
        raise DeliveryRejected("Telegram 明確拒絕本次圖片")
    result = payload.get("result") if isinstance(payload, Mapping) else None
    message_id = result.get("message_id") if isinstance(result, Mapping) else None
    status = getattr(response, "status_code", None)
    if (
        not isinstance(status, int) or isinstance(status, bool) or not 200 <= status < 300
        or not isinstance(payload, Mapping) or payload.get("ok") is not True
        or not isinstance(message_id, int) or isinstance(message_id, bool) or message_id <= 0
    ):
        raise DeliveryUncertain("Telegram 圖片缺少有效收件編號；請先確認是否已收件")
    return message_id


def _send_photo_bytes(
    png: bytes,
    filename: str,
    caption: str,
    bot_token: Any,
    chat_id: Any,
    session: requests.Session | None,
    *,
    before_send: Callable[[], None] | None = None,
) -> int:
    return _send_png_bytes(
        png, filename, caption, bot_token, chat_id, session, before_send=before_send,
    )


def _send_document_bytes(
    png: bytes,
    filename: str,
    caption: str,
    bot_token: Any,
    chat_id: Any,
    session: requests.Session | None,
    *,
    before_send: Callable[[], None] | None = None,
) -> int:
    """Send a PNG as a document so Telegram does not recompress the image."""
    return _send_png_bytes(
        png, filename, caption, bot_token, chat_id, session,
        document=True, before_send=before_send,
    )


def send_top10_photo(
    results: Sequence[Mapping[str, Any]],
    trading_date: str,
    bot_token: Any,
    chat_id: Any,
    *,
    publication_note: str = "",
    session: requests.Session | None = None,
    before_send: Callable[[], None] | None = None,
) -> int | None:
    """Render ranking, then invoke optional intent hook immediately before POST."""
    png = render_top10_image(results, trading_date)
    return _send_photo_bytes(
        png,
        f"top10-{trading_date}.png",
        f"台股每日新制可執行 Top 10｜{trading_date}\n僅納入新制現在可執行標的；舊制另見比較圖。主欄顯示舊制技術回測勝率／樣本；新制獨立累積，回測非後續實績。"
        + (f"\n{_clean_text(publication_note)[:240]}" if publication_note else ""),
        bot_token,
        chat_id,
        session,
        before_send=before_send,
    )


def send_executable_photo(
    results: Sequence[Mapping[str, Any]],
    trading_date: str,
    bot_token: Any,
    chat_id: Any,
    *,
    selected_results: Sequence[Mapping[str, Any]] | None = None,
    comparison_results: Sequence[Mapping[str, Any]] | None = None,
    publication_note: str = "",
    session: requests.Session | None = None,
    before_send: Callable[[], None] | None = None,
) -> int | None:
    """Render lossless prediction; invoke intent only after rendering/preflight."""
    comparison_mode = comparison_results is not None
    render_source = (
        comparison_results
        if comparison_results is not None
        else (selected_results if selected_results is not None else results)
    )
    rows = build_executable_display_rows(render_source, comparison=comparison_mode)
    png = render_executable_image(
        results,
        trading_date,
        selected_results=selected_results,
        comparison_results=comparison_results,
    )
    if comparison_mode:
        new_count, legacy_count, overlap_count = _comparison_version_counts(rows)
        count_text = (
            f"聯集 {len(rows)} 檔｜新制 {new_count}、舊制 {legacy_count}、重合 {overlap_count}；"
            "舊制為 9/9 入場規則，僅供比較且不納入新制自動追蹤。"
        )
        if not rows:
            count_text += "\n" + "\n".join(legacy_empty_explanation(results))
    else:
        count_text = f"共 {len(rows)} 檔" if rows else "今日無符合標的"
    return _send_document_bytes(
        png,
        f"executable-{trading_date}.png",
        f"{prediction_title(trading_date)}｜{'新舊制可執行榜｜' if comparison_mode else ''}分析日 {trading_date}\n{count_text}；"
        "主欄為舊制技術回測勝率／樣本；新制全/訓/驗繼續獨立累積，不放寬風控。回測非獲利保證。"
        + (f"\n{_clean_text(publication_note)[:240]}" if publication_note else ""),
        bot_token,
        chat_id,
        session,
        before_send=before_send,
    )


def send_tracking_performance_photo(
    records: Sequence[Mapping[str, Any]],
    positions: Sequence[Mapping[str, Any]],
    trading_date: str,
    bot_token: Any,
    chat_id: Any,
    *,
    session: requests.Session | None = None,
    cumulative_summary: Mapping[str, Any] | None = None,
    skip_page_numbers: set[int] | None = None,
    on_page_sent: Callable[[int, int | None, int], None] | None = None,
    on_page_sending: Callable[[int, int], None] | None = None,
) -> int | None:
    """Render all pages before sending; wrap each POST in intent/receipt hooks.

    ``on_page_sending(page, total)`` runs after transport preflight and before
    each unskipped page's POST. ``on_page_sent(page, message_id, total)`` runs
    only after a validated receipt. Either hook failure stops later pages.
    """
    report = build_tracking_performance_report(
        records,
        positions,
        trading_date,
        cumulative_summary=cumulative_summary,
    )
    pages = render_tracking_performance_images(
        records,
        positions,
        trading_date,
        cumulative_summary=cumulative_summary,
    )
    daily_average = _percent_text(report["daily_average"])
    skipped_pages: set[int] = set()
    for value in skip_page_numbers or set():
        try:
            page_number = int(value)
        except (TypeError, ValueError):
            continue
        if page_number > 0:
            skipped_pages.add(page_number)
    message_ids: list[int | None] = []
    for page_number, png in enumerate(pages, start=1):
        if page_number in skipped_pages:
            continue
        page_suffix = "" if len(pages) == 1 else f"-p{page_number}-of-{len(pages)}"
        message_id = _send_photo_bytes(
            png,
            f"tracking-performance-{trading_date}{page_suffix}.png",
            (
                f"每日追蹤績效｜{trading_date}｜第 {page_number}/{len(pages)} 頁\n"
                f"從 {TRACKING_PERFORMANCE_START_DATE} 分析名單起；本日有損益 {report['tracked_count']} 檔、"
                f"平均單日 {daily_average}；只採真實盤後行情；策略為模擬績效，與入榜校正回測勝率不同口徑。"
            ),
            bot_token,
            chat_id,
            session,
            before_send=(
                partial(on_page_sending, page_number, len(pages))
                if on_page_sending is not None else None
            ),
        )
        message_ids.append(message_id)
        if on_page_sent is not None:
            on_page_sent(page_number, message_id, len(pages))
    return message_ids[0] if message_ids else None
