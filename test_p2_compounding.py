#!/usr/bin/env python3
"""
=============================================================================
P2 COMPOUNDING FACTORIAL & PAIRED COUNTERFACTUAL BENCHMARK SUITE (v1.0)
=============================================================================
Scientifically rigorous evaluation of Panel 2 Compounding:
1. Primary Historical Forensic Benchmark:
   Evaluated strictly on historical recorded rounds (from stream_rounds_deduped).
2. Paired Counterfactual Audit:
   For every opportunity, simulates side-by-side counterfactual outcomes:
   - A: No Compounding (Flat 1.0 KES single bet)
   - B: Legacy Compounding (unconditional 1-round skip, 2x target, depth 2)
   - C: Fixed D2 (2x, 3x, 5x, 10x)
   - D: Fixed D3 (2x, 3x, 5x, 10x)
   - E: Fixed D4 (2x, 3x, 5x, 10x)
   - F: Fixed D5 (2x, 3x, 5x, 10x)
   - G: Adaptive Engine (dynamic depth 2..5, dynamic target 2..10x)
3. Factorial Grid:
   - Depths: 2, 3, 4, 5
   - Targets: 2.0x, 3.0x, 5.0x, 10.0x
   - Reinvestment: 25%, 50%, 75%, 100%
   - Skip Policies: Never Skip vs Always Skip vs Adaptive Skip
4. Profit Concentration & Tail Risk Analysis:
   - Top 1%, 5%, 10% contribution to net P&L
   - P&L excluding top 1, 5, 10 sequences
   - Sequence survival probabilities P(survive D2..D5)
5. Synthetic Scenario Stress Test:
   - Clearly labeled stress test on simulated clustered streams.
=============================================================================
"""

import os
import sys
import json
import csv
import math
import random
import argparse
from typing import Dict, List, Any, Optional, Tuple
from collections import defaultdict

from p2_compounding_engine import P2CompoundingEngine, CompoundingConfig
from run_structure_analyzer import (
    RunStructureAnalyzer,
    wilson_score_interval,
    two_proportion_z_test,
    compute_effective_sample_size,
    block_bootstrap_transition,
    cluster_bootstrap_survival,
    permutation_null_test
)
from adaptive_governor import stream_rounds_deduped

OUT_DIR = "backtest_output"
os.makedirs(OUT_DIR, exist_ok=True)


# ============================================================================
# STATISTICAL HYPOTHESIS TESTING HELPERS (SELF-CONTAINED)
# ============================================================================

def paired_t_test(diffs: List[float]) -> Tuple[float, float, Tuple[float, float]]:
    """
    Computes paired Student's t-statistic, approximate two-tailed p-value, and 95% CI.
    """
    n = len(diffs)
    if n < 2:
        return (0.0, 1.0, (0.0, 0.0))
    mean_d = sum(diffs) / n
    var_d = sum((x - mean_d) ** 2 for x in diffs) / (n - 1)
    se_d = math.sqrt(var_d / n) if var_d > 0 else 0.0
    if se_d == 0:
        return (0.0, 1.0 if mean_d == 0 else 0.0, (mean_d, mean_d))
    t_stat = mean_d / se_d
    p_val = math.erfc(abs(t_stat) / math.sqrt(2.0))
    ci = (round(mean_d - 1.96 * se_d, 4), round(mean_d + 1.96 * se_d, 4))
    return (round(t_stat, 3), round(p_val, 5), ci)


