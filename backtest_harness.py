# -*- coding: utf-8 -*-
"""
=============================================================================
DETERMINISTIC BACKTEST HARNESS
=============================================================================
A replay engine for Aviator trading and betting strategies.
Ensures fair, identical market replay across different strategies and parameters.
"""
from __future__ import annotations
import math
import statistics
import logging
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Protocol, Iterable

logger = logging.getLogger("BacktestHarness")


@dataclass
class Decision:
    """What the strategy decides to execute for this round."""
    panel: int           # 1 or 2
    action: str          # "BET" or "SKIP"
    stake: float
    target: float        # cashout multiplier


@dataclass
class RoundResult:
    round_no: int
    crash: float
    decisions: List[Decision] = field(default_factory=list)
    pnl: float = 0.0
    bankroll_after: float = 0.0


@dataclass
class BacktestReport:
    strategy_name: str
    n_rounds: int
    starting_bankroll: float
    ending_bankroll: float
    total_pnl: float
    total_pnl_pct: float
    n_bets: int
    n_wins: int
    win_rate: float
    avg_win: float
    avg_loss: float
    profit_factor: float
    max_drawdown: float
    max_drawdown_pct: float
    sharpe: float
    sortino: float
    calmar: float
    longest_losing_streak: int
    equity_curve: List[float]
    round_results: List[RoundResult]

    def summary(self) -> str:
        return (
            f"\n{'='*70}\n"
            f"Strategy: {self.strategy_name}\n"
            f"{'-'*70}\n"
            f"  Rounds:              {self.n_rounds}\n"
            f"  Starting bankroll:   {self.starting_bankroll:.2f} KES\n"
            f"  Ending bankroll:     {self.ending_bankroll:.2f} KES\n"
            f"  Total PnL:           {self.total_pnl:+.2f} KES ({self.total_pnl_pct:+.2f}%)\n"
            f"  Bets placed:         {self.n_bets}\n"
            f"  Wins / Losses:       {self.n_wins} / {self.n_bets - self.n_wins}\n"
            f"  Win rate:            {self.win_rate*100:.1f}%\n"
            f"  Avg win / Avg loss:  {self.avg_win:+.2f} / {self.avg_loss:+.2f} KES\n"
            f"  Profit factor:       {self.profit_factor:.3f}\n"
            f"  Max drawdown:        {self.max_drawdown:.2f} KES ({self.max_drawdown_pct:.1f}%)\n"
            f"  Longest losing run:  {self.longest_losing_streak}\n"
            f"  Sharpe (per round):  {self.sharpe:.4f}\n"
            f"  Sortino (per round): {self.sortino:.4f}\n"
            f"  Calmar:              {self.calmar:.3f}\n"
            f"{'='*70}\n"
        )


class Strategy(Protocol):
    name: str
    def reset(self, bankroll: float) -> None: ...
    def decide(self, round_no: int, history: List[float]) -> List[Decision]: ...
    def settle(self, crash: float, round_no: int) -> float: ...
    def bankroll(self) -> float: ...


class BacktestHarness:
    def __init__(
        self,
        crashes: List[float],
        starting_bankroll: float = 5000.0,
        stop_on_bust: bool = True,
    ):
        self.crashes = crashes
        self.starting_bankroll = starting_bankroll
        self.stop_on_bust = stop_on_bust

    def run(self, strategy: Strategy) -> BacktestReport:
        strategy.reset(self.starting_bankroll)
        equity: List[float] = []
        results: List[RoundResult] = []

        n_bets = 0
        n_wins = 0
        wins_sum = 0.0
        losses_sum = 0.0
        pnl_series: List[float] = []
        longest_losing = 0
        current_losing = 0

        for i, crash in enumerate(self.crashes):
            round_no = i + 1
            history = self.crashes[:i]

            decisions = strategy.decide(round_no, history) or []
            round_pnl = strategy.settle(crash, round_no)
            pnl_series.append(round_pnl)

            for d in decisions:
                if d.action == "BET" and d.stake > 0:
                    n_bets += 1
                    if crash >= d.target:
                        n_wins += 1
                        wins_sum += d.stake * (d.target - 1.0)
                        current_losing = 0
                    else:
                        losses_sum += d.stake
                        current_losing += 1
                        longest_losing = max(longest_losing, current_losing)

            bal = strategy.bankroll()
            equity.append(bal)
            results.append(RoundResult(round_no, crash, decisions, round_pnl, bal))

            if self.stop_on_bust and bal <= 0.0:
                logger.warning(f"Strategy {strategy.name} busted at round {round_no}")
                break

        ending = equity[-1] if equity else self.starting_bankroll
        total_pnl = ending - self.starting_bankroll
        total_pnl_pct = (total_pnl / self.starting_bankroll) * 100.0

        win_rate = n_wins / n_bets if n_bets else 0.0
        avg_win = wins_sum / n_wins if n_wins else 0.0
        avg_loss = losses_sum / (n_bets - n_wins) if n_bets > n_wins else 0.0
        profit_factor = wins_sum / losses_sum if losses_sum > 0 else float("inf")

        # Max drawdown
        peak = -float("inf")
        max_dd = 0.0
        for v in equity:
            peak = max(peak, v)
            dd = peak - v
            max_dd = max(max_dd, dd)
        max_dd_pct = (max_dd / peak * 100.0) if peak > 0 else 0.0

        # Sharpe / Sortino per round
        if len(pnl_series) > 1:
            mean_r = statistics.mean(pnl_series)
            std_r = statistics.stdev(pnl_series) if len(pnl_series) > 1 else 0.0
            sharpe = (mean_r / std_r) if std_r > 0 else 0.0
            downs = [p for p in pnl_series if p < 0]
            if downs:
                down_std = statistics.stdev(downs) if len(downs) > 1 else 0.0
                sortino = (mean_r / down_std) if down_std > 0 else 0.0
            else:
                sortino = float("inf")
        else:
            sharpe = sortino = 0.0

        calmar = (total_pnl / max_dd) if max_dd > 0 else float("inf")

        return BacktestReport(
            strategy_name=strategy.name,
            n_rounds=len(results),
            starting_bankroll=self.starting_bankroll,
            ending_bankroll=ending,
            total_pnl=total_pnl,
            total_pnl_pct=total_pnl_pct,
            n_bets=n_bets,
            n_wins=n_wins,
            win_rate=win_rate,
            avg_win=avg_win,
            avg_loss=avg_loss,
            profit_factor=profit_factor,
            max_drawdown=max_dd,
            max_drawdown_pct=max_dd_pct,
            sharpe=sharpe,
            sortino=sortino,
            calmar=calmar,
            longest_losing_streak=longest_losing,
            equity_curve=equity,
            round_results=results,
        )
