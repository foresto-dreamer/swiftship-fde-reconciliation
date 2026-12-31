# SwiftShip Logistics — Operations Handover Pack

**Prepared for:** VP of Operations, SwiftShip Logistics  
**Snapshot Date:** December 30, 2026  
**Scope:** Automated reconciliation of ERP orders, carrier tracking updates, and carrier billing invoices

---

## 1. Diagnosis: Where the Money Is Going

We checked all the three exports and found $17,519.60 at risk right now because ERP orders, carrier tracking , and billing are not matching , so late deliveries and wrong bills go unnoticed. There are 29 flagged exceptions in total. Apex Freight and Vector Express account for $16,299.98 of it- and just the top 3 fixes cover $12,249.23, or 70%!

**Verified database figures (snapshot `2026-12-30T07:00:00Z`):**
- **Total dollars at risk:** **$17,519.60** across **29 flagged exceptions**
- **Monthly savings opportunity:** **$12,249.23** (70.0% of total risk) comes from just the **top 3 fixes**:
  1. **Apex Freight — SLA breach:** **$4,358.53** (4 cases, 24.9% of total risk)
  2. **Vector Express — SLA breach:** **$4,025.13** (4 cases, 23.0% of total risk)
  3. **Apex Freight — Billing overcharge:** **$3,865.57** (4 cases: $1,420.00 + $1,185.00 rate overcharges, $776.67 + $483.90 duplicate invoices; 22.1% of total risk)

**Breakdown by problem type:**
- SLA breaches (late or overdue): **10 cases — $8,584.56** (17.2% of 58 non-cancelled orders)
- Billing overcharges (above contracted rate, duplicate, or cancelled order billed): **7 cases — $5,311.04**
- Orphan records & status conflicts: **6 cases — $2,103.87**
- Stalled shipments (no scan for 48+ hours in transit): **6 cases — $1,520.13**

**Breakdown by carrier:**
- Apex Freight: **12 cases — $9,939.57**
- Vector Express: **10 cases — $6,360.41**
- NorthStar Cargo: **6 cases — $1,039.62**
- MetroParcel: **1 case — $180.00**

---

## 2. Day 1 vs. Next 30 Days

Today your team can identify the duplicates, bad rows, late orders, and overcharges using the dashboard. In Weeks 2-4 , once we get access from IT , we can automate alerts instead of uploading the files manually.

### What Works Today (Day 1)
- Automated ingestion of ERP, tracking, and billing exports with safe duplicate handling (re-loading the same file adds 0 duplicates)
- Quarantine queue holding unreadable rows (**10 open rows** currently — zero silently dropped)
- Exact dollar-impact dashboard filtered by carrier, customer tier, and exception type
- Side-by-side record lookup, dispute tracking (`Approve Dispute`, `Mark Resolved`, `Escalate`), and 2 ready-to-send emails checked against the database

### What Needs SwiftShip IT / ERP Access (Weeks 2–4)
- Week 2 :Connect directly to ERP so no one uploads CSVs by hand
- Week 3 :Get live carrier updates and stop the cancelled orders from shipping or billing
- Week 4 :Add team login + email/Slack alerts and efficiently hold bad invoices before they go out for payment.

---

## 3. Operations Runbook (No Engineering Needed)

### Scenario A: A Carrier Tracking Feed Goes Down
1. Check the last update time in the Pipeline & Audit Log tab.
2. Inform the carrier through call/message .
3. Check which Enterprise customers are due soon and inform them early . 
4. Upload the missed file when it's back (nothing will break if duplicates are there)

### Scenario B: Quarantined Records Pile Up (> 15 Open Rows)
1. Open the `Quarantine & Replay` tab and group errors mentally by failure reason (missing carrier, bad date, unknown currency).
2. Read and know the cause of failure for each row.
3. Fix small typos and click Replay.
4. If there are a lot of rows which are failing in similar manner, send one sample to IT instead of fixing 20 rows manually.
5. Check that the count went back down.

---

## 4. 30-Day KPIs That Prove the Money Is Coming Back

Review these 5 numbers every week starting against today's Day 1 baseline - if they are moving toward the target column, money is surely coming back .

| KPI | Day 1 Baseline | 30-Day Target | Why It Matters |
| :--- | ---: | ---: | :--- |
| Monthly `$` at risk | **$17,519.60** | **< $7,000** | Shows net leakage shrinking month over month |
| SLA breach rate | **17.2%** | **< 8.0%** | Protects Enterprise renewals and reduces penalties |
| Billing overcharges recovered / blocked | **$5,311.04** flagged | **≥ 85% recovered/held** | Direct cash back to SwiftShip before payment leaves |
| Quarantined records open > 48h | **10** open today | **0** > 48h old | Ensures no broken record goes unnoticed |
| Stalled shipments (> 48h silent) | **6** active | **≤ 2** active | Catches lost freight before customers call to complain |
