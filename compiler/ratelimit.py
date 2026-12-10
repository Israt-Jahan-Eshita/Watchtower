"""Process-wide Gemini rate limiter (RPM, TPM, RPD).

Limits are counted separately for every (model, API key) pair, the way Google
counts free-tier quota: 3.8 Flash and 3.5 Flash Lite each get their own
budget, and every key in the GEMINI_API_KEY pool adds its own capacity.

    GEMINI_RPM  requests per minute  (default 4)
    GEMINI_TPM  tokens per minute    (default 250000)
    GEMINI_RPD  requests per day     (default 500)

- Minute limits use a sliding 60-second window.
- The day limit resets at midnight Pacific time, when Google resets it.
- A call over a limit waits in a first-come, first-served queue for its
  (model, key) until a slot frees, but only while the slot will free before
  the caller's deadline. AGENTS.md §4.6: every request is answered in under
  8 s, and the engine cancels a compile after its 5 s budget, so a call never
  waits past the time it is given. If its slot cannot free in time it gives
  up at once (no pointless sleeping) and llm.py tries the next key, then the
  fallback model, where it can queue again.
- Tokens are reserved from an estimate before the call and corrected with
  the response's usageMetadata.totalTokenCount afterwards.
- An HTTP 429 from Google means our count and Google's disagree: that
  (model, key) is blocked for the rest of the minute.

Keys are never stored: each is reduced to a short sha256 prefix. The engine
runs one worker process (AGENTS.md §4.5), so in-memory state is global
enough; every check-and-record happens without an await in between, so
concurrent compiles cannot both take the last slot.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_RPM = 4
DEFAULT_TPM = 250_000
DEFAULT_RPD = 500
WINDOW_S = 60.0


def _quota_tz():
    """Google resets the daily quota at midnight Pacific time. Fall back to a fixed
    UTC-8 offset if the system has no tz database, so importing never fails."""
    try:
        return ZoneInfo("America/Los_Angeles")
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return timezone(timedelta(hours=-8))


QUOTA_TZ = _quota_tz()


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def key_id(api_key: str) -> str:
    """Short, non-reversible id for an API key (the key itself is never kept)."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]


@dataclass
class _Usage:
    requests: deque[float] = field(default_factory=deque)  # call times, last 60 s
    tokens: deque[list] = field(default_factory=deque)  # [time, tokens], last 60 s
    day: str = ""
    day_requests: int = 0
    blocked_until: float = 0.0


@dataclass
class Lease:
    """One admitted call; settle() it with the real token count when known."""

    model: str
    key: str
    entry: list  # the [time, tokens] item inside _Usage.tokens


