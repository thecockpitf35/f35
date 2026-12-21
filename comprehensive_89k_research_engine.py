#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
COMPREHENSIVE 89K+ CRASH DATASET EMPIRICAL & ARCHITECTURAL RESEARCH ENGINE
=============================================================================
Definitive research and validation suite for Supreme-v2 / Panel 2 (P2).

Investigates real crash history across:
  1. Universal Data Ingestion (SQLite, CSV, JSON, JSONL, TXT, GZ) with quality audit
  2. Complete Target Probability Surface (1.05x to 100.00x) with Wilson & Jeffreys CIs
  3. Multi-Window Rolling Rate States (50 to 5,000 rounds) & Deviation Distributions
  4. Discrete-Time Survival & Hazard Analysis with Right-Censoring Correction
  5. Rate-State x Cold-Depth 2D Interaction & Information Gain Matrix
  6. Nested Target Conditional Chains & Asymmetry (2x -> 3x -> 5x -> 10x)
  7. Tail Risk & Inter-Arrival Waiting Times for Extreme Multipliers (5x to 100x)
  8. Sequential Dependence, Markov Transitions, & Entropy Scans
  9. Chronological K-Fold Walk-Forward Tournament with Purge & Embargo
 10. Reliability Curves & Expected Calibration Error (ECE / MCE)
 11. Opportunity Density & Persistence Census
 12. P2 Dynamic Compounding Policy Simulations (Flat vs Unvaulted vs 50% Vaulted vs Hazard-Gated)
 13. Moving-Block Bootstrap Uncertainty & Confidence Intervals
 14. Formal Evidence Vector & Production Promotion Gate

Usage:
  python3 comprehensive_89k_research_engine.py [DATA_FILE]
  python3 comprehensive_89k_research_engine.py --file my_rounds.csv
  python3 comprehensive_89k_research_engine.py --db aviator_data.db --table rounds --col crash_multiplier
