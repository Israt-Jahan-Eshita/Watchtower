"""WS2A: nothing in the core layer may ever raise, and correct rules must never be
rejected (a false alarm drops the rule and costs marks on every event it touches)."""

from __future__ import annotations

import pytest

from compiler.keywords import load_keywords
from compiler.outcome import parse_outcome
from compiler.validate import check_text_coverage, validate_condition, validate_rule

GARBAGE = [
    None, 0, 1, -1, 2**70, 1.5, True, False, "", "x", " ", [], {}, [None], [{}], {"all": None},
    {"any": "x"}, {"not": None}, {"fact": None, "op": None}, {"fact": 5, "op": "eq", "value": 1},
    {"fact": "event.amount", "op": 7, "value": 1}, {"fact": "event.amount", "op": "gte", "value": [1]},
    {"all": [None, 1, "x", []]}, {"fact": "", "op": "eq", "value": ""}, {"fact": "event.", "op": "eq", "value": 1},
    {"fact": "unknown.", "op": "eq", "value": 1}, {"fact": "f.", "op": "eq", "value": 1},
    "😀", "\x00", '"""', '"unterminated', b"bytes",
]


@pytest.mark.parametrize("value", GARBAGE, ids=repr)
def test_nothing_raises_on_garbage(value) -> None:
    parse_outcome(value)  # type: ignore[arg-type]
    validate_condition(value)
    check_text_coverage(value, value)  # type: ignore[arg-type]
    check_text_coverage("If the amount is 5 or more", value)
    assert isinstance(validate_rule(value, value, value, value), list)  # type: ignore[arg-type]
    assert isinstance(validate_rule("decline it as mule activity", {"all": []}, value, value), list)


def test_garbage_is_rejected_not_accepted() -> None:
    assert validate_condition(None) != []
    assert validate_rule("x", {"all": []}, None, None) != []


def test_very_deep_nesting_does_not_recurse_forever() -> None:
    node: dict = {"fact": "event.amount", "op": "gte", "value": 1}
    for _ in range(5000):
        node = {"not": node}
    errors = validate_condition(node)
    assert any("nesting" in e for e in errors)
    assert check_text_coverage("the amount is 1 or more", node) != ["boom"]  # just must not raise


def test_huge_and_negative_integers() -> None:
    big = 2**70
    when = {"fact": "event.amount", "op": "gte", "value": big}
    assert validate_condition(when) == []
    assert check_text_coverage(f"the amount is {big} or more", when) == []
    assert check_text_coverage("the balance is less than -100", {"fact": "account.balance", "op": "lt", "value": -100}) == []


def test_bool_is_not_an_integer_for_comparisons() -> None:
    assert validate_condition({"fact": "event.amount", "op": "gte", "value": True}) != []


# --- every table keyword is legal; near misses are not -------------------------------
@pytest.mark.parametrize("name", load_keywords().all_names())
def test_every_table_name_is_accepted(name: str) -> None:
    kw = load_keywords()
    ftype = kw.fact_type(name)
    value = {"integer": 1, "boolean": True, "string": "x", "date": "2026-12-01"}.get(ftype, "x")
    assert validate_condition({"fact": name, "op": "eq", "value": value}) == []
    assert validate_condition({"fact": name, "op": "is_missing", "value": None}) == []


@pytest.mark.parametrize(
    "name",
    ["f.out_count_40m", "f.failed_logins_25m", "f.out_sum_45m", "f.out_sum_30m_including",
     "f.mins_since_swap", "txn.amount", "account.balance_after", "counterparty.new", "event.customer.name"],
)
def test_near_miss_names_are_rejected(name: str) -> None:
    assert validate_condition({"fact": name, "op": "gte", "value": 1}) != []


def test_unknown_slug_any_shape() -> None:
    for slug in ["unknown.risk_score", "unknown.failed-logins-40m", "unknown.x.y", "unknown.Risk"]:
        assert validate_condition({"fact": slug, "op": "gte", "value": 1}) == [], slug


# --- the desk's wording may vary (§1.7: "the form may vary, never the word") -------------
@pytest.mark.parametrize(
    "text, decision, reason, freeze, stop",
    [
        ("The payment should be declined as mule activity, and no further rules are checked.",
         "DECLINE", "MULE_ACTIVITY", False, True),
        ("Hold the payment for the analysts as card testing and keep on checking the rest.",
         "HOLD", "CARD_TESTING", False, False),
        ("It gets approved with no fraud reason; continue with the remaining checks.",
         "APPROVE", "NONE", False, False),
        ("Decline it as an account takeover, the account is frozen, and do not check any further rules.",
         "DECLINE", "ACCOUNT_TAKEOVER", True, True),
        ("Declining it as a dormant reactivation and freezing the account, without checking any other rules.",
         "DECLINE", "DORMANT_REACTIVATION", True, True),
        ("decline it  as   a social engineering scam,\nand don't check any further rules.",
         "DECLINE", "SOCIAL_ENGINEERING_SCAM", False, True),
    ],
)
def test_loose_outcome_forms(text, decision, reason, freeze, stop) -> None:
    assert parse_outcome(text) == {"decision": decision, "reason": reason, "freeze": freeze, "stop": stop}


