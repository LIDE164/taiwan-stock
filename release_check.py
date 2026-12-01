"""Read-only release diagnostics; never update a checkout or gate a stock scan.

Only validated commit IDs, a dirty boolean and fixed reason codes leave this
module. Remote verification is opt-in and limited to this project's GitHub repo.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

ROOT = Path(__file__).resolve().parent
LOCAL_TIMEOUT = 5
REMOTE_TIMEOUT = 20
MAX_OUTPUT = 1024 * 1024
_ORIGINS = frozenset(
    prefix + suffix
    for prefix in (
        "https://github.com/LIDE164/taiwan-stock",
        "git@github.com:LIDE164/taiwan-stock",
        "ssh://git@github.com/LIDE164/taiwan-stock",
    )
    for suffix in ("", ".git")
)


def valid_sha(value: Any) -> str | None:
    """Accept only complete SHA-1/SHA-256 IDs, never arbitrary diagnostic text."""
    if isinstance(value, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
        return value
    return None


def _environment() -> dict[str, str]:
    environment = dict(os.environ)
    # Inherited Git overrides must not redirect these cwd-scoped diagnostics.
    for key in tuple(environment):
        if key.startswith("GIT_") or key.startswith("GCM_"):
            environment.pop(key, None)
    environment.update({
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "Never",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes",
    })
    return environment


def _git(arguments: list[str], root: Path, *, timeout: int = LOCAL_TIMEOUT) -> tuple[bytes | None, str | None]:
    process_options: dict[str, Any] = {}
    if os.name == "nt":
        process_options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", *arguments], cwd=root,
            capture_output=True, shell=False, check=False, timeout=timeout,
            env=_environment(),
            **process_options,
        )
    except FileNotFoundError:
        return None, "git_unavailable"
    except subprocess.TimeoutExpired:
        return None, "git_timeout"
    except OSError:
        return None, "git_execution_failed"
    if result.returncode != 0:
        return None, "git_command_failed"
    if not isinstance(result.stdout, bytes) or len(result.stdout) > MAX_OUTPUT:
        return None, "git_output_invalid"
    return result.stdout, None


def _line(value: bytes | None) -> str | None:
    if value is None:
        return None
    try:
        decoded = value.decode("ascii")
    except UnicodeDecodeError:
        return None
    # Exactly one optional line ending; embedded/new extra lines are invalid.
    if decoded.endswith("\r\n"):
        return decoded[:-2]
    if decoded.endswith("\n"):
        return decoded[:-1]
    return decoded


def safe_revision(root: Path = ROOT) -> dict[str, Any]:
    """Return safe local evidence; unknown status is never assumed clean."""
    report: dict[str, Any] = {
        "status": "local_unverified", "local_sha": None, "dirty": None, "reason": None,
    }
    raw_head, reason = _git(["rev-parse", "--verify", "HEAD"], root)
    sha = valid_sha(_line(raw_head))
    if reason or sha is None:
        report["reason"] = reason or "invalid_head"
        return report
    report["local_sha"] = sha
    changes, reason = _git(["status", "--porcelain=v1", "-z", "--untracked-files=normal"], root)
    if reason or changes is None:
        report["reason"] = reason or "invalid_status"
        return report
    # Paths are never decoded or returned. Even unexpected nonempty output is
    # conservatively dirty, not evidence of a clean checkout.
    report["dirty"] = bool(changes)
    report["status"] = "local_dirty" if changes else "local_clean"
    return report


def check_release(*, remote: bool = False, root: Path = ROOT) -> dict[str, Any]:
    """Compare exact commit IDs only; equality is not proof of CI or delivery."""
    report = {**safe_revision(root), "remote_sha": None}
    if not remote or report["status"] == "local_unverified":
        return report
    report["status"] = "remote_unverified"
    raw_origin, reason = _git(["remote", "get-url", "origin"], root)
    origin = _line(raw_origin)
    if reason or origin not in _ORIGINS:
        report["reason"] = reason or "untrusted_origin"
        return report
    # get-url expands insteadOf rules before validation. Do not persist or
    # display its value, and never inspect other remotes or credentials.
    remote_raw, reason = _git(["ls-remote", "--exit-code", "origin", "refs/heads/main"], root,
                              timeout=REMOTE_TIMEOUT)
    remote_line = _line(remote_raw)
    match = re.fullmatch(r"([0-9a-f]{40}|[0-9a-f]{64})\trefs/heads/main", remote_line or "")
    remote_sha = valid_sha(match.group(1)) if match is not None else None
    if reason or remote_sha is None:
        report["reason"] = reason or "invalid_remote_head"
        return report
    report["remote_sha"] = remote_sha
    report["reason"] = None
    if report["local_sha"] != remote_sha:
        report["status"] = "different_commits"
    elif report["dirty"]:
        report["status"] = "synchronized_with_uncommitted_changes"
    else:
        report["status"] = "synchronized"
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="唯讀版本核對；不提交、不上傳、不更新本機程式。")
    parser.add_argument("--remote", action="store_true", help="額外核對指定 GitHub origin 的 main（需網路）。")
    arguments = parser.parse_args(argv)
    report = check_release(remote=arguments.remote)
    print(json.dumps(report, ensure_ascii=True, sort_keys=True))
    # Dirty/different/unknown are deliberately not reported as verified release.
    # This command is diagnostic only and must not gate production scanning.
    return 0 if report["status"] in {"local_clean", "synchronized"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
