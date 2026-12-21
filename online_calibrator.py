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
import os
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional

logger = logging.getLogger("OnlineCalibrator")

STATE_PATH = "analysis_report/online_calibrator_state.json"
WEIGHTS_PATH = "analysis_report/fusion_weights.json"


class OnlineCalibrator:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = config or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.shadow_mode = bool(cfg.get("shadow_mode", False))
        self.weight_step = float(cfg.get("weight_step", 0.015))
        self.weight_min = float(cfg.get("weight_min", 0.03))
        self.weight_max = float(cfg.get("weight_max", 0.35))
        self.window = int(cfg.get("window", 40))
        self.promote_min_rounds = int(cfg.get("promote_min_rounds", 20))
        self.require_improvement = bool(cfg.get("require_improvement", True))

        self.history: Deque[Dict[str, Any]] = deque(maxlen=max(50, self.window * 3))
        self.module_hits: Dict[str, Dict[str, int]] = {}
        self.accuracy_estimate = 50.0
        self.last_brier = 0.5
        self.rounds_seen = 0
        self.last_promotion: Optional[str] = None

        self._load()
        logger.info(
            f"[OnlineCalibrator] enabled={self.enabled} shadow={self.shadow_mode} "
            f"step={self.weight_step} window={self.window}"
        )

    def _load(self) -> None:
        try:
            if os.path.isfile(STATE_PATH):
                with open(STATE_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.accuracy_estimate = float(data.get("accuracy_estimate", 50.0))
                self.last_brier = float(data.get("last_brier", 0.5))
                self.rounds_seen = int(data.get("rounds_seen", 0))
                self.module_hits = data.get("module_hits") or {}
                self.last_promotion = data.get("last_promotion")
                for row in data.get("history_tail") or []:
                    if isinstance(row, dict):
                        self.history.append(row)
        except Exception as e:
            logger.debug(f"[OnlineCalibrator] load skip: {e}")

    def save(self) -> None:
        try:
            os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
            payload = {
                "accuracy_estimate": self.accuracy_estimate,
                "last_brier": self.last_brier,
                "rounds_seen": self.rounds_seen,
                "module_hits": self.module_hits,
                "last_promotion": self.last_promotion,
                "history_tail": list(self.history)[-self.window :],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            with open(STATE_PATH, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception as e:
            logger.debug(f"[OnlineCalibrator] save fail: {e}")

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
        Call after a settled bet. Returns diagnostic dict; optionally updates weights.
        """
        if not self.enabled:
            return {"enabled": False}

        y = 1.0 if won else 0.0
        p = max(0.01, min(0.99, float(p_hat)))
        # binary Brier
        brier = (p - y) ** 2

        contribs = contributions or []
        # modules with |contribution| meaningful
        active_ids = []
        for c in contribs:
            mid = str(c.get("module_id") or "")
            if not mid:
                continue
            active_ids.append(mid)
            bucket = self.module_hits.setdefault(mid, {"n": 0, "correct": 0})
            bucket["n"] += 1
            # If module score was positive and we won, or negative and we lost → "aligned"
            score = float(c.get("score", 0.0) or 0.0)
            aligned = (score >= 0 and won) or (score < 0 and not won)
            if aligned:
                bucket["correct"] += 1

        row = {
            "round": round_no,
            "panel": panel,
            "won": won,
            "p_hat": round(p, 4),
            "brier": round(brier, 5),
            "modules": active_ids,
            "stake": stake,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        self.history.append(row)
        self.rounds_seen += 1

        # rolling accuracy on recent
        recent = list(self.history)[-self.window :]
        if recent:
            acc = 100.0 * sum(1 for r in recent if r.get("won")) / len(recent)
            avg_brier = sum(float(r.get("brier", 0.5)) for r in recent) / len(recent)
            self.accuracy_estimate = round(0.6 * self.accuracy_estimate + 0.4 * acc, 3)
            self.last_brier = round(avg_brier, 5)

        weight_updates: Dict[str, float] = {}
        promoted = False

        if fusion_weights and len(recent) >= max(8, self.promote_min_rounds // 2):
            # Compare first half vs second half of window for improvement signal
            mid = len(recent) // 2
            first = recent[:mid] or recent
            second = recent[mid:] or recent
            b1 = sum(float(r.get("brier", 0.5)) for r in first) / max(1, len(first))
            b2 = sum(float(r.get("brier", 0.5)) for r in second) / max(1, len(second))
            improving = b2 <= b1 - 0.005

            new_weights = dict(fusion_weights)
            for mid_id, bucket in self.module_hits.items():
                n = int(bucket.get("n") or 0)
                if n < 5 or mid_id not in new_weights:
                    continue
                rate = float(bucket.get("correct", 0)) / n
                step = self.weight_step
                if rate >= 0.58:
                    new_weights[mid_id] = min(self.weight_max, new_weights[mid_id] + step)
                    weight_updates[mid_id] = new_weights[mid_id]
                elif rate <= 0.42:
                    new_weights[mid_id] = max(self.weight_min, new_weights[mid_id] - step)
                    weight_updates[mid_id] = new_weights[mid_id]

            # renormalize
            s = sum(max(0.0, float(v)) for v in new_weights.values()) or 1.0
            new_weights = {k: max(self.weight_min, float(v) / s) for k, v in new_weights.items()}

            allow_promote = (not self.require_improvement) or improving or len(recent) < self.promote_min_rounds
            if allow_promote and weight_updates and not self.shadow_mode:
                try:
                    os.makedirs(os.path.dirname(WEIGHTS_PATH) or ".", exist_ok=True)
                    with open(WEIGHTS_PATH, "w", encoding="utf-8") as f:
                        json.dump(
                            {
                                "weights": new_weights,
                                "updated_at": datetime.now(timezone.utc).isoformat(),
                                "source": "online_calibrator",
                                "accuracy_estimate": self.accuracy_estimate,
                                "brier": self.last_brier,
                            },
                            f,
                            indent=2,
                        )
                    self.last_promotion = datetime.now(timezone.utc).isoformat()
                    promoted = True
                except Exception as e:
                    logger.debug(f"[OnlineCalibrator] promote fail: {e}")
            elif self.shadow_mode and weight_updates:
                logger.info(
                    f"[OnlineCalibrator:shadow] would_update={weight_updates} "
                    f"improving={improving} brier={self.last_brier}"
                )

        self.save()
        return {
            "enabled": True,
            "won": won,
            "brier": brier,
            "accuracy_estimate": self.accuracy_estimate,
            "last_brier": self.last_brier,
            "weight_updates": weight_updates,
            "promoted": promoted,
            "rounds_seen": self.rounds_seen,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "shadow_mode": self.shadow_mode,
            "accuracy_estimate": self.accuracy_estimate,
            "last_brier": self.last_brier,
            "rounds_seen": self.rounds_seen,
            "module_hits": self.module_hits,
            "last_promotion": self.last_promotion,
        }
