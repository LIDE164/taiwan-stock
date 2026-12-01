import contextlib
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

import release_check as release


SHA = "a" * 40
OTHER_SHA = "b" * 40
SECRET = "FAKE_PRIVATE_TOKEN_123"
ORIGIN = b"https://github.com/LIDE164/taiwan-stock.git\n"


def result(stdout=b"", returncode=0):
    return Mock(stdout=stdout, stderr=("secret=" + SECRET).encode(), returncode=returncode)


class ReleaseCheckTests(unittest.TestCase):
    def test_windows_git_is_windowless_and_posix_omits_windows_flags(self):
        root = Path("workspace")
        for platform in ("nt", "posix"):
            with self.subTest(platform=platform), patch.object(release.os, "name", platform), \
                    patch.object(release.subprocess, "run", return_value=result(SHA.encode())) as run:
                output, reason = release._git(["rev-parse", "HEAD"], root)
            self.assertEqual(output, SHA.encode())
            self.assertIsNone(reason)
            if platform == "nt":
                self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)
            else:
                self.assertNotIn("creationflags", run.call_args.kwargs)

    def test_sha_validator_accepts_only_complete_lowercase_ids(self):
        for value in (SHA, "b" * 64):
            self.assertEqual(release.valid_sha(value), value)
        for value in (None, 123, [], "a" * 39, "a" * 41, "b" * 63, "A" * 40,
                      SHA + "\n", " " + SHA, SHA + SECRET):
            self.assertIsNone(release.valid_sha(value))

    def test_default_is_local_read_only_bounded_and_noninteractive(self):
        with patch.object(release.subprocess, "run", side_effect=[result((SHA + "\n").encode()), result()]) as run:
            report = release.check_release(root=Path("workspace"))
        self.assertEqual(report, {"status": "local_clean", "local_sha": SHA, "dirty": False,
                                  "reason": None, "remote_sha": None})
        self.assertEqual(run.call_count, 2)
        self.assertNotIn("ls-remote", repr(run.call_args_list))
        for call in run.call_args_list:
            self.assertFalse(call.kwargs["shell"])
            self.assertFalse(call.kwargs["check"])
            self.assertTrue(call.kwargs["capture_output"])
            self.assertEqual(call.kwargs["timeout"], release.LOCAL_TIMEOUT)
            self.assertEqual(call.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(call.kwargs["env"]["GCM_INTERACTIVE"], "Never")
            self.assertEqual(call.kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")
            self.assertIn("BatchMode=yes", call.kwargs["env"]["GIT_SSH_COMMAND"])
            self.assertEqual(call.kwargs["cwd"], Path("workspace"))

    def test_dirty_state_never_lists_filenames_or_private_paths(self):
        with patch.object(release.subprocess, "run", side_effect=[
            result(SHA.encode()), result(("?? " + SECRET + "\\private.pem\0").encode()),
        ]):
            report = release.safe_revision()
        self.assertEqual(report["status"], "local_dirty")
        self.assertTrue(report["dirty"])
        self.assertNotIn(SECRET, json.dumps(report))
        self.assertNotIn("private.pem", json.dumps(report))

    def test_missing_git_timeouts_execution_errors_and_nonzero_are_safe(self):
        cases = (
            (FileNotFoundError(SECRET), "git_unavailable"),
            (subprocess.TimeoutExpired(SECRET, 1, output=SECRET, stderr=SECRET), "git_timeout"),
            (PermissionError(SECRET), "git_execution_failed"),
            (result(SECRET.encode(), 128), "git_command_failed"),
        )
        for outcome, reason in cases:
            with self.subTest(reason=reason), patch.object(release.subprocess, "run", side_effect=[outcome]) as run:
                report = release.check_release(remote=True)
            self.assertEqual(report["status"], "local_unverified")
            self.assertIsNone(report["dirty"])
            self.assertIsNone(report["local_sha"])
            self.assertEqual(report["reason"], reason)
            self.assertNotIn(SECRET, json.dumps(report))
            self.assertEqual(run.call_count, 1)

    def test_poisoned_head_never_reaches_output_or_remote(self):
        for raw in (SECRET.encode(), (SHA + "\n" + SECRET).encode(), (SHA + "\n\n").encode(),
                    b"\xff", b"a" * (release.MAX_OUTPUT + 1), SHA):
            with self.subTest(raw_type=type(raw)), patch.object(release.subprocess, "run", return_value=result(raw)) as run:
                report = release.check_release(remote=True)
            self.assertEqual(report["status"], "local_unverified")
            self.assertIsNone(report["local_sha"])
            self.assertNotIn(SECRET, json.dumps(report))
            self.assertEqual(run.call_count, 1)

    def test_status_failure_does_not_assume_clean_or_query_remote(self):
        with patch.object(release.subprocess, "run", side_effect=[result(SHA.encode()), result(SECRET.encode(), 1)]) as run:
            report = release.check_release(remote=True)
        self.assertEqual(report["local_sha"], SHA)
        self.assertEqual(report["status"], "local_unverified")
        self.assertIsNone(report["dirty"])
        self.assertIsNone(report["remote_sha"])
        self.assertEqual(run.call_count, 2)

    def test_untrusted_credentialed_and_poisoned_remotes_are_not_contacted(self):
        for origin in (
            b"https://github.com/other/repo.git", b"https://github.com/LIDE164/taiwan-stock.git/evil",
            ("https://" + SECRET + "@github.com/LIDE164/taiwan-stock.git").encode(),
            b"https://github.com.evil/LIDE164/taiwan-stock.git", b"file:///private/repo",
            b"https://github.com/LIDE164/taiwan-stock.git?token=private", ORIGIN + SECRET.encode(),
            b"ssh://git:secret@github.com/LIDE164/taiwan-stock.git", b"\xff",
        ):
            with self.subTest(origin_type=type(origin)), patch.object(release.subprocess, "run", side_effect=[
                result(SHA.encode()), result(), result(origin),
            ]) as run:
                report = release.check_release(remote=True)
            self.assertEqual(report["status"], "remote_unverified")
            self.assertEqual(report["reason"], "untrusted_origin")
            self.assertIsNone(report["remote_sha"])
            self.assertNotIn(SECRET, json.dumps(report))
            self.assertEqual(run.call_count, 3)

    def test_exact_https_and_ssh_origins_can_verify_main(self):
        for origin in release._ORIGINS:
            with self.subTest(origin=origin), patch.object(release.subprocess, "run", side_effect=[
                result(SHA.encode()), result(), result((origin + "\n").encode()),
                result((SHA + "\trefs/heads/main\n").encode()),
            ]) as run:
                report = release.check_release(remote=True)
            self.assertEqual(report["status"], "synchronized")
            self.assertEqual(report["remote_sha"], SHA)
            self.assertEqual(run.call_args.args[0],
                             ["git", "--no-optional-locks", "ls-remote", "--exit-code", "origin", "refs/heads/main"])
            self.assertEqual(run.call_args.kwargs["timeout"], release.REMOTE_TIMEOUT)

    def test_equal_commit_with_uncommitted_changes_is_not_clean_release(self):
        with patch.object(release.subprocess, "run", side_effect=[
            result(SHA.encode()), result(b" M private.py\0"), result(ORIGIN),
            result((SHA + "\trefs/heads/main\n").encode()),
        ]):
            report = release.check_release(remote=True)
        self.assertEqual(report["status"], "synchronized_with_uncommitted_changes")
        self.assertTrue(report["dirty"])

    def test_different_commits_do_not_claim_local_ahead_or_mutate(self):
        with patch.object(release.subprocess, "run", side_effect=[
            result(SHA.encode()), result(), result(ORIGIN),
            result((OTHER_SHA + "\trefs/heads/main\n").encode()),
        ]) as run:
            report = release.check_release(remote=True)
        self.assertEqual(report["status"], "different_commits")
        self.assertEqual(report["remote_sha"], OTHER_SHA)
        self.assertEqual(run.call_count, 4)
        for word in ("fetch", "pull", "push", "reset", "commit"):
            self.assertFalse(any(word in call.args[0] for call in run.call_args_list))

    def test_no_origin_or_failed_remote_never_reports_synchronized(self):
        cases = (
            [result(SECRET.encode(), 2)],
            [result(ORIGIN), subprocess.TimeoutExpired(SECRET, 20, output=SECRET)],
            [result(ORIGIN), result(SECRET.encode(), 128)],
        )
        for outcomes in cases:
            with patch.object(release.subprocess, "run", side_effect=[result(SHA.encode()), result(), *outcomes]):
                report = release.check_release(remote=True)
            self.assertEqual(report["status"], "remote_unverified")
            self.assertIsNone(report["remote_sha"])
            self.assertNotIn(SECRET, json.dumps(report))

    def test_remote_must_return_exactly_one_main_ref_and_valid_sha(self):
        for raw in (b"", (SHA + "\trefs/heads/other").encode(),
                    (SHA + "\trefs/heads/main\n" + SECRET).encode(),
                    (SHA + "\trefs/heads/main\n\n").encode(), b"\xff", SECRET.encode()):
            with patch.object(release.subprocess, "run", side_effect=[
                result(SHA.encode()), result(), result(ORIGIN), result(raw),
            ]):
                report = release.check_release(remote=True)
            self.assertEqual(report["status"], "remote_unverified")
            self.assertEqual(report["reason"], "invalid_remote_head")
            self.assertIsNone(report["remote_sha"])
            self.assertNotIn(SECRET, json.dumps(report))

    def test_environment_overrides_cannot_redirect_checkout_or_enable_prompts(self):
        with patch.dict(release.os.environ, {"GIT_DIR": SECRET, "GIT_CONFIG_COUNT": "1",
                        "GIT_CONFIG_KEY_0": "remote.origin.url", "GIT_CONFIG_VALUE_0": SECRET,
                        "GIT_SSH_COMMAND": SECRET, "GCM_INTERACTIVE": "Always"}):
            environment = release._environment()
        self.assertNotIn("GIT_DIR", environment)
        self.assertNotIn("GIT_CONFIG_COUNT", environment)
        self.assertNotIn(SECRET, repr({key: value for key, value in environment.items() if key.startswith("GIT_")}))
        self.assertEqual(environment["GCM_INTERACTIVE"], "Never")

    def test_cli_emits_only_safe_json_and_dirty_is_nonzero(self):
        for args, dirty, expected_exit in (([], False, 0), ([], True, 1), (["--remote"], True, 1)):
            outcomes = [result((SHA + "\r\n").encode()), result(SECRET.encode() if dirty else b"")]
            if args:
                outcomes.extend([result(ORIGIN), result((SHA + "\trefs/heads/main\n").encode())])
            output = io.StringIO()
            with patch.object(release.subprocess, "run", side_effect=outcomes), contextlib.redirect_stdout(output):
                exit_code = release.main(args)
            self.assertEqual(exit_code, expected_exit)
            self.assertEqual(json.loads(output.getvalue())["dirty"], dirty)
            self.assertNotIn(SECRET, output.getvalue())


if __name__ == "__main__":
    unittest.main()
