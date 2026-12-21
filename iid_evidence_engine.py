#!/usr/bin/env python3
"""
IID Evidence & Statistical Skepticism Engine
Grounded in MIT 6.262 (Discrete Stochastic Processes: Convergence Theory).

Key Capabilities:
1. Null-Model Streak Evidence: Evaluates whether an observed cold streak
   (or streak cluster) is merely expected IID noise:
       E[count(k)] = N * (1 - p) * p^k
   Classifies into EXPECTED_IID_VARIATION, MILD_DEVIATION, or EXTREME_DEVIATION.
2. Adaptive Uncertainty & Lower Confidence Bound (Wilson Score):
   Computes conservative 95% lower bounds on win rates, preventing over-leveraging
   on small-sample noise.
3. Central Limit Theorem (CLT) Standardized Deviations:
   Evaluates macro-window deviations in normalized space Z ~ N(0, 1).
"""

import math
import logging
from typing import Dict, Any, Optional, List, Tuple

logger = logging.getLogger("IIDEvidenceEngine")


class IIDStreakEvidenceEngine:
    """
    Evaluates streak patterns against empirical IID null models.
    Filters out gambler's fallacy assumptions while highlighting true statistical anomalies.
    """

    def __init__(self, baseline_p_cold: float = 0.51, total_samples: int = 3000):
        self.p_cold = baseline_p_cold
        self.total_samples = total_samples
        self._streak_counts: Dict[int, int] = {}
        self._recent_crashes: List[float] = []
        self._max_history = 5000

    def update_baseline(self, crashes: List[float]):
        """Updates empirical p_cold from verified crash history."""
        if not crashes:
            return
        self._recent_crashes = list(crashes[-self._max_history:])
        cold_count = sum(1 for c in self._recent_crashes if c < 2.0)
        self.total_samples = len(self._recent_crashes)
        if self.total_samples > 50:
            self.p_cold = cold_count / self.total_samples

    def record_crash(self, crash_val: float):
        """Streaming ingestion of live round crashes."""
        self._recent_crashes.append(crash_val)
        if len(self._recent_crashes) > self._max_history:
            self._recent_crashes.pop(0)

    def expected_streak_count(self, length: int, window_size: Optional[int] = None) -> float:
        """
        Calculates expected number of cold streaks of length k in N rounds:
            E[count] ≈ N * (1 - p) * p^k
        """
        n = window_size or self.total_samples
        if n <= 0 or length <= 0:
            return 0.0
        p = self.p_cold
        return n * (1.0 - p) * (p ** length)

    def evaluate_cold_streak(
        self,
        streak_length: int,
        window_size: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Evaluates an active or completed cold streak against the null model.
        Returns a structured evidence snapshot.
        """
        n = window_size or max(self.total_samples, 1000)
        exp_count = self.expected_streak_count(streak_length, window_size=n)
        
        # Tail probability: P(X >= length) under geometric trials
        p_tail = self.p_cold ** streak_length

        # Poisson expectation of observing >= 1 such streak in n trials
        # lambda_val = exp_count
        # P(count >= 1) = 1 - exp(-lambda_val)
        prob_at_least_one = 1.0 - math.exp(-exp_count) if exp_count < 100 else 1.0

        if exp_count >= 1.0:
            classification = "EXPECTED_IID_VARIATION"
            predictive_value = "NONE"
            risk_implication = "BASELINE"
            severity = "DEBUG"
        elif exp_count >= 0.1:
            classification = "MILD_DEVIATION"
            predictive_value = "WEAK"
            risk_implication = "CAUTION"
            severity = "INFO"
        elif exp_count >= 0.01:
            classification = "UNUSUAL_CLUSTERING"
            predictive_value = "QUALIFIED_DEFENSE"
            risk_implication = "ELEVATED_DEFENSE"
            severity = "WARNING"
        else:
            classification = "EXTREME_DEVIATION"
            predictive_value = "STRONG_DEFENSE"
            risk_implication = "HARD_DEFENSIVE"
            severity = "CRITICAL"

        return {
            "streak_length": streak_length,
            "empirical_p_cold": round(self.p_cold, 4),
            "window_size": n,
            "expected_count": round(exp_count, 4),
            "tail_probability": round(p_tail, 6),
            "prob_at_least_one": round(prob_at_least_one, 4),
            "classification": classification,
            "predictive_value": predictive_value,
            "risk_implication": risk_implication,
            "severity": severity,
            "message": (
                f"Cold streak length={streak_length} in {n} rounds has E[count]={exp_count:.3f} "
                f"({classification}). Risk posture: {risk_implication}."
            )
        }

    @staticmethod
    def wilson_lower_bound(successes: int, trials: int, confidence_z: float = 1.96) -> float:
        """
        Wilson Score 95% Lower Confidence Bound for Bernoulli trials.
        Prevents small-sample over-confidence by scaling with empirical sample evidence.
        """
        if trials <= 0:
            return 0.0
        p_hat = successes / trials
        z = confidence_z
        z2 = z * z
        denominator = 1.0 + (z2 / trials)
        center = p_hat + (z2 / (2.0 * trials))
        margin = z * math.sqrt((p_hat * (1.0 - p_hat) / trials) + (z2 / (4.0 * (trials ** 2))))
        lower = (center - margin) / denominator
        return max(0.0, min(1.0, lower))

    def evaluate_macro_z_score(self, n_recent: int = 30, baseline_mean: float = 2.03, baseline_std: float = 1.90) -> Tuple[float, str]:
        """
        Central Limit Theorem standardized macro-window score:
            Z = (S_n/n - mu) / (sigma / sqrt(n)) ~ N(0, 1)
        """
        if len(self._recent_crashes) < n_recent:
            return 0.0, "INSUFFICIENT_SAMPLES"
        recent = self._recent_crashes[-n_recent:]
        sample_mean = sum(recent) / len(recent)
        std_err = baseline_std / math.sqrt(len(recent))
        if std_err <= 0:
            return 0.0, "ZERO_VARIANCE"
        
        z = (sample_mean - baseline_mean) / std_err
        if z >= 2.5:
            regime = "HOT_MACRO_WINDOW"
        elif z <= -2.5:
            regime = "COLD_MACRO_WINDOW"
        else:
            regime = "NEUTRAL_MACRO_WINDOW"
        return round(z, 2), regime
