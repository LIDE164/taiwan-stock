"""Deduplicated operational alert, separate from prices and ranking state.

Fail closed if Firestore is unavailable: GitHub's failed job remains visible,
but we never bypass the delivery ledger and spam every backup schedule.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os

from scan_failure_alert import (
    PHASES, failure_phase, load_alert_runtime, quiet_probe, run_link, safe_date, write_unverified_notice,
)

TPE = timezone(timedelta(hours=8))
FORMAT = "prediction_health_v1"


def build_health_message(*, now, analysis_date="", repository="", run_id="", due_completed=False, phase=""):
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("告警時間必須包含時區")
    local = now.astimezone(TPE)
    message = ["⚠️ 預測名單行情：雲端工作流程失敗", local.strftime("實際執行時間：%Y-%m-%d %H:%M（台北）")]
    if phase in {label for _, label in PHASES}:
        message.append(f"失敗階段：{phase}。")
    if due_completed is True:
        message.append(f"已核實 {local:%Y-%m-%d} 截至目前的到期行情通知均已完成，或今日合法空名單無需寄送。")
        message.append("雲端本次流程仍有故障；完成紀錄不代表這次雲端執行成功。")
    else:
        message.append("尚未核實當日榜單及到期行情通知是否完成；可能已由本機或其他排程完成，請核對執行與收件紀錄。")
    if safe_date(analysis_date):
        message.append(f"目前保存的榜單分析日：{analysis_date}（不代表今日名單已完成）")
    message.extend(["不會把舊名單改標今日，也不會用現在價格補造錯過時段的行情。",
                    "原預測圖保留分析日價格；盤中更新另發訊息。可核對寄送紀錄時，當日異常提醒最多一則。"])
    link = run_link(repository, run_id)
    if link:
        message.append(link)
    return "\n".join(message)


def send_health_alert(*, db, send_text, now=None, analysis_date="", repository="", run_id="", due_completed=False, phase=""):
    if db is None:
        raise RuntimeError("無法確認告警寄送狀態；不繞過防重複檢查")
    current = now or datetime.now(TPE)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("告警時間必須包含時區")
    from research_delivery import FirestoreReportStore, deliver_report

    day = current.astimezone(TPE).date().isoformat()
    store = FirestoreReportStore(db, day, namespace="prediction_health", format_version=FORMAT)

    def build():
        text = build_health_message(now=current, analysis_date=analysis_date,
                                    repository=repository, run_id=run_id, due_completed=due_completed, phase=phase)
        return [text], {"checked_at": current.isoformat(), "analysis_date": safe_date(analysis_date)}

    return deliver_report(store, [], day, build_messages=build, send_text=send_text,
                          fingerprint=f"{FORMAT}|{day}")


def main():
    current = datetime.now(TPE)
    repository, run_id = os.getenv("GITHUB_REPOSITORY", ""), os.getenv("GITHUB_RUN_ID", "")
    phase = failure_phase()
    due_completed = False
    try:
        scanner = load_alert_runtime()
        from prediction_health_checks import has_completed_due_notifications
        from research_delivery import telegram_send_text

        # Reading the manifest is optional; an unavailable manifest must not
        # hide the alert when the notification ledger itself still works.
        try:
            with quiet_probe():
                manifest = scanner._load_daily_scan_doc() or {}
        except Exception:
            manifest = {}
        with quiet_probe():
            due_completed = has_completed_due_notifications(scanner.db, current)
            token, chat_id = scanner._telegram_credentials()
            sent = send_health_alert(
                db=scanner.db, send_text=lambda text: telegram_send_text(token, chat_id, text), now=current,
                analysis_date=manifest.get("scan_date", "") if isinstance(manifest, dict) else "",
                repository=repository, run_id=run_id, due_completed=due_completed, phase=phase,
            )
        print("行情異常提醒已送出" if sent else "當日異常提醒已送出或寄送中，不重複通知")
    except Exception:
        write_unverified_notice(build_health_message(now=current, repository=repository, run_id=run_id,
                                                     due_completed=due_completed, phase=phase))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
