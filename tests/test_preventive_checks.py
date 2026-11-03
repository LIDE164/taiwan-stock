"""Offline safeguards for the dependency/calendar early-warning workflow."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import preventive_checks as checks


ROOT = Path(__file__).resolve().parents[1]
TAIPEI = timezone(timedelta(hours=8))


def calendar_2026_only(day):
    """Fixed test fixture; extending the real annual calendar must remain safe."""
    return day.weekday() < 5 if day.year == 2026 else None


class CalendarCoverageTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 31, 9, 0, tzinfo=TAIPEI)

    def test_default_is_30_calendar_dates_including_today(self):
        result = checks.check_calendar_coverage(self.now)
        self.assertEqual(result.status, "ok")
        self.assertEqual((result.start_date, result.end_date), ("2026-10-31", "2026-11-29"))
        self.assertEqual((result.known_days, result.requested_days), (30, 30))
        self.assertEqual(result.covered_through, "2026-11-29")
        self.assertIsNone(result.first_unknown)

    def test_utc_clock_uses_taipei_date_after_midnight(self):
        now = datetime(2026, 10, 31, 16, 0, tzinfo=timezone.utc)
        result = checks.check_calendar_coverage(now, 1)
        self.assertEqual((result.start_date, result.end_date), ("2026-11-01", "2026-11-01"))
        self.assertEqual(result.known_days, 1)

    def test_year_boundary_reports_first_unknown_and_last_known(self):
        result = checks.check_calendar_coverage(datetime(2026, 12, 20, tzinfo=TAIPEI),
                                                lookup=calendar_2026_only)
        self.assertEqual(result.status, "unknown_calendar")
        self.assertEqual(result.end_date, "2027-01-18")
        self.assertEqual(result.known_days, 12)
        self.assertEqual(result.covered_through, "2026-12-31")
        self.assertEqual(result.first_unknown, "2027-01-01")

    def test_last_verified_date_is_valid_for_one_day_only(self):
        now = datetime(2026, 12, 31, tzinfo=TAIPEI)
        self.assertEqual(checks.check_calendar_coverage(now, 1, lookup=calendar_2026_only).status, "ok")
        self.assertEqual(checks.check_calendar_coverage(now, 2, lookup=calendar_2026_only).first_unknown,
                         "2027-01-01")

    def test_unknown_first_date_has_no_covered_through_even_on_weekend(self):
        result = checks.check_calendar_coverage(datetime(2027, 1, 2, tzinfo=TAIPEI), 1,
                                                lookup=calendar_2026_only)
        self.assertEqual(result.status, "unknown_calendar")
        self.assertEqual(result.known_days, 0)
        self.assertIsNone(result.covered_through)
        self.assertEqual(result.first_unknown, "2027-01-02")

    def test_stop_at_first_gap_never_skip_it_or_infer_open(self):
        lookup = Mock(side_effect=[False, True, None, True])
        result = checks.check_calendar_coverage(self.now, 4, lookup=lookup)
        self.assertEqual(result.known_days, 2)
        self.assertEqual(result.covered_through, "2026-11-01")
        self.assertEqual(result.first_unknown, "2026-11-02")
        self.assertEqual(lookup.call_count, 3)
        self.assertEqual(lookup.call_args.args, (date(2026, 11, 2),))

    def test_both_open_and_closed_dates_are_covered(self):
        for status in (True, False):
            with self.subTest(status=status):
                result = checks.check_calendar_coverage(self.now, 366, lookup=lambda day: status)
                self.assertEqual(result.status, "ok")
                self.assertEqual(result.known_days, 366)

    def test_reject_invalid_days_before_calendar_access(self):
        lookup = Mock()
        for days in (0, -1, 367, True, False, 1.0, "30", None):
            with self.subTest(days=days), self.assertRaises(ValueError):
                checks.check_calendar_coverage(self.now, days, lookup=lookup)
        lookup.assert_not_called()

    def test_naive_clock_rejected_before_calendar_access(self):
        lookup = Mock()
        with self.assertRaises(ValueError):
            checks.check_calendar_coverage(self.now.replace(tzinfo=None), lookup=lookup)
        lookup.assert_not_called()

    def test_unexpected_values_and_exceptions_are_unknown_not_external_text(self):
        for raw in (0, 1, "SECRET_FROM_PROVIDER", {}, None):
            result = checks.check_calendar_coverage(self.now, lookup=Mock(return_value=raw))
            self.assertEqual(result.status, "unknown_calendar")
            self.assertNotIn("SECRET", str(result))
        result = checks.check_calendar_coverage(self.now, lookup=Mock(side_effect=RuntimeError("SECRET_URL")))
        self.assertEqual(result.status, "unknown_calendar")
        self.assertNotIn("SECRET_URL", str(result))


class CalendarCliTests(unittest.TestCase):
    def run_main(self, argv, *, now=None, env=None):
        output, errors = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env or {}, clear=True), redirect_stdout(output), redirect_stderr(errors):
            exit_code = checks.main(argv, now=now or datetime(2026, 10, 31, tzinfo=TAIPEI))
        return exit_code, output.getvalue(), errors.getvalue()

    def test_success_json_and_safe_summary(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "summary.md"
            code, output, errors = self.run_main(["--days", "1"], env={"GITHUB_STEP_SUMMARY": str(target)})
            summary = target.read_text(encoding="utf-8")
        self.assertEqual(code, 0)
        self.assertEqual(errors, "")
        self.assertEqual(json.loads(output)["known_days"], 1)
        self.assertIn("2026-10-31 through 2026-10-31", summary)
        self.assertIn("No scan, market-data update, or Telegram delivery", summary)

    def test_unknown_calendar_exits_failure(self):
        result = checks.check_calendar_coverage(datetime(2026, 12, 31, tzinfo=TAIPEI),
                                                lookup=calendar_2026_only)
        with patch.object(checks, "check_calendar_coverage", return_value=result):
            code, output, errors = self.run_main([], now=datetime(2026, 12, 31, tzinfo=TAIPEI))
        self.assertEqual(code, 1)
        result = json.loads(output)
        self.assertEqual(result["first_unknown"], "2027-01-01")
        self.assertEqual(result["covered_through"], "2026-12-31")
        self.assertEqual(errors, "")

    def test_invalid_arguments_do_not_echo_external_values(self):
        for args in (["--days", "SECRET_TOKEN"], ["--SECRET_TOKEN"], ["--days", "0"], ["--days", "367"]):
            code, output, errors = self.run_main(args)
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(output), {"check": "calendar_coverage", "status": "invalid_input"})
            self.assertNotIn("SECRET", output + errors)
            self.assertEqual(errors, "")

    def test_summary_filesystem_error_does_not_echo_path_or_exception(self):
        with patch.object(checks.Path, "open", side_effect=OSError("SECRET_PATH_TOKEN")):
            code, output, errors = self.run_main([], env={"GITHUB_STEP_SUMMARY": "SECRET_PATH"})
        self.assertEqual(code, 1)
        self.assertNotIn("SECRET", output + errors)
        self.assertEqual(json.loads(output.splitlines()[-1])["status"], "write_failed")

    def test_stdlib_only_import_and_execution_without_scanner_or_network(self):
        code = """
