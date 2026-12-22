"""Gap-segment-aware causal indicators (uses chart_indicators.py when numpy/pandas exist, else exact stdlib mirror)."""

from __future__ import annotations

import math
import sys
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    import numpy as np  # type: ignore
    import pandas as pd  # type: ignore
    import chart_indicators as _ci  # type: ignore
    INDICATOR_BACKEND = "chart_indicators"
except Exception:
    np = None
    pd = None
    _ci = None
    INDICATOR_BACKEND = "stdlib_exact_mirror"


def _iter_segment_slices(breaks: List[bool]) -> List[Tuple[int, int]]:
    n = len(breaks)
    if n == 0:
        return []
    starts = [0]
    for i in range(1, n):
        if breaks[i]:
            starts.append(i)
    ends = starts[1:] + [n]
    return list(zip(starts, ends))


def _sma_stdlib(values: List[Optional[float]], period: int, breaks: List[bool]) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(values)
    for a, b in _iter_segment_slices(breaks):
        win: Deque[Optional[float]] = deque(maxlen=period)
        valid_vals: List[float] = []
        for i in range(a, b):
            v = values[i]
            win.append(v)
            if len(win) == period:
                if all(x is not None and math.isfinite(x) for x in win):
                    out[i] = sum(x for x in win if x is not None) / float(period)
    return out


def _bb_stdlib(values: List[float], period: int, breaks: List[bool], n_std: float = 2.0) -> Tuple[List[Optional[float]], List[Optional[float]], List[Optional[float]]]:
    n = len(values)
    ma: List[Optional[float]] = [None] * n
    up: List[Optional[float]] = [None] * n
    lo: List[Optional[float]] = [None] * n
    for a, b in _iter_segment_slices(breaks):
        for i in range(a + period - 1, b):
            seg = values[i - period + 1 : i + 1]
            m = sum(seg) / float(period)
            var = sum((x - m) ** 2 for x in seg) / float(period)  # ddof=0 matches chart_indicators.py
            sd = math.sqrt(var)
            ma[i] = m
            up[i] = m + n_std * sd
            lo[i] = m - n_std * sd
    return ma, up, lo


def _ema_seg(vals: List[Optional[float]], span: int, min_periods: int) -> List[Optional[float]]:
    alpha = 2.0 / float(span + 1)
    out: List[Optional[float]] = [None] * len(vals)
    ema: Optional[float] = None
    seen = 0
    for i, v in enumerate(vals):
        if v is None or not math.isfinite(v):
            continue
        seen += 1
        if ema is None:
            ema = v
        else:
            ema = alpha * v + (1.0 - alpha) * ema
        if seen >= min_periods:
            out[i] = ema
    return out


def _macd_stdlib(values: List[float], breaks: List[bool], fast: int = 12, slow: int = 26, signal: int = 9) -> Tuple[List[Optional[float]], List[Optional[float]], List[Optional[float]]]:
    n = len(values)
    macd: List[Optional[float]] = [None] * n
    sig: List[Optional[float]] = [None] * n
    hist: List[Optional[float]] = [None] * n
    for a, b in _iter_segment_slices(breaks):
        seg: List[Optional[float]] = [float(x) for x in values[a:b]]
        ef = _ema_seg(seg, fast, fast)
        es = _ema_seg(seg, slow, slow)
        ml: List[Optional[float]] = [
            (ef[k] - es[k]) if (ef[k] is not None and es[k] is not None) else None
            for k in range(b - a)
        ]
        sg = _ema_seg(ml, signal, signal)
        for k in range(b - a):
            idx = a + k
            macd[idx] = ml[k]
            sig[idx] = sg[k]
            if ml[k] is not None and sg[k] is not None:
                hist[idx] = ml[k] - sg[k]
    return macd, sig, hist


