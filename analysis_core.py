import logging
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

import advanced_patterns
from execution_costs import (
    TaiwanStockCostModel,
    calculate_max_odd_lot_position,
    estimate_round_trip_net_profit,
    estimate_stop_loss,
)


logger = logging.getLogger(__name__)

BACKTEST_LOOKBACK_DAYS = 380
BACKTEST_HOLD_DAYS = 9
# Keep historical signals non-overlapping by default.  A signal's holding window
# starts on the following trading day, so the next accepted entry must not begin
# before the configured holding window has finished.
BACKTEST_MIN_GAP_DAYS = BACKTEST_HOLD_DAYS
BACKTEST_SCORE_THRESHOLD = 65
BACKTEST_MIN_EFFECTIVE_REWARD_RISK = 1.30
DEFAULT_BUY_COMMISSION_RATE = 0.001425
DEFAULT_SELL_COMMISSION_RATE = 0.001425
DEFAULT_SELL_TAX_RATE = 0.003
DEFAULT_MIN_COMMISSION = 20.0
# Kept for callers that explicitly request the legacy fixed-share simulation.
# The production/default backtest now sizes each trade from its stop risk.
DEFAULT_TRADE_SHARES = 1000
BACKTEST_MAX_LOSS_PER_TRADE = 5000.0
BACKTEST_SCHEMA = "executable_v3"
BACKTEST_SCOPE = (
    "純技術面可執行策略逐步前推（65 分、訊號日須位於可執行區、"
    "次一交易日觸價成交、拒絕向下跳空後回觸、成交後實際報酬風險比至少 1.30、"
    "最多持有 9 個交易日、樣本不重疊、排除未完成交易、含交易成本；"
    "不含當時點財報、月營收與法人籌碼）"
)

# 產業英中文對照 (單一來源，由 scanner.py 和 test.py 共用)
ENG_TO_TW_INDUSTRY = {
    "Semiconductors": "半導體", "Consumer Electronics": "消費性電子",
    "Electronic Components": "電子零組件", "Computer Hardware": "電腦及週邊設備",
    "Marine Shipping": "航運業", "Financial Services": "金融業",
    "Building Materials": "玻璃陶瓷", "Electrical Equipment & Parts": "電機機械",
    "Software - Entertainment": "文化創意", "Technology": "電子科技",
    "Industrials": "工業", "Basic Materials": "原物料",
    "Consumer Cyclical": "非必需消費品", "Healthcare": "生技醫療",
    "Real Estate": "建材營造", "Utilities": "公用事業", "Energy": "能源",
    "Communication Services": "通信網路", "Auto Parts": "汽車工業",
    "Chemicals": "化學工業", "Textile Manufacturing": "紡織纖維",
    "Food": "食品工業", "Steel": "鋼鐵工業", "Rubber": "橡膠工業",
    "Plastics": "塑膠工業", "Biotechnology": "生技醫療",
    "Specialty Retail": "貿易百貨", "Consumer Defensive": "核心消費品",
}



def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or pd.isna(value):
            return default
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default


def strict_float(value: Any) -> Optional[float]:
    """Parse a finite number without inventing a replacement value."""
    try:
        if value is None or pd.isna(value):
            return None
        parsed = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return parsed if np.isfinite(parsed) else None


def five_ma_deduction_prices(close: pd.Series) -> Tuple[Optional[float], Optional[float]]:
    """Return the closes removed from today's and tomorrow's 5-day averages.

    Today's 5MA replaces ``t-5`` with today's close, while tomorrow's 5MA will
    replace ``t-4`` with the next close.  With the current bar at ``iloc[-1]``,
    those reference closes are therefore ``iloc[-6]`` and ``iloc[-5]``.
    """
    today = strict_float(close.iloc[-6]) if len(close) >= 6 else None
    tomorrow = strict_float(close.iloc[-5]) if len(close) >= 5 else None
    return today, tomorrow


