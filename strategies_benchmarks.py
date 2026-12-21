# -*- coding: utf-8 -*-
"""
=============================================================================
FLAT & KELLY BENCHMARK STRATEGIES
=============================================================================
Provides counterfactual strategies (fixed fraction flat betting, fractional Kelly)
to rigorously benchmark against Martingale and dual-panel strategies.
"""
from __future__ import annotations
import math
import logging
from dataclasses import dataclass
from typing import List, Optional

from backtest_harness import Decision

logger = logging.getLogger("BenchmarkStrategies")


@dataclass
class FlatConfig:
    name: str
    stake_fraction: float = 0.005     # 0.5% of bankroll per bet
    T: int = 7
    target_mult: float = 2.0
    min_stake: float = 1.0
    max_stake: float = 100.0


class FlatStrategy:
    def __init__(self, config: FlatConfig):
        self.name = config.name
        self.cfg = config
        self._bankroll = 0.0
        self._round_no = 0
        self._current_stake = 0.0
        self._active = False

    def reset(self, bankroll: float) -> None:
        self._bankroll = bankroll
        self._round_no = 0
        self._current_stake = 0.0
        self._active = False

    def bankroll(self) -> float:
        return self._bankroll

    def decide(self, round_no: int, history: List[float]) -> List[Decision]:
        self._round_no = round_no
        cold_streak = 0
        for c in reversed(history):
            if c >= 2.0:
                break
            cold_streak += 1

        if cold_streak < self.cfg.T:
            self._active = False
            return []

        stake = self._bankroll * self.cfg.stake_fraction
        stake = max(self.cfg.min_stake, min(self.cfg.max_stake, round(stake, 2)))
        if stake > self._bankroll:
            return []

        self._current_stake = stake
        self._active = True
        return [Decision(panel=1, action="BET", stake=stake, target=self.cfg.target_mult)]

    def settle(self, crash: float, round_no: int) -> float:
        if not self._active:
            return 0.0
        self._active = False
        if crash >= self.cfg.target_mult:
            profit = self._current_stake * (self.cfg.target_mult - 1.0)
            self._bankroll += profit
            return profit
        else:
            self._bankroll -= self._current_stake
            return -self._current_stake


@dataclass
class KellyConfig:
    name: str
    T: int = 7
    target_mult: float = 2.0
    fractional_kelly: float = 0.25
    max_fraction: float = 0.02
    min_stake: float = 1.0
    min_edge: float = 0.01
    window: int = 200


class KellyStrategy:
    def __init__(self, config: KellyConfig):
        self.name = config.name
        self.cfg = config
        self._bankroll = 0.0
        self._round_no = 0
        self._current_stake = 0.0
        self._active = False

    def reset(self, bankroll: float) -> None:
        self._bankroll = bankroll
        self._round_no = 0
        self._current_stake = 0.0
        self._active = False

    def bankroll(self) -> float:
        return self._bankroll

    def decide(self, round_no: int, history: List[float]) -> List[Decision]:
        self._round_no = round_no
        recent = history[-self.cfg.window:] if len(history) >= self.cfg.window else history
        n = len(recent)
        hits = sum(1 for c in recent if c >= 2.0)
        p_win = (30.0 + hits) / (60.0 + n)
        b = self.cfg.target_mult - 1.0
        edge = p_win * (b + 1.0) - 1.0

        cold_streak = 0
        for c in reversed(history):
            if c >= 2.0:
                break
            cold_streak += 1

        if cold_streak < self.cfg.T or edge < self.cfg.min_edge:
            self._active = False
            return []

        full_kelly = edge / b
        fraction = min(full_kelly * self.cfg.fractional_kelly, self.cfg.max_fraction)
        stake = max(self.cfg.min_stake, round(self._bankroll * fraction, 2))
        if stake > self._bankroll:
            return []

        self._current_stake = stake
        self._active = True
        return [Decision(panel=1, action="BET", stake=stake, target=self.cfg.target_mult)]

    def settle(self, crash: float, round_no: int) -> float:
        if not self._active:
            return 0.0
        self._active = False
        if crash >= self.cfg.target_mult:
            profit = self._current_stake * (self.cfg.target_mult - 1.0)
            self._bankroll += profit
            return profit
        else:
            self._bankroll -= self._current_stake
            return -self._current_stake