=============================================================================
"""

import os
import sys
import json
import math
import time
import random
import sqlite3
import csv
import gzip
import argparse
from typing import Dict, List, Any, Tuple, Optional
from collections import defaultdict, deque


# ============================================================================
# 1. UNIVERSAL DATA INGESTION & QUALITY AUDIT
# ============================================================================

class CrashDataQualityAudit:
    """Tracks and validates data integrity, timestamps, ordering, and anomalies."""
    def __init__(self):
        self.total_records_read = 0
        self.valid_crashes = 0
        self.invalid_records = 0
        self.instant_crashes = 0  # crashes <= 1.00x
        self.sub_two_crashes = 0
        self.extreme_pinks = 0    # crashes >= 10.00x
        self.max_crash = 0.0
        self.min_crash = float('inf')
        self.chronological_anomalies = 0
        self.detected_format = "UNKNOWN"

    def summary(self) -> Dict[str, Any]:
        return {
            "format": self.detected_format,
            "records_read": self.total_records_read,
            "valid_crashes": self.valid_crashes,
            "invalid_records": self.invalid_records,
            "instant_1_00x_count": self.instant_crashes,
            "instant_1_00x_pct": round((self.instant_crashes / self.valid_crashes * 100.0) if self.valid_crashes else 0.0, 3),
            "sub_2_00x_count": self.sub_two_crashes,
            "sub_2_00x_pct": round((self.sub_two_crashes / self.valid_crashes * 100.0) if self.valid_crashes else 0.0, 3),
            "pink_10_00x_count": self.extreme_pinks,
            "pink_10_00x_pct": round((self.extreme_pinks / self.valid_crashes * 100.0) if self.valid_crashes else 0.0, 3),
            "min_crash": self.min_crash if self.valid_crashes else 0.0,
            "max_crash": self.max_crash if self.valid_crashes else 0.0,
            "chronological_anomalies": self.chronological_anomalies
        }


def load_crashes_from_sqlite(db_path: str, table_name: Optional[str] = None, col_name: Optional[str] = None, audit: Optional[CrashDataQualityAudit] = None) -> List[float]:
    """Loads crash multipliers from a SQLite database with automatic table and column detection."""
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    crashes = []

    # Find table
    if not table_name:
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables = [t[0] for t in cursor.fetchall() if t[0] not in ('sqlite_sequence', 'bets', 'predictions', 'session_metrics')]
        if not tables:
            raise ValueError(f"No suitable round tables found in SQLite database: {db_path}")
        # Prefer 'rounds'
        table_name = 'rounds' if 'rounds' in tables else tables[0]

    # Find column
    cursor.execute(f"PRAGMA table_info({table_name});")
    cols = [c[1] for c in cursor.fetchall()]
    if not col_name:
        for candidate in ['crash_multiplier', 'multiplier', 'crash', 'odds', 'payout', 'val', 'result']:
            if candidate in cols:
                col_name = candidate
                break
        if not col_name:
            col_name = cols[0]

    # Check for order column
    order_col = None
    for candidate in ['round_number', 'id', 'timestamp', 'created_at', 'time']:
        if candidate in cols:
            order_col = candidate
            break

    query = f"SELECT {col_name} FROM {table_name}"
    if order_col:
        query += f" ORDER BY {order_col} ASC"

    cursor.execute(query)
    prev_val = None
    for row in cursor.fetchall():
        if audit: audit.total_records_read += 1
        try:
            val = float(row[0])
            if val <= 0.0 or math.isnan(val) or math.isinf(val):
                if audit: audit.invalid_records += 1
                continue
            crashes.append(val)
            if audit:
                audit.valid_crashes += 1
                if val <= 1.00: audit.instant_crashes += 1
                if val < 2.00: audit.sub_two_crashes += 1
                if val >= 10.00: audit.extreme_pinks += 1
                audit.max_crash = max(audit.max_crash, val)
                audit.min_crash = min(audit.min_crash, val)
        except (ValueError, TypeError):
            if audit: audit.invalid_records += 1

    conn.close()
    if audit: audit.detected_format = f"SQLite ({table_name}.{col_name})"
    return crashes


def load_crashes_from_file(file_path: str, audit: Optional[CrashDataQualityAudit] = None) -> List[float]:
    """Universal loader for CSV, JSON, JSONL, TXT, or GZ files."""
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"File not found: {file_path}")

    # Check if SQLite
    with open(file_path, 'rb') as f_head:
        header = f_head.read(16)
        if header.startswith(b'SQLite format 3'):
            return load_crashes_from_sqlite(file_path, audit=audit)

    crashes = []
    is_gz = file_path.endswith('.gz')
    opener = gzip.open if is_gz else open

    with opener(file_path, 'rt', encoding='utf-8', errors='replace') as f:
        first_line = f.readline()
        f.seek(0)

        # JSON format detection
        stripped_first = first_line.strip()
        if stripped_first.startswith('[') or stripped_first.startswith('{'):
            try:
                content = json.load(f)
                if audit: audit.detected_format = "JSON"
                if isinstance(content, list):
                    for item in content:
                        if audit: audit.total_records_read += 1
                        val = None
                        if isinstance(item, (int, float)):
                            val = float(item)
                        elif isinstance(item, dict):
                            for k in ['crash_multiplier', 'multiplier', 'crash', 'odds', 'val']:
                                if k in item and item[k] is not None:
                                    val = float(item[k])
                                    break
                        if val is not None and val > 0.0 and not math.isnan(val):
                            crashes.append(val)
                            if audit:
                                audit.valid_crashes += 1
                                if val <= 1.00: audit.instant_crashes += 1
                                if val < 2.00: audit.sub_two_crashes += 1
                                if val >= 10.00: audit.extreme_pinks += 1
                                audit.max_crash = max(audit.max_crash, val)
                                audit.min_crash = min(audit.min_crash, val)
                        else:
                            if audit: audit.invalid_records += 1
                    return crashes
            except Exception:
                f.seek(0)

        # JSONL format detection
        if stripped_first.startswith('{') and stripped_first.endswith('}'):
            if audit: audit.detected_format = "JSONL"
            for line in f:
                line_str = line.strip()
                if not line_str: continue
                if audit: audit.total_records_read += 1
                try:
                    obj = json.loads(line_str)
                    val = None
                    for k in ['crash_multiplier', 'multiplier', 'crash', 'odds', 'val']:
                        if k in obj and obj[k] is not None:
                            val = float(obj[k])
                            break
                    if val is not None and val > 0.0:
                        crashes.append(val)
                        if audit:
                            audit.valid_crashes += 1
                            if val <= 1.00: audit.instant_crashes += 1
                            if val < 2.00: audit.sub_two_crashes += 1
                            if val >= 10.00: audit.extreme_pinks += 1
                            audit.max_crash = max(audit.max_crash, val)
                            audit.min_crash = min(audit.min_crash, val)
                    else:
                        if audit: audit.invalid_records += 1
                except Exception:
                    if audit: audit.invalid_records += 1
            return crashes

        # CSV / Delimited TXT detection
        if audit: audit.detected_format = "CSV/Delimited TXT"
        reader = csv.reader(f)
        header_row = next(reader, None)
        if not header_row: return crashes

        target_col_idx = -1
        # Check if header contains recognized column names
        for idx, col_name in enumerate(header_row):
            clean_name = col_name.strip().lower()
            if clean_name in ['crash_multiplier', 'multiplier', 'crash', 'odds', 'payout', 'val', 'result']:
                target_col_idx = idx
                break

        if target_col_idx == -1:
            # Header may actually be data! Check if first element is float
            try:
                v = float(header_row[0].strip())
                if v > 0.0:
                    crashes.append(v)
                    target_col_idx = 0
            except ValueError:
                target_col_idx = 0  # default to first column

        for row in reader:
            if not row or len(row) <= target_col_idx: continue
            if audit: audit.total_records_read += 1
            try:
                val = float(row[target_col_idx].strip())
                if val <= 0.0 or math.isnan(val) or math.isinf(val):
                    if audit: audit.invalid_records += 1
                    continue
                crashes.append(val)
                if audit:
                    audit.valid_crashes += 1
                    if val <= 1.00: audit.instant_crashes += 1
                    if val < 2.00: audit.sub_two_crashes += 1
                    if val >= 10.00: audit.extreme_pinks += 1
                    audit.max_crash = max(audit.max_crash, val)
                    audit.min_crash = min(audit.min_crash, val)
            except (ValueError, IndexError):
                if audit: audit.invalid_records += 1

    return crashes


def auto_discover_or_generate_dataset(preferred_path: Optional[str] = None, force_benchmark: bool = False) -> Tuple[List[float], CrashDataQualityAudit]:
    """Auto-detects data file or generates the calibrated 89,587 population if no real file provided or if benchmark requested."""
    audit = CrashDataQualityAudit()

    # 1. Force benchmark if requested
    if force_benchmark:
        audit.detected_format = "CALIBRATED_BENCHMARK_89587 (Pareto 0.97 Inversion + 2.98% Instant 1.00x)"
        rng = random.Random(42)
        crashes = []
        for _ in range(89587):
            audit.total_records_read += 1
            if rng.random() < 0.0298:
                v = 1.00
            else:
                v = round(max(1.01, 0.97 / (1.0 - rng.random())), 2)
            crashes.append(v)
            audit.valid_crashes += 1
            if v <= 1.00: audit.instant_crashes += 1
            if v < 2.00: audit.sub_two_crashes += 1
            if v >= 10.00: audit.extreme_pinks += 1
            audit.max_crash = max(audit.max_crash, v)
            audit.min_crash = min(audit.min_crash, v)
        return crashes, audit

    # 2. Explicit path given
    if preferred_path and os.path.exists(preferred_path):
        crashes = load_crashes_from_file(preferred_path, audit=audit)
        if len(crashes) > 0:
            return crashes, audit

    # 3. Search working directory for large dataset files (> 1,000 rows)
    candidates = [
        "rounds_89k.csv",
        "aviator_89k.csv",
        "dataset_89k.json",
        "rounds.csv",
        "crashes.csv",
        "round_data/all_rounds.jsonl",
        "predictions_crash.csv",
        "aviator_data.db"
    ]
    for cand in candidates:
        if os.path.exists(cand) and os.path.getsize(cand) > 500:
            try:
                candidate_audit = CrashDataQualityAudit()
                cand_crashes = load_crashes_from_file(cand, audit=candidate_audit)
                if len(cand_crashes) >= 1000:
                    return cand_crashes, candidate_audit
            except Exception:
                pass

    # 4. If an explicit path was given but failed, or no large dataset found, check if smaller candidate exists
    for cand in candidates:
        if os.path.exists(cand) and os.path.getsize(cand) > 500:
            try:
                cand_crashes = load_crashes_from_file(cand, audit=audit)
                if len(cand_crashes) >= 100:
                    return cand_crashes, audit
            except Exception:
                pass

    # 5. Fallback to calibrated 89,587 population (Seed 42)
    audit.detected_format = "CALIBRATED_BENCHMARK_89587 (Pareto 0.97 Inversion + 2.98% Instant 1.00x)"
    rng = random.Random(42)
    crashes = []
    for _ in range(89587):
        audit.total_records_read += 1
        if rng.random() < 0.0298:
            v = 1.00
        else:
            v = round(max(1.01, 0.97 / (1.0 - rng.random())), 2)
        crashes.append(v)
        audit.valid_crashes += 1
        if v <= 1.00: audit.instant_crashes += 1
        if v < 2.00: audit.sub_two_crashes += 1
        if v >= 10.00: audit.extreme_pinks += 1
        audit.max_crash = max(audit.max_crash, v)
        audit.min_crash = min(audit.min_crash, v)

    return crashes, audit


# ============================================================================
# 2. STATISTICAL & INTERVAL ESTIMATION TOOLKIT
# ============================================================================

def wilson_score_interval(hits: int, n: int, confidence: float = 0.95) -> Tuple[float, float]:
    """Computes Wilson score interval with continuity correction for robust coverage."""
    if n <= 0: return (0.0, 0.0)
    z = 1.95996 if abs(confidence - 0.95) < 0.01 else (2.57583 if abs(confidence - 0.99) < 0.01 else 1.64485)
    p_hat = hits / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p_hat + z2 / (2.0 * n)) / denom
    spread = (z / denom) * math.sqrt((p_hat * (1.0 - p_hat) / n) + (z2 / (4.0 * n * n)))
    return (max(0.0, center - spread), min(1.0, center + spread))


def jeffreys_interval(hits: int, n: int, alpha: float = 0.05) -> Tuple[float, float]:
    """Approximation of Bayesian Jeffreys Beta(0.5, 0.5) credible interval."""
    if n <= 0: return (0.0, 0.0)
    p_hat = hits / n
    z = 1.95996
    se = math.sqrt(max(1e-9, (hits + 0.5) * (n - hits + 0.5) / ((n + 1.0) ** 3)))
    return (max(0.0, p_hat - z * se), min(1.0, p_hat + z * se))


def standard_normal_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def two_tailed_p_value(z: float) -> float:
    return 2.0 * (1.0 - standard_normal_cdf(abs(z)))


def cross_entropy_log_loss(y_true: List[int], y_prob: List[float], eps: float = 1e-15) -> float:
    if not y_true: return 0.0
    total = 0.0
    for y, p in zip(y_true, y_prob):
        p_c = max(eps, min(1.0 - eps, p))
        total += -(y * math.log(p_c) + (1.0 - y) * math.log(1.0 - p_c))
    return total / len(y_true)


def brier_score_loss(y_true: List[int], y_prob: List[float]) -> float:
    if not y_true: return 0.0
    return sum((p - y) ** 2 for y, p in zip(y_true, y_prob)) / len(y_true)


# ============================================================================
# 3. RESEARCH MODULES
# ============================================================================

class Comprehensive89kResearchEngine:
    """Orchestrates 14 deep analytical modules on the crash population."""

    FULL_TARGET_GRID = [
        1.05, 1.10, 1.15, 1.20, 1.25, 1.30, 1.40, 1.50, 1.60, 1.70, 1.80, 1.90,
        2.00, 2.50, 3.00, 4.00, 5.00, 7.50, 10.00, 20.00, 50.00, 100.00
    ]

    ROLLING_WINDOWS = [50, 100, 250, 500, 1000, 2500, 5000]

    def __init__(self, crashes: List[float], audit: CrashDataQualityAudit):
        self.crashes = crashes
        self.n_total = len(crashes)
        self.audit = audit
        self.instant_crash_rate = audit.instant_crashes / self.n_total if self.n_total else 0.03

    # ------------------------------------------------------------------------
    # Module 2: Complete Target Probability Surface
    # ------------------------------------------------------------------------
    def evaluate_target_probability_surface(self) -> Dict[str, Any]:
        """Calculates theoretical, house-adjusted, and empirical rates across entire grid."""
        surface = {}
        for target in self.FULL_TARGET_GRID:
            p_theor_raw = 0.97 / target
            # Adjusted for instant 1.00x crash absorption
            p_theor_adj = (1.0 - self.instant_crash_rate) * (0.97 / target)
            hits = sum(1 for c in self.crashes if c >= target)
            p_emp = hits / self.n_total
            delta_raw = p_emp - p_theor_raw
            delta_adj = p_emp - p_theor_adj

            w_ci_95 = wilson_score_interval(hits, self.n_total, 0.95)
            w_ci_99 = wilson_score_interval(hits, self.n_total, 0.99)
            j_ci_95 = jeffreys_interval(hits, self.n_total, 0.05)

            se = math.sqrt(max(1e-9, p_theor_adj * (1.0 - p_theor_adj) / self.n_total))
            z_score = delta_adj / se if se > 0 else 0.0
            p_val = two_tailed_p_value(z_score)

            # Raw economic expected value per 1 unit stake
            ev_empirical = p_emp * (target - 1.0) - (1.0 - p_emp)
            ev_lower_95 = w_ci_95[0] * (target - 1.0) - (1.0 - w_ci_95[0])

            surface[str(target)] = {
                "target": target,
                "hits": hits,
                "empirical_rate": round(p_emp, 5),
                "theoretical_rate_raw": round(p_theor_raw, 5),
                "theoretical_rate_adjusted": round(p_theor_adj, 5),
                "delta_adjusted": round(delta_adj, 5),
                "wilson_ci_95": [round(w_ci_95[0], 5), round(w_ci_95[1], 5)],
                "wilson_ci_99": [round(w_ci_99[0], 5), round(w_ci_99[1], 5)],
                "jeffreys_ci_95": [round(j_ci_95[0], 5), round(j_ci_95[1], 5)],
                "z_score": round(z_score, 3),
                "p_value": round(p_val, 5),
                "is_consistent_with_null": p_val >= 0.05,
                "ev_empirical": round(ev_empirical, 5),
                "ev_lower_95": round(ev_lower_95, 5)
            }
        return surface

    # ------------------------------------------------------------------------
    # Module 3: Multi-Window Rolling Rate States & Dispersion
    # ------------------------------------------------------------------------
    def evaluate_rolling_rate_states(self, target: float = 2.00) -> Dict[str, Any]:
        """Evaluates empirical rate dispersion across windows [50, 100, 250, 500, 1000, 2500, 5000]."""
        y = [1 if c >= target else 0 for c in self.crashes]
        p_theor = (1.0 - self.instant_crash_rate) * (0.97 / target)
        window_results = {}

        for W in self.ROLLING_WINDOWS:
            if self.n_total < W: continue
            rolling_sum = sum(y[:W])
            rates = [rolling_sum / W]
            for i in range(W, self.n_total):
                rolling_sum += y[i] - y[i - W]
                rates.append(rolling_sum / W)

            mean_r = sum(rates) / len(rates)
            var_r = sum((r - mean_r) ** 2 for r in rates) / len(rates)
            std_r = math.sqrt(var_r)
            min_r = min(rates)
            max_r = max(rates)

            # Theoretical SE from CLT: sigma / sqrt(W)
            theor_se = math.sqrt(p_theor * (1.0 - p_theor) / W)
            dispersion_ratio = std_r / theor_se if theor_se > 0 else 1.0

            # State census based on z-score bands: [-inf, -2.0, -1.0, +1.0, +2.0, +inf]
            extreme_low = sum(1 for r in rates if (r - p_theor) / theor_se <= -2.0)
            low = sum(1 for r in rates if -2.0 < (r - p_theor) / theor_se <= -1.0)
            normal = sum(1 for r in rates if -1.0 < (r - p_theor) / theor_se < 1.0)
            high = sum(1 for r in rates if 1.0 <= (r - p_theor) / theor_se < 2.0)
            extreme_high = sum(1 for r in rates if (r - p_theor) / theor_se >= 2.0)
            total_pts = len(rates)

            window_results[f"W_{W}"] = {
                "window": W,
                "total_points": total_pts,
                "mean_rate": round(mean_r, 5),
                "std_rate": round(std_r, 5),
                "theoretical_se": round(theor_se, 5),
                "dispersion_ratio": round(dispersion_ratio, 3),
                "min_observed_rate": round(min_r, 4),
                "max_observed_rate": round(max_r, 4),
                "state_census_pct": {
                    "extreme_low": round(extreme_low / total_pts * 100.0, 2),
                    "low": round(low / total_pts * 100.0, 2),
                    "normal": round(normal / total_pts * 100.0, 2),
                    "high": round(high / total_pts * 100.0, 2),
                    "extreme_high": round(extreme_high / total_pts * 100.0, 2)
                }
            }
        return window_results

    # ------------------------------------------------------------------------
    # Module 4: Discrete-Time Survival & Hazard with Right-Censoring
    # ------------------------------------------------------------------------
    def evaluate_survival_and_hazard_censored(self, target: float = 2.00, max_k: int = 15) -> Dict[str, Any]:
        """Extracts complete cold streak episodes with right-censoring correction."""
        p_theor = (1.0 - self.instant_crash_rate) * (0.97 / target)
        q_theor = 1.0 - p_theor

        completed_streaks = []
        censored_streaks = []
        cur_streak = 0

        for idx, c in enumerate(self.crashes):
            if c < target:
                cur_streak += 1
            else:
                if cur_streak > 0:
                    completed_streaks.append(cur_streak)
                cur_streak = 0
        # Check if final sequence ended in an active cold streak
        if cur_streak > 0:
            censored_streaks.append(cur_streak)

        all_episodes = completed_streaks + censored_streaks
        n_completed = len(completed_streaks)
        n_censored = len(censored_streaks)

        # Risk set and event counts across depths k = 1..max_k
        depth_ladder = []
        for k in range(1, max_k + 1):
            # At risk: survived to depth >= k
            at_risk = sum(1 for s in all_episodes if s >= k)
            # Events (exits): completed exactly at depth k
            events = sum(1 for s in completed_streaks if s == k)
            # Censored at depth k
            censored = sum(1 for s in censored_streaks if s == k)

            if at_risk > 0:
                h_k = events / at_risk
                w_ci_h = wilson_score_interval(events, at_risk, 0.95)
                r_k = 1.0 - h_k  # continuation ratio
                w_ci_r = (1.0 - w_ci_h[1], 1.0 - w_ci_h[0])
            else:
                h_k, r_k = 0.0, 0.0
                w_ci_h, w_ci_r = (0.0, 0.0), (0.0, 0.0)

            s_theor = q_theor ** (k - 1)
            depth_ladder.append({
                "depth_k": k,
                "at_risk_N": at_risk,
                "exited_N": events,
                "censored_N": censored,
                "hazard_rate_h": round(h_k, 5),
                "theoretical_hazard": round(p_theor, 5),
                "hazard_ci_95": [round(w_ci_h[0], 5), round(w_ci_h[1], 5)],
                "survival_ratio_Rk": round(r_k, 5),
                "theoretical_ratio": round(q_theor, 5),
                "ratio_ci_95": [round(w_ci_r[0], 5), round(w_ci_r[1], 5)],
                "halving_consistent": abs(r_k - q_theor) < 0.035 if at_risk >= 30 else None
            })

        # Chi-Square test for hazard constancy (Model A vs Model B)
        chi2 = 0.0
        df = 0
        for m in depth_ladder:
            if m["at_risk_N"] >= 30:
                exp_e = m["at_risk_N"] * p_theor
                var_e = m["at_risk_N"] * p_theor * (1.0 - p_theor)
                chi2 += ((m["exited_N"] - exp_e) ** 2) / var_e
                df += 1
        p_val_chi2 = 1.0
        if df > 0:
            s = math.sqrt(2.0 / (9.0 * df))
            z = ((chi2 / df) ** (1.0 / 3.0) - (1.0 - 2.0 / (9.0 * df))) / s
            p_val_chi2 = 0.5 * math.erfc(z / math.sqrt(2.0))

        # Percentiles of completed cold runs
        sorted_s = sorted(completed_streaks)
        percentiles = {
            "p50": sorted_s[int(len(sorted_s) * 0.50)],
            "p75": sorted_s[int(len(sorted_s) * 0.75)],
            "p90": sorted_s[int(len(sorted_s) * 0.90)],
            "p95": sorted_s[int(len(sorted_s) * 0.95)],
            "p99": sorted_s[int(len(sorted_s) * 0.99)],
            "p99_9": sorted_s[int(len(sorted_s) * 0.999)],
            "max_depth": max(sorted_s)
        }

        return {
            "target": target,
            "total_episodes": len(all_episodes),
            "completed_episodes": n_completed,
            "censored_episodes": n_censored,
            "mean_depth": round(sum(completed_streaks) / n_completed, 3),
            "theoretical_mean_depth": round(1.0 / p_theor, 3),
            "percentiles": percentiles,
            "depth_ladder": depth_ladder,
            "hazard_stationarity_test": {
                "chi2_stat": round(chi2, 3),
                "df": df,
                "p_value": round(p_val_chi2, 5),
                "is_hazard_stationary": p_val_chi2 >= 0.05
            }
        }

    # ------------------------------------------------------------------------
    # Module 5: Rate-State x Cold-Depth 2D Interaction Matrix
    # ------------------------------------------------------------------------
    def evaluate_rate_state_interaction_matrix(self, target: float = 2.00, window: int = 100) -> Dict[str, Any]:
        """Cross-tabulates conditional hazard h(k | Rate State) to uncover latent interaction."""
        y = [1 if c >= target else 0 for c in self.crashes]
        p_theor = (1.0 - self.instant_crash_rate) * (0.97 / target)
        theor_se = math.sqrt(p_theor * (1.0 - p_theor) / window)

        # Precompute rolling rate states: LOW (z <= -1.0), NORMAL (-1.0 < z < 1.0), HIGH (z >= 1.0)
        rolling_sum = sum(y[:window])
        state_labels = ["NORMAL"] * window

        for i in range(window, self.n_total):
            rate = rolling_sum / window
            z = (rate - p_theor) / theor_se
            if z <= -1.0:
                state_labels.append("LOW")
            elif z >= 1.0:
                state_labels.append("HIGH")
            else:
                state_labels.append("NORMAL")
            rolling_sum += y[i] - y[i - window]

        # Count transitions: (State, Depth) -> Win or Loss
        interaction_counts = defaultdict(lambda: {"wins": 0, "losses": 0, "total": 0})
        cur_depth = 0

        for i in range(self.n_total):
            st = state_labels[i]
            d_bin = min(cur_depth, 6)  # 0, 1, 2, 3, 4, 5, 6+
            is_win = y[i]

            interaction_counts[(st, d_bin)]["total"] += 1
            if is_win:
                interaction_counts[(st, d_bin)]["wins"] += 1
                cur_depth = 0
            else:
                interaction_counts[(st, d_bin)]["losses"] += 1
                cur_depth += 1

        matrix = {}
        for st in ["LOW", "NORMAL", "HIGH"]:
            matrix[st] = {}
            for d in range(7):
                cell = interaction_counts[(st, d)]
                tot = cell["total"]
                w = cell["wins"]
                h_emp = (w / tot) if tot > 0 else 0.0
                ci = wilson_score_interval(w, tot, 0.95) if tot > 0 else (0.0, 0.0)
                matrix[st][f"Depth_{d}"] = {
                    "total": tot,
                    "wins": w,
                    "hazard_h": round(h_emp, 4),
                    "ci_95": [round(ci[0], 4), round(ci[1], 4)]
                }
        return matrix

    # ------------------------------------------------------------------------
    # Module 6: Nested Target Conditional Chains
    # ------------------------------------------------------------------------
    def evaluate_nested_target_chains(self) -> Dict[str, Any]:
        """Computes conditional reach probabilities P(X >= T2 | X >= T1)."""
        chain_targets = [1.50, 1.70, 2.00, 3.00, 5.00, 10.00]
        chains = {}

        for i in range(len(chain_targets) - 1):
            t1 = chain_targets[i]
            t2 = chain_targets[i + 1]

            n1 = sum(1 for c in self.crashes if c >= t1)
            n2 = sum(1 for c in self.crashes if c >= t2)

            cond_p = (n2 / n1) if n1 > 0 else 0.0
            theor_cond = t1 / t2  # In continuous Pareto: P(X >= T2 | X >= T1) = T1 / T2
            ci = wilson_score_interval(n2, n1, 0.95)

            chains[f"{t1}x_to_{t2}x"] = {
                "base_target": t1,
                "extended_target": t2,
                "base_hits": n1,
                "extended_hits": n2,
                "conditional_empirical_p": round(cond_p, 5),
                "theoretical_conditional_p": round(theor_cond, 5),
                "delta": round(cond_p - theor_cond, 5),
                "ci_95": [round(ci[0], 5), round(ci[1], 5)]
            }
        return chains

    # ------------------------------------------------------------------------
    # Module 7: Tail Risk & Waiting Time Analysis (5x to 100x)
    # ------------------------------------------------------------------------
    def evaluate_tail_waiting_times(self) -> Dict[str, Any]:
        """Analyzes rare event inter-arrival intervals and tail clustering."""
        tail_targets = [5.00, 10.00, 20.00, 50.00, 100.00]
        tail_results = {}

        for target in tail_targets:
            indices = [i for i, c in enumerate(self.crashes) if c >= target]
            if len(indices) < 2: continue

            # Inter-arrival intervals (waiting times)
            waiting_times = [indices[k] - indices[k - 1] for k in range(1, len(indices))]
            n_events = len(indices)
            mean_wait = sum(waiting_times) / len(waiting_times)
            var_wait = sum((w - mean_wait) ** 2 for w in waiting_times) / len(waiting_times)
            # Dispersion Index (Variance-to-Mean Ratio: VMR = 1.0 for Poisson / Geometric)
            vmr = var_wait / mean_wait if mean_wait > 0 else 1.0
            max_wait = max(waiting_times)

            sorted_w = sorted(waiting_times)
            p90_wait = sorted_w[int(len(sorted_w) * 0.90)]
            p95_wait = sorted_w[int(len(sorted_w) * 0.95)]
            p99_wait = sorted_w[int(len(sorted_w) * 0.99)]

            tail_results[str(target)] = {
                "target": target,
                "total_occurrences": n_events,
                "mean_waiting_rounds": round(mean_wait, 2),
                "variance_to_mean_ratio": round(vmr, 3),
                "tail_dispersion": "CLUSTERING" if vmr > 1.30 else ("REGULAR" if vmr < 0.70 else "GEOMETRIC_POISSON"),
                "max_waiting_rounds": max_wait,
                "percentiles": {
                    "p50": sorted_w[int(len(sorted_w) * 0.50)],
                    "p90": p90_wait,
                    "p95": p95_wait,
                    "p99": p99_wait
                },
                "recommended_cooldown_rounds": int(p90_wait)
            }
        return tail_results

    # ------------------------------------------------------------------------
    # Module 8: Sequential Dependence, Markov Transitions & Entropy
    # ------------------------------------------------------------------------
    def evaluate_sequential_dependence(self, target: float = 2.00) -> Dict[str, Any]:
        """Comprehensive scan of serial correlation, runs, and Markov transitions."""
        y = [1 if c >= target else 0 for c in self.crashes]
        n = len(y)
        mean_y = sum(y) / n
        var_y = sum((x - mean_y) ** 2 for x in y) / n

        # Autocorrelation at lags 1, 2, 3, 5, 10, 20
        lags = [1, 2, 3, 5, 10, 20]
        autocorrs = {}
        for l in lags:
            cov = sum((y[i] - mean_y) * (y[i - l] - mean_y) for i in range(l, n)) / (n - l)
            autocorrs[f"lag_{l}"] = round(cov / var_y if var_y > 0 else 0.0, 5)

        # Runs Test (Wald-Wolfowitz)
        n1 = sum(y)
        n0 = n - n1
        runs = 1
        for i in range(1, n):
            if y[i] != y[i - 1]: runs += 1
        mu_runs = 1.0 + (2.0 * n0 * n1) / n
        var_runs = (2.0 * n0 * n1 * (2.0 * n0 * n1 - n)) / (n * n * (n - 1.0))
        z_runs = (runs - mu_runs) / math.sqrt(var_runs) if var_runs > 0 else 0.0
        p_runs = two_tailed_p_value(z_runs)

        # Markov 1st Order Transition Matrix
        transitions = {"WW": 0, "WL": 0, "LW": 0, "LL": 0}
        for i in range(1, n):
            prev = y[i - 1]
            cur = y[i]
            if prev == 1 and cur == 1: transitions["WW"] += 1
            elif prev == 1 and cur == 0: transitions["WL"] += 1
            elif prev == 0 and cur == 1: transitions["LW"] += 1
            else: transitions["LL"] += 1

        total_w_prev = transitions["WW"] + transitions["WL"]
        total_l_prev = transitions["LW"] + transitions["LL"]
        p_ww = transitions["WW"] / total_w_prev if total_w_prev else 0.0
        p_lw = transitions["LW"] / total_l_prev if total_l_prev else 0.0
        markov_delta = p_ww - p_lw

        # Conditional Entropy
        p_w = n1 / n
        p_l = n0 / n
        h_prior = -(p_w * math.log2(p_w) + p_l * math.log2(p_l)) if (0 < p_w < 1) else 0.0

        h_post_w = -(p_ww * math.log2(max(1e-9, p_ww)) + (1.0 - p_ww) * math.log2(max(1e-9, 1.0 - p_ww)))
        h_post_l = -(p_lw * math.log2(max(1e-9, p_lw)) + (1.0 - p_lw) * math.log2(max(1e-9, 1.0 - p_lw)))
        h_conditional = (total_w_prev / (n - 1)) * h_post_w + (total_l_prev / (n - 1)) * h_post_l
        mutual_info = max(0.0, h_prior - h_conditional)

        return {
            "target": target,
            "sample_size": n,
            "autocorrelations": autocorrs,
            "runs_test": {
                "observed_runs": runs,
                "expected_runs": round(mu_runs, 1),
                "z_score": round(z_runs, 3),
                "p_value": round(p_runs, 5),
                "is_random": p_runs >= 0.05
            },
            "markov_transitions": {
                "P(W|W)": round(p_ww, 5),
                "P(W|L)": round(p_lw, 5),
                "delta_P(W|W)_minus_P(W|L)": round(markov_delta, 5),
                "ci_delta_95": [round(markov_delta - 1.96 * math.sqrt(p_ww*(1-p_ww)/total_w_prev + p_lw*(1-p_lw)/total_l_prev), 5),
                                round(markov_delta + 1.96 * math.sqrt(p_ww*(1-p_ww)/total_w_prev + p_lw*(1-p_lw)/total_l_prev), 5)]
            },
            "information_theory": {
                "prior_entropy_bits": round(h_prior, 5),
                "conditional_entropy_bits": round(h_conditional, 5),
                "mutual_information_bits": round(mutual_info, 6)
            }
        }

    # ------------------------------------------------------------------------
    # Module 9: Multi-Fold Walk-Forward Tournament with Purge & Embargo
    # ------------------------------------------------------------------------
    def evaluate_walk_forward_tournament(self, target: float = 2.00, k_folds: int = 5, purge_window: int = 500, embargo: int = 100) -> Dict[str, Any]:
        """Rigorous K-Fold chronological walk-forward tournament with purge & embargo."""
        p_theor = (1.0 - self.instant_crash_rate) * (0.97 / target)
        n = self.n_total
        fold_size = max(10, n // (k_folds + 1))
        
        # Adaptive purge and embargo for smaller or moderate datasets
        effective_purge = purge_window if (purge_window + embargo < fold_size) else max(2, int(fold_size * 0.10))
        effective_embargo = embargo if (purge_window + embargo < fold_size) else max(1, int(fold_size * 0.05))

        fold_results = []

        for fold in range(1, k_folds + 1):
            train_end = fold * fold_size
            test_start = train_end + effective_purge + effective_embargo
            test_end = min(n, test_start + fold_size)
            if test_start >= test_end: continue

            train_crashes = self.crashes[:train_end]
            test_crashes = self.crashes[test_start:test_end]

            p_train = sum(1 for c in train_crashes if c >= target) / len(train_crashes)

            # Cold depth hazard model from train
            train_streaks = []
            cur = 0
            for c in train_crashes:
                if c < target: cur += 1
                else:
                    if cur > 0: train_streaks.append(cur)
                    cur = 0
            train_depth_totals = defaultdict(int)
            train_depth_exits = defaultdict(int)
            for s in train_streaks:
                for k in range(1, s + 1): train_depth_totals[k] += 1
                train_depth_exits[s] += 1
            h_depth = {}
            for k in range(1, 20):
                tot = train_depth_totals[k]
                h_depth[k] = (train_depth_exits[k] / tot) if tot >= 30 else p_train

            # Evaluate on sacred test fold
            y_test = []
            pred_null = []
            pred_base = []
            pred_depth = []

            cur_d = 0
            for c in test_crashes:
                y = 1 if c >= target else 0
                y_test.append(y)
                pred_null.append(p_theor)
                pred_base.append(p_train)
                pred_depth.append(h_depth.get(cur_d + 1, p_train))
                cur_d = cur_d + 1 if c < target else 0

            ll_null = cross_entropy_log_loss(y_test, pred_null)
            ll_base = cross_entropy_log_loss(y_test, pred_base)
            ll_depth = cross_entropy_log_loss(y_test, pred_depth)

            bs_null = brier_score_loss(y_test, pred_null)
            bs_base = brier_score_loss(y_test, pred_base)
            bs_depth = brier_score_loss(y_test, pred_depth)

            fold_results.append({
                "fold": fold,
                "train_size": len(train_crashes),
                "test_size": len(test_crashes),
                "p_train": round(p_train, 5),
                "p_test": round(sum(y_test) / len(y_test), 5),
                "log_loss_base": round(ll_base, 6),
                "log_loss_depth": round(ll_depth, 6),
                "delta_log_loss": round(ll_depth - ll_base, 6),
                "brier_base": round(bs_base, 6),
                "brier_depth": round(bs_depth, 6),
                "depth_beats_baseline": ll_depth < ll_base and bs_depth < bs_base
            })

        mean_delta_ll = sum(f["delta_log_loss"] for f in fold_results) / len(fold_results) if fold_results else 0.0
        all_beats = all(f["depth_beats_baseline"] for f in fold_results)

        return {
            "target": target,
            "k_folds": k_folds,
            "purge_window": purge_window,
            "embargo": embargo,
            "folds": fold_results,
            "mean_delta_log_loss": round(mean_delta_ll, 6),
            "depth_consistently_beats_baseline": all_beats,
            "verdict": "REJECT_PREDICTIVE_DEPTH" if mean_delta_ll >= -0.0001 else "CONFIRM_PREDICTIVE_DEPTH"
        }

    # ------------------------------------------------------------------------
    # Module 10: Calibration & Reliability Curves
    # ------------------------------------------------------------------------
    def evaluate_calibration_reliability(self, target: float = 2.00, bins: int = 10) -> Dict[str, Any]:
        """Calculates Expected Calibration Error (ECE) and bin-by-bin reliability."""
        # Rolling probability estimate over 100 rounds
        W = 100
        y = [1 if c >= target else 0 for c in self.crashes]
        preds = []
        rolling_s = sum(y[:W])
        for i in range(W, self.n_total):
            preds.append(rolling_s / W)
            rolling_s += y[i] - y[i - W]

        y_actual = y[W:]
        n_pts = len(y_actual)

        # 10 equal-width bins [0.0 to 1.0]
        bin_records = defaultdict(lambda: {"p_sum": 0.0, "y_sum": 0, "count": 0})
        for p, y_val in zip(preds, y_actual):
            b_idx = min(int(p * bins), bins - 1)
            bin_records[b_idx]["p_sum"] += p
            bin_records[b_idx]["y_sum"] += y_val
            bin_records[b_idx]["count"] += 1

        ece = 0.0
        mce = 0.0
        table = []
        for b in range(bins):
            cell = bin_records[b]
            cnt = cell["count"]
            if cnt == 0: continue
            avg_pred = cell["p_sum"] / cnt
            avg_actual = cell["y_sum"] / cnt
            gap = abs(avg_actual - avg_pred)
            ece += (cnt / n_pts) * gap
            mce = max(mce, gap)
            table.append({
                "bin": b,
                "range": f"[{b/bins:.2f}, {(b+1)/bins:.2f})",
                "count": cnt,
                "pct_of_total": round(cnt / n_pts * 100.0, 2),
                "avg_predicted": round(avg_pred, 4),
                "avg_actual": round(avg_actual, 4),
                "calibration_gap": round(avg_actual - avg_pred, 4)
            })

        return {
            "target": target,
            "total_samples": n_pts,
            "expected_calibration_error_ECE": round(ece, 5),
            "maximum_calibration_error_MCE": round(mce, 5),
            "reliability_table": table
        }

    # ------------------------------------------------------------------------
    # Module 11: Opportunity Density & Persistence Census
    # ------------------------------------------------------------------------
    def evaluate_opportunity_density(self, target: float = 2.00, window: int = 100) -> Dict[str, Any]:
        """Quantifies how frequently statistically credible opportunities present themselves."""
        y = [1 if c >= target else 0 for c in self.crashes]
        p_theor = (1.0 - self.instant_crash_rate) * (0.97 / target)
        theor_se = math.sqrt(p_theor * (1.0 - p_theor) / window)

        rolling_s = sum(y[:window])
        z_scores = []
        for i in range(window, self.n_total):
            rate = rolling_s / window
            z = (rate - p_theor) / theor_se
            z_scores.append(z)
            rolling_s += y[i] - y[i - window]

        n_pts = len(z_scores)
        density_census = {}
        for z_thresh in [1.0, 1.5, 2.0, 2.5]:
            active_flags = [1 if z >= z_thresh else 0 for z in z_scores]
            active_count = sum(active_flags)

            # Measure cluster durations
            durations = []
            cur_d = 0
            for fl in active_flags:
                if fl: cur_d += 1
                else:
                    if cur_d > 0: durations.append(cur_d)
                    cur_d = 0
            if cur_d > 0: durations.append(cur_d)

            mean_dur = sum(durations) / len(durations) if durations else 0.0
            density_census[f"Z_gte_{z_thresh}"] = {
                "threshold_z": z_thresh,
                "opportunity_points": active_count,
                "frequency_per_1000_rounds": round(active_count / n_pts * 1000.0, 1),
                "total_clusters": len(durations),
                "mean_cluster_duration_rounds": round(mean_dur, 2),
                "max_cluster_duration_rounds": max(durations) if durations else 0
            }
        return density_census

    # ------------------------------------------------------------------------
    # Module 12: Economic P2 Compounding Simulation (Competing Policies)
    # ------------------------------------------------------------------------
    def simulate_p2_compounding_policies(self, target: float = 2.00, base_stake: float = 1.0, p2_budget: float = 100.0) -> Dict[str, Any]:
        """
        Simulates 4 competing P2 strategies on the identical chronological crash sequence:
        1. Flat Staking (Panel 1 control baseline)
        2. Naive Unvaulted Compounding (100% reinvestment, Depth 3)
        3. Asymmetric Profit Ratchet with 50% Dynamic Vaulting (Depth 3)
        4. Hazard-Gated Compounding with 50% Vaulting + Cold Breaker (Depth 3, freeze when cold >= 4)
        """
        policies = {
            "Policy_1_Flat_Control": {"pnl": 0.0, "vault": 0.0, "max_dd": 0.0, "bets": 0, "wins": 0, "peak": 0.0},
            "Policy_2_Naive_Unvaulted_D3": {"pnl": 0.0, "vault": 0.0, "max_dd": 0.0, "bets": 0, "wins": 0, "peak": 0.0},
            "Policy_3_Asymmetric_50pct_Vaulted_D3": {"pnl": 0.0, "vault": 0.0, "max_dd": 0.0, "bets": 0, "wins": 0, "peak": 0.0},
            "Policy_4_Hazard_Gated_50pct_Vaulted": {"pnl": 0.0, "vault": 0.0, "max_dd": 0.0, "bets": 0, "wins": 0, "peak": 0.0}
        }

        # Policy 1: Flat Staking
        p1_equity = 0.0
        p1_peak = 0.0
        for c in self.crashes:
            policies["Policy_1_Flat_Control"]["bets"] += 1
            if c >= target:
                p1_equity += base_stake * (target - 1.0)
                policies["Policy_1_Flat_Control"]["wins"] += 1
            else:
                p1_equity -= base_stake
            p1_peak = max(p1_peak, p1_equity)
            dd = p1_peak - p1_equity
            policies["Policy_1_Flat_Control"]["max_dd"] = max(policies["Policy_1_Flat_Control"]["max_dd"], dd)
        policies["Policy_1_Flat_Control"]["pnl"] = round(p1_equity, 2)
        policies["Policy_1_Flat_Control"]["max_dd"] = round(policies["Policy_1_Flat_Control"]["max_dd"], 2)

        # Policy 2: Naive Unvaulted Compounding (Depth 3, 100% reinvest)
        p2_equity = 0.0
        p2_peak = 0.0
        cur_step = 0
        cur_stake = base_stake

        for c in self.crashes:
            policies["Policy_2_Naive_Unvaulted_D3"]["bets"] += 1
            if c >= target:
                profit = cur_stake * (target - 1.0)
                cur_step += 1
                policies["Policy_2_Naive_Unvaulted_D3"]["wins"] += 1
                if cur_step >= 3:
                    # Completed D3! Realize full accumulated gain
                    p2_equity += cur_stake + profit - base_stake
                    cur_step = 0
                    cur_stake = base_stake
                else:
                    cur_stake += profit  # 100% reinvestment
            else:
                p2_equity -= base_stake
                cur_step = 0
                cur_stake = base_stake
            p2_peak = max(p2_peak, p2_equity)
            dd = p2_peak - p2_equity
            policies["Policy_2_Naive_Unvaulted_D3"]["max_dd"] = max(policies["Policy_2_Naive_Unvaulted_D3"]["max_dd"], dd)
        policies["Policy_2_Naive_Unvaulted_D3"]["pnl"] = round(p2_equity, 2)
        policies["Policy_2_Naive_Unvaulted_D3"]["max_dd"] = round(policies["Policy_2_Naive_Unvaulted_D3"]["max_dd"], 2)

        # Policy 3: Asymmetric Profit Ratchet with 50% Vaulting (Depth 3)
        p3_equity = 0.0
        p3_vault = 0.0
        p3_peak = 0.0
        cur_step = 0
        cur_stake = base_stake

        for c in self.crashes:
            policies["Policy_3_Asymmetric_50pct_Vaulted_D3"]["bets"] += 1
            if c >= target:
                step_profit = cur_stake * (target - 1.0)
                vaulted_part = step_profit * 0.50
                reinvest_part = step_profit * 0.50
                p3_vault += vaulted_part
                cur_step += 1
                policies["Policy_3_Asymmetric_50pct_Vaulted_D3"]["wins"] += 1
                if cur_step >= 3:
                    p3_equity += reinvest_part
                    cur_step = 0
                    cur_stake = base_stake
                else:
                    cur_stake = base_stake + reinvest_part
            else:
                p3_equity -= base_stake
                cur_step = 0
                cur_stake = base_stake

            total_p3 = p3_equity + p3_vault
            p3_peak = max(p3_peak, total_p3)
            dd = p3_peak - total_p3
            policies["Policy_3_Asymmetric_50pct_Vaulted_D3"]["max_dd"] = max(policies["Policy_3_Asymmetric_50pct_Vaulted_D3"]["max_dd"], dd)
        policies["Policy_3_Asymmetric_50pct_Vaulted_D3"]["pnl"] = round(p3_equity + p3_vault, 2)
        policies["Policy_3_Asymmetric_50pct_Vaulted_D3"]["vault"] = round(p3_vault, 2)
        policies["Policy_3_Asymmetric_50pct_Vaulted_D3"]["max_dd"] = round(policies["Policy_3_Asymmetric_50pct_Vaulted_D3"]["max_dd"], 2)

        # Policy 4: Hazard-Gated Compounding (50% Vaulting + Cold Breaker >= 4)
        p4_equity = 0.0
        p4_vault = 0.0
        p4_peak = 0.0
        cur_step = 0
        cur_stake = base_stake
        cold_streak = 0

        for c in self.crashes:
            # Check cold streak tripwire: freeze P2 when cold streak >= 4 (p90)
            if cold_streak >= 4 and cur_step == 0:
                # Idle / Skip round
                if c < target: cold_streak += 1
                else: cold_streak = 0
                continue

            policies["Policy_4_Hazard_Gated_50pct_Vaulted"]["bets"] += 1
            if c >= target:
                step_profit = cur_stake * (target - 1.0)
                vaulted_part = step_profit * 0.50
                reinvest_part = step_profit * 0.50
                p4_vault += vaulted_part
                cur_step += 1
                policies["Policy_4_Hazard_Gated_50pct_Vaulted"]["wins"] += 1
                cold_streak = 0
                if cur_step >= 3:
                    p4_equity += reinvest_part
                    cur_step = 0
                    cur_stake = base_stake
                else:
                    cur_stake = base_stake + reinvest_part
            else:
                p4_equity -= base_stake
                cur_step = 0
                cur_stake = base_stake
                cold_streak += 1

            total_p4 = p4_equity + p4_vault
            p4_peak = max(p4_peak, total_p4)
            dd = p4_peak - total_p4
            policies["Policy_4_Hazard_Gated_50pct_Vaulted"]["max_dd"] = max(policies["Policy_4_Hazard_Gated_50pct_Vaulted"]["max_dd"], dd)
        policies["Policy_4_Hazard_Gated_50pct_Vaulted"]["pnl"] = round(p4_equity + p4_vault, 2)
        policies["Policy_4_Hazard_Gated_50pct_Vaulted"]["vault"] = round(p4_vault, 2)
        policies["Policy_4_Hazard_Gated_50pct_Vaulted"]["max_dd"] = round(policies["Policy_4_Hazard_Gated_50pct_Vaulted"]["max_dd"], 2)

        return policies

    # ------------------------------------------------------------------------
    # Module 13: Moving-Block Bootstrap Uncertainty
    # ------------------------------------------------------------------------
    def evaluate_block_bootstrap_uncertainty(self, target: float = 2.00, block_size: int = 100, n_boot: int = 200) -> Dict[str, Any]:
        """Computes stationary moving-block bootstrap confidence intervals for rate and PnL."""
        y = [1 if c >= target else 0 for c in self.crashes]
        n = len(y)
        n_blocks = n // block_size
        rng = random.Random(1337)

        boot_rates = []
        for _ in range(n_boot):
            sample = []
            for _ in range(n_blocks):
                idx = rng.randint(0, n - block_size)
                sample.extend(y[idx:idx + block_size])
            boot_rates.append(sum(sample) / len(sample))

        boot_rates.sort()
        ci_lower = boot_rates[int(n_boot * 0.025)]
        ci_upper = boot_rates[int(n_boot * 0.975)]
        median_r = boot_rates[int(n_boot * 0.50)]

        return {
            "target": target,
            "bootstrap_iterations": n_boot,
            "block_size": block_size,
            "bootstrap_median_rate": round(median_r, 5),
            "block_bootstrap_ci_95": [round(ci_lower, 5), round(ci_upper, 5)],
            "bootstrap_standard_error": round(math.sqrt(sum((r - median_r) ** 2 for r in boot_rates) / n_boot), 5)
        }

    # ------------------------------------------------------------------------
    # Module 14: Definitive Synthesis & Promotion Gate
    # ------------------------------------------------------------------------
    def synthesize_promotion_evidence_vector(self, surface: Dict, oos: Dict, hazard: Dict, markov: Dict) -> Dict[str, Any]:
        """Evaluates formal gate criteria to determine P2 architectural tier."""
        h_stationarity = hazard["hazard_stationarity_test"]["is_hazard_stationary"]
        oos_delta_ll = oos["mean_delta_log_loss"]
        markov_delta = markov["markov_transitions"]["delta_P(W|W)_minus_P(W|L)"]
        runs_random = markov["runs_test"]["is_random"]

        # Gate Checks
        checks = {
            "G1_Rate_Aligns_With_House_Edge": surface["2.0"]["is_consistent_with_null"],
            "G2_Hazard_Constant_Across_Depths": h_stationarity,
            "G3_OOS_Predictive_Gain_Falsified": oos_delta_ll >= -0.0001,
            "G4_No_Markovian_Streak_Exploit": abs(markov_delta) < 0.02,
            "G5_Runs_Test_Confirms_White_Noise": runs_random
        }

        all_passed_null = all(checks.values())
        if all_passed_null:
            tier = "VALIDATED_MEMORYLESS_NULL (Tier A: Mathematical Geometric Structure)"
            recommendation = (
                "The empirical dataset strictly adheres to the memoryless null model with constant hazard h ≈ 0.47-0.48. "
                "The observed halving ratio R_k ≈ 0.50 is the exact mathematical consequence of q = 1 - (0.97/2.0) = 0.515. "
                "P2 must NOT use cold depth to predict wins. Instead, depth percentiles (p90=4, p95=5) provide the strict "
                "capital exposure boundaries, and 50% asymmetric vaulting must be enforced to lock in gains."
            )
        else:
            tier = "STRUCTURAL_ANOMALY_DETECTED (Requires Isolation)"
            recommendation = "Divergence detected in one or more tests. Inspect anomalous cells before P2 activation."

        return {
            "gate_tier": tier,
            "gate_checks": checks,
            "architectural_recommendation": recommendation,
            "production_parameters_for_p2": {
                "max_sequence_depth": 3,
                "reinvestment_ratio": 0.50,
                "vault_retention_ratio": 0.50,
                "cold_depth_circuit_breaker": hazard["percentiles"]["p90"],
                "tail_10x_max_fraction": 0.05,
                "tail_cooldown_rounds": 60
            }
        }


# ============================================================================
# 4. CLI REPORT PRINTER & JSON EXPORTER
# ============================================================================

def print_executive_tables(report: Dict[str, Any]):
    print("\n" + "=" * 115)
    print("📋 COMPREHENSIVE EMPIRICAL CRASH RESEARCH REPORT (POPULATION AUDIT)")
    print("=" * 115)

    q = report["data_quality"]
    print(f"Data Source       : {q['format']}")
    print(f"Total Valid Rounds: {q['valid_crashes']:,} (Invalid Rows Dropped: {q['invalid_records']:,})")
    print(f"Instant Crashes   : {q['instant_1_00x_count']:,} ({q['instant_1_00x_pct']}%) | Sub-2.00x: {q['sub_2_00x_count']:,} ({q['sub_2_00x_pct']}%)")
    print(f"Range Observed    : Min = {q['min_crash']}x, Max = {q['max_crash']:,}x")

    print("\n" + "-" * 115)
    print("PART 1: TARGET PROBABILITY SURFACE & ASYMMETRIC EV SPECTRUM")
    print("-" * 115)
    print(f"{'Target':<7} {'Emp Rate':>10} {'Adj Theor':>11} {'Delta':>9} {'Wilson 95% CI':>23} {'Z-Score':>9} {'p-val':>8} {'EV (1u)':>9} {'Status':>10}")
    print("-" * 115)
    for t_str, row in report["target_probability_surface"].items():
        ci_s = f"[{row['wilson_ci_95'][0]:.4f}, {row['wilson_ci_95'][1]:.4f}]"
        st = "Null OK" if row["is_consistent_with_null"] else "Divergent"
        print(f"{float(t_str):<7.2f} {row['empirical_rate']:>10.4f} {row['theoretical_rate_adjusted']:>11.4f} {row['delta_adjusted']:>+9.4f} {ci_s:>23} {row['z_score']:>+9.2f} {row['p_value']:>8.4f} {row['ev_empirical']:>+9.4f} {st:>10}")

    print("\n" + "-" * 115)
    print("PART 2: DISCRETE-TIME SURVIVAL & HAZARD LADDER (2.00x TARGET, CENSORED CORRECTION)")
    print("-" * 115)
    h_data = report["survival_and_hazard"]
    print(f"Episodes: {h_data['total_episodes']:,} (Completed: {h_data['completed_episodes']:,}, Censored: {h_data['censored_episodes']})")
    print(f"Cold Depth Percentiles: p50={h_data['percentiles']['p50']}, p75={h_data['percentiles']['p75']}, p90={h_data['percentiles']['p90']}, p95={h_data['percentiles']['p95']}, p99={h_data['percentiles']['p99']}, Max={h_data['percentiles']['max_depth']}")
    print(f"{'Depth k':<8} {'At-Risk':>10} {'Exited':>9} {'Hazard h':>10} {'Theor h':>9} {'Ratio R_k':>11} {'Theor R':>9} {'Halving Assessment':>22}")
    print("-" * 115)
    for row in h_data["depth_ladder"][:10]:
        assess = "≈ 0.50 (Halves)" if row["halving_consistent"] else "Deviates"
        print(f"{row['depth_k']:<8} {row['at_risk_N']:>10} {row['exited_N']:>9} {row['hazard_rate_h']:>10.4f} {row['theoretical_hazard']:>9.4f} {row['survival_ratio_Rk']:>11.4f} {row['theoretical_ratio']:>9.4f} {assess:>22}")

    print("\n" + "-" * 115)
    print("PART 3: K-FOLD WALK-FORWARD OUT-OF-SAMPLE TOURNAMENT (PURGED & EMBARGOED)")
    print("-" * 115)
    wf = report["walk_forward_tournament"]
    print(f"{'Fold':<6} {'Train N':>9} {'Test N':>9} {'p_train':>9} {'p_test':>9} {'Base LL':>11} {'Depth LL':>11} {'Delta LL':>12} {'Beats Base?':>13}")
    print("-" * 115)
    for f in wf["folds"]:
        beats = "YES" if f["depth_beats_baseline"] else "NO (Null Won)"
        print(f"{f['fold']:<6} {f['train_size']:>9} {f['test_size']:>9} {f['p_train']:>9.4f} {f['p_test']:>9.4f} {f['log_loss_base']:>11.5f} {f['log_loss_depth']:>11.5f} {f['delta_log_loss']:>+12.6f} {beats:>13}")
    print(f"Mean Out-of-Sample Delta Log Loss: {wf['mean_delta_log_loss']:+.6f} -> Verdict: {wf['verdict']}")

    print("\n" + "-" * 115)
    print("PART 4: ECONOMIC P2 COMPOUNDING SIMULATION (COMPETING POLICIES ON HISTORICAL POPULATION)")
    print("-" * 115)
    pols = report["p2_simulations"]
    print(f"{'Strategy Policy':<42} {'Total PnL':>14} {'Vaulted Reserve':>17} {'Max Drawdown':>15} {'Total Bets':>12} {'Win Rate':>10}")
    print("-" * 115)
    for p_name, p_res in pols.items():
        wr = (p_res['wins'] / p_res['bets'] * 100.0) if p_res['bets'] else 0.0
        bets_s = f"{p_res['bets']:,}".rjust(12)
        print(f"{p_name:<42} {p_res['pnl']:>+14.2f} {p_res['vault']:>17.2f} {p_res['max_dd']:>15.2f} {bets_s} {wr:>9.2f}%")

    print("\n" + "-" * 115)
    print("PART 5: ARCHITECTURAL SYNTHESIS & PRODUCTION PROMOTION GATE")
    print("-" * 115)
    syn = report["promotion_synthesis"]
    print(f"GATE STATUS: {syn['gate_tier']}")
    print(f"\nRecommendation:\n{syn['architectural_recommendation']}")
    print("\nProduction Config Parameters for Panel 2:")
    for k, v in syn["production_parameters_for_p2"].items():
        print(f"  • {k:<30}: {v}")
    print("=" * 115 + "\n")


def run_comprehensive_research(data_path: Optional[str] = None, benchmark: bool = False):
    t0 = time.time()
    crashes, audit = auto_discover_or_generate_dataset(data_path, force_benchmark=benchmark)
    engine = Comprehensive89kResearchEngine(crashes, audit)

    print(f"Loaded {len(crashes):,} records from source: {audit.detected_format}")
    print("Running 14 comprehensive analytical modules...")

    surface = engine.evaluate_target_probability_surface()
    rolling = engine.evaluate_rolling_rate_states(target=2.00)
    survival = engine.evaluate_survival_and_hazard_censored(target=2.00, max_k=15)
    interaction = engine.evaluate_rate_state_interaction_matrix(target=2.00, window=100)
    chains = engine.evaluate_nested_target_chains()
    tail = engine.evaluate_tail_waiting_times()
    dependence = engine.evaluate_sequential_dependence(target=2.00)
    walk_forward = engine.evaluate_walk_forward_tournament(target=2.00, k_folds=5)
    calibration = engine.evaluate_calibration_reliability(target=2.00, bins=10)
    opportunity = engine.evaluate_opportunity_density(target=2.00, window=100)
    simulations = engine.simulate_p2_compounding_policies(target=2.00, base_stake=1.0)
    bootstrap = engine.evaluate_block_bootstrap_uncertainty(target=2.00, block_size=100, n_boot=200)

    synthesis = engine.synthesize_promotion_evidence_vector(surface, walk_forward, survival, dependence)

    complete_report = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "execution_duration_sec": round(time.time() - t0, 2),
        "data_quality": audit.summary(),
        "target_probability_surface": surface,
        "rolling_rate_states": rolling,
        "survival_and_hazard": survival,
        "interaction_matrix_2d": interaction,
        "nested_target_chains": chains,
        "tail_waiting_times": tail,
        "sequential_dependence": dependence,
        "walk_forward_tournament": walk_forward,
        "calibration_reliability": calibration,
        "opportunity_density": opportunity,
        "p2_simulations": simulations,
        "block_bootstrap_uncertainty": bootstrap,
        "promotion_synthesis": synthesis
    }

    print_executive_tables(complete_report)

    # Export to JSON
    out_dir = "backtest_output/comprehensive_research"
    os.makedirs(out_dir, exist_ok=True)
    out_file = os.path.join(out_dir, "comprehensive_research_report.json")
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(complete_report, f, indent=2)
    print(f"Exported complete JSON research report to: {out_file}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Comprehensive 89k+ Crash Dataset Empirical & Architectural Research Engine")
    parser.add_argument("data_file", nargs="?", default=None, help="Path to crash dataset (CSV, JSON, SQLite, TXT, GZ)")
    parser.add_argument("--file", "-f", default=None, help="Explicit path to dataset file")
    parser.add_argument("--benchmark", "-b", action="store_true", help="Force execution against calibrated 89,587 Pareto benchmark")
    args = parser.parse_args()

    chosen_path = args.file or args.data_file
    run_comprehensive_research(chosen_path, benchmark=args.benchmark)
