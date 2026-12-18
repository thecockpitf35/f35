#!/usr/bin/env python3
"""
analyze_data.py — Live-Archive Backtester & Executive Profitability Margin Report.

Tests the promoted dual-panel system (`SYN_T6M9C5_EQ75_TGT195_CD10` Panel 1 +
Panel 2 Dynamic Target Locker) against collected live Aviator rounds (`round_data/all_rounds.jsonl`),
strictly enforcing causal <= t-1 feature evaluation and double-entry capital conservation.

Generates three self-contained executive deliverables in `--out-dir` (default `logs/`):
  1. `analyze_data_report.md`   — Institutional Markdown profitability & margin dossier
  2. `analyze_data_report.html` — Executive HTML dashboard report
  3. `analyze_data_report.json` — Complete structured audit telemetry
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import html as html_lib
import json
import math
from pathlib import Path
import random
import statistics
from typing import Any, Dict, List, Optional, Sequence, Tuple

from dual_panel_sniper import (
    DualPanelExecutionEngine,
    DualPanelSniperConfig,
    block_bootstrap_monte_carlo,
    load_round_records_from_path,
    slice_24h_windows,
)

HERE = Path(__file__).resolve().parent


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


def _generate_synthetic_live_stream(n: int = 12000, seed: int = 20261216) -> List[Dict[str, Any]]:
    """Deterministic fallback Pareto stream (3% theoretical edge) used ONLY with `--synthetic`."""
    rng = random.Random(seed)
    out: List[Dict[str, Any]] = []
    t0 = 1765500000.0
    for i in range(n):
        u = max(1e-6, rng.random())
        crash = max(1.0, min(500.0, round(0.97 / u, 2)))
        bets = int(max(40, min(8000, round(350.0 + 180.0 * math.sin(i / 45.0) + rng.gauss(0, 55)))))
        out.append({
            "crash_multiplier": crash,
            "ts_epoch": t0 + i * 24.0,
            "total_bets_placed": bets,
            "player_count_peak": max(20, int(bets * 0.48)),
        })
    return out


def _resolve_records(
    archive_path: str,
    rounds_dir: str,
    allow_synthetic: bool,
) -> Tuple[List[Dict[str, Any]], str]:
    arch = Path(archive_path)
    if arch.is_file():
        return load_round_records_from_path(str(arch)), str(arch)

    rdir = Path(rounds_dir)
    if rdir.is_dir():
        candidates = sorted(
            [p for p in rdir.iterdir() if p.is_file() and p.suffix.lower() in (".jsonl", ".json")],
            key=lambda p: p.stat().st_size,
            reverse=True,
        )
        for cand in candidates:
            try:
                recs = load_round_records_from_path(str(cand))
                if recs:
                    return recs, str(cand)
            except Exception:
                continue

    if allow_synthetic:
        return _generate_synthetic_live_stream(), "SYNTHETIC_STRESS_FALLBACK"
    raise FileNotFoundError(
        f"Archive not found at '{archive_path}' or '{rounds_dir}'. Pass --archive <path> or --synthetic."
    )


def audit_live_dataset(
    records: Sequence[Dict[str, Any]],
    gap_censor_sec: float = 180.0,
) -> Dict[str, Any]:
    n = len(records)
    if n == 0:
        return {"total_rounds": 0}

    ts_vals = [float(r["ts_epoch"]) for r in records if r.get("ts_epoch") is not None]
    valid_bets = sum(
        1
        for r in records
        if isinstance(r.get("total_bets_placed"), (int, float)) and float(r["total_bets_placed"]) > 0
    )
    gap_breaks = 0
    prev_ts: Optional[float] = None
    max_cold_ge2 = 0
    cur_cold = 0
    for r in records:
        ts = r.get("ts_epoch")
        if ts is not None and prev_ts is not None:
            dt = float(ts) - prev_ts
            if dt > gap_censor_sec or dt < 0.0:
                gap_breaks += 1
                cur_cold = 0
        if ts is not None:
            prev_ts = float(ts)
        c = float(r["crash_multiplier"])
        if c < 2.0:
            cur_cold += 1
            if cur_cold > max_cold_ge2:
                max_cold_ge2 = cur_cold
        else:
            cur_cold = 0

    span_hours = ((max(ts_vals) - min(ts_vals)) / 3600.0) if len(ts_vals) >= 2 else (n * 24.0 / 3600.0)
    windows = slice_24h_windows(records, window_sec=86400.0)

    crashes = [float(r["crash_multiplier"]) for r in records]
    targets = (1.50, 1.75, 1.90, 1.95, 2.00, 2.25, 2.50, 3.00)
    target_physics: List[Dict[str, Any]] = []
    for tgt in targets:
        hits = sum(1 for c in crashes if c >= tgt)
        p_hit = hits / float(n)
        ev_unit = p_hit * tgt - 1.0
        target_physics.append({
            "target_mult": tgt,
            "hits": hits,
            "hit_rate_pct": round(100.0 * p_hit, 3),
            "theoretical_fair_pct": round(100.0 / tgt, 3),
            "ev_per_unit_pct": round(100.0 * ev_unit, 3),
            "implied_house_edge_pct": round(-100.0 * ev_unit, 3),
        })

    return {
        "total_rounds": n,
        "valid_timestamps": len(ts_vals),
        "ts_coverage_pct": round(100.0 * len(ts_vals) / float(n), 2),
        "valid_volume_records": valid_bets,
        "vol_coverage_pct": round(100.0 * valid_bets / float(n), 2),
        "gap_breaks_gt_180s": gap_breaks,
        "span_hours": round(span_hours, 2),
        "windows_24h_count": len(windows),
        "max_cold_streak_lt_2x": max_cold_ge2,
        "start_utc": (
            datetime.fromtimestamp(min(ts_vals), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            if ts_vals else "N/A"
        ),
        "end_utc": (
            datetime.fromtimestamp(max(ts_vals), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            if ts_vals else "N/A"
        ),
        "target_physics": target_physics,
    }


def _simulate_arm_detailed(
    records: Sequence[Dict[str, Any]],
    cfg: DualPanelSniperConfig,
    enable_p1: bool,
    enable_p2: bool,
    force_fixed_target: Optional[float],
    flat_benchmark_ev_pct: float,
) -> Dict[str, Any]:
    eng = DualPanelExecutionEngine(
        cfg=cfg,
        enable_p1=enable_p1,
        enable_p2=enable_p2,
        force_fixed_target=force_fixed_target,
    )
    n = len(records)
    eq_curve: List[float] = [eng.total_equity()]
    round_pnls: List[float] = []
    round_turnovers: List[float] = []
    p1_pnls: List[float] = []
    p2_pnls: List[float] = []
    round_p1_events: List[Tuple[int, int]] = []  # (win, stop)
    round_p2_events: List[Tuple[int, int]] = []
    active_bet_rounds = 0

    prev_p1_w, prev_p1_s = 0, 0
    prev_p2_w, prev_p2_s = 0, 0

    for rec in records:
        ts_ep = rec.get("ts_epoch")
        tb = rec.get("bets", rec.get("total_bets_placed", rec.get("total_bets")))
        pc = rec.get("player_count_peak", rec.get("player_count"))
        dec, st = eng.step_round(
            float(rec["crash_multiplier"]),
            ts_epoch=ts_ep,
            total_bets=float(tb) if tb is not None else None,
            player_count=float(pc) if pc is not None else None,
        )
        t_step = float(dec["p1_stake"]) + float(dec["p2_stake"])
        if t_step > 0.0:
            active_bet_rounds += 1
        round_turnovers.append(t_step)
        round_pnls.append(float(st["round_pnl"]))
        p1_pnls.append(float(st["p1_pnl_delta"]))
        p2_pnls.append(float(st["p2_pnl_delta"]))
        eq_curve.append(float(st["total_equity"]))

        dw1 = eng.p1_cycles_won - prev_p1_w
        ds1 = eng.p1_ceiling_stops - prev_p1_s
        dw2 = eng.p2_shots_won - prev_p2_w
        ds2 = eng.p2_shots_stopped - prev_p2_s
        prev_p1_w, prev_p1_s = eng.p1_cycles_won, eng.p1_ceiling_stops
        prev_p2_w, prev_p2_s = eng.p2_shots_won, eng.p2_shots_stopped
        round_p1_events.append((dw1, ds1))
        round_p2_events.append((dw2, ds2))

    windows = slice_24h_windows(records, window_sec=86400.0)
    win_rows: List[Dict[str, Any]] = []
    win_pnls: List[float] = []
    active_win_pnls: List[float] = []
    win_margins: List[float] = []
    for wid, (s_idx, e_idx, span_hr) in enumerate(windows, start=1):
        sub_eq = eq_curve[s_idx : e_idx + 1]
        if len(sub_eq) < 2:
            continue
        open_eq = sub_eq[0]
        close_eq = sub_eq[-1]
        w_pnl = sum(round_pnls[s_idx:e_idx])
        w_turn = sum(round_turnovers[s_idx:e_idx])
        w_margin = (100.0 * w_pnl / w_turn) if w_turn > 0.0 else 0.0
        pk = sub_eq[0]
        w_dd = 0.0
        for ev in sub_eq:
            if ev > pk:
                pk = ev
            if pk > 0.0:
                ddv = (pk - ev) / pk
                if ddv > w_dd:
                    w_dd = ddv
        p1_w = sum(x[0] for x in round_p1_events[s_idx:e_idx])
        p1_s = sum(x[1] for x in round_p1_events[s_idx:e_idx])
        p2_w = sum(x[0] for x in round_p2_events[s_idx:e_idx])
        p2_s = sum(x[1] for x in round_p2_events[s_idx:e_idx])

        win_pnls.append(w_pnl)
        if w_turn > 1e-6:
            active_win_pnls.append(w_pnl)
            win_margins.append(w_margin)
        win_rows.append({
            "window": wid,
            "rounds": e_idx - s_idx,
            "span_hours": round(float(span_hr), 2),
            "open_equity": round(open_eq, 2),
            "close_equity": round(close_eq, 2),
            "net_pnl": round(w_pnl, 2),
            "turnover": round(w_turn, 2),
            "margin_pct": round(w_margin, 3),
            "max_dd_pct": round(100.0 * w_dd, 2),
            "p1_wins": p1_w,
            "p1_stops": p1_s,
            "p2_wins": p2_w,
            "p2_stops": p2_s,
            "active": w_turn > 1e-6,
        })

    s = eng.summary()
    win_sorted = sorted(win_pnls)
    act_sorted = sorted(active_win_pnls)
    calmar = (
        round((s["roi_pct"] / max(0.01, s["max_dd_pct"])), 3)
        if s["max_dd_pct"] > 0.0
        else (99.99 if s["net_profit"] > 0 else 0.0)
    )
    gross_pf_num = eng.p1_gross_winning_cycles_net + eng.p2_gross_winning_shots_net
    gross_pf_den = eng.p1_gross_stopped_cycles_loss + eng.p2_gross_stopped_shots_loss
    combined_pf = (
        gross_pf_num / gross_pf_den
        if gross_pf_den > 0.0
        else (99.99 if gross_pf_num > 0.0 else 0.0)
    )
    s.update({
        "active_bet_rounds": active_bet_rounds,
        "bet_participation_pct": round(100.0 * active_bet_rounds / max(1, n), 2),
        "avg_stake_per_active_round": round(s["total_turnover"] / max(1, active_bet_rounds), 2),
        "profit_factor": round(combined_pf, 3),
        "calmar_ratio": calmar,
        "edge_over_house_pct": round(s["profitability_margin_pct"] - flat_benchmark_ev_pct, 4),
        "windows_24h": len(win_rows),
        "active_windows_24h": len(active_win_pnls),
        "win24h_mean_pnl": round(statistics.mean(win_sorted), 2) if win_sorted else 0.0,
        "win24h_median_pnl": round(_percentile(win_sorted, 0.50), 2) if win_sorted else 0.0,
        "active_win24h_median_pnl": round(_percentile(act_sorted, 0.50), 2) if act_sorted else 0.0,
        "win24h_p5_pnl": round(_percentile(win_sorted, 0.05), 2) if win_sorted else 0.0,
        "win24h_worst_pnl": round(win_sorted[0], 2) if win_sorted else 0.0,
        "active_win24h_median_margin_pct": round(_percentile(sorted(win_margins), 0.50), 3) if win_margins else 0.0,
        "window_ledger": win_rows,
        "_round_pnls": round_pnls,
    })
    return s


def run_profitability_backtest(
    records: Sequence[Dict[str, Any]],
    base_cfg: DualPanelSniperConfig,
    n_folds: int = 5,
    n_bootstrap_paths: int = 1000,
    block_len: int = 50,
    seed: int = 20261216,
    gap_censor_sec: float = 180.0,
) -> Dict[str, Any]:
    ds_audit = audit_live_dataset(records, gap_censor_sec=gap_censor_sec)
    phys_by_t = {row["target_mult"]: row["ev_per_unit_pct"] for row in ds_audit.get("target_physics", [])}
    ev_195 = float(phys_by_t.get(1.95, -2.16))
    ev_200 = float(phys_by_t.get(2.00, -2.12))

    def _clone(**overrides: Any) -> DualPanelSniperConfig:
        d = base_cfg.to_dict()
        d.update(overrides)
        return DualPanelSniperConfig.from_dict(d)

    arm_specs: List[Dict[str, Any]] = [
        {
            "id": "P1_BASELINE_T5_M10_C6_2X",
            "label": "P1 Legacy Baseline (T=5, M=10, C=6, 2.00x)",
            "cfg": _clone(
                p1_allocation_pct=1.0,
                p2_allocation_pct=0.0,
                m_base=10,
                p1_base_t=5,
                p1_t_cap=6,
                p1_target_mult=2.0,
                p1_vault_share=0.50,
                p1_vault_equity_weight=0.0,
                p1_post_stop_cooldown=0,
            ),
            "p1": True,
            "p2": False,
            "fixed_t": 2.0,
            "bench_ev": ev_200,
        },
        {
            "id": "P1_PROMOTED_T6M9C5_EQ75_195X_CD10",
            "label": "P1 Promoted Workhorse (T=6, M=9, C=5, 1.95x, Eq75, CD=10)",
            "cfg": _clone(p1_allocation_pct=1.0, p2_allocation_pct=0.0),
            "p1": True,
            "p2": False,
            "fixed_t": 2.0,
            "bench_ev": ev_195,
        },
        {
            "id": "DUAL_FIXED2X_P1_PROMOTED_P2_D5",
            "label": "Dual 80/20 (P1 Promoted + P2 Fixed 2.0x D=5)",
            "cfg": _clone(dynamic_target_enabled=False),
            "p1": True,
            "p2": True,
            "fixed_t": 2.0,
            "bench_ev": ev_195,
        },
        {
            "id": "DUAL_LIVE_SYSTEM_P1_PROMOTED_P2_DYN_D5",
            "label": "Live Dual System (80% P1 Promoted + 20% P2 Dynamic Locker D=5)",
            "cfg": _clone(p2_shadow_mode=False),
            "p1": True,
            "p2": True,
            "fixed_t": None,
            "bench_ev": ev_195,
        },
        {
            "id": "P2_SNIPER_ONLY_DYN_D5",
            "label": "P2 Dynamic Sniper Isolated (100% P2 D=5)",
            "cfg": _clone(p1_allocation_pct=0.0, p2_allocation_pct=1.0, p2_shadow_mode=False),
            "p1": False,
            "p2": True,
            "fixed_t": None,
            "bench_ev": ev_200,
        },
    ]

    n = len(records)
    fold_len = max(1, n // max(1, int(n_folds)))
    fold_slices: List[Tuple[int, int, int]] = []
    for f in range(int(n_folds)):
        s_i = f * fold_len
        e_i = n if f == (int(n_folds) - 1) else min(n, (f + 1) * fold_len)
        if e_i > s_i:
            fold_slices.append((f + 1, s_i, e_i))

    arms_out: Dict[str, Any] = {}
    for spec in arm_specs:
        full = _simulate_arm_detailed(
            records,
            spec["cfg"],
            enable_p1=spec["p1"],
            enable_p2=spec["p2"],
            force_fixed_target=spec["fixed_t"],
            flat_benchmark_ev_pct=spec["bench_ev"],
        )
        round_pnls = full.pop("_round_pnls", [])

        folds: List[Dict[str, Any]] = []
        for fid, s_i, e_i in fold_slices:
            f_sim = _simulate_arm_detailed(
                records[s_i:e_i],
                spec["cfg"],
                enable_p1=spec["p1"],
                enable_p2=spec["p2"],
                force_fixed_target=spec["fixed_t"],
                flat_benchmark_ev_pct=spec["bench_ev"],
            )
            f_sim.pop("_round_pnls", None)
            folds.append({
                "fold": fid,
                "rounds": e_i - s_i,
                "net_profit": f_sim["net_profit"],
                "turnover": f_sim["total_turnover"],
                "margin_pct": f_sim["profitability_margin_pct"],
                "roi_pct": f_sim["roi_pct"],
                "max_dd_pct": f_sim["max_dd_pct"],
                "p1_wins": f_sim["p1_cycles_won"],
                "p1_stops": f_sim["p1_ceiling_stops"],
                "p2_wins": f_sim["p2_shots_won"],
                "p2_stops": f_sim["p2_shots_stopped"],
                "double_entry_conserved": f_sim["double_entry_conserved"],
            })

        mc = block_bootstrap_monte_carlo(
            round_pnls,
            initial_bankroll=spec["cfg"].initial_bankroll,
            n_paths=n_bootstrap_paths,
            block_len=block_len,
            seed=seed,
        )
        prof_folds = sum(1 for fr in folds if fr["net_profit"] > 0.0)
        arms_out[spec["id"]] = {
            "id": spec["id"],
            "label": spec["label"],
            "config_snapshot": spec["cfg"].to_dict(),
            "full_archive": full,
            "walkforward": {
                "folds_evaluated": len(folds),
                "profitable_folds": prof_folds,
                "worst_fold_profit": round(min((fr["net_profit"] for fr in folds), default=0.0), 2),
                "worst_fold_margin_pct": round(min((fr["margin_pct"] for fr in folds), default=0.0), 3),
                "folds": folds,
            },
            "monte_carlo": mc,
        }

    # Margin attribution comparison (Live System & P1 Promoted vs P1 Baseline)
    base_fa = arms_out["P1_BASELINE_T5_M10_C6_2X"]["full_archive"]
    p1_fa = arms_out["P1_PROMOTED_T6M9C5_EQ75_195X_CD10"]["full_archive"]
    live_fa = arms_out["DUAL_LIVE_SYSTEM_P1_PROMOTED_P2_DYN_D5"]["full_archive"]

    return {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "promoted_profile": "SYN_T6M9C5_EQ75_TGT195_CD10",
        "initial_bankroll": float(base_cfg.initial_bankroll),
        "dataset_audit": ds_audit,
        "arms": arms_out,
        "headline_deltas": {
            "p1_promoted_vs_baseline_pnl_kes": round(p1_fa["net_profit"] - base_fa["net_profit"], 2),
            "p1_promoted_vs_baseline_margin_bps": round(100.0 * (p1_fa["profitability_margin_pct"] - base_fa["profitability_margin_pct"]), 1),
            "p1_promoted_vs_baseline_med24h_kes": round(p1_fa["win24h_median_pnl"] - base_fa["win24h_median_pnl"], 2),
            "live_system_vs_baseline_pnl_kes": round(live_fa["net_profit"] - base_fa["net_profit"], 2),
            "live_system_vs_baseline_margin_bps": round(100.0 * (live_fa["profitability_margin_pct"] - base_fa["profitability_margin_pct"]), 1),
            "live_system_margin_pct": live_fa["profitability_margin_pct"],
            "p1_promoted_margin_pct": p1_fa["profitability_margin_pct"],
            "baseline_margin_pct": base_fa["profitability_margin_pct"],
        },
    }


def format_markdown_report(report: Dict[str, Any]) -> str:
    ds = report["dataset_audit"]
    arms = report["arms"]
    hd = report["headline_deltas"]
    live = arms["DUAL_LIVE_SYSTEM_P1_PROMOTED_P2_DYN_D5"]
    p1_prom = arms["P1_PROMOTED_T6M9C5_EQ75_195X_CD10"]
    base = arms["P1_BASELINE_T5_M10_C6_2X"]

    lfa = live["full_archive"]
    pfa = p1_prom["full_archive"]
    bfa = base["full_archive"]

    lines: List[str] = [
        "# Live System Backtest & Profitability Margin Report",
        "",
        f"- **Generated:** {report['generated_at_utc']}",
        f"- **Archive Source:** `{report.get('source_label', 'N/A')}` ({ds.get('total_rounds', 0):,} rounds, {ds.get('span_hours', 0):.2f} hours across {ds.get('windows_24h_count', 0)} x 24h windows)",
        f"- **Window Range:** {ds.get('start_utc', 'N/A')} -> {ds.get('end_utc', 'N/A')}",
        f"- **Promoted Live Profile:** `{report['promoted_profile']}` (T=6, M=9, cap=5, Target=1.95x, Eq75 Vault Weight, Vault Split=50%, Cooldown=10)",
        f"- **Starting Capital:** {report['initial_bankroll']:,.2f} KES",
        "",
        "## 1. Executive Profitability Margin Summary",
        "",
        "| KPI | Legacy P1 Baseline | Promoted P1 Workhorse | Live Dual System (80/20) |",
        "|---|---:|---:|---:|",
        f"| **Net Profit (KES)** | {bfa['net_profit']:+,.2f} | {pfa['net_profit']:+,.2f} | {lfa['net_profit']:+,.2f} |",
        f"| **Return on Capital (ROC)** | {bfa['roi_pct']:+.2f}% | {pfa['roi_pct']:+.2f}% | {lfa['roi_pct']:+.2f}% |",
        f"| **Gross Wagered Turnover (KES)** | {bfa['total_turnover']:,.2f} | {pfa['total_turnover']:,.2f} | {lfa['total_turnover']:,.2f} |",
        f"| **Gross Payout (KES)** | {bfa['gross_payout']:,.2f} | {pfa['gross_payout']:,.2f} | {lfa['gross_payout']:,.2f} |",
        f"| **Profitability Margin (Net / Turnover)** | **{bfa['profitability_margin_pct']:+.4f}%** | **{pfa['profitability_margin_pct']:+.4f}%** | **{lfa['profitability_margin_pct']:+.4f}%** |",
        f"| **Edge vs Flat-Betting House** | {bfa['edge_over_house_pct']:+.4f}% | {pfa['edge_over_house_pct']:+.4f}% | {lfa['edge_over_house_pct']:+.4f}% |",
        f"| **Vault Locked Profit (KES)** | {bfa['p1_vault_kes']:,.2f} | {pfa['p1_vault_kes']:,.2f} | {lfa['p1_vault_kes'] + lfa['p2_vault_kes']:,.2f} |",
        f"| **24h Median Net Yield (KES)** | {bfa['win24h_median_pnl']:+,.2f} | {pfa['win24h_median_pnl']:+,.2f} | {lfa['win24h_median_pnl']:+,.2f} |",
        f"| **Active 24h Median Yield (KES)** | {bfa['active_win24h_median_pnl']:+,.2f} | {pfa['active_win24h_median_pnl']:+,.2f} | {lfa['active_win24h_median_pnl']:+,.2f} |",
        f"| **Max Drawdown / 24h DD** | {bfa['max_dd_pct']:.2f}% / {bfa['max_24h_dd_pct']:.2f}% | {pfa['max_dd_pct']:.2f}% / {pfa['max_24h_dd_pct']:.2f}% | {lfa['max_dd_pct']:.2f}% / {lfa['max_24h_dd_pct']:.2f}% |",
        f"| **Calmar Ratio & Profit Factor** | {bfa['calmar_ratio']:.3f} / {bfa['profit_factor']:.3f} | {pfa['calmar_ratio']:.3f} / {pfa['profit_factor']:.3f} | {lfa['calmar_ratio']:.3f} / {lfa['profit_factor']:.3f} |",
        f"| **5-Fold Walk-Forward Positive** | {base['walkforward']['profitable_folds']}/{base['walkforward']['folds_evaluated']} | {p1_prom['walkforward']['profitable_folds']}/{p1_prom['walkforward']['folds_evaluated']} | {live['walkforward']['profitable_folds']}/{live['walkforward']['folds_evaluated']} |",
        f"| **1,000-Path Bootstrap P(Profit)** | {100.0 * base['monte_carlo']['prob_profitable']:.1f}% | {100.0 * p1_prom['monte_carlo']['prob_profitable']:.1f}% | {100.0 * live['monte_carlo']['prob_profitable']:.1f}% |",
        f"| **Double-Entry Conservation** | `{bfa['double_entry_conserved']}` ({bfa['conservation_error']}) | `{pfa['double_entry_conserved']}` ({pfa['conservation_error']}) | `{lfa['double_entry_conserved']}` ({lfa['conservation_error']}) |",
        "",
        f"> **Headline Upgrade Impact:** Promoting `SYN_T6M9C5_EQ75_TGT195_CD10` raised P1 net PnL by **{hd['p1_promoted_vs_baseline_pnl_kes']:+,.2f} KES** (+{hd['p1_promoted_vs_baseline_margin_bps']:+.1f} bps margin) and Dual Live System PnL by **{hd['live_system_vs_baseline_pnl_kes']:+,.2f} KES** ({hd['live_system_margin_pct']:+.4f}% volume margin vs {hd['baseline_margin_pct']:+.4f}% legacy).",
        "",
        "## 2. Full Architecture Comparison Matrix",
        "",
        "| Strategy Arm | Net PnL (KES) | ROC % | Turnover (KES) | Margin % | Edge vs Flat | MaxDD % | Calmar | P1 W/S | P2 W/S | WF | MC P(Prof) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]

    for arm_id, arm in arms.items():
        fa = arm["full_archive"]
        wf = arm["walkforward"]
        mc = arm["monte_carlo"]
        lines.append(
            f"| `{arm_id}` | {fa['net_profit']:+,.2f} | {fa['roi_pct']:+.2f}% | {fa['total_turnover']:,.2f} | "
            f"{fa['profitability_margin_pct']:+.4f}% | {fa['edge_over_house_pct']:+.4f}% | {fa['max_dd_pct']:.2f}% | "
            f"{fa['calmar_ratio']:.3f} | {fa['p1_cycles_won']}/{fa['p1_ceiling_stops']} | "
            f"{fa['p2_shots_won']}/{fa['p2_shots_stopped']} | {wf['profitable_folds']}/{wf['folds_evaluated']} | "
            f"{100.0 * mc['prob_profitable']:.1f}% |"
        )

    lines.extend([
        "",
        "## 3. Panel Decomposition & Margin Breakdown (Live Dual System 80/20)",
        "",
        "| Panel Component | Allocation | Realized PnL (KES) | Wagered Turnover (KES) | Margin % | Vault Locked (KES) | Ending Liquid (KES) | Win Rate | Profit Factor |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        f"| **Panel 1 (Promoted Workhorse)** | {100.0 * float(live['config_snapshot']['p1_allocation_pct']):.0f}% | "
        f"{lfa['p1_realized_pnl']:+,.2f} | {lfa['p1_turnover']:,.2f} | {lfa['p1_margin_pct']:+.4f}% | "
        f"{lfa['p1_vault_kes']:,.2f} | {lfa['p1_ending_bankroll']:,.2f} | {lfa['p1_cycle_win_rate_pct']:.2f}% ({lfa['p1_cycles_won']}/{lfa['p1_cycles_completed']}) | {lfa['p1_profit_factor']:.3f} |",
        f"| **Panel 2 (Dynamic Sniper)** | {100.0 * float(live['config_snapshot']['p2_allocation_pct']):.0f}% | "
        f"{lfa['p2_realized_pnl']:+,.2f} | {lfa['p2_turnover']:,.2f} | {lfa['p2_margin_pct']:+.4f}% | "
        f"{lfa['p2_vault_kes']:,.2f} | {lfa['p2_active_bankroll']:,.2f} | {lfa['p2_shot_win_rate_pct']:.2f}% ({lfa['p2_shots_won']}/{lfa['p2_shots_won'] + lfa['p2_shots_stopped']}) | {lfa['p2_profit_factor']:.3f} |",
        "",
        "## 4. Contiguous 24-Hour Window Ledger (Live Dual System)",
        "",
        "| 24h Window | Rounds | Span (h) | Open Eq (KES) | Close Eq (KES) | Net PnL (KES) | Turnover (KES) | Margin % | Max Win DD % | P1 W/S | P2 W/S |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for w in lfa["window_ledger"]:
        lines.append(
            f"| {w['window']} | {w['rounds']:,} | {w['span_hours']:.2f} | {w['open_equity']:,.2f} | {w['close_equity']:,.2f} | "
            f"{w['net_pnl']:+,.2f} | {w['turnover']:,.2f} | {w['margin_pct']:+.3f}% | {w['max_dd_pct']:.2f}% | "
            f"{w['p1_wins']}/{w['p1_stops']} | {w['p2_wins']}/{w['p2_stops']} |"
        )

    lines.extend([
        "",
        "## 5. Chronological 5-Fold Walk-Forward Audit (Live Dual System vs Promoted P1)",
        "",
        "| Fold | Rounds | Live System PnL | Live Margin % | Live MaxDD % | P1 Promoted PnL | P1 Margin % | Baseline PnL | Eq Conserved |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ])
    for fl, fp, fb in zip(live["walkforward"]["folds"], p1_prom["walkforward"]["folds"], base["walkforward"]["folds"]):
        lines.append(
            f"| {fl['fold']} | {fl['rounds']:,} | {fl['net_profit']:+,.2f} | {fl['margin_pct']:+.3f}% | {fl['max_dd_pct']:.2f}% | "
            f"{fp['net_profit']:+,.2f} | {fp['margin_pct']:+.3f}% | {fb['net_profit']:+,.2f} | "
            f"`{fl['double_entry_conserved'] and fp['double_entry_conserved']}` |"
        )

    lines.extend([
        "",
        "## 6. Live Archive Data Integrity & Target Physics",
        "",
        f"- **Timestamp Coverage:** {ds.get('ts_coverage_pct', 0):.2f}% ({ds.get('valid_timestamps', 0):,} valid) | **Gap Breaks (>180s):** {ds.get('gap_breaks_gt_180s', 0)}",
        f"- **Volume Telemetry Coverage:** {ds.get('vol_coverage_pct', 0):.2f}% ({ds.get('valid_volume_records', 0):,} valid bet-volume rounds)",
        f"- **Worst Observed `< 2.00x` Cold Streak:** {ds.get('max_cold_streak_lt_2x', 0)} consecutive losses",
        "",
        "| Cashout Target | Empirical Hits | Empirical Hit Rate | Fair Value Rate | Flat-Bet EV / Unit | Realized House Edge |",
        "|---:|---:|---:|---:|---:|---:|",
    ])
    for tp in ds.get("target_physics", []):
        lines.append(
            f"| {tp['target_mult']:.2f}x | {tp['hits']:,} | {tp['hit_rate_pct']:.3f}% | {tp['theoretical_fair_pct']:.3f}% | "
            f"{tp['ev_per_unit_pct']:+.3f}% | {tp['implied_house_edge_pct']:.3f}% |"
        )

    lines.append("")
    return "\n".join(lines)


def format_html_report(report: Dict[str, Any]) -> str:
    ds = report["dataset_audit"]
    arms = report["arms"]
    live = arms["DUAL_LIVE_SYSTEM_P1_PROMOTED_P2_DYN_D5"]
    p1_prom = arms["P1_PROMOTED_T6M9C5_EQ75_195X_CD10"]
    base = arms["P1_BASELINE_T5_M10_C6_2X"]
    lfa = live["full_archive"]
    pfa = p1_prom["full_archive"]
    bfa = base["full_archive"]
    hd = report["headline_deltas"]

    def _tone(val: float) -> str:
        return "#10b981" if val > 0 else ("#ef4444" if val < 0 else "#94a3b8")

    arm_rows_html = []
    for arm_id, arm in arms.items():
        fa = arm["full_archive"]
        wf = arm["walkforward"]
        mc = arm["monte_carlo"]
        arm_rows_html.append(
            f"<tr>"
            f"<td><code>{html_lib.escape(arm_id)}</code><br><span class='sub'>{html_lib.escape(arm['label'])}</span></td>"
            f"<td class='num' style='color:{_tone(fa['net_profit'])};font-weight:700'>{fa['net_profit']:+,.2f}</td>"
            f"<td class='num'>{fa['roi_pct']:+.2f}%</td>"
            f"<td class='num'>{fa['total_turnover']:,.2f}</td>"
            f"<td class='num' style='color:{_tone(fa['profitability_margin_pct'])};font-weight:700'>{fa['profitability_margin_pct']:+.4f}%</td>"
            f"<td class='num'>{fa['edge_over_house_pct']:+.4f}%</td>"
            f"<td class='num'>{fa['max_dd_pct']:.2f}%</td>"
            f"<td class='num'>{fa['calmar_ratio']:.3f}</td>"
            f"<td class='num'>{wf['profitable_folds']}/{wf['folds_evaluated']}</td>"
            f"<td class='num'>{100.0 * mc['prob_profitable']:.1f}%</td>"
            f"<td class='num'>{'PASS' if fa['double_entry_conserved'] else 'FAIL'}</td>"
            f"</tr>"
        )

    win_rows_html = []
    for w in lfa["window_ledger"]:
        win_rows_html.append(
            f"<tr>"
            f"<td class='num'>{w['window']}</td>"
            f"<td class='num'>{w['rounds']:,}</td>"
            f"<td class='num'>{w['span_hours']:.2f}h</td>"
            f"<td class='num'>{w['open_equity']:,.2f}</td>"
            f"<td class='num'>{w['close_equity']:,.2f}</td>"
            f"<td class='num' style='color:{_tone(w['net_pnl'])};font-weight:700'>{w['net_pnl']:+,.2f}</td>"
            f"<td class='num'>{w['turnover']:,.2f}</td>"
            f"<td class='num' style='color:{_tone(w['margin_pct'])}'>{w['margin_pct']:+.3f}%</td>"
            f"<td class='num'>{w['max_dd_pct']:.2f}%</td>"
            f"<td class='num'>{w['p1_wins']}/{w['p1_stops']}</td>"
            f"<td class='num'>{w['p2_wins']}/{w['p2_stops']}</td>"
            f"</tr>"
        )

    wf_rows_html = []
    for fl, fp, fb in zip(live["walkforward"]["folds"], p1_prom["walkforward"]["folds"], base["walkforward"]["folds"]):
        wf_rows_html.append(
            f"<tr>"
            f"<td class='num'>Fold {fl['fold']}</td>"
            f"<td class='num'>{fl['rounds']:,}</td>"
            f"<td class='num' style='color:{_tone(fl['net_profit'])};font-weight:700'>{fl['net_profit']:+,.2f}</td>"
            f"<td class='num'>{fl['margin_pct']:+.3f}%</td>"
            f"<td class='num'>{fl['max_dd_pct']:.2f}%</td>"
            f"<td class='num' style='color:{_tone(fp['net_profit'])}'>{fp['net_profit']:+,.2f}</td>"
            f"<td class='num'>{fp['margin_pct']:+.3f}%</td>"
            f"<td class='num' style='color:{_tone(fb['net_profit'])}'>{fb['net_profit']:+,.2f}</td>"
            f"</tr>"
        )

    src_esc = html_lib.escape(str(report.get("source_label", "N/A")))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>Live System Profitability Margin Report — {html_lib.escape(report['promoted_profile'])}</title>
<style>
  :root {{
    --bg: #0b1120; --card: #111827; --border: #1f2937; --text: #e5e7eb; --muted: #9ca3af; --accent: #38bdf8;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 28px; background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; line-height: 1.5; }}
  .wrap {{ max-width: 1240px; margin: 0 auto; }}
  h1 {{ margin: 0 0 6px; font-size: 24px; color: #f8fafc; }}
  h2 {{ margin: 28px 0 12px; font-size: 17px; color: var(--accent); border-bottom: 1px solid var(--border); padding-bottom: 6px; }}
  .meta {{ color: var(--muted); font-size: 13px; margin-bottom: 20px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px; margin-bottom: 22px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }}
  .card .lbl {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); }}
  .card .val {{ font-size: 22px; font-weight: 800; margin: 4px 0; }}
  .card .sub {{ font-size: 12px; color: var(--muted); }}
  table {{ width: 100%; border-collapse: collapse; background: var(--card); border: 1px solid var(--border); border-radius: 8px; overflow: hidden; font-size: 13px; }}
  th, td {{ padding: 9px 11px; border-bottom: 1px solid var(--border); text-align: left; }}
  th {{ background: #0f172a; color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; }}
  td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .sub {{ font-size: 11px; color: var(--muted); }}
  code {{ background: #0f172a; padding: 2px 5px; border-radius: 4px; color: #7dd3fc; font-size: 12px; }}
  .banner {{ background: #0f172a; border-left: 4px solid #10b981; padding: 12px 16px; border-radius: 6px; margin-bottom: 20px; font-size: 13px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>Live System Profitability Margin Report</h1>
  <div class="meta">
    Profile: <code>{html_lib.escape(report['promoted_profile'])}</code> |
    Source: <code>{src_esc}</code> ({ds.get('total_rounds', 0):,} rounds, {ds.get('span_hours', 0):.2f}h, {ds.get('windows_24h_count', 0)} windows) |
    Capital: <strong>{report['initial_bankroll']:,.2f} KES</strong> |
    Generated: {html_lib.escape(report['generated_at_utc'])}
  </div>

  <div class="banner">
    <strong>Upgrade Verdict:</strong> Promoting <code>SYN_T6M9C5_EQ75_TGT195_CD10</code> shifted P1 net PnL by
    <strong style="color:{_tone(hd['p1_promoted_vs_baseline_pnl_kes'])}">{hd['p1_promoted_vs_baseline_pnl_kes']:+,.2f} KES</strong>
    ({hd['p1_promoted_vs_baseline_margin_bps']:+.1f} bps volume margin), while Live Dual System (80% P1 + 20% P2 Dynamic) delivered
    <strong style="color:{_tone(lfa['net_profit'])}">{lfa['net_profit']:+,.2f} KES</strong> at
    <strong style="color:{_tone(lfa['profitability_margin_pct'])}">{lfa['profitability_margin_pct']:+.4f}%</strong> profitability margin.
  </div>

  <div class="grid">
    <div class="card">
      <div class="lbl">Live Dual Net Profit</div>
      <div class="val" style="color:{_tone(lfa['net_profit'])}">{lfa['net_profit']:+,.2f} KES</div>
      <div class="sub">ROC {lfa['roi_pct']:+.2f}% | P1 Promoted Alone: {pfa['net_profit']:+,.2f} KES</div>
    </div>
    <div class="card">
      <div class="lbl">Profitability Margin (Net / Vol)</div>
      <div class="val" style="color:{_tone(lfa['profitability_margin_pct'])}">{lfa['profitability_margin_pct']:+.4f}%</div>
      <div class="sub">P1 Margin {pfa['profitability_margin_pct']:+.4f}% vs Legacy {bfa['profitability_margin_pct']:+.4f}%</div>
    </div>
    <div class="card">
      <div class="lbl">Gross Wagered Turnover</div>
      <div class="val">{lfa['total_turnover']:,.2f} KES</div>
      <div class="sub">Edge Over Flat House: {lfa['edge_over_house_pct']:+.4f}%</div>
    </div>
    <div class="card">
      <div class="lbl">24h Median Yield / Max DD</div>
      <div class="val">{lfa['win24h_median_pnl']:+,.2f} KES</div>
      <div class="sub">Max DD {lfa['max_dd_pct']:.2f}% | Calmar {lfa['calmar_ratio']:.3f} | MC {100.0 * live['monte_carlo']['prob_profitable']:.1f}%</div>
    </div>
  </div>

  <h2>1. Architecture &amp; Margin Comparison</h2>
  <table>
    <thead>
      <tr>
        <th>Strategy Arm</th><th class="num">Net PnL</th><th class="num">ROC %</th>
        <th class="num">Turnover</th><th class="num">Margin %</th><th class="num">Edge vs Flat</th>
        <th class="num">MaxDD</th><th class="num">Calmar</th><th class="num">WF</th>
        <th class="num">MC P(Prof)</th><th class="num">Ledger</th>
      </tr>
    </thead>
    <tbody>{''.join(arm_rows_html)}</tbody>
  </table>

  <h2>2. 24-Hour Window Performance Ledger (Live Dual System)</h2>
  <table>
    <thead>
      <tr>
        <th class="num">Window</th><th class="num">Rounds</th><th class="num">Span</th>
        <th class="num">Open Equity</th><th class="num">Close Equity</th><th class="num">Net PnL</th>
        <th class="num">Turnover</th><th class="num">Margin %</th><th class="num">Win DD %</th>
        <th class="num">P1 W/S</th><th class="num">P2 W/S</th>
      </tr>
    </thead>
    <tbody>{''.join(win_rows_html)}</tbody>
  </table>

  <h2>3. Chronological 5-Fold Walk-Forward Validation</h2>
  <table>
    <thead>
      <tr>
        <th class="num">Fold</th><th class="num">Rounds</th>
        <th class="num">Live Dual PnL</th><th class="num">Live Margin</th><th class="num">Live DD</th>
        <th class="num">P1 Promoted PnL</th><th class="num">P1 Margin</th><th class="num">Legacy Baseline PnL</th>
      </tr>
    </thead>
    <tbody>{''.join(wf_rows_html)}</tbody>
  </table>
</div>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Live-Archive Backtester & Profitability Margin Reporter")
    parser.add_argument("--config", type=str, default=str(HERE / "config.json"))
    parser.add_argument("--archive", type=str, default=str(Path("round_data") / "all_rounds.jsonl"))
    parser.add_argument("--rounds-dir", type=str, default="round_data")
    parser.add_argument("--initial-bankroll", type=float, default=20000.0)
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--bootstrap-paths", type=int, default=1000)
    parser.add_argument("--block-len", type=int, default=50)
    parser.add_argument("--out-dir", type=str, default="logs")
    parser.add_argument("--seed", type=int, default=20261216)
    parser.add_argument("--synthetic", action="store_true", help="Fallback to synthetic stress data if archive is absent")
    args = parser.parse_args()

    cfg = DualPanelSniperConfig.from_file(args.config) if Path(args.config).is_file() else DualPanelSniperConfig()
    cfg_dict = cfg.to_dict()
    cfg_dict["initial_bankroll"] = float(args.initial_bankroll)
    cfg = DualPanelSniperConfig.from_dict(cfg_dict)

    records, src_label = _resolve_records(args.archive, args.rounds_dir, allow_synthetic=args.synthetic)
    report = run_profitability_backtest(
        records=records,
        base_cfg=cfg,
        n_folds=args.folds,
        n_bootstrap_paths=args.bootstrap_paths,
        block_len=args.block_len,
        seed=args.seed,
        gap_censor_sec=cfg.gap_censor_sec,
    )
    report["source_label"] = src_label

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "analyze_data_report.md"
    html_path = out_dir / "analyze_data_report.html"
    json_path = out_dir / "analyze_data_report.json"

    md_text = format_markdown_report(report)
    html_text = format_html_report(report)
    md_path.write_text(md_text, encoding="utf-8")
    html_path.write_text(html_text, encoding="utf-8")
    json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    ds = report["dataset_audit"]
    print(
        f"Source={src_label} | Rounds={ds['total_rounds']:,} (ts={ds['valid_timestamps']:,}, "
        f"vol={ds['valid_volume_records']:,}, gaps={ds['gap_breaks_gt_180s']}) | "
        f"24h_windows={ds['windows_24h_count']} | Capital={cfg.initial_bankroll:,.2f} KES"
    )
    for arm_id, arm in report["arms"].items():
        fa = arm["full_archive"]
        wf = arm["walkforward"]
        mc = arm["monte_carlo"]
        print(
            f"{arm_id:<39} | PnL={fa['net_profit']:>+9.2f} | ROC={fa['roi_pct']:>+6.2f}% | "
            f"Turn={fa['total_turnover']:>11,.2f} | Margin={fa['profitability_margin_pct']:>+7.4f}% | "
            f"Med24={fa['win24h_median_pnl']:>+8.2f} | DD={fa['max_dd_pct']:>5.2f}% | "
            f"Cal={fa['calmar_ratio']:>5.3f} | WF={wf['profitable_folds']}/{wf['folds_evaluated']} | "
            f"MCp={mc['prob_profitable']:.3f} | Eq={fa['double_entry_conserved']}"
        )
    print(f"Reports exported -> {md_path} | {html_path} | {json_path}")


if __name__ == "__main__":
    main()
