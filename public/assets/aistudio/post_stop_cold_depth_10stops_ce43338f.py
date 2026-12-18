#!/usr/bin/env python3
"""
post_stop_cold_depth_10stops.py — For the 10 multi-round ceiling stops in
`ceilingstop.txt` (or loaded from `p1_ceiling_stops_33windows.json`), scans
subsequent rounds in `round_data/all_rounds.jsonl` to measure:
1. Rounds until first `crash_multiplier > 2.00` (and `> 1.95`),
2. Exact count of consecutive rounds `< 1.95` and `< 2.00` right after each stop (`r_stop + 1` onward),
3. Active P1 step/stake rounds during the post-stop recovery chain until `crash_multiplier > 2.00`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import types
from typing import Any, Dict, List, Optional


TARGET_10_STOPS: List[Dict[str, Any]] = [
    {"stop_num": 17,  "window": 2, "from_round": 6116,   "stop_round": 6255,   "loss": -512.0, "TOT": 17388.39},
    {"stop_num": 20,  "window": 2, "from_round": 6404,   "stop_round": 6417,   "loss": -474.0, "TOT": 16632.84},
    {"stop_num": 70,  "window": 2, "from_round": 23306,  "stop_round": 23423,  "loss": -473.0, "TOT": 16981.89},
    {"stop_num": 83,  "window": 2, "from_round": 26091,  "stop_round": 26249,  "loss": -435.0, "TOT": 16008.59},
    {"stop_num": 96,  "window": 2, "from_round": 32299,  "stop_round": 32379,  "loss": -453.0, "TOT": 16549.34},
    {"stop_num": 110, "window": 2, "from_round": 34309,  "stop_round": 34369,  "loss": -413.0, "TOT": 15475.39},
    {"stop_num": 190, "window": 3, "from_round": 64688,  "stop_round": 64789,  "loss": -453.0, "TOT": 17100.34},
    {"stop_num": 207, "window": 4, "from_round": 71459,  "stop_round": 71576,  "loss": -454.0, "TOT": 17429.61},
    {"stop_num": 242, "window": 4, "from_round": 82734,  "stop_round": 82800,  "loss": -494.0, "TOT": 18259.87},
    {"stop_num": 313, "window": 4, "from_round": 105968, "stop_round": 106002, "loss": -571.0, "TOT": 21229.22},
]


def _ensure_fallback_modules() -> None:
    if "cockpit_config" not in sys.modules:
        cc = types.ModuleType("cockpit_config")
        cc._fallback_parse_simple_yaml = lambda _text: {}
        sys.modules["cockpit_config"] = cc


def _extract_ts(rec: Dict[str, Any], dps: Any) -> Optional[float]:
    raw = rec.get("ts_epoch")
    if raw is None:
        raw = rec.get("timestamp") or rec.get("round_end_time") or rec.get("round_start_time")
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if hasattr(dps, "_parse_timestamp"):
        return dps._parse_timestamp(raw)
    return None


def main() -> None:
    _ensure_fallback_modules()
    import dual_panel_sniper as dps

    parser = argparse.ArgumentParser(description="Measure post-stop cold depth (<1.95x and <2.00x) for the 10 stops")
    parser.add_argument("--archive", type=str, default=os.path.join("round_data", "all_rounds.jsonl"))
    parser.add_argument("--bankroll", type=float, default=20000.0)
    parser.add_argument("--depth", type=int, default=5)
    parser.add_argument("--out-json", type=str, default="post_stop_cold_depth_10stops.json")
    args = parser.parse_args()

    records = dps.load_round_records_from_path(args.archive)
    cfg = dps.DualPanelSniperConfig(
        initial_bankroll=float(args.bankroll),
        p2_compound_depth_target=int(args.depth),
    )
    eng = dps.DualPanelExecutionEngine(cfg=cfg, enable_p1=True, enable_p2=True)

    stop_map = {s["stop_round"]: dict(s) for s in TARGET_10_STOPS}
    max_target_round = max(s["stop_round"] for s in TARGET_10_STOPS)

    results: List[Dict[str, Any]] = []
    # Track active post-stop chain measurements started at target stops
    active_chains: List[Dict[str, Any]] = []

    for idx, rec in enumerate(records):
        c = float(rec["crash_multiplier"])
        ts = _extract_ts(rec, dps)
        tb = rec.get("total_bets_placed", rec.get("bets", rec.get("total_bets")))
        pc = rec.get("player_count_peak", rec.get("player_count"))

        dec, st = eng.step_round(
            c,
            ts_epoch=ts,
            total_bets=float(tb) if tb is not None else None,
            player_count=float(pc) if pc is not None else None,
        )

        # Advance any active post-stop chains on rounds strictly after stop_round
        for ch in active_chains:
            if idx <= ch["stop_round"]:
                continue
            if not ch["found_gt_2"]:
                ch["rounds_after_stop_total"] += 1
                if c < 1.95 and not ch["broke_lt_195"]:
                    ch["consec_lt_195_from_stop"] += 1
                else:
                    ch["broke_lt_195"] = True

                if c < 2.00 and not ch["broke_lt_200"]:
                    ch["consec_lt_200_from_stop"] += 1
                else:
                    ch["broke_lt_200"] = True

                s1 = float(dec.get("p1_stake", 0.0))
                if s1 > 0.0:
                    ch["active_p1_steps_before_gt_2"] += 1

                if c > 2.00:
                    ch["found_gt_2"] = True
                    ch["first_gt_2_round"] = idx
                    ch["first_gt_2_crash"] = c
                    ch["steps_to_gt_2"] = ch["rounds_after_stop_total"]

        # If this round matches one of the 10 ceiling stops, start tracking its post-stop chain
        if idx in stop_map:
            meta = stop_map[idx]
            chain_entry = {
                **meta,
                "pre_stop_span_rounds": int(meta["stop_round"] - meta["from_round"] + 1),
                "stop_crash": c,
                "stop_ts": ts,
                "consec_lt_195_from_stop": 0,
                "consec_lt_200_from_stop": 0,
                "broke_lt_195": False,
                "broke_lt_200": False,
                "active_p1_steps_before_gt_2": 0,
                "rounds_after_stop_total": 0,
                "steps_to_gt_2": None,
                "first_gt_2_round": None,
                "first_gt_2_crash": None,
                "found_gt_2": False,
            }
            active_chains.append(chain_entry)
            results.append(chain_entry)

        # Stop early once all 10 chains have found their first crash > 2.00
        if idx > max_target_round and active_chains and all(ch["found_gt_2"] for ch in active_chains):
            break

    for r in results:
        print(
            f"#{r['stop_num']:3d} | w={r['window']} | r={r['stop_round']:6d} (from {r['from_round']:6d}, span={r['pre_stop_span_rounds']:3d}) | "
            f"lt_1.95={r['consec_lt_195_from_stop']:3d} | lt_2.00={r['consec_lt_200_from_stop']:3d} | "
            f"steps_to_gt_2={str(r['steps_to_gt_2']):>3s} (at r={str(r['first_gt_2_round']):>6s}, c={str(r['first_gt_2_crash'])}) | "
            f"p1_steps={r['active_p1_steps_before_gt_2']:2d} | loss={r['loss']:+7.2f}"
        )

    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump({"stops_analyzed": len(results), "results": results}, f, indent=2)


if __name__ == "__main__":
    main()
