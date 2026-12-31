# -*- coding: utf-8 -*-
"""
=============================================================================
OVERLOAD DETECTOR (Gamma-Poisson Analytical Engine)
=============================================================================
Provides pure Python, zero-external-dependency Gamma-Poisson analytical
intelligence for tail-class droughts and cold-regime overload detection.

Mathematical Foundation:
  1. Base Geometric Gap Surprise (Memoryless Null Benchmark):
     S_k = -ln P(Gap >= g | p_k) = g * -ln(1 - p_k)
  2. Regularized Lower Incomplete Gamma Function:
     P(a, x) = gamma(a, x) / Gamma(a)
     Evaluated via rapid-converging Taylor series (x < a + 1) or
     continued fraction Lentz method (x >= a + 1).
  3. Bayesian Posterior Drought Probability:
     lambda_k ~ Gamma(alpha_0, beta_0)
     Given N_k events in rolling window W:
     posterior lambda_k | N_k, W ~ Gamma(alpha_0 + N_k, beta_0 + W)
     P(lambda_k < p_historical) = P(alpha_post, beta_post * p_historical)
"""
from __future__ import annotations
import math
import logging
from dataclasses import dataclass, field
from typing import Optional, Tuple, Dict, List, Any

logger = logging.getLogger("OverloadDetector")


def regularized_lower_gamma(a: float, x: float) -> float:
    """
    Computes regularized lower incomplete gamma P(a, x) = gamma(a, x) / Gamma(a).
    Exact pure Python numerical implementation matching scipy.special.gammainc.
    """
    if x <= 0.0:
        return 0.0
    if a <= 0.0:
        return 1.0

    # Series expansion for x < a + 1.0
    if x < a + 1.0:
        term = 1.0 / a
        total = term
        n = a
        for _ in range(250):
            n += 1.0
            term *= x / n
            total += term
            if abs(term) < abs(total) * 1e-12:
                break
        gln = math.lgamma(a)
        val = total * math.exp(-x + a * math.log(x) - gln)
        return max(0.0, min(1.0, val))
    else:
        # Lentz continued fraction method for upper incomplete gamma Q(a, x)
        # P(a, x) = 1.0 - Q(a, x)
        tiny = 1e-300
        b = x + 1.0 - a
        c = b
        d = 1.0 / b
        h = d
        for i in range(1, 250):
            an = -i * (i - a)
            b += 2.0
            d = an * d + b
            if abs(d) < tiny:
                d = tiny
            c = b + an / c
            if abs(c) < tiny:
                c = tiny
            d = 1.0 / d
            delta = d * c
            h *= delta
            if abs(delta - 1.0) < 1e-12:
                break
        gln = math.lgamma(a)
        q = math.exp(-x + a * math.log(x) - gln) * h
        return max(0.0, min(1.0, 1.0 - q))


@dataclass
class OverloadReport:
    is_overloaded: bool
    reason: str
    combined_score: float
    p_drought_10: float
    p_drought_9: float
    p_drought_8: float
    per_class: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    thresholds: Dict[str, float] = field(default_factory=dict)


