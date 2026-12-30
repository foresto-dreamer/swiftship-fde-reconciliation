"""Idempotent ingestion pipeline with quarantine-on-error and column alias mapping."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

from src.config import (
    DATA_RAW_DIR,
    ERP_COLUMN_ALIASES,
    INVOICE_COLUMN_ALIASES,
)
from src.db import get_connection, init_db
from src.parsers import (
    parse_carrier,
    parse_erp_status,
    parse_money_to_usd,
    parse_tier,
    parse_timestamp,
    parse_tracking_status,
)


@dataclass
class IngestionResult:
    source_system: str
    source_file: str
    rows_seen: int = 0
    rows_inserted: int = 0
    duplicates_skipped: int = 0
    rows_quarantined: int = 0
    schema_mappings: dict[str, str] | None = None


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _quarantine_hash(source_system: str, raw_payload: dict[str, Any]) -> str:
    canonical = json.dumps(raw_payload, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(f"{source_system}|{canonical}".encode("utf-8")).hexdigest()
    return digest


def _record_quarantine(
    conn: sqlite3.Connection,
    source_system: str,
    source_file: str,
    record_key: str | None,
    raw_payload: dict[str, Any],
    failure_reason: str,
) -> bool:
    """Insert malformed record into quarantine idempotently. Returns True if newly added."""
    dedupe_hash = _quarantine_hash(source_system, raw_payload)
    payload_str = json.dumps(raw_payload, ensure_ascii=False)
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO quarantine
            (dedupe_hash, source_system, source_file, record_key, raw_payload, failure_reason, status, ingested_at)
        VALUES (?, ?, ?, ?, ?, ?, 'open', ?)
        """,
        (dedupe_hash, source_system, source_file, record_key, payload_str, failure_reason, _utc_now()),
    )
    return cur.rowcount > 0


def _log_run(conn: sqlite3.Connection, result: IngestionResult) -> None:
    mappings_json = json.dumps(result.schema_mappings or {}, ensure_ascii=False)
    conn.execute(
        """
        INSERT INTO ingestion_runs
            (source_system, source_file, rows_seen, rows_inserted, duplicates_skipped, rows_quarantined, schema_mappings, ran_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            result.source_system,
            result.source_file,
            result.rows_seen,
            result.rows_inserted,
            result.duplicates_skipped,
            result.rows_quarantined,
            mappings_json,
            _utc_now(),
        ),
    )


def _normalize_row_keys(
    row: dict[str, Any], alias_map: dict[str, str]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Map renamed incoming columns to canonical names using alias_map."""
    normalized: dict[str, Any] = {}
    mappings_used: dict[str, str] = {}
    for raw_key, value in row.items():
        if raw_key is None:
            continue
        clean_key = str(raw_key).strip().lower()
        canonical = alias_map.get(clean_key, clean_key)
        normalized[canonical] = value
        if canonical != raw_key:
            mappings_used[str(raw_key)] = canonical
    return normalized, mappings_used


def _read_tabular_file(file_path: Path) -> list[dict[str, Any]]:
    suffix = file_path.suffix.lower()
    if suffix == ".csv":
        with file_path.open("r", encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))
    if suffix == ".json":
        with file_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, list):
            raise ValueError(f"Expected JSON array in {file_path.name}")
        return data
    raise ValueError(f"Unsupported file type: {file_path.name}")


