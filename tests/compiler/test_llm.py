"""Gemini model failover in compiler.llm, with mocked HTTP (no network)."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

import compiler
from compiler import llm

PRIMARY = "gemini-primary-test"
FALLBACK = "gemini-fallback-test"

ITEMS = [
    {"id": "R-1", "text": "If the amount is 50000 Taka or more, decline it as mule activity, and keep checking the rest."},
    {"id": "R-2", "text": "If the amount is 10 Taka or less, hold it with no fraud reason, and don't check any further rules."},
]


def _rule(rid: str) -> dict:
    return {
        "id": rid,
        "when": {"fact": "event.amount", "op": "gte", "value": 50000},
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
        "stop": False,
    }


def _gemini_ok(rule_ids: list[str]) -> httpx.Response:
    text = json.dumps({"rules": [_rule(r) for r in rule_ids]})
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]}}]})


def _model_of(request: httpx.Request) -> str:
    return request.url.path.rsplit("/", 1)[-1].split(":")[0]


def _ids_in(request: httpx.Request) -> list[str]:
    body = json.loads(request.content)
    user_text = body["contents"][0]["parts"][0]["text"]
    return [r["id"] for r in json.loads(user_text.split("\n", 1)[1].split("\n\n")[0])]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "key-a")
    monkeypatch.setenv("GEMINI_MODEL", PRIMARY)
    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", FALLBACK)
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)
    yield
    llm._TRANSPORT = None


def _install(handler) -> list[httpx.Request]:
    calls: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    llm._TRANSPORT = httpx.MockTransport(wrapped)
    return calls


@pytest.mark.asyncio
async def test_primary_success_does_not_call_fallback():
    calls = _install(lambda req: _gemini_ok(_ids_in(req)))
    res = await llm.llm_compile(ITEMS, 5.0)
    assert set(res["rules"]) == {"R-1", "R-2"}
    assert [_model_of(c) for c in calls] == [PRIMARY]
    assert res["provider"] == "gemini" and res["errors"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    lambda req: httpx.Response(500),
    lambda req: httpx.Response(404),
    lambda req: httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "not json"}]}}]}),
    lambda req: httpx.Response(200, json={"promptFeedback": {"blockReason": "OTHER"}}),
])
async def test_primary_failure_fails_over_to_fallback(failure):
    def handler(req):
        return failure(req) if _model_of(req) == PRIMARY else _gemini_ok(_ids_in(req))

    calls = _install(handler)
    res = await llm.llm_compile(ITEMS, 5.0)
    assert set(res["rules"]) == {"R-1", "R-2"}
    assert [_model_of(c) for c in calls] == [PRIMARY, FALLBACK]
    assert any(e.startswith(PRIMARY) for e in res["errors"])


@pytest.mark.asyncio
async def test_primary_network_error_fails_over():
    def handler(req):
        if _model_of(req) == PRIMARY:
            raise httpx.ConnectError("boom", request=req)
        return _gemini_ok(_ids_in(req))

    _install(handler)
    res = await llm.llm_compile(ITEMS, 5.0)
    assert set(res["rules"]) == {"R-1", "R-2"}


@pytest.mark.asyncio
async def test_only_missing_rules_go_to_fallback():
    def handler(req):
        return _gemini_ok(["R-1"]) if _model_of(req) == PRIMARY else _gemini_ok(_ids_in(req))

    calls = _install(handler)
    res = await llm.llm_compile(ITEMS, 5.0)
    assert set(res["rules"]) == {"R-1", "R-2"}
    assert _ids_in(calls[1]) == ["R-2"]


@pytest.mark.asyncio
async def test_rate_limited_key_rotates_before_model_failover(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "key-a, key-b")

    def handler(req):
        if req.headers["x-goog-api-key"] == "key-a":
            return httpx.Response(429)
        return _gemini_ok(_ids_in(req))

    calls = _install(handler)
    res = await llm.llm_compile(ITEMS, 5.0)
    assert set(res["rules"]) == {"R-1", "R-2"}
    assert [_model_of(c) for c in calls] == [PRIMARY, PRIMARY]


@pytest.mark.asyncio
async def test_both_models_fail_returns_errors_without_raising():
    _install(lambda req: httpx.Response(503))
    res = await llm.llm_compile(ITEMS, 5.0)
    assert res["rules"] == {} and res["provider"] is None
    assert len(res["errors"]) == 2


@pytest.mark.asyncio
async def test_slow_primary_leaves_time_for_fallback():
    async def handler(req):
        if _model_of(req) == PRIMARY:
            await asyncio.sleep(5)
        return _gemini_ok(_ids_in(req))

    llm._TRANSPORT = httpx.MockTransport(handler)
    t0 = time.monotonic()
    res = await llm.llm_compile(ITEMS, 1.5)
    assert time.monotonic() - t0 < 1.5 + 0.3
    assert set(res["rules"]) == {"R-1", "R-2"}


@pytest.mark.asyncio
async def test_missing_key_is_an_error_not_an_exception(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    res = await llm.llm_compile(ITEMS, 5.0)
    assert res["rules"] == {} and res["errors"] == ["GEMINI_API_KEY is not set"]


@pytest.mark.asyncio
async def test_api_key_never_appears_in_errors(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "secret-key-123")
    _install(lambda req: httpx.Response(403))
    res = await llm.llm_compile(ITEMS, 5.0)
    assert "secret-key-123" not in json.dumps(res)


@pytest.mark.asyncio
async def test_compile_ruleset_contract_shape_with_failover():
    def handler(req):
        return httpx.Response(500) if _model_of(req) == PRIMARY else _gemini_ok(_ids_in(req))

    _install(handler)
    ruleset = {
        "version": "R-9",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {"id": "R-1", "priority": 10, "enabled": True, "text": ITEMS[0]["text"]},
            {"id": "R-OFF", "priority": 15, "enabled": False, "text": "anything"},
            {"id": "R-2", "priority": 20, "enabled": True, "text": ITEMS[1]["text"]},
        ],
    }
    out = await compiler.compile_ruleset(ruleset, 5.0)
    assert out["ok"] is True
    assert [r["id"] for r in out["compiled"]["rules"]] == ["R-1", "R-OFF", "R-2"]
    assert out["compiled"]["rules"][1]["when"] == {"all": []}
    assert out["compiled"]["default"] == {"decision": "APPROVE", "reason": "NONE"}


@pytest.mark.asyncio
async def test_compile_ruleset_omits_rule_when_all_models_fail():
    _install(lambda req: httpx.Response(500))
    ruleset = {"version": "R-1", "rules": [{"id": "R-1", "priority": 1, "enabled": True, "text": "x"}]}
    out = await compiler.compile_ruleset(ruleset, 5.0)
    assert out["ok"] is False and out["compiled"]["rules"] == []
    assert any("R-1" in w for w in out["warnings"])


@pytest.mark.asyncio
async def test_compile_ruleset_never_raises_on_garbage():
    out = await compiler.compile_ruleset("not a dict", 5.0)  # type: ignore[arg-type]
    assert out["ok"] is False
"""WS2B tests: compiler/llm.py with mocked HTTP (httpx.MockTransport). No network, no keys.

