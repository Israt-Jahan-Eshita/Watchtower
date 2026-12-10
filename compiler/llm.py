"""Gemini client with model failover (split plan §4, WS2B).

Gemini only (no Groq). One call compiles every rule in the batch. If the
primary model fails, the fallback model is tried with the time that is left:

    GEMINI_MODEL           primary   (default: gemini-3.8-flash)
    GEMINI_FALLBACK_MODEL  fallback  (default: gemini-3.5-flash-lite)

"Fails" means: network error, timeout, any non-200 status, a blocked or empty
answer, JSON that does not parse, or rules missing from the answer. In the last
case only the missing rules are sent to the fallback model.

GEMINI_API_KEY may be a comma-separated pool. On 429/401/403 the next key is
tried with the same model before moving on to the fallback model.

Every call first queues in compiler.ratelimit for a slot within the RPM/TPM/
RPD limits of its model and key, for as long as the budget allows; with no
slot in time it moves on like a failed call: next key, then the fallback model.

Never raises, never logs keys, and returns within budget_s.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, TypedDict

import httpx

from compiler import ratelimit
from compiler.prompt import SYSTEM_PROMPT, RuleItem, build_user_message

logger = logging.getLogger("watchtower.compiler.llm")

DEFAULT_PRIMARY_MODEL = "gemini-3.8-flash"
DEFAULT_FALLBACK_MODEL = "gemini-3.5-flash-lite"
DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

# Share of the budget the primary model may use when a fallback is configured,
# so the fallback model still has time to answer.
PRIMARY_BUDGET_SHARE = 0.6
# Below this many seconds an HTTP call is not worth starting.
MIN_ATTEMPT_S = 0.3
# Statuses that point at the key (quota, bad key), not the model.
KEY_STATUSES = frozenset({401, 403, 429})

# Tests replace this with httpx.MockTransport; None means real network.
_TRANSPORT: httpx.AsyncBaseTransport | None = None


class LLMResult(TypedDict):
    rules: dict[str, dict]
    provider: str | None
    errors: list[str]
    latency_s: float


class _AttemptError(Exception):
    """One model call failed; key_problem means another key may succeed."""

    def __init__(self, message: str, key_problem: bool = False, status: int | None = None) -> None:
        super().__init__(message)
        self.key_problem = key_problem
        self.status = status


def _env(name: str, default: str = "") -> str:
    # An empty value in .env means "use the default".
    return os.environ.get(name, "").strip() or default


def _base_url() -> str:
    base = _env("GEMINI_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    # The team .env points at the OpenAI-compatible path; this client calls the
    # native generateContent API, so drop a trailing /openai.
    if base.endswith("/openai"):
        base = base[: -len("/openai")]
    return base


def _api_keys() -> list[str]:
    return [k.strip() for k in os.environ.get("GEMINI_API_KEY", "").split(",") if k.strip()]


def _models() -> list[str]:
    primary = _env("GEMINI_MODEL", DEFAULT_PRIMARY_MODEL)
    fallback = _env("GEMINI_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL)
    return [primary] if fallback == primary else [primary, fallback]


def _request_body(items: list[RuleItem], feedback: dict[str, list[str]] | None) -> dict[str, Any]:
    return {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": build_user_message(items, feedback)}]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }


def _answer_text(data: Any) -> str:
    """Concatenate the non-thought text parts of the first candidate."""
    try:
        parts = data["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError):
        raise _AttemptError("no candidate in response (blocked or empty)") from None
    text = "".join(
        p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")
    ).strip()
    if not text:
        raise _AttemptError("empty answer")
    # Some models wrap JSON in a code fence even in JSON mode.
    if text.startswith("```"):
        text = text.strip("`")
        text = text[4:] if text.lower().startswith("json") else text
    return text.strip()


def _parse_rules(text: str, wanted: set[str]) -> dict[str, dict]:
    """id -> {"when", "then", "stop"} for wanted ids whose entry has the right shape."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise _AttemptError("answer is not valid JSON") from None
    rules = data.get("rules") if isinstance(data, dict) else None
    if not isinstance(rules, list):
        raise _AttemptError('answer has no "rules" list')

    parsed: dict[str, dict] = {}
    for entry in rules:
        if not isinstance(entry, dict):
            continue
        rid = entry.get("id")
        if rid not in wanted or rid in parsed:
            continue
        when, then, stop = entry.get("when"), entry.get("then"), entry.get("stop")
        if isinstance(when, dict) and isinstance(then, dict) and type(stop) is bool:
            parsed[rid] = {"when": when, "then": then, "stop": stop}
    return parsed