def _wilder_rsi_stdlib(values: List[float], breaks: List[bool], period: int = 14) -> List[Optional[float]]:
    """Exact match to chart_indicators.compute_wilder_rsi (alpha=1/period, indices 0..period-1 NaN)."""
    n = len(values)
    rsi: List[Optional[float]] = [None] * n
    alpha = 1.0 / float(period)
    for a, b in _iter_segment_slices(breaks):
        m = b - a
        if m <= period:
            continue
        avg_g: Optional[float] = None
        avg_l: Optional[float] = None
        seen = 0
        for k in range(1, m):
            d = values[a + k] - values[a + k - 1]
            g = d if d > 0.0 else 0.0
            l = -d if d < 0.0 else 0.0
            seen += 1
            if avg_g is None or avg_l is None:
                avg_g = g
                avg_l = l
            else:
                avg_g = alpha * g + (1.0 - alpha) * avg_g
                avg_l = alpha * l + (1.0 - alpha) * avg_l
            if seen >= period and k >= period:
                if avg_g == 0.0 and avg_l == 0.0:
                    rsi[a + k] = 50.0
                elif avg_l == 0.0:
                    rsi[a + k] = 100.0
                else:
                    rs = avg_g / avg_l
                    rsi[a + k] = 100.0 - (100.0 / (1.0 + rs))
    return rsi


def compute_all_indicators(
    crashes: List[float],
    breaks: List[bool],
    total_bets: List[Optional[float]],
    player_counts: List[Optional[float]],
) -> Dict[str, Any]:
    """
    Compute gap-segment-aware indicators aligned at index i (using values <= i).
    To forecast round t strictly causally, callers MUST read index t - 1!
    """
    n = len(crashes)
    log2_c = [math.log2(max(1.0, c)) for c in crashes]

    if _ci is not None and pd is not None and np is not None:
        s_log = pd.Series(log2_c, dtype=float)
        s_brk = pd.Series(breaks, dtype=bool)
        ma, bb_up, bb_lo = _ci.compute_bollinger_bands(s_log, period=20, std_dev=2.0, segment_breaks=s_brk)
        rsi, _ = _ci.compute_wilder_rsi(s_log, period=14, ma_period=14, segment_breaks=s_brk)
        macd_res = _ci.compute_macd(s_log, fast=12, slow=26, signal=9, segment_breaks=s_brk)
        s_vol = _ci.clean_volume_series(pd.Series([v if v is not None else np.nan for v in total_bets], dtype=float))
        s_plr = _ci.clean_volume_series(pd.Series([v if v is not None else np.nan for v in player_counts], dtype=float))
        vol_ma = _ci.compute_sma(s_vol, period=20, segment_breaks=s_brk)
        plr_ma = _ci.compute_sma(s_plr, period=20, segment_breaks=s_brk)

        def _to_list(ser: Any) -> List[Optional[float]]:
            return [None if (x is None or not math.isfinite(float(x))) else float(x) for x in ser.to_numpy()]

        return {
            "backend": INDICATOR_BACKEND,
            "log2_c": log2_c,
            "sma20": _to_list(ma),
            "bb_upper": _to_list(bb_up),
            "bb_lower": _to_list(bb_lo),
            "rsi14": _to_list(rsi),
            "macd": _to_list(macd_res["macd"]),
            "macd_signal": _to_list(macd_res["signal"]),
            "macd_hist": _to_list(macd_res["hist"]),
            "vol_ma20": _to_list(vol_ma),
            "plr_ma20": _to_list(plr_ma),
        }

    ma_s, up_s, lo_s = _bb_stdlib(log2_c, period=20, breaks=breaks, n_std=2.0)
    rsi_s = _wilder_rsi_stdlib(log2_c, breaks=breaks, period=14)
    macd_s, sig_s, hist_s = _macd_stdlib(log2_c, breaks=breaks, fast=12, slow=26, signal=9)
    vol_clean = [v if (v is not None and math.isfinite(v) and v > 0.0) else None for v in total_bets]
    plr_clean = [v if (v is not None and math.isfinite(v) and v > 0.0) else None for v in player_counts]
    vol_ma_s = _sma_stdlib(vol_clean, period=20, breaks=breaks)
    plr_ma_s = _sma_stdlib(plr_clean, period=20, breaks=breaks)

    return {
        "backend": INDICATOR_BACKEND,
        "log2_c": log2_c,
        "sma20": ma_s,
        "bb_upper": up_s,
        "bb_lower": lo_s,
        "rsi14": rsi_s,
        "macd": macd_s,
        "macd_signal": sig_s,
        "macd_hist": hist_s,
        "vol_ma20": vol_ma_s,
        "plr_ma20": plr_ma_s,
    }
