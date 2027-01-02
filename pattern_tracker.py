# -*- coding: utf-8 -*-
"""
Pre-Cursor Pattern Tracker (Zero-Dependency Pure Python Implementation)

Tracks multi-dimensional state trajectories for the 10 rounds preceding each
multiplier class (2.0x, 3.0x, 5.0x, 10.0x, 20.0x, 50.0x, 100.0x).
Builds statistical prototype trajectories using online Welford updates, evaluates
trajectory convergence points (10th, 8th, 5th round prior to arrival), calculates
positional consistency, computes cosine similarities, and sieves false signals.
"""

import os
import json
import math
import time
import shutil
import logging
import threading
from collections import deque
from typing import Dict, List, Optional, Tuple, Any

logger = logging.getLogger("PreCursorPatternTracker")
_save_lock = threading.Lock()


def _dot(v1: List[float], v2: List[float]) -> float:
    """Computes dot product of two vectors."""
    return sum(x * y for x, y in zip(v1, v2))


def _norm(v: List[float]) -> float:
    """Computes L2 norm (magnitude) of a vector."""
    return math.sqrt(sum(x * x for x in v))


def _cosine_similarity(v1: List[float], v2: List[float]) -> float:
    """Computes cosine similarity between two vectors in [-1.0, 1.0], bounded to [0.0, 1.0]."""
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    n1 = _norm(v1)
    n2 = _norm(v2)
    if n1 < 1e-9 or n2 < 1e-9:
        return 0.0
    val = _dot(v1, v2) / (n1 * n2)
    return max(0.0, min(1.0, (val + 1.0) / 2.0))


def _euclidean_similarity(v1: List[float], v2: List[float]) -> float:
    """Computes normalized inverse Euclidean distance similarity in [0.0, 1.0]."""
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    dist_sq = sum((x - y) ** 2 for x, y in zip(v1, v2))
    dim = len(v1)
    # Normalize by dimensionality
    rms = math.sqrt(dist_sq / max(1, dim))
    return 1.0 / (1.0 + rms)


