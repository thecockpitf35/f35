#!/usr/bin/env python3
"""
triangle_100x_research.py — Leak-Free Right-Triangle Geometry, Height/Slope Optimization,
Point-Level Telemetry & Panel 2 Shadow-Mode Upgrade Research Engine.

Analyzes Aviator crash streams (`round_data/all_rounds.jsonl` or calibrated standalone fallback):
  1. Constructs right triangles anchored to >= 100x crash peaks (and comparative non-peak
     causal horizons) in canonical `round_idx`, gap-censored active time, and `log10(multiplier)`
     + linear target-band space, with explicit dimensionless axis normalization:
       dx_tilde = dx_rounds / X_NORM_ROUNDS
       dy_tilde = dy_log10  / Y_NORM_LOG10
       hyp_norm = sqrt(dx_tilde^2 + dy_tilde^2)
       tan(theta) = dy_tilde / dx_tilde, sin(theta) = dy_tilde / hyp_norm, cos(theta) = dx_tilde / hyp_norm
  2. Respects outage boundaries (`gap_sec > 180s` -> `is_gap_break=True`, `segment_id` split) so
     multi-hour disconnects never inflate Adjacent spans or bleed RSI(14)/MACD(12,26,9)/MA(20).
     Respects `vol_valid` so Bets Vol dropouts never trigger fake directional surges.
  3. Evaluates opposite heights H in {2, 3, 5, 10, 20, 50, 100, 200, 500}, anchor families
     (`valley_local`, `fixed_compact`, `sub2x_breakout`, `doubling_ladder`), and triangle
     archetypes—computing n, share %, hit/follow-through rate, mean, median, mode, SD, SE, p10, p90,
     consistency index, and purged walk-forward OOS lift + BH-FDR + Wilson LCB Kill-Switch status.
  4. Exports:
       - `logs/triangle_100x_report.json`
       - `logs/triangle_100x_report.md`
       - `logs/triangle_100x_chart_points.json`
       - `logs/triangle_100x_overlays.html` (interactive Log-scale SVG chart + indicators + overlays)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import statistics
import sys
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from signal_hit_timing import (  # noqa: E402
    DEFAULT_GAP_CENSOR_SEC,
    DEFAULT_HOUSE_EDGE,
    SignalHitTimingCalibrator,
    _compute_gap_stats,
    _parse_ts_epoch,
)
from backbone_guardian import (  # noqa: E402
    BackboneGuardian,
    CausalSignalCalibrator,
    benjamini_hochberg,
    two_proportion_z_pvalue,
    wilson_ci,
)
from cockpit_config import DEFAULT_INVARIANTS, WaveSessionTracker  # noqa: E402


# Explicit scale-invariant normalization constants (prevents pixel aspect / log-linear illusion)
X_NORM_ROUNDS: float = 20.0      # 1.0 normalized Adjacent unit = 20 continuous rounds
Y_NORM_LOG10: float = 2.0        # 1.0 normalized Opposite unit = 2.0 decades (1.00x -> 100.00x)
T_NORM_SEC: float = 300.0        # 1.0 normalized Active-Time unit = 300 active seconds

HEIGHT_BANDS: Tuple[float, ...] = (2.0, 3.0, 5.0, 10.0, 20.0, 50.0, 100.0, 200.0, 500.0)
ADJ_BUCKETS: Tuple[Tuple[str, int, int], ...] = (
    ("1-5r (Ultra-Compact)", 1, 5),
    ("6-10r (Compact)", 6, 10),
    ("11-20r (Tight Swing)", 11, 20),
    ("21-35r (Medium Swing)", 21, 35),
    ("36-60r (Extended)", 36, 60),
)


@dataclass
class EnrichedRound:
    pos: int
    round_idx: int
    timestamp_str: str
    ts_epoch: Optional[float]
    crash: float
    log10_crash: float
    gap_sec: float
    is_gap_break: bool
    segment_id: int
    bets_vol: float
    vol_valid: bool
    vol_dir_valid: bool   # True only when BOTH cur and prev round inside same segment have valid volume
    vol_dir: int          # +1 up vs prev, -1 down vs prev, 0 flat/invalid
    vol_rel_chg: float
    player_count: float
    # Segment-isolated technical indicators (strictly causal up to pos)
    ma20: Optional[float]
    rsi14: Optional[float]
    macd: Optional[float]
    macd_signal: Optional[float]
    macd_hist: Optional[float]
    # Causal pre-outcome regime & SHTC telemetry (snapshot BEFORE round pos resolves!)
    sub2x_streak_pre: int
    sub2x_pressure_pre: float
    wave_phase_pre: str
    shtc_live_dry_100_pre: int
    shtc_gap_z_100_pre: float
    shtc_gap_pct_100_pre: float
    shtc_drift_z_100_pre: float
    guardian_posture_pre: str
    rounds_since_100x_pre: Optional[int]
    raw_round_idx_jump: bool


# =============================================================================
# 1. Data Loading & Standalone Fallback Generator
# =============================================================================
def generate_fallback_dataset(
    n_rounds: int = 8000,
    seed: int = 20261213,
    house_edge: float = DEFAULT_HOUSE_EDGE,
    mode: str = "fair",
) -> List[Dict[str, Any]]:
    """
    Generate a deterministic standalone test dataset with realistic properties:
      - Heavy-tailed crash multipliers P(X >= x) = (1 - edge) / x
      - Explicit multi-hour outage gap (gap_sec > 180s) & Bets Vol dropouts (~2.5%)
      - Optional `mode='stepped_test'` injects gentle local pre-100x volume/doubling
        clusters strictly for testing pipeline sensitivity (never used as live proof).
    """
    rng = random.Random(seed)
    records: List[Dict[str, Any]] = []
    base_ts = 1765600000.0
    t = base_ts

    i = 0
    while i < n_rounds:
        # Inject realistic outage gap (e.g. 5.5 hour disconnect around index 2500 & 5600)
        if i in (2500, 5600):
            t += 19800.0
        else:
            t += rng.uniform(7.0, 26.0)

        u = max(1e-7, rng.random())
        crash = max(1.00, round((1.0 - house_edge) / u, 2))
        crash = min(crash, 2500.0)

        base_vol = 2800.0 + 900.0 * math.sin(i / 180.0)
        vol = max(400.0, round(base_vol * rng.uniform(0.65, 1.45), 1))
        players = max(40, int(round(vol / rng.uniform(6.0, 9.5))))

        # Volume scraper dropout burst (~2.5% of rounds)
        if 3400 <= i <= 3440 or rng.random() < 0.02:
            vol = 0.0

        # Optional test-only stepped pattern cluster for sensitivity validation
        if mode == "stepped_test" and (i % 240 == 120) and i + 5 < n_rounds:
            ladder = [1.18, 2.25, 4.80, 11.40, 148.50]
            for off, c_val in enumerate(ladder):
                t += 14.0 if off > 0 else 0.0
                records.append({
                    "round_idx": i + off + 1,
                    "crash_multiplier": c_val,
                    "timestamp": datetime.fromtimestamp(t, tz=timezone.utc).isoformat(),
                    "total_bets_placed": round(3400.0 * (1.12 ** off), 1),
                    "player_count_final": 480 + off * 35,
                })
            i += len(ladder)
            continue

        records.append({
            "round_idx": i + 1,
            "crash_multiplier": crash,
            "timestamp": datetime.fromtimestamp(t, tz=timezone.utc).isoformat(),
            "total_bets_placed": vol,
            "player_count_final": players,
        })
        i += 1
    return records[:n_rounds]


def load_jsonl_records(jsonl_path: str, max_rows: Optional[int] = None) -> List[Dict[str, Any]]:
    if not jsonl_path or not os.path.isfile(jsonl_path):
        raise FileNotFoundError(f"JSONL archive not found: {jsonl_path}")
    raw_rows: List[Dict[str, Any]] = []
    with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
        for idx, line in enumerate(f):
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            try:
                c = float(rec.get("crash_multiplier", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(c) or c <= 0.0:
                continue
            raw_rows.append(rec)
    if max_rows is not None and max_rows > 0 and len(raw_rows) > max_rows:
        raw_rows = raw_rows[-max_rows:]
    return raw_rows


# =============================================================================
# 2. Segment-Isolated Indicators & Causal Telemetry Enrichment
# =============================================================================
def _compute_segment_indicators(
    crashes: Sequence[float],
    seg_ids: Sequence[int],
) -> Tuple[List[Optional[float]], List[Optional[float]], List[Optional[float]], List[Optional[float]], List[Optional[float]]]:
    """
    Exact pure-Python equivalent of `chart_indicators.py`:
      - MA(20)
      - Wilder RSI(14) with strict NaN/None for first 14 bars of EACH segment
      - MACD(12, 26, 9) resetting cleanly at each outage segment break
    """
    n = len(crashes)
    ma20: List[Optional[float]] = [None] * n
    rsi14: List[Optional[float]] = [None] * n
    macd_l: List[Optional[float]] = [None] * n
    macd_s: List[Optional[float]] = [None] * n
    macd_h: List[Optional[float]] = [None] * n
    if n == 0:
        return ma20, rsi14, macd_l, macd_s, macd_h

    # Partition into contiguous segment slices
    slices: List[Tuple[int, int]] = []
    start = 0
    for i in range(1, n):
        if seg_ids[i] != seg_ids[i - 1]:
            slices.append((start, i))
            start = i
    slices.append((start, n))

    alpha_rsi = 1.0 / 14.0
    a_fast = 2.0 / (12.0 + 1.0)
    a_slow = 2.0 / (26.0 + 1.0)
    a_sig = 2.0 / (9.0 + 1.0)

    for a, b in slices:
        seg_len = b - a
        win20: deque[float] = deque(maxlen=20)
        run_sum = 0.0

        # Wilder RSI & MACD EMAs isolated inside [a, b)
        avg_g: Optional[float] = None
        avg_l: Optional[float] = None
        ef: Optional[float] = None
        es: Optional[float] = None
        sig_ema: Optional[float] = None
        macd_count = 0

        for k in range(seg_len):
            idx = a + k
            x = float(crashes[idx])

            # MA(20)
            if len(win20) == 20:
                run_sum -= win20[0]
            win20.append(x)
            run_sum += x
            if len(win20) == 20:
                ma20[idx] = run_sum / 20.0

            # Wilder RSI(14)
            if k == 0:
                pass
            else:
                diff = x - float(crashes[idx - 1])
                g = diff if diff > 0.0 else 0.0
                l = -diff if diff < 0.0 else 0.0
                if avg_g is None:
                    avg_g = g
                    avg_l = l
                else:
                    avg_g = alpha_rsi * g + (1.0 - alpha_rsi) * avg_g
                    avg_l = alpha_rsi * l + (1.0 - alpha_rsi) * avg_l
                if k >= 14:
                    if avg_g == 0.0 and avg_l == 0.0:
                        rsi14[idx] = 50.0
                    elif avg_l == 0.0:
                        rsi14[idx] = 100.0
                    else:
                        rs = avg_g / avg_l
                        rsi14[idx] = 100.0 - (100.0 / (1.0 + rs))

            # MACD(12, 26, 9)
            if k == 0:
                ef = x
                es = x
            else:
                ef = a_fast * x + (1.0 - a_fast) * ef  # type: ignore[operator]
                es = a_slow * x + (1.0 - a_slow) * es  # type: ignore[operator]
            if k >= 25:
                ml = float(ef) - float(es)  # type: ignore[arg-type]
                macd_l[idx] = ml
                macd_count += 1
                if sig_ema is None:
                    sig_ema = ml
                else:
                    sig_ema = a_sig * ml + (1.0 - a_sig) * sig_ema
                if macd_count >= 9:
                    macd_s[idx] = sig_ema
                    macd_h[idx] = ml - sig_ema

    return ma20, rsi14, macd_l, macd_s, macd_h


def enrich_rounds_causally(
    raw_records: Sequence[Dict[str, Any]],
    gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
    house_edge: float = DEFAULT_HOUSE_EDGE,
) -> List[EnrichedRound]:
    """
    Build chronologically ordered, canonical `round_idx` rows with:
      - Gap-break censoring (`gap_sec > gap_censor_sec`)
      - Dropout-safe `Bets Vol` (`vol_valid`)
      - Segment-isolated indicators (`MA20`, `RSI14`, `MACD`)
      - Pre-outcome causal snapshots of `SHTC`, `WaveSessionTracker`, and `BackboneGuardian`
        (strictly computed BEFORE round `i` outcome is observed -> ZERO lookahead leakage).
    """
    parsed: List[Tuple[int, str, Optional[float], float, float, bool, float]] = []
    for idx, rec in enumerate(raw_records):
        try:
            c = float(rec.get("crash_multiplier", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(c) or c <= 0.0:
            continue
        r_idx_raw = rec.get("round_idx", rec.get("round_number"))
        try:
            r_idx = int(r_idx_raw) if r_idx_raw is not None else (idx + 1)
        except (TypeError, ValueError):
            r_idx = idx + 1

        ts_raw = rec.get("round_end_time") or rec.get("timestamp") or ""
        ts_ep = _parse_ts_epoch(ts_raw)
        ts_str = str(ts_raw) if ts_raw else (
            datetime.fromtimestamp(ts_ep, tz=timezone.utc).isoformat() if ts_ep is not None else f"r{r_idx}"
        )

        raw_b = rec.get("total_bets_placed")
        if raw_b is None:
            raw_b = rec.get("total_bets")
        if raw_b is None:
            raw_b = rec.get("live_bets_peak")
        try:
            b_val = float(raw_b) if raw_b is not None else 0.0
        except (TypeError, ValueError):
            b_val = 0.0
        v_ok = (raw_b is not None) and math.isfinite(b_val) and b_val > 0.0

        raw_p = rec.get("player_count_final") or rec.get("player_count_peak") or 0.0
        try:
            p_val = float(raw_p) if raw_p is not None else 0.0
        except (TypeError, ValueError):
            p_val = 0.0

        parsed.append((r_idx, ts_str, ts_ep, c, b_val if v_ok else 0.0, v_ok, p_val))

    # Enforce strict monotonic canonical index
    n = len(parsed)
    crashes = [p[3] for p in parsed]
    seg_ids: List[int] = [1] * n
    gap_secs: List[float] = [0.0] * n
    gap_breaks: List[bool] = [False] * n
    prev_ts: Optional[float] = None
    cur_seg = 1
    for i, p in enumerate(parsed):
        ts_ep = p[2]
        if i > 0 and ts_ep is not None and prev_ts is not None:
            dt = max(0.0, ts_ep - prev_ts)
            gap_secs[i] = dt
            if dt > gap_censor_sec:
                gap_breaks[i] = True
                cur_seg += 1
        seg_ids[i] = cur_seg
        if ts_ep is not None:
            prev_ts = ts_ep

    ma20, rsi14, macd_l, macd_s, macd_h = _compute_segment_indicators(crashes, seg_ids)

    # Volume directional change & dropout protection
    vol_dirs: List[int] = [0] * n
    vol_dir_valids: List[bool] = [False] * n
    vol_rel_chgs: List[float] = [0.0] * n
    vol_ma: deque[float] = deque(maxlen=20)
    for i in range(n):
        v_ok = parsed[i][5]
        v_cur = parsed[i][4]
        if not v_ok:
            continue
        if len(vol_ma) >= 3:
            avg_v = sum(vol_ma) / len(vol_ma)
            if avg_v > 0:
                vol_rel_chgs[i] = (v_cur - avg_v) / avg_v
        vol_ma.append(v_cur)
        if i > 0 and parsed[i - 1][5] and not gap_breaks[i]:
            v_prev = parsed[i - 1][4]
            vol_dir_valids[i] = True
            if v_cur > v_prev:
                vol_dirs[i] = 1
            elif v_cur < v_prev:
                vol_dirs[i] = -1

    # Causal SHTC + WaveSessionTracker + BackboneGuardian pass
    shtc = SignalHitTimingCalibrator({"gap_censor_sec": gap_censor_sec, "house_edge": house_edge})
    guardian = BackboneGuardian(house_edge=house_edge, revalidation_rounds=60)
    wave_tracker = WaveSessionTracker(invariants=DEFAULT_INVARIANTS)

    enriched: List[EnrichedRound] = []
    sub2_streak = 0
    since_100x: Optional[int] = None
    prev_raw_ridx: Optional[int] = None
    for i, p in enumerate(parsed):
        r_idx_raw, ts_str, ts_ep, c_val, b_val, v_ok, p_val = p
        canon_idx = i + 1  # Strictly monotonic 1-based canonical index
        raw_jump = bool(prev_raw_ridx is not None and (r_idx_raw - prev_raw_ridx) > 1)
        prev_raw_ridx = r_idx_raw
        if gap_breaks[i]:
            sub2_streak = 0
            since_100x = None

        # Snapshot strictly BEFORE observing outcome c_val
        st_100 = shtc.get_target_stats(100.0)
        g_stat = guardian.get_status()
        w_stat = wave_tracker.get_state()

        enriched.append(
            EnrichedRound(
                pos=i,
                round_idx=canon_idx,
                timestamp_str=ts_str,
                ts_epoch=ts_ep,
                crash=c_val,
                log10_crash=math.log10(max(1.0, c_val)),
                gap_sec=gap_secs[i],
                is_gap_break=gap_breaks[i],
                segment_id=seg_ids[i],
                bets_vol=b_val,
                vol_valid=v_ok,
                vol_dir_valid=vol_dir_valids[i],
                vol_dir=vol_dirs[i],
                vol_rel_chg=vol_rel_chgs[i],
                player_count=p_val,
                ma20=ma20[i],
                rsi14=rsi14[i],
                macd=macd_l[i],
                macd_signal=macd_s[i],
                macd_hist=macd_h[i],
                sub2x_streak_pre=sub2_streak,
                sub2x_pressure_pre=float(w_stat.get("sub2x_pressure", 0.0)),
                wave_phase_pre=str(w_stat.get("phase", "EQUILIBRIUM")),
                shtc_live_dry_100_pre=int(st_100.get("live_dry", 0)),
                shtc_gap_z_100_pre=float(st_100.get("gap_z", 0.0)),
                shtc_gap_pct_100_pre=float(st_100.get("gap_pct", 0.5)),
                shtc_drift_z_100_pre=float(st_100.get("regime_drift_z", 0.0)),
                guardian_posture_pre=str(g_stat.get("posture", "NORMAL")),
                rounds_since_100x_pre=since_100x,
                raw_round_idx_jump=raw_jump,
            )
        )

        # Advance causal telemetry AFTER outcome c_val is recorded
        shtc.observe_crash(c_val, canon_idx, ts_epoch=ts_ep)
        guardian.observe(c_val, canon_idx, ts_epoch=ts_ep, vol_valid=v_ok, gap_sec=(gap_secs[i] if i > 0 else None))
        wave_tracker.observe(c_val, canon_idx, ts_epoch=ts_ep, gap_sec=(gap_secs[i] if i > 0 else None))
        sub2_streak = 0 if c_val >= 2.0 else (sub2_streak + 1)
        if c_val >= 100.0:
            since_100x = 1
        elif since_100x is not None:
            since_100x += 1

    return enriched


# =============================================================================
# 3. Right-Triangle Geometry & Anchor Construction
# =============================================================================
def compute_right_triangle_geometry(
    rows: Sequence[EnrichedRound],
    i_base: int,
    i_end: int,
    y_top_override: Optional[float] = None,
    y_base_override: Optional[float] = None,
    isolate_peaks: bool = True,
) -> Optional[Dict[str, Any]]:
    """
    Construct a right triangle on [i_base .. i_end]:
      - Base vertex:      (round_idx[i_base], y_base)
      - 90-deg corner:    (round_idx[i_end],  y_base)
      - Top/Peak vertex:  (round_idx[i_end],  y_top)
      - Adjacent leg:     dx_rounds = i_end - i_base, gap-censored active time dx_time_sec
      - Opposite leg (H): dy_log = log10(y_top) - log10(y_base), dy_lin = y_top - y_base
      - Hypotenuse & trig evaluated on explicitly normalized coordinates (dx_tilde, dy_tilde)
    Rejects any candidate crossing an outage gap break (`segment_id` mismatch) or, when
    `isolate_peaks=True`, any candidate whose interior [i_base .. i_end-1] crosses a prior
    >=100x peak or an interior spike exceeding `y_top`.
    """
    if i_base < 0 or i_end <= i_base or i_end >= len(rows):
        return None
    r_base = rows[i_base]
    r_end = rows[i_end]
    if r_base.segment_id != r_end.segment_id:
        return None

    dx_rounds = int(r_end.round_idx - r_base.round_idx)
    if dx_rounds <= 0:
        return None

    dx_time_sec = 0.0
    for k in range(i_base + 1, i_end + 1):
        if rows[k].is_gap_break:
            return None
        dx_time_sec += rows[k].gap_sec

    y_base = float(y_base_override) if y_base_override is not None else float(r_base.crash)
    y_base = max(1.0, y_base)
    y_top = float(y_top_override) if y_top_override is not None else float(r_end.crash)
    if y_top <= y_base:
        return None

    interior_crashes = [rows[k].crash for k in range(i_base, i_end)]
    interior_max = max(interior_crashes) if interior_crashes else y_base
    if isolate_peaks:
        if y_top >= 100.0 and any(c >= 100.0 for c in interior_crashes):
            return None
        if interior_max > y_top:
            return None

    log_base = math.log10(y_base)
    log_top = math.log10(y_top)
    dy_log = log_top - log_base
    dy_lin = y_top - y_base

    dx_tilde = dx_rounds / X_NORM_ROUNDS
    dy_tilde = dy_log / Y_NORM_LOG10
    hyp_norm = math.sqrt(dx_tilde * dx_tilde + dy_tilde * dy_tilde)
    if hyp_norm <= 1e-12:
        return None

    slope_log = dy_log / dx_rounds
    slope_norm = dy_tilde / dx_tilde
    sin_t = dy_tilde / hyp_norm
    cos_t = dx_tilde / hyp_norm
    tan_t = dy_tilde / dx_tilde
    theta_deg = math.degrees(math.atan2(dy_tilde, dx_tilde))

    # Ascent doubling / stepping progression along hypotenuse [i_base .. i_end]
    step_ratios: List[float] = []
    double_steps = 0
    positive_steps = 0
    hyp_residuals: List[float] = []
    vol_up_count = 0
    vol_dir_valid_count = 0
    vol_present_count = 0

    prev_high = r_base.crash
    span_len = max(1, i_end - i_base)
    for k in range(i_base + 1, i_end + 1):
        rk = rows[k]
        if rk.vol_valid:
            vol_present_count += 1
        if rk.vol_dir_valid:
            vol_dir_valid_count += 1
            if rk.vol_dir > 0:
                vol_up_count += 1
        # Expected hypotenuse height in log10 space at fraction frac
        frac = float(rk.round_idx - r_base.round_idx) / float(dx_rounds)
        hyp_log_k = log_base + frac * dy_log
        hyp_residuals.append(rk.log10_crash - hyp_log_k)

        if k < i_end and rk.crash > prev_high * 1.15:
            ratio = rk.crash / max(1.0, prev_high)
            step_ratios.append(ratio)
            positive_steps += 1
            if ratio >= 1.85:
                double_steps += 1
            prev_high = rk.crash

    vol_valid_share = round(vol_present_count / float(span_len), 4)
    vol_green_share: Optional[float] = (
        round(vol_up_count / float(vol_dir_valid_count), 4)
        if (vol_dir_valid_count > 0 and vol_valid_share >= 0.50)
        else None
    )
    mean_hyp_residual = (sum(hyp_residuals) / len(hyp_residuals)) if hyp_residuals else 0.0

    # Doubling / ascent archetype label
    if double_steps >= 2:
        ascent_pattern = "DOUBLING_LADDER (>=2 steps ~2x)"
    elif positive_steps >= 2:
        ascent_pattern = "STEPWISE_CLIMB (>=2 intermediate highs)"
    elif positive_steps == 1:
        ascent_pattern = "SINGLE_STEP_SPRINGBOARD"
    else:
        ascent_pattern = "DIRECT_IMPULSE_SPIKE"

    return {
        "i_base": i_base,
        "i_end": i_end,
        "base_round_idx": r_base.round_idx,
        "end_round_idx": r_end.round_idx,
        "base_ts": r_base.timestamp_str,
        "end_ts": r_end.timestamp_str,
        "y_base": round(y_base, 3),
        "y_top": round(y_top, 3),
        "interior_max_crash": round(interior_max, 3),
        "dx_rounds": dx_rounds,
        "dx_time_sec": round(dx_time_sec, 2),
        "dx_tilde": round(dx_tilde, 4),
        "dy_log": round(dy_log, 4),
        "dy_lin": round(dy_lin, 2),
        "dy_tilde": round(dy_tilde, 4),
        "hyp_norm": round(hyp_norm, 4),
        "slope_log": round(slope_log, 5),
        "slope_norm": round(slope_norm, 4),
        "sin_theta": round(sin_t, 6),
        "cos_theta": round(cos_t, 6),
        "tan_theta": round(tan_t, 6),
        "theta_deg": round(theta_deg, 2),
        "positive_steps": positive_steps,
        "double_steps": double_steps,
        "ascent_pattern": ascent_pattern,
        "vol_valid_share": vol_valid_share,
        "vol_green_share": vol_green_share,
        "mean_hyp_residual_log": round(mean_hyp_residual, 4),
    }


def find_anchor_candidates_for_peak(rows: Sequence[EnrichedRound], i_peak: int) -> Dict[str, int]:
    """
    Locate isolated, non-overlapping geometric anchors i_base < i_peak inside the same continuous
    segment and STRICTLY AFTER any prior >=100x peak (preventing multi-peak triangles where an
    interior >=100x peak distorts geometry):
      - valley_w10 / valley_w20 / valley_w35: lowest multiplier trough in preceding W rounds
      - sub2x_breakout: deepest `< 2.0x` round within last 25 rounds (bounded after prior 100x)
      - doubling_ladder: earliest rung of a monotonic stepping/doubling ascent reaching i_peak
      - fixed_5r / fixed_10r / fixed_20r: fixed compact round offsets (when isolated)
    """
    seg = rows[i_peak].segment_id
    anchors: Dict[str, int] = {}

    # Isolate after nearest prior >=100x peak in the same segment
    prev_100_idx = -1
    for k in range(i_peak - 1, -1, -1):
        if rows[k].segment_id != seg:
            break
        if rows[k].crash >= 100.0:
            prev_100_idx = k
            break
    seg_floor = prev_100_idx + 1 if prev_100_idx >= 0 else 0
    if seg_floor >= i_peak:
        # Back-to-back >=100x echo (no <100x trough between peaks)
        return anchors

    for w in (10, 20, 35):
        lo = max(seg_floor, i_peak - w)
        best_i = None
        best_c = float("inf")
        for k in range(lo, i_peak):
            if rows[k].segment_id != seg:
                continue
            if rows[k].crash < best_c:
                best_c = rows[k].crash
                best_i = k
        if best_i is not None and best_i < i_peak:
            anchors[f"valley_w{w}"] = best_i

    for d in (5, 10, 20):
        k = i_peak - d
        if k >= seg_floor and rows[k].segment_id == seg:
            anchors[f"fixed_{d}r"] = k

    # Sub-2x grind exit anchor: deepest <2x floor within last 25 isolated rounds
    lo25 = max(seg_floor, i_peak - 25)
    sub2_cands = [k for k in range(lo25, i_peak) if rows[k].segment_id == seg and rows[k].crash < 2.0]
    if sub2_cands:
        anchors["sub2x_breakout"] = min(sub2_cands, key=lambda k: (rows[k].crash, -k))

    # Doubling / stepping ladder anchor: walk backward inside isolated span
    cur_c = min(rows[i_peak].crash, 100.0)
    ladder_base = max(seg_floor, i_peak - 1)
    for k in range(i_peak - 1, max(seg_floor - 1, i_peak - 30), -1):
        if rows[k].segment_id != seg:
            break
        if rows[k].crash <= cur_c / 1.35 and rows[k].crash < 20.0:
            ladder_base = k
            cur_c = rows[k].crash
            if rows[k].crash < 1.5:
                break
    if seg_floor <= ladder_base < i_peak and rows[ladder_base].segment_id == seg:
        anchors["doubling_ladder"] = ladder_base

    return anchors


def export_triangle_chart_points(
    rows: Sequence[EnrichedRound],
    triangles: Sequence[Dict[str, Any]],
    max_examples: int = 12,
) -> Dict[str, Any]:
    """
    Generate exact chart coordinate points (vertices, 90° corners, hypotenuse samples, and
    surrounding line/volume context) using unbiased STRATIFIED QUANTILE sampling across ascent
    archetypes and dx_rounds (eliminating 55-degree / 14-15r presentation bias).
    """
    exported_triangles: List[Dict[str, Any]] = []
    chosen: List[Dict[str, Any]] = []

    if len(triangles) <= max_examples:
        chosen = sorted(triangles, key=lambda t: (t["end_round_idx"], t["dx_rounds"]))
    else:
        by_arch: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for t in triangles:
            by_arch[str(t.get("ascent_pattern", "UNKNOWN"))].append(t)
        for pat in by_arch:
            by_arch[pat].sort(key=lambda t: (t["dx_rounds"], t["theta_deg"], t["end_round_idx"]))

        # Round-robin across archetypes picking evenly spaced dx_rounds quantiles
        archetypes = sorted(by_arch.keys(), key=lambda p: -len(by_arch[p]))
        per_arch_quota = max(1, max_examples // max(1, len(archetypes)))
        seen_ids = set()
        for pat in archetypes:
            bucket = by_arch[pat]
            m = len(bucket)
            q_n = min(m, per_arch_quota)
            for j in range(q_n):
                pos = int(round((j + 0.5) * m / q_n - 0.5))
                pos = max(0, min(m - 1, pos))
                cand = bucket[pos]
                cid = (cand["base_round_idx"], cand["end_round_idx"])
                if cid not in seen_ids and len(chosen) < max_examples:
                    seen_ids.add(cid)
                    chosen.append(cand)
        # Fill remaining quota evenly across global dx_rounds sorted order
        if len(chosen) < max_examples:
            all_sorted = sorted(triangles, key=lambda t: (t["dx_rounds"], t["theta_deg"], t["end_round_idx"]))
            m_all = len(all_sorted)
            rem = max_examples - len(chosen)
            for j in range(rem * 2):
                pos = int(round((j + 0.5) * m_all / (rem * 2) - 0.5))
                pos = max(0, min(m_all - 1, pos))
                cand = all_sorted[pos]
                cid = (cand["base_round_idx"], cand["end_round_idx"])
                if cid not in seen_ids:
                    seen_ids.add(cid)
                    chosen.append(cand)
                    if len(chosen) >= max_examples:
                        break
        chosen.sort(key=lambda t: (t["dx_rounds"], t["end_round_idx"]))

    for idx, tri in enumerate(chosen, start=1):
        ib = tri["i_base"]
        ie = tri["i_end"]
        ctx_lo = max(0, ib - 8)
        ctx_hi = min(len(rows) - 1, ie + 4)

        log_b = math.log10(max(1.0, tri["y_base"]))
        log_t = math.log10(max(1.01, tri["y_top"]))
        dx = max(1, tri["dx_rounds"])

        vertices = [
            {
                "triangle_id": f"TRI_{idx:02d}",
                "role": "base_vertex",
                "round_idx": tri["base_round_idx"],
                "timestamp": tri["base_ts"],
                "multiplier": tri["y_base"],
                "log10_mult": round(log_b, 4),
                "height_band": f"{tri['y_top']:.2f}x",
                "slope_log": tri["slope_log"],
                "theta_deg": tri["theta_deg"],
                "hyp_norm": tri["hyp_norm"],
            },
            {
                "triangle_id": f"TRI_{idx:02d}",
                "role": "corner_90_vertex",
                "round_idx": tri["end_round_idx"],
                "timestamp": tri["end_ts"],
                "multiplier": tri["y_base"],
                "log10_mult": round(log_b, 4),
                "height_band": f"{tri['y_top']:.2f}x",
                "slope_log": tri["slope_log"],
                "theta_deg": 90.0,
                "hyp_norm": tri["hyp_norm"],
            },
            {
                "triangle_id": f"TRI_{idx:02d}",
                "role": "peak_vertex",
                "round_idx": tri["end_round_idx"],
                "timestamp": tri["end_ts"],
                "multiplier": tri["y_top"],
                "log10_mult": round(log_t, 4),
                "height_band": f"{tri['y_top']:.2f}x",
                "slope_log": tri["slope_log"],
                "theta_deg": tri["theta_deg"],
                "hyp_norm": tri["hyp_norm"],
            },
        ]

        hypotenuse_points: List[Dict[str, Any]] = []
        trajectory_points: List[Dict[str, Any]] = []
        for k in range(ctx_lo, ctx_hi + 1):
            rk = rows[k]
            if rk.segment_id != rows[ie].segment_id:
                continue
            in_tri = (ib <= k <= ie)
            if in_tri:
                frac = (rk.round_idx - tri["base_round_idx"]) / float(dx)
                hyp_y = 10.0 ** (log_b + frac * (log_t - log_b))
                hypotenuse_points.append({
                    "triangle_id": f"TRI_{idx:02d}",
                    "role": "hypotenuse_waypoint",
                    "round_idx": rk.round_idx,
                    "timestamp": rk.timestamp_str,
                    "hyp_multiplier": round(hyp_y, 3),
                    "actual_multiplier": rk.crash,
                    "residual_log": round(rk.log10_crash - math.log10(max(1.0, hyp_y)), 4),
                })
            trajectory_points.append({
                "round_idx": rk.round_idx,
                "timestamp": rk.timestamp_str,
                "multiplier": rk.crash,
                "log10_mult": round(rk.log10_crash, 4),
                "in_triangle": in_tri,
                "bets_vol": rk.bets_vol if rk.vol_valid else None,
                "vol_valid": rk.vol_valid,
                "vol_dir_valid": rk.vol_dir_valid,
                "vol_dir": rk.vol_dir,
                "rsi14": round(rk.rsi14, 2) if rk.rsi14 is not None else None,
                "macd_hist": round(rk.macd_hist, 4) if rk.macd_hist is not None else None,
                "ma20": round(rk.ma20, 3) if rk.ma20 is not None else None,
                "wave_phase": rk.wave_phase_pre,
                "live_dry_100x": rk.shtc_live_dry_100_pre,
            })

        exported_triangles.append({
            "triangle_id": f"TRI_{idx:02d}",
            "summary": tri,
            "vertices": vertices,
            "hypotenuse_points": hypotenuse_points,
            "trajectory_points": trajectory_points,
        })

    dx_vals = sorted(t["summary"]["dx_rounds"] for t in exported_triangles)
    th_vals = sorted(t["summary"]["theta_deg"] for t in exported_triangles)
    return {
        "axis_normalization": {
            "x_norm_rounds": X_NORM_ROUNDS,
            "y_norm_log10": Y_NORM_LOG10,
            "t_norm_sec": T_NORM_SEC,
        },
        "selection_method": "stratified_archetype_dx_quantiles",
        "sample_summary": {
            "dx_min": dx_vals[0] if dx_vals else 0,
            "dx_median": dx_vals[len(dx_vals) // 2] if dx_vals else 0,
            "dx_max": dx_vals[-1] if dx_vals else 0,
            "theta_min_deg": th_vals[0] if th_vals else 0.0,
            "theta_median_deg": th_vals[len(th_vals) // 2] if th_vals else 0.0,
            "theta_max_deg": th_vals[-1] if th_vals else 0.0,
        },
        "triangle_count": len(exported_triangles),
        "triangles": exported_triangles,
    }


def write_interactive_overlay_html(
    out_html_path: str,
    chart_points: Dict[str, Any],
    report_summary: Dict[str, Any],
) -> None:
    """
    Generate a dependency-free standalone interactive HTML diagnostic chart reproducing
    the right-triangle geometry (Adjacent, Opposite, Hypotenuse, 90° corner) in Log10
    multiplier space alongside Bets Vol, RSI(14), and summary findings.
    """
    tris = chart_points.get("triangles") or []
    svgs: List[str] = []
    for item in tris[:6]:
        tid = item["triangle_id"]
        s = item["summary"]
        traj = item["trajectory_points"]
        hyps = item["hypotenuse_points"]
        if len(traj) < 3:
            continue

        w, h = 860, 270
        pad_l, pad_r, pad_t, pad_b = 56, 24, 24, 34
        pw = w - pad_l - pad_r
        ph = h - pad_t - pad_b

        r_min = traj[0]["round_idx"]
        r_max = max(r_min + 1, traj[-1]["round_idx"])
        max_y = max(120.0, max(p["multiplier"] for p in traj))
        log_max = math.log10(max_y * 1.15)
        log_min = 0.0

        def px(r_idx: int) -> float:
            return pad_l + ((r_idx - r_min) / float(r_max - r_min)) * pw

        def py(mult: float) -> float:
            lm = max(log_min, min(log_max, math.log10(max(1.0, mult))))
            return pad_t + ph - ((lm - log_min) / max(0.1, log_max - log_min)) * ph

        # Polyline for actual multiplier series
        line_pts = " ".join(f"{px(p['round_idx']):.1f},{py(p['multiplier']):.1f}" for p in traj)

        # Triangle vertices
        bx = px(s["base_round_idx"])
        ex = px(s["end_round_idx"])
        by = py(s["y_base"])
        ty = py(s["y_top"])

        # Volume bars along bottom 42px strip
        max_v = max([p["bets_vol"] or 0.0 for p in traj] + [1.0])
        vol_bars = []
        bar_w = max(3.0, min(14.0, pw / max(1, len(traj)) * 0.7))
        for p in traj:
            if p["bets_vol"] is None:
                continue
            vh = (p["bets_vol"] / max_v) * 34.0
            vx = px(p["round_idx"]) - bar_w * 0.5
            vy = h - pad_b - vh
            vcol = "#089981" if p["vol_dir"] > 0 else ("#f23645" if p["vol_dir"] < 0 else "#64748b")
            vol_bars.append(f'<rect x="{vx:.1f}" y="{vy:.1f}" width="{bar_w:.1f}" height="{vh:.1f}" fill="{vcol}" opacity="0.55"/>')

        # 90-degree square marker at (ex, by)
        sq = 9.0
        corner_sq = f'<path d="M {ex - sq:.1f} {by:.1f} L {ex - sq:.1f} {by - sq:.1f} L {ex:.1f} {by - sq:.1f}" fill="none" stroke="#f59e0b" stroke-width="1.8"/>'

        # Horizontal reference grid lines (1x, 2x, 10x, 100x)
        grid = []
        for g_m in (1.0, 2.0, 10.0, 100.0):
            if math.log10(g_m) <= log_max:
                gy = py(g_m)
                grid.append(
                    f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{w - pad_r}" y2="{gy:.1f}" stroke="#2a3244" stroke-dasharray="3,4"/>'
                    f'<text x="{pad_l - 6}" y="{gy + 3:.1f}" text-anchor="end" fill="#94a3b8" font-size="10">{g_m:.0f}x</text>'
                )

        # Hypotenuse dots
        dots = []
        for p in traj:
            dcol = "#ff3b5c" if p["multiplier"] >= 100.0 else ("#38bdf8" if p["in_triangle"] else "#64748b")
            rad = 4.5 if p["multiplier"] >= 100.0 else (3.0 if p["in_triangle"] else 2.0)
            dots.append(f'<circle cx="{px(p["round_idx"]):.1f}" cy="{py(p["multiplier"]):.1f}" r="{rad}" fill="{dcol}"/>')

        svg = f"""
        <div class="card">
          <div class="card-hdr">
            <strong>{tid} · Peak {s['y_top']:.2f}x @ r{s['end_round_idx']}</strong>
            <span>Δx={s['dx_rounds']}r ({s['dx_time_sec']:.0f}s) · Δy={s['dy_log']:.3f} dec · hyp={s['hyp_norm']:.3f} · θ={s['theta_deg']:.1f}° · {s['ascent_pattern']}</span>
          </div>
          <svg viewBox="0 0 {w} {h}" width="100%" height="auto" style="background:#0f1420;border-radius:8px;border:1px solid #242c3d">
            {''.join(grid)}
            {''.join(vol_bars)}
            <polygon points="{bx:.1f},{by:.1f} {ex:.1f},{by:.1f} {ex:.1f},{ty:.1f}" fill="rgba(255,59,92,0.12)" stroke="none"/>
            <line x1="{bx:.1f}" y1="{by:.1f}" x2="{ex:.1f}" y2="{by:.1f}" stroke="#22c55e" stroke-width="2.2"/>
            <line x1="{ex:.1f}" y1="{by:.1f}" x2="{ex:.1f}" y2="{ty:.1f}" stroke="#f59e0b" stroke-width="2.2"/>
            <line x1="{bx:.1f}" y1="{by:.1f}" x2="{ex:.1f}" y2="{ty:.1f}" stroke="#ff3b5c" stroke-width="2.4" stroke-dasharray="6,3"/>
            {corner_sq}
            <polyline points="{line_pts}" fill="none" stroke="#93c5fd" stroke-width="1.6"/>
            {''.join(dots)}
            <text x="{(bx+ex)/2:.1f}" y="{min(h-10, by+14):.1f}" text-anchor="middle" fill="#22c55e" font-size="10" font-weight="bold">Adjacent Δx={s['dx_rounds']}r</text>
            <text x="{ex+6 if ex < w-110 else ex-6:.1f}" y="{(by+ty)/2:.1f}" text-anchor="{'start' if ex < w-110 else 'end'}" fill="#f59e0b" font-size="10" font-weight="bold">H={s['y_top']:.1f}x</text>
          </svg>
        </div>
        """
        svgs.append(svg)

    meta = report_summary.get("dataset_meta", {})
    ks = report_summary.get("kill_switch_verdict", {})
    html_doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>Triangle 100x Research — Visual Overlays</title>
<style>
  body {{ background:#0b0f17; color:#e2e8f0; font-family:Inter,system-ui,sans-serif; margin:0; padding:24px; }}
  h1 {{ margin:0 0 6px; font-size:20px; }}
  .sub {{ color:#94a3b8; font-size:13px; margin-bottom:18px; }}
  .badge {{ display:inline-block; padding:4px 10px; border-radius:6px; font-size:12px; font-weight:700; background:#1e293b; border:1px solid #334155; margin-right:8px; }}
  .grid {{ display:grid; grid-template-columns:1fr; gap:18px; max-width:980px; }}
  .card {{ background:#131926; border:1px solid #263044; border-radius:10px; padding:14px; }}
  .card-hdr {{ display:flex; justify-content:space-between; flex-wrap:wrap; gap:8px; margin-bottom:10px; font-size:12px; color:#cbd5e1; }}
</style>
</head>
<body>
  <h1>Right-Triangle >=100x Geometry & Chart Overlays (Log10 Multiplier Scale)</h1>
  <div class="sub">
    <span class="badge">Source: {meta.get('source_label', 'unknown')}</span>
    <span class="badge">Rounds: {meta.get('total_rounds', 0):,}</span>
    <span class="badge">100x Peaks: {meta.get('peaks_100x', 0)}</span>
    <span class="badge">Kill-Switch: {ks.get('status', 'LOCKED')}</span>
  </div>
  <div class="grid">{''.join(svgs) if svgs else '<p>No >=100x triangles found in slice.</p>'}</div>
</body>
</html>
"""
    os.makedirs(os.path.dirname(os.path.abspath(out_html_path)), exist_ok=True)
    with open(out_html_path, "w", encoding="utf-8") as f:
        f.write(html_doc)


