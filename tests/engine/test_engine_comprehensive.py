"""Comprehensive tests for Watchtower engine covering traps T1–T41, ledger, features, and ordering."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from app import rules_loader
from app.engine import evaluate_ruleset
from app.history import EventHistory
from app.ledger import Ledger
from app.main import create_app
from app.validation import parse_timestamp_epoch


def _customer(
    cid: str = "C-1",
    segment: str = "SALARIED",
    age_band: str = "26-35",
    avg_monthly_out: int = 30000,
    home_geo: str = "Dhaka",
) -> dict[str, Any]:
    return {
        "id": cid,
        "segment": segment,
        "age_band": age_band,
        "account_age_days": 365,
        "last_active_days": 2,
        "avg_monthly_out": avg_monthly_out,
        "home_geo": home_geo,
    }


def _session_start(
    session_id: str = "S-1",
    accounts: list[dict[str, Any]] | None = None,
    hold_capacity: int = 2,
    gap_timeout_ms: int = 150,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": hold_capacity,
            "gap_timeout_ms": gap_timeout_ms,
            "accounts": accounts
            if accounts is not None
            else [
                {"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                {"account_id": "A-2", "customer_id": "C-2", "balance": 20000},
            ],
            "rules": rules
            if rules is not None
            else {
                "version": "V1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }


def _transfer(
    session_id: str = "S-1",
    seq: int = 2,
    ts: str = "2026-12-10T22:10:00+06:00",
    account_id: str = "A-1",
    customer_id: str = "C-1",
    amount: int = 5000,
    rail: str = "NPSB",
    cp_account: str = "X-99",
    first_seen: str | None = None,
    geo: str = "Dhaka",
    device_id: str = "D-1",
    memo: str | None = "rent",
    include_memo: bool = True,
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "session_id": session_id,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": _customer(cid=customer_id),
        "account_id": account_id,
        "amount": amount,
        "rail": rail,
        "device_id": device_id,
        "geo": geo,
        "counterparty": {
            "account_id": cp_account,
            "bank": "Test Bank",
            "name": "Payee",
            "first_seen": first_seen,
        },
    }
    if include_memo:
        ev["memo"] = memo
    return ev


@pytest.mark.asyncio
async def test_http_and_validation_traps() -> None:
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # T1: /health
        r = await client.get("/health")
        assert r.status_code == 200 and r.json() == {"status": "ok"}

        # T2: raw bytes regardless of Content-Type; invalid JSON & non-object JSON -> MALFORMED_JSON
        r = await client.post("/decide", content=b"not json", headers={"Content-Type": "text/plain"})
        assert r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"}

        r = await client.post("/decide", content=b"[1, 2, 3]", headers={"Content-Type": "application/json"})
        assert r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"}

        r = await client.post(
            "/decide",
            content=b'{"session_id":"S-1","seq":1,"type":"SESSION_START","ts":"2026-12-10T22:00:00+06:00","received_at":"2026-12-10T22:00:00+06:00","config":{"night_start":"2026-12-10T22:00:00+06:00","night_end":"2026-12-11T04:00:00+06:00","hold_capacity_per_hour":2,"gap_timeout_ms":150,"accounts":[{"account_id":"A-1","customer_id":"C-1","balance":50000}],"rules":{"version":"V1","default":{"decision":"APPROVE","reason":"NONE"},"rules":[]}}}',
            headers={"Content-Type": "text/plain"},
        )
        assert r.status_code == 200 and r.json()["decision"] == "ACK"

        # UNKNOWN_TYPE
        bad_type = _transfer(seq=2)
        bad_type["type"] = "WIRE_MAGIC"
        r = await client.post("/decide", json=bad_type)
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_TYPE"}

        # UNKNOWN_SESSION
        r = await client.post("/decide", json=_transfer(session_id="NOPE", seq=2))
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_SESSION"}

        # T3: counterparty.first_seen key missing -> MISSING_FIELD, null -> valid
        missing_fs = _transfer(seq=2)
        del missing_fs["counterparty"]["first_seen"]
        r = await client.post("/decide", json=missing_fs)
        assert r.status_code == 400 and r.json() == {"error": "MISSING_FIELD"}

        # T4: bool is not int (amount=True), float amount=5.0, 0 amount, bad ts, bad rail
        for bad_amt in (True, False, 0, -10, 5.0, "100"):
            ev = _transfer(seq=2)
            ev["amount"] = bad_amt
            r = await client.post("/decide", json=ev)
            assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        bad_ts = _transfer(seq=2, ts="2026-02-30T22:10:00+06:00")
        r = await client.post("/decide", json=bad_ts)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        bad_tz = _transfer(seq=2, ts="2026-12-10T22:10:00Z")
        r = await client.post("/decide", json=bad_tz)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        bad_rail = _transfer(seq=2, rail="SWIFT")
        r = await client.post("/decide", json=bad_rail)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        # UNKNOWN_ACCOUNT (source and INTERNAL receiver)
        r = await client.post("/decide", json=_transfer(seq=2, account_id="A-999"))
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_ACCOUNT"}

        r = await client.post("/decide", json=_transfer(seq=2, rail="INTERNAL", cp_account="A-999"))
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_ACCOUNT"}

        # T5 & T6: invalid events did NOT consume seq=2; extra unknown fields ignored; memo omitted ok
        valid_ev = _transfer(seq=2, include_memo=False)
        valid_ev["extra_mystery_field"] = {"nested": 123}
        r = await client.post("/decide", json=valid_ev)
        assert r.status_code == 200
        assert r.json()["decision"] == "APPROVE"
        assert r.json()["balance_after"] == 45000


@pytest.mark.asyncio
async def test_ordering_gap_timeout_duplicates_stale_and_inflight_compile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app()

    # Slow compiler (300ms) > gap_timeout_ms (120ms) to prove T33: arrived in-flight seq is NOT given up!
    async def slow_compile(ruleset: dict[str, Any], budget_s: float = 5.0) -> dict[str, Any]:
        _ = budget_s
        if ruleset.get("version") == "SLOW-R2":
            await asyncio.sleep(0.30)
        return {
            "ok": True,
            "compiled": {
                "version": ruleset.get("version", ""),
                "default": ruleset.get("default", {"decision": "APPROVE", "reason": "NONE"}),
                "rules": [],
            },
            "warnings": [],
        }

    monkeypatch.setattr(rules_loader, "get_compiler", lambda: slow_compile)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        start = _session_start(session_id="S-ORD", gap_timeout_ms=120)
        r = await client.post("/decide", json=start)
        assert r.status_code == 200

        # T38: SESSION_START duplicate (with different received_at, A4) -> same ACK; different payload -> 409
        start_dup = _session_start(session_id="S-ORD", gap_timeout_ms=120)
        start_dup["received_at"] = "2026-12-10T22:00:05+06:00"
        r = await client.post("/decide", json=start_dup)
        assert r.status_code == 200 and r.json()["decision"] == "ACK"

        start_mod = _session_start(session_id="S-ORD", gap_timeout_ms=999)
        r = await client.post("/decide", json=start_mod)
        assert r.status_code == 409 and r.json() == {"error": "PAYLOAD_MISMATCH"}

        # T33: seq 2 is slow RULES_UPDATE (300ms), seq 3 arrives at 30ms; gap_timeout is 120ms.
        # seq 2 MUST NOT be given up; both must succeed in order.
        ru = {
            "session_id": "S-ORD",
            "seq": 2,
            "type": "RULES_UPDATE",
            "ts": "2026-12-10T22:01:00+06:00",
            "received_at": "2026-12-10T22:01:00+06:00",
            "rules": {
                "version": "SLOW-R2",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        }
        t3 = _transfer(session_id="S-ORD", seq=3, ts="2026-12-10T22:02:00+06:00", amount=1000)

        async def _send_t3() -> httpx.Response:
            await asyncio.sleep(0.03)
            return await client.post("/decide", json=t3)

        r2, r3 = await asyncio.gather(
            client.post("/decide", json=ru),
            _send_t3(),
        )
        assert r2.status_code == 200 and r2.json()["decision"] == "ACK"
        assert r3.status_code == 200 and r3.json()["balance_after"] == 99000

        # T9 & T37: duplicate seq 3 returns exact stored response; altered seq 3 -> PAYLOAD_MISMATCH
        t3_dup = dict(t3)
        t3_dup["received_at"] = "2026-12-10T22:05:00+06:00"
        r = await client.post("/decide", json=t3_dup)
        assert r.status_code == 200 and r.json() == r3.json()

        t3_diff = dict(t3)
        t3_diff["amount"] = 2000
        r = await client.post("/decide", json=t3_diff)
        assert r.status_code == 409 and r.json() == {"error": "PAYLOAD_MISMATCH"}

        # T8: seq 4 is lost; seq 5 arrives -> waits ~120ms -> gives up seq 4 -> processes seq 5
        t5 = _transfer(session_id="S-ORD", seq=5, ts="2026-12-10T22:04:00+06:00", amount=2000)
        r5 = await client.post("/decide", json=t5)
        assert r5.status_code == 200 and r5.json()["balance_after"] == 97000

        # Late copy of lost seq 4 -> 409 STALE_SEQ
        t4_late = _transfer(session_id="S-ORD", seq=4, ts="2026-12-10T22:03:00+06:00", amount=500)
        r4 = await client.post("/decide", json=t4_late)
        assert r4.status_code == 409 and r4.json() == {"error": "STALE_SEQ"}

        # SESSION_END then late seq 7 -> 409 STALE_SEQ (A5)
        end_ev = {
            "session_id": "S-ORD",
            "seq": 6,
            "type": "SESSION_END",
            "ts": "2026-12-10T22:05:00+06:00",
            "received_at": "2026-12-10T22:05:00+06:00",
        }
        r6 = await client.post("/decide", json=end_ev)
        assert r6.status_code == 200
        r7 = await client.post("/decide", json=_transfer(session_id="S-ORD", seq=7, ts="2026-12-10T22:06:00+06:00"))
        assert r7.status_code == 409 and r7.json() == {"error": "STALE_SEQ"}


@pytest.mark.asyncio
async def test_pipeline_holds_capacity_freeze_internal_verdict_and_rush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Custom compiled rules:
    # - R1 (prio 10, stop=false): amount >= 50000 -> DECLINE ACCOUNT_TAKEOVER freeze=True
    # - R2 (prio 20, stop=false): amount >= 10000 -> HOLD MULE_ACTIVITY
    async def custom_compile(ruleset: dict[str, Any], budget_s: float = 5.0) -> dict[str, Any]:
        _ = budget_s
        return {
            "ok": True,
            "compiled": {
                "version": ruleset.get("version", "R1"),
                "default": ruleset.get("default", {"decision": "APPROVE", "reason": "NONE"}),
                "rules": [
                    {
                        "id": "R-FREEZE",
                        "priority": 10,
                        "enabled": True,
                        "when": {"fact": "event.amount", "op": "gte", "value": 50000},
                        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
                        "stop": False,
                    },
                    {
                        "id": "R-HOLD",
                        "priority": 20,
                        "enabled": True,
                        "when": {"fact": "event.amount", "op": "gte", "value": 10000},
                        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
                        "stop": False,
                    },
                ],
            },
            "warnings": [],
        }

    monkeypatch.setattr(rules_loader, "get_compiler", lambda: custom_compile)
    app = create_app()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Hold capacity = 1 per Dhaka hour
        start = _session_start(
            session_id="S-MONEY",
            accounts=[
                {"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                {"account_id": "A-2", "customer_id": "C-2", "balance": 10000},
            ],
            hold_capacity=1,
            gap_timeout_ms=500,
        )
        assert (await client.post("/decide", json=start)).status_code == 200

        # seq 2: INTERNAL transfer 15000 at 22:59:59 -> HOLD (reserves 15000, consumes hour 22 slot)
        # Receiver A-2 NOT credited yet!
        r2 = await client.post(
            "/decide",
            json=_transfer(
                session_id="S-MONEY",
                seq=2,
                ts="2026-12-10T22:59:59+06:00",
                account_id="A-1",
                amount=15000,
                rail="INTERNAL",
                cp_account="A-2",
            ),
        )
        b2 = r2.json()
        assert b2["decision"] == "HOLD"
        assert b2["balance_after"] == 85000
        assert b2["matched_rules"] == ["R-HOLD"]

        # seq 3: Second HOLD in SAME Dhaka hour (22) -> HOLD_CAPACITY_EXCEEDED -> APPROVE!
        # Matched rules kept; money debited!
        r3 = await client.post(
            "/decide",
            json=_transfer(
                session_id="S-MONEY",
                seq=3,
                ts="2026-12-10T22:59:59+06:00",
                account_id="A-1",
                amount=12000,
                rail="NPSB",
                cp_account="X-1",
            ),
        )
        b3 = r3.json()
        assert b3["decision"] == "APPROVE"
        assert b3["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert b3["matched_rules"] == ["R-HOLD"]
        assert b3["balance_after"] == 73000

        # seq 4: Next Dhaka hour (23:00:00) has fresh capacity -> HOLD succeeds!
        r4 = await client.post(
            "/decide",
            json=_transfer(
                session_id="S-MONEY",
                seq=4,
                ts="2026-12-10T23:00:00+06:00",
                account_id="A-1",
                amount=10000,
                rail="NPSB",
                cp_account="X-FRAUD",
            ),
        )
        assert r4.json()["decision"] == "HOLD"
        assert r4.json()["balance_after"] == 63000

        # seq 5: FRAUD verdict on seq 4 -> releases 10000 back to A-1 (73000) & marks X-FRAUD
        # Capacity in hour 23 does NOT come back!
        r5 = await client.post(
            "/decide",
            json={
                "session_id": "S-MONEY",
                "seq": 5,
                "type": "ANALYST_VERDICT",
                "ts": "2026-12-10T23:01:00+06:00",
                "received_at": "2026-12-10T23:01:00+06:00",
                "ref_seq": 4,
                "verdict": "FRAUD",
            },
        )
        assert r5.status_code == 200 and r5.json()["decision"] == "ACK"

        # seq 6: Another 10000 in hour 23 -> capacity NOT restored -> HOLD_CAPACITY_EXCEEDED!
        r6 = await client.post(
            "/decide",
            json=_transfer(
                session_id="S-MONEY",
                seq=6,
                ts="2026-12-10T23:02:00+06:00",
                account_id="A-1",
                amount=10000,
                rail="NPSB",
                cp_account="X-2",
            ),
        )
        assert r6.json()["decision"] == "APPROVE"
        assert r6.json()["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert r6.json()["balance_after"] == 63000

        # seq 7: Freeze A-2 by sending 50000 (first credit A-2 with SALARY_CREDIT so it has funds)
        r7 = await client.post(
            "/decide",
            json={
                "session_id": "S-MONEY",
                "seq": 7,
                "type": "SALARY_CREDIT",
                "ts": "2026-12-10T23:03:00+06:00",
                "received_at": "2026-12-10T23:03:00+06:00",
                "customer": _customer(cid="C-2"),
                "account_id": "A-2",
                "amount": 60000,
                "source": "ACME",
            },
        )
        assert r7.json()["balance_after"] == 70000

        # seq 8: A-2 sends 55000 -> matches BOTH R-FREEZE (DECLINE) and R-HOLD (HOLD)
        # A1: DECLINE wins; A2: ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY"]; freeze action fires!
        r8 = await client.post(
            "/decide",
            json=_transfer(
                session_id="S-MONEY",
                seq=8,
                ts="2026-12-10T23:04:00+06:00",
                account_id="A-2",
                customer_id="C-2",
                amount=55000,
            ),
        )
        b8 = r8.json()
        assert b8["decision"] == "DECLINE"
        assert b8["reason_codes"] == ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY"]
        assert b8["matched_rules"] == ["R-FREEZE", "R-HOLD"]
        assert b8["actions"] == [{"type": "FREEZE", "account_id": "A-2"}]
        assert b8["balance_after"] == 70000

        # seq 9: A-2 is frozen -> LEGIT verdict on held INTERNAL seq 2 STILL credits frozen A-2! (T36)
        r9 = await client.post(
            "/decide",
            json={
                "session_id": "S-MONEY",
                "seq": 9,
                "type": "ANALYST_VERDICT",
                "ts": "2026-12-10T23:05:00+06:00",
                "received_at": "2026-12-10T23:05:00+06:00",
                "ref_seq": 2,
                "verdict": "LEGIT",
            },
        )
        assert r9.status_code == 200

        # seq 10: Money-out from frozen A-2 -> step 2 ACCOUNT_FROZEN with balance 85000 (70000 + 15000)
        r10 = await client.post(
            "/decide",
            json=_transfer(
                session_id="S-MONEY",
                seq=10,
                ts="2026-12-10T23:06:00+06:00",
                account_id="A-2",
                customer_id="C-2",
                amount=100,
            ),
        )
        b10 = r10.json()
        assert b10["decision"] == "DECLINE"
        assert b10["reason_codes"] == ["ACCOUNT_FROZEN"]
        assert b10["matched_rules"] == []
        assert b10["balance_after"] == 85000
        assert "facts" not in b10


@pytest.mark.asyncio
async def test_concurrency_rush_and_session_isolation() -> None:
    """T11 & T12: 30 concurrent transfers on one account never overspend; two sessions isolated."""
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Session A: balance 10000, 30 concurrent transfers of 1000 each -> exactly 10 APPROVE, 20 INSUFFICIENT_FUNDS
        s_a = _session_start(
            session_id="S-RUSH-A",
            accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}],
            gap_timeout_ms=1000,
        )
        s_b = _session_start(
            session_id="S-RUSH-B",
            accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 5000}],
            gap_timeout_ms=1000,
        )
        await client.post("/decide", json=s_a)
        await client.post("/decide", json=s_b)

        rush_events = [
            _transfer(
                session_id="S-RUSH-A",
                seq=i + 2,
                ts=f"2026-12-10T22:10:{i:02d}+06:00",
                account_id="A-1",
                amount=1000,
            )
            for i in range(30)
        ]
        # Send all 30 simultaneously in reversed order to stress ordering + ledger lock!
        resps = await asyncio.gather(
            *(client.post("/decide", json=ev) for ev in reversed(rush_events))
        )
        decisions = [r.json()["decision"] for r in resps]
        assert decisions.count("APPROVE") == 10
        assert decisions.count("DECLINE") == 20
        balances = sorted(r.json()["balance_after"] for r in resps)
        assert min(balances) == 0

        # Session B (same account_id A-1) is completely untouched!
        rb = await client.post(
            "/decide",
            json=_transfer(session_id="S-RUSH-B", seq=2, account_id="A-1", amount=5000),
        )
        assert rb.json()["decision"] == "APPROVE"
        assert rb.json()["balance_after"] == 0


def test_rule_engine_operators_features_and_traps() -> None:
    """Direct unit tests for T7, T20–T32, T35, T40: operators, strict types, features, built-ins."""
    ledger = Ledger(
        accounts_cfg=[{"account_id": "A-1", "customer_id": "C-1", "balance": 10_000_000_000}],
        hold_capacity_per_hour=5,
    )
    history = EventHistory()

    # Add beneficiary at 22:00:00
    ben_ev = {
        "session_id": "S-U",
        "seq": 2,
        "type": "BENEFICIARY_ADD",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "customer": _customer(),
        "beneficiary": {"account_id": "X-99", "bank": "B", "name": "N"},
    }
    history.append(2, parse_timestamp_epoch(ben_ev["ts"]), ben_ev)

    # Earlier transfer 1 with memo "old memo" at 22:05:00
    t1 = _transfer(seq=3, ts="2026-12-10T22:05:00+06:00", amount=2000, memo="old memo")
    history.append(3, parse_timestamp_epoch(t1["ts"]), t1)

    # Earlier transfer 2 WITHOUT memo at 22:08:00 (T27: f.last_memo MUST be None, NOT "old memo"!)
    t2 = _transfer(seq=4, ts="2026-12-10T22:08:00+06:00", amount=3000, include_memo=False)
    history.append(4, parse_timestamp_epoch(t2["ts"]), t2)

    # Earlier LOGIN at 22:09:00 (for f.cust_amt_60m skipping non-amount events)
    login = {
        "session_id": "S-U",
        "seq": 5,
        "type": "LOGIN",
        "ts": "2026-12-10T22:09:00+06:00",
        "received_at": "2026-12-10T22:09:00+06:00",
        "customer": _customer(),
        "device_id": "D-1",
        "geo": "Dhaka",
        "success": False,
    }
    history.append(5, parse_timestamp_epoch(login["ts"]), login)

    # Current transfer at 22:15:59 (15 mins 59s since beneficiary add -> floor 15)
    # Large 64-bit amount + Bangla memo (NFC normalization test)
    cur = _transfer(
        seq=6,
        ts="2026-12-10T22:15:59+06:00",
        amount=5_000_000_000,
        cp_account="X-99",
        first_seen="2026-12-01",
        memo="জরুরি টাকা পাঠাও",
    )
    ts_epoch = parse_timestamp_epoch(cur["ts"])

    compiled = {
        "version": "U1",
        "default": {"decision": "HOLD", "reason": "NONE"},
        "rules": [
            # Disabled rule: its fact f.bills_20m MUST NOT appear in facts!
            {
                "id": "R-DISABLED",
                "priority": 1,
                "enabled": False,
                "when": {"fact": "f.bills_20m", "op": "gte", "value": 0},
                "then": {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": False},
                "stop": True,
            },
            # Stop rule that matches on Bangla contains_any & strict bool != int test
            {
                "id": "R-STOP",
                "priority": 10,
                "enabled": True,
                "when": {
                    "all": [
                        {"fact": "event.memo", "op": "contains_any", "value": ["টাকা"]},
                        # Strict type: bool == 1 MUST be False -> not(...) is True!
                        {"not": {"fact": "counterparty.is_new", "op": "eq", "value": 0}},
                        # Unknown fact is missing -> is_missing is True; not in facts dict!
                        {"fact": "unknown.magic_score", "op": "is_missing", "value": None},
                        # neq on mismatched type (bool vs int) is False -> not(...) is True!
                        {"not": {"fact": "counterparty.confirmed_fraud", "op": "neq", "value": 1}},
                        # Empty not_in on present fact -> True
                        {"fact": "event.rail", "op": "not_in", "value": []},
                    ]
                },
                "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
                "stop": True,
            },
            # Rule AFTER stop rule: NEVER evaluated, yet its facts MUST still appear in `facts` (T30)!
            {
                "id": "R-AFTER-STOP",
                "priority": 20,
                "enabled": True,
                "when": {
                    "all": [
                        {"fact": "f.last_memo", "op": "is_missing", "value": None},
                        {"fact": "f.cust_amt_60m", "op": "gte", "value": 5000},
                        {"fact": "f.out_sum_30m_inc", "op": "gte", "value": 5_000_005_000},
                        {"fact": "f.card_count_10m", "op": "gte", "value": 0},
                        {"fact": "counterparty.first_seen_days", "op": "eq", "value": 9},
                        {"fact": "counterparty.mins_since_beneficiary_add", "op": "eq", "value": 15},
                        {"fact": "txn.amount_pct_of_monthly_avg", "op": "gt", "value": 100},
                        {"fact": "account.balance", "op": "eq", "value": 10_000_000_000},
                        {"fact": "txn.hour", "op": "eq", "value": 22},
                        {"fact": "txn.geo_is_home", "op": "eq", "value": True},
                    ]
                },
                "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
                "stop": False,
            },
        ],
    }

    res = evaluate_ruleset(compiled, cur, ts_epoch, ledger, history)
    assert res.decision == "HOLD"
    assert res.reason_codes == ["SOCIAL_ENGINEERING_SCAM"]
    assert res.matched_rules == ["R-STOP"]
    assert res.should_freeze is False

    # Verify T23, T25, T27, T30, T35, T40 on `facts`:
    assert "f.bills_20m" not in res.facts  # disabled rule excluded
    assert "event.memo" not in res.facts  # event.* excluded
    assert "unknown.magic_score" not in res.facts  # unknown.* excluded
    assert res.facts["counterparty.is_new"] is False
    assert res.facts["counterparty.confirmed_fraud"] is False  # T35: False, not None
    assert res.facts["f.last_memo"] is None  # T27: latest transfer had no memo
    assert res.facts["f.cust_amt_60m"] == 5000  # T27: LOGIN skipped, 2000+3000
    assert res.facts["f.out_sum_30m_inc"] == 5_000_005_000  # include_current=True + 64-bit int
    assert res.facts["f.card_count_10m"] is None  # T25: TRANSFER has no card_id -> None, NOT 0!
    assert res.facts["counterparty.first_seen_days"] == 9  # 2026-12-10 - 2026-12-01
    assert res.facts["counterparty.mins_since_beneficiary_add"] == 15  # floor(15m59s)
    assert res.facts["txn.amount_pct_of_monthly_avg"] == (5_000_000_000 * 100) // 30000
    assert res.facts["account.balance"] == 10_000_000_000
    assert res.facts["txn.hour"] == 22
    assert res.facts["txn.geo_is_home"] is True
