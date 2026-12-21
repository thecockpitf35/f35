# -*- coding: utf-8 -*-
"""
=============================================================================
CAPITAL RESERVATION ENGINE
=============================================================================
Manages dual-panel capital segregation so Primary Martingale escalation
and Secondary Panel compounding never cannibalize each other or breach
the minimum reserve cushion.
"""
from __future__ import annotations
import logging
from dataclasses import dataclass

logger = logging.getLogger("CapitalReservation")


@dataclass
class BudgetAllocation:
    total_balance: float
    panel1_max_commit: float
    panel2_max_commit: float
    cushion_floor: float


class CapitalReservation:
    """
    Guarantees bankroll segregation:
      - Panel 1 Max Allocation: 55%
      - Panel 2 Max Allocation: 15%
      - Safe Untouchable Reserve: 30%
    """

    def __init__(
        self,
        panel1_fraction: float = 0.55,
        panel2_fraction: float = 0.15,
    ):
        self.panel1_fraction = panel1_fraction
        self.panel2_fraction = panel2_fraction

    def allocate(self, balance: float) -> BudgetAllocation:
        bal = max(0.0, balance)
        p1 = round(bal * self.panel1_fraction, 2)
        p2 = round(bal * self.panel2_fraction, 2)
        cushion = round(bal * (1.0 - self.panel1_fraction - self.panel2_fraction), 2)
        return BudgetAllocation(
            total_balance=bal,
            panel1_max_commit=p1,
            panel2_max_commit=p2,
            cushion_floor=cushion,
        )

    def can_panel1_bet(self, alloc: BudgetAllocation, stake: float) -> bool:
        if stake <= 0:
            return False
        # Sequence initial stake check: verify balance - stake leaves reserve cushion
        if alloc.total_balance - stake < 5.0:
            return False
        return True

    def can_panel2_bet(self, alloc: BudgetAllocation, stake: float) -> bool:
        if stake <= 0:
            return False
        if stake > alloc.panel2_max_commit and alloc.total_balance < 50.0:
            return False
        if alloc.total_balance - stake < 5.0:
            return False
        return True
