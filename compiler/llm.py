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
    url = f"{_env('GEMINI_BASE_URL', DEFAULT_BASE_URL).rstrip('/')}/models/{model}:generateContent"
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
"""WS2B: LLM calls for the rule compiler (Groq + Gemini), safe by construction.

Public interface (frozen, WS2_COMPILER_SPLIT_PLAN §4):

    async def llm_compile(items, budget_s, provider=None, feedback=None) -> LLMResult

Guarantees:
- ONE provider call carries all rules of a ruleset (never one call per rule).
- NEVER raises. Always returns within budget_s (plus a few ms).
- provider=None: COMPILER_PRIMARY first, then the other configured provider on failure.
  provider="groq"|"gemini": only that provider (used by WS2C for its retry).
- temperature 0, JSON output, bounded concurrency (semaphore), one quick retry on 429/5xx.
- API keys are read from the environment only, sent in headers only, and never logged
  or put into error strings.

Environment variables (see .env.example):
    COMPILER_PRIMARY            groq | gemini (default: gemini if configured, else groq)
    GEMINI_API_KEY              one key, or several separated by commas (rotated on 429)
    GEMINI_MODEL                model id, or several separated by commas
    GEMINI_FALLBACK_MODEL       optional extra model(s), used after GEMINI_MODEL on 404, 5xx or bad JSON
    GEMINI_BASE_URL             default https://generativelanguage.googleapis.com/v1beta
    GEMINI_THINKING             optional: minimal|low|medium|high (thinkingLevel) or an integer
                                (thinkingBudget, 0 = off). Empty = send nothing.
    GROQ_API_KEY / GROQ_MODEL / GROQ_BASE_URL   same idea for Groq (OpenAI-compatible API)
    LLM_MAX_CONCURRENCY         default 4
    LLM_MAX_OUTPUT_TOKENS       default 8192
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, TypedDict

import httpx

from compiler.prompt import SYSTEM_PROMPT, RuleItem, build_user_message

logger = logging.getLogger("watchtower.compiler.llm")

PROVIDERS = ("groq", "gemini")
DEFAULT_BASE_URLS = {
    "groq": "https://api.groq.com/openai/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}

# Team .env convention: empty GEMINI_MODEL / GEMINI_FALLBACK_MODEL fall back to these.
DEFAULT_MODELS = {"gemini": ("gemini-3.8-flash",)}
DEFAULT_FALLBACK_MODELS = {"gemini": ("gemini-3.5-flash-lite",)}

SAFETY_MARGIN_S = 0.15      # keep this much of the budget unused
MIN_CALL_S = 0.6            # never start a provider call with less time than this
RETRY_JITTER_S = (0.05, 0.25)
MAX_TRIES_PER_PROVIDER = 6  # quick retries while budget remains (Gemini 503s come back in under 1 s)

# Tests inject httpx.MockTransport here. Production leaves it None.
_TRANSPORT: httpx.AsyncBaseTransport | None = None


class LLMResult(TypedDict):
    rules: dict[str, dict]     # id -> {"when": ..., "then": ..., "stop": ...}  (only ids that parsed)
    provider: str | None       # "groq" | "gemini" | None
    errors: list[str]
    latency_s: float


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class ProviderConfig:
    name: str
    keys: list[str]
    models: list[str]
    base_url: str
    thinking: str = ""
    key_index: int = 0
    secrets: list[str] = field(default_factory=list)


def _split_env(name: str) -> list[str]:
    raw = os.environ.get(name, "") or ""
    vals = [v.strip().strip('"').strip("'") for v in raw.split(",")]
    return [v for v in vals if v and not v.lower().startswith("your_") and v.lower() not in {"changeme", "none", "null"}]


_KEY_ROTATION: dict[str, int] = {}


def provider_config(name: str) -> ProviderConfig | None:
    """Read one provider's settings from the environment. None if not usable."""
    up = name.upper()
    keys = _split_env(f"{up}_API_KEY")
    primary_models = _split_env(f"{up}_MODEL") or list(DEFAULT_MODELS.get(name, ()))
    fallback_models = _split_env(f"{up}_FALLBACK_MODEL") or list(DEFAULT_FALLBACK_MODELS.get(name, ()))
    models = []
    for m in primary_models + fallback_models:
        if m not in models:
            models.append(m)
    if not keys or not models:
        return None
    base = (os.environ.get(f"{up}_BASE_URL") or DEFAULT_BASE_URLS[name]).strip().rstrip("/")
    if name == "gemini" and base.endswith("/openai"):
        base = base[: -len("/openai")]  # we call the native generateContent API, not the OpenAI-style one
    thinking = (os.environ.get("GEMINI_THINKING", "") or "").strip() if name == "gemini" else ""
    start = _KEY_ROTATION.get(name, 0) % len(keys)
    return ProviderConfig(name=name, keys=keys, models=models, base_url=base,
                          thinking=thinking, key_index=start, secrets=list(keys))


