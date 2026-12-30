"""SQLite database schema and connection helpers."""

import sqlite3
from pathlib import Path

from src.config import DB_PATH

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ingestion_runs (
    run_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_system       TEXT NOT NULL,
    source_file         TEXT NOT NULL,
    rows_seen           INTEGER NOT NULL,
    rows_inserted       INTEGER NOT NULL,
    duplicates_skipped  INTEGER NOT NULL,
    rows_quarantined    INTEGER NOT NULL,
    schema_mappings     TEXT,
    ran_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS erp_orders (
    order_id                TEXT PRIMARY KEY,
    customer_name           TEXT NOT NULL,
    customer_tier           TEXT NOT NULL CHECK (customer_tier IN ('Enterprise', 'Standard')),
    carrier_code            TEXT NOT NULL,
    order_date              TEXT NOT NULL,
    promised_delivery_ts    TEXT NOT NULL,
    order_value_raw         TEXT NOT NULL,
    order_value_currency    TEXT NOT NULL,
    order_value_usd         REAL NOT NULL,
    contracted_rate_raw     TEXT NOT NULL,
    contracted_rate_currency TEXT NOT NULL,
    contracted_rate_usd     REAL NOT NULL,
    erp_status              TEXT NOT NULL CHECK (erp_status IN ('Open', 'Shipped', 'Delivered', 'Cancelled')),
    source_file             TEXT NOT NULL,
    ingested_at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tracking_events (
    event_id            TEXT PRIMARY KEY,
    order_id            TEXT NOT NULL,
    carrier_code        TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('PickedUp', 'InTransit', 'Delayed', 'OutForDelivery', 'Delivered')),
    event_ts            TEXT NOT NULL,
    location            TEXT,
    raw_received_ts     TEXT,
    source_file         TEXT NOT NULL,
    ingested_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tracking_order_ts
    ON tracking_events (order_id, event_ts);

CREATE TABLE IF NOT EXISTS invoices (
    invoice_id          TEXT PRIMARY KEY,
    order_id            TEXT NOT NULL,
    carrier_code        TEXT NOT NULL,
    invoice_date        TEXT NOT NULL,
    invoiced_raw        TEXT NOT NULL,
    invoiced_currency   TEXT NOT NULL,
    invoiced_usd        REAL NOT NULL,
    invoice_status      TEXT NOT NULL,
    notes               TEXT,
    source_file         TEXT NOT NULL,
    ingested_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_invoices_order
    ON invoices (order_id);

CREATE TABLE IF NOT EXISTS quarantine (
    quarantine_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_hash         TEXT NOT NULL UNIQUE,
    source_system       TEXT NOT NULL,
    source_file         TEXT NOT NULL,
    record_key          TEXT,
    raw_payload         TEXT NOT NULL,
    failure_reason      TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'replayed', 'dismissed')),
    resolution_note     TEXT,
    ingested_at         TEXT NOT NULL,
    updated_at          TEXT
);

CREATE TABLE IF NOT EXISTS exceptions (
    exception_id        TEXT PRIMARY KEY,
    order_id            TEXT,
    invoice_id          TEXT,
    exception_type      TEXT NOT NULL,
    subtype             TEXT NOT NULL,
    severity            TEXT NOT NULL CHECK (severity IN ('Critical', 'High', 'Medium', 'Low')),
    carrier_code        TEXT NOT NULL,
    customer_name       TEXT,
    customer_tier       TEXT NOT NULL,
    dollar_impact_usd   REAL NOT NULL,
    expected_amount_usd REAL,
    actual_amount_usd   REAL,
    promised_ts         TEXT,
    actual_ts           TEXT,
    hours_delta         REAL,
    summary             TEXT NOT NULL,
    recommended_fix     TEXT NOT NULL,
    as_of_utc           TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    audit_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    exception_id        TEXT NOT NULL,
    action              TEXT NOT NULL,
    actor               TEXT NOT NULL,
    note                TEXT,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exception_workflow (
    exception_id        TEXT PRIMARY KEY,
    workflow_status     TEXT NOT NULL,
    updated_by          TEXT NOT NULL,
    note                TEXT,
    updated_at          TEXT NOT NULL
);
"""


def get_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open a SQLite connection with foreign keys and Row dict-like access."""
    path = Path(db_path) if db_path else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db(db_path: Path | str | None = None) -> Path:
    """Create all tables and indexes if they do not exist."""
    path = Path(db_path) if db_path else DB_PATH
    conn = get_connection(path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()
    return path
