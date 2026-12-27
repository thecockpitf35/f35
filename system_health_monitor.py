# -*- coding: utf-8 -*-
"""
system_health_monitor.py — Structured DiagnosticEventManager & SystemHealthMonitor (F10)

Replaces silent exception swallowing across shadow/intelligence/lifecycle hooks
with structured, bounded, optionally persisted diagnostic events classified into:
  - LEVEL_1_INFO:     Normal operational transitions / telemetry notes
  - LEVEL_2_DEGRADED: Non-fatal subsystem errors (shadow/advisor/dashboard lag)
  - LEVEL_3_CRITICAL: Safety-critical events (UNKNOWN orders, conservation breach,
                      capital reserve conflict, repeated round-processing failures)
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any, Deque, Dict, List, Optional


class DiagnosticSeverity(str, Enum):
    LEVEL_1_INFO = "LEVEL_1_INFO"
    LEVEL_2_DEGRADED = "LEVEL_2_DEGRADED"
    LEVEL_3_CRITICAL = "LEVEL_3_CRITICAL"


@dataclass(frozen=True)
class DiagnosticEvent:
    ts: float
    severity: str
    component: str
    code: str
    message: str
    round_no: Optional[int] = None
    panel_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class DiagnosticEventManager:
    """Thread-safe bounded incident ring buffer with optional JSONL persistence."""

    def __init__(self, *, max_events: int = 500, log_path: Optional[str] = None) -> None:
        self._lock = threading.RLock()
        self._events: Deque[DiagnosticEvent] = deque(maxlen=max(50, int(max_events)))
        self._counts: Dict[str, int] = {s.value: 0 for s in DiagnosticSeverity}
        self._component_errors: Dict[str, int] = {}
        self.log_path = log_path

    def emit(
        self,
        severity: DiagnosticSeverity,
        component: str,
        code: str,
        message: str,
        *,
        round_no: Optional[int] = None,
        panel_id: Optional[str] = None,
    ) -> DiagnosticEvent:
        ev = DiagnosticEvent(
            ts=time.time(),
            severity=severity.value,
            component=str(component),
            code=str(code),
            message=str(message)[:600],
            round_no=round_no,
            panel_id=panel_id,
        )
        with self._lock:
            self._events.append(ev)
            self._counts[ev.severity] = self._counts.get(ev.severity, 0) + 1
            if severity in (DiagnosticSeverity.LEVEL_2_DEGRADED, DiagnosticSeverity.LEVEL_3_CRITICAL):
                self._component_errors[ev.component] = self._component_errors.get(ev.component, 0) + 1
        if self.log_path:
            try:
                parent = os.path.dirname(os.path.abspath(self.log_path))
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(ev.to_dict()) + "\n")
            except Exception:
                # Never recurse on diagnostic sink write failure
                pass
        return ev

    def recent(self, limit: int = 20, severity: Optional[DiagnosticSeverity] = None) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._events)
        if severity is not None:
            items = [e for e in items if e.severity == severity.value]
        return [e.to_dict() for e in items[-max(1, int(limit)):]]

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "counts": dict(self._counts),
                "component_errors": dict(self._component_errors),
                "buffered_events": len(self._events),
                "recent_critical": [
                    e.to_dict() for e in list(self._events)[-20:]
                    if e.severity == DiagnosticSeverity.LEVEL_3_CRITICAL.value
                ],
            }


class SystemHealthMonitor:
    """Aggregates P0 authority status + diagnostic severities into an overall health verdict."""

    def __init__(self, diagnostics: Optional[DiagnosticEventManager] = None, *, log_path: Optional[str] = None) -> None:
        self.diagnostics = diagnostics or DiagnosticEventManager(log_path=log_path)

    def record(
        self,
        severity: DiagnosticSeverity,
        component: str,
        code: str,
        message: str,
        *,
        round_no: Optional[int] = None,
        panel_id: Optional[str] = None,
    ) -> DiagnosticEvent:
        return self.diagnostics.emit(
            severity, component, code, message, round_no=round_no, panel_id=panel_id
        )

    def evaluate(
        self,
        *,
        unknown_orders: int = 0,
        conservation_ok: bool = True,
        retryable_rounds: int = 0,
        quarantined_rounds: int = 0,
    ) -> Dict[str, Any]:
        diag = self.diagnostics.summary()
        crit_count = diag["counts"].get(DiagnosticSeverity.LEVEL_3_CRITICAL.value, 0)
        deg_count = diag["counts"].get(DiagnosticSeverity.LEVEL_2_DEGRADED.value, 0)
        if not conservation_ok or unknown_orders > 0:
            overall = "CRITICAL_HOLD"
        elif crit_count > 0 or quarantined_rounds > 0:
            overall = "DEGRADED_CRITICAL_EVENTS"
        elif deg_count > 0 or retryable_rounds > 0:
            overall = "DEGRADED"
        else:
            overall = "HEALTHY"
        return {
            "overall_status": overall,
            "unknown_orders": int(unknown_orders),
            "conservation_ok": bool(conservation_ok),
            "retryable_rounds": int(retryable_rounds),
            "quarantined_rounds": int(quarantined_rounds),
            "diagnostics": diag,
        }
