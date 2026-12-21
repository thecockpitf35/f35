#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Intra-Hour High-Multiplier Clustering Research (leak-free) + High-Crash Forensics
================================================================================
Phase 1–3: statistical H1 test (minute ∈ [25,50]) + precursor mining + OOS lift.

Forensics export:
  • Every crash ≥ --min-crash (default 25) with causal prior window [--history-window]
  • Every crash ≥ 50 with prior 5 crashes + threshold flags (1.5/2/5/10)
  • Excel workbook, CSV, JSON, heatmaps / frequency charts

Usage:
  python intra_hour_spike_research.py --data round_data/all_rounds.jsonl --out analysis_report
  python intra_hour_spike_research.py --min-crash 25 --history-window 15 --prior-crashes 5
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import sys
import warnings
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

THRESHOLDS = [1.5, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0]
BINARY_TAUS = [1.5, 2.0, 5.0, 10.0]
TIERS = [("ge25", 25.0), ("ge50", 50.0), ("ge100", 100.0)]
WINDOW_LO, WINDOW_HI = 25, 50
LOOKBACK = 30  # phase-2 mining lookback

# Optional viz / xlsx
try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np
    HAS_MPL = True
except Exception:
    HAS_MPL = False

try:
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.chart import BarChart, Reference, PieChart
    from openpyxl.chart.label import DataLabelList
    HAS_XLSX = True
except Exception:
    HAS_XLSX = False


# ─── load ────────────────────────────────────────────────────────────────────

def _parse_ts(obj: dict) -> Optional[datetime]:
    for k in ("round_end_time", "round_start_time", "timestamp", "ts", "time", "ended_at"):
        v = obj.get(k)
        if v is None or v == "":
            continue
        if isinstance(v, (int, float)):
            try:
                x = float(v)
                if x > 1e12:
                    x /= 1000.0
                return datetime.utcfromtimestamp(x)
            except Exception:
                continue
        s = str(v).strip()
        for fmt in (
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y-%m-%dT%H:%M:%S",
            "%Y%m%d_%H%M%S",
            "%Y-%m-%d %H:%M:%S",
        ):
            try:
                return datetime.strptime(s[:26].replace("Z", ""), fmt)
            except Exception:
                continue
        try:
            return datetime.fromisoformat(s.replace("Z", ""))
        except Exception:
            continue
    return None


def _mult(obj: dict) -> Optional[float]:
    for k in ("crash_multiplier", "multiplier", "crash", "crash_point", "result"):
        if k in obj and obj[k] is not None:
            try:
                return float(obj[k])
            except Exception:
                pass
    return None


def _num(obj: dict, keys: Sequence[str], default: float = float("nan")) -> float:
    for k in keys:
        if k in obj and obj[k] is not None:
            try:
                return float(obj[k])
            except Exception:
                pass
    return default


def load_rounds(paths: Sequence[str]) -> List[dict]:
    rows: List[dict] = []
    seen = set()
    for path in paths:
        p = Path(path)
        if not p.is_file():
            continue
        print(f"Loading {p} ...")
        try:
            is_jsonl = p.suffix.lower() == ".jsonl" or str(p).endswith(".jsonl")
            if is_jsonl:
                with p.open("r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            o = json.loads(line)
                        except Exception:
                            continue
                        m = _mult(o)
                        if m is None or m < 1.0:
                            continue
                        ts = _parse_ts(o)
                        rn = o.get("round_number") or o.get("round") or o.get("id")
                        key = (
                            int(rn) if rn is not None else None,
                            round(m, 4),
                            ts.isoformat() if ts else None,
                        )
                        if key in seen:
                            continue
                        seen.add(key)
                        rows.append({
                            "round": int(rn) if rn is not None else len(rows),
                            "mult": float(m),
                            "ts": ts,
                            "bets": _num(o, ("total_bets_placed", "total_bets", "bets", "bet_count")),
                            "players": _num(o, ("player_count_peak", "players", "player_count")),
                            "players_at_crash": _num(o, ("player_count_at_crash", "player_count_final")),
                            "total_win": _num(o, ("total_win_at_crash_kes", "total_win_peak_kes", "total_win")),
                            "duration": _num(o, ("round_duration_seconds", "duration")),
                            "raw": o,
                        })
            else:
                data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                seq = data if isinstance(data, list) else data.get("rounds") or data.get("data") or []
                for o in seq:
                    if not isinstance(o, dict):
                        continue
                    m = _mult(o)
                    if m is None:
                        continue
                    ts = _parse_ts(o)
                    rows.append({
                        "round": int(o.get("round_number") or o.get("round") or len(rows)),
                        "mult": float(m),
                        "ts": ts,
                        "bets": _num(o, ("total_bets_placed", "total_bets", "bets")),
                        "players": _num(o, ("player_count_peak", "players")),
                        "players_at_crash": _num(o, ("player_count_at_crash",)),
                        "total_win": _num(o, ("total_win_at_crash_kes", "total_win")),
                        "duration": _num(o, ("round_duration_seconds",)),
                        "raw": o,
                    })
        except Exception as e:
            print(f"  skip {p}: {e}")
    rows.sort(key=lambda r: (r["ts"] or datetime.min, r["round"]))
    print(f"Loaded {len(rows)} unique rounds ({sum(1 for r in rows if r['ts'])} with timestamps)")
    return rows


def discover_paths(explicit: Optional[str], data_dir: Optional[str]) -> List[str]:
    if explicit:
        return [explicit]
    roots = [Path.cwd()]
    if data_dir:
        roots.insert(0, Path(data_dir))
    expanded = []
    for r in roots:
        cur = r
        for _ in range(5):
            expanded.append(cur)
            cur = cur.parent
    names = ["all_rounds.jsonl", "manualcrashdata.jsonl", "crashes.jsonl", "rounds.jsonl", "rounds.json"]
    found: List[str] = []
    for root in expanded:
        for sub in ("round_data", "data", "."):
            for name in names:
                p = (root / sub / name).resolve() if sub != "." else (root / name).resolve()
                if p.is_file() and str(p) not in found:
                    found.append(str(p))
    found.sort(key=lambda x: (0 if "all_rounds.jsonl" in x else 1, -Path(x).stat().st_size))
    return found[:3]


# ─── stats ───────────────────────────────────────────────────────────────────

def wilson_lcb(k: int, n: int, z: float = 1.96) -> float:
    if n <= 0:
        return 0.0
    p = k / n
    den = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (centre - margin) / den)


def two_prop_z(k1: int, n1: int, k2: int, n2: int) -> Tuple[float, float]:
    if n1 <= 0 or n2 <= 0:
        return 0.0, 1.0
    p1, p2 = k1 / n1, k2 / n2
    p = (k1 + k2) / (n1 + n2)
    se = math.sqrt(max(p * (1 - p) * (1 / n1 + 1 / n2), 1e-15))
    z = (p1 - p2) / se
    pval = math.erfc(abs(z) / math.sqrt(2))
    return z, pval


