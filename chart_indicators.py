#!/usr/bin/env python3
"""
chart_indicators.py — Vectorized quantitative indicators, gap-segment-aware warm-up
handling (never bleeding pre-outage momentum across multi-hour feed disconnects),
dropout-safe directional volume coloring (explicit boundary & index semantics),
and spike-preserving Min-Max viewport decimation.
"""

from __future__ import annotations

from typing import Dict, List, Literal, Optional, Tuple

import numpy as np
import pandas as pd


def _iter_segment_slices(n: int, segment_breaks: Optional[pd.Series]) -> List[Tuple[int, int]]:
    """
    Partition [0, n) into contiguous [start, end) slices separated wherever
    segment_breaks[i] is True. Keeps warm-ups strictly inside continuous feed segments.
    """
    if n <= 0:
        return []
    if segment_breaks is None:
        return [(0, n)]
    brk = np.asarray(segment_breaks.fillna(False).to_numpy(dtype=bool))
    if len(brk) != n or not np.any(brk[1:]):
        return [(0, n)]
    starts = [0] + [int(i) for i in np.flatnonzero(brk[1:]) + 1]
    ends = starts[1:] + [n]
    return list(zip(starts, ends))


def compute_sma(
    series: pd.Series,
    period: int,
    segment_breaks: Optional[pd.Series] = None,
) -> pd.Series:
    p = max(1, int(period))
    s = series.astype(float)
    segs = _iter_segment_slices(len(s), segment_breaks)
    if len(segs) <= 1:
        return s.rolling(window=p, min_periods=p).mean()
    out = pd.Series(np.nan, index=s.index, dtype=float)
    for a, b in segs:
        out.iloc[a:b] = s.iloc[a:b].rolling(window=p, min_periods=p).mean()
    return out


def compute_ema(
    series: pd.Series,
    period: int,
    segment_breaks: Optional[pd.Series] = None,
) -> pd.Series:
    p = max(1, int(period))
    s = series.astype(float)
    segs = _iter_segment_slices(len(s), segment_breaks)
    if len(segs) <= 1:
        return s.ewm(span=p, adjust=False, min_periods=p).mean()
    out = pd.Series(np.nan, index=s.index, dtype=float)
    for a, b in segs:
        out.iloc[a:b] = s.iloc[a:b].ewm(span=p, adjust=False, min_periods=p).mean()
    return out


def compute_bollinger_bands(
    series: pd.Series,
    period: int = 20,
    std_dev: float = 2.0,
    segment_breaks: Optional[pd.Series] = None,
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    p = max(2, int(period))
    s = series.astype(float)
    segs = _iter_segment_slices(len(s), segment_breaks)
    if len(segs) <= 1:
        ma = s.rolling(window=p, min_periods=p).mean()
        sd = s.rolling(window=p, min_periods=p).std(ddof=0)
        upper = ma + sd * float(std_dev)
        lower = ma - sd * float(std_dev)
        return ma, upper, lower

    ma = pd.Series(np.nan, index=s.index, dtype=float)
    upper = pd.Series(np.nan, index=s.index, dtype=float)
    lower = pd.Series(np.nan, index=s.index, dtype=float)
    for a, b in segs:
        seg = s.iloc[a:b]
        m = seg.rolling(window=p, min_periods=p).mean()
        sd = seg.rolling(window=p, min_periods=p).std(ddof=0)
        ma.iloc[a:b] = m
        upper.iloc[a:b] = m + sd * float(std_dev)
        lower.iloc[a:b] = m - sd * float(std_dev)
    return ma, upper, lower


def _compute_wilder_rsi_single(s: pd.Series, p: int, ma_p: int) -> Tuple[pd.Series, pd.Series]:
    delta = s.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)

    avg_gain = gain.ewm(alpha=1.0 / p, adjust=False, min_periods=p).mean()
    avg_loss = loss.ewm(alpha=1.0 / p, adjust=False, min_periods=p).mean()

    rsi = pd.Series(np.nan, index=s.index, dtype=float)
    valid = avg_gain.notna() & avg_loss.notna()
    zero_both = valid & (avg_gain == 0.0) & (avg_loss == 0.0)
    zero_loss = valid & (avg_loss == 0.0) & (avg_gain > 0.0)
    normal = valid & (avg_loss > 0.0)

    rs = avg_gain[normal] / avg_loss[normal]
    rsi.loc[normal] = 100.0 - (100.0 / (1.0 + rs))
    rsi.loc[zero_loss] = 100.0
    rsi.loc[zero_both] = 50.0

    if len(rsi) > 0:
        rsi.iloc[: min(p, len(rsi))] = np.nan

    rsi_ma = rsi.rolling(window=ma_p, min_periods=ma_p).mean()
    return rsi, rsi_ma


def compute_wilder_rsi(
    series: pd.Series,
    period: int = 14,
    ma_period: int = 14,
    segment_breaks: Optional[pd.Series] = None,
) -> Tuple[pd.Series, pd.Series]:
    """
    Wilder's smoothed RSI (alpha = 1 / period) with strict warm-up edge handling:
      - Indices 0 .. period-1 of EACH continuous feed segment remain NaN.
      - Never bleeds pre-outage RSI across multi-hour feed gaps when `segment_breaks` is passed.
    """
    p = max(2, int(period))
    ma_p = max(2, int(ma_period))
    s = series.astype(float)
    segs = _iter_segment_slices(len(s), segment_breaks)
    if len(segs) <= 1:
        return _compute_wilder_rsi_single(s, p, ma_p)

    rsi = pd.Series(np.nan, index=s.index, dtype=float)
    rsi_ma = pd.Series(np.nan, index=s.index, dtype=float)
    for a, b in segs:
        r_seg, rma_seg = _compute_wilder_rsi_single(s.iloc[a:b], p, ma_p)
        rsi.iloc[a:b] = r_seg
        rsi_ma.iloc[a:b] = rma_seg
    return rsi, rsi_ma


