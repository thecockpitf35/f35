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
    apply_global_multiplicity,
    build_verdicts,
    render_report_md,
    run_parity_checks,
    run_section_b,
    run_section_c,
    run_section_d,
    run_section_e,
    run_section_f,
    run_section_g,
)
from research.phase1b.data_loader import (
    audit_raw_rows,
    compare_available_sources,
    filter_rounds_live_only,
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
        "n_windows", "n_truncated_at_segment_end", "empirical_bust_count", "empirical_bust_rate",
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
                "n_truncated_at_segment_end": row.get("n_truncated_at_segment_end", 0),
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
        "split", "section", "target_mult", "name", "n", "hits", "hit_rate", "baseline_p", "breakeven",
        "diff_vs_baseline", "diff_vs_breakeven", "wilson_95_lo", "wilson_95_hi",
        "family_size_used", "corr_wilson_lo", "corr_wilson_hi", "mde_corr_80pct", "p_vs_baseline",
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
    repo_root = Path(args.repo_root).resolve() if getattr(args, "repo_root", None) else _REPO_ROOT

    if args.self_check_synthetic:
        synth = generate_memoryless_rounds(args.synthetic_n, seed=seed, p_ge_2=0.485)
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
            for r in synth
        ]
        all_rounds, sec_a = audit_raw_rows(raw_like, meta={"source_type": "SYNTHETIC_MEMORYLESS_SELF_CHECK"})
        data_label = "SYNTHETIC_SELF_CHECK"
    else:
        db_path = Path(args.db).resolve() if args.db else None
        jsonl_path = Path(args.jsonl).resolve() if args.jsonl else None
        if db_path is None and jsonl_path is None:
            cmp = compare_available_sources(repo_root)
            if cmp.get("counts_differ") and not getattr(args, "allow_source_mismatch", False):
                sq_info = cmp.get("sqlite") or {}
                jl_info = cmp.get("jsonl") or {}
                print(
                    "ERROR: Both SQLite DB and JSONL exist with DIFFERENT row counts:\n"
                    f"  - sqlite: {sq_info.get('path')} (row_count={sq_info.get('row_count')})\n"
                    f"  - jsonl : {jl_info.get('path')} (line_count={jl_info.get('line_count')})\n"
                    f"  - recommended_primary (larger): {cmp.get('recommended_primary')}\n"
                    "Stop and choose explicitly by passing --db <path> or --jsonl <path> "
                    "(or pass --allow-source-mismatch to auto-select recommended_primary).",
                    file=sys.stderr,
                )
                return 4
            rec = cmp.get("recommended_primary")
            if rec == "sqlite" and cmp.get("sqlite") and cmp["sqlite"].get("path"):
                db_path = Path(cmp["sqlite"]["path"]).resolve()
            elif rec == "jsonl" and cmp.get("jsonl") and cmp["jsonl"].get("path"):
                jsonl_path = Path(cmp["jsonl"]["path"]).resolve()
        if db_path is None and jsonl_path is None:
            print(
                "ERROR: No round database found (checked aviator_data.db, round_data/all_rounds.jsonl, "
                "F35_DB_PATH, F35_ROUNDS_FILE). Pass --db <path> or --jsonl <path>, "
                "or pass --self-check-synthetic strictly to verify pipeline wiring.",
                file=sys.stderr,
            )
            return 2
        all_rounds, sec_a = load_and_audit_rounds(db_path=db_path, jsonl_path=jsonl_path, repo_root=repo_root)
        data_label = "REAL_DATA"

    # Non-LIVE policy (Item 11): Primary = LIVE-only (+ UNSPECIFIED); sensitivity = all valid rows.
    n_non_live = int(sec_a.get("flagged_non_live_retained", 0))
    if n_non_live > 0:
        rounds = filter_rounds_live_only(all_rounds)
        non_live_policy = "LIVE_only_primary_all_rows_sensitivity"
    else:
        rounds = all_rounds
        non_live_policy = "LIVE_only_primary_no_non_live_rows_present"

    n = len(rounds)
    split_idx = int(0.70 * n)
    base_by_t = {T: sum(1 for r in rounds if r.crash >= T) / max(1, n) for T in TARGETS}

    print(
        f"[Phase 1B] Mode={data_label} | AllValid={len(all_rounds):,} | NonLive={n_non_live:,} | "
        f"PrimaryRetained={n:,} | Split=70/30 ({split_idx:,}/{n - split_idx:,}) | Seed={seed}"
    )

    parity = run_parity_checks(rounds)
    print(f"[Phase 1B] Parity checks all_ok={parity['all_ok']} (checked={parity['mirror_classifier_checked_rounds']:,}/{len(rounds):,}).")
    if not parity["all_ok"]:
        print(f"ERROR: Production parity check FAILED — aborting run: {json.dumps(parity, indent=2)}", file=sys.stderr)
        return 3

    sec_b = run_section_b(rounds)
    print("[Phase 1B] Section B complete.")
    sec_c = run_section_c(rounds, split_idx, base_by_t)
    print("[Phase 1B] Section C complete.")
    sec_d = run_section_d(rounds)
    print("[Phase 1B] Section D complete.")
    sec_e = run_section_e(rounds, split_idx, base_by_t, include_patterns=not args.skip_patterns)
    global_mult = apply_global_multiplicity(sec_c, sec_e, alpha=0.05)
    print(
        f"[Phase 1B] Section C+E global multiplicity complete "
        f"(M_global={global_mult['m_global']}, total_passed={global_mult['total_passed']}, "
        f"total_abstain={global_mult['total_abstain']}, patterns_tested={sec_e['meta']['patterns_tested']})."
    )
    sec_f = run_section_f(rounds, seed=seed, include_patterns=not args.skip_patterns)
    print("[Phase 1B] Section F complete.")
    sec_g = run_section_g(rounds, base_by_t, base_stake=100.0, w_cap=5)
    print(f"[Phase 1B] Section G complete ({sec_g['total_cells']} cells).")

    non_live_sensitivity = None
    if n_non_live > 0:
        all_n = len(all_rounds)
        all_split = int(0.70 * all_n)
        all_base = {T: sum(1 for r in all_rounds if r.crash >= T) / max(1, all_n) for T in TARGETS}
        all_b = run_section_b(all_rounds)
        all_c = run_section_c(all_rounds, all_split, all_base)
        all_e = run_section_e(all_rounds, all_split, all_base, include_patterns=not args.skip_patterns)
        all_gm = apply_global_multiplicity(all_c, all_e, alpha=0.05)
        sig_sub_all = [s["name"] for s in all_b["memoryless_subtests"] if s["significant_0_01"]]
        non_live_sensitivity = {
            "n_all_valid": all_n,
            "n_non_live_included": n_non_live,
            "n_live_only_primary": n,
            "p_ge_2_live_only": round(base_by_t[2.0], 6),
            "p_ge_2_all_rows": round(all_base[2.0], 6),
            "diff_p_ge_2_all_minus_live": round(all_base[2.0] - base_by_t[2.0], 6),
            "memoryless_sig_subtests_all_rows": sig_sub_all,
            "m_global_all_rows": all_gm["m_global"],
            "total_passed_all_rows": all_gm["total_passed"],
            "total_abstain_all_rows": all_gm["total_abstain"],
        }
        print(f"[Phase 1B] Non-LIVE sensitivity complete (all-rows passed={all_gm['total_passed']}, abstain={all_gm['total_abstain']}).")

    results: Dict[str, Any] = {
        "run_meta": {
            "data_label": data_label,
            "seed": seed,
            "non_live_policy": non_live_policy,
            "n_all_valid": len(all_rounds),
            "n_non_live": n_non_live,
            "n_retained": n,
            "split_idx": split_idx,
            "split_rule": "70% discovery / 30% single-shot holdout (time-ordered)",
            "primary_pass_rule": "full-family global BH q<0.05 (positive) AND Bonferroni-Wilson LCB > 1/T across ALL 6 targets and Sections C+E",
            "sensitivity_only_rule": "discovery shortlist (n>=30, raw p<0.05 on discovery 70%)",
        },
        "parity_checks": parity,
        "global_multiplicity": global_mult,
        "non_live_sensitivity": non_live_sensitivity,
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
    parser.add_argument("--repo-root", default=None, help="Override repo root for source discovery/comparison")
    parser.add_argument("--allow-source-mismatch", action="store_true", help="Proceed using recommended_primary when DB and JSONL counts differ")
    parser.add_argument("--out-dir", default=str(Path(__file__).resolve().parent / "output"), help="Output directory")
    parser.add_argument("--seed", type=int, default=20261222, help="Fixed random seed")
    parser.add_argument("--skip-patterns", action="store_true", help="Skip 18-pattern x 3-series x 3-k scan")
    parser.add_argument("--self-check-synthetic", action="store_true", help="Run end-to-end check on synthetic data")
    parser.add_argument("--synthetic-n", type=int, default=4000, help="Rounds count for --self-check-synthetic")
    args = parser.parse_args()
    return run_pipeline(args)


if __name__ == "__main__":
    raise SystemExit(main())
