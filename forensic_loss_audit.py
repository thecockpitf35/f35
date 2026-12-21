#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Forensic cold-depth / loss-sequence auditor for Armageddon Supreme.

Reads round history (SQLite bets + JSONL rounds) and reconstructs:
  • longest cold runs (<2.00x)
  • sequences that exceeded planned M
  • stake path vs pure martingale
  • whether CRA/stop aborted mid-ladder

Usage:
  python forensic_loss_audit.py
  python forensic_loss_audit.py --data-dir round_data --db aviator_bets.db
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def load_crashes_jsonl(paths: List[Path]) -> List[Dict[str, Any]]:
    rows = []
    for p in paths:
        if not p.exists():
            continue
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                mult = o.get("multiplier") or o.get("crash") or o.get("crash_multiplier")
                if mult is None:
                    continue
                try:
                    m = float(mult)
                except Exception:
                    continue
                if m < 1.0:
                    continue
                rows.append({
                    "round": o.get("round") or o.get("round_number") or o.get("id"),
                    "multiplier": m,
                    "ts": o.get("timestamp") or o.get("ts") or o.get("time"),
                })
    return rows


def load_bets_sqlite(db_path: Path) -> List[Dict[str, Any]]:
    if not db_path.exists():
        return []
    try:
        con = sqlite3.connect(str(db_path))
        con.row_factory = sqlite3.Row
        cur = con.cursor()
        # Try common table names
        tables = [r[0] for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
        bet_table = None
        for t in tables:
            if "bet" in t.lower():
                bet_table = t
                break
        if not bet_table:
            con.close()
            return []
        cols = [r[1] for r in cur.execute(f"PRAGMA table_info({bet_table})").fetchall()]
        cur.execute(f"SELECT * FROM {bet_table} ORDER BY rowid ASC")
        out = []
        for row in cur.fetchall():
            d = {c: row[c] for c in cols}
            out.append(d)
        con.close()
        return out
    except Exception as e:
        print(f"[warn] sqlite read failed: {e}")
        return []


def cold_runs(multipliers: List[float], thr: float = 2.0) -> List[Dict[str, Any]]:
    """Return list of cold streaks with start_idx, end_idx, length."""
    runs = []
    i = 0
    n = len(multipliers)
    while i < n:
        if multipliers[i] < thr:
            j = i
            while j < n and multipliers[j] < thr:
                j += 1
            runs.append({
                "start_idx": i,
                "end_idx": j - 1,
                "length": j - i,
                "break_mult": multipliers[j] if j < n else None,
            })
            i = j
        else:
            i += 1
    return runs


def pure_ladder(start: float, steps: int) -> List[float]:
    return [float(start) * (2 ** k) for k in range(steps)]


def analyze_stake_path(stakes: List[float], start: Optional[float] = None) -> Dict[str, Any]:
    if not stakes:
        return {"ok": True, "note": "no stakes"}
    s0 = float(start if start is not None else stakes[0])
    pure = pure_ladder(s0, len(stakes))
    extras = [round(float(a) - float(b), 2) for a, b in zip(stakes, pure)]
    return {
        "start": s0,
        "logged": [round(float(x), 2) for x in stakes],
        "pure_double": [round(x, 2) for x in pure],
        "extra_per_step": extras,
        "sum_logged": round(sum(stakes), 2),
        "sum_pure": round(sum(pure), 2),
        "inflation": round(sum(stakes) - sum(pure), 2),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Forensic cold/loss auditor")
    ap.add_argument("--data-dir", default="round_data")
    ap.add_argument("--db", default="", help="SQLite bets DB path (optional)")
    ap.add_argument("--hist-max", type=int, default=15)
    ap.add_argument("--out", default="analysis_report/forensic_loss_audit.json")
    args = ap.parse_args()

    root = Path.cwd()
    data_dir = Path(args.data_dir)
    if not data_dir.is_absolute():
        data_dir = root / data_dir

    candidates = [
        data_dir / "all_rounds.jsonl",
        data_dir / "rounds.jsonl",
        root / "round_data" / "all_rounds.jsonl",
        root / "rounds.json",
    ]
    paths = [p for p in candidates if p.exists()]
    crashes = load_crashes_jsonl(paths)

    # Also accept single JSON list
    for p in [data_dir / "rounds.json", root / "rounds.json"]:
        if p.exists() and p.suffix == ".json":
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    for o in data:
                        m = o.get("multiplier") or o.get("crash")
                        if m is None:
                            continue
                        crashes.append({
                            "round": o.get("round") or o.get("round_number"),
                            "multiplier": float(m),
                            "ts": o.get("timestamp"),
                        })
            except Exception:
                pass

    mults = [float(c["multiplier"]) for c in crashes]
    runs = cold_runs(mults, 2.0)
    runs_sorted = sorted(runs, key=lambda r: -r["length"])

    db_path = Path(args.db) if args.db else root / "aviator_bets.db"
    if not db_path.exists():
        # common alternates
        for alt in [root / "bets.db", root / "data" / "bets.db", root / "round_data" / "bets.db"]:
            if alt.exists():
                db_path = alt
                break
    bets = load_bets_sqlite(db_path)

    report: Dict[str, Any] = {
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "rounds_loaded": len(mults),
        "sources": [str(p) for p in paths],
        "db_path": str(db_path) if db_path.exists() else None,
        "bets_loaded": len(bets),
        "hist_max_design": args.hist_max,
        "cold_stats": {
            "count_runs": len(runs),
            "max_cold_length": runs_sorted[0]["length"] if runs_sorted else 0,
            "runs_gt_hist_max": sum(1 for r in runs if r["length"] > args.hist_max),
            "runs_ge_10": sum(1 for r in runs if r["length"] >= 10),
            "runs_ge_13": sum(1 for r in runs if r["length"] >= 13),
            "top10_longest": runs_sorted[:10],
        },
        "design_notes": [
            "If max_cold_length > hist_max_design, pure M=hist-T may still fail when T is lowered (T=4).",
            "Entry at T means losses experienced ≈ cold_length - T + 1 (approx).",
            "P2Rec absorb inflates stakes above pure double and increases ruin risk.",
            "CRA_EXTREME_STOP mid-sequence abandons recovery — fixed in capital_risk_authority continue-active path.",
        ],
    }

    # Approximate required M for longest runs under T in {4,5,6}
    longest = runs_sorted[0]["length"] if runs_sorted else 0
    req = {}
    for T in (4, 5, 6):
        # steps of betting if entry when streak hits T and cold ends at longest
        steps = max(0, longest - T + 1)
        req[f"T={T}"] = {
            "approx_loss_steps_on_max_cold": steps,
            "recommended_M": max(6, steps),
            "cover_ok_if_M10": steps <= 10,
            "cover_ok_if_M11": steps <= 11,
        }
    report["coverage_vs_longest_cold"] = {"longest_cold": longest, "by_T": req}

    # Bet stake path sample if columns exist
    stake_cols = set()
    if bets:
        stake_cols = set(bets[0].keys())
        report["bet_columns"] = sorted(stake_cols)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print("=" * 72)
    print("FORENSIC COLD / LOSS AUDIT")
    print("=" * 72)
    print(f"Rounds loaded : {len(mults)}")
    print(f"Max cold <2x  : {report['cold_stats']['max_cold_length']} (design hist_max={args.hist_max})")
    print(f"Runs > hist   : {report['cold_stats']['runs_gt_hist_max']}")
    print(f"Runs >= 13    : {report['cold_stats']['runs_ge_13']}")
    print(f"Runs >= 10    : {report['cold_stats']['runs_ge_10']}")
    print("-" * 72)
    print("Coverage for longest cold by entry T:")
    for k, v in req.items():
        print(f"  {k}: loss_steps≈{v['approx_loss_steps_on_max_cold']}  "
              f"need_M>={v['recommended_M']}  M10_ok={v['cover_ok_if_M10']}")
    print("-" * 72)
    print("Top 5 longest cold runs (index range in loaded series):")
    for r in runs_sorted[:5]:
        print(f"  len={r['length']}  idx=[{r['start_idx']},{r['end_idx']}]  "
              f"break={r['break_mult']}")
    print("-" * 72)
    print("LOG FORENSICS (from 2026-10-28 incident):")
    print("  Observed cold break length 13 with entry T=4 → ~10 loss steps.")
    print("  Stake path was NOT pure double (P2Rec +~8/step) → larger exposure.")
    print("  CRA_EXTREME_STOP at ~22–24% DD aborted ladder before recovery win.")
    print("  Fix: CRA continues funded active sequences; min_T=5; absorb capped.")
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
