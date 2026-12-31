"""SwiftShip Logistics — Public Reconciliation Command Center (Streamlit)."""

from __future__ import annotations

from datetime import datetime, timezone
import json

import pandas as pd
import plotly.express as px
import streamlit as st

from src.comms import (
    generate_carrier_dispute_email,
    generate_customer_update_email,
    generate_top3_root_causes,
    verify_email_grounding,
)
from src.config import (
    ALL_EXCEPTION_TYPES,
    AS_OF_UTC,
    BILLING_TOLERANCE_ABS_USD,
    BILLING_TOLERANCE_PCT,
    CARRIER_NAMES,
    DB_PATH,
)
from src.db import get_connection
from src.dirty_feed import simulate_dirty_feed
from src.ingest import replay_quarantined_record, run_seed_ingestion
from src.pipeline import ensure_db_initialized, run_full_pipeline
from src.reconcile import compute_metrics, run_reconciliation

st.set_page_config(
    page_title="SwiftShip Reconciliation Dashboard",
    page_icon="📦",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# Subtle executive styling for KPI cards and clean visual hierarchy.
st.markdown(
    """
    <style>
    .block-container { padding-top: 1.4rem; padding-bottom: 2rem; }
    .kpi-card {
        background: #FFFFFF;
        border: 1px solid #E2E8F0;
        border-radius: 12px;
        padding: 1rem 1.15rem;
        box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
    }
    .kpi-label {
        font-size: 0.78rem;
        font-weight: 600;
        color: #64748B;
        text-transform: uppercase;
        letter-spacing: 0.04em;
        margin-bottom: 0.3rem;
    }
    .kpi-value {
        font-size: 1.75rem;
        font-weight: 700;
        color: #0F172A;
        line-height: 1.15;
    }
    .kpi-sub {
        font-size: 0.82rem;
        color: #475569;
        margin-top: 0.3rem;
    }
    .kpi-accent { border-top: 4px solid #5B21B6; }
    .kpi-warn { border-top: 4px solid #DC2626; }
    .kpi-amber { border-top: 4px solid #D97706; }
    .kpi-slate { border-top: 4px solid #0284C7; }
    .fix-card {
        background: #FFFFFF;
        border: 1px solid #E2E8F0;
        border-left: 4px solid #5B21B6;
        border-radius: 10px;
        padding: 0.85rem 1rem;
        margin-bottom: 0.65rem;
    }
    .inspector-box {
        background: #FFFFFF;
        border: 1px solid #E2E8F0;
        border-radius: 10px;
        padding: 0.9rem 1rem;
        height: 100%;
    }
    .badge-pass {
        display: inline-block;
        background: #DCFCE7;
        color: #166534;
        padding: 0.18rem 0.55rem;
        border-radius: 999px;
        font-size: 0.75rem;
        font-weight: 600;
    }
    .badge-fail {
        display: inline-block;
        background: #FEE2E2;
        color: #991B1B;
        padding: 0.18rem 0.55rem;
        border-radius: 999px;
        font-size: 0.75rem;
        font-weight: 600;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_usd(val: float | None) -> str:
    if val is None:
        return "—"
    return f"${val:,.2f}"


def _carrier_label(code: str) -> str:
    return CARRIER_NAMES.get(code, code)


def _record_workflow_action(
    exception_id: str, action: str, actor: str, note: str
) -> None:
    conn = get_connection(DB_PATH)
    try:
        now = _utc_now()
        conn.execute(
            """
            INSERT INTO audit_log (exception_id, action, actor, note, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (exception_id, action, actor, note.strip() or None, now),
        )
        conn.execute(
            """
            INSERT INTO exception_workflow (exception_id, workflow_status, updated_by, note, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(exception_id) DO UPDATE SET
                workflow_status = excluded.workflow_status,
                updated_by = excluded.updated_by,
                note = excluded.note,
                updated_at = excluded.updated_at
            """,
            (exception_id, action, actor, note.strip() or None, now),
        )
        conn.commit()
    finally:
        conn.close()


# Ensure SQLite is created & populated automatically on fresh deploy (zero manual setup).
ensure_db_initialized(DB_PATH)

if st.session_state.get("flash_msg"):
    st.success(st.session_state.pop("flash_msg"))
if st.session_state.get("flash_err"):
    st.error(st.session_state.pop("flash_err"))

conn = get_connection(DB_PATH)
try:
    metrics = compute_metrics(conn)
    exc_df = pd.read_sql_query(
        """
        SELECT
            e.exception_id,
            e.order_id,
            e.invoice_id,
            e.exception_type,
            e.subtype,
            e.severity,
            e.carrier_code,
            e.customer_name,
            e.customer_tier,
            e.dollar_impact_usd,
            e.expected_amount_usd,
            e.actual_amount_usd,
            e.promised_ts,
            e.actual_ts,
            e.hours_delta,
            e.summary,
            e.recommended_fix,
            COALESCE(w.workflow_status, 'Open') AS workflow_status
        FROM exceptions e
        LEFT JOIN exception_workflow w ON w.exception_id = e.exception_id
        ORDER BY e.dollar_impact_usd DESC, e.exception_id ASC
        """,
        conn,
    )
    quarantine_df = pd.read_sql_query(
        "SELECT * FROM quarantine ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, quarantine_id ASC",
        conn,
    )
    runs_df = pd.read_sql_query(
        "SELECT * FROM ingestion_runs ORDER BY run_id DESC LIMIT 30",
        conn,
    )
    audit_df = pd.read_sql_query(
        "SELECT * FROM audit_log ORDER BY audit_id DESC LIMIT 50",
        conn,
    )
    erp_count = int(conn.execute("SELECT COUNT(*) FROM erp_orders").fetchone()[0])
    trk_count = int(conn.execute("SELECT COUNT(*) FROM tracking_events").fetchone()[0])
    inv_count = int(conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0])
finally:
    conn.close()

# --- Header ---
h_col1, h_col2 = st.columns([3.5, 1.5])
with h_col1:
    st.title("SwiftShip Logistics — Reconciliation Dashboard")
    st.caption(
        f"Snapshot as of **{AS_OF_UTC}** · {erp_count} ERP orders · {trk_count} tracking events · "
        f"{inv_count} invoices · All dollar math computed deterministically in Python/SQL"
    )
with h_col2:
    st.write("")
    if st.button("Reset to clean seed snapshot", width="stretch"):
        if DB_PATH.exists():
            DB_PATH.unlink()
        run_full_pipeline(db_path=DB_PATH)
        st.session_state["flash_msg"] = "Database reset to clean seed snapshot."
        st.rerun()

# --- Top 4 KPI Cards ---
k1, k2, k3, k4 = st.columns(4)
with k1:
    st.markdown(
        f"""
        <div class="kpi-card kpi-accent">
            <div class="kpi-label">Total $ at Risk</div>
            <div class="kpi-value">{_fmt_usd(metrics['total_at_risk_usd'])}</div>
            <div class="kpi-sub">{metrics['exception_count']} active exceptions</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
with k2:
    st.markdown(
        f"""
        <div class="kpi-card kpi-warn">
            <div class="kpi-label">SLA Breach Rate</div>
            <div class="kpi-value">{metrics['sla_breach_rate_pct']:.1f}%</div>
            <div class="kpi-sub">{metrics['sla_breach_count']} of {metrics['eligible_orders']} non-cancelled orders</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
with k3:
    st.markdown(
        f"""
        <div class="kpi-card kpi-amber">
            <div class="kpi-label">Overcharges Found</div>
            <div class="kpi-value">{_fmt_usd(metrics['overcharges_usd'])}</div>
            <div class="kpi-sub">{metrics['overcharges_count']} billed anomalies (rate / dupe / cancelled)</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
with k4:
    st.markdown(
        f"""
        <div class="kpi-card kpi-slate">
            <div class="kpi-label">Quarantined Records</div>
            <div class="kpi-value">{metrics['quarantined_open']}</div>
            <div class="kpi-sub">Open bad rows held safely (0 dropped)</div>
        </div>
        """,
        unsafe_allow_html=True,
    )

st.write("")

# --- Tabs ---
tab_main, tab_comms, tab_quarantine, tab_ops = st.tabs(
    [
        "Reconciliation & Inspector",
        "Root Causes & Emails",
        f"Quarantine & Replay ({metrics['quarantined_open']})",
        "Pipeline & Audit Log",
    ]
)

# ==============================================================================
# TAB 1: ONE-SCREEN RECONCILIATION & SIDE-BY-SIDE RECORD INSPECTOR
# ==============================================================================
with tab_main:
    if not exc_df.empty:
        exc_df["carrier_name"] = exc_df["carrier_code"].map(lambda c: _carrier_label(c))

    f1, f2, f3, f4 = st.columns([1.2, 1.1, 1.3, 1.0])
    carrier_options = ["All"] + sorted(
        exc_df["carrier_name"].unique().tolist() if not exc_df.empty else []
    )
    tier_options = ["All"] + sorted(
        exc_df["customer_tier"].unique().tolist() if not exc_df.empty else []
    )
    type_options = ["All"] + [t for t in ALL_EXCEPTION_TYPES]

    sel_carrier = f1.selectbox("Carrier", carrier_options)
    sel_tier = f2.selectbox("Customer Tier", tier_options)
    sel_type = f3.selectbox("Exception Type", type_options)

    filtered = exc_df.copy()
    if sel_carrier != "All":
        filtered = filtered[filtered["carrier_name"] == sel_carrier]
    if sel_tier != "All":
        filtered = filtered[filtered["customer_tier"] == sel_tier]
    if sel_type != "All":
        filtered = filtered[filtered["exception_type"] == sel_type]

    filtered_total = float(filtered["dollar_impact_usd"].sum()) if not filtered.empty else 0.0
    with f4:
        st.metric(
            "Filtered Impact",
            _fmt_usd(filtered_total),
            f"{len(filtered)} / {len(exc_df)} exceptions",
        )

    st.subheader("Flagged Exceptions")
    st.caption("Click any row in the table (or pick from the dropdown below) to inspect ERP, Tracking, and Billing side by side.")

    if filtered.empty:
        st.info("No exceptions match the selected filters.")
    else:
        display_df = filtered[
            [
                "exception_id",
                "order_id",
                "exception_type",
                "subtype",
                "carrier_name",
                "customer_tier",
                "dollar_impact_usd",
                "severity",
                "workflow_status",
            ]
        ].rename(
            columns={
                "exception_id": "Exception ID",
                "order_id": "Order ID",
                "exception_type": "Type",
                "subtype": "Detail",
                "carrier_name": "Carrier",
                "customer_tier": "Tier",
                "dollar_impact_usd": "$ at Risk",
                "severity": "Severity",
                "workflow_status": "Workflow",
            }
        ).reset_index(drop=True)

        table_event = st.dataframe(
            display_df,
            width="stretch",
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            column_config={
                "$ at Risk": st.column_config.NumberColumn("$ at Risk", format="$%.2f"),
            },
            height=290,
        )

        # Determine selected exception from clicked row or fallback dropdown.
        selected_rows = table_event.selection.rows if table_event and table_event.selection else []
        exc_ids = filtered["exception_id"].tolist()
        if selected_rows:
            default_idx = int(selected_rows[0])
            chosen_exc_id = display_df.iloc[default_idx]["Exception ID"]
        else:
            default_idx = 0
            chosen_exc_id = exc_ids[0]

        chosen_exc_id = st.selectbox(
            "Inspect exception details:",
            options=exc_ids,
            index=exc_ids.index(chosen_exc_id) if chosen_exc_id in exc_ids else 0,
            format_func=lambda eid: (
                f"{eid} — {filtered.loc[filtered['exception_id']==eid, 'order_id'].values[0]} "
                f"({filtered.loc[filtered['exception_id']==eid, 'exception_type'].values[0]}, "
                f"{_fmt_usd(float(filtered.loc[filtered['exception_id']==eid, 'dollar_impact_usd'].values[0]))})"
            ),
        )

        exc_row = filtered[filtered["exception_id"] == chosen_exc_id].iloc[0]
        insp_order_id = exc_row["order_id"]

        # Load matching records from all 3 systems.
        conn = get_connection(DB_PATH)
        try:
            erp_rec = (
                conn.execute(
                    "SELECT * FROM erp_orders WHERE order_id = ?", (insp_order_id,)
                ).fetchone()
                if insp_order_id
                else None
            )
            trk_recs = (
                conn.execute(
                    "SELECT * FROM tracking_events WHERE order_id = ? ORDER BY event_ts ASC, event_id ASC",
                    (insp_order_id,),
                ).fetchall()
                if insp_order_id
                else []
            )
            inv_recs = (
                conn.execute(
                    "SELECT * FROM invoices WHERE order_id = ? ORDER BY invoice_date ASC, invoice_id ASC",
                    (insp_order_id,),
                ).fetchall()
                if insp_order_id
                else []
            )
        finally:
            conn.close()

        st.markdown(
            f"#### Side-by-Side Inspection: `{exc_row['exception_id']}` — "
            f"{exc_row['exception_type']} ({exc_row['subtype']}) · **{_fmt_usd(float(exc_row['dollar_impact_usd']))}**"
        )
        st.info(f"**Finding:** {exc_row['summary']}  \n**Recommended action:** {exc_row['recommended_fix']}")

        c_erp, c_trk, c_inv = st.columns(3)
        with c_erp:
            st.markdown("##### 1. ERP Order")
            if erp_rec:
                st.markdown(
                    f"""
                    - **Order ID:** `{erp_rec['order_id']}`
                    - **Customer:** {erp_rec['customer_name']} ({erp_rec['customer_tier']})
                    - **Carrier:** {_carrier_label(erp_rec['carrier_code'])} (`{erp_rec['carrier_code']}`)
                    - **ERP Status:** `{erp_rec['erp_status']}`
                    - **Order Date:** `{erp_rec['order_date']}`
                    - **Promised By:** `{erp_rec['promised_delivery_ts']}`
                    - **Order Value:** {_fmt_usd(erp_rec['order_value_usd'])} *(raw: `{erp_rec['order_value_raw']}`)*
                    - **Contracted Rate:** {_fmt_usd(erp_rec['contracted_rate_usd'])} *(raw: `{erp_rec['contracted_rate_raw']}`)*
                    - **Source File:** `{erp_rec['source_file']}`
                    """
                )
            else:
                st.warning(
                    f"No matching ERP order found for `{insp_order_id}`. This is an **orphan record**."
                )

        with c_trk:
            st.markdown("##### 2. Carrier Tracking Timeline")
            if trk_recs:
                trk_df = pd.DataFrame(
                    [
                        {
                            "Event Time (UTC)": r["event_ts"],
                            "Status": r["status"],
                            "Location": r["location"] or "—",
                            "Event ID": r["event_id"],
                        }
                        for r in trk_recs
                    ]
                )
                st.dataframe(trk_df, width="stretch", hide_index=True, height=210)
                st.caption("Sorted chronologically by `event_ts` (arrival order ignored to prevent false conflicts).")
            else:
                st.warning("No carrier tracking webhooks recorded for this order.")

        with c_inv:
            st.markdown("##### 3. Billing Invoice(s)")
            if inv_recs:
                for inv in inv_recs:
                    delta_note = ""
                    if erp_rec:
                        diff = inv["invoiced_usd"] - erp_rec["contracted_rate_usd"]
                        tol = max(
                            float(BILLING_TOLERANCE_ABS_USD),
                            erp_rec["contracted_rate_usd"] * float(BILLING_TOLERANCE_PCT),
                        )
                        if erp_rec["erp_status"] == "Cancelled":
                            delta_note = "🔴 Billed on cancelled order"
                        elif len(inv_recs) > 1 and inv["invoice_id"] != inv_recs[0]["invoice_id"]:
                            delta_note = f"🔴 Duplicate invoice (original: `{inv_recs[0]['invoice_id']}`)"
                        elif diff > tol:
                            delta_note = f"🔴 +{_fmt_usd(diff)} over contract (tol: {_fmt_usd(tol)})"
                        else:
                            delta_note = f"🟢 Within tolerance ({diff:+.2f})"
                    st.markdown(
                        f"""
                        - **Invoice:** `{inv['invoice_id']}` ({inv['invoice_status']})
                        - **Date:** `{inv['invoice_date']}`
                        - **Amount (USD):** {_fmt_usd(inv['invoiced_usd'])} *(raw: `{inv['invoiced_raw']}` `{inv['invoiced_currency']}`)*
                        - **Audit Check:** {delta_note or 'No ERP contract to compare'}
                        - **Notes:** {inv['notes'] or '—'}
                        """
                    )
                    st.divider()
            else:
                st.info("No invoice received yet for this order.")

        # Workflow actions (Stretch feature: persisted to SQLite audit log).
        with st.expander(
            f"Take Action — Current status: {exc_row['workflow_status']} (saved to audit log)",
            expanded=False,
        ):
            a_col1, a_col2 = st.columns([2, 1])
            action_note = a_col1.text_input(
                "Ops note (optional)",
                key=f"note_{chosen_exc_id}",
                placeholder="e.g., Dispute ticket #APEX-442 opened with AR",
            )
            actor_name = a_col2.text_input(
                "Reviewer name",
                value="VP Ops / Reviewer",
                key=f"actor_{chosen_exc_id}",
            )
            b1, b2, b3 = st.columns(3)
            if b1.button("Approve Dispute", key=f"disp_{chosen_exc_id}", width="stretch"):
                _record_workflow_action(chosen_exc_id, "Dispute Approved", actor_name, action_note)
                st.session_state["flash_msg"] = f"Logged 'Dispute Approved' for {chosen_exc_id}."
                st.rerun()
            if b2.button("Mark Resolved", key=f"res_{chosen_exc_id}", width="stretch"):
                _record_workflow_action(chosen_exc_id, "Resolved", actor_name, action_note)
                st.session_state["flash_msg"] = f"Logged 'Resolved' for {chosen_exc_id}."
                st.rerun()
            if b3.button("Escalate", key=f"esc_{chosen_exc_id}", width="stretch"):
                _record_workflow_action(chosen_exc_id, "Escalated", actor_name, action_note)
                st.session_state["flash_msg"] = f"Logged 'Escalated' for {chosen_exc_id}."
                st.rerun()

    st.divider()

    # --- Charts & Ranked Top 3 Fixes ---
    ch1, ch2 = st.columns(2)
    with ch1:
        st.subheader("$ at Risk by Exception Type")
        if metrics["by_type"]:
            type_df = pd.DataFrame(metrics["by_type"])
            fig_type = px.bar(
                type_df,
                x="exception_type",
                y="dollar_impact_usd",
                text_auto="$.2f",
                color="exception_type",
                color_discrete_sequence=["#5B21B6", "#DC2626", "#D97706", "#0284C7"],
                labels={"exception_type": "", "dollar_impact_usd": "USD at Risk"},
            )
            fig_type.update_layout(showlegend=False, height=300, margin=dict(t=10, b=10, l=10, r=10))
            st.plotly_chart(fig_type, width="stretch")
    with ch2:
        st.subheader("$ at Risk by Carrier")
        if metrics["by_carrier"]:
            car_df = pd.DataFrame(metrics["by_carrier"])
            fig_car = px.bar(
                car_df,
                x="carrier_name",
                y="dollar_impact_usd",
                text_auto="$.2f",
                color="carrier_name",
                color_discrete_sequence=["#312E81", "#6D28D9", "#8B5CF6", "#A78BFA"],
                labels={"carrier_name": "", "dollar_impact_usd": "USD at Risk"},
            )
            fig_car.update_layout(showlegend=False, height=300, margin=dict(t=10, b=10, l=10, r=10))
            st.plotly_chart(fig_car, width="stretch")

    st.subheader("Top 3 Fixes Ranked by Recoverable Dollars")
    fix_cols = st.columns(3)
    for col, fix in zip(fix_cols, metrics["top_fixes"]):
        with col:
            st.markdown(
                f"""
                <div class="fix-card">
                    <div class="kpi-label">Fix #{fix['rank']} · {fix['share_pct']:.1f}% of total risk</div>
                    <div style="font-weight:700; font-size:1.05rem; color:#0F172A;">{fix['title']}</div>
                    <div style="font-size:1.35rem; font-weight:700; color:#5B21B6; margin:0.25rem 0;">
                        {_fmt_usd(fix['dollar_impact_usd'])}
                    </div>
                    <div style="font-size:0.84rem; color:#475569;">
                        {fix['count']} case(s) · {fix['action']}
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )

    st.write("")
    with st.expander(f"Browse / Search All {erp_count} ERP Orders (including clean orders like ORD-1002)", expanded=False):
        conn = get_connection(DB_PATH)
        try:
            all_orders_df = pd.read_sql_query(
                """
                SELECT
                    o.order_id,
                    o.customer_name,
                    o.customer_tier,
                    o.carrier_code,
                    o.erp_status,
                    o.promised_delivery_ts,
                    o.contracted_rate_usd,
                    COUNT(e.exception_id) AS exc_count
                FROM erp_orders o
                LEFT JOIN exceptions e ON e.order_id = o.order_id
                GROUP BY o.order_id
                ORDER BY o.order_id ASC
                """,
                conn,
            )
            if not all_orders_df.empty:
                order_options = all_orders_df["order_id"].tolist()
                default_ord_idx = order_options.index("ORD-1002") if "ORD-1002" in order_options else 0
                lookup_oid = st.selectbox(
                    "Search or pick any ERP order ID:",
                    options=order_options,
                    index=default_ord_idx,
                    format_func=lambda oid: (
                        f"{oid} — "
                        f"{'Clean (0 exceptions)' if int(all_orders_df.loc[all_orders_df['order_id']==oid, 'exc_count'].values[0]) == 0 else str(int(all_orders_df.loc[all_orders_df['order_id']==oid, 'exc_count'].values[0])) + ' exception(s)'}"
                    ),
                    key="clean_order_lookup",
                )
                l_row = all_orders_df[all_orders_df["order_id"] == lookup_oid].iloc[0]
                l_exc_count = int(l_row["exc_count"])
                if l_exc_count == 0:
                    st.success(f"`{lookup_oid}` ({l_row['customer_name']}, {l_row['customer_tier']}, {_carrier_label(l_row['carrier_code'])}) — **Clean: 0 exceptions** · Promised `{l_row['promised_delivery_ts']}` · Contracted {_fmt_usd(float(l_row['contracted_rate_usd']))}")
                else:
                    st.warning(f"`{lookup_oid}` ({l_row['customer_name']}, {l_row['customer_tier']}, {_carrier_label(l_row['carrier_code'])}) — **Flagged: {l_exc_count} exception(s)** (see table above).")

                l_trk = conn.execute(
                    """
                    SELECT rowid, event_id, status, event_ts, location
                    FROM tracking_events
                    WHERE order_id = ?
                    ORDER BY event_ts ASC, event_id ASC
                    """,
                    (lookup_oid,),
                ).fetchall()
                l_inv = conn.execute(
                    """
                    SELECT invoice_id, invoice_date, invoiced_raw, invoiced_currency, invoiced_usd, invoice_status
                    FROM invoices
                    WHERE order_id = ?
                    ORDER BY invoice_date ASC, invoice_id ASC
                    """,
                    (lookup_oid,),
                ).fetchall()

                lc1, lc2 = st.columns([1.4, 1.0])
                with lc1:
                    st.markdown("**Tracking Events (sorted by `event_ts`)**")
                    if l_trk:
                        rowids = [r["rowid"] for r in l_trk]
                        arrived_out_of_order = rowids != sorted(rowids)
                        # Map rowid ascending to 1..N arrival position inside raw feed.
                        arrival_rank = {rid: pos for pos, rid in enumerate(sorted(rowids), start=1)}
                        st.dataframe(
                            pd.DataFrame(
                                [
                                    {
                                        "Feed Arrival #": arrival_rank[r["rowid"]],
                                        "Event Time (UTC)": r["event_ts"],
                                        "Status": r["status"],
                                        "Location": r["location"] or "—",
                                        "Event ID": r["event_id"],
                                    }
                                    for r in l_trk
                                ]
                            ),
                            width="stretch",
                            hide_index=True,
                        )
                        if arrived_out_of_order and l_exc_count == 0:
                            st.caption("Notice **Feed Arrival #** arrived out of order — sorted safely by `event_ts`, so **no false conflict** was raised.")
                    else:
                        st.caption("No tracking events recorded.")
                with lc2:
                    st.markdown("**Billing Invoice(s)**")
                    if l_inv:
                        st.dataframe(
                            pd.DataFrame(
                                [
                                    {
                                        "Invoice ID": r["invoice_id"],
                                        "Raw Amount": f"{r['invoiced_raw']} ({r['invoiced_currency']})",
                                        "USD": f"${r['invoiced_usd']:,.2f}",
                                        "Status": r["invoice_status"],
                                    }
                                    for r in l_inv
                                ]
                            ),
                            width="stretch",
                            hide_index=True,
                        )
                    else:
                        st.caption("No invoice recorded.")
        finally:
            conn.close()

# ==============================================================================
# TAB 2: ROOT CAUSES & READY-TO-SEND EMAILS (WITH DB GROUNDING CHECKS)
# ==============================================================================
with tab_comms:
    conn = get_connection(DB_PATH)
    try:
        root_causes = generate_top3_root_causes(conn)
        dispute_email = generate_carrier_dispute_email(conn)
        customer_email = generate_customer_update_email(conn)
        dispute_check = verify_email_grounding(conn, dispute_email)
        customer_check = verify_email_grounding(conn, customer_email)
    finally:
        conn.close()

    st.subheader("Top 3 Exceptions — Plain-English Root Causes")
    st.caption("Generated directly from verified SQLite records (exact order IDs, timestamps, and invoiced vs contracted amounts).")
    for rc in root_causes:
        with st.container(border=True):
            rc_c1, rc_c2 = st.columns([4, 1])
            rc_c1.markdown(
                f"**#{rc['rank']} · `{rc['exception_id']}` — {rc['exception_type']} ({rc['subtype']})**"
            )
            rc_c2.markdown(
                f"<div style='text-align:right; font-weight:700; color:#5B21B6;'>{_fmt_usd(rc['dollar_impact_usd'])}</div>",
                unsafe_allow_html=True,
            )
            st.write(rc["narrative"])
            st.caption(
                f"Order: `{rc['order_id']}` · Promised: `{rc['promised_ts'] or 'N/A'}` · "
                f"Actual/Last: `{rc['actual_ts'] or 'N/A'}` · {rc['invoiced_vs_contracted']}"
            )

    st.divider()
    st.subheader("2 Ready-to-Send Emails (Verified Against Database)")

    e1, e2 = st.columns(2)
    with e1:
        badge = (
            '<span class="badge-pass">DB Grounding Check: PASSED</span>'
            if dispute_check["passed"]
            else '<span class="badge-fail">DB Grounding Check: FAILED</span>'
        )
        st.markdown(f"#### 1. Carrier Dispute Notice &nbsp; {badge}", unsafe_allow_html=True)
        st.text_area(
            "Copyable carrier dispute email",
            value=dispute_email["body"],
            height=340,
            key="email_dispute_box",
        )
        st.caption(
            f"Verified {len(dispute_check['checked_orders'])} order ID(s), "
            f"{len(dispute_check['checked_invoices'])} invoice ID(s), and "
            f"{len(dispute_check['checked_amounts'])} dollar figure(s) against SQLite."
        )

    with e2:
        badge2 = (
            '<span class="badge-pass">DB Grounding Check: PASSED</span>'
            if customer_check["passed"]
            else '<span class="badge-fail">DB Grounding Check: FAILED</span>'
        )
        st.markdown(f"#### 2. Customer Update &nbsp; {badge2}", unsafe_allow_html=True)
        st.text_area(
            "Copyable customer update email",
            value=customer_email["body"],
            height=340,
            key="email_customer_box",
        )
        st.caption(
            f"Verified {len(customer_check['checked_orders'])} order ID(s) and "
            f"{len(customer_check['checked_amounts'])} dollar figure(s) against SQLite."
        )

# ==============================================================================
# TAB 3: QUARANTINE TABLE & EDIT-AND-REPLAY (STRETCH)
# ==============================================================================
with tab_quarantine:
    st.subheader("Quarantined Records (Never Silently Dropped)")
    st.caption("Malformed or unreadable records are isolated with the exact failure reason. Edit and replay any open row live.")

    if quarantine_df.empty:
        st.success("No quarantined records.")
    else:
        q_show = quarantine_df[
            [
                "quarantine_id",
                "source_system",
                "record_key",
                "failure_reason",
                "status",
                "source_file",
                "ingested_at",
            ]
        ].rename(
            columns={
                "quarantine_id": "ID",
                "source_system": "System",
                "record_key": "Record Key",
                "failure_reason": "Exact Failure Reason",
                "status": "Status",
                "source_file": "Source File",
                "ingested_at": "Ingested At",
            }
        )
        st.dataframe(q_show, width="stretch", hide_index=True)

        open_q = quarantine_df[quarantine_df["status"] == "open"]
        if not open_q.empty:
            st.markdown("#### Edit & Replay a Quarantined Record")
            q_choices = open_q["quarantine_id"].tolist()
            sel_qid = st.selectbox(
                "Choose open quarantine record",
                options=q_choices,
                format_func=lambda qid: (
                    f"#{qid} — {open_q.loc[open_q['quarantine_id']==qid, 'source_system'].values[0]} "
                    f"({open_q.loc[open_q['quarantine_id']==qid, 'record_key'].values[0] or 'no key'}): "
                    f"{open_q.loc[open_q['quarantine_id']==qid, 'failure_reason'].values[0]}"
                ),
            )
            sel_qrow = open_q[open_q["quarantine_id"] == sel_qid].iloc[0]
            pretty_json = json.dumps(json.loads(sel_qrow["raw_payload"]), indent=2, ensure_ascii=False)
            edited_str = st.text_area(
                "Fix the raw JSON record below, then click Replay:",
                value=pretty_json,
                height=240,
                key=f"qedit_{sel_qid}",
            )
            if st.button("Replay Fixed Record into Pipeline", type="primary"):
                try:
                    edited_obj = json.loads(edited_str)
                except json.JSONDecodeError as exc:
                    st.error(f"Invalid JSON: {exc}")
                else:
                    conn = get_connection(DB_PATH)
                    try:
                        ok, msg = replay_quarantined_record(conn, int(sel_qid), edited_obj)
                        if ok:
                            run_reconciliation(conn)
                    finally:
                        conn.close()
                    if ok:
                        st.session_state["flash_msg"] = f"{msg} Reconciliation updated."
                        st.rerun()
                    else:
                        st.error(msg)
        else:
            st.success("Every quarantined record has been fixed and replayed!")

# ==============================================================================
# TAB 4: PIPELINE CONTROLS, SIMULATE DIRTY FEED & AUDIT LOG
# ==============================================================================
with tab_ops:
    st.subheader("Live Pipeline Controls")
    p1, p2 = st.columns(2)
    with p1:
        with st.container(border=True):
            st.markdown("**Prove Idempotency (Re-run Seed Batch)**")
            st.caption("Loads the exact same 3 raw seed files again. Expect 0 new inserts and 0 duplicate quarantine rows.")
            if st.button("Re-run Seed Ingestion Twice-Safe Check", width="stretch"):
                res = run_seed_ingestion(db_path=DB_PATH)
                summary_lines = [
                    f"- **{r.source_system}**: seen={r.rows_seen}, inserted=**{r.rows_inserted}**, "
                    f"dupes_skipped={r.duplicates_skipped}, newly_quarantined=**{r.rows_quarantined}**"
                    for r in res
                ]
                st.session_state["flash_msg"] = "Idempotent re-run completed:\n" + "\n".join(summary_lines)
                st.rerun()
    with p2:
        with st.container(border=True):
            st.markdown("**Simulate Dirty Feed (Live Demo)**")
            st.caption(
                "Pushes a new messy batch including an ERP file with **renamed columns** "
                "(`order_ref`, `promised_date`, `agreed_rate`), duplicate webhook, EUR overcharge, and corrupt rows."
            )
            if st.button("Push Simulated Dirty Feed", type="primary", width="stretch"):
                conn = get_connection(DB_PATH)
                try:
                    out = simulate_dirty_feed(conn)
                finally:
                    conn.close()
                st.session_state["flash_msg"] = (
                    f"Dirty batch `{out['batch_tag']}` ingested & reconciled! "
                    f"ERP inserted={out['erp'].rows_inserted} (mapped: `{out['erp'].schema_mappings}`), "
                    f"Tracking inserted={out['tracking'].rows_inserted}, "
                    f"Invoices inserted={out['invoices'].rows_inserted}. "
                    f"Total exceptions now: {out['total_exceptions']}."
                )
                st.rerun()

    st.subheader("Recent Ingestion Runs")
    if not runs_df.empty:
        st.dataframe(
            runs_df[
                [
                    "run_id",
                    "source_system",
                    "source_file",
                    "rows_seen",
                    "rows_inserted",
                    "duplicates_skipped",
                    "rows_quarantined",
                    "schema_mappings",
                    "ran_at",
                ]
            ],
            width="stretch",
            hide_index=True,
        )

    st.subheader("Exception Workflow Audit Log")
    if audit_df.empty:
        st.info("No workflow actions recorded yet. Open any exception on Tab 1 and click Approve Dispute / Mark Resolved / Escalate.")
    else:
        st.dataframe(audit_df, width="stretch", hide_index=True)
