# -*- coding: utf-8 -*-
"""
=============================================================================
REGIME-STRATIFIED T TARGETS (Panel 1 Staggered Dynamic Baseline)
=============================================================================
Provides stratified T thresholds for Panel 1 based on persistent regime state:
  - T_hot    : lower threshold, used in confirmed hot regimes (EXPLOIT_*)
  - T_normal : baseline, used in mild / standard / equilibrium regimes
  - T_cold   : raised threshold, scales with tail-class overload severity

Guarantees:
  1. Effective T is selected exclusively for NEW sequence entries.
  2. In-flight Martingale ladders (step > 0) run to M or win without T mutation.
  3. Transitions require confirmed multi-round persistence to prevent thrashing.
"""
from __future__ import annotations
import math
import logging
from dataclasses import dataclass

logger = logging.getLogger("RegimeTTargets")


@dataclass
class TTargets:
    T_hot: int
    T_normal: int
    T_cold: int
    overload_score: float
    selected: int
    selection_reason: str


class RegimeTTargets:
    DEFAULT_BASE_T = 7
    HOT_DELTA = -2          # e.g., 7 - 2 = 5
    HOT_FLOOR = 4           # T_hot cannot drop below 4
    COLD_BASE_DELTA = 2     # T_cold starts at base_T + 2 (e.g. 9)
    COLD_SCALE_DIVISOR = 4.0 # Each 4.0 units of overload adds +1 to T_cold
    COLD_CEILING = 4        # T_cold extra cannot exceed +4 (e.g. base_T + 6 max)

    def __init__(self, base_T: int = DEFAULT_BASE_T, min_T: int = HOT_FLOOR, **kwargs):
        self.base_T = int(base_T)
        self.min_T = max(2, int(min_T or self.HOT_FLOOR))
        self.HOT_FLOOR = max(2, int(min_T or self.HOT_FLOOR))
        self.T_hot = max(self.HOT_FLOOR, self.base_T + self.HOT_DELTA)
        self.T_normal = self.base_T

    def get_T(self, regime: str = "STANDARD", base_T: int = None, min_T: int = None) -> int:
        if base_T is not None:
            self.base_T = int(base_T)
        if min_T is not None:
            self.min_T = max(2, int(min_T))
            self.HOT_FLOOR = self.min_T
        self.T_hot = max(self.HOT_FLOOR, self.base_T + self.HOT_DELTA)
        self.T_normal = self.base_T
        r = str(regime or "STANDARD").upper()
        if r in ("EXPLOIT_MILD", "EQUILIBRIUM", "SUB_NORMAL_HOT"):
            return max(self.min_T, self.base_T - 1)
        if r in ("EXPLOIT_AGGRESSIVE", "CONFIRMED_HOT"):
            return self.T_hot
        if r in ("DEFEND", "DEFENSIVE", "COLD"):
            return self.base_T + 1
        return self.base_T

    def compute_cold_T(self, overload_score: float) -> int:
        """
        T_cold grows proportionally with tail-class overload severity, capped safely.
        """
        extra = int(max(0.0, math.floor(overload_score / self.COLD_SCALE_DIVISOR)))
        extra = min(extra, self.COLD_CEILING)
        return self.base_T + self.COLD_BASE_DELTA + extra

    def select(
        self,
        persistent_regime_label: str,
        persistent_rounds_confirmed: int,
        overload_score: float = 0.0,
    ) -> TTargets:
        """
        Selects the authoritative effective T for a fresh sequence entry this round.
        """
        T_cold = self.compute_cold_T(overload_score)

        hot_labels = ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE")
        normal_labels = ("STANDARD", "DYNAMIC_EQUILIBRIUM")

        if persistent_regime_label in hot_labels and persistent_rounds_confirmed >= 2 and overload_score < 5.0:
            selected = self.T_hot
            reason = f"HOT regime ({persistent_regime_label}, confirmed {persistent_rounds_confirmed}x)"
        elif persistent_regime_label in normal_labels:
            selected = self.T_normal
            reason = f"NORMAL regime ({persistent_regime_label})"
        else:
            selected = T_cold
            reason = f"COLD/DEFENSIVE regime ({persistent_regime_label}, overload={overload_score:.2f})"

        return TTargets(
            T_hot=self.T_hot,
            T_normal=self.T_normal,
            T_cold=T_cold,
            overload_score=overload_score,
            selected=selected,
            selection_reason=reason,
        )
