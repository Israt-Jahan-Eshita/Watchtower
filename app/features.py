"""Data-driven feature registry and generic evaluators loaded from shared/keywords.json.

Rule Language §1.6 and §2. One function per aggregation type:
count, sum, max, distinct, latest_value, minutes_since.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from app.facts import get_event_field
from app.history import EventHistory, HistoricalEvent


@dataclass(frozen=True)
class FeatureFilter:
    field: str
    op: str
    value: Any = None


@dataclass(frozen=True)
class FeatureSpec:
    name: str
    agg: str
    types: frozenset[str]
    key: str
    window_min: Optional[int]
    include_current: bool
    value_field: Optional[str]
    filter: Optional[FeatureFilter]
    empty: Any


class FeatureRegistry:
    """Immutable feature definitions loaded once from shared/keywords.json."""

    def __init__(self, keywords_path: Path) -> None:
        raw = json.loads(keywords_path.read_text(encoding="utf-8"))
        self.builtins: frozenset[str] = frozenset(raw.get("builtins", {}).keys())
        self.event_fields: frozenset[str] = frozenset(raw.get("event_fields", []))
        self.features: dict[str, FeatureSpec] = {}
        for item in raw.get("features", []):
            raw_filter = item.get("filter")
            filt = (
                FeatureFilter(
                    field=raw_filter["field"],
                    op=raw_filter["op"],
                    value=raw_filter.get("value"),
                )
                if raw_filter is not None
                else None
            )
            spec = FeatureSpec(
                name=item["name"],
                agg=item["agg"],
                types=frozenset(item["types"]),
                key=item["key"],
                window_min=item["window_min"],
                include_current=bool(item["include_current"]),
                value_field=item["value_field"],
                filter=filt,
                empty=item["empty"],
            )
            self.features[spec.name] = spec

    def is_feature(self, name: str) -> bool:
        return name in self.features

    def is_builtin(self, name: str) -> bool:
        return name in self.builtins


_DEFAULT_KEYWORDS_PATH = Path(__file__).resolve().parent.parent / "shared" / "keywords.json"
REGISTRY = FeatureRegistry(_DEFAULT_KEYWORDS_PATH)


def _matches_filter(event: dict[str, Any], filt: Optional[FeatureFilter]) -> bool:
    if filt is None:
        return True
    val = get_event_field(event, filt.field)
    if filt.op == "is_missing":
        return val is None
    if val is None:
        return False
    target = filt.value
    if filt.op == "eq":
        return type(val) is type(target) and val == target
    if filt.op == "neq":
        return type(val) is type(target) and val != target
    if filt.op in ("gt", "gte", "lt", "lte"):
        if type(val) is not int or type(target) is not int:
            return False
        if filt.op == "gt":
            return val > target
        if filt.op == "gte":
            return val >= target
        if filt.op == "lt":
            return val < target
        return val <= target
    return False


def _matching_window_events(
    spec: FeatureSpec,
    event: dict[str, Any],
    ts_epoch: int,
    history: EventHistory,
    key_val: Any,
) -> list[dict[str, Any]]:
    candidates = history.get_by_key(spec.key, key_val)
    window_start = ts_epoch - spec.window_min * 60 if spec.window_min is not None else None

    matched: list[dict[str, Any]] = []
    for item in candidates:
        if window_start is not None and not (window_start <= item.ts_epoch <= ts_epoch):
            continue
        ev = item.event
        if ev.get("type") not in spec.types:
            continue
        if not _matches_filter(ev, spec.filter):
            continue
        matched.append(ev)

    if spec.include_current:
        if event.get("type") in spec.types and _matches_filter(event, spec.filter):
            matched.append(event)

    return matched


def _agg_count(matched: list[dict[str, Any]], spec: FeatureSpec) -> int:
    _ = spec
    return len(matched)


def _agg_sum(matched: list[dict[str, Any]], spec: FeatureSpec) -> int:
    assert spec.value_field is not None
    total = 0
    for ev in matched:
        val = get_event_field(ev, spec.value_field)
        # Skip events lacking value_field (e.g. LOGIN inside f.cust_amt_60m, T27).
        if type(val) is int:
            total += val
    return total


def _agg_max(matched: list[dict[str, Any]], spec: FeatureSpec) -> Optional[int]:
    assert spec.value_field is not None
    best: Optional[int] = None
    for ev in matched:
        val = get_event_field(ev, spec.value_field)
        if type(val) is int:
            if best is None or val > best:
                best = val
    return best


def _agg_distinct(matched: list[dict[str, Any]], spec: FeatureSpec) -> int:
    assert spec.value_field is not None
    # T26: distinct (type, value) pairs so 1, "1", True are 3 distinct values.
    seen: set[tuple[type, Any]] = set()
    for ev in matched:
        val = get_event_field(ev, spec.value_field)
        if val is not None:
            seen.add((type(val), val))
    return len(seen)


def _latest_earlier_match(
    spec: FeatureSpec,
    history: EventHistory,
    key_val: Any,
) -> Optional[HistoricalEvent]:
    candidates = history.get_by_key(spec.key, key_val)
    # History is strictly ordered by seq (and ts), so walk backwards.
    for item in reversed(candidates):
        ev = item.event
        if ev.get("type") not in spec.types:
            continue
        if not _matches_filter(ev, spec.filter):
            continue
        return item
    return None


def _agg_latest_value(
    spec: FeatureSpec,
    history: EventHistory,
    key_val: Any,
) -> Any:
    assert spec.value_field is not None
    latest = _latest_earlier_match(spec, history, key_val)
    if latest is None:
        return None
    # T27: use ONLY the latest matching event, even if it lacks value_field.
    return get_event_field(latest.event, spec.value_field)


def _agg_minutes_since(
    spec: FeatureSpec,
    ts_epoch: int,
    history: EventHistory,
    key_val: Any,
) -> Optional[int]:
    latest = _latest_earlier_match(spec, history, key_val)
    if latest is None:
        return None
    return (ts_epoch - latest.ts_epoch) // 60


def compute_feature(
    name: str,
    event: dict[str, Any],
    ts_epoch: int,
    history: EventHistory,
    registry: FeatureRegistry = REGISTRY,
) -> Any:
    """Compute a single f.<name> feature for the current event."""
    spec = registry.features.get(name)
    if spec is None:
        return None

    # T25: if current event has no value at the feature's key, feature is missing (None).
    key_val = get_event_field(event, spec.key)
    if key_val is None:
        return None

    if spec.agg == "latest_value":
        return _agg_latest_value(spec, history, key_val)
    if spec.agg == "minutes_since":
        return _agg_minutes_since(spec, ts_epoch, history, key_val)

    matched = _matching_window_events(spec, event, ts_epoch, history, key_val)
    if spec.agg == "count":
        return _agg_count(matched, spec)
    if spec.agg == "sum":
        return _agg_sum(matched, spec)
    if spec.agg == "max":
        return _agg_max(matched, spec)
    if spec.agg == "distinct":
        return _agg_distinct(matched, spec)
    return None