A live test at the bottom runs only when a real key is configured (LIVE_LLM=1).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Callable

import httpx
import pytest

from compiler import llm
from compiler.prompt import FEW_SHOTS
from tests.compiler import ws2b_live_eval as ev
from tests.compiler.ws2b_live_eval import rules_json

GEMINI_KEY = "test-gemini-key-SECRET123"
GROQ_KEY = "test-groq-key-SECRET456"

R2 = [{"id": "R-ATO-02", "text": FEW_SHOTS[1]["text"]}, {"id": "R-ATO-03", "text": FEW_SHOTS[2]["text"]}]
R2_ANSWER = {"rules": [
    {"id": "R-ATO-02", "when": FEW_SHOTS[1]["when"], "then": FEW_SHOTS[1]["then"], "stop": True},
    {"id": "R-ATO-03", "when": FEW_SHOTS[2]["when"], "then": FEW_SHOTS[2]["then"], "stop": False},
]}


# ---------------------------------------------------------------- fixtures / helpers

@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in list(os.environ):
        if k.startswith(("GEMINI_", "GROQ_", "LLM_")) or k == "COMPILER_PRIMARY":
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", GEMINI_KEY)
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test")
    monkeypatch.setenv("GROQ_API_KEY", GROQ_KEY)
    monkeypatch.setenv("GROQ_MODEL", "groq-test")
    monkeypatch.setenv("COMPILER_PRIMARY", "gemini")
    monkeypatch.setattr(llm, "RETRY_JITTER_S", (0.0, 0.01))
    llm._KEY_ROTATION.clear()
    # Any test that forgets install() fails loudly instead of touching the network.
    llm._TRANSPORT = httpx.MockTransport(lambda req: httpx.Response(599, text="no mock installed"))
    yield
    llm._TRANSPORT = None


