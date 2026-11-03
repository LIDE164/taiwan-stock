"""Read-only, standard-library preflight for the verified trading calendar.

This checks coverage, not whether a session will actually open. It neither
downloads a replacement calendar nor changes scanner/notification state.
The horizon includes the current Taipei calendar date (day 1).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
from typing import Callable, Never, Sequence

from market_calendar import is_scheduled_session


TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")
DEFAULT_DAYS = 30
MAX_DAYS = 366


@dataclass(frozen=True)
class CalendarCoverage:
    status: str
    start_date: str
    end_date: str
    requested_days: int
    known_days: int
    covered_through: str | None
    first_unknown: str | None


def check_calendar_coverage(
    now: datetime,
    days: int = DEFAULT_DAYS,
    *,
    lookup: Callable[[date], bool | None] = is_scheduled_session,
) -> CalendarCoverage:
    """Check [Taipei today, today + days - 1], stopping at the first unknown.

    Both verified open and closed dates count as known. In particular, an
    unknown weekend or year is NOT assumed closed. Naive clocks and horizons
    outside 1..366 are rejected before consulting the calendar.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("An aware clock is required")
    if type(days) is not int or not 1 <= days <= MAX_DAYS:
        raise ValueError("Days must be an integer from 1 to 366")
    start = now.astimezone(TAIPEI).date()
    end = start + timedelta(days=days - 1)
    covered_through: str | None = None
    for offset in range(days):
        candidate = start + timedelta(days=offset)
        try:
            status = lookup(candidate)
        except Exception:
            # A failure is unknown coverage, never evidence of an open day.
            # External exception text is deliberately not retained.
            status = None
        if type(status) is not bool:
            return CalendarCoverage(
                "unknown_calendar", start.isoformat(), end.isoformat(), days,
                offset, covered_through, candidate.isoformat(),
            )
        covered_through = candidate.isoformat()
    return CalendarCoverage(
        "ok", start.isoformat(), end.isoformat(), days, days, covered_through, None,
    )


class _SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        # argparse's default includes raw user input in stderr.
        raise ValueError("Invalid arguments")


def _write_summary(result: CalendarCoverage) -> None:
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    lines = [
        "## Verified calendar coverage (read-only)",
        f"- Status: `{result.status}`",
        f"- Taipei dates, inclusive: {result.start_date} through {result.end_date}",
        f"- Known dates: {result.known_days}/{result.requested_days}",
        f"- Covered through: {result.covered_through or 'none'}",
        f"- First unknown: {result.first_unknown or 'none'}",
        "- Coverage does not verify newly announced emergency closures.",
        "- No scan, market-data update, or Telegram delivery was performed.",
        "",
    ]
    with Path(target).open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


def main(argv: Sequence[str] | None = None, *, now: datetime | None = None) -> int:
    parser = _SafeParser(description=__doc__)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help="Inclusive horizon in calendar days (1..366; default: 30)")
    try:
        args = parser.parse_args(argv)
        result = check_calendar_coverage(now if now is not None else datetime.now(TAIPEI), args.days)
    except (ValueError, TypeError, OverflowError):
        print(json.dumps({"check": "calendar_coverage", "status": "invalid_input"}))
        return 1
    print(json.dumps({"check": "calendar_coverage", **asdict(result)}, sort_keys=True))
    try:
        _write_summary(result)
    except (OSError, ValueError):
        print(json.dumps({"check": "calendar_summary", "status": "write_failed"}))
        return 1
    return 0 if result.status == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