def compute_macd(
    series: pd.Series,
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
    segment_breaks: Optional[pd.Series] = None,
) -> Dict[str, pd.Series]:
    """
    Standard MACD (fast EMA - slow EMA), Signal EMA, and Histogram.
    Warm-up resets cleanly at each `segment_breaks` outage boundary so post-outage
    bars re-warm over `slow + signal - 1` continuous bars.
    """
    f = max(2, int(fast))
    sl = max(f + 1, int(slow))
    sig = max(2, int(signal))
    s = series.astype(float)

    segs = _iter_segment_slices(len(s), segment_breaks)
    if len(segs) <= 1:
        ema_fast = s.ewm(span=f, adjust=False, min_periods=f).mean()
        ema_slow = s.ewm(span=sl, adjust=False, min_periods=sl).mean()
        macd_line = ema_fast - ema_slow
        signal_line = macd_line.ewm(span=sig, adjust=False, min_periods=sig).mean()
        hist = macd_line - signal_line
        return {"macd": macd_line, "signal": signal_line, "hist": hist}

    macd_line = pd.Series(np.nan, index=s.index, dtype=float)
    signal_line = pd.Series(np.nan, index=s.index, dtype=float)
    hist = pd.Series(np.nan, index=s.index, dtype=float)
    for a, b in segs:
        seg = s.iloc[a:b]
        ef = seg.ewm(span=f, adjust=False, min_periods=f).mean()
        es = seg.ewm(span=sl, adjust=False, min_periods=sl).mean()
        ml = ef - es
        sg = ml.ewm(span=sig, adjust=False, min_periods=sig).mean()
        macd_line.iloc[a:b] = ml
        signal_line.iloc[a:b] = sg
        hist.iloc[a:b] = ml - sg
    return {"macd": macd_line, "signal": signal_line, "hist": hist}


def clean_volume_series(
    series: pd.Series,
    valid_mask: Optional[pd.Series] = None,
    treat_nonpositive_as_nan: bool = True,
) -> pd.Series:
    """
    Mask scraper volume/player dropouts as NaN so Volume MA & directional bars
    never suffer artificial plunges/spikes from missing feed telemetry.
    """
    s = pd.to_numeric(series, errors="coerce").astype(float)
    if valid_mask is not None:
        m = valid_mask.fillna(False).to_numpy(dtype=bool)
        s = s.where(m, np.nan)
    if treat_nonpositive_as_nan:
        s = s.where(s > 0.0, np.nan)
    return s


def compute_directional_volume_colors(
    series: pd.Series,
    up_color: str = "#089981",
    down_color: str = "#f23645",
    flat_color: str = "#787b86",
    compare_mode: Literal["prev", "next"] = "prev",
    valid_mask: Optional[pd.Series] = None,
) -> Tuple[List[str], List[int]]:
    """
    Compute directional colors for volume bars (total_bets or player_count).
    Any bar (or its comparison neighbor) flagged invalid by `valid_mask` or non-finite
    is rendered `flat_color` (sign = 0) so scraper dropouts never trigger false directional bursts.
    """
    vals = pd.to_numeric(series, errors="coerce").to_numpy(dtype=float)
    n = len(vals)
    if n == 0:
        return [], []

    if valid_mask is not None:
        vm = valid_mask.fillna(False).to_numpy(dtype=bool)
        if len(vm) == n:
            vals = np.where(vm, vals, np.nan)

    colors: List[str] = [flat_color] * n
    signs: List[int] = [0] * n

    if compare_mode == "next":
        for i in range(n - 1):
            a, b = vals[i], vals[i + 1]
            if not (np.isfinite(a) and np.isfinite(b)):
                continue
            if b > a:
                colors[i] = up_color
                signs[i] = 1
            elif b < a:
                colors[i] = down_color
                signs[i] = -1
    else:
        for i in range(1, n):
            prev_v, cur_v = vals[i - 1], vals[i]
            if not (np.isfinite(prev_v) and np.isfinite(cur_v)):
                continue
            if cur_v > prev_v:
                colors[i] = up_color
                signs[i] = 1
            elif cur_v < prev_v:
                colors[i] = down_color
                signs[i] = -1

    return colors, signs


def decimate_minmax_indices(values: np.ndarray, max_points: int = 1800) -> np.ndarray:
    """Spike-preserving Min-Max bucket decimation."""
    n = len(values)
    if max_points <= 0 or n <= max_points:
        return np.arange(n, dtype=np.int64)

    n_buckets = max(2, max_points // 2)
    edges = np.linspace(0, n, n_buckets + 1, dtype=np.int64)
    chosen: List[int] = [0]

    for b in range(n_buckets):
        start, end = int(edges[b]), int(edges[b + 1])
        if end <= start:
            continue
        seg = values[start:end]
        if len(seg) == 1:
            idx_list = [start]
        else:
            finite_mask = np.isfinite(seg)
            if not np.any(finite_mask):
                idx_list = [start]
            else:
                safe_min = np.where(finite_mask, seg, np.inf)
                safe_max = np.where(finite_mask, seg, -np.inf)
                i_min = start + int(np.argmin(safe_min))
                i_max = start + int(np.argmax(safe_max))
                idx_list = sorted({i_min, i_max})
        for idx in idx_list:
            if idx != chosen[-1]:
                chosen.append(idx)

    if chosen[-1] != n - 1:
        chosen.append(n - 1)
    return np.array(chosen, dtype=np.int64)
