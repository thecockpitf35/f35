# -*- coding: utf-8 -*-
"""
=============================================================================
ROLLING METRICS ENGINE (v2.0 - CANONICAL ARCHITECTURE)
=============================================================================
Computes rolling empirical win/loss rates, Pareto-safe log moving averages,
log-RSI momentum, z-scores, and opportunity density over multi-scale windows.
Strictly isolates raw observational statistics without conflating them with
theoretical models or arbitrary calibration baselines.
=============================================================================
"""

import math
from typing import List, Dict, Any, Optional, Tuple
from collections import deque


class RollingMetricsEngine:
    """
    Computes rolling empirical win/loss rates, Pareto-safe log moving averages,
    log-RSI momentum, z-scores, and opportunity density over multi-scale windows.
    """

    def __init__(self,
                 micro_window: int = 100,
                 meso_window: int = 500,
                 macro_window: int = 5000):
        self.micro_window = micro_window
        self.meso_window = meso_window
        self.macro_window = macro_window
        self.history: deque = deque(maxlen=macro_window)
        self.recent_log_crashes: deque = deque(maxlen=macro_window)

    def observe(self, crash: float) -> None:
        """Appends a new round crash multiplier to historical rolling buffers."""
        val = max(1.00, float(crash))
        self.history.append(val)
        self.recent_log_crashes.append(math.log(val))

    def count(self) -> int:
        return len(self.history)

    def rolling_p_target(self, target: float = 1.70, window: int = 100) -> float:
        """Pure empirical probability of multiplier achieving >= target over window."""
        n = len(self.history)
        if n == 0:
            return 1.0 / target  # Unbiased theoretical null fallback
        w = min(n, window)
        sl = list(self.history)[-w:]
        wins = sum(1 for c in sl if c >= target)
        return wins / w

    def rolling_z_target(self, target: float = 1.70, window: int = 500) -> float:
        """Z-score of empirical target win rate relative to theoretical baseline (1.0/target)."""
        p_emp = self.rolling_p_target(target, window)
        p_null = 1.0 / target
        w = min(len(self.history), window)
        if w < 10:
            return 0.0
        se = math.sqrt(p_null * (1.0 - p_null) / w)
        if se < 1e-6:
            return 0.0
        return (p_emp - p_null) / se

    def log_crash_ma(self, window: int = 100) -> float:
        """Pareto-stabilized log crash moving average."""
        n = len(self.recent_log_crashes)
        if n == 0:
            return 0.0
        w = min(n, window)
        sl = list(self.recent_log_crashes)[-w:]
        return sum(sl) / w

    def log_rsi(self, window: int = 100) -> float:
        """RSI momentum computed over log deltas to eliminate heavy-tail distortions."""
        n = len(self.recent_log_crashes)
        if n < 2:
            return 50.0
        w = min(n - 1, window)
        logs = list(self.recent_log_crashes)[-(w + 1):]
        gains = 0.0
        losses = 0.0
        for i in range(1, len(logs)):
            diff = logs[i] - logs[i - 1]
            if diff > 0:
                gains += diff
            else:
                losses += abs(diff)
        if losses == 0:
            return 100.0 if gains > 0 else 50.0
        rs = (gains / w) / (losses / w)
        return 100.0 - (100.0 / (1.0 + rs))

    def opportunity_density(self, target: float = 1.70, window: int = 100) -> float:
        """Density of qualified opportunities in the rolling window."""
        return self.rolling_p_target(target, window)

    def snapshot(self) -> Dict[str, Any]:
        """Provides a telemetry summary of all rolling parameters."""
        return {
            "total_rounds": len(self.history),
            "p_170_micro": round(self.rolling_p_target(1.70, self.micro_window), 4),
            "p_170_meso": round(self.rolling_p_target(1.70, self.meso_window), 4),
            "z_170_meso": round(self.rolling_z_target(1.70, self.meso_window), 3),
            "p_10x_micro": round(self.rolling_p_target(10.0, self.micro_window), 4),
            "log_ma_micro": round(self.log_crash_ma(self.micro_window), 4),
            "log_rsi_micro": round(self.log_rsi(self.micro_window), 2)
        }
