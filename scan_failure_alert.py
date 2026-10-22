"""Report cloud workflow failures separately from verified daily delivery.

The entrypoint imports only the standard library. If dependencies, credentials,
or the delivery ledger are unavailable, leave a safe GitHub log/summary instead
of bypassing durable deduplication with an untracked Telegram POST.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from importlib import import_module
import io
import logging
import os
import re
from typing import Any

TPE = timezone(timedelta(hours=8))
FORMAT = "scan_health_v1"
PHASES = (
    ("ALERT_PYTHON_OUTCOME", "Python 環境"),
    ("ALERT_FONTS_OUTCOME", "中文字型安裝"),
    ("ALERT_DEPENDENCIES_OUTCOME", "相依套件安裝"),
    ("ALERT_SECRETS_OUTCOME", "設定載入"),
    ("ALERT_TASK_OUTCOME", "主要工作"),
)


def safe_date(value: Any) -> str:
    try:
        parsed = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return ""
    return value if parsed is not None and parsed.isoformat() == value else ""


def failure_phase() -> str:
    # Never copy arbitrary environment values or exception text into a notice.
    return next((label for key, label in PHASES if os.getenv(key) == "failure"), "未確認")


def run_link(repository: str, run_id: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", str(repository)) and str(run_id).isdigit():
        return f"https://github.com/{repository}/actions/runs/{run_id}"
    return ""


@contextmanager
def quiet_probe() -> Iterator[None]:
    """Third-party imports/read helpers may log raw credential-bearing errors."""
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            yield
    finally:
        logging.disable(previous)


def load_alert_runtime() -> Any:
    for key in ("ALERT_DEPENDENCIES_OUTCOME", "ALERT_SECRETS_OUTCOME"):
        if key in os.environ and os.environ[key] != "success":
            raise RuntimeError("告警核對環境未完成")
    with quiet_probe():
        scanner = import_module("scanner")
    if scanner.db is None:
        raise RuntimeError("告警寄送紀錄不可用")
    return scanner


def write_unverified_notice(message: str) -> None:
    text = message + "\nTelegram 告警未確認送達；無法安全核對寄送紀錄時，不繞過去重或強制重送。"
    print(text)
    summary = os.getenv("GITHUB_STEP_SUMMARY", "")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as stream:
                stream.write(text + "\n")
        except OSError:
            print("工作流程摘要無法寫入，請查看上述日誌。")


def scan_target_date(now: datetime) -> str:
    from market_calendar import is_scheduled_session
    from scan_schedule import scan_window

    local = now.astimezone(TPE)
    try:
        window = scan_window(local)
        # A delayed daytime backup can only verify the preceding session.
        if window is None and is_scheduled_session(local.date()) is True:
            window = scan_window(local.replace(hour=0, minute=0, second=0, microsecond=0))
        return window.analysis_date.isoformat() if window is not None else ""
    except ValueError:
        return ""


def completed_scan_date(scanner: Any, now: datetime, target_date: str) -> str:
    try:
        with quiet_probe():
            rows = scanner._completed_late_backup_rows(now)
        if (target_date and isinstance(rows, list) and rows
                and all(isinstance(row, dict) and row.get("Data_Date") == target_date for row in rows)):
            return target_date
    except Exception:
        pass
    return ""


def build_failure_message(
    *, repository: str = "", run_id: str = "", now: datetime | None = None,
    target_date: str = "", completed_date: str = "", phase: str = "",
) -> str:
    current = now or datetime.now(TPE)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("告警時間必須包含時區")
    message = ["⚠️ 台股每日掃描：雲端工作流程失敗", current.astimezone(TPE).strftime("台北時間 %Y-%m-%d %H:%M")]
    if phase in {label for _, label in PHASES}:
        message.append(f"失敗階段：{phase}。")
    target = safe_date(target_date)
    if target and safe_date(completed_date) == target:
        message.append(f"已核實分析日 {target} 榜單與四類通知均已完成（無需績效圖時亦已核實）。")
        message.append("雲端本次流程仍有故障；完成紀錄不代表這次雲端執行成功。")
    else:
        if target:
            message.append(f"本次應核對的分析日：{target}。")
        message.append("尚未核實當日榜單與通知是否完成；可能已由本機或其他排程完成，不能據此判定整日掃描失敗。")
    message.append("不改寫榜單、不補造歷史行情，也不重送既有通知；請查看工作流程紀錄。")
    link = run_link(repository, run_id)
    if link:
        message.append(link)
    return "\n".join(message)


def send_failure_alert(
    *, db: Any, send_text: Any, now: datetime | None = None, target_date: str = "",
    completed_date: str = "", repository: str = "", run_id: str = "", phase: str = "",
) -> bool:
    if db is None:
        raise RuntimeError("無法確認告警寄送狀態；不繞過防重複檢查")
    current = now or datetime.now(TPE)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("告警時間必須包含時區")
    from research_delivery import FirestoreReportStore, deliver_report

    # A post-close failure and its after-midnight backup share an analysis day.
    day = safe_date(target_date) or current.astimezone(TPE).date().isoformat()
    store = FirestoreReportStore(db, day, namespace="scan_health", format_version=FORMAT)

    def build():
        message = build_failure_message(now=current, target_date=target_date, completed_date=completed_date,
                                        repository=repository, run_id=run_id, phase=phase)
        return [message], {"checked_at": current.isoformat(), "analysis_date": safe_date(target_date)}

    return deliver_report(store, [], day, build_messages=build, send_text=send_text,
                          fingerprint=f"{FORMAT}|{day}")


def main() -> None:
    current = datetime.now(TPE)
    repository, run_id = os.getenv("GITHUB_REPOSITORY", ""), os.getenv("GITHUB_RUN_ID", "")
    phase = failure_phase()
    target, completed = "", ""
    try:
        scanner = load_alert_runtime()
        target = scan_target_date(current)
        completed = completed_scan_date(scanner, current, target)
        from research_delivery import telegram_send_text

        with quiet_probe():
            token, chat_id = scanner._telegram_credentials()
            sent = send_failure_alert(
                db=scanner.db, send_text=lambda text: telegram_send_text(token, chat_id, text), now=current,
                target_date=target, completed_date=completed, repository=repository, run_id=run_id, phase=phase,
            )
        print("雲端掃描故障提醒已送出" if sent else "該分析日故障提醒已送出或寄送中，不重複通知")
    except Exception:
        write_unverified_notice(build_failure_message(now=current, repository=repository, run_id=run_id,
                                                       target_date=target, completed_date=completed, phase=phase))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
