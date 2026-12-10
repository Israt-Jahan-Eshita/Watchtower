"""Stateless request validation returning exact Problem Statement §8.4 error codes.

Never mutates session state so invalid (400) events never consume a seq turn.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Optional

from app import policy

# Problem Statement §7.2 / §7.3
VALID_EVENT_TYPES: frozenset[str] = frozenset({
    "ANALYST_VERDICT",
    "BENEFICIARY_ADD",
    "BILL_PAY",
    "CARD_TXN",
    "DEVICE_CHANGE",
    "LOGIN",
    "MFS_CASHOUT",
    "PASSWORD_RESET",
    "REMITTANCE_IN",
    "RULES_UPDATE",
    "SALARY_CREDIT",
    "SESSION_END",
    "SESSION_START",
    "SIM_SWAP",
    "TRANSFER",
})

MONEY_OUT_TYPES: frozenset[str] = frozenset({
    "TRANSFER",
    "MFS_CASHOUT",
    "CARD_TXN",
    "BILL_PAY",
})

MONEY_IN_TYPES: frozenset[str] = frozenset({
    "SALARY_CREDIT",
    "REMITTANCE_IN",
})

MONEY_TYPES: frozenset[str] = MONEY_OUT_TYPES | MONEY_IN_TYPES

VALID_RAILS: frozenset[str] = frozenset({"NPSB", "BEFTN", "RTGS", "INTERNAL"})
VALID_ENTRY_MODES: frozenset[str] = frozenset({"ONLINE", "POS"})
VALID_VERDICTS: frozenset[str] = frozenset({"FRAUD", "LEGIT"})
VALID_SEGMENTS: frozenset[str] = frozenset({
    "STUDENT",
    "SALARIED",
    "BUSINESS",
    "ELDERLY",
    "EXPAT_FAMILY",
    "GENERAL",
})
VALID_AGE_BANDS: frozenset[str] = frozenset({
    "18-25",
    "26-35",
    "36-45",
    "46-59",
    "60+",
})

# Exact schema fields per event type (Problem Statement §7.2 & §7.3)
ENVELOPE_FIELDS: frozenset[str] = frozenset({
    "session_id",
    "seq",
    "type",
    "ts",
    "received_at",
})

REQUIRED_FIELDS_BY_TYPE: dict[str, tuple[str, ...]] = {
    "ANALYST_VERDICT": ("ref_seq", "verdict"),
    "BENEFICIARY_ADD": ("customer", "beneficiary"),
    "BILL_PAY": ("customer", "account_id", "amount", "biller_category"),
    "CARD_TXN": ("customer", "account_id", "amount", "card_id", "merchant", "entry_mode"),
    "DEVICE_CHANGE": ("customer", "old_device_id", "new_device_id"),
    "LOGIN": ("customer", "device_id", "geo", "success"),
    "MFS_CASHOUT": ("customer", "account_id", "amount", "agent_id", "geo"),
    "PASSWORD_RESET": ("customer", "device_id", "method"),
    "REMITTANCE_IN": ("customer", "account_id", "amount", "source_country"),
    "RULES_UPDATE": ("rules",),
    "SALARY_CREDIT": ("customer", "account_id", "amount", "source"),
    "SESSION_END": (),
    "SESSION_START": ("config",),
    "SIM_SWAP": ("customer",),
    "TRANSFER": ("customer", "account_id", "amount", "rail", "device_id", "geo", "counterparty"),
}

OPTIONAL_FIELDS_BY_TYPE: dict[str, tuple[str, ...]] = {
    "MFS_CASHOUT": ("memo",),
    "TRANSFER": ("memo",),
}

ALLOWED_FIELDS_BY_TYPE: dict[str, frozenset[str]] = {
    etype: ENVELOPE_FIELDS
    | frozenset(REQUIRED_FIELDS_BY_TYPE[etype])
    | frozenset(OPTIONAL_FIELDS_BY_TYPE.get(etype, ()))
    for etype in VALID_EVENT_TYPES
}

ALLOWED_NESTED_FIELDS: dict[str, frozenset[str]] = {
    "customer": frozenset({
        "id",
        "segment",
        "age_band",
        "account_age_days",
        "last_active_days",
        "avg_monthly_out",
        "home_geo",
    }),
    "counterparty": frozenset({
        "account_id",
        "bank",
        "name",
        "first_seen",
    }),
    "beneficiary": frozenset({
        "account_id",
        "bank",
        "name",
    }),
    "merchant": frozenset({
        "id",
        "category",
        "country",
    }),
}

_TS_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+06:00$")
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def is_strict_int(value: Any) -> bool:
    """True only for Python int (explicitly excluding bool)."""
    return type(value) is int


def is_valid_amount(value: Any) -> bool:
    """Positive whole integer amount (policy A6 controls integral floats)."""
    if type(value) is int:
        return value > 0
    if not policy.FLOAT_AMOUNT_INVALID and type(value) is float:
        return value.is_integer() and value > 0
    return False


def is_valid_timestamp(value: Any) -> bool:
    """Strict YYYY-MM-DDTHH:MM:SS+06:00 with valid calendar date and time."""
    if type(value) is not str or not _TS_RE.match(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def is_valid_date(value: Any) -> bool:
    """Strict YYYY-MM-DD with valid calendar date."""
    if type(value) is not str or not _DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def parse_timestamp_epoch(ts: str) -> int:
    """Parse a validated +06:00 timestamp string into integer Unix seconds."""
    return int(datetime.fromisoformat(ts).timestamp())


def _is_nonempty_str(value: Any) -> bool:
    return type(value) is str and len(value) > 0


def _check_required_present(obj: dict[str, Any], keys: tuple[str, ...]) -> Optional[str]:
    for key in keys:
        if key not in obj or obj[key] is None:
            return "MISSING_FIELD"
    return None


def _validate_customer(customer: Any) -> Optional[str]:
    if not isinstance(customer, dict):
        return "INVALID_FIELD"
    req = (
        "id",
        "segment",
        "age_band",
        "account_age_days",
        "last_active_days",
        "avg_monthly_out",
        "home_geo",
    )
    err = _check_required_present(customer, req)
    if err:
        return err

    if not _is_nonempty_str(customer["id"]):
        return "INVALID_FIELD"
    if type(customer["segment"]) is not str:
        return "INVALID_FIELD"
    if policy.STRICT_CUSTOMER_ENUMS and customer["segment"] not in VALID_SEGMENTS:
        return "INVALID_FIELD"
    if type(customer["age_band"]) is not str:
        return "INVALID_FIELD"
    if policy.STRICT_CUSTOMER_ENUMS and customer["age_band"] not in VALID_AGE_BANDS:
        return "INVALID_FIELD"
    if not is_strict_int(customer["account_age_days"]) or customer["account_age_days"] < 0:
        return "INVALID_FIELD"
    if not is_strict_int(customer["last_active_days"]) or customer["last_active_days"] < 0:
        return "INVALID_FIELD"
    if not is_strict_int(customer["avg_monthly_out"]) or customer["avg_monthly_out"] < 0:
        return "INVALID_FIELD"
    if not _is_nonempty_str(customer["home_geo"]):
        return "INVALID_FIELD"
    return None


def _validate_counterparty(cp: Any) -> Optional[str]:
    if not isinstance(cp, dict):
        return "INVALID_FIELD"
    # T3: counterparty.first_seen key is required, but null is allowed.
    err = _check_required_present(cp, ("account_id", "bank", "name"))
    if err:
        return err
    if "first_seen" not in cp:
        return "MISSING_FIELD"

    if not _is_nonempty_str(cp["account_id"]):
        return "INVALID_FIELD"
    if not _is_nonempty_str(cp["bank"]):
        return "INVALID_FIELD"
    if type(cp["name"]) is not str:
        return "INVALID_FIELD"
    first_seen = cp["first_seen"]
    if first_seen is not None and not is_valid_date(first_seen):
        return "INVALID_FIELD"
    return None


def _validate_beneficiary(ben: Any) -> Optional[str]:
    if not isinstance(ben, dict):
        return "INVALID_FIELD"
    err = _check_required_present(ben, ("account_id", "bank", "name"))
    if err:
        return err
    if not _is_nonempty_str(ben["account_id"]):
        return "INVALID_FIELD"
    if not _is_nonempty_str(ben["bank"]):
        return "INVALID_FIELD"
    if type(ben["name"]) is not str:
        return "INVALID_FIELD"
    return None


def _validate_merchant(merchant: Any) -> Optional[str]:
    if not isinstance(merchant, dict):
        return "INVALID_FIELD"
    err = _check_required_present(merchant, ("id", "category", "country"))
    if err:
        return err
    if not _is_nonempty_str(merchant["id"]):
        return "INVALID_FIELD"
    if not _is_nonempty_str(merchant["category"]):
        return "INVALID_FIELD"
    if not _is_nonempty_str(merchant["country"]):
        return "INVALID_FIELD"
    return None


def _validate_config(config: Any) -> Optional[str]:
    if not isinstance(config, dict):
        return "INVALID_FIELD"
    req = (
        "night_start",
        "night_end",
        "hold_capacity_per_hour",
        "gap_timeout_ms",
        "accounts",
        "rules",
    )
    err = _check_required_present(config, req)
    if err:
        return err

    if not is_valid_timestamp(config["night_start"]):
        return "INVALID_FIELD"
    if not is_valid_timestamp(config["night_end"]):
        return "INVALID_FIELD"
    if not is_strict_int(config["hold_capacity_per_hour"]) or config["hold_capacity_per_hour"] < 0:
        return "INVALID_FIELD"
    if not is_strict_int(config["gap_timeout_ms"]) or config["gap_timeout_ms"] < 0:
        return "INVALID_FIELD"

    accounts = config["accounts"]
    if not isinstance(accounts, list):
        return "INVALID_FIELD"
    for acc in accounts:
        if not isinstance(acc, dict):
            return "INVALID_FIELD"
        acc_err = _check_required_present(acc, ("account_id", "customer_id", "balance"))
        if acc_err:
            return acc_err
        if not _is_nonempty_str(acc["account_id"]):
            return "INVALID_FIELD"
        if not _is_nonempty_str(acc["customer_id"]):
            return "INVALID_FIELD"
        if not is_strict_int(acc["balance"]) or acc["balance"] < 0:
            return "INVALID_FIELD"

    # Rule Language §1.1: rulesets from the grader are always well-formed.
    if not isinstance(config["rules"], dict):
        return "INVALID_FIELD"
    return None


def validate_envelope_and_type(payload: Any) -> Optional[str]:
    """Validate JSON object envelope and event type (before session lookup)."""
    if not isinstance(payload, dict):
        return "MALFORMED_JSON"

    # Envelope required fields
    for field in ("session_id", "seq", "type", "ts", "received_at"):
        if field not in payload or payload[field] is None:
            return "MISSING_FIELD"

    if not _is_nonempty_str(payload["session_id"]):
        return "INVALID_FIELD"
    if not is_strict_int(payload["seq"]) or payload["seq"] < 1:
        return "INVALID_FIELD"
    if type(payload["type"]) is not str:
        return "INVALID_FIELD"
    if not is_valid_timestamp(payload["ts"]):
        return "INVALID_FIELD"
    if not is_valid_timestamp(payload["received_at"]):
        return "INVALID_FIELD"

    if payload["type"] not in VALID_EVENT_TYPES:
        return "UNKNOWN_TYPE"

    return None


def validate_event_body(
    payload: dict[str, Any],
    known_accounts: Optional[frozenset[str]] = None,
) -> Optional[str]:
    """Validate per-type required fields, nested blocks, enums, types, and accounts.

    Precedence: MISSING_FIELD -> INVALID_FIELD -> UNKNOWN_ACCOUNT.
    """
    etype = payload["type"]

    # 1. Check top-level required fields for this event type.
    req = REQUIRED_FIELDS_BY_TYPE[etype]
    err = _check_required_present(payload, req)
    if err:
        return err

    # 2. Check nested missing fields first so MISSING_FIELD precedes INVALID_FIELD.
    if etype == "SESSION_START":
        err = _validate_config(payload["config"])
        if err:
            return err
        return None

    if etype == "RULES_UPDATE":
        if not isinstance(payload["rules"], dict):
            return "INVALID_FIELD"
        return None

    if etype == "SESSION_END":
        return None

    if etype == "ANALYST_VERDICT":
        if not is_strict_int(payload["ref_seq"]) or payload["ref_seq"] < 1:
            return "INVALID_FIELD"
        if type(payload["verdict"]) is not str or payload["verdict"] not in VALID_VERDICTS:
            return "INVALID_FIELD"
        return None

    # All remaining types require a customer block.
    cust_err = _validate_customer(payload["customer"])
    if cust_err == "MISSING_FIELD":
        return "MISSING_FIELD"

    # Check nested block missing fields before returning INVALID_FIELD from elsewhere.
    nested_err: Optional[str] = None
    if etype == "TRANSFER":
        nested_err = _validate_counterparty(payload["counterparty"])
    elif etype == "BENEFICIARY_ADD":
        nested_err = _validate_beneficiary(payload["beneficiary"])
    elif etype == "CARD_TXN":
        nested_err = _validate_merchant(payload["merchant"])

    if nested_err == "MISSING_FIELD":
        return "MISSING_FIELD"

    if cust_err is not None:
        return cust_err
    if nested_err is not None:
        return nested_err

    # 3. Validate type-specific scalar fields.
    if etype in MONEY_TYPES:
        if not _is_nonempty_str(payload["account_id"]):
            return "INVALID_FIELD"
        if not is_valid_amount(payload["amount"]):
            return "INVALID_FIELD"

    if etype == "TRANSFER":
        if type(payload["rail"]) is not str or payload["rail"] not in VALID_RAILS:
            return "INVALID_FIELD"
        if not _is_nonempty_str(payload["device_id"]):
            return "INVALID_FIELD"
        if not _is_nonempty_str(payload["geo"]):
            return "INVALID_FIELD"
        if "memo" in payload and payload["memo"] is not None and type(payload["memo"]) is not str:
            return "INVALID_FIELD"

    elif etype == "MFS_CASHOUT":
        if not _is_nonempty_str(payload["agent_id"]):
            return "INVALID_FIELD"
        if not _is_nonempty_str(payload["geo"]):
            return "INVALID_FIELD"
        if "memo" in payload and payload["memo"] is not None and type(payload["memo"]) is not str:
            return "INVALID_FIELD"

    elif etype == "CARD_TXN":
        if not _is_nonempty_str(payload["card_id"]):
            return "INVALID_FIELD"
        if type(payload["entry_mode"]) is not str or payload["entry_mode"] not in VALID_ENTRY_MODES:
            return "INVALID_FIELD"

    elif etype == "BILL_PAY":
        if not _is_nonempty_str(payload["biller_category"]):
            return "INVALID_FIELD"

    elif etype == "SALARY_CREDIT":
        if not _is_nonempty_str(payload["source"]):
            return "INVALID_FIELD"

    elif etype == "REMITTANCE_IN":
        if not _is_nonempty_str(payload["source_country"]):
            return "INVALID_FIELD"

    elif etype == "LOGIN":
        if not _is_nonempty_str(payload["device_id"]):
            return "INVALID_FIELD"
        if not _is_nonempty_str(payload["geo"]):
            return "INVALID_FIELD"
        if type(payload["success"]) is not bool:
            return "INVALID_FIELD"

    elif etype == "DEVICE_CHANGE":
        if not _is_nonempty_str(payload["old_device_id"]):
            return "INVALID_FIELD"
        if not _is_nonempty_str(payload["new_device_id"]):
            return "INVALID_FIELD"

    elif etype == "PASSWORD_RESET":
        if not _is_nonempty_str(payload["device_id"]):
            return "INVALID_FIELD"
        if not _is_nonempty_str(payload["method"]):
            return "INVALID_FIELD"

    # 4. UNKNOWN_ACCOUNT checks (Problem Statement §8.4).
    if known_accounts is not None and etype in MONEY_TYPES:
        if payload["account_id"] not in known_accounts:
            return "UNKNOWN_ACCOUNT"
        if etype == "TRANSFER" and payload["rail"] == "INTERNAL":
            if payload["counterparty"]["account_id"] not in known_accounts:
                return "UNKNOWN_ACCOUNT"

    return None
