"""Automated unit tests verifying idempotency, quarantine, dollar math, and email grounding."""

from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from src.comms import (
    generate_carrier_dispute_email,
    generate_customer_update_email,
    generate_top3_root_causes,
    verify_email_grounding,
)
from src.db import get_connection, init_db
from src.dirty_feed import simulate_dirty_feed
from src.ingest import (
    ingest_erp_records,
    replay_quarantined_record,
    run_seed_ingestion,
)
from src.parsers import parse_money_to_usd, parse_timestamp
from src.reconcile import compute_metrics, run_reconciliation
from src.seed_data import generate_seed_files


class TestSwiftShipPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.raw_dir = self.tmp_path / "raw"
        self.db_path = self.tmp_path / "test.db"
        self.seed_counts = generate_seed_files(self.raw_dir)
        init_db(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_seed_volume_meets_requirements(self) -> None:
        self.assertGreaterEqual(self.seed_counts["erp_orders_raw"], 50)
        self.assertGreaterEqual(self.seed_counts["tracking_events_raw"], 150)
        self.assertGreaterEqual(self.seed_counts["invoices_raw"], 50)

    def test_mixed_date_and_currency_parsers(self) -> None:
        self.assertEqual(parse_timestamp("2026-12-20"), "2026-12-20T00:00:00Z")
        self.assertEqual(
            parse_timestamp("20/12/2026", end_of_day_if_date_only=True),
            "2026-12-20T23:59:59Z",
        )
        self.assertEqual(parse_timestamp("20-Dec-2026"), "2026-12-20T00:00:00Z")
        self.assertEqual(
            parse_timestamp("20/12/2026 14:30:05"), "2026-12-20T14:30:05Z"
        )
        with self.assertRaises(ValueError):
            parse_timestamp("2026-13-45")

        _, cur1, usd1 = parse_money_to_usd("$1,250.50", "USD")
        self.assertEqual((cur1, usd1), ("USD", Decimal("1250.50")))

        _, cur2, usd2 = parse_money_to_usd("€380,00", "EUR")
        self.assertEqual((cur2, usd2), ("EUR", Decimal("410.40")))

        _, cur3, usd3 = parse_money_to_usd("₹25,000", "INR")
        self.assertEqual((cur3, usd3), ("INR", Decimal("300.00")))

        with self.assertRaises(ValueError):
            parse_money_to_usd("100.00", "XYZ")

    def test_ingestion_is_idempotent_and_quarantines_bad_rows(self) -> None:
        first_run = run_seed_ingestion(self.raw_dir, self.db_path)
        self.assertTrue(all(r.rows_inserted > 0 for r in first_run))
        self.assertTrue(all(r.rows_quarantined > 0 for r in first_run))

        conn = get_connection(self.db_path)
        try:
            counts_1 = (
                conn.execute("SELECT COUNT(*) FROM erp_orders").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM tracking_events").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0],
            )
        finally:
            conn.close()

        # Run the exact same batch a second time: zero new rows, zero duplicate quarantine rows!
        second_run = run_seed_ingestion(self.raw_dir, self.db_path)
        for r in second_run:
            self.assertEqual(r.rows_inserted, 0, f"{r.source_system} inserted duplicates on re-run")
            self.assertEqual(r.rows_quarantined, 0, f"{r.source_system} duplicated quarantine rows")

        conn = get_connection(self.db_path)
        try:
            counts_2 = (
                conn.execute("SELECT COUNT(*) FROM erp_orders").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM tracking_events").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0],
            )
        finally:
            conn.close()

        self.assertEqual(counts_1, counts_2)

    def test_renamed_column_alias_ingestion(self) -> None:
        conn = get_connection(self.db_path)
        try:
            res = ingest_erp_records(
                conn,
                [
                    {
                        "order_ref": "ORD-7777",
                        "client": "Alias Test Co",
                        "account_tier": "Enterprise",
                        "carrier_name": "Vector Express",
                        "created_date": "2026-12-20",
                        "promised_date": "24/12/2026",
                        "order_amount": "$4,200.00",
                        "agreed_rate": "$410.00",
                        "currency": "USD",
                        "status": "Delivered",
                    }
                ],
                "renamed_feed.csv",
            )
            self.assertEqual(res.rows_inserted, 1)
            self.assertEqual(res.rows_quarantined, 0)
            self.assertIn("order_ref", res.schema_mappings)
        finally:
            conn.close()

    def test_reconciliation_exceptions_math_and_email_grounding(self) -> None:
        run_seed_ingestion(self.raw_dir, self.db_path)
        conn = get_connection(self.db_path)
        try:
            run_reconciliation(conn)
            metrics = compute_metrics(conn)

            # All 4 exception types must be present.
            present_types = {r["exception_type"] for r in metrics["by_type"]}
            self.assertEqual(
                present_types,
                {"SLA breach", "Billing overcharge", "Stalled shipment", "Orphan or conflict"},
            )

            # Sum of breakdowns must match total $ at risk exactly.
            sum_by_type = round(sum(r["dollar_impact_usd"] for r in metrics["by_type"]), 2)
            sum_by_carrier = round(sum(r["dollar_impact_usd"] for r in metrics["by_carrier"]), 2)
            self.assertAlmostEqual(sum_by_type, metrics["total_at_risk_usd"], places=2)
            self.assertAlmostEqual(sum_by_carrier, metrics["total_at_risk_usd"], places=2)
            self.assertEqual(len(metrics["top_fixes"]), 3)

            # Top 3 root causes + 2 emails must pass strict grounding verification.
            root_causes = generate_top3_root_causes(conn)
            self.assertEqual(len(root_causes), 3)

            dispute_email = generate_carrier_dispute_email(conn)
            cust_email = generate_customer_update_email(conn)
            check1 = verify_email_grounding(conn, dispute_email)
            check2 = verify_email_grounding(conn, cust_email)
            self.assertTrue(check1["passed"], f"Dispute email grounding failed: {check1['mismatches']}")
            self.assertTrue(check2["passed"], f"Customer email grounding failed: {check2['mismatches']}")

            # Verify out-of-order delivery ORD-1002 is NOT falsely flagged as a conflict.
            false_conflict = conn.execute(
                "SELECT * FROM exceptions WHERE exception_id = 'CNF-ORD-1002'"
            ).fetchone()
            self.assertIsNone(false_conflict)
        finally:
            conn.close()

    def test_quarantine_edit_and_replay(self) -> None:
        run_seed_ingestion(self.raw_dir, self.db_path)
        conn = get_connection(self.db_path)
        try:
            qrow = conn.execute(
                "SELECT * FROM quarantine WHERE record_key = 'ORD-8801'"
            ).fetchone()
            self.assertIsNotNone(qrow)
            ok, msg = replay_quarantined_record(
                conn,
                qrow["quarantine_id"],
                {
                    "order_id": "ORD-8801",
                    "customer_name": "Kestrel Electronics",
                    "customer_tier": "Standard",
                    "carrier_code": "METRO",
                    "order_date": "2026-12-18",
                    "promised_delivery_date": "2026-12-22",
                    "order_value": "$1,450.00",
                    "contracted_rate": "$210.00",
                    "currency": "USD",
                    "erp_status": "Open",
                },
            )
            self.assertTrue(ok, msg)
            inserted = conn.execute(
                "SELECT * FROM erp_orders WHERE order_id = 'ORD-8801'"
            ).fetchone()
            self.assertIsNotNone(inserted)
            updated_q = conn.execute(
                "SELECT status FROM quarantine WHERE quarantine_id = ?",
                (qrow["quarantine_id"],),
            ).fetchone()
            self.assertEqual(updated_q["status"], "replayed")
        finally:
            conn.close()

    def test_simulate_dirty_feed_handles_renamed_columns_and_dupes(self) -> None:
        run_seed_ingestion(self.raw_dir, self.db_path)
        conn = get_connection(self.db_path)
        try:
            run_reconciliation(conn)
            before_q = conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0]
            out = simulate_dirty_feed(conn)
            self.assertEqual(out["erp"].rows_inserted, 1)
            self.assertEqual(out["erp"].duplicates_skipped, 1)
            self.assertEqual(out["erp"].rows_quarantined, 1)
            self.assertIn("order_ref", out["erp"].schema_mappings)
            self.assertEqual(out["tracking"].duplicates_skipped, 1)
            self.assertEqual(out["invoices"].rows_quarantined, 1)
            after_q = conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0]
            self.assertEqual(after_q, before_q + 2)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
