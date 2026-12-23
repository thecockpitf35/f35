"""Read-only SQLite / JSONL round loader, Section A soundness auditor, and synthetic generators."""

from __future__ import annotations

import json
import math
import os
import random
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


GAP_CENSOR_SEC = 180.0


@dataclass(slots=True)
class RoundRecord:
    seq_idx: int                 # 0-based retained index
    raw_round_number: int        # Original round_number from source (0 if missing)
    ts_epoch: Optional[float]    # Unix epoch seconds (UTC if naive ISO)
    ts_str: str
    crash: float
    total_bets: Optional[float]
    player_count: Optional[float]
    vol_valid: bool
    player_valid: bool
    gap_sec: float               # Elapsed seconds since previous retained record
    is_gap_break: bool           # True on index 0, gap > 180s, round reset, or missing round jump
    break_reason: str            # "", "START", "GAP_GT_180S", "ROUND_RESET", "ROUND_JUMP"
    segment_id: int
    hour_utc: Optional[int]
    weekday_utc: Optional[int]
    month_utc: Optional[str]
    source: str = "UNKNOWN"
    integrity_status: str = "UNSPECIFIED"
    is_non_live: bool = False


def parse_timestamp(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        v = float(raw)
        if not math.isfinite(v) or v <= 0:
            return None
        # Handle milliseconds
        if v > 1e12:
            v /= 1000.0
        return v
    s = str(raw).strip()
    if not s:
        return None
    # Try numeric string
    try:
        v = float(s)
        if math.isfinite(v) and v > 0:
            return v / 1000.0 if v > 1e12 else v
    except ValueError:
        pass
    # Handle ISO variants including trailing Z
    iso = s[:-1] + "+00:00" if s.endswith("Z") else s
    for cand in (iso, s.replace(" ", "T")):
        try:
            dt = datetime.fromisoformat(cand)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return None


def _to_pos_float(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or v <= 0.0:
        return None
    return v


def discover_default_source(repo_root: Path) -> Tuple[Optional[str], Optional[Path]]:
    """Locate aviator_data.db or all_rounds.jsonl without creating or touching anything."""
    env_db = os.environ.get("F35_DB_PATH", "").strip()
    if env_db and Path(env_db).is_file():
        return "sqlite", Path(env_db).resolve()
    cand_db = repo_root / "aviator_data.db"
    if cand_db.is_file():
        return "sqlite", cand_db.resolve()

    env_jl = (os.environ.get("F35_ROUNDS_FILE") or os.environ.get("AVIATOR_JSONL_PATH") or "").strip()
    if env_jl and Path(env_jl).is_file():
        return "jsonl", Path(env_jl).resolve()
    cand_jl = repo_root / "round_data" / "all_rounds.jsonl"
    if cand_jl.is_file():
        return "jsonl", cand_jl.resolve()
    return None, None


def _open_sqlite_readonly(path: Path) -> sqlite3.Connection:
    """Strictly read-only SQLite connection using URI mode=ro (never creates/modifies DB)."""
    resolved = path.resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=15.0)


def _iter_sqlite_rows(path: Path) -> Tuple[List[Dict[str, Any]], int, Dict[str, Any]]:
    conn = _open_sqlite_readonly(path)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(rounds)").fetchall()]
        if not cols:
            raise ValueError("SQLite table 'rounds' not found or empty schema")
        want = [
            "round_number", "timestamp", "crash_multiplier", "round_end_time",
            "total_bets_placed", "player_count_final", "player_count_peak",
            "round_event_id", "server_round_id", "source", "integrity_status",
            "crash_detected_source", "reconciled_gap",
        ]
        present = [c for c in want if c in cols]
        sql = f"SELECT {', '.join(present)} FROM rounds ORDER BY rowid ASC"
        rows_raw = conn.execute(sql).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows_raw:
            out.append(dict(zip(present, row)))
        meta = {"table_columns": cols, "source_type": "sqlite_ro", "source_path": str(path)}
        return out, 0, meta
    finally:
        conn.close()


def _iter_jsonl_rows(path: Path) -> Tuple[List[Dict[str, Any]], int, Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    decode_errors = 0
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                decode_errors += 1
                continue
            if not isinstance(obj, dict):
                decode_errors += 1
                continue
            rows.append(obj)
    meta = {"source_type": "jsonl_ro", "source_path": str(path)}
    return rows, decode_errors, meta


def compare_available_sources(repo_root: Path) -> Dict[str, Any]:
    """Read-only row-count comparison across aviator_data.db and round_data/all_rounds.jsonl."""
    out: Dict[str, Any] = {"sqlite": None, "jsonl": None, "recommended_primary": None}
    db_cand = Path(os.environ.get("F35_DB_PATH", "").strip()) if os.environ.get("F35_DB_PATH", "").strip() else (repo_root / "aviator_data.db")
    if db_cand.is_file():
        try:
            conn = _open_sqlite_readonly(db_cand)
            try:
                cnt = conn.execute("SELECT COUNT(*) FROM rounds").fetchone()[0]
                out["sqlite"] = {"path": str(db_cand.resolve()), "row_count": int(cnt)}
            finally:
                conn.close()
        except Exception as exc:
            out["sqlite"] = {"path": str(db_cand.resolve()), "error": str(exc)}
    jl_env = (os.environ.get("F35_ROUNDS_FILE") or os.environ.get("AVIATOR_JSONL_PATH") or "").strip()
    jl_cand = Path(jl_env) if jl_env else (repo_root / "round_data" / "all_rounds.jsonl")
    if jl_cand.is_file():
        try:
            with jl_cand.open("rb") as fh:
                lines = sum(1 for raw in fh if raw.strip())
            out["jsonl"] = {"path": str(jl_cand.resolve()), "line_count": int(lines)}
        except Exception as exc:
            out["jsonl"] = {"path": str(jl_cand.resolve()), "error": str(exc)}

    sq_n = (out["sqlite"] or {}).get("row_count", -1)
    jl_n = (out["jsonl"] or {}).get("line_count", -1)
    out["counts_differ"] = bool(sq_n >= 0 and jl_n >= 0 and sq_n != jl_n)
    if sq_n >= 0 and jl_n >= 0:
        out["recommended_primary"] = "sqlite" if sq_n >= jl_n else "jsonl"
    elif sq_n >= 0:
        out["recommended_primary"] = "sqlite"
    elif jl_n >= 0:
        out["recommended_primary"] = "jsonl"
    return out


def filter_rounds_live_only(
    rounds: List[RoundRecord],
    gap_censor_sec: float = GAP_CENSOR_SEC,
) -> List[RoundRecord]:
    """
    Return a copy containing only LIVE or UNSPECIFIED rounds (excluding explicitly tagged
    non-LIVE rows such as RECONCILED / recovery_salvage), recomputing gap_sec, is_gap_break,
    break_reason, seq_idx, and segment_id cleanly so causal engines never bridge across removed rows.
    """
    out: List[RoundRecord] = []
    seg_id = -1
    prev_ts: Optional[float] = None
    prev_rnum: Optional[int] = None
    for r in rounds:
        if r.is_non_live:
            continue
        gap_sec = 0.0
        is_break = False
        reason = ""
        if not out:
            is_break = True
            reason = "START"
            seg_id = 0
        else:
            if r.ts_epoch is not None and prev_ts is not None:
                gap_sec = r.ts_epoch - prev_ts
                if gap_sec < 0.0:
                    is_break = True
                    reason = "TS_REWIND"
                    gap_sec = 0.0
                elif gap_sec > gap_censor_sec:
                    is_break = True
                    reason = "GAP_GT_180S"
            if prev_rnum is not None and r.raw_round_number > 0:
                if r.raw_round_number <= prev_rnum:
                    if not is_break:
                        is_break = True
                        reason = "ROUND_RESET"
                elif r.raw_round_number - prev_rnum > 1:
                    if not is_break:
                        is_break = True
                        reason = "ROUND_JUMP"
            if is_break:
                seg_id += 1
        out.append(
            RoundRecord(
                seq_idx=len(out),
                raw_round_number=r.raw_round_number,
                ts_epoch=r.ts_epoch,
                ts_str=r.ts_str,
                crash=r.crash,
                total_bets=r.total_bets,
                player_count=r.player_count,
                vol_valid=r.vol_valid,
                player_valid=r.player_valid,
                gap_sec=round(gap_sec, 3),
                is_gap_break=is_break,
                break_reason=reason,
                segment_id=seg_id,
                hour_utc=r.hour_utc,
                weekday_utc=r.weekday_utc,
                month_utc=r.month_utc,
                source=r.source,
                integrity_status=r.integrity_status,
                is_non_live=False,
            )
        )
        if r.ts_epoch is not None:
            prev_ts = r.ts_epoch
        if r.raw_round_number > 0:
            prev_rnum = r.raw_round_number
    return out


def load_and_audit_rounds(
    *,
    db_path: Optional[Path] = None,
    jsonl_path: Optional[Path] = None,
    gap_censor_sec: float = GAP_CENSOR_SEC,
    repo_root: Optional[Path] = None,
) -> Tuple[List[RoundRecord], Dict[str, Any]]:
    """Load rounds strictly read-only and produce complete Section A soundness audit."""
    if db_path is not None:
        raw_rows, decode_errors, meta = _iter_sqlite_rows(db_path)
    elif jsonl_path is not None:
        raw_rows, decode_errors, meta = _iter_jsonl_rows(jsonl_path)
    else:
        raise FileNotFoundError("No database or JSONL path provided")

    if repo_root is not None:
        meta["source_comparison"] = compare_available_sources(repo_root)
    return audit_raw_rows(raw_rows, decode_errors=decode_errors, meta=meta, gap_censor_sec=gap_censor_sec)


def audit_raw_rows(
    raw_rows: List[Dict[str, Any]],
    *,
    decode_errors: int = 0,
    meta: Optional[Dict[str, Any]] = None,
    gap_censor_sec: float = GAP_CENSOR_SEC,
) -> Tuple[List[RoundRecord], Dict[str, Any]]:
    """Validate, chronologically order, deduplicate, segment, and audit source & integrity_status."""
    excl_impossible = 0
    excl_missing_crash = 0
    excl_dup_server_id = 0
    excl_dup_event_id = 0
    excl_dup_tuple = 0
    ts_parse_failures = 0

    source_counts_raw: Dict[str, int] = {}
    integrity_counts_raw: Dict[str, int] = {}
    source_counts_retained: Dict[str, int] = {}
    integrity_counts_retained: Dict[str, int] = {}
    flagged_non_live_retained = 0
    overlapping_ts_duplicates = 0

    # First pass: parse, count raw metadata, detect raw timestamp rewinds, prepare chronological sort
    parsed_items: List[Tuple[int, Optional[float], str, int, float, Dict[str, Any], str, str]] = []
    raw_ts_rewinds = 0
    prev_raw_ts: Optional[float] = None
    for orig_idx, raw in enumerate(raw_rows):
        src = str(raw.get("crash_detected_source") or raw.get("source") or "UNKNOWN").strip() or "UNKNOWN"
        integ = str(raw.get("integrity_status") or ("RECONCILED" if raw.get("reconciled_gap") else "UNSPECIFIED")).strip() or "UNSPECIFIED"
        source_counts_raw[src] = source_counts_raw.get(src, 0) + 1
        integrity_counts_raw[integ] = integrity_counts_raw.get(integ, 0) + 1

        mult_raw = raw.get("crash_multiplier")
        if mult_raw is None:
            mult_raw = raw.get("multiplier")
        if mult_raw is None:
            mult_raw = raw.get("crash")
        if mult_raw is None:
            excl_missing_crash += 1
            continue
        try:
            c_val = float(mult_raw)
        except (TypeError, ValueError):
            excl_impossible += 1
            continue
        if not math.isfinite(c_val) or c_val < 1.0:
            excl_impossible += 1
            continue

        rnum_raw = raw.get("round_number")
        if rnum_raw is None:
            rnum_raw = raw.get("round_id")
        try:
            rnum = int(rnum_raw) if rnum_raw is not None else 0
        except (TypeError, ValueError):
            rnum = 0

        ts_raw = raw.get("timestamp") or raw.get("round_end_time") or ""
        ts_str = str(ts_raw).strip()
        ts_ep = parse_timestamp(ts_raw)
        if ts_raw and ts_ep is None:
            ts_parse_failures += 1
        if ts_ep is not None and prev_raw_ts is not None and ts_ep < prev_raw_ts:
            raw_ts_rewinds += 1
        if ts_ep is not None:
            prev_raw_ts = ts_ep

        parsed_items.append((orig_idx, ts_ep, ts_str, rnum, c_val, raw, src, integ))

    # Chronological ordering by parsed timestamp when ALL records have timestamps; otherwise sort contiguous timestamped runs
    # Records without timestamps retain their relative position at the end if mixed.
    has_all_ts = all(item[1] is not None for item in parsed_items)
    has_any_ts = any(item[1] is not None for item in parsed_items)
    if has_any_ts:
        ordered = sorted(
            parsed_items,
            key=lambda it: (0 if it[1] is not None else 1, it[1] if it[1] is not None else 0.0, it[0]),
        )
    else:
        ordered = parsed_items
    reordered_from_raw_count = sum(1 for new_i, it in enumerate(ordered) if it[0] != new_i)

    seen_server_ids: set[str] = set()
    seen_event_ids: set[str] = set()
    seen_tuples: set[Tuple[int, str, float]] = set()
    seen_ts_crash: set[Tuple[int, float]] = set()

    missing_round_jumps = 0
    missing_round_count_est = 0
    round_resets = 0
    round_stalls_le_prev = 0
    gaps_gt_180 = 0
    ts_rewinds_retained = 0
    max_gap_sec = 0.0
    gap_samples: List[Dict[str, Any]] = []

    vol_valid_cnt = 0
    player_valid_cnt = 0

    retained: List[RoundRecord] = []
    seg_id = -1
    prev_ts: Optional[float] = None
    prev_rnum: Optional[int] = None
    min_ts: Optional[float] = None
    max_ts: Optional[float] = None

    for _, ts_ep, ts_str, rnum, c_val, raw, src, integ in ordered:
        srv_id = str(raw.get("server_round_id") or "").strip()
        ev_id = str(raw.get("round_event_id") or "").strip()
        if srv_id:
            if srv_id in seen_server_ids:
                excl_dup_server_id += 1
                continue
            seen_server_ids.add(srv_id)
        if ev_id:
            if ev_id in seen_event_ids:
                excl_dup_event_id += 1
                continue
            seen_event_ids.add(ev_id)
        dup_key = (rnum, ts_str, round(c_val, 4))
        if ts_str and dup_key in seen_tuples:
            excl_dup_tuple += 1
            continue
        if ts_str:
            seen_tuples.add(dup_key)

        # Overlapping timestamp+crash (different round_number or source) counted separately
        if ts_ep is not None:
            tc_key = (int(round(ts_ep)), round(c_val, 4))
            if tc_key in seen_ts_crash:
                overlapping_ts_duplicates += 1
            else:
                seen_ts_crash.add(tc_key)

        gap_sec = 0.0
        is_break = False
        reason = ""
        if not retained:
            is_break = True
            reason = "START"
            seg_id = 0
        else:
            if ts_ep is not None and prev_ts is not None:
                gap_sec = ts_ep - prev_ts
                if gap_sec < 0.0:
                    is_break = True
                    reason = "TS_REWIND"
                    ts_rewinds_retained += 1
                    gap_sec = 0.0
                elif gap_sec > gap_censor_sec:
                    is_break = True
                    reason = "GAP_GT_180S"
                    gaps_gt_180 += 1
                    if gap_sec > max_gap_sec:
                        max_gap_sec = gap_sec
                    if len(gap_samples) < 20:
                        gap_samples.append({
                            "at_seq_idx": len(retained),
                            "gap_sec": round(gap_sec, 1),
                            "prev_round": prev_rnum,
                            "cur_round": rnum,
                            "ts": ts_str,
                        })
            if prev_rnum is not None and rnum > 0:
                if rnum <= prev_rnum:
                    round_stalls_le_prev += 1
                    if rnum < prev_rnum:
                        round_resets += 1
                    if not is_break:
                        is_break = True
                        reason = "ROUND_RESET"
                elif rnum - prev_rnum > 1:
                    missing_round_jumps += 1
                    missing_round_count_est += (rnum - prev_rnum - 1)
                    if not is_break:
                        is_break = True
                        reason = "ROUND_JUMP"
            if is_break:
                seg_id += 1

        vol_val = _to_pos_float(raw.get("total_bets_placed") if "total_bets_placed" in raw else raw.get("total_bets"))
        plr_val = _to_pos_float(raw.get("player_count_final") if raw.get("player_count_final") is not None else raw.get("player_count_peak"))
        if vol_val is not None:
            vol_valid_cnt += 1
        if plr_val is not None:
            player_valid_cnt += 1

        source_counts_retained[src] = source_counts_retained.get(src, 0) + 1
        integrity_counts_retained[integ] = integrity_counts_retained.get(integ, 0) + 1
        non_live_flag = integ.upper() not in ("LIVE", "UNSPECIFIED")
        if non_live_flag:
            flagged_non_live_retained += 1

        hour_utc: Optional[int] = None
        weekday_utc: Optional[int] = None
        month_utc: Optional[str] = None
        if ts_ep is not None:
            dt = datetime.fromtimestamp(ts_ep, tz=timezone.utc)
            hour_utc = dt.hour
            weekday_utc = dt.weekday()
            month_utc = dt.strftime("%Y-%m")
            if min_ts is None or ts_ep < min_ts:
                min_ts = ts_ep
            if max_ts is None or ts_ep > max_ts:
                max_ts = ts_ep

        retained.append(
            RoundRecord(
                seq_idx=len(retained),
                raw_round_number=rnum,
                ts_epoch=ts_ep,
                ts_str=ts_str,
                crash=c_val,
                total_bets=vol_val,
                player_count=plr_val,
                vol_valid=vol_val is not None,
                player_valid=plr_val is not None,
                gap_sec=round(gap_sec, 3),
                is_gap_break=is_break,
                break_reason=reason,
                segment_id=seg_id,
                hour_utc=hour_utc,
                weekday_utc=weekday_utc,
                month_utc=month_utc,
                source=src,
                integrity_status=integ,
                is_non_live=non_live_flag,
            )
        )
        if ts_ep is not None:
            prev_ts = ts_ep
        if rnum > 0:
            prev_rnum = rnum

    n_ret = len(retained)
    report: Dict[str, Any] = {
        "meta": meta or {},
        "ordering": {
            "method": "chronological_by_timestamp_tiebreak_raw_order" if has_any_ts else "raw_order_no_timestamps",
            "all_records_timestamped": has_all_ts,
            "reordered_from_raw_order_count": reordered_from_raw_count,
            "raw_timestamp_rewinds_before_sort": raw_ts_rewinds,
            "timestamp_rewinds_after_sort": ts_rewinds_retained,
        },
        "raw_records_read": len(raw_rows),
        "decode_errors": decode_errors,
        "retained_rounds": n_ret,
        "excluded_total": (
            decode_errors + excl_missing_crash + excl_impossible
            + excl_dup_server_id + excl_dup_event_id + excl_dup_tuple
        ),
        "exclusions": {
            "decode_errors": decode_errors,
            "missing_crash": excl_missing_crash,
            "impossible_crash_lt_1_or_nan": excl_impossible,
            "duplicate_server_round_id": excl_dup_server_id,
            "duplicate_round_event_id": excl_dup_event_id,
            "duplicate_round_ts_crash_tuple": excl_dup_tuple,
        },
        "source_counts_raw": dict(sorted(source_counts_raw.items())),
        "source_counts_retained": dict(sorted(source_counts_retained.items())),
        "integrity_status_counts_raw": dict(sorted(integrity_counts_raw.items())),
        "integrity_status_counts_retained": dict(sorted(integrity_counts_retained.items())),
        "flagged_non_live_retained": flagged_non_live_retained,
        "overlapping_same_second_ts_crash_count": overlapping_ts_duplicates,
        "timestamp_parse_failures": ts_parse_failures,
        "date_range_utc": {
            "min": datetime.fromtimestamp(min_ts, tz=timezone.utc).isoformat() if min_ts is not None else None,
            "max": datetime.fromtimestamp(max_ts, tz=timezone.utc).isoformat() if max_ts is not None else None,
            "span_days": round((max_ts - min_ts) / 86400.0, 2) if (min_ts is not None and max_ts is not None) else 0.0,
        },
        "continuity": {
            "gap_censor_sec": gap_censor_sec,
            "n_segments": (seg_id + 1) if n_ret > 0 else 0,
            "gaps_gt_180s": gaps_gt_180,
            "max_gap_sec": round(max_gap_sec, 1),
            "missing_round_jumps": missing_round_jumps,
            "missing_round_count_est": missing_round_count_est,
            "round_resets_lt_prev": round_resets,
            "round_stalls_le_prev": round_stalls_le_prev,
            "gap_samples": gap_samples,
        },
        "telemetry_coverage": {
            "vol_valid_count": vol_valid_cnt,
            "vol_valid_pct": round(100.0 * vol_valid_cnt / max(1, n_ret), 2),
            "player_valid_count": player_valid_cnt,
            "player_valid_pct": round(100.0 * player_valid_cnt / max(1, n_ret), 2),
        },
    }
    return retained, report


def sample_aviator_crash(rng: random.Random, p_ge_2: float = 0.485) -> float:
    """Memoryless heavy-tailed crash multiplier with P(crash >= 2.0) == p_ge_2."""
    u = rng.random()
    if u <= 1.0 - 2.0 * p_ge_2 and p_ge_2 < 0.5:
        return 1.0
    # Standard Aviator-like distribution: M = max(1.0, (1 - rtp_edge) / (1 - u))
    edge = 1.0 - 2.0 * p_ge_2
    denom = max(1e-9, 1.0 - u)
    return max(1.0, round((1.0 - edge) / denom, 2))


def generate_memoryless_rounds(
    n: int,
    seed: int = 20261222,
    p_ge_2: float = 0.485,
    start_ts: float = 1760000000.0,
) -> List[RoundRecord]:
    """Generate strictly i.i.d. memoryless rounds (negative control)."""
    rng = random.Random(seed)
    out: List[RoundRecord] = []
    ts = start_ts
    for i in range(n):
        c = sample_aviator_crash(rng, p_ge_2=p_ge_2)
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        out.append(
            RoundRecord(
                seq_idx=i,
                raw_round_number=i + 1,
                ts_epoch=ts,
                ts_str=dt.strftime("%Y-%m-%d %H:%M:%S"),
                crash=c,
                total_bets=round(500.0 + rng.expovariate(1.0 / 300.0), 1),
                player_count=float(int(200 + rng.expovariate(1.0 / 120.0))),
                vol_valid=True,
                player_valid=True,
                gap_sec=18.0 if i > 0 else 0.0,
                is_gap_break=(i == 0),
                break_reason="START" if i == 0 else "",
                segment_id=0,
                hour_utc=dt.hour,
                weekday_utc=dt.weekday(),
                month_utc=dt.strftime("%Y-%m"),
            )
        )
        ts += 18.0
    return out


def generate_planted_signal_rounds(
    n: int,
    seed: int = 20261223,
    base_p_ge_2: float = 0.485,
    cold_trigger: int = 3,
    boosted_p_ge_2: float = 0.62,
    start_ts: float = 1760000000.0,
) -> List[RoundRecord]:
    """Generate rounds with a planted causal signal: P(crash >= 2.0) jumps after `cold_trigger` <2.0 rounds."""
    rng = random.Random(seed)
    out: List[RoundRecord] = []
    ts = start_ts
    cold = 0
    for i in range(n):
        p_now = boosted_p_ge_2 if cold >= cold_trigger else base_p_ge_2
        win = rng.random() < p_now
        if win:
            # Conditional multiplier >= 2.0
            c = round(2.0 / max(1e-6, 1.0 - rng.random() * 0.999), 2)
            cold = 0
        else:
            c = round(1.0 + rng.random() * 0.98, 2)
            cold += 1
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        out.append(
            RoundRecord(
                seq_idx=i,
                raw_round_number=i + 1,
                ts_epoch=ts,
                ts_str=dt.strftime("%Y-%m-%d %H:%M:%S"),
                crash=c,
                total_bets=round(500.0 + rng.expovariate(1.0 / 300.0), 1),
                player_count=float(int(200 + rng.expovariate(1.0 / 120.0))),
                vol_valid=True,
                player_valid=True,
                gap_sec=18.0 if i > 0 else 0.0,
                is_gap_break=(i == 0),
                break_reason="START" if i == 0 else "",
                segment_id=0,
                hour_utc=dt.hour,
                weekday_utc=dt.weekday(),
                month_utc=dt.strftime("%Y-%m"),
            )
        )
        ts += 18.0
    return out


def shuffle_rounds_preserve_structure(
    rounds: List[RoundRecord],
    seed: int = 20261222,
) -> List[RoundRecord]:
    """Fisher-Yates shuffle crash multipliers across retained slots (negative control)."""
    rng = random.Random(seed)
    crashes = [r.crash for r in rounds]
    rng.shuffle(crashes)
    out: List[RoundRecord] = []
    for r, c in zip(rounds, crashes):
        out.append(
            RoundRecord(
                seq_idx=r.seq_idx,
                raw_round_number=r.raw_round_number,
                ts_epoch=r.ts_epoch,
                ts_str=r.ts_str,
                crash=c,
                total_bets=r.total_bets,
                player_count=r.player_count,
                vol_valid=r.vol_valid,
                player_valid=r.player_valid,
                gap_sec=r.gap_sec,
                is_gap_break=r.is_gap_break,
                break_reason=r.break_reason,
                segment_id=r.segment_id,
                hour_utc=r.hour_utc,
                weekday_utc=r.weekday_utc,
                month_utc=r.month_utc,
            )
        )
    return out
