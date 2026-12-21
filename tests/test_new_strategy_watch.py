from copy import deepcopy
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from new_strategy_watch import build_new_strategy_watch
from tests.test_research_ui import SCRIPT


DAY = "2026-12-03"


def record(ticker="2330", **changes):
    candidate = {
        "代號": ticker, "名稱": "測試股票", "Data_Date": DAY,
        "Price_Completed_Bar_Date": DAY, "Score": 75, "收盤價": 102,
        "20MA": 98, "最高價": 103, "ATR": 3, "BB_UP": 120, "RSI": 55, "BIAS": 4,
        "漲跌幅": 1, "Signal_Conflict": "低", "Entry_Pattern": "回測支撐型",
        "Est_Vol_Ratio": 1.2, "Volume_Confirmed": True, "Confidence": 95,
        "Critical_Data_Ready": True, "Critical_Data_Issues": [],
        "Market_Regime": "多頭", "Market_Return": 0.5,
        "Entry_Status": "等待觸發", "Entry_Ready": False, "Entry_Reason": "歷史樣本不足",
        "Backtest_Samples": 1, "Validation_Samples": 0,
    }
    return {**candidate, **changes}


class NewStrategyWatchTests(unittest.TestCase):
    def test_near_misses_form_actionable_observations_not_executable_records(self):
        source = [record(), record("2454", 收盤價=98.5, Score=77)]
        before = deepcopy(source)
        result = build_new_strategy_watch(source, DAY)
        self.assertEqual(result["valid_on"], "2026-12-04")
        self.assertFalse(result["execution_approved"])
        self.assertEqual([row["ticker"] for row in result["rows"]], ["2454", "2330"])
        self.assertEqual([row["stage"] for row in result["rows"]],
                         ["價格已在區間，歷史證據待驗證", "等待隔日回到原回測區"])
        self.assertEqual(result["rows"][1]["zone_low"], 98)
        self.assertEqual(result["rows"][1]["zone_high"], 98.5)
        self.assertTrue(all(row["official_selected"] is None for row in result["rows"]))
        self.assertTrue(all("Entry_Status" not in row and "shares" not in row for row in result["rows"]))
        self.assertEqual(source, before)

    def test_year_end_snapshot_is_evaluated_for_first_verified_2027_session(self):
        day = "2026-12-31"
        item = record(Data_Date=day, Price_Completed_Bar_Date=day)
        report = build_new_strategy_watch([item], day)
        self.assertEqual(report["valid_on"], "2027-01-04")
        self.assertEqual(report["candidate_count"], 1)
        self.assertEqual(report["rows"][0]["ticker"], item["代號"])
        self.assertFalse(report["execution_approved"])

    def test_fail_closed_on_legacy_stale_info_rules_and_missing_proof(self):
        for changes in (
            {"Data_Date": "2026-12-02"}, {"Price_Completed_Bar_Date": "2026-12-02"},
            {"research_only": True}, {"Score": 64}, {"Market_Regime": "空頭"},
            {"Market_Return": None}, {"Critical_Data_Ready": False},
            {"Critical_Data_Issues": ["季財報缺失"]}, {"Volume_Confirmed": False},
            {"Signal_Conflict": "高"}, {"RSI": 81}, {"Entry_Pattern": "趨勢突破型"},
            {"Entry_Status": "現在可執行", "Entry_Ready": True},
            {"Backtest_Samples": None}, {"Backtest_Samples": 16, "Validation_Samples": 7},
        ):
            with self.subTest(changes=changes):
                report = build_new_strategy_watch([record(**changes)], DAY)
                self.assertEqual(report["rows"], [])
                self.assertEqual(sum(report["excluded"].values()), 1)
        self.assertEqual(build_new_strategy_watch([record(), record()], DAY)["rows"], [])
        self.assertIsNone(build_new_strategy_watch([record()], "2026-12-05")["valid_on"])

    def test_streamlit_lists_saved_conditions_offline_and_rejects_stale_scan(self):
        script = SCRIPT.replace("scan_records=[]", f"scan_records={repr([record()])}").replace(
            'scan_date="2026-09-23"', f'scan_date="{DAY}"'
        )
        with patch("requests.sessions.Session.request", side_effect=AssertionError("unexpected network")):
            app = AppTest.from_string(script, default_timeout=30).run()
            app.radio[0].set_value("新制條件候選").run()
            self.assertFalse(app.exception)
            self.assertEqual(app.dataframe[0].value.iloc[0]["股票"], "2330 測試股票")
            self.assertTrue(any("不進績效" in note.value for note in app.info))
            stale = AppTest.from_string(script.replace("scan_stale=False", "scan_stale=True"), default_timeout=30).run()
            stale.radio[0].set_value("新制條件候選").run()
            self.assertFalse(stale.dataframe)
            self.assertTrue(any("不拿舊名單" in note.value for note in stale.warning))


if __name__ == "__main__":
    unittest.main()
