"""Offline export tests: no live quotes, Firebase, or Telegram."""

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from new_strategy_research_export import report_from_bundle, render_research_html, write_report


class ResearchExportTests(unittest.TestCase):
    def report(self):
        return {
            "analysis_date": "2026-11-26", "generated_at": "2026-11-27T08:50:00+08:00",
            "research_only": True, "scope": "保存候選池", "notice": "非正式可執行",
            "rows": [{"ticker": "2330", "name": "<script>alert(1)</script>", "close": 100.0,
                      "research_status": "觀察", "research_reasons": ["<img src=x onerror=alert(1)>"]}],
            "rejected": [{"ticker": "9999", "reasons": ["缺少當日資料"]}],
        }

    def test_export_escapes_untrusted_text_and_keeps_missing_metrics_explicit(self):
        html = render_research_html(self.report())
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("資料不足", html)
        self.assertIn("非正式可執行榜", html)
        self.assertIn("2026-11-26", html)
        self.assertIn("2026-11-27T08:50:00+08:00", html)
        self.assertIn("缺少當日資料", html)

    def test_empty_report_is_valid_and_not_replaced_with_recommendations(self):
        report = self.report()
        report["rows"] = []
        self.assertIn("保留空榜", render_research_html(report))

    def test_export_retains_actual_generation_time_and_cannot_overwrite(self):
        report = self.report()
        with tempfile.TemporaryDirectory() as directory:
            paths = write_report(report, Path(directory))
            self.assertEqual(json.loads(paths[0].read_text(encoding="utf-8")), report)
            self.assertTrue(paths[1].exists())
            self.assertIn("2026-11-26-20261127T085000", paths[0].name)
            with self.assertRaises(FileExistsError):
                write_report(report, Path(directory))
            self.assertEqual(json.loads(paths[0].read_text(encoding="utf-8")), report)

    def test_nonfinite_json_is_rejected_before_any_file_is_created(self):
        report = self.report()
        report["rows"][0]["close"] = float("nan")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                write_report(report, Path(directory))
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_bundle_passes_dated_observations_without_forward_filling(self):
        bundle = {"analysis_date": "2026-11-26", "records": [],
                  "histories": {"2330": [{"date": "2026-11-25", "Close": 100},
                                           {"date": "2026-11-26", "Close": None}]},
                  "benchmark_history": [], "snapshot_source": "saved snapshot"}
        now = datetime(2026, 11, 27, tzinfo=timezone.utc)
        with patch("new_strategy_research_export.build_new_strategy_research", return_value={}) as build:
            report = report_from_bundle(bundle, generated_at=now)
        frame = build.call_args.kwargs["histories"]["2330"]
        self.assertEqual(len(frame), 2)
        self.assertTrue(frame.Close.isna().iloc[-1])
        self.assertEqual(build.call_args.args[1], "2026-11-26")
        self.assertEqual(build.call_args.kwargs["generated_at"], now)
        self.assertEqual(report["provenance"]["snapshot_source"], "saved snapshot")

    def test_malformed_bundle_is_not_treated_as_empty_success(self):
        for bundle in ({}, {"records": {}, "histories": {}}, {"records": [], "histories": []}):
            with self.subTest(bundle=bundle), self.assertRaises(ValueError):
                report_from_bundle(bundle)


if __name__ == "__main__":
    unittest.main()
