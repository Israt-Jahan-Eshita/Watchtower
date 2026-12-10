"""Compiler playground: Swagger for every compiler part (split plan §7, WS2C).

    uvicorn scripts.compiler_playground:app --port 8001 --reload
    open http://localhost:8001/docs

Dev tool only. The real service keeps Swagger off on purpose (app/main.py);
this app is separate and never deployed. Every endpoint imports its function
lazily: a part that is not merged yet answers 501 {"error": "not implemented yet"}.
Reads .env on start (without overwriting variables already set).
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import Body, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from scripts.env_loader import ensure_repo_on_path, load_env

ensure_repo_on_path()
load_env()

R1_TEXT = (
    "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they "
    "have never paid before, and on top of both of those either the amount is 50000 Taka or more or "
    "the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments "
    "or bill payments) in the 10 minutes before this one, then decline it as an account takeover, "
    "freeze the account, and don't check any further rules."
)
R2_ATO_03_TEXT = (
    "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their "
    "SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep "
    "checking the rest."
)

app = FastAPI(
    title="Watchtower compiler playground",
    description="Try each compiler part by hand. Night 0 texts are the default bodies.",
)


def _not_ready() -> JSONResponse:
    return JSONResponse(status_code=501, content={"error": "not implemented yet"})


class TextIn(BaseModel):
    text: str = Field(default=R1_TEXT)


class RuleIn(BaseModel):
    text: str = Field(default=R2_ATO_03_TEXT)
    when: dict[str, Any] = Field(default={"all": [
        {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    ]})
    then: dict[str, Any] = Field(default={"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False})
    stop: bool = False


class LLMRule(BaseModel):
    id: str
    text: str


class LLMIn(BaseModel):
    rules: list[LLMRule] = Field(default=[LLMRule(id="R-ATO-03", text=R2_ATO_03_TEXT)])
    provider: str | None = Field(default=None, description='"gemini" or null (Gemini is the only provider)')
    budget_s: float = 5.0


class GoldenIn(BaseModel):
    file: str = Field(default="ws2a_goldens.json", description="a file name in tests/compiler/goldens/")
    batch: int = 8
    budget_s: float = 5.0


_NIGHT0_RULESET = {
    "version": "R-2",
    "default": {"decision": "APPROVE", "reason": "NONE"},
    "rules": [
        {"id": "R-ATO-02", "priority": 10, "enabled": True, "text": R1_TEXT},
        {"id": "R-ATO-03", "priority": 20, "enabled": True, "text": R2_ATO_03_TEXT},
    ],
}


@app.post("/outcome", summary="Layer 1: parse_outcome (WS2A)")
def outcome(body: TextIn) -> Any:
    try:
        from compiler.outcome import parse_outcome
    except ImportError:
        return _not_ready()
    return {"outcome": parse_outcome(body.text)}


@app.post("/validate", summary="Layer 3: validate_rule (WS2A)")
def validate(body: RuleIn) -> Any:
    try:
        from compiler.validate import validate_rule
    except ImportError:
        return _not_ready()
    errors = validate_rule(body.text, body.when, body.then, body.stop)
    return {"valid": not errors, "errors": errors}


@app.get("/keywords", summary="Every legal fact name (WS2A)")
def keywords() -> Any:
    try:
        from compiler.keywords import load_keywords
    except ImportError:
        return _not_ready()
    names = load_keywords().all_names()
    return {"count": len(names), "names": names}


@app.get("/prompt", summary="The LLM system prompt and its size (WS2B)")
def prompt() -> Any:
    try:
        from compiler.prompt import SYSTEM_PROMPT
    except ImportError:
        return _not_ready()
    return {"chars": len(SYSTEM_PROMPT), "approx_tokens": len(SYSTEM_PROMPT) // 4, "prompt": SYSTEM_PROMPT}


@app.post("/llm", summary="Layer 2: one llm_compile call (WS2B), no cache, no checks")
async def llm(body: LLMIn) -> Any:
    try:
        from compiler.llm import llm_compile
    except ImportError:
        return _not_ready()
    items = [{"id": r.id, "text": r.text} for r in body.rules]
    return await llm_compile(items, body.budget_s, provider=body.provider)


@app.post("/compile", summary="Full pipeline: compile_ruleset (WS2C), with timing")
async def compile_(
    ruleset: dict[str, Any] = Body(default=_NIGHT0_RULESET),
    budget_s: float = 5.0,
    use_cache: bool = True,
) -> Any:
    try:
        import compiler
        from compiler import cache
    except ImportError:
        return _not_ready()
    if not use_cache:
        cache.clear()
    t0 = time.monotonic()
    out = await compiler.compile_ruleset(ruleset, budget_s)
    elapsed = round(time.monotonic() - t0, 3)
    if not use_cache:
        cache.reset()  # keep the precompiled Night 0 entries for later calls
    return {"elapsed_s": elapsed, **out}


@app.post("/compile/golden", summary="Run one goldens file through the full pipeline")
async def compile_golden(body: GoldenIn) -> Any:
    try:
        from scripts.eval_compiler import golden_files, load_goldens, run_goldens
    except ImportError:
        return _not_ready()
    paths = golden_files(body.file)
    if not paths:
        return JSONResponse(status_code=404, content={"error": f"no goldens file named {body.file}"})
    report = await run_goldens(load_goldens(paths), batch=body.batch, budget_s=body.budget_s)
    return report
