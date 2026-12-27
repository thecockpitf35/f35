# -*- coding: utf-8 -*-
"""
stake_policy.py — Canonical Whole-KES Floor-Rounding Stake Authority (P0)

Single source of truth for converting any proposed stake (base, combined with
injection, P1, P2, or Turbo) into a final whole-KES integer stake.

Mathematical invariants:
  - 0 <= approved_int <= floor(min(proposed, *limits))
  - Uses Decimal + ROUND_DOWN exclusively (never math.ceil / ROUND_HALF_UP).
  - Never inflates a stake upward to meet a platform minimum.
  - Rejects (returns approved_int=0) non-finite, negative, zero, or below-min values.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Dict, Iterable, Optional, Tuple

WHOLE_KES = Decimal("1")


@dataclass(frozen=True)
class StakeApproval:
    approved_int: int          # 0 means REJECT / NO BET
    approved_decimal: Decimal
    binding_ceiling: Decimal
    reason: str
    binding_limit_name: str = ""

    @property
    def approved(self) -> bool:
        return self.approved_int > 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "approved": self.approved,
            "approved_int": self.approved_int,
            "approved_decimal": str(self.approved_decimal),
            "binding_ceiling": str(self.binding_ceiling),
            "binding_limit_name": self.binding_limit_name,
            "reason": self.reason,
        }


def to_decimal(value: object) -> Optional[Decimal]:
    """Safely parse a value to a finite Decimal; returns None on invalid input."""
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError, AttributeError):
        return None
    return dec if dec.is_finite() else None


def floor_kes_int(value: object, *, minimum_kes: int = 1) -> int:
    """Floor a single numeric stake to whole KES, returning 0 if below minimum or invalid."""
    return finalise_stake_int(value, (), minimum_kes=minimum_kes).approved_int


def finalise_stake_int(
    proposed: object,
    limits: Iterable[object] = (),
    *,
    named_limits: Optional[Dict[str, object]] = None,
    minimum_kes: int = 1,
) -> StakeApproval:
    """
    Centralized Decimal stake approval.

    Invariant:
        0 <= approved_int <= floor(min(proposed, *limits, *named_limits.values()))
    Never rounds up; never returns a stake above any supplied limit.
    """
    prop = to_decimal(proposed)
    if prop is None:
        return StakeApproval(0, Decimal("0"), Decimal("0"), "INVALID_PROPOSED")
    if prop <= 0:
        return StakeApproval(0, Decimal("0"), Decimal("0"), "NON_POSITIVE_PROPOSED")

    try:
        min_req_int = int(minimum_kes)
    except (ValueError, TypeError):
        return StakeApproval(0, Decimal("0"), Decimal("0"), "INVALID_MINIMUM")
    if min_req_int < 1:
        min_req_int = 1
    min_req = Decimal(min_req_int)

    candidates: list[Tuple[str, Decimal]] = [("proposed", prop)]

    for idx, lim in enumerate(limits or ()):
        dec = to_decimal(lim)
        if dec is None:
            return StakeApproval(0, Decimal("0"), Decimal("0"), f"INVALID_LIMIT_{idx}")
        if dec < 0:
            return StakeApproval(0, Decimal("0"), Decimal("0"), f"NEGATIVE_LIMIT_{idx}")
        candidates.append((f"limit_{idx}", dec))

    if named_limits:
        for name, lim in named_limits.items():
            if lim is None:
                continue
            dec = to_decimal(lim)
            if dec is None:
                return StakeApproval(0, Decimal("0"), Decimal("0"), f"INVALID_LIMIT:{name}", name)
            if dec < 0:
                return StakeApproval(0, Decimal("0"), Decimal("0"), f"NEGATIVE_LIMIT:{name}", name)
            candidates.append((str(name), dec))

    binding_name, ceiling = min(candidates, key=lambda item: item[1])
    floored = ceiling.quantize(WHOLE_KES, rounding=ROUND_DOWN)
    stake_int = int(floored)

    if stake_int < min_req_int or floored > ceiling:
        return StakeApproval(
            approved_int=0,
            approved_decimal=Decimal("0"),
            binding_ceiling=ceiling,
            reason=f"BELOW_MIN_OR_CEILING_EXCEEDED(ceiling={ceiling},min={min_req})",
            binding_limit_name=binding_name,
        )

    return StakeApproval(
        approved_int=stake_int,
        approved_decimal=floored,
        binding_ceiling=ceiling,
        reason="APPROVED",
        binding_limit_name=binding_name,
    )


def allocate_combined_with_injection(
    proposed_base: object,
    proposed_injection: object,
    *,
    available_injector_reserve: object,
    limits: Iterable[object] = (),
    named_limits: Optional[Dict[str, object]] = None,
    minimum_kes: int = 1,
) -> Tuple[StakeApproval, int, int]:
    """
    Authorize a base stake plus optional injection as ONE combined whole-KES stake.

    Guarantees:
      - actual_injection_int <= floor(min(proposed_injection, available_injector_reserve))
      - combined_approval.approved_int <= floor(min(base + injection, *limits))
      - actual_base_int + actual_injection_int == combined_approval.approved_int (when approved)
      - Never commits or inflates injection above remaining reserve or CRA/balance ceilings.
    """
    base_dec = to_decimal(proposed_base)
    inj_dec = to_decimal(proposed_injection)
    res_dec = to_decimal(available_injector_reserve)
    if base_dec is None or base_dec <= 0:
        return StakeApproval(0, Decimal("0"), Decimal("0"), "INVALID_OR_ZERO_BASE"), 0, 0
    if inj_dec is None or inj_dec < 0:
        inj_dec = Decimal("0")
    if res_dec is None or res_dec < 0:
        res_dec = Decimal("0")

    capped_inj_dec = min(inj_dec, res_dec).quantize(WHOLE_KES, rounding=ROUND_DOWN)
    capped_inj_int = int(capped_inj_dec)
    base_floor_dec = base_dec.quantize(WHOLE_KES, rounding=ROUND_DOWN)

    # Approve the combined amount against ALL ceilings first
    combined_proposed = base_floor_dec + capped_inj_dec
    approval = finalise_stake_int(
        combined_proposed,
        limits=limits,
        named_limits=named_limits,
        minimum_kes=minimum_kes,
    )
    if not approval.approved:
        return approval, 0, 0

    # Base gets first claim; injection only fills remaining headroom under approval
    actual_base_int = min(int(base_floor_dec), approval.approved_int)
    actual_inj_int = max(0, min(capped_inj_int, approval.approved_int - actual_base_int))
    return approval, actual_base_int, actual_inj_int
