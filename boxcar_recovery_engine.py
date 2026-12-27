# -*- coding: utf-8 -*-
"""
boxcar_recovery_engine.py — Boxcar Plateau & Recovery-Timing Engine (Shadow/Read-Only)

Explicitly implements:
  - Plateau detection (low-dispersion bounded horizontal regimes)
  - Upper/lower bounds, duration, within-plateau dispersion
  - Transition events (upward breakout, downward breakdown, neutral exit)
  - Post-transition recovery timing WITH explicit right-censored non-recovery tracking
  - No fake guaranteed countdowns (e.g., never assumes a fixed "19-round recovery").

Execution permission: READ-ONLY ADVISORY (never overrides capital or execution gates).
"""
from __future__ import annotations

import json
import math
import os
import statistics
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Deque, Dict, List, Optional


@dataclass
class BoxcarPlateau:
    plateau_id: int
    start_round: int
    end_round: int
    duration_rounds: int
    lower_bound: float
    upper_bound: float
    median_level: float
    dispersion_mad: float
    active: bool = True
    exit_direction: str = "NONE"   # UP | DOWN | NONE
    exit_round: Optional[int] = None
    recovery_round: Optional[int] = None
    recovery_rounds: Optional[int] = None
    right_censored: bool = False
    rounds_since_exit: int = 0
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _mad(values: List[float]) -> float:
    if not values:
        return 0.0
    med = statistics.median(values)
    return float(statistics.median([abs(v - med) for v in values]))