def configured_providers() -> list[str]:
    return [p for p in PROVIDERS if provider_config(p) is not None]


def provider_order(provider: str | None = None) -> list[str]:
    """Providers to try, in order, for this call."""
    if provider:
        p = provider.strip().lower()
        return [p] if p in PROVIDERS else []
    primary = (os.environ.get("COMPILER_PRIMARY", "") or "").strip().lower()
    available = configured_providers()
    if primary not in PROVIDERS:
        primary = "gemini" if "gemini" in available else "groq"
    other = "groq" if primary == "gemini" else "gemini"
    # Only providers that have a key and a model; a Gemini-only setup never touches Groq.
    return [p for p in (primary, other) if p in available] or [primary]


def describe_config() -> dict[str, Any]:
    """Safe-to-print summary of the configuration (never includes keys)."""
    out: dict[str, Any] = {"order": provider_order(), "providers": {}}
    for p in PROVIDERS:
        cfg = provider_config(p)
        out["providers"][p] = (
            {"configured": True, "models": cfg.models, "keys": len(cfg.keys), "base_url": cfg.base_url,
             **({"thinking": cfg.thinking} if p == "gemini" else {})}
            if cfg else {"configured": False}
        )
    return out


# ---------------------------------------------------------------------------
# Concurrency limit (one semaphore per event loop, so tests with several loops work)
# ---------------------------------------------------------------------------

_SEMAPHORES: dict[int, asyncio.Semaphore] = {}


def _semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _SEMAPHORES.get(id(loop))
    if sem is None:
        try:
            n = max(1, int(os.environ.get("LLM_MAX_CONCURRENCY", "4")))
        except ValueError:
            n = 4
        sem = asyncio.Semaphore(n)
        _SEMAPHORES.clear()  # old loops are gone; keep the dict small
        _SEMAPHORES[id(loop)] = sem
    return sem


def _max_tokens() -> int:
    try:
        return max(512, int(os.environ.get("LLM_MAX_OUTPUT_TOKENS", "8192")))
    except ValueError:
        return 8192


# ---------------------------------------------------------------------------
# Response parsing and light, unambiguous normalisation
# ---------------------------------------------------------------------------

_OP_ALIASES = {
    "==": "eq", "=": "eq", "equals": "eq", "eq": "eq",
    "!=": "neq", "<>": "neq", "ne": "neq", "neq": "neq", "not_equals": "neq",
    ">": "gt", "gt": "gt", ">=": "gte", "ge": "gte", "gte": "gte",
    "<": "lt", "lt": "lt", "<=": "lte", "le": "lte", "lte": "lte",
    "in": "in", "not_in": "not_in", "notin": "not_in", "not in": "not_in", "nin": "not_in",
    "contains_any": "contains_any", "containsany": "contains_any",
    "is_missing": "is_missing", "ismissing": "is_missing", "is_null": "is_missing",
}
_GROUP_ALIASES = {"all": "all", "and": "all", "any": "any", "or": "any", "not": "not"}


def normalize_condition(cond: Any, depth: int = 0) -> Any:
    """Fix only spelling-level slips (">=" -> "gte", "and" -> "all", missing is_missing value).

    Never changes meaning: facts, values and structure stay as the model wrote them.
    Anything unrecognised is returned unchanged so WS2A's validator can reject it.
    """
    if depth > 12 or not isinstance(cond, dict):
        return cond
    if "fact" in cond or "op" in cond:
        out = dict(cond)
        op = out.get("op")
        if isinstance(op, str):
            out["op"] = _OP_ALIASES.get(op.strip().lower(), op)
        if out.get("op") == "is_missing":
            out["value"] = None
        if isinstance(out.get("fact"), str):
            out["fact"] = out["fact"].strip()
        return out
    if len(cond) == 1:
        (k, v), = cond.items()
        key = _GROUP_ALIASES.get(str(k).strip().lower())
        if key in ("all", "any") and isinstance(v, list):
            return {key: [normalize_condition(c, depth + 1) for c in v]}
        if key == "not":
            if isinstance(v, list) and len(v) == 1:
                v = v[0]
            return {"not": normalize_condition(v, depth + 1)}
    return cond


