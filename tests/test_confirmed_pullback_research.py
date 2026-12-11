"""Offline contract checks for the isolated confirmation comparison."""

import unittest
from unittest.mock import patch

import pandas as pd

from analysis_core import _confirmed_pullback_open, calculate_historical_performance
from entry_readiness import READY_STATUS, WAIT_ABOVE_PULLBACK_REASON, WAIT_PULLBACK_STATUS, build_entry_readiness
from execution_costs import DEFAULT_TAIWAN_STOCK_COST_MODEL
from market_calendar import is_scheduled_session
from research_technical import compare_confirmed_pullback


class ConfirmedPullbackTests(unittest.TestCase):
    def setUp(self):
        self.plan = {
            "Entry_Status": WAIT_PULLBACK_STATUS, "Entry_Plan_Type": "pullback",
            "Entry_Reason": WAIT_ABOVE_PULLBACK_REASON, "Entry_Low": 100, "Entry_High": 104,
        }
        self.bars = pd.DataFrame({
            "Open": [112, 106, 102], "High": [115, 108, 105],
            "Low": [110, 100, 98], "Close": [114, 101, 100],
            "Volume": [50, 60, 50],
        }, index=pd.to_datetime(["2026-12-04", "2026-12-07", "2026-12-08"]))

    def evaluate(self):
        return _confirmed_pullback_open(
            {"Score": 68, "收盤價": 114}, self.plan, self.bars, 0, 5000.0, DEFAULT_TAIWAN_STOCK_COST_MODEL,
        )

    def test_confirmation_must_precede_fill_at_the_later_open(self):
        with patch("entry_readiness.build_entry_readiness",
                   return_value={"Entry_Status": READY_STATUS, "Entry_Ready": True}) as risk:
            self.assertEqual(self.evaluate(), (2, "entry_open_in_frozen_zone"))
            self.assertEqual(risk.call_args.args[0]["收盤價"], 102)
            self.assertIs(risk.call_args.kwargs["baseline_plan"], self.plan)
            self.bars.iloc[2, self.bars.columns.get_loc("High")] = 200
            self.bars.iloc[2, self.bars.columns.get_loc("Low")] = 1
            self.assertEqual(self.evaluate(), (2, "entry_open_in_frozen_zone"))

    def test_never_counts_a_gap_below_even_when_later_close_is_in_zone(self):
        self.bars.loc["2026-12-07", ["Open", "Low"]] = [99, 98]
        self.assertEqual(self.evaluate(), (None, "support_broken_on_retest"))

    def test_touch_without_close_or_open_confirmation_is_not_fill(self):
        self.bars.loc["2026-12-07", "Close"] = 105
        self.assertEqual(self.evaluate(), (None, "confirmation_close_outside_zone"))
        self.bars.loc["2026-12-07", "Close"] = 101
        self.bars.loc["2026-12-08", "Open"] = 105
        self.assertEqual(self.evaluate(), (None, "entry_open_outside_zone"))

    def test_skips_missing_session_and_rejects_risk(self):
        with patch("entry_readiness.build_entry_readiness", return_value={"Entry_Ready": False}):
            self.assertEqual(self.evaluate(), (None, "entry_risk_or_volume"))
        self.bars.index = pd.to_datetime(["2026-12-04", "2026-12-08", "2026-12-09"])
        self.assertEqual(self.evaluate(), (None, "sessions_missing_or_unverified"))

    def test_does_not_reenable_other_pullback_reasons(self):
        self.plan["Entry_Reason"] = "已過熱"
        self.assertEqual(self.evaluate(), (None, "not_above_valid_pullback"))

    def test_opt_in_adds_paper_trade_without_altering_official_default(self):
        idx = pd.DatetimeIndex([day for day in pd.bdate_range("2026-10-27", "2026-12-10")
                                if is_scheduled_session(day.date()) is True])
        data = pd.DataFrame({"Open": 100.0, "Close": 100.0, "High": 100.4, "Low": 99.8,
                             "Volume": 1_000_000, "ATR": 4.0}, index=idx)
        signal = {"Score": 80, "收盤價": 104.0, "最高價": 105.0, "最低價": 103.0,
                  "20MA": 100.0, "ATR": 4.0, "BB_UP": 115.0, "RSI": 55.0, "BIAS": 2.0,
                  "漲跌幅": 0.0, "Entry_Pattern": "一般觀察型", "Signal_Conflict": "低",
                  "Est_Vol_Ratio": 1.2, "Volume_Confirmed": True, "Confidence": 100}
        self.assertEqual(build_entry_readiness(signal)["Entry_Reason"], WAIT_ABOVE_PULLBACK_REASON)
        signal_index = idx[21]
        data.loc[idx[22], "Low"] = 100.0
        with patch("analysis_core.is_strategy_signal",
                   side_effect=lambda bars, *a, **kw: (bars.index[-1] == signal_index, 80, signal)):
            formal = calculate_historical_performance(data)
            paper = calculate_historical_performance(data, research_confirm_pullback=True)
        self.assertEqual(formal["backtest_schema"], "executable_v3")
        self.assertEqual(formal["overall_samples"], 0)
        self.assertNotIn("research_only", formal)
        self.assertEqual(paper["overall_samples"], 1)
        self.assertEqual(paper["diagnostics"]["research_pullback_completed"], 1)
        self.assertFalse(paper["execution_approved"])
        self.assertEqual(paper["trades"][0]["entry_date"], idx[23])
        self.assertLess(paper["trades"][0]["return_pct"], 0)  # flat prices still incur costs

    def test_same_holdout_split_and_no_fake_return_for_empty_group(self):
        idx = pd.DatetimeIndex([d for d in pd.bdate_range("2026-02-24", "2026-12-08")
                                if is_scheduled_session(d.date()) is True])
        frame = pd.DataFrame({"Open": 102, "High": 104, "Low": 100, "Close": 101, "Volume": 100}, index=idx)
        cutoff = str(idx[-12].date())
        rows = [
            {"signal_date": str(idx[-13].date()), "exit_date": str(idx[-11].date()),
             "return_pct": -1.0, "net_profit": -100.0},
            {"signal_date": str(idx[-8].date()), "exit_date": str(idx[-5].date()),
             "return_pct": 2.0, "net_profit": 200.0},
        ]
        with patch("research_technical._existing_trades", side_effect=[(rows, {}, ""), ([], {}, "")]) as result:
            report = compare_confirmed_pullback(frame, "2026-12-08", 40, benchmark=frame)
        self.assertEqual(report["validation_start"], cutoff)
        self.assertTrue(report["research_only"])
        self.assertFalse(report["execution_approved"])
        self.assertEqual(result.call_args_list[0].args[1], result.call_args_list[1].args[1])
        base = report["versions"]["baseline"]
        self.assertEqual(base["split_crossing_excluded"], 1)
        self.assertEqual(base["metrics"]["validation"]["samples"], 1)
        self.assertEqual(base["validation_by_regime"]["強勢（指數不低於 60MA）"]["samples"], 1)
        self.assertIsNone(report["versions"]["confirmed"]["metrics"]["validation"]["avg_return_pct"])


if __name__ == "__main__":
    unittest.main()
