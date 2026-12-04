# scanner.py - 雲端自動掃描機器人
from local_diagnostics import install_failure_reporter, set_diagnostic_stage

if __name__ == "__main__":
    install_failure_reporter()

import firebase_admin
from firebase_admin import credentials, firestore
import yfinance as yf
from numbers import Real
import pandas as pd
import concurrent.futures
import logging
import os
import argparse
import hashlib
import json
import math
from collections.abc import Mapping
from datetime import datetime, timezone, timedelta
from typing import Any
import streamlit as st

# 引入共用核心演算法
from analysis_core import BACKTEST_LOOKBACK_DAYS, ENG_TO_TW_INDUSTRY, apply_technical_indicators, build_score_input, calculate_historical_performance
from app_security import normalize_ticker
from backtest_reporting import backtest_record_fields
from legacy_backtest import calculate_legacy_backtest
from chunked_firestore import (
    STORAGE_SCHEMA_VERSION,
    build_chunk_documents,
    load_chunked_items,
    manifest_chunk_ids,
)
from completed_daily_bar import daily_bar_complete, drop_verified_closed_placeholders, merge_completed_daily_bar
from official_scan_universe import _shares as _validated_universe_shares
from official_scan_universe import parse_tpex_daily_universe, parse_twse_daily_universe
from data_providers import fetch_financial_quality, fetch_institutional_rows, fetch_revenue_growth
from entry_readiness import build_entry_readiness
from new_strategy_contract import candidate_evidence, new_strategy_decision
from legacy_entry_readiness import build_legacy_entry_plan
from ranking_comparison import build_comparison_rows
from research_delivery import report_fingerprint
from market_http import call_with_backoff, http_get
from image_delivery import FirestoreImageStore, deliver_images
from market_calendar import is_scheduled_session
from scan_schedule import TPE, delayed_publication_note, ensure_publish_allowed, execution_metadata, scan_window
from scan_completion import completed_source_rows, complete_daily_receipts, complete_performance_receipt
from scan_state import (
    build_model_confidence,
    build_scan_quality,
    latest_trading_date,
    next_streak,
    previous_scan_state,
    scan_universe_limit,
    should_complete_candidate,
)
from scoring import get_decision_score
from top10_tracker import (
    backfill_entry_backtest_snapshots,
    build_cumulative_performance_summary,
    build_top10_history_rows,
    restore_entry_positions_from_history,
    update_positions_with_snapshots,
)
from top10_telegram import (
    TRACKING_PERFORMANCE_START_DATE,
    build_executable_display_rows,
    build_tracking_performance_report,
    send_executable_photo,
    send_top10_photo,
    send_tracking_performance_photo,
    prediction_title,
)

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

MAX_EXECUTABLES_PER_INDUSTRY = 2

def get_secret(name, default=""):
    try:
        if st.secrets and name in st.secrets:
            return st.secrets[name]
    except Exception:
        pass
    try:
        import tomllib
        secrets_path = os.path.join(".streamlit", "secrets.toml")
        if os.path.exists(secrets_path):
            with open(secrets_path, "rb") as f:
                secrets = tomllib.load(f)
                if name in secrets:
                    return secrets[name]
    except Exception:
        pass
    return os.getenv(name, default)


def init_firestore():
    try:
        firebase_admin.get_app()
        return firestore.client()
    except ValueError:
        try:
            firebase_secrets = get_secret("firebase")
            if firebase_secrets:
                firebase_admin.initialize_app(credentials.Certificate(dict(firebase_secrets)))
            elif os.getenv("K_SERVICE") or os.getenv("GOOGLE_CLOUD_PROJECT"):
                # Cloud Run uses its assigned service account through Application Default Credentials.
                firebase_admin.initialize_app()
            else:
                raise ValueError("無法讀取 firebase 金鑰設定")
            return firestore.client()
        except Exception as e:
            logging.error("Firebase 初始化失敗: %s", e)
            return None
    except Exception as e:
        logging.error("Firebase 初始化失敗: %s", e)
        return None


set_diagnostic_stage("configuration")
db = init_firestore()
FINMIND_TOKEN = get_secret("FINMIND_TOKEN")

# ENG_TO_TW_INDUSTRY 已移至 analysis_core.py 統一管理，此處直接 import

INDUSTRY_CACHE: dict[str, str] = {}
MARKET_SYMBOL_CACHE: dict[str, str] = {}
UNIVERSE_SOURCE_COUNTS: dict[str, int] = {}
DAILY_SCAN_CHUNK_COLLECTION = "daily_scan_chunks"
DAILY_SCAN_HISTORY_CHUNK_COLLECTION = "daily_scan_history_chunks"
TRACKER_CHUNK_COLLECTION = "top10_tracker_chunks"


def build_industry_cache():
    global INDUSTRY_CACHE
    logging.info("📦 正在建立全市場產業快取字典...")
    try:
        res = http_get("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", timeout=10)
        res.raise_for_status()
        if res.status_code == 200:
            for item in res.json(): INDUSTRY_CACHE[item['Code']] = item.get('Name', '')
    except Exception as e:
        logging.warning("上市名稱快取建立失敗: %s", e)
    try:
        res2 = http_get("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes", timeout=10)
        res2.raise_for_status()
        if res2.status_code == 200:
            for item in res2.json(): INDUSTRY_CACHE[item['SecuritiesCompanyCode']] = item.get('CompanyName', '')
    except Exception as e:
        logging.warning("上櫃名稱快取建立失敗: %s", e)

def get_fundamental_and_industry_data(ticker_number, current_price=0):
    base_ticker = normalize_ticker(ticker_number)
    eps_val, ind = None, "一般產業"
    eps_period = "missing"
    source_ok = False
    info = {}
    try:
        info = call_with_backoff(lambda: yf.Ticker(f"{base_ticker}.TW").info, attempts=2)
        if not info or 'industry' not in info:
            info = call_with_backoff(lambda: yf.Ticker(f"{base_ticker}.TWO").info, attempts=2)
        source_ok = bool(info)
        raw_sector = info.get("sector", "")
        if raw_sector in ENG_TO_TW_INDUSTRY: ind = ENG_TO_TW_INDUSTRY[raw_sector]
        elif info.get("industry") in ENG_TO_TW_INDUSTRY: ind = ENG_TO_TW_INDUSTRY[info.get("industry")]
        if 'trailingEps' in info and info['trailingEps'] is not None:
            eps_val = str(round(info['trailingEps'], 2))
            eps_period = "ttm"
    except Exception as e:
        logging.debug("Yahoo 基本面資料取得不完整 %s: %s", base_ticker, e)
    if ind == "一般產業" or eps_val is None:
        try:
            response = http_get(f"https://ws.cnyes.com/twstock/api/v1/company/profile/{base_ticker}", timeout=5)
            response.raise_for_status()
            res_cnyes = response.json()
            if 'data' in res_cnyes and 'categoryName' in res_cnyes['data']: ind = res_cnyes['data']['categoryName']
            if eps_val is None and res_cnyes.get("data", {}).get("eps") is not None:
                eps_val = str(round(float(res_cnyes["data"]["eps"]), 2))
                eps_period = "provider"
            source_ok = source_ok or bool(res_cnyes.get("data"))
        except Exception as e:
            logging.debug("CNYES 基本面資料取得不完整 %s: %s", base_ticker, e)
    if eps_val is not None and ind != "一般產業":
        status = "ok"
    elif source_ok:
        status = "partial"
    else:
        status = "missing"
    return {"EPS": eps_val, "EPS_Period": eps_period, "Industry": ind, "_status": status}

def is_financial_stock(stock, industry=""):
    s = normalize_ticker(stock)
    ind = str(industry).strip()
    if s.startswith("28"):
        return True
    financial_keywords = ["金融", "銀行", "保險", "金控", "證券", "期貨", "Financial"]
    return any(k in ind for k in financial_keywords)

def get_finmind_revenue(ticker, with_status=False, with_meta=False):
    payload = fetch_revenue_growth(ticker, FINMIND_TOKEN)
    if with_meta:
        return payload
    result = (payload["mom"], payload["yoy"])
    return (*result, payload["status"]) if with_status else result


def _shift_month(year: int, month: int, offset: int) -> tuple[int, int]:
    absolute = year * 12 + month - 1 + offset
    return absolute // 12, absolute % 12 + 1


def expected_revenue_period(scan_date: str) -> str:
    """Return the newest monthly-revenue period that should already be public."""
    try:
        current = datetime.strptime(str(scan_date), "%Y-%m-%d")
    except (TypeError, ValueError):
        return ""
    # Companies normally publish the prior month by the 10th. Use the 11th as
    # a conservative boundary so a release-day delay is not mislabeled stale.
    offset = -1 if current.day >= 11 else -2
    year, month = _shift_month(current.year, current.month, offset)
    return f"{year:04d}-{month:02d}"


def expected_financial_period(scan_date: str) -> str:
    """Return the latest quarter whose filing window should have elapsed."""
    try:
        current = datetime.strptime(str(scan_date), "%Y-%m-%d")
    except (TypeError, ValueError):
        return ""
    marker = (current.month, current.day)
    if marker >= (11, 15):
        return f"{current.year:04d}-Q3"
    if marker >= (8, 15):
        return f"{current.year:04d}-Q2"
    if marker >= (5, 16):
        return f"{current.year:04d}-Q1"
    if marker >= (4, 1):
        return f"{current.year - 1:04d}-Q4"
    return f"{current.year - 1:04d}-Q3"


def period_aware_status(status: Any, period: Any, expected_period: str) -> str:
    """Downgrade apparently successful provider data when its period is old."""
    normalized = str(status or "unknown").strip().lower()
    actual = str(period or "").strip()
    if normalized not in {"ok", "confirmed", "partial"}:
        return normalized
    if not actual:
        return "partial"
    if expected_period and actual < expected_period:
        return "stale"
    return normalized


