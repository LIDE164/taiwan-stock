"""Read-only evidence and readiness shared by new-strategy consumers."""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, TypedDict

from app_security import normalize_ticker
from entry_readiness import (
    INSUFFICIENT_STATUS,
    LEGACY_STATUS,
    READY_STATUS,
    WAIT_PULLBACK_STATUS,
    WAIT_TRIGGER_STATUS,
    WAIT_VOLUME_STATUS,
)

_KNOWN_STATUSES = {
    INSUFFICIENT_STATUS, LEGACY_STATUS, READY_STATUS, WAIT_PULLBACK_STATUS,
    WAIT_TRIGGER_STATUS, WAIT_VOLUME_STATUS, "條件符合，待驗證",
}


class CandidateEvidence(TypedDict):
    ticker: str
    analysis_date: str | None
    price_date: str | None
    completed_bar_date: str | None
    generated_at: str | None
    price_source: str | None
    saved_score: float | None


class NewStrategyDecision(TypedDict):
    saved_status: str | None
    rule_ready: bool | None
    issue: str | None
    official_selected: bool | None
    display_only: bool


def _optional_text(value: Any) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def candidate_evidence(
    record: Mapping[str, Any], *, analysis_date: str | None, generated_at: str | None = None,
) -> CandidateEvidence:
    """Keep source dates and score separate from the new strategy decision."""
    value = record.get("Score")
    score: float | None = None
    if value is not None and not isinstance(value, bool):
        try:
            number = float(value)
            if math.isfinite(number):
                score = number
        except (TypeError, ValueError, OverflowError):
            pass
    return {
        "ticker": normalize_ticker(record.get("代號")),
        "analysis_date": analysis_date,
        "price_date": _optional_text(record.get("Data_Date")),
        "completed_bar_date": _optional_text(record.get("Price_Completed_Bar_Date")),
        "generated_at": generated_at or _optional_text(record.get("Scan_Generated_At")),
        "price_source": _optional_text(record.get("Price_Source")),
        "saved_score": score,
    }


def new_strategy_decision(
    record: Mapping[str, Any], *, for_display: bool = False,
) -> NewStrategyDecision:
    """Validate saved evidence, never infer membership or turn it into approval."""
    status = _optional_text(record.get("Entry_Status"))
    flag = record.get("Entry_Ready")
    marked_display = (
        record.get("Comparison_Display_Only") is True
        or record.get("research_only") is True
        or record.get("diagnostic_only") is True
        or record.get("Execution_Versions") == ["legacy"]
    )
    issue = None
    if marked_display:
        issue = "僅供比較、診斷或研究，不是正式新制判定"
    elif status not in _KNOWN_STATUSES or not isinstance(flag, bool) or flag != (status == READY_STATUS):
        issue = "正式判定缺漏或不一致"
    return {
        "saved_status": status,
        "rule_ready": flag if issue is None else None,
        "issue": issue,
        "official_selected": None,
        "display_only": for_display or marked_display,
    }
