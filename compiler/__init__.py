"""compile_ruleset: the CONTRACT.md §1 entry point (WS2C orchestrator).

Layers (split plan §4, WS2_COMPILER_PLAN.md):
  0  cache hit by sha256(text), preloaded from precompiled.json
  1  parse_outcome(text) overrides the LLM's then/stop          (WS2A)
  2  ONE llm_compile call for every cache miss                  (WS2B)
  3  validate_rule on every answer                              (WS2A)
     failed rules + more than RETRY_MIN_S left -> one retry through
     llm_compile with the validator errors as feedback
  4  a rule that still fails is omitted, named in warnings, ok=False

Gemini is the only provider, so the retry goes through llm_compile again
(3.8 Flash, then 3.5 Flash Lite) instead of "the other provider" (team
decision, WS2C progress file). Until WS2A merges, Layer 1 finds nothing and
Layer 3 accepts everything (split plan §10); the contract shape check below
always runs so a malformed answer never reaches the engine.
"""

from __future__ import annotations

import copy
import logging
import time
from typing import Any

from compiler import cache
from compiler import llm as _llm

logger = logging.getLogger("watchtower.compiler")

# Split plan §4 step 5: retry only when more than this much budget is left.
RETRY_MIN_S = 1.5
# Kept back from budget_s so the result is assembled before the engine's deadline.
SAFETY_MARGIN_S = 0.2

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

# CONTRACT.md §1: placeholder for enabled=false rules (never compiled).
_DISABLED_WHEN: dict[str, Any] = {"all": []}
_DISABLED_THEN: dict[str, Any] = {"decision": "APPROVE", "reason": "NONE", "freeze": False}


# ---------------------------------------------------------------- WS2A hooks


def _parse_outcome(text: str) -> dict[str, Any] | None:
    """Layer 1 (WS2A compiler.outcome). None until that module exists."""
    try:
        from compiler.outcome import parse_outcome
    except ImportError:
        return None
    return parse_outcome(text)


def _validate_rule(text: str, when: dict, then: dict, stop: bool) -> list[str]:
    """Layer 3 (WS2A compiler.validate). [] (valid) until that module exists."""
    try:
        from compiler.validate import validate_rule
    except ImportError:
        return []
    return validate_rule(text, when, then, stop)


# ------------------------------------------------------------ shape checks


def _condition_errors(cond: Any, depth: int = 1) -> list[str]:
    """CONTRACT.md §1 CONDITION grammar, depth <= MAX_DEPTH."""
    if depth > MAX_DEPTH:
        return [f"condition nested deeper than {MAX_DEPTH}"]
    if not isinstance(cond, dict):
        return ["condition is not an object"]
    if "fact" in cond:
        if not isinstance(cond["fact"], str):
            return ["fact name is not a string"]
        if cond.get("op") not in OPS:
            return [f"unknown op {cond.get('op')!r}"]
        if "value" not in cond and cond["op"] != "is_missing":
            return [f"leaf on {cond['fact']} has no value"]
        return []
    if len(cond) != 1:
        return ["group must have exactly one of all / any / not"]
    (kind, child), = cond.items()
    if kind in ("all", "any"):
        if not isinstance(child, list):
            return [f"{kind} is not a list"]
        return [e for c in child for e in _condition_errors(c, depth + 1)]
    if kind == "not":
        return _condition_errors(child, depth + 1)
    return [f"unknown condition key {kind!r}"]


def _shape_errors(when: Any, then: Any, stop: Any) -> list[str]:
    errors = _condition_errors(when)
    if not isinstance(then, dict):
        return errors + ["then is not an object"]
    if then.get("decision") not in DECISIONS:
        errors.append(f"unknown decision {then.get('decision')!r}")
    if then.get("reason") not in REASONS:
        errors.append(f"unknown reason {then.get('reason')!r}")
    # AGENTS.md §4.8: booleans are not numbers.
    if type(then.get("freeze")) is not bool:
        errors.append("then.freeze is not a boolean")
    if type(stop) is not bool:
        errors.append("stop is not a boolean")
    return errors


# ----------------------------------------------------------- per-rule steps


def _apply_outcome(text: str, answer: dict[str, Any]) -> tuple[dict, dict, Any]:
    """Layer 1: the regex outcome wins over the LLM's then/stop when it is found."""
    when = answer.get("when")
    llm_then = answer.get("then") if isinstance(answer.get("then"), dict) else {}
    then = {
        "decision": llm_then.get("decision"),
        "reason": llm_then.get("reason"),
        "freeze": llm_then.get("freeze", False),
    }
    stop = answer.get("stop")

    outcome = _parse_outcome(text)
    if outcome is not None:
        then = {
            "decision": outcome["decision"],
            "reason": outcome["reason"],
            "freeze": outcome["freeze"],
        }
        stop = outcome["stop"]
    return when, then, stop


