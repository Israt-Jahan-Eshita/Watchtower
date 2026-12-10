"""Shared fixtures for compiler tests (WS2C).

- Every test starts with the cache in its start-of-process state and empty
  rate-limit counters, so tests never see each other's state.
- `fake_llm` replaces compiler.llm.llm_compile with a scripted fake that
  records every call (no network).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from compiler import cache, ratelimit
from compiler import llm


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.reset()
    yield
    cache.reset()


@pytest.fixture(autouse=True)
def _fresh_rate_limiter():
    # Every test starts with empty RPM/TPM/RPD counters.
    ratelimit.reset()
    yield
    ratelimit.reset()


class FakeLLM:
    """Scripted llm_compile. `answer(rule_id, text, attempt)` returns a rule body or None."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.answer: Callable[[str, str, int], dict[str, Any] | None] = lambda rid, text, n: None
        self.delay_s: float = 0.0

    async def __call__(self, items, budget_s, provider=None, feedback=None):
        self.calls.append({"items": list(items), "budget_s": budget_s, "feedback": feedback})
        attempt = len(self.calls)
        if self.delay_s:
            try:
                await asyncio.wait_for(asyncio.sleep(self.delay_s), timeout=budget_s)
            except asyncio.TimeoutError:
                return {"rules": {}, "provider": None, "errors": ["timeout"], "latency_s": budget_s}
        rules = {}
        for item in items:
            body = self.answer(item["id"], item["text"], attempt)
            if body is not None:
                rules[item["id"]] = body
        return {"rules": rules, "provider": "gemini", "errors": [], "latency_s": 0.0}

    @property
    def call_count(self) -> int:
        return len(self.calls)


@pytest.fixture
def fake_llm(monkeypatch) -> FakeLLM:
    fake = FakeLLM()
    monkeypatch.setattr(llm, "llm_compile", fake)
    return fake
