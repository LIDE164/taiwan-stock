"""New-strategy conditional watchlist from a single verified saved snapshot."""
from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from backtest_reporting import BACKTEST_FIELD_MAP
from entry_readiness import (
    MIN_BACKTEST_SAMPLES,
    MIN_EXECUTION_SCORE,
    MIN_VALIDATION_SAMPLES,
    READY_STATUS,
    WAIT_ABOVE_PULLBACK_REASON,
    WAIT_PULLBACK_STATUS,
    build_entry_readiness,
)
from market_calendar import is_scheduled_session, next_scheduled_session
from new_strategy_contract import candidate_evidence, new_strategy_decision


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _count(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number >= 0 and number.is_integer() else None


def build_new_strategy_watch(
    records: Sequence[Mapping[str, Any]], analysis_date: str, *, limit: int = 10,
) -> dict[str, Any]:
    """Display near-miss names, never authorize trades or modify source rows."""
    target = next_scheduled_session(analysis_date) if is_scheduled_session(analysis_date) is True else None
    result: dict[str, Any] = {
        "analysis_date": analysis_date, "valid_on": target.isoformat() if target else None,
        "research_only": True, "execution_approved": False,
        "saved_candidates": len(records), "rows": [], "excluded": {}, "candidate_count": 0,
    }
    if target is None:
        result["excluded"] = {"分析日或下一個交易日未核實": len(records)}
        return result
    sized = [
        (candidate_evidence(row, analysis_date=analysis_date), row)
        for row in records if isinstance(row, Mapping)
    ]
    ticker_counts = Counter(meta["ticker"] for meta, _ in sized if meta["ticker"])
    excluded: Counter[str] = Counter()
    if len(records) > len(sized):
        excluded["無效候選列"] = len(records) - len(sized)
    candidates: list[dict[str, Any]] = []
    for meta, row in sized:
        ticker, score = meta["ticker"], meta["saved_score"]
        if not ticker or ticker_counts[ticker] != 1:
            excluded["代號無效或重複"] += 1
            continue
        if (
            meta["price_date"] != analysis_date
            or meta["completed_bar_date"] not in (None, analysis_date)
            or row.get("Intraday_Quote_Status") == "realtime"
        ):
            excluded["行情日期不符或非盤後快照"] += 1
            continue
        if score is None or score < MIN_EXECUTION_SCORE:
            excluded["分數未達現行門檻"] += 1
            continue
        decision = new_strategy_decision(row)
        if decision["rule_ready"] is True:
            excluded["保存判定已符合正式規則，分開顯示"] += 1
            continue
        if decision["rule_ready"] is None:
            excluded["保存判定缺漏、矛盾或為展示資料"] += 1
            continue
        if (
            row.get("Critical_Data_Ready") is not True
            or _number(row.get("Market_Return")) is None
            or _number(row.get("Data_Completeness", row.get("Confidence"))) is None
        ):
            excluded["關鍵資料缺漏或未核實"] += 1
            continue
        if row.get("Market_Regime") not in ("多頭", "震盪"):
            excluded["大盤風控未通過"] += 1
            continue

        training = _count(row.get("Backtest_Samples"))
        validation = _count(row.get("Validation_Samples"))
        if training is None or validation is None:
            excluded["樣本筆數無法核實"] += 1
            continue
        if training >= MIN_BACKTEST_SAMPLES and validation >= MIN_VALIDATION_SAMPLES:
            excluded["非樣本數不足，不進此觀察名單"] += 1
            continue

        # This copy only asks whether the existing price/risk rules would pass
        # without the historical evidence. It must never become an approval.
        observation = {key: value for key, value in row.items() if key not in BACKTEST_FIELD_MAP}
        plan = build_entry_readiness(observation)
        if plan.get("Entry_Status") == READY_STATUS:
            label = "價格已在區間，歷史證據待驗證"
        elif (
            plan.get("Entry_Status") == WAIT_PULLBACK_STATUS
            and plan.get("Entry_Plan_Type") == "pullback"
            and plan.get("Entry_Reason") == WAIT_ABOVE_PULLBACK_REASON
        ):
            check = build_entry_readiness(
                {**observation, "收盤價": plan.get("Entry_High")},
                intraday=True, baseline_plan=plan,
            )
            if check.get("Entry_Status") != READY_STATUS:
                excluded["即使回到區間，量能或風控仍未通過"] += 1
                continue
            label = "等待隔日回到原回測區"
        else:
            excluded["價格型態、量能或其餘風控未通過"] += 1
            continue

        candidates.append({
            "ticker": ticker, "name": str(row.get("名稱") or ticker), "score": score,
            "stage": label, "zone_low": plan["Entry_Low"], "zone_high": plan["Entry_High"],
            "training_samples": training,
            "validation_samples": validation,
            "saved_reason": str(row.get("Entry_Reason") or "未提供"),
            "research_only": True, "execution_approved": False,
            "official_selected": None,
        })
    candidates.sort(key=lambda row: (-row["score"], row["ticker"]))
    result["rows"] = candidates[:max(0, min(limit, 10))]
    result["candidate_count"] = len(candidates)
    result["excluded"] = dict(excluded.most_common())
    return result