# =============================================================================
# 4. Empirical Frequency Table, H* / Δx* Consistency & Causal Walk-Forward Study
# =============================================================================
def _adj_bucket(dx: int) -> str:
    for label, lo, hi in ADJ_BUCKETS:
        if lo <= dx <= hi:
            return label
    return "61+r (Macro)"


def _summarize_metric(vals: Sequence[float]) -> Dict[str, float]:
    if not vals:
        return {"n": 0, "mean": 0.0, "median": 0.0, "mode": 0.0, "sd": 0.0, "se": 0.0, "p10": 0.0, "p90": 0.0}
    s = _compute_gap_stats([int(round(v * 1000)) for v in vals])
    # Exact float compute for mean/sd/p10/p90
    n = len(vals)
    sv = sorted(float(v) for v in vals)
    mean_v = sum(sv) / n
    mid = n // 2
    med_v = sv[mid] if n % 2 == 1 else 0.5 * (sv[mid - 1] + sv[mid])
    sd_v = math.sqrt(sum((v - mean_v) ** 2 for v in sv) / max(1, n - 1)) if n > 1 else 0.0
    se_v = sd_v / math.sqrt(n)
    # Binned mode at 0.5 resolution for continuous values
    binned = Counter(round(v * 2.0) / 2.0 for v in sv)
    mode_v = min(binned.items(), key=lambda kv: (-kv[1], kv[0]))[0]
    def pct(q: float) -> float:
        pos = max(0.0, min(1.0, q)) * (n - 1)
        lo = int(math.floor(pos))
        hi = int(math.ceil(pos))
        if lo == hi:
            return sv[lo]
        return sv[lo] * (1.0 - (pos - lo)) + sv[hi] * (pos - lo)
    return {
        "n": n,
        "mean": round(mean_v, 4),
        "median": round(med_v, 4),
        "mode": round(float(mode_v), 4),
        "sd": round(sd_v, 4),
        "se": round(se_v, 4),
        "p10": round(pct(0.10), 4),
        "p90": round(pct(0.90), 4),
    }


