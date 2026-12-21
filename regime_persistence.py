# -*- coding: utf-8 -*-
"""
=============================================================================
REGIME PERSISTENCE ENGINE
=============================================================================
Hysteresis state machine preventing single-round outlier label flips.
Regimes require multi-round temporal persistence before allowing aggressive shifts.
"""
from __future__ import annotations
import time
import logging
from dataclasses import dataclass
from collections import deque
from typing import Optional, Tuple, List, Dict, Any

logger = logging.getLogger("RegimePersistence")


@dataclass
class RegimeState:
    label: str
    strength: float
    rounds_confirmed: int
    last_transition_round: int
    last_transition_ts: float


class RegimePersistence:
    """
    Stabilizes noisy regime classification by enforcing confirmation hysteresis.
    """

    def __init__(
        self,
        confirm_rounds: int = 2,
        release_rounds: int = 2,
        hysteresis_window: int = 5,
    ):
        self.confirm_rounds = confirm_rounds
        self.release_rounds = release_rounds
        self.hysteresis_window = hysteresis_window

        self._raw_history: deque = deque(maxlen=hysteresis_window)
        self._streak_label: Optional[str] = None
        self._streak_count: int = 0
        self._current: RegimeState = RegimeState(
            label="STANDARD",
            strength=0.0,
            rounds_confirmed=0,
            last_transition_round=0,
            last_transition_ts=time.time(),
        )

    def observe(
        self,
        raw_label: str,
        raw_strength: float,
        round_no: int,
    ) -> RegimeState:
        """
        Observes round classifier output and applies hysteresis filter.
        """
        self._raw_history.append((raw_label, raw_strength))

        if raw_label == self._streak_label:
            self._streak_count += 1
        else:
            self._streak_label = raw_label
            self._streak_count = 1

        smoothed_strength = (
            sum(s for _, s in self._raw_history) / len(self._raw_history)
            if self._raw_history
            else raw_strength
        )

        if raw_label != self._current.label:
            # Require minimum consecutive rounds to switch
            if self._streak_count >= self.confirm_rounds:
                logger.info(
                    f"🎛️ [RegimePersistence] Transition confirmed: {self._current.label} -> {raw_label} "
                    f"at round #{round_no} (Confirmed {self._streak_count}x, Strength={smoothed_strength:.2f})"
                )
                self._current = RegimeState(
                    label=raw_label,
                    strength=smoothed_strength,
                    rounds_confirmed=self._streak_count,
                    last_transition_round=round_no,
                    last_transition_ts=time.time(),
                )
            else:
                self._current.strength = smoothed_strength
        else:
            self._current.strength = smoothed_strength
            self._current.rounds_confirmed = self._streak_count

        return self._current

    @property
    def state(self) -> RegimeState:
        return self._current

    def is_exploit(self) -> bool:
        return self._current.label in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE")