def _normalize_then(then: Any) -> Any:
    if not isinstance(then, dict):
        return then
    out = dict(then)
    for k in ("decision", "reason"):
        if isinstance(out.get(k), str):
            out[k] = out[k].strip().upper().replace(" ", "_")
    return out


_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


def _extract_json(text: str) -> Any:
    t = _FENCE.sub("", text.strip())
    try:
        return json.loads(t)
    except (ValueError, TypeError):
        pass
    # Fall back to the outermost {...} block (models sometimes add a sentence).
    start, end = t.find("{"), t.rfind("}")
    if start != -1 and end > start:
        return json.loads(t[start:end + 1])
    raise ValueError("no JSON object in model output")


def parse_rules(text: str, wanted_ids: list[str]) -> tuple[dict[str, dict], list[str]]:
    """Parse the model's text into {id: {when, then, stop}}. Never raises."""
    errors: list[str] = []
    try:
        data = _extract_json(text)
    except Exception as exc:  # noqa: BLE001 - any parse problem is just an error string
        return {}, [f"invalid JSON from model: {type(exc).__name__}"]

    if isinstance(data, dict) and isinstance(data.get("rules"), list):
        items = data["rules"]
    elif isinstance(data, list):
        items = data
    elif isinstance(data, dict) and isinstance(data.get("rules"), dict):
        items = [{"id": k, **v} for k, v in data["rules"].items() if isinstance(v, dict)]
    elif isinstance(data, dict) and "when" in data and len(wanted_ids) == 1:
        items = [{"id": wanted_ids[0], **data}]
    else:
        return {}, ["model JSON has no 'rules' list"]

    wanted = set(wanted_ids)
    rules: dict[str, dict] = {}
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f"rules[{i}] is not an object")
            continue
        rid = item.get("id")
        if rid is None and len(wanted_ids) == len(items):
            rid = wanted_ids[i]
        rid = str(rid) if rid is not None else None
        if rid not in wanted:
            errors.append(f"model returned unknown id {rid!r}")
            continue
        when = item.get("when")
        if not isinstance(when, dict):
            errors.append(f"{rid}: missing or non-object 'when'")
            continue
        rules[rid] = {
            "when": normalize_condition(when),
            "then": _normalize_then(item.get("then")),
            "stop": item.get("stop"),
        }
    for rid in wanted_ids:
        if rid not in rules and not any(e.startswith(f"{rid}:") for e in errors):
            errors.append(f"{rid}: not in model answer")
    return rules, errors


# ---------------------------------------------------------------------------
# HTTP calls
# ---------------------------------------------------------------------------

class _CallFailed(Exception):
    def __init__(self, kind: str, status: int | None, detail: str = ""):
        super().__init__(kind)
        self.kind, self.status, self.detail = kind, status, detail


def _all_secrets() -> list[str]:
    out: list[str] = []
    for p in PROVIDERS:
        out += _split_env(f"{p.upper()}_API_KEY")
    return out


def _redact(text: str, secrets: list[str]) -> str:
    for s in sorted(set(secrets) | set(_all_secrets()), key=len, reverse=True):
        if s:
            text = text.replace(s, "***")
    return re.sub(r"(key=)[^&\s\"']+", r"\1***", text)


def _gemini_request(cfg: ProviderConfig, model: str, key: str, system: str, user: str,
                    use_thinking: bool) -> tuple[str, dict, dict]:
    url = f"{cfg.base_url}/models/{model}:generateContent"
    gen: dict[str, Any] = {"temperature": 0, "responseMimeType": "application/json",
                           "maxOutputTokens": _max_tokens()}
    if use_thinking and cfg.thinking:
        t = cfg.thinking.lower()
        gen["thinkingConfig"] = ({"thinkingBudget": int(t)} if t.lstrip("-").isdigit()
                                 else {"thinkingLevel": t})
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": gen,
    }
    return url, {"x-goog-api-key": key, "Content-Type": "application/json"}, body


