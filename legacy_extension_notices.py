"""Independent Telegram follow-up for the frozen legacy list."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from urllib.parse import quote
from typing import Any
import hashlib

import requests

from app_security import normalize_ticker
from legacy_extension import FIVE, TPE, evaluate_legacy_extension, _number
from legacy_extension_audit import audit_row, persist_extension_audit
from prediction_watch import notification_slot
from research_delivery import DeliveryRejected, FirestoreReportStore, deliver_report

HEADER = {"User-Agent": "Mozilla/5.0", "Referer": "https://mis.twse.com.tw/stock/index.jsp"}
CHANNELS = {"tse": "t00", "otc": "o00"}
MAX_DELAY = timedelta(minutes=20)


def _get(url, params):
    reply = requests.get(url, params=params, headers=HEADER, timeout=(4, 8))
    reply.raise_for_status()
    return reply.json()


def _market_series(payload, *, exch, now):
    """Reassemble five-minute sampled index bars from verified ordered MIS minute closes."""
    expected = CHANNELS[exch] + ".tw"
    day = now.strftime("%Y%m%d")
    if (not isinstance(payload, Mapping) or payload.get("rtmessage") != "OK"
            or payload.get("ch") != expected or payload.get("ex") != exch or payload.get("frequency") != 1):
        return [], None
    info = payload.get("infoArray")
    raw = payload.get("ohlcArray")
    if (not isinstance(raw, list) or not isinstance(info, list) or len(info) != 1
            or not isinstance(info[0], Mapping) or len(raw) > 271):
        return [], None
    meta = info[0]
    if meta.get("d") != day or meta.get("ex") != exch or meta.get("ch") != expected:
        return [], None
    prev, op = _number(meta.get("y")), _number(meta.get("o"))
    try:
        observed = datetime.fromtimestamp(int(meta["tlong"]) / 1000, TPE)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return [], None
    if not prev or not op or observed.date() != now.date() or observed > now + timedelta(seconds=15) or now - observed > MAX_DELAY:
        return [], None
    start = now.replace(hour=9, minute=0, second=0, microsecond=0)
    closes = []
    for i, item in enumerate(raw):
        stamp = start + timedelta(minutes=i + 1)
        if stamp > min(now, observed):
            break  # optional live point at the end is not a completed minute
        if not isinstance(item, Mapping) or str(item.get("t")) != str(int(stamp.timestamp()) // 100):
            return [], None
        value = _number(item.get("c"))
        if value is None:
            return [], None
        closes.append(value)
    result = []
    for i in range(0, len(closes) - 4, 5):
        values = [op if not i else closes[i - 1], *closes[i:i + 5]]
        result.append(dict(timestamp=start + timedelta(minutes=i), open=values[0],
                           high=max(values), low=min(values), close=values[-1]))
    return result, prev


def _fetch_index(exch, now):
    return _market_series(_get("https://mis.twse.com.tw/stock/api/getChartOhlc.jsp",
                              {"ch": CHANNELS[exch] + ".tw", "ex": exch}), exch=exch, now=now)


def _stock_series(payload, symbol, now):
    try:
        result = payload["chart"]["result"][0]
        meta = result["meta"]
        if (meta.get("symbol") != symbol or meta.get("exchangeTimezoneName") != "Asia/Taipei"
                or meta.get("currency") != "TWD"):
            return []
        data = result["indicators"]["quote"][0]
        stamps = result["timestamp"]
        rows = []
        for i, value in enumerate(stamps):
            ts = datetime.fromtimestamp(value, TPE)
            if ts.date() != now.date() or ts + FIVE > now or not time(9) <= ts.time() < time(13, 30):
                continue
            values = {key: _number(data[key][i]) for key in ("open", "high", "low", "close")}
            if all(v is not None for v in values.values()):
                rows.append({"timestamp": ts, **values})
        return rows
    except (KeyError, TypeError, IndexError, ValueError, OSError, OverflowError):
        return []


def _fetch_stock(ticker, market, now):
    symbol = ticker + (".TWO" if market == "otc" else ".TW")
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            series = _stock_series(_get(f"https://{host}/v8/finance/chart/" + quote(symbol, safe=""),
                                        {"range": "5d", "interval": "5m"}), symbol, now)
            if series:
                return series
        except (requests.RequestException, ValueError, TypeError, KeyError):
            continue
    return []


def _opening_quotes(tickers, now):
    found: dict[str, tuple[str, float] | None] = {}
    target = "|".join(f"{ex}_{ticker}.tw" for ex in CHANNELS for ticker in tickers)
    raw = _get("https://mis.twse.com.tw/stock/api/getStockInfo.jsp",
               {"ex_ch": target, "json": "1", "delay": "0"})
    for q in raw.get("msgArray", []):
        ex = q.get("ex")
        if ex not in CHANNELS or q.get("d") != now.strftime("%Y%m%d"):
            continue
        ticker = normalize_ticker(q.get("c"))
        value = _number(q.get("o"))
        if q.get("ch") != f"{ticker}.tw" or ticker not in tickers or value is None:
            continue
        if ticker in found:
            found[ticker] = None
        else:
            found[ticker] = (ex, value)
    return {ticker: value for ticker, value in found.items() if value is not None}


def load_extension_evidence(rows, now):
    tickers = sorted({normalize_ticker(row.get("代號")) for row in rows} - {""})
    opening = _opening_quotes(tickers, now)
    with ThreadPoolExecutor(max_workers=5) as pool:
        markets = {ex: pool.submit(_fetch_index, ex, now) for ex in CHANNELS}
        stocks = {t: pool.submit(_fetch_stock, t, ex, now) for t, (ex, _) in opening.items()}
        try:
            taiex, prev1 = markets["tse"].result()
            otc, prev2 = markets["otc"].result()
        except (requests.RequestException, ValueError, TypeError, KeyError):
            return [], None, [], None, {}, {}
        bars = {}
        for t, future in stocks.items():
            try:
                bars[t] = future.result()
            except (requests.RequestException, ValueError, TypeError, KeyError):
                bars[t] = []
    return taiex, prev1, otc, prev2, {t: value for t, (_, value) in opening.items()}, bars


def evaluate_extension_watchlist(rows, now, evidence, *, audit_rows=None):
    taiex, prev1, otc, prev2, opening, stocks = evidence
    def record(ticker, reason, verdict=None, first=None):
        if audit_rows is not None:
            audit_rows.append(audit_row(ticker, reason, verdict=verdict, first_confirmation=first))

    if not taiex or not otc or not prev1 or not prev2:
        for row in rows:
            record(normalize_ticker(row.get("代號")), "benchmark_unverified")
        return [], {"benchmark_unverified": len(rows)}
    diagnostics: dict[str, int] = defaultdict(int)
    approved = []
    for row in rows:
        ticker = normalize_ticker(row.get("代號"))
        bars = stocks.get(ticker) or []
        if not bars:
            diagnostics["stock_bars_unverified"] += 1
            record(ticker, "stock_bars_unverified")
            continue
        cutoff = min(dataset[-1]["timestamp"] + FIVE for dataset in (taiex, otc, bars))
        if now - cutoff > MAX_DELAY or cutoff > now or bars[-1]["timestamp"] + FIVE != cutoff:
            diagnostics["stale_bars"] += 1
            record(ticker, "stale_bars")
            continue
        verdict = evaluate_legacy_extension(row, bars, taiex, otc, now=cutoff,
                                            stock_open=opening.get(ticker), taiex_previous_close=prev1,
                                            otc_previous_close=prev2)
        diagnostics[verdict["reason"]] += 1
        first = None
        if audit_rows is not None and verdict["passed"]:
            point = cutoff.astimezone(TPE).replace(hour=9, minute=30)
            while point <= cutoff:
                candidate = evaluate_legacy_extension(row, bars, taiex, otc, now=point,
                                                       stock_open=opening.get(ticker), taiex_previous_close=prev1,
                                                       otc_previous_close=prev2)
                if candidate["passed"]:
                    first = point
                    break
                point += FIVE
        record(ticker, verdict["reason"], verdict, first)
        if verdict["passed"]:
            name = (" ".join(str(row.get("名稱") or "").split())[:28])
            zone = row["Legacy_Notice_Zone"]
            approved.append((ticker, name, verdict["price"], verdict["observed_at"],
                             _number(zone["Entry_Low"]), _number(zone["Entry_High"])))
    return approved, dict(diagnostics)


def _audit_market(evidence, now):
    """Record date-aligned index changes even when an earlier stock gate blocks."""
    taiex, prev1, otc, prev2, _, _ = evidence
    if not taiex or not otc:
        return {}
    cutoff = min(taiex[-1]["timestamp"], otc[-1]["timestamp"]) + FIVE
    if cutoff.astimezone(TPE).date() != now.date() or cutoff > now or now - cutoff > MAX_DELAY:
        return {}
    market: dict[str, str | float] = {"bar_at": cutoff.astimezone(TPE).isoformat()}
    for key, bars, previous in (("taiex_return_pct", taiex, prev1), ("otc_return_pct", otc, prev2)):
        close = next((_number(row["close"]) for row in reversed(bars) if row["timestamp"] + FIVE == cutoff), None)
        prior = _number(previous)
        if close is not None and prior is not None:
            market[key] = round((close / prior - 1) * 100, 4)
    return market


def send_legacy_extension(*, db, watchlist, send_text, clock, evidence_loader=load_extension_evidence):
    now = clock().astimezone(TPE)
    slot = notification_slot(now)
    if slot not in ("0900", "1000", "1100", "1200", "1300") or now.time() >= time(13, 30):
        return {"status": "outside_session"}
    day = now.date().isoformat()
    if watchlist.get("trading_date") != day:
        return {"status": "snapshot_mismatch"}
    rows = [row for row in watchlist["rows"] if "legacy" in (row.get("Execution_Versions") or ())
            and isinstance(row.get("Legacy_Notice_Zone"), Mapping)]
    observations: list[dict[str, Any]] = []
    accepted_at = None
    receipt_matches_current = False
    market: dict[str, str | float] = {}

    def finish(status, reasons=None):
        persist_extension_audit(db, day=day, slot=slot, analysis_day=watchlist["analysis_date"],
                                checked_at=now, outcome=status, rows=observations, warnings=reasons,
                                accepted_at=accepted_at, receipt_matches_current=receipt_matches_current, market=market)

    if not rows:
        finish("empty_legacy_snapshot")
        return {"status": "empty_legacy_snapshot"}
    try:
        evidence = evidence_loader(rows, now)
        approved, reasons = evaluate_extension_watchlist(rows, now, evidence, audit_rows=observations)
    except Exception:
        observations[:] = [audit_row(normalize_ticker(row.get("代號")), "evidence_request_failed") for row in rows]
        finish("evidence_request_failed")
        raise
    try:
        market = _audit_market(evidence, now)
    except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
        pass  # Diagnostics must never change the result of the existing gates.
    if not approved:
        finish("no_verified_match", reasons)
        return {"status": "no_verified_match", "reasons": reasons}

    text = f"舊制延伸名單｜{day} {slot[:2]} 時更新\n來源：{watchlist['analysis_date']} 舊制觀察區；三關通過\n"
    for ticker, name, price, timestamp, low, high in approved:
        stamp = datetime.fromisoformat(timestamp).strftime("%H:%M")
        text += f"\n{ticker} {name}｜區間 {low:g}–{high:g}｜5 分收 {price:g}（{stamp}）"
    text += "\n\n當時段觀察用，不是成交或進場保證。原舊制與正式新制名單不變。"

    def active_send(message):
        nonlocal accepted_at, receipt_matches_current
        current = clock().astimezone(TPE)
        if (current.date().isoformat() != day or notification_slot(current) != slot
                or current.time() >= time(13, 30)
                or any(current - datetime.fromisoformat(item[3]) > MAX_DELAY for item in approved)):
            raise DeliveryRejected("延伸觀察時段已過，不寄送")
        message_id = send_text(message)
        if isinstance(message_id, int) and not isinstance(message_id, bool) and message_id > 0:
            accepted_at = clock().astimezone(TPE)
            receipt_matches_current = message == text
        return message_id

    store = FirestoreReportStore(db, f"{day}_{slot}", namespace="legacy_extension_prices",
                                 format_version="legacy_extension_v1", lease_minutes=12)
    fingerprint = hashlib.sha256(f"legacy_extension_v1|{day}|{slot}".encode()).hexdigest()
    try:
        sent = deliver_report(store, [], day, build_messages=lambda: ([text], {"slot": slot, "count": len(approved)}),
                              send_text=active_send, fingerprint=fingerprint)
    except Exception:
        finish("delivery_failed_or_uncertain", reasons)
        raise
    outcome = "sent" if sent else "already_sent_or_busy"
    finish(outcome, reasons)
    return {"status": outcome, "count": len(approved)}