async def _call_model(
    client: httpx.AsyncClient,
    model: str,
    key: str,
    body: dict[str, Any],
    timeout_s: float,
    wanted: set[str],
) -> tuple[dict[str, dict], int | None]:
    """(parsed rules, total tokens Gemini reports or None)."""
    url = f"{_base_url()}/models/{model}:generateContent"
    try:
        # httpx timeouts are per connect/read/write step, not total; wait_for is
        # the hard wall-clock limit that keeps us inside the budget.
        resp = await asyncio.wait_for(
            client.post(
                url,
                json=body,
                headers={"x-goog-api-key": key},
                timeout=httpx.Timeout(timeout_s),
            ),
            timeout=timeout_s,
        )
    except (httpx.TimeoutException, asyncio.TimeoutError):
        raise _AttemptError(f"timeout after {timeout_s:.1f}s") from None
    except httpx.HTTPError as exc:
        raise _AttemptError(f"network error ({type(exc).__name__})") from None

    if resp.status_code != 200:
        raise _AttemptError(
            f"HTTP {resp.status_code}",
            key_problem=resp.status_code in KEY_STATUSES,
            status=resp.status_code,
        )
    try:
        data = resp.json()
    except ValueError:
        raise _AttemptError("response body is not JSON") from None
    usage = data.get("usageMetadata") if isinstance(data, dict) else None
    tokens = usage.get("totalTokenCount") if isinstance(usage, dict) else None
    return _parse_rules(_answer_text(data), wanted), tokens if type(tokens) is int else None


async def llm_compile(
    items: list[RuleItem],
    budget_s: float,
    provider: str | None = None,
    feedback: dict[str, list[str]] | None = None,
) -> LLMResult:
    """Compile items with the primary Gemini model, falling back to the second model.

    provider is accepted for the frozen interface; only "gemini" is supported.
    """
    start = time.monotonic()
    deadline = start + max(0.0, budget_s)
    errors: list[str] = []
    rules: dict[str, dict] = {}

    def result() -> LLMResult:
        return {
            "rules": rules,
            "provider": "gemini" if rules else None,
            "errors": errors,
            "latency_s": round(time.monotonic() - start, 3),
        }

    try:
        if provider not in (None, "gemini"):
            errors.append(f"provider {provider!r} is not configured; using gemini")
        if not items:
            return result()
        keys = _api_keys()
        if not keys:
            errors.append("GEMINI_API_KEY is not set")
            return result()

        models = _models()
        pending: list[RuleItem] = list(items)

        async with httpx.AsyncClient(transport=_TRANSPORT) as client:
            for index, model in enumerate(models):
                is_last_model = index == len(models) - 1
                if is_last_model:
                    model_deadline = deadline
                else:
                    model_deadline = start + budget_s * PRIMARY_BUDGET_SHARE

                body = _request_body(pending, feedback)
                wanted = {item["id"] for item in pending}
                est_tokens = ratelimit.estimate_tokens(json.dumps(body, ensure_ascii=False))

                for key in keys:
                    remaining = model_deadline - time.monotonic()
                    if remaining < MIN_ATTEMPT_S:
                        errors.append(f"{model}: no time left in budget")
                        break
                    # Global RPM/TPM/RPD per (model, key): queue for a slot, but leave
                    # MIN_ATTEMPT_S for the call itself; no slot in time -> next key, then fallback.
                    lease = await ratelimit.LIMITER.acquire(
                        model, key, est_tokens, timeout_s=remaining - MIN_ATTEMPT_S
                    )
                    if isinstance(lease, str):
                        errors.append(f"{model}: {lease}")
                        continue
                    remaining = model_deadline - time.monotonic()  # time spent queueing
                    try:
                        got, used_tokens = await _call_model(client, model, key, body, remaining, wanted)
                    except _AttemptError as exc:
                        errors.append(f"{model}: {exc}")
                        if exc.status == 429:
                            ratelimit.LIMITER.block(model, key)
                        if exc.key_problem:
                            continue  # same model, next key in the pool
                        break  # model problem: go to the fallback model
                    ratelimit.LIMITER.settle(lease, used_tokens)
                    rules.update(got)
                    missing = wanted - got.keys()
                    if missing:
                        errors.append(f"{model}: no usable answer for {sorted(missing)}")
                    logger.info(
                        "Gemini model %s compiled %d/%d rules", model, len(got), len(wanted)
                    )
                    break

                pending = [item for item in pending if item["id"] not in rules]
                if not pending:
                    break
                if not is_last_model:
                    logger.warning(
                        "Gemini model %s failed for %d rule(s); failing over to %s",
                        model, len(pending), models[index + 1],
                    )
    except Exception as exc:  # never raise (split plan §4)
        errors.append(f"unexpected error ({type(exc).__name__})")
        logger.error("llm_compile unexpected error: %s", type(exc).__name__)

    return result()