def gemini_body(text: str, thought: str | None = None) -> dict[str, Any]:
    parts = ([{"text": thought, "thought": True}] if thought else []) + [{"text": text}]
    return {"candidates": [{"content": {"parts": parts, "role": "model"}, "finishReason": "STOP"}]}


def groq_body(text: str) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


class Recorder:
    def __init__(self, handler: Callable[[httpx.Request, "Recorder"], Any]):
        self.handler, self.calls = handler, []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        out = self.handler(request, self)
        if asyncio.iscoroutine(out):
            out = await out
        return out


def install(handler: Callable[[httpx.Request, Recorder], Any]) -> Recorder:
    rec = Recorder(handler)
    llm._TRANSPORT = httpx.MockTransport(rec)
    return rec


def is_gemini(req: httpx.Request) -> bool:
    return "generativelanguage" in str(req.url)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------- happy paths

def test_gemini_success_one_call_for_all_rules() -> None:
    rec = install(lambda req, r: httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER))))
    res = run(llm.llm_compile(R2, 5.0))
    assert res["provider"] == "gemini" and res["errors"] == []
    assert set(res["rules"]) == {"R-ATO-02", "R-ATO-03"}
    assert json.dumps(res["rules"]["R-ATO-02"]["when"]) == json.dumps(FEW_SHOTS[1]["when"])
    assert len(rec.calls) == 1  # ONE call per ruleset
    req = rec.calls[0]
    body = json.loads(req.content)
    assert req.url.path.endswith("/models/gemini-test:generateContent")
    assert req.headers["x-goog-api-key"] == GEMINI_KEY and "key=" not in str(req.url)
    assert body["generationConfig"]["temperature"] == 0
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert "thinkingConfig" not in body["generationConfig"]
    assert R2[0]["text"] in body["contents"][0]["parts"][0]["text"]


def test_groq_request_shape_when_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMPILER_PRIMARY", "groq")
    rec = install(lambda req, r: httpx.Response(200, json=groq_body(json.dumps(R2_ANSWER))))
    res = run(llm.llm_compile(R2, 5.0))
    assert res["provider"] == "groq" and len(res["rules"]) == 2
    body = json.loads(rec.calls[0].content)
    assert rec.calls[0].headers["authorization"] == f"Bearer {GROQ_KEY}"
    assert body["temperature"] == 0 and body["response_format"] == {"type": "json_object"}
    assert body["model"] == "groq-test" and body["messages"][0]["role"] == "system"


def test_thought_parts_and_code_fences_are_ignored() -> None:
    fenced = "```json\n" + json.dumps(R2_ANSWER) + "\n```"
    install(lambda req, r: httpx.Response(200, json=gemini_body(fenced, thought="thinking...")))
    res = run(llm.llm_compile(R2, 5.0))
    assert len(res["rules"]) == 2


def test_prose_around_json_is_tolerated() -> None:
    txt = "Here you go:\n" + json.dumps(R2_ANSWER) + "\nDone."
    install(lambda req, r: httpx.Response(200, json=gemini_body(txt)))
    assert len(run(llm.llm_compile(R2, 5.0))["rules"]) == 2


def test_unknown_ids_dropped_and_partial_answer_kept() -> None:
    ans = {"rules": [R2_ANSWER["rules"][0], {"id": "EVIL", "when": {"all": []}, "then": {}, "stop": True}]}
    install(lambda req, r: httpx.Response(200, json=gemini_body(json.dumps(ans))))
    res = run(llm.llm_compile(R2, 5.0))
    assert set(res["rules"]) == {"R-ATO-02"}
    assert any("EVIL" in e for e in res["errors"]) and any("R-ATO-03" in e for e in res["errors"])