def validate_erp_row(raw_row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Validate and normalize a single ERP order row."""
    row, mappings = _normalize_row_keys(raw_row, ERP_COLUMN_ALIASES)

    order_id = str(row.get("order_id") or "").strip()
    if not order_id:
        raise ValueError("Missing required field: order_id")

    customer_name = str(row.get("customer_name") or "").strip()
    if not customer_name:
        raise ValueError("Missing required field: customer_name")

    tier = parse_tier(row.get("customer_tier"))
    carrier = parse_carrier(row.get("carrier_code"))
    order_date = parse_timestamp(row.get("order_date"), end_of_day_if_date_only=False)
    promised_ts = parse_timestamp(
        row.get("promised_delivery_date"), end_of_day_if_date_only=True
    )
    _, val_currency, val_usd = parse_money_to_usd(
        row.get("order_value"), row.get("currency")
    )
    _, rate_currency, rate_usd = parse_money_to_usd(
        row.get("contracted_rate"), row.get("currency")
    )
    erp_status = parse_erp_status(row.get("erp_status"))

    clean = {
        "order_id": order_id,
        "customer_name": customer_name,
        "customer_tier": tier,
        "carrier_code": carrier,
        "order_date": order_date,
        "promised_delivery_ts": promised_ts,
        "order_value_raw": str(row.get("order_value")).strip(),
        "order_value_currency": val_currency,
        "order_value_usd": float(val_usd),
        "contracted_rate_raw": str(row.get("contracted_rate")).strip(),
        "contracted_rate_currency": rate_currency,
        "contracted_rate_usd": float(rate_usd),
        "erp_status": erp_status,
    }
    return clean, mappings


def validate_tracking_row(raw_row: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a single carrier tracking webhook event."""
    if not isinstance(raw_row, dict):
        raise ValueError("Tracking event is not a JSON object")

    event_id = str(raw_row.get("event_id") or "").strip()
    if not event_id:
        raise ValueError("Missing required field: event_id")

    order_id = str(raw_row.get("order_id") or "").strip()
    if not order_id:
        raise ValueError("Missing required field: order_id")

    carrier = parse_carrier(raw_row.get("carrier_code") or raw_row.get("carrier"))
    status = parse_tracking_status(raw_row.get("status"))
    event_ts = parse_timestamp(raw_row.get("event_timestamp") or raw_row.get("event_ts"))
    raw_received_ts = None
    if raw_row.get("received_at"):
        try:
            raw_received_ts = parse_timestamp(raw_row.get("received_at"))
        except ValueError:
            raw_received_ts = str(raw_row.get("received_at"))

    return {
        "event_id": event_id,
        "order_id": order_id,
        "carrier_code": carrier,
        "status": status,
        "event_ts": event_ts,
        "location": str(raw_row.get("location") or "").strip() or None,
        "raw_received_ts": raw_received_ts,
    }


def validate_invoice_row(raw_row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Validate and normalize a single billing invoice row."""
    row, mappings = _normalize_row_keys(raw_row, INVOICE_COLUMN_ALIASES)

    invoice_id = str(row.get("invoice_id") or "").strip()
    if not invoice_id:
        raise ValueError("Missing required field: invoice_id")

    order_id = str(row.get("order_id") or "").strip()
    if not order_id:
        raise ValueError("Missing required field: order_id")

    carrier = parse_carrier(row.get("carrier_code"))
    invoice_date = parse_timestamp(row.get("invoice_date"), end_of_day_if_date_only=False)
    invoice_status = str(row.get("invoice_status") or "Issued").strip().title()
    if invoice_status == "Creditnote":
        invoice_status = "CreditNote"
    allow_neg = invoice_status in {"CreditNote", "Refund"}
    _, inv_currency, inv_usd = parse_money_to_usd(
        row.get("invoiced_amount"), row.get("currency"), allow_negative=allow_neg
    )

    clean = {
        "invoice_id": invoice_id,
        "order_id": order_id,
        "carrier_code": carrier,
        "invoice_date": invoice_date,
        "invoiced_raw": str(row.get("invoiced_amount")).strip(),
        "invoiced_currency": inv_currency,
        "invoiced_usd": float(inv_usd),
        "invoice_status": invoice_status,
        "notes": str(row.get("notes") or "").strip() or None,
    }
    return clean, mappings


def ingest_erp_records(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    source_file: str,
) -> IngestionResult:
    result = IngestionResult("erp_orders", source_file, schema_mappings={})
    now = _utc_now()
    for raw_row in rows:
        result.rows_seen += 1
        try:
            clean, mappings = validate_erp_row(raw_row)
            if mappings:
                result.schema_mappings.update(mappings)
        except Exception as exc:
            key = str(raw_row.get("order_id") or raw_row.get("order_ref") or "").strip() or None
            if _record_quarantine(conn, "erp_orders", source_file, key, raw_row, str(exc)):
                result.rows_quarantined += 1
            else:
                result.duplicates_skipped += 1
            continue

        cur = conn.execute(
            """
            INSERT OR IGNORE INTO erp_orders (
                order_id, customer_name, customer_tier, carrier_code,
                order_date, promised_delivery_ts,
                order_value_raw, order_value_currency, order_value_usd,
                contracted_rate_raw, contracted_rate_currency, contracted_rate_usd,
                erp_status, source_file, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean["order_id"],
                clean["customer_name"],
                clean["customer_tier"],
                clean["carrier_code"],
                clean["order_date"],
                clean["promised_delivery_ts"],
                clean["order_value_raw"],
                clean["order_value_currency"],
                clean["order_value_usd"],
                clean["contracted_rate_raw"],
                clean["contracted_rate_currency"],
                clean["contracted_rate_usd"],
                clean["erp_status"],
                source_file,
                now,
            ),
        )
        if cur.rowcount > 0:
            result.rows_inserted += 1
        else:
            result.duplicates_skipped += 1

    _log_run(conn, result)
    conn.commit()
    return result


def ingest_tracking_records(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    source_file: str,
) -> IngestionResult:
    result = IngestionResult("tracking_events", source_file, schema_mappings={})
    now = _utc_now()
    for raw_row in rows:
        result.rows_seen += 1
        try:
            clean = validate_tracking_row(raw_row)
        except Exception as exc:
            key = str(raw_row.get("event_id") or raw_row.get("order_id") or "").strip() or None
            if _record_quarantine(
                conn,
                "tracking_events",
                source_file,
                key,
                raw_row if isinstance(raw_row, dict) else {"raw": str(raw_row)},
                str(exc),
            ):
                result.rows_quarantined += 1
            else:
                result.duplicates_skipped += 1
            continue

        cur = conn.execute(
            """
            INSERT OR IGNORE INTO tracking_events (
                event_id, order_id, carrier_code, status,
                event_ts, location, raw_received_ts, source_file, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean["event_id"],
                clean["order_id"],
                clean["carrier_code"],
                clean["status"],
                clean["event_ts"],
                clean["location"],
                clean["raw_received_ts"],
                source_file,
                now,
            ),
        )
        if cur.rowcount > 0:
            result.rows_inserted += 1
        else:
            result.duplicates_skipped += 1

    _log_run(conn, result)
    conn.commit()
    return result


def ingest_invoice_records(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    source_file: str,
) -> IngestionResult:
    result = IngestionResult("invoices", source_file, schema_mappings={})
    now = _utc_now()
    for raw_row in rows:
        result.rows_seen += 1
        try:
            clean, mappings = validate_invoice_row(raw_row)
            if mappings:
                result.schema_mappings.update(mappings)
        except Exception as exc:
            key = str(raw_row.get("invoice_id") or raw_row.get("order_id") or "").strip() or None
            if _record_quarantine(conn, "invoices", source_file, key, raw_row, str(exc)):
                result.rows_quarantined += 1
            else:
                result.duplicates_skipped += 1
            continue

        cur = conn.execute(
            """
            INSERT OR IGNORE INTO invoices (
                invoice_id, order_id, carrier_code, invoice_date,
                invoiced_raw, invoiced_currency, invoiced_usd,
                invoice_status, notes, source_file, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean["invoice_id"],
                clean["order_id"],
                clean["carrier_code"],
                clean["invoice_date"],
                clean["invoiced_raw"],
                clean["invoiced_currency"],
                clean["invoiced_usd"],
                clean["invoice_status"],
                clean["notes"],
                source_file,
                now,
            ),
        )
        if cur.rowcount > 0:
            result.rows_inserted += 1
        else:
            result.duplicates_skipped += 1

    _log_run(conn, result)
    conn.commit()
    return result


def replay_quarantined_record(
    conn: sqlite3.Connection,
    quarantine_id: int,
    edited_payload: dict[str, Any],
    note: str = "Edited and replayed via dashboard",
) -> tuple[bool, str]:
    """Validate an edited quarantine record and replay it into the target table."""
    qrow = conn.execute(
        "SELECT * FROM quarantine WHERE quarantine_id = ?", (quarantine_id,)
    ).fetchone()
    if qrow is None:
        return False, f"Quarantine record #{quarantine_id} not found."

    source_system = qrow["source_system"]
    source_file = f"replay:{qrow['source_file']}#q{quarantine_id}"
    now = _utc_now()

    try:
        if source_system == "erp_orders":
            clean, _ = validate_erp_row(edited_payload)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO erp_orders (
                    order_id, customer_name, customer_tier, carrier_code,
                    order_date, promised_delivery_ts,
                    order_value_raw, order_value_currency, order_value_usd,
                    contracted_rate_raw, contracted_rate_currency, contracted_rate_usd,
                    erp_status, source_file, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean["order_id"],
                    clean["customer_name"],
                    clean["customer_tier"],
                    clean["carrier_code"],
                    clean["order_date"],
                    clean["promised_delivery_ts"],
                    clean["order_value_raw"],
                    clean["order_value_currency"],
                    clean["order_value_usd"],
                    clean["contracted_rate_raw"],
                    clean["contracted_rate_currency"],
                    clean["contracted_rate_usd"],
                    clean["erp_status"],
                    source_file,
                    now,
                ),
            )
            key = clean["order_id"]
        elif source_system == "tracking_events":
            clean = validate_tracking_row(edited_payload)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO tracking_events (
                    event_id, order_id, carrier_code, status,
                    event_ts, location, raw_received_ts, source_file, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean["event_id"],
                    clean["order_id"],
                    clean["carrier_code"],
                    clean["status"],
                    clean["event_ts"],
                    clean["location"],
                    clean["raw_received_ts"],
                    source_file,
                    now,
                ),
            )
            key = clean["event_id"]
        elif source_system == "invoices":
            clean, _ = validate_invoice_row(edited_payload)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO invoices (
                    invoice_id, order_id, carrier_code, invoice_date,
                    invoiced_raw, invoiced_currency, invoiced_usd,
                    invoice_status, notes, source_file, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean["invoice_id"],
                    clean["order_id"],
                    clean["carrier_code"],
                    clean["invoice_date"],
                    clean["invoiced_raw"],
                    clean["invoiced_currency"],
                    clean["invoiced_usd"],
                    clean["invoice_status"],
                    clean["notes"],
                    source_file,
                    now,
                ),
            )
            key = clean["invoice_id"]
        else:
            return False, f"Unknown source system: {source_system}"
    except Exception as exc:
        return False, f"Validation failed: {exc}"

    status_msg = (
        f"Replayed {key} into {source_system}."
        if cur.rowcount > 0
        else f"Record {key} already existed in {source_system} (duplicate skipped)."
    )
    conn.execute(
        """
        UPDATE quarantine
        SET status = 'replayed',
            resolution_note = ?,
            raw_payload = ?,
            updated_at = ?
        WHERE quarantine_id = ?
        """,
        (f"{note} — {status_msg}", json.dumps(edited_payload, ensure_ascii=False), now, quarantine_id),
    )
    conn.commit()
    return True, status_msg


def run_seed_ingestion(
    raw_dir: Path | None = None,
    db_path: Path | None = None,
) -> list[IngestionResult]:
    """Load all three seed files into SQLite idempotently."""
    src_dir = Path(raw_dir) if raw_dir else DATA_RAW_DIR
    path = init_db(db_path)
    conn = get_connection(path)
    results: list[IngestionResult] = []
    try:
        erp_file = src_dir / "erp_orders.csv"
        tracking_file = src_dir / "tracking_events.json"
        invoice_file = src_dir / "invoices.csv"

        if erp_file.exists():
            results.append(
                ingest_erp_records(conn, _read_tabular_file(erp_file), erp_file.name)
            )
        if tracking_file.exists():
            results.append(
                ingest_tracking_records(
                    conn, _read_tabular_file(tracking_file), tracking_file.name
                )
            )
        if invoice_file.exists():
            results.append(
                ingest_invoice_records(
                    conn, _read_tabular_file(invoice_file), invoice_file.name
                )
            )
    finally:
        conn.close()
    return results
