"""Per-session state, strict seq ordering buffer, gap timers, and idempotency store.

Problem Statement §6, §8.4 and traps T8–T12, T33, T34, T37, T38, T41.
Each session owns its own asyncio.Lock so a slow session never blocks another.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from dataclasses import dataclass
from typing import Any, Optional

from app import policy
from app.history import EventHistory
from app.ledger import Ledger
from app.pipeline import process_event
from app.rules_loader import compile_ruleset_safe
from app.validation import parse_timestamp_epoch, validate_event_body

logger = logging.getLogger("watchtower.session")


def canonicalize_payload(payload: dict[str, Any]) -> str:
    """Serialize payload canonically for duplicate/mismatch comparison (A4)."""
    filtered = {k: v for k, v in payload.items() if k not in policy.DUP_IGNORE_FIELDS}
    return json.dumps(filtered, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass
class _ParkedEntry:
    seq: int
    event: dict[str, Any]
    canonical: str
    future: asyncio.Future[tuple[int, dict[str, Any]]]


class Session:
    """Isolated runtime state and ordering coordinator for one simulated night."""

    def __init__(self, session_id: str, config: dict[str, Any], initial_seq: int = 1) -> None:
        self.session_id = session_id
        self.config = config
        self.gap_timeout_s: float = max(0.0, int(config["gap_timeout_ms"]) / 1000.0)
        self.ledger = Ledger(
            accounts_cfg=config["accounts"],
            hold_capacity_per_hour=int(config["hold_capacity_per_hour"]),
        )
        self.history = EventHistory()
        self.compiled_ruleset: dict[str, Any] = {
            "version": "",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [],
        }

        self.lock = asyncio.Lock()
        self.next_seq: int = initial_seq
        self.ended: bool = False

        # seq -> (canonical_json, status_code, response_body)
        self.stored: dict[int, tuple[str, int, dict[str, Any]]] = {}
        self.given_up: set[int] = set()
        self.parked: dict[int, _ParkedEntry] = {}

        # Currently executing seq (never considered missing by gap timer, T33)
        self.processing_seq: Optional[int] = None
        self.processing_entry: Optional[_ParkedEntry] = None

        self._processor_running: bool = False
        self._processor_task: Optional[asyncio.Task[None]] = None
        self._gap_timer: Optional[asyncio.TimerHandle] = None
        self._gap_target_seq: Optional[int] = None

    def _cancel_gap_timer_locked(self) -> None:
        if self._gap_timer is not None:
            self._gap_timer.cancel()
            self._gap_timer = None
            self._gap_target_seq = None

    def _start_gap_timer_locked(self) -> None:
        """Start gap timer for self.next_seq if not already running (A3)."""
        if self._gap_timer is not None and self._gap_target_seq == self.next_seq:
            return
        self._cancel_gap_timer_locked()
        target_seq = self.next_seq
        self._gap_target_seq = target_seq
        loop = asyncio.get_running_loop()
        self._gap_timer = loop.call_later(
            self.gap_timeout_s,
            lambda: asyncio.create_task(self._on_gap_timeout(target_seq)),
        )

    def _ensure_processor_started_locked(self) -> None:
        if not self._processor_running:
            self._processor_running = True
            self._processor_task = asyncio.create_task(self._run_processor())

    async def _on_gap_timeout(self, expected_next_seq: int) -> None:
        async with self.lock:
            # T33: never give up a seq that has arrived or is currently being processed.
            if self.processing_seq is not None:
                return
            if self.next_seq != expected_next_seq:
                return
            if self.next_seq in self.parked or not self.parked:
                self._gap_timer = None
                self._gap_target_seq = None
                return

            min_parked = min(self.parked.keys())
            for missing in range(self.next_seq, min_parked):
                self.given_up.add(missing)
            self.next_seq = min_parked
            self._gap_timer = None
            self._gap_target_seq = None
            self._ensure_processor_started_locked()

    async def _run_processor(self) -> None:
        while True:
            async with self.lock:
                if self.ended:
                    self._fail_remaining_parked_locked()
                    self._processor_running = False
                    return

                if self.next_seq not in self.parked:
                    self._processor_running = False
                    # If events remain parked behind a new gap, start a fresh timer (A3).
                    if self.parked:
                        self._start_gap_timer_locked()
                    return

                entry = self.parked.pop(self.next_seq)
                self.processing_seq = entry.seq
                self.processing_entry = entry
                self._cancel_gap_timer_locked()

            # Compile rules outside the lock so duplicates/new arrivals don't stall on lock.
            compiled_ruleset_update: Optional[dict[str, Any]] = None
            etype = entry.event["type"]
            if etype in ("SESSION_START", "RULES_UPDATE"):
                raw_rules = (
                    entry.event["config"]["rules"]
                    if etype == "SESSION_START"
                    else entry.event["rules"]
                )
                compile_res = await compile_ruleset_safe(
                    raw_rules, budget_s=policy.COMPILE_BUDGET_S
                )
                if compile_res.get("warnings"):
                    logger.warning(
                        "Session %s seq %d compile warnings: %s",
                        self.session_id,
                        entry.seq,
                        compile_res["warnings"],
                    )
                compiled_ruleset_update = compile_res["compiled"]

            # Re-acquire lock to run deterministic pipeline and commit atomically.
            async with self.lock:
                if compiled_ruleset_update is not None:
                    self.compiled_ruleset = compiled_ruleset_update

                ts_epoch = parse_timestamp_epoch(entry.event["ts"])
                body = process_event(
                    event=entry.event,
                    ts_epoch=ts_epoch,
                    ledger=self.ledger,
                    history=self.history,
                    compiled_ruleset=self.compiled_ruleset,
                )
                status = 200
                self.stored[entry.seq] = (entry.canonical, status, body)
                self.next_seq = entry.seq + 1

                if etype == "SESSION_END":
                    self.ended = True
                    self._cancel_gap_timer_locked()
                    self._fail_remaining_parked_locked()

                self.processing_seq = None
                self.processing_entry = None

                if not entry.future.done():
                    entry.future.set_result((status, copy.deepcopy(body)))

    def _fail_remaining_parked_locked(self) -> None:
        """Resolve any events parked after SESSION_END with STALE_SEQ (A5)."""
        if policy.AFTER_END != "stale":
            return
        for seq in sorted(self.parked.keys()):
            entry = self.parked.pop(seq)
            self.given_up.add(seq)
            if not entry.future.done():
                entry.future.set_result((409, {"error": "STALE_SEQ"}))

    async def handle_event(
        self,
        event: dict[str, Any],
        canonical: str,
    ) -> tuple[int, dict[str, Any]]:
        """Process, park, deduplicate, or reject one validated event."""
        seq: int = event["seq"]
        wait_future: Optional[asyncio.Future[tuple[int, dict[str, Any]]]] = None

        async with self.lock:
            # 1. Already processed -> idempotency check (T9, T37, T38).
            if seq in self.stored:
                stored_canonical, status, body = self.stored[seq]
                if canonical == stored_canonical:
                    return status, copy.deepcopy(body)
                return 409, {"error": "PAYLOAD_MISMATCH"}

            # 2. Currently in-flight (e.g. compiling RULES_UPDATE/SESSION_START).
            if self.processing_seq == seq and self.processing_entry is not None:
                if canonical == self.processing_entry.canonical:
                    wait_future = self.processing_entry.future
                else:
                    return 409, {"error": "PAYLOAD_MISMATCH"}

            # 3. Already parked behind a gap.
            elif seq in self.parked:
                existing = self.parked[seq]
                if canonical == existing.canonical:
                    wait_future = existing.future
                else:
                    return 409, {"error": "PAYLOAD_MISMATCH"}

            # 4. Given up, skipped, or after SESSION_END (T8, A5).
            elif (
                seq in self.given_up
                or seq < self.next_seq
                or (self.ended and policy.AFTER_END == "stale")
            ):
                return 409, {"error": "STALE_SEQ"}

            # 5. New event with seq >= next_seq -> park and schedule processing/timer.
            else:
                loop = asyncio.get_running_loop()
                entry = _ParkedEntry(
                    seq=seq,
                    event=event,
                    canonical=canonical,
                    future=loop.create_future(),
                )
                self.parked[seq] = entry
                wait_future = entry.future

                if seq == self.next_seq:
                    self._cancel_gap_timer_locked()
                    self._ensure_processor_started_locked()
                elif not self._processor_running and self.processing_seq is None:
                    self._start_gap_timer_locked()

        assert wait_future is not None
        status, body = await asyncio.wait_for(
            asyncio.shield(wait_future),
            timeout=policy.REQUEST_DEADLINE_S,
        )
        return status, copy.deepcopy(body)


class SessionManager:
    """Registry of all active/completed simulated nights (strictly isolated)."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._sessions: dict[str, Session] = {}

    async def dispatch(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Validate session-level requirements and dispatch to the owning Session."""
        session_id: str = payload["session_id"]
        etype: str = payload["type"]
        canonical = canonicalize_payload(payload)

        if etype == "SESSION_START":
            # Validate SESSION_START body BEFORE touching session map (T5).
            err = validate_event_body(payload, known_accounts=None)
            if err is not None:
                return 400, {"error": err}

            async with self._lock:
                session = self._sessions.get(session_id)
                if session is None:
                    session = Session(
                        session_id=session_id,
                        config=payload["config"],
                        initial_seq=payload["seq"],
                    )
                    self._sessions[session_id] = session
            return await session.handle_event(payload, canonical)

        async with self._lock:
            session = self._sessions.get(session_id)

        if session is None:
            return 400, {"error": "UNKNOWN_SESSION"}

        err = validate_event_body(payload, known_accounts=session.ledger.known_accounts)
        if err is not None:
            return 400, {"error": err}

        return await session.handle_event(payload, canonical)
