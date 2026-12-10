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
    # A correct translation of each ITEMS text, so WS2A's validator accepts it.
    if rid == "R-2":
        return {
            "id": rid,
            "when": {"fact": "event.amount", "op": "lte", "value": 10},
            "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
            "stop": True,
        }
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



@pytest.mark.asyncio
async def test_openai_base_url_from_team_env_is_normalised(monkeypatch):
    monkeypatch.setenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    from compiler import llm as _l
    assert _l._base_url() == "https://generativelanguage.googleapis.com/v1beta"
