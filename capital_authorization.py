# -*- coding: utf-8 -*-
"""
capital_authorization.py — Unified CapitalAuthorizationService (P0)

Prevents P1, P2, and Injector from independently double-spending the same
available bankroll. All approvals flow through `stake_policy.finalise_stake_int()`
using exact Decimal floor rounding (ROUND_DOWN).
"""
from __future__ import annotations

import json
import os
import threading
import time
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
    reservation_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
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
    """Thread-safe, durable shared capital pool across P1, P2, injector, and unknown orders."""

    def __init__(
        self,
        *,
        reserve_floor_kes: object = Decimal("5.00"),
        minimum_stake_kes: int = 1,
        p2_downgrade_policy: CRADowngradePolicy = CRADowngradePolicy.HALT,
        state_path: Optional[str] = None,
    ):
        self._lock = threading.RLock()
        self.reserve_floor = to_decimal(reserve_floor_kes) or Decimal("5.00")
        self.minimum_stake_kes = max(1, int(minimum_stake_kes))
        self.p2_downgrade_policy = p2_downgrade_policy
        self.state_path = state_path
        self._reservations: Dict[str, Decimal] = {}
        self._reservation_meta: Dict[str, Dict[str, Any]] = {}
        if self.state_path and os.path.exists(self.state_path):
            self._load()

    @property
    def total_reserved(self) -> Decimal:
        with self._lock:
            return sum(self._reservations.values(), Decimal("0"))

    def reserved_excluding(self, panel_id: Optional[str] = None, reservation_id: Optional[str] = None) -> Decimal:
        with self._lock:
            total = Decimal("0")
            pid = str(panel_id).upper() if panel_id else None
            for rid, amt in self._reservations.items():
                if reservation_id and rid == reservation_id:
                    continue
                if pid and str(self._reservation_meta.get(rid, {}).get("panel_id", "")).upper() == pid:
                    continue
                total += amt
            return total

    def has_reservation(self, reservation_id: str) -> bool:
        with self._lock:
            return reservation_id in self._reservations

    def get_reservation(self, reservation_id: str) -> Optional[Decimal]:
        with self._lock:
            return self._reservations.get(reservation_id)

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
        raise_on_duplicate: bool = False,
    ) -> AuthorizationResult:
        """
        Authorize a P1 or P2 wager through the single canonical floor-rounding policy.
        Never silently overwrites an existing active reservation_id.
        """
        with self._lock:
            avail_before = self.available_capital(authoritative_balance)
            rid = str(reservation_id or "").strip()
            if not rid:
                return AuthorizationResult(
                    panel_id=panel_id, approved=False, approved_int=0,
                    actual_base_int=0, actual_injection_int=0,
                    binding_ceiling=Decimal("0"), binding_limit_name="invalid_reservation_id",
                    reserved_total_after=self.total_reserved, available_after=avail_before,
                    reason="INVALID_RESERVATION_ID", reservation_id=rid,
                )

            if commit_reservation and rid in self._reservations:
                existing_amt = self._reservations[rid]
                if raise_on_duplicate:
                    raise ValueError(f"Duplicate active reservation_id={rid!r} (existing={existing_amt})")
                return AuthorizationResult(
                    panel_id=panel_id, approved=False, approved_int=0,
                    actual_base_int=0, actual_injection_int=0,
                    binding_ceiling=Decimal("0"), binding_limit_name="duplicate_reservation_id",
                    reserved_total_after=self.total_reserved, available_after=avail_before,
                    reason=f"DUPLICATE_RESERVATION_ID(existing={existing_amt})",
                    reservation_id=rid,
                )

            if cra_blocked:
                return AuthorizationResult(
                    panel_id=panel_id, approved=False, approved_int=0,
                    actual_base_int=0, actual_injection_int=0,
                    binding_ceiling=Decimal("0"), binding_limit_name="cra_blocked",
                    reserved_total_after=self.total_reserved, available_after=avail_before,
                    reason="CRA_BLOCKED", reservation_id=rid,
                )

            if str(panel_id).upper() == "P2" and cra_downgraded and self.p2_downgrade_policy == CRADowngradePolicy.HALT:
                return AuthorizationResult(
                    panel_id=panel_id, approved=False, approved_int=0,
                    actual_base_int=0, actual_injection_int=0,
                    binding_ceiling=Decimal("0"), binding_limit_name="cra_downgrade_halt",
                    reserved_total_after=self.total_reserved, available_after=avail_before,
                    reason="P2_HALTED_ON_CRA_DOWNGRADE", reservation_id=rid,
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
                    reservation_id=rid,
                )

            if commit_reservation:
                self._reservations[rid] = Decimal(approval.approved_int)
                self._reservation_meta[rid] = {
                    "panel_id": str(panel_id).upper(),
                    "base_int": int(actual_base),
                    "injection_int": int(actual_inj),
                    "state": "RESERVED",
                    "created_at": time.time(),
                    "updated_at": time.time(),
                }
                self._save()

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
                reservation_id=rid,
            )

    def mark_unknown(self, reservation_id: str, note: str = "") -> bool:
        """Retain reservation locked on UNKNOWN order outcome until reconciled."""
        with self._lock:
            if reservation_id not in self._reservations:
                return False
            meta = self._reservation_meta.setdefault(reservation_id, {})
            meta["state"] = "UNKNOWN"
            meta["note"] = str(note or "")
            meta["updated_at"] = time.time()
            self._save()
            return True

    def reconcile_reservation(
        self,
        reservation_id: str,
        *,
        actual_amount_int: Optional[int] = None,
        actual_injection_int: Optional[int] = None,
        release_if_zero: bool = True,
        note: str = "",
    ) -> Decimal:
        """Adjust an existing reservation to match a confirmed physical fill."""
        with self._lock:
            if reservation_id not in self._reservations:
                return Decimal("0")
            if actual_amount_int is not None:
                amt = max(Decimal("0"), Decimal(int(actual_amount_int)))
                if amt == 0 and release_if_zero:
                    return self.release(reservation_id)
                self._reservations[reservation_id] = amt
            meta = self._reservation_meta.setdefault(reservation_id, {})
            if actual_injection_int is not None:
                meta["injection_int"] = max(0, int(actual_injection_int))
            meta["state"] = "RECONCILED"
            if note:
                meta["note"] = str(note)
            meta["updated_at"] = time.time()
            self._save()
            return self._reservations[reservation_id]

    def release(self, reservation_id: str) -> Decimal:
        with self._lock:
            amt = self._reservations.pop(reservation_id, Decimal("0"))
            existed = self._reservation_meta.pop(reservation_id, None) is not None
            if amt != 0 or existed:
                self._save()
            return amt

    def list_reservations(self, *, panel_id: Optional[str] = None, state: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            out: Dict[str, Dict[str, Any]] = {}
            pid = str(panel_id).upper() if panel_id else None
            st = str(state).upper() if state else None
            for rid, amt in self._reservations.items():
                meta = dict(self._reservation_meta.get(rid, {}))
                if pid and str(meta.get("panel_id", "")).upper() != pid:
                    continue
                if st and str(meta.get("state", "")).upper() != st:
                    continue
                meta["amount"] = str(amt)
                out[rid] = meta
            return out

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "reserve_floor": str(self.reserve_floor),
                "total_reserved": str(self.total_reserved),
                "reservations": {k: str(v) for k, v in self._reservations.items()},
                "reservation_meta": {k: dict(v) for k, v in self._reservation_meta.items()},
                "p2_downgrade_policy": self.p2_downgrade_policy.value,
                "state_path": self.state_path,
            }

    def _save(self) -> None:
        if not self.state_path:
            return
        payload = {
            "reserve_floor": str(self.reserve_floor),
            "p2_downgrade_policy": self.p2_downgrade_policy.value,
            "reservations": {k: str(v) for k, v in self._reservations.items()},
            "reservation_meta": self._reservation_meta,
            "updated_at": time.time(),
        }
        tmp = f"{self.state_path}.tmp"
        parent = os.path.dirname(os.path.abspath(self.state_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, self.state_path)

    def _load(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        raw_res = data.get("reservations", {})
        if isinstance(raw_res, dict):
            for rid, amt in raw_res.items():
                d = to_decimal(amt)
                if d is not None and d > 0:
                    self._reservations[str(rid)] = d
        raw_meta = data.get("reservation_meta", {})
        if isinstance(raw_meta, dict):
            for rid, meta in raw_meta.items():
                if str(rid) in self._reservations and isinstance(meta, dict):
                    self._reservation_meta[str(rid)] = dict(meta)

