"""Compile rule texts from the command line and print the contract JSON.

    python scripts/compile_cli.py "If the amount is 50000 Taka or more, decline it as mule activity, and keep checking the rest."
    python scripts/compile_cli.py "text one" "text two"          # rules R-1, R-2
    python scripts/compile_cli.py --file ruleset.json             # a ruleset, or an event carrying one
    python scripts/compile_cli.py --no-cache "..."                # skip Layer 0 (precompiled Night 0 too)

Uses the full pipeline (compiler.compile_ruleset) with the models from .env.
Prints the result on stdout and the time taken on stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.env_loader import load_env

DEFAULT_BUDGET_S = 5.0  # the engine contract: what the engine passes


def ruleset_from_texts(texts: list[str]) -> dict[str, Any]:
    return {
        "version": "CLI",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {"id": f"R-{i}", "priority": i * 10, "enabled": True, "text": text}
            for i, text in enumerate(texts, start=1)
        ],
    }


def ruleset_from_file(path: Path) -> dict[str, Any]:
    """Accept a bare ruleset, a RULES_UPDATE event ("rules") or a SESSION_START ("config.rules")."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        if isinstance(data.get("config"), dict) and isinstance(data["config"].get("rules"), dict):
            return data["config"]["rules"]
        if isinstance(data.get("rules"), dict):
            return data["rules"]
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compile rule texts with the Watchtower compiler.")
    parser.add_argument("texts", nargs="*", help="rule texts (each becomes one enabled rule)")
    parser.add_argument("--file", type=Path, help="JSON file: a ruleset or an event carrying one")
    parser.add_argument("--budget", type=float, default=DEFAULT_BUDGET_S, help=f"seconds (default {DEFAULT_BUDGET_S})")
    parser.add_argument("--no-cache", action="store_true", help="empty the cache first")
    args = parser.parse_args(argv)

    if bool(args.texts) == bool(args.file):
        parser.error("give either rule texts or --file (exactly one of them)")

    load_env()
    import compiler
    from compiler import cache

    if args.no_cache:
        cache.clear()
    ruleset = ruleset_from_file(args.file) if args.file else ruleset_from_texts(args.texts)

    t0 = time.monotonic()
    out = asyncio.run(compiler.compile_ruleset(ruleset, args.budget))
    print(json.dumps(out, indent=2, ensure_ascii=False))
    print(f"compiled in {time.monotonic() - t0:.2f}s, ok={out['ok']}", file=sys.stderr)
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
