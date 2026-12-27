# -*- coding: utf-8 -*-
"""
execution_adapter.py — Exact DOM Stake Verification & Reconciliation-First Adapter (P0)

Fixes:
  1. Replaces permissive `clean_num > stake_int * 1.5` check (and silent parse
     swallowing) with strict exact numeric equality (`verify_exact_dom_stake`).
     Rejects BOTH underfills and overfills as well as missing/unparseable values.
  2. Provides a reconciliation-first order state machine:
     IDLE -> PREPARED -> SUBMITTING -> ACCEPTED / UNKNOWN / REJECTED -> SETTLED -> RECONCILED
     Forbids blind re-clicking after an uncertain placement (`UNKNOWN`).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Dict, Optional, Tuple


class OrderState(str, Enum):
    IDLE = "IDLE"
    PREPARED = "PREPARED"
    SUBMITTING = "SUBMITTING"
    ACCEPTED = "ACCEPTED"
    UNKNOWN = "UNKNOWN"
    REJECTED = "REJECTED"
    SETTLED = "SETTLED"
    RECONCILED = "RECONCILED"


_NUM_RE = re.compile(r"^\d+(?:\.\d+)?$")


def verify_exact_dom_stake(
    dom_text: object,
    approved_stake_int: int,
) -> Tuple[bool, Optional[Decimal], str]:
    """
    Strictly verify that the DOM stake input value equals `approved_stake_int`.

    Accepts: "10", "10.0", "10.00", " 10 KES ", "1,000" (for 1000).
    Rejects: "", None, "abc", "9", "10.50", "11", "14", "-10", "10 20".
    """
    if approved_stake_int <= 0:
        return False, None, "INVALID_APPROVED_STAKE"
    if dom_text is None:
        return False, None, "DOM_READBACK_MISSING"
    raw = str(dom_text).strip()
    if not raw:
        return False, None, "DOM_READBACK_EMPTY"

    # Strip trailing/leading currency label (e.g. "KES") and thousands commas ONLY
    cleaned = re.sub(r"(?i)\bkes\b", "", raw).replace(",", "").strip()
    if not _NUM_RE.match(cleaned):
        return False, None, f"DOM_READBACK_UNPARSEABLE({raw!r})"

    try:
        parsed = Decimal(cleaned)
    except InvalidOperation:
        return False, None, f"DOM_READBACK_DECIMAL_ERROR({raw!r})"

    if not parsed.is_finite():
        return False, None, f"DOM_READBACK_NON_FINITE({raw!r})"

    expected = Decimal(int(approved_stake_int))
    if parsed != expected:
        kind = "UNDERFILL" if parsed < expected else "OVERFILL"
        return False, parsed, f"DOM_STAKE_{kind}(got={parsed},expected={expected})"

    return True, parsed, "EXACT_MATCH"


@dataclass
class OrderRecord:
    order_id: str
    panel_id: str
    round_id: int
    approved_stake_int: int
    state: OrderState = OrderState.IDLE
    dom_readback: str = ""
    reason: str = ""
    click_count: int = 0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


class ExecutionAdapter:
    """Reconciliation-first execution state machine preventing blind duplicate clicks."""

    def __init__(self) -> None:
        self._orders: Dict[str, OrderRecord] = {}
        self._active_by_panel: Dict[str, str] = {}

    def can_prepare(self, panel_id: str) -> Tuple[bool, str]:
        active_id = self._active_by_panel.get(panel_id)
        if not active_id:
            return True, "OK"
        rec = self._orders.get(active_id)
        if rec is None:
            self._active_by_panel.pop(panel_id, None)
            return True, "OK"
        if rec.state == OrderState.UNKNOWN:
            return False, f"PANEL_BLOCKED_UNKNOWN_ORDER({rec.order_id})"
        if rec.state in (OrderState.PREPARED, OrderState.SUBMITTING, OrderState.ACCEPTED):
            return False, f"PANEL_ORDER_IN_FLIGHT({rec.order_id}:{rec.state.value})"
        return True, "OK"

    def prepare(self, order_id: str, panel_id: str, round_id: int, approved_stake_int: int) -> OrderRecord:
        ok, why = self.can_prepare(panel_id)
        if not ok:
            raise RuntimeError(why)
        if approved_stake_int <= 0:
            raise ValueError(f"approved_stake_int must be > 0, got {approved_stake_int}")
        rec = OrderRecord(
            order_id=order_id,
            panel_id=panel_id,
            round_id=int(round_id),
            approved_stake_int=int(approved_stake_int),
            state=OrderState.PREPARED,
        )
        self._orders[order_id] = rec
        self._active_by_panel[panel_id] = order_id
        return rec

    def verify_and_begin_submit(self, order_id: str, dom_text: object) -> Tuple[bool, str]:
        rec = self._orders[order_id]
        rec.dom_readback = "" if dom_text is None else str(dom_text)
        ok, _val, reason = verify_exact_dom_stake(dom_text, rec.approved_stake_int)
        rec.updated_at = time.time()
        if not ok:
            rec.state = OrderState.REJECTED
            rec.reason = reason
            self._active_by_panel.pop(rec.panel_id, None)
            return False, reason
        rec.state = OrderState.SUBMITTING
        rec.click_count += 1
        rec.reason = "EXACT_MATCH_SUBMITTING"
        return True, "SUBMITTING"

    def can_retry_click(self, order_id: str, button_state_after_poll: str) -> Tuple[bool, str]:
        """
        Never blindly click again on uncertain/ambiguous states!
        Only explicitly confirmed non-transitioning BET state *with* reconciliation
        may justify operator review; UNKNOWN always blocks duplicate clicks.
        """
        rec = self._orders.get(order_id)
        if rec is None:
            return False, "ORDER_NOT_FOUND"
        if rec.state == OrderState.UNKNOWN:
            return False, "UNKNOWN_ORDER_REQUIRES_RECONCILE"
        if rec.click_count >= 1:
            return False, f"BLIND_RETRY_FORBIDDEN(state={button_state_after_poll})"
        return True, "OK"

    def mark_outcome(self, order_id: str, state: OrderState, reason: str = "") -> OrderRecord:
        rec = self._orders[order_id]
        rec.state = state
        rec.reason = str(reason or "")
        rec.updated_at = time.time()
        if state in (OrderState.REJECTED, OrderState.SETTLED, OrderState.RECONCILED):
            if self._active_by_panel.get(rec.panel_id) == order_id:
                self._active_by_panel.pop(rec.panel_id, None)
        return rec

    def reconcile_unknown(self, order_id: str, *, order_was_accepted: bool, reason: str = "") -> OrderRecord:
        rec = self._orders[order_id]
        if rec.state != OrderState.UNKNOWN:
            return rec
        target = OrderState.ACCEPTED if order_was_accepted else OrderState.REJECTED
        return self.mark_outcome(order_id, target, reason or f"reconciled_{target.value.lower()}")

    def get_order(self, order_id: str) -> Optional[OrderRecord]:
        return self._orders.get(order_id)

    def get_status(self) -> Dict[str, Any]:
        counts: Dict[str, int] = {}
        for o in self._orders.values():
            counts[o.state.value] = counts.get(o.state.value, 0) + 1
        return {
            "active_by_panel": dict(self._active_by_panel),
            "unknown_orders": [o.order_id for o in self._orders.values() if o.state == OrderState.UNKNOWN],
            "state_counts": counts,
        }
