"""Per-session event history indexed by feature keys for fast lookup.

Rule Language §1.6: history holds every valid, non-duplicate event already
processed in this night, in seq order, whatever decision it got.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Optional

from app.facts import get_event_field

INDEXED_KEY_PATHS: tuple[str, ...] = (
    "account_id",
    "customer.id",
    "card_id",
    "device_id",
    "counterparty.account_id",
)


@dataclass(frozen=True)
class HistoricalEvent:
    seq: int
    ts_epoch: int
    event: dict[str, Any]


class EventHistory:
    """Append-only processed event store for a single session."""

    def __init__(self) -> None:
        self.events: list[HistoricalEvent] = []
        self.by_seq: dict[int, HistoricalEvent] = {}
        # key_path -> {(type(val), val): [HistoricalEvent, ...]}
        self._by_key: dict[str, dict[tuple[type, Any], list[HistoricalEvent]]] = {
            path: defaultdict(list) for path in INDEXED_KEY_PATHS
        }
        # (customer_id, beneficiary_account_id) -> latest BENEFICIARY_ADD ts_epoch
        self._latest_beneficiary_add: dict[tuple[str, str], int] = {}

    def append(self, seq: int, ts_epoch: int, event: dict[str, Any]) -> None:
        entry = HistoricalEvent(seq=seq, ts_epoch=ts_epoch, event=event)
        self.events.append(entry)
        self.by_seq[seq] = entry

        for path in INDEXED_KEY_PATHS:
            val = get_event_field(event, path)
            if val is not None:
                self._by_key[path][(type(val), val)].append(entry)

        if event.get("type") == "BENEFICIARY_ADD":
            cust_id = get_event_field(event, "customer.id")
            ben_acc = get_event_field(event, "beneficiary.account_id")
            if type(cust_id) is str and type(ben_acc) is str:
                self._latest_beneficiary_add[(cust_id, ben_acc)] = ts_epoch

    def get_by_seq(self, seq: int) -> Optional[HistoricalEvent]:
        return self.by_seq.get(seq)

    def get_by_key(self, key_path: str, key_value: Any) -> list[HistoricalEvent]:
        index = self._by_key.get(key_path)
        if index is None:
            return []
        return index.get((type(key_value), key_value), [])

    def latest_beneficiary_add_ts(
        self,
        customer_id: str,
        payee_account_id: str,
    ) -> Optional[int]:
        return self._latest_beneficiary_add.get((customer_id, payee_account_id))
