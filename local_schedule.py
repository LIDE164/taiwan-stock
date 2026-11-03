"""Free local scheduling entry point; preview/check never publishes anything.

Windows Task Scheduler provides the clock. The existing production CLIs own
calendar, freshness, persistence, leases and delivery decisions. Raw child logs
are intentionally not persisted because provider errors can contain URLs/tokens.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import importlib.util
import json
import logging
from logging.handlers import RotatingFileHandler
import ntpath
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import tomllib
from typing import Any
from uuid import uuid4

from market_calendar import is_scheduled_session
from local_credentials import load_local_credentials
from local_diagnostics import ATTEMPT_ENV, PATH_ENV, read_failure, safe_failure
from release_check import safe_revision, valid_sha
from scan_schedule import TPE

ROOT = Path(__file__).resolve().parent
TIMEOUTS = {"scan": 36 * 60, "prices": 6 * 60}
TREE_KILL_TIMEOUT = 15
CHILD_CLEANUP_TIMEOUT = 10
DEPENDENCIES = ("firebase_admin", "google.cloud.firestore", "streamlit", "yfinance",
                "pandas", "numpy", "PIL", "requests", "plotly")


def check_environment(root: Path = ROOT) -> dict[str, Any]:
    """Check local prerequisites only, without importing production/cloud clients."""
    checks: dict[str, bool] = {"python_314": sys.version_info[:2] == (3, 14)}
    for module in DEPENDENCIES:
        try:
            checks[f"dependency_{module}"] = importlib.util.find_spec(module) is not None
        except (ModuleNotFoundError, ValueError):
            checks[f"dependency_{module}"] = False
    try:
        with (root / ".streamlit" / "secrets.toml").open("rb") as handle:
            config = tomllib.load(handle)
    except (OSError, ValueError):
        config = {}
    firebase = config.get("firebase", {})
    checks["firebase_configured"] = isinstance(firebase, dict) and all(
        bool(firebase.get(key)) for key in ("project_id", "client_email", "private_key")
    )
    nested = config.get("telegram", {})
    nested = nested if isinstance(nested, dict) else {}
    stored = load_local_credentials(root)

    def secret(name: str) -> Any:
        return config.get(name) or os.getenv(name) or stored.get(name)

    checks["telegram_configured"] = bool(
        (secret("TELEGRAM_BOT_TOKEN") or secret("TELEGRAM_TOKEN") or nested.get("bot_token") or nested.get("token"))
        and (secret("TELEGRAM_CHAT_ID") or secret("TELEGRAM_USER_ID") or nested.get("chat_id"))
    )
    checks["calendar_known"] = is_scheduled_session(datetime.now(TPE).date()) is not None
    checks["entrypoints_present"] = all((root / name).is_file() for name in
                                        ("scanner.py", "prediction_notifications.py"))
    return {"status": "ready" if all(checks.values()) else "not_ready", "checks": checks}


def child_command(job: str, root: Path = ROOT) -> list[str]:
    if job == "scan":
        return [sys.executable, "-X", "utf8", "-u", str(root / "scanner.py"), "--scheduled"]
    if job == "prices":
        return [sys.executable, "-X", "utf8", "-u", str(root / "prediction_notifications.py"), "--send", "--scheduled"]
    raise ValueError("Unknown local job")


def scheduled_environment(root: Path = ROOT) -> dict[str, str]:
    environment = dict(os.environ)
    # A developer shell's manual maintenance flag must not force a scheduled
    # rescan. Use explicit --scheduled, not a fabricated GitHub event/run ID.
    for name in ("FORCE_SCAN", "GITHUB_EVENT_NAME", "GITHUB_RUN_ID", "GITHUB_REPOSITORY", PATH_ENV, ATTEMPT_ENV):
        environment.pop(name, None)
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONUNBUFFERED"] = "1"
    stored = load_local_credentials(root)
    for name, alias in (("TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN"), ("TELEGRAM_CHAT_ID", "TELEGRAM_USER_ID")):
        if not environment.get(name) and not environment.get(alias) and stored.get(name):
            environment[name] = stored[name]
    return environment


def _terminate_owned_tree(process: Any, *, windows: bool) -> None:
    """Target only the PID returned by our Popen, before killing its parent.

    Windows taskkill must see the live parent to discover its descendants. Do
    not first call Popen.kill() as subprocess.run(timeout=...) would do.
    """
    pid = process.pid
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        raise OSError("Owned child PID unavailable")
    if process.poll() is not None:
        return
    if windows:
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        if not ntpath.isabs(system_root):
            raise OSError("Windows system directory unavailable")
        taskkill = ntpath.join(system_root, "System32", "taskkill.exe")
        result = subprocess.run(
            [taskkill, "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=TREE_KILL_TIMEOUT, check=False, shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0 and process.poll() is None:
            raise OSError("Owned child tree termination failed")
    else:
        # _bounded_run starts a new session; this group cannot include the
        # caller, shell, or another scheduled job.
        getattr(os, "killpg")(pid, getattr(signal, "SIGKILL"))


def _bounded_run(command: list[str], *, timeout: float, check: bool = False, **kwargs: Any) -> Any:
    """Run privately and bound both the job and timeout cleanup.

    Never use Popen as a context manager here: its implicit wait() can hang on
    an unkillable process after the bounded cleanup. Discard all raw output.
    """
    windows = os.name == "nt"
    if not windows:
        kwargs["start_new_session"] = True
    kwargs["shell"] = False
    kwargs["stdin"] = subprocess.DEVNULL
    # No PIPE reader threads: a surviving descendant must not keep a pipe
    # open, retain secret-bearing output, or block stream.close() during cleanup.
    kwargs["stdout"] = subprocess.DEVNULL
    kwargs["stderr"] = subprocess.DEVNULL
    process = subprocess.Popen(command, **kwargs)
    try:
        process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            _terminate_owned_tree(process, windows=windows)
        except (OSError, subprocess.TimeoutExpired):
            # Best-effort direct-child fallback. A tree-kill error is never
            # interpreted as successful delivery.
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.communicate(timeout=CHILD_CLEANUP_TIMEOUT)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=CHILD_CLEANUP_TIMEOUT)
            except (OSError, subprocess.TimeoutExpired):
                pass
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        # Do not propagate TimeoutExpired.output/stderr or raw child arguments.
        raise subprocess.TimeoutExpired("local scheduled child", timeout) from None
    if check and process.returncode:
        raise subprocess.CalledProcessError(process.returncode, "local scheduled child")
    return subprocess.CompletedProcess(command, process.returncode)


def run_job(job: str, *, root: Path = ROOT, runner: Any = _bounded_run) -> dict[str, Any]:
    command = child_command(job, root)
    try:
        with tempfile.TemporaryDirectory(prefix="taiwan-stock-diagnostic-", ignore_cleanup_errors=True) as directory:
            attempt = uuid4().hex
            path = Path(directory) / f"{attempt}.json"
            environment = scheduled_environment(root)
            environment.update({PATH_ENV: str(path), ATTEMPT_ENV: attempt})
            result = runner(command, cwd=root, env=environment, timeout=TIMEOUTS[job],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True,
                            encoding="utf-8", errors="replace", check=False,
                            **({"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}))
            # Exit zero can mean a holiday, completed backup or a busy lease.
            # Only the cloud receipt proves Telegram delivery.
            summary: dict[str, Any] = {
                "job": job, "status": "process_ok" if result.returncode == 0 else "process_failed",
                "exit_code": result.returncode,
            }
            if result.returncode != 0:
                summary["failure"] = read_failure(path, attempt) or {
                    "stage": "unknown", "category": "unreported_exit",
                }
            return summary
    except subprocess.TimeoutExpired:
        return {"job": job, "status": "timeout", "exit_code": 124,
                "failure": {"stage": "process", "category": "timeout"}}
    except OSError:
        return {"job": job, "status": "launch_failed", "exit_code": 1,
                "failure": {"stage": "process", "category": "launch_error"}}


def write_summary(result: dict[str, Any], root: Path = ROOT) -> None:
    directory = root / "logs"
    directory.mkdir(exist_ok=True)
    # Store only fixed status/exit metadata and allowlisted diagnostics.
    value: dict[str, Any] = {key: result[key] for key in ("job", "status", "exit_code", "failed_checks") if key in result}
    failure = safe_failure(result.get("failure"))
    if failure is not None and result.get("exit_code") != 0:
        value["failure"] = failure
    # This is the version observed before launching the job, not proof that
    # an uncommitted working tree equals the cloud release or that delivery ran.
    revision = result.get("revision")
    if isinstance(revision, dict):
        status = revision.get("status")
        sha = valid_sha(revision.get("local_sha"))
        dirty = revision.get("dirty")
        if status in ("local_clean", "local_dirty") and sha and type(dirty) is bool:
            value["revision"] = {"status": "local_dirty" if dirty else "local_clean",
                                 "local_sha": sha, "dirty": dirty}
        else:
            value["revision"] = {"status": "local_unverified", "local_sha": None, "dirty": None}
    value["checked_at"] = datetime.now(TPE).isoformat()
    handler = RotatingFileHandler(directory / "local_schedule.jsonl", maxBytes=100_000,
                                  backupCount=3, encoding="utf-8")
    try:
        record = logging.LogRecord("local_schedule", logging.INFO, __file__, 0,
                                   json.dumps(value, ensure_ascii=False), (), None)
        handler.emit(record)
    finally:
        handler.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", choices=tuple(TIMEOUTS))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Read-only prerequisite check")
    mode.add_argument("--run", action="store_true", help="Execute the scheduled job with normal deduplication")
    args = parser.parse_args(argv)
    if args.run and not args.job:
        parser.error("--run requires --job")
    revision = safe_revision() if args.run else None
    readiness = check_environment()
    if not args.run:
        print(json.dumps(readiness, ensure_ascii=False))
        return 0 if readiness["status"] == "ready" else 1
    if readiness["status"] != "ready":
        result: dict[str, Any] = {"job": args.job, "status": "not_ready", "exit_code": 1,
                                  "failed_checks": [name for name, valid in readiness.get("checks", {}).items() if not valid]}
    else:
        result = run_job(args.job)
    result["revision"] = revision
    write_summary(result)
    print(json.dumps(result, ensure_ascii=False))
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
