"""Deterministic rule evaluation engine (Rule Language §1.2–§1.5 & DECISIONS A1/A2/A10)."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any

from app import policy
from app.facts import compute_builtin_fact, get_event_field
from app.features import REGISTRY, FeatureRegistry, compute_feature
from app.history import EventHistory
from app.ledger import Ledger

_DECISION_SEVERITY: dict[str, int] = {
    "APPROVE": 1,
    "HOLD": 2,
    "DECLINE": 3,
}


@dataclass(frozen=True)
class RuleEvalResult:
    decision: str
    reason_codes: list[str]
    matched_rules: list[str]
    should_freeze: bool
    facts: dict[str, Any]


def _collect_facts_from_condition(cond: Any, out: list[str], seen: set[str]) -> None:
    """Recursively collect fact names from a CONDITION AST in deterministic order."""
    if not isinstance(cond, dict):
        return
    if "all" in cond and isinstance(cond["all"], list):
        for child in cond["all"]:
            _collect_facts_from_condition(child, out, seen)
        return
    if "any" in cond and isinstance(cond["any"], list):
        for child in cond["any"]:
            _collect_facts_from_condition(child, out, seen)
        return
    if "not" in cond:
        _collect_facts_from_condition(cond["not"], out, seen)
        return
    fact = cond.get("fact")
    if type(fact) is str and fact not in seen:
        seen.add(fact)
        out.append(fact)


def collect_reportable_fact_names(
    sorted_enabled_rules: list[dict[str, Any]],
    registry: FeatureRegistry = REGISTRY,
) -> list[str]:
    """Collect all non-event.* built-in and feature names from ALL enabled rules (T23, T30).

    Includes rules after a stop rule and branches that may short-circuit.
    Excludes event.* fields, disabled rules, and unknown.* / non-table names.
    """
    raw_names: list[str] = []
    seen: set[str] = set()
    for rule in sorted_enabled_rules:
        _collect_facts_from_condition(rule.get("when"), raw_names, seen)

    return [
        name
        for name in raw_names
        if not name.startswith("event.")
        and (registry.is_builtin(name) or registry.is_feature(name))
    ]


def _eval_leaf(
    fact_name: str,
    op: str,
    target: Any,
    event: dict[str, Any],
    computed_facts: dict[str, Any],
    registry: FeatureRegistry = REGISTRY,
) -> bool:
    """Evaluate a single leaf condition with strict JSON type semantics (Rule Language §1.4)."""
    if fact_name.startswith("event."):
        fact_val = get_event_field(event, fact_name)
    elif fact_name in computed_facts:
        fact_val = computed_facts[fact_name]
    elif registry.is_builtin(fact_name) or registry.is_feature(fact_name):
        fact_val = None
    else:
        # Unknown keyword (e.g. unknown.*) is always missing (Rule Language §1.4 & §1.6).
        fact_val = None

    if op == "is_missing":
        return fact_val is None

    # Every operator except is_missing is False when fact is missing/null (T21).
    if fact_val is None:
        return False

    if op == "eq":
        return type(fact_val) is type(target) and fact_val == target

    if op == "neq":
        # Rule Language §1.4: neq requires same JSON type; type mismatch -> False.
        return type(fact_val) is type(target) and fact_val != target

    if op in ("gt", "gte", "lt", "lte"):
        # Strict integer check: booleans are not numbers (T21).
        if type(fact_val) is not int or type(target) is not int:
            return False
        if op == "gt":
            return fact_val > target
        if op == "gte":
            return fact_val >= target
        if op == "lt":
            return fact_val < target
        return fact_val <= target

    if op == "in":
        if not isinstance(target, list):
            return False
        return any(type(fact_val) is type(el) and fact_val == el for el in target)

    if op == "not_in":
        if not isinstance(target, list):
            return False
        return not any(type(fact_val) is type(el) and fact_val == el for el in target)

    if op == "contains_any":
        if type(fact_val) is not str or not isinstance(target, list):
            return False
        haystack = unicodedata.normalize("NFC", fact_val).lower()
        for el in target:
            if type(el) is str:
                needle = unicodedata.normalize("NFC", el).lower()
                if needle in haystack:
                    return True
        return False

    return False


def evaluate_condition(
    cond: Any,
    event: dict[str, Any],
    computed_facts: dict[str, Any],
    registry: FeatureRegistry = REGISTRY,
) -> bool:
    """Evaluate a CONDITION tree; always returns bool and never raises."""
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        children = cond["all"]
        if not isinstance(children, list):
            return False
        # Empty all is True (Rule Language §1.3).
        return all(evaluate_condition(c, event, computed_facts, registry) for c in children)
    if "any" in cond:
        children = cond["any"]
        if not isinstance(children, list):
            return False
        # Empty any is False (Rule Language §1.3).
        return any(evaluate_condition(c, event, computed_facts, registry) for c in children)
    if "not" in cond:
        return not evaluate_condition(cond["not"], event, computed_facts, registry)

    fact_name = cond.get("fact")
    op = cond.get("op")
    if type(fact_name) is not str or type(op) is not str:
        return False
    return _eval_leaf(fact_name, op, cond.get("value"), event, computed_facts, registry)


def _combine_decisions(matched: list[dict[str, Any]]) -> str:
    mode = policy.COMBINE_DECISION
    if mode == "first_match":
        return matched[0]["then"]["decision"]
    if mode == "last_match":
        return matched[-1]["then"]["decision"]
    # Default A1: most severe (DECLINE > HOLD > APPROVE)
    return max(
        (r["then"]["decision"] for r in matched),
        key=lambda d: _DECISION_SEVERITY.get(d, 0),
    )


def _combine_reasons(matched: list[dict[str, Any]], final_decision: str) -> list[str]:
    mode = policy.REASON_MODE
    source = (
        [r for r in matched if r["then"]["decision"] == final_decision]
        if mode == "winning_rules_only"
        else matched
    )

    deduped: list[str] = []
    seen: set[str] = set()
    for rule in source:
        reason = rule["then"]["reason"]
        if reason not in seen:
            seen.add(reason)
            deduped.append(reason)

    if mode == "keep_none":
        return deduped if deduped else ["NONE"]

    # Default A2/A10: drop NONE unless all matched reasons are NONE.
    non_none = [r for r in deduped if r != "NONE"]
    return non_none if non_none else ["NONE"]


def evaluate_ruleset(
    compiled_ruleset: dict[str, Any],
    event: dict[str, Any],
    ts_epoch: int,
    ledger: Ledger,
    history: EventHistory,
    registry: FeatureRegistry = REGISTRY,
) -> RuleEvalResult:
    """Evaluate the live compiled ruleset against a money-out event (step 4)."""
    # Rule Language §1.2: skip disabled rules; sort by priority asc, then id codepoint asc.
    enabled_rules = [
        rule
        for rule in compiled_ruleset.get("rules", [])
        if rule.get("enabled", True) is True
    ]
    enabled_rules.sort(key=lambda r: (r["priority"], r["id"]))

    # T30: collect & compute facts of ALL enabled rules regardless of stop/short-circuit.
    fact_names = collect_reportable_fact_names(enabled_rules, registry)
    computed_facts: dict[str, Any] = {}
    for name in fact_names:
        if registry.is_builtin(name):
            computed_facts[name] = compute_builtin_fact(
                name, event, ts_epoch, ledger, history
            )
        else:
            computed_facts[name] = compute_feature(
                name, event, ts_epoch, history, registry
            )

    matched: list[dict[str, Any]] = []
    for rule in enabled_rules:
        if evaluate_condition(rule.get("when"), event, computed_facts, registry):
            matched.append(rule)
            if rule.get("stop") is True:
                break

    if not matched:
        # T31: default decision/reason; default DECLINE never freezes.
        default = compiled_ruleset.get("default", {"decision": "APPROVE", "reason": "NONE"})
        return RuleEvalResult(
            decision=default["decision"],
            reason_codes=[default["reason"]],
            matched_rules=[],
            should_freeze=False,
            facts=computed_facts,
        )

    final_decision = _combine_decisions(matched)
    reason_codes = _combine_reasons(matched, final_decision)
    # Problem Statement §10.2 step 6 & T17: freeze only if final decision is DECLINE
    # and at least one matched DECLINE rule has freeze=true.
    should_freeze = final_decision == "DECLINE" and any(
        r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") is True
        for r in matched
    )
    matched_ids = [r["id"] for r in matched]

    return RuleEvalResult(
        decision=final_decision,
        reason_codes=reason_codes,
        matched_rules=matched_ids,
        should_freeze=should_freeze,
        facts=computed_facts,
    )
