# -*- coding: utf-8 -*-
"""
Neural Regime Optimizer (NRO) for Adaptive Geometric Martingale.
Pure-Python MLP trained via SGD + MAE.

Tier-1 + Tier-2 precision hardening (preserves all features / subsystems):
  • Feature schema lock + finite-value guard (fail closed → zero adjustment)
  • T-only live authority (m_adj forced to 0 — never cut martingale depth)
  • Softer error-boosted learning rate (cap 1.25x)
  • Immutable decision snapshots for audit / replay
  • Named feature contract + optional calendar-feature dampening
  • Training diagnostics JSONL export + promotion-gate helpers
  • Nested threshold probability heads P(>=2/3/5/10) (Tier-3)
  • Soft Panel-2 eligibility helper (no stake upsize)
  • Tier-4: temperature calibration, shadow log, head persistence, target tighten
  • All neurons, Markov, GARCH, class multi-window features retained
"""

from __future__ import annotations

import math
import random
import logging
import os
import sys
import json
import hashlib
import tempfile
import time
from collections import deque
from typing import Optional, List, Dict, Tuple, Any, Union

from garch import GARCH11
from threshold_heads import NestedThresholdHeads
from model_prediction import ModelPrediction, soft_panel2_eligibility

logger = logging.getLogger("neural_optimizer")

# ─── Schema / precision policy ───────────────────────────────────────────────
SCHEMA_VERSION = "aviator-nro-v5-remcold"
TARGET_MODE = "remaining_cold_residual_capped"
MAX_REMAINING_COLD_CAP = 5.0       # cap R at 5 so E[min(R, cap)] is exact & bounded
DEFAULT_BASE_P_HIT = 0.485         # theoretical P(crash >= 2.0) at 3% house edge
SKILL_GATE_MIN_SAMPLES = 100       # min OOS samples before NRO may adjust live T
SKILL_GATE_MIN_MSE_LIFT = 0.02     # require >=2% MSE lift vs IID geometric null
# Expected feature width once class multi-window block is active (~284).
# First successful build locks the live schema_dim; mismatches fail closed.
DEFAULT_EXPECTED_DIM = 284
MAX_LR_ERROR_BOOST = 1.25          # was up to 3.0 — precision: dampen update explosions
T_ONLY_AUTHORITY = True            # m_adj always 0 at inference
ALLOW_NETWORK_REINIT_ON_DIM_CHANGE = False  # do not silently rebuild MLP mid-session
DAMPEN_CALENDAR_FEATURES = True   # Neutralize wall-clock / dawn-night influence until OOS-proven
DIAGNOSTICS_PATH = "logs/nro_training_diagnostics.jsonl"
SNAPSHOT_PATH = "logs/nro_decision_snapshots.jsonl"


def expected_capped_remaining_cold(p_hit: float, cap: float = MAX_REMAINING_COLD_CAP) -> float:
    """
    Exact E[min(R, cap)] for IID Geometric_0(p_hit), where R in {0, 1, 2, ...}
    is the number of cold rounds STILL remaining before the next hit (>= 2.0).

    Unlike total streak length L = curr_streak + R, R is strictly independent
    of curr_streak under IID rounds, so predicting min(R, cap) - E[min(R, cap)]
    cannot appear skillful by merely echoing curr_streak (features[0]).
    """
    p = min(0.999, max(0.001, float(p_hit)))
    q = 1.0 - p
    k_max = max(1, int(round(cap)))
    return sum(q ** k for k in range(1, k_max + 1))


def _pearson_corr(xs: List[float], ys: List[float]) -> Optional[float]:
    n = min(len(xs), len(ys))
    if n < 10:
        return None
    mx = sum(xs[:n]) / n
    my = sum(ys[:n]) / n
    cov = sum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    vx = sum((xs[i] - mx) ** 2 for i in range(n))
    vy = sum((ys[i] - my) ** 2 for i in range(n))
    denom = math.sqrt(vx * vy)
    if denom <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, cov / denom))

# Fixed prefix feature names (indices 0..28). Class multi-window block follows.
PREFIX_FEATURE_NAMES = [
    "curr_streak", "curr_hot_streak", "overload", "eti", "chi_p", "chi_stat", "quad_idx",
    "emp_avg_0", "exp_gap_0", "live_gap_0", "emp_avg_1", "exp_gap_1", "live_gap_1",
    "player_count_ma", "total_win_ma", "recent_crash_ma",
    "z_1_5", "z_2_0", "z_3_0", "net_activation_sum",
    "dawn_night_factor", "player_count_ratio", "entropy_divergence", "composite_weight",
    "markov_q1", "markov_q2", "markov_q3", "markov_q4", "garch_vol",
]
# Indices neutralized when dampen_calendar_features=True (values kept in vector, set to neutral)
CALENDAR_FEATURE_INDICES = {
    20: 0.2,   # dawn_night_factor → neutral daytime baseline
    23: 1.0,   # composite_weight → no calendar multiplier
}

DEFAULT_CLASS_LABELS = "ZABCDEFGHIJKLMNOP"
DEFAULT_CLASS_WINDOWS = (20, 50, 100)
DEFAULT_CLASS_METRICS = ("freq_ratio", "mean", "std", "inc", "dec")
DEFAULT_OUTPUT_HEAD_NAMES = tuple(f"{float(t):.1f}" for t in NestedThresholdHeads.THRESHOLDS)


