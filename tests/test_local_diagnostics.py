import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import local_diagnostics as diagnostic


class LocalDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.attempt = "a" * 32
        self.path = Path(self.directory.name) / f"{self.attempt}.json"
        self.environment = {diagnostic.PATH_ENV: str(self.path), diagnostic.ATTEMPT_ENV: self.attempt}
        diagnostic.set_diagnostic_stage("imports")

    def test_exception_messages_keys_urls_and_names_never_enter_sidecar(self):
        class TokenNamedError(RuntimeError):
            def __str__(self):
                raise AssertionError("Exception text must not be inspected")

        diagnostic.set_diagnostic_stage("universe")
        error = TokenNamedError("https://api.telegram.org/bot123456:FAKE_PRIVATE_TOKEN; private_key=FAKE_KEY")
        self.assertTrue(diagnostic.report_failure(error, self.environment))
        text = self.path.read_text(encoding="utf-8")
        self.assertEqual(diagnostic.read_failure(self.path, self.attempt),
                         {"stage": "universe", "category": "runtime_error"})
        for secret in ("https", "telegram", "FAKE_PRIVATE_TOKEN", "FAKE_KEY", "TokenNamedError"):
            self.assertNotIn(secret, text)
        self.assertEqual(set(json.loads(text)), {"schema", "attempt_id", "stage", "category"})

    def test_builtin_categories_are_fixed_and_do_not_copy_type_names(self):
        for error, expected in (
            (ImportError("private"), "dependency_error"), (TimeoutError("private"), "timeout"),
            (ConnectionError("private"), "connection_error"), (PermissionError("private"), "permission_error"),
            (OSError("private"), "os_error"), (ValueError("private"), "invalid_data"),
            (TypeError("private"), "invalid_data"), (RuntimeError("private"), "runtime_error"),
            (Exception("private"), "unexpected_error"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(diagnostic.exception_category(error), expected)

    def test_missing_or_invalid_environment_cannot_write(self):
        for environment in ({}, {**self.environment, diagnostic.ATTEMPT_ENV: "private-key"},
                            {**self.environment, diagnostic.PATH_ENV: "relative.json"},
                            {**self.environment, diagnostic.PATH_ENV: str(self.path.with_name("unrelated.json"))}):
            self.assertFalse(diagnostic.report_failure(RuntimeError("private"), environment))
        self.assertFalse(self.path.exists())

    def test_existing_file_is_not_overwritten_and_write_error_does_not_mask_failure(self):
        self.path.write_text("existing", encoding="utf-8")
        self.assertFalse(diagnostic.report_failure(RuntimeError("private"), self.environment))
        self.assertEqual(self.path.read_text(encoding="utf-8"), "existing")
        with patch.object(Path, "open", side_effect=OSError("private")):
            self.assertFalse(diagnostic.report_failure(RuntimeError("private"), self.environment))

    def test_reader_rejects_stale_attempt_malformed_oversized_and_untrusted_labels(self):
        valid = {"schema": 1, "attempt_id": self.attempt, "stage": "universe", "category": "runtime_error"}
        for value in ({**valid, "attempt_id": "b" * 32}, {**valid, "schema": True},
                      {**valid, "stage": "https://private"}, {**valid, "category": "FAKE_KEY"},
                      {**valid, "stage": []}, [], "private"):
            self.path.write_text(json.dumps(value), encoding="utf-8")
            self.assertIsNone(diagnostic.read_failure(self.path, self.attempt))
        for raw in (b"{partial", b"\xff", b" " * (diagnostic.MAX_BYTES + 1), b"[" * 1000 + b"]" * 1000):
            self.path.write_bytes(raw)
            self.assertIsNone(diagnostic.read_failure(self.path, self.attempt))
        self.assertIsNone(diagnostic.read_failure(self.path.with_name("missing.json"), self.attempt))

    def test_reader_discards_unknown_fields_and_stage_cannot_contain_secrets(self):
        self.path.write_text(json.dumps({"schema": 1, "attempt_id": self.attempt, "stage": "analysis",
                                        "category": "runtime_error", "message": "FAKE_PRIVATE_KEY"}), encoding="utf-8")
        self.assertEqual(diagnostic.read_failure(self.path, self.attempt),
                         {"stage": "analysis", "category": "runtime_error"})
        diagnostic.set_diagnostic_stage("FAKE_PRIVATE_KEY")
        other = self.path.with_name("b" * 32 + ".json")
        self.assertTrue(diagnostic.report_failure(RuntimeError("private"),
                        {diagnostic.PATH_ENV: str(other), diagnostic.ATTEMPT_ENV: "b" * 32}))
        self.assertEqual(diagnostic.read_failure(other, "b" * 32)["stage"], "unknown")

    def test_cli_hook_reports_failure_without_suppressing_original_exception_handler(self):
        original = Mock()
        error = RuntimeError("FAKE_PRIVATE_KEY")
        with patch.object(sys, "excepthook", original), patch.dict(diagnostic.os.environ, self.environment):
            diagnostic.install_failure_reporter()
            sys.excepthook(type(error), error, None)
        original.assert_called_once_with(type(error), error, None)
        self.assertEqual(diagnostic.read_failure(self.path, self.attempt),
                         {"stage": "imports", "category": "runtime_error"})


if __name__ == "__main__":
    unittest.main()
