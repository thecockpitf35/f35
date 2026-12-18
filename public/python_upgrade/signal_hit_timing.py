#!/usr/bin/env python3
"""
signal_hit_timing.py — Canonical Signal-Hit Timing Calibrator (SHTC) &
Causal Feature Extractor.

Guarantees:
  1. Single canonical round-index space (`round_idx`, strictly monotonic 1-based)
     across TopCard counters, SHTC `live_dry`, `dry/mean`, and inter-hit gaps.
  2. Zero index-space jumping (never mixes 0..2500 slice indices with 100k+ global
     `round_idx` cursors).
  3. Immediate cache invalidation whenever a new threshold hit `>= T` arrives:
     `live_dry` resets to 0, `dry/mean` resets to `0.00x`, `n` increments by +1,
     and summary metrics (`mean`, `median`, `mode`, `sd`, `se`, `p10`, `p90`)
     recompute cleanly.
  4. Feed-gap censoring: multi-minute/multi-hour feed outages (`gap_sec > gap_censor_sec`)
     close/censor open non-hit intervals rather than stitching pre-outage and
     post-outage misses into fake round-to-round inter-hit gaps.
  5. Right-censoring survival calibration & small-n empirical shrinkage:
     computes empirical shrunk `gap_z`, right-censored empirical survival percentile
     `gap_pct` (including currently active open spells), Kaplan-Meier residual
     hazard ratio, rolling-vs-archive `regime_drift_z`, and multi-threshold cascade
     pressure features strictly causally for AGMEngine / signal ranking.
"""

from __future__ import annotations

import json
import math
import os
import threading
from collections import Counter, deque
from datetime import datetime
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    from cockpit_config import (
        DEFAULT_INVARIANTS,
        DEFAULT_TRACKED_T as _CFG_TRACKED_T,
        WaveSessionTracker,
        compute_winsorized_gap_reference,
    )
    DEFAULT_TRACKED_T: Tuple[float, ...] = _CFG_TRACKED_T
    DEFAULT_GAP_CENSOR_SEC: float = DEFAULT_INVARIANTS.gap_censor_sec
    DEFAULT_HOUSE_EDGE: float = DEFAULT_INVARIANTS.house_edge
except ImportError:
    WaveSessionTracker = None  # type: ignore[assignment]
    compute_winsorized_gap_reference = None  # type: ignore[assignment]
    DEFAULT_TRACKED_T = (
        2.0, 5.0, 10.0, 20.0, 50.0, 100.0, 200.0, 250.0, 500.0
    )
    DEFAULT_GAP_CENSOR_SEC = 180.0
    DEFAULT_HOUSE_EDGE = 0.03


def _percentile_linear(sorted_vals: List[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, q)) * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _compute_gap_stats(gaps: Sequence[int]) -> Dict[str, Any]:
    n = len(gaps)
    if n == 0:
        return {
            "n": 0,
            "mean": 0.0,
            "median": 0.0,
            "mode": 0,
            "sd": 0.0,
            "se": 0.0,
            "p10": 0.0,
            "p90": 0.0,
            "_sorted": [],
        }
    vals = [float(x) for x in gaps]
    mean_v = sum(vals) / n
    svals = sorted(vals)
    mid = n // 2
    med_v = svals[mid] if (n % 2 == 1) else 0.5 * (svals[mid - 1] + svals[mid])

    counts = Counter(int(x) for x in gaps)
    # Tie-break smallest mode value deterministically
    mode_v = min(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]

    if n > 1:
        var_v = sum((x - mean_v) ** 2 for x in vals) / (n - 1)
        sd_v = math.sqrt(max(0.0, var_v))
    else:
        sd_v = 0.0
    se_v = sd_v / math.sqrt(n) if n > 0 else 0.0

    return {
        "n": n,
        "mean": mean_v,
        "median": med_v,
        "mode": mode_v,
        "sd": sd_v,
        "se": se_v,
        "p10": _percentile_linear(svals, 0.10),
        "p90": _percentile_linear(svals, 0.90),
        "_sorted": svals,
    }


