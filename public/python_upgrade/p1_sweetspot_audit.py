#!/usr/bin/env python3
"""
p1_sweetspot_audit.py — Phase-1 Quantitative Audit for Panel 1 Sweetspot Acceleration.

Evaluates strictly causal (<= t-1) entry conditions matching:
  1. MA(20) / EMA(20) crossing 2.0x from below (both raw & log2-transformed series)
  2. RSI(14) crossing above RSI_MA(14) (Wilder smoothing, gap-censored)
  3. MACD(12, 26, 9) equilibrium cooldown (filtering single-spike 100x plateau artifacts)
  4. Bet Volume contraction (`total_bets_placed` declining/red-bar clusters, dropout-masked)

Produces three diagnostic pillars required before Phase-2 live promotion:
  - Pillar A: Conditional hit-rate & post-trigger cold-streak survival (`W=20, 40` rounds)
              with gap censoring, Wilson 95% CIs, and Benjamini-Hochberg FDR q-values.
  - Pillar B: Full execution grid comparing `P1 Baseline (T=5, M=10, cap=6, 50% vault)`
              against `MODE_A_FULL_SWITCH`, `MODE_B_CUSHION_CARTRIDGE`, and
              `MODE_C_HOUSE_MONEY_TURBO` across `(T_turbo, M_turbo, window_rounds)`.
  - Pillar C: 24-hour window metrics, 5-fold chronological walk-forward splits,
              1,000-path moving-block bootstrap (`block_len=50`), double-entry equity
              conservation, and strict GO/NO-GO Phase-2 promotion verdicts.
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
import json
import math
from pathlib import Path
import random
import statistics
from typing import Any, Dict, List, Optional, Sequence, Tuple


# =============================================================================
# 1. Archive Loader & Statistical Helpers (Zero External Dependencies)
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


def load_round_records_from_path(path: str) -> List[RoundRecord]:
    pth = Path(path)
    if not pth.exists():
        raise FileNotFoundError(path)
    records: List[RoundRecord] = []

    def _to_record(obj: Any) -> Optional[RoundRecord]:
        c = _extract_crash(obj)
        if c is None or not (1.0 <= c <= 1_000_000.0):
            return None
        if not isinstance(obj, dict):
            return RoundRecord(crash=c)
        ts = _parse_timestamp(
            obj.get("ts_epoch")
            or obj.get("timestamp")
            or obj.get("round_end_time")
            or obj.get("round_start_time")
        )
        bets = obj.get("total_bets_placed", obj.get("bets", obj.get("total_bets")))
        peak = obj.get("player_count_peak", obj.get("player_count"))
        return RoundRecord(
            crash=c,
            timestamp=ts,
            total_bets=int(bets) if isinstance(bets, (int, float)) else None,
            player_peak=int(peak) if isinstance(peak, (int, float)) else None,
        )

    if pth.suffix.lower() == ".jsonl" or str(path).endswith(".jsonl"):
        with open(pth, "r", encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = _to_record(json.loads(s))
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
                rec = _to_record(item)
                if rec is not None:
                    records.append(rec)
    return records


def slice_24h_windows(
    records: Sequence[RoundRecord], window_sec: float = 86400.0
) -> List[Tuple[int, int, float]]:
    n = len(records)
    if n == 0:
        return []
    ts_list = [r.timestamp for r in records]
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
            if t_cur is None or t_cur < t0:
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


def _wilson_ci(k: int, n: int, z: float = 1.959963984540054) -> Tuple[float, float]:
    if n <= 0:
        return (0.0, 0.0)
    p = float(k) / float(n)
    denom = 1.0 + (z * z) / float(n)
    center = (p + (z * z) / (2.0 * float(n))) / denom
    half = (
        z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * float(n))) / float(n))
    ) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _two_sided_binomial_p(k: int, n: int, p0: float) -> float:
    if n <= 0 or not (0.0 < p0 < 1.0):
        return 1.0
    se = math.sqrt(p0 * (1.0 - p0) / float(n))
    if se <= 1e-12:
        return 1.0
    z = abs((float(k) / float(n)) - p0) / se
    return max(0.0, min(1.0, 2.0 * (1.0 - _norm_cdf(z))))


def _benjamini_hochberg(p_values: Sequence[float]) -> List[float]:
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda kv: kv[1])
    q_vals = [1.0] * m
    prev_min = 1.0
    for rank_rev in range(m - 1, -1, -1):
        orig_idx, p_val = indexed[rank_rev]
        rank = rank_rev + 1
        q = min(prev_min, (float(p_val) * float(m)) / float(rank))
        prev_min = q
        q_vals[orig_idx] = round(min(1.0, max(0.0, q)), 6)
    return q_vals


# =============================================================================
# 2. Strictly Causal Feature Engine (<= t-1, Gap-Censored & Dropout-Masked)
# =============================================================================
SIGNAL_FAMILIES: Tuple[str, ...] = (
    "S1_RAW_EMA20_X2_RSI_VOL",
    "S2_LOG2_EMA20_X2_RSI_VOL",
    "S3_TROUGH_HOOK_MACD_FLAT_VOL",
    "S4_VOL_CONTRACT_ONLY",
    "S5_RAW_MA20_X2_ONLY",
    "S6_RSI_UP_CROSS_ONLY",
)


def compute_causal_sweetspot_features(
    records: Sequence[RoundRecord], gap_sec: float = 180.0
) -> List[Dict[str, Any]]:
    """
    Computes strictly causal (<= t-1) technicals across continuous feed segments:
      - Arithmetic MA(20) and EMA(20) on raw crash & log2(crash)
      - Wilder RSI(14) + RSI_MA(14) on raw crash & log2(crash)
      - MACD(12, 26, 9) equilibrium cooldown + 50x spike-contamination flag
      - Dropout-masked Bet Volume contraction (red-bar cluster & EMA5 < EMA20)
    """
    n = len(records)
    out: List[Dict[str, Any]] = []

    hist_mults: List[float] = []
    hist_log2: List[float] = []
    hist_vols: List[float] = []

    ema20_raw: Optional[float] = None
    ema20_log: Optional[float] = None
    prev_ema20_raw: Optional[float] = None
    prev_ema20_log: Optional[float] = None
    prev_ma20_raw: Optional[float] = None
    prev2_ma20_raw: Optional[float] = None

    # Wilder RSI(14) state — raw & log2
    prev_c_raw: Optional[float] = None
    prev_c_log: Optional[float] = None
    rsi_raw_gains: List[float] = []
    rsi_raw_losses: List[float] = []
    avg_g_raw: Optional[float] = None
    avg_l_raw: Optional[float] = None
    rsi_raw_hist: Deque[float] = deque(maxlen=14)
    prev_rsi_raw: Optional[float] = None
    prev_rsi_ma_raw: Optional[float] = None
    rsi_raw_up_age = 999

    rsi_log_gains: List[float] = []
    rsi_log_losses: List[float] = []
    avg_g_log: Optional[float] = None
    avg_l_log: Optional[float] = None
    rsi_log_hist: Deque[float] = deque(maxlen=14)
    prev_rsi_log: Optional[float] = None
    prev_rsi_ma_log: Optional[float] = None
    rsi_log_up_age = 999

    # MACD(12, 26, 9) raw
    ema12: Optional[float] = None
    ema26: Optional[float] = None
    sig9: Optional[float] = None
    prev_macd: Optional[float] = None
    prev_hist: Optional[float] = None

    # Volume EMAs & red-bar streaks (strictly dropout-masked)
    vol_ema5: Optional[float] = None
    vol_ema20: Optional[float] = None
    prev_vol: Optional[float] = None
    vol_red_streak = 0
    last_vol_valid = False

    k20 = 2.0 / 21.0
    k12 = 2.0 / 13.0
    k26 = 2.0 / 27.0
    k9 = 2.0 / 10.0
    k5 = 2.0 / 6.0

    cold_streak = 0

    for i in range(n):
        gap_reset = False
        if (
            i > 0
            and records[i].timestamp is not None
            and records[i - 1].timestamp is not None
        ):
            dt = records[i].timestamp - records[i - 1].timestamp
            if dt > gap_sec or dt < 0:
                gap_reset = True

        if gap_reset:
            hist_mults.clear()
            hist_log2.clear()
            hist_vols.clear()
            ema20_raw = ema20_log = prev_ema20_raw = prev_ema20_log = None
            prev_ma20_raw = prev2_ma20_raw = None
            prev_c_raw = prev_c_log = None
            rsi_raw_gains.clear()
            rsi_raw_losses.clear()
            avg_g_raw = avg_l_raw = None
            rsi_raw_hist.clear()
            prev_rsi_raw = prev_rsi_ma_raw = None
            rsi_raw_up_age = 999
            rsi_log_gains.clear()
            rsi_log_losses.clear()
            avg_g_log = avg_l_log = None
            rsi_log_hist.clear()
            prev_rsi_log = prev_rsi_ma_log = None
            rsi_log_up_age = 999
            ema12 = ema26 = sig9 = prev_macd = prev_hist = None
            vol_ema5 = vol_ema20 = prev_vol = None
            vol_red_streak = 0
            last_vol_valid = False
            cold_streak = 0

        seg_ready = len(hist_mults) >= 26
        ma20_now = (sum(hist_mults[-20:]) / 20.0) if len(hist_mults) >= 20 else None
        spike_plateau = any(m >= 50.0 for m in hist_mults[-20:]) if hist_mults else False

        ema20_raw_x2_up = (
            seg_ready
            and prev_ema20_raw is not None
            and ema20_raw is not None
            and prev_ema20_raw <= 2.0
            and ema20_raw > 2.0
        )
        ma20_raw_x2_up = (
            seg_ready
            and prev_ma20_raw is not None
            and ma20_now is not None
            and prev_ma20_raw <= 2.0
            and ma20_now > 2.0
        )
        ema20_log_x2_up = (
            seg_ready
            and prev_ema20_log is not None
            and ema20_log is not None
            and prev_ema20_log <= 1.0
            and ema20_log > 1.0
        )
        trough_hook_up = (
            seg_ready
            and (
                (prev_ema20_raw is not None and ema20_raw is not None and prev_ema20_raw <= 2.08 and ema20_raw > prev_ema20_raw)
                or (prev_ma20_raw is not None and ma20_now is not None and prev_ma20_raw <= 2.12 and ma20_now > prev_ma20_raw)
            )
        )

        rsi_raw_now = rsi_raw_hist[-1] if rsi_raw_hist else None
        rsi_ma_raw_now = (sum(rsi_raw_hist) / len(rsi_raw_hist)) if len(rsi_raw_hist) == 14 else None
        rsi_log_now = rsi_log_hist[-1] if rsi_log_hist else None
        rsi_ma_log_now = (sum(rsi_log_hist) / len(rsi_log_hist)) if len(rsi_log_hist) == 14 else None

        rsi_raw_cross_now = (
            prev_rsi_raw is not None
            and prev_rsi_ma_raw is not None
            and rsi_raw_now is not None
            and rsi_ma_raw_now is not None
            and prev_rsi_raw <= prev_rsi_ma_raw
            and rsi_raw_now > rsi_ma_raw_now
        )
        rsi_log_cross_now = (
            prev_rsi_log is not None
            and prev_rsi_ma_log is not None
            and rsi_log_now is not None
            and rsi_ma_log_now is not None
            and prev_rsi_log <= prev_rsi_ma_log
            and rsi_log_now > rsi_ma_log_now
        )
        rsi_raw_bull = (
            rsi_raw_now is not None
            and rsi_ma_raw_now is not None
            and (rsi_raw_now > rsi_ma_raw_now or rsi_raw_up_age <= 3)
        )
        rsi_log_bull = (
            rsi_log_now is not None
            and rsi_ma_log_now is not None
            and (rsi_log_now > rsi_ma_log_now or rsi_log_up_age <= 3)
        )

        macd_flat_eq = (
            prev_macd is not None
            and abs(prev_macd) <= 2.5
            and (not spike_plateau)
        )

        vol_contracting = (
            last_vol_valid
            and len(hist_vols) >= 20
            and vol_ema5 is not None
            and vol_ema20 is not None
            and (
                (vol_ema5 < vol_ema20 * 0.995)
                or (vol_red_streak >= 2)
            )
        )

        s1 = bool((ema20_raw_x2_up or ma20_raw_x2_up) and rsi_raw_bull and vol_contracting)
        s2 = bool(ema20_log_x2_up and rsi_log_bull and vol_contracting)
        s3 = bool(trough_hook_up and macd_flat_eq and (rsi_raw_bull or rsi_log_bull) and vol_contracting)
        s4 = bool(seg_ready and vol_contracting)
        s5 = bool(ema20_raw_x2_up or ma20_raw_x2_up)
        s6 = bool(seg_ready and (rsi_raw_cross_now or rsi_log_cross_now))

        out.append({
            "seg_ready": seg_ready,
            "gap_reset": gap_reset,
            "cold_streak": cold_streak,
            "vol_valid": last_vol_valid,
            "vol_contracting": vol_contracting,
            "spike_plateau": spike_plateau,
            "S1_RAW_EMA20_X2_RSI_VOL": s1,
            "S2_LOG2_EMA20_X2_RSI_VOL": s2,
            "S3_TROUGH_HOOK_MACD_FLAT_VOL": s3,
            "S4_VOL_CONTRACT_ONLY": s4,
            "S5_RAW_MA20_X2_ONLY": s5,
            "S6_RSI_UP_CROSS_ONLY": s6,
        })

        # ── Advance strictly causal state AFTER deciding round `i` ──
        c_i = float(records[i].crash)
        l_i = math.log2(max(1.0, c_i))
        hist_mults.append(c_i)
        hist_log2.append(l_i)
        cold_streak = 0 if c_i >= 2.0 else (cold_streak + 1)

        prev_ma20_raw = ma20_now
        prev_ema20_raw = ema20_raw
        prev_ema20_log = ema20_log
        ema20_raw = c_i if ema20_raw is None else (c_i * k20 + ema20_raw * (1.0 - k20))
        ema20_log = l_i if ema20_log is None else (l_i * k20 + ema20_log * (1.0 - k20))

        # Wilder RSI(14) Raw
        if prev_c_raw is not None:
            d_r = c_i - prev_c_raw
            g_r = max(0.0, d_r)
            ls_r = max(0.0, -d_r)
            if avg_g_raw is None:
                rsi_raw_gains.append(g_r)
                rsi_raw_losses.append(ls_r)
                if len(rsi_raw_gains) == 14:
                    avg_g_raw = sum(rsi_raw_gains) / 14.0
                    avg_l_raw = sum(rsi_raw_losses) / 14.0
            else:
                avg_g_raw = (avg_g_raw * 13.0 + g_r) / 14.0
                avg_l_raw = (avg_l_raw * 13.0 + ls_r) / 14.0
            if avg_g_raw is not None and avg_l_raw is not None:
                if avg_l_raw == 0.0 and avg_g_raw == 0.0:
                    val_r = 50.0
                elif avg_l_raw == 0.0:
                    val_r = 100.0
                else:
                    rs_r = avg_g_raw / avg_l_raw
                    val_r = 100.0 - (100.0 / (1.0 + rs_r))
                prev_rsi_raw = rsi_raw_hist[-1] if rsi_raw_hist else None
                prev_rsi_ma_raw = (sum(rsi_raw_hist) / 14.0) if len(rsi_raw_hist) == 14 else None
                rsi_raw_hist.append(val_r)
                new_ma_r = (sum(rsi_raw_hist) / 14.0) if len(rsi_raw_hist) == 14 else None
                if (
                    prev_rsi_raw is not None
                    and prev_rsi_ma_raw is not None
                    and new_ma_r is not None
                    and prev_rsi_raw <= prev_rsi_ma_raw
                    and val_r > new_ma_r
                ):
                    rsi_raw_up_age = 0
                else:
                    rsi_raw_up_age = min(999, rsi_raw_up_age + 1)
        prev_c_raw = c_i

        # Wilder RSI(14) Log2
        if prev_c_log is not None:
            d_l = l_i - prev_c_log
            g_l = max(0.0, d_l)
            ls_l = max(0.0, -d_l)
            if avg_g_log is None:
                rsi_log_gains.append(g_l)
                rsi_log_losses.append(ls_l)
                if len(rsi_log_gains) == 14:
                    avg_g_log = sum(rsi_log_gains) / 14.0
                    avg_l_log = sum(rsi_log_losses) / 14.0
            else:
                avg_g_log = (avg_g_log * 13.0 + g_l) / 14.0
                avg_l_log = (avg_l_log * 13.0 + ls_l) / 14.0
            if avg_g_log is not None and avg_l_log is not None:
                if avg_l_log == 0.0 and avg_g_log == 0.0:
                    val_l = 50.0
                elif avg_l_log == 0.0:
                    val_l = 100.0
                else:
                    rs_l = avg_g_log / avg_l_log
                    val_l = 100.0 - (100.0 / (1.0 + rs_l))
                prev_rsi_log = rsi_log_hist[-1] if rsi_log_hist else None
                prev_rsi_ma_log = (sum(rsi_log_hist) / 14.0) if len(rsi_log_hist) == 14 else None
                rsi_log_hist.append(val_l)
                new_ma_l = (sum(rsi_log_hist) / 14.0) if len(rsi_log_hist) == 14 else None
                if (
                    prev_rsi_log is not None
                    and prev_rsi_ma_log is not None
                    and new_ma_l is not None
                    and prev_rsi_log <= prev_rsi_ma_log
                    and val_l > new_ma_l
                ):
                    rsi_log_up_age = 0
                else:
                    rsi_log_up_age = min(999, rsi_log_up_age + 1)
        prev_c_log = l_i

        # MACD(12, 26, 9)
        if ema12 is None:
            ema12 = c_i
            ema26 = c_i
        else:
            ema12 = c_i * k12 + ema12 * (1.0 - k12)
            ema26 = c_i * k26 + ema26 * (1.0 - k26)
        cur_macd = ema12 - ema26
        sig9 = cur_macd if sig9 is None else (cur_macd * k9 + sig9 * (1.0 - k9))
        prev_macd = cur_macd
        prev_hist = cur_macd - sig9

        # Dropout-masked Bet Volume
        b_i = records[i].total_bets
        if b_i is not None and b_i > 0:
            vf = float(b_i)
            hist_vols.append(vf)
            vol_ema5 = vf if vol_ema5 is None else (vf * k5 + vol_ema5 * (1.0 - k5))
            vol_ema20 = vf if vol_ema20 is None else (vf * k20 + vol_ema20 * (1.0 - k20))
            if prev_vol is not None and last_vol_valid:
                vol_red_streak = (vol_red_streak + 1) if vf < prev_vol else 0
            else:
                vol_red_streak = 0
            prev_vol = vf
            last_vol_valid = True
        else:
            last_vol_valid = False
            vol_red_streak = 0

    return out


# =============================================================================
# 3. Pillar A: Causal Conditional Survival & Cold-Streak Physics Audit
# =============================================================================
def audit_sweetspot_signal_physics(
    records: Sequence[RoundRecord],
    features: Sequence[Dict[str, Any]],
    horizon_windows: Tuple[int, ...] = (20, 40),
    cold_thresholds: Tuple[int, ...] = (6, 8, 10, 11, 12),
) -> Dict[str, Any]:
    """
    Tests whether each sweetspot signal alters:
      - Next-round >=2.0x hit rate (with Wilson CI, binomial p-val & BH-FDR q-val)
      - Forward W-round cold-streak probabilities P(max_cold >= K) censored at gaps
    """
    n = len(records)
    # Build forward segment lengths so windows never cross an outage gap
    seg_rem = [1] * n
    for i in range(n - 2, -1, -1):
        if features[i + 1]["gap_reset"]:
            seg_rem[i] = 1
        else:
            seg_rem[i] = seg_rem[i + 1] + 1

    base_total = 0
    base_hits = 0
    for i in range(n):
        if features[i]["seg_ready"]:
            base_total += 1
            if records[i].crash >= 2.0:
                base_hits += 1
    p_base = (float(base_hits) / float(base_total)) if base_total > 0 else 0.489

    def _eval_subset(indices: Sequence[int]) -> Dict[str, Any]:
        cnt = len(indices)
        hits1 = sum(1 for idx in indices if records[idx].crash >= 2.0)
        p1 = (float(hits1) / float(cnt)) if cnt > 0 else 0.0
        ci_lo, ci_hi = _wilson_ci(hits1, cnt)
        pval = _two_sided_binomial_p(hits1, cnt, p_base) if cnt > 0 else 1.0

        horizon_stats: Dict[str, Any] = {}
        for w in horizon_windows:
            w_rounds = 0
            w_hits = 0
            max_colds: List[int] = []
            valid_w_trigs = 0
            for idx in indices:
                avail = min(w, seg_rem[idx])
                if avail < max(10, w // 2):
                    continue
                valid_w_trigs += 1
                cur_c = 0
                best_c = 0
                for off in range(avail):
                    c_val = records[idx + off].crash
                    w_rounds += 1
                    if c_val >= 2.0:
                        w_hits += 1
                        cur_c = 0
                    else:
                        cur_c += 1
                        if cur_c > best_c:
                            best_c = cur_c
                max_colds.append(best_c)
            p_win = (float(w_hits) / float(w_rounds)) if w_rounds > 0 else 0.0
            cold_probs = {
                f"p_cold_ge_{k}": round(
                    sum(1 for mc in max_colds if mc >= k) / float(valid_w_trigs), 5
                )
                if valid_w_trigs > 0
                else 0.0
                for k in cold_thresholds
            }
            horizon_stats[f"W{w}"] = {
                "valid_windows": valid_w_trigs,
                "window_ge2x_rate": round(p_win, 5),
                "window_lift_vs_base": round(p_win - p_base, 5),
                "mean_max_cold": round(statistics.mean(max_colds), 3) if max_colds else 0.0,
                **cold_probs,
            }

        return {
            "n_triggers": cnt,
            "trigger_rate_pct": round(100.0 * float(cnt) / max(1, base_total), 3),
            "next_ge2x_rate": round(p1, 5),
            "lift_vs_base": round(p1 - p_base, 5),
            "wilson_ci95": [round(ci_lo, 5), round(ci_hi, 5)],
            "raw_p_value": round(pval, 6),
            "horizons": horizon_stats,
        }

    # Unconditional baseline sampled systematically (stride=10 for speed & zero bias)
    all_ready = [i for i in range(n) if features[i]["seg_ready"]]
    baseline_sample = all_ready[::10] if len(all_ready) > 5000 else all_ready
    base_summary = _eval_subset(baseline_sample)
    base_summary["n_triggers"] = base_total
    base_summary["next_ge2x_rate"] = round(p_base, 5)
    base_summary["lift_vs_base"] = 0.0
    base_summary["raw_p_value"] = 1.0
    base_summary["bh_fdr_q"] = 1.0

    sig_results: Dict[str, Any] = {}
    pvals_ordered: List[float] = []
    for sig_name in SIGNAL_FAMILIES:
        idxs = [i for i in range(n) if features[i].get(sig_name, False)]
        st = _eval_subset(idxs)
        sig_results[sig_name] = st
        pvals_ordered.append(st["raw_p_value"])

    qvals = _benjamini_hochberg(pvals_ordered)
    for sig_name, q_val in zip(SIGNAL_FAMILIES, qvals):
        sig_results[sig_name]["bh_fdr_q"] = q_val

    return {
        "total_rounds": n,
        "ready_rounds": base_total,
        "unconditional_ge2x_rate": round(p_base, 5),
        "baseline": base_summary,
        "signals": sig_results,
    }


# =============================================================================
# 4. Pillar B & C: P1 Core + Sweetspot Turbo Grid, Walk-Forward & Bootstrap
# =============================================================================
@dataclass
class P1SweetspotSpec:
    name: str
    arch_mode: str  # BASELINE | MODE_A_FULL_SWITCH | MODE_B_CUSHION_CARTRIDGE | MODE_C_HOUSE_MONEY
    signal_name: str = "NONE"
    initial_p1_bankroll: float = 800.0
    # Baseline / Core parameters
    core_t: int = 5
    core_m: int = 10
    core_t_cap: int = 6
    core_vault_share: float = 0.50
    # Turbo parameters during active Sweetspot window
    turbo_t: int = 2
    turbo_m: int = 7
    turbo_t_cap: int = 7
    turbo_window_rounds: int = 35
    turbo_cartridge_pct: float = 0.20
    turbo_vault_share: float = 0.60
    min_vault_cushion_kes: float = 40.0
    max_24h_dd_pct: float = 0.30


def simulate_p1_variant(
    records: Sequence[RoundRecord],
    features: Sequence[Dict[str, Any]],
    spec: P1SweetspotSpec,
) -> Dict[str, Any]:
    """
    Executes a single P1 variant with:
      - Zero mid-sequence contract mutation (locked T, M, unit, t_cap until cycle finishes)
      - Exact double-entry ledger conservation (`wager + vault == initial + realized_pnl`)
      - Separate accounting for Core cycles vs. Turbo cycles & average unit scale ratio
    """
    n = len(records)
    p1_wager = float(spec.initial_p1_bankroll)
    p1_vault = 0.0
    realized_pnl = 0.0

    seq_active = False
    seq_is_turbo = False
    seq_step = 0
    seq_cap = spec.core_t_cap
    seq_unit = 0.0
    seq_spent = 0.0

    turbo_window_left = 0
    turbo_cartridge_rem = 0.0
    turbo_cooldown = 0

    core_wins = core_stops = 0
    turbo_entries = turbo_wins = turbo_stops = 0
    core_units: List[float] = []
    turbo_units: List[float] = []
    sweetspot_triggers = 0

    ts_cursor = float(records[0].timestamp) if (n > 0 and records[0].timestamp is not None) else 0.0
    eq_24h_q: deque = deque([(ts_cursor, spec.initial_p1_bankroll)])
    equity_curve: List[float] = [spec.initial_p1_bankroll]
    round_pnls: List[float] = []
    round_activity: List[float] = []

    for i in range(n):
        rec = records[i]
        feat = features[i]
        c = float(rec.crash)
        ts_cursor = float(rec.timestamp) if rec.timestamp is not None else (ts_cursor + 5.0)

        while eq_24h_q and eq_24h_q[0][0] < ts_cursor - 86400.0:
            eq_24h_q.popleft()
        eq_cur = p1_wager + p1_vault
        pk24 = eq_24h_q[0][1] if eq_24h_q else spec.initial_p1_bankroll
        dd24 = max(0.0, pk24 - eq_cur) / max(1e-9, pk24)
        # Drawdown brake strictly halts Turbo escalation (falls back to Core T=5/M=10 without confounding baseline)
        dd_brake = (dd24 >= spec.max_24h_dd_pct) and (spec.arch_mode != "BASELINE")
        if dd_brake:
            turbo_window_left = 0

        if turbo_cooldown > 0:
            turbo_cooldown -= 1

        # Open / refresh Sweetspot Turbo window strictly causally (<= t-1)
        if spec.arch_mode != "BASELINE" and spec.signal_name != "NONE":
            if feat.get(spec.signal_name, False) and (not dd_brake) and turbo_cooldown == 0:
                sweetspot_triggers += 1
                denom_need = float((2 ** spec.turbo_m) - 1)
                if spec.arch_mode == "MODE_A_FULL_SWITCH":
                    turbo_window_left = spec.turbo_window_rounds
                    turbo_cartridge_rem = p1_wager
                elif spec.arch_mode == "MODE_B_CUSHION_CARTRIDGE":
                    alloc = min(p1_wager * spec.turbo_cartridge_pct, p1_wager)
                    if alloc >= denom_need:
                        turbo_window_left = spec.turbo_window_rounds
                        turbo_cartridge_rem = alloc
                elif spec.arch_mode == "MODE_C_HOUSE_MONEY":
                    if p1_vault >= spec.min_vault_cushion_kes:
                        alloc = min(p1_wager, p1_vault * 0.80)
                        if alloc >= denom_need:
                            turbo_window_left = spec.turbo_window_rounds
                            turbo_cartridge_rem = alloc

        if turbo_window_left > 0:
            turbo_window_left -= 1

        # Decide new cycle entry strictly if idle
        if not seq_active and p1_wager >= 1.0:
            cold = int(feat.get("cold_streak", 0))
            denom_t = float((2 ** spec.turbo_m) - 1)
            cap_denom = float((2 ** spec.turbo_t_cap) - 1)
            use_turbo = (
                spec.arch_mode != "BASELINE"
                and (not dd_brake)
                and turbo_window_left > 0
                and turbo_cartridge_rem >= denom_t
                and cold >= spec.turbo_t
            )
            if use_turbo:
                cap_budget = (
                    p1_wager
                    if spec.arch_mode == "MODE_A_FULL_SWITCH"
                    else min(p1_wager, turbo_cartridge_rem)
                )
                u_t = max(1.0, math.floor(cap_budget / denom_t))
                max_needed = u_t * cap_denom
                if max_needed <= p1_wager + 1e-9 and (spec.arch_mode == "MODE_A_FULL_SWITCH" or max_needed <= cap_budget + 1e-9):
                    seq_active = True
                    seq_is_turbo = True
                    seq_step = 0
                    seq_cap = spec.turbo_t_cap
                    seq_unit = float(u_t)
                    seq_spent = 0.0
                    turbo_entries += 1
                    turbo_units.append(seq_unit)
            elif cold >= spec.core_t:
                denom_c = float((2 ** spec.core_m) - 1)
                u_c = max(1.0, math.floor(p1_wager / denom_c))
                if u_c <= p1_wager + 1e-9:
                    seq_active = True
                    seq_is_turbo = False
                    seq_step = 0
                    seq_cap = spec.core_t_cap
                    seq_unit = float(u_c)
                    seq_spent = 0.0
                    core_units.append(seq_unit)

        r_pnl = 0.0
        acted = 0.0
        if seq_active:
            stake = seq_unit * float(2 ** seq_step)
            if 1.0 <= stake <= p1_wager + 1e-9:
                p1_wager -= stake
                seq_spent += stake
                acted = stake
                if c >= 2.0:
                    gross = stake * 2.0
                    net_win = gross - seq_spent
                    p1_wager += gross
                    r_pnl = gross - stake
                    realized_pnl += r_pnl
                    if net_win > 0.0:
                        v_share = (
                            spec.turbo_vault_share if seq_is_turbo else spec.core_vault_share
                        )
                        if v_share > 0.0:
                            v_cut = min(p1_wager, net_win * v_share)
                            p1_wager -= v_cut
                            p1_vault += v_cut
                            if seq_is_turbo and spec.arch_mode != "MODE_A_FULL_SWITCH":
                                turbo_cartridge_rem += max(0.0, net_win - v_cut)
                    if seq_is_turbo:
                        turbo_wins += 1
                    else:
                        core_wins += 1
                    seq_active = False
                    seq_is_turbo = False
                    seq_step = 0
                    seq_spent = 0.0
                else:
                    r_pnl = -stake
                    realized_pnl += r_pnl
                    if seq_is_turbo and spec.arch_mode != "MODE_A_FULL_SWITCH":
                        turbo_cartridge_rem = max(0.0, turbo_cartridge_rem - stake)
                    seq_step += 1
                    if seq_step >= seq_cap:
                        if seq_is_turbo:
                            turbo_stops += 1
                            turbo_window_left = 0
                            turbo_cartridge_rem = 0.0
                            turbo_cooldown = 20
                        else:
                            core_stops += 1
                        seq_active = False
                        seq_is_turbo = False
                        seq_step = 0
                        seq_spent = 0.0
            else:
                seq_active = False
                seq_is_turbo = False
                seq_step = 0
                seq_spent = 0.0

        eq_after = p1_wager + p1_vault
        while eq_24h_q and eq_24h_q[-1][1] <= eq_after:
            eq_24h_q.pop()
        eq_24h_q.append((ts_cursor, eq_after))
        equity_curve.append(eq_after)
        round_pnls.append(r_pnl)
        round_activity.append(acted)

    windows = slice_24h_windows(records)
    win_pnls: List[float] = []
    active_win_pnls: List[float] = []
    win_dds: List[float] = []
    for s_idx, e_idx, _hr in windows:
        sub_eq = equity_curve[s_idx : e_idx + 1]
        if len(sub_eq) < 2:
            continue
        wp = sub_eq[-1] - sub_eq[0]
        win_pnls.append(wp)
        if sum(round_activity[s_idx:e_idx]) > 1e-6:
            active_win_pnls.append(wp)
        w_pk = sub_eq[0]
        w_mdd = 0.0
        for v in sub_eq:
            if v > w_pk:
                w_pk = v
            if w_pk > 0:
                dv = (w_pk - v) / w_pk
                if dv > w_mdd:
                    w_mdd = dv
        win_dds.append(w_mdd * 100.0)

    total_eq = p1_wager + p1_vault
    total_net = total_eq - spec.initial_p1_bankroll
    cons_err = abs(total_eq - (spec.initial_p1_bankroll + realized_pnl))
    pk_all = spec.initial_p1_bankroll
    max_dd_frac = 0.0
    max_dd_abs = 0.0
    for v in equity_curve:
        if v > pk_all:
            pk_all = v
        if pk_all > 0:
            drop_abs = pk_all - v
            drop_frac = drop_abs / pk_all
            if drop_frac > max_dd_frac:
                max_dd_frac = drop_frac
            if drop_abs > max_dd_abs:
                max_dd_abs = drop_abs

    avg_core_u = statistics.mean(core_units) if core_units else 0.0
    avg_turbo_u = statistics.mean(turbo_units) if turbo_units else 0.0
    if spec.arch_mode == "BASELINE":
        unit_scale_ratio = 1.0
    else:
        unit_scale_ratio = (avg_turbo_u / avg_core_u) if (avg_core_u > 0 and avg_turbo_u > 0) else 0.0
    calmar = (total_net / max(1.0, max_dd_abs))

    sorted_24 = sorted(win_pnls)
    sorted_act_24 = sorted(active_win_pnls)
    return {
        "name": spec.name,
        "arch_mode": spec.arch_mode,
        "signal": spec.signal_name,
        "turbo_params": f"T={spec.turbo_t}/M={spec.turbo_m}/W={spec.turbo_window_rounds}",
        "total_net_pnl": round(total_net, 2),
        "p1_vault": round(p1_vault, 2),
        "p1_wager_end": round(p1_wager, 2),
        "windows_24h": len(win_pnls),
        "active_windows_24h": len(active_win_pnls),
        "mean_24h_pnl": round(statistics.mean(sorted_24), 2) if sorted_24 else 0.0,
        "median_24h_pnl": round(_percentile(sorted_24, 0.50), 2),
        "active_median_24h_pnl": round(_percentile(sorted_act_24, 0.50), 2),
        "worst_24h_pnl": round(sorted_24[0], 2) if sorted_24 else 0.0,
        "max_dd_pct": round(max_dd_frac * 100.0, 2),
        "max_24h_dd_pct": round(max(win_dds) if win_dds else 0.0, 2),
        "calmar_ratio": round(calmar, 3),
        "core_wins": core_wins,
        "core_stops": core_stops,
        "sweetspot_triggers": sweetspot_triggers,
        "turbo_entries": turbo_entries,
        "turbo_wins": turbo_wins,
        "turbo_stops": turbo_stops,
        "avg_core_unit": round(avg_core_u, 2),
        "avg_turbo_unit": round(avg_turbo_u, 2),
        "unit_scale_ratio": round(unit_scale_ratio, 2),
        "double_entry_conserved": cons_err < 1e-6,
        "conservation_error": round(cons_err, 8),
        "_round_pnls": round_pnls,
    }


def block_bootstrap_mc(
    round_pnls: Sequence[float],
    initial_bankroll: float = 800.0,
    n_paths: int = 1000,
    block_len: int = 50,
    seed: int = 20261216,
) -> Dict[str, Any]:
    n = len(round_pnls)
    paths = max(50, int(n_paths))
    blk = max(1, min(int(block_len), max(1, n)))
    if n < 2:
        return {"mean_pnl": 0.0, "p5_pnl": 0.0, "p95_pnl": 0.0, "prob_profitable": 0.0}

    max_start = n - blk
    n_blocks = max(1, (n + blk - 1) // blk)
    win_s = sum(round_pnls[:blk])
    block_sums: List[float] = [win_s]
    for st in range(1, max_start + 1):
        win_s += round_pnls[st + blk - 1] - round_pnls[st - 1]
        block_sums.append(win_s)
    rng = random.Random(seed)
    path_pnls: List[float] = []
    prof = 0
    for _ in range(paths):
        cum = 0.0
        for _b in range(n_blocks):
            cum += block_sums[rng.randint(0, max_start)]
        path_pnls.append(cum)
        if cum > 0.0:
            prof += 1
    path_pnls.sort()
    return {
        "mean_pnl": round(statistics.mean(path_pnls), 2),
        "p5_pnl": round(_percentile(path_pnls, 0.05), 2),
        "p95_pnl": round(_percentile(path_pnls, 0.95), 2),
        "prob_profitable": round(float(prof) / float(paths), 4),
    }


def run_phase1_sweetspot_audit(
    records: Sequence[RoundRecord],
    initial_p1_bankroll: float = 800.0,
    n_folds: int = 5,
    n_bootstrap_paths: int = 1000,
    gap_sec: float = 180.0,
    seed: int = 20261216,
) -> Dict[str, Any]:
    """
    Executes the full Phase-1 Sweetspot Quantitative Audit:
      - Pillar A: Conditional hit-rate & W=20/40 cold-streak survival audit
      - Pillar B: Grid across Modes (A Full Switch, B Cushion Cartridge, C House-Money)
                  & Signal Families (S1..S3) & (T_turbo, M_turbo)
      - Pillar C: 5-fold chronological OOS walk-forward & 1,000-path block bootstrap
                  with strict Phase-2 GO/NO-GO promotion gating.
    """
    features = compute_causal_sweetspot_features(records, gap_sec=gap_sec)
    physics = audit_sweetspot_signal_physics(records, features)

    specs: List[P1SweetspotSpec] = [
        P1SweetspotSpec(
            name="P1_BASELINE_T5_M10",
            arch_mode="BASELINE",
            signal_name="NONE",
            initial_p1_bankroll=initial_p1_bankroll,
        )
    ]

    candidate_signals = (
        "S1_RAW_EMA20_X2_RSI_VOL",
        "S2_LOG2_EMA20_X2_RSI_VOL",
        "S3_TROUGH_HOOK_MACD_FLAT_VOL",
    )
    param_combos = (
        (1, 5, 5, 25),
        (2, 6, 6, 35),
        (2, 7, 6, 35),
        (3, 8, 6, 40),
        (2, 9, 7, 45),
    )
    for sig in candidate_signals:
        for t_t, m_t, cap_t, w_len in param_combos:
            short_s = sig.split("_")[0]
            specs.append(
                P1SweetspotSpec(
                    name=f"{short_s}_MODB_T{t_t}_M{m_t}_W{w_len}",
                    arch_mode="MODE_B_CUSHION_CARTRIDGE",
                    signal_name=sig,
                    initial_p1_bankroll=initial_p1_bankroll,
                    turbo_t=t_t,
                    turbo_m=m_t,
                    turbo_t_cap=cap_t,
                    turbo_window_rounds=w_len,
                    turbo_cartridge_pct=0.30,
                    turbo_vault_share=0.60,
                )
            )
            specs.append(
                P1SweetspotSpec(
                    name=f"{short_s}_MODC_HM_T{t_t}_M{m_t}_W{w_len}",
                    arch_mode="MODE_C_HOUSE_MONEY",
                    signal_name=sig,
                    initial_p1_bankroll=initial_p1_bankroll,
                    turbo_t=t_t,
                    turbo_m=m_t,
                    turbo_t_cap=cap_t,
                    turbo_window_rounds=w_len,
                    turbo_vault_share=0.60,
                    min_vault_cushion_kes=max(20.0, 0.05 * initial_p1_bankroll),
                )
            )
        # Include 2 unhedged Mode A full-switch stress tests for forensic comparison
        specs.append(
            P1SweetspotSpec(
                name=f"{sig.split('_')[0]}_MODA_FULL_T2_M7_W35",
                arch_mode="MODE_A_FULL_SWITCH",
                signal_name=sig,
                initial_p1_bankroll=initial_p1_bankroll,
                turbo_t=2,
                turbo_m=7,
                turbo_t_cap=7,
                turbo_window_rounds=35,
            )
        )
        specs.append(
            P1SweetspotSpec(
                name=f"{sig.split('_')[0]}_MODA_FULL_T3_M8_W35",
                arch_mode="MODE_A_FULL_SWITCH",
                signal_name=sig,
                initial_p1_bankroll=initial_p1_bankroll,
                turbo_t=3,
                turbo_m=8,
                turbo_t_cap=8,
                turbo_window_rounds=35,
            )
        )

    n = len(records)
    fold_len = max(1, n // max(1, int(n_folds)))
    fold_slices: List[Tuple[int, int, int, List[Dict[str, Any]]]] = []
    for f_i in range(int(n_folds)):
        s_i = f_i * fold_len
        e_i = n if f_i == (int(n_folds) - 1) else min(n, (f_i + 1) * fold_len)
        if e_i > s_i:
            f_feats = compute_causal_sweetspot_features(records[s_i:e_i], gap_sec=gap_sec)
            fold_slices.append((f_i + 1, s_i, e_i, f_feats))

    variants: Dict[str, Any] = {}
    base_res: Optional[Dict[str, Any]] = None
    base_mc: Optional[Dict[str, Any]] = None
    base_prof_folds = 0

    for spec in specs:
        full = simulate_p1_variant(records, features, spec)
        r_pnls = full.pop("_round_pnls", [])
        mc = block_bootstrap_mc(
            r_pnls,
            initial_bankroll=initial_p1_bankroll,
            n_paths=n_bootstrap_paths,
            block_len=50,
            seed=seed,
        )

        fold_rows: List[Dict[str, Any]] = []
        for fid, s_i, e_i, f_feats in fold_slices:
            f_sim = simulate_p1_variant(records[s_i:e_i], f_feats, spec)
            f_sim.pop("_round_pnls", None)
            fold_rows.append({
                "fold": fid,
                "net_pnl": f_sim["total_net_pnl"],
                "max_dd_pct": f_sim["max_dd_pct"],
                "turbo_entries": f_sim["turbo_entries"],
                "turbo_stops": f_sim["turbo_stops"],
                "conserved": f_sim["double_entry_conserved"],
            })

        prof_folds = sum(1 for fr in fold_rows if fr["net_pnl"] > 0.0)
        worst_fold = min((fr["net_pnl"] for fr in fold_rows), default=0.0)

        if spec.arch_mode == "BASELINE":
            base_res = full
            base_mc = mc
            base_prof_folds = prof_folds

        pnl_delta = round(full["total_net_pnl"] - (base_res["total_net_pnl"] if base_res else 0.0), 2)
        med24_delta = round(full["median_24h_pnl"] - (base_res["median_24h_pnl"] if base_res else 0.0), 2)
        dd_delta = round(full["max_dd_pct"] - (base_res["max_dd_pct"] if base_res else 0.0), 2)

        promotes = (
            spec.arch_mode != "BASELINE"
            and full["double_entry_conserved"]
            and pnl_delta > 0.0
            and med24_delta >= 0.0
            and prof_folds >= max(3, base_prof_folds)
            and full["calmar_ratio"] >= (base_res["calmar_ratio"] if base_res else 0.0)
            and full["max_dd_pct"] <= ((base_res["max_dd_pct"] if base_res else 100.0) + 2.0)
            and mc["prob_profitable"] >= (base_mc["prob_profitable"] if base_mc else 0.0)
        )

        variants[spec.name] = {
            **full,
            "pnl_delta_vs_base": pnl_delta,
            "med24h_delta_vs_base": med24_delta,
            "dd_delta_vs_base": dd_delta,
            "wf_profitable_folds": prof_folds,
            "wf_folds_total": len(fold_rows),
            "wf_worst_fold_pnl": round(worst_fold, 2),
            "mc_prob_profitable": mc["prob_profitable"],
            "mc_mean_pnl": mc["mean_pnl"],
            "mc_p5_pnl": mc["p5_pnl"],
            "mc_p95_pnl": mc["p95_pnl"],
            "phase2_promote_gate": promotes,
        }

    ranked = sorted(
        (v for k, v in variants.items() if k != "P1_BASELINE_T5_M10"),
        key=lambda x: (
            1 if x["phase2_promote_gate"] else 0,
            x["calmar_ratio"],
            x["total_net_pnl"],
        ),
        reverse=True,
    )
    promoted = [v["name"] for v in ranked if v["phase2_promote_gate"]]

    return {
        "total_rounds": n,
        "initial_p1_bankroll": initial_p1_bankroll,
        "pillar_a_signal_physics": physics,
        "baseline": variants["P1_BASELINE_T5_M10"],
        "top_10_variants": ranked[:10],
        "promoted_for_phase2": promoted,
        "phase2_go_decision": "GO" if promoted else "NO_GO_KEEP_BASELINE",
        "all_variants": variants,
    }


def format_markdown_report(report: Dict[str, Any]) -> str:
    lines: List[str] = [
        "# Phase-1 Panel 1 Sweetspot Quantitative Audit",
        f"- **Total Rounds:** {report['total_rounds']:,}",
        f"- **Initial P1 Bankroll:** {report['initial_p1_bankroll']:.2f}",
        f"- **Phase-2 Decision:** `{report['phase2_go_decision']}`",
        "",
        "## Pillar A: Causal Signal Physics (`<= t-1`, Gap-Censored)",
        f"- **Unconditional `>=2.0x` rate:** {report['pillar_a_signal_physics']['unconditional_ge2x_rate']:.5f}",
        "",
        "| Signal | Triggers | % Ready | Next >=2x | Lift | BH-FDR q | W20 >=2x | W20 P(cold>=10) | W40 P(cold>=10) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for sig_name, st in report["pillar_a_signal_physics"]["signals"].items():
        w20 = st["horizons"].get("W20", {})
        w40 = st["horizons"].get("W40", {})
        lines.append(
            f"| `{sig_name}` | {st['n_triggers']} | {st['trigger_rate_pct']:.2f}% | "
            f"{st['next_ge2x_rate']:.5f} | {st['lift_vs_base']:+.5f} | {st['bh_fdr_q']:.4f} | "
            f"{w20.get('window_ge2x_rate', 0.0):.5f} | {w20.get('p_cold_ge_10', 0.0):.5f} | "
            f"{w40.get('p_cold_ge_10', 0.0):.5f} |"
        )

    b = report["baseline"]
    lines.extend([
        "",
        "## Pillar B & C: Baseline vs Top Sweetspot Candidates",
        "| Variant | Mode | Net PnL | Delta | Med24h | MaxDD% | Calmar | ScaleX | Turbo W/S | WF Folds | MC P(Prof) | Gate |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---|",
        f"| `{b['name']}` | `{b['arch_mode']}` | {b['total_net_pnl']:.2f} | 0.00 | {b['median_24h_pnl']:.2f} | "
        f"{b['max_dd_pct']:.2f}% | {b['calmar_ratio']:.3f} | 1.00x | 0/0 | "
        f"{b['wf_profitable_folds']}/{b['wf_folds_total']} | {b['mc_prob_profitable']:.3f} | BASELINE |",
    ])
    for v in report["top_10_variants"]:
        gate = "PASS" if v["phase2_promote_gate"] else "FAIL"
        lines.append(
            f"| `{v['name']}` | `{v['arch_mode']}` | {v['total_net_pnl']:.2f} | {v['pnl_delta_vs_base']:+.2f} | "
            f"{v['median_24h_pnl']:.2f} | {v['max_dd_pct']:.2f}% | {v['calmar_ratio']:.3f} | "
            f"{v['unit_scale_ratio']:.2f}x | {v['turbo_wins']}/{v['turbo_stops']} | "
            f"{v['wf_profitable_folds']}/{v['wf_folds_total']} | {v['mc_prob_profitable']:.3f} | {gate} |"
        )
    return "\n".join(lines) + "\n"


def _generate_synthetic_stress_records(n: int = 8500, seed: int = 42) -> List[RoundRecord]:
    rng = random.Random(seed)
    out: List[RoundRecord] = []
    t0 = 1700000000.0
    for i in range(n):
        u = max(1e-6, rng.random())
        mult = max(1.0, min(500.0, round(0.99 / u, 2)))
        out.append(
            RoundRecord(
                crash=mult,
                timestamp=t0 + i * 25.0,
                total_bets=rng.randint(120, 620),
                player_peak=rng.randint(30, 180),
            )
        )
    return out


def _main() -> None:
    parser = argparse.ArgumentParser(description="Phase-1 Panel 1 Sweetspot Quantitative Audit")
    parser.add_argument("--archive", type=str, default=str(Path("round_data") / "all_rounds.jsonl"))
    parser.add_argument("--p1-bankroll", type=float, default=800.0)
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--bootstrap-paths", type=int, default=1000)
    parser.add_argument("--out-dir", type=str, default="logs")
    parser.add_argument("--synthetic", action="store_true")
    args = parser.parse_args()

    archive_path = Path(args.archive)
    if archive_path.exists():
        recs = load_round_records_from_path(str(archive_path))
        src_label = str(archive_path)
    elif args.synthetic:
        recs = _generate_synthetic_stress_records()
        src_label = "SYNTHETIC_STRESS_FALLBACK"
    else:
        print(f"File not found: {archive_path.resolve()}")
        return

    rep = run_phase1_sweetspot_audit(
        recs,
        initial_p1_bankroll=args.p1_bankroll,
        n_folds=args.folds,
        n_bootstrap_paths=args.bootstrap_paths,
    )
    rep["source"] = src_label

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "p1_sweetspot_audit.json"
    md_path = out_dir / "p1_sweetspot_audit.md"
    json_path.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    md_path.write_text(format_markdown_report(rep), encoding="utf-8")

    phys = rep["pillar_a_signal_physics"]
    print(
        f"Source={src_label} | Rounds={rep['total_rounds']:,} | Uncond>=2x={phys['unconditional_ge2x_rate']:.5f} "
        f"| Phase2={rep['phase2_go_decision']}"
    )
    print("=== PILLAR A: CAUSAL SIGNAL PHYSICS ===")
    for s_name, st in phys["signals"].items():
        w20 = st["horizons"].get("W20", {})
        print(
            f"{s_name:<30} | N={st['n_triggers']:>5} ({st['trigger_rate_pct']:>5.2f}%) | "
            f"Next2x={st['next_ge2x_rate']:.4f} (lift={st['lift_vs_base']:+.4f}, q={st['bh_fdr_q']:.3f}) | "
            f"W20_2x={w20.get('window_ge2x_rate', 0.0):.4f} | W20_Cold>=10={w20.get('p_cold_ge_10', 0.0):.4f}"
        )

    print("\n=== PILLAR B & C: BASELINE vs TOP SWEETSPOT CANDIDATES ===")
    rows_to_print = [rep["baseline"]] + rep["top_10_variants"]
    for v in rows_to_print:
        gate = "BASE" if v["arch_mode"] == "BASELINE" else ("PASS" if v["phase2_promote_gate"] else "FAIL")
        print(
            f"{v['name']:<34} | PnL={v['total_net_pnl']:>7.2f} ({v['pnl_delta_vs_base']:>+7.2f}) | "
            f"Med24={v['median_24h_pnl']:>6.2f} | DD={v['max_dd_pct']:>5.2f}% | "
            f"Cal={v['calmar_ratio']:>5.2f} | Scale={v['unit_scale_ratio']:>4.2f}x | "
            f"TW/S={v['turbo_wins']:>3}/{v['turbo_stops']:<2} | "
            f"WF={v['wf_profitable_folds']}/{v['wf_folds_total']} | "
            f"MCp={v['mc_prob_profitable']:.3f} | Eq={v['double_entry_conserved']} | {gate}"
        )
    print(f"\nSaved full reports to {json_path} and {md_path}")


if __name__ == "__main__":
    _main()