import importlib.abc
import sys
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'scanner', 'firebase_admin', 'requests', 'research_delivery', 'telegram'}:
            raise AssertionError('unexpected operational import')
sys.meta_path.insert(0, Guard())
import socket
socket.socket = lambda *a, **kw: (_ for _ in ()).throw(AssertionError('network forbidden'))
from datetime import datetime, timezone
import preventive_checks
raise SystemExit(preventive_checks.main(['--days', '1'], now=datetime(2026, 10, 31, tzinfo=timezone.utc)))
"""
        env = os.environ.copy()
        env.pop("GITHUB_STEP_SUMMARY", None)
        result = subprocess.run([sys.executable, "-S", "-c", code], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "ok")


class PreventiveWorkflowContractTests(unittest.TestCase):
    def setUp(self):
        self.workflow = (ROOT / ".github/workflows/preventive_checks.yml").read_text(encoding="utf-8")

    def test_schedule_is_taipei_weekday_morning_with_manual_entry(self):
        self.assertIn("cron: '43 21 * * 0-4'", self.workflow)
        self.assertIn("workflow_dispatch:", self.workflow)
        self.assertIn("contents: read", self.workflow)
        self.assertIn("runs-on: ubuntu-latest", self.workflow)
        self.assertIn("python-version: '3.14'", self.workflow)

    def test_cold_install_and_complete_validation_are_required(self):
        self.assertIn("PIP_NO_CACHE_DIR: '1'", self.workflow)
        self.assertNotIn("cache:", self.workflow)
        self.assertNotIn("actions/cache", self.workflow)
        for command in (
            "python -m pip install -r requirements-dev.txt", "python -m pip check",
            "python -m ruff check . --select E9,F63,F7,F82", "python -m mypy preventive_checks.py release_check.py",
            "python -m unittest discover -s tests -v", "python preventive_checks.py --days 30",
        ):
            self.assertIn(command, self.workflow)
        self.assertNotIn("continue-on-error", self.workflow)
        self.assertNotIn("|| true", self.workflow)

    def test_no_credentials_operational_commands_or_write_permissions(self):
        for prohibited in (
            "secrets.", "id-token:", "contents: write", "write-all", "secrets.toml",
            "scanner.py", "scan_failure_alert.py", "prediction_prices.py", "notification_health.py",
            "telegram", "firebase", "git push", "workflow_call:", "pull_request_target:",
        ):
            self.assertNotIn(prohibited, self.workflow.lower())
        run_commands = [line.strip()[5:] for line in self.workflow.splitlines() if line.strip().startswith("run: ")]
        self.assertEqual(len(run_commands), 6)
        self.assertEqual(self.workflow.count("if: ${{ always() }}"), 1)
        self.assertIn("if: ${{ always() }}\n        run: python preventive_checks.py --days 30", self.workflow)


if __name__ == "__main__":
    unittest.main()
