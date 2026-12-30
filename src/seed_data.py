"""Deterministic messy seed dataset generator for SwiftShip Logistics.

Generates:
  - data/raw/erp_orders.csv       (66 raw rows: 60 unique valid, 2 duplicates, 4 malformed)
  - data/raw/tracking_events.json (220+ raw events: duplicates, out-of-order, orphans, conflict, malformed)
  - data/raw/invoices.csv         (67 raw rows: mixed currencies, rounding noise, overcharges, dupes, orphans, malformed)
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random

from src.config import DATA_RAW_DIR

AS_OF_DT = datetime(2026, 12, 30, 7, 0, 0, tzinfo=timezone.utc)

ENTERPRISE_CUSTOMERS = [
    "ApexMed Devices",
    "Meridian Biotech",
    "Cobalt Robotics",
    "Helios Energy",
    "Northbridge Pharma",
    "Ironclad Manufacturing",
]
STANDARD_CUSTOMERS = [
    "Harbor Retail",
    "Blueleaf Goods",
    "Kestrel Electronics",
    "Summit Hardware",
    "Oakline Apparel",
    "Riverstone Supply",
    "BrightPath Office",
    "CedarWorks Home",
]
HUBS = [
    "Mumbai Hub",
    "Delhi NCR Hub",
    "Bengaluru Sort",
    "Chennai Port",
    "Pune DC",
    "Hyderabad Cross-Dock",
    "Kolkata Gate",
    "Ahmedabad Depot",
]

CARRIER_VARIANTS = {
    "APEX": ["APEX", "Apex Freight", "APX"],
    "VECT": ["VECT", "Vector Express", "VEX"],
    "NORTH": ["NORTH", "NorthStar Cargo", "NSC"],
    "METRO": ["METRO", "MetroParcel", "MPR"],
}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_mixed_date(dt: datetime, idx: int) -> str:
    """Deliberately mix unambiguous date formats (ISO, DD/MM/YYYY, DD-Mon-YYYY)."""
    mode = idx % 3
    if mode == 0:
        return dt.strftime("%Y-%m-%d")
    if mode == 1:
        # Use day > 12 where naturally occurring; otherwise still valid DD/MM/YYYY.
        return dt.strftime("%d/%m/%Y")
    return dt.strftime("%d-%b-%Y")


def _fmt_mixed_currency(usd_val: float, idx: int) -> tuple[str, str]:
    """Return (raw_amount_string, currency_col) with realistic messy currency formats."""
    mode = idx % 7
    if mode == 0:
        return f"${usd_val:,.2f}", "USD"
    if mode == 1:
        return f"USD {usd_val:.2f}", ""
    if mode == 2:
        eur = usd_val / 1.08
        return f"€{eur:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."), "EUR"
    if mode == 3:
        gbp = usd_val / 1.26
        return f"£{gbp:.2f}", "GBP"
    if mode == 4:
        inr = round(usd_val / 0.012, 0)
        return f"₹{inr:,.0f}", "INR"
    if mode == 5:
        cad = usd_val / 0.73
        return f"CAD {cad:.2f}", ""
    return f"{usd_val:.2f}", "USD"


def generate_seed_files(out_dir: Path | None = None) -> dict[str, int]:
    """Write deterministic messy seed datasets into data/raw/."""
    target = Path(out_dir) if out_dir else DATA_RAW_DIR
    target.mkdir(parents=True, exist_ok=True)
    rng = random.Random(20261230)

    erp_rows: list[dict[str, str]] = []
    tracking_events: list[dict[str, str]] = []
    invoice_rows: list[dict[str, str]] = []

    event_seq = 1000
    inv_seq = 2000

    def next_ev_id() -> str:
        nonlocal event_seq
        event_seq += 1
        return f"EVT-{event_seq}"

    def next_inv_id() -> str:
        nonlocal inv_seq
        inv_seq += 1
        return f"INV-{inv_seq}"

    # Build 60 realistic base orders:
    #  - 1..38: clean on-time delivered (with realistic out-of-order webhooks & rounding noise)
    #  - 39..44: SLA breach (late delivery) — mix Enterprise & Standard
    #  - 45..47: SLA breach + Stalled shipment (overdue, undelivered, silent > 48h)
    #  - 48..50: Stalled shipment only (still within promised window, silent > 48h)
    #  - 51..54: Billing rate overcharge (beyond tolerance)
    #  - 55..56: Duplicate invoice (2 invoices for same order)
    #  - 57: Cancelled order billed AND shipped (status conflict + overcharge)
    #  - 58: Cancelled order cleanly cancelled (no tracking, no invoice)
    #  - 59: Post-delivery scan conflict (Delivered followed by Delayed scan strictly later)
    #  - 60: Clean Enterprise late delivery with high impact (great customer update email)
    for i in range(1, 61):
        order_id = f"ORD-{1000 + i}"

        if i in {39, 40, 41, 45, 46, 51, 52, 55, 60}:
            tier = "Enterprise"
            customer = ENTERPRISE_CUSTOMERS[i % len(ENTERPRISE_CUSTOMERS)]
            order_value = round(rng.uniform(4800.0, 9600.0), 2)
            contracted_rate = round(rng.uniform(480.0, 890.0), 2)
        elif i % 4 == 0:
            tier = "Enterprise"
            customer = ENTERPRISE_CUSTOMERS[i % len(ENTERPRISE_CUSTOMERS)]
            order_value = round(rng.uniform(3500.0, 7200.0), 2)
            contracted_rate = round(rng.uniform(380.0, 720.0), 2)
        else:
            tier = "Standard"
            customer = STANDARD_CUSTOMERS[i % len(STANDARD_CUSTOMERS)]
            order_value = round(rng.uniform(850.0, 2900.0), 2)
            contracted_rate = round(rng.uniform(140.0, 340.0), 2)

        # Bias overcharges & late deliveries slightly toward APEX and VECT for a sharp story.
        if i in {39, 40, 45, 51, 52, 55, 56}:
            carrier = "APEX"
        elif i in {41, 42, 46, 53, 60}:
            carrier = "VECT"
        elif i in {43, 47, 54}:
            carrier = "NORTH"
        else:
            carrier = ["APEX", "VECT", "NORTH", "METRO"][i % 4]

        raw_carrier = CARRIER_VARIANTS[carrier][i % len(CARRIER_VARIANTS[carrier])]

        # Base dates anchored to AS_OF_DT (Dec 30, 2026).
        order_dt = AS_OF_DT - timedelta(days=12 - (i % 6))
        promised_dt = order_dt + timedelta(days=4)

        if i in {48, 49, 50}:
            # Not yet past promised SLA, but silent > 48h in transit.
            order_dt = AS_OF_DT - timedelta(days=4)
            promised_dt = AS_OF_DT + timedelta(days=2)
        elif i in {45, 46, 47}:
            order_dt = AS_OF_DT - timedelta(days=9)
            promised_dt = AS_OF_DT - timedelta(days=3)

        erp_status = "Delivered"
        if i in {45, 46, 47, 48, 49, 50}:
            erp_status = "Shipped"
        elif i in {57, 58}:
            erp_status = "Cancelled"

        promised_eod = promised_dt.replace(hour=23, minute=59, second=59)

        order_val_str, val_curr = _fmt_mixed_currency(order_value, i)
        # Keep ERP contracted rate in clean/mixed format.
        rate_str, rate_curr = (f"${contracted_rate:,.2f}", "USD") if i % 2 == 0 else (f"USD {contracted_rate:.2f}", "USD")

        erp_rows.append(
            {
                "order_id": order_id,
                "customer_name": customer,
                "customer_tier": tier,
                "carrier_code": raw_carrier,
                "order_date": _fmt_mixed_date(order_dt, i),
                "promised_delivery_date": _fmt_mixed_date(promised_eod, i + 1),
                "order_value": order_val_str if val_curr == "USD" else f"${order_value:,.2f}",
                "contracted_rate": rate_str,
                "currency": "USD",
                "erp_status": erp_status,
            }
        )

        # --- Generate Tracking Events ---
        hub_a = HUBS[i % len(HUBS)]
        hub_b = HUBS[(i + 2) % len(HUBS)]
        hub_c = HUBS[(i + 4) % len(HUBS)]

        def make_ev(status: str, ts: datetime, loc: str) -> dict[str, str]:
            return {
                "event_id": next_ev_id(),
                "order_id": order_id,
                "carrier_code": CARRIER_VARIANTS[carrier][(i + 1) % 3],
                "status": status,
                "event_timestamp": _iso(ts) if i % 3 != 1 else ts.strftime("%d/%m/%Y %H:%M:%S"),
                "location": loc,
                "received_at": _iso(ts + timedelta(minutes=rng.randint(2, 45))),
            }

        order_events: list[dict[str, str]] = []
        if i == 58:
            # Cleanly cancelled — no tracking events.
            order_events = []
        elif i in {45, 46, 47, 48, 49, 50}:
            # Stalled in transit > 48h before AS_OF_DT.
            silent_hours = 62 if i in {45, 48} else (74 if i in {46, 49} else 56)
            last_ts = AS_OF_DT - timedelta(hours=silent_hours)
            order_events = [
                make_ev("PickedUp", last_ts - timedelta(hours=36), hub_a),
                make_ev("InTransit", last_ts - timedelta(hours=18), hub_b),
                make_ev("Delayed", last_ts, hub_b),
            ]
        elif i in {39, 40, 41, 42, 43, 44, 60}:
            # Delivered late past promised window.
            late_hours = {39: 28, 40: 42, 41: 19, 42: 14, 43: 31, 44: 9, 60: 52}[i]
            deliv_ts = promised_eod + timedelta(hours=late_hours)
            order_events = [
                make_ev("PickedUp", order_dt + timedelta(hours=6), hub_a),
                make_ev("InTransit", order_dt + timedelta(days=2), hub_b),
                make_ev("Delayed", promised_eod - timedelta(hours=2), hub_b),
                make_ev("OutForDelivery", deliv_ts - timedelta(hours=5), hub_c),
                make_ev("Delivered", deliv_ts, hub_c),
            ]
        elif i == 59:
            # Post-delivery scan conflict: Delivered THEN Delayed strictly later!
            deliv_ts = promised_eod - timedelta(hours=10)
            order_events = [
                make_ev("PickedUp", order_dt + timedelta(hours=5), hub_a),
                make_ev("InTransit", order_dt + timedelta(days=1, hours=12), hub_b),
                make_ev("OutForDelivery", deliv_ts - timedelta(hours=3), hub_c),
                make_ev("Delivered", deliv_ts, hub_c),
                make_ev("Delayed", deliv_ts + timedelta(hours=14), hub_c),
            ]
        else:
            # Clean on-time delivery.
            deliv_ts = promised_eod - timedelta(hours=rng.randint(4, 22))
            order_events = [
                make_ev("PickedUp", order_dt + timedelta(hours=5), hub_a),
                make_ev("InTransit", order_dt + timedelta(days=1, hours=10), hub_b),
                make_ev("OutForDelivery", deliv_ts - timedelta(hours=4), hub_c),
                make_ev("Delivered", deliv_ts, hub_c),
            ]

        # Inject deliberate out-of-order webhook arrival (NOT a conflict!).
        if i in {2, 5, 9, 14, 18, 22, 27, 31, 35, 39}:
            order_events = list(reversed(order_events))

        tracking_events.extend(order_events)

        # Inject duplicate webhook event (same event_id repeated verbatim).
        if i in {1, 4, 8, 12, 16, 20, 24, 29, 34, 40, 45, 51} and order_events:
            dup_copy = dict(order_events[0])
            tracking_events.append(dup_copy)

        # --- Generate Invoices ---
        if i == 58:
            continue  # Cleanly cancelled, never invoiced.

        inv_date = promised_dt + timedelta(days=1)
        if inv_date > AS_OF_DT:
            inv_date = AS_OF_DT - timedelta(hours=12)

        if i in {51, 52, 53, 54}:
            # Billing rate overcharge beyond tolerance!
            overcharge_add = {51: 1420.00, 52: 1185.00, 53: 640.00, 54: 485.00}[i]
            billed_usd = round(contracted_rate + overcharge_add, 2)
            raw_amt, curr_col = _fmt_mixed_currency(billed_usd, i)
            invoice_rows.append(
                {
                    "invoice_id": next_inv_id(),
                    "order_id": order_id,
                    "carrier_code": raw_carrier,
                    "invoice_date": _fmt_mixed_date(inv_date, i + 2),
                    "invoiced_amount": raw_amt,
                    "currency": curr_col,
                    "invoice_status": "Issued",
                    "notes": "Includes unapproved fuel/peak surcharge",
                }
            )
        elif i in {55, 56}:
            # Duplicate invoice: first invoice normal, second invoice duplicate bill!
            raw_amt1, curr1 = _fmt_mixed_currency(contracted_rate, i)
            raw_amt2, curr2 = _fmt_mixed_currency(contracted_rate, i + 3)
            invoice_rows.append(
                {
                    "invoice_id": next_inv_id(),
                    "order_id": order_id,
                    "carrier_code": raw_carrier,
                    "invoice_date": _fmt_mixed_date(inv_date - timedelta(days=1), i),
                    "invoiced_amount": raw_amt1,
                    "currency": curr1,
                    "invoice_status": "Issued",
                    "notes": "Original freight bill",
                }
            )
            invoice_rows.append(
                {
                    "invoice_id": next_inv_id(),
                    "order_id": order_id,
                    "carrier_code": raw_carrier,
                    "invoice_date": _fmt_mixed_date(inv_date, i + 1),
                    "invoiced_amount": raw_amt2,
                    "currency": curr2,
                    "invoice_status": "Issued",
                    "notes": "Re-billed EDI batch",
                }
            )
        elif i == 57:
            # Cancelled order still billed!
            raw_amt, curr_col = _fmt_mixed_currency(contracted_rate, i)
            invoice_rows.append(
                {
                    "invoice_id": next_inv_id(),
                    "order_id": order_id,
                    "carrier_code": raw_carrier,
                    "invoice_date": _fmt_mixed_date(inv_date, i),
                    "invoiced_amount": raw_amt,
                    "currency": curr_col,
                    "invoice_status": "Issued",
                    "notes": "Billed after ERP cancellation",
                }
            )
        elif i in {45, 46, 47, 48, 49, 50}:
            # Only invoice half of stalled shipments (realistic pending billing).
            if i % 2 == 0:
                raw_amt, curr_col = _fmt_mixed_currency(contracted_rate, i)
                invoice_rows.append(
                    {
                        "invoice_id": next_inv_id(),
                        "order_id": order_id,
                        "carrier_code": raw_carrier,
                        "invoice_date": _fmt_mixed_date(inv_date, i),
                        "invoiced_amount": raw_amt,
                        "currency": curr_col,
                        "invoice_status": "Issued",
                        "notes": "Advance freight bill",
                    }
                )
        else:
            # Normal invoice with occasional harmless rounding drift (<= $0.60, within tolerance!).
            drift = round(rng.uniform(-0.45, 0.55), 2) if i % 5 == 0 else 0.0
            billed_usd = round(contracted_rate + drift, 2)
            raw_amt, curr_col = _fmt_mixed_currency(billed_usd, i)
            invoice_rows.append(
                {
                    "invoice_id": next_inv_id(),
                    "order_id": order_id,
                    "carrier_code": raw_carrier,
                    "invoice_date": _fmt_mixed_date(inv_date, i),
                    "invoiced_amount": raw_amt,
                    "currency": curr_col,
                    "invoice_status": "Issued",
                    "notes": "Standard freight bill",
                }
            )

    # Inject duplicate ERP rows (exact re-exports).
    erp_rows.append(dict(erp_rows[3]))
    erp_rows.append(dict(erp_rows[11]))

    # Inject malformed ERP rows -> quarantined with exact failure reasons.
    erp_rows.extend(
        [
            {
                "order_id": "ORD-8801",
                "customer_name": "Kestrel Electronics",
                "customer_tier": "Standard",
                "carrier_code": "",  # Missing carrier code
                "order_date": "2026-12-18",
                "promised_delivery_date": "2026-12-22",
                "order_value": "$1,450.00",
                "contracted_rate": "$210.00",
                "currency": "USD",
                "erp_status": "Open",
            },
            {
                "order_id": "ORD-8802",
                "customer_name": "Helios Energy",
                "customer_tier": "Enterprise",
                "carrier_code": "APEX",
                "order_date": "2026-13-45",  # Invalid date
                "promised_delivery_date": "2026-12-26",
                "order_value": "$5,100.00",
                "contracted_rate": "$490.00",
                "currency": "USD",
                "erp_status": "Shipped",
            },
            {
                "order_id": "ORD-8803",
                "customer_name": "Blueleaf Goods",
                "customer_tier": "Standard",
                "carrier_code": "METRO",
                "order_date": "20/12/2026",
                "promised_delivery_date": "24/12/2026",
                "order_value": "TBD",  # Non-numeric amount
                "contracted_rate": "$195.00",
                "currency": "USD",
                "erp_status": "Open",
            },
            {
                "order_id": "ORD-8804",
                "customer_name": "CedarWorks Home",
                "customer_tier": "Gold",  # Invalid tier
                "carrier_code": "VECT",
                "order_date": "2026-12-19",
                "promised_delivery_date": "2026-12-23",
                "order_value": "$1,800.00",
                "contracted_rate": "$220.00",
                "currency": "USD",
                "erp_status": "Open",
            },
        ]
    )

    # Inject orphan tracking streams (order IDs do not exist in ERP).
    for orphan_oid, carrier in [("ORD-9001", "APEX"), ("ORD-9002", "NORTH")]:
        t0 = AS_OF_DT - timedelta(hours=36)
        tracking_events.append(
            {
                "event_id": next_ev_id(),
                "order_id": orphan_oid,
                "carrier_code": carrier,
                "status": "PickedUp",
                "event_timestamp": _iso(t0),
                "location": "Mumbai Hub",
                "received_at": _iso(t0 + timedelta(minutes=8)),
            }
        )
        tracking_events.append(
            {
                "event_id": next_ev_id(),
                "order_id": orphan_oid,
                "carrier_code": carrier,
                "status": "InTransit",
                "event_timestamp": _iso(t0 + timedelta(hours=14)),
                "location": "Pune DC",
                "received_at": _iso(t0 + timedelta(hours=14, minutes=12)),
            }
        )

    # Inject malformed tracking events -> quarantined.
    tracking_events.extend(
        [
            {
                "event_id": "EVT-BAD-01",
                "order_id": "ORD-1005",
                "carrier_code": "APEX",
                "status": "BeamMeUp",  # Unknown status
                "event_timestamp": "2026-12-22T10:00:00Z",
                "location": "Delhi NCR Hub",
            },
            {
                "event_id": "EVT-BAD-02",
                "order_id": "",  # Missing order_id
                "carrier_code": "VECT",
                "status": "InTransit",
                "event_timestamp": "2026-12-22T11:30:00Z",
                "location": "Chennai Port",
            },
            {
                "event_id": "EVT-BAD-03",
                "order_id": "ORD-1010",
                "carrier_code": "METRO",
                "status": "Delivered",
                "event_timestamp": "not-a-timestamp",  # Unparseable timestamp
                "location": "Kolkata Gate",
            },
        ]
    )

    # Inject orphan invoices (pointing to missing ERP order IDs).
    invoice_rows.extend(
        [
            {
                "invoice_id": next_inv_id(),
                "order_id": "ORD-9001",
                "carrier_code": "APEX",
                "invoice_date": "26/12/2026",
                "invoiced_amount": "$845.00",
                "currency": "USD",
                "invoice_status": "Issued",
                "notes": "Unmatched carrier charge (no ERP order)",
            },
            {
                "invoice_id": next_inv_id(),
                "order_id": "ORD-9003",
                "carrier_code": "VECT",
                "invoice_date": "2026-12-27",
                "invoiced_amount": "€480,00",
                "currency": "EUR",
                "invoice_status": "Issued",
                "notes": "Legacy order reference missing from ERP",
            },
        ]
    )

    # Inject malformed invoices -> quarantined.
    invoice_rows.extend(
        [
            {
                "invoice_id": "INV-BAD-01",
                "order_id": "ORD-1007",
                "carrier_code": "APEX",
                "invoice_date": "2026-12-24",
                "invoiced_amount": "500.00",
                "currency": "XYZ",  # Unsupported currency
                "invoice_status": "Issued",
                "notes": "Unknown currency code",
            },
            {
                "invoice_id": "INV-BAD-02",
                "order_id": "ORD-1012",
                "carrier_code": "NORTH",
                "invoice_date": "2026-12-24",
                "invoiced_amount": "-125.00",  # Negative non-credit invoice
                "currency": "USD",
                "invoice_status": "Issued",
                "notes": "Corrupted sign on standard invoice",
            },
            {
                "invoice_id": "INV-BAD-03",
                "order_id": "ORD-1015",
                "carrier_code": "UNKNOWN_CR",  # Unknown carrier
                "invoice_date": "2026-12-24",
                "invoiced_amount": "$290.00",
                "currency": "USD",
                "invoice_status": "Issued",
                "notes": "Unmapped carrier code",
            },
        ]
    )

    erp_path = target / "erp_orders.csv"
    with erp_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=[
                "order_id",
                "customer_name",
                "customer_tier",
                "carrier_code",
                "order_date",
                "promised_delivery_date",
                "order_value",
                "contracted_rate",
                "currency",
                "erp_status",
            ],
        )
        writer.writeheader()
        writer.writerows(erp_rows)

    tracking_path = target / "tracking_events.json"
    with tracking_path.open("w", encoding="utf-8") as fh:
        json.dump(tracking_events, fh, indent=2, ensure_ascii=False)

    inv_path = target / "invoices.csv"
    with inv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=[
                "invoice_id",
                "order_id",
                "carrier_code",
                "invoice_date",
                "invoiced_amount",
                "currency",
                "invoice_status",
                "notes",
            ],
        )
        writer.writeheader()
        writer.writerows(invoice_rows)

    return {
        "erp_orders_raw": len(erp_rows),
        "tracking_events_raw": len(tracking_events),
        "invoices_raw": len(invoice_rows),
    }


if __name__ == "__main__":
    counts = generate_seed_files()
    print("Generated seed files:", counts)
