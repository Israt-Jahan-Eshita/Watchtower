"""Layer 1: read a rule's outcome (decision, reason, freeze, stop) without an LLM.

Rule Language §1.7, "The outcome is always said completely, once, with these words
(the form may vary, never the word)". The phrases come from shared/keywords.json.
Anything inside double quotes is an open text value (a memo word, a name), never
an outcome, so quoted parts are removed before matching.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Literal, TypedDict

from compiler.keywords import load_keywords


class Outcome(TypedDict):
    decision: Literal["APPROVE", "HOLD", "DECLINE"]
    reason: str
    freeze: bool
    stop: bool


_QUOTED_RE = re.compile(r'"[^"]*"|“[^”]*”')
_APOS = "['’]"

_DECISION_RE = re.compile(r"\b(approve|hold|decline)\s+it\b", re.IGNORECASE)
_FREEZE_RE = re.compile(r"\bfreez(?:e|es|ing)\s+(?:the\s+)?account\b", re.IGNORECASE)
_STOP_TRUE_RE = re.compile(
    rf"\b(?:don{_APOS}t|do\s+not)\s+check\s+any\s+further\s+rules?\b", re.IGNORECASE
)
_STOP_FALSE_RE = re.compile(r"\bkeep\s+checking\s+the\s+rest\b", re.IGNORECASE)


def _reason_patterns() -> list[tuple[re.Pattern[str], str]]:
    """Build one regex per reason phrase from keywords.json outcome_words.reason.

    "as an account takeover" -> matches "as an account takeover" / "as account takeover";
    "with no fraud reason" -> matches "with no fraud reason" / "no fraud reason".
    """
    patterns: list[tuple[re.Pattern[str], str]] = []
    for phrase, code in load_keywords().outcome_words["reason"].items():
        words = phrase.lower().split()
        if words[0] == "as":
            words = words[1:]
            if words and words[0] in ("a", "an"):
                words = words[1:]
            core = r"\s+".join(map(re.escape, words))
            pattern = rf"\bas\s+(?:an?\s+)?{core}\b"
        else:
            if words[0] == "with":
                words = words[1:]
            core = r"\s+".join(map(re.escape, words))
            pattern = rf"\b(?:with\s+)?{core}\b"
        patterns.append((re.compile(pattern, re.IGNORECASE), code))
    return patterns


_REASON_PATTERNS = _reason_patterns()


def strip_quoted(text: str) -> str:
    """Remove "double-quoted" open values so their words never count as outcome words."""
    return _QUOTED_RE.sub(" ", text)


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    return re.sub(r"\s+", " ", strip_quoted(text))


def parse_outcome(text: str) -> Outcome | None:
    """Return the rule's outcome, or None if decision, reason or stop is missing or ambiguous."""
    if type(text) is not str or not text.strip():
        return None
    plain = _normalize(text)

    decisions = {m.group(1).upper() for m in _DECISION_RE.finditer(plain)}
    if len(decisions) != 1:
        return None
    decision = decisions.pop()

    reasons = {code for pattern, code in _REASON_PATTERNS if pattern.search(plain)}
    if len(reasons) != 1:
        return None
    reason = reasons.pop()

    stop_true = bool(_STOP_TRUE_RE.search(plain))
    stop_false = bool(_STOP_FALSE_RE.search(plain))
    if stop_true == stop_false:  # neither said, or both said
        return None

    return Outcome(
        decision=decision,  # type: ignore[typeddict-item]
        reason=reason,
        freeze=bool(_FREEZE_RE.search(plain)),
        stop=stop_true,
    )
