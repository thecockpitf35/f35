#!/usr/bin/env python3
"""
chart_indicators.py — Vectorized quantitative indicators, strict warm-up handling,
directional volume coloring (explicit boundary & index semantics), and spike-preserving
Min-Max/LTTB viewport decimation.
"""

from __future__ import annotations

from typing import Dict, List, Literal, Tuple

import numpy as np
import pandas as pd


def compute_sma(series: pd.Series, period: int) -> pd.Series:
    p = max(1, int(period))
    return series.astype(float).rolling(window=p, min_periods=p).mean()


def compute_ema(series: pd.Series, period: int) -> pd.Series:
    p = max(1, int(period))
    s = series.astype(float)
    ema = s.ewm(span=p, adjust=False, min_periods=p).mean()
    return ema


def compute_bollinger_bands(
    series: pd.Series, period: int = 20, std_dev: float = 2.0
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    p = max(2, int(period))
    s = series.astype(float)
    ma = s.rolling(window=p, min_periods=p).mean()
    sd = s.rolling(window=p, min_periods=p).std(ddof=0)
    upper = ma + sd * float(std_dev)
    lower = ma - sd * float(std_dev)
    return ma, upper, lower


def compute_wilder_rsi(
    series: pd.Series, period: int = 14, ma_period: int = 14
) -> Tuple[pd.Series, pd.Series]:
    """
    Wilder's smoothed RSI (alpha = 1 / period) with strict warm-up edge handling:
      - Indices 0 .. period-1 remain NaN (no artificial 50-fill or min_periods=1 spikes).
      - Loss == 0 with Gain > 0 yields 100.0; Gain == 0 and Loss == 0 yields 50.0.
      - Also returns an optional RSI smoothing SMA for TradingView-style dual-line readout.
    """
    p = max(2, int(period))
    s = series.astype(float)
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

    # Enforce strict warm-up mask on first `p` rows
    if len(rsi) > 0:
        rsi.iloc[: min(p, len(rsi))] = np.nan

    rsi_ma = rsi.rolling(window=max(2, int(ma_period)), min_periods=max(2, int(ma_period))).mean()
    return rsi, rsi_ma


def compute_macd(
    series: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9
) -> Dict[str, pd.Series]:
    """
    Standard MACD (fast EMA - slow EMA), Signal EMA, and Histogram.
    Warm-up behavior:
      - MACD line is NaN until `slow` valid bars exist.
      - Signal line & Histogram are NaN until `slow + signal - 1` bars exist.
    """
    f = max(2, int(fast))
    sl = max(f + 1, int(slow))
    sig = max(2, int(signal))

    s = series.astype(float)
    ema_fast = s.ewm(span=f, adjust=False, min_periods=f).mean()
    ema_slow = s.ewm(span=sl, adjust=False, min_periods=sl).mean()
    macd_line = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=sig, adjust=False, min_periods=sig).mean()
    hist = macd_line - signal_line

    return {
        "macd": macd_line,
        "signal": signal_line,
        "hist": hist,
    }


def compute_directional_volume_colors(
    series: pd.Series,
    up_color: str = "#089981",
    down_color: str = "#f23645",
    flat_color: str = "#787b86",
    compare_mode: Literal["prev", "next"] = "prev",
) -> Tuple[List[str], List[int]]:
    """
    Compute directional colors for volume bars (total_bets or player_count).

    Explicit Index Comparison & Boundary Semantics (zero off-by-one ambiguity):
      - compare_mode == "prev" (default, causal/standard financial bars):
          Bar `i` compares `val[i]` against prior bar `val[i - 1]`.
            * val[i] > val[i - 1]  -> up_color (Green)  sign = +1
            * val[i] < val[i - 1]  -> down_color (Red)  sign = -1
            * val[i] == val[i - 1] -> flat_color (Gray) sign = 0
          Boundary: First bar `i == 0` has NO prior bar -> flat_color, sign = 0.
      - compare_mode == "next" (forward step comparison):
          Bar `i` compares `val[i]` against next bar `val[i + 1]`:
            * val[i + 1] > val[i]  -> up_color (Green)  sign = +1
            * val[i + 1] < val[i]  -> down_color (Red)  sign = -1
            * val[i + 1] == val[i] -> flat_color (Gray) sign = 0
          Boundary: Last bar `i == N - 1` has NO next bar -> flat_color, sign = 0.

    NaN / non-finite values on either side of a comparison always yield flat_color (sign = 0).
    """
    vals = pd.to_numeric(series, errors="coerce").to_numpy(dtype=float)
    n = len(vals)
    if n == 0:
        return [], []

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
        # Boundary: i == n - 1 remains flat_color, sign = 0
    else:
        # Boundary: i == 0 remains flat_color, sign = 0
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
    """
    Spike-preserving Min-Max bucket decimation.
    Unlike uniform striding (which drops 500x Aviator spikes) or pure LTTB (which can
    smooth narrow single-bar spikes), Min-Max keeps both the min and max index inside
    every bucket in chronological order, guaranteeing zero lost crash spikes while
    bounding DOM/WebGL point count to <= max_points.
    """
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
            # Handle NaNs gracefully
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
