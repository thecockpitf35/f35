# -*- coding: utf-8 -*-
"""
Spell Engine — live cold-depth / dry-spell σ for Aviator.
================================================================
Additive intelligence layer (Phase 1). Does NOT place bets.
Feeds injector timing hints and optional T floor/ceiling suggestions.

Math mirrors cold_depth_transition_analysis / jp_predix SpellStats:
  - Binary series of cold rounds (< threshold)
  - Dry-spell lengths between warm breaks
  - Current dry spell vs historical mean → deviation_sigma

Shadow mode logs "would inject / would lower T" without forcing action.
"""
from __future__ import annotations

import json
import logging
import math
import os
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger("SpellEngine")


@dataclass
class SpellStats:
    mean: float = 0.0
    median: float = 0.0
    stdev: float = 0.0
    variance: float = 0.0
    min: float = 0.0
    max: float = 0.0
    current_dry_spell: int = 0
    deviation_sigma: float = 0.0
    frequency_pct: float = 0.0
    n_spells: int = 0
    n_samples: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _median(xs: List[float]) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    n = len(s)
    mid = n // 2
    if n % 2:
        return float(s[mid])
    return float(s[mid - 1] + s[mid]) / 2.0


def calculate_spell_stats(series: List[int]) -> SpellStats:
    """
    series: list of 0/1 where 1 = event occurred (e.g. warm break / hit),
            0 = dry (cold / miss).
    For cold-spell tracking we typically use is_cold=1, is_warm=0 and
    measure runs of cold; here we follow jp convention: 1 = occurrence of
    the outcome of interest when measuring dry spells *between* hits.
    """
    n = len(series)
    if n == 0:
        return SpellStats()

    occurrences = sum(1 for v in series if v == 1)
    frequency_pct = round((occurrences / n) * 1000) / 10.0

    dry_spells: List[float] = []
    current = 0
    for v in series:
        if v == 1:
            dry_spells.append(float(current))
            current = 0
        else:
            current += 1
    final_dry = current

    if not dry_spells:
        return SpellStats(
            mean=float(n),
            median=float(n),
            stdev=0.0,
            variance=0.0,
            min=float(n),
            max=float(n),
            current_dry_spell=final_dry,
            deviation_sigma=0.0,
            frequency_pct=frequency_pct,
            n_spells=0,
            n_samples=n,
        )

    mean_v = sum(dry_spells) / len(dry_spells)
    var_v = sum((x - mean_v) ** 2 for x in dry_spells) / len(dry_spells)
    std_v = math.sqrt(var_v)
    dev = (final_dry - mean_v) / std_v if std_v > 1e-9 else 0.0

    return SpellStats(
        mean=round(mean_v, 4),
        median=round(_median(dry_spells), 4),
        stdev=round(std_v, 4),
        variance=round(var_v, 4),
        min=float(min(dry_spells)),
        max=float(max(dry_spells)),
        current_dry_spell=int(final_dry),
        deviation_sigma=round(dev, 4),
        frequency_pct=frequency_pct,
        n_spells=len(dry_spells),
        n_samples=n,
    )


