"""Decision pipeline implementing Problem Statement §10.2 steps 1–7 literally.

Computes decisions and effects first, then commits ledger and history mutations
atomically at the end so internal errors can never leave partial state.
"""

from __future__ import annotations

import json
from typing import Any

from app.engine import evaluate_ruleset
from app.history import EventHistory
from app.ledger import Ledger
from app.validation import MONEY_IN_TYPES, MONEY_OUT_TYPES

_ACK_RESPONSE: dict[str, Any] = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}


def _format_facts_summary(facts: dict[str, Any]) -> str:
    if not facts:
        return "none"
    parts = [f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in facts.items()]
    return ", ".join(parts)


def _build_explanation(
    decision: str,
    reason_codes: list[str],
    matched_rules: list[str],
    facts: dict[str, Any],
) -> str:
    rules_part = ", ".join(matched_rules) if matched_rules else "default"
    reasons_part = ", ".join(reason_codes)
    facts_part = _format_facts_summary(facts)
    return f"{decision} by {rules_part} ({reasons_part}); facts: {facts_part}."


def process_event(
    event: dict[str, Any],
    ts_epoch: int,
    ledger: Ledger,
    history: EventHistory,
    compiled_ruleset: dict[str, Any],
) -> dict[str, Any]:
    """Execute one validated, in-order event and return its HTTP 200 response body."""
    etype = event["type"]
    seq = event["seq"]

    # Non-money events skip the money pipeline (Problem Statement §10.2).
    if etype not in MONEY_IN_TYPES and etype not in MONEY_OUT_TYPES:
        if etype == "ANALYST_VERDICT":
            ref_entry = history.get_by_seq(event["ref_seq"])
            ref_event = ref_entry.event if ref_entry is not None else None
            ledger.apply_verdict(event["ref_seq"], event["verdict"], ref_event)
        history.append(seq, ts_epoch, event)
        return dict(_ACK_RESPONSE)

    account_id = event["account_id"]
    amount = int(event["amount"])

    # Step 1: Money coming in — credit even if frozen, APPROVE ["NONE"], no rules.
    if etype in MONEY_IN_TYPES:
        new_balance = ledger.credit(account_id, amount)
        history.append(seq, ts_epoch, event)
        return {
            "decision": "APPROVE",
            "reason_codes": ["NONE"],
            "matched_rules": [],
            "actions": [],
            "balance_after": new_balance,
            "explanation": f"APPROVE {etype} credit of {amount} to {account_id}.",
        }

    # Step 2: Frozen account — DECLINE ["ACCOUNT_FROZEN"], no rules/facts.
    if ledger.is_frozen(account_id):
        bal = ledger.available(account_id)
        history.append(seq, ts_epoch, event)
        return {
            "decision": "DECLINE",
            "reason_codes": ["ACCOUNT_FROZEN"],
            "matched_rules": [],
            "actions": [],
            "balance_after": bal,
            "explanation": f"DECLINE: account {account_id} is frozen.",
        }

    # Step 3: Funds check — available < amount -> DECLINE ["INSUFFICIENT_FUNDS"].
    current_balance = ledger.available(account_id)
    if current_balance < amount:
        history.append(seq, ts_epoch, event)
        return {
            "decision": "DECLINE",
            "reason_codes": ["INSUFFICIENT_FUNDS"],
            "matched_rules": [],
            "actions": [],
            "balance_after": current_balance,
            "explanation": (
                f"DECLINE: available balance {current_balance} is lower than amount {amount}."
            ),
        }

    # Step 4: Rule engine (reads pre-event balance and earlier history).
    eval_res = evaluate_ruleset(
        compiled_ruleset=compiled_ruleset,
        event=event,
        ts_epoch=ts_epoch,
        ledger=ledger,
        history=history,
    )
    decision = eval_res.decision
    reason_codes = list(eval_res.reason_codes)
    matched_rules = list(eval_res.matched_rules)
    facts = eval_res.facts

    # Dhaka date & hour from validated ts (YYYY-MM-DDTHH:MM:SS+06:00).
    date_str = event["ts"][:10]
    hour = int(event["ts"][11:13])

    # Step 5: Hold capacity (Problem Statement §10.2 step 5 & §10.3, T16, T39).
    if decision == "HOLD" and not ledger.has_hold_capacity(date_str, hour):
        decision = "APPROVE"
        reason_codes = ["HOLD_CAPACITY_EXCEEDED"]

    # Step 6: Freeze (Problem Statement §10.2 step 6 & T17).
    do_freeze = decision == "DECLINE" and eval_res.should_freeze
    actions: list[dict[str, str]] = (
        [{"type": "FREEZE", "account_id": account_id}] if do_freeze else []
    )

    # Step 7: Apply and store (commit mutations atomically after all computation).
    if do_freeze:
        ledger.freeze(account_id)

    is_internal = etype == "TRANSFER" and event["rail"] == "INTERNAL"
    receiver_id = event["counterparty"]["account_id"] if etype == "TRANSFER" else None

    if decision == "APPROVE":
        ledger.debit(account_id, amount)
        if is_internal and receiver_id is not None:
            # T18 & T36: approved INTERNAL credits receiver immediately even if frozen.
            ledger.credit(receiver_id, amount)
        balance_after = ledger.available(account_id)
    elif decision == "HOLD":
        balance_after = ledger.reserve_hold(
            seq=seq,
            account_id=account_id,
            amount=amount,
            date_str=date_str,
            hour=hour,
            is_internal=is_internal,
            receiver_account_id=receiver_id,
        )
    else:
        # DECLINE changes no balance.
        balance_after = ledger.available(account_id)

    history.append(seq, ts_epoch, event)

    return {
        "decision": decision,
        "reason_codes": reason_codes,
        "matched_rules": matched_rules,
        "actions": actions,
        "balance_after": balance_after,
        "facts": facts,
        "explanation": _build_explanation(decision, reason_codes, matched_rules, facts),
    }
