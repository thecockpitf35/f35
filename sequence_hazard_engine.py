# -*- coding: utf-8 -*-
"""
Sequence Hazard Engine
======================
Estimates capital coverage of the remaining martingale ladder and a simple
sequence-failure probability. Used by CRA / BM as *evidence*, not a hard
solo veto when idle and well-capitalized.

Coverage = bankroll / remaining_ladder_cost
  - coverage >= 1.0  → fully funded residual ladder
  - coverage < min_coverage_ratio (CRA, default 1.2) → soft underfund signal

Failure probability ≈ p_cold ** remaining_loss_steps
  (probability of remaining_steps consecutive colds under IID assumption).

Levels:
  NORMAL   — residual ladder funded, fail_prob modest
  ELEVATED — coverage thin or fail_prob rising
  HIGH     — coverage < 1.0 or fail_prob high
  CRITICAL — coverage critically low AND fail_prob material (or depth exhausted)
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional


class SequenceHazardEngine:
    def __init__(self, p_cold: float = 0.51):
        self.p_cold = float(max(0.05, min(0.95, p_cold)))
        self.level = "NORMAL"
        self.failure_probability = 0.0
        self.coverage = 999.0
        self._last: Dict[str, Any] = {}
        # Rolling cold-run state for record_outcome ingest path
        self._cold_run: int = 0
        self._rounds_seen: int = 0
        self._last_crash: float = 0.0

    @property
    def last_result(self) -> Dict[str, Any]:
        """Compatibility alias used by BettingManager fusion hooks."""
        return dict(self._last) if self._last else {
            "hazard_level": self.level,
            "level": self.level,
            "prob_sequence_failure": float(self.failure_probability),
            "capital_coverage_ratio": float(self.coverage),
            "recommended_action": "CONTINUE",
        }

    def record_outcome(self, crash_val: float, *, round_no: Optional[int] = None) -> Dict[str, Any]:
        """
        Ingest one settled crash multiplier (called every round from BettingManager).

        Updates local cold-run counter. Full capital coverage is still computed
        later via compute_hazard(...) when bankroll / unit / M are known.
        """
        try:
            mult = float(crash_val or 0.0)
        except (TypeError, ValueError):
            mult = 0.0
        self._last_crash = mult
        self._rounds_seen += 1
        if mult > 0.0 and mult < 2.0:
            self._cold_run += 1
        else:
            self._cold_run = 0

        # Lightweight level from current cold depth only (no bankroll yet)
        depth = int(self._cold_run)
        self.failure_probability = float(self.p_cold ** max(1, depth)) if depth > 0 else 0.0
        if depth >= 12:
            self.level = "HIGH"
        elif depth >= 8:
            self.level = "ELEVATED"
        else:
            self.level = "NORMAL"

        snap = {
            "hazard_level": self.level,
            "level": self.level,
            "prob_sequence_failure": round(self.failure_probability, 6),
            "p_fail": round(self.failure_probability, 6),
            "capital_coverage_ratio": round(float(self.coverage), 4),
            "coverage": round(float(self.coverage), 4),
            "cold_run": int(self._cold_run),
            "last_crash": round(mult, 4),
            "rounds_seen": int(self._rounds_seen),
            "recommended_action": "MONITOR" if self.level != "NORMAL" else "CONTINUE",
        }
        if round_no is not None:
            snap["round_no"] = int(round_no)
        self._last = dict(snap)
        return snap

    def evaluate(self, depth: int = 0, cold_streak: int = 0) -> Dict[str, Any]:
        """Lightweight path used by older callers."""
        depth = max(0, int(depth))
        self.failure_probability = float(self.p_cold ** max(1, depth)) if depth > 0 else 0.0
        if self.failure_probability > 0.85:
            self.level = "HIGH"
        elif self.failure_probability > 0.55:
            self.level = "ELEVATED"
        else:
            self.level = "NORMAL"
        return {"level": self.level, "p_fail": self.failure_probability}

    def compute_hazard(
        self,
        current_step: int = 0,
        current_streak: int = 0,
        bankroll: float = 0.0,
        base_unit: float = 1.0,
        max_allowed_steps: int = 10,
        target_T: int = 5,
        *,
        round_no: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Full capital-aware hazard for CRA / BM.

        remaining_steps = max(0, M - current_step) when mid-ladder;
        when idle (step<=0) remaining_steps = M (full sequence capacity).
        """
        step = max(0, int(current_step or 0))
        M = max(1, int(max_allowed_steps or 1))
        unit = max(0.01, float(base_unit or 1.0))
        bal = max(0.0, float(bankroll or 0.0))
        streak = max(0, int(current_streak or 0))
        T = max(1, int(target_T or 5))

        remaining = max(0, M - step) if step > 0 else M

        # Cost of residual pure-double ladder from the *next* stake
        try:
            next_stake = unit * (2.0 ** step)
            if remaining <= 0:
                residual_cost = next_stake
            else:
                residual_cost = next_stake * (2.0 ** remaining - 1.0)
        except OverflowError:
            residual_cost = float("inf")

        residual_cost = max(1.0, float(residual_cost))
        coverage = bal / residual_cost if math.isfinite(residual_cost) else 0.0

        if remaining <= 0:
            p_fail = 0.0
        else:
            p_fail = float(self.p_cold ** remaining)

        near_t = streak >= max(0, T - 1)

        # Level synthesis — coverage alone at idle must NOT be CRITICAL
        if remaining <= 0 and step > 0:
            level = "HIGH"
            action = "CLAMP_STAKES_AND_DEFEND"
        elif coverage < 0.50 and p_fail >= 0.10:
            level = "CRITICAL"
            action = "CLAMP_STAKES_AND_DEFEND"
        elif coverage < 1.0 and p_fail >= 0.05:
            level = "HIGH"
            action = "CLAMP_STAKES_AND_DEFEND"
        elif coverage < 1.20 or p_fail >= 0.15:
            level = "ELEVATED"
            action = "MONITOR"
        else:
            level = "NORMAL"
            action = "CONTINUE"

        # Idle + funded residual ladder → never CRITICAL
        if step <= 0 and coverage >= 1.0 and p_fail < 0.25:
            level = "NORMAL" if coverage >= 1.20 else "ELEVATED"
            action = "CONTINUE" if coverage >= 1.20 else "MONITOR"

        self.level = level
        self.failure_probability = p_fail
        self.coverage = coverage

        out = {
            "hazard_level": level,
            "level": level,
            "prob_sequence_failure": round(p_fail, 6),
            "p_fail": round(p_fail, 6),
            "capital_coverage_ratio": round(coverage, 4),
            "coverage": round(coverage, 4),
            "residual_cost": round(residual_cost if math.isfinite(residual_cost) else -1.0, 2),
            "remaining_steps": int(remaining),
            "current_step": int(step),
            "max_allowed_steps": int(M),
            "base_unit": round(unit, 4),
            "bankroll": round(bal, 2),
            "near_t": bool(near_t),
            "recommended_action": action,
        }
        if round_no is not None:
            out["round_no"] = int(round_no)
        self._last = dict(out)
        return out
