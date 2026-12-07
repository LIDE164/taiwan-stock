"""Read-only intraday gates for a separate, frozen legacy-price watchlist.

Bars are five-minute regular-market candles labelled by their opening time.
A retest means a later candle with a low within 0.5% above the lower edge
that closes at or above the edge. The last two full 15-minute low values
must be non-decreasing, or the setup remains unconfirmed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, time, timedelta, timezone
from math import isfinite
from typing import Any, NamedTuple

TPE = timezone(timedelta(hours=8))
FIVE = timedelta(minutes=5)
RETEST_TOLERANCE = 0.005
MARKET_SHARP_DROP_PCT = -2.0


class Bar(NamedTuple):
    start: datetime
    open: float
    high: float
    low: float
    close: float


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if isfinite(n) and n > 0 else None


def _taipei(value: Any) -> datetime | None:
    try:
        d = datetime.fromisoformat(value) if isinstance(value, str) else value
        if isinstance(d, datetime) and d.tzinfo is not None and d.utcoffset() is not None:
            return d.astimezone(TPE)
    except (ValueError, OverflowError):
        pass
    return None


def _regular_bars(rows: Iterable[Mapping[str, Any]], start: datetime, end: datetime) -> list[Bar] | None:
    selected: dict[datetime, Bar] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            return None
        stamp = _taipei(row.get("timestamp"))
        if stamp is None:
            return None
        if not start <= stamp or stamp >= end:
            continue
        if (stamp - start) % FIVE != timedelta(0) or stamp in selected:
            return None
        opening, high, low, close = (_number(row.get(key)) for key in ("open", "high", "low", "close"))
        if opening is None or high is None or low is None or close is None:
            return None
        if not low <= min(opening, close) <= max(opening, close) <= high:
            return None
        selected[stamp] = Bar(stamp, opening, high, low, close)
    if len(selected) != (end - start) // FIVE:
        return None
    return [selected[stamp] for stamp in sorted(selected)]


def _lows_stabilized(bars: list[Bar]) -> bool:
    """Use exchange-aligned, complete 15m buckets; ignore the partial tail."""
    n = len(bars) - len(bars) % 3
    if n < 6:
        return False
    return min(bar.low for bar in bars[n - 3:n]) >= min(bar.low for bar in bars[n - 6:n - 3])


def _reclaimed_and_retested(bars: list[Bar], low: float, opening: float) -> bool:
    reclaimed = False
    held = False
    previous_close = opening
    for bar in bars:
        if bar.low < low:
            # A fresh penetration invalidates a previously confirmed retest.
            # It can start a new sequence if this candle closes back above,
            # but cannot also count as the later retest.
            reclaimed = False
            held = False
        if bar.close >= low and (bar.low < low or previous_close < low):
            reclaimed = True
        elif reclaimed and low <= bar.low <= low * (1 + RETEST_TOLERANCE) and bar.close >= low:
            held = True
        previous_close = bar.close
    return held


def evaluate_legacy_extension(
    row: Mapping[str, Any],
    stock_bars: Iterable[Mapping[str, Any]],
    taiex_bars: Iterable[Mapping[str, Any]],
    otc_bars: Iterable[Mapping[str, Any]],
    *,
    now: datetime,
    stock_open: Any,
    taiex_previous_close: Any,
    otc_previous_close: Any,
) -> dict[str, Any]:
    """Evaluate the three gates without mutating the row or using future bars.

    Baseline prices are the actual stock opening print and the immediately
    previous verified session closes of both indexes. The caller validates
    the official trading date and provenance of these baseline prices.
    """
    checks: dict[str, bool | None] = {"opening": None, "confirmation": None, "market": None}
    returns: dict[str, float | None] = {"taiex": None, "otc": None}
    opening = _number(stock_open)
    result: dict[str, Any] = {
        "passed": False, "reason": "invalid_session", "opening": opening,
        "price": None, "observed_at": None, "checks": checks,
        "market_returns_pct": returns,
    }
    local = _taipei(now)
    if local is None or not time(9, 5) <= local.time() < time(13, 30):
        return result
    zone = row.get("Legacy_Notice_Zone")
    if not isinstance(zone, Mapping):
        return {**result, "reason": "missing_legacy_zone"}
    low, high = _number(zone.get("Entry_Low")), _number(zone.get("Entry_High"))
    if low is None or high is None or low > high:
        return {**result, "reason": "invalid_legacy_zone"}
    if opening is None:
        return {**result, "reason": "opening_unverified"}
    checks["opening"] = opening >= low
    if not checks["opening"]:
        return {**result, "reason": "gap_below_zone"}

    start = local.replace(hour=9, minute=0, second=0, microsecond=0)
    end = local.replace(minute=local.minute // 5 * 5, second=0, microsecond=0)
    stock = _regular_bars(stock_bars, start, end)
    if not stock:
        return {**result, "reason": "stock_bars_unverified"}
    # The dedicated open and first candle must agree; no substitution by a
    # later trade if the opening candle is absent or contradictory.
    if abs(stock[0].open - opening) > max(1e-7, opening * 1e-6):
        checks["opening"] = None
        return {**result, "reason": "opening_mismatch"}
    price = stock[-1].close
    result.update(price=price, observed_at=end.isoformat())
    if not low <= price <= high:
        checks["confirmation"] = False
        return {**result, "reason": "price_outside_zone"}
    checks["confirmation"] = _reclaimed_and_retested(stock, low, opening) and _lows_stabilized(stock)
    if not checks["confirmation"]:
        return {**result, "reason": "retest_unconfirmed"}

    taiex, otc = _regular_bars(taiex_bars, start, end), _regular_bars(otc_bars, start, end)
    taiex_prev, otc_prev = _number(taiex_previous_close), _number(otc_previous_close)
    if not taiex or not otc or taiex_prev is None or otc_prev is None:
        return {**result, "reason": "benchmark_unverified"}
    returns["taiex"] = taiex_change = (taiex[-1].close / taiex_prev - 1) * 100
    returns["otc"] = otc_change = (otc[-1].close / otc_prev - 1) * 100
    if not isfinite(taiex_change) or not isfinite(otc_change):
        return {**result, "reason": "benchmark_unverified"}
    both_sharply_down = taiex_change <= MARKET_SHARP_DROP_PCT and otc_change <= MARKET_SHARP_DROP_PCT
    checks["market"] = not both_sharply_down or (_lows_stabilized(taiex) and _lows_stabilized(otc))
    if not checks["market"]:
        return {**result, "reason": "market_synchronous_selloff"}
    return {**result, "passed": True, "reason": "confirmed"}
