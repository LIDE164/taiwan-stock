"""Windowless Windows task host; only explicit --run launches an owned job.

Task Scheduler starts this file with the installed runtime's pythonw.exe. The
existing PowerShell supervisor retains its job-specific timeout and exit code;
this outer guard also bounds the supervisor and cleans up its owned child tree.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Never

from local_schedule import _bounded_run

ROOT = Path(__file__).resolve().parent
WINDOWS = os.name == "nt"
OUTER_TIMEOUTS = {"scan": 39 * 60, "prices": 9 * 60}


def _absolute_file(value: str | Path) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("Required absolute file unavailable")
    return path.resolve(strict=True)


def launch_command(job: str, python: str | Path, repository: str | Path) -> tuple[list[str], Path]:
    """Validate existing local paths without spawning anything or reading secrets."""
    if not WINDOWS or job not in OUTER_TIMEOUTS:
        raise ValueError("Unsupported background job")
    root = Path(repository)
    if not root.is_absolute() or not root.is_dir() or root.resolve(strict=True) != ROOT:
        raise ValueError("Unexpected repository")
    root = root.resolve(strict=True)
    executable = _absolute_file(python)
    if executable.name.lower() != "python.exe":
        raise ValueError("Expected the installed Python executable")
    _absolute_file(executable.with_name("pythonw.exe"))
    installer = _absolute_file(root / "scripts" / "install_local_schedule.ps1")
    _absolute_file(root / "local_schedule.py")
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    powershell = _absolute_file(system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    return [
        str(powershell), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
        "-ExecutionPolicy", "RemoteSigned", "-File", str(installer),
        "-RunJob", job, "-PythonPath", str(executable), "-RepositoryPath", str(root),
    ], root


def run_background(job: str, python: str | Path, repository: str | Path, *, runner: Any = None) -> int:
    command, root = launch_command(job, python, repository)
    execute = runner if runner is not None else _bounded_run
    result = execute(
        command, cwd=root, timeout=OUTER_TIMEOUTS[job], check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
    )
    return int(result.returncode)


class _SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError("Invalid launcher arguments")


def _emit(payload: dict[str, Any]) -> None:
    # pythonw deliberately has no standard streams. Console diagnostics are
    # useful during --check, but absence of stdout must never stop the task.
    if sys.stdout is not None:
        print(json.dumps(payload, ensure_ascii=True, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parser = _SafeParser(description=__doc__)
    parser.add_argument("--job", choices=tuple(OUTER_TIMEOUTS))
    parser.add_argument("--python", default=str(Path(sys.executable).with_name("python.exe")))
    parser.add_argument("--repository", default=str(ROOT))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--run", action="store_true")
    try:
        args = parser.parse_args(argv)
        if args.run:
            if not args.job:
                raise ValueError("Explicit job required")
            code = run_background(args.job, args.python, args.repository)
            _emit({"status": "process_ok" if code == 0 else "process_failed", "exit_code": code})
            return code
        jobs = (args.job,) if args.job else tuple(OUTER_TIMEOUTS)
        for job in jobs:
            launch_command(job, args.python, args.repository)
        _emit({"status": "ready", "jobs": list(jobs), "read_only": True})
        return 0
    except subprocess.TimeoutExpired:
        _emit({"status": "timeout", "exit_code": 124})
        return 124
    except (OSError, ValueError):
        _emit({"status": "invalid_configuration", "exit_code": 1})
        return 1
    except Exception:
        _emit({"status": "launcher_failed", "exit_code": 1})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
