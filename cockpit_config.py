#!/usr/bin/env python3
"""
cockpit_config.py — Hierarchical Configuration Precedence, Conflict Resolution,
Anchored Reference Bands, and Wave / Session / Sub-2x Cycle Adaptation Engine.

Architecture (3-Tier Precedence Contract):
  1. ImmutableInvariants (highest precedence — NEVER overridden by legacy YAML or live waves):
       - Canonical 1-based monotonic `round_idx` parity across all modules
       - Provably Fair house_edge = 0.03, feed gap censoring > 180.0s, session boundary > 900.0s
       - Masking vol_valid=False (zero-volume feed dropouts)
       - Active martingale sequence depth `M` freeze (zero mid-sequence shrink)
       - CausalSignalCalibrator Kill-Switch default (w_shtc = 0.00 until OOS BH-FDR q<0.05 & EV>0)
  2. AnchoredReferenceBands (slow, outlier-resistant structural baseline):
       - Dual-timescale separation: winsorized empirical mean + Bayesian shrinkage toward
         theoretical Pareto expectations prevent extreme spike clusters (50x/100x bursts)
         from distorting long-horizon center/dispersion, while preserving active wave sensitivity.
  3. LiveDynamicConfig + WaveSessionTracker (wave-, session-, & below-2x-cycle-aware adaptation):
       - Models sub-2.0x (`<2x`) grind cycles, spike renewal bursts (`>=20x/50x`), and
         post-outage / session boundaries.
       - Anti-whipsaw controls: Schmitt hysteresis bands, minimum phase dwell rounds,
         EMA smoothing, sample-size confidence shrinkage, and bounded guardrails coherent
         with BackboneGuardian posture and 1u/round bankroll caps.
"""

from __future__ import annotations

import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, asdict
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple


# =============================================================================
# Tier 1: Immutable Safety & Statistical Integrity Invariants
# =============================================================================
@dataclass(frozen=True)
class ImmutableInvariants:
    canonical_index_space: str = "round_idx_1based"
    house_edge: float = 0.03
    gap_censor_sec: float = 180.0
    session_gap_threshold_sec: float = 900.0
    mask_invalid_volume: bool = True
    kill_switch_default_zero_weight: bool = True
    freeze_active_sequence_depth: bool = True
    strict_causality: bool = True
    abs_min_T: int = 2
    abs_max_T: int = 9
    abs_min_M: int = 6
    abs_max_M: int = 20
    abs_min_hist_cold: int = 15
    abs_max_hist_cold: int = 22
    guardian_max_cap_guard: bool = True


DEFAULT_INVARIANTS = ImmutableInvariants()

DEFAULT_THRESHOLDS: Tuple[float, ...] = (
    1.5, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0, 200.0, 250.0, 500.0
)

DEFAULT_TRACKED_T: Tuple[float, ...] = (
    2.0, 5.0, 10.0, 20.0, 50.0, 100.0, 200.0, 250.0, 500.0
)


# =============================================================================
# Lightweight Cached YAML / Fallback Parser (zero hot-path file storms)
# =============================================================================
def _fallback_parse_simple_yaml(raw_text: str) -> Dict[str, Any]:
    """
    Safe indentation-based YAML subset parser when PyYAML is absent.
    Supports nested dicts, numeric dict keys, inline lists ([a, b]),
    multi-line `- item` lists, and `- key: val` list-of-dicts.
    """
    def _strip_comments(line: str) -> str:
        in_s = in_d = False
        out: List[str] = []
        for ch in line:
            if ch == "'" and not in_d:
                in_s = not in_s
            elif ch == '"' and not in_s:
                in_d = not in_d
            elif ch == "#" and not in_s and not in_d:
                break
            out.append(ch)
        return "".join(out).rstrip()

    def _split_top_level_comma(inner: str) -> List[str]:
        parts: List[str] = []
        buf: List[str] = []
        in_s = in_d = False
        for ch in inner:
            if ch == "'" and not in_d:
                in_s = not in_s
                buf.append(ch)
            elif ch == '"' and not in_s:
                in_d = not in_d
                buf.append(ch)
            elif ch == "," and not in_s and not in_d:
                parts.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
        if buf:
            parts.append("".join(buf))
        return parts

    def _parse_scalar(val: str) -> Any:
        v = val.strip()
        if not v:
            return None
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            return v[1:-1]
        low = v.lower()
        if low in ("true", "yes", "on"):
            return True
        if low in ("false", "no", "off"):
            return False
        if low in ("null", "none", "~"):
            return None
        if v.startswith("[") and v.endswith("]"):
            inner = v[1:-1].strip()
            if not inner:
                return []
            return [_parse_scalar(p) for p in _split_top_level_comma(inner)]
        try:
            if "." not in v and "e" not in low:
                return int(v)
            return float(v)
        except ValueError:
            return v

    def _parse_key(raw_key: str) -> Any:
        ks = raw_key.strip()
        if (ks.startswith('"') and ks.endswith('"')) or (ks.startswith("'") and ks.endswith("'")):
            return ks[1:-1]
        try:
            if "." not in ks and "e" not in ks.lower():
                return int(ks)
            return float(ks)
        except ValueError:
            return ks

    lines: List[Tuple[int, str]] = []
    for raw in raw_text.splitlines():
        cleaned = _strip_comments(raw)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        lines.append((indent, cleaned.lstrip(" ")))

    root: Dict[str, Any] = {}
    # Stack holds (indent_level, container_dict_or_list)
    stack: List[Tuple[int, Any]] = [(-1, root)]

    n_lines = len(lines)
    for idx, (indent, stripped) in enumerate(lines):
        # Peek next line to tell whether an empty mapping value starts a dict or a list
        next_is_seq = False
        if idx + 1 < n_lines:
            n_ind, n_str = lines[idx + 1]
            if (n_str == "-" or n_str.startswith("- ")) and n_ind >= indent:
                next_is_seq = True

        if stripped == "-" or stripped.startswith("- "):
            # Pop down to the enclosing list at or above this indent (or parent container)
            while len(stack) > 1 and not isinstance(stack[-1][1], list):
                stack.pop()
            while len(stack) > 1 and isinstance(stack[-1][1], list) and indent < stack[-1][0]:
                stack.pop()
                while len(stack) > 1 and not isinstance(stack[-1][1], list):
                    stack.pop()
            if not isinstance(stack[-1][1], list):
                continue
            target_list = stack[-1][1]
            item_str = stripped[2:].strip() if stripped.startswith("- ") else ""
            if not item_str:
                sub_d: Dict[str, Any] = {}
                target_list.append(sub_d)
                stack.append((indent + 1, sub_d))
                continue
            # Check `- key: val` inside list
            in_q = False
            colon_pos = -1
            for ci, ch in enumerate(item_str):
                if ch in ("'", '"'):
                    in_q = not in_q
                elif ch == ":" and not in_q and (ci + 1 == len(item_str) or item_str[ci + 1] == " "):
                    colon_pos = ci
                    break
            if colon_pos > 0:
                k_part = _parse_key(item_str[:colon_pos])
                r_part = item_str[colon_pos + 1 :].strip()
                item_dict: Dict[str, Any] = {}
                target_list.append(item_dict)
                stack.append((indent + 1, item_dict))
                if r_part == "":
                    sub_obj: Any = [] if next_is_seq else {}
                    item_dict[k_part] = sub_obj
                    stack.append((indent + 2, sub_obj))
                else:
                    item_dict[k_part] = _parse_scalar(r_part)
            else:
                target_list.append(_parse_scalar(item_str))
            continue

        # Standard mapping entry `key: value`
        in_q = False
        colon_pos = -1
        for ci, ch in enumerate(stripped):
            if ch in ("'", '"'):
                in_q = not in_q
            elif ch == ":" and not in_q and (ci + 1 == len(stripped) or stripped[ci + 1] == " "):
                colon_pos = ci
                break
        if colon_pos < 0:
            continue

        key = _parse_key(stripped[:colon_pos])
        rest = stripped[colon_pos + 1 :].strip()

        while len(stack) > 1 and (isinstance(stack[-1][1], list) or indent <= stack[-1][0]):
            stack.pop()
        if not isinstance(stack[-1][1], dict):
            continue
        parent = stack[-1][1]
        if rest == "":
            sub_container: Any = [] if next_is_seq else {}
            parent[key] = sub_container
            stack.append((indent, sub_container))
        else:
            parent[key] = _parse_scalar(rest)
    return root


def _load_yaml_dict(path: str) -> Dict[str, Any]:
    if not path or not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        raw = f.read()
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(raw)
        return dict(loaded) if isinstance(loaded, dict) else {}
    except ImportError:
        return _fallback_parse_simple_yaml(raw)
    except Exception:
        return {}


def _lookup_numeric_key(d: Any, target: float) -> Any:
    """Look up a numeric threshold key across float/int/string YAML representations."""
    if not isinstance(d, dict):
        return None
    if target in d:
        return d[target]
    ti = int(round(target))
    if abs(target - ti) < 1e-6 and ti in d:
        return d[ti]
    for k, v in d.items():
        try:
            if abs(float(k) - float(target)) < 1e-4:
                return v
        except (TypeError, ValueError):
            continue
    return None


# =============================================================================
# Tier 2: Anchored Reference Bands (Winsorized + Bayesian Shrinkage)
# =============================================================================
def compute_winsorized_gap_reference(
    gaps: Sequence[int],
    target: float,
    house_edge: float = DEFAULT_INVARIANTS.house_edge,
    winsor_hi_q: float = 0.96,
    prior_n: float = 6.0,
) -> Dict[str, float]:
    """
    Compute outlier-resistant slow reference statistics for inter-hit gaps.
    Winsorizes the extreme upper tail (`> winsor_hi_q`, typically extreme multi-wave
    drought outliers) before shrinking toward the Provably Fair Pareto expectation so
    one extreme wave cannot distort structural reference bands.
    """
    tf = max(1.01, float(target))
    theo_p = max(1e-6, min(0.99, (1.0 - float(house_edge)) / tf))
    theo_mean = 1.0 / theo_p
    theo_sd = math.sqrt((1.0 - theo_p) / (theo_p * theo_p))

    n = len(gaps)
    if n == 0:
        return {
            "n": 0.0,
            "theo_mean": round(theo_mean, 3),
            "theo_sd": round(theo_sd, 3),
            "winsor_mean": round(theo_mean, 3),
            "raw_mean": round(theo_mean, 3),
            "median": round(theo_mean * math.log(2.0), 3),
            "p90": round(-math.log(0.10) * theo_mean, 3),
            "shrink_mean": round(theo_mean, 3),
            "shrink_sd": round(theo_sd, 3),
        }

    svals = sorted(float(x) for x in gaps)
    raw_mean = sum(svals) / n
    mid = n // 2
    med = svals[mid] if (n % 2 == 1) else 0.5 * (svals[mid - 1] + svals[mid])

    def _q(qv: float) -> float:
        pos = max(0.0, min(1.0, qv)) * (n - 1)
        lo = int(math.floor(pos))
        hi = int(math.ceil(pos))
        if lo == hi:
            return svals[lo]
        frac = pos - lo
        return svals[lo] * (1.0 - frac) + svals[hi] * frac

    p90 = _q(0.90)
    if n >= 12:
        hi_cap = _q(winsor_hi_q)
        lo_cap = _q(0.02)
        wvals = [min(hi_cap, max(lo_cap, x)) for x in svals]
    else:
        wvals = svals
    w_mean = sum(wvals) / n
    if n > 1:
        w_var = sum((x - w_mean) ** 2 for x in wvals) / (n - 1)
        w_sd = math.sqrt(max(0.0, w_var))
    else:
        w_sd = theo_sd

    shrink_mean = (n * w_mean + prior_n * theo_mean) / (n + prior_n)
    shrink_sd = (n * w_sd + prior_n * theo_sd) / (n + prior_n) if n > 1 else theo_sd

    return {
        "n": float(n),
        "theo_mean": round(theo_mean, 3),
        "theo_sd": round(theo_sd, 3),
        "winsor_mean": round(w_mean, 3),
        "raw_mean": round(raw_mean, 3),
        "median": round(med, 3),
        "p90": round(p90, 3),
        "shrink_mean": round(shrink_mean, 3),
        "shrink_sd": round(shrink_sd, 3),
    }