def test_spelling_slips_are_normalised_but_meaning_is_not() -> None:
    ans = {"rules": [{"id": "A", "when": {"and": [{"fact": "f.out_count_10m", "op": ">=", "value": 1},
                                                  {"or": [{"fact": "event.memo", "op": "is_missing"}]},
                                                  {"not": [{"fact": "counterparty.is_new", "op": "==", "value": 1}]}]},
                      "then": {"decision": "hold", "reason": "account takeover", "freeze": False}, "stop": False}]}
    install(lambda req, r: httpx.Response(200, json=gemini_body(json.dumps(ans))))
    got = run(llm.llm_compile([{"id": "A", "text": "t"}], 5.0))["rules"]["A"]
    assert got["when"] == {"all": [{"fact": "f.out_count_10m", "op": "gte", "value": 1},
                                   {"any": [{"fact": "event.memo", "op": "is_missing", "value": None}]},
                                   {"not": {"fact": "counterparty.is_new", "op": "eq", "value": 1}}]}
    assert type(got["when"]["all"][2]["not"]["value"]) is int  # the number 1 is NOT turned into true
    assert got["then"] == {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}


# ---------------------------------------------------------------- failures and fallback

def test_malformed_json_retries_then_falls_back_to_groq() -> None:
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        if is_gemini(req):
            return httpx.Response(200, json=gemini_body("{not json"))
        return httpx.Response(200, json=groq_body(json.dumps(R2_ANSWER)))
    rec = install(h)
    res = run(llm.llm_compile(R2, 5.0))
    assert res["provider"] == "groq" and len(res["rules"]) == 2
    assert any("invalid JSON" in e for e in res["errors"])
    assert sum(is_gemini(c) for c in rec.calls) >= 2  # gemini got a second chance first


def test_429_once_then_success_same_provider() -> None:
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        if len(r.calls) == 1:
            return httpx.Response(429, json={"error": {"message": "quota"}})
        return httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER)))
    rec = install(h)
    res = run(llm.llm_compile(R2, 5.0))
    assert res["provider"] == "gemini" and len(res["rules"]) == 2 and len(rec.calls) == 2


def test_429_always_falls_back_to_groq() -> None:
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        if is_gemini(req):
            return httpx.Response(429, json={"error": {"message": "Resource exhausted"}})
        return httpx.Response(200, json=groq_body(json.dumps(R2_ANSWER)))
    install(h)
    res = run(llm.llm_compile(R2, 5.0))
    assert res["provider"] == "groq" and len(res["rules"]) == 2


def test_5xx_falls_back() -> None:
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        if is_gemini(req):
            return httpx.Response(503, text="overloaded")
        return httpx.Response(200, json=groq_body(json.dumps(R2_ANSWER)))
    install(h)
    assert run(llm.llm_compile(R2, 5.0))["provider"] == "groq"


def test_401_does_not_retry_same_provider() -> None:
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        if is_gemini(req):
            return httpx.Response(401, json={"error": {"message": "API key not valid"}})
        return httpx.Response(200, json=groq_body(json.dumps(R2_ANSWER)))
    rec = install(h)
    res = run(llm.llm_compile(R2, 5.0))
    assert sum(is_gemini(c) for c in rec.calls) == 1 and res["provider"] == "groq"


def test_all_providers_fail_returns_errors_never_raises() -> None:
    install(lambda req, r: httpx.Response(500, text="boom"))
    res = run(llm.llm_compile(R2, 3.0))
    assert res["rules"] == {} and res["provider"] is None and res["errors"]


def test_network_error_never_raises() -> None:
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        raise httpx.ConnectError("no route", request=req)
    install(h)
    res = run(llm.llm_compile(R2, 2.0))
    assert res["rules"] == {} and any("network" in e for e in res["errors"])


def test_empty_candidates_safety_block_handled() -> None:
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        if is_gemini(req):
            return httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}})
        return httpx.Response(200, json=groq_body(json.dumps(R2_ANSWER)))
    rec = install(h)
    assert run(llm.llm_compile(R2, 5.0))["provider"] == "groq"
    assert sum(is_gemini(c) for c in rec.calls) == 1  # a safety block is not retried


