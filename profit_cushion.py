# -*- coding: utf-8 -*-
"""
=============================================================================
PROFIT CUSHION VAULT
=============================================================================
Segregated, monotonic capital vault. Banks a fixed portion of realized
profits from both Primary Panel Martingale wins and Secondary Panel
compounding chains. This profit cushion serves as an untouchable reserve.
"""
from __future__ import annotations
import os
import json
import time
import logging
import threading
from dataclasses import dataclass, asdict
from typing import Optional

logger = logging.getLogger("ProfitCushion")
_vault_lock = threading.Lock()


@dataclass
class CushionSnapshot:
    balance: float = 0.0
    total_banked: float = 0.0
    banked_this_session: float = 0.0
    last_bank_ts: float = 0.0
    n_banks: int = 0


class ProfitCushion:
    """
    Dedicated capital accumulation vault.
    """

    def __init__(
        self,
        state_path: str = "profit_cushion.json",
        primary_bank_fraction: float = 0.35,
        secondary_bank_fraction: float = 0.50,
        min_bank_amount: float = 1.0,
    ):
        self.state_path = state_path
        self.primary_bank_fraction = primary_bank_fraction
        self.secondary_bank_fraction = secondary_bank_fraction
        self.min_bank_amount = min_bank_amount
        self._snap = CushionSnapshot()
        self._load()

    def bank_primary(self, sequence_profit: float) -> float:
        return self._bank(sequence_profit, self.primary_bank_fraction, "Primary Martingale")

    def bank_secondary(self, compound_profit: float) -> float:
        return self._bank(compound_profit, self.secondary_bank_fraction, "Secondary Compound")

    def _bank(self, profit: float, fraction: float, source: str) -> float:
        if profit <= 0:
            return 0.0
        amount = round(profit * fraction, 2)
        if amount < self.min_bank_amount:
            return 0.0

        with _vault_lock:
            self._snap.balance = round(self._snap.balance + amount, 2)
            self._snap.total_banked = round(self._snap.total_banked + amount, 2)
            self._snap.banked_this_session = round(self._snap.banked_this_session + amount, 2)
            self._snap.last_bank_ts = time.time()
            self._snap.n_banks += 1
            self._save()

        logger.info(
            f"🏦 [ProfitCushion] Banked +{amount:.2f} KES from {source} "
            f"(Total Cushion Vault: {self._snap.balance:.2f} KES, n={self._snap.n_banks})"
        )
        return amount

    @property
    def balance(self) -> float:
        return self._snap.balance

    @property
    def total_banked(self) -> float:
        return self._snap.total_banked

    @property
    def n_banks(self) -> int:
        return self._snap.n_banks

    def _save(self) -> None:
        tmp = f"{self.state_path}.{os.getpid()}_{time.time_ns()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(asdict(self._snap), f, indent=2)
            os.replace(tmp, self.state_path)
        except Exception as e:
            logger.error(f"ProfitCushion save failed: {e}")
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass

    def _load(self) -> None:
        if not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._snap = CushionSnapshot(**data)
            logger.info(
                f"🏦 [ProfitCushion] Vault restored: balance={self._snap.balance:.2f} KES, "
                f"total_banked={self._snap.total_banked:.2f} KES"
            )
        except Exception as e:
            logger.error(f"ProfitCushion load failed: {e}")
