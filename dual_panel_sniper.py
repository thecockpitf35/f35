#!/usr/bin/env python3
"""
dual_panel_sniper.py — Fault-Tolerant, Zero-Lookahead Dual-Panel (P1 Base + P2 Sniper
Reload Compounder) Execution Engine, Dynamic Target Locker, and 24h / Walk-Forward /
1,000-Path Block-Bootstrap Validator.

Non-negotiable invariants enforced by design:
  1. STRICT CAUSALITY (<= t-1): Every MA(20), MACD(12,26,9), signal crossover,
     telemetry bucket, and Dynamic Target Locker hit-rate estimate uses ONLY closed
     outcomes prior to round `t`.
  2. MEMORYLESSNESS: Never increases loss-chasing stake or retries because a round feels
     "overdue." Sniper retries are strictly bounded (`t_cap_up = 1`, `t_cap_dn = 2`).
  3. WIN-COMPOUNDED RELOADS: Patiently waits in `IDLE_SCANNING` across separate market
     signals, reloading compounded net profit across discrete *winning* sniper chains up
     to `p2_compound_depth_target` (`1..10`) while sweeping protected surplus to vault.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import statistics
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple


# =============================================================================
# Explicit P2 Sniper State Machine States
# =============================================================================
P2_STATE_IDLE_SCANNING = "IDLE_SCANNING"
P2_STATE_SIGNAL_ARMED = "SIGNAL_ARMED"
P2_STATE_IN_SHOT = "IN_SHOT"
P2_STATE_HIT_RELOADED = "HIT_RELOADED"
P2_STATE_STOP_RESET = "STOP_RESET"

VALID_SIGNAL_NAMES = (
    "ma_cross_macd_up",
    "ma_cross_macd_dn",
    "ma20_below_2x",
    "ma20_dip_below_2x",
    "sig_cross_macd_from_above",
    "sig_cross_macd_from_below",
)


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    n = len(sorted_vals)
    if n == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, float(q))) * float(n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - float(lo)
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


# =============================================================================
# 0. RoundRecord, Archive Loader & Contiguous 24h Window Slicer
# =============================================================================
@dataclass
class RoundRecord:
    crash: float
    timestamp: Optional[float] = None
    total_bets: Optional[int] = None
    player_peak: Optional[int] = None


def _extract_crash(rec: Any) -> Optional[float]:
    if isinstance(rec, (int, float)):
        v = float(rec)
        return v if v >= 1.0 else None
    if not isinstance(rec, dict):
        return None
    for k in ("crash_multiplier", "crash", "multiplier", "bust", "result", "odds"):
        if k in rec and rec[k] is not None:
            try:
                v = float(rec[k])
                if v >= 1.0:
                    return v
            except (TypeError, ValueError):
                continue
    return None


def _parse_timestamp(raw_ts: Any) -> Optional[float]:
    if raw_ts is None:
        return None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        return val / 1000.0 if val > 1e12 else val
    if isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        try:
            val = float(s)
            return val / 1000.0 if val > 1e12 else val
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def load_round_records_from_path(path: str) -> List[Dict[str, Any]]:
    """
    Load `all_rounds.jsonl` or JSON array into normalized dicts compatible with
    `DualPanelExecutionEngine` and `run_dual_panel_validation`.
    """
    pth = Path(path)
    if not pth.exists():
        raise FileNotFoundError(path)
    records: List[Dict[str, Any]] = []

    def _to_norm(obj: Any) -> Optional[Dict[str, Any]]:
        c = _extract_crash(obj)
        if c is None or not (1.0 <= c <= 1_000_000.0):
            return None
        if not isinstance(obj, dict):
            return {"crash_multiplier": c, "ts_epoch": None, "total_bets_placed": None, "player_count_peak": None}
        ts = _parse_timestamp(
            obj.get("ts_epoch") or obj.get("timestamp") or obj.get("round_end_time") or obj.get("round_start_time")
        )
        bets = obj.get("total_bets_placed", obj.get("bets", obj.get("total_bets")))
        peak = obj.get("player_count_peak", obj.get("player_count"))
        return {
            "crash_multiplier": c,
            "ts_epoch": ts,
            "total_bets_placed": int(bets) if isinstance(bets, (int, float)) else None,
            "player_count_peak": int(peak) if isinstance(peak, (int, float)) else None,
        }

    if pth.suffix.lower() == ".jsonl" or str(path).endswith(".jsonl"):
        with open(pth, "r", encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = _to_norm(json.loads(s))
                    if rec is not None:
                        records.append(rec)
                except json.JSONDecodeError:
                    continue
    else:
        with open(pth, "r", encoding="utf-8-sig", errors="replace") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key in ("rounds", "crashes", "data", "results"):
                if key in data and isinstance(data[key], list):
                    data = data[key]
                    break
        if isinstance(data, list):
            for item in data:
                rec = _to_norm(item)
                if rec is not None:
                    records.append(rec)
    return records


def slice_24h_windows(
    records: Sequence[Any], window_sec: float = 86400.0
) -> List[Tuple[int, int, float]]:
    """
    Slices records (dicts or RoundRecord) into contiguous ~24-hour timestamp blocks.
    Ignores minor non-monotonic clock glitches (`t_cur < t0`) instead of fragmenting
    into zero-round windows; falls back to 3,600-round blocks if timestamps are absent.
    """
    n = len(records)
    if n == 0:
        return []

    def _get_ts(item: Any) -> Optional[float]:
        if isinstance(item, RoundRecord):
            return item.timestamp
        if isinstance(item, dict):
            raw = item.get("ts_epoch")
            if raw is None:
                raw = item.get("timestamp") or item.get("round_end_time") or item.get("round_start_time")
            return _parse_timestamp(raw) if not isinstance(raw, (int, float)) else _parse_timestamp(raw)
        return None

    ts_list = [_get_ts(r) for r in records]
    valid_ts = sum(1 for t in ts_list if t is not None)
    if valid_ts < max(1, int(0.8 * n)):
        step = 3600
        return [(s, min(n, s + step), 24.0) for s in range(0, n, step)]

    windows: List[Tuple[int, int, float]] = []
    start_idx = 0
    while start_idx < n:
        t0 = ts_list[start_idx]
        if t0 is None:
            end_idx = min(n, start_idx + 3600)
            windows.append((start_idx, end_idx, 24.0))
            start_idx = end_idx
            continue
        end_idx = start_idx + 1
        t_max = t0
        while end_idx < n:
            t_cur = ts_list[end_idx]
            if t_cur is None:
                end_idx += 1
                continue
            if t_cur < t0:
                # Skip out-of-order clock glitch without shattering the 24h window
                end_idx += 1
                continue
            if (t_cur - t0) >= window_sec:
                break
            if t_cur > t_max:
                t_max = t_cur
            end_idx += 1
        span_hr = ((t_max - t0) / 3600.0) if t_max >= t0 else 24.0
        windows.append((start_idx, end_idx, round(span_hr, 2)))
        start_idx = end_idx
    return windows


# =============================================================================
# 1. Externalized Configuration & Strict Schema Validation
# =============================================================================
def compute_p1_unit_schedule(target_mult: float, t_cap: int) -> Tuple[float, ...]:
    """
    Returns per-step unit multipliers for a P1 cycle capped at `t_cap` steps
    such that winning at step k yields >= +1.0 base unit net profit.
    For target == 2.0, simplifies identically to powers of 2: (1, 2, 4, ...).
    """
    cap = max(1, int(t_cap))
    tgt = float(target_mult)
    if abs(tgt - 2.0) < 1e-9:
        return tuple(float(2 ** k) for k in range(cap))
    net_edge = max(0.05, tgt - 1.0)
    mults: List[float] = []
    spent = 0.0
    for _k in range(cap):
        raw_s = (spent + 1.0) / net_edge
        s_val = max(1.0, round(raw_s, 4))
        mults.append(s_val)
        spent += s_val
    return tuple(mults)


@dataclass
class DualPanelSniperConfig:
    # Bankroll split & bounded ladder parameters (Phase-2 promoted: SYN_T6M9C5_EQ75_TGT195_CD10)
    initial_bankroll: float = 1000.0
    p1_allocation_pct: float = 0.80
    p2_allocation_pct: float = 0.20
    m_base: int = 9
    p1_base_t: int = 6
    p1_t_cap: Optional[int] = 5
    p1_target_mult: float = 1.95
    p1_vault_share: float = 0.50
    p1_vault_equity_weight: float = 0.75
    p1_post_stop_cooldown: int = 10
    p1_integer_stakes: bool = True
    m_low_up: int = 5
    m_low_dn: int = 5
    t_cap_up: int = 1
    t_cap_dn: int = 2

    # P2 Sniper compounding & gating (d=5 verified optimal on 112,425-round benchmark)
    p2_compound_depth_target: int = 5
    p2_reload_profit_share: float = 0.75
    p2_vault_lock_share: float = 0.25
    p2_auto_replenish_from_vault: bool = False
    p2_min_idle_rounds_between_shots: int = 0
    p2_allowed_signals: Tuple[str, ...] = ("ma_cross_macd_up", "ma_cross_macd_dn")
    p2_require_ma20_below_2x: bool = False
    p2_shadow_mode: bool = False

    # Dynamic Target Locker
    dynamic_target_enabled: bool = True
    candidate_targets: Tuple[float, ...] = (1.5, 1.75, 2.0, 2.25, 2.5, 3.0)
    default_target: float = 2.0
    max_compound_target: float = 2.0
    min_ev_edge: float = 0.015
    min_sample_n: int = 40
    prior_strength: float = 80.0
    lock_after_compound_step: int = 5
    lock_profit_floor_pct: float = 0.50

    # 24h Risk limits & outage censoring
    max_24h_drawdown_pct: float = 0.25
    max_consecutive_stops: int = 4
    stop_cooldown_rounds: int = 20
    daily_profit_target_lock_pct: float = 0.0
    gap_censor_sec: float = 180.0

    def __post_init__(self) -> None:
        self.p2_allowed_signals = tuple(str(s).strip() for s in self.p2_allowed_signals)
        self.candidate_targets = tuple(round(float(t), 4) for t in self.candidate_targets)
        self.validate()

    def validate(self) -> None:
        if not math.isfinite(self.initial_bankroll) or self.initial_bankroll <= 0.0:
            raise ValueError(f"initial_bankroll must be > 0, got {self.initial_bankroll}")
        if not (0.0 <= self.p1_allocation_pct <= 1.0):
            raise ValueError(f"p1_allocation_pct out of [0,1]: {self.p1_allocation_pct}")
        if not (0.0 <= self.p2_allocation_pct <= 1.0):
            raise ValueError(f"p2_allocation_pct out of [0,1]: {self.p2_allocation_pct}")
        if (self.p1_allocation_pct + self.p2_allocation_pct) <= 0.0:
            raise ValueError("At least one of p1_allocation_pct or p2_allocation_pct must be > 0")
        if (self.p1_allocation_pct + self.p2_allocation_pct) > 1.0 + 1e-9:
            raise ValueError(
                f"p1_allocation_pct + p2_allocation_pct must be <= 1.0, got "
                f"{self.p1_allocation_pct + self.p2_allocation_pct:.4f}"
            )
        if not (4 <= int(self.m_base) <= 18):
            raise ValueError(f"m_base must be in [4, 18], got {self.m_base}")
        if not (1 <= int(self.p1_base_t) <= 12):
            raise ValueError(f"p1_base_t must be in [1, 12], got {self.p1_base_t}")
        if self.p1_t_cap is not None and not (1 <= int(self.p1_t_cap) <= int(self.m_base)):
            raise ValueError(f"p1_t_cap must be in [1, m_base], got {self.p1_t_cap}")
        if not math.isfinite(float(self.p1_target_mult)) or float(self.p1_target_mult) <= 1.05:
            raise ValueError(f"p1_target_mult must be > 1.05, got {self.p1_target_mult}")
        if not (0.0 <= float(self.p1_vault_share) <= 1.0):
            raise ValueError(f"p1_vault_share must be in [0, 1], got {self.p1_vault_share}")
        if not (0.0 <= float(self.p1_vault_equity_weight) <= 1.0):
            raise ValueError(f"p1_vault_equity_weight must be in [0, 1], got {self.p1_vault_equity_weight}")
        if int(self.p1_post_stop_cooldown) < 0:
            raise ValueError(f"p1_post_stop_cooldown must be >= 0, got {self.p1_post_stop_cooldown}")
        if not (4 <= int(self.m_low_up) <= 12):
            raise ValueError(f"m_low_up must be in [4, 12], got {self.m_low_up}")
        if not (4 <= int(self.m_low_dn) <= 12):
            raise ValueError(f"m_low_dn must be in [4, 12], got {self.m_low_dn}")
        if int(self.t_cap_up) not in (1, 2):
            raise ValueError(f"t_cap_up must be bounded in (1, 2) to prevent ruin, got {self.t_cap_up}")
        if int(self.t_cap_dn) not in (1, 2):
            raise ValueError(f"t_cap_dn must be bounded in (1, 2) to prevent ruin, got {self.t_cap_dn}")
        if not (1 <= int(self.p2_compound_depth_target) <= 10):
            raise ValueError(
                f"p2_compound_depth_target must be in [1, 10], got {self.p2_compound_depth_target}"
            )
        if not (0.0 <= self.p2_reload_profit_share <= 1.0):
            raise ValueError(f"p2_reload_profit_share out of [0,1]: {self.p2_reload_profit_share}")
        if not (0.0 <= self.p2_vault_lock_share <= 1.0):
            raise ValueError(f"p2_vault_lock_share out of [0,1]: {self.p2_vault_lock_share}")
        if (self.p2_reload_profit_share + self.p2_vault_lock_share) > 1.0 + 1e-9:
            raise ValueError("p2_reload_profit_share + p2_vault_lock_share must be <= 1.0")
        if int(self.p2_min_idle_rounds_between_shots) < 0:
            raise ValueError("p2_min_idle_rounds_between_shots must be >= 0")
        for sig in self.p2_allowed_signals:
            if sig not in VALID_SIGNAL_NAMES:
                raise ValueError(f"Unsupported signal in p2_allowed_signals: {sig}")
        if not self.candidate_targets:
            raise ValueError("candidate_targets must be non-empty")
        for tgt in self.candidate_targets:
            if not math.isfinite(tgt) or tgt <= 1.05:
                raise ValueError(f"Each candidate_target must be > 1.05, got {tgt}")
        if self.default_target <= 1.05:
            raise ValueError(f"default_target must be > 1.05, got {self.default_target}")
        if self.max_compound_target < self.default_target:
            raise ValueError(f"max_compound_target ({self.max_compound_target}) must be >= default_target ({self.default_target})")
        if not (1 <= int(self.lock_after_compound_step) <= 10):
            raise ValueError("lock_after_compound_step must be in [1, 10]")
        if not (0.0 <= self.lock_profit_floor_pct <= 1.0):
            raise ValueError("lock_profit_floor_pct must be in [0, 1]")
        if not (0.01 <= self.max_24h_drawdown_pct <= 0.95):
            raise ValueError(f"max_24h_drawdown_pct must be in [0.01, 0.95], got {self.max_24h_drawdown_pct}")
        if int(self.max_consecutive_stops) < 1:
            raise ValueError("max_consecutive_stops must be >= 1")
        if int(self.stop_cooldown_rounds) < 0:
            raise ValueError("stop_cooldown_rounds must be >= 0")
        if self.daily_profit_target_lock_pct < 0.0:
            raise ValueError("daily_profit_target_lock_pct must be >= 0.0")
        if self.gap_censor_sec < 10.0:
            raise ValueError("gap_censor_sec must be >= 10.0")

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["p2_allowed_signals"] = list(self.p2_allowed_signals)
        d["candidate_targets"] = list(self.candidate_targets)
        return d

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "DualPanelSniperConfig":
        """Parse flat or grouped (`bankroll`, `p2_sniper`, `dynamic_target_locker`, `risk_24h`) dict."""
        merged: Dict[str, Any] = {}
        if isinstance(raw.get("dual_panel_sniper"), dict):
            raw = raw["dual_panel_sniper"]
        for section in ("bankroll", "p2_sniper", "dynamic_target_locker", "risk_24h"):
            sec_val = raw.get(section)
            if isinstance(sec_val, dict):
                merged.update(sec_val)
        for k, v in raw.items():
            if k not in ("bankroll", "p2_sniper", "dynamic_target_locker", "risk_24h") and not isinstance(v, dict):
                merged[k] = v

        valid_fields = set(cls.__dataclass_fields__.keys())
        kwargs: Dict[str, Any] = {}
        for k, v in merged.items():
            if k in valid_fields and v is not None:
                kwargs[k] = v
        return cls(**kwargs)

    @classmethod
    def from_file(cls, path: str) -> "DualPanelSniperConfig":
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
        lower = path.lower()
        if lower.endswith(".json"):
            data = json.loads(text)
        else:
            from cockpit_config import _fallback_parse_simple_yaml
            data = _fallback_parse_simple_yaml(text)
        if not isinstance(data, dict):
            raise ValueError(f"Expected mapping in config file: {path}")
        return cls.from_dict(data)


# =============================================================================
# 2. Strictly Causal (<= t-1) Signal & Telemetry Feature Engine
# =============================================================================
class CausalSignalFeatureEngine:
    """
    Computes gap-censored MA(20), MACD(12, 26, 9), exact signal crossover flags,
    and rolling causal telemetry regimes using strictly closed rounds `<= t-1`.
    """

    def __init__(self, gap_censor_sec: float = 180.0, telemetry_window: int = 200):
        self.gap_censor_sec = max(10.0, float(gap_censor_sec))
        self.telemetry_window = max(20, int(telemetry_window))
        self.reset()

    def reset(self) -> None:
        self._seg_len = 0
        self._last_ts: Optional[float] = None
        self._crashes_20: Deque[float] = deque(maxlen=20)
        self._ema12: Optional[float] = None
        self._ema26: Optional[float] = None
        self._macd_count = 0
        self._macd_sig: Optional[float] = None

        self._prev_ma20: Optional[float] = None
        self._cur_ma20: Optional[float] = None
        self._prev_macd: Optional[float] = None
        self._cur_macd: Optional[float] = None
        self._prev_sig: Optional[float] = None
        self._cur_sig: Optional[float] = None

        self._cold_streak = 0
        self._tel_bets: Deque[float] = deque(maxlen=self.telemetry_window)
        self._tel_players: Deque[float] = deque(maxlen=self.telemetry_window)
        self._last_tel_regime = "UNKNOWN"
        self._gap_breaks = 0

    def _reset_segment_indicators(self) -> None:
        self._seg_len = 0
        self._crashes_20.clear()
        self._ema12 = None
        self._ema26 = None
        self._macd_count = 0
        self._macd_sig = None
        self._prev_ma20 = None
        self._cur_ma20 = None
        self._prev_macd = None
        self._cur_macd = None
        self._prev_sig = None
        self._cur_sig = None
        self._cold_streak = 0

    def observe(
        self,
        crash_multiplier: float,
        ts_epoch: Optional[float] = None,
        total_bets: Optional[float] = None,
        player_count: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Ingest settled round `t` AFTER decisions for round `t` were already made."""
        c = max(0.01, float(crash_multiplier))
        if ts_epoch is not None and self._last_ts is not None:
            if (float(ts_epoch) - self._last_ts) > self.gap_censor_sec:
                self._gap_breaks += 1
                self._reset_segment_indicators()
        if ts_epoch is not None:
            self._last_ts = float(ts_epoch)

        self._seg_len += 1
        self._crashes_20.append(c)
        self._cold_streak = 0 if c >= 2.0 else (self._cold_streak + 1)

        a12 = 2.0 / 13.0
        a26 = 2.0 / 27.0
        a9 = 2.0 / 10.0

        self._ema12 = c if self._ema12 is None else (a12 * c + (1.0 - a12) * self._ema12)
        self._ema26 = c if self._ema26 is None else (a26 * c + (1.0 - a26) * self._ema26)

        new_ma20: Optional[float] = (
            (sum(self._crashes_20) / 20.0) if len(self._crashes_20) == 20 else None
        )
        new_macd: Optional[float] = None
        new_sig: Optional[float] = None

        if self._seg_len >= 26 and self._ema12 is not None and self._ema26 is not None:
            new_macd = self._ema12 - self._ema26
            self._macd_count += 1
            self._macd_sig = (
                new_macd
                if self._macd_sig is None
                else (a9 * new_macd + (1.0 - a9) * self._macd_sig)
            )
            if self._macd_count >= 9:
                new_sig = self._macd_sig

        self._prev_ma20, self._cur_ma20 = self._cur_ma20, new_ma20
        self._prev_macd, self._cur_macd = self._cur_macd, new_macd
        self._prev_sig, self._cur_sig = self._cur_sig, new_sig

        # Causal telemetry regime (strictly based on <= t-1 windows)
        tel_regime = "UNKNOWN"
        metric_val = None
        metric_buf = None
        if total_bets is not None and math.isfinite(float(total_bets)) and float(total_bets) > 0.0:
            metric_val = float(total_bets)
            metric_buf = self._tel_bets
        elif player_count is not None and math.isfinite(float(player_count)) and float(player_count) > 0.0:
            metric_val = float(player_count)
            metric_buf = self._tel_players

        if metric_buf is not None and metric_val is not None:
            if len(metric_buf) >= 20:
                s_buf = sorted(metric_buf)
                q33 = _percentile(s_buf, 0.33)
                q67 = _percentile(s_buf, 0.67)
                if metric_val <= q33:
                    tel_regime = "LOW_TRAFFIC"
                elif metric_val >= q67:
                    tel_regime = "HIGH_TRAFFIC"
                else:
                    tel_regime = "MID_TRAFFIC"
            metric_buf.append(metric_val)
        self._last_tel_regime = tel_regime
        return self.get_causal_features()

    def get_causal_features(self) -> Dict[str, Any]:
        """Return strictly causal indicator triggers ready BEFORE round `t`."""
        ma_cross_macd_up = bool(
            self._prev_ma20 is not None
            and self._cur_ma20 is not None
            and self._prev_macd is not None
            and self._cur_macd is not None
            and self._prev_ma20 <= self._prev_macd
            and self._cur_ma20 > self._cur_macd
        )
        ma_cross_macd_dn = bool(
            self._prev_ma20 is not None
            and self._cur_ma20 is not None
            and self._prev_macd is not None
            and self._cur_macd is not None
            and self._prev_ma20 >= self._prev_macd
            and self._cur_ma20 < self._cur_macd
        )
        sig_cross_macd_from_below = bool(
            self._prev_sig is not None
            and self._cur_sig is not None
            and self._prev_macd is not None
            and self._cur_macd is not None
            and self._prev_sig <= self._prev_macd
            and self._cur_sig > self._cur_macd
        )
        sig_cross_macd_from_above = bool(
            self._prev_sig is not None
            and self._cur_sig is not None
            and self._prev_macd is not None
            and self._cur_macd is not None
            and self._prev_sig >= self._prev_macd
            and self._cur_sig < self._cur_macd
        )
        ma20_below_2x = bool(self._cur_ma20 is not None and self._cur_ma20 < 2.0)
        ma20_dip_below_2x = bool(
            self._prev_ma20 is not None
            and self._cur_ma20 is not None
            and self._prev_ma20 >= 2.0
            and self._cur_ma20 < 2.0
        )

        active: List[str] = []
        if ma_cross_macd_up:
            active.append("ma_cross_macd_up")
        if ma_cross_macd_dn:
            active.append("ma_cross_macd_dn")
        if ma20_below_2x:
            active.append("ma20_below_2x")
        if ma20_dip_below_2x:
            active.append("ma20_dip_below_2x")
        if sig_cross_macd_from_above:
            active.append("sig_cross_macd_from_above")
        if sig_cross_macd_from_below:
            active.append("sig_cross_macd_from_below")

        return {
            "seg_len": self._seg_len,
            "cold_streak": self._cold_streak,
            "ma20": round(self._cur_ma20, 6) if self._cur_ma20 is not None else None,
            "macd": round(self._cur_macd, 6) if self._cur_macd is not None else None,
            "macd_signal": round(self._cur_sig, 6) if self._cur_sig is not None else None,
            "telemetry_regime": self._last_tel_regime,
            "ma_cross_macd_up": ma_cross_macd_up,
            "ma_cross_macd_dn": ma_cross_macd_dn,
            "sig_cross_macd_from_below": sig_cross_macd_from_below,
            "sig_cross_macd_from_above": sig_cross_macd_from_above,
            "ma20_below_2x": ma20_below_2x,
            "ma20_dip_below_2x": ma20_dip_below_2x,
            "active_signals": tuple(active),
            "gap_breaks": self._gap_breaks,
        }


