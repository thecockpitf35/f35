# -*- coding: utf-8 -*-
"""
Local SQLite Database Manager & Authoritative Data Center for TheCockpit_f35.

Serves as the single source of truth for canonical round history, deduplication,
quarantine audit trails, strip-anchor state, predictions, bets, and session metrics.
Features:
  - WAL mode with thread-local cached connections and BEGIN IMMEDIATE single-writer transactions.
  - Strict multiplier validation and layered deduplication:
      server_round_id -> strip_event_id -> round_event_id -> legacy near-duplicate guard.
  - Authoritative monotonic round_number assignment inside the write transaction.
  - Persistent round_quarantine, ingest_state, and round_integrity_audit tables.
  - Post-commit atomic JSONL mirror (flush + fsync) so JSONL is strictly a downstream mirror.
  - Non-destructive JSONL auditor/cleaner and parity checker (SQLite vs JSONL).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from round_integrity import normalize_utc_dt
from runtime_paths import PROJECT_ROOT, resolve_path, rounds_path

logger = logging.getLogger("db_manager")
_configured_db_path = os.environ.get("F35_DB_PATH", "").strip()
_DB_PATH = str(resolve_path(_configured_db_path)) if _configured_db_path else str(PROJECT_ROOT / "aviator_data.db")
DB_PATH = _DB_PATH
_db_lock = threading.RLock()
_jsonl_mirror_lock = threading.Lock()
_local = threading.local()
_round_insert_counter = 0
_rebuild_guard = threading.Lock()
_rebuild_thread = None

MIN_VALID_MULT = 1.0
MAX_VALID_MULT = 1_000_000.0
_LEGACY_DUPE_PRONE_SOURCES = frozenset({
    "dom_observer",
    "dom_salvage",
    "dom_poll_watchdog",
    "ws_crash_fastpath",
    "reconciled_interior",
    "reconciled_tail",
    "recovery_salvage",
    "WS",
    "unknown",
    "",
})


def _utc_now_str() -> str:
    """UTC timestamp matching SQLite datetime('now', ...) format ('YYYY-MM-DD HH:MM:SS')."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _reset_thread_conn() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _local.conn = None
        _local.db_path = None


def set_db_path(new_path: str, *, initialize: bool = True) -> str:
    """Re-point the database manager to a new SQLite file (useful for tests/isolation)."""
    global _DB_PATH, DB_PATH, _round_insert_counter
    with _db_lock:
        _reset_thread_conn()
        _DB_PATH = str(new_path)
        DB_PATH = _DB_PATH
        _round_insert_counter = 0
        if initialize:
            init_db()
        return _DB_PATH


def get_db_path() -> str:
    """Returns the database file path."""
    return _DB_PATH


def _validate_multiplier(raw: Any) -> Tuple[bool, Optional[float], str]:
    """Strictly validate a crash multiplier (finite float in [1.0, 1_000_000.0])."""
    if raw is None or isinstance(raw, bool):
        return False, None, "missing_multiplier"
    try:
        if isinstance(raw, str):
            cleaned = raw.lower().replace("x", "").replace(",", "").strip()
            if not cleaned:
                return False, None, "empty_multiplier"
            val = float(cleaned)
        else:
            val = float(raw)
    except (TypeError, ValueError):
        return False, None, "non_numeric_multiplier"
    if not math.isfinite(val):
        return False, None, "non_finite_multiplier"
    if val < MIN_VALID_MULT:
        return False, None, "multiplier_below_1"
    if val > MAX_VALID_MULT:
        return False, None, "multiplier_above_max"
    return True, val, ""


def _extract_mult_raw(rec: Dict[str, Any]) -> Any:
    mult = rec.get("crash_multiplier")
    if mult is None:
        mult = rec.get("multiplier")
    if mult is None:
        mult = rec.get("crash")
    return mult


def _extract_source(rec: Dict[str, Any], default: str = "WS") -> str:
    return str(rec.get("crash_detected_source") or rec.get("source") or default).strip()


def _extract_record_dt(rec: Dict[str, Any]) -> Optional[datetime]:
    return normalize_utc_dt(rec.get("round_end_time") or rec.get("timestamp"))


def _is_strip_authoritative_source(src: str) -> bool:
    s = str(src or "").strip().lower()
    return s.startswith("history_strip")


def _safe_int_or_none(val: Any) -> Optional[int]:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _safe_float_or_none(val: Any) -> Optional[float]:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _append_jsonl_mirror(path: str, record: Dict[str, Any]) -> Tuple[bool, str]:
    """Atomically append a single accepted canonical record to the downstream JSONL mirror."""
    if not path:
        return False, "no_mirror_path"
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with _jsonl_mirror_lock:
        try:
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            return True, ""
        except Exception as e:
            return False, str(e)


def _set_state_unlocked(c: sqlite3.Cursor, key: str, value: Any) -> None:
    val_str = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    c.execute(
        """INSERT INTO ingest_state (key, value, updated_at_utc)
           VALUES (?, ?, ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at_utc=excluded.updated_at_utc""",
        (str(key), val_str, _utc_now_iso()),
    )


def _incr_state_unlocked(c: sqlite3.Cursor, key: str, delta: int = 1) -> int:
    row = c.execute("SELECT value FROM ingest_state WHERE key=?", (str(key),)).fetchone()
    curr = 0
    if row is not None and row[0] is not None:
        try:
            curr = int(row[0])
        except (TypeError, ValueError):
            curr = 0
    new_val = curr + int(delta)
    _set_state_unlocked(c, key, str(new_val))
    return new_val


