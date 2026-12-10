"""Legal fact names and their types, loaded from shared/keywords.json (never retyped).

Rule Language §1.5 (facts) and §2 (keyword table). Used by the validator (Layer 3)
and by the LLM prompt builder (WS2B).
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

FactType = Literal["integer", "boolean", "string", "date", "any"]

KEYWORDS_PATH = Path(__file__).resolve().parent.parent / "shared" / "keywords.json"

# Envelope fields exist on every event (Problem Statement §7.2) but are not rows of the
# keyword table; a rule may still read them as event.<path>.
_ENVELOPE_FIELDS: dict[str, FactType] = {
    "event.session_id": "string",
    "event.seq": "integer",
    "event.ts": "string",
    "event.received_at": "string",
}

# Types of the event fields (Problem Statement §7.4-§7.6). Everything else listed is a string.
_EVENT_FIELD_TYPES: dict[str, FactType] = {
    "event.amount": "integer",
    "event.customer.account_age_days": "integer",
    "event.customer.last_active_days": "integer",
    "event.customer.avg_monthly_out": "integer",
    "event.ref_seq": "integer",
    "event.success": "boolean",
    "event.counterparty.first_seen": "date",
}

# Output type of a feature by its aggregation (Rule Language §2, Features).
_AGG_TYPES: dict[str, FactType] = {
    "count": "integer",
    "distinct": "integer",
    "sum": "integer",
    "max": "integer",
    "minutes_since": "integer",
    "latest_value": "string",
}

_PATH_SEGMENT = r"[A-Za-z_][A-Za-z0-9_]*"
_EVENT_PATH_RE = re.compile(rf"^event(?:\.{_PATH_SEGMENT})+$")
_UNKNOWN_RE = re.compile(r"^unknown\.\S+$")  # any slug: the engine treats it as missing anyway


class KeywordIndex:
    """Index over the keyword table: which fact names exist and what type each holds."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.raw = data
        self.features: dict[str, dict[str, Any]] = {f["name"]: f for f in data["features"]}
        self.builtins: dict[str, dict[str, Any]] = dict(data["builtins"])
        self.event_fields: set[str] = set(data["event_fields"])
        self.event_types: list[str] = list(data["event_types"])
        self.outcome_words: dict[str, Any] = dict(data["outcome_words"])

    # --- names -------------------------------------------------------------
    def is_unknown(self, name: str) -> bool:
        return bool(_UNKNOWN_RE.match(name))

    def is_listed_event_field(self, name: str) -> bool:
        return name in self.event_fields or name in _ENVELOPE_FIELDS

    def is_legal(self, name: str) -> bool:
        """True for a built-in, a table feature, any well-formed event.<path>, or unknown.<slug>."""
        if type(name) is not str:
            return False
        if name in self.builtins or name in self.features:
            return True
        if _EVENT_PATH_RE.match(name):
            return True
        return self.is_unknown(name)

    def all_names(self) -> list[str]:
        """Every built-in, feature and listed event field, in table order."""
        return list(self.builtins) + list(self.features) + list(self.event_fields)

    # --- types -------------------------------------------------------------
    def fact_type(self, name: str) -> FactType | None:
        """The JSON type the fact holds, 'any' if not knowable, None if the name is illegal."""
        if name in self.builtins:
            return self.builtins[name].get("type", "any")  # type: ignore[return-value]
        if name in self.features:
            return _AGG_TYPES.get(self.features[name].get("agg", ""), "any")
        if name in _ENVELOPE_FIELDS:
            return _ENVELOPE_FIELDS[name]
        if name in self.event_fields:
            return _EVENT_FIELD_TYPES.get(name, "string")
        if self.is_legal(name):
            return "any"
        return None


@lru_cache(maxsize=1)
def load_keywords() -> KeywordIndex:
    """Load shared/keywords.json once per process."""
    with KEYWORDS_PATH.open(encoding="utf-8") as fh:
        return KeywordIndex(json.load(fh))
