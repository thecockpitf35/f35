# -*- coding: utf-8 -*-
"""
=============================================================================
SESSION COOLDOWN ENGINE
=============================================================================
Protects remaining capital after deep sequence exhaustion by enforcing
a mandatory pause and confirming market stabilization.
"""
from __future__ import annotations
import time
import logging
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("SessionCooldown")


@dataclass
class CooldownState:
    active: bool = False
    reason: str = ""
    started_round: int = 0
    rounds_remaining: int = 0
    started_ts: float = 0.0


class SessionCooldown:
    """
    Enforces a disciplined pause following an M-step exhaustion or catastrophic event.
    """

    DEFAULT_COOLDOWN_ROUNDS: int = 25
    DEFAULT_MIN_CONFIRMING_HITS: int = 2

    def __init__(
        self,
        cooldown_rounds: int = DEFAULT_COOLDOWN_ROUNDS,
        min_confirming_hits: int = DEFAULT_MIN_CONFIRMING_HITS,
    ):
        self.cooldown_rounds = cooldown_rounds
        self.min_confirming_hits = min_confirming_hits
        self._state = CooldownState()
        self._confirming_hits = 0

    def trigger(self, reason: str, current_round: int) -> None:
        self._state = CooldownState(
            active=True,
            reason=reason,
            started_round=current_round,
            rounds_remaining=self.cooldown_rounds,
            started_ts=time.time(),
        )
        self._confirming_hits = 0
        logger.warning(
            f"🛑 [SessionCooldown] TRIGGERED: {reason}. "
            f"Halting bet activations for {self.cooldown_rounds} rounds + {self.min_confirming_hits} confirming >=2.00x hits."
        )

    def observe_round(self, crash: float, current_round: int) -> None:
        if not self._state.active:
            return

        self._state.rounds_remaining = max(0, self._state.rounds_remaining - 1)
        if crash >= 2.0:
            self._confirming_hits += 1

        if self._state.rounds_remaining <= 0 and self._confirming_hits >= self.min_confirming_hits:
            logger.info(
                f"✅ [SessionCooldown] RELEASED after {self.cooldown_rounds} rounds "
                f"with {self._confirming_hits} confirming hits. Market stabilized."
            )
            self._state = CooldownState()

    @property
    def is_active(self) -> bool:
        return self._state.active

    @property
    def state(self) -> CooldownState:
        return self._state