def _right_censored_percentile(
    sorted_completed: Sequence[float],
    open_durations: Sequence[int],
    live_dry: int,
    theo_mean: float,
) -> Tuple[float, float]:
    """
    Compute right-censored empirical survival percentile & hazard ratio.
    Includes completed inter-hit gaps PLUS the ongoing open spell (`live_dry`)
    so small-n rare thresholds (200x..500x) do not understate ongoing drought extremes.

    Returns:
      (gap_pct in [0, 1], km_hazard_ratio >= 0)
    """
    ld = max(0, int(live_dry))
    n_c = len(sorted_completed)
    prior_m = max(1.5, float(theo_mean))
    # Parametric geometric CDF baseline: P(G <= ld) = 1 - (1 - 1/mu)^ld
    p_theo = min(0.999, max(1e-6, 1.0 / prior_m))
    theo_cdf = 1.0 - ((1.0 - p_theo) ** ld)

    if n_c == 0 and not open_durations:
        return round(theo_cdf, 4), 1.0

    # Combine completed intervals + open right-censored spells via Kaplan-Meier survival S(t)
    # At risk at time u = count(completed >= u) + count(open >= u)
    # For smooth UI/scoring latency in O(n_c + n_o) or O(log n_c):
    import bisect
    pos = bisect.bisect_right(sorted_completed, float(ld))
    # Prior weight = 4 pseudo-samples blending geometric baseline into empirical CDF
    n_eff = n_c + 4.0
    # Include ongoing open spell if > 0 in denominator so ultra-long active drought affects quantile
    has_open = 1.0 if ld > 0 else 0.0
    le_count = float(pos) + 4.0 * theo_cdf
    # Open right-censored spell >= ld stays at risk rather than failed <= ld
    gap_pct = max(0.0, min(1.0, le_count / (n_eff + has_open)))

    # Local residual hazard in window [ld, ld + H] vs memoryless geometric baseline
    horizon = max(1, int(round(0.25 * prior_m)))
    at_risk_completed = n_c - pos
    at_risk_open = sum(1 for d in open_durations if d >= ld)
    at_risk = at_risk_completed + at_risk_open
    if at_risk >= 5:
        pos_hi = bisect.bisect_right(sorted_completed, float(ld + horizon))
        hits_win = max(0, pos_hi - pos)
        emp_cond_p = hits_win / float(at_risk)
        theo_cond_p = max(1e-6, 1.0 - ((1.0 - p_theo) ** horizon))
        # Shrink toward 1.0 for small at_risk
        shrink = min(1.0, at_risk / 25.0)
        km_ratio = (1.0 - shrink) * 1.0 + shrink * (emp_cond_p / theo_cond_p)
    else:
        km_ratio = 1.0

    return round(gap_pct, 4), round(max(0.0, min(5.0, km_ratio)), 3)