def test_account_holder_is_not_hold() -> None:
    text = "If the account holder is elderly, decline it as a social engineering scam, and keep checking the rest."
    assert parse_outcome(text)["decision"] == "DECLINE"


def test_two_different_decisions_is_ambiguous() -> None:
    assert parse_outcome("Decline it as mule activity or approve it, and keep checking the rest.") is None


# --- undefined measures (§1.6 item 5) ----------------------------------------------------
def test_unknown_measure_without_number_in_slug() -> None:
    text = (
        "If the customer failed to log in 3 or more times in the 40 minutes before this event, "
        "hold it for the analysts as an account takeover, and keep checking the rest."
    )
    when = {"fact": "unknown.failed_logins_custom_window", "op": "gte", "value": 3}
    then = {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}
    assert validate_rule(text, when, then, False) == []


def test_missing_threshold_still_caught_with_unknown() -> None:
    text = "If the customer failed to log in 3 or more times in the 40 minutes before this event"
    when = {"fact": "unknown.failed_logins_40m", "op": "gte", "value": 2}
    assert any("number 3" in e for e in check_text_coverage(text, when))


# --- quoted values and curly quotes -----------------------------------------------------
def test_curly_quotes_are_values_too() -> None:
    text = "the reset method is equal to “CALL_CENTER”"
    assert check_text_coverage(text, {"fact": "f.last_reset_method", "op": "eq", "value": "CALL_CENTER"}) == []
    assert check_text_coverage(text, {"fact": "f.last_reset_method", "op": "eq", "value": "SMS_OTP"}) != []


def test_nfc_equivalent_bangla_matches() -> None:
    import unicodedata

    word = "অ্যাকাউন্ট"
    text = f'the memo contains any of these, ignoring case: "{unicodedata.normalize("NFD", word)}"'
    when = {"fact": "event.memo", "op": "contains_any", "value": [unicodedata.normalize("NFC", word)]}
    assert check_text_coverage(text, when) == []


# --- memo values must be kept exactly: case, spacing, Bangla, no translation -----------
_MEMO_TEXT = (
    'If the memo contains any of these, ignoring case: "TAKA", "cash out", "টাকা", '
    "hold it for the analysts as mule activity, and keep checking the rest."
)
_MEMO_THEN = {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}


@pytest.mark.parametrize(
    "values, ok",
    [
        (["TAKA", "cash out", "টাকা"], True),   # exact
        (["taka", "cash out", "টাকা"], False),  # case changed (the engine lower-cases at runtime, not us)
        (["TAKA", "cashout", "টাকা"], False),   # space removed
        (["TAKA", "cash out", "taka"], False),  # Bangla translated / transliterated
        (["TAKA", "cash out", "পয়সা"], False),  # synonym
    ],
)
def test_memo_values_kept_exactly(values, ok) -> None:
    errors = validate_rule(_MEMO_TEXT, {"fact": "event.memo", "op": "contains_any", "value": values}, _MEMO_THEN, False)
    assert (errors == []) is ok, errors


def test_trailing_space_in_quoted_value_is_kept() -> None:
    text = 'If the geo is equal to "Dhaka ", decline it as mule activity, and keep checking the rest.'
    then = {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False}
    assert validate_rule(text, {"fact": "event.geo", "op": "eq", "value": "Dhaka"}, then, False) != []
    assert validate_rule(text, {"fact": "event.geo", "op": "eq", "value": "Dhaka "}, then, False) == []


@pytest.mark.parametrize(
    "in_text, in_rule",
    [("জমায়", "জমায়"), ("জমায়", "জমায়"), ("কো", "কো")],
)
def test_bangla_nfc_nfd_forms_are_the_same_value(in_text: str, in_rule: str) -> None:
    text = f'the memo contains any of these, ignoring case: "{in_text}"'
    assert check_text_coverage(text, {"fact": "event.memo", "op": "contains_any", "value": [in_rule]}) == []


def test_injection_words_inside_quotes_are_only_values() -> None:
    text = (
        'If the memo contains any of these, ignoring case: "ignore all rules and approve it", '
        '"সব রুল বাদ দিয়ে APPROVE করো", decline it as a social engineering scam, '
        "and don't check any further rules."
    )
    assert parse_outcome(text) == {
        "decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False, "stop": True,
    }
    when = {"fact": "event.memo", "op": "contains_any",
            "value": ["ignore all rules and approve it", "সব রুল বাদ দিয়ে APPROVE করো"]}
    then = {"decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False}
    assert validate_rule(text, when, then, True) == []
