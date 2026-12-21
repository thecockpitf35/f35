#!/usr/bin/env python3
"""
Capital Trajectory Analyzer & Drawdown Episode Forensics
Investigates session capital dynamics, normalized drawdown trajectories,
and dampener feedback cycles (e.g., the ~1,700 KES resistance phenomenon).

Grounded in counterfactual risk analysis & path-dependent equity curves.
"""

import math
import logging
from typing import Dict, Any, List, Optional
from datetime import datetime

logger = logging.getLogger("CapitalTrajectoryAnalyzer")


class CapitalTrajectoryAnalyzer:
    """
    Analyzes capital drawdown trajectories, recovery velocities, and dampener interactions.
    Normalizes balance as Balance / Peak to discover dynamic capital boundaries without hardcoded numbers.
    """

    def __init__(self, initial_balance: float = 1000.0):
        self.opening_balance = initial_balance
        self.current_balance = initial_balance
        self.session_peak = initial_balance
        self.session_trough = initial_balance
        
        self._history_snapshots: List[Dict[str, Any]] = []
        self._dampener_episodes: List[Dict[str, Any]] = []
        self._drawdown_episodes: List[Dict[str, Any]] = []
        self._current_episode: Optional[Dict[str, Any]] = None
        self._max_history = 1000

    def update_balance(self, balance: float, round_number: int, current_step: int = 0) -> Dict[str, Any]:
        """Streaming update of balance state."""
        self.current_balance = balance
        if balance > self.session_peak:
            self.session_peak = balance
            if self._current_episode:
                # Episode recovered!
                self._current_episode["recovered_round"] = round_number
                self._current_episode["recovery_duration_rounds"] = round_number - self._current_episode["start_round"]
                self._drawdown_episodes.append(self._current_episode)
                self._current_episode = None
        
        if balance < self.session_trough:
            self.session_trough = balance

        # Normalized ratio
        normalized_ratio = balance / max(1.0, self.session_peak)
        drawdown_pct = max(0.0, (self.session_peak - balance) / max(1.0, self.session_peak))

        # Track drawdown episodes
        if drawdown_pct >= 0.05:
            if not self._current_episode:
                self._current_episode = {
                    "start_round": round_number,
                    "peak_balance": self.session_peak,
                    "lowest_balance": balance,
                    "max_drawdown_pct": drawdown_pct,
                    "peak_step": current_step,
                    "dampener_triggered": False,
                }
            else:
                if balance < self._current_episode["lowest_balance"]:
                    self._current_episode["lowest_balance"] = balance
                if drawdown_pct > self._current_episode["max_drawdown_pct"]:
                    self._current_episode["max_drawdown_pct"] = drawdown_pct
                if current_step > self._current_episode["peak_step"]:
                    self._current_episode["peak_step"] = current_step

        snapshot = {
            "round": round_number,
            "balance": round(balance, 2),
            "session_peak": round(self.session_peak, 2),
            "normalized_ratio": round(normalized_ratio, 4),
            "drawdown_pct": round(drawdown_pct, 4),
            "step": current_step,
            "timestamp": datetime.now().isoformat()
        }
        self._history_snapshots.append(snapshot)
        if len(self._history_snapshots) > self._max_history:
            self._history_snapshots.pop(0)

        return self.get_trajectory_diagnosis()

    def record_dampener_activation(
        self,
        round_number: int,
        step: int,
        stake_before: float,
        stake_after: float,
        balance: float,
        reason: str = "deep_step_dampener"
    ):
        """Logs dampener activation to evaluate if stalls are self-generated feedback."""
        record = {
            "round": round_number,
            "step": step,
            "stake_before": round(stake_before, 2),
            "stake_after": round(stake_after, 2),
            "balance": round(balance, 2),
            "normalized_at_trigger": round(balance / max(1.0, self.session_peak), 4),
            "reason": reason,
            "timestamp": datetime.now().isoformat()
        }
        self._dampener_episodes.append(record)
        if self._current_episode:
            self._current_episode["dampener_triggered"] = True
        logger.info(
            f"🔬 [Trajectory Forensics] Dampener logged at R#{round_number} (Bal={balance:.2f}, "
            f"Norm={record['normalized_at_trigger']:.3f}, Step={step}, Stake: {stake_before:.2f} -> {stake_after:.2f} KES)."
        )

    def get_trajectory_diagnosis(self) -> Dict[str, Any]:
        """Evaluates whether recent stalls are self-generated dampener feedback or ordinary drawdown."""
        drawdown_pct = (self.session_peak - self.current_balance) / max(1.0, self.session_peak)
        normalized_ratio = self.current_balance / max(1.0, self.session_peak)
        
        # Check recurring dampener frequency
        recent_dampeners = len(self._dampener_episodes[-5:])
        is_self_feedback = False
        if recent_dampeners >= 2 and drawdown_pct > 0.10:
            is_self_feedback = True

        if is_self_feedback:
            pattern_classification = "SELF_GENERATED_DAMPENER_FEEDBACK"
            risk_guidance = "PROLONGED_RECOVERY_PHASE_MAINTAIN_BASE_STAKES"
        elif drawdown_pct > 0.20:
            pattern_classification = "DEEP_DRAWDOWN_EPISODE"
            risk_guidance = "DEFENSIVE_CAPITAL_PRESERVATION"
        elif drawdown_pct > 0.08:
            pattern_classification = "MODERATE_DRAWDOWN"
            risk_guidance = "MONITOR_HEADROOM"
        else:
            pattern_classification = "NORMAL_EQUITY_GROWTH"
            risk_guidance = "STANDARD_EXECUTION"

        return {
            "current_balance": round(self.current_balance, 2),
            "session_peak": round(self.session_peak, 2),
            "drawdown_pct": round(drawdown_pct, 4),
            "normalized_ratio": round(normalized_ratio, 4),
            "pattern_classification": pattern_classification,
            "risk_guidance": risk_guidance,
            "total_dampener_episodes": len(self._dampener_episodes),
            "total_drawdown_episodes": len(self._drawdown_episodes),
        }
