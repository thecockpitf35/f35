# -*- coding: utf-8 -*-
"""
capital_authorization.py — Unified CapitalAuthorizationService (P0)

Prevents P1, P2, and Injector from independently double-spending the same
available bankroll. All approvals flow through `stake_policy.finalise_stake_int()`
using exact Decimal floor rounding (ROUND_DOWN).
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, Optional

from stake_policy import (
    StakeApproval,
    allocate_combined_with_injection,
    finalise_stake_int,
    to_decimal,
)


class CRADowngradePolicy(str, Enum):
    REDUCE = "REDUCE"
    HALT = "HALT"


@dataclass(frozen=True)
class AuthorizationResult:
    panel_id: str
    approved: bool
    approved_int: int
    actual_base_int: int
    actual_injection_int: int
    binding_ceiling: Decimal
    binding_limit_name: str
    reserved_total_after: Decimal
    available_after: Decimal
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "panel_id": self.panel_id,
            "approved": self.approved,
            "approved_int": self.approved_int,
            "actual_base_int": self.actual_base_int,
            "actual_injection_int": self.actual_injection_int,
            "binding_ceiling": str(self.binding_ceiling),
            "binding_limit_name": self.binding_limit_name,
            "reserved_total_after": str(self.reserved_total_after),
            "available_after": str(self.available_after),
            "reason": self.reason,
        }


class CapitalAuthorizationService:
    """Thread-safe shared capital pool across P1, P2, injector, and unknown orders."""

    def __init__(
        self,
        *,
        reserve_floor_kes: object = Decimal("5.00"),
        minimum_stake_kes: int = 1,
        p2_downgrade_policy: CRADowngradePolicy = CRADowngradePolicy.HALT,
    ):
        self._lock = threading.RLock()
        self.reserve_floor = to_decimal(reserve_floor_kes) or Decimal("5.00")
        self.minimum_stake_kes = max(1, int(minimum_stake_kes))
        self.p2_downgrade_policy = p2_downgrade_policy
        self._reservations: Dict[str, Decimal] = {}

    @property
    def total_reserved(self) -> Decimal:
        with self._lock:
            return sum(self._reservations.values(), Decimal("0"))

    def available_capital(self, authoritative_balance: object) -> Decimal:
        bal = to_decimal(authoritative_balance) or Decimal("0")
        return max(Decimal("0"), bal - self.reserve_floor - self.total_reserved)

    def authorize_panel(
        self,
        *,
        reservation_id: str,
        panel_id: str,
        proposed_base: object,
        authoritative_balance: object,
        proposed_injection: object = 0,
        injector_reserve_available: object = 0,
        cra_max_stake: Optional[object] = None,
        cra_blocked: bool = False,
        cra_downgraded: bool = False,
        panel_allocation_cap: Optional[object] = None,
        commit_reservation: bool = True,
    ) -> AuthorizationResult:
        """
        Authorize a P1 or P2 wager through the single canonical floor-rounding policy.
        """
        with self._lock:
            avail_before = self.available_capital(authoritative_balance)
            if cra_blocked:
                return AuthorizationResult(
                    panel_id=panel_id, approved=False, approved_int=0,
                    actual_base_int=0, actual_injection_int=0,
                    binding_ceiling=Decimal("0"), binding_limit_name="cra_blocked",
                    reserved_total_after=self.total_reserved, available_after=avail_before,
                    reason="CRA_BLOCKED",
                )

            if str(panel_id).upper() == "P2" and cra_downgraded and self.p2_downgrade_policy == CRADowngradePolicy.HALT:
                return AuthorizationResult(
                    panel_id=panel_id, approved=False, approved_int=0,
                    actual_base_int=0, actual_injection_int=0,
                    binding_ceiling=Decimal("0"), binding_limit_name="cra_downgrade_halt",
                    reserved_total_after=self.total_reserved, available_after=avail_before,
                    reason="P2_HALTED_ON_CRA_DOWNGRADE",
                )

            named_limits: Dict[str, object] = {
                "available_capital": avail_before,
            }
            if cra_max_stake is not None:
                named_limits["cra_max_stake"] = cra_max_stake
            if panel_allocation_cap is not None:
                named_limits["panel_allocation_cap"] = panel_allocation_cap

            inj_dec = to_decimal(proposed_injection) or Decimal("0")
            if inj_dec > 0:
                approval, actual_base, actual_inj = allocate_combined_with_injection(
                    proposed_base=proposed_base,
                    proposed_injection=inj_dec,
                    available_injector_reserve=injector_reserve_available,
                    named_limits=named_limits,
                    minimum_kes=self.minimum_stake_kes,
                )
            else:
                approval = finalise_stake_int(
                    proposed_base,
                    named_limits=named_limits,
                    minimum_kes=self.minimum_stake_kes,
                )
                actual_base = approval.approved_int
                actual_inj = 0

            if not approval.approved:
                return AuthorizationResult(
                    panel_id=panel_id, approved=False, approved_int=0,
                    actual_base_int=0, actual_injection_int=0,
                    binding_ceiling=approval.binding_ceiling,
                    binding_limit_name=approval.binding_limit_name,
                    reserved_total_after=self.total_reserved,
                    available_after=avail_before,
                    reason=approval.reason,
                )

            if commit_reservation:
                self._reservations[reservation_id] = Decimal(approval.approved_int)

            avail_after = self.available_capital(authoritative_balance)
            return AuthorizationResult(
                panel_id=panel_id, approved=True,
                approved_int=approval.approved_int,
                actual_base_int=actual_base,
                actual_injection_int=actual_inj,
                binding_ceiling=approval.binding_ceiling,
                binding_limit_name=approval.binding_limit_name,
                reserved_total_after=self.total_reserved,
                available_after=avail_after,
                reason="APPROVED",
            )

    def release(self, reservation_id: str) -> Decimal:
        with self._lock:
            return self._reservations.pop(reservation_id, Decimal("0"))

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "reserve_floor": str(self.reserve_floor),
                "total_reserved": str(self.total_reserved),
                "reservations": {k: str(v) for k, v in self._reservations.items()},
                "p2_downgrade_policy": self.p2_downgrade_policy.value,
            }
