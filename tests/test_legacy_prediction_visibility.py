"""Read-only Telegram image regressions; transports are always mocked."""

from copy import deepcopy
import unittest
from unittest.mock import patch

from PIL import ImageDraw

from ranking_comparison import build_comparison_rows
from tests import test_ranking_comparison as fixtures
from top10_telegram import (
    build_executable_display_rows, legacy_empty_explanation,
    render_executable_image, render_top10_image, send_executable_photo,
)


class LegacyPredictionVisibilityTests(unittest.TestCase):
    def setUp(self):
        request = patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network"))
        request.start()
        self.addCleanup(request.stop)

    def record(self, **updates):
        return fixtures.RankingComparisonTests.record(Data_Date="2026-11-30", **updates)

    def drawn_text(self, render):
        texts = []
        original = ImageDraw.ImageDraw.text

        def capture(draw, xy, text, *args, **kwargs):
            texts.append(text)
            return original(draw, xy, text, *args, **kwargs)

        with patch.object(ImageDraw.ImageDraw, "text", capture):
            png = render()
        self.assertTrue(png.startswith(b"\x89PNG"))
        return "\n".join(texts)

    def test_empty_new_image_points_to_the_separate_legacy_prediction(self):
        text = self.drawn_text(lambda: render_top10_image([], "2026-11-30"))
        self.assertIn("此圖僅新制；舊制請看另附的「股票預測」PNG", text)

    def test_legacy_only_stock_stays_visible_when_new_list_is_empty(self):
        source = [self.record()]
        before = deepcopy(source)
        comparison = build_comparison_rows(source)
        text = self.drawn_text(lambda: render_executable_image(
            source, "2026-11-30", selected_results=[], comparison_results=comparison,
        ))
        self.assertIn("新舊制可執行榜", text)
        self.assertIn("新制 0・舊制 1", text)
        self.assertIn("2330", text)
        self.assertNotIn("保存候選", text)
        self.assertEqual(source, before)

    def test_empty_comparison_explains_saved_low_scores_without_promoting_names(self):
        source = [self.record(Score=64), self.record(ticker="2317", Score=50)]
        before = deepcopy(source)
        comparison = build_comparison_rows(source)
        self.assertEqual(comparison, [])
        lines = legacy_empty_explanation(source)
        self.assertIn("保存候選 2 檔｜舊制規則符合 0 檔", lines)
        self.assertTrue(any("65 分" in line for line in lines))
        self.assertTrue(any("60 分" in line for line in lines))
        text = self.drawn_text(lambda: render_executable_image(source, "2026-11-30", comparison_results=[]))
        self.assertIn(lines[0], text)
        self.assertIn("分數沿用目前保存值", text)
        self.assertEqual(build_executable_display_rows(comparison, comparison=True), [])
        self.assertEqual(source, before)

    def test_missing_data_and_explicit_empty_selection_are_not_marketwide_rejections(self):
        self.assertIn("無法推論全市場", "\n".join(legacy_empty_explanation([])))
        self.assertIn("請核對本次選取結果", "\n".join(legacy_empty_explanation([self.record()])))
        missing = self.record(Score=None)
        lines = legacy_empty_explanation([missing])
        self.assertTrue(any("Score" in line for line in lines))
        self.assertIn("舊制規則符合 0 檔", lines[0])

    def test_caption_distinguishes_versions_and_reports_truthful_empty_reason(self):
        with patch("top10_telegram._send_document_bytes", return_value=42) as send:
            result = send_executable_photo([self.record(Score=64)], "2026-11-30", "token", "chat", comparison_results=[])
        self.assertEqual(result, 42)
        caption = send.call_args.args[2]
        self.assertIn("12/1股票預測｜新舊制可執行榜｜分析日 2026-11-30", caption)
        self.assertIn("保存候選 1 檔｜舊制規則符合 0 檔", caption)
        self.assertIn("65 分", caption)
        self.assertLess(len(caption.encode("utf-16-le")) // 2, 1024)


if __name__ == "__main__":
    unittest.main()