@dataclass
class AnchoredReferenceBands:
    """Slow-moving structural baselines immune to transient wave distortion or 103k+ dilution."""

    hist_max_cold: int = 15
    baseline_sub2x_rate: float = 0.517
    baseline_mid_hit_rate_5x: float = 0.194
    baseline_spike_rate_20x: float = 0.0485
    baseline_spike_rate_50x: float = 0.0194
    archive_rounds_seen: int = 0
    max_observed_cold_streak: int = 0
    target_bands: Dict[float, Dict[str, float]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.target_bands is None:
            self.target_bands = {}


# =============================================================================
# Tier 3: Wave, Session & Below-2x Cycle Tracker + Anti-Whipsaw Dynamic Config
# =============================================================================
WAVE_EQUILIBRIUM = "EQUILIBRIUM"
WAVE_SUB2X_GRIND = "SUB2X_GRIND"
WAVE_SPIKE_EXPANSION = "SPIKE_EXPANSION"
WAVE_HIGH_VAR_CHOP = "HIGH_VARIANCE_CHOP"
WAVE_POST_OUTAGE = "POST_OUTAGE_REWARM"


class WaveSessionTracker:
    """
    Models incoming rounds as overlapping waves, sessions, and below-2x cycles:
      1. Sub-2.0x (`<2x`) cycle analyzer: fast EMA & medium EMA miss rate,
         completed cold-streak cluster density (4+, 6+, 8+, 12+), active cold pressure.
      2. Spike burst / renewal wave tracker: exponentially weighted 20x+/50x+/100x+
         burst intensity & inter-spike compression.
      3. Session / outage boundary handler: smooth re-warm gate on disconnects
         (`gap_sec > gap_censor_sec` or `session_gap_threshold_sec`) + sample-count
         confidence scaling so tick-1 or post-outage ticks never oscillate wildly.
    """

    def __init__(
        self,
        invariants: ImmutableInvariants = DEFAULT_INVARIANTS,
        fast_span: int = 18,
        med_span: int = 60,
        rewarm_rounds: int = 18,
        min_phase_dwell: int = 8,
    ):
        self.inv = invariants
        self.fast_alpha = 2.0 / (max(4, int(fast_span)) + 1.0)
        self.med_alpha = 2.0 / (max(10, int(med_span)) + 1.0)
        self.rewarm_rounds = max(6, int(rewarm_rounds))
        self.min_phase_dwell = max(3, int(min_phase_dwell))
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.total_rounds: int = 0
            self.session_id: int = 1
            self.session_rounds: int = 0
            self.rewarm_remaining: int = self.rewarm_rounds
            self._last_round_idx: int = 0
            self._last_ts_epoch: Optional[float] = None

            # Sub-2.0x cycle state
            self.cur_sub2x_streak: int = 0
            self.cur_hot2x_streak: int = 0
            self.max_session_sub2x_streak: int = 0
            self.completed_sub2x_runs: Deque[int] = deque(maxlen=60)
            self.sub2x_ema_fast: float = 1.0 - (1.0 - self.inv.house_edge) / 2.0  # ~0.515
            self.sub2x_ema_med: float = self.sub2x_ema_fast

            # Spike burst / renewal wave state (>=20x, >=50x, >=100x)
            self.spike20_ema: float = (1.0 - self.inv.house_edge) / 20.0
            self.spike50_ema: float = (1.0 - self.inv.house_edge) / 50.0
            self.rounds_since_20x: int = 0
            self.rounds_since_50x: int = 0
            self.rounds_since_100x: int = 0

            # Log-return variance proxy for Chop detection
            self.log_crashes: Deque[float] = deque(maxlen=40)

            # Hysteresis & anti-whipsaw phase state
            self.phase: str = WAVE_POST_OUTAGE
            self.phase_dwell: int = 0
            self.sub2x_pressure: float = 0.0
            self.spike_heat: float = 0.0
            self.confidence: float = 0.0

    def observe(
        self,
        crash: float,
        round_idx: int,
        ts_epoch: Optional[float] = None,
        gap_sec: Optional[float] = None,
    ) -> Dict[str, Any]:
        try:
            c_val = float(crash)
        except (TypeError, ValueError):
            return self.get_state()
        if not math.isfinite(c_val) or c_val <= 0.0:
            return self.get_state()

        with self._lock:
            r_idx = int(round_idx)
            if r_idx <= self._last_round_idx:
                return self.get_state()

            inferred_gap = gap_sec
            if inferred_gap is None and ts_epoch is not None and self._last_ts_epoch is not None:
                inferred_gap = float(ts_epoch) - self._last_ts_epoch

            is_session_break = (
                inferred_gap is not None and float(inferred_gap) > self.inv.session_gap_threshold_sec
            )
            is_outage_break = (
                (inferred_gap is not None and float(inferred_gap) > self.inv.gap_censor_sec)
                or (self._last_round_idx > 0 and (r_idx - self._last_round_idx) > 1)
            )

            if is_session_break:
                self.session_id += 1
                self.session_rounds = 0
                self.rewarm_remaining = self.rewarm_rounds
                self.cur_sub2x_streak = 0
                self.cur_hot2x_streak = 0
                self.max_session_sub2x_streak = 0
                self.rounds_since_20x = 0
                self.rounds_since_50x = 0
                self.rounds_since_100x = 0
                self.sub2x_ema_fast = 0.515
                self.sub2x_ema_med = 0.515
                self.phase = WAVE_POST_OUTAGE
                self.phase_dwell = 0
            elif is_outage_break:
                # Feed discontinuity breaks active streak tracking without wiping slow medium memory
                self.rewarm_remaining = max(self.rewarm_remaining, self.rewarm_rounds // 2)
                self.cur_sub2x_streak = 0
                self.cur_hot2x_streak = 0
                self.phase = WAVE_POST_OUTAGE
                self.phase_dwell = 0

            self.total_rounds += 1
            self.session_rounds += 1
            if self.rewarm_remaining > 0:
                self.rewarm_remaining -= 1

            self.log_crashes.append(math.log(max(1.0, c_val)))

            # Sub-2.0x cycle updates
            is_sub2 = 1.0 if c_val < 2.0 else 0.0
            self.sub2x_ema_fast = (1.0 - self.fast_alpha) * self.sub2x_ema_fast + self.fast_alpha * is_sub2
            self.sub2x_ema_med = (1.0 - self.med_alpha) * self.sub2x_ema_med + self.med_alpha * is_sub2

            if c_val < 2.0:
                self.cur_sub2x_streak += 1
                if self.cur_sub2x_streak > self.max_session_sub2x_streak:
                    self.max_session_sub2x_streak = self.cur_sub2x_streak
                self.cur_hot2x_streak = 0
            else:
                if self.cur_sub2x_streak > 0:
                    self.completed_sub2x_runs.append(self.cur_sub2x_streak)
                else:
                    self.completed_sub2x_runs.append(0)
                self.cur_sub2x_streak = 0
                self.cur_hot2x_streak += 1

            # Spike burst wave updates
            hit20 = 1.0 if c_val >= 20.0 else 0.0
            hit50 = 1.0 if c_val >= 50.0 else 0.0
            spike_a = 2.0 / (25.0 + 1.0)
            self.spike20_ema = (1.0 - spike_a) * self.spike20_ema + spike_a * hit20
            self.spike50_ema = (1.0 - spike_a) * self.spike50_ema + spike_a * hit50

            self.rounds_since_20x = 0 if c_val >= 20.0 else (self.rounds_since_20x + 1)
            self.rounds_since_50x = 0 if c_val >= 50.0 else (self.rounds_since_50x + 1)
            self.rounds_since_100x = 0 if c_val >= 100.0 else (self.rounds_since_100x + 1)

            # Compute normalized wave pressures
            runs_recent = list(self.completed_sub2x_runs)[-35:]
            n_runs = max(1, len(runs_recent))
            c4_rate = sum(1 for r in runs_recent if r >= 4) / float(n_runs)
            c6_rate = sum(1 for r in runs_recent if r >= 6) / float(n_runs)
            c8_rate = sum(1 for r in runs_recent if r >= 8) / float(n_runs)

            # Baseline <2x miss rate ≈ 0.515; grid pressure combines fast EMA excess + cluster depth
            ema_excess = max(-0.25, min(0.35, self.sub2x_ema_fast - 0.515))
            cluster_excess = max(0.0, c6_rate - 0.04) * 2.5 + max(0.0, c8_rate - 0.015) * 4.0
            active_streak_push = max(0.0, (self.cur_sub2x_streak - 3) / 10.0)
            raw_sub2_pressure = max(0.0, min(1.0, (ema_excess / 0.18) * 0.45 + cluster_excess * 0.35 + active_streak_push * 0.25))

            # Spike burst heat: ratio vs PF baseline (0.0485 for 20x, 0.0194 for 50x)
            r20_ratio = self.spike20_ema / 0.0485
            r50_ratio = self.spike50_ema / 0.0194
            raw_spike_heat = max(0.0, min(1.0, (max(r20_ratio, r50_ratio) - 1.0) / 1.5))

            self.confidence = min(1.0, self.session_rounds / 30.0)
            self.sub2x_pressure = round(raw_sub2_pressure * self.confidence, 4)
            self.spike_heat = round(raw_spike_heat * self.confidence, 4)

            # Log-crash dispersion check for high variance chop
            chop_var = 0.0
            if len(self.log_crashes) >= 15:
                lc = list(self.log_crashes)
                mu_l = sum(lc) / len(lc)
                chop_var = sum((x - mu_l) ** 2 for x in lc) / (len(lc) - 1)

            # Schmitt-trigger hysteresis + min dwell phase classification
            self.phase_dwell += 1
            if self.rewarm_remaining > 0 or self.session_rounds < 8:
                desired = WAVE_POST_OUTAGE
            elif self.sub2x_pressure >= (0.42 if self.phase != WAVE_SUB2X_GRIND else 0.28):
                desired = WAVE_SUB2X_GRIND
            elif self.spike_heat >= (0.45 if self.phase != WAVE_SPIKE_EXPANSION else 0.28):
                desired = WAVE_SPIKE_EXPANSION
            elif chop_var >= 1.65 and c4_rate >= 0.14:
                desired = WAVE_HIGH_VAR_CHOP
            else:
                desired = WAVE_EQUILIBRIUM

            if desired == WAVE_POST_OUTAGE:
                if self.phase != WAVE_POST_OUTAGE:
                    self.phase = WAVE_POST_OUTAGE
                    self.phase_dwell = 0
            elif desired != self.phase and self.phase_dwell >= self.min_phase_dwell:
                self.phase = desired
                self.phase_dwell = 0

            self._last_round_idx = r_idx
            if ts_epoch is not None:
                self._last_ts_epoch = float(ts_epoch)

            return self.get_state()

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            runs_recent = list(self.completed_sub2x_runs)[-35:]
            n_runs = max(1, len(runs_recent))
            return {
                "phase": self.phase,
                "phase_dwell": self.phase_dwell,
                "session_id": self.session_id,
                "session_rounds": self.session_rounds,
                "rewarm_remaining": self.rewarm_remaining,
                "confidence": round(self.confidence, 3),
                "cur_sub2x_streak": self.cur_sub2x_streak,
                "cur_hot2x_streak": self.cur_hot2x_streak,
                "max_session_sub2x_streak": self.max_session_sub2x_streak,
                "sub2x_ema_fast": round(self.sub2x_ema_fast, 4),
                "sub2x_ema_med": round(self.sub2x_ema_med, 4),
                "sub2x_pressure": self.sub2x_pressure,
                "c4_density": round(sum(1 for r in runs_recent if r >= 4) / float(n_runs), 3),
                "c6_density": round(sum(1 for r in runs_recent if r >= 6) / float(n_runs), 3),
                "c8_density": round(sum(1 for r in runs_recent if r >= 8) / float(n_runs), 3),
                "spike_heat": self.spike_heat,
                "spike20_ema": round(self.spike20_ema, 4),
                "spike50_ema": round(self.spike50_ema, 4),
                "rounds_since_20x": self.rounds_since_20x,
                "rounds_since_50x": self.rounds_since_50x,
                "rounds_since_100x": self.rounds_since_100x,
            }


@dataclass
class LiveDynamicConfig:
    """Bounded, smoothed dynamic runtime parameters updated per round/wave step."""

    dynamic_T_anchor: int = 5
    dynamic_T_min: int = 2
    dynamic_T_max: int = 8
    dynamic_hist_max_cold: int = 15
    dynamic_M_cover: int = 11
    overload_entry_threshold: float = 0.85
    overload_soft_near_t: bool = True
    overload_soft_streak_margin: int = 2
    overload_soft_size_mult: float = 0.90
    se_soft_size_mult: float = 0.90
    se_pause_thr_mult: float = 1.00
    max_cooldown_rounds: int = 12
    secondary_target_ceiling: float = 3.0
    campaign_cap_mult: float = 1.0
    wave_rolling_window: int = 120
    regime_smoothing_alpha: float = 0.20

    # Dampen-only & precision intelligence locks
    allow_upsize: bool = False
    max_stake_multiplier: float = 1.0
    min_stake_multiplier: float = 0.70
    clamp_mid_ladder_to_pure_double: bool = True
    baseline_hit_prob: float = 0.485
    ladder_coverage: float = 0.92
    entry_defensive_floor: float = 0.70

    # Low-T cover & post-deep cold T-floor guard
    t2_unit_floor: float = 5.0
    t2_cover_kappa: float = 1.05
    t2_max_balance_frac: float = 0.85
    t_low_cover_kappa: float = 1.0
    t_low_max_unit: float = 2.0
    post_deep_cold_depth: int = 5
    post_deep_t_min: int = 4
    post_deep_t_floor_rounds: int = 8

    # Secondary panel bounds from control.* / p2_compounding.*
    sec_target_min: float = 1.5
    sec_target_max: float = 3.0
    sec_loss_cooldown_rounds: int = 5
    sec_max_cold_in_window: int = 2
    sec_cold_window: int = 5

    # Strategy/Bot resolved operational bounds
    base_T: int = 5
    base_M: int = 11
    M_range_min: int = 6
    M_range_max: int = 12
    min_stake: float = 1.0
    integer_stakes_only: bool = True
    bare_min_balance: float = 100.0
    base_capital_unit: float = 64.0
    sec_reserve_rounds: int = 10
    sec_reserve_unit: float = 10.0
    max_start_stake: float = 12.0
    max_bet_amount: float = 12276.0
    dry_run_balance: float = 10000.0
    auto_scale_stake: bool = True
    auto_scale_reference: float = 1682.0
    auto_scale_max_units: int = 20
    auto_scale_max_start: float = 0.0
    stake_scaling_enabled: bool = True
    max_scaled_stake: float = 12.0
    nro_dynamic_t_m: bool = True
    profit_target: float = 50.0
    stop_loss: float = -100.0
    start_bet_amount: float = 1.0

    # Capital Risk Authority (CRA) & tail renewal Pareto priors
    cra_enabled: bool = True
    cra_abort_active_on_high: bool = False
    cra_max_sequence_depth: int = 12
    cra_budget_normal: float = 1.0
    cra_budget_watch: float = 0.75
    cra_budget_elevated: float = 0.50
    cra_budget_high: float = 0.25
    cra_budget_extreme: float = 0.0
    cra_elevated_drawdown: float = 0.28
    cra_high_drawdown: float = 0.35
    cra_freeze_drawdown: float = 0.45
    tail_renewal_priors: Dict[float, float] = None  # type: ignore[assignment]

    # Regime policy
    t_regime_policy_enabled: bool = True
    t_regime_low_T_floor: int = 2
    t_regime_normal_floor: int = 4
    t_regime_hot_floor: int = 2
    t_regime_max_step_down: int = 2
    t_regime_prefer_t4_before_t2: bool = True
    t_regime_require_full_cover: bool = True
    t_regime_safe_actions: Tuple[str, ...] = ("EXPLOIT_AGGRESSIVE", "EXPLOIT_MILD", "STANDARD")
    t_regime_unsafe_actions: Tuple[str, ...] = ("DEFEND",)
    t_regime_safe_quadrants: Tuple[str, ...] = ("HOT", "EQUILIBRIUM", "EXPLOIT")
    t_regime_unsafe_quadrants: Tuple[str, ...] = ("COLD", "DEFEND", "OVERLOAD")

    # Capital Protection, Anti-Self-Inflicted-Loss, Principal Shield & Adaptive M16/17/18 Overrides
    disable_profit_stake_rescaling: bool = True
    require_net_positive_step_recovery: bool = True
    min_cycle_target_profit_unit: float = 0.0
    enforce_pure_surplus_vault_split: bool = True
    p1_to_vault_fraction: float = 0.50
    p1_to_p2_fraction: float = 0.25
    principal_shield_enabled: bool = True
    principal_shield_trigger_mult: float = 2.0
    principal_shield_tiers_enabled: bool = True
    rolling_24h_profit_retention_enabled: bool = True
    rolling_24h_retain_fraction: float = 0.75
    rolling_24h_window_sec: float = 86400.0
    rolling_24h_promote_expired_to_permanent: bool = True
    rolling_24h_drawdown_brake_enabled: bool = True
    drawdown_throttle_pct: float = 0.03
    prioritize_m16_enabled: bool = True
    m_target_default: int = 16
    m_extend_to_17_18_enabled: bool = True
    m_extend_buffer_steps: int = 2
    max_daily_loss: float = -8500.0
    require_positive_session_pnl_for_skim: bool = True
    p2_promoted: bool = False
    decouple_legacy_overload_gate: bool = True
    cartridge_profile: str = "full_80k_baseline"
    cartridge_budget_kes: float = 0.0

    # Triangle ACD Causal Climb Regime Controller & 72h Shadow Logger
    triangle_acd_enabled: bool = True
    triangle_acd_shadow_mode: bool = True
    x12_eff_t: int = 3
    x12_m: int = 7
    x12_scale_mode: str = "capped_15x"
    x12_cartridge_kes: float = 14466.0
    xp_thresh: float = 0.75
    descent_policy: str = "let_finish"
    xp_early_exit: bool = False
    triangle_acd_shadow_log_path: str = "logs/triangle_acd_shadow.jsonl"
    triangle_acd_shadow_window_hours: float = 72.0
    ma20_sieve_enabled: bool = True
    ma20_dip_threshold: float = 2.0
    ma20_lookback_rounds: int = 5
    dyadic_active_tiers: Tuple[str, ...] = ("LOW_2_16", "MID_32_128")
    cube_distortion_max: float = 2.5
    dynamic_m_enabled: bool = False
    dynamic_m_min: int = 7
    dynamic_m_max: int = 10
    require_fdr_edge_gate: bool = False
    max_24h_dd_cap_kes: float = 8192.0
    adaptive_cycle_risk_kes: float = 5100.0

    # Dual-Panel P1 Promoted + P2 Sniper & Dynamic Target Locker
    dual_panel_sniper_enabled: bool = True
    p2_sniper_shadow_mode: bool = True
    p1_allocation_pct: float = 0.80
    p2_allocation_pct: float = 0.20
    p1_m_base: int = 9
    p1_base_t: int = 6
    p1_t_cap: int = 5
    p1_target_mult: float = 1.95
    p1_vault_share: float = 0.50
    p1_vault_equity_weight: float = 0.75
    p1_post_stop_cooldown: int = 10
    p2_sniper_m_low_up: int = 5
    p2_sniper_m_low_dn: int = 5
    p2_sniper_t_cap_up: int = 1
    p2_sniper_t_cap_dn: int = 2
    p2_compound_depth_target: int = 5
    p2_reload_profit_share: float = 0.75
    p2_vault_lock_share: float = 0.25
    p2_min_idle_rounds_between_shots: int = 0
    p2_sniper_allowed_signals: Tuple[str, ...] = ("ma_cross_macd_up", "ma_cross_macd_dn")
    dynamic_target_enabled: bool = True
    candidate_targets: Tuple[float, ...] = (1.5, 1.75, 2.0, 2.25, 2.5, 3.0)
    lock_after_compound_step: int = 5
    lock_profit_floor_pct: float = 0.50
    max_24h_drawdown_pct: float = 0.25

    def __post_init__(self) -> None:
        if self.tail_renewal_priors is None:
            self.tail_renewal_priors = {
                10.0: round(10.0 / (1.0 - DEFAULT_INVARIANTS.house_edge), 2),
                20.0: round(20.0 / (1.0 - DEFAULT_INVARIANTS.house_edge), 2),
                50.0: round(50.0 / (1.0 - DEFAULT_INVARIANTS.house_edge), 2),
            }


# =============================================================================
# Unified Hierarchical Config Manager & Legacy YAML Conflict Resolver
# =============================================================================
class CockpitConfigManager:
    """
    Single authoritative source of configuration for chartpro995.py, AGMEngine,
    SignalHitTimingCalibrator, FeedReliabilityEngine, and BackboneGuardian.

    - Caches `config_enhanced.yaml` / `config.yaml` (or `AVIATOR_CONFIG_PATH`) by
      file mtime (zero hot-path I/O).
    - Audits & resolves conflicts where legacy YAML settings violate immutable invariants
      or clash internally with dampen-only locks, Pareto renewal priors, CRA depth limits,
      auto-scale unit ceilings, or dynamic Guardian / Wave / Kill-Switch state.
    - Adapts dynamic parameters smoothly with EMA damping, rate limits, and
      BackboneGuardian posture alignment.
    """

    def __init__(
        self,
        yaml_paths: Sequence[str] = ("config_enhanced.yaml", "config.yaml"),
        invariants: ImmutableInvariants = DEFAULT_INVARIANTS,
    ):
        self.invariants = invariants
        env_path = os.environ.get("AVIATOR_CONFIG_PATH", "").strip()
        if env_path and env_path not in yaml_paths and tuple(yaml_paths) == ("config_enhanced.yaml", "config.yaml"):
            self.yaml_paths = (env_path,) + tuple(yaml_paths)
        else:
            self.yaml_paths = tuple(yaml_paths)
        self._lock = threading.RLock()

        self.anchored = AnchoredReferenceBands()
        self.wave_tracker = WaveSessionTracker(invariants=invariants)
        self.live = LiveDynamicConfig()

        self._raw_yaml: Dict[str, Any] = {}
        self._loaded_path: Optional[str] = None
        self._loaded_mtime: float = -1.0
        self._conflict_log: List[Dict[str, Any]] = []
        self._guardian_posture: str = "NORMAL"
        self._guardian_cap_mult: float = 1.0
        self._shtc_active: bool = False
        self._last_adapt_round: int = 0

        self.reload_if_changed(force=True)

    def _find_yaml_path(self) -> Optional[str]:
        for p in self.yaml_paths:
            if p and os.path.isfile(p):
                return p
        return None

    def reload_if_changed(self, force: bool = False) -> bool:
        with self._lock:
            path = self._find_yaml_path()
            if path is None:
                if force:
                    self._raw_yaml = {}
                    self._loaded_path = None
                    self._loaded_mtime = -1.0
                    self._apply_yaml_with_conflict_audit({})
                return False
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                return False
            if not force and path == self._loaded_path and abs(mtime - self._loaded_mtime) < 1e-6:
                return False
            self._raw_yaml = _load_yaml_dict(path)
            self._loaded_path = path
            self._loaded_mtime = mtime
            self._apply_yaml_with_conflict_audit(self._raw_yaml)
            return True

    def _record_conflict(self, key: str, legacy_val: Any, resolved_val: Any, reason: str) -> None:
        self._conflict_log.append({
            "key": key,
            "legacy_value": legacy_val,
            "resolved_value": resolved_val,
            "reason": reason,
        })

    def _apply_yaml_with_conflict_audit(self, cfg: Dict[str, Any]) -> None:
        self._conflict_log = []
        inv = self.invariants
        bot = cfg.get("bot") if isinstance(cfg.get("bot"), dict) else {}
        strat = cfg.get("strategy") if isinstance(cfg.get("strategy"), dict) else {}
        intel = cfg.get("intelligence") if isinstance(cfg.get("intelligence"), dict) else {}
        prec = intel.get("precision") if isinstance(intel.get("precision"), dict) else {}
        tail_ren = intel.get("tail_renewal") if isinstance(intel.get("tail_renewal"), dict) else {}
        pol = cfg.get("t_regime_policy") if isinstance(cfg.get("t_regime_policy"), dict) else {}
        ctrl = cfg.get("control") if isinstance(cfg.get("control"), dict) else {}
        conf_cfg = cfg.get("confidence") if isinstance(cfg.get("confidence"), dict) else {}
        chaos_cfg = cfg.get("chaos") if isinstance(cfg.get("chaos"), dict) else {}
        prec_intel = cfg.get("precision_intelligence") if isinstance(cfg.get("precision_intelligence"), dict) else {}
        kelly_cfg = cfg.get("kelly") if isinstance(cfg.get("kelly"), dict) else {}
        cra_cfg = cfg.get("capital_risk_authority") if isinstance(cfg.get("capital_risk_authority"), dict) else {}
        gov_cfg = cfg.get("governor") if isinstance(cfg.get("governor"), dict) else {}

        # 1. Immutable safety checks against legacy YAML overrides
        if "house_edge" in strat or "house_edge" in intel:
            raw_he = strat.get("house_edge", intel.get("house_edge"))
            if raw_he is not None and abs(float(raw_he) - inv.house_edge) > 1e-4:
                self._record_conflict("house_edge", raw_he, inv.house_edge, "Immutable Tier-1 Provably Fair house_edge")

        if "shtc_weight" in intel or "force_shtc_active" in intel:
            raw_sw = intel.get("force_shtc_active", intel.get("shtc_weight"))
            if raw_sw:
                self._record_conflict("intelligence.force_shtc_active", raw_sw, "KILL_SWITCH_GATED", "CausalSignalCalibrator requires OOS BH-FDR q<0.05 & EV>0")

        if "gap_threshold_seconds" in gov_cfg:
            raw_gap = float(gov_cfg.get("gap_threshold_seconds") or inv.gap_censor_sec)
            if abs(raw_gap - inv.gap_censor_sec) > 60.0 or raw_gap < 30.0:
                self._record_conflict(
                    "governor.gap_threshold_seconds",
                    raw_gap,
                    inv.gap_censor_sec,
                    "Gap censoring anchored to Tier-1 invariant gap_censor_sec=180s",
                )

        # 2. Bot & capital scaling parameters
        self.live.min_stake = max(1.0, float(bot.get("min_stake", 1.0) or 1.0))
        self.live.start_bet_amount = max(self.live.min_stake, float(bot.get("start_bet_amount", 1.0) or 1.0))
        self.live.integer_stakes_only = bool(bot.get("integer_stakes_only", True))
        self.live.bare_min_balance = max(20.0, float(bot.get("bare_min_balance", 100.0) or 100.0))
        self.live.base_capital_unit = max(16.0, float(bot.get("base_capital_unit", 64.0) or 64.0))
        self.live.sec_reserve_rounds = max(1, int(bot.get("sec_reserve_rounds", 10) or 10))
        self.live.sec_reserve_unit = max(1.0, float(bot.get("sec_reserve_unit", 10.0) or 10.0))
        self.live.max_start_stake = max(self.live.min_stake, float(bot.get("max_start_stake", 12.0) or 12.0))
        self.live.max_bet_amount = max(100.0, float(bot.get("max_bet_amount", 12276.0) or 12276.0))
        self.live.dry_run_balance = max(1.0, float(bot.get("dry_run_balance", 10000.0) or 10000.0))
        self.live.auto_scale_stake = bool(bot.get("auto_scale_stake", True))
        self.live.auto_scale_reference = max(0.0, float(bot.get("auto_scale_reference", 1682.0) or 1682.0))
        self.live.auto_scale_max_units = max(1, int(bot.get("auto_scale_max_units", 20) or 20))
        self.live.auto_scale_max_start = max(0.0, float(bot.get("auto_scale_max_start", 0.0) or 0.0))
        self.live.stake_scaling_enabled = bool(bot.get("stake_scaling_enabled", True))
        self.live.max_scaled_stake = max(self.live.min_stake, float(bot.get("max_scaled_stake", self.live.max_start_stake) or self.live.max_start_stake))

        if (
            self.live.auto_scale_stake
            and self.live.auto_scale_max_units > int(round(self.live.max_start_stake / max(1.0, self.live.start_bet_amount)))
            and self.live.auto_scale_max_start <= 0.0
        ):
            self._record_conflict(
                "bot.max_start_stake_vs_auto_scale_max_units",
                f"max_start_stake={self.live.max_start_stake}, auto_scale_max_units={self.live.auto_scale_max_units}",
                f"auto_scale hierarchy caps N<={self.live.auto_scale_max_units} (solvency-gated)",
                "bot.auto_scale_max_units=20 exceeds static max_start_stake=12; hierarchy scaling governs unit when auto_scale_stake=true",
            )

        # 3. Strategy bounds, T/M parity & legacy conflict clamping
        raw_min_t = int(strat.get("min_T", 2) or 2)
        if raw_min_t < inv.abs_min_T:
            self._record_conflict("strategy.min_T", raw_min_t, inv.abs_min_T, "Below immutable abs_min_T floor")
        self.live.dynamic_T_min = max(inv.abs_min_T, min(inv.abs_max_T, raw_min_t))

        raw_max_t = int(strat.get("max_T", 7) or 7)
        if raw_max_t > inv.abs_max_T:
            self._record_conflict("strategy.max_T", raw_max_t, inv.abs_max_T, "Exceeds immutable abs_max_T ceiling")
        self.live.dynamic_T_max = max(self.live.dynamic_T_min, min(inv.abs_max_T, raw_max_t))

        self.live.base_T = max(self.live.dynamic_T_min, min(self.live.dynamic_T_max, int(strat.get("base_T", strat.get("T", 5)) or 5)))
        self.live.dynamic_T_anchor = self.live.base_T

        raw_hist_cold = int(strat.get("hist_max_cold", 15) or 15)
        self.live.dynamic_hist_max_cold = max(inv.abs_min_hist_cold, min(inv.abs_max_hist_cold, raw_hist_cold))
        self.anchored.hist_max_cold = max(self.anchored.hist_max_cold, self.live.dynamic_hist_max_cold)

        m_range = strat.get("M_range")
        if isinstance(m_range, (list, tuple)) and len(m_range) >= 2:
            self.live.M_range_min = max(inv.abs_min_M, int(m_range[0]))
            self.live.M_range_max = min(inv.abs_max_M, max(self.live.M_range_min, int(m_range[1])))
        else:
            self.live.M_range_min, self.live.M_range_max = 6, 12

        # Resolve strategy.M vs strategy.base_M vs M_cover_rule = max(6, hist_max_cold - T + 1)
        expected_base_m = max(6, self.live.dynamic_hist_max_cold - self.live.base_T + 1)
        raw_m = strat.get("M")
        raw_base_m = strat.get("base_M")
        if raw_m is not None and raw_base_m is not None and int(raw_m) != int(raw_base_m):
            self._record_conflict(
                "strategy.M_vs_base_M",
                f"M={raw_m}, base_M={raw_base_m}",
                expected_base_m,
                f"M_cover_rule=max(6, {self.live.dynamic_hist_max_cold}-{self.live.base_T}+1) gives {expected_base_m}; synced base_M={expected_base_m}",
            )
        chosen_base_m = int(raw_base_m if raw_base_m is not None else (raw_m if raw_m is not None else expected_base_m))
        if abs(chosen_base_m - expected_base_m) > 0 and "M_cover_rule" in strat:
            chosen_base_m = expected_base_m
        self.live.base_M = max(inv.abs_min_M, min(inv.abs_max_M, chosen_base_m))

        self.live.nro_dynamic_t_m = bool(strat.get("nro_dynamic_t_m", True))
        self.live.profit_target = float(strat.get("profit_target", 50.0) or 50.0)
        self.live.stop_loss = float(strat.get("stop_loss", -100.0) or -100.0)
        raw_mdl = bot.get("max_daily_loss", strat.get("stop_loss", self.live.stop_loss))
        self.live.max_daily_loss = -abs(float(raw_mdl if raw_mdl is not None else self.live.stop_loss))
        self.live.decouple_legacy_overload_gate = bool(strat.get("decouple_legacy_overload_gate", True))
        if cfg and abs(self.live.stop_loss) > self.live.dry_run_balance and self.live.dry_run_balance >= 500.0:
            self._record_conflict(
                "strategy.stop_loss_vs_dry_run_balance",
                f"stop_loss={self.live.stop_loss}, dry_run_balance={self.live.dry_run_balance}",
                "capital_hierarchy_and_CRA_drawdown_gating",
                "Session stop_loss magnitude exceeds dry_run_balance; CRA drawdown & full-M allocation guard solvency",
            )

        self.live.t_low_cover_kappa = max(1.0, float(strat.get("t_low_cover_kappa", 1.0) or 1.0))
        self.live.t_low_max_unit = max(1.0, float(strat.get("t_low_max_unit", 2.0) or 2.0))
        self.live.regime_smoothing_alpha = max(0.05, min(0.50, float(strat.get("regime_smoothing_alpha", 0.20) or 0.20)))

        raw_ol = strat.get("overload_entry_threshold")
        if raw_ol is not None:
            ol_f = float(raw_ol)
            if ol_f < 0.60 or ol_f > 0.92:
                clamped_ol = max(0.60, min(0.92, ol_f))
                self._record_conflict("strategy.overload_entry_threshold", ol_f, clamped_ol, "Legacy overload outside [0.60, 0.92] blocks valid entries")
                self.live.overload_entry_threshold = clamped_ol
            else:
                self.live.overload_entry_threshold = ol_f
        else:
            self.live.overload_entry_threshold = 0.85

        raw_cd = strat.get("max_cooldown_rounds")
        if raw_cd is not None:
            cd_i = int(raw_cd)
            if cd_i > 16 or cd_i < 3:
                clamped_cd = max(3, min(16, cd_i))
                self._record_conflict("strategy.max_cooldown_rounds", cd_i, clamped_cd, "Legacy cooldown >16 blocks frequency; bounded to [3, 16]")
                self.live.max_cooldown_rounds = clamped_cd
            else:
                self.live.max_cooldown_rounds = cd_i
        else:
            self.live.max_cooldown_rounds = 12

        # 4. Dampen-only contract (confidence, chaos, precision_intelligence, intelligence.precision)
        c_up = bool(conf_cfg.get("allow_upsize", False))
        ch_up = bool(chaos_cfg.get("allow_upsize", False))
        p_up = bool(prec_intel.get("allow_upsize", False))
        allow_up = c_up and ch_up and p_up
        self.live.allow_upsize = allow_up
        self.live.clamp_mid_ladder_to_pure_double = bool(prec_intel.get("clamp_mid_ladder_to_pure_double", True))
        self.live.min_stake_multiplier = max(0.50, min(1.0, float(prec_intel.get("min_multiplier", conf_cfg.get("min_multiplier", 0.70)) or 0.70)))
        raw_max_mult = float(prec_intel.get("max_multiplier", conf_cfg.get("max_multiplier", 1.0)) or 1.0)
        self.live.max_stake_multiplier = 1.0 if not allow_up else max(1.0, raw_max_mult)

        if not allow_up:
            raw_sm_max = prec.get("size_mult_max")
            raw_whale_mult = prec.get("whale_size_mult")
            if raw_sm_max is not None and float(raw_sm_max) > 1.0:
                self._record_conflict(
                    "intelligence.precision.size_mult_max",
                    float(raw_sm_max),
                    1.0,
                    "allow_upsize=false (dampen-only lock) forbids stake scaling > 1.0x",
                )
            if raw_whale_mult is not None and float(raw_whale_mult) > 1.0:
                self._record_conflict(
                    "intelligence.precision.whale_size_mult",
                    float(raw_whale_mult),
                    1.0,
                    "allow_upsize=false (dampen-only lock) forbids whale upsize > 1.0x",
                )

        # 5. Kelly & Precision config
        self.live.baseline_hit_prob = max(0.40, min(0.55, float(kelly_cfg.get("baseline_hit_prob", 0.485) or 0.485)))
        self.live.ladder_coverage = max(0.75, min(0.99, float(kelly_cfg.get("ladder_coverage", 0.92) or 0.92)))
        self.live.entry_defensive_floor = max(0.40, min(1.0, float(kelly_cfg.get("entry_defensive_floor", 0.70) or 0.70)))

        self.live.t2_unit_floor = max(self.live.min_stake, float(prec.get("t2_unit_floor", 5.0) or 5.0))
        self.live.t2_cover_kappa = max(1.0, float(prec.get("t2_cover_kappa", 1.05) or 1.05))
        self.live.t2_max_balance_frac = max(0.50, min(0.95, float(prec.get("t2_max_balance_frac", 0.85) or 0.85)))
        self.live.overload_soft_near_t = bool(prec.get("overload_soft_near_t", True))
        self.live.overload_soft_streak_margin = max(1, min(4, int(prec.get("overload_soft_streak_margin", 2) or 2)))
        self.live.overload_soft_size_mult = max(0.80, min(0.98, float(prec.get("overload_soft_size_mult", 0.90) or 0.90)))
        self.live.se_soft_size_mult = max(0.80, min(0.98, float(prec.get("se_soft_size_mult", 0.90) or 0.90)))
        self.live.post_deep_cold_depth = max(3, min(12, int(prec.get("post_deep_cold_depth", 5) or 5)))
        self.live.post_deep_t_min = max(inv.abs_min_T, min(inv.abs_max_T, int(prec.get("post_deep_t_min", 4) or 4)))
        self.live.post_deep_t_floor_rounds = max(1, min(30, int(prec.get("post_deep_t_floor_rounds", 8) or 8)))

        # 6. Control / Panel-2 bounds
        self.live.sec_target_min = max(1.2, float(ctrl.get("sec_target_min", 1.5) or 1.5))
        self.live.sec_target_max = max(self.live.sec_target_min, float(ctrl.get("sec_target_max", 3.0) or 3.0))
        self.live.secondary_target_ceiling = min(self.live.secondary_target_ceiling, self.live.sec_target_max)
        self.live.sec_loss_cooldown_rounds = max(1, int(ctrl.get("sec_loss_cooldown_rounds", 5) or 5))
        self.live.sec_max_cold_in_window = max(1, int(ctrl.get("sec_max_cold_in_window", 2) or 2))
        self.live.sec_cold_window = max(2, int(ctrl.get("sec_cold_window", 5) or 5))

        # 7. Capital Risk Authority (CRA) & Full-Cover Consistency Audit
        if cra_cfg:
            self.live.cra_enabled = bool(cra_cfg.get("enabled", True))
            self.live.cra_abort_active_on_high = bool(cra_cfg.get("abort_active_on_high", False))
            self.live.cra_max_sequence_depth = max(inv.abs_min_M, min(inv.abs_max_M, int(cra_cfg.get("max_sequence_depth", 12) or 12)))
            self.live.cra_budget_normal = float(cra_cfg.get("budget_normal", 1.0) or 1.0)
            self.live.cra_budget_watch = float(cra_cfg.get("budget_watch", 0.75) or 0.75)
            self.live.cra_budget_elevated = float(cra_cfg.get("budget_elevated", 0.50) or 0.50)
            self.live.cra_budget_high = float(cra_cfg.get("budget_high", 0.25) or 0.25)
            self.live.cra_budget_extreme = float(cra_cfg.get("budget_extreme", 0.0) or 0.0)
            self.live.cra_elevated_drawdown = float(cra_cfg.get("elevated_drawdown", 0.28) or 0.28)
            self.live.cra_high_drawdown = float(cra_cfg.get("high_drawdown", 0.35) or 0.35)
            self.live.cra_freeze_drawdown = float(cra_cfg.get("freeze_drawdown", 0.45) or 0.45)

        # 8. Tail-Renewal Non-Stationary Prior Audit (Pareto 1/(1-house_edge) anchor)
        raw_priors = tail_ren.get("prior_mu") if isinstance(tail_ren.get("prior_mu"), dict) else {}
        resolved_priors: Dict[float, float] = {}
        for t_ref in (10.0, 20.0, 50.0):
            pareto_mu = round(t_ref / (1.0 - inv.house_edge), 2)
            yaml_mu = _lookup_numeric_key(raw_priors, t_ref)
            if yaml_mu is not None:
                ym = float(yaml_mu)
                rel_err = abs(ym - pareto_mu) / max(1.0, pareto_mu)
                if rel_err > 0.25:
                    self._record_conflict(
                        f"intelligence.tail_renewal.prior_mu.{t_ref:g}",
                        ym,
                        pareto_mu,
                        f"Inflated legacy prior {ym:.1f} deviates {rel_err*100:.0f}% from Provably Fair Pareto E[gap]={pareto_mu:.2f}",
                    )
                    resolved_priors[t_ref] = pareto_mu
                else:
                    resolved_priors[t_ref] = ym
            else:
                resolved_priors[t_ref] = pareto_mu
        self.live.tail_renewal_priors = resolved_priors

        # 9. Regime policy + Full-Cover vs max_sequence_depth check
        if pol:
            self.live.t_regime_policy_enabled = bool(pol.get("enabled", True))
            self.live.t_regime_low_T_floor = max(self.live.dynamic_T_min, int(pol.get("low_T_floor", self.live.dynamic_T_min) or self.live.dynamic_T_min))
            self.live.t_regime_hot_floor = max(self.live.dynamic_T_min, int(pol.get("hot_floor", self.live.dynamic_T_min) or self.live.dynamic_T_min))
            self.live.t_regime_normal_floor = max(self.live.t_regime_low_T_floor, int(pol.get("normal_floor", 4) or 4))
            self.live.t_regime_max_step_down = max(1, min(3, int(pol.get("max_step_down", 2) or 2)))
            self.live.t_regime_prefer_t4_before_t2 = bool(pol.get("prefer_t4_before_t2", True))
            self.live.t_regime_require_full_cover = bool(pol.get("require_full_cover", True))
            for attr, k in (
                ("t_regime_safe_actions", "safe_actions"),
                ("t_regime_unsafe_actions", "unsafe_actions"),
                ("t_regime_safe_quadrants", "safe_quadrant_substrings"),
                ("t_regime_unsafe_quadrants", "unsafe_quadrant_substrings"),
            ):
                if isinstance(pol.get(k), (list, tuple)):
                    setattr(self.live, attr, tuple(str(x) for x in pol[k]))

        full_cover_at_min_t = self.live.dynamic_hist_max_cold - self.live.dynamic_T_min + 1
        max_depth_cap = min(self.live.M_range_max, self.live.cra_max_sequence_depth) if self.live.cra_enabled else self.live.M_range_max
        if self.live.t_regime_require_full_cover and full_cover_at_min_t > max_depth_cap:
            cover_safe_t = max(self.live.dynamic_T_min, self.live.dynamic_hist_max_cold - max_depth_cap + 1)
            self._record_conflict(
                "capital_risk_authority.max_sequence_depth_vs_min_T_cover",
                f"min_T={self.live.dynamic_T_min} requires M={full_cover_at_min_t} > max_sequence_depth={max_depth_cap}",
                f"T>={cover_safe_t} fits M<={max_depth_cap} (prefer_t4_before_t2 enforced)",
                f"Cold-15 cover at T={self.live.dynamic_T_min} needs M={full_cover_at_min_t}, exceeding CRA max_sequence_depth={max_depth_cap}; T={cover_safe_t} fits exactly at M={self.live.dynamic_hist_max_cold - cover_safe_t + 1}",
            )

        self.live.dynamic_M_cover = max(
            inv.abs_min_M,
            min(max_depth_cap if self.live.cra_enabled else inv.abs_max_M, expected_base_m),
        )

        # 10. Capital Protection, Anti-Self-Inflicted-Loss & Adaptive M=16/17/18 Overrides
        cap_prot = cfg.get("capital_protection") if isinstance(cfg.get("capital_protection"), dict) else {}
        raw_disable_rescaling = cap_prot.get("disable_profit_stake_rescaling", bot.get("disable_profit_stake_rescaling", True))
        self.live.disable_profit_stake_rescaling = bool(raw_disable_rescaling)
        if self.live.disable_profit_stake_rescaling and (bool(bot.get("stake_scaling_enabled", False)) or bool(bot.get("auto_scale_stake", False))):
            self._record_conflict(
                "capital_protection.disable_profit_stake_rescaling",
                f"bot.stake_scaling_enabled={bot.get('stake_scaling_enabled')}, auto_scale_stake={bot.get('auto_scale_stake')}",
                "profit_stake_rescaling_DISABLED",
                "disable_profit_stake_rescaling=true locks base stake against profit-milestone tripling/re-basing so realized gains are not re-exposed",
            )

        self.live.require_net_positive_step_recovery = bool(cap_prot.get("require_net_positive_step_recovery", True))
        self.live.min_cycle_target_profit_unit = max(0.0, float(cap_prot.get("min_cycle_target_profit_unit", 0.0) or 0.0))
        self.live.enforce_pure_surplus_vault_split = bool(cap_prot.get("enforce_pure_surplus_vault_split", True))
        self.live.require_positive_session_pnl_for_skim = bool(cap_prot.get("require_positive_session_pnl_for_skim", True))
        self.live.p2_promoted = bool(cap_prot.get("p2_promoted", False))
        self.live.cartridge_profile = str(cap_prot.get("cartridge_profile", "full_80k_baseline") or "full_80k_baseline")
        self.live.cartridge_budget_kes = max(0.0, float(cap_prot.get("cartridge_budget_kes", 0.0) or 0.0))
        self.live.p1_to_vault_fraction = max(0.0, min(1.0, float(ctrl.get("p1_to_vault_fraction", 0.50) or 0.50)))
        raw_p1_p2 = max(0.0, min(1.0, float(ctrl.get("p1_to_p2_fraction", 0.0) or 0.0)))
        self.live.p1_to_p2_fraction = raw_p1_p2 if self.live.p2_promoted else 0.0

        if self.live.require_net_positive_step_recovery:
            soft_mult = float(chaos_cfg.get("soft_double_multiplier", 1.0) or 1.0)
            damp_min = float(chaos_cfg.get("dampen_extreme_mult", 1.0) or 1.0)
            if soft_mult < 1.0 or damp_min < 1.0:
                self._record_conflict(
                    "chaos.dampen_vs_require_net_positive_step_recovery",
                    f"soft_double_multiplier={soft_mult}, dampen_extreme_mult={damp_min}",
                    "floor >= ceil((cum_seq_spent + min_profit) / (target_mult - 1))",
                    "Chaos dampening below 1.0x caused winning steps to close at net cycle loss; recovery floor strictly dominates dampeners when funded",
                )

        self.live.principal_shield_enabled = bool(cap_prot.get("principal_shield_enabled", True))
        self.live.principal_shield_trigger_mult = max(1.1, float(cap_prot.get("principal_shield_trigger_mult", 2.0) or 2.0))
        self.live.principal_shield_tiers_enabled = bool(cap_prot.get("principal_shield_tiers_enabled", True))
        self.live.rolling_24h_profit_retention_enabled = bool(cap_prot.get("rolling_24h_profit_retention_enabled", True))
        self.live.rolling_24h_retain_fraction = max(0.0, min(0.95, float(cap_prot.get("rolling_24h_retain_fraction", 0.75) or 0.75)))
        self.live.rolling_24h_window_sec = max(3600.0, float(cap_prot.get("rolling_24h_window_sec", 86400.0) or 86400.0))
        self.live.rolling_24h_promote_expired_to_permanent = bool(cap_prot.get("rolling_24h_promote_expired_to_permanent", True))
        self.live.rolling_24h_drawdown_brake_enabled = bool(cap_prot.get("rolling_24h_drawdown_brake_enabled", True))
        self.live.drawdown_throttle_pct = max(0.005, min(0.50, float(cap_prot.get("drawdown_throttle_pct", 0.03) or 0.03)))

        self.live.prioritize_m16_enabled = bool(cap_prot.get("prioritize_m16_enabled", True))
        self.live.m_target_default = max(inv.abs_min_M, min(inv.abs_max_M, int(cap_prot.get("m_target_default", 16) or 16)))
        self.live.m_extend_to_17_18_enabled = bool(cap_prot.get("m_extend_to_17_18_enabled", True))
        self.live.m_extend_buffer_steps = max(1, min(4, int(cap_prot.get("m_extend_buffer_steps", 2) or 2)))

        if self.live.prioritize_m16_enabled and self.live.cra_max_sequence_depth < self.live.m_target_default:
            self._record_conflict(
                "capital_risk_authority.max_sequence_depth_vs_prioritize_m16",
                f"cra.max_sequence_depth={self.live.cra_max_sequence_depth}, M_range_max={self.live.M_range_max}",
                f"capital-gated M={self.live.m_target_default} (extendable to 17/18 with +2 buffer)",
                "Legacy M=12 cap caused round-17 ceiling break at T=4; adaptive solvency governor unlocks M=16 (and 17/18 when capital + cushion fund +2 buffer)",
            )

        step16_min_stake = float(2 ** (self.live.m_target_default - 1)) * max(1.0, self.live.min_stake)
        if self.live.prioritize_m16_enabled and self.live.max_bet_amount < step16_min_stake:
            self._record_conflict(
                "bot.max_bet_amount_vs_m16_step16",
                f"bot.max_bet_amount={self.live.max_bet_amount:.2f}",
                f"step-{self.live.m_target_default} requires >= {step16_min_stake:.0f} KES at 1u",
                "Legacy bot.max_bet_amount=12276 truncates steps 15..16 (16384..32768 KES at 1 KES unit) if external placer enforces max_bet_amount; raise ceiling or limit depth to max funded/permitted stake",
            )

        # 11. Triangle ACD Causal Climb Regime Controller & 72h Shadow Logger
        tri_acd = cfg.get("triangle_acd") if isinstance(cfg.get("triangle_acd"), dict) else {}
        self.live.triangle_acd_enabled = bool(tri_acd.get("enabled", True))
        self.live.triangle_acd_shadow_mode = bool(tri_acd.get("shadow_mode", True))
        raw_x12_t = tri_acd.get("x12_eff_t")
        self.live.x12_eff_t = max(2, min(7, int(3 if raw_x12_t is None else raw_x12_t)))
        raw_x12_m = tri_acd.get("x12_m")
        self.live.x12_m = max(4, min(12, int(7 if raw_x12_m is None else raw_x12_m)))
        raw_sm = str(tri_acd.get("x12_scale_mode", "capped_15x") or "capped_15x").strip().lower()
        self.live.x12_scale_mode = (
            raw_sm
            if raw_sm in ("capped_3x", "capped_15x", "capped_20x", "cartridge_max", "headroom_adaptive")
            else "capped_15x"
        )
        raw_x12_cart = tri_acd.get("x12_cartridge_kes")
        self.live.x12_cartridge_kes = max(0.0, float(14466.0 if raw_x12_cart is None else raw_x12_cart))
        raw_xp_thr = tri_acd.get("xp_thresh")
        self.live.xp_thresh = max(0.50, min(0.99, float(0.75 if raw_xp_thr is None else raw_xp_thr)))
        raw_dp = str(tri_acd.get("descent_policy", "let_finish") or "let_finish").strip().lower()
        self.live.descent_policy = raw_dp if raw_dp in ("let_finish", "exit_on_descent") else "let_finish"
        self.live.xp_early_exit = bool(tri_acd.get("xp_early_exit", False))
        self.live.triangle_acd_shadow_log_path = str(
            tri_acd.get("shadow_log_path", "logs/triangle_acd_shadow.jsonl") or "logs/triangle_acd_shadow.jsonl"
        )
        raw_win_h = tri_acd.get("shadow_window_hours")
        self.live.triangle_acd_shadow_window_hours = max(
            1.0, float(72.0 if raw_win_h is None else raw_win_h)
        )
        self.live.ma20_sieve_enabled = bool(tri_acd.get("ma20_sieve_enabled", True))
        raw_dip_thr = tri_acd.get("ma20_dip_threshold")
        self.live.ma20_dip_threshold = max(1.2, min(5.0, float(2.0 if raw_dip_thr is None else raw_dip_thr)))
        raw_look = tri_acd.get("ma20_lookback_rounds")
        self.live.ma20_lookback_rounds = max(1, min(20, int(5 if raw_look is None else raw_look)))
        raw_tiers = tri_acd.get("dyadic_active_tiers")
        if isinstance(raw_tiers, (list, tuple)):
            parsed_tiers = tuple(
                str(t).strip().upper()
                for t in raw_tiers
                if str(t).strip().upper() in ("LOW_2_16", "MID_32_128", "HIGH_256_1024")
            )
            self.live.dyadic_active_tiers = parsed_tiers or ("LOW_2_16", "MID_32_128")
        else:
            self.live.dyadic_active_tiers = ("LOW_2_16", "MID_32_128")
        raw_cube = tri_acd.get("cube_distortion_max")
        self.live.cube_distortion_max = max(0.5, float(2.5 if raw_cube is None else raw_cube))
        self.live.dynamic_m_enabled = bool(tri_acd.get("dynamic_m_enabled", False))
        raw_dmin = tri_acd.get("dynamic_m_min")
        raw_dmax = tri_acd.get("dynamic_m_max")
        self.live.dynamic_m_min = max(5, min(11, int(7 if raw_dmin is None else raw_dmin)))
        self.live.dynamic_m_max = max(self.live.dynamic_m_min, min(12, int(10 if raw_dmax is None else raw_dmax)))
        self.live.require_fdr_edge_gate = bool(tri_acd.get("require_fdr_edge_gate", False))
        raw_ddcap = tri_acd.get("max_24h_dd_cap_kes")
        self.live.max_24h_dd_cap_kes = max(500.0, float(8192.0 if raw_ddcap is None else raw_ddcap))
        raw_acr = tri_acd.get("adaptive_cycle_risk_kes")
        self.live.adaptive_cycle_risk_kes = max(500.0, float(5100.0 if raw_acr is None else raw_acr))

        # 12. Dual-Panel P2 Sniper & Dynamic Target Locker
        dps = cfg.get("dual_panel_sniper") if isinstance(cfg.get("dual_panel_sniper"), dict) else {}
        dps_bank = dps.get("bankroll") if isinstance(dps.get("bankroll"), dict) else {}
        dps_p2 = dps.get("p2_sniper") if isinstance(dps.get("p2_sniper"), dict) else {}
        dps_tl = dps.get("dynamic_target_locker") if isinstance(dps.get("dynamic_target_locker"), dict) else {}
        dps_rk = dps.get("risk_24h") if isinstance(dps.get("risk_24h"), dict) else {}
        self.live.dual_panel_sniper_enabled = bool(dps.get("enabled", True))
        self.live.p2_sniper_shadow_mode = bool(dps_p2.get("p2_shadow_mode", True))
        self.live.p1_allocation_pct = max(0.0, min(1.0, float(dps_bank.get("p1_allocation_pct", 0.80) or 0.80)))
        self.live.p2_allocation_pct = max(0.0, min(1.0 - self.live.p1_allocation_pct, float(dps_bank.get("p2_allocation_pct", 0.20) or 0.20)))
        self.live.p1_m_base = max(4, min(18, int(dps_bank.get("m_base", 9) if dps_bank.get("m_base") is not None else 9)))
        self.live.p1_base_t = max(1, min(12, int(dps_bank.get("p1_base_t", 6) if dps_bank.get("p1_base_t") is not None else 6)))
        self.live.p1_t_cap = max(1, min(self.live.p1_m_base, int(dps_bank.get("p1_t_cap", 5) if dps_bank.get("p1_t_cap") is not None else 5)))
        raw_p1_tgt = dps_bank.get("p1_target_mult", 1.95)
        self.live.p1_target_mult = max(1.10, min(5.0, float(1.95 if raw_p1_tgt is None else raw_p1_tgt)))
        raw_p1_vs = dps_bank.get("p1_vault_share", 0.50)
        self.live.p1_vault_share = max(0.0, min(1.0, float(0.50 if raw_p1_vs is None else raw_p1_vs)))
        raw_p1_vw = dps_bank.get("p1_vault_equity_weight", 0.75)
        self.live.p1_vault_equity_weight = max(0.0, min(1.0, float(0.75 if raw_p1_vw is None else raw_p1_vw)))
        raw_p1_cd = dps_bank.get("p1_post_stop_cooldown", 10)
        self.live.p1_post_stop_cooldown = max(0, min(120, int(10 if raw_p1_cd is None else raw_p1_cd)))
        self.live.p2_sniper_m_low_up = max(4, min(12, int(dps_bank.get("m_low_up", 5) or 5)))
        self.live.p2_sniper_m_low_dn = max(4, min(12, int(dps_bank.get("m_low_dn", 5) or 5)))
        self.live.p2_sniper_t_cap_up = max(1, min(2, int(dps_bank.get("t_cap_up", 1) or 1)))
        self.live.p2_sniper_t_cap_dn = max(1, min(2, int(dps_bank.get("t_cap_dn", 2) or 2)))
        self.live.p2_compound_depth_target = max(1, min(10, int(dps_p2.get("p2_compound_depth_target", 5) or 5)))
        self.live.p2_reload_profit_share = max(0.0, min(1.0, float(dps_p2.get("p2_reload_profit_share", 0.75) or 0.75)))
        self.live.p2_vault_lock_share = max(0.0, min(1.0 - self.live.p2_reload_profit_share, float(dps_p2.get("p2_vault_lock_share", 0.25) or 0.25)))
        self.live.p2_min_idle_rounds_between_shots = max(0, int(dps_p2.get("p2_min_idle_rounds_between_shots", 0) or 0))
        raw_sigs = dps_p2.get("p2_allowed_signals")
        if isinstance(raw_sigs, (list, tuple)) and raw_sigs:
            self.live.p2_sniper_allowed_signals = tuple(str(s).strip() for s in raw_sigs)
        self.live.dynamic_target_enabled = bool(dps_tl.get("dynamic_target_enabled", True))
        raw_ct = dps_tl.get("candidate_targets")
        if isinstance(raw_ct, (list, tuple)) and raw_ct:
            self.live.candidate_targets = tuple(float(t) for t in raw_ct if float(t) > 1.05)
        self.live.lock_after_compound_step = max(1, min(10, int(dps_tl.get("lock_after_compound_step", 5) or 5)))
        self.live.lock_profit_floor_pct = max(0.0, min(1.0, float(dps_tl.get("lock_profit_floor_pct", 0.50) or 0.50)))
        self.live.max_24h_drawdown_pct = max(0.01, min(0.95, float(dps_rk.get("max_24h_drawdown_pct", 0.25) or 0.25)))

    def update_anchored_reference(
        self,
        gaps_by_target: Optional[Dict[float, Sequence[int]]] = None,
        max_cold_streak_observed: Optional[int] = None,
        archive_rounds: int = 0,
    ) -> AnchoredReferenceBands:
        """
        Update Tier-2 AnchoredReferenceBands from long-horizon history using winsorized
        estimators so transient waves do not deform structural bands.
        """
        with self._lock:
            if gaps_by_target:
                for t_val, gap_seq in gaps_by_target.items():
                    self.anchored.target_bands[float(t_val)] = compute_winsorized_gap_reference(
                        gap_seq, float(t_val), house_edge=self.invariants.house_edge
                    )
            if archive_rounds > 0:
                self.anchored.archive_rounds_seen = int(archive_rounds)
            if max_cold_streak_observed is not None:
                obs_max = int(max_cold_streak_observed)
                self.anchored.max_observed_cold_streak = max(self.anchored.max_observed_cold_streak, obs_max)
                # Conservative ratchet: never shrink below 15, only expand up to 22 with structural confirmation
                clamped_cold = max(self.invariants.abs_min_hist_cold, min(self.invariants.abs_max_hist_cold, obs_max))
                if clamped_cold > self.anchored.hist_max_cold:
                    self.anchored.hist_max_cold = clamped_cold
                    self.live.dynamic_hist_max_cold = clamped_cold
            return self.anchored

    def step_round(
        self,
        crash: float,
        round_idx: int,
        ts_epoch: Optional[float] = None,
        gap_sec: Optional[float] = None,
        guardian_status: Optional[Dict[str, Any]] = None,
        calibrator_status: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Advance WaveSessionTracker and compute bounded, EMA-smoothed dynamic config
        parameters without per-round whip-sawing.
        """
        with self._lock:
            self.reload_if_changed(force=False)
            wave = self.wave_tracker.observe(crash, round_idx, ts_epoch=ts_epoch, gap_sec=gap_sec)

            if guardian_status:
                self._guardian_posture = str(guardian_status.get("posture", "NORMAL"))
                self._guardian_cap_mult = float(guardian_status.get("cap_mult", 1.0) or 1.0)
            if calibrator_status:
                self._shtc_active = bool(calibrator_status.get("shtc_signal_active", False))

            self._adapt_dynamic_params_unlocked(wave, int(round_idx))
            return self.get_snapshot()

    def _adapt_dynamic_params_unlocked(self, wave: Dict[str, Any], round_idx: int) -> None:
        phase = str(wave.get("phase", WAVE_EQUILIBRIUM))
        conf = float(wave.get("confidence", 0.0))
        sub2_p = float(wave.get("sub2x_pressure", 0.0))
        spike_h = float(wave.get("spike_heat", 0.0))

        sec_min = max(1.2, float(self.live.sec_target_min))
        sec_max = max(sec_min, float(self.live.sec_target_max))

        # Target parameters before EMA/rate-limiting
        base_anchor = max(self.live.dynamic_T_min, min(self.live.dynamic_T_max, int(self.live.base_T or 5)))
        tgt_T_anchor = base_anchor
        tgt_ol_thr = 0.85
        tgt_se_mult = 1.00
        tgt_sec_ceil = min(3.0, sec_max)
        tgt_roll_win = 120
        tgt_cap_mult = 1.0

        if phase == WAVE_POST_OUTAGE:
            # Cold start / rewarm: smoothly shrink toward anchored equilibrium
            tgt_T_anchor = base_anchor
            tgt_ol_thr = 0.85
            tgt_se_mult = 1.00
            tgt_sec_ceil = min(2.0, sec_max)
            tgt_roll_win = 60
            tgt_cap_mult = self.live.cra_budget_watch
        elif phase == WAVE_SUB2X_GRIND:
            # Sub-2.0x grind cycle: push anchor up +1 (cautious entry), tighten SE tolerance, lower panel-2 ceiling
            tgt_T_anchor = min(self.live.dynamic_T_max, base_anchor + (1 if sub2_p >= 0.45 else 0))
            tgt_ol_thr = 0.85 - 0.12 * sub2_p * conf
            tgt_se_mult = 1.00 - 0.15 * sub2_p * conf
            tgt_sec_ceil = min(sec_max, 2.0 if sub2_p < 0.65 else sec_min)
            tgt_roll_win = 60
            tgt_cap_mult = max(self.live.cra_budget_elevated, 1.0 - 0.35 * sub2_p * conf)
        elif phase == WAVE_SPIKE_EXPANSION:
            # Spike cluster expansion: raise panel-2 up to config sec_target_max (never past sec_max!)
            tgt_T_anchor = max(self.live.dynamic_T_min, base_anchor - (1 if conf >= 0.8 and spike_h >= 0.60 else 0))
            tgt_ol_thr = 0.88
            tgt_se_mult = 1.15
            tgt_sec_ceil = sec_max
            tgt_roll_win = 80
            tgt_cap_mult = self.live.cra_budget_normal
        elif phase == WAVE_HIGH_VAR_CHOP:
            tgt_T_anchor = base_anchor
            tgt_ol_thr = 0.80
            tgt_se_mult = 0.90
            tgt_sec_ceil = min(2.0, sec_max)
            tgt_roll_win = 75
            tgt_cap_mult = self.live.cra_budget_watch

        # Coherently merge BackboneGuardian posture constraints (Guardian overrides permissive waves!)
        if self._guardian_posture == "STAND-DOWN":
            tgt_T_anchor = min(self.live.dynamic_T_max, max(tgt_T_anchor, base_anchor + 2))
            tgt_sec_ceil = sec_min
            tgt_cap_mult = self.live.cra_budget_extreme
            tgt_se_mult = min(tgt_se_mult, 0.80)
        elif self._guardian_posture == "DEFENSIVE":
            tgt_T_anchor = min(self.live.dynamic_T_max, max(tgt_T_anchor, base_anchor + 1))
            tgt_sec_ceil = min(tgt_sec_ceil, sec_min)
            tgt_cap_mult = min(tgt_cap_mult, self._guardian_cap_mult, self.live.cra_budget_elevated)
            tgt_se_mult = min(tgt_se_mult, 0.85)
        elif self._guardian_posture == "CAUTIOUS":
            tgt_sec_ceil = min(tgt_sec_ceil, min(2.0, sec_max))
            tgt_cap_mult = min(tgt_cap_mult, self._guardian_cap_mult, self.live.cra_budget_watch)

        # EMA smooth continuous bounds using strategy.regime_smoothing_alpha
        ema_a = float(self.live.regime_smoothing_alpha)
        self.live.overload_entry_threshold = round(
            max(0.60, min(0.92, (1.0 - ema_a) * self.live.overload_entry_threshold + ema_a * tgt_ol_thr)), 4
        )
        self.live.se_pause_thr_mult = round(
            max(0.80, min(1.30, (1.0 - ema_a) * self.live.se_pause_thr_mult + ema_a * tgt_se_mult)), 4
        )
        self.live.campaign_cap_mult = round(
            max(0.0, min(1.0, (1.0 - ema_a) * self.live.campaign_cap_mult + ema_a * tgt_cap_mult if tgt_cap_mult > 0 else 0.0)), 4
        )
        self.live.secondary_target_ceiling = round(max(sec_min, min(sec_max, float(tgt_sec_ceil))), 2)
        self.live.wave_rolling_window = int(round((1.0 - ema_a) * self.live.wave_rolling_window + ema_a * tgt_roll_win))

        # Rate-limit discrete anchor T changes: max +/- 1 step only every >= 6 rounds
        if round_idx - self._last_adapt_round >= 6 or self._last_adapt_round == 0:
            cur_t = self.live.dynamic_T_anchor
            if tgt_T_anchor > cur_t:
                self.live.dynamic_T_anchor = min(self.live.dynamic_T_max, cur_t + 1)
                self._last_adapt_round = round_idx
            elif tgt_T_anchor < cur_t:
                self.live.dynamic_T_anchor = max(self.live.dynamic_T_min, cur_t - 1)
                self._last_adapt_round = round_idx

        self.live.dynamic_hist_max_cold = max(
            self.invariants.abs_min_hist_cold,
            int(self.anchored.hist_max_cold),
        )
        raw_m_cover = self.live.dynamic_hist_max_cold - self.live.dynamic_T_anchor + 1
        m_hi = self.live.cra_max_sequence_depth if self.live.cra_enabled else self.invariants.abs_max_M
        self.live.dynamic_M_cover = max(
            self.invariants.abs_min_M,
            min(m_hi, raw_m_cover),
        )

    def get_t_regime_policy(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.live.t_regime_policy_enabled,
                "low_T_floor": self.live.t_regime_low_T_floor,
                "normal_floor": self.live.t_regime_normal_floor,
                "hot_floor": self.live.t_regime_hot_floor,
                "max_step_down": self.live.t_regime_max_step_down,
                "prefer_t4_before_t2": self.live.t_regime_prefer_t4_before_t2,
                "require_full_cover": self.live.t_regime_require_full_cover,
                "safe_actions": self.live.t_regime_safe_actions,
                "unsafe_actions": self.live.t_regime_unsafe_actions,
                "safe_quadrant_substrings": self.live.t_regime_safe_quadrants,
                "unsafe_quadrant_substrings": self.live.t_regime_unsafe_quadrants,
            }

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "invariants": asdict(self.invariants),
                "anchored": {
                    "hist_max_cold": self.anchored.hist_max_cold,
                    "max_observed_cold_streak": self.anchored.max_observed_cold_streak,
                    "archive_rounds_seen": self.anchored.archive_rounds_seen,
                    "targets_tracked": sorted(self.anchored.target_bands.keys()),
                },
                "wave": self.wave_tracker.get_state(),
                "live": asdict(self.live),
                "guardian_posture": self._guardian_posture,
                "shtc_signal_active": self._shtc_active,
                "yaml_path": self._loaded_path,
                "conflicts": list(self._conflict_log),
            }


_DEFAULT_CONFIG_MGR: Optional[CockpitConfigManager] = None
_DEFAULT_CONFIG_LOCK = threading.Lock()


def get_config_manager() -> CockpitConfigManager:
    global _DEFAULT_CONFIG_MGR
    with _DEFAULT_CONFIG_LOCK:
        if _DEFAULT_CONFIG_MGR is None:
            _DEFAULT_CONFIG_MGR = CockpitConfigManager()
        return _DEFAULT_CONFIG_MGR


# =============================================================================
# Loss-Free Sequence Recovery & Adaptive M=16/17/18
# =============================================================================
def compute_loss_free_step_stake(
    cum_seq_spent: float,
    nominal_stake: float,
    target_mult: float = 2.0,
    min_target_profit: float = 0.0,
    min_stake: float = 1.0,
    integer_stakes_only: bool = True,
    require_net_positive: bool = True,
) -> float:
    """
    Guarantee that if a martingale step `k <= M` wins at `target_mult > 1.0`, net cycle
    P&L = (target_mult - 1.0) * stake - cum_seq_spent >= min_target_profit.
    """
    nom = max(float(min_stake), float(nominal_stake or min_stake))
    if not require_net_positive or cum_seq_spent <= 1e-9:
        return float(max(int(math.ceil(min_stake)), int(math.ceil(nom)))) if integer_stakes_only else round(nom, 2)

    edge_mult = max(0.05, float(target_mult) - 1.0)
    req_raw = (float(cum_seq_spent) + max(0.0, float(min_target_profit))) / edge_mult
    # Strictly enforce > cum_seq_spent even when min_target_profit == 0.0
    if min_target_profit <= 1e-9 and (req_raw * edge_mult) <= float(cum_seq_spent) + 1e-9:
        req_raw += 1.0 / edge_mult if integer_stakes_only else 0.01
    req = float(math.ceil(req_raw)) if integer_stakes_only else round(req_raw, 2)
    chosen = max(nom, req)
    if integer_stakes_only:
        chosen = float(max(int(math.ceil(min_stake)), int(math.ceil(chosen))))
        if (chosen * edge_mult) <= float(cum_seq_spent) + 1e-9:
            chosen += 1.0
    return chosen


def resolve_adaptive_m_ceiling(
    balance: float,
    unit: float,
    obs_max_cold: int = 15,
    T_entry: int = 4,
    prioritize_m16: bool = True,
    m_default: int = 16,
    extend_17_18: bool = True,
    buffer_steps: int = 2,
    retained_cushion: float = 0.0,
    min_cover_base: int = 6,
    max_wallet_balance: Optional[float] = None,
) -> Tuple[int, str]:
    """
    Prioritize M=16 when capital supports it; extend to M=17 or 18 ONLY when available
    solvency capital covers full `(2^M - 1) * unit` AND meets the `obs_max_cold + buffer`
    tail-armor requirement without double-counting earmarked wallet funds.
    """
    bal = max(0.0, float(balance or 0.0))
    u = max(1.0, float(unit or 1.0))
    eff_equity = bal + max(0.0, float(retained_cushion or 0.0))
    if max_wallet_balance is not None:
        eff_equity = min(eff_equity, max(0.0, float(max_wallet_balance)))
    obs_m = max(15, int(obs_max_cold or 15))
    t_in = max(2, int(T_entry or 4))

    desired_total_cover = obs_m + max(1, int(buffer_steps))
    max_affordable_m = int(math.floor(math.log2(1.0 + (eff_equity / u)))) if eff_equity >= u else 0

    if not prioritize_m16:
        base_m = max(min_cover_base, min(15, obs_m - t_in + 1))
        return max(1, min(base_m, max_affordable_m)), "LEGACY_COVER"

    chosen_m = min(int(m_default), max_affordable_m) if max_affordable_m >= 1 else 1
    mode = f"PRIORITIZED_M{chosen_m}"

    if extend_17_18 and max_affordable_m >= 17:
        needed_m = max(16, desired_total_cover - t_in + 1)
        if (needed_m >= 18 or obs_m >= 18) and max_affordable_m >= 18 and eff_equity >= u * ((2 ** 18) - 1):
            chosen_m = 18
            mode = "CAPITAL_GATED_M18_BUFFER"
        elif (needed_m >= 17 or obs_m >= 17) and eff_equity >= u * ((2 ** 17) - 1):
            chosen_m = 17
            mode = "CAPITAL_GATED_M17_BUFFER"
        elif max_affordable_m >= 17 and retained_cushion >= u * ((2 ** 17) - (2 ** 16)):
            chosen_m = 17
            mode = "CUSHION_GATED_M17"

    return max(min_cover_base if max_affordable_m >= min_cover_base else max(1, max_affordable_m), chosen_m), mode


# =============================================================================
# Cartridge Partitioning Matrix & Pre-Step Solvency / Stop-Loss Guards
# =============================================================================
@dataclass(frozen=True)
class CartridgeProfile:
    name: str
    allocated_budget_kes: float
    base_unit: float
    base_T: int
    escalated_T_min: int
    escalated_T_max: int
    max_M: int
    runway_cost_kes: float
    max_cold_covered_base: int
    max_cold_covered_alert: int
    unallocated_buffer_kes: float


CARTRIDGE_PROFILES: Dict[str, CartridgeProfile] = {
    "micro_13k_survival": CartridgeProfile(
        name="micro_13k_survival",
        allocated_budget_kes=13000.0,
        base_unit=1.0,
        base_T=5,
        escalated_T_min=6,
        escalated_T_max=7,
        max_M=13,
        runway_cost_kes=8191.0,
        max_cold_covered_base=18,
        max_cold_covered_alert=20,
        unallocated_buffer_kes=4809.0,
    ),
    "micro_13k_high_yield": CartridgeProfile(
        name="micro_13k_high_yield",
        allocated_budget_kes=13000.0,
        base_unit=4.0,
        base_T=5,
        escalated_T_min=6,
        escalated_T_max=6,
        max_M=11,
        runway_cost_kes=8188.0,
        max_cold_covered_base=16,
        max_cold_covered_alert=17,
        unallocated_buffer_kes=4812.0,
    ),
    "ring_fenced_25k": CartridgeProfile(
        name="ring_fenced_25k",
        allocated_budget_kes=25000.0,
        base_unit=2.0,
        base_T=5,
        escalated_T_min=6,
        escalated_T_max=7,
        max_M=13,
        runway_cost_kes=16382.0,
        max_cold_covered_base=18,
        max_cold_covered_alert=20,
        unallocated_buffer_kes=8618.0,
    ),
    "full_80k_baseline": CartridgeProfile(
        name="full_80k_baseline",
        allocated_budget_kes=80000.0,
        base_unit=2.0,
        base_T=5,
        escalated_T_min=6,
        escalated_T_max=7,
        max_M=15,
        runway_cost_kes=65534.0,
        max_cold_covered_base=20,
        max_cold_covered_alert=22,
        unallocated_buffer_kes=14466.0,
    ),
}


def get_cartridge_profile(name: str) -> Optional[CartridgeProfile]:
    return CARTRIDGE_PROFILES.get(str(name or "").strip().lower())


def validate_cartridge_contract(
    unit: float,
    M: int,
    cartridge_budget_kes: Optional[float] = None,
    riskable_balance: Optional[float] = None,
    max_daily_loss: Optional[float] = None,
) -> Tuple[bool, float, float, str]:
    """
    Upfront Contract Lock invariant:
      u * (2^M - 1) <= min(cartridge_budget_kes, riskable_balance, abs(max_daily_loss)).
    Rejects any (u, M) contract that exceeds available budget or stop-loss limit
    (e.g., u=8, M=11 -> 16,376 KES on a 13,000 KES cartridge).
    """
    u = max(0.0, float(unit or 0.0))
    m_i = max(1, int(M or 1))
    runway_cost = u * float((2 ** m_i) - 1)

    caps: List[float] = []
    if cartridge_budget_kes is not None and float(cartridge_budget_kes) > 0.0:
        caps.append(float(cartridge_budget_kes))
    if riskable_balance is not None:
        caps.append(max(0.0, float(riskable_balance)))
    if max_daily_loss is not None and abs(float(max_daily_loss)) > 0.0:
        caps.append(abs(float(max_daily_loss)))

    cap_limit = min(caps) if caps else runway_cost
    if u <= 0.0:
        return False, runway_cost, cap_limit, "REJECTED_NONPOSITIVE_UNIT"
    if runway_cost > cap_limit + 1e-6:
        return (
            False,
            round(runway_cost, 2),
            round(cap_limit, 2),
            f"REJECTED_RUNWAY_OVERFLOW({runway_cost:.2f} > {cap_limit:.2f})",
        )
    return True, round(runway_cost, 2), round(cap_limit, 2), "LOCKED_SOLVENT"


def check_pre_step_solvency_and_stop_loss(
    cum_seq_spent: float,
    step_stake: float,
    riskable_balance: float,
    max_daily_loss: Optional[float] = None,
    cartridge_budget_kes: Optional[float] = None,
) -> Tuple[bool, float, float, str]:
    """
    Pre-Step Solvency & Stop-Loss Guard:
      1. Remaining wallet solvency: s_k <= riskable_balance (cum_seq_spent is already debited).
      2. Total exposure cap: cum_seq_spent + s_k <= min(abs(max_daily_loss), cartridge_budget_kes).
    Returns (ok, projected_exposure, max_allowed_step_stake, reason).
    """
    spent = max(0.0, float(cum_seq_spent or 0.0))
    stake = max(0.0, float(step_stake or 0.0))
    projected = spent + stake
    rem_riskable = max(0.0, float(riskable_balance or 0.0))

    cum_limits: List[float] = []
    if max_daily_loss is not None and abs(float(max_daily_loss)) > 0.0:
        cum_limits.append(abs(float(max_daily_loss)))
    if cartridge_budget_kes is not None and float(cartridge_budget_kes) > 0.0:
        cum_limits.append(float(cartridge_budget_kes))

    cum_limit = min(cum_limits) if cum_limits else (spent + rem_riskable)
    step_limit = min(rem_riskable, max(0.0, cum_limit - spent))

    if stake <= 0.0:
        return False, round(projected, 2), round(step_limit, 2), "INVALID_STEP_STAKE"
    if stake > rem_riskable + 1e-6:
        return (
            False,
            round(projected, 2),
            round(step_limit, 2),
            f"PRE_STEP_WALLET_GUARD(stake={stake:.2f} > riskable={rem_riskable:.2f})",
        )
    if cum_limits and projected > cum_limit + 1e-6:
        return (
            False,
            round(projected, 2),
            round(step_limit, 2),
            f"PRE_STEP_STOP_LOSS_GUARD(projected={projected:.2f} > limit={cum_limit:.2f})",
        )
    return True, round(projected, 2), round(step_limit, 2), "STEP_SOLVENT"


class CapitalProtectionLedger:
    """
    Enforces:
      1. Tiered + Break-Even Principal Shield:
           - Full Break-Even Shield (`100%` of `initial_principal`) locks once cumulative realized
             profit reaches `(shield_trigger_mult - 1.0) * initial_principal` (default `2.0x` equity).
           - Tiered Shield (`shield_tiers_enabled=True`) progressively ring-fences principal above
             `min_working_runway_kes` (e.g. `M=16` = 65,535 KES) at `+2.5%, +10%, +25%, +50%` profit
             milestones without ever starving active runway solvency.
      2. True Rolling-24h + Permanent Profit-Retention Cap:
           - Computes trailing 24h peak-to-current realized equity strictly inside the active
             24h event deque (`rolling_24h_events`) so aging out old wins never triggers false brakes.
           - Retains `retain_fraction` (75%) of both rolling 24h peak gains AND cumulative peak profit.
      3. Pure-Surplus Vault/P2 Splitting:
           - Never deducts Vault / ProfitCushion / P1->P2 splits while `net_cycle <= 0`
             (and when `require_positive_session_pnl=True`, also requires `cumulative_session_pnl > 0`).
           - Isolates P2 funding (`p2_add == 0.0`) when `p2_promoted=False`.
    """

    DEFAULT_SHIELD_TIERS: Tuple[Tuple[float, float], ...] = (
        (0.025, 0.15),  # +2.5% profit -> lock up to 15% of principal (solvency-gated)
        (0.100, 0.25),  # +10% profit  -> lock up to 25%
        (0.250, 0.50),  # +25% profit  -> lock up to 50%
        (0.500, 0.75),  # +50% profit  -> lock up to 75%
    )

    def __init__(
        self,
        initial_principal: float,
        shield_enabled: bool = True,
        shield_trigger_mult: float = 2.0,
        retention_enabled: bool = True,
        retain_fraction: float = 0.75,
        window_sec: float = 86400.0,
        vault_frac: float = 0.50,
        p2_frac: float = 0.25,
        shield_tiers_enabled: bool = True,
        min_working_runway_kes: float = 0.0,
        promote_expired_to_permanent: bool = True,
        require_positive_session_pnl: bool = False,
        p2_promoted: bool = True,
        max_step_lock_fraction_of_win: float = 0.25,
    ):
        self._lock = threading.RLock()
        self.initial_principal = max(0.0, float(initial_principal or 0.0))
        self.shield_enabled = bool(shield_enabled)
        self.shield_trigger_mult = max(1.1, float(shield_trigger_mult))
        self.shield_tiers_enabled = bool(shield_tiers_enabled)
        self.min_working_runway_kes = max(0.0, float(min_working_runway_kes or 0.0))
        self.retention_enabled = bool(retention_enabled)
        self.retain_fraction = max(0.0, min(0.95, float(retain_fraction)))
        self.window_sec = max(3600.0, float(window_sec))
        self.promote_expired_to_permanent = bool(promote_expired_to_permanent)
        self.require_positive_session_pnl = bool(require_positive_session_pnl)
        self.p2_promoted = bool(p2_promoted)
        self.vault_frac = max(0.0, min(1.0, float(vault_frac)))
        self.p2_frac = max(0.0, min(1.0, float(p2_frac)))
        self.max_step_lock_fraction_of_win = max(0.0, min(1.0, float(max_step_lock_fraction_of_win)))

        self.principal_shield_active: bool = False
        self.full_breakeven_shield_active: bool = False
        self.shield_tier: str = "NONE"
        self.ring_fenced_principal: float = 0.0
        self.cumulative_realized_pnl: float = 0.0
        self.cumulative_realized_peak: float = 0.0
        self.vault_bank: float = 0.0
        self.p2_generator_bank: float = 0.0
        self.rolling_24h_events: Deque[Tuple[float, float]] = deque()
        self.rolling_24h_peak_gain: float = 0.0
        self.rolling_24h_window_pnl: float = 0.0
        self.rolling_24h_drawdown_kes: float = 0.0
        self.rolling_24h_window_floor: float = 0.0
        self.permanent_retained_profit_floor: float = 0.0
        self.rolling_24h_floor: float = 0.0
        self.rolling_24h_drawdown_brake_active: bool = False
        self.deficit_skims_blocked_count: int = 0
        self.shield_emissions_count: int = 0

    def record_cycle_settlement(
        self,
        gross_win_payout: float,
        cum_seq_spent: float,
        ts_epoch: Optional[float] = None,
        enforce_pure_surplus_split: bool = True,
        cumulative_session_pnl: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Settle a finished sequence (won or stopped) and apply Vault / P2 splits ONLY on true
        net cycle surplus (and positive session PnL when `require_positive_session_pnl` is set).
        Computes Rolling-24h Drawdown strictly from peak-to-current realized equity inside the
        active 24h deque so aging out prior-day wins never locks a false brake.
        """
        now_t = float(ts_epoch if ts_epoch is not None else time.time())
        net_cycle = float(gross_win_payout) - float(cum_seq_spent)

        with self._lock:
            self.cumulative_realized_pnl += net_cycle
            if self.cumulative_realized_pnl > self.cumulative_realized_peak:
                self.cumulative_realized_peak = self.cumulative_realized_pnl

            eff_session_pnl = (
                float(cumulative_session_pnl)
                if cumulative_session_pnl is not None
                else self.cumulative_realized_pnl
            )

            # Vault / P2 Generator splits strictly on POSITIVE net cycle surplus (+ optional session surplus)
            vault_add = 0.0
            p2_add = 0.0
            session_ok = (not self.require_positive_session_pnl) or (eff_session_pnl > 0.0)
            if net_cycle > 0.0 and session_ok:
                vault_add = net_cycle * self.vault_frac
                if self.p2_promoted:
                    p2_add = net_cycle * min(self.p2_frac, max(0.0, 1.0 - self.vault_frac))
                self.vault_bank += vault_add
                self.p2_generator_bank += p2_add
            elif net_cycle > 0.0 and not session_ok:
                self.deficit_skims_blocked_count += 1

            # Snapshot prior combined floor before rolling 24h update so total lock increase per win stays bounded
            _prev_total_floor = self.ring_fenced_principal + self.rolling_24h_floor

            # 1. True Rolling-24h Equity Curve & Permanent Realized Gain Retention
            if self.retention_enabled:
                cutoff = now_t - self.window_sec
                while self.rolling_24h_events and self.rolling_24h_events[0][0] < cutoff:
                    self.rolling_24h_events.popleft()
                self.rolling_24h_events.append((now_t, net_cycle))

                # Compute peak-to-current equity drawdown strictly inside the active 24h deque
                running_24h = 0.0
                peak_24h_curve = 0.0
                for _, ev_pnl in self.rolling_24h_events:
                    running_24h += float(ev_pnl)
                    if running_24h > peak_24h_curve:
                        peak_24h_curve = running_24h
                win_pnl = running_24h
                self.rolling_24h_window_pnl = round(win_pnl, 2)
                self.rolling_24h_peak_gain = round(max(0.0, peak_24h_curve), 2)
                self.rolling_24h_drawdown_kes = round(max(0.0, peak_24h_curve - win_pnl), 2)

                self.rolling_24h_window_floor = round(
                    max(0.0, peak_24h_curve * self.retain_fraction), 2
                )
                if self.promote_expired_to_permanent:
                    self.permanent_retained_profit_floor = round(
                        max(
                            self.permanent_retained_profit_floor,
                            self.cumulative_realized_peak * self.retain_fraction,
                        ),
                        2,
                    )
                self.rolling_24h_floor = round(
                    max(self.rolling_24h_window_floor, self.permanent_retained_profit_floor),
                    2,
                )
                self.rolling_24h_drawdown_brake_active = bool(
                    peak_24h_curve > 0.0 and win_pnl < self.rolling_24h_window_floor
                )

            # 2. Break-Even (2.0x) + Progressive Tiered Principal Shield (smooth per-win ramp)
            if self.shield_enabled and self.initial_principal > 0.0:
                needed_full_gain = self.initial_principal * (self.shield_trigger_mult - 1.0)
                if self.cumulative_realized_pnl >= needed_full_gain or self.full_breakeven_shield_active:
                    self.full_breakeven_shield_active = True
                    self.principal_shield_active = True
                    self.shield_tier = "TIER_5_FULL_BREAKEVEN_2X"
                    desired_full = self.initial_principal
                    if self.max_step_lock_fraction_of_win > 0.0 and self.ring_fenced_principal < desired_full:
                        step_cap = max(0.0, net_cycle) * self.max_step_lock_fraction_of_win
                        desired_full = min(desired_full, round(self.ring_fenced_principal + step_cap, 2))
                    self.ring_fenced_principal = max(self.ring_fenced_principal, desired_full)
                elif self.shield_tiers_enabled and self.cumulative_realized_peak > 0.0:
                    gain_ratio = self.cumulative_realized_peak / self.initial_principal
                    target_frac = 0.0
                    tier_name = "NONE"
                    for idx_t, (req_g, lock_f) in enumerate(self.DEFAULT_SHIELD_TIERS, start=1):
                        if gain_ratio >= req_g:
                            target_frac = lock_f
                            tier_name = f"TIER_{idx_t}_{int(round(lock_f * 100))}PCT"
                    if target_frac > 0.0:
                        desired_lock = round(self.initial_principal * target_frac, 2)
                        cur_eq = max(0.0, self.initial_principal + self.cumulative_realized_pnl)
                        if self.min_working_runway_kes > 0.0:
                            safe_headroom = max(
                                0.0,
                                cur_eq - self.min_working_runway_kes - self.rolling_24h_floor,
                            )
                            desired_lock = round(min(desired_lock, safe_headroom), 2)
                        # Cap single-cycle floor increase to a fraction of positive net cycle win
                        # so crossing a tier (e.g. +2.5% -> 15% of principal) never causes a ~3,000 KES cliff.
                        if desired_lock > self.ring_fenced_principal:
                            if net_cycle > 0.0:
                                step_cap = round(net_cycle * self.max_step_lock_fraction_of_win, 2)
                                if self.max_step_lock_fraction_of_win > 0.0:
                                    desired_lock = round(
                                        min(desired_lock, self.ring_fenced_principal + step_cap), 2
                                    )
                                # Keep combined locked increase (ring-fenced + rolling_24h_floor) <= 90% of win
                                # so riskable_balance always rises smoothly on net wins.
                                max_combined = _prev_total_floor + max(0.0, round(net_cycle * 0.90, 2))
                                max_ring_allowed = round(max(self.ring_fenced_principal, max_combined - self.rolling_24h_floor), 2)
                                desired_lock = round(min(desired_lock, max_ring_allowed), 2)
                                if desired_lock > self.ring_fenced_principal:
                                    self.ring_fenced_principal = desired_lock
                        if self.ring_fenced_principal > 0.0:
                            self.principal_shield_active = True
                            self.shield_tier = tier_name

            return {
                "net_cycle_pnl": round(net_cycle, 2),
                "vault_added": round(vault_add, 2),
                "p2_gen_added": round(p2_add, 2),
                "cumulative_realized_pnl": round(self.cumulative_realized_pnl, 2),
                "cumulative_realized_peak": round(self.cumulative_realized_peak, 2),
                "principal_shield_active": self.principal_shield_active,
                "full_breakeven_shield_active": self.full_breakeven_shield_active,
                "shield_tier": self.shield_tier,
                "ring_fenced_principal": round(self.ring_fenced_principal, 2),
                "rolling_24h_floor": self.rolling_24h_floor,
                "rolling_24h_window_floor": self.rolling_24h_window_floor,
                "rolling_24h_window_pnl": self.rolling_24h_window_pnl,
                "rolling_24h_drawdown_kes": self.rolling_24h_drawdown_kes,
                "permanent_retained_profit_floor": self.permanent_retained_profit_floor,
                "rolling_24h_drawdown_brake_active": self.rolling_24h_drawdown_brake_active,
                "deficit_skims_blocked_count": self.deficit_skims_blocked_count,
            }

    def format_shield_ledger_line(
        self,
        round_idx: Optional[int] = None,
        snap: Optional[Dict[str, Any]] = None,
        current_balance: Optional[float] = None,
    ) -> str:
        """Emit structured `[SHIELD_LEDGER]` line for every cycle close (eliminates shield blind spots)."""
        with self._lock:
            self.shield_emissions_count += 1
            st = dict(snap or {})
            bal = float(
                current_balance
                if current_balance is not None
                else (self.initial_principal + self.cumulative_realized_pnl)
            )
            riskable = max(0.0, bal - (self.ring_fenced_principal + self.rolling_24h_floor))
            r_str = f"round=#{int(round_idx)}" if round_idx is not None else "round=#?"
            return (
                f"[SHIELD_LEDGER] {r_str} tier={self.shield_tier} "
                f"shield_active={self.principal_shield_active} "
                f"ring_fenced={self.ring_fenced_principal:.2f} "
                f"floor_24h={self.rolling_24h_floor:.2f} "
                f"pnl_24h={self.rolling_24h_window_pnl:+.2f} "
                f"dd_24h={self.rolling_24h_drawdown_kes:.2f} "
                f"brake={self.rolling_24h_drawdown_brake_active} "
                f"riskable={riskable:.2f} "
                f"net_cycle={float(st.get('net_cycle_pnl', 0.0)):+.2f} "
                f"vault={self.vault_bank:.2f} p2_gen={self.p2_generator_bank:.2f}"
            )

    def get_riskable_balance(self, current_balance: float) -> Tuple[float, Dict[str, Any]]:
        """Return capital available for new martingale ladders AFTER protecting shield & profit floor."""
        bal = max(0.0, float(current_balance or 0.0))
        with self._lock:
            locked = self.ring_fenced_principal + self.rolling_24h_floor
            riskable = max(0.0, bal - locked)
            return riskable, {
                "total_balance": round(bal, 2),
                "ring_fenced_principal": round(self.ring_fenced_principal, 2),
                "rolling_24h_floor": round(self.rolling_24h_floor, 2),
                "rolling_24h_window_floor": round(self.rolling_24h_window_floor, 2),
                "rolling_24h_window_pnl": round(self.rolling_24h_window_pnl, 2),
                "rolling_24h_drawdown_kes": round(self.rolling_24h_drawdown_kes, 2),
                "permanent_retained_profit_floor": round(self.permanent_retained_profit_floor, 2),
                "rolling_24h_drawdown_brake_active": self.rolling_24h_drawdown_brake_active,
                "total_protected_floor": round(locked, 2),
                "riskable_balance": round(riskable, 2),
                "principal_shield_active": self.principal_shield_active,
                "full_breakeven_shield_active": self.full_breakeven_shield_active,
                "shield_tier": self.shield_tier,
                "vault_bank": round(self.vault_bank, 2),
                "p2_generator_bank": round(self.p2_generator_bank, 2),
                "deficit_skims_blocked_count": self.deficit_skims_blocked_count,
                "shield_emissions_count": self.shield_emissions_count,
            }


