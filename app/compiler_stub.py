"""Hard-coded Night 0 ruleset compiler stub following the engine contract."""

from __future__ import annotations

import copy
from typing import Any

# Night 0 R-1 and R-2 rule texts (exact strings from Night_0.json / Rule Language §1.7)
_R_ATO_02_WHEN: dict[str, Any] = {
    "all": [
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        {"fact": "counterparty.is_new", "op": "eq", "value": True},
        {
            "any": [
                {"fact": "event.amount", "op": "gte", "value": 50000},
                {"fact": "f.out_count_10m", "op": "gte", "value": 1},
            ]
        },
    ]
}
_R_ATO_02_THEN: dict[str, Any] = {
    "decision": "DECLINE",
    "reason": "ACCOUNT_TAKEOVER",
    "freeze": True,
}

_R_ATO_03_WHEN: dict[str, Any] = {
    "all": [
        {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    ]
}
_R_ATO_03_THEN: dict[str, Any] = {
    "decision": "HOLD",
    "reason": "ACCOUNT_TAKEOVER",
    "freeze": False,
}

_STUB_BY_TEXT: dict[str, dict[str, Any]] = {
    # Night 0 R-1 (seq 1)
    (
        "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer "
        "to a payee they have never paid before, and on top of both of those either "
        "the amount is 50000 Taka or more or the account has already sent 1 or more "
        "outgoing payments (transfers, MFS cash-outs, card payments or bill payments) "
        "in the 10 minutes before this one, then decline it as an account takeover, "
        "freeze the account, and don't check any further rules."
    ): {
        "when": _R_ATO_02_WHEN,
        "then": _R_ATO_02_THEN,
        "stop": True,
    },
    # Night 0 R-2 R-ATO-02 (seq 5)
    (
        "Decline it as an account takeover and freeze the account when three things "
        "come together: the customer's latest SIM swap was 60 minutes ago or less, "
        "it's a transfer to a payee this customer has never paid before, and either "
        "the amount is at least 50000 Taka or this account already made at least 1 "
        "outgoing payment (a transfer, MFS cash-out, card payment or bill payment) "
        "in the 10 minutes before this one. Once that matches, don't check any further rules."
    ): {
        "when": _R_ATO_02_WHEN,
        "then": _R_ATO_02_THEN,
        "stop": True,
    },
    # Night 0 R-2 R-ATO-03 (seq 5)
    (
        "If the customer has failed to log in 2 or more times in the 45 minutes "
        "before this event, and their SIM was swapped 60 minutes ago or less, "
        "hold it for the analysts as an account takeover, and keep checking the rest."
    ): {
        "when": _R_ATO_03_WHEN,
        "then": _R_ATO_03_THEN,
        "stop": False,
    },
}


async def compile_ruleset(ruleset: dict[str, Any], budget_s: float = 6.0) -> dict[str, Any]:
    """Compile Night 0 rule texts using exact-text lookup; omit unknown enabled rules."""
    _ = budget_s
    compiled_rules: list[dict[str, Any]] = []
    warnings: list[str] = []
    ok = True

    for rule in ruleset.get("rules", []):
        rule_id = rule["id"]
        priority = rule["priority"]
        enabled = bool(rule.get("enabled", True))
        text = rule.get("text", "")

        if not enabled:
            compiled_rules.append({
                "id": rule_id,
                "priority": priority,
                "enabled": False,
                "when": {"all": []},
                "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
                "stop": False,
            })
            continue

        matched = _STUB_BY_TEXT.get(text)
        if matched is None:
            ok = False
            warnings.append(f"stub compiler has no entry for rule {rule_id}")
            continue

        compiled_rules.append({
            "id": rule_id,
            "priority": priority,
            "enabled": True,
            "when": copy.deepcopy(matched["when"]),
            "then": copy.deepcopy(matched["then"]),
            "stop": matched["stop"],
        })

    return {
        "ok": ok,
        "compiled": {
            "version": ruleset.get("version", ""),
            "default": copy.deepcopy(
                ruleset.get("default", {"decision": "APPROVE", "reason": "NONE"})
            ),
            "rules": compiled_rules,
        },
        "warnings": warnings,
    }
