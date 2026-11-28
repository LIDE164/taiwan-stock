"""Official benchmark fallback checks with fixtures and no network access."""

from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

import pandas as pd

from research_benchmark import HTTP_TIMEOUT, TWSE_URL, ResearchBenchmarkError, load_research_benchmark


DAY = "2026-11-26"
DATES = pd.bdate_range(end=DAY, periods=21).as_unit("ns")


def history():
    return pd.DataFrame({"Close": [39000.0 + i for i in range(21)]}, index=DATES)


def monthly_payloads():
    result = {}
    for stamp, close in history()["Close"].items():
        month = stamp.strftime("%Y%m01")
        payload = result.setdefault(month, {
            "stat": "OK", "fields": ["日期", "成交股數", "成交金額", "成交筆數", "發行量加權股價指數", "漲跌點數"],
            "data": [],
        })
        payload["data"].append([f"{stamp.year - 1911:03d}/{stamp.month:02d}/{stamp.day:02d}",
                                "1", "1", "1", f"{close:,.2f}", "1"])
    return result


class ResearchBenchmarkTests(unittest.TestCase):
    def setUp(self):
        request = patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network call"))
        request.start()
        self.addCleanup(request.stop)

    def fetcher(self, payloads=None):
        values = payloads if payloads is not None else monthly_payloads()
        return Mock(side_effect=lambda month: deepcopy(values[month]))

    def test_complete_close_needs_no_official_network_or_ohlcv(self):
        source = history()
        source["Open"] = float("nan")
        source["Volume"] = 0
        before = source.copy(deep=True)
        fetch = self.fetcher()
        frame, provenance = load_research_benchmark(source, DAY, fetch_json=fetch)
        fetch.assert_not_called()
        pd.testing.assert_frame_equal(frame, history(), check_freq=False)
        pd.testing.assert_frame_equal(source, before)
        self.assertEqual(provenance["source"], "existing_history")
        self.assertEqual(provenance["filled_dates"], [])
        self.assertEqual(list(frame.columns), ["Close"])

    def test_datetime_resolution_does_not_change_dates_or_prices(self):
        for unit in ("s", "us", "ns"):
            with self.subTest(unit=unit):
                source = history()
                source.index = source.index.as_unit(unit)
                before = source.copy(deep=True)
                fetch = self.fetcher()
                frame, _ = load_research_benchmark(source, DAY, fetch_json=fetch)
                pd.testing.assert_frame_equal(frame, history(), check_freq=False)
                pd.testing.assert_frame_equal(source, before)
                fetch.assert_not_called()

    def test_missing_close_is_filled_from_verified_official_months_only(self):
        source = history()
        source.loc[DATES[-1], "Close"] = float("nan")
        source.loc[DATES[-2], "Close"] = None
        before = source.copy(deep=True)
        fetch = self.fetcher()
        frame, provenance = load_research_benchmark(source, DAY, fetch_json=fetch)
        self.assertEqual([call.args[0] for call in fetch.call_args_list], ["20261001", "20261101"])
        pd.testing.assert_frame_equal(frame, history(), check_freq=False)
        pd.testing.assert_frame_equal(source, before)
        self.assertEqual(provenance["source"], "TWSE_FMTQIK_verified_close_fallback")
        self.assertEqual(provenance["overlap_checked_count"], 19)
        self.assertEqual(provenance["filled_dates"], ["2026-11-25", "2026-11-26"])
        self.assertTrue(provenance["warnings"])

    def test_empty_or_missing_close_series_uses_official_closes_not_fake_ohlcv(self):
        for source in (None, pd.DataFrame(), pd.DataFrame({"Open": 10}, index=DATES)):
            with self.subTest(source=type(source).__name__):
                frame, provenance = load_research_benchmark(source, DAY, fetch_json=self.fetcher())
                self.assertEqual(list(frame.columns), ["Close"])
                self.assertEqual(len(provenance["filled_dates"]), 21)

    def test_overlap_conflict_fails_closed_and_does_not_overwrite_original(self):
        source = history()
        source.loc[DATES[-1], "Close"] = float("nan")
        source.loc[DATES[0], "Close"] += 0.02
        before = source.copy(deep=True)
        with self.assertRaisesRegex(ResearchBenchmarkError, "不一致"):
            load_research_benchmark(source, DAY, fetch_json=self.fetcher())
        pd.testing.assert_frame_equal(source, before)

    def test_overlap_one_cent_tolerance_retains_existing_price(self):
        source = history()
        source.loc[DATES[-1], "Close"] = float("nan")
        source.loc[DATES[0], "Close"] += 0.01
        frame, _ = load_research_benchmark(source, DAY, fetch_json=self.fetcher())
        self.assertEqual(frame.iloc[0]["Close"], source.iloc[0]["Close"])

    def test_invalid_existing_close_or_duplicate_date_is_not_silently_replaced(self):
        for value in (0, -1, float("inf"), True, "not-a-price"):
            with self.subTest(value=value):
                source = history().astype(object)
                source.loc[DATES[0], "Close"] = value
                fetch = self.fetcher()
                with self.assertRaises(ResearchBenchmarkError):
                    load_research_benchmark(source, DAY, fetch_json=fetch)
                fetch.assert_not_called()
        duplicate = pd.concat([history(), history().iloc[:1]])
        with self.assertRaisesRegex(ResearchBenchmarkError, "重複"):
            load_research_benchmark(duplicate, DAY, fetch_json=self.fetcher())

    def test_official_status_fields_dates_rows_and_values_must_be_verified(self):
        changes = [
            lambda payload: payload.update(stat="not ready"),
            lambda payload: payload.update(fields=["日期", "Close"]),
            lambda payload: payload["fields"].append("日期"),
            lambda payload: payload["data"][0].pop(),
            lambda payload: payload["data"][0].__setitem__(0, "2026/10/29"),
            lambda payload: payload["data"][0].__setitem__(0, "115/10/99"),
            lambda payload: payload["data"][0].__setitem__(0, "115/09/29"),
            lambda payload: payload["data"][0].__setitem__(4, "NaN"),
            lambda payload: payload["data"][0].__setitem__(4, "0"),
            lambda payload: payload["data"].append(payload["data"][0]),
            lambda payload: payload.update(data=[]),
        ]
        for index, change in enumerate(changes):
            with self.subTest(index=index):
                payloads = monthly_payloads()
                change(payloads["20261001"])
                with self.assertRaises(ResearchBenchmarkError):
                    load_research_benchmark(None, DAY, fetch_json=self.fetcher(payloads))

    def test_missing_official_session_is_not_interpolated(self):
        payloads = monthly_payloads()
        payloads["20261101"]["data"].pop()
        with self.assertRaisesRegex(ResearchBenchmarkError, "完整 21"):
            load_research_benchmark(None, DAY, fetch_json=self.fetcher(payloads))

    def test_future_prices_do_not_change_historical_close_fallback(self):
        source = history()
        source.loc[DATES[-1], "Close"] = float("nan")
        source.loc[pd.Timestamp("2026-11-27"), "Close"] = 999999
        payloads = monthly_payloads()
        payloads["20261101"]["data"].append(["115/11/27", "1", "1", "1", "NaN", "1"])
        frame, provenance = load_research_benchmark(source, DAY, fetch_json=self.fetcher(payloads))
        pd.testing.assert_frame_equal(frame, history(), check_freq=False)
        self.assertEqual(provenance["filled_dates"], [DAY])

    def test_timezone_dates_normalize_to_taipei_before_matching(self):
        source = history()
        source.index = source.index.tz_localize("Asia/Taipei").tz_convert("UTC")
        fetch = self.fetcher()
        frame, _ = load_research_benchmark(source, DAY, fetch_json=fetch)
        pd.testing.assert_frame_equal(frame, history(), check_freq=False)
        fetch.assert_not_called()

    def test_invalid_or_unknown_calendar_stops_before_http(self):
        for day in ("../secrets", "20261126", "2026-11-28", "2099-01-01"):
            with self.subTest(day=day):
                fetch = self.fetcher()
                with self.assertRaises(ResearchBenchmarkError):
                    load_research_benchmark(None, day, fetch_json=fetch)
                fetch.assert_not_called()

    def test_http_has_fixed_url_bounded_timeout_and_no_redirects(self):
        payloads = monthly_payloads()
        def response_for_month(url, **kwargs):
            response = Mock(status_code=200)
            response.json.return_value = payloads[kwargs["params"]["date"]]
            return response
        with patch("research_benchmark.requests.get", side_effect=response_for_month) as get:
            frame, _ = load_research_benchmark(None, DAY)
        self.assertEqual(len(frame), 21)
        self.assertEqual(get.call_count, 2)
        for call in get.call_args_list:
            self.assertEqual(call.args, (TWSE_URL,))
            self.assertEqual(call.kwargs["timeout"], HTTP_TIMEOUT)
            self.assertFalse(call.kwargs["allow_redirects"])

    def test_http_failure_never_exposes_credentials_or_raw_response(self):
        for failure in (RuntimeError("PRIVATE_TOKEN"), ValueError("PRIVATE_TOKEN")):
            with self.subTest(failure=type(failure).__name__):
                with patch("research_benchmark.requests.get", side_effect=failure) as get:
                    with self.assertRaises(ResearchBenchmarkError) as caught:
                        load_research_benchmark(None, DAY)
                self.assertNotIn("PRIVATE_TOKEN", str(caught.exception))
                get.assert_called_once()
        with patch("research_benchmark.requests.get", return_value=Mock(status_code=302)) as get:
            with self.assertRaises(ResearchBenchmarkError):
                load_research_benchmark(None, DAY)
            get.assert_called_once()


if __name__ == "__main__":
    unittest.main()