def apply_technical_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Add the indicators used by the scanner, chart, and Streamlit app."""
    df = df.copy()
    if df.empty:
        return df

    for col in ["Open", "High", "Low", "Close", "Volume"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    close = df["Close"]
    high = df["High"]
    low = df["Low"]

    df["5MA"] = close.rolling(5).mean()
    df["10MA"] = close.rolling(10).mean()
    df["20MA"] = close.rolling(20).mean()
    df["60MA"] = close.rolling(60).mean()

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    df["MACD"] = ema12 - ema26
    df["Signal"] = df["MACD"].ewm(span=9, adjust=False).mean()
    df["MACD_Hist"] = df["MACD"] - df["Signal"]

    df["STD20"] = close.rolling(20).std()
    df["BB_UP"] = df["20MA"] + 2 * df["STD20"]
    df["BB_DN"] = df["20MA"] - 2 * df["STD20"]
    df["BIAS_20"] = ((close - df["20MA"]) / df["20MA"].replace(0, np.nan) * 100).fillna(0)
    df["BIAS"] = df["BIAS_20"]

    low_9 = low.rolling(9).min()
    high_9 = high.rolling(9).max()
    rsv = ((close - low_9) / (high_9 - low_9).replace(0, np.nan) * 100).fillna(50)
    df["K"] = rsv.ewm(com=2, adjust=False).mean()
    df["D"] = df["K"].ewm(com=2, adjust=False).mean()
    df["J"] = 3 * df["K"] - 2 * df["D"]

    delta = close.diff()
    up = delta.clip(lower=0)
    down = -delta.clip(upper=0)
    ema_up = up.ewm(com=13, adjust=False).mean()
    ema_down = down.ewm(com=13, adjust=False).mean()
    rs = ema_up / ema_down.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    rsi = rsi.mask((ema_down == 0) & (ema_up > 0), 100)
    rsi = rsi.mask((ema_up == 0) & (ema_down > 0), 0)
    df["RSI"] = rsi.fillna(50)

    tr1 = high - low
    tr2 = (high - close.shift(1)).abs()
    tr3 = (low - close.shift(1)).abs()
    df["TR"] = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr_rolling = df["TR"].rolling(14, min_periods=14).mean()
    atr_past_only = df["TR"].expanding(min_periods=1).mean()
    df["ATR"] = atr_rolling.fillna(atr_past_only)

    up_move = high - high.shift(1)
    down_move = low.shift(1) - low
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    atr = df["ATR"].replace(0, np.nan)
    plus_di = 100 * (pd.Series(plus_dm, index=df.index).ewm(span=14, adjust=False).mean() / atr)
    minus_di = 100 * (pd.Series(minus_dm, index=df.index).ewm(span=14, adjust=False).mean() / atr)
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    df["ADX"] = dx.ewm(span=14, adjust=False).mean().fillna(0)

    return df


def build_score_input(
    df: pd.DataFrame,
    fund: Optional[Dict[str, Any]] = None,
    *,
    index: int = -1,
) -> Dict[str, Any]:
    fund = fund or {}
    if df is None or len(df) < 2:
        return {}

    end_pos = len(df) + index + 1 if index < 0 else index + 1
    end_pos = max(0, min(len(df), end_pos))
    work_df = df.iloc[:end_pos]
    # ROC20 is Close(t) / Close(t-20) - 1, which requires 21 observations.
    # Refuse to score a shorter window instead of silently treating it as 0%.
    if len(work_df) < 21:
        return {}

    required_columns = {
        "Open", "High", "Low", "Close", "Volume", "5MA", "20MA",
        "60MA", "BB_UP", "BB_DN", "MACD_Hist", "J", "RSI", "ADX",
    }
    if not required_columns.issubset(work_df.columns):
        return {}
    latest = work_df.iloc[-1]
    if any(pd.isna(latest.get(column)) for column in required_columns):
        return {}

    t = work_df.iloc[-1]
    p = work_df.iloc[-2]
    if any(strict_float(p.get(column)) is None for column in ("Open", "Close", "MACD_Hist")):
        return {}
    t_close = safe_float(t.get("Close"))
    t_open = safe_float(t.get("Open"), t_close)
    t_high = safe_float(t.get("High"), t_close)
    t_low = safe_float(t.get("Low"), t_close)
    p_close = safe_float(p.get("Close"), t_close)
    p_open = safe_float(p.get("Open"), p_close)
    body_len = abs(t_close - t_open)
    volume_avg_5 = safe_float(work_df["Volume"].tail(5).mean()) if "Volume" in work_df else 0.0

    red_engulfing = (
        p_open > p_close
        and t_close > t_open
        and t_close > p_open
        and t_open < p_close
    )
    black_engulfing = (
        p_close > p_open
        and t_open > t_close
        and t_open > p_close
        and t_close < p_open
    )
    has_support = (
        min(t_close, t_open) - t_low > body_len * 1.5
        and safe_float(t.get("Volume")) > volume_avg_5
    )
    hit_pressure = t_high - max(t_close, t_open) > body_len * 1.5
    vol_ratio = safe_float(t.get("Volume")) / volume_avg_5 if volume_avg_5 > 0 else 0.0
    box_high, box_low, box_range_pct = 0.0, 0.0, 0.0
    box_breakout = False
    breakout_volume_ok = False
    if len(work_df) >= 11:
        box_window = work_df.iloc[-11:-1]
        box_high = safe_float(box_window["High"].max())
        box_low = safe_float(box_window["Low"].min())
        box_range_pct = (box_high - box_low) / box_low * 100 if box_low > 0 else 0.0
        breakout_volume_ok = vol_ratio >= 1.2
        box_breakout = bool(box_range_pct < 12 and t_close > box_high and breakout_volume_ok and not hit_pressure)
    base = strict_float(work_df["Close"].iloc[-21])
    if base is None or base <= 0:
        return {}
    roc_20 = (t_close - base) / base * 100
    today_deduction, tomorrow_deduction = five_ma_deduction_prices(work_df["Close"])
    if today_deduction is None or tomorrow_deduction is None:
        return {}
    ma5_up_today = bool(t_close > today_deduction)
    tomorrow_turn_price = tomorrow_deduction

    trend_quality = 0
    if t_close > safe_float(t.get("20MA"), t_close):
        trend_quality += 1
    if safe_float(t.get("20MA"), t_close) > safe_float(t.get("60MA"), t_close):
        trend_quality += 1
    if safe_float(t.get("MACD_Hist")) > safe_float(p.get("MACD_Hist")):
        trend_quality += 1
    if safe_float(t.get("ADX")) >= 25:
        trend_quality += 1
    momentum_score = round((trend_quality / 4) * 100, 1)

    bullish_count = sum([
        t_close > safe_float(t.get("20MA"), t_close),
        safe_float(t.get("MACD_Hist")) > safe_float(p.get("MACD_Hist")),
        safe_float(t.get("Volume")) > volume_avg_5 * 1.1 if volume_avg_5 > 0 else False,
        red_engulfing,
        has_support,
        ma5_up_today,
    ])
    bearish_count = sum([
        t_close < safe_float(t.get("20MA"), t_close),
        safe_float(t.get("MACD_Hist")) <= safe_float(p.get("MACD_Hist")),
        safe_float(t.get("RSI"), 50) >= 75,
        black_engulfing,
        hit_pressure,
        t_close < tomorrow_turn_price if tomorrow_turn_price > 0 else False,
    ])
    conflict_score = min(bullish_count, bearish_count) / max(bullish_count, bearish_count, 1)
    if conflict_score >= 0.55:
        signal_conflict = "高"
    elif conflict_score >= 0.3:
        signal_conflict = "中"
    else:
        signal_conflict = "低"

    if hit_pressure and safe_float(t.get("RSI"), 50) >= 75:
        entry_pattern = "過熱追高型"
    elif t_close > safe_float(t.get("20MA"), t_close) and safe_float(t.get("Volume")) > volume_avg_5 * 1.5 and safe_float(t.get("MACD_Hist")) > safe_float(p.get("MACD_Hist")):
        entry_pattern = "趨勢突破型"
    elif has_support and t_close > safe_float(t.get("20MA"), t_close):
        entry_pattern = "回測支撐型"
    elif safe_float(t.get("RSI"), 50) <= 35 and t_close > p_close:
        entry_pattern = "低檔反彈型"
    elif t_close > safe_float(t.get("20MA"), t_close) and hit_pressure:
        entry_pattern = "假突破風險型"
    else:
        entry_pattern = "一般觀察型"
    if box_breakout and entry_pattern == "一般觀察型":
        entry_pattern = "整理突破型"
    confidence = max(45, int(100 - conflict_score * 30 - (10 if entry_pattern in ["過熱追高型", "假突破風險型"] else 0)))
    ma20_val = safe_float(t.get("20MA"), t_close)
    tomorrow_plan = {
        "明日觸發": f"突破今日高點 {t_high:.2f} 且量能延續",
        "觀察支撐": f"收盤 {t_close:.2f} / 20MA {ma20_val:.2f}",
        "失效價": f"跌破 {min(t_low, ma20_val):.2f}",
        "禁止追高價": f"開高超過 {t_close * 1.035:.2f} 不追",
        "建議型態": entry_pattern,
    }

    try:
        adv_pattern = advanced_patterns.detect_pattern(work_df)
    except Exception as e:
        print(f"Error in detect_pattern: {e}")
        adv_pattern = {}
        
    adv_pattern_str = ""
    adv_pattern_signal = ""
    if adv_pattern:
        sig = adv_pattern.get("Signal")
        adv_pattern_signal = str(sig or "")
        emoji = "🟢" if sig == "Buy" else "🔴" if sig == "Sell" else "⚫"
        adv_pattern_str = f"{emoji} {adv_pattern.get('Pattern_Name')}"

    return {
        "ADX": safe_float(t.get("ADX")),
        "ROC_20": roc_20,
        "訊號": t_close > safe_float(t.get("20MA"), t_close),
        "收盤價": t_close,
        "漲跌幅": round((t_close - p_close) / p_close * 100, 2) if p_close > 0 else None,
        "最高價": t_high,
        "最低價": t_low,
        "BB_DN": safe_float(t.get("BB_DN"), t_close),
        "BB_UP": safe_float(t.get("BB_UP"), t_close),
        "BIAS": safe_float(t.get("BIAS_20", t.get("BIAS", 0))),
        "MoM": safe_float(fund.get("MoM")),
        "YoY": safe_float(fund.get("YoY")),
        "成交量": safe_float(t.get("Volume")),
        "5日均量": volume_avg_5,
        "MACD柱": safe_float(t.get("MACD_Hist")),
        "前日MACD柱": safe_float(p.get("MACD_Hist")),
        "紅吞": red_engulfing,
        "黑吞": black_engulfing,
        "回測有撐": has_support,
        "反彈遇壓": hit_pressure,
        "5MA": safe_float(t.get("5MA"), t_close),
        "20MA": safe_float(t.get("20MA"), t_close),
        "5MA已上彎": ma5_up_today,
        "明日5MA扣抵價": round(tomorrow_turn_price, 2),
        "5日線即將上彎": ma5_up_today,
        "J值": safe_float(t.get("J"), 50),
        "RSI": safe_float(t.get("RSI"), 50),
        "ATR": safe_float(t.get("ATR")),
        "Momentum_Score": momentum_score,
        "Est_Vol_Ratio": round(vol_ratio, 2),
        "Volume_Confirmed": True,
        "Bullish_Count": bullish_count,
        "Bearish_Count": bearish_count,
        "Signal_Conflict": signal_conflict,
        "Conflict_Score": round(conflict_score, 2),
        "Entry_Pattern": entry_pattern,
        "Box_Breakout": box_breakout,
        "Box_Days": 10,
        "Box_Range_Pct": round(box_range_pct, 2),
        "Breakout_Volume_OK": breakout_volume_ok,
        "Tomorrow_Plan": tomorrow_plan,
        "Confidence": confidence,
        "Data_Quality": {"price": "ok", "volume": "confirmed", "source": "chart_history"},
        "Advanced_Pattern": adv_pattern_str,
        "Advanced_Pattern_Signal": adv_pattern_signal,
    }


def is_strategy_signal(
    df_slice: pd.DataFrame,
    fund: Optional[Dict[str, Any]] = None,
    mode: str = "post",
    score_threshold: int = BACKTEST_SCORE_THRESHOLD,
) -> Tuple[bool, int, Dict[str, Any]]:
    if df_slice is None or len(df_slice) < 21:
        return False, 0, {}
    from scoring import get_decision_score

    data = build_score_input(df_slice, fund or {})
    score, _, _, _ = get_decision_score(data, fund or {}, mode=mode, with_reason=False)
    return score >= score_threshold, score, data


def summarize_winrate(wins: int, total: int) -> Dict[str, Any]:
    if total <= 0:
        return {
            "raw_win_rate": 0.0,
            "adjusted_win_rate": 0.0,
            "wilson_low": 0.0,
            "wilson_high": 0.0,
            "sample_confidence": "無樣本",
        }

    raw = wins / total
    prior_wins = 5
    prior_total = 10
    bayes = (wins + prior_wins) / (total + prior_total)
    reliability = min(1.0, total / 30)
    adjusted = bayes * (1 - reliability) + raw * reliability

    z = 1.96
    denom = 1 + z * z / total
    center = (raw + z * z / (2 * total)) / denom
    margin = z * ((raw * (1 - raw) / total + z * z / (4 * total * total)) ** 0.5) / denom
    if total < 10:
        sample_confidence = "低"
    elif total < 30:
        sample_confidence = "中"
    else:
        sample_confidence = "高"

    return {
        "raw_win_rate": round(raw * 100, 1),
        "adjusted_win_rate": round(adjusted * 100, 1),
        "wilson_low": round(max(0.0, center - margin) * 100, 1),
        "wilson_high": round(min(1.0, center + margin) * 100, 1),
        "sample_confidence": sample_confidence,
    }


def _trade_result(
    future_df: pd.DataFrame,
    target_price: float,
    stop_price: float,
    entry_price: float,
    *,
    fee_rate: Optional[float] = None,
    buy_fee_rate: float = DEFAULT_BUY_COMMISSION_RATE,
    sell_fee_rate: float = DEFAULT_SELL_COMMISSION_RATE,
    sell_tax_rate: float = DEFAULT_SELL_TAX_RATE,
    minimum_commission: float = DEFAULT_MIN_COMMISSION,
    shares: int = DEFAULT_TRADE_SHARES,
    exit_slippage_rate: float = 0.0,
    enable_trailing: bool = False,
    atr_val: float = 0.0,
    stop_mult: float = 1.0,
) -> Optional[Dict[str, Any]]:
    parsed_stop = strict_float(stop_price)
    parsed_entry = strict_float(entry_price)
    parsed_target = strict_float(target_price)
    if parsed_stop is None or parsed_entry is None or parsed_target is None:
        return None
    if not (0 < parsed_stop < parsed_entry < parsed_target):
        return None

    parameter_values = {
        "buy_fee_rate": strict_float(buy_fee_rate),
        "sell_fee_rate": strict_float(sell_fee_rate),
        "sell_tax_rate": strict_float(sell_tax_rate),
        "minimum_commission": strict_float(minimum_commission),
        "shares": strict_float(shares),
        "exit_slippage_rate": strict_float(exit_slippage_rate),
        "atr_val": strict_float(atr_val),
        "stop_mult": strict_float(stop_mult),
    }
    if fee_rate is not None:
        parameter_values["fee_rate"] = strict_float(fee_rate)
    if any(value is None for value in parameter_values.values()):
        return None
    finite_parameters = {
        key: float(value)
        for key, value in parameter_values.items()
        if value is not None
    }
    if (
        finite_parameters["buy_fee_rate"] < 0
        or finite_parameters["sell_fee_rate"] < 0
        or finite_parameters["sell_tax_rate"] < 0
        or finite_parameters["minimum_commission"] < 0
        or finite_parameters["shares"] < 1
        or not finite_parameters["shares"].is_integer()
        or finite_parameters["exit_slippage_rate"] < 0
        or finite_parameters["exit_slippage_rate"] >= 1
        or finite_parameters["atr_val"] < 0
        or finite_parameters["stop_mult"] <= 0
        or (fee_rate is not None and finite_parameters["fee_rate"] < 0)
    ):
        return None

    stop_price = parsed_stop
    entry_price = parsed_entry
    target_price = parsed_target
    buy_fee_rate = finite_parameters["buy_fee_rate"]
    sell_fee_rate = finite_parameters["sell_fee_rate"]
    sell_tax_rate = finite_parameters["sell_tax_rate"]
    minimum_commission = finite_parameters["minimum_commission"]
    shares = int(finite_parameters["shares"])
    exit_slippage_rate = finite_parameters["exit_slippage_rate"]
    atr_val = finite_parameters["atr_val"]
    stop_mult = finite_parameters["stop_mult"]
    fee_rate = finite_parameters.get("fee_rate")

    exit_price = entry_price
    exit_reason = "未出場"
    holding_days = 0
    
    current_stop_price = stop_price
    highest_since_entry = entry_price
    trailing_distance = entry_price - stop_price
    
    for _, row in future_df.iterrows():
        holding_days += 1
        open_price = strict_float(row.get("Open"))
        low = strict_float(row.get("Low"))
        high = strict_float(row.get("High"))
        close = strict_float(row.get("Close"))
        if (
            open_price is None or low is None or high is None or close is None
            or min(open_price, low, high, close) <= 0
            or high < max(open_price, close)
            or low > min(open_price, close)
        ):
            return None

        if open_price <= current_stop_price:
            exit_price = open_price
            exit_reason = "跳空停損"
            break
        if open_price >= target_price:
            exit_price = open_price
            exit_reason = "跳空停利"
            break

        hit_stop = low <= current_stop_price
        hit_target = high >= target_price
        if hit_stop and hit_target:
            exit_price = current_stop_price
            exit_reason = "同日先算停損"
            break
        if hit_stop:
            exit_price = current_stop_price
            exit_reason = "停損"
            break
        if hit_target:
            exit_price = target_price
            exit_reason = "停利"
            break

        # OHLC bars do not reveal whether the high or low occurred first.  Apply a
        # newly raised trailing stop from the next bar to avoid same-bar lookahead.
        if enable_trailing and high > highest_since_entry:
            highest_since_entry = high
            current_stop_price = max(current_stop_price, highest_since_entry - trailing_distance)

        exit_price = close

    if future_df.empty:
        return None
    if exit_reason == "未出場":
        exit_reason = "到期出場"

    if fee_rate is not None:
        # Backward-compatible alias retained for callers that previously used one
        # symmetric commission rate. Transaction tax remains a separate sell cost.
        buy_fee_rate = sell_fee_rate = fee_rate
    # Match the live risk model: ordinary target/time exits use the observed
    # price, while a non-gap stop may fill slightly below its trigger.  An
    # opening gap already supplies an observable worse execution price.
    stop_execution = exit_reason in {"停損", "同日先算停損"}
    execution_exit_price = exit_price * (1 - exit_slippage_rate) if stop_execution else exit_price
    entry_notional = entry_price * shares
    exit_notional = execution_exit_price * shares
    buy_fee = max(entry_notional * buy_fee_rate, minimum_commission if buy_fee_rate > 0 else 0.0)
    sell_fee = max(exit_notional * sell_fee_rate, minimum_commission if sell_fee_rate > 0 else 0.0)
    sell_tax = exit_notional * sell_tax_rate
    total_cost = buy_fee + sell_fee + sell_tax
    net_profit = exit_notional - sell_fee - sell_tax - entry_notional - buy_fee
    net_return = net_profit / (entry_notional + buy_fee) * 100
    return {
        "win": net_return > 0,
        "return_pct": round(net_return, 2),
        "entry_price": round(entry_price, 2),
        "exit_price": round(exit_price, 2),
        "execution_exit_price": round(execution_exit_price, 2),
        "target_price": round(target_price, 2),
        "stop_price": round(current_stop_price, 2),
        "exit_reason": exit_reason,
        "holding_days": holding_days,
        "transaction_cost": round(total_cost, 2),
        "sell_tax": round(sell_tax, 2),
    }


def _trade_outcome(
    future_df: pd.DataFrame,
    target_price: float,
    stop_price: float,
    entry_price: float,
    *,
    fee_rate: Optional[float] = None,
    sell_tax_rate: float = DEFAULT_SELL_TAX_RATE,
) -> Optional[bool]:
    result = _trade_result(
        future_df,
        target_price,
        stop_price,
        entry_price,
        fee_rate=fee_rate,
        sell_tax_rate=sell_tax_rate,
    )
    return None if result is None else bool(result["win"])


def _next_session_plan_fill(
    row: pd.Series,
    entry_low: float,
    entry_high: float,
) -> Tuple[Optional[float], str]:
    """Resolve an executable-zone fill without inventing an intraday path.

    A session opening below the whole plan is rejected.  Treating a later rebound
    into the zone as a fresh long entry systematically buys failed support and was
    one of the observed loss paths in production.
    """
    open_price = strict_float(row.get("Open"))
    high = strict_float(row.get("High"))
    low = strict_float(row.get("Low"))
    close = strict_float(row.get("Close"))
    if (
        open_price is None or high is None or low is None or close is None
        or min(open_price, high, low, close, entry_low, entry_high) <= 0
        or entry_high < entry_low
        or high < max(open_price, close)
        or low > min(open_price, close)
    ):
        return None, "invalid_bar"
    if open_price < entry_low:
        return None, "gap_below_zone"
    if high < entry_low or low > entry_high:
        return None, "zone_not_touched"
    if entry_low <= open_price <= entry_high:
        return open_price, "OPEN_IN_ZONE"
    if open_price > entry_high and low <= entry_high:
        return entry_high, "PULLBACK_TOUCH"
    return None, "zone_not_touched"


def _bars_observable_after_fill(
    future_df: pd.DataFrame,
    fill_price: float,
    fill_rule: str,
    *,
    target_price: float | None = None,
    stop_price: float | None = None,
) -> pd.DataFrame | None:
    """Return bars observable after entry, or ``None`` for an unknowable outcome.

    On a pullback fill the day's high may precede the downward zone crossing.
    When that high reaches the target while the low never reaches the stop,
    daily OHLC cannot normally establish whether a trade hit its target after
    entry.  A close at or above the target is the exception: after the downward
    crossing filled the order, the continuous path to that closing print must
    cross the target, so that take-profit is observable.
    """
    adjusted = future_df.copy()
    if adjusted.empty or fill_rule != "PULLBACK_TOUCH":
        return adjusted
    first_index = adjusted.index[0]
    close = strict_float(adjusted.at[first_index, "Close"])
    low = strict_float(adjusted.at[first_index, "Low"])
    high = strict_float(adjusted.at[first_index, "High"])
    if close is None or low is None or high is None:
        return None
    parsed_target = strict_float(target_price)
    parsed_stop = strict_float(stop_price)
    if (
        parsed_target is not None
        and parsed_stop is not None
        and low > parsed_stop
        and high >= parsed_target
        and close < parsed_target
    ):
        return None
    adjusted.at[first_index, "Open"] = fill_price
    # The original high may have happened before the downward zone crossing.
    # The fill and closing print are the only post-fill upper observations known.
    adjusted.at[first_index, "High"] = max(fill_price, close)
    adjusted.at[first_index, "Low"] = min(low, fill_price, close)
    return adjusted


def _confirmed_pullback_open(
    signal_data: dict[str, Any],
    plan: dict[str, Any],
    bars: pd.DataFrame,
    signal_idx: int,
    max_loss: float,
    cost_model: TaiwanStockCostModel,
) -> tuple[int | None, str]:
    """Paper-only: confirm on the next close and observe a later open."""
    from entry_readiness import (
        READY_STATUS, WAIT_ABOVE_PULLBACK_REASON, WAIT_PULLBACK_STATUS, build_entry_readiness,
    )
    from market_calendar import is_scheduled_session, next_scheduled_session

    if (plan.get("Entry_Status") != WAIT_PULLBACK_STATUS
            or plan.get("Entry_Plan_Type") != "pullback"
            or plan.get("Entry_Reason") != WAIT_ABOVE_PULLBACK_REASON):
        return None, "not_above_valid_pullback"
    low = strict_float(plan.get("Entry_Low"))
    high = strict_float(plan.get("Entry_High"))
    if low is None or high is None or not 0 < low <= high:
        return None, "invalid_frozen_zone"
    i = signal_idx + 1
    day = str(bars.index[signal_idx])[:10]
    retest_day = next_scheduled_session(day) if is_scheduled_session(day) is True else None
    entry_day = next_scheduled_session(retest_day) if retest_day else None
    if (i + 1 >= len(bars) or not retest_day or not entry_day
            or str(bars.index[i])[:10] != retest_day.isoformat()
            or str(bars.index[i + 1])[:10] != entry_day.isoformat()):
        return None, "sessions_missing_or_unverified"
    retest = bars.iloc[i]
    opening = strict_float(retest.get("Open"))
    bottom = strict_float(retest.get("Low"))
    close = strict_float(retest.get("Close"))
    volume = strict_float(retest.get("Volume"))
    if opening is None or bottom is None or close is None or volume is None or volume <= 0:
        return None, "confirmation_data_missing"
    if opening < low or bottom < low:
        return None, "support_broken_on_retest"
    if not low <= close <= high:
        return None, "confirmation_close_outside_zone"
    execution_open = strict_float(bars.iloc[i + 1].get("Open"))
    if execution_open is None or not low <= execution_open <= high:
        return None, "entry_open_outside_zone"
    # Retain signal-day controls (including its volume evidence) and recheck cost
    # and no-chase with the obtainable open; do not use the entry day's high/low.
    check = build_entry_readiness(
        {**signal_data, "收盤價": execution_open}, intraday=True, baseline_plan=plan,
        max_loss_per_trade=max_loss, cost_model=cost_model,
    )
    if check.get("Entry_Status") != READY_STATUS or check.get("Entry_Ready") is not True:
        return None, "entry_risk_or_volume"
    return i + 1, "entry_open_in_frozen_zone"


def calculate_historical_performance(
    df_slice: pd.DataFrame,
    target_mult: float = 1.5,
    stop_mult: float = 1.0,
    *,
    lookback_days: int = BACKTEST_LOOKBACK_DAYS,
    hold_days: int = BACKTEST_HOLD_DAYS,
    min_gap_days: int = BACKTEST_MIN_GAP_DAYS,
    fund: Optional[Dict[str, Any]] = None,
    score_threshold: int = BACKTEST_SCORE_THRESHOLD,
    fee_rate: Optional[float] = None,
    buy_fee_rate: float = DEFAULT_BUY_COMMISSION_RATE,
    sell_fee_rate: float = DEFAULT_SELL_COMMISSION_RATE,
    sell_tax_rate: float = DEFAULT_SELL_TAX_RATE,
    minimum_commission: float = DEFAULT_MIN_COMMISSION,
    shares: int | None = None,
    max_loss_per_trade: float = BACKTEST_MAX_LOSS_PER_TRADE,
    slippage_rate: float = 0.0005,
    enable_trailing: bool = False,
    filter_low_conf: bool = False,
    filter_high_conflict: bool = False,
    research_confirm_pullback: bool = False,
) -> Dict[str, Any]:
    research_metadata: Dict[str, Any] = (
        {"backtest_schema": "research_confirmed_pullback_v1",
         "backtest_scope": "紙上對照：隔日收盤確認後，再下一交易日開盤才可能進場",
         "research_only": True, "execution_approved": False}
        if research_confirm_pullback else {}
    )
    # Every evaluated signal reaches one terminal bucket. These counts explain
    # sparse samples without relaxing any of the execution requirements.
    diagnostics: Dict[str, Any] = {
        "status": "invalid_parameters",
        "history_bars": 0 if df_slice is None else len(df_slice),
        "window_bars": 0,
        "window_start": None,
        "window_end": None,
        "evaluated": 0,
        "skipped_overlap": 0,
        "skipped_no_next_session": 0,
        "signal_pass": 0,
        "signal_rejected": 0,
        "filter_rejected": 0,
        "filter_rejected_reasons": {},
        "plan_ready": 0,
        "plan_rejected": 0,
        "plan_rejected_reasons": {},
        "plan_rejected_statuses": {},
        "filled": 0,
        "fill_rejected": 0,
        "fill_rejected_reasons": {},
        "execution_rejected": 0,
        "execution_rejected_reasons": {},
        "execution_unresolved": 0,
        "incomplete": 0,
        "completed": 0,
        "training": 0,
        "validation": 0,
    }

    if research_confirm_pullback:
        diagnostics["research_pullback_blocked"] = {}
        diagnostics["research_pullback_completed"] = 0

    def reject(stage: str, reason: str) -> None:
        diagnostics[f"{stage}_rejected"] += 1
        reasons = diagnostics[f"{stage}_rejected_reasons"]
        reasons[reason] = reasons.get(reason, 0) + 1

    empty = {
        "win_rate": 0.0,
        "closed_signals": 0,
        "wins": 0,
        "losses": 0,
        "buy_dates": [],
        "avg_return": 0.0,
        "max_drawdown": 0.0,
        "max_consecutive_losses": 0,
        "raw_win_rate": 0.0,
        "adjusted_win_rate": 0.0,
        "wilson_low": 0.0,
        "wilson_high": 0.0,
        "sample_confidence": "無樣本",
        "trades": [],
        "backtest_scope": BACKTEST_SCOPE,
        "backtest_schema": BACKTEST_SCHEMA,
        **research_metadata,
        "diagnostics": diagnostics,
        "validation_win_rate": 0.0,
        "validation_samples": 0,
        "validation_avg_return": 0.0,
        "validation_raw_win_rate": 0.0,
        "validation_wilson_low": 0.0,
        "validation_wilson_high": 0.0,
        "validation_sample_confidence": "無樣本",
        "training_win_rate": 0.0,
        "training_samples": 0,
        "training_avg_return": 0.0,
        "training_raw_win_rate": 0.0,
        "training_wilson_low": 0.0,
        "training_wilson_high": 0.0,
        "overall_win_rate": 0.0,
        "overall_samples": 0,
        "overall_avg_return": 0.0,
        "net_expectancy_pct": 0.0,
        "validation_net_expectancy_pct": 0.0,
        "execution_unresolved": 0,
    }

    scalar_parameters = {
        "target_mult": strict_float(target_mult),
        "stop_mult": strict_float(stop_mult),
        "score_threshold": strict_float(score_threshold),
        "buy_fee_rate": strict_float(buy_fee_rate),
        "sell_fee_rate": strict_float(sell_fee_rate),
        "sell_tax_rate": strict_float(sell_tax_rate),
        "minimum_commission": strict_float(minimum_commission),
        "slippage_rate": strict_float(slippage_rate),
        "max_loss_per_trade": strict_float(max_loss_per_trade),
    }
    integer_parameters = {
        "lookback_days": strict_float(lookback_days),
        "hold_days": strict_float(hold_days),
        "min_gap_days": strict_float(min_gap_days),
    }
    parsed_shares = strict_float(shares) if shares is not None else None
    parsed_fee_rate = strict_float(fee_rate) if fee_rate is not None else None
    if (
        any(value is None for value in scalar_parameters.values())
        or any(value is None or not value.is_integer() for value in integer_parameters.values())
        or (shares is not None and (parsed_shares is None or not parsed_shares.is_integer()))
        or (fee_rate is not None and parsed_fee_rate is None)
    ):
        return empty

    finite_scalars = {key: float(value) for key, value in scalar_parameters.items() if value is not None}
    finite_integers = {key: int(value) for key, value in integer_parameters.items() if value is not None}
    if (
        finite_scalars["target_mult"] <= 0
        or finite_scalars["stop_mult"] <= 0
        or not finite_scalars["score_threshold"].is_integer()
        or finite_scalars["buy_fee_rate"] < 0
        or finite_scalars["sell_fee_rate"] < 0
        or finite_scalars["sell_tax_rate"] < 0
        or finite_scalars["minimum_commission"] < 0
        or not 0 <= finite_scalars["slippage_rate"] < 1
        or finite_scalars["max_loss_per_trade"] <= 0
        or finite_integers["lookback_days"] < 1
        or finite_integers["hold_days"] < 1
        or finite_integers["min_gap_days"] < 0
        or (parsed_shares is not None and parsed_shares < 1)
        or (parsed_fee_rate is not None and parsed_fee_rate < 0)
    ):
        return empty

    target_mult = finite_scalars["target_mult"]
    stop_mult = finite_scalars["stop_mult"]
    parsed_score_threshold = int(finite_scalars["score_threshold"])
    buy_fee_rate = finite_scalars["buy_fee_rate"]
    sell_fee_rate = finite_scalars["sell_fee_rate"]
    sell_tax_rate = finite_scalars["sell_tax_rate"]
    minimum_commission = finite_scalars["minimum_commission"]
    slippage_rate = finite_scalars["slippage_rate"]
    lookback_days = finite_integers["lookback_days"]
    hold_days = finite_integers["hold_days"]
    min_gap_days = finite_integers["min_gap_days"]
    fixed_shares = int(parsed_shares) if parsed_shares is not None else None
    max_loss_per_trade = finite_scalars["max_loss_per_trade"]
    fee_rate = parsed_fee_rate
    effective_buy_fee_rate = fee_rate if fee_rate is not None else buy_fee_rate
    effective_sell_fee_rate = fee_rate if fee_rate is not None else sell_fee_rate
    cost_model = TaiwanStockCostModel(
        buy_commission_rate=effective_buy_fee_rate,
        sell_commission_rate=effective_sell_fee_rate,
        sell_tax_rate=sell_tax_rate,
        minimum_commission=minimum_commission,
        stop_slippage_rate=slippage_rate,
    )

    if df_slice is None or len(df_slice) < 21:
        diagnostics["status"] = "insufficient_history"
        return empty

    if fund:
        logger.warning(
            "calculate_historical_performance ignores a current fundamental snapshot; "
            "point-in-time history is required to avoid look-ahead bias"
        )

    recent = df_slice.tail(lookback_days)
    diagnostics.update({
        "status": "complete",
        "window_bars": len(recent),
        "window_start": str(recent.index[0])[:10],
        "window_end": str(recent.index[-1])[:10],
    })
    last_buy_idx = -999
    start_idx = len(df_slice) - len(recent)
    trades: List[Dict[str, Any]] = []
    buy_dates: List[Any] = []
    execution_unresolved = 0

    for idx in range(len(recent)):
        actual_idx = start_idx + idx
        # A signal fills on the next session, so compare entry with entry.
        if actual_idx + 1 - last_buy_idx < min_gap_days:
            diagnostics["skipped_overlap"] += 1
            continue
        if actual_idx + 1 >= len(df_slice):
            diagnostics["skipped_no_next_session"] += 1
            continue

        diagnostics["evaluated"] += 1
        temp_df = df_slice.iloc[: actual_idx + 1]
        signal, score, signal_data = is_strategy_signal(
            temp_df,
            {},
            score_threshold=parsed_score_threshold,
        )
        if not signal:
            diagnostics["signal_rejected"] += 1
            continue
        diagnostics["signal_pass"] += 1

        if filter_low_conf and signal_data.get("Confidence", 100) < 60:
            reject("filter", "low_confidence")
            continue
        if filter_high_conflict and signal_data.get("Signal_Conflict") == "高":
            reject("filter", "high_conflict")
            continue

        signal_row = temp_df.iloc[-1]
        signal_data = dict(signal_data or {})
        signal_data["Score"] = score
        try:
            from entry_readiness import READY_STATUS, build_entry_readiness

            entry_plan = build_entry_readiness(
                signal_data,
                stop_atr_mult=stop_mult,
                reward_risk=target_mult / stop_mult,
                max_loss_per_trade=max_loss_per_trade,
                cost_model=cost_model,
            )
        except (TypeError, ValueError, ZeroDivisionError):
            reject("plan", "invalid_plan_input")
            statuses = diagnostics["plan_rejected_statuses"]
            statuses["invalid_plan_input"] = statuses.get("invalid_plan_input", 0) + 1
            continue
        paper_idx = None
        if entry_plan.get("Entry_Status") != READY_STATUS:
            if research_confirm_pullback:
                paper_idx, paper_reason = _confirmed_pullback_open(
                    signal_data, entry_plan, df_slice, actual_idx, max_loss_per_trade, cost_model,
                )
                if paper_idx is None:
                    research_blocked = diagnostics["research_pullback_blocked"]
                    research_blocked[paper_reason] = research_blocked.get(paper_reason, 0) + 1
            if paper_idx is None:
                reject("plan", str(entry_plan.get("Entry_Reason") or "unspecified"))
                status = str(entry_plan.get("Entry_Status") or "unspecified")
                statuses = diagnostics["plan_rejected_statuses"]
                statuses[status] = statuses.get(status, 0) + 1
                continue
        diagnostics["plan_ready"] += 1

        entry_idx = paper_idx if paper_idx is not None else actual_idx + 1
        entry_row = df_slice.iloc[entry_idx]
        entry_low = strict_float(entry_plan.get("Entry_Low"))
        entry_high = strict_float(entry_plan.get("Entry_High"))
        target_price = strict_float(entry_plan.get("Entry_Target"))
        stop_price = strict_float(entry_plan.get("Entry_Stop"))
        if entry_low is None or entry_high is None or target_price is None or stop_price is None:
            reject("fill", "invalid_plan_levels")
            continue
        raw_entry_price, fill_rule = _next_session_plan_fill(entry_row, entry_low, entry_high)
        if raw_entry_price is None:
            reject("fill", fill_rule)
            continue
        diagnostics["filled"] += 1
        # Production tracking fills an observed open/zone price exactly.  The
        # conservative slippage assumption belongs to stop execution, not to
        # both entry and every possible exit.
        entry_price = raw_entry_price
        atr_val = safe_float(signal_row.get("ATR"), 0.0)
        if entry_price <= 0 or atr_val <= 0:
            reject("execution", "invalid_entry_or_atr")
            continue
        if (
            not all(np.isfinite(value) for value in (stop_price, entry_price, target_price))
            or not 0 < stop_price < entry_price < target_price
        ):
            reject("execution", "invalid_price_order")
            continue
        effective_reward_risk = (target_price - entry_price) / (entry_price - stop_price)
        if effective_reward_risk < BACKTEST_MIN_EFFECTIVE_REWARD_RISK:
            reject("execution", "gross_reward_risk")
            continue
        future_df = _bars_observable_after_fill(
            df_slice.iloc[entry_idx : entry_idx + hold_days],
            raw_entry_price,
            fill_rule,
            target_price=target_price,
            stop_price=stop_price,
        )
        if future_df is None:
            execution_unresolved += 1
            diagnostics["execution_unresolved"] += 1
            last_buy_idx = entry_idx
            continue
        risk_estimate = (
            estimate_stop_loss(entry_price, stop_price, fixed_shares, model=cost_model)
            if fixed_shares is not None
            else calculate_max_odd_lot_position(
                entry_price,
                stop_price,
                max_loss_per_trade,
                model=cost_model,
            )
        )
        if risk_estimate is None or risk_estimate.shares < 1:
            reject("execution", "position_sizing")
            continue
        trade_shares = risk_estimate.shares
        target_net_profit = estimate_round_trip_net_profit(
            entry_price,
            target_price,
            trade_shares,
            model=cost_model,
        )
        if (
            target_net_profit is None
            or target_net_profit <= 0
            or risk_estimate.estimated_net_loss <= 0
        ):
            reject("execution", "invalid_net_payoff")
            continue
        effective_net_reward_risk = target_net_profit / risk_estimate.estimated_net_loss
        if effective_net_reward_risk < BACKTEST_MIN_EFFECTIVE_REWARD_RISK:
            reject("execution", "net_reward_risk")
            continue
        result = _trade_result(
            future_df,
            target_price,
            stop_price,
            entry_price,
            fee_rate=fee_rate,
            buy_fee_rate=buy_fee_rate,
            sell_fee_rate=sell_fee_rate,
            sell_tax_rate=sell_tax_rate,
            minimum_commission=minimum_commission,
            shares=trade_shares,
            exit_slippage_rate=slippage_rate,
            enable_trailing=enable_trailing,
            atr_val=atr_val,
            stop_mult=stop_mult,
        )
        if result is None:
            reject("execution", "invalid_exit_data")
            continue
        # The final rows do not yet have a complete forward holding window.  Do
        # not turn those still-open observations into artificial expiry trades;
        # a target/stop hit inside the available partial window is already a
        # genuinely closed trade and remains eligible.
        if len(future_df) < hold_days and result.get("exit_reason") == "到期出場":
            diagnostics["incomplete"] += 1
            continue

        last_buy_idx = entry_idx
        result["signal_date"] = df_slice.index[actual_idx]
        result["entry_date"] = df_slice.index[entry_idx]
        result["score"] = score
        result["fill_rule"] = fill_rule
        result["planned_entry_low"] = round(entry_low, 2)
        result["planned_entry_high"] = round(entry_high, 2)
        result["effective_reward_risk"] = round(effective_reward_risk, 2)
        result["effective_net_reward_risk"] = round(effective_net_reward_risk, 2)
        result["shares"] = trade_shares
        result["planned_net_risk"] = round(risk_estimate.estimated_net_loss, 2)
        trades.append(result)
        diagnostics["completed"] += 1
        if paper_idx is not None:
            result["research_pullback_confirmed"] = True
            diagnostics["research_pullback_completed"] += 1
        buy_dates.append(df_slice.index[entry_idx])

    if not trades:
        result = dict(empty)
        result["execution_unresolved"] = execution_unresolved
        return result

    validation_count = max(1, int(np.ceil(len(trades) * 0.3))) if len(trades) >= 2 else 0
    validation_count = min(validation_count, max(0, len(trades) - 1))
    validation_trades = trades[-validation_count:] if validation_count else []
    training_trades = trades[:-validation_count] if validation_count else trades
    diagnostics["training"] = len(training_trades)
    diagnostics["validation"] = validation_count
    wins = sum(1 for trade in training_trades if trade["win"])
    losses = len(training_trades) - wins
    returns = [safe_float(trade.get("return_pct")) for trade in training_trades]
    overall_wins = sum(1 for trade in trades if trade["win"])
    overall_returns = [safe_float(trade.get("return_pct")) for trade in trades]
    equity = 1.0
    peak = 1.0
    max_drawdown = 0.0
    max_consecutive_losses = 0
    current_losses = 0
    for ret in returns:
        equity *= 1 + ret / 100
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * 100)
        if ret <= 0:
            current_losses += 1
            max_consecutive_losses = max(max_consecutive_losses, current_losses)
        else:
            current_losses = 0
    winrate_stats = summarize_winrate(wins, len(training_trades))
    overall_stats = summarize_winrate(overall_wins, len(trades))
    validation_wins = sum(1 for trade in validation_trades if trade["win"])
    validation_stats = summarize_winrate(validation_wins, validation_count)
    validation_returns = [safe_float(trade.get("return_pct")) for trade in validation_trades]
    training_buy_dates = [trade.get("entry_date") for trade in training_trades]

    return {
        "win_rate": winrate_stats["adjusted_win_rate"],
        "closed_signals": len(training_trades),
        "wins": wins,
        "losses": losses,
        "buy_dates": training_buy_dates,
        "avg_return": round(float(np.mean(returns)), 2),
        "max_drawdown": round(max_drawdown, 2),
        "max_consecutive_losses": max_consecutive_losses,
        **winrate_stats,
        "trades": trades,
        "backtest_scope": BACKTEST_SCOPE,
        "backtest_schema": BACKTEST_SCHEMA,
        **research_metadata,
        "diagnostics": diagnostics,
        "validation_win_rate": validation_stats["adjusted_win_rate"],
        "validation_samples": validation_count,
        "validation_avg_return": (
            round(float(np.mean(validation_returns)), 2) if validation_returns else 0.0
        ),
        "validation_raw_win_rate": validation_stats["raw_win_rate"],
        "validation_wilson_low": validation_stats["wilson_low"],
        "validation_wilson_high": validation_stats["wilson_high"],
        "validation_sample_confidence": validation_stats["sample_confidence"],
        "training_win_rate": winrate_stats["adjusted_win_rate"],
        "training_samples": len(training_trades),
        "training_avg_return": round(float(np.mean(returns)), 2),
        "training_raw_win_rate": winrate_stats["raw_win_rate"],
        "training_wilson_low": winrate_stats["wilson_low"],
        "training_wilson_high": winrate_stats["wilson_high"],
        "overall_win_rate": overall_stats["adjusted_win_rate"],
        "overall_samples": len(trades),
        "overall_avg_return": round(float(np.mean(overall_returns)), 2),
        "net_expectancy_pct": round(float(np.mean(returns)), 2),
        "validation_net_expectancy_pct": (
            round(float(np.mean(validation_returns)), 2) if validation_returns else 0.0
        ),
        "execution_unresolved": execution_unresolved,
    }


def calculate_historical_winrate(
    df_slice: pd.DataFrame,
    target_mult: float = 1.5,
    stop_mult: float = 1.0,
    *,
    lookback_days: int = BACKTEST_LOOKBACK_DAYS,
    hold_days: int = BACKTEST_HOLD_DAYS,
    min_gap_days: int = BACKTEST_MIN_GAP_DAYS,
    fund: Optional[Dict[str, Any]] = None,
    score_threshold: int = BACKTEST_SCORE_THRESHOLD,
    fee_rate: Optional[float] = None,
    buy_fee_rate: float = DEFAULT_BUY_COMMISSION_RATE,
    sell_fee_rate: float = DEFAULT_SELL_COMMISSION_RATE,
    sell_tax_rate: float = DEFAULT_SELL_TAX_RATE,
    minimum_commission: float = DEFAULT_MIN_COMMISSION,
    shares: int | None = None,
    max_loss_per_trade: float = BACKTEST_MAX_LOSS_PER_TRADE,
    slippage_rate: float = 0.0005,
    enable_trailing: bool = False,
    filter_low_conf: bool = False,
    filter_high_conflict: bool = False,
) -> Tuple[float, int, int, List[Any]]:
    result = calculate_historical_performance(
        df_slice,
        target_mult,
        stop_mult,
        lookback_days=lookback_days,
        hold_days=hold_days,
        min_gap_days=min_gap_days,
        fund=fund,
        score_threshold=score_threshold,
        fee_rate=fee_rate,
        buy_fee_rate=buy_fee_rate,
        sell_fee_rate=sell_fee_rate,
        sell_tax_rate=sell_tax_rate,
        minimum_commission=minimum_commission,
        shares=shares,
        max_loss_per_trade=max_loss_per_trade,
        slippage_rate=slippage_rate,
        enable_trailing=enable_trailing,
        filter_low_conf=filter_low_conf,
        filter_high_conflict=filter_high_conflict,
    )
    return result["win_rate"], result["closed_signals"], result["wins"], result["buy_dates"]
