import io
import unittest
from unittest.mock import Mock, patch

import requests
from PIL import Image

from research_delivery import DeliveryRejected, DeliveryUncertain
from top10_telegram import (
    EXECUTABLE_GAP_RISK_TEXT,
    EXECUTABLE_RISK_MODEL_TEXT,
    _comparison_action_lines,
    _tracking_strategy_footer,
    _send_document_bytes,
    _send_photo_bytes,
    build_executable_display_rows,
    build_tracking_performance_report,
    build_top10_display_rows,
    prediction_title,
    render_executable_image,
    render_tracking_performance_image,
    render_tracking_performance_images,
    render_top10_image,
    send_executable_photo,
    send_tracking_performance_photo,
    send_top10_photo,
)


class _Response:
    status_code = 200

    def json(self):
        return {"ok": True, "result": {"message_id": 321}}


class _Session:
    def __init__(self):
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _Response()


class ImageTransportTests(unittest.TestCase):
    """Offline transport contract: one intent, one POST, a genuine receipt."""

    PNG = b"\x89PNG\r\n\x1a\ncontent"
    TRANSPORTS = (_send_photo_bytes, _send_document_bytes)

    def transport(self, sender, session, **kwargs):
        return sender(self.PNG, "test.png", "caption", "private-token", "chat", session, **kwargs)

    def test_valid_receipt_has_exactly_one_intent_before_single_post(self):
        for sender in self.TRANSPORTS:
            with self.subTest(sender=sender.__name__):
                events = []
                session = Mock()
                session.post.side_effect = lambda *args, **kwargs: events.append("post") or _Response()
                result = self.transport(sender, session, before_send=lambda: events.append("intent"))
                self.assertEqual(result, 321)
                self.assertEqual(events, ["intent", "post"])
                session.post.assert_called_once()

    def test_intent_failure_prevents_post_and_preserves_exception(self):
        for sender in self.TRANSPORTS:
            with self.subTest(sender=sender.__name__):
                session, hook = Mock(), Mock(side_effect=RuntimeError("lease lost"))
                with self.assertRaisesRegex(RuntimeError, "lease lost"):
                    self.transport(sender, session, before_send=hook)
                hook.assert_called_once_with()
                session.post.assert_not_called()

    def test_preflight_failures_do_not_record_intent_or_post(self):
        cases = [
            (self.PNG, "test.png", "caption", "", "chat"),
            (self.PNG, "test.png", "caption", "token", ""),
            (b"not PNG", "test.png", "caption", "token", "chat"),
            (self.PNG, "", "caption", "token", "chat"),
            (self.PNG, "test.png", "x" * 1025, "token", "chat"),
        ]
        for sender in self.TRANSPORTS:
            for args in cases:
                with self.subTest(sender=sender.__name__, args=args[:2]):
                    session, hook = Mock(), Mock()
                    with self.assertRaises(DeliveryRejected):
                        sender(*args, session, before_send=hook)
                    hook.assert_not_called()
                    session.post.assert_not_called()

    def test_explicit_rejection_is_safe_even_with_error_http_status(self):
        for sender in self.TRANSPORTS:
            for status in (200, 400, 429, 500):
                with self.subTest(sender=sender.__name__, status=status):
                    response = Mock(status_code=status)
                    response.json.return_value = {"ok": False, "description": "private-token URL"}
                    session = Mock()
                    session.post.return_value = response
                    with self.assertRaises(DeliveryRejected) as caught:
                        self.transport(sender, session)
                    self.assertNotIn("private-token", str(caught.exception))
                    session.post.assert_called_once()

    def test_ambiguous_receipts_and_http_errors_never_count_as_success(self):
        cases = [(200, {"ok": True, "result": {"message_id": value}})
                 for value in (None, False, True, 0, -1, 3.0, 3.5, "3")]
        cases += [
            (500, {"ok": True, "result": {"message_id": 321}}),
            (200, {"ok": 1, "result": {"message_id": 321}}),
            (200, {"ok": "true", "result": {"message_id": 321}}),
            (200, {"result": {"message_id": 321}}),
            (200, []),
        ]
        for sender in self.TRANSPORTS:
            for status, payload in cases:
                with self.subTest(sender=sender.__name__, status=status, payload=payload):
                    response = Mock(status_code=status)
                    response.json.return_value = payload
                    session = Mock()
                    session.post.return_value = response
                    with self.assertRaises(DeliveryUncertain):
                        self.transport(sender, session)
                    session.post.assert_called_once()

    def test_timeouts_and_non_json_are_uncertain_and_sanitized(self):
        for sender in self.TRANSPORTS:
            for error in (requests.Timeout, requests.ConnectionError, ValueError):
                with self.subTest(sender=sender.__name__, error=error):
                    session, hook = Mock(), Mock()
                    if error is ValueError:
                        session.post.return_value.json.side_effect = error("private-token /sendPhoto")
                    else:
                        session.post.side_effect = error("private-token /sendPhoto")
                    with self.assertRaises(DeliveryUncertain) as caught:
                        self.transport(sender, session, before_send=hook)
                    hook.assert_called_once_with()
                    session.post.assert_called_once()
                    self.assertNotIn("private-token", str(caught.exception))
                    self.assertNotIn("/sendPhoto", str(caught.exception))

    def test_single_image_public_senders_render_before_intent(self):
        cases = [(send_top10_photo, "render_top10_image"),
                 (send_executable_photo, "render_executable_image")]
        for sender, renderer in cases:
            with self.subTest(sender=sender.__name__):
                events = []
                session = Mock()
                session.post.side_effect = lambda *args, **kwargs: events.append("post") or _Response()
                with patch(f"top10_telegram.{renderer}", side_effect=lambda *a, **k: events.append("render") or self.PNG):
                    result = sender([], "2026-10-06", "token", "chat", session=session,
                                    before_send=lambda: events.append("intent"))
                self.assertEqual(result, 321)
                self.assertEqual(events, ["render", "intent", "post"])

    def test_render_failure_never_records_intent_or_posts(self):
        for sender, renderer in [(send_top10_photo, "render_top10_image"),
                                 (send_executable_photo, "render_executable_image")]:
            with self.subTest(sender=sender.__name__):
                session, hook = Mock(), Mock()
                with patch(f"top10_telegram.{renderer}", side_effect=RuntimeError("render failed")):
                    with self.assertRaisesRegex(RuntimeError, "render failed"):
                        sender([], "2026-10-06", "token", "chat", session=session, before_send=hook)
                hook.assert_not_called()
                session.post.assert_not_called()

    def test_performance_hooks_wrap_only_unskipped_pages(self):
        events = []
        session = Mock()
        session.post.side_effect = lambda *a, **k: events.append("post") or _Response()
        with patch("top10_telegram.render_tracking_performance_images", return_value=[self.PNG] * 3):
            result = send_tracking_performance_photo(
                [], [], "2026-10-06", "token", "chat", session=session,
                skip_page_numbers={2},
                on_page_sending=lambda page, total: events.append(("intent", page, total)),
                on_page_sent=lambda page, message, total: events.append(("receipt", page, message, total)),
            )
        self.assertEqual(result, 321)
        self.assertEqual(events, [("intent", 1, 3), "post", ("receipt", 1, 321, 3),
                                  ("intent", 3, 3), "post", ("receipt", 3, 321, 3)])

    def test_performance_intent_failure_stops_before_post(self):
        session, receipt = Mock(), Mock()
        with patch("top10_telegram.render_tracking_performance_images", return_value=[self.PNG] * 2):
            with self.assertRaisesRegex(RuntimeError, "lease lost"):
                send_tracking_performance_photo(
                    [], [], "2026-10-06", "token", "chat", session=session,
                    on_page_sending=Mock(side_effect=RuntimeError("lease lost")), on_page_sent=receipt,
                )
        session.post.assert_not_called()
        receipt.assert_not_called()

    def test_performance_uncertain_receipt_stops_later_pages(self):
        session, receipt, intent = Mock(), Mock(), Mock()
        session.post.side_effect = requests.Timeout("secret URL")
        with patch("top10_telegram.render_tracking_performance_images", return_value=[self.PNG] * 2):
            with self.assertRaises(DeliveryUncertain):
                send_tracking_performance_photo(
                    [], [], "2026-10-06", "token", "chat", session=session,
                    on_page_sending=intent, on_page_sent=receipt,
                )
        session.post.assert_called_once()
        intent.assert_called_once_with(1, 2)
        receipt.assert_not_called()

    def test_performance_receipt_persistence_failure_stops_later_pages(self):
        session, intent = Mock(), Mock()
        session.post.return_value = _Response()
        receipt = Mock(side_effect=RuntimeError("receipt save failed"))
        with patch("top10_telegram.render_tracking_performance_images", return_value=[self.PNG] * 2):
            with self.assertRaisesRegex(RuntimeError, "receipt save failed"):
                send_tracking_performance_photo(
                    [], [], "2026-10-06", "token", "chat", session=session,
                    on_page_sending=intent, on_page_sent=receipt,
                )
        session.post.assert_called_once()
        intent.assert_called_once_with(1, 2)
        receipt.assert_called_once_with(1, 321, 2)

    def test_performance_all_confirmed_pages_are_skipped_without_intent(self):
        session, intent, receipt = Mock(), Mock(), Mock()
        with patch("top10_telegram.render_tracking_performance_images", return_value=[self.PNG] * 2):
            result = send_tracking_performance_photo(
                [], [], "2026-10-06", "token", "chat", session=session,
                skip_page_numbers={1, 2}, on_page_sending=intent, on_page_sent=receipt,
            )
        self.assertIsNone(result)
        session.post.assert_not_called()
        intent.assert_not_called()
        receipt.assert_not_called()


