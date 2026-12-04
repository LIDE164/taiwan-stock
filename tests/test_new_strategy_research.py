"""Offline research may explain exclusions, never create execution approval."""

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from entry_readiness import READY_STATUS
from legacy_entry_readiness import build_legacy_entry_plan
from market_calendar import is_scheduled_session
import new_strategy_research as research


DAY = "2026-11-26"
TPE = timezone(timedelta(hours=8))


def sessions():
    result = []
    day = date.fromisoformat(DAY)
    while len(result) < 21:
        if is_scheduled_session(day) is True:
            result.append(pd.Timestamp(day))
        day -= timedelta(days=1)
    return pd.DatetimeIndex(list(reversed(result)))


def bars(start=90.0, end=100.0):
    closes = np.linspace(start, end, 21)
    return pd.DataFrame({"Open": closes, "High": closes + 1, "Low": closes - 1,
                         "Close": closes, "Volume": 1000}, index=sessions())


def record(ticker="2330", close=100.0, **fields):
    return {"代號": ticker, "名稱": "研究股票", "Data_Date": DAY, "收盤價": close,
            "Score": 70, "Confidence": 90, "RSI": 50, "BIAS": 1, "BB_UP": close * 1.3,
            "漲跌幅": 1, "Est_Vol_Ratio": 1.2, "Volume_Confirmed": True,
            "Signal_Conflict": "低", "Entry_Pattern": "回測支撐型",
            "20MA": close, "ATR": 5, "最高價": close + 1,
            "Entry_Ready": False, "Entry_Status": "等待觸發", "Entry_Reason": "大盤空頭暫停新多單",
            "Market_Regime": "空頭", "Critical_Data_Ready": True,
            "Legacy_Entry_Plan": {"Entry_Status": "保留來源舊判定", "Entry_Ready": False}, **fields}


