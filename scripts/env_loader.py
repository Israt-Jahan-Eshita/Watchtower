"""Tiny .env reader for the compiler dev tools (split plan §2: no python-dotenv).

Reads KEY=VALUE lines from the repo's .env. Blank lines and # comments are
skipped, surrounding quotes are removed, and variables already set in the
shell are never overwritten. Values are never printed or logged.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def ensure_repo_on_path() -> None:
    """Let `python scripts/<tool>.py` import the compiler package."""
    root = str(REPO_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)


def load_env(path: Path = REPO_ROOT / ".env") -> int:
    """Set variables from .env that are not set yet; returns how many were set."""
    if not path.is_file():
        return 0
    loaded = 0
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value
            loaded += 1
    return loaded
