"""Offline failure alerts: cloud faults are distinct from saved completion."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import scan_failure_alert as alerts
from research_delivery import DeliveryRejected, DeliveryUncertain
from tests.test_research_delivery import _Database, _transactional

TPE = timezone(timedelta(hours=8))


class ScanFailureAlertTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 6, 22, tzinfo=TPE)
        self.db = _Database()
        self.sender = Mock(return_value=77)
        patch("firebase_admin.firestore.transactional", _transactional).start()
        patch("research_delivery.requests.post", side_effect=AssertionError("No real Telegram posts")).start()
        self.addCleanup(patch.stopall)

    def send(self, **kwargs):
        return alerts.send_failure_alert(db=self.db, send_text=self.sender, now=self.now,
                                         target_date=alerts.scan_target_date(self.now), **kwargs)

    def test_unverified_message_never_claims_the_entire_day_failed(self):
        text = alerts.build_failure_message(repository="owner/repo", run_id="123", now=self.now)
        self.assertIn("雲端工作流程失敗", text)
        self.assertIn("https://github.com/owner/repo/actions/runs/123", text)
        self.assertIn("尚未核實當日榜單", text)
        self.assertIn("可能已由本機或其他排程完成", text)
        self.assertNotIn("台股每日掃描失敗", text)

    def test_complete_message_keeps_cloud_failure_visible_without_claiming_a_host(self):
        text = alerts.build_failure_message(now=self.now, target_date="2026-10-06", completed_date="2026-10-06")
        self.assertIn("雲端工作流程失敗", text)
        self.assertIn("已核實分析日 2026-10-06", text)
        self.assertIn("不代表這次雲端執行成功", text)
        self.assertNotIn("本機", text)
        for completed in ("2026-10-05", "secret-token", "20261006"):
            text = alerts.build_failure_message(now=self.now, target_date="2026-10-06", completed_date=completed)
            self.assertIn("尚未核實", text)
            self.assertNotIn("secret-token", text)

    def test_bad_dates_phase_and_links_are_not_copied(self):
        text = alerts.build_failure_message(now=self.now, target_date="secret-token", phase="secret-token",
                                            repository="secret-token invalid", run_id="secret-token")
        self.assertNotIn("secret-token", text)

    def test_scan_date_and_dedup_survive_midnight_and_holiday_recovery(self):
        self.assertTrue(self.send(run_id="123"))
        self.now = datetime(2026, 10, 7, 0, 10, tzinfo=TPE)
        self.assertEqual(alerts.scan_target_date(self.now), "2026-10-06")
        self.assertFalse(self.send(run_id="456"))
        self.sender.assert_called_once()
        self.assertEqual(set(self.db.documents), {("notifications", "scan_health_2026-10-06")})
        for stamp, expected in (("2026-10-07T10:00:00+08:00", "2026-10-06"),
                                ("2026-10-10T03:00:00+08:00", "2026-10-08"),
                                ("2027-10-06T16:00:00+08:00", "")):
            self.assertEqual(alerts.scan_target_date(datetime.fromisoformat(stamp)), expected)
        self.now = self.now.replace(hour=22)
        self.assertTrue(self.send())

    def test_rejected_delivery_can_retry_but_uncertain_delivery_cannot(self):
        self.sender.side_effect = [DeliveryRejected("private error"), 77]
        with self.assertRaises(DeliveryRejected):
            self.send()
        self.assertTrue(self.send())
        self.now += timedelta(days=1)
        self.sender.side_effect = DeliveryUncertain("private error")
        with self.assertRaises(DeliveryUncertain):
            self.send()
        calls = self.sender.call_count
        with self.assertRaises(DeliveryUncertain):
            self.send()
        self.assertEqual(self.sender.call_count, calls)

    def test_unavailable_ledger_or_naive_clock_never_sends(self):
        with self.assertRaises(RuntimeError):
            alerts.send_failure_alert(db=None, send_text=self.sender, now=self.now)
        with self.assertRaises(ValueError):
            alerts.send_failure_alert(db=self.db, send_text=self.sender, now=self.now.replace(tzinfo=None))
        self.sender.assert_not_called()

    def test_completion_probe_is_dated_read_only_and_fails_closed(self):
        scanner = Mock()
        scanner._completed_late_backup_rows.return_value = [{"Data_Date": "2026-10-06"}]
        self.assertEqual(alerts.completed_scan_date(scanner, self.now, "2026-10-06"), "2026-10-06")
        scanner._completed_late_backup_rows.assert_called_once_with(self.now)
        for rows in (None, [], [{"Data_Date": "2026-10-05"}], [{"Data_Date": "2026-10-06"}, {}]):
            scanner._completed_late_backup_rows.return_value = rows
            self.assertEqual(alerts.completed_scan_date(scanner, self.now, "2026-10-06"), "")
        scanner._completed_late_backup_rows.side_effect = RuntimeError("secret-token")
        self.assertEqual(alerts.completed_scan_date(scanner, self.now, "2026-10-06"), "")
        self.assertEqual(set(scanner.mock_calls[i][0] for i in range(len(scanner.mock_calls))), {"_completed_late_backup_rows"})

    def test_dependency_or_settings_failure_avoids_import_and_writes_safe_summary(self):
        for dependencies, settings, phase in (("failure", "skipped", "相依套件安裝"),
                                               ("success", "failure", "設定載入")):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory:
                summary = Path(directory) / "summary.txt"
                output = io.StringIO()
                with (patch.dict(os.environ, {"ALERT_DEPENDENCIES_OUTCOME": dependencies,
                                              "ALERT_SECRETS_OUTCOME": settings,
                                              "GITHUB_STEP_SUMMARY": str(summary)}, clear=True),
                      patch.object(alerts, "import_module") as load, redirect_stdout(output)):
                    with self.assertRaises(SystemExit) as stopped:
                        alerts.main()
                self.assertEqual(stopped.exception.code, 1)
                load.assert_not_called()
                self.assertIn(phase, summary.read_text(encoding="utf-8"))
                self.assertIn("尚未核實當日榜單", output.getvalue())
                self.assertIn("Telegram 告警未確認送達", output.getvalue())

    def test_import_exception_details_and_logs_are_suppressed(self):
        def fail(_):
            logging.error("secret-token")
            print("secret-token")
            raise ImportError("secret-token")

        output = io.StringIO()
        with (patch.dict(os.environ, {}, clear=True), patch.object(alerts, "import_module", side_effect=fail),
              redirect_stdout(output)):
            with self.assertRaises(SystemExit):
                alerts.main()
        self.assertNotIn("secret-token", output.getvalue())
        self.assertIn("未核實", output.getvalue())

    def test_main_reads_full_receipts_before_claiming_completion_without_resending_them(self):
        import scanner
        from tests.test_scan_completion import DAY, ROWS, LateBackupIntegrationTests, receipts

        self.now = datetime(2026, 10, 6, 0, 10, tzinfo=TPE)
        for missing, manifest_day, completed in ((None, DAY, DAY), ("daily_research", DAY, ""),
                                                 (None, "2026-10-02", "")):
            state = receipts()
            if missing:
                state.pop(missing)
            database = LateBackupIntegrationTests().database(state)
            writes = [document.set for collection in database.collections.values()
                      for document in collection.documents.values()]
            with (self.subTest(missing=missing, manifest_day=manifest_day),
                  patch("tests.test_scanner_telegram._Document.set") as new_write,
                  patch.object(scanner, "db", database),
                  patch.object(scanner, "_load_daily_scan_doc", return_value={"scan_date": manifest_day, "data": ROWS}),
                  patch.object(scanner, "_telegram_credentials", return_value=("secret-token", "42")),
                  patch.object(scanner, "send_daily_notifications") as notify,
                  patch.object(scanner, "call_with_backoff") as fetch,
                  patch.object(alerts, "load_alert_runtime", return_value=scanner),
                  patch.object(alerts, "datetime") as clock,
                  patch.object(alerts, "send_failure_alert", return_value=True) as send,
                  patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO())):
                clock.now.return_value = self.now
                alerts.main()
            self.assertEqual(send.call_args.kwargs["target_date"], DAY)
            self.assertEqual(send.call_args.kwargs["completed_date"], completed)
            notify.assert_not_called()
            fetch.assert_not_called()
            new_write.assert_not_called()
            for write in writes:
                write.assert_not_called()

    def test_main_does_not_repeat_an_ambiguous_alert_post(self):
        scanner = Mock()
        scanner.db = self.db
        scanner._completed_late_backup_rows.return_value = [{"Data_Date": "2026-10-06"}]
        scanner._telegram_credentials.return_value = ("secret-token", "42")
        self.sender.side_effect = DeliveryUncertain("secret-token")
        output = io.StringIO()
        with (patch.object(alerts, "load_alert_runtime", return_value=scanner),
              patch.object(alerts, "datetime") as clock,
              patch("research_delivery.telegram_send_text", self.sender),
              patch.dict(os.environ, {}, clear=True), redirect_stdout(output)):
            clock.now.return_value = self.now
            for _ in range(2):
                with self.assertRaises(SystemExit):
                    alerts.main()
        self.sender.assert_called_once()
        self.assertIn("已核實分析日 2026-10-06", output.getvalue())
        self.assertIn("Telegram 告警未確認送達", output.getvalue())
        self.assertNotIn("secret-token", output.getvalue())

    def test_workflows_pass_fixed_phase_outcomes_after_failure(self):
        root = Path(__file__).resolve().parents[1]
        for filename, task in (("daily_scan.yml", "scan"), ("prediction_prices.yml", "prices")):
            with self.subTest(filename=filename):
                workflow = (root / ".github" / "workflows" / filename).read_text(encoding="utf-8")
                for step in ("python", "dependencies", "settings", task):
                    self.assertIn(f"id: {step}", workflow)
                    self.assertIn("${{ steps." + step + ".outcome }}", workflow)
                self.assertIn("failure()", workflow)
                self.assertIn("ALERT_DEPENDENCIES_OUTCOME:", workflow)
                self.assertIn("ALERT_SECRETS_OUTCOME:", workflow)

    def test_entrypoints_import_and_fallback_without_third_party_packages(self):
        script = """
import builtins, os
original = builtins.__import__
def offline_import(name, *args, **kwargs):
    if name.split('.')[0] in {'firebase_admin', 'requests', 'pandas', 'streamlit', 'yfinance'}:
        raise ModuleNotFoundError('secret-import-details')
    return original(name, *args, **kwargs)
builtins.__import__ = offline_import
import scan_failure_alert, notification_health
for module in (scan_failure_alert, notification_health):
    try:
        module.main()
    except SystemExit as stopped:
        assert stopped.code == 1
    else:
        raise AssertionError('An unverified alert must report failure')
"""
        environment = {key: value for key, value in os.environ.items() if not key.startswith("ALERT_")}
        environment.pop("GITHUB_STEP_SUMMARY", None)
        result = subprocess.run([sys.executable, "-S", "-X", "utf8", "-c", script],
                                cwd=Path(__file__).resolve().parents[1], env=environment,
                                capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("Telegram 告警未確認送達"), 2)
        self.assertNotIn("secret-import-details", result.stdout + result.stderr)
        self.assertNotIn("ModuleNotFoundError", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
