from copy import deepcopy
from datetime import datetime, timedelta, timezone
import unittest

from legacy_extension import evaluate_legacy_extension


DAY = "2026-12-07"


def at(value):
    return datetime.fromisoformat(f"{DAY}T{value}:00+08:00")


def series(prices):
    """Use five-minute bar starts, some deliberately in a different timezone."""
    start = at("09:00")
    return [
        {"timestamp": (start + i * timedelta(minutes=5)).astimezone(timezone.utc).isoformat(),
         "open": opening, "high": max(opening, close) + 0.5, "low": low, "close": close}
        for i, (opening, low, close) in enumerate(prices)
    ]


def confirmed_stock():
    return series([
        (101, 98, 99), (99, 99, 101), (101, 100.25, 101),
        (101, 100.5, 102), (102, 101, 103), (103, 101, 102),
    ])


def flat_market():
    return series([(100, 99.5, 100)] * 6)


def sharp_market(stabilized):
    return series([(98, 97, 97.5)] * 3 + [(97.5, 97 if stabilized else 95, 96.5 if not stabilized else 97.5)] * 3)


def result(stock=None, taiex=None, otc=None, **changes):
    arguments = dict(now=at("09:31"), stock_open=101, taiex_previous_close=100, otc_previous_close=100)
    return evaluate_legacy_extension(
        {"代號": "2330", "Legacy_Notice_Zone": {"Entry_Low": 100, "Entry_High": 104}},
        confirmed_stock() if stock is None else stock,
        flat_market() if taiex is None else taiex,
        flat_market() if otc is None else otc,
        **{**arguments, **changes},
    )


class LegacyExtensionTests(unittest.TestCase):
    def test_three_gates_pass_for_closed_reclaim_retest_and_stable_15_minutes(self):
        bars = confirmed_stock()
        baseline = deepcopy(bars)
        out = result(bars)
        self.assertTrue(out["passed"])
        self.assertEqual(out["checks"], {"opening": True, "confirmation": True, "market": True})
        self.assertEqual(out["price"], 102)
        self.assertEqual(out["observed_at"], f"{DAY}T09:30:00+08:00")
        self.assertEqual(bars, baseline)

    def test_open_below_frozen_zone_is_disqualified_even_after_recovery(self):
        out = result(stock_open=99)
        self.assertFalse(out["passed"])
        self.assertEqual(out["reason"], "gap_below_zone")
        self.assertFalse(out["checks"]["opening"])

    def test_missing_open_does_not_use_first_bar_as_open(self):
        self.assertEqual(result(stock_open=None)["reason"], "opening_unverified")
        self.assertEqual(result(stock_open=102)["reason"], "opening_mismatch")

    def test_touching_support_or_reclaiming_without_a_later_retest_is_not_confirmation(self):
        only_touch = series([(101, 100, 101)] * 6)
        only_reclaim = series([(101, 98, 99), (99, 99, 101)] + [(101, 100.6, 102)] * 4)
        for bars in (only_touch, only_reclaim):
            with self.subTest(bars=bars):
                self.assertEqual(result(stock=bars)["reason"], "retest_unconfirmed")

    def test_one_candle_can_close_back_above_the_level_but_retest_must_be_later(self):
        rejected_wick = series([(101, 99, 101)] + [(101, 100.6, 101)] * 5)
        self.assertEqual(result(stock=rejected_wick)["reason"], "retest_unconfirmed")
        valid = series([(101, 99, 101), (101, 100.25, 101)] + [(101, 100.6, 101)] * 4)
        self.assertTrue(result(stock=valid)["passed"])

    def test_new_15_minute_low_blocks_even_after_late_reclaim_and_retest(self):
        stock = series([
            (101, 99, 99), (99, 99, 101), (101, 100.25, 101),
            (101, 98, 99), (99, 99, 101), (101, 100.25, 101),
        ])
        self.assertEqual(result(stock=stock)["reason"], "retest_unconfirmed")

    def test_a_later_support_break_invalidates_prior_retest(self):
        stock = confirmed_stock()
        stock[-1].update(low=99, close=101)
        self.assertEqual(result(stock=stock)["reason"], "retest_unconfirmed")

    def test_both_indexes_sharply_down_need_both_15_minute_lows_to_stabilize(self):
        unstable = sharp_market(False)
        stable = sharp_market(True)
        self.assertEqual(result(taiex=unstable, otc=stable)["reason"], "market_synchronous_selloff")
        self.assertEqual(result(taiex=stable, otc=unstable)["reason"], "market_synchronous_selloff")
        self.assertTrue(result(taiex=stable, otc=stable)["passed"])
        self.assertTrue(result(taiex=unstable, otc=flat_market())["passed"])

    def test_missing_or_unverified_benchmark_is_not_an_approval(self):
        for changes in ({"taiex": []}, {"otc": flat_market()[:-1]}, {"otc_previous_close": False},
                        {"taiex_previous_close": float("nan")}):
            with self.subTest(changes=changes):
                self.assertEqual(result(**changes)["reason"], "benchmark_unverified")

    def test_price_above_frozen_zone_is_not_eligible(self):
        bars = confirmed_stock()
        bars[-1].update(close=105, high=105)
        self.assertEqual(result(stock=bars)["reason"], "price_outside_zone")

    def test_missing_duplicate_malformed_and_old_bars_cannot_substitute(self):
        bars = confirmed_stock()
        malformed = deepcopy(bars)
        malformed[0]["high"] = 97
        yesterday = [{**b, "timestamp": b["timestamp"].replace("12-07", "12-06")} for b in bars]
        for stock in (bars[:-1], bars + [bars[0]], [bars[0], *bars[2:]], malformed, yesterday):
            with self.subTest(stock=stock):
                self.assertEqual(result(stock=stock)["reason"], "stock_bars_unverified")

    def test_unclosed_or_future_candle_does_not_help_or_hurt(self):
        appended = {"timestamp": at("09:30"), "open": 101, "high": 102, "low": 98, "close": 98}
        self.assertTrue(result(stock=[*confirmed_stock(), appended])["passed"])
        only_reclaim = series([(101, 98, 99), (99, 99, 101)] + [(101, 100.6, 102)] * 4)
        appended.update(low=100.25, close=101)
        self.assertEqual(result(stock=[*only_reclaim, appended])["reason"], "retest_unconfirmed")

    def test_incomplete_15_minute_windows_cannot_confirm(self):
        self.assertEqual(result(now=at("09:25"))["reason"], "retest_unconfirmed")


if __name__ == "__main__":
    unittest.main()
