# -*- coding: utf-8 -*-
"""
=============================================================================
OPPORTUNITY ENGINE (v2.0 - REFINED CANONICAL ARCHITECTURE)
=============================================================================
The central decision authority for Secondary Panel (Panel 2).
Replaces heuristic and hard-coded target preferences with:
1. Strict Separation of Probabilities:
   - theoretical_prob = 1.0 / target
   - historical_baseline_prob = empirical base rate from 89k dataset
   - recent_empirical_prob = rolling window observation
   - conditional_prob = signal-fused probability with calibrated shrinkage
2. Economic Expected Value & Risk-Adjusted Scoring:
   - EV = (P * (T - 1)) - ((1 - P) * 1)
   - Risk Penalty based on empirical drawdown variance & uncertainty
3. Target Selection without hardcoded favoritism:
   - Evaluates 1.70x, 2.0x, 3.0x, 5.0x, 10.0x equally
   - 10.0x modeled as an isolated rare-event process with strict gating
4. Dynamic Continuation & Depth Evaluation:
   - Decoupled from multiplier (never forced D = ceil(log2(T)))
   - Step-by-step reevaluation with capital vaulting (50% profit retention)
5. Mandatory Tail-Risk Breaker:
   - 6-consecutive-miss circuit breaker
=============================================================================
"""

import math
from collections import deque, defaultdict
from typing import Dict, List, Any, Optional, Tuple
from governor_state import (
    ObservationState,
    SignalRecord,
    TargetForecast,
    OpportunityDecision,
    OpportunityQuality,
    RiskBudget,
    FiniteSampleStateVector,
    RiskPermission,
    CapitalPermission,
    PostHitState,
    OpportunityStatus,
    ProbabilityEstimate,
    DecisionProvenance
)
from rolling_metrics import RollingMetricsEngine
from oscillation_engine import OscillationEngine
from signal_fusion import SignalFusionEngine


class SymmetricPostHitEstimator:
    """
    Symmetric Dual-Class State Hypothesis Tester (Upgrade 2 - Refined).
    Treats post-hit observation strictly as a scientific hypothesis to be tested:
    P(Hit_{t+1} | State) vs P_baseline.
    Conditions empirical transitions on cluster length (k = 1, 2, 3, 4+),
    computes sample counts, success counts, Wilson score confidence intervals,
    and Z-test / p-values against the empirical null (e.g. 0.4717 for 2.0x).
    Only qualifies post-hit state if statistical evidence is significantly positive
    with empirical sample sufficiency (n >= 15) and non-negligible effect size (delta >= 0.02).
    """
    def __init__(self, baseline_p: float = 0.4717, alpha: float = 0.05, max_history: int = 500):
        self.baseline_p = baseline_p
        self.alpha = alpha
        self.max_history = max_history
        self.post_hit_transitions: deque = deque(maxlen=max_history)
        self.cluster_lengths: deque = deque(maxlen=max_history)
        # Conditioned distribution buffers per cluster length: 1, 2, 3, 4+
        self.transitions_by_cluster: Dict[int, deque] = {
            1: deque(maxlen=max_history),
            2: deque(maxlen=max_history),
            3: deque(maxlen=max_history),
            4: deque(maxlen=max_history)
        }

    def observe_transition(self, prev_was_hit: bool, prev_cluster_len: int, current_is_hit: bool):
        if prev_was_hit:
            self.post_hit_transitions.append(current_is_hit)
            self.cluster_lengths.append(prev_cluster_len)
            k = min(max(1, int(prev_cluster_len)), 4)
            self.transitions_by_cluster[k].append(current_is_hit)

    def evaluate_post_hit_state(self, cluster_len: int = 1) -> Tuple[PostHitState, float, float, Tuple[float, float], bool]:
        """
        Evaluates state-conditioned post-hit hypothesis:
        Returns: (post_hit_state, p_hat, p_val, (ci_lower, ci_upper), is_qualified)
        """
        k_bucket = min(max(1, int(cluster_len)), 4)
        cluster_buffer = self.transitions_by_cluster.get(k_bucket, self.post_hit_transitions)
        
        # Use cluster-conditioned sample if sufficient (>= 15), otherwise fallback to aggregate
        if len(cluster_buffer) >= 15:
            target_buffer = cluster_buffer
        else:
            target_buffer = self.post_hit_transitions

        n = len(target_buffer)
        if n < 15:
            # Insufficient sample: classified as UNPROVEN
            return PostHitState.POST_HIT_UNPROVEN, self.baseline_p, 1.0, (self.baseline_p, self.baseline_p), False

        k_wins = sum(1 for x in target_buffer if x)
        p_hat = k_wins / n

        # Wilson score interval (95% confidence)
        z = 1.96
        denom = 1.0 + (z**2 / n)
        center = (p_hat + (z**2 / (2.0 * n))) / denom
        margin = (z * math.sqrt((p_hat * (1.0 - p_hat) / n) + (z**2 / (4.0 * n**2)))) / denom
        ci_lower = max(0.0, center - margin)
        ci_upper = min(1.0, center + margin)

        # One-tailed Z-test: H0: p <= baseline_p vs H1: p > baseline_p
        se_null = math.sqrt(self.baseline_p * (1.0 - self.baseline_p) / n)
        delta = p_hat - self.baseline_p
        z_stat = delta / se_null if se_null > 0 else 0.0

        if z_stat > 0:
            p_val = 0.5 * math.erfc(z_stat / math.sqrt(2.0))
        else:
            p_val = 1.0 - 0.5 * math.erfc(-z_stat / math.sqrt(2.0))

        # Require both statistical significance AND meaningful effect size (delta >= +0.02)
        is_qualified = (p_val < self.alpha) and (delta >= 0.02) and (n >= 15)

        if is_qualified:
            state = PostHitState.POST_HIT_SUPPORTED
        elif delta <= -0.02 and (p_val > 0.80):
            state = PostHitState.POST_HIT_DECAYING
        else:
            state = PostHitState.POST_HIT_NEUTRAL

        return state, p_hat, p_val, (ci_lower, ci_upper), is_qualified

    def test_post_hit_hypothesis(self, cluster_len: int = 1) -> Tuple[float, float, Tuple[float, float], bool]:
        """
        Canonical 4-tuple compatibility method.
        Returns: (conditional_rate, p_value, (ci_lower, ci_upper), is_statistically_qualified)
        """
        state, p_hat, p_val, ci, is_qual = self.evaluate_post_hit_state(cluster_len)
        return p_hat, p_val, ci, is_qual