def _parse_ts_epoch(raw_ts: Any) -> Optional[float]:
    if raw_ts is None:
        return None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        return val if math.isfinite(val) else None
    if hasattr(raw_ts, "timestamp"):
        try:
            return float(raw_ts.timestamp())
        except Exception:
            pass
    s = str(raw_ts).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        pass
    for fmt in ("%Y%m%d_%H%M%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except Exception:
            continue
    return None


class SignalHitTimingCalibrator:
    """
    Thread-safe Signal-Hit Timing Calibrator using a single canonical round_idx space.
    Provides both calibrated telemetry tables and causal, leak-free signal features.
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = dict(config or {})
        self.enabled: bool = bool(cfg.get("enabled", True))
        self.shadow_mode: bool = bool(cfg.get("shadow_mode", False))
        self.gap_censor_sec: float = float(cfg.get("gap_censor_sec", DEFAULT_GAP_CENSOR_SEC))
        self.house_edge: float = float(cfg.get("house_edge", DEFAULT_HOUSE_EDGE))
        raw_targets = cfg.get("targets") or DEFAULT_TRACKED_T
        self.targets: List[float] = sorted({float(t) for t in raw_targets})

        self._lock = threading.RLock()
        self._gaps: Dict[float, List[int]] = {t: [] for t in self.targets}
        self._rolling_gaps: Dict[float, Deque[int]] = {t: deque(maxlen=120) for t in self.targets}
        self._censored_open_spells: Dict[float, Deque[int]] = {t: deque(maxlen=200) for t in self.targets}
        self._last_hit_round: Dict[float, Optional[int]] = {t: None for t in self.targets}
        self._hit_segment_id: Dict[float, int] = {t: 0 for t in self.targets}
        self._censored_breaks: Dict[float, int] = {t: 0 for t in self.targets}
        self._episodes: Dict[str, List[Dict[str, Any]]] = {}

        # Canonical round progression tracking
        self._first_round_idx: Optional[int] = None
        self._last_round_idx: int = 0
        self._last_ts_epoch: Optional[float] = None
        self._current_segment_id: int = 1
        self._gap_break_count: int = 0

        # Dual-timescale wave / session / sub-2x cycle tracker
        self._wave_tracker = WaveSessionTracker() if WaveSessionTracker is not None else None

        # Explicit stats cache with deterministic invalidation on hit / bootstrap
        self._stats_cache: Dict[float, Dict[str, Any]] = {}
        self._rolling_cache: Dict[float, Dict[str, Any]] = {}
        self._winsor_cache: Dict[float, Dict[str, float]] = {}
        self._stats_version: int = 0

    def _ensure_target(self, t: float) -> float:
        tf = float(t)
        if tf not in self._gaps:
            self.targets = sorted(set(self.targets) | {tf})
            self._gaps[tf] = []
            self._rolling_gaps[tf] = deque(maxlen=120)
            self._censored_open_spells[tf] = deque(maxlen=200)
            self._last_hit_round[tf] = None
            self._hit_segment_id[tf] = 0
            self._censored_breaks[tf] = 0
        return tf

    def reset(self, targets: Optional[Iterable[float]] = None) -> None:
        with self._lock:
            if targets is not None:
                self.targets = sorted({float(t) for t in targets})
            self._gaps = {t: [] for t in self.targets}
            self._rolling_gaps = {t: deque(maxlen=120) for t in self.targets}
            self._censored_open_spells = {t: deque(maxlen=200) for t in self.targets}
            self._last_hit_round = {t: None for t in self.targets}
            self._hit_segment_id = {t: 0 for t in self.targets}
            self._censored_breaks = {t: 0 for t in self.targets}
            self._first_round_idx = None
            self._last_round_idx = 0
            self._last_ts_epoch = None
            self._current_segment_id = 1
            self._gap_break_count = 0
            if self._wave_tracker is not None:
                self._wave_tracker.reset()
            self._stats_cache.clear()
            self._rolling_cache.clear()
            self._winsor_cache.clear()
            self._stats_version += 1

    def _observe_unlocked(
        self,
        crash: float,
        round_idx: int,
        ts_epoch: Optional[float] = None,
        max_samples_per_t: Optional[int] = None,
    ) -> None:
        r_idx = int(round_idx)
        if r_idx <= self._last_round_idx:
            return

        if self._first_round_idx is None:
            self._first_round_idx = r_idx

        gap_broken = False
        if (
            ts_epoch is not None
            and self._last_ts_epoch is not None
            and self.gap_censor_sec > 0.0
            and (ts_epoch - self._last_ts_epoch) > self.gap_censor_sec
        ):
            gap_broken = True

        if self._last_round_idx > 0 and (r_idx - self._last_round_idx) > 1:
            gap_broken = True

        if gap_broken:
            # Snapshot right-censored duration of open spells before breaking segment
            for t in self.targets:
                prev_hit = self._last_hit_round.get(t)
                if prev_hit is not None and self._hit_segment_id.get(t, 0) == self._current_segment_id:
                    cens_dur = max(0, self._last_round_idx - prev_hit)
                    if cens_dur > 0:
                        self._censored_open_spells[t].append(cens_dur)
            self._current_segment_id += 1
            self._gap_break_count += 1

        c_val = float(crash)
        seg_id = self._current_segment_id

        for t in self.targets:
            if c_val >= t:
                prev_hit = self._last_hit_round.get(t)
                prev_seg = self._hit_segment_id.get(t, 0)
                if prev_hit is not None:
                    if prev_seg == seg_id:
                        gap = r_idx - prev_hit
                        if gap >= 1:
                            g_list = self._gaps[t]
                            g_list.append(gap)
                            if max_samples_per_t is not None and max_samples_per_t > 0 and len(g_list) > max_samples_per_t:
                                del g_list[: len(g_list) - max_samples_per_t]
                            self._rolling_gaps[t].append(gap)
                    else:
                        self._censored_breaks[t] = self._censored_breaks.get(t, 0) + 1
                self._last_hit_round[t] = r_idx
                self._hit_segment_id[t] = seg_id
                self._stats_cache.pop(t, None)
                self._rolling_cache.pop(t, None)
                self._winsor_cache.pop(t, None)

        if self._wave_tracker is not None:
            gap_dt = (ts_epoch - self._last_ts_epoch) if (ts_epoch is not None and self._last_ts_epoch is not None) else None
            self._wave_tracker.observe(c_val, r_idx, ts_epoch=ts_epoch, gap_sec=gap_dt)

        for sig_name, ep_list in self._episodes.items():
            for ep in ep_list:
                if not ep.get("closed") and c_val >= float(ep.get("target", 2.0)):
                    ep["closed"] = True
                    ep["hit_round"] = r_idx
                    ep["residual"] = max(0, r_idx - int(ep["open_round"]))

        self._last_round_idx = r_idx
        if ts_epoch is not None:
            self._last_ts_epoch = ts_epoch
        self._stats_version += 1

    def observe_crash(
        self,
        crash: float,
        round_idx: int,
        ts_epoch: Optional[float] = None,
    ) -> None:
        if not self.enabled:
            return
        try:
            c_val = float(crash)
        except (TypeError, ValueError):
            return
        if not math.isfinite(c_val) or c_val <= 0.0:
            return
        with self._lock:
            self._observe_unlocked(c_val, int(round_idx), ts_epoch=ts_epoch)

    def observe_batch(
        self,
        crashes: Sequence[float],
        round_indices: Optional[Sequence[int]] = None,
        timestamps: Optional[Sequence[Any]] = None,
        start_round_idx: Optional[int] = None,
        max_samples_per_t: Optional[int] = None,
    ) -> int:
        if not self.enabled or not crashes:
            return 0
        n = len(crashes)
        with self._lock:
            base_r = (
                int(start_round_idx)
                if start_round_idx is not None
                else (self._last_round_idx + 1 if self._last_round_idx > 0 else 1)
            )
            processed = 0
            for i in range(n):
                try:
                    c_val = float(crashes[i])
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(c_val) or c_val <= 0.0:
                    continue
                r_idx = int(round_indices[i]) if round_indices is not None else (base_r + i)
                if r_idx <= self._last_round_idx:
                    continue
                ts_ep = _parse_ts_epoch(timestamps[i]) if timestamps is not None else None
                self._observe_unlocked(c_val, r_idx, ts_epoch=ts_ep, max_samples_per_t=max_samples_per_t)
                processed += 1
            return processed

    def bootstrap_from_crashes(
        self,
        crashes: Sequence[float],
        targets: Optional[Iterable[float]] = None,
        max_samples_per_t: Optional[int] = None,
        start_round_idx: int = 1,
        round_indices: Optional[Sequence[int]] = None,
        timestamps: Optional[Sequence[Any]] = None,
    ) -> None:
        with self._lock:
            self.reset(targets=targets if targets is not None else self.targets)
            if not crashes:
                return
            self.observe_batch(
                crashes=crashes,
                round_indices=round_indices,
                timestamps=timestamps,
                start_round_idx=int(start_round_idx),
                max_samples_per_t=max_samples_per_t,
            )

    def bootstrap_from_jsonl(
        self,
        jsonl_path: str,
        targets: Optional[Iterable[float]] = None,
        max_samples_per_t: Optional[int] = None,
    ) -> int:
        if not jsonl_path or not os.path.isfile(jsonl_path):
            return 0
        with self._lock:
            self.reset(targets=targets if targets is not None else self.targets)
            processed = 0
            line_no = 0
            with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
                for raw in f:
                    line_no += 1
                    s = raw.strip()
                    if not s:
                        continue
                    try:
                        rec = json.loads(s)
                    except Exception:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    try:
                        crash = float(rec.get("crash_multiplier", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(crash) or crash <= 0.0:
                        continue
                    ts_ep = _parse_ts_epoch(rec.get("round_end_time") or rec.get("timestamp"))
                    self._observe_unlocked(
                        crash,
                        line_no,
                        ts_epoch=ts_ep,
                        max_samples_per_t=max_samples_per_t,
                    )
                    processed += 1
            return processed

    def open_episode(
        self,
        signal_name: str,
        target: float,
        round_idx: int,
        streak: int = 0,
        p_hat: float = 0.5,
    ) -> None:
        with self._lock:
            ep_list = self._episodes.setdefault(str(signal_name), [])
            r_idx = int(round_idx)
            if ep_list and int(ep_list[-1].get("open_round", -1)) == r_idx and float(ep_list[-1].get("target", 0)) == float(target):
                return
            ep_list.append({
                "target": float(target),
                "open_round": r_idx,
                "streak": int(streak),
                "p_hat": float(p_hat),
                "closed": False,
                "hit_round": None,
                "residual": None,
            })
            if len(ep_list) > 500:
                del ep_list[: len(ep_list) - 500]

    def get_last_round_idx(self) -> int:
        with self._lock:
            return self._last_round_idx

    def _compute_live_dry_unlocked(self, t: float, cur_round_idx: Optional[int] = None) -> int:
        ref_round = int(cur_round_idx) if cur_round_idx is not None else self._last_round_idx
        if ref_round <= 0:
            return 0
        last_hit = self._last_hit_round.get(t)
        if last_hit is None:
            first_r = self._first_round_idx or 1
            return max(0, ref_round - first_r + 1)
        return max(0, ref_round - last_hit)

    def get_target_stats(self, t: float, rolling_only: bool = False) -> Dict[str, Any]:
        with self._lock:
            tf = self._ensure_target(t)
            if tf in self._stats_cache:
                full_base = self._stats_cache[tf]
            else:
                full_base = _compute_gap_stats(self._gaps[tf])
                self._stats_cache[tf] = full_base

            if tf in self._rolling_cache:
                roll_base = self._rolling_cache[tf]
            else:
                roll_base = _compute_gap_stats(list(self._rolling_gaps[tf]))
                self._rolling_cache[tf] = roll_base

            active_base = roll_base if rolling_only else full_base
            live_dry = self._compute_live_dry_unlocked(tf)
            mean_v = float(active_base["mean"])
            sd_v = float(active_base["sd"])
            se_v = float(active_base["se"])
            n_val = int(active_base["n"])

            # Theoretical Pareto baseline: E[gap] = T / (1 - house_edge)
            theo_p = max(1e-6, min(0.99, (1.0 - self.house_edge) / max(1.01, tf)))
            theo_mean = 1.0 / theo_p
            theo_sd = math.sqrt((1.0 - theo_p) / (theo_p * theo_p))

            # Outlier-resistant winsorized anchored band (shields reference from single-wave blowups)
            if tf in self._winsor_cache:
                w_ref = self._winsor_cache[tf]
            elif compute_winsorized_gap_reference is not None:
                w_ref = compute_winsorized_gap_reference(self._gaps[tf], tf, house_edge=self.house_edge)
                self._winsor_cache[tf] = w_ref
            else:
                prior_n = 5.0
                w_ref = {
                    "shrink_mean": (n_val * mean_v + prior_n * theo_mean) / (n_val + prior_n) if n_val > 0 else theo_mean,
                    "shrink_sd": (n_val * sd_v + prior_n * theo_sd) / (n_val + prior_n) if n_val > 1 else theo_sd,
                    "winsor_mean": mean_v,
                }

            shrink_mean = float(w_ref["shrink_mean"])
            shrink_sd = max(1.0, float(w_ref["shrink_sd"]))
            winsor_mean = float(w_ref.get("winsor_mean", mean_v))
            gap_z = (float(live_dry) - shrink_mean) / shrink_sd

            open_spells = list(self._censored_open_spells.get(tf, ()))
            if live_dry > 0:
                open_spells.append(live_dry)
            gap_pct, km_hazard = _right_censored_percentile(
                active_base.get("_sorted") or [], open_spells, live_dry, theo_mean
            )

            # Rolling vs Archive non-stationarity drift Z-score
            drift_z = 0.0
            r_n = int(roll_base["n"])
            f_n = int(full_base["n"])
            if r_n >= 8 and f_n >= 15:
                denom_drift = math.sqrt(float(roll_base["se"]) ** 2 + float(full_base["se"]) ** 2)
                if denom_drift > 1e-6:
                    drift_z = (float(roll_base["mean"]) - float(full_base["mean"])) / denom_drift

            rel_se = (se_v / mean_v) if (n_val >= 10 and mean_v > 0.0) else float("inf")
            if n_val >= 10 and rel_se <= 0.25:
                status = "RELIABLE"
                reliability_w = min(1.0, n_val / 30.0)
            elif n_val >= 3:
                status = f"THIN ({n_val})"
                reliability_w = 0.25 + 0.35 * min(1.0, (n_val - 3) / 7.0)
            else:
                status = f"LOW_N ({n_val})"
                reliability_w = 0.10

            last_hit = self._last_hit_round.get(tf)
            censored_live = (
                last_hit is not None
                and self._hit_segment_id.get(tf, 0) != self._current_segment_id
            )
            miss_rate = max(0.0, min(1.0, 1.0 - (1.0 / mean_v))) if mean_v > 1.0 else 0.0

            clean_base = {k: v for k, v in active_base.items() if k != "_sorted"}
            return {
                "T": tf,
                **clean_base,
                "winsor_mean": round(winsor_mean, 2),
                "miss_rate": miss_rate,
                "live_dry": live_dry,
                "dry_mean_ratio": (live_dry / mean_v) if mean_v > 0.0 else (live_dry / theo_mean),
                "shrink_mean": round(shrink_mean, 2),
                "shrink_sd": round(shrink_sd, 2),
                "gap_z": round(gap_z, 3),
                "gap_pct": gap_pct,
                "km_hazard_ratio": km_hazard,
                "rolling_n": r_n,
                "rolling_mean": round(float(roll_base["mean"]), 2),
                "regime_drift_z": round(drift_z, 3),
                "reliability_weight": round(reliability_w, 3),
                "last_hit_round": last_hit,
                "current_round_idx": self._last_round_idx,
                "censored_live": censored_live,
                "censored_breaks": self._censored_breaks.get(tf, 0),
                "status": status,
                "stats_version": self._stats_version,
            }

    def get_wave_state(self) -> Dict[str, Any]:
        with self._lock:
            if self._wave_tracker is None:
                return {"phase": "EQUILIBRIUM", "sub2x_pressure": 0.0, "spike_heat": 0.0, "confidence": 1.0}
            return self._wave_tracker.get_state()

    def get_gaps_snapshot(self) -> Dict[float, List[int]]:
        with self._lock:
            return {t: list(v) for t, v in self._gaps.items()}

    def extract_causal_signal_features(
        self,
        thresholds: Optional[Sequence[float]] = None,
        vol_valid: bool = True,
        vol_rel_chg: float = 0.0,
        player_rel_chg: float = 0.0,
    ) -> Dict[str, Any]:
        """
        Return strictly causal normalized SHTC & multi-threshold cascade features
        as of the latest observed round `_last_round_idx` (zero lookahead).
        Consumed by AGMEngine ranking/sizing and CausalSignalCalibrator.
        """
        with self._lock:
            t_list = [float(x) for x in (thresholds if thresholds is not None else self.targets)]
            per_t: Dict[float, Dict[str, Any]] = {}
            for tf in t_list:
                per_t[tf] = self.get_target_stats(tf)

            # Multi-threshold cascade context: compression/expansion in mid-tiers (5x, 10x, 20x)
            mid_ratios = [
                float(per_t[t]["dry_mean_ratio"] or 1.0)
                for t in (5.0, 10.0, 20.0)
                if t in per_t
            ]
            mid_z = [float(per_t[t].get("gap_z", 0.0)) for t in (5.0, 10.0, 20.0) if t in per_t]
            mid_pressure = sum(mid_z) / len(mid_z) if mid_z else 0.0
            mid_compression = (sum(1 for r in mid_ratios if r <= 0.50) / len(mid_ratios)) if mid_ratios else 0.0

            high_z = [float(per_t[t].get("gap_z", 0.0)) for t in (50.0, 100.0) if t in per_t]
            high_pressure = sum(high_z) / len(high_z) if high_z else 0.0

            max_drift_z = max((abs(float(st.get("regime_drift_z", 0.0))) for st in per_t.values()), default=0.0)
            wave = self.get_wave_state()

            return {
                "round_idx": self._last_round_idx,
                "per_target": per_t,
                "mid_tier_pressure_z": round(mid_pressure, 3),
                "mid_tier_compression": round(mid_compression, 3),
                "high_tier_pressure_z": round(high_pressure, 3),
                "max_regime_drift_z": round(max_drift_z, 3),
                "wave_phase": wave.get("phase", "EQUILIBRIUM"),
                "sub2x_pressure": float(wave.get("sub2x_pressure", 0.0)),
                "spike_heat": float(wave.get("spike_heat", 0.0)),
                "wave_confidence": float(wave.get("confidence", 0.0)),
                "cur_sub2x_streak": int(wave.get("cur_sub2x_streak", 0)),
                "vol_valid": bool(vol_valid),
                "vol_rel_chg": float(vol_rel_chg) if vol_valid else 0.0,
                "player_rel_chg": float(player_rel_chg) if vol_valid else 0.0,
            }

    def dashboard_rows(
        self,
        targets: Optional[Iterable[float]] = None,
        rolling_only: bool = False,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            t_list = [float(x) for x in (targets if targets is not None else self.targets)]
            return [self.get_target_stats(t, rolling_only=rolling_only) for t in t_list]


_DEFAULT_SHTC: Optional[SignalHitTimingCalibrator] = None
_DEFAULT_SHTC_LOCK = threading.Lock()


def get_shtc(config: Optional[Dict[str, Any]] = None) -> SignalHitTimingCalibrator:
    global _DEFAULT_SHTC
    with _DEFAULT_SHTC_LOCK:
        if _DEFAULT_SHTC is None:
            _DEFAULT_SHTC = SignalHitTimingCalibrator(config=config)
        return _DEFAULT_SHTC