class RateLimiter:
    def __init__(
        self,
        rpm: int = DEFAULT_RPM,
        tpm: int = DEFAULT_TPM,
        rpd: int = DEFAULT_RPD,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.rpm, self.tpm, self.rpd = rpm, tpm, rpd
        self._clock = clock
        self._sleep = sleep
        self._usage: dict[tuple[str, str], _Usage] = {}
        # One FIFO queue per (model, key): asyncio.Lock wakes waiters in arrival order.
        self._queues: dict[tuple[str, str], asyncio.Lock] = {}

    @classmethod
    def from_env(cls) -> RateLimiter:
        return cls(
            rpm=_int_env("GEMINI_RPM", DEFAULT_RPM),
            tpm=_int_env("GEMINI_TPM", DEFAULT_TPM),
            rpd=_int_env("GEMINI_RPD", DEFAULT_RPD),
        )

    def _day(self, now: float) -> str:
        return datetime.fromtimestamp(now, QUOTA_TZ).date().isoformat()

    def _usage_for(self, model: str, api_key: str, now: float) -> _Usage:
        usage = self._usage.setdefault((model, key_id(api_key)), _Usage())
        while usage.requests and usage.requests[0] <= now - WINDOW_S:
            usage.requests.popleft()
        while usage.tokens and usage.tokens[0][0] <= now - WINDOW_S:
            usage.tokens.popleft()
        today = self._day(now)
        if usage.day != today:
            usage.day, usage.day_requests = today, 0
        return usage

    def try_acquire(self, model: str, api_key: str, est_tokens: int) -> Lease | str:
        """Admit one call and record it, or return why it is refused."""
        now = self._clock()
        usage = self._usage_for(model, api_key, now)
        if now < usage.blocked_until:
            return f"rate limited by Gemini (429), retry in {usage.blocked_until - now:.0f}s"
        if usage.day_requests >= self.rpd:
            return f"RPD limit reached ({self.rpd}/day)"
        if len(usage.requests) >= self.rpm:
            wait = usage.requests[0] + WINDOW_S - now
            return f"RPM limit reached ({self.rpm}/min), free in {wait:.0f}s"
        used = sum(tokens for _, tokens in usage.tokens)
        if used + est_tokens > self.tpm:
            return f"TPM limit reached ({used}+{est_tokens} > {self.tpm}/min)"

        usage.requests.append(now)
        usage.day_requests += 1
        entry = [now, max(0, est_tokens)]
        usage.tokens.append(entry)
        return Lease(model=model, key=key_id(api_key), entry=entry)

    def _wait_s(self, model: str, api_key: str, est_tokens: int) -> float | None:
        """Seconds until every limit admits this call; None if it never can."""
        now = self._clock()
        usage = self._usage_for(model, api_key, now)
        if est_tokens > self.tpm:
            return None
        waits = [0.0]
        if now < usage.blocked_until:
            waits.append(usage.blocked_until - now)
        if usage.day_requests >= self.rpd:
            today = datetime.fromtimestamp(now, QUOTA_TZ)
            midnight = (today + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            waits.append(midnight.timestamp() - now)
        if len(usage.requests) >= self.rpm:
            waits.append(usage.requests[len(usage.requests) - self.rpm] + WINDOW_S - now)
        used = sum(tokens for _, tokens in usage.tokens)
        if used + est_tokens > self.tpm:
            for at, tokens in usage.tokens:  # oldest first: wait until enough expire
                used -= tokens
                if used + est_tokens <= self.tpm:
                    waits.append(at + WINDOW_S - now)
                    break
        return max(waits)

    async def acquire(self, model: str, api_key: str, est_tokens: int, timeout_s: float) -> Lease | str:
        """Queue for a slot for up to timeout_s; a Lease, or why there is none in time."""
        deadline = self._clock() + max(0.0, timeout_s)
        queue = self._queues.setdefault((model, key_id(api_key)), asyncio.Lock())
        try:
            await asyncio.wait_for(queue.acquire(), timeout=max(0.0, deadline - self._clock()))
        except asyncio.TimeoutError:
            return f"queue full: no slot before the deadline ({self.rpm}/min limit)"
        try:
            while True:
                lease = self.try_acquire(model, api_key, est_tokens)
                if not isinstance(lease, str):
                    return lease
                wait = self._wait_s(model, api_key, est_tokens)
                left = deadline - self._clock()
                if wait is None or wait > left:
                    return f"{lease}; no slot before the deadline"
                await self._sleep(wait + 0.01)  # slot frees; then take it
        finally:
            queue.release()

    def settle(self, lease: Lease, actual_tokens: int | None) -> None:
        """Replace the estimate with the real count (no-op when unknown)."""
        if isinstance(actual_tokens, int) and actual_tokens >= 0:
            lease.entry[1] = actual_tokens

    def block(self, model: str, api_key: str, seconds: float = WINDOW_S) -> None:
        """Google said 429: stop using this (model, key) for a while."""
        now = self._clock()
        usage = self._usage_for(model, api_key, now)
        usage.blocked_until = max(usage.blocked_until, now + seconds)


LIMITER = RateLimiter.from_env()


def reset() -> None:
    """Fresh limiter with limits re-read from the environment (tests, tools)."""
    global LIMITER
    LIMITER = RateLimiter.from_env()


def estimate_tokens(text: str) -> int:
    """Rough token count before the call: about 4 characters per token."""
    return len(text) // 4 + 1
