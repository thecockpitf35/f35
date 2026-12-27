# -*- coding: utf-8 -*-
"""
heavy_tail_engine.py — Heavy-Tail Dispersion & Exceedance Engine (Shadow/Read-Only)

Separates robust dispersion/tail behavior from naive arithmetic means:
  - Rolling variance & std (classical dispersion, kept distinct from median/MAD)
  - Robust dispersion: Median, MAD, IQR
  - Upper/lower quantiles (p10, p25, p50, p75, p90, p95, p99)
  - Upper/lower exceedance rates & extreme-event clustering (run counts)
  - Tail asymmetry (upper span vs lower span relative to median)
  - Regime-dependent dispersion ratio (recent window vs baseline window)

Execution permission: READ-ONLY ADVISORY (never overrides capital or execution gates).
"""
from __future__ import annotations

import json
import math
import os
import statistics
from collections import deque
from typing import Any, Deque, Dict, List, Optional


def _quantile(sorted_vals: List[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


class HeavyTailEngine:
    """Pure-stdlib causal heavy-tail & robust dispersion tracker."""

    BETTING_PERMISSION = False

    def __init__(
        self,
        *,
        window_size: int = 120,
        short_window: int = 20,
        lower_threshold: float = 1.25,
        upper_threshold: float = 10.0,
        extreme_threshold: float = 25.0,
        state_path: Optional[str] = None,
    ) -> None:
        self.window_size = max(20, int(window_size))
        self.short_window = max(5, min(self.window_size, int(short_window)))
        self.lower_threshold = float(lower_threshold)
        self.upper_threshold = float(upper_threshold)
        self.extreme_threshold = float(extreme_threshold)
        self.state_path = state_path
        self._buf: Deque[float] = deque(maxlen=self.window_size)
        self._last_round_no: Optional[int] = None
        self._extreme_interarrivals: Deque[int] = deque(maxlen=50)
        self._rounds_since_extreme: int = 0
        self._rounds_since_lower: int = 0
        self._current_low_cluster: int = 0
        self._max_low_cluster: int = 0
        if self.state_path and os.path.exists(self.state_path):
            self._load()

    def update(self, round_no: int, crash_val: float) -> Dict[str, Any]:
        try:
            rno = int(round_no)
            val = float(crash_val)
        except (TypeError, ValueError):
            return self.get_status()
        if not math.isfinite(val) or val < 1.0:
            return self.get_status()

        self._last_round_no = rno
        self._buf.append(val)

        # Extreme-event spacing / clustering
        if val >= self.extreme_threshold:
            if self._rounds_since_extreme > 0:
                self._extreme_interarrivals.append(self._rounds_since_extreme)
            self._rounds_since_extreme = 0
        else:
            self._rounds_since_extreme += 1

        if val <= self.lower_threshold:
            self._rounds_since_lower = 0
            self._current_low_cluster += 1
            if self._current_low_cluster > self._max_low_cluster:
                self._max_low_cluster = self._current_low_cluster
        else:
            self._rounds_since_lower += 1
            self._current_low_cluster = 0

        self._save()
        return self.get_status()

    def _save(self) -> None:
        if not self.state_path:
            return
        try:
            payload = {
                "last_round_no": self._last_round_no,
                "buf": list(self._buf),
                "extreme_interarrivals": list(self._extreme_interarrivals),
                "rounds_since_extreme": self._rounds_since_extreme,
                "rounds_since_lower": self._rounds_since_lower,
                "current_low_cluster": self._current_low_cluster,
                "max_low_cluster": self._max_low_cluster,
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
            for v in data.get("buf", []):
                self._buf.append(float(v))
            for g in data.get("extreme_interarrivals", []):
                self._extreme_interarrivals.append(int(g))
            self._rounds_since_extreme = int(data.get("rounds_since_extreme", 0) or 0)
            self._rounds_since_lower = int(data.get("rounds_since_lower", 0) or 0)
            self._current_low_cluster = int(data.get("current_low_cluster", 0) or 0)
            self._max_low_cluster = int(data.get("max_low_cluster", 0) or 0)
        except Exception:
            pass

    def get_status(self) -> Dict[str, Any]:
        n = len(self._buf)
        if n < 5:
            return {
                "betting_permission": self.BETTING_PERMISSION,
                "last_round_no": self._last_round_no,
                "sample_size": n,
                "ready": False,
            }

        vals = list(self._buf)
        svals = sorted(vals)
        mean_v = float(statistics.fmean(vals))
        var_v = float(statistics.pvariance(vals))
        std_v = math.sqrt(max(0.0, var_v))

        p10 = _quantile(svals, 0.10)
        p25 = _quantile(svals, 0.25)
        med = _quantile(svals, 0.50)
        p75 = _quantile(svals, 0.75)
        p90 = _quantile(svals, 0.90)
        p95 = _quantile(svals, 0.95)
        p99 = _quantile(svals, 0.99)
        iqr = p75 - p25
        mad = float(statistics.median([abs(v - med) for v in vals]))

        # Robust tail asymmetry: upper tail span vs lower tail span from median
        upper_span = max(0.0, p95 - med)
        lower_span = max(0.0, med - p10)
        tail_asymmetry = (upper_span / lower_span) if lower_span > 1e-6 else None

        lower_exc = sum(1 for v in vals if v <= self.lower_threshold) / n
        upper_exc = sum(1 for v in vals if v >= self.upper_threshold) / n
        extreme_exc = sum(1 for v in vals if v >= self.extreme_threshold) / n

        # Short-window vs full-window robust dispersion ratio (regime-dependent dispersion)
        recent = sorted(vals[-self.short_window:])
        recent_med = _quantile(recent, 0.50)
        recent_mad = float(statistics.median([abs(v - recent_med) for v in recent]))
        dispersion_ratio = (recent_mad / mad) if mad > 1e-6 else None

        return {
            "betting_permission": self.BETTING_PERMISSION,
            "last_round_no": self._last_round_no,
            "sample_size": n,
            "ready": True,
            "classical": {
                "mean": round(mean_v, 4),
                "variance": round(var_v, 4),
                "std": round(std_v, 4),
            },
            "robust": {
                "median": round(med, 4),
                "mad": round(mad, 4),
                "iqr": round(iqr, 4),
                "mean_minus_median": round(mean_v - med, 4),
            },
            "quantiles": {
                "p10": round(p10, 4),
                "p25": round(p25, 4),
                "p50": round(med, 4),
                "p75": round(p75, 4),
                "p90": round(p90, 4),
                "p95": round(p95, 4),
                "p99": round(p99, 4),
            },
            "exceedances": {
                "lower_threshold": self.lower_threshold,
                "lower_rate": round(lower_exc, 4),
                "upper_threshold": self.upper_threshold,
                "upper_rate": round(upper_exc, 4),
                "extreme_threshold": self.extreme_threshold,
                "extreme_rate": round(extreme_exc, 4),
            },
            "tail_asymmetry_p95_p10": round(tail_asymmetry, 4) if tail_asymmetry is not None else None,
            "regime_dispersion_ratio": round(dispersion_ratio, 4) if dispersion_ratio is not None else None,
            "clustering": {
                "current_low_cluster": self._current_low_cluster,
                "max_low_cluster": self._max_low_cluster,
                "rounds_since_lower": self._rounds_since_lower,
                "rounds_since_extreme": self._rounds_since_extreme,
                "extreme_interarrivals_count": len(self._extreme_interarrivals),
                "median_extreme_gap": (
                    round(float(statistics.median(self._extreme_interarrivals)), 2)
                    if self._extreme_interarrivals else None
                ),
            },
        }
