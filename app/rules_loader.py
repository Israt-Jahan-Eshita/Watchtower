"""Selects the active rule compiler via env var COMPILER=stub|real (engine contract)."""

from __future__ import annotations

import asyncio
import copy
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

from app import compiler_stub, policy

logger = logging.getLogger("watchtower.rules_loader")

CompilerFn = Callable[[dict[str, Any], float], Awaitable[dict[str, Any]]]


def get_compiler() -> CompilerFn:
    """Resolve the compiler function from env COMPILER without code edits."""
    mode = os.environ.get("COMPILER", "stub").strip().lower()
    if mode == "real":
        try:
            from compiler import compile_ruleset as real_compile  # type: ignore[attr-defined]

            if callable(real_compile):
                return real_compile
            logger.error("compiler.compile_ruleset is not callable; falling back to stub")
        except Exception as exc:  # pragma: no cover - defensive fallback
            logger.error("Failed to import real compiler (%s); falling back to stub", exc)
    return compiler_stub.compile_ruleset


async def compile_ruleset_safe(
    ruleset: dict[str, Any],
    budget_s: float = policy.COMPILE_BUDGET_S,
) -> dict[str, Any]:
    """Call the configured compiler safely; never raises, always enforces budget."""
    compiler_fn = get_compiler()
    try:
        result = await asyncio.wait_for(
            compiler_fn(ruleset, budget_s),
            timeout=budget_s + 0.5,
        )
        if isinstance(result, dict) and isinstance(result.get("compiled"), dict):
            return result
        logger.error("Compiler returned malformed structure; using empty ruleset")
    except asyncio.TimeoutError:
        logger.error("Compiler exceeded budget of %.2fs; using empty ruleset", budget_s)
    except Exception as exc:
        logger.error("Compiler raised unexpected error: %s; using empty ruleset", exc)

    return {
        "ok": False,
        "compiled": {
            "version": ruleset.get("version", ""),
            "default": copy.deepcopy(
                ruleset.get("default", {"decision": "APPROVE", "reason": "NONE"})
            ),
            "rules": [],
        },
        "warnings": ["compiler failed or timed out"],
    }
