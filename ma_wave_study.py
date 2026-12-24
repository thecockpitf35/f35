#!/usr/bin/env python3
"""
ma_wave_study.py — Refined Multi-Lens Geometric Backbone & Turbo Mode Study (read-only, stdlib only).

Investigates whether MA/backbone waves and hidden sequence traces contain REAL,
CAUSAL, repeatable structure useful for Turbo Mode activation zones and exit triggers —
while separating genuine patterns from:
  1. Moving-average window-eviction illusions (one big spike holds MA high for W rounds, then drops).
  2. Lookahead peak bias (climb vs descent appears hot/cold even in pure random noise).
  3. Duplicate/logger-echo artifacts (same-second duplicate rows artificially inflate streaks & bust rates).
  4. Multiple-testing luck (BH-FDR q-values + chronological discovery/holdout split + shuffle bands).

Usage:
  python ma_wave_study.py --db aviator_data.db
  python ma_wave_study.py --jsonl round_data\\all_rounds.jsonl
  python ma_wave_study.py --db aviator_data.db --include-recovered --turbo-target 1.95 --turbo-max-steps 6
  python ma_wave_study.py --demo
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sqlite3
import statistics as st
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

W_DEFAULT = 20
GAP_DEFAULT = 180.0
_NAIROBI_TZ = timezone(timedelta(hours=3))
_RECOVERED_SOURCES = frozenset({
    "history_strip_catchup",
    "history_strip_startup",
    "startup_salvage",
    "startup_container",
    "recovery_salvage",
    "dom_salvage",
    "reconciled_interior",
    "reconciled_tail",
})
_AUTH_STRIP_SOURCES = frozenset({"history_strip", "history_strip_catchup"})


# ---------------------------------------------------------------------------
# Timestamp, provenance, and safe read-only loading
# ---------------------------------------------------------------------------

def parse_ts(v: Any) -> Optional[float]:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        x = float(v)
        if not math.isfinite(x):
            return None
        return x / 1000.0 if x > 1e12 else x
    s = str(v).strip()
    if not s:
        return None
    if len(s) == 15 and s[8] == "_" and s[:8].isdigit() and s[9:].isdigit():
        try:
            d = datetime.strptime(s, "%Y%m%d_%H%M%S").replace(tzinfo=_NAIROBI_TZ)
            return d.timestamp()
        except ValueError:
            pass
    if "_" not in s:
        try:
            x = float(s)
            if math.isfinite(x):
                return x / 1000.0 if x > 1e12 else x
        except ValueError:
            pass
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.timestamp()
    except ValueError:
        return None


def _is_recovered_row(r: Dict[str, Any]) -> Tuple[bool, str]:
    origin = str(r.get("round_origin") or "").strip().upper()
    if origin.startswith("RECOVERED_"):
        return True, origin
    src = str(r.get("crash_detected_source") or r.get("source") or "").strip()
    status = str(r.get("integrity_status") or "").strip().upper()
    if src in ("startup_salvage", "history_strip_startup", "startup_container"):
        return True, "RECOVERED_STARTUP"
    if r.get("is_catchup") or src.startswith("history_strip_catchup") or status == "CATCHUP":
        return True, "RECOVERED_CATCHUP"
    if r.get("is_recovered") or r.get("reconciled_gap") or src in _RECOVERED_SOURCES or src.startswith("reconciled") or status == "RECONCILED":
        return True, "RECOVERED_SALVAGE"
    return False, (origin or "LIVE_VERIFIED")


def _extract_raw_rows(db: Optional[str], jsonl: Optional[str]) -> List[Dict[str, Any]]:
    if db:
        con = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            cols = [r[1] for r in con.execute("PRAGMA table_info(rounds)")]
            candidates = (
                "round_number", "timestamp", "round_end_time", "crash_multiplier",
                "source", "integrity_status", "is_catchup", "round_origin",
                "is_recovered", "telemetry_mode", "server_round_id",
                "strip_event_id", "round_event_id",
            )
            want = [c for c in candidates if c in cols]
            order_col = "round_number" if "round_number" in cols else "rowid"
            rows = [
                dict(zip(want, row))
                for row in con.execute(f"SELECT {','.join(want)} FROM rounds ORDER BY {order_col} ASC, rowid ASC")
            ]
        finally:
            con.close()
        return rows

    rows: List[Dict[str, Any]] = []
    assert jsonl is not None
    with open(jsonl, encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def load_segments(
    db: Optional[str],
    jsonl: Optional[str],
    *,
    gap_sec: float = GAP_DEFAULT,
    include_recovered: bool = True,
    dedup_near_sec: float = 0.0,
) -> Tuple[List[List[float]], Dict[str, Any]]:
    """
    Read-only loader returning continuous multiplier segments + full provenance/duplicate audit.
    """
    raw_rows = _extract_raw_rows(db, jsonl)
    bad = 0
    exact_dup = 0
    id_dup = 0
    near_dup = 0
    same_sec_collision = 0
    skipped_recovered = 0
    origin_counts: Counter = Counter()

    seen_exact: set = set()
    seen_sids: set = set()
    seen_strip_ids: set = set()
    seen_eids: set = set()
    items: List[Tuple[Optional[float], int, float, str, str, str]] = []  # (ts, idx, mult, src, sid, strip_id)

    for i, r in enumerate(raw_rows):
        raw_m = r.get("crash_multiplier", r.get("multiplier"))
        try:
            c = float(raw_m)
        except (TypeError, ValueError):
            bad += 1
            continue
        if not math.isfinite(c) or not (1.0 <= c < 1e7):
            bad += 1
            continue

        is_rec, origin = _is_recovered_row(r)
        origin_counts[origin] += 1
        if is_rec and not include_recovered:
            skipped_recovered += 1
            continue

        t = parse_ts(r.get("round_end_time") or r.get("timestamp"))
        src = str(r.get("crash_detected_source") or r.get("source") or "").strip()
        sid = str(r.get("server_round_id") or "").strip()
        strip_id = str(r.get("strip_event_id") or "").strip()
        eid = str(r.get("round_event_id") or "").strip()

        if sid and sid in seen_sids:
            id_dup += 1
            continue
        if strip_id and strip_id in seen_strip_ids:
            id_dup += 1
            continue
        if eid and eid in seen_eids:
            id_dup += 1
            continue

        key = (r.get("round_number"), t, round(c, 4))
        if t is not None and key in seen_exact:
            exact_dup += 1
            continue
        seen_exact.add(key)
        if sid:
            seen_sids.add(sid)
        if strip_id:
            seen_strip_ids.add(strip_id)
        if eid:
            seen_eids.add(eid)

        items.append((t, i, c, src, sid, strip_id))

    timed_count = sum(1 for x in items if x[0] is not None)
    all_timed = bool(items) and timed_count == len(items)
    if all_timed:
        items.sort(key=lambda x: (x[0], x[1]))

    segs: List[List[float]] = []
    cur: List[float] = []
    prev_t: Optional[float] = None
    prev_c: Optional[float] = None
    prev_src = ""
    prev_sid = ""
    prev_strip = ""
    kept = 0
    gap_splits = 0

    for t, _, c, src, sid, strip_id in items:
        if prev_t is not None and t is not None and abs(t - prev_t) < 1.0 and prev_c is not None and abs(c - prev_c) <= 0.005:
            same_sec_collision += 1

        distinct_id = bool((sid and prev_sid and sid != prev_sid) or (strip_id and prev_strip and strip_id != prev_strip))
        strip_auth = src in _AUTH_STRIP_SOURCES
        if (
            dedup_near_sec > 0.0
            and not distinct_id
            and not strip_auth
            and prev_t is not None
            and t is not None
            and prev_c is not None
            and abs(t - prev_t) < dedup_near_sec
            and abs(c - prev_c) <= 0.005
        ):
            near_dup += 1
            continue

        if cur and prev_t is not None and t is not None and (t - prev_t) > gap_sec:
            segs.append(cur)
            cur = []
            gap_splits += 1

        cur.append(c)
        kept += 1
        prev_t, prev_c, prev_src, prev_sid, prev_strip = t, c, src, sid, strip_id

    if cur:
        segs.append(cur)

    meta = {
        "raw_rows": len(raw_rows),
        "kept_rounds": kept,
        "segments": len(segs),
        "gap_splits": gap_splits,
        "dropped_invalid": bad,
        "dropped_exact_dup": exact_dup,
        "dropped_id_dup": id_dup,
        "dropped_near_dup": near_dup,
        "skipped_recovered": skipped_recovered,
        "same_second_same_mult_collisions": same_sec_collision,
        "sorted_by_time": all_timed,
        "include_recovered": bool(include_recovered),
        "dedup_near_sec": float(dedup_near_sec),
        "origin_counts": dict(origin_counts),
    }
    return segs, meta


# ---------------------------------------------------------------------------
# Statistical helpers (exact stdlib: Wilson CI, normal p-value, BH-FDR)
# ---------------------------------------------------------------------------

def normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def two_sided_p_from_z(z: float) -> float:
    return max(0.0, min(1.0, 2.0 * (1.0 - normal_cdf(abs(z)))))


def wilson_ci(hits: int, n: int, z: float = 1.95996398454) -> Tuple[float, float]:
    if n <= 0:
        return (float("nan"), float("nan"))
    p = hits / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def proportion_z(hits: int, n: int, p0: float) -> float:
    if n <= 0 or not (0.0 < p0 < 1.0):
        return 0.0
    se = math.sqrt(p0 * (1.0 - p0) / n)
    if se <= 0.0:
        return 0.0
    return (hits / n - p0) / se


def bh_fdr(p_values: Sequence[float]) -> List[float]:
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda x: x[1])
    q_vals = [1.0] * m
    prev_q = 1.0
    for rank_idx in range(m - 1, -1, -1):
        orig_idx, p = indexed[rank_idx]
        rank = rank_idx + 1
        q = min(prev_q, p * m / rank)
        q_vals[orig_idx] = max(0.0, min(1.0, q))
        prev_q = q
    return q_vals


def longest_run(flags: Sequence[bool]) -> int:
    best = run = 0
    for f in flags:
        run = run + 1 if f else 0
        if run > best:
            best = run
    return best


def mean_safe(vals: Sequence[float]) -> float:
    return st.mean(vals) if vals else float("nan")


# ---------------------------------------------------------------------------
# Multi-lens rolling backbone indicators (strictly causal at index i!)
# ---------------------------------------------------------------------------

def rolling_mean(seq: Sequence[float], w: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(seq)
    s = 0.0
    for i, x in enumerate(seq):
        s += x
        if i >= w:
            s -= seq[i - w]
        if i >= w - 1:
            out[i] = s / w
    return out


def rolling_ema(seq: Sequence[float], span: int) -> List[float]:
    if not seq:
        return []
    alpha = 2.0 / (span + 1.0)
    out = [seq[0]]
    cur = seq[0]
    for x in seq[1:]:
        cur = alpha * x + (1.0 - alpha) * cur
        out.append(cur)
    return out


def rolling_median(seq: Sequence[float], w: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(seq)
    for i in range(w - 1, len(seq)):
        out[i] = st.median(seq[i - w + 1 : i + 1])
    return out


def rolling_std(seq: Sequence[float], w: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(seq)
    s = s2 = 0.0
    for i, x in enumerate(seq):
        s += x
        s2 += x * x
        if i >= w:
            old = seq[i - w]
            s -= old
            s2 -= old * old
        if i >= w - 1:
            mu = s / w
            var = max(0.0, s2 / w - mu * mu)
            out[i] = math.sqrt(var)
    return out


def compute_backbone_bundle(seg: Sequence[float], w: int, clip_cap: float, turbo_target: float) -> Dict[str, List[Any]]:
    """
    Compute all causal rolling lenses for one continuous segment.
    At round index `i`, EVERY entry `[i]` uses ONLY `seg[0..i]` (zero lookahead!).
    """
    n = len(seg)
    log2_s = [math.log2(x) for x in seg]
    clip_s = [min(x, clip_cap) for x in seg]
    hit_s = [1.0 if x >= turbo_target else 0.0 for x in seg]
    hit2_s = [1.0 if x >= 2.0 else 0.0 for x in seg]
    shock_s = [1.0 if x <= 1.20 else 0.0 for x in seg]
    big10_s = [1.0 if x >= 10.0 else 0.0 for x in seg]

    ma = rolling_mean(seg, w)
    ma_clip = rolling_mean(clip_s, w)
    ma_log2 = rolling_mean(log2_s, w)
    ema_fast = rolling_ema(log2_s, max(4, w // 2))
    ema_slow = rolling_ema(log2_s, max(w, 2 * w))
    med_w = rolling_median(seg, w)
    std_log2 = rolling_std(log2_s, w)
    hit_ma_fast = rolling_mean(hit_s, max(5, w // 2))
    hit_ma_w = rolling_mean(hit_s, w)
    hit_ma_50 = rolling_mean(hit_s, 50)
    hit2_ma_w = rolling_mean(hit2_s, w)
    shock_ma_w = rolling_mean(shock_s, w)

    # Consecutive cold/hot streaks & rounds since last >=10x / >=2x (causal at i)
    cold_streak = [0] * n
    hot_streak = [0] * n
    shock_streak = [0] * n
    since_big10 = [999] * n
    c_run = h_run = sk_run = 0
    last10 = -999
    for i, x in enumerate(seg):
        if x >= turbo_target:
            h_run += 1
            c_run = 0
        else:
            c_run += 1
            h_run = 0
        if x <= 1.20:
            sk_run += 1
        else:
            sk_run = 0
        if x >= 10.0:
            last10 = i
        cold_streak[i] = c_run
        hot_streak[i] = h_run
        shock_streak[i] = sk_run
        since_big10[i] = (i - last10) if last10 >= 0 else 999

    return {
        "log2": log2_s,
        "clip": clip_s,
        "hit_t": hit_s,
        "hit2": hit2_s,
        "shock": shock_s,
        "big10": big10_s,
        "ma": ma,
        "ma_clip": ma_clip,
        "ma_log2": ma_log2,
        "ema_fast_log2": ema_fast,
        "ema_slow_log2": ema_slow,
        "med_w": med_w,
        "std_log2": std_log2,
        "hit_ma_fast": hit_ma_fast,
        "hit_ma_w": hit_ma_w,
        "hit_ma_50": hit_ma_50,
        "hit2_ma_w": hit2_ma_w,
        "shock_ma_w": shock_ma_w,
        "cold_streak": cold_streak,
        "hot_streak": hot_streak,
        "shock_streak": shock_streak,
        "since_big10": since_big10,
    }


def _half_stats(x: Sequence[float]) -> Dict[str, float]:
    hits = [c >= 2.0 for c in x]
    n = len(x)
    return {
        "rounds": float(n),
        "hit2": sum(hits) / n,
        "net_flat_2x": sum(1.0 if h else -1.0 for h in hits) / n,
        "max_cold": float(longest_run([not h for h in hits])),
        "max_hot": float(longest_run(hits)),
        "big10_per_100": 100.0 * sum(c >= 10.0 for c in x) / n,
    }


# ---------------------------------------------------------------------------
# Causal Turbo Episode Simulator (no lookahead!)
# ---------------------------------------------------------------------------

def _simulate_turbo_episode(
    seg: Sequence[float],
    start_idx: int,
    *,
    target: float,
    max_steps: int,
    stake: float = 100.0,
) -> Optional[Dict[str, Any]]:
    """
    Simulate one martingale-style Turbo sequence starting at round `start_idx`
    (triggered strictly BEFORE `start_idx`!). Uses loss-free stake sizing.
    Returns None if insufficient remaining rounds in segment to resolve.
    """
    if start_idx + max_steps > len(seg):
        return None
    spent = 0.0
    for step in range(1, max_steps + 1):
        bet = stake if step == 1 else max(1.0, (spent + stake) / max(0.01, target - 1.0))
        spent += bet
        c = seg[start_idx + step - 1]
        if c >= target:
            profit = bet * target - spent
            return {"won": 1, "bust": 0, "steps": step, "net": profit, "capital_at_risk": spent}
    return {"won": 0, "bust": 1, "steps": max_steps, "net": -spent, "capital_at_risk": spent}


def _max_capital_req(target: float, max_steps: int, stake: float = 100.0) -> float:
    spent = 0.0
    for step in range(1, max_steps + 1):
        bet = stake if step == 1 else max(1.0, (spent + stake) / max(0.01, target - 1.0))
        spent += bet
    return spent


# ---------------------------------------------------------------------------
# Core Analysis: Original Waves + Eviction Decomposition + Lag/Hazard + Causal Zones
# ---------------------------------------------------------------------------

def compute_lags_and_hazards(
    segs: Sequence[Sequence[float]],
    target: float,
    max_lag: int = 25,
) -> Dict[str, Any]:
    """Compute multi-lag autocorrelations and cold/hot conditional hazard curves."""
    # Lag autocorrelations across segment boundaries respected (never crosses gaps!)
    def _lag_corr(kind: str, lag: int) -> Tuple[float, float, int]:
        xs: List[float] = []
        ys: List[float] = []
        for seg in segs:
            if len(seg) <= lag:
                continue
            if kind == "bin":
                vals = [1.0 if c >= target else 0.0 for c in seg]
            elif kind == "log2":
                vals = [math.log2(c) for c in seg]
            else:
                vals = [1.0 if c <= 1.20 else 0.0 for c in seg]
            xs.extend(vals[:-lag])
            ys.extend(vals[lag:])
        n = len(xs)
        if n < 30:
            return (0.0, 1.0, n)
        mx = sum(xs) / n
        my = sum(ys) / n
        num = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
        dx = math.sqrt(sum((a - mx) ** 2 for a in xs))
        dy = math.sqrt(sum((b - my) ** 2 for b in ys))
        if dx == 0.0 or dy == 0.0:
            return (0.0, 1.0, n)
        r = num / (dx * dy)
        z = r * math.sqrt(n)
        return (r, two_sided_p_from_z(z), n)

    lags = []
    for lag in range(1, max_lag + 1):
        rb, pb, n = _lag_corr("bin", lag)
        rl, pl, _ = _lag_corr("log2", lag)
        rs, ps, _ = _lag_corr("shock", lag)
        lags.append({
            "lag": lag,
            "n": n,
            "bin_r": rb, "bin_p": pb,
            "log2_r": rl, "log2_p": pl,
            "shock_r": rs, "shock_p": ps,
        })

    # Conditional hazard P(hit >= target | streak state BEFORE round)
    cold_hits: Dict[int, List[int]] = {}
    hot_hits: Dict[int, List[int]] = {}
    total_hits = total_n = 0
    for seg in segs:
        c_run = h_run = 0
        for x in seg:
            hit = 1 if x >= target else 0
            total_hits += hit
            total_n += 1
            ck = min(c_run, 8)
            if h_run == 0:
                slot = cold_hits.setdefault(ck, [0, 0])
                slot[0] += hit
                slot[1] += 1
            else:
                hk = min(h_run, 6)
                slot = hot_hits.setdefault(hk, [0, 0])
                slot[0] += hit
                slot[1] += 1
            if hit:
                h_run += 1
                c_run = 0
            else:
                c_run += 1
                h_run = 0

    base_p = total_hits / total_n if total_n else 0.0
    hazards = []
    for k in sorted(cold_hits):
        h, n = cold_hits[k]
        lo, hi = wilson_ci(h, n)
        z = proportion_z(h, n, base_p)
        hazards.append({
            "kind": "cold", "streak": f"{k}+" if k == 8 else str(k),
            "n": n, "hits": h, "hit_rate": h / n,
            "ci_lo": lo, "ci_hi": hi, "diff_vs_base": h / n - base_p,
            "p_vs_base": two_sided_p_from_z(z),
        })
    for k in sorted(hot_hits):
        h, n = hot_hits[k]
        lo, hi = wilson_ci(h, n)
        z = proportion_z(h, n, base_p)
        hazards.append({
            "kind": "hot", "streak": f"{k}+" if k == 6 else str(k),
            "n": n, "hits": h, "hit_rate": h / n,
            "ci_lo": lo, "ci_hi": hi, "diff_vs_base": h / n - base_p,
            "p_vs_base": two_sided_p_from_z(z),
        })

    return {
        "base_p": base_p,
        "total_rounds": total_n,
        "lags": lags,
        "hazards": hazards,
    }


def _evaluate_causal_signals(
    segs: Sequence[Sequence[float]],
    *,
    w: int,
    low: float,
    high: float,
    clip_cap: float,
    turbo_target: float,
    turbo_max_steps: int,
    turbo_stake: float,
) -> Dict[str, Any]:
    """
    Collect strictly causal forward metrics for every Activation Zone & Exit Trigger candidate.
    """
    stats: Dict[str, Dict[str, Any]] = {}
    all_hits = 0
    all_n = 0
    all_busts = 0
    all_eps = 0
    all_ep_nets: List[float] = []

    def _slot(name: str, role: str) -> Dict[str, Any]:
        s = stats.get(name)
        if s is None:
            s = {
                "name": name, "role": role,
                "n": 0, "hits_t": 0, "hits_2": 0,
                "fwd10_hits": 0, "fwd10_n": 0,
                "fwd_busts": 0, "fwd_eps": 0,
                "fwd_net_sum": 0.0, "fwd_steps_sum": 0,
                "next_mult_log2_sum": 0.0,
            }
            stats[name] = s
        return s

    def _record(name: str, role: str, seg: Sequence[float], next_i: int, ep: Optional[Dict[str, Any]], f10_h: Optional[int]) -> None:
        s = _slot(name, role)
        nxt = seg[next_i]
        s["n"] += 1
        s["hits_t"] += 1 if nxt >= turbo_target else 0
        s["hits_2"] += 1 if nxt >= 2.0 else 0
        s["next_mult_log2_sum"] += math.log2(nxt)
        if f10_h is not None:
            s["fwd10_hits"] += f10_h
            s["fwd10_n"] += 10
        if ep is not None:
            s["fwd_eps"] += 1
            s["fwd_busts"] += ep["bust"]
            s["fwd_net_sum"] += ep["net"]
            s["fwd_steps_sum"] += ep["steps"]

    # Collect baseline empirical hit rate & bust rate
    breakeven = 1.0 / turbo_target
    for seg in segs:
        if len(seg) <= w + 2:
            continue
        b = compute_backbone_bundle(seg, w, clip_cap, turbo_target)
        ma = b["ma"]
        ma_clip = b["ma_clip"]
        ma_log2 = b["ma_log2"]
        ema_fast = b["ema_fast_log2"]
        ema_slow = b["ema_slow_log2"]
        med_w = b["med_w"]
        std_log2 = b["std_log2"]
        hit_ma_w = b["hit_ma_w"]
        hit_ma_fast = b["hit_ma_fast"]
        hit_ma_50 = b["hit_ma_50"]
        shock_ma = b["shock_ma_w"]
        cold_s = b["cold_streak"]
        hot_s = b["hot_streak"]
        shock_s = b["shock_streak"]
        since10 = b["since_big10"]

        # Precompute prefix sums of hits >= turbo_target for O(1) forward 10-round window
        pref = [0]
        for x in seg:
            pref.append(pref[-1] + (1 if x >= turbo_target else 0))

        # Baseline log2 std threshold for compression (causal running median via fixed reference)
        for i in range(w, len(seg) - 1):
            next_i = i + 1
            ep = _simulate_turbo_episode(seg, next_i, target=turbo_target, max_steps=turbo_max_steps, stake=turbo_stake)
            f10_h = (pref[next_i + 10] - pref[next_i]) if next_i + 10 <= len(seg) else None

            nxt_hit_t = 1 if seg[next_i] >= turbo_target else 0
            all_n += 1
            all_hits += nxt_hit_t
            if ep is not None:
                all_eps += 1
                all_busts += ep["bust"]
                all_ep_nets.append(ep["net"])

            m = ma[i]
            m_prev = ma[i - 1]
            mc = ma_clip[i]
            mc_prev = ma_clip[i - 1]
            ml = ma_log2[i]
            ml_prev = ma_log2[i - 1]
            hw = hit_ma_w[i]
            hw_prev = hit_ma_w[i - 1]
            hf = hit_ma_fast[i]
            h50 = hit_ma_50[i]
            sk_rate = shock_ma[i]
            sd = std_log2[i]
            med = med_w[i]
            if m is None or m_prev is None or mc is None or mc_prev is None or ml is None or ml_prev is None or hw is None or hw_prev is None:
                continue

            # Eviction term (100% causal — seg[i - w + 1] is the oldest round ABOUT to leave!)
            evicting = seg[i - w + 1]
            ema_spread = ema_fast[i] - ema_slow[i]
            ema_spread_prev = ema_fast[i - 1] - ema_slow[i - 1]
            ma_rising = m > m_prev
            clip_rising = mc > mc_prev
            log_rising = ml > ml_prev
            submerged = m < low
            afloat = m > high
            dist_below_ma = m - seg[i]

            # --- Lens A: Original MA(W) states + eviction-cliff decomposition ---
            _record("baseline_all_rounds", "BASELINE", seg, next_i, ep, f10_h)
            if submerged:
                _record("ma_below_low", "ACTIVATION", seg, next_i, ep, f10_h)
                _record("ma_below_low_AND_rising" if ma_rising else "ma_below_low_AND_falling", "ACTIVATION" if ma_rising else "EXIT", seg, next_i, ep, f10_h)
            elif afloat:
                _record("ma_above_high", "EXIT", seg, next_i, ep, f10_h)
            else:
                _record("ma_between_low_high", "NEUTRAL", seg, next_i, ep, f10_h)

            if dist_below_ma >= 7.0:
                _record("dist_below_ma_7plus", "EXIT", seg, next_i, ep, f10_h)
            elif dist_below_ma >= 3.0:
                _record("dist_below_ma_3_to_7", "NEUTRAL", seg, next_i, ep, f10_h)

            # Eviction illusion check: huge round about to drop out of MA(W) window!
            if evicting >= 10.0:
                _record("evicting_spike_10x_plus", "EXIT", seg, next_i, ep, f10_h)
            elif evicting <= 1.20:
                _record("evicting_shock_le1.20x", "ACTIVATION", seg, next_i, ep, f10_h)
            if evicting >= 10.0 and m > 3.5:
                _record("eviction_cliff_high_ma", "EXIT", seg, next_i, ep, f10_h)

            # --- Lens B: Spike-resistant geometric backbone (log2, clipped, EMA, median) ---
            if log_rising and ema_spread > 0:
                _record("log2_backbone_up_ema_bull", "ACTIVATION", seg, next_i, ep, f10_h)
            if (not log_rising) and ema_spread < 0:
                _record("log2_backbone_down_ema_bear", "EXIT", seg, next_i, ep, f10_h)
            if ema_spread_prev <= 0 and ema_spread > 0:
                _record("ema_fast_cross_above_slow", "ACTIVATION", seg, next_i, ep, f10_h)
            if ema_spread_prev >= 0 and ema_spread < 0:
                _record("ema_fast_cross_below_slow", "EXIT", seg, next_i, ep, f10_h)
            if med is not None and med >= 2.0 and clip_rising:
                _record("median_ge2_AND_clipped_ma_rising", "ACTIVATION", seg, next_i, ep, f10_h)
            if med is not None and med < 1.65:
                _record("median_submerged_lt1.65", "EXIT", seg, next_i, ep, f10_h)
            if ml < 0.85 and log_rising:
                _record("log2_submerged_turn_up", "ACTIVATION", seg, next_i, ep, f10_h)
            if ml > 1.20 and (not log_rising):
                _record("log2_elevated_rollover", "EXIT", seg, next_i, ep, f10_h)

            # --- Lens C: Hit-rate, shock-cluster, compression, & post-spike traces ---
            if hw <= (breakeven - 0.15):
                _record("hit_rate_w_deep_cold_m15pp", "ACTIVATION", seg, next_i, ep, f10_h)
            elif hw >= (breakeven + 0.15):
                _record("hit_rate_w_hot_p15pp", "EXIT", seg, next_i, ep, f10_h)
            if hf is not None and hw <= (breakeven - 0.10) and hf > hw:
                _record("cold_zone_fast_recovery_turn", "ACTIVATION", seg, next_i, ep, f10_h)
            if h50 is not None and h50 <= (breakeven - 0.08):
                _record("macro50_cold_deficit_m8pp", "ACTIVATION", seg, next_i, ep, f10_h)
            if h50 is not None and h50 >= (breakeven + 0.08):
                _record("macro50_hot_surplus_p8pp", "EXIT", seg, next_i, ep, f10_h)
            if sk_rate is not None and sk_rate >= 0.30:
                _record("shock_density_ge30pct", "EXIT", seg, next_i, ep, f10_h)
            if sk_rate is not None and sk_rate <= 0.10:
                _record("shock_density_le10pct_calm", "ACTIVATION", seg, next_i, ep, f10_h)
            if sd is not None and sd <= 0.70:
                _record("low_volatility_coiling", "ACTIVATION", seg, next_i, ep, f10_h)
            if sd is not None and sd >= 1.65:
                _record("high_volatility_turbulence", "EXIT", seg, next_i, ep, f10_h)
            if since10[i] <= 3:
                _record("post_10x_spike_1_to_3", "EXIT", seg, next_i, ep, f10_h)
            elif 15 <= since10[i] <= 30:
                _record("post_10x_spike_15_to_30", "ACTIVATION", seg, next_i, ep, f10_h)

            # --- Lens D: Turbo-specific streak & exhaustion triggers ---
            if cold_s[i] == 0 and hot_s[i] == 1:
                _record("first_win_reset_break", "ACTIVATION", seg, next_i, ep, f10_h)
            if cold_s[i] >= 3:
                _record("cold_streak_3plus", "ACTIVATION", seg, next_i, ep, f10_h)
            if cold_s[i] >= 5:
                _record("cold_streak_5plus", "ACTIVATION", seg, next_i, ep, f10_h)
            if hot_s[i] >= 3:
                _record("hot_streak_3plus", "EXIT", seg, next_i, ep, f10_h)
            if shock_s[i] >= 2:
                _record("shock_cluster_2plus_le1.20x", "EXIT", seg, next_i, ep, f10_h)
            if hw_prev >= breakeven and hw < breakeven:
                _record("hit_rate_cross_below_breakeven", "EXIT", seg, next_i, ep, f10_h)
            if hw_prev < breakeven and hw >= breakeven:
                _record("hit_rate_cross_above_breakeven", "ACTIVATION", seg, next_i, ep, f10_h)

    base_p = all_hits / all_n if all_n else 0.0
    base_bust = all_busts / all_eps if all_eps else 0.0
    base_net = mean_safe(all_ep_nets)

    rows = []
    for name, s in stats.items():
        n = s["n"]
        if n == 0:
            continue
        hr = s["hits_t"] / n
        lo, hi = wilson_ci(s["hits_t"], n)
        z = proportion_z(s["hits_t"], n, base_p)
        p_val = two_sided_p_from_z(z)
        eps = s["fwd_eps"]
        bust_rate = (s["fwd_busts"] / eps) if eps else float("nan")
        mean_ep_net = (s["fwd_net_sum"] / eps) if eps else float("nan")
        mean_steps = (s["fwd_steps_sum"] / eps) if eps else float("nan")
        fwd10_hr = (s["fwd10_hits"] / s["fwd10_n"]) if s["fwd10_n"] else float("nan")
        rows.append({
            "name": name,
            "role": s["role"],
            "n": n,
            "hit_t": hr,
            "hit_2": s["hits_2"] / n,
            "ci_lo": lo,
            "ci_hi": hi,
            "diff_vs_base": hr - base_p,
            "edge_vs_breakeven": hr - breakeven,
            "z_vs_base": z,
            "p_vs_base": p_val,
            "fwd10_hit_t": fwd10_hr,
            "turbo_episodes": eps,
            "turbo_bust_rate": bust_rate,
            "bust_diff_vs_base": (bust_rate - base_bust) if eps else float("nan"),
            "turbo_mean_net": mean_ep_net,
            "turbo_mean_steps": mean_steps,
            "geom_mean_next": math.exp(s["next_mult_log2_sum"] / n * math.log(2.0)),
        })

    q_list = bh_fdr([r["p_vs_base"] for r in rows])
    for r, q in zip(rows, q_list):
        r["fdr_q"] = q

    return {
        "base_p_t": base_p,
        "breakeven_t": breakeven,
        "base_turbo_bust": base_bust,
        "base_turbo_mean_net": base_net,
        "turbo_capital_req": _max_capital_req(turbo_target, turbo_max_steps, turbo_stake),
        "theo_iid_bust": (1.0 - base_p) ** turbo_max_steps,
        "signals": rows,
    }


def analyse_original_waves(
    segs: Sequence[Sequence[float]],
    w: int,
    low: float,
    high: float,
    keep_waves: bool = False,
) -> Tuple[Dict[str, float], List[Dict[str, Any]]]:
    """Preserve all original MA(W) wave metrics + add log2/eviction diagnostic columns."""
    halves: Dict[str, List[Dict[str, float]]] = {"climb": [], "descent": []}
    waves: List[Dict[str, Any]] = []
    lengths: List[int] = []
    under: List[int] = []
    over: List[int] = []
    back_low: List[int] = []
    back_high: List[int] = []
    eviction_driven_drops = 0
    total_big_drops = 0

    for si, seg in enumerate(segs):
        ma = rolling_mean(seg, w)
        log2_ma = rolling_mean([math.log2(c) for c in seg], w)
        start = lo_since = hi_since = None
        side = None
        run = 0
        for i in range(w - 1, len(seg)):
            m = ma[i]
            assert m is not None
            below = seg[i] < m
            if side is None or below == side:
                run += 1
            else:
                (under if side else over).append(run)
                run = 1
            side = below
            prev = ma[i - 1] if i >= w else None

            if prev is not None and (m - prev) <= -0.35:
                total_big_drops += 1
                if i - w >= 0 and seg[i - w] >= 10.0:
                    eviction_driven_drops += 1

            if m < low and lo_since is None:
                lo_since = i
            elif m >= low and lo_since is not None:
                back_low.append(i - lo_since)
                lo_since = None
            if m > high and hi_since is None:
                hi_since = i
            elif m <= high and hi_since is not None:
                back_high.append(i - hi_since)
                hi_since = None

            if prev is not None and prev >= low and m < low:
                if start is not None and i - start >= 2:
                    peak = max(range(start, i), key=lambda k: ma[k] or 0.0)
                    up = seg[start + 1 : peak + 1]
                    down = seg[peak + 1 : i + 1]
                    if up and down:
                        us = _half_stats(up)
                        ds = _half_stats(down)
                        halves["climb"].append(us)
                        halves["descent"].append(ds)
                        lengths.append(i - start)
                        if keep_waves:
                            waves.append({
                                "segment": si, "start": start, "peak": peak, "end": i,
                                "peak_ma": round(ma[peak] or 0.0, 2),
                                "peak_log2_ma": round(log2_ma[peak] or 0.0, 3),
                                "evicted_at_peak": round(seg[peak - w + 1], 2) if peak - w + 1 >= 0 else None,
                                **{f"climb_{k}": round(us[k], 3) for k in ("rounds", "hit2", "net_flat_2x", "max_cold", "max_hot", "big10_per_100")},
                                **{f"descent_{k}": round(ds[k], 3) for k in ("rounds", "hit2", "net_flat_2x", "max_cold", "max_hot", "big10_per_100")},
                            })
                start = i

    res: Dict[str, float] = {
        "waves: count": float(len(lengths)),
        "waves: mean length": mean_safe(lengths),
        "waves: median length": float(st.median(lengths)) if lengths else float("nan"),
        "rounds under MA per run": mean_safe(under),
        "rounds above MA per run": mean_safe(over),
        f"rounds to get back above {low:g}": mean_safe(back_low),
        f"rounds to get back under {high:g}": mean_safe(back_high),
        "share of big MA drops caused by 10x+ eviction": (eviction_driven_drops / total_big_drops) if total_big_drops else float("nan"),
    }
    for h, rows in halves.items():
        for k in ("rounds", "hit2", "net_flat_2x", "max_cold", "max_hot", "big10_per_100"):
            res[f"{h}: mean {k}"] = mean_safe([r[k] for r in rows])
    return res, waves


# ---------------------------------------------------------------------------
# Shuffling & Chronological Split Validation
# ---------------------------------------------------------------------------

def iid_shuffle(segs: Sequence[Sequence[float]], rng: random.Random) -> List[List[float]]:
    pool = [c for s in segs for c in s]
    rng.shuffle(pool)
    out: List[List[float]] = []
    idx = 0
    for s in segs:
        out.append(pool[idx : idx + len(s)])
        idx += len(s)
    return out


def split_chronological_halves(segs: Sequence[Sequence[float]]) -> Tuple[List[List[float]], List[List[float]]]:
    cut = sum(len(s) for s in segs) // 2
    first: List[List[float]] = []
    second: List[List[float]] = []
    seen = 0
    for s in segs:
        k = max(0, min(len(s), cut - seen))
        if k:
            first.append(list(s[:k]))
        if len(s) - k:
            second.append(list(s[k:]))
        seen += len(s)
    return first, second


def compare_waves_to_shuffle(
    segs: Sequence[Sequence[float]],
    w: int,
    low: float,
    high: float,
    n_shuffles: int,
    rng: random.Random,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    real, waves = analyse_original_waves(segs, w, low, high, keep_waves=True)
    sims = [analyse_original_waves(iid_shuffle(segs, rng), w, low, high)[0] for _ in range(n_shuffles)]
    table = []
    for k, v in real.items():
        dist = sorted(x[k] for x in sims if k in x and x[k] == x[k])
        if not dist or v != v:
            continue
        lo = dist[int(0.025 * (len(dist) - 1))]
        med = st.median(dist)
        hi = dist[int(round(0.975 * (len(dist) - 1)))]
        table.append({
            "measure": k, "real": v, "shuffled_med": med,
            "shuf_lo": lo, "shuf_hi": hi, "outside_95": bool(v < lo or v > hi),
        })
    return table, waves


def classify_turbo_zones(
    full_eval: Dict[str, Any],
    h1_eval: Dict[str, Any],
    h2_eval: Dict[str, Any],
    *,
    min_n: int = 200,
) -> List[Dict[str, Any]]:
    h1_map = {r["name"]: r for r in h1_eval["signals"]}
    h2_map = {r["name"]: r for r in h2_eval["signals"]}
    merged = []
    for r in full_eval["signals"]:
        if r["role"] == "BASELINE":
            continue
        s1 = h1_map.get(r["name"])
        s2 = h2_map.get(r["name"])
        d1 = s1["diff_vs_base"] if s1 else float("nan")
        d2 = s2["diff_vs_base"] if s2 else float("nan")
        same_dir_both = (
            s1 is not None and s2 is not None
            and s1["n"] >= 50 and s2["n"] >= 50
            and ((d1 > 0 and d2 > 0) or (d1 < 0 and d2 < 0))
        )
        both_beat_be = (
            s1 is not None and s2 is not None
            and s1["edge_vs_breakeven"] > 0 and s2["edge_vs_breakeven"] > 0
            and s1["ci_lo"] > full_eval["breakeven_t"] - 0.02
            and s2["ci_lo"] > full_eval["breakeven_t"] - 0.02
        )

        if r["n"] < min_n:
            verdict = "UNDERPOWERED"
        elif r["fdr_q"] < 0.05 and same_dir_both and r["diff_vs_base"] > 0 and r["ci_lo"] > full_eval["breakeven_t"]:
            verdict = "CANDIDATE_ACTIVATION_EDGE"
        elif r["fdr_q"] < 0.05 and same_dir_both and r["diff_vs_base"] > 0 and both_beat_be:
            verdict = "PROMISING_WATCH_ONLY"
        elif r["fdr_q"] < 0.05 and same_dir_both and r["diff_vs_base"] < 0:
            verdict = "CONFIRMED_EXIT_DANGER_ZONE"
        elif r["p_vs_base"] < 0.05 and not same_dir_both:
            verdict = "UNSTABLE_ONE_HALF_ONLY"
        else:
            verdict = "NO_EDGE_VS_BASELINE"

        merged.append({
            **r,
            "h1_n": s1["n"] if s1 else 0,
            "h1_hit_t": s1["hit_t"] if s1 else float("nan"),
            "h1_diff": d1,
            "h2_n": s2["n"] if s2 else 0,
            "h2_hit_t": s2["hit_t"] if s2 else float("nan"),
            "h2_diff": d2,
            "same_dir_both_halves": same_dir_both,
            "verdict": verdict,
        })

    merged.sort(key=lambda x: (
        0 if x["verdict"] == "CANDIDATE_ACTIVATION_EDGE"
        else 1 if x["verdict"] == "CONFIRMED_EXIT_DANGER_ZONE"
        else 2 if x["verdict"] == "PROMISING_WATCH_ONLY"
        else 3,
        x["fdr_q"],
        -abs(x["diff_vs_base"]),
    ))
    return merged


def synthetic_rounds(n: int = 50_000, seed: int = 7) -> List[List[float]]:
    rng = random.Random(seed)
    return [[max(1.0, int(97.0 / (1.0 - rng.random())) / 100.0) for _ in range(n)]]


# ---------------------------------------------------------------------------
# CLI & Artifact Export
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(
        description="Refined multi-lens MA/backbone wave & Turbo Mode activation/exit study (read-only, stdlib only)."
    )
    ap.add_argument("--db", help="Path to SQLite aviator_data.db")
    ap.add_argument("--jsonl", help="Path to all_rounds.jsonl")
    ap.add_argument("--demo", action="store_true", help="Run on 50,000 purely random rounds (null sanity check)")
    ap.add_argument("--window", type=int, default=W_DEFAULT, help="Primary backbone window W (default: 20)")
    ap.add_argument("--gap", type=float, default=GAP_DEFAULT, help="Segment gap split threshold in seconds (default: 180)")
    ap.add_argument("--low", type=float, nargs="+", default=[2.0, 3.0], help="Low MA wave crossing thresholds")
    ap.add_argument("--high", type=float, default=10.0, help="High MA threshold")
    ap.add_argument("--clip-cap", type=float, default=15.0, help="Spike cap for clipped MA backbone lens (default: 15.0)")
    ap.add_argument("--turbo-target", type=float, default=1.95, help="Turbo Mode target multiplier (default: 1.95)")
    ap.add_argument("--turbo-max-steps", type=int, default=6, help="Turbo Mode max sequence steps (default: 6)")
    ap.add_argument("--turbo-stake", type=float, default=100.0, help="Turbo Mode base unit stake (default: 100)")
    ap.add_argument("--include-recovered", action="store_true", help="Include RECOVERED_* multiplier-only rounds in analysis")
    ap.add_argument("--dedup-near-sec", type=float, default=3.5, help="Also test sensitivity with legacy near-dup collapse window (default: 3.5s, 0=off)")
    ap.add_argument("--shuffles", type=int, default=60, help="Number of shuffles for wave null bands (default: 60)")
    ap.add_argument("--min-n", type=int, default=200, help="Minimum samples for zone verdict (default: 200)")
    ap.add_argument("--out", default="ma_wave_output", help="Output directory for CSV/JSON artifacts")
    a = ap.parse_args()

    if not (a.db or a.jsonl or a.demo):
        ap.error("Provide --db, --jsonl, or --demo")

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    if a.demo:
        segs = synthetic_rounds(50_000, 7)
        meta: Dict[str, Any] = {"source": "synthetic_demo", "kept_rounds": 50_000, "segments": 1, "same_second_same_mult_collisions": 0}
        clean_segs = segs
        clean_meta = meta
    else:
        segs, meta = load_segments(
            a.db, a.jsonl, gap_sec=a.gap,
            include_recovered=a.include_recovered,
            dedup_near_sec=0.0,
        )
        if a.dedup_near_sec > 0.0:
            clean_segs, clean_meta = load_segments(
                a.db, a.jsonl, gap_sec=a.gap,
                include_recovered=a.include_recovered,
                dedup_near_sec=a.dedup_near_sec,
            )
        else:
            clean_segs, clean_meta = segs, meta

    print("=== Data Provenance & Duplicate-Echo Gate ===")
    print(f"Loaded: {meta.get('kept_rounds', 0):,} rounds | {meta.get('segments', 0)} segments | "
          f"same-sec same-mult collisions: {meta.get('same_second_same_mult_collisions', 0):,}")
    if "origin_counts" in meta:
        print(f"Origins: {json.dumps(meta['origin_counts'], sort_keys=True)} | "
              f"skipped_recovered={meta.get('skipped_recovered', 0)} | "
              f"id_dups={meta.get('dropped_id_dup', 0)} exact_dups={meta.get('dropped_exact_dup', 0)}")
    if a.dedup_near_sec > 0.0 and not a.demo:
        print(f"Near-dup sensitivity ({a.dedup_near_sec:.1f}s): kept={clean_meta['kept_rounds']:,} "
              f"(suppressed {clean_meta['dropped_near_dup']:,} unverified legacy echoes)")

    # Run lag & hazard on BOTH raw & near-dup-cleaned to expose duplicate echoes!
    lh_raw = compute_lags_and_hazards(segs, a.turbo_target)
    lh_clean = compute_lags_and_hazards(clean_segs, a.turbo_target)
    lag1_raw = lh_raw["lags"][0]["bin_r"]
    lag1_clean = lh_clean["lags"][0]["bin_r"]
    echo_warning = (not a.demo and clean_meta.get("dropped_near_dup", 0) > 0 and abs(lag1_raw - lag1_clean) > 0.015)

    print(f"\n=== Memoryless / Duplicate-Echo Check (T={a.turbo_target:.2f}x) ===")
    print(f"Base hit>={a.turbo_target:.2f}x: raw={lh_raw['base_p']:.4f} | near-dup-clean={lh_clean['base_p']:.4f} | break-even={1.0/a.turbo_target:.4f}")
    print(f"Lag-1 binary corr: raw={lag1_raw:+.4f} (p={lh_raw['lags'][0]['bin_p']:.3g}) | "
          f"clean={lag1_clean:+.4f} (p={lh_clean['lags'][0]['bin_p']:.3g})")
    if echo_warning:
        print("WARNING: Lag-1 autocorrelation drops sharply after near-dup suppression -> DUPLICATE LOGGER ECHO DETECTED!")

    # Primary analysis uses clean_segs (so duplicate echoes cannot fake Turbo edges!)
    analysis_segs = clean_segs
    first_half, second_half = split_chronological_halves(analysis_segs)

    # 1. Original MA wave diagnostics + eviction-cliff share vs shuffled null
    wave_reports: Dict[str, Any] = {}
    for low in a.low:
        rng = random.Random(1)
        table, waves = compare_waves_to_shuffle(analysis_segs, a.window, low, a.high, a.shuffles, rng)
        print(f"\n===== Waves: MA({a.window}) crossing below {low:g}, high {a.high:g} =====")
        print(f"{'measure':50}{'data':>10}{'shuf_med':>10}{'95% range':>22}")
        for r in table:
            rng_txt = f"{r['shuf_lo']:.3f} .. {r['shuf_hi']:.3f}"
            flag = "  <-- outside" if r["outside_95"] else ""
            print(f"{r['measure']:50}{r['real']:10.3f}{r['shuffled_med']:10.3f}{rng_txt:>22}{flag}")
        wave_reports[f"low_{low:g}"] = table
        with open(out / f"waves_low{low:g}.csv", "w", newline="", encoding="utf-8") as fh:
            if waves:
                wr = csv.DictWriter(fh, fieldnames=list(waves[0].keys()))
                wr.writeheader()
                wr.writerows(waves)

    # 2. Causal Turbo Mode Activation & Exit Zone evaluation (full + 2 chronological halves)
    low_primary = min(a.low)
    full_eval = _evaluate_causal_signals(
        analysis_segs, w=a.window, low=low_primary, high=a.high, clip_cap=a.clip_cap,
        turbo_target=a.turbo_target, turbo_max_steps=a.turbo_max_steps, turbo_stake=a.turbo_stake,
    )
    h1_eval = _evaluate_causal_signals(
        first_half, w=a.window, low=low_primary, high=a.high, clip_cap=a.clip_cap,
        turbo_target=a.turbo_target, turbo_max_steps=a.turbo_max_steps, turbo_stake=a.turbo_stake,
    )
    h2_eval = _evaluate_causal_signals(
        second_half, w=a.window, low=low_primary, high=a.high, clip_cap=a.clip_cap,
        turbo_target=a.turbo_target, turbo_max_steps=a.turbo_max_steps, turbo_stake=a.turbo_stake,
    )
    zones = classify_turbo_zones(full_eval, h1_eval, h2_eval, min_n=a.min_n)

    print(f"\n===== Causal Turbo Mode Zones (T={a.turbo_target:.2f}x, max_steps={a.turbo_max_steps}, cap={full_eval['turbo_capital_req']:.0f}) =====")
    print(f"Baseline: hit={full_eval['base_p_t']:.4f} | break-even={full_eval['breakeven_t']:.4f} | "
          f"emp_bust={full_eval['base_turbo_bust']:.4f} vs theo_iid_bust={full_eval['theo_iid_bust']:.4f} | "
          f"mean_ep_net={full_eval['base_turbo_mean_net']:.2f}")
    print(f"{'signal':34}{'role':11}{'n':>7}{'hit_t':>7}{'diff':>8}{'bust':>7}{'q':>8}  verdict")
    for z in zones[:25]:
        b_txt = f"{z['turbo_bust_rate']:.3f}" if z["turbo_bust_rate"] == z["turbo_bust_rate"] else "  n/a"
        print(
            f"{z['name'][:33]:34}{z['role']:11}{z['n']:7,}{z['hit_t']:7.3f}{z['diff_vs_base']:+8.3f}"
            f"{b_txt:>7}{z['fdr_q']:8.3f}  {z['verdict']}"
        )

    act_edges = [z["name"] for z in zones if z["verdict"] == "CANDIDATE_ACTIVATION_EDGE"]
    exit_dangers = [z["name"] for z in zones if z["verdict"] == "CONFIRMED_EXIT_DANGER_ZONE"]
    print(f"\nRepeating CANDIDATE_ACTIVATION_EDGE: {act_edges or 'none'}")
    print(f"Repeating CONFIRMED_EXIT_DANGER_ZONE: {exit_dangers or 'none'}")

    # Export CSVs + JSON report
    with open(out / "causal_turbo_zones.csv", "w", newline="", encoding="utf-8") as fh:
        if zones:
            wr = csv.DictWriter(fh, fieldnames=list(zones[0].keys()))
            wr.writeheader()
            wr.writerows(zones)

    with open(out / "lag_and_hazard.csv", "w", newline="", encoding="utf-8") as fh:
        wr = csv.writer(fh)
        wr.writerow(["type", "key", "n", "metric_a", "metric_b", "metric_c", "p_val", "raw_compare_lag1"])
        for row in lh_clean["lags"]:
            wr.writerow(["lag", row["lag"], row["n"], round(row["bin_r"], 5), round(row["log2_r"], 5), round(row["shock_r"], 5), round(row["bin_p"], 6), round(lag1_raw, 5) if row["lag"] == 1 else ""])
        for row in lh_clean["hazards"]:
            wr.writerow([f"hazard_{row['kind']}", row["streak"], row["n"], round(row["hit_rate"], 5), round(row["diff_vs_base"], 5), round(row["ci_lo"], 5), round(row["p_vs_base"], 6), ""])

    report = {
        "provenance_raw": meta,
        "provenance_clean": clean_meta,
        "duplicate_echo_warning": echo_warning,
        "turbo_config": {
            "target": a.turbo_target,
            "max_steps": a.turbo_max_steps,
            "stake": a.turbo_stake,
            "capital_req": full_eval["turbo_capital_req"],
            "window": a.window,
            "clip_cap": a.clip_cap,
            "low_thresholds": a.low,
            "high_threshold": a.high,
        },
        "baseline": {
            "hit_t_raw": lh_raw["base_p"],
            "hit_t_clean": full_eval["base_p_t"],
            "breakeven_t": full_eval["breakeven_t"],
            "emp_turbo_bust": full_eval["base_turbo_bust"],
            "theo_iid_bust": full_eval["theo_iid_bust"],
            "mean_ep_net": full_eval["base_turbo_mean_net"],
            "lag1_bin_raw": lag1_raw,
            "lag1_bin_clean": lag1_clean,
        },
        "wave_tables": wave_reports,
        "candidate_activation_edges": act_edges,
        "confirmed_exit_danger_zones": exit_dangers,
        "causal_zones": zones,
        "lags_clean": lh_clean["lags"],
        "hazards_clean": lh_clean["hazards"],
    }
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nSaved artifacts to {out.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
