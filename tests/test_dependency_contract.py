"""Offline regression checks for scheduled jobs' optional dependency isolation."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class DependencyContractTests(unittest.TestCase):
    def test_core_lock_excludes_optional_broker_and_keeps_existing_core_pins(self):
        runtime = (ROOT / "requirements-runtime.txt").read_text(encoding="utf-8")
        lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
        self.assertNotIn("shioaji", runtime.lower())
        self.assertNotIn("shioaji", lock.lower())
        self.assertIn("requirements-runtime.txt", lock)
        for package in ("firebase-admin", "requests", "pandas", "yfinance", "streamlit", "pillow"):
            self.assertIn(package + "==", lock)

    def test_full_website_preserves_optional_broker_on_existing_api_line(self):
        app = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        broker = (ROOT / "requirements-broker.txt").read_text(encoding="utf-8")
        self.assertIn("-r requirements-runtime.txt", app)
        self.assertIn("-r requirements-broker.txt", app)
        requirements = [line.strip() for line in broker.splitlines() if line.strip() and not line.startswith("#")]
        self.assertEqual(requirements, ["shioaji==1.5.*"])

    def test_unattended_jobs_install_core_lock_not_full_optional_app(self):
        for name in ("daily_scan.yml", "prediction_prices.yml"):
            workflow = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
            self.assertIn("-r requirements.lock", workflow)
            self.assertNotIn("-r requirements.txt", workflow)
            self.assertNotIn("requirements-broker.txt", workflow)


if __name__ == "__main__":
    unittest.main()
