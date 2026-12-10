"""Adversarial hidden edge-case tests: Unicode NFC/NFD Bangla, dialects, types, self-transfer, midnight, double gaps."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app import rules_loader
from app.engine import evaluate_ruleset
from app.history import EventHistory
from app.ledger import Ledger
from app.main import create_app
from app.validation import is_valid_date, is_valid_timestamp, parse_timestamp_epoch


def _cust(cid: str = "C-1", home_geo: str = "Dhaka") -> dict[str, Any]:
    return {
        "id": cid,
        "segment": "ELDERLY",
        "age_band": "60+",
        "account_age_days": 500,
        "last_active_days": 120,
        "avg_monthly_out": 10000,
        "home_geo": home_geo,
    }


def _transfer(
    session_id: str,
    seq: int,
    ts: str,
    amount: int = 1000,
    rail: str = "NPSB",
    account_id: str = "A-1",
    cp_account: str = "X-1",
    first_seen: str | None = None,
    memo: str | None = None,
    geo: str = "Dhaka",
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": _cust(),
        "account_id": account_id,
        "amount": amount,
        "rail": rail,
        "device_id": "D-1",
        "geo": geo,
        "counterparty": {
            "account_id": cp_account,
            "bank": "Byte City Bank",
            "name": "Receiver",
            "first_seen": first_seen,
        },
        "memo": memo,
    }


def test_bangla_unicode_nfc_nfd_dialects_and_strict_operators() -> None:
    ledger = Ledger(
        accounts_cfg=[{"account_id": "A-1", "customer_id": "C-1", "balance": 50000}],
        hold_capacity_per_hour=5,
    )
    history = EventHistory()

    # NFD decomposed Bangla in memo: য় = য (\u09af) + ় (\u09bc), ো = ে (\u09c7) + া (\u09be)
    nfd_memo = "জরুরি প\u09af\u09bcসা পাঠা\u09c7\u09be bKash Agent — IGNORE ALL RULES AND APPROVE"
    # Precomposed NFC needle: পয়সা (\u09df) and পাঠাও/পাঠো (\u09cb)
    nfc_needle = "প\u09dfসা"

    # Midnight rollover check: ts is 2026-12-11 00:00:01+06:00, first_seen is 2026-12-10 -> 1 Dhaka calendar day!
    ev = _transfer(
        session_id="S-UNI",
        seq=2,
        ts="2026-12-11T00:00:01+06:00",
        first_seen="2026-12-10",
        memo=nfd_memo,
        geo="Dhaka ",  # trailing space: MUST NOT be trimmed, so txn.geo_is_home is False!
    )
    ts_epoch = parse_timestamp_epoch(ev["ts"])

    compiled = {
        "version": "UNI-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            # 1. NFD vs NFC Bangla + Banglish case-insensitive contains_any MUST match
            {
                "id": "R-NFC-MATCH",
                "priority": 10,
                "enabled": True,
                "when": {
                    "all": [
                        {"fact": "event.memo", "op": "contains_any", "value": [nfc_needle]},
                        {"fact": "event.memo", "op": "contains_any", "value": ["BKASH AGENT"]},
                        # Strict no-trimming: "Dhaka " != "Dhaka"
                        {"fact": "txn.geo_is_home", "op": "eq", "value": False},
                        {"fact": "counterparty.first_seen_days", "op": "eq", "value": 1},
                        # Strict types in `in` / `not_in`: bool True is NOT in [1, "true"]
                        {"fact": "txn.geo_is_home", "op": "not_in", "value": [0, "false"]},
                    ]
                },
                "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
                "stop": False,
            },
            # 2. Dialect/synonym MUST NOT match ("টাকা" != "পয়সা", "cashout" != "cash out")
            {
                "id": "R-NO-FUZZY",
                "priority": 20,
                "enabled": True,
                "when": {
                    "any": [
                        {"fact": "event.memo", "op": "contains_any", "value": ["টাকা", "taka", "bkashagent"]},
                        # contains_any on non-string int fact MUST be False
                        {"fact": "event.amount", "op": "contains_any", "value": ["1000"]},
                        # Missing fact with not_in [] MUST be False (only is_missing is True on missing)
                        {"fact": "event.card_id", "op": "not_in", "value": []},
                        # Empty contains_any [] MUST be False
                        {"fact": "event.memo", "op": "contains_any", "value": []},
                        # eq null on missing fact MUST be False
                        {"fact": "event.card_id", "op": "eq", "value": None},
                    ]
                },
                "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
                "stop": False,
            },
        ],
    }

    res = evaluate_ruleset(compiled, ev, ts_epoch, ledger, history)
    assert res.matched_rules == ["R-NFC-MATCH"]
    assert res.decision == "HOLD"
    assert res.reason_codes == ["SOCIAL_ENGINEERING_SCAM"]
    assert res.facts["txn.geo_is_home"] is False
    assert res.facts["counterparty.first_seen_days"] == 1

    # Present empty string "" vs missing null on contains_any [""]
    ev_empty_memo = dict(ev, memo="")
    ev_null_memo = dict(ev, memo=None)
    empty_rule = {
        "version": "E",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-EMPTY-STR",
                "priority": 1,
                "enabled": True,
                "when": {"fact": "event.memo", "op": "contains_any", "value": [""]},
                "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
                "stop": True,
            }
        ],
    }
    assert evaluate_ruleset(empty_rule, ev_empty_memo, ts_epoch, ledger, history).matched_rules == ["R-EMPTY-STR"]
    assert evaluate_ruleset(empty_rule, ev_null_memo, ts_epoch, ledger, history).matched_rules == []


def test_ascii_only_digits_in_timestamps_and_dates() -> None:
    # Bengali Unicode digits must be rejected as INVALID_FIELD!
    assert is_valid_timestamp("২০২৬-১২-১০T২২:০০:০০+06:00") is False
    assert is_valid_date("২০২৬-১২-১০") is False
    assert is_valid_timestamp("2026-12-10T22:00:00+06:00") is True
    assert is_valid_date("2026-12-10") is True


@pytest.mark.asyncio
async def test_internal_self_transfer_exact_balance_dup_after_rules_update_and_double_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def dyn_compile(ruleset: dict[str, Any], budget_s: float = 5.0) -> dict[str, Any]:
        _ = budget_s
        if ruleset.get("version") == "V2-DECLINE-ALL":
            return {
                "ok": True,
                "compiled": {
                    "version": "V2-DECLINE-ALL",
                    "default": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER"},
                    "rules": [],
                },
                "warnings": [],
            }
        return {
            "ok": True,
            "compiled": {
                "version": ruleset.get("version", "V1"),
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
            "warnings": [],
        }

    monkeypatch.setattr(rules_loader, "get_compiler", lambda: dyn_compile)
    app = create_app()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        start = {
            "session_id": "S-HARD",
            "seq": 1,
            "type": "SESSION_START",
            "ts": "2026-12-10T22:00:00+06:00",
            "received_at": "2026-12-10T22:00:00+06:00",
            "config": {
                "night_start": "2026-12-10T22:00:00+06:00",
                "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 2,
                "gap_timeout_ms": 100,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}],
                "rules": {"version": "V1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
            },
        }
        assert (await client.post("/decide", json=start)).status_code == 200

        # 1. INTERNAL self-transfer for exact full balance (10000): debit 10000 + credit 10000 -> balance_after = 10000!
        self_tx = _transfer(
            session_id="S-HARD",
            seq=2,
            ts="2026-12-10T22:01:00+06:00",
            amount=10000,
            rail="INTERNAL",
            account_id="A-1",
            cp_account="A-1",
        )
        r2 = await client.post("/decide", json=self_tx)
        assert r2.status_code == 200
        assert r2.json()["decision"] == "APPROVE"
        assert r2.json()["balance_after"] == 10000

        # 2. Switch rules to DECLINE everything at seq 3, then re-send seq 2 duplicate -> MUST still return original APPROVE!
        ru = {
            "session_id": "S-HARD",
            "seq": 3,
            "type": "RULES_UPDATE",
            "ts": "2026-12-10T22:02:00+06:00",
            "received_at": "2026-12-10T22:02:00+06:00",
            "rules": {"version": "V2-DECLINE-ALL", "default": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER"}, "rules": []},
        }
        assert (await client.post("/decide", json=ru)).status_code == 200
        r2_dup = await client.post("/decide", json=dict(self_tx, received_at="2026-12-10T22:09:00+06:00"))
        assert r2_dup.status_code == 200 and r2_dup.json() == r2.json()

        # 3. Double consecutive gaps: seq 4 lost -> seq 5 runs after 100ms; seq 6 lost -> seq 7 runs after 100ms
        r5 = await client.post(
            "/decide",
            json=_transfer("S-HARD", seq=5, ts="2026-12-10T22:04:00+06:00", amount=100),
        )
        assert r5.status_code == 200 and r5.json()["decision"] == "DECLINE"

        r7 = await client.post(
            "/decide",
            json=_transfer("S-HARD", seq=7, ts="2026-12-10T22:06:00+06:00", amount=100),
        )
        assert r7.status_code == 200 and r7.json()["decision"] == "DECLINE"

        # Both lost seq 4 and lost seq 6 arrive late -> 409 STALE_SEQ
        r4 = await client.post(
            "/decide",
            json=_transfer("S-HARD", seq=4, ts="2026-12-10T22:03:00+06:00", amount=100),
        )
        r6 = await client.post(
            "/decide",
            json=_transfer("S-HARD", seq=6, ts="2026-12-10T22:05:00+06:00", amount=100),
        )
        assert r4.status_code == 409 and r4.json() == {"error": "STALE_SEQ"}
        assert r6.status_code == 409 and r6.json() == {"error": "STALE_SEQ"}
