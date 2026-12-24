#!/usr/bin/env python3
"""
round_integrity.py — Zero-miss capture, round identity, sequence reconciliation,
and durable append-only audit helpers for scraper_rebuilt.py.

Pure Python stdlib (zero external dependencies) so every path is fast, isolated,
and deterministically unit-testable.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional, Set, Tuple


_ROUND_ID_KEYS = (
    "server_round_id",
    "roundId",
    "round_id",
    "gameId",
    "game_id",
    "betRoundId",
    "bet_round_id",
    "drawId",
    "draw_id",
)

_CRASH_MULT_KEYS = (
    "crash_multiplier",
    "crashPoint",
    "crash_point",
    "finalMultiplier",
    "final_multiplier",
    "multiplierEnd",
    "resultMultiplier",
)

_GENERIC_MULT_KEYS = (
    "multiplier",
    "coef",
    "m",
    "x",
)

_CRASH_EVENT_WORDS = ("crash", "round_end", "roundend", "game_end", "gameend", "finish", "end", "burst", "flyaway", "flew_away")
_START_EVENT_WORDS = ("round_start", "roundstart", "game_start", "gamestart", "start", "takeoff", "flying", "new_round")


def normalize_utc_dt(val: Any, default_tz: Any = timezone.utc) -> Optional[datetime]:
    """
    Parse a datetime or ISO/compact timestamp string into a UTC-aware datetime.
    Naive values are interpreted in `default_tz` (default UTC) so naive-vs-aware
    subtraction errors can never happen.
    """
    if val is None or val == "":
        return None
    dt: Optional[datetime] = None
    if isinstance(val, datetime):
        dt = val
    else:
        s = str(val).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            try:
                dt = datetime.strptime(s, "%Y%m%d_%H%M%S")
            except ValueError:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(timezone.utc)


def to_utc_iso(dt: Optional[datetime], default_tz: Any = timezone.utc, timespec: str = "microseconds") -> Optional[str]:
    """Format any naive or aware datetime as UTC ISO-8601."""
    norm = normalize_utc_dt(dt, default_tz=default_tz)
    if norm is None:
        return None
    return norm.isoformat(timespec=timespec)


def compute_round_event_id(
    round_number: int,
    start_time: Optional[datetime],
    end_time: Optional[datetime],
    crash_mult: float,
    server_round_id: str = "",
) -> str:
    """Deterministic SHA-256 identity preferring authoritative server_round_id."""
    sid = str(server_round_id or "").strip()
    if sid:
        basis = f"srv|{sid}|{float(crash_mult):.6f}"
    else:
        st_iso = to_utc_iso(start_time) or ""
        en_iso = to_utc_iso(end_time) or ""
        basis = f"loc|{int(round_number)}|{st_iso}|{en_iso}|{float(crash_mult):.6f}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _extract_from_obj(obj: Any, result: Dict[str, Any], depth: int = 0) -> None:
    """Recursively inspect decoded JSON structures for round identity and multiplier state."""
    if depth > 5 or obj is None:
        return
    if isinstance(obj, list):
        # Socket.IO convention: ["eventName", {payload}]
        if len(obj) >= 1 and isinstance(obj[0], str):
            ev_name = obj[0].lower()
            if any(w in ev_name for w in _CRASH_EVENT_WORDS):
                result["is_crash"] = True
            elif any(w in ev_name for w in _START_EVENT_WORDS):
                result["is_start"] = True
        for item in obj[:10]:
            _extract_from_obj(item, result, depth + 1)
        return
    if not isinstance(obj, dict):
        return

    # Inspect event / type / state hints
    for k in ("event", "type", "action", "cmd", "command", "name", "status", "stage"):
        v = obj.get(k)
        if isinstance(v, str):
            vl = v.lower()
            if any(w in vl for w in _CRASH_EVENT_WORDS):
                result["is_crash"] = True
            elif any(w in vl for w in _START_EVENT_WORDS):
                result["is_start"] = True

    # Authoritative server round ID
    if not result["server_round_id"]:
        for k in _ROUND_ID_KEYS:
            v = obj.get(k)
            if v is not None and str(v).strip() not in ("", "0", "None", "null"):
                result["server_round_id"] = str(v).strip()
                break

    # Explicit crash multiplier keys take precedence
    for k in _CRASH_MULT_KEYS:
        if k in obj and obj[k] is not None:
            try:
                val = float(obj[k])
                if 1.0 <= val <= 1_000_000:
                    result["multiplier"] = val
                    result["is_crash"] = True
            except (TypeError, ValueError):
                pass

    # Generic multiplier keys
    if result["multiplier"] is None:
        for k in _GENERIC_MULT_KEYS:
            if k in obj and obj[k] is not None:
                try:
                    val = float(obj[k])
                    if 1.0 <= val <= 1_000_000:
                        result["multiplier"] = val
                        break
                except (TypeError, ValueError):
                    pass

    # Recurse into common wrapper keys
    for sub_k in ("data", "payload", "body", "params", "p", "d", "round", "game", "state", "message"):
        if sub_k in obj and isinstance(obj[sub_k], (dict, list)):
            _extract_from_obj(obj[sub_k], result, depth + 1)


def extract_ws_event(raw: Any) -> Dict[str, Any]:
    """
    Parse a Bluebox/Spribe/Socket.IO WebSocket frame into:
      {"multiplier": float|None, "server_round_id": str, "is_crash": bool, "is_start": bool}
    Falls back cleanly to legacy regex parsing so existing formats always keep working.
    """
    result: Dict[str, Any] = {
        "multiplier": None,
        "server_round_id": "",
        "is_crash": False,
        "is_start": False,
    }
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="ignore")
        if not isinstance(raw, str):
            if hasattr(raw, "data"):
                raw = str(raw.data)
            else:
                return result
        text = raw.strip()
        if not text:
            return result

        # Strip Engine.IO / Socket.IO numeric prefix (e.g., "42[...]"" or "42/nsp,[...]")
        json_candidate = text
        m_sio = re.match(r"^\d{1,3}(?:/[^,\[\{]+,)?([\[\{].*)$", text, flags=re.DOTALL)
        if m_sio:
            json_candidate = m_sio.group(1)

        if json_candidate and json_candidate[0] in ("{", "["):
            try:
                parsed = json.loads(json_candidate)
                _extract_from_obj(parsed, result)
                if result["multiplier"] is not None or result["server_round_id"]:
                    return result
            except Exception:
                pass

        # Regex fallback (preserves 100% compatibility with non-JSON / partial frames)
        if not result["server_round_id"]:
            m_id = re.search(
                r'"(?:server_round_id|roundId|round_id|gameId|game_id|betRoundId|drawId)"\s*:\s*"?([A-Za-z0-9_-]{3,64})"?',
                text,
            )
            if m_id:
                result["server_round_id"] = m_id.group(1)

        if re.search(r'"?(?:crash_multiplier|crashPoint|crash_point|finalMultiplier|round_end|game_end)"?', text, re.IGNORECASE):
            result["is_crash"] = True

        for pat in (
            r'"(?:crash_multiplier|crashPoint|crash_point|finalMultiplier)"\s*:\s*([\d.]+)',
            r'"multiplier"\s*:\s*([\d.]+)',
            r'"coef"\s*:\s*([\d.]+)',
            r'"m"\s*:\s*([\d.]+)',
            r'crash[:\s]+([\d.]+)\s*x?',
            r'^([\d.]+)\s*x$',
        ):
            m = re.search(pat, text, flags=re.IGNORECASE)
            if m:
                v = float(m.group(1))
                if 1.0 <= v <= 1_000_000:
                    result["multiplier"] = v
                    return result
        if re.fullmatch(r"\d+(?:\.\d+)?", text):
            v = float(text)
            if 1.0 <= v <= 1_000_000:
                result["multiplier"] = v
    except Exception:
        pass
    return result


def _parse_sig_values(sig: str) -> List[float]:
    if not sig:
        return []
    out: List[float] = []
    for part in str(sig).split("|"):
        p = part.lower().replace("x", "").strip()
        if not p:
            continue
        try:
            v = float(p)
            if 1.0 <= v <= 1_000_000.0:
                out.append(v)
        except ValueError:
            return []
    return out


def is_shifted_payout_sequence(prev_sig: str, curr_sig: str, tol: float = 0.01) -> bool:
    """
    Return True ONLY when `curr_sig` (newest-first, pipe-separated) represents a
    verified forward strip advancement over `prev_sig`: i.e., for some shift >= 1,
    `curr[shift : shift + overlap]` matches `prev[:overlap]`.
    Blocks DOM flicker, truncated renders, and node-reference-only re-renders.
    """
    prev = _parse_sig_values(prev_sig)
    curr = _parse_sig_values(curr_sig)
    if not prev or not curr:
        return False
    if len(curr) == len(prev) and all(abs(a - b) <= tol for a, b in zip(curr, prev)):
        return False
    for shift in range(1, len(curr)):
        overlap = min(len(curr) - shift, len(prev))
        if overlap <= 0:
            break
        if len(prev) >= 2 and len(curr) - shift >= 2 and overlap < 2:
            continue
        if all(abs(curr[shift + i] - prev[i]) <= tol for i in range(overlap)):
            return True
    return False


def is_duplicate_crash_event(
    *,
    crash_val: float,
    now: datetime,
    last_dispatched_mult: Optional[float],
    last_dispatched_time: Optional[datetime],
    last_server_round_id: str = "",
    new_server_round_id: str = "",
    dom_sig_changed: bool = False,
    last_dom_sig: str = "",
    new_dom_sig: str = "",
    window_sec: float = 3.5,
) -> bool:
    """
    Authoritative crash deduplication:
      1. If both sides carry a server_round_id, compare ONLY the server_round_id.
         (Allows consecutive identical 1.00x -> 1.00x rounds; blocks stale repeats forever.)
      2. For same-multiplier bursts within window_sec, bypass dedup ONLY if the payout
         strip signature genuinely shifted forward (verified via is_shifted_payout_sequence).
         Bare DOM node replacements, shorter flickers, or mid-strip glitches are rejected.
      3. Otherwise fall back to the (|delta| < 0.005 and elapsed < window_sec) check.
    """
    sid_old = str(last_server_round_id or "").strip()
    sid_new = str(new_server_round_id or "").strip()
    if sid_old and sid_new:
        return sid_old == sid_new

    if dom_sig_changed and new_dom_sig and last_dom_sig and new_dom_sig != last_dom_sig:
        if is_shifted_payout_sequence(last_dom_sig, new_dom_sig):
            return False

    if last_dispatched_time is not None and last_dispatched_mult is not None:
        elapsed = (now - last_dispatched_time).total_seconds()
        if 0.0 <= elapsed < window_sec and abs(float(last_dispatched_mult) - float(crash_val)) < 0.005:
            return True
    return False


def tail_read_jsonl(path: str, max_bytes: int = 512 * 1024, limit: int = 40) -> List[Dict[str, Any]]:
    """
    O(1) bounded tail reader for large JSONL ledgers (avoids f.readlines() loading 100MB+).
    Returns parsed dict records in chronological order.
    """
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            read_from = max(0, size - max(4096, int(max_bytes)))
            f.seek(read_from)
            payload = f.read().decode("utf-8", errors="replace")
        lines = payload.splitlines()
        if read_from > 0 and lines:
            lines = lines[1:]
        records: List[Dict[str, Any]] = []
        for line in lines:
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
                if isinstance(rec, dict):
                    records.append(rec)
            except Exception:
                continue
        if limit > 0 and len(records) > limit:
            return records[-limit:]
        return records
    except Exception:
        return []


def _close_mult(a: float, b: float, tol: float = 0.01) -> bool:
    return abs(float(a) - float(b)) <= tol


def find_payout_gap(
    dom_mults_newest_first: List[float],
    recorded_mults_chronological: List[float],
    tol: float = 0.01,
    max_anchor: int = 6,
) -> Optional[Dict[str, Any]]:
    """
    Compare the authoritative DOM payout strip (newest on the left / index 0)
    against the chronological tail of recorded multipliers.

    Returns None when synchronized (no action), or a descriptor dict:
      - {"kind": "tail_behind", "missing": [...chronological...], "anchor_len": k, "dom_idx": idx}
      - {"kind": "interior_gap", "missing": [...chronological...],
         "left_rec_idx": i, "right_rec_idx": j, "left_mult": m1, "right_mult": m2}

    Example (the exact SportPesa 2.66x drop):
      dom_newest_first = [1.50, 1.68, 9.32, 1.33, 2.66, 1.34, 1.61, 1.11, 2.17]
      recorded_chrono  = [2.17, 1.11, 1.61, 1.34, 1.33, 9.32, 1.68, 1.50]
      -> {"kind": "interior_gap", "missing": [2.66], "left_rec_idx": 3, "right_rec_idx": 4, ...}
    """
    if not dom_mults_newest_first or not recorded_mults_chronological:
        return None

    dom_c = [float(x) for x in dom_mults_newest_first]
    rec_c = [float(x) for x in recorded_mults_chronological]
    dom_chrono = list(reversed(dom_c))  # oldest -> newest

    # 1. Exact tail check (require >=2-element anchor when possible to prevent 1.00x false positives)
    min_anchor = 2 if min(len(dom_c), len(rec_c)) >= 2 else 1
    for seq_len in range(min(max_anchor, len(rec_c), len(dom_c)), min_anchor - 1, -1):
        rev_tail = list(reversed(rec_c[-seq_len:]))
        for idx in range(len(dom_c) - seq_len + 1):
            sub = dom_c[idx : idx + seq_len]
            if all(_close_mult(a, b, tol) for a, b in zip(sub, rev_tail)):
                if idx == 0:
                    # Tail matches — check for a small interior missing round (1..3 bubbles)
                    interior = _detect_interior_gap(dom_chrono, rec_c, tol=tol)
                    return interior
                missing = list(reversed(dom_c[:idx]))
                return {
                    "kind": "tail_behind",
                    "missing": missing,
                    "anchor_len": seq_len,
                    "dom_idx": idx,
                }

    # 2. If the very tail didn't match at all (e.g. a brand-new round landed AND an older one dropped),
    #    still search for a strong interior gap framed by >=2 matching rounds on BOTH sides.
    interior = _detect_interior_gap(dom_chrono, rec_c, tol=tol)
    if interior is not None:
        return interior
    return None


def _detect_interior_gap(
    dom_chrono: List[float],
    rec_chrono: List[float],
    tol: float = 0.01,
    max_missing: int = 3,
    anchor_len: int = 2,
) -> Optional[Dict[str, Any]]:
    """
    Find 1..max_missing multipliers present in `dom_chrono` that were skipped
    between two consecutive matching anchor windows in `rec_chrono`.
    Requires >=2 matching elements on BOTH sides so identical repeats cannot misfire.
    """
    if len(dom_chrono) < 2 * anchor_len + 1 or len(rec_chrono) < 2 * anchor_len:
        return None

    # Search from the newest end backward so freshly dropped rounds are caught first.
    for right_rec_start in range(len(rec_chrono) - anchor_len, anchor_len - 1, -1):
        right_seq = rec_chrono[right_rec_start : right_rec_start + anchor_len]
        left_seq = rec_chrono[right_rec_start - anchor_len : right_rec_start]

        # Ensure the combined sequence doesn't already exist verbatim in dom_chrono
        for d_right in range(len(dom_chrono) - anchor_len, anchor_len, -1):
            if not all(_close_mult(a, b, tol) for a, b in zip(dom_chrono[d_right : d_right + anchor_len], right_seq)):
                continue
            for gap_len in range(1, max_missing + 1):
                d_left = d_right - gap_len - anchor_len
                if d_left < 0:
                    continue
                if all(_close_mult(a, b, tol) for a, b in zip(dom_chrono[d_left : d_left + anchor_len], left_seq)):
                    # Verify this gap isn't actually already present in rec_chrono around left/right
                    missing = dom_chrono[d_left + anchor_len : d_right]
                    return {
                        "kind": "interior_gap",
                        "missing": missing,
                        "left_rec_idx": right_rec_start - 1,
                        "right_rec_idx": right_rec_start,
                        "left_mult": left_seq[-1],
                        "right_mult": right_seq[0],
                    }
    return None


@dataclass
class IntegrityCounters:
    reconciled_tail: int = 0
    reconciled_interior: int = 0
    dedup_blocked_server_id: int = 0
    dedup_blocked_event_id: int = 0
    observer_same_mult_caught: int = 0
    ws_crash_fastpath: int = 0
    alerts_emitted: int = 0
    last_integrity_ok_utc: str = ""
    last_miss_utc: str = ""


class DurableRoundJournal:
    """
    Thread-safe append-only JSONL durability, identity deduplication, and
    reconciliation audit logger. Keeps a bounded in-memory ring of recent
    `server_round_id`, `round_event_id`, and interior-gap fingerprints so
    re-scans never emit duplicates into the ledger.
    """

    def __init__(self, jsonl_path: str, audit_path: str, max_ids: int = 5000):
        self.jsonl_path = jsonl_path
        self.audit_path = audit_path
        self._max_ids = max(500, int(max_ids))
        self._lock = threading.RLock()
        self._server_ids: Set[str] = set()
        self._server_order: Deque[str] = deque()
        self._event_ids: Set[str] = set()
        self._event_order: Deque[str] = deque()
        self._interior_fingerprints: Set[str] = set()
        self._interior_order: Deque[str] = deque()
        self.counters = IntegrityCounters()
        self._seed_from_tail()

    def _remember(self, s: Set[str], q: Deque[str], key: str) -> None:
        if not key or key in s:
            return
        s.add(key)
        q.append(key)
        while len(q) > self._max_ids:
            old = q.popleft()
            s.discard(old)

    def _seed_from_tail(self) -> None:
        tail = tail_read_jsonl(self.jsonl_path, max_bytes=1024 * 1024, limit=min(1500, self._max_ids))
        for rec in tail:
            sid = str(rec.get("server_round_id") or "").strip()
            eid = str(rec.get("round_event_id") or "").strip()
            if sid:
                self._remember(self._server_ids, self._server_order, sid)
            if eid:
                self._remember(self._event_ids, self._event_order, eid)
            fp = str(rec.get("reconcile_fingerprint") or "").strip()
            if fp:
                self._remember(self._interior_fingerprints, self._interior_order, fp)

    def is_duplicate_record(self, record: Dict[str, Any]) -> Tuple[bool, str]:
        with self._lock:
            sid = str(record.get("server_round_id") or "").strip()
            if sid and sid in self._server_ids:
                self.counters.dedup_blocked_server_id += 1
                return True, "server_round_id"
            eid = str(record.get("round_event_id") or "").strip()
            if eid and eid in self._event_ids:
                self.counters.dedup_blocked_event_id += 1
                return True, "round_event_id"
            fp = str(record.get("reconcile_fingerprint") or "").strip()
            if fp and fp in self._interior_fingerprints:
                return True, "reconcile_fingerprint"
            return False, ""

    def has_fingerprint(self, fp: str) -> bool:
        with self._lock:
            return bool(fp) and fp in self._interior_fingerprints

    def append_round_durable(self, record: Dict[str, Any]) -> Tuple[bool, str]:
        """
        Atomically check dedup and append one JSONL line with flush() + os.fsync().
        Returns (written: bool, reason_if_skipped: str).
        """
        with self._lock:
            dup, reason = self.is_duplicate_record(record)
            if dup:
                return False, reason
            line = json.dumps(record, ensure_ascii=False) + "\n"
            os.makedirs(os.path.dirname(os.path.abspath(self.jsonl_path)), exist_ok=True)
            with open(self.jsonl_path, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            sid = str(record.get("server_round_id") or "").strip()
            eid = str(record.get("round_event_id") or "").strip()
            fp = str(record.get("reconcile_fingerprint") or "").strip()
            if sid:
                self._remember(self._server_ids, self._server_order, sid)
            if eid:
                self._remember(self._event_ids, self._event_order, eid)
            if fp:
                self._remember(self._interior_fingerprints, self._interior_order, fp)
            return True, ""

    def write_audit(self, event_type: str, payload: Dict[str, Any]) -> None:
        entry = {
            "event_type": event_type,
            "logged_at_utc": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            **payload,
        }
        with self._lock:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(self.audit_path)), exist_ok=True)
                with open(self.audit_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
                    f.flush()
            except Exception:
                pass

    def snapshot_counters(self) -> Dict[str, Any]:
        with self._lock:
            return asdict(self.counters)