def _compute_causal_precursor_features(
    rows: Sequence[EnrichedRound],
    pos: int,
    anchor_lookback: int = 12,
) -> Optional[Dict[str, Any]]:
    """
    Strictly causal state at round `pos` computed EXCLUSIVELY from rows[<= pos] inside the
    current continuous segment. NEVER accesses rows[> pos].
    Constructs the active right triangle from the lowest trough in [pos-anchor_lookback .. pos-1]
    to current round (pos, rows[pos].crash).
    """
    if pos < 2:
        return None
    seg = rows[pos].segment_id
    lo = max(0, pos - anchor_lookback)
    base_i = None
    min_c = float("inf")
    for k in range(lo, pos):
        if rows[k].segment_id != seg:
            continue
        if rows[k].crash < min_c:
            min_c = rows[k].crash
            base_i = k
    if base_i is None:
        return None

    r_cur = rows[pos]
    dx = pos - base_i
    dy_log = max(0.0, r_cur.log10_crash - math.log10(max(1.0, rows[base_i].crash)))
    dx_t = dx / X_NORM_ROUNDS
    dy_t = dy_log / Y_NORM_LOG10
    hyp_n = math.sqrt(dx_t * dx_t + dy_t * dy_t)
    slope_log = dy_log / max(1, dx)

    # Causal ascent step count inside [base_i .. pos] + volume coverage tracking
    steps = 0
    doubles = 0
    vol_present = 0
    vol_dir_ok_cnt = 0
    vol_up_cnt = 0
    prev_h = rows[base_i].crash
    span_len = max(1, pos - base_i)
    for k in range(base_i + 1, pos + 1):
        rk = rows[k]
        if rk.vol_valid:
            vol_present += 1
        if rk.vol_dir_valid:
            vol_dir_ok_cnt += 1
            if rk.vol_dir > 0:
                vol_up_cnt += 1
        if rk.crash > prev_h * 1.35:
            steps += 1
            if rk.crash >= prev_h * 1.90:
                doubles += 1
            prev_h = rk.crash

    vol_valid_share = vol_present / float(span_len)
    vol_green_share = (vol_up_cnt / float(vol_dir_ok_cnt)) if (vol_dir_ok_cnt >= 2 and vol_valid_share >= 0.50) else None

    return {
        "dx": dx,
        "dy_log": dy_log,
        "hyp_norm": hyp_n,
        "slope_log": slope_log,
        "steps": steps,
        "doubles": doubles,
        "cur_crash": r_cur.crash,
        "rsi14": r_cur.rsi14,
        "macd_hist": r_cur.macd_hist,
        "ma20": r_cur.ma20,
        "vol_valid": r_cur.vol_valid,
        "vol_dir_valid": r_cur.vol_dir_valid,
        "vol_dir": r_cur.vol_dir,
        "vol_rel_chg": r_cur.vol_rel_chg,
        "vol_valid_share": vol_valid_share,
        "vol_green_share": vol_green_share,
        "sub2x_streak_pre": r_cur.sub2x_streak_pre,
        "wave_phase": r_cur.wave_phase_pre,
        "gap_z_100": r_cur.shtc_gap_z_100_pre,
        "gap_pct_100": r_cur.shtc_gap_pct_100_pre,
        "drift_z_100": r_cur.shtc_drift_z_100_pre,
        "live_dry_100": r_cur.shtc_live_dry_100_pre,
        "rounds_since_100x_pre": r_cur.rounds_since_100x_pre,
        "guardian_posture": r_cur.guardian_posture_pre,
    }


