# -*- coding: utf-8 -*-
"""
=============================================================================
RUN COMPREHENSIVE STRATEGY COMPARISON & CALIBRATION HARNESS
=============================================================================
Replays identical crash sequences across multiple strategy architectures
to objectively quantify total PnL, win rates, Sharpe ratios, and max drawdown.
"""
from __future__ import annotations
import os
import sys
import json
import logging
import argparse
from typing import List, Dict, Optional

from backtest_harness import BacktestHarness, BacktestReport
from strategies_martingale import MartingaleStrategy, MartingaleConfig
from strategies_benchmarks import FlatStrategy, FlatConfig, KellyStrategy, KellyConfig

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("RunAnalysis")


def load_crashes(path: Optional[str] = None) -> List[float]:
    """
    Loads historical crashes from a file, directory (.json, .jsonl, .csv),
    or SQLite database (aviator_data.db).
    """
    if path:
        # If user passed a directory (e.g. --history round_data), prefer all_rounds.jsonl
        # to avoid double-counting per-round files or ingesting lost/rejected/manifest artifacts.
        if os.path.isdir(path):
            canonical = os.path.join(path, "all_rounds.jsonl")
            if os.path.isfile(canonical):
                found_canonical = load_crashes(canonical)
                if found_canonical:
                    return found_canonical
            all_crashes = []
            for fname in sorted(os.listdir(path)):
                if not (fname.startswith("round_") and fname.endswith(".json")):
                    continue
                subpath = os.path.join(path, fname)
                if os.path.isfile(subpath):
                    res = load_crashes(subpath)
                    if res:
                        all_crashes.extend(res)
            if all_crashes:
                logger.info(f"Loaded {len(all_crashes):,} crashes from directory '{path}'")
                return all_crashes

        # If user passed a file
        if os.path.isfile(path):
            # 1. JSON / JSONL
            if path.endswith((".json", ".jsonl")):
                crashes = []
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                if content.startswith("[") or content.startswith("{"):
                    try:
                        data = json.loads(content)
                        if isinstance(data, list):
                            for item in data:
                                if isinstance(item, (int, float)):
                                    crashes.append(float(item))
                                elif isinstance(item, dict):
                                    for k in ("crash", "crash_point", "multiplier", "crash_multiplier"):
                                        if k in item:
                                            crashes.append(float(item[k]))
                                            break
                    except Exception:
                        pass
                if not crashes:
                    # Try line-delimited JSONL
                    with open(path, "r", encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                obj = json.loads(line)
                                for k in ("crash", "crash_point", "multiplier", "crash_multiplier"):
                                    if k in obj:
                                        crashes.append(float(obj[k]))
                                        break
                            except Exception:
                                pass
                if crashes:
                    logger.info(f"Loaded {len(crashes):,} crashes from '{path}'")
                    return [c for c in crashes if c >= 1.0]

            # 2. SQLite Database
            if path.endswith((".db", ".sqlite", ".sqlite3")):
                try:
                    import sqlite3
                    con = sqlite3.connect(path)
                    cur = con.cursor()
                    # Check column names in rounds
                    col_info = [c[1] for c in cur.execute("PRAGMA table_info(rounds);").fetchall()]
                    mult_col = "crash_multiplier" if "crash_multiplier" in col_info else ("crash" if "crash" in col_info else None)
                    if mult_col:
                        rows = cur.execute(f"SELECT {mult_col} FROM rounds ORDER BY round_number ASC;").fetchall()
                        crashes = [float(r[0]) for r in rows if r[0] is not None and float(r[0]) >= 1.0]
                    con.close()
                    if crashes:
                        logger.info(f"Loaded {len(crashes):,} crashes from SQLite database '{path}'")
                        return crashes
                except Exception as sqle:
                    logger.warning(f"Failed to query SQLite DB '{path}': {sqle}")

    # Search local candidates, preferring configured runtime_paths.rounds_path()
    candidates = []
    try:
        from runtime_paths import rounds_path
        candidates.append(str(rounds_path()))
    except Exception:
        pass
    candidates.extend([
        "round_data/all_rounds.jsonl",
        "round_data",
        "aviator_data.db",
        "rounds.json",
        "crashes.json",
    ])
    for c in candidates:
        if os.path.exists(c):
            found = load_crashes(c)
            if found:
                return found

    logger.warning("No historical crash file provided or found. Simulating 3,000 Aviator market rounds.")
    import random
    random.seed(42)
    simulated = []
    # Standard 1% instant house bust (1.00x), otherwise 0.99 / (1 - U)
    for _ in range(3000):
        if random.random() < 0.03:
            simulated.append(1.00)
        else:
            u = random.random()
            val = round(max(1.00, 0.97 / (1.0 - u * 0.97)), 2)
            simulated.append(min(val, 100.0))
    return simulated


def run_comparative_backtest(crashes: List[float], starting_bankroll: float = 5000.0) -> Dict[str, BacktestReport]:
    harness = BacktestHarness(crashes=crashes, starting_bankroll=starting_bankroll)

    base_rates = {
        8: sum(1 for c in crashes if c >= 8) / len(crashes),
        9: sum(1 for c in crashes if c >= 9) / len(crashes),
        10: sum(1 for c in crashes if c >= 10) / len(crashes),
    }

    strategies = [
        # 1. Unmitigated Martingale (no cold gate, no compounding)
        MartingaleStrategy(MartingaleConfig(
            name="1. Baseline Martingale (M=10, T=7, unmitigated)",
            base_stake=1.0, T=7, M=10, injector_enabled=False, cold_gate_enabled=False,
        )),
        # 2. Martingale + Injector
        MartingaleStrategy(MartingaleConfig(
            name="2. Martingale + Injector (M=10, T=7, turbo)",
            base_stake=1.0, T=7, M=10, injector_enabled=True, cold_gate_enabled=False,
        )),
        # 3. Martingale + Cold Overload Gate
        MartingaleStrategy(MartingaleConfig(
            name="3. Martingale + Cold Overload Gate (M=10, T=7)",
            base_stake=1.0, T=7, M=10, injector_enabled=False, cold_gate_enabled=True, base_rates=base_rates,
        )),
        # 4. Martingale + Stratified T (T_hot=5, T_cold=9)
        MartingaleStrategy(MartingaleConfig(
            name="4. Martingale + Stratified T (T_hot=5, T_norm=7, T_cold=9)",
            base_stake=1.0, T=7, M=10, stratified_t_enabled=True, cold_gate_enabled=True, base_rates=base_rates,
        )),
        # 5. Dual-Panel Harmonic: Martingale + Working Compounding + Stratified T
        MartingaleStrategy(MartingaleConfig(
            name="5. Dual-Panel Harmonic (Martingale + Working Compounding + Stratified T)",
            base_stake=1.0, T=7, M=10, injector_enabled=False, cold_gate_enabled=True,
            stratified_t_enabled=True, compound_enabled=True, compound_target_depth=3, base_rates=base_rates,
        )),
        # 6. Counterfactual Flat Betting 1%
        FlatStrategy(FlatConfig(name="6. Flat Betting (1% bankroll, T=7)", stake_fraction=0.01, T=7)),
        # 7. Counterfactual Fractional Kelly (25%)
        KellyStrategy(KellyConfig(name="7. Fractional Kelly (25% Kelly, T=7)", fractional_kelly=0.25, T=7)),
    ]

    reports = {}
    print("\n" + "=" * 80)
    print(f"RUNNING COMPARATIVE SIMULATION ACROSS {len(crashes):,} ROUNDS (Starting Bankroll: {starting_bankroll:.2f} KES)")
    print("=" * 80)

    for strat in strategies:
        rep = harness.run(strat)
        reports[strat.name] = rep
        print(rep.summary())

    return reports


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Aviator Strategy Comparison Harness")
    parser.add_argument("--history", type=str, default=None, help="Path to JSON history file")
    parser.add_argument("--bankroll", type=float, default=5000.0, help="Starting bankroll in KES")
    args = parser.parse_args()

    crashes = load_crashes(args.history)
    run_comparative_backtest(crashes, starting_bankroll=args.bankroll)
