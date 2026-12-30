"""Template-driven root causes, customer/carrier emails, and DB grounding checks."""

from __future__ import annotations

from decimal import Decimal
import re
import sqlite3
from typing import Any

from src.config import (
    CARRIER_NAMES,
    EXC_BILLING_OVERCHARGE,
    EXC_ORPHAN_CONFLICT,
    EXC_SLA_BREACH,
    EXC_STALLED,
)
from src.parsers import money


def _fmt_usd(val: float | Decimal | None) -> str:
    if val is None:
        return "N/A"
    return f"${money(val):,.2f}"


def _carrier_label(code: str) -> str:
    return CARRIER_NAMES.get(code, code)


def generate_top3_root_causes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Build plain-English root-cause narratives for the top 3 highest-dollar exceptions."""
    rows = conn.execute(
        """
        SELECT * FROM exceptions
        ORDER BY dollar_impact_usd DESC, exception_id ASC
        LIMIT 3
        """
    ).fetchall()

    results: list[dict[str, Any]] = []
    for idx, r in enumerate(rows, start=1):
        exc = dict(r)
        order = (
            conn.execute(
                "SELECT * FROM erp_orders WHERE order_id = ?", (exc["order_id"],)
            ).fetchone()
            if exc["order_id"]
            else None
        )
        inv = (
            conn.execute(
                "SELECT * FROM invoices WHERE invoice_id = ?", (exc["invoice_id"],)
            ).fetchone()
            if exc["invoice_id"]
            else None
        )
        events = (
            conn.execute(
                "SELECT * FROM tracking_events WHERE order_id = ? ORDER BY event_ts ASC",
                (exc["order_id"],),
            ).fetchall()
            if exc["order_id"]
            else []
        )

        carrier_name = _carrier_label(exc["carrier_code"])
        impact_str = _fmt_usd(exc["dollar_impact_usd"])
        inv_vs_contract = "No linked invoice"
        if inv and order:
            inv_vs_contract = (
                f"Invoiced {_fmt_usd(inv['invoiced_usd'])} "
                f"(raw: {inv['invoiced_raw']}) vs contracted {_fmt_usd(order['contracted_rate_usd'])}"
            )
        elif inv and not order:
            inv_vs_contract = (
                f"Invoiced {_fmt_usd(inv['invoiced_usd'])} (raw: {inv['invoiced_raw']}) "
                "vs $0.00 contracted (no ERP order)"
            )
        elif order:
            inv_vs_contract = f"Contracted {_fmt_usd(order['contracted_rate_usd'])} (not yet invoiced)"

        first_ev_ts = events[0]["event_ts"] if events else "N/A"
        last_ev_ts = events[-1]["event_ts"] if events else "N/A"

        if exc["exception_type"] == EXC_BILLING_OVERCHARGE:
            if exc["subtype"] == "Duplicate invoice":
                narrative = (
                    f"Order {exc['order_id']} ({exc['customer_name']}, {exc['customer_tier']}) was billed twice by "
                    f"{carrier_name}. Duplicate invoice {exc['invoice_id']} dated {exc['actual_ts']} charged "
                    f"{_fmt_usd(exc['actual_amount_usd'])} against an expected $0.00 incremental balance, "
                    f"putting {impact_str} at immediate risk. Because invoice deduplication runs only by "
                    "invoice_id rather than order_id, AP missed the second bill."
                )
            elif exc["subtype"] == "Cancelled order billed":
                narrative = (
                    f"Order {exc['order_id']} was cancelled in the ERP, yet {carrier_name} issued invoice "
                    f"{exc['invoice_id']} on {exc['actual_ts']} for {_fmt_usd(exc['actual_amount_usd'])} "
                    f"(expected $0.00). Impact: {impact_str}."
                )
            else:
                narrative = (
                    f"Invoice {exc['invoice_id']} dated {exc['actual_ts']} for order {exc['order_id']} "
                    f"({exc['customer_name']}, {exc['customer_tier']}) was billed by {carrier_name} at "
                    f"{_fmt_usd(exc['actual_amount_usd'])} versus the contracted rate of "
                    f"{_fmt_usd(exc['expected_amount_usd'])}. That is a {impact_str} overcharge above "
                    "SwiftShip's rounding tolerance."
                )
        elif exc["exception_type"] == EXC_SLA_BREACH:
            status_phrase = (
                f"delivered at {exc['actual_ts']}"
                if "late delivery" in exc["subtype"].lower()
                else f"still undelivered as of {exc['as_of_utc']} (last scan: {last_ev_ts})"
            )
            narrative = (
                f"{exc['customer_tier']} order {exc['order_id']} for {exc['customer_name']} shipped via "
                f"{carrier_name} (first scan: {first_ev_ts}) had a promised delivery window ending "
                f"{exc['promised_ts']}, but was {status_phrase} — {exc['hours_delta']:.1f} hours late. "
                f"{inv_vs_contract}. Estimated SLA penalty exposure: {impact_str}."
            )
        elif exc["exception_type"] == EXC_STALLED:
            narrative = (
                f"Order {exc['order_id']} ({exc['customer_name']}, {exc['customer_tier']}) moved through "
                f"{carrier_name} starting {first_ev_ts}, then stopped receiving scans after {last_ev_ts} "
                f"({exc['hours_delta']:.1f} hours silent as of {exc['as_of_utc']}). {inv_vs_contract}. "
                f"Expedite & recovery reserve: {impact_str}."
            )
        else:
            narrative = (
                f"{exc['subtype']} on order {exc['order_id']} ({carrier_name}): {exc['summary']} "
                f"{inv_vs_contract}. Financial exposure: {impact_str}."
            )

        results.append(
            {
                "rank": idx,
                "exception_id": exc["exception_id"],
                "order_id": exc["order_id"],
                "invoice_id": exc["invoice_id"],
                "exception_type": exc["exception_type"],
                "subtype": exc["subtype"],
                "carrier_name": carrier_name,
                "dollar_impact_usd": exc["dollar_impact_usd"],
                "promised_ts": exc["promised_ts"],
                "actual_ts": exc["actual_ts"],
                "invoiced_vs_contracted": inv_vs_contract,
                "narrative": narrative,
            }
        )
    return results


def generate_carrier_dispute_email(conn: sqlite3.Connection) -> dict[str, Any]:
    """Generate a ready-to-send carrier dispute email backed strictly by SQLite rows."""
    top_carrier = conn.execute(
        """
        SELECT carrier_code, SUM(dollar_impact_usd) AS total_usd, COUNT(*) AS cnt
        FROM exceptions
        WHERE exception_type = ?
        GROUP BY carrier_code
        ORDER BY total_usd DESC
        LIMIT 1
        """,
        (EXC_BILLING_OVERCHARGE,),
    ).fetchone()

    if not top_carrier:
        return {
            "subject": "No active carrier billing disputes",
            "to": "billing@carrier.example",
            "carrier_code": None,
            "carrier_name": "N/A",
            "total_dispute_usd": 0.0,
            "body": "No billing overcharge exceptions are currently open.",
            "expected_order_ids": [],
            "expected_invoice_ids": [],
            "expected_amounts": [],
        }

    carrier_code = top_carrier["carrier_code"]
    carrier_name = _carrier_label(carrier_code)
    dispute_rows = conn.execute(
        """
        SELECT * FROM exceptions
        WHERE exception_type = ? AND carrier_code = ?
        ORDER BY dollar_impact_usd DESC, invoice_id ASC
        """,
        (EXC_BILLING_OVERCHARGE, carrier_code),
    ).fetchall()

    total_dispute = sum((money(r["dollar_impact_usd"]) for r in dispute_rows), Decimal("0.00"))
    lines = []
    expected_orders: set[str] = set()
    expected_invoices: set[str] = set()
    expected_amounts: set[str] = {_fmt_usd(total_dispute)}

    for r in dispute_rows:
        oid = r["order_id"]
        iid = r["invoice_id"]
        expected_orders.add(oid)
        if iid:
            expected_invoices.add(iid)
        exp_str = _fmt_usd(r["expected_amount_usd"])
        act_str = _fmt_usd(r["actual_amount_usd"])
        diff_str = _fmt_usd(r["dollar_impact_usd"])
        expected_amounts.update([exp_str, act_str, diff_str])
        lines.append(
            f"- Invoice {iid} | Order {oid} | {r['subtype']} | "
            f"Billed: {act_str} | Expected: {exp_str} | Dispute: {diff_str}"
        )

    subject = (
        f"Formal Billing Dispute Notice — {carrier_name} — "
        f"{len(dispute_rows)} Invoices Totaling {_fmt_usd(total_dispute)}"
    )
    body = "\n".join(
        [
            f"To: {carrier_name} Accounts Receivable & Carrier Disputes Team",
            "From: SwiftShip Logistics — Finance & Operations",
            f"Subject: {subject}",
            "",
            f"Hello {carrier_name} Billing Team,",
            "",
            "During our automated reconciliation against contracted freight rates and ERP order records, "
            f"we identified {len(dispute_rows)} disputed invoice(s) totaling {_fmt_usd(total_dispute)}. "
            "Please place these charges on dispute hold and issue credit notes or corrected invoices "
            "within 5 business days:",
            "",
            *lines,
            "",
            f"Total Credit / Adjustment Requested: {_fmt_usd(total_dispute)}",
            "",
            "Each item above references the exact ERP order ID and contracted USD equivalent from our "
            "reconciliation ledger. Please reply with your dispute ticket numbers so we can close these "
            "items in our AP cycle.",
            "",
            "Regards,",
            "Operations & Billing Reconciliation Team",
            "SwiftShip Logistics",
        ]
    )

    return {
        "subject": subject,
        "to": f"disputes@{carrier_code.lower()}-logistics.example",
        "carrier_code": carrier_code,
        "carrier_name": carrier_name,
        "total_dispute_usd": float(total_dispute),
        "body": body,
        "expected_order_ids": sorted(expected_orders),
        "expected_invoice_ids": sorted(expected_invoices),
        "expected_amounts": sorted(expected_amounts),
    }


def generate_customer_update_email(conn: sqlite3.Connection) -> dict[str, Any]:
    """Generate a ready-to-send customer update for the highest-impact Enterprise SLA/stall issue."""
    row = conn.execute(
        """
        SELECT * FROM exceptions
        WHERE customer_tier = 'Enterprise'
          AND exception_type IN (?, ?)
        ORDER BY dollar_impact_usd DESC, exception_id ASC
        LIMIT 1
        """,
        (EXC_SLA_BREACH, EXC_STALLED),
    ).fetchone()

    if not row:
        return {
            "subject": "No active Enterprise SLA updates required",
            "to": "account@customer.example",
            "order_id": None,
            "customer_name": "N/A",
            "credit_usd": 0.0,
            "body": "No Enterprise SLA breach or stalled shipment exceptions are currently open.",
            "expected_order_ids": [],
            "expected_invoice_ids": [],
            "expected_amounts": [],
        }

    exc = dict(row)
    carrier_name = _carrier_label(exc["carrier_code"])
    credit_str = _fmt_usd(exc["dollar_impact_usd"])
    order_id = exc["order_id"]
    customer_name = exc["customer_name"]

    if "late delivery" in exc["subtype"].lower():
        status_block = (
            f"Shipment {order_id} was scheduled for delivery by {exc['promised_ts']} "
            f"and was delivered at {exc['actual_ts']} ({exc['hours_delta']:.1f} hours past the promised window) "
            f"via {carrier_name}."
        )
        next_step = (
            f"We have logged an Enterprise SLA service credit of {credit_str} for your review "
            "and escalated this lane with the carrier to prevent repeat delays."
        )
    else:
        status_block = (
            f"Shipment {order_id} was scheduled for delivery by {exc['promised_ts']} via {carrier_name} "
            f"and has not yet completed delivery (most recent scan: {exc['actual_ts'] or 'pending'}, "
            f"{exc['hours_delta']:.1f} hours past target)."
        )
        next_step = (
            f"Our operations desk has opened a priority trace with {carrier_name} and reserved "
            f"an Enterprise SLA credit / expedite allowance of {credit_str}. We will send your next "
            "confirmed ETA update within 4 hours."
        )

    subject = f"Proactive Delivery Update & SLA Credit — Order {order_id} ({customer_name})"
    body = "\n".join(
        [
            f"To: {customer_name} Logistics Team",
            "From: SwiftShip Logistics — Enterprise Operations",
            f"Subject: {subject}",
            "",
            f"Hello {customer_name} Team,",
            "",
            f"I am reaching out proactively regarding your Enterprise shipment {order_id}.",
            "",
            status_block,
            "",
            f"What we are doing now: {next_step}",
            "",
            f"Estimated SLA Credit Reference: {credit_str}",
            f"Reference Order ID: {order_id}",
            "",
            "Please reply directly to this message if you need us to prioritize a split or replacement "
            "shipment to your receiving dock.",
            "",
            "Best regards,",
            "Enterprise Account Operations",
            "SwiftShip Logistics",
        ]
    )

    return {
        "subject": subject,
        "to": f"ops@{re.sub(r'[^a-z0-9]+', '', customer_name.lower())}.example",
        "order_id": order_id,
        "customer_name": customer_name,
        "credit_usd": float(money(exc["dollar_impact_usd"])),
        "body": body,
        "expected_order_ids": [order_id],
        "expected_invoice_ids": [],
        "expected_amounts": [credit_str],
    }


def verify_email_grounding(
    conn: sqlite3.Connection, email_dict: dict[str, Any]
) -> dict[str, Any]:
    """Automated code check verifying every order ID, invoice ID, and dollar figure in an email."""
    body = email_dict.get("body", "")

    found_orders = sorted(set(re.findall(r"\bORD-\d+\b", body)))
    found_invoices = sorted(set(re.findall(r"\bINV-\d+\b", body)))
    found_amounts = sorted(set(re.findall(r"\$[0-9,]+\.\d{2}", body)))

    valid_orders = {
        r["order_id"]
        for r in conn.execute(
            "SELECT order_id FROM erp_orders UNION SELECT order_id FROM exceptions WHERE order_id IS NOT NULL"
        ).fetchall()
    }
    valid_invoices = {
        r["invoice_id"]
        for r in conn.execute(
            "SELECT invoice_id FROM invoices UNION SELECT invoice_id FROM exceptions WHERE invoice_id IS NOT NULL"
        ).fetchall()
    }

    expected_amounts = set(email_dict.get("expected_amounts", []))
    # Always permit $0.00 when referencing cancelled/duplicate expected balances.
    expected_amounts.add("$0.00")

    mismatches: list[str] = []
    for oid in found_orders:
        if oid not in valid_orders:
            mismatches.append(f"Unknown order ID in email: {oid}")
    for iid in found_invoices:
        if iid not in valid_invoices:
            mismatches.append(f"Unknown invoice ID in email: {iid}")
    for amt in found_amounts:
        if amt not in expected_amounts:
            mismatches.append(f"Unverified dollar figure in email: {amt}")

    return {
        "passed": len(mismatches) == 0,
        "checked_orders": found_orders,
        "checked_invoices": found_invoices,
        "checked_amounts": found_amounts,
        "mismatches": mismatches,
    }
