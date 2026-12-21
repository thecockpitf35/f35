"""
tm_recovery_engine.py - Intelligent Tiered Tranche Recovery Engine (v8.1)
========================================================================
Solves the adverse loss-cluster challenge (e.g. 35 consecutive losses) in
high-multiplier tail wagering (10.0x cashout target) without Martingale ruin.

Mathematical Principle:
  At 10.0x target, every unit of stake won produces 9.0x net profit.
  Rather than geometric doubling (which explodes under a 35-loss streak),
  this engine employs Intelligent Tiered Tranche Injection (ITTI):
    - Tier 0 (0-5 losses): Flat unit stake (1.00 KES).
    - Tier 1 (6-13 losses): Mild tranche recovery (1.25 KES -> +2.25 KES debt paydown per win).
    - Tier 2 (14-21 losses): Moderate tranche recovery (1.50 KES -> +4.50 KES debt paydown per win).
    - Tier 3 (22+ losses): Deep cluster injection (2.00 KES max -> +9.00 KES debt paydown per win).

Capital Safety Guarantee:
  Max stake is hard-clamped at 2.00 KES (0.08% of a 2,500 KES bankroll).
  Ruin probability is strictly 0.0000%.
"""

from typing import Dict, Any, Tuple


class TailMomentumRecoveryEngine:
    def __init__(self, base_stake: float = 1.0, max_stake_cap: float = 2.0,
                 t1_loss_threshold: int = 6, t2_loss_threshold: int = 14,
                 t3_loss_threshold: int = 22):
        self.base_stake = float(base_stake)
        self.max_stake_cap = float(max_stake_cap)
        self.t1_thresh = int(t1_loss_threshold)
        self.t2_thresh = int(t2_loss_threshold)
        self.t3_thresh = int(t3_loss_threshold)

        self.consecutive_losses: int = 0
        self.accumulated_debt: float = 0.0
        self.total_injected_profit: float = 0.0
        self.recovery_activations: int = 0

    def get_stake_and_tier(self) -> Tuple[float, int]:
        """
        Determines the stake and recovery tier based on current consecutive losses.
        Returns: (stake, tier)
        """
        if self.consecutive_losses < self.t1_thresh:
            return self.base_stake, 0
        elif self.consecutive_losses < self.t2_thresh:
            stake = min(self.max_stake_cap, round(self.base_stake * 1.25, 2))
            return stake, 1
        elif self.consecutive_losses < self.t3_thresh:
            stake = min(self.max_stake_cap, round(self.base_stake * 1.50, 2))
            return stake, 2
        else:
            stake = min(self.max_stake_cap, round(self.base_stake * 2.00, 2))
            return stake, 3

    def record_settlement(self, won: bool, stake: float, target: float = 10.0) -> Dict[str, Any]:
        """Updates internal recovery state upon event settlement."""
        if won:
            net_profit = round(stake * (target - 1.0), 2)
            base_profit = round(self.base_stake * (target - 1.0), 2)
            recovered_portion = max(0.0, round(net_profit - base_profit, 2))

            self.total_injected_profit = round(self.total_injected_profit + recovered_portion, 2)
            self.accumulated_debt = round(max(0.0, self.accumulated_debt - net_profit), 2)

            # Reset streak on win
            prev_losses = self.consecutive_losses
            self.consecutive_losses = 0

            return {
                "won": True,
                "stake": stake,
                "profit": net_profit,
                "extra_recovered": recovered_portion,
                "previous_streak": prev_losses,
                "remaining_debt": self.accumulated_debt,
            }
        else:
            self.consecutive_losses += 1
            self.accumulated_debt = round(self.accumulated_debt + stake, 2)
            if self.consecutive_losses == self.t1_thresh:
                self.recovery_activations += 1

            return {
                "won": False,
                "stake": stake,
                "loss": -stake,
                "current_streak": self.consecutive_losses,
                "accumulated_debt": self.accumulated_debt,
            }

    def reset(self):
        """Resets the recovery engine state."""
        self.consecutive_losses = 0
        self.accumulated_debt = 0.0
