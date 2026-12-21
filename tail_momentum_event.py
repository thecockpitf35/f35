"""
tail_momentum_event.py - Canonical Event Data Structure for Tail Momentum Architecture (v8.1)
============================================================================================
Defines the canonical TailMomentumEvent dataclass with strict lifecycle states,
timestamps, trigger context, execution parameters, and settlement fields.
"""

from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any


@dataclass
class TailMomentumEvent:
    """
    Canonical Tail Momentum Event representation.

    Lifecycle States:
      PENDING   -> Detected upon round t crash, awaiting scheduling.
      SCHEDULED -> Enqueued for execution at round t+1.
      EXECUTED  -> Wager submitted to market at round t+1.
      SETTLED   -> Execution round resolved (WON or LOST). Terminal state.
      CANCELLED -> Gated, disarmed, or aborted before execution. Terminal state.
    """
    event_id: int
    trigger_round: int
    execution_round: int

    trigger_m1: float = 0.0
    trigger_m2: float = 0.0
    trigger_multipliers: Optional[List[float]] = None

    threshold: float = 10.0
    target: float = 10.0
    stake: float = 1.0

    execution_multiplier: float = 0.0
    status: str = "PENDING"              # PENDING | SCHEDULED | EXECUTED | SETTLED | CANCELLED
    settlement: Optional[str] = None     # WON | LOST | None
    profit: Optional[float] = None       # Realized profit/loss in KES

    cluster_id: int = 0
    cancellation_reason: Optional[str] = None
    queue_at_entry: float = 0.0
    queue_after_settle: float = 0.0
    recovery_tier: int = 0               # 0 = baseline flat, 1 = mild, 2 = moderate, 3 = surge

    def __post_init__(self):
        if self.trigger_multipliers and len(self.trigger_multipliers) >= 2:
            if self.trigger_m1 == 0.0:
                self.trigger_m1 = float(self.trigger_multipliers[-2])
            if self.trigger_m2 == 0.0:
                self.trigger_m2 = float(self.trigger_multipliers[-1])
        elif self.trigger_m1 != 0.0 or self.trigger_m2 != 0.0:
            if not self.trigger_multipliers:
                self.trigger_multipliers = [self.trigger_m1, self.trigger_m2]

    def is_terminal(self) -> bool:
        """Returns True if event is in a terminal state."""
        return self.status in ("SETTLED", "CANCELLED")

    def to_dict(self) -> Dict[str, Any]:
        """Serializes event to dictionary for logging and JSON persistence."""
        return {
            "event_id": self.event_id,
            "trigger_round": self.trigger_round,
            "execution_round": self.execution_round,
            "trigger_m1": round(self.trigger_m1, 2),
            "trigger_m2": round(self.trigger_m2, 2),
            "threshold": round(self.threshold, 2),
            "target": round(self.target, 2),
            "stake": round(self.stake, 2),
            "execution_multiplier": round(self.execution_multiplier, 2),
            "status": self.status,
            "settlement": self.settlement,
            "profit": round(self.profit, 2) if self.profit is not None else None,
            "cluster_id": self.cluster_id,
            "cancellation_reason": self.cancellation_reason,
            "queue_at_entry": round(self.queue_at_entry, 2),
            "queue_after_settle": round(self.queue_after_settle, 2),
            "recovery_tier": self.recovery_tier,
        }
