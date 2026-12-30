# -*- coding: utf-8 -*-
"""
Behavioral Rhythm & Timing Jitter (Phase 3).

Introduces human-like between-action and between-round timing irregularity
without corrupting StripTracker's canonical round history or interfering with
active betting sequences.
"""
from __future__ import annotations

import random
from typing import Optional


class BehaviorRhythm:
    """Produces human-like timing irregularity across actions and rounds."""

    def __init__(self, seed: Optional[str] = None) -> None:
        self.rng = random.Random(seed) if seed is not None else random.Random()
        self.rounds_since_sleep = 0
        self.rounds_since_skip = 0
        self.next_micro_sleep_at = self.rng.randint(25, 45)
        self.next_skip_at = self.rng.randint(15, 30)

    def action_spacing(self, min_sec: float = 2.0, max_sec: float = 3.8) -> float:
        """Randomized gap between serialized UI actions/navigations."""
        lo = max(0.5, float(min_sec))
        hi = max(lo, float(max_sec))
        return self.rng.uniform(lo, hi)

    def post_crash_delay(self, base: float = 3.0) -> float:
        """Triangular distribution around `base`, clipped to [1.5, 9.0]s."""
        b = max(1.5, min(7.0, float(base)))
        lo = max(1.5, b - 1.5)
        hi = min(9.0, b + 2.5)
        if lo > hi:
            lo, hi = 1.5, 9.0
        return max(1.5, min(9.0, self.rng.triangular(lo, hi, min(max(b, lo), hi))))

    def should_micro_sleep(self) -> bool:
        self.rounds_since_sleep += 1
        if self.rounds_since_sleep >= self.next_micro_sleep_at:
            self.rounds_since_sleep = 0
            self.next_micro_sleep_at = self.rng.randint(25, 60)
            return True
        return False

    def micro_sleep_seconds(self) -> float:
        """2-5 min pause, with ~15% chance of a 10-20 min away window."""
        if self.rng.random() < 0.15:
            return self.rng.uniform(600.0, 1200.0)
        return self.rng.uniform(120.0, 300.0)

    def should_skip_round(self, enabled: bool = False) -> bool:
        """
        Strictly opt-in round action skip helper.
        Default False so canonical StripTracker recording and active betting
        sequences are never disrupted unless explicitly enabled.
        """
        if not enabled:
            return False
        self.rounds_since_skip += 1
        if self.rounds_since_skip >= self.next_skip_at:
            self.rounds_since_skip = 0
            self.next_skip_at = self.rng.randint(15, 40)
            return True
        return False
