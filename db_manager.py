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
import shutil
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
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
_NAIROBI_TZ = timezone(timedelta(hours=3))
_LEGACY_DUPE_PRONE_SOURCES = frozenset({
    "dom_observer",
    "dom_salvage",
    "dom_poll_watchdog",
    "ws_crash_fastpath",
    "reconciled_interior",
    "reconciled_tail",
    "recovery_salvage",
    "startup_salvage",
    "history_strip_startup",
    "WS",
    "unknown",
    "",
})

# Lower rank = higher authority when collapsing duplicate records
SOURCE_PRIORITY: Dict[str, int] = {
    "history_strip": 0,
    "ws_crash_fastpath": 1,
    "dom_observer": 2,
    "dom_poll_watchdog": 3,
    "history_strip_catchup": 4,
    "dom_salvage": 5,
    "recovery_salvage": 6,
    "history_strip_startup": 6,
    "startup_salvage": 6,
    "reconciled_interior": 7,
    "reconciled_tail": 8,
    "manual_test_ingest": 90,
}

STATUS_PRIORITY: Dict[str, int] = {
    "LIVE": 0,
    "RECONCILED": 1,
    "CATCHUP": 2,
    "RECOVERED": 2,
    "SIMULATED": 3,
    "LEGACY_UNVERIFIED": 4,
}

RECOVERED_ORIGINS = frozenset({
    "RECOVERED_STARTUP",
    "RECOVERED_CATCHUP",
    "RECOVERED_SALVAGE",
    "RECOVERED_MULT_ONLY",
})
_STARTUP_SOURCES = frozenset({"startup_salvage", "history_strip_startup", "startup_container"})
_CATCHUP_SOURCES = frozenset({"history_strip_catchup"})
_SALVAGE_SOURCES = frozenset({
    "recovery_salvage",
    "dom_salvage",
    "reconciled_interior",
    "reconciled_tail",
})

_TELEMETRY_INT_KEYS = (
    "player_count_peak",
    "player_count_final",
    "total_bets_placed",
    "bets_won",
    "bets_lost",
)


def classify_round_origin(rec: Dict[str, Any]) -> Dict[str, Any]:
    """
    Classify a round record's provenance so backtests, features, dashboards, and cleaners
    know immediately whether it is a live-verified round or a recovered/multiplier-only round.

    Never fabricates telemetry. A round is classified as `telemetry_mode='multiplier_only'`
    when all numeric telemetry columns are missing (None / "").
    """
    src = str(rec.get("crash_detected_source") or rec.get("source") or "").strip()
    status = str(rec.get("integrity_status") or "").strip().upper()
    explicit_origin = str(rec.get("round_origin") or "").strip().upper()
    is_catchup = bool(rec.get("is_catchup") or src in _CATCHUP_SOURCES or src.startswith("history_strip_catchup"))
    is_startup = bool(rec.get("is_startup_salvage") or src in _STARTUP_SOURCES or explicit_origin == "RECOVERED_STARTUP")
    is_salvage = bool(
        rec.get("reconciled_gap")
        or src in _SALVAGE_SOURCES
        or src.startswith("reconciled")
        or status == "RECONCILED"
        or explicit_origin == "RECOVERED_SALVAGE"
    )

    present_int_count = sum(1 for k in _TELEMETRY_INT_KEYS if _safe_int_or_none(rec.get(k)) is not None)
    # Historical catch-up rows sometimes stored literal 0 for all telemetry fields instead of NULL.
    nonzero_int_count = sum(
        1 for k in _TELEMETRY_INT_KEYS
        if (_safe_int_or_none(rec.get(k)) or 0) > 0
    )
    has_start = bool(rec.get("round_start_time") not in (None, ""))
    dur_val = _safe_float_or_none(rec.get("round_duration_seconds") if rec.get("round_duration_seconds") not in (None, "") else rec.get("duration"))
    has_real_dur = dur_val is not None and dur_val > 0.0

    if present_int_count == 0 and not has_start and not has_real_dur:
        telemetry_mode = "multiplier_only"
    elif (is_catchup or is_startup or is_salvage) and nonzero_int_count == 0 and not has_start and not has_real_dur:
        telemetry_mode = "multiplier_only"
    elif present_int_count >= 3 and (has_start or has_real_dur):
        telemetry_mode = "full"
    else:
        telemetry_mode = "partial"

    if is_startup:
        origin = "RECOVERED_STARTUP"
    elif is_catchup or explicit_origin == "RECOVERED_CATCHUP":
        origin = "RECOVERED_CATCHUP"
    elif is_salvage:
        origin = "RECOVERED_SALVAGE"
    elif telemetry_mode == "multiplier_only" or explicit_origin == "RECOVERED_MULT_ONLY":
        origin = "RECOVERED_MULT_ONLY"
    elif not src or src == "legacy_unknown" or status == "LEGACY_UNVERIFIED":
        origin = "LEGACY_UNVERIFIED"
    elif status == "SIMULATED" or src == "manual_test_ingest":
        origin = "SIMULATED"
    else:
        origin = "LIVE_VERIFIED"

    is_recovered = origin in RECOVERED_ORIGINS or bool(rec.get("is_recovered"))
    ok_mult, _, _ = _validate_multiplier(_extract_mult_raw(rec))
    return {
        "round_origin": origin,
        "is_recovered": is_recovered,
        "telemetry_mode": telemetry_mode,
        "backtest_eligible": bool(ok_mult),
        "telemetry_eligible": bool(ok_mult and not is_recovered and telemetry_mode != "multiplier_only"),
    }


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


