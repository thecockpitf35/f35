#!/usr/bin/env python3
"""
clean_rounds_log.py — Safe non-destructive auditor and cleaner for all_rounds.jsonl.

Default mode is DRY-RUN (prints report, writes nothing unless --write is passed).
Never deletes or overwrites the original input file.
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


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audit and optionally clean duplicate/corrupt entries in all_rounds.jsonl (non-destructive)."
    )
    parser.add_argument(
        "--input",
        default=str(ROOT / "round_data" / "all_rounds.jsonl"),
        help="Path to source all_rounds.jsonl",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Path for cleaned JSONL output (default: <input>.cleaned.jsonl when --write is set)",
    )
    parser.add_argument(
        "--removed",
        default="",
        help="Path for quarantined/removed JSONL report (default: <input>.removed.jsonl when --write is set)",
    )
    parser.add_argument(
        "--window",
        type=float,
        default=20.0,
        help="Near-duplicate window in seconds for legacy writers without distinct server/strip IDs (default: 20)",
    )
    parser.add_argument(
        "--compare-windows",
        default="10,20,30",
        help="Comma-separated sensitivity windows to compare in dry-run output (default: 10,20,30)",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Write cleaned and removed JSONL files (original input is never modified).",
    )
    args = parser.parse_args()

    input_path = os.path.abspath(args.input)
    if not os.path.isfile(input_path):
        print(f"ERROR: Input file not found: {input_path}", file=sys.stderr)
        return 1

    out_path = os.path.abspath(args.output) if args.output else f"{input_path}.cleaned.jsonl"
    rem_path = os.path.abspath(args.removed) if args.removed else f"{input_path}.removed.jsonl"

    if args.write and (out_path == input_path or rem_path == input_path):
        print("ERROR: Refusing to overwrite the original input file. Choose distinct --output / --removed paths.", file=sys.stderr)
        return 2

    report = db_manager.audit_and_clean_jsonl(
        input_path=input_path,
        output_path=out_path if args.write else None,
        removed_path=rem_path if args.write else None,
        window_sec=args.window,
        dry_run=not args.write,
    )

    print("=== Round Log Integrity Audit ===")
    print(f"Input:            {report['input_path']}")
    print(f"Mode:             {'WRITE' if args.write else 'DRY-RUN (no files written)'}")
    print(f"Window (sec):     {report['window_sec']}")
    print(f"Total lines:      {report['total_lines']}")
    print(f"Kept rounds:      {report['kept_count']}")
    print(f"Removed entries:  {report['removed_count']}")
    print(f"Malformed lines:  {report['malformed_count']}")
    print(f"By reason:        {json.dumps(report['removed_by_reason'], sort_keys=True)}")
    print(f"Top writer pairs: {json.dumps(report['top_writer_pairs'], sort_keys=True)}")

    if args.compare_windows:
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
                dry_run=True,
            )
            print(
                f"  window={w:5.1f}s -> kept={cmp_rep['kept_count']} removed={cmp_rep['removed_count']} "
                f"near_dup={cmp_rep['removed_by_reason'].get('near_duplicate_same_mult', 0)}"
            )

    if args.write:
        print(f"\nCleaned output:   {report['output_path']}")
        print(f"Removed report:   {report['removed_path']}")
        print("Original input file was NOT modified.")
    else:
        print("\nRe-run with --write to produce cleaned and removed JSONL files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
