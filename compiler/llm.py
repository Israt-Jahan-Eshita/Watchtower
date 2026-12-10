"""LLM calls for the rule compiler (Groq + Gemini), safe by construction.

Public interface:

    async def llm_compile(items, budget_s, provider=None, feedback=None) -> LLMResult

Guarantees:
- ONE provider call carries all rules of a ruleset (never one call per rule).
- NEVER raises. Always returns within budget_s (plus a few ms).
- provider=None: COMPILER_PRIMARY first, then the other configured provider on failure.
  provider="groq"|"gemini": only that provider (used by compile_ruleset for its retry).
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

from compiler import ratelimit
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
# With another (model, key) still untried, a call may queue in compiler.ratelimit for at most
# this share of the time left, so the next pair still gets a real chance.
LIMITER_WAIT_SHARE = 0.6
# While another model is still untried, one call may use at most this share of the time
# left, so a slow (thinking) primary cannot eat the whole budget: the fallback model
# still gets a real chance to answer before the engine's deadline.
CALL_SHARE_WITH_FALLBACK = 0.6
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
    Anything unrecognised is returned unchanged so the validator can reject it.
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


def _pairs_from(cfg: ProviderConfig, model_idx: int) -> list[tuple[int, int]]:
    """(model, key) index pairs in the order to try them: the current model with every key
    (starting at the current key), then each following model the same way."""
    n_models, n_keys = len(cfg.models), len(cfg.keys)
    first_key = cfg.key_index % n_keys
    return [((model_idx + m) % n_models, (first_key + k) % n_keys)
            for m in range(n_models) for k in range(n_keys)]


def _usage_tokens(data: Any) -> int | None:
    try:
        tokens = data["usageMetadata"]["totalTokenCount"]
    except (KeyError, TypeError):
        return None
    return tokens if type(tokens) is int else None


def _other_model_left(cfg: ProviderConfig, model_idx: int, unusable: set[tuple[int, int]],
                      timed_out: set[int]) -> int | None:
    """The next model index (after model_idx) that has not timed out and still has a usable key."""
    n_models, n_keys = len(cfg.models), len(cfg.keys)
    for step in range(1, n_models):
        m = (model_idx + step) % n_models
        if m not in timed_out and any((m, k) not in unusable for k in range(n_keys)):
            return m
    return None


async def _run_provider(cfg: ProviderConfig, items: list[RuleItem], feedback: dict | None,
                        deadline: float, errors: list[str]) -> dict[str, dict] | None:
    """Try one provider (with quick retries). Returns parsed rules or None.

    Gemini calls go through compiler.ratelimit: every (model, key) pair has its own
    RPM/TPM/RPD budget. A pair the limiter refuses, or that answered 429, is not used
    again in this call: the next key is tried, then the next model, with no HTTP call
    wasted on a pair that is known to be out of quota.
    """
    wanted = [str(it["id"]) for it in items]
    user = build_user_message(items, feedback)
    model_idx, use_thinking, best = 0, True, None
    limited = cfg.name == "gemini"
    unusable: set[tuple[int, int]] = set()  # (model_idx, key_idx) refused or 429 in this call
    timed_out: set[int] = set()             # model indexes that timed out in this call
    http_calls = 0
    while http_calls < MAX_TRIES_PER_PROVIDER:
        remaining = deadline - time.monotonic() - SAFETY_MARGIN_S
        if remaining < MIN_CALL_S:
            errors.append(f"{cfg.name}: not enough time left for a call")
            break
        lease: ratelimit.Lease | None = None
        if limited:
            candidates = [p for p in _pairs_from(cfg, model_idx) if p not in unusable]
            if not candidates:
                break  # every (model, key) is out of quota for now
            model_idx, key_idx = candidates[0]
            cfg.key_index = key_idx
        model = cfg.models[model_idx]
        key = cfg.keys[cfg.key_index % len(cfg.keys)]
        if cfg.name == "gemini":
            url, headers, body = _gemini_request(cfg, model, key, SYSTEM_PROMPT, user, use_thinking)
        else:
            url, headers, body = _groq_request(cfg, model, key, SYSTEM_PROMPT, user)
        if limited:
            others_left = len(candidates) > 1
            wait_s = (remaining * LIMITER_WAIT_SHARE if others_left else remaining) - MIN_CALL_S
            est = ratelimit.estimate_tokens(json.dumps(body, ensure_ascii=False))
            got = await ratelimit.LIMITER.acquire(model, key, est, timeout_s=max(0.0, wait_s))
            if isinstance(got, str):
                errors.append(f"{cfg.name}: {model}: {got}")
                unusable.add((model_idx, cfg.key_index % len(cfg.keys)))
                continue  # next key, then next model; no HTTP call made
            lease = got
            remaining = deadline - time.monotonic() - SAFETY_MARGIN_S  # time spent queueing
            if remaining < MIN_CALL_S:
                errors.append(f"{cfg.name}: not enough time left for a call")
                break
        http_calls += 1
        t0 = time.monotonic()
        try:
            sem = _semaphore()
            await asyncio.wait_for(sem.acquire(), timeout=remaining)
            try:
                remaining = deadline - time.monotonic() - SAFETY_MARGIN_S
                if remaining < MIN_CALL_S:
                    errors.append(f"{cfg.name}: waited too long for a free slot")
                    break
                call_s = remaining
                if _other_model_left(cfg, model_idx, unusable, timed_out):
                    call_s = max(MIN_CALL_S, min(remaining, remaining * CALL_SHARE_WITH_FALLBACK))
                data = await asyncio.wait_for(_post(cfg, url, headers, body, call_s), timeout=call_s)
            finally:
                sem.release()
            if lease is not None:
                ratelimit.LIMITER.settle(lease, _usage_tokens(data))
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
                return best  # partial answer: compile_ruleset retries the missing ids with feedback
            if model_idx + 1 < len(cfg.models):
                model_idx += 1  # nothing usable: try the fallback model
            continue  # one more try if time allows
        except (asyncio.TimeoutError, httpx.TimeoutException):
            errors.append(f"{cfg.name}: timeout after {time.monotonic() - t0:.2f}s")
            logger.warning("llm %s/%s timeout", cfg.name, model)
            timed_out.add(model_idx)
            unusable.update((model_idx, k) for k in range(len(cfg.keys)))
            nxt = _other_model_left(cfg, model_idx, unusable, timed_out)
            if nxt is None:
                break  # no other model to try; retrying would only overrun the budget
            model_idx = nxt  # a slow model: give the fallback model the time that is left
            continue
        except _CallFailed as exc:
            errors.append(f"{cfg.name}: {exc.kind} {exc.status or ''} {exc.detail}".strip())
            logger.warning("llm %s/%s failed: %s %s", cfg.name, model, exc.kind, exc.status)
            st = exc.status or 0
            low = exc.detail.lower()
            pair = (model_idx, cfg.key_index % len(cfg.keys))
            if st == 400 and use_thinking and cfg.thinking and "think" in low:
                use_thinking = False           # model does not accept thinkingConfig
                continue
            if st == 404 or (st == 400 and "model" in low and ("not found" in low or "not supported" in low)):
                if limited:
                    unusable.update((model_idx, k) for k in range(len(cfg.keys)))
                if model_idx + 1 < len(cfg.models):
                    model_idx += 1             # try the next configured model
                    continue
                if limited:
                    continue                   # the pair list decides if anything is left
                break
            bad_key = st in (401, 403) or (st == 400 and "api key" in low)
            if st == 429:
                if limited:
                    ratelimit.LIMITER.block(model, key)  # Google's count says no: rest of the minute
                    unusable.add(pair)
                cfg.key_index += 1             # rotate key if several are configured
                _KEY_ROTATION[cfg.name] = cfg.key_index
                if not limited:
                    await _sleep_jitter(deadline)
                continue
            if bad_key and len(cfg.keys) > 1:
                if limited:
                    unusable.update((m, pair[1]) for m in range(len(cfg.models)))
                cfg.key_index += 1
                _KEY_ROTATION[cfg.name] = cfg.key_index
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

    ap = argparse.ArgumentParser(description="Compile rule texts with the LLM layer.")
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
