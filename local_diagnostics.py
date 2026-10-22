"""Allowlisted failure metadata for a single local scheduled child.

The parent supplies a fresh path and attempt ID. Exception messages, class
names, tracebacks, provider responses and URLs never enter this channel.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import sys
from types import TracebackType

PATH_ENV = "LOCAL_SCHEDULE_DIAGNOSTIC_PATH"
ATTEMPT_ENV = "LOCAL_SCHEDULE_ATTEMPT_ID"
MAX_BYTES = 2048
STAGES = frozenset({
    "unknown", "process", "imports", "configuration", "schedule", "completion_check",
    "benchmark_fetch", "benchmark_validation", "benchmark_history", "prior_scan_read",
    "lease", "universe", "stock_prices", "analysis", "persistence", "notifications",
})
CATEGORIES = frozenset({
    "unreported_exit", "timeout", "launch_error", "dependency_error", "connection_error",
    "permission_error", "os_error", "invalid_data", "runtime_error", "unexpected_error",
})
_stage = "imports"


def set_diagnostic_stage(stage: str) -> None:
    """Remember only a fixed label; this never writes or accesses cloud state."""
    global _stage
    _stage = stage if stage in STAGES else "unknown"


def safe_failure(value: object) -> dict[str, str] | None:
    """Validate again at the parent/log boundary and discard unknown fields."""
    if not isinstance(value, dict):
        return None
    stage, category = value.get("stage"), value.get("category")
    if not isinstance(stage, str) or not isinstance(category, str):
        return None
    if stage not in STAGES or category not in CATEGORIES:
        return None
    return {"stage": stage, "category": category}


def exception_category(error: BaseException) -> str:
    for error_type, category in (
        (ImportError, "dependency_error"), (TimeoutError, "timeout"),
        (ConnectionError, "connection_error"), (PermissionError, "permission_error"),
        (OSError, "os_error"), (ValueError, "invalid_data"), (TypeError, "invalid_data"),
        (RuntimeError, "runtime_error"),
    ):
        if isinstance(error, error_type):
            return category
    return "unexpected_error"


def report_failure(error: BaseException, environment: Mapping[str, str] | None = None) -> bool:
    """Best-effort private sidecar; never mask the original exception."""
    environment = os.environ if environment is None else environment
    attempt = environment.get(ATTEMPT_ENV, "")
    path = Path(environment.get(PATH_ENV, ""))
    if not re.fullmatch(r"[0-9a-f]{32}", attempt) or not path.is_absolute() or path.name != f"{attempt}.json":
        return False
    value = {"schema": 1, "attempt_id": attempt,
             "stage": _stage, "category": exception_category(error)}
    try:
        # Exclusive creation prevents overwriting any existing file, even if
        # someone manually supplied these private scheduler environment vars.
        with path.open("x", encoding="utf-8") as handle:
            json.dump(value, handle)
        return True
    except (OSError, ValueError):
        return False


def read_failure(path: Path, attempt: str) -> dict[str, str] | None:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return None
        value = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or type(value.get("schema")) is not int or value["schema"] != 1:
        return None
    if value.get("attempt_id") != attempt:
        return None
    return safe_failure(value)


def install_failure_reporter() -> None:
    """Install only for the scanner CLI, including failures during imports."""
    original = sys.excepthook

    def hook(error_type: type[BaseException], error: BaseException, traceback: TracebackType | None) -> None:
        report_failure(error)
        original(error_type, error, traceback)

    sys.excepthook = hook
