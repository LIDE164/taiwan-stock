"""Official-universe failover is offline, dated, complete and GET-only."""

import unittest
from copy import deepcopy
from datetime import datetime
from unittest.mock import Mock, patch

import requests

import scanner


DAY = "2026-10-27"
PRIVATE_ERROR = "https://provider.invalid/?token=never-log-this-test-secret"
PRIMARY = {
    "twse": "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
    "tpex": "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes",
}
BACKUP = {
    "twse": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
    "tpex": "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes",
}


def response(payload):
    value = Mock()
    value.json.return_value = payload
    return value


def primary_payload(market):
    if market == "twse":
        return [{"Code": "2330", "Name": "台積電", "TradeVolume": "1000", "Date": "1151027"}]
    return [{"SecuritiesCompanyCode": "6488", "CompanyName": "環球晶",
             "TradingShares": "2000", "Date": "1151027"}]


def dated_payload(market, count=1):
    if market == "twse":
        rows = [["2330" if count == 1 else str(1000 + index), "上市股票", str(1000 + index)]
                for index in range(count)]
        return {"stat": "OK", "date": "20261027", "type": "ALLBUT0999",
                "tables": [{"fields": ["證券代號", "證券名稱", "成交股數"], "data": rows}]}
    rows = [["6488" if count == 1 else str(6000 + index), "上櫃股票", str(2000 + index)]
            for index in range(count)]
    return {"stat": "ok", "date": "20261027", "tables": [{
        "title": "上櫃股票行情", "date": "115/10/27", "totalCount": len(rows),
        "fields": ["代號", "名稱", "成交股數"], "data": rows,
    }]}


def failing_response(kind, market, *, dated=False):
    if kind == "transport":
        return requests.Timeout(PRIVATE_ERROR)
    value = response(dated_payload(market) if dated else primary_payload(market))
    if kind == "http":
        value.raise_for_status.side_effect = requests.HTTPError(PRIVATE_ERROR)
    elif kind == "json":
        value.json.side_effect = ValueError(PRIVATE_ERROR)
    elif kind == "empty":
        value.json.return_value = []
    elif kind == "shape":
        value.json.return_value = {"message": PRIVATE_ERROR} if not dated else {"stat": "ok"}
    elif kind == "row":
        value.json.return_value = [None]
    elif kind == "columns":
        if dated:
            value.json.return_value["tables"][0]["fields"] = ["invalid"]
        else:
            del value.json.return_value[0]["TradeVolume" if market == "twse" else "TradingShares"]
    elif kind == "stale":
        if dated:
            value.json.return_value["date"] = "20261022"
        else:
            value.json.return_value[0]["Date"] = "1151022"
    else:
        raise AssertionError("unknown fixture")
    return value