def _check_answer(text: str, answer: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """Layers 1 + 3 for one LLM answer: (when/then/stop, []) or (None, errors)."""
    try:
        when, then, stop = _apply_outcome(text, answer)
        errors = _shape_errors(when, then, stop)
        if not errors:
            errors = list(_validate_rule(text, when, then, stop))
    except Exception as exc:  # a crashing check must not crash the compile
        errors = [f"check failed ({type(exc).__name__})"]
    if errors:
        return None, errors
    return {"when": when, "then": then, "stop": stop}, []


def _contract_rule(rule: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": rule["id"],
        "priority": rule["priority"],
        "enabled": True,
        "when": copy.deepcopy(body["when"]),
        "then": copy.deepcopy(body["then"]),
        "stop": body["stop"],
    }


def _disabled_rule(rule: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": rule.get("id"),
        "priority": rule.get("priority"),
        "enabled": False,
        "when": copy.deepcopy(_DISABLED_WHEN),
        "then": copy.deepcopy(_DISABLED_THEN),
        "stop": False,
    }


def _default(ruleset: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(ruleset.get("default", {"decision": "APPROVE", "reason": "NONE"}))


def _llm_ids(rules: dict[int, dict[str, Any]]) -> dict[int, str]:
    """Id sent to the LLM per rule index; a repeated rule id gets a #n suffix."""
    seen: dict[str, int] = {}
    ids: dict[int, str] = {}
    for idx, rule in rules.items():
        rid = str(rule["id"])
        n = seen.get(rid, 0)
        seen[rid] = n + 1
        ids[idx] = rid if n == 0 else f"{rid}#{n}"
    return ids


# ----------------------------------------------------------------- pipeline


async def _compile(ruleset: dict[str, Any], budget_s: float) -> dict[str, Any]:
    start = time.monotonic()
    deadline = start + budget_s - SAFETY_MARGIN_S

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    raw = ruleset.get("rules", [])
    rules: list[Any] = raw if isinstance(raw, list) else []
    out: dict[int, dict[str, Any]] = {}  # rule index -> contract rule
    failed: dict[int, list[str]] = {}  # rule index -> reasons it could not compile
    pending: dict[int, dict[str, Any]] = {}  # rule index -> rule that needs the LLM
    warnings: list[str] = []

    for idx, rule in enumerate(rules):
        if not isinstance(rule, dict):
            failed[idx] = ["rule is not an object"]
            continue
        if not bool(rule.get("enabled", True)):
            out[idx] = _disabled_rule(rule)  # CONTRACT.md §1: never compiled
            continue
        if not isinstance(rule.get("text"), str) or "id" not in rule or "priority" not in rule:
            failed[idx] = ["rule has no id, priority or text"]
            continue
        hit = cache.get(rule["text"])  # Layer 0
        if hit is not None:
            out[idx] = _contract_rule(rule, hit)
        else:
            pending[idx] = rule

    llm_id = _llm_ids(pending)
    feedback: dict[str, list[str]] | None = None
    for attempt in (1, 2):
        if not pending:
            break
        if attempt == 2 and remaining() <= RETRY_MIN_S:
            break
        items = [{"id": llm_id[idx], "text": rule["text"]} for idx, rule in pending.items()]
        result = await _llm.llm_compile(items, remaining(), feedback=feedback)  # Layer 2
        warnings.extend(f"llm: {e}" for e in result.get("errors", []))
        answers = result.get("rules", {})

        feedback = {}
        for idx, rule in list(pending.items()):
            answer = answers.get(llm_id[idx])
            if not isinstance(answer, dict):
                errors = ["no answer from the model"]
            else:
                body, errors = _check_answer(rule["text"], answer)  # Layers 1 + 3
                if body is not None:
                    out[idx] = _contract_rule(rule, body)
                    cache.put(rule["text"], body)
                    del pending[idx]
                    failed.pop(idx, None)
                    continue
            failed[idx] = errors
            feedback[llm_id[idx]] = errors

    # Layer 4: whatever is still failing is omitted.
    for idx in sorted(failed):
        rule = rules[idx]
        rid = rule.get("id") if isinstance(rule, dict) else None
        warnings.append(f"rule {rid} could not be compiled: {'; '.join(failed[idx])}")

    return {
        "ok": not failed,
        "compiled": {
            "version": ruleset.get("version", ""),
            "default": _default(ruleset),
            "rules": [out[idx] for idx in sorted(out)],  # CONTRACT.md §1: input order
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
        try:
            default = _default(safe)
        except Exception:
            default = {"decision": "APPROVE", "reason": "NONE"}
        return {
            "ok": False,
            "compiled": {"version": safe.get("version", ""), "default": default, "rules": []},
            "warnings": [f"compiler error ({type(exc).__name__})"],
        }


__all__ = ["compile_ruleset"]
