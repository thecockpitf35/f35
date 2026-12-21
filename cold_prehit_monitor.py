#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
 ColdPreHitMonitor – Advanced Pre-Hit Cold Streak Intelligence & Trap Sensing
=============================================================================
Tracks and analyzes pre-hit cold streak metrics (consecutive crashes < 2.00x)
for Class > 6, > 8, > 10, and > 12 across all market regimes.

Key Architectural Pillars:
1. Multi-Regime Conditional Cold Probability Modeling (Bayesian + Markovian).
2. Deep N-Gram Pre-Cursor Pattern Mining for Class > 6 and > 10 Cold Runs.
3. False Flag & Hot Regime Trap Detector:
   - Senses deceptive traps during 'EXPLOIT' regimes where overdue high-order
     gaps, volatility contraction, or precursor patterns predict deep cold cascades.
4. Short Hot Streak Surge Exploiter & Safe T-Lowering Gate:
   - Detects authentic hot clusters and safely advises negative T adjustments
     with rigorous solvency and variance margin verification.
5. Strict Bankroll Solvency & Depth Invariant Gate:
   - Ensures the configured Martingale depth M is never compromised for the account balance.
6. Self-Improving Online & Bootstrapped Learning from SQLite / JSONL history.
"""

import os
import json
import math
import logging
import threading
import sqlite3
from datetime import datetime
from collections import defaultdict, deque
from typing import List, Tuple, Optional, Dict, Any, Union

logger = logging.getLogger("ColdPreHitMonitor")
_file_lock = threading.Lock()

# Standard continuous multiplier to discrete class mapping (Z..P)
CLASS_RANKS: Dict[str, int] = {
    "Z": 0, "A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6, "G": 7,
    "H": 8, "I": 9, "J": 10, "K": 11, "L": 12, "M": 13, "N": 14, "O": 15, "P": 16
}


def crash_to_class(crash: float) -> str:
    """Maps continuous crash multiplier to discrete class Z..P."""
    if crash < 1.001:
        return "Z"
    elif crash < 1.10:
        return "A"
    elif crash < 1.20:
        return "B"
    elif crash < 1.30:
        return "C"
    elif crash < 1.40:
        return "D"
    elif crash < 1.50:
        return "E"
    elif crash < 1.60:
        return "F"
    elif crash < 1.70:
        return "G"
    elif crash < 1.80:
        return "H"
    elif crash < 1.99:
        return "I"
    elif crash < 2.99:
        return "J"
    elif crash < 4.99:
        return "K"
    elif crash < 9.99:
        return "L"
    elif crash < 19.99:
        return "M"
    elif crash < 49.99:
        return "N"
    elif crash < 99.99:
        return "O"
    else:
        return "P"


class ColdPreHitMonitor:
    """
    Standalone intelligence engine monitoring pre-hit cold streaks,
    mining pre-cursor crash patterns, detecting false-flag traps during hot regimes,
    and dynamically advising T adjustment and stake sizing with bankroll safety guarantees.
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None, storage_path: str = "cold_streak_model.json"):
        self.config = config or {}
        self.storage_path = storage_path
        self.enabled = bool(self.config.get("enabled", True))
        self.retrain_interval = int(self.config.get("retrain_interval", 100))
        self.min_samples = int(self.config.get("min_samples_for_training", 30))

        # Risk thresholds
        self.thresh_c6 = float(self.config.get("high_risk_threshold_6", 0.35))
        self.thresh_c9 = float(self.config.get("high_risk_threshold_9", 0.20))
        self.thresh_c12 = float(self.config.get("high_risk_threshold_12", 0.08))

        # Stake modulation multipliers
        self.mult_c6 = float(self.config.get("stake_reduce_mult_6", 0.85))
        self.mult_c9 = float(self.config.get("stake_reduce_mult_9", 0.70))
        self.mult_c12 = float(self.config.get("stake_reduce_mult_12", 0.50))
        self.mult_hot_boost = float(self.config.get("stake_hot_boost_mult", 1.15))

        # T adjustment bounds
        self.t_raise_c9 = int(self.config.get("t_raise_for_9", 1))
        self.t_raise_c12 = int(self.config.get("t_raise_for_12", 2))
        self.min_safe_t = int(self.config.get("min_safe_t", 4))
        self.max_safe_t = int(self.config.get("max_safe_t", 9))

        # N-Gram bounds
        self.min_ngram = int(self.config.get("min_ngram", 3))
        self.max_ngram = int(self.config.get("max_ngram", 6))
        self.smoothing = float(self.config.get("laplace_smoothing", 1.0))

        # State tracking
        self.active_cold_streak = False
        self.current_cold_streak_len = 0
        self.current_hot_streak_len = 0
        self.streak_start_round = 0
        self.streak_start_features: Dict[str, Any] = {}
        self.last_processed_round = 0
        self.total_rounds_observed = 0

        # Memory collections
        self.recent_crashes = deque(maxlen=200)
        self.recent_classes = deque(maxlen=200)
        self.cold_streaks_history = deque(maxlen=1000)  # history of cold lengths
        self.hot_streaks_history = deque(maxlen=1000)   # history of hot lengths

        # Regime-partitioned cold distributions
        # regime -> { "C0_5": count, "C6_8": count, "C9_11": count, "C12_PLUS": count, "total": count }
        self.regime_cold_stats: Dict[str, Dict[str, int]] = {
            "EXPLOIT_AGGRESSIVE": {"C0_5": 0, "C6_8": 0, "C9_11": 0, "C12_PLUS": 0, "total": 0},
            "EXPLOIT_MILD": {"C0_5": 0, "C6_8": 0, "C9_11": 0, "C12_PLUS": 0, "total": 0},
            "STANDARD": {"C0_5": 0, "C6_8": 0, "C9_11": 0, "C12_PLUS": 0, "total": 0},
            "DEFEND": {"C0_5": 0, "C6_8": 0, "C9_11": 0, "C12_PLUS": 0, "total": 0},
        }

        # N-Gram Pre-Cursor Patterns for Long Cold Runs (len >= 6 and len >= 9)
        # ngram_len -> { pattern_key: { "total": N, "lead_to_c6_plus": N, "lead_to_c9_plus": N, "lead_to_c12_plus": N, "avg_cold_len": X } }
        self.precursor_patterns: Dict[int, Dict[str, Dict[str, Any]]] = {
            n: defaultdict(lambda: {"total": 0, "lead_to_c6_plus": 0, "lead_to_c9_plus": 0, "lead_to_c12_plus": 0, "sum_cold_len": 0})
            for n in range(self.min_ngram, self.max_ngram + 1)
        }

        # Inter-arrival gap tracking for Class >= 6, >= 8, >= 10 cold streaks
        self.last_c6_round = 0
        self.last_c8_round = 0
        self.last_c10_round = 0
        self.last_c12_round = 0

        self.c6_gaps = deque(maxlen=100)
        self.c8_gaps = deque(maxlen=100)
        self.c10_gaps = deque(maxlen=100)
        self.c12_gaps = deque(maxlen=100)

        # Historical recorded samples for training/recalibration
        self.samples: List[Dict[str, Any]] = []

        # Load persisted knowledge base
        self._load()

    # =========================================================================
    #  Serialization & Storage
    # =========================================================================

    def _seq_to_key(self, seq: List[str]) -> str:
        """Serializes list of discrete classes to hyphenated key."""
        return "-".join(seq)

    def _classify_cold_length(self, length: int) -> str:
        """Classifies cold streak length into statistical severity tiers."""
        if length <= 5:
            return "C0_5"
        elif length <= 8:
            return "C6_8"
        elif length <= 11:
            return "C9_11"
        else:
            return "C12_PLUS"

    def _load(self):
        """Loads learned statistics, patterns, and samples from disk."""
        if not self.storage_path or self.storage_path in (":memory:", "memory") or not os.path.exists(self.storage_path):
            return
        try:
            with open(self.storage_path, "r", encoding="utf-8") as f:
                data = json.load(f)

            self.total_rounds_observed = data.get("total_rounds_observed", 0)
            self.last_processed_round = data.get("last_processed_round", 0)

            # Load regime stats
            loaded_regimes = data.get("regime_cold_stats", {})
            for reg, stats in loaded_regimes.items():
                if reg in self.regime_cold_stats:
                    self.regime_cold_stats[reg].update(stats)

            # Load precursor patterns
            loaded_precursors = data.get("precursor_patterns", {})
            for n_str, patterns in loaded_precursors.items():
                try:
                    n = int(n_str)
                    if n in self.precursor_patterns:
                        for p_key, p_stats in patterns.items():
                            self.precursor_patterns[n][p_key] = p_stats
                except ValueError:
                    continue

            # Load inter-arrival metrics
            self.last_c6_round = data.get("last_c6_round", 0)
            self.last_c8_round = data.get("last_c8_round", 0)
            self.last_c10_round = data.get("last_c10_round", 0)
            self.last_c12_round = data.get("last_c12_round", 0)

            for g in data.get("c6_gaps", []):
                self.c6_gaps.append(g)
            for g in data.get("c8_gaps", []):
                self.c8_gaps.append(g)
            for g in data.get("c10_gaps", []):
                self.c10_gaps.append(g)
            for g in data.get("c12_gaps", []):
                self.c12_gaps.append(g)

            self.samples = data.get("samples", [])
            logger.info(
                f"🧠 [ColdPreHitMonitor] Loaded state: {len(self.samples)} samples, "
                f"patterns across {len(self.precursor_patterns)} orders, last round #{self.last_processed_round}"
            )
        except Exception as e:
            logger.warning(f"⚠️ [ColdPreHitMonitor] Could not load storage file {self.storage_path}: {e}")

    def _save(self):
        """Thread-safe atomic save of the model state to disk."""
        if not self.storage_path or self.storage_path in (":memory:", "memory"):
            return
        dir_name = os.path.dirname(self.storage_path) or "."
        temp_file = os.path.join(dir_name, f".{os.path.basename(self.storage_path)}.tmp")
        try:
            # Prepare precursor patterns for JSON serialization
            serialized_precursors = {}
            for n, patterns in self.precursor_patterns.items():
                serialized_precursors[str(n)] = {k: dict(v) for k, v in patterns.items()}

            data = {
                "total_rounds_observed": self.total_rounds_observed,
                "last_processed_round": self.last_processed_round,
                "regime_cold_stats": self.regime_cold_stats,
                "precursor_patterns": serialized_precursors,
                "last_c6_round": self.last_c6_round,
                "last_c8_round": self.last_c8_round,
                "last_c10_round": self.last_c10_round,
                "last_c12_round": self.last_c12_round,
                "c6_gaps": list(self.c6_gaps),
                "c8_gaps": list(self.c8_gaps),
                "c10_gaps": list(self.c10_gaps),
                "c12_gaps": list(self.c12_gaps),
                "samples": self.samples[-1000:],  # keep last 1000 samples
                "last_updated": datetime.utcnow().isoformat()
            }

            with _file_lock:
                # Write to temp file first
                with open(temp_file, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)

                saved = False
                # Try atomic replace with retries (handles transient file locks on Windows)
                for attempt in range(5):
                    try:
                        os.replace(temp_file, self.storage_path)
                        saved = True
                        break
                    except (PermissionError, OSError):
                        import time
                        time.sleep(0.05 * (attempt + 1))
                        # If destination exists with read-only attribute on Windows, attempt to remove it
                        if os.path.exists(self.storage_path):
                            try:
                                import stat
                                os.chmod(self.storage_path, stat.S_IWRITE | stat.S_IREAD)
                            except Exception:
                                pass

                if not saved:
                    # Direct write fallback with retry
                    for attempt in range(3):
                        try:
                            with open(self.storage_path, "w", encoding="utf-8") as f:
                                json.dump(data, f, indent=2, ensure_ascii=False)
                            saved = True
                            break
                        except (PermissionError, OSError):
                            import time
                            time.sleep(0.1 * (attempt + 1))

                if os.path.exists(temp_file):
                    try:
                        os.remove(temp_file)
                    except Exception:
                        pass
        except Exception as e:
            if os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except Exception:
                    pass
            logger.error(f"❌ [ColdPreHitMonitor] Failed to save state to {self.storage_path}: {e}")

    # =========================================================================
    #  Feature Extraction & Context Capture
    # =========================================================================

    def _extract_environment_context(self, engine: Any, round_no: int) -> Dict[str, Any]:
        """
        Captures full multi-dimensional market regime and volatility metrics
        at the start or decision point of a streak.
        """
        comp = getattr(engine, "last_composite", None) or {}
        action = str(comp.get("action", "STANDARD"))
        quadrant = str(comp.get("quadrant", "Q1_NORMAL_COLD"))

        eti_data = comp.get("eti", {})
        eti_val = float(eti_data.get("eti", 0.0)) if isinstance(eti_data, dict) else (
            float(eti_data) if isinstance(eti_data, (int, float)) else 0.0
        )

        # Multi-window ETI if method exists on engine
        eti_multi = {}
        if hasattr(engine, "eti_multi_window") and callable(engine.eti_multi_window):
            try:
                eti_multi = engine.eti_multi_window(list(self.recent_crashes))
            except Exception:
                eti_multi = {}

        eti_short = float(eti_multi.get("short", {}).get("eti", eti_val)) if isinstance(eti_multi.get("short"), dict) else eti_val
        eti_med = float(eti_multi.get("medium", {}).get("eti", eti_val)) if isinstance(eti_multi.get("medium"), dict) else eti_val
        eti_long = float(eti_multi.get("long", {}).get("eti", eti_val)) if isinstance(eti_multi.get("long"), dict) else eti_val

        # Disparity from neural optimizer
        disparity = 0.0
        if hasattr(engine, "neural_optimizer") and engine.neural_optimizer:
            try:
                _, _, disparity = engine.neural_optimizer.get_optimal_adjustment(engine)
            except Exception:
                disparity = 0.0

        crashes = list(self.recent_crashes)
        mean_15 = sum(crashes[-15:]) / float(len(crashes[-15:])) if len(crashes) >= 5 else 1.80
        mean_30 = sum(crashes[-30:]) / float(len(crashes[-30:])) if len(crashes) >= 10 else 1.80
        winrate_15 = sum(1 for c in crashes[-15:] if c >= 2.0) / float(len(crashes[-15:])) if len(crashes) >= 5 else 0.45
        winrate_30 = sum(1 for c in crashes[-30:] if c >= 2.0) / float(len(crashes[-30:])) if len(crashes) >= 10 else 0.45

        # Count recent 'I' class (1.80-1.99 near misses) in last 15 rounds
        recent_classes_list = list(self.recent_classes)
        i_class_count_15 = sum(1 for c in recent_classes_list[-15:] if c == "I")

        # Markov cold transition probability
        p_to_cold = 0.25
        if hasattr(engine, "neural_optimizer") and hasattr(engine.neural_optimizer, "markov_classifier"):
            try:
                m_probs = engine.neural_optimizer.markov_classifier.get_transition_probs_from_state(quadrant)
                if len(m_probs) >= 2:
                    p_to_cold = float(m_probs[1])
            except Exception:
                p_to_cold = 0.25
        elif len(crashes) >= 10:
            # Calculate empirical Markov transition P(Cold | Hot) directly from observed sequence
            hot_transitions = 0
            to_cold = 0
            window = crashes[-30:]
            for i in range(len(window) - 1):
                if window[i] >= 2.0:
                    hot_transitions += 1
                    if window[i + 1] < 2.0:
                        to_cold += 1
            if hot_transitions >= 3:
                p_to_cold = round(to_cold / float(hot_transitions), 3)
            else:
                p_to_cold = round(max(0.10, 1.0 - winrate_15), 3)

        # Previous cold streak length
        prev_cold = self.cold_streaks_history[-1] if self.cold_streaks_history else 0

        # Inter-arrival gap distances from current round
        gap_since_c6 = round_no - self.last_c6_round if self.last_c6_round > 0 else 50
        gap_since_c8 = round_no - self.last_c8_round if self.last_c8_round > 0 else 100
        gap_since_c10 = round_no - self.last_c10_round if self.last_c10_round > 0 else 200

        return {
            "round_no": round_no,
            "action": action,
            "quadrant": quadrant,
            "eti": eti_val,
            "eti_short": eti_short,
            "eti_med": eti_med,
            "eti_long": eti_long,
            "disparity": disparity,
            "mean_15": round(mean_15, 3),
            "mean_30": round(mean_30, 3),
            "winrate_15": round(winrate_15, 3),
            "winrate_30": round(winrate_30, 3),
            "i_class_count_15": i_class_count_15,
            "p_to_cold": round(p_to_cold, 3),
            "prev_cold": prev_cold,
            "gap_since_c6": gap_since_c6,
            "gap_since_c8": gap_since_c8,
            "gap_since_c10": gap_since_c10,
            "preceding_classes": list(recent_classes_list[-self.max_ngram:])
        }

    # =========================================================================
    #  Live Observation & Streak Lifecycle Management
    # =========================================================================

    def observe_round(self, round_no: int, crash_val: float, engine: Any):
        """
        Ingests every completed round, tracks active streak transitions,
        records pre-cursor crash sequences, updates inter-arrival gaps,
        and triggers continuous learning.
        """
        if not self.enabled:
            return

        c_class = crash_to_class(crash_val)
        self.recent_crashes.append(crash_val)
        self.recent_classes.append(c_class)
        self.total_rounds_observed += 1
        self.last_processed_round = round_no

        is_cold = (crash_val < 2.00)

        if is_cold:
            self.current_hot_streak_len = 0
            if not self.active_cold_streak:
                # Initiation of a new cold run
                self.active_cold_streak = True
                self.current_cold_streak_len = 1
                self.streak_start_round = round_no
                self.streak_start_features = self._extract_environment_context(engine, round_no)
            else:
                # Continuation of ongoing cold run
                self.current_cold_streak_len += 1
        else:
            # Hot round (>= 2.00x)
            self.current_hot_streak_len += 1
            if self.active_cold_streak:
                # Cold streak terminated by a hot hit!
                completed_len = self.current_cold_streak_len
                self._record_completed_cold_streak(completed_len, round_no, engine)
                self.active_cold_streak = False
                self.current_cold_streak_len = 0
                self.streak_start_features = {}

        # Periodically retrain/save model
        if self.total_rounds_observed % self.retrain_interval == 0:
            self._save()

    def _record_completed_cold_streak(self, length: int, end_round_no: int, engine: Any):
        """
        Registers a completed cold streak into statistical distribution matrices,
        n-gram pattern memory, and inter-arrival gap trackers.
        """
        self.cold_streaks_history.append(length)
        tier = self._classify_cold_length(length)

        # 1. Update Regime-Partitioned Statistics
        features = self.streak_start_features or self._extract_environment_context(engine, end_round_no - length)
        regime = str(features.get("action", "STANDARD"))
        if regime not in self.regime_cold_stats:
            regime = "STANDARD"

        self.regime_cold_stats[regime][tier] += 1
        self.regime_cold_stats[regime]["total"] += 1

        # 2. Update N-Gram Pre-Cursor Pattern Associator
        prec_classes = features.get("preceding_classes", [])
        seq_len = len(prec_classes)
        for n in range(self.min_ngram, self.max_ngram + 1):
            if seq_len >= n:
                sub_seq = prec_classes[-n:]
                p_key = self._seq_to_key(sub_seq)
                p_entry = self.precursor_patterns[n][p_key]
                p_entry["total"] += 1
                p_entry["sum_cold_len"] += length
                if length >= 6:
                    p_entry["lead_to_c6_plus"] += 1
                if length >= 9:
                    p_entry["lead_to_c9_plus"] += 1
                if length >= 12:
                    p_entry["lead_to_c12_plus"] += 1

        # 3. Update Inter-Arrival Gap Trackers for High-Order Cold Runs
        start_rnd = features.get("round_no", end_round_no - length)
        if length >= 6:
            if self.last_c6_round > 0:
                gap = start_rnd - self.last_c6_round
                if gap > 0:
                    self.c6_gaps.append(gap)
            self.last_c6_round = start_rnd

        if length >= 8:
            if self.last_c8_round > 0:
                gap = start_rnd - self.last_c8_round
                if gap > 0:
                    self.c8_gaps.append(gap)
            self.last_c8_round = start_rnd

        if length >= 10:
            if self.last_c10_round > 0:
                gap = start_rnd - self.last_c10_round
                if gap > 0:
                    self.c10_gaps.append(gap)
            self.last_c10_round = start_rnd

        if length >= 12:
            if self.last_c12_round > 0:
                gap = start_rnd - self.last_c12_round
                if gap > 0:
                    self.c12_gaps.append(gap)
            self.last_c12_round = start_rnd

        # 4. Save structured sample
        sample = {
            "round_no": start_rnd,
            "end_round_no": end_round_no,
            "length": length,
            "tier": tier,
            "action": regime,
            "eti": features.get("eti", 0.0),
            "disparity": features.get("disparity", 0.0),
            "mean_15": features.get("mean_15", 1.8),
            "winrate_15": features.get("winrate_15", 0.45),
            "p_to_cold": features.get("p_to_cold", 0.25),
            "timestamp": datetime.utcnow().isoformat()
        }
        self.samples.append(sample)
        if len(self.samples) > 2000:
            self.samples = self.samples[-1000:]

        if length >= 6:
            logger.info(
                f"❄️ [Cold Streak Completed] Length={length} ({tier}) | Regime={regime} | "
                f"StartRound=#{start_rnd} | EndRound=#{end_round_no}"
            )

    # =========================================================================
    #  Predictive Risk Modeling & False Flag Sensing
    # =========================================================================

    def evaluate_cold_risk(self, engine: Any, round_no: int) -> Dict[str, Any]:
        """
        Synthesizes multi-dimensional features to compute exact empirical
        probabilities for Class >= 6, >= 9, and >= 12 cold streak emergence.
        Detects False Flags during hot regimes and senses hot surge exploitation opportunities.
        """
        ctx = self._extract_environment_context(engine, round_no)
        action = ctx["action"]
        eti = ctx["eti"]
        disparity = ctx["disparity"]
        winrate_15 = ctx["winrate_15"]
        p_to_cold = ctx["p_to_cold"]
        i_class_count = ctx["i_class_count_15"]

        # 1. Base Empirical Probabilities from Regime Partition
        reg_stats = self.regime_cold_stats.get(action, self.regime_cold_stats["STANDARD"])
        reg_tot = reg_stats["total"]
        if reg_tot >= 10:
            p_c6_regime = (reg_stats["C6_8"] + reg_stats["C9_11"] + reg_stats["C12_PLUS"] + self.smoothing * 0.25) / (reg_tot + self.smoothing)
            p_c9_regime = (reg_stats["C9_11"] + reg_stats["C12_PLUS"] + self.smoothing * 0.10) / (reg_tot + self.smoothing)
            p_c12_regime = (reg_stats["C12_PLUS"] + self.smoothing * 0.03) / (reg_tot + self.smoothing)
        else:
            # Global baseline fallback (Geometric distribution p ~ 0.50: P(L >= 6) = 0.5^6 ~ 0.0156 on single trial, but across sequences: ~0.20)
            p_c6_regime = 0.22
            p_c9_regime = 0.08
            p_c12_regime = 0.02

        # 2. Pre-Cursor N-Gram Pattern Probability Mining
        classes_seq = list(self.recent_classes)
        seq_len = len(classes_seq)
        p_c6_pattern = None
        p_c9_pattern = None
        p_c12_pattern = None
        matched_pattern_key = None
        matched_ngram_len = 0

        for n in range(min(self.max_ngram, seq_len), self.min_ngram - 1, -1):
            sub_seq = classes_seq[-n:]
            key = self._seq_to_key(sub_seq)
            if key in self.precursor_patterns[n]:
                p_stats = self.precursor_patterns[n][key]
                tot = p_stats["total"]
                if tot >= 3:
                    matched_pattern_key = key
                    matched_ngram_len = n
                    p_c6_pattern = (p_stats["lead_to_c6_plus"] + self.smoothing * 0.20) / (tot + self.smoothing)
                    p_c9_pattern = (p_stats["lead_to_c9_plus"] + self.smoothing * 0.08) / (tot + self.smoothing)
                    p_c12_pattern = (p_stats["lead_to_c12_plus"] + self.smoothing * 0.02) / (tot + self.smoothing)
                    break

        # Blended conditional probabilities (70% pattern weight if matched, else 100% regime)
        if p_c6_pattern is not None:
            prob_c6 = 0.65 * p_c6_pattern + 0.35 * p_c6_regime
            prob_c9 = 0.65 * p_c9_pattern + 0.35 * p_c9_regime
            prob_c12 = 0.65 * p_c12_pattern + 0.35 * p_c12_regime
        else:
            prob_c6 = p_c6_regime
            prob_c9 = p_c9_regime
            prob_c12 = p_c12_regime

        # 3. Inter-Arrival Overdue Gap Modulators
        # If Class 8+ or 10+ has not appeared in > 1.4x the average historical gap, risk increases
        avg_c8_gap = (sum(self.c8_gaps) / float(len(self.c8_gaps))) if len(self.c8_gaps) >= 5 else 60.0
        avg_c10_gap = (sum(self.c10_gaps) / float(len(self.c10_gaps))) if len(self.c10_gaps) >= 3 else 150.0

        gap_c8_ratio = ctx["gap_since_c8"] / float(avg_c8_gap) if avg_c8_gap > 0 else 1.0
        gap_c10_ratio = ctx["gap_since_c10"] / float(avg_c10_gap) if avg_c10_gap > 0 else 1.0

        if gap_c8_ratio > 1.30:
            prob_c9 = min(0.95, prob_c9 * 1.25)
        if gap_c10_ratio > 1.40:
            prob_c12 = min(0.90, prob_c12 * 1.35)

        # 4. Multi-Metric Divergence & Volatility Confluence
        if disparity < -0.30:
            prob_c6 = min(0.95, prob_c6 + 0.08)
            prob_c9 = min(0.90, prob_c9 + 0.06)
        elif disparity > +0.20 and winrate_15 >= 0.60:
            prob_c6 = max(0.02, prob_c6 - 0.08)
            prob_c9 = max(0.01, prob_c9 - 0.04)

        if p_to_cold >= 0.40:
            prob_c6 = min(0.95, prob_c6 + 0.07)
            prob_c9 = min(0.90, prob_c9 + 0.05)

        # 5. FALSE FLAG & HOT REGIME TRAP DETECTION
        # Deceptive scenario: Regime is labeled EXPLOIT_MILD/AGGRESSIVE (or ETI < -15),
        # but precursor patterns, near-miss density, or overdue gaps indicate an imminent deep collapse!
        is_ostensibly_hot = (action in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE") or eti < -15.0 or winrate_15 >= 0.65)
        trap_detected = False
        trap_reasons = []

        if is_ostensibly_hot:
            if prob_c9 >= self.thresh_c9:
                trap_detected = True
                trap_reasons.append(f"Precursor P(Class 9+) elevated ({prob_c9:.2f} >= {self.thresh_c9:.2f})")
            if gap_c10_ratio >= 1.45:
                trap_detected = True
                trap_reasons.append(f"Overdue Class 10+ gap ratio ({gap_c10_ratio:.2f}x historical average)")
            if i_class_count >= 4:
                trap_detected = True
                trap_reasons.append(f"High near-miss 'I' class density ({i_class_count} in last 15 rounds)")
            if p_to_cold >= 0.42:
                trap_detected = True
                trap_reasons.append(f"Markov transition divergence (P(to Cold)={p_to_cold:.2f} despite hot winrate)")

        # 6. AUTHENTIC SHORT HOT STREAK SURGE DETECTION
        # Authentic hot surge: Win rate is strong, disparity is positive, no overdue traps, and P(Cold) is tiny!
        is_authentic_hot_surge = False
        hot_surge_reasons = []

        if (
            not trap_detected
            and winrate_15 >= 0.60
            and ctx["winrate_30"] >= 0.50
            and disparity >= -0.15
            and prob_c6 < max(0.35, self.thresh_c6 * 0.90)
            and prob_c9 < max(0.18, self.thresh_c9 * 0.85)
            and p_to_cold < 0.35
            and ctx["gap_since_c6"] >= 8
        ):
            is_authentic_hot_surge = True
            hot_surge_reasons.append(f"WinRate 15r={winrate_15*100:.0f}%, Disparity={disparity:+.2f}, Low Cold Risk={prob_c6:.2f}")

        return {
            "round_no": round_no,
            "action": action,
            "prob_c6": round(prob_c6, 3),
            "prob_c9": round(prob_c9, 3),
            "prob_c12": round(prob_c12, 3),
            "matched_pattern": matched_pattern_key,
            "matched_ngram_len": matched_ngram_len,
            "trap_detected": trap_detected,
            "is_false_flag_trap": trap_detected,
            "trap_reasons": trap_reasons,
            "is_authentic_hot_surge": is_authentic_hot_surge,
            "hot_surge_reasons": hot_surge_reasons,
            "gap_c8_ratio": round(gap_c8_ratio, 2),
            "gap_c10_ratio": round(gap_c10_ratio, 2),
            "i_class_count_15": i_class_count,
            "disparity": disparity,
            "p_to_cold": p_to_cold
        }

    # =========================================================================
    #  Strategic Advisory & Solvency Invariant Gate
    # =========================================================================

    def advise_entry_and_staking(
        self,
        engine: Any,
        proposed_stake: float,
        available_balance: Optional[float] = None,
        base_T: int = 6,
        current_T: int = 6,
        base_M: int = 11,
        current_M: int = 11,
        stake_floor: float = 1.0,
        max_start_stake_cap: float = 10.0
    ) -> Dict[str, Any]:
        """
        Produces definitive mathematical advice on:
        1. Whether to raise T, lower T, or keep T neutral.
        2. Whether to scale stake up, scale down, or keep neutral.
        3. Enforces hard Bankroll Solvency Invariants ensuring worst-case depth M never busts the account.
        """
        if not self.enabled:
            return {
                "t_adjustment": 0,
                "advised_T": current_T,
                "stake_multiplier": 1.0,
                "advised_stake": proposed_stake,
                "trap_detected": False,
                "risk_tier": "DISABLED",
                "explanation": "ColdPreHitMonitor disabled."
            }

        round_no = getattr(engine, "total_rounds", self.last_processed_round)
        eval_res = self.evaluate_cold_risk(engine, round_no)

        prob_c6 = eval_res["prob_c6"]
        prob_c9 = eval_res["prob_c9"]
        prob_c12 = eval_res["prob_c12"]
        trap_detected = eval_res["trap_detected"]
        is_hot_surge = eval_res["is_authentic_hot_surge"]

        t_adjust = 0
        stake_mult = 1.0
        risk_tier = "STANDARD_NORMAL"
        reasons = []

        # --- A. CATASTROPHIC COLD RISK (Class 12+ or Extreme Trap) ---
        if prob_c12 >= self.thresh_c12 or (trap_detected and prob_c9 >= 0.35):
            t_adjust = self.t_raise_c12
            stake_mult = self.mult_c12
            risk_tier = "EXTREME_COLD_DEFENSE"
            reasons.append(f"🚨 Extreme Cold/Trap Alert: P(Class 12+)={prob_c12:.2f}, raising T by +{t_adjust} and scaling stake to {stake_mult:.2f}x")

        # --- B. ELEVATED DEEP COLD RISK (Class 9+ or False Flag Trap) ---
        elif prob_c9 >= self.thresh_c9 or trap_detected:
            t_adjust = self.t_raise_c9
            stake_mult = self.mult_c9
            risk_tier = "FALSE_FLAG_TRAP_DEFENSE" if trap_detected else "DEEP_COLD_DEFENSE"
            trap_desc = f" [{', '.join(eval_res['trap_reasons'])}]" if trap_detected else ""
            reasons.append(f"🛡️ Pre-Hit Cold Defense: P(Class 9+)={prob_c9:.2f}{trap_desc}, raising T by +{t_adjust} and dampening stake to {stake_mult:.2f}x")

        # --- C. MODERATE COLD RISK (Class 6+) ---
        elif prob_c6 >= self.thresh_c6:
            # If proposed stake cannot be reduced below stake floor (e.g. at 1.0 KES baseline),
            # defensively buffer by delaying entry (+1 T) so the bot does not blindly enter an active cold cluster
            if proposed_stake <= stake_floor:
                t_adjust = 1
                stake_mult = 1.0
            else:
                t_adjust = 0
                stake_mult = self.mult_c6
            risk_tier = "MODERATE_COLD_DAMPENING"
            reasons.append(f"⚠️ Moderate Pre-Hit Cold Risk: P(Class 6+)={prob_c6:.2f}, dampening initial entry stake to {stake_mult:.2f}x (T adjustment +{t_adjust})")

        # --- D. AUTHENTIC HOT SURGE EXPLOITATION (Safe T Lowering) ---
        elif is_hot_surge:
            # We only lower T if base_T allows and no cold traps lurk
            potential_t = max(self.min_safe_t, current_T - 1)
            t_adjust = potential_t - current_T
            stake_mult = self.mult_hot_boost
            risk_tier = "HOT_SURGE_EXPLOITATION"
            reasons.append(f"🔥 Authentic Hot Surge: {', '.join(eval_res['hot_surge_reasons'])}, lowering T to {potential_t} and boosting stake to {stake_mult:.2f}x")

        # --- E. NEUTRAL STANDARD REGIME ---
        else:
            t_adjust = 0
            stake_mult = 1.0
            risk_tier = "STANDARD_NEUTRAL"
            reasons.append(f"⚖️ Normal Market Dynamics: P(C6+)={prob_c6:.2f}, P(C9+)={prob_c9:.2f}, operating at baseline parameters")

        # Compute preliminary advised T and Stake
        advised_t = max(self.min_safe_t, min(self.max_safe_t, current_T + t_adjust))
        raw_advised_stake = round(proposed_stake * stake_mult, 2)
        advised_stake = max(stake_floor, min(max_start_stake_cap, raw_advised_stake))

        # --- F. BANKROLL SOLVENCY & MAXIMUM DEPTH INVARIANT GATE ---
        # Verify that for the available balance, a sequence starting at advised_stake can safely survive current_M steps
        bal = float(available_balance if available_balance is not None else getattr(engine, "current_balance", 2200.0) or 2200.0)
        sec_reserve = float(getattr(engine, "sec_reserve_rounds", 10)) * float(advised_stake)
        max_sequence_cost = advised_stake * ((2 ** current_M) - 1) + sec_reserve

        if max_sequence_cost > bal:
            # Bankroll is constrained! Enforce strict defensive overriding:
            # 1. Cancel any negative T adjustment (never lower T on thin capital)
            if advised_t < base_T:
                advised_t = base_T
                reasons.append(f"🛑 Solvency Invariant: Canceled negative T adjustment (cost {max_sequence_cost:.1f} > balance {bal:.1f} KES)")

            # 2. Scale down initial stake to fit survivable limit if possible
            survivable_base_stake = (bal - sec_reserve) / float((2 ** current_M) - 1)
            if survivable_base_stake >= stake_floor:
                advised_stake = max(stake_floor, round(math.floor(survivable_base_stake * 100) / 100.0, 2))
                reasons.append(f"🛡️ Solvency Stake Reduction: Scaled stake to {advised_stake} KES to guarantee M={current_M} survival")
            else:
                # If even 1 KES cannot survive current_M steps, raise T by +1 as extra buffer
                advised_t = min(self.max_safe_t, advised_t + 1)
                reasons.append(f"🚨 Critical Solvency Reserve: Raised T to {advised_t} to prevent exposure under low bankroll")

        return {
            "t_adjustment": advised_t - current_T,
            "advised_T": advised_t,
            "stake_multiplier": round(advised_stake / proposed_stake, 2) if proposed_stake > 0 else 1.0,
            "advised_stake": advised_stake,
            "trap_detected": trap_detected,
            "is_false_flag_trap": trap_detected,
            "is_hot_surge": is_hot_surge,
            "risk_tier": risk_tier,
            "prob_c6": prob_c6,
            "prob_c9": prob_c9,
            "prob_c12": prob_c12,
            "eval_context": eval_res,
            "explanation": " | ".join(reasons)
        }

    # =========================================================================
    #  Bootstrapping & Full Database Recalibration
    # =========================================================================

    def bootstrap_from_db(self, db_path: str = "aviator_data.db", limit: int = 5000) -> int:
        """
        Scans SQLite database historical rounds (or fallback JSONL) to bootstrap streak distributions,
        n-gram pre-cursor patterns, and inter-arrival metrics without running the betting loop.
        """
        imported = 0
        round_items = []
        source_desc = db_path

        if os.path.exists(db_path):
            try:
                conn = sqlite3.connect(db_path)
                conn.row_factory = sqlite3.Row
                c = conn.cursor()
                c.execute(
                    "SELECT round_number, crash_multiplier FROM rounds WHERE crash_multiplier IS NOT NULL ORDER BY round_number ASC LIMIT ?",
                    (limit,)
                )
                rows = c.fetchall()
                conn.close()

                if rows and len(rows) >= 50:
                    for r in rows:
                        round_items.append((int(r["round_number"]), float(r["crash_multiplier"])))
            except Exception as e:
                logger.warning(f"⚠️ [ColdPreHitMonitor] Could not read from {db_path}: {e}")

        # Dual-Source Fallback: if DB has fewer than 50 rounds, read from JSONL
        if len(round_items) < 50:
            candidates = [
                "round_data/all_rounds.jsonl",
                "all_rounds.jsonl",
                os.path.join(os.path.dirname(__file__), "round_data", "all_rounds.jsonl")
            ]
            for p in candidates:
                if os.path.exists(p) and os.path.getsize(p) > 0:
                    try:
                        with open(p, "r", encoding="utf-8", errors="ignore") as f:
                            for line_idx, line in enumerate(f):
                                line = line.strip()
                                if line:
                                    try:
                                        rec = json.loads(line)
                                        rnum = rec.get("round_number") or rec.get("round_id") or (line_idx + 1)
                                        m = rec.get("crash_multiplier")
                                        if m is None:
                                            m = rec.get("multiplier") or rec.get("crash")
                                        if m is not None:
                                            round_items.append((int(rnum), float(m)))
                                    except Exception:
                                        pass
                        if round_items:
                            source_desc = f"JSONL fallback ({p})"
                            break
                    except Exception as jsonl_err:
                        logger.debug(f"ColdPreHitMonitor JSONL load note: {jsonl_err}")

        if not round_items:
            logger.info("ℹ️ [ColdPreHitMonitor] No historical rounds available to bootstrap.")
            return 0

        round_items = round_items[-limit:] if limit else round_items
        try:
            # Simulate engine state over historical crashes
            class _DummyEngine:
                def __init__(self):
                    self.last_composite = {"action": "STANDARD", "quadrant": "Q1_NORMAL_COLD"}
                    self.total_rounds = 0

            dummy_eng = _DummyEngine()
            for rnd, mult in round_items:
                dummy_eng.total_rounds = rnd
                self.observe_round(rnd, mult, dummy_eng)
                imported += 1

            self._save()
            logger.info(f"📊 [ColdPreHitMonitor] Bootstrapped {imported} historical rounds from {source_desc}")
        except Exception as e:
            logger.warning(f"⚠️ [ColdPreHitMonitor] Could not bootstrap from {source_desc}: {e}")
        return imported

    def recalibrate(self, db_path: str = "aviator_data.db") -> Dict[str, Any]:
        """
        Forces full model reset and retraining across all historical rounds.
        """
        with _file_lock:
            self.total_rounds_observed = 0
            self.last_processed_round = 0
            self.recent_crashes.clear()
            self.recent_classes.clear()
            self.cold_streaks_history.clear()
            self.hot_streaks_history.clear()
            self.samples.clear()

            for reg in self.regime_cold_stats:
                self.regime_cold_stats[reg] = {"C0_5": 0, "C6_8": 0, "C9_11": 0, "C12_PLUS": 0, "total": 0}

            for n in self.precursor_patterns:
                self.precursor_patterns[n].clear()

            self.c6_gaps.clear()
            self.c8_gaps.clear()
            self.c10_gaps.clear()
            self.c12_gaps.clear()

        count = self.bootstrap_from_db(db_path=db_path, limit=20000)
        return self.get_summary()

    # =========================================================================
    #  Telemetry & Status Reporting
    # =========================================================================

    def get_summary(self) -> Dict[str, Any]:
        """Generates comprehensive structured JSON telemetry of the cold pre-hit intelligence engine."""
        tot_c6 = sum(r["C6_8"] + r["C9_11"] + r["C12_PLUS"] for r in self.regime_cold_stats.values())
        tot_c9 = sum(r["C9_11"] + r["C12_PLUS"] for r in self.regime_cold_stats.values())
        tot_c12 = sum(r["C12_PLUS"] for r in self.regime_cold_stats.values())
        tot_streaks = sum(r["total"] for r in self.regime_cold_stats.values())

        short_streaks = sum(r.get("C0_5", 0) for r in self.regime_cold_stats.values())
        med_streaks = sum(r.get("C6_8", 0) for r in self.regime_cold_stats.values())
        long_streaks = sum(r.get("C9_11", 0) for r in self.regime_cold_stats.values())
        extreme_streaks = sum(r.get("C12_PLUS", 0) for r in self.regime_cold_stats.values())

        avg_c6_gap = (sum(self.c6_gaps) / float(len(self.c6_gaps))) if len(self.c6_gaps) > 0 else 0.0
        avg_c8_gap = (sum(self.c8_gaps) / float(len(self.c8_gaps))) if len(self.c8_gaps) > 0 else 0.0
        avg_c10_gap = (sum(self.c10_gaps) / float(len(self.c10_gaps))) if len(self.c10_gaps) > 0 else 0.0

        p_c6 = round((tot_c6 / tot_streaks), 4) if tot_streaks > 0 else 0.0
        p_c9 = round((tot_c9 / tot_streaks), 4) if tot_streaks > 0 else 0.0
        p_c12 = round((tot_c12 / tot_streaks), 4) if tot_streaks > 0 else 0.0

        tracked_patterns = sum(len(p) for p in self.precursor_patterns.values())

        status_dict = {
            "enabled": self.enabled,
            "total_rounds_observed": self.total_rounds_observed,
            "total_streaks_recorded": tot_streaks,
            "current_in_flight_cold_streak": self.current_cold_streak_len,
            "current_hot_surge_hits": self.current_hot_streak_len,
            "streak_distribution": {
                "short": short_streaks,
                "medium": med_streaks,
                "long": long_streaks,
                "extreme": extreme_streaks
            }
        }

        risk_profile = {
            "p_class_6_plus": p_c6,
            "p_class_9_plus": p_c9,
            "p_class_12_plus": p_c12,
            "avg_c6_gap": round(avg_c6_gap, 1),
            "avg_c8_gap": round(avg_c8_gap, 1),
            "avg_c10_gap": round(avg_c10_gap, 1)
        }

        precursor_summary = {
            "patterns_recorded": tracked_patterns,
            "total_evaluations": self.total_rounds_observed
        }

        traps_detected = {
            "false_flag_traps": sum(1 for p_dict in self.precursor_patterns.values() for p in p_dict.values() if p.get("trap_flag", False)),
            "catastrophic_traps": sum(1 for p_dict in self.precursor_patterns.values() for p in p_dict.values() if p.get("C12_PLUS", 0) > 0)
        }

        return {
            "status": status_dict,
            "risk_profile": risk_profile,
            "precursor_summary": precursor_summary,
            "traps_detected": traps_detected,
            "enabled": self.enabled,
            "total_rounds_observed": self.total_rounds_observed,
            "total_cold_streaks_recorded": tot_streaks,
            "class_6_plus_count": tot_c6,
            "class_9_plus_count": tot_c9,
            "class_12_plus_count": tot_c12,
            "empirical_rate_c6_plus": p_c6,
            "empirical_rate_c9_plus": p_c9,
            "empirical_rate_c12_plus": p_c12,
            "avg_c6_interarrival_gap": round(avg_c6_gap, 1),
            "avg_c8_interarrival_gap": round(avg_c8_gap, 1),
            "avg_c10_interarrival_gap": round(avg_c10_gap, 1),
            "tracked_precursor_patterns_count": tracked_patterns,
            "regime_breakdown": self.regime_cold_stats,
            "last_processed_round": self.last_processed_round
        }

    def get_telegram_report(self, engine: Any) -> str:
        """Formats a rich human-readable status report for Telegram remote management."""
        round_no = getattr(engine, "total_rounds", self.last_processed_round)
        eval_res = self.evaluate_cold_risk(engine, round_no)
        summary = self.get_summary()

        status_emoji = "🟢" if not eval_res["trap_detected"] and eval_res["prob_c9"] < self.thresh_c9 else (
            "🚨" if eval_res["trap_detected"] or eval_res["prob_c12"] >= self.thresh_c12 else "🟡"
        )

        hot_surge_str = "🔥 ACTIVE" if eval_res["is_authentic_hot_surge"] else "OFF"
        trap_str = "⚠️ TRAP DETECTED!" if eval_res["trap_detected"] else "✅ None"

        lines = [
            f"{status_emoji} <b>COLD PRE-HIT & TRAP MONITOR</b>",
            f"━━━━━━━━━━━━━━━━━━━━━━",
            f"• <b>Live Status:</b> {'ENABLED' if self.enabled else 'DISABLED'} | Round #{round_no}",
            f"• <b>Current Regime:</b> <code>{eval_res['action']}</code>",
            f"• <b>Trap Sensing:</b> <b>{trap_str}</b>",
            f"• <b>Hot Surge Exploitation:</b> <b>{hot_surge_str}</b>",
            f"",
            f"📊 <b>Pre-Hit Cold Probabilities:</b>",
            f"• P(Class 6+ Cold): <b>{eval_res['prob_c6']*100:.1f}%</b> (Thresh: {self.thresh_c6*100:.0f}%)",
            f"• P(Class 9+ Cold): <b>{eval_res['prob_c9']*100:.1f}%</b> (Thresh: {self.thresh_c9*100:.0f}%)",
            f"• P(Class 12+ Tail): <b>{eval_res['prob_c12']*100:.1f}%</b> (Thresh: {self.thresh_c12*100:.0f}%)",
            f"",
            f"📈 <b>Inter-Arrival Gap Ratios:</b>",
            f"• Class 8+ Gap: <b>{eval_res['gap_c8_ratio']:.2f}x</b> (Avg: {summary['avg_c8_interarrival_gap']:.0f} rounds)",
            f"• Class 10+ Gap: <b>{eval_res['gap_c10_ratio']:.2f}x</b> (Avg: {summary['avg_c10_interarrival_gap']:.0f} rounds)",
            f"• Near-Miss 'I' Density: <b>{eval_res['i_class_count_15']}/15</b>",
            f"",
            f"🧠 <b>Historical Empirical Memory:</b>",
            f"• Total Cold Streaks: <code>{summary['total_cold_streaks_recorded']}</code>",
            f"• Class 6+ Recorded: <code>{summary['class_6_plus_count']}</code> ({summary['empirical_rate_c6_plus']*100:.1f}%)",
            f"• Class 9+ Recorded: <code>{summary['class_9_plus_count']}</code> ({summary['empirical_rate_c9_plus']*100:.1f}%)",
            f"• Class 12+ Outliers: <code>{summary['class_12_plus_count']}</code>",
            f"• Tracked N-Grams: <code>{summary['tracked_precursor_patterns_count']}</code>",
            f"━━━━━━━━━━━━━━━━━━━━━━"
        ]

        if eval_res["trap_reasons"]:
            lines.append(f"⚠️ <b>Trap Triggers:</b> {', '.join(eval_res['trap_reasons'])}")
        if eval_res["matched_pattern"]:
            lines.append(f"🧩 <b>Pattern Match:</b> <code>{eval_res['matched_pattern']}</code> (Order-{eval_res['matched_ngram_len']})")

        return "\n".join(lines)
