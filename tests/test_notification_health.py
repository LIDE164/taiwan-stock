"""Operational alerts must never bypass transactional Telegram deduplication."""
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
import os
import unittest
from unittest.mock import Mock, patch

import notification_health
from notification_health import build_health_message, send_health_alert
from prediction_health_checks import SLOT_DUE_TIMES
from research_delivery import DeliveryRejected, DeliveryUncertain
from tests.test_prediction_health_checks import receipt
from tests.test_research_delivery import _Database, _transactional

TPE = timezone(timedelta(hours=8))


class HealthAlertTests(unittest.TestCase):
    def setUp(self):
        self.db = _Database()
        self.sender = Mock(return_value=77)
        self.now = datetime(2026, 10, 6, 10, 20, tzinfo=TPE)
        patch("firebase_admin.firestore.transactional", _transactional).start()
        patch("research_delivery.requests.post", side_effect=AssertionError("No real Telegram posts")).start()
        self.addCleanup(patch.stopall)

    def send(self, **kwargs):
        return send_health_alert(db=self.db, send_text=self.sender, now=self.now, **kwargs)

    def test_one_daily_notice_independent_of_run_id(self):
        self.assertTrue(self.send(analysis_date="2026-10-02", repository="owner/repo", run_id="123"))
        self.assertFalse(self.send(run_id="456"))
        self.sender.assert_called_once()
        self.assertIn("2026-10-02", self.sender.call_args.args[0])
        self.assertEqual(set(self.db.documents), {("notifications", "prediction_health_2026-10-06")})
        self.now += timedelta(days=1)
        self.assertTrue(self.send())

    def test_failure_can_retry_but_ambiguous_delivery_cannot(self):
        self.sender.side_effect = [DeliveryRejected("rejected"), 77]
        with self.assertRaises(DeliveryRejected):
            self.send()
        self.assertTrue(self.send())
        self.now += timedelta(days=1)
        self.sender.side_effect = DeliveryUncertain("unknown")
        with self.assertRaises(DeliveryUncertain):
            self.send()
        calls = self.sender.call_count
        with self.assertRaises(DeliveryUncertain):
            self.send()
        self.assertEqual(self.sender.call_count, calls)

    def test_unavailable_ledger_never_sends_bare_alert(self):
        self.db = None
        with self.assertRaises(RuntimeError):
            self.send()
        self.sender.assert_not_called()

    def test_message_accepts_only_strict_dates_and_run_links(self):
        message = build_health_message(now=self.now, analysis_date="token-secret",
                                       repository="secret invalid", run_id="bad-id")
        self.assertNotIn("token-secret", message)
        self.assertNotIn("secret invalid", message)
        self.assertNotIn("bad-id", message)
        self.assertIn("不會用現在價格補造", message)

    def test_naive_clock_fails_before_any_post(self):
        self.now = self.now.replace(tzinfo=None)
        with self.assertRaises(ValueError):
            self.send()
        self.sender.assert_not_called()

    def run_main(self, *, manifest=None):
        scanner = Mock()
        scanner.db = self.db
        scanner._load_daily_scan_doc.return_value = manifest or {"scan_date": "2026-10-05"}
        scanner._telegram_credentials.return_value = ("secret-token", "42")
        with (patch.object(notification_health, "load_alert_runtime", return_value=scanner),
              patch.object(notification_health, "datetime") as clock,
              patch("research_delivery.telegram_send_text", self.sender),
              patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO())):
            clock.now.return_value = self.now
            notification_health.main()
        return scanner

    def test_completed_due_slots_keep_cloud_failure_visible_and_preserve_price_receipts(self):
        for threshold, slot in SLOT_DUE_TIMES:
            if threshold <= self.now.time():
                self.db.documents[("notifications", f"prediction_prices_2026-10-06_{slot}")] = receipt(slot)
        before = deepcopy(self.db.documents)
        self.run_main()
        text = self.sender.call_args.args[2]
        self.assertIn("雲端工作流程失敗", text)
        self.assertIn("已核實 2026-10-06", text)
        self.assertNotIn("secret-token", text)
        for key, value in before.items():
            self.assertEqual(self.db.documents[key], value)
        self.run_main()
        self.sender.assert_called_once()

    def test_verified_empty_watchlist_needs_no_price_posts_but_cloud_alert_remains(self):
        self.db.documents[("prediction_watchlists", "2026-10-06")] = {
            "schema": "prediction_watchlist_v1", "trading_date": "2026-10-06", "rows": [],
            "analysis_date": "2026-10-05", "frozen_at": "2026-10-06T09:05:00+08:00",
        }
        before = deepcopy(self.db.documents)
        self.run_main()
        self.assertIn("合法空名單無需寄送", self.sender.call_args.args[2])
        self.assertIn("已核實 2026-10-06", self.sender.call_args.args[2])
        self.assertEqual(set(self.db.documents) - set(before), {("notifications", "prediction_health_2026-10-06")})

    def test_stale_receipts_and_cross_midnight_are_unverified(self):
        for _, slot in SLOT_DUE_TIMES:
            self.db.documents[("notifications", f"prediction_prices_2026-10-06_{slot}")] = receipt(slot, "2026-10-05")
        self.run_main()
        self.assertIn("尚未核實", self.sender.call_args.args[2])
        self.now = datetime(2026, 10, 6, 16, 1, tzinfo=timezone.utc)
        self.run_main()
        self.assertIn("2026-10-07 00:01", self.sender.call_args.args[2])
        self.assertIn("尚未核實", self.sender.call_args.args[2])
        self.assertNotIn("已核實 2026-10-07", self.sender.call_args.args[2])

    def test_missing_dependencies_or_settings_never_import_or_send(self):
        for dependencies, settings in (("failure", "skipped"), ("success", "failure")):
            with self.subTest(dependencies=dependencies, settings=settings):
                output = io.StringIO()
                with (patch.dict(os.environ, {"ALERT_DEPENDENCIES_OUTCOME": dependencies,
                                              "ALERT_SECRETS_OUTCOME": settings}, clear=True),
                      patch("scan_failure_alert.import_module") as load,
                      patch("research_delivery.telegram_send_text", self.sender), redirect_stdout(output)):
                    with self.assertRaises(SystemExit) as stopped:
                        notification_health.main()
                self.assertEqual(stopped.exception.code, 1)
                load.assert_not_called()
                self.sender.assert_not_called()
                self.assertIn("尚未核實當日榜單", output.getvalue())
                self.assertIn("Telegram 告警未確認送達", output.getvalue())

    def test_runtime_exception_details_are_not_logged_or_sent(self):
        output = io.StringIO()
        with (patch.object(notification_health, "load_alert_runtime", side_effect=RuntimeError("secret-token")),
              patch.dict(os.environ, {}, clear=True), redirect_stdout(output)):
            with self.assertRaises(SystemExit):
                notification_health.main()
        self.assertNotIn("secret-token", output.getvalue())
        self.assertIn("雲端工作流程失敗", output.getvalue())
        self.sender.assert_not_called()


if __name__ == "__main__":
    unittest.main()
