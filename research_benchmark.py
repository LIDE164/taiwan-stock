"""Read-only official close fallback for the independent research benchmark."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, timedelta, timezone
import math
import re
from typing import Any

import pandas as pd
import requests

from market_calendar import is_scheduled_session


TWSE_URL = "https://www.twse.com.tw/exchangeReport/FMTQIK"
HTTP_TIMEOUT = (5, 10)
TPE = timezone(timedelta(hours=8))


class ResearchBenchmarkError(ValueError):
    """Only fixed, safe messages may reach the research UI."""


def _sessions(analysis_date: str) -> list[pd.Timestamp]:
    try:
        day = date.fromisoformat(analysis_date)
    except (ValueError, TypeError):
        raise ResearchBenchmarkError("大盤研究分析日期格式無法核實") from None
    if day.isoformat() != analysis_date or is_scheduled_session(day) is not True:
        raise ResearchBenchmarkError("大盤研究分析日不是已核實交易日")
    result = []
    for _ in range(100):
        status = is_scheduled_session(day)
        if status is None:
            raise ResearchBenchmarkError("大盤研究期間交易日曆未核實")
        if status:
            result.append(pd.Timestamp(day))
        if len(result) == 21:
            return list(reversed(result))
        day -= timedelta(days=1)
    raise ResearchBenchmarkError("大盤研究期間不足 21 個已核實交易日")


def _close(value: Any) -> float:
    if isinstance(value, bool):
        raise ResearchBenchmarkError("大盤收盤指數不是有效正數")
    try:
        number = float(str(value).replace(",", ""))
    except (ValueError, TypeError, OverflowError):
        raise ResearchBenchmarkError("大盤收盤指數不是有效正數") from None
    if not math.isfinite(number) or number <= 0:
        raise ResearchBenchmarkError("大盤收盤指數不是有效正數")
    return number


def _existing_closes(history: Any, sessions: list[pd.Timestamp]) -> dict[pd.Timestamp, float]:
    if history is None or (isinstance(history, pd.DataFrame) and history.empty):
        return {}
    if not isinstance(history, pd.DataFrame) or not history.columns.is_unique:
        raise ResearchBenchmarkError("既有大盤行情格式無法核實")
    if not isinstance(history.index, pd.DatetimeIndex) or history.index.hasnans:
        raise ResearchBenchmarkError("既有大盤日期格式無法核實")
    index = history.index
    if index.tz is not None:
        index = index.tz_convert(TPE).tz_localize(None)
    frame = history.copy()
    frame.index = index.normalize()
    frame = frame.loc[frame.index.isin(sessions)]
    if not frame.index.is_unique:
        raise ResearchBenchmarkError("既有大盤同日行情重複，不能任選一筆")
    if "Close" not in frame:
        return {}
    result = {}
    for day, value in frame["Close"].items():
        if pd.isna(value):
            continue
        result[pd.Timestamp(day)] = _close(value)
    return result


def _fetch_json(month: str) -> Any:
    try:
        response = requests.get(
            TWSE_URL, params={"response": "json", "date": month}, timeout=HTTP_TIMEOUT,
            headers={"User-Agent": "taiwan-stock-research/1.0"}, allow_redirects=False,
        )
        if response.status_code != 200:
            raise ResearchBenchmarkError("官方大盤來源回應失敗")
        return response.json()
    except Exception:
        # Exceptions may contain provider URLs, proxy credentials, or response bodies.
        raise ResearchBenchmarkError("官方大盤來源暫時無法讀取") from None


def _parse_month(payload: Any, month: str, sessions: set[pd.Timestamp]) -> dict[pd.Timestamp, float]:
    if not isinstance(payload, Mapping) or payload.get("stat") != "OK":
        raise ResearchBenchmarkError("官方大盤回應狀態無法核實")
    fields, rows = payload.get("fields"), payload.get("data")
    if (not isinstance(fields, list) or not all(isinstance(field, str) for field in fields)
            or len(set(fields)) != len(fields) or "日期" not in fields or "發行量加權股價指數" not in fields
            or not isinstance(rows, list) or not rows):
        raise ResearchBenchmarkError("官方大盤欄位或資料格式無法核實")
    day_column, close_column = fields.index("日期"), fields.index("發行量加權股價指數")
    result = {}
    for row in rows:
        if not isinstance(row, list) or len(row) != len(fields):
            raise ResearchBenchmarkError("官方大盤資料列格式無法核實")
        raw_day = row[day_column]
        if not isinstance(raw_day, str) or not re.fullmatch(r"[0-9]{2,3}/[0-9]{2}/[0-9]{2}", raw_day):
            raise ResearchBenchmarkError("官方大盤民國日期格式無法核實")
        try:
            year, numbered_month, day = (int(part) for part in raw_day.split("/"))
            stamp = pd.Timestamp(date(year + 1911, numbered_month, day))
        except ValueError:
            raise ResearchBenchmarkError("官方大盤民國日期格式無法核實") from None
        if stamp.strftime("%Y%m01") != month:
            raise ResearchBenchmarkError("官方大盤資料月份與查詢不一致")
        if stamp not in sessions:
            continue
        if stamp in result:
            raise ResearchBenchmarkError("官方大盤同日資料重複，不能任選一筆")
        result[stamp] = _close(row[close_column])
    return result


def load_research_benchmark(
    history: pd.DataFrame | None,
    analysis_date: str,
    *,
    fetch_json: Callable[[str], Any] | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Return 21 dated closes; missing closes may use verified official history.

    This only reads public data, requests each required month once without
    retries, and never invents OHLCV. Conflicting existing and official closes
    fail closed instead of silently replacing a price series.
    """
    sessions = _sessions(analysis_date)
    # Pandas versions infer different datetime resolutions from Python dates.
    # Use one explicit output index contract without changing any session date.
    output_index = pd.DatetimeIndex(sessions).as_unit("ns")
    existing = _existing_closes(history, sessions)
    missing = [stamp for stamp in sessions if stamp not in existing]
    metadata: dict[str, Any] = {
        "analysis_date": analysis_date, "benchmark": "^TWII", "source": "existing_history",
        "official_months": [], "filled_dates": [], "warnings": [],
        "start_date": sessions[0].date().isoformat(), "close_count": 21,
    }
    if not missing:
        return pd.DataFrame({"Close": [existing[stamp] for stamp in sessions]}, index=output_index), metadata
    months = sorted({stamp.strftime("%Y%m01") for stamp in sessions})
    fetch = fetch_json or _fetch_json
    official = {}
    for month in months:
        try:
            payload = fetch(month)
        except Exception:
            raise ResearchBenchmarkError("官方大盤來源暫時無法讀取") from None
        official.update(_parse_month(payload, month, set(sessions)))
    if any(stamp not in official for stamp in sessions):
        raise ResearchBenchmarkError("官方大盤未涵蓋完整 21 個交易日，不能補值計算")
    for stamp, value in existing.items():
        if abs(value - official[stamp]) > 0.010000001:
            raise ResearchBenchmarkError("既有與官方大盤收盤指數不一致，停止研究而不覆蓋衝突")
    combined = [existing[stamp] if stamp in existing else official[stamp] for stamp in sessions]
    metadata.update({
        "source": "TWSE_FMTQIK_verified_close_fallback", "source_url": TWSE_URL,
        "official_months": months, "filled_dates": [stamp.date().isoformat() for stamp in missing],
        "overlap_checked_count": len(existing),
        "warnings": ["大盤缺漏日期使用官方歷史收盤指數補齊；沒有補造開高低價或成交量。"],
    })
    return pd.DataFrame({"Close": combined}, index=output_index), metadata
