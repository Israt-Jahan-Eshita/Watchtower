"""compile_ruleset: the CONTRACT.md §1 entry point (WS2C).

Thin orchestration: disabled rules get the fixed placeholder, every enabled
rule goes to compiler.llm.llm_compile in one call (which handles Gemini model
failover), and each answer is shape-checked before it reaches the engine.
"""

from __future__ import annotations

import copy
import logging
import time
from typing import Any

from compiler.llm import llm_compile
from compiler.prompt import RuleItem

logger = logging.getLogger("watchtower.compiler")

DECISIONS = frozenset({"APPROVE", "HOLD", "DECLINE"})
REASONS = frozenset({
    "ACCOUNT_TAKEOVER",
    "MULE_ACTIVITY",
    "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING",
    "DORMANT_REACTIVATION",
    "NONE",
})
OPS = frozenset({
    "eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing",
})
MAX_DEPTH = 5
# Kept back from budget_s so the result is assembled before the engine's deadline.
SAFETY_MARGIN_S = 0.2

_DISABLED_WHEN: dict[str, Any] = {"all": []}
_DISABLED_THEN: dict[str, Any] = {"decision": "APPROVE", "reason": "NONE", "freeze": False}


def _condition_ok(cond: Any, depth: int = 1) -> bool:
    """CONTRACT.md §1 CONDITION shape: leaf, all, any or not; depth <= MAX_DEPTH."""
    if not isinstance(cond, dict) or depth > MAX_DEPTH:
        return False
    if "fact" in cond:
        return (
            isinstance(cond.get("fact"), str)
            and cond.get("op") in OPS
            and ("value" in cond or cond.get("op") == "is_missing")
        )
    if len(cond) != 1:
        return False
    (kind, child), = cond.items()
    if kind in ("all", "any"):
        return isinstance(child, list) and all(_condition_ok(c, depth + 1) for c in child)
    if kind == "not":
        return _condition_ok(child, depth + 1)
    return False


def _shape_rule(rule: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any] | None:
    """Turn one LLM answer into a contract rule, or None if its shape is wrong."""
    when, then, stop = answer["when"], answer["then"], answer["stop"]
    freeze = then.get("freeze", False)
    if not (
        _condition_ok(when)
        and then.get("decision") in DECISIONS
        and then.get("reason") in REASONS
        and type(freeze) is bool  # AGENTS.md §4.8: booleans are not numbers
        and type(stop) is bool
    ):
        return None
    return {
        "id": rule["id"],
        "priority": rule["priority"],
        "enabled": True,
        "when": when,
        "then": {"decision": then["decision"], "reason": then["reason"], "freeze": freeze},
        "stop": stop,
    }


def _default(ruleset: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(ruleset.get("default", {"decision": "APPROVE", "reason": "NONE"}))


async def _compile(ruleset: dict[str, Any], budget_s: float) -> dict[str, Any]:
    start = time.monotonic()
    raw_rules = ruleset.get("rules", [])
    rules = [r for r in raw_rules if isinstance(r, dict)] if isinstance(raw_rules, list) else []
    warnings: list[str] = []

    items: list[RuleItem] = [
        {"id": r["id"], "text": r["text"]}
        for r in rules
        if bool(r.get("enabled", True)) and isinstance(r.get("text"), str) and "id" in r
    ]
    answers: dict[str, dict] = {}
    if items:
        llm_budget = max(0.0, budget_s - SAFETY_MARGIN_S - (time.monotonic() - start))
        result = await llm_compile(items, llm_budget)
        answers = result["rules"]
        warnings.extend(f"llm: {e}" for e in result["errors"])

    compiled: list[dict[str, Any]] = []
    ok = True
    for rule in rules:  # CONTRACT.md §1: input order
        rid = rule.get("id")
        if not bool(rule.get("enabled", True)):
            compiled.append({
                "id": rid,
                "priority": rule.get("priority"),
                "enabled": False,
                "when": copy.deepcopy(_DISABLED_WHEN),
                "then": copy.deepcopy(_DISABLED_THEN),
                "stop": False,
            })
            continue
        shaped = _shape_rule(rule, answers[rid]) if rid in answers and "priority" in rule else None
        if shaped is None:
            ok = False
            warnings.append(f"rule {rid} could not be compiled")
            continue
        compiled.append(shaped)

    return {
        "ok": ok,
        "compiled": {
            "version": ruleset.get("version", ""),
            "default": _default(ruleset),
            "rules": compiled,
        },
        "warnings": warnings,
    }


async def compile_ruleset(ruleset: dict, budget_s: float = 6.0) -> dict:
    """CONTRACT.md §1: never raises, returns within budget_s."""
    try:
        if not isinstance(ruleset, dict):
            raise TypeError("ruleset is not an object")
        return await _compile(ruleset, budget_s)
    except Exception as exc:
        logger.error("compile_ruleset failed: %s", type(exc).__name__)
        safe = ruleset if isinstance(ruleset, dict) else {}
        return {
            "ok": False,
            "compiled": {"version": safe.get("version", ""), "default": _default(safe), "rules": []},
            "warnings": [f"compiler error ({type(exc).__name__})"],
        }
