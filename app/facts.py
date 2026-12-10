"""Event field lookup (event.<path>) and built-in fact computation.

Rule Language §1.5 and §2.
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

from app import policy
from app.validation import (
    ALLOWED_FIELDS_BY_TYPE,
    ALLOWED_NESTED_FIELDS,
    MONEY_OUT_TYPES,
)

if TYPE_CHECKING:
    from app.history import EventHistory
    from app.ledger import Ledger

GEO_MONEY_OUT_TYPES: frozenset[str] = frozenset({"TRANSFER", "MFS_CASHOUT"})

BUILTIN_FACT_NAMES: frozenset[str] = frozenset({
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
})


def get_event_field(event: dict[str, Any], path: str) -> Any:
    """Resolve an event field path (with or without leading 'event.').

    Rule Language §1.5:
    - Absent or null -> None (missing).
    - Empty string "" -> "" (present).
    - Array elements cannot be addressed.
    - Respects policy.READ_UNLISTED_FIELDS (A9 / Problem Statement §7.2).
    """
    clean_path = path[6:] if path.startswith("event.") else path
    if not clean_path:
        return None

    parts = clean_path.split(".")
    top = parts[0]

    if not policy.READ_UNLISTED_FIELDS:
        etype = event.get("type")
        if type(etype) is not str:
            return None
        allowed_top = ALLOWED_FIELDS_BY_TYPE.get(etype)
        if allowed_top is None or top not in allowed_top:
            return None
        if len(parts) > 1:
            allowed_nested = ALLOWED_NESTED_FIELDS.get(top)
            if allowed_nested is None or len(parts) != 2 or parts[1] not in allowed_nested:
                return None

    cur: Any = event
    for part in parts:
        if not isinstance(cur, dict):
            return None
        if part not in cur:
            return None
        cur = cur[part]
        if cur is None:
            return None

    # Disallow addressing raw dicts/lists as scalar fact values?
    # Rule Language §1.5 says array elements cannot be addressed; leaf facts are scalars.
    if isinstance(cur, (dict, list)):
        return None
    return cur


def compute_builtin_fact(
    name: str,
    event: dict[str, Any],
    ts_epoch: int,
    ledger: Ledger,
    history: EventHistory,
) -> Any:
    """Compute one built-in fact for the current event (Rule Language §1.5)."""
    etype = event.get("type")

    if name == "account.balance":
        if etype not in MONEY_OUT_TYPES:
            return None
        return ledger.available(event["account_id"])

    if name == "txn.hour":
        if etype not in MONEY_OUT_TYPES:
            return None
        # ts is validated YYYY-MM-DDTHH:MM:SS+06:00 (already Dhaka clock).
        return int(event["ts"][11:13])

    if name == "txn.geo_is_home":
        if etype not in GEO_MONEY_OUT_TYPES:
            return None
        return event["geo"] == event["customer"]["home_geo"]

    if name == "txn.amount_pct_of_monthly_avg":
        if etype not in MONEY_OUT_TYPES:
            return None
        avg_out = event["customer"]["avg_monthly_out"]
        # Integer floor division (T7, Rule Language §1.5).
        return (event["amount"] * 100) // max(1, avg_out)

    if name == "counterparty.is_new":
        if etype != "TRANSFER":
            return None
        return event["counterparty"]["first_seen"] is None

    if name == "counterparty.first_seen_days":
        if etype != "TRANSFER":
            return None
        first_seen = event["counterparty"]["first_seen"]
        if first_seen is None:
            return None
        # Calendar days on Dhaka clock (T24, T40).
        event_date = date.fromisoformat(event["ts"][:10])
        first_date = date.fromisoformat(first_seen)
        return (event_date - first_date).days

    if name == "counterparty.confirmed_fraud":
        if etype != "TRANSFER":
            return None
        # T35: false (not missing) on TRANSFER when not confirmed.
        return ledger.is_confirmed_fraud(event["counterparty"]["account_id"])

    if name == "counterparty.mins_since_beneficiary_add":
        if etype != "TRANSFER":
            return None
        cust_id = event["customer"]["id"]
        payee_id = event["counterparty"]["account_id"]
        latest_ts = history.latest_beneficiary_add_ts(cust_id, payee_id)
        if latest_ts is None:
            return None
        return (ts_epoch - latest_ts) // 60

    return None