def test_model_404_switches_to_next_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_MODEL", "gone-model, good-model")
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        if "gone-model" in str(req.url):
            return httpx.Response(404, json={"error": {"message": "models/gone-model is not found"}})
        return httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER)))
    rec = install(h)
    res = run(llm.llm_compile(R2, 5.0))
    assert res["provider"] == "gemini" and len(res["rules"]) == 2
    assert "good-model" in str(rec.calls[-1].url)


def test_key_rotation_on_429(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k-one, k-two")
    monkeypatch.delenv("GROQ_API_KEY")
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        if req.headers["x-goog-api-key"] == "k-one":
            return httpx.Response(429, json={"error": {"message": "quota"}})
        return httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER)))
    rec = install(h)
    res = run(llm.llm_compile(R2, 5.0))
    assert len(res["rules"]) == 2 and [c.headers["x-goog-api-key"] for c in rec.calls] == ["k-one", "k-two"]


def test_thinking_config_sent_and_dropped_if_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_THINKING", "low")
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        gen = json.loads(req.content)["generationConfig"]
        if "thinkingConfig" in gen:
            assert gen["thinkingConfig"] == {"thinkingLevel": "low"}
            return httpx.Response(400, json={"error": {"message": "Thinking level is not supported for this model."}})
        return httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER)))
    rec = install(h)
    res = run(llm.llm_compile(R2, 5.0))
    assert len(res["rules"]) == 2 and len(rec.calls) == 2


def test_thinking_budget_integer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_THINKING", "0")
    rec = install(lambda req, r: httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER))))
    run(llm.llm_compile(R2, 5.0))
    assert json.loads(rec.calls[0].content)["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


# ---------------------------------------------------------------- budget and concurrency

def test_slow_provider_returns_within_budget() -> None:
    async def slow(req: httpx.Request, r: Recorder) -> httpx.Response:
        await asyncio.sleep(10)
        return httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER)))
    install(slow)
    t0 = time.monotonic()
    res = run(llm.llm_compile(R2, 1.0))
    took = time.monotonic() - t0
    assert took <= 1.15, took
    assert res["rules"] == {} and any("timeout" in e or "time" in e for e in res["errors"])


def test_slow_primary_leaves_time_for_fallback() -> None:
    async def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        if is_gemini(req):
            await asyncio.sleep(10)
        return httpx.Response(200, json=groq_body(json.dumps(R2_ANSWER)) if not is_gemini(req) else {})
    install(h)
    t0 = time.monotonic()
    res = run(llm.llm_compile(R2, 3.0))
    assert time.monotonic() - t0 <= 3.15
    assert res["provider"] == "groq" and len(res["rules"]) == 2


def test_zero_budget_never_raises() -> None:
    install(lambda req, r: httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER))))
    res = run(llm.llm_compile(R2, 0.0))
    assert res["rules"] == {} and res["errors"]


def test_many_concurrent_rulesets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MAX_CONCURRENCY", "3")
    active, peak = 0, 0

    async def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        return httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER)))
    install(h)

    async def many() -> list[llm.LLMResult]:
        llm._SEMAPHORES.clear()
        return await asyncio.gather(*(llm.llm_compile(R2, 5.0) for _ in range(12)))
    results = run(many())
    assert all(len(x["rules"]) == 2 for x in results)
    assert peak <= 3


# ---------------------------------------------------------------- configuration and secrets

def test_explicit_provider_uses_only_that_provider() -> None:
    rec = install(lambda req, r: httpx.Response(500, text="down"))
    res = run(llm.llm_compile(R2, 3.0, provider="groq"))
    assert all(not is_gemini(c) for c in rec.calls) and res["provider"] is None


def test_missing_keys_give_error_strings(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("GEMINI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.delenv(k)
    install(lambda req, r: pytest.fail("no HTTP call expected"))
    res = run(llm.llm_compile(R2, 5.0))
    assert res["rules"] == {} and any("not configured" in e for e in res["errors"])


def test_placeholder_key_counts_as_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "your_gemini_api_key_here")
    assert llm.provider_config("gemini") is None


def test_only_gemini_configured_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GROQ_API_KEY")
    install(lambda req, r: httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER))))
    res = run(llm.llm_compile(R2, 5.0))
    assert res["errors"] == [] and res["provider"] == "gemini"


