# SwiftShip Logistics — Reconciliation & Revenue Recovery Pipeline

An idempotent, deterministic data reconciliation pipeline and public 1-screen Streamlit dashboard built for the AntBox Forward Deployed Engineer take-home assignment.

**Live Dashboard:** [https://swiftship-fde-reconciliation.streamlit.app/](https://swiftship-fde-reconciliation.streamlit.app/) *(no login, no API key required)*  
**Walkthrough Video:** [Watch 2–3 min Customer Walkthrough (Google Drive)](https://drive.google.com/file/d/1ININD2khCleuVi6YKJNyOqTgBeBsXpoC/view?usp=sharing)  
**VP of Operations Handover Pack:** [`CUSTOMER_HANDOVER.md`](./CUSTOMER_HANDOVER.md)

## What This Solves

SwiftShip Logistics loses roughly **$18,000/month** because three systems do not agree:
1. **ERP orders** (`data/raw/erp_orders.csv`) — promised delivery windows, tiers, values, and contracted rates
2. **Carrier tracking webhooks** (`data/raw/tracking_events.json`) — delivery scans arriving out of order, repeated, or pointing to unknown orders
3. **Billing & invoice ledger** (`data/raw/invoices.csv`) — mixed currencies, rounding drift, duplicate invoices, and bills for cancelled orders

This app ingests messy exports safely into SQLite, quarantines bad rows with exact reasons (never dropping them), calculates **every dollar figure strictly in Python/SQL (`Decimal`)**, generates grounded root causes and 2 ready-to-send emails, and surfaces everything in a public, zero-login dashboard.

## Exact Snapshot Results (`2026-12-30T07:00:00Z`)

| Metric | Value |
| :--- | ---: |
| Total `$` at risk | **$17,519.60** (29 exceptions) |
| SLA breach rate | **17.2%** (10 / 58 non-cancelled orders) |
| Billing overcharges found | **$5,311.04** (7 cases) |
| Quarantined records (open) | **10** (0 dropped) |

### Breakdown by Exception Type
| Exception Type | Count | `$` at Risk |
| :--- | ---: | ---: |
| SLA breach | 10 | $8,584.56 |
| Billing overcharge | 7 | $5,311.04 |
| Orphan or conflict | 6 | $2,103.87 |
| Stalled shipment | 6 | $1,520.13 |

### Breakdown by Carrier
| Carrier | Count | `$` at Risk |
| :--- | ---: | ---: |
| Apex Freight (`APEX`) | 12 | $9,939.57 |
| Vector Express (`VECT`) | 10 | $6,360.41 |
| NorthStar Cargo (`NORTH`) | 6 | $1,039.62 |
| MetroParcel (`METRO`) | 1 | $180.00 |

### Top 3 Fixes Ranked by Exact Recoverable Dollars
1. **Apex Freight — SLA breach** (4 cases): **$4,358.53** (24.9% of total risk)
2. **Vector Express — SLA breach** (4 cases): **$4,025.13** (23.0% of total risk)
3. **Apex Freight — Billing overcharge** (4 cases): **$3,865.57** (22.1% of total risk)

## Deterministic Rules (`src/config.py` & `src/reconcile.py`)

- **Fixed FX rates to USD:** `USD=1.00`, `EUR=1.08`, `GBP=1.26`, `INR=0.012`, `CAD=0.73`
- **SLA breach:** Delivered after promised window, or past window and undelivered (non-cancelled).
  - Enterprise penalty: `max($150.00, 15% × order_value_usd)` (capped at order value)
  - Standard penalty: `max($40.00, 5% × order_value_usd)` (capped at order value)
- **Billing overcharge:** Rounding tolerance = `max($1.00, 1.0% × contracted_rate_usd)`.
  - Rate overcharge beyond tolerance: `invoiced_usd - contracted_rate_usd`
  - Duplicate invoice (2nd+ bill for same `order_id`): full `invoiced_usd`
  - Cancelled order billed: full `invoiced_usd`
- **Stalled shipment:** Non-cancelled, undelivered, > **48 hours** since last tracking scan.
  - Recovery reserve: Enterprise `min($600, $250 + 2% × order_value)`; Standard `min($250, $95 + 1% × order_value)`
- **Orphan or conflict:**
  - Orphan tracking (`order_id` missing in ERP): `$120.00`
  - Orphan invoice (`order_id` missing in ERP): full `invoiced_usd`
  - Cancelled order shipped: `max($150.00, contracted_rate_usd)`
  - Post-delivery scan conflict (non-`Delivered` scan strictly *after* `Delivered` timestamp): `$180.00`

> **Out-of-order tracking events** are sorted chronologically by `event_ts` before evaluating status rules, so webhooks arriving out of order do **not** trigger false conflicts.

## Quickstart (Local)

```bash
pip install -r requirements.txt
python -m src.pipeline
python -m unittest tests/test_pipeline.py -v
streamlit run app.py
```

## Project Structure

- `app.py` — 1-screen Streamlit dashboard (auto-initializes SQLite on fresh deploy)
- `src/config.py` — Rules, FX table, tolerances, column alias map, fixed `AS_OF_UTC`
- `src/db.py` — SQLite schema (`erp_orders`, `tracking_events`, `invoices`, `quarantine`, `exceptions`, `ingestion_runs`, `audit_log`, `exception_workflow`)
- `src/parsers.py` — Strict date, currency, carrier, tier, and status parsers
- `src/ingest.py` — Idempotent loader (`INSERT OR IGNORE` + SHA-256 quarantine dedupe) + edit-and-replay
- `src/reconcile.py` — Fixed-rule reconciliation engine using `Decimal` math
- `src/comms.py` — Top 3 root causes, 2 templated emails, and automated DB grounding checker
- `src/dirty_feed.py` — Live "Simulate dirty feed" demo (renamed ERP columns, duplicates, bad rows)
- `src/seed_data.py` — Deterministic messy seed generator (66 ERP rows, 257 webhooks, 63 invoices)
- `tests/test_pipeline.py` — Unit tests covering idempotency, quarantine, math, aliases, grounding, and replay
- `CUSTOMER_HANDOVER.md` — VP of Operations handover pack

## Stretch Items Included

- **Edit & Replay** a quarantined record directly in the UI (`Quarantine & Replay` tab)
- **Simulate dirty feed** button including an ERP batch with renamed columns (`Pipeline & Audit Log` tab)
- **Approve Dispute / Mark Resolved / Escalate** workflow actions persisted to SQLite `audit_log`
- **Customer walkthrough video** linked above and in the submission form

## Email Grounding Check

Both ready-to-send emails are generated purely from SQLite templates (no LLM estimates) and verified automatically by `verify_email_grounding()` in `src/comms.py`, which parses every `ORD-`, `INV-`, and `$` value from the email body and confirms it matches the database (`0` mismatches).
