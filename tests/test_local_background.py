from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import local_background as background


class LocalBackgroundTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.root = folder / "repository with spaces"
        (self.root / "scripts").mkdir(parents=True)
        (self.root / "scripts" / "install_local_schedule.ps1").write_text("# fixture", encoding="utf-8")
        (self.root / "local_schedule.py").write_text("# fixture", encoding="utf-8")
        runtime = folder / "Python runtime"
        runtime.mkdir()
        self.python = runtime / "python.exe"
        self.python.write_bytes(b"")
        self.pythonw = runtime / "pythonw.exe"
        self.pythonw.write_bytes(b"")
        windows = folder / "Windows root"
        self.powershell = windows / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        self.powershell.parent.mkdir(parents=True)
        self.powershell.write_bytes(b"")
        for change in (patch.object(background, "ROOT", self.root.resolve()),
                       patch.object(background, "WINDOWS", True),
                       patch.dict(background.os.environ, {"SystemRoot": str(windows)})):
            change.start()
            self.addCleanup(change.stop)
        self.arguments = ["--python", str(self.python), "--repository", str(self.root)]

    def invoke(self, arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            code = background.main(arguments)
        return code, json.loads(output.getvalue())

    def test_default_check_and_job_preview_do_not_launch_anything(self):
        with patch.object(background, "_bounded_run") as execute:
            for args in ([], ["--check"], ["--job", "scan"], ["--check", "--job", "prices"]):
                with self.subTest(args=args):
                    code, result = self.invoke([*self.arguments, *args])
                    self.assertEqual(code, 0)
                    self.assertEqual(result["status"], "ready")
                    self.assertTrue(result["read_only"])
        execute.assert_not_called()

    def test_command_keeps_paths_with_spaces_as_single_arguments(self):
        command, cwd = background.launch_command("scan", self.python, self.root)
        self.assertEqual(command, [
            str(self.powershell.resolve()), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
            "-ExecutionPolicy", "RemoteSigned", "-File", str(self.root / "scripts/install_local_schedule.ps1"),
            "-RunJob", "scan", "-PythonPath", str(self.python), "-RepositoryPath", str(self.root),
        ])
        self.assertEqual(cwd, self.root)
        self.assertNotIn("Bypass", command)
        self.assertNotIn("--resend-telegram", command)
        self.assertNotIn("--force", command)

    def test_run_is_explicit_windowless_bounded_and_preserves_exit_code(self):
        for job, minutes in (("scan", 39), ("prices", 9)):
            for exit_code in (0, 7):
                result = subprocess.CompletedProcess([], exit_code, stdout="PRIVATE", stderr="PRIVATE")
                with self.subTest(job=job, code=exit_code), \
                        patch.object(background, "_bounded_run", return_value=result) as execute:
                    code, output = self.invoke([*self.arguments, "--run", "--job", job])
                self.assertEqual(code, exit_code)
                self.assertEqual(output["exit_code"], exit_code)
                self.assertEqual(output["status"], "process_ok" if exit_code == 0 else "process_failed")
                self.assertNotIn("PRIVATE", json.dumps(output))
                self.assertEqual(execute.call_args.kwargs["timeout"], minutes * 60)
                self.assertEqual(execute.call_args.kwargs["cwd"], self.root)
                self.assertFalse(execute.call_args.kwargs["check"])
                self.assertEqual(execute.call_args.kwargs["creationflags"], 0x08000000)

    def test_timeout_and_launch_errors_are_nonzero_without_raw_details(self):
        cases = (
            (subprocess.TimeoutExpired("PRIVATE_COMMAND", 5, output="PRIVATE", stderr="PRIVATE"), 124, "timeout"),
            (OSError("PRIVATE_PATH"), 1, "invalid_configuration"),
            (RuntimeError("PRIVATE_ERROR"), 1, "launcher_failed"),
        )
        for error, expected_code, status in cases:
            with self.subTest(status=status), patch.object(background, "_bounded_run", side_effect=error):
                code, result = self.invoke([*self.arguments, "--run", "--job", "scan"])
            self.assertEqual((code, result["status"]), (expected_code, status))
            self.assertNotIn("PRIVATE", json.dumps(result))

    def test_invalid_arguments_never_launch_or_echo_raw_values(self):
        with patch.object(background, "_bounded_run") as execute:
            for args in (["--run"], ["--run", "--job", "PRIVATE"], ["--check", "--run"], ["--PRIVATE"]):
                with self.subTest(args=args):
                    code, result = self.invoke([*self.arguments, *args])
                    self.assertEqual(code, 1)
                    self.assertEqual(result["status"], "invalid_configuration")
                    self.assertNotIn("PRIVATE", json.dumps(result))
        execute.assert_not_called()

    def test_requires_absolute_same_repository_and_concrete_runtime_paths(self):
        for job, python, repository in (
            ("scan", "python.exe", self.root),
            ("scan", self.python, "relative-repo"),
            ("scan", self.python, self.python.parent),
            ("scan", self.pythonw, self.root),
            ("other", self.python, self.root),
        ):
            with self.subTest(job=job, python=python, repository=repository), self.assertRaises(ValueError):
                background.launch_command(job, python, repository)

    def test_missing_gui_runtime_fails_instead_of_falling_back_to_console(self):
        self.pythonw.unlink()
        with patch.object(background, "_bounded_run") as execute:
            code, result = self.invoke([*self.arguments, "--run", "--job", "scan"])
        self.assertEqual((code, result["status"]), (1, "invalid_configuration"))
        execute.assert_not_called()

    def test_missing_supervisor_or_python_runner_fails_before_launch(self):
        for target in (self.powershell, self.root / "local_schedule.py",
                       self.root / "scripts/install_local_schedule.ps1"):
            contents = target.read_bytes()
            target.unlink()
            try:
                with self.subTest(target=target), patch.object(background, "_bounded_run") as execute:
                    code, result = self.invoke([*self.arguments, "--run", "--job", "scan"])
                self.assertEqual(code, 1)
                self.assertEqual(result["status"], "invalid_configuration")
                execute.assert_not_called()
            finally:
                target.write_bytes(contents)

    def test_gui_without_stdout_retains_exit_code(self):
        with patch.object(background.sys, "stdout", None), \
                patch.object(background, "_bounded_run", return_value=Mock(returncode=4)):
            self.assertEqual(background.main([*self.arguments, "--run", "--job", "prices"]), 4)

    def test_non_windows_host_is_not_allowed_to_launch_powershell(self):
        with patch.object(background, "WINDOWS", False), patch.object(background, "_bounded_run") as execute:
            code, result = self.invoke([*self.arguments, "--run", "--job", "scan"])
        self.assertEqual((code, result["status"]), (1, "invalid_configuration"))
        execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
