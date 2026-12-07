from copy import deepcopy
from datetime import datetime, timedelta
import unittest

from legacy_extension_replay import replay_legacy_extension


DAY = "2026-12-07"
ANALYSIS = "2026-12-04"


def clock(stamp):
    return datetime.fromisoformat(f"{DAY}T{stamp}:00+08:00")


def make_bars(prices):
    return [{"timestamp": (clock("09:00") + i * timedelta(minutes=5)).isoformat(),
             "open": opening, "high": max(opening, close) + .5, "low": low, "close": close}
            for i, (opening, low, close) in enumerate(prices)]


def rows(*tickers):
    return [{"代號": ticker, "名稱": ticker, "Data_Date": ANALYSIS, "Execution_Versions": ["legacy"],
             "Legacy_Notice_Zone": {"Entry_Low": 100, "Entry_High": 104}} for ticker in tickers]


def snapshot(*tickers):
    return {"analysis_date": ANALYSIS, "trading_date": DAY, "rows": rows(*tickers)}


def confirm(n=16):
    pattern = [(101, 98, 99), (99, 99, 101), (101, 100.25, 101),
               (101, 100.5, 102), (102, 101, 103), (103, 101, 102)]
    return make_bars(pattern + [(102, 101, 102)] * (n - len(pattern)))


def inputs(stocks):
    return {"taiex_bars": make_bars([(100, 99.5, 100)] * 20),
            "otc_bars": make_bars([(100, 99.5, 100)] * 20),
            "taiex_previous_close": 100, "otc_previous_close": 100,
            "stock_bars": stocks, "stock_open": {ticker: 101 for ticker in stocks}}


class LegacyExtensionReplayTests(unittest.TestCase):
    def test_touches_and_gate_readiness_and_planned_attempt_are_distinct(self):
        saved = snapshot("2330")
        feed = inputs({"2330": confirm()})
        before = deepcopy((saved, feed))
        result = replay_legacy_extension(saved, feed, as_of=clock("09:40"))
        ticker = result["tickers"]["2330"]
        self.assertEqual(ticker["first_ohlc_in_zone_at"], clock("09:05").isoformat())
        self.assertEqual(ticker["first_gate_eligibility_at"], clock("09:30").isoformat())
        self.assertEqual(ticker["first_planned_selection_at"], clock("09:35").isoformat())
        self.assertEqual(ticker["selection_delay_minutes"], 5)
        self.assertEqual(result["counts"], {"ohlc_in_zone": 1, "gate_eligible": 1,
                                            "planned_selection": 1, "incomplete_evidence": 0})
        self.assertEqual((saved, feed), before)

    def test_signal_can_be_no_longer_eligible_by_the_scheduled_attempt(self):
        stock = confirm()
        stock[6].update(open=105, low=105, high=106, close=105.5)
        result = replay_legacy_extension(snapshot("2330"), inputs({"2330": stock}), as_of=clock("09:37"))
        ticker = result["tickers"]["2330"]
        self.assertEqual(ticker["first_gate_eligibility_at"], clock("09:30").isoformat())
        self.assertIsNone(ticker["first_planned_selection_at"])
        self.assertEqual(result["planned_attempts"][0]["reasons"], {"price_outside_zone": 1})

    def test_backup_slot_would_not_send_additional_rows_after_primary_selection(self):
        delayed = make_bars([(101, 98, 99)] + [(99, 98, 99)] * 13
                            + [(99, 98, 101), (101, 100.25, 101)])
        report = replay_legacy_extension(snapshot("2330", "2317"),
                                         inputs({"2330": confirm(), "2317": delayed}), as_of=clock("10:20"))
        attempts = {a["at"]: a for a in report["planned_attempts"]}
        first = attempts[clock("10:05").isoformat()]
        backup = attempts[clock("10:20").isoformat()]
        self.assertEqual(first["modeled_selection"], ["2330"])
        self.assertEqual(backup["eligible"], ["2330", "2317"])
        self.assertTrue(backup["modeled_slot_already_selected"])
        self.assertEqual(backup["modeled_selection"], [])
        self.assertIsNone(report["tickers"]["2317"]["first_planned_selection_at"])

    def test_future_bars_never_create_an_past_approval_and_asof_is_not_rounded_up(self):
        result = replay_legacy_extension(snapshot("2330"), inputs({"2330": confirm()}), as_of=clock("09:29"))
        self.assertEqual(result["five_minute_steps"], 5)
        self.assertEqual(result["counts"]["gate_eligible"], 0)
        self.assertEqual(result["planned_attempts"], [])

    def test_outside_range_gap_can_still_have_an_ohlc_in_zone_but_no_legacy_extension(self):
        stock = confirm()
        stock[0]["open"] = 99
        feed = inputs({"2330": stock})
        feed["stock_open"]["2330"] = 99
        result = replay_legacy_extension(snapshot("2330"), feed, as_of=clock("09:35"))
        self.assertEqual(result["counts"]["ohlc_in_zone"], 1)
        self.assertEqual(result["counts"]["gate_eligible"], 0)
        self.assertEqual(result["planned_attempts"][0]["reasons"], {"gap_below_zone": 1})

    def test_missing_benchmark_not_mistaken_as_a_genuine_tested_zero(self):
        feed = inputs({"2330": confirm()})
        feed["otc_bars"] = []
        result = replay_legacy_extension(snapshot("2330"), feed, as_of=clock("09:35"))
        self.assertEqual(result["counts"]["ohlc_in_zone"], 1)
        self.assertEqual(result["counts"]["incomplete_evidence"], 1)
        self.assertEqual(result["planned_attempts"][0]["reasons"], {"benchmark_unverified": 1})

    def test_snapshot_and_cutoff_must_be_dated_and_legacy_only(self):
        saved = snapshot("2330", "2317")
        saved["rows"][1]["Execution_Versions"] = ["new"]
        result = replay_legacy_extension(saved, inputs({"2330": confirm()}), as_of=clock("09:40"))
        self.assertEqual(list(result["tickers"]), ["2330"])
        with self.assertRaises(ValueError):
            replay_legacy_extension({**saved, "analysis_date": "2026-12-03"}, {}, as_of=clock("09:40"))
        with self.assertRaises(ValueError):
            replay_legacy_extension(saved, {}, as_of=clock("09:40").replace(tzinfo=None))


if __name__ == "__main__":
    unittest.main()
