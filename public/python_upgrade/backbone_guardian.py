#!/usr/bin/env python3
"""
backbone_guardian.py — Principled Spike Timing, Bankroll Runway Sizing &
Autonomous Backbone Change-Point Defense.

Pure Python 3 stdlib compatible (zero mandatory third-party dependency crash),
with optional numpy/pandas integration and CLI real-archive analyzer:
  python backbone_guardian.py --archive round_data/all_rounds.jsonl
"""

from __future__ import annotations

import argparse
import json
import math
import os
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence, Tuple

from signal_hit_timing import (
    DEFAULT_GAP_CENSOR_SEC,
    DEFAULT_HOUSE_EDGE,
    DEFAULT_TRACKED_T,
    SignalHitTimingCalibrator,
    _compute_gap_stats,
    _parse_ts_epoch,
)

try:
    from cockpit_config import (
        CockpitConfigManager,
        WAVE_POST_OUTAGE,
        WAVE_SUB2X_GRIND,
    )
except ImportError:
    CockpitConfigManager = None  # type: ignore[assignment]
    WAVE_POST_OUTAGE = "POST_OUTAGE_REWARM"
    WAVE_SUB2X_GRIND = "SUB2X_GRIND"


# =============================================================================
# Statistical Helpers (Exact & Asymptotic, Stdlib-Clean)
# =============================================================================
def wilson_ci(hits: int, total: int, z: float = 1.959963984540054) -> Tuple[float, float, float]:
    """Return (p_hat, lower, upper) Wilson score confidence interval."""
    if total <= 0:
        return 0.0, 0.0, 1.0
    p = max(0.0, min(1.0, hits / float(total)))
    n = float(total)
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    margin = (z * math.sqrt((p * (1.0 - p) / n) + (z2 / (4.0 * n * n)))) / denom
    return p, max(0.0, center - margin), min(1.0, center + margin)


def two_proportion_z_pvalue(hits_a: int, n_a: int, hits_b: int, n_b: int) -> Tuple[float, float]:
    """Two-sided pooled Z-test comparing proportion a vs proportion b. Returns (z, p_value)."""
    if n_a <= 0 or n_b <= 0:
        return 0.0, 1.0
    p_pool = (hits_a + hits_b) / float(n_a + n_b)
    if p_pool <= 0.0 or p_pool >= 1.0:
        return 0.0, 1.0
    se = math.sqrt(p_pool * (1.0 - p_pool) * (1.0 / n_a + 1.0 / n_b))
    if se <= 0.0:
        return 0.0, 1.0
    z = ((hits_a / float(n_a)) - (hits_b / float(n_b))) / se
    p_val = math.erfc(abs(z) / math.sqrt(2.0))
    return z, min(1.0, max(0.0, p_val))


def benjamini_hochberg(p_values: Sequence[float]) -> List[float]:
    """Return Benjamini-Hochberg FDR-adjusted q-values in original index order."""
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda kv: kv[1])
    q_raw = [1.0] * m
    prev_min = 1.0
    for rank_rev in range(m - 1, -1, -1):
        orig_idx, p = indexed[rank_rev]
        rank = rank_rev + 1
        adj = min(prev_min, (p * m) / float(rank))
        prev_min = adj
        q_raw[orig_idx] = min(1.0, max(0.0, adj))
    return q_raw


def ks_stat_vs_pareto(crashes: Sequence[float], house_edge: float = 0.03) -> Tuple[float, float]:
    """
    One-sample Kolmogorov-Smirnov D-statistic and asymptotic p-value comparing
    empirical crash multipliers against baseline survival P(X >= x) = min(1, (1 - e)/x).
    """
    n = len(crashes)
    if n < 20:
        return 0.0, 1.0
    valid = sorted(float(c) for c in crashes if c is not None and math.isfinite(float(c)) and float(c) >= 1.0)
    n = len(valid)
    if n < 20:
        return 0.0, 1.0

    r = max(0.5, min(0.999, 1.0 - float(house_edge)))
    d_max = 0.0
    for i, x in enumerate(valid):
        # F_0(x) = 1 - P(X >= x)
        f0 = 0.0 if x < r else (1.0 - r / x)
        f0 = max(0.0, min(1.0, f0))
        emp_hi = (i + 1) / float(n)
        emp_lo = i / float(n)
        d_max = max(d_max, abs(emp_hi - f0), abs(f0 - emp_lo))

    # Asymptotic Kolmogorov distribution approximation
    lam = (math.sqrt(n) + 0.12 + 0.11 / math.sqrt(n)) * d_max
    if lam <= 0.0:
        return d_max, 1.0
    # Guard large exponent
    s = 0.0
    for k in range(1, 101):
        term = ((-1.0) ** (k - 1)) * math.exp(-2.0 * (k * k) * (lam * lam))
        s += term
        if abs(term) < 1e-12:
            break
    p_val = max(0.0, min(1.0, 2.0 * s))
    return d_max, p_val


def lag1_autocorrelation(values: Sequence[float]) -> Tuple[float, float]:
    """Compute lag-1 Pearson autocorrelation rho_1 and Z-stat (Bartlett SE = 1/sqrt(n))."""
    n = len(values)
    if n < 30:
        return 0.0, 0.0
    mean_v = sum(values) / float(n)
    denom = sum((x - mean_v) ** 2 for x in values)
    if denom <= 1e-12:
        return 0.0, 0.0
    num = sum((values[i] - mean_v) * (values[i - 1] - mean_v) for i in range(1, n))
    rho = num / denom
    z = rho * math.sqrt(float(n))
    return rho, z


# =============================================================================
# Quantitative 1 Unit / Round Campaign & Risk-of-Ruin Schedule (Closed-Form + DP)
# =============================================================================
def campaign_metrics_for_cap(
    target_mult: float,
    hit_prob: float,
    n_max: int,
) -> Dict[str, float]:
    """
    Exact analytical metrics for a flat 1-unit/round campaign aiming at `target_mult`
    with stop-cap `n_max` rounds (stops immediately upon first hit >= target_mult or
    after `n_max` consecutive misses).

    On a hit: gross payout = target_mult, net round profit = +(target_mult - 1).
    On a miss: net round profit = -1.
    """
    t = max(1.01, float(target_mult))
    p = max(1e-6, min(0.999999, float(hit_prob)))
    q = 1.0 - p
    cap = max(1, int(n_max))

    p_hit_campaign = 1.0 - (q ** cap)
    p_fail_campaign = q ** cap
    expected_rounds = p_hit_campaign / p  # Wald finite truncated geometric expectation
    expected_ev_per_round = t * p - 1.0
    expected_ev_campaign = expected_rounds * expected_ev_per_round

    # Exact second moment of net campaign PnL over discrete stopping outcomes {1..cap, fail}
    ev_net = expected_ev_campaign
    e_sq = 0.0
    for k in range(1, cap + 1):
        pk = (q ** (k - 1)) * p
        net_k = t - float(k)  # +t payout minus k 1u stakes
        e_sq += pk * (net_k * net_k)
    net_fail = -float(cap)
    e_sq += p_fail_campaign * (net_fail * net_fail)
    sd_campaign = math.sqrt(max(0.0, e_sq - ev_net * ev_net))

    return {
        "target_mult": t,
        "p_hit": p,
        "n_max": cap,
        "p_campaign_win": round(p_hit_campaign, 5),
        "p_campaign_fail": round(p_fail_campaign, 5),
        "expected_rounds": round(expected_rounds, 2),
        "max_drawdown_campaign": float(cap),
        "ev_per_campaign": round(expected_ev_campaign, 4),
        "ev_per_round": round(expected_ev_per_round, 5),
        "sd_per_campaign": round(sd_campaign, 3),
        "net_win_on_round_1": round(t - 1.0, 2),
        "break_even_round": int(math.floor(t - 1.0)),
    }