class Top10TelegramTests(unittest.TestCase):
    def test_tracking_report_uses_persisted_schema2_cumulative_summary(self):
        cumulative = {
            "execution_schema_2_plus": {
                "trade_count": 3,
                "win_rate_pct": 66.67,
                "estimated_net_pnl_total": 1234,
            },
            "legacy": {"trade_count": 2, "win_rate_pct": 50},
            "excluded_count": 4,
        }

        report = build_tracking_performance_report(
            [],
            [],
            "2026-09-09",
            cumulative_summary=cumulative,
        )

        self.assertTrue(report["cumulative_available"])
        self.assertEqual(report["cumulative_strategy_count"], 3)
        self.assertEqual(report["cumulative_strategy_win_rate"], 66.67)
        self.assertEqual(report["cumulative_legacy_count"], 2)
        self.assertEqual(report["cumulative_excluded_count"], 4)
        self.assertIn("累積模擬勝率僅計區間已結", _tracking_strategy_footer(report))

    def test_tracking_without_cumulative_summary_labels_daily_mixed_cohort(self):
        report = build_tracking_performance_report([], [], "2026-09-09")
        footer = _tracking_strategy_footer(report)
        self.assertIn("本日已結模擬勝率可能混列舊制與區間", footer)
        self.assertNotIn("累積模擬勝率僅計區間已結", footer)

    def test_tracking_report_counts_terminal_holding_data_gaps(self):
        records = [{
            "position_id": "2330:2026-09-01",
            "ticker": "2330",
            "name": "台積電",
            "signal_date": "2026-09-01",
            "entry_date": "2026-09-02",
            "action": "EXECUTION_DATA_GAP",
            "data_status": "execution_data_gap",
            "pnl_pct": None,
            "daily_return_pct": None,
        }]

        report = build_tracking_performance_report(records, [], "2026-09-04")

        self.assertEqual(report["tracked_count"], 0)
        self.assertEqual(report["data_gap_count"], 1)
        self.assertEqual(report["actions"]["EXECUTION_DATA_GAP"], 1)
        self.assertEqual(report["excluded_count"], 1)

    def setUp(self):
        self.rows = [{
            "Rank": 1,
            "代號": "2330",
            "名稱": "台積電",
            "產業": "半導體",
            "Score": 78,
            "評級": "強勢買進",
            "收盤價": 1234,
            "漲跌幅": 1.25,
            "WinRate": 56.78,
            "Backtest_Samples": 42,
            "Entry_Status": "等待拉回",
        }]

    def test_missing_samples_do_not_become_zero_percent_win_rate(self):
        rows = build_top10_display_rows([{
            "代號": "2317", "名稱": "鴻海", "WinRate": 0, "Backtest_Samples": 0,
        }])
        self.assertEqual(rows[0]["win_rate_text"], "--")
        self.assertEqual(rows[0]["sample_text"], "--")
        self.assertEqual(rows[0]["sample_breakdown_text"], "舊制待回補")
        self.assertEqual(rows[0]["credibility"], "資料未提供")

        missing = build_top10_display_rows([{"代號": "2454", "名稱": "聯發科"}])
        self.assertEqual(missing[0]["win_rate_text"], "--")
        self.assertEqual(missing[0]["sample_text"], "--")
        self.assertEqual(missing[0]["credibility"], "資料未提供")

    def test_prediction_rows_distinguish_total_training_validation_from_legacy(self):
        split = dict(
            self.rows[0], Entry_Status="現在可執行",
            Backtest_Schema="executable_v3", Backtest_Samples=1,
            Backtest_Overall_Samples=2, Backtest_Training_Samples=1,
            Validation_Samples=1,
        )
        top = build_top10_display_rows([split])[0]
        executable = build_executable_display_rows([split])[0]
        self.assertEqual(top["current_sample_text"], "新制 全2/訓1/驗1")
        self.assertEqual(executable["current_sample_text"], "新制 全2/訓1/驗1")
        self.assertEqual(top["sample_breakdown_text"], "舊制待回補")
        self.assertIn("舊制待回補", executable["sample_credibility_text"])
        self.assertEqual(executable["credibility_text"], "資料未提供")
        self.assertEqual(top["win_rate_label"], "舊制技術回測")

        legacy = build_executable_display_rows([
            dict(self.rows[0], Entry_Status="現在可執行")
        ])[0]
        self.assertEqual(legacy["current_sample_text"], "新制 原制42/驗--")
        self.assertEqual(legacy["sample_breakdown_text"], "舊制待回補")
        self.assertEqual(legacy["win_rate_label"], "舊制技術回測")

    def test_renderer_returns_a_valid_mobile_png(self):
        png = render_top10_image(self.rows * 10, "2026-08-27")
        image = Image.open(io.BytesIO(png))
        self.assertEqual(image.format, "PNG")
        self.assertEqual(image.size, (1080, 1400))

    def test_prediction_title_uses_the_next_weekday(self):
        self.assertEqual(prediction_title("2026-08-26"), "8/27股票預測")
        self.assertEqual(prediction_title("2026-08-28"), "8/31股票預測")
        self.assertEqual(prediction_title("invalid"), "下一交易日股票預測")

    def test_empty_executable_top10_has_an_honest_empty_image(self):
        png = render_top10_image([], "2026-08-27")
        image = Image.open(io.BytesIO(png))
        self.assertEqual(image.size, (1080, 1400))

    def test_executable_list_filters_exact_status_and_keeps_original_rank(self):
        waiting = dict(self.rows[0], Rank=2, 代號="2317", Entry_Status="等待拉回")
        mini_k = [
            {"open": 100, "high": 104, "low": 99, "close": 103},
            {"open": 103, "high": 106, "low": 102, "close": 105},
        ]
        ready = dict(
            self.rows[0], Rank=26, Entry_Status="現在可執行",
            Entry_Low=1200, Entry_High=1235, Entry_Stop=1170, Entry_Target=1330, Entry_RRR=1.5,
            Entry_Reason="價格位於 20MA 回測區，且量比達標。", Mini_K=mini_k,
        )
        rows = build_executable_display_rows([waiting, ready])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["entry_zone_text"], "1200–1235")
        self.assertEqual(rows[0]["close_value"], 1234)
        self.assertNotIn("source_rank_text", rows[0])
        self.assertNotIn("rrr_text", rows[0])
        self.assertEqual(rows[0]["risk_entry_price"], 1235)
        self.assertEqual(rows[0]["suggested_shares"], 68)
        self.assertLessEqual(rows[0]["estimated_loss"], 5000)
        self.assertGreater(
            rows[0]["estimated_loss"],
            rows[0]["suggested_shares"] * (1235 - 1170),
        )
        self.assertEqual(rows[0]["analysis"], "價格位於 20MA 回測區，且量比達標。")
        self.assertEqual(len(rows[0]["mini_kbars"]), 2)

        png = render_executable_image([ready], "2026-08-27")
        image = Image.open(io.BytesIO(png))
        self.assertEqual(image.size, (1080, 1800))

    def test_odd_lot_plan_caps_each_trade_loss_independently(self):
        ready = [
            dict(
                self.rows[0], 代號="1111", 收盤價=100, Entry_Status="現在可執行",
                Entry_Low=95, Entry_High=100, Entry_Stop=90, Entry_Target=115,
            ),
            dict(
                self.rows[0], 代號="2222", 收盤價=200, Entry_Status="現在可執行",
                Entry_Low=190, Entry_High=200, Entry_Stop=180, Entry_Target=230,
            ),
        ]
        rows = build_executable_display_rows(ready)
        self.assertTrue(all(row["suggested_shares"] > 0 for row in rows))
        self.assertEqual([row["suggested_shares"] for row in rows], [472, 236])
        self.assertTrue(all(row["estimated_loss"] <= 5000 for row in rows))
        self.assertGreater(sum(row["estimated_loss"] for row in rows), 9000)

    def test_position_size_uses_entry_zone_high_not_current_price(self):
        ready = dict(
            self.rows[0], 收盤價=95, Entry_Status="現在可執行",
            Entry_Low=95, Entry_High=100, Entry_Stop=90, Entry_Target=115,
        )

        row = build_executable_display_rows([ready])[0]

        self.assertEqual(row["risk_entry_price"], 100)
        self.assertEqual(row["suggested_shares"], 472)
        self.assertLessEqual(row["estimated_loss"], 5000)

    def test_image_disclosure_mentions_model_costs_and_gap_risk(self):
        self.assertIn("手續費", EXECUTABLE_RISK_MODEL_TEXT)
        self.assertIn("每筆最低", EXECUTABLE_RISK_MODEL_TEXT)
        self.assertIn("交易稅", EXECUTABLE_RISK_MODEL_TEXT)
        self.assertIn("停損滑價", EXECUTABLE_RISK_MODEL_TEXT)
        self.assertIn("跳空", EXECUTABLE_GAP_RISK_TEXT)
        self.assertIn("可能超額", EXECUTABLE_GAP_RISK_TEXT)

    def test_executable_chart_keeps_the_latest_30_real_bars(self):
        mini_k = [
            {"open": 100 + index, "high": 102 + index, "low": 99 + index, "close": 101 + index}
            for index in range(35)
        ]
        ready = dict(self.rows[0], Entry_Status="現在可執行", Mini_K=mini_k)
        bars = build_executable_display_rows([ready])[0]["mini_kbars"]
        self.assertEqual(len(bars), 30)
        self.assertEqual(bars[0]["open"], 105)
        self.assertEqual(bars[-1]["close"], 135)

    def test_position_size_is_unavailable_when_stop_is_not_below_current_price(self):
        ready = dict(
            self.rows[0], Entry_Status="現在可執行", Entry_Stop=1234, Entry_Target=1300,
        )
        row = build_executable_display_rows([ready])[0]
        self.assertEqual(row["suggested_shares"], 0)
        self.assertEqual(row["suggested_shares_text"], "無法計算")
        self.assertEqual(row["estimated_loss_text"], "--")

    def test_empty_executable_list_still_returns_an_honest_png(self):
        png = render_executable_image([dict(self.rows[0], Entry_Status="等待拉回")], "2026-08-27")
        image = Image.open(io.BytesIO(png))
        self.assertEqual(image.size, (1080, 1800))

    def test_tracking_report_uses_previous_analysis_and_excludes_rows_without_pnl(self):
        records = []
        positions = []
        for index in range(12):
            pnl = float(11 - index)
            records.append({
                "ticker": f"{1000 + index}", "name": f"股票{index}",
                "entry_date": "2026-08-27", "entry_price": 100, "mark_price": 100 + pnl,
                "daily_return_pct": pnl / 10, "pnl_pct": pnl, "data_status": "ok",
                "action": "HOLD", "entry_win_rate": 55, "entry_backtest_samples": 40,
            })
            positions.append({
                "ticker": f"{1000 + index}", "entry_date": "2026-08-27",
                "status": "OPEN", "pnl_pct": pnl,
            })
        records[-1]["data_status"] = "missing"
        records[-1]["daily_return_pct"] = 999
        records.append({
            "ticker": "TODAY", "name": "當日新榜", "entry_date": "2026-08-28",
            "daily_return_pct": None, "pnl_pct": 0, "data_status": "ok", "action": "ENTRY",
        })
        positions.append({
            "ticker": "TODAY", "entry_date": "2026-08-28", "status": "OPEN", "pnl_pct": 0,
        })
        records.append({
            "ticker": "OLD", "name": "舊基準", "entry_date": "2026-08-26",
            "daily_return_pct": 999, "pnl_pct": 999, "data_status": "ok", "action": "HOLD",
        })
        positions.append({
            "ticker": "OLD", "entry_date": "2026-08-26", "status": "OPEN", "pnl_pct": 999,
        })
        report = build_tracking_performance_report(records, positions, "2026-08-28")
        self.assertEqual(report["valid_count"], 11)
        self.assertEqual(report["missing_count"], 1)
        self.assertEqual(report["excluded_count"], 2)
        self.assertEqual(len(report["rows"]), 11)
        self.assertEqual(report["page_count"], 2)
        self.assertEqual(report["display_mode"], "已成交且已有跨日損益的全部標的")
        self.assertNotIn("1011", [row["ticker"] for row in report["rows"]])
        self.assertNotIn("TODAY", [row["ticker"] for row in report["rows"]])
        self.assertNotIn("OLD", [row["ticker"] for row in report["rows"]])
        self.assertNotEqual(report["daily_average"], 999)
        first = next(row for row in report["rows"] if row["ticker"] == "1000")
        self.assertEqual(first["daily_price_change"], 11)
        self.assertEqual(first["holding_price_change"], 11)
        self.assertTrue(first["daily_price_change_text"].startswith("+"))
        self.assertEqual(first["holding_price_change_text"], "+11")

        pages = render_tracking_performance_images(records, positions, "2026-08-28")
        self.assertEqual(len(pages), 2)
        self.assertTrue(all(page.startswith(b"\x89PNG") for page in pages))

    def test_historical_report_is_not_rewritten_by_latest_position_status(self):
        records = [{
            "position_id": "2330:2026-08-27", "ticker": "2330", "name": "台積電",
            "signal_date": "2026-08-27", "entry_date": "2026-08-28",
            "entry_price": 100, "mark_price": 102, "daily_return_pct": 1,
            "pnl_pct": 2, "data_status": "ok", "action": "HOLD", "status": "OPEN",
        }]
        latest_positions = [{
            "position_id": "2330:2026-08-27", "ticker": "2330",
            "signal_date": "2026-08-27", "entry_date": "2026-08-28",
            "status": "CLOSED_SL", "pnl_pct": -10, "close_date": "2026-09-03",
        }]
        report = build_tracking_performance_report(records, latest_positions, "2026-08-29")
        self.assertEqual(report["open_count"], 1)
        self.assertEqual(report["closed_count"], 0)
        self.assertEqual(report["open_average"], 2)
        self.assertEqual(report["rows"][0]["status"], "OPEN")

    def test_tracking_report_exposes_observed_diagnostics_market_and_concentration(self):
        records = []
        for ticker, pnl in (("2330", -3.0), ("2454", 1.0)):
            records.append({
                "position_id": f"{ticker}:2026-08-27", "ticker": ticker, "name": ticker,
                "signal_date": "2026-08-27", "entry_date": "2026-08-28",
                "entry_price": 100, "mark_price": 100 + pnl,
                "daily_return_pct": pnl, "pnl_pct": pnl, "data_status": "ok",
                "action": "HOLD", "status": "OPEN", "execution_schema": 2,
                "signal_industry": "半導體", "benchmark_return_pct": -1,
                "excess_return_pct": pnl + 1,
                "signal_change_pct": 4 if pnl < 0 else 1,
                "decline_diagnostic": "與大盤同步走弱（大盤 -1.0%）" if pnl < 0 else None,
                "net_pnl_amount": pnl * 100, "estimated_transaction_cost": 42,
            })
        report = build_tracking_performance_report(records, [], "2026-08-29")
        self.assertEqual(report["largest_industry"], "半導體")
        self.assertEqual(report["largest_industry_share"], 100)
        self.assertEqual(report["benchmark_average"], -1)
        self.assertEqual(report["excess_average"], 0)
        self.assertEqual(report["leading_decline_category"], "大盤同步")
        self.assertEqual(report["leading_decline_count"], 1)
        self.assertEqual(report["hot_entry_losing_count"], 1)
        loser = next(row for row in report["rows"] if row["ticker"] == "2330")
        self.assertIn("大盤", loser["decline_diagnostic"])
        self.assertEqual(loser["net_pnl_amount"], -300)

    def test_tracking_renderer_returns_a_valid_mobile_png(self):
        records = [{
            "ticker": "2330", "name": "台積電", "entry_date": "2026-08-27",
            "entry_price": 1230, "mark_price": 1234, "daily_return_pct": 1.2,
            "pnl_pct": 0.3, "data_status": "ok", "action": "ENTRY",
            "entry_win_rate": 56.7, "entry_backtest_samples": 42,
        }]
        positions = [{
            "ticker": "2330", "entry_date": "2026-08-27", "status": "OPEN", "pnl_pct": 0.3,
        }]
        png = render_tracking_performance_image(records, positions, "2026-08-28")
        image = Image.open(io.BytesIO(png))
        self.assertEqual(image.format, "PNG")
        self.assertEqual(image.size, (1080, 1400))

    def test_performance_uses_frozen_entry_evidence_and_marks_execution_cohort(self):
        common = {
            "signal_date": "2026-09-01", "entry_date": "2026-09-02",
            "entry_price": 100, "mark_price": 101, "daily_return_pct": 1,
            "pnl_pct": 1, "data_status": "ok", "action": "HOLD", "status": "OPEN",
        }
        records = [
            dict(common, ticker="2330", name="新版", execution_schema=2,
                 entry_win_rate=51.2, entry_backtest_samples=1,
                 entry_backtest_schema="executable_v3",
                 entry_backtest_overall_samples=2,
                 entry_backtest_training_samples=1,
                 entry_backtest_validation_samples=1),
            dict(common, ticker="2317", name="舊制", execution_schema=1,
                 entry_win_rate=60, entry_backtest_samples=40),
        ]
        # A later ranking must never alter either historical entry-day snapshot.
        positions = [
            dict(records[0], entry_win_rate=95, entry_backtest_samples=99,
                 entry_backtest_overall_samples=120),
            dict(records[1], entry_win_rate=95, entry_backtest_samples=99),
        ]
        rows = build_tracking_performance_report(records, positions, "2026-09-03")["rows"]
        by_ticker = {row["ticker"]: row for row in rows}
        self.assertEqual(by_ticker["2330"]["strategy_label"], "區間策略")
        self.assertEqual(by_ticker["2330"]["backtest_sample_text"], "全2/訓1/驗1")
        self.assertEqual(by_ticker["2330"]["backtest_win_rate_text"], "51.2%")
        self.assertEqual(by_ticker["2317"]["strategy_label"], "舊制")
        self.assertEqual(by_ticker["2317"]["backtest_sample_text"], "原制40/驗--")
        self.assertEqual(by_ticker["2317"]["backtest_win_rate_text"], "60.0%")

    def test_sender_posts_png_and_returns_message_id(self):
        session = _Session()
        message_id = send_top10_photo(
            self.rows,
            "2026-08-27",
            "secret-token",
            "12345",
            session=session,
        )
        self.assertEqual(message_id, 321)
        self.assertEqual(len(session.calls), 1)
        url, kwargs = session.calls[0]
        self.assertEqual(url, "https://api.telegram.org/botsecret-token/sendPhoto")
        self.assertEqual(kwargs["data"]["chat_id"], "12345")
        self.assertEqual(kwargs["files"]["photo"][2], "image/png")
        self.assertTrue(kwargs["files"]["photo"][1].startswith(b"\x89PNG"))

    def test_sender_requires_both_credentials(self):
        with self.assertRaisesRegex(RuntimeError, "TELEGRAM_BOT_TOKEN"):
            send_top10_photo(self.rows, "2026-08-27", "", "12345")

    def test_delayed_publication_note_is_visible_on_both_prediction_senders(self):
        note = "延遲盤前補掃｜分析日2026-10-05｜實際生成2026-10-06 06:00台北；非昨晚已發布"
        for sender in (send_top10_photo, send_executable_photo):
            session = _Session()
            sender(self.rows, "2026-10-05", "token", "chat", session=session, publication_note=note)
            self.assertIn(note, session.calls[0][1]["data"]["caption"])

    def test_executable_sender_uses_a_separate_filename_and_caption(self):
        session = _Session()
        ready = dict(self.rows[0], Entry_Status="現在可執行")
        message_id = send_executable_photo([ready], "2026-08-27", "token", "chat", session=session)
        self.assertEqual(message_id, 321)
        url, kwargs = session.calls[0]
        self.assertEqual(url, "https://api.telegram.org/bottoken/sendDocument")
        self.assertEqual(kwargs["files"]["document"][0], "executable-2026-08-27.png")
        self.assertEqual(kwargs["files"]["document"][2], "image/png")
        self.assertTrue(kwargs["files"]["document"][1].startswith(b"\x89PNG"))
        self.assertIn("8/28股票預測", kwargs["data"]["caption"])

    def test_executable_sender_can_render_the_exact_preselected_top10_population(self):
        session = _Session()
        first = dict(self.rows[0], 代號="1111", Entry_Status="現在可執行")
        selected = [dict(self.rows[0], 代號="2222", Entry_Status="現在可執行")]

        message_id = send_executable_photo(
            [first, *selected],
            "2026-08-27",
            "token",
            "chat",
            selected_results=selected,
            session=session,
        )

        self.assertEqual(message_id, 321)
        self.assertIn("共 1 檔", session.calls[0][1]["data"]["caption"])
        self.assertEqual(
            [row["ticker"] for row in build_top10_display_rows(selected)],
            [row["ticker"] for row in build_executable_display_rows(selected)],
        )

    def test_tracking_sender_uses_separate_filename_and_truthful_caption(self):
        session = _Session()
        records = [{
            "ticker": "2330", "name": "台積電", "entry_date": "2026-08-27",
            "entry_price": 100, "mark_price": 101, "daily_return_pct": 1,
            "pnl_pct": 1, "data_status": "ok", "action": "ENTRY",
        }]
        message_id = send_tracking_performance_photo(
            records,
            [{"ticker": "2330", "entry_date": "2026-08-27", "status": "OPEN", "pnl_pct": 1}],
            "2026-08-28",
            "token",
            "chat",
            session=session,
        )
        self.assertEqual(message_id, 321)
        _, kwargs = session.calls[0]
        self.assertEqual(kwargs["files"]["photo"][0], "tracking-performance-2026-08-28.png")
        self.assertIn("只採真實盤後行情", kwargs["data"]["caption"])

    def test_tracking_sender_sends_every_page(self):
        session = _Session()
        records = []
        positions = []
        for index in range(11):
            ticker = str(2000 + index)
            records.append({
                "ticker": ticker, "name": f"股票{index}", "entry_date": "2026-08-27",
                "entry_price": 100, "mark_price": 100, "daily_return_pct": 0,
                "pnl_pct": 0, "data_status": "ok", "action": "ENTRY",
            })
            positions.append({
                "ticker": ticker, "entry_date": "2026-08-27", "status": "OPEN", "pnl_pct": 0,
            })
        message_id = send_tracking_performance_photo(
            records, positions, "2026-08-28", "token", "chat", session=session,
        )
        self.assertEqual(message_id, 321)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(
            session.calls[0][1]["files"]["photo"][0],
            "tracking-performance-2026-08-28-p1-of-2.png",
        )
        self.assertEqual(
            session.calls[1][1]["files"]["photo"][0],
            "tracking-performance-2026-08-28-p2-of-2.png",
        )

        resumed_session = _Session()
        sent_callbacks = []
        resumed_id = send_tracking_performance_photo(
            records,
            positions,
            "2026-08-28",
            "token",
            "chat",
            session=resumed_session,
            skip_page_numbers={1},
            on_page_sent=lambda page, message, total: sent_callbacks.append(
                (page, message, total)
            ),
        )
        self.assertEqual(resumed_id, 321)
        self.assertEqual(len(resumed_session.calls), 1)
        self.assertEqual(
            resumed_session.calls[0][1]["files"]["photo"][0],
            "tracking-performance-2026-08-28-p2-of-2.png",
        )
        self.assertEqual(sent_callbacks, [(2, 321, 2)])


class ComparisonActionCopyTests(unittest.TestCase):
    def test_price_levels_and_clear_action(self):
        for zone, low, high in (("525–551", "525", "551"), ("316–328.5", "316", "328.5")):
            with self.subTest(zone=zone):
                self.assertEqual(
                    _comparison_action_lines(zone),
                    (f"先等 {low} 附近回測守穩，不直接買", f"開盤低於 {low} 取消；高於 {high} 不追"),
                )

    def test_unverified_entry_zone_never_suggests_order(self):
        self.assertEqual(_comparison_action_lines("--"), ("先觀察，不直接買", "進場區間未確認，不掛單"))


if __name__ == "__main__":
    unittest.main()
