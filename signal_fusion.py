# -*- coding: utf-8 -*-
"""
=============================================================================
SIGNAL FUSION ENGINE (v2.0 - CANONICAL ARCHITECTURE)
=============================================================================
Integrates diverse market telemetry into bounded, normalized signal features:
- Regime Direction & Effect Size (from Chi-Square and ETI)
- Streak Signals (bounded weak features, strictly eliminating spurious multipliers)
- Volatility / Entropy Features
- Periodic / Oscillatory Signals (strictly diagnostic / telemetry-first)
- Sequence & Chaos Step Context

Applies shrinkage and strict boundary constraints [-1.0, +1.0] to prevent
any single noisy signal from dominating risk or betting decisions.
=============================================================================
"""

import math
from typing import Dict, List, Any, Optional
from governor_state import SignalRecord, ObservationState


class SignalFusionEngine:
    """
    Fuses multiple heterogeneous sensors into a calibrated composite signal
    representation with explicit uncertainty and sample-size tracking.
    """

    # Maximum individual signal authority bounds
    MAX_SIGNAL_BOUND = 0.35

    def __init__(self,
                 weight_regime: float = 0.35,
                 weight_streak: float = 0.20,
                 weight_volatility: float = 0.25,
                 weight_oscillation: float = 0.10,
                 weight_step_context: float = 0.10):
        self.w_regime = weight_regime
        self.w_streak = weight_streak
        self.w_volatility = weight_volatility
        self.w_oscillation = weight_oscillation
        self.w_step_context = weight_step_context

    def compute_streak_signal(self, cold_len: int, hot_len: int) -> SignalRecord:
        """
        Calculates bounded streak signal.
        Per the 89k dependence falsification battery, serial dependence is weak (r ~ +0.005).
        Therefore, streak is capped at small bounded contributions.
        """
        direction = 0.0
        if hot_len >= 2:
            direction = min(self.MAX_SIGNAL_BOUND, hot_len * 0.08)
        elif cold_len >= 2:
            direction = -min(self.MAX_SIGNAL_BOUND, cold_len * 0.07)

        confidence = 0.50 if (hot_len == 0 and cold_len == 0) else 0.65
        uncertainty = 1.0 - confidence

        return SignalRecord(
            name="streak",
            direction=direction,
            magnitude=abs(direction),
            confidence=confidence,
            sample_size=hot_len + cold_len,
            stability=0.85,
            uncertainty=uncertainty,
            raw_metrics={"cold_streak_len": cold_len, "hot_streak_len": hot_len}
        )

    def compute_regime_signal(self, posture: str, cold_score: float, hot_score: float) -> SignalRecord:
        """Translates Governor/AGM macro posture into a directional regime signal."""
        direction = 0.0
        confidence = 0.70

        if posture == "AGGRESSIVE":
            direction = min(self.MAX_SIGNAL_BOUND, 0.15 + (hot_score * 0.10))
        elif posture == "DEFENSIVE":
            direction = -min(self.MAX_SIGNAL_BOUND, 0.20 + (cold_score * 0.10))
            confidence = 0.85
        else: # BASELINE
            direction = 0.0
            confidence = 0.60

        return SignalRecord(
            name="regime",
            direction=direction,
            magnitude=abs(direction),
            confidence=confidence,
            sample_size=100,
            stability=0.90,
            uncertainty=1.0 - confidence,
            raw_metrics={"posture": posture, "cold_score": cold_score, "hot_score": hot_score}
        )

    def fuse(self,
             state: ObservationState,
             cycle_signal: Optional[SignalRecord] = None,
             extra_signals: Optional[List[SignalRecord]] = None) -> Dict[str, Any]:
        """
        Fuses all available telemetry sources into a unified, bounded composite.
        Returns directional adjustment and uncertainty estimate.
        """
        sig_streak = self.compute_streak_signal(state.cold_streak_len, state.hot_streak_len)
        sig_regime = self.compute_regime_signal(state.governor_posture, state.composite_cold_score, state.composite_hot_score)
        
        # Oscillation signal is diagnostic-only unless validated
        sig_osc = cycle_signal if cycle_signal is not None else SignalRecord(
            name="oscillation", direction=0.0, magnitude=0.0, confidence=0.0
        )

        composite_direction = (
            (sig_regime.direction * self.w_regime) +
            (sig_streak.direction * self.w_streak) +
            (sig_osc.direction * self.w_oscillation)
        )

        # Strict bound clamping to ensure stability
        clamped_adj = max(-self.MAX_SIGNAL_BOUND, min(self.MAX_SIGNAL_BOUND, composite_direction))
        
        composite_confidence = (
            (sig_regime.confidence * self.w_regime) +
            (sig_streak.confidence * self.w_streak) +
            (sig_osc.confidence * self.w_oscillation)
        ) / (self.w_regime + self.w_streak + self.w_oscillation)

        return {
            "adjustment": round(clamped_adj, 4),
            "confidence": round(composite_confidence, 3),
            "uncertainty": round(1.0 - composite_confidence, 3),
            "signals": {
                "streak": sig_streak,
                "regime": sig_regime,
                "oscillation": sig_osc
            }
        }
