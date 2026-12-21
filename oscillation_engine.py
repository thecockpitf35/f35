# -*- coding: utf-8 -*-
"""
=============================================================================
OSCILLATION ENGINE (v1.0 - CANONICAL ARCHITECTURE)
=============================================================================
Isolates periodic and sinusoidal wave detection from live betting execution.
Provides pure telemetry and bounded weak-signal indicators without allowing
cyclic signals to independently trigger wagering or override risk governors.
=============================================================================
"""

import math
from typing import Dict, Any, List, Optional
from collections import deque
from governor_state import CycleState, SignalRecord


class OscillationEngine:
    """
    Detects latent periodic cycles, phase alignment, and SNR in crash sequences.
    Strictly isolated: returns diagnostic metrics only.
    """

    def __init__(self, min_period: int = 4, max_period: int = 60, window_size: int = 150):
        self.min_period = min_period
        self.max_period = max_period
        self.window_size = window_size
        self.series: deque = deque(maxlen=window_size)
        self.last_cycle_state = CycleState()

    def observe(self, crash: float) -> CycleState:
        """Evaluates cyclic autocorrelation on standardized log crashes."""
        val = math.log(max(1.01, float(crash)))
        self.series.append(val)
        n = len(self.series)

        if n < self.min_period * 3:
            self.last_cycle_state = CycleState(detected=False, sample_count=n)
            return self.last_cycle_state

        mean_val = sum(self.series) / n
        var_val = sum((x - mean_val) ** 2 for x in self.series) / n
        if var_val < 1e-6:
            self.last_cycle_state = CycleState(detected=False, sample_count=n)
            return self.last_cycle_state

        # Discrete autocorrelation across target period range
        best_period = 0
        best_r = -1.0
        data = list(self.series)

        for lag in range(self.min_period, min(self.max_period + 1, n // 2)):
            corr = 0.0
            for i in range(lag, n):
                corr += (data[i] - mean_val) * (data[i - lag] - mean_val)
            r = corr / ((n - lag) * var_val)
            if r > best_r:
                best_r = r
                best_period = lag

        # Calculate SNR and determine detection threshold
        detected = (best_r >= 0.28 and best_period >= self.min_period)
        snr = (best_r / (1.0 - best_r + 1e-4)) if best_r > 0 else 0.0
        phase = (n % best_period) / float(best_period) if best_period > 0 else 0.0
        confidence = min(1.0, max(0.0, (best_r - 0.20) / 0.50)) if detected else 0.0

        tag = "NEUTRAL"
        if detected:
            tag = "CREST" if phase < 0.25 or phase > 0.75 else "TROUGH"

        self.last_cycle_state = CycleState(
            detected=detected,
            period=float(best_period),
            phase=round(phase, 3),
            amplitude=round(math.sqrt(var_val), 3),
            r2=round(best_r ** 2, 4),
            snr=round(snr, 2),
            confidence=round(confidence, 3),
            sample_count=n,
            signal_tag=tag
        )
        return self.last_cycle_state

    def as_signal_record(self) -> SignalRecord:
        """Converts current cycle state into a normalized, bounded SignalRecord."""
        cs = self.last_cycle_state
        direction = 0.0
        if cs.detected:
            direction = 0.35 if cs.signal_tag == "CREST" else -0.35

        return SignalRecord(
            name="oscillation",
            direction=direction,
            magnitude=cs.confidence,
            confidence=cs.confidence,
            sample_size=cs.sample_count,
            uncertainty=1.0 - cs.confidence,
            raw_metrics={
                "period": cs.period,
                "phase": cs.phase,
                "snr": cs.snr,
                "detected": cs.detected,
                "tag": cs.signal_tag
            }
        )
