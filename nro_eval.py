# -*- coding: utf-8 -*-
"""
Offline NRO evaluation utilities (Tier-2).

Walk-forward MAE vs naive baseline on chronological (feature, target) pairs.
Does not modify live weights or betting policy.
"""
from __future__ import annotations

import math
import json
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple


def mae(y_true: Sequence[float], y_pred: Sequence[float]) -> float:
    n = min(len(y_true), len(y_pred))
    if n <= 0:
        return float("inf")
    return sum(abs(float(y_true[i]) - float(y_pred[i])) for i in range(n)) / n


def naive_baseline_predict(train_targets: Sequence[float]) -> float:
    """Predict constant mean of training targets."""
    if not train_targets:
        return 0.0
    return sum(float(t) for t in train_targets) / len(train_targets)


def walk_forward_mae(
    samples: Sequence[Tuple[List[float], float]],
    nro: Any,
    n_folds: int = 5,
    min_train: int = 50,
) -> Dict[str, Any]:
    """
    Chronological folds: train on past via process-style SGD on buffer only,
    score MAE on future fold vs mean baseline.

    samples: list of (feature_vector, target_disparity)
    nro: RealTimeNeuralOptimizer instance (will be mutated — pass a fresh copy for experiments)
    """
    n = len(samples)
    if n < min_train + 10:
        return {"ok": False, "reason": f"need>={min_train+10} samples, got {n}"}

    fold_size = max(10, (n - min_train) // max(1, n_folds))
    folds = []
    for f in range(n_folds):
        test_start = min_train + f * fold_size
        test_end = min(n, test_start + fold_size) if f < n_folds - 1 else n
        if test_start >= n:
            break
        train = samples[:test_start]
        test = samples[test_start:test_end]
        if len(test) < 5:
            continue

        # Reset network to train-only path
        if nro.net is None and train:
            nro._ensure_network_initialized(len(train[0][0]))
        # Fit running stats + a few SGD passes on train
        for feats, tgt in train:
            ok, _ = nro.validate_features(feats)
            if not ok:
                continue
            nro._update_running_stats(feats)
            if nro.net is None:
                continue
            norm = nro.normalize(feats)
            act, net_in = nro.net.forward(norm)
            nro.net.lr = nro.base_lr
            nro.net.backward(act, net_in, float(tgt))

        base_const = naive_baseline_predict([t for _, t in train])
        preds, actuals, base_preds = [], [], []
        for feats, tgt in test:
            ok, _ = nro.validate_features(feats)
            if not ok or nro.net is None:
                continue
            norm = nro.normalize(feats)
            pred = float(nro.net.predict(norm))
            if not math.isfinite(pred):
                continue
            preds.append(pred)
            actuals.append(float(tgt))
            base_preds.append(base_const)

        if len(actuals) < 5:
            continue
        model_mae = mae(actuals, preds)
        base_mae = mae(actuals, base_preds)
        folds.append({
            "fold": f + 1,
            "train_n": len(train),
            "test_n": len(actuals),
            "model_mae": round(model_mae, 6),
            "baseline_mae": round(base_mae, 6),
            "lift": round(base_mae - model_mae, 6),
        })

    if not folds:
        return {"ok": False, "reason": "no_valid_folds"}

    mean_model = sum(x["model_mae"] for x in folds) / len(folds)
    mean_base = sum(x["baseline_mae"] for x in folds) / len(folds)
    mean_lift = sum(x["lift"] for x in folds) / len(folds)
    promote = mean_lift > 0.02 and all(x["lift"] > -0.01 for x in folds)
    return {
        "ok": True,
        "folds": folds,
        "mean_model_mae": round(mean_model, 6),
        "mean_baseline_mae": round(mean_base, 6),
        "mean_lift": round(mean_lift, 6),
        "promotion_suggestion": "CANDIDATE_BEATS_BASELINE" if promote else "HOLD_BASELINE",
        "auto_applied": False,
        "note": "Offline only — does not change live NRO weights",
    }


def load_diagnostics_jsonl(path: str) -> List[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return []
    out = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out



def brier_score(y_true, y_prob) -> float:
    n = min(len(y_true), len(y_prob))
    if n <= 0:
        return float("inf")
    return sum((float(y_prob[i]) - float(y_true[i])) ** 2 for i in range(n)) / n


def log_loss(y_true, y_prob, eps: float = 1e-12) -> float:
    n = min(len(y_true), len(y_prob))
    if n <= 0:
        return float("inf")
    s = 0.0
    for i in range(n):
        p = min(1.0 - eps, max(eps, float(y_prob[i])))
        y = 1.0 if float(y_true[i]) >= 0.5 else 0.0
        s += -(y * math.log(p) + (1.0 - y) * math.log(1.0 - p))
    return s / n


def threshold_scorecard(
    samples,
    heads,
    thresholds=(2.0, 3.0, 5.0, 10.0),
) -> dict:
    """
    samples: list of (feature_vector, crash_multiplier)
    heads: NestedThresholdHeads — evaluated after optional external training
    """
    from threshold_heads import NestedThresholdHeads
    out = {}
    for t in thresholds:
        ys, ps = [], []
        for feats, crash in samples:
            pmap = heads.predict_raw(feats)
            ps.append(float(pmap[t]))
            ys.append(1.0 if float(crash) >= t else 0.0)
        br = sum(ys) / len(ys) if ys else 0.0
        out[str(t)] = {
            "n": len(ys),
            "base_rate": round(br, 6),
            "brier": round(brier_score(ys, ps), 6),
            "log_loss": round(log_loss(ys, ps), 6),
            "mean_pred": round(sum(ps) / len(ps), 6) if ps else None,
        }
    return out


def residual_remaining_skill_report(
    records: Sequence[Dict[str, Any]],
    *,
    min_samples: int = 100,
    min_mse_lift: float = 0.02,
) -> Dict[str, Any]:
    """
    Audit out-of-sample predictions against the exact capped Geometric_0 null (0.0)
    and check whether a predictor is merely echoing curr_streak (features[0]).

    Each record requires keys: 'predicted', 'target', and optionally 'curr_streak'.
    """
    preds: List[float] = []
    targets: List[float] = []
    streaks: List[float] = []
    for rec in records:
        try:
            yp = float(rec["predicted"])
            yt = float(rec["target"])
            if not (math.isfinite(yp) and math.isfinite(yt)):
                continue
            preds.append(yp)
            targets.append(yt)
            if "curr_streak" in rec and rec["curr_streak"] is not None:
                cs = float(rec["curr_streak"])
                if math.isfinite(cs):
                    streaks.append(cs)
        except Exception:
            continue

    n = len(targets)
    if n == 0:
        return {"ok": False, "reason": "no_valid_records", "n": 0}

    zeros = [0.0] * n
    model_mae = mae(targets, preds)
    null_mae = mae(targets, zeros)
    model_mse = sum((preds[i] - targets[i]) ** 2 for i in range(n)) / n
    null_mse = sum(targets[i] ** 2 for i in range(n)) / n
    mse_lift = ((null_mse - model_mse) / null_mse) if null_mse > 1e-12 else 0.0

    def _corr(a: Sequence[float], b: Sequence[float]) -> Optional[float]:
        m = min(len(a), len(b))
        if m < 10:
            return None
        ma = sum(a[:m]) / m
        mb = sum(b[:m]) / m
        cov = sum((a[i] - ma) * (b[i] - mb) for i in range(m))
        va = sum((a[i] - ma) ** 2 for i in range(m))
        vb = sum((b[i] - mb) ** 2 for i in range(m))
        den = math.sqrt(va * vb)
        return (cov / den) if den > 1e-12 else 0.0

    pred_streak_corr = _corr(streaks, preds) if len(streaks) == n else None
    target_streak_corr = _corr(streaks, targets) if len(streaks) == n else None
    verified = bool(n >= min_samples and mse_lift >= min_mse_lift)
    if n < min_samples:
        verdict = "INSUFFICIENT_SAMPLES"
    elif verified:
        verdict = "VERIFIED_OUT_OF_SAMPLE_LIFT"
    elif (
        pred_streak_corr is not None
        and abs(pred_streak_corr) > 0.35
        and (target_streak_corr is None or abs(target_streak_corr) < 0.15)
        and mse_lift <= 0.0
    ):
        verdict = "MISLEADING_STREAK_ECHO"
    else:
        verdict = "NO_SKILL_VS_IID_NULL"

    return {
        "ok": True,
        "n": n,
        "model_mae": round(model_mae, 6),
        "null_mae": round(null_mae, 6),
        "mae_lift": round(null_mae - model_mae, 6),
        "model_mse": round(model_mse, 6),
        "null_mse": round(null_mse, 6),
        "mse_lift_pct": round(mse_lift, 6),
        "pred_streak_corr": round(pred_streak_corr, 4) if pred_streak_corr is not None else None,
        "target_streak_corr": round(target_streak_corr, 4) if target_streak_corr is not None else None,
        "verified": verified,
        "verdict": verdict,
    }