def _groq_request(cfg: ProviderConfig, model: str, key: str, system: str, user: str) -> tuple[str, dict, dict]:
    url = f"{cfg.base_url}/chat/completions"
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": _max_tokens(),
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    return url, {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, body


def _text_from_response(name: str, data: Any) -> str:
    if name == "gemini":
        cands = data.get("candidates") or []
        if not cands:
            reason = (data.get("promptFeedback") or {}).get("blockReason", "no candidates")
            raise _CallFailed("blocked", 200, str(reason))  # retrying the same text will not help
        parts = (cands[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
        if not text:
            raise _CallFailed("empty", 200, str(cands[0].get("finishReason", "empty")))
        return text
    choices = data.get("choices") or []
    if not choices:
        raise _CallFailed("empty", 200, "no choices")
    text = (choices[0].get("message") or {}).get("content") or ""
    if not text:
        raise _CallFailed("empty", 200, "empty content")
    return text


async def _post(cfg: ProviderConfig, url: str, headers: dict, body: dict, timeout_s: float) -> Any:
    timeout = httpx.Timeout(timeout_s, connect=min(timeout_s, 3.0))
    async with httpx.AsyncClient(timeout=timeout, transport=_TRANSPORT) as client:
        resp = await client.post(url, headers=headers, json=body)
    if resp.status_code != 200:
        detail = ""
        try:
            err = resp.json().get("error", {})
            detail = err.get("message", "") if isinstance(err, dict) else str(err)
        except Exception:  # noqa: BLE001
            detail = resp.text[:200]
        raise _CallFailed("http", resp.status_code, _redact(detail[:200], cfg.secrets))
    try:
        return resp.json()
    except ValueError as exc:
        raise _CallFailed("bad_body", 200, "response is not JSON") from exc


async def _run_provider(cfg: ProviderConfig, items: list[RuleItem], feedback: dict | None,
                        deadline: float, errors: list[str]) -> dict[str, dict] | None:
    """Try one provider (with quick retries). Returns parsed rules or None."""
    wanted = [str(it["id"]) for it in items]
    user = build_user_message(items, feedback)
    model_idx, use_thinking, best = 0, True, None
    for _attempt in range(MAX_TRIES_PER_PROVIDER):
        remaining = deadline - time.monotonic() - SAFETY_MARGIN_S
        if remaining < MIN_CALL_S:
            errors.append(f"{cfg.name}: not enough time left for a call")
            break
        model = cfg.models[model_idx]
        key = cfg.keys[cfg.key_index % len(cfg.keys)]
        if cfg.name == "gemini":
            url, headers, body = _gemini_request(cfg, model, key, SYSTEM_PROMPT, user, use_thinking)
        else:
            url, headers, body = _groq_request(cfg, model, key, SYSTEM_PROMPT, user)
        t0 = time.monotonic()
        try:
            sem = _semaphore()
            await asyncio.wait_for(sem.acquire(), timeout=remaining)
            try:
                remaining = deadline - time.monotonic() - SAFETY_MARGIN_S
                if remaining < MIN_CALL_S:
                    errors.append(f"{cfg.name}: waited too long for a free slot")
                    break
                data = await asyncio.wait_for(_post(cfg, url, headers, body, remaining), timeout=remaining)
            finally:
                sem.release()
            text = _text_from_response(cfg.name, data)
            rules, perrs = parse_rules(text, wanted)
            logger.info("llm %s/%s ok in %.2fs: %d/%d rules", cfg.name, model, time.monotonic() - t0,
                        len(rules), len(wanted))
            if rules and not perrs:
                return rules
            errors.extend(f"{cfg.name}: {e}" for e in perrs)
            if rules and (best is None or len(rules) > len(best)):
                best = rules
            if rules:
                return best  # partial answer: WS2C retries the missing ids with feedback
            if model_idx + 1 < len(cfg.models):
                model_idx += 1  # nothing usable: try the fallback model
            continue  # one more try if time allows
        except (asyncio.TimeoutError, httpx.TimeoutException):
            errors.append(f"{cfg.name}: timeout after {time.monotonic() - t0:.2f}s")
            logger.warning("llm %s/%s timeout", cfg.name, model)
            break  # the budget is gone; retrying would only overrun it
        except _CallFailed as exc:
            errors.append(f"{cfg.name}: {exc.kind} {exc.status or ''} {exc.detail}".strip())
            logger.warning("llm %s/%s failed: %s %s", cfg.name, model, exc.kind, exc.status)
            st = exc.status or 0
            low = exc.detail.lower()
            if st == 400 and use_thinking and cfg.thinking and "think" in low:
                use_thinking = False           # model does not accept thinkingConfig
                continue
            if st == 404 or (st == 400 and "model" in low and ("not found" in low or "not supported" in low)):
                if model_idx + 1 < len(cfg.models):
                    model_idx += 1             # try the next configured model
                    continue
                break
            bad_key = st in (401, 403) or (st == 400 and "api key" in low)
            if st == 429 or (bad_key and len(cfg.keys) > 1):
                cfg.key_index += 1             # rotate key if several are configured
                _KEY_ROTATION[cfg.name] = cfg.key_index
                if st == 429:
                    await _sleep_jitter(deadline)
                continue
            if st >= 500 or exc.kind in ("empty", "bad_body"):
                # Overloaded (503) or broken answer: rotate through the configured models.
                # Each Gemini model has its own capacity, so the next one often answers.
                model_idx = (model_idx + 1) % len(cfg.models)
                await _sleep_jitter(deadline)
                continue
            break                              # 400/401/403: retrying will not help
        except httpx.HTTPError as exc:
            errors.append(f"{cfg.name}: network error {type(exc).__name__}")
            logger.warning("llm %s network error %s", cfg.name, type(exc).__name__)
            await _sleep_jitter(deadline)
            continue
    return best


async def _sleep_jitter(deadline: float) -> None:
    pause = random.uniform(*RETRY_JITTER_S)
    if deadline - time.monotonic() - SAFETY_MARGIN_S - pause > MIN_CALL_S:
        await asyncio.sleep(pause)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

async def llm_compile(items: list[RuleItem], budget_s: float,
                      provider: str | None = None,
                      feedback: dict[str, list[str]] | None = None) -> LLMResult:
    """Compile all given rule texts with ONE provider call. Never raises; returns within budget_s."""
    t0 = time.monotonic()
    errors: list[str] = []
    try:
        clean: list[RuleItem] = []
        for it in items or []:
            if isinstance(it, dict) and it.get("id") is not None and isinstance(it.get("text"), str):
                clean.append({"id": str(it["id"]), "text": it["text"]})
            else:
                errors.append(f"skipped malformed item {str(it)[:60]!r}")
        if not clean:
            return {"rules": {}, "provider": None, "errors": errors or ["no rules to compile"],
                    "latency_s": 0.0}
        try:
            budget = float(budget_s)
        except (TypeError, ValueError):
            budget = 5.0
        deadline = t0 + max(0.0, budget)

        order = provider_order(provider)
        if not order:
            errors.append(f"unknown provider {provider!r}")
        configs = []
        missing: list[str] = []
        for name in order:
            cfg = provider_config(name)
            if cfg is None:
                missing.append(f"{name}: not configured (set {name.upper()}_API_KEY and {name.upper()}_MODEL)")
            else:
                configs.append(cfg)
        if not configs or provider:
            errors.extend(missing)  # an unused optional fallback is not an error

        best: dict[str, dict] = {}
        best_provider: str | None = None
        for idx, cfg in enumerate(configs):
            # With a fallback still waiting, the first provider may use about 65% of the
            # time that is left, so the fallback always gets a real chance.
            if idx < len(configs) - 1:
                left = deadline - time.monotonic()
                sub_deadline = time.monotonic() + left * 0.65
            else:
                sub_deadline = deadline
            rules = await _run_provider(cfg, clean, feedback, sub_deadline, errors)
            if rules and len(rules) > len(best):
                best, best_provider = rules, cfg.name
            if best and len(best) == len(clean):
                break
        return {"rules": best, "provider": best_provider, "errors": errors,
                "latency_s": round(time.monotonic() - t0, 3)}
    except Exception as exc:  # noqa: BLE001 - the contract says never raise
        logger.exception("llm_compile unexpected error")
        return {"rules": {}, "provider": None, "errors": errors + [f"unexpected {type(exc).__name__}"],
                "latency_s": round(time.monotonic() - t0, 3)}


# ---------------------------------------------------------------------------
# Tiny CLI:  python -m compiler.llm "rule text" ["another rule text" ...]
# ---------------------------------------------------------------------------

def _load_dotenv(path: str = ".env") -> None:
    """Minimal .env reader (no python-dotenv). Skips comments and lines without '='."""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k and " " not in k:
                    os.environ.setdefault(k, v.strip().strip('"').strip("'"))
    except OSError:
        pass


def _main() -> None:  # pragma: no cover - manual tool
    import argparse
    import sys

    ap = argparse.ArgumentParser(description="Compile rule texts with the LLM layer (WS2B).")
    ap.add_argument("texts", nargs="*", help="rule texts (default: the Night 0 texts)")
    ap.add_argument("--provider", choices=PROVIDERS, default=None)
    ap.add_argument("--budget", type=float, default=5.0)
    args = ap.parse_args()
    _load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")  # Bangla on Windows consoles
    from compiler.prompt import FEW_SHOTS
    texts = args.texts or [FEW_SHOTS[1]["text"], FEW_SHOTS[2]["text"]]
    items = [{"id": f"R{i + 1}", "text": t} for i, t in enumerate(texts)]
    print(json.dumps(describe_config(), indent=1))
    res = asyncio.run(llm_compile(items, args.budget, provider=args.provider))
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":  # pragma: no cover
    _main()
