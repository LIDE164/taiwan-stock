"""Offline historical comparison for the legacy-extension release.

Consumes a matched saved watchlist and previously retained bars. Does not
fetch data, alter rules, evaluate fills/returns, or contact Telegram. The
hourly comparison is a planned-time simulation, not a delivery record.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time
import json
from pathlib import Path
from typing import Any

from app_security import normalize_ticker
from legacy_extension import FIVE, TPE, _number, _regular_bars, _taipei, evaluate_legacy_extension
from legacy_extension_notices import evaluate_extension_watchlist
from market_calendar import is_scheduled_session, next_scheduled_session
from prediction_watch import notification_slot

# Current cron: :05 and :20 (primary/backup); extension can only evaluate
# the opening slot after 09:30, so the only scheduled opening attempt is :35.
PLANNED_ATTEMPTS = (time(9, 35), *(time(hour, minute) for hour in range(10, 14) for minute in (5, 20)))
MODELED_WINDOW = time(13, 25)  # last completed 5-minute close before 13:30


def _date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        result = date.fromisoformat(value)
    except ValueError:
        return None
    return result if result.isoformat() == value else None


def _saved_rows(snapshot: Mapping[str, Any]) -> tuple[date, date, dict[str, Mapping[str, Any]]]:
    analysis = _date(snapshot.get("analysis_date"))
    trading = _date(snapshot.get("trading_date"))
    if (analysis is None or trading is None or is_scheduled_session(analysis) is not True
            or next_scheduled_session(analysis) != trading):
        raise ValueError("snapshot dates are not consecutive verified trading sessions")
    rows = snapshot.get("rows")
    if not isinstance(rows, list) or len(rows) > 20:
        raise ValueError("prediction snapshot rows are incomplete")
    selected: dict[str, Mapping[str, Any]] = {}
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping) or row.get("Data_Date") != analysis.isoformat():
            raise ValueError("prediction rows have mixed or unknown analysis dates")
        ticker = normalize_ticker(row.get("代號"))
        if not ticker or ticker in seen:
            raise ValueError("prediction rows have invalid or duplicate tickers")
        seen.add(ticker)
        versions = row.get("Execution_Versions")
        if isinstance(versions, (list, tuple)) and "legacy" in versions:
            selected[ticker] = row
    return analysis, trading, selected


def _stream(bars: Any) -> Sequence[Mapping[str, Any]]:
    # Empty/missing provider evidence counts as unverifiable, never no-market-risk.
    return bars if isinstance(bars, (list, tuple)) else ()


def _goal_time(day: date, value: time) -> datetime:
    return datetime.combine(day, value, TPE)


def _closed_prefix(rows: Sequence[Mapping[str, Any]], start: datetime,
                   cutoff: datetime) -> list[dict[str, Any]]:
    """Take sorted, timestamped regular-session bars available by cutoff."""
    result = []
    for row in rows:
        if not isinstance(row, Mapping):
            return []
        stamp = _taipei(row.get("timestamp"))
        if stamp is None:
            return []
        if start <= stamp and stamp + FIVE <= cutoff:
            result.append({**row, "timestamp": stamp})
    return sorted(result, key=lambda row: row["timestamp"])


def replay_legacy_extension(
    snapshot: Mapping[str, Any],
    evidence: Mapping[str, Any],
    *,
    as_of: datetime,
) -> dict[str, Any]:
    """Compare dated OHLC in-zone prints, 5m gate readiness, and scheduled readiness.

    Evidence keys: taiex_bars, otc_bars, taiex_previous_close, otc_previous_close,
    stock_bars (ticker→bars) and stock_open (ticker→actual verified session open).
    Bars use ISO/aware datetime open timestamps. Caller supplies retained,
    provenance-checked evidence; its as-of cap and per-cutoff bar closes prevent
    using later price information in an earlier evaluation.
    """
    analysis, day, rows = _saved_rows(snapshot)
    observation_time = _taipei(as_of)
    if observation_time is None or observation_time.date() != day:
        raise ValueError("replay requires an aware same-session as_of")
    start = _goal_time(day, time(9))
    end = min(observation_time, _goal_time(day, MODELED_WINDOW))
    openings, stocks = evidence.get("stock_open"), evidence.get("stock_bars")
    if not isinstance(openings, Mapping):
        openings = {}
    if not isinstance(stocks, Mapping):
        stocks = {}
    taiex = _stream(evidence.get("taiex_bars"))
    otc = _stream(evidence.get("otc_bars"))
    taiex_prev, otc_prev = evidence.get("taiex_previous_close"), evidence.get("otc_previous_close")

    summary: dict[str, dict[str, Any]] = {
        ticker: {
            "first_ohlc_in_zone_at": None,
            "first_gate_eligibility_at": None,
            "first_planned_selection_at": None,
            "selection_delay_minutes": None,
            "complete_evidence_steps": 0,
            "reason_counts": Counter(),
        }
        for ticker in rows
    }
    attempts: list[dict[str, Any]] = []
    modeled_selected_slots: set[str] = set()
    steps = 0
    step = start + FIVE
    while step <= end:
        steps += 1
        market_complete = bool(
            _number(taiex_prev) is not None and _number(otc_prev) is not None
            and _regular_bars(taiex, start, step) and _regular_bars(otc, start, step)
        )
        for ticker, row in rows.items():
            item = summary[ticker]
            bars = _stream(stocks.get(ticker))
            verified = _regular_bars(bars, start, step)
            opening = _number(openings.get(ticker))
            open_matches = bool(verified and opening is not None
                                and abs(verified[0].open - opening) <= max(1e-7, opening * 1e-6))
            zone = row.get("Legacy_Notice_Zone")
            lo = _number(zone.get("Entry_Low")) if isinstance(zone, Mapping) else None
            hi = _number(zone.get("Entry_High")) if isinstance(zone, Mapping) else None
            zone_valid = lo is not None and hi is not None and lo <= hi
            # Use the same underlying accepted stock candles. Requiring an actual
            # recorded OHLC point in the zone avoids assuming a cross-gap fill.
            if (open_matches and verified and zone_valid and lo is not None and hi is not None
                    and item["first_ohlc_in_zone_at"] is None
                    and any(lo <= value <= hi for value in verified[-1][1:])):
                item["first_ohlc_in_zone_at"] = step.isoformat()
            if verified and open_matches and market_complete and zone_valid:
                item["complete_evidence_steps"] += 1
            verdict = evaluate_legacy_extension(
                row, bars, taiex, otc, now=step, stock_open=opening,
                taiex_previous_close=taiex_prev, otc_previous_close=otc_prev,
            )
            reason = verdict["reason"]
            item["reason_counts"][reason] += 1
            if verdict["passed"]:
                if item["first_gate_eligibility_at"] is None:
                    item["first_gate_eligibility_at"] = step.isoformat()
        if step.time() in PLANNED_ATTEMPTS:
            slot = notification_slot(step)
            scheduled_result, reasons = evaluate_extension_watchlist(
                list(rows.values()), step,
                (_closed_prefix(taiex, start, step), taiex_prev,
                 _closed_prefix(otc, start, step), otc_prev, openings,
                 {ticker: _closed_prefix(_stream(stocks.get(ticker)), start, step) for ticker in rows}),
            )
            ready = [row[0] for row in scheduled_result]
            duplicate = slot in modeled_selected_slots
            selected = ready if not duplicate else []
            if slot is not None and selected:
                modeled_selected_slots.add(slot)
                for ticker in selected:
                    item = summary[ticker]
                    if item["first_planned_selection_at"] is None:
                        item["first_planned_selection_at"] = step.isoformat()
                        if item["first_gate_eligibility_at"] is not None:
                            first = datetime.fromisoformat(item["first_gate_eligibility_at"])
                            item["selection_delay_minutes"] = int((step - first).total_seconds() // 60)
            attempts.append({
                "at": step.isoformat(), "slot": slot, "eligible": ready,
                "modeled_selection": selected, "modeled_slot_already_selected": duplicate,
                "reasons": dict(reasons),
            })
        step += FIVE
    for result in summary.values():
        result["reason_counts"] = dict(result["reason_counts"])
    return {
        "analysis_date": analysis.isoformat(), "trading_date": day.isoformat(),
        "as_of": observation_time.isoformat(), "five_minute_steps": steps,
        "legacy_rows": len(rows), "tickers": summary, "planned_attempts": attempts,
        "counts": {
            "ohlc_in_zone": sum(v["first_ohlc_in_zone_at"] is not None for v in summary.values()),
            "gate_eligible": sum(v["first_gate_eligibility_at"] is not None for v in summary.values()),
            "planned_selection": sum(v["first_planned_selection_at"] is not None for v in summary.values()),
            "incomplete_evidence": sum(v["complete_evidence_steps"] != steps or steps == 0 for v in summary.values()),
        },
        "limitations": [
            "OHLC point in the frozen zone is a comparison baseline, not a confirmed entry or fill.",
            "First-gate/slot differences are modeled cadence only; price-feed latency and Telegram receipt are unknown.",
            "These are as-of chart observations, not saved timestamps of actual delivery, profits, or losses.",
        ],
        "read_only": True,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("saved_json", type=Path, help="Local JSON object with snapshot, evidence and as_of")
    args = parser.parse_args()
    with args.saved_json.open(encoding="utf-8") as source:
        data = json.load(source)
    cutoff = _taipei(data["as_of"])
    if cutoff is None:
        raise ValueError("replay requires a timezone-aware as_of")
    print(json.dumps(replay_legacy_extension(data["snapshot"], data["evidence"], as_of=cutoff),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
