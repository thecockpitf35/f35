# -*- coding: utf-8 -*-
"""
=============================================================================
MARTINGALE & DUAL-PANEL STRATEGY ADAPTERS
=============================================================================
Provides deterministic strategy models for the backtest harness:
  - Standard Martingale (T-gated)
  - Martingale with Injector
  - Martingale with Cold-Overload Gate
  - Martingale with Regime-Stratified T
  - Dual-Panel Martingale + Compounding Chain
"""
from __future__ import annotations
import math
import logging
from dataclasses import dataclass
from typing import List, Optional, Dict

from backtest_harness import Decision

logger = logging.getLogger("MartingaleStrategies")


@dataclass
class MartingaleConfig:
    name: str
    base_stake: float = 1.0
    T: int = 7
    M: int = 10
    target_mult: float = 2.0
    injector_enabled: bool = False
    injector_trigger_after: int = 3
    injector_start: float = 50.0
    injector_scale: float = 0.5
    injector_max_bets: int = 6
    cold_gate_enabled: bool = False
    cold_gate_threshold: float = 5.0    # gap ratio threshold
    stratified_t_enabled: bool = False
    compound_enabled: bool = False
    compound_target_depth: int = 3
    compound_retain_frac: float = 0.50
    base_rates: Optional[dict] = None


