import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import local_schedule as local


class LocalReleaseMetadataTests(unittest.TestCase):
    def test_version_is_observed_before_job_and_not_a_delivery_gate(self):
        events = []
        revision = {"status": "local_unverified", "local_sha": None, "dirty": None,
                    "reason": "git_unavailable"}

        def inspect():
            events.append("version")
            return revision

        def run(_job):
            events.append("job")
            return {"job": "scan", "status": "process_ok", "exit_code": 0}

        with patch.object(local, "safe_revision", side_effect=inspect), \
                patch.object(local, "check_environment", return_value={"status": "ready"}), \
                patch.object(local, "run_job", side_effect=run), \
                patch.object(local, "write_summary") as write, patch("builtins.print"):
            self.assertEqual(local.main(["--run", "--job", "scan"]), 0)
        self.assertEqual(events, ["version", "job"])
        self.assertEqual(write.call_args.args[0]["revision"], revision)

    def test_preview_never_runs_git_check(self):
        with patch.object(local, "safe_revision") as inspect, \
                patch.object(local, "check_environment", return_value={"status": "ready"}), \
                patch("builtins.print"):
            self.assertEqual(local.main(["--check"]), 0)
        inspect.assert_not_called()

    def test_log_retains_only_valid_version_and_dirty_state(self):
        revisions = [
            {"status": "local_clean", "local_sha": "a" * 40, "dirty": False, "paths": "PRIVATE"},
            {"status": "local_dirty", "local_sha": "b" * 40, "dirty": True, "error": "PRIVATE"},
            {"status": "local_clean", "local_sha": "PRIVATE", "dirty": False},
            {"status": "PRIVATE", "local_sha": "a" * 40, "dirty": False},
            {"status": "local_clean", "local_sha": "a" * 40, "dirty": "PRIVATE"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for revision in revisions:
                local.write_summary({"job": "scan", "status": "process_ok", "exit_code": 0,
                                     "revision": revision}, root)
            raw = (root / "logs" / "local_schedule.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("PRIVATE", raw)
        rows = [json.loads(line)["revision"] for line in raw.splitlines()]
        self.assertEqual(rows[0], {"status": "local_clean", "local_sha": "a" * 40, "dirty": False})
        self.assertEqual(rows[1], {"status": "local_dirty", "local_sha": "b" * 40, "dirty": True})
        for row in rows[2:]:
            self.assertEqual(row, {"status": "local_unverified", "local_sha": None, "dirty": None})
