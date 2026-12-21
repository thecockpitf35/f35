"""
event_ledger.py - Event Lifecycle State Machine & Ledger Manager (v8.1)
=======================================================================
Responsible for creating, scheduling, executing, settling, and auditing
Tail Momentum events with strict invariant enforcement:
  Rule 1: Each event has a unique monotonic event_id.
  Rule 2: Transition rules are strictly enforced (no skipping lifecycle steps).
  Rule 3: Each event transitions to exactly one terminal state (SETTLED or CANCELLED).
  Rule 4: Terminal states are immutable.
"""

import csv
import os
from typing import List, Dict, Optional, Tuple
from tail_momentum_event import TailMomentumEvent


class EventLedger:
    def __init__(self):
        self.events: Dict[int, TailMomentumEvent] = {}
        self.event_order: List[int] = []
        self._next_id: int = 1
        self._active_scheduled_event_id: Optional[int] = None

    def create_event(self, trigger_round: int, execution_round: int,
                     m1: float, m2: float, threshold: float = 10.0,
                     target: float = 10.0, stake: float = 1.0,
                     cluster_id: int = 0, recovery_tier: int = 0) -> TailMomentumEvent:
        """Emits a new PENDING event upon qualifying trigger."""
        eid = self._next_id
        self._next_id += 1

        ev = TailMomentumEvent(
            event_id=eid,
            trigger_round=trigger_round,
            execution_round=execution_round,
            trigger_m1=float(m1),
            trigger_m2=float(m2),
            threshold=float(threshold),
            target=float(target),
            stake=float(stake),
            status="PENDING",
            cluster_id=cluster_id,
            recovery_tier=recovery_tier,
        )
        self.events[eid] = ev
        self.event_order.append(eid)
        return ev

    def schedule_event(self, event_id: int) -> TailMomentumEvent:
        """Schedules a PENDING event for execution at execution_round."""
        ev = self._get_event(event_id)
        if ev.status != "PENDING":
            raise ValueError(f"Invariant Violation: Event {event_id} cannot be SCHEDULED from status {ev.status}")
        ev.status = "SCHEDULED"
        self._active_scheduled_event_id = event_id
        return ev

    def execute_event(self, event_id: int, stake: Optional[float] = None,
                      queue_at_entry: float = 0.0) -> TailMomentumEvent:
        """Marks event as EXECUTED at market execution time."""
        ev = self._get_event(event_id)
        if ev.status != "SCHEDULED":
            raise ValueError(f"Invariant Violation: Event {event_id} cannot be EXECUTED from status {ev.status}")
        ev.status = "EXECUTED"
        if stake is not None:
            ev.stake = float(stake)
        ev.queue_at_entry = float(queue_at_entry)
        return ev

    def settle_event(self, event_id: int, crash_multiplier: float,
                     queue_after_settle: float = 0.0) -> TailMomentumEvent:
        """Settles an EXECUTED event to terminal state SETTLED."""
        ev = self._get_event(event_id)
        if ev.status != "EXECUTED":
            raise ValueError(f"Invariant Violation: Event {event_id} cannot be SETTLED from status {ev.status}")

        ev.execution_multiplier = float(crash_multiplier)
        if crash_multiplier >= ev.target:
            ev.settlement = "WON"
            ev.profit = round(ev.stake * (ev.target - 1.0), 2)
        else:
            ev.settlement = "LOST"
            ev.profit = round(-ev.stake, 2)

        ev.queue_after_settle = float(queue_after_settle)
        ev.status = "SETTLED"

        if self._active_scheduled_event_id == event_id:
            self._active_scheduled_event_id = None
        return ev

    def cancel_event(self, event_id: int, reason: str) -> TailMomentumEvent:
        """Cancels a PENDING or SCHEDULED event to terminal state CANCELLED."""
        ev = self._get_event(event_id)
        if ev.is_terminal():
            raise ValueError(f"Invariant Violation: Event {event_id} already in terminal state {ev.status}")
        ev.status = "CANCELLED"
        ev.cancellation_reason = reason
        ev.settlement = None
        ev.profit = 0.0

        if self._active_scheduled_event_id == event_id:
            self._active_scheduled_event_id = None
        return ev

    def get_scheduled_event_for_round(self, round_no: int) -> Optional[TailMomentumEvent]:
        """Returns the active scheduled event if its execution_round matches round_no."""
        if self._active_scheduled_event_id is not None:
            ev = self.events[self._active_scheduled_event_id]
            if ev.execution_round == round_no and ev.status == "SCHEDULED":
                return ev
        return None

    def get_settled_events(self) -> List[TailMomentumEvent]:
        """Returns all settled events in chronological sequence."""
        return [self.events[eid] for eid in self.event_order if self.events[eid].status == "SETTLED"]

    def export_csv(self, file_path: str):
        """Exports the complete event ledger to CSV."""
        os.makedirs(os.path.dirname(os.path.abspath(file_path)), exist_ok=True)
        settled = self.get_settled_events()
        with open(file_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow([
                "event_id", "trigger_round", "execution_round",
                "trigger_m1", "trigger_m2", "target", "stake",
                "execution_multiplier", "status", "settlement", "profit",
                "queue_at_entry", "queue_after_settle", "recovery_tier"
            ])
            for ev in settled:
                writer.writerow([
                    ev.event_id, ev.trigger_round, ev.execution_round,
                    ev.trigger_m1, ev.trigger_m2, ev.target, ev.stake,
                    ev.execution_multiplier, ev.status, ev.settlement,
                    ev.profit, ev.queue_at_entry, ev.queue_after_settle,
                    ev.recovery_tier
                ])

    def _get_event(self, event_id: int) -> TailMomentumEvent:
        if event_id not in self.events:
            raise KeyError(f"Event ID {event_id} does not exist in EventLedger")
        return self.events[event_id]
