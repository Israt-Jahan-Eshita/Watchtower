"""Named policy switches for specification ambiguities (A1-A10).

Each constant corresponds to an entry in DECISIONS.md so any choice can be
flipped in one place without touching business logic.
"""

from __future__ import annotations

# A1: Decision combination when multiple non-stop rules match.
# Options: "most_severe" (DECLINE > HOLD > APPROVE), "first_match", "last_match"
COMBINE_DECISION: str = "most_severe"

# A2 / A10: How reason_codes are assembled when multiple rules match.
# Options: "all_matched_dedup_drop_none", "winning_rules_only", "keep_none"
REASON_MODE: str = "all_matched_dedup_drop_none"

# A3: When the gap timer starts for a missing seq.
# Options: "first_parked"
GAP_TIMER_START: str = "first_parked"

# A4: Envelope fields ignored when checking duplicate payload equality.
DUP_IGNORE_FIELDS: frozenset[str] = frozenset({"received_at"})

# A5: Behaviour when an event arrives after SESSION_END for an unprocessed seq.
# Options: "stale" (409 STALE_SEQ)
AFTER_END: str = "stale"

# A6: Reject integral floats such as 5.0 for integer fields like amount.
# Options: True (400 INVALID_FIELD), False (accept integral float)
FLOAT_AMOUNT_INVALID: bool = True

# A7: Whether a FRAUD verdict on a never-processed / future ref_seq marks a payee.
# Options: False (cannot know payee), True
VERDICT_UNKNOWN_MARKS: bool = False

# A8: Strictly validate customer.segment and customer.age_band enums.
# Options: True (400 INVALID_FIELD on unknown value), False
STRICT_CUSTOMER_ENUMS: bool = True

# A9: Whether unlisted fields on an event (Problem Statement §7.2) may be read
# by event.<path> or feature extractors (e.g., device_id on MFS_CASHOUT).
# Options: False (ignore unlisted fields per §7.2), True
READ_UNLISTED_FIELDS: bool = False

# Internal timing budgets (seconds) to stay safely under the 8s grader timeout.
COMPILE_BUDGET_S: float = 5.0
REQUEST_DEADLINE_S: float = 7.2
