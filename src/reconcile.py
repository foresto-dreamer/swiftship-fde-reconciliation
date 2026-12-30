"""Deterministic reconciliation engine and exact dollar impact calculations."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import sqlite3
from typing import Any

from src.config import (
    AS_OF_UTC,
    BILLING_TOLERANCE_ABS_USD,
    BILLING_TOLERANCE_PCT,
    CARRIER_NAMES,
    EXC_BILLING_OVERCHARGE,
    EXC_ORPHAN_CONFLICT,
    EXC_SLA_BREACH,
    EXC_STALLED,
    ORPHAN_TRACKING_COST_USD,
    SLA_ENTERPRISE_MIN_USD,
    SLA_ENTERPRISE_PCT,
    SLA_STANDARD_MIN_USD,
    SLA_STANDARD_PCT,
    STALLED_HOURS_THRESHOLD,
    STALL_ENTERPRISE_BASE_USD,
    STALL_ENTERPRISE_CAP_USD,
    STALL_ENTERPRISE_PCT,
    STALL_STANDARD_BASE_USD,
    STALL_STANDARD_CAP_USD,
    STALL_STANDARD_PCT,
    STATUS_CONFLICT_CANCELLED_MIN_USD,
    STATUS_CONFLICT_POST_DELIVERY_USD,
)
from src.parsers import money, parse_iso_dt


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sla_penalty(order_value_usd: Decimal, tier: str) -> Decimal:
    if tier == "Enterprise":
        raw = max(SLA_ENTERPRISE_MIN_USD, order_value_usd * SLA_ENTERPRISE_PCT)
    else:
        raw = max(SLA_STANDARD_MIN_USD, order_value_usd * SLA_STANDARD_PCT)
    return money(min(raw, order_value_usd))


def _stall_reserve(order_value_usd: Decimal, tier: str) -> Decimal:
    if tier == "Enterprise":
        raw = STALL_ENTERPRISE_BASE_USD + (order_value_usd * STALL_ENTERPRISE_PCT)
        return money(min(raw, STALL_ENTERPRISE_CAP_USD))
    raw = STALL_STANDARD_BASE_USD + (order_value_usd * STALL_STANDARD_PCT)
    return money(min(raw, STALL_STANDARD_CAP_USD))


def _severity_for_impact(impact_usd: Decimal, tier: str) -> str:
    if impact_usd >= Decimal("750.00") or (tier == "Enterprise" and impact_usd >= Decimal("400.00")):
        return "Critical"
    if impact_usd >= Decimal("300.00"):
        return "High"
    if impact_usd >= Decimal("120.00"):
        return "Medium"
    return "Low"


def _carrier_label(code: str) -> str:
    return CARRIER_NAMES.get(code, code)


def run_reconciliation(conn: sqlite3.Connection, as_of_utc: str = AS_OF_UTC) -> int:
    """Reconcile ERP orders, tracking events, and invoices into the exceptions table.

    All dollar amounts are calculated strictly with Decimal arithmetic in Python.
    Returns the total number of exceptions written.
    """
    as_of_dt = parse_iso_dt(as_of_utc)
    now = _utc_now()

    orders = {
        row["order_id"]: dict(row)
        for row in conn.execute("SELECT * FROM erp_orders ORDER BY order_id").fetchall()
    }

    tracking_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in conn.execute(
        "SELECT * FROM tracking_events ORDER BY order_id, event_ts ASC, event_id ASC"
    ).fetchall():
        tracking_by_order[row["order_id"]].append(dict(row))

    invoices_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in conn.execute(
        "SELECT * FROM invoices ORDER BY order_id, invoice_date ASC, invoice_id ASC"
    ).fetchall():
        invoices_by_order[row["order_id"]].append(dict(row))

    exceptions: list[dict[str, Any]] = []

    def add_exc(
        exception_id: str,
        order_id: str | None,
        invoice_id: str | None,
        exception_type: str,
        subtype: str,
        carrier_code: str,
        customer_name: str | None,
        customer_tier: str,
        dollar_impact: Decimal,
        expected_amount: Decimal | None,
        actual_amount: Decimal | None,
        promised_ts: str | None,
        actual_ts: str | None,
        hours_delta: float | None,
        summary: str,
        recommended_fix: str,
    ) -> None:
        impact = money(dollar_impact)
        exceptions.append(
            {
                "exception_id": exception_id,
                "order_id": order_id,
                "invoice_id": invoice_id,
                "exception_type": exception_type,
                "subtype": subtype,
                "severity": _severity_for_impact(impact, customer_tier),
                "carrier_code": carrier_code,
                "customer_name": customer_name,
                "customer_tier": customer_tier,
                "dollar_impact_usd": float(impact),
                "expected_amount_usd": float(money(expected_amount)) if expected_amount is not None else None,
                "actual_amount_usd": float(money(actual_amount)) if actual_amount is not None else None,
                "promised_ts": promised_ts,
                "actual_ts": actual_ts,
                "hours_delta": round(hours_delta, 1) if hours_delta is not None else None,
                "summary": summary,
                "recommended_fix": recommended_fix,
                "as_of_utc": as_of_utc,
                "created_at": now,
            }
        )

    # 1. Reconcile every valid ERP order against tracking and invoices.
    for order_id, order in orders.items():
        tier = order["customer_tier"]
        carrier = order["carrier_code"]
        customer = order["customer_name"]
        erp_status = order["erp_status"]
        promised_ts = order["promised_delivery_ts"]
        promised_dt = parse_iso_dt(promised_ts)
        order_val = money(order["order_value_usd"])
        contracted = money(order["contracted_rate_usd"])

        events = tracking_by_order.get(order_id, [])
        delivered_events = [e for e in events if e["status"] == "Delivered"]
        first_delivered = delivered_events[0] if delivered_events else None
        latest_event = events[-1] if events else None

        invs = [
            inv
            for inv in invoices_by_order.get(order_id, [])
            if inv["invoice_status"] not in {"Void", "CreditNote", "Refund"}
        ]

        # --- Rule A: SLA Breach (Enterprise vs Standard) ---
        if erp_status != "Cancelled":
            if first_delivered is not None:
                deliv_dt = parse_iso_dt(first_delivered["event_ts"])
                if deliv_dt > promised_dt:
                    hours_late = (deliv_dt - promised_dt).total_seconds() / 3600.0
                    penalty = _sla_penalty(order_val, tier)
                    add_exc(
                        exception_id=f"SLA-{order_id}",
                        order_id=order_id,
                        invoice_id=invs[0]["invoice_id"] if invs else None,
                        exception_type=EXC_SLA_BREACH,
                        subtype=f"{tier} late delivery",
                        carrier_code=carrier,
                        customer_name=customer,
                        customer_tier=tier,
                        dollar_impact=penalty,
                        expected_amount=contracted,
                        actual_amount=money(invs[0]["invoiced_usd"]) if invs else None,
                        promised_ts=promised_ts,
                        actual_ts=first_delivered["event_ts"],
                        hours_delta=hours_late,
                        summary=(
                            f"{tier} order {order_id} ({_carrier_label(carrier)}) was delivered "
                            f"{hours_late:.1f}h past the promised SLA window."
                        ),
                        recommended_fix=(
                            f"File {tier} SLA service credit with {_carrier_label(carrier)} and "
                            "proactively notify customer account owner."
                        ),
                    )
            elif as_of_dt > promised_dt:
                hours_overdue = (as_of_dt - promised_dt).total_seconds() / 3600.0
                penalty = _sla_penalty(order_val, tier)
                last_ts = latest_event["event_ts"] if latest_event else None
                add_exc(
                    exception_id=f"SLA-{order_id}",
                    order_id=order_id,
                    invoice_id=invs[0]["invoice_id"] if invs else None,
                    exception_type=EXC_SLA_BREACH,
                    subtype=f"{tier} overdue (undelivered)",
                    carrier_code=carrier,
                    customer_name=customer,
                    customer_tier=tier,
                    dollar_impact=penalty,
                    expected_amount=contracted,
                    actual_amount=money(invs[0]["invoiced_usd"]) if invs else None,
                    promised_ts=promised_ts,
                    actual_ts=last_ts,
                    hours_delta=hours_overdue,
                    summary=(
                        f"{tier} order {order_id} ({_carrier_label(carrier)}) is {hours_overdue:.1f}h "
                        "past its promised window and still not delivered."
                    ),
                    recommended_fix=(
                        f"Escalate with {_carrier_label(carrier)} dispatch immediately and "
                        "issue proactive customer ETA update."
                    ),
                )

        # --- Rule B: Stalled Shipment (>48h no tracking update while in transit) ---
        if erp_status != "Cancelled" and first_delivered is None and latest_event is not None:
            last_dt = parse_iso_dt(latest_event["event_ts"])
            hours_silent = (as_of_dt - last_dt).total_seconds() / 3600.0
            if hours_silent > STALLED_HOURS_THRESHOLD:
                reserve = _stall_reserve(order_val, tier)
                add_exc(
                    exception_id=f"STL-{order_id}",
                    order_id=order_id,
                    invoice_id=invs[0]["invoice_id"] if invs else None,
                    exception_type=EXC_STALLED,
                    subtype=f"{tier} stalled >{int(STALLED_HOURS_THRESHOLD)}h",
                    carrier_code=carrier,
                    customer_name=customer,
                    customer_tier=tier,
                    dollar_impact=reserve,
                    expected_amount=contracted,
                    actual_amount=money(invs[0]["invoiced_usd"]) if invs else None,
                    promised_ts=promised_ts,
                    actual_ts=latest_event["event_ts"],
                    hours_delta=hours_silent,
                    summary=(
                        f"Order {order_id} has had no scan from {_carrier_label(carrier)} "
                        f"for {hours_silent:.1f}h (last status: {latest_event['status']})."
                    ),
                    recommended_fix=(
                        f"Open lost-in-transit trace with {_carrier_label(carrier)} and "
                        "prepare backup replacement dispatch."
                    ),
                )

        # --- Rule C: Billing Overcharges (rate variance, duplicate invoice, cancelled billed) ---
        if erp_status == "Cancelled":
            for inv in invs:
                inv_usd = money(inv["invoiced_usd"])
                add_exc(
                    exception_id=f"CAN-{inv['invoice_id']}",
                    order_id=order_id,
                    invoice_id=inv["invoice_id"],
                    exception_type=EXC_BILLING_OVERCHARGE,
                    subtype="Cancelled order billed",
                    carrier_code=inv["carrier_code"],
                    customer_name=customer,
                    customer_tier=tier,
                    dollar_impact=inv_usd,
                    expected_amount=Decimal("0.00"),
                    actual_amount=inv_usd,
                    promised_ts=promised_ts,
                    actual_ts=inv["invoice_date"],
                    hours_delta=None,
                    summary=(
                        f"Invoice {inv['invoice_id']} billed ${inv_usd:,.2f} for cancelled order "
                        f"{order_id} ({_carrier_label(inv['carrier_code'])})."
                    ),
                    recommended_fix=(
                        "Block payment / demand full credit note for cancelled shipment."
                    ),
                )
        else:
            tolerance = max(
                BILLING_TOLERANCE_ABS_USD, money(contracted * BILLING_TOLERANCE_PCT)
            )
            for idx, inv in enumerate(invs):
                inv_usd = money(inv["invoiced_usd"])
                if idx == 0:
                    diff = money(inv_usd - contracted)
                    if diff > tolerance:
                        add_exc(
                            exception_id=f"OVC-{inv['invoice_id']}",
                            order_id=order_id,
                            invoice_id=inv["invoice_id"],
                            exception_type=EXC_BILLING_OVERCHARGE,
                            subtype="Rate overcharge",
                            carrier_code=inv["carrier_code"],
                            customer_name=customer,
                            customer_tier=tier,
                            dollar_impact=diff,
                            expected_amount=contracted,
                            actual_amount=inv_usd,
                            promised_ts=promised_ts,
                            actual_ts=inv["invoice_date"],
                            hours_delta=None,
                            summary=(
                                f"Invoice {inv['invoice_id']} billed ${inv_usd:,.2f} vs "
                                f"${contracted:,.2f} contracted (+${diff:,.2f}, exceeds "
                                f"${tolerance:,.2f} tolerance)."
                            ),
                            recommended_fix=(
                                f"Dispute ${diff:,.2f} excess against contracted rate table "
                                f"with {_carrier_label(inv['carrier_code'])}."
                            ),
                        )
                else:
                    first_inv_id = invs[0]["invoice_id"]
                    add_exc(
                        exception_id=f"DUP-{inv['invoice_id']}",
                        order_id=order_id,
                        invoice_id=inv["invoice_id"],
                        exception_type=EXC_BILLING_OVERCHARGE,
                        subtype="Duplicate invoice",
                        carrier_code=inv["carrier_code"],
                        customer_name=customer,
                        customer_tier=tier,
                        dollar_impact=inv_usd,
                        expected_amount=Decimal("0.00"),
                        actual_amount=inv_usd,
                        promised_ts=promised_ts,
                        actual_ts=inv["invoice_date"],
                        hours_delta=None,
                        summary=(
                            f"Duplicate invoice {inv['invoice_id']} (${inv_usd:,.2f}) billed for "
                            f"order {order_id}, already invoiced under {first_inv_id}."
                        ),
                        recommended_fix=(
                            f"Hold payment on {inv['invoice_id']} and add duplicate-order invoice "
                            "block in AP workflow."
                        ),
                    )

        # --- Rule D: Status Conflicts ---
        if erp_status == "Cancelled" and events:
            latest_ts = latest_event["event_ts"]
            conflict_cost = max(STATUS_CONFLICT_CANCELLED_MIN_USD, contracted)
            add_exc(
                exception_id=f"CNF-{order_id}",
                order_id=order_id,
                invoice_id=invs[0]["invoice_id"] if invs else None,
                exception_type=EXC_ORPHAN_CONFLICT,
                subtype="Cancelled order shipped",
                carrier_code=carrier,
                customer_name=customer,
                customer_tier=tier,
                dollar_impact=conflict_cost,
                expected_amount=Decimal("0.00"),
                actual_amount=contracted,
                promised_ts=promised_ts,
                actual_ts=latest_ts,
                hours_delta=None,
                summary=(
                    f"ERP marks {order_id} Cancelled, yet {_carrier_label(carrier)} reported "
                    f"'{latest_event['status']}' at {latest_ts}."
                ),
                recommended_fix=(
                    "Sync ERP cancellation webhook to carrier portal before dispatch cutoff."
                ),
            )
        elif first_delivered is not None:
            deliv_dt = parse_iso_dt(first_delivered["event_ts"])
            post_deliv = [
                e
                for e in events
                if e["status"] != "Delivered" and parse_iso_dt(e["event_ts"]) > deliv_dt
            ]
            if post_deliv:
                bad_ev = post_deliv[-1]
                add_exc(
                    exception_id=f"CNF-{order_id}",
                    order_id=order_id,
                    invoice_id=invs[0]["invoice_id"] if invs else None,
                    exception_type=EXC_ORPHAN_CONFLICT,
                    subtype="Post-delivery scan conflict",
                    carrier_code=carrier,
                    customer_name=customer,
                    customer_tier=tier,
                    dollar_impact=STATUS_CONFLICT_POST_DELIVERY_USD,
                    expected_amount=None,
                    actual_amount=None,
                    promised_ts=first_delivered["event_ts"],
                    actual_ts=bad_ev["event_ts"],
                    hours_delta=(parse_iso_dt(bad_ev["event_ts"]) - deliv_dt).total_seconds() / 3600.0,
                    summary=(
                        f"Order {order_id} marked Delivered at {first_delivered['event_ts']} "
                        f"but later received '{bad_ev['status']}' at {bad_ev['event_ts']}."
                    ),
                    recommended_fix=(
                        f"Request signed proof of delivery (POD) from {_carrier_label(carrier)} "
                        "to prevent false non-delivery refund claim."
                    ),
                )

    # 2. Orphan tracking records (order_id missing from ERP).
    for orphan_order_id, events in sorted(tracking_by_order.items()):
        if orphan_order_id in orders:
            continue
        latest_ev = events[-1]
        add_exc(
            exception_id=f"ORP-TRK-{orphan_order_id}",
            order_id=orphan_order_id,
            invoice_id=None,
            exception_type=EXC_ORPHAN_CONFLICT,
            subtype="Orphan tracking order",
            carrier_code=latest_ev["carrier_code"],
            customer_name="Unknown (Missing in ERP)",
            customer_tier="Unknown",
            dollar_impact=ORPHAN_TRACKING_COST_USD,
            expected_amount=Decimal("0.00"),
            actual_amount=None,
            promised_ts=None,
            actual_ts=latest_ev["event_ts"],
            hours_delta=None,
            summary=(
                f"{len(events)} tracking event(s) reference order {orphan_order_id}, "
                "which does not exist in ERP."
            ),
            recommended_fix=(
                "Match order reference against warehouse manifest and back-fill ERP export."
            ),
        )

    # 3. Orphan billing invoices (order_id missing from ERP).
    for orphan_order_id, invs in sorted(invoices_by_order.items()):
        if orphan_order_id in orders:
            continue
        for inv in invs:
            if inv["invoice_status"] in {"Void", "CreditNote", "Refund"}:
                continue
            inv_usd = money(inv["invoiced_usd"])
            add_exc(
                exception_id=f"ORP-INV-{inv['invoice_id']}",
                order_id=orphan_order_id,
                invoice_id=inv["invoice_id"],
                exception_type=EXC_ORPHAN_CONFLICT,
                subtype="Orphan invoice",
                carrier_code=inv["carrier_code"],
                customer_name="Unknown (Missing in ERP)",
                customer_tier="Unknown",
                dollar_impact=inv_usd,
                expected_amount=Decimal("0.00"),
                actual_amount=inv_usd,
                promised_ts=None,
                actual_ts=inv["invoice_date"],
                hours_delta=None,
                summary=(
                    f"Invoice {inv['invoice_id']} (${inv_usd:,.2f}) references unknown "
                    f"order {orphan_order_id} with no ERP record."
                ),
                recommended_fix=(
                    f"Pause payment on {inv['invoice_id']} until {_carrier_label(inv['carrier_code'])} "
                    "supplies matching BOL / customer PO."
                ),
            )

    conn.execute("DELETE FROM exceptions")
    conn.executemany(
        """
        INSERT INTO exceptions (
            exception_id, order_id, invoice_id, exception_type, subtype, severity,
            carrier_code, customer_name, customer_tier,
            dollar_impact_usd, expected_amount_usd, actual_amount_usd,
            promised_ts, actual_ts, hours_delta,
            summary, recommended_fix, as_of_utc, created_at
        ) VALUES (
            :exception_id, :order_id, :invoice_id, :exception_type, :subtype, :severity,
            :carrier_code, :customer_name, :customer_tier,
            :dollar_impact_usd, :expected_amount_usd, :actual_amount_usd,
            :promised_ts, :actual_ts, :hours_delta,
            :summary, :recommended_fix, :as_of_utc, :created_at
        )
        """,
        exceptions,
    )
    conn.commit()
    return len(exceptions)


def compute_metrics(conn: sqlite3.Connection) -> dict[str, Any]:
    """Compute all KPIs, breakdowns, and ranked top 3 fixes strictly from SQLite."""
    total_row = conn.execute(
        "SELECT COALESCE(SUM(dollar_impact_usd), 0.0) AS total_usd, COUNT(*) AS exc_count FROM exceptions"
    ).fetchone()
    total_usd = money(total_row["total_usd"])
    exc_count = int(total_row["exc_count"])

    overcharge_row = conn.execute(
        """
        SELECT COALESCE(SUM(dollar_impact_usd), 0.0) AS ovc_usd, COUNT(*) AS ovc_count
        FROM exceptions WHERE exception_type = ?
        """,
        (EXC_BILLING_OVERCHARGE,),
    ).fetchone()

    eligible_orders = int(
        conn.execute(
            "SELECT COUNT(*) FROM erp_orders WHERE erp_status != 'Cancelled'"
        ).fetchone()[0]
    )
    sla_breach_count = int(
        conn.execute(
            "SELECT COUNT(DISTINCT order_id) FROM exceptions WHERE exception_type = ?",
            (EXC_SLA_BREACH,),
        ).fetchone()[0]
    )
    sla_breach_rate = (
        round((sla_breach_count / eligible_orders) * 100.0, 1) if eligible_orders else 0.0
    )

    quarantined_open = int(
        conn.execute("SELECT COUNT(*) FROM quarantine WHERE status = 'open'").fetchone()[0]
    )

    by_type = [
        {
            "exception_type": r["exception_type"],
            "count": int(r["cnt"]),
            "dollar_impact_usd": float(money(r["total_usd"])),
        }
        for r in conn.execute(
            """
            SELECT exception_type, COUNT(*) AS cnt, SUM(dollar_impact_usd) AS total_usd
            FROM exceptions
            GROUP BY exception_type
            ORDER BY total_usd DESC
            """
        ).fetchall()
    ]

    by_carrier = [
        {
            "carrier_code": r["carrier_code"],
            "carrier_name": _carrier_label(r["carrier_code"]),
            "count": int(r["cnt"]),
            "dollar_impact_usd": float(money(r["total_usd"])),
        }
        for r in conn.execute(
            """
            SELECT carrier_code, COUNT(*) AS cnt, SUM(dollar_impact_usd) AS total_usd
            FROM exceptions
            GROUP BY carrier_code
            ORDER BY total_usd DESC
            """
        ).fetchall()
    ]

    by_tier = [
        {
            "customer_tier": r["customer_tier"],
            "count": int(r["cnt"]),
            "dollar_impact_usd": float(money(r["total_usd"])),
        }
        for r in conn.execute(
            """
            SELECT customer_tier, COUNT(*) AS cnt, SUM(dollar_impact_usd) AS total_usd
            FROM exceptions
            GROUP BY customer_tier
            ORDER BY total_usd DESC
            """
        ).fetchall()
    ]

    # Top 3 fixes ranked by exact recoverable dollar impact (grouped by carrier + exception type).
    fix_action_map = {
        EXC_BILLING_OVERCHARGE: "Audit invoices & block duplicate/above-rate bills",
        EXC_SLA_BREACH: "Enforce SLA penalties & rebalance late lanes",
        EXC_STALLED: "Trigger 36h silent-shipment alert & re-route",
        EXC_ORPHAN_CONFLICT: "Block unverified invoices & sync cancellation webhooks",
    }
    top_fixes = []
    for rank, r in enumerate(
        conn.execute(
            """
            SELECT carrier_code, exception_type, COUNT(*) AS cnt, SUM(dollar_impact_usd) AS total_usd
            FROM exceptions
            GROUP BY carrier_code, exception_type
            ORDER BY total_usd DESC
            LIMIT 3
            """
        ).fetchall(),
        start=1,
    ):
        carrier_name = _carrier_label(r["carrier_code"])
        exc_type = r["exception_type"]
        impact = float(money(r["total_usd"]))
        share = round((impact / float(total_usd)) * 100.0, 1) if float(total_usd) > 0 else 0.0
        top_fixes.append(
            {
                "rank": rank,
                "carrier_code": r["carrier_code"],
                "carrier_name": carrier_name,
                "exception_type": exc_type,
                "count": int(r["cnt"]),
                "dollar_impact_usd": impact,
                "share_pct": share,
                "title": f"{carrier_name} — {exc_type}",
                "action": fix_action_map.get(exc_type, "Investigate and resolve exceptions"),
            }
        )

    return {
        "total_at_risk_usd": float(total_usd),
        "exception_count": exc_count,
        "sla_breach_count": sla_breach_count,
        "eligible_orders": eligible_orders,
        "sla_breach_rate_pct": sla_breach_rate,
        "overcharges_usd": float(money(overcharge_row["ovc_usd"])),
        "overcharges_count": int(overcharge_row["ovc_count"]),
        "quarantined_open": quarantined_open,
        "by_type": by_type,
        "by_carrier": by_carrier,
        "by_tier": by_tier,
        "top_fixes": top_fixes,
        "as_of_utc": AS_OF_UTC,
    }
