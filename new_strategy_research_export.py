"""Export an independent research list from an explicit, offline evidence bundle.

No scanner, database, Telegram transport, or production tracking is invoked.
The caller supplies dated observations; missing history is never downloaded or
filled by this module. Exports retain their actual generation time.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from datetime import datetime, timezone
from html import escape
import json
from pathlib import Path
from typing import Any

import pandas as pd

from new_strategy_research import build_new_strategy_research


def _frame(observations: Any) -> pd.DataFrame:
    if not isinstance(observations, list) or not observations:
        return pd.DataFrame()
    frame = pd.DataFrame(observations)
    if "date" not in frame:
        return pd.DataFrame()
    frame.index = pd.to_datetime(frame.pop("date"), errors="coerce", format="mixed")
    return frame


def report_from_bundle(bundle: Mapping[str, Any], *, generated_at: datetime | None = None) -> dict[str, Any]:
    """Convert a saved evidence bundle, not a new market scan or recommendation."""
    records, histories, analysis_date = bundle.get("records"), bundle.get("histories"), bundle.get("analysis_date")
    if not isinstance(records, list) or not isinstance(histories, Mapping) or not isinstance(analysis_date, str):
        raise ValueError("研究輸入需包含分析日期、records 與 histories")
    report = build_new_strategy_research(
        records, analysis_date,
        histories={ticker: _frame(frame) for ticker, frame in histories.items()},
        benchmark_history=_frame(bundle.get("benchmark_history")),
        generated_at=generated_at or datetime.now(timezone.utc),
    )
    report["provenance"] = {field: bundle.get(field) for field in (
        "snapshot_source", "snapshot_generated_at", "history_source", "benchmark_provenance",
    )}
    return report


def _text(value: Any) -> str:
    return escape(str(value if value is not None else "資料不足"), quote=True)


def _percent(value: Any, suffix: str = "%") -> str:
    return "資料不足" if value is None else f"{float(value):+.2f}{suffix}"


def render_research_html(report: Mapping[str, Any]) -> str:
    """Self-contained, mobile-readable output; all source text is escaped."""
    cards = []
    for index, row in enumerate(report.get("rows", []), 1):
        reasons = "；".join(str(reason) for reason in row.get("research_reasons", []))
        metrics = "".join(
            f"<div><small>{label}</small><strong>{_text(_percent(row.get(field), '' if field.startswith('excess') else '%'))}</strong></div>"
            for label, field in (
                ("5 日價格報酬", "return_5d_pct"), ("20 日價格報酬", "return_20d_pct"),
                ("5 日相對大盤（百分點）", "excess_return_5d_pct"),
                ("20 日相對大盤（百分點）", "excess_return_20d_pct"),
            )
        )
        cards.append(
            f"<article><h2>{index}. {_text(row.get('ticker'))} {_text(row.get('name'))}</h2>"
            f"<p class='tag'>{_text(row.get('research_status'))}</p>"
            f"<p>分析日收盤：{_text(row.get('close'))} 元</p><div class='metrics'>{metrics}</div>"
            f"<p><b>研究理由：</b>{_text(reasons)}</p>"
            f"<p><b>舊制規則比較：</b>{_text(row.get('legacy_status'))} · {_text(row.get('legacy_reason'))}</p>"
            f"<p><b>保存的新制判定：</b>{_text(row.get('production_status'))} · {_text(row.get('production_reason'))}</p>"
            "<p class='muted'>研究名次不是買進順序；不新增交易許可、不把歷史漲幅當勝率。</p></article>"
        )
    diagnostics = "".join(
        f"<li>{_text(item.get('ticker'))}：{_text(item.get('reasons', item.get('reason')))}</li>"
        for item in report.get("rejected", [])
    )
    empty = "<article>本次沒有資料完整且符合研究條件的標的；保留空榜。</article>"
    scope = report.get("scope", {})
    scope_text = scope.get("description", "保存候選池") if isinstance(scope, Mapping) else scope
    counts = report.get("counts", {})
    count_text = (
        f"保存候選 {counts.get('input', '未提供')} 檔｜有研究理由 {counts.get('eligible', '未提供')} 檔｜"
        f"本頁 {len(report.get('rows', []))} 檔｜受顯示上限未展開 {counts.get('limited', '未提供')} 檔"
    )
    return (
        "<!doctype html><html lang='zh-Hant'><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>新制研究榜</title><style>"
        "body{background:#090f1d;color:#e8edf5;font:16px/1.65 system-ui,sans-serif;margin:0}"
        "main{max-width:1000px;margin:auto;padding:24px}h1{margin-bottom:4px}h2{margin:0;font-size:22px}"
        "article,header,details{border:1px solid #34425b;background:#101a2c;border-radius:14px;padding:22px;margin:16px 0}"
        "p{margin:10px 0}.tag{color:#ffd366}.muted,small{color:#a9b9ce}"
        ".metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}strong,small{display:block}"
        "strong{font-size:21px}.metrics div{background:#19263b;padding:12px;border-radius:8px}"
        "@media(max-width:650px){main{padding:12px}.metrics{grid-template-columns:repeat(2,1fr)}}"
        "</style><main><header><h1>新制研究榜</h1><p class='tag'>研究觀察 · 非正式可執行榜</p>"
        f"<p>資料截止：{_text(report.get('analysis_date'))}｜實際產出：{_text(report.get('generated_at'))}</p>"
        f"<p>{_text(scope_text)}</p><p class='muted'>{_text(report.get('notice'))}</p>"
        f"<p>{_text(count_text)}</p>"
        "<p class='muted'>相對大盤以加權指數作共同基準；上櫃股並非相對櫃買指數。報酬依供應來源的收盤價格序列計算，非含交易成本的實際損益。</p>"
        "</header>" + ("".join(cards) or empty)
        + f"<details><summary>未列入與資料檢查（{len(report.get('rejected', []))} 筆）</summary><ul>{diagnostics}</ul></details>"
        + "<footer class='muted'>舊制規則、每日榜單與績效圖保留。研究榜不寫入實際績效，也不推定歷史上已發出此名單。</footer></main></html>"
    )


def write_report(report: Mapping[str, Any], output_dir: Path) -> tuple[Path, Path]:
    """Use generation-time filenames and refuse to silently overwrite evidence."""
    stamp = datetime.fromisoformat(str(report["generated_at"]))
    day = str(report["analysis_date"])
    datetime.strptime(day, "%Y-%m-%d")
    stem = f"new-strategy-research-{day}-{stamp.strftime('%Y%m%dT%H%M%S%f%z')}"
    payload = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    html = render_research_html(report)
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path, html_path = output_dir / f"{stem}.json", output_dir / f"{stem}.html"
    if json_path.exists() or html_path.exists():
        raise FileExistsError("同一產出時間的研究檔案已存在；不覆寫研究紀錄")
    with json_path.open("x", encoding="utf-8") as handle:
        handle.write(payload)
    with html_path.open("x", encoding="utf-8") as handle:
        handle.write(html)
    return json_path, html_path


def main() -> int:
    parser = argparse.ArgumentParser(description="從保存證據產出獨立新制研究榜；不掃描、不發送、不寫入雲端")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    bundle = json.loads(args.input.read_text(encoding="utf-8"))
    if not isinstance(bundle, dict):
        parser.error("研究輸入必須為 JSON 物件")
    report = report_from_bundle(bundle)
    for path in write_report(report, args.output_dir):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