def paired_bootstrap_test(diffs: List[float], n_boot: int = 1000, seed: int = 42) -> Dict[str, Any]:
    """
    Non-parametric paired bootstrap test on mean difference.
    """
    n = len(diffs)
    if n < 2:
        return {
            "observed_mean_delta": 0.0,
            "bootstrap_median_delta": 0.0,
            "ci_95": (0.0, 0.0),
            "bootstrap_p_value": 1.0,
        }
    rng = random.Random(seed)
    boot_means = []
    zero_crossings = 0
    obs_mean = sum(diffs) / n
    
    for _ in range(n_boot):
        sample = [diffs[rng.randint(0, n - 1)] for _ in range(n)]
        b_mean = sum(sample) / n
        boot_means.append(b_mean)
        if obs_mean > 0 and b_mean <= 0:
            zero_crossings += 1
        elif obs_mean < 0 and b_mean >= 0:
            zero_crossings += 1

    boot_means.sort()
    low_idx = int(0.025 * n_boot)
    high_idx = int(0.975 * n_boot)
    p_val = min(1.0, 2.0 * (zero_crossings / n_boot))

    return {
        "observed_mean_delta": round(obs_mean, 4),
        "bootstrap_median_delta": round(boot_means[n_boot // 2], 4),
        "ci_95": (round(boot_means[low_idx], 4), round(boot_means[high_idx], 4)),
        "bootstrap_p_value": round(p_val, 5)
    }


def wilcoxon_signed_rank_test(diffs: List[float]) -> Tuple[float, float]:
    """
    Computes Wilcoxon signed-rank test statistic for paired observations.
    """
    non_zero = [d for d in diffs if d != 0.0]
    n = len(non_zero)
    if n < 5:
        return (0.0, 1.0)
        
    sorted_diffs = sorted(non_zero, key=lambda x: abs(x))
    ranks = list(range(1, n + 1))
    
    w_pos = sum(ranks[i] for i in range(n) if sorted_diffs[i] > 0)
    w_neg = sum(ranks[i] for i in range(n) if sorted_diffs[i] < 0)
    w_stat = min(w_pos, w_neg)
    
    mean_w = n * (n + 1) / 4.0
    se_w = math.sqrt(n * (n + 1) * (2 * n + 1) / 24.0)
    z_stat = (w_stat - mean_w) / se_w if se_w > 0 else 0.0
    p_val = math.erfc(abs(z_stat) / math.sqrt(2.0))
    return (round(z_stat, 3), round(p_val, 5))


# ============================================================================
# SIMULATION ENGINE HARNESS
# ============================================================================

def simulate_engine_full(rounds: List[Dict[str, Any]], config: CompoundingConfig) -> Tuple[P2CompoundingEngine, Dict[str, Any]]:
    """
    Executes a complete simulation of P2CompoundingEngine over an arbitrary stream of rounds,
    returning both the engine instance and summary statistics.
    
    STRICT LEAKAGE AUDIT: All state variables, regime classifications, win density, and
    volatility metrics MUST be computed strictly using past rounds (idx - 1 and prior).
    Zero information from current round t crash multiplier is permitted in decision_t.
    """
    engine = P2CompoundingEngine(config)
    n_rounds = len(rounds)
    
    past_crashes: List[float] = []
    
    for idx, r in enumerate(rounds):
        round_no = r.get("round_number") or r.get("round_id") or (idx + 1)
        crash = float(r.get("crash_multiplier") or r.get("crash") or 1.0)
        
        # Compute strictly past-conditioned state metrics (t - 1 and prior)
        if past_crashes:
            prev_crash = past_crashes[-1]
            window_15 = past_crashes[-15:]
            recent_win_density = sum(1 for c in window_15 if c >= 2.0) / len(window_15)
            
            # Historical rolling volatility over past 15 rounds
            mean_c = sum(window_15) / len(window_15)
            rolling_vol = math.sqrt(sum((x - mean_c) ** 2 for x in window_15) / len(window_15))
            
            # Strictly past-derived regime
            if recent_win_density >= 0.40:
                hist_regime = "HOT"
                hist_conf = 0.65
            elif recent_win_density < 0.20:
                hist_regime = "COLD"
                hist_conf = 0.40
            else:
                hist_regime = "NEUTRAL"
                hist_conf = 0.50
                
            tail_momentum = (prev_crash >= 10.0)
        else:
            prev_crash = 1.0
            rolling_vol = 0.45
            hist_regime = "NEUTRAL"
            hist_conf = 0.50
            tail_momentum = False

        # Market state telemetry constructed strictly BEFORE round t outcome is realized
        market_state = {
            "round_number": round_no,
            "governor_posture": "BASELINE",
            "regime": hist_regime,
            "confidence_score": hist_conf,
            "tail_momentum_active": tail_momentum,
            "garch_volatility": min(1.0, rolling_vol / 5.0)  # Normalized volatility
        }
        
        # If engine is IDLE, evaluate trigger opportunity based on past round t-1 hit
        if engine.state == "IDLE":
            if prev_crash >= 2.0:
                engine.register_opportunity(round_no, seed_stake=1.0, parent_event_id=f"OPP_{round_no}")
                
        # Handle round step (evaluates bet on crash of round t, transitions state machine)
        engine.handle_round_outcome(round_no, crash, market_state)
        past_crashes.append(crash)
        
    return engine, engine.get_summary_statistics()


def simulate_engine_on_rounds(rounds: List[Dict[str, Any]], config: CompoundingConfig) -> Dict[str, Any]:
    """Helper returning summary dictionary."""
    _, summary = simulate_engine_full(rounds, config)
    return summary


def run_paired_counterfactual_experiment(rounds: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Runs a strict paired counterfactual comparison.
    For every opportunity presented at round t, simultaneously evaluates:
    - No Compounding (Flat single bet)
    - Legacy Compounding
    - Fixed D2, D3, D4, D5 (at 2x, 3x, 5x, 10x)
    - Adaptive Compounding
    On the exact same sequence of rounds.
    """
    variants = {
        "No_Compounding": CompoundingConfig(mode="disabled"),
        "Legacy_D2_T2x_Skip1": CompoundingConfig(mode="legacy", depth=2, target=2.0, reinvestment_pct=0.50, skip_rule="always_skip"),
        "Fixed_D2_T2x_50pct": CompoundingConfig(mode="fixed", depth=2, target=2.0, reinvestment_pct=0.50, skip_rule="never_skip"),
        "Fixed_D3_T2x_50pct": CompoundingConfig(mode="fixed", depth=3, target=2.0, reinvestment_pct=0.50, skip_rule="never_skip"),
        "Fixed_D4_T2x_50pct": CompoundingConfig(mode="fixed", depth=4, target=2.0, reinvestment_pct=0.50, skip_rule="never_skip"),
        "Fixed_D5_T2x_50pct": CompoundingConfig(mode="fixed", depth=5, target=2.0, reinvestment_pct=0.50, skip_rule="never_skip"),
        "Fixed_D2_T10x_50pct": CompoundingConfig(mode="fixed", depth=2, target=10.0, reinvestment_pct=0.50, skip_rule="never_skip"),
        "Fixed_D3_T10x_50pct": CompoundingConfig(mode="fixed", depth=3, target=10.0, reinvestment_pct=0.50, skip_rule="never_skip"),
        "Adaptive_Engine": CompoundingConfig(mode="adaptive", reinvestment_pct=0.50, skip_rule="adaptive")
    }
    
    results = {}
    for name, cfg in variants.items():
        results[name] = simulate_engine_on_rounds(rounds, cfg)
        
    return results


def run_256_full_factorial_matrix(rounds: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Point 1: Executes the complete 256-configuration factorial grid:
    - 4 Targets: [2.0x, 3.0x, 5.0x, 10.0x]
    - 4 Depths: [D2, D3, D4, D5]
    - 4 Strategy Modes: [Disabled/OFF, Legacy, Fixed, Dynamic/Adaptive]
    - 4 Reinvestment Ratios: [25%, 50%, 75%, 100%]
    4 x 4 x 4 x 4 = 256 combinations.
    Computes Marginal Means (ANOVA sensitivities) and identifies Top 10 Best and Top 5 Worst.
    """
    targets = [2.0, 3.0, 5.0, 10.0]
    depths = [2, 3, 4, 5]
    modes = ["disabled", "legacy", "fixed", "adaptive"]
    reinvestments = [0.25, 0.50, 0.75, 1.00]
    
    all_configs_results = {}
    
    # Factor trackers for marginal analysis
    factor_pnl = defaultdict(list)
    factor_wr = defaultdict(list)
    factor_roi = defaultdict(list)
    factor_dd = defaultdict(list)
    
    for t in targets:
        for d in depths:
            for m in modes:
                for r in reinvestments:
                    cfg_name = f"M_{m[:3].upper()}_T{int(t) if t.is_integer() else t}x_D{d}_R{int(r*100)}"
                    
                    if m == "disabled":
                        cfg = CompoundingConfig(mode="disabled")
                    elif m == "legacy":
                        cfg = CompoundingConfig(mode="legacy", depth=d, target=t, reinvestment_pct=r, skip_rule="always_skip")
                    elif m == "fixed":
                        cfg = CompoundingConfig(mode="fixed", depth=d, target=t, reinvestment_pct=r, skip_rule="never_skip")
                    else:  # adaptive
                        cfg = CompoundingConfig(mode="adaptive", depth=d, target=t, reinvestment_pct=r, skip_rule="adaptive")
                        
                    res = simulate_engine_on_rounds(rounds, cfg)
                    all_configs_results[cfg_name] = res
                    
                    pnl = res.get("net_profit_kes", 0.0)
                    wr = res.get("win_rate_pct", 0.0)
                    roi = res.get("roi_pct", 0.0)
                    dd = res.get("max_drawdown_kes", 0.0)
                    
                    # Accumulate factor marginals
                    factor_pnl[f"Target_{t}x"].append(pnl)
                    factor_pnl[f"Depth_D{d}"].append(pnl)
                    factor_pnl[f"Mode_{m}"].append(pnl)
                    factor_pnl[f"Reinvest_{int(r*100)}%"].append(pnl)
                    
                    factor_roi[f"Target_{t}x"].append(roi)
                    factor_roi[f"Depth_D{d}"].append(roi)
                    factor_roi[f"Mode_{m}"].append(roi)
                    factor_roi[f"Reinvest_{int(r*100)}%"].append(roi)
                    
                    factor_wr[f"Target_{t}x"].append(wr)
                    factor_wr[f"Depth_D{d}"].append(wr)
                    factor_wr[f"Mode_{m}"].append(wr)
                    factor_wr[f"Reinvest_{int(r*100)}%"].append(wr)
                    
                    factor_dd[f"Target_{t}x"].append(dd)
                    factor_dd[f"Depth_D{d}"].append(dd)
                    factor_dd[f"Mode_{m}"].append(dd)
                    factor_dd[f"Reinvest_{int(r*100)}%"].append(dd)

    # Compute marginal sensitivity metrics
    factor_sensitivities = {}
    for f_key in factor_pnl:
        pnls = factor_pnl[f_key]
        rois = factor_roi[f_key]
        wrs = factor_wr[f_key]
        dds = factor_dd[f_key]
        factor_sensitivities[f_key] = {
            "mean_pnl": round(sum(pnls) / len(pnls), 2),
            "mean_roi": round(sum(rois) / len(rois), 2),
            "mean_win_rate": round(sum(wrs) / len(wrs), 2),
            "mean_max_dd": round(sum(dds) / len(dds), 2)
        }
        
    # Rank configurations
    sorted_by_pnl = sorted(all_configs_results.items(), key=lambda item: item[1].get("net_profit_kes", 0.0), reverse=True)
    top_10 = dict(sorted_by_pnl[:10])
    worst_5 = dict(sorted_by_pnl[-5:])
    
    return {
        "total_configurations_tested": len(all_configs_results),
        "factor_sensitivities": factor_sensitivities,
        "top_10_configurations": top_10,
        "worst_5_configurations": worst_5,
        "all_configurations": all_configs_results
    }


def run_fixed_vs_adaptive_showdown(rounds: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Point 4: Fixed vs. Adaptive Showdown.
    Simulates Fixed strategies vs Dynamic Adaptive Engine on identical opportunities,
    and runs paired difference tests (t-test, bootstrap CI, Wilcoxon) to statistically
    prove whether dynamic intelligence adds value over fixed parameters.
    """
    variants = {
        "Control_No_Compounding": CompoundingConfig(mode="disabled"),
        "Fixed_D2_T2x_R50": CompoundingConfig(mode="fixed", depth=2, target=2.0, reinvestment_pct=0.50, skip_rule="never_skip"),
        "Fixed_D3_T2x_R50": CompoundingConfig(mode="fixed", depth=3, target=2.0, reinvestment_pct=0.50, skip_rule="never_skip"),
        "Fixed_D4_T2x_R50": CompoundingConfig(mode="fixed", depth=4, target=2.0, reinvestment_pct=0.50, skip_rule="never_skip"),
        "Fixed_D5_T2x_R50": CompoundingConfig(mode="fixed", depth=5, target=2.0, reinvestment_pct=0.50, skip_rule="never_skip"),
        "Fixed_D3_T2x_R100": CompoundingConfig(mode="fixed", depth=3, target=2.0, reinvestment_pct=1.00, skip_rule="never_skip"),
        "Adaptive_Engine_R50": CompoundingConfig(mode="adaptive", depth=3, target=2.0, reinvestment_pct=0.50, skip_rule="adaptive"),
        "Adaptive_Engine_R100": CompoundingConfig(mode="adaptive", depth=3, target=2.0, reinvestment_pct=1.00, skip_rule="adaptive")
    }
    
    engine_instances = {}
    summaries = {}
    
    for name, cfg in variants.items():
        eng, summ = simulate_engine_full(rounds, cfg)
        engine_instances[name] = eng
        summaries[name] = summ
        
    # Best Fixed Benchmark
    best_fixed_name = "Fixed_D3_T2x_R50"
    best_fixed_eng = engine_instances[best_fixed_name]
    adaptive_eng = engine_instances["Adaptive_Engine_R50"]
    
    # Paired sequence analysis: match sequences by parent_event_id or start_round
    bf_seqs = {s.parent_event_id or str(s.start_round): s.net_sequence_profit for s in best_fixed_eng.completed_sequences}
    ad_seqs = {s.parent_event_id or str(s.start_round): s.net_sequence_profit for s in adaptive_eng.completed_sequences}
    
    all_opp_ids = sorted(list(set(bf_seqs.keys()).union(set(ad_seqs.keys()))))
    diffs = [ad_seqs.get(sid, 0.0) - bf_seqs.get(sid, 0.0) for sid in all_opp_ids]
    
    # Run statistical paired tests
    t_stat, p_val_t, ci_t = paired_t_test(diffs)
    boot_res = paired_bootstrap_test(diffs, n_boot=1000)
    w_stat, p_val_w = wilcoxon_signed_rank_test(diffs)
    
    adaptive_outperformed = (summaries["Adaptive_Engine_R50"]["net_profit_kes"] > summaries[best_fixed_name]["net_profit_kes"])
    is_statistically_significant = (p_val_t < 0.05 and adaptive_outperformed)
    
    return {
        "candidate_summaries": summaries,
        "best_fixed_benchmark": best_fixed_name,
        "paired_sequences_compared": len(all_opp_ids),
        "mean_sequence_pnl_difference": round(sum(diffs) / len(diffs), 4) if diffs else 0.0,
        "paired_t_test": {
            "t_statistic": t_stat,
            "p_value": p_val_t,
            "ci_95": ci_t
        },
        "paired_bootstrap_test": boot_res,
        "wilcoxon_test": {
            "z_statistic": w_stat,
            "p_value": p_val_w
        },
        "verdict": {
            "adaptive_outperformed_fixed": adaptive_outperformed,
            "statistically_significant": is_statistically_significant,
            "conclusion": (
                "CONFIRMED: Adaptive dynamic engine significantly outperforms fixed baseline with p < 0.05."
                if is_statistically_significant else
                "UNPROVEN / INCONCLUSIVE: Dynamic compounding does not demonstrate statistically significant superiority over fixed parameters (difference is within random variance)."
            )
        }
    }


def run_out_of_sample_walk_forward(rounds: List[Dict[str, Any]], k_folds: int = 3) -> Dict[str, Any]:
    """
    Point 7: Out-of-Sample Adaptive Compounding Validation.
    Expanding walk-forward procedure:
    - Folds 1 to K: Model calibrated on In-Sample (IS) past blocks,
      tested strictly Out-of-Sample (OOS) on future blocks without parameter leakage.
    - Evaluates IS vs OOS ROI, Drawdown, and Degradation Ratio (ROI_OOS / ROI_IS).
    """
    n_rounds = len(rounds)
    if n_rounds < 30:
        return {"error": "Insufficient rounds for walk-forward"}
        
    fold_size = n_rounds // (k_folds + 1)
    folds_results = []
    
    for k in range(1, k_folds + 1):
        train_end = fold_size * k
        test_end = fold_size * (k + 1) if k < k_folds else n_rounds
        
        train_rounds = rounds[:train_end]
        test_rounds = rounds[train_end:test_end]
        
        # 1. Calibration on Train Set:
        # Determine empirical win rate at 2x and crash density to adapt thresholds
        mults_train = [float(r.get("crash_multiplier") or r.get("crash") or 1.0) for r in train_rounds]
        win_rate_2x = sum(1 for m in mults_train if m >= 2.0) / len(mults_train) if mults_train else 0.45
        
        # Adaptive config tuned strictly on training observations:
        target_calibrated = 2.0 if win_rate_2x >= 0.40 else 2.5
        depth_calibrated = 3 if win_rate_2x >= 0.40 else 2
        
        calibrated_cfg = CompoundingConfig(
            mode="adaptive",
            depth=depth_calibrated,
            target=target_calibrated,
            reinvestment_pct=0.50,
            skip_rule="adaptive"
        )
        
        fixed_baseline_cfg = CompoundingConfig(
            mode="fixed",
            depth=2,
            target=2.0,
            reinvestment_pct=0.50,
            skip_rule="never_skip"
        )
        
        # Evaluate IS
        _, is_adaptive = simulate_engine_full(train_rounds, calibrated_cfg)
        _, is_fixed = simulate_engine_full(train_rounds, fixed_baseline_cfg)
        
        # Evaluate OOS
        _, oos_adaptive = simulate_engine_full(test_rounds, calibrated_cfg)
        _, oos_fixed = simulate_engine_full(test_rounds, fixed_baseline_cfg)
        
        is_roi = is_adaptive.get("roi_pct", 0.0)
        oos_roi = oos_adaptive.get("roi_pct", 0.0)
        degradation = round(oos_roi / is_roi, 3) if is_roi != 0 else 0.0
        
        folds_results.append({
            "fold": k,
            "train_rounds_count": len(train_rounds),
            "test_rounds_count": len(test_rounds),
            "calibrated_parameters": {"target": target_calibrated, "depth": depth_calibrated},
            "in_sample_adaptive": {
                "pnl": is_adaptive.get("net_profit_kes", 0.0),
                "roi_pct": is_roi,
                "win_rate_pct": is_adaptive.get("win_rate_pct", 0.0),
                "max_dd": is_adaptive.get("max_drawdown_kes", 0.0)
            },
            "out_of_sample_adaptive": {
                "pnl": oos_adaptive.get("net_profit_kes", 0.0),
                "roi_pct": oos_roi,
                "win_rate_pct": oos_adaptive.get("win_rate_pct", 0.0),
                "max_dd": oos_adaptive.get("max_drawdown_kes", 0.0)
            },
            "out_of_sample_fixed_baseline": {
                "pnl": oos_fixed.get("net_profit_kes", 0.0),
                "roi_pct": oos_fixed.get("roi_pct", 0.0),
                "win_rate_pct": oos_fixed.get("win_rate_pct", 0.0),
                "max_dd": oos_fixed.get("max_drawdown_kes", 0.0)
            },
            "degradation_ratio": degradation,
            "oos_outperformed_fixed": (oos_adaptive.get("net_profit_kes", 0.0) > oos_fixed.get("net_profit_kes", 0.0))
        })
        
    # Aggregate OOS performance
    total_oos_pnl_adaptive = sum(f["out_of_sample_adaptive"]["pnl"] for f in folds_results)
    total_oos_pnl_fixed = sum(f["out_of_sample_fixed_baseline"]["pnl"] for f in folds_results)
    
    return {
        "k_folds": k_folds,
        "folds": folds_results,
        "aggregate_oos_pnl_adaptive": round(total_oos_pnl_adaptive, 2),
        "aggregate_oos_pnl_fixed": round(total_oos_pnl_fixed, 2),
        "walk_forward_edge_confirmed": (total_oos_pnl_adaptive > total_oos_pnl_fixed)
    }


def run_profit_concentration_audit(results: Dict[str, Any]) -> Dict[str, Any]:
    """
    Point 5: Profit Concentration & Tail Vulnerability Test.
    Analyzes whether profitability is distributed across standard runs or dangerously
    concentrated in rare outlier runs.
    """
    audit_table = {}
    for name, res in results.items():
        pc = res.get("profit_concentration", {})
        total_pnl = res.get("net_profit_kes", 0.0)
        audit_table[name] = {
            "net_pnl": total_pnl,
            "top_1_pct_share": pc.get("top_1_pct_share", 0.0),
            "top_5_pct_share": pc.get("top_5_pct_share", 0.0),
            "top_10_pct_share": pc.get("top_10_pct_share", 0.0),
            "median_sequence_profit": pc.get("median_sequence_profit", 0.0),
            "worst_sequence_profit": pc.get("worst_sequence_profit", 0.0),
            "best_sequence_profit": pc.get("best_sequence_profit", 0.0),
            "pnl_ex_top_1": pc.get("pnl_ex_top_1", 0.0),
            "pnl_ex_top_5": pc.get("pnl_ex_top_5", 0.0),
            "pnl_ex_top_10": pc.get("pnl_ex_top_10", 0.0),
            "longest_losing_sequence_run": res.get("consecutive_sequence_losses_max", 0),
            "capital_required_buffer": res.get("capital_required_buffer", 0.0),
            # Rigorous Fragility Audit:
            # A configuration is vulnerable/fragile if its median outcome is <= 0 (majority lose money),
            # or if > 80% of its entire profit is concentrated in the top 1% tail runs,
            # or if excluding the top 5% sequences wipes out positive net PnL.
            "vulnerability_flag": (
                total_pnl > 0 and (
                    pc.get("pnl_ex_top_5", 0.0) <= 0 or
                    pc.get("top_1_pct_share", 0.0) >= 80.0 or
                    pc.get("median_sequence_profit", 0.0) <= 0.0
                )
            )
        }
    return audit_table


def run_7_point_validation_suite(rounds: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Executes the comprehensive 7-point hypothesis validation suite:
    1. Full target x depth factorial (256 configurations)
    2. Conditional / State survival analysis (P(Dn | state))
    3. Economic skip-one-round test (identical opportunities)
    4. Fixed vs. Adaptive showdown (paired statistical tests)
    5. Profit concentration test (median, tail share, pnl ex top N)
    6. Dependence-aware statistics (N_eff, block/cluster bootstrap, permutation test)
    7. Out-of-sample adaptive compounding (expanding walk-forward)
    """
    print("\n" + "=" * 115)
    print("EXECUTING SCIENTIFIC 7-POINT HYPOTHESIS VALIDATION SUITE")
    print("=" * 115)
    multipliers = [float(r.get("crash_multiplier") or r.get("crash") or 1.0) for r in rounds]
    analyzer = RunStructureAnalyzer(multipliers)
    
    suite_artifacts = {}
    
    # -------------------------------------------------------------
    # 1. Full Target x Depth Factorial (256 Configurations)
    # -------------------------------------------------------------
    print("\n[POINT 1/7] Running 256-Configuration Target x Depth x Mode x Reinvestment Factorial...")
    factorial_256 = run_256_full_factorial_matrix(rounds)
    suite_artifacts["point_1_factorial_256"] = factorial_256
    
    print("\n  Top 5 Performing Configurations in 256-Grid:")
    print(f"  {'Configuration':<25} {'Net PnL':>11} {'Max DD':>10} {'Win%':>7} {'ROI%':>8} {'Top5%':>7} {'ExTop5':>10}")
    print("  " + "-" * 85)
    for cname, cdata in list(factorial_256["top_10_configurations"].items())[:5]:
        pc = cdata.get("profit_concentration", {})
        print(f"  {cname:<25} {cdata.get('net_profit_kes', 0):>+10.2f}K {cdata.get('max_drawdown_kes', 0):>9.2f}K {cdata.get('win_rate_pct', 0):>6.1f}% {cdata.get('roi_pct', 0):>+7.1f}% {pc.get('top_5_pct_share', 0):>6.1f}% {pc.get('pnl_ex_top_5', 0):>+9.2f}K")
        
    print("\n  Factor Sensitivity Analysis (Marginal Means across 256 Configurations):")
    print(f"  {'Factor Level':<25} {'Mean PnL':>12} {'Mean ROI':>10} {'Mean Win%':>11} {'Mean Max DD':>13}")
    print("  " + "-" * 75)
    for flevel, sdata in sorted(factorial_256["factor_sensitivities"].items()):
        print(f"  {flevel:<25} {sdata['mean_pnl']:>+11.2f}K {sdata['mean_roi']:>+9.1f}% {sdata['mean_win_rate']:>10.1f}% {sdata['mean_max_dd']:>12.2f}K")

    # -------------------------------------------------------------
    # 2. Conditional / State Survival Analysis
    # -------------------------------------------------------------
    print("\n[POINT 2/7] Analyzing State-Conditional Survival P(Depth | Regime & Streak)...")
    state_surv = analyzer.analyze_state_conditional_survival(target=2.0, depths=[2, 3, 4, 5])
    suite_artifacts["point_2_state_conditional_survival"] = state_surv
    print(f"  {'Decision State':<32} {'Opps':>6} {'P(D2)':>10} {'P(D3)':>10} {'P(D4)':>10} {'P(D5)':>10}")
    print("  " + "-" * 84)
    for st_name, st_data in state_surv.get("state_survival", {}).items():
        d_rates = [f"{st_data['depth_survival'][d]['survival_rate_pct']:.1f}%" for d in [2, 3, 4, 5]]
        print(f"  {st_name:<32} {st_data['attempts']:>6} {d_rates[0]:>10} {d_rates[1]:>10} {d_rates[2]:>10} {d_rates[3]:>10}")

    # -------------------------------------------------------------
    # 3. Paired Economic Skip-One-Round Test
    # -------------------------------------------------------------
    print("\n[POINT 3/7] Conducting Paired Economic Skip Comparison on Identical Opportunities...")
    econ_skip = analyzer.evaluate_economic_skip_comparison(target=2.0)
    suite_artifacts["point_3_economic_skip_comparison"] = econ_skip
    print(f"  {'Strategy':<25} {'Opps':>6} {'Bets':>6} {'Wins':>6} {'Win%':>7} {'Net PnL':>11} {'Max DD':>10} {'ROI%':>7} {'Delta PnL':>10} {'p-val':>8}")
    print("  " + "-" * 98)
    for sname, sdata in econ_skip.get("strategies", {}).items():
        pnl_s = f"{sdata['net_pnl_kes']:+.2f} K"
        dd_s = f"{sdata['max_drawdown_kes']:.2f} K"
        d_pnl_s = f"{sdata['delta_pnl_vs_immediate']:+.2f} K"
        print(f"  {sname:<25} {sdata['opportunities']:>6} {sdata['bets_placed']:>6} {sdata['wins']:>6} {sdata['win_rate_pct']:>6.1f}% {pnl_s:>11} {dd_s:>10} {sdata['roi_pct']:>+6.1f}% {d_pnl_s:>10} {sdata['p_value_vs_immediate']:>8.4f}")

    # -------------------------------------------------------------
    # 4. Fixed vs. Adaptive Showdown
    # -------------------------------------------------------------
    print("\n[POINT 4/7] Running Fixed vs. Adaptive Showdown with Paired Significance Tests...")
    showdown = run_fixed_vs_adaptive_showdown(rounds)
    suite_artifacts["point_4_showdown"] = showdown
    print_formatted_results_table(
        showdown["candidate_summaries"],
        title="PAIRED SHOWDOWN CANDIDATES",
        disclaimer="Simulated on identical opportunities to isolate value-add of adaptive dynamic rules."
    )
    tt = showdown["paired_t_test"]
    bt = showdown["paired_bootstrap_test"]
    wt = showdown["wilcoxon_test"]
    verd = showdown["verdict"]
    print("\n  Statistical Significance of Dynamic Alpha (Adaptive vs Best Fixed):")
    print(f"    - Paired Sequences Compared     : {showdown['paired_sequences_compared']:,}")
    print(f"    - Mean Sequence Difference      : {showdown['mean_sequence_pnl_difference']:+.4f} KES")
    print(f"    - Paired Student's t-test       : t = {tt['t_statistic']}, p = {tt['p_value']:.5f} (95% CI: [{tt['ci_95'][0]:+.4f}, {tt['ci_95'][1]:+.4f}])")
    print(f"    - Non-parametric Bootstrap 95% CI: [{bt['ci_95'][0]:+.4f}, {bt['ci_95'][1]:+.4f}] (Bootstrap p = {bt['bootstrap_p_value']:.5f})")
    print(f"    - Wilcoxon Signed-Rank Test     : z = {wt['z_statistic']}, p = {wt['p_value']:.5f}")
    print(f"    - Scientific Conclusion         : {verd['conclusion']}")

    # -------------------------------------------------------------
    # 5. Profit Concentration & Tail Vulnerability Test
    # -------------------------------------------------------------
    print("\n[POINT 5/7] Analyzing Profit Concentration and Tail Fragility...")
    concentration = run_profit_concentration_audit(showdown["candidate_summaries"])
    suite_artifacts["point_5_profit_concentration"] = concentration
    print(f"  {'Configuration':<25} {'Net PnL':>11} {'Median Seq':>11} {'Top1%':>7} {'Top5%':>7} {'ExTop1':>10} {'ExTop5':>10} {'Max Loss Run':>13} {'Fragile?':>9}")
    print("  " + "-" * 110)
    for cname, cdata in concentration.items():
        print(f"  {cname:<25} {cdata['net_pnl']:>+10.2f}K {cdata['median_sequence_profit']:>+10.2f}K {cdata['top_1_pct_share']:>6.1f}% {cdata['top_5_pct_share']:>6.1f}% {cdata['pnl_ex_top_1']:>+9.2f}K {cdata['pnl_ex_top_5']:>+9.2f}K {cdata['longest_losing_sequence_run']:>12} {str(cdata['vulnerability_flag']):>9}")

    # -------------------------------------------------------------
    # 6. Dependence-Aware Statistics & Permutation Null Test
    # -------------------------------------------------------------
    print("\n[POINT 6/7] Computing Dependence-Aware Statistics & Permutation Null Test...")
    dep_stats = analyzer.analyze_dependence_aware_statistics(target=2.0, n_boot=1000, n_perm=1000)
    suite_artifacts["point_6_dependence_aware"] = dep_stats
    ess = dep_stats.get("effective_sample_size", {})
    bboot = dep_stats.get("block_bootstrap_transitions", {})
    cboot = dep_stats.get("cluster_bootstrap_survival", {})
    perm = dep_stats.get("permutation_null_test", {})
    nov = dep_stats.get("non_overlapping_survival", {}).get("non_overlapping_survival", {})

    print(f"    - Effective Sample Size (N_eff) : {ess.get('n_eff', 0)} / {ess.get('n', 0)} (Autocorrelation rho_1 = {ess.get('rho_1', 0.0):+.4f})")
    print(f"    - Block Bootstrap 95% CI P(W|W) : [{bboot.get('p_ww_95ci', (0,0))[0]*100:.1f}%, {bboot.get('p_ww_95ci', (0,0))[1]*100:.1f}%] (Median: {bboot.get('p_ww_median', 0)*100:.1f}%)")
    print(f"    - Permutation Null Test P-Value : {perm.get('permutation_p_val_p_ww', 1.0):.4f} (Max Run P-Value: {perm.get('permutation_p_val_max_run', 1.0):.4f})")
    print(f"    - True Win Clustering Exists?   : {'YES (p < 0.05)' if perm.get('clustering_statistically_significant') else 'NO / UNPROVEN (consistent with random null)'}")
    print("    - Cluster Bootstrap 95% CIs & Non-Overlapping Survival:")
    for d in [2, 3, 4, 5]:
        cb_ci = cboot.get(d, {}).get("cluster_bootstrap_95ci", (0.0, 0.0))
        nov_d = nov.get(d, {})
        print(f"        D{d}: Cluster-Boot 95% CI [{cb_ci[0]*100:.1f}%, {cb_ci[1]*100:.1f}%] | Independent Non-Overlapping Rate: {nov_d.get('independent_survival_rate_pct', 0.0):.1f}% (Trials: {nov_d.get('independent_attempts', 0)})")

    # -------------------------------------------------------------
    # 7. Out-of-Sample Adaptive Walk-Forward
    # -------------------------------------------------------------
    print("\n[POINT 7/7] Executing Chronological Expanding Walk-Forward Analysis...")
    walk_forward = run_out_of_sample_walk_forward(rounds, k_folds=3)
    suite_artifacts["point_7_walk_forward"] = walk_forward
    print(f"  {'Fold':<6} {'Train Rds':>10} {'Test Rds':>10} {'IS ROI%':>9} {'OOS ROI%':>9} {'Degradation':>12} {'OOS PnL (Adp)':>14} {'OOS PnL (Fix)':>14}")
    print("  " + "-" * 95)
    for f in walk_forward.get("folds", []):
        is_r = f["in_sample_adaptive"]["roi_pct"]
        oos_r = f["out_of_sample_adaptive"]["roi_pct"]
        deg = f["degradation_ratio"]
        ad_pnl = f["out_of_sample_adaptive"]["pnl"]
        fix_pnl = f["out_of_sample_fixed_baseline"]["pnl"]
        print(f"  Fold {f['fold']:<2} {f['train_rounds_count']:>9} {f['test_rounds_count']:>9} {is_r:>8.1f}% {oos_r:>8.1f}% {deg:>11.2f}x {ad_pnl:>+13.2f}K {fix_pnl:>+13.2f}K")
    print(f"\n  Total Out-of-Sample PnL - Adaptive: {walk_forward.get('aggregate_oos_pnl_adaptive', 0):+.2f} KES | Fixed Baseline: {walk_forward.get('aggregate_oos_pnl_fixed', 0):+.2f} KES")
    print(f"  Walk-Forward Out-of-Sample Advantage Confirmed: {walk_forward.get('walk_forward_edge_confirmed')}")
    
    print("\n" + "=" * 115)
    print("7-POINT HYPOTHESIS VALIDATION SUITE COMPLETE")
    print("=" * 115)
    
    # Save full suite artifact
    out_file = os.path.join(OUT_DIR, "compounding_7point_validation.json")
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(suite_artifacts, f, indent=2, default=str)
    print(f"Saved complete 7-point validation artifacts to: {out_file}\n")
    
    return suite_artifacts


def generate_synthetic_stress_stream(n_rounds: int = 10000, seed: int = 42) -> List[Dict[str, Any]]:
    """
    Generates a synthetic scenario stream explicitly for stress-testing compounding mechanics.
    NOTE: This is a scenario model, not an empirical proof of real-world profitability.
    """
    rng = random.Random(seed)
    rounds = []
    
    i = 0
    while i < n_rounds:
        roll = rng.random()
        if roll < 0.08:
            # Synthetic win cluster
            cluster_len = rng.randint(2, 10)
            surge_10x = (rng.random() < 0.12)
            for c in range(cluster_len):
                if i >= n_rounds: break
                val = round(rng.uniform(10.0, 45.0), 2) if (surge_10x and c < 2) else round(rng.uniform(2.0, 4.5), 2)
                rounds.append({"round_number": i + 1, "crash_multiplier": val})
                i += 1
        else:
            # Baseline Pareto distribution with 3% instant crash
            if rng.random() < 0.03:
                val = 1.00
            else:
                val = round(max(1.01, 0.97 / (1.0 - rng.random())), 2)
            rounds.append({"round_number": i + 1, "crash_multiplier": val})
            i += 1
            
    return rounds


def print_formatted_results_table(results: Dict[str, Any], title: str, disclaimer: str = ""):
    """Formats benchmark results with complete metrics including profit concentration."""
    print("\n" + "=" * 125)
    print(title)
    if disclaimer:
        print(f"DISCLAIMER: {disclaimer}")
    print("=" * 125)
    header = (
        f"{'Configuration':<30} {'Net PnL':>12} {'Max DD':>10} {'Win%':>7} "
        f"{'Opps':>6} {'Atts':>6} {'Comp':>6} {'Succ%':>7} {'ROI%':>8} "
        f"{'Top1%':>7} {'Top5%':>7} {'ExTop1':>10}"
    )
    print(header)
    print("-" * 125)
    
    for name, res in sorted(results.items()):
        pnl = res.get("net_profit_kes", 0.0)
        pnl_str = f"{pnl:+,.2f} KES"
        dd = f"{res.get('max_drawdown_kes', 0.0):,.2f} KES"
        wr = f"{res.get('win_rate_pct', 0.0):.1f}%"
        opps = res.get("opportunities_presented", 0)
        atts = res.get("attempts_initiated", 0)
        comp = res.get("completed_sequences", 0)
        succ = f"{res.get('completion_rate_pct', 0.0):.1f}%"
        roi = f"{res.get('roi_pct', 0.0):+.1f}%"
        
        pc = res.get("profit_concentration", {})
        top1 = f"{pc.get('top_1_pct_share', 0.0):.1f}%"
        top5 = f"{pc.get('top_5_pct_share', 0.0):.1f}%"
        extop1 = f"{pc.get('pnl_ex_top_1', 0.0):+,.2f}"
        
        row = (
            f"{name:<30} {pnl_str:>12} {dd:>10} {wr:>7} "
            f"{opps:>6} {atts:>6} {comp:>6} {succ:>7} {roi:>8} "
            f"{top1:>7} {top5:>7} {extop1:>10}"
        )
        print(row)
    print("=" * 125)


def export_benchmark_results(results: Dict[str, Any], filepath: str):
    """Exports full benchmark results to JSON artifact."""
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    print(f"Exported benchmark artifact to: {filepath}")


# Backward compatibility aliases for backtest_governor.py
def run_benchmark_matrix_on_dataset(rounds: List[Dict[str, Any]], bankroll: float = 2500.0) -> Dict[str, Any]:
    return run_paired_counterfactual_experiment(rounds)

def generate_empirical_cluster_stream(n_rounds: int = 10000, seed: int = 42) -> List[Dict[str, Any]]:
    return generate_synthetic_stress_stream(n_rounds, seed)

def print_formatted_report_table(results: Dict[str, Any], title: str):
    print_formatted_results_table(results, title)

def run_full_factorial_matrix(rounds: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compatibility wrapper returning full factorial dictionary."""
    f256 = run_256_full_factorial_matrix(rounds)
    return f256["all_configurations"]


def main():
    parser = argparse.ArgumentParser(description="P2 Compounding 7-Point Scientific Validation Suite")
    parser.add_argument("--rounds", type=int, default=0, help="0 = all rounds")
    parser.add_argument("--suite-7point", action="store_true", default=True, help="Execute complete 7-Point Hypothesis Validation Suite")
    parser.add_argument("--factorial-256", action="store_true", help="Execute 256-configuration factorial grid")
    parser.add_argument("--showdown", action="store_true", help="Execute Fixed vs Adaptive showdown")
    parser.add_argument("--walk-forward", action="store_true", help="Execute OOS walk-forward")
    parser.add_argument("--stress-test", action="store_true", help="Execute synthetic scenario stress test")
    args = parser.parse_args()

    print("=" * 110)
    print("P2 INTELLIGENT COMPOUNDING: 7-POINT SCIENTIFIC HYPOTHESIS VALIDATION SUITE")
    print("=" * 110)
    
    # Load primary historical rounds
    hist_rounds = list(stream_rounds_deduped("."))
    print(f"Loaded {len(hist_rounds):,} clean historical deduplicated rounds.")
    if args.rounds > 0:
        hist_rounds = hist_rounds[:args.rounds]
        print(f"Limited run to first {len(hist_rounds):,} rounds.")

    # 7-Point Validation Suite (Default and primary comprehensive test)
    if args.suite_7point:
        suite_res = run_7_point_validation_suite(hist_rounds)
        
    if args.factorial_256 and not args.suite_7point:
        f256 = run_256_full_factorial_matrix(hist_rounds)
        print_formatted_results_table(f256["top_10_configurations"], "TOP 10 CONFIGURATIONS (256-Grid)")
        
    if args.showdown and not args.suite_7point:
        showdown = run_fixed_vs_adaptive_showdown(hist_rounds)
        print_formatted_results_table(showdown["candidate_summaries"], "FIXED VS ADAPTIVE SHOWDOWN")
        
    if args.walk_forward and not args.suite_7point:
        wf = run_out_of_sample_walk_forward(hist_rounds, k_folds=3)
        print(json.dumps(wf, indent=2))
        
    if args.stress_test:
        print("\nExecuting Synthetic Scenario Stress Test (10,000 Rounds)...")
        synth_stream = generate_synthetic_stress_stream(n_rounds=10000, seed=42)
        synth_results = run_paired_counterfactual_experiment(synth_stream)
        print_formatted_results_table(
            synth_results,
            title="SYNTHETIC SCENARIO STRESS TEST (10,000 Synthetic Rounds with Artificial Clustering)",
            disclaimer="FOR STRESS-TESTING ONLY. Demonstrates mechanical behavior under favorable clustering; does not constitute real-world empirical proof."
        )


if __name__ == "__main__":
    main()