def exact_multi_campaign_ruin_prob(
    target_mult: float,
    hit_prob: float,
    n_max: int,
    bankroll_units: int,
    num_campaigns: int = 25,
) -> float:
    """
    Fast dynamic-programming survival/ruin calculation for running up to
    `num_campaigns` campaigns starting with `bankroll_units` units at 1 unit/round.
    Ruin occurs whenever bankroll drops <= 0. States exceeding max remaining
    worst-case loss `(num_campaigns - step) * n_max` are safe-absorbing (zero future ruin).
    Uses exact 1-unit resolution when `n_max <= 40` and conservative quantized resolution
    otherwise so full sizing schedules evaluate in milliseconds.
    """
    b0 = int(bankroll_units)
    cap = max(1, int(n_max))
    n_camp = max(1, int(num_campaigns))
    if b0 <= 0:
        return 1.0
    if b0 > n_camp * cap:
        return 0.0

    p = max(1e-6, min(0.999999, float(hit_prob)))
    q = 1.0 - p
    t_int = int(round(target_mult))

    if b0 < cap:
        # Cannot survive a full miss-cap campaign on first campaign
        return round(q ** b0, 6)

    # Quantize step only for wide caps so state space stays compact while staying conservative
    step = 1 if (cap <= 40 and n_camp * cap <= 800) else max(1, cap // 25)
    b0_u = max(1, b0 // step)
    cap_u = int(math.ceil(cap / float(step)))

    # Group campaign outcomes onto quantized delta grid (conservative floor on delta)
    grouped: Dict[int, float] = {}
    for k in range(1, cap + 1):
        pk = (q ** (k - 1)) * p
        delta_raw = t_int - k
        du = delta_raw // step if delta_raw >= 0 else -int(math.ceil((-delta_raw) / float(step)))
        grouped[du] = grouped.get(du, 0.0) + pk
    grouped[-cap_u] = grouped.get(-cap_u, 0.0) + (q ** cap)

    pos_outcomes = [(du, pr) for du, pr in grouped.items() if pr > 1e-12]
    max_pos_du = max((du for du, _ in pos_outcomes if du > 0), default=0)

    # State array indexed 0..max_safe_u (0 represents <=0 ruined; > rem_max_loss is safe-absorbing)
    state_cap = n_camp * cap_u
    dp: Dict[int, float] = {min(b0_u, state_cap + 1): 1.0}
    ruin_prob = 0.0

    for step_idx in range(n_camp):
        rem_loss_bound = (n_camp - step_idx - 1) * cap_u
        nxt: Dict[int, float] = {}
        for u, prob_u in dp.items():
            if prob_u < 1e-11:
                continue
            if u <= 0:
                ruin_prob += prob_u
                continue
            if u > (n_camp - step_idx) * cap_u:
                # Strictly impossible to bust across remaining campaigns
                continue
            for du, p_out in pos_outcomes:
                nu = u + du
                if nu <= 0:
                    ruin_prob += prob_u * p_out
                elif nu <= rem_loss_bound:
                    nxt[nu] = nxt.get(nu, 0.0) + prob_u * p_out
        dp = nxt
        if not dp:
            break

    return min(1.0, max(0.0, round(ruin_prob, 6)))


def required_bankroll_for_ruin_budget(
    target_mult: float,
    hit_prob: float,
    n_max: int,
    max_ruin_prob: float = 0.05,
    num_campaigns: int = 25,
) -> int:
    """Binary search minimum bankroll reserve (units) keeping ruin <= `max_ruin_prob`."""
    cap = max(1, int(n_max))
    n_camp = max(1, int(num_campaigns))
    lo = cap
    hi = min(n_camp * cap, max(lo + 50, cap * 8))
    while (
        exact_multi_campaign_ruin_prob(target_mult, hit_prob, cap, hi, n_camp) > max_ruin_prob
        and hi < n_camp * cap
    ):
        hi = min(n_camp * cap, hi * 2)

    ans = hi
    step_tol = max(1, cap // 25)
    while (hi - lo) >= step_tol:
        mid = (lo + hi) // 2
        r = exact_multi_campaign_ruin_prob(target_mult, hit_prob, cap, mid, n_camp)
        if r <= max_ruin_prob:
            ans = mid
            hi = mid - 1
        else:
            lo = mid + 1
    return ans


def compute_campaign_schedule(
    target_mult: float,
    gap_stats: Optional[Dict[str, Any]] = None,
    house_edge: float = 0.03,
    num_campaigns: int = 25,
) -> Dict[str, Any]:
    """
    Generate the complete non-trial-and-error 1 unit/round sizing & risk-of-ruin
    schedule across p10, median, mean, break-even, p90, mean+1SD, and mean+2SD regimes.
    """
    t = float(target_mult)
    theo_p = max(1e-6, (1.0 - float(house_edge)) / t)
    emp_mean = float((gap_stats or {}).get("mean") or 0.0)
    emp_med = float((gap_stats or {}).get("median") or 0.0)
    emp_sd = float((gap_stats or {}).get("sd") or 0.0)
    emp_se = float((gap_stats or {}).get("se") or 0.0)
    emp_p10 = float((gap_stats or {}).get("p10") or 0.0)
    emp_p90 = float((gap_stats or {}).get("p90") or 0.0)
    emp_n = int((gap_stats or {}).get("n") or 0)

    # Conservative Bayesian shrinkage toward theoretical house-edge rate:
    # pseudo-count weight = 2000 rounds (or equivalent ~20-40 hits worth of prior).
    prior_rounds = 2000.0
    obs_rounds_approx = emp_n * emp_mean if (emp_n > 0 and emp_mean > 0.0) else 0.0
    if obs_rounds_approx > 0.0:
        p_shrunk = (emp_n + prior_rounds * theo_p) / (obs_rounds_approx + prior_rounds)
        # Worst-case lower 1-SE / 1.96-SE conservative probability bound
        mean_upper = emp_mean + 1.96 * emp_se if emp_se > 0 else emp_mean
        p_lcb = min(theo_p, 1.0 / mean_upper) if mean_upper > 0 else theo_p
    else:
        p_shrunk = theo_p
        p_lcb = theo_p * 0.90

    # Derive regime stop-caps
    base_mean = emp_mean if emp_mean > 1.0 else (1.0 / theo_p)
    base_sd = emp_sd if emp_sd > 1.0 else math.sqrt((1.0 - theo_p) / (theo_p * theo_p))
    base_med = emp_med if emp_med >= 1.0 else max(1.0, round(math.log(2.0) * base_mean))
    base_p10 = emp_p10 if emp_p10 >= 1.0 else max(1.0, round(-math.log(0.90) * base_mean))
    base_p90 = emp_p90 if emp_p90 >= 1.0 else max(1.0, round(-math.log(0.10) * base_mean))

    regimes = [
        ("Early Cluster (p10)", max(1, int(round(base_p10)))),
        ("Median Window (med)", max(2, int(round(base_med)))),
        ("Break-Even Cap (T-1)", max(2, int(round(t - 1.0)))),
        ("Expected Mean (mean)", max(2, int(round(base_mean)))),
        ("Tail Quantile (p90)", max(2, int(round(base_p90)))),
        ("Stress 1-Sigma (mean+1SD)", max(2, int(round(base_mean + base_sd)))),
        ("Extreme 2-Sigma (mean+2SD)", max(2, int(round(base_mean + 2.0 * base_sd)))),
    ]

    schedule_rows: List[Dict[str, Any]] = []
    for label, cap in regimes:
        m = campaign_metrics_for_cap(t, p_shrunk, cap)
        m_lcb = campaign_metrics_for_cap(t, p_lcb, cap)
        b_5pct = required_bankroll_for_ruin_budget(t, p_lcb, cap, max_ruin_prob=0.05, num_campaigns=num_campaigns)
        b_1pct = required_bankroll_for_ruin_budget(t, p_lcb, cap, max_ruin_prob=0.01, num_campaigns=num_campaigns)
        m["regime"] = label
        m["miss_tolerance_rounds"] = cap
        m["ev_campaign_lcb"] = m_lcb["ev_per_campaign"]
        m["bankroll_5pct_ruin"] = b_5pct
        m["bankroll_1pct_ruin"] = b_1pct
        schedule_rows.append(m)

    return {
        "target_mult": t,
        "theoretical_p": round(theo_p, 6),
        "shrunk_p": round(p_shrunk, 6),
        "conservative_lcb_p": round(p_lcb, 6),
        "empirical_n": emp_n,
        "empirical_mean": round(base_mean, 2),
        "empirical_sd": round(base_sd, 2),
        "empirical_se": round(emp_se, 2),
        "num_campaigns_horizon": num_campaigns,
        "regimes": schedule_rows,
    }


# =============================================================================
# Autonomous Backbone Regime & Drift Guardian
# =============================================================================
POSTURE_NORMAL = "NORMAL"
POSTURE_CAUTIOUS = "CAUTIOUS"
POSTURE_DEFENSIVE = "DEFENSIVE"
POSTURE_STAND_DOWN = "STAND-DOWN"

POSTURE_EXPOSURE = {
    POSTURE_NORMAL: 1.0,
    POSTURE_CAUTIOUS: 0.50,
    POSTURE_DEFENSIVE: 0.25,
    POSTURE_STAND_DOWN: 0.0,
}

POSTURE_CAP_MULT = {
    POSTURE_NORMAL: 1.0,
    POSTURE_CAUTIOUS: 0.75,
    POSTURE_DEFENSIVE: 0.50,
    POSTURE_STAND_DOWN: 0.0,
}


class BackboneGuardian:
    """
    Autonomous multi-channel backbone change-point & calibration-drift guardian.

    Detects underlying sequence shifts (tightened house edge, tail expansion,
    CDF deformation, serial autocorrelation, or corrupted/discontinuous feed)
    using sequential two-sided CUSUM/Page-Hinkley, KS/ACF checks, gap Z-scores,
    and Brier calibration divergence, enforcing automatic capital posture defense
    with hysteresis and re-validation lock.
    """

    def __init__(
        self,
        house_edge: float = 0.03,
        monitored_thresholds: Sequence[float] = (2.0, 10.0, 50.0, 100.0),
        rolling_window: int = 500,
        cusum_caution: float = 3.2,
        cusum_stand_down: float = 5.5,
        cusum_caution_exit: float = 2.3,
        cusum_stand_down_exit: float = 4.0,
        min_dwell_rounds: int = 12,
        revalidation_rounds: int = 120,
        gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
    ):
        self.house_edge = float(house_edge)
        self.monitored_thresholds = tuple(float(t) for t in monitored_thresholds)
        self.rolling_window = max(100, int(rolling_window))
        self.cusum_caution = float(cusum_caution)
        self.cusum_stand_down = float(cusum_stand_down)
        self.cusum_caution_exit = min(self.cusum_caution, float(cusum_caution_exit))
        self.cusum_stand_down_exit = min(self.cusum_stand_down, float(cusum_stand_down_exit))
        self.min_dwell_rounds = max(1, int(min_dwell_rounds))
        self.revalidation_rounds = max(30, int(revalidation_rounds))
        self.gap_censor_sec = float(gap_censor_sec)

        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._last_round_idx: int = 0
            self._last_ts_epoch: Optional[float] = None
            self._rounds_seen: int = 0

            # Baseline hit probabilities & expected gap statistics
            self._baseline_p: Dict[float, float] = {
                t: max(1e-5, min(0.99, (1.0 - self.house_edge) / t))
                for t in self.monitored_thresholds
            }
            self._baseline_mean_gap: Dict[float, float] = {
                t: 1.0 / self._baseline_p[t] for t in self.monitored_thresholds
            }
            self._baseline_se_gap: Dict[float, float] = {
                t: 0.0 for t in self.monitored_thresholds
            }
            self._baseline_p90_gap: Dict[float, float] = {
                t: -math.log(0.10) / self._baseline_p[t] for t in self.monitored_thresholds
            }

            # Two-sided CUSUM accumulators per threshold
            self._cusum_cold: Dict[float, float] = {t: 0.0 for t in self.monitored_thresholds}
            self._cusum_hot: Dict[float, float] = {t: 0.0 for t in self.monitored_thresholds}

            # Live gap state inside continuous segments
            self._last_hit_round: Dict[float, Optional[int]] = {t: None for t in self.monitored_thresholds}
            self._recent_gaps: Dict[float, Deque[int]] = {
                t: deque(maxlen=100) for t in self.monitored_thresholds
            }

            # Rolling round buffers
            self._crashes: Deque[float] = deque(maxlen=self.rolling_window)
            self._log_crashes: Deque[float] = deque(maxlen=self.rolling_window)
            self._vol_valid: Deque[bool] = deque(maxlen=self.rolling_window)
            self._gap_breaks: Deque[bool] = deque(maxlen=self.rolling_window)

            # Posture state machine & Schmitt-trigger hysteresis
            self.posture: str = POSTURE_NORMAL
            self._posture_dwell: int = 0
            self._clean_streak: int = 0
            self._stand_down_reason: str = ""
            self._shtc_drift_z: float = 0.0
            self._last_snapshot: Dict[str, Any] = self._build_snapshot_unlocked()

    def set_baseline(
        self,
        baseline_gaps_by_t: Optional[Dict[float, Dict[str, Any]]] = None,
        shrinkage_rounds: float = 2500.0,
    ) -> None:
        """
        Calibrate guardian baseline from validated empirical SHTC gap stats
        shrunk toward theoretical Provably Fair rates (non-trial-and-error).
        """
        if not baseline_gaps_by_t:
            return
        with self._lock:
            for t in self.monitored_thresholds:
                st = baseline_gaps_by_t.get(t)
                if not st:
                    continue
                n = int(st.get("n") or 0)
                mean_v = float(st.get("mean") or 0.0)
                se_v = float(st.get("se") or 0.0)
                p90_v = float(st.get("p90") or 0.0)
                theo_p = (1.0 - self.house_edge) / t
                if n >= 10 and mean_v > 1.0:
                    obs_r = n * mean_v
                    p_shrunk = (n + shrinkage_rounds * theo_p) / (obs_r + shrinkage_rounds)
                    self._baseline_p[t] = max(1e-5, min(0.99, p_shrunk))
                    self._baseline_mean_gap[t] = 1.0 / self._baseline_p[t]
                    self._baseline_se_gap[t] = se_v
                    if p90_v > 0.0:
                        self._baseline_p90_gap[t] = p90_v

    def observe(
        self,
        crash: float,
        round_idx: int,
        ts_epoch: Optional[float] = None,
        vol_valid: bool = True,
        gap_sec: Optional[float] = None,
        shtc_drift_z: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Incrementally update all guardian channels and evaluate posture."""
        try:
            c_val = float(crash)
        except (TypeError, ValueError):
            return self.get_status()
        if not math.isfinite(c_val) or c_val <= 0.0:
            return self.get_status()

        with self._lock:
            r_idx = int(round_idx)
            if r_idx <= self._last_round_idx:
                return self._last_snapshot

            is_gap_break = False
            if gap_sec is not None and float(gap_sec) > self.gap_censor_sec:
                is_gap_break = True
            elif ts_epoch is not None and self._last_ts_epoch is not None:
                if (float(ts_epoch) - self._last_ts_epoch) > self.gap_censor_sec:
                    is_gap_break = True
            elif self._last_round_idx > 0 and (r_idx - self._last_round_idx) > 1:
                is_gap_break = True

            # On a feed disconnect gap, censor live gap anchors to avoid false drought alarms
            if is_gap_break:
                for t in self.monitored_thresholds:
                    self._last_hit_round[t] = None

            self._rounds_seen += 1
            self._crashes.append(c_val)
            self._log_crashes.append(math.log(max(1.0, c_val)))
            self._vol_valid.append(bool(vol_valid))
            self._gap_breaks.append(bool(is_gap_break))
            if shtc_drift_z is not None and math.isfinite(float(shtc_drift_z)):
                self._shtc_drift_z = float(shtc_drift_z)

            # Update CUSUM & inter-hit gaps across monitored thresholds
            for t in self.monitored_thresholds:
                p0 = self._baseline_p[t]
                p_cold = max(1e-5, p0 * 0.78)
                p_hot = min(0.99, p0 * 1.28)
                hit = c_val >= t

                # Exact Bernoulli log-likelihood-ratio CUSUM updates
                if hit:
                    llr_cold = math.log(p_cold / p0)
                    llr_hot = math.log(p_hot / p0)
                else:
                    llr_cold = math.log((1.0 - p_cold) / (1.0 - p0))
                    llr_hot = math.log((1.0 - p_hot) / (1.0 - p0))

                self._cusum_cold[t] = max(0.0, self._cusum_cold[t] + llr_cold)
                self._cusum_hot[t] = max(0.0, self._cusum_hot[t] + llr_hot)

                if hit:
                    prev_h = self._last_hit_round[t]
                    if prev_h is not None and not is_gap_break:
                        g = r_idx - prev_h
                        if g >= 1:
                            self._recent_gaps[t].append(g)
                    self._last_hit_round[t] = r_idx

            self._last_round_idx = r_idx
            if ts_epoch is not None:
                self._last_ts_epoch = float(ts_epoch)

            self._evaluate_posture_unlocked()
            self._last_snapshot = self._build_snapshot_unlocked()
            return self._last_snapshot

    def _evaluate_posture_unlocked(self) -> None:
        alarms: List[str] = []
        warnings: List[str] = []
        in_elevated = self.posture in (POSTURE_CAUTIOUS, POSTURE_DEFENSIVE, POSTURE_STAND_DOWN)
        caution_thr = self.cusum_caution_exit if in_elevated else self.cusum_caution
        sd_thr = self.cusum_stand_down_exit if self.posture == POSTURE_STAND_DOWN else self.cusum_stand_down

        # Channel 1: CUSUM Cold & Hot shift alarms (with Schmitt hysteresis bands)
        max_cusum_cold = max(self._cusum_cold.values()) if self._cusum_cold else 0.0
        for t, s_val in self._cusum_cold.items():
            if s_val >= sd_thr:
                alarms.append(f"CUSUM_COLD_{t:g}x={s_val:.2f}")
            elif s_val >= caution_thr:
                warnings.append(f"CUSUM_COLD_{t:g}x={s_val:.2f}")
        for t, s_val in self._cusum_hot.items():
            if s_val >= self.cusum_stand_down * 1.15:
                warnings.append(f"CUSUM_HOT_{t:g}x={s_val:.2f}")

        # Channel 2: Inter-arrival drought / mean-gap Z-drift on 50x & 100x
        for t in (50.0, 100.0):
            if t not in self._recent_gaps:
                continue
            last_h = self._last_hit_round.get(t)
            if last_h is not None:
                live_dry = max(0, self._last_round_idx - last_h)
                p90_0 = self._baseline_p90_gap.get(t, 150.0)
                if live_dry >= 2.2 * p90_0:
                    alarms.append(f"DROUGHT_{t:g}x={live_dry}>{2.2*p90_0:.0f}")
                elif live_dry >= 1.35 * p90_0:
                    warnings.append(f"OVERDUE_{t:g}x={live_dry}")
            g_list = list(self._recent_gaps[t])
            if len(g_list) >= 12:
                st = _compute_gap_stats(g_list)
                mu0 = self._baseline_mean_gap.get(t, t / (1.0 - self.house_edge))
                se0 = self._baseline_se_gap.get(t, 0.0)
                denom = math.sqrt(st["se"] ** 2 + se0 ** 2)
                if denom > 0.0:
                    z_gap = (st["mean"] - mu0) / denom
                    if z_gap >= 2.8:
                        alarms.append(f"GAP_Z_{t:g}x={z_gap:+.2f}")
                    elif z_gap >= 1.96:
                        warnings.append(f"GAP_Z_{t:g}x={z_gap:+.2f}")

        if abs(self._shtc_drift_z) >= 2.8:
            warnings.append(f"SHTC_DRIFT_Z={self._shtc_drift_z:+.2f}")

        # Channel 3: KS CDF Drift & Lag-1 Autocorrelation on rolling log-crashes
        ks_d, ks_p = ks_stat_vs_pareto(list(self._crashes), house_edge=self.house_edge)
        rho1, rho_z = lag1_autocorrelation(list(self._log_crashes))
        if len(self._crashes) >= 120:
            if ks_p < 0.002:
                alarms.append(f"KS_DRIFT(D={ks_d:.3f},p={ks_p:.4f})")
            elif ks_p < 0.02:
                warnings.append(f"KS_WARN(D={ks_d:.3f},p={ks_p:.3f})")
            if abs(rho_z) >= 3.2:
                alarms.append(f"ACF1_DEP(rho={rho1:+.3f},Z={rho_z:+.2f})")
            elif abs(rho_z) >= 2.2:
                warnings.append(f"ACF1_WARN(rho={rho1:+.3f},Z={rho_z:+.2f})")

        # Channel 4: Feed Continuity & Bets-Vol Dropout Rate
        n_w = len(self._gap_breaks)
        gap_break_cnt = sum(1 for g in self._gap_breaks if g)
        vol_drop_rate = (sum(1 for v in self._vol_valid if not v) / float(n_w)) if n_w > 0 else 0.0
        if gap_break_cnt >= 3:
            warnings.append(f"FEED_GAPS={gap_break_cnt}")
        if n_w >= 50 and vol_drop_rate >= 0.35:
            warnings.append(f"VOL_DROPOUT={vol_drop_rate*100:.0f}%")

        # Channel 5: Calibration Divergence (Brier/Z on 2.0x baseline)
        if len(self._crashes) >= 100:
            p2_0 = self._baseline_p.get(2.0, 0.485)
            hits2 = sum(1 for c in self._crashes if c >= 2.0)
            n_c = len(self._crashes)
            p2_obs = hits2 / float(n_c)
            se2 = math.sqrt(p2_0 * (1.0 - p2_0) / float(n_c))
            cal_z = (p2_obs - p2_0) / se2 if se2 > 0 else 0.0
            if cal_z <= -3.0:
                alarms.append(f"CAL_DIV_2x(Z={cal_z:+.2f})")
            elif cal_z <= -2.0:
                warnings.append(f"CAL_WARN_2x(Z={cal_z:+.2f})")

        # Autonomous Posture Escalation / De-escalation with Schmitt Hysteresis + Dwell Lock
        self._posture_dwell += 1
        prev_posture = self.posture
        severe_trigger = (
            (len(alarms) >= 2)
            or (max_cusum_cold >= self.cusum_stand_down and len(alarms) >= 1 and len(warnings) >= 1)
        )
        if severe_trigger or max_cusum_cold >= self.cusum_stand_down * 1.25:
            self.posture = POSTURE_STAND_DOWN
            self._clean_streak = 0
            self._stand_down_reason = "; ".join(alarms + warnings[:2]) or "Severe structural drift"
        elif len(alarms) >= 1:
            if self.posture != POSTURE_STAND_DOWN:
                self.posture = POSTURE_DEFENSIVE
            self._clean_streak = 0
            self._stand_down_reason = "; ".join(alarms)
        elif len(warnings) >= 1:
            if self.posture == POSTURE_NORMAL:
                self.posture = POSTURE_CAUTIOUS
            self._clean_streak = 0
            self._stand_down_reason = "; ".join(warnings)
        else:
            self._clean_streak += 1
            if (
                self.posture != POSTURE_NORMAL
                and self._clean_streak >= self.revalidation_rounds
                and self._posture_dwell >= self.min_dwell_rounds
            ):
                if self.posture == POSTURE_STAND_DOWN:
                    for t in self.monitored_thresholds:
                        self._cusum_cold[t] *= 0.25
                        self._cusum_hot[t] *= 0.25
                    self.posture = POSTURE_DEFENSIVE
                elif self.posture == POSTURE_DEFENSIVE:
                    self.posture = POSTURE_CAUTIOUS
                elif self.posture == POSTURE_CAUTIOUS:
                    self.posture = POSTURE_NORMAL
                    self._stand_down_reason = ""
                self._clean_streak = 0

        if self.posture != prev_posture:
            self._posture_dwell = 0

        self._active_alarms = alarms
        self._active_warnings = warnings
        self._last_ks = (round(ks_d, 4), round(ks_p, 5))
        self._last_acf = (round(rho1, 4), round(rho_z, 2))
        self._last_vol_drop_rate = round(vol_drop_rate, 4)

    def _build_snapshot_unlocked(self) -> Dict[str, Any]:
        alarms = getattr(self, "_active_alarms", [])
        warnings = getattr(self, "_active_warnings", [])
        ks_d, ks_p = getattr(self, "_last_ks", (0.0, 1.0))
        rho1, rho_z = getattr(self, "_last_acf", (0.0, 0.0))
        vdr = getattr(self, "_last_vol_drop_rate", 0.0)
        return {
            "posture": self.posture,
            "exposure_mult": POSTURE_EXPOSURE[self.posture],
            "cap_mult": POSTURE_CAP_MULT[self.posture],
            "posture_dwell": getattr(self, "_posture_dwell", 0),
            "rounds_seen": self._rounds_seen,
            "last_round_idx": self._last_round_idx,
            "clean_streak": self._clean_streak,
            "revalidation_target": self.revalidation_rounds,
            "alarms": list(alarms),
            "warnings": list(warnings),
            "reason": self._stand_down_reason or "All backbone channels within baseline bounds",
            "max_cusum_cold": round(max(self._cusum_cold.values(), default=0.0), 3),
            "max_cusum_hot": round(max(self._cusum_hot.values(), default=0.0), 3),
            "cusum_cold": {str(int(t)): round(v, 3) for t, v in self._cusum_cold.items()},
            "ks_d": ks_d,
            "ks_p": ks_p,
            "acf1": rho1,
            "acf1_z": rho_z,
            "vol_dropout_rate": vdr,
        }

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._last_snapshot)


# =============================================================================
# Real-Archive Empirical & Purged Walk-Forward Study Runner
# =============================================================================
def _compute_segment_indicators_pure_py(
    crashes: Sequence[float],
    gap_breaks: Sequence[bool],
    rsi_period: int = 14,
    macd_fast: int = 12,
    macd_slow: int = 26,
    macd_signal: int = 9,
) -> Tuple[List[Optional[float]], List[Optional[float]]]:
    """
    Causal segment-isolated Wilder RSI(14) and MACD histogram in pure Python stdlib
    so multi-hour feed outages never bleed indicator momentum across disconnected segments.
    """
    n = len(crashes)
    rsi_out: List[Optional[float]] = [None] * n
    macd_hist_out: List[Optional[float]] = [None] * n

    alpha_rsi = 1.0 / float(rsi_period)
    alpha_f = 2.0 / float(macd_fast + 1)
    alpha_s = 2.0 / float(macd_slow + 1)
    alpha_sig = 2.0 / float(macd_signal + 1)

    seg_len = 0
    prev_c = 0.0
    avg_gain = 0.0
    avg_loss = 0.0
    ema_f = 0.0
    ema_s = 0.0
    macd_sig_val = 0.0
    macd_ready_cnt = 0

    for i in range(n):
        c = float(crashes[i])
        if gap_breaks[i]:
            seg_len = 0
            macd_ready_cnt = 0

        if seg_len == 0:
            prev_c = c
            ema_f = c
            ema_s = c
            avg_gain = 0.0
            avg_loss = 0.0
            seg_len = 1
            continue

        # Update Wilder RSI
        delta = c - prev_c
        prev_c = c
        g = delta if delta > 0.0 else 0.0
        l = -delta if delta < 0.0 else 0.0
        avg_gain = alpha_rsi * g + (1.0 - alpha_rsi) * avg_gain
        avg_loss = alpha_rsi * l + (1.0 - alpha_rsi) * avg_loss
        if seg_len >= rsi_period:
            if avg_loss == 0.0 and avg_gain == 0.0:
                rsi_out[i] = 50.0
            elif avg_loss == 0.0:
                rsi_out[i] = 100.0
            else:
                rs = avg_gain / avg_loss
                rsi_out[i] = 100.0 - (100.0 / (1.0 + rs))

        # Update MACD
        ema_f = alpha_f * c + (1.0 - alpha_f) * ema_f
        ema_s = alpha_s * c + (1.0 - alpha_s) * ema_s
        if seg_len + 1 >= macd_slow:
            macd_line = ema_f - ema_s
            if macd_ready_cnt == 0:
                macd_sig_val = macd_line
            else:
                macd_sig_val = alpha_sig * macd_line + (1.0 - alpha_sig) * macd_sig_val
            macd_ready_cnt += 1
            if macd_ready_cnt >= macd_signal:
                macd_hist_out[i] = macd_line - macd_sig_val

        seg_len += 1

    return rsi_out, macd_hist_out


def analyze_real_archive(
    jsonl_path: str,
    gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
    n_splits: int = 5,
    purge_rounds: int = 120,
) -> Dict[str, Any]:
    """
    Execute the complete Phase 1 reconciliation + Phase 2 empirical hazard,
    purged walk-forward feature lift, and risk-of-ruin study on a real JSONL archive.
    """
    if not os.path.isfile(jsonl_path):
        raise FileNotFoundError(f"Archive not found: {jsonl_path}")

    crashes: List[float] = []
    ts_epochs: List[Optional[float]] = []
    bets: List[float] = []
    players: List[float] = []
    vol_valid: List[bool] = []
    gap_breaks: List[bool] = []

    prev_ts: Optional[float] = None
    outage_windows: List[Dict[str, Any]] = []

    with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            s = raw.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            try:
                c = float(rec.get("crash_multiplier", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(c) or c <= 0.0:
                continue

            ts_ep = _parse_ts_epoch(rec.get("round_end_time") or rec.get("timestamp"))
            is_brk = False
            if ts_ep is not None and prev_ts is not None and (ts_ep - prev_ts) > gap_censor_sec:
                is_brk = True
                outage_windows.append({
                    "at_round": len(crashes) + 1,
                    "gap_sec": round(ts_ep - prev_ts, 1),
                })

            raw_b = rec.get("total_bets_placed")
            if raw_b is None:
                raw_b = rec.get("total_bets")
            if raw_b is None:
                raw_b = rec.get("live_bets_peak")
            b_val = float(raw_b) if raw_b is not None else 0.0
            v_ok = (raw_b is not None) and math.isfinite(b_val) and b_val > 0.0

            raw_p = rec.get("player_count_final")
            if raw_p is None:
                raw_p = rec.get("player_count_peak")
            p_val = float(raw_p) if raw_p is not None else 0.0

            crashes.append(c)
            ts_epochs.append(ts_ep)
            bets.append(b_val if v_ok else 0.0)
            players.append(p_val)
            vol_valid.append(v_ok)
            gap_breaks.append(is_brk)
            if ts_ep is not None:
                prev_ts = ts_ep

    total_n = len(crashes)
    if total_n < 100:
        raise ValueError(f"Insufficient parsed rows ({total_n}) in {jsonl_path}")

    # Full-archive SHTC vs Rolling 5000 / 2500 reconciliation
    shtc_full = SignalHitTimingCalibrator({"gap_censor_sec": gap_censor_sec})
    shtc_full.bootstrap_from_crashes(
        crashes, targets=DEFAULT_TRACKED_T, start_round_idx=1, timestamps=ts_epochs
    )
    shtc_5k = SignalHitTimingCalibrator({"gap_censor_sec": gap_censor_sec})
    tail_start_5k = max(0, total_n - 5000)
    shtc_5k.bootstrap_from_crashes(
        crashes[tail_start_5k:],
        targets=DEFAULT_TRACKED_T,
        start_round_idx=tail_start_5k + 1,
        timestamps=ts_epochs[tail_start_5k:],
    )

    # Conditional hazard & purged walk-forward feature lift for 50x and 100x
    rsi_vals, macd_hist = _compute_segment_indicators_pure_py(crashes, gap_breaks)

    # Precompute causal live_dry sequence & causal vol change at each step i (predicting i+1)
    hazard_study: Dict[str, Any] = {}
    purged_wf: Dict[str, Any] = {}

    for tgt in (50.0, 100.0):
        t_key = f"{int(tgt)}x"
        base_hits = sum(1 for c in crashes if c >= tgt)
        base_p, base_lcb, base_ucb = wilson_ci(base_hits, total_n)

        # Build dry counter BEFORE each round i+1
        dry_before: List[Optional[int]] = [None] * total_n
        last_h: Optional[int] = None
        for i in range(total_n):
            if gap_breaks[i]:
                last_h = None
            dry_before[i] = (i - last_h) if last_h is not None else None
            if crashes[i] >= tgt:
                last_h = i

        # Conditional hazard buckets
        buckets = [
            ("0 (immediate repeat)", lambda d: d == 0),
            ("1..5", lambda d: 1 <= d <= 5),
            ("6..15", lambda d: 6 <= d <= 15),
            ("16..40", lambda d: 16 <= d <= 40),
            ("41..80", lambda d: 41 <= d <= 80),
            ("81..150", lambda d: 81 <= d <= 150),
            (">150", lambda d: d > 150),
        ]
        bucket_rows = []
        for lbl, pred in buckets:
            cnt = 0
            hits = 0
            for i in range(total_n):
                d = dry_before[i]
                if d is not None and not gap_breaks[i] and pred(d):
                    cnt += 1
                    if crashes[i] >= tgt:
                        hits += 1
            p_b, lcb_b, ucb_b = wilson_ci(hits, cnt)
            z_b, pval_b = two_proportion_z_pvalue(hits, cnt, base_hits, total_n)
            bucket_rows.append({
                "bucket": lbl,
                "n": cnt,
                "hits": hits,
                "p_hat": round(p_b, 5),
                "ci95_low": round(lcb_b, 5),
                "ci95_high": round(ucb_b, 5),
                "lift_vs_base": round(p_b / base_p, 3) if base_p > 0 else 1.0,
                "z": round(z_b, 2),
                "p_value": round(pval_b, 5),
            })
        hazard_study[t_key] = {
            "baseline_p": round(base_p, 6),
            "baseline_ci95": [round(base_lcb, 6), round(base_ucb, 6)],
            "buckets": bucket_rows,
        }

        # Purged walk-forward feature lift (all causal using info <= i-1 to predict round i)
        feat_names = [
            "vol_surge_gt15pct",
            "vol_drop_lt15pct",
            "rsi_oversold_lt35",
            "rsi_overbought_gt65",
            "macd_hist_pos",
            "dry_early_le5",
            "dry_overdue_ge_p90",
        ]
        t_stats = shtc_full.get_target_stats(tgt)
        p90_thr = max(10, int(round(t_stats.get("p90") or tgt * 2.2)))

        # Expanding purged walk-forward folds
        fold_size = total_n // (n_splits + 1)
        feat_oos_hits = {fn: 0 for fn in feat_names}
        feat_oos_n = {fn: 0 for fn in feat_names}
        oos_base_hits = 0
        oos_base_n = 0

        for fold in range(1, n_splits + 1):
            train_end = fold * fold_size
            test_start = train_end + purge_rounds
            test_end = min(total_n, (fold + 1) * fold_size if fold < n_splits else total_n)
            if test_start >= test_end:
                continue
            for i in range(test_start, test_end):
                if gap_breaks[i] or i < 2:
                    continue
                oos_base_n += 1
                is_hit = 1 if crashes[i] >= tgt else 0
                oos_base_hits += is_hit

                # Causal indicators at i-1
                vol_prev_ok = vol_valid[i - 1] and vol_valid[i - 2] and (not gap_breaks[i - 1])
                vol_chg = ((bets[i - 1] - bets[i - 2]) / bets[i - 2]) if (vol_prev_ok and bets[i - 2] > 0) else None
                r_prev = rsi_vals[i - 1]
                m_prev = macd_hist[i - 1]
                d_cur = dry_before[i]

                flags = {
                    "vol_surge_gt15pct": (vol_chg is not None and vol_chg > 0.15),
                    "vol_drop_lt15pct": (vol_chg is not None and vol_chg < -0.15),
                    "rsi_oversold_lt35": (r_prev is not None and r_prev < 35.0),
                    "rsi_overbought_gt65": (r_prev is not None and r_prev > 65.0),
                    "macd_hist_pos": (m_prev is not None and m_prev > 0.0),
                    "dry_early_le5": (d_cur is not None and 1 <= d_cur <= 5),
                    "dry_overdue_ge_p90": (d_cur is not None and d_cur >= p90_thr),
                }
                for fn, fired in flags.items():
                    if fired:
                        feat_oos_n[fn] += 1
                        feat_oos_hits[fn] += is_hit

        raw_pvals = []
        feat_rows = []
        oos_bp, _, _ = wilson_ci(oos_base_hits, oos_base_n)
        for fn in feat_names:
            fn_n = feat_oos_n[fn]
            fn_h = feat_oos_hits[fn]
            p_f, lcb_f, ucb_f = wilson_ci(fn_h, fn_n)
            z_f, pv_f = two_proportion_z_pvalue(fn_h, fn_n, oos_base_hits, oos_base_n)
            raw_pvals.append(pv_f)
            feat_rows.append({
                "feature": fn,
                "oos_n": fn_n,
                "oos_hits": fn_h,
                "oos_p": round(p_f, 5),
                "oos_ci95_low": round(lcb_f, 5),
                "oos_ci95_high": round(ucb_f, 5),
                "oos_base_p": round(oos_bp, 5),
                "z": round(z_f, 2),
                "p_value": round(pv_f, 5),
                "passes_be_lcb": lcb_f > (1.0 / tgt),
            })
        q_vals = benjamini_hochberg(raw_pvals)
        for row, qv in zip(feat_rows, q_vals):
            row["fdr_q"] = round(qv, 5)
            row["approved_alpha"] = bool(qv < 0.05 and row["z"] > 0 and row["passes_be_lcb"])

        purged_wf[t_key] = {
            "oos_rounds": oos_base_n,
            "oos_base_p": round(oos_bp, 5),
            "features": feat_rows,
        }

    # Campaign Sizing Schedules using full-archive stats
    s50 = shtc_full.get_target_stats(50.0)
    s100 = shtc_full.get_target_stats(100.0)

    return {
        "archive_path": jsonl_path,
        "total_rounds": total_n,
        "outage_gaps_count": len(outage_windows),
        "outage_windows_sample": outage_windows[:10],
        "vol_dropouts_count": sum(1 for v in vol_valid if not v),
        "shtc_full_history": shtc_full.dashboard_rows(DEFAULT_TRACKED_T),
        "shtc_rolling_5k": shtc_5k.dashboard_rows(DEFAULT_TRACKED_T),
        "hazard_study": hazard_study,
        "purged_walk_forward": purged_wf,
        "sizing_schedule_50x": compute_campaign_schedule(50.0, s50),
        "sizing_schedule_100x": compute_campaign_schedule(100.0, s100),
    }


# =============================================================================
# Causal Signal Calibrator (Leak-Free SHTC + Guardian Assimilation & Kill-Switch)
# =============================================================================
class CausalSignalCalibrator:
    """
    Causal, walk-forward-validated feature weighting & Kill-Switch layer connecting
    SignalHitTimingCalibrator + BackboneGuardian into AGMEngine target scoring/ranking.

    Fail-Safe Kill-Switch Principle:
      - Uncalibrated SHTC weights default to 0.0 (advisory telemetry only) until
        purged walk-forward testing verifies statistically significant OOS lift
        (BH FDR q < 0.05 AND Wilson LCB > break-even AND positive net EV/unit).
      - Even when SHTC timing weight == 0.0, BackboneGuardian risk posture
        (exposure_mult, cap_mult, STAND-DOWN freeze) continuously gates target ceilings
        and capital exposure.
    """

    def __init__(self, house_edge: float = 0.03):
        self.house_edge = float(house_edge)
        self._lock = threading.RLock()
        self.shtc_signal_active: bool = False
        self.kill_switch_reason: str = (
            "Advisory-only (w_shtc=0.00): awaiting purged OOS lift >= FDR q<0.05 & EV>0"
        )
        # Normalized causal weights used when shtc_signal_active is True
        self.feature_weights: Dict[str, float] = {
            "gap_z": 0.0,
            "gap_pct_tail": 0.0,
            "km_hazard": 0.0,
            "mid_tier_pressure": 0.0,
            "vol_surge": 0.0,
        }
        self.approved_thresholds: Dict[float, bool] = {}

    def apply_walkforward_calibration(self, report: Dict[str, Any]) -> Dict[str, Any]:
        """
        Inspect purged walk-forward feature lift & ablation results and activate SHTC
        signal weights ONLY where out-of-sample evidence passes FDR + net EV + DD checks.
        """
        with self._lock:
            wf = report.get("purged_walk_forward") or {}
            ablation = report.get("ablation") or {}
            approved_feats: Dict[str, float] = {k: 0.0 for k in self.feature_weights}
            any_approved = False
            reasons: List[str] = []

            for t_key, block in wf.items():
                feats = block.get("features") or []
                for row in feats:
                    if row.get("approved_alpha"):
                        fn = str(row.get("feature", ""))
                        z_val = max(0.0, float(row.get("z", 0.0) or 0.0))
                        w_val = min(0.35, round(0.08 * z_val, 4))
                        if "vol_surge" in fn:
                            approved_feats["vol_surge"] = max(approved_feats["vol_surge"], w_val)
                        elif "dry_overdue" in fn:
                            approved_feats["gap_z"] = max(approved_feats["gap_z"], w_val)
                            approved_feats["gap_pct_tail"] = max(approved_feats["gap_pct_tail"], w_val * 0.7)
                        elif "dry_early" in fn:
                            approved_feats["km_hazard"] = max(approved_feats["km_hazard"], w_val)
                        any_approved = True

            # Secondary global check against ablation EV improvement
            agg = ablation.get("aggregate") or {}
            ev_diff = float(agg.get("shtc_vs_baseline_ev_diff", 0.0) or 0.0)
            dd_ratio = float(agg.get("shtc_vs_baseline_dd_ratio", 1.0) or 1.0)
            if any_approved and ev_diff > 0.0 and dd_ratio <= 1.05:
                self.feature_weights = approved_feats
                self.shtc_signal_active = True
                self.kill_switch_reason = (
                    f"ACTIVE (OOS EV diff {ev_diff:+.4f}/u, DD ratio {dd_ratio:.2f}x)"
                )
            else:
                self.feature_weights = {k: 0.0 for k in self.feature_weights}
                self.shtc_signal_active = False
                if not any_approved:
                    reasons.append("0 features cleared BH-FDR q<0.05 & Wilson LCB")
                if ev_diff <= 0.0:
                    reasons.append(f"OOS EV diff {ev_diff:+.4f}<=0")
                if dd_ratio > 1.05:
                    reasons.append(f"DD ratio {dd_ratio:.2f}>1.05")
                self.kill_switch_reason = "KILL-SWITCH LOCKED (w_shtc=0.00): " + ("; ".join(reasons) or "unproven OOS lift")

            return self.get_status()

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "shtc_signal_active": self.shtc_signal_active,
                "kill_switch_reason": self.kill_switch_reason,
                "feature_weights": dict(self.feature_weights),
                "total_shtc_weight": round(sum(abs(v) for v in self.feature_weights.values()), 4),
            }

    def score_candidate_target(
        self,
        target: float,
        shtc_features: Optional[Dict[str, Any]],
        guardian_status: Optional[Dict[str, Any]],
        pattern_sim: float = 0.50,
        pattern_prob: float = 0.50,
        hist_accuracy: float = 0.50,
        triangle_features: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Score and rank a candidate multiplier target using:
          - Normalized causal SHTC timing & cascade telemetry (gated by Kill-Switch & reliability_w)
          - Pre-cursor pattern & historical accuracy
          - Optional causal Right-Triangle ascent boost (strictly 0.00 unless promoted & NORMAL)
          - BackboneGuardian regime posture & max_cusum_cold defense
        """
        tf = float(target)
        gs = guardian_status or {}
        posture = str(gs.get("posture", POSTURE_NORMAL))
        exp_mult = float(gs.get("exposure_mult", 1.0))
        cap_mult = float(gs.get("cap_mult", 1.0))

        per_t = (shtc_features or {}).get("per_target", {})
        st = per_t.get(tf) or {}
        rel_w = float(st.get("reliability_weight", 0.25))
        gap_z = float(st.get("gap_z", 0.0))
        gap_pct = float(st.get("gap_pct", 0.5))
        km_haz = float(st.get("km_hazard_ratio", 1.0))
        mid_z = float((shtc_features or {}).get("mid_tier_pressure_z", 0.0))
        vol_ok = bool((shtc_features or {}).get("vol_valid", True))
        vol_chg = float((shtc_features or {}).get("vol_rel_chg", 0.0)) if vol_ok else 0.0

        # Sigmoid-normalized bounded timing signal in [0, 1]
        z_norm = 1.0 / (1.0 + math.exp(-max(-6.0, min(6.0, gap_z))))
        haz_norm = max(0.0, min(1.0, (km_haz - 0.5) / 1.5))
        mid_norm = 1.0 / (1.0 + math.exp(-max(-6.0, min(6.0, mid_z))))
        vol_norm = 1.0 / (1.0 + math.exp(-max(-6.0, min(6.0, vol_chg * 4.0))))

        with self._lock:
            w = self.feature_weights
            active = self.shtc_signal_active
            w_sum = sum(w.values()) if active else 0.0
            if active and w_sum > 1e-6:
                raw_shtc = (
                    w["gap_z"] * z_norm
                    + w["gap_pct_tail"] * gap_pct
                    + w["km_hazard"] * haz_norm
                    + w["mid_tier_pressure"] * mid_norm
                    + w["vol_surge"] * vol_norm
                ) / w_sum
                shtc_weight_eff = min(0.35, w_sum) * rel_w
            else:
                raw_shtc = z_norm
                shtc_weight_eff = 0.0

        score_pattern = 0.60 * float(pattern_sim) + 0.40 * min(1.0, float(pattern_prob) * 2.5)
        score_acc = min(1.0, max(0.0, float(hist_accuracy)))
        base_pattern_weight = max(0.35, 0.70 - shtc_weight_eff)
        acc_weight = max(0.15, 1.0 - shtc_weight_eff - base_pattern_weight)

        unscaled_score = (
            shtc_weight_eff * raw_shtc
            + base_pattern_weight * score_pattern
            + acc_weight * score_acc
        )

        # Penalize aggressive high targets progressively when Guardian downgrades posture
        # OR when active WaveSessionTracker detects a SUB2X_GRIND / POST_OUTAGE_REWARM wave
        wave_phase = str((shtc_features or {}).get("wave_phase", "EQUILIBRIUM"))
        sub2_p = float((shtc_features or {}).get("sub2x_pressure", 0.0) or 0.0)

        # Optional promoted triangle boost (strictly 0.0 unless promoted + NORMAL + non-GRIND)
        tri_weight_eff = 0.0
        tri_score = 0.0
        if isinstance(triangle_features, dict):
            promoted = bool(triangle_features.get("promoted_live", False))
            per_tri = (triangle_features.get("per_target_score") or {}).get(tf, 0.0)
            tri_score = float(per_tri or 0.0)
            if promoted and active and posture == POSTURE_NORMAL and wave_phase not in (WAVE_SUB2X_GRIND, WAVE_POST_OUTAGE):
                tri_weight_eff = 0.12
                unscaled_score = (1.0 - tri_weight_eff) * unscaled_score + tri_weight_eff * max(0.0, min(1.0, tri_score))

        tail_penalty = 1.0
        if posture == POSTURE_STAND_DOWN:
            tail_penalty = 0.0
        elif posture == POSTURE_DEFENSIVE and tf > 2.0:
            tail_penalty = max(0.10, cap_mult / math.log2(max(2.0, tf)))
        elif posture == POSTURE_CAUTIOUS and tf > 3.0:
            tail_penalty = max(0.35, cap_mult)

        if tail_penalty > 0.0:
            if wave_phase == WAVE_SUB2X_GRIND and tf > 2.0:
                grind_damp = max(0.25, 1.0 - 0.55 * sub2_p)
                tail_penalty = min(tail_penalty, grind_damp)
            elif wave_phase == WAVE_POST_OUTAGE and tf > 3.0:
                tail_penalty = min(tail_penalty, 0.50)

        total_score = unscaled_score * exp_mult * tail_penalty
        return {
            "target": tf,
            "total_score": round(total_score, 4),
            "shtc_signal": round(raw_shtc, 4),
            "shtc_weight_applied": round(shtc_weight_eff, 4),
            "triangle_signal": round(tri_score, 4),
            "triangle_weight_applied": round(tri_weight_eff, 4),
            "reliability_weight": round(rel_w, 3),
            "guardian_posture": posture,
            "guardian_exp_mult": round(exp_mult, 3),
            "wave_phase": wave_phase,
            "sub2x_pressure": round(sub2_p, 3),
            "tail_penalty": round(tail_penalty, 3),
            "kill_switch_locked": not active,
        }


class TriangleShadowScorer:
    """
    Causal Right-Triangle Pattern & Panel 2 Shadow-Mode Engine.

    - Maintains a segment-isolated bounded buffer (`maxlen=64`) using ONLY rounds <= t.
    - Resets base lookback cleanly whenever `gap_sec > gap_censor_sec` (180s) OR when a
      session reset rewinds `round_idx <= _last_round_idx`, so outage/session boundaries
      never distort Adjacent spans `dx` or slopes.
    - Masks `vol_valid=False` / post-dropout transitions and suppresses volume bonuses
      whenever valid volume coverage in the lookback span falls below 50%.
    - Scores ambitious Panel 2 targets (2x..100x) strictly in SHADOW mode by default,
      verifying next-round outcomes out-of-sample with joint BH-FDR (`q < 0.05`) across
      all targets, Wilson LCB > 1/T, EV/u > 0, and explicit kill-switch approval.
    """

    X_NORM: float = 20.0
    Y_NORM: float = 2.0

    def __init__(
        self,
        targets: Sequence[float] = (2.0, 3.0, 5.0, 10.0, 20.0, 50.0, 100.0),
        lookback: int = 12,
        gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
        shadow_log_path: Optional[str] = None,
        research_kill_switch_locked: bool = True,
        min_promotion_bets: int = 50,
    ):
        self.targets = tuple(float(t) for t in targets)
        self.lookback = max(4, int(lookback))
        self.gap_censor_sec = float(gap_censor_sec)
        self.shadow_log_path = shadow_log_path
        self.research_kill_switch_locked = bool(research_kill_switch_locked)
        self.min_promotion_bets = max(30, int(min_promotion_bets))
        self._lock = threading.RLock()
        # (round_idx, crash, seg_id, vol_valid, vol_dir, vol_dir_valid)
        self._window: Deque[Tuple[int, float, int, bool, int, bool]] = deque(maxlen=64)
        self._segment_id: int = 1
        self._last_ts_epoch: Optional[float] = None
        self._last_round_idx: int = 0
        self._rounds_since_100x: Optional[int] = None
        self._pending_prediction: Optional[Dict[str, Any]] = None
        self._oos_stats: Dict[float, Dict[str, Any]] = {
            t: {"bets": 0, "hits": 0, "ev_sum": 0.0} for t in self.targets
        }
        self._promoted_targets: Dict[float, bool] = {t: False for t in self.targets}
        self._latest_snapshot: Dict[str, Any] = {
            "mode": "SHADOW_ONLY",
            "promoted_live": False,
            "dx": 0,
            "slope_log": 0.0,
            "hyp_norm": 0.0,
            "theta_deg": 0.0,
            "steps": 0,
            "doubles": 0,
            "vol_green_share": None,
            "vol_valid_share": 0.0,
            "rounds_since_100x": None,
            "recommended_shadow_target": 2.0,
            "shadow_confidence": 0.0,
            "per_target_score": {t: 0.0 for t in self.targets},
        }

    def set_research_kill_switch(self, locked: bool) -> None:
        with self._lock:
            self.research_kill_switch_locked = bool(locked)
            if self.research_kill_switch_locked:
                for t in self.targets:
                    self._promoted_targets[t] = False

    def _recompute_bh_fdr_promotions(self, kill_switch_locked: bool) -> None:
        if kill_switch_locked or self.research_kill_switch_locked:
            for t in self.targets:
                self._promoted_targets[t] = False
            return

        p_vals: List[float] = []
        target_list = list(self.targets)
        for tgt in target_list:
            st = self._oos_stats[tgt]
            n_b = st["bets"]
            if n_b < self.min_promotion_bets:
                p_vals.append(1.0)
                continue
            p_be = 1.0 / tgt
            p_hat = st["hits"] / float(n_b)
            se = math.sqrt(max(1e-12, p_be * (1.0 - p_be) / float(n_b)))
            z = (p_hat - p_be) / se
            # One-sided normal approximation against break-even rate
            pv = 0.5 * math.erfc(z / math.sqrt(2.0)) if z > 0.0 else 1.0
            p_vals.append(max(0.0, min(1.0, pv)))

        q_vals = benjamini_hochberg(p_vals)
        for tgt, qv in zip(target_list, q_vals):
            st = self._oos_stats[tgt]
            n_b = st["bets"]
            if n_b < self.min_promotion_bets:
                self._promoted_targets[tgt] = False
                continue
            _, lcb, _ = wilson_ci(st["hits"], n_b)
            ev_u = st["ev_sum"] / float(n_b)
            self._promoted_targets[tgt] = bool(
                qv < 0.05 and lcb > (1.0 / tgt) and ev_u > 0.0
            )

    def observe_and_score(
        self,
        crash: float,
        round_idx: int,
        ts_epoch: Optional[float] = None,
        gap_sec: Optional[float] = None,
        vol_valid: bool = True,
        vol_dir: int = 0,
        guardian_status: Optional[Dict[str, Any]] = None,
        wave_phase: str = "EQUILIBRIUM",
        kill_switch_locked: bool = True,
    ) -> Dict[str, Any]:
        """
        Two-phase causal step at round `round_idx`:
          Phase A: Resolve any previous round's pending shadow prediction against `crash` (true OOS).
          Phase B: Append `(round_idx, crash)` and score next-round causal triangle features.
        """
        c_val = max(1.0, float(crash))
        r_idx = int(round_idx)
        with self._lock:
            if gap_sec is None and ts_epoch is not None and self._last_ts_epoch is not None:
                gap_sec = max(0.0, float(ts_epoch) - self._last_ts_epoch)
            session_rewound = (self._last_round_idx > 0 and r_idx <= self._last_round_idx)
            is_break = bool((gap_sec is not None and gap_sec > self.gap_censor_sec) or session_rewound)
            if is_break:
                self._segment_id += 1
                self._pending_prediction = None
                self._rounds_since_100x = None

            # Phase A: Out-of-sample evaluation of t-1 shadow recommendation
            if self._pending_prediction is not None and not is_break:
                pred = self._pending_prediction
                tgt = float(pred["target"])
                st = self._oos_stats.get(tgt)
                if st is not None:
                    st["bets"] += 1
                    won = c_val >= tgt
                    if won:
                        st["hits"] += 1
                        st["ev_sum"] += (tgt - 1.0)
                    else:
                        st["ev_sum"] -= 1.0
                    self._recompute_bh_fdr_promotions(kill_switch_locked=kill_switch_locked)
                self._pending_prediction = None

            prev_row = self._window[-1] if (self._window and not is_break and self._window[-1][2] == self._segment_id) else None
            v_ok = bool(vol_valid)
            v_dir = int(vol_dir) if v_ok else 0
            v_dir_ok = bool(v_ok and prev_row is not None and prev_row[3] and v_dir != 0)
            # Also treat explicit v_ok & prev valid & v_dir == 0 as valid flat only if not post-dropout
            if v_ok and prev_row is not None and prev_row[3] and v_dir == 0:
                v_dir_ok = True

            self._window.append((r_idx, c_val, self._segment_id, v_ok, v_dir, v_dir_ok))
            self._last_round_idx = r_idx
            if ts_epoch is not None:
                self._last_ts_epoch = float(ts_epoch)

            if c_val >= 100.0:
                self._rounds_since_100x = 0
            elif self._rounds_since_100x is not None:
                self._rounds_since_100x += 1

            # Phase B: Strictly causal ascent triangle inside current continuous segment
            seg_rows = [row for row in self._window if row[2] == self._segment_id]
            if len(seg_rows) < 2:
                self._latest_snapshot = {
                    **self._latest_snapshot,
                    "round_idx": r_idx,
                    "dx": 0,
                    "slope_log": 0.0,
                    "hyp_norm": 0.0,
                    "theta_deg": 0.0,
                    "steps": 0,
                    "doubles": 0,
                    "vol_green_share": None,
                    "vol_valid_share": 1.0 if v_ok else 0.0,
                    "rounds_since_100x": self._rounds_since_100x,
                    "promoted_live": False,
                }
                return dict(self._latest_snapshot)

            recent = seg_rows[-min(len(seg_rows), self.lookback + 1):]
            prior = recent[:-1]
            # Pick lowest trough in lookback as base vertex
            base_pos = min(range(len(prior)), key=lambda i: (prior[i][1], -i))
            b_idx, b_crash, _, _, _, _ = prior[base_pos]
            dx = max(1, r_idx - b_idx)
            dy_log = max(0.0, math.log10(c_val) - math.log10(max(1.0, b_crash)))
            dx_t = dx / self.X_NORM
            dy_t = dy_log / self.Y_NORM
            hyp_n = math.sqrt(dx_t * dx_t + dy_t * dy_t)
            slope_log = dy_log / float(dx)
            theta_deg = math.degrees(math.atan2(dy_t, dx_t))

            steps = 0
            doubles = 0
            vol_ups = 0
            vol_dir_cnt = 0
            vol_present_cnt = 0
            span_rows = recent[base_pos + 1:]
            prev_h = b_crash
            for _, rk_c, _, rk_vok, rk_vdir, rk_vdir_ok in span_rows:
                if rk_vok:
                    vol_present_cnt += 1
                if rk_vdir_ok:
                    vol_dir_cnt += 1
                    if rk_vdir > 0:
                        vol_ups += 1
                if rk_c > prev_h * 1.35:
                    steps += 1
                    if rk_c >= prev_h * 1.90:
                        doubles += 1
                    prev_h = rk_c

            span_len = max(1, len(span_rows))
            vol_valid_share = round(vol_present_cnt / float(span_len), 4)
            vol_green_share: Optional[float] = (
                round(vol_ups / float(vol_dir_cnt), 4) if (vol_dir_cnt >= 2 and vol_valid_share >= 0.50) else None
            )
            g_posture = str((guardian_status or {}).get("posture", POSTURE_NORMAL))

            # Causal shadow intensity across targets (no fake volume bonus on dropouts)
            compact_bonus = 1.0 if dx <= 10 else max(0.35, 10.0 / float(dx))
            step_bonus = min(1.0, 0.35 * steps + 0.30 * doubles)
            vol_bonus = max(0.0, (vol_green_share - 0.5) * 1.2) if vol_green_share is not None else 0.0
            base_conf = min(1.0, 0.45 * compact_bonus + 0.35 * step_bonus + 0.20 * min(1.0, slope_log * 8.0) + 0.15 * vol_bonus)

            per_t_score: Dict[float, float] = {}
            for tgt in self.targets:
                # Higher targets require stronger doubling ladder + compact slope
                req = min(1.0, math.log10(max(2.0, tgt)) / 2.0)
                t_sc = max(0.0, min(1.0, base_conf * (1.15 - 0.45 * req)))
                if g_posture in (POSTURE_STAND_DOWN, POSTURE_DEFENSIVE) or wave_phase == WAVE_SUB2X_GRIND:
                    if tgt > 2.0:
                        t_sc *= 0.25
                per_t_score[tgt] = round(t_sc, 4)

            # Ambitious shadow pick: highest target clearing 0.52 shadow score, else 2.0x
            ambitious = [t for t in self.targets if per_t_score.get(t, 0.0) >= 0.52]
            rec_shadow_target = max(ambitious) if ambitious else 2.0
            any_promoted = (
                not kill_switch_locked
                and not self.research_kill_switch_locked
                and g_posture == POSTURE_NORMAL
                and wave_phase not in (WAVE_SUB2X_GRIND, WAVE_POST_OUTAGE)
                and any(self._promoted_targets.values())
            )

            if base_conf >= 0.55 and g_posture != POSTURE_STAND_DOWN:
                self._pending_prediction = {
                    "round_idx": r_idx,
                    "target": rec_shadow_target,
                    "score": per_t_score.get(rec_shadow_target, 0.0),
                    "dx": dx,
                    "slope_log": round(slope_log, 5),
                }
                if self.shadow_log_path:
                    try:
                        os.makedirs(os.path.dirname(os.path.abspath(self.shadow_log_path)), exist_ok=True)
                        with open(self.shadow_log_path, "a", encoding="utf-8") as sf:
                            sf.write(json.dumps({
                                "round_idx": r_idx,
                                "shadow_target": rec_shadow_target,
                                "score": per_t_score.get(rec_shadow_target, 0.0),
                                "dx": dx,
                                "slope_log": round(slope_log, 5),
                                "theta_deg": round(theta_deg, 2),
                                "steps": steps,
                                "doubles": doubles,
                                "vol_valid_share": vol_valid_share,
                                "vol_green_share": vol_green_share,
                                "rounds_since_100x": self._rounds_since_100x,
                                "guardian_posture": g_posture,
                                "wave_phase": wave_phase,
                                "mode": "PROMOTED_LIVE" if any_promoted else "SHADOW_ONLY",
                            }) + "\n")
                    except OSError:
                        pass

            self._latest_snapshot = {
                "round_idx": r_idx,
                "mode": "PROMOTED_LIVE" if any_promoted else "SHADOW_ONLY",
                "promoted_live": any_promoted,
                "dx": dx,
                "dy_log": round(dy_log, 4),
                "hyp_norm": round(hyp_n, 4),
                "slope_log": round(slope_log, 5),
                "theta_deg": round(theta_deg, 2),
                "steps": steps,
                "doubles": doubles,
                "vol_valid_share": vol_valid_share,
                "vol_green_share": vol_green_share,
                "rounds_since_100x": self._rounds_since_100x,
                "recommended_shadow_target": rec_shadow_target,
                "shadow_confidence": round(base_conf, 4),
                "per_target_score": per_t_score,
                "oos_summary": {
                    str(int(t)): {
                        "bets": self._oos_stats[t]["bets"],
                        "hits": self._oos_stats[t]["hits"],
                        "ev_u": round(self._oos_stats[t]["ev_sum"] / self._oos_stats[t]["bets"], 4) if self._oos_stats[t]["bets"] > 0 else 0.0,
                        "promoted": self._promoted_targets[t],
                    }
                    for t in self.targets
                },
            }
            return dict(self._latest_snapshot)

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._latest_snapshot)




# =============================================================================
# Purged Walk-Forward & Ablation Benchmark Suite
# =============================================================================
def _load_archive_tuples(jsonl_path: str) -> List[Tuple[float, Optional[float], bool, float, float]]:
    if not jsonl_path or not os.path.isfile(jsonl_path):
        raise FileNotFoundError(f"Archive not found: {jsonl_path}")
    rows: List[Tuple[float, Optional[float], bool, float, float]] = []
    with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            s = raw.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            try:
                c = float(rec.get("crash_multiplier", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(c) or c <= 0.0:
                continue
            ts_ep = _parse_ts_epoch(rec.get("round_end_time") or rec.get("timestamp"))
            raw_b = rec.get("total_bets_placed")
            if raw_b is None:
                raw_b = rec.get("total_bets")
            if raw_b is None:
                raw_b = rec.get("live_bets_peak")
            b_val = float(raw_b) if raw_b is not None else 0.0
            v_ok = (raw_b is not None) and math.isfinite(b_val) and b_val > 0.0
            raw_p = rec.get("player_count_final") or rec.get("player_count_peak") or 0.0
            p_val = float(raw_p) if raw_p is not None else 0.0
            rows.append((c, ts_ep, v_ok, b_val if v_ok else 0.0, p_val))
    return rows


def run_walkforward_ablation(
    archive_or_rows: Any,
    n_splits: int = 5,
    purge_rounds: int = 120,
    targets: Sequence[float] = (50.0, 100.0),
    house_edge: float = 0.03,
) -> Dict[str, Any]:
    """
    Leak-free purged expanding walk-forward ablation benchmark comparing:
      1. `baseline`: Flat/overdue heuristic entry without SHTC calibration or Guardian protection.
      2. `plus_shtc`: Purged fold-calibrated SHTC weighting (with BH-FDR + EV Kill-Switch).
      3. `plus_shtc_guardian`: Calibrated SHTC + BackboneGuardian dynamic exposure & STAND-DOWN defense.

    Measures OOS net EV/unit, net PnL, hit rate, max drawdown, 250-round tail breach rate,
    Brier calibration error, turnover, false-trigger rate, and Kill-Switch verdict.
    """
    if isinstance(archive_or_rows, str):
        rows = _load_archive_tuples(archive_or_rows)
    else:
        rows = list(archive_or_rows)

    total_n = len(rows)
    if total_n < 200:
        raise ValueError(f"Insufficient rounds ({total_n}) for purged walk-forward ablation")

    fold_size = max(50, total_n // (n_splits + 1))
    arms = ("baseline", "plus_shtc", "plus_shtc_guardian")
    per_target_results: Dict[str, Any] = {}

    for tgt in targets:
        tf = float(tgt)
        p_be = 1.0 / tf
        p_theo = (1.0 - house_edge) / tf
        arm_stats = {
            a: {
                "rounds_eval": 0,
                "bets": 0,
                "units_wagered": 0.0,
                "hits": 0,
                "false_triggers": 0,
                "net_pnl": 0.0,
                "equity": 0.0,
                "peak_eq": 0.0,
                "max_drawdown": 0.0,
                "brier_sum": 0.0,
                "ruin_breaches_100u": 0,
                "rolling_pnl": deque(maxlen=250),
                "stand_down_skips": 0,
            }
            for a in arms
        }

        shtc = SignalHitTimingCalibrator({"gap_censor_sec": DEFAULT_GAP_CENSOR_SEC, "house_edge": house_edge})
        guardian = BackboneGuardian(house_edge=house_edge, revalidation_rounds=60)

        # Stream causally fold-by-fold
        prev_idx = 0
        for fold in range(1, n_splits + 1):
            train_end = fold * fold_size
            test_start = train_end + purge_rounds
            test_end = min(total_n, (fold + 1) * fold_size if fold < n_splits else total_n)
            if test_start >= test_end:
                continue

            # Advance telemetry strictly over [prev_idx .. train_end)
            for idx in range(prev_idx, train_end):
                c_i, ts_i, v_i, _, _ = rows[idx]
                shtc.observe_crash(c_i, idx + 1, ts_epoch=ts_i)
                guardian.observe(c_i, idx + 1, ts_epoch=ts_i, vol_valid=v_i)

            # Fit fold-only SHTC signal filter strictly inside training slice [0 .. train_end)
            st_train = shtc.get_target_stats(tf)
            train_hits = sum(1 for k in range(train_end) if rows[k][0] >= tf)
            z_over, pv_over = 0.0, 1.0
            # Evaluate in-sample overdue filter (gap_z >= 1.25) purely on train
            over_n = over_h = 0
            last_h = None
            mu_tr = float(st_train.get("shrink_mean") or tf / (1.0 - house_edge))
            sd_tr = max(1.0, float(st_train.get("shrink_sd") or mu_tr))
            for k in range(train_end):
                if last_h is not None and (k - last_h - mu_tr) / sd_tr >= 1.25:
                    over_n += 1
                    if rows[k][0] >= tf:
                        over_h += 1
                if rows[k][0] >= tf:
                    last_h = k
            _, lcb_over, _ = wilson_ci(over_h, over_n)
            z_over, pv_over = two_proportion_z_pvalue(over_h, over_n, train_hits, train_end)
            fold_shtc_active = (over_n >= 20 and pv_over < 0.05 and z_over > 0 and lcb_over > p_be)

            # Advance across purge gap without trading
            for idx in range(train_end, test_start):
                c_i, ts_i, v_i, _, _ = rows[idx]
                shtc.observe_crash(c_i, idx + 1, ts_epoch=ts_i)
                guardian.observe(c_i, idx + 1, ts_epoch=ts_i, vol_valid=v_i)

            # Out-of-sample evaluation over [test_start .. test_end)
            for idx in range(test_start, test_end):
                c_i, ts_i, v_i, _, _ = rows[idx]
                # Read ONLY causal state BEFORE observing round idx
                st_cur = shtc.get_target_stats(tf)
                g_stat = guardian.get_status()

                live_dry = int(st_cur.get("live_dry", 0))
                gap_z = float(st_cur.get("gap_z", 0.0))
                p90_v = float(st_cur.get("p90") or (2.2 * tf))
                g_exp = float(g_stat.get("exposure_mult", 1.0))

                # Baseline entry: fixed overdue window [0.5*T, 1.5*T] or streak triggers
                base_fire = (live_dry >= max(2, int(round(0.35 * tf)))) and (live_dry <= max(10, int(round(1.6 * tf))))
                # +SHTC entry: if Kill-Switch unlocked overdue signal in train, filter by gap_z >= 1.0; else keep baseline rate
                shtc_fire = (gap_z >= 1.0) if fold_shtc_active else base_fire
                # +Guardian entry: scales exposure by Guardian posture and freezes on STAND-DOWN / extreme drought
                guard_exp = 0.0 if (not shtc_fire or g_stat.get("posture") == POSTURE_STAND_DOWN) else g_exp

                is_hit = c_i >= tf
                p_pred = max(0.001, min(0.99, p_theo * (1.0 + (0.10 * max(-1.0, min(1.0, gap_z)) if fold_shtc_active else 0.0))))

                arm_inputs = {
                    "baseline": 1.0 if base_fire else 0.0,
                    "plus_shtc": 1.0 if shtc_fire else 0.0,
                    "plus_shtc_guardian": guard_exp,
                }
                for a_name, stake_u in arm_inputs.items():
                    st_a = arm_stats[a_name]
                    st_a["rounds_eval"] += 1
                    st_a["brier_sum"] += ((1.0 if is_hit else 0.0) - p_pred) ** 2
                    if a_name == "plus_shtc_guardian" and shtc_fire and guard_exp == 0.0:
                        st_a["stand_down_skips"] += 1
                    if stake_u > 0.0:
                        st_a["bets"] += 1
                        st_a["units_wagered"] += stake_u
                        if is_hit:
                            st_a["hits"] += 1
                            pnl = stake_u * (tf - 1.0)
                        else:
                            st_a["false_triggers"] += 1
                            pnl = -stake_u
                        st_a["net_pnl"] += pnl
                        st_a["equity"] += pnl
                        st_a["peak_eq"] = max(st_a["peak_eq"], st_a["equity"])
                        dd = st_a["peak_eq"] - st_a["equity"]
                        st_a["max_drawdown"] = max(st_a["max_drawdown"], dd)
                        st_a["rolling_pnl"].append(pnl)
                        if sum(st_a["rolling_pnl"]) <= -100.0:
                            st_a["ruin_breaches_100u"] += 1

                # Observe outcome AFTER prediction
                shtc.observe_crash(c_i, idx + 1, ts_epoch=ts_i)
                guardian.observe(c_i, idx + 1, ts_epoch=ts_i, vol_valid=v_i, shtc_drift_z=float(st_cur.get("regime_drift_z", 0.0)))

            prev_idx = test_end

        formatted_arms = {}
        for a_name, st_a in arm_stats.items():
            uw = st_a["units_wagered"]
            bets = st_a["bets"]
            r_eval = max(1, st_a["rounds_eval"])
            formatted_arms[a_name] = {
                "oos_rounds": st_a["rounds_eval"],
                "bets": bets,
                "units_wagered": round(uw, 2),
                "hits": st_a["hits"],
                "hit_rate": round(st_a["hits"] / float(bets), 5) if bets > 0 else 0.0,
                "break_even_rate": round(p_be, 5),
                "ev_per_unit": round(st_a["net_pnl"] / uw, 5) if uw > 0 else 0.0,
                "net_pnl": round(st_a["net_pnl"], 2),
                "max_drawdown": round(st_a["max_drawdown"], 2),
                "ruin_breaches_100u": st_a["ruin_breaches_100u"],
                "brier_score": round(st_a["brier_sum"] / float(r_eval), 5),
                "false_trigger_rate": round(st_a["false_triggers"] / float(bets), 5) if bets > 0 else 0.0,
                "stand_down_skips": st_a["stand_down_skips"],
            }

        b_arm = formatted_arms["baseline"]
        s_arm = formatted_arms["plus_shtc"]
        g_arm = formatted_arms["plus_shtc_guardian"]
        ev_diff_shtc = round(s_arm["ev_per_unit"] - b_arm["ev_per_unit"], 5)
        dd_reduction_guard = round(b_arm["max_drawdown"] - g_arm["max_drawdown"], 2)
        verdict = "PASS_SHTC_LIFT" if (ev_diff_shtc > 0 and s_arm["hit_rate"] > p_be) else "KILL_SWITCH_LOCKED_ZERO_WEIGHT"
        per_target_results[f"{int(tf)}x"] = {
            "arms": formatted_arms,
            "shtc_vs_baseline_ev_diff": ev_diff_shtc,
            "guardian_dd_saved": dd_reduction_guard,
            "kill_switch_verdict": verdict,
        }

    # Aggregate EV & DD ratio across evaluated targets
    ev_diffs = [v["shtc_vs_baseline_ev_diff"] for v in per_target_results.values()]
    dd_ratios = [
        (v["arms"]["plus_shtc"]["max_drawdown"] / max(1.0, v["arms"]["baseline"]["max_drawdown"]))
        for v in per_target_results.values()
    ]
    return {
        "total_rounds": total_n,
        "n_splits": n_splits,
        "purge_rounds": purge_rounds,
        "per_target": per_target_results,
        "aggregate": {
            "shtc_vs_baseline_ev_diff": round(sum(ev_diffs) / max(1, len(ev_diffs)), 5),
            "shtc_vs_baseline_dd_ratio": round(sum(dd_ratios) / max(1, len(dd_ratios)), 4),
        },
    }


def run_static_vs_dynamic_config_ablation(
    archive_or_rows: Any,
    house_edge: float = DEFAULT_HOUSE_EDGE,
    legacy_overload_thr: float = 0.50,
    legacy_static_T: int = 6,
    bankroll_units: float = 1500.0,
) -> Dict[str, Any]:
    """
    Walk-forward ablation benchmark comparing:
      1. `static_legacy_config`: Pre-upgrade static thresholds (fixed T=6, legacy
         overload=0.50 cutoff causing false waits, fixed M=15, no wave/sub-2x cycle gating,
         no outage rewarm shrinkage, no Guardian posture caps).
      2. `dynamic_wave_config`: 3-tier CockpitConfigManager + WaveSessionTracker
         (sub-2x grind defense, spike-burst isolation, outage rewarm shrinkage,
         rate-limited hysteresis + BackboneGuardian coherence) with 1u/round PnL accounting.

    Reports net PnL, EV/unit, max drawdown, ruin/tail breaches, whip-saw transition rate,
    false-block opportunity cost, and wave phase distribution strictly out-of-sample.
    """
    if CockpitConfigManager is None:
        raise RuntimeError("cockpit_config module is required for run_static_vs_dynamic_config_ablation")

    if isinstance(archive_or_rows, str):
        rows = _load_archive_tuples(archive_or_rows)
    else:
        rows = list(archive_or_rows)

    total_n = len(rows)
    if total_n < 120:
        raise ValueError(f"Insufficient rounds ({total_n}) for static vs dynamic config ablation")

    guardian = BackboneGuardian(house_edge=house_edge, revalidation_rounds=60)
    cfg_mgr = CockpitConfigManager()

    # Track both arms cleanly across chronological OOS steps after initial 60-round warmup
    warmup_n = min(60, total_n // 4)
    arms = ("static_legacy_config", "dynamic_wave_config")
    metrics = {
        a: {
            "rounds_eval": 0,
            "bets": 0,
            "units_wagered": 0.0,
            "wins": 0,
            "net_pnl": 0.0,
            "equity": 0.0,
            "peak_eq": 0.0,
            "max_drawdown": 0.0,
            "ruin_breaches": 0,
            "blocked_by_legacy_overload": 0,
            "param_switches": 0,
            "last_T": legacy_static_T,
            "active_step": 0,
        }
        for a in arms
    }

    wave_counts: Dict[str, int] = {}
    sub2_streak = 0
    rolling_sub2 = deque(maxlen=25)
    prev_ts: Optional[float] = None

    for idx, row in enumerate(rows):
        c_val, ts_ep, v_ok, _, _ = row
        gap_sec = (ts_ep - prev_ts) if (ts_ep is not None and prev_ts is not None) else None
        is_gap = (gap_sec is not None and gap_sec > DEFAULT_GAP_CENSOR_SEC)

        g_stat = guardian.get_status()
        cfg_snap = cfg_mgr.get_snapshot()
        live_cfg = cfg_snap["live"]
        wave_st = cfg_snap["wave"]
        w_phase = str(wave_st.get("phase", "EQUILIBRIUM"))

        if idx >= warmup_n:
            wave_counts[w_phase] = wave_counts.get(w_phase, 0) + 1
            # Empirical rolling sub-2x overload ratio (what legacy `overload_score()` approximates)
            sub2_ratio = (sum(rolling_sub2) / len(rolling_sub2)) if rolling_sub2 else 0.515

            # --- Arm 1: Static Legacy Config (fixed T=6, legacy 0.50 overload veto when below T) ---
            s_arm = metrics["static_legacy_config"]
            s_arm["rounds_eval"] += 1
            legacy_T = legacy_static_T
            if s_arm["active_step"] > 0:
                stake_s = float(min(bankroll_units * 0.25, 2 ** min(s_arm["active_step"], 10)))
                fire_s = True
            else:
                if sub2_streak >= legacy_T:
                    stake_s = 1.0
                    fire_s = True
                else:
                    fire_s = False
                    stake_s = 0.0
                    if sub2_ratio > legacy_overload_thr:
                        s_arm["blocked_by_legacy_overload"] += 1

            # --- Arm 2: Dynamic Wave-Aware Config ---
            d_arm = metrics["dynamic_wave_config"]
            d_arm["rounds_eval"] += 1
            dyn_T = int(live_cfg["dynamic_T_anchor"])
            if dyn_T != d_arm["last_T"]:
                d_arm["param_switches"] += 1
                d_arm["last_T"] = dyn_T
            cap_mult = float(live_cfg["campaign_cap_mult"])
            g_exp = float(g_stat.get("exposure_mult", 1.0))

            if d_arm["active_step"] > 0:
                stake_d = float(min(bankroll_units * 0.25, 2 ** min(d_arm["active_step"], 10)))
                fire_d = True
            else:
                if g_stat.get("posture") == POSTURE_STAND_DOWN or cap_mult <= 0.0:
                    fire_d = False
                    stake_d = 0.0
                elif sub2_streak >= dyn_T:
                    stake_d = max(0.25, round(min(g_exp, cap_mult), 3))
                    fire_d = True
                else:
                    fire_d = False
                    stake_d = 0.0

            won = c_val >= 2.0
            for a_name, fire_flag, st_u in (
                ("static_legacy_config", fire_s, stake_s),
                ("dynamic_wave_config", fire_d, stake_d),
            ):
                st_m = metrics[a_name]
                if fire_flag and st_u > 0.0:
                    st_m["bets"] += 1
                    st_m["units_wagered"] += st_u
                    if won:
                        st_m["wins"] += 1
                        pnl = st_u
                        st_m["active_step"] = 0
                    else:
                        pnl = -st_u
                        st_m["active_step"] = st_m["active_step"] + 1
                        if st_m["active_step"] >= (15 - (legacy_T if a_name == "static_legacy_config" else dyn_T) + 1):
                            st_m["ruin_breaches"] += 1
                            st_m["active_step"] = 0
                    st_m["net_pnl"] += pnl
                    st_m["equity"] += pnl
                    st_m["peak_eq"] = max(st_m["peak_eq"], st_m["equity"])
                    st_m["max_drawdown"] = max(st_m["max_drawdown"], st_m["peak_eq"] - st_m["equity"])

        # Causal update AFTER round outcome observed
        if is_gap:
            sub2_streak = 0
        else:
            sub2_streak = 0 if c_val >= 2.0 else (sub2_streak + 1)
        rolling_sub2.append(1.0 if c_val < 2.0 else 0.0)

        g_next = guardian.observe(c_val, idx + 1, ts_epoch=ts_ep, vol_valid=v_ok, gap_sec=gap_sec)
        cfg_mgr.step_round(c_val, idx + 1, ts_epoch=ts_ep, gap_sec=gap_sec, guardian_status=g_next)
        if ts_ep is not None:
            prev_ts = ts_ep

    out_arms = {}
    for a_name, st_m in metrics.items():
        uw = st_m["units_wagered"]
        reval = max(1, st_m["rounds_eval"])
        out_arms[a_name] = {
            "rounds_eval": st_m["rounds_eval"],
            "bets": st_m["bets"],
            "units_wagered": round(uw, 2),
            "wins": st_m["wins"],
            "net_pnl": round(st_m["net_pnl"], 2),
            "ev_per_unit": round(st_m["net_pnl"] / uw, 5) if uw > 0 else 0.0,
            "max_drawdown": round(st_m["max_drawdown"], 2),
            "ruin_breaches": st_m["ruin_breaches"],
            "whipsaw_switches_per_100r": round(100.0 * st_m["param_switches"] / reval, 3),
            "legacy_false_overload_flags": st_m["blocked_by_legacy_overload"],
        }

    st_leg = out_arms["static_legacy_config"]
    st_dyn = out_arms["dynamic_wave_config"]
    return {
        "total_rounds": total_n,
        "warmup_rounds": warmup_n,
        "wave_phase_counts": wave_counts,
        "arms": out_arms,
        "dynamic_vs_static_dd_saved": round(st_leg["max_drawdown"] - st_dyn["max_drawdown"], 2),
        "dynamic_vs_static_pnl_diff": round(st_dyn["net_pnl"] - st_leg["net_pnl"], 2),
        "final_config_conflicts": cfg_mgr.get_snapshot()["conflicts"],
    }


def geometric_cold_tail_probabilities(
    p_ge2: float = 0.48981,
    horizons: Sequence[int] = (10000, 50000, 105539, 250000),
    depths: Sequence[int] = (12, 13, 14, 15, 16, 17, 18, 19, 20),
) -> Dict[str, Any]:
    """
    Closed-form IID benchmark for consecutive <2.0x runs of length >= m over `H` rounds.
    With hit probability p = P(X >= 2.0), cold probability q = 1 - p, each win starts
    a new streak (~ H * p streak starts), and each streak reaches length >= m with prob q^m.
    """
    p = max(1e-4, min(0.9999, float(p_ge2)))
    q = 1.0 - p
    out: Dict[str, Any] = {
        "p_ge2": round(p, 5),
        "q_lt2": round(q, 5),
        "per_horizon": {},
    }
    for h in horizons:
        hn = max(1, int(h))
        # Expected number of cold-streak opportunities ≈ hn * p
        n_opps = hn * p
        rows = []
        for m in depths:
            p_single = q ** int(m)
            exp_cnt = n_opps * p_single
            # P(at least 1 run >= m in H rounds) ≈ 1 - exp(-lambda)
            p_at_least_1 = 1.0 - math.exp(-exp_cnt)
            rows.append({
                "m": int(m),
                "p_streak_ge_m": round(p_single, 8),
                "expected_count": round(exp_cnt, 3),
                "prob_at_least_one": round(p_at_least_1, 4),
            })
        # Expected maximum consecutive cold run over H rounds: solve n_opps * q^m ≈ 1 => log(1/n_opps)/log(q)
        e_max = math.log(1.0 / max(1.0, n_opps)) / math.log(q) if n_opps > 1.0 else 0.0
        out["per_horizon"][str(hn)] = {
            "rounds": hn,
            "est_streak_starts": round(n_opps, 1),
            "expected_max_cold": round(e_max, 2),
            "depths": rows,
        }
    return out


class DeepColdRadar:
    """
    Dedicated causal radar for m >= 12 cold streaks (12, 13, ..., 16, 17, 18+).
    Replaces coarse >=8 class pooling (`class 8`) that masked m=12..17 escalation
    behind a frozen static ratio, while strictly respecting outage gap censoring.
    """

    def __init__(
        self,
        min_alert_depth: int = 12,
        initial_obs_max_cold: int = 15,
        gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
        prioritize_m16: bool = True,
        extend_17_18: bool = True,
        buffer_steps: int = 2,
    ):
        self.min_alert_depth = max(8, int(min_alert_depth))
        self.initial_obs_max_cold = max(15, int(initial_obs_max_cold))
        self.gap_censor_sec = float(gap_censor_sec)
        self.prioritize_m16 = bool(prioritize_m16)
        self.extend_17_18 = bool(extend_17_18)
        self.buffer_steps = max(1, int(buffer_steps))
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._last_round_idx: int = 0
            self._last_ts_epoch: Optional[float] = None
            self._cur_cold: int = 0
            self._active_rounds: int = 0
            self._active_ts: float = 0.0
            self._obs_max_cold: int = self.initial_obs_max_cold
            self._events: List[Dict[str, Any]] = []
            # All observed active inter-event gaps (excluding outage gaps via _active_rounds / _active_ts)
            self._arrival_gaps_rounds: List[int] = []
            # Strictly unbroken same-segment inter-event gaps (no outage disconnect anywhere in between)
            self._within_seg_arrival_gaps_rounds: List[int] = []
            # Raw global round_idx deltas between consecutive 12+ events
            self._global_arrival_gaps_rounds: List[int] = []
            self._arrival_gaps_active_sec: List[float] = []
            self._last_event_round_in_seg: Optional[int] = None
            self._last_event_round_global: Optional[int] = None
            self._last_event_active_round: Optional[int] = None
            self._last_event_active_ts: Optional[float] = None
            self._last_event_utc_hour: Optional[int] = None
            self._recent_event_rounds: Deque[int] = deque(maxlen=64)
            self._depth_histogram: Dict[int, int] = {}
            # CONTINUITY_GUARD & Hysteresis De-escalation state
            self._continuity_guard_active: bool = False
            self._warm_start_rounds: int = 10
            self._gap_breaks_seen: int = 0
            self._escalated_level: str = "NONE"
            self._post_deep_cooldown_rounds: int = 8

    def observe(
        self,
        crash: float,
        round_idx: int,
        ts_epoch: Optional[float] = None,
        gap_sec: Optional[float] = None,
    ) -> Dict[str, Any]:
        try:
            c_val = float(crash)
        except (TypeError, ValueError):
            return self.get_status()
        if not math.isfinite(c_val) or c_val <= 0.0:
            return self.get_status()

        with self._lock:
            r_idx = int(round_idx)
            if r_idx <= self._last_round_idx:
                return self._build_status_unlocked()

            dt_sec = 0.0
            if gap_sec is not None and math.isfinite(float(gap_sec)):
                dt_sec = max(0.0, float(gap_sec))
            elif ts_epoch is not None and self._last_ts_epoch is not None:
                dt_sec = max(0.0, float(ts_epoch) - self._last_ts_epoch)
            elif self._last_round_idx > 0:
                dt_sec = 5.0 * float(r_idx - self._last_round_idx)

            is_gap_break = (
                (dt_sec > self.gap_censor_sec)
                or (self._last_round_idx > 0 and (r_idx - self._last_round_idx) > 1)
            )
            if is_gap_break:
                # CONTINUITY_GUARD: reset cur_cold, block stitching, hold T >= max(base_T, 6) for 10 clean rounds
                self._cur_cold = 0
                self._last_event_round_in_seg = None
                self._active_rounds += 1
                self._continuity_guard_active = True
                self._warm_start_rounds = 1
                self._gap_breaks_seen += 1
            else:
                self._active_ts += dt_sec
                self._active_rounds += 1
                if self._continuity_guard_active:
                    self._warm_start_rounds += 1
                    if self._warm_start_rounds >= 10:
                        self._continuity_guard_active = False

            if c_val < 2.0:
                self._cur_cold += 1
                if self._cur_cold > self._obs_max_cold:
                    self._obs_max_cold = self._cur_cold
                if self._cur_cold >= 8:
                    # Reset post-deep cooldown whenever a new >=8 cold run is active
                    self._post_deep_cooldown_rounds = 0
            else:
                ended_len = self._cur_cold
                if ended_len >= 8:
                    self._post_deep_cooldown_rounds = 0
                elif self._escalated_level != "NONE":
                    self._post_deep_cooldown_rounds += 1

                if ended_len >= self.min_alert_depth:
                    self._depth_histogram[ended_len] = self._depth_histogram.get(ended_len, 0) + 1
                    if self._last_event_active_round is not None:
                        ag = self._active_rounds - self._last_event_active_round
                        if ag >= 1:
                            self._arrival_gaps_rounds.append(ag)
                    if self._last_event_round_in_seg is not None:
                        sg = r_idx - self._last_event_round_in_seg
                        if sg >= 1:
                            self._within_seg_arrival_gaps_rounds.append(sg)
                    if self._last_event_round_global is not None:
                        gg = r_idx - self._last_event_round_global
                        if gg >= 1:
                            self._global_arrival_gaps_rounds.append(gg)
                    if self._last_event_active_ts is not None:
                        tg = self._active_ts - self._last_event_active_ts
                        if tg >= 0.0:
                            self._arrival_gaps_active_sec.append(tg)
                    utc_hr = None
                    if ts_epoch is not None:
                        try:
                            utc_hr = datetime.utcfromtimestamp(float(ts_epoch)).hour
                        except Exception:
                            utc_hr = None
                    self._events.append({
                        "end_round_idx": r_idx,
                        "start_round_idx": r_idx - ended_len,
                        "depth": ended_len,
                        "end_ts_epoch": float(ts_epoch) if ts_epoch is not None else None,
                        "utc_hour": utc_hr,
                    })
                    self._last_event_round_in_seg = r_idx
                    self._last_event_round_global = r_idx
                    self._last_event_active_round = self._active_rounds
                    self._last_event_active_ts = self._active_ts
                    self._recent_event_rounds.append(r_idx)
                    if ended_len > self._obs_max_cold:
                        self._obs_max_cold = ended_len
                self._cur_cold = 0

            self._last_round_idx = r_idx
            if ts_epoch is not None:
                self._last_ts_epoch = float(ts_epoch)

            # Update hysteresis-latched escalation state
            c500 = sum(1 for r in self._recent_event_rounds if (self._last_round_idx - r) <= 500)
            c1200 = sum(1 for r in self._recent_event_rounds if (self._last_round_idx - r) <= 1200)
            c2000 = sum(1 for r in self._recent_event_rounds if (self._last_round_idx - r) <= 2000)
            if self._cur_cold >= 15 or c1200 >= 3 or (self._cur_cold >= 12 and c500 >= 2):
                self._escalated_level = "CEILING_BREAK_RISK"
                self._post_deep_cooldown_rounds = 0
            elif self._cur_cold >= 12 or (self._obs_max_cold >= 17 and c2000 >= 2):
                if self._escalated_level != "CEILING_BREAK_RISK":
                    self._escalated_level = "EXTREME_15PLUS"
                self._post_deep_cooldown_rounds = 0
            elif self._cur_cold >= 8 or c1200 >= 2:
                if self._escalated_level == "NONE":
                    self._escalated_level = "ELEVATED_12PLUS"
                self._post_deep_cooldown_rounds = 0
            elif self._cur_cold == 0 and self._post_deep_cooldown_rounds >= 8:
                # De-escalate only after >=2.0x hit AND >=8 clean rounds without >=8 cold cluster
                self._escalated_level = "NONE"

            return self._build_status_unlocked()

    def recommend_protection(
        self,
        balance: float,
        unit: float,
        T_entry: int = 4,
        retained_cushion: float = 0.0,
    ) -> Dict[str, Any]:
        with self._lock:
            st = self._build_status_unlocked()
            obs_m = st["obs_max_cold"]
            eff_equity = max(0.0, float(balance or 0.0)) + max(0.0, float(retained_cushion or 0.0))
            u = max(1.0, float(unit or 1.0))
            max_aff = int(math.floor(math.log2(1.0 + (eff_equity / u)))) if eff_equity >= u else 0
            rec_m = min(16, max_aff) if self.prioritize_m16 else min(15, max_aff)
            mode = f"PRIORITIZED_M{rec_m}"
            needed_m = max(16, (obs_m + self.buffer_steps) - max(2, int(T_entry)) + 1)
            if self.extend_17_18 and max_aff >= 17 and (needed_m >= 17 or obs_m >= 17):
                if (needed_m >= 18 or obs_m >= 18) and max_aff >= 18 and eff_equity >= u * ((2 ** 18) - 1):
                    rec_m = 18
                    mode = "CAPITAL_GATED_M18_BUFFER"
                elif eff_equity >= u * ((2 ** 17) - 1):
                    rec_m = 17
                    mode = "CAPITAL_GATED_M17_BUFFER"
            st["recommended_M"] = max(1, rec_m)
            st["recommended_M_mode"] = mode
            st["max_affordable_M"] = max_aff
            return st

    def _build_status_unlocked(self) -> Dict[str, Any]:
        c500 = sum(1 for r in self._recent_event_rounds if (self._last_round_idx - r) <= 500)
        c1200 = sum(1 for r in self._recent_event_rounds if (self._last_round_idx - r) <= 1200)
        c2000 = sum(1 for r in self._recent_event_rounds if (self._last_round_idx - r) <= 2000)

        if self._cur_cold >= 15 or c1200 >= 3 or (self._cur_cold >= 12 and c500 >= 2):
            warning_level = "CEILING_BREAK_RISK"
        elif self._cur_cold >= 12 or (self._obs_max_cold >= 17 and c2000 >= 2):
            warning_level = "EXTREME_15PLUS"
        elif self._cur_cold >= 8 or c1200 >= 2:
            warning_level = "ELEVATED_12PLUS"
        elif self._escalated_level != "NONE" and self._post_deep_cooldown_rounds < 8:
            warning_level = self._escalated_level
        else:
            warning_level = "NONE"

        if warning_level in ("CEILING_BREAK_RISK", "EXTREME_15PLUS"):
            t_bump = 2
            wait_out_bias = True
            pause_sidecars = True
            lock_n_to_1u = True
        elif warning_level == "ELEVATED_12PLUS":
            t_bump = 1
            wait_out_bias = False
            pause_sidecars = True
            lock_n_to_1u = False
        else:
            t_bump = 0
            wait_out_bias = False
            pause_sidecars = False
            lock_n_to_1u = False

        if self._continuity_guard_active:
            t_bump = max(t_bump, 1)
            pause_sidecars = True

        _empty_stats = {
            "n": 0,
            "mean": 0.0,
            "median": 0.0,
            "sd": 0.0,
            "se": 0.0,
            "p10": 0.0,
            "p90": 0.0,
        }
        gap_stats_active = (
            _compute_gap_stats(self._arrival_gaps_rounds)
            if len(self._arrival_gaps_rounds) >= 2
            else {**_empty_stats, "n": len(self._arrival_gaps_rounds)}
        )
        gap_stats_within_seg = (
            _compute_gap_stats(self._within_seg_arrival_gaps_rounds)
            if len(self._within_seg_arrival_gaps_rounds) >= 2
            else {**_empty_stats, "n": len(self._within_seg_arrival_gaps_rounds)}
        )
        since_last = (
            (self._last_round_idx - self._last_event_round_global)
            if self._last_event_round_global is not None
            else self._last_round_idx
        )
        since_last_active = (
            (self._active_rounds - self._last_event_active_round)
            if self._last_event_active_round is not None
            else self._active_rounds
        )
        return {
            "current_cold": self._cur_cold,
            "obs_max_cold": self._obs_max_cold,
            "events_12plus_count": len(self._events),
            "events_15plus_count": sum(v for d, v in self._depth_histogram.items() if d >= 15),
            "events_16plus_count": sum(v for d, v in self._depth_histogram.items() if d >= 16),
            "events_17plus_count": sum(v for d, v in self._depth_histogram.items() if d >= 17),
            "events_18plus_count": sum(v for d, v in self._depth_histogram.items() if d >= 18),
            "clusters_500r": c500,
            "clusters_1200r": c1200,
            "clusters_2000r": c2000,
            "has_prior_12plus_event": self._last_event_round_global is not None,
            "last_12plus_round_idx": self._last_event_round_global,
            "rounds_since_12plus": max(0, since_last),
            "active_rounds_since_12plus": max(0, since_last_active),
            "warning_level": warning_level,
            "regime_state": "CONTINUITY_GUARD" if self._continuity_guard_active else ("NORMAL" if warning_level == "NONE" else warning_level),
            "recommended_T_bump": t_bump,
            "recommended_T_floor": 6 if self._continuity_guard_active else 0,
            "wait_out_bias": wait_out_bias,
            "pause_sidecars": pause_sidecars,
            "lock_N_to_1u": lock_n_to_1u,
            "continuity_guard_active": self._continuity_guard_active,
            "warm_start_rounds": self._warm_start_rounds,
            "post_deep_cooldown_rounds": self._post_deep_cooldown_rounds,
            "arrival_gap_stats_rounds": gap_stats_active,
            "within_segment_arrival_gap_stats_rounds": gap_stats_within_seg,
            "depth_histogram": {str(k): v for k, v in sorted(self._depth_histogram.items())},
        }

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return self._build_status_unlocked()


def _main() -> None:
    parser = argparse.ArgumentParser(description="Backbone Guardian & Real-Archive Quantitative Study")
    parser.add_argument("--archive", type=str, default="", help="Path to round_data/all_rounds.jsonl")
    parser.add_argument("--ablation", action="store_true", help="Run purged walk-forward Baseline vs +SHTC vs +Guardian ablation benchmark")
    parser.add_argument("--config-ablation", action="store_true", help="Run Static Legacy Config vs Dynamic Wave Config walk-forward comparison")
    parser.add_argument("--out-json", type=str, default="", help="Optional path to save full JSON report")
    args = parser.parse_args()

    if args.archive:
        report = analyze_real_archive(args.archive)
        if args.ablation:
            report["ablation"] = run_walkforward_ablation(args.archive)
            cal = CausalSignalCalibrator()
            report["calibrator_decision"] = cal.apply_walkforward_calibration(report)
        if args.config_ablation:
            report["config_ablation"] = run_static_vs_dynamic_config_ablation(args.archive)
        if args.out_json:
            with open(args.out_json, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=2)
        print(json.dumps(report, indent=2))
    else:
        print(json.dumps({
            "note": "Pass --archive round_data/all_rounds.jsonl --ablation --config-ablation to run full OOS studies",
            "theoretical_schedule_50x": compute_campaign_schedule(50.0),
            "theoretical_schedule_100x": compute_campaign_schedule(100.0),
        }, indent=2))


if __name__ == "__main__":
    _main()
