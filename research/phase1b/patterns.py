"""Strictly causal swing pivot detector (k in {2,3,5}), 18 canonical chart patterns with trendline breakouts, fire-once deduplication, Fib retracements, and swing-high take-profit."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Callable, Deque, Dict, List, Optional, Sequence, Set, Tuple


CANONICAL_18_PATTERNS: Tuple[str, ...] = (
    "bearish_double_top",
    "bearish_head_and_shoulders",
    "bearish_rising_wedge",
    "bearish_expanding_triangle",
    "bearish_triple_top",
    "bullish_double_bottom",
    "bullish_inverted_head_and_shoulders",
    "bullish_falling_wedge",
    "bullish_expanding_triangle",
    "bullish_triple_bottom",
    "bullish_flag",
    "bullish_pennant",
    "ascending_triangle",
    "symmetrical_triangle",
    "bearish_flag",
    "bearish_pennant",
    "descending_triangle",
    "symmetrical_expanding_triangle",
)

FIB_ZONES: Tuple[str, ...] = (
    "fib_705_zone",
    "fib_788_zone",
    "fib_886_zone",
    "fib_invalidated",
)


@dataclass(slots=True)
class Pivot:
    idx: int           # Index where the extremum occurred
    confirm_idx: int   # Index where pivot became strictly observable (= idx + k)
    kind: str          # "H" or "L"
    val: float


def build_three_series(
    crashes: Sequence[float],
    breaks: Sequence[bool],
    target_mult: float = 2.0,
) -> Dict[str, List[float]]:
    """
    Build distinct pattern series per cash-out target (segment-reset for cumulative walks).
    At T == 2.0, cumulative_flat_profit is mathematically identical to cumulative_winloss_walk
    (win_pay == 1.0 == loss_pay), so it is EXCLUDED to avoid duplicate hypotheses.
    """
    n = len(crashes)
    wl: List[float] = [0.0] * n
    prof: List[float] = [0.0] * n
    log2_m: List[float] = [0.0] * n
    win_pay = float(target_mult) - 1.0
    include_flat = abs(win_pay - 1.0) > 1e-9

    cur_wl = 0.0
    cur_pr = 0.0
    for i in range(n):
        if breaks[i]:
            cur_wl = 0.0
            cur_pr = 0.0
        hit = crashes[i] >= target_mult
        cur_wl += 1.0 if hit else -1.0
        cur_pr += win_pay if hit else -1.0
        wl[i] = cur_wl
        prof[i] = cur_pr
        log2_m[i] = math.log2(max(1.0, crashes[i]))

    out: Dict[str, List[float]] = {"cumulative_winloss_walk": wl}
    if include_flat:
        out["cumulative_flat_profit"] = prof
    out["log2_multiplier"] = log2_m
    return out


def _line_fit(pts: Sequence[Pivot]) -> Tuple[float, float]:
    """Return (slope, intercept) for y = intercept + slope * x across pivots."""
    m = len(pts)
    if m < 2:
        return 0.0, (pts[0].val if pts else 0.0)
    mx = sum(p.idx for p in pts) / float(m)
    my = sum(p.val for p in pts) / float(m)
    num = sum((p.idx - mx) * (p.val - my) for p in pts)
    den = sum((p.idx - mx) ** 2 for p in pts)
    if den <= 1e-12:
        return 0.0, my
    slope = num / den
    return slope, my - slope * mx


def _approx_eq(a: float, b: float, scale: float, tol: float = 0.18) -> bool:
    return abs(a - b) <= tol * max(scale, 1e-6)


def _detect_from_pivots(
    highs: Sequence[Pivot],
    lows: Sequence[Pivot],
    prev_val: float,
    cur_val: float,
    cur_idx: int,
    seg_vals: Sequence[float],
    seg_offset: int,
    fired: Set[Tuple[str, Tuple[int, ...]]],
) -> Tuple[List[str], Optional[str]]:
    """
    Detect any of the 18 canonical patterns & Fib retracement zones strictly from
    already-confirmed pivots (confirm_idx <= cur_idx) and observed bars (prev_val, cur_val).
    Patterns 7-18 require convergence/divergence + actual trendline breakout and fire ONCE
    per formation pivot tuple.
    Returns (active_pattern_and_fib_names, current_fib_zone_or_None).
    """
    active: List[str] = []
    nh = len(highs)
    nl = len(lows)
    if nh < 2 or nl < 2:
        return active, None

    def _emit_once(name: str, key_idxs: Tuple[int, ...]) -> None:
        fkey = (name, key_idxs)
        if fkey not in fired:
            fired.add(fkey)
            active.append(name)

    recent_vals = [p.val for p in highs[-4:]] + [p.val for p in lows[-4:]]
    v_min = min(recent_vals)
    v_max = max(recent_vals)
    scale = max(v_max - v_min, 0.25)

    h1, h2 = highs[-1], highs[-2]
    l1, l2 = lows[-1], lows[-2]
    has_3h = nh >= 3
    has_3l = nl >= 3
    flat_tol = 0.03 * scale / max(1.0, float(max(h1.idx - h2.idx, l1.idx - l2.idx)))
    eps = max(flat_tol, 1e-6)

    # --- 1. Bearish Double Top (M): neckline break, fire once ---
    if h2.idx < l1.idx < h1.idx and _approx_eq(h1.val, h2.val, scale, tol=0.20):
        neck = l1.val
        if prev_val > neck and cur_val <= neck:
            _emit_once("bearish_double_top", (h2.idx, l1.idx, h1.idx))

    # --- 2. Bullish Double Bottom (W): neckline break, fire once ---
    if l2.idx < h1.idx < l1.idx and _approx_eq(l1.val, l2.val, scale, tol=0.20):
        neck = h1.val
        if prev_val < neck and cur_val >= neck:
            _emit_once("bullish_double_bottom", (l2.idx, h1.idx, l1.idx))

    # --- 3. Bearish Triple Top ---
    if has_3h and highs[-3].idx < l2.idx < h2.idx < l1.idx < h1.idx:
        h3 = highs[-3]
        if _approx_eq(h3.val, h2.val, scale, 0.22) and _approx_eq(h2.val, h1.val, scale, 0.22):
            neck = min(l1.val, l2.val)
            if prev_val > neck and cur_val <= neck:
                _emit_once("bearish_triple_top", (h3.idx, h2.idx, h1.idx))

    # --- 4. Bullish Triple Bottom ---
    if has_3l and lows[-3].idx < h2.idx < l2.idx < h1.idx < l1.idx:
        l3 = lows[-3]
        if _approx_eq(l3.val, l2.val, scale, 0.22) and _approx_eq(l2.val, l1.val, scale, 0.22):
            neck = max(h1.val, h2.val)
            if prev_val < neck and cur_val >= neck:
                _emit_once("bullish_triple_bottom", (l3.idx, l2.idx, l1.idx))

    # --- 5. Bearish Head and Shoulders ---
    if has_3h and highs[-3].idx < l2.idx < h2.idx < l1.idx < h1.idx:
        ls, hd, rs = highs[-3], highs[-2], highs[-1]
        if hd.val > ls.val and hd.val > rs.val and _approx_eq(ls.val, rs.val, max(scale, hd.val - min(l1.val, l2.val)), 0.28):
            neck = 0.5 * (l1.val + l2.val)
            if prev_val > neck and cur_val <= neck:
                _emit_once("bearish_head_and_shoulders", (ls.idx, hd.idx, rs.idx))

    # --- 6. Bullish Inverted Head and Shoulders ---
    if has_3l and lows[-3].idx < h2.idx < l2.idx < h1.idx < l1.idx:
        ls, hd, rs = lows[-3], lows[-2], lows[-1]
        if hd.val < ls.val and hd.val < rs.val and _approx_eq(ls.val, rs.val, max(scale, max(h1.val, h2.val) - hd.val), 0.28):
            neck = 0.5 * (h1.val + h2.val)
            if prev_val < neck and cur_val >= neck:
                _emit_once("bullish_inverted_head_and_shoulders", (ls.idx, hd.idx, rs.idx))

    # --- 7-18. Trendline Formations (require convergence/divergence + actual breakout + fire once) ---
    span_ok = (h1.idx - h2.idx >= 2) and (l1.idx - l2.idx >= 2)
    if span_ok:
        use_h = highs[-3:] if (has_3h and (h1.idx - highs[-3].idx <= 40)) else highs[-2:]
        use_l = lows[-3:] if (has_3l and (l1.idx - lows[-3].idx <= 40)) else lows[-2:]
        sh, ih = _line_fit(use_h)
        sl, il = _line_fit(use_l)

        t_start = max(use_h[0].idx, use_l[0].idx)
        t_end = min(max(use_h[-1].idx, use_l[-1].idx), cur_idx)
        if t_end > t_start:
            w_start = (ih + sh * t_start) - (il + sl * t_start)
            w_end = (ih + sh * t_end) - (il + sl * t_end)
            up_prev = ih + sh * (cur_idx - 1)
            up_cur = ih + sh * cur_idx
            lo_prev = il + sl * (cur_idx - 1)
            lo_cur = il + sl * cur_idx

            bull_break = prev_val <= up_prev and cur_val > up_cur
            bear_break = prev_val >= lo_prev and cur_val < lo_cur
            either_break = bull_break or bear_break

            converging = w_start > 0.0 and w_end > 0.0 and (w_end < 0.92 * w_start)
            diverging = w_start > 0.0 and (w_end > 1.08 * w_start)
            parallel_channel = w_start > 0.0 and (0.75 * w_start <= w_end <= 1.25 * w_start)

            fkey_pts = tuple(p.idx for p in use_h) + (-1,) + tuple(p.idx for p in use_l)

            # 7. Bearish Rising Wedge (both rising, converging, breaks DOWN)
            if converging and sh > eps and sl > sh * 1.10 and bear_break:
                _emit_once("bearish_rising_wedge", fkey_pts)

            # 8. Bullish Falling Wedge (both falling, converging, breaks UP)
            if converging and sl < -eps and sh < sl * 1.10 and bull_break:
                _emit_once("bullish_falling_wedge", fkey_pts)

            # 9. Ascending Triangle (flat top, rising bottom, converging, breaks UP)
            if converging and abs(sh) <= eps and sl > eps and bull_break:
                _emit_once("ascending_triangle", fkey_pts)

            # 10. Descending Triangle (falling top, flat bottom, converging, breaks DOWN)
            if converging and sh < -eps and abs(sl) <= eps and bear_break:
                _emit_once("descending_triangle", fkey_pts)

            # 11. Symmetrical Triangle (falling top, rising bottom, converging, breaks either side)
            if converging and sh < -eps and sl > eps and either_break:
                _emit_once("symmetrical_triangle", fkey_pts)

            # 12. Symmetrical Expanding Triangle (rising top, falling bottom, diverging, breaks either side)
            if diverging and sh > eps and sl < -eps and either_break:
                _emit_once("symmetrical_expanding_triangle", fkey_pts)

            # 13. Bearish Expanding Triangle (both rising, upper steeper, diverging, breaks DOWN)
            if diverging and sh > eps and sl > 0.0 and sh > sl * 1.10 and bear_break:
                _emit_once("bearish_expanding_triangle", fkey_pts)

            # 14. Bullish Expanding Triangle (both falling, lower steeper down, diverging, breaks UP)
            if diverging and sl < -eps and sh < 0.0 and sl < sh * 1.10 and bull_break:
                _emit_once("bullish_expanding_triangle", fkey_pts)

            # Prior impulse pole check for Flags & Pennants
            cons_start = min(use_h[0].idx, use_l[0].idx)
            rel_end = cons_start - seg_offset
            if rel_end >= 6 and rel_end < len(seg_vals):
                rel_start = max(0, rel_end - 18)
                pole_delta = seg_vals[rel_end] - seg_vals[rel_start]
                pole_thresh = 0.8 * scale
                # 15. Bullish Flag (up pole + parallel falling channel + UP break)
                if pole_delta >= pole_thresh and parallel_channel and sh < -eps and sl < -eps and bull_break:
                    _emit_once("bullish_flag", fkey_pts)
                # 16. Bearish Flag (down pole + parallel rising channel + DOWN break)
                if pole_delta <= -pole_thresh and parallel_channel and sh > eps and sl > eps and bear_break:
                    _emit_once("bearish_flag", fkey_pts)
                # 17. Bullish Pennant (up pole + converging symmetrical triangle + UP break)
                if pole_delta >= pole_thresh and converging and sh < -eps and sl > eps and bull_break:
                    _emit_once("bullish_pennant", fkey_pts)
                # 18. Bearish Pennant (down pole + converging symmetrical triangle + DOWN break)
                if pole_delta <= -pole_thresh and converging and sh < -eps and sl > eps and bear_break:
                    _emit_once("bearish_pennant", fkey_pts)

    # --- Fib retracements on latest confirmed up-structure swing (low -> high) ---
    fib_zone: Optional[str] = None
    if l1.idx < h1.idx and h1.val > l1.val:
        rng = h1.val - l1.val
        d = (h1.val - cur_val) / rng
        if d > 0.886:
            fib_zone = "fib_invalidated"
        elif d >= 0.837:
            fib_zone = "fib_886_zone"
        elif d >= 0.746:
            fib_zone = "fib_788_zone"
        elif d >= 0.665:
            fib_zone = "fib_705_zone"
        if fib_zone is not None:
            active.append(fib_zone)

    return active, fib_zone


def scan_causal_patterns_for_series(
    values: Sequence[float],
    breaks: Sequence[bool],
    k: int,
    hits_by_target: Dict[float, Sequence[int]],
    on_active_callback: Optional[Callable[[int, List[str]], None]] = None,
    capture_fib_zones: bool = False,
) -> Tuple[Dict[float, Dict[str, List[int]]], Optional[List[Optional[str]]]]:
    """
    Strictly causal scan over `values`:
    - At index `i` (knowing `values[0..i]`), only pivots with `confirm_idx = p + k <= i` exist.
    - Signal emitted at `i` predicts round `i + 1`.
    - Returns `(stats_by_target, fib_zones_per_idx_if_requested)`.
    """
    all_names = CANONICAL_18_PATTERNS + FIB_ZONES
    stats: Dict[float, Dict[str, List[int]]] = {
        t: {nm: [0, 0] for nm in all_names} for t in hits_by_target
    }
    n = len(values)
    fib_out: Optional[List[Optional[str]]] = ([None] * n) if capture_fib_zones else None
    if n < 2 * k + 3:
        return stats, fib_out

    seg_start = 0
    highs: Deque[Pivot] = deque(maxlen=6)
    lows: Deque[Pivot] = deque(maxlen=6)
    fired: Set[Tuple[str, Tuple[int, ...]]] = set()

    for i in range(n):
        if breaks[i]:
            seg_start = i
            highs.clear()
            lows.clear()
            fired.clear()

        p = i - k
        if p - k >= seg_start:
            vp = values[p]
            left_max = max(values[p - k : p])
            right_max = max(values[p + 1 : p + k + 1])
            left_min = min(values[p - k : p])
            right_min = min(values[p + 1 : p + k + 1])
            if vp > left_max and vp >= right_max:
                highs.append(Pivot(idx=p, confirm_idx=i, kind="H", val=vp))
            if vp < left_min and vp <= right_min:
                lows.append(Pivot(idx=p, confirm_idx=i, kind="L", val=vp))

        if i + 1 >= n or breaks[i + 1]:
            continue
        if len(highs) < 2 or len(lows) < 2 or i <= seg_start:
            continue

        view_start = max(seg_start, i - 64)
        seg_view = values[view_start : i + 1]
        active, fib_zone = _detect_from_pivots(
            list(highs),
            list(lows),
            values[i - 1],
            values[i],
            i,
            seg_view,
            view_start,
            fired,
        )
        if fib_out is not None:
            fib_out[i] = fib_zone
        if not active:
            continue
        if on_active_callback is not None:
            on_active_callback(i, active)
        for nm in active:
            for t, hit_arr in hits_by_target.items():
                pair = stats[t][nm]
                pair[1] += 1
                pair[0] += hit_arr[i + 1]

    return stats, fib_out


def evaluate_swing_high_take_profit(
    values: Sequence[float],
    breaks: Sequence[bool],
    k: int = 3,
    horizon: int = 20,
) -> Dict[str, int]:
    """
    Strictly causal take-profit-at-previous-swing-high test:
    When a confirmed up-structure swing (last_low < last_high) pulls back below last_high
    (still above last_low), evaluate inside the next `horizon` continuous rounds whether
    `values` hits `last_high` before `last_low` (or hits neither).
    """
    n = len(values)
    highs: Deque[Pivot] = deque(maxlen=4)
    lows: Deque[Pivot] = deque(maxlen=4)
    seg_start = 0
    fired: Set[Tuple[int, int]] = set()
    hit_tp = 0
    hit_sl = 0
    unresolved = 0

    for i in range(n):
        if breaks[i]:
            seg_start = i
            highs.clear()
            lows.clear()
            fired.clear()
        p = i - k
        if p - k >= seg_start:
            vp = values[p]
            if vp > max(values[p - k : p]) and vp >= max(values[p + 1 : p + k + 1]):
                highs.append(Pivot(idx=p, confirm_idx=i, kind="H", val=vp))
            if vp < min(values[p - k : p]) and vp <= min(values[p + 1 : p + k + 1]):
                lows.append(Pivot(idx=p, confirm_idx=i, kind="L", val=vp))
        if not highs or not lows:
            continue
        lh, ll = highs[-1], lows[-1]
        if ll.idx >= lh.idx or lh.val <= ll.val:
            continue
        key = (ll.idx, lh.idx)
        if key in fired:
            continue
        if ll.val < values[i] < lh.val:
            fired.add(key)
            outcome = 0  # 1=TP, -1=SL, 0=neither
            end_j = min(n, i + 1 + horizon)
            for j in range(i + 1, end_j):
                if breaks[j]:
                    break
                if values[j] >= lh.val:
                    outcome = 1
                    break
                if values[j] <= ll.val:
                    outcome = -1
                    break
            if outcome == 1:
                hit_tp += 1
            elif outcome == -1:
                hit_sl += 1
            else:
                unresolved += 1

    decided = hit_tp + hit_sl
    return {"hit_swing_high_tp": hit_tp, "hit_swing_low_sl": hit_sl, "unresolved": unresolved, "decided": decided}
