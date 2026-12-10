"""WS2A: Layer 1 outcome parser (Rule Language §1.7, outcome words table)."""

from __future__ import annotations

import pytest

from compiler.outcome import parse_outcome

R1 = (
    "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have "
    "never paid before, and on top of both of those either the amount is 50000 Taka or more or the account "
    "has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) "
    "in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and "
    "don't check any further rules."
)
R2_ATO_02 = (
    "Decline it as an account takeover and freeze the account when three things come together: the "
    "customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has "
    "never paid before, and either the amount is at least 50000 Taka or this account already made at least "
    "1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before "
    "this one. Once that matches, don't check any further rules."
)
R2_ATO_03 = (
    "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their "
    "SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep "
    "checking the rest."
)


def _o(decision: str, reason: str, freeze: bool, stop: bool) -> dict:
    return {"decision": decision, "reason": reason, "freeze": freeze, "stop": stop}


@pytest.mark.parametrize(
    "text, expected",
    [
        (R1, _o("DECLINE", "ACCOUNT_TAKEOVER", True, True)),
        (R2_ATO_02, _o("DECLINE", "ACCOUNT_TAKEOVER", True, True)),
        (R2_ATO_03, _o("HOLD", "ACCOUNT_TAKEOVER", False, False)),
    ],
)
def test_night0_texts(text: str, expected: dict) -> None:
    assert parse_outcome(text) == expected


@pytest.mark.parametrize(
    "phrase, decision",
    [
        ("approve it", "APPROVE"),
        ("hold it", "HOLD"),
        ("hold it for the analysts", "HOLD"),
        ("decline it", "DECLINE"),
        ("Decline it", "DECLINE"),
        ("APPROVE IT", "APPROVE"),
    ],
)
def test_decision_words(phrase: str, decision: str) -> None:
    text = f"If the amount is 500 or more, {phrase} with no fraud reason, and keep checking the rest."
    out = parse_outcome(text)
    assert out is not None and out["decision"] == decision


@pytest.mark.parametrize(
    "phrase, code",
    [
        ("as an account takeover", "ACCOUNT_TAKEOVER"),
        ("as mule activity", "MULE_ACTIVITY"),
        ("as a social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
        ("as card testing", "CARD_TESTING"),
        ("as a dormant reactivation", "DORMANT_REACTIVATION"),
        ("with no fraud reason", "NONE"),
    ],
)
def test_reason_phrases(phrase: str, code: str) -> None:
    text = f"When the amount is 100 or less, hold it {phrase}, and don't check any further rules."
    out = parse_outcome(text)
    assert out is not None and out["reason"] == code


def test_freeze_not_said_is_false() -> None:
    out = parse_outcome("Decline it as mule activity if the amount is 10 or more, and keep checking the rest.")
    assert out == _o("DECLINE", "MULE_ACTIVITY", False, False)


def test_freeze_said() -> None:
    out = parse_outcome(
        "If the amount is 10 or more, decline it as mule activity and freeze the account, "
        "and don't check any further rules."
    )
    assert out == _o("DECLINE", "MULE_ACTIVITY", True, True)


def test_outcome_first_then_condition() -> None:
    out = parse_outcome(
        "Approve it with no fraud reason and keep checking the rest when the customer is an elderly customer."
    )
    assert out == _o("APPROVE", "NONE", False, False)


def test_stop_in_separate_sentence() -> None:
    out = parse_outcome(
        "Hold it for the analysts as card testing when the card was used 3 or more times in the 5 minutes "
        "before this one. Once that matches, don't check any further rules."
    )
    assert out == _o("HOLD", "CARD_TESTING", False, True)


def test_curly_apostrophe_and_do_not() -> None:
    assert parse_outcome("Decline it as card testing, and don’t check any further rules.")["stop"] is True
    assert parse_outcome("Decline it as card testing, and do not check any further rules.")["stop"] is True


def test_outcome_words_inside_quotes_are_ignored() -> None:
    text = (
        'If the memo contains any of these, ignoring case: "decline it", "freeze the account", '
        "hold it for the analysts as a social engineering scam, and keep checking the rest."
    )
    assert parse_outcome(text) == _o("HOLD", "SOCIAL_ENGINEERING_SCAM", False, False)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "If the amount is 500 or more, decline it as mule activity.",  # stop not said
        "If the amount is 500 or more, as mule activity, and keep checking the rest.",  # no decision
        "If the amount is 500 or more, decline it, and keep checking the rest.",  # no reason
        "Decline it as mule activity, keep checking the rest and don't check any further rules.",  # both stops
    ],
)
def test_incomplete_or_ambiguous_returns_none(text: str) -> None:
    assert parse_outcome(text) is None


def test_non_string_returns_none() -> None:
    assert parse_outcome(None) is None  # type: ignore[arg-type]
