#!/usr/bin/env python3
"""
=============================================================================
RUN STRUCTURE & CONDITIONAL TRANSITION ANALYZER (v1.0)
=============================================================================
Provides rigorous empirical measurement of game sequence dynamics:
1. Run length distributions:
   - Loss runs (1 to 35+ consecutive losses)
   - Win runs (1 to 13+ consecutive wins)
   - Target-specific runs (2x, 3x, 5x, 10x)
2. Conditional transition matrices:
   - P(Next = W | Current = W) vs P(Next = W | Current = L)
   - P(W | W)
   - P(W | W, W)
   - P(W | W, W, W)
   - P(W | W, W, W, W)
   - P(W | W, W, W, W, W)
3. Sequence survival probabilities:
   - P(survive Depth 2)
   - P(survive Depth 3)
   - P(survive Depth 4)
   - P(survive Depth 5)
4. Empirical hypothesis test on the "Skip One Round" rule:
   - P(W at t+1 | W at t) vs P(W at t+2 | W at t, skipping t+1)
   - Determines whether skipping a round genuinely improves conditional odds.
5. Statistical hypothesis tests (Z-test, odds ratio, 95% Wilson CIs) vs independent null.
=============================================================================
"""

import math
import random
from typing import List, Dict, Any, Tuple, Optional
from collections import Counter, defaultdict


def wilson_score_interval(successes: int, trials: int, confidence: float = 0.95) -> Tuple[float, float]:
    """Computes exact Wilson score confidence interval."""
    if trials == 0:
        return (0.0, 0.0)
    z = 1.95996  # 95% standard normal quantile
    p_hat = successes / trials
    denom = 1.0 + (z ** 2) / trials
    centre = (p_hat + (z ** 2) / (2 * trials)) / denom
    spread = (z / denom) * math.sqrt((p_hat * (1.0 - p_hat) / trials) + ((z ** 2) / (4 * trials ** 2)))
    low = max(0.0, centre - spread)
    high = min(1.0, centre + spread)
    return (round(low, 4), round(high, 4))


def two_proportion_z_test(s1: int, n1: int, s2: int, n2: int) -> Tuple[float, float, float]:
    """Computes two-proportion z-statistic, two-tailed p-value, and odds ratio."""
    if n1 == 0 or n2 == 0:
        return (0.0, 1.0, 0.0)
    p1 = s1 / n1
    p2 = s2 / n2
    p_pool = (s1 + s2) / (n1 + n2)
    se = math.sqrt(p_pool * (1.0 - p_pool) * (1.0 / n1 + 1.0 / n2)) if p_pool * (1.0 - p_pool) > 0 else 0.0
    z = (p1 - p2) / se if se > 0 else 0.0
    # Approximate two-tailed p-value via standard normal complementary error function
    p_value = math.erfc(abs(z) / math.sqrt(2.0))
    odds_ratio = (p1 / (1.0 - p1)) / (p2 / (1.0 - p2)) if (0 < p1 < 1 and 0 < p2 < 1) else 0.0
    return (round(z, 3), round(p_value, 5), round(odds_ratio, 3))


def compute_effective_sample_size(outcomes: List[int]) -> Dict[str, Any]:
    """
    Computes lag-1 autocorrelation rho_1 and Effective Sample Size (N_eff).
    Corrects for sequential dependence / clustering bias.
    """
    n = len(outcomes)
    if n < 3:
        return {"n": n, "n_eff": n, "rho_1": 0.0, "ratio": 1.0}
    
    mean_val = sum(outcomes) / n
    var_val = sum((x - mean_val) ** 2 for x in outcomes) / n
    if var_val == 0:
        return {"n": n, "n_eff": n, "rho_1": 0.0, "ratio": 1.0}
        
    cov_1 = sum((outcomes[i] - mean_val) * (outcomes[i + 1] - mean_val) for i in range(n - 1)) / (n - 1)
    rho_1 = max(-0.95, min(0.95, cov_1 / var_val))
    
    # N_eff formula: N * (1 - rho_1) / (1 + rho_1)
    factor = (1.0 - rho_1) / (1.0 + rho_1)
    n_eff = max(2.0, min(float(n), n * factor))
    
    return {
        "n": n,
        "n_eff": round(n_eff, 1),
        "rho_1": round(rho_1, 4),
        "eff_ratio": round(n_eff / n, 3)
    }


