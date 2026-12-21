#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
 SequencePatternTracker – Deep Sequential Class Mining for Depth Wins
=============================================================================
Mines hierarchical multi-order n-gram sequences of discrete crash classes (Z..P)
associated with Martingale depth win/loss outcomes. Computes smoothed Bayesian
conditional probabilities and provides fine-grained stake modulation weights
(e.g., soft-doubling / half-step scaling vs full doubling).
"""

import os
import json
import logging
import threading
import time
from collections import defaultdict, deque
from datetime import datetime
from typing import List, Tuple, Optional, Dict, Any, Union

logger = logging.getLogger("SequencePatternTracker")
_file_lock = threading.Lock()

# Standard VATAR continuous multiplier to discrete class mapping
def crash_to_class(crash: float) -> str:
    """
    Maps continuous crash multiplier to discrete VATAR class Z..P.
    """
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
    elif crash < 20.0:
        return "M"
    elif crash < 50.0:
        return "N"
    elif crash < 100.0:
        return "O"
    else:
        return "P"


class SequencePatternTracker:
    """
    Tracks sequential crash class n-grams and evaluates their predictive power
    for Martingale depth $m$ outcomes. Supports variable n-gram lengths (2..5)
    with Dirichlet/Laplace smoothing and adaptive soft-doubling weight recommendation.
    """
    def __init__(self, storage_path: str = "sequence_patterns.json", 
                 min_ngram: int = 2, max_ngram: int = 4, smoothing: float = 1.0):
        self.storage_path = storage_path
        self.min_ngram = min_ngram
        self.max_ngram = max_ngram
        self.smoothing = smoothing

        # Multi-order nested counts: depth -> ngram_length -> sequence_str -> [wins, total]
        self.counts: Dict[int, Dict[int, Dict[str, List[int]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(lambda: [0, 0]))
        )
        self.global_wins: Dict[int, int] = defaultdict(int)
        self.global_total: Dict[int, int] = defaultdict(int)
        self.history: List[Dict[str, Any]] = []

        self._load()
        if len(self.history) == 0:
            self.bootstrap_from_db()

    def _load_crashes_from_jsonl(self, max_rounds: int = 50000) -> List[float]:
        """Loads historical crash multipliers from JSONL storage as fallback."""
        candidates = [
            "round_data/all_rounds.jsonl",
            "all_rounds.jsonl",
            os.path.join(os.path.dirname(__file__), "round_data", "all_rounds.jsonl")
        ]
        for p in candidates:
            if os.path.exists(p) and os.path.getsize(p) > 0:
                try:
                    crashes = []
                    with open(p, "r", encoding="utf-8", errors="ignore") as f:
                        for line in f:
                            line = line.strip()
                            if line:
                                try:
                                    rec = json.loads(line)
                                    m = rec.get("crash_multiplier")
                                    if m is None:
                                        m = rec.get("multiplier") or rec.get("crash")
                                    if m is not None:
                                        crashes.append(float(m))
                                except Exception:
                                    pass
                    if crashes:
                        logger.info(f"📁 [SequencePatternTracker] Loaded {len(crashes)} crashes from fallback JSONL: {p}")
                        return crashes[-max_rounds:] if max_rounds else crashes
                except Exception as e:
                    logger.debug(f"JSONL load error in pattern tracker: {e}")
        return []

    def bootstrap_from_db(self, db_path: str = "aviator_data.db", max_rounds: int = 50000):
        """
        Bootstraps sequence patterns from historical rounds stored in SQLite or JSONL fallback.
        Mines discrete class n-grams and their empirical win/loss outcomes across Martingale depths.
        """
        crashes = []
        source_desc = db_path
        if os.path.exists(db_path):
            try:
                import db_manager
                conn = db_manager.get_db_connection()
                c = conn.cursor()
                c.execute("SELECT crash_multiplier FROM rounds WHERE crash_multiplier IS NOT NULL ORDER BY round_number ASC LIMIT ?", (max_rounds,))
                rows = c.fetchall()

                if rows and len(rows) >= 50:
                    crashes = [float(r[0]) for r in rows]
            except Exception as e:
                logger.warning(f"⚠️ Could not read sequence patterns from DB: {e}")

        # Dual-Source Fallback: if DB has fewer than 50 rounds, read from JSONL
        if len(crashes) < 50:
            crashes = self._load_crashes_from_jsonl(max_rounds=max_rounds)
            source_desc = "all_rounds.jsonl fallback"

        if not crashes or len(crashes) < 50:
            logger.info(f"ℹ️ Insufficient historical rounds to bootstrap SequencePatternTracker ({len(crashes)} < 50).")
            return

        try:
            classes = [crash_to_class(cr) for cr in crashes]

            logger.info(f"🧬 Bootstrapping SequencePatternTracker over {len(crashes)} historical rounds from {source_desc}...")
            
            streak = 0
            active_step = 0
            base_T = 6

            for i in range(10, len(crashes)):
                crash = crashes[i]
                won = (crash >= 2.0)
                
                # Check if we were at an active betting step
                if streak >= base_T:
                    active_step += 1
                    prior_classes = classes[max(0, i - self.max_ngram):i]
                    if len(prior_classes) >= self.min_ngram:
                        depth_key = max(1, active_step)
                        won_flag = won
                        seq_len = len(prior_classes)
                        for n in range(self.min_ngram, self.max_ngram + 1):
                            if seq_len >= n:
                                sub_seq = prior_classes[-n:]
                                key = self._seq_to_key(sub_seq)
                                self.counts[depth_key][n][key][0] += 1 if won_flag else 0
                                self.counts[depth_key][n][key][1] += 1
                        self.global_wins[depth_key] += 1 if won_flag else 0
                        self.global_total[depth_key] += 1
                        self.history.append({
                            "depth": depth_key,
                            "won": won_flag,
                            "seq": prior_classes[-self.max_ngram:],
                            "timestamp": datetime.utcnow().isoformat()
                        })

                if won:
                    streak = 0
                    active_step = 0
                else:
                    streak += 1

            self._save()
            logger.info(f"✅ Bootstrapped SequencePatternTracker: {len(self.history)} sequence records across {len(self.counts)} depth categories!")
        except Exception as e:
            logger.warning(f"⚠️ Could not bootstrap sequence patterns: {e}")

    def _seq_to_key(self, seq: Union[List[str], Tuple[str, ...]]) -> str:
        return "|".join(seq)

    def _load(self):
        """Loads historical sequence counts and patterns from JSON storage."""
        if not os.path.exists(self.storage_path):
            logger.info("ℹ️ No sequence pattern storage found. Initializing fresh tracker.")
            return
        try:
            with _file_lock:
                with open(self.storage_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)

            self.counts.clear()
            raw_counts = data.get("counts", {})
            for depth_str, length_dict in raw_counts.items():
                depth = int(depth_str)
                for len_str, seq_dict in length_dict.items():
                    n_len = int(len_str)
                    for seq_key, val in seq_dict.items():
                        self.counts[depth][n_len][seq_key] = [int(val[0]), int(val[1])]

            self.global_wins = defaultdict(int, {int(k): int(v) for k, v in data.get("global_wins", {}).items()})
            self.global_total = defaultdict(int, {int(k): int(v) for k, v in data.get("global_total", {}).items()})
            self.history = data.get("history", [])

            logger.info(f"✅ Loaded sequence patterns for {len(self.counts)} depth categories from {self.storage_path}")
        except Exception as e:
            logger.error(f"❌ Failed to load sequence patterns: {e}")

    def save(self):
        """Public method to force immediate JSON persistence."""
        self._save()

    def _save(self):
        """Atomically saves sequence patterns to JSON."""
        temp_path = f"{self.storage_path}.{os.getpid()}_{time.time_ns()}.tmp"
        try:
            data = {
                "counts": {
                    str(d): {
                        str(n_len): {seq_k: [cnt[0], cnt[1]] for seq_k, cnt in seq_map.items()}
                        for n_len, seq_map in len_map.items()
                    }
                    for d, len_map in self.counts.items()
                },
                "global_wins": {str(k): v for k, v in self.global_wins.items()},
                "global_total": {str(k): v for k, v in self.global_total.items()},
                "history": self.history[-3000:]
            }
            with _file_lock:
                with open(temp_path, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2)
                replaced = False
                for attempt in range(10):
                    try:
                        os.replace(temp_path, self.storage_path)
                        replaced = True
                        break
                    except (PermissionError, OSError):
                        time.sleep(0.04 * (1.5 ** attempt))
                if not replaced:
                    with open(self.storage_path, 'w', encoding='utf-8') as f:
                        json.dump(data, f, indent=2)
                    if os.path.exists(temp_path):
                        try:
                            os.remove(temp_path)
                        except Exception:
                            pass
        except Exception as e:
            logger.error(f"❌ Failed to save sequence patterns: {e}")
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass

    def add_sequence_outcome(self, classes_seq: List[str], depth: int, outcome: bool):
        """
        Records a completed sequence outcome across multiple n-gram sub-windows (min_ngram..max_ngram).
        """
        if not classes_seq:
            return

        depth_key = max(1, int(depth))
        won_flag = bool(outcome)
        seq_len = len(classes_seq)

        # Record multi-order n-grams ending at the immediate prior round
        for n in range(self.min_ngram, self.max_ngram + 1):
            if seq_len >= n:
                sub_seq = classes_seq[-n:]
                key = self._seq_to_key(sub_seq)
                self.counts[depth_key][n][key][0] += 1 if won_flag else 0
                self.counts[depth_key][n][key][1] += 1

        self.global_wins[depth_key] += 1 if won_flag else 0
        self.global_total[depth_key] += 1

        self.history.append({
            "depth": depth_key,
            "won": won_flag,
            "seq": classes_seq[-self.max_ngram:],
            "timestamp": datetime.utcnow().isoformat()
        })

        if len(self.history) % 5 == 0:
            self._save()

    def get_sequence_probability(self, classes_seq: List[str], depth: int) -> Tuple[float, int, int]:
        """
        Computes the Bayesian smoothed win probability for a given class trajectory at depth $m$.
        Uses hierarchical back-off: queries max_ngram first, backing off to shorter n-grams if samples < 3.
        Returns: (probability, matched_ngram_length, sample_size)
        """
        depth_key = max(1, int(depth))
        seq_len = len(classes_seq)

        # Hierarchical back-off from longest to shortest n-gram
        for n in range(min(self.max_ngram, seq_len), self.min_ngram - 1, -1):
            sub_seq = classes_seq[-n:]
            key = self._seq_to_key(sub_seq)
            wins, total = self.counts[depth_key][n].get(key, [0, 0])
            if total >= 3:
                # Bayesian Laplace-smoothed probability
                prob = (wins + self.smoothing * 0.5) / (total + self.smoothing)
                return float(prob), n, total

        # Fallback to depth-level baseline
        g_wins = self.global_wins.get(depth_key, 0)
        g_total = self.global_total.get(depth_key, 0)
        if g_total >= 3:
            prob = (g_wins + self.smoothing * 0.5) / (g_total + self.smoothing)
            return float(prob), 0, g_total

        # Uniform neutral prior
        return 0.50, 0, 0

    def get_sequence_win_probability(self, classes_seq: List[str], depth: int) -> float:
        """Convenience method returning just the smoothed win probability as float."""
        prob, _, _ = self.get_sequence_probability(classes_seq, depth)
        return float(prob)

    def get_stake_scale_recommendation(self, classes_seq: List[str], depth: int, 
                                       step_in_martingale: int,
                                       cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Evaluates the sequence and returns:
        - probability: float
        - multiplier: float (multiplier on base stake or step multiplier)
        - mode: 'FULL_DOUBLE', 'SOFT_DOUBLE_HALF_STEP', 'DEFENSIVE_HOLD', or 'CONFIDENCE_BOOST'
        - explanation: str
        """
        prob, matched_len, sample_size = self.get_sequence_probability(classes_seq, depth)
        cfg = cfg or {}
        
        # Thresholds
        thresh_high = float(cfg.get("pattern_threshold_high", 0.62))
        thresh_low = float(cfg.get("pattern_threshold_low", 0.42))
        
        # Step 0 (first entry of sequence) vs Step >= 1 (active doubling in progress)
        if step_in_martingale == 0:
            if prob >= thresh_high and sample_size >= 3:
                return {
                    "probability": round(prob, 3),
                    "multiplier": 1.25,
                    "mode": "CONFIDENCE_BOOST",
                    "matched_ngram": matched_len,
                    "samples": sample_size,
                    "explanation": f"Pattern trajectory shows high win rate ({prob*100:.1f}%, n={sample_size}, {matched_len}-gram) ➡️ Scaling base stake 1.25x."
                }
            elif prob < thresh_low and sample_size >= 3:
                return {
                    "probability": round(prob, 3),
                    "multiplier": 0.80,
                    "mode": "DEFENSIVE_HOLD",
                    "matched_ngram": matched_len,
                    "samples": sample_size,
                    "explanation": f"Pattern trajectory shows low win rate ({prob*100:.1f}%, n={sample_size}, {matched_len}-gram) ➡️ Scaling base stake 0.80x defensively."
                }
            else:
                return {
                    "probability": round(prob, 3),
                    "multiplier": 1.0,
                    "mode": "STANDARD",
                    "matched_ngram": matched_len,
                    "samples": sample_size,
                    "explanation": f"Neutral pattern probability ({prob*100:.1f}%, n={sample_size}) ➡️ Standard baseline stake."
                }
        else:
            # Active Martingale step progression:
            # If pattern indicates low win probability, SOFTEN THE DOUBLING (increase by +50% instead of +100%)
            if prob < thresh_low and sample_size >= 3:
                return {
                    "probability": round(prob, 3),
                    "multiplier": 0.75, # 0.75x of normal 2^k gives a 1.5x progression instead of 2.0x
                    "mode": "SOFT_DOUBLE_HALF_STEP",
                    "matched_ngram": matched_len,
                    "samples": sample_size,
                    "explanation": f"⚠️ Low-probability pattern detected at depth {depth} ({prob*100:.1f}%, n={sample_size}) ➡️ Applying Soft-Doubling (increasing by half step instead of full doubling to protect capital)."
                }
            elif prob >= thresh_high and sample_size >= 3:
                return {
                    "probability": round(prob, 3),
                    "multiplier": 1.0,
                    "mode": "FULL_DOUBLE",
                    "matched_ngram": matched_len,
                    "samples": sample_size,
                    "explanation": f"High-confidence pattern match at depth {depth} ({prob*100:.1f}%, n={sample_size}) ➡️ Full Martingale doubling approved."
                }
            else:
                return {
                    "probability": round(prob, 3),
                    "multiplier": 1.0,
                    "mode": "FULL_DOUBLE",
                    "matched_ngram": matched_len,
                    "samples": sample_size,
                    "explanation": f"Standard Martingale doubling ({prob*100:.1f}% confidence)."
                }

    def recalibrate(self):
        """Forces a full re-index of historical sequences."""
        self.counts.clear()
        self.global_wins.clear()
        self.global_total.clear()
        
        hist_copy = list(self.history)
        self.history.clear()
        for item in hist_copy:
            seq = item.get("seq", [])
            depth = item.get("depth", 1)
            won = item.get("won", False)
            if seq:
                self.add_sequence_outcome(seq, depth, won)
        self._save()
        logger.info(f"🧠 [SequencePatternTracker] Fully recalibrated over {len(self.history)} historical sequence records.")

    def get_summary(self) -> Dict[str, Any]:
        """Provides a statistical overview for telemetry dashboards and telegram commands."""
        total_records = len(self.history)
        total_wins = sum(1 for h in self.history if h.get("won", False))
        overall_wr = (total_wins / total_records) if total_records > 0 else 0.0

        unique_ngrams = 0
        for d_map in self.counts.values():
            for len_map in d_map.values():
                unique_ngrams += len(len_map)

        return {
            "total_records": total_records,
            "total_wins": total_wins,
            "overall_win_rate": round(overall_wr, 3),
            "unique_pattern_keys": unique_ngrams,
            "tracked_depths": list(sorted(self.counts.keys()))
        }