def run_full_triangle_research(
    raw_records: Sequence[Dict[str, Any]],
    source_label: str = "round_data/all_rounds.jsonl",
    house_edge: float = DEFAULT_HOUSE_EDGE,
    purge_rounds: int = 120,
    n_splits: int = 5,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Execute the complete empirical right-triangle research study and return:
      (report_dict, chart_points_dict)
    """
    t0 = time.time()
    rows = enrich_rounds_causally(raw_records, gap_censor_sec=DEFAULT_GAP_CENSOR_SEC, house_edge=house_edge)
    n = len(rows)
    peak_indices = [r.pos for r in rows if r.crash >= 100.0]
    gap_breaks_n = sum(1 for r in rows if r.is_gap_break)
    vol_dropouts_n = sum(1 for r in rows if not r.vol_valid)
    raw_idx_jumps_n = sum(1 for r in rows if r.raw_round_idx_jump)

    # 1. Construct isolated >=100x triangles across all anchor families (no cross-peak overlap)
    peak_triangles_by_anchor: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    primary_triangles: List[Dict[str, Any]] = []
    back_to_back_echoes = 0
    for ip in peak_indices:
        if ip > 0 and rows[ip - 1].segment_id == rows[ip].segment_id and rows[ip - 1].crash >= 100.0:
            back_to_back_echoes += 1
        anchors = find_anchor_candidates_for_peak(rows, ip)
        for aname, ib in anchors.items():
            tri = compute_right_triangle_geometry(rows, ib, ip, isolate_peaks=True)
            if tri is not None:
                tri["anchor_type"] = aname
                peak_triangles_by_anchor[aname].append(tri)
                if aname == "valley_w20":
                    primary_triangles.append(tri)

    # Comparative non-peak [10x..99x) springboard triangles (isolated from prior >=100x peaks)
    non_peak_mid_triangles: List[Dict[str, Any]] = []
    for r in rows:
        if 10.0 <= r.crash < 100.0:
            anchors = find_anchor_candidates_for_peak(rows, r.pos)
            ib = anchors.get("valley_w20")
            if ib is not None:
                tri = compute_right_triangle_geometry(rows, ib, r.pos, isolate_peaks=True)
                if tri is not None:
                    non_peak_mid_triangles.append(tri)

    # 2. Height Band (H*) & Arrival-Span Consistency Study
    #    Use exact segment-continuous complement two-proportion z-test (no IID synthetic baseline).
    next_100x_pos: List[Optional[int]] = [None] * n
    last_p: Optional[int] = None
    for i in range(n - 1, -1, -1):
        next_100x_pos[i] = last_p
        if rows[i].crash >= 100.0:
            last_p = i

    base_100_rate = len(peak_indices) / max(1, n)
    cont5_flags: List[bool] = [False] * n
    cont5_hit5: List[bool] = [False] * n
    total_cont5_n = 0
    total_cont5_hits = 0
    for i in range(n - 6):
        if rows[i + 5].segment_id == rows[i].segment_id:
            cont5_flags[i] = True
            total_cont5_n += 1
            h5 = any(rows[i + k].crash >= 100.0 for k in range(1, 6))
            cont5_hit5[i] = h5
            if h5:
                total_cont5_hits += 1

    p100_5r_empirical = (total_cont5_hits / total_cont5_n) if total_cont5_n > 0 else (1.0 - ((1.0 - base_100_rate) ** 5))

    height_consistency_rows: List[Dict[str, Any]] = []
    for H in HEIGHT_BANDS:
        spans: List[int] = []
        time_spans: List[float] = []
        hit_next1 = 0
        hit_next5 = 0
        eval_n = 0
        for i in range(n - 6):
            if not cont5_flags[i]:
                continue
            r = rows[i]
            if not (r.crash >= H and (H >= 100.0 or r.crash < 100.0)):
                continue
            eval_n += 1
            if rows[i + 1].crash >= 100.0:
                hit_next1 += 1
            if cont5_hit5[i]:
                hit_next5 += 1
            np_i = next_100x_pos[i]
            if np_i is not None and rows[np_i].segment_id == r.segment_id:
                spans.append(np_i - i)
                t_sum = sum(rows[k].gap_sec for k in range(i + 1, np_i + 1))
                time_spans.append(t_sum)

        sp_stats = _summarize_metric(spans)
        tm_stats = _summarize_metric(time_spans)
        ft1 = (hit_next1 / eval_n) if eval_n > 0 else 0.0
        ft5 = (hit_next5 / eval_n) if eval_n > 0 else 0.0
        cv = (sp_stats["sd"] / sp_stats["mean"]) if sp_stats["mean"] > 0 else 9.99
        consistency_score = round((ft5 / max(0.10, cv)) * math.sqrt(min(eval_n, 500) / 100.0), 5)
        comp_n = max(1, total_cont5_n - eval_n)
        comp_hits = max(0, total_cont5_hits - hit_next5)
        z_5, pv_5 = two_proportion_z_pvalue(hit_next5, eval_n, comp_hits, comp_n)
        lift_5 = round((ft5 / p100_5r_empirical) if p100_5r_empirical > 0 else 1.0, 3)

        height_consistency_rows.append({
            "height_H": H,
            "n_events": eval_n,
            "share_pct": round(100.0 * eval_n / max(1, n), 3),
            "next1_100x_rate": round(ft1, 5),
            "next5_100x_rate": round(ft5, 5),
            "lift_vs_null_5r": lift_5,
            "z_stat_5r": round(z_5, 3),
            "p_value_5r": round(pv_5, 5),
            "statistically_significant_5r": bool(eval_n >= 15 and pv_5 < 0.05 and lift_5 > 1.0),
            "span_rounds": sp_stats,
            "span_active_sec": tm_stats,
            "cv_span": round(cv, 4),
            "consistency_index": consistency_score,
        })

    # Rank H* among sub-100x causal entry bands with n >= 15, explicitly marking significance
    causal_h_cands = [r for r in height_consistency_rows if r["height_H"] < 100.0 and r["n_events"] >= 15]
    best_h_star_raw = max(causal_h_cands, key=lambda r: r["consistency_index"]) if causal_h_cands else (
        height_consistency_rows[0] if height_consistency_rows else None
    )
    best_h_star = None
    if best_h_star_raw is not None:
        best_h_star = dict(best_h_star_raw)
        sig_note = (
            f"Statistically significant lift (p={best_h_star['p_value_5r']:.4f} < 0.05)."
            if best_h_star["statistically_significant_5r"]
            else f"NOT statistically significant (p={best_h_star['p_value_5r']:.4f} >= 0.05, lift={best_h_star['lift_vs_null_5r']:.3f}x); do NOT treat as predictive entry edge."
        )
        best_h_star["selection_note"] = sig_note

    # 3. Complete Triangle Frequency Table (grouped by Archetype + Adjacent Bucket)
    arch_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for tri in primary_triangles:
        arch_groups[(tri["ascent_pattern"], _adj_bucket(tri["dx_rounds"]))].append(tri)

    total_prim = max(1, len(primary_triangles))
    triangle_freq_table: List[Dict[str, Any]] = []
    for (pat, adj_b), items in sorted(arch_groups.items(), key=lambda kv: -len(kv[1])):
        dx_stats = _summarize_metric([t["dx_rounds"] for t in items])
        tm_stats = _summarize_metric([t["dx_time_sec"] for t in items])
        sl_stats = _summarize_metric([t["slope_log"] for t in items])
        th_stats = _summarize_metric([t["theta_deg"] for t in items])
        hyp_stats = _summarize_metric([t["hyp_norm"] for t in items])
        vg_vals = [float(t["vol_green_share"]) for t in items if t.get("vol_green_share") is not None]
        triangle_freq_table.append({
            "ascent_pattern": pat,
            "adjacent_bucket": adj_b,
            "n": len(items),
            "share_pct": round(100.0 * len(items) / total_prim, 2),
            "dx_rounds": dx_stats,
            "dx_active_sec": tm_stats,
            "slope_log": sl_stats,
            "theta_deg": th_stats,
            "hyp_norm": hyp_stats,
            "vol_covered_n": len(vg_vals),
            "mean_vol_green_share": round(sum(vg_vals) / len(vg_vals), 4) if vg_vals else None,
        })

    # 4. Anchor Family Consistency Comparison
    anchor_comparison: List[Dict[str, Any]] = []
    for aname, items in sorted(peak_triangles_by_anchor.items()):
        dx_st = _summarize_metric([t["dx_rounds"] for t in items])
        th_st = _summarize_metric([t["theta_deg"] for t in items])
        sl_st = _summarize_metric([t["slope_log"] for t in items])
        anchor_comparison.append({
            "anchor_type": aname,
            "n": len(items),
            "dx_mean": dx_st["mean"],
            "dx_median": dx_st["median"],
            "dx_sd": dx_st["sd"],
            "dx_se": dx_st["se"],
            "dx_p10_p90": [dx_st["p10"], dx_st["p90"]],
            "theta_mean_deg": th_st["mean"],
            "theta_sd_deg": th_st["sd"],
            "slope_log_mean": sl_st["mean"],
        })

    # 5. Point-Level Telemetry Correlations (Peak Pre-100x Ascent vs Non-Peak Population)
    #    Compare strictly CAUSAL state at t-1 (pre-peak) for >=100x rounds vs all other rounds!
    peak_pre_feats = []
    other_pre_feats = []
    for i in range(1, n):
        r_prev = rows[i - 1]
        r_cur = rows[i]
        if r_prev.segment_id != r_cur.segment_id:
            continue
        feat = _compute_causal_precursor_features(rows, i - 1, anchor_lookback=12)
        if feat is None:
            continue
        if r_cur.crash >= 100.0:
            peak_pre_feats.append(feat)
        else:
            other_pre_feats.append(feat)

    def _mean_where(lst: Sequence[Dict[str, Any]], key: str, cond=None) -> float:
        vals = [float(x[key]) for x in lst if x.get(key) is not None and (cond is None or cond(x))]
        return round(sum(vals) / len(vals), 4) if vals else 0.0

    def _frac_where(lst: Sequence[Dict[str, Any]], pred) -> float:
        if not lst:
            return 0.0
        return round(sum(1 for x in lst if pred(x)) / len(lst), 4)

    point_telemetry_comparison = {
        "n_pre_100x": len(peak_pre_feats),
        "n_non_100x": len(other_pre_feats),
        "pre_100x": {
            "mean_rsi14": _mean_where(peak_pre_feats, "rsi14"),
            "mean_macd_hist": _mean_where(peak_pre_feats, "macd_hist"),
            "mean_slope_log": _mean_where(peak_pre_feats, "slope_log"),
            "vol_dir_valid_frac": _frac_where(peak_pre_feats, lambda x: x["vol_dir_valid"]),
            "vol_green_frac": _frac_where([x for x in peak_pre_feats if x["vol_dir_valid"]], lambda x: x["vol_dir"] > 0),
            "sub2x_grind_frac": _frac_where(peak_pre_feats, lambda x: x["wave_phase"] == "SUB2X_GRIND"),
            "mean_gap_z_100": _mean_where(peak_pre_feats, "gap_z_100"),
            "doubling_step_frac": _frac_where(peak_pre_feats, lambda x: x["doubles"] >= 2),
            "stepwise_climb_frac": _frac_where(peak_pre_feats, lambda x: x["steps"] >= 2),
        },
        "non_100x": {
            "mean_rsi14": _mean_where(other_pre_feats, "rsi14"),
            "mean_macd_hist": _mean_where(other_pre_feats, "macd_hist"),
            "mean_slope_log": _mean_where(other_pre_feats, "slope_log"),
            "vol_dir_valid_frac": _frac_where(other_pre_feats, lambda x: x["vol_dir_valid"]),
            "vol_green_frac": _frac_where([x for x in other_pre_feats if x["vol_dir_valid"]], lambda x: x["vol_dir"] > 0),
            "sub2x_grind_frac": _frac_where(other_pre_feats, lambda x: x["wave_phase"] == "SUB2X_GRIND"),
            "mean_gap_z_100": _mean_where(other_pre_feats, "gap_z_100"),
            "doubling_step_frac": _frac_where(other_pre_feats, lambda x: x["doubles"] >= 2),
            "stepwise_climb_frac": _frac_where(other_pre_feats, lambda x: x["steps"] >= 2),
        },
    }

    # 6. Post-100x Decay & Snapback Regime Audit (strictly causal post-peak horizons +1r .. +5r)
    post1_rows = [
        rows[ip + 1] for ip in peak_indices
        if ip + 1 < n and rows[ip + 1].segment_id == rows[ip].segment_id
    ]
    post5_rows = [
        rows[ip + k] for ip in peak_indices for k in range(1, 6)
        if ip + k < n and rows[ip + k].segment_id == rows[ip].segment_id
    ]
    post10_rows = [
        rows[ip + k] for ip in peak_indices for k in range(1, 11)
        if ip + k < n and rows[ip + k].segment_id == rows[ip].segment_id
    ]

    def _horizon_stats(rs: Sequence[EnrichedRound]) -> Dict[str, Any]:
        if not rs:
            return {"n": 0, "sub2x_rate": 0.0, "sub1_5x_rate": 0.0, "echo_10x_rate": 0.0, "echo_100x_rate": 0.0, "ev_by_target": {}}
        cnt = len(rs)
        ev_map: Dict[str, float] = {}
        for tgt in (1.5, 2.0, 3.0, 5.0, 10.0, 100.0):
            hits = sum(1 for r in rs if r.crash >= tgt)
            ev_map[f"{tgt:g}x"] = round(((hits * tgt) - cnt) / float(cnt), 5)
        return {
            "n": cnt,
            "sub2x_rate": round(sum(1 for r in rs if r.crash < 2.0) / float(cnt), 5),
            "sub1_5x_rate": round(sum(1 for r in rs if r.crash < 1.5) / float(cnt), 5),
            "echo_10x_rate": round(sum(1 for r in rs if r.crash >= 10.0) / float(cnt), 5),
            "echo_100x_rate": round(sum(1 for r in rs if r.crash >= 100.0) / float(cnt), 5),
            "ev_by_target": ev_map,
        }

    post_100x_decay_analysis = {
        "next_1r": _horizon_stats(post1_rows),
        "next_1_to_5r": _horizon_stats(post5_rows),
        "next_1_to_10r": _horizon_stats(post10_rows),
        "full_archive_baseline": _horizon_stats(rows),
    }

    # 7. Strictly Causal Purged Walk-Forward Validation + Cashout Threshold EV Sweep (1.5x..100x)
    signals_spec: List[Tuple[str, float, Any]] = [
        ("TRI_COMPACT_STEP_T100", 100.0, lambda f: f["dx"] <= 10 and f["steps"] >= 2 and f["slope_log"] >= 0.05),
        ("TRI_DOUBLING_ASCENT_T100", 100.0, lambda f: f["doubles"] >= 1 and f["cur_crash"] >= 3.0),
        ("TRI_VOL_GREEN_MOMENTUM_T100", 100.0, lambda f: f["vol_dir_valid"] and f["vol_dir"] > 0 and (f["vol_valid_share"] >= 0.50) and (f["rsi14"] or 50.0) >= 55.0 and f["slope_log"] >= 0.03),
        ("TRI_SHTC_OVERDUE_CONFLUENCE_T100", 100.0, lambda f: f["gap_z_100"] >= 1.25 and f["steps"] >= 1),
        ("P2_SPRINGBOARD_2X", 2.0, lambda f: f["dx"] <= 10 and f["steps"] >= 1 and f["wave_phase"] != "SUB2X_GRIND"),
        ("P2_TRIANGLE_3X", 3.0, lambda f: f["slope_log"] >= 0.04 and f["vol_dir_valid"] and f["vol_dir"] > 0 and (f["vol_valid_share"] >= 0.50)),
        ("P2_TRIANGLE_5X", 5.0, lambda f: f["doubles"] >= 1 and f["wave_phase"] != "SUB2X_GRIND" and f["guardian_posture"] == "NORMAL"),
    ]

    # Precompute causal features across purged OOS folds once for fast multi-sweep evaluation
    fold_size = max(100, n // (n_splits + 1))
    oos_pairs: List[Tuple[int, Dict[str, Any], float]] = []
    for fold in range(1, n_splits + 1):
        train_end = fold * fold_size
        test_start = train_end + purge_rounds
        test_end = min(n, (fold + 1) * fold_size if fold < n_splits else n)
        if test_start >= test_end:
            continue
        for idx in range(test_start, test_end - 1):
            if rows[idx + 1].segment_id != rows[idx].segment_id:
                continue
            f = _compute_causal_precursor_features(rows, idx, anchor_lookback=12)
            if f is not None:
                oos_pairs.append((idx, f, rows[idx + 1].crash))

    def _eval_oos_rule(sig_name: str, tgt: float, pred_fn) -> Dict[str, Any]:
        all_oos_n = len(oos_pairs)
        all_oos_hits = 0
        oos_bets = 0
        oos_hits = 0
        for _, f, next_c in oos_pairs:
            won = next_c >= tgt
            if won:
                all_oos_hits += 1
            if pred_fn(f):
                oos_bets += 1
                if won:
                    oos_hits += 1
        p_be = 1.0 / tgt
        wr, lcb, ucb = wilson_ci(oos_hits, oos_bets)
        z_st, p_val = two_proportion_z_pvalue(oos_hits, oos_bets, all_oos_hits, max(1, all_oos_n))
        ev_u = ((oos_hits * tgt) - oos_bets) / oos_bets if oos_bets > 0 else 0.0
        base_wr = (all_oos_hits / all_oos_n) if all_oos_n > 0 else 0.0
        return {
            "signal": sig_name,
            "target_x": tgt,
            "p_break_even": round(p_be, 5),
            "oos_n_eval": all_oos_n,
            "oos_bets": oos_bets,
            "oos_hits": oos_hits,
            "oos_hit_rate": round(wr, 5),
            "baseline_hit_rate": round(base_wr, 5),
            "wilson_lcb_95": round(lcb, 5),
            "wilson_ucb_95": round(ucb, 5),
            "oos_ev_per_unit": round(ev_u, 5),
            "z_stat": round(z_st, 3),
            "p_value": round(p_val, 5),
        }

    wf_results = [_eval_oos_rule(sn, tg, fn) for sn, tg, fn in signals_spec]
    q_vals = benjamini_hochberg([r["p_value"] for r in wf_results])
    approved_count = 0
    for row_wf, qv in zip(wf_results, q_vals):
        approved = bool(
            row_wf["oos_bets"] >= 20
            and qv < 0.05
            and row_wf["z_stat"] > 0
            and row_wf["wilson_lcb_95"] > row_wf["p_break_even"]
            and row_wf["oos_ev_per_unit"] > 0.0
        )
        row_wf["bh_fdr_q"] = round(qv, 5)
        row_wf["approved_alpha"] = approved
        if approved:
            approved_count += 1

    # Cashout threshold EV sweep across 1.5x..100x (joint BH-FDR across all sweep candidates)
    sweep_regimes: List[Tuple[str, Any]] = [
        ("UNCONDITIONAL_ALL_OOS", lambda f: True),
        ("SUB2X_STREAK_GE5", lambda f: f["sub2x_streak_pre"] >= 5),
        ("NON_GRIND_RSI_GE55", lambda f: f["wave_phase"] != "SUB2X_GRIND" and (f["rsi14"] or 50.0) >= 55.0),
        ("POST_100X_WITHIN_5R", lambda f: f["rounds_since_100x_pre"] is not None and f["rounds_since_100x_pre"] <= 5),
        ("SHTC_OVERDUE_Z125", lambda f: f["gap_z_100"] >= 1.25),
    ]
    sweep_targets = (1.5, 2.0, 3.0, 5.0, 10.0, 20.0, 50.0, 100.0)
    sweep_results: List[Dict[str, Any]] = []
    for reg_name, reg_fn in sweep_regimes:
        for tgt in sweep_targets:
            sweep_results.append(_eval_oos_rule(f"SWEEP_{reg_name}_T{tgt:g}", tgt, reg_fn))
    sweep_q = benjamini_hochberg([r["p_value"] for r in sweep_results])
    sweep_approved = 0
    for row_sw, qv in zip(sweep_results, sweep_q):
        app = bool(
            row_sw["oos_bets"] >= 20
            and qv < 0.05
            and row_sw["z_stat"] > 0
            and row_sw["wilson_lcb_95"] > row_sw["p_break_even"]
            and row_sw["oos_ev_per_unit"] > 0.0
        )
        row_sw["bh_fdr_q"] = round(qv, 5)
        row_sw["approved_alpha"] = app
        if app:
            sweep_approved += 1

    kill_switch_verdict = {
        "status": "ACTIVE" if approved_count > 0 else "LOCKED_SHADOW_ONLY",
        "approved_signals": approved_count,
        "sweep_approved_signals": sweep_approved,
        "live_triangle_weight": 0.15 if approved_count > 0 else 0.0,
        "reason": (
            f"{approved_count} causal triangle signal(s) passed BH-FDR q<0.05, Wilson LCB>break-even, and OOS EV>0"
            if approved_count > 0
            else f"0/{len(wf_results)} triangle signals & {sweep_approved}/{len(sweep_results)} cashout sweep cells cleared BH-FDR q<0.05 & Wilson LCB > break-even; live weight locked at 0.00"
        ),
    }

    # 8. Unbiased Stratified Chart Points & Report Assembly
    chart_points = export_triangle_chart_points(rows, primary_triangles, max_examples=12)

    elapsed_sec = round(time.time() - t0, 3)
    report: Dict[str, Any] = {
        "generated_at_utc": datetime.now(tz=timezone.utc).isoformat(),
        "elapsed_sec": elapsed_sec,
        "dataset_meta": {
            "source_label": source_label,
            "total_rounds": n,
            "peaks_100x": len(peak_indices),
            "isolated_100x_triangles": len(primary_triangles),
            "back_to_back_100x_echoes": back_to_back_echoes,
            "empirical_100x_rate": round(base_100_rate, 6),
            "theoretical_100x_rate": round((1.0 - house_edge) / 100.0, 6),
            "gap_breaks_censored": gap_breaks_n,
            "raw_round_idx_jumps": raw_idx_jumps_n,
            "vol_dropouts_masked": vol_dropouts_n,
            "non_peak_10x_to_99x_count": len(non_peak_mid_triangles),
        },
        "axis_normalization": chart_points["axis_normalization"],
        "chart_sample_summary": chart_points.get("sample_summary", {}),
        "optimal_height_H_star": best_h_star,
        "height_band_analysis": height_consistency_rows,
        "triangle_frequency_table": triangle_freq_table,
        "anchor_family_comparison": anchor_comparison,
        "point_telemetry_comparison": point_telemetry_comparison,
        "post_100x_decay_analysis": post_100x_decay_analysis,
        "purged_walk_forward": wf_results,
        "cashout_threshold_ev_sweep": sweep_results,
        "kill_switch_verdict": kill_switch_verdict,
        "panel2_upgrade_contract": {
            "live_weight_when_locked": 0.0,
            "shadow_mode_enabled": True,
            "shadow_log_path": "logs/panel2_shadow_log.jsonl",
            "promotion_rule": "Promote shadow candidate to live weight <=0.15 ONLY when OOS n>=50, joint BH-FDR q<0.05 across all targets, Wilson LCB>1/T, EV/u>0, and Guardian posture == NORMAL",
            "demotion_rule": "Demote immediately to Shadow-Only (w=0.00) on BackboneGuardian CAUTIOUS/DEFENSIVE/STAND-DOWN, SUB2X_GRIND wave, or rolling OOS EV<=0",
        },
    }
    return report, chart_points


def render_markdown_report(report: Dict[str, Any]) -> str:
    m = report["dataset_meta"]
    ks = report["kill_switch_verdict"]
    h_star = report.get("optimal_height_H_star") or {}

    lines = [
        "# Right-Triangle >=100x Geometry & Panel 2 Upgrade Research Report",
        "",
        f"- **Generated (UTC)**: `{report['generated_at_utc']}`",
        f"- **Data Source**: `{m['source_label']}` ({m['total_rounds']:,} rounds, {m['peaks_100x']} `>=100x` peaks, {m.get('isolated_100x_triangles', 0)} isolated triangles, {m.get('back_to_back_100x_echoes', 0)} back-to-back echoes, empirical rate `{m['empirical_100x_rate']*100:.3f}%` vs theory `{m['theoretical_100x_rate']*100:.3f}%`)",
        f"- **Integrity Guard**: `{m['gap_breaks_censored']}` outage gaps (`>180s`) censored; `{m.get('raw_round_idx_jumps', 0)}` raw `round_idx` jumps logged; `{m['vol_dropouts_masked']}` Bets Vol dropouts masked",
        f"- **Axis Normalization**: `1x X-unit = {X_NORM_ROUNDS:.0f} rounds`, `1x Y-unit = {Y_NORM_LOG10:.1f} log10 decades (1x->100x)`, `1x T-unit = {T_NORM_SEC:.0f}s`",
        f"- **Kill-Switch Verdict**: **`{ks['status']}`** — {ks['reason']}",
        "",
        "## 1. Height Band (`H*`) Consistency & Arrival Span Summary",
        "",
        "| Height H | n | Share % | Next-1r >=100x | Next-5r >=100x | 5r Lift | p-val | Span Mean (r) | Span SD | Span SE | CV | Consistency |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in report.get("height_band_analysis", []):
        sp = r["span_rounds"]
        lines.append(
            f"| {r['height_H']:.0f}x | {r['n_events']} | {r['share_pct']:.2f}% | {r['next1_100x_rate']:.4f} | "
            f"{r['next5_100x_rate']:.4f} | {r['lift_vs_null_5r']:.2f}x | {r['p_value_5r']:.4f} | {sp['mean']:.1f} | {sp['sd']:.1f} | "
            f"{sp['se']:.2f} | {r['cv_span']:.3f} | {r['consistency_index']:.5f} |"
        )
    if h_star:
        lines.append(
            f"\n> **Top-Ranked Sub-100x Band (`H*`)**: `{h_star['height_H']:.0f}x` "
            f"(n={h_star['n_events']}, 5r lift={h_star['lift_vs_null_5r']:.2f}x, "
            f"p={h_star.get('p_value_5r', 1.0):.4f}, sig={h_star.get('statistically_significant_5r', False)}) — "
            f"{h_star.get('selection_note', '')}"
        )

    lines.extend([
        "",
        "## 2. Isolated Triangle Archetype & Adjacent-Span Frequency Table (`valley_w20` Anchor)",
        "",
        "| Ascent Pattern | Adjacent Bucket | n | Share % | Δx Mean (r) | Δx Med | Δx Mode | Δx SD | Δx SE | p10-p90 (r) | θ Mean (°) | Slope (dec/r) | Vol Green % |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|",
    ])
    for row in report.get("triangle_frequency_table", []):
        dx = row["dx_rounds"]
        th = row["theta_deg"]
        sl = row["slope_log"]
        vgs = row.get("mean_vol_green_share")
        vg_str = f"{vgs*100:.1f}%" if vgs is not None else "N/A (<50% cov)"
        lines.append(
            f"| {row['ascent_pattern']} | {row['adjacent_bucket']} | {row['n']} | {row['share_pct']:.1f}% | "
            f"{dx['mean']:.1f} | {dx['median']:.1f} | {dx['mode']:.1f} | {dx['sd']:.1f} | {dx['se']:.2f} | "
            f"{dx['p10']:.0f}-{dx['p90']:.0f} | {th['mean']:.1f}° | {sl['mean']:.4f} | {vg_str} |"
        )

    lines.extend([
        "",
        "## 3. Purged Walk-Forward OOS Validation & BH-FDR Kill-Switch Audit",
        "",
        "| Causal Signal | Target | OOS Bets | Hits | OOS WR | Break-Even | Wilson LCB | OOS EV/u | p-val | BH-FDR q | Approved |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ])
    for wf in report.get("purged_walk_forward", []):
        lines.append(
            f"| `{wf['signal']}` | {wf['target_x']:.0f}x | {wf['oos_bets']} | {wf['oos_hits']} | "
            f"{wf['oos_hit_rate']:.4f} | {wf['p_break_even']:.4f} | {wf['wilson_lcb_95']:.4f} | "
            f"{wf['oos_ev_per_unit']:+.4f} | {wf['p_value']:.4f} | {wf['bh_fdr_q']:.4f} | "
            f"{'YES' if wf['approved_alpha'] else 'NO (LOCKED)'} |"
        )

    pdec = report.get("post_100x_decay_analysis", {})
    p1 = pdec.get("next_1r", {})
    p5 = pdec.get("next_1_to_5r", {})
    base = pdec.get("full_archive_baseline", {})
    lines.extend([
        "",
        "## 4. Post-100x Decay & Sub-2x Snapback Audit",
        "",
        f"- **Immediate `+1r` Post-100x (n={p1.get('n', 0)})**: sub-2x={p1.get('sub2x_rate', 0)*100:.1f}%, echo>=10x={p1.get('echo_10x_rate', 0)*100:.2f}%, echo>=100x={p1.get('echo_100x_rate', 0)*100:.2f}%",
        f"- **Post-100x `+1..5r` Window (n={p5.get('n', 0)})**: sub-2x={p5.get('sub2x_rate', 0)*100:.1f}%, echo>=10x={p5.get('echo_10x_rate', 0)*100:.2f}%, echo>=100x={p5.get('echo_100x_rate', 0)*100:.2f}%",
        f"- **Full Archive Baseline (n={base.get('n', 0)})**: sub-2x={base.get('sub2x_rate', 0)*100:.1f}%, echo>=10x={base.get('echo_10x_rate', 0)*100:.2f}%, echo>=100x={base.get('echo_100x_rate', 0)*100:.2f}%",
    ])

    pt = report.get("point_telemetry_comparison", {})
    p100 = pt.get("pre_100x", {})
    pn100 = pt.get("non_100x", {})
    lines.extend([
        "",
        "## 5. Point-Level Telemetry (`t-1` Pre-Peak vs Non-100x Baseline)",
        "",
        f"- **Pre-100x (n={pt.get('n_pre_100x', 0)})**: RSI(14)={p100.get('mean_rsi14', 0):.2f}, MACD_hist={p100.get('mean_macd_hist', 0):.3f}, Slope={p100.get('mean_slope_log', 0):.4f}, VolGreen(valid)={p100.get('vol_green_frac', 0)*100:.1f}%, Sub2xGrind={p100.get('sub2x_grind_frac', 0)*100:.1f}%, GapZ={p100.get('mean_gap_z_100', 0):.2f}, DoublingStep={p100.get('doubling_step_frac', 0)*100:.1f}%",
        f"- **Non-100x (n={pt.get('n_non_100x', 0)})**: RSI(14)={pn100.get('mean_rsi14', 0):.2f}, MACD_hist={pn100.get('mean_macd_hist', 0):.3f}, Slope={pn100.get('mean_slope_log', 0):.4f}, VolGreen(valid)={pn100.get('vol_green_frac', 0)*100:.1f}%, Sub2xGrind={pn100.get('sub2x_grind_frac', 0)*100:.1f}%, GapZ={pn100.get('mean_gap_z_100', 0):.2f}, DoublingStep={pn100.get('doubling_step_frac', 0)*100:.1f}%",
        "",
        "## 6. Pattern-Miner & Panel 2 (Live + Shadow Mode) Upgrade Design",
        "",
        "1. **Pattern-Miner Feature Extension (`PreCursorPatternTracker` & `AGMEngine`)**: Append normalized causal triangle telemetry (`dx_tilde`, `slope_log`, `hyp_norm`, `doubling_steps`, masked `vol_green_share`) computed strictly on `<= t` inside the current continuous segment.",
        "2. **Panel 2 Live Execution (`select_secondary_panel_cashout`)**: Triangle weights remain **0.00** whenever `CausalSignalCalibrator.shtc_signal_active == False`, `TriangleShadowScorer.research_kill_switch_locked == True`, `BackboneGuardian` posture is `CAUTIOUS/DEFENSIVE/STAND-DOWN`, or `WaveSessionTracker.phase == 'SUB2X_GRIND'`.",
        "3. **Panel 2 Ambitious Shadow Mode (`TriangleShadowScorer`)**: Independently scores and logs candidate Panel 2 entries & targets (`2x, 3x, 5x, 10x, 20x, 50x, 100x`) to `logs/panel2_shadow_log.jsonl`, enforcing joint BH-FDR (`q < 0.05`) across all targets before promotion.",
        "",
        "## 7. Causal Cashout Threshold EV Sweep (`1.5x..100x`, Purged OOS)",
        "",
        "| Signal / Regime | Target | Bets | Hits | OOS WR | Break-Even | Wilson LCB | EV/u | BH-FDR q | Approved |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ])
    for sw in sorted(report.get("cashout_threshold_ev_sweep", []), key=lambda x: (-x["oos_ev_per_unit"], x["p_value"]))[:16]:
        lines.append(
            f"| `{sw['signal']}` | {sw['target_x']:g}x | {sw['oos_bets']} | {sw['oos_hits']} | "
            f"{sw['oos_hit_rate']:.4f} | {sw['p_break_even']:.4f} | {sw['wilson_lcb_95']:.4f} | "
            f"{sw['oos_ev_per_unit']:+.4f} | {sw['bh_fdr_q']:.4f} | {'YES' if sw['approved_alpha'] else 'NO'} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Right-Triangle >=100x Geometry & Panel 2 Research")
    parser.add_argument("--archive", type=str, default="round_data/all_rounds.jsonl", help="Path to round_data/all_rounds.jsonl")
    parser.add_argument("--out-dir", type=str, default=os.path.join(SCRIPT_DIR, "logs"), help="Directory for JSON/MD/HTML outputs")
    parser.add_argument("--max-rows", type=int, default=0, help="Optional tail row cap (0 = full archive)")
    parser.add_argument("--fallback-rounds", type=int, default=8000, help="Standalone fallback synthetic rounds if archive missing")
    parser.add_argument("--synthetic-mode", type=str, default="fair", choices=("fair", "stepped_test"), help="Fallback synthetic mode")
    args = parser.parse_args()

    if os.path.isfile(args.archive):
        raw = load_jsonl_records(args.archive, max_rows=(args.max_rows or None))
        src_label = f"REAL ARCHIVE ({args.archive})"
    else:
        raw = generate_fallback_dataset(n_rounds=args.fallback_rounds, mode=args.synthetic_mode)
        src_label = f"STANDALONE FALLBACK ({args.synthetic_mode}, {len(raw)} rounds; {args.archive} not found)"

    report, chart_points = run_full_triangle_research(raw, source_label=src_label)
    md_text = render_markdown_report(report)

    os.makedirs(args.out_dir, exist_ok=True)
    rep_json = os.path.join(args.out_dir, "triangle_100x_report.json")
    rep_md = os.path.join(args.out_dir, "triangle_100x_report.md")
    pts_json = os.path.join(args.out_dir, "triangle_100x_chart_points.json")
    ov_html = os.path.join(args.out_dir, "triangle_100x_overlays.html")

    with open(rep_json, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    with open(rep_md, "w", encoding="utf-8") as f:
        f.write(md_text)
    with open(pts_json, "w", encoding="utf-8") as f:
        json.dump(chart_points, f, indent=2)
    write_interactive_overlay_html(ov_html, chart_points, report)

    print(json.dumps({
        "source": src_label,
        "total_rounds": report["dataset_meta"]["total_rounds"],
        "peaks_100x": report["dataset_meta"]["peaks_100x"],
        "optimal_H_star": (report.get("optimal_height_H_star") or {}).get("height_H"),
        "kill_switch": report["kill_switch_verdict"],
        "outputs": {
            "report_json": rep_json,
            "report_md": rep_md,
            "chart_points_json": pts_json,
            "overlays_html": ov_html,
        },
    }, indent=2))


if __name__ == "__main__":
    main()
