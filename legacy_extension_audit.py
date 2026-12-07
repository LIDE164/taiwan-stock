"""Internal diagnostics only: failures here never affect Telegram or ranking."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import logging
import os
from typing import Any

from app_security import normalize_ticker

AUDIT_COLLECTION = "legacy_extension_audit"
SCHEMA_VERSION = "legacy_extension_audit_v1"
REASONS = frozenset({
    "invalid_session", "missing_legacy_zone", "invalid_legacy_zone", "opening_unverified",
    "gap_below_zone", "stock_bars_unverified", "opening_mismatch", "price_outside_zone",
    "retest_unconfirmed", "benchmark_unverified", "market_synchronous_selloff", "confirmed",
    "stale_bars", "evidence_request_failed",
})


def audit_row(ticker: str, reason: str, *, verdict: Mapping[str, Any] | None = None,
              first_confirmation: datetime | None = None) -> dict[str, Any]:
    verdict = verdict or {}
    checks = verdict.get("checks")
    if not isinstance(checks, Mapping):
        checks = {}
    return {
        "ticker": normalize_ticker(ticker), "reason": reason if reason in REASONS else "unknown",
        "checks": {name: checks.get(name) if isinstance(checks.get(name), bool) else None
                   for name in ("opening", "confirmation", "market")},
        "bar_at": verdict.get("observed_at") if isinstance(verdict.get("observed_at"), str) else None,
        "first_confirmed_bar_at": first_confirmation.isoformat() if first_confirmation is not None else None,
    }


def persist_extension_audit(db, *, day, slot, analysis_day, checked_at, outcome, rows,
                            warnings=None, accepted_at=None, receipt_matches_current=False, market=None):
    """Bounded per-attempt diagnostic, without storing Telegram payloads or credentials."""
    env = "github" if os.getenv("GITHUB_ACTIONS") == "true" else "windows" if os.name == "nt" else "other"
    stamp = checked_at.strftime("%H%M%S%f")
    clean_rows = []
    for raw in rows[:10]:
        row = dict(raw)
        first = row.get("first_confirmed_bar_at")
        latest = row.get("bar_at")
        for label, end, source in (
            ("confirmation_to_check_seconds", checked_at, first),
            ("bar_age_at_check_seconds", checked_at, latest),
            ("confirmation_to_accept_seconds", accepted_at if receipt_matches_current else None, first),
        ):
            try:
                gap = (end - datetime.fromisoformat(source)).total_seconds() if end and source else None
                row[label] = round(gap) if gap is not None and gap >= 0 else None
            except (ValueError, TypeError):
                row[label] = None
        clean_rows.append(row)
    try:
        db.collection(AUDIT_COLLECTION).document(f"{day}_{slot}_{env}_{stamp}").set({
            "schema": SCHEMA_VERSION, "trading_date": day, "analysis_date": analysis_day,
            "slot": slot, "runtime": env, "checked_at": checked_at, "telegram_accepted_at": accepted_at,
            "receipt_matches_current_check": receipt_matches_current,
            "outcome": outcome, "reasons": dict(warnings or {}), "rows": clean_rows,
            "market": market or {},
        })
    except Exception as exc:
        logging.warning("舊制延伸診斷未寫入（%s）；不影響原通知", type(exc).__name__)
