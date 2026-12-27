# -*- coding: utf-8 -*-
"""
bet_lifecycle_ledger.py — Immutable Event-ID Financial & Bet Lifecycle Ledger (P0)

Tracks every bet through its canonical lifecycle:
  PROPOSED -> AUTHORIZED -> RESERVED -> SUBMITTED -> ACCEPTED / REJECTED / UNKNOWN
           -> SETTLED -> RECONCILED

Guarantees:
  - Decimal arithmetic throughout (zero float drift).
  - Single-settlement idempotency per event_id.
  - Refused/rejected bets never settle or create phantom P&L.
  - Exact equity conservation:
      ending_equity == starting_equity + realized_pnl + net_transfers
  - Restart recovery from persisted JSON snapshot.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple


class LifecycleStatus(str, Enum):
    PROPOSED = "PROPOSED"
    AUTHORIZED = "AUTHORIZED"
    RESERVED = "RESERVED"
    SUBMITTED = "SUBMITTED"
    ACCEPTED = "ACCEPTED"
    SIMULATED_SUBMITTED = "SIMULATED_SUBMITTED"
    SIMULATED_PLACED = "SIMULATED_PLACED"
    SIMULATED_SETTLED = "SIMULATED_SETTLED"
    SIMULATED_REJECTED = "SIMULATED_REJECTED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    SETTLED = "SETTLED"
    RECONCILED = "RECONCILED"


_ALLOWED_TRANSITIONS: Dict[LifecycleStatus, set[LifecycleStatus]] = {
    LifecycleStatus.PROPOSED: {LifecycleStatus.AUTHORIZED, LifecycleStatus.REJECTED, LifecycleStatus.SIMULATED_REJECTED},
    LifecycleStatus.AUTHORIZED: {
        LifecycleStatus.RESERVED,
        LifecycleStatus.REJECTED,
        LifecycleStatus.SIMULATED_SUBMITTED,
        LifecycleStatus.SIMULATED_PLACED,
        LifecycleStatus.SIMULATED_REJECTED,
    },
    LifecycleStatus.RESERVED: {
        LifecycleStatus.SUBMITTED,
        LifecycleStatus.REJECTED,
        LifecycleStatus.SIMULATED_SUBMITTED,
        LifecycleStatus.SIMULATED_PLACED,
        LifecycleStatus.SIMULATED_REJECTED,
    },
    LifecycleStatus.SUBMITTED: {LifecycleStatus.ACCEPTED, LifecycleStatus.REJECTED, LifecycleStatus.UNKNOWN},
    LifecycleStatus.UNKNOWN: {LifecycleStatus.ACCEPTED, LifecycleStatus.REJECTED},
    LifecycleStatus.ACCEPTED: {LifecycleStatus.SETTLED},
    LifecycleStatus.SIMULATED_SUBMITTED: {LifecycleStatus.SIMULATED_PLACED, LifecycleStatus.SIMULATED_REJECTED},
    LifecycleStatus.SIMULATED_PLACED: {LifecycleStatus.SIMULATED_SETTLED, LifecycleStatus.RECONCILED},
    LifecycleStatus.SIMULATED_SETTLED: {LifecycleStatus.RECONCILED},
    LifecycleStatus.SIMULATED_REJECTED: {LifecycleStatus.RECONCILED},
    LifecycleStatus.REJECTED: {LifecycleStatus.RECONCILED},
    LifecycleStatus.SETTLED: {LifecycleStatus.RECONCILED},
    LifecycleStatus.RECONCILED: set(),
}


@dataclass
class BetLifecycleEntry:
    event_id: str
    round_id: int
    panel_id: str
    strategy_id: str
    proposed_base: str
    proposed_injection: str
    approved_combined_int: int
    actual_submitted_int: int = 0
    actual_injection_int: int = 0
    remaining_injector_reserve: str = "0"
    target_multiplier: str = "2.00"
    placement_status: LifecycleStatus = LifecycleStatus.PROPOSED
    settlement_status: str = "UNSETTLED"
    realized_pnl: str = "0.00"
    model_version: str = "v1"
    reason: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    audit_trail: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["placement_status"] = self.placement_status.value
        return d


class BetLifecycleLedger:
    """Thread-safe immutable lifecycle ledger with exact Decimal conservation."""

    def __init__(
        self,
        starting_equity: Decimal | float | str = Decimal("0"),
        *,
        state_path: Optional[str] = None,
    ):
        self._lock = threading.RLock()
        self.state_path = state_path
        self.starting_equity = Decimal(str(starting_equity))
        self.net_transfers = Decimal("0")
        self.realized_pnl = Decimal("0")
        self.virtual_realized_pnl = Decimal("0")
        self._entries: Dict[str, BetLifecycleEntry] = {}
        self._settled_ids: set[str] = set()
        self._virtual_settled_ids: set[str] = set()
        if self.state_path and os.path.exists(self.state_path):
            self._load()

    def _append_event(self, entry: BetLifecycleEntry, status: LifecycleStatus, note: str = "", *, force: bool = False) -> None:
        if not force and entry.audit_trail:
            cur = entry.placement_status
            if status not in _ALLOWED_TRANSITIONS.get(cur, set()):
                raise ValueError(f"Illegal lifecycle transition for {entry.event_id}: {cur.value} -> {status.value}")
        entry.placement_status = status
        entry.updated_at = time.time()
        entry.audit_trail.append({
            "ts": entry.updated_at,
            "status": status.value,
            "note": str(note or ""),
        })

    def propose(
        self,
        *,
        round_id: int,
        panel_id: str,
        strategy_id: str,
        proposed_base: object,
        proposed_injection: object = 0,
        target_multiplier: object = "2.00",
        model_version: str = "v1",
        event_id: Optional[str] = None,
    ) -> BetLifecycleEntry:
        with self._lock:
            eid = event_id or f"bl_{int(round_id)}_{panel_id}_{uuid.uuid4().hex[:10]}"
            if eid in self._entries:
                return self._entries[eid]
            entry = BetLifecycleEntry(
                event_id=eid,
                round_id=int(round_id),
                panel_id=str(panel_id),
                strategy_id=str(strategy_id),
                proposed_base=str(Decimal(str(proposed_base))),
                proposed_injection=str(Decimal(str(proposed_injection))),
                approved_combined_int=0,
                target_multiplier=str(Decimal(str(target_multiplier))),
                model_version=str(model_version),
            )
            self._append_event(entry, LifecycleStatus.PROPOSED, "created", force=True)
            self._entries[eid] = entry
            self._save()
            return entry

    def authorize(
        self,
        event_id: str,
        *,
        approved_combined_int: int,
        actual_injection_int: int = 0,
        remaining_injector_reserve: object = "0",
        reason: str = "APPROVED",
    ) -> BetLifecycleEntry:
        with self._lock:
            entry = self._entries[event_id]
            if approved_combined_int <= 0:
                entry.approved_combined_int = 0
                entry.actual_injection_int = 0
                entry.remaining_injector_reserve = str(Decimal(str(remaining_injector_reserve)))
                entry.reason = reason
                entry.settlement_status = "NOT_APPLICABLE"
                self._append_event(entry, LifecycleStatus.REJECTED, reason)
            else:
                entry.approved_combined_int = int(approved_combined_int)
                entry.actual_injection_int = int(actual_injection_int)
                entry.remaining_injector_reserve = str(Decimal(str(remaining_injector_reserve)))
                entry.reason = reason
                self._append_event(entry, LifecycleStatus.AUTHORIZED, reason)
            self._save()
            return entry

    def reserve(self, event_id: str, note: str = "capital_reserved") -> BetLifecycleEntry:
        with self._lock:
            entry = self._entries[event_id]
            if entry.placement_status == LifecycleStatus.REJECTED:
                return entry
            self._append_event(entry, LifecycleStatus.RESERVED, note)
            self._save()
            return entry

    def mark_submitted(self, event_id: str, actual_submitted_int: int, note: str = "") -> BetLifecycleEntry:
        with self._lock:
            entry = self._entries[event_id]
            if entry.placement_status == LifecycleStatus.REJECTED:
                raise RuntimeError(f"Cannot submit rejected bet {event_id}")
            entry.actual_submitted_int = int(actual_submitted_int)
            self._append_event(entry, LifecycleStatus.SUBMITTED, note)
            self._save()
            return entry

    def mark_simulated_submitted(self, event_id: str, simulated_stake_int: int, note: str = "dry_run_submitted") -> BetLifecycleEntry:
        """Record simulated submission step inside isolated virtual-money lifecycle."""
        with self._lock:
            entry = self._entries[event_id]
            entry.actual_submitted_int = int(simulated_stake_int)
            entry.settlement_status = "SIMULATED_PENDING"
            self._append_event(entry, LifecycleStatus.SIMULATED_SUBMITTED, note)
            self._save()
            return entry

    def mark_simulated(self, event_id: str, simulated_stake_int: int, note: str = "dry_run_simulated") -> BetLifecycleEntry:
        """Record a dry-run simulation without marking physical ACCEPTED placement."""
        with self._lock:
            entry = self._entries[event_id]
            entry.actual_submitted_int = int(simulated_stake_int)
            entry.settlement_status = "SIMULATED_ONLY"
            self._append_event(entry, LifecycleStatus.SIMULATED_PLACED, note)
            self._save()
            return entry

    def mark_simulated_rejected(self, event_id: str, note: str = "dry_run_rejected") -> BetLifecycleEntry:
        """Record a rejected simulated order without polluting physical rejection metrics."""
        with self._lock:
            entry = self._entries[event_id]
            entry.actual_submitted_int = 0
            entry.actual_injection_int = 0
            entry.settlement_status = "SIMULATED_REJECTED"
            self._append_event(entry, LifecycleStatus.SIMULATED_REJECTED, note)
            self._save()
            return entry

    def settle_simulated(
        self,
        event_id: str,
        *,
        won: bool,
        payout_multiplier: Optional[object] = None,
        note: str = "",
    ) -> Tuple[bool, Decimal]:
        """
        Idempotent settlement strictly for SIMULATED_PLACED orders.
        Updates virtual_realized_pnl ONLY — never mutates physical realized_pnl or ending_equity!
        """
        with self._lock:
            entry = self._entries.get(event_id)
            if entry is None:
                return False, Decimal("0")
            if event_id in self._virtual_settled_ids or entry.placement_status != LifecycleStatus.SIMULATED_PLACED:
                return False, Decimal("0")
            stake = Decimal(str(entry.actual_submitted_int or entry.approved_combined_int))
            mult = Decimal(str(payout_multiplier if payout_multiplier is not None else entry.target_multiplier))
            pnl = (stake * (mult - Decimal("1"))).quantize(Decimal("0.01")) if won else (-stake).quantize(Decimal("0.01"))
            entry.realized_pnl = str(pnl)
            entry.settlement_status = "SIMULATED_WIN" if won else "SIMULATED_LOSS"
            self._virtual_settled_ids.add(event_id)
            self.virtual_realized_pnl += pnl
            self._append_event(entry, LifecycleStatus.SIMULATED_SETTLED, note or entry.settlement_status)
            self._save()
            return True, pnl

    def virtual_summary(self) -> Dict[str, Any]:
        with self._lock:
            counts: Dict[str, int] = {}
            for e in self._entries.values():
                if e.placement_status.value.startswith("SIMULATED_"):
                    counts[e.placement_status.value] = counts.get(e.placement_status.value, 0) + 1
            return {
                "virtual_realized_pnl": str(self.virtual_realized_pnl.quantize(Decimal("0.01"))),
                "virtual_settled_count": len(self._virtual_settled_ids),
                "simulated_status_counts": counts,
                "isolated_from_real_equity": True,
            }

    def mark_placement(self, event_id: str, status: LifecycleStatus, note: str = "") -> BetLifecycleEntry:
        if status not in (
            LifecycleStatus.ACCEPTED,
            LifecycleStatus.REJECTED,
            LifecycleStatus.UNKNOWN,
            LifecycleStatus.SIMULATED_PLACED,
            LifecycleStatus.SIMULATED_REJECTED,
        ):
            raise ValueError(f"Invalid placement status: {status}")
        with self._lock:
            entry = self._entries[event_id]
            if status == LifecycleStatus.REJECTED:
                entry.actual_submitted_int = 0
                entry.actual_injection_int = 0
                entry.settlement_status = "NOT_APPLICABLE"
            elif status == LifecycleStatus.SIMULATED_PLACED:
                entry.settlement_status = "SIMULATED_ONLY"
            self._append_event(entry, status, note)
            self._save()
            return entry

    def resolve_unknown(self, event_id: str, *, accepted: bool, evidence: str) -> BetLifecycleEntry:
        """
        Explicitly resolve an UNKNOWN order using external confirmation evidence.
        Transitions UNKNOWN -> ACCEPTED (eligible to settle) or UNKNOWN -> REJECTED (never settles).
        """
        with self._lock:
            entry = self._entries[event_id]
            if entry.placement_status != LifecycleStatus.UNKNOWN:
                raise ValueError(f"resolve_unknown requires UNKNOWN status, got {entry.placement_status.value}")
            ev = str(evidence or "").strip()
            if not ev:
                raise ValueError("resolve_unknown requires non-empty confirmation evidence")
            if accepted:
                self._append_event(entry, LifecycleStatus.ACCEPTED, f"resolved_accepted: {ev}")
            else:
                entry.actual_submitted_int = 0
                entry.actual_injection_int = 0
                entry.settlement_status = "NOT_APPLICABLE"
                self._append_event(entry, LifecycleStatus.REJECTED, f"resolved_rejected: {ev}")
            self._save()
            return entry

    def settle(
        self,
        event_id: str,
        *,
        won: bool,
        payout_multiplier: Optional[object] = None,
        note: str = "",
    ) -> Tuple[bool, Decimal]:
        """
        Idempotent settlement per event_id.
        Strictly requires placement_status == ACCEPTED.
        Refuses UNKNOWN, RECONCILED, REJECTED, SIMULATED_PLACED, or in-flight entries.
        Returns (applied, realized_pnl_delta).
        """
        with self._lock:
            entry = self._entries.get(event_id)
            if entry is None:
                return False, Decimal("0")
            if event_id in self._settled_ids or entry.settlement_status in ("SETTLED_WIN", "SETTLED_LOSS", "RECONCILED"):
                return False, Decimal("0")
            if entry.placement_status != LifecycleStatus.ACCEPTED:
                # Never settle UNKNOWN, RECONCILED, REJECTED, SIMULATED_PLACED, or unconfirmed entries!
                return False, Decimal("0")

            stake = Decimal(str(entry.actual_submitted_int or entry.approved_combined_int))
            mult = Decimal(str(payout_multiplier if payout_multiplier is not None else entry.target_multiplier))
            pnl = (stake * (mult - Decimal("1"))).quantize(Decimal("0.01")) if won else (-stake).quantize(Decimal("0.01"))

            entry.realized_pnl = str(pnl)
            entry.settlement_status = "SETTLED_WIN" if won else "SETTLED_LOSS"
            self._settled_ids.add(event_id)
            self.realized_pnl += pnl
            self._append_event(entry, LifecycleStatus.SETTLED, note or entry.settlement_status)
            self._save()
            return True, pnl

    def reconcile(self, event_id: str, note: str = "reconciled") -> Optional[BetLifecycleEntry]:
        """
        Financial post-terminal audit marker ONLY.
        Explicitly refuses UNKNOWN or unconfirmed entries — use resolve_unknown() instead.
        """
        with self._lock:
            entry = self._entries.get(event_id)
            if entry is None:
                return None
            if entry.placement_status not in (
                LifecycleStatus.SETTLED,
                LifecycleStatus.REJECTED,
                LifecycleStatus.SIMULATED_PLACED,
                LifecycleStatus.SIMULATED_SETTLED,
                LifecycleStatus.SIMULATED_REJECTED,
            ):
                raise ValueError(
                    f"Cannot reconcile {event_id} from status {entry.placement_status.value}; "
                    f"use resolve_unknown() for UNKNOWN orders."
                )
            self._append_event(entry, LifecycleStatus.RECONCILED, note)
            self._save()
            return entry

    def record_transfer(self, amount: object) -> None:
        with self._lock:
            self.net_transfers += Decimal(str(amount))
            self._save()

    @property
    def ending_equity(self) -> Decimal:
        with self._lock:
            return (self.starting_equity + self.realized_pnl + self.net_transfers).quantize(Decimal("0.01"))

    def verify_conservation(self, observed_equity: Optional[object] = None) -> Tuple[bool, Decimal, Dict[str, Any]]:
        """
        Verify exact conservation:
          ending_equity == starting_equity + sum(settled realized_pnl) + net_transfers
        """
        with self._lock:
            sum_pnl = sum((Decimal(e.realized_pnl) for e in self._entries.values() if e.event_id in self._settled_ids), Decimal("0"))
            expected = (self.starting_equity + sum_pnl + self.net_transfers).quantize(Decimal("0.01"))
            actual = Decimal(str(observed_equity)).quantize(Decimal("0.01")) if observed_equity is not None else self.ending_equity
            diff = abs(expected - actual)
            unknown_count = sum(1 for e in self._entries.values() if e.placement_status == LifecycleStatus.UNKNOWN)
            return diff == Decimal("0.00"), diff, {
                "starting_equity": str(self.starting_equity),
                "sum_settled_pnl": str(sum_pnl),
                "net_transfers": str(self.net_transfers),
                "expected_equity": str(expected),
                "actual_equity": str(actual),
                "discrepancy": str(diff),
                "unknown_orders": unknown_count,
                "total_entries": len(self._entries),
                "settled_count": len(self._settled_ids),
            }

    def get_unknown_orders(self) -> List[BetLifecycleEntry]:
        with self._lock:
            return [e for e in self._entries.values() if e.placement_status == LifecycleStatus.UNKNOWN]

    def get_entry(self, event_id: str) -> Optional[BetLifecycleEntry]:
        with self._lock:
            return self._entries.get(event_id)

    def _save(self) -> None:
        if not self.state_path:
            return
        payload = {
            "starting_equity": str(self.starting_equity),
            "net_transfers": str(self.net_transfers),
            "realized_pnl": str(self.realized_pnl),
            "virtual_realized_pnl": str(self.virtual_realized_pnl),
            "settled_ids": sorted(self._settled_ids),
            "virtual_settled_ids": sorted(self._virtual_settled_ids),
            "entries": [e.to_dict() for e in self._entries.values()],
        }
        tmp = f"{self.state_path}.tmp"
        parent = os.path.dirname(os.path.abspath(self.state_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, self.state_path)

    def _load(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return
        self.starting_equity = Decimal(str(data.get("starting_equity", "0")))
        self.net_transfers = Decimal(str(data.get("net_transfers", "0")))
        self.realized_pnl = Decimal(str(data.get("realized_pnl", "0")))
        self.virtual_realized_pnl = Decimal(str(data.get("virtual_realized_pnl", "0")))
        self._settled_ids = set(data.get("settled_ids", []))
        self._virtual_settled_ids = set(data.get("virtual_settled_ids", []))
        for item in data.get("entries", []):
            try:
                entry = BetLifecycleEntry(
                    event_id=str(item["event_id"]),
                    round_id=int(item["round_id"]),
                    panel_id=str(item["panel_id"]),
                    strategy_id=str(item["strategy_id"]),
                    proposed_base=str(item["proposed_base"]),
                    proposed_injection=str(item["proposed_injection"]),
                    approved_combined_int=int(item.get("approved_combined_int", 0)),
                    actual_submitted_int=int(item.get("actual_submitted_int", 0)),
                    actual_injection_int=int(item.get("actual_injection_int", 0)),
                    remaining_injector_reserve=str(item.get("remaining_injector_reserve", "0")),
                    target_multiplier=str(item.get("target_multiplier", "2.00")),
                    placement_status=LifecycleStatus(item.get("placement_status", "PROPOSED")),
                    settlement_status=str(item.get("settlement_status", "UNSETTLED")),
                    realized_pnl=str(item.get("realized_pnl", "0.00")),
                    model_version=str(item.get("model_version", "v1")),
                    reason=str(item.get("reason", "")),
                    created_at=float(item.get("created_at", time.time())),
                    updated_at=float(item.get("updated_at", time.time())),
                    audit_trail=list(item.get("audit_trail", [])),
                )
                self._entries[entry.event_id] = entry
            except Exception:
                continue