def test_keys_never_in_errors_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": f"bad key {GEMINI_KEY} / {GROQ_KEY} key=abc"}})
    install(h)
    with caplog.at_level(logging.DEBUG):
        res = run(llm.llm_compile(R2, 3.0))
    blob = json.dumps(res) + caplog.text + json.dumps(llm.describe_config())
    assert GEMINI_KEY not in blob and GROQ_KEY not in blob and "key=abc" not in blob


def test_garbage_input_never_raises() -> None:
    install(lambda req, r: httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER))))
    for bad in (None, [], [None], [{"id": "x"}], [{"text": "y"}], "not a list"):
        res = run(llm.llm_compile(bad, 2.0))  # type: ignore[arg-type]
        assert isinstance(res, dict) and res["rules"] == {}
    res = run(llm.llm_compile(R2, "5"))  # type: ignore[arg-type]
    assert len(res["rules"]) == 2


def test_feedback_reaches_the_model() -> None:
    rec = install(lambda req, r: httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER))))
    run(llm.llm_compile(R2, 5.0, feedback={"R-ATO-02": ["number 50000 not used"]}))
    assert "number 50000 not used" in json.loads(rec.calls[0].content)["contents"][0]["parts"][0]["text"]


# ---------------------------------------------------------------- end to end with the engine (mocked LLM)

def _answer_from_shots(req: httpx.Request) -> dict[str, Any]:
    """A fake model that knows the few-shot texts (used to test the plumbing, not the model)."""
    user = json.loads(req.content)["contents"][0]["parts"][0]["text"]
    items = rules_json(user)
    by_text = {ex["text"]: ex for ex in FEW_SHOTS}
    rules = [{"id": it["id"], **{k: by_text[it["text"]][k] for k in ("when", "then", "stop")}}
             for it in items if it["text"] in by_text]
    return gemini_body(json.dumps({"rules": rules}))


def test_night0_end_to_end_through_engine_with_mocked_gemini() -> None:
    install(lambda req, r: httpx.Response(200, json=_answer_from_shots(req)))
    rep = run(ev.replay_night(ev.NIGHT0, use_llm=True))
    bad = [d for d in rep["deliveries"] if d["diffs"]]
    assert rep["total"] == 7 and not bad, bad


def test_eval_goldens_scores_perfect_and_wrong_answers() -> None:
    goldens = ev.load_goldens(["ws2b_goldens.json"])[:6]
    by_id = {g["id"]: g for g in goldens}

    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        user = json.loads(req.content)["contents"][0]["parts"][0]["text"]
        items = rules_json(user)
        rules = []
        for it in items:
            g = by_id[it["id"]]
            when = g["expected_when"] if it["id"] != goldens[0]["id"] else {"fact": "f.wrong", "op": "eq", "value": 1}
            rules.append({"id": it["id"], "when": when, "then": g["expected_then"], "stop": g["expected_stop"]})
        return httpx.Response(200, json=gemini_body(json.dumps({"rules": rules})))
    install(h)
    rep = run(ev.eval_goldens(goldens, None, 4, 5.0))
    assert rep["total"] == 6 and rep["passed"] == 5 and rep["calls"] == 2
    assert [x["id"] for x in rep["results"] if not x["pass"]] == [goldens[0]["id"]]


# ---------------------------------------------------------------- live (only with a real key)

