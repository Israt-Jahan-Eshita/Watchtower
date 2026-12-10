"""WS2B Swagger playground for the LLM layer (dev tool, never deployed).

Start it from the repo root (venv active, .env filled in):

    uvicorn tests.compiler.ws2b_playground:app --port 8002
    open http://localhost:8002/docs

Port 8002, so it never clashes with the API (8000) or WS2C's playground (8001).
The real API keeps Swagger off on purpose; this app is separate.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, Field

from compiler import llm
from compiler.prompt import SYSTEM_PROMPT, build_user_message
from tests.compiler import ws2b_live_eval as ev

llm._load_dotenv(str(ev.ROOT / ".env"))

app = FastAPI(title="WS2B LLM playground", description="Try the rule-compiler LLM layer by hand.")

NIGHT0_R2 = [
    {"id": "R-ATO-02", "text": "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."},
    {"id": "R-ATO-03", "text": "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."},
]


class RuleIn(BaseModel):
    id: str
    text: str


class LLMIn(BaseModel):
    rules: list[RuleIn] = Field(default_factory=lambda: [RuleIn(**r) for r in NIGHT0_R2])
    provider: str | None = Field(None, description="groq, gemini or null (= primary, then fallback)")
    budget_s: float = 5.0
    feedback: dict[str, list[str]] | None = None


class TextIn(BaseModel):
    text: str = NIGHT0_R2[1]["text"]
    provider: str | None = None


class GoldenIn(BaseModel):
    files: list[str] | None = Field(None, description="e.g. [\"ws2b_goldens.json\"]; null = every file")
    only: list[str] | None = Field(None, description="golden ids, e.g. [\"b-001\", \"b-021\"]")
    provider: str | None = None
    batch: int = 4
    budget_s: float = 5.0
    failures_only: bool = True


@app.get("/config", summary="Which providers/models are configured (never shows keys)")
def config() -> dict[str, Any]:
    return llm.describe_config()


@app.get("/prompt", summary="The system prompt and its size")
def prompt() -> dict[str, Any]:
    return {"chars": len(SYSTEM_PROMPT), "approx_tokens": len(SYSTEM_PROMPT) // 4, "system_prompt": SYSTEM_PROMPT}


@app.post("/user-message", summary="Preview the user message that would be sent")
def user_message(body: LLMIn) -> dict[str, Any]:
    return {"message": build_user_message([r.model_dump() for r in body.rules], body.feedback)}


@app.post("/llm", summary="llm_compile on several rules (one provider call)")
async def run_llm(body: LLMIn) -> dict[str, Any]:
    return dict(await llm.llm_compile([r.model_dump() for r in body.rules], body.budget_s,
                                      provider=body.provider, feedback=body.feedback))


@app.post("/llm/text", summary="Compile ONE rule text quickly")
async def run_text(body: TextIn) -> dict[str, Any]:
    return dict(await llm.llm_compile([{"id": "R1", "text": body.text}], 5.0, provider=body.provider))


@app.post("/golden", summary="Run goldens through the real LLM and score them")
async def golden(body: GoldenIn) -> dict[str, Any]:
    goldens = ev.load_goldens(body.files)
    if body.only:
        goldens = [g for g in goldens if g["id"] in set(body.only)]
    rep = await ev.eval_goldens(goldens, body.provider, body.batch, body.budget_s)
    if body.failures_only:
        rep["results"] = [r for r in rep["results"] if not r["pass"]]
    return rep


@app.post("/night0", summary="Replay Night 0 through the REAL engine using the real LLM (test adapter)")
async def night0() -> dict[str, Any]:
    return await ev.replay_night(ev.NIGHT0, use_llm=True)


class NightIn(BaseModel):
    path: str = Field("tests/nights/Night_0.json", description="any night file in the Night_0.json format")
    use_llm: bool = Field(True, description="true = real LLM via the test adapter; false = the engine's own compiler")


@app.post("/night", summary="Replay ANY night file (B-*, C-*, D-*, Night_0) through the real engine")
async def night(body: NightIn) -> dict[str, Any]:
    path = (ev.ROOT / body.path).resolve()
    if ev.ROOT not in path.parents or not path.is_file():
        return {"error": "path must be a file inside the repo"}
    return await ev.replay_night(path, use_llm=body.use_llm)


@app.get("/goldens", summary="List golden ids and texts")
def goldens_list() -> list[dict[str, str]]:
    return [{"id": g["id"], "file": g["_file"], "text": g["text"]} for g in ev.load_goldens()]


@app.get("/canonical", summary="Debug: canonical form of a condition JSON string")
def canonical(cond: str) -> dict[str, Any]:
    return {"canonical": ev.canonical(json.loads(cond))}
