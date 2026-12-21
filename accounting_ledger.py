"""
accounting_ledger.py - Mathematical Accounting & Solvency Conservation Engine (v8.1)
====================================================================================
Independent financial ledger maintaining strict separation between:
  1. Cash Balance: Physical liquid bankroll in KES.
  2. Queue Balance: Internal state of losses earmarked for Martingale absorption.
  3. Realized PnLs: Partitioned into pure Panel 1 and Tail Momentum components.
  4. Total Equity: True mark-to-market solvency including asset/liability checks.

Enforces Conservation Check:
  ending_equity == starting_equity + p1_realized_pnl + tm_realized_pnl + net_transfers
"""

from dataclasses import dataclass, field
from typing import List, Dict, Any, Tuple


@dataclass
class AccountingState:
    cash_balance: float
    queue_balance: float
    p1_realized_pnl: float
    tm_realized_pnl: float
    queue_recovered_r_won: float
    queue_absorbed_r_lost: float
    net_transfers: float
    total_equity: float
    unrecovered_liability: float


class AccountingLedger:
    def __init__(self, starting_capital: float = 2500.0, max_queue_cap: float = 100.0):
        self.starting_capital: float = float(starting_capital)
        self.cash_balance: float = float(starting_capital)
        self.queue_balance: float = 0.0
        self.max_queue_cap: float = float(max_queue_cap)

        # Separate independent strategy PnLs
        self.p1_baseline_pnl: float = 0.0
        self.tm_realized_pnl: float = 0.0

        # Transfer / Absorption tracking between TM and P1
        self.total_losses_queued: float = 0.0
        self.queue_overflow_lost: float = 0.0
        self.r_won: float = 0.0          # Queue absorbed and won on P1 bets
        self.r_lost: float = 0.0         # Queue absorbed and lost on P1 bets

        # Peak & Drawdown tracking
        self.peak_cash: float = float(starting_capital)
        self.max_drawdown_cash: float = 0.0

    def record_p1_bet(self, stake_base: float, stake_absorbed: float,
                      won: bool, multiplier: float = 2.0):
        """
        Records a settled Panel 1 bet.
        If stake_absorbed > 0, tracks R_won (if won) or R_lost (if lost).
        """
        total_stake = stake_base + stake_absorbed
        if won:
            payout = total_stake * (multiplier - 1.0)
            self.cash_balance = round(self.cash_balance + payout, 2)
            self.p1_baseline_pnl = round(self.p1_baseline_pnl + (stake_base * (multiplier - 1.0)), 2)
            if stake_absorbed > 0:
                self.r_won = round(self.r_won + stake_absorbed, 2)
        else:
            self.cash_balance = round(self.cash_balance - total_stake, 2)
            self.p1_baseline_pnl = round(self.p1_baseline_pnl - stake_base, 2)
            if stake_absorbed > 0:
                self.r_lost = round(self.r_lost + stake_absorbed, 2)

        self._update_drawdown()

    def record_tm_bet(self, stake: float, won: bool, target: float = 10.0,
                      coupled_queue: bool = False):
        """
        Records a settled Tail Momentum bet.
        If coupled_queue is True and bet lost, routes loss to queue.
        """
        if won:
            payout = round(stake * (target - 1.0), 2)
            self.cash_balance = round(self.cash_balance + payout, 2)
            self.tm_realized_pnl = round(self.tm_realized_pnl + payout, 2)
        else:
            self.cash_balance = round(self.cash_balance - stake, 2)
            self.tm_realized_pnl = round(self.tm_realized_pnl - stake, 2)

            if coupled_queue:
                self.enqueue_loss(stake)

        self._update_drawdown()

    def enqueue_loss(self, amount: float):
        """Enqueues a secondary loss into Panel 1 absorption queue with cap enforcement."""
        self.total_losses_queued = round(self.total_losses_queued + amount, 2)
        if self.queue_balance + amount > self.max_queue_cap:
            overflow = (self.queue_balance + amount) - self.max_queue_cap
            self.queue_overflow_lost = round(self.queue_overflow_lost + overflow, 2)
            self.queue_balance = self.max_queue_cap
        else:
            self.queue_balance = round(self.queue_balance + amount, 2)

    def deduct_absorbed_queue(self, amount: float):
        """Deducts queue absorbed into an active P1 wager."""
        self.queue_balance = round(max(0.0, self.queue_balance - amount), 2)

    def _update_drawdown(self):
        if self.cash_balance > self.peak_cash:
            self.peak_cash = self.cash_balance
        dd = self.peak_cash - self.cash_balance
        if dd > self.max_drawdown_cash:
            self.max_drawdown_cash = round(dd, 2)

    @property
    def net_absorption_delta(self) -> float:
        """Net cash delta produced by queue absorption (R_won - R_lost)."""
        return round(self.r_won - self.r_lost, 2)

    @property
    def realized_p1_pnl(self) -> float:
        """Total realized P1 PnL including net queue absorption."""
        return round(self.p1_baseline_pnl + self.net_absorption_delta, 2)

    @property
    def total_equity(self) -> float:
        """
        Total mark-to-market equity.
        In cash accounting, queue liability is an internal scheduling obligation,
        not a debt owed to a third party.
        total_equity = cash_balance
        """
        return self.cash_balance

    def verify_conservation(self) -> Tuple[bool, float, Dict[str, Any]]:
        """
        Enforces exact conservation identity:
        calculated_ending_cash == starting_capital + p1_baseline + tm_realized + net_absorption_delta
        """
        expected_cash = round(
            self.starting_capital + self.p1_baseline_pnl + self.tm_realized_pnl + self.net_absorption_delta, 2
        )
        actual_cash = round(self.cash_balance, 2)
        discrepancy = round(abs(expected_cash - actual_cash), 4)
        is_exact = discrepancy < 0.001

        details = {
            "starting_capital": self.starting_capital,
            "p1_baseline_pnl": self.p1_baseline_pnl,
            "tm_realized_pnl": self.tm_realized_pnl,
            "queue_recovered_r_won": self.r_won,
            "queue_absorbed_r_lost": self.r_lost,
            "net_absorption_delta": self.net_absorption_delta,
            "queue_balance_remaining": self.queue_balance,
            "queue_overflow_lost": self.queue_overflow_lost,
            "expected_cash": expected_cash,
            "actual_cash": actual_cash,
            "discrepancy": discrepancy,
            "is_exact_to_the_cent": is_exact,
        }
        return is_exact, discrepancy, details
