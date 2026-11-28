"""Opt-in research UI checks; no Firebase, Telegram, or market HTTP calls."""

from copy import deepcopy
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest


SCRIPT = '''
import pandas as pd
import streamlit as st
from research_ui import render_research_workspace
records = st.session_state.setdefault("fixture_records", [
    {"代號": "2330", "名稱": "測試甲", "Data_Date": "2026-09-23", "Score": 80},
    {"代號": "2317", "名稱": "測試乙", "Data_Date": "2026-09-23", "Score": 70},
])
scan_date = st.session_state.setdefault("fixture_date", "2026-09-23")
scan_stale = st.session_state.setdefault("fixture_stale", False)
dates = pd.bdate_range(end="2026-09-23", periods=100)
frame = pd.DataFrame({"Open": [100+i/10 for i in range(100)],
                      "Close": [100+i/10 for i in range(100)],
                      "High": [102+i/10 for i in range(100)],
                      "Low": [98+i/10 for i in range(100)], "Volume": 10000}, index=dates)
def load_history(ticker):
    st.session_state.setdefault("history_calls", []).append(ticker)
    if ticker in st.session_state.get("fixture_failures", []):
        raise RuntimeError("https://example.invalid?token=PRIVATE_TOKEN")
    return frame.copy()
render_research_workspace(scan_records=records, scan_date=scan_date, scan_stale=scan_stale,
                          load_history=load_history, stock_names={"2330": "測試甲"})
'''


def report(rows=None):
    return {
        "schema": "new_strategy_research_v1", "research_only": True,
        "analysis_date": "2026-09-23", "generated_at": "2026-09-24T08:00:00+08:00",
        "scope": {"source": "saved_scan_candidates"},
        "rows": rows or [], "rejected": [],
        "counts": {"input": 2, "selected": len(rows or [])},
        "notice": "研究入選不代表核准交易。",
    }


