"""Global Gemini rate limiting: compiler/ratelimit.py and its use in llm.py."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime

import httpx
import pytest

from compiler import llm, ratelimit
from compiler.ratelimit import QUOTA_TZ, RateLimiter

PRIMARY = "gemini-primary-test"
FALLBACK = "gemini-fallback-test"
ITEMS = [{"id": "R-1", "text": "If the amount is 50000 Taka or more, decline it as mule activity, and keep checking the rest."}]


class Clock:
    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _clock_at(iso: str) -> Clock:
    return Clock(datetime.fromisoformat(iso).timestamp())


# ------------------------------------------------------------- the limiter


def test_defaults_are_4_rpm_250k_tpm_500_rpd(monkeypatch):
    for name in ("GEMINI_RPM", "GEMINI_TPM", "GEMINI_RPD"):
        monkeypatch.delenv(name, raising=False)
    lim = RateLimiter.from_env()
    assert (lim.rpm, lim.tpm, lim.rpd) == (4, 250_000, 500)


def test_limits_come_from_env_and_bad_values_fall_back(monkeypatch):
    monkeypatch.setenv("GEMINI_RPM", "10")
    monkeypatch.setenv("GEMINI_TPM", "abc")
    monkeypatch.setenv("GEMINI_RPD", "0")
    lim = RateLimiter.from_env()
    assert (lim.rpm, lim.tpm, lim.rpd) == (10, 250_000, 500)


def test_fifth_request_in_a_minute_is_refused_then_frees_after_60s():
    clock = Clock(1_000_000.0)
    lim = RateLimiter(rpm=4, tpm=250_000, rpd=500, clock=clock)
    for i in range(4):
        clock.now += 1
        assert not isinstance(lim.try_acquire("m", "k", 10), str)
    refused = lim.try_acquire("m", "k", 10)
    assert isinstance(refused, str) and "RPM" in refused
    clock.now += 56.9  # first call was at +1, now at +60.9: still inside 60 s
    assert isinstance(lim.try_acquire("m", "k", 10), str)
    clock.now += 0.2  # +61.1: the first call left the window
    assert not isinstance(lim.try_acquire("m", "k", 10), str)


def test_tokens_per_minute_limit_and_settle_corrects_the_estimate():
    clock = Clock(1_000_000.0)
    lim = RateLimiter(rpm=100, tpm=1000, rpd=500, clock=clock)
    lease = lim.try_acquire("m", "k", 900)
    assert isinstance(lim.try_acquire("m", "k", 200), str)  # 900 + 200 > 1000
    lim.settle(lease, 300)  # Gemini reported 300 real tokens
    assert not isinstance(lim.try_acquire("m", "k", 200), str)  # 300 + 200 <= 1000
    refused = lim.try_acquire("m", "k", 600)
    assert isinstance(refused, str) and "TPM" in refused


def test_daily_limit_resets_at_midnight_pacific():
    clock = _clock_at("2026-12-10T23:59:00-08:00")
    lim = RateLimiter(rpm=1000, tpm=10**9, rpd=3, clock=clock)
    for _ in range(3):
        clock.now += 1
        assert not isinstance(lim.try_acquire("m", "k", 1), str)
    refused = lim.try_acquire("m", "k", 1)
    assert isinstance(refused, str) and "RPD" in refused
    clock.now = datetime(2026, 12, 11, 0, 0, 1, tzinfo=QUOTA_TZ).timestamp()
    assert not isinstance(lim.try_acquire("m", "k", 1), str)


def test_each_model_and_each_key_has_its_own_budget():
    lim = RateLimiter(rpm=1, tpm=10**9, rpd=500, clock=Clock(1_000_000.0))
    assert not isinstance(lim.try_acquire("gemini-3.8-flash", "key-a", 1), str)
    assert isinstance(lim.try_acquire("gemini-3.8-flash", "key-a", 1), str)
    assert not isinstance(lim.try_acquire("gemini-3.5-flash-lite", "key-a", 1), str)
    assert not isinstance(lim.try_acquire("gemini-3.8-flash", "key-b", 1), str)


def test_block_after_429_lasts_a_minute():
    clock = Clock(1_000_000.0)
    lim = RateLimiter(rpm=100, tpm=10**9, rpd=500, clock=clock)
    lim.block("m", "k")
    assert "429" in lim.try_acquire("m", "k", 1)
    clock.now += 60.1
    assert not isinstance(lim.try_acquire("m", "k", 1), str)


def test_api_keys_are_never_stored():
    lim = RateLimiter(clock=Clock(1_000_000.0))
    lease = lim.try_acquire("m", "super-secret-key", 1)
    assert "super-secret-key" not in repr(lim._usage) + repr(lease)


# ------------------------------------------------- llm.py uses the limiter


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "key-a")
    monkeypatch.setenv("GEMINI_MODEL", PRIMARY)
    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", FALLBACK)
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)
    calls: list[tuple[str, str]] = []
    status = {"code": 200}

    def handler(req: httpx.Request) -> httpx.Response:
        model = req.url.path.rsplit("/", 1)[-1].split(":")[0]
        calls.append((model, req.headers["x-goog-api-key"]))
        if status["code"] != 200:
            return httpx.Response(status["code"])
        rule = {"id": "R-1", "when": {"fact": "event.amount", "op": "gte", "value": 50000},
                "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": json.dumps({"rules": [rule]})}]}}],
            "usageMetadata": {"totalTokenCount": 1234},
        })

    llm._TRANSPORT = httpx.MockTransport(handler)
    yield calls, status
    llm._TRANSPORT = None


@pytest.mark.asyncio
async def test_limited_primary_is_skipped_without_an_http_call(gemini, monkeypatch):
    calls, _ = gemini
    monkeypatch.setenv("GEMINI_RPM", "1")
    ratelimit.reset()
    await llm.llm_compile(ITEMS, 5.0)  # uses the primary's only slot
    res = await llm.llm_compile(ITEMS, 5.0)
    assert calls == [(PRIMARY, "key-a"), (FALLBACK, "key-a")]
    assert res["rules"] and any("RPM limit" in e for e in res["errors"])


@pytest.mark.asyncio
async def test_limited_key_moves_to_next_key_before_fallback(gemini, monkeypatch):
    calls, _ = gemini
    monkeypatch.setenv("GEMINI_API_KEY", "key-a,key-b")
    monkeypatch.setenv("GEMINI_RPM", "1")
    ratelimit.reset()
    await llm.llm_compile(ITEMS, 5.0)
    await llm.llm_compile(ITEMS, 5.0)
    assert calls == [(PRIMARY, "key-a"), (PRIMARY, "key-b")]


@pytest.mark.asyncio
async def test_everything_limited_gives_errors_and_no_http_call(gemini, monkeypatch):
    calls, _ = gemini
    monkeypatch.setenv("GEMINI_RPM", "1")
    ratelimit.reset()
    await llm.llm_compile(ITEMS, 5.0)  # primary slot
    await llm.llm_compile(ITEMS, 5.0)  # fallback slot
    calls.clear()
    res = await llm.llm_compile(ITEMS, 5.0)
    assert calls == [] and res["rules"] == {}
    assert sum("RPM limit" in e for e in res["errors"]) == 2


@pytest.mark.asyncio
async def test_real_token_count_is_recorded(gemini):
    await llm.llm_compile(ITEMS, 5.0)
    usage = next(iter(ratelimit.LIMITER._usage.values()))
    assert [tokens for _, tokens in usage.tokens] == [1234]


@pytest.mark.asyncio
async def test_http_429_blocks_that_model_and_key(gemini):
    calls, status = gemini
    status["code"] = 429
    await llm.llm_compile(ITEMS, 5.0)  # both models answer 429 -> both blocked
    calls.clear()
    status["code"] = 200
    res = await llm.llm_compile(ITEMS, 5.0)
    assert calls == [] and any("429" in e for e in res["errors"])


# ------------------------------------------------------------- the queue


def _fake_time(start: float = 1_000_000.0):
    clock = Clock(start)

    async def sleep(seconds: float) -> None:
        clock.now += seconds
        await asyncio.sleep(0)

    return clock, sleep


@pytest.mark.asyncio
async def test_queued_call_waits_for_its_slot_when_it_frees_in_time():
    clock, sleep = _fake_time()
    lim = RateLimiter(rpm=1, tpm=10**9, rpd=500, clock=clock, sleep=sleep)
    t0 = clock.now
    assert not isinstance(await lim.acquire("m", "k", 1, timeout_s=5), str)
    lease = await lim.acquire("m", "k", 1, timeout_s=70)
    assert not isinstance(lease, str)
    assert 60 <= clock.now - t0 < 61  # waited for the first call to leave the window


@pytest.mark.asyncio
async def test_queued_call_gives_up_at_once_if_slot_frees_too_late():
    clock, sleep = _fake_time()
    lim = RateLimiter(rpm=1, tpm=10**9, rpd=500, clock=clock, sleep=sleep)
    await lim.acquire("m", "k", 1, timeout_s=5)
    t0 = clock.now
    refused = await lim.acquire("m", "k", 1, timeout_s=5)
    assert isinstance(refused, str) and "no slot before the deadline" in refused
    assert clock.now == t0  # did not sleep for nothing


@pytest.mark.asyncio
async def test_queue_serves_waiters_first_come_first_served():
    clock, sleep = _fake_time()
    lim = RateLimiter(rpm=1, tpm=10**9, rpd=500, clock=clock, sleep=sleep)
    t0 = clock.now
    order: list[tuple[str, float]] = []

    async def caller(name: str) -> None:
        lease = await lim.acquire("m", "k", 1, timeout_s=1000)
        assert not isinstance(lease, str)
        order.append((name, round(clock.now - t0)))

    await asyncio.gather(caller("A"), caller("B"), caller("C"))
    assert [name for name, _ in order] == ["A", "B", "C"]
    assert [at for _, at in order] == [0, 60, 120]  # never more than 1 per 60 s


@pytest.mark.asyncio
async def test_queue_waits_for_tokens_to_leave_the_window():
    clock, sleep = _fake_time()
    lim = RateLimiter(rpm=100, tpm=1000, rpd=500, clock=clock, sleep=sleep)
    await lim.acquire("m", "k", 800, timeout_s=1)
    clock.now += 30
    t1 = clock.now
    assert not isinstance(await lim.acquire("m", "k", 500, timeout_s=40), str)
    assert 30 <= clock.now - t1 < 31  # the 800 tokens left the window at +60


@pytest.mark.asyncio
async def test_daily_limit_does_not_wait_until_midnight():
    clock, sleep = _fake_time()
    lim = RateLimiter(rpm=100, tpm=10**9, rpd=1, clock=clock, sleep=sleep)
    await lim.acquire("m", "k", 1, timeout_s=5)
    refused = await lim.acquire("m", "k", 1, timeout_s=5)
    assert isinstance(refused, str) and "RPD" in refused


@pytest.mark.asyncio
async def test_llm_queues_for_primary_when_slot_frees_within_budget(gemini, monkeypatch):
    calls, _ = gemini
    clock, sleep = _fake_time()
    monkeypatch.setattr(ratelimit, "LIMITER", RateLimiter(rpm=1, tpm=10**9, rpd=500, clock=clock, sleep=sleep))
    await llm.llm_compile(ITEMS, 5.0)
    clock.now += 58.5  # slot frees in 1.5 s: inside the primary's share of the budget
    res = await llm.llm_compile(ITEMS, 5.0)
    assert calls == [(PRIMARY, "key-a"), (PRIMARY, "key-a")]
    assert res["rules"] and not any("limit" in e for e in res["errors"])


@pytest.mark.asyncio
async def test_llm_with_real_clock_never_waits_past_its_budget(gemini, monkeypatch):
    monkeypatch.setenv("GEMINI_RPM", "1")
    ratelimit.reset()
    await llm.llm_compile(ITEMS, 5.0)  # primary's slot used
    await llm.llm_compile(ITEMS, 5.0)  # fallback's slot used
    t0 = time.monotonic()
    res = await llm.llm_compile(ITEMS, 1.0)
    assert time.monotonic() - t0 < 1.0
    assert res["rules"] == {}