def block_bootstrap_transition(
    outcomes: List[int],
    block_size: int = 10,
    n_boot: int = 1000,
    seed: int = 42
) -> Dict[str, Any]:
    """
    Performs stationary block bootstrap on binary outcomes to derive
    dependence-aware 95% confidence intervals for P(W|W) and P(W|L).
    """
    n = len(outcomes)
    if n < block_size * 2:
        return {}
        
    rng = random.Random(seed)
    max_start = n - block_size
    
    boot_p_ww: List[float] = []
    boot_p_wl: List[float] = []
    boot_delta: List[float] = []
    
    for _ in range(n_boot):
        # Assemble bootstrapped stream of length n using random blocks
        boot_sample: List[int] = []
        while len(boot_sample) < n:
            start_idx = rng.randint(0, max_start)
            boot_sample.extend(outcomes[start_idx : start_idx + block_size])
        boot_sample = boot_sample[:n]
        
        ww = 0
        w_trials = 0
        wl = 0
        l_trials = 0
        
        for t in range(n - 1):
            if boot_sample[t] == 1:
                w_trials += 1
                if boot_sample[t + 1] == 1:
                    ww += 1
            else:
                l_trials += 1
                if boot_sample[t + 1] == 1:
                    wl += 1
                    
        p_ww = ww / w_trials if w_trials > 0 else 0.0
        p_wl = wl / l_trials if l_trials > 0 else 0.0
        boot_p_ww.append(p_ww)
        boot_p_wl.append(p_wl)
        boot_delta.append(p_ww - p_wl)
        
    boot_p_ww.sort()
    boot_p_wl.sort()
    boot_delta.sort()
    
    low_idx = int(0.025 * n_boot)
    high_idx = int(0.975 * n_boot)
    
    return {
        "block_size": block_size,
        "n_bootstraps": n_boot,
        "p_ww_median": round(boot_p_ww[n_boot // 2], 4),
        "p_ww_95ci": (round(boot_p_ww[low_idx], 4), round(boot_p_ww[high_idx], 4)),
        "p_wl_median": round(boot_p_wl[n_boot // 2], 4),
        "p_wl_95ci": (round(boot_p_wl[low_idx], 4), round(boot_p_wl[high_idx], 4)),
        "delta_median": round(boot_delta[n_boot // 2], 4),
        "delta_95ci": (round(boot_delta[low_idx], 4), round(boot_delta[high_idx], 4))
    }


def cluster_bootstrap_survival(
    outcomes: List[int],
    depths: List[int] = [2, 3, 4, 5],
    n_boot: int = 1000,
    seed: int = 42,
    block_size: int = 20
) -> Dict[int, Dict[str, Any]]:
    """
    Computes dependence-aware confidence intervals for sequence survival rates using
    a moving stationary block bootstrap.
    
    CRITICAL ESTIMAND UNIFICATION:
    Resampling individual run-clusters with replacement artificially concatenates
    adjacent 1-clusters (e.g. [1] + [1] = [1, 1]), inflating D2 survival from 49% to 74%.
    Moving block bootstrapping preserves the true temporal autocorrelation, streak
    clustering, and baseline win rate without generating spurious run-stitching artifacts.
    """
    n = len(outcomes)
    max_d = max(depths)
    if n < max_d + block_size:
        return {}
        
    rng = random.Random(seed)
    
    # Overlapping blocks of size block_size
    n_blocks = n - block_size + 1
    blocks = [outcomes[i : i + block_size] for i in range(n_blocks)]
    
    boot_surv: Dict[int, List[float]] = {d: [] for d in depths}
    
    for _ in range(n_boot):
        # Resample contiguous blocks until full stream length n is covered
        resampled_stream: List[int] = []
        while len(resampled_stream) < n:
            b = rng.choice(blocks)
            resampled_stream.extend(b)
        resampled_stream = resampled_stream[:n]
        
        # Canonical survival computation on resampled stream
        for d in depths:
            attempts = 0
            survived = 0
            for t in range(n - d):
                if resampled_stream[t] == 1:
                    attempts += 1
                    if all(resampled_stream[t + step] == 1 for step in range(d)):
                        survived += 1
            rate = survived / attempts if attempts > 0 else 0.0
            boot_surv[d].append(rate)
            
    res: Dict[int, Dict[str, Any]] = {}
    low_idx = int(0.025 * n_boot)
    high_idx = int(0.975 * n_boot)
    
    for d in depths:
        boot_surv[d].sort()
        res[d] = {
            "median_survival": round(boot_surv[d][n_boot // 2], 4),
            "cluster_bootstrap_95ci": (round(boot_surv[d][low_idx], 4), round(boot_surv[d][high_idx], 4))
        }
        
    return res


def permutation_null_test(
    outcomes: List[int],
    target: float = 2.0,
    depths: List[int] = [2, 3, 4, 5],
    n_perms: int = 1000,
    seed: int = 42
) -> Dict[str, Any]:
    """
    Shuffles the empirical outcome stream 1,000 times to destroy temporal ordering.
    Tests whether observed clustering, max win run, and sequence survival
    significantly exceed the exchangeable null.
    """
    n = len(outcomes)
    if n < 5:
        return {}
        
    # Observed metrics
    observed_p_ww = 0.0
    w_trials = sum(outcomes[:-1])
    if w_trials > 0:
        ww_hits = sum(1 for t in range(n - 1) if outcomes[t] == 1 and outcomes[t + 1] == 1)
        observed_p_ww = ww_hits / w_trials
        
    # Observed max win run
    max_run_obs = 0
    curr_run = 0
    for x in outcomes:
        if x == 1:
            curr_run += 1
            if curr_run > max_run_obs: max_run_obs = curr_run
        else:
            curr_run = 0
            
    # Observed survival rates
    surv_obs: Dict[int, float] = {}
    for d in depths:
        att = sum(1 for t in range(n - d) if outcomes[t] == 1)
        surv = sum(1 for t in range(n - d) if all(outcomes[t + step] == 1 for step in range(d)))
        surv_obs[d] = surv / att if att > 0 else 0.0
        
    # Permutation runs
    rng = random.Random(seed)
    perm_pool = list(outcomes)
    
    count_ww_greater = 0
    count_max_run_greater = 0
    count_surv_greater = {d: 0 for d in depths}
    
    for _ in range(n_perms):
        rng.shuffle(perm_pool)
        
        # Permuted P(W|W)
        if w_trials > 0:
            p_ww_perm = sum(1 for t in range(n - 1) if perm_pool[t] == 1 and perm_pool[t + 1] == 1) / w_trials
            if p_ww_perm >= observed_p_ww:
                count_ww_greater += 1
                
        # Permuted max run
        m_run = 0
        c_run = 0
        for x in perm_pool:
            if x == 1:
                c_run += 1
                if c_run > m_run: m_run = c_run
            else:
                c_run = 0
        if m_run >= max_run_obs:
            count_max_run_greater += 1
            
        # Permuted survival
        for d in depths:
            att_p = sum(1 for t in range(n - d) if perm_pool[t] == 1)
            surv_p = sum(1 for t in range(n - d) if all(perm_pool[t + step] == 1 for step in range(d)))
            rate_p = surv_p / att_p if att_p > 0 else 0.0
            if rate_p >= surv_obs[d]:
                count_surv_greater[d] += 1
                
    p_val_ww = count_ww_greater / n_perms
    p_val_max_run = count_max_run_greater / n_perms
    p_val_surv = {d: round(count_surv_greater[d] / n_perms, 4) for d in depths}
    
    return {
        "n_permutations": n_perms,
        "observed_p_ww": round(observed_p_ww, 4),
        "permutation_p_val_p_ww": round(p_val_ww, 4),
        "clustering_statistically_significant": (p_val_ww < 0.05 and observed_p_ww > sum(outcomes)/n),
        "observed_max_win_run": max_run_obs,
        "permutation_p_val_max_run": round(p_val_max_run, 4),
        "survival_permutation_p_values": p_val_surv
    }


class RunStructureAnalyzer:
    """
    Analyzes historical round sequences to quantify run structures,
    conditional transition matrices, and multi-step survival probabilities.
    """

    def __init__(self, multipliers: List[float]):
        self.multipliers = [float(m) for m in multipliers if m is not None and float(m) > 0]
        self.n = len(self.multipliers)

    def analyze_run_distribution(self, target: float = 2.0) -> Dict[str, Any]:
        """
        Computes the complete run-length distributions for consecutive wins and consecutive losses.
        """
        if self.n == 0:
            return {}

        win_runs: List[int] = []
        loss_runs: List[int] = []

        curr_win = 0
        curr_loss = 0

        for m in self.multipliers:
            if m >= target:
                if curr_loss > 0:
                    loss_runs.append(curr_loss)
                    curr_loss = 0
                curr_win += 1
            else:
                if curr_win > 0:
                    win_runs.append(curr_win)
                    curr_win = 0
                curr_loss += 1

        if curr_win > 0:
            win_runs.append(curr_win)
        if curr_loss > 0:
            loss_runs.append(curr_loss)

        win_counter = Counter(win_runs)
        loss_counter = Counter(loss_runs)

        return {
            "target": target,
            "total_rounds": self.n,
            "total_win_runs": len(win_runs),
            "total_loss_runs": len(loss_runs),
            "max_win_run": max(win_runs) if win_runs else 0,
            "max_loss_run": max(loss_runs) if loss_runs else 0,
            "mean_win_run": round(sum(win_runs) / len(win_runs), 2) if win_runs else 0.0,
            "mean_loss_run": round(sum(loss_runs) / len(loss_runs), 2) if loss_runs else 0.0,
            "win_run_distribution": dict(sorted(win_counter.items())),
            "loss_run_distribution": dict(sorted(loss_counter.items()))
        }

    def analyze_conditional_transition_probabilities(self, target: float = 2.0, max_k: int = 5) -> Dict[str, Any]:
        """
        Computes P(W), P(W | W), P(W | W^2), ..., P(W | W^k) and compares with independent null.
        """
        if self.n == 0:
            return {}

        outcomes = [1 if m >= target else 0 for m in self.multipliers]
        unconditional_wins = sum(outcomes)
        unconditional_rate = unconditional_wins / self.n

        # First-order 2x2 transition matrix
        ll = 0
        lw = 0
        wl = 0
        ww = 0

        for t in range(self.n - 1):
            curr_o = outcomes[t]
            next_o = outcomes[t + 1]
            if curr_o == 0 and next_o == 0:
                ll += 1
            elif curr_o == 0 and next_o == 1:
                lw += 1
            elif curr_o == 1 and next_o == 0:
                wl += 1
            elif curr_o == 1 and next_o == 1:
                ww += 1

        p_w_given_l = lw / (ll + lw) if (ll + lw) > 0 else 0.0
        p_w_given_w = ww / (wl + ww) if (wl + ww) > 0 else 0.0

        # Higher-order conditional win probabilities: P(W | k consecutive W)
        k_history: Dict[int, Dict[str, Any]] = {}

        for k in range(1, max_k + 1):
            trials = 0
            wins = 0
            for t in range(k, self.n):
                # Condition: the previous k rounds were all wins
                if all(outcomes[t - j] == 1 for j in range(1, k + 1)):
                    trials += 1
                    if outcomes[t] == 1:
                        wins += 1

            obs_rate = wins / trials if trials > 0 else 0.0
            ci = wilson_score_interval(wins, trials)
            z_stat, p_val, odds_ratio = two_proportion_z_test(wins, trials, unconditional_wins, self.n)

            # Expected theoretical rate if independent
            null_rate = unconditional_rate
            edge_vs_null = obs_rate - null_rate

            k_history[k] = {
                "condition": f"P(W | previous {k} W)",
                "trials": trials,
                "wins": wins,
                "empirical_rate": round(obs_rate, 4),
                "unconditional_rate": round(unconditional_rate, 4),
                "edge_vs_unconditional": round(edge_vs_null, 4),
                "ci_95": ci,
                "z_statistic": z_stat,
                "p_value": p_val,
                "odds_ratio": odds_ratio,
                "statistically_significant": (p_val < 0.05)
            }

        return {
            "target": target,
            "total_rounds": self.n,
            "unconditional_rate": round(unconditional_rate, 4),
            "unconditional_ci_95": wilson_score_interval(unconditional_wins, self.n),
            "transition_matrix": {
                "P(W | W)": round(p_w_given_w, 4),
                "P(L | W)": round(1.0 - p_w_given_w, 4),
                "P(W | L)": round(p_w_given_l, 4),
                "P(L | L)": round(1.0 - p_w_given_l, 4),
                "counts": {"WW": ww, "WL": wl, "LW": lw, "LL": ll}
            },
            "higher_order_conditionals": k_history
        }

    def analyze_sequence_survival_probabilities(self, target: float = 2.0, depths: List[int] = [2, 3, 4, 5]) -> Dict[str, Any]:
        """
        Calculates empirical sequence survival rates from an initial hit at step 1:
        P(survive depth d | hit at step 1).
        """
        if self.n == 0:
            return {}

        outcomes = [1 if m >= target else 0 for m in self.multipliers]
        max_d = max(depths)

        # Count every occasion where step 1 is a win
        depth_attempts: Dict[int, int] = {d: 0 for d in depths}
        depth_survivals: Dict[int, int] = {d: 0 for d in depths}

        for t in range(self.n - max_d):
            if outcomes[t] == 1:
                # Opportunity initiated at t
                for d in depths:
                    depth_attempts[d] += 1
                    # Sequence survives depth d if rounds t, t+1, ..., t+d-1 are all wins
                    if all(outcomes[t + step] == 1 for step in range(d)):
                        depth_survivals[d] += 1

        survival_metrics = {}
        for d in depths:
            att = depth_attempts[d]
            surv = depth_survivals[d]
            rate = surv / att if att > 0 else 0.0
            null_rate = (sum(outcomes) / self.n) ** d
            survival_metrics[d] = {
                "depth": d,
                "attempts": att,
                "survived": surv,
                "empirical_survival_rate": round(rate, 4),
                "theoretical_independent_rate": round(null_rate, 4),
                "ci_95": wilson_score_interval(surv, att),
                "ratio_vs_independent": round(rate / null_rate, 3) if null_rate > 0 else 0.0
            }

        return {
            "target": target,
            "total_rounds": self.n,
            "survival_metrics": survival_metrics
        }

    def evaluate_skip_one_round_hypothesis(self, target: float = 2.0) -> Dict[str, Any]:
        """
        Empirically tests the 'Skip One Round' rule:
        After a target hit at round t:
        - Strategy A (Immediate): Bets on round t+1.
          Observed rate = P(W_{t+1} | W_t)
        - Strategy B (Skip One): Skips round t+1, bets on round t+2.
          Observed rate = P(W_{t+2} | W_t)
        - Strategy C (Skip if t+1 lost): Bets on round t+2 only if t+1 was a loss (breather).
          Observed rate = P(W_{t+2} | W_t, L_{t+1})
        """
        if self.n < 3:
            return {}

        outcomes = [1 if m >= target else 0 for m in self.multipliers]

        strat_a_trials = 0
        strat_a_wins = 0

        strat_b_trials = 0
        strat_b_wins = 0

        strat_c_trials = 0
        strat_c_wins = 0

        for t in range(self.n - 2):
            if outcomes[t] == 1:
                # Strategy A: immediate t+1
                strat_a_trials += 1
                if outcomes[t + 1] == 1:
                    strat_a_wins += 1

                # Strategy B: skip t+1, bet t+2 unconditionally
                strat_b_trials += 1
                if outcomes[t + 2] == 1:
                    strat_b_wins += 1

                # Strategy C: skip t+1, bet t+2 only if t+1 crashed (mild turbulence)
                if outcomes[t + 1] == 0:
                    strat_c_trials += 1
                    if outcomes[t + 2] == 1:
                        strat_c_wins += 1

        rate_a = strat_a_wins / strat_a_trials if strat_a_trials > 0 else 0.0
        rate_b = strat_b_wins / strat_b_trials if strat_b_trials > 0 else 0.0
        rate_c = strat_c_wins / strat_c_trials if strat_c_trials > 0 else 0.0

        ci_a = wilson_score_interval(strat_a_wins, strat_a_trials)
        ci_b = wilson_score_interval(strat_b_wins, strat_b_trials)
        ci_c = wilson_score_interval(strat_c_wins, strat_c_trials)

        z_b_vs_a, p_b_vs_a, or_b = two_proportion_z_test(strat_b_wins, strat_b_trials, strat_a_wins, strat_a_trials)

        return {
            "target": target,
            "strategy_a_immediate": {
                "description": "Immediate bet on round t+1 after hit at t",
                "trials": strat_a_trials,
                "wins": strat_a_wins,
                "win_rate": round(rate_a, 4),
                "ci_95": ci_a
            },
            "strategy_b_unconditional_skip": {
                "description": "Skip round t+1, bet on round t+2 after hit at t",
                "trials": strat_b_trials,
                "wins": strat_b_wins,
                "win_rate": round(rate_b, 4),
                "ci_95": ci_b,
                "delta_vs_immediate": round(rate_b - rate_a, 4),
                "z_test_vs_immediate": z_b_vs_a,
                "p_value": p_b_vs_a,
                "skip_advantage_statistically_significant": (p_b_vs_a < 0.05 and rate_b > rate_a)
            },
            "strategy_c_turbulence_skip": {
                "description": "Bet on t+2 only if round t+1 was a loss (mild turbulence)",
                "trials": strat_c_trials,
                "wins": strat_c_wins,
                "win_rate": round(rate_c, 4),
                "ci_95": ci_c,
                "delta_vs_immediate": round(rate_c - rate_a, 4)
            }
        }

    def evaluate_economic_skip_comparison(self, target: float = 2.0, base_stake: float = 1.0) -> Dict[str, Any]:
        """
        Conducts a rigorous economic comparison of Immediate vs Skip vs Conditional Skip
        on the exact same set of eligible opportunities.
        Computes P&L, Drawdown, Wins, Losses, and ROI.
        """
        if self.n < 3:
            return {}

        outcomes = [1 if m >= target else 0 for m in self.multipliers]
        eligible_opps = 0

        # Performance trackers
        strategies = {
            "Immediate_t1": {"bets": 0, "wins": 0, "losses": 0, "pnl": 0.0, "peak": 0.0, "max_dd": 0.0},
            "Unconditional_Skip_t2": {"bets": 0, "wins": 0, "losses": 0, "pnl": 0.0, "peak": 0.0, "max_dd": 0.0},
            "Turbulence_Skip_t2": {"bets": 0, "wins": 0, "losses": 0, "pnl": 0.0, "peak": 0.0, "max_dd": 0.0},
            "Volatility_Gated_Skip": {"bets": 0, "wins": 0, "losses": 0, "pnl": 0.0, "peak": 0.0, "max_dd": 0.0}
        }

        # Precompute rolling standard deviation of crash multipliers for volatility gate
        volatilities = [0.0] * self.n
        for i in range(10, self.n):
            window = self.multipliers[i-10:i]
            mean_w = sum(window) / 10.0
            var_w = sum((m - mean_w) ** 2 for m in window) / 10.0
            volatilities[i] = math.sqrt(var_w)
        med_vol = sorted(volatilities)[len(volatilities) // 2] if volatilities else 1.0

        for t in range(self.n - 2):
            if outcomes[t] == 1:
                eligible_opps += 1
                
                # 1. Immediate t+1
                s1 = strategies["Immediate_t1"]
                s1["bets"] += 1
                if outcomes[t + 1] == 1:
                    s1["wins"] += 1
                    s1["pnl"] += round((target - 1.0) * base_stake, 2)
                else:
                    s1["losses"] += 1
                    s1["pnl"] -= base_stake
                if s1["pnl"] > s1["peak"]: s1["peak"] = s1["pnl"]
                dd1 = s1["peak"] - s1["pnl"]
                if dd1 > s1["max_dd"]: s1["max_dd"] = dd1

                # 2. Unconditional Skip t+2
                s2 = strategies["Unconditional_Skip_t2"]
                s2["bets"] += 1
                if outcomes[t + 2] == 1:
                    s2["wins"] += 1
                    s2["pnl"] += round((target - 1.0) * base_stake, 2)
                else:
                    s2["losses"] += 1
                    s2["pnl"] -= base_stake
                if s2["pnl"] > s2["peak"]: s2["peak"] = s2["pnl"]
                dd2 = s2["peak"] - s2["pnl"]
                if dd2 > s2["max_dd"]: s2["max_dd"] = dd2

                # 3. Turbulence Skip: Bet on t+2 ONLY if t+1 crashed (mild turbulence breather)
                s3 = strategies["Turbulence_Skip_t2"]
                if outcomes[t + 1] == 0:
                    s3["bets"] += 1
                    if outcomes[t + 2] == 1:
                        s3["wins"] += 1
                        s3["pnl"] += round((target - 1.0) * base_stake, 2)
                    else:
                        s3["losses"] += 1
                        s3["pnl"] -= base_stake
                    if s3["pnl"] > s3["peak"]: s3["peak"] = s3["pnl"]
                    dd3 = s3["peak"] - s3["pnl"]
                    if dd3 > s3["max_dd"]: s3["max_dd"] = dd3

                # 4. Volatility-Gated Skip: If volatility elevated, skip to t+2; else immediate t+1
                s4 = strategies["Volatility_Gated_Skip"]
                s4["bets"] += 1
                bet_round = (t + 2) if volatilities[t] > med_vol else (t + 1)
                if outcomes[bet_round] == 1:
                    s4["wins"] += 1
                    s4["pnl"] += round((target - 1.0) * base_stake, 2)
                else:
                    s4["losses"] += 1
                    s4["pnl"] -= base_stake
                if s4["pnl"] > s4["peak"]: s4["peak"] = s4["pnl"]
                dd4 = s4["peak"] - s4["pnl"]
                if dd4 > s4["max_dd"]: s4["max_dd"] = dd4

        res = {"target": target, "eligible_opportunities": eligible_opps, "strategies": {}}
        base_pnl = strategies["Immediate_t1"]["pnl"]
        base_wr = (strategies["Immediate_t1"]["wins"] / strategies["Immediate_t1"]["bets"]) if strategies["Immediate_t1"]["bets"] > 0 else 0.0

        for name, data in strategies.items():
            wr = (data["wins"] / data["bets"]) if data["bets"] > 0 else 0.0
            wagered = data["bets"] * base_stake
            roi = (data["pnl"] / wagered * 100.0) if wagered > 0 else 0.0
            ci = wilson_score_interval(data["wins"], data["bets"])
            z_val, p_val, _ = two_proportion_z_test(
                data["wins"], data["bets"],
                strategies["Immediate_t1"]["wins"], strategies["Immediate_t1"]["bets"]
            )
            res["strategies"][name] = {
                "opportunities": eligible_opps,
                "bets_placed": data["bets"],
                "wins": data["wins"],
                "losses": data["losses"],
                "win_rate_pct": round(wr * 100.0, 2),
                "win_rate_ci95": ci,
                "net_pnl_kes": round(data["pnl"], 2),
                "max_drawdown_kes": round(data["max_dd"], 2),
                "roi_pct": round(roi, 2),
                "delta_pnl_vs_immediate": round(data["pnl"] - base_pnl, 2),
                "delta_win_rate_vs_immediate": round((wr - base_wr) * 100.0, 2),
                "z_test_vs_immediate": z_val,
                "p_value_vs_immediate": p_val
            }
        return res

    def analyze_state_conditional_survival(self, target: float = 2.0, depths: List[int] = [2, 3, 4, 5]) -> Dict[str, Any]:
        """
        Computes conditional sequence survival probabilities conditioned on state at decision point:
        P(D_k | Preceding Streak), P(D_k | Win Density Regime), P(D_k | Volatility State).
        Provides empirical justification for dynamic depth selection.
        """
        if self.n < 20:
            return {}

        outcomes = [1 if m >= target else 0 for m in self.multipliers]
        max_d = max(depths)

        # Precompute states for all rounds
        # 1. Preceding streak
        streaks = [0] * self.n
        curr_s = 0
        for i in range(self.n):
            streaks[i] = curr_s
            curr_s = (curr_s + 1) if outcomes[i] == 1 else 0

        # 2. Rolling 15-round win density
        densities = [0.0] * self.n
        for i in range(15, self.n):
            densities[i] = sum(outcomes[i-15:i]) / 15.0

        # 3. Rolling 15-round crash volatility
        vols = [0.0] * self.n
        for i in range(15, self.n):
            window = self.multipliers[i-15:i]
            m_val = sum(window) / 15.0
            vols[i] = math.sqrt(sum((x - m_val) ** 2 for x in window) / 15.0)
        sorted_vols = sorted(vols[15:])
        v_low = sorted_vols[len(sorted_vols) // 3] if sorted_vols else 1.0
        v_high = sorted_vols[(2 * len(sorted_vols)) // 3] if sorted_vols else 2.0

        state_buckets = {
            "Streak_1 (Isolated Hit)": {"attempts": 0, "survived": {d: 0 for d in depths}},
            "Streak_2 (Run of 2)": {"attempts": 0, "survived": {d: 0 for d in depths}},
            "Streak_3_Plus (Hot Streak)": {"attempts": 0, "survived": {d: 0 for d in depths}},
            "Regime_Cold (Win Dens < 15%)": {"attempts": 0, "survived": {d: 0 for d in depths}},
            "Regime_Normal (15-30%)": {"attempts": 0, "survived": {d: 0 for d in depths}},
            "Regime_Hot (Win Dens > 30%)": {"attempts": 0, "survived": {d: 0 for d in depths}},
            "Vol_Low (Bottom 33%)": {"attempts": 0, "survived": {d: 0 for d in depths}},
            "Vol_Medium (Mid 33%)": {"attempts": 0, "survived": {d: 0 for d in depths}},
            "Vol_High (Top 33%)": {"attempts": 0, "survived": {d: 0 for d in depths}}
        }

        for t in range(15, self.n - max_d):
            if outcomes[t] == 1:
                # Active states at round t
                active_keys = []
                # Streak
                s_val = streaks[t]
                if s_val == 0:
                    active_keys.append("Streak_1 (Isolated Hit)")
                elif s_val == 1:
                    active_keys.append("Streak_2 (Run of 2)")
                else:
                    active_keys.append("Streak_3_Plus (Hot Streak)")

                # Density
                d_val = densities[t]
                if d_val < 0.15:
                    active_keys.append("Regime_Cold (Win Dens < 15%)")
                elif d_val <= 0.30:
                    active_keys.append("Regime_Normal (15-30%)")
                else:
                    active_keys.append("Regime_Hot (Win Dens > 30%)")

                # Volatility
                vol_val = vols[t]
                if vol_val <= v_low:
                    active_keys.append("Vol_Low (Bottom 33%)")
                elif vol_val <= v_high:
                    active_keys.append("Vol_Medium (Mid 33%)")
                else:
                    active_keys.append("Vol_High (Top 33%)")

                for k in active_keys:
                    state_buckets[k]["attempts"] += 1
                    for d in depths:
                        if all(outcomes[t + step] == 1 for step in range(d)):
                            state_buckets[k]["survived"][d] += 1

        results = {}
        for state_name, data in state_buckets.items():
            att = data["attempts"]
            results[state_name] = {"attempts": att, "depth_survival": {}}
            for d in depths:
                surv = data["survived"][d]
                rate = (surv / att) if att > 0 else 0.0
                ci = wilson_score_interval(surv, att)
                results[state_name]["depth_survival"][d] = {
                    "survived": surv,
                    "survival_rate_pct": round(rate * 100.0, 2),
                    "ci95": ci
                }
        return {"target": target, "state_survival": results}

    def analyze_non_overlapping_survival(self, target: float = 2.0, depths: List[int] = [2, 3, 4, 5]) -> Dict[str, Any]:
        """
        Computes sequence survival rates using strictly non-overlapping opportunities
        to eliminate statistical dependence and overlap bias.
        """
        outcomes = [1 if m >= target else 0 for m in self.multipliers]
        res = {}
        for d in depths:
            attempts = 0
            survived = 0
            t = 0
            while t <= self.n - d:
                if outcomes[t] == 1:
                    attempts += 1
                    if all(outcomes[t + step] == 1 for step in range(d)):
                        survived += 1
                    # Jump forward by d rounds to ensure strict independence
                    t += d
                else:
                    t += 1
            rate = (survived / attempts) if attempts > 0 else 0.0
            res[d] = {
                "depth": d,
                "independent_attempts": attempts,
                "survived": survived,
                "independent_survival_rate_pct": round(rate * 100.0, 2),
                "ci95": wilson_score_interval(survived, attempts)
            }
        return {"target": target, "non_overlapping_survival": res}

    def analyze_dependence_aware_statistics(self, target: float = 2.0, n_boot: int = 1000, n_perm: int = 1000) -> Dict[str, Any]:
        """
        Executes full battery of dependence-aware statistics:
        - Effective Sample Size (N_eff) via autocorrelation rho_1
        - Block Bootstrap for transition matrix
        - Run/Cluster Bootstrap for sequence survival CIs
        - Permutation Null Testing for clustering & survival significance
        - Non-overlapping sequence survival
        """
        outcomes = [1 if m >= target else 0 for m in self.multipliers]
        ess = compute_effective_sample_size(outcomes)
        block_boot = block_bootstrap_transition(outcomes, block_size=10, n_boot=n_boot)
        cluster_boot = cluster_bootstrap_survival(outcomes, depths=[2, 3, 4, 5], n_boot=n_boot)
        perm_test = permutation_null_test(outcomes, target=target, depths=[2, 3, 4, 5], n_perms=n_perm)
        non_overlap = self.analyze_non_overlapping_survival(target=target, depths=[2, 3, 4, 5])
        
        return {
            "target": target,
            "effective_sample_size": ess,
            "block_bootstrap_transitions": block_boot,
            "cluster_bootstrap_survival": cluster_boot,
            "permutation_null_test": perm_test,
            "non_overlapping_survival": non_overlap
        }

    def print_comprehensive_run_report(self):
        """Prints a complete, beautifully structured terminal report."""
        print("\n" + "=" * 110)
        print("RUN STRUCTURE & CONDITIONAL PERSISTENCE AUDIT (SCIENTIFIC NULL HYPOTHESIS TEST)")
        print("=" * 110)
        print(f"Dataset Size: {self.n:,} consecutive rounds analyzed.\n")

        for target in [2.0, 3.0, 5.0, 10.0]:
            print("-" * 110)
            print(f"TARGET MULTIPLIER: {target:.1f}x")
            print("-" * 110)

            # 1. Runs
            rd = self.analyze_run_distribution(target)
            print(f"Total Win Runs (>= {target}x) : {rd.get('total_win_runs', 0):,} | Max Win Run : {rd.get('max_win_run', 0)} | Mean: {rd.get('mean_win_run', 0.0)}")
            print(f"Total Loss Runs (< {target}x) : {rd.get('total_loss_runs', 0):,} | Max Loss Run: {rd.get('max_loss_run', 0)} | Mean: {rd.get('mean_loss_run', 0.0)}")

            # 2. Transition matrix & higher order conditionals
            cond = self.analyze_conditional_transition_probabilities(target, max_k=5)
            unc_rate = cond.get("unconditional_rate", 0.0)
            tm = cond.get("transition_matrix", {})
            print(f"Unconditional Base Rate P(W) : {unc_rate * 100:.2f}% (CI: [{cond['unconditional_ci_95'][0]*100:.1f}%, {cond['unconditional_ci_95'][1]*100:.1f}%])")
            print(f"Transition Matrix: P(W|W) = {tm.get('P(W | W)', 0.0)*100:.2f}% | P(W|L) = {tm.get('P(W | L)', 0.0)*100:.2f}% | Difference = {(tm.get('P(W | W)', 0.0) - tm.get('P(W | L)', 0.0))*100:+.2f}%")

            print("\nHigher-Order Conditional Win Probabilities vs Unconditional Null:")
            print(f"  {'Condition':<25} {'Trials':>8} {'Wins':>6} {'Emp Rate':>10} {'Null Rate':>10} {'Edge':>8} {'95% CI':>16} {'Z-Stat':>8} {'P-Value':>10}")
            print("  " + "-" * 100)
            for k, metrics in cond.get("higher_order_conditionals", {}).items():
                ci_str = f"[{metrics['ci_95'][0]*100:.1f}%, {metrics['ci_95'][1]*100:.1f}%]"
                print(f"  {metrics['condition']:<25} {metrics['trials']:>8} {metrics['wins']:>6} {metrics['empirical_rate']*100:>9.2f}% {metrics['unconditional_rate']*100:>9.2f}% {metrics['edge_vs_unconditional']*100:>+7.2f}% {ci_str:>16} {metrics['z_statistic']:>8.2f} {metrics['p_value']:>10.4f}")

            # 3. Sequence Survival Probabilities
            surv = self.analyze_sequence_survival_probabilities(target, depths=[2, 3, 4, 5])
            print("\nSequence Survival Probabilities (From Step 1 Hit):")
            print(f"  {'Depth':<8} {'Attempts':>10} {'Survived':>10} {'Empirical Survival':>20} {'Theoretical Null':>18} {'Ratio vs Null':>15}")
            print("  " + "-" * 85)
            for d, sm in surv.get("survival_metrics", {}).items():
                print(f"  D{d:<7} {sm['attempts']:>10,} {sm['survived']:>10,} {sm['empirical_survival_rate']*100:>19.2f}% {sm['theoretical_independent_rate']*100:>17.3f}% {sm['ratio_vs_independent']:>14.2f}x")

            # 4. Skip Hypothesis & Economic Comparison
            econ_skip = self.evaluate_economic_skip_comparison(target)
            print("\nEconomic Skip-One-Round Comparison (Exact Same Eligible Opportunities):")
            print(f"  {'Strategy':<25} {'Opps':>6} {'Bets':>6} {'Wins':>6} {'Win%':>7} {'Net PnL':>11} {'Max DD':>10} {'ROI%':>7} {'Delta PnL':>10} {'p-val':>8}")
            print("  " + "-" * 98)
            for sname, sdata in econ_skip.get("strategies", {}).items():
                pnl_s = f"{sdata['net_pnl_kes']:+.2f} K"
                dd_s = f"{sdata['max_drawdown_kes']:.2f} K"
                d_pnl_s = f"{sdata['delta_pnl_vs_immediate']:+.2f} K"
                print(f"  {sname:<25} {sdata['opportunities']:>6} {sdata['bets_placed']:>6} {sdata['wins']:>6} {sdata['win_rate_pct']:>6.1f}% {pnl_s:>11} {dd_s:>10} {sdata['roi_pct']:>+6.1f}% {d_pnl_s:>10} {sdata['p_value_vs_immediate']:>8.4f}")

            # 5. Dependence-Aware & Bootstrap Inference (Computed for 2.0x and 3.0x)
            if target in [2.0, 3.0]:
                dep_stats = self.analyze_dependence_aware_statistics(target, n_boot=500, n_perm=500)
                ess = dep_stats.get("effective_sample_size", {})
                bboot = dep_stats.get("block_bootstrap_transitions", {})
                cboot = dep_stats.get("cluster_bootstrap_survival", {})
                perm = dep_stats.get("permutation_null_test", {})
                non_ov = dep_stats.get("non_overlapping_survival", {}).get("non_overlapping_survival", {})

                print("\nDependence-Aware & Bootstrap Inference:")
                print(f"  Effective Sample Size (N_eff): {ess.get('n_eff', 0)} / {ess.get('n', 0)} (rho_1 autocorrelation = {ess.get('rho_1', 0.0):+.4f})")
                print(f"  Block Bootstrap 95% CI on P(W|W): [{bboot.get('p_ww_95ci', (0,0))[0]*100:.1f}%, {bboot.get('p_ww_95ci', (0,0))[1]*100:.1f}%] (Median: {bboot.get('p_ww_median', 0)*100:.1f}%)")
                print(f"  Permutation Null Test P-Val [P(W|W) > Null]: {perm.get('permutation_p_val_p_ww', 1.0):.4f} | Max Run P-Val: {perm.get('permutation_p_val_max_run', 1.0):.4f}")
                
                print("  Cluster Bootstrap 95% CIs on Sequence Survival (Independent Cluster Resampling):")
                for d in [2, 3, 4, 5]:
                    cb = cboot.get(d, {})
                    nov = non_ov.get(d, {})
                    ci = cb.get("cluster_bootstrap_95ci", (0.0, 0.0))
                    print(f"    D{d}: Cluster-Boot 95% CI [{ci[0]*100:.1f}%, {ci[1]*100:.1f}%] | Independent Non-Overlapping Rate: {nov.get('independent_survival_rate_pct', 0.0):.1f}% (Trials: {nov.get('independent_attempts', 0)})")

            # 6. State-Conditional Sequence Survival (Only printed for 2.0x target)
            if target == 2.0:
                state_surv = self.analyze_state_conditional_survival(target=2.0, depths=[2, 3, 4, 5])
                print("\nState-Conditional Sequence Survival Probabilities P(Depth | Decision State):")
                print(f"  {'Decision State':<32} {'Opps':>6} {'P(D2)':>10} {'P(D3)':>10} {'P(D4)':>10} {'P(D5)':>10}")
                print("  " + "-" * 84)
                for st_name, st_data in state_surv.get("state_survival", {}).items():
                    d_rates = [f"{st_data['depth_survival'][d]['survival_rate_pct']:.1f}%" for d in [2, 3, 4, 5]]
                    print(f"  {st_name:<32} {st_data['attempts']:>6} {d_rates[0]:>10} {d_rates[1]:>10} {d_rates[2]:>10} {d_rates[3]:>10}")
            print()

        print("=" * 110)

    def print_full_report(self):
        self.print_comprehensive_run_report()


if __name__ == "__main__":
    import os
    import csv
    from adaptive_governor import stream_rounds_deduped

    rounds = list(stream_rounds_deduped("."))
    multipliers = [float(r.get("crash_multiplier") or r.get("crash") or 1.0) for r in rounds]
    analyzer = RunStructureAnalyzer(multipliers)
    analyzer.print_comprehensive_run_report()
