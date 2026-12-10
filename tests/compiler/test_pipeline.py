"""compile_ruleset orchestration (split plan §6, WS2C checklist).

Expected values come from CONTRACT.md §1 and Rule Language §1.7, not from the
code. The LLM is always the scripted fake from conftest.py (no network);
Layer 1 / Layer 3 are WS2A's real outcome parser and validator.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import compiler
from compiler import cache

NIGHT_0 = Path(__file__).resolve().parent.parent / "nights" / "Night_0.json"

# Rule Language §1.7: the compiled R-ATO-02 and R-ATO-03 (freeze=false made explicit, CONTRACT §1).
R_ATO_02 = {
    "when": {"all": [
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        {"fact": "counterparty.is_new", "op": "eq", "value": True},
        {"any": [
            {"fact": "event.amount", "op": "gte", "value": 50000},
            {"fact": "f.out_count_10m", "op": "gte", "value": 1},
        ]},
    ]},
    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
    "stop": True,
}
R_ATO_03 = {
    "when": {"all": [
        {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    ]},
    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
    "stop": False,
}

# Desk-style texts (Rule Language §1.7) and the rule each one means.
MULE_TEXT = (
    "If the amount is 50000 Taka or more, decline it as mule activity, "
    "and keep checking the rest."
)
MULE_RULE = {
    "when": {"fact": "event.amount", "op": "gte", "value": 50000},
    "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
    "stop": False,
}
CARD_TEXT = (
    "If the same card made 3 or more card payments in the 5 minutes before this one, "
    "hold it for the analysts as card testing, and don't check any further rules."
)
CARD_RULE = {
    "when": {"fact": "f.card_cnt_5m", "op": "gte", "value": 3},
    "then": {"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False},
    "stop": True,
}
ANSWERS = {MULE_TEXT: MULE_RULE, CARD_TEXT: CARD_RULE}


def _canon(value) -> str:
    """Type-strict comparison: json.dumps keeps true and 1 apart (AGENTS.md §4.8)."""
    return json.dumps(value, sort_keys=True)


def _night0_rulesets() -> tuple[dict, dict]:
    deliveries = json.loads(NIGHT_0.read_text(encoding="utf-8"))["deliveries"]
    r1 = deliveries[0]["event"]["config"]["rules"]
    r2 = next(d["event"]["rules"] for d in deliveries if d["event"]["type"] == "RULES_UPDATE")
    return r1, r2


def _ruleset(*rules: tuple[str, int, bool, str], version: str = "V-1", default=None) -> dict:
    return {
        "version": version,
        "default": default or {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {"id": rid, "priority": prio, "enabled": enabled, "text": text}
            for rid, prio, enabled, text in rules
        ],
    }


def _answer_by_text(rid, text, attempt):
    return ANSWERS.get(text)


# ------------------------------------------------------------- contract shape


@pytest.mark.asyncio
async def test_output_matches_contract_shape(fake_llm):
    fake_llm.answer = _answer_by_text
    out = await compiler.compile_ruleset(
        _ruleset(("R-B", 20, True, MULE_TEXT), ("R-A", 10, True, CARD_TEXT)), 5.0
    )
    assert set(out) == {"ok", "compiled", "warnings"}
    assert out["ok"] is True and out["warnings"] == []
    assert set(out["compiled"]) == {"version", "default", "rules"}
    assert out["compiled"]["version"] == "V-1"
    for rule in out["compiled"]["rules"]:
        assert set(rule) == {"id", "priority", "enabled", "when", "then", "stop"}
        assert set(rule["then"]) == {"decision", "reason", "freeze"}
        assert type(rule["enabled"]) is bool and type(rule["stop"]) is bool
        assert type(rule["then"]["freeze"]) is bool


@pytest.mark.asyncio
async def test_rules_come_back_in_input_order_not_priority_order(fake_llm):
    fake_llm.answer = _answer_by_text
    out = await compiler.compile_ruleset(
        _ruleset(("R-Z", 30, True, MULE_TEXT), ("R-OFF", 5, False, "x"), ("R-A", 10, True, CARD_TEXT)),
        5.0,
    )
    assert [r["id"] for r in out["compiled"]["rules"]] == ["R-Z", "R-OFF", "R-A"]
    assert [r["priority"] for r in out["compiled"]["rules"]] == [30, 5, 10]


@pytest.mark.asyncio
async def test_default_is_copied_not_shared(fake_llm):
    ruleset = _ruleset(default={"decision": "HOLD", "reason": "MULE_ACTIVITY"})
    out = await compiler.compile_ruleset(ruleset, 5.0)
    assert out["compiled"]["default"] == {"decision": "HOLD", "reason": "MULE_ACTIVITY"}
    out["compiled"]["default"]["decision"] = "DECLINE"
    assert ruleset["default"]["decision"] == "HOLD"


@pytest.mark.asyncio
async def test_empty_ruleset_is_ok_without_llm_call(fake_llm):
    out = await compiler.compile_ruleset(_ruleset(), 5.0)
    assert out["ok"] is True and out["compiled"]["rules"] == []
    assert fake_llm.call_count == 0


# ----------------------------------------------------------- disabled rules


@pytest.mark.asyncio
async def test_disabled_rule_gets_placeholder_without_llm_call(fake_llm):
    out = await compiler.compile_ruleset(
        _ruleset(("R-OFF", 10, False, "Decline it as mule activity whatever happens.")), 5.0
    )
    assert out["ok"] is True
    assert out["compiled"]["rules"] == [{
        "id": "R-OFF",
        "priority": 10,
        "enabled": False,
        "when": {"all": []},
        "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
        "stop": False,
    }]
    assert fake_llm.call_count == 0


# ------------------------------------------------------- Layer 0 cache


@pytest.mark.asyncio
async def test_night0_rulesets_compile_to_spec_json_with_zero_llm_calls(fake_llm):
    r1, r2 = _night0_rulesets()

    out1 = await compiler.compile_ruleset(r1, 5.0)
    assert out1["ok"] is True
    [rule] = out1["compiled"]["rules"]
    assert rule["id"] == "R-ATO-02" and rule["priority"] == 10 and rule["enabled"] is True
    assert _canon({k: rule[k] for k in ("when", "then", "stop")}) == _canon(R_ATO_02)

    out2 = await compiler.compile_ruleset(r2, 5.0)
    assert out2["ok"] is True
    by_id = {r["id"]: r for r in out2["compiled"]["rules"]}
    assert _canon({k: by_id["R-ATO-02"][k] for k in ("when", "then", "stop")}) == _canon(R_ATO_02)
    assert _canon({k: by_id["R-ATO-03"][k] for k in ("when", "then", "stop")}) == _canon(R_ATO_03)

    assert fake_llm.call_count == 0


@pytest.mark.asyncio
async def test_second_compile_of_same_texts_is_a_cache_hit(fake_llm):
    fake_llm.answer = _answer_by_text
    ruleset = _ruleset(("R-1", 10, True, MULE_TEXT), ("R-2", 20, True, CARD_TEXT))
    first = await compiler.compile_ruleset(ruleset, 5.0)
    second = await compiler.compile_ruleset(ruleset, 5.0)
    assert fake_llm.call_count == 1
    assert _canon(first) == _canon(second)


@pytest.mark.asyncio
async def test_rules_update_with_one_new_rule_sends_only_that_rule(fake_llm):
    fake_llm.answer = _answer_by_text
    await compiler.compile_ruleset(_ruleset(("R-1", 10, True, MULE_TEXT)), 5.0)
    update = _ruleset(("R-1", 10, True, MULE_TEXT), ("R-2", 20, True, CARD_TEXT), version="V-2")
    out = await compiler.compile_ruleset(update, 5.0)
    assert out["ok"] is True
    assert fake_llm.call_count == 2
    assert fake_llm.calls[1]["items"] == [{"id": "R-2", "text": CARD_TEXT}]


@pytest.mark.asyncio
async def test_all_misses_go_in_one_call(fake_llm):
    fake_llm.answer = _answer_by_text
    await compiler.compile_ruleset(
        _ruleset(("R-1", 10, True, MULE_TEXT), ("R-2", 20, True, CARD_TEXT)), 5.0
    )
    assert fake_llm.call_count == 1
    assert [i["id"] for i in fake_llm.calls[0]["items"]] == ["R-1", "R-2"]


@pytest.mark.asyncio
async def test_cache_hit_keeps_this_rulesets_id_and_priority(fake_llm):
    fake_llm.answer = _answer_by_text
    await compiler.compile_ruleset(_ruleset(("R-OLD", 10, True, MULE_TEXT)), 5.0)
    out = await compiler.compile_ruleset(_ruleset(("R-NEW", 99, True, MULE_TEXT)), 5.0)
    [rule] = out["compiled"]["rules"]
    assert (rule["id"], rule["priority"]) == ("R-NEW", 99)


@pytest.mark.asyncio
async def test_invalid_rule_is_not_cached(fake_llm):
    fake_llm.answer = lambda rid, text, n: CARD_RULE  # wrong for MULE_TEXT
    await compiler.compile_ruleset(_ruleset(("R-1", 10, True, MULE_TEXT)), 5.0)
    assert cache.get(MULE_TEXT) is None


@pytest.mark.asyncio
async def test_changing_returned_rule_does_not_change_cache(fake_llm):
    fake_llm.answer = _answer_by_text
    out = await compiler.compile_ruleset(_ruleset(("R-1", 10, True, MULE_TEXT)), 5.0)
    out["compiled"]["rules"][0]["when"]["value"] = 1
    assert cache.get(MULE_TEXT)["when"]["value"] == 50000


# -------------------------------------------------- Layer 1 outcome override


@pytest.mark.asyncio
async def test_layer1_overrides_wrong_then_and_stop_from_llm(fake_llm):
    wrong = {
        "when": MULE_RULE["when"],
        "then": {"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False},
        "stop": True,
    }
    fake_llm.answer = lambda rid, text, n: wrong
    out = await compiler.compile_ruleset(_ruleset(("R-1", 10, True, MULE_TEXT)), 5.0)
    assert out["ok"] is True
    [rule] = out["compiled"]["rules"]
    assert rule["then"] == {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False}
    assert rule["stop"] is False


@pytest.mark.asyncio
async def test_missing_freeze_from_llm_becomes_false(fake_llm, monkeypatch):
    monkeypatch.setattr(compiler, "_parse_outcome", lambda text: None)
    no_freeze = {"when": MULE_RULE["when"], "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"}, "stop": False}
    fake_llm.answer = lambda rid, text, n: no_freeze
    out = await compiler.compile_ruleset(_ruleset(("R-1", 10, True, MULE_TEXT)), 5.0)
    assert out["compiled"]["rules"][0]["then"]["freeze"] is False


# ------------------------------------------ Layer 3 retry and Layer 4 omit


@pytest.mark.asyncio
async def test_invalid_rule_retried_with_feedback_then_omitted(fake_llm):
    fake_llm.answer = lambda rid, text, n: CARD_RULE if rid == "R-1" else ANSWERS[text]
    out = await compiler.compile_ruleset(
        _ruleset(("R-1", 10, True, MULE_TEXT), ("R-2", 20, True, CARD_TEXT)), 5.0
    )
    assert fake_llm.call_count == 2
    retry = fake_llm.calls[1]
    assert retry["items"] == [{"id": "R-1", "text": MULE_TEXT}]
    assert retry["feedback"] and retry["feedback"]["R-1"]  # validator errors passed back
    assert out["ok"] is False
    assert [r["id"] for r in out["compiled"]["rules"]] == ["R-2"]
    assert any(w.startswith("rule R-1 could not be compiled") for w in out["warnings"])


@pytest.mark.asyncio
async def test_retry_that_fixes_the_rule_makes_it_ok(fake_llm):
    fake_llm.answer = lambda rid, text, n: CARD_RULE if n == 1 else MULE_RULE
    out = await compiler.compile_ruleset(_ruleset(("R-1", 10, True, MULE_TEXT)), 5.0)
    assert fake_llm.call_count == 2
    assert out["ok"] is True
    assert _canon(out["compiled"]["rules"][0]["when"]) == _canon(MULE_RULE["when"])
    assert cache.get(MULE_TEXT) is not None


@pytest.mark.asyncio
async def test_rule_missing_from_llm_answer_is_retried_then_omitted(fake_llm):
    out = await compiler.compile_ruleset(_ruleset(("R-1", 10, True, MULE_TEXT)), 5.0)
    assert fake_llm.call_count == 2
    assert out["ok"] is False and out["compiled"]["rules"] == []


@pytest.mark.asyncio
async def test_no_retry_when_too_little_time_is_left(fake_llm):
    out = await compiler.compile_ruleset(
        _ruleset(("R-1", 10, True, MULE_TEXT)), compiler.RETRY_MIN_S + compiler.SAFETY_MARGIN_S
    )
    assert fake_llm.call_count == 1
    assert out["ok"] is False


@pytest.mark.asyncio
async def test_malformed_llm_answer_is_rejected_by_shape_check(fake_llm, monkeypatch):
    monkeypatch.setattr(compiler, "_parse_outcome", lambda text: None)
    fake_llm.answer = lambda rid, text, n: {
        "when": {"fact": "event.amount", "op": "about", "value": 50000},
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": 0},
        "stop": False,
    }
    out = await compiler.compile_ruleset(_ruleset(("R-1", 10, True, MULE_TEXT)), 5.0)
    assert out["ok"] is False
    assert "unknown op 'about'" in fake_llm.calls[1]["feedback"]["R-1"]
    assert "then.freeze is not a boolean" in fake_llm.calls[1]["feedback"]["R-1"]


@pytest.mark.asyncio
async def test_crashing_validator_omits_rule_instead_of_raising(fake_llm, monkeypatch):
    def boom(*args):
        raise RuntimeError("validator bug")

    monkeypatch.setattr(compiler, "_validate_rule", boom)
    fake_llm.answer = _answer_by_text
    out = await compiler.compile_ruleset(_ruleset(("R-1", 10, True, MULE_TEXT)), 5.0)
    assert out["ok"] is False
    assert any("check failed (RuntimeError)" in w for w in out["warnings"])


@pytest.mark.asyncio
async def test_duplicate_rule_ids_both_compile(fake_llm):
    fake_llm.answer = _answer_by_text
    out = await compiler.compile_ruleset(
        _ruleset(("R-1", 10, True, MULE_TEXT), ("R-1", 20, True, CARD_TEXT)), 5.0
    )
    assert out["ok"] is True
    assert [(r["id"], r["priority"]) for r in out["compiled"]["rules"]] == [("R-1", 10), ("R-1", 20)]
    assert [i["id"] for i in fake_llm.calls[0]["items"]] == ["R-1", "R-1#1"]


# ---------------------------------------------------- budget and robustness


@pytest.mark.asyncio
async def test_slow_llm_still_returns_within_budget(fake_llm):
    fake_llm.delay_s = 10.0
    t0 = time.monotonic()
    out = await compiler.compile_ruleset(_ruleset(("R-1", 10, True, MULE_TEXT)), 1.0)
    assert time.monotonic() - t0 < 1.0 + 0.2
    assert out["ok"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("garbage", [
    None,
    "not a dict",
    [],
    {},
    {"rules": "nope"},
    {"rules": [None, 5, "x"]},
    {"rules": [{"id": "R-1"}]},
    {"rules": [{"id": "R-1", "priority": 1, "enabled": True, "text": None}]},
    {"version": "V", "default": "weird", "rules": []},
])
async def test_garbage_input_never_raises(fake_llm, garbage):
    out = await compiler.compile_ruleset(garbage, 5.0)  # type: ignore[arg-type]
    assert set(out) == {"ok", "compiled", "warnings"}
    assert isinstance(out["compiled"]["rules"], list)


@pytest.mark.asyncio
async def test_llm_exception_never_escapes(monkeypatch):
    async def explode(*args, **kwargs):
        raise RuntimeError("bug in llm layer")

    monkeypatch.setattr(compiler._llm, "llm_compile", explode)
    out = await compiler.compile_ruleset(_ruleset(("R-1", 10, True, MULE_TEXT)), 5.0)
    assert out["ok"] is False and out["compiled"]["rules"] == []


# ------------------------------------------------------------ end to end


@pytest.mark.asyncio
async def test_engine_night0_replay_with_compiler_real(fake_llm, monkeypatch):
    """COMPILER=real: Night 0 replays green from the precompiled cache, no LLM call."""
    from app.rules_loader import get_compiler
    from tests.engine.test_night0 import test_night0_replay_with_ooo_wave

    monkeypatch.setenv("COMPILER", "real")
    # Without this the replay could pass on the stub after a failed import.
    assert get_compiler() is compiler.compile_ruleset
    await test_night0_replay_with_ooo_wave()
    assert fake_llm.call_count == 0


# ------------------------------------------- dev tools (scripts/, no network)


def test_eval_compare_ignores_all_any_order_but_not_list_order():
    from scripts.eval_compiler import compare

    golden = {
        "expected_when": {"all": [
            {"fact": "event.rail", "op": "in", "value": ["RTGS", "NPSB"]},
            {"fact": "event.amount", "op": "gte", "value": 100},
        ]},
        "expected_then": {"decision": "HOLD", "reason": "NONE"},
        "expected_stop": False,
    }
    then = {"decision": "HOLD", "reason": "NONE", "freeze": False}
    swapped = {"all": list(reversed(golden["expected_when"]["all"]))}
    assert compare(golden, {"when": swapped, "then": then, "stop": False}) == []

    reordered_list = {"all": [
        {"fact": "event.rail", "op": "in", "value": ["NPSB", "RTGS"]},
        {"fact": "event.amount", "op": "gte", "value": 100},
    ]}
    assert compare(golden, {"when": reordered_list, "then": then, "stop": False})


def test_eval_compare_keeps_true_and_1_apart():
    from scripts.eval_compiler import compare

    golden = {
        "expected_when": {"fact": "counterparty.is_new", "op": "eq", "value": 1},
        "expected_then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER"},
        "expected_stop": True,
    }
    got = {
        "when": {"fact": "counterparty.is_new", "op": "eq", "value": True},
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        "stop": True,
    }
    assert compare(golden, got)[0].startswith("when:")
    assert compare(golden, None) == ["not compiled"]


def test_eval_goldens_file_name_cannot_leave_goldens_folder():
    from scripts.eval_compiler import golden_files

    assert golden_files("../../../.env") == []
    assert golden_files("ws2c_goldens.json")[0].name == "ws2c_goldens.json"


@pytest.mark.asyncio
async def test_eval_run_goldens_restores_precompiled_cache(fake_llm):
    from scripts.eval_compiler import run_goldens

    fake_llm.answer = _answer_by_text
    golden = {"id": "g-1", "_file": "x.json", "text": MULE_TEXT, "expected_when": MULE_RULE["when"],
              "expected_then": MULE_RULE["then"], "expected_stop": False}
    report = await run_goldens([golden], batch=1, budget_s=5.0)
    assert (report["passed"], report["total"]) == (1, 1)
    r1, _ = _night0_rulesets()
    assert cache.get(r1["rules"][0]["text"]) is not None


def test_env_loader_never_overrides_shell(tmp_path, monkeypatch):
    from scripts.env_loader import load_env

    env = tmp_path / ".env"
    env.write_text('# comment\nWT_A=from_file\nWT_B="quoted"\nexport WT_C=x\n\n', encoding="utf-8")
    monkeypatch.setenv("WT_A", "from_shell")
    monkeypatch.delenv("WT_B", raising=False)
    monkeypatch.delenv("WT_C", raising=False)
    assert load_env(env) == 2
    assert os.environ["WT_A"] == "from_shell"
    assert os.environ["WT_B"] == "quoted" and os.environ["WT_C"] == "x"


def test_playground_endpoints_without_network(fake_llm):
    from fastapi.testclient import TestClient

    from scripts.compiler_playground import app

    client = TestClient(app)
    assert client.post("/outcome", json={}).json()["outcome"]["decision"] == "DECLINE"
    assert client.post("/validate", json={}).json() == {"valid": True, "errors": []}
    assert client.get("/keywords").json()["count"] > 0
    assert client.get("/prompt").json()["chars"] > 0
    compiled = client.post("/compile", json={}).json()  # Night 0 R-2 default body
    assert compiled["ok"] is True and fake_llm.call_count == 0
    assert client.post("/compile/golden", json={"file": "missing.json"}).status_code == 404


def test_eval_compare_treats_every_unknown_slug_alike():
    from scripts.eval_compiler import compare

    golden = {
        "expected_when": {"not": {"fact": "unknown.risk_score", "op": "gte", "value": 80}},
        "expected_then": {"decision": "APPROVE", "reason": "NONE"},
        "expected_stop": False,
    }
    then = {"decision": "APPROVE", "reason": "NONE", "freeze": False}
    other_slug = {"not": {"fact": "unknown.customer_risk_score", "op": "gte", "value": 80}}
    assert compare(golden, {"when": other_slug, "then": then, "stop": False}) == []
    real_fact = {"not": {"fact": "f.out_cnt_60m", "op": "gte", "value": 80}}
    assert compare(golden, {"when": real_fact, "then": then, "stop": False})


# ------------------------------------------ B-*.json nights, replayed offline

NIGHTS_DIR = Path(__file__).resolve().parent.parent / "nights"
WS2C_GOLDENS = Path(__file__).resolve().parent / "goldens" / "ws2c_goldens.json"
GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")


def _preload_ws2c_goldens() -> None:
    """Put every WS2C golden's intended rule in the cache, as if compiled."""
    for g in json.loads(WS2C_GOLDENS.read_text(encoding="utf-8")):
        then = {"freeze": False, **g["expected_then"]}
        cache.put(g["text"], {"when": g["expected_when"], "then": then, "stop": g["expected_stop"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("night_file", sorted(NIGHTS_DIR.glob("B-*.json")), ids=lambda p: p.stem)
async def test_b_night_replays_through_engine(night_file, fake_llm, monkeypatch):
    """Expected bodies are spec-derived (see each note); rule JSON comes from ws2c_goldens."""
    import httpx

    from app.main import create_app
    from app.rules_loader import get_compiler

    monkeypatch.setenv("COMPILER", "real")
    assert get_compiler() is compiler.compile_ruleset
    _preload_ws2c_goldens()

    night = json.loads(night_file.read_text(encoding="utf-8"))
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for d in night["deliveries"]:
            assert d["wave"] == "seq", "B nights are sequential"
            seq = d["event"]["seq"]
            resp = await client.post("/decide", json=d["event"])
            got = resp.json()
            assert resp.status_code == d["status"], f"seq {seq}: {got}"
            for field in GRADED:
                if field in d["body"]:
                    assert got.get(field) == d["body"][field], (
                        f"{night['night']} seq {seq} {field}: got {got.get(field)!r}, "
                        f"expected {d['body'][field]!r} ({d['note']})"
                    )
            for fact, value in d["body"].get("facts", {}).items():
                got_value = got.get("facts", {}).get(fact, "<absent>")
                assert _canon(got_value) == _canon(value), (
                    f"{night['night']} seq {seq} fact {fact}: got {got_value!r}, expected {value!r} ({d['note']})"
                )
    assert fake_llm.call_count == 0, "every rule text must come from the cache"