class NewStrategyResearchUiTests(unittest.TestCase):
    def setUp(self):
        request = patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network call"))
        request.start()
        self.addCleanup(request.stop)

    def app(self):
        app = AppTest.from_string(SCRIPT, default_timeout=30).run()
        self.assertEqual(app.radio[0].value, "交易候選")
        self.assertEqual(app.radio[0].options[0], "新制研究榜")
        app.radio[0].set_value("新制研究榜").run()
        self.assertEqual(len(app.exception), 0)
        return app

    def run_research(self, app):
        app.button(key="run_new_strategy_research").click().run()
        self.assertEqual(len(app.exception), 0)

    def saved_report(self, app):
        reports = app.session_state["research_outputs"]
        return next(value for key, value in reports.items() if key.startswith("new_strategy:"))

    def test_load_and_module_selection_do_not_fetch_history(self):
        with patch("research_ui.build_new_strategy_research") as build:
            app = self.app()
            build.assert_not_called()
            self.assertNotIn("history_calls", app.session_state)
            self.assertTrue(any("不是全市場掃描" in item.value for item in app.caption))
            self.assertTrue(any("含上櫃" in item.value and "^TWII" in item.value for item in app.caption))

    def test_only_same_date_unique_saved_tickers_are_loaded_on_click(self):
        with patch("research_ui.build_new_strategy_research", return_value=report()) as build:
            app = self.app()
            original = deepcopy(app.session_state["fixture_records"])
            extra = [
                {"代號": "2454", "Data_Date": "2026-09-22"},
                {"代號": "2330", "Data_Date": "2026-09-23"},
                {"代號": "../secrets", "Data_Date": "2026-09-23"},
                {"代號": "２３３０", "Data_Date": "2026-09-23"},
            ]
            app.session_state["fixture_records"] = original + extra
            app.run()
            self.run_research(app)
            self.assertEqual(app.session_state["history_calls"], ["2317", "^TWII"])
            self.assertEqual(build.call_args.args, ([original[1]], "2026-09-23"))
            self.assertEqual(set(build.call_args.kwargs["histories"]), {"2317"})
            self.assertFalse(build.call_args.kwargs["benchmark_history"].empty)
            self.assertEqual(build.call_args.kwargs["limit"], 10)
            self.assertEqual(app.session_state["fixture_records"], original + extra)
            self.assertTrue(any("重複" in str(row["reasons"])
                                for row in self.saved_report(app)["scope_excluded"]))

    def test_scope_cap_exposes_unexamined_stocks_and_never_fetches_them(self):
        with patch("research_ui.build_new_strategy_research", return_value=report()) as build:
            app = self.app()
            app.number_input(key="new_strategy_history_limit").set_value(1).run()
            self.run_research(app)
            self.assertEqual(app.session_state["history_calls"], ["2330", "^TWII"])
            self.assertEqual(len(build.call_args.args[0]), 1)
            self.assertEqual(self.saved_report(app)["ui_scope"]["unexamined_count"], 1)
            self.assertTrue(any("未讀取 1 檔不代表不合格" in item.value for item in app.caption))

    def test_outages_remain_missing_and_do_not_stop_other_reads(self):
        payload = report()
        payload["rejected"] = [{"ticker": "2330", "name": "測試甲", "reasons": ["缺少完整歷史行情"]}]
        with patch("research_ui.build_new_strategy_research", return_value=payload) as build:
            app = self.app()
            app.session_state["fixture_failures"] = ["2330", "^TWII"]
            self.run_research(app)
            self.assertEqual(app.session_state["history_calls"], ["2330", "2317", "^TWII"])
            self.assertEqual(set(build.call_args.kwargs["histories"]), {"2317"})
            self.assertTrue(build.call_args.kwargs["benchmark_history"].empty)
            saved = self.saved_report(app)
            self.assertEqual(set(saved["history_load_errors"]), {"2330", "^TWII"})
            self.assertNotIn("PRIVATE_TOKEN", str(saved))
            self.assertTrue(any("不補成 0" in item.value for item in app.warning))
            self.assertEqual(app.dataframe[0].value.iloc[0]["原因"], "缺少完整歷史行情")

    def test_more_than_five_hundred_records_cannot_expand_history_fetch_limit(self):
        with patch("research_ui.build_new_strategy_research", return_value=report()) as build:
            app = self.app()
            app.session_state["fixture_records"] = [
                {"代號": str(2000 + index), "Data_Date": "2026-09-23"} for index in range(600)
            ]
            app.run()
            app.number_input(key="new_strategy_history_limit").set_value(500).run()
            self.run_research(app)
            self.assertEqual(len(build.call_args.args[0]), 500)
            self.assertEqual(len(app.session_state["history_calls"]), 501)
            self.assertEqual(self.saved_report(app)["ui_scope"]["unexamined_count"], 100)

    def test_official_benchmark_fallback_is_preserved_in_research_only_report(self):
        import pandas as pd
        benchmark = pd.DataFrame({"Close": [100.0]}, index=pd.DatetimeIndex(["2026-09-23"]))
        provenance = {"source": "TWSE_FMTQIK_verified_close_fallback",
                      "filled_dates": ["2026-09-23"], "warnings": ["只補官方收盤"]}
        with patch("research_ui.build_new_strategy_research", return_value=report()) as build, \
                patch("research_ui.load_research_benchmark", return_value=(benchmark, provenance)) as fallback:
            app = self.app()
            fallback.assert_not_called()
            app.session_state["fixture_failures"] = ["^TWII"]
            self.run_research(app)
            fallback.assert_called_once()
            self.assertEqual(fallback.call_args.args[1], "2026-09-23")
            pd.testing.assert_frame_equal(build.call_args.kwargs["benchmark_history"], benchmark)
            saved = self.saved_report(app)
            self.assertEqual(saved["benchmark_provenance"], provenance)
            self.assertNotIn("^TWII", saved["history_load_errors"])
            self.assertTrue(any("FMTQIK" in item.value for item in app.caption))

    def test_conflicting_benchmark_never_reaches_engine_as_valid_prices(self):
        from research_benchmark import ResearchBenchmarkError
        with patch("research_ui.build_new_strategy_research", return_value=report()) as build, \
                patch("research_ui.load_research_benchmark", side_effect=ResearchBenchmarkError("收盤指數不一致")):
            app = self.app()
            self.run_research(app)
            self.assertTrue(build.call_args.kwargs["benchmark_history"].empty)
            self.assertEqual(self.saved_report(app)["history_load_errors"]["^TWII"], "收盤指數不一致")

    def test_snapshot_change_does_not_display_previous_same_date_result(self):
        with patch("research_ui.build_new_strategy_research", side_effect=lambda *args, **kwargs: report()) as build:
            app = self.app()
            self.run_research(app)
            saved = self.saved_report(app)
            self.assertTrue(app.json)
            updated = deepcopy(app.session_state["fixture_records"])
            updated[0]["Score"] = 81
            app.session_state["fixture_records"] = updated
            app.run()
            self.assertEqual(len(app.json), 0)
            self.assertEqual(build.call_count, 1)
            self.run_research(app)
            self.assertEqual(build.call_count, 2)
            hashes = {value["ui_scope"]["snapshot_fingerprint"]
                      for value in app.session_state["research_outputs"].values()}
            self.assertEqual(len(hashes), 2)
            self.assertIn(saved["ui_scope"]["snapshot_fingerprint"], hashes)

    def test_stale_missing_or_invalid_scope_does_not_run_or_show_cache(self):
        with patch("research_ui.build_new_strategy_research", return_value=report()) as build:
            app = self.app()
            self.run_research(app)
            app.session_state["fixture_stale"] = True
            app.run()
            self.assertEqual(len(app.json), 0)
            self.assertEqual(len(app.button), 0)
            app.session_state["fixture_stale"] = False
            app.session_state["fixture_date"] = "invalid"
            app.run()
            self.assertEqual(len(app.button), 0)
            app.session_state["fixture_date"] = "2099-01-01"
            app.run()
            self.assertEqual(len(app.button), 0)
            app.session_state["fixture_date"] = "2026-09-23"
            app.session_state["fixture_records"] = []
            app.run()
            self.assertEqual(len(app.button), 0)
            self.assertEqual(build.call_count, 1)
            self.assertTrue(any("沒有同分析日期" in item.value for item in app.info))

    def test_missing_metrics_and_comparison_reasons_render_without_precision(self):
        item = {
            "ticker": "2330", "name": "測試甲", "price_date": "2026-09-23", "close": 100.0,
            "return_5d_pct": None, "return_20d_pct": 5.123456789, "excess_return_5d_pct": float("nan"),
            "excess_return_20d_pct": 10.0, "research_status": "觀察候選",
            "research_reasons": ["相對強勢但仍需確認"], "production_status": "等待拉回",
            "production_reason": "風險條件尚未通過", "legacy_status": "條件不足",
            "legacy_reason": "量能不足", "research_only": True, "execution_approved": False,
        }
        with patch("research_ui.build_new_strategy_research", return_value=report([item])):
            app = self.app()
            self.run_research(app)
            table = app.dataframe[0].value
            self.assertEqual(table.iloc[0]["5日報酬"], "資料不足")
            self.assertEqual(table.iloc[0]["5日超額"], "資料不足")
            self.assertEqual(table.iloc[0]["20日報酬"], "+5.12%")
            self.assertEqual(table.iloc[0]["20日超額"], "+10.00個百分點")
            self.assertEqual(table.iloc[0]["新制判定"], "等待拉回")
            self.assertEqual(table.iloc[0]["舊制判定"], "條件不足")
            self.assertFalse(any("勝率" in column or "評分" in column for column in table.columns))
            self.assertTrue(any("research_only" in item.value for item in app.caption))

    def test_engine_failure_clears_current_result_and_redacts_provider_text(self):
        with patch("research_ui.build_new_strategy_research", side_effect=[report(), ValueError("PRIVATE_TOKEN")]):
            app = self.app()
            self.run_research(app)
            self.run_research(app)
            self.assertEqual(app.session_state["research_outputs"], {})
            self.assertEqual(len(app.json), 0)
            self.assertTrue(app.error)
            self.assertNotIn("PRIVATE_TOKEN", app.error[0].value)

    def test_real_engine_integration_remains_read_only(self):
        script = '''
import streamlit as st
from research_ui import render_research_workspace
from tests.test_new_strategy_research import DAY, bars, record
records = st.session_state.setdefault("fixture_records", [record()])
render_research_workspace(scan_records=records, scan_date=DAY, scan_stale=False,
                          load_history=lambda ticker: bars(110, 100) if ticker == "^TWII" else bars(),
                          stock_names={"2330": "研究股票"})
'''
        app = AppTest.from_string(script, default_timeout=30).run()
        app.radio[0].set_value("新制研究榜").run()
        before = deepcopy(app.session_state["fixture_records"])
        self.run_research(app)
        saved = self.saved_report(app)
        self.assertTrue(saved["research_only"])
        self.assertEqual(saved["scope"]["source"], "saved_scan_candidates")
        self.assertEqual(app.session_state["fixture_records"], before)
        self.assertEqual(len(saved["rows"]), 1)
        self.assertEqual(saved["rows"][0]["research_status"], "逆勢強勢觀察")
        self.assertEqual(app.dataframe[0].value.iloc[0]["20日報酬"], "+11.11%")
        self.assertTrue(all(not row["execution_approved"] for row in saved["rows"]))


if __name__ == "__main__":
    unittest.main()