class SpellEngine:
    """
    Rolling cold/warm observer for live Aviator rounds.

    update(crash) each round.
    query() returns stats + shadow recommendations.
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = config or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.shadow_mode = bool(cfg.get("shadow_mode", True))  # log only by default
        self.cold_threshold = float(cfg.get("cold_threshold", 2.0))
        self.window = int(cfg.get("window", 500))
        self.sigma_inject = float(cfg.get("sigma_inject_threshold", 1.5))
        self.sigma_t_floor = float(cfg.get("sigma_t_floor_threshold", 1.8))
        self.min_samples = int(cfg.get("min_samples", 40))
        self.t_floor_min = int(cfg.get("t_floor_min", 2))
        self.t_floor_max_suggested = int(cfg.get("t_floor_max_suggested", 4))

        # series: 1 = warm break (>= threshold), 0 = cold
        self._warm_series: Deque[int] = deque(maxlen=max(50, self.window))
        self._crashes: Deque[float] = deque(maxlen=max(50, self.window))
        self._last_stats: SpellStats = SpellStats()
        self._last_advice: Dict[str, Any] = {}
        self._updates = 0

        # optional warm-start from disk
        data_dir = str(cfg.get("data_dir", "round_data"))
        if bool(cfg.get("warm_start", True)):
            self._warm_start(data_dir)

        logger.info(
            f"[SpellEngine] enabled={self.enabled} shadow={self.shadow_mode} "
            f"window={self.window} cold<{self.cold_threshold}x "
            f"σ_inject={self.sigma_inject} samples={len(self._warm_series)}"
        )

    def _warm_start(self, data_dir: str) -> None:
        path = os.path.join(data_dir, "all_rounds.jsonl")
        if not os.path.isfile(path):
            return
        try:
            # read tail efficiently
            with open(path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                block = min(size, 1024 * 512)
                f.seek(max(0, size - block))
                text = f.read().decode("utf-8", errors="replace")
            lines = [ln for ln in text.splitlines() if ln.strip()][-self.window :]
            for ln in lines:
                try:
                    o = json.loads(ln)
                except Exception:
                    continue
                m = o.get("crash_multiplier") or o.get("multiplier") or o.get("crash")
                if m is None:
                    continue
                try:
                    crash = float(m)
                except Exception:
                    continue
                self._crashes.append(crash)
                self._warm_series.append(1 if crash >= self.cold_threshold else 0)
            self._last_stats = calculate_spell_stats(list(self._warm_series))
            logger.info(
                f"[SpellEngine] warm-start n={len(self._warm_series)} "
                f"σ={self._last_stats.deviation_sigma} dry={self._last_stats.current_dry_spell}"
            )
        except Exception as e:
            logger.debug(f"[SpellEngine] warm-start skip: {e}")

    def update(self, crash: float, round_no: int = 0) -> SpellStats:
        if not self.enabled:
            return self._last_stats
        try:
            c = float(crash)
        except Exception:
            return self._last_stats
        self._crashes.append(c)
        self._warm_series.append(1 if c >= self.cold_threshold else 0)
        self._updates += 1
        self._last_stats = calculate_spell_stats(list(self._warm_series))
        self._last_advice = self._build_advice(self._last_stats)
        if self.shadow_mode and self._updates % 25 == 0:
            logger.info(
                f"[SpellEngine:shadow] r={round_no} dry={self._last_stats.current_dry_spell} "
                f"σ={self._last_stats.deviation_sigma} advice={self._last_advice.get('tags')}"
            )
        return self._last_stats

    def _build_advice(self, st: SpellStats) -> Dict[str, Any]:
        tags: List[str] = []
        would_inject = False
        would_lower_t = False
        suggested_t_floor: Optional[int] = None
        inject_urgency = 0.0

        if st.n_samples < self.min_samples:
            return {
                "ready": False,
                "would_inject": False,
                "would_lower_t": False,
                "suggested_t_floor": None,
                "inject_urgency": 0.0,
                "tags": ["WARMING_UP"],
                "reason": f"n={st.n_samples} < min_samples={self.min_samples}",
            }

        if st.deviation_sigma >= self.sigma_inject:
            would_inject = True
            inject_urgency = min(1.0, (st.deviation_sigma - self.sigma_inject) / 2.0 + 0.35)
            tags.append(f"SIGMA_INJECT σ={st.deviation_sigma:.2f}")

        if st.deviation_sigma >= self.sigma_t_floor and st.current_dry_spell >= 3:
            would_lower_t = True
            # Soft suggestion only — capital layer still owns T
            suggested_t_floor = max(
                self.t_floor_min,
                min(self.t_floor_max_suggested, max(2, int(st.mean) - 1)),
            )
            tags.append(f"T_FLOOR_HINT floor≈{suggested_t_floor}")

        if st.current_dry_spell >= max(5, int(st.mean + st.stdev)):
            tags.append("DEEP_DRY_SPELL")
            inject_urgency = max(inject_urgency, 0.55)

        reason = (
            f"dry={st.current_dry_spell} mean={st.mean:.2f} σ={st.deviation_sigma:.2f} "
            f"freq_warm={st.frequency_pct:.1f}%"
        )
        return {
            "ready": True,
            "would_inject": would_inject,
            "would_lower_t": would_lower_t,
            "suggested_t_floor": suggested_t_floor,
            "inject_urgency": round(inject_urgency, 4),
            "tags": tags or ["NEUTRAL"],
            "reason": reason,
            "shadow": self.shadow_mode,
        }

    def get_stats(self) -> SpellStats:
        return self._last_stats

    def get_advice(self) -> Dict[str, Any]:
        if not self._last_advice:
            self._last_advice = self._build_advice(self._last_stats)
        return dict(self._last_advice)

    def as_module_evidence(self) -> Dict[str, Any]:
        """Evidence packet for module_fusion."""
        st = self._last_stats
        adv = self.get_advice()
        # Score in [-1, +1]: positive = cold overdue / favorable for entry support
        score = 0.0
        if adv.get("ready"):
            score = max(-1.0, min(1.0, st.deviation_sigma / 3.0))
        return {
            "module_id": "A1_SPELL",
            "score": round(score, 4),
            "confidence": min(1.0, st.n_samples / max(1.0, float(self.min_samples * 2))),
            "reason": f"[A1] {adv.get('reason', '')}",
            "tags": list(adv.get("tags") or []),
            "would_inject": bool(adv.get("would_inject")),
            "would_lower_t": bool(adv.get("would_lower_t")),
            "suggested_t_floor": adv.get("suggested_t_floor"),
            "inject_urgency": float(adv.get("inject_urgency") or 0.0),
            "stats": st.to_dict(),
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "shadow_mode": self.shadow_mode,
            "updates": self._updates,
            "stats": self._last_stats.to_dict(),
            "advice": self.get_advice(),
        }
