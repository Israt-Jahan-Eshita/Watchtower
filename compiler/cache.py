"""Layer 0: compiled-rule cache keyed by sha256(rule text) (split plan §4, WS2C).

A RULES_UPDATE usually repeats most rules, so only unseen texts reach the LLM
(Prompt 1B, Layer 0). The cache is preloaded from compiler/precompiled.json
(the Night 0 texts) and lives for the whole process; it only ever holds rules
that passed validation. Entries are copied in and out so neither the engine
nor the caller can change a cached rule.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger("watchtower.compiler.cache")

PRECOMPILED_PATH = Path(__file__).resolve().parent / "precompiled.json"

# sha256(text) -> {"when": CONDITION, "then": {...}, "stop": bool}
_entries: dict[str, dict[str, Any]] = {}


def text_key(text: str) -> str:
    """Cache key: hex sha256 of the exact rule text (no trimming or case folding)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def get(text: str) -> dict[str, Any] | None:
    """The cached {"when", "then", "stop"} for this exact text, or None."""
    hit = _entries.get(text_key(text))
    return copy.deepcopy(hit) if hit is not None else None


def put(text: str, rule: dict[str, Any]) -> None:
    """Store a validated rule's when/then/stop under its text."""
    _entries[text_key(text)] = copy.deepcopy(
        {"when": rule["when"], "then": rule["then"], "stop": rule["stop"]}
    )


def size() -> int:
    return len(_entries)


def clear() -> None:
    """Empty the cache, precompiled entries included (eval runs use this)."""
    _entries.clear()


def load_precompiled(path: Path = PRECOMPILED_PATH) -> int:
    """Add every entry of precompiled.json; returns how many were loaded. Never raises."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        loaded = 0
        for item in data.get("rules", []):
            put(item["text"], item)
            loaded += 1
        return loaded
    except Exception as exc:  # a broken file must not break compiling
        logger.error("Could not load %s: %s", path.name, type(exc).__name__)
        return 0


def reset() -> None:
    """Back to the start-of-process state: empty, then the precompiled entries."""
    clear()
    load_precompiled()


reset()
