"""Strict parsers for mixed dates, currencies, carriers, and statuses."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from src.config import (
    CARRIER_ALIASES,
    CURRENCY_SYMBOLS,
    FX_RATES_TO_USD,
    VALID_ERP_STATUSES,
    VALID_TIERS,
    VALID_TRACKING_STATUSES,
)


def money(value: Decimal | float | int | str) -> Decimal:
    """Quantize a numeric value to 2 decimal places using half-up rounding."""
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def parse_timestamp(raw: object, end_of_day_if_date_only: bool = False) -> str:
    """Parse mixed date/datetime strings into canonical ISO-8601 UTC (YYYY-MM-DDTHH:MM:SSZ).

    Supported formats:
      - ISO-8601 UTC or offset: 2026-12-20T14:30:00Z, 2026-12-20T14:30:00+00:00
      - ISO date-time without Z: 2026-12-20 14:30:00
      - ISO date only: 2026-12-20
      - UK/India DD/MM/YYYY (with optional HH:MM[:SS])
      - DD-Mon-YYYY (e.g. 20-Dec-2026)
      - DD-MM-YYYY
    """
    if raw is None:
        raise ValueError("Missing date/timestamp value")
    text = str(raw).strip()
    if not text:
        raise ValueError("Blank date/timestamp value")

    # 1. ISO-8601 timestamps with Z or timezone offset.
    if "T" in text:
        iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso_candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError as exc:
            raise ValueError(f"Unparseable ISO timestamp: '{text}'") from exc

    formats_with_time = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
    ]
    for fmt in formats_with_time:
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue

    formats_date_only = [
        "%Y-%m-%d",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%d-%b-%Y",
        "%d %b %Y",
    ]
    for fmt in formats_date_only:
        try:
            dt = datetime.strptime(text, fmt)
            if end_of_day_if_date_only:
                dt = dt.replace(hour=23, minute=59, second=59, tzinfo=timezone.utc)
            else:
                dt = dt.replace(hour=0, minute=0, second=0, tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue

    raise ValueError(f"Unrecognized date format: '{text}'")


def parse_iso_dt(iso_str: str) -> datetime:
    """Parse canonical ISO-8601 UTC string back to an aware datetime."""
    cleaned = iso_str[:-1] + "+00:00" if iso_str.endswith("Z") else iso_str
    return datetime.fromisoformat(cleaned).astimezone(timezone.utc)


def parse_money_to_usd(
    raw_amount: object,
    raw_currency: object | None = None,
    allow_negative: bool = False,
) -> tuple[Decimal, str, Decimal]:
    """Parse a messy monetary value and optional currency column into USD.

    Returns (original_amount, canonical_currency, usd_amount).
    Examples handled:
      - "$1,250.50" -> (1250.50, "USD", 1250.50)
      - "EUR 380.00" -> (380.00, "EUR", 410.40)
      - "€380,00" -> (380.00, "EUR", 410.40)
      - "₹24,500.00" -> (24500.00, "INR", 294.00)
      - "420.50" with raw_currency="GBP" -> (420.50, "GBP", 529.83)
    """
    if raw_amount is None:
        raise ValueError("Missing monetary amount")
    text = str(raw_amount).strip()
    if not text:
        raise ValueError("Blank monetary amount")

    detected_currency: str | None = None

    # Check multi-char symbols before single-char symbols.
    for sym in sorted(CURRENCY_SYMBOLS.keys(), key=len, reverse=True):
        if sym in text:
            detected_currency = CURRENCY_SYMBOLS[sym]
            text = text.replace(sym, " ").strip()
            break

    # Check leading/trailing 3-letter ISO currency code.
    code_match = re.match(r"^([A-Za-z]{3})\s+(.+)$", text)
    if code_match:
        detected_currency = code_match.group(1).upper()
        text = code_match.group(2).strip()
    else:
        trailing_match = re.match(r"^(.+?)\s+([A-Za-z]{3})$", text)
        if trailing_match:
            detected_currency = trailing_match.group(2).upper()
            text = trailing_match.group(1).strip()

    # Fallback to explicit currency column.
    col_currency = str(raw_currency).strip().upper() if raw_currency else ""
    if detected_currency and col_currency and detected_currency != col_currency:
        raise ValueError(
            f"Conflicting currencies: amount has '{detected_currency}' but currency column has '{col_currency}'"
        )
    currency = detected_currency or col_currency or "USD"

    if currency not in FX_RATES_TO_USD:
        raise ValueError(f"Unsupported currency code: '{currency}'")

    # Handle European decimal comma format (e.g. "380,00" or "1.250,50").
    num_text = text.replace(" ", "")
    if "," in num_text and "." in num_text:
        if num_text.rfind(",") > num_text.rfind("."):
            num_text = num_text.replace(".", "").replace(",", ".")
        else:
            num_text = num_text.replace(",", "")
    elif "," in num_text:
        if re.match(r"^-?\d+,\d{1,2}$", num_text):
            num_text = num_text.replace(",", ".")
        else:
            num_text = num_text.replace(",", "")

    try:
        amount = Decimal(num_text)
    except InvalidOperation as exc:
        raise ValueError(f"Non-numeric monetary amount: '{raw_amount}'") from exc

    if not allow_negative and amount <= Decimal("0"):
        raise ValueError(f"Monetary amount must be positive, got '{raw_amount}'")

    orig_quant = money(amount)
    usd_quant = money(amount * FX_RATES_TO_USD[currency])
    return orig_quant, currency, usd_quant


def parse_carrier(raw: object) -> str:
    """Normalize carrier code/name to canonical code."""
    if raw is None:
        raise ValueError("Missing carrier code")
    text = str(raw).strip().upper()
    if not text:
        raise ValueError("Blank carrier code")
    if text not in CARRIER_ALIASES:
        raise ValueError(f"Unknown carrier code: '{raw}'")
    return CARRIER_ALIASES[text]


def parse_tier(raw: object) -> str:
    """Normalize customer tier to 'Enterprise' or 'Standard'."""
    if raw is None:
        raise ValueError("Missing customer tier")
    text = str(raw).strip().title()
    if text not in VALID_TIERS:
        raise ValueError(f"Invalid customer tier: '{raw}' (expected Enterprise or Standard)")
    return text


def parse_erp_status(raw: object) -> str:
    """Normalize ERP order status."""
    if raw is None:
        raise ValueError("Missing ERP status")
    text = str(raw).strip().title()
    # Normalize alternate spelling.
    if text == "Canceled":
        text = "Cancelled"
    if text not in VALID_ERP_STATUSES:
        raise ValueError(f"Invalid ERP status: '{raw}'")
    return text


def parse_tracking_status(raw: object) -> str:
    """Normalize carrier webhook tracking status."""
    if raw is None:
        raise ValueError("Missing tracking status")
    key = re.sub(r"[\s_\-]+", "", str(raw).strip()).lower()
    mapping = {s.lower(): s for s in VALID_TRACKING_STATUSES}
    if key not in mapping:
        raise ValueError(f"Unknown tracking status: '{raw}'")
    return mapping[key]
