#!/usr/bin/env python3
"""
clean_rounds_log.py — Unified, safe auditor and cleaner for both:
  1) all_rounds.jsonl (default dry-run, --write to separate files, or --apply for
     race-checked backup + atomic in-place replace; unreadable rows stay isolated).
  2) SQLite aviator_data.db rounds table (--clean-db dry-run, --apply-db for safe
     backup + atomic BEGIN IMMEDIATE cleanup + quarantine + audit, optional
     --sync-mirror to atomically regenerate all_rounds.jsonl for exact parity).

Never fabricates fake rounds or multipliers to fill missing data.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db_manager  # noqa: E402


def _print_gaps_and_missing(report: dict) -> None:
    missing = report.get("missing_field_counts") or {}
    if missing:
        print(f"Missing fields:   {json.dumps(missing, sort_keys=True)}")
    gaps = report.get("sequence_gaps") or []
    print(f"Sequence gaps:    {len(gaps)} (reported only; no fake rounds fabricated)")
    for g in gaps[:10]:
        dt_str = f", dt={g['time_delta_seconds']}s" if g.get("time_delta_seconds") is not None else ""
        print(
            f"  gap #{g['prev_round_number']} -> #{g['next_round_number']} "
            f"(missing={g['missing_count']}{dt_str})"
        )
    if len(gaps) > 10:
        print(f"  ... and {len(gaps) - 10} more gap(s)")


def _run_db_cleanup(args: argparse.Namespace, window_sec: float) -> int:
    if args.db_path:
        os.environ["F35_DISABLE_AUTO_REBUILD"] = "1"
        db_file = os.path.abspath(args.db_path)
        if not os.path.isfile(db_file):
            print(f"ERROR: Database file not found: {db_file}", file=sys.stderr)
            return 1
        db_manager.set_db_path(db_file, initialize=True)

    apply_db = bool(args.apply_db)
    mirror_path = os.path.abspath(args.input) if args.sync_mirror else None
    backup_dir = os.path.abspath(args.backup_dir) if args.backup_dir else None

    if args.sync_mirror and not apply_db:
        print("NOTE: --sync-mirror only writes when --apply-db is passed (dry-run leaves files untouched).")

    report = db_manager.clean_database_rounds(
        dry_run=not apply_db,
        window_sec=window_sec,
        mult_tol=args.mult_tol,
        reindex=bool(args.reindex),
        mirror_jsonl_path=mirror_path if apply_db else None,
        backup_dir=backup_dir,
    )

    print("=== SQLite Database Rounds Integrity Audit ===")
    print(f"Database:         {report['db_path']}")
    print(f"Mode:             {'APPLY-DB (backup + atomic write)' if apply_db else 'DRY-RUN (no mutations)'}")
    print(f"Window (sec):     {report['window_sec']}")
    print(f"Mult tolerance:   {report['mult_tol']}")
    print(f"Reindex:          {report['reindexed']}")
    print(f"Total rows:       {report['total_rows']}")
    print(f"Kept rounds:      {report['kept_count']}")
    print(f"Recovered rounds: {report.get('recovered_count', 0)}")
    print(f"Origin breakdown: {json.dumps(report.get('origin_counts', {}), sort_keys=True)}")
    print(f"Removed rows:     {report['removed_count']}")
    print(f"Harmonized rows:  {report['harmonized_count']}")
    print(f"By reason:        {json.dumps(report['removed_by_reason'], sort_keys=True)}")
    print(f"Top writer pairs: {json.dumps(report['top_writer_pairs'], sort_keys=True)}")
    _print_gaps_and_missing(report)
    if report.get("holder_reconciled"):
        print(f"Holder verified:  {json.dumps(report['holder_reconciled'], sort_keys=True)}")

    if apply_db:
        if report.get("backup_path"):
            print(f"\nSQLite backup:    {report['backup_path']}")
        if mirror_path:
            print(f"Mirror JSONL:     {mirror_path} (synced={report['mirror_synced']})")
            status = db_manager.get_integrity_status(mirror_path)
            print(
                f"Parity status:    {status['parity_status']} "
                f"(db={status['canonical_rounds']}, jsonl={status['jsonl_count']})"
            )
    else:
        print("\nRe-run with --clean-db --apply-db (and optionally --sync-mirror) to apply safely.")
    return 0


def _run_jsonl_cleanup(args: argparse.Namespace, window_sec: float) -> int:
    input_path = os.path.abspath(args.input)
    if not os.path.isfile(input_path):
        print(f"ERROR: Input file not found: {input_path}", file=sys.stderr)
        return 1

    if args.write and args.apply:
        print("ERROR: Choose either --write (separate output) or --apply (in-place with backup), not both.", file=sys.stderr)
        return 2

    out_path = os.path.abspath(args.output) if args.output else f"{input_path}.cleaned.jsonl"
    rem_path = os.path.abspath(args.removed) if args.removed else f"{input_path}.removed.jsonl"
    unr_path = os.path.abspath(args.unreadable) if args.unreadable else f"{input_path}.unreadable.jsonl"

    if args.write and (out_path == input_path or rem_path == input_path or unr_path == input_path):
        print(
            "ERROR: Refusing to overwrite the original input file in --write mode. "
            "Use distinct paths or pass --apply for backup + atomic replace.",
            file=sys.stderr,
        )
        return 2

    if args.apply and (rem_path == input_path or unr_path == input_path):
        print("ERROR: --removed and --unreadable paths must differ from --input.", file=sys.stderr)
        return 2

    do_write = bool(args.write or args.apply)
    report = db_manager.audit_and_clean_jsonl(
        input_path=input_path,
        output_path=out_path if args.write else None,
        removed_path=rem_path if do_write else None,
        unreadable_path=unr_path if do_write else None,
        window_sec=window_sec,
        mult_tol=args.mult_tol,
        dry_run=not do_write,
        apply_in_place=bool(args.apply),
        harmonize=True,
        reindex=bool(args.reindex),
    )

    mode_label = (
        "APPLY (backup + atomic in-place replace)"
        if args.apply
        else ("WRITE (separate cleaned files)" if args.write else "DRY-RUN (no files written)")
    )
    print("=== Round Log Integrity Audit ===")
    print(f"Input:            {report['input_path']}")
    print(f"Mode:             {mode_label}")
    print(f"Window (sec):     {report['window_sec']}")
    print(f"Mult tolerance:   {report['mult_tol']}")
    print(f"Reindex:          {report['reindexed']}")
    print(f"Total lines:      {report['total_lines']}")
    print(f"Kept rounds:      {report['kept_count']}")
    print(f"Recovered rounds: {report.get('recovered_count', 0)}")
    print(f"Origin breakdown: {json.dumps(report.get('origin_counts', {}), sort_keys=True)}")
    print(f"Removed entries:  {report['removed_count']}")
    print(f"Unreadable rows:  {report['unreadable_count']}")
    print(f"Malformed lines:  {report['malformed_count']}")
    print(f"By reason:        {json.dumps(report['removed_by_reason'], sort_keys=True)}")
    print(f"Top writer pairs: {json.dumps(report['top_writer_pairs'], sort_keys=True)}")
    _print_gaps_and_missing(report)

    if args.compare_windows and not do_write:
        print("\n=== Window Sensitivity Comparison (dry-run) ===")
        for raw_w in str(args.compare_windows).split(","):
            raw_w = raw_w.strip()
            if not raw_w:
                continue
            try:
                w = float(raw_w)
            except ValueError:
                continue
            cmp_rep = db_manager.audit_and_clean_jsonl(
                input_path=input_path,
                window_sec=w,
                mult_tol=args.mult_tol,
                dry_run=True,
            )
            print(
                f"  window={w:5.1f}s -> kept={cmp_rep['kept_count']} removed={cmp_rep['removed_count']} "
                f"near_dup={cmp_rep['removed_by_reason'].get('near_duplicate_same_mult', 0)}"
            )

    if args.apply:
        print(f"\nBackup saved:     {report['backup_path']}")
        print(f"Replaced atomically: {report['output_path']}")
        print(f"Removed report:   {report['removed_path']}")
        if report.get("unreadable_path"):
            print(f"Unreadable report:{report['unreadable_path']} (kept out of cleaned log)")
    elif args.write:
        print(f"\nCleaned output:   {report['output_path']}")
        print(f"Removed report:   {report['removed_path']}")
        if report.get("unreadable_path"):
            print(f"Unreadable report:{report['unreadable_path']} (kept out of cleaned log)")
        print("Original input file was NOT modified.")
    else:
        print("\nRe-run with --write (separate files) or --apply (backup + atomic replace).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Audit and safely clean duplicate/corrupt entries in all_rounds.jsonl "
            "or directly inside the authoritative SQLite rounds table."
        )
    )
    parser.add_argument(
        "--input",
        default=str(ROOT / "round_data" / "all_rounds.jsonl"),
        help="Path to source all_rounds.jsonl (also used as mirror target for --sync-mirror)",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Path for cleaned JSONL output (default: <input>.cleaned.jsonl when --write is set)",
    )
    parser.add_argument(
        "--removed",
        default="",
        help="Path for quarantined/removed JSONL report (default: <input>.removed.jsonl)",
    )
    parser.add_argument(
        "--unreadable",
        default="",
        help="Path for isolated malformed/invalid JSONL lines (default: <input>.unreadable.jsonl)",
    )
    parser.add_argument(
        "--window",
        "--time-window",
        dest="window",
        type=float,
        default=None,
        help="Near-duplicate window in seconds for legacy writers without distinct IDs (default: 20.0 JSONL, 3.5 DB)",
    )
    parser.add_argument(
        "--mult-tol",
        type=float,
        default=0.005,
        help="Multiplier tolerance for near-duplicate matching (default: 0.005)",
    )
    parser.add_argument(
        "--compare-windows",
        default="10,20,30",
        help="Comma-separated sensitivity windows to compare in JSONL dry-run output (default: 10,20,30)",
    )
    parser.add_argument(
        "--reindex",
        action="store_true",
        help="Renumber kept rounds sequentially 1..N (stores original_round_number in JSONL; off by default to preserve FK links)",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="JSONL mode: write separate .cleaned/.removed/.unreadable files (original input untouched).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="JSONL mode: verify file unchanged, create timestamped backup, and atomically replace input in-place.",
    )
    parser.add_argument(
        "--clean-db",
        action="store_true",
        help="Inspect and clean leaked rows directly inside the SQLite rounds table (dry-run unless --apply-db).",
    )
    parser.add_argument(
        "--db-path",
        default="",
        help="Optional override path to SQLite database file (for --clean-db).",
    )
    parser.add_argument(
        "--apply-db",
        action="store_true",
        help="SQLite mode: take consistent conn.backup(), quarantine removed rows, harmonize, and commit atomically.",
    )
    parser.add_argument(
        "--sync-mirror",
        action="store_true",
        help="SQLite mode with --apply-db: atomically regenerate --input JSONL from cleaned SQLite rounds.",
    )
    parser.add_argument(
        "--backup-dir",
        default="",
        help="Optional directory for SQLite backup created by --apply-db.",
    )
    parser.add_argument(
        "--reconcile-recovered",
        action="store_true",
        help="Verify pending entries in the recovered_rounds holder against canonical rounds by ID/time without modifying rounds.",
    )
    args = parser.parse_args()

    if args.reconcile_recovered:
        if args.db_path:
            os.environ["F35_DISABLE_AUTO_REBUILD"] = "1"
            db_file = os.path.abspath(args.db_path)
            if not os.path.isfile(db_file):
                print(f"ERROR: Database file not found: {db_file}", file=sys.stderr)
                return 1
            db_manager.set_db_path(db_file, initialize=True)
        w = float(args.window) if args.window is not None else 20.0
        stats = db_manager.reconcile_recovered_holder(window_sec=w, mult_tol=args.mult_tol)
        status = db_manager.get_integrity_status(os.path.abspath(args.input))
        print("=== Recovered Rounds Holder Verification ===")
        print(f"Window (sec):     {w}")
        print(f"Results:          {json.dumps(stats, sort_keys=True)}")
        print(f"Holder totals:    total={status['recovered_holder_total']} pending={status['recovered_holder_pending']} verified={status['recovered_holder_verified']}")
        print(f"By status:        {json.dumps(status['recovered_holder_by_status'], sort_keys=True)}")
        return 0

    db_mode = bool(args.clean_db or args.apply_db)
    window_sec = float(args.window) if args.window is not None else (3.5 if db_mode else 20.0)

    if db_mode:
        return _run_db_cleanup(args, window_sec)
    return _run_jsonl_cleanup(args, window_sec)


if __name__ == "__main__":
    raise SystemExit(main())