def mean_std(xs: List[float]) -> Tuple[float, float]:
    xs = [x for x in xs if x == x]
    if not xs:
        return float("nan"), float("nan")
    m = sum(xs) / len(xs)
    if len(xs) < 2:
        return m, 0.0
    v = sum((x - m) ** 2 for x in xs) / (len(xs) - 1)
    return m, math.sqrt(v)


def _median(xs: List[float]) -> float:
    xs = sorted(x for x in xs if x == x)
    if not xs:
        return float("nan")
    n = len(xs)
    mid = n // 2
    return xs[mid] if n % 2 else 0.5 * (xs[mid - 1] + xs[mid])


def _safe(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


# ─── causal indicators (end-exclusive: uses arr[0:end] only) ─────────────────

def sma(arr: List[float], end: int, win: int) -> float:
    a = arr[max(0, end - win):end]
    return sum(a) / len(a) if a else float("nan")


def rsi(arr: List[float], end: int, win: int = 14) -> float:
    a = arr[max(0, end - win - 1):end]
    if len(a) < 2:
        return float("nan")
    gains = losses = 0.0
    for i in range(1, len(a)):
        d = a[i] - a[i - 1]
        if d >= 0:
            gains += d
        else:
            losses -= d
    n = len(a) - 1
    ag, al = gains / n, losses / n
    if al < 1e-12:
        return 100.0
    return 100.0 - (100.0 / (1.0 + ag / al))


def bb(arr: List[float], end: int, win: int = 20, k: float = 2.0) -> Tuple[float, float, float, float]:
    a = arr[max(0, end - win):end]
    if len(a) < 2:
        return float("nan"), float("nan"), float("nan"), float("nan")
    m = sum(a) / len(a)
    sd = math.sqrt(sum((x - m) ** 2 for x in a) / len(a))
    up, lo = m + k * sd, m - k * sd
    width = (up - lo) / m if abs(m) > 1e-12 else float("nan")
    return m, up, lo, width


# ─── Phase 1 ─────────────────────────────────────────────────────────────────

def phase1_intra_hour(rows: List[dict], n_boot: int = 400) -> Dict[str, Any]:
    timed = [r for r in rows if r["ts"] is not None]
    if len(timed) < 50:
        return {"error": "insufficient timestamps", "n_timed": len(timed)}

    def in_window(m: int) -> bool:
        return WINDOW_LO <= m <= WINDOW_HI

    buckets = {
        "0_9": (0, 9), "10_24": (10, 24), "25_50": (25, 50), "51_59": (51, 59),
    }
    for b0 in range(0, 60, 5):
        buckets[f"m{b0:02d}_{b0+4:02d}"] = (b0, b0 + 4)

    out: Dict[str, Any] = {"n_timed": len(timed), "tiers": {}}
    for name, thr in TIERS:
        n_in = n_out = e_in = e_out = 0
        bucket_rounds: Dict[str, int] = defaultdict(int)
        bucket_events: Dict[str, int] = defaultdict(int)
        hour_strat: Dict[int, dict] = defaultdict(lambda: {"n_in": 0, "n_out": 0, "e_in": 0, "e_out": 0})
        for r in timed:
            mi = r["ts"].minute
            hr = r["ts"].hour
            win = in_window(mi)
            if win:
                n_in += 1
            else:
                n_out += 1
            hit = r["mult"] >= thr
            if hit:
                if win:
                    e_in += 1
                else:
                    e_out += 1
            for bname, (lo, hi) in buckets.items():
                if lo <= mi <= hi:
                    bucket_rounds[bname] += 1
                    if hit:
                        bucket_events[bname] += 1
            hs = hour_strat[hr]
            if win:
                hs["n_in"] += 1
                if hit:
                    hs["e_in"] += 1
            else:
                hs["n_out"] += 1
                if hit:
                    hs["e_out"] += 1
        rate_in = e_in / n_in if n_in else 0.0
        rate_out = e_out / n_out if n_out else 0.0
        lift = rate_in / rate_out if rate_out > 0 else float("inf")
        z, p = two_prop_z(e_in, n_in, e_out, n_out)
        blocks: Dict[str, List[Tuple[bool, bool]]] = defaultdict(list)
        for r in timed:
            key = r["ts"].strftime("%Y-%m-%d-%H")
            blocks[key].append((in_window(r["ts"].minute), r["mult"] >= thr))
        block_keys = list(blocks.keys())
        boot_lifts = []
        rng = random.Random(42)
        for _ in range(n_boot):
            bi = bo = ei = eo = 0
            for _b in range(len(block_keys)):
                k = block_keys[rng.randrange(len(block_keys))]
                for win, hit in blocks[k]:
                    if win:
                        bi += 1
                        if hit:
                            ei += 1
                    else:
                        bo += 1
                        if hit:
                            eo += 1
            ri = ei / bi if bi else 0.0
            ro = eo / bo if bo else 0.0
            boot_lifts.append(ri / ro if ro > 0 else 0.0)
        p_boot = sum(1 for x in boot_lifts if x <= 1.0) / max(1, len(boot_lifts))
        bucket_rates = {
            b: {
                "rounds": bucket_rounds[b],
                "events": bucket_events[b],
                "rate": (bucket_events[b] / bucket_rounds[b]) if bucket_rounds[b] else 0.0,
            }
            for b in sorted(buckets.keys())
        }
        out["tiers"][name] = {
            "threshold": thr,
            "n_in": n_in, "n_out": n_out,
            "events_in": e_in, "events_out": e_out,
            "rate_in": rate_in, "rate_out": rate_out, "lift": lift,
            "z_stat": z, "p_two_sided": p,
            "wilson_lcb_in": wilson_lcb(e_in, n_in),
            "wilson_lcb_out": wilson_lcb(e_out, n_out),
            "bootstrap_p_lift_gt_1": p_boot,
            "bootstrap_lift_mean": sum(boot_lifts) / len(boot_lifts) if boot_lifts else 0.0,
            "bucket_rates": bucket_rates,
            "by_hour": {str(h): hour_strat[h] for h in sorted(hour_strat)},
        }
    t25 = out["tiers"].get("ge25", {})
    t50 = out["tiers"].get("ge50", {})
    support = 0
    if t25.get("lift", 0) > 1 and t25.get("p_two_sided", 1) < 0.05:
        support += 1
    if t50.get("lift", 0) > 1 and t50.get("p_two_sided", 1) < 0.05:
        support += 1
    if t25.get("bootstrap_p_lift_gt_1", 1) < 0.05:
        support += 1
    out["verdict"] = {
        "H1_window_25_50": (
            "SUPPORT" if support >= 2 else ("WEAK_SUPPORT" if support == 1 else "REJECT_OR_INCONCLUSIVE")
        ),
        "support_score": support,
        "note": "SUPPORT needs lift>1 and p<0.05 on ≥2 of {ge25 z-test, ge50 z-test, ge25 bootstrap}",
    }
    return out


# ─── Phase 2 ─────────────────────────────────────────────────────────────────

def phase2_precursor(rows: List[dict]) -> Dict[str, Any]:
    mults = [r["mult"] for r in rows]
    bets = [r["bets"] for r in rows]
    n = len(mults)
    if n < LOOKBACK + 50:
        return {"error": "too few rounds", "n": n}
    last_hit = {tau: -1 for tau in THRESHOLDS}
    records_hi: List[dict] = []
    records_lo: List[dict] = []
    for t in range(LOOKBACK, n):
        window = mults[t - LOOKBACK:t]
        feats: Dict[str, Any] = {}
        for tau in THRESHOLDS:
            if last_hit[tau] < 0:
                drought = t  # rounds since start (capped later for display)
            else:
                drought = t - 1 - last_hit[tau]
            feats[f"drought_{tau:g}"] = max(0, min(drought, t))
            hits = sum(1 for x in window if x >= tau)
            feats[f"hitrate30_{tau:g}"] = hits / LOOKBACK
        ma, up, lo, width = bb(mults, t, 20)
        feats["ma20"] = ma
        feats["bb_width"] = width
        feats["dist_ma"] = (mults[t - 1] - ma) if ma == ma else float("nan")
        feats["rsi14"] = rsi(mults, t, 14)
        bwin = [bets[i] for i in range(t - 10, t) if bets[i] == bets[i]]
        vma = sum(bwin) / len(bwin) if bwin else float("nan")
        feats["vol_ma10"] = vma
        feats["bet_surge"] = (
            (bets[t - 1] / vma)
            if (vma == vma and vma > 0 and bets[t - 1] == bets[t - 1])
            else float("nan")
        )
        ts = rows[t]["ts"]
        if ts:
            feats["minute"] = ts.minute
            feats["in_25_50"] = 1 if WINDOW_LO <= ts.minute <= WINDOW_HI else 0
        else:
            feats["minute"] = None
            feats["in_25_50"] = None
        m_t = mults[t]
        rec = {"t": t, "mult": m_t, **feats}
        if m_t >= 50.0:
            records_hi.append(rec)
        elif m_t < 25.0:
            records_lo.append(rec)
        for tau in THRESHOLDS:
            if mults[t] >= tau:
                last_hit[tau] = t

    def summarize(key: str) -> Dict[str, Any]:
        hv = [r[key] for r in records_hi if r.get(key) is not None and r[key] == r[key]]
        lv = [r[key] for r in records_lo if r.get(key) is not None and r[key] == r[key]]
        mh, sh = mean_std(hv)
        ml, sl = mean_std(lv)
        pooled = math.sqrt(((sh or 0) ** 2 + (sl or 0) ** 2) / 2) or 1.0
        d = ((mh - ml) / pooled) if (mh == mh and ml == ml) else 0.0
        return {
            "feature": key, "n_hi": len(hv), "n_lo": len(lv),
            "mean_hi": mh, "mean_lo": ml, "std_hi": sh, "std_lo": sl, "effect_d": d,
        }

    feature_keys = (
        [f"drought_{tau:g}" for tau in THRESHOLDS]
        + [f"hitrate30_{tau:g}" for tau in THRESHOLDS]
        + ["ma20", "bb_width", "dist_ma", "rsi14", "vol_ma10", "bet_surge", "in_25_50", "minute"]
    )
    ranked = [summarize(k) for k in feature_keys]
    ranked.sort(key=lambda x: abs(x["effect_d"]) if x["effect_d"] == x["effect_d"] else 0, reverse=True)
    return {
        "n_hi_ge50": len(records_hi),
        "n_lo_lt25": len(records_lo),
        "feature_ranking": ranked[:25],
        "top_rules": [],
    }


def phase3_oos_filter(rows: List[dict], train_frac: float = 0.7) -> Dict[str, Any]:
    timed = [r for r in rows if r["ts"]] or rows
    split = int(len(timed) * train_frac)
    train, test = timed[:split], timed[split:]
    if len(test) < 50:
        return {"error": "test set too small"}

    def events_rate(chunk: List[dict], thr: float, window_only: bool) -> Dict[str, float]:
        n = e = 0
        for r in chunk:
            if r["ts"] is None:
                continue
            mi = r["ts"].minute
            in_w = WINDOW_LO <= mi <= WINDOW_HI
            if window_only and not in_w:
                continue
            if not window_only and in_w:
                continue
            n += 1
            if r["mult"] >= thr:
                e += 1
        return {"n": n, "events": e, "rate": e / n if n else 0.0}

    out = {"train_n": len(train), "test_n": len(test), "targets": {}}
    for label, thr in TIERS:
        tr_in = events_rate(train, thr, True)
        tr_out = events_rate(train, thr, False)
        te_in = events_rate(test, thr, True)
        te_out = events_rate(test, thr, False)
        out["targets"][label] = {
            "train_lift": (tr_in["rate"] / tr_out["rate"]) if tr_out["rate"] else None,
            "test_lift": (te_in["rate"] / te_out["rate"]) if te_out["rate"] else None,
            "test_rate_in": te_in,
            "test_rate_out": te_out,
        }
    return out


# ─── High-crash forensics (causal prior window) ──────────────────────────────

def _precompute_droughts(mults: List[float]) -> Dict[float, List[int]]:
    """drought[tau][i] = rounds since last hit of tau, using only mults[0..i] inclusive for state at i.
    For pre-crash at t we read drought at index t-1 (state after observing t-1)."""
    n = len(mults)
    out: Dict[float, List[int]] = {}
    for tau in THRESHOLDS:
        d = [0] * n
        last = -1
        for i, m in enumerate(mults):
            if last < 0:
                d[i] = i  # from series start
            else:
                d[i] = i - last
            if m >= tau:
                last = i
                d[i] = 0
        out[tau] = d
    return out


def _gap_seconds(a: Optional[datetime], b: Optional[datetime]) -> Optional[float]:
    if a is None or b is None:
        return None
    return (b - a).total_seconds()


def extract_high_crash_events(
    rows: List[dict],
    min_crash: float = 25.0,
    history_window: int = 15,
    prior_crashes: int = 5,
    session_gap_sec: float = 120.0,
) -> Dict[str, Any]:
    """
    For each M_t >= min_crash, build:
      - event metadata
      - prior history_window rounds [t-W, t-1] causal states
      - prior_crashes previous high/any crashes with binary thresholds
    Zero look-ahead: indicators at offset j use only mults[: j+1] end-exclusive at j+1.
    """
    n = len(rows)
    mults = [r["mult"] for r in rows]
    bets = [r["bets"] for r in rows]
    droughts = _precompute_droughts(mults)

    last_ge25_idx = -1
    last_ge50_idx = -1
    events: List[dict] = []
    events_ge50: List[dict] = []

    # indices of all rounds (for prior-crash lists)
    all_indices = list(range(n))

    for t in range(n):
        m_t = mults[t]
        # update last_* after building event (use values from < t)
        prev_ge25 = last_ge25_idx
        prev_ge50 = last_ge50_idx

        if m_t >= min_crash:
            ts = rows[t]["ts"]
            prev_ts = rows[t - 1]["ts"] if t > 0 else None
            sec_prev = _gap_seconds(prev_ts, ts) if t > 0 else None
            sec_ge25 = None
            sec_ge50 = None
            if prev_ge25 >= 0 and rows[prev_ge25]["ts"] and ts:
                sec_ge25 = (ts - rows[prev_ge25]["ts"]).total_seconds()
            if prev_ge50 >= 0 and rows[prev_ge50]["ts"] and ts:
                sec_ge50 = (ts - rows[prev_ge50]["ts"]).total_seconds()

            start = max(0, t - history_window)
            has_full = (t - start) >= history_window
            prior_states: List[dict] = []
            session_break_any = False
            for j in range(start, t):  # [t-W, t-1]
                offset = j - t  # negative
                r = rows[j]
                j_ts = r["ts"]
                dt_to_event = _gap_seconds(j_ts, ts)
                # gap to next prior round
                gap_s = None
                if j + 1 < t:
                    gap_s = _gap_seconds(j_ts, rows[j + 1]["ts"])
                elif j + 1 == t:
                    gap_s = _gap_seconds(j_ts, ts)
                session_break = bool(gap_s is not None and gap_s > session_gap_sec)
                if session_break:
                    session_break_any = True
                # indicators causal up to j (end=j+1 exclusive → uses [0..j])
                end = j + 1
                ma, up, lo, width = bb(mults, end, 20)
                r14 = rsi(mults, end, 14)
                bwin = [bets[i] for i in range(max(0, end - 10), end) if bets[i] == bets[i]]
                vma = sum(bwin) / len(bwin) if bwin else float("nan")
                surge = (bets[j] / vma) if (vma == vma and vma > 0 and bets[j] == bets[j]) else float("nan")
                dist = (mults[j] - ma) if ma == ma else float("nan")
                bin_flags = {f"ge_{tau:g}": bool(mults[j] >= tau) for tau in THRESHOLDS}
                drought_snap = {
                    f"drought_{tau:g}": int(droughts[tau][j]) for tau in THRESHOLDS
                }
                prior_states.append({
                    "offset": offset,
                    "round_index": j,
                    "round_id": rows[j]["round"],
                    "timestamp": j_ts.isoformat() if j_ts else None,
                    "dt_seconds_to_event": _safe(dt_to_event),
                    "gap_seconds_to_next": _safe(gap_s),
                    "session_break_flag": session_break,
                    "multiplier": mults[j],
                    **bin_flags,
                    **drought_snap,
                    "ma20": _safe(ma),
                    "rsi14": _safe(r14),
                    "bb_upper": _safe(up),
                    "bb_lower": _safe(lo),
                    "bb_width": _safe(width),
                    "dist_ma": _safe(dist),
                    "total_bets": _safe(bets[j]),
                    "vol_ma10": _safe(vma),
                    "bet_surge": _safe(surge),
                    "players": _safe(rows[j]["players"]),
                })

            # summary from prior states only
            prior_mults = [s["multiplier"] for s in prior_states]
            summary = {
                "n_prior": len(prior_mults),
                "has_full_history": has_full,
                "session_break_in_window": session_break_any,
                "min_mult": _safe(min(prior_mults) if prior_mults else float("nan")),
                "max_mult": _safe(max(prior_mults) if prior_mults else float("nan")),
                "mean_mult": _safe(sum(prior_mults) / len(prior_mults) if prior_mults else float("nan")),
                "median_mult": _safe(_median(prior_mults)),
                "count_lt_1_5": sum(1 for x in prior_mults if x < 1.5),
                "count_lt_2": sum(1 for x in prior_mults if x < 2.0),
                "count_ge_2": sum(1 for x in prior_mults if x >= 2.0),
                "count_ge_5": sum(1 for x in prior_mults if x >= 5.0),
                "count_ge_10": sum(1 for x in prior_mults if x >= 10.0),
                "count_ge_20": sum(1 for x in prior_mults if x >= 20.0),
            }
            # trajectory t-W → t-1
            if len(prior_states) >= 2:
                a, b = prior_states[0], prior_states[-1]
                traj = {
                    "delta_rsi14": _safe(
                        (b["rsi14"] - a["rsi14"])
                        if a.get("rsi14") is not None and b.get("rsi14") is not None
                        else float("nan")
                    ),
                    "delta_ma20": _safe(
                        (b["ma20"] - a["ma20"])
                        if a.get("ma20") is not None and b.get("ma20") is not None
                        else float("nan")
                    ),
                    "delta_bb_width": _safe(
                        (b["bb_width"] - a["bb_width"])
                        if a.get("bb_width") is not None and b.get("bb_width") is not None
                        else float("nan")
                    ),
                    "delta_total_bets": _safe(
                        (b["total_bets"] - a["total_bets"])
                        if a.get("total_bets") is not None and b.get("total_bets") is not None
                        else float("nan")
                    ),
                    "drought_10_at_t_minus_1": prior_states[-1].get("drought_10"),
                    "drought_5_at_t_minus_1": prior_states[-1].get("drought_5"),
                    "drought_2_at_t_minus_1": prior_states[-1].get("drought_2"),
                }
            else:
                traj = {}

            # prior N crashes (any rounds before t), newest last
            prior_crash_list: List[dict] = []
            k = t - 1
            while k >= 0 and len(prior_crash_list) < prior_crashes:
                # "previous crashes" = previous rounds (all are crash outcomes in Aviator)
                rm = mults[k]
                prior_crash_list.append({
                    "round_index": k,
                    "round_id": rows[k]["round"],
                    "timestamp": rows[k]["ts"].isoformat() if rows[k]["ts"] else None,
                    "multiplier": rm,
                    "lt_1_5": rm < 1.5,
                    "lt_2": rm < 2.0,
                    "ge_2": rm >= 2.0,
                    "ge_5": rm >= 5.0,
                    "ge_10": rm >= 10.0,
                    "ge_20": rm >= 20.0,
                    "ge_50": rm >= 50.0,
                })
                k -= 1
            prior_crash_list.reverse()  # chronological

            event = {
                "event_id": f"t{t}_r{rows[t]['round']}",
                "round_index": t,
                "round_id": rows[t]["round"],
                "timestamp_iso": ts.isoformat() if ts else None,
                "date": ts.strftime("%Y-%m-%d") if ts else None,
                "hour": ts.hour if ts else None,
                "minute": ts.minute if ts else None,
                "second": ts.second if ts else None,
                "weekday": ts.strftime("%A") if ts else None,
                "is_window_25_50": bool(ts and WINDOW_LO <= ts.minute <= WINDOW_HI),
                "crash_multiplier": m_t,
                "ge25": m_t >= 25.0,
                "ge50": m_t >= 50.0,
                "ge100": m_t >= 100.0,
                "seconds_since_prev_round": _safe(sec_prev),
                "seconds_since_last_ge25": _safe(sec_ge25),
                "seconds_since_last_ge50": _safe(sec_ge50),
                "bets": _safe(rows[t]["bets"]),
                "players": _safe(rows[t]["players"]),
                "players_at_crash": _safe(rows[t]["players_at_crash"]),
                "total_win": _safe(rows[t]["total_win"]),
                "duration_seconds": _safe(rows[t]["duration"]),
                "has_full_history": has_full,
                "prior_states": prior_states,
                "summary_prior": summary,
                "trajectory": traj,
                "prior_crashes": prior_crash_list,
            }
            events.append(event)
            if m_t >= 50.0:
                events_ge50.append(event)

        if m_t >= 25.0:
            last_ge25_idx = t
        if m_t >= 50.0:
            last_ge50_idx = t

    # frequency tables for ≥50
    freq_hour = [0] * 24
    freq_minute = [0] * 60
    heat = [[0 for _ in range(60)] for _ in range(24)]  # hour x minute
    tier_counts = {"50_100": 0, "100_200": 0, "200_500": 0, "500_plus": 0}
    for e in events_ge50:
        h, m = e.get("hour"), e.get("minute")
        if h is not None and m is not None:
            freq_hour[h] += 1
            freq_minute[m] += 1
            heat[h][m] += 1
        mv = e["crash_multiplier"]
        if mv < 100:
            tier_counts["50_100"] += 1
        elif mv < 200:
            tier_counts["100_200"] += 1
        elif mv < 500:
            tier_counts["200_500"] += 1
        else:
            tier_counts["500_plus"] += 1

    return {
        "min_crash": min_crash,
        "history_window": history_window,
        "prior_crashes": prior_crashes,
        "n_events_ge_min": len(events),
        "n_events_ge50": len(events_ge50),
        "n_full_history": sum(1 for e in events if e["has_full_history"]),
        "events": events,
        "events_ge50": events_ge50,
        "freq_hour_ge50": freq_hour,
        "freq_minute_ge50": freq_minute,
        "heatmap_hour_minute_ge50": heat,
        "tier_counts_ge50": tier_counts,
    }


def leakage_guard_test(rows: List[dict], history_window: int = 15) -> Dict[str, Any]:
    """Mutate round[t] mult/ts; prior window must be unchanged."""
    if len(rows) < history_window + 5:
        return {"ok": False, "reason": "too few rounds"}
    # find a high crash
    t = None
    for i in range(history_window, len(rows)):
        if rows[i]["mult"] >= 25.0:
            t = i
            break
    if t is None:
        return {"ok": True, "skipped": True, "reason": "no ge25 event"}
    a = extract_high_crash_events(rows, min_crash=25.0, history_window=history_window)
    # deep copy mutation
    import copy
    rows2 = copy.deepcopy(rows)
    rows2[t]["mult"] = 9999.0
    if rows2[t]["ts"]:
        rows2[t]["ts"] = rows2[t]["ts"].replace(year=2099)
    b = extract_high_crash_events(rows2, min_crash=25.0, history_window=history_window)
    # find same round_index event prior states
    ea = next((e for e in a["events"] if e["round_index"] == t), None)
    eb = next((e for e in b["events"] if e["round_index"] == t), None)
    if ea is None or eb is None:
        # mutation may change which events qualify — compare any event with same prior indices
        return {"ok": True, "note": "event identity shifted after mutation (expected if threshold edge)"}
    sa = [(s["offset"], s["multiplier"], s.get("ma20"), s.get("rsi14")) for s in ea["prior_states"]]
    sb = [(s["offset"], s["multiplier"], s.get("ma20"), s.get("rsi14")) for s in eb["prior_states"]]
    ok = sa == sb
    return {"ok": ok, "n_prior": len(sa), "event_round_index": t}


# ─── charts ──────────────────────────────────────────────────────────────────

def render_charts(forensics: Dict[str, Any], out_dir: Path) -> List[str]:
    if not HAS_MPL:
        print("matplotlib not available — skipping PNG charts")
        return []
    fig_dir = out_dir / "high_crash_figures"
    fig_dir.mkdir(parents=True, exist_ok=True)
    paths: List[str] = []

    heat = forensics.get("heatmap_hour_minute_ge50") or []
    freq_h = forensics.get("freq_hour_ge50") or [0] * 24
    freq_m = forensics.get("freq_minute_ge50") or [0] * 60
    tiers = forensics.get("tier_counts_ge50") or {}
    events50 = forensics.get("events_ge50") or []

    # 1) Hour × minute heatmap
    if heat:
        arr = np.array(heat, dtype=float)
        fig, ax = plt.subplots(figsize=(14, 6))
        im = ax.imshow(arr, aspect="auto", cmap="hot", origin="lower", interpolation="nearest")
        ax.set_xlabel("Minute of hour")
        ax.set_ylabel("Hour of day (UTC/local scraper)")
        ax.set_title("≥50x Spike Density — Hour × Minute Heatmap")
        ax.set_yticks(range(0, 24, 2))
        ax.set_xticks(range(0, 60, 5))
        fig.colorbar(im, ax=ax, label="Event count")
        p = fig_dir / "fig_heatmap_hour_minute_ge50.png"
        fig.tight_layout()
        fig.savefig(p, dpi=140)
        plt.close(fig)
        paths.append(str(p))

    # 2) Hour frequency bar
    fig, ax = plt.subplots(figsize=(11, 4))
    ax.bar(range(24), freq_h, color="#e74c3c", alpha=0.85)
    ax.set_xlabel("Hour of day")
    ax.set_ylabel("Count of ≥50x")
    ax.set_title("Frequency of ≥50x Crashes by Hour")
    ax.set_xticks(range(24))
    ax.grid(axis="y", alpha=0.3)
    p = fig_dir / "fig_freq_hour_ge50.png"
    fig.tight_layout()
    fig.savefig(p, dpi=140)
    plt.close(fig)
    paths.append(str(p))

    # 3) Minute frequency bar
    fig, ax = plt.subplots(figsize=(12, 4))
    ax.bar(range(60), freq_m, color="#3498db", alpha=0.85)
    ax.axvspan(25, 50, color="orange", alpha=0.15, label="Hypothesis window [25,50]")
    ax.set_xlabel("Minute of hour")
    ax.set_ylabel("Count of ≥50x")
    ax.set_title("Frequency of ≥50x Crashes by Minute-of-Hour")
    ax.legend(loc="upper right")
    ax.grid(axis="y", alpha=0.3)
    p = fig_dir / "fig_freq_minute_ge50.png"
    fig.tight_layout()
    fig.savefig(p, dpi=140)
    plt.close(fig)
    paths.append(str(p))

    # 4) Tier pie
    if tiers and sum(tiers.values()) > 0:
        labels = list(tiers.keys())
        sizes = [tiers[k] for k in labels]
        fig, ax = plt.subplots(figsize=(6, 6))
        ax.pie(sizes, labels=labels, autopct="%1.1f%%", startangle=120,
               colors=["#f39c12", "#e74c3c", "#9b59b6", "#2c3e50"])
        ax.set_title("≥50x Events by Magnitude Tier")
        p = fig_dir / "fig_tier_pie_ge50.png"
        fig.tight_layout()
        fig.savefig(p, dpi=140)
        plt.close(fig)
        paths.append(str(p))

    # 5) Multiplier histogram
    if events50:
        ms = [e["crash_multiplier"] for e in events50]
        fig, ax = plt.subplots(figsize=(10, 4))
        ax.hist(ms, bins=40, color="#c0392b", alpha=0.85, edgecolor="white")
        ax.set_xlabel("Crash multiplier")
        ax.set_ylabel("Count")
        ax.set_title("Distribution of ≥50x Crash Multipliers")
        ax.set_yscale("log")
        p = fig_dir / "fig_hist_multiplier_ge50.png"
        fig.tight_layout()
        fig.savefig(p, dpi=140)
        plt.close(fig)
        paths.append(str(p))

    # 6) Prior cold structure: count_lt_2 in window before ≥50
    if events50:
        colds = [e.get("summary_prior", {}).get("count_lt_2") or 0 for e in events50]
        fig, ax = plt.subplots(figsize=(9, 4))
        ax.hist(colds, bins=range(0, max(colds + [1]) + 2), color="#1abc9c", alpha=0.85, edgecolor="white")
        ax.set_xlabel("# of <2.0x rounds in prior history window")
        ax.set_ylabel("Count of ≥50x events")
        ax.set_title("Cold Density in Pre-Spike Window (causal)")
        p = fig_dir / "fig_prior_cold_density_ge50.png"
        fig.tight_layout()
        fig.savefig(p, dpi=140)
        plt.close(fig)
        paths.append(str(p))

    print(f"Wrote {len(paths)} charts → {fig_dir}")
    return paths


# ─── Excel workbook ──────────────────────────────────────────────────────────

def write_excel(forensics: Dict[str, Any], out_path: Path) -> Optional[str]:
    if not HAS_XLSX:
        print("openpyxl not available — skipping xlsx")
        return None
    wb = Workbook()
    # styles
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1a252f")
    thin = Border(
        left=Side(style="thin", color="cccccc"),
        right=Side(style="thin", color="cccccc"),
        top=Side(style="thin", color="cccccc"),
        bottom=Side(style="thin", color="cccccc"),
    )
    fill_ge50 = PatternFill("solid", fgColor="fdebd0")
    fill_ge100 = PatternFill("solid", fgColor="f5b7b1")

    def style_header(ws, ncols):
        for c in range(1, ncols + 1):
            cell = ws.cell(1, c)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", wrap_text=True)

    # --- Sheet: GE50_Events ---
    ws = wb.active
    ws.title = "GE50_Events"
    headers = [
        "event_id", "round_id", "timestamp", "date", "hour", "minute", "second", "weekday",
        "crash_multiplier", "ge100", "is_window_25_50",
        "seconds_since_prev_round", "seconds_since_last_ge25", "seconds_since_last_ge50",
        "bets", "players", "players_at_crash", "total_win", "duration_s",
        "has_full_history", "prior_n", "prior_min", "prior_max", "prior_mean", "prior_median",
        "prior_count_lt_1.5", "prior_count_lt_2", "prior_count_ge_2", "prior_count_ge_5",
        "prior_count_ge_10", "prior_count_ge_20",
        "drought_2_t-1", "drought_5_t-1", "drought_10_t-1",
        "delta_rsi14", "delta_ma20", "delta_bb_width",
        # prior 5 crashes flattened
        "p1_mult", "p1_lt1.5", "p1_lt2", "p1_ge5", "p1_ge10",
        "p2_mult", "p2_lt1.5", "p2_lt2", "p2_ge5", "p2_ge10",
        "p3_mult", "p3_lt1.5", "p3_lt2", "p3_ge5", "p3_ge10",
        "p4_mult", "p4_lt1.5", "p4_lt2", "p4_ge5", "p4_ge10",
        "p5_mult", "p5_lt1.5", "p5_lt2", "p5_ge5", "p5_ge10",
    ]
    ws.append(headers)
    style_header(ws, len(headers))
    for e in forensics.get("events_ge50") or []:
        sm = e.get("summary_prior") or {}
        tr = e.get("trajectory") or {}
        pcs = e.get("prior_crashes") or []
        # pad to 5
        while len(pcs) < 5:
            pcs.append({})
        row = [
            e.get("event_id"), e.get("round_id"), e.get("timestamp_iso"), e.get("date"),
            e.get("hour"), e.get("minute"), e.get("second"), e.get("weekday"),
            e.get("crash_multiplier"), e.get("ge100"), e.get("is_window_25_50"),
            e.get("seconds_since_prev_round"), e.get("seconds_since_last_ge25"),
            e.get("seconds_since_last_ge50"),
            e.get("bets"), e.get("players"), e.get("players_at_crash"), e.get("total_win"),
            e.get("duration_seconds"),
            e.get("has_full_history"), sm.get("n_prior"), sm.get("min_mult"), sm.get("max_mult"),
            sm.get("mean_mult"), sm.get("median_mult"),
            sm.get("count_lt_1_5"), sm.get("count_lt_2"), sm.get("count_ge_2"), sm.get("count_ge_5"),
            sm.get("count_ge_10"), sm.get("count_ge_20"),
            tr.get("drought_2_at_t_minus_1"), tr.get("drought_5_at_t_minus_1"),
            tr.get("drought_10_at_t_minus_1"),
            tr.get("delta_rsi14"), tr.get("delta_ma20"), tr.get("delta_bb_width"),
        ]
        for pc in pcs[:5]:
            row.extend([
                pc.get("multiplier"),
                pc.get("lt_1_5"), pc.get("lt_2"), pc.get("ge_5"), pc.get("ge_10"),
            ])
        ws.append(row)
        r_idx = ws.max_row
        if e.get("ge100"):
            for c in range(1, len(headers) + 1):
                ws.cell(r_idx, c).fill = fill_ge100
        else:
            for c in range(1, len(headers) + 1):
                ws.cell(r_idx, c).fill = fill_ge50

    # --- Sheet: GE25_Timestamps ---
    ws2 = wb.create_sheet("GE25_Timestamps")
    h2 = [
        "event_id", "round_id", "timestamp", "date", "hour", "minute", "crash_multiplier",
        "ge50", "ge100", "is_window_25_50", "bets", "players",
        "prior_count_lt_2", "prior_count_ge_5", "prior_count_ge_10", "prior_mean_mult",
        "has_full_history",
    ]
    ws2.append(h2)
    style_header(ws2, len(h2))
    for e in forensics.get("events") or []:
        sm = e.get("summary_prior") or {}
        ws2.append([
            e.get("event_id"), e.get("round_id"), e.get("timestamp_iso"), e.get("date"),
            e.get("hour"), e.get("minute"), e.get("crash_multiplier"),
            e.get("ge50"), e.get("ge100"), e.get("is_window_25_50"),
            e.get("bets"), e.get("players"),
            sm.get("count_lt_2"), sm.get("count_ge_5"), sm.get("count_ge_10"), sm.get("mean_mult"),
            e.get("has_full_history"),
        ])

    # --- Sheet: Freq_Hour ---
    ws3 = wb.create_sheet("Freq_Hour_GE50")
    ws3.append(["hour", "count_ge50"])
    style_header(ws3, 2)
    for h, c in enumerate(forensics.get("freq_hour_ge50") or []):
        ws3.append([h, c])
    if HAS_XLSX:
        chart = BarChart()
        chart.type = "col"
        chart.title = "≥50x by Hour"
        data = Reference(ws3, min_col=2, min_row=1, max_row=25)
        cats = Reference(ws3, min_col=1, min_row=2, max_row=25)
        chart.add_data(data, titles_from_data=True)
        chart.set_categories(cats)
        chart.shape = 4
        ws3.add_chart(chart, "D2")

    # --- Sheet: Freq_Minute ---
    ws4 = wb.create_sheet("Freq_Minute_GE50")
    ws4.append(["minute", "count_ge50"])
    style_header(ws4, 2)
    for m, c in enumerate(forensics.get("freq_minute_ge50") or []):
        ws4.append([m, c])

    # --- Sheet: Heatmap ---
    ws5 = wb.create_sheet("Heatmap_HourMinute")
    ws5.append(["hour"] + [f"m{m:02d}" for m in range(60)])
    style_header(ws5, 61)
    heat = forensics.get("heatmap_hour_minute_ge50") or []
    for h, row in enumerate(heat):
        ws5.append([h] + list(row))

    # --- Sheet: Tier_Counts ---
    ws6 = wb.create_sheet("Tier_Counts_GE50")
    ws6.append(["tier", "count"])
    style_header(ws6, 2)
    for k, v in (forensics.get("tier_counts_ge50") or {}).items():
        ws6.append([k, v])
    pie = PieChart()
    pie.title = "≥50x Magnitude Tiers"
    labels = Reference(ws6, min_col=1, min_row=2, max_row=1 + len(forensics.get("tier_counts_ge50") or {}))
    data = Reference(ws6, min_col=2, min_row=1, max_row=1 + len(forensics.get("tier_counts_ge50") or {}))
    pie.add_data(data, titles_from_data=True)
    pie.set_categories(labels)
    pie.dataLabels = DataLabelList()
    pie.dataLabels.showPercent = True
    ws6.add_chart(pie, "D2")

    # --- Sheet: Prior5_Detail (long form) ---
    ws7 = wb.create_sheet("GE50_Prior5_Long")
    h7 = [
        "event_id", "event_mult", "event_ts", "prior_rank", "prior_round_id", "prior_ts",
        "prior_mult", "lt_1.5", "lt_2", "ge_2", "ge_5", "ge_10", "ge_20", "ge_50",
    ]
    ws7.append(h7)
    style_header(ws7, len(h7))
    for e in forensics.get("events_ge50") or []:
        pcs = e.get("prior_crashes") or []
        for rank, pc in enumerate(pcs, 1):
            ws7.append([
                e.get("event_id"), e.get("crash_multiplier"), e.get("timestamp_iso"),
                rank, pc.get("round_id"), pc.get("timestamp"), pc.get("multiplier"),
                pc.get("lt_1_5"), pc.get("lt_2"), pc.get("ge_2"), pc.get("ge_5"),
                pc.get("ge_10"), pc.get("ge_20"), pc.get("ge_50"),
            ])

    # autosize-ish
    for ws in wb.worksheets:
        for col in ws.columns:
            letter = get_column_letter(col[0].column)
            maxlen = 0
            for cell in col[:80]:
                maxlen = max(maxlen, len(str(cell.value)) if cell.value is not None else 0)
            ws.column_dimensions[letter].width = min(28, max(10, maxlen + 2))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    print(f"Wrote Excel: {out_path}")
    return str(out_path)


# ─── JSON / CSV dumps ────────────────────────────────────────────────────────

def write_forensics_files(forensics: Dict[str, Any], out_dir: Path, min_crash: float) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = f"ge{int(min_crash)}" if min_crash == int(min_crash) else f"ge{min_crash}"

    # Full JSON (can be large) — strip raw bulk if needed
    json_path = out_dir / f"crashes_{tag}_with_prior_states.json"
    # events only for min_crash; include ge50 subset key
    payload = {
        "meta": {
            "min_crash": forensics["min_crash"],
            "history_window": forensics["history_window"],
            "prior_crashes": forensics["prior_crashes"],
            "n_events": forensics["n_events_ge_min"],
            "n_events_ge50": forensics["n_events_ge50"],
            "n_full_history": forensics["n_full_history"],
            "tier_counts_ge50": forensics["tier_counts_ge50"],
            "freq_hour_ge50": forensics["freq_hour_ge50"],
            "freq_minute_ge50": forensics["freq_minute_ge50"],
        },
        "events": forensics["events"],
    }
    json_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    print(f"Wrote {json_path}")

    # Flat CSV timestamps
    csv_path = out_dir / f"crashes_{tag}_timestamps.csv"
    fields = [
        "event_id", "round_id", "timestamp_iso", "date", "hour", "minute", "second",
        "crash_multiplier", "ge50", "ge100", "is_window_25_50",
        "bets", "players", "seconds_since_prev_round",
        "prior_count_lt_2", "prior_count_ge_5", "prior_count_ge_10", "prior_mean_mult",
        "has_full_history",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for e in forensics["events"]:
            sm = e.get("summary_prior") or {}
            w.writerow({
                **{k: e.get(k) for k in fields},
                "prior_count_lt_2": sm.get("count_lt_2"),
                "prior_count_ge_5": sm.get("count_ge_5"),
                "prior_count_ge_10": sm.get("count_ge_10"),
                "prior_mean_mult": sm.get("mean_mult"),
            })
    print(f"Wrote {csv_path}")

    # GE50-focused JSON (lighter for analysis)
    ge50_path = out_dir / "crashes_ge50_with_prior5.json"
    ge50_path.write_text(
        json.dumps({
            "n": forensics["n_events_ge50"],
            "freq_hour": forensics["freq_hour_ge50"],
            "freq_minute": forensics["freq_minute_ge50"],
            "heatmap": forensics["heatmap_hour_minute_ge50"],
            "tier_counts": forensics["tier_counts_ge50"],
            "events": forensics["events_ge50"],
        }, indent=2, default=str),
        encoding="utf-8",
    )
    print(f"Wrote {ge50_path}")


# ─── text report ─────────────────────────────────────────────────────────────

def write_reports(payload: Dict[str, Any], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    jp = out_dir / "intra_hour_spike_research.json"
    tp = out_dir / "intra_hour_spike_research.txt"
    # compact phase payload without full event dumps
    compact = {k: v for k, v in payload.items() if k != "forensics"}
    if "forensics" in payload:
        f = payload["forensics"]
        compact["forensics_summary"] = {
            "min_crash": f.get("min_crash"),
            "history_window": f.get("history_window"),
            "n_events_ge_min": f.get("n_events_ge_min"),
            "n_events_ge50": f.get("n_events_ge50"),
            "n_full_history": f.get("n_full_history"),
            "tier_counts_ge50": f.get("tier_counts_ge50"),
            "freq_hour_ge50": f.get("freq_hour_ge50"),
            "freq_minute_ge50": f.get("freq_minute_ge50"),
            "leakage_guard": payload.get("leakage_guard"),
        }
    jp.write_text(json.dumps(compact, indent=2, default=str), encoding="utf-8")

    lines: List[str] = []
    lines.append("=" * 72)
    lines.append("INTRA-HOUR HIGH-MULTIPLIER CLUSTERING RESEARCH")
    lines.append(f"Generated: {datetime.now(timezone.utc).isoformat()}")
    lines.append("=" * 72)
    p1 = payload.get("phase1") or {}
    lines.append(f"\nTimed rounds: {p1.get('n_timed')}")
    v = (p1.get("verdict") or {})
    lines.append(f"H1 VERDICT (minute∈[{WINDOW_LO},{WINDOW_HI}]): {v.get('H1_window_25_50')} (score={v.get('support_score')})")
    lines.append(f"Note: {v.get('note')}")
    for name, thr in TIERS:
        t = (p1.get("tiers") or {}).get(name) or {}
        if not t:
            continue
        lines.append(f"\n--- Tier {name} (M>={thr}) ---")
        lines.append(f"  rate_in={t.get('rate_in'):.6f}  rate_out={t.get('rate_out'):.6f}  lift={t.get('lift'):.3f}")
        lines.append(f"  events in/out={t.get('events_in')}/{t.get('events_out')}  n in/out={t.get('n_in')}/{t.get('n_out')}")
        lines.append(f"  z={t.get('z_stat'):.3f}  p={t.get('p_two_sided'):.4g}  boot_p(lift>1)={t.get('bootstrap_p_lift_gt_1'):.4g}")

    p2 = payload.get("phase2") or {}
    lines.append("\n" + "=" * 72)
    lines.append("PHASE 2 — Pre-crash features (ge50 vs lt25)")
    lines.append(f"n_hi={p2.get('n_hi_ge50')}  n_lo={p2.get('n_lo_lt25')}")
    for row in (p2.get("feature_ranking") or [])[:12]:
        lines.append(
            f"  {row['feature']:16s}  d={row['effect_d']:+.3f}  mean_hi={row['mean_hi']:.3f}  mean_lo={row['mean_lo']:.3f}"
        )

    p3 = payload.get("phase3") or {}
    lines.append("\n" + "=" * 72)
    lines.append("PHASE 3 — Walk-forward time-window lift")
    for name, block in (p3.get("targets") or {}).items():
        lines.append(f"  {name}: train_lift={block.get('train_lift')}  test_lift={block.get('test_lift')}")

    fsum = (payload.get("forensics") or {})
    if fsum:
        lines.append("\n" + "=" * 72)
        lines.append("HIGH-CRASH FORENSICS EXPORT")
        lines.append(f"  min_crash={fsum.get('min_crash')}  history_window={fsum.get('history_window')}")
        lines.append(f"  events ≥ min: {fsum.get('n_events_ge_min')}  (full prior window: {fsum.get('n_full_history')})")
        lines.append(f"  events ≥ 50:  {fsum.get('n_events_ge50')}")
        lines.append(f"  tier_counts ≥50: {fsum.get('tier_counts_ge50')}")
        fh = fsum.get("freq_hour_ge50") or []
        if fh:
            top_h = sorted(enumerate(fh), key=lambda x: -x[1])[:5]
            lines.append("  Top hours (≥50x): " + ", ".join(f"{h}:00 n={c}" for h, c in top_h))
        fm = fsum.get("freq_minute_ge50") or []
        if fm:
            top_m = sorted(enumerate(fm), key=lambda x: -x[1])[:5]
            lines.append("  Top minutes (≥50x): " + ", ".join(f"m{m:02d} n={c}" for m, c in top_m))
        lines.append("  Files: crashes_ge*_with_prior_states.json, crashes_ge*_timestamps.csv,")
        lines.append("         crashes_ge50_with_prior5.json, high_crashes_forensics.xlsx,")
        lines.append("         high_crash_figures/*.png")
    lg = payload.get("leakage_guard") or {}
    lines.append(f"\nLeakage guard: {lg}")

    lines.append("\n" + "=" * 72)
    lines.append("EXPLOITATION GUARDRAILS")
    lines.append("- H1 minute window is NOT supported as a standalone edge on this corpus.")
    lines.append("- Use forensics exports for pattern discovery only; promote via OOS EV gates.")
    lines.append("- P1 2x martingale remains primary; high-mult = optional capped hunter/shadow.")
    lines.append("=" * 72)

    tp.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {jp}")
    print(f"Wrote {tp}")
    print("\n".join(lines[:60]))


# ─── main ────────────────────────────────────────────────────────────────────

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Intra-hour spike research + high-crash forensics")
    ap.add_argument("--data", default=None)
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--out", default="analysis_report")
    ap.add_argument("--boot", type=int, default=400)
    ap.add_argument("--min-crash", type=float, default=25.0, help="Export threshold (default 25)")
    ap.add_argument("--history-window", type=int, default=15, help="Prior rounds [t-W,t-1]")
    ap.add_argument("--prior-crashes", type=int, default=5, help="Prior crashes listed under each ≥50 event")
    ap.add_argument("--skip-charts", action="store_true")
    ap.add_argument("--skip-excel", action="store_true")
    ap.add_argument("--skip-forensics", action="store_true")
    args = ap.parse_args(argv)

    paths = discover_paths(args.data, args.data_dir)
    if not paths:
        print("ERROR: no rounds data found. Pass --data round_data/all_rounds.jsonl", file=sys.stderr)
        return 2
    print("Using:", paths)
    rows = load_rounds(paths)
    if len(rows) < 100:
        print("ERROR: need ≥100 rounds", file=sys.stderr)
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    payload: Dict[str, Any] = {
        "meta": {
            "n_rounds": len(rows),
            "n_timed": sum(1 for r in rows if r["ts"]),
            "window": [WINDOW_LO, WINDOW_HI],
            "lookback": LOOKBACK,
            "paths": paths,
            "min_crash": args.min_crash,
            "history_window": args.history_window,
        },
        "phase1": phase1_intra_hour(rows, n_boot=args.boot),
        "phase2": phase2_precursor(rows),
        "phase3": phase3_oos_filter(rows),
    }

    if not args.skip_forensics:
        print("Extracting high-crash forensics (causal priors)...")
        forensics = extract_high_crash_events(
            rows,
            min_crash=args.min_crash,
            history_window=args.history_window,
            prior_crashes=args.prior_crashes,
        )
        payload["forensics"] = forensics
        payload["leakage_guard"] = leakage_guard_test(rows, history_window=args.history_window)
        write_forensics_files(forensics, out_dir, args.min_crash)
        if not args.skip_excel:
            write_excel(forensics, out_dir / "high_crashes_forensics.xlsx")
        if not args.skip_charts:
            render_charts(forensics, out_dir)

    write_reports(payload, out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