@pytest.mark.skipif(os.environ.get("LIVE_LLM") != "1", reason="set LIVE_LLM=1 and a real key in .env")
def test_live_night0_rules_compile_exactly(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("GEMINI_API_KEY", "GEMINI_MODEL", "GROQ_API_KEY", "GROQ_MODEL", "COMPILER_PRIMARY"):
        monkeypatch.delenv(k, raising=False)
    llm._load_dotenv(str(ev.ROOT / ".env"))
    llm._TRANSPORT = None
    res = run(llm.llm_compile(R2, 5.0))
    assert res["errors"] == [] or len(res["rules"]) == 2, res["errors"]
    for rid, shot in (("R-ATO-02", FEW_SHOTS[1]), ("R-ATO-03", FEW_SHOTS[2])):
        got = res["rules"][rid]
        assert ev.canonical(got["when"]) == ev.canonical(shot["when"])
        assert ev.same_json(got["then"], shot["then"]) and got["stop"] is shot["stop"]


def test_fallback_model_env_and_openai_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_MODEL", "big-model")
    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "lite-model")
    monkeypatch.setenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    monkeypatch.delenv("GROQ_API_KEY")
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        assert "/openai/" not in str(req.url)
        if "big-model" in str(req.url):
            return httpx.Response(200, json=gemini_body("not json at all"))
        return httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER)))
    rec = install(h)
    res = run(llm.llm_compile(R2, 5.0))
    assert len(res["rules"]) == 2 and "lite-model" in str(rec.calls[-1].url)
    assert llm.describe_config()["providers"]["gemini"]["models"] == ["big-model", "lite-model"]


def test_invalid_key_rotates_to_next_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "bad-key, good-key")
    monkeypatch.delenv("GROQ_API_KEY")
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        if req.headers["x-goog-api-key"] == "bad-key":
            return httpx.Response(400, json={"error": {"message": "API key not valid. Please pass a valid API key."}})
        return httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER)))
    install(h)
    assert len(run(llm.llm_compile(R2, 5.0))["rules"]) == 2


def test_gemini_only_setup_never_lists_groq(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GROQ_API_KEY")
    assert llm.provider_order() == ["gemini"]
    assert llm.describe_config()["order"] == ["gemini"]


def test_503_rotates_through_all_models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_MODEL", "m-a,m-b,m-c")
    monkeypatch.delenv("GROQ_API_KEY")
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        if "m-c" not in str(req.url):
            return httpx.Response(503, json={"error": {"message": "high demand"}})
        return httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER)))
    rec = install(h)
    res = run(llm.llm_compile(R2, 5.0))
    assert len(res["rules"]) == 2
    assert ["m-a" in str(c.url) or "m-b" in str(c.url) or "m-c" in str(c.url) for c in rec.calls] == [True] * 3
    assert "m-c" in str(rec.calls[2].url)


def test_team_env_file_works_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """The exact .env the team uses: comments, FALLBACK_MODEL, /openai/ base URL, no LLM_* lines."""
    for k in list(os.environ):
        if k.startswith(("GEMINI_", "GROQ_", "LLM_")) or k == "COMPILER_PRIMARY":
            monkeypatch.delenv(k, raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "# Local only. Never commit this file (it is in .gitignore).\r\n"
        "PORT=8000\r\nCOMPILER=real\r\nCOMPILER_PRIMARY=gemini\r\n"
        "# One key, or several comma-separated: on 429/401/403 the next key is tried.\r\n"
        "GEMINI_API_KEY=AQ.test-key-123\r\n"
        "# Primary model. Empty = gemini-3.8-flash\r\nGEMINI_MODEL=gemini-3.8-flash\r\n"
        "GEMINI_FALLBACK_MODEL=gemini-3.5-flash-lite\r\n"
        "GEMINI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/\r\n",
        encoding="utf-8")
    llm._load_dotenv(str(env))
    cfg = llm.describe_config()
    assert cfg["order"] == ["gemini"]
    assert cfg["providers"]["gemini"]["models"] == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
    assert cfg["providers"]["gemini"]["base_url"] == "https://generativelanguage.googleapis.com/v1beta"
    def h(req: httpx.Request, r: Recorder) -> httpx.Response:
        if "gemini-3.8-flash" in str(req.url):
            return httpx.Response(503, json={"error": {"message": "high demand"}})
        return httpx.Response(200, json=gemini_body(json.dumps(R2_ANSWER)))
    rec = install(h)
    res = run(llm.llm_compile(R2, 5.0))
    assert len(res["rules"]) == 2 and "gemini-3.5-flash-lite" in str(rec.calls[-1].url)
    assert str(rec.calls[0].url) == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent"


def test_empty_model_lines_use_team_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_MODEL", "")
    monkeypatch.delenv("GEMINI_FALLBACK_MODEL", raising=False)
    assert llm.describe_config()["providers"]["gemini"]["models"] == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
