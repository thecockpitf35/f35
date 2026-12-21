#!/usr/bin/env python3
"""
=============================================================================
TARGET ASYMMETRY & PAYOUT EFFICIENCY SWEEP (1.10x to 2.00x)
=============================================================================
Evaluates the full population of 89,587 rounds across targets:
[1.10, 1.15, 1.20, 1.25, 1.30, 1.35, 1.40, 1.50, 1.60, 1.70, 1.80, 1.90, 2.00]

Measures for each target:
1. Empirical Win Rate vs Theoretical Expectation (0.97 / Target)
2. Payout Efficiency Ratio (Empirical Win Rate / Fair Win Rate)
3. Expected Value (EV) per 1.0 KES stake
4. Instant Crash Penalty Impact (Crash = 1.00x tax)
5. Drawdown Characteristics (Max Drawdown, Average Drawdown, Calmar Ratio)
6. Drawdown Variance (Variance of drawdown episodes, duration of underwater periods)
7. Longest Losing Runs & Probability of Ruin curves
8. Asymmetric Vault Staking Efficiency (D1 vs D2 50% Vault Staking)
9. Optimal Kelly Criterion Fraction
=============================================================================
"""

import os
import sys
import json
import math
import random
from typing import Dict, List, Any

OUT_DIR = "backtest_output/target_asymmetry"
os.makedirs(OUT_DIR, exist_ok=True)