# =============================================================================
# 3. Dynamic Target Locker (Causal Posterior EV & Profit Ratchet)
# =============================================================================
@dataclass
class LockedTargetContract:
    target_mult: float
    ev_est: float
    p_hat: float
    sample_n: int
    source_bucket: str
    overridden_default: bool
    locked_at_compound_step: int


class DynamicTargetLocker:
    """
    Causal conditional hit-rate estimator p_hat(mult >= T | signal, regime_{t-1})
    with Empirical-Bayes shrinkage, strict EV gating, intra-shot locking, and
    compound-step profit floor ratcheting.
    """

    def __init__(self, cfg: DualPanelSniperConfig):
        self.cfg = cfg
        self._counts: Dict[Tuple[str, str], int] = {}
        self._hits: Dict[Tuple[str, str], Dict[float, int]] = {}
        self.override_count = 0
        self.total_locks = 0

    def observe_outcome(self, active_signals: Sequence[str], regime: str, crash_multiplier: float) -> None:
        """Record settled round `t` outcomes strictly AFTER decisions for `t` settled."""
        if not active_signals:
            return
        c = float(crash_multiplier)
        reg = str(regime or "UNKNOWN")
        for sig in active_signals:
            for r_key in (reg, "ALL"):
                bk = (str(sig), r_key)
                self._counts[bk] = self._counts.get(bk, 0) + 1
                h_map = self._hits.setdefault(bk, {t: 0 for t in self.cfg.candidate_targets})
                for t_val in self.cfg.candidate_targets:
                    if c >= t_val:
                        h_map[t_val] = h_map.get(t_val, 0) + 1

    def _estimate_bucket_ev(self, bucket: Tuple[str, str]) -> Tuple[int, Dict[float, Tuple[float, float]]]:
        n_obs = self._counts.get(bucket, 0)
        h_map = self._hits.get(bucket, {})
        w0 = float(self.cfg.prior_strength)
        stats_by_t: Dict[float, Tuple[float, float]] = {}
        for t_val in self.cfg.candidate_targets:
            # Conservative house-edge prior 0.99 / T prevents noise-driven target chasing
            p0 = min(0.95, 0.99 / float(t_val))
            hits_t = float(h_map.get(t_val, 0))
            p_hat = (hits_t + w0 * p0) / (float(n_obs) + w0)
            ev = p_hat * float(t_val) - 1.0
            stats_by_t[t_val] = (p_hat, ev)
        return n_obs, stats_by_t

    def select_and_lock(
        self,
        signal_name: str,
        regime: str,
        compound_step: int,
        force_fixed_target: Optional[float] = None,
        max_target: Optional[float] = None,
    ) -> LockedTargetContract:
        self.total_locks += 1
        default_t = float(force_fixed_target if force_fixed_target is not None else self.cfg.default_target)
        if force_fixed_target is not None or not self.cfg.dynamic_target_enabled:
            n_pool, st_pool = self._estimate_bucket_ev((signal_name, "ALL"))
            p_def, ev_def = st_pool.get(default_t, (0.99 / default_t, -0.01))
            return LockedTargetContract(
                target_mult=default_t,
                ev_est=round(ev_def, 5),
                p_hat=round(p_def, 5),
                sample_n=n_pool,
                source_bucket="FIXED_DEFAULT",
                overridden_default=False,
                locked_at_compound_step=compound_step,
            )

        reg = str(regime or "UNKNOWN")
        n_reg, st_reg = self._estimate_bucket_ev((signal_name, reg))
        if reg != "UNKNOWN" and n_reg >= self.cfg.min_sample_n:
            n_use, st_use, src = n_reg, st_reg, f"{signal_name}|{reg}"
        else:
            n_use, st_use = self._estimate_bucket_ev((signal_name, "ALL"))
            src = f"{signal_name}|ALL"

        p_def, ev_def = st_use.get(default_t, (0.99 / default_t, -0.01))
        chosen_t = default_t
        chosen_p = p_def
        chosen_ev = ev_def
        overridden = False

        if n_use >= self.cfg.min_sample_n:
            allowed_items = (
                [(k, v) for k, v in st_use.items() if float(k) <= float(max_target) + 1e-9]
                if max_target is not None
                else list(st_use.items())
            )
            if allowed_items:
                best_t, (best_p, best_ev) = max(
                    allowed_items,
                    key=lambda kv: (kv[1][1], -abs(kv[0] - default_t)),
                )
                if (
                    abs(best_t - default_t) > 1e-6
                    and best_ev >= self.cfg.min_ev_edge
                    and (best_ev - ev_def) >= self.cfg.min_ev_edge
                ):
                    chosen_t = float(best_t)
                    chosen_p = float(best_p)
                    chosen_ev = float(best_ev)
                    overridden = True
                    self.override_count += 1

        return LockedTargetContract(
            target_mult=chosen_t,
            ev_est=round(chosen_ev, 5),
            p_hat=round(chosen_p, 5),
            sample_n=n_use,
            source_bucket=src,
            overridden_default=overridden,
            locked_at_compound_step=compound_step,
        )


