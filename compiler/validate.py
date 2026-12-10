"""Layer 3: deterministic checks on a compiled rule. Every function returns a list of
error strings; an empty list means the rule passed.

The checks catch LLM mistakes; they never "fix" a rule. A rule that is odd but
faithful to its text (a type-named value such as "the number 1" on a boolean fact,
an undefined measure as unknown.*) must pass.

Specs: Rule Language §1.1 (grammar), §1.3 (conditions), §1.4 (operators and types),
§1.5 (facts), §1.7 (how the desk speaks), §2 (keyword table).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from compiler.keywords import KeywordIndex, load_keywords
from compiler.outcome import parse_outcome, strip_quoted

MAX_DEPTH = 5  # Rule Language §1.1: at most 5 levels of nesting (all / any / not)

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
COMPARISON_OPS = {"gt", "gte", "lt", "lte"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {
    "ACCOUNT_TAKEOVER",
    "MULE_ACTIVITY",
    "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING",
    "DORMANT_REACTIVATION",
    "NONE",
}

_QUOTED_VALUE_RE = re.compile(r'"([^"]*)"|“([^”]*)”')
# An integer literal not glued to a word, a dot or a hyphen ("18-25" gives only 18).
_INT_RE = re.compile(r"(?<![\w.\-])(-?\d+)(?!\w|\.\d)")
_DIGITS_RE = re.compile(r"\d+")


def _is_scalar(v: Any) -> bool:
    return v is None or type(v) in (str, int, bool)


def _json_type(v: Any) -> str:
    if v is None:
        return "null"
    if type(v) is bool:
        return "boolean"
    if type(v) is int:
        return "integer"
    if type(v) is str:
        return "string"
    return type(v).__name__


# ---------------------------------------------------------------------------
# Condition structure
# ---------------------------------------------------------------------------
def validate_condition(when: Any, kw: KeywordIndex | None = None) -> list[str]:
    """Schema, operators, value shapes, nesting depth and legal fact names."""
    kw = kw or load_keywords()
    errors: list[str] = []
    try:
        _check_node(when, kw, "when", 0, errors)
    except Exception as exc:  # defensive: never raise
        errors.append(f"validator error: {type(exc).__name__}: {exc}")
    return errors


def _check_node(node: Any, kw: KeywordIndex, path: str, depth: int, errors: list[str]) -> None:
    if not isinstance(node, dict):
        errors.append(f"{path}: condition must be an object, got {_json_type(node)}")
        return

    for group in ("all", "any"):
        if group in node:
            if set(node) != {group}:
                errors.append(f"{path}: '{group}' node has extra keys {sorted(set(node) - {group})}")
            children = node[group]
            if not isinstance(children, list):
                errors.append(f"{path}.{group}: must be a list")
                return
            if depth + 1 > MAX_DEPTH:
                errors.append(f"{path}: nesting deeper than {MAX_DEPTH} levels")
                return
            for i, child in enumerate(children):
                _check_node(child, kw, f"{path}.{group}[{i}]", depth + 1, errors)
            return

    if "not" in node:
        if set(node) != {"not"}:
            errors.append(f"{path}: 'not' node has extra keys {sorted(set(node) - {'not'})}")
        if depth + 1 > MAX_DEPTH:
            errors.append(f"{path}: nesting deeper than {MAX_DEPTH} levels")
            return
        _check_node(node["not"], kw, f"{path}.not", depth + 1, errors)
        return

    _check_leaf(node, kw, path, errors)


def _check_leaf(leaf: dict[str, Any], kw: KeywordIndex, path: str, errors: list[str]) -> None:
    extra = set(leaf) - {"fact", "op", "value"}
    if extra:
        errors.append(f"{path}: unknown keys {sorted(extra)}")

    fact, op = leaf.get("fact"), leaf.get("op")
    if type(fact) is not str:
        errors.append(f"{path}: 'fact' must be a string")
        return
    if type(op) is not str or op not in OPS:
        errors.append(f"{path}: unknown op {op!r}")
        return
    if "value" not in leaf and op != "is_missing":
        errors.append(f"{path}: missing 'value' for op {op}")
        return

    _check_fact_name(fact, kw, path, errors)

    value = leaf.get("value")
    if op == "is_missing":
        return  # value is ignored (Rule Language §1.4)
    if op in COMPARISON_OPS:
        if type(value) is not int:
            errors.append(f"{path}: {op} needs an integer value, got {_json_type(value)}")
    elif op in ("eq", "neq"):
        if not _is_scalar(value):
            errors.append(f"{path}: {op} needs a single value, got {_json_type(value)}")
    elif op in ("in", "not_in"):
        if not isinstance(value, list):
            errors.append(f"{path}: {op} needs a list, got {_json_type(value)}")
        elif not all(_is_scalar(v) for v in value):
            errors.append(f"{path}: {op} list elements must be single values")
    elif op == "contains_any":
        if not isinstance(value, list):
            errors.append(f"{path}: contains_any needs a list, got {_json_type(value)}")
        elif not all(type(v) is str for v in value):
            errors.append(f"{path}: contains_any list elements must be strings")


def _check_fact_name(fact: str, kw: KeywordIndex, path: str, errors: list[str]) -> None:
    if fact in kw.builtins or fact in kw.features or kw.is_unknown(fact):
        return
    if fact.startswith("f."):
        errors.append(
            f"{path}: feature {fact!r} is not in the keyword table; "
            "use the exact table name or unknown.<slug> for an undefined measure"
        )
    elif fact.startswith("event."):
        if not kw.is_legal(fact):
            errors.append(f"{path}: malformed event path {fact!r}")
        elif not kw.is_listed_event_field(fact):
            errors.append(
                f"{path}: event field {fact!r} is not in the keyword table; "
                "use a listed event field or unknown.<slug>"
            )
    else:
        errors.append(f"{path}: unknown fact name {fact!r}; use unknown.<slug> if the table does not define it")


# ---------------------------------------------------------------------------
# Text coverage: numbers and quoted strings said in the text must be in the rule
# ---------------------------------------------------------------------------
def _walk_leaves(node: Any):
    if not isinstance(node, dict):
        return
    for group in ("all", "any"):
        if isinstance(node.get(group), list):
            for child in node[group]:
                yield from _walk_leaves(child)
            return
    if "not" in node:
        yield from _walk_leaves(node["not"])
        return
    if "fact" in node:
        yield node


def _leaf_values(leaf: dict[str, Any]) -> list[Any]:
    value = leaf.get("value")
    return list(value) if isinstance(value, list) else [value]


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def check_text_coverage(text: str, when: Any) -> list[str]:
    """NUMBER CHECK and QUOTED-STRING CHECK (Rule Language §1.7: numbers and open
    values are said exactly as in the rule)."""
    if type(text) is not str:
        return ["text must be a string"]
    try:
        return _check_text_coverage(text, when)
    except Exception as exc:  # defensive: never raise
        return [f"validator error: {type(exc).__name__}: {exc}"]


# A number that measures something ("40 minutes", "3 days", "90 percent").
_MEASURE_AFTER = re.compile(r"\s*(?:minutes?|mins?|hours?|days?|percent|%)", re.IGNORECASE)


def _check_text_coverage(text: str, when: Any) -> list[str]:
    kw = load_keywords()
    leaves = list(_walk_leaves(when))
    has_unknown = any(type(l.get("fact")) is str and kw.is_unknown(l["fact"]) for l in leaves)

    int_values: set[int] = set()
    str_values: set[str] = set()
    name_digits: set[int] = set()
    for leaf in leaves:
        for v in _leaf_values(leaf):
            if type(v) is int:
                int_values.add(v)
            elif type(v) is str:
                str_values.add(_nfc(v))
        fact = leaf.get("fact")
        if type(fact) is str:
            name_digits.update(int(d) for d in _DIGITS_RE.findall(fact))
            # Numbers that are part of a feature's definition (window, filter threshold).
            spec = kw.features.get(fact)
            if spec:
                if type(spec.get("window_min")) is int:
                    name_digits.add(spec["window_min"])
                flt = spec.get("filter") or {}
                if type(flt.get("value")) is int:
                    name_digits.add(flt["value"])

    errors: list[str] = []

    # Quoted strings: each must be a string value, exactly (case, spacing, Bangla kept).
    for m in _QUOTED_VALUE_RE.finditer(text):
        quoted = _nfc(m.group(1) if m.group(1) is not None else m.group(2))
        if quoted not in str_values:
            errors.append(f'quoted value "{quoted}" from the text is not a string value in the rule')

    # Numbers outside quotes: each must be an integer value, a window/threshold of a used
    # feature, digits in a fact name (unknown.failed_logins_40m), or part of a string value
    # ("60+", "18-25").
    plain_text = strip_quoted(text)
    for m in _INT_RE.finditer(plain_text):
        n = int(m.group(1))
        if n in int_values or n in name_digits or abs(n) in name_digits:
            continue
        if any(str(abs(n)) in s for s in str_values):
            continue
        # An undefined measure ("in the 40 minutes before", a table window that doesn't
        # exist) becomes unknown.<slug>, whose slug may not carry the number (§1.6 item 5).
        if has_unknown and _MEASURE_AFTER.match(plain_text, m.end()):
            continue
        errors.append(f"number {n} from the text is not used in the rule")
    return errors


# ---------------------------------------------------------------------------
# Type faithfulness: a value whose type differs from the fact's type is only legal
# when the text names that type ("the number 1", "the string "7000"").
# ---------------------------------------------------------------------------
_TYPE_WORDS = {
    "integer": re.compile(r"\bthe\s+(?:number|integer)\b", re.IGNORECASE),
    "string": re.compile(r"\bthe\s+(?:string|text)\b", re.IGNORECASE),
    "boolean": re.compile(r"\b(?:true|false)\b", re.IGNORECASE),
    "null": re.compile(r"\bnull\b", re.IGNORECASE),
}


def _check_value_types(text: str, when: Any, kw: KeywordIndex) -> list[str]:
    errors: list[str] = []
    plain = strip_quoted(text)
    for leaf in _walk_leaves(when):
        fact, op = leaf.get("fact"), leaf.get("op")
        if type(fact) is not str or op in ("is_missing", "contains_any"):
            continue
        ftype = kw.fact_type(fact)
        if ftype in (None, "any"):
            continue
        expected = "string" if ftype == "date" else ftype
        for v in _leaf_values(leaf):
            vtype = _json_type(v)
            if vtype == expected or vtype not in _TYPE_WORDS:
                continue
            named = vtype == "string" and '"' in text and _TYPE_WORDS["string"].search(text)
            if not named and vtype != "string":
                named = bool(_TYPE_WORDS[vtype].search(plain))
            if not named:
                errors.append(
                    f"{fact} holds {ftype} but the rule compares it with {vtype} {v!r}, "
                    "and the text does not name that type"
                )
    return errors


# ---------------------------------------------------------------------------
# Whole rule
# ---------------------------------------------------------------------------
def _check_then(then: Any, stop: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(then, dict):
        return ["then must be an object"]
    extra = set(then) - {"decision", "reason", "freeze"}
    if extra:
        errors.append(f"then: unknown keys {sorted(extra)}")
    if then.get("decision") not in DECISIONS:
        errors.append(f"then.decision {then.get('decision')!r} is not APPROVE, HOLD or DECLINE")
    if then.get("reason") not in REASONS:
        errors.append(f"then.reason {then.get('reason')!r} is not a fraud family or NONE")
    freeze = then.get("freeze", False)
    if type(freeze) is not bool:
        errors.append("then.freeze must be true or false")
    elif freeze and then.get("decision") != "DECLINE":
        errors.append("then.freeze is only allowed with DECLINE")
    if type(stop) is not bool:
        errors.append("stop must be true or false")
    return errors


def validate_rule(text: str, when: Any, then: Any, stop: Any) -> list[str]:
    """All checks for one compiled rule against its English text. Never raises."""
    try:
        return _validate_rule(text, when, then, stop)
    except Exception as exc:  # defensive: a validator crash must never crash a compile
        return [f"validator error: {type(exc).__name__}: {exc}"]


def _validate_rule(text: str, when: Any, then: Any, stop: Any) -> list[str]:
    if type(text) is not str:
        return ["text must be a string"]
    kw = load_keywords()
    errors = validate_condition(when, kw)
    errors += _check_then(then, stop)
    if errors:
        return errors

    errors += check_text_coverage(text, when)
    errors += _check_value_types(text, when, kw)

    said = parse_outcome(text)
    if said is not None:
        for key in ("decision", "reason", "freeze"):
            got = then.get(key, False) if key == "freeze" else then.get(key)
            if got != said[key]:
                errors.append(f"then.{key} is {got!r} but the text says {said[key]!r}")
        if stop != said["stop"]:
            errors.append(f"stop is {stop!r} but the text says {said['stop']!r}")
    return errors
