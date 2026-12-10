"""HTTP layer for Watchtower: GET /health and POST /decide only.

Reads raw request bytes regardless of Content-Type and guarantees every error
uses {"error": "<CODE>"} (never FastAPI's default 422/500/HTML formats).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.session import SessionManager
from app.validation import validate_envelope_and_type

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("watchtower.main")


def _reject_nonstandard_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant: {token}")


def _parse_json_object(raw_bytes: bytes) -> tuple[dict[str, Any] | None, str | None]:
    if not raw_bytes:
        return None, "MALFORMED_JSON"
    try:
        text = raw_bytes.decode("utf-8")
        parsed = json.loads(text, parse_constant=_reject_nonstandard_constant)
    except (UnicodeDecodeError, ValueError, TypeError):
        return None, "MALFORMED_JSON"
    if not isinstance(parsed, dict):
        return None, "MALFORMED_JSON"
    return parsed, None


def create_app() -> FastAPI:
    """Create a fresh FastAPI app with isolated in-memory SessionManager."""
    service = FastAPI(
        title="Watchtower",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    manager = SessionManager()
    service.state.session_manager = manager

    @service.exception_handler(RequestValidationError)
    async def _handle_validation_error(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

    @service.exception_handler(StarletteHTTPException)
    async def _handle_http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "MALFORMED_JSON" if exc.status_code == 400 else "INTERNAL_ERROR"
        return JSONResponse(status_code=exc.status_code, content={"error": code})

    @service.exception_handler(Exception)
    async def _handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled exception while processing request: %s", exc)
        return JSONResponse(status_code=500, content={"error": "INTERNAL_ERROR"})

    @service.get("/health")
    async def health() -> JSONResponse:
        # Problem Statement §5: GET /health -> 200 {"status": "ok"}
        return JSONResponse(status_code=200, content={"status": "ok"})

    @service.post("/decide")
    async def decide(request: Request) -> JSONResponse:
        # T2: parse from raw bytes regardless of Content-Type.
        raw_bytes = await request.body()
        payload, parse_err = _parse_json_object(raw_bytes)
        if parse_err is not None or payload is None:
            return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

        env_err = validate_envelope_and_type(payload)
        if env_err is not None:
            return JSONResponse(status_code=400, content={"error": env_err})

        status, body = await manager.dispatch(payload)
        return JSONResponse(status_code=status, content=body)

    return service


app = create_app()
