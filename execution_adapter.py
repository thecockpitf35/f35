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

import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple


class OrderState(str, Enum):
    IDLE = "IDLE"
    PREPARED = "PREPARED"
    SUBMITTING = "SUBMITTING"
    ACCEPTED = "ACCEPTED"
    SIMULATED_SUBMITTED = "SIMULATED_SUBMITTED"
    SIMULATED_PLACED = "SIMULATED_PLACED"
    SIMULATED_SETTLED = "SIMULATED_SETTLED"
    SIMULATED_REJECTED = "SIMULATED_REJECTED"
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

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["state"] = self.state.value
        return d


class ExecutionAdapter:
    """Durable reconciliation-first execution state machine preventing blind duplicate clicks."""

    def __init__(self, *, state_path: Optional[str] = None, max_orders: int = 5000) -> None:
        self._lock = threading.RLock()
        self.state_path = state_path
        self.max_orders = max(100, int(max_orders))
        self._orders: Dict[str, OrderRecord] = {}
        self._active_by_panel: Dict[str, str] = {}
        if self.state_path and os.path.exists(self.state_path):
            self._load()

    def can_prepare(self, panel_id: str) -> Tuple[bool, str]:
        with self._lock:
            pid = str(panel_id).upper()
            active_id = self._active_by_panel.get(pid)
            if not active_id:
                # Extra scan: ensure no orphan UNKNOWN order exists for this panel
                for o in self._orders.values():
                    if str(o.panel_id).upper() == pid and o.state == OrderState.UNKNOWN:
                        self._active_by_panel[pid] = o.order_id
                        return False, f"PANEL_BLOCKED_UNKNOWN_ORDER({o.order_id})"
                return True, "OK"
            rec = self._orders.get(active_id)
            if rec is None:
                self._active_by_panel.pop(pid, None)
                self._save()
                return True, "OK"
            if rec.state == OrderState.UNKNOWN:
                return False, f"PANEL_BLOCKED_UNKNOWN_ORDER({rec.order_id})"
            if rec.state in (OrderState.PREPARED, OrderState.SUBMITTING, OrderState.ACCEPTED):
                return False, f"PANEL_ORDER_IN_FLIGHT({rec.order_id}:{rec.state.value})"
            return True, "OK"

    def has_unknown_order(self, panel_id: Optional[str] = None) -> bool:
        with self._lock:
            pid = str(panel_id).upper() if panel_id else None
            for o in self._orders.values():
                if o.state == OrderState.UNKNOWN and (pid is None or str(o.panel_id).upper() == pid):
                    return True
            return False

    def get_unresolved_for_panel(self, panel_id: str) -> List[OrderRecord]:
        with self._lock:
            pid = str(panel_id).upper()
            return [
                o for o in self._orders.values()
                if str(o.panel_id).upper() == pid
                and o.state in (OrderState.PREPARED, OrderState.SUBMITTING, OrderState.ACCEPTED, OrderState.UNKNOWN)
            ]

    def prepare(self, order_id: str, panel_id: str, round_id: int, approved_stake_int: int) -> OrderRecord:
        with self._lock:
            pid = str(panel_id).upper()
            ok, why = self.can_prepare(pid)
            if not ok:
                raise RuntimeError(why)
            if approved_stake_int <= 0:
                raise ValueError(f"approved_stake_int must be > 0, got {approved_stake_int}")
            rec = OrderRecord(
                order_id=order_id,
                panel_id=pid,
                round_id=int(round_id),
                approved_stake_int=int(approved_stake_int),
                state=OrderState.PREPARED,
            )
            self._orders[order_id] = rec
            self._active_by_panel[pid] = order_id
            self._trim()
            self._save()
            return rec

    def verify_and_begin_submit(self, order_id: str, dom_text: object, *, dry_run: bool = False) -> Tuple[bool, str]:
        with self._lock:
            rec = self._orders[order_id]
            rec.dom_readback = "" if dom_text is None else str(dom_text)
            ok, _val, reason = verify_exact_dom_stake(dom_text, rec.approved_stake_int)
            rec.updated_at = time.time()
            if not ok:
                rec.state = OrderState.SIMULATED_REJECTED if dry_run else OrderState.REJECTED
                rec.reason = reason
                if self._active_by_panel.get(rec.panel_id) == order_id:
                    self._active_by_panel.pop(rec.panel_id, None)
                self._save()
                return False, reason
            if dry_run:
                # Final execution boundary guard: dry-run NEVER transitions to physical SUBMITTING
                rec.state = OrderState.SIMULATED_SUBMITTED
                rec.reason = "DRY_RUN_SIMULATED_SUBMITTED"
                self._save()
                return True, "SIMULATED_SUBMITTED"
            rec.state = OrderState.SUBMITTING
            rec.click_count += 1
            rec.reason = "EXACT_MATCH_SUBMITTING"
            self._save()
            return True, "SUBMITTING"

    def can_retry_click(self, order_id: str, button_state_after_poll: str) -> Tuple[bool, str]:
        """
        Never blindly click again on uncertain/ambiguous states!
        UNKNOWN always blocks duplicate clicks until reconciled.
        """
        with self._lock:
            rec = self._orders.get(order_id)
            if rec is None:
                return False, "ORDER_NOT_FOUND"
            if rec.state == OrderState.UNKNOWN:
                return False, "UNKNOWN_ORDER_REQUIRES_RECONCILE"
            if rec.click_count >= 1:
                return False, f"BLIND_RETRY_FORBIDDEN(state={button_state_after_poll})"
            return True, "OK"

    def mark_outcome(self, order_id: str, state: OrderState, reason: str = "") -> OrderRecord:
        with self._lock:
            rec = self._orders[order_id]
            rec.state = state
            rec.reason = str(reason or "")
            rec.updated_at = time.time()
            if state == OrderState.UNKNOWN:
                self._active_by_panel[rec.panel_id] = order_id
            elif state in (
                OrderState.REJECTED,
                OrderState.SETTLED,
                OrderState.RECONCILED,
                OrderState.SIMULATED_PLACED,
                OrderState.SIMULATED_SETTLED,
                OrderState.SIMULATED_REJECTED,
            ):
                if self._active_by_panel.get(rec.panel_id) == order_id:
                    self._active_by_panel.pop(rec.panel_id, None)
            self._save()
            return rec

    def reconcile_unknown(self, order_id: str, *, order_was_accepted: bool, reason: str = "") -> OrderRecord:
        with self._lock:
            rec = self._orders[order_id]
            if rec.state != OrderState.UNKNOWN:
                return rec
            target = OrderState.ACCEPTED if order_was_accepted else OrderState.REJECTED
            return self.mark_outcome(order_id, target, reason or f"reconciled_{target.value.lower()}")

    def get_order(self, order_id: str) -> Optional[OrderRecord]:
        with self._lock:
            return self._orders.get(order_id)

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            counts: Dict[str, int] = {}
            for o in self._orders.values():
                counts[o.state.value] = counts.get(o.state.value, 0) + 1
            return {
                "active_by_panel": dict(self._active_by_panel),
                "unknown_orders": [o.order_id for o in self._orders.values() if o.state == OrderState.UNKNOWN],
                "state_counts": counts,
                "state_path": self.state_path,
            }

    def _trim(self) -> None:
        if len(self._orders) <= self.max_orders:
            return
        active_ids = set(self._active_by_panel.values())
        for oid in list(self._orders.keys()):
            if len(self._orders) <= self.max_orders:
                break
            rec = self._orders[oid]
            if oid in active_ids or rec.state == OrderState.UNKNOWN:
                continue
            self._orders.pop(oid, None)

    def _save(self) -> None:
        if not self.state_path:
            return
        payload = {
            "active_by_panel": self._active_by_panel,
            "orders": [o.to_dict() for o in self._orders.values()],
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
        restored_dirty = False
        for item in data.get("orders", []):
            try:
                rec = OrderRecord(
                    order_id=str(item["order_id"]),
                    panel_id=str(item["panel_id"]).upper(),
                    round_id=int(item["round_id"]),
                    approved_stake_int=int(item["approved_stake_int"]),
                    state=OrderState(item.get("state", "UNKNOWN")),
                    dom_readback=str(item.get("dom_readback", "")),
                    reason=str(item.get("reason", "")),
                    click_count=int(item.get("click_count", 0)),
                    created_at=float(item.get("created_at", time.time())),
                    updated_at=float(item.get("updated_at", time.time())),
                )
                # Fail-closed crash recovery: any SUBMITTING order after click_count >= 1
                # becomes UNKNOWN on restart and blocks that panel until reconciled.
                if rec.state == OrderState.SUBMITTING and rec.click_count >= 1:
                    rec.state = OrderState.UNKNOWN
                    rec.reason = f"RESTART_RECOVERY_FROM_SUBMITTING({rec.reason})"
                    restored_dirty = True
                self._orders[rec.order_id] = rec
                if rec.state in (OrderState.PREPARED, OrderState.SUBMITTING, OrderState.ACCEPTED, OrderState.UNKNOWN):
                    self._active_by_panel[rec.panel_id] = rec.order_id
            except Exception:
                continue
        raw_active = data.get("active_by_panel", {})
        if isinstance(raw_active, dict):
            for pid, oid in raw_active.items():
                pid_u = str(pid).upper()
                oid_s = str(oid)
                rec = self._orders.get(oid_s)
                if rec and rec.state in (OrderState.PREPARED, OrderState.SUBMITTING, OrderState.ACCEPTED, OrderState.UNKNOWN):
                    self._active_by_panel[pid_u] = oid_s
        if restored_dirty:
            self._save()