class ScanUniverseFailoverTests(unittest.TestCase):
    def setUp(self):
        self.network = patch("requests.sessions.Session.request", side_effect=AssertionError("network forbidden"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.database = patch.object(scanner, "db", Mock())
        self.database_mock = self.database.start()
        self.addCleanup(self.database.stop)
        self.addCleanup(lambda: self.assertEqual(self.database_mock.mock_calls, []))
        self.notifier = patch.object(scanner, "send_daily_notifications")
        self.notifier_mock = self.notifier.start()
        self.addCleanup(self.notifier.stop)
        self.addCleanup(self.notifier_mock.assert_not_called)

    def routes(self):
        result = {}
        for market in PRIMARY:
            result[PRIMARY[market]] = response(primary_payload(market))
            result[BACKUP[market]] = response(dated_payload(market))
        return result

    def mock_http(self, routes):
        def get(url, **kwargs):
            self.assertIn(url, routes)
            self.assertEqual(kwargs.get("timeout"), 10)
            self.assertNotIn("data", kwargs)
            self.assertNotIn("json", kwargs)
            result = routes[url]
            if isinstance(result, BaseException):
                raise result
            return result
        return patch.object(scanner, "http_get", side_effect=get)

    def test_each_primary_failure_uses_same_exchange_strict_dated_backup(self):
        for market in PRIMARY:
            for kind in ("transport", "http", "json", "empty", "shape", "row", "columns", "stale"):
                routes = self.routes()
                routes[PRIMARY[market]] = failing_response(kind, market)
                with self.subTest(market=market, kind=kind), self.mock_http(routes) as get:
                    self.assertEqual(scanner.fetch_top_stocks(2, expected_date=DAY), ["6488", "2330"])
                calls = [call.args[0] for call in get.call_args_list]
                self.assertEqual(len(calls), 3)
                self.assertEqual(calls.count(BACKUP[market]), 1)
                other = "tpex" if market == "twse" else "twse"
                self.assertNotIn(BACKUP[other], calls)
                request = next(call for call in get.call_args_list if call.args[0] == BACKUP[market])
                expected_params = ({"date": "20261027", "type": "ALLBUT0999", "response": "json"}
                                   if market == "twse" else {"date": "2026/10/27", "response": "json"})
                self.assertEqual(request.kwargs["params"], expected_params)
                self.assertEqual(scanner.UNIVERSE_SOURCE_COUNTS, {"twse": 1, "tpex": 1})
                self.assertEqual(scanner.MARKET_SYMBOL_CACHE, {"6488": "6488.TWO", "2330": "2330.TW"})

    def test_valid_primaries_do_not_request_dated_reports_or_mutate_payloads(self):
        routes = self.routes()
        before = {market: deepcopy(routes[url].json.return_value) for market, url in PRIMARY.items()}
        with self.mock_http(routes) as get:
            self.assertEqual(scanner.fetch_top_stocks(2, expected_date=DAY), ["6488", "2330"])
        self.assertEqual([call.args[0] for call in get.call_args_list], list(PRIMARY.values()))
        for market, url in PRIMARY.items():
            self.assertEqual(routes[url].json.return_value, before[market])

    def test_unverified_or_noncanonical_target_does_not_fetch_any_report(self):
        for target in ("2026-10-23", "2026-10-26", "2026-10-31", "20261027",
                       "2026-10-27T00:00:00", " 2026-10-27", "2026-1-2", "2026-02-30",
                       "bad", 20261027, True, datetime(2026, 10, 27)):
            with self.subTest(target=target), self.mock_http(self.routes()) as get:
                with self.assertRaisesRegex(RuntimeError, "不是已核實交易日"):
                    scanner.fetch_top_stocks(2, expected_date=target)
                get.assert_not_called()
                self.assertEqual(scanner.MARKET_SYMBOL_CACHE, {})

    def test_unknown_calendar_target_never_fetches_even_if_iso_date_is_valid(self):
        with patch.object(scanner, "is_scheduled_session", return_value=None), self.mock_http(self.routes()) as get:
            with self.assertRaisesRegex(RuntimeError, "不是已核實交易日"):
                scanner.fetch_top_stocks(2, expected_date="2027-01-04")
        get.assert_not_called()

    def test_invalid_ordinary_volume_cannot_be_silently_discarded_in_dated_scan(self):
        for market in PRIMARY:
            for volume in (None, "", "NaN", "inf", "--", True, -1, "1.5", 1.0, "1,23"):
                routes = self.routes()
                row = deepcopy(primary_payload(market)[0])
                row["Code" if market == "twse" else "SecuritiesCompanyCode"] = "2317" if market == "twse" else "5483"
                row["TradeVolume" if market == "twse" else "TradingShares"] = volume
                routes[PRIMARY[market]].json.return_value.append(row)
                with self.subTest(market=market, volume=volume), self.mock_http(routes) as get:
                    self.assertEqual(scanner.fetch_top_stocks(2, expected_date=DAY), ["6488", "2330"])
                self.assertEqual(get.call_count, 3)
                self.assertIn(BACKUP[market], [call.args[0] for call in get.call_args_list])

    def test_genuine_zero_volume_keeps_normal_primary_filter_without_fallback(self):
        routes = self.routes()
        for market in PRIMARY:
            row = deepcopy(primary_payload(market)[0])
            row["Code" if market == "twse" else "SecuritiesCompanyCode"] = "2317" if market == "twse" else "5483"
            row["TradeVolume" if market == "twse" else "TradingShares"] = "0"
            routes[PRIMARY[market]].json.return_value.append(row)
        with self.mock_http(routes) as get:
            self.assertEqual(scanner.fetch_top_stocks(2, expected_date=DAY), ["6488", "2330"])
        self.assertEqual(get.call_count, 2)
        self.assertEqual(scanner.UNIVERSE_SOURCE_COUNTS, {"twse": 1, "tpex": 1})

    def test_without_target_failure_does_not_guess_a_date_or_use_backup(self):
        for target in ("", None):
            for market in PRIMARY:
                routes = self.routes()
                routes[PRIMARY[market]] = failing_response("transport", market)
                with self.subTest(target=target, market=market), self.mock_http(routes) as get:
                    with self.assertRaisesRegex(RuntimeError, "宇宙不完整"):
                        scanner.fetch_top_stocks(1, expected_date=target)
                self.assertEqual([call.args[0] for call in get.call_args_list], list(PRIMARY.values()))

    def test_without_target_valid_primaries_keep_legacy_read_only_usage(self):
        routes = self.routes()
        for url in PRIMARY.values():
            del routes[url].json.return_value[0]["Date"]
        with self.mock_http(routes) as get:
            self.assertEqual(scanner.fetch_top_stocks(2), ["6488", "2330"])
        self.assertEqual([call.args[0] for call in get.call_args_list], list(PRIMARY.values()))

    def test_backup_failure_stale_or_malformed_stops_despite_other_market_success(self):
        for market in PRIMARY:
            for kind in ("transport", "http", "json", "empty", "shape", "columns", "stale"):
                routes = self.routes()
                routes[PRIMARY[market]] = failing_response("transport", market)
                routes[BACKUP[market]] = failing_response(kind, market, dated=True)
                with self.subTest(market=market, kind=kind), self.mock_http(routes) as get:
                    with self.assertLogs(level="WARNING") as captured:
                        with self.assertRaisesRegex(RuntimeError, "宇宙不完整") as error:
                            scanner.fetch_top_stocks(1, expected_date=DAY)
                self.assertEqual(get.call_count, 3)
                self.assertEqual(scanner.MARKET_SYMBOL_CACHE, {})
                self.assertNotIn(PRIVATE_ERROR, str(error.exception))
                self.assertNotIn("never-log-this-test-secret", "\n".join(captured.output))

    def test_both_dated_reports_must_fill_requested_300_or_500_universe(self):
        for limit in (300, 500):
            routes = self.routes()
            for market in PRIMARY:
                routes[PRIMARY[market]] = failing_response("transport", market)
            with self.subTest(limit=limit), self.mock_http(routes):
                with self.assertRaisesRegex(RuntimeError, "有效成交量股票不足"):
                    scanner.fetch_top_stocks(limit, expected_date=DAY)
            self.assertEqual(scanner.MARKET_SYMBOL_CACHE, {})
            for market in PRIMARY:
                routes[BACKUP[market]] = response(dated_payload(market, limit // 2))
            with self.subTest(full_limit=limit), self.mock_http(routes) as get:
                result = scanner.fetch_top_stocks(limit, expected_date=DAY)
            self.assertEqual(len(result), limit)
            self.assertEqual(len(set(result)), limit)
            self.assertEqual(get.call_count, 4)
            self.assertEqual(scanner.UNIVERSE_SOURCE_COUNTS, {"twse": limit // 2, "tpex": limit // 2})

    def test_tpex_dated_table_count_and_nested_date_remain_strict(self):
        for field, value in (("totalCount", 2), ("date", "115/10/22")):
            routes = self.routes()
            routes[PRIMARY["tpex"]] = failing_response("empty", "tpex")
            routes[BACKUP["tpex"]].json.return_value["tables"][0][field] = value
            with self.subTest(field=field), self.mock_http(routes):
                with self.assertRaisesRegex(RuntimeError, "宇宙不完整"):
                    scanner.fetch_top_stocks(1, expected_date=DAY)


if __name__ == "__main__":
    unittest.main()
