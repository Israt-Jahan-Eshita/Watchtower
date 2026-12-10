"""WS2A: keyword index + Layer 3 validator (Rule Language §1.1-§1.7, §2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from compiler.keywords import load_keywords
from compiler.validate import check_text_coverage, validate_condition, validate_rule

from tests.compiler.test_outcome import R1, R2_ATO_02, R2_ATO_03

GOLDENS = Path(__file__).parent / "goldens" / "ws2a_goldens.json"

ATO_02_WHEN = {
    "all": [
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        {"fact": "counterparty.is_new", "op": "eq", "value": True},
        {"any": [
            {"fact": "event.amount", "op": "gte", "value": 50000},
            {"fact": "f.out_count_10m", "op": "gte", "value": 1},
        ]},
    ]
}
ATO_02_THEN = {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}
ATO_03_WHEN = {
    "all": [
        {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    ]
}
ATO_03_THEN = {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}


def leaf(fact: str, op: str, value=None) -> dict:
    return {"fact": fact, "op": op, "value": value}


# --- keyword index -----------------------------------------------------------
def test_keyword_index_loads_table() -> None:
    kw = load_keywords()
    assert len(kw.features) == 49
    assert "f.out_count_10m" in kw.features
    assert "account.balance" in kw.builtins
    names = kw.all_names()
    assert "f.tr_max_60m" in names and "event.amount" in names and "txn.hour" in names


@pytest.mark.parametrize(
    "name, ftype",
    [
        ("account.balance", "integer"),
        ("txn.geo_is_home", "boolean"),
        ("counterparty.is_new", "boolean"),
        ("f.out_count_10m", "integer"),
        ("f.last_memo", "string"),
        ("f.new_device", "string"),
        ("event.amount", "integer"),
        ("event.success", "boolean"),
        ("event.counterparty.first_seen", "date"),
        ("event.rail", "string"),
        ("unknown.risk_score", "any"),
        ("f.out_count_40m", None),
        ("risk_score", None),
    ],
)
def test_fact_types(name: str, ftype) -> None:
    assert load_keywords().fact_type(name) == ftype


# --- Night 0 -----------------------------------------------------------------
@pytest.mark.parametrize(
    "text, when, then, stop",
    [
        (R1, ATO_02_WHEN, ATO_02_THEN, True),
        (R2_ATO_02, ATO_02_WHEN, ATO_02_THEN, True),
        (R2_ATO_03, ATO_03_WHEN, ATO_03_THEN, False),
    ],
)
def test_night0_compiled_rules_pass(text, when, then, stop) -> None:
    assert validate_rule(text, when, then, stop) == []


# --- structure -----------------------------------------------------------------
@pytest.mark.parametrize(
    "when",
    [
        {"all": []},
        {"any": []},
        leaf("unknown.risk_score", "gte", 80),
        leaf("event.memo", "is_missing"),
        {"fact": "event.memo", "op": "is_missing"},  # value may be absent for is_missing
        leaf("event.amount", "gte", -5),
        leaf("event.rail", "in", ["RTGS"]),
        leaf("event.rail", "not_in", []),
        leaf("event.memo", "contains_any", ["", "টাকা"]),
        {"not": {"any": [leaf("txn.hour", "lt", 6), leaf("txn.hour", "gte", 22)]}},
        leaf("counterparty.is_new", "eq", 1),  # legal JSON; the text must name the number
    ],
)
def test_valid_conditions(when) -> None:
    assert validate_condition(when) == []


def _nest(levels: int) -> dict:
    node: dict = leaf("event.amount", "gte", 1)
    for _ in range(levels):
        node = {"all": [node]}
    return node


def test_depth_five_ok_six_rejected() -> None:
    assert validate_condition(_nest(5)) == []
    assert any("nesting" in e for e in validate_condition(_nest(6)))


@pytest.mark.parametrize(
    "when, fragment",
    [
        (leaf("event.amount", "between", 5), "unknown op"),
        (leaf("event.amount", "gt", "500"), "integer value"),
        (leaf("event.amount", "gt", True), "integer value"),
        (leaf("event.amount", "gte", 5.0), "integer value"),
        (leaf("event.rail", "in", "RTGS"), "needs a list"),
        (leaf("event.rail", "eq", ["RTGS"]), "single value"),
        (leaf("event.memo", "contains_any", ["cash", 5]), "must be strings"),
        (leaf("f.out_count_40m", "gte", 1), "not in the keyword table"),
        (leaf("event.customer_segment", "eq", "ELDERLY"), "not in the keyword table"),
        (leaf("risk_score", "gte", 1), "unknown fact name"),
        ({"fact": "event.amount", "op": "gte"}, "missing 'value'"),
        ({"all": [leaf("event.amount", "gte", 1)], "any": []}, "extra keys"),
        ("event.amount >= 5", "must be an object"),
    ],
)
def test_invalid_conditions(when, fragment: str) -> None:
    errors = validate_condition(when)
    assert any(fragment in e for e in errors), errors


# --- then / stop ---------------------------------------------------------------
def test_freeze_only_with_decline() -> None:
    text = "If the amount is 10 or more, hold it as mule activity, and keep checking the rest."
    then = {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": True}
    errors = validate_rule(text, leaf("event.amount", "gte", 10), then, False)
    assert any("only allowed with DECLINE" in e for e in errors)


def test_outcome_cross_check() -> None:
    text = "If the amount is 10 or more, hold it as mule activity, and keep checking the rest."
    then = {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False}
    errors = validate_rule(text, leaf("event.amount", "gte", 10), then, True)
    assert any("then.decision" in e for e in errors)
    assert any("stop is True" in e for e in errors)


def test_bad_then_enum() -> None:
    errors = validate_rule("x", {"all": []}, {"decision": "BLOCK", "reason": "FRAUD", "freeze": False}, False)
    assert len(errors) == 2


# --- number check ----------------------------------------------------------------
def test_number_missing_from_rule() -> None:
    errors = check_text_coverage(R1, {"all": [leaf("f.mins_since_sim_swap", "lte", 60)]})
    assert any("50000" in e for e in errors)


def test_window_number_covered_by_feature_name() -> None:
    text = "the account has already sent 1 or more outgoing payments in the 10 minutes before this one"
    assert check_text_coverage(text, leaf("f.out_count_10m", "gte", 1)) == []


def test_wrong_window_is_caught() -> None:
    text = "the account has already sent 1 or more outgoing payments in the 10 minutes before this one"
    errors = check_text_coverage(text, leaf("f.out_count_15m", "gte", 1))
    assert any("number 10" in e for e in errors)


def test_undefined_window_as_unknown_is_covered() -> None:
    text = "the customer failed to log in 3 or more times in the 40 minutes before this event"
    assert check_text_coverage(text, leaf("unknown.failed_logins_40m", "gte", 3)) == []


def test_small_card_threshold_is_part_of_feature() -> None:
    text = "2 or more card payments of 100 Taka or less on the same card in the 10 minutes before this one"
    assert check_text_coverage(text, leaf("f.small_card_10m", "gte", 2)) == []


def test_number_inside_string_value() -> None:
    assert check_text_coverage("customers aged 60 or more", leaf("event.customer.age_band", "eq", "60+")) == []
    assert check_text_coverage("aged 18-25", leaf("event.customer.age_band", "eq", "18-25")) == []


def test_negative_number_and_sentence_end() -> None:
    assert check_text_coverage("the amount is more than -5.", leaf("event.amount", "gt", -5)) == []
    assert check_text_coverage("the amount is at least 2.", leaf("event.amount", "gte", 2)) == []


def test_digits_inside_quotes_skip_number_check() -> None:
    text = 'the memo is equal to the string "7000"'
    assert check_text_coverage(text, leaf("event.memo", "eq", "7000")) == []


# --- quoted-string check ---------------------------------------------------------
def test_quoted_values_must_appear_exactly() -> None:
    text = 'the memo contains any of these, ignoring case: "Cash", "বিকাশ", "invest bonus"'
    good = leaf("event.memo", "contains_any", ["Cash", "বিকাশ", "invest bonus"])
    bad = leaf("event.memo", "contains_any", ["cash", "বিকাশ", "invest bonus"])
    assert check_text_coverage(text, good) == []
    assert any('"Cash"' in e for e in check_text_coverage(text, bad))


def test_empty_quoted_string() -> None:
    text = 'the memo contains any of these, ignoring case: ""'
    assert check_text_coverage(text, leaf("event.memo", "contains_any", [""])) == []


# --- type faithfulness -------------------------------------------------------------
def test_type_named_number_on_boolean_fact_passes() -> None:
    text = (
        "If whether the payee is new equals the number 1, decline it as mule activity, "
        "and keep checking the rest."
    )
    then = {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False}
    assert validate_rule(text, leaf("counterparty.is_new", "eq", 1), then, False) == []


def test_unnamed_type_mismatch_is_rejected() -> None:
    text = "If it's a transfer to a payee they have never paid before, hold it as mule activity, and keep checking the rest."
    then = {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}
    errors = validate_rule(text, leaf("counterparty.is_new", "eq", 1), then, False)
    assert any("does not name that type" in e for e in errors)


def test_string_number_must_be_named() -> None:
    then = {"decision": "HOLD", "reason": "NONE", "freeze": False}
    named = 'If the amount equals the string "7000", hold it with no fraud reason, and keep checking the rest.'
    assert validate_rule(named, leaf("event.amount", "eq", "7000"), then, False) == []


# --- goldens ----------------------------------------------------------------------
def _goldens() -> list[dict]:
    return json.loads(GOLDENS.read_text(encoding="utf-8"))


def test_goldens_file_has_enough_entries() -> None:
    items = _goldens()
    assert len(items) >= 15
    assert len({g["id"] for g in items}) == len(items)


@pytest.mark.parametrize("golden", _goldens(), ids=lambda g: g["id"])
def test_goldens_pass_validator(golden: dict) -> None:
    errors = validate_rule(golden["text"], golden["expected_when"], golden["expected_then"], golden["expected_stop"])
    assert errors == [], errors


@pytest.mark.parametrize("golden", _goldens(), ids=lambda g: g["id"])
def test_goldens_outcome_matches_parser(golden: dict) -> None:
    from compiler.outcome import parse_outcome

    out = parse_outcome(golden["text"])
    assert out is not None
    assert {k: out[k] for k in ("decision", "reason", "freeze")} == golden["expected_then"]
    assert out["stop"] == golden["expected_stop"]
