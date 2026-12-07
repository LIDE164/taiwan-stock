from datetime import datetime, timedelta
import unittest
from unittest.mock import Mock

from legacy_extension_audit import audit_row, persist_extension_audit
from legacy_extension_notices import evaluate_extension_watchlist

NOW = datetime.fromisoformat("2026-12-07T10:05:00+08:00")


class ExtensionAuditTests(unittest.TestCase):
    def test_real_elapsed_times_are_distinct_from_quote_age(self):
        db = Mock()
        first = NOW - timedelta(minutes=25)
        bar = NOW - timedelta(minutes=5)
        row = audit_row("2330", "confirmed", verdict={"observed_at": bar.isoformat(),
                        "checks": {"opening": True, "confirmation": True, "market": True}},
                        first_confirmation=first)
        persist_extension_audit(db, day="2026-12-07", slot="1000", analysis_day="2026-12-04",
                                checked_at=NOW, outcome="sent", rows=[row], accepted_at=NOW + timedelta(seconds=5),
                                receipt_matches_current=True)
        data = db.collection.return_value.document.return_value.set.call_args.args[0]["rows"][0]
        self.assertEqual(data["confirmation_to_check_seconds"], 1500)
        self.assertEqual(data["bar_age_at_check_seconds"], 300)
        self.assertEqual(data["confirmation_to_accept_seconds"], 1505)
        self.assertEqual(row["first_confirmed_bar_at"], first.isoformat())
        self.assertNotIn("confirmation_to_accept_seconds", row)

    def test_invalid_benchmark_audits_each_ticker_and_evaluates_no_gate(self):
        rows = [{"代號": "2330"}, {"代號": "8358"}]
        audits = []
        approved, summary = evaluate_extension_watchlist(rows, NOW, ([], None, [], None, {}, {}),
                                                          audit_rows=audits)
        self.assertEqual((approved, summary), ([], {"benchmark_unverified": 2}))
        self.assertEqual([r["ticker"] for r in audits], ["2330", "8358"])
        self.assertTrue(all(r["checks"] == {"opening": None, "confirmation": None, "market": None} for r in audits))

    def test_first_confirmation_is_earlier_than_current_bar_and_does_not_change_selection(self):
        from tests.test_legacy_extension import confirmed_stock, flat_market
        check = NOW.replace(hour=9, minute=35)
        def bars(items):
            rows = [{**x, "timestamp": datetime.fromisoformat(x["timestamp"])} for x in items]
            rows.append({**rows[-1], "timestamp": rows[-1]["timestamp"] + timedelta(minutes=5)})
            return rows
        row = {"代號": "2330", "名稱": "測試股票",
               "Legacy_Notice_Zone": {"Entry_Low": 100, "Entry_High": 104}}
        market = bars(flat_market())
        evidence = market, 100, market, 100, {"2330": 101}, {"2330": bars(confirmed_stock())}
        recorded = []
        original = evaluate_extension_watchlist([row], check, evidence)
        actual = evaluate_extension_watchlist([row], check, evidence, audit_rows=recorded)
        self.assertEqual(actual, original)
        self.assertTrue(actual[0])
        self.assertEqual(recorded[0]["first_confirmed_bar_at"], "2026-12-07T09:30:00+08:00")
        self.assertEqual(recorded[0]["bar_at"], "2026-12-07T09:35:00+08:00")

    def test_unknown_values_are_not_serialized_as_a_signal(self):
        row = audit_row("2330", "raw detail or secret", verdict={"checks": {"opening": "true"}})
        self.assertEqual(row["reason"], "unknown")
        self.assertIsNone(row["checks"]["opening"])


if __name__ == "__main__":
    unittest.main()
