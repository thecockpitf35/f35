#!/usr/bin/env python3
"""
triangle_acd.py — Causal Triangle ACD Regime Controller, 72h Shadow Event Logger,
and 5-Fold Purged Walk-Forward Validator (Hardened Martingale + Solvency Invariants).

Strictly causal (`< t`), outage-safe (`CONTINUITY_GUARD`), and stdlib-compatible.
"""

from __future__ import annotations

import json
import math
import os
import random
import statistics
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

from cockpit_config import (
    CapitalProtectionLedger,
    check_pre_step_solvency_and_stop_loss,
    compute_loss_free_step_stake,
    validate_cartridge_contract,
)
from backbone_guardian import (
    DeepColdRadar,
    benjamini_hochberg,
    two_proportion_z_pvalue,
    wilson_ci,
)
from signal_hit_timing import DEFAULT_GAP_CENSOR_SEC


STATE_BASELINE = "STATE_BASELINE"
STATE_X1_X2 = "STATE_X1_X2"
STATE_DESCENT = "STATE_DESCENT"
STATE_XP_PEAK = "STATE_XP_PEAK"
STATE_CONTINUITY_GUARD = "STATE_CONTINUITY_GUARD"

VALID_DESCENT_POLICIES = ("let_finish", "exit_on_descent")
VALID_SCALE_MODES = ("capped_3x", "capped_15x", "capped_20x", "cartridge_max", "headroom_adaptive")
VALID_SQUARE_STATES = ("x0", "x1", "x2", "x3", "xp")

# Nested Dyadic ACD Hierarchy: (peak H_k = 2^k, symmetric shoulder S_k = 2^{k-1}), k=1..10
DYADIC_LEVELS: Tuple[Tuple[int, int], ...] = (
    (2, 1),
    (4, 2),
    (8, 4),
    (16, 8),
    (32, 16),
    (64, 32),
    (128, 64),
    (256, 128),
    (512, 256),
    (1024, 512),
)
DYADIC_TIERS: Dict[str, Tuple[int, ...]] = {
    "LOW_2_16": (2, 4, 8, 16),
    "MID_32_128": (32, 64, 128),
    "HIGH_256_1024": (256, 512, 1024),
}


def dyadic_tier_for_peak(peak: int) -> str:
    p = int(peak)
    if p >= 256:
        return "HIGH_256_1024"
    if p >= 32:
        return "MID_32_128"
    if p >= 2:
        return "LOW_2_16"
    return "NONE"

SHADOW_EVENT_TYPES = (
    "x12_open",
    "x12_step",
    "x12_close",
    "solvency_guard_trip",
    "shadow_72h_summary",
)


@dataclass
class TriangleACDContract:
    should_upscale: bool
    regime_state: str
    T: int
    M: int
    unit: float
    locked_cap_kes: float
    reason: str


class ShadowEventLogger:
    """
    Structured 72-hour JSONL shadow logger for Triangle ACD (`X12`) events.
    Stamps every record with `within_72h_window: bool` and supports strict
    filtered evaluation where ONLY `within_72h_window == True` events count.
    """

    def __init__(
        self,
        log_path: str = "",
        window_hours: float = 72.0,
        window_start_ts: Optional[float] = None,
        window_end_ts: Optional[float] = None,
    ):
        self.log_path = str(log_path or "").strip()
        self.window_sec = max(60.0, float(window_hours) * 3600.0)
        self.window_start_ts: Optional[float] = float(window_start_ts) if window_start_ts is not None else None
        self.window_end_ts: Optional[float] = float(window_end_ts) if window_end_ts is not None else None
        self._events: List[Dict[str, Any]] = []
        if self.log_path:
            parent = os.path.dirname(os.path.abspath(self.log_path))
            if parent:
                os.makedirs(parent, exist_ok=True)

    def _compute_within_window(self, ts_val: float, explicit_flag: Optional[bool]) -> bool:
        if explicit_flag is not None:
            return bool(explicit_flag)
        if self.window_end_ts is not None:
            return (self.window_end_ts - self.window_sec) - 1e-6 <= ts_val <= self.window_end_ts + 1e-6
        if self.window_start_ts is None:
            self.window_start_ts = ts_val
        return -1e-6 <= (ts_val - self.window_start_ts) <= self.window_sec + 1e-6

    def log_event(
        self,
        event_type: str,
        payload: Optional[Dict[str, Any]] = None,
        ts_epoch: Optional[float] = None,
        round_idx: Optional[int] = None,
        within_72h_window: Optional[bool] = None,
    ) -> Dict[str, Any]:
        etype = str(event_type or "x12_step")
        if etype not in SHADOW_EVENT_TYPES:
            raise ValueError(f"Unsupported ShadowEventLogger event_type: {etype}")
        now_t = float(ts_epoch if ts_epoch is not None else time.time())
        in_win = self._compute_within_window(now_t, within_72h_window)

        record: Dict[str, Any] = {
            "event_type": etype,
            "ts_epoch": round(now_t, 3),
            "within_72h_window": bool(in_win),
        }
        if round_idx is not None:
            record["round_idx"] = int(round_idx)
        if payload:
            for k, v in payload.items():
                if k not in ("event_type", "within_72h_window"):
                    record[k] = v

        self._events.append(record)
        if self.log_path:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, separators=(",", ":")) + "\n")
        return record

    def emit_summary(self, ts_epoch: Optional[float] = None, within_72h_window: Optional[bool] = True) -> Dict[str, Any]:
        summary = summarize_shadow_events(self._events)
        return self.log_event(
            "shadow_72h_summary",
            payload=summary,
            ts_epoch=ts_epoch,
            within_72h_window=within_72h_window,
        )

    def summarize_within_72h(self) -> Dict[str, Any]:
        if self.log_path and os.path.isfile(self.log_path):
            return evaluate_shadow_72h_log(self.log_path)
        return summarize_shadow_events(self._events)