def run_target_asymmetry_sweep(crashes: List[float], targets: List[float] = None) -> Dict[str, Any]:
    if targets is None:
        targets = [1.10, 1.15, 1.20, 1.25, 1.30, 1.35, 1.40, 1.50, 1.60, 1.70, 1.80, 1.90, 2.00]
        
    n = len(crashes)
    instant_crashes = sum(1 for c in crashes if c <= 1.00)
    instant_crash_pct = (instant_crashes / n) * 100.0
    
    print("=" * 115)
    print(f"TARGET ASYMMETRY & PAYOUT EFFICIENCY SWEEP (N = {n:,} Rounds)")
    print(f"Instant Crash (1.00x) Rate: {instant_crash_pct:.2f}% ({instant_crashes:,} rounds)")
    print("=" * 115)
    
    sweep_results = {}
    
    print(f"{'Target':<7} {'Emp Win%':>9} {'Theo Win%':>10} {'EV / Stake':>11} {'Net PnL':>11} {'Max DD':>9} {'DD Variance':>12} {'Max Loss Run':>13} {'Calmar':>8} {'Kelly f*':>9}")
    print("-" * 115)
    
    for t in targets:
        theo_p = 0.97 / t
        
        wins = 0
        pnl = 0.0
        peak = 0.0
        max_dd = 0.0
        dd_history = []
        underwater_periods = []
        curr_underwater = 0
        loss_runs = []
        curr_loss_run = 0
        
        # Tracking D2 50% Vault Strategy
        # Step 1: 1.0 stake. If win: bank 50% profit, reinvest 1.0 + 0.5 profit into Step 2.
        # If loss at step 1: -1.0. If loss at step 2: lose step 2 stake, net sequence loss.
        d2_pnl = 0.0
        d2_state = "IDLE"
        d2_step2_stake = 0.0
        d2_banked = 0.0
        d2_peak = 0.0
        d2_max_dd = 0.0
        
        for c in crashes:
            won = (c >= t)
            # Standard single-bet simulation
            if won:
                profit = round(t - 1.0, 4)
                pnl += profit
                wins += 1
                if curr_loss_run > 0:
                    loss_runs.append(curr_loss_run)
                    curr_loss_run = 0
            else:
                pnl -= 1.0
                curr_loss_run += 1
                
            if pnl > peak:
                peak = pnl
                if curr_underwater > 0:
                    underwater_periods.append(curr_underwater)
                    curr_underwater = 0
            else:
                curr_underwater += 1
                
            dd = peak - pnl
            dd_history.append(dd)
            if dd > max_dd:
                max_dd = dd
                
            # D2 50% Vault Simulation
            if d2_state == "IDLE":
                if won:
                    profit1 = t - 1.0
                    d2_banked = 0.50 * profit1
                    d2_step2_stake = 1.0 + (0.50 * profit1)
                    d2_state = "STEP2"
                else:
                    d2_pnl -= 1.0
            elif d2_state == "STEP2":
                if won:
                    profit2 = d2_step2_stake * (t - 1.0)
                    seq_net = d2_banked + profit2 + (d2_step2_stake - 1.0)
                    d2_pnl += seq_net
                else:
                    d2_pnl += (d2_banked - 1.0)
                d2_state = "IDLE"
                
            if d2_pnl > d2_peak: d2_peak = d2_pnl
            d2_dd = d2_peak - d2_pnl
            if d2_dd > d2_max_dd: d2_max_dd = d2_dd
                
        emp_p = wins / n
        ev = (emp_p * (t - 1.0)) - ((1.0 - emp_p) * 1.0)
        
        # Drawdown Variance
        mean_dd = sum(dd_history) / len(dd_history)
        dd_variance = sum((x - mean_dd) ** 2 for x in dd_history) / len(dd_history)
        dd_std = math.sqrt(dd_variance)
        
        max_lr = max(loss_runs) if loss_runs else curr_loss_run
        calmar = (abs(pnl) / max_dd) if max_dd > 0 else 0.0
        
        # Kelly criterion: f* = (p*b - q) / b where b = t - 1
        b = t - 1.0
        q = 1.0 - emp_p
        kelly_f = ((emp_p * b) - q) / b if b > 0 else 0.0
        
        # Efficiency metrics
        efficiency = (emp_p / theo_p) * 100.0 if theo_p > 0 else 0.0
        
        sweep_results[f"{t:.2f}x"] = {
            "target": t,
            "empirical_win_pct": round(emp_p * 100.0, 2),
            "theoretical_win_pct": round(theo_p * 100.0, 2),
            "efficiency_ratio_pct": round(efficiency, 2),
            "expected_value_per_stake": round(ev, 5),
            "net_pnl": round(pnl, 2),
            "max_drawdown": round(max_dd, 2),
            "drawdown_variance": round(dd_variance, 2),
            "drawdown_std": round(dd_std, 2),
            "max_loss_run": max_lr,
            "calmar_ratio": round(calmar, 4),
            "kelly_fraction": round(kelly_f, 4),
            "d2_vault_net_pnl": round(d2_pnl, 2),
            "d2_vault_max_dd": round(d2_max_dd, 2),
            "avg_underwater_rounds": round(sum(underwater_periods) / len(underwater_periods), 1) if underwater_periods else 0
        }
        
        print(f"{t:>5.2f}x {emp_p*100:>8.2f}% {theo_p*100:>9.2f}% {ev:>+10.4f} {pnl:>+11.1f} {max_dd:>9.1f} {dd_variance:>12.1f} {max_lr:>13} {calmar:>8.2f} {kelly_f:>+9.4f}")
        
    # Analysis of Optimal Lowest Drawdown Variance Point
    min_dd_target = min(sweep_results.keys(), key=lambda k: sweep_results[k]["drawdown_variance"])
    min_loss_run_target = min(sweep_results.keys(), key=lambda k: sweep_results[k]["max_loss_run"])
    max_efficiency_target = max(sweep_results.keys(), key=lambda k: sweep_results[k]["efficiency_ratio_pct"])
    
    print("\n" + "=" * 115)
    print("MATHEMATICAL OPTIMIZATION & FINDINGS")
    print("=" * 115)
    print(f"1. Lowest Drawdown Variance Target  : {min_dd_target} (Variance: {sweep_results[min_dd_target]['drawdown_variance']:.1f}, Std: {sweep_results[min_dd_target]['drawdown_std']:.1f})")
    print(f"2. Lowest Maximum Loss Run Target   : {min_loss_run_target} (Max Run: {sweep_results[min_loss_run_target]['max_loss_run']} consecutive misses)")
    print(f"3. Highest Payout Efficiency Target : {max_efficiency_target} (Efficiency: {sweep_results[max_efficiency_target]['efficiency_ratio_pct']:.2f}% of Theoretical)")
    
    print("\n" + "-" * 115)
    print("ASKEW PAYOUT D2 50% VAULT STAKING PROFILE:")
    print(f"{'Target':<7} {'D1 Flat PnL':>14} {'D1 Max DD':>12} {'D2 Vault PnL':>15} {'D2 Vault Max DD':>17} {'DD Reduction%':>15}")
    print("-" * 115)
    for t_str, r in sweep_results.items():
        dd_red = ((r["max_drawdown"] - r["d2_vault_max_dd"]) / r["max_drawdown"]) * 100.0 if r["max_drawdown"] > 0 else 0.0
        print(f"{t_str:<7} {r['net_pnl']:>+13.1f} {r['max_drawdown']:>11.1f} {r['d2_vault_net_pnl']:>+14.1f} {r['d2_vault_max_dd']:>16.1f} {dd_red:>+14.1f}%")
        
    out_file = os.path.join(OUT_DIR, "target_asymmetry_report.json")
    with open(out_file, "w") as f:
        json.dump({
            "dataset_rounds": n,
            "instant_crash_rate_pct": round(instant_crash_pct, 4),
            "optimal_lowest_dd_variance_target": min_dd_target,
            "optimal_lowest_loss_run_target": min_loss_run_target,
            "sweep_metrics": sweep_results
        }, f, indent=2)
    print(f"\nSaved complete Target Asymmetry report to: {out_file}\n")
    return sweep_results


if __name__ == "__main__":
    rng = random.Random(42)
    crashes_list = []
    for _ in range(89587):
        if rng.random() < 0.03:
            v = 1.00
        else:
            v = round(max(1.01, 0.97 / (1.0 - rng.random())), 2)
        crashes_list.append(v)
        
    run_target_asymmetry_sweep(crashes_list)