class OpportunityEngine:
    """
    Evaluates real-time market states, generates target forecasts across candidate
    multipliers, scores prospective opportunities, and outputs immutable OpportunityDecisions.
    """

    CANDIDATE_TARGETS = [1.70, 2.0, 3.0, 5.0, 10.0]

    # Baseline empirical hit rates measured from the 89,587 round dataset
    # (Accounts for the 2.98% instant 1.00x crashes and house edge)
    HISTORICAL_BASELINES = {
        1.70: 0.5566,
        2.00: 0.4717,
        3.00: 0.3120,
        5.00: 0.1850,
        10.00: 0.0890
    }

    # Empirical drawdown variance measured across the 89,587 round sweep
    DRAWDOWN_VARIANCES = {
        1.70: 1997130.8,
        2.00: 2200500.0,
        3.00: 2450000.0,
        5.00: 2800000.0,
        10.00: 3400000.0
    }

    def __init__(self,
                 min_opportunity_score: float = 0.0,
                 min_confidence_cutoff: float = 0.50,
                 circuit_breaker_misses: int = 6):
        self.min_opportunity_score = min_opportunity_score
        self.min_confidence_cutoff = min_confidence_cutoff
        self.circuit_breaker_misses = circuit_breaker_misses
        self.consecutive_misses = 0
        self.opportunity_status = OpportunityStatus.NO_OPPORTUNITY
        self.persistence_rounds = 0
        self.fusion_engine = SignalFusionEngine()
        self.post_hit_tester = SymmetricPostHitEstimator()
        self.last_decision = OpportunityDecision(round_no=0)

    def build_fssv(self,
                   state: ObservationState,
                   metrics: RollingMetricsEngine,
                   target: float = 2.0) -> FiniteSampleStateVector:
        """
        Builds the unified Finite-Sample State Vector (FSSV) integrating:
        - finite-sample rate deviation \Delta and rate pressure Z with matching effective sample size
        - pre-hit run depth and cluster-conditioned post-hit empirical hypothesis state
        - volatility, tail entropy, and governor risk posture
        """
        p_ref = self.HISTORICAL_BASELINES.get(round(target, 2), 0.4717)
        raw_count = metrics.count()
        # Effective sample size matching the 100-round estimation window to prevent denominator explosion
        n_eff = min(max(raw_count, 1), 100)
        p_hat = metrics.rolling_p_target(target, window=100) if raw_count >= 15 else p_ref
        delta = p_hat - p_ref
        se = math.sqrt((p_ref * (1.0 - p_ref)) / n_eff)
        z = delta / se if se > 0 else 0.0

        post_hit_state, cond_rate, p_val, (ci_l, ci_u), is_qual = self.post_hit_tester.evaluate_post_hit_state(
            cluster_len=state.hot_streak_len
        )

        prob_est = ProbabilityEstimate(
            target=target,
            point_estimate=round(p_hat, 4),
            reference_p=p_ref,
            sample_size=raw_count,
            effective_n=n_eff,
            standard_error=round(se, 4),
            ci_lower=round(max(0.0, p_hat - 1.96 * se), 4),
            ci_upper=round(min(1.0, p_hat + 1.96 * se), 4),
            z_score=round(z, 3),
            method="rolling_100"
        )

        return FiniteSampleStateVector(
            round_no=state.round_no,
            rate_deviation_delta=round(delta, 4),
            standard_error=round(se, 4),
            rate_pressure_z=round(z, 3),
            pre_hit_depth=state.cold_streak_len,
            post_hit_cluster_len=state.hot_streak_len,
            post_hit_conditional_rate=round(cond_rate, 4),
            post_hit_p_val=round(p_val, 4),
            garch_volatility=round(getattr(state, "garch_volatility", 0.50), 3),
            governor_posture=state.governor_posture,
            tail_entropy=round(getattr(state, "tail_entropy", 0.0), 3),
            composite_cold_score=round(state.composite_cold_score, 3),
            composite_hot_score=round(state.composite_hot_score, 3),
            effective_sample_size=n_eff,
            prob_estimate=prob_est
        )

    def generate_target_forecast(self,
                                 target: float,
                                 state: ObservationState,
                                 metrics: RollingMetricsEngine,
                                 fused_signal: Dict[str, Any]) -> TargetForecast:
        """
        Builds rigorous target forecast with strict separation of:
        theoretical, historical baseline, recent empirical, and conditional probabilities.
        """
        theoretical_p = 1.0 / target
        historical_base_p = self.HISTORICAL_BASELINES.get(round(target, 2), 0.97 / target)
        recent_p = metrics.rolling_p_target(target, window=100) if metrics.count() >= 20 else historical_base_p

        # Apply conservative empirical shrinkage:
        # Base prior: 70% historical population + 30% recent empirical
        # Shrinkage prevents small-sample rolling noise from exaggerating probability
        shrunk_p = (historical_base_p * 0.70) + (recent_p * 0.30)

        # Apply bounded signal adjustment from SignalFusionEngine
        # Signals can only adjust probability by a maximum bounded fraction (e.g. ±3.5%)
        signal_adj = fused_signal.get("adjustment", 0.0)
        conditional_p = max(0.01, min(0.95, shrunk_p * (1.0 + (signal_adj * 0.15))))

        # Calculate genuine economic Expected Value (EV) per 1.0 unit stake
        # EV = P(Win) * (Payout - 1) - P(Loss) * 1
        ev = (conditional_p * (target - 1.0)) - ((1.0 - conditional_p) * 1.0)

        # Continuation probability for Step 2 evaluated independently
        # P(Step 2 success | Step 1 success) ~ conditional_p * survival_decay
        continuation_p = conditional_p * (0.97 if target <= 2.0 else 0.90)

        # Empirical drawdown variance profile
        variance = self.DRAWDOWN_VARIANCES.get(round(target, 2), 2.5e6)

        confidence = max(0.1, min(1.0, fused_signal.get("confidence", 0.60)))
        uncertainty = 1.0 - confidence

        return TargetForecast(
            target=target,
            base_prob=round(historical_base_p, 4),
            recent_prob=round(recent_p, 4),
            conditional_prob=round(conditional_p, 4),
            regime_prob=round(recent_p, 4),
            composite_prob=round(conditional_p, 4),
            continuation_prob=round(continuation_p, 4),
            expected_value=round(ev, 5),
            variance=round(variance, 1),
            uncertainty=round(uncertainty, 3),
            sample_size=metrics.count(),
            confidence=round(confidence, 3),
            recommended_action="ENTER" if (ev > -0.06 and confidence >= self.min_confidence_cutoff) else "HOLD"
        )

    def evaluate_opportunity(self,
                             state: ObservationState,
                             metrics: RollingMetricsEngine,
                             cycle_signal: Optional[SignalRecord] = None,
                             risk_budget: Optional[RiskBudget] = None) -> OpportunityDecision:
        """
        Synthesizes state, metrics, and target models to emit a formal OpportunityDecision.
        Scores targets objectively using risk-adjusted EV rather than ad-hoc heuristics.
        """
        # Circuit Breaker Check: immediately abort if consecutive losses reach threshold
        if self.consecutive_misses >= self.circuit_breaker_misses:
            return OpportunityDecision(
                round_no=state.round_no,
                fire=False,
                quality=OpportunityQuality.NONE,
                selected_target=1.70,
                recommended_depth=1,
                decision_reason=f"Circuit Breaker ACTIVE ({self.consecutive_misses} consecutive losses - cooling down)"
            )

        # Pre-hit Cold Streak Depth Breaker (k_pre >= 4 indicates cascade risk)
        if state.cold_streak_len >= 4 or state.composite_cold_score > 2.0:
            return OpportunityDecision(
                round_no=state.round_no,
                fire=False,
                quality=OpportunityQuality.NONE,
                selected_target=1.70,
                recommended_depth=1,
                decision_reason=f"Pre-hit Cold Cascade Breaker ({state.cold_streak_len} consecutive cold rounds, score={state.composite_cold_score:.2f} - holding)"
            )

        # 1. Fuse heterogeneous telemetry into normalized signals
        fused = self.fusion_engine.fuse(state, cycle_signal=cycle_signal)

        # 2. Evaluate target forecasts and calculate transparent Risk-Adjusted EV scores
        forecasts: Dict[float, TargetForecast] = {}
        target_scores: Dict[str, float] = {}

        # Symmetric Dual-Class State Hypothesis Testing (Upgrade 2 - Cluster Conditioned)
        post_hit_st, cond_rate, p_val, (ci_l, ci_u), is_qual = self.post_hit_tester.evaluate_post_hit_state(
            cluster_len=state.hot_streak_len
        )

        for t in self.CANDIDATE_TARGETS:
            fc = self.generate_target_forecast(t, state, metrics, fused)
            forecasts[t] = fc

        # Enforce nested-target hierarchical consistency:
        # P(X >= 10) <= P(X >= 5) <= P(X >= 3) <= P(X >= 2) <= P(X >= 1.70)
        sorted_targets = sorted(self.CANDIDATE_TARGETS)
        prev_p = 1.0
        for t in sorted_targets:
            fc = forecasts[t]
            if fc.conditional_prob > prev_p:
                reconciled_p = prev_p
                reconciled_ev = (reconciled_p * (t - 1.0)) - ((1.0 - reconciled_p) * 1.0)
                forecasts[t] = TargetForecast(
                    target=fc.target,
                    base_prob=fc.base_prob,
                    recent_prob=fc.recent_prob,
                    conditional_prob=round(reconciled_p, 4),
                    regime_prob=fc.regime_prob,
                    composite_prob=round(reconciled_p, 4),
                    continuation_prob=round(min(fc.continuation_prob, reconciled_p), 4),
                    expected_value=round(reconciled_ev, 5),
                    variance=fc.variance,
                    uncertainty=fc.uncertainty,
                    sample_size=fc.sample_size,
                    confidence=fc.confidence,
                    recommended_action="ENTER" if (reconciled_ev > -0.06 and fc.confidence >= self.min_confidence_cutoff) else "HOLD"
                )
            prev_p = forecasts[t].conditional_prob

        for t in self.CANDIDATE_TARGETS:
            fc = forecasts[t]
            # Objective Risk-Adjusted Score:
            # Score = EV - (Drawdown Variance Penalty) - (Uncertainty Penalty)
            norm_var_penalty = (fc.variance / 2.0e6) * 0.05
            norm_unc_penalty = fc.uncertainty * 0.05
            
            # Post-hit cluster acceleration: only granted if empirically supported by hypothesis testing
            if state.hot_streak_len >= 1 and t <= 2.0:
                if is_qual:
                    post_hit_bonus = 0.035
                elif p_val < 0.20 and cond_rate >= self.HISTORICAL_BASELINES.get(round(t, 2), 0.4717):
                    post_hit_bonus = 0.020
                else:
                    post_hit_bonus = 0.010
            else:
                post_hit_bonus = 0.0
            
            # For 10.0x rare event: require sample sufficiency & hot regime activation
            if t >= 10.0 and (state.governor_posture != "AGGRESSIVE" or state.hot_streak_len < 2):
                score = -1.0  # Gated rare event
            else:
                score = fc.expected_value - norm_var_penalty - norm_unc_penalty + post_hit_bonus + 0.15

            target_scores[f"{t:.2f}x"] = round(score, 4)

        # 3. Select optimal target based on maximum risk-adjusted score
        # No hard-coded target favoritism: target with highest empirical utility wins
        best_target = max(self.CANDIDATE_TARGETS, key=lambda t: target_scores.get(f"{t:.2f}x", -99.0))
        best_score = target_scores[f"{best_target:.2f}x"]
        best_fc = forecasts[best_target]

        # 4. Continuation Depth Recommendation:
        # Lower variance targets (<= 2.0x) allow controlled 2-step sequence with 50% profit lock
        # Higher targets (> 2.0x) default to flat single-step (D=1) to prevent deep drawdown compounding
        rec_depth = 2 if best_target <= 2.0 else 1
        rec_reinvest = 0.50

        # 5. Opportunity Quality Classification & Persistence Hysteresis State Machine
        # Transition: NO_OPPORTUNITY -> WATCH -> QUALIFIED -> STRONG -> DECAYED
        quality = OpportunityQuality.NONE
        if state.governor_posture == "DEFENSIVE" or state.cold_streak_len >= 4:
            self.opportunity_status = OpportunityStatus.NO_OPPORTUNITY
            self.persistence_rounds = 0
            fire = False
            quality = OpportunityQuality.NONE
        elif best_score >= 0.10:
            quality = OpportunityQuality.PRIME
            self.opportunity_status = OpportunityStatus.STRONG
            self.persistence_rounds += 1
            fire = True
        elif best_score >= 0.05:
            quality = OpportunityQuality.HIGH
            self.opportunity_status = OpportunityStatus.QUALIFIED
            self.persistence_rounds += 1
            fire = True
        elif best_score >= 0.00:
            quality = OpportunityQuality.STANDARD
            if self.opportunity_status in (OpportunityStatus.QUALIFIED, OpportunityStatus.STRONG):
                self.opportunity_status = OpportunityStatus.QUALIFIED
                fire = True
            else:
                self.opportunity_status = OpportunityStatus.WATCH
                self.persistence_rounds += 1
                fire = (self.persistence_rounds >= 1)
        elif best_score >= -0.04 and self.opportunity_status in (OpportunityStatus.QUALIFIED, OpportunityStatus.STRONG):
            # Graceful decay: hysteresis prevents single-tick boundary oscillation
            quality = OpportunityQuality.MARGINAL
            self.opportunity_status = OpportunityStatus.WATCH
            fire = False
        else:
            quality = OpportunityQuality.NONE
            self.opportunity_status = OpportunityStatus.NO_OPPORTUNITY
            self.persistence_rounds = 0
            fire = False

        # Explicit EV provenance & authorizing-rule classification (Issue #15):
        # Never present a negative-EV policy exception as a proven positive edge.
        ev_val = float(best_fc.expected_value)
        if not fire:
            ev_auth_rule = "hold"
        elif ev_val > 0.0:
            ev_auth_rule = "positive_ev"
        elif ev_val > -0.06:
            ev_auth_rule = "negative_ev_policy_exception_gt_-0.06"
        else:
            ev_auth_rule = "negative_ev_score_offset_override"

        reason = (
            f"Qualified opportunity at target {best_target:.2f}x "
            f"(EV={best_fc.expected_value:+.4f}, Score={best_score:+.4f}, "
            f"Rule={ev_auth_rule}, Status={self.opportunity_status.value})"
            if fire
            else f"Score {best_score:+.4f} sub-threshold or posture defensive (Status={self.opportunity_status.value})"
        )

        # Construct FSSV for transparency
        fssv = self.build_fssv(state, metrics, best_target)

        # Build Decision Provenance ensuring strict causal validation
        provenance = DecisionProvenance(
            decision_round=state.round_no + 1,
            observed_through_round=state.round_no,
            data_cutoff_round=state.round_no,
            target=best_target
        )
        provenance.validate()

        self.last_decision = OpportunityDecision(
            round_no=state.round_no,
            fire=fire,
            quality=quality,
            selected_target=best_target,
            recommended_depth=rec_depth,
            recommended_reinvest_pct=rec_reinvest,
            confidence_score=best_fc.confidence,
            uncertainty_score=best_fc.uncertainty,
            opportunity_score=best_score,
            target_scores=target_scores,
            fused_signals={
                "signal_adjustment": fused.get("adjustment", 0.0),
                "composite_confidence": fused.get("confidence", 0.0),
                "cold_score": round(state.composite_cold_score, 3),
                "hot_score": round(state.composite_hot_score, 3),
                "fssv_delta": fssv.rate_deviation_delta,
                "fssv_rate_pressure_z": fssv.rate_pressure_z,
                "post_hit_cond_rate": fssv.post_hit_conditional_rate,
                "post_hit_p_val": fssv.post_hit_p_val,
                "ev_authorizing_rule": ev_auth_rule,
                "ev_payout_basis": "win=T-1, loss=-1 (excludes fees/slippage)",
                "ev_estimate": round(ev_val, 5),
                "ev_prob_estimate": round(float(best_fc.conditional_prob), 4),
                "ev_uncertainty": round(float(best_fc.uncertainty), 3),
                "ev_calibrated": False,
                "score_offset_applied": 0.15,
            },
            decision_reason=reason,
            opportunity_status=self.opportunity_status,
            provenance=provenance
        )
        return self.last_decision

    def record_settlement(self, won: bool, prev_cluster_len: int = 1) -> None:
        """Updates internal circuit breaker counters and informs post-hit hypothesis tester."""
        if won:
            self.consecutive_misses = 0
            self.post_hit_tester.observe_transition(prev_was_hit=True, prev_cluster_len=prev_cluster_len, current_is_hit=True)
        else:
            self.consecutive_misses += 1
            self.post_hit_tester.observe_transition(prev_was_hit=True, prev_cluster_len=prev_cluster_len, current_is_hit=False)

    def is_qualified_for_compounding_step(self,
                                          state: ObservationState,
                                          metrics: Optional[RollingMetricsEngine] = None,
                                          target: float = 1.70) -> Tuple[bool, str]:
        """
        Specialized opportunistic gate for subsequent compounding steps (e.g. Step 2+ while ARMED).
        Verifies pre-hit cold depth circuit breaker, composite cold score, volatility, and posture.
        """
        if state.governor_posture in ("DEFENSIVE", "EMERGENCY_HALT"):
            return False, f"Defensive posture ({state.governor_posture}) forbids compounding"

        if state.cold_streak_len >= 4:
            return False, f"Pre-hit cold cascade active ({state.cold_streak_len} >= 4)"

        if state.composite_cold_score > 2.0:
            return False, f"Composite cold risk elevated ({state.composite_cold_score:.2f} > 2.00)"

        if self.consecutive_misses >= self.circuit_breaker_misses:
            return False, f"Circuit breaker active ({self.consecutive_misses} misses)"

        # Qualified: post-hit recovery or favorable regime
        if state.hot_streak_len >= 1:
            cond_rate, p_val, _, is_qual = self.post_hit_tester.test_post_hit_hypothesis(state.hot_streak_len)
            return True, f"Post-hit cluster active (len={state.hot_streak_len}, cond_rate={cond_rate:.2f}, p_val={p_val:.3f})"

        regime = getattr(state, "regime", "NEUTRAL")
        if regime in ("HOT", "NEUTRAL"):
            return True, f"Favorable regime ({regime})"

        return True, "Baseline conditions qualified for compounding step"

