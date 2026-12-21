# -*- coding: utf-8 -*-
"""
Online logistic threshold heads for nested P(crash >= T).
Pure Python, SGD, shared feature input. Tier-3 research/live soft-gate.
"""
from __future__ import annotations

import math
import random
from typing import Dict, List, Optional, Sequence, Tuple


def _sigmoid(z: float) -> float:
    z = max(-30.0, min(30.0, z))
    return 1.0 / (1.0 + math.exp(-z))


class LogisticHead:
    """Binary logistic regressor: P(y=1|x) = sigmoid(w·x + b)."""

    def __init__(self, dim: int, lr: float = 0.01, l2: float = 1e-4):
        self.dim = int(dim)
        self.lr = float(lr)
        self.l2 = float(l2)
        # Small init
        scale = 1.0 / max(1, dim)
        self.w = [random.uniform(-scale, scale) for _ in range(dim)]
        self.b = 0.0
        self.n_updates = 0

    def predict_proba(self, x: Sequence[float]) -> float:
        s = self.b
        for i in range(min(self.dim, len(x))):
            s += self.w[i] * float(x[i])
        return _sigmoid(s)

    def update(self, x: Sequence[float], y: float) -> float:
        """One SGD step on logistic loss. Returns probability before update."""
        y = 1.0 if float(y) >= 0.5 else 0.0
        p = self.predict_proba(x)
        # d/dz logloss = p - y
        err = p - y
        for i in range(min(self.dim, len(x))):
            grad = err * float(x[i]) + self.l2 * self.w[i]
            self.w[i] -= self.lr * grad
        self.b -= self.lr * err
        self.n_updates += 1
        return p


class NestedThresholdHeads:
    """Four nested heads: 2x, 3x, 5x, 10x + optional temperature calibration."""

    THRESHOLDS = (2.0, 3.0, 5.0, 10.0)

    def __init__(self, dim: int = 284, lr: float = 0.01):
        self.dim = int(dim)
        self.heads = {t: LogisticHead(dim, lr=lr) for t in self.THRESHOLDS}
        self.seen = 0
        self.hits = {t: 0 for t in self.THRESHOLDS}
        # Temperature > 1 softens probs; < 1 sharpens. Default 1.0 = uncalibrated.
        self.temperature = {t: 1.0 for t in self.THRESHOLDS}
        self.calibrated = False

    def ensure_dim(self, dim: int) -> None:
        dim = int(dim)
        if dim == self.dim:
            return
        self.dim = dim
        lr = next(iter(self.heads.values())).lr if self.heads else 0.01
        self.heads = {t: LogisticHead(dim, lr=lr) for t in self.THRESHOLDS}

    def predict_raw(self, x: Sequence[float], apply_temperature: bool = True) -> Dict[float, float]:
        out = {}
        for t in self.THRESHOLDS:
            p = self.heads[t].predict_proba(x)
            if apply_temperature:
                temp = float(self.temperature.get(t, 1.0) or 1.0)
                if abs(temp - 1.0) > 1e-9 and 0 < p < 1:
                    # inverse-sigmoid → scale → sigmoid
                    import math
                    z = math.log(p / (1.0 - p)) / max(0.05, temp)
                    z = max(-30.0, min(30.0, z))
                    p = 1.0 / (1.0 + math.exp(-z))
            out[t] = p
        return out

    def predict_nested(self, x: Sequence[float]) -> Tuple[float, float, float, float]:
        from model_prediction import enforce_nested_monotone
        raw = self.predict_raw(x)
        return enforce_nested_monotone(raw[2.0], raw[3.0], raw[5.0], raw[10.0])

    def update(self, x: Sequence[float], crash: float) -> Dict[str, float]:
        self.ensure_dim(len(x))
        c = float(crash)
        out = {}
        for t in self.THRESHOLDS:
            y = 1.0 if c >= t else 0.0
            if y >= 0.5:
                self.hits[t] += 1
            p = self.heads[t].update(x, y)
            out[f"p_{t}"] = p
            out[f"y_{t}"] = y
        self.seen += 1
        return out

    def base_rates(self) -> Dict[float, float]:
        if self.seen <= 0:
            return {t: 0.0 for t in self.THRESHOLDS}
        return {t: self.hits[t] / self.seen for t in self.THRESHOLDS}

    def fit_temperature(
        self,
        samples: Sequence[Tuple[Sequence[float], float]],
        grid=(0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0),
    ) -> Dict[float, float]:
        """
        Grid-search temperature per threshold minimizing Brier on samples.
        samples: (features, crash). Does not change weights.
        """
        import math
        best = {}
        for thr in self.THRESHOLDS:
            ys, raw_logits = [], []
            for feats, crash in samples:
                p = self.heads[thr].predict_proba(feats)
                p = min(1.0 - 1e-6, max(1e-6, p))
                logit = math.log(p / (1.0 - p))
                raw_logits.append(logit)
                ys.append(1.0 if float(crash) >= thr else 0.0)
            if len(ys) < 20:
                best[thr] = 1.0
                continue
            best_t, best_brier = 1.0, float("inf")
            for temp in grid:
                brier = 0.0
                for logit, y in zip(raw_logits, ys):
                    z = logit / max(0.05, float(temp))
                    z = max(-30.0, min(30.0, z))
                    p = 1.0 / (1.0 + math.exp(-z))
                    brier += (p - y) ** 2
                brier /= len(ys)
                if brier < best_brier:
                    best_brier = brier
                    best_t = float(temp)
            best[thr] = best_t
        self.temperature = best
        self.calibrated = True
        return dict(best)

    def to_state(self) -> dict:
        return {
            "dim": self.dim,
            "seen": self.seen,
            "hits": {str(k): v for k, v in self.hits.items()},
            "temperature": {str(k): v for k, v in self.temperature.items()},
            "calibrated": self.calibrated,
            "heads": {
                str(t): {"w": list(self.heads[t].w), "b": self.heads[t].b, "n": self.heads[t].n_updates}
                for t in self.THRESHOLDS
            },
        }

    def load_state(self, state: dict) -> None:
        if not state:
            return
        self.dim = int(state.get("dim", self.dim))
        self.seen = int(state.get("seen", 0))
        self.hits = {float(k): int(v) for k, v in (state.get("hits") or {}).items()}
        self.temperature = {float(k): float(v) for k, v in (state.get("temperature") or {}).items()}
        self.calibrated = bool(state.get("calibrated", False))
        for t in self.THRESHOLDS:
            hs = (state.get("heads") or {}).get(str(t)) or (state.get("heads") or {}).get(t)
            if not hs:
                continue
            if t not in self.heads:
                self.heads[t] = LogisticHead(self.dim)
            w = list(hs.get("w") or [])
            if len(w) == self.dim:
                self.heads[t].w = w
            self.heads[t].b = float(hs.get("b", 0.0))
            self.heads[t].n_updates = int(hs.get("n", 0))
