"""Live dirty-feed simulator (Stretch feature): renamed ERP columns, duplicates, bad rows."""

from __future__ import annotations

from datetime import datetime, timezone
import sqlite3
from typing import Any

from src.ingest import (
    ingest_erp_records,
    ingest_invoice_records,
    ingest_tracking_records,
)
from src.reconcile import run_reconciliation


def simulate_dirty_feed(conn: sqlite3.Connection) -> dict[str, Any]:
    """Push a live batch of messy records including an ERP export with renamed columns."""
    stamp = datetime.now(timezone.utc).strftime("%H%M%S")
    batch_tag = f"sim_dirty_{stamp}"

    # 1. ERP export with RENAMED columns (order_ref, client, account_tier, carrier_name, promised_date, agreed_rate).
    erp_batch = [
        {
            "order_ref": f"ORD-7{stamp[-3:]}1",
            "client": "Polaris MedTech",
            "account_tier": "Enterprise",
            "carrier_name": "Vector Express",
            "created_date": "19/12/2026",
            "promised_date": "23/12/2026",
            "order_amount": "$6,200.00",
            "agreed_rate": "$540.00",
            "currency": "USD",
            "status": "Delivered",
        },
        # Duplicate of an existing seed order (must be skipped safely).
        {
            "order_ref": "ORD-1001",
            "client": "Duplicate Re-Export",
            "account_tier": "Standard",
            "carrier_name": "APEX",
            "created_date": "2026-12-20",
            "promised_date": "2026-12-24",
            "order_amount": "$1,000.00",
            "agreed_rate": "$200.00",
            "currency": "USD",
            "status": "Delivered",
        },
        # Malformed row (bad date -> must be quarantined).
        {
            "order_ref": f"ORD-7{stamp[-3:]}9",
            "client": "Broken Export LLC",
            "account_tier": "Standard",
            "carrier_name": "METRO",
            "created_date": "32/13/2026",
            "promised_date": "2026-12-29",
            "order_amount": "$1,850.00",
            "agreed_rate": "$210.00",
            "currency": "USD",
            "status": "Open",
        },
    ]

    # 2. Tracking webhook with out-of-order late delivery + duplicate event_id.
    oid = f"ORD-7{stamp[-3:]}1"
    tracking_batch = [
        {
            "event_id": f"EVT-SIM-{stamp}-B",
            "order_id": oid,
            "carrier_code": "VEX",
            "status": "Delivered",
            "event_timestamp": "2026-12-25T16:00:00Z",
            "location": "Bengaluru Sort",
        },
        {
            "event_id": f"EVT-SIM-{stamp}-A",
            "order_id": oid,
            "carrier_code": "VEX",
            "status": "PickedUp",
            "event_timestamp": "2026-12-20T09:00:00Z",
            "location": "Mumbai Hub",
        },
        # Exact duplicate repeat of EVT-1001 (must be skipped safely).
        {
            "event_id": "EVT-1001",
            "order_id": "ORD-1001",
            "carrier_code": "APEX",
            "status": "PickedUp",
            "event_timestamp": "2026-12-22T07:00:00Z",
            "location": "Delhi NCR Hub",
        },
    ]

    # 3. Invoice batch with mixed currency overcharge + malformed currency row.
    invoice_batch = [
        {
            "invoice_id": f"INV-SIM-{stamp}-1",
            "order_id": oid,
            "carrier_code": "Vector Express",
            "invoice_date": "26/12/2026",
            "invoiced_amount": "€820,00",  # ~$885.60 vs $540.00 contracted -> overcharge!
            "currency": "EUR",
            "invoice_status": "Issued",
            "notes": "Simulated dirty-feed overcharge (EUR)",
        },
        {
            "invoice_id": f"INV-SIM-{stamp}-BAD",
            "order_id": oid,
            "carrier_code": "VECT",
            "invoice_date": "2026-12-26",
            "invoiced_amount": "450.00",
            "currency": "ZZZ",  # Unsupported currency -> quarantined!
            "invoice_status": "Issued",
            "notes": "Simulated corrupted currency",
        },
    ]

    erp_res = ingest_erp_records(conn, erp_batch, f"{batch_tag}_erp.csv")
    trk_res = ingest_tracking_records(conn, tracking_batch, f"{batch_tag}_tracking.json")
    inv_res = ingest_invoice_records(conn, invoice_batch, f"{batch_tag}_invoices.csv")
    exc_count = run_reconciliation(conn)

    return {
        "batch_tag": batch_tag,
        "erp": erp_res,
        "tracking": trk_res,
        "invoices": inv_res,
        "total_exceptions": exc_count,
    }