def build_feature_manifest(
    *,
    prefix_names: Optional[List[str]] = None,
    classes: str = DEFAULT_CLASS_LABELS,
    windows: Tuple[int, ...] = DEFAULT_CLASS_WINDOWS,
    metrics: Tuple[str, ...] = DEFAULT_CLASS_METRICS,
    dampen_calendar: bool = True,
    target_dim: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Canonical ordered feature manifest matching RealTimeNeuralOptimizer.build_features().
    Every slot records name, dtype, transform, missing policy, source, window, and causality boundary.
    """
    prefix = list(prefix_names) if prefix_names is not None else list(PREFIX_FEATURE_NAMES)
    entries: List[Dict[str, Any]] = []
    idx = 0
    for name in prefix:
        if target_dim is not None and idx >= target_dim:
            break
        source = "engine"
        window = "live"
        if name in ("player_count_ma", "total_win_ma"):
            source = "nro_moving_avg"
            window = "20"
        elif name == "recent_crash_ma":
            source = "nro_moving_avg"
            window = "50"
        elif name in ("z_1_5", "z_2_0", "z_3_0", "net_activation_sum", "entropy_divergence"):
            source = "threshold_neurons"
            window = "32"
        elif name.startswith("markov_"):
            source = "markov_classifier"
            window = "120"
        elif name == "garch_vol":
            source = "garch11"
            window = "recursive"
        elif name in ("dawn_night_factor", "composite_weight"):
            source = "calendar_clock"
            window = "point_in_time"
        elif name == "player_count_ratio":
            source = "nro_moving_avg"
            window = "20"
        transform = "neutralized_constant" if (dampen_calendar and idx in CALENDAR_FEATURE_INDICES) else "zscore_online"
        entries.append({
            "index": idx,
            "name": str(name),
            "dtype": "float64",
            "transform": transform,
            "missing_policy": "fail_closed_nan_or_reject",
            "source": source,
            "window": window,
            "available_through": "t-1",
        })
        idx += 1

    if target_dim is None or idx < target_dim:
        for cls in classes:
            for w in windows:
                for m in metrics:
                    if target_dim is not None and idx >= target_dim:
                        break
                    entries.append({
                        "index": idx,
                        "name": f"cls_{cls}_w{w}_{m}",
                        "dtype": "float64",
                        "transform": "zscore_online",
                        "missing_policy": "default_zero_if_empty_window",
                        "source": "engine_class_stats",
                        "window": str(w),
                        "available_through": "t-1",
                    })
                    idx += 1
                if target_dim is not None and idx >= target_dim:
                    break
            if target_dim is not None and idx >= target_dim:
                break

    if target_dim is not None:
        while idx < target_dim:
            entries.append({
                "index": idx,
                "name": f"extra_feature_{idx}",
                "dtype": "float64",
                "transform": "zscore_online",
                "missing_policy": "fail_closed_nan_or_reject",
                "source": "custom",
                "window": "unknown",
                "available_through": "t-1",
            })
            idx += 1
    return entries


def canonical_schema_hash(manifest: List[Dict[str, Any]], *, schema_version: str = SCHEMA_VERSION, output_head_names: Tuple[str, ...] = DEFAULT_OUTPUT_HEAD_NAMES) -> str:
    """Full-length SHA-256 over canonical order-preserving JSON manifest (NaN/Inf disallowed)."""
    payload = {
        "schema_version": str(schema_version),
        "dim": len(manifest),
        "output_head_names": list(output_head_names),
        "features": manifest,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class MLPNetwork:
    """
    Lightweight pure-Python MLP regressor.
    Tanh hidden activations, linear output, SGD + MAE loss.
    """
    def __init__(self, input_dim, hidden_dims=None, learning_rate=0.01):
        if hidden_dims is None:
            hidden_dims = [32, 16]
        self.input_dim = input_dim
        self.hidden_dims = list(hidden_dims)
        self.lr = learning_rate

        self.layer_sizes = [input_dim] + self.hidden_dims + [1]
        self.weights = []
        self.biases = []

        for i in range(len(self.layer_sizes) - 1):
            n_in = self.layer_sizes[i]
            n_out = self.layer_sizes[i + 1]
            limit = math.sqrt(6.0 / (n_in + n_out))
            layer_w = [[random.uniform(-limit, limit) for _ in range(n_in)] for _ in range(n_out)]
            layer_b = [0.0 for _ in range(n_out)]
            self.weights.append(layer_w)
            self.biases.append(layer_b)

    def _tanh(self, x):
        x = max(-20.0, min(20.0, x))
        return math.tanh(x)

    def _tanh_deriv(self, out_val):
        return 1.0 - out_val ** 2

    def forward(self, x_in):
        activations = [x_in]
        net_inputs = []
        curr_act = x_in
        for i in range(len(self.weights)):
            w = self.weights[i]
            b = self.biases[i]
            n_out = len(w)
            next_act = []
            next_net = []
            for j in range(n_out):
                net = sum(curr_act[k] * w[j][k] for k in range(len(curr_act))) + b[j]
                next_net.append(net)
                if i < len(self.weights) - 1:
                    next_act.append(self._tanh(net))
                else:
                    next_act.append(net)
            net_inputs.append(next_net)
            curr_act = next_act
            activations.append(curr_act)
        return activations, net_inputs

    def predict(self, x_in):
        activations, _ = self.forward(x_in)
        return activations[-1][0]

    def backward(self, activations, net_inputs, target, *, loss_mode: str = "huber", huber_delta: float = 1.5, sample_weight: float = 1.0):
        y_pred = activations[-1][0]
        error = y_pred - target
        w_scale = max(0.0, float(sample_weight))
        if loss_mode == "mae":
            if error > 0:
                grad_out = 1.0
            elif error < 0:
                grad_out = -1.0
            else:
                grad_out = 0.0
        else:
            # Huber loss: smooth quadratic around 0 so E[y_pred | X] = 0.0 exactly
            # under zero-mean IID residuals (avoids median jump when p_hit crosses 0.5),
            # with linear tail cap for outlier stability.
            delta = max(1e-6, float(huber_delta))
            if abs(error) <= delta:
                grad_out = error
            else:
                grad_out = delta if error > 0 else -delta
        grad_out *= w_scale

        deltas = [[grad_out]]
        for i in range(len(self.weights) - 2, -1, -1):
            w_next = self.weights[i + 1]
            act_curr = activations[i + 1]
            n_curr = len(w_next[0])
            n_next = len(w_next)
            layer_deltas = []
            for j in range(n_curr):
                back_grad = sum(deltas[0][k] * w_next[k][j] for k in range(n_next))
                act_deriv = self._tanh_deriv(act_curr[j])
                layer_deltas.append(back_grad * act_deriv)
            deltas.insert(0, layer_deltas)

        for i in range(len(self.weights)):
            act_prev = activations[i]
            w = self.weights[i]
            b = self.biases[i]
            d = deltas[i]
            for j in range(len(w)):
                for k in range(len(w[j])):
                    grad_w = d[j] * act_prev[k]
                    w[j][k] -= self.lr * grad_w
                b[j] -= self.lr * d[j]

    def weights_finite(self) -> bool:
        try:
            for w in self.weights:
                for row in w:
                    for v in row:
                        if not math.isfinite(v):
                            return False
            for b in self.biases:
                for v in b:
                    if not math.isfinite(v):
                        return False
            return True
        except Exception:
            return False


class ThresholdNeuron:
    def __init__(self, threshold, window_size=32, house_edge=0.03):
        self.threshold = threshold
        self.window_size = window_size
        self.p_base = (1.0 - house_edge) / threshold
        self.history = deque(maxlen=window_size)
        self.current_streak = 0

    def record_outcome(self, multiplier):
        is_hit = (multiplier >= self.threshold)
        self.history.append(is_hit)
        if is_hit:
            self.current_streak = 0
        else:
            self.current_streak += 1

    def get_clt_zscore(self):
        n = len(self.history)
        if n < 5:
            return 0.0
        actual_hits = sum(self.history)
        expected_hits = n * self.p_base
        variance = n * self.p_base * (1.0 - self.p_base)
        if variance <= 0:
            return 0.0
        return (actual_hits - expected_hits) / math.sqrt(variance)

    def get_entropy_divergence(self):
        n = len(self.history)
        if n < 10:
            return 0.0
        p_emp = sum(self.history) / n
        if p_emp <= 0 or p_emp >= 1:
            emp_entropy = 0.0
        else:
            emp_entropy = -p_emp * math.log2(p_emp) - (1.0 - p_emp) * math.log2(1.0 - p_emp)
        p_theo = self.p_base
        theo_entropy = -p_theo * math.log2(p_theo) - (1.0 - p_theo) * math.log2(1.0 - p_theo)
        return emp_entropy - theo_entropy


class MarkovRegimeClassifier:
    def __init__(self, window_size=120):
        self.window_size = window_size
        self.history = deque(maxlen=window_size)
        self.states = ['Q1_NORMAL_COLD', 'Q2_CONFIRMED_COLD_SHIFT', 'Q3_NORMAL_HOT', 'Q4_CONFIRMED_HOT_SHIFT']
        self.state_to_idx = {s: i for i, s in enumerate(self.states)}

    def record_state(self, state_name):
        if state_name in self.state_to_idx:
            self.history.append(state_name)

    def get_transition_matrix(self):
        counts = [[0.1 for _ in range(4)] for _ in range(4)]
        for i in range(len(self.history) - 1):
            s_curr = self.history[i]
            s_next = self.history[i + 1]
            counts[self.state_to_idx[s_curr]][self.state_to_idx[s_next]] += 1.0
        matrix = [[0.0 for _ in range(4)] for _ in range(4)]
        for i in range(4):
            row_sum = sum(counts[i])
            for j in range(4):
                matrix[i][j] = counts[i][j] / row_sum if row_sum > 0 else 0.25
        return matrix

    def get_transition_probs_from_state(self, state_name):
        matrix = self.get_transition_matrix()
        if state_name not in self.state_to_idx:
            return [0.25, 0.25, 0.25, 0.25]
        return matrix[self.state_to_idx[state_name]]


class RealTimeNeuralOptimizer:
    """
    Feature extraction, online MAE training, and soft T-adjustment advice.
    Tier-1: T-only authority, schema lock, finite guards, audit snapshots.
    """

    def __init__(self, base_T=6, learning_rate=0.005):
        self.base_T = base_T
        self.base_lr = learning_rate

        self.net = None
        self.feature_means = None
        self.feature_stds = None
        self.n_samples_seen = 0

        # Schema lock
        self.schema_version = SCHEMA_VERSION
        self.schema_dim = None  # locked after first successful build
        self.schema_hash = None
        self.expected_dim = DEFAULT_EXPECTED_DIM
        self.t_only_authority = T_ONLY_AUTHORITY
        self.max_lr_error_boost = MAX_LR_ERROR_BOOST
        self.dampen_calendar_features = DAMPEN_CALENDAR_FEATURES
        self.diagnostics_path = DIAGNOSTICS_PATH
        self.snapshot_path = SNAPSHOT_PATH
        self.prefix_feature_names = list(PREFIX_FEATURE_NAMES)
        self.output_head_names: Tuple[str, ...] = DEFAULT_OUTPUT_HEAD_NAMES
        self.feature_manifest: Optional[List[Dict[str, Any]]] = None
        self._promo_baseline_mae = None
        self.threshold_heads = None  # lazy init at first feature dim
        self._last_feature_for_heads = None  # deprecated: kept only for legacy attribute readers
        self.pending_head_rounds: Dict[int, List[float]] = {}
        self.settled_head_rounds: set = set()
        self._settled_head_order: deque = deque(maxlen=5000)
        self.strict_feature_validation = False
        self.last_non_finite_count = 0
        self.quarantined = False
        self.quarantine_reason = ""
        self._last_good_checkpoint: Optional[Dict[str, Any]] = None
        self.last_output: Dict[str, Any] = {}
        self.tier3_soft_gate_enabled = True
        self.tier3_min_p_ge_2x = 0.42
        self.tier3_train_heads = True
        self.last_threshold_prediction = None
        self.tier4_shadow_enabled = True
        self.tier4_heads_path = "logs/nro_threshold_heads.json"
        self.tier4_shadow_path = "logs/nro_shadow_decisions.jsonl"
        self.tier4_min_head_samples = 50
        self._shadow_log = deque(maxlen=500)
        self._calib_buffer = deque(maxlen=400)  # (norm_features, crash)

        self.garch = GARCH11()
        self._markov_classifier = MarkovRegimeClassifier(window_size=120)

        self.neurons = {
            1.5: ThresholdNeuron(1.5),
            2.0: ThresholdNeuron(2.0),
            3.0: ThresholdNeuron(3.0),
            5.0: ThresholdNeuron(5.0),
            10.0: ThresholdNeuron(10.0),
        }

        self.last_player_count = 500.0
        self.last_total_win = 1000.0
        self.last_crash_val = 1.95

        self.player_count_history = deque(maxlen=20)
        self.total_win_history = deque(maxlen=20)
        self.crash_history = deque(maxlen=50)

        self.training_buffer = deque(maxlen=1000)
        self.unsettled_rounds = {}

        self.mae_history = deque(maxlen=1000)
        self.baseline_mae_history = deque(maxlen=1000)
        self.mse_history = deque(maxlen=1000)
        self.baseline_mse_history = deque(maxlen=1000)
        self.echo_pairs = deque(maxlen=1000)  # (curr_streak, y_pred, target)
        self.gate_scores = deque(maxlen=1000)  # (streak_end_round, baseline_sq - model_sq)
        self.issued_predictions = {}           # round_no -> forecast made before the outcome
        self.disparity_history = deque(maxlen=500)
        self.target_mode = TARGET_MODE
        self.remaining_cold_cap = MAX_REMAINING_COLD_CAP
        self.base_p_hit = DEFAULT_BASE_P_HIT
        self.enforce_skill_gate = True
        self.skill_gate_min_samples = SKILL_GATE_MIN_SAMPLES
        self.skill_gate_min_mse_lift = SKILL_GATE_MIN_MSE_LIFT
        self.loss_mode = "huber"

        self.t_min = -2
        self.t_max = 2
        self.m_min = -1
        self.m_max = 1

        self.hot_regime_pre_hits = deque(maxlen=30)
        self.hot_regime_post_hits = deque(maxlen=30)

        # Audit
        self.last_decision_snapshot: Dict[str, Any] = {}
        self.decision_log: deque = deque(maxlen=200)
        self._train_diagnostics: deque = deque(maxlen=200)
        self._inference_cache = {}

        self.load_range_from_config()
        try:
            self.load_threshold_heads()
        except Exception:
            pass

    @property
    def markov_classifier(self):
        if getattr(self, "_markov_classifier", None) is None:
            self._markov_classifier = MarkovRegimeClassifier(window_size=120)
        return self._markov_classifier

    @markov_classifier.setter
    def markov_classifier(self, value):
        self._markov_classifier = value

    def _ensure_network_initialized(self, input_dim):
        if self.net is not None and getattr(self.net, "input_dim", 0) == input_dim:
            return True
        if self.net is not None and not ALLOW_NETWORK_REINIT_ON_DIM_CHANGE:
            logger.warning(
                f"🧠 [NRO] Feature dim mismatch locked={getattr(self.net, 'input_dim', None)} "
                f"got={input_dim} — refusing silent re-init (Tier-1 schema lock)"
            )
            return False
        self.net = MLPNetwork(input_dim=input_dim, hidden_dims=[32, 16], learning_rate=self.base_lr)
        self.feature_means = [0.0] * input_dim
        self.feature_stds = [1.0] * input_dim
        self.n_samples_seen = 0
        self.schema_dim = int(input_dim)
        if self.threshold_heads is not None:
            self.threshold_heads.ensure_dim(int(input_dim))
        logger.info(
            f"🧠 [NRO] Initialized MLP input_dim={input_dim} schema={self.schema_version}"
        )
        return True

    def _lock_schema(self, features: List[float]) -> None:
        dim = len(features)
        if self.schema_dim is None:
            self.schema_dim = dim
            # Heads restored from disk before the schema locked may have another width
            if self.threshold_heads is not None:
                self.threshold_heads.ensure_dim(dim)
            self.feature_manifest = build_feature_manifest(
                prefix_names=self.prefix_feature_names,
                dampen_calendar=bool(getattr(self, "dampen_calendar_features", True)),
                target_dim=dim,
            )
            self.schema_hash = canonical_schema_hash(
                self.feature_manifest,
                schema_version=self.schema_version,
                output_head_names=self.output_head_names,
            )
            logger.info(f"🧠 [NRO] Schema locked dim={dim} hash={self.schema_hash[:16]}...")

    def _quarantine(self, reason: str) -> None:
        self.quarantined = True
        self.quarantine_reason = str(reason)
        self.last_output = {
            "fresh": False,
            "quarantined": True,
            "reason": self.quarantine_reason,
            "schema_hash": self.schema_hash,
            "model_version": self.schema_version,
        }
        logger.error(f"🛑 [NRO QUARANTINE] reason={self.quarantine_reason} — updates & inference halted")

    def _capture_last_good_checkpoint(self) -> None:
        if self.net is None or not self.net.weights_finite():
            return
        if not self.feature_means or not self.feature_stds:
            return
        if not all(math.isfinite(m) for m in self.feature_means) or not all(math.isfinite(s) and s > 0 for s in self.feature_stds):
            return
        self._last_good_checkpoint = {
            "weights": [[list(row) for row in layer] for layer in self.net.weights],
            "biases": [list(b) for b in self.net.biases],
            "feature_means": list(self.feature_means),
            "feature_stds": list(self.feature_stds),
            "n_samples_seen": int(self.n_samples_seen),
            "schema_hash": self.schema_hash,
            "schema_dim": self.schema_dim,
            "output_head_names": tuple(self.output_head_names),
            "feature_manifest": list(self.feature_manifest) if self.feature_manifest is not None else None,
            "threshold_heads": json.loads(json.dumps(self.threshold_heads.to_state())) if self.threshold_heads else None,
        }

    def restore_last_good_checkpoint(self) -> bool:
        ckpt = self._last_good_checkpoint
        if ckpt is None or self.net is None:
            return False
        self.net.weights = [[list(row) for row in layer] for layer in ckpt["weights"]]
        self.net.biases = [list(b) for b in ckpt["biases"]]
        self.feature_means = list(ckpt["feature_means"])
        self.feature_stds = list(ckpt["feature_stds"])
        self.n_samples_seen = int(ckpt["n_samples_seen"])
        if ckpt.get("schema_hash") is not None:
            self.schema_hash = ckpt["schema_hash"]
        if ckpt.get("schema_dim") is not None:
            self.schema_dim = int(ckpt["schema_dim"])
        if ckpt.get("output_head_names") is not None:
            self.output_head_names = tuple(ckpt["output_head_names"])
        if ckpt.get("feature_manifest") is not None:
            self.feature_manifest = list(ckpt["feature_manifest"])
        if ckpt.get("threshold_heads") is not None:
            heads_state = ckpt["threshold_heads"]
            self._ensure_threshold_heads(int(heads_state.get("dim") or self.schema_dim or DEFAULT_EXPECTED_DIM))
            self.threshold_heads.load_state(heads_state)
        self.quarantined = False
        self.quarantine_reason = ""
        logger.info("♻️ [NRO] Restored last known-good checkpoint")
        return True

    def validate_features(self, features: List[float]) -> Tuple[bool, str]:
        if features is None:
            return False, "features_none"
        if not isinstance(features, (list, tuple)):
            return False, "features_type"
        n = len(features)
        if self.schema_dim is not None and n != self.schema_dim:
            return False, f"dim_mismatch locked={self.schema_dim} got={n}"
        if n < 16:
            return False, f"dim_too_small={n}"
        for i, v in enumerate(features):
            try:
                fv = float(v)
            except Exception:
                return False, f"non_numeric_idx={i}"
            if not math.isfinite(fv):
                return False, f"non_finite_idx={i}"
        return True, "ok"

    def load_range_from_config(self):
        try:
            strat = {}
            path = "config_enhanced.yaml"
            if os.path.exists(path):
                try:
                    import yaml
                    with open(path, "r", encoding="utf-8") as f:
                        config = yaml.safe_load(f) or {}
                        strat = config.get("strategy", {}) or {}
                        nro_cfg = config.get("nro", {}) or {}
                except ImportError:
                    nro_cfg = {}
                    with open(path, "r", encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if line and not line.startswith("#") and ":" in line:
                                k, v = line.split(":", 1)
                                strat[k.strip()] = v.strip()
                else:
                    nro_cfg = config.get("nro", {}) or {}
            else:
                nro_cfg = {}

            def _clean_int(val, default_val):
                if val is None:
                    return default_val
                if isinstance(val, int):
                    return val
                s = str(val).split("#")[0].strip()
                try:
                    return int(s)
                except Exception:
                    return default_val

            def _clean_float(val, default_val):
                if val is None:
                    return default_val
                if isinstance(val, (int, float)):
                    return float(val)
                s = str(val).split("#")[0].strip()
                try:
                    return float(s)
                except Exception:
                    return default_val

            self.t_min = _clean_int(strat.get("nro_t_min"), -2)
            self.t_max = _clean_int(strat.get("nro_t_max"), 2)
            self.m_min = _clean_int(strat.get("nro_m_min"), -1)
            self.m_max = _clean_int(strat.get("nro_m_max"), 1)
            # Tier-1 overrides from nro: block
            if isinstance(nro_cfg, dict):
                self.t_only_authority = bool(nro_cfg.get("t_only_authority", True))
                self.max_lr_error_boost = float(nro_cfg.get("max_lr_error_boost", MAX_LR_ERROR_BOOST))
                self.dampen_calendar_features = bool(nro_cfg.get("dampen_calendar_features", True))
                self.diagnostics_path = str(nro_cfg.get("diagnostics_path", DIAGNOSTICS_PATH))
                self.snapshot_path = str(nro_cfg.get("snapshot_path", SNAPSHOT_PATH))
                self.tier3_soft_gate_enabled = bool(nro_cfg.get("tier3_soft_gate_enabled", True))
                self.tier3_min_p_ge_2x = float(nro_cfg.get("tier3_min_p_ge_2x", 0.42))
                self.tier3_train_heads = bool(nro_cfg.get("tier3_train_heads", True))
                self.tier4_shadow_enabled = bool(nro_cfg.get("tier4_shadow_enabled", True))
                self.tier4_heads_path = str(nro_cfg.get("tier4_heads_path", "logs/nro_threshold_heads.json"))
                self.tier4_shadow_path = str(nro_cfg.get("tier4_shadow_path", "logs/nro_shadow_decisions.jsonl"))
                self.tier4_min_head_samples = int(nro_cfg.get("tier4_min_head_samples", 50))
            logger.info(
                f"🧠 [NRO] Ranges T=[{self.t_min},{self.t_max}] M=[{self.m_min},{self.m_max}] "
                f"t_only={self.t_only_authority} lr_boost_cap={self.max_lr_error_boost} "
                f"dampen_calendar={self.dampen_calendar_features}"
            )
        except Exception as e:
            logger.warning(f"⚠️ Could not load optimizer ranges: {e}. Using defaults.")

    def set_range(self, t_min: int, t_max: int, m_min: int, m_max: int):
        self.t_min = t_min
        self.t_max = t_max
        self.m_min = m_min
        self.m_max = m_max
        logger.info(
            f"🧠 [NRO] Bounds updated T=[{self.t_min},{self.t_max}] M=[{self.m_min},{self.m_max}]"
        )

    def record_head_outcome(self, round_no: int, crash_val: float) -> bool:
        """
        Round-keyed threshold-head training (Issue #6).
        Consumes the exact pre-outcome feature snapshot recorded for `round_no`
        and rejects duplicate or missing-round updates.
        """
        if self.quarantined or not getattr(self, "tier3_train_heads", True):
            return False
        rno = int(round_no)
        if rno in self.settled_head_rounds:
            logger.debug(f"🧠 [NRO] Duplicate threshold-head outcome ignored for round={rno}")
            return False
        features = self.pending_head_rounds.pop(rno, None)
        if not features:
            logger.debug(f"🧠 [NRO] No pending threshold-head features for round={rno} — skipped")
            return False
        try:
            cval = float(crash_val)
            if not math.isfinite(cval) or cval < 1.0:
                return False
            self._train_threshold_heads(features, cval)
            self.settled_head_rounds.add(rno)
            self._settled_head_order.append(rno)
            if len(self.settled_head_rounds) > 5000:
                old = self._settled_head_order.popleft()
                self.settled_head_rounds.discard(old)
            return True
        except Exception as e:
            logger.debug(f"threshold heads train note: {e}")
            return False

    def update_moving_averages(self, player_count, total_win, crash_val, round_no: Optional[int] = None):
        if player_count is not None and player_count != "":
            try:
                val = float(player_count)
                if math.isfinite(val):
                    self.player_count_history.append(val)
                    self.last_player_count = val
            except ValueError:
                pass
        if total_win is not None and total_win != "":
            try:
                val = float(total_win)
                if math.isfinite(val):
                    self.total_win_history.append(val)
                    self.last_total_win = val
            except ValueError:
                pass
        if crash_val is not None:
            val = float(crash_val)
            if math.isfinite(val) and val >= 1.0:
                if len(self.crash_history) >= 1 and self.last_crash_val > 0:
                    log_ret = math.log(max(1.0, val) / max(1.0, self.last_crash_val))
                    self.garch.update(log_ret)
                self.crash_history.append(val)
                self.last_crash_val = val
                for neuron in self.neurons.values():
                    neuron.record_outcome(val)
                # Tier-3 (Issue #6): pair threshold heads strictly by round_no (no mutable _last_feature_for_heads!)
                if round_no is not None:
                    self.record_head_outcome(int(round_no), val)

    def get_moving_averages(self):
        pc_ma = sum(self.player_count_history) / len(self.player_count_history) if self.player_count_history else 500.0
        win_ma = sum(self.total_win_history) / len(self.total_win_history) if self.total_win_history else 1000.0
        crash_ma = sum(self.crash_history) / len(self.crash_history) if self.crash_history else 1.95
        return pc_ma, win_ma, crash_ma

    def build_features(self, engine):
        """Build full multi-block feature vector (all original signals retained)."""
        ol = engine.overload_score() if hasattr(engine, "overload_score") else 0.0
        curr_streak = getattr(engine, "current_streak", 0)
        curr_hot_streak = getattr(engine, "current_hot_streak", 0)

        comp = getattr(engine, "last_composite", None) or {}
        chi_result = comp.get("chisq") or {}
        chi_p = chi_result.get("p_value", 1.0)
        chi_stat = chi_result.get("chi2", 0.0)

        eti_result = comp.get("eti") or {}
        eti_val = eti_result.get("eti", 0.0)

        quad_map = {
            "Q1_NORMAL_COLD": 0.0,
            "Q2_CONFIRMED_COLD_SHIFT": 1.0,
            "Q3_NORMAL_HOT": 2.0,
            "Q4_CONFIRMED_HOT_SHIFT": 3.0,
        }
        quad_idx = quad_map.get(comp.get("quadrant", ""), 0.0)

        class_stats = []
        for k in range(3):
            gaps = list(getattr(engine, "class_gaps", {}).get(k, [])) if hasattr(engine, "class_gaps") else []
            exp = engine.expected_gap(k) if hasattr(engine, "expected_gap") else 2.0
            emp_avg = sum(gaps) / len(gaps) if gaps else exp
            live = engine.live_cold_gap(k) if hasattr(engine, "live_cold_gap") else 0.0
            class_stats.extend([emp_avg, exp, live])

        pc_ma, win_ma, crash_ma = self.get_moving_averages()

        features = [
            float(curr_streak),
            float(curr_hot_streak),
            float(ol),
            float(eti_val),
            float(chi_p),
            float(chi_stat),
            float(quad_idx),
            float(class_stats[0]),
            float(class_stats[1]),
            float(class_stats[2]),
            float(class_stats[3]),
            float(class_stats[4]),
            float(class_stats[5]),
            float(pc_ma),
            float(win_ma),
            float(crash_ma),
        ]

        z_1_5 = self.neurons[1.5].get_clt_zscore()
        z_2_0 = self.neurons[2.0].get_clt_zscore()
        z_3_0 = self.neurons[3.0].get_clt_zscore()

        activations = []
        for thresh, neuron in self.neurons.items():
            expected_gap = 1.0 / max(1e-9, neuron.p_base)
            act = neuron.current_streak / expected_gap
            activations.append((thresh, act))

        net_activation_sum = 0.0
        for i, (thresh, act) in enumerate(activations):
            w = 1.0 / thresh
            if i > 0:
                prev_act = activations[i - 1][1]
                coupling_factor = min(2.0, 1.0 + prev_act)
                w *= coupling_factor
            net_activation_sum += act * w

        import datetime
        now = datetime.datetime.now()
        hour = now.hour
        is_dawn = 3 <= hour <= 7
        is_night = (22 <= hour) or (hour <= 2)
        dawn_night_factor = 1.0 if is_dawn else (0.8 if is_night else 0.2)
        player_count_ratio = self.last_player_count / pc_ma if pc_ma > 0 else 1.0
        total_entropy_divergence = sum(n.get_entropy_divergence() for n in self.neurons.values())

        composite_weight = 1.0
        if is_dawn:
            composite_weight *= 1.25
        if player_count_ratio > 1.15:
            composite_weight *= 0.8
        if self.last_crash_val >= 2.0 and is_dawn:
            composite_weight *= 1.15

        features.extend([
            float(z_1_5),
            float(z_2_0),
            float(z_3_0),
            float(net_activation_sum),
            float(dawn_night_factor),
            float(player_count_ratio),
            float(total_entropy_divergence),
            float(composite_weight),
        ])

        curr_quad_name = comp.get("quadrant", "Q1_NORMAL_COLD") if comp else "Q1_NORMAL_COLD"
        try:
            m_probs = self.markov_classifier.get_transition_probs_from_state(curr_quad_name)
        except Exception:
            m_probs = [0.25, 0.25, 0.25, 0.25]
        features.extend([float(x) for x in m_probs])
        features.append(float(self.garch.forecast()))

        recent_crashes = list(getattr(engine, "recent_crashes", []))
        if hasattr(engine, "compute_class_stats") and recent_crashes:
            class_stats_map = engine.compute_class_stats(recent_crashes, windows=[20, 50, 100])
        else:
            class_stats_map = {}

        if not hasattr(self, "_class_stats_prev"):
            self._class_stats_prev = {}

        all_classes = list("ZABCDEFGHIJKLMNOP")
        for cls in all_classes:
            for w in [20, 50, 100]:
                c_info = class_stats_map.get(cls, {}).get(w, {})
                freq_ratio = float(c_info.get("freq_ratio", 0.0) or 0.0)
                c_mean = float(c_info.get("mean", 0.0) or 0.0)
                c_std = float(c_info.get("std", 0.0) or 0.0)
                prev_key = (cls, w)
                prev_info = self._class_stats_prev.get(prev_key, {})
                prev_mean = float(prev_info.get("mean", c_mean) or c_mean)
                inc = 1.0 if c_mean > prev_mean else 0.0
                dec = 1.0 if c_mean < prev_mean else 0.0
                self._class_stats_prev[prev_key] = {"mean": c_mean, "freq_ratio": freq_ratio}
                features.extend([freq_ratio, c_mean, c_std, inc, dec])

        # Track non-finite values explicitly instead of hiding them (Issue #11)
        clean = []
        non_finite_count = 0
        for v in features:
            try:
                fv = float(v)
                if not math.isfinite(fv):
                    non_finite_count += 1
                    fv = float("nan") if self.strict_feature_validation else 0.0
            except Exception:
                non_finite_count += 1
                fv = float("nan") if self.strict_feature_validation else 0.0
            clean.append(fv)
        self.last_non_finite_count = non_finite_count

        # Tier-2: neutralize calendar / wall-clock influence (vector length unchanged)
        if getattr(self, "dampen_calendar_features", True):
            for idx, neutral in CALENDAR_FEATURE_INDICES.items():
                if idx < len(clean) and math.isfinite(clean[idx]):
                    clean[idx] = float(neutral)

        if non_finite_count == 0:
            self._lock_schema(clean)
            ok_init = self._ensure_network_initialized(len(clean))
            if not ok_init and self.net is None:
                self._ensure_network_initialized(len(clean))
        return clean

    def _update_running_stats(self, x):
        if not self._ensure_network_initialized(len(x)):
            return
        self.n_samples_seen += 1
        n = self.n_samples_seen
        for i in range(len(x)):
            val = x[i]
            old_mean = self.feature_means[i]
            self.feature_means[i] += (val - old_mean) / n
            if n > 1:
                diff = val - old_mean
                diff2 = val - self.feature_means[i]
                variance = (
                    (self.feature_stds[i] ** 2) * (n - 2) / (n - 1) + (diff * diff2) / (n - 1)
                    if n > 2
                    else 1.0
                )
                self.feature_stds[i] = math.sqrt(max(0.01, variance))

    def normalize(self, x):
        if not self._ensure_network_initialized(len(x)):
            return [0.0] * len(x)
        norm_x = []
        for i in range(len(x)):
            mean = self.feature_means[i]
            std = self.feature_stds[i]
            norm_x.append((x[i] - mean) / std if std > 0.0 else 0.0)
        return norm_x

    def record_state(self, round_no, engine):
        if self.quarantined:
            return
        comp = getattr(engine, "last_composite", None)
        if comp and "quadrant" in comp:
            try:
                self.markov_classifier.record_state(comp["quadrant"])
            except Exception:
                pass
        features = self.build_features(engine)
        ok, reason = self.validate_features(features)
        if not ok:
            logger.debug(f"🧠 [NRO] record_state skip train buffer: {reason}")
            return
        rno = int(round_no)
        feat_copy = list(features)
        self.unsettled_rounds[rno] = feat_copy
        self.issued_predictions.pop(rno, None)
        # Round-keyed threshold-head pending ledger (Issue #6)
        if rno not in self.settled_head_rounds and rno not in self.pending_head_rounds:
            self.pending_head_rounds[rno] = list(feat_copy)
            if len(self.pending_head_rounds) > 512:
                oldest = min(self.pending_head_rounds.keys())
                self.pending_head_rounds.pop(oldest, None)
        self._last_feature_for_heads = feat_copy
        self._ensure_threshold_heads(len(feat_copy))
        self._update_running_stats(feat_copy)
        # Freeze the forecast BEFORE the outcome exists; only this is scored by the skill gate.
        if self.net is not None and len(feat_copy) == self.net.input_dim and self.net.weights_finite():
            norm_issued = self.normalize(feat_copy)
            if all(math.isfinite(v) for v in norm_issued):
                y_issued = float(self.net.predict(norm_issued))
                if math.isfinite(y_issued):
                    self.issued_predictions[rno] = y_issued
                    while len(self.issued_predictions) > 512:
                        self.issued_predictions.pop(min(self.issued_predictions))

    def _estimate_p_hit(self, explicit_p_hit: Optional[float] = None) -> float:
        """Bayesian-smoothed P(crash >= 2.0) anchored at theoretical 0.485."""
        if explicit_p_hit is not None:
            try:
                p = float(explicit_p_hit)
                if math.isfinite(p) and 0.05 <= p <= 0.95:
                    return p
            except Exception:
                pass
        prior_n = 100.0
        prior_p = float(getattr(self, "base_p_hit", DEFAULT_BASE_P_HIT))
        hits = sum(1 for c in self.crash_history if float(c) >= 2.0)
        n = len(self.crash_history)
        return (hits + prior_n * prior_p) / (n + prior_n)

    def get_skill_diagnostics(self, n: int = 1000) -> Dict[str, Any]:
        """
        Honest out-of-sample skill report against the exact IID geometric null (0.0).
        Detects models that echo curr_streak without improving remaining-cold-round forecasts.
        """
        m_mae = list(self.mae_history)[-n:]
        b_mae = list(self.baseline_mae_history)[-n:]
        m_mse = list(self.mse_history)[-n:]
        b_mse = list(self.baseline_mse_history)[-n:]
        ep = list(self.echo_pairs)[-n:]
        n_oos = min(len(m_mse), len(b_mse))
        if n_oos == 0:
            return {
                "target_mode": self.target_mode,
                "n_oos": 0,
                "n_streaks": 0,
                "lift_lower_bound": None,
                "model_mae": None,
                "baseline_mae": None,
                "mae_lift": None,
                "model_mse": None,
                "baseline_mse": None,
                "mse_lift_pct": None,
                "pred_streak_corr": None,
                "target_streak_corr": None,
                "skill_gate_verified": False,
                "verdict": "INSUFFICIENT_SAMPLES",
            }
        mean_m_mae = sum(m_mae[-n_oos:]) / n_oos if m_mae else 0.0
        mean_b_mae = sum(b_mae[-n_oos:]) / n_oos if b_mae else 0.0
        mean_m_mse = sum(m_mse[-n_oos:]) / n_oos
        mean_b_mse = sum(b_mse[-n_oos:]) / n_oos
        mse_lift_pct = ((mean_b_mse - mean_m_mse) / mean_b_mse) if mean_b_mse > 1e-12 else 0.0
        streaks = [p[0] for p in ep]
        preds = [p[1] for p in ep]
        targets = [p[2] for p in ep]
        pred_corr = _pearson_corr(streaks, preds)
        target_corr = _pearson_corr(streaks, targets)
        min_n = int(getattr(self, "skill_gate_min_samples", SKILL_GATE_MIN_SAMPLES))
        min_lift = float(getattr(self, "skill_gate_min_mse_lift", SKILL_GATE_MIN_MSE_LIFT))
        # Rows from one streak share one outcome, so the evidence unit is the streak.
        # Require the mean improvement to exceed 3 standard errors, not just 2% lift.
        by_streak: Dict[Any, float] = {}
        for end_round, diff in list(self.gate_scores)[-n:]:
            by_streak[end_round] = by_streak.get(end_round, 0.0) + diff
        k = len(by_streak)
        lower_bound = None
        if k >= 2:
            mean_d = sum(by_streak.values()) / k
            var_d = sum((d - mean_d) ** 2 for d in by_streak.values()) / (k - 1)
            lower_bound = mean_d - 3.0 * math.sqrt(var_d / k)
        verified = bool(
            n_oos >= min_n
            and k >= min_n
            and mse_lift_pct >= min_lift
            and lower_bound is not None
            and lower_bound > 0.0
        )
        if n_oos < min_n or k < min_n:
            verdict = "INSUFFICIENT_SAMPLES"
        elif verified:
            verdict = "VERIFIED_LIFT"
        elif (
            pred_corr is not None
            and abs(pred_corr) > 0.35
            and (target_corr is None or abs(target_corr) < 0.15)
            and mse_lift_pct <= 0.0
        ):
            verdict = "SUSPECTED_STREAK_ECHO"
        else:
            verdict = "NO_VERIFIED_SKILL"
        return {
            "target_mode": self.target_mode,
            "n_oos": n_oos,
            "n_streaks": k,
            "lift_lower_bound": round(lower_bound, 6) if lower_bound is not None else None,
            "model_mae": round(mean_m_mae, 6),
            "baseline_mae": round(mean_b_mae, 6),
            "mae_lift": round(mean_b_mae - mean_m_mae, 6),
            "model_mse": round(mean_m_mse, 6),
            "baseline_mse": round(mean_b_mse, 6),
            "mse_lift_pct": round(mse_lift_pct, 6),
            "pred_streak_corr": round(pred_corr, 4) if pred_corr is not None else None,
            "target_streak_corr": round(target_corr, 4) if target_corr is not None else None,
            "skill_gate_verified": verified,
            "verdict": verdict,
        }

    def process_outcome(
        self,
        round_no,
        actual_streak,
        median_gap=None,
        *,
        remaining_cold: Optional[float] = None,
        expected_remaining: Optional[float] = None,
        streak_end_round: Optional[int] = None,
        p_hit: Optional[float] = None,
        weight: float = 1.0,
    ):
        """
        Train on the strictly non-leaking residual remaining cold rounds:

            target = min(remaining_cold, cap) - E[min(R, cap) | IID p_hit]

        Sign convention (consistent across NRO, dashboard, and dynamic T):
          • target > 0  ⇒ more cold rounds remained than IID expectation (COLD risk → raise T)
          • target < 0  ⇒ fewer cold rounds remained than IID expectation (HOT → lower T)
          • target == 0 ⇒ indistinguishable from IID geometric null (hold T)

        Even legacy callers passing (round_no, actual_streak, median_gap) are protected:
        we subtract the recorded curr_streak (features[0]) from actual_streak to recover
        remaining_cold, and replace bogus recurrence-gap baselines (median_gap(T)) with
        the exact capped Geometric_0 expectation.
        """
        if self.quarantined:
            logger.debug(f"🧠 [NRO] process_outcome skipped (quarantined: {self.quarantine_reason})")
            return
        features = self.unsettled_rounds.pop(int(round_no), None)
        if not features:
            return

        ok, reason = self.validate_features(features)
        if not ok or self.net is None:
            logger.debug(f"🧠 [NRO] process_outcome skipped: {reason}")
            return
        if not self._ensure_network_initialized(len(features)):
            return

        # Save last known-good snapshot before mutating weights (Issue #23)
        self._capture_last_good_checkpoint()

        curr_streak_at_r = max(0.0, float(features[0])) if len(features) > 0 else 0.0
        if remaining_cold is not None:
            rem_val = max(0.0, float(remaining_cold))
        elif streak_end_round is not None:
            rem_val = max(0.0, float(streak_end_round) - float(round_no))
        else:
            # Legacy fallback: strip already-observed curr_streak (features[0])
            # so the model cannot cheat by echoing total streak length.
            rem_val = max(0.0, float(actual_streak) - curr_streak_at_r)

        cap = float(getattr(self, "remaining_cold_cap", MAX_REMAINING_COLD_CAP))
        if expected_remaining is not None and math.isfinite(float(expected_remaining)):
            base_rem = max(0.0, min(cap, float(expected_remaining)))
        else:
            base_rem = expected_capped_remaining_cold(self._estimate_p_hit(p_hit), cap=cap)

        rem_capped = min(rem_val, cap)
        target_disparity = rem_capped - base_rem

        norm_features = self.normalize(features)
        if not all(math.isfinite(v) for v in norm_features):
            self._quarantine("non_finite_normalized_features")
            return

        # Strict out-of-sample (pre-update) prediction & baseline comparison
        activations, net_inputs = self.net.forward(norm_features)
        y_pred = float(activations[-1][0])

        abs_err = abs(y_pred - target_disparity)  # training error (learning-rate boost)
        base_abs_err = abs(target_disparity)
        base_sq_err = target_disparity ** 2

        # Skill is scored on the forecast issued before the round. The current weights have
        # already seen this streak's outcome via earlier rows, so y_pred is not out-of-sample.
        issued = self.issued_predictions.pop(int(round_no), None)
        if issued is not None:
            sq_err = (issued - target_disparity) ** 2
            end_key = streak_end_round if streak_end_round is not None else int(round_no + rem_val)
            self.mae_history.append(abs(issued - target_disparity))
            self.baseline_mae_history.append(base_abs_err)
            self.mse_history.append(sq_err)
            self.baseline_mse_history.append(base_sq_err)
            self.echo_pairs.append((curr_streak_at_r, issued, target_disparity))
            self.gate_scores.append((end_key, base_sq_err - sq_err))
        self.disparity_history.append({
            "round_no": round_no,
            "predicted": issued if issued is not None else y_pred,
            "actual": target_disparity,
            "remaining_cold": rem_val,
            "baseline_remaining": round(base_rem, 4),
            "curr_streak": curr_streak_at_r,
            "baseline_abs_err": base_abs_err,
        })

        sample_w = max(0.05, min(1.0, float(weight)))
        loss_mode = str(getattr(self, "loss_mode", "huber"))
        self.training_buffer.append((norm_features, target_disparity))

        # Tier-1: soft LR boost (cap 1.25 default)
        base_lr = getattr(self, "base_lr", 0.008)
        error_boost = min(float(self.max_lr_error_boost), 1.0 + abs_err)
        self.net.lr = base_lr * error_boost

        self.net.backward(activations, net_inputs, target_disparity, loss_mode=loss_mode, sample_weight=sample_w)

        if len(self.training_buffer) >= 10:
            rehearsal_k = 2 if sample_w < 0.99 else 5
            rehearsal_batch = random.sample(
                list(self.training_buffer), min(rehearsal_k, len(self.training_buffer))
            )
            for rb_norm, rb_target in rehearsal_batch:
                rb_act, rb_net_in = self.net.forward(rb_norm)
                self.net.backward(rb_act, rb_net_in, rb_target, loss_mode=loss_mode, sample_weight=sample_w)

        finite = self.net.weights_finite() if self.net else False
        diag = {
            "ts": time.time(),
            "round_no": round_no,
            "target_mode": self.target_mode,
            "curr_streak": curr_streak_at_r,
            "remaining_cold": rem_val,
            "baseline_remaining": round(base_rem, 4),
            "abs_err": abs_err,
            "baseline_abs_err": base_abs_err,
            "target": target_disparity,
            "y_pred": y_pred,
            "weight": sample_w,
            "lr": self.net.lr,
            "finite_weights": finite,
            "buffer": len(self.training_buffer),
            "schema_hash": self.schema_hash,
            "schema_dim": self.schema_dim,
            "schema_version": self.schema_version,
        }
        self._train_diagnostics.append(diag)
        self._append_jsonl(getattr(self, "diagnostics_path", DIAGNOSTICS_PATH), diag)
        if not finite:
            self._quarantine("non_finite_weights_after_update")
        else:
            self._capture_last_good_checkpoint()

    def _zero_adjustment(self, reason: str, predicted_disparity: float = 0.0):
        snap = {
            "timestamp": time.time(),
            "schema_version": self.schema_version,
            "schema_hash": self.schema_hash,
            "schema_dim": self.schema_dim,
            "predicted_disparity": float(predicted_disparity),
            "adjusted_disparity": 0.0,
            "t_adj": 0,
            "m_adj": 0,
            "sensitivity": 1.0,
            "composite_weight": 1.0,
            "reason": reason,
            "t_only": self.t_only_authority,
            "authorized": False,
        }
        self.last_decision_snapshot = snap
        self.decision_log.append(snap)
        return (0, 0, float(predicted_disparity))

    def get_optimal_adjustment(self, engine):
        """
        Infer regime disparity → discrete T adjustment.
        Tier-1: m_adj always 0 (never reduce martingale depth via NRO).
        Invalid features / schema / quarantine → fail closed (0, 0, 0).
        """
        if self.quarantined:
            return self._zero_adjustment(f"quarantined:{self.quarantine_reason}")
        round_id = getattr(engine, "total_rounds", None)
        if round_id is not None:
            if not hasattr(self, "_inference_cache"):
                self._inference_cache = {}
            garch_vol = round(self.garch.forecast(), 4)
            cache_key = (
                round_id,
                getattr(engine, "current_streak", 0),
                getattr(engine, "current_T", 0),
                garch_vol,
            )
            if cache_key in self._inference_cache:
                return self._inference_cache[cache_key]

        try:
            features = self.build_features(engine)
        except Exception as e:
            logger.debug(f"🧠 [NRO] build_features error: {e}")
            return self._zero_adjustment("build_features_error")

        ok, reason = self.validate_features(features)
        if not ok:
            logger.info(f"🧠 [NRO] Inference blocked ({reason})")
            return self._zero_adjustment(f"invalid_features:{reason}")

        if self.net is None or not self._ensure_network_initialized(len(features)):
            return self._zero_adjustment("network_not_ready")

        if not self.net.weights_finite():
            self._quarantine("non_finite_weights_at_inference")
            return self._zero_adjustment("non_finite_weights")

        norm_features = self.normalize(features)
        try:
            predicted_disparity = float(self.net.predict(norm_features))
            if not math.isfinite(predicted_disparity):
                self._quarantine("non_finite_prediction")
                return self._zero_adjustment("non_finite_prediction")
        except Exception as e:
            return self._zero_adjustment(f"predict_error:{e}")

        # composite_weight is feature index 23 in the fixed prefix (16 + 7 = 23 → 0-based index 23)
        composite_weight = float(features[23]) if len(features) > 23 else 1.0
        if not math.isfinite(composite_weight) or composite_weight <= 0:
            composite_weight = 1.0

        comp = getattr(engine, "last_composite", None) or {}
        action = comp.get("action", "STANDARD")
        sensitivity = 1.0
        if action in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE", "DEFEND"):
            sensitivity = 1.5

        adjusted_disparity = predicted_disparity * sensitivity * composite_weight

        t_adj = 0
        if adjusted_disparity > 1.2:
            t_adj = 2
        elif adjusted_disparity > 0.4:
            t_adj = 1
        elif adjusted_disparity < -1.2:
            t_adj = -2
        elif adjusted_disparity < -0.4:
            t_adj = -1

        t_adj = max(self.t_min, min(self.t_max, t_adj))

        # Tier-1 capital doctrine: NRO must not cut M (ladder integrity)
        if self.t_only_authority:
            m_adj = 0
        else:
            m_adj = 0
            if t_adj > 0:
                m_adj = -1
            elif t_adj < 0:
                m_adj = 1
            m_adj = max(self.m_min, min(self.m_max, m_adj))
            # Still never allow negative m_adj if precision policy says so
            if m_adj < 0:
                m_adj = 0

        # Optional nested probs for audit (does not drive t_adj)
        thr_audit = None
        try:
            tp = self.predict_threshold_probabilities(engine)
            if tp is not None and tp.is_usable():
                thr_audit = {
                    "p_ge_2x": tp.p_ge_2x,
                    "p_ge_3x": tp.p_ge_3x,
                    "p_ge_5x": tp.p_ge_5x,
                    "p_ge_10x": tp.p_ge_10x,
                }
        except Exception:
            thr_audit = None

        # Fail-closed skill gate: never allow live T adjustments unless the model
        # demonstrates out-of-sample MSE lift over the exact IID geometric null.
        skill = self.get_skill_diagnostics()
        enforce_gate = bool(getattr(self, "enforce_skill_gate", True))
        authorized = True
        reason = "ok"
        if enforce_gate and not skill.get("skill_gate_verified", False):
            t_adj = 0
            m_adj = 0
            authorized = False
            reason = f"skill_gate_unverified:{skill.get('verdict', 'NO_VERIFIED_SKILL')}"
        # Callers (dynamic T, injector, cold monitor) act on the third return value,
        # so it must be zero as well while unverified. The raw value stays in the snapshot.
        usable_disparity = float(predicted_disparity) if authorized else 0.0

        snap = {
            "timestamp": time.time(),
            "schema_version": self.schema_version,
            "schema_hash": self.schema_hash,
            "schema_dim": self.schema_dim,
            "target_mode": self.target_mode,
            "predicted_disparity": round(predicted_disparity, 6),
            "adjusted_disparity": round(adjusted_disparity, 6),
            "t_adj": int(t_adj),
            "m_adj": int(m_adj),
            "sensitivity": sensitivity,
            "composite_weight": composite_weight,
            "action_regime": str(action),
            "reason": reason,
            "t_only": self.t_only_authority,
            "authorized": authorized,
            "skill_diagnostics": skill,
            "threshold_probs": thr_audit,
        }
        self.last_decision_snapshot = snap
        self.last_output = {
            "round_no": round_id,
            "fresh": True,
            "quarantined": False,
            "target_mode": self.target_mode,
            "predicted_disparity": round(usable_disparity, 6),
            "t_adj": int(t_adj),
            "m_adj": int(m_adj),
            "authorized": authorized,
            "skill_verdict": skill.get("verdict"),
            "mse_lift_pct": skill.get("mse_lift_pct"),
            "p_ge_2x": (thr_audit or {}).get("p_ge_2x") if thr_audit else None,
            "mae": self.rolling_mae(50),
            "baseline_mae": skill.get("baseline_mae"),
            "schema_hash": self.schema_hash,
            "model_version": self.schema_version,
            "class": str(action),
            "timestamp": snap["timestamp"],
        }
        self.decision_log.append(snap)
        self._append_jsonl(getattr(self, "snapshot_path", SNAPSHOT_PATH), snap)

        if not getattr(engine, "_is_warming_up", False) and not getattr(engine, "_is_backtesting", False):
            logger.info(
                f"🧠 [NRO] Disparity={predicted_disparity:+.3f} adj={adjusted_disparity:+.3f} "
                f"→ T={t_adj:+d} M={m_adj:+d} (t_only={self.t_only_authority}) "
                f"schema={self.schema_hash}"
            )

        result = (int(t_adj), int(m_adj), usable_disparity)
        if round_id is not None:
            self._inference_cache[cache_key] = result
            if len(self._inference_cache) > 200:
                for k in sorted(self._inference_cache.keys())[:-50]:
                    self._inference_cache.pop(k, None)
        return result

    def _ensure_threshold_heads(self, dim: int) -> None:
        if self.threshold_heads is None:
            self.threshold_heads = NestedThresholdHeads(dim=dim, lr=0.01)
        else:
            self.threshold_heads.ensure_dim(dim)

    def _train_threshold_heads(self, features: List[float], crash: float) -> None:
        ok, _ = self.validate_features(features)
        if not ok:
            return
        self._ensure_threshold_heads(len(features))
        norm = self.normalize(features)
        self.threshold_heads.update(norm, crash)
        self._calib_buffer.append((list(norm), float(crash)))
        # Periodic temperature refit + persistence
        if self.threshold_heads.seen > 0 and self.threshold_heads.seen % 100 == 0:
            try:
                if len(self._calib_buffer) >= 40:
                    self.threshold_heads.fit_temperature(list(self._calib_buffer))
                    logger.info(
                        f"🧠 [NRO Tier-4] Temperature refit @seen={self.threshold_heads.seen} "
                        f"T={self.threshold_heads.temperature}"
                    )
            except Exception as e:
                logger.debug(f"temp fit note: {e}")
            try:
                self.save_threshold_heads()
            except Exception as e:
                logger.debug(f"heads save note: {e}")

    def predict_threshold_probabilities(self, engine=None) -> Optional[ModelPrediction]:
        """
        Nested P(>=2/3/5/10). Does not affect T/M disparity path.
        Quarantined or unavailable features return None (never fall back to mutable hidden state).
        """
        if self.quarantined:
            return None
        features = None
        if engine is not None:
            try:
                features = self.build_features(engine)
            except Exception:
                return None
        else:
            if not self.pending_head_rounds:
                return None
            latest_key = max(self.pending_head_rounds.keys())
            features = self.pending_head_rounds.get(latest_key)
        if not features:
            return None
        ok, _ = self.validate_features(features)
        if not ok:
            return None
        self._ensure_threshold_heads(len(features))
        norm = self.normalize(features)
        p2, p3, p5, p10 = self.threshold_heads.predict_nested(norm)
        # Simple uncertainty: distance from 0.5 averaged
        unc = (
            abs(p2 - 0.5) + abs(p3 - 0.5) + abs(p5 - 0.5) + abs(p10 - 0.5)
        ) / 4.0
        cal = bool(getattr(self.threshold_heads, "calibrated", False))
        pred = ModelPrediction(
            p_ge_2x=p2,
            p_ge_3x=p3,
            p_ge_5x=p5,
            p_ge_10x=p10,
            model_version=self.schema_version,
            schema_hash=str(self.schema_hash or ""),
            calibrated=cal,
            uncertainty=round(1.0 - unc, 4),
            source="threshold_heads_online" + ("_temp" if cal else ""),
        )
        self.last_threshold_prediction = pred
        return pred

    def panel2_soft_eligibility(self, engine=None, higher_target: float = 2.0) -> Dict[str, Any]:
        """Soft gate for Panel 2 — never changes stake size."""
        # Health: insufficient samples → fail-open
        heads = self.threshold_heads
        if heads is None or int(getattr(heads, "seen", 0) or 0) < int(getattr(self, "tier4_min_head_samples", 50)):
            return {
                "eligible": True,
                "reason": "tier4_heads_warmup_fail_open",
                "prediction": None,
                "heads_seen": int(getattr(heads, "seen", 0) or 0) if heads else 0,
            }
        pred = self.predict_threshold_probabilities(engine)
        result = soft_panel2_eligibility(
            pred,
            enabled=bool(getattr(self, "tier3_soft_gate_enabled", True)),
            min_p_ge_2x=float(getattr(self, "tier3_min_p_ge_2x", 0.42)),
            higher_target=higher_target,
        )
        if getattr(self, "tier4_shadow_enabled", True):
            self.log_shadow_decision(engine, result, higher_target=higher_target)
        return result

    def log_shadow_decision(self, engine, gate_result: Dict[str, Any], higher_target: float = 2.0) -> None:
        """Parallel audit trail — does not change live bets."""
        try:
            rec = {
                "ts": time.time(),
                "round": getattr(engine, "total_rounds", None) if engine else None,
                "higher_target": higher_target,
                "eligible": gate_result.get("eligible"),
                "reason": gate_result.get("reason"),
                "prediction": gate_result.get("prediction"),
                "schema_hash": self.schema_hash,
                "heads_seen": int(getattr(self.threshold_heads, "seen", 0) or 0) if self.threshold_heads else 0,
                "calibrated": bool(getattr(self.threshold_heads, "calibrated", False)) if self.threshold_heads else False,
            }
            self._shadow_log.append(rec)
            self._append_jsonl(getattr(self, "tier4_shadow_path", "logs/nro_shadow_decisions.jsonl"), rec)
        except Exception as e:
            logger.debug(f"shadow log note: {e}")

    def advise_secondary_target_cap(
        self, engine=None, regime_cap: float = 2.0, min_target: float = 1.5
    ) -> Dict[str, Any]:
        """
        Tier-4: tighten secondary target ceiling using probs — never raises above regime_cap.
        """
        cap = float(regime_cap)
        min_t = float(min_target)
        pred = self.predict_threshold_probabilities(engine)
        reason = "regime_cap"
        if pred is None or not pred.is_usable():
            return {"target_cap": max(min_t, cap), "reason": "no_pred", "prediction": None}
        p2, p3, p5, p10 = pred.p_ge_2x, pred.p_ge_3x, pred.p_ge_5x, pred.p_ge_10x
        # Only tighten
        if p10 is not None and p10 < 0.10:
            cap = min(cap, 5.0)  # still allow up to 5 if regime said higher, but not 10
            reason = "low_p10"
        if p5 is not None and p5 < 0.18:
            cap = min(cap, 3.0)
            reason = "low_p5"
        if p3 is not None and p3 < 0.28:
            cap = min(cap, 2.5)
            reason = "low_p3"
        if p2 is not None and p2 < 0.45:
            cap = min(cap, 2.0)
            reason = "low_p2"
        cap = max(min_t, min(float(regime_cap), cap))
        return {
            "target_cap": cap,
            "reason": reason,
            "prediction": pred.to_dict(),
        }

    def _atomic_write_json(self, path: str, payload: Dict[str, Any]) -> None:
        parent = os.path.dirname(os.path.abspath(path)) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".tmp_nro_", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    def save_threshold_heads(self, path: Optional[str] = None) -> bool:
        path = path or getattr(self, "tier4_heads_path", "logs/nro_threshold_heads.json")
        if not self.threshold_heads:
            return False
        try:
            payload = {
                "schema_version": self.schema_version,
                "schema_hash": self.schema_hash,
                "saved_at": time.time(),
                "heads": self.threshold_heads.to_state(),
            }
            self._atomic_write_json(path, payload)
            return True
        except Exception as e:
            logger.debug(f"save_threshold_heads: {e}")
            return False

    def load_threshold_heads(self, path: Optional[str] = None) -> bool:
        path = path or getattr(self, "tier4_heads_path", "logs/nro_threshold_heads.json")
        if not path or not os.path.exists(path):
            return False
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            saved_ver = payload.get("schema_version")
            saved_hash = payload.get("schema_hash")
            if saved_ver and saved_ver != self.schema_version:
                logger.warning(
                    f"🧠 [NRO Tier-4] Refusing heads load: schema_version mismatch "
                    f"(saved={saved_ver}, live={self.schema_version})"
                )
                return False
            if self.schema_hash and saved_hash and saved_hash != self.schema_hash:
                logger.warning(
                    f"🧠 [NRO Tier-4] Refusing heads load: schema_hash mismatch "
                    f"(saved={saved_hash}, live={self.schema_hash})"
                )
                return False
            state = payload.get("heads") or {}
            dim = int(state.get("dim") or self.schema_dim or 284)
            self._ensure_threshold_heads(dim)
            self.threshold_heads.load_state(state)
            logger.info(
                f"🧠 [NRO Tier-4] Loaded threshold heads seen={self.threshold_heads.seen} "
                f"calibrated={self.threshold_heads.calibrated}"
            )
            return True
        except Exception as e:
            logger.debug(f"load_threshold_heads: {e}")
            return False

    def _checkpoint_checksum(self, payload: Dict[str, Any]) -> str:
        body = {k: v for k, v in payload.items() if k != "checkpoint_checksum"}
        raw = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def save_checkpoint(self, path: str = "logs/nro_checkpoint.json") -> bool:
        """Atomic versioned checkpoint with manifest and SHA-256 integrity checksum (Issue #22)."""
        try:
            manifest = self.feature_manifest
            if manifest is None and self.schema_dim is not None:
                manifest = build_feature_manifest(
                    prefix_names=self.prefix_feature_names,
                    dampen_calendar=bool(getattr(self, "dampen_calendar_features", True)),
                    target_dim=int(self.schema_dim),
                )
            schema_hash = self.schema_hash
            if schema_hash is None and manifest is not None:
                schema_hash = canonical_schema_hash(
                    manifest,
                    schema_version=self.schema_version,
                    output_head_names=self.output_head_names,
                )
            payload: Dict[str, Any] = {
                "checkpoint_version": 2,
                "schema_version": self.schema_version,
                "schema_hash": schema_hash,
                "schema_dim": self.schema_dim,
                "output_head_names": list(self.output_head_names),
                "feature_manifest": manifest,
                "saved_at": time.time(),
                "n_samples_seen": int(self.n_samples_seen),
                "feature_means": list(self.feature_means or []),
                "feature_stds": list(self.feature_stds or []),
                "quarantined": bool(self.quarantined),
                "quarantine_reason": str(self.quarantine_reason),
                "net": (
                    {
                        "input_dim": int(self.net.input_dim),
                        "hidden_dims": list(self.net.hidden_dims),
                        "lr": float(self.net.lr),
                        "weights": self.net.weights,
                        "biases": self.net.biases,
                    }
                    if self.net is not None
                    else None
                ),
                "threshold_heads": self.threshold_heads.to_state() if self.threshold_heads else None,
                "pending_head_rounds": {str(k): v for k, v in self.pending_head_rounds.items()},
                "settled_head_rounds": list(self._settled_head_order),
                "unsettled_rounds": {str(k): v for k, v in self.unsettled_rounds.items()},
                "skill_history": {
                    "target_mode": str(self.target_mode),
                    "remaining_cold_cap": float(getattr(self, "remaining_cold_cap", MAX_REMAINING_COLD_CAP)),
                    "base_p_hit": float(getattr(self, "base_p_hit", DEFAULT_BASE_P_HIT)),
                    "mae_history": [float(x) for x in self.mae_history],
                    "baseline_mae_history": [float(x) for x in self.baseline_mae_history],
                    "mse_history": [float(x) for x in self.mse_history],
                    "baseline_mse_history": [float(x) for x in self.baseline_mse_history],
                    "echo_pairs": [[float(s), float(p), float(t)] for (s, p, t) in self.echo_pairs],
                    "gate_scores": [[e, float(d)] for (e, d) in self.gate_scores],
                    "issued_predictions": {str(k): float(v) for k, v in self.issued_predictions.items()},
                },
            }
            payload["checkpoint_checksum"] = self._checkpoint_checksum(payload)
            self._atomic_write_json(path, payload)
            return True
        except Exception as e:
            logger.error(f"🧠 [NRO] save_checkpoint failed: {e}")
            return False

    def load_checkpoint(self, path: str = "logs/nro_checkpoint.json") -> bool:
        """
        Fail-closed atomic checkpoint restore (Issues #22, #23).
        Validates checksum, version, schema hash/manifest, output heads, dimensions,
        and finiteness BEFORE mutating any attribute on self.
        """
        if not path or not os.path.isfile(path):
            return False
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if not isinstance(payload, dict):
                return False
            if payload.get("checkpoint_version") != 2:
                logger.warning("🧠 [NRO] Checkpoint version mismatch — refusing load")
                return False
            saved_checksum = payload.get("checkpoint_checksum")
            if not isinstance(saved_checksum, str) or not saved_checksum:
                logger.warning("🧠 [NRO] Checkpoint missing integrity checksum — refusing load")
                return False
            if saved_checksum != self._checkpoint_checksum(payload):
                logger.warning("🧠 [NRO] Checkpoint checksum mismatch — refusing load")
                return False
            if payload.get("schema_version") != self.schema_version:
                logger.warning("🧠 [NRO] Checkpoint schema_version mismatch — refusing load")
                return False

            saved_heads = tuple(str(x) for x in (payload.get("output_head_names") or ()))
            if saved_heads != tuple(self.output_head_names):
                logger.warning(
                    f"🧠 [NRO] Checkpoint output_head_names mismatch (saved={saved_heads}, live={self.output_head_names}) — refusing load"
                )
                return False

            saved_manifest = payload.get("feature_manifest")
            saved_hash = payload.get("schema_hash")
            saved_dim = payload.get("schema_dim")
            if saved_manifest is not None:
                if not isinstance(saved_manifest, list) or not saved_manifest:
                    logger.warning("🧠 [NRO] Checkpoint feature_manifest invalid — refusing load")
                    return False
                recomputed = canonical_schema_hash(
                    saved_manifest,
                    schema_version=self.schema_version,
                    output_head_names=saved_heads,
                )
                if saved_hash != recomputed:
                    logger.warning("🧠 [NRO] Checkpoint manifest hash mismatch — refusing load")
                    return False
                if saved_dim is not None and int(saved_dim) != len(saved_manifest):
                    logger.warning("🧠 [NRO] Checkpoint schema_dim/manifest length mismatch — refusing load")
                    return False

            if self.schema_hash and saved_hash != self.schema_hash:
                logger.warning("🧠 [NRO] Checkpoint schema_hash mismatch against live schema — refusing load")
                return False

            # Validate network payload completely before assigning
            new_net = None
            new_dim = int(saved_dim) if saved_dim is not None else self.schema_dim
            net_data = payload.get("net")
            if net_data is not None:
                dim = int(net_data["input_dim"])
                if new_dim is not None and dim != new_dim:
                    logger.warning("🧠 [NRO] Checkpoint net.input_dim != schema_dim — refusing load")
                    return False
                hidden = list(net_data.get("hidden_dims") or [32, 16])
                lr = float(net_data.get("lr", self.base_lr))
                if not math.isfinite(lr) or lr <= 0:
                    return False
                cand_net = MLPNetwork(input_dim=dim, hidden_dims=hidden, learning_rate=lr)
                cand_net.weights = net_data["weights"]
                cand_net.biases = net_data["biases"]
                if not cand_net.weights_finite():
                    self._quarantine("checkpoint_contains_non_finite_weights")
                    return False
                new_net = cand_net
                new_dim = dim

            # Validate running stats before assigning
            new_means = list(payload.get("feature_means") or [])
            new_stds = list(payload.get("feature_stds") or [])
            if new_means and not all(isinstance(x, (int, float)) and math.isfinite(x) for x in new_means):
                self._quarantine("checkpoint_non_finite_means")
                return False
            if new_stds and not all(isinstance(x, (int, float)) and math.isfinite(x) and x > 0 for x in new_stds):
                self._quarantine("checkpoint_invalid_stds")
                return False
            if new_dim is not None:
                if new_means and len(new_means) != new_dim:
                    return False
                if new_stds and len(new_stds) != new_dim:
                    return False

            # Validate threshold heads before assigning
            heads_data = payload.get("threshold_heads")
            new_heads = None
            if heads_data is not None:
                h_dim = int(heads_data.get("dim") or new_dim or DEFAULT_EXPECTED_DIM)
                if new_dim is not None and h_dim != new_dim:
                    logger.warning("🧠 [NRO] Checkpoint threshold_heads.dim != schema_dim — refusing load")
                    return False
                cand_heads = NestedThresholdHeads(dim=h_dim, lr=0.01)
                cand_heads.load_state(heads_data)
                new_heads = cand_heads

            # Validate skill-gate history atomically before committing (fail-closed on corruption or target mismatch)
            def _is_fin(val: Any) -> bool:
                return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))

            has_skill_history = "skill_history" in payload and payload.get("skill_history") is not None
            new_mae: List[float] = []
            new_b_mae: List[float] = []
            new_mse: List[float] = []
            new_b_mse: List[float] = []
            new_echo: List[Tuple[float, float, float]] = []
            new_gate: List[Tuple[Any, float]] = []
            new_issued: Dict[int, float] = {}
            if has_skill_history:
                sh = payload.get("skill_history")
                if not isinstance(sh, dict):
                    logger.warning("🧠 [NRO] Checkpoint skill_history invalid — refusing load")
                    return False
                saved_mode = sh.get("target_mode")
                saved_cap = sh.get("remaining_cold_cap")
                live_cap = float(getattr(self, "remaining_cold_cap", MAX_REMAINING_COLD_CAP))
                if saved_mode != self.target_mode:
                    logger.warning(
                        f"🧠 [NRO] Checkpoint skill_history target_mode mismatch (saved={saved_mode}, live={self.target_mode}) — refusing load"
                    )
                    return False
                if not _is_fin(saved_cap) or abs(float(saved_cap) - live_cap) > 1e-9:
                    logger.warning(
                        f"🧠 [NRO] Checkpoint skill_history remaining_cold_cap mismatch (saved={saved_cap}, live={live_cap}) — refusing load"
                    )
                    return False
                raw_mae = sh.get("mae_history", [])
                raw_b_mae = sh.get("baseline_mae_history", [])
                raw_mse = sh.get("mse_history", [])
                raw_b_mse = sh.get("baseline_mse_history", [])
                raw_echo = sh.get("echo_pairs", [])
                raw_gate = sh.get("gate_scores", [])
                raw_issued = sh.get("issued_predictions", {})
                if not all(isinstance(seq, list) for seq in (raw_mae, raw_b_mae, raw_mse, raw_b_mse, raw_echo, raw_gate)):
                    logger.warning("🧠 [NRO] Checkpoint skill_history list field malformed — refusing load")
                    return False
                if not isinstance(raw_issued, dict):
                    logger.warning("🧠 [NRO] Checkpoint skill_history issued_predictions malformed — refusing load")
                    return False
                if not (all(_is_fin(x) and float(x) >= 0.0 for x in raw_mae)
                        and all(_is_fin(x) and float(x) >= 0.0 for x in raw_b_mae)
                        and all(_is_fin(x) and float(x) >= 0.0 for x in raw_mse)
                        and all(_is_fin(x) and float(x) >= 0.0 for x in raw_b_mse)):
                    logger.warning("🧠 [NRO] Checkpoint skill_history contains non-finite/negative errors — refusing load")
                    return False
                if len(raw_mae) != len(raw_b_mae) or len(raw_mse) != len(raw_b_mse) or len(raw_gate) != len(raw_mse):
                    logger.warning("🧠 [NRO] Checkpoint skill_history length mismatch — refusing load")
                    return False
                for item in raw_echo:
                    if not (isinstance(item, (list, tuple)) and len(item) == 3 and all(_is_fin(v) for v in item)):
                        logger.warning("🧠 [NRO] Checkpoint skill_history echo_pairs malformed — refusing load")
                        return False
                    new_echo.append((float(item[0]), float(item[1]), float(item[2])))
                for item in raw_gate:
                    if not (isinstance(item, (list, tuple)) and len(item) == 2 and _is_fin(item[1])):
                        logger.warning("🧠 [NRO] Checkpoint skill_history gate_scores malformed — refusing load")
                        return False
                    ek = item[0]
                    if isinstance(ek, bool) or not isinstance(ek, (int, str)):
                        logger.warning("🧠 [NRO] Checkpoint skill_history gate_scores key invalid — refusing load")
                        return False
                    new_gate.append((ek, float(item[1])))
                for k, v in raw_issued.items():
                    if not _is_fin(v):
                        logger.warning("🧠 [NRO] Checkpoint skill_history issued_predictions non-finite — refusing load")
                        return False
                    try:
                        new_issued[int(k)] = float(v)
                    except (TypeError, ValueError):
                        logger.warning("🧠 [NRO] Checkpoint skill_history issued_predictions key invalid — refusing load")
                        return False
                new_mae = [float(x) for x in raw_mae]
                new_b_mae = [float(x) for x in raw_b_mae]
                new_mse = [float(x) for x in raw_mse]
                new_b_mse = [float(x) for x in raw_b_mse]

            # Commit atomically only after full validation succeeds
            if new_net is not None:
                self.net = new_net
            self.schema_dim = new_dim
            self.schema_hash = saved_hash or self.schema_hash
            self.feature_manifest = list(saved_manifest) if saved_manifest is not None else self.feature_manifest
            self.output_head_names = saved_heads
            self.feature_means = new_means
            self.feature_stds = new_stds
            self.n_samples_seen = int(payload.get("n_samples_seen", 0))
            if new_heads is not None:
                self.threshold_heads = new_heads
            self.pending_head_rounds = {int(k): list(v) for k, v in (payload.get("pending_head_rounds") or {}).items()}
            self._settled_head_order = deque(int(x) for x in (payload.get("settled_head_rounds") or []))
            self.settled_head_rounds = set(self._settled_head_order)
            self.unsettled_rounds = {int(k): list(v) for k, v in (payload.get("unsettled_rounds") or {}).items()}
            # If an older checkpoint lacked skill_history, clear history so the gate stays closed safely.
            self.mae_history = deque(new_mae[-1000:], maxlen=1000)
            self.baseline_mae_history = deque(new_b_mae[-1000:], maxlen=1000)
            self.mse_history = deque(new_mse[-1000:], maxlen=1000)
            self.baseline_mse_history = deque(new_b_mse[-1000:], maxlen=1000)
            self.echo_pairs = deque(new_echo[-1000:], maxlen=1000)
            self.gate_scores = deque(new_gate[-1000:], maxlen=1000)
            self.issued_predictions = dict(sorted(new_issued.items())[-512:])
            self.quarantined = bool(payload.get("quarantined", False))
            self.quarantine_reason = str(payload.get("quarantine_reason", ""))
            if not self.quarantined:
                self._capture_last_good_checkpoint()
            return True
        except Exception as e:
            logger.error(f"🧠 [NRO] load_checkpoint failed: {e}")
            return False

    def get_last_snapshot(self) -> Dict[str, Any]:
        return dict(self.last_decision_snapshot or {})

    def get_training_diagnostics(self, n: int = 20) -> List[Dict[str, Any]]:
        return list(self._train_diagnostics)[-n:]

    def _append_jsonl(self, path: str, record: Dict[str, Any]) -> None:
        """Best-effort durable append for diagnostics / snapshots."""
        if not path:
            return
        try:
            directory = os.path.dirname(path) or "."
            if directory and not os.path.exists(directory):
                os.makedirs(directory, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, default=str) + "\n")
        except Exception as e:
            logger.debug(f"NRO jsonl append note ({path}): {e}")

    def get_feature_contract(self) -> Dict[str, Any]:
        """Named schema contract for training / live parity checks."""
        return {
            "schema_version": self.schema_version,
            "schema_hash": self.schema_hash,
            "schema_dim": self.schema_dim,
            "output_head_names": list(self.output_head_names),
            "feature_manifest_len": len(self.feature_manifest) if self.feature_manifest is not None else 0,
            "prefix_feature_names": list(self.prefix_feature_names),
            "calendar_indices_dampened": list(CALENDAR_FEATURE_INDICES.keys())
            if getattr(self, "dampen_calendar_features", True)
            else [],
            "dampen_calendar_features": bool(getattr(self, "dampen_calendar_features", True)),
            "t_only_authority": bool(self.t_only_authority),
        }

    def rolling_mae(self, n: int = 50) -> Optional[float]:
        if not self.mae_history:
            return None
        window = list(self.mae_history)[-n:]
        return sum(window) / len(window)

    def evaluate_promotion_gate(
        self,
        candidate_mae: float,
        baseline_mae: Optional[float] = None,
        min_improvement: float = 0.02,
        min_samples: int = 100,
    ) -> Dict[str, Any]:
        """
        Offline promotion helper — does NOT auto-swap live weights.
        Promote only if candidate MAE beats baseline by min_improvement and sample count OK.
        """
        base = baseline_mae if baseline_mae is not None else self._promo_baseline_mae
        live_mae = self.rolling_mae(min_samples) if len(self.mae_history) >= min_samples else None
        samples = len(self.mae_history)
        decision = "HOLD"
        reason = "insufficient_evidence"
        if base is None:
            reason = "no_baseline"
        elif samples < min_samples:
            reason = f"samples={samples}<{min_samples}"
        elif candidate_mae is None or not math.isfinite(candidate_mae):
            reason = "invalid_candidate_mae"
        elif candidate_mae <= base * (1.0 - min_improvement):
            decision = "PROMOTE_CANDIDATE"
            reason = f"candidate_mae={candidate_mae:.4f} beats baseline={base:.4f} by >={min_improvement:.0%}"
        else:
            decision = "REJECT_CANDIDATE"
            reason = f"candidate_mae={candidate_mae:.4f} not better than baseline={base:.4f}"
        return {
            "decision": decision,
            "reason": reason,
            "baseline_mae": base,
            "candidate_mae": candidate_mae,
            "live_rolling_mae": live_mae,
            "samples": samples,
            "schema_hash": self.schema_hash,
            "auto_applied": False,
        }

    def set_promotion_baseline(self, mae: float) -> None:
        self._promo_baseline_mae = float(mae)

    def track_hot_regime_metrics(self, engine, crash_val, ended_cold_streak=None, ended_hot_streak=None):
        comp = getattr(engine, "last_composite", None) or {}
        action = comp.get("action", "STANDARD")
        is_hot_regime = action in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE")
        if is_hot_regime:
            is_suppressed = getattr(engine, "_is_warming_up", False) or getattr(engine, "_is_backtesting", False)
            if ended_cold_streak is not None and ended_cold_streak > 0:
                self.hot_regime_pre_hits.append(ended_cold_streak)
                if not is_suppressed:
                    logger.info(f"📊 [Hot Variance Metrics] Tracked pre-hit sequence length: {ended_cold_streak}")
            if ended_hot_streak is not None and ended_hot_streak > 0:
                self.hot_regime_post_hits.append(ended_hot_streak)
                if not is_suppressed:
                    logger.info(f"📊 [Hot Variance Metrics] Tracked post-hit sequence length: {ended_hot_streak}")

    def advise_on_t_target_limits(self, engine):
        if getattr(engine, "adjuster_locked", False):
            return {
                "suggested_t_override": None,
                "t_min_limit": engine.base_T,
                "t_max_limit": engine.base_T,
                "reason": "Adjuster is LOCKED by user command.",
            }

        comp = getattr(engine, "last_composite", None) or {}
        action = comp.get("action", "STANDARD")
        is_hot_regime = action in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE")
        if not is_hot_regime:
            return None
        if not self.hot_regime_pre_hits:
            return None

        recent_streaks = list(getattr(engine, "streak_history", []))[-40:]
        long_streaks_count = sum(1 for s in recent_streaks if s >= 7)
        if long_streaks_count >= 1:
            if not getattr(engine, "_is_warming_up", False) and not getattr(engine, "_is_backtesting", False):
                logger.info(
                    f"🛡️ [Hot Variance Optimizer] Class 7+ cold streaks detected "
                    f"({long_streaks_count} streaks >= 7). Suppressing T reduction advice."
                )
            return {
                "suggested_t_override": max(engine.base_T + 1, 5),
                "t_min_limit": max(engine.base_T, 4),
                "t_max_limit": max(engine.base_T + 3, 7),
                "reason": (
                    f"Class 7+ cold streaks active ({long_streaks_count} streaks >= 7). "
                    f"Defensive T limits maintained."
                ),
            }

        ma_pre_hit = sum(self.hot_regime_pre_hits) / len(self.hot_regime_pre_hits)
        advice = {}
        if ma_pre_hit < 4.5:
            suggested_t = max(3, min(engine.base_T, int(math.ceil(ma_pre_hit))))
            advice["suggested_t_override"] = suggested_t
            advice["t_min_limit"] = suggested_t
            advice["t_max_limit"] = max(suggested_t + 1, 5)
            advice["reason"] = (
                f"Shrinking pre-hit sequences detected (avg: {ma_pre_hit:.2f}). "
                f"Suggested T set to {suggested_t} with Class 7+ risk verification."
            )
        else:
            advice["suggested_t_override"] = None
            advice["t_min_limit"] = max(3, engine.base_T)
            advice["t_max_limit"] = max(5, engine.base_T + 2)
            advice["reason"] = (
                f"Pre-hit sequences are normal (avg: {ma_pre_hit:.2f}). Maintaining standard limits."
            )
        return advice
