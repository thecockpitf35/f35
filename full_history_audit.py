# -*- coding: utf-8 -*-
"""
Full-History Read-Only Reconciliation & Integrity Auditor (Issue #21).
======================================================================
Audits JSONL or SQLite round history files in read-only mode without
fabricating missing rounds, silently reordering observations, or dropping
parse failures.

Reports:
  - file SHA-256 checksum and byte size
  - total rows read, valid rows, parse failures, invalid multiplier rows
  - duplicate round IDs / exact event duplicates
  - round ID ordering checks (reversals/rewinds) and integer sequence gaps
  - timestamp monotonicity issues (when present)
  - quarantine list (bounded sample + full count)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
from typing import Any, Dict, List, Optional, Tuple


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_multiplier(obj: Dict[str, Any]) -> Optional[float]:
    for key in ("crash_multiplier", "crash_point", "crash", "multiplier"):
        if key in obj and obj[key] is not None:
            try:
                return float(obj[key])
            except (TypeError, ValueError):
                return None
    return None


def _extract_round_id(obj: Dict[str, Any]) -> Optional[int]:
    for key in ("round_number", "round_id", "round_no"):
        if key in obj and obj[key] is not None:
            try:
                return int(obj[key])
            except (TypeError, ValueError):
                return None
    return None


def _audit_records(records: List[Tuple[int, Optional[int], Optional[str], Optional[float], Optional[str]]], quarantine_cap: int = 50) -> Dict[str, Any]:
    valid_count = 0
    invalid_mult = 0
    missing_id = 0
    duplicate_ids = 0
    duplicate_exact = 0
    order_rewinds = 0
    gaps: List[Dict[str, int]] = []
    total_gap_missing = 0
    timestamp_rewinds = 0
    quarantine: List[Dict[str, Any]] = []

    seen_ids = set()
    seen_exact = set()
    prev_id: Optional[int] = None
    prev_ts: Optional[str] = None
    min_id: Optional[int] = None
    max_id: Optional[int] = None

    def _q(item: Dict[str, Any]) -> None:
        if len(quarantine) < quarantine_cap:
            quarantine.append(item)

    for line_no, rid, ts, mult, err in records:
        if err is not None:
            _q({"line": line_no, "reason": err, "round_id": rid})
            continue
        if mult is None or mult < 1.0:
            invalid_mult += 1
            _q({"line": line_no, "reason": "invalid_multiplier", "round_id": rid, "value": mult})
            continue
        if rid is None:
            missing_id += 1
        else:
            min_id = rid if min_id is None else min(min_id, rid)
            max_id = rid if max_id is None else max(max_id, rid)
            exact_key = (rid, ts, mult)
            if exact_key in seen_exact:
                duplicate_exact += 1
                _q({"line": line_no, "reason": "exact_duplicate", "round_id": rid})
                continue
            seen_exact.add(exact_key)
            if rid in seen_ids:
                duplicate_ids += 1
                _q({"line": line_no, "reason": "duplicate_round_id_conflict", "round_id": rid, "value": mult})
                continue
            seen_ids.add(rid)
            if prev_id is not None:
                if rid < prev_id:
                    order_rewinds += 1
                    _q({"line": line_no, "reason": "round_id_rewind", "prev_id": prev_id, "round_id": rid})
                elif rid > prev_id + 1:
                    miss = rid - prev_id - 1
                    total_gap_missing += miss
                    if len(gaps) < 50:
                        gaps.append({"after_id": prev_id, "next_id": rid, "missing_count": miss})
            prev_id = rid

        if ts is not None and prev_ts is not None and ts < prev_ts:
            timestamp_rewinds += 1
        if ts is not None:
            prev_ts = ts
        valid_count += 1

    return {
        "valid_unique_rows": valid_count,
        "invalid_multiplier_rows": invalid_mult,
        "missing_round_id_rows": missing_id,
        "duplicate_exact_rows": duplicate_exact,
        "duplicate_round_id_conflicts": duplicate_ids,
        "round_id_order_rewinds": order_rewinds,
        "timestamp_rewinds": timestamp_rewinds,
        "round_id_min": min_id,
        "round_id_max": max_id,
        "gap_segments_count": len(gaps),
        "total_missing_ids_in_gaps": total_gap_missing,
        "gap_segments_sample": gaps,
        "quarantine_sample": quarantine,
    }


def audit_history_file(path: str, *, quarantine_cap: int = 50) -> Dict[str, Any]:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"History file not found: {path}")

    checksum = _sha256_file(path)
    size_bytes = os.path.getsize(path)
    records: List[Tuple[int, Optional[int], Optional[str], Optional[float], Optional[str]]] = []
    parse_errors = 0
    total_rows = 0

    origin_counts: Dict[str, int] = {}
    recovered_rows = 0

    def _note_origin(obj: Dict[str, Any]) -> None:
        nonlocal recovered_rows
        explicit = str(obj.get("round_origin") or "").strip().upper()
        src = str(obj.get("crash_detected_source") or obj.get("source") or "").strip()
        is_catchup = bool(obj.get("is_catchup") or src.startswith("history_strip_catchup"))
        is_startup = bool(src in ("startup_salvage", "history_strip_startup", "startup_container") or explicit == "RECOVERED_STARTUP")
        is_salvage = bool(obj.get("reconciled_gap") or src in ("recovery_salvage", "dom_salvage", "reconciled_interior", "reconciled_tail") or src.startswith("reconciled"))
        has_tel = any(obj.get(k) not in (None, "") for k in ("player_count_peak", "player_count_final", "total_bets_placed", "bets_won", "bets_lost"))
        if is_startup:
            origin = "RECOVERED_STARTUP"
        elif is_catchup or explicit == "RECOVERED_CATCHUP":
            origin = "RECOVERED_CATCHUP"
        elif is_salvage or explicit == "RECOVERED_SALVAGE":
            origin = "RECOVERED_SALVAGE"
        elif explicit:
            origin = explicit
        elif not has_tel:
            origin = "RECOVERED_MULT_ONLY"
        elif not src or src == "legacy_unknown":
            origin = "LEGACY_UNVERIFIED"
        else:
            origin = "LIVE_VERIFIED"
        origin_counts[origin] = origin_counts.get(origin, 0) + 1
        if origin.startswith("RECOVERED_") or obj.get("is_recovered"):
            recovered_rows += 1

    if path.endswith((".db", ".sqlite", ".sqlite3")):
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            cur = con.cursor()
            cols = [c[1] for c in cur.execute("PRAGMA table_info(rounds);").fetchall()]
            if not cols:
                raise ValueError(f"SQLite file '{path}' has no 'rounds' table.")
            id_col = "round_number" if "round_number" in cols else ("round_id" if "round_id" in cols else None)
            ts_col = "timestamp" if "timestamp" in cols else None
            mult_col = "crash_multiplier" if "crash_multiplier" in cols else ("crash" if "crash" in cols else None)
            if mult_col is None:
                raise ValueError(f"SQLite 'rounds' table missing multiplier column (cols={cols}).")
            for idx, row in enumerate(cur.execute("SELECT * FROM rounds ORDER BY rowid ASC;"), 1):
                total_rows += 1
                obj = dict(row)
                rid = int(obj[id_col]) if (id_col and obj.get(id_col) is not None) else None
                ts = str(obj[ts_col]) if (ts_col and obj.get(ts_col) is not None) else None
                mult = float(obj[mult_col]) if obj.get(mult_col) is not None else None
                _note_origin(obj)
                records.append((idx, rid, ts, mult, None))
        finally:
            con.close()
    else:
        with open(path, "r", encoding="utf-8-sig") as f:
            for line_no, raw in enumerate(f, 1):
                line = raw.strip()
                if not line:
                    continue
                total_rows += 1
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    parse_errors += 1
                    records.append((line_no, None, None, None, "json_parse_error"))
                    continue
                if not isinstance(obj, dict):
                    parse_errors += 1
                    records.append((line_no, None, None, None, "non_object_row"))
                    continue
                rid = _extract_round_id(obj)
                ts = str(obj["timestamp"]) if obj.get("timestamp") is not None else None
                mult = _extract_multiplier(obj)
                _note_origin(obj)
                records.append((line_no, rid, ts, mult, None))

    stats = _audit_records(records, quarantine_cap=quarantine_cap)
    return {
        "source_path": os.path.abspath(path),
        "size_bytes": size_bytes,
        "sha256": checksum,
        "read_only": True,
        "reordered": False,
        "fabricated_missing_rounds": False,
        "total_rows_read": total_rows,
        "parse_errors": parse_errors,
        "recovered_rows": recovered_rows,
        "origin_counts": origin_counts,
        **stats,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only full-history reconciliation auditor")
    parser.add_argument("--input", required=True, help="Path to JSONL or SQLite history file")
    parser.add_argument("--output", default=None, help="Optional JSON output report path")
    args = parser.parse_args()

    report = audit_history_file(args.input)
    text = json.dumps(report, indent=2)
    if args.output:
        os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
