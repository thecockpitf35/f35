# -*- coding: utf-8 -*-
"""
Online Calibrator — bounded post-settlement learning (Phase 3).
================================================================
Inspired by jp_predix runOnlineLearning, adapted for Aviator.

On each settled primary (or optional secondary) outcome:
  - Score modules that contributed to the entry decision
  - Nudge fusion weights ±ε with hard clamps
  - Update rolling accuracy / Brier-like score
  - Promote weight file only if rolling window improves vs prior window

Does NOT change T/M hard limits, CRA thresholds, or ladder geometry.
"""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

try:
    from intelligence_policy import POLICY_VERSION
except Exception:
    POLICY_VERSION = "2.2.0"

logger = logging.getLogger("OnlineCalibrator")

STATE_PATH = "analysis_report/online_calibrator_state.json"
WEIGHTS_PATH = "analysis_report/fusion_weights.json"
ROLLBACK_PATH = "analysis_report/fusion_weights.rollback.json"


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    """Atomically write JSON via temp file + fsync + os.replace."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=False)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _normalize_bounded_weights(
    weights: Dict[str, float],
    weight_min: float,
    weight_max: float,
    *,
    per_module_min: Optional[Dict[str, float]] = None,
    per_module_max: Optional[Dict[str, float]] = None,
) -> Dict[str, float]:
    """
    Project weights onto the simplex {w >= 0, sum(w) == 1} with global and
    optional per-module box bounds [lo_i, hi_i] when feasible. Falls back to
    simplex normalization if box bounds make sum == 1 mathematically infeasible.
    """
    clean: Dict[str, float] = {}
    for k, v in weights.items():
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fv) and fv >= 0.0:
            clean[str(k)] = fv
    if not clean:
        return {}

    n = len(clean)
    lo_global = max(0.0, float(weight_min))
    hi_global = max(lo_global, float(weight_max))
    los: Dict[str, float] = {}
    his: Dict[str, float] = {}
    for k in clean:
        lo_k = lo_global
        if per_module_min and k in per_module_min:
            try:
                lo_k = max(lo_global, float(per_module_min[k]))
            except (TypeError, ValueError):
                pass
        hi_k = hi_global
        if per_module_max and k in per_module_max:
            try:
                hi_k = min(hi_global, float(per_module_max[k]))
            except (TypeError, ValueError):
                pass
        if lo_k > hi_k:
            hi_k = lo_k
        los[k] = lo_k
        his[k] = hi_k

    feasible = (sum(los.values()) <= 1.0 + 1e-9) and (sum(his.values()) >= 1.0 - 1e-9)
    if not feasible:
        total = sum(clean.values())
        if total <= 0.0:
            return {k: 1.0 / n for k in clean}
        return {k: v / total for k, v in clean.items()}

    # Water-filling / iterative clamp-and-renormalize over free coordinates
    result = {k: max(los[k], min(his[k], v)) for k, v in clean.items()}
    total = sum(result.values())
    if total <= 0.0:
        return {k: 1.0 / n for k in clean}
    result = {k: v / total for k, v in result.items()}

    for _ in range(32):
        fixed: Dict[str, float] = {}
        free_keys: List[str] = []
        for k, v in result.items():
            if v < los[k] - 1e-12:
                fixed[k] = los[k]
            elif v > his[k] + 1e-12:
                fixed[k] = his[k]
            else:
                free_keys.append(k)
        if not free_keys and abs(sum(result.values()) - 1.0) <= 1e-9:
            break
        remaining = 1.0 - sum(fixed.values())
        free_sum = sum(max(0.0, result[k]) for k in free_keys)
        if not free_keys:
            break
        if free_sum <= 0.0:
            share = remaining / len(free_keys)
            for k in free_keys:
                result[k] = share
        else:
            scale = remaining / free_sum
            for k in free_keys:
                result[k] = max(0.0, result[k]) * scale
        for k, fv in fixed.items():
            result[k] = fv
        if all(los[k] - 1e-9 <= v <= his[k] + 1e-9 for k, v in result.items()) and abs(sum(result.values()) - 1.0) <= 1e-9:
            break

    return {k: round(v, 8) for k, v in result.items()}


class OnlineCalibrator:
    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        *,
        state_path: Optional[str] = None,
        weights_path: Optional[str] = None,
        rollback_path: Optional[str] = None,
    ):
        cfg = config or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.shadow_mode = bool(cfg.get("shadow_mode", False))
        self.weight_step = float(cfg.get("weight_step", 0.015))
        self.weight_min = float(cfg.get("weight_min", 0.03))
        self.weight_max = float(cfg.get("weight_max", 0.35))
        self.max_markov_weight = float(cfg.get("max_markov_weight", 0.12))
        self.weight_floor: Dict[str, float] = {}
        for _k, _v in (cfg.get("weight_floor") or {}).items():
            try:
                _fv = float(_v)
                if math.isfinite(_fv) and _fv >= 0.0:
                    self.weight_floor[str(_k)] = _fv
            except (TypeError, ValueError):
                pass
        self.window = max(4, int(cfg.get("window", 40)))
        self.promote_min_rounds = max(10, int(cfg.get("promote_min_rounds", 20)))
        self.min_total_samples = max(self.promote_min_rounds, int(cfg.get("min_total_samples", 50)))
        self.min_brier_improvement = float(cfg.get("min_brier_improvement", 0.005))
        self.min_logloss_improvement = float(cfg.get("min_logloss_improvement", 0.005))
        self.require_improvement = bool(cfg.get("require_improvement", True))
        self.target_event = str(cfg.get("target_event", "crash>=2.0x"))
        self.auto_promote = bool(cfg.get("auto_promote", False))

        self.state_path = state_path or STATE_PATH
        self.weights_path = weights_path or WEIGHTS_PATH
        self.rollback_path = rollback_path or ROLLBACK_PATH

        self.history: Deque[Dict[str, Any]] = deque(maxlen=max(100, self.window * 5))
        self._seen_rounds: Deque[Tuple[int, int]] = deque(maxlen=max(500, self.window * 10))
        self._seen_round_set = set()
        # Diagnostic only: sign-agreement is NOT a valid calibration/edge proof.
        self.module_hits: Dict[str, Dict[str, int]] = {}
        self.accuracy_estimate = 50.0
        self.last_brier = 0.5
        self.last_logloss = 0.69315
        self.rounds_seen = 0
        self.duplicate_skips = 0
        self.invalid_skips = 0
        self.last_promotion: Optional[str] = None
        self.promotion_history: List[Dict[str, Any]] = []

        # Frozen candidate staging: evaluate on strictly future outcomes before promoting
        self._frozen_candidate: Optional[Dict[str, Any]] = None
        self._candidate_eval_rows: List[Dict[str, Any]] = []

        self._load()
        logger.info(
            f"[OnlineCalibrator] enabled={self.enabled} shadow={self.shadow_mode} "
            f"auto_promote={self.auto_promote} step={self.weight_step} "
            f"window={self.window} min_total={self.min_total_samples} target={self.target_event}"
        )

    def _load(self) -> None:
        try:
            if os.path.isfile(self.state_path):
                with open(self.state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                acc = float(data.get("accuracy_estimate", 50.0))
                brier = float(data.get("last_brier", 0.5))
                logloss = float(data.get("last_logloss", 0.69315))
                self.accuracy_estimate = acc if math.isfinite(acc) else 50.0
                self.last_brier = brier if math.isfinite(brier) else 0.5
                self.last_logloss = logloss if math.isfinite(logloss) else 0.69315
                self.rounds_seen = max(0, int(data.get("rounds_seen", 0)))
                self.module_hits = data.get("module_hits") or {}
                self.last_promotion = data.get("last_promotion")
                self.promotion_history = list(data.get("promotion_history") or [])[-20:]
                for row in data.get("history_tail") or []:
                    if isinstance(row, dict):
                        self.history.append(row)
                        rn = int(row.get("round", 0) or 0)
                        pn = int(row.get("panel", 1) or 1)
                        if rn > 0:
                            key = (pn, rn)
                            self._seen_rounds.append(key)
                            self._seen_round_set.add(key)
                fc = data.get("frozen_candidate")
                if isinstance(fc, dict) and isinstance(fc.get("weights"), dict):
                    self._frozen_candidate = fc
                eval_rows = data.get("candidate_eval_rows")
                if isinstance(eval_rows, list) and self._frozen_candidate is not None:
                    self._candidate_eval_rows = [
                        r for r in eval_rows if isinstance(r, dict) and "brier" in r and "log_loss" in r
                    ][-max(self.window * 2, self.promote_min_rounds * 2) :]
        except Exception as e:
            logger.debug(f"[OnlineCalibrator] load skip: {e}")

    def save(self) -> None:
        try:
            payload = {
                "schema_version": 2,
                "policy_version": POLICY_VERSION,
                "target_event": self.target_event,
                "accuracy_estimate": self.accuracy_estimate,
                "last_brier": self.last_brier,
                "last_logloss": self.last_logloss,
                "rounds_seen": self.rounds_seen,
                "duplicate_skips": self.duplicate_skips,
                "invalid_skips": self.invalid_skips,
                "module_hits": self.module_hits,
                "module_hits_note": "diagnostic_only_sign_agreement_not_promotion_metric",
                "last_promotion": self.last_promotion,
                "promotion_history": self.promotion_history[-20:],
                "frozen_candidate": self._frozen_candidate,
                "candidate_eval_rows": list(self._candidate_eval_rows)[-max(self.window * 2, self.promote_min_rounds * 2) :],
                "history_tail": list(self.history)[-self.window :],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            _atomic_write_json(self.state_path, payload)
        except Exception as e:
            logger.debug(f"[OnlineCalibrator] save fail: {e}")

    @staticmethod
    def _binary_logloss(p: float, y: float) -> float:
        p_clip = max(1e-6, min(1.0 - 1e-6, p))
        return -(y * math.log(p_clip) + (1.0 - y) * math.log(1.0 - p_clip))

    def calibration_metrics(self, bins: int = 5) -> Dict[str, Any]:
        """Compute proper scoring rules (Brier, log loss) and reliability bins."""
        rows = list(self.history)
        n = len(rows)
        if n == 0:
            return {
                "target_event": self.target_event,
                "calibration_status": "insufficient_data",
                "n": 0,
                "brier": None,
                "log_loss": None,
                "baseline_brier": None,
                "brier_skill_score": None,
                "reliability_bins": [],
            }
        brier_sum = 0.0
        ll_sum = 0.0
        y_sum = 0.0
        bucket_data: List[List[Tuple[float, float]]] = [[] for _ in range(max(2, bins))]
        nb = len(bucket_data)
        for r in rows:
            p = float(r["p_hat"])
            y = 1.0 if r.get("won") else 0.0
            brier_sum += (p - y) ** 2
            ll_sum += self._binary_logloss(p, y)
            y_sum += y
            idx = min(nb - 1, max(0, int(p * nb)))
            bucket_data[idx].append((p, y))

        base_rate = y_sum / n
        baseline_brier = base_rate * (1.0 - base_rate)
        mean_brier = brier_sum / n
        mean_ll = ll_sum / n
        bss = (1.0 - mean_brier / baseline_brier) if baseline_brier > 1e-9 else None

        rel_bins = []
        for i, pts in enumerate(bucket_data):
            if not pts:
                continue
            avg_p = sum(x[0] for x in pts) / len(pts)
            emp_y = sum(x[1] for x in pts) / len(pts)
            rel_bins.append({
                "bin": f"[{i/nb:.2f},{(i+1)/nb:.2f})",
                "n": len(pts),
                "mean_p_hat": round(avg_p, 4),
                "empirical_rate": round(emp_y, 4),
                "gap": round(abs(avg_p - emp_y), 4),
            })

        return {
            "target_event": self.target_event,
            "calibration_status": "online_unvalidated" if n < self.min_total_samples else "evaluated_online",
            "n": n,
            "base_rate": round(base_rate, 5),
            "brier": round(mean_brier, 5),
            "log_loss": round(mean_ll, 5),
            "baseline_brier": round(baseline_brier, 5),
            "brier_skill_score": round(bss, 5) if bss is not None else None,
            "reliability_bins": rel_bins,
        }

    def _propose_candidate_weights(self, base_weights: Dict[str, float]) -> Dict[str, float]:
        """Build a bounded, normalized candidate weight dict respecting per-module floor & Markov cap."""
        candidate = dict(base_weights)
        changed = False
        per_max = {"A12_MARKOV": self.max_markov_weight}
        for mid_id, bucket in self.module_hits.items():
            n = int(bucket.get("n") or 0)
            if n < max(10, self.promote_min_rounds // 2) or mid_id not in candidate:
                continue
            rate = float(bucket.get("correct", 0)) / n
            lo_i = max(self.weight_min, self.weight_floor.get(mid_id, self.weight_min))
            hi_i = min(self.weight_max, per_max.get(mid_id, self.weight_max))
            if hi_i < lo_i:
                hi_i = lo_i
            if rate >= 0.58:
                candidate[mid_id] = min(hi_i, float(candidate[mid_id]) + self.weight_step)
                changed = True
            elif rate <= 0.42:
                candidate[mid_id] = max(lo_i, float(candidate[mid_id]) - self.weight_step)
                changed = True
        if not changed:
            return {}
        return _normalize_bounded_weights(
            candidate,
            self.weight_min,
            self.weight_max,
            per_module_min=self.weight_floor,
            per_module_max=per_max,
        )

    def _evaluate_promotion_gate(self, recent: List[Dict[str, Any]]) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Strict chronological promotion gate:
        1. Must have >= promote_min_rounds in recent window AND >= min_total_samples overall.
        2. Never promote on tiny/noisy samples (fixed inverted `<` bug).
        3. Requires strictly improving Brier AND log loss on the frozen out-of-sample tail
           relative to baseline half when require_improvement=True.
        """
        details: Dict[str, Any] = {
            "recent_n": len(recent),
            "rounds_seen": self.rounds_seen,
            "promote_min_rounds": self.promote_min_rounds,
            "min_total_samples": self.min_total_samples,
        }
        if len(recent) < self.promote_min_rounds:
            return False, "insufficient_recent_window", details
        if self.rounds_seen < self.min_total_samples:
            return False, "insufficient_total_samples", details

        if self._frozen_candidate is not None:
            eval_rows = list(self._candidate_eval_rows)
            details["candidate_eval_n"] = len(eval_rows)
            if len(eval_rows) < self.promote_min_rounds:
                return False, "awaiting_frozen_candidate_oos_samples", details
            cand_brier = sum(float(r["brier"]) for r in eval_rows) / len(eval_rows)
            cand_ll = sum(float(r["log_loss"]) for r in eval_rows) / len(eval_rows)
            base_brier = float(self._frozen_candidate.get("baseline_brier", 1.0))
            base_ll = float(self._frozen_candidate.get("baseline_logloss", 10.0))
            details["candidate_brier"] = round(cand_brier, 5)
            details["baseline_brier"] = round(base_brier, 5)
            details["candidate_logloss"] = round(cand_ll, 5)
            details["baseline_logloss"] = round(base_ll, 5)

            # Stability check: second half of OOS eval cannot dramatically regress vs first half
            half = len(eval_rows) // 2
            b_h1 = sum(float(r["brier"]) for r in eval_rows[:half]) / max(1, half)
            b_h2 = sum(float(r["brier"]) for r in eval_rows[half:]) / max(1, len(eval_rows) - half)
            stable = b_h2 <= b_h1 + 0.015
            details["oos_stable"] = stable
            if not stable:
                return False, "oos_candidate_unstable", details

            if self.require_improvement:
                improved_brier = cand_brier <= (base_brier - self.min_brier_improvement)
                improved_ll = cand_ll <= (base_ll - self.min_logloss_improvement)
                if not (improved_brier and improved_ll):
                    return False, "oos_candidate_did_not_beat_baseline", details
            return True, "oos_frozen_candidate_passed", details

        # Without a frozen candidate evaluated strictly out-of-sample, do not promote.
        return False, "no_frozen_oos_candidate", details

    def rollback_weights(self) -> bool:
        """Restore the last saved rollback checkpoint into weights_path."""
        if not os.path.isfile(self.rollback_path):
            return False
        with open(self.rollback_path, "r", encoding="utf-8") as f:
            backup = json.load(f)
        if not isinstance(backup, dict) or not isinstance(backup.get("weights"), dict):
            return False
        _atomic_write_json(self.weights_path, backup)
        return True

    def observe_settlement(
        self,
        *,
        won: bool,
        p_hat: float = 0.5,
        contributions: Optional[List[Dict[str, Any]]] = None,
        fusion_weights: Optional[Dict[str, float]] = None,
        panel: int = 1,
        round_no: int = 0,
        stake: float = 0.0,
    ) -> Dict[str, Any]:
        """
        Call after a settled bet paired to its frozen pre-round prediction.
        Returns diagnostic dict; stages frozen candidates and promotes only
        after strict chronological out-of-sample validation.
        """
        if not self.enabled:
            return {"enabled": False}

        # Validate p_hat finiteness strictly (never silently clamp NaN/Inf)
        try:
            raw_p = float(p_hat)
        except (TypeError, ValueError):
            self.invalid_skips += 1
            return {"enabled": True, "skipped": True, "reason": "invalid_p_hat"}
        if not math.isfinite(raw_p):
            self.invalid_skips += 1
            return {"enabled": True, "skipped": True, "reason": "non_finite_p_hat"}

        rn = int(round_no or 0)
        pn = int(panel or 1)
        if rn > 0:
            key = (pn, rn)
            if key in self._seen_round_set:
                self.duplicate_skips += 1
                return {"enabled": True, "skipped": True, "reason": "duplicate_round_settlement", "round_no": rn}
            if len(self._seen_rounds) == self._seen_rounds.maxlen:
                oldest = self._seen_rounds.popleft()
                self._seen_round_set.discard(oldest)
            self._seen_rounds.append(key)
            self._seen_round_set.add(key)

        y = 1.0 if won else 0.0
        p = max(0.01, min(0.99, raw_p))
        brier = (p - y) ** 2
        logloss = self._binary_logloss(p, y)

        contribs = contributions or []
        active_ids = []
        for c in contribs:
            if not isinstance(c, dict):
                continue
            mid = str(c.get("module_id") or "")
            if not mid:
                continue
            try:
                score = float(c.get("contribution", c.get("score", 0.0)) or 0.0)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(score):
                continue
            active_ids.append(mid)
            # Diagnostic sign-agreement ONLY (not used as a calibration proof)
            bucket = self.module_hits.setdefault(mid, {"n": 0, "correct": 0})
            bucket["n"] += 1
            aligned = (score >= 0 and won) or (score < 0 and not won)
            if aligned:
                bucket["correct"] += 1

        row = {
            "round": rn,
            "panel": pn,
            "won": bool(won),
            "p_hat": round(p, 5),
            "brier": round(brier, 5),
            "log_loss": round(logloss, 5),
            "modules": active_ids,
            "stake": float(stake) if math.isfinite(float(stake)) else 0.0,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        self.history.append(row)
        self.rounds_seen += 1

        if self._frozen_candidate is not None and rn > int(self._frozen_candidate.get("frozen_at_round", -1)):
            self._candidate_eval_rows.append(row)

        recent = list(self.history)[-self.window :]
        if recent:
            acc = 100.0 * sum(1 for r in recent if r.get("won")) / len(recent)
            avg_brier = sum(float(r.get("brier", 0.5)) for r in recent) / len(recent)
            avg_ll = sum(float(r.get("log_loss", 0.69315)) for r in recent) / len(recent)
            self.accuracy_estimate = round(0.6 * self.accuracy_estimate + 0.4 * acc, 3)
            self.last_brier = round(avg_brier, 5)
            self.last_logloss = round(avg_ll, 5)

        weight_updates: Dict[str, float] = {}
        promoted = False
        gate_reason = "not_evaluated"
        gate_details: Dict[str, Any] = {}

        if fusion_weights and len(recent) >= self.promote_min_rounds and self.rounds_seen >= self.min_total_samples:
            # Stage a frozen candidate if none exists yet (uses strictly past data)
            if self._frozen_candidate is None:
                proposed = self._propose_candidate_weights(fusion_weights)
                if proposed:
                    self._frozen_candidate = {
                        "weights": proposed,
                        "frozen_at_round": rn,
                        "frozen_at": datetime.now(timezone.utc).isoformat(),
                        "baseline_brier": self.last_brier,
                        "baseline_logloss": self.last_logloss,
                    }
                    self._candidate_eval_rows = []
                    weight_updates = proposed
                    gate_reason = "candidate_frozen_for_oos_eval"
                else:
                    gate_reason = "no_candidate_change"
            else:
                allow_promote, gate_reason, gate_details = self._evaluate_promotion_gate(recent)
                weight_updates = dict(self._frozen_candidate["weights"])
                if allow_promote and not self.shadow_mode and self.auto_promote:
                    try:
                        # Save rollback checkpoint of previous weights file if present
                        if os.path.isfile(self.weights_path):
                            with open(self.weights_path, "r", encoding="utf-8") as prev_f:
                                prev_payload = json.load(prev_f)
                            _atomic_write_json(self.rollback_path, prev_payload)
                        import hashlib as _hl
                        _canon_w = json.dumps(weight_updates, sort_keys=True, separators=(",", ":"))
                        payload = {
                            "schema_version": 2,
                            "policy_version": POLICY_VERSION,
                            "weights": weight_updates,
                            "checksum": _hl.sha256(_canon_w.encode("utf-8")).hexdigest(),
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                            "source": "online_calibrator_oos_promoted",
                            "target_event": self.target_event,
                            "accuracy_estimate": self.accuracy_estimate,
                            "brier": gate_details.get("candidate_brier", self.last_brier),
                            "log_loss": gate_details.get("candidate_logloss", self.last_logloss),
                            "promotion_gate": gate_details,
                        }
                        # Fail-closed contract check against ModuleFusion validator before writing
                        try:
                            from module_fusion import validate_persisted_weights_payload
                            _ok_p, _err_p, _ = validate_persisted_weights_payload(
                                payload,
                                max_weight_bound=max(self.weight_max, 0.40),
                                max_markov_weight=self.max_markov_weight,
                            )
                            if not _ok_p:
                                gate_reason = f"promote_contract_rejected:{_err_p}"
                                self._frozen_candidate = None
                                self._candidate_eval_rows = []
                                self.save()
                                return {
                                    "enabled": True,
                                    "won": bool(won),
                                    "target_event": self.target_event,
                                    "brier": round(brier, 5),
                                    "log_loss": round(logloss, 5),
                                    "accuracy_estimate": self.accuracy_estimate,
                                    "last_brier": self.last_brier,
                                    "last_logloss": self.last_logloss,
                                    "weight_updates": weight_updates,
                                    "promoted": False,
                                    "gate_reason": gate_reason,
                                    "gate_details": gate_details,
                                    "rounds_seen": self.rounds_seen,
                                    "shadow_mode": self.shadow_mode,
                                }
                        except ImportError:
                            pass
                        _atomic_write_json(self.weights_path, payload)
                        ts = datetime.now(timezone.utc).isoformat()
                        self.last_promotion = ts
                        self.promotion_history.append({
                            "promoted_at": ts,
                            "round_no": rn,
                            "gate": gate_details,
                        })
                        promoted = True
                        self._frozen_candidate = None
                        self._candidate_eval_rows = []
                    except Exception as e:
                        logger.debug(f"[OnlineCalibrator] promote fail: {e}")
                        gate_reason = f"promote_write_error:{e}"
                elif allow_promote and (self.shadow_mode or not self.auto_promote):
                    gate_reason = "passed_but_shadow_or_manual_only"
                    self._frozen_candidate = None
                    self._candidate_eval_rows = []
                elif gate_reason in ("oos_candidate_unstable", "oos_candidate_did_not_beat_baseline"):
                    # Discard failed frozen candidate so a new one can be evaluated later
                    self._frozen_candidate = None
                    self._candidate_eval_rows = []
        elif fusion_weights:
            gate_reason = "insufficient_samples"

        self.save()
        return {
            "enabled": True,
            "won": bool(won),
            "target_event": self.target_event,
            "brier": round(brier, 5),
            "log_loss": round(logloss, 5),
            "accuracy_estimate": self.accuracy_estimate,
            "last_brier": self.last_brier,
            "last_logloss": self.last_logloss,
            "weight_updates": weight_updates,
            "promoted": promoted,
            "gate_reason": gate_reason,
            "gate_details": gate_details,
            "rounds_seen": self.rounds_seen,
            "shadow_mode": self.shadow_mode,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "shadow_mode": self.shadow_mode,
            "auto_promote": self.auto_promote,
            "target_event": self.target_event,
            "accuracy_estimate": self.accuracy_estimate,
            "last_brier": self.last_brier,
            "last_logloss": self.last_logloss,
            "rounds_seen": self.rounds_seen,
            "duplicate_skips": self.duplicate_skips,
            "invalid_skips": self.invalid_skips,
            "module_hits": self.module_hits,
            "module_hits_note": "diagnostic_only_sign_agreement",
            "last_promotion": self.last_promotion,
            "has_frozen_candidate": self._frozen_candidate is not None,
        }