def summarize_shadow_events(events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Evaluate Triangle ACD shadow events filtering STRICTLY on `within_72h_window == True`.
    """
    total_read = len(events)
    in_win = [ev for ev in events if ev.get("within_72h_window") is True]
    excluded = total_read - len(in_win)

    opens = [ev for ev in in_win if ev.get("event_type") == "x12_open"]
    steps = [ev for ev in in_win if ev.get("event_type") == "x12_step"]
    closes = [ev for ev in in_win if ev.get("event_type") == "x12_close"]
    trips = [ev for ev in in_win if ev.get("event_type") == "solvency_guard_trip"]

    wins = [ev for ev in closes if bool(ev.get("won", False))]
    stops = [ev for ev in closes if not bool(ev.get("won", False))]
    win_ks = [int(ev.get("steps_taken", 0) or 0) for ev in wins if int(ev.get("steps_taken", 0) or 0) > 0]
    early_k3 = sum(1 for k in win_ks if k <= 3)

    net_pnl = sum(float(ev.get("net_cycle_pnl_kes", 0.0) or 0.0) for ev in closes)
    total_wagered = sum(float(ev.get("cum_seq_spent_kes", 0.0) or 0.0) for ev in closes)
    if total_wagered <= 0.0 and steps:
        total_wagered = sum(float(ev.get("step_stake_kes", 0.0) or 0.0) for ev in steps)

    return {
        "total_events_read": total_read,
        "within_72h_events_count": len(in_win),
        "excluded_outside_72h_count": excluded,
        "x12_opens": len(opens),
        "x12_steps": len(steps),
        "x12_closes": len(closes),
        "x12_wins": len(wins),
        "x12_stops": len(stops),
        "solvency_guard_trips": len(trips),
        "net_pnl_kes": round(net_pnl, 2),
        "total_wagered_kes": round(total_wagered, 2),
        "volume_roi_pct": round((100.0 * net_pnl / total_wagered), 4) if total_wagered > 0.0 else 0.0,
        "mean_k_win": round(sum(win_ks) / len(win_ks), 3) if win_ks else 0.0,
        "early_k3_share": round(early_k3 / len(win_ks), 4) if win_ks else 0.0,
    }


def evaluate_shadow_72h_log(log_path: str) -> Dict[str, Any]:
    """Load JSONL events from `log_path` and aggregate strictly `within_72h_window == True`."""
    parsed: List[Dict[str, Any]] = []
    if log_path and os.path.isfile(log_path):
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        parsed.append(obj)
                except Exception:
                    continue
    res = summarize_shadow_events(parsed)
    res["log_path"] = log_path
    return res


class TriangleACDController:
    """
    Strictly causal (`< t`) Triangle ACD regime controller.

    Computes rolling causal features solely from already-observed outcomes `< t`:
      - `cur_cold_prev`: current continuous `< 2.0x` streak length
      - `hit_w12`: fraction of `>= 2.0x` hits over trailing 12 continuous rounds
      - `hit_w24`: fraction of `>= 2.0x` hits over trailing 24 continuous rounds
      - `ema_slope_prev`: `EMA_fast(log2(crash)) - EMA_slow(log2(crash))`

    Regime rules:
      - `STATE_CONTINUITY_GUARD`: on `delta_round_idx > 1` or `gap_sec > 180.0`, reset
        `cur_cold_prev = 0` and hold defensive baseline until `warm_start_rounds >= 10`.
      - `STATE_DESCENT`: `cur_cold_prev >= 6` OR (`hit_w24 < 0.44` AND `ema_slope_prev < -0.05`)
        OR `DeepColdRadar` warning (`ELEVATED_12PLUS` / `EXTREME_15PLUS` / `CEILING_BREAK_RISK`).
      - `STATE_XP_PEAK`: `hit_w12 >= xp_thresh` OR `ema_slope_prev > 0.35`.
      - `STATE_X1_X2`: clean climb regime (`hit_w24 >= min_climb_hit_w24` and `ema_slope_prev > 0.0`)
        enabling `x12_eff_t` (`3`) & compressed `x12_m` (`7`) within `x12_cartridge_kes`.
      - `STATE_BASELINE`: defensive default (`T=5, M=15, base_u=2.0`).
    """

    def __init__(
        self,
        base_T: int = 5,
        base_M: int = 15,
        base_u: float = 2.0,
        x12_eff_t: int = 3,
        x12_m: int = 7,
        x12_scale_mode: str = "capped_15x",
        x12_cartridge_kes: float = 14466.0,
        xp_thresh: float = 0.75,
        descent_policy: str = "let_finish",
        xp_early_exit: bool = False,
        gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
        warm_start_target: int = 10,
        ema_fast_span: int = 12,
        ema_slow_span: int = 36,
        min_climb_hit_w24: float = 0.50,
        ma20_sieve_enabled: bool = True,
        ma20_dip_threshold: float = 2.0,
        ma20_lookback_rounds: int = 5,
        dyadic_active_tiers: Sequence[str] = ("LOW_2_16", "MID_32_128"),
        cube_distortion_max: float = 2.5,
        dynamic_m_enabled: bool = False,
        dynamic_m_min: int = 7,
        dynamic_m_max: int = 10,
        require_fdr_edge_gate: bool = False,
        fdr_edge_passed: bool = False,
        max_24h_dd_cap_kes: float = 8192.0,
        adaptive_cycle_risk_kes: float = 5100.0,
    ):
        self.base_T = max(2, int(base_T))
        self.base_M = max(6, int(base_M))
        self.base_u = max(1.0, float(base_u))
        self.x12_eff_t = max(2, int(x12_eff_t))
        self.x12_m = max(4, min(12, int(x12_m)))
        sm = str(x12_scale_mode or "capped_15x").strip().lower()
        self.x12_scale_mode = sm if sm in VALID_SCALE_MODES else "capped_15x"
        self.x12_cartridge_kes = max(0.0, float(x12_cartridge_kes))
        self.xp_thresh = max(0.50, min(0.99, float(xp_thresh)))
        dp = str(descent_policy or "let_finish").strip().lower()
        self.descent_policy = dp if dp in VALID_DESCENT_POLICIES else "let_finish"
        self.xp_early_exit = bool(xp_early_exit)
        self.gap_censor_sec = max(10.0, float(gap_censor_sec))
        self.warm_start_target = max(1, int(warm_start_target))
        self._alpha_fast = 2.0 / (max(2, int(ema_fast_span)) + 1.0)
        self._alpha_slow = 2.0 / (max(4, int(ema_slow_span)) + 1.0)
        self.min_climb_hit_w24 = max(0.30, min(0.85, float(min_climb_hit_w24)))
        self.ma20_sieve_enabled = bool(ma20_sieve_enabled)
        self.ma20_dip_threshold = max(1.2, min(5.0, float(ma20_dip_threshold)))
        self.ma20_lookback_rounds = max(1, min(20, int(ma20_lookback_rounds)))
        valid_tiers = tuple(
            str(t).strip().upper()
            for t in (dyadic_active_tiers or ("LOW_2_16", "MID_32_128"))
            if str(t).strip().upper() in DYADIC_TIERS
        )
        self.dyadic_active_tiers: Tuple[str, ...] = valid_tiers or ("LOW_2_16", "MID_32_128")
        self.cube_distortion_max = max(0.5, float(cube_distortion_max))
        self.dynamic_m_enabled = bool(dynamic_m_enabled)
        self.dynamic_m_min = max(5, min(11, int(dynamic_m_min)))
        self.dynamic_m_max = max(self.dynamic_m_min, min(12, int(dynamic_m_max)))
        self.require_fdr_edge_gate = bool(require_fdr_edge_gate)
        self.fdr_edge_passed = bool(fdr_edge_passed)
        self.max_24h_dd_cap_kes = max(500.0, float(max_24h_dd_cap_kes))
        self.adaptive_cycle_risk_kes = max(200.0, float(adaptive_cycle_risk_kes))
        self.reset()

    def reset(self) -> None:
        self._last_round_idx: int = 0
        self._last_ts_epoch: Optional[float] = None
        self._cur_cold_prev: int = 0
        self._wins_24: Deque[int] = deque(maxlen=24)
        self._wins_48: Deque[int] = deque(maxlen=48)
        self._tail10_48: Deque[int] = deque(maxlen=48)
        self._log2_24: Deque[float] = deque(maxlen=24)
        self._recent_x12_outcomes: Deque[int] = deque(maxlen=12)
        self._x12_stop_cooldown: int = 0
        self._ema_fast: Optional[float] = None
        self._ema_slow: Optional[float] = None
        self._ema_slope_prev: float = 0.0
        self._continuity_guard_active: bool = False
        self._warm_start_rounds: int = 0
        self._last_deep_cold_status: Dict[str, Any] = {}
        self._regime_state: str = STATE_BASELINE
        self._gap_breaks_seen: int = 0

        # MA(20) dip sieve, W=48 MAD outburst normalization, cube-distortion, and dyadic ACD buffers
        self._crashes_20: Deque[float] = deque(maxlen=20)
        self._log2_20: Deque[float] = deque(maxlen=20)
        self._log2_48: Deque[float] = deque(maxlen=48)
        hist_len = max(6, self.ma20_lookback_rounds + 2)
        self._ma20_raw_hist: Deque[float] = deque(maxlen=hist_len)
        self._ma20_log2_hist: Deque[float] = deque(maxlen=hist_len)
        self._cube_energy_12: Deque[float] = deque(maxlen=12)
        self._recent_4: Deque[float] = deque(maxlen=4)

        self._ma20_raw_prev: float = 0.0
        self._ma20_log2_prev: float = 0.0
        self._ma20_slope_prev: float = 0.0
        self._ma20_plateau_filtered: bool = False
        self._recent_ma20_sub2x_dip: bool = False
        self._ma20_sieve_active: bool = False
        self._norm_outburst_prev: float = 0.0
        self._cube_distortion_prev: float = 0.0
        self._log2_vol_w24: float = 0.0
        self._tail10_rate_w48: float = 0.0
        self._hot_posterior_p: float = 0.4887
        self._dyadic_levels_active: List[int] = []
        self._dyadic_tier: str = "NONE"
        self._square_state: str = "x0"

    def _clear_causal_buffers_on_gap(self) -> None:
        self._cur_cold_prev = 0
        self._wins_24.clear()
        self._wins_48.clear()
        self._tail10_48.clear()
        self._log2_24.clear()
        self._ema_fast = None
        self._ema_slow = None
        self._ema_slope_prev = 0.0
        self._crashes_20.clear()
        self._log2_20.clear()
        self._log2_48.clear()
        self._ma20_raw_hist.clear()
        self._ma20_log2_hist.clear()
        self._cube_energy_12.clear()
        self._recent_4.clear()
        self._ma20_raw_prev = 0.0
        self._ma20_log2_prev = 0.0
        self._ma20_slope_prev = 0.0
        self._ma20_plateau_filtered = False
        self._recent_ma20_sub2x_dip = False
        self._ma20_sieve_active = False
        self._norm_outburst_prev = 0.0
        self._cube_distortion_prev = 0.0
        self._log2_vol_w24 = 0.0
        self._tail10_rate_w48 = 0.0
        self._hot_posterior_p = 0.4887
        self._dyadic_levels_active = []
        self._dyadic_tier = "NONE"
        self._square_state = "x0"

    def record_x12_outcome(self, won: bool) -> None:
        """Record settled X12 outcome so dynamic m controller can step M up defensively after stops."""
        self._recent_x12_outcomes.append(1 if won else 0)
        if not won:
            self._x12_stop_cooldown = max(self._x12_stop_cooldown, 25)

    def _detect_dyadic_acd(self) -> Tuple[List[int], str]:
        win4 = list(self._recent_4)
        if len(win4) < 3:
            return [], "NONE"
        n_w = len(win4)
        matched: List[int] = []
        for peak, shoulder in DYADIC_LEVELS:
            found = False
            for i_a in range(1, n_w - 1):
                if win4[i_a] < peak:
                    continue
                if any(win4[i_c] >= shoulder for i_c in range(0, i_a)) and any(
                    win4[i_d] >= shoulder for i_d in range(i_a + 1, n_w)
                ):
                    found = True
                    break
            if found:
                matched.append(peak)
        if not matched:
            return [], "NONE"
        return matched, dyadic_tier_for_peak(max(matched))

    def _classify_with_square(self, dc_status: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
        dc = dc_status if dc_status is not None else self._last_deep_cold_status
        dc_warn = str((dc or {}).get("warning_level", "NONE") or "NONE")
        dc_cg = bool((dc or {}).get("continuity_guard_active", False))

        if self._continuity_guard_active or dc_cg or self._warm_start_rounds < self.warm_start_target:
            return STATE_CONTINUITY_GUARD, "x0"

        if dc_warn in ("ELEVATED_12PLUS", "EXTREME_15PLUS", "CEILING_BREAK_RISK"):
            return STATE_DESCENT, "x0"

        hit_w12, hit_w24 = self._window_hit_rates()
        if self._cur_cold_prev >= 6 or (hit_w24 < 0.44 and self._ema_slope_prev < -0.05):
            return STATE_DESCENT, "x0"

        if (
            hit_w12 >= self.xp_thresh
            or self._ema_slope_prev > 0.35
            or self._cube_distortion_prev > self.cube_distortion_max
        ):
            return STATE_XP_PEAK, "xp"

        tier_allowed = any(dyadic_tier_for_peak(p) in self.dyadic_active_tiers for p in self._dyadic_levels_active)
        climb_core = hit_w24 >= self.min_climb_hit_w24 and self._ema_slope_prev > -0.05
        sieve_breakout = (
            self._ma20_sieve_active
            and (tier_allowed or self._norm_outburst_prev > -0.5)
            and hit_w24 >= 0.42
        )
        if climb_core:
            if hit_w24 >= 0.56 and self._ema_slope_prev > 0.08 and self._norm_outburst_prev > 0.0:
                return STATE_X1_X2, "x3"
            return STATE_X1_X2, "x2"
        if sieve_breakout:
            return STATE_X1_X2, "x1"

        return STATE_BASELINE, "x0"

    def _classify_unlocked(self, dc_status: Optional[Dict[str, Any]] = None) -> str:
        reg, sq = self._classify_with_square(dc_status)
        self._square_state = sq
        return reg

    def _window_hit_rates(self) -> Tuple[float, float]:
        n24 = len(self._wins_24)
        if n24 == 0:
            return 0.0, 0.0
        w24 = sum(self._wins_24) / float(n24)
        tail12 = list(self._wins_24)[-12:]
        w12 = sum(tail12) / float(len(tail12))
        return w12, w24

    def observe(
        self,
        crash: float,
        round_idx: int,
        ts_epoch: Optional[float] = None,
        gap_sec: Optional[float] = None,
        deep_cold_status: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Update strictly causal indicators after round `round_idx` settles."""
        try:
            c_val = float(crash)
        except (TypeError, ValueError):
            return self.get_state()
        if not math.isfinite(c_val) or c_val <= 0.0:
            return self.get_state()

        r_idx = int(round_idx)
        if r_idx <= self._last_round_idx:
            if deep_cold_status is not None:
                self._last_deep_cold_status = dict(deep_cold_status)
                self._regime_state = self._classify_unlocked(self._last_deep_cold_status)
            return self.get_state()

        dt_sec = 0.0
        if gap_sec is not None and math.isfinite(float(gap_sec)):
            dt_sec = max(0.0, float(gap_sec))
        elif ts_epoch is not None and self._last_ts_epoch is not None:
            dt_sec = max(0.0, float(ts_epoch) - self._last_ts_epoch)
        elif self._last_round_idx > 0:
            dt_sec = 5.0 * float(r_idx - self._last_round_idx)

        is_gap_break = (
            (dt_sec > self.gap_censor_sec)
            or (self._last_round_idx > 0 and (r_idx - self._last_round_idx) > 1)
        )
        if is_gap_break:
            self._clear_causal_buffers_on_gap()
            self._continuity_guard_active = True
            self._warm_start_rounds = 1
            self._gap_breaks_seen += 1
        else:
            self._warm_start_rounds += 1
            if self._continuity_guard_active and self._warm_start_rounds >= self.warm_start_target:
                self._continuity_guard_active = False

        hit = 1 if c_val >= 2.0 else 0
        self._cur_cold_prev = 0 if hit else (self._cur_cold_prev + 1)
        self._wins_24.append(hit)
        self._wins_48.append(hit)
        self._tail10_48.append(1 if c_val >= 10.0 else 0)
        if self._x12_stop_cooldown > 0:
            self._x12_stop_cooldown -= 1

        y_log2 = math.log2(max(1.0, c_val))
        self._log2_24.append(y_log2)
        if len(self._log2_24) >= 4:
            self._log2_vol_w24 = float(statistics.stdev(self._log2_24))
        else:
            self._log2_vol_w24 = 0.0
        self._tail10_rate_w48 = (
            sum(self._tail10_48) / float(len(self._tail10_48))
            if self._tail10_48
            else 0.0
        )
        # Empirical Bayes Beta-Binomial posterior shrunk toward PF baseline p=0.4887 (prior_n=120)
        prior_n = 120.0
        prior_alpha = prior_n * 0.4887
        self._hot_posterior_p = (sum(self._wins_48) + prior_alpha) / (float(len(self._wins_48)) + prior_n)

        if self._ema_fast is None or self._ema_slow is None:
            self._ema_fast = y_log2
            self._ema_slow = y_log2
        else:
            self._ema_fast = self._alpha_fast * y_log2 + (1.0 - self._alpha_fast) * self._ema_fast
            self._ema_slow = self._alpha_slow * y_log2 + (1.0 - self._alpha_slow) * self._ema_slow
        self._ema_slope_prev = float(self._ema_fast - self._ema_slow)

        # Strictly causal W=48 rolling median/MAD outburst normalization + cube-distortion monitor
        if len(self._log2_48) >= 6:
            med_48 = statistics.median(self._log2_48)
            mad_48 = statistics.median([abs(v - med_48) for v in self._log2_48])
            sigma_48 = max(0.50, 1.4826 * mad_48)
            z_prev = max(-3.0, min(3.0, (y_log2 - med_48) / sigma_48))
        else:
            z_prev = 0.0
        self._norm_outburst_prev = float(z_prev)
        spike_energy = (max(0.0, y_log2 - 2.0) ** 3) / 12.0
        self._cube_energy_12.append((abs(z_prev) / 3.0) ** 3 + spike_energy)
        self._cube_distortion_prev = sum(self._cube_energy_12) / float(len(self._cube_energy_12))

        self._log2_48.append(y_log2)
        self._crashes_20.append(c_val)
        self._log2_20.append(y_log2)
        self._recent_4.append(c_val)

        # MA(20) Sub-2x Dip Sieve + 100x plateau artifact filtering
        self._ma20_raw_prev = sum(self._crashes_20) / float(len(self._crashes_20))
        self._ma20_log2_prev = sum(self._log2_20) / float(len(self._log2_20))
        self._ma20_raw_hist.append(self._ma20_raw_prev)
        self._ma20_log2_hist.append(self._ma20_log2_prev)
        if len(self._ma20_log2_hist) >= 2:
            self._ma20_slope_prev = float(self._ma20_log2_hist[-1] - self._ma20_log2_hist[-2])
        else:
            self._ma20_slope_prev = 0.0

        log2_dip_thr = math.log2(max(1.01, self.ma20_dip_threshold))
        self._ma20_plateau_filtered = (
            len(self._crashes_20) >= 10
            and self._ma20_raw_prev > self.ma20_dip_threshold
            and self._ma20_log2_prev <= (log2_dip_thr + 0.05)
        )
        if len(self._crashes_20) >= 10:
            look_n = min(len(self._ma20_raw_hist), self.ma20_lookback_rounds)
            raw_tail = list(self._ma20_raw_hist)[-look_n:]
            log_tail = list(self._ma20_log2_hist)[-look_n:]
            self._recent_ma20_sub2x_dip = any(v <= self.ma20_dip_threshold for v in raw_tail) or any(
                lv <= log2_dip_thr for lv in log_tail
            )
            hook_up = len(self._ma20_log2_hist) >= 2 and (
                self._ma20_log2_hist[-1] > self._ma20_log2_hist[-2]
                or self._ma20_raw_hist[-1] > self._ma20_raw_hist[-2]
            )
            self._ma20_sieve_active = bool(
                self.ma20_sieve_enabled and self._recent_ma20_sub2x_dip and hook_up
            )
        else:
            self._recent_ma20_sub2x_dip = False
            self._ma20_sieve_active = False

        # Dyadic ACD [2..1024] detection over [t-4..t-1]
        self._dyadic_levels_active, self._dyadic_tier = self._detect_dyadic_acd()

        self._last_round_idx = r_idx
        if ts_epoch is not None:
            self._last_ts_epoch = float(ts_epoch)
        if deep_cold_status is not None:
            self._last_deep_cold_status = dict(deep_cold_status)

        self._regime_state = self._classify_unlocked(self._last_deep_cold_status)
        return self.get_state()

    def _resolve_dynamic_x12_m(self, rolling_24h_dd_kes: float = 0.0) -> int:
        """
        State-dependent causal selection of recovery depth `m_eff` in `[dynamic_m_min, dynamic_m_max]`.
        Steps `m` UP when log2 volatility, cold streak pressure, rolling 24h DD, or recent stops
        elevate (reducing stop-out hazard), and allows compact `dynamic_m_min` only under calm/warm states.
        """
        if not self.dynamic_m_enabled:
            return self.x12_m
        m_lo = self.dynamic_m_min
        m_hi = self.dynamic_m_max
        m_cur = max(m_lo, min(m_hi, self.x12_m))
        _, w24 = self._window_hit_rates()
        dd_ratio = max(0.0, float(rolling_24h_dd_kes)) / max(1.0, self.max_24h_dd_cap_kes)

        bump = 0
        if self._x12_stop_cooldown > 0 or dd_ratio >= 0.40 or self._log2_vol_w24 > 1.50 or self._cur_cold_prev >= 5:
            bump += 2
        elif self._log2_vol_w24 > 1.25 or w24 < 0.485 or self._cur_cold_prev >= 4 or dd_ratio >= 0.22:
            bump += 1
        elif w24 >= 0.56 and self._ema_slope_prev > 0.03 and self._cube_distortion_prev <= 1.8 and dd_ratio < 0.15:
            bump = 0

        return max(m_lo, min(m_hi, m_cur + bump))

    def evaluate_x12_contract(
        self,
        riskable_equity: float,
        max_daily_loss: Optional[float] = None,
        scale_mode: Optional[str] = None,
        cartridge_budget_kes: Optional[float] = None,
        deep_cold_status: Optional[Dict[str, Any]] = None,
        rolling_24h_dd_kes: float = 0.0,
        rolling_24h_brake_active: bool = False,
    ) -> TriangleACDContract:
        """
        Determine whether an `X12` climb contract may be locked upfront for upcoming round.
        """
        state = self._classify_unlocked(deep_cold_status)
        self._regime_state = state

        if self.require_fdr_edge_gate and not self.fdr_edge_passed:
            return TriangleACDContract(
                should_upscale=False,
                regime_state=state,
                T=self.base_T,
                M=self.base_M,
                unit=self.base_u,
                locked_cap_kes=round(self.base_u * ((2 ** self.base_M) - 1), 2),
                reason="BLOCKED_BY_FDR_STATISTICAL_GATE(q>=0.05)",
            )

        if state != STATE_X1_X2:
            return TriangleACDContract(
                should_upscale=False,
                regime_state=state,
                T=self.base_T,
                M=self.base_M,
                unit=self.base_u,
                locked_cap_kes=round(self.base_u * ((2 ** self.base_M) - 1), 2),
                reason=f"BLOCKED_BY_REGIME({state})",
            )

        if self._cur_cold_prev < self.x12_eff_t:
            return TriangleACDContract(
                should_upscale=False,
                regime_state=state,
                T=self.base_T,
                M=self.base_M,
                unit=self.base_u,
                locked_cap_kes=round(self.base_u * ((2 ** self.base_M) - 1), 2),
                reason=f"STREAK_BELOW_X12_EFF_T({self._cur_cold_prev} < {self.x12_eff_t})",
            )

        if self.dynamic_m_enabled:
            if rolling_24h_brake_active or float(rolling_24h_dd_kes) >= 0.75 * self.max_24h_dd_cap_kes:
                return TriangleACDContract(
                    should_upscale=False,
                    regime_state=state,
                    T=self.base_T,
                    M=self.base_M,
                    unit=self.base_u,
                    locked_cap_kes=round(self.base_u * ((2 ** self.base_M) - 1), 2),
                    reason=f"BLOCKED_BY_24H_DD_BUDGET(dd_24h={rolling_24h_dd_kes:.0f}, brake={rolling_24h_brake_active})",
                )

        sm = str(scale_mode or self.x12_scale_mode).strip().lower()
        cart_cap = float(cartridge_budget_kes if cartridge_budget_kes is not None else self.x12_cartridge_kes)
        if cart_cap <= 0.0:
            return TriangleACDContract(
                should_upscale=False,
                regime_state=state,
                T=self.base_T,
                M=self.base_M,
                unit=self.base_u,
                locked_cap_kes=0.0,
                reason="ZERO_X12_CARTRIDGE_BUDGET",
            )

        eff_m = self._resolve_dynamic_x12_m(rolling_24h_dd_kes=rolling_24h_dd_kes)
        limits = [max(0.0, float(riskable_equity or 0.0)), cart_cap]
        if max_daily_loss is not None and abs(float(max_daily_loss)) > 0.0:
            limits.append(abs(float(max_daily_loss)))

        soft_throttle = 1.0
        if self.dynamic_m_enabled or sm == "headroom_adaptive":
            dd_headroom = max(0.0, self.max_24h_dd_cap_kes - max(0.0, float(rolling_24h_dd_kes)))
            limits.append(dd_headroom)
            if float(rolling_24h_dd_kes) >= 0.40 * self.max_24h_dd_cap_kes:
                soft_throttle = 0.50

        eff_cap = min(limits)

        ladder_1u = float((2 ** eff_m) - 1)
        max_aff_unit = math.floor(eff_cap / ladder_1u) if eff_cap >= ladder_1u else 0.0
        # Anchor-depth cap prevents unit explosion when m tightens (never > floor(risk_budget / (2^7 - 1)))
        anchor_m = max(7, eff_m)
        anchor_u_cap = math.floor(min(self.adaptive_cycle_risk_kes, cart_cap) / float((2 ** anchor_m) - 1))

        if sm == "capped_3x":
            target_u = math.floor(self.base_u * 3.0 * soft_throttle)
        elif sm == "capped_15x":
            target_u = math.floor(self.base_u * 15.0 * soft_throttle)
        elif sm == "capped_20x":
            target_u = math.floor(self.base_u * 20.0 * soft_throttle)
        elif sm == "headroom_adaptive":
            risk_target = min(eff_cap, self.adaptive_cycle_risk_kes * soft_throttle)
            raw_u = math.floor(risk_target / ladder_1u) if risk_target >= ladder_1u else 0.0
            target_u = min(raw_u, max(self.base_u, anchor_u_cap))
        else:  # "cartridge_max"
            target_u = max_aff_unit

        chosen_u = float(max(0.0, math.floor(min(target_u, max_aff_unit))))
        if chosen_u < self.base_u:
            return TriangleACDContract(
                should_upscale=False,
                regime_state=state,
                T=self.base_T,
                M=self.base_M,
                unit=self.base_u,
                locked_cap_kes=round(eff_cap, 2),
                reason=f"INSUFFICIENT_X12_SOLVENCY(eff_cap={eff_cap:.2f} < min={self.base_u * ladder_1u:.2f})",
            )

        ok, cost, cap_lim, msg = validate_cartridge_contract(
            unit=chosen_u,
            M=eff_m,
            cartridge_budget_kes=cart_cap,
            riskable_balance=riskable_equity,
            max_daily_loss=max_daily_loss,
        )
        if not ok:
            return TriangleACDContract(
                should_upscale=False,
                regime_state=state,
                T=self.base_T,
                M=self.base_M,
                unit=self.base_u,
                locked_cap_kes=round(cap_lim, 2),
                reason=msg,
            )

        return TriangleACDContract(
            should_upscale=True,
            regime_state=STATE_X1_X2,
            T=self.x12_eff_t,
            M=eff_m,
            unit=chosen_u,
            locked_cap_kes=round(cost, 2),
            reason=f"LOCKED_X12({sm}, u={chosen_u:.0f}, M={eff_m}, cap={cost:.0f})",
        )

    def should_exit_open_x12(self, deep_cold_status: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
        """
        Evaluate whether an ALREADY OPEN `X12` sequence must be aborted early before the
        next step due to `CONTINUITY_GUARD`, `descent_policy == 'exit_on_descent'`, or
        `xp_early_exit == True` on `STATE_XP_PEAK`.
        """
        state = self._classify_unlocked(deep_cold_status)
        if state == STATE_CONTINUITY_GUARD:
            return True, "CONTINUITY_GUARD_DEESCALATE"
        if state == STATE_DESCENT and self.descent_policy == "exit_on_descent":
            return True, "DESCENT_POLICY_EXIT_ON_DESCENT"
        if state == STATE_XP_PEAK and self.xp_early_exit:
            return True, "XP_EARLY_EXIT_ON_PEAK"
        return False, "CONTINUE_LOCKED_CONTRACT"

    def get_state(self) -> Dict[str, Any]:
        w12, w24 = self._window_hit_rates()
        w48 = (sum(self._wins_48) / float(len(self._wins_48))) if self._wins_48 else 0.0
        return {
            "regime_state": self._regime_state,
            "square_state": self._square_state,
            "cur_cold_prev": self._cur_cold_prev,
            "hit_w12": round(w12, 4),
            "hit_w24": round(w24, 4),
            "hit_w48": round(w48, 4),
            "ema_slope_prev": round(self._ema_slope_prev, 4),
            "ma20_raw_prev": round(self._ma20_raw_prev, 4),
            "ma20_log2_prev": round(self._ma20_log2_prev, 4),
            "ma20_slope_prev": round(self._ma20_slope_prev, 4),
            "ma20_plateau_filtered": self._ma20_plateau_filtered,
            "recent_ma20_sub2x_dip": self._recent_ma20_sub2x_dip,
            "ma20_sieve_active": self._ma20_sieve_active,
            "norm_outburst_prev": round(self._norm_outburst_prev, 4),
            "cube_distortion_prev": round(self._cube_distortion_prev, 4),
            "log2_vol_w24": round(self._log2_vol_w24, 4),
            "tail10_rate_w48": round(self._tail10_rate_w48, 4),
            "hot_posterior_p": round(self._hot_posterior_p, 5),
            "dyadic_levels_active": list(self._dyadic_levels_active),
            "dyadic_tier": self._dyadic_tier,
            "continuity_guard_active": self._continuity_guard_active,
            "warm_start_rounds": self._warm_start_rounds,
            "gap_breaks_seen": self._gap_breaks_seen,
            "x12_eff_t": self.x12_eff_t,
            "x12_m": self.x12_m,
            "recommended_x12_m": self._resolve_dynamic_x12_m(),
            "dynamic_m_enabled": self.dynamic_m_enabled,
            "x12_scale_mode": self.x12_scale_mode,
            "x12_cartridge_kes": self.x12_cartridge_kes,
            "descent_policy": self.descent_policy,
            "xp_early_exit": self.xp_early_exit,
        }


# =============================================================================
# Causal Calibration Diagnostics & Moving Block Bootstrap Inference
# =============================================================================
def compute_calibration_diagnostics(
    preds_and_obs: Sequence[Tuple[float, float]],
    climatology_p: float = 0.4887,
    n_bins: int = 10,
) -> Dict[str, Any]:
    """
    Compute out-of-sample probabilistic calibration metrics without lookahead:
      - Brier score & Brier Skill Score (BSS vs constant climatology)
      - Bernoulli Log-Loss & Log-Loss Skill Score
      - Expected Calibration Error (ECE) & 10-bin reliability table
    """
    n = len(preds_and_obs)
    p_clim = max(1e-6, min(1.0 - 1e-6, float(climatology_p)))
    if n <= 0:
        b_c = p_clim * (1.0 - p_clim)
        ll_c = -(p_clim * math.log(p_clim) + (1.0 - p_clim) * math.log(1.0 - p_clim))
        return {
            "n": 0,
            "empirical_p": round(p_clim, 5),
            "climatology_p": round(p_clim, 5),
            "brier_score": round(b_c, 6),
            "brier_climatology": round(b_c, 6),
            "brier_skill_score": 0.0,
            "log_loss": round(ll_c, 6),
            "log_loss_climatology": round(ll_c, 6),
            "log_loss_skill": 0.0,
            "ece": 0.0,
            "reliability_table": [],
        }

    brier_sum = 0.0
    brier_clim_sum = 0.0
    ll_sum = 0.0
    ll_clim_sum = 0.0
    y_sum = 0.0
    bins_n = [0] * n_bins
    bins_p = [0.0] * n_bins
    bins_y = [0.0] * n_bins

    for raw_p, raw_y in preds_and_obs:
        p = max(1e-6, min(1.0 - 1e-6, float(raw_p)))
        y = 1.0 if float(raw_y) >= 0.5 else 0.0
        y_sum += y
        brier_sum += (p - y) ** 2
        brier_clim_sum += (p_clim - y) ** 2
        ll_sum += -(y * math.log(p) + (1.0 - y) * math.log(1.0 - p))
        ll_clim_sum += -(y * math.log(p_clim) + (1.0 - y) * math.log(1.0 - p_clim))
        b_idx = min(n_bins - 1, max(0, int(p * n_bins)))
        bins_n[b_idx] += 1
        bins_p[b_idx] += p
        bins_y[b_idx] += y

    brier = brier_sum / float(n)
    brier_c = brier_clim_sum / float(n)
    ll = ll_sum / float(n)
    ll_c = ll_clim_sum / float(n)
    bss = (1.0 - (brier / brier_c)) if brier_c > 1e-12 else 0.0
    ll_skill = (1.0 - (ll / ll_c)) if ll_c > 1e-12 else 0.0

    rel_table: List[Dict[str, Any]] = []
    ece = 0.0
    for i in range(n_bins):
        cnt = bins_n[i]
        lo = round(i / float(n_bins), 2)
        hi = round((i + 1) / float(n_bins), 2)
        if cnt > 0:
            mp = bins_p[i] / float(cnt)
            my = bins_y[i] / float(cnt)
            gap = abs(mp - my)
            ece += (cnt / float(n)) * gap
        else:
            mp = 0.0
            my = 0.0
            gap = 0.0
        rel_table.append({
            "bin": f"[{lo:.1f},{hi:.1f}{']' if i == n_bins - 1 else ')'}",
            "n": cnt,
            "mean_pred": round(mp, 5),
            "empirical_freq": round(my, 5),
            "abs_gap": round(gap, 5),
        })

    return {
        "n": n,
        "empirical_p": round(y_sum / float(n), 5),
        "climatology_p": round(p_clim, 5),
        "brier_score": round(brier, 6),
        "brier_climatology": round(brier_c, 6),
        "brier_skill_score": round(bss, 6),
        "log_loss": round(ll, 6),
        "log_loss_climatology": round(ll_c, 6),
        "log_loss_skill": round(ll_skill, 6),
        "ece": round(ece, 6),
        "reliability_table": rel_table,
    }


def moving_block_bootstrap_test(
    series_a: Sequence[float],
    series_b: Sequence[float],
    block_len: int = 50,
    n_boot: int = 250,
    seed: int = 20261215,
) -> Dict[str, Any]:
    """
    Deterministic paired Moving Block Bootstrap test comparing strategy A vs B
    on per-round PnL increments (preserving serial autocorrelation up to block_len).
    Uses centered null bootstrap resampling for an empirical two-sided p-value.
    """
    n = min(len(series_a), len(series_b))
    blk = max(1, int(block_len))
    boots = max(50, int(n_boot))
    if n < 2:
        return {
            "n": n,
            "block_len": blk,
            "n_boot": boots,
            "observed_mean_diff_per_round": 0.0,
            "observed_total_diff_kes": 0.0,
            "se_mean_diff": 0.0,
            "ci_95_mean_diff": [0.0, 0.0],
            "p_value": 1.0,
        }

    diffs = [float(series_a[i]) - float(series_b[i]) for i in range(n)]
    obs_total = sum(diffs)
    obs_mean = obs_total / float(n)
    if all(abs(d) <= 1e-12 for d in diffs):
        return {
            "n": n,
            "block_len": blk,
            "n_boot": boots,
            "observed_mean_diff_per_round": 0.0,
            "observed_total_diff_kes": 0.0,
            "se_mean_diff": 0.0,
            "ci_95_mean_diff": [0.0, 0.0],
            "p_value": 1.0,
        }

    eff_blk = min(blk, n)
    # Prefix sums allow O(n / block_len) per bootstrap replicate instead of O(n)
    pref = [0.0] * (n + 1)
    for i, d in enumerate(diffs):
        pref[i + 1] = pref[i] + d

    max_start = n - eff_blk
    n_blocks = max(1, (n + eff_blk - 1) // eff_blk)
    rng = random.Random(seed)

    boot_means: List[float] = []
    extreme = 0
    for _ in range(boots):
        s_val = 0.0
        taken = 0
        for _ in range(n_blocks):
            st = rng.randint(0, max_start) if max_start > 0 else 0
            take = min(eff_blk, n - taken)
            s_val += pref[st + take] - pref[st]
            taken += take
            if taken >= n:
                break
        bm = s_val / float(n)
        boot_means.append(bm)
        # Centered null test: |bm - obs_mean| >= |obs_mean|
        if abs(bm - obs_mean) >= abs(obs_mean) - 1e-12:
            extreme += 1

    boot_sorted = sorted(boot_means)
    lo_idx = max(0, min(boots - 1, int(math.floor(0.025 * (boots - 1)))))
    hi_idx = max(0, min(boots - 1, int(math.ceil(0.975 * (boots - 1)))))
    se = statistics.pstdev(boot_means) if len(boot_means) > 1 else 0.0
    p_val = (extreme + 1.0) / float(boots + 1.0)

    return {
        "n": n,
        "block_len": eff_blk,
        "n_boot": boots,
        "observed_mean_diff_per_round": round(obs_mean, 6),
        "observed_total_diff_kes": round(obs_total, 2),
        "se_mean_diff": round(se, 6),
        "ci_95_mean_diff": [round(boot_sorted[lo_idx], 6), round(boot_sorted[hi_idx], 6)],
        "p_value": round(p_val, 5),
    }


def _fit_and_predict_causal_fold(
    train_records: Sequence[Dict[str, Any]],
    test_records: Sequence[Dict[str, Any]],
    gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
) -> Tuple[float, Dict[str, float], bool, List[Tuple[float, float]]]:
    """
    Fit strictly causal train-fold priors (Empirical-Bayes state probs + BH-FDR edge check)
    and generate out-of-sample causal round-level `(p_pred, y_obs)` predictions on `test_records`.
    """
    p_clim, p_by_state = _estimate_train_state_probs(train_records, gap_censor_sec=gap_censor_sec)

    # Check if any causal Triangle/Dyadic/MA20 pattern achieves BH-FDR q < 0.05 inside train_records
    fdr_edge = False
    if len(train_records) >= 200:
        train_mine = mine_dyadic_acd_and_sieve_patterns(train_records, gap_censor_sec=gap_censor_sec)
        fdr_edge = len(train_mine.get("significant_patterns_fdr_05", [])) > 0

    acd = TriangleACDController(gap_censor_sec=gap_censor_sec)
    radar = DeepColdRadar(gap_censor_sec=gap_censor_sec)
    pred_obs: List[Tuple[float, float]] = []
    prev_ts: Optional[float] = None

    for i, rec in enumerate(test_records):
        c_val = float(rec["crash_multiplier"])
        r_num = int(rec.get("round_idx") or (i + 1))
        ts_ep = rec.get("ts_epoch")
        gap_sec = (float(ts_ep) - prev_ts) if (ts_ep is not None and prev_ts is not None) else 5.0
        st = acd.get_state()
        if not bool(st["continuity_guard_active"]) and int(st["warm_start_rounds"]) >= acd.warm_start_target:
            reg = str(st["regime_state"])
            p_st = float(p_by_state.get(reg, p_clim))
            p_eb = float(st.get("hot_posterior_p", p_clim))
            # 50/50 regularized blend of train-fold EB state probability & online causal Beta-Binomial posterior
            p_pred = max(0.05, min(0.95, 0.5 * p_st + 0.5 * p_eb))
            pred_obs.append((p_pred, 1.0 if c_val >= 2.0 else 0.0))

        dc = radar.observe(c_val, r_num, ts_epoch=ts_ep, gap_sec=gap_sec)
        acd.observe(c_val, r_num, ts_epoch=ts_ep, gap_sec=gap_sec, deep_cold_status=dc)
        if ts_ep is not None:
            prev_ts = float(ts_ep)

    return p_clim, p_by_state, fdr_edge, pred_obs


# =============================================================================
# 5-Fold Purged Walk-Forward Simulation (Arm 1 Defensive vs Arm 2 / Arm 3 ACD)
# =============================================================================
def _simulate_arm_on_fold(
    records: Sequence[Dict[str, Any]],
    initial_principal: float = 80000.0,
    base_T: int = 5,
    base_M: int = 15,
    base_u: float = 2.0,
    acd_enabled: bool = False,
    x12_eff_t: int = 3,
    x12_m: int = 7,
    x12_scale_mode: str = "capped_15x",
    x12_cartridge_kes: float = 14466.0,
    xp_thresh: float = 0.75,
    descent_policy: str = "let_finish",
    xp_early_exit: bool = False,
    gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
    ma20_sieve_enabled: bool = True,
    ma20_dip_threshold: float = 2.0,
    ma20_lookback_rounds: int = 5,
    dyadic_active_tiers: Sequence[str] = ("LOW_2_16", "MID_32_128"),
    cube_distortion_max: float = 2.5,
    dynamic_m_enabled: bool = False,
    dynamic_m_min: int = 7,
    dynamic_m_max: int = 10,
    require_fdr_edge_gate: bool = False,
    fdr_edge_passed: bool = False,
    max_24h_dd_cap_kes: float = 8192.0,
    adaptive_cycle_risk_kes: float = 5100.0,
    shadow_logger: Optional[ShadowEventLogger] = None,
    shadow_window_cutoff_ts: Optional[float] = None,
    p_train_climatology: float = 0.485,
    p_train_by_state: Optional[Dict[str, float]] = None,
    return_series: bool = False,
) -> Dict[str, Any]:
    """
    Strictly causal walk-forward simulator for:
      - `Arm 1` (`acd_enabled=False`): T=5, M=15, base_u=2.0 + DeepColdRadar + CONTINUITY_GUARD
      - `Arm 2` (`acd_enabled=True, dynamic_m_enabled=False`): Static-m Triangle ACD
      - `Arm 3` (`acd_enabled=True, dynamic_m_enabled=True`): State-dependent, FDR/DD-budgeted dynamic-m ACD
    """
    bal = float(initial_principal)
    eff_mdl = float(initial_principal)
    m15_runway = base_u * float((2 ** base_M) - 1)
    ledger = CapitalProtectionLedger(
        initial_principal=initial_principal,
        shield_enabled=True,
        shield_trigger_mult=2.0,
        retention_enabled=True,
        retain_fraction=0.75,
        window_sec=86400.0,
        shield_tiers_enabled=True,
        min_working_runway_kes=m15_runway if initial_principal >= m15_runway else 0.0,
        promote_expired_to_permanent=True,
        require_positive_session_pnl=True,
        p2_promoted=False,
    )
    radar = DeepColdRadar(min_alert_depth=12, initial_obs_max_cold=15, gap_censor_sec=gap_censor_sec)
    acd = TriangleACDController(
        base_T=base_T,
        base_M=base_M,
        base_u=base_u,
        x12_eff_t=x12_eff_t,
        x12_m=x12_m,
        x12_scale_mode=x12_scale_mode,
        x12_cartridge_kes=x12_cartridge_kes,
        xp_thresh=xp_thresh,
        descent_policy=descent_policy,
        xp_early_exit=xp_early_exit,
        gap_censor_sec=gap_censor_sec,
        ma20_sieve_enabled=ma20_sieve_enabled,
        ma20_dip_threshold=ma20_dip_threshold,
        ma20_lookback_rounds=ma20_lookback_rounds,
        dyadic_active_tiers=dyadic_active_tiers,
        cube_distortion_max=cube_distortion_max,
        dynamic_m_enabled=dynamic_m_enabled,
        dynamic_m_min=dynamic_m_min,
        dynamic_m_max=dynamic_m_max,
        require_fdr_edge_gate=require_fdr_edge_gate,
        fdr_edge_passed=fdr_edge_passed,
        max_24h_dd_cap_kes=max_24h_dd_cap_kes,
        adaptive_cycle_risk_kes=adaptive_cycle_risk_kes,
    ) if acd_enabled else None

    seq_active = False
    seq_is_x12 = False
    seq_step = 0
    seq_M = base_M
    seq_T = base_T
    seq_unit = base_u
    seq_spent = 0.0
    seq_locked_cap = base_u * float((2 ** base_M) - 1)
    seq_regime = STATE_BASELINE
    streak = 0
    session_pnl = 0.0

    peak_eq = bal
    max_dd = 0.0
    cur_24h_dd = 0.0
    max_24h_dd = 0.0
    eq_24h_max_q: Deque[Tuple[float, float]] = deque()
    ts_cursor = 0.0
    total_wagered = 0.0
    cycles_completed = 0
    cycles_won = 0
    net_loss_wins = 0
    ceiling_breaks = 0
    stop_loss_overshoot_kes = 0.0
    deficit_skims = 0
    brake_triggers = 0
    shield_emissions = 0

    x12_opens = 0
    x12_wins = 0
    x12_stops = 0
    x12_win_ks: List[int] = []
    all_win_ks: List[int] = []
    x12_step1_bets = 0
    x12_step1_wins = 0
    all_step1_bets = 0
    all_step1_wins = 0
    brier_model_sq: List[float] = []
    brier_clim_sq: List[float] = []
    step1_pred_obs: List[Tuple[float, float]] = []
    round_pnls: List[float] = []
    x12_m_dist: Dict[str, int] = {}

    active_sec_total = 0.0
    prev_ts: Optional[float] = None
    prev_r_idx: Optional[int] = None

    def _in_72h(ts_v: Optional[float]) -> bool:
        if shadow_window_cutoff_ts is None or ts_v is None:
            return True
        return float(ts_v) >= float(shadow_window_cutoff_ts) - 1e-6

    def _close(won: bool, gross: float, spent: float, r_num: int, ts_v: Optional[float], reason_str: str) -> None:
        nonlocal seq_active, seq_is_x12, seq_step, seq_spent, seq_unit, seq_M, seq_T
        nonlocal cycles_completed, cycles_won, net_loss_wins, deficit_skims, shield_emissions
        nonlocal x12_wins, x12_stops

        s_res = ledger.record_cycle_settlement(
            gross_win_payout=gross,
            cum_seq_spent=spent,
            ts_epoch=ts_v,
            enforce_pure_surplus_split=True,
            cumulative_session_pnl=session_pnl,
        )
        net_p = float(s_res.get("net_cycle_pnl", gross - spent))
        skim = float(s_res.get("vault_added", 0.0) or 0.0) + float(s_res.get("p2_gen_added", 0.0) or 0.0)
        if skim > 0.0 and (net_p <= 0.0 or session_pnl <= 0.0):
            deficit_skims += 1
        ledger.format_shield_ledger_line(round_idx=r_num, snap=s_res, current_balance=bal)
        shield_emissions += 1
        cycles_completed += 1

        if won:
            cycles_won += 1
            k_used = seq_step + 1
            all_win_ks.append(k_used)
            if seq_is_x12:
                x12_wins += 1
                x12_win_ks.append(k_used)
            if net_p <= 0.0:
                net_loss_wins += 1
        else:
            if seq_is_x12:
                x12_stops += 1

        if seq_is_x12 and acd is not None:
            acd.record_x12_outcome(won)

        if seq_is_x12 and shadow_logger is not None:
            st_snap = acd.get_state() if acd is not None else {}
            shadow_logger.log_event(
                "x12_close",
                payload={
                    "won": won,
                    "steps_taken": (seq_step + 1) if won else seq_step,
                    "cum_seq_spent_kes": round(spent, 2),
                    "gross_payout_kes": round(gross, 2),
                    "net_cycle_pnl_kes": round(net_p, 2),
                    "reason": reason_str,
                    "dyadic_tier": st_snap.get("dyadic_tier", "NONE"),
                    "ma20_raw_prev": st_snap.get("ma20_raw_prev", 0.0),
                    "ma20_sieve_active": bool(st_snap.get("ma20_sieve_active", False)),
                    "square_state": st_snap.get("square_state", "x0"),
                    "cube_distortion_prev": st_snap.get("cube_distortion_prev", 0.0),
                },
                ts_epoch=ts_v,
                round_idx=r_num,
                within_72h_window=_in_72h(ts_v),
            )

        seq_active = False
        seq_is_x12 = False
        seq_step = 0
        seq_spent = 0.0
        seq_unit = base_u
        seq_M = base_M
        seq_T = base_T

    for idx_i, rec in enumerate(records):
        bal_before = bal
        c = float(rec["crash_multiplier"])
        r_num = int(rec.get("round_idx") or (idx_i + 1))
        ts_ep = rec.get("ts_epoch")
        gap_sec = (float(ts_ep) - prev_ts) if (ts_ep is not None and prev_ts is not None) else 5.0
        ts_cursor = float(ts_ep) if ts_ep is not None else (ts_cursor + max(1.0, gap_sec))
        dr = (r_num - prev_r_idx) if prev_r_idx is not None else 1
        is_gap = (gap_sec > gap_censor_sec) or (dr > 1)
        if is_gap:
            streak = 0
        else:
            active_sec_total += max(1.0, gap_sec)

        dc_st = radar.get_status()
        riskable, prot_snap = ledger.get_riskable_balance(bal)
        brake_active = bool(prot_snap.get("rolling_24h_drawdown_brake_active", False))
        if brake_active:
            brake_triggers += 1

        acd_st = acd.get_state() if acd is not None else {
            "regime_state": STATE_BASELINE,
            "dyadic_tier": "NONE",
            "ma20_raw_prev": 0.0,
            "ma20_sieve_active": False,
            "square_state": "x0",
            "cube_distortion_prev": 0.0,
        }
        cur_regime = str(acd_st.get("regime_state", STATE_BASELINE))

        bet = 0.0
        if seq_active:
            exit_early = False
            exit_reason = ""
            if seq_is_x12 and acd is not None:
                exit_early, exit_reason = acd.should_exit_open_x12(dc_st)

            if exit_early:
                _close(False, 0.0, seq_spent, r_num, ts_ep, exit_reason)
            elif seq_step >= seq_M:
                if not seq_is_x12:
                    ceiling_breaks += 1
                _close(False, 0.0, seq_spent, r_num, ts_ep, "X12_CARTRIDGE_STOP" if seq_is_x12 else "DEPTH_CEILING_REACHED")
            else:
                nom = seq_unit * float(2 ** seq_step)
                req = compute_loss_free_step_stake(
                    cum_seq_spent=seq_spent,
                    nominal_stake=nom,
                    target_mult=2.0,
                    min_target_profit=seq_unit,
                    min_stake=min(seq_unit, base_u),
                    integer_stakes_only=True,
                    require_net_positive=True,
                )
                rem_daily = max(0.0, eff_mdl - max(0.0, -(session_pnl + seq_spent)))
                sol_ok, proj_exp, lim_s, sol_msg = check_pre_step_solvency_and_stop_loss(
                    cum_seq_spent=seq_spent,
                    step_stake=req,
                    riskable_balance=riskable,
                    max_daily_loss=rem_daily,
                    cartridge_budget_kes=seq_locked_cap,
                )
                if sol_ok and bal >= req and (seq_spent + req) <= seq_locked_cap + 1e-6:
                    bet = req
                    if seq_is_x12 and shadow_logger is not None:
                        shadow_logger.log_event(
                            "x12_step",
                            payload={
                                "step": seq_step + 1,
                                "M": seq_M,
                                "step_stake_kes": round(bet, 2),
                                "cum_seq_spent_kes": round(seq_spent, 2),
                                "regime_state": cur_regime,
                                "dyadic_tier": acd_st.get("dyadic_tier", "NONE"),
                                "ma20_raw_prev": acd_st.get("ma20_raw_prev", 0.0),
                                "ma20_sieve_active": bool(acd_st.get("ma20_sieve_active", False)),
                                "square_state": acd_st.get("square_state", "x0"),
                                "cube_distortion_prev": acd_st.get("cube_distortion_prev", 0.0),
                            },
                            ts_epoch=ts_ep,
                            round_idx=r_num,
                            within_72h_window=_in_72h(ts_ep),
                        )
                else:
                    if shadow_logger is not None:
                        shadow_logger.log_event(
                            "solvency_guard_trip",
                            payload={
                                "is_x12": seq_is_x12,
                                "step": seq_step + 1,
                                "req_stake_kes": round(req, 2),
                                "projected_kes": proj_exp,
                                "step_limit_kes": lim_s,
                                "equity_kes": round(bal, 2),
                                "reason": sol_msg,
                            },
                            ts_epoch=ts_ep,
                            round_idx=r_num,
                            within_72h_window=_in_72h(ts_ep),
                        )
                    _close(False, 0.0, seq_spent, r_num, ts_ep, f"PRE_STEP_GUARD({sol_msg})")

        if not seq_active:
            x12_contract = None
            if acd is not None:
                rem_daily = max(0.0, eff_mdl - max(0.0, -session_pnl))
                cand = acd.evaluate_x12_contract(
                    riskable_equity=riskable,
                    max_daily_loss=rem_daily,
                    deep_cold_status=dc_st,
                    rolling_24h_dd_kes=cur_24h_dd,
                    rolling_24h_brake_active=brake_active,
                )
                if cand.should_upscale and bal >= cand.unit:
                    x12_contract = cand

            if x12_contract is not None:
                seq_active = True
                seq_is_x12 = True
                seq_step = 0
                seq_T = x12_contract.T
                seq_M = x12_contract.M
                seq_unit = x12_contract.unit
                seq_spent = 0.0
                seq_locked_cap = x12_contract.locked_cap_kes
                seq_regime = STATE_X1_X2
                bet = seq_unit
                x12_opens += 1
                m_key = str(seq_M)
                x12_m_dist[m_key] = x12_m_dist.get(m_key, 0) + 1
                if shadow_logger is not None:
                    shadow_logger.log_event(
                        "x12_open",
                        payload={
                            "T": seq_T,
                            "M": seq_M,
                            "unit_kes": round(seq_unit, 2),
                            "locked_cap_kes": round(seq_locked_cap, 2),
                            "scale_mode": x12_scale_mode,
                            "regime_state": STATE_X1_X2,
                            "dyadic_tier": acd_st.get("dyadic_tier", "NONE"),
                            "ma20_raw_prev": acd_st.get("ma20_raw_prev", 0.0),
                            "ma20_sieve_active": bool(acd_st.get("ma20_sieve_active", False)),
                            "square_state": acd_st.get("square_state", "x0"),
                            "cube_distortion_prev": acd_st.get("cube_distortion_prev", 0.0),
                        },
                        ts_epoch=ts_ep,
                        round_idx=r_num,
                        within_72h_window=_in_72h(ts_ep),
                    )
            else:
                t_bump = int(dc_st.get("recommended_T_bump", 0))
                if brake_active:
                    t_bump = max(t_bump, 1)
                T_cur = min(7, int(base_T) + t_bump)
                cg_floor = int(dc_st.get("recommended_T_floor", 0) or 0)
                if cg_floor > 0:
                    T_cur = min(7, max(T_cur, cg_floor))

                if streak >= T_cur:
                    entry_u = 1.0 if bool(dc_st.get("lock_N_to_1u", False)) else float(base_u)
                    m_cand = base_M
                    rem_daily = max(0.0, eff_mdl - max(0.0, -session_pnl))
                    lock_ok, cap_cost, _, _ = validate_cartridge_contract(
                        unit=entry_u,
                        M=m_cand,
                        riskable_balance=riskable,
                        max_daily_loss=rem_daily,
                    )
                    while not lock_ok and m_cand > 6:
                        m_cand -= 1
                        lock_ok, cap_cost, _, _ = validate_cartridge_contract(
                            unit=entry_u,
                            M=m_cand,
                            riskable_balance=riskable,
                            max_daily_loss=rem_daily,
                        )
                    if lock_ok and bal >= entry_u:
                        seq_active = True
                        seq_is_x12 = False
                        seq_step = 0
                        seq_T = T_cur
                        seq_M = m_cand
                        seq_unit = entry_u
                        seq_spent = 0.0
                        seq_locked_cap = cap_cost
                        seq_regime = cur_regime
                        bet = entry_u

        if bet > 0.0:
            if seq_spent + bet > seq_locked_cap + 1e-6:
                stop_loss_overshoot_kes = max(stop_loss_overshoot_kes, round((seq_spent + bet) - seq_locked_cap, 2))
            bal -= bet
            seq_spent += bet
            total_wagered += bet
            won_round = c >= 2.0

            if seq_step == 0:
                all_step1_bets += 1
                if won_round:
                    all_step1_wins += 1
                if seq_is_x12:
                    x12_step1_bets += 1
                    if won_round:
                        x12_step1_wins += 1
                p_mod = float((p_train_by_state or {}).get(seq_regime, p_train_climatology))
                y_val = 1.0 if won_round else 0.0
                brier_model_sq.append((p_mod - y_val) ** 2)
                brier_clim_sq.append((float(p_train_climatology) - y_val) ** 2)
                step1_pred_obs.append((p_mod, y_val))

            if won_round:
                gross = bet * 2.0
                bal += gross
                session_pnl += (gross - bet)
                _close(True, gross, seq_spent, r_num, ts_ep, "CYCLE_WIN")
            else:
                session_pnl -= bet
                seq_step += 1
                if seq_step >= seq_M:
                    if not seq_is_x12:
                        ceiling_breaks += 1
                    _close(False, 0.0, seq_spent, r_num, ts_ep, "X12_CARTRIDGE_STOP" if seq_is_x12 else "DEPTH_CEILING_REACHED")

        round_pnls.append(bal - bal_before)

        peak_eq = max(peak_eq, bal)
        cur_dd = peak_eq - bal
        if cur_dd > max_dd:
            max_dd = cur_dd

        while eq_24h_max_q and eq_24h_max_q[-1][1] <= bal:
            eq_24h_max_q.pop()
        eq_24h_max_q.append((ts_cursor, bal))
        while eq_24h_max_q and eq_24h_max_q[0][0] < ts_cursor - 86400.0:
            eq_24h_max_q.popleft()
        cur_24h_dd = max(0.0, eq_24h_max_q[0][1] - bal)
        if cur_24h_dd > max_24h_dd:
            max_24h_dd = cur_24h_dd

        streak = 0 if c >= 2.0 else (streak + 1)
        dc_after = radar.observe(c, r_num, ts_epoch=ts_ep, gap_sec=gap_sec)
        if acd is not None:
            acd.observe(c, r_num, ts_epoch=ts_ep, gap_sec=gap_sec, deep_cold_status=dc_after)
        if ts_ep is not None:
            prev_ts = float(ts_ep)
        prev_r_idx = r_num

    n_rounds = max(1, len(records))
    days_elapsed = max(1.0 / 24.0, active_sec_total / 86400.0) if active_sec_total > 0 else max(1.0 / 24.0, (n_rounds * 5.0) / 86400.0)
    net_pnl = bal - float(initial_principal)
    mean_24h_pnl = net_pnl / days_elapsed
    target_ks = x12_win_ks if (acd_enabled and x12_win_ks) else all_win_ks
    early_k3 = sum(1 for k in target_ks if k <= 3)
    cal = compute_calibration_diagnostics(step1_pred_obs, climatology_p=p_train_climatology)

    out: Dict[str, Any] = {
        "rounds": len(records),
        "days_elapsed": round(days_elapsed, 4),
        "net_pnl_kes": round(net_pnl, 2),
        "mean_24h_pnl_kes": round(mean_24h_pnl, 2),
        "pnl_per_24h": round(mean_24h_pnl, 2),
        "total_wagered_kes": round(total_wagered, 2),
        "volume_roi_pct": round((100.0 * net_pnl / total_wagered), 4) if total_wagered > 0.0 else 0.0,
        "cycles_completed": cycles_completed,
        "cycles_won": cycles_won,
        "mean_k_win": round(sum(target_ks) / len(target_ks), 3) if target_ks else 0.0,
        "early_k3_share": round(early_k3 / len(target_ks), 4) if target_ks else 0.0,
        "x12_opens": x12_opens,
        "x12_wins": x12_wins,
        "x12_stops": x12_stops,
        "x12_m_distribution": x12_m_dist,
        "ceiling_breaks": ceiling_breaks,
        "net_loss_wins": net_loss_wins,
        "stop_loss_overshoot_kes": round(stop_loss_overshoot_kes, 2),
        "deficit_skims": deficit_skims,
        "drawdown_brake_triggers_pct": round(100.0 * brake_triggers / float(n_rounds), 2),
        "shield_emission_coverage_pct": round(100.0 * shield_emissions / float(max(1, cycles_completed)), 2) if cycles_completed > 0 else 100.0,
        "max_dd": round(max_dd, 2),
        "max_24h_dd": round(max_24h_dd, 2),
        "calmar_24h": round(mean_24h_pnl / max(1.0, max_24h_dd), 5),
        "all_step1_bets": all_step1_bets,
        "all_step1_wins": all_step1_wins,
        "x12_step1_bets": x12_step1_bets,
        "x12_step1_wins": x12_step1_wins,
        "brier_model": cal["brier_score"] if step1_pred_obs else 0.25,
        "brier_climatology": cal["brier_climatology"] if step1_pred_obs else 0.25,
        "brier_skill_score": cal["brier_skill_score"],
        "log_loss": cal["log_loss"],
        "log_loss_skill": cal["log_loss_skill"],
        "ece": cal["ece"],
    }
    if return_series:
        out["_round_pnls"] = round_pnls
        out["_step1_pred_obs"] = step1_pred_obs
    return out


def _estimate_train_state_probs(
    train_records: Sequence[Dict[str, Any]],
    gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
) -> Tuple[float, Dict[str, float]]:
    """Estimate strictly causal train-fold `>= 2.0x` probabilities per ACD state."""
    if not train_records:
        return 0.485, {STATE_BASELINE: 0.485, STATE_X1_X2: 0.485}

    acd = TriangleACDController(gap_censor_sec=gap_censor_sec)
    radar = DeepColdRadar(gap_censor_sec=gap_censor_sec)
    counts: Dict[str, int] = {}
    hits: Dict[str, int] = {}
    all_n = 0
    all_h = 0
    prev_ts: Optional[float] = None

    for i, rec in enumerate(train_records):
        c = float(rec["crash_multiplier"])
        r_num = int(rec.get("round_idx") or (i + 1))
        ts_ep = rec.get("ts_epoch")
        gap_sec = (float(ts_ep) - prev_ts) if (ts_ep is not None and prev_ts is not None) else 5.0
        st = acd.get_state()["regime_state"]
        won = 1 if c >= 2.0 else 0
        all_n += 1
        all_h += won
        counts[st] = counts.get(st, 0) + 1
        hits[st] = hits.get(st, 0) + won

        dc = radar.observe(c, r_num, ts_epoch=ts_ep, gap_sec=gap_sec)
        acd.observe(c, r_num, ts_epoch=ts_ep, gap_sec=gap_sec, deep_cold_status=dc)
        if ts_ep is not None:
            prev_ts = float(ts_ep)

    p_clim = (all_h / float(all_n)) if all_n > 0 else 0.485
    # Empirical Bayes shrinkage toward fold climatology (prevents noisy sparse estimates)
    prior_w = 120.0
    by_state: Dict[str, float] = {}
    for s_name, cnt in counts.items():
        by_state[s_name] = (hits.get(s_name, 0) + prior_w * p_clim) / (float(cnt) + prior_w)
    return p_clim, by_state


def run_triangle_acd_purged_walkforward(
    records: Sequence[Dict[str, Any]],
    initial_principal: float = 80000.0,
    n_splits: int = 5,
    purge_rounds: int = 250,
    x12_cartridge_kes: float = 14466.0,
    gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
    shadow_log_path: str = "",
    x12_m_values: Sequence[int] = (5, 6, 7),
    ma20_sieve_enabled: bool = True,
    ma20_dip_threshold: float = 2.0,
    ma20_lookback_rounds: int = 5,
    dyadic_active_tiers: Sequence[str] = ("LOW_2_16", "MID_32_128"),
    cube_distortion_max: float = 2.5,
) -> Dict[str, Any]:
    """
    5-Fold Purged Expanding-Origin Walk-Forward Benchmark (`purge = 250`):
      - Compares:
          * `Arm 1`: Static Defensive Baseline (`T=5, M=15, base_u=2.0`)
          * `Arm 2`: Static-`m` Triangle ACD across `x12_m` in `x12_m_values` (`capped_15x`, `capped_20x`, `cartridge_max`)
          * `Arm 3`: State-dependent Risk-Budgeted Dynamic-`m` (`[7..10]`, anti-inversion anchor cap,
                     24h DD budget throttling, plus explicit causal BH-FDR edge gate `arm3_dynamic_m_fdr_gated`)
      - Evaluates pooled OOS Brier + BSS, Log-Loss + skill, 10-bin ECE, moving block bootstrap (`block=50`)
        p-values & 95% CIs vs Arm 1, `calmar_24h` efficiency, and hard risk-cap pass/fail status.
    """
    n = len(records)
    fold_size = max(50, n // (n_splits + 1))
    folds: List[Tuple[int, int, int, int]] = []
    for f in range(1, n_splits + 1):
        tr_end = f * fold_size
        te_start = tr_end + max(0, int(purge_rounds))
        te_end = min(n, (f + 1) * fold_size if f < n_splits else n)
        if te_start < te_end - 20:
            folds.append((f, tr_end, te_start, te_end))

    m_grid = tuple(sorted({max(4, min(12, int(mv))) for mv in (x12_m_values or (7,))}))
    configs: List[Dict[str, Any]] = [
        {"name": "arm1_baseline_defensive", "acd_enabled": False, "x12_m": 15, "scale_mode": "baseline", "descent_policy": "let_finish", "dynamic_m_enabled": False, "require_fdr_edge_gate": False},
    ]
    for mv in m_grid:
        for sm in ("capped_15x", "capped_20x", "cartridge_max"):
            policies = VALID_DESCENT_POLICIES if mv == 7 else ("let_finish",)
            for dp in policies:
                v_name = f"arm2_acd_{sm}_{dp}" if mv == 7 else f"arm2_acd_m{mv}_{sm}_{dp}"
                configs.append({
                    "name": v_name,
                    "acd_enabled": True,
                    "x12_m": mv,
                    "scale_mode": sm,
                    "descent_policy": dp,
                    "dynamic_m_enabled": False,
                    "require_fdr_edge_gate": False,
                })

    # Arm 3: State-Dependent Dynamic m & Risk-Budgeted Variants
    configs.extend([
        {
            "name": "arm3_dynamic_m_fdr_gated",
            "acd_enabled": True,
            "x12_m": 7,
            "scale_mode": "capped_15x",
            "descent_policy": "let_finish",
            "dynamic_m_enabled": True,
            "require_fdr_edge_gate": True,
        },
        {
            "name": "arm3_dynamic_m_headroom_capped_15x",
            "acd_enabled": True,
            "x12_m": 7,
            "scale_mode": "capped_15x",
            "descent_policy": "let_finish",
            "dynamic_m_enabled": True,
            "require_fdr_edge_gate": False,
        },
        {
            "name": "arm3_dynamic_m_headroom_capped_20x",
            "acd_enabled": True,
            "x12_m": 7,
            "scale_mode": "capped_20x",
            "descent_policy": "let_finish",
            "dynamic_m_enabled": True,
            "require_fdr_edge_gate": False,
        },
        {
            "name": "arm3_dynamic_m_headroom_adaptive",
            "acd_enabled": True,
            "x12_m": 7,
            "scale_mode": "headroom_adaptive",
            "descent_policy": "let_finish",
            "dynamic_m_enabled": True,
            "require_fdr_edge_gate": False,
        },
    ])

    # Pre-compute causal train priors & honest OOS round-level calibration per fold
    fold_priors: Dict[int, Tuple[float, Dict[str, float], bool]] = {}
    pooled_oos_regime_preds: List[Tuple[float, float]] = []
    train_clim_sum = 0.0
    for f_id, tr_end, te_start, te_end in folds:
        p_clim, p_by_s, fdr_ok, test_preds = _fit_and_predict_causal_fold(
            records[:tr_end], records[te_start:te_end], gap_censor_sec=gap_censor_sec
        )
        fold_priors[f_id] = (p_clim, p_by_s, fdr_ok)
        pooled_oos_regime_preds.extend(test_preds)
        train_clim_sum += p_clim

    mean_train_clim = (train_clim_sum / float(len(folds))) if folds else 0.4887
    oos_regime_cal = compute_calibration_diagnostics(pooled_oos_regime_preds, climatology_p=mean_train_clim)

    last_ts = next((float(r["ts_epoch"]) for r in reversed(records) if r.get("ts_epoch") is not None), None)
    cutoff_72h = (last_ts - 72.0 * 3600.0) if last_ts is not None else None

    results: Dict[str, Dict[str, Any]] = {}
    p_values: List[float] = []
    variant_order: List[str] = []
    arm1_round_pnls: List[float] = []

    for cfg in configs:
        name = cfg["name"]
        fold_metrics: List[Dict[str, Any]] = []
        pooled_round_pnls: List[float] = []
        pooled_step1_pred_obs: List[Tuple[float, float]] = []
        merged_m_dist: Dict[str, int] = {}
        s_log = (
            ShadowEventLogger(log_path=shadow_log_path)
            if (shadow_log_path and name == "arm2_acd_capped_15x_let_finish")
            else None
        )
        for f_id, tr_end, te_start, te_end in folds:
            p_clim, p_by_s, fdr_ok = fold_priors[f_id]
            fm = _simulate_arm_on_fold(
                records[te_start:te_end],
                initial_principal=initial_principal,
                base_T=5,
                base_M=15,
                base_u=2.0,
                acd_enabled=bool(cfg["acd_enabled"]),
                x12_eff_t=3,
                x12_m=int(cfg["x12_m"]),
                x12_scale_mode=str(cfg["scale_mode"]),
                x12_cartridge_kes=x12_cartridge_kes,
                descent_policy=str(cfg["descent_policy"]),
                gap_censor_sec=gap_censor_sec,
                ma20_sieve_enabled=ma20_sieve_enabled,
                ma20_dip_threshold=ma20_dip_threshold,
                ma20_lookback_rounds=ma20_lookback_rounds,
                dyadic_active_tiers=dyadic_active_tiers,
                cube_distortion_max=cube_distortion_max,
                dynamic_m_enabled=bool(cfg["dynamic_m_enabled"]),
                dynamic_m_min=7,
                dynamic_m_max=10,
                require_fdr_edge_gate=bool(cfg["require_fdr_edge_gate"]),
                fdr_edge_passed=fdr_ok,
                max_24h_dd_cap_kes=8192.0,
                adaptive_cycle_risk_kes=5100.0,
                shadow_logger=s_log,
                shadow_window_cutoff_ts=cutoff_72h,
                p_train_climatology=p_clim,
                p_train_by_state=p_by_s,
                return_series=True,
            )
            pooled_round_pnls.extend(fm.pop("_round_pnls", []))
            pooled_step1_pred_obs.extend(fm.pop("_step1_pred_obs", []))
            for mk, mv in (fm.get("x12_m_distribution") or {}).items():
                merged_m_dist[mk] = merged_m_dist.get(mk, 0) + int(mv)
            fm["fold"] = f_id
            fm["purge_rounds"] = purge_rounds
            fm["test_span"] = [te_start, te_end]
            fold_metrics.append(fm)

        if name == "arm1_baseline_defensive":
            arm1_round_pnls = list(pooled_round_pnls)

        tot_days = sum(m["days_elapsed"] for m in fold_metrics)
        tot_pnl = sum(m["net_pnl_kes"] for m in fold_metrics)
        tot_wag = sum(m["total_wagered_kes"] for m in fold_metrics)
        tot_cyc = sum(m["cycles_completed"] for m in fold_metrics)
        tot_wins = sum(m["cycles_won"] for m in fold_metrics)
        tot_s1_bets = sum(m["all_step1_bets"] for m in fold_metrics)
        tot_s1_wins = sum(m["all_step1_wins"] for m in fold_metrics)
        tot_x12_s1_bets = sum(m["x12_step1_bets"] for m in fold_metrics)
        tot_x12_s1_wins = sum(m["x12_step1_wins"] for m in fold_metrics)
        mean_k_vals = [m["mean_k_win"] for m in fold_metrics if m["mean_k_win"] > 0]
        k3_vals = [m["early_k3_share"] for m in fold_metrics if m["cycles_won"] > 0]

        cal_v = compute_calibration_diagnostics(pooled_step1_pred_obs, climatology_p=mean_train_clim)
        boot_v = moving_block_bootstrap_test(
            pooled_round_pnls, arm1_round_pnls, block_len=50, n_boot=250, seed=20261215
        ) if name != "arm1_baseline_defensive" else {
            "n": len(pooled_round_pnls),
            "block_len": 50,
            "n_boot": 250,
            "observed_mean_diff_per_round": 0.0,
            "observed_total_diff_kes": 0.0,
            "se_mean_diff": 0.0,
            "ci_95_mean_diff": [0.0, 0.0],
            "p_value": 1.0,
        }

        # Two-proportion Z vs baseline climatology on X12 step-1 entries (or all step-1 entries for Arm 1)
        eval_hits = tot_x12_s1_wins if cfg["acd_enabled"] else tot_s1_wins
        eval_n = tot_x12_s1_bets if cfg["acd_enabled"] else tot_s1_bets
        base_clim_hits = int(round(mean_train_clim * max(1, sum(m["rounds"] for m in fold_metrics))))
        base_clim_n = max(1, sum(m["rounds"] for m in fold_metrics))
        z_stat, p_val = two_proportion_z_pvalue(eval_hits, eval_n, base_clim_hits, base_clim_n)
        p_values.append(p_val)
        variant_order.append(name)

        mean_24h = round(tot_pnl / max(1e-6, tot_days), 2) if fold_metrics else 0.0
        v_max_dd = round(max((m["max_dd"] for m in fold_metrics), default=0.0), 2)
        v_max_24h_dd = round(max((m.get("max_24h_dd", 0.0) for m in fold_metrics), default=0.0), 2)
        v_cbreaks = sum(m["ceiling_breaks"] for m in fold_metrics)
        v_overshoot = round(max((m["stop_loss_overshoot_kes"] for m in fold_metrics), default=0.0), 2)
        v_dskims = sum(m["deficit_skims"] for m in fold_metrics)
        v_brake_pct = round(statistics.mean([m["drawdown_brake_triggers_pct"] for m in fold_metrics]), 2) if fold_metrics else 0.0
        v_shield_cov = round(min((m["shield_emission_coverage_pct"] for m in fold_metrics), default=100.0), 2)

        calmar_24h = round(mean_24h / max(1.0, v_max_24h_dd), 5)
        passes_caps = (
            (v_max_24h_dd <= 8500.0)
            and (v_max_dd <= 10000.0)
            and (v_brake_pct <= 5.0)
            and (v_cbreaks == 0)
            and (v_dskims == 0)
            and (v_overshoot <= 1e-6)
            and (v_shield_cov >= 99.99)
        )

        results[name] = {
            "acd_enabled": cfg["acd_enabled"],
            "dynamic_m_enabled": cfg["dynamic_m_enabled"],
            "require_fdr_edge_gate": cfg["require_fdr_edge_gate"],
            "x12_m": int(cfg["x12_m"]),
            "x12_m_distribution": merged_m_dist,
            "scale_mode": cfg["scale_mode"],
            "descent_policy": cfg["descent_policy"],
            "folds_evaluated": len(fold_metrics),
            "purge_rounds": purge_rounds,
            "oos_total_rounds": sum(m["rounds"] for m in fold_metrics),
            "oos_net_pnl_kes": round(tot_pnl, 2),
            "mean_24h_pnl_kes": mean_24h,
            "pnl_per_24h": mean_24h,
            "total_wagered_kes": round(tot_wag, 2),
            "volume_roi_pct": round((100.0 * tot_pnl / tot_wag), 4) if tot_wag > 0.0 else 0.0,
            "mean_k_win": round(sum(mean_k_vals) / len(mean_k_vals), 3) if mean_k_vals else 0.0,
            "early_k3_share": round(sum(k3_vals) / len(k3_vals), 4) if k3_vals else 0.0,
            "max_dd": v_max_dd,
            "max_24h_dd": v_max_24h_dd,
            "calmar_24h": calmar_24h,
            "capital_efficiency_score": calmar_24h,
            "passes_hard_risk_caps": passes_caps,
            "x12_opens": sum(m["x12_opens"] for m in fold_metrics),
            "x12_wins": sum(m["x12_wins"] for m in fold_metrics),
            "x12_stops": sum(m["x12_stops"] for m in fold_metrics),
            "ceiling_breaks": v_cbreaks,
            "stop_loss_overshoot_kes": v_overshoot,
            "deficit_skims": v_dskims,
            "drawdown_brake_triggers_pct": v_brake_pct,
            "shield_emission_coverage_pct": v_shield_cov,
            "cycles_completed": tot_cyc,
            "cycles_won": tot_wins,
            "brier_score": cal_v["brier_score"],
            "brier_climatology": cal_v["brier_climatology"],
            "brier_skill_score": cal_v["brier_skill_score"],
            "log_loss": cal_v["log_loss"],
            "log_loss_skill": cal_v["log_loss_skill"],
            "ece": cal_v["ece"],
            "z_stat": round(z_stat, 3),
            "p_value": round(p_val, 5),
            "bootstrap_pnl_diff_per_round": boot_v["observed_mean_diff_per_round"],
            "bootstrap_total_diff_kes": boot_v["observed_total_diff_kes"],
            "bootstrap_ci_95": boot_v["ci_95_mean_diff"],
            "bootstrap_p_value": boot_v["p_value"],
            "fold_details": fold_metrics,
        }

    fdr_qs = benjamini_hochberg(p_values)
    for v_name, qv in zip(variant_order, fdr_qs):
        results[v_name]["bh_fdr_q"] = round(qv, 5)
        results[v_name]["bh_fdr_passed"] = bool(qv < 0.05)

    # Identify top risk-capped variant by Calmar-24h / capital efficiency
    eligible = [
        (vn, vm)
        for vn, vm in results.items()
        if bool(vm.get("passes_hard_risk_caps", False))
    ]
    best_capped = max(eligible, key=lambda kv: (kv[1]["calmar_24h"], kv[1]["mean_24h_pnl_kes"]))[0] if eligible else "arm1_baseline_defensive"

    return {
        "n_splits": n_splits,
        "purge_rounds": purge_rounds,
        "initial_principal_kes": initial_principal,
        "x12_cartridge_kes": x12_cartridge_kes,
        "x12_m_grid": list(m_grid),
        "best_risk_capped_variant": best_capped,
        "causal_calibration_and_bootstrap": {
            "oos_regime_calibration": oos_regime_cal,
            "block_bootstrap_vs_arm1": {
                vn: {
                    "observed_mean_diff_per_round": results[vn]["bootstrap_pnl_diff_per_round"],
                    "observed_total_diff_kes": results[vn]["bootstrap_total_diff_kes"],
                    "ci_95_mean_diff": results[vn]["bootstrap_ci_95"],
                    "p_value": results[vn]["bootstrap_p_value"],
                }
                for vn in variant_order
                if vn != "arm1_baseline_defensive"
            },
        },
        "variants": results,
    }


def mine_dyadic_acd_and_sieve_patterns(
    records: Sequence[Dict[str, Any]],
    gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
    ma20_dip_threshold: float = 2.0,
    ma20_lookback_rounds: int = 5,
    dyadic_active_tiers: Sequence[str] = ("LOW_2_16", "MID_32_128"),
    cube_distortion_max: float = 2.5,
) -> Dict[str, Any]:
    """
    Strictly causal (`< t`) per-level hypothesis mining across:
      - All 10 nested Dyadic ACD triangle levels (peaks 2..1024, shoulders 1..512)
      - MA(20) <= 2.0 sub-2x dip-hook entries & plateau-filtered windows
      - Square progression states (`x0`, `x1`, `x2`, `x3`, `xp`)

    Reports sample count `n`, `hits`, `p_ge2`, Wilson 95% CI, z-stat, raw p-value,
    and Benjamini-Hochberg FDR (`q < 0.05`).
    """
    ctrl = TriangleACDController(
        gap_censor_sec=gap_censor_sec,
        ma20_sieve_enabled=True,
        ma20_dip_threshold=ma20_dip_threshold,
        ma20_lookback_rounds=ma20_lookback_rounds,
        dyadic_active_tiers=dyadic_active_tiers,
        cube_distortion_max=cube_distortion_max,
    )
    radar = DeepColdRadar(gap_censor_sec=gap_censor_sec)

    pattern_keys: List[str] = (
        [f"dyadic_{pk}" for pk, _ in DYADIC_LEVELS]
        + ["ma20_sub2x_dip_hook", "ma20_plateau_filtered"]
        + [f"square_{sq}" for sq in VALID_SQUARE_STATES]
    )
    counts: Dict[str, int] = {k: 0 for k in pattern_keys}
    hits: Dict[str, int] = {k: 0 for k in pattern_keys}

    base_n = 0
    base_hits = 0
    prev_ts: Optional[float] = None

    for idx_i, rec in enumerate(records):
        c_val = float(rec["crash_multiplier"])
        r_num = int(rec.get("round_idx") or (idx_i + 1))
        ts_ep = rec.get("ts_epoch")
        gap_sec = (float(ts_ep) - prev_ts) if (ts_ep is not None and prev_ts is not None) else 5.0

        st = ctrl.get_state()
        won = 1 if c_val >= 2.0 else 0
        if not bool(st["continuity_guard_active"]) and int(st["warm_start_rounds"]) >= ctrl.warm_start_target:
            base_n += 1
            base_hits += won
            for pk in st.get("dyadic_levels_active", []):
                pkey = f"dyadic_{int(pk)}"
                counts[pkey] += 1
                hits[pkey] += won
            if bool(st.get("ma20_sieve_active", False)):
                counts["ma20_sub2x_dip_hook"] += 1
                hits["ma20_sub2x_dip_hook"] += won
            if bool(st.get("ma20_plateau_filtered", False)):
                counts["ma20_plateau_filtered"] += 1
                hits["ma20_plateau_filtered"] += won
            sq_k = f"square_{st.get('square_state', 'x0')}"
            if sq_k in counts:
                counts[sq_k] += 1
                hits[sq_k] += won

        dc = radar.observe(c_val, r_num, ts_epoch=ts_ep, gap_sec=gap_sec)
        ctrl.observe(c_val, r_num, ts_epoch=ts_ep, gap_sec=gap_sec, deep_cold_status=dc)
        if ts_ep is not None:
            prev_ts = float(ts_ep)

    base_p, base_lo, base_hi = wilson_ci(base_hits, base_n)
    raw_stats: Dict[str, Dict[str, Any]] = {}
    p_vals: List[float] = []
    for k in pattern_keys:
        n_k = counts[k]
        h_k = hits[k]
        p_k, lo_k, hi_k = wilson_ci(h_k, n_k)
        z_k, pv_k = two_proportion_z_pvalue(h_k, n_k, base_hits, base_n)
        p_vals.append(pv_k)
        raw_stats[k] = {
            "n": n_k,
            "hits": h_k,
            "p_ge2": round(p_k, 5),
            "wilson_ci_95": [round(lo_k, 5), round(hi_k, 5)],
            "z_stat": round(z_k, 3),
            "p_value": round(pv_k, 5),
        }

    q_vals = benjamini_hochberg(p_vals)
    significant: List[str] = []
    for k, qv in zip(pattern_keys, q_vals):
        raw_stats[k]["bh_fdr_q"] = round(qv, 5)
        passed = bool(qv < 0.05)
        raw_stats[k]["bh_fdr_passed"] = passed
        if passed:
            significant.append(k)

    dyadic_out: Dict[str, Dict[str, Any]] = {}
    for pk, sh in DYADIC_LEVELS:
        entry = dict(raw_stats[f"dyadic_{pk}"])
        entry["peak"] = pk
        entry["shoulder"] = sh
        entry["tier"] = dyadic_tier_for_peak(pk)
        dyadic_out[str(pk)] = entry

    return {
        "total_causal_rounds": base_n,
        "baseline_hits_ge2": base_hits,
        "baseline_p_ge2": round(base_p, 5),
        "baseline_wilson_ci_95": [round(base_lo, 5), round(base_hi, 5)],
        "dyadic_levels": dyadic_out,
        "ma20_sieve": {
            "dip_hook": raw_stats["ma20_sub2x_dip_hook"],
            "plateau_filtered": raw_stats["ma20_plateau_filtered"],
        },
        "square_states": {sq: raw_stats[f"square_{sq}"] for sq in VALID_SQUARE_STATES},
        "significant_patterns_fdr_05": significant,
    }
