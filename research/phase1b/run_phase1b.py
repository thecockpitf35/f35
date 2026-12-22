#!/usr/bin/env python3
"""
Phase 1B CLI entry point — read-only empirical evidence suite.
Usage (Windows PowerShell):
  .\.venv\Scripts\python.exe research\phase1b\run_phase1b.py --db aviator_data.db
  .\.venv\Scripts\python.exe research\phase1b\run_phase1b.py --jsonl round_data\all_rounds.jsonl
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from research.phase1b.analyses import (
    TARGETS,
    build_verdicts,
    render_report_md,
    run_section_b,
    run_section_c,
    run_section_d,
    run_section_e,
    run_section_f,
    run_section_g,
)
from research.phase1b.data_loader import (
    audit_raw_rows,
    discover_default_source,
    generate_memoryless_rounds,
    load_and_audit_rounds,
)


def _write_turbo_csv(grid: List[Dict[str, Any]], path: Path) -> None:
    if not grid:
        return
    fieldnames = [
        "target_mult", "sizing", "t", "m", "r", "w", "base_stake",
        "capital_required_single_seq", "step_m_win_net",
        "theoretical_single_seq_loss_prob", "theoretical_w_seq_loss_prob",
        "theoretical_window_loss_prob", "theoretical_single_seq_ev",
        "n_windows", "empirical_bust_count", "empirical_bust_rate",
        "net_mean", "worst_drawdown", "p95_drawdown",
        "net_min", "net_p05", "net_p25", "net_median", "net_p75", "net_p95", "net_max",
    ]
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        for row in grid:
            q = row.get("net_quantiles", {})
            w.writerow({
                "target_mult": row["target_mult"],
                "sizing": row["sizing"],
                "t": row["t"],
                "m": row["m"],
                "r": row["r"],
                "w": row["w"],
                "base_stake": row["base_stake"],
                "capital_required_single_seq": row["capital_required_single_seq"],
                "step_m_win_net": row["step_m_win_net"],
                "theoretical_single_seq_loss_prob": row["theoretical_single_seq_loss_prob"],
                "theoretical_w_seq_loss_prob": row["theoretical_w_seq_loss_prob"],
                "theoretical_window_loss_prob": row["theoretical_window_loss_prob"],
                "theoretical_single_seq_ev": row["theoretical_single_seq_ev"],
                "n_windows": row["n_windows"],
                "empirical_bust_count": row["empirical_bust_count"],
                "empirical_bust_rate": row["empirical_bust_rate"],
                "net_mean": row["net_mean"],
                "worst_drawdown": row["worst_drawdown"],
                "p95_drawdown": row["p95_drawdown"],
                "net_min": q.get("min", 0.0),
                "net_p05": q.get("p05", 0.0),
                "net_p25": q.get("p25", 0.0),
                "net_median": q.get("median", 0.0),
                "net_p75": q.get("p75", 0.0),
                "net_p95": q.get("p95", 0.0),
                "net_max": q.get("max", 0.0),
            })


def _write_signals_csv(sec_e: Dict[str, Any], path: Path) -> None:
    fieldnames = [
        "split", "target_mult", "name", "n", "hits", "hit_rate", "baseline_p", "breakeven",
        "diff_vs_baseline", "diff_vs_breakeven", "wilson_95_lo", "wilson_95_hi",
        "corr_wilson_lo", "corr_wilson_hi", "mde_corr_80pct", "p_vs_baseline",
        "bh_q", "passed", "abstain_candidate", "status",
    ]
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        for sp in ("discovery", "holdout"):
            for tk in sec_e[sp]:
                for r in sec_e[sp][tk]:
                    w.writerow({k: r.get(k) for k in fieldnames if k != "split"} | {"split": sp})


def run_pipeline(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    seed = int(args.seed)

    if args.self_check_synthetic:
        rounds = generate_memoryless_rounds(args.synthetic_n, seed=seed, p_ge_2=0.485)
        raw_like = [
            {
                "round_number": r.raw_round_number,
                "timestamp": r.ts_str,
                "crash_multiplier": r.crash,
                "total_bets_placed": r.total_bets,
                "player_count_final": r.player_count,
                "source": "SYNTHETIC",
                "integrity_status": "LIVE",
            }
            for r in rounds
        ]
        rounds, sec_a = audit_raw_rows(raw_like, meta={"source_type": "SYNTHETIC_MEMORYLESS_SELF_CHECK"})
        data_label = "SYNTHETIC_SELF_CHECK"
    else:
        db_path = Path(args.db).resolve() if args.db else None
        jsonl_path = Path(args.jsonl).resolve() if args.jsonl else None
        if db_path is None and jsonl_path is None:
            kind, discovered = discover_default_source(_REPO_ROOT)
            if kind == "sqlite":
                db_path = discovered
            elif kind == "jsonl":
                jsonl_path = discovered
        if db_path is None and jsonl_path is None:
            print(
                "ERROR: No round database found (checked aviator_data.db, round_data/all_rounds.jsonl, "
                "F35_DB_PATH, F35_ROUNDS_FILE). Pass --db <path> or --jsonl <path>, "
                "or pass --self-check-synthetic strictly to verify pipeline wiring.",
                file=sys.stderr,
            )
            return 2
        rounds, sec_a = load_and_audit_rounds(db_path=db_path, jsonl_path=jsonl_path, repo_root=_REPO_ROOT)
        data_label = "REAL_DATA"

    n = len(rounds)
    split_idx = int(0.70 * n)
    base_by_t = {T: sum(1 for r in rounds if r.crash >= T) / max(1, n) for T in TARGETS}

    print(f"[Phase 1B] Mode={data_label} | Retained={n:,} | Split=70/30 ({split_idx:,}/{n - split_idx:,}) | Seed={seed}")
    from research.phase1b.analyses import run_parity_checks
    parity = run_parity_checks(rounds)
    print(f"[Phase 1B] Parity checks all_ok={parity['all_ok']}.")
    sec_b = run_section_b(rounds)
    print("[Phase 1B] Section B complete.")
    sec_c = run_section_c(rounds, split_idx, base_by_t)
    print("[Phase 1B] Section C complete.")
    sec_d = run_section_d(rounds)
    print("[Phase 1B] Section D complete.")
    sec_e = run_section_e(rounds, split_idx, base_by_t, include_patterns=not args.skip_patterns)
    print(f"[Phase 1B] Section E complete (holdout passes={sec_e['n_passed_holdout']}, patterns_tested={sec_e['meta']['patterns_tested']}).")
    sec_f = run_section_f(rounds, seed=seed, include_patterns=not args.skip_patterns)
    print("[Phase 1B] Section F complete.")
    sec_g = run_section_g(rounds, base_by_t, base_stake=100.0, w_cap=5)
    print(f"[Phase 1B] Section G complete ({sec_g['total_cells']} cells).")

    results: Dict[str, Any] = {
        "run_meta": {
            "data_label": data_label,
            "seed": seed,
            "n_retained": n,
            "split_idx": split_idx,
            "split_rule": "70% discovery / 30% single-shot holdout (time-ordered)",
            "pass_rule": "holdout n>=30 AND BH q<0.05 (positive) AND Bonferroni-Wilson LCB > 1/T",
        },
        "parity_checks": parity,
        "section_a": sec_a,
        "section_b": sec_b,
        "section_c": sec_c,
        "section_d": sec_d,
        "section_e": sec_e,
        "section_f": sec_f,
        "section_g": sec_g,
    }
    results["verdicts"] = build_verdicts(results)

    res_json = out_dir / "phase1b_results.json"
    res_json.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    sec_a_json = out_dir / "section_a_soundness.json"
    sec_a_json.write_text(json.dumps(sec_a, indent=2, default=str), encoding="utf-8")
    _write_turbo_csv(sec_g["grid"], out_dir / "section_g_turbo_risk.csv")
    _write_signals_csv(sec_e, out_dir / "section_e_signals.csv")
    report_md = out_dir / "REPORT.md"
    report_md.write_text(render_report_md(results), encoding="utf-8")

    print(
        f"[Phase 1B] Wrote:\n  - {report_md}\n  - {sec_a_json}\n  - {res_json}\n"
        f"  - {out_dir / 'section_e_signals.csv'}\n  - {out_dir / 'section_g_turbo_risk.csv'}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 1B read-only empirical evidence runner")
    parser.add_argument("--db", default=None, help="Path to SQLite aviator_data.db (opened read-only)")
    parser.add_argument("--jsonl", default=None, help="Path to all_rounds.jsonl (opened read-only)")
    parser.add_argument("--out-dir", default=str(Path(__file__).resolve().parent / "output"), help="Output directory")
    parser.add_argument("--seed", type=int, default=20261222, help="Fixed random seed")
    parser.add_argument("--skip-patterns", action="store_true", help="Skip 18-pattern x 3-series x 3-k scan")
    parser.add_argument("--self-check-synthetic", action="store_true", help="Run end-to-end check on synthetic data")
    parser.add_argument("--synthetic-n", type=int, default=4000, help="Rounds count for --self-check-synthetic")
    args = parser.parse_args()
    return run_pipeline(args)


if __name__ == "__main__":
    raise SystemExit(main())