class NewStrategyResearchTests(unittest.TestCase):
    def report(self, records=None, histories=None, benchmark=None, **kwargs):
        return research.build_new_strategy_research(
            records if records is not None else [record()], DAY,
            histories=histories if histories is not None else {"2330": bars()},
            benchmark_history=benchmark if benchmark is not None else bars(110, 100), **kwargs)

    def test_contrarian_returns_use_identical_endpoints_and_never_become_winrates(self):
        report = self.report()
        self.assertEqual(report["schema"], "new_strategy_research_v1")
        self.assertTrue(report["research_only"])
        self.assertEqual(report["scope"]["source"], "saved_scan_candidates")
        row = report["rows"][0]
        self.assertEqual(row["research_status"], "逆勢強勢觀察")
        self.assertAlmostEqual(row["return_20d_pct"], (100 / 90 - 1) * 100)
        self.assertAlmostEqual(row["return_5d_pct"], (100 / 97.5 - 1) * 100)
        self.assertAlmostEqual(row["benchmark_return_5d_pct"], (100 / 102.5 - 1) * 100)
        self.assertAlmostEqual(row["excess_return_20d_pct"], (100 / 90 - 100 / 110) * 100)
        self.assertEqual(row["return_start_20d"], sessions()[0].date().isoformat())
        self.assertEqual(row["return_start_5d"], sessions()[-6].date().isoformat())
        for prohibited in ("Score", "WinRate", "Entry_Ready", "Entry_Low", "Entry_High", "shares"):
            self.assertNotIn(prohibited, row)
        self.assertIs(row["execution_approved"], False)
        self.assertEqual(report["counts"]["aligned"], 1)

    def test_inputs_and_production_or_legacy_snapshots_are_not_mutated(self):
        source = record(Critical_Data_Issues=["保存的資料問題"], Entry_Low=99.0)
        before = deepcopy(source)
        history, benchmark = bars(), bars(110, 100)
        history_before, benchmark_before = history.copy(deep=True), benchmark.copy(deep=True)
        report = self.report([source], {"2330": history}, benchmark)
        row = report["rows"][0]
        self.assertEqual(source, before)
        pd.testing.assert_frame_equal(history, history_before)
        pd.testing.assert_frame_equal(benchmark, benchmark_before)
        self.assertEqual(row["legacy_evaluation"], build_legacy_entry_plan(source))
        self.assertEqual(row["legacy_saved_snapshot"], source["Legacy_Entry_Plan"])
        self.assertFalse(row["production_snapshot"]["Entry_Ready"])
        row["production_snapshot"]["Critical_Data_Issues"].append("改研究副本")
        row["legacy_saved_snapshot"]["Entry_Ready"] = True
        self.assertEqual(source, before)

    def test_existing_new_approval_is_preserved_only_inside_its_original_snapshot(self):
        source = record(Entry_Status=READY_STATUS, Entry_Ready=True, Entry_Reason="原正式核准")
        report = self.report([source], {"2330": bars(110, 100)}, bars(90, 100))
        row = report["rows"][0]
        self.assertEqual(row["research_status"], "既有新制符合（研究對照）")
        self.assertTrue(row["production_snapshot"]["Entry_Ready"])
        self.assertIs(row["new_strategy_decision"]["rule_ready"], True)
        self.assertIsNone(row["new_strategy_decision"]["official_selected"])
        self.assertIs(row["new_strategy_decision"]["display_only"], True)
        self.assertEqual(row["candidate_evidence"]["saved_score"], 70)
        self.assertEqual(row["candidate_evidence"]["analysis_date"], DAY)
        self.assertEqual(row["candidate_evidence"]["price_date"], DAY)
        self.assertFalse(row["execution_approved"])
        self.assertNotIn("Entry_Ready", row)

    def test_legacy_only_candidate_uses_frozen_rules_without_promoting_production(self):
        report = self.report(histories={"2330": bars(110, 100)}, benchmark=bars(90, 100))
        row = report["rows"][0]
        self.assertEqual(row["research_status"], "舊制符合／新制未符合（研究）")
        self.assertEqual(row["legacy_status"], READY_STATUS)
        self.assertEqual(row["production_status"], "等待觸發")
        self.assertFalse(row["execution_approved"])
        self.assertIn("共用", report["scope"]["rule_comparison"])

    def test_missing_or_inconsistent_current_approval_is_not_a_legacy_new_comparison(self):
        for changes in ({"Entry_Status": None}, {"Entry_Ready": None}, {"Entry_Ready": "false"},
                        {"Entry_Status": READY_STATUS, "Entry_Ready": False},
                        {"Entry_Status": "等待觸發", "Entry_Ready": True}):
            with self.subTest(changes=changes):
                source = record(**changes)
                self.assertEqual(self.report([source], {"2330": bars(110, 100)}, bars(90, 100))["rows"], [])
                strong = self.report([source])["rows"][0]
                self.assertEqual(strong["research_status"], "逆勢強勢觀察")
                self.assertFalse(strong["production_comparison_available"])
                self.assertTrue(strong["comparison_issues"])
                self.assertFalse(strong["execution_approved"])

    def test_missing_technical_and_legacy_fields_do_not_create_a_rule_candidate(self):
        source = {"代號": "2330", "名稱": "僅有價格", "Data_Date": DAY, "收盤價": 100}
        weak = self.report([source], {"2330": bars(110, 100)}, bars(90, 100))
        self.assertEqual(weak["rows"], [])
        strong = self.report([source])["rows"][0]
        self.assertEqual(strong["research_status"], "逆勢強勢觀察")
        self.assertNotEqual(strong["legacy_status"], READY_STATUS)
        self.assertFalse(strong["production_comparison_available"])

    def test_finite_prices_that_overflow_a_return_stay_rejected_not_infinity(self):
        history = bars()
        for field in ("Open", "High", "Low", "Close"):
            history[field] = 1e-308
            history.loc[history.index[-1], field] = 1e308
        report = self.report([record(close=1e308)], {"2330": history})
        self.assertEqual(report["rows"], [])
        self.assertIn("超出有效數值", report["rejected"][0]["reasons"][0])

    def test_waiting_breakout_is_research_only_without_inventing_trigger_or_fill(self):
        source = record(Entry_Pattern="趨勢突破型", Entry_Plan_Type="breakout")
        row = self.report([source], {"2330": bars(110, 100)}, bars(90, 100))["rows"][0]
        self.assertEqual(row["research_status"], "等待突破觸發研究")
        self.assertFalse(row["execution_approved"])
        self.assertNotIn("entry_price", row)

    def test_no_positive_strength_or_rule_reason_is_an_honest_empty_list(self):
        source = record(Score=20, Entry_Status="條件不足")
        report = self.report([source], {"2330": bars(110, 100)}, bars(90, 100))
        self.assertEqual(report["rows"], [])
        self.assertEqual(report["counts"]["rejected"], 1)
        self.assertIn("不為湊榜", report["rejected"][0]["reasons"][0])

    def test_relative_strength_is_not_labelled_contrarian_when_benchmark_rises(self):
        row = self.report(benchmark=bars(99, 100))["rows"][0]
        self.assertEqual(row["research_status"], "相對強勢觀察")

    def test_append_future_prices_cannot_change_historical_research(self):
        original = self.report()
        history, benchmark = bars(), bars(110, 100)
        future = pd.Timestamp(DAY) + pd.Timedelta(days=1)
        history.loc[future] = [np.nan, np.inf, -1, 99999, 0]
        benchmark.loc[future] = [np.nan, np.inf, -1, 1, 0]
        self.assertEqual(self.report(histories={"2330": history}, benchmark=benchmark), original)

    def test_date_close_realtime_and_source_completed_date_conflicts_reject(self):
        for fields in ({"Data_Date": "2026-11-25"}, {"收盤價": 101}, {"收盤價": None},
                       {"收盤價": np.nan}, {"收盤價": True}, {"收盤價": float("inf")},
                       {"Price_Completed_Bar_Date": "2026-11-25"}, {"Intraday_Quote_Status": "realtime"}):
            with self.subTest(fields=fields):
                report = self.report([record(**fields)])
                self.assertEqual(report["rows"], [])
                self.assertTrue(report["rejected"][0]["reasons"])

    def test_saved_two_decimal_rounding_is_allowed_but_different_price_basis_is_not(self):
        self.assertEqual(self.report([record(close=100.004)])["counts"]["selected"], 1)
        self.assertEqual(self.report([record(close=100.006)])["counts"]["selected"], 0)

    def test_missing_day_or_nonfinite_interior_bar_cannot_use_endpoint_only_returns(self):
        for malformed in (bars().drop(sessions()[8]), bars().iloc[1:], bars().iloc[:-1]):
            self.assertEqual(self.report(histories={"2330": malformed})["rows"], [])
        for field, value in (("Close", np.nan), ("Volume", float("inf")), ("High", 1),
                             ("Low", -1), ("Volume", -1), ("Open", True)):
            malformed = bars().astype(object)
            malformed.loc[sessions()[8], field] = value
            with self.subTest(field=field, value=value):
                self.assertEqual(self.report(histories={"2330": malformed})["rows"], [])

    def test_bad_benchmark_never_becomes_zero_or_current_market_return(self):
        for malformed in (pd.DataFrame(), bars().drop(sessions()[6]), bars().iloc[:-1]):
            report = self.report(benchmark=malformed)
            self.assertEqual(report["rows"], [])
            self.assertTrue(report["rejected"][0]["reasons"][0].startswith("大盤："))

    def test_benchmark_close_only_matches_full_frame_without_fabricated_candles(self):
        benchmark = bars(110, 100)[["Close"]]
        before = benchmark.copy(deep=True)
        self.assertEqual(self.report(benchmark=benchmark), self.report())
        pd.testing.assert_frame_equal(benchmark, before)
        self.assertEqual(list(benchmark.columns), ["Close"])

    def test_benchmark_non_close_fields_are_unused_not_a_reason_to_invent_or_repair_them(self):
        benchmark = bars(110, 100).astype(object)
        benchmark["Open"] = None
        benchmark["High"] = -1
        benchmark["Low"] = float("inf")
        benchmark["Volume"] = "not available"
        self.assertEqual(self.report(benchmark=benchmark), self.report())

    def test_every_benchmark_close_is_still_required_finite_positive_and_aligned(self):
        for bad in (None, np.nan, np.inf, 0, -1, True):
            benchmark = bars(110, 100)[["Close"]].astype(object)
            benchmark.loc[sessions()[10], "Close"] = bad
            with self.subTest(bad=bad):
                report = self.report(benchmark=benchmark)
                self.assertEqual(report["rows"], [])
                self.assertIn("指數收盤", report["rejected"][0]["reasons"][0])
        self.assertEqual(self.report(benchmark=bars().drop(columns="Close"))["rows"], [])
        self.assertEqual(self.report(benchmark=bars()[["Close"]].iloc[:-1])["rows"], [])

    def test_timezone_and_input_order_normalize_without_changing_day_endpoints(self):
        original = self.report()
        history, benchmark = bars(), bars(110, 100)
        history.index = history.index.tz_localize(TPE).tz_convert("UTC")
        benchmark.index = benchmark.index.tz_localize(TPE).tz_convert("UTC")
        self.assertEqual(self.report(histories={"2330": history.iloc[::-1]}, benchmark=benchmark), original)

    def test_duplicate_dates_and_non_session_priced_bar_reject(self):
        duplicate = pd.concat([bars(), bars().iloc[-1:]])
        self.assertEqual(self.report(histories={"2330": duplicate})["rows"], [])
        weekend = bars()
        weekend.loc[pd.Timestamp("2026-11-22")] = [100, 101, 99, 100, 1000]
        self.assertEqual(self.report(histories={"2330": weekend})["rows"], [])

    def test_closed_empty_placeholder_is_removed_only_by_existing_verified_rule(self):
        empty = bars()
        empty.loc[pd.Timestamp("2026-11-22")] = [np.nan, np.nan, np.nan, np.nan, 0]
        self.assertEqual(self.report(histories={"2330": empty}), self.report())

    def test_duplicate_source_tickers_reject_all_versions_instead_of_arbitrary_selection(self):
        first, second = record(), record(close=99)
        report = self.report([first, second])
        reverse = self.report([second, first])
        self.assertEqual(report, reverse)
        self.assertEqual(report["rows"], [])
        self.assertEqual(report["counts"]["rejected"], 2)
        self.assertTrue(all("重複" in row["reasons"][0] for row in report["rejected"]))

    def test_deterministic_ranking_and_limit_use_observed_returns_not_score(self):
        records = [record("2330", Score=99), record("2317", Score=65), record("2303", Score=80)]
        histories = {"2330": bars(95, 100), "2317": bars(80, 100), "2303": bars(95, 100)}
        report = self.report(records, histories, limit=2)
        reverse = self.report(list(reversed(records)), histories, limit=2)
        self.assertEqual(report, reverse)
        self.assertEqual([row["ticker"] for row in report["rows"]], ["2317", "2303"])
        self.assertEqual(report["counts"]["eligible"], 3)
        self.assertEqual(report["counts"]["limited"], 1)
        self.assertEqual([row["research_rank"] for row in report["rows"]], [1, 2])

    def test_missing_history_invalid_ticker_and_missing_fields_stay_diagnostics(self):
        for source in (record("0050"), record("23301"), record("bad<script>"), {}, None):
            with self.subTest(source=source):
                self.assertEqual(self.report([source], {})["rows"], [])
        self.assertEqual(self.report(histories={})["rows"], [])

    def test_unknown_calendar_and_invalid_parameters_fail_without_guessing(self):
        for day in ("20261126", "2026-11-26T00:00:00", "2026-11-22", "bad", None):
            with self.subTest(day=day), self.assertRaises(ValueError):
                research.build_new_strategy_research([], day, histories={}, benchmark_history=None)
        with patch.object(research, "is_scheduled_session", return_value=None), self.assertRaises(ValueError):
            self.report()
        for limit in (0, 501, True, 1.5):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                self.report(limit=limit)
        with self.assertRaises(ValueError):
            self.report([record(str(1000 + i)) for i in range(501)])

    def test_unknown_calendar_inside_window_rejects_instead_of_using_weekdays(self):
        real_calendar = research.is_scheduled_session
        with patch.object(research, "is_scheduled_session",
                          side_effect=lambda day: None if str(day) == "2026-11-10" else real_calendar(day)):
            report = self.report()
        self.assertEqual(report["rows"], [])
        self.assertIn("交易日曆未核實", report["rejected"][0]["reasons"][0])

    def test_generation_timestamp_is_optional_explicit_and_timezone_aware(self):
        self.assertIsNone(self.report()["generated_at"])
        stamp = datetime(2026, 11, 27, 0, 30, tzinfo=TPE)
        self.assertEqual(self.report(generated_at=stamp)["generated_at"], stamp.isoformat())
        self.assertEqual(self.report(generated_at=stamp.isoformat())["generated_at"], stamp.isoformat())
        for value in (datetime(2026, 11, 27), "not-a-time", "2026-11-25T12:00:00+08:00"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.report(generated_at=value)

    def test_no_data_or_no_candidates_is_valid_without_fake_rows(self):
        report = self.report([], {}, pd.DataFrame())
        self.assertEqual(report["rows"], [])
        self.assertEqual(report["counts"]["input"], 0)
        self.assertEqual(report["counts"]["selected"], 0)

    def test_legacy_input_error_cannot_prevent_valid_price_only_research(self):
        with patch.object(research, "build_legacy_entry_plan", side_effect=ValueError("PRIVATE_PROVIDER_ERROR")):
            report = self.report()
        self.assertEqual(len(report["rows"]), 1)
        self.assertEqual(report["rows"][0]["legacy_status"], "待核實舊制")
        self.assertNotIn("PRIVATE_PROVIDER_ERROR", str(report))

    def test_core_has_no_operational_side_effect_imports(self):
        import ast
        from pathlib import Path
        tree = ast.parse(Path(research.__file__).read_text(encoding="utf-8"))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.add((node.module or "").split(".")[0])
        self.assertFalse(imports & {"scanner", "firebase_admin", "requests", "research_delivery",
                                    "prediction_notifications", "top10_tracker", "top10_telegram"})


if __name__ == "__main__":
    unittest.main()