def _log_quarantine_unlocked(
    c: sqlite3.Cursor,
    *,
    reason: str,
    incoming_source: str,
    matched_round_number: Optional[int],
    matched_source: str,
    crash_multiplier: Optional[float],
    server_round_id: Optional[str],
    round_event_id: Optional[str],
    strip_event_id: Optional[str],
    raw_record: Dict[str, Any],
) -> None:
    writer_pair = f"{matched_source} -> {incoming_source}" if matched_source else f"none -> {incoming_source}"
    try:
        raw_json = json.dumps(raw_record, ensure_ascii=False, default=str)[:4000]
    except Exception:
        raw_json = "{}"
    c.execute(
        """INSERT INTO round_quarantine
           (logged_at_utc, reason, incoming_source, matched_round_number, matched_source,
            writer_pair, crash_multiplier, server_round_id, round_event_id, strip_event_id, raw_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            _utc_now_iso(),
            str(reason),
            str(incoming_source or ""),
            matched_round_number,
            str(matched_source or ""),
            writer_pair,
            crash_multiplier,
            server_round_id or None,
            round_event_id or None,
            strip_event_id or None,
            raw_json,
        ),
    )


def _log_audit_unlocked(c: sqlite3.Cursor, event_type: str, detail: Dict[str, Any]) -> None:
    try:
        detail_json = json.dumps(detail, ensure_ascii=False, default=str)[:8000]
    except Exception:
        detail_json = "{}"
    c.execute(
        "INSERT INTO round_integrity_audit (event_type, detail_json, logged_at_utc) VALUES (?, ?, ?)",
        (str(event_type), detail_json, _utc_now_iso()),
    )


def _begin_immediate_with_retry(conn: sqlite3.Connection, max_retries: int = 6) -> None:
    for attempt in range(max_retries):
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if ("locked" in msg or "busy" in msg) and attempt < max_retries - 1:
                time.sleep(min(0.25, 0.015 * (2 ** attempt)))
                continue
            raise


def checkpoint_wal(mode: str = "PASSIVE") -> None:
    """
    Safely checkpoints SQLite WAL file to ensure writes are flushed to the main database.
    Modes: PASSIVE, FULL, RESTART, TRUNCATE.
    """
    with _db_lock:
        try:
            conn = get_db_connection()
            conn.execute(f"PRAGMA wal_checkpoint({mode});")
        except Exception as e:
            logger.debug(f"WAL checkpoint ({mode}) note: {e}")


def _schedule_round_rebuild() -> None:
    """Rebuild historical SQLite rows off the runtime startup path."""
    global _rebuild_thread
    with _rebuild_guard:
        if _rebuild_thread is not None and _rebuild_thread.is_alive():
            return
        _rebuild_thread = threading.Thread(
            target=rebuild_rounds_from_jsonl,
            name="f35-round-db-rebuild",
            daemon=True,
        )
        _rebuild_thread.start()


def audit_and_clean_jsonl(
    input_path: str,
    output_path: Optional[str] = None,
    removed_path: Optional[str] = None,
    *,
    window_sec: float = 20.0,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    Non-destructive auditor and cleaner for historical all_rounds.jsonl files.

    Removes:
      - Invalid/corrupt multipliers (missing, NaN/Inf, < 1.0, > 1_000_000)
      - Exact duplicate server_round_id, strip_event_id, round_event_id
      - Legacy near-duplicates: identical multiplier (|delta| < 0.005) within `window_sec`
        when the incoming row is NOT from an authoritative `history_strip*` source AND
        neither row carries a distinct `server_round_id` or `strip_event_id`.

    Preserves:
      - Genuine consecutive identical multipliers from `history_strip*`, or with distinct
        `server_round_id`/`strip_event_id`, or separated by >= `window_sec`.
      - Original input file is NEVER modified or deleted.
    """
    if not input_path or not os.path.isfile(input_path):
        return {
            "input_path": input_path,
            "output_path": output_path,
            "removed_path": removed_path,
            "window_sec": float(window_sec),
            "dry_run": bool(dry_run),
            "total_lines": 0,
            "kept_count": 0,
            "removed_count": 0,
            "malformed_count": 0,
            "removed_by_reason": {},
            "top_writer_pairs": {},
            "error": "input_not_found",
        }

    if not dry_run:
        if output_path and os.path.abspath(output_path) == os.path.abspath(input_path):
            raise ValueError("Refusing to overwrite input_path with cleaned output_path.")
        if removed_path and os.path.abspath(removed_path) == os.path.abspath(input_path):
            raise ValueError("Refusing to overwrite input_path with removed_path.")

    seen_server_ids: Dict[str, Tuple[Optional[int], str]] = {}
    seen_strip_ids: Dict[str, Tuple[Optional[int], str]] = {}
    seen_event_ids: Dict[str, Tuple[Optional[int], str]] = {}

    last_kept_mult: Optional[float] = None
    last_kept_dt: Optional[datetime] = None
    last_kept_src: str = ""
    last_kept_rnum: Optional[int] = None
    last_kept_sid: str = ""
    last_kept_strip_id: str = ""

    total_lines = 0
    kept_count = 0
    removed_count = 0
    malformed_count = 0
    reason_counts: Counter = Counter()
    pair_counts: Counter = Counter()

    out_fh = None
    rem_fh = None
    try:
        if not dry_run and output_path:
            os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
            out_fh = open(output_path, "w", encoding="utf-8")
        if not dry_run and removed_path:
            os.makedirs(os.path.dirname(os.path.abspath(removed_path)), exist_ok=True)
            rem_fh = open(removed_path, "w", encoding="utf-8")

        with open(input_path, "r", encoding="utf-8", errors="ignore") as f:
            for line_idx, raw_line in enumerate(f, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                total_lines += 1
                try:
                    rec = json.loads(line)
                    if not isinstance(rec, dict):
                        raise ValueError("record_not_dict")
                except Exception:
                    malformed_count += 1
                    removed_count += 1
                    reason_counts["malformed_json"] += 1
                    pair_counts["none -> malformed"] += 1
                    if rem_fh is not None:
                        rem_fh.write(json.dumps({
                            "line": line_idx,
                            "reason": "malformed_json",
                            "writer_pair": "none -> malformed",
                            "raw": line[:1000],
                        }, ensure_ascii=False) + "\n")
                    continue

                src = _extract_source(rec, default="unknown")
                rnum = _safe_int_or_none(rec.get("round_number") or rec.get("round_id"))
                sid = str(rec.get("server_round_id") or "").strip()
                eid = str(rec.get("round_event_id") or "").strip()
                strip_id = str(rec.get("strip_event_id") or "").strip()
                ok, mult, mult_err = _validate_multiplier(_extract_mult_raw(rec))
                rec_dt = _extract_record_dt(rec)

                reject_reason = ""
                matched_rnum: Optional[int] = None
                matched_src = ""

                if not ok or mult is None:
                    reject_reason = f"invalid_multiplier:{mult_err}"
                elif sid and sid in seen_server_ids:
                    reject_reason = "duplicate_server_round_id"
                    matched_rnum, matched_src = seen_server_ids[sid]
                elif strip_id and strip_id in seen_strip_ids:
                    reject_reason = "duplicate_strip_event_id"
                    matched_rnum, matched_src = seen_strip_ids[strip_id]
                elif eid and eid in seen_event_ids:
                    reject_reason = "duplicate_round_event_id"
                    matched_rnum, matched_src = seen_event_ids[eid]
                elif (
                    window_sec > 0
                    and last_kept_mult is not None
                    and last_kept_dt is not None
                    and rec_dt is not None
                    and abs(mult - last_kept_mult) < 0.005
                    and not _is_strip_authoritative_source(src)
                ):
                    elapsed = abs((rec_dt - last_kept_dt).total_seconds())
                    distinct_server_id = bool(sid and last_kept_sid and sid != last_kept_sid)
                    distinct_strip_id = bool(strip_id and last_kept_strip_id and strip_id != last_kept_strip_id)
                    if elapsed < window_sec and not distinct_server_id and not distinct_strip_id:
                        reject_reason = "near_duplicate_same_mult"
                        matched_rnum = last_kept_rnum
                        matched_src = last_kept_src

                if reject_reason:
                    removed_count += 1
                    writer_pair = f"{matched_src} -> {src}" if matched_src else f"none -> {src}"
                    reason_counts[reject_reason] += 1
                    pair_counts[writer_pair] += 1
                    if rem_fh is not None:
                        rem_fh.write(json.dumps({
                            "line": line_idx,
                            "reason": reject_reason,
                            "writer_pair": writer_pair,
                            "matched_round_number": matched_rnum,
                            "record": rec,
                        }, ensure_ascii=False) + "\n")
                    continue

                kept_count += 1
                if sid:
                    seen_server_ids[sid] = (rnum, src)
                if strip_id:
                    seen_strip_ids[strip_id] = (rnum, src)
                if eid:
                    seen_event_ids[eid] = (rnum, src)

                last_kept_mult = mult
                last_kept_dt = rec_dt
                last_kept_src = src
                last_kept_rnum = rnum
                last_kept_sid = sid
                last_kept_strip_id = strip_id

                if out_fh is not None:
                    out_fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

        if out_fh is not None:
            out_fh.flush()
            try:
                os.fsync(out_fh.fileno())
            except OSError:
                pass
        if rem_fh is not None:
            rem_fh.flush()
            try:
                os.fsync(rem_fh.fileno())
            except OSError:
                pass
    finally:
        if out_fh is not None:
            out_fh.close()
        if rem_fh is not None:
            rem_fh.close()

    return {
        "input_path": input_path,
        "output_path": output_path,
        "removed_path": removed_path,
        "window_sec": float(window_sec),
        "dry_run": bool(dry_run),
        "total_lines": total_lines,
        "kept_count": kept_count,
        "removed_count": removed_count,
        "malformed_count": malformed_count,
        "removed_by_reason": dict(reason_counts),
        "top_writer_pairs": dict(pair_counts.most_common(12)),
    }


def rebuild_rounds_from_jsonl(
    jsonl_paths=None,
    batch_size: int = 5000,
    *,
    quarantine_duplicates: bool = True,
    near_dup_window_sec: float = 20.0,
) -> int:
    """
    Rebuilds canonical SQLite rounds from all_rounds.jsonl with strict validation,
    exact ID deduplication, and legacy near-duplicate quarantine.
    Never blindly copies corrupt or duplicate records into the canonical DB.
    """
    if jsonl_paths is None:
        jsonl_paths = [str(rounds_path())]

    target_path = None
    for p in jsonl_paths:
        if p and os.path.exists(p) and os.path.getsize(p) > 0:
            target_path = p
            break

    if not target_path:
        logger.info("ℹ️ No historical all_rounds.jsonl file found for SQLite rebuild.")
        return 0

    imported = 0
    quarantined = 0
    batch_rows: List[Tuple[Any, ...]] = []
    quarantine_rows: List[Tuple[Any, ...]] = []

    seen_server_ids: Dict[str, Tuple[Optional[int], str]] = {}
    seen_strip_ids: Dict[str, Tuple[Optional[int], str]] = {}
    seen_event_ids: Dict[str, Tuple[Optional[int], str]] = {}
    seen_rnums: set[int] = set()

    last_mult: Optional[float] = None
    last_dt: Optional[datetime] = None
    last_src: str = ""
    last_rnum: Optional[int] = None
    last_sid: str = ""
    last_strip_id: str = ""

    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()

            # Pre-seed seen keys from any already-existing canonical rows so partial rebuilds stay deduped.
            for row in c.execute("SELECT round_number, source, server_round_id, round_event_id, strip_event_id FROM rounds"):
                rn = _safe_int_or_none(row["round_number"])
                sr = str(row["source"] or "")
                if rn is not None:
                    seen_rnums.add(rn)
                if row["server_round_id"]:
                    seen_server_ids[str(row["server_round_id"])] = (rn, sr)
                if row["round_event_id"]:
                    seen_event_ids[str(row["round_event_id"])] = (rn, sr)
                if row["strip_event_id"]:
                    seen_strip_ids[str(row["strip_event_id"])] = (rn, sr)

            def _flush_batches() -> None:
                nonlocal imported, quarantined
                if batch_rows:
                    c.executemany(
                        """INSERT OR IGNORE INTO rounds
                           (round_number, timestamp, crash_multiplier, round_start_time, round_end_time,
                            duration, player_count_peak, player_count_final, total_bets_placed,
                            bets_won, bets_lost, source, round_event_id, server_round_id,
                            integrity_status, strip_event_id, strip_anchor, is_catchup)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        batch_rows,
                    )
                    imported += len(batch_rows)
                    batch_rows.clear()
                if quarantine_rows:
                    c.executemany(
                        """INSERT INTO round_quarantine
                           (logged_at_utc, reason, incoming_source, matched_round_number, matched_source,
                            writer_pair, crash_multiplier, server_round_id, round_event_id, strip_event_id, raw_json)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        quarantine_rows,
                    )
                    quarantined += len(quarantine_rows)
                    quarantine_rows.clear()
                conn.commit()

            with open(target_path, "r", encoding="utf-8", errors="ignore") as f:
                for line_idx, line in enumerate(f, start=1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        if not isinstance(rec, dict):
                            raise ValueError("not_dict")
                    except Exception:
                        if quarantine_duplicates:
                            quarantine_rows.append((
                                _utc_now_iso(), "malformed_json", "JSONL_REBUILD", None, "",
                                "none -> JSONL_REBUILD", None, None, None, None, line[:1000],
                            ))
                        continue

                    src = _extract_source(rec, default="JSONL_REBUILD")
                    ok, mult, mult_err = _validate_multiplier(_extract_mult_raw(rec))
                    rnum = _safe_int_or_none(rec.get("round_number") or rec.get("round_id"))
                    if rnum is None or rnum <= 0:
                        rnum = (max(seen_rnums) + 1) if seen_rnums else line_idx
                    sid = str(rec.get("server_round_id") or "").strip() or None
                    eid = str(rec.get("round_event_id") or "").strip() or None
                    strip_id = str(rec.get("strip_event_id") or "").strip() or None
                    rec_dt = _extract_record_dt(rec)

                    reject_reason = ""
                    matched_rnum: Optional[int] = None
                    matched_src = ""

                    if not ok or mult is None:
                        reject_reason = f"invalid_multiplier:{mult_err}"
                    elif sid and sid in seen_server_ids:
                        reject_reason = "duplicate_server_round_id"
                        matched_rnum, matched_src = seen_server_ids[sid]
                    elif strip_id and strip_id in seen_strip_ids:
                        reject_reason = "duplicate_strip_event_id"
                        matched_rnum, matched_src = seen_strip_ids[strip_id]
                    elif eid and eid in seen_event_ids:
                        reject_reason = "duplicate_round_event_id"
                        matched_rnum, matched_src = seen_event_ids[eid]
                    elif rnum in seen_rnums:
                        reject_reason = "duplicate_round_number"
                        matched_rnum = rnum
                        matched_src = "existing_round_number"
                    elif (
                        quarantine_duplicates
                        and near_dup_window_sec > 0
                        and last_mult is not None
                        and last_dt is not None
                        and rec_dt is not None
                        and abs(mult - last_mult) < 0.005
                        and not _is_strip_authoritative_source(src)
                    ):
                        elapsed = abs((rec_dt - last_dt).total_seconds())
                        distinct_sid = bool(sid and last_sid and sid != last_sid)
                        distinct_strip = bool(strip_id and last_strip_id and strip_id != last_strip_id)
                        if elapsed < near_dup_window_sec and not distinct_sid and not distinct_strip:
                            reject_reason = "near_duplicate_same_mult"
                            matched_rnum = last_rnum
                            matched_src = last_src

                    if reject_reason:
                        if quarantine_duplicates:
                            pair = f"{matched_src} -> {src}" if matched_src else f"none -> {src}"
                            quarantine_rows.append((
                                _utc_now_iso(), reject_reason, src, matched_rnum, matched_src,
                                pair, mult, sid, eid, strip_id, json.dumps(rec, ensure_ascii=False, default=str)[:4000],
                            ))
                        continue

                    seen_rnums.add(rnum)
                    if sid:
                        seen_server_ids[sid] = (rnum, src)
                    if strip_id:
                        seen_strip_ids[strip_id] = (rnum, src)
                    if eid:
                        seen_event_ids[eid] = (rnum, src)

                    last_mult = mult
                    last_dt = rec_dt
                    last_src = src
                    last_rnum = rnum
                    last_sid = sid or ""
                    last_strip_id = strip_id or ""

                    integrity_status = rec.get("integrity_status") or (
                        "CATCHUP" if rec.get("is_catchup") or str(src).startswith("history_strip_catchup")
                        else ("RECONCILED" if rec.get("reconciled_gap") else "LIVE")
                    )
                    strip_anchor = rec.get("strip_anchor")
                    if isinstance(strip_anchor, (list, dict)):
                        strip_anchor = json.dumps(strip_anchor, ensure_ascii=False)
                    batch_rows.append((
                        rnum,
                        rec.get("timestamp") or _utc_now_str(),
                        mult,
                        rec.get("round_start_time"),
                        rec.get("round_end_time"),
                        _safe_float_or_none(rec.get("round_duration_seconds") or rec.get("duration")),
                        _safe_int_or_none(rec.get("player_count_peak")),
                        _safe_int_or_none(rec.get("player_count_final")),
                        _safe_int_or_none(rec.get("total_bets_placed")),
                        _safe_int_or_none(rec.get("bets_won")),
                        _safe_int_or_none(rec.get("bets_lost")),
                        src,
                        eid,
                        sid,
                        integrity_status,
                        strip_id,
                        strip_anchor,
                        1 if (rec.get("is_catchup") or str(src).startswith("history_strip_catchup")) else 0,
                    ))

                    if len(batch_rows) + len(quarantine_rows) >= batch_size:
                        _flush_batches()

            _flush_batches()

            if imported or quarantined:
                _set_state_unlocked(c, "last_rebuild_utc", _utc_now_iso())
                _set_state_unlocked(c, "last_rebuild_imported", str(imported))
                _set_state_unlocked(c, "last_rebuild_quarantined", str(quarantined))
                _log_audit_unlocked(c, "JSONL_REBUILD", {
                    "source_path": target_path,
                    "imported": imported,
                    "quarantined": quarantined,
                    "near_dup_window_sec": near_dup_window_sec,
                })
                conn.commit()

            checkpoint_wal("PASSIVE")
            logger.info(
                "✅ [SQLite DB Rebuild] Imported %d canonical rounds, quarantined %d duplicate/invalid entries from %s",
                imported, quarantined, target_path,
            )
            return imported
        except Exception as e:
            logger.error(f"❌ [SQLite DB Rebuild] Failed to rebuild rounds from {target_path}: {e}")
            return imported


def _handle_db_corruption() -> None:
    """Safe non-destructive recovery that preserves WAL files and database artifacts."""
    logger.warning("⚠️ Handling transient SQLite lock contention or connection reset...")
    _reset_thread_conn()


def get_db_connection(_retry_count: int = 0) -> sqlite3.Connection:
    """
    Returns a thread-local SQLite connection with WAL mode and optimized pragmas.
    Automatically reconnects if DB path changed, closed, or disconnected.
    """
    conn = getattr(_local, "conn", None)
    conn_path = getattr(_local, "db_path", None)
    if conn is not None and conn_path != _DB_PATH:
        _reset_thread_conn()
        conn = None

    if conn is not None:
        try:
            conn.execute("SELECT 1;")
        except Exception as e:
            err_str = str(e).lower()
            if "malformed" in err_str or "file is not a database" in err_str:
                _handle_db_corruption()
                if _retry_count >= 1:
                    raise sqlite3.DatabaseError(f"SQLite database remained unreadable after reset: {e}") from e
                return get_db_connection(_retry_count=_retry_count + 1)
            _reset_thread_conn()
            conn = None

    if conn is None:
        try:
            parent = os.path.dirname(os.path.abspath(_DB_PATH))
            if parent:
                os.makedirs(parent, exist_ok=True)
            # isolation_level=None gives explicit BEGIN IMMEDIATE transaction control.
            conn = sqlite3.connect(_DB_PATH, check_same_thread=False, timeout=30.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA busy_timeout = 30000;")
            conn.execute("PRAGMA wal_autocheckpoint = 1000;")
            conn.execute("PRAGMA cache_size = -32000;")
            _local.conn = conn
            _local.db_path = _DB_PATH
        except sqlite3.DatabaseError as db_err:
            err_str = str(db_err).lower()
            if "malformed" in err_str or "file is not a database" in err_str:
                _handle_db_corruption()
                if _retry_count >= 1:
                    raise
                return get_db_connection(_retry_count=_retry_count + 1)
            raise db_err
    return conn


def init_db() -> None:
    """Initializes SQLite canonical tables, idempotent migrations, and uniqueness indexes."""
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()

            c.execute("""CREATE TABLE IF NOT EXISTS rounds (
                round_number INTEGER PRIMARY KEY,
                timestamp TEXT,
                crash_multiplier REAL,
                round_start_time TEXT,
                round_end_time TEXT,
                duration REAL,
                player_count_peak INTEGER,
                player_count_final INTEGER,
                total_bets_placed INTEGER,
                bets_won INTEGER,
                bets_lost INTEGER,
                source TEXT,
                round_event_id TEXT,
                server_round_id TEXT,
                integrity_status TEXT,
                strip_event_id TEXT,
                strip_anchor TEXT,
                is_catchup INTEGER DEFAULT 0
            )""")

            existing_cols = {row[1] for row in c.execute("PRAGMA table_info(rounds)").fetchall()}
            for col_name, col_type in (
                ("round_event_id", "TEXT"),
                ("server_round_id", "TEXT"),
                ("integrity_status", "TEXT"),
                ("strip_event_id", "TEXT"),
                ("strip_anchor", "TEXT"),
                ("is_catchup", "INTEGER DEFAULT 0"),
            ):
                if col_name not in existing_cols:
                    c.execute(f"ALTER TABLE rounds ADD COLUMN {col_name} {col_type}")

            c.execute("""CREATE TABLE IF NOT EXISTS round_quarantine (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                logged_at_utc TEXT NOT NULL,
                reason TEXT NOT NULL,
                incoming_source TEXT,
                matched_round_number INTEGER,
                matched_source TEXT,
                writer_pair TEXT,
                crash_multiplier REAL,
                server_round_id TEXT,
                round_event_id TEXT,
                strip_event_id TEXT,
                raw_json TEXT
            )""")

            c.execute("""CREATE TABLE IF NOT EXISTS ingest_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at_utc TEXT
            )""")

            c.execute("""CREATE TABLE IF NOT EXISTS round_integrity_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                detail_json TEXT,
                logged_at_utc TEXT NOT NULL
            )""")

            c.execute("""CREATE TABLE IF NOT EXISTS predictions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                round_number INTEGER,
                timestamp TEXT,
                signal TEXT,
                stake REAL,
                reason TEXT,
                T INTEGER,
                M INTEGER,
                disparity REAL,
                FOREIGN KEY(round_number) REFERENCES rounds(round_number)
            )""")

            c.execute("""CREATE TABLE IF NOT EXISTS bets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                round_number INTEGER,
                timestamp TEXT,
                panel_index INTEGER,
                stake REAL,
                target_multiplier REAL,
                outcome TEXT,
                profit REAL,
                step INTEGER,
                FOREIGN KEY(round_number) REFERENCES rounds(round_number)
            )""")

            c.execute("""CREATE TABLE IF NOT EXISTS session_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                session_profit REAL,
                win_rate REAL,
                total_bets INTEGER,
                wins INTEGER,
                losses INTEGER,
                max_drawdown REAL,
                sharpe_ratio REAL,
                T INTEGER,
                M INTEGER
            )""")

            c.execute("CREATE INDEX IF NOT EXISTS idx_predictions_round ON predictions(round_number)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_bets_round ON bets(round_number)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_bets_timestamp ON bets(timestamp)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_rounds_crash ON rounds(crash_multiplier)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_quarantine_reason ON round_quarantine(reason)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_quarantine_logged ON round_quarantine(logged_at_utc)")
            c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_rounds_server_round_id
                         ON rounds(server_round_id)
                         WHERE server_round_id IS NOT NULL AND server_round_id != '' """)
            c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_rounds_event_id
                         ON rounds(round_event_id)
                         WHERE round_event_id IS NOT NULL AND round_event_id != '' """)
            c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_rounds_strip_event_id
                         ON rounds(strip_event_id)
                         WHERE strip_event_id IS NOT NULL AND strip_event_id != '' """)

            logger.info("💾 [SQLite DB] Database initialized successfully (WAL mode enabled) at " + _DB_PATH)

            # Only auto-rebuild from default JSONL if DB is empty and caller didn't point F35_DB_PATH to an isolated test DB.
            if not os.environ.get("F35_DISABLE_AUTO_REBUILD", "").strip().lower() in ("1", "true", "yes"):
                try:
                    default_db = str(PROJECT_ROOT / "aviator_data.db")
                    if os.path.abspath(_DB_PATH) == os.path.abspath(default_db):
                        cnt_row = c.execute("SELECT COUNT(*) FROM rounds").fetchone()
                        if cnt_row and cnt_row[0] == 0:
                            rp = str(rounds_path())
                            if os.path.isfile(rp) and os.path.getsize(rp) > 0:
                                logger.info("ℹ️ SQLite rounds table is empty. Scheduling self-healing sync from JSONL in background...")
                                _schedule_round_rebuild()
                except Exception as check_err:
                    logger.debug(f"Auto-sync check note: {check_err}")
        except Exception as e:
            logger.error(f"❌ [SQLite DB] Initialization error: {e}")


def has_server_round_id(server_round_id: str) -> bool:
    """Return True if the given authoritative server_round_id is already persisted in rounds."""
    sid = str(server_round_id or "").strip()
    if not sid:
        return False
    with _db_lock:
        try:
            conn = get_db_connection()
            row = conn.execute("SELECT 1 FROM rounds WHERE server_round_id=? LIMIT 1", (sid,)).fetchone()
            return row is not None
        except Exception:
            return False


def get_strip_state() -> List[float]:
    """Load the last persisted newest-first history strip head from ingest_state."""
    with _db_lock:
        try:
            conn = get_db_connection()
            row = conn.execute("SELECT value FROM ingest_state WHERE key='last_strip_head_json'").fetchone()
            if row and row[0]:
                data = json.loads(row[0])
                if isinstance(data, list):
                    return [float(x) for x in data if _validate_multiplier(x)[0]]
        except Exception:
            pass
        return []


def record_strip_state(
    strip_head_newest_first: List[float],
    *,
    gap_detected: bool = False,
    gap_info: Optional[Dict[str, Any]] = None,
) -> None:
    """Persist the latest confirmed strip head and optional gap event atomically."""
    with _db_lock:
        try:
            conn = get_db_connection()
            _begin_immediate_with_retry(conn)
            try:
                c = conn.cursor()
                cleaned = [round(float(x), 2) for x in (strip_head_newest_first or [])[:40] if _validate_multiplier(x)[0]]
                if cleaned:
                    _set_state_unlocked(c, "last_strip_head_json", cleaned)
                if gap_detected:
                    _incr_state_unlocked(c, "total_gaps", 1)
                    _set_state_unlocked(c, "last_gap_utc", _utc_now_iso())
                    _log_audit_unlocked(c, "STRIP_GAP_DETECTED", dict(gap_info or {"curr_head": cleaned[:8]}))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        except Exception as e:
            logger.error(f"❌ [SQLite DB] record_strip_state error: {e}")


def ingest_round(
    round_data: Dict[str, Any],
    *,
    assign_round_number: bool = False,
    jsonl_mirror_path: Optional[str] = None,
    allow_jsonl_mirror: bool = False,
    near_dup_window_sec: float = 0.0,
    strip_head: Optional[List[float]] = None,
) -> Dict[str, Any]:
    """
    Authoritative single-writer canonical round ingestion API.

    Returns:
      {
        "accepted": bool,
        "reason": str,                 # "" if accepted, else exact rejection reason
        "round_number": int | None,    # authoritative assigned round_number if accepted
        "quarantined": bool,
        "mirrored_jsonl": bool,
        "mirror_error": str,
        "record": dict | None,
      }
    """
    global _round_insert_counter
    if not isinstance(round_data, dict):
        return {
            "accepted": False, "reason": "invalid_record_type", "round_number": None,
            "quarantined": False, "mirrored_jsonl": False, "mirror_error": "", "record": None,
        }

    src = _extract_source(round_data, default="WS")
    ev_id = str(round_data.get("round_event_id") or "").strip() or None
    srv_id = str(round_data.get("server_round_id") or "").strip() or None
    strip_id = str(round_data.get("strip_event_id") or "").strip() or None
    ok, mult, mult_err = _validate_multiplier(_extract_mult_raw(round_data))
    incoming_dt = _extract_record_dt(round_data)

    accepted_record: Optional[Dict[str, Any]] = None
    assigned_rnum: Optional[int] = None

    with _db_lock:
        try:
            conn = get_db_connection()
            _begin_immediate_with_retry(conn)
            try:
                c = conn.cursor()

                # 1. Strict multiplier validation
                if not ok or mult is None:
                    reason = f"invalid_multiplier:{mult_err}"
                    _log_quarantine_unlocked(
                        c, reason=reason, incoming_source=src,
                        matched_round_number=None, matched_source="",
                        crash_multiplier=None, server_round_id=srv_id,
                        round_event_id=ev_id, strip_event_id=strip_id,
                        raw_record=round_data,
                    )
                    _incr_state_unlocked(c, "total_rejected_invalid", 1)
                    conn.execute("COMMIT")
                    return {
                        "accepted": False, "reason": reason, "round_number": None,
                        "quarantined": True, "mirrored_jsonl": False, "mirror_error": "", "record": None,
                    }

                # 2. Authoritative server_round_id uniqueness
                if srv_id:
                    hit = c.execute(
                        "SELECT round_number, source FROM rounds WHERE server_round_id=? LIMIT 1", (srv_id,)
                    ).fetchone()
                    if hit is not None:
                        _log_quarantine_unlocked(
                            c, reason="duplicate_server_round_id", incoming_source=src,
                            matched_round_number=int(hit["round_number"]),
                            matched_source=str(hit["source"] or ""),
                            crash_multiplier=mult, server_round_id=srv_id,
                            round_event_id=ev_id, strip_event_id=strip_id,
                            raw_record=round_data,
                        )
                        _incr_state_unlocked(c, "total_rejected_duplicates", 1)
                        conn.execute("COMMIT")
                        return {
                            "accepted": False, "reason": "duplicate_server_round_id",
                            "round_number": int(hit["round_number"]),
                            "quarantined": True, "mirrored_jsonl": False, "mirror_error": "", "record": None,
                        }

                # 3. Authoritative strip_event_id uniqueness
                if strip_id:
                    hit = c.execute(
                        "SELECT round_number, source FROM rounds WHERE strip_event_id=? LIMIT 1", (strip_id,)
                    ).fetchone()
                    if hit is not None:
                        _log_quarantine_unlocked(
                            c, reason="duplicate_strip_event_id", incoming_source=src,
                            matched_round_number=int(hit["round_number"]),
                            matched_source=str(hit["source"] or ""),
                            crash_multiplier=mult, server_round_id=srv_id,
                            round_event_id=ev_id, strip_event_id=strip_id,
                            raw_record=round_data,
                        )
                        _incr_state_unlocked(c, "total_rejected_duplicates", 1)
                        conn.execute("COMMIT")
                        return {
                            "accepted": False, "reason": "duplicate_strip_event_id",
                            "round_number": int(hit["round_number"]),
                            "quarantined": True, "mirrored_jsonl": False, "mirror_error": "", "record": None,
                        }

                # 4. Deterministic round_event_id uniqueness
                if ev_id:
                    hit = c.execute(
                        "SELECT round_number, source FROM rounds WHERE round_event_id=? LIMIT 1", (ev_id,)
                    ).fetchone()
                    if hit is not None:
                        _log_quarantine_unlocked(
                            c, reason="duplicate_round_event_id", incoming_source=src,
                            matched_round_number=int(hit["round_number"]),
                            matched_source=str(hit["source"] or ""),
                            crash_multiplier=mult, server_round_id=srv_id,
                            round_event_id=ev_id, strip_event_id=strip_id,
                            raw_record=round_data,
                        )
                        _incr_state_unlocked(c, "total_rejected_duplicates", 1)
                        conn.execute("COMMIT")
                        return {
                            "accepted": False, "reason": "duplicate_round_event_id",
                            "round_number": int(hit["round_number"]),
                            "quarantined": True, "mirrored_jsonl": False, "mirror_error": "", "record": None,
                        }

                # 5. Legacy near-duplicate guard for non-strip writers
                if near_dup_window_sec > 0 and not _is_strip_authoritative_source(src) and src in _LEGACY_DUPE_PRONE_SOURCES:
                    tail = c.execute(
                        "SELECT round_number, crash_multiplier, round_end_time, timestamp, source, server_round_id, strip_event_id "
                        "FROM rounds ORDER BY round_number DESC LIMIT 1"
                    ).fetchone()
                    if tail is not None and tail["crash_multiplier"] is not None:
                        tail_mult = float(tail["crash_multiplier"])
                        tail_dt = normalize_utc_dt(tail["round_end_time"] or tail["timestamp"])
                        tail_sid = str(tail["server_round_id"] or "").strip()
                        tail_strip = str(tail["strip_event_id"] or "").strip()
                        distinct_sid = bool(srv_id and tail_sid and srv_id != tail_sid)
                        distinct_strip = bool(strip_id and tail_strip and strip_id != tail_strip)
                        if (
                            abs(mult - tail_mult) < 0.005
                            and not distinct_sid
                            and not distinct_strip
                            and incoming_dt is not None
                            and tail_dt is not None
                            and abs((incoming_dt - tail_dt).total_seconds()) < near_dup_window_sec
                        ):
                            _log_quarantine_unlocked(
                                c, reason="unverified_near_duplicate", incoming_source=src,
                                matched_round_number=int(tail["round_number"]),
                                matched_source=str(tail["source"] or ""),
                                crash_multiplier=mult, server_round_id=srv_id,
                                round_event_id=ev_id, strip_event_id=strip_id,
                                raw_record=round_data,
                            )
                            _incr_state_unlocked(c, "total_rejected_duplicates", 1)
                            conn.execute("COMMIT")
                            return {
                                "accepted": False, "reason": "unverified_near_duplicate",
                                "round_number": int(tail["round_number"]),
                                "quarantined": True, "mirrored_jsonl": False, "mirror_error": "", "record": None,
                            }

                # 6. Authoritative monotonic round_number assignment
                req_rnum = _safe_int_or_none(round_data.get("round_number") or round_data.get("round_id"))
                if assign_round_number or req_rnum is None or req_rnum <= 0:
                    max_row = c.execute("SELECT COALESCE(MAX(round_number), 0) FROM rounds").fetchone()
                    assigned_rnum = int(max_row[0] if max_row else 0) + 1
                else:
                    existing_rn = c.execute(
                        "SELECT round_number, source FROM rounds WHERE round_number=? LIMIT 1", (req_rnum,)
                    ).fetchone()
                    if existing_rn is not None:
                        _log_quarantine_unlocked(
                            c, reason="duplicate_round_number", incoming_source=src,
                            matched_round_number=int(existing_rn["round_number"]),
                            matched_source=str(existing_rn["source"] or ""),
                            crash_multiplier=mult, server_round_id=srv_id,
                            round_event_id=ev_id, strip_event_id=strip_id,
                            raw_record=round_data,
                        )
                        _incr_state_unlocked(c, "total_rejected_duplicates", 1)
                        conn.execute("COMMIT")
                        return {
                            "accepted": False, "reason": "duplicate_round_number",
                            "round_number": int(existing_rn["round_number"]),
                            "quarantined": True, "mirrored_jsonl": False, "mirror_error": "", "record": None,
                        }
                    assigned_rnum = req_rnum

                is_catchup = bool(
                    round_data.get("is_catchup") or str(src).startswith("history_strip_catchup")
                )
                integrity_status = str(round_data.get("integrity_status") or (
                    "CATCHUP" if is_catchup
                    else ("RECONCILED" if round_data.get("reconciled_gap") or str(src).startswith("reconciled") else "LIVE")
                ))
                ts_val = round_data.get("timestamp") or _utc_now_str()
                strip_anchor_raw = round_data.get("strip_anchor")
                if isinstance(strip_anchor_raw, (list, dict)):
                    strip_anchor_str = json.dumps(strip_anchor_raw, ensure_ascii=False)
                else:
                    strip_anchor_str = str(strip_anchor_raw) if strip_anchor_raw else None

                # Compute deterministic fallback event ID bound to authoritative assigned_rnum if absent
                if not ev_id:
                    basis = f"db|{assigned_rnum}|{srv_id or ''}|{strip_id or ''}|{mult:.6f}|{ts_val}"
                    ev_id = hashlib.sha256(basis.encode("utf-8")).hexdigest()

                c.execute(
                    """INSERT INTO rounds
                       (round_number, timestamp, crash_multiplier, round_start_time, round_end_time,
                        duration, player_count_peak, player_count_final, total_bets_placed,
                        bets_won, bets_lost, source, round_event_id, server_round_id,
                        integrity_status, strip_event_id, strip_anchor, is_catchup)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        assigned_rnum,
                        ts_val,
                        mult,
                        round_data.get("round_start_time"),
                        round_data.get("round_end_time"),
                        _safe_float_or_none(round_data.get("round_duration_seconds") or round_data.get("duration")),
                        _safe_int_or_none(round_data.get("player_count_peak")),
                        _safe_int_or_none(round_data.get("player_count_final")),
                        _safe_int_or_none(round_data.get("total_bets_placed")),
                        _safe_int_or_none(round_data.get("bets_won")),
                        _safe_int_or_none(round_data.get("bets_lost")),
                        src,
                        ev_id,
                        srv_id,
                        integrity_status,
                        strip_id,
                        strip_anchor_str,
                        1 if is_catchup else 0,
                    ),
                )

                now_iso = _utc_now_iso()
                _set_state_unlocked(c, "last_canonical_round_number", str(assigned_rnum))
                _set_state_unlocked(c, "last_canonical_mult", f"{mult:.2f}")
                _set_state_unlocked(c, "last_canonical_source", src)
                _set_state_unlocked(c, "last_canonical_ts", str(round_data.get("round_end_time") or ts_val))
                _set_state_unlocked(c, "last_ingest_utc", now_iso)
                _incr_state_unlocked(c, "total_accepted", 1)
                if is_catchup:
                    _incr_state_unlocked(c, "total_catchup_accepted", 1)
                if strip_head:
                    cleaned_head = [round(float(x), 2) for x in strip_head[:40] if _validate_multiplier(x)[0]]
                    if cleaned_head:
                        _set_state_unlocked(c, "last_strip_head_json", cleaned_head)

                conn.execute("COMMIT")

                accepted_record = dict(round_data)
                accepted_record["round_number"] = assigned_rnum
                accepted_record["crash_multiplier"] = mult
                accepted_record["crash_detected_source"] = src
                accepted_record["integrity_status"] = integrity_status
                accepted_record["is_catchup"] = is_catchup
                accepted_record["round_event_id"] = ev_id
                if srv_id:
                    accepted_record["server_round_id"] = srv_id
                else:
                    accepted_record.pop("server_round_id", None) if "server_round_id" in accepted_record and not accepted_record["server_round_id"] else None
                if strip_id:
                    accepted_record["strip_event_id"] = strip_id
            except sqlite3.IntegrityError as ie:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                _begin_immediate_with_retry(conn)
                try:
                    c = conn.cursor()
                    _log_quarantine_unlocked(
                        c, reason="sqlite_unique_constraint", incoming_source=src,
                        matched_round_number=None, matched_source="unique_index",
                        crash_multiplier=mult, server_round_id=srv_id,
                        round_event_id=ev_id, strip_event_id=strip_id,
                        raw_record={"error": str(ie), **round_data},
                    )
                    _incr_state_unlocked(c, "total_rejected_duplicates", 1)
                    conn.execute("COMMIT")
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                return {
                    "accepted": False, "reason": "sqlite_unique_constraint", "round_number": None,
                    "quarantined": True, "mirrored_jsonl": False, "mirror_error": "", "record": None,
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

            _round_insert_counter += 1
            if _round_insert_counter % 200 == 0:
                checkpoint_wal("PASSIVE")
        except Exception as e:
            logger.error(f"❌ [SQLite DB] ingest_round error: {e}")
            _reset_thread_conn()
            return {
                "accepted": False, "reason": f"db_error:{e}", "round_number": None,
                "quarantined": False, "mirrored_jsonl": False, "mirror_error": "", "record": None,
            }

    mirrored = False
    mirror_error = ""
    if allow_jsonl_mirror and accepted_record is not None:
        target_jsonl = str(jsonl_mirror_path or rounds_path())
        mirrored, mirror_error = _append_jsonl_mirror(target_jsonl, accepted_record)
        with _db_lock:
            try:
                conn = get_db_connection()
                _begin_immediate_with_retry(conn)
                c = conn.cursor()
                if mirrored:
                    _set_state_unlocked(c, "jsonl_mirror_error", "")
                    _set_state_unlocked(c, "last_mirror_round_number", str(assigned_rnum))
                else:
                    _set_state_unlocked(c, "jsonl_mirror_error", mirror_error[:400])
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass

    return {
        "accepted": True,
        "reason": "",
        "round_number": assigned_rnum,
        "quarantined": False,
        "mirrored_jsonl": mirrored,
        "mirror_error": mirror_error,
        "record": accepted_record,
    }


def insert_round(round_data: dict):
    """Backward-compatible wrapper routing through canonical ingest_round()."""
    res = ingest_round(round_data, assign_round_number=False, allow_jsonl_mirror=False)
    return res


def _jsonl_count_and_tail(jsonl_path: str) -> Tuple[bool, int, Optional[int], Optional[float]]:
    if not jsonl_path or not os.path.isfile(jsonl_path):
        return False, 0, None, None
    count = 0
    tail_rnum: Optional[int] = None
    tail_mult: Optional[float] = None
    try:
        with open(jsonl_path, "rb") as f:
            for raw in f:
                if raw.strip():
                    count += 1
        # Parse last non-empty line efficiently
        with open(jsonl_path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - 65536))
            chunk = f.read().decode("utf-8", errors="ignore")
        for line in reversed(chunk.splitlines()):
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
                if isinstance(rec, dict):
                    tail_rnum = _safe_int_or_none(rec.get("round_number") or rec.get("round_id"))
                    ok, mv, _ = _validate_multiplier(_extract_mult_raw(rec))
                    if ok:
                        tail_mult = mv
                    break
            except Exception:
                continue
    except Exception:
        return True, count, None, None
    return True, count, tail_rnum, tail_mult


def get_integrity_status(jsonl_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Returns an authoritative snapshot of DB integrity, quarantine counts,
    writer-pair breakdown, strip anchor health, and SQLite <-> JSONL parity.
    """
    target_jsonl = str(jsonl_path or rounds_path())
    with _db_lock:
        try:
            conn = get_db_connection()
            c = conn.cursor()

            canonical_rounds = int(c.execute("SELECT COUNT(*) FROM rounds").fetchone()[0])
            catchup_rounds = int(c.execute("SELECT COUNT(*) FROM rounds WHERE is_catchup=1").fetchone()[0])
            last_row = c.execute(
                "SELECT round_number, crash_multiplier, timestamp, round_end_time, source, integrity_status, is_catchup "
                "FROM rounds ORDER BY round_number DESC LIMIT 1"
            ).fetchone()

            q_total = int(c.execute("SELECT COUNT(*) FROM round_quarantine").fetchone()[0])
            q_reasons = {
                str(r["reason"]): int(r["cnt"])
                for r in c.execute("SELECT reason, COUNT(*) AS cnt FROM round_quarantine GROUP BY reason").fetchall()
            }
            q_pairs = {
                str(r["writer_pair"]): int(r["cnt"])
                for r in c.execute(
                    "SELECT writer_pair, COUNT(*) AS cnt FROM round_quarantine "
                    "GROUP BY writer_pair ORDER BY cnt DESC LIMIT 10"
                ).fetchall()
            }

            state_map = {
                str(r["key"]): r["value"]
                for r in c.execute("SELECT key, value FROM ingest_state").fetchall()
            }
        except Exception as e:
            return {
                "status": "unavailable",
                "source_of_truth": "sqlite_db_manager",
                "error": str(e),
                "canonical_rounds": 0,
                "db_jsonl_in_sync": False,
                "parity_status": "error",
            }

    jsonl_exists, jsonl_count, jsonl_tail_rnum, jsonl_tail_mult = _jsonl_count_and_tail(target_jsonl)
    last_round = None
    tail_match = False
    if last_row is not None:
        last_round = {
            "round_number": int(last_row["round_number"]),
            "crash_multiplier": float(last_row["crash_multiplier"]) if last_row["crash_multiplier"] is not None else None,
            "timestamp": last_row["round_end_time"] or last_row["timestamp"],
            "source": last_row["source"],
            "integrity_status": last_row["integrity_status"],
            "is_catchup": bool(last_row["is_catchup"]),
        }
        if jsonl_exists and jsonl_tail_rnum is not None and jsonl_tail_mult is not None and last_round["crash_multiplier"] is not None:
            tail_match = (
                jsonl_tail_rnum == last_round["round_number"]
                and abs(jsonl_tail_mult - last_round["crash_multiplier"]) < 0.005
            )

    if canonical_rounds == 0 and not jsonl_exists:
        parity_status = "empty"
        in_sync = True
    elif canonical_rounds == 0 and jsonl_count > 0:
        parity_status = "db_empty"
        in_sync = False
    elif not jsonl_exists:
        parity_status = "jsonl_missing"
        in_sync = False
    elif canonical_rounds > jsonl_count:
        parity_status = "db_ahead"
        in_sync = False
    elif jsonl_count > canonical_rounds:
        parity_status = "jsonl_ahead"
        in_sync = False
    elif not tail_match:
        parity_status = "tail_mismatch"
        in_sync = False
    else:
        parity_status = "in_sync"
        in_sync = True

    strip_head: List[float] = []
    try:
        raw_head = state_map.get("last_strip_head_json")
        if raw_head:
            parsed = json.loads(raw_head)
            if isinstance(parsed, list):
                strip_head = [float(x) for x in parsed[:12]]
    except Exception:
        strip_head = []

    q_dupes = sum(v for k, v in q_reasons.items() if "duplicate" in k or "unique" in k)
    q_invalid = sum(v for k, v in q_reasons.items() if "invalid" in k or "malformed" in k)

    try:
        strip_gaps = int(state_map.get("total_gaps") or 0)
    except (TypeError, ValueError):
        strip_gaps = 0

    return {
        "status": "ok" if in_sync else "degraded",
        "source_of_truth": "sqlite_db_manager",
        "canonical_rounds": canonical_rounds,
        "catchup_rounds_count": catchup_rounds,
        "last_round": last_round,
        "quarantined_total": q_total,
        "quarantined_duplicates": q_dupes,
        "quarantined_invalid": q_invalid,
        "quarantine_by_reason": q_reasons,
        "quarantine_by_writer_pair": q_pairs,
        "strip_gaps": strip_gaps,
        "strip_head": strip_head,
        "jsonl_exists": jsonl_exists,
        "jsonl_count": jsonl_count,
        "jsonl_tail_round_number": jsonl_tail_rnum,
        "jsonl_tail_multiplier": jsonl_tail_mult,
        "tail_match": tail_match,
        "db_jsonl_in_sync": in_sync,
        "parity_status": parity_status,
        "last_ingest_utc": state_map.get("last_ingest_utc") or "",
        "jsonl_mirror_error": state_map.get("jsonl_mirror_error") or "",
    }


def get_recent_quarantine(limit: int = 50) -> List[Dict[str, Any]]:
    with _db_lock:
        try:
            conn = get_db_connection()
            rows = conn.execute(
                "SELECT * FROM round_quarantine ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)
            ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_recent_quarantine error: {e}")
            return []


def get_recent_audit_events(limit: int = 50) -> List[Dict[str, Any]]:
    with _db_lock:
        try:
            conn = get_db_connection()
            rows = conn.execute(
                "SELECT * FROM round_integrity_audit ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)
            ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_recent_audit_events error: {e}")
            return []


def get_canonical_rounds(limit: int = 100) -> List[Dict[str, Any]]:
    """Return canonical rounds from SQLite in chronological order (oldest -> newest)."""
    with _db_lock:
        try:
            conn = get_db_connection()
            if limit and int(limit) > 0:
                rows = conn.execute(
                    "SELECT * FROM rounds ORDER BY round_number DESC LIMIT ?", (int(limit),)
                ).fetchall()
                return [dict(r) for r in reversed(rows)]
            rows = conn.execute("SELECT * FROM rounds ORDER BY round_number ASC").fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_canonical_rounds error: {e}")
            return []


def insert_prediction(round_no: int, signal: str, stake: float, reason: str, T: int, M: int, disparity: float = 0.0):
    """Records signal and strategy predictions."""
    with _db_lock:
        try:
            conn = get_db_connection()
            conn.execute(
                """INSERT INTO predictions
                   (round_number, timestamp, signal, stake, reason, T, M, disparity)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (round_no, _utc_now_str(), signal, stake, reason, T, M, disparity),
            )
        except Exception as e:
            logger.error(f"❌ [SQLite DB] insert_prediction error: {e}")
            _reset_thread_conn()


def insert_bet(round_no: int, panel_index: int, stake: float, target_multiplier: float, outcome: str, profit: float, step: int):
    """Records placed bet details with deduplication guard."""
    with _db_lock:
        try:
            conn = get_db_connection()
            _begin_immediate_with_retry(conn)
            try:
                c = conn.cursor()
                existing = c.execute(
                    "SELECT id FROM bets WHERE round_number=? AND panel_index=?", (round_no, panel_index)
                ).fetchone()
                if existing:
                    c.execute(
                        """UPDATE bets SET stake=?, target_multiplier=?, outcome=?, profit=?, step=?, timestamp=? WHERE id=?""",
                        (stake, target_multiplier, outcome, profit, step, _utc_now_str(), existing[0]),
                    )
                else:
                    c.execute(
                        """INSERT INTO bets
                           (round_number, timestamp, panel_index, stake, target_multiplier, outcome, profit, step)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (round_no, _utc_now_str(), panel_index, stake, target_multiplier, outcome, profit, step),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        except Exception as e:
            logger.error(f"❌ [SQLite DB] insert_bet error: {e}")
            _reset_thread_conn()


def update_bet_outcome(round_no: int, outcome: str, profit: float):
    """Updates pending bet outcome."""
    with _db_lock:
        try:
            conn = get_db_connection()
            conn.execute(
                "UPDATE bets SET outcome=?, profit=? WHERE round_number=? AND outcome='pending'",
                (outcome, profit, round_no),
            )
        except Exception as e:
            logger.error(f"❌ [SQLite DB] update_bet_outcome error: {e}")
            _reset_thread_conn()


def log_session_metric(session_profit: float, win_rate: float, total_bets: int, wins: int, losses: int, max_drawdown: float, sharpe_ratio: float, T: int, M: int):
    """Logs session KPI snapshot."""
    with _db_lock:
        try:
            conn = get_db_connection()
            conn.execute(
                """INSERT INTO session_metrics
                   (timestamp, session_profit, win_rate, total_bets, wins, losses, max_drawdown, sharpe_ratio, T, M)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (_utc_now_str(), session_profit, win_rate, total_bets, wins, losses, max_drawdown, sharpe_ratio, T, M),
            )
        except Exception as e:
            logger.error(f"❌ [SQLite DB] log_session_metric error: {e}")


def get_recent_crashes(limit: int = 1000, *, allow_jsonl_fallback: bool = True):
    """
    Fetches recent canonical crash multipliers from SQLite.
    Only falls back to JSONL when SQLite is completely empty (never mixes sources!).
    """
    crashes: List[float] = []
    with _db_lock:
        try:
            conn = get_db_connection()
            rows = conn.execute(
                "SELECT crash_multiplier FROM rounds ORDER BY round_number DESC LIMIT ?", (limit,)
            ).fetchall()
            crashes = [float(r["crash_multiplier"]) for r in reversed(rows) if r["crash_multiplier"] is not None]
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_recent_crashes error: {e}")

    if crashes:
        return crashes
    if not allow_jsonl_fallback:
        return []

    # Read-only fallback ONLY when SQLite is completely empty.
    try:
        candidate_paths = [
            str(rounds_path()),
            str(PROJECT_ROOT / "round_data" / "all_rounds.jsonl"),
            str(PROJECT_ROOT / "all_rounds.jsonl"),
        ]
        for p in candidate_paths:
            if os.path.exists(p) and os.path.getsize(p) > 0:
                logger.warning("⚠️ [SQLite DB] Rounds table is empty; serving read-only fallback from %s", p)
                file_crashes: List[float] = []
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        s = line.strip()
                        if not s:
                            continue
                        try:
                            rec = json.loads(s)
                            ok, mv, _ = _validate_multiplier(_extract_mult_raw(rec))
                            if ok and mv is not None:
                                file_crashes.append(mv)
                        except Exception:
                            pass
                if file_crashes:
                    return file_crashes[-limit:] if limit else file_crashes
    except Exception as fallback_err:
        logger.debug(f"JSONL crash fallback error: {fallback_err}")

    return crashes


def get_performance_summary(days: int = 1):
    """Returns aggregated performance for Telegram daily summaries or Dashboard."""
    with _db_lock:
        try:
            conn = get_db_connection()
            row = conn.execute(
                """SELECT
                    COUNT(*) as total_bets,
                    SUM(CASE WHEN profit > 0 THEN 1 ELSE 0 END) as wins,
                    SUM(CASE WHEN profit < 0 THEN 1 ELSE 0 END) as losses,
                    SUM(profit) as total_profit,
                    AVG(profit) as avg_profit
                   FROM bets
                   WHERE datetime(replace(timestamp, 'T', ' ')) >= datetime('now', '-' || ? || ' days')
                     AND outcome != 'pending' """,
                (days,),
            ).fetchone()
            if row and row["total_bets"]:
                return dict(row)
            return {"total_bets": 0, "wins": 0, "losses": 0, "total_profit": 0.0, "avg_profit": 0.0}
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_performance_summary error: {e}")
            return {"total_bets": 0, "wins": 0, "losses": 0, "total_profit": 0.0, "avg_profit": 0.0}


def get_recent_rounds(limit: int = 100):
    """Fetches recent canonical round records from SQLite (newest first)."""
    with _db_lock:
        try:
            conn = get_db_connection()
            rows = conn.execute(
                "SELECT * FROM rounds ORDER BY round_number DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_recent_rounds error: {e}")
            return []


def get_recent_predictions(limit: int = 100):
    """Fetches recent prediction records from SQLite."""
    with _db_lock:
        try:
            conn = get_db_connection()
            rows = conn.execute(
                "SELECT * FROM predictions ORDER BY round_number DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_recent_predictions error: {e}")
            return []


def get_recent_bets(limit: int = 100):
    """Fetches recent bet records from SQLite."""
    with _db_lock:
        try:
            conn = get_db_connection()
            rows = conn.execute(
                "SELECT * FROM bets ORDER BY round_number DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_recent_bets error: {e}")
            return []