class PreCursorPatternTracker:
    def __init__(
        self,
        feature_dim: Optional[int] = None,
        window_size: int = 10,
        storage_path: Optional[str] = None,
        classes: Optional[List[float]] = None,
        min_occurrences: int = 10,
    ):
        self.feature_dim = feature_dim
        self.window_size = window_size
        if storage_path is None:
            try:
                from runtime_paths import patterns_path as _rp_patterns_path
                storage_path = str(_rp_patterns_path())
            except Exception:
                storage_path = "patterns.json"
        self.storage_path = storage_path
        self.classes = sorted(classes or [2.0, 3.0, 5.0, 10.0, 20.0, 50.0, 100.0])
        self.min_occurrences = min_occurrences

        # Core state per class:
        # prototype: list of window_size feature vectors (each of length feature_dim)
        # variance: list of window_size feature vectors of variance
        self.prototypes: Dict[float, Optional[List[List[float]]]] = {cls: None for cls in self.classes}
        self.variances: Dict[float, Optional[List[List[float]]]] = {cls: None for cls in self.classes}
        self.counts: Dict[float, int] = {cls: 0 for cls in self.classes}
        
        # Step-level consistency score (position 0 = 10 rounds before, position 9 = 1 round before)
        self.step_consistencies: Dict[float, List[float]] = {cls: [0.0] * window_size for cls in self.classes}
        
        # Tracking at what point (lookback index) pattern consistency typically begins
        # Histogram of convergence start positions: index 0 (10 rounds prior) to 9 (1 round prior)
        self.convergence_histograms: Dict[float, List[int]] = {cls: [0] * window_size for cls in self.classes}
        
        # Outcome tracking for pattern-backed bets
        self.win_counts: Dict[float, int] = {cls: 0 for cls in self.classes}
        self.loss_counts: Dict[float, int] = {cls: 0 for cls in self.classes}
        
        # Adaptive thresholds per class (dynamically adjusted based on empirical win rates)
        self.class_thresholds: Dict[float, float] = {cls: 0.60 for cls in self.classes}

        # Recent sequence buffer for validation & backtest calibration
        self.recent_sequences: Dict[float, deque] = {cls: deque(maxlen=50) for cls in self.classes}

        # Sieve filtering calibration parameters (calibrated to 0.60 / 0.50 for active exploitation)
        self.similarity_threshold: float = 0.60
        self.min_confidence_to_bet: float = 0.50

        self._load()

    def _load(self):
        """Loads pattern prototypes and statistics from persistent disk storage."""
        if not os.path.exists(self.storage_path):
            logger.info(f"ℹ️ No existing pattern storage found at {self.storage_path}. Starting clean.")
            return

        try:
            with open(self.storage_path, "r", encoding="utf-8", errors="ignore") as f:
                data = json.load(f)

            calib = data.get("_calibration", {})
            self.similarity_threshold = float(calib.get("similarity_threshold", self.similarity_threshold))
            self.min_confidence_to_bet = float(calib.get("min_confidence_to_bet", self.min_confidence_to_bet))

            for cls in self.classes:
                key = str(cls)
                if key in data:
                    c_data = data[key]
                    self.counts[cls] = int(c_data.get("count", 0))
                    self.win_counts[cls] = int(c_data.get("win_count", 0))
                    self.loss_counts[cls] = int(c_data.get("loss_count", 0))
                    
                    proto = c_data.get("prototype")
                    if proto and len(proto) == self.window_size:
                        self.prototypes[cls] = proto
                        if self.feature_dim is None and len(proto) > 0:
                            self.feature_dim = len(proto[0])
                            
                    var = c_data.get("variance")
                    if var and len(var) == self.window_size:
                        self.variances[cls] = var
                        
                    step_c = c_data.get("step_consistencies")
                    if step_c and len(step_c) == self.window_size:
                        self.step_consistencies[cls] = step_c
                        
                    conv_h = c_data.get("convergence_histogram")
                    if conv_h and len(conv_h) == self.window_size:
                        self.convergence_histograms[cls] = conv_h
                        
                    cls_thresh = c_data.get("adaptive_threshold")
                    if cls_thresh is not None:
                        self.class_thresholds[cls] = float(cls_thresh)

            logger.info(f"✅ Loaded precursor pattern prototypes for {len(self.classes)} multiplier classes from {self.storage_path}")
        except Exception as e:
            logger.error(f"❌ Failed to load patterns from {self.storage_path}: {e}")

    def save(self):
        """Persists learned prototypes and pattern statistics to disk safely and atomically."""
        with _save_lock:
            try:
                data: Dict[str, Any] = {
                    "_calibration": {
                        "similarity_threshold": self.similarity_threshold,
                        "min_confidence_to_bet": self.min_confidence_to_bet,
                        "window_size": self.window_size
                    }
                }

                for cls in self.classes:
                    key = str(cls)
                    proto = self.prototypes[cls]
                    var = self.variances[cls]
                    data[key] = {
                        "count": self.counts[cls],
                        "win_count": self.win_counts[cls],
                        "loss_count": self.loss_counts[cls],
                        "win_rate": (self.win_counts[cls] / max(1, self.win_counts[cls] + self.loss_counts[cls])),
                        "adaptive_threshold": self.class_thresholds.get(cls, self.similarity_threshold),
                        "prototype": proto,
                        "variance": var,
                        "step_consistencies": self.step_consistencies[cls],
                        "convergence_histogram": self.convergence_histograms[cls]
                    }

                parent_dir = os.path.dirname(os.path.abspath(self.storage_path))
                if parent_dir:
                    os.makedirs(parent_dir, exist_ok=True)
                tmp_path = f"{self.storage_path}.tmp"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)

                # Attempt atomic replace with retries for Windows file locking
                replaced = False
                for attempt in range(4):
                    try:
                        os.replace(tmp_path, self.storage_path)
                        replaced = True
                        break
                    except (PermissionError, OSError):
                        time.sleep(0.05 * (attempt + 1))

                # If atomic replace is still blocked on Windows, fallback to safe direct write
                if not replaced:
                    try:
                        with open(self.storage_path, "w", encoding="utf-8") as f:
                            json.dump(data, f, indent=2)
                        if os.path.exists(tmp_path):
                            try:
                                os.remove(tmp_path)
                            except Exception:
                                pass
                    except Exception as fallback_err:
                        logger.error(f"❌ Direct write fallback failed for {self.storage_path}: {fallback_err}")

                logger.debug(f"💾 Saved pattern prototypes successfully to {self.storage_path}")
            except Exception as e:
                logger.error(f"❌ Failed to persist patterns to {self.storage_path}: {e}")

    def record_bet_outcome(self, cls: float, outcome_win: bool):
        """
        Records the actual bet outcome (win/loss) for a bet placed on multiplier class `cls`.
        Dynamically refines per-class win rates, adapts class similarity thresholds, and persists state.
        """
        tracked = [c for c in self.classes if c <= cls]
        if not tracked:
            return
        target_cls = max(tracked)

        if outcome_win:
            self.win_counts[target_cls] += 1
        else:
            self.loss_counts[target_cls] += 1

        total = self.win_counts[target_cls] + self.loss_counts[target_cls]
        wr = self.win_counts[target_cls] / max(1, total)

        # Adaptive Threshold Adjustment based on empirical feedback:
        # High win rate (>= 60%) allows slightly more opportunistic threshold (-0.03)
        # Poor win rate (< 40%) tightens threshold (+0.05) to eliminate false flags
        if total >= 30:
            base_thresh = self.similarity_threshold
            if wr >= 0.60:
                self.class_thresholds[target_cls] = max(0.60, base_thresh - 0.04)
            elif wr < 0.40:
                self.class_thresholds[target_cls] = min(0.85, base_thresh + 0.05)
            else:
                self.class_thresholds[target_cls] = base_thresh

        logger.info(
            f"🧠 [Pattern Tracker Outcome] Class {target_cls}x bet outcome recorded: "
            f"{'WON' if outcome_win else 'LOST'} | WinRate={wr*100:.1f}% ({self.win_counts[target_cls]}/{total}) | "
            f"Adaptive Threshold={self.class_thresholds.get(target_cls, self.similarity_threshold):.2f}"
        )
        self.save()

    def get_adaptive_threshold(self, cls: float, regime_action: str = "STANDARD") -> Tuple[float, float]:
        """
        Returns (dynamic_similarity_threshold, dynamic_min_confidence) for class `cls`,
        incorporating empirical win rate adjustments and market regime relaxation.
        """
        base_thresh = self.class_thresholds.get(cls, self.similarity_threshold)
        min_conf = self.min_confidence_to_bet

        # Regime-aware threshold modulation
        if regime_action == "EXPLOIT_AGGRESSIVE":
            base_thresh = max(0.50, base_thresh - 0.08)
            min_conf = max(0.35, min_conf - 0.12)
        elif regime_action == "EXPLOIT_MILD":
            base_thresh = max(0.55, base_thresh - 0.04)
            min_conf = max(0.40, min_conf - 0.08)
        elif regime_action in ("DEFENSIVE", "HARD_DEFENSE", "DEFEND"):
            base_thresh = min(0.85, base_thresh + 0.05)
            min_conf = min(0.75, min_conf + 0.08)

        return base_thresh, min_conf

    def add_sequence(
        self,
        cls: float,
        sequence: List[List[float]],
        outcome_win: Optional[bool] = None,
        auto_save: bool = True
    ):
        """
        Records a 10-step trajectory observed before class `cls` occurred.
        Updates the running online prototype matrix, variance matrix, step consistencies,
        and convergence histogram using incremental Welford averaging.
        """
        if cls not in self.classes:
            # Map to closest tracked threshold floor
            tracked = [c for c in self.classes if c <= cls]
            if not tracked:
                return
            cls = max(tracked)

        if len(sequence) != self.window_size:
            logger.warning(f"⚠️ Sequence length {len(sequence)} does not match window size {self.window_size}. Skipping.")
            return

        dim = len(sequence[0])
        if self.feature_dim is None:
            self.feature_dim = dim

        self.counts[cls] += 1
        n = self.counts[cls]
        self.recent_sequences[cls].append(sequence)

        if outcome_win is True:
            self.win_counts[cls] += 1
        elif outcome_win is False:
            self.loss_counts[cls] += 1

        # Initialize prototype and variance if first observation
        if self.prototypes[cls] is None:
            self.prototypes[cls] = [[val for val in step_vec] for step_vec in sequence]
            self.variances[cls] = [[0.0] * dim for _ in range(self.window_size)]
            self.step_consistencies[cls] = [1.0] * self.window_size
            if auto_save:
                self.save()
            return

        proto = self.prototypes[cls]
        var = self.variances[cls]
        alpha = 1.0 / float(n)

        step_sims = []
        for t in range(self.window_size):
            step_vec = sequence[t]
            cur_proto_step = proto[t]
            cur_var_step = var[t]

            # Step similarity against existing prototype
            sim_t = _cosine_similarity(step_vec, cur_proto_step)
            step_sims.append(sim_t)

            # Update step consistency EMA
            self.step_consistencies[cls][t] = (1.0 - alpha) * self.step_consistencies[cls][t] + alpha * sim_t

            # Incremental mean and variance update across each feature dimension
            for d in range(dim):
                old_mean = cur_proto_step[d]
                x = step_vec[d]
                new_mean = old_mean + alpha * (x - old_mean)
                proto[t][d] = new_mean

                # Welford variance accumulation
                if n > 1:
                    cur_var = cur_var_step[d]
                    new_var = (1.0 - alpha) * cur_var + alpha * ((x - old_mean) * (x - new_mean))
                    var[t][d] = max(0.0, new_var)

        # Detect at which step the sequence began consistently aligning with the class prototype
        # Find earliest step where similarity >= 0.70 and stayed >= 0.65 until round 0
        convergence_step = self.window_size - 1
        for t in range(self.window_size):
            if all(s >= 0.65 for s in step_sims[t:]):
                convergence_step = t
                break
        self.convergence_histograms[cls][convergence_step] += 1

        # Auto-save periodically during live operation
        if auto_save and (n % 10 == 0):
            self.save()

    def get_similarity(self, cls: float, current_window: List[List[float]]) -> Tuple[float, Dict[str, Any]]:
        """
        Computes the comprehensive trajectory similarity between the current 10-round window
        and the class prototype, weighting later steps (closest to hit) more heavily.
        
        Returns:
            (composite_similarity_score, details_dict)
        """
        if cls not in self.classes:
            return 0.0, {"valid": False, "reason": "Class not tracked"}

        proto = self.prototypes[cls]
        count = self.counts[cls]

        if proto is None or count < self.min_occurrences:
            return 0.0, {
                "valid": False,
                "reason": f"Insufficient prototype data (count: {count}/{self.min_occurrences})"
            }

        if len(current_window) != self.window_size:
            return 0.0, {
                "valid": False,
                "reason": f"Window size mismatch ({len(current_window)} != {self.window_size})"
            }

        step_scores = []
        weighted_sum = 0.0
        weight_total = 0.0

        for t in range(self.window_size):
            cur_vec = current_window[t]
            proto_vec = proto[t]
            
            cos_sim = _cosine_similarity(cur_vec, proto_vec)
            euc_sim = _euclidean_similarity(cur_vec, proto_vec)
            
            # Blend cosine orientation and Euclidean spatial proximity
            combined_step_sim = 0.70 * cos_sim + 0.30 * euc_sim
            step_scores.append(combined_step_sim)

            # Positional weight: increases linearly towards t = window_size - 1 (1 round prior)
            # t=0 (10 rounds prior) weight = 1.0; t=9 (1 round prior) weight = 2.0
            w_t = 1.0 + (float(t) / float(self.window_size - 1))
            weighted_sum += combined_step_sim * w_t
            weight_total += w_t

        composite_score = weighted_sum / max(1e-9, weight_total)

        # Detect convergence starting step in current window
        convergence_step = None
        for t in range(self.window_size):
            if all(s >= self.similarity_threshold for s in step_scores[t:]):
                # How many rounds before the impending hit consistency started
                # e.g., if t=5 in a 10-round window, consistency started 5 rounds before hit
                convergence_step = self.window_size - t
                break

        # Calculate consistency trajectory slope (is similarity increasing as we get closer to hit?)
        first_half_avg = sum(step_scores[:5]) / 5.0
        second_half_avg = sum(step_scores[5:]) / 5.0
        trajectory_momentum = second_half_avg - first_half_avg

        # Historical win rate for bets placed on this class
        total_bets = self.win_counts[cls] + self.loss_counts[cls]
        historical_wr = (self.win_counts[cls] / total_bets) if total_bets > 0 else 0.50

        details = {
            "valid": True,
            "class": cls,
            "count": count,
            "composite_similarity": round(composite_score, 4),
            "step_scores": [round(s, 3) for s in step_scores],
            "convergence_rounds_prior": convergence_step,
            "trajectory_momentum": round(trajectory_momentum, 3),
            "historical_win_rate": round(historical_wr, 3),
            "total_pattern_bets": total_bets
        }

        return composite_score, details

    def get_all_scores(self, current_window: List[List[float]]) -> Dict[float, Dict[str, Any]]:
        """Evaluates current window against all tracked multiplier class prototypes."""
        results = {}
        for cls in self.classes:
            score, details = self.get_similarity(cls, current_window)
            results[cls] = {
                "similarity": score,
                "details": details
            }
        return results

    def compute_class_probabilities(self, current_window: List[List[float]], temperature: float = 0.15) -> Dict[float, float]:
        """
        Computes calibrated probability distribution over all classes using Softmax
        with temperature scaling over similarity scores.
        """
        scores = {}
        for cls in self.classes:
            sim, details = self.get_similarity(cls, current_window)
            if details.get("valid", False):
                scores[cls] = sim
            else:
                scores[cls] = 0.0

        # Softmax with temperature scaling
        max_score = max(scores.values()) if scores else 0.0
        exp_scores = {cls: math.exp((s - max_score) / max(0.01, temperature)) for cls, s in scores.items()}
        total_exp = sum(exp_scores.values())

        if total_exp < 1e-9:
            uniform = 1.0 / len(self.classes)
            return {cls: uniform for cls in self.classes}

        return {cls: round(val / total_exp, 4) for cls, val in exp_scores.items()}

    def get_best_target_advice(
        self,
        current_window: List[List[float]],
        regime_action: str = "STANDARD",
        min_target: Optional[float] = None,
        max_target: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Evaluates the precursor pattern against candidate classes and advises the optimal target class,
        optionally constrained to within [min_target, max_target] range, whether the signal passes
        the quality sieve to eliminate false flags, and the confidence level.
        """
        if current_window is None or len(current_window) < self.window_size:
            return {
                "advised": False,
                "target_class": min_target or 2.0,
                "confidence": 0.0,
                "similarity": 0.0,
                "sieve_passed": False,
                "reason": "Insufficient current window history"
            }

        all_scores = self.get_all_scores(current_window)
        probabilities = self.compute_class_probabilities(current_window)

        # Filter valid classes with sufficient sample size and within optional range bounds
        valid_classes = [
            cls for cls in self.classes
            if all_scores[cls]["details"].get("valid", False)
            and (min_target is None or cls >= min_target - 1e-4)
            and (max_target is None or cls <= max_target + 1e-4)
        ]

        if not valid_classes:
            return {
                "advised": False,
                "target_class": min_target or 2.0,
                "confidence": 0.0,
                "similarity": 0.0,
                "sieve_passed": False,
                "reason": f"No class prototypes in range [{min_target or 'min'}, {max_target or 'max'}] meet minimum occurrence threshold"
            }

        # Find class with highest similarity and momentum
        best_cls = max(valid_classes, key=lambda c: all_scores[c]["similarity"])
        best_score = all_scores[best_cls]["similarity"]
        best_details = all_scores[best_cls]["details"]
        best_prob = probabilities.get(best_cls, 0.0)

        # Determine dynamic class-specific and regime-specific thresholds
        adaptive_thresh, min_conf_required = self.get_adaptive_threshold(best_cls, regime_action=regime_action)

        # False-Flag Sieving Refinement:
        # A signal passes the quality sieve if:
        # 1. Similarity exceeds the adaptive similarity threshold
        # 2. Trajectory momentum is positive or neutral (similarity not collapsing on final round)
        # 3. Probability is dominant among alternatives
        sieve_passed = True
        sieve_reasons = []

        if best_score < adaptive_thresh:
            sieve_passed = False
            sieve_reasons.append(f"Similarity {best_score:.2f} < adaptive threshold {adaptive_thresh:.2f}")

        if best_details.get("trajectory_momentum", 0.0) < -0.15:
            sieve_passed = False
            sieve_reasons.append("Trajectory momentum decaying towards hit")

        if best_prob < min_conf_required:
            sieve_passed = False
            sieve_reasons.append(f"Class probability {best_prob:.2f} < min confidence {min_conf_required:.2f}")

        reason = (
            f"Pattern aligns for {best_cls}x (Sim: {best_score:.2f} vs Thresh {adaptive_thresh:.2f}, "
            f"Prob: {best_prob*100:.1f}%, Momentum: {best_details.get('trajectory_momentum', 0.0):+.2f})"
        )
        if not sieve_passed:
            reason = f"Filtered by Pattern Sieve: {', '.join(sieve_reasons)}"

        return {
            "advised": sieve_passed,
            "target_class": best_cls,
            "confidence": best_prob,
            "similarity": best_score,
            "sieve_passed": sieve_passed,
            "convergence_rounds_prior": best_details.get("convergence_rounds_prior"),
            "probabilities": probabilities,
            "reason": reason,
            "details": best_details
        }

    def calibrate(
        self,
        historical_trajectories: List[Tuple[List[List[float]], float]],
        threshold_candidates: Optional[List[float]] = None,
        min_calibration_bets: int = 100,
    ) -> Dict[str, Any]:
        """
        Calibrates the optimal similarity threshold and confidence cutoff across historical trajectories
        to maximize win precision and minimize false positive bets.
        Requires at least `min_calibration_bets` (default 100) evaluated bets per candidate to prevent
        small-sample threshold whipsaw.
        """
        min_bets_req = max(5, int(min_calibration_bets or 100))
        if not historical_trajectories or len(historical_trajectories) < max(20, min_bets_req):
            logger.info(
                f"ℹ️ Insufficient historical trajectory data for calibration "
                f"({len(historical_trajectories) if historical_trajectories else 0}/{max(20, min_bets_req)})."
            )
            return {
                "calibrated_threshold": self.similarity_threshold,
                "calibrated_confidence": self.min_confidence_to_bet,
                "best_precision": 0.0,
                "skipped_low_sample": True,
            }

        candidates = threshold_candidates or [0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85]
        best_thresh = self.similarity_threshold
        best_precision = 0.0
        best_stats = {}

        for thresh in candidates:
            bets_placed = 0
            wins = 0
            for window, actual_crash in historical_trajectories:
                # Find best matching class above threshold
                scores = {}
                for cls in self.classes:
                    proto = self.prototypes.get(cls)
                    if proto and self.counts[cls] >= 5:
                        sim, _ = self.get_similarity(cls, window)
                        scores[cls] = sim
                if not scores:
                    continue
                best_c = max(scores, key=scores.get)
                if scores[best_c] >= thresh:
                    bets_placed += 1
                    if actual_crash >= best_c:
                        wins += 1

            precision = (wins / bets_placed) if bets_placed > 0 else 0.0
            if precision > best_precision and bets_placed >= min_bets_req:
                best_precision = precision
                best_thresh = thresh
                best_stats = {"threshold": thresh, "bets": bets_placed, "wins": wins, "precision": precision}

        if best_precision > 0.0:
            self.similarity_threshold = best_thresh
            self.save()
            logger.info(
                f"🎯 [Pattern Calibration] Calibrated optimal similarity threshold to {best_thresh:.2f} "
                f"(Precision: {best_precision*100:.1f}%, n={best_stats.get('bets', 0)})"
            )
        else:
            logger.info(
                f"ℹ️ [Pattern Calibration] Retained threshold {self.similarity_threshold:.2f} "
                f"(no candidate met min_calibration_bets={min_bets_req})."
            )

        return {
            "calibrated_threshold": self.similarity_threshold,
            "calibrated_confidence": self.min_confidence_to_bet,
            "best_precision": best_precision,
            "stats": best_stats
        }

    def calibrate_from_recent_buffer(self) -> Dict[str, Any]:
        """
        Gathers all recent historical sequence trajectories recorded in memory buffer
        and executes automatic threshold calibration.
        """
        trajectories = []
        for cls, seq_deque in self.recent_sequences.items():
            for seq in seq_deque:
                trajectories.append((seq, cls))
        return self.calibrate(trajectories)

    def get_status_summary(self) -> Dict[str, Any]:
        """Returns structured metrics for UI monitor and Telegram reporting."""
        summary = {
            "similarity_threshold": self.similarity_threshold,
            "min_confidence_to_bet": self.min_confidence_to_bet,
            "classes": {}
        }
        for cls in self.classes:
            count = self.counts[cls]
            has_proto = self.prototypes[cls] is not None
            avg_conv = None
            h = self.convergence_histograms[cls]
            total_h = sum(h)
            if total_h > 0:
                # Average convergence round prior to hit
                avg_conv = sum((self.window_size - i) * cnt for i, cnt in enumerate(h)) / total_h

            total_bets = self.win_counts[cls] + self.loss_counts[cls]
            wr = (self.win_counts[cls] / total_bets * 100.0) if total_bets > 0 else 0.0

            summary["classes"][f"{cls:.0f}x"] = {
                "count": count,
                "has_prototype": has_proto,
                "step_consistencies": [round(c, 2) for c in self.step_consistencies[cls]],
                "avg_convergence_prior_round": round(avg_conv, 1) if avg_conv is not None else "N/A",
                "pattern_bets": total_bets,
                "win_rate": f"{wr:.1f}%"
            }
        return summary
