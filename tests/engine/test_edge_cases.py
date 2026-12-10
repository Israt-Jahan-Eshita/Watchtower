"""Edge-case tests: window boundaries, A9 unlisted fields, T31 defaults, T20 ties, parked dups, no-422."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from app import rules_loader
from app.engine import evaluate_ruleset
from app.features import compute_feature
from app.history import EventHistory
from app.ledger import Ledger
from app.main import create_app
from app.validation import parse_timestamp_epoch


def _cust(cid: str = "C-1") -> dict[str, Any]:
    return {
        "id": cid,
        "segment": "GENERAL",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 0,
        "avg_monthly_out": 0,  # Test max(1, avg_monthly_out) when 0!
        "home_geo": "Dhaka",
    }


def test_window_inclusive_boundaries_and_a9_unlisted_field() -> None:
    history = EventHistory()
    # Earlier transfer at exactly t - 10m (22:00:00) and t - 10m - 1s (21:59:59)
    ev_out = {
        "session_id": "S-W",
        "seq": 2,
        "type": "TRANSFER",
        "ts": "2026-12-10T21:59:59+06:00",
        "received_at": "2026-12-10T21:59:59+06:00",
        "customer": _cust(),
        "account_id": "A-1",
        "amount": 15000,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
    }
    ev_in = dict(ev_out, seq=3, ts="2026-12-10T22:00:00+06:00", received_at="2026-12-10T22:00:00+06:00")
    # A9: MFS_CASHOUT carrying an unlisted extra `device_id` must be ignored by f.dev_big_60m!
    mfs_unlisted = {
        "session_id": "S-W",
        "seq": 4,
        "type": "MFS_CASHOUT",
        "ts": "2026-12-10T22:05:00+06:00",
        "received_at": "2026-12-10T22:05:00+06:00",
        "customer": _cust(),
        "account_id": "A-1",
        "amount": 20000,
        "agent_id": "AG-1",
        "geo": "Dhaka",
        "device_id": "D-1",  # unlisted in schema for MFS_CASHOUT
    }

    for ev in (ev_out, ev_in, mfs_unlisted):
        history.append(ev["seq"], parse_timestamp_epoch(ev["ts"]), ev)

    cur = dict(ev_in, seq=5, ts="2026-12-10T22:10:00+06:00", received_at="2026-12-10T22:10:00+06:00")
    t_now = parse_timestamp_epoch(cur["ts"])

    # 10m window = [22:00:00, 22:10:00]: ev_out (21:59:59) excluded, ev_in (22:00:00) + mfs (22:05:00) included = 2
    assert compute_feature("f.out_count_10m", cur, t_now, history) == 2

    # 60m window for f.dev_big_60m: ev_out (21:59:59) + ev_in (22:00:00) = 2; mfs_unlisted ignored (A9)!
    assert compute_feature("f.dev_big_60m", cur, t_now, history) == 2

    # Distinct payers vs senders_to_cp_60m (include_current False vs True)
    cur_other_sender = dict(cur, account_id="A-2", customer=_cust("C-2"))
    assert compute_feature("f.payers_60m", cur_other_sender, t_now, history) == 1  # only A-1 earlier
    assert compute_feature("f.senders_to_cp_60m", cur_other_sender, t_now, history) == 2  # A-1 + current A-2


def test_priority_codepoint_tie_and_card_missing_builtins() -> None:
    ledger = Ledger(
        accounts_cfg=[{"account_id": "A-1", "customer_id": "C-1", "balance": 50000}],
        hold_capacity_per_hour=5,
    )
    history = EventHistory()
    card_ev = {
        "session_id": "S-C",
        "seq": 2,
        "type": "CARD_TXN",
        "ts": "2026-12-10T22:15:00+06:00",
        "received_at": "2026-12-10T22:15:00+06:00",
        "customer": _cust(),
        "account_id": "A-1",
        "amount": 50,
        "card_id": "CARD-1",
        "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"},
        "entry_mode": "ONLINE",
    }
    ts_epoch = parse_timestamp_epoch(card_ev["ts"])

    compiled = {
        "version": "TIE",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-b",
                "priority": 10,
                "enabled": True,
                "when": {"fact": "event.amount", "op": "lte", "value": 100},
                "then": {"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False},
                "stop": False,
            },
            {
                "id": "R-Z",  # 'Z' (90) < 'b' (98) in ASCII codepoint order!
                "priority": 10,
                "enabled": True,
                "when": {
                    "all": [
                        {"fact": "txn.geo_is_home", "op": "is_missing", "value": None},
                        {"fact": "counterparty.confirmed_fraud", "op": "is_missing", "value": None},
                        {"fact": "txn.amount_pct_of_monthly_avg", "op": "eq", "value": 5000},
                    ]
                },
                "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
                "stop": False,
            },
        ],
    }

    res = evaluate_ruleset(compiled, card_ev, ts_epoch, ledger, history)
    assert res.matched_rules == ["R-Z", "R-b"]  # Codepoint tie break!
    # A10: NONE dropped because CARD_TESTING also matched!
    assert res.reason_codes == ["CARD_TESTING"]
    assert res.facts["txn.geo_is_home"] is None
    assert res.facts["counterparty.confirmed_fraud"] is None
    assert res.facts["txn.amount_pct_of_monthly_avg"] == 5000  # (50 * 100) // max(1, 0)


@pytest.mark.asyncio
async def test_default_hold_capacity_default_decline_no_freeze_and_no_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stub compiler omits unknown rule text (ok=False) -> MUST still return 200 ACK, NEVER 422!
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Hold capacity = 0, default = HOLD -> T31: default HOLD still hits Step 5 capacity!
        start_hold = {
            "session_id": "S-DEF-HOLD",
            "seq": 1,
            "type": "SESSION_START",
            "ts": "2026-12-10T22:00:00+06:00",
            "received_at": "2026-12-10T22:00:00+06:00",
            "config": {
                "night_start": "2026-12-10T22:00:00+06:00",
                "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 0,
                "gap_timeout_ms": 150,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}],
                "rules": {
                    "version": "UNKNOWN-RULE",
                    "default": {"decision": "HOLD", "reason": "NONE"},
                    "rules": [
                        {
                            "id": "R-X",
                            "priority": 10,
                            "enabled": True,
                            "text": "Some brand new rule text unknown to stub.",
                        }
                    ],
                },
            },
        }
        r1 = await client.post("/decide", json=start_hold)
        assert r1.status_code == 200 and r1.json()["decision"] == "ACK"

        bill = {
            "session_id": "S-DEF-HOLD",
            "seq": 2,
            "type": "BILL_PAY",
            "ts": "2026-12-10T22:05:00+06:00",
            "received_at": "2026-12-10T22:05:00+06:00",
            "customer": _cust(),
            "account_id": "A-1",
            "amount": 1000,
            "biller_category": "ELECTRICITY",
        }
        r2 = await client.post("/decide", json=bill)
        b2 = r2.json()
        assert b2["decision"] == "APPROVE"
        assert b2["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert b2["matched_rules"] == []
        assert b2["balance_after"] == 9000

        # T31: default DECLINE never freezes!
        start_dec = dict(start_hold, session_id="S-DEF-DEC")
        start_dec["config"] = dict(
            start_hold["config"],
            rules={
                "version": "DEF-DEC",
                "default": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER"},
                "rules": [],
            },
        )
        assert (await client.post("/decide", json=start_dec)).status_code == 200
        r_dec = await client.post("/decide", json=dict(bill, session_id="S-DEF-DEC"))
        b_dec = r_dec.json()
        assert b_dec["decision"] == "DECLINE"
        assert b_dec["reason_codes"] == ["ACCOUNT_TAKEOVER"]
        assert b_dec["actions"] == []
        assert b_dec["balance_after"] == 10000

        # Parked duplicate test: seq 3 arrives first (parks), duplicate seq 3 arrives (shares future),
        # mismatched seq 3 arrives (immediate 409 PAYLOAD_MISMATCH), then seq 2 arrives!
        s_park = dict(start_hold, session_id="S-PARK")
        s_park["config"] = dict(
            start_hold["config"],
            gap_timeout_ms=500,
            rules={"version": "P", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
        )
        assert (await client.post("/decide", json=s_park)).status_code == 200

        ev2 = dict(bill, session_id="S-PARK", seq=2, amount=1000, ts="2026-12-10T22:01:00+06:00")
        ev3 = dict(bill, session_id="S-PARK", seq=3, amount=2000, ts="2026-12-10T22:02:00+06:00")
        ev3_dup = dict(ev3, received_at="2026-12-10T22:02:09+06:00")
        ev3_bad = dict(ev3, amount=2500)

        t_ev3 = asyncio.create_task(client.post("/decide", json=ev3))
        await asyncio.sleep(0.03)
        t_ev3_dup = asyncio.create_task(client.post("/decide", json=ev3_dup))
        await asyncio.sleep(0.03)
        r_bad = await client.post("/decide", json=ev3_bad)
        assert r_bad.status_code == 409 and r_bad.json() == {"error": "PAYLOAD_MISMATCH"}

        r_ev2 = await client.post("/decide", json=ev2)
        r_ev3, r_ev3_dup = await asyncio.gather(t_ev3, t_ev3_dup)
        assert r_ev2.json()["balance_after"] == 9000
        assert r_ev3.json()["balance_after"] == 7000
        assert r_ev3_dup.json() == r_ev3.json()
