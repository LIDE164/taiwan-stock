from datetime import datetime, timedelta
import unittest
from unittest.mock import Mock, patch

from legacy_extension_notices import _market_series, _stock_series, send_legacy_extension

NOW = datetime.fromisoformat("2026-12-07T10:05:00+08:00")


class MarketAdapterTests(unittest.TestCase):
    def payload(self):
        op = NOW.replace(hour=9, minute=0)
        points = [{"t": str(int((op + timedelta(minutes=i + 1)).timestamp()) // 100),
                   "c": str(100 + i)} for i in range(65)]
        return {"rtmessage": "OK", "ch": "o00.tw", "ex": "otc", "frequency": 1,
                "infoArray": [{"ch": "o00.tw", "ex": "otc", "d": "20261207",
                               "o": "101", "y": "106", "tlong": str(int(NOW.timestamp()) * 1000)}],
                "ohlcArray": points}

    def test_builds_only_verified_expected_index_samples(self):
        sample = self.payload()
        bars, previous = _market_series(sample, exch="otc", now=NOW)
        self.assertEqual((len(bars), previous), (13, 106))
        self.assertEqual((bars[0]["low"], bars[0]["close"]), (100, 104))
        sample["ohlcArray"][1]["t"] = "99999999"
        self.assertEqual(_market_series(sample, exch="otc", now=NOW), ([], None))
        self.assertEqual(_market_series(self.payload(), exch="tse", now=NOW), ([], None))

    def test_never_accepts_future_stock_bar(self):
        base = NOW - timedelta(minutes=5)
        result = {"meta": {"symbol": "2330.TW", "exchangeTimezoneName": "Asia/Taipei", "currency": "TWD"},
                  "timestamp": [int(base.timestamp()), int(NOW.timestamp())],
                  "indicators": {"quote": [{"open": [100, 103], "high": [101, 104],
                                            "low": [99, 102], "close": [100, 103]}]}}
        payload = {"chart": {"result": [result]}}
        self.assertEqual(len(_stock_series(payload, "2330.TW", NOW)), 1)
        self.assertEqual(_stock_series(payload, "2330.TWO", NOW), [])


class ExtensionDispatchTests(unittest.TestCase):
    def watch(self):
        return {"trading_date": "2026-12-07", "analysis_date": "2026-12-04",
                "rows": [{"代號": "2330", "Execution_Versions": ["legacy"],
                          "Legacy_Notice_Zone": {"Entry_Low": 100, "Entry_High": 105}}]}

    @patch("legacy_extension_notices.evaluate_extension_watchlist", return_value=([], {"gap_below_zone": 1}))
    def test_empty_only_writes_audit_and_does_not_send(self, _evaluate):
        db, sender = Mock(), Mock()
        result = send_legacy_extension(db=db, watchlist=self.watch(), send_text=sender,
                                       clock=lambda: NOW, evidence_loader=Mock(return_value=None))
        self.assertEqual(result["status"], "no_verified_match")
        db.collection.assert_called_once_with("legacy_extension_audit")
        payload = db.collection.return_value.document.return_value.set.call_args.args[0]
        self.assertEqual(payload["outcome"], "no_verified_match")
        self.assertIsNone(payload["telegram_accepted_at"])
        sender.assert_not_called()

    def test_confirmed_batch_uses_separate_store_and_message(self):
        approved = [("2330", "測試股票", 102, NOW.isoformat(), 100, 105)]
        with patch("legacy_extension_notices.evaluate_extension_watchlist", return_value=(approved, {})), \
             patch("legacy_extension_notices.FirestoreReportStore") as store, \
             patch("legacy_extension_notices.deliver_report") as deliver:
            def emulate(*_args, **kw):
                messages, _ = kw["build_messages"]()
                kw["send_text"](messages[0])
                return True
            deliver.side_effect = emulate
            sender, db = Mock(return_value=867), Mock()
            result = send_legacy_extension(db=db, watchlist=self.watch(), send_text=sender,
                                           clock=lambda: NOW, evidence_loader=Mock(return_value=None))
        self.assertEqual(result, {"status": "sent", "count": 1})
        self.assertEqual(store.call_args.kwargs["namespace"], "legacy_extension_prices")
        self.assertIn("舊制延伸名單", sender.call_args.args[0])
        payload = db.collection.return_value.document.return_value.set.call_args.args[0]
        self.assertEqual(payload["telegram_accepted_at"], NOW)
        self.assertNotIn("867", str(payload))
        self.assertNotIn("舊制延伸名單", str(payload))

    @patch("legacy_extension_notices.evaluate_extension_watchlist", return_value=([], {"gap_below_zone": 1}))
    def test_audit_failure_does_not_create_or_retry_a_notification(self, _evaluate):
        db, sender = Mock(), Mock()
        db.collection.side_effect = OSError("test-denied")
        result = send_legacy_extension(db=db, watchlist=self.watch(), send_text=sender,
                                       clock=lambda: NOW, evidence_loader=Mock(return_value=None))
        self.assertEqual(result["status"], "no_verified_match")
        sender.assert_not_called()

    def test_failed_data_loader_is_distinct_from_an_evaluated_empty_list(self):
        db, sender = Mock(), Mock()
        with self.assertRaises(TimeoutError):
            send_legacy_extension(db=db, watchlist=self.watch(), send_text=sender,
                                  clock=lambda: NOW, evidence_loader=Mock(side_effect=TimeoutError()))
        payload = db.collection.return_value.document.return_value.set.call_args.args[0]
        self.assertEqual(payload["outcome"], "evidence_request_failed")
        self.assertEqual(payload["rows"][0]["reason"], "evidence_request_failed")
        sender.assert_not_called()


if __name__ == "__main__":
    unittest.main()