def _finite_number(value: Any) -> float | None:
    try:
        parsed = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def institutional_series_for_scan(
    rows: list[Mapping[str, Any]] | None,
    expected_date: str,
) -> list[Mapping[str, Any]]:
    """Return the valid, distinct institutional rows anchored to the scan date.

    Exchange holidays mean the preceding rows need not be consecutive calendar
    dates.  They do, however, have to be real dates no later than the scan date,
    contain every reported flow component, and have the scan date as the newest
    observation.
    """
    try:
        expected = datetime.strptime(str(expected_date), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return []

    valid_rows: list[tuple[Any, Mapping[str, Any]]] = []
    seen_dates: set[str] = set()
    required_fields = ("外資(張)", "投信(張)", "自營商(張)", "單日合計(張)")
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        date_text = str(row.get("_date") or "").strip()[:10]
        try:
            trading_date = datetime.strptime(date_text, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        if trading_date > expected or date_text in seen_dates:
            continue
        if any(_finite_number(row.get(field)) is None for field in required_fields):
            continue
        seen_dates.add(date_text)
        valid_rows.append((trading_date, row))

    valid_rows.sort(key=lambda item: item[0], reverse=True)
    if not valid_rows or valid_rows[0][0] != expected:
        return []
    return [row for _, row in valid_rows]


def institutional_history_complete(
    status: Any,
    rows: list[Mapping[str, Any]] | None,
    *,
    required_days: int = 3,
) -> bool:
    """Whether the institutional series is safe to pass the execution gate."""
    return (
        str(status or "").strip().lower() in {"ok", "confirmed"}
        and len(rows or []) >= max(1, int(required_days))
    )


def _validate_universe_date(payload, code_field, expected_date):
    if not expected_date:
        return
    for item in payload:
        code = str(item.get(code_field) or "").strip()
        if len(code) != 4 or not code.isdigit() or code.startswith("0"):
            continue
        raw = str(item.get("Date") or "").strip()
        try:
            day = datetime(int(raw[:3]) + 1911, int(raw[3:5]), int(raw[5:7])).date().isoformat() if len(raw) == 7 and raw.isdigit() else ""
        except ValueError:
            day = ""
        if day != expected_date:
            raise ValueError("成交量宇宙行情日期缺失或不符")


def fetch_top_stocks(limit=500, *, expected_date=""):
    limit = max(1, min(1000, int(limit)))
    all_stocks = []
    source_errors: dict[str, str] = {}
    global INDUSTRY_CACHE, MARKET_SYMBOL_CACHE, UNIVERSE_SOURCE_COUNTS
    INDUSTRY_CACHE = {}
    MARKET_SYMBOL_CACHE = {}
    UNIVERSE_SOURCE_COUNTS = {}
    # A dated fallback is allowed only for an explicit, verified session.
    # Never infer a date from the clock or an unavailable OpenAPI response.
    if expected_date:
        try:
            valid_target = (isinstance(expected_date, str)
                            and datetime.fromisoformat(expected_date).date().isoformat() == expected_date
                            and is_scheduled_session(expected_date) is True)
        except (TypeError, ValueError):
            valid_target = False
        if not valid_target:
            raise RuntimeError("成交量宇宙預期日期不是已核實交易日，本次不取得行情")

    def read_primary(url, code_field, volume_fields):
        response = http_get(url, timeout=10)
        response.raise_for_status()
        payload = response.json()
        if (not isinstance(payload, list) or not payload
                or any(not isinstance(row, Mapping) for row in payload)):
            raise ValueError("成交量宇宙回應為空或格式錯誤")
        volume_field = next((field for field in volume_fields if any(field in row for row in payload)), "")
        if not volume_field or any(
            not str(row.get(code_field) or "").strip() or volume_field not in row for row in payload
        ):
            raise ValueError("成交量宇宙缺少必要欄位")
        _validate_universe_date(payload, code_field, expected_date)
        if expected_date:
            # Dated production scans must not silently discard malformed
            # ordinary-stock volumes before reaching the official fallback.
            for row in payload:
                code = str(row.get(code_field) or "").strip()
                if len(code) == 4 and code.isascii() and code.isdigit() and not code.startswith("0"):
                    _validated_universe_shares(row[volume_field])
        return payload

    logging.info("🔍 正在獲取上市與上櫃成交量排行...")
    try:
        try:
            twse_payload = read_primary(
                "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", "Code", ("TradeVolume",))
        except Exception:
            if not expected_date:
                raise
            # Use the same exchange's dated report after transport, HTTP, JSON,
            # schema or date failure; the strict parser still proves its date.
            logging.warning("上市 OpenAPI 暫時無法取得或驗證，嘗試官方指定日報表。")
            dated_response = http_get(
                "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
                params={"date": expected_date.replace("-", ""), "type": "ALLBUT0999", "response": "json"},
                timeout=10,
            )
            dated_response.raise_for_status()
            twse_payload = parse_twse_daily_universe(dated_response.json(), expected_date)
            _validate_universe_date(twse_payload, "Code", expected_date)
            logging.info("上市改用已核對 %s 的官方指定日成交量。", expected_date)
        for item in twse_payload:
            code = str(item.get("Code") or "").strip()
            if code:
                INDUSTRY_CACHE[code] = str(item.get("Name") or code)
        df_twse = pd.DataFrame(twse_payload)
        if not {"Code", "TradeVolume"}.issubset(df_twse.columns):
            raise ValueError("上市行情缺少必要欄位")
        df_twse['TradeVolume'] = pd.to_numeric(df_twse['TradeVolume'].astype(str).str.replace(',', '', regex=False), errors='coerce')
        df_twse['Symbol'] = df_twse['Code'].astype(str) + ".TW"
        df_twse = df_twse[df_twse['Code'].astype(str).str.match(r'^[1-9]\d{3}$')]
        df_twse = df_twse[
            df_twse['TradeVolume'].notna()
            & df_twse['TradeVolume'].map(math.isfinite)
            & (df_twse['TradeVolume'] > 0)
        ]
        if df_twse.empty:
            raise ValueError("上市行情沒有可用普通股")
        UNIVERSE_SOURCE_COUNTS["twse"] = int(len(df_twse))
        all_stocks.append(df_twse[['Code', 'TradeVolume', 'Symbol']])
    except Exception:
        logging.warning("上市成交量名單取得或驗證失敗，未使用未核實資料。")
        source_errors["twse"] = "unavailable"
    try:
        try:
            tpex_payload = read_primary(
                "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes", "SecuritiesCompanyCode",
                ("TradingShares", "TradingVolume"))
        except Exception:
            if not expected_date:
                raise
            logging.warning("上櫃 OpenAPI 暫時無法取得或驗證，嘗試官方指定日報表。")
            dated_response = http_get(
                "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes",
                params={"date": expected_date.replace("-", "/"), "response": "json"},
                timeout=10,
            )
            dated_response.raise_for_status()
            tpex_payload = parse_tpex_daily_universe(dated_response.json(), expected_date)
            _validate_universe_date(tpex_payload, "SecuritiesCompanyCode", expected_date)
            logging.info("上櫃改用已核對 %s 的官方指定日成交量。", expected_date)
        for item in tpex_payload:
            code = str(item.get("SecuritiesCompanyCode") or "").strip()
            if code:
                INDUSTRY_CACHE[code] = str(item.get("CompanyName") or code)
        df_tpex = pd.DataFrame(tpex_payload)
        tpex_volume_column = "TradingShares" if "TradingShares" in df_tpex.columns else "TradingVolume"
        df_tpex = df_tpex.rename(columns={'SecuritiesCompanyCode': 'Code', tpex_volume_column: 'TradeVolume'})
        if 'TradeVolume' not in df_tpex.columns:
            raise ValueError("櫃買行情缺少成交量欄位")
        df_tpex['TradeVolume'] = pd.to_numeric(df_tpex['TradeVolume'].astype(str).str.replace(',', '', regex=False), errors='coerce')
        df_tpex['Symbol'] = df_tpex['Code'].astype(str) + ".TWO"
        df_tpex = df_tpex[df_tpex['Code'].astype(str).str.match(r'^[1-9]\d{3}$')]
        df_tpex = df_tpex[
            df_tpex['TradeVolume'].notna()
            & df_tpex['TradeVolume'].map(math.isfinite)
            & (df_tpex['TradeVolume'] > 0)
        ]
        if df_tpex.empty:
            raise ValueError("上櫃行情沒有可用普通股")
        UNIVERSE_SOURCE_COUNTS["tpex"] = int(len(df_tpex))
        all_stocks.append(df_tpex[['Code', 'TradeVolume', 'Symbol']])
    except Exception:
        logging.warning("上櫃成交量名單取得或驗證失敗，未使用未核實資料。")
        source_errors["tpex"] = "unavailable"

    if source_errors or set(UNIVERSE_SOURCE_COUNTS) != {"twse", "tpex"}:
        missing = "、".join(sorted(source_errors or ({"twse", "tpex"} - set(UNIVERSE_SOURCE_COUNTS))))
        raise RuntimeError(f"成交量宇宙不完整（{missing}），不用單一市場產生正式榜單")

    if all_stocks:
        df_all = pd.concat(all_stocks, ignore_index=True)
        df_all['Code'] = df_all['Code'].astype(str)
        df_all = df_all[df_all['Code'].str.match(r'^[1-9]\d{3}$')]
        ranked_all = df_all.sort_values(by='TradeVolume', ascending=False).drop_duplicates('Code', keep='first')
        if len(ranked_all) < limit:
            raise RuntimeError(
                f"有效成交量股票不足（{len(ranked_all)}/{limit}），不產生不完整正式榜單"
            )
        MARKET_SYMBOL_CACHE.update(dict(zip(ranked_all['Code'], ranked_all['Symbol'])))
        ranked = ranked_all.head(limit)
        return ranked['Code'].tolist()
    return []


def fetch_top_500():
    """Compatibility wrapper for callers that still request the old fixed universe."""
    return fetch_top_stocks(500)


def build_scan_pool(ranked_tickers, limit, core_tickers=None):
    """Keep the configured universe size while guaranteeing core names are included."""
    limit = max(1, int(limit))
    raw_core = core_tickers
    if raw_core is None:
        raw_core = str(get_secret("CORE_TICKERS", "2330,2317,2454")).split(",")
    core = []
    for ticker in raw_core:
        normalized = normalize_ticker(ticker)
        if normalized and normalized not in core:
            core.append(normalized)

    pool = []
    for ticker in ranked_tickers:
        normalized = normalize_ticker(ticker)
        if normalized and normalized not in pool:
            pool.append(normalized)
        if len(pool) >= limit:
            break
    for ticker in core:
        if ticker in pool:
            continue
        if len(pool) >= limit:
            removable = next((idx for idx in range(len(pool) - 1, -1, -1) if pool[idx] not in core), None)
            if removable is None:
                continue
            pool.pop(removable)
        pool.append(ticker)
    return pool[:limit]

def recover_completed_bar(frame, symbol, expected_date, *, now=None, indicators=True):
    """Fetch a real same-source daily bar only when the long history is stale.

    No source switching, meta quote conversion, date relabeling or multi-day
    interpolation. The pure merger validates the session, seam and actions.
    """
    if frame is None or frame.empty or not expected_date:
        return frame
    observed = latest_trading_date(frame.index)
    if not observed or observed > expected_date:
        return frame
    if observed == expected_date and daily_bar_complete(frame.iloc[-1]):
        return frame
    try:
        latest = call_with_backoff(lambda: yf.Ticker(symbol).history(
            period="1d", interval="1d", auto_adjust=True, actions=True,
            keepna=True, timeout=10,
        ), attempts=2)
        result = merge_completed_daily_bar(
            frame, latest, expected_date, now=now or datetime.now(TPE),
            require_actions=symbol != "^TWII",
        )
        if indicators:
            result = apply_technical_indicators(result)
        logging.info("%s 已以 Yahoo 單日完整日 K 補取 %s 缺值，未更動歷史價格。", symbol, expected_date)
        return result
    except Exception as error:
        logging.warning("%s 最後日 K 備援未通過驗證（%s）；保留原資料日期。", symbol, type(error).__name__)
        return frame


def get_stock_data(ticker_number, *, expected_date=""):
    try:
        preferred_symbol = MARKET_SYMBOL_CACHE.get(str(ticker_number), f"{ticker_number}.TW")
        df = call_with_backoff(lambda: yf.Ticker(preferred_symbol).history(
            period="2y", auto_adjust=True, actions=True, keepna=True, timeout=10), attempts=2)
        if df.empty and preferred_symbol.endswith(".TW"):
            preferred_symbol = f"{ticker_number}.TWO"
            df = call_with_backoff(lambda: yf.Ticker(preferred_symbol).history(
                period="2y", auto_adjust=True, actions=True, keepna=True, timeout=10), attempts=2)
        if df.empty or len(df) < 20: return None
        
        df.index = pd.to_datetime(df.index.strftime('%Y-%m-%d'))
        df = df[~df.index.duplicated(keep='last')]
        df = drop_verified_closed_placeholders(df)
        df = recover_completed_bar(df, preferred_symbol, expected_date, indicators=False)
        df = df.dropna(subset=['Close'])
        return apply_technical_indicators(df)
    except Exception as e:
        logging.warning("股價資料處理失敗 %s: %s", ticker_number, e)
        return None


def fetch_stock_data_batch(tickers, chunk_size=50):
    """Fetch OHLCV in chunks; individual downloads remain the fallback path."""
    result = {}
    codes = [str(ticker) for ticker in tickers]
    for start in range(0, len(codes), chunk_size):
        chunk_codes = codes[start:start + chunk_size]
        symbols = [MARKET_SYMBOL_CACHE.get(code, f"{code}.TW") for code in chunk_codes]
        try:
            raw = call_with_backoff(lambda: yf.download(
                symbols, period="2y", group_by="ticker", auto_adjust=True,
                progress=False, threads=True, actions=True, keepna=True,
            ), attempts=2)
        except Exception as e:
            logging.warning("批次行情下載失敗（%s...）: %s", chunk_codes[0], e)
            continue
        if raw is None or raw.empty:
            continue

        for code, symbol in zip(chunk_codes, symbols):
            try:
                if isinstance(raw.columns, pd.MultiIndex):
                    if symbol in raw.columns.get_level_values(0):
                        frame = raw[symbol].copy()
                    elif symbol in raw.columns.get_level_values(1):
                        frame = raw.xs(symbol, axis=1, level=1).copy()
                    else:
                        continue
                else:
                    frame = raw.copy()
                frame = drop_verified_closed_placeholders(frame)
                # Keep the latest partial observation until the merger checks
                # its non-null fields; dropping it could hide a price conflict.
                frame = frame[frame['Close'].notna() | (frame.index == frame.index.max())]
                if len(frame) < 20:
                    continue
                frame.index = pd.to_datetime(frame.index.strftime('%Y-%m-%d'))
                frame = frame[~frame.index.duplicated(keep='last')]
                result[code] = apply_technical_indicators(frame)
            except Exception as e:
                logging.debug("批次行情解析失敗 %s: %s", code, e)
    logging.info("批次行情成功載入 %d/%d 檔。", len(result), len(codes))
    return result

# ⭐ 補上法人籌碼抓取功能
def get_institutional_trading(ticker, with_status=False, *, expected_date=""):
    rows, status = fetch_institutional_rows(ticker, FINMIND_TOKEN)
    def preserve_lots(value):
        number = _finite_number(value)
        if number is None:
            return None
        rounded = round(number, 3)
        return int(rounded) if rounded.is_integer() else rounded

    compact = [{
        "日期": str(row.get("date", ""))[-5:].replace("-", "/"),
        "外資(張)": preserve_lots(row["foreign"]),
        "投信(張)": preserve_lots(row["trust"]),
        "自營商(張)": preserve_lots(row["dealer"]),
        "單日合計(張)": preserve_lots(row["total"]),
        "_date": str(row.get("date", "")),
        "_source": row.get("source", ""),
    } for row in rows]
    latest_date = max((str(row.get("_date") or "") for row in compact), default="")
    if expected_date and latest_date != str(expected_date):
        status = "stale" if compact else status
    return (compact, status) if with_status else compact


def build_institutional_risk_snapshot(rows):
    """Summarize reported recent flows without replacing missing values with zero."""
    recent = [row for row in (rows or []) if isinstance(row, Mapping)][:3]

    def reported_number(row, key):
        value = row.get(key)
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(str(value).replace(",", ""))
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    sell_streak = 0
    for row in recent:
        total = reported_number(row, "單日合計(張)")
        if total is None or total >= 0:
            break
        sell_streak += 1

    foreign_values = [reported_number(row, "外資(張)") for row in recent]
    trust_values = [reported_number(row, "投信(張)") for row in recent]
    foreign_net = sum(foreign_values) if recent and all(value is not None for value in foreign_values) else None
    trust_net = sum(trust_values) if recent and all(value is not None for value in trust_values) else None
    return {
        "Institutional_Sell_Streak": sell_streak if recent else None,
        "Foreign_Net": round(float(foreign_net), 2) if foreign_net is not None else None,
        "Trust_Net": round(float(trust_net), 2) if trust_net is not None else None,
    }

# ⭐ 補上歷史勝率簡易精算器
def calc_winrate(df_slice):
    return calculate_historical_performance(df_slice, 1.5, 1.0, lookback_days=BACKTEST_LOOKBACK_DAYS)


def build_mini_kbars(frame, limit=30):
    """Serialize authentic recent OHLC bars for compact prediction-image charts."""
    if frame is None or not isinstance(frame, pd.DataFrame) or frame.empty:
        return []
    bars = []
    for index, row in frame.tail(max(1, int(limit))).iterrows():
        try:
            open_price = float(row["Open"])
            high_price = float(row["High"])
            low_price = float(row["Low"])
            close_price = float(row["Close"])
        except (KeyError, TypeError, ValueError):
            continue
        values = (open_price, high_price, low_price, close_price)
        if not all(pd.notna(value) and 0 < value < float("inf") for value in values):
            continue
        if high_price < max(open_price, close_price) or low_price > min(open_price, close_price):
            continue
        bars.append({
            "date": pd.Timestamp(index).strftime("%Y-%m-%d"),
            "open": round(open_price, 4),
            "high": round(high_price, 4),
            "low": round(low_price, 4),
            "close": round(close_price, 4),
        })
    return bars

def should_run_postclose_scan(now_tpe=None):
    """Include bounded pre-open recovery, never ordinary intraday publishing."""
    return scan_window(now_tpe or datetime.now(TPE)) is not None


def _completed_late_backup_rows(now):
    """Read-only completed-backup check, before fetching fallible fresh quotes."""
    if db is None:
        return None
    try:
        manifest = _load_daily_scan_doc()
        snapshot = db.collection("system_locks").document("daily_scan").get()
        lock = snapshot.to_dict() if snapshot.exists else {}
        rows = completed_source_rows(manifest, lock, now)
        if rows is None:
            return None
        if manifest.get("content_hash") is not None and manifest["content_hash"] != _records_content_hash(rows):
            return None
        day = manifest["scan_date"]
        receipts = {}
        for kind in ("daily_top10", "daily_executable", "daily_tracking_performance", "daily_research"):
            snapshot = db.collection("notifications").document(f"{kind}_{day}").get()
            receipts[kind] = snapshot.to_dict() if snapshot.exists else {}
        # Same-date receipts may belong to a superseded forced rescan. The
        # research fingerprint binds successful delivery to the entire current
        # saved population and report version, without any market-data fetch.
        research = receipts["daily_research"]
        if not isinstance(research, Mapping) or research.get("fingerprint") != report_fingerprint(rows, day):
            return None
        performance_is_empty = False
        if not complete_performance_receipt(receipts["daily_tracking_performance"], day):
            history = db.collection("top10_tracking_history").document(day).get()
            history_document = history.to_dict() if history.exists else None
            history_data = (history_document.get("data", history_document)
                            if isinstance(history_document, Mapping) else None)
            tracker = db.collection("market_data").document("top10_tracker").get()
            tracker_document = tracker.to_dict() if tracker.exists else None
            tracker_data = (tracker_document.get("data", tracker_document)
                            if isinstance(tracker_document, Mapping) else None)
            latest_date = tracker_data.get("latest_date") if isinstance(tracker_data, Mapping) else None
            if (not isinstance(history_data, Mapping) or history_data.get("date") != day
                    or not isinstance(history_data.get("records"), list)
                    or not isinstance(latest_date, str) or latest_date < day
                    or is_scheduled_session(latest_date) is not True):
                return None
            records, positions, cumulative = _load_tracking_performance_data(day)
            report = build_tracking_performance_report(records, positions, day, cumulative_summary=cumulative)
            count = report.get("tracked_count")
            performance_is_empty = isinstance(count, int) and not isinstance(count, bool) and count == 0
        return rows if complete_daily_receipts(receipts, day, performance_is_empty=performance_is_empty) else None
    except Exception:
        # Missing, ambiguous or inaccessible state is not evidence of delivery.
        return None


def _load_daily_scan_doc():
    if db is None:
        return {}
    try:
        snapshot = db.collection("market_data").document("daily_scan").get()
        payload = (snapshot.to_dict() or {}) if snapshot.exists else {}
        if payload:
            payload["data"] = load_chunked_items(
                db,
                payload,
                collection_name=DAILY_SCAN_CHUNK_COLLECTION,
                ids_key="chunk_ids",
                legacy_key="data",
            )
        return payload
    except Exception as e:
        logging.error("讀取既有掃描資料失敗: %s", e)
        raise RuntimeError("無法讀取既有 daily_scan，已中止以避免破壞排名與連續天數") from e


def _stage_chunk_documents(batch, collection_name, documents, old_ids=()):
    """Stage chunk replacement in the same batch as its manifest."""
    collection = db.collection(collection_name)
    new_ids = []
    for document_id, payload in documents:
        batch.set(collection.document(document_id), payload)
        new_ids.append(document_id)
    for stale_id in set(old_ids) - set(new_ids):
        batch.delete(collection.document(stale_id))
    return new_ids


def _records_content_hash(records):
    encoded = json.dumps(records, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _write_daily_scan_doc(scan_results, *, scan_date, scan_limit, universe_size, scan_profile, previous=None,
                          execution=None, publish_guard=None):
    documents = build_chunk_documents(
        scan_results,
        prefix="daily_scan",
        version=str(scan_date),
    )
    history_documents = build_chunk_documents(
        scan_results,
        prefix="daily_scan_history",
        version=str(scan_date),
    )
    previous = previous if isinstance(previous, Mapping) else {}
    old_ids = manifest_chunk_ids(previous, "chunk_ids") if int(previous.get("storage_schema") or 1) >= 2 else []
    batch = db.batch()
    chunk_ids = _stage_chunk_documents(batch, DAILY_SCAN_CHUNK_COLLECTION, documents, old_ids)
    history_chunk_ids = _stage_chunk_documents(
        batch,
        DAILY_SCAN_HISTORY_CHUNK_COLLECTION,
        history_documents,
    )
    manifest = {
        "storage_schema": STORAGE_SCHEMA_VERSION,
        "chunk_collection": DAILY_SCAN_CHUNK_COLLECTION,
        "chunk_ids": chunk_ids,
        "record_count": len(scan_results),
        "content_hash": _records_content_hash(scan_results),
        "scan_date": str(scan_date),
        "scan_limit": int(scan_limit),
        "universe_size": int(universe_size),
        "universe_sources": dict(UNIVERSE_SOURCE_COUNTS),
        "scan_profile": str(scan_profile),
        "update_time": firestore.SERVER_TIMESTAMP,
        **(execution or {}),
    }
    batch.set(db.collection("market_data").document("daily_scan"), manifest)
    batch.set(db.collection("daily_scan_history").document(str(scan_date)), {
        "storage_schema": STORAGE_SCHEMA_VERSION,
        "chunk_collection": DAILY_SCAN_HISTORY_CHUNK_COLLECTION,
        "chunk_ids": history_chunk_ids,
        "record_count": len(scan_results),
        "content_hash": manifest["content_hash"],
        "scan_date": str(scan_date),
        "scan_limit": int(scan_limit),
        "universe_size": int(universe_size),
        "universe_sources": dict(UNIVERSE_SOURCE_COUNTS),
        "scan_profile": str(scan_profile),
        "snapshot_scope": "point_in_time_full_scan",
        "update_time": firestore.SERVER_TIMESTAMP,
        **(execution or {}),
    })
    if publish_guard is not None:
        publish_guard()
    batch.commit()


def _acquire_scan_lease(trading_date, force=False, lease_minutes=45):
    """Acquire a Firestore-backed lease so scheduled jobs cannot overlap."""
    if db is None:
        return True
    # Reuse one document instead of accumulating one lock document per day.
    lock_ref = db.collection("system_locks").document("daily_scan")
    now_utc = datetime.now(timezone.utc)
    expires_at = now_utc + timedelta(minutes=lease_minutes)

    try:
        transaction = db.transaction()

        @firestore.transactional
        def acquire(transaction):
            snapshot = lock_ref.get(transaction=transaction)
            if snapshot.exists:
                payload = snapshot.to_dict() or {}
                status = payload.get("status")
                previous_expiry = payload.get("expires_at")
                if isinstance(previous_expiry, datetime):
                    if previous_expiry.tzinfo is None:
                        previous_expiry = previous_expiry.replace(tzinfo=timezone.utc)
                    if status == "running" and previous_expiry > now_utc:
                        return False
                if status == "completed" and payload.get("trading_date") == trading_date and not force:
                    return False
            transaction.set(lock_ref, {
                "status": "running",
                "trading_date": trading_date,
                "started_at": firestore.SERVER_TIMESTAMP,
                "expires_at": expires_at,
            })
            return True

        return bool(acquire(transaction))
    except Exception as e:
        logging.error("取得掃描鎖失敗，為避免重複掃描本次中止: %s", e)
        raise RuntimeError("無法取得 Firestore 掃描鎖") from e


def _finish_scan_lease(trading_date, status, result_count=0, error=""):
    if db is None:
        return
    try:
        safe_error = type(error).__name__ if isinstance(error, BaseException) else ""
        db.collection("system_locks").document("daily_scan").set({
            "status": status,
            "trading_date": trading_date,
            "result_count": int(result_count),
            # Keep credentials, URLs, and provider payloads out of Firestore.
            "error": safe_error,
            "finished_at": firestore.SERVER_TIMESTAMP,
        }, merge=True)
    except Exception as e:
        logging.error("更新掃描鎖狀態失敗（%s）", type(e).__name__)
        if status == "completed":
            raise RuntimeError("無法確認完整掃描已標記完成，停止正式通知") from None


def _telegram_credentials() -> tuple[Any, Any]:
    nested = get_secret("telegram", {})
    nested = nested if isinstance(nested, Mapping) else {}
    token = (
        get_secret("TELEGRAM_BOT_TOKEN")
        or get_secret("TELEGRAM_TOKEN")
        or nested.get("bot_token")
        or nested.get("token")
    )
    chat_id = (
        get_secret("TELEGRAM_CHAT_ID")
        or get_secret("TELEGRAM_USER_ID")
        or nested.get("chat_id")
    )
    return token, chat_id


def _benchmark_date(value: Any) -> str:
    text = str(value or "")
    try:
        return datetime.strptime(text, "%Y-%m-%d").date().isoformat() if len(text) == 10 else ""
    except ValueError:
        return ""


def _load_saved_benchmarks(trading_date: str) -> list[dict[str, Any]]:
    """Read a bounded set of already persisted index observations, never infer sessions."""
    if db is None:
        return []
    document = db.collection("market_data").document("top10_tracker").get()
    if not document.exists:
        return []
    raw = document.to_dict() or {}
    payload = raw.get("data", raw)
    if not isinstance(payload, Mapping):
        raise RuntimeError("已保存大盤資料格式錯誤")
    saved: list[dict[str, Any]] = []

    def append_context(context: Any, expected_date: str, source: str) -> None:
        if not context:
            return
        if not isinstance(context, Mapping) or context.get("date") != expected_date:
            raise RuntimeError("已保存大盤資料與文件日期不一致")
        if context.get("symbol") != "TAIEX":
            raise RuntimeError("已保存大盤資料不是 TAIEX")
        saved.append(dict(context, source=source))

    latest_date = _benchmark_date(payload.get("latest_date"))
    if latest_date and latest_date < trading_date:
        append_context(payload.get("latest_benchmark"), latest_date, "market_data/top10_tracker")
    history_dates = payload.get("history_dates", [])
    if not isinstance(history_dates, list):
        raise RuntimeError("已保存大盤歷史日期格式錯誤")
    dates = sorted({
        text for item in history_dates
        if (text := _benchmark_date(item)) and text < trading_date
    }, reverse=True)[:4]
    for day in dates:
        history = db.collection("top10_tracking_history").document(day).get()
        if not history.exists:
            continue
        raw_history = history.to_dict() or {}
        history_payload = raw_history.get("data", raw_history)
        if not isinstance(history_payload, Mapping) or history_payload.get("date") != day:
            raise RuntimeError("已保存大盤歷史文件日期不一致")
        append_context(history_payload.get("benchmark"), day, f"top10_tracking_history/{day}")
    return saved


def reconcile_benchmark_history(
    frame: pd.DataFrame, saved_benchmarks: list[dict[str, Any]],
) -> pd.DataFrame:
    """Restore missing real Open/Close observations; never synthesize full OHLC bars."""
    if frame.empty or "Close" not in frame.columns:
        raise ValueError("大盤行情缺少收盤價")
    result = frame.copy(deep=True)
    try:
        dates = [_benchmark_date(pd.Timestamp(item).date().isoformat()) for item in result.index]
    except (ValueError, TypeError):
        raise ValueError("大盤行情日期無法辨識") from None
    if not all(dates) or dates != sorted(set(dates)):
        raise ValueError("大盤行情日期必須依序且不能重複")
    first_date, trading_date = dates[0], dates[-1]
    positions = dict(zip(dates, result.index))
    restored: list[dict[str, str]] = []
    for context in saved_benchmarks:
        day = _benchmark_date(context.get("date"))
        if not day or context.get("symbol") != "TAIEX":
            raise ValueError("已保存大盤日期或代號無效")
        # Prior observations cannot replace the current bar or extend the provider window.
        if day < first_date or day >= trading_date:
            continue
        try:
            close, open_price = float(context["close"]), float(context["open"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("已保存大盤價位不完整") from None
        if not all(math.isfinite(value) and value > 0 for value in (close, open_price)):
            raise ValueError("已保存大盤價位無效")
        if day in positions:
            provider = result.loc[positions[day]]
            missing = {}
            # keepna=True may retain a real session as an empty row. Restore
            # only its missing Open/Close, while checking every present price
            # before filling either field. Other OHLCV columns stay untouched.
            for key, value in (("Close", close), ("Open", open_price)):
                if key not in provider:
                    raise ValueError(f"大盤 {day} 既有與保存價位不一致，本次不寫入")
                observed = provider[key]
                if observed is None or (isinstance(observed, Real) and math.isnan(observed)):
                    missing[key] = value
                    continue
                try:
                    observed_price = float(observed)
                except (TypeError, ValueError):
                    raise ValueError(f"大盤 {day} 既有與保存價位不一致，本次不寫入") from None
                # Saved contexts use two decimals; permit rounding only.
                # Inf, numeric-looking NaN strings and nonpositive values are
                # invalid observations, not missing values eligible for repair.
                if (not math.isfinite(observed_price) or observed_price <= 0
                        or abs(observed_price - value) > 0.011):
                    raise ValueError(f"大盤 {day} 既有與保存價位不一致，本次不寫入")
            for key, value in missing.items():
                result.loc[positions[day], key] = value
            if missing:
                restored.append({"date": day, "source": str(context.get("source") or "saved_benchmark")})
            continue
        stamp = pd.Timestamp(day)
        if isinstance(result.index, pd.DatetimeIndex) and result.index.tz is not None:
            stamp = stamp.tz_localize(result.index.tz)
        # All other columns remain NaN: saved contexts do not prove High/Low/Volume.
        result.loc[stamp, ["Open", "Close"]] = [open_price, close]
        positions[day] = stamp
        restored.append({"date": day, "source": str(context.get("source") or "saved_benchmark")})
    result = result.sort_index()
    result["MA20"] = result["Close"].rolling(20).mean()
    result["MA60"] = result["Close"].rolling(60).mean()
    result.attrs["restored_benchmark_observations"] = restored
    return result


def build_benchmark_context(frame: pd.DataFrame | None) -> dict[str, Any]:
    """Build same-day TAIEX context without inventing values when data is missing."""
    if frame is None or len(frame) < 2 or "Close" not in frame.columns:
        return {}
    try:
        close = float(frame["Close"].iloc[-1])
        previous_close = float(frame["Close"].iloc[-2])
        open_price = float(frame["Open"].iloc[-1]) if "Open" in frame.columns else close
        ma20 = float(frame["MA20"].iloc[-1]) if "MA20" in frame.columns else float(frame["Close"].tail(20).mean())
        ma60 = float(frame["MA60"].iloc[-1]) if "MA60" in frame.columns else float(frame["Close"].tail(60).mean())
    except (TypeError, ValueError, IndexError):
        return {}
    if not all(math.isfinite(value) and value > 0 for value in (close, previous_close, open_price, ma20, ma60)):
        return {}
    if close >= ma20 and close >= ma60:
        regime = "多頭"
    elif close < ma20 and close < ma60:
        regime = "空頭"
    else:
        regime = "震盪"
    context = {
        "symbol": "TAIEX",
        "date": latest_trading_date(frame.index),
        "previous_trading_date": latest_trading_date(frame.index[:-1]),
        "close": round(close, 2),
        "previous_close": round(previous_close, 2),
        "open": round(open_price, 2),
        "opening_gap_pct": round((open_price / previous_close - 1) * 100, 2),
        "daily_return_pct": round((close / previous_close - 1) * 100, 2),
        "ma20": round(ma20, 2),
        "ma60": round(ma60, 2),
        "regime": regime,
    }
    restored = frame.attrs.get("restored_benchmark_observations")
    if frame.attrs.get("completed_daily_bar_date"):
        context["source"] = "Yahoo ^TWII history + verified daily bar"
        context["completed_daily_bar_date"] = frame.attrs["completed_daily_bar_date"]
    if restored:
        context["source"] = str(context.get("source") or "Yahoo ^TWII") + " + saved benchmark observations"
        context["restored_observations"] = restored
    if frame.attrs.get("ignored_closed_session_dates"):
        context["ignored_closed_session_dates"] = list(frame.attrs["ignored_closed_session_dates"])
    return context


def _top10_notification_fingerprint(top10_results, trading_date):
    payload = {
        "date": str(trading_date),
        "rows": build_top10_history_rows(top10_results[:10]),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def select_executable_top10(scan_results):
    """Select up to ten executable names with a bounded industry concentration."""
    # Only this production selector assigns official membership. The legacy
    # comparison continues to receive the original scan rows.
    selected: list[dict[str, Any]] = []
    industry_counts: dict[str, int] = {}
    by_ticker: dict[str, Mapping[str, Any]] = {}
    conflicts: set[str] = set()
    for record in scan_results:
        if not isinstance(record, Mapping):
            continue
        ticker = normalize_ticker(record.get("代號"))
        if not ticker:
            continue
        if ticker not in by_ticker:
            by_ticker[ticker] = record
        elif record != by_ticker[ticker]:
            conflicts.add(ticker)
    for ticker, record in by_ticker.items():
        decision = new_strategy_decision(record)
        if ticker in conflicts or decision["rule_ready"] is not True:
            continue
        row = dict(record)
        industry = str(row.get("產業") or "").strip()
        if industry and industry != "一般產業":
            if industry_counts.get(industry, 0) >= MAX_EXECUTABLES_PER_INDUSTRY:
                continue
            industry_counts[industry] = industry_counts.get(industry, 0) + 1
        original_rank = row.get("Overall_Rank", row.get("Rank"))
        if original_rank is not None:
            row["Overall_Rank"] = original_rank
        row["Rank"] = len(selected) + 1
        decision["official_selected"] = True
        # The scanner's analysis day is the date of the verified source bar.
        row["candidate_evidence"] = candidate_evidence(row, analysis_date=row.get("Data_Date"))
        row["new_strategy_decision"] = decision
        selected.append(row)
        if len(selected) == 10:
            break
    return selected


def scan_ranking_key(record):
    """Resolve saturated score ties with validation evidence, not same-day chasing."""
    def number(key, default=0.0):
        try:
            value = float(record.get(key, default))
            return value if math.isfinite(value) else float(default)
        except (TypeError, ValueError):
            return float(default)

    samples = max(0, int(number("Validation_Samples")))
    validation_rate = number("Validation_WinRate", -1.0) if samples else -1.0
    return (
        number("Score"),
        validation_rate,
        min(samples, 60),
        number("Model_Confidence", -1.0),
        number("Confidence"),
        -abs(number("BIAS")),
        -max(number("漲跌幅"), 0.0),
    )


def stock_frame_matches_scan_date(frame, scan_date):
    """Reject stale per-stock frames so every saved row has one market date."""
    return bool(
        frame is not None
        and len(frame) >= 2
        and latest_trading_date(frame.index) == str(scan_date)
        and daily_bar_complete(frame.iloc[-1])
    )


def send_daily_top10_notification(scan_results, trading_date, *, resend=False):
    """Send the executable Top-10 once per distinct daily ranking."""
    if db is None:
        raise RuntimeError("Firestore 未初始化，無法確認 Telegram 通知狀態")
    top10 = select_executable_top10(scan_results)
    fingerprint = _top10_notification_fingerprint(top10, trading_date)
    def send_pages(skip, before_page, after_page):
        token, chat_id = _telegram_credentials()
        note = delayed_publication_note(scan_results, str(trading_date), now=datetime.now(TPE))
        note_kwargs: dict[str, Any] = {"publication_note": note} if note else {}
        message_id = send_top10_photo(top10, trading_date, token, chat_id,
                                     before_send=lambda: before_page(1, 1), **note_kwargs)
        after_page(1, message_id, 1)

    sent = deliver_images(
        FirestoreImageStore(db, "daily_top10", trading_date), fingerprint,
        page_count=1, send_pages=send_pages, resend=resend,
        metadata={"ranking_count": len(top10), "ranking_type": "executable"},
    )
    logging.info("%s 可執行 Top10 圖片：%s（%d 檔）。", trading_date, "已送達" if sent else "已送達或其他工作寄送中", len(top10))
    return sent


def send_daily_executable_notification(scan_results, trading_date, *, resend=False):
    """Send the second daily image, including an honest empty state when no name qualifies."""
    if db is None:
        raise RuntimeError("Firestore 未初始化，無法確認 Telegram 通知狀態")
    selected_top10 = select_executable_top10(scan_results)
    comparison_results = build_comparison_rows(scan_results)
    executable_rows = build_executable_display_rows(comparison_results, comparison=True)
    fingerprint_payload = {"date": str(trading_date), "format": "new_legacy_grouped_metrics_v3",
                           "title": prediction_title(trading_date), "rows": executable_rows}
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    def send_pages(skip, before_page, after_page):
        token, chat_id = _telegram_credentials()
        note = delayed_publication_note(scan_results, str(trading_date), now=datetime.now(TPE))
        note_kwargs: dict[str, Any] = {"publication_note": note} if note else {}
        message_id = send_executable_photo(
            scan_results,
            trading_date,
            token,
            chat_id,
            selected_results=selected_top10,
            comparison_results=comparison_results,
            before_send=lambda: before_page(1, 1),
            **note_kwargs,
        )
        after_page(1, message_id, 1)

    sent = deliver_images(
        FirestoreImageStore(db, "daily_executable", trading_date), fingerprint,
        page_count=1, send_pages=send_pages, resend=resend,
        metadata={"executable_count": len(selected_top10), "comparison_count": len(executable_rows),
                  "legacy_count": sum("legacy" in row["Execution_Versions"] for row in comparison_results),
                  "ranking_type": "new_legacy_comparison"},
    )
    logging.info("%s 新舊制比較圖片：%s（%d 檔）。", trading_date, "已送達" if sent else "已送達或其他工作寄送中", len(executable_rows))
    return sent


def _load_tracking_performance_data(trading_date):
    history_snapshot = db.collection("top10_tracking_history").document(str(trading_date)).get()
    history_document = (history_snapshot.to_dict() or {}) if history_snapshot.exists else {}
    history_payload = history_document.get("data", history_document)
    records = history_payload.get("records", []) if isinstance(history_payload, Mapping) else []
    cumulative_performance = (
        history_payload.get("cumulative_performance", {})
        if isinstance(history_payload, Mapping)
        else {}
    )

    tracker_snapshot = db.collection("market_data").document("top10_tracker").get()
    tracker_document = (tracker_snapshot.to_dict() or {}) if tracker_snapshot.exists else {}
    tracker_payload = tracker_document.get("data", tracker_document)
    positions = load_chunked_items(
        db,
        tracker_payload if isinstance(tracker_payload, Mapping) else {},
        collection_name=TRACKER_CHUNK_COLLECTION,
        ids_key="position_chunk_ids",
        legacy_key="positions",
    )
    date_text = str(trading_date)

    def in_tracking_window(row):
        origin_date = str(row.get("signal_date") or row.get("entry_date") or "").strip()
        return TRACKING_PERFORMANCE_START_DATE <= origin_date <= date_text

    return (
        [row for row in records if isinstance(row, Mapping) and in_tracking_window(row)],
        [row for row in positions if isinstance(row, Mapping) and in_tracking_window(row)],
        cumulative_performance if isinstance(cumulative_performance, Mapping) else {},
    )


def send_daily_tracking_performance_notification(trading_date, *, resend=False):
    """Send all truthful tracking-performance image pages from the requested start date."""
    date_text = str(trading_date)
    if date_text < TRACKING_PERFORMANCE_START_DATE:
        logging.info("%s 早於追蹤績效圖片啟用日 %s，本次略過。", date_text, TRACKING_PERFORMANCE_START_DATE)
        return False
    if db is None:
        raise RuntimeError("Firestore 未初始化，無法讀取每日追蹤績效")

    records, positions, cumulative_performance = _load_tracking_performance_data(date_text)
    report = build_tracking_performance_report(
        records,
        positions,
        date_text,
        cumulative_summary=cumulative_performance,
    )
    if report["tracked_count"] == 0:
        logging.info("%s 尚無已產生盤後損益的追蹤股票，本次不發送空白績效圖。", date_text)
        return False
    fingerprint_payload = {
        "date": date_text,
        "report": report,
    }
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    def send_pages(skip, before_page, after_page):
        token, chat_id = _telegram_credentials()
        send_tracking_performance_photo(
            records,
            positions,
            date_text,
            token,
            chat_id,
            cumulative_summary=cumulative_performance,
            skip_page_numbers=skip,
            on_page_sending=before_page,
            on_page_sent=after_page,
        )

    sent = deliver_images(
        FirestoreImageStore(db, "daily_tracking_performance", date_text), fingerprint,
        page_count=report["page_count"], send_pages=send_pages, resend=resend,
        metadata={"tracked_count": report["tracked_count"], "valid_count": report["valid_count"],
                  "missing_count": report["missing_count"]},
    )
    logging.info(
        "%s 每日追蹤績效圖片：%s（追蹤 %d 檔，%d 張）。",
        date_text, "已送達" if sent else "已送達或其他工作寄送中",
        report["tracked_count"], report["page_count"],
    )
    return sent


def send_daily_research_notification(scan_results, trading_date, *, resend=False):
    """Add a separate six-part report; never change execution/tracking state."""
    from daily_research_report import build_daily_research_report, format_research_messages
    from research_delivery import FirestoreReportStore, deliver_report, telegram_send_text
    from research_news import fetch_company_events

    if db is None:
        raise RuntimeError("Firestore 未初始化，無法確認研究通知狀態")
    lock = db.collection("system_locks").document("daily_scan").get()
    lock_data = lock.to_dict() or {} if lock.exists else {}
    latest = _load_daily_scan_doc()
    if (lock_data.get("status") != "completed"
            or lock_data.get("trading_date") != str(trading_date)
            or latest.get("scan_date") != str(trading_date)
            or _records_content_hash(scan_results) != _records_content_hash(latest.get("data", []))):
        raise RuntimeError("研究通知只能使用已完成且一致的最新盤後榜單")

    def build_messages():
        report = build_daily_research_report(
            scan_results, str(trading_date),
            load_history=lambda ticker: get_stock_data(ticker, expected_date=str(trading_date)),
            load_news=lambda ticker, cutoff: fetch_company_events(ticker, as_of=cutoff),
        )
        return format_research_messages(report), {
            key: report.get(key) for key in (
                "schema", "analysis_date", "forecast_date", "generated_at",
                "stock_count", "new_count", "legacy_count",
            )
        }

    def send_text(message):
        token, chat_id = _telegram_credentials()
        return telegram_send_text(token, chat_id, message)

    sent = deliver_report(
        FirestoreReportStore(db, str(trading_date)), scan_results, str(trading_date),
        build_messages=build_messages, send_text=send_text, resend=resend,
    )
    logging.info("%s 研究分析通知：%s。", trading_date, "已送達" if sent else "略過重複或寄送中")
    return sent


def send_daily_notifications(scan_results, trading_date, *, resend=False):
    """Attempt every daily Telegram artifact and fail only after all were tried."""
    failures = []
    tasks = (
        (
            "可執行 Top10",
            lambda: send_daily_top10_notification(scan_results, trading_date, resend=resend),
        ),
        (
            "可馬上執行",
            lambda: send_daily_executable_notification(scan_results, trading_date, resend=resend),
        ),
        (
            "每日追蹤績效",
            lambda: send_daily_tracking_performance_notification(trading_date, resend=resend),
        ),
        (
            "可執行榜單研究分析",
            lambda: send_daily_research_notification(scan_results, trading_date, resend=resend),
        ),
    )
    for label, sender in tasks:
        try:
            sender()
        except Exception as exc:
            logging.exception("%s Telegram 通知失敗", label)
            failures.append(f"{label}: {type(exc).__name__}")
    if failures:
        raise RuntimeError("Telegram 通知未完整送達（" + "；".join(failures) + "）")


def update_top10_tracker(top10_results, trading_date=None, *, benchmark=None, execution=None, publish_guard=None):
    if db is None: return
    try:
        date_str = trading_date or datetime.now(timezone(timedelta(hours=8))).strftime('%Y-%m-%d')
        tracker_ref = db.collection("market_data").document("top10_tracker")
        doc = tracker_ref.get()
        positions = []
        history_dates = []
        missing_ranking_dates = []
        partial_ranking_dates = []
        unverified_ranking_dates = []
        old_position_chunk_ids = []
        if doc.exists:
            document_data = doc.to_dict() or {}
            data_field = document_data.get("data", document_data)
            if not isinstance(data_field, Mapping):
                raise RuntimeError("top10_tracker 文件格式錯誤：data 必須是物件")
            # Fallback for old structure if necessary
            positions = load_chunked_items(
                db,
                data_field,
                collection_name=TRACKER_CHUNK_COLLECTION,
                ids_key="position_chunk_ids",
                legacy_key="positions",
            )
            if int(data_field.get("storage_schema") or 1) >= STORAGE_SCHEMA_VERSION:
                old_position_chunk_ids = manifest_chunk_ids(data_field, "position_chunk_ids")
            history_dates = data_field.get("history_dates", [])
            missing_ranking_dates = data_field.get("missing_ranking_dates", [])
            partial_ranking_dates = data_field.get("partial_ranking_dates", [])
            unverified_ranking_dates = data_field.get("unverified_ranking_dates", [])

        original_position_count = len(positions)
        positions = [
            position
            for position in positions
            if isinstance(position, Mapping)
            and str(position.get("signal_date") or position.get("entry_date") or "")
            >= TRACKING_PERFORMANCE_START_DATE
        ]
        removed_position_count = original_position_count - len(positions)
        if removed_position_count:
            logging.info(
                "追蹤績效從 %s 重新累積，已排除 %d 筆舊部位。",
                TRACKING_PERFORMANCE_START_DATE,
                removed_position_count,
            )

        has_start_positions = any(
            isinstance(position, Mapping)
            and str(position.get("signal_date") or position.get("entry_date") or "")
            == TRACKING_PERFORMANCE_START_DATE
            for position in positions
        )
        if date_str > TRACKING_PERFORMANCE_START_DATE and not has_start_positions:
            start_history_doc = db.collection("top10_history").document(
                TRACKING_PERFORMANCE_START_DATE
            ).get()
            start_history_data = (
                (start_history_doc.to_dict() or {}).get("data", [])
                if start_history_doc.exists
                else []
            )
            if isinstance(start_history_data, list):
                positions, restored_count = restore_entry_positions_from_history(
                    positions,
                    start_history_data,
                    TRACKING_PERFORMANCE_START_DATE,
                )
                if restored_count:
                    logging.info(
                        "已從 %s 分析榜單還原 %d 筆績效起始部位。",
                        TRACKING_PERFORMANCE_START_DATE,
                        restored_count,
                    )

        missing_entry_dates = sorted({
            str(position.get("signal_date") or position.get("entry_date") or "")
            for position in positions
            if isinstance(position, dict)
            and (position.get("signal_date") or position.get("entry_date"))
            and position.get("entry_backtest_samples") is None
            and position.get("entry_backtest_status") != "missing"
        })
        entry_history_by_date = {}
        for entry_date in missing_entry_dates:
            try:
                history_doc = db.collection("top10_history").document(entry_date).get()
                if history_doc.exists:
                    history_data = (history_doc.to_dict() or {}).get("data", [])
                    if isinstance(history_data, list):
                        entry_history_by_date[entry_date] = history_data
            except Exception as history_error:
                logging.warning("讀取 %s Top10 入榜原始資料失敗，保留缺值: %s", entry_date, history_error)
        positions = backfill_entry_backtest_snapshots(positions, entry_history_by_date)
        
        top10_tickers = {str(row.get("代號", "")) for row in top10_results}
        quotes = {}
        for position in positions:
            ticker = str(position.get("ticker", ""))
            if position.get("status") not in {"OPEN", "PENDING"} or ticker in top10_tickers:
                continue
            frame = get_stock_data(ticker, expected_date=date_str)
            if frame is not None and not frame.empty:
                latest = frame.iloc[-1]
                quote_date = pd.Timestamp(frame.index[-1]).strftime("%Y-%m-%d")
                if quote_date != date_str:
                    logging.warning("追蹤行情日期不符 %s：預期 %s，取得 %s", ticker, date_str, quote_date)
                    continue
                quotes[ticker] = {
                    "Open": latest.get("Open"),
                    "High": latest.get("High"),
                    "Low": latest.get("Low"),
                    "Close": latest.get("Close"),
                }
        all_positions, daily_snapshots = update_positions_with_snapshots(
            positions, top10_results, quotes, date_str, benchmark=benchmark
        )
        history_dates = sorted({str(item) for item in history_dates if item} | {date_str}, reverse=True)[:120]
        action_counts: dict[str, int] = {}
        for snapshot in daily_snapshots:
            snapshot["ranking_status"] = "ok"
            action = str(snapshot.get("action", "UNKNOWN"))
            action_counts[action] = action_counts.get(action, 0) + 1
        remaining_missing_dates = sorted({
            str(item) for item in missing_ranking_dates if item and str(item) != date_str
        })
        remaining_partial_dates = sorted({
            str(item) for item in partial_ranking_dates if item and str(item) != date_str
        })
        remaining_unverified_dates = sorted({
            str(item) for item in unverified_ranking_dates if item and str(item) != date_str
        })
        has_historical_gaps = bool(remaining_missing_dates or remaining_partial_dates or remaining_unverified_dates)
        cumulative_performance = build_cumulative_performance_summary(all_positions, date_str)

        tracker_payload = {
            **(execution or {}),
            "storage_schema": STORAGE_SCHEMA_VERSION,
            "position_chunk_collection": TRACKER_CHUNK_COLLECTION,
            "position_chunk_ids": [],
            "record_count": len(all_positions),
            "content_hash": _records_content_hash(all_positions),
            "latest_date": date_str,
            "latest_snapshots": daily_snapshots,
            "latest_benchmark": dict(benchmark) if isinstance(benchmark, Mapping) else {},
            "history_dates": history_dates,
            "backfill_status": "partial" if has_historical_gaps else "complete",
            "missing_ranking_dates": remaining_missing_dates,
            "partial_ranking_dates": remaining_partial_dates,
            "unverified_ranking_dates": remaining_unverified_dates,
            "backfill_note": "歷史缺漏榜單未使用事後資料重算排名" if has_historical_gaps else "",
            "cumulative_performance": cumulative_performance,
        }
        history_payload = {
            **(execution or {}),
            "date": date_str,
            "records": daily_snapshots,
            "benchmark": dict(benchmark) if isinstance(benchmark, Mapping) else {},
            "ranking_status": "ok",
            "data_status": "ok",
            "missing_reason": "",
            "cumulative_performance": cumulative_performance,
            "summary": {
                "tracked_count": len(daily_snapshots),
                "open_count": len([p for p in all_positions if p.get("status") == "OPEN"]),
                "pending_count": len([p for p in all_positions if p.get("status") == "PENDING"]),
                "unresolved_count": len([
                    p for p in all_positions
                    if p.get("status") in {"UNRESOLVED", "EXCLUDED_UNRESOLVED"}
                ]),
                "data_gap_count": len([
                    p for p in all_positions
                    if p.get("status") == "EXCLUDED_DATA_GAP"
                ]),
                "actions": action_counts,
            },
        }
        history_ref = db.collection("top10_tracking_history").document(date_str)
        batch = db.batch()
        position_documents = build_chunk_documents(
            all_positions,
            prefix="top10_tracker",
            version=date_str,
        )
        tracker_payload["position_chunk_ids"] = _stage_chunk_documents(
            batch,
            TRACKER_CHUNK_COLLECTION,
            position_documents,
            old_position_chunk_ids,
        )
        batch.set(tracker_ref, {"data": tracker_payload, "update_time": firestore.SERVER_TIMESTAMP})
        batch.set(history_ref, {"data": history_payload, "update_time": firestore.SERVER_TIMESTAMP})
        if publish_guard is not None:
            publish_guard()
        batch.commit()
        logging.info("自動追蹤紀錄已更新，目前未平倉檔數: %d", len([p for p in all_positions if p.get("status")=="OPEN"]))
    except Exception as e:
        logging.error("更新 top10_tracker 失敗: %s", e)
        raise

def run_daily_scan(
    force=False,
    *,
    allow_local=False,
    send_telegram=True,
    resend_telegram=False,
    allow_intraday=False,
    clock=None,
    scheduled=False,
):
    """Run the authoritative post-close scan.

    ``force`` only bypasses the completed lease.  It deliberately does not
    bypass the safe publication window; otherwise a manual Actions run could
    publish an incomplete intraday bar as the official daily result.
    ``allow_intraday`` exists only for deterministic local tests.
    """
    force = bool(force or os.getenv("FORCE_SCAN") == "1")
    clock = clock or (lambda: datetime.now(TPE))
    started_at = clock()
    set_diagnostic_stage("configuration")
    if db is None and not allow_local:
        raise RuntimeError("Firestore 初始化失敗；排程掃描已中止，避免 GitHub Actions 誤判成功")
    set_diagnostic_stage("schedule")
    if not allow_intraday and not should_run_postclose_scan(started_at):
        if ((scheduled or os.getenv("GITHUB_EVENT_NAME") == "schedule")
                and is_scheduled_session(started_at.astimezone(TPE).date()) is True):
            completed_rows = None if force or resend_telegram else _completed_late_backup_rows(started_at)
            if completed_rows is not None:
                logging.info("已完成備援延遲，唯讀略過；既有盤後榜單及四類通知收件均已核實。")
                return completed_rows
            raise RuntimeError("每日掃描排程延誤，已錯過安全補掃時段；未更新榜單，不沿用舊榜宣告成功")
        if force:
            raise RuntimeError("盤中禁止寫入正式每日榜單；僅交易日 14:30 後或 08:30 前盤前補掃可執行")
        logging.info("非安全掃描時段或休市白天，本次略過；允許交易日 14:30 後及 08:30 前盤前補掃。")
        return []
    window = None if allow_intraday else scan_window(started_at)

    def publish_guard():
        if window is not None:
            return ensure_publish_allowed(window, clock())
        return clock()

    # Completed backups must not depend on Yahoo's latest response being fresh.
    # Match the exact calendar target AND all four delivery outcomes first;
    # missing evidence continues through the normal source-date safeguards.
    # Explicit rescan/resend requests and offline intraday tests keep their path.
    if window is not None and not force and not resend_telegram:
        set_diagnostic_stage("completion_check")
        completed_rows = _completed_late_backup_rows(started_at)
        if completed_rows is not None:
            # This is a read-only no-op, not a publication; crossing 09:00
            # while reading receipts must not turn a completed run into error.
            logging.info("%s 榜單與四類通知已核實完成，備援唯讀略過；不重新下載行情或重送。",
                         window.analysis_date.isoformat())
            return completed_rows

    twii_close, twii_ma20, twii_ma60 = 0.0, 0.0, 0.0
    set_diagnostic_stage("benchmark_fetch")
    twii_df = None
    try:
        twii_df = call_with_backoff(lambda: yf.Ticker("^TWII").history(
            period="4mo", auto_adjust=True, actions=True, keepna=True, timeout=10), attempts=3)
    except Exception as e:
        logging.error("雷達獲取大盤加權指數失敗: %s", e)

    twii_df = drop_verified_closed_placeholders(twii_df)
    if twii_df is not None and twii_df.attrs.get("ignored_closed_session_dates"):
        logging.info("大盤已略過已核實休市的全空行情列：%s",
                     ", ".join(twii_df.attrs["ignored_closed_session_dates"]))
    if window is not None:
        twii_df = recover_completed_bar(twii_df, "^TWII", window.analysis_date.isoformat(),
                                        now=started_at, indicators=False)

    set_diagnostic_stage("benchmark_validation")
    scan_date_str = latest_trading_date(twii_df.index) if twii_df is not None and not twii_df.empty else ""
    if not scan_date_str:
        raise RuntimeError("無法確認最新實際交易日，本次不寫入掃描結果")
    if window is not None and scan_date_str != window.analysis_date.isoformat():
        raise RuntimeError(
            f"大盤行情日期不符：預期 {window.analysis_date.isoformat()}，取得 {scan_date_str}；"
            "保留既有榜單並等待備援，不沿用舊榜宣告成功"
        )
    # Reconcile before acquiring the lease or writing any scan/tracker data. A stale
    # provider predecessor must not permanently exclude already tracked positions.
    set_diagnostic_stage("benchmark_history")
    twii_df = reconcile_benchmark_history(twii_df, _load_saved_benchmarks(scan_date_str))
    if len(twii_df) >= 60:
        twii_close = float(twii_df['Close'].iloc[-1])
        twii_ma20 = float(twii_df['MA20'].iloc[-1])
        twii_ma60 = float(twii_df['MA60'].iloc[-1])
    if not all(math.isfinite(value) and value > 0 for value in (twii_close, twii_ma20, twii_ma60)):
        raise RuntimeError("大盤收盤價或 MA20／MA60 無法驗證（歷史不足或仍有缺值），本次不寫入掃描結果")
    benchmark_context = build_benchmark_context(twii_df)
    if not benchmark_context:
        raise RuntimeError("無法確認大盤基準行情，本次不寫入掃描結果")

    set_diagnostic_stage("prior_scan_read")
    previous_payload = _load_daily_scan_doc()
    publish_guard()
    set_diagnostic_stage("lease")
    if not _acquire_scan_lease(scan_date_str, force=force):
        if previous_payload.get("scan_date") == scan_date_str:
            snapshot = db.collection("system_locks").document("daily_scan").get()
            lock_data = snapshot.to_dict() or {} if snapshot.exists else {}
            if (lock_data.get("status") != "completed" or lock_data.get("trading_date") != scan_date_str):
                logging.info("%s 仍由其他工作寫入完整資料，不提前寄送部分完成榜單。", scan_date_str)
                return []
            # Another runner may have just committed a newer manifest. Read it
            # again after confirming completion, never send an earlier partial
            # snapshot observed while the scan/tracker was still being written.
            previous_payload = _load_daily_scan_doc()
            if previous_payload.get("scan_date") != scan_date_str:
                raise RuntimeError("備援通知榜單日期與已完成掃描不一致")
            logging.info("%s 已核實完成，沿用完整結果並僅重試未寄送通知。", scan_date_str)
            if send_telegram:
                publish_guard()
                set_diagnostic_stage("notifications")
                send_daily_notifications(
                    previous_payload.get("data", []),
                    scan_date_str,
                    resend=resend_telegram,
                )
            return previous_payload.get("data", [])
        logging.info("%s 掃描工作已由其他執行個體處理，本次略過。", scan_date_str)
        return []

    universe_limit = scan_universe_limit(scan_date_str, get_secret("SCAN_LIMIT", ""))
    scan_profile = "weekly_500" if universe_limit == 500 else f"daily_{universe_limit}"
    logging.info("🚀 開始執行 %s 雷達掃描（%s 檔，%s）...", scan_date_str, universe_limit, scan_profile)
    if window is not None and window.started_at.date() > window.analysis_date:
        logging.warning("延遲盤前補掃：分析日 %s，實際開始 %s；不回填分析日晚間的可用時間。",
                        scan_date_str, window.started_at.isoformat())
    try:
        set_diagnostic_stage("universe")
        ranked_tickers = fetch_top_stocks(universe_limit, expected_date=scan_date_str if window is not None else "")
        if len(ranked_tickers) < universe_limit:
            raise RuntimeError(
                f"成交量排行僅取得 {len(ranked_tickers)}/{universe_limit} 檔，已中止以避免產生不完整榜單"
            )
        pool = build_scan_pool(ranked_tickers, universe_limit)
        if len(pool) != universe_limit:
            raise RuntimeError(
                f"掃描池去重後僅 {len(pool)}/{universe_limit} 檔，已中止以避免產生不完整榜單"
            )
        set_diagnostic_stage("stock_prices")
        price_data = fetch_stock_data_batch(pool)
    except Exception as e:
        _finish_scan_lease(scan_date_str, "failed", 0, e)
        raise
    scan_results = []
    set_diagnostic_stage("analysis")
    previous_streaks, previous_ranks, same_day_rerun = previous_scan_state(previous_payload, scan_date_str)

    def process_stock(stock):
        df = price_data.get(stock)
        if df is None:
            df = get_stock_data(stock, expected_date=scan_date_str if window is not None else "")
        elif window is not None:
            df = recover_completed_bar(df, MARKET_SYMBOL_CACHE.get(str(stock), f"{stock}.TW"),
                                       scan_date_str, now=clock())
        if df is not None and len(df) >= 2:
            stock_data_date = latest_trading_date(df.index)
            if not stock_frame_matches_scan_date(df, scan_date_str):
                logging.warning(
                    "略過行情日期不符的股票 %s：預期 %s，取得 %s",
                    stock,
                    scan_date_str,
                    stock_data_date or "無法判定",
                )
                return None
            t = df.iloc[-1]
            p = df.iloc[-2]
            t_close, t_open, t_high, t_low = t['Close'], t['Open'], t['High'], t['Low']
            p_close, p_open = p['Close'], p['Open']
            
            basic_tech_sc = t_close > t.get('20MA', t_close)
            if not basic_tech_sc and t.get('MACD_Hist', 0) < 0:
                return None

            f_data = get_fundamental_and_industry_data(stock, t_close)
            if is_financial_stock(stock, f_data.get('Industry', '')):
                return None
            revenue = get_finmind_revenue(stock, with_meta=True)
            mom, yoy = revenue["mom"], revenue["yoy"]
            revenue_status = period_aware_status(
                revenue.get("status"),
                revenue.get("period"),
                expected_revenue_period(scan_date_str),
            )
            financial = fetch_financial_quality(stock)
            financial_status = period_aware_status(
                financial.get("status"),
                financial.get("period"),
                expected_financial_period(scan_date_str),
            )
            official_eps = _finite_number(financial.get("eps"))
            if _finite_number(f_data.get("EPS")) is None and official_eps is not None:
                f_data = dict(f_data)
                f_data["EPS"] = str(round(official_eps, 2))
                f_data["EPS_Period"] = financial.get("period") or "official_quarter"
                f_data["EPS_Source"] = financial.get("source") or "official_financial_statement"
                f_data["_status"] = "ok" if f_data.get("Industry") != "一般產業" else "partial"
            fund = {
                "EPS": f_data.get('EPS'),
                "EPS_Period": f_data.get('EPS_Period', 'missing'),
                "MoM": mom,
                "YoY": yoy,
                "TWII_Close": twii_close,
                "TWII_MA20": twii_ma20,
                "TWII_MA60": twii_ma60,
                "Financial_Risk_Level": financial.get("risk_level"),
                "Financial_Operating_Margin": financial.get("operating_margin"),
                "Financial_Net_Margin": financial.get("net_margin"),
            }
            data = build_score_input(df, fund)
            data["Market_Regime"] = benchmark_context.get("regime")
            data["Market_Return"] = benchmark_context.get("daily_return_pct")
            data.update({
                "EPS": fund.get("EPS"),
                "EPS_Period": fund.get("EPS_Period"),
                "MoM": fund.get("MoM"),
                "YoY": fund.get("YoY"),
                "Financial_Risk_Level": financial.get("risk_level"),
                "Financial_Risk_Flags": financial.get("risk_flags", []),
                "Financial_Operating_Income": financial.get("operating_income"),
                "Financial_Net_Income": financial.get("net_income"),
            })
            initial_quality, initial_confidence = build_scan_quality({
                "price": "ok",
                "fundamental": f_data.get("_status", "unknown"),
                "revenue": revenue_status,
                "financial": financial_status,
                "institutional": "pending",
                "market": "ok",
            })
            data["Data_Quality"] = initial_quality
            data["Confidence"] = initial_confidence
            initial_score, _, _, _ = get_decision_score(data, fund, mode="post", with_reason=False)

            has_buy_pattern = data.get("Advanced_Pattern_Signal") == "Buy"
            # 初篩只節省外部查詢；正式排序仍使用完整籌碼與資料品質。
            if should_complete_candidate(initial_score, data.get("Advanced_Pattern_Signal", "")):
                inst, inst_status = get_institutional_trading(
                    stock,
                    with_status=True,
                    expected_date=scan_date_str,
                )
                institutional_latest_date = max(
                    (str(row.get("_date") or "") for row in inst),
                    default="",
                )
                fresh_inst = institutional_series_for_scan(inst, scan_date_str)
                whale_days = min(3, len(fresh_inst))
                whale_values = [
                    _finite_number(x.get('單日合計(張)'))
                    for x in fresh_inst[:whale_days]
                ]
                whale_net = (
                    round(sum(value for value in whale_values if value is not None), 3)
                    if whale_values and all(value is not None for value in whale_values)
                    else None
                )
                institutional_risk = build_institutional_risk_snapshot(fresh_inst)
                quality, confidence = build_scan_quality({
                    "price": "ok",
                    "fundamental": f_data.get("_status", "unknown"),
                    "revenue": revenue_status,
                    "financial": financial_status,
                    "institutional": inst_status,
                    "market": "ok",
                }, institutional_days=len(fresh_inst))
                critical_issues = []
                if str(f_data.get("_status") or "missing").lower() == "missing":
                    critical_issues.append("基本面資料缺失")
                if revenue_status not in {"ok", "confirmed"}:
                    critical_issues.append("月營收資料缺失或過期")
                if financial_status not in {"ok", "confirmed"}:
                    critical_issues.append("季財報資料缺失或過期")
                if not institutional_history_complete(inst_status, fresh_inst):
                    critical_issues.append("近 3 個交易日法人籌碼尚未完整")
                data["Whale_Net"] = whale_net
                data["Whale_Net_Days"] = whale_days
                data.update(institutional_risk)
                data["Data_Quality"] = quality
                data["Confidence"] = confidence
                data["Data_Completeness"] = confidence
                data["Critical_Data_Ready"] = not critical_issues
                data["Critical_Data_Issues"] = critical_issues
                sc, label, rs, feature = get_decision_score(
                    data, fund, inst_data=fresh_inst, mode="post", with_reason=True
                )
                if sc <= 0:
                    return None
                if sc < 45 and not has_buy_pattern:
                    return None

                backtest = calc_winrate(df)
                model_confidence, model_confidence_label = build_model_confidence(
                    backtest.get("win_rate"),
                    backtest.get("closed_signals"),
                    backtest.get("validation_win_rate"),
                    backtest.get("validation_samples"),
                )
                change_pct = round((t_close - p_close) / p_close * 100, 2)
                data.update({
                    **backtest_record_fields(backtest),
                    "Score": sc,
                    "最高價": float(t_high),
                    "最低價": float(t_low),
                    "ATR": float(t.get("ATR", 0)),
                    "漲跌幅": change_pct,
                    "WinRate": backtest.get("win_rate"),
                    "Backtest_Samples": backtest.get("closed_signals"),
                    "Validation_WinRate": backtest.get("validation_win_rate"),
                    "Validation_Samples": backtest.get("validation_samples"),
                    "Validation_Wilson_Low": backtest.get("validation_wilson_low"),
                    "Backtest_Net_Expectancy": backtest.get("net_expectancy_pct"),
                    "Validation_Net_Expectancy": backtest.get("validation_net_expectancy_pct"),
                    "Backtest_Max_Drawdown": backtest.get("max_drawdown"),
                    "Backtest_Execution_Unresolved": backtest.get("execution_unresolved", 0),
                    "Model_Confidence": model_confidence,
                    "Model_Confidence_Label": model_confidence_label,
                })
                entry_plan = build_entry_readiness(data)
                result = {
                    **backtest_record_fields(backtest),
                    "代號": stock, "名稱": INDUSTRY_CACHE.get(stock, stock),
                    "Data_Date": scan_date_str,
                    "Price_Source": df.attrs.get("price_source", "Yahoo history"),
                    "Price_Completed_Bar_Date": df.attrs.get("completed_daily_bar_date", ""),
                    "Score": sc, "評級": label, "產業": f_data['Industry'], 
                    "開盤價": round(t_open, 2), "最高價": round(t_high, 2), "最低價": round(t_low, 2),
                    "收盤價": round(t_close, 2), "WinRate": backtest["win_rate"], "Whale_Net": whale_net,
                    "Whale_Net_Days": whale_days,
                    "漲跌幅": change_pct,
                    "Feature": feature, "Reasons": rs, "Backtest_Samples": backtest["closed_signals"],
                    "Backtest_Scope": backtest["backtest_scope"],
                    "Validation_WinRate": backtest["validation_win_rate"],
                    "Validation_Samples": backtest["validation_samples"],
                    "Validation_Raw_WinRate": backtest.get("validation_raw_win_rate"),
                    "Validation_Wilson_Low": backtest.get("validation_wilson_low"),
                    "Validation_Wilson_High": backtest.get("validation_wilson_high"),
                    "Validation_Sample_Confidence": backtest.get("validation_sample_confidence"),
                    "Backtest_Net_Expectancy": backtest.get("net_expectancy_pct"),
                    "Validation_Net_Expectancy": backtest.get("validation_net_expectancy_pct"),
                    "Backtest_Max_Drawdown": backtest.get("max_drawdown"),
                    "Backtest_Max_Consecutive_Losses": backtest.get("max_consecutive_losses"),
                    "Backtest_Execution_Unresolved": backtest.get("execution_unresolved", 0),
                    "Backtest_Overall_WinRate": backtest.get("overall_win_rate"),
                    "Backtest_Overall_Samples": backtest.get("overall_samples"),
                    "Model_Confidence": model_confidence,
                    "Model_Confidence_Label": model_confidence_label,
                    "EPS": fund['EPS'], "EPS_Period": fund['EPS_Period'],
                    "EPS_Source": f_data.get("EPS_Source", "Yahoo/CNYES"),
                    "MoM": fund['MoM'], "YoY": fund['YoY'],
                    "Revenue_Period": revenue.get("period", ""),
                    "Revenue_Source": revenue.get("source", ""),
                    "Revenue_Status": revenue_status,
                    "Revenue_Expected_Period": expected_revenue_period(scan_date_str),
                    "Financial_Period": financial.get("period", ""),
                    "Financial_Source": financial.get("source", ""),
                    "Financial_Status": financial_status,
                    "Financial_Expected_Period": expected_financial_period(scan_date_str),
                    "Financial_Revenue": financial.get("revenue"),
                    "Financial_Gross_Profit": financial.get("gross_profit"),
                    "Financial_Operating_Income": financial.get("operating_income"),
                    "Financial_Net_Income": financial.get("net_income"),
                    "Financial_EPS": financial.get("eps"),
                    "Financial_Gross_Margin": financial.get("gross_margin"),
                    "Financial_Operating_Margin": financial.get("operating_margin"),
                    "Financial_Net_Margin": financial.get("net_margin"),
                    "Financial_Debt_Ratio": financial.get("debt_ratio"),
                    "Financial_Current_Ratio": financial.get("current_ratio"),
                    "Financial_Risk_Level": financial.get("risk_level", "unknown"),
                    "Financial_Risk_Flags": financial.get("risk_flags", []),
                    "Advanced_Pattern": data.get("Advanced_Pattern", ""),
                    "Advanced_Pattern_Signal": data.get("Advanced_Pattern_Signal", ""),
                    "Confidence": confidence, "Data_Completeness": confidence,
                    "Data_Quality": quality, "Institutional_Days": len(fresh_inst),
                    "Critical_Data_Ready": not critical_issues,
                    "Critical_Data_Issues": critical_issues,
                    "Market_Regime": benchmark_context.get("regime"),
                    "Market_Return": benchmark_context.get("daily_return_pct"),
                    "Institutional_Status": inst_status,
                    "Institutional_Source": inst[0].get("_source", "") if inst else "",
                    "Institutional_Latest_Date": institutional_latest_date,
                    **institutional_risk,
                    "Institutional_Rows": [{
                        "date": row.get("_date", ""),
                        "foreign": row.get("外資(張)"),
                        "trust": row.get("投信(張)"),
                        "dealer": row.get("自營商(張)"),
                        "total": row.get("單日合計(張)"),
                        "source": row.get("_source", ""),
                    } for row in inst[:5]],
                    "Score_Mode": "盤後正式分數", "Score_Mode_Raw": "post", "Score_Source": "盤後規則計分",
                    "RRR": 1.5, "RRR_Source": "strategy_default",
                    "20MA": round(float(data.get("20MA", 0)), 2),
                    "BB_UP": round(float(data.get("BB_UP", 0)), 2),
                    "RSI": round(float(data.get("RSI", 0)), 1),
                    "BIAS": round(float(data.get("BIAS", 0)), 2),
                    "ATR": round(float(data.get("ATR", 0)), 2),
                    "Entry_Pattern": data.get("Entry_Pattern", ""),
                    "Signal_Conflict": data.get("Signal_Conflict", ""),
                    "Est_Vol_Ratio": data.get("Est_Vol_Ratio"),
                    "Volume_Confirmed": bool(data.get("Volume_Confirmed")),
                    "Tomorrow_Plan": data.get("Tomorrow_Plan", {}),
                    "_Mini_K": build_mini_kbars(df),
                    "Streak": next_streak(stock, previous_streaks, same_day_rerun),
                    "Prev_Rank": previous_ranks.get(stock, 999),
                }
                result.update(entry_plan)
                result["Legacy_Entry_Plan"] = build_legacy_entry_plan(result)
                result["Legacy_Backtest"] = calculate_legacy_backtest(df, as_of_date=scan_date_str)
                return result
        return None

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            for res in executor.map(process_stock, pool):
                if res: scan_results.append(res)

        scan_results = sorted(scan_results, key=scan_ranking_key, reverse=True)

        for idx, res in enumerate(scan_results):
            curr_rank = idx + 1
            res["Rank"] = curr_rank
            res["Rank_Diff"] = res["Prev_Rank"] - curr_rank if res["Prev_Rank"] != 999 else "NEW"

        if not scan_results:
            raise RuntimeError("掃描結果為空，保留既有 daily_scan，避免以空資料覆寫")

        chart_tickers = {
            str(row.get("代號") or "")
            for row in build_comparison_rows(scan_results)
        }
        for result in scan_results:
            mini_k = result.pop("_Mini_K", [])
            if str(result.get("代號") or "") in chart_tickers:
                result["Mini_K"] = mini_k

        if db is None:
            logging.warning("allow_local=True：Firestore 未初始化，僅回傳本機掃描結果。")
            return scan_results

        generated_at = publish_guard()
        execution = execution_metadata(window, generated_at) if window is not None else {}
        for result in scan_results:
            if execution:
                result["Scan_Generated_At"] = execution["generated_at"]
                result["Scan_Mode"] = execution["scan_mode"]
                result["Scan_Delayed_Recovery"] = execution["delayed_recovery"]

        set_diagnostic_stage("persistence")
        _write_daily_scan_doc(
            scan_results,
            scan_date=scan_date_str,
            scan_limit=universe_limit,
            universe_size=len(pool),
            scan_profile=scan_profile,
            previous=previous_payload,
            execution=execution,
            publish_guard=publish_guard,
        )

        top10 = select_executable_top10(scan_results)
        history_data = build_top10_history_rows(top10)
        publish_guard()
        db.collection("top10_history").document(scan_date_str).set({
            "data": history_data,
            "scan_date": scan_date_str,
            "scan_limit": universe_limit,
            "scan_profile": scan_profile,
            "ranking_type": "executable",
            "ranking_count": len(top10),
            "update_time": firestore.SERVER_TIMESTAMP,
            **execution,
        })
        logging.info("已記錄 %s 可執行 Top10 榜單（%d 檔）", scan_date_str, len(top10))
        update_top10_tracker(top10, scan_date_str, benchmark=benchmark_context,
                             execution=execution, publish_guard=publish_guard)
        publish_guard()
    except Exception as e:
        _finish_scan_lease(scan_date_str, "failed", len(scan_results), e)
        logging.exception("全市場掃描失敗: %s", e)
        raise

    _finish_scan_lease(scan_date_str, "completed", len(scan_results))
    if send_telegram:
        publish_guard()
        set_diagnostic_stage("notifications")
        send_daily_notifications(scan_results, scan_date_str, resend=resend_telegram)
    logging.info(f"✅ 掃描完成！共篩選出 {len(scan_results)} 檔標的。")
    return scan_results

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Taiwan stock post-close scanner")
    parser.add_argument("--allow-local", action="store_true", help="允許無 Firestore 僅輸出本機結果")
    parser.add_argument("--skip-telegram", action="store_true", help="維護時略過 Telegram Top10 圖片")
    parser.add_argument("--resend-telegram", action="store_true", help="即使榜單內容相同仍重新發送圖片")
    parser.add_argument("--scheduled", action="store_true", help="本機排程；錯過安全時段不得當成成功")
    args = parser.parse_args()
    run_daily_scan(
        allow_local=args.allow_local,
        send_telegram=not args.skip_telegram,
        resend_telegram=args.resend_telegram,
        scheduled=args.scheduled,
    )