class MartingaleStrategy:
    """
    Self-contained Martingale + optional Injector + Cold Gate + Compounding strategy.
    """

    def __init__(self, config: MartingaleConfig):
        self.name = config.name
        self.cfg = config
        self._bankroll = 0.0
        self._starting = 0.0
        self._in_sequence = False
        self._step = 0
        self._start_stake = 0.0
        self._seq_drawdown = 0.0
        self._current_total = 0.0
        self._inject_step = 0
        self._inject_reserve_used = 0.0
        self._round_no = 0

        # Compounding panel state
        self._sec_active = False
        self._sec_step = 0
        self._sec_stake = 0.0
        self._sec_base_stake = 1.0
        self._banked_cushion = 0.0

        # Class gap trackers
        self._last_10x = None
        self._last_9x = None
        self._last_8x = None

    def reset(self, bankroll: float) -> None:
        self._bankroll = bankroll
        self._starting = bankroll
        self._in_sequence = False
        self._step = 0
        self._start_stake = 0.0
        self._seq_drawdown = 0.0
        self._current_total = 0.0
        self._inject_step = 0
        self._inject_reserve_used = 0.0
        self._round_no = 0
        self._sec_active = False
        self._sec_step = 0
        self._sec_stake = 0.0
        self._banked_cushion = 0.0
        self._last_10x = None
        self._last_9x = None
        self._last_8x = None

    def bankroll(self) -> float:
        return self._bankroll

    def _is_cold_overload(self) -> bool:
        if not self.cfg.cold_gate_enabled:
            return False
        rates = self.cfg.base_rates or {8: 0.018, 9: 0.012, 10: 0.008}
        for k, p in rates.items():
            last = self._last_10x if k == 10 else (self._last_9x if k == 9 else self._last_8x)
            gap = self._round_no if last is None else (self._round_no - last)
            exp_gap = 1.0 / p if p > 0 else 100.0
            if exp_gap > 0 and (gap / exp_gap) >= self.cfg.cold_gate_threshold:
                return True
        return False

    def decide(self, round_no: int, history: List[float]) -> List[Decision]:
        self._round_no = round_no
        if history:
            last = history[-1]
            last_idx = len(history)
            if last >= 10.0:
                self._last_10x = last_idx
            if last >= 9.0:
                self._last_9x = last_idx
            if last >= 8.0:
                self._last_8x = last_idx

        decisions: List[Decision] = []

        # 1. Primary Martingale sequence decision
        if not self._in_sequence:
            cold_streak = 0
            for c in reversed(history):
                if c >= 2.0:
                    break
                cold_streak += 1

            # Stratified or fixed T
            effective_T = self.cfg.T
            if self.cfg.stratified_t_enabled:
                recent_crashes = history[-12:] if len(history) >= 12 else history
                recent_2x_rate = sum(1 for c in recent_crashes if c >= 2.0) / max(1, len(recent_crashes))
                if recent_2x_rate >= 0.55 and not self._is_cold_overload():
                    effective_T = max(4, self.cfg.T - 2)
                elif self._is_cold_overload() or recent_2x_rate < 0.35:
                    effective_T = self.cfg.T + 2

            if cold_streak >= effective_T and not self._is_cold_overload():
                self._in_sequence = True
                self._step = 0
                self._start_stake = self.cfg.base_stake
                self._seq_drawdown = 0.0
                self._inject_step = 0
                self._inject_reserve_used = 0.0

        if self._in_sequence:
            doubling_stake = round(self._start_stake * (2 ** self._step), 2)
            recovery_stake = math.ceil(self._seq_drawdown + self.cfg.base_stake)
            step_stake = max(doubling_stake, recovery_stake)

            inject_amount = 0.0
            if self.cfg.injector_enabled and self._step >= self.cfg.injector_trigger_after:
                if self._inject_step < self.cfg.injector_max_bets:
                    scale = max(0.5, min(4.0, self._bankroll / 4075.0))
                    base_inject = self.cfg.injector_start * scale * (2 ** self._inject_step)
                    reserve_cap = self.cfg.injector_start * scale * ((2 ** self.cfg.injector_max_bets) - 1)
                    if self._inject_reserve_used + base_inject <= reserve_cap:
                        inject_amount = round(base_inject, 2)
                        self._inject_reserve_used += inject_amount
                        self._inject_step += 1

            total_stake = float(max(1, math.ceil(step_stake + inject_amount)))
            if self._bankroll >= total_stake:
                self._current_total = total_stake
                decisions.append(Decision(panel=1, action="BET", stake=total_stake, target=self.cfg.target_mult))
            else:
                self._in_sequence = False

        # 2. Secondary Panel Compounding decision
        if self.cfg.compound_enabled and self._bankroll >= 50.0:
            recent_crashes = history[-12:] if len(history) >= 12 else history
            recent_2x_rate = sum(1 for c in recent_crashes if c >= 2.0) / max(1, len(recent_crashes))
            is_hot = recent_2x_rate >= 0.60 and not self._is_cold_overload()

            # Maintain secondary cooldown
            if not hasattr(self, "_sec_cooldown"):
                self._sec_cooldown = 0
            if self._sec_cooldown > 0:
                self._sec_cooldown -= 1

            # Start chain if idle, cooldown cleared, confirmed hot, and primary step < 6
            if not self._sec_active and self._sec_cooldown == 0 and is_hot and (not self._in_sequence or self._step < 6):
                # Ensure last round was >= 2.00x as entry trigger confirmation
                if history and history[-1] >= 2.0:
                    self._sec_active = True
                    self._sec_step = 0
                    self._sec_stake = max(1.0, min(50.0, round(self._bankroll * 0.005, 2)))
                    self._sec_base_stake = self._sec_stake

            if self._sec_active:
                # Soft block: trailing 8-round 2x rate < 20% or hard block: primary step >= 6
                if (self._in_sequence and self._step >= 6) or recent_2x_rate < 0.20:
                    self._sec_active = False
                    self._sec_cooldown = 3
                elif self._bankroll >= self._sec_stake:
                    decisions.append(Decision(panel=2, action="BET", stake=self._sec_stake, target=2.0))

        return decisions

    def settle(self, crash: float, round_no: int) -> float:
        if crash >= 10.0:
            self._last_10x = round_no
        if crash >= 9.0:
            self._last_9x = round_no
        if crash >= 8.0:
            self._last_8x = round_no

        round_pnl = 0.0

        # Settle Primary
        if self._in_sequence and self._current_total > 0:
            if crash >= self.cfg.target_mult:
                profit = self._current_total * (self.cfg.target_mult - 1.0)
                self._bankroll += profit
                round_pnl += profit
                self._in_sequence = False
                self._step = 0
                self._seq_drawdown = 0.0
                self._current_total = 0.0
            else:
                loss = self._current_total
                self._bankroll -= loss
                round_pnl -= loss
                self._seq_drawdown += loss
                self._step += 1
                self._current_total = 0.0
                if self._step >= self.cfg.M:
                    self._in_sequence = False
                    self._step = 0
                    self._seq_drawdown = 0.0

        # Settle Secondary Compounding
        if self._sec_active and self._sec_stake > 0:
            if crash >= 2.0:
                self._sec_step += 1
                if self._sec_step >= self.cfg.compound_target_depth:
                    # Final hit
                    chain_profit = (self._sec_stake * 2.0) - self._sec_base_stake
                    self._bankroll += chain_profit
                    round_pnl += chain_profit
                    self._banked_cushion += chain_profit
                    self._sec_active = False
                    self._sec_cooldown = 2  # 2-round market breather
                else:
                    # Intermediate banking
                    profit_slice = self._sec_stake
                    banked = round(profit_slice * self.cfg.compound_retain_frac, 2)
                    reinvested = round(profit_slice - banked, 2)
                    self._bankroll += banked
                    round_pnl += banked
                    self._banked_cushion += banked
                    self._sec_stake = round(self._sec_stake + reinvested, 2)
            else:
                loss = self._sec_stake
                self._bankroll -= loss
                round_pnl -= loss
                self._sec_active = False
                self._sec_cooldown = 3  # 3-round loss cooldown

        return round_pnl