def _parse_record_dt_nairobi_fallback(val: Any) -> Optional[datetime]:
    """Parse ISO-8601, compact YYYYMMDD_HHMMSS (Nairobi default), or Unix epoch into UTC datetime."""
    if val is None or val == "" or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        if not math.isfinite(float(val)) or float(val) <= 0:
            return None
        try:
            return datetime.fromtimestamp(float(val), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    return normalize_utc_dt(val, default_tz=_NAIROBI_TZ)


def _extract_record_dt_robust(rec: Dict[str, Any]) -> Optional[datetime]:
    for key in ("round_end_time", "timestamp"):
        dt = _parse_record_dt_nairobi_fallback(rec.get(key))
        if dt is not None:
            return dt
    return None


def _source_rank(src: Any) -> int:
    return SOURCE_PRIORITY.get(str(src or "").strip(), 99)


def _status_rank(status: Any) -> int:
    return STATUS_PRIORITY.get(str(status or "").strip().upper(), 99)


def _telemetry_completeness(rec: Dict[str, Any]) -> int:
    """Count non-empty authoritative identity and telemetry fields (higher = richer record)."""
    score = 0
    for k in ("server_round_id", "strip_event_id", "round_event_id", "round_start_time"):
        v = rec.get(k)
        if v is not None and str(v).strip() != "":
            score += 2 if k in ("server_round_id", "strip_event_id") else 1
    for k in _TELEMETRY_INT_KEYS:
        if _safe_int_or_none(rec.get(k)) is not None:
            score += 1
    if _safe_float_or_none(rec.get("round_duration_seconds") or rec.get("duration")) is not None:
        score += 1
    return score


def better_round_record(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """
    Return True if record `a` should be preferred over `b` during dedup collapse.
    Priority: live non-recovered over blank recovered -> authoritative source ->
    integrity_status -> telemetry completeness -> newer timestamp -> later original line.
    """
    oa = classify_round_origin(a)
    ob = classify_round_origin(b)
    if oa["is_recovered"] != ob["is_recovered"]:
        return not oa["is_recovered"]

    ra = _source_rank(_extract_source(a, default="unknown"))
    rb = _source_rank(_extract_source(b, default="unknown"))
    if ra != rb:
        return ra < rb

    sa = _status_rank(a.get("integrity_status"))
    sb = _status_rank(b.get("integrity_status"))
    if sa != sb:
        return sa < sb

    ca = _telemetry_completeness(a)
    cb = _telemetry_completeness(b)
    if ca != cb:
        return ca > cb

    ta = _extract_record_dt_robust(a)
    tb = _extract_record_dt_robust(b)
    if ta is not None and tb is not None and abs((ta - tb).total_seconds()) > 0.01:
        return ta > tb

    return int(a.get("_line_no") or 0) > int(b.get("_line_no") or 0)


def harmonize_round_record(
    rec: Dict[str, Any],
    *,
    assigned_round_number: Optional[int] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """
    Normalize missing/inconsistent fields harmoniously WITHOUT fabricating rounds or telemetry:
      - Normalizes empty strings "" -> None for numeric telemetry (missing != zero!).
      - Normalizes `round_end_time` to UTC ISO-8601 when parseable from `timestamp` (or vice-versa).
      - Derives `round_duration_seconds` ONLY when both real start & end timestamps exist.
      - Infers honest `crash_detected_source` / `integrity_status` (never faking `history_strip`).
      - Generates deterministic `round_event_id` if missing.
    Returns (harmonized_copy, missing_fields_list).
    """
    out = dict(rec)
    out.pop("_line_no", None)
    missing: List[str] = []

    if assigned_round_number is not None:
        out["round_number"] = int(assigned_round_number)

    ok, mult, _ = _validate_multiplier(_extract_mult_raw(out))
    if ok and mult is not None:
        out["crash_multiplier"] = round(float(mult), 4) if abs(mult - round(mult, 2)) > 0.0001 else round(float(mult), 2)
    else:
        missing.append("crash_multiplier")

    # Normalize timestamps transparently
    end_dt = _parse_record_dt_nairobi_fallback(out.get("round_end_time"))
    ts_dt = _parse_record_dt_nairobi_fallback(out.get("timestamp"))
    eff_end_dt = end_dt or ts_dt
    if eff_end_dt is not None:
        if end_dt is None:
            out["round_end_time"] = eff_end_dt.isoformat(timespec="microseconds")
        if out.get("timestamp") in (None, ""):
            out["timestamp"] = eff_end_dt.astimezone(_NAIROBI_TZ).strftime("%Y%m%d_%H%M%S")
    else:
        missing.append("timestamp")

    start_dt = _parse_record_dt_nairobi_fallback(out.get("round_start_time"))
    if start_dt is not None:
        out["round_start_time"] = start_dt.isoformat(timespec="microseconds")
    else:
        missing.append("round_start_time")

    dur_raw = out.get("round_duration_seconds")
    if dur_raw in (None, ""):
        dur_raw = out.get("duration")
    dur_val = _safe_float_or_none(dur_raw)
    if dur_val is None and start_dt is not None and eff_end_dt is not None:
        delta = (eff_end_dt - start_dt).total_seconds()
        if 0.0 <= delta <= 3600.0:
            dur_val = round(delta, 2)
    if dur_val is not None and dur_val >= 0.0:
        out["round_duration_seconds"] = dur_val
    else:
        out["round_duration_seconds"] = None
        missing.append("round_duration_seconds")

    # Empty string -> None for numeric telemetry (missing != zero)
    for k in _TELEMETRY_INT_KEYS:
        val = _safe_int_or_none(out.get(k))
        out[k] = val
        if val is None:
            missing.append(k)
    for k in ("total_win_peak_kes", "total_win_at_crash_kes"):
        if k in out and out[k] == "":
            out[k] = None

    # Honest source & integrity status inference
    src = str(out.get("crash_detected_source") or out.get("source") or "").strip()
    if not src:
        src = "legacy_unknown"
        missing.append("crash_detected_source")
    out["crash_detected_source"] = src

    is_catchup = bool(out.get("is_catchup") or src.startswith("history_strip_catchup"))
    out["is_catchup"] = is_catchup
    status = str(out.get("integrity_status") or "").strip()
    if not status:
        if is_catchup:
            status = "CATCHUP"
        elif out.get("reconciled_gap") or src.startswith("reconciled") or src == "recovery_salvage":
            status = "RECONCILED"
        elif src == "history_strip":
            status = "LIVE"
        elif src == "manual_test_ingest":
            status = "SIMULATED"
        else:
            status = "LEGACY_UNVERIFIED"
    out["integrity_status"] = status

    # Strip empty identity strings cleanly
    srv_id = str(out.get("server_round_id") or "").strip() or None
    strip_id = str(out.get("strip_event_id") or "").strip() or None
    eid = str(out.get("round_event_id") or "").strip() or None
    out["server_round_id"] = srv_id
    out["strip_event_id"] = strip_id
    if not eid:
        rn = _safe_int_or_none(out.get("round_number")) or 0
        ts_basis = out.get("round_end_time") or out.get("timestamp") or ""
        m_basis = f"{float(mult):.6f}" if (ok and mult is not None) else "none"
        eid = hashlib.sha256(f"harm|{rn}|{srv_id or ''}|{strip_id or ''}|{ts_basis}|{m_basis}".encode("utf-8")).hexdigest()
    out["round_event_id"] = eid

    origin_info = classify_round_origin(out)
    out["round_origin"] = origin_info["round_origin"]
    out["is_recovered"] = origin_info["is_recovered"]
    out["telemetry_mode"] = origin_info["telemetry_mode"]
    out["backtest_eligible"] = origin_info["backtest_eligible"]
    out["telemetry_eligible"] = origin_info["telemetry_eligible"]
    if out["integrity_status"] == "LEGACY_UNVERIFIED" and origin_info["round_origin"] == "RECOVERED_STARTUP":
        out["integrity_status"] = "RECOVERED"

    if missing:
        out["missing_fields"] = missing
    else:
        out.pop("missing_fields", None)
    return out, missing


def detect_sequence_gaps(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Detect gaps in round_number sequence WITHOUT fabricating fake multiplier rows.
    Returns list of explicit gap descriptors sorted by round_number.
    """
    numbered = []
    for r in records:
        rn = _safe_int_or_none(r.get("round_number"))
        if rn is not None and rn > 0:
            numbered.append((rn, r))
    numbered.sort(key=lambda item: item[0])

    gaps: List[Dict[str, Any]] = []
    for (prev_rn, prev_rec), (curr_rn, curr_rec) in zip(numbered, numbered[1:]):
        diff = curr_rn - prev_rn
        if diff > 1:
            t_prev = _extract_record_dt_robust(prev_rec)
            t_curr = _extract_record_dt_robust(curr_rec)
            dt_sec = round((t_curr - t_prev).total_seconds(), 2) if (t_prev and t_curr) else None
            gaps.append({
                "prev_round_number": prev_rn,
                "next_round_number": curr_rn,
                "missing_count": diff - 1,
                "time_delta_seconds": dt_sec,
            })
    return gaps


def _write_jsonl_atomic(path: str, lines: List[str]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        for line in lines:
            f.write(line + "\n")
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp_path, path)


def audit_and_clean_jsonl(
    input_path: str,
    output_path: Optional[str] = None,
    removed_path: Optional[str] = None,
    *,
    unreadable_path: Optional[str] = None,
    window_sec: float = 20.0,
    mult_tol: float = 0.005,
    dry_run: bool = True,
    apply_in_place: bool = False,
    harmonize: bool = True,
    reindex: bool = False,
) -> Dict[str, Any]:
    """
    Robust, non-destructive auditor & cleaner for historical all_rounds.jsonl files.

    Stages (adopting clean_log_v2 strengths while fixing its winner-drop & BOM bugs):
      1. UTF-8-BOM safe read + exact SHA-256 payload dedup + separate unreadable quarantine.
      2. Strict multiplier & timestamp validation (invalid rows quarantined, never fabricated).
      3. Collapse duplicate `round_number` collisions keeping the BEST record (source priority,
         integrity_status, telemetry completeness).
      4. Stable chronological sort + bug-free near-duplicate collapse honoring `window_sec`
         and `mult_tol` — replacing the worse record in-place if the incoming record is better!
         NEVER collapses rows with distinct `server_round_id`, `strip_event_id`, or `history_strip*`.
      5. Harmonize missing fields (`""` -> `None`, UTC timestamps, derived durations only from
         real start/end times, deterministic `round_event_id`) and report `sequence_gaps`.
      6. Optional race-checked atomic replace (`apply_in_place=True`) with timestamped backup.
         Unreadable rows stay strictly quarantined in `unreadable_path` (NEVER mixed back in).
    """
    if not input_path or not os.path.isfile(input_path):
        return {
            "input_path": input_path,
            "output_path": output_path,
            "removed_path": removed_path,
            "unreadable_path": unreadable_path,
            "window_sec": float(window_sec),
            "mult_tol": float(mult_tol),
            "dry_run": bool(dry_run),
            "total_lines": 0,
            "kept_count": 0,
            "removed_count": 0,
            "malformed_count": 0,
            "missing_field_counts": {},
            "sequence_gaps": [],
            "removed_by_reason": {},
            "top_writer_pairs": {},
            "backup_path": None,
            "error": "input_not_found",
        }

    if not dry_run and not apply_in_place:
        if output_path and os.path.abspath(output_path) == os.path.abspath(input_path):
            raise ValueError("Refusing to overwrite input_path without apply_in_place=True.")
        if removed_path and os.path.abspath(removed_path) == os.path.abspath(input_path):
            raise ValueError("Refusing to overwrite input_path with removed_path.")

    before_stat = os.stat(input_path)
    exact_seen: set[str] = set()
    total_lines = 0
    malformed_count = 0
    reason_counts: Counter = Counter()
    pair_counts: Counter = Counter()
    unreadable_entries: List[str] = []
    removed_entries: List[Dict[str, Any]] = []
    readable_rows: List[Tuple[Optional[datetime], int, float, str, Optional[int], Dict[str, Any]]] = []

    with open(input_path, "r", encoding="utf-8-sig", errors="replace") as f:
        for line_idx, raw_line in enumerate(f, start=1):
            line = raw_line.strip()
            if not line:
                continue
            total_lines += 1

            payload_hash = hashlib.sha256(line.encode("utf-8")).hexdigest()
            if payload_hash in exact_seen:
                reason_counts["exact_duplicate_payload"] += 1
                pair_counts["exact -> exact"] += 1
                removed_entries.append({
                    "line": line_idx,
                    "reason": "exact_duplicate_payload",
                    "writer_pair": "exact -> exact",
                    "raw": line[:1000],
                })
                continue
            exact_seen.add(payload_hash)

            try:
                rec = json.loads(line)
                if not isinstance(rec, dict):
                    raise ValueError("record_not_dict")
            except Exception:
                malformed_count += 1
                reason_counts["malformed_json"] += 1
                pair_counts["none -> malformed"] += 1
                unreadable_entries.append(json.dumps({
                    "line": line_idx,
                    "reason": "malformed_json",
                    "raw": line[:1500],
                }, ensure_ascii=False))
                continue

            src = _extract_source(rec, default="legacy_unknown")
            ok, mult, mult_err = _validate_multiplier(_extract_mult_raw(rec))
            rec_dt = _extract_record_dt_robust(rec)

            if not ok or mult is None:
                reason = f"invalid_multiplier:{mult_err}"
                reason_counts[reason] += 1
                pair_counts[f"none -> {src}"] += 1
                unreadable_entries.append(json.dumps({
                    "line": line_idx,
                    "reason": reason,
                    "record": rec,
                }, ensure_ascii=False))
                continue

            rec["_line_no"] = line_idx
            rn = _safe_int_or_none(rec.get("round_number") or rec.get("round_id"))
            readable_rows.append((rec_dt, line_idx, mult, src, rn, rec))

    # Stage 1: collapse duplicate round_number collisions keeping the BETTER record
    by_rn: Dict[int, Tuple[Optional[datetime], int, float, str, Optional[int], Dict[str, Any]]] = {}
    no_rn: List[Tuple[Optional[datetime], int, float, str, Optional[int], Dict[str, Any]]] = []
    for item in readable_rows:
        rec_dt, line_idx, mult, src, rn, rec = item
        if rn is None or rn <= 0:
            no_rn.append(item)
            continue
        if rn not in by_rn:
            by_rn[rn] = item
        else:
            prev_item = by_rn[rn]
            if better_round_record(rec, prev_item[5]):
                loser = prev_item
                by_rn[rn] = item
            else:
                loser = item
            wp = f"{prev_item[3]} -> {src}"
            reason_counts["duplicate_round_number"] += 1
            pair_counts[wp] += 1
            lrec = dict(loser[5])
            lrec.pop("_line_no", None)
            removed_entries.append({
                "line": loser[1],
                "reason": "duplicate_round_number",
                "writer_pair": wp,
                "matched_round_number": rn,
                "record": lrec,
            })

    # Stage 2: stable chronological sort (missing timestamps sink deterministically to end by line)
    combined = list(by_rn.values()) + no_rn
    combined.sort(key=lambda r: (0 if r[0] is not None else 1, r[0].timestamp() if r[0] is not None else 0.0, r[1]))

    # Stage 3: identity dedup + bug-free near-duplicate collapse (replaces loser in-place!)
    seen_server_ids: Dict[str, int] = {}
    seen_strip_ids: Dict[str, int] = {}
    seen_event_ids: Dict[str, int] = {}
    kept_items: List[Tuple[Optional[datetime], int, float, str, Optional[int], Dict[str, Any]]] = []

    def _register_ids(idx: int, rec: Dict[str, Any]) -> None:
        sid = str(rec.get("server_round_id") or "").strip()
        strip_id = str(rec.get("strip_event_id") or "").strip()
        eid = str(rec.get("round_event_id") or "").strip()
        if sid:
            seen_server_ids[sid] = idx
        if strip_id:
            seen_strip_ids[strip_id] = idx
        if eid:
            seen_event_ids[eid] = idx

    def _record_removal(loser_item, winner_item, reason: str) -> None:
        wp = f"{winner_item[3]} -> {loser_item[3]}"
        reason_counts[reason] += 1
        pair_counts[wp] += 1
        lrec = dict(loser_item[5])
        lrec.pop("_line_no", None)
        removed_entries.append({
            "line": loser_item[1],
            "reason": reason,
            "writer_pair": wp,
            "matched_round_number": winner_item[4],
            "record": lrec,
        })

    for item in combined:
        rec_dt, line_idx, mult, src, rn, rec = item
        sid = str(rec.get("server_round_id") or "").strip()
        strip_id = str(rec.get("strip_event_id") or "").strip()
        eid = str(rec.get("round_event_id") or "").strip()

        id_hit_idx: Optional[int] = None
        id_reason = ""
        if sid and sid in seen_server_ids:
            id_hit_idx, id_reason = seen_server_ids[sid], "duplicate_server_round_id"
        elif strip_id and strip_id in seen_strip_ids:
            id_hit_idx, id_reason = seen_strip_ids[strip_id], "duplicate_strip_event_id"
        elif eid and eid in seen_event_ids:
            id_hit_idx, id_reason = seen_event_ids[eid], "duplicate_round_event_id"

        if id_hit_idx is not None:
            prev_item = kept_items[id_hit_idx]
            if better_round_record(rec, prev_item[5]):
                kept_items[id_hit_idx] = item
                _register_ids(id_hit_idx, rec)
                _record_removal(prev_item, item, id_reason)
            else:
                _record_removal(item, prev_item, id_reason)
            continue

        # Near-duplicate collapse against immediate chronological predecessor
        if kept_items and window_sec > 0:
            prev_item = kept_items[-1]
            prev_dt, _, prev_mult, prev_src, _, prev_rec = prev_item
            prev_sid = str(prev_rec.get("server_round_id") or "").strip()
            prev_strip = str(prev_rec.get("strip_event_id") or "").strip()
            distinct_sid = bool(sid and prev_sid and sid != prev_sid)
            distinct_strip = bool(strip_id and prev_strip and strip_id != prev_strip)
            both_strip_auth = _is_strip_authoritative_source(src) and _is_strip_authoritative_source(prev_src)

            if (
                not distinct_sid
                and not distinct_strip
                and not _is_strip_authoritative_source(src)
                and not both_strip_auth
                and rec_dt is not None
                and prev_dt is not None
                and abs((rec_dt - prev_dt).total_seconds()) < window_sec
                and abs(mult - prev_mult) <= mult_tol
            ):
                if better_round_record(rec, prev_rec):
                    kept_items[-1] = item
                    _register_ids(len(kept_items) - 1, rec)
                    _record_removal(prev_item, item, "near_duplicate_same_mult")
                else:
                    _record_removal(item, prev_item, "near_duplicate_same_mult")
                continue

        kept_items.append(item)
        _register_ids(len(kept_items) - 1, rec)

    # Stage 4: harmonize missing fields cleanly & detect sequence gaps (no fake rounds!)
    missing_counts: Counter = Counter()
    origin_counts: Counter = Counter()
    recovered_count = 0
    final_records: List[Dict[str, Any]] = []
    for idx, (_, _, _, _, rn, rec) in enumerate(kept_items, start=1):
        working = dict(rec)
        if reindex:
            orig_rn = _safe_int_or_none(working.get("round_number"))
            if orig_rn is not None and orig_rn != idx:
                working["original_round_number"] = orig_rn
            working["round_number"] = idx
        if harmonize:
            clean_rec, miss_list = harmonize_round_record(working)
            for mf in miss_list:
                missing_counts[mf] += 1
        else:
            clean_rec = dict(working)
            clean_rec.pop("_line_no", None)
            origin_info = classify_round_origin(clean_rec)
            clean_rec.setdefault("round_origin", origin_info["round_origin"])
            clean_rec.setdefault("is_recovered", origin_info["is_recovered"])
            clean_rec.setdefault("telemetry_mode", origin_info["telemetry_mode"])
        origin_counts[str(clean_rec.get("round_origin") or "LEGACY_UNVERIFIED")] += 1
        if clean_rec.get("is_recovered"):
            recovered_count += 1
        final_records.append(clean_rec)

    seq_gaps = detect_sequence_gaps(final_records)
    backup_path: Optional[str] = None
    removed_count = len(removed_entries) + len(unreadable_entries)

    if not dry_run or apply_in_place:
        clean_lines = [json.dumps(r, ensure_ascii=False) for r in final_records]
        removed_lines = [json.dumps(r, ensure_ascii=False) for r in removed_entries]

        target_rem = removed_path or f"{input_path}.removed.jsonl"
        target_unr = unreadable_path or f"{input_path}.unreadable.jsonl"
        _write_jsonl_atomic(target_rem, removed_lines)
        if unreadable_entries:
            _write_jsonl_atomic(target_unr, unreadable_entries)

        if apply_in_place:
            after_stat = os.stat(input_path)
            if (after_stat.st_size, after_stat.st_mtime_ns) != (before_stat.st_size, before_stat.st_mtime_ns):
                raise RuntimeError("Log file changed while cleaning; stop scraper and re-run.")
            base, ext = os.path.splitext(input_path)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = f"{base}_backup_{stamp}{ext or '.jsonl'}"
            shutil.copy2(input_path, backup_path)
            _write_jsonl_atomic(input_path, clean_lines)
            output_path = input_path
        elif output_path:
            _write_jsonl_atomic(output_path, clean_lines)

        removed_path = target_rem
        if unreadable_entries:
            unreadable_path = target_unr

    return {
        "input_path": input_path,
        "output_path": output_path,
        "removed_path": removed_path,
        "unreadable_path": unreadable_path,
        "backup_path": backup_path,
        "window_sec": float(window_sec),
        "mult_tol": float(mult_tol),
        "dry_run": bool(dry_run and not apply_in_place),
        "applied_in_place": bool(apply_in_place),
        "reindexed": bool(reindex),
        "total_lines": total_lines,
        "kept_count": len(final_records),
        "recovered_count": recovered_count,
        "origin_counts": dict(origin_counts),
        "removed_count": removed_count,
        "unreadable_count": len(unreadable_entries),
        "malformed_count": malformed_count,
        "missing_field_counts": dict(missing_counts),
        "sequence_gaps": seq_gaps,
        "sequence_gap_count": len(seq_gaps),
        "removed_by_reason": dict(reason_counts),
        "top_writer_pairs": dict(pair_counts.most_common(12)),
    }


def clean_database_rounds(
    *,
    dry_run: bool = True,
    window_sec: float = 3.5,
    mult_tol: float = 0.005,
    reindex: bool = False,
    mirror_jsonl_path: Optional[str] = None,
    backup_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Inspect and clean leaked duplicate, invalid, or unharmonized records directly inside
    the authoritative SQLite `rounds` table — harmoniously handling missing data and
    logging sequence gaps without fabricating fake multiplier rounds.

    When `dry_run=False`:
      - Creates a consistent SQLite backup using `conn.backup(...)`.
      - Runs inside `BEGIN IMMEDIATE` atomically.
      - Quarantines every removed row into `round_quarantine` with `reason` and `writer_pair`.
      - Logs `DB_CLEANUP` and `SEQUENCE_GAP` events into `round_integrity_audit`.
      - Harmonizes missing telemetry (`""` -> `NULL`, UTC timestamps, derived durations,
        deterministic `round_event_id`) and optionally re-indexes (`original_round_number` kept).
      - Optionally regenerates the downstream JSONL mirror atomically so parity is `in_sync`.
    """
    with _db_lock:
        conn = get_db_connection()
        rows = [dict(r) for r in conn.execute("SELECT * FROM rounds ORDER BY round_number ASC").fetchall()]

    if not rows:
        return {
            "dry_run": bool(dry_run),
            "total_rows": 0,
            "kept_count": 0,
            "removed_count": 0,
            "harmonized_count": 0,
            "sequence_gaps": [],
            "sequence_gap_count": 0,
            "missing_field_counts": {},
            "removed_by_reason": {},
            "top_writer_pairs": {},
            "backup_path": None,
            "mirror_synced": False,
        }

    # Wrap rows with chronological sort key & original line index
    indexed: List[Tuple[Optional[datetime], int, float, str, Optional[int], Dict[str, Any]]] = []
    removed_items: List[Tuple[Dict[str, Any], str, Optional[int], str]] = []  # (rec, reason, matched_rn, matched_src)
    reason_counts: Counter = Counter()
    pair_counts: Counter = Counter()

    for line_idx, rec in enumerate(rows, start=1):
        rec_copy = dict(rec)
        rec_copy["_line_no"] = line_idx
        src = _extract_source(rec_copy, default="legacy_unknown")
        ok, mult, mult_err = _validate_multiplier(_extract_mult_raw(rec_copy))
        if not ok or mult is None:
            reason = f"invalid_multiplier:{mult_err}"
            reason_counts[reason] += 1
            pair_counts[f"none -> {src}"] += 1
            removed_items.append((rec_copy, reason, None, ""))
            continue
        dt = _extract_record_dt_robust(rec_copy)
        rn = _safe_int_or_none(rec_copy.get("round_number"))
        indexed.append((dt, line_idx, mult, src, rn, rec_copy))

    indexed.sort(key=lambda r: (0 if r[0] is not None else 1, r[0].timestamp() if r[0] is not None else 0.0, r[1]))

    seen_server_ids: Dict[str, int] = {}
    seen_strip_ids: Dict[str, int] = {}
    seen_event_ids: Dict[str, int] = {}
    kept_items: List[Tuple[Optional[datetime], int, float, str, Optional[int], Dict[str, Any]]] = []

    def _reg(idx: int, rec: Dict[str, Any]) -> None:
        sid = str(rec.get("server_round_id") or "").strip()
        strip_id = str(rec.get("strip_event_id") or "").strip()
        eid = str(rec.get("round_event_id") or "").strip()
        if sid:
            seen_server_ids[sid] = idx
        if strip_id:
            seen_strip_ids[strip_id] = idx
        if eid:
            seen_event_ids[eid] = idx

    for item in indexed:
        dt, _, mult, src, rn, rec = item
        sid = str(rec.get("server_round_id") or "").strip()
        strip_id = str(rec.get("strip_event_id") or "").strip()
        eid = str(rec.get("round_event_id") or "").strip()

        hit_idx: Optional[int] = None
        hit_reason = ""
        if sid and sid in seen_server_ids:
            hit_idx, hit_reason = seen_server_ids[sid], "duplicate_server_round_id"
        elif strip_id and strip_id in seen_strip_ids:
            hit_idx, hit_reason = seen_strip_ids[strip_id], "duplicate_strip_event_id"
        elif eid and eid in seen_event_ids:
            hit_idx, hit_reason = seen_event_ids[eid], "duplicate_round_event_id"

        if hit_idx is not None:
            prev_item = kept_items[hit_idx]
            if better_round_record(rec, prev_item[5]):
                kept_items[hit_idx] = item
                _reg(hit_idx, rec)
                loser, winner = prev_item, item
            else:
                loser, winner = item, prev_item
            wp = f"{winner[3]} -> {loser[3]}"
            reason_counts[hit_reason] += 1
            pair_counts[wp] += 1
            removed_items.append((loser[5], hit_reason, winner[4], winner[3]))
            continue

        if kept_items and window_sec > 0:
            prev_item = kept_items[-1]
            prev_dt, _, prev_mult, prev_src, _, prev_rec = prev_item
            prev_sid = str(prev_rec.get("server_round_id") or "").strip()
            prev_strip = str(prev_rec.get("strip_event_id") or "").strip()
            distinct_sid = bool(sid and prev_sid and sid != prev_sid)
            distinct_strip = bool(strip_id and prev_strip and strip_id != prev_strip)
            both_strip_auth = _is_strip_authoritative_source(src) and _is_strip_authoritative_source(prev_src)
            if (
                not distinct_sid
                and not distinct_strip
                and not _is_strip_authoritative_source(src)
                and not both_strip_auth
                and dt is not None
                and prev_dt is not None
                and abs((dt - prev_dt).total_seconds()) < window_sec
                and abs(mult - prev_mult) <= mult_tol
            ):
                if better_round_record(rec, prev_rec):
                    kept_items[-1] = item
                    _reg(len(kept_items) - 1, rec)
                    loser, winner = prev_item, item
                else:
                    loser, winner = item, prev_item
                wp = f"{winner[3]} -> {loser[3]}"
                reason_counts["near_duplicate_same_mult"] += 1
                pair_counts[wp] += 1
                removed_items.append((loser[5], "near_duplicate_same_mult", winner[4], winner[3]))
                continue

        kept_items.append(item)
        _reg(len(kept_items) - 1, rec)

    missing_counts: Counter = Counter()
    origin_counts: Counter = Counter()
    recovered_count = 0
    harmonized_rows: List[Dict[str, Any]] = []
    harmonized_count = 0
    for idx, (_, _, _, _, _, rec) in enumerate(kept_items, start=1):
        target_rn = idx if reindex else _safe_int_or_none(rec.get("round_number"))
        clean_rec, miss_list = harmonize_round_record(rec, assigned_round_number=target_rn)
        for mf in miss_list:
            missing_counts[mf] += 1
        origin_counts[str(clean_rec.get("round_origin") or "LEGACY_UNVERIFIED")] += 1
        if clean_rec.get("is_recovered"):
            recovered_count += 1
        orig_clean = {k: v for k, v in rec.items() if k != "_line_no"}
        if (
            clean_rec.get("round_number") != orig_clean.get("round_number")
            or clean_rec.get("round_end_time") != orig_clean.get("round_end_time")
            or clean_rec.get("round_event_id") != orig_clean.get("round_event_id")
            or clean_rec.get("integrity_status") != orig_clean.get("integrity_status")
            or clean_rec.get("round_origin") != orig_clean.get("round_origin")
            or bool(clean_rec.get("is_recovered")) != bool(orig_clean.get("is_recovered"))
            or clean_rec.get("telemetry_mode") != orig_clean.get("telemetry_mode")
            or any(clean_rec.get(k) != orig_clean.get(k) for k in _TELEMETRY_INT_KEYS)
        ):
            harmonized_count += 1
        harmonized_rows.append(clean_rec)

    seq_gaps = detect_sequence_gaps(harmonized_rows)
    backup_path: Optional[str] = None
    mirror_synced = False
    holder_reconciled: Dict[str, int] = {}

    if not dry_run:
        with _db_lock:
            conn = get_db_connection()
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            bdir = backup_dir or os.path.dirname(os.path.abspath(_DB_PATH))
            os.makedirs(bdir, exist_ok=True)
            backup_path = os.path.join(bdir, f"{os.path.basename(_DB_PATH)}.backup_{stamp}")
            bconn = sqlite3.connect(backup_path)
            try:
                conn.backup(bconn)
            finally:
                bconn.close()

            _begin_immediate_with_retry(conn)
            try:
                c = conn.cursor()
                for loser_rec, reason, matched_rn, matched_src in removed_items:
                    clean_loser = {k: v for k, v in loser_rec.items() if k != "_line_no"}
                    _log_quarantine_unlocked(
                        c,
                        reason=f"db_cleanup:{reason}",
                        incoming_source=_extract_source(clean_loser, default="legacy_unknown"),
                        matched_round_number=matched_rn,
                        matched_source=matched_src,
                        crash_multiplier=_safe_float_or_none(_extract_mult_raw(clean_loser)),
                        server_round_id=str(clean_loser.get("server_round_id") or "").strip() or None,
                        round_event_id=str(clean_loser.get("round_event_id") or "").strip() or None,
                        strip_event_id=str(clean_loser.get("strip_event_id") or "").strip() or None,
                        raw_record=clean_loser,
                    )

                c.execute("DELETE FROM rounds")
                c.executemany(
                    """INSERT INTO rounds
                       (round_number, timestamp, crash_multiplier, round_start_time, round_end_time,
                        duration, player_count_peak, player_count_final, total_bets_placed,
                        bets_won, bets_lost, source, round_event_id, server_round_id,
                        integrity_status, strip_event_id, strip_anchor, is_catchup,
                        round_origin, is_recovered, telemetry_mode)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    [
                        (
                            int(r["round_number"]),
                            r.get("timestamp"),
                            float(r["crash_multiplier"]),
                            r.get("round_start_time"),
                            r.get("round_end_time"),
                            _safe_float_or_none(r.get("round_duration_seconds")),
                            _safe_int_or_none(r.get("player_count_peak")),
                            _safe_int_or_none(r.get("player_count_final")),
                            _safe_int_or_none(r.get("total_bets_placed")),
                            _safe_int_or_none(r.get("bets_won")),
                            _safe_int_or_none(r.get("bets_lost")),
                            r.get("crash_detected_source") or "legacy_unknown",
                            r.get("round_event_id"),
                            r.get("server_round_id"),
                            r.get("integrity_status") or "LEGACY_UNVERIFIED",
                            r.get("strip_event_id"),
                            r.get("strip_anchor"),
                            1 if r.get("is_catchup") else 0,
                            r.get("round_origin") or "LEGACY_UNVERIFIED",
                            1 if r.get("is_recovered") else 0,
                            r.get("telemetry_mode") or "multiplier_only",
                        )
                        for r in harmonized_rows
                    ],
                )

                # Mirror canonical recovered rows into the recovered_rounds holder for time-based verification.
                for r in harmonized_rows:
                    if r.get("is_recovered"):
                        _record_recovered_unlocked(
                            c,
                            crash_multiplier=float(r["crash_multiplier"]),
                            round_origin=str(r.get("round_origin") or "RECOVERED_MULT_ONLY"),
                            source=str(r.get("crash_detected_source") or "legacy_unknown"),
                            event_time_utc=r.get("round_end_time") or r.get("timestamp"),
                            strip_event_id=r.get("strip_event_id"),
                            server_round_id=r.get("server_round_id"),
                            round_event_id=r.get("round_event_id"),
                            matched_round_number=int(r["round_number"]),
                            verification_status="CANONICAL_RECOVERED",
                            raw_record=r,
                        )

                _set_state_unlocked(c, "last_cleanup_utc", _utc_now_iso())
                _set_state_unlocked(c, "last_cleanup_removed", str(len(removed_items)))
                _set_state_unlocked(c, "sequence_gaps_recorded", str(len(seq_gaps)))
                _log_audit_unlocked(c, "DB_CLEANUP", {
                    "total_before": len(rows),
                    "kept": len(harmonized_rows),
                    "recovered": recovered_count,
                    "origin_counts": dict(origin_counts),
                    "removed": len(removed_items),
                    "harmonized": harmonized_count,
                    "reindexed": bool(reindex),
                    "window_sec": float(window_sec),
                    "mult_tol": float(mult_tol),
                    "removed_by_reason": dict(reason_counts),
                    "backup_path": backup_path,
                })
                for gap in seq_gaps[:50]:
                    _log_audit_unlocked(c, "SEQUENCE_GAP", gap)
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            checkpoint_wal("PASSIVE")

        holder_reconciled = reconcile_recovered_holder(window_sec=max(window_sec, 20.0), mult_tol=mult_tol)

        if mirror_jsonl_path:
            lines = [json.dumps(r, ensure_ascii=False) for r in harmonized_rows]
            with _jsonl_mirror_lock:
                _write_jsonl_atomic(mirror_jsonl_path, lines)
            mirror_synced = True

    return {
        "dry_run": bool(dry_run),
        "db_path": _DB_PATH,
        "backup_path": backup_path,
        "mirror_jsonl_path": mirror_jsonl_path,
        "mirror_synced": mirror_synced,
        "reindexed": bool(reindex),
        "window_sec": float(window_sec),
        "mult_tol": float(mult_tol),
        "total_rows": len(rows),
        "kept_count": len(harmonized_rows),
        "recovered_count": recovered_count,
        "origin_counts": dict(origin_counts),
        "holder_reconciled": holder_reconciled,
        "removed_count": len(removed_items),
        "harmonized_count": harmonized_count,
        "missing_field_counts": dict(missing_counts),
        "sequence_gaps": seq_gaps,
        "sequence_gap_count": len(seq_gaps),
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
                            integrity_status, strip_event_id, strip_anchor, is_catchup,
                            round_origin, is_recovered, telemetry_mode)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                    origin_info = classify_round_origin({
                        **rec,
                        "crash_detected_source": src,
                        "integrity_status": integrity_status,
                        "is_catchup": bool(rec.get("is_catchup") or str(src).startswith("history_strip_catchup")),
                    })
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
                        origin_info["round_origin"],
                        1 if origin_info["is_recovered"] else 0,
                        origin_info["telemetry_mode"],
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
                is_catchup INTEGER DEFAULT 0,
                round_origin TEXT,
                is_recovered INTEGER DEFAULT 0,
                telemetry_mode TEXT
            )""")

            existing_cols = {row[1] for row in c.execute("PRAGMA table_info(rounds)").fetchall()}
            for col_name, col_type in (
                ("round_event_id", "TEXT"),
                ("server_round_id", "TEXT"),
                ("integrity_status", "TEXT"),
                ("strip_event_id", "TEXT"),
                ("strip_anchor", "TEXT"),
                ("is_catchup", "INTEGER DEFAULT 0"),
                ("round_origin", "TEXT"),
                ("is_recovered", "INTEGER DEFAULT 0"),
                ("telemetry_mode", "TEXT"),
            ):
                if col_name not in existing_cols:
                    c.execute(f"ALTER TABLE rounds ADD COLUMN {col_name} {col_type}")

            c.execute("""CREATE TABLE IF NOT EXISTS recovered_rounds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                captured_at_utc TEXT NOT NULL,
                event_time_utc TEXT,
                crash_multiplier REAL NOT NULL,
                round_origin TEXT NOT NULL,
                source TEXT,
                strip_event_id TEXT,
                server_round_id TEXT,
                round_event_id TEXT,
                matched_round_number INTEGER,
                verification_status TEXT NOT NULL DEFAULT 'PENDING',
                verified_at_utc TEXT,
                raw_json TEXT
            )""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_recovered_time ON recovered_rounds(event_time_utc)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_recovered_mult ON recovered_rounds(crash_multiplier)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_recovered_status ON recovered_rounds(verification_status)")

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


def _record_recovered_unlocked(
    c: sqlite3.Cursor,
    *,
    crash_multiplier: float,
    round_origin: str = "RECOVERED_STARTUP",
    source: str = "startup_salvage",
    event_time_utc: Optional[str] = None,
    strip_event_id: Optional[str] = None,
    server_round_id: Optional[str] = None,
    round_event_id: Optional[str] = None,
    matched_round_number: Optional[int] = None,
    verification_status: str = "PENDING",
    raw_record: Optional[Dict[str, Any]] = None,
) -> bool:
    """Idempotently stage or link a recovered/startup-salvaged round in recovered_rounds."""
    ok, mult, _ = _validate_multiplier(crash_multiplier)
    if not ok or mult is None:
        return False

    ev_dt = _parse_record_dt_nairobi_fallback(event_time_utc)
    ev_iso = ev_dt.isoformat(timespec="microseconds") if ev_dt is not None else (str(event_time_utc).strip() if event_time_utc else None)
    sid = str(server_round_id or "").strip() or None
    strip_id = str(strip_event_id or "").strip() or None
    eid = str(round_event_id or "").strip() or None
    now_iso = _utc_now_iso()

    existing = None
    if sid:
        existing = c.execute("SELECT id, verification_status, matched_round_number FROM recovered_rounds WHERE server_round_id=? LIMIT 1", (sid,)).fetchone()
    if existing is None and strip_id:
        existing = c.execute("SELECT id, verification_status, matched_round_number FROM recovered_rounds WHERE strip_event_id=? LIMIT 1", (strip_id,)).fetchone()
    if existing is None and eid:
        existing = c.execute("SELECT id, verification_status, matched_round_number FROM recovered_rounds WHERE round_event_id=? LIMIT 1", (eid,)).fetchone()

    if existing is not None:
        if matched_round_number is not None and (
            existing["matched_round_number"] is None or verification_status in ("SUPERSEDED_BY_LIVE", "VERIFIED_MATCH", "CANONICAL_RECOVERED")
        ):
            c.execute(
                """UPDATE recovered_rounds
                   SET matched_round_number=?, verification_status=?, verified_at_utc=?
                   WHERE id=?""",
                (int(matched_round_number), verification_status, now_iso, int(existing["id"])),
            )
        return False

    raw_json = json.dumps(raw_record, ensure_ascii=False, default=str)[:4000] if raw_record is not None else None
    c.execute(
        """INSERT INTO recovered_rounds
           (captured_at_utc, event_time_utc, crash_multiplier, round_origin, source,
            strip_event_id, server_round_id, round_event_id, matched_round_number,
            verification_status, verified_at_utc, raw_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            now_iso,
            ev_iso,
            round(float(mult), 4) if abs(mult - round(mult, 2)) > 0.0001 else round(float(mult), 2),
            round_origin,
            source,
            strip_id,
            sid,
            eid,
            int(matched_round_number) if matched_round_number is not None else None,
            verification_status,
            now_iso if matched_round_number is not None else None,
            raw_json,
        ),
    )
    return True


def _verify_recovered_against_canonical_unlocked(
    c: sqlite3.Cursor,
    *,
    round_number: int,
    crash_multiplier: float,
    event_time_utc: Optional[str],
    is_recovered: bool,
    server_round_id: Optional[str] = None,
    strip_event_id: Optional[str] = None,
    round_event_id: Optional[str] = None,
    window_sec: float = 20.0,
    mult_tol: float = 0.005,
) -> int:
    """Cross-verify any PENDING recovered_rounds entries against a newly committed canonical round."""
    target_status = "VERIFIED_MATCH" if is_recovered else "SUPERSEDED_BY_LIVE"
    now_iso = _utc_now_iso()
    matched = 0

    # 1. Exact ID match first
    for col, val in (
        ("server_round_id", server_round_id),
        ("strip_event_id", strip_event_id),
        ("round_event_id", round_event_id),
    ):
        if val:
            cur = c.execute(
                f"""UPDATE recovered_rounds
                    SET matched_round_number=?, verification_status=?, verified_at_utc=?
                    WHERE verification_status='PENDING' AND {col}=?""",
                (int(round_number), target_status, now_iso, str(val)),
            )
            matched += cur.rowcount

    # 2. Time-window + multiplier verification for pending entries with timestamps
    ev_dt = _parse_record_dt_nairobi_fallback(event_time_utc)
    if ev_dt is not None and window_sec > 0:
        pending = c.execute(
            "SELECT id, crash_multiplier, event_time_utc FROM recovered_rounds "
            "WHERE verification_status='PENDING' AND ABS(crash_multiplier - ?) <= ?",
            (float(crash_multiplier), float(mult_tol)),
        ).fetchall()
        for row in pending:
            rdt = _parse_record_dt_nairobi_fallback(row["event_time_utc"])
            if rdt is not None and abs((ev_dt - rdt).total_seconds()) <= window_sec:
                c.execute(
                    """UPDATE recovered_rounds
                       SET matched_round_number=?, verification_status=?, verified_at_utc=?
                       WHERE id=?""",
                    (int(round_number), target_status, now_iso, int(row["id"])),
                )
                matched += 1
    return matched


def record_recovered_round(
    crash_multiplier: Any,
    *,
    round_origin: str = "RECOVERED_STARTUP",
    source: str = "startup_salvage",
    event_time_utc: Optional[str] = None,
    strip_event_id: Optional[str] = None,
    server_round_id: Optional[str] = None,
    round_event_id: Optional[str] = None,
    raw_record: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Stage a startup-salvaged or multiplier-only recovered round into the dedicated
    `recovered_rounds` holder container so it can be verified chronologically against
    the canonical `rounds` table without polluting live telemetry or creating duplicates.
    """
    with _db_lock:
        try:
            conn = get_db_connection()
            _begin_immediate_with_retry(conn)
            try:
                inserted = _record_recovered_unlocked(
                    conn.cursor(),
                    crash_multiplier=crash_multiplier,
                    round_origin=round_origin,
                    source=source,
                    event_time_utc=event_time_utc or _utc_now_iso(),
                    strip_event_id=strip_event_id,
                    server_round_id=server_round_id,
                    round_event_id=round_event_id,
                    verification_status="PENDING",
                    raw_record=raw_record,
                )
                conn.execute("COMMIT")
                return inserted
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        except Exception as e:
            logger.error(f"❌ [SQLite DB] record_recovered_round error: {e}")
            return False


def reconcile_recovered_holder(
    *,
    window_sec: float = 20.0,
    mult_tol: float = 0.005,
) -> Dict[str, int]:
    """
    Verify all PENDING entries in `recovered_rounds` against the canonical `rounds` table
    by authoritative ID first, then by timestamp window + multiplier tolerance.
    Returns summary counts without modifying `rounds`.
    """
    stats = {"checked": 0, "verified_match": 0, "superseded_by_live": 0, "still_pending": 0}
    with _db_lock:
        try:
            conn = get_db_connection()
            _begin_immediate_with_retry(conn)
            try:
                c = conn.cursor()
                pending = c.execute(
                    "SELECT * FROM recovered_rounds WHERE verification_status='PENDING' ORDER BY id ASC"
                ).fetchall()
                if not pending:
                    conn.execute("COMMIT")
                    return stats

                by_sid: Dict[str, sqlite3.Row] = {}
                by_strip: Dict[str, sqlite3.Row] = {}
                by_eid: Dict[str, sqlite3.Row] = {}
                canon_by_time: List[Tuple[datetime, float, int, int]] = []
                for r in c.execute(
                    "SELECT round_number, crash_multiplier, round_end_time, timestamp, "
                    "server_round_id, strip_event_id, round_event_id, is_recovered FROM rounds"
                ).fetchall():
                    if r["server_round_id"]:
                        by_sid[str(r["server_round_id"])] = r
                    if r["strip_event_id"]:
                        by_strip[str(r["strip_event_id"])] = r
                    if r["round_event_id"]:
                        by_eid[str(r["round_event_id"])] = r
                    rdt = _parse_record_dt_nairobi_fallback(r["round_end_time"] or r["timestamp"])
                    if rdt is not None and r["crash_multiplier"] is not None:
                        canon_by_time.append((rdt, float(r["crash_multiplier"]), int(r["round_number"]), int(r["is_recovered"] or 0)))

                now_iso = _utc_now_iso()
                for p in pending:
                    stats["checked"] += 1
                    hit_rnum: Optional[int] = None
                    hit_is_rec = 0

                    sid = str(p["server_round_id"] or "").strip()
                    strip_id = str(p["strip_event_id"] or "").strip()
                    eid = str(p["round_event_id"] or "").strip()
                    if sid and sid in by_sid:
                        hit = by_sid[sid]
                        hit_rnum, hit_is_rec = int(hit["round_number"]), int(hit["is_recovered"] or 0)
                    elif strip_id and strip_id in by_strip:
                        hit = by_strip[strip_id]
                        hit_rnum, hit_is_rec = int(hit["round_number"]), int(hit["is_recovered"] or 0)
                    elif eid and eid in by_eid:
                        hit = by_eid[eid]
                        hit_rnum, hit_is_rec = int(hit["round_number"]), int(hit["is_recovered"] or 0)
                    else:
                        pdt = _parse_record_dt_nairobi_fallback(p["event_time_utc"])
                        pmult = float(p["crash_multiplier"])
                        if pdt is not None and window_sec > 0:
                            best_dt = window_sec + 1.0
                            for cdt, cmult, crnum, cis_rec in canon_by_time:
                                if abs(cmult - pmult) <= mult_tol:
                                    delta = abs((cdt - pdt).total_seconds())
                                    if delta <= window_sec and delta < best_dt:
                                        best_dt = delta
                                        hit_rnum, hit_is_rec = crnum, cis_rec

                    if hit_rnum is not None:
                        new_status = "VERIFIED_MATCH" if hit_is_rec else "SUPERSEDED_BY_LIVE"
                        c.execute(
                            """UPDATE recovered_rounds
                               SET matched_round_number=?, verification_status=?, verified_at_utc=?
                               WHERE id=?""",
                            (hit_rnum, new_status, now_iso, int(p["id"])),
                        )
                        if hit_is_rec:
                            stats["verified_match"] += 1
                        else:
                            stats["superseded_by_live"] += 1
                    else:
                        stats["still_pending"] += 1

                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        except Exception as e:
            logger.error(f"❌ [SQLite DB] reconcile_recovered_holder error: {e}")
    return stats


def get_recovered_rounds(limit: int = 100, status: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return entries from the recovered_rounds holder table (newest first)."""
    with _db_lock:
        try:
            conn = get_db_connection()
            if status:
                rows = conn.execute(
                    "SELECT * FROM recovered_rounds WHERE verification_status=? ORDER BY id DESC LIMIT ?",
                    (str(status).upper(), max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM recovered_rounds ORDER BY id DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"❌ [SQLite DB] get_recovered_rounds error: {e}")
            return []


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
                origin_info = classify_round_origin({
                    **round_data,
                    "crash_detected_source": src,
                    "integrity_status": integrity_status,
                    "is_catchup": is_catchup,
                })
                round_origin = origin_info["round_origin"]
                is_recovered = bool(origin_info["is_recovered"])
                telemetry_mode = origin_info["telemetry_mode"]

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
                        integrity_status, strip_event_id, strip_anchor, is_catchup,
                        round_origin, is_recovered, telemetry_mode)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        assigned_rnum,
                        ts_val,
                        mult,
                        round_data.get("round_start_time"),
                        round_data.get("round_end_time"),
                        _safe_float_or_none(round_data.get("round_duration_seconds") if round_data.get("round_duration_seconds") not in (None, "") else round_data.get("duration")),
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
                        round_origin,
                        1 if is_recovered else 0,
                        telemetry_mode,
                    ),
                )

                # Link recovered rows into the holder container, and verify pending startup entries against live writes.
                ev_time_ref = round_data.get("round_end_time") or ts_val
                if is_recovered:
                    _record_recovered_unlocked(
                        c,
                        crash_multiplier=mult,
                        round_origin=round_origin,
                        source=src,
                        event_time_utc=str(ev_time_ref),
                        strip_event_id=strip_id,
                        server_round_id=srv_id,
                        round_event_id=ev_id,
                        matched_round_number=assigned_rnum,
                        verification_status="CANONICAL_RECOVERED",
                        raw_record=round_data,
                    )
                else:
                    _verify_recovered_against_canonical_unlocked(
                        c,
                        round_number=assigned_rnum,
                        crash_multiplier=mult,
                        event_time_utc=str(ev_time_ref),
                        is_recovered=False,
                        server_round_id=srv_id,
                        strip_event_id=strip_id,
                        round_event_id=ev_id,
                    )

                now_iso = _utc_now_iso()
                _set_state_unlocked(c, "last_canonical_round_number", str(assigned_rnum))
                _set_state_unlocked(c, "last_canonical_mult", f"{mult:.2f}")
                _set_state_unlocked(c, "last_canonical_source", src)
                _set_state_unlocked(c, "last_canonical_ts", str(ev_time_ref))
                _set_state_unlocked(c, "last_ingest_utc", now_iso)
                _incr_state_unlocked(c, "total_accepted", 1)
                if is_catchup:
                    _incr_state_unlocked(c, "total_catchup_accepted", 1)
                if is_recovered:
                    _incr_state_unlocked(c, "total_recovered_accepted", 1)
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
                accepted_record["round_origin"] = round_origin
                accepted_record["is_recovered"] = is_recovered
                accepted_record["telemetry_mode"] = telemetry_mode
                accepted_record["backtest_eligible"] = origin_info["backtest_eligible"]
                accepted_record["telemetry_eligible"] = origin_info["telemetry_eligible"]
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


_JSONL_COUNT_CACHE_LOCK = threading.Lock()
_JSONL_COUNT_CACHE: Dict[str, Tuple[int, int, int, Optional[int], Optional[float]]] = {}


def _jsonl_count_and_tail(jsonl_path: str) -> Tuple[bool, int, Optional[int], Optional[float]]:
    if not jsonl_path or not os.path.isfile(jsonl_path):
        return False, 0, None, None
    try:
        st = os.stat(jsonl_path)
        size = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)
    except OSError:
        return False, 0, None, None

    cache_key = os.path.abspath(jsonl_path)
    with _JSONL_COUNT_CACHE_LOCK:
        cached = _JSONL_COUNT_CACHE.get(cache_key)
        if cached is not None and cached[0] == size and cached[1] == mtime_ns:
            return True, cached[2], cached[3], cached[4]

    count = 0
    tail_rnum: Optional[int] = None
    tail_mult: Optional[float] = None
    try:
        # Count non-empty lines with 1 MiB binary chunk reads (orders of magnitude faster on Windows NTFS).
        chunk_size = 1024 * 1024
        carry = b""
        with open(jsonl_path, "rb") as f:
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                data = carry + chunk
                last_nl = data.rfind(b"\n")
                if last_nl < 0:
                    carry = data
                    continue
                complete = data[: last_nl + 1]
                carry = data[last_nl + 1 :]
                if b"\n\n" not in complete and b"\r\n\r\n" not in complete and not complete.startswith((b"\n", b"\r\n")) and b"\n \n" not in complete:
                    count += complete.count(b"\n")
                else:
                    for raw in complete.splitlines():
                        if raw.strip():
                            count += 1
            if carry.strip():
                count += 1

        # Parse last non-empty line efficiently
        with open(jsonl_path, "rb") as f:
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

    with _JSONL_COUNT_CACHE_LOCK:
        if len(_JSONL_COUNT_CACHE) > 16:
            _JSONL_COUNT_CACHE.clear()
        _JSONL_COUNT_CACHE[cache_key] = (size, mtime_ns, count, tail_rnum, tail_mult)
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
            recovered_rounds_canonical = int(c.execute("SELECT COUNT(*) FROM rounds WHERE is_recovered=1").fetchone()[0])
            origin_breakdown = {
                str(r["origin_key"]): int(r["cnt"])
                for r in c.execute(
                    "SELECT COALESCE(NULLIF(round_origin, ''), 'LEGACY_UNVERIFIED') AS origin_key, COUNT(*) AS cnt "
                    "FROM rounds GROUP BY origin_key"
                ).fetchall()
            }
            rec_holder_by_status = {
                str(r["verification_status"]): int(r["cnt"])
                for r in c.execute(
                    "SELECT verification_status, COUNT(*) AS cnt FROM recovered_rounds GROUP BY verification_status"
                ).fetchall()
            }
            rec_holder_total = sum(rec_holder_by_status.values())
            last_row = c.execute(
                "SELECT round_number, crash_multiplier, timestamp, round_end_time, source, integrity_status, "
                "is_catchup, round_origin, is_recovered, telemetry_mode "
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
    try:
        seq_gaps_recorded = int(state_map.get("sequence_gaps_recorded") or 0)
    except (TypeError, ValueError):
        seq_gaps_recorded = 0

    return {
        "status": "ok" if in_sync else "degraded",
        "source_of_truth": "sqlite_db_manager",
        "canonical_rounds": canonical_rounds,
        "catchup_rounds_count": catchup_rounds,
        "recovered_rounds_canonical": recovered_rounds_canonical,
        "origin_breakdown": origin_breakdown,
        "recovered_holder_total": rec_holder_total,
        "recovered_holder_pending": int(rec_holder_by_status.get("PENDING", 0)),
        "recovered_holder_verified": int(rec_holder_by_status.get("VERIFIED_MATCH", 0) + rec_holder_by_status.get("SUPERSEDED_BY_LIVE", 0) + rec_holder_by_status.get("CANONICAL_RECOVERED", 0)),
        "recovered_holder_by_status": rec_holder_by_status,
        "last_round": last_round,
        "quarantined_total": q_total,
        "quarantined_duplicates": q_dupes,
        "quarantined_invalid": q_invalid,
        "quarantine_by_reason": q_reasons,
        "quarantine_by_writer_pair": q_pairs,
        "strip_gaps": strip_gaps,
        "sequence_gaps_recorded": seq_gaps_recorded,
        "strip_head": strip_head,
        "jsonl_exists": jsonl_exists,
        "jsonl_count": jsonl_count,
        "jsonl_tail_round_number": jsonl_tail_rnum,
        "jsonl_tail_multiplier": jsonl_tail_mult,
        "tail_match": tail_match,
        "db_jsonl_in_sync": in_sync,
        "parity_status": parity_status,
        "last_ingest_utc": state_map.get("last_ingest_utc") or "",
        "last_cleanup_utc": state_map.get("last_cleanup_utc") or "",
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
