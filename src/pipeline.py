"""High-level orchestration helpers for CLI and Streamlit dashboard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.config import DATA_RAW_DIR, DB_PATH
from src.db import get_connection, init_db
from src.ingest import IngestionResult, run_seed_ingestion
from src.reconcile import compute_metrics, run_reconciliation
from src.seed_data import generate_seed_files


def ensure_seed_files(raw_dir: Path | None = None) -> None:
    src_dir = Path(raw_dir) if raw_dir else DATA_RAW_DIR
    required = [
        src_dir / "erp_orders.csv",
        src_dir / "tracking_events.json",
        src_dir / "invoices.csv",
    ]
    if not all(p.exists() for p in required):
        generate_seed_files(src_dir)


def run_full_pipeline(
    raw_dir: Path | None = None,
    db_path: Path | None = None,
) -> tuple[list[IngestionResult], int, dict[str, Any]]:
    """Ensure seed files exist, ingest idempotently, reconcile, and return summary metrics."""
    src_dir = Path(raw_dir) if raw_dir else DATA_RAW_DIR
    target_db = Path(db_path) if db_path else DB_PATH
    ensure_seed_files(src_dir)
    results = run_seed_ingestion(src_dir, target_db)
    conn = get_connection(target_db)
    try:
        exc_count = run_reconciliation(conn)
        metrics = compute_metrics(conn)
    finally:
        conn.close()
    return results, exc_count, metrics


def ensure_db_initialized(db_path: Path | None = None) -> Path:
    """Auto-build and populate the database on first launch (e.g., Streamlit Cloud)."""
    target_db = Path(db_path) if db_path else DB_PATH
    init_db(target_db)
    conn = get_connection(target_db)
    try:
        order_count = int(conn.execute("SELECT COUNT(*) FROM erp_orders").fetchone()[0])
    finally:
        conn.close()
    if order_count == 0:
        run_full_pipeline(DATA_RAW_DIR, target_db)
    return target_db


if __name__ == "__main__":
    results, exc_count, metrics = run_full_pipeline()
    print("=== Ingestion Summary ===")
    for r in results:
        print(
            f"  {r.source_system}: seen={r.rows_seen}, inserted={r.rows_inserted}, "
            f"dupes_skipped={r.duplicates_skipped}, quarantined={r.rows_quarantined}"
        )
    print(f"\n=== Reconciliation ({metrics['as_of_utc']}) ===")
    print(f"  Exceptions raised : {exc_count}")
    print(f"  Total $ at risk   : ${metrics['total_at_risk_usd']:,.2f}")
    print(f"  SLA breach rate   : {metrics['sla_breach_rate_pct']}% ({metrics['sla_breach_count']}/{metrics['eligible_orders']})")
    print(f"  Overcharges found : ${metrics['overcharges_usd']:,.2f} ({metrics['overcharges_count']} cases)")
    print(f"  Quarantined (open): {metrics['quarantined_open']}")
    print("\n=== By Exception Type ===")
    for row in metrics["by_type"]:
        print(f"  {row['exception_type']:<20} count={row['count']:<3} ${row['dollar_impact_usd']:>10,.2f}")
    print("\n=== By Carrier ===")
    for row in metrics["by_carrier"]:
        print(f"  {row['carrier_name']:<20} count={row['count']:<3} ${row['dollar_impact_usd']:>10,.2f}")
    print("\n=== Top 3 Fixes ===")
    for fix in metrics["top_fixes"]:
        print(f"  #{fix['rank']} {fix['title']} ({fix['count']} cases): ${fix['dollar_impact_usd']:,.2f} ({fix['share_pct']}%)")