class BoxcarRecoveryEngine:
    """
    Causal rolling plateau detector and empirical recovery-time tracker.
    Explicitly separates observed recoveries from right-censored non-recoveries.
    """

    BETTING_PERMISSION = False

    def __init__(
        self,
        *,
        window_size: int = 12,
        min_plateau_rounds: int = 6,
        max_mad_ratio: float = 0.28,
        max_span_ratio: float = 1.15,
        recovery_threshold: float = 2.0,
        censor_after_rounds: int = 40,
        max_history: int = 200,
        state_path: Optional[str] = None,
    ) -> None:
        self.window_size = max(4, int(window_size))
        self.min_plateau_rounds = max(3, int(min_plateau_rounds))
        self.max_mad_ratio = float(max_mad_ratio)
        self.max_span_ratio = float(max_span_ratio)
        self.recovery_threshold = float(recovery_threshold)
        self.censor_after_rounds = max(5, int(censor_after_rounds))
        self.state_path = state_path
        self._buf: Deque[tuple[int, float]] = deque(maxlen=self.window_size)
        self._history: Deque[BoxcarPlateau] = deque(maxlen=max_history)
        self._active: Optional[BoxcarPlateau] = None
        self._pending_recoveries: List[BoxcarPlateau] = []
        self._next_id: int = 1
        self._last_round_no: Optional[int] = None
        if self.state_path and os.path.exists(self.state_path):
            self._load()

    def update(self, round_no: int, crash_val: float) -> Dict[str, Any]:
        """Ingest one finalized round causally. Returns updated plateau snapshot."""
        try:
            rno = int(round_no)
            val = float(crash_val)
        except (TypeError, ValueError):
            return self.get_status()
        if not math.isfinite(val) or val < 1.0:
            return self.get_status()

        self._last_round_no = rno
        self._buf.append((rno, val))

        # 1. Advance pending post-exit recovery trackers (explicit right-censoring)
        still_pending: List[BoxcarPlateau] = []
        for p in self._pending_recoveries:
            p.rounds_since_exit += 1
            if val >= self.recovery_threshold:
                p.recovery_round = rno
                p.recovery_rounds = p.rounds_since_exit
                p.right_censored = False
            elif p.rounds_since_exit >= self.censor_after_rounds:
                p.right_censored = True
            else:
                still_pending.append(p)
        self._pending_recoveries = still_pending

        if len(self._buf) < self.min_plateau_rounds:
            return self.get_status()

        vals = [v for _, v in self._buf]
        med = float(statistics.median(vals))
        mad = _mad(vals)
        lo = min(vals)
        hi = max(vals)
        mad_ratio = (mad / med) if med > 0 else 999.0
        span_ratio = ((hi - lo) / med) if med > 0 else 999.0
        is_box = mad_ratio <= self.max_mad_ratio and span_ratio <= self.max_span_ratio

        if self._active is None:
            if is_box:
                start_rno = self._buf[0][0]
                self._active = BoxcarPlateau(
                    plateau_id=self._next_id,
                    start_round=start_rno,
                    end_round=rno,
                    duration_rounds=len(self._buf),
                    lower_bound=round(lo, 4),
                    upper_bound=round(hi, 4),
                    median_level=round(med, 4),
                    dispersion_mad=round(mad, 4),
                    active=True,
                )
                self._next_id += 1
        else:
            # Active plateau: check if current crash breaks bounds
            band_tol = max(0.15, self._active.dispersion_mad * 2.5)
            broke_up = val > (self._active.upper_bound + band_tol)
            broke_down = val < max(1.0, self._active.lower_bound - band_tol)
            if broke_up or broke_down or not is_box:
                self._active.active = False
                self._active.exit_round = rno
                self._active.exit_direction = "UP" if broke_up else ("DOWN" if broke_down else "DISPERSED")
                self._history.append(self._active)
                if broke_down or (val < self.recovery_threshold and self._active.median_level < self.recovery_threshold):
                    self._pending_recoveries.append(self._active)
                self._active = None
            else:
                self._active.end_round = rno
                self._active.duration_rounds += 1
                self._active.lower_bound = round(min(self._active.lower_bound, val), 4)
                self._active.upper_bound = round(max(self._active.upper_bound, val), 4)
                self._active.median_level = round(med, 4)
                self._active.dispersion_mad = round(mad, 4)

        self._save()
        return self.get_status()

    def _save(self) -> None:
        if not self.state_path:
            return
        try:
            payload = {
                "last_round_no": self._last_round_no,
                "next_id": self._next_id,
                "buf": [[r, v] for r, v in self._buf],
                "active": self._active.to_dict() if self._active else None,
                "history": [p.to_dict() for p in self._history],
            }
            parent = os.path.dirname(os.path.abspath(self.state_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = f"{self.state_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp, self.state_path)
        except Exception:
            pass

    def _load(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self._last_round_no = data.get("last_round_no")
            self._next_id = int(data.get("next_id", 1) or 1)
            for item in data.get("buf", []):
                self._buf.append((int(item[0]), float(item[1])))
            act = data.get("active")
            if isinstance(act, dict):
                self._active = BoxcarPlateau(**act)
            for h in data.get("history", []):
                if isinstance(h, dict):
                    p = BoxcarPlateau(**h)
                    self._history.append(p)
                    if p.recovery_round is None and not p.right_censored and p.exit_direction == "DOWN":
                        self._pending_recoveries.append(p)
        except Exception:
            pass

    def get_status(self) -> Dict[str, Any]:
        completed = [p for p in self._history if p.recovery_rounds is not None]
        censored = [p for p in self._history if p.right_censored]
        rec_times = [p.recovery_rounds for p in completed if p.recovery_rounds is not None]
        return {
            "betting_permission": self.BETTING_PERMISSION,
            "last_round_no": self._last_round_no,
            "in_plateau": self._active is not None,
            "active_plateau": self._active.to_dict() if self._active else None,
            "total_plateaus_completed": len(self._history),
            "pending_recovery_count": len(self._pending_recoveries),
            "observed_recoveries": len(completed),
            "right_censored_non_recoveries": len(censored),
            "median_recovery_rounds": round(float(statistics.median(rec_times)), 2) if rec_times else None,
            "max_observed_recovery_rounds": max(rec_times) if rec_times else None,
            "censor_horizon_rounds": self.censor_after_rounds,
            "guaranteed_countdown": False,
        }