class GammaOverloadDetector:
    """
    Monitors tail classes (k=6, 7, 8, 9, 10) to detect multi-class cold droughts
    and statistical overloads using Gamma-Poisson rate inference.
    """

    # Empirical baseline arrival probabilities per round
    # In Aviator: k=6 (>=6x) ~ 0.055, k=8 ~ 0.018, k=10 ~ 0.008
    DEFAULT_BASE_RATES: Dict[int, float] = {
        6: 0.055,
        7: 0.030,
        8: 0.018,
        9: 0.012,
        10: 0.008,
    }

    PRIOR_STRENGTH: int = 250
    DEFAULT_SURPRISE_THRESHOLD: float = 8.5
    DEFAULT_POSTERIOR_THRESHOLD: float = 0.88

    def __init__(
        self,
        engine: Any,
        base_rates: Optional[Dict[int, float]] = None,
        surprise_threshold: float = DEFAULT_SURPRISE_THRESHOLD,
        posterior_threshold: float = DEFAULT_POSTERIOR_THRESHOLD,
    ):
        self.engine = engine
        self.base_rates = dict(base_rates or self.DEFAULT_BASE_RATES)
        self.surprise_threshold = surprise_threshold
        self.posterior_threshold = posterior_threshold

        # Cached priors (alpha0, beta0)
        self._priors: Dict[int, Tuple[float, float]] = {}
        for k, p in self.base_rates.items():
            self._priors[k] = (p * self.PRIOR_STRENGTH, float(self.PRIOR_STRENGTH))

    def class_surprise(self, k: int) -> float:
        """
        Log-tail probability of the current live cold gap for class k.
        """
        p_k = self.base_rates.get(k)
        if not p_k or p_k <= 0.0 or p_k >= 1.0:
            return 0.0
        try:
            gap = float(self.engine.live_cold_gap(k))
        except Exception:
            gap = 0.0
        if gap <= 0.0:
            return 0.0
        return gap * (-math.log(1.0 - p_k))

    def posterior_drought_prob(self, k: int, window: int = 500) -> float:
        """
        Calculates P(lambda_k < p_historical | data) using Gamma posterior.
        """
        if k not in self._priors:
            return 0.0
        alpha0, beta0 = self._priors[k]
        p_hist = self.base_rates[k]

        crashes = list(getattr(self.engine, "recent_crashes", []))
        sample_w = crashes[-window:] if len(crashes) >= window else crashes
        W = len(sample_w)
        if W < 20:
            return 0.0

        n_k = sum(1 for c in sample_w if c >= k)
        alpha_post = alpha0 + n_k
        beta_post = beta0 + W

        return regularized_lower_gamma(alpha_post, beta_post * p_hist)

    def get_status(self) -> Dict[str, Any]:
        """Return last evaluated overload snapshot (empty dict if never evaluated)."""
        last = getattr(self, "last", None)
        return dict(last) if isinstance(last, dict) else {}

    def evaluate(self, *, round_no: Optional[int] = None) -> OverloadReport:
        """
        Evaluates current tail-class conditions. Returns comprehensive OverloadReport.
        """
        weights = {8: 0.5, 9: 0.8, 10: 1.0}
        per_class: Dict[int, Dict[str, Any]] = {}
        weighted_scores: List[float] = []

        for k, w in weights.items():
            s = self.class_surprise(k)
            p = self.posterior_drought_prob(k)
            exp_gap = float(self.engine.expected_gap(k)) if hasattr(self.engine, "expected_gap") else 0.0
            live_gap = float(self.engine.live_cold_gap(k)) if hasattr(self.engine, "live_cold_gap") else 0.0
            per_class[k] = {
                "surprise": round(s, 2),
                "weighted_surprise": round(w * s, 2),
                "posterior_drought": round(p, 4),
                "live_gap": live_gap,
                "expected_gap": exp_gap,
                "ratio": round(live_gap / exp_gap, 2) if exp_gap > 0 else 0.0,
            }
            weighted_scores.append(w * s)

        combined_score = max(weighted_scores) if weighted_scores else 0.0
        p_d10 = per_class.get(10, {}).get("posterior_drought", 0.0)
        p_d9 = per_class.get(9, {}).get("posterior_drought", 0.0)
        p_d8 = per_class.get(8, {}).get("posterior_drought", 0.0)

        # Triggers: Extreme surprise score OR strong Bayesian posterior drought
        is_overloaded = (
            combined_score >= self.surprise_threshold
            or p_d10 >= self.posterior_threshold
            or p_d9 >= self.posterior_threshold
        )

        reasons = []
        if combined_score >= self.surprise_threshold:
            reasons.append(f"Tail surprise {combined_score:.2f} >= {self.surprise_threshold:.1f}")
        if p_d10 >= self.posterior_threshold:
            reasons.append(f"P(Drought C10)={p_d10*100:.1f}%")
        if p_d9 >= self.posterior_threshold:
            reasons.append(f"P(Drought C9)={p_d9*100:.1f}%")

        reason_str = " | ".join(reasons) if reasons else "Normal tail distribution"

        report = OverloadReport(
            is_overloaded=is_overloaded,
            reason=reason_str,
            combined_score=round(combined_score, 2),
            p_drought_10=round(p_d10, 4),
            p_drought_9=round(p_d9, 4),
            p_drought_8=round(p_d8, 4),
            per_class=per_class,
            thresholds={
                "surprise": self.surprise_threshold,
                "posterior": self.posterior_threshold,
            },
        )
        status_payload: Dict[str, Any] = {
            "is_overloaded": bool(is_overloaded),
            "cluster": bool(is_overloaded),
            "reason": reason_str,
            "combined_score": round(combined_score, 2),
            "score": round(combined_score, 2),
            "threshold": float(self.surprise_threshold),
            "p_drought_10": round(p_d10, 4),
            "p_drought_9": round(p_d9, 4),
            "p_drought_8": round(p_d8, 4),
            "per_class": per_class,
            "thresholds": {
                "surprise": self.surprise_threshold,
                "posterior": self.posterior_threshold,
            },
        }
        if round_no is not None:
            status_payload["round_no"] = int(round_no)
        self.last = status_payload
        return report
