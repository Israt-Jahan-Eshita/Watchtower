"""Integer-only bank ledger: balances, holds, hourly capacity, freezes, verdicts.

Problem Statement §10.1–§10.5. All operations are synchronous and atomic within
the session lock (no await between reading and writing a balance).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional


@dataclass
class AccountState:
    account_id: str
    customer_id: str
    balance: int  # Available balance in whole Taka
    frozen: bool = False


@dataclass
class OpenHold:
    seq: int
    account_id: str
    amount: int
    is_internal: bool
    receiver_account_id: Optional[str]


class Ledger:
    """In-memory ledger for a single simulated night."""

    def __init__(
        self,
        accounts_cfg: list[dict[str, Any]],
        hold_capacity_per_hour: int,
    ) -> None:
        self.accounts: dict[str, AccountState] = {
            acc["account_id"]: AccountState(
                account_id=acc["account_id"],
                customer_id=acc["customer_id"],
                balance=int(acc["balance"]),
                frozen=False,
            )
            for acc in accounts_cfg
        }
        self.known_accounts: frozenset[str] = frozenset(self.accounts.keys())
        self.hold_capacity_per_hour: int = int(hold_capacity_per_hour)
        self.open_holds: dict[int, OpenHold] = {}
        # (Dhaka YYYY-MM-DD, hour 0..23) -> count of final HOLDs used
        self.hold_counts: dict[tuple[str, int], int] = {}
        self.confirmed_fraud_payees: set[str] = set()

    def available(self, account_id: str) -> int:
        return self.accounts[account_id].balance

    def is_frozen(self, account_id: str) -> bool:
        return self.accounts[account_id].frozen

    def has_hold_capacity(self, date_str: str, hour: int) -> bool:
        # Problem Statement §10.3: capacity per Dhaka clock hour; never comes back.
        return self.hold_counts.get((date_str, hour), 0) < self.hold_capacity_per_hour

    def credit(self, account_id: str, amount: int) -> int:
        # Problem Statement §10.1: money in is always credited, even if frozen.
        acc = self.accounts[account_id]
        acc.balance += amount
        return acc.balance

    def debit(self, account_id: str, amount: int) -> int:
        acc = self.accounts[account_id]
        acc.balance -= amount
        return acc.balance

    def reserve_hold(
        self,
        seq: int,
        account_id: str,
        amount: int,
        date_str: str,
        hour: int,
        is_internal: bool = False,
        receiver_account_id: Optional[str] = None,
    ) -> int:
        # Problem Statement §10.1 & §10.3: HOLD reserves amount and consumes 1 slot.
        acc = self.accounts[account_id]
        acc.balance -= amount
        bucket = (date_str, hour)
        self.hold_counts[bucket] = self.hold_counts.get(bucket, 0) + 1
        self.open_holds[seq] = OpenHold(
            seq=seq,
            account_id=account_id,
            amount=amount,
            is_internal=is_internal,
            receiver_account_id=receiver_account_id,
        )
        return acc.balance

    def freeze(self, account_id: str) -> None:
        # Problem Statement §10.5: freeze lasts for the rest of the night.
        self.accounts[account_id].frozen = True

    def apply_verdict(
        self,
        ref_seq: int,
        verdict: str,
        ref_event: Optional[dict[str, Any]],
    ) -> None:
        """Apply an ANALYST_VERDICT (Problem Statement §10.4)."""
        hold = self.open_holds.pop(ref_seq, None)
        if hold is not None:
            if verdict == "FRAUD":
                # Release reserved funds back to sender.
                self.credit(hold.account_id, hold.amount)
            elif verdict == "LEGIT":
                # Capture reservation; credit receiver if INTERNAL (even if frozen, T36).
                if hold.is_internal and hold.receiver_account_id is not None:
                    self.credit(hold.receiver_account_id, hold.amount)

        # Problem Statement §10.4: FRAUD verdict on a TRANSFER marks payee as confirmed fraud
        # regardless of the original decision on that transfer.
        if (
            verdict == "FRAUD"
            and ref_event is not None
            and ref_event.get("type") == "TRANSFER"
        ):
            cp = ref_event.get("counterparty")
            if isinstance(cp, dict) and type(cp.get("account_id")) is str:
                self.confirmed_fraud_payees.add(cp["account_id"])

    def is_confirmed_fraud(self, payee_account_id: str) -> bool:
        return payee_account_id in self.confirmed_fraud_payees
