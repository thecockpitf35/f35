# -*- coding: utf-8 -*-
"""
pbdrm_shadow_engine.py — Player-Behavior & Distributional Regime Model (STRICT SHADOW)

HARD SAFETY GATE:
  BETTING_PERMISSION = False (cannot authorize, place, size, or modify any live bet).

Implements:
  - Explicit causal feature schema (round crash history + optional player-context metadata)
  - Online player-context vs crash-outcome association tracking (Spearman-free Pearson r)
    — explicitly labeled CORRELATIONAL_ONLY, never assumed causal!
  - Shadow probability forecast & calibration tracking (Brier score against realized <2x/≥2x)
  - Deterministic, auditable output payload with uncertainty bounds.
"""
from __future__ import annotations

import json
import math
import os
from collections import deque
from dataclasses import asdict, dataclass
from typing import Any, Deque, Dict, List, Optional


def _pearson(xs: List[float], ys: List[float]) -> Optional[float]:
    n = min(len(xs), len(ys))
    if n < 10:
        return None
    mx = sum(xs[:n]) / n
    my = sum(ys[:n]) / n
    num = sum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    den_x = sum((xs[i] - mx) ** 2 for i in range(n))
    den_y = sum((ys[i] - my) ** 2 for i in range(n))
    den = math.sqrt(den_x * den_y)
    if den <= 1e-12:
        return None
    return max(-1.0, min(1.0, num / den))


@dataclass(frozen=True)
class PBDRMSchema:
    version: str = "1.0.0-shadow"
    causal_only: bool = True
    player_context_fields: tuple[str, ...] = (
        "player_count",
        "player_count_peak",
        "player_count_at_crash",
        "player_count_final",
        "total_bets_placed",
        "total_stake",
        "total_win",
        "total_win_peak_kes",
        "cashout_ratio",
    )
    target_definition: str = "I(crash_val >= 2.00)"
    betting_permission: bool = False


class PBDRMShadowEngine:
    """Strictly shadow-gated research engine (BETTING_PERMISSION = False)."""

    BETTING_PERMISSION = False
    SCHEMA = PBDRMSchema()

    def __init__(self, *, window_size: int = 120, target_multiplier: float = 2.0, state_path: Optional[str] = None) -> None:
        self.window_size = max(20, int(window_size))
        self.target_multiplier = float(target_multiplier)
        self.state_path = state_path
        self._outcomes: Deque[int] = deque(maxlen=self.window_size)
        self._crashes: Deque[float] = deque(maxlen=self.window_size)
        self._context_buf: Dict[str, Deque[float]] = {
            f: deque(maxlen=self.window_size) for f in self.SCHEMA.player_context_fields
        }
        self._context_outcomes: Dict[str, Deque[float]] = {
            f: deque(maxlen=self.window_size) for f in self.SCHEMA.player_context_fields
        }
        self._brier_sum: float = 0.0
        self._brier_n: int = 0
        self._last_pred_prob: Optional[float] = None
        self._last_round_no: Optional[int] = None
        if self.state_path and os.path.exists(self.state_path):
            self._load()

    def _causal_forecast(self) -> tuple[float, float]:
        """Return (p_hit_2x, uncertainty_se) using ONLY prior finalized observations."""
        n = len(self._outcomes)
        if n == 0:
            return 0.5, 0.5
        # Beta(1,1) smoothed empirical rate (strictly calibrated baseline)
        k = sum(self._outcomes)
        p = (k + 1.0) / (n + 2.0)
        se = math.sqrt((p * (1.0 - p)) / (n + 2.0))
        return p, se

    def update(
        self,
        round_no: int,
        crash_val: float,
        *,
        player_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Score prior prediction against realized round, then update causal buffers.
        Guaranteed zero execution side effects (BETTING_PERMISSION is False).
        """
        try:
            rno = int(round_no)
            val = float(crash_val)
        except (TypeError, ValueError):
            return self.get_status()
        if not math.isfinite(val) or val < 1.0:
            return self.get_status()

        hit = 1 if val >= self.target_multiplier else 0
        if self._last_pred_prob is not None:
            self._brier_sum += (self._last_pred_prob - hit) ** 2
            self._brier_n += 1

        self._outcomes.append(hit)
        self._crashes.append(val)
        self._last_round_no = rno

        if isinstance(player_context, dict):
            for field in self.SCHEMA.player_context_fields:
                raw = player_context.get(field)
                if raw is None:
                    continue
                try:
                    fv = float(raw)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(fv):
                    self._context_buf[field].append(fv)
                    self._context_outcomes[field].append(float(hit))

        p_next, se_next = self._causal_forecast()
        self._last_pred_prob = p_next
        self._save()
        return self.get_status(uncertainty_se=se_next)

    def _save(self) -> None:
        if not self.state_path:
            return
        try:
            payload = {
                "last_round_no": self._last_round_no,
                "outcomes": list(self._outcomes),
                "crashes": list(self._crashes),
                "brier_sum": self._brier_sum,
                "brier_n": self._brier_n,
                "last_pred_prob": self._last_pred_prob,
                "context_buf": {k: list(v) for k, v in self._context_buf.items()},
                "context_outcomes": {k: list(v) for k, v in self._context_outcomes.items()},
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
            for o in data.get("outcomes", []):
                self._outcomes.append(int(o))
            for c in data.get("crashes", []):
                self._crashes.append(float(c))
            self._brier_sum = float(data.get("brier_sum", 0.0) or 0.0)
            self._brier_n = int(data.get("brier_n", 0) or 0)
            self._last_pred_prob = data.get("last_pred_prob")
            cb = data.get("context_buf", {})
            co = data.get("context_outcomes", {})
            if isinstance(cb, dict) and isinstance(co, dict):
                for field in self.SCHEMA.player_context_fields:
                    for v in cb.get(field, []):
                        self._context_buf[field].append(float(v))
                    for y in co.get(field, []):
                        self._context_outcomes[field].append(float(y))
        except Exception:
            pass

    def get_status(self, *, uncertainty_se: Optional[float] = None) -> Dict[str, Any]:
        p_next, se_calc = self._causal_forecast()
        se = se_calc if uncertainty_se is None else uncertainty_se
        associations: Dict[str, Dict[str, Any]] = {}
        for field in self.SCHEMA.player_context_fields:
            xs = list(self._context_buf[field])
            ys = list(self._context_outcomes[field])
            r = _pearson(xs, ys)
            associations[field] = {
                "n": len(xs),
                "pearson_r": round(r, 4) if r is not None else None,
                "interpretation": "CORRELATIONAL_ONLY_NOT_CAUSAL",
            }
        return {
            "schema": asdict(self.SCHEMA),
            "betting_permission": self.BETTING_PERMISSION,
            "last_round_no": self._last_round_no,
            "sample_size": len(self._outcomes),
            "shadow_p_ge_target": round(p_next, 4),
            "target_multiplier": self.target_multiplier,
            "uncertainty_se": round(se, 4),
            "calibration_brier": round(self._brier_sum / self._brier_n, 4) if self._brier_n > 0 else None,
            "calibration_n": self._brier_n,
            "player_context_associations": associations,
            "promotion_gate": "LOCKED_SHADOW_ONLY",
        }