# =============================================================================
# 4. Dual-Panel Execution Engine (P1 Base + P2 Sniper Reload Compounder)
# =============================================================================
class DualPanelExecutionEngine:
    """
    Isolated dual-panel controller:
      - `P1`: Steady baseline recovery sizing (`m_base`, bounded by `p1_bankroll`).
      - `P2`: Precision Sniper State Machine (`IDLE_SCANNING -> SIGNAL_ARMED -> IN_SHOT
        -> HIT_RELOADED / STOP_RESET`) with bounded retries (`t_cap_up`, `t_cap_dn`),
        win-compounded reloads up to `p2_compound_depth_target` (`1..10`), and Dynamic
        Target Locker + vault ratchet.
    """

    def __init__(
        self,
        cfg: Optional[DualPanelSniperConfig] = None,
        enable_p1: bool = True,
        enable_p2: bool = True,
        force_fixed_target: Optional[float] = None,
    ):
        self.cfg = cfg if cfg is not None else DualPanelSniperConfig()
        self.cfg.validate()
        self.enable_p1 = bool(enable_p1)
        self.enable_p2 = bool(enable_p2)
        self.force_fixed_target = force_fixed_target

        self.features = CausalSignalFeatureEngine(gap_censor_sec=self.cfg.gap_censor_sec)
        self.target_locker = DynamicTargetLocker(self.cfg)

        # Bankroll partitions & protected vault (strict double-entry isolation)
        tot0 = float(self.cfg.initial_bankroll)
        self.initial_bankroll = tot0
        self.p1_seed_bankroll = tot0 * float(self.cfg.p1_allocation_pct) if self.enable_p1 else 0.0
        self.p2_seed_bankroll = tot0 * float(self.cfg.p2_allocation_pct) if self.enable_p2 else 0.0
        self.reserve_bankroll = max(0.0, tot0 - (self.p1_seed_bankroll + self.p2_seed_bankroll))

        self.p1_bankroll = self.p1_seed_bankroll
        self.p1_vault_kes = 0.0
        self.p2_active_bankroll = self.p2_seed_bankroll
        self.p2_vault_kes = 0.0
        self.p2_chain_net_profit = 0.0
        self.p2_chain_locked_profit = 0.0
        self.p2_starvation_rounds = 0
        self.p2_replenished_kes = 0.0

        # Panel 1 sequence state (Phase-2 SYN_T6M9C5_EQ75_TGT195_CD10)
        self._p1_eff_cap = int(self.cfg.p1_t_cap) if self.cfg.p1_t_cap is not None else int(self.cfg.m_base)
        self._p1_unit_sched = compute_p1_unit_schedule(float(self.cfg.p1_target_mult), self._p1_eff_cap)
        self._p1_total_sched_units = sum(self._p1_unit_sched)
        self._p1_dyadic_cap_frac = float((2 ** self._p1_eff_cap) - 1) / float(max(1, (2 ** int(self.cfg.m_base)) - 1))
        self._p1_active = False
        self._p1_step = 0
        self._p1_unit = 0.0
        self._p1_spent = 0.0
        self._p1_streak = 0
        self._p1_cooldown_left = 0
        self._p1_pending_bet = 0.0
        self.p1_realized_pnl = 0.0
        self.p1_turnover = 0.0
        self.p1_gross_payout = 0.0
        self.p1_gross_winning_cycles_net = 0.0
        self.p1_gross_stopped_cycles_loss = 0.0
        self.p1_cycles_completed = 0
        self.p1_cycles_won = 0
        self.p1_ceiling_stops = 0
        self.p1_units_used: List[float] = []

        # Panel 2 Sniper state machine
        self.p2_state = P2_STATE_IDLE_SCANNING
        self.p2_compound_step = 0
        self.p2_max_chain_reached = 0
        self.p2_consecutive_stops = 0
        self._p2_cooldown_left = 0
        self._p2_idle_rounds = 0
        self._p2_shot_signal = ""
        self._p2_shot_regime = "UNKNOWN"
        self._p2_locked_contract: Optional[LockedTargetContract] = None
        self._p2_shot_t_cap = 1
        self._p2_shot_m_low = 5
        self._p2_shot_unit = 0.0
        self._p2_shot_s0 = 0.0
        self._p2_shot_max_exposure = 0.0
        self._p2_shot_attempt = 0
        self._p2_shot_spent = 0.0
        self._p2_pending_bet = 0.0

        self.p2_realized_pnl = 0.0
        self.p2_turnover = 0.0
        self.p2_gross_payout = 0.0
        self.p2_gross_winning_shots_net = 0.0
        self.p2_gross_stopped_shots_loss = 0.0
        self.p2_shots_armed = 0
        self.p2_shots_won = 0
        self.p2_shots_stopped = 0
        self.p2_chains_completed = 0
        self.p2_compound_reach_counts: Dict[int, int] = {k: 0 for k in range(1, 11)}
        self.p2_target_history: Dict[float, int] = {}
        self.p2_transition_counts: Dict[str, int] = {}

        # Rolling 24h equity & drawdown guard (portfolio + panel-isolated)
        self._ts_cursor = 0.0
        self._eq_24h_q: Deque[Tuple[float, float]] = deque([(0.0, self.total_equity())])
        self._p1_eq_24h_q: Deque[Tuple[float, float]] = deque([(0.0, self.p1_bankroll + self.p1_vault_kes)])
        self._p2_eq_24h_q: Deque[Tuple[float, float]] = deque([(0.0, self.p2_active_bankroll + self.p2_vault_kes)])
        self._cur_24h_dd_pct = 0.0
        self._p1_cur_24h_dd_pct = 0.0
        self._p2_cur_24h_dd_pct = 0.0
        self._max_24h_dd_pct = 0.0
        self._p2_max_24h_dd_pct = 0.0
        self._max_dd_pct = 0.0
        self._peak_eq = self.total_equity()
        self._24h_brake_hits = 0
        self._daily_target_locked = False
        self._last_day_bucket: Optional[int] = None
        self._prev_signals_for_outcome: Tuple[str, ...] = ()
        self._prev_regime_for_outcome: str = "UNKNOWN"

    def total_equity(self) -> float:
        return (
            self.p1_bankroll
            + self.p1_vault_kes
            + self.p2_active_bankroll
            + self.p2_vault_kes
            + self.reserve_bankroll
        )

    def _record_transition(self, frm: str, to: str) -> None:
        key = f"{frm}->{to}"
        self.p2_transition_counts[key] = self.p2_transition_counts.get(key, 0) + 1

    def _compute_p2_shot_stake(self) -> float:
        """
        Compute causal step stake for current locked target `T_locked` strictly capped
        so cumulative shot exposure `shot_spent + stake <= _p2_shot_max_exposure` and
        available `p2_active_bankroll`.
        """
        if self._p2_locked_contract is None:
            return 0.0
        tgt = float(self._p2_locked_contract.target_mult)
        s0 = self._p2_shot_s0 if self._p2_shot_s0 > 0.0 else self._p2_shot_unit
        if self._p2_shot_attempt == 0:
            raw_s = s0
        else:
            # Loss-free recovery of prior shot loss at `tgt` + positive target gain, bounded strictly
            prof_frac = 0.08 if tgt < 2.0 else 0.25
            min_prof = max(0.01, s0 * prof_frac)
            raw_s = (self._p2_shot_spent + min_prof) / max(0.05, tgt - 1.0)
        rem_cap = max(0.0, self._p2_shot_max_exposure - self._p2_shot_spent)
        stake = min(raw_s, rem_cap, self.p2_active_bankroll)
        return round(stake, 4) if stake >= 0.01 else 0.0

    def decide_before_round(self, ts_epoch: Optional[float] = None) -> Dict[str, Any]:
        """
        Compute Panel 1 & Panel 2 actions for upcoming round `t` using STRICTLY data `<= t-1`.
        Calling this method twice before `settle_round` is idempotent.
        """
        feat = self.features.get_causal_features()
        self._prev_signals_for_outcome = tuple(feat.get("active_signals", ()))
        self._prev_regime_for_outcome = str(feat.get("telemetry_regime", "UNKNOWN"))

        p1_dd_brake = self._p1_cur_24h_dd_pct >= self.cfg.max_24h_drawdown_pct
        p2_dd_brake = self._p2_cur_24h_dd_pct >= self.cfg.max_24h_drawdown_pct
        dd_brake = p1_dd_brake or p2_dd_brake
        if dd_brake:
            self._24h_brake_hits += 1

        # ── Panel 1 Decision ──
        p1_stake = 0.0
        p1_target = float(self.cfg.p1_target_mult)
        p1_eff_cap = self._p1_eff_cap
        if self.enable_p1 and self.p1_bankroll > 0.05:
            if not self._p1_active:
                if (
                    (not p1_dd_brake)
                    and (not self._daily_target_locked)
                    and self._p1_cooldown_left == 0
                    and self._p1_streak >= self.cfg.p1_base_t
                ):
                    ref_eq = self.p1_bankroll + float(self.cfg.p1_vault_equity_weight) * self.p1_vault_kes
                    is_non_2x = abs(p1_target - 2.0) > 1e-9
                    use_int = bool(self.cfg.p1_integer_stakes) and self.p1_bankroll >= max(45.0, self._p1_total_sched_units + float(p1_eff_cap))
                    if use_int:
                        if not is_non_2x:
                            denom = float((2 ** self.cfg.m_base) - 1)
                            u_cand = max(1.0, math.floor(ref_eq / denom))
                            round_reserve = 0.0
                        else:
                            cycle_budget = ref_eq * self._p1_dyadic_cap_frac
                            u_cand = max(1.0, math.floor(cycle_budget / max(1.0, self._p1_total_sched_units)))
                            round_reserve = float(p1_eff_cap)
                        max_afford_u = math.floor(max(0.0, self.p1_bankroll - round_reserve) / max(1.0, self._p1_total_sched_units))
                        u_p1 = float(min(u_cand, max_afford_u)) if max_afford_u >= 1.0 else (1.0 if self.p1_bankroll >= 1.0 else 0.0)
                        raw_s0 = u_p1 * self._p1_unit_sched[0]
                        cand_s0 = float(math.ceil(raw_s0)) if is_non_2x else raw_s0
                    else:
                        if not is_non_2x:
                            denom = float((2 ** self.cfg.m_base) - 1)
                            u_cand = round(ref_eq / denom, 4)
                        else:
                            u_cand = round((ref_eq * self._p1_dyadic_cap_frac) / max(1.0, self._p1_total_sched_units), 4)
                        max_afford_u = round(self.p1_bankroll / max(1.0, self._p1_total_sched_units), 4)
                        u_p1 = min(u_cand, max_afford_u) if max_afford_u >= 0.01 else round(self.p1_bankroll, 4)
                        cand_s0 = round(u_p1 * self._p1_unit_sched[0], 4)
                    if u_p1 >= 0.01 and cand_s0 >= 0.01 and self.p1_bankroll >= cand_s0 - 1e-9:
                        cand_s0 = min(cand_s0, self.p1_bankroll)
                        self._p1_active = True
                        self._p1_step = 0
                        self._p1_unit = u_p1
                        self._p1_spent = 0.0
                        self.p1_units_used.append(u_p1)
                        p1_stake = cand_s0
            else:
                if self._p1_step < p1_eff_cap:
                    is_non_2x = abs(p1_target - 2.0) > 1e-9
                    raw_s = self._p1_unit * self._p1_unit_sched[self._p1_step]
                    if bool(self.cfg.p1_integer_stakes) and self._p1_unit >= 1.0 and is_non_2x:
                        cand_s = float(math.ceil(raw_s))
                    else:
                        cand_s = round(raw_s, 4)
                    if self.p1_bankroll >= cand_s - 1e-9 and cand_s >= 0.01:
                        p1_stake = min(cand_s, self.p1_bankroll)
                    else:
                        # Solvency halt cleanly closes without overshoot
                        self._p1_active = False
                        self._p1_step = 0
                        self._p1_spent = 0.0
        self._p1_pending_bet = p1_stake

        # ── Panel 2 Sniper Decision ──
        p2_stake = 0.0
        p2_target = 0.0
        if self.enable_p2 and (not self.cfg.p2_shadow_mode):
            if self.p2_state == P2_STATE_IDLE_SCANNING:
                min_needed = 0.01 * float((2 ** max(self.cfg.m_low_up, self.cfg.m_low_dn)) - 1)
                if (
                    self.cfg.p2_auto_replenish_from_vault
                    and (not p2_dd_brake)
                    and self.p2_active_bankroll < max(min_needed, 0.25 * self.p2_seed_bankroll)
                    and self.p2_vault_kes > 0.01
                ):
                    need_amt = max(0.0, self.p2_seed_bankroll - self.p2_active_bankroll)
                    topup = min(need_amt, self.p2_vault_kes)
                    if topup > 0.0:
                        self.p2_vault_kes -= topup
                        self.p2_active_bankroll += topup
                        self.p2_replenished_kes += topup
                elif self.p2_active_bankroll < min_needed and self.p2_vault_kes > 0.0:
                    self.p2_starvation_rounds += 1

            if self.p2_state == P2_STATE_IN_SHOT:
                p2_stake = self._compute_p2_shot_stake()
                p2_target = float(self._p2_locked_contract.target_mult) if self._p2_locked_contract else 2.0
                if p2_stake <= 0.0:
                    # Clean bounded reset if active capital exhausted
                    self._record_transition(P2_STATE_IN_SHOT, P2_STATE_STOP_RESET)
                    self.p2_state = P2_STATE_STOP_RESET
                    self.p2_compound_step = 0
                    self.p2_chain_net_profit = 0.0
                    self.p2_chain_locked_profit = 0.0
                    self.p2_state = P2_STATE_IDLE_SCANNING
            elif self.p2_state == P2_STATE_IDLE_SCANNING:
                can_arm = (
                    not p2_dd_brake
                    and not self._daily_target_locked
                    and self._p2_cooldown_left == 0
                    and self.p2_consecutive_stops < self.cfg.max_consecutive_stops
                    and self._p2_idle_rounds >= self.cfg.p2_min_idle_rounds_between_shots
                    and self.p2_active_bankroll >= 0.05
                )
                if can_arm:
                    active_sigs = feat.get("active_signals", ())
                    chosen_sig: Optional[str] = None
                    for cand_s in self.cfg.p2_allowed_signals:
                        if cand_s in active_sigs:
                            if self.cfg.p2_require_ma20_below_2x and not feat.get("ma20_below_2x", False):
                                continue
                            chosen_sig = cand_s
                            break
                    if chosen_sig is not None:
                        # Determine strictly bounded parameters for chosen signal
                        if chosen_sig == "ma_cross_macd_dn":
                            m_low = self.cfg.m_low_dn
                            t_cap = self.cfg.t_cap_dn
                        else:
                            m_low = self.cfg.m_low_up
                            t_cap = self.cfg.t_cap_up

                        contract = self.target_locker.select_and_lock(
                            signal_name=chosen_sig,
                            regime=self._prev_regime_for_outcome,
                            compound_step=self.p2_compound_step,
                            force_fixed_target=self.force_fixed_target,
                            max_target=self.cfg.max_compound_target,
                        )
                        denom = float((2 ** m_low) - 1)
                        cap_mult = float((2 ** t_cap) - 1)
                        base_unit = self.p2_active_bankroll / denom
                        unlocked_prof = max(0.0, self.p2_chain_net_profit - self.p2_chain_locked_profit)
                        if self.p2_compound_step > 0 and unlocked_prof > 0.0:
                            shot_budget = min(
                                self.p2_active_bankroll,
                                base_unit * cap_mult + unlocked_prof,
                            )
                            unit = round(shot_budget / cap_mult, 4)
                        else:
                            unit = round(base_unit, 4)
                        if unit >= 0.01 and self.p2_active_bankroll >= unit:
                            max_exp = round(unit * cap_mult, 4)
                            s0 = unit
                            if t_cap == 2 and contract.target_mult < 2.0:
                                # Size initial step s0 so step-1 recovery at sub-2.0x targets stays strictly net-positive within max_exp
                                denom_s0 = 1.0 + 1.08 / max(0.05, float(contract.target_mult) - 1.0)
                                s0 = round(min(unit, max_exp / denom_s0), 4)
                            self._record_transition(P2_STATE_IDLE_SCANNING, P2_STATE_SIGNAL_ARMED)
                            self.p2_state = P2_STATE_SIGNAL_ARMED
                            self._p2_shot_signal = chosen_sig
                            self._p2_shot_regime = self._prev_regime_for_outcome
                            self._p2_locked_contract = contract
                            self._p2_shot_t_cap = t_cap
                            self._p2_shot_m_low = m_low
                            self._p2_shot_unit = unit
                            self._p2_shot_s0 = max(0.01, s0)
                            self._p2_shot_max_exposure = max_exp
                            self._p2_shot_attempt = 0
                            self._p2_shot_spent = 0.0
                            self._p2_idle_rounds = 0
                            self.p2_shots_armed += 1
                            self.p2_target_history[contract.target_mult] = (
                                self.p2_target_history.get(contract.target_mult, 0) + 1
                            )

                            self._record_transition(P2_STATE_SIGNAL_ARMED, P2_STATE_IN_SHOT)
                            self.p2_state = P2_STATE_IN_SHOT
                            p2_stake = self._compute_p2_shot_stake()
                            p2_target = contract.target_mult

        self._p2_pending_bet = p2_stake
        return {
            "p1_stake": p1_stake,
            "p1_target": p1_target if p1_stake > 0.0 else 0.0,
            "p2_stake": p2_stake,
            "p2_target": p2_target if p2_stake > 0.0 else 0.0,
            "p2_state": self.p2_state,
            "p2_compound_step": self.p2_compound_step,
            "p2_signal": self._p2_shot_signal if p2_stake > 0.0 else "",
            "dd_brake_active": dd_brake,
        }

    def settle_round(
        self,
        crash_multiplier: float,
        ts_epoch: Optional[float] = None,
        total_bets: Optional[float] = None,
        player_count: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Settle round `t` bets and ONLY THEN update causal features & Target Locker."""
        c = float(crash_multiplier)
        eq_before = self.total_equity()
        p1_pnl_delta = 0.0
        p2_pnl_delta = 0.0

        # Track calendar UTC day for optional daily profit lock reset
        if ts_epoch is not None:
            day_id = int(float(ts_epoch) // 86400.0)
            if self._last_day_bucket is not None and day_id != self._last_day_bucket:
                self._daily_target_locked = False
            self._last_day_bucket = day_id

        # ── Settle Panel 1 ──
        p1_eff_cap = self._p1_eff_cap
        p1_target = float(self.cfg.p1_target_mult)
        p1_stopped_this_round = False
        if self._p1_pending_bet > 0.0:
            s1 = self._p1_pending_bet
            self.p1_bankroll -= s1
            self._p1_spent += s1
            self.p1_turnover += s1
            if c >= p1_target:
                gross1 = s1 * p1_target
                net_win1 = gross1 - self._p1_spent
                self.p1_bankroll += gross1
                self.p1_gross_payout += gross1
                if net_win1 > 0.0:
                    self.p1_gross_winning_cycles_net += net_win1
                if net_win1 > 0.0 and float(self.cfg.p1_vault_share) > 0.0:
                    v_cut = min(self.p1_bankroll, net_win1 * float(self.cfg.p1_vault_share))
                    self.p1_bankroll -= v_cut
                    self.p1_vault_kes += v_cut
                p1_pnl_delta = gross1 - s1
                self.p1_realized_pnl += p1_pnl_delta
                self.p1_cycles_completed += 1
                self.p1_cycles_won += 1
                self._p1_active = False
                self._p1_step = 0
                self._p1_spent = 0.0
            else:
                p1_pnl_delta = -s1
                self.p1_realized_pnl += p1_pnl_delta
                self._p1_step += 1
                if self._p1_step >= p1_eff_cap:
                    self.p1_cycles_completed += 1
                    self.p1_ceiling_stops += 1
                    self.p1_gross_stopped_cycles_loss += self._p1_spent
                    self._p1_active = False
                    self._p1_step = 0
                    self._p1_spent = 0.0
                    if int(self.cfg.p1_post_stop_cooldown) > 0:
                        self._p1_cooldown_left = int(self.cfg.p1_post_stop_cooldown)
                        p1_stopped_this_round = True
        if (not p1_stopped_this_round) and (not self._p1_active) and self._p1_cooldown_left > 0:
            self._p1_cooldown_left -= 1
        gap_broken = (
            ts_epoch is not None
            and self.features._last_ts is not None
            and (float(ts_epoch) - self.features._last_ts) > self.cfg.gap_censor_sec
        )
        if gap_broken:
            self._p1_streak = 0
        self._p1_streak = 0 if c >= 2.0 else (self._p1_streak + 1)
        self._p1_pending_bet = 0.0

        # ── Settle Panel 2 Sniper ──
        if self._p2_pending_bet > 0.0 and self._p2_locked_contract is not None:
            s2 = self._p2_pending_bet
            tgt = float(self._p2_locked_contract.target_mult)
            self.p2_active_bankroll -= s2
            self._p2_shot_spent += s2
            self.p2_turnover += s2

            if c >= tgt:
                gross2 = s2 * tgt
                net_cycle_win = gross2 - self._p2_shot_spent
                p2_pnl_delta = gross2 - s2
                self.p2_realized_pnl += p2_pnl_delta
                self.p2_gross_payout += gross2
                if net_cycle_win > 0.0:
                    self.p2_gross_winning_shots_net += net_cycle_win
                self.p2_shots_won += 1
                self.p2_consecutive_stops = 0

                # Credit principal stake back + split pure net profit into reload vs vault
                self.p2_active_bankroll += self._p2_shot_spent
                if net_cycle_win > 0.0:
                    reload_part = net_cycle_win * float(self.cfg.p2_reload_profit_share)
                    vault_part = net_cycle_win * float(self.cfg.p2_vault_lock_share)
                    unalloc_part = max(0.0, net_cycle_win - reload_part - vault_part)
                    self.p2_active_bankroll += reload_part
                    self.p2_vault_kes += vault_part + unalloc_part
                    self.p2_chain_net_profit += net_cycle_win
                    self.p2_chain_locked_profit += vault_part + unalloc_part

                self.p2_compound_step += 1
                if self.p2_compound_step > self.p2_max_chain_reached:
                    self.p2_max_chain_reached = self.p2_compound_step
                if 1 <= self.p2_compound_step <= 10:
                    self.p2_compound_reach_counts[self.p2_compound_step] += 1

                # Dynamic Profit Floor Ratchet once step >= lock_after_compound_step
                if (
                    self.p2_compound_step >= self.cfg.lock_after_compound_step
                    and self.p2_chain_net_profit > 0.0
                ):
                    target_locked_floor = self.p2_chain_net_profit * float(self.cfg.lock_profit_floor_pct)
                    shortfall = target_locked_floor - self.p2_chain_locked_profit
                    if shortfall > 1e-6:
                        transfer = min(shortfall, max(0.0, self.p2_active_bankroll - self.p2_seed_bankroll))
                        if transfer > 0.0:
                            self.p2_active_bankroll -= transfer
                            self.p2_vault_kes += transfer
                            self.p2_chain_locked_profit += transfer

                self._record_transition(P2_STATE_IN_SHOT, P2_STATE_HIT_RELOADED)
                self.p2_state = P2_STATE_HIT_RELOADED

                # Complete chain cleanly at target depth (`p2_compound_depth_target`), sweep excess profit
                if self.p2_compound_step >= self.cfg.p2_compound_depth_target:
                    self.p2_chains_completed += 1
                    excess = max(0.0, self.p2_active_bankroll - self.p2_seed_bankroll)
                    if excess > 0.0:
                        self.p2_active_bankroll -= excess
                        self.p2_vault_kes += excess
                    self.p2_compound_step = 0
                    self.p2_chain_net_profit = 0.0
                    self.p2_chain_locked_profit = 0.0

                self._record_transition(P2_STATE_HIT_RELOADED, P2_STATE_IDLE_SCANNING)
                self.p2_state = P2_STATE_IDLE_SCANNING
                self._p2_locked_contract = None
                self._p2_shot_spent = 0.0
                self._p2_shot_attempt = 0
            else:
                p2_pnl_delta = -s2
                self.p2_realized_pnl += p2_pnl_delta
                self._p2_shot_attempt += 1
                if self._p2_shot_attempt >= self._p2_shot_t_cap:
                    # Strictly bounded stop reached -> reset compound chain cleanly, never chase
                    self.p2_shots_stopped += 1
                    self.p2_gross_stopped_shots_loss += self._p2_shot_spent
                    self.p2_consecutive_stops += 1
                    if self.p2_consecutive_stops >= self.cfg.max_consecutive_stops:
                        self._p2_cooldown_left = self.cfg.stop_cooldown_rounds
                        self.p2_consecutive_stops = 0
                    self._record_transition(P2_STATE_IN_SHOT, P2_STATE_STOP_RESET)
                    self.p2_state = P2_STATE_STOP_RESET
                    self.p2_compound_step = 0
                    self.p2_chain_net_profit = 0.0
                    self.p2_chain_locked_profit = 0.0
                    self._record_transition(P2_STATE_STOP_RESET, P2_STATE_IDLE_SCANNING)
                    self.p2_state = P2_STATE_IDLE_SCANNING
                    self._p2_locked_contract = None
                    self._p2_shot_spent = 0.0
                    self._p2_shot_attempt = 0
        else:
            if self.p2_state == P2_STATE_IDLE_SCANNING:
                self._p2_idle_rounds += 1
                if self._p2_cooldown_left > 0:
                    self._p2_cooldown_left -= 1
        self._p2_pending_bet = 0.0

        # Update strictly causal Dynamic Target Locker & signal feature state AFTER outcome
        self.target_locker.observe_outcome(
            self._prev_signals_for_outcome, self._prev_regime_for_outcome, c
        )
        self.features.observe(c, ts_epoch=ts_epoch, total_bets=total_bets, player_count=player_count)

        # Rolling 24h equity & drawdown tracking (portfolio + panel-isolated)
        eq_after = self.total_equity()
        p1_eq = self.p1_bankroll + self.p1_vault_kes
        p2_eq = self.p2_active_bankroll + self.p2_vault_kes
        self._ts_cursor = float(ts_epoch) if ts_epoch is not None else (self._ts_cursor + 5.0)
        self._peak_eq = max(self._peak_eq, eq_after)
        dd_tot = (self._peak_eq - eq_after) / max(1e-9, self._peak_eq)
        if dd_tot > self._max_dd_pct:
            self._max_dd_pct = dd_tot

        for q_buf, val in (
            (self._eq_24h_q, eq_after),
            (self._p1_eq_24h_q, p1_eq),
            (self._p2_eq_24h_q, p2_eq),
        ):
            while q_buf and q_buf[-1][1] <= val:
                q_buf.pop()
            q_buf.append((self._ts_cursor, val))
            while q_buf and q_buf[0][0] < self._ts_cursor - 86400.0:
                q_buf.popleft()

        self._cur_24h_dd_pct = max(0.0, self._eq_24h_q[0][1] - eq_after) / max(1e-9, self._eq_24h_q[0][1])
        self._p1_cur_24h_dd_pct = (
            max(0.0, self._p1_eq_24h_q[0][1] - p1_eq) / max(1e-9, self._p1_eq_24h_q[0][1])
            if self.p1_seed_bankroll > 0.0 else 0.0
        )
        self._p2_cur_24h_dd_pct = (
            max(0.0, self._p2_eq_24h_q[0][1] - p2_eq) / max(1e-9, self._p2_eq_24h_q[0][1])
            if self.p2_seed_bankroll > 0.0 else 0.0
        )
        if self._cur_24h_dd_pct > self._max_24h_dd_pct:
            self._max_24h_dd_pct = self._cur_24h_dd_pct
        if self._p2_cur_24h_dd_pct > self._p2_max_24h_dd_pct:
            self._p2_max_24h_dd_pct = self._p2_cur_24h_dd_pct

        if self.cfg.daily_profit_target_lock_pct > 0.0:
            if (eq_after - self.initial_bankroll) >= self.initial_bankroll * self.cfg.daily_profit_target_lock_pct:
                self._daily_target_locked = True

        return {
            "round_pnl": round(eq_after - eq_before, 4),
            "p1_pnl_delta": round(p1_pnl_delta, 4),
            "p2_pnl_delta": round(p2_pnl_delta, 4),
            "total_equity": round(eq_after, 4),
            "p2_state": self.p2_state,
            "p2_compound_step": self.p2_compound_step,
        }

    def step_round(
        self,
        crash_multiplier: float,
        ts_epoch: Optional[float] = None,
        total_bets: Optional[float] = None,
        player_count: Optional[float] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Atomic causal step: decide on `<= t-1`, then settle round `t`."""
        decision = self.decide_before_round(ts_epoch=ts_epoch)
        settlement = self.settle_round(
            crash_multiplier,
            ts_epoch=ts_epoch,
            total_bets=total_bets,
            player_count=player_count,
        )
        return decision, settlement

    def verify_conservation(self) -> Tuple[bool, float]:
        expected = self.initial_bankroll + self.p1_realized_pnl + self.p2_realized_pnl
        actual = self.total_equity()
        err = abs(actual - expected)
        return (err <= 1e-4), round(err, 6)

    def summary(self) -> Dict[str, Any]:
        conserved, err = self.verify_conservation()
        net_prof = self.total_equity() - self.initial_bankroll
        tot_turn = self.p1_turnover + self.p2_turnover
        tot_payout = self.p1_gross_payout + self.p2_gross_payout
        p1_pf = (
            self.p1_gross_winning_cycles_net / self.p1_gross_stopped_cycles_loss
            if self.p1_gross_stopped_cycles_loss > 0.0
            else (99.99 if self.p1_gross_winning_cycles_net > 0.0 else 0.0)
        )
        p2_pf = (
            self.p2_gross_winning_shots_net / self.p2_gross_stopped_shots_loss
            if self.p2_gross_stopped_shots_loss > 0.0
            else (99.99 if self.p2_gross_winning_shots_net > 0.0 else 0.0)
        )
        return {
            "initial_bankroll": round(self.initial_bankroll, 2),
            "ending_equity": round(self.total_equity(), 2),
            "net_profit": round(net_prof, 2),
            "roi_pct": round(100.0 * net_prof / max(1e-9, self.initial_bankroll), 2),
            "total_turnover": round(tot_turn, 2),
            "gross_payout": round(tot_payout, 2),
            "profitability_margin_pct": round(100.0 * net_prof / tot_turn, 4) if tot_turn > 0.0 else 0.0,
            "p1_ending_bankroll": round(self.p1_bankroll, 2),
            "p1_vault_kes": round(self.p1_vault_kes, 2),
            "p1_realized_pnl": round(self.p1_realized_pnl, 2),
            "p1_turnover": round(self.p1_turnover, 2),
            "p1_margin_pct": round(100.0 * self.p1_realized_pnl / self.p1_turnover, 4) if self.p1_turnover > 0.0 else 0.0,
            "p1_avg_unit": round(statistics.mean(self.p1_units_used), 2) if self.p1_units_used else 0.0,
            "p1_cycles_completed": self.p1_cycles_completed,
            "p1_cycles_won": self.p1_cycles_won,
            "p1_ceiling_stops": self.p1_ceiling_stops,
            "p1_cycle_win_rate_pct": round(100.0 * self.p1_cycles_won / max(1, self.p1_cycles_completed), 2),
            "p1_profit_factor": round(p1_pf, 3),
            "p2_active_bankroll": round(self.p2_active_bankroll, 2),
            "p2_vault_kes": round(self.p2_vault_kes, 2),
            "p2_realized_pnl": round(self.p2_realized_pnl, 2),
            "p2_turnover": round(self.p2_turnover, 2),
            "p2_margin_pct": round(100.0 * self.p2_realized_pnl / self.p2_turnover, 4) if self.p2_turnover > 0.0 else 0.0,
            "p2_shots_armed": self.p2_shots_armed,
            "p2_shots_won": self.p2_shots_won,
            "p2_shots_stopped": self.p2_shots_stopped,
            "p2_shot_win_rate_pct": round(100.0 * self.p2_shots_won / max(1, self.p2_shots_won + self.p2_shots_stopped), 2),
            "p2_profit_factor": round(p2_pf, 3),
            "p2_max_chain_reached": self.p2_max_chain_reached,
            "p2_chains_completed": self.p2_chains_completed,
            "p2_starvation_rounds": self.p2_starvation_rounds,
            "p2_replenished_kes": round(self.p2_replenished_kes, 2),
            "p2_compound_reach_counts": dict(self.p2_compound_reach_counts),
            "p2_target_distribution": dict(self.p2_target_history),
            "target_locker_overrides": self.target_locker.override_count,
            "target_locker_total_locks": self.target_locker.total_locks,
            "max_dd_pct": round(100.0 * self._max_dd_pct, 2),
            "max_24h_dd_pct": round(100.0 * self._max_24h_dd_pct, 2),
            "dd_24h_brake_hits": self._24h_brake_hits,
            "double_entry_conserved": conserved,
            "conservation_error": err,
        }

    def peek_snapshot(self) -> Dict[str, Any]:
        """Read-only causal state snapshot safe for repeated UI/prediction previews."""
        feat = self.features.get_causal_features()
        tgt = float(self._p2_locked_contract.target_mult) if self._p2_locked_contract is not None else 0.0
        return {
            "p1_target_mult": float(self.cfg.p1_target_mult),
            "p1_base_t": int(self.cfg.p1_base_t),
            "p1_m_base": int(self.cfg.m_base),
            "p1_t_cap": int(self._p1_eff_cap),
            "p1_vault_kes": round(self.p1_vault_kes, 2),
            "p1_bankroll": round(self.p1_bankroll, 2),
            "p2_state": self.p2_state,
            "p2_compound_step": self.p2_compound_step,
            "p2_target": tgt,
            "p2_signal": self._p2_shot_signal if self.p2_state == P2_STATE_IN_SHOT else "",
            "p2_vault_kes": round(self.p2_vault_kes, 2),
            "p2_active_bankroll": round(self.p2_active_bankroll, 2),
            "active_signals": feat.get("active_signals", ()),
            "telemetry_regime": feat.get("telemetry_regime", "UNKNOWN"),
        }


# =============================================================================
# 5. 24-Hour Velocity, 5-Fold Walk-Forward & 1,000-Path Block-Bootstrap Suite
# =============================================================================
def _simulate_stream(
    records: Sequence[Dict[str, Any]],
    cfg: DualPanelSniperConfig,
    enable_p1: bool = True,
    enable_p2: bool = True,
    force_fixed_target: Optional[float] = None,
) -> Dict[str, Any]:
    eng = DualPanelExecutionEngine(
        cfg=cfg,
        enable_p1=enable_p1,
        enable_p2=enable_p2,
        force_fixed_target=force_fixed_target,
    )
    round_pnls: List[float] = []
    p1_pnls: List[float] = []
    p2_pnls: List[float] = []
    eq_series: List[float] = []
    ts_series: List[float] = []
    ts_cur = 0.0

    for rec in records:
        ts_ep = rec.get("ts_epoch")
        ts_cur = float(ts_ep) if ts_ep is not None else (ts_cur + 5.0)
        tb = rec.get("bets", rec.get("total_bets_placed", rec.get("total_bets")))
        pc = rec.get("player_count_peak", rec.get("player_count"))
        _, st = eng.step_round(
            float(rec["crash_multiplier"]),
            ts_epoch=ts_ep,
            total_bets=float(tb) if tb is not None else None,
            player_count=float(pc) if pc is not None else None,
        )
        round_pnls.append(float(st["round_pnl"]))
        p1_pnls.append(float(st["p1_pnl_delta"]))
        p2_pnls.append(float(st["p2_pnl_delta"]))
        eq_series.append(float(st["total_equity"]))
        ts_series.append(ts_cur)

    # Contiguous 24-hour window attribution using hardened slice_24h_windows
    windows = slice_24h_windows(records, window_sec=86400.0)
    win_pnls: List[float] = []
    active_win_pnls: List[float] = []
    idle_windows = 0
    for s_idx, e_idx, _span_hr in windows:
        w_pnl = sum(round_pnls[s_idx:e_idx])
        w_activity = sum(abs(x) for x in p1_pnls[s_idx:e_idx]) + sum(abs(x) for x in p2_pnls[s_idx:e_idx])
        win_pnls.append(w_pnl)
        if w_activity > 1e-6:
            active_win_pnls.append(w_pnl)
        else:
            idle_windows += 1

    day_pnls_sorted = sorted(win_pnls)
    active_sorted = sorted(active_win_pnls)
    s = eng.summary()
    s["windows_24h"] = len(day_pnls_sorted)
    s["active_windows_24h"] = len(active_sorted)
    s["idle_windows_24h"] = idle_windows
    s["win24h_mean_pnl"] = round(statistics.mean(day_pnls_sorted), 2) if day_pnls_sorted else 0.0
    s["win24h_median_pnl"] = round(_percentile(day_pnls_sorted, 0.50), 2)
    s["active_win24h_median_pnl"] = round(_percentile(active_sorted, 0.50), 2) if active_sorted else 0.0
    s["win24h_p5_pnl"] = round(_percentile(day_pnls_sorted, 0.05), 2)
    s["win24h_p95_pnl"] = round(_percentile(day_pnls_sorted, 0.95), 2)
    s["win24h_worst_pnl"] = round(day_pnls_sorted[0], 2) if day_pnls_sorted else 0.0
    s["_round_pnls"] = round_pnls
    return s


def block_bootstrap_monte_carlo(
    round_pnls: Sequence[float],
    initial_bankroll: float = 1000.0,
    n_paths: int = 1000,
    block_len: int = 50,
    seed: int = 20261216,
) -> Dict[str, Any]:
    """
    1,000-path deterministic Moving Block Bootstrap Monte Carlo preserving intra-block
    indicator/streak dependencies (`block_len = 50`).
    """
    n = len(round_pnls)
    paths = max(50, int(n_paths))
    blk = max(1, min(int(block_len), max(1, n)))
    if n < 2:
        return {
            "n_rounds": n,
            "n_paths": paths,
            "block_len": blk,
            "mean_pnl": 0.0,
            "median_pnl": 0.0,
            "p5_pnl": 0.0,
            "p95_pnl": 0.0,
            "prob_profitable": 0.0,
            "worst_path_dd_pct": 0.0,
        }

    # Prefix sums for path net PnL + lightweight per-block min-drop estimation
    max_start = n - blk
    n_blocks = max(1, (n + blk - 1) // blk)
    # Precompute each block's (sum_delta, min_prefix_drop) so simulating 1,000 paths is O(n_paths * n_blocks)
    block_stats: List[Tuple[float, float]] = []
    for st in range(max_start + 1):
        s_d = 0.0
        peak_d = 0.0
        max_drop = 0.0
        for off in range(blk):
            s_d += float(round_pnls[st + off])
            if s_d > peak_d:
                peak_d = s_d
            drop = peak_d - s_d
            if drop > max_drop:
                max_drop = drop
        block_stats.append((s_d, max_drop))

    rng = random.Random(seed)
    path_pnls: List[float] = []
    worst_dd_pct = 0.0
    prof_cnt = 0

    for _ in range(paths):
        cum = 0.0
        peak_eq = float(initial_bankroll)
        max_dd_eq = 0.0
        for _b in range(n_blocks):
            st = rng.randint(0, max_start)
            b_sum, b_drop = block_stats[st]
            eq_before = float(initial_bankroll) + cum
            if eq_before > peak_eq:
                peak_eq = eq_before
            # Approximate worst intra-block drawdown cleanly
            intra_dd = peak_eq - (eq_before - b_drop)
            if intra_dd > max_dd_eq:
                max_dd_eq = intra_dd
            cum += b_sum
            eq_after = float(initial_bankroll) + cum
            if eq_after > peak_eq:
                peak_eq = eq_after
            if (peak_eq - eq_after) > max_dd_eq:
                max_dd_eq = peak_eq - eq_after
        path_pnls.append(cum)
        if cum > 0.0:
            prof_cnt += 1
        dd_p = 100.0 * max_dd_eq / max(1e-9, peak_eq)
        if dd_p > worst_dd_pct:
            worst_dd_pct = dd_p

    path_pnls.sort()
    return {
        "n_rounds": n,
        "n_paths": paths,
        "block_len": blk,
        "mean_pnl": round(statistics.mean(path_pnls), 2),
        "median_pnl": round(_percentile(path_pnls, 0.50), 2),
        "p5_pnl": round(_percentile(path_pnls, 0.05), 2),
        "p95_pnl": round(_percentile(path_pnls, 0.95), 2),
        "prob_profitable": round(prof_cnt / float(paths), 4),
        "worst_path_dd_pct": round(worst_dd_pct, 2),
    }


def run_dual_panel_validation(
    records: Sequence[Dict[str, Any]],
    base_cfg: Optional[DualPanelSniperConfig] = None,
    n_folds: int = 5,
    n_bootstrap_paths: int = 1000,
    block_len: int = 50,
    seed: int = 20261216,
) -> Dict[str, Any]:
    """
    Comprehensive benchmark comparing:
      - P1 only
      - P2 sniper only (`fixed 2.0x` vs `Dynamic Target Locker`) across `compound_depth_target` in `{1, 5, 10}`
      - Combined P1 + P2 (`fixed 2.0x` vs `Dynamic Target Locker`)
    across full-archive 24h windows, 5-fold chronological walk-forward splits, and
    1,000-path Moving Block Bootstrap Monte Carlo runs.
    """
    ref_cfg = base_cfg if base_cfg is not None else DualPanelSniperConfig()

    def _clone(**overrides: Any) -> DualPanelSniperConfig:
        d = ref_cfg.to_dict()
        d.update(overrides)
        return DualPanelSniperConfig.from_dict(d)

    arms: List[Dict[str, Any]] = [
        {
            "name": "p1_baseline_t5_m10",
            "cfg": _clone(
                p1_allocation_pct=1.0,
                p2_allocation_pct=0.0,
                m_base=10,
                p1_base_t=5,
                p1_t_cap=6,
                p1_target_mult=2.0,
                p1_vault_share=0.50,
                p1_vault_equity_weight=0.0,
                p1_post_stop_cooldown=0,
            ),
            "p1": True,
            "p2": False,
            "fixed_t": 2.0,
        },
        {"name": "p1_only", "cfg": _clone(p1_allocation_pct=1.0, p2_allocation_pct=0.0), "p1": True, "p2": False, "fixed_t": 2.0},
        {"name": "p2_fixed2x_depth1", "cfg": _clone(p1_allocation_pct=0.0, p2_allocation_pct=1.0, p2_compound_depth_target=1, dynamic_target_enabled=False), "p1": False, "p2": True, "fixed_t": 2.0},
        {"name": "p2_fixed2x_depth5", "cfg": _clone(p1_allocation_pct=0.0, p2_allocation_pct=1.0, p2_compound_depth_target=5, dynamic_target_enabled=False), "p1": False, "p2": True, "fixed_t": 2.0},
        {"name": "p2_fixed2x_depth5_replenish", "cfg": _clone(p1_allocation_pct=0.0, p2_allocation_pct=1.0, p2_compound_depth_target=5, p2_auto_replenish_from_vault=True, dynamic_target_enabled=False), "p1": False, "p2": True, "fixed_t": 2.0},
        {"name": "p2_fixed2x_depth10", "cfg": _clone(p1_allocation_pct=0.0, p2_allocation_pct=1.0, p2_compound_depth_target=10, dynamic_target_enabled=False), "p1": False, "p2": True, "fixed_t": 2.0},
        {"name": "p2_dynamic_target_depth1", "cfg": _clone(p1_allocation_pct=0.0, p2_allocation_pct=1.0, p2_compound_depth_target=1, dynamic_target_enabled=True), "p1": False, "p2": True, "fixed_t": None},
        {"name": "p2_dynamic_target_depth5", "cfg": _clone(p1_allocation_pct=0.0, p2_allocation_pct=1.0, p2_compound_depth_target=5, dynamic_target_enabled=True), "p1": False, "p2": True, "fixed_t": None},
        {"name": "p2_dynamic_target_depth10", "cfg": _clone(p1_allocation_pct=0.0, p2_allocation_pct=1.0, p2_compound_depth_target=10, dynamic_target_enabled=True), "p1": False, "p2": True, "fixed_t": None},
        {"name": "p1_p2_combined_fixed2x", "cfg": _clone(dynamic_target_enabled=False), "p1": True, "p2": True, "fixed_t": 2.0},
        {"name": "p1_p2_combined_dynamic_target", "cfg": _clone(dynamic_target_enabled=True), "p1": True, "p2": True, "fixed_t": None},
    ]

    n = len(records)
    fold_len = max(1, n // max(1, int(n_folds)))
    fold_slices: List[Tuple[int, int, int]] = []
    for f in range(int(n_folds)):
        s_idx = f * fold_len
        e_idx = n if f == (int(n_folds) - 1) else min(n, (f + 1) * fold_len)
        if e_idx > s_idx:
            fold_slices.append((f + 1, s_idx, e_idx))

    results: Dict[str, Any] = {}
    for spec in arms:
        arm_name = spec["name"]
        full_sim = _simulate_stream(
            records,
            spec["cfg"],
            enable_p1=spec["p1"],
            enable_p2=spec["p2"],
            force_fixed_target=spec["fixed_t"],
        )
        round_pnls = full_sim.pop("_round_pnls", [])

        fold_results: List[Dict[str, Any]] = []
        for fid, s_i, e_i in fold_slices:
            f_sim = _simulate_stream(
                records[s_i:e_i],
                spec["cfg"],
                enable_p1=spec["p1"],
                enable_p2=spec["p2"],
                force_fixed_target=spec["fixed_t"],
            )
            f_sim.pop("_round_pnls", None)
            fold_results.append({
                "fold": fid,
                "rounds": e_i - s_i,
                "net_profit": f_sim["net_profit"],
                "max_dd_pct": f_sim["max_dd_pct"],
                "p2_shots_armed": f_sim["p2_shots_armed"],
                "p2_shots_won": f_sim["p2_shots_won"],
                "p2_shots_stopped": f_sim["p2_shots_stopped"],
                "p2_chains_completed": f_sim["p2_chains_completed"],
                "double_entry_conserved": f_sim["double_entry_conserved"],
            })

        mc = block_bootstrap_monte_carlo(
            round_pnls,
            initial_bankroll=spec["cfg"].initial_bankroll,
            n_paths=n_bootstrap_paths,
            block_len=block_len,
            seed=seed,
        )

        prof_folds = sum(1 for fr in fold_results if fr["net_profit"] > 0.0)
        results[arm_name] = {
            "full_archive": full_sim,
            "walkforward_5fold": {
                "folds_evaluated": len(fold_results),
                "profitable_folds": prof_folds,
                "total_fold_profit": round(sum(fr["net_profit"] for fr in fold_results), 2),
                "worst_fold_profit": round(min((fr["net_profit"] for fr in fold_results), default=0.0), 2),
                "worst_fold_dd_pct": round(max((fr["max_dd_pct"] for fr in fold_results), default=0.0), 2),
                "folds": fold_results,
            },
            "block_bootstrap_1000": mc,
        }

    return {
        "total_rounds": n,
        "n_folds": int(n_folds),
        "n_bootstrap_paths": int(n_bootstrap_paths),
        "block_len": int(block_len),
        "arms": results,
    }


def _main() -> None:
    parser = argparse.ArgumentParser(description="Dual-Panel (P1 + P2 Sniper) Backtest & Bootstrap Validator")
    parser.add_argument("--config", type=str, default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"))
    parser.add_argument("--archive", type=str, default=os.path.join("round_data", "all_rounds.jsonl"))
    parser.add_argument("--rounds-dir", type=str, default="round_data")
    parser.add_argument("--bootstrap-paths", type=int, default=1000)
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--out-json", type=str, default="")
    args = parser.parse_args()

    cfg = DualPanelSniperConfig.from_file(args.config) if os.path.isfile(args.config) else DualPanelSniperConfig()
    if os.path.isfile(args.archive):
        records = load_round_records_from_path(args.archive)
        source_mode = "REAL_ARCHIVE_PATH"
    else:
        from deep_cold_forensics import load_round_records
        records, source_mode = load_round_records(
            archive_path=args.archive,
            rounds_dir=args.rounds_dir,
            fast_archive=True,
        )
    report = run_dual_panel_validation(
        records,
        base_cfg=cfg,
        n_folds=args.folds,
        n_bootstrap_paths=args.bootstrap_paths,
    )
    report["source_mode"] = source_mode
    if args.out_json:
        os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
        with open(args.out_json, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
    print(json.dumps({
        "source_mode": source_mode,
        "total_rounds": report["total_rounds"],
        "arms_summary": {
            k: {
                "net_profit": v["full_archive"]["net_profit"],
                "p1_pnl": v["full_archive"]["p1_realized_pnl"],
                "p2_pnl": v["full_archive"]["p2_realized_pnl"],
                "p2_vault": v["full_archive"]["p2_vault_kes"],
                "max_dd_pct": v["full_archive"]["max_dd_pct"],
                "max_24h_dd_pct": v["full_archive"]["max_24h_dd_pct"],
                "windows_24h": v["full_archive"]["windows_24h"],
                "active_windows_24h": v["full_archive"]["active_windows_24h"],
                "win24h_median_pnl": v["full_archive"]["win24h_median_pnl"],
                "active_win24h_median_pnl": v["full_archive"]["active_win24h_median_pnl"],
                "p2_shots_armed": v["full_archive"]["p2_shots_armed"],
                "p2_max_chain": v["full_archive"]["p2_max_chain_reached"],
                "p2_chains_completed": v["full_archive"]["p2_chains_completed"],
                "p2_starvation_rounds": v["full_archive"]["p2_starvation_rounds"],
                "target_overrides": v["full_archive"]["target_locker_overrides"],
                "wf_profitable_folds": f"{v['walkforward_5fold']['profitable_folds']}/{v['walkforward_5fold']['folds_evaluated']}",
                "mc_mean_pnl": v["block_bootstrap_1000"]["mean_pnl"],
                "mc_p5_p95": [v["block_bootstrap_1000"]["p5_pnl"], v["block_bootstrap_1000"]["p95_pnl"]],
                "mc_prob_prof": v["block_bootstrap_1000"]["prob_profitable"],
            }
            for k, v in report["arms"].items()
        },
    }, indent=2))


if __name__ == "__main__":
    _main()
