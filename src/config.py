"""Configuration, deterministic business rules, and reference tables."""

from decimal import Decimal
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_RAW_DIR = BASE_DIR / "data" / "raw"
DB_PATH = BASE_DIR / "data" / "swiftship.db"

# Fixed snapshot timestamp so SLA breaches and stalled shipments are 100% reproducible.
AS_OF_UTC = "2026-12-30T07:00:00Z"

# Fixed FX conversion rates to USD (kept in code for exact, auditable math).
FX_RATES_TO_USD: dict[str, Decimal] = {
    "USD": Decimal("1.00"),
    "EUR": Decimal("1.08"),
    "GBP": Decimal("1.26"),
    "INR": Decimal("0.012"),
    "CAD": Decimal("0.73"),
}

# Currency symbols mapped to ISO codes.
CURRENCY_SYMBOLS: dict[str, str] = {
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "₹": "INR",
    "CA$": "CAD",
    "C$": "CAD",
}

# Canonical carrier codes and human-readable names.
CARRIER_NAMES: dict[str, str] = {
    "APEX": "Apex Freight",
    "VECT": "Vector Express",
    "NORTH": "NorthStar Cargo",
    "METRO": "MetroParcel",
}

# Known carrier aliases seen across messy exports.
CARRIER_ALIASES: dict[str, str] = {
    "APEX": "APEX",
    "APEX FREIGHT": "APEX",
    "APEX_FRT": "APEX",
    "APX": "APEX",
    "VECT": "VECT",
    "VECTOR": "VECT",
    "VECTOR EXPRESS": "VECT",
    "VEX": "VECT",
    "NORTH": "NORTH",
    "NORTHSTAR": "NORTH",
    "NORTHSTAR CARGO": "NORTH",
    "NSC": "NORTH",
    "METRO": "METRO",
    "METROPARCEL": "METRO",
    "METRO PARCEL": "METRO",
    "MPR": "METRO",
}

VALID_TIERS = {"Enterprise", "Standard"}
VALID_ERP_STATUSES = {"Open", "Shipped", "Delivered", "Cancelled"}
VALID_TRACKING_STATUSES = {
    "PickedUp",
    "InTransit",
    "Delayed",
    "OutForDelivery",
    "Delivered",
}

# Billing overcharge rounding tolerance: greater of $1.00 or 1.0% of contracted rate.
BILLING_TOLERANCE_ABS_USD = Decimal("1.00")
BILLING_TOLERANCE_PCT = Decimal("0.01")

# SLA breach penalties (exact deterministic rules).
SLA_ENTERPRISE_PCT = Decimal("0.15")
SLA_ENTERPRISE_MIN_USD = Decimal("150.00")
SLA_STANDARD_PCT = Decimal("0.05")
SLA_STANDARD_MIN_USD = Decimal("40.00")

# Stalled shipment threshold and expedite/recovery reserve cost.
STALLED_HOURS_THRESHOLD = 48.0
STALL_ENTERPRISE_BASE_USD = Decimal("250.00")
STALL_ENTERPRISE_PCT = Decimal("0.02")
STALL_ENTERPRISE_CAP_USD = Decimal("600.00")
STALL_STANDARD_BASE_USD = Decimal("95.00")
STALL_STANDARD_PCT = Decimal("0.01")
STALL_STANDARD_CAP_USD = Decimal("250.00")

# Orphan and conflict reserve/claim costs.
ORPHAN_TRACKING_COST_USD = Decimal("120.00")
STATUS_CONFLICT_POST_DELIVERY_USD = Decimal("180.00")
STATUS_CONFLICT_CANCELLED_MIN_USD = Decimal("150.00")

# Column alias map so messy feeds with renamed columns still ingest cleanly and transparently.
ERP_COLUMN_ALIASES: dict[str, str] = {
    "order_id": "order_id",
    "order_ref": "order_id",
    "shipment_id": "order_id",
    "erp_order_id": "order_id",
    "customer_name": "customer_name",
    "client": "customer_name",
    "customer": "customer_name",
    "customer_tier": "customer_tier",
    "tier": "customer_tier",
    "account_tier": "customer_tier",
    "carrier_code": "carrier_code",
    "carrier": "carrier_code",
    "carrier_name": "carrier_code",
    "order_date": "order_date",
    "created_date": "order_date",
    "promised_delivery_date": "promised_delivery_date",
    "promised_date": "promised_delivery_date",
    "sla_due_date": "promised_delivery_date",
    "order_value": "order_value",
    "value": "order_value",
    "order_amount": "order_value",
    "contracted_rate": "contracted_rate",
    "freight_rate": "contracted_rate",
    "agreed_rate": "contracted_rate",
    "currency": "currency",
    "erp_status": "erp_status",
    "status": "erp_status",
}

INVOICE_COLUMN_ALIASES: dict[str, str] = {
    "invoice_id": "invoice_id",
    "inv_id": "invoice_id",
    "bill_id": "invoice_id",
    "order_id": "order_id",
    "order_ref": "order_id",
    "carrier_code": "carrier_code",
    "carrier": "carrier_code",
    "invoice_date": "invoice_date",
    "billed_date": "invoice_date",
    "invoiced_amount": "invoiced_amount",
    "amount": "invoiced_amount",
    "charge_amount": "invoiced_amount",
    "currency": "currency",
    "invoice_status": "invoice_status",
    "status": "invoice_status",
    "notes": "notes",
}

# Canonical exception type labels.
EXC_SLA_BREACH = "SLA breach"
EXC_BILLING_OVERCHARGE = "Billing overcharge"
EXC_STALLED = "Stalled shipment"
EXC_ORPHAN_CONFLICT = "Orphan or conflict"

ALL_EXCEPTION_TYPES = [
    EXC_SLA_BREACH,
    EXC_BILLING_OVERCHARGE,
    EXC_STALLED,
    EXC_ORPHAN_CONFLICT,
]
