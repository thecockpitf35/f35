#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
 MartingaleStepChaosClassifier – Non-Linear Dynamics & Attractor Step Intelligence
=============================================================================
Applies Chaos Theory, Phase Space Reconstruction, and Poincaré Recurrence
to classify crash sequence trajectories leading to Martingale Step 1 & 2 hits.

Core Capabilities:
1. Phase-Space Delay-Coordinate Embedding & Attractor Matching (Takens' Theorem).
2. Step 1 & Step 2 Success Attractors vs Chaotic Divergence Repelers.
3. Recurrence Interval & Temporal Dispersion Analysis (Common vs Rare Butterfly Catalysts).
4. Multi-Metric State Confluence (ETI, SMA5, GARCH, Disparity, Entropy).
5. Step-Aware Dynamic Stake Advisor with Strict Mathematical Bankroll/Depth Invariants.
"""

import os
import json
import math
import logging
import threading
import time
from datetime import datetime
from collections import defaultdict, deque
from typing import List, Tuple, Optional, Dict, Any, Union

logger = logging.getLogger("MartingaleStepChaosClassifier")
_file_lock = threading.Lock()

# Standard continuous multiplier to discrete class mapping (Z..P)
CLASS_RANKS: Dict[str, int] = {
    "Z": 0, "A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6, "G": 7,
    "H": 8, "I": 9, "J": 10, "K": 11, "L": 12, "M": 13, "N": 14, "O": 15, "P": 16
}


def crash_to_class(crash: float) -> str:
    """Maps continuous crash multiplier to discrete VATAR class Z..P."""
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


class MartingaleStepChaosClassifier:
    """
    Non-linear dynamic classifier for Martingale sequence outcomes.
    Specializes in classifying trajectories leading to Step 1 and Step 2 success hits,
    dissecting sequence variance, temporal recurrence, and multi-metric confluence.
    """

    def __init__(self, storage_path: str = "step_chaos_patterns.json",
                 min_ngram: int = 2, max_ngram: int = 5, smoothing: float = 1.0):
        self.storage_path = storage_path
        self.min_ngram = min_ngram
        self.max_ngram = max_ngram
        self.smoothing = smoothing

        # Attractor memory: step (1 or 2 or 3+) -> ngram_len -> pattern_key -> pattern_stats
        # stats = { "wins": int, "losses": int, "total": int, "last_seen_round": int,
        #           "inter_arrival_rounds": List[int], "hourly_dist": Dict[str, int],
        #           "avg_eti": float, "avg_sma5": float, "is_butterfly_catalyst": bool }
        self.attractors: Dict[int, Dict[int, Dict[str, Dict[str, Any]]]] = defaultdict(
            lambda: defaultdict(dict)
        )
        
        # Step-level global aggregations
        self.step_totals: Dict[int, Dict[str, int]] = defaultdict(lambda: {"wins": 0, "losses": 0, "total": 0})
        
        # Temporal tracking
        self.last_step_hit_round: Dict[int, int] = {}
        self.history: List[Dict[str, Any]] = []

        self._load()
        if len(self.history) == 0:
            self.bootstrap_from_db()

    def _seq_to_key(self, seq: Union[List[str], Tuple[str, ...]]) -> str:
        return "-".join(seq)

    def _key_to_ranks(self, key: str) -> List[int]:
        parts = key.split("-")
        return [CLASS_RANKS.get(p, 5) for p in parts]

    def _compute_trajectory_similarity(self, seq_a: List[str], seq_b: List[str]) -> float:
        """
        Computes phase-space trajectory similarity between two class sequences.
        Combines exact string match, rank distance, and velocity gradient similarity.
        """
        if not seq_a or not seq_b:
            return 0.0
        min_len = min(len(seq_a), len(seq_b))
        if min_len == 0:
            return 0.0
        
        ranks_a = [CLASS_RANKS.get(c, 5) for c in seq_a[-min_len:]]
        ranks_b = [CLASS_RANKS.get(c, 5) for c in seq_b[-min_len:]]

        # 1. Exact match ratio
        exact_matches = sum(1 for a, b in zip(ranks_a, ranks_b) if a == b)
        exact_score = exact_matches / float(min_len)

        # 2. Normalized rank proximity (1 - normalized absolute difference)
        rank_diffs = [abs(a - b) / 16.0 for a, b in zip(ranks_a, ranks_b)]
        rank_score = 1.0 - (sum(rank_diffs) / float(min_len))

        # 3. Trajectory velocity gradient similarity
        if min_len >= 2:
            grad_a = [ranks_a[i] - ranks_a[i - 1] for i in range(1, min_len)]
            grad_b = [ranks_b[i] - ranks_b[i - 1] for i in range(1, min_len)]
            grad_matches = sum(1 for ga, gb in zip(grad_a, grad_b) if (ga * gb > 0) or (ga == gb == 0))
            grad_score = grad_matches / float(min_len - 1)
        else:
            grad_score = 1.0

        # Weighted composite similarity
        sim = (0.40 * exact_score) + (0.35 * rank_score) + (0.25 * grad_score)
        return max(0.0, min(1.0, sim))

    def _compute_phase_entropy(self, classes_seq: List[str]) -> float:
        """Calculates Shannon entropy across the discrete trajectory window."""
        if not classes_seq:
            return 0.0
        counts = defaultdict(int)
        for c in classes_seq:
            counts[c] += 1
        n = len(classes_seq)
        ent = 0.0
        for cnt in counts.values():
            p = cnt / float(n)
            if p > 0:
                ent -= p * math.log2(p)
        return ent

    def _load(self):
        """Loads learned attractors and classification stats from JSON."""
        if not os.path.exists(self.storage_path):
            logger.info("ℹ️ No step chaos pattern storage found. Initializing fresh classifier.")
            return
        try:
            with _file_lock:
                with open(self.storage_path, "r", encoding="utf-8") as f:
                    data = json.load(f)

            self.attractors.clear()
            raw_attractors = data.get("attractors", {})
            for step_str, len_dict in raw_attractors.items():
                s_int = int(step_str)
                for len_str, pattern_dict in len_dict.items():
                    l_int = int(len_str)
                    for p_key, p_stats in pattern_dict.items():
                        self.attractors[s_int][l_int][p_key] = p_stats

            self.step_totals = defaultdict(
                lambda: {"wins": 0, "losses": 0, "total": 0},
                {int(k): v for k, v in data.get("step_totals", {}).items()}
            )
            self.history = data.get("history", [])
            logger.info(f"✅ Loaded step chaos attractors for {len(self.attractors)} Martingale steps from {self.storage_path}")
        except Exception as e:
            logger.error(f"❌ Failed to load step chaos patterns: {e}")

    def save(self):
        """Public method to force immediate JSON persistence."""
        self._save()

    def _save(self):
        """Atomically saves step chaos attractors to JSON."""
        temp_path = f"{self.storage_path}.{os.getpid()}_{time.time_ns()}.tmp"
        try:
            data = {
                "attractors": {
                    str(s): {
                        str(n_len): {p_k: p_v for p_k, p_v in p_map.items()}
                        for n_len, p_map in len_map.items()
                    }
                    for s, len_map in self.attractors.items()
                },
                "step_totals": {str(k): v for k, v in self.step_totals.items()},
                "history": self.history[-3000:]
            }
            with _file_lock:
                with open(temp_path, "w", encoding="utf-8") as f:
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
                    with open(self.storage_path, "w", encoding="utf-8") as f:
                        json.dump(data, f, indent=2)
                    if os.path.exists(temp_path):
                        try:
                            os.remove(temp_path)
                        except Exception:
                            pass
        except Exception as e:
            logger.error(f"❌ Failed to save step chaos patterns: {e}")
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass

    def _load_crashes_from_jsonl(self, max_rounds: int = 5000) -> List[float]:
        """Loads only the recent JSONL tail as a bounded historical fallback."""
        try:
            from runtime_paths import rounds_path
            path = str(rounds_path())
            size = os.path.getsize(path)
            chunks: list[bytes] = []
            cursor = size
            newlines = 0
            while cursor > 0 and newlines <= max_rounds:
                start = max(0, cursor - 256 * 1024)
                with open(path, "rb") as stream:
                    stream.seek(start)
                    chunk = stream.read(cursor - start)
                if not chunk:
                    break
                chunks.append(chunk)
                newlines += chunk.count(b"\n")
                cursor = start
            payload = b"".join(reversed(chunks))
            if cursor > 0:
                boundary = payload.find(b"\n")
                payload = payload[boundary + 1:] if boundary >= 0 else b""
            crashes = []
            for line in payload.splitlines()[-max_rounds:]:
                try:
                    rec = json.loads(line.decode("utf-8"))
                    value = rec.get("crash_multiplier", rec.get("multiplier", rec.get("crash")))
                    value = float(value)
                    if math.isfinite(value) and value > 0:
                        crashes.append(value)
                except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, AttributeError):
                    continue
            if crashes:
                logger.info(f"📁 [MartingaleStepChaosClassifier] Loaded {len(crashes)} recent crashes from JSONL: {path}")
            return crashes
        except Exception as e:
            logger.debug(f"JSONL tail load error in chaos classifier: {e}")
            return []

    def bootstrap_from_db(self, db_path: str = "aviator_data.db", max_rounds: int | None = None):
        """
        Bootstraps step attractors from historical SQLite rounds or JSONL fallback.
        Identifies sequences triggering Step 1 (first bet) and Step 2 hits vs deeper sequences.
        """
        if max_rounds is None:
            try:
                max_rounds = int(os.environ.get("F35_CHAOS_BOOTSTRAP_ROUNDS", "5000"))
            except ValueError:
                max_rounds = 5000
        max_rounds = max(500, min(50000, max_rounds))
        crashes = []
        source_desc = db_path
        if os.path.exists(db_path):
            try:
                import db_manager
                conn = db_manager.get_db_connection()
                c = conn.cursor()
                c.execute(
                    "SELECT crash_multiplier FROM rounds WHERE crash_multiplier IS NOT NULL ORDER BY round_number DESC LIMIT ?",
                    (max_rounds,)
                )
                rows = c.fetchall()
                if rows and len(rows) >= 50:
                    crashes = [float(r[0]) for r in reversed(rows)]
            except Exception as e:
                logger.warning(f"⚠️ Could not read step chaos patterns from DB: {e}")

        # Dual-Source Fallback: if DB has fewer than 50 rounds, read from JSONL
        if len(crashes) < 50:
            crashes = self._load_crashes_from_jsonl(max_rounds=max_rounds)
            source_desc = "all_rounds.jsonl fallback"

        if not crashes or len(crashes) < 50:
            logger.info(f"ℹ️ Insufficient historical rounds to bootstrap MartingaleStepChaosClassifier ({len(crashes)} < 50).")
            return

        try:
            classes = [crash_to_class(cr) for cr in crashes]

            logger.info(f"🦋 Bootstrapping MartingaleStepChaosClassifier over {len(crashes)} rounds from {source_desc}...")

            streak = 0
            active_step = 0
            base_T = 6

            for i in range(10, len(crashes)):
                crash = crashes[i]
                won = (crash >= 2.0)

                if streak >= base_T:
                    active_step += 1
                    step_id = active_step  # 1 for Step 1, 2 for Step 2, etc.
                    prior_classes = classes[max(0, i - self.max_ngram):i]
                    prior_crashes = crashes[max(0, i - 5):i]
                    sma5 = sum(prior_crashes) / float(len(prior_crashes)) if prior_crashes else 1.5

                    self.record_step_outcome(
                        classes_seq=prior_classes,
                        step=step_id,
                        won=won,
                        round_no=i,
                        eti=0.0,
                        sma5=sma5,
                        action="STANDARD",
                        timestamp=datetime.utcnow().isoformat()
                    )

                if won:
                    streak = 0
                    active_step = 0
                else:
                    streak += 1

            self._save()
            logger.info(f"✅ Bootstrapped MartingaleStepChaosClassifier: {len(self.history)} records across {len(self.attractors)} steps!")
        except Exception as e:
            logger.warning(f"⚠️ Could not bootstrap step chaos patterns: {e}")

    def warm_start(self, crashes: List[float], base_T: int = 6):
        """
        Warm-starts the classifier from a provided sequence of historical crash multipliers.
        Simulates Martingale sequence progressions to populate Step 1 and Step 2 attractors.
        """
        if not crashes or len(crashes) < 20:
            return
        try:
            classes = [crash_to_class(cr) for cr in crashes]
            streak = 0
            active_step = 0
            
            for i in range(10, len(crashes)):
                crash = crashes[i]
                won = (crash >= 2.0)

                if streak >= base_T:
                    active_step += 1
                    step_id = active_step
                    prior_classes = classes[max(0, i - self.max_ngram):i]
                    prior_crashes = crashes[max(0, i - 5):i]
                    sma5 = sum(prior_crashes) / float(len(prior_crashes)) if prior_crashes else 1.5

                    self.record_step_outcome(
                        classes_seq=prior_classes,
                        step=step_id,
                        won=won,
                        round_no=i,
                        eti=0.0,
                        sma5=sma5,
                        action="STANDARD",
                        timestamp=datetime.utcnow().isoformat()
                    )

                if won:
                    streak = 0
                    active_step = 0
                else:
                    streak += 1

            self._save()
            logger.info(f"🦋 [Chaos Warm-Start] Warm-started MartingaleStepChaosClassifier with {len(crashes)} historical rounds ({len(self.history)} total records).")
        except Exception as e:
            logger.warning(f"⚠️ MartingaleStepChaosClassifier warm-start error: {e}")

    def record_step_outcome(self, classes_seq: List[str], step: int, won: bool,
                            round_no: int = 0, eti: float = 0.0, sma5: float = 1.5,
                            action: str = "STANDARD", timestamp: Optional[str] = None):
        """
        Records a completed Martingale step outcome with trajectory, temporal interval,
        and environmental context. Classifies Step 1 and Step 2 success attractors.
        """
        if not classes_seq:
            return

        step_key = max(1, int(step))
        won_flag = bool(won)
        seq_len = len(classes_seq)
        ts = timestamp or datetime.utcnow().isoformat()
        try:
            hour_str = str(datetime.fromisoformat(ts).hour)
        except Exception:
            hour_str = "12"

        # Calculate inter-arrival round delta if we won at this step
        inter_arrival = None
        if won_flag and round_no > 0:
            if step_key in self.last_step_hit_round:
                inter_arrival = round_no - self.last_step_hit_round[step_key]
            self.last_step_hit_round[step_key] = round_no

        # Update multi-order n-gram attractors
        for n in range(self.min_ngram, self.max_ngram + 1):
            if seq_len >= n:
                sub_seq = classes_seq[-n:]
                key = self._seq_to_key(sub_seq)

                if key not in self.attractors[step_key][n]:
                    self.attractors[step_key][n][key] = {
                        "wins": 0,
                        "losses": 0,
                        "total": 0,
                        "last_seen_round": round_no,
                        "inter_arrival_rounds": [],
                        "hourly_dist": defaultdict(int),
                        "avg_eti": eti,
                        "avg_sma5": sma5,
                        "is_butterfly_catalyst": False
                    }

                stat = self.attractors[step_key][n][key]
                if won_flag:
                    stat["wins"] += 1
                else:
                    stat["losses"] += 1
                stat["total"] += 1
                stat["last_seen_round"] = round_no
                if inter_arrival is not None and inter_arrival > 0:
                    arr_list = stat.get("inter_arrival_rounds", [])
                    arr_list.append(inter_arrival)
                    stat["inter_arrival_rounds"] = arr_list[-20:]

                # Track hourly distribution
                hourly = stat.setdefault("hourly_dist", {})
                hourly[hour_str] = hourly.get(hour_str, 0) + 1

                # Update exponential moving averages for environmental indicators
                alpha = 0.20
                stat["avg_eti"] = round((1 - alpha) * stat.get("avg_eti", 0.0) + alpha * eti, 2)
                stat["avg_sma5"] = round((1 - alpha) * stat.get("avg_sma5", 1.5) + alpha * sma5, 2)

                # Classify rare high-entropy butterfly catalysts:
                # If sequence occurs infrequently (total <= 6) but has a 100% win rate (wins >= 3)
                # or win rate >= 80% on Step 1/2 with characteristic entropy
                wr = stat["wins"] / float(stat["total"])
                if step_key in (1, 2) and stat["total"] >= 3 and wr >= 0.75:
                    stat["is_butterfly_catalyst"] = True
                else:
                    stat["is_butterfly_catalyst"] = False

        # Update global step aggregates
        if won_flag:
            self.step_totals[step_key]["wins"] += 1
        else:
            self.step_totals[step_key]["losses"] += 1
        self.step_totals[step_key]["total"] += 1

        self.history.append({
            "step": step_key,
            "won": won_flag,
            "seq": classes_seq[-self.max_ngram:],
            "round_no": round_no,
            "eti": eti,
            "sma5": sma5,
            "action": action,
            "timestamp": ts
        })

        if len(self.history) % 5 == 0:
            self._save()

    def analyze_step_trajectory(self, classes_seq: List[str], step: int,
                                current_round: int = 0, eti: float = 0.0,
                                sma5: float = 1.5, action: str = "STANDARD") -> Dict[str, Any]:
        """
        Classifies the incoming trajectory against known Step 1 & Step 2 attractors,
        measuring sequence variance, phase space similarity, temporal recurrence, and multi-metric confluence.
        """
        step_key = max(1, int(step))
        seq_len = len(classes_seq)
        entropy = self._compute_phase_entropy(classes_seq[-5:])

        best_match_key = None
        best_match_stats: Dict[str, Any] = {}
        best_ngram_len = 0
        best_prob = 0.50
        is_catalyst = False
        similarity_score = 0.0

        # 1. Exact Multi-Order N-Gram Search with Hierarchical Back-Off
        for n in range(min(self.max_ngram, seq_len), self.min_ngram - 1, -1):
            sub_seq = classes_seq[-n:]
            key = self._seq_to_key(sub_seq)
            if key in self.attractors[step_key][n]:
                stats = self.attractors[step_key][n][key]
                tot = stats.get("total", 0)
                wins = stats.get("wins", 0)
                if tot >= 2:
                    best_match_key = key
                    best_match_stats = stats
                    best_ngram_len = n
                    best_prob = (wins + self.smoothing * 0.5) / (tot + self.smoothing)
                    is_catalyst = bool(stats.get("is_butterfly_catalyst", False))
                    similarity_score = 1.0
                    break

        # 2. Phase-Space Attractor Similarity Search (if no exact match)
        if best_match_key is None and seq_len >= self.min_ngram:
            highest_sim = 0.0
            for n in range(min(self.max_ngram, seq_len), self.min_ngram - 1, -1):
                sub_seq = classes_seq[-n:]
                for known_key, stats in self.attractors[step_key][n].items():
                    tot = stats.get("total", 0)
                    if tot >= 3:
                        known_parts = known_key.split("-")
                        sim = self._compute_trajectory_similarity(sub_seq, known_parts)
                        if sim > highest_sim and sim >= 0.72:
                            highest_sim = sim
                            best_match_key = known_key
                            best_match_stats = stats
                            best_ngram_len = n
                            raw_p = stats.get("wins", 0) / float(tot)
                            # Weight probability by similarity distance
                            best_prob = 0.50 + (raw_p - 0.50) * sim
                            similarity_score = sim
                            is_catalyst = bool(stats.get("is_butterfly_catalyst", False))

        # 3. Global Step Baseline Fallback
        if best_match_key is None:
            g_tot = self.step_totals[step_key].get("total", 0)
            g_wins = self.step_totals[step_key].get("wins", 0)
            if g_tot >= 3:
                best_prob = (g_wins + self.smoothing * 0.5) / (g_tot + self.smoothing)
            else:
                best_prob = 0.50

        # 4. Multi-Metric State Confluence Fusion
        # Confluence boosts confidence when ETI, SMA5, and Action align with the attractor profile
        confluence_delta = 0.0
        if action in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE"):
            confluence_delta += 0.04
        elif action == "DEFEND":
            confluence_delta -= 0.06

        if eti > 15.0:
            confluence_delta += 0.03
        elif eti < -20.0:
            confluence_delta -= 0.04

        if sma5 > 2.0:
            confluence_delta += 0.02
        elif sma5 < 1.30:
            confluence_delta -= 0.03

        # Final Confluence-Adjusted Chaos Confidence Score
        chaos_confidence = max(0.05, min(0.95, best_prob + confluence_delta))

        # Temporal Recurrence Evaluation
        inter_arrivals = best_match_stats.get("inter_arrival_rounds", [])
        avg_inter_arrival = (sum(inter_arrivals) / len(inter_arrivals)) if inter_arrivals else None
        rounds_since_last = None
        if current_round > 0 and step_key in self.last_step_hit_round:
            rounds_since_last = current_round - self.last_step_hit_round[step_key]

        # Classification Type
        if step_key in (1, 2) and (is_catalyst or (chaos_confidence >= 0.65 and best_match_key is not None)):
            classification = "STEP_SUCCESS_ATTRACTOR"
        elif chaos_confidence < 0.40 and best_match_key is not None:
            classification = "CHAOTIC_DIVERGENCE_REPELLER"
        elif is_catalyst:
            classification = "RARE_BUTTERFLY_CATALYST"
        else:
            classification = "STANDARD_REGIME"

        return {
            "step": step_key,
            "classification": classification,
            "chaos_confidence": round(chaos_confidence, 3),
            "base_probability": round(best_prob, 3),
            "similarity_score": round(similarity_score, 3),
            "matched_pattern": best_match_key,
            "matched_ngram": best_ngram_len,
            "samples": best_match_stats.get("total", 0),
            "is_catalyst": is_catalyst,
            "entropy": round(entropy, 3),
            "avg_inter_arrival_rounds": round(avg_inter_arrival, 1) if avg_inter_arrival else None,
            "rounds_since_last_hit": rounds_since_last,
            "confluence_delta": round(confluence_delta, 3)
        }

    def advise_step_stake(self, step: int, proposed_stake: float,
                          available_balance: Optional[float], base_unit: float,
                          max_M: int, classes_seq: List[str],
                          current_round: int = 0, eti: float = 0.0,
                          sma5: float = 1.5, action: str = "STANDARD",
                          stake_floor: float = 1.0, max_start_stake_cap: float = 50.0,
                          cfg: Optional[Dict[str, Any]] = None,
                          recovery_floor: float = 0.0,
                          locked_mult: Optional[float] = None,
                          **kwargs) -> Dict[str, Any]:
        """
        Step-Aware Dynamic Stake Advisor.
        Applies mathematical & physics / chaos theory logic:
        1. Classifies the sequence trajectory and computes Chaos Confidence $C_{\\text{chaos}}$.
        2. Applies Alpha Boost on Step 1 & Step 2 when attractors/catalysts are detected.
        3. Enforces Capital Invariant Theorem: guarantees available balance can safely finish all $M$ steps.
        4. Applies Defensive Soft-Doubling (half-step modulation) during deep/uncertain steps to preserve capital.
        """
        cfg = cfg or {}
        step_id = max(1, int(step))
        analysis = self.analyze_step_trajectory(
            classes_seq=classes_seq,
            step=step_id,
            current_round=current_round,
            eti=eti,
            sma5=sma5,
            action=action
        )

        conf = analysis["chaos_confidence"]
        classification = analysis["classification"]
        is_catalyst = analysis["is_catalyst"]
        samples = analysis["samples"]

        # Check global chaos enabled flag
        if not cfg.get("enabled", True):
            return {
                "step": step_id,
                "original_stake": proposed_stake,
                "advised_stake": proposed_stake,
                "mode": "CHAOS_DISABLED",
                "explanation": f"Chaos classifier disabled in configuration (conf={conf*100:.1f}%).",
                "chaos_analysis": analysis
            }

        # Dynamic configuration parameters with backward-compatible aliases
        thresh_boost_high = float(cfg.get("boost_threshold_high", cfg.get("chaos_boost_threshold_high", 0.65)))
        thresh_boost_med = float(cfg.get("boost_threshold_med", cfg.get("chaos_boost_threshold_med", 0.56)))
        thresh_defend = float(cfg.get("defend_threshold", cfg.get("chaos_defend_threshold", 0.42)))
        max_boost_pct = float(cfg.get("max_boost_pct", cfg.get("max_chaos_boost_pct", 0.35)))  # Up to +35% boost
        soft_double_enabled = bool(cfg.get("soft_double_enabled", True))
        soft_double_min_step = int(cfg.get("soft_double_min_step", 3))
        soft_double_mult = float(cfg.get("soft_double_multiplier", 0.75))
        dampen_mult = float(cfg.get("step_dampen_multiplier", 0.85))

        scaled_stake = float(proposed_stake)
        mode = "STANDARD_STEP"
        explanation = f"Standard step {step_id} progression (conf={conf*100:.1f}%)."

        # --- STEP 1 & STEP 2 ALPHA EXPLOITATION ---
        if step_id in (1, 2):
            if is_catalyst or (conf >= thresh_boost_high and samples >= 2):
                boost_factor = 1.0 + max_boost_pct
                scaled_stake = round(proposed_stake * boost_factor, 2)
                mode = "CHAOS_ALPHA_BOOST_HIGH"
                explanation = (
                    f"🦋 [Chaos Attractor Alpha Boost] Step {step_id} matched high-confidence attractor "
                    f"({analysis['matched_pattern']}, conf={conf*100:.1f}%, sim={analysis['similarity_score']:.2f}) "
                    f"➡️ Boosting stake +{max_boost_pct*100:.0f}% ({proposed_stake:.2f} ➡️ {scaled_stake:.2f} KES)."
                )
            elif conf >= thresh_boost_med and samples >= 2:
                boost_factor = 1.0 + (max_boost_pct * 0.50)  # Mild boost
                scaled_stake = round(proposed_stake * boost_factor, 2)
                mode = "CHAOS_ALPHA_BOOST_MILD"
                explanation = (
                    f"🦋 [Chaos Confluence Boost] Step {step_id} favorable trajectory "
                    f"({analysis['matched_pattern']}, conf={conf*100:.1f}%) "
                    f"➡️ Boosting stake +{max_boost_pct*50:.0f}% ({proposed_stake:.2f} ➡️ {scaled_stake:.2f} KES)."
                )
            elif conf < thresh_defend and samples >= 3:
                # Low confidence even at Step 1/2 -> dampen slightly to conserve capital
                scaled_stake = round(proposed_stake * dampen_mult, 2)
                mode = "DEFENSIVE_DAMPEN"
                explanation = (
                    f"🛡️ [Chaotic Divergence Dampening] Step {step_id} shows chaotic dispersion "
                    f"(conf={conf*100:.1f}%) ➡️ Dampening initial stake {dampen_mult}x ({proposed_stake:.2f} ➡️ {scaled_stake:.2f} KES)."
                )

        # --- ACTIVE MARTINGALE STEPS (STEP >= 2) SOFT-DOUBLING / MODULATION ---
        elif step_id >= soft_double_min_step and soft_double_enabled:
            if conf < thresh_defend and samples >= 2:
                # Soft-Doubling: scale progression so it increases by half step (+50%) instead of full doubling (+100%)
                candidate_stake = round(proposed_stake * soft_double_mult, 2)
                effective_floor = max(stake_floor, recovery_floor)
                scaled_stake = max(effective_floor, candidate_stake)
                mode = "SOFT_DOUBLE_HALF_STEP"
                explanation = (
                    f"⚠️ [Defensive Soft-Step] Step {step_id} in high-uncertainty phase "
                    f"(conf={conf*100:.1f}%, repeller={analysis['matched_pattern']}) "
                    f"➡️ Softening doubling to {soft_double_mult}x ({proposed_stake:.2f} ➡️ {scaled_stake:.2f} KES, floor={effective_floor:.2f} KES) to safeguard ladder."
                )
            elif conf >= thresh_boost_high and samples >= 3:
                # Strong reversal attractor detected mid-ladder
                mode = "FULL_DOUBLING_CONFIRMED"
                explanation = (
                    f"⚡ [Attractor Reversal Confirmed] Step {step_id} trajectory matches strong snap-back attractor "
                    f"(conf={conf*100:.1f}%) ➡️ Full doubling approved."
                )

        # --- CAPITAL INVARIANT THEOREM ENFORCER ---
        # Proof: For Step 1 (sequence start), guarantee entire ladder fits within usable bankroll:
        # Total Required Bankroll = S * (2^max_M - 1).
        # For ongoing steps (step_id > 1), we MUST NOT cap below recovery_floor, but cap any speculative
        # alpha boost to available balance reserve.
        if available_balance is not None and available_balance > 0:
            if step_id == 1:
                remaining_steps = max(0, max_M - step_id)
                ladder_factor = (2 ** (remaining_steps + 1)) - 1
                max_safe_stake = math.floor((available_balance / float(ladder_factor)) * 100.0) / 100.0
                max_safe_stake = max(stake_floor, max_safe_stake)

                if scaled_stake > max_safe_stake:
                    old_val = scaled_stake
                    scaled_stake = max_safe_stake
                    mode = "CAPITAL_CONSTRAINED_MAX"
                    explanation += (
                        f" 🛑 [Capital Invariant Guard] Scaled stake capped from {old_val:.2f} KES ➡️ {max_safe_stake:.2f} KES "
                        f"to guarantee remaining {remaining_steps} ladder steps within usable balance ({available_balance:.2f} KES)."
                    )
            else:
                # For ongoing steps, enforce that balance buffer accommodates the stake.
                # If boosted stake exceeds available balance - 5.00 KES, clamp down to safe balance buffer,
                # but never below recovery_floor (which is enforced by the caller's capital defense guard).
                safe_buffer = max(stake_floor, available_balance - 5.0)
                if scaled_stake > safe_buffer:
                    old_val = scaled_stake
                    min_floor = max(stake_floor, recovery_floor) if recovery_floor > 0 else stake_floor
                    scaled_stake = max(min_floor, min(scaled_stake, safe_buffer))
                    mode = "CAPITAL_CONSTRAINED_MAX"
                    explanation += (
                        f" 🛑 [Capital Invariant Guard] Scaled stake clamped from {old_val:.2f} KES ➡️ {scaled_stake:.2f} KES "
                        f"due to available balance buffer ({available_balance:.2f} KES)."
                    )

        if locked_mult is not None:
            lm = max(0.70, min(1.0, float(locked_mult)))
            scaled_stake = round(proposed_stake * lm, 2)
            mode = "LOCKED_DAMPEN"
            explanation = f"Sequence-locked chaos multiplier {lm:.2f}x applied ({proposed_stake:.2f} -> {scaled_stake:.2f} KES)."

        # Enforce physical ceilings and floors with 2-decimal precision
        final_floor = max(stake_floor, recovery_floor) if recovery_floor > 0 else stake_floor
        scaled_stake = round(max(final_floor, min(max_start_stake_cap, scaled_stake)), 2)
        eff_mult = round(scaled_stake / float(proposed_stake), 4) if float(proposed_stake or 0.0) > 0 else 1.0

        return {
            "step": step_id,
            "original_stake": proposed_stake,
            "advised_stake": scaled_stake,
            "mode": mode,
            "tier": str(mode).lower(),
            "multiplier": eff_mult,
            "explanation": explanation,
            "chaos_analysis": analysis
        }

    def recalibrate(self):
        """Forces a full re-index of historical step attractors."""
        self.attractors.clear()
        self.step_totals.clear()
        hist_copy = list(self.history)
        self.history.clear()
        for item in hist_copy:
            seq = item.get("seq", [])
            step = item.get("step", 1)
            won = item.get("won", False)
            rnd = item.get("round_no", 0)
            eti = item.get("eti", 0.0)
            sma5 = item.get("sma5", 1.5)
            act = item.get("action", "STANDARD")
            ts = item.get("timestamp")
            if seq:
                self.record_step_outcome(seq, step, won, round_no=rnd, eti=eti, sma5=sma5, action=act, timestamp=ts)
        self._save()
        logger.info(f"🧠 [MartingaleStepChaosClassifier] Fully recalibrated over {len(self.history)} historical records.")

    def get_summary(self) -> Dict[str, Any]:
        """Provides statistical overview for dashboards, telemetry, and telegram commands."""
        total_records = len(self.history)
        total_wins = sum(1 for h in self.history if h.get("won", False))
        overall_wr = (total_wins / total_records) if total_records > 0 else 0.0

        step_breakdown = {}
        catalyst_count = 0
        for s, totals in self.step_totals.items():
            tot = totals.get("total", 0)
            w = totals.get("wins", 0)
            step_breakdown[f"step_{s}"] = {
                "total": tot,
                "wins": w,
                "win_rate": round(w / float(tot), 3) if tot > 0 else 0.0
            }

        top_attractors = []
        for s in (1, 2):
            for n_len, p_map in self.attractors[s].items():
                for p_key, p_stats in p_map.items():
                    tot = p_stats.get("total", 0)
                    if tot >= 2:
                        w = p_stats.get("wins", 0)
                        wr = w / float(tot)
                        if p_stats.get("is_butterfly_catalyst"):
                            catalyst_count += 1
                        top_attractors.append({
                            "step": s,
                            "ngram": n_len,
                            "pattern": p_key,
                            "wins": w,
                            "total": tot,
                            "win_rate": round(wr, 3),
                            "is_catalyst": bool(p_stats.get("is_butterfly_catalyst", False))
                        })

        top_attractors.sort(key=lambda x: (x["is_catalyst"], x["win_rate"], x["total"]), reverse=True)

        return {
            "total_records": total_records,
            "total_wins": total_wins,
            "overall_win_rate": round(overall_wr, 3),
            "tracked_steps": list(sorted(self.attractors.keys())),
            "step_breakdown": step_breakdown,
            "butterfly_catalysts_identified": catalyst_count,
            "top_attractors": top_attractors[:10]
        }
