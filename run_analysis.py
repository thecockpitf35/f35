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
import hashlib
import logging
import argparse
from typing import Any, Dict, List, Optional, Tuple

from backtest_harness import BacktestHarness, BacktestReport
from strategies_martingale import MartingaleStrategy, MartingaleConfig
from strategies_benchmarks import FlatStrategy, FlatConfig, KellyStrategy, KellyConfig

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("RunAnalysis")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_floats(values: List[float]) -> str:
    h = hashlib.sha256()
    for v in values:
        h.update(f"{v:.6f}\n".encode("utf-8"))
    return h.hexdigest()


def load_crashes_with_provenance(
    path: Optional[str] = None,
    *,
    allow_synthetic: bool = False,
) -> Tuple[List[float], Dict[str, Any]]:
    """
    Loads historical crashes from a file, directory (.json, .jsonl),
    or SQLite database (aviator_data.db) with full provenance metadata.

    Fails closed (raises FileNotFoundError) if no valid real history is found
    and allow_synthetic is False.
    """
    def _load_file(fpath: str) -> Tuple[List[float], int, int]:
        crashes: List[float] = []
        dup_count = 0
        invalid_count = 0
        seen_ids = set()

        if fpath.endswith((".json", ".jsonl")):
            with open(fpath, "r", encoding="utf-8") as f:
                content = f.read().strip()
            parsed_list = None
            if content.startswith("[") or content.startswith("{"):
                try:
                    data = json.loads(content)
                    if isinstance(data, list):
                        parsed_list = data
                except Exception:
                    parsed_list = None
            if parsed_list is not None:
                for item in parsed_list:
                    if isinstance(item, (int, float)):
                        val = float(item)
                        if val >= 1.0:
                            crashes.append(val)
                        else:
                            invalid_count += 1
                    elif isinstance(item, dict):
                        val = None
                        for k in ("crash", "crash_point", "multiplier", "crash_multiplier"):
                            if k in item:
                                try:
                                    val = float(item[k])
                                except (TypeError, ValueError):
                                    val = None
                                break
                        if val is None or val < 1.0:
                            invalid_count += 1
                            continue
                        rid = (item.get("round_number"), item.get("timestamp"), val)
                        if item.get("round_number") is not None and rid in seen_ids:
                            dup_count += 1
                            continue
                        if item.get("round_number") is not None:
                            seen_ids.add(rid)
                        crashes.append(val)
            else:
                with open(fpath, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            invalid_count += 1
                            continue
                        if not isinstance(obj, dict):
                            invalid_count += 1
                            continue
                        val = None
                        for k in ("crash", "crash_point", "multiplier", "crash_multiplier"):
                            if k in obj:
                                try:
                                    val = float(obj[k])
                                except (TypeError, ValueError):
                                    val = None
                                break
                        if val is None or val < 1.0:
                            invalid_count += 1
                            continue
                        rid = (obj.get("round_number"), obj.get("timestamp"), val)
                        if obj.get("round_number") is not None and rid in seen_ids:
                            dup_count += 1
                            continue
                        if obj.get("round_number") is not None:
                            seen_ids.add(rid)
                        crashes.append(val)
            return crashes, dup_count, invalid_count

        if fpath.endswith((".db", ".sqlite", ".sqlite3")):
            import sqlite3
            con = sqlite3.connect(f"file:{fpath}?mode=ro", uri=True)
            try:
                cur = con.cursor()
                col_info = [c[1] for c in cur.execute("PRAGMA table_info(rounds);").fetchall()]
                mult_col = "crash_multiplier" if "crash_multiplier" in col_info else ("crash" if "crash" in col_info else None)
                id_col = "round_number" if "round_number" in col_info else None
                if mult_col:
                    sel = f"{id_col}, {mult_col}" if id_col else mult_col
                    rows = cur.execute(f"SELECT {sel} FROM rounds ORDER BY rowid ASC;").fetchall()
                    for r in rows:
                        if id_col:
                            rid, raw_v = r[0], r[1]
                        else:
                            rid, raw_v = None, r[0]
                        if raw_v is None:
                            invalid_count += 1
                            continue
                        val = float(raw_v)
                        if val < 1.0:
                            invalid_count += 1
                            continue
                        if rid is not None:
                            key = (rid, val)
                            if key in seen_ids:
                                dup_count += 1
                                continue
                            seen_ids.add(key)
                        crashes.append(val)
            finally:
                con.close()
            return crashes, dup_count, invalid_count

        return [], 0, 0

    def _try_path(p: str) -> Optional[Tuple[List[float], Dict[str, Any]]]:
        if os.path.isdir(p):
            canonical = os.path.join(p, "all_rounds.jsonl")
            if os.path.isfile(canonical):
                res = _try_path(canonical)
                if res is not None:
                    return res
            all_crashes: List[float] = []
            dups = 0
            invalids = 0
            for fname in sorted(os.listdir(p)):
                if not (fname.startswith("round_") and fname.endswith(".json")):
                    continue
                subpath = os.path.join(p, fname)
                if os.path.isfile(subpath):
                    cs, d, inv = _load_file(subpath)
                    all_crashes.extend(cs)
                    dups += d
                    invalids += inv
            if all_crashes:
                prov = {
                    "source_type": "real_history",
                    "source_path": os.path.abspath(p),
                    "sha256": _sha256_floats(all_crashes),
                    "valid_count": len(all_crashes),
                    "duplicate_count": dups,
                    "invalid_count": invalids,
                }
                logger.info(f"Loaded {len(all_crashes):,} crashes from directory '{p}' (dups={dups}, invalid={invalids})")
                return all_crashes, prov
            return None

        if os.path.isfile(p):
            try:
                cs, d, inv = _load_file(p)
            except Exception as exc:
                logger.warning(f"Failed to read history '{p}': {exc}")
                return None
            if cs:
                prov = {
                    "source_type": "real_history",
                    "source_path": os.path.abspath(p),
                    "sha256": _sha256_file(p),
                    "valid_count": len(cs),
                    "duplicate_count": d,
                    "invalid_count": inv,
                }
                logger.info(f"Loaded {len(cs):,} crashes from '{p}' (dups={d}, invalid={inv})")
                return cs, prov
        return None

    if path:
        found = _try_path(path)
        if found is not None:
            return found
        if not allow_synthetic:
            raise FileNotFoundError(
                f"Historical crash data not found or empty at '{path}'. "
                "Refusing silent synthetic fallback (pass --synthetic explicitly for synthetic testing)."
            )

    if not path:
        candidates: List[str] = []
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
                found = _try_path(c)
                if found is not None:
                    return found

    if not allow_synthetic:
        raise FileNotFoundError(
            "No valid historical crash data found. "
            "Refusing silent synthetic fallback (pass --synthetic explicitly for synthetic testing)."
        )

    logger.warning("[SYNTHETIC] Generating 3,000 synthetic Aviator rounds (--synthetic enabled; NOT real history).")
    import random
    random.seed(42)
    simulated: List[float] = []
    # Explicit synthetic test distribution: 3.0% instant house bust (1.00x),
    # otherwise 0.97 / (1 - U * 0.97) capped at 100.0x.
    for _ in range(3000):
        if random.random() < 0.03:
            simulated.append(1.00)
        else:
            u = random.random()
            val = round(max(1.00, 0.97 / (1.0 - u * 0.97)), 2)
            simulated.append(min(val, 100.0))
    prov = {
        "source_type": "synthetic",
        "source_path": "synthetic:seed=42:instant_bust=0.03",
        "sha256": _sha256_floats(simulated),
        "valid_count": len(simulated),
        "duplicate_count": 0,
        "invalid_count": 0,
    }
    return simulated, prov


def load_crashes(path: Optional[str] = None, *, allow_synthetic: bool = False) -> List[float]:
    """Backward-compatible wrapper returning crashes only; fails closed unless allow_synthetic=True."""
    crashes, _ = load_crashes_with_provenance(path, allow_synthetic=allow_synthetic)
    return crashes


def run_comparative_backtest(
    crashes: List[float],
    starting_bankroll: float = 5000.0,
    provenance: Optional[Dict[str, Any]] = None,
) -> Dict[str, BacktestReport]:
    prov = provenance or {"source_type": "unspecified", "sha256": _sha256_floats(crashes), "valid_count": len(crashes)}
    harness = BacktestHarness(
        crashes=crashes,
        starting_bankroll=starting_bankroll,
        data_provenance=str(prov.get("source_type", "unspecified")),
    )

    base_rates = {
        8: sum(1 for c in crashes if c >= 8) / len(crashes),
        9: sum(1 for c in crashes if c >= 9) / len(crashes),
        10: sum(1 for c in crashes if c >= 10) / len(crashes),
    }

    strategies = [
        MartingaleStrategy(MartingaleConfig(
            name="1. Baseline Martingale (M=10, T=7, unmitigated)",
            base_stake=1.0, T=7, M=10, injector_enabled=False, cold_gate_enabled=False,
        )),
        MartingaleStrategy(MartingaleConfig(
            name="2. Martingale + Injector (M=10, T=7, turbo)",
            base_stake=1.0, T=7, M=10, injector_enabled=True, cold_gate_enabled=False,
        )),
        MartingaleStrategy(MartingaleConfig(
            name="3. Martingale + Cold Overload Gate (M=10, T=7)",
            base_stake=1.0, T=7, M=10, injector_enabled=False, cold_gate_enabled=True, base_rates=base_rates,
        )),
        MartingaleStrategy(MartingaleConfig(
            name="4. Martingale + Stratified T (T_hot=5, T_norm=7, T_cold=9)",
            base_stake=1.0, T=7, M=10, stratified_t_enabled=True, cold_gate_enabled=True, base_rates=base_rates,
        )),
        MartingaleStrategy(MartingaleConfig(
            name="5. Dual-Panel Harmonic (Martingale + Working Compounding + Stratified T)",
            base_stake=1.0, T=7, M=10, injector_enabled=False, cold_gate_enabled=True,
            stratified_t_enabled=True, compound_enabled=True, compound_target_depth=3, base_rates=base_rates,
        )),
        FlatStrategy(FlatConfig(name="6. Flat Betting (1% bankroll, T=7)", stake_fraction=0.01, T=7)),
        KellyStrategy(KellyConfig(name="7. Fractional Kelly (25% Kelly, T=7)", fractional_kelly=0.25, T=7)),
    ]

    reports = {}
    banner = "SYNTHETIC DATA - NOT REAL HISTORY" if prov.get("source_type") == "synthetic" else "PROVENANCE VERIFIED"
    print("\n" + "=" * 80)
    print(f"[{banner}] source={prov.get('source_type')} path={prov.get('source_path')}")
    print(f"sha256={prov.get('sha256')} valid={prov.get('valid_count')} dups={prov.get('duplicate_count', 0)} invalid={prov.get('invalid_count', 0)}")
    print(f"RUNNING COMPARATIVE SIMULATION ACROSS {len(crashes):,} ROUNDS (Starting Bankroll: {starting_bankroll:.2f} KES)")
    print("=" * 80)

    for strat in strategies:
        rep = harness.run(strat)
        reports[strat.name] = rep
        print(rep.summary())

    return reports


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Aviator Strategy Comparison Harness")
    parser.add_argument("--history", type=str, default=None, help="Path to JSON/JSONL/SQLite history file or directory")
    parser.add_argument("--bankroll", type=float, default=5000.0, help="Starting bankroll in KES")
    parser.add_argument("--synthetic", action="store_true", help="Explicitly allow synthetic test data when no history is present")
    args = parser.parse_args()

    crashes, prov = load_crashes_with_provenance(args.history, allow_synthetic=args.synthetic)
    run_comparative_backtest(crashes, starting_bankroll=args.bankroll, provenance=prov)

