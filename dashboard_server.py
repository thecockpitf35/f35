#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
F-35 TACTICAL COCKPIT DASHBOARD SERVER (UNIFIED PRODUCTION-GRADE)
=================================================================
Read-only signal publication and manual-copy observer server merging:
- Multi-root auto-discovery + signal/status/tail-lock/hunter/fusion telemetry
- Isolated SimulatedAccount observer ledger + Midnight reset
- Local role-based login, signed sessions, and per-request authorization
- Observer endpoints: /api/state, /api/events (SSE), /api/rounds,
  /api/toggle_mode, /api/ack, /api/blackbox, /api/sessions, /api/debug, /api/info
- Serves built React cockpit SPA from dist/ when available
"""

from __future__ import annotations

import os
import sys
import json
import time
import threading
from pathlib import Path
from datetime import datetime, timezone
from collections import OrderedDict, deque
from typing import Dict, Any, Generator, List, Optional, Tuple

from dashboard_focus import get_focus_snapshot, mark_active, recommended_poll_interval
from decision_contract import (
    DEFAULT_DECISION_TTL_SECONDS,
    DEFAULT_ROUND_FEED_STALE_SECONDS,
    DEFAULT_SIGNAL_STALE_SECONDS,
    DEFAULT_STATUS_STALE_SECONDS,
    evaluate_dashboard_freshness,
    parse_ts_epoch as _dc_parse_ts_epoch,
    validate_and_build_ack_record,
    validate_decision_consistency,
)
from round_data_store import ROUND_DATA_STORE
from runtime_paths import PROJECT_ROOT, config_path, rounds_path, status_path
from security_manager import (
    ROLE_PERMISSIONS,
    allowed_roles,
    audit_event,
    audit_records,
    current_user,
    deactivate_user,
    install_auth,
    list_users,
    loopback_host,
    provision_user,
    user_count,
)

try:
    from flask import Flask, Response, request, jsonify, send_from_directory, stream_with_context
except ImportError:
    Flask = None

try:
    import db_manager as _db_manager
except Exception as _db_imp_err:
    _db_manager = None  # type: ignore[assignment]
    _DB_IMPORT_ERROR = str(_db_imp_err)
else:
    _DB_IMPORT_ERROR = ""

_SCRIPT_DIR = str(PROJECT_ROOT)


_INTEGRITY_CACHE_LOCK = threading.Lock()
_INTEGRITY_CACHE_TTL_SEC = float(os.getenv("F35_INTEGRITY_CACHE_TTL_SEC", "30.0"))
_INTEGRITY_MIN_REFRESH_SEC = float(os.getenv("F35_INTEGRITY_MIN_REFRESH_SEC", "60.0"))
_INTEGRITY_LARGE_FILE_BYTES = int(os.getenv("F35_INTEGRITY_LARGE_FILE_BYTES", str(2 * 1024 * 1024)))
_INTEGRITY_SLOW_SCAN_SEC = float(os.getenv("F35_INTEGRITY_SLOW_SCAN_SEC", "0.5"))
_INTEGRITY_COLD_WAIT_SEC = float(os.getenv("F35_INTEGRITY_COLD_WAIT_SEC", "0.15"))
_INTEGRITY_CACHE_VALUE: Optional[Dict[str, Any]] = None
_INTEGRITY_CACHE_KEY: Optional[Tuple[Any, ...]] = None
_INTEGRITY_CACHE_SOURCE_ID: Optional[Tuple[Any, ...]] = None
_INTEGRITY_CACHE_AT = 0.0
_INTEGRITY_LAST_DURATION_SEC = 0.0
_INTEGRITY_REFRESHING = False
_INTEGRITY_REFRESH_GEN = 0


def _get_data_integrity_snapshot(jsonl_path: Optional[str] = None, *, wait_cold: bool = True) -> Dict[str, Any]:
    """Return authoritative SQLite <-> JSONL integrity telemetry without blocking /healthz or live SSE."""
    global _INTEGRITY_CACHE_VALUE, _INTEGRITY_CACHE_KEY, _INTEGRITY_CACHE_SOURCE_ID
    global _INTEGRITY_CACHE_AT, _INTEGRITY_LAST_DURATION_SEC, _INTEGRITY_REFRESHING, _INTEGRITY_REFRESH_GEN
    if _db_manager is None:
        return {
            "status": "unavailable",
            "source_of_truth": "sqlite_db_manager",
            "error": _DB_IMPORT_ERROR or "db_manager_unavailable",
            "canonical_rounds": 0,
            "db_jsonl_in_sync": False,
            "parity_status": "unavailable",
        }

    fn = getattr(_db_manager, "get_integrity_status", None)
    if not callable(fn):
        return {
            "status": "unavailable",
            "source_of_truth": "sqlite_db_manager",
            "error": "get_integrity_status_missing",
            "canonical_rounds": 0,
            "db_jsonl_in_sync": False,
            "parity_status": "unavailable",
        }

    target_path = str(jsonl_path or resolve_path(ROUNDS_REL) or "")
    db_file = getattr(_db_manager, "_DB_PATH", None)
    db_wal = f"{db_file}-wal" if db_file else None
    fn_id = (id(_db_manager), id(getattr(fn, "__func__", fn)))
    source_id: Tuple[Any, ...] = (target_path, fn_id)
    target_sig = _file_sig(target_path)
    cache_key: Tuple[Any, ...] = (
        target_path,
        fn_id,
        target_sig,
        _file_sig(db_file) if db_file else None,
        _file_sig(db_wal) if db_wal else None,
    )
    is_large_file = bool(target_sig and len(target_sig) >= 3 and int(target_sig[2] or 0) > _INTEGRITY_LARGE_FILE_BYTES)
    now_mono = time.monotonic()
    done_event: Optional[threading.Event] = None
    start_bg = False
    refresh_gen = 0
    serve_stale_on_change = False

    with _INTEGRITY_CACHE_LOCK:
        source_changed = _INTEGRITY_CACHE_SOURCE_ID != source_id
        key_changed = _INTEGRITY_CACHE_KEY != cache_key
        same_source_cached = (not source_changed) and (_INTEGRITY_CACHE_VALUE is not None)
        is_slow_or_large = is_large_file or (_INTEGRITY_LAST_DURATION_SEC > _INTEGRITY_SLOW_SCAN_SEC)

        if source_changed:
            _INTEGRITY_CACHE_VALUE = None
            _INTEGRITY_CACHE_KEY = cache_key
            _INTEGRITY_CACHE_SOURCE_ID = source_id
            _INTEGRITY_CACHE_AT = 0.0
            _INTEGRITY_LAST_DURATION_SEC = 0.0
        elif key_changed:
            if same_source_cached and is_slow_or_large:
                # Keep serving the last authoritative snapshot on large/slow datasets
                # instead of wiping cache on every live round and triggering 100s+ scans.
                serve_stale_on_change = True
            else:
                _INTEGRITY_CACHE_VALUE = None
                _INTEGRITY_CACHE_KEY = cache_key
                _INTEGRITY_CACHE_AT = 0.0

        cached = _INTEGRITY_CACHE_VALUE
        age_sec = now_mono - _INTEGRITY_CACHE_AT
        if cached is not None:
            if not key_changed and age_sec < _INTEGRITY_CACHE_TTL_SEC:
                return dict(cached)
            if serve_stale_on_change and age_sec < _INTEGRITY_MIN_REFRESH_SEC:
                return dict(cached)

        if not _INTEGRITY_REFRESHING:
            _INTEGRITY_REFRESHING = True
            _INTEGRITY_REFRESH_GEN += 1
            refresh_gen = _INTEGRITY_REFRESH_GEN
            done_event = threading.Event()
            start_bg = True
        elif cached is not None and serve_stale_on_change:
            return dict(cached)

    if start_bg and done_event is not None:
        def _bg_refresh(
            ev: threading.Event,
            path_arg: str,
            key_arg: Tuple[Any, ...],
            src_arg: Tuple[Any, ...],
            gen_arg: int,
            fn_arg: Any,
        ) -> None:
            global _INTEGRITY_CACHE_VALUE, _INTEGRITY_CACHE_KEY, _INTEGRITY_CACHE_SOURCE_ID
            global _INTEGRITY_CACHE_AT, _INTEGRITY_LAST_DURATION_SEC, _INTEGRITY_REFRESHING
            t0 = time.monotonic()
            try:
                res = fn_arg(jsonl_path=path_arg)
                if not isinstance(res, dict):
                    res = {
                        "status": "unavailable",
                        "source_of_truth": "sqlite_db_manager",
                        "error": "invalid_integrity_response",
                        "canonical_rounds": 0,
                        "db_jsonl_in_sync": False,
                        "parity_status": "error",
                    }
            except Exception as exc:
                res = {
                    "status": "unavailable",
                    "source_of_truth": "sqlite_db_manager",
                    "error": f"{type(exc).__name__}: {exc}",
                    "canonical_rounds": 0,
                    "db_jsonl_in_sync": False,
                    "parity_status": "error",
                }
            finally:
                elapsed = max(0.0, time.monotonic() - t0)
                with _INTEGRITY_CACHE_LOCK:
                    if _INTEGRITY_CACHE_SOURCE_ID == src_arg and gen_arg == _INTEGRITY_REFRESH_GEN:
                        _INTEGRITY_CACHE_VALUE = dict(res)
                        _INTEGRITY_CACHE_KEY = key_arg
                        _INTEGRITY_CACHE_AT = time.monotonic()
                        _INTEGRITY_LAST_DURATION_SEC = elapsed
                    _INTEGRITY_REFRESHING = False
                ev.set()

        t = threading.Thread(
            target=_bg_refresh,
            args=(done_event, target_path, cache_key, source_id, refresh_gen, fn),
            name="f35-integrity-refresh",
            daemon=True,
        )
        t.start()
        if cached is None and wait_cold and _INTEGRITY_COLD_WAIT_SEC > 0:
            done_event.wait(timeout=_INTEGRITY_COLD_WAIT_SEC)

    with _INTEGRITY_CACHE_LOCK:
        if _INTEGRITY_CACHE_VALUE is not None and _INTEGRITY_CACHE_SOURCE_ID == source_id:
            if _INTEGRITY_CACHE_KEY == cache_key or is_large_file or (_INTEGRITY_LAST_DURATION_SEC > _INTEGRITY_SLOW_SCAN_SEC):
                return dict(_INTEGRITY_CACHE_VALUE)
        return {
            "status": "indexing",
            "source_of_truth": "sqlite_db_manager",
            "canonical_rounds": 0,
            "db_jsonl_in_sync": False,
            "parity_status": "indexing",
            "indexing": True,
        }


def _load_local_dotenv() -> None:
    for candidate in (".env", os.path.join(_SCRIPT_DIR, ".env")):
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    for raw in f:
                        line = raw.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip('"').strip("'")
                        if k:
                            os.environ.setdefault(k, v)
            except Exception:
                pass


# runtime_paths loads the project-local .env before resolving runtime files.

SIM_DEFAULT_BALANCE = 12500.0
STATE_BASENAME = "betting_status.json"
SIGNAL_BASENAME = "signal_state.json"
ROUNDS_REL = os.path.join("round_data", "all_rounds.jsonl")
SESSIONS_LEDGER_PATH = str(status_path("dashboard_sessions.jsonl"))
ACKS_LEDGER_PATH = str(status_path("dashboard_acks.jsonl"))
BLACKBOX_BUFFER_SIZE = 200
SIGNAL_STALE_SECONDS = DEFAULT_SIGNAL_STALE_SECONDS
SIGNAL_FRESH_SECONDS = DEFAULT_SIGNAL_STALE_SECONDS
STATUS_STALE_SECONDS = DEFAULT_STATUS_STALE_SECONDS
ROUND_FEED_STALE_SECONDS = DEFAULT_ROUND_FEED_STALE_SECONDS
DECISION_TTL_SECONDS = DEFAULT_DECISION_TTL_SECONDS
PORT = int(os.getenv("F35_DASH_PORT", "5000"))

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


def _utc_now_iso(timespec: str = "auto") -> str:
    return datetime.now(timezone.utc).isoformat(timespec=timespec)


def _expand_search_roots() -> List[str]:
    return [str(PROJECT_ROOT)]


def resolve_path(basename: str) -> Optional[str]:
    """Resolve runtime files deterministically from explicit overrides or the project root."""
    if basename == ROUNDS_REL:
        return str(rounds_path())
    env_names = {
        STATE_BASENAME: ("F35_STATUS_FILE", "F35_STATUS_PATH"),
        SIGNAL_BASENAME: ("F35_SIGNAL_FILE", "F35_SIGNAL_PATH"),
        "tail_lock_alert.json": ("F35_TAIL_LOCK_FILE",),
    }.get(basename, ())
    return str(status_path(basename, env_names=env_names))

class SimulatedAccount:
    """
    Isolated accounting layer for external human observer simulation.
    Never modifies real bot balances.
    """
    def __init__(self, max_events: int = 5000):
        self.lock = threading.Lock()
        self.balance = SIM_DEFAULT_BALANCE
        self.peak = SIM_DEFAULT_BALANCE
        self.daily_profit = 0.0
        self.daily_wins = 0
        self.daily_losses = 0
        self.last_reset_date = datetime.now(timezone.utc).date()
        self.processed_events: OrderedDict = OrderedDict()
        self.max_events = max_events

    def _mark_processed(self, event_id: str) -> bool:
        if event_id in self.processed_events:
            return False
        self.processed_events[event_id] = True
        while len(self.processed_events) > self.max_events:
            self.processed_events.popitem(last=False)
        return True

    def check_midnight_reset(self) -> bool:
        today = datetime.now(timezone.utc).date()
        if today > self.last_reset_date:
            with self.lock:
                self.balance = SIM_DEFAULT_BALANCE
                self.peak = SIM_DEFAULT_BALANCE
                self.daily_profit = 0.0
                self.daily_wins = 0
                self.daily_losses = 0
                self.last_reset_date = today
                self.processed_events.clear()
            self._log_session_event({"event": "MIDNIGHT_RESET", "balance": self.balance})
            return True
        return False

    def _log_session_event(self, event_data: dict):
        try:
            event_data["logged_at"] = _utc_now_iso()
            with open(SESSIONS_LEDGER_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(event_data) + "\n")
        except Exception:
            pass

    def process_win(self, event_id: str, profit: float, panel: int = 1):
        with self.lock:
            if not self._mark_processed(event_id):
                return
            self.balance += profit
            self.daily_profit += profit
            self.daily_wins += 1
            if self.balance > self.peak:
                self.peak = self.balance
        self._log_session_event({
            "event": "WIN",
            "event_id": event_id,
            "panel": panel,
            "profit": profit,
            "balance": self.balance,
        })

    def process_loss(self, event_id: str, stake: float, panel: int = 1):
        with self.lock:
            if not self._mark_processed(event_id):
                return
            self.balance = max(0.0, self.balance - stake)
            self.daily_profit -= stake
            self.daily_losses += 1
        self._log_session_event({
            "event": "LOSS",
            "event_id": event_id,
            "panel": panel,
            "stake": stake,
            "balance": self.balance,
        })

    def to_dict(self) -> Dict[str, Any]:
        with self.lock:
            drawdown = 0.0
            if self.peak > 0:
                drawdown = max(0.0, ((self.peak - self.balance) / self.peak) * 100.0)
            total = self.daily_wins + self.daily_losses
            win_rate = (self.daily_wins / total * 100.0) if total > 0 else 0.0
            return {
                "balance": round(self.balance, 2),
                "peak": round(self.peak, 2),
                "daily_profit": round(self.daily_profit, 2),
                "daily_wins": self.daily_wins,
                "daily_losses": self.daily_losses,
                "win_rate": round(win_rate, 1),
                "drawdown": round(drawdown, 2),
                "date": self.last_reset_date.isoformat(),
            }


sim_account = SimulatedAccount()
blackbox_buffer: deque = deque(maxlen=BLACKBOX_BUFFER_SIZE)
blackbox_lock = threading.Lock()


def record_blackbox_signal(sig: dict):
    with blackbox_lock:
        blackbox_buffer.append(sig)


def read_json_safe(filepath: Optional[str]) -> Dict[str, Any]:
    if not filepath or not os.path.isfile(filepath):
        return {}
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception as e:
        return {"_read_error": str(e)}


def read_rounds_with_total(limit: int = 100, integrity: Optional[Dict[str, Any]] = None) -> Tuple[List[dict], int, Optional[str]]:
    path = resolve_path(ROUNDS_REL)
    if _db_manager is not None:
        try:
            integ = integrity if isinstance(integrity, dict) else _get_data_integrity_snapshot(path)
            canon_total = int(integ.get("canonical_rounds") or 0)
            if canon_total > 0:
                rows = _db_manager.get_canonical_rounds(limit=limit if limit > 0 else 2500)
                return rows, canon_total, path
        except Exception:
            pass
    if not path or not os.path.isfile(path):
        return [], 0, path
    snapshot = ROUND_DATA_STORE.snapshot(path, limit if limit > 0 else 2500)
    total = int(snapshot["total"]) if snapshot["total_known"] else 0
    return snapshot["rounds"], total, path


def round_data_status(path: Optional[str]) -> dict:
    if not path:
        return {"total": 0, "total_known": True, "counting": False, "malformed": 0, "error": None}
    return ROUND_DATA_STORE.snapshot(path, 1)


def read_rounds(limit: int = 100) -> List[dict]:
    records, _, _ = read_rounds_with_total(limit=limit)
    return records


def _f(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        if isinstance(val, str):
            val = val.replace(",", "").replace("_", "").strip()
        return float(val)
    except Exception:
        return default


_PRIVATE_FIELD_PARTS = ("password", "token", "secret", "api_key", "cookie", "credential", "telegram", "chat_id", "user_id", "player_id", "account_id", "file_path", "config_path", "status_path", "signal_path", "db_path", "log_path", "cwd", "search_roots", "api_url", "remote_addr")


def _public_telemetry(value: Any) -> Any:
    """Remove credentials and workstation paths from operator telemetry payloads."""
    if isinstance(value, dict):
        return {key: _public_telemetry(item) for key, item in value.items()
                if not any(part in str(key).lower() for part in _PRIVATE_FIELD_PARTS)
                and str(key).lower() not in {"path", "status_file", "signal_file", "env_file", "config_file", "host", "hostname", "server_ip", "origin"}}
    if isinstance(value, list):
        return [_public_telemetry(item) for item in value]
    if isinstance(value, tuple):
        return [_public_telemetry(item) for item in value]
    return value


def _i(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(float(val))
    except Exception:
        return default


def _parse_ts(ts: Any) -> Optional[float]:
    if not ts:
        return None
    if isinstance(ts, (int, float)):
        try:
            return float(ts)
        except Exception:
            return None
    s = str(ts).strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            # Treat naive timestamps written locally in system timezone consistently
            return dt.timestamp()
        return dt.timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y%m%d_%H%M%S"):
        try:
            return datetime.strptime(s[:26], fmt).timestamp()
        except Exception:
            continue
    return None


def _normalize_action(raw: Any) -> str:
    s = str(raw or "WAIT").strip().upper()
    if s in ("BET", "WIN", "LOSS", "STOP", "WAIT", "FAILED_CLICK"):
        return s
    if s == "STANDBY":
        return "WAIT"
    if s in ("ALLOW", "ALLOW_REDUCED"):
        return "BET"
    return "WAIT"


def read_tail_lock(signal: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    sig_tl = dict(signal["tail_lock"]) if (isinstance(signal, dict) and isinstance(signal.get("tail_lock"), dict)) else None
    stale_fallback: Optional[Dict[str, Any]] = None
    for name in ("tail_lock_alert.json", os.path.join("analysis_report", "tail_lock_alert.json")):
        try:
            p = resolve_path(name)
            if not p:
                p = name if os.path.isfile(name) else None
            if not p or not os.path.isfile(p):
                continue
            age = time.time() - os.path.getmtime(p)
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                continue
            data = dict(data)
            data["file_age_s"] = round(age, 2)
            if age > 45.0:
                data["active"] = False
                data["stale"] = True
                if stale_fallback is None:
                    stale_fallback = data
                continue
            return data
        except Exception:
            continue

    if sig_tl is not None:
        return sig_tl
    if stale_fallback is not None:
        return stale_fallback
    return {"active": False}


def check_staleness(sig: dict) -> Tuple[bool, Optional[float]]:
    ts_epoch = _parse_ts((sig or {}).get("timestamp"))
    if ts_epoch is None:
        return True, None
    age = max(0.0, time.time() - ts_epoch)
    return age > SIGNAL_STALE_SECONDS, round(age, 2)


_STATE_CACHE_LOCK = threading.Lock()
_STATE_CACHE_COND = threading.Condition(_STATE_CACHE_LOCK)
_STATE_CACHE_SIG: Optional[Tuple[Any, ...]] = None
_STATE_CACHE_AT: float = 0.0
_STATE_CACHE_BASE: Optional[Dict[str, Any]] = None
_STATE_CACHE_MAX_TTL_SEC = 0.8
_STATE_BUILDING: bool = False
_STATE_BUILD_WAIT_TIMEOUT_SEC = 0.5
_STATE_BUILD_METRICS: Dict[str, Any] = {
    "builds": 0,
    "cache_hits": 0,
    "single_flight_waits": 0,
    "single_flight_timeouts": 0,
    "errors": 0,
    "last_build_duration_ms": 0.0,
    "max_build_duration_ms": 0.0,
    "last_successful_build_ts": None,
    "last_error": "",
    "build_in_progress": False,
}

_SSE_LOCK = threading.Lock()
_SSE_METRICS: Dict[str, Any] = {
    "seq": 0,
    "active_clients": 0,
    "total_connections": 0,
    "total_disconnects": 0,
    "events_emitted": 0,
    "keepalives_emitted": 0,
    "resyncs_emitted": 0,
    "exceptions": 0,
    "last_loop_ms": 0.0,
    "max_loop_ms": 0.0,
    "last_change_ts": None,
    "last_error": "",
}


def get_state_cache_metrics() -> Dict[str, Any]:
    with _STATE_CACHE_LOCK:
        snap = dict(_STATE_BUILD_METRICS)
        snap["build_in_progress"] = bool(_STATE_BUILDING)
        snap["has_cached_state"] = _STATE_CACHE_BASE is not None
        return snap


def get_sse_metrics() -> Dict[str, Any]:
    with _SSE_LOCK:
        return dict(_SSE_METRICS)


def _next_sse_seq() -> int:
    with _SSE_LOCK:
        _SSE_METRICS["seq"] += 1
        return int(_SSE_METRICS["seq"])


def _attach_cache_meta(state: Dict[str, Any], *, cache_hit: bool, cache_stale: bool,
                       stale_reason: str = "", build_in_progress: bool = False) -> Dict[str, Any]:
    out = dict(state)
    with _STATE_CACHE_LOCK:
        last_ok = _STATE_BUILD_METRICS["last_successful_build_ts"]
        last_dur = _STATE_BUILD_METRICS["last_build_duration_ms"]
        last_err = _STATE_BUILD_METRICS["last_error"]
    out["cache_hit"] = bool(cache_hit)
    out["cache_stale"] = bool(cache_stale)
    out["build_in_progress"] = bool(build_in_progress)
    out["last_successful_build_ts"] = last_ok
    out["last_build_duration_ms"] = last_dur
    if stale_reason:
        out["stale_reason"] = stale_reason
    if last_err and cache_stale:
        out["build_error"] = last_err
    return out


def _file_sig(path: Optional[str]) -> Tuple[Any, int, int]:
    if not path:
        return ("", -1, -1)
    try:
        st = os.stat(path)
        return (path, int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (path, -1, -1)


def _refresh_cached_ages(state: Dict[str, Any], state_path: Optional[str], signal_path: Optional[str]) -> Dict[str, Any]:
    """Always recompute live signal/status ages so stale BET directives can never appear fresh."""
    out = dict(state)
    now_ts = time.time()
    status_age = None
    signal_age = None
    try:
        if state_path and os.path.isfile(state_path):
            status_age = round(max(0.0, now_ts - os.path.getmtime(state_path)), 2)
    except Exception:
        pass
    try:
        if signal_path and os.path.isfile(signal_path):
            signal_age = round(max(0.0, now_ts - os.path.getmtime(signal_path)), 2)
    except Exception:
        pass

    sig = out.get("signal") if isinstance(out.get("signal"), dict) else {}
    sig_stale, sig_parsed_age = check_staleness(sig)
    if signal_age is None:
        signal_age = sig_parsed_age
    effective_sig_ts = _parse_ts(sig.get("timestamp"))
    if effective_sig_ts is None and signal_age is not None:
        effective_sig_ts = now_ts - signal_age
    sig_fresh = bool(effective_sig_ts is not None and (now_ts - effective_sig_ts) <= SIGNAL_FRESH_SECONDS) if sig else False
    if not sig_fresh and not sig_stale and effective_sig_ts is None:
        sig_fresh = bool(out.get("signal_fresh"))

    status_stale = bool(status_age is not None and status_age > STATUS_STALE_SECONDS)
    out["signal_stale"] = sig_stale
    out["signal_fresh"] = bool(sig_fresh and not sig_stale)
    out["signal_age_seconds"] = signal_age
    out["status_age_seconds"] = status_age
    out["status_stale"] = status_stale
    out["timestamp"] = _utc_now_iso(timespec="seconds")

    acct = out.get("account")
    if isinstance(acct, dict):
        acct = dict(acct)
        acct["signal_fresh"] = bool(sig_fresh and not sig_stale)
        if status_stale and out.get("data_source") == "live":
            out["data_source"] = "live_stale"
            acct["source"] = "live_stale"
        out["account"] = acct
    game = out.get("game")
    if isinstance(game, dict):
        game = dict(game)
        game["signal_fresh"] = bool(sig_fresh and not sig_stale)
        out["game"] = game

    last_r = out.get("last_round") if isinstance(out.get("last_round"), dict) else {}
    rf_ts = _dc_parse_ts_epoch(last_r.get("round_end_time") or last_r.get("timestamp"))
    rf_age = round(max(0.0, now_ts - rf_ts), 2) if rf_ts is not None else None
    dec = out.get("decision") if isinstance(out.get("decision"), dict) else None
    freshness = evaluate_dashboard_freshness(
        data_source=str(out.get("data_source") or "unknown"),
        status_age_seconds=status_age,
        signal_age_seconds=signal_age,
        signal_stale_flag=bool(sig_stale),
        status_stale_flag=bool(status_stale),
        cache_stale=bool(out.get("cache_stale", False)),
        stale_reason=str(out.get("stale_reason") or ""),
        build_in_progress=bool(out.get("build_in_progress", False)),
        data_integrity=out.get("data_integrity") if isinstance(out.get("data_integrity"), dict) else {},
        decision=dec,
        status_data=out.get("betting_status") if isinstance(out.get("betting_status"), dict) else {},
        raw_p1_action=str((acct or {}).get("p1_action") or (game or {}).get("p1_action") or "WAIT"),
        raw_p2_action=str((acct or {}).get("p2_action") or (game or {}).get("p2_action") or "WAIT"),
        round_feed_age_seconds=rf_age,
        signal_stale_threshold=SIGNAL_STALE_SECONDS,
        status_stale_threshold=STATUS_STALE_SECONDS,
        round_feed_stale_threshold=ROUND_FEED_STALE_SECONDS,
        decision_ttl_seconds=DECISION_TTL_SECONDS,
        now_ts=now_ts,
    )
    out["freshness"] = freshness
    out["health_state"] = freshness["health_state"]
    out["lifecycle_state"] = freshness["lifecycle_state"]
    out["actionable"] = freshness["actionable"]
    out["p1_actionable"] = freshness["p1_actionable"]
    out["p2_actionable"] = freshness["p2_actionable"]
    out["effective_p1_action"] = freshness["effective_p1_action"]
    out["effective_p2_action"] = freshness["effective_p2_action"]
    return out


def build_state() -> Dict[str, Any]:
    """Single-flight snapshot builder with bounded peer wait and explicit stale state (DASH-005)."""
    global _STATE_CACHE_SIG, _STATE_CACHE_AT, _STATE_CACHE_BASE, _STATE_BUILDING
    sim_account.check_midnight_reset()
    state_path = resolve_path(STATE_BASENAME)
    signal_path = resolve_path(SIGNAL_BASENAME)
    tl_path = resolve_path("tail_lock_alert.json") or resolve_path(os.path.join("analysis_report", "tail_lock_alert.json"))
    r_path = resolve_path(ROUNDS_REL)
    sig = (
        _file_sig(state_path),
        _file_sig(signal_path),
        _file_sig(tl_path),
        _file_sig(r_path),
    )

    def _meta_unlocked(state_obj: Dict[str, Any], *, cache_hit: bool, cache_stale: bool,
                       stale_reason: str = "", build_in_progress: bool = False) -> Dict[str, Any]:
        out = dict(state_obj)
        out["cache_hit"] = bool(cache_hit)
        out["cache_stale"] = bool(cache_stale)
        out["build_in_progress"] = bool(build_in_progress)
        out["last_successful_build_ts"] = _STATE_BUILD_METRICS["last_successful_build_ts"]
        out["last_build_duration_ms"] = _STATE_BUILD_METRICS["last_build_duration_ms"]
        if stale_reason:
            out["stale_reason"] = stale_reason
        if _STATE_BUILD_METRICS["last_error"] and cache_stale:
            out["build_error"] = _STATE_BUILD_METRICS["last_error"]
        return out

    is_builder = False
    with _STATE_CACHE_COND:
        now_mono = time.monotonic()
        if (
            _STATE_CACHE_BASE is not None
            and _STATE_CACHE_SIG == sig
            and (now_mono - _STATE_CACHE_AT) < _STATE_CACHE_MAX_TTL_SEC
        ):
            _STATE_BUILD_METRICS["cache_hits"] += 1
            cached = _STATE_CACHE_BASE
            return _meta_unlocked(
                _refresh_cached_ages(cached, state_path, signal_path),
                cache_hit=True,
                cache_stale=False,
                build_in_progress=_STATE_BUILDING,
            )

        if _STATE_BUILDING:
            _STATE_BUILD_METRICS["single_flight_waits"] += 1
            deadline = time.monotonic() + _STATE_BUILD_WAIT_TIMEOUT_SEC
            while _STATE_BUILDING:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _STATE_BUILD_METRICS["single_flight_timeouts"] += 1
                    if _STATE_CACHE_BASE is not None:
                        return _meta_unlocked(
                            _refresh_cached_ages(_STATE_CACHE_BASE, state_path, signal_path),
                            cache_hit=True,
                            cache_stale=True,
                            stale_reason="single_flight_wait_timeout",
                            build_in_progress=True,
                        )
                    return _meta_unlocked(
                        {
                            "ok": False,
                            "data_source": "building",
                            "signal_fresh": False,
                            "signal_stale": True,
                            "status_stale": True,
                            "timestamp": _utc_now_iso(timespec="seconds"),
                        },
                        cache_hit=False,
                        cache_stale=True,
                        stale_reason="initial_build_timeout",
                        build_in_progress=True,
                    )
                _STATE_CACHE_COND.wait(timeout=remaining)

            if _STATE_CACHE_BASE is not None:
                _STATE_BUILD_METRICS["cache_hits"] += 1
                stale_after_wait = (_STATE_CACHE_SIG != sig)
                return _meta_unlocked(
                    _refresh_cached_ages(_STATE_CACHE_BASE, state_path, signal_path),
                    cache_hit=True,
                    cache_stale=stale_after_wait,
                    stale_reason="sig_changed_during_wait" if stale_after_wait else "",
                    build_in_progress=False,
                )

        _STATE_BUILDING = True
        is_builder = True

    t0 = time.monotonic()
    try:
        fresh = _build_state_uncached(state_path, signal_path)
        dur_ms = round(max(0.0, (time.monotonic() - t0) * 1000.0), 3)
        now_ok = time.time()
        with _STATE_CACHE_COND:
            _STATE_CACHE_SIG = sig
            _STATE_CACHE_AT = time.monotonic()
            _STATE_CACHE_BASE = fresh
            _STATE_BUILD_METRICS["builds"] += 1
            _STATE_BUILD_METRICS["last_build_duration_ms"] = dur_ms
            if dur_ms > _STATE_BUILD_METRICS["max_build_duration_ms"]:
                _STATE_BUILD_METRICS["max_build_duration_ms"] = dur_ms
            _STATE_BUILD_METRICS["last_successful_build_ts"] = now_ok
            _STATE_BUILD_METRICS["last_error"] = ""
        return _attach_cache_meta(
            fresh,
            cache_hit=False,
            cache_stale=False,
            build_in_progress=False,
        )
    except Exception as exc:
        dur_ms = round(max(0.0, (time.monotonic() - t0) * 1000.0), 3)
        with _STATE_CACHE_COND:
            _STATE_BUILD_METRICS["errors"] += 1
            _STATE_BUILD_METRICS["last_build_duration_ms"] = dur_ms
            _STATE_BUILD_METRICS["last_error"] = f"{type(exc).__name__}: {exc}"[:240]
            fallback = _STATE_CACHE_BASE
        if fallback is not None:
            return _attach_cache_meta(
                _refresh_cached_ages(fallback, state_path, signal_path),
                cache_hit=True,
                cache_stale=True,
                stale_reason="build_exception",
                build_in_progress=False,
            )
        raise
    finally:
        if is_builder:
            with _STATE_CACHE_COND:
                _STATE_BUILDING = False
                _STATE_CACHE_COND.notify_all()


def _build_state_uncached(state_path: Optional[str], signal_path: Optional[str]) -> Dict[str, Any]:
    status = read_json_safe(state_path)
    signal = read_json_safe(signal_path)
    read_err = status.pop("_read_error", None) if isinstance(status, dict) else None
    sig_err = signal.pop("_read_error", None) if isinstance(signal, dict) else None

    strategy = status.get("strategy") if isinstance(status.get("strategy"), dict) else {}
    cra_raw = status.get("capital_risk_authority")
    cra = cra_raw if isinstance(cra_raw, dict) else {}
    balance_block = status.get("balance") if isinstance(status.get("balance"), dict) else {}

    has_live = bool(status) and not read_err and any(
        k in status
        for k in (
            "dry_run_balance", "real_balance", "last_signal", "strategy",
            "auto_bet_enabled", "last_updated", "dry_run", "total_equity",
            "current_balance",
        )
    )

    dry_run = bool(status.get("dry_run", True)) if has_live else True
    sim_dict = sim_account.to_dict()

    if has_live:
        if dry_run:
            bal = _f(
                status.get("dry_run_balance"),
                _f(balance_block.get("current"), _f(status.get("total_equity"), _f(status.get("current_balance"), 0.0))),
            )
            peak = _f(status.get("dry_run_peak_balance"), _f(status.get("peak_balance"), bal))
            opening = _f(status.get("dry_run_opening_balance"), bal)
        else:
            bal = _f(
                status.get("real_balance"),
                _f(balance_block.get("current"), _f(status.get("total_equity"), _f(status.get("current_balance"), 0.0))),
            )
            peak = _f(status.get("peak_balance"), bal)
            opening = _f(status.get("real_opening_balance"), bal)
        data_source = "live"
    else:
        bal = sim_dict["balance"]
        peak = sim_dict["peak"]
        opening = SIM_DEFAULT_BALANCE
        data_source = "no_status_file" if not state_path else "status_unreadable"

    reserved_raw = _f(status.get("reserved_profits_banked"), _f(balance_block.get("reserved_profits_banked"), 0.0))
    reserved = min(max(0.0, reserved_raw), max(0.0, bal))
    accounting_warning = None
    if reserved_raw < 0 or reserved_raw > max(0.0, bal) + 0.01:
        accounting_warning = (
            f"Stored banked reserve {reserved_raw:.2f} KES is outside the current "
            f"equity range 0–{max(0.0, bal):.2f} KES; display is clamped pending ledger reconciliation."
        )
    # The reserve is a ring-fenced subset of equity. Derive available funds from
    # the same canonical balance so consumers cannot add a duplicate reserve.
    wagerable = round(max(0.0, bal - reserved), 2)
    p2_budget = _f(status.get("p2_generation_budget"), _f(strategy.get("p2_generation_budget"), 0.0))
    daily_profit = _f(strategy.get("profit"), _f(status.get("session_profit"), bal - opening if has_live and opening else sim_dict["daily_profit"]))
    drawdown = 0.0
    if peak > 0:
        drawdown = max(0.0, ((peak - bal) / peak) * 100.0)

    current_streak = _i(strategy.get("current_streak"), _i(status.get("current_streak"), 0))
    current_T = _i(strategy.get("current_T"), _i(strategy.get("base_T"), _i(status.get("current_T"), 0)))
    current_M = _i(strategy.get("current_M"), _i(strategy.get("base_M"), _i(status.get("current_M"), 0)))
    martingale_step = _i(strategy.get("martingale_step"), _i(status.get("martingale_step"), 0))

    status_sig = _normalize_action(status.get("last_signal"))
    status_stake = _f(status.get("last_stake"), 0.0)
    status_reason = str(status.get("last_reason") or "")
    status_ts = _parse_ts(status.get("last_updated") or status.get("timestamp"))

    sig_action_raw = signal.get("action") if signal else None
    panel1 = signal.get("panel1") if isinstance(signal.get("panel1"), dict) else {}
    panel2 = signal.get("panel2") if isinstance(signal.get("panel2"), dict) else {}
    sig_ts = _parse_ts(signal.get("timestamp")) if signal else None
    sig_mtime = None
    if signal_path and os.path.isfile(signal_path):
        try:
            sig_mtime = os.path.getmtime(signal_path)
        except Exception:
            pass
    effective_sig_ts = sig_ts or sig_mtime

    signal_fresh = False
    if effective_sig_ts:
        signal_fresh = (time.time() - effective_sig_ts) <= SIGNAL_FRESH_SECONDS
    elif signal and sig_action_raw:
        signal_fresh = True

    last_signal = status_sig
    last_stake = status_stake
    last_reason = status_reason
    signal_source = "status"

    if signal and not sig_err:
        file_action = _normalize_action(sig_action_raw or panel1.get("action"))
        file_stake = _f(signal.get("stake"), _f(panel1.get("stake"), 0.0))
        sig_is_test = str(signal.get("source") or "").strip().lower() == "manual_test_ingest"
        # NEVER allow a stale or synthetic test signal_state.json BET to override live status WAIT.
        sig_newer_than_status = bool(
            effective_sig_ts and status_ts and effective_sig_ts >= status_ts
        ) or bool(effective_sig_ts and not status_ts)
        should_prefer = (
            not sig_is_test
            and signal_fresh
            and bool(file_action)
            and (
                sig_newer_than_status
                or (file_action in ("WIN", "LOSS", "STOP") and sig_newer_than_status)
            )
        )
        if should_prefer:
            last_signal = file_action
            if file_stake > 0 or file_action == "BET":
                last_stake = file_stake if file_stake > 0 else last_stake
            signal_source = "signal_state"
            if not last_reason:
                last_reason = f"signal_state: {file_action} panel={signal.get('panel', 1)}"

    if not last_reason:
        last_reason = (
            "Status file not found — run dashboard from the bot folder or set F35_STATUS_FILE"
            if data_source != "live"
            else "Waiting for engine signal"
        )

    p1_action = _normalize_action(panel1.get("action") or (last_signal if signal.get("panel", 1) == 1 else "WAIT"))
    p1_stake = _f(panel1.get("stake"), last_stake if signal.get("panel", 1) == 1 else 0.0)
    p1_step = _i(panel1.get("step"), martingale_step)
    p1_target = _f(panel1.get("target"), 2.0)
    p2_action = _normalize_action(panel2.get("action") or "WAIT")
    p2_stake = _f(panel2.get("stake"), _f(strategy.get("sec_current_stake"), 0.0))
    p2_step = _i(panel2.get("step"), _i(strategy.get("sec_compound_step"), 0))
    p2_target = _f(panel2.get("target"), _f(strategy.get("sec_target_multiplier"), 2.0))

    hunter_raw = signal.get("hunter") if isinstance(signal.get("hunter"), dict) else {}
    if not hunter_raw and isinstance(status.get("hunter"), dict):
        hunter_raw = status.get("hunter") or {}
    h_action = _normalize_action(hunter_raw.get("action") or hunter_raw.get("state") or "WAIT")
    hunter_panel = {
        "action": h_action,
        "stake": _f(hunter_raw.get("stake"), 0.0),
        "target": _f(hunter_raw.get("target"), 10.0),
        "step": _i(hunter_raw.get("step"), 0),
        "tier": str(hunter_raw.get("tier") or "A"),
        "score": _f(hunter_raw.get("score"), 0.0),
        "state": str(hunter_raw.get("state") or h_action or "IDLE"),
        "transition": str(hunter_raw.get("transition") or ""),
        "clock": str(hunter_raw.get("clock") or ""),
        "shadow": bool(hunter_raw.get("shadow", True)),
        "reason": str(hunter_raw.get("arm_reason") or hunter_raw.get("reason") or ""),
        "budget_a": _f(hunter_raw.get("budget_a"), 0.0),
        "budget_b": _f(hunter_raw.get("budget_b"), 0.0),
    }

    cra_action = cra.get("action") or status.get("cra_action") or "—"
    cra_risk = cra.get("risk_level") or "—"
    cra_max = _f(cra.get("max_stake"), 0.0)

    data_integrity = _get_data_integrity_snapshot(resolve_path(ROUNDS_REL))
    rounds, total_rounds_count, _ = read_rounds_with_total(50, integrity=data_integrity)
    recent_mults: List[float] = []
    for r in rounds[-25:]:
        m = r.get("crash_multiplier") or r.get("multiplier") or r.get("crash")
        try:
            recent_mults.append(round(float(m), 2))
        except Exception:
            pass

    wins_count = _i(status.get("wins"), sim_dict["daily_wins"] if not has_live else 0)
    losses_count = _i(status.get("losses"), sim_dict["daily_losses"] if not has_live else 0)
    total_wl = wins_count + losses_count
    win_rate = round((wins_count / total_wl) * 100.0, 1) if total_wl > 0 else sim_dict["win_rate"]

    account = {
        "balance": round(bal, 2),
        "peak": round(peak, 2),
        "opening": round(opening, 2),
        "daily_profit": round(daily_profit, 2),
        "daily_wins": wins_count,
        "daily_losses": losses_count,
        "win_rate": win_rate,
        "drawdown": round(drawdown, 2),
        "reserved_profits_banked": round(reserved, 2),
        "wagerable": round(wagerable, 2),
        "p2_generation_budget": round(p2_budget, 2),
        "total_equity": round(bal, 2),
        "equity_includes_banked_reserve": True,
        "accounting_warning": accounting_warning,
        "dry_run": dry_run,
        "auto_bet_enabled": bool(status.get("auto_bet_enabled", False)) if has_live else False,
        "last_signal": last_signal,
        "last_stake": round(last_stake, 2),
        "last_reason": last_reason,
        "current_streak": current_streak,
        "current_T": current_T,
        "current_M": current_M,
        "martingale_step": martingale_step if martingale_step else p1_step,
        "active_bet_sequence": bool(strategy.get("active_bet_sequence", False)) or last_signal == "BET",
        "sec_state": strategy.get("sec_state") or p2_action or "IDLE",
        "sec_compound_step": p2_step,
        "sec_target_rounds": _i(strategy.get("sec_target_rounds"), 0),
        "sec_target_multiplier": p2_target,
        "sec_current_stake": p2_stake,
        "cra_action": cra_action,
        "cra_risk_level": cra_risk,
        "cra_max_stake": round(cra_max, 2),
        "panels_count": _i(status.get("panels_count"), 0),
        "last_updated": status.get("last_updated") or status.get("timestamp"),
        "source": data_source,
        "signal_source": signal_source,
        "signal_fresh": signal_fresh,
        "p1_action": p1_action,
        "p1_stake": round(p1_stake, 2),
        "p1_step": p1_step,
        "p1_target": p1_target,
        "p2_action": p2_action,
        "p2_stake": round(p2_stake, 2),
        "p2_step": p2_step,
        "p2_target": p2_target,
        "mode": str(status.get("mode") or ("DRY_RUN_VIRTUAL" if dry_run else "LIVE_REAL")),
        "virtual_ledger": status.get("virtual_ledger") if isinstance(status.get("virtual_ledger"), dict) else None,
        "unified_runtime": status.get("unified_runtime") if isinstance(status.get("unified_runtime"), dict) else None,
    }

    game = {
        "last_signal": last_signal,
        "last_stake": round(last_stake, 2),
        "last_reason": last_reason,
        "current_streak": current_streak,
        "current_T": current_T,
        "current_M": current_M,
        "martingale_step": account["martingale_step"],
        "sec_state": account["sec_state"],
        "sec_target_multiplier": p2_target,
        "sec_current_stake": p2_stake,
        "sec_compound_step": p2_step,
        "sec_target_rounds": account["sec_target_rounds"],
        "dry_run": dry_run,
        "auto_bet_enabled": account["auto_bet_enabled"],
        "cra_action": cra_action,
        "panels_count": account["panels_count"],
        "recent_multipliers": recent_mults,
        "reserved_profits_banked": account["reserved_profits_banked"],
        "wagerable": account["wagerable"],
        "total_equity": account["total_equity"],
        "equity_includes_banked_reserve": True,
        "accounting_warning": account["accounting_warning"],
        "p2_generation_budget": account["p2_generation_budget"],
        "p1_action": p1_action,
        "p1_stake": round(p1_stake, 2),
        "p2_action": p2_action,
        "p2_stake": round(p2_stake, 2),
        "signal_source": signal_source,
        "signal_fresh": signal_fresh,
        "round_number": _i(signal.get("round_number"), 0),
    }

    tail_lock = read_tail_lock(signal)
    fusion_block = status.get("fusion") if isinstance(status.get("fusion"), dict) else (signal.get("fusion") if isinstance(signal.get("fusion"), dict) else {})
    intelligence_block = status.get("intelligence") if isinstance(status.get("intelligence"), dict) else (signal.get("intelligence") if isinstance(signal.get("intelligence"), dict) else {})
    settlement_guard_block = status.get("settlement_guard") if isinstance(status.get("settlement_guard"), dict) else {}

    status_age = None
    signal_age = None
    status_mtime_iso = None
    try:
        if state_path and os.path.isfile(state_path):
            mt = os.path.getmtime(state_path)
            status_age = round(max(0.0, time.time() - mt), 2)
            status_mtime_iso = datetime.fromtimestamp(mt, tz=timezone.utc).isoformat(timespec="seconds")
    except Exception:
        pass
    try:
        if signal_path and os.path.isfile(signal_path):
            mt = os.path.getmtime(signal_path)
            signal_age = round(max(0.0, time.time() - mt), 2)
    except Exception:
        pass

    sig_stale, sig_parsed_age = check_staleness(signal)
    if signal_age is None:
        signal_age = sig_parsed_age

    status_stale = bool(status_age is not None and status_age > STATUS_STALE_SECONDS)
    if status_stale and data_source == "live":
        data_source = "live_stale"
        account["source"] = data_source

    live_status = status if has_live else {}
    round_feed_source = (
        "sqlite_db_manager"
        if int(data_integrity.get("canonical_rounds") or 0) > 0
        else ("jsonl_fallback" if rounds else "empty")
    )
    # Prefer authoritative decision snapshot from status if newer/matching; otherwise signal.
    status_dec = status.get("decision") if isinstance(status.get("decision"), dict) else None
    signal_dec = signal.get("decision") if isinstance(signal.get("decision"), dict) else None
    authoritative_decision = None
    if status_dec and signal_dec:
        st_dec_ts = _dc_parse_ts_epoch(status_dec.get("created_at_utc")) or 0.0
        sg_dec_ts = _dc_parse_ts_epoch(signal_dec.get("created_at_utc")) or 0.0
        authoritative_decision = status_dec if st_dec_ts >= sg_dec_ts else signal_dec
    else:
        authoritative_decision = status_dec or signal_dec

    last_round_obj = rounds[-1] if rounds else None
    rf_ts = _dc_parse_ts_epoch((last_round_obj or {}).get("round_end_time") or (last_round_obj or {}).get("timestamp"))
    rf_age = round(max(0.0, time.time() - rf_ts), 2) if rf_ts is not None else None
    dec_validation = validate_decision_consistency(
        authoritative_decision,
        status_data=live_status,
        max_decision_age_seconds=DECISION_TTL_SECONDS,
    )
    freshness = evaluate_dashboard_freshness(
        data_source=data_source,
        status_age_seconds=status_age,
        signal_age_seconds=signal_age,
        signal_stale_flag=bool(sig_stale),
        status_stale_flag=bool(status_stale),
        cache_stale=False,
        data_integrity=data_integrity,
        decision=authoritative_decision,
        status_data=live_status,
        raw_p1_action=p1_action,
        raw_p2_action=p2_action,
        round_feed_age_seconds=rf_age,
        signal_stale_threshold=SIGNAL_STALE_SECONDS,
        status_stale_threshold=STATUS_STALE_SECONDS,
        round_feed_stale_threshold=ROUND_FEED_STALE_SECONDS,
        decision_ttl_seconds=DECISION_TTL_SECONDS,
    )
    completed_round_no = _i(
        (authoritative_decision or {}).get("completed_round_number"),
        _i((last_round_obj or {}).get("round_number"), 0),
    )
    target_round_no = _i(
        (authoritative_decision or {}).get("target_round_number"),
        0,
    )
    return {
        "ok": True,
        "account": account,
        "sim_account": sim_dict,
        "game": game,
        "data_source": data_source,
        "round_feed_source": round_feed_source,
        "data_integrity": data_integrity,
        "signal_source": signal_source,
        "signal_fresh": bool(signal_fresh and not sig_stale),
        "signal_stale": sig_stale,
        "status_age_seconds": status_age,
        "signal_age_seconds": signal_age,
        "round_feed_age_seconds": rf_age,
        "status_mtime": status_mtime_iso,
        "status_stale": status_stale,
        "health_state": freshness["health_state"],
        "lifecycle_state": freshness["lifecycle_state"],
        "actionable": freshness["actionable"],
        "p1_actionable": freshness["p1_actionable"],
        "p2_actionable": freshness["p2_actionable"],
        "effective_p1_action": freshness["effective_p1_action"],
        "effective_p2_action": freshness["effective_p2_action"],
        "freshness": freshness,
        "decision": authoritative_decision,
        "decision_validation": dec_validation,
        "completed_round_number": completed_round_no,
        "target_round_number": target_round_no,
        "betting_status": live_status,
        "status": live_status,
        "signal": signal,
        "hunter": hunter_panel,
        "tail_lock": tail_lock,
        "fusion": fusion_block,
        "intelligence": intelligence_block,
        "settlement_guard": settlement_guard_block,
        "last_round": last_round_obj,
        "total_rounds": total_rounds_count,
        "total_rounds_recorded": total_rounds_count,
        "dry_run": dry_run,
        "auto_bet_enabled": account["auto_bet_enabled"],
        "timestamp": _utc_now_iso(timespec="seconds"),
    }


def create_app():
    if Flask is None:
        return None
    dist_dir = os.path.join(_SCRIPT_DIR, "dist")
    has_dist = os.path.exists(dist_dir) and os.path.exists(os.path.join(dist_dir, "index.html"))

    app = Flask(
        __name__,
        static_folder=os.path.join(dist_dir, "assets") if has_dist else None,
        static_url_path="/assets" if has_dist else None,
    )
    install_auth(app, service_name="cockpit", dashboard_port=PORT)

    @app.get("/login")
    def login_page():
        next_url = request.args.get("next", "")
        next_json = json.dumps(next_url).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        return Response(f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>The Cockpit sign in</title>
<style>body{{margin:0;background:#07111f;color:#e2e8f0;font:15px Segoe UI,Arial;display:grid;min-height:100vh;place-items:center}}main{{width:min(390px,90vw);padding:30px;background:#111c2d;border:1px solid #334155;border-radius:16px}}h1{{margin:0 0 8px;color:#67e8f9}}label{{display:block;margin-top:16px;color:#cbd5e1}}input{{box-sizing:border-box;width:100%;padding:12px;margin-top:6px;border-radius:8px;border:1px solid #475569;background:#020617;color:white}}button{{margin-top:20px;width:100%;padding:12px;background:#0891b2;border:0;border-radius:8px;color:white;font-weight:700;cursor:pointer}}#message{{margin-top:14px;color:#fbbf24;line-height:1.5}}</style></head><body><main><h1>THE COCKPIT</h1><div>Local account sign in</div><form id="login"><label>Username<input name="username" autocomplete="username" required></label><label>Password<input type="password" name="password" autocomplete="current-password" required></label><button>Sign in</button></form><div id="message" role="status"></div></main>
<script>const next={next_json};fetch('/auth/me').then(r=>r.json()).then(x=>{{if(x.setup_required)document.getElementById('message').textContent='No accounts exist yet. In the project terminal run: python security_manager.py create-user --username YOUR_NAME --role ceo';}});document.getElementById('login').addEventListener('submit',async e=>{{e.preventDefault();const f=new FormData(e.currentTarget);const r=await fetch('/auth/login',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{username:f.get('username'),password:f.get('password'),next}})}});const d=await r.json();if(r.ok)location.href=d.next;else document.getElementById('message').textContent=d.error||'Sign in failed';}});</script></body></html>''', mimetype="text/html")

    @app.get("/healthz")
    def healthz():
        feed_path = resolve_path(ROUNDS_REL)
        feed_status = round_data_status(feed_path)
        snap = build_state()
        data_integrity = snap.get("data_integrity") if isinstance(snap.get("data_integrity"), dict) else {}
        return jsonify({
            "status": "ok" if data_integrity.get("status") != "unavailable" else "degraded",
            "health_state": snap.get("health_state", "UNKNOWN"),
            "lifecycle_state": snap.get("lifecycle_state", "UNKNOWN"),
            "actionable": bool(snap.get("actionable", False)),
            "round_feed_available": bool((data_integrity.get("canonical_rounds") or 0) > 0 or (feed_path and os.path.isfile(feed_path))),
            "round_indexing": bool(feed_status.get("counting") or data_integrity.get("indexing")),
            "round_total_known": bool(feed_status.get("total_known")),
            "data_integrity": data_integrity,
            "dist_compiled": bool(has_dist),
            "state_cache": get_state_cache_metrics(),
            "sse": get_sse_metrics(),
            "timestamp": _utc_now_iso(),
        })

    @app.after_request
    def add_cors_headers(response):
        if request.path == "/api/events" or response.mimetype == "text/event-stream":
            response.headers["Cache-Control"] = "no-cache, no-transform"
            response.headers["X-Accel-Buffering"] = "no"
            response.headers["Connection"] = "keep-alive"
        else:
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.path.startswith(("/login", "/auth/")):
            response.headers["X-Frame-Options"] = "DENY"
        else:
            response.headers["Content-Security-Policy"] = "frame-ancestors 'self' http://127.0.0.1:* http://localhost:*"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.route("/")
    def index():
        if has_dist:
            return send_from_directory(dist_dir, "index.html")
        import html as _html
        escaped_dist = _html.escape(dist_dir)
        return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <title>F-35 Tactical Cockpit — UI Build Unavailable</title>
    <link rel="icon" type="image/jpeg" href="/assets/images/f35_aviator_logo_1790611390286.jpg" />
    <style>
        body {{ background: #0a0e17; color: #e2e8f0; font-family: 'Segoe UI', system-ui, sans-serif; padding: 32px; margin: 0; }}
        .card {{ background: #111927; border: 1px solid #f59e0b; border-radius: 10px; padding: 24px; max-width: 780px; margin: auto; }}
        h1 {{ color: #fbbf24; margin: 0 0 8px; font-size: 20px; }}
        .status {{ color: #38bdf8; font-weight: 600; }}
        code {{ background: #020617; border: 1px solid #334155; padding: 2px 6px; border-radius: 4px; color: #67e8f9; }}
        ul {{ line-height: 1.7; }}
        a {{ color: #00e5ff; text-decoration: none; }}
        a:hover {{ text-decoration: underline; }}
    </style>
</head>
<body>
    <div class="card">
        <h1>Compiled Web UI (dist/) Is Unavailable</h1>
        <p class="status">Telemetry API server is online, but the compiled React SPA bundle was not found.</p>
        <p>Expected build directory: <code>{escaped_dist}</code> (missing <code>index.html</code>).</p>
        <ul>
            <li>This page does not auto-reload to avoid masking the missing frontend build.</li>
            <li>Build the frontend bundle with <code>npm run build</code> and reload this page.</li>
            <li>Diagnostic &amp; API endpoints: <a href="/healthz">/healthz</a> | <a href="/api/state">/api/state</a> | <a href="/api/debug">/api/debug</a> | <a href="/api/events">/api/events (SSE)</a> | <a href="/api/sessions">/api/sessions</a></li>
        </ul>
    </div>
</body>
</html>""", 503, {"Content-Type": "text/html; charset=utf-8"}

    @app.route("/api/info")
    @allowed_roles("ceo")
    def info():
        return jsonify({
            "status": "online",
            "system": "F-35 Cockpit Unified Observer",
            "tagline": "WE LOCK. WE STRIKE. IT NEVER ESCAPES.",
            "auth_protected": True,
            "role_based": True,
            "endpoints": ["/api/state", "/api/events", "/api/rounds", "/api/toggle_mode", "/api/ack", "/api/blackbox", "/api/sessions"],
        })

    @app.route("/api/state")
    def state():
        try:
            return jsonify(_public_telemetry(build_state()))
        except Exception as e:
            return jsonify({"ok": False, "error": "Telemetry state is temporarily unavailable.", "timestamp": _utc_now_iso(timespec="seconds")}), 500

    @app.route("/api/debug")
    @allowed_roles("ceo")
    def api_debug():
        sp = resolve_path(STATE_BASENAME)
        sigp = resolve_path(SIGNAL_BASENAME)
        status = read_json_safe(sp)
        signal = read_json_safe(sigp)
        sample = build_state()
        return jsonify({
            "cwd": os.getcwd(),
            "script_dir": _SCRIPT_DIR,
            "status_file": sp,
            "status_exists": bool(sp and os.path.isfile(sp)),
            "status_age_seconds": sample.get("status_age_seconds"),
            "status_size": os.path.getsize(sp) if sp and os.path.isfile(sp) else 0,
            "signal_file": sigp,
            "signal_exists": bool(sigp and os.path.isfile(sigp)),
            "signal_age_seconds": sample.get("signal_age_seconds"),
            "signal_action": signal.get("action") if isinstance(signal, dict) else None,
            "status_last_signal": status.get("last_signal") if isinstance(status, dict) else None,
            "fused_signal": sample.get("game", {}).get("last_signal"),
            "signal_source": sample.get("signal_source"),
            "data_source": sample.get("data_source"),
            "round_feed_source": sample.get("round_feed_source"),
            "data_integrity": sample.get("data_integrity"),
            "tail_lock_active": bool((sample.get("tail_lock") or {}).get("active")),
            "hunter_state": (sample.get("hunter") or {}).get("state"),
            "dist_compiled": bool(has_dist),
            "state_cache": get_state_cache_metrics(),
            "sse": get_sse_metrics(),
            "search_roots": _expand_search_roots()[:12],
        })

    images_dir = os.path.join(_SCRIPT_DIR, "src", "assets", "images")
    public_images_dir = os.path.join(_SCRIPT_DIR, "public", "assets", "images")
    dist_images_dir = os.path.join(dist_dir, "assets", "images")
    dist_assets_dir = os.path.join(dist_dir, "assets")
    default_badge_name = "f35_aviator_logo_1790611390286.jpg"

    @app.route("/src/assets/images/<path:filename>")
    @app.route("/assets/images/<path:filename>")
    def serve_src_images(filename):
        for candidate_dir in (images_dir, public_images_dir, dist_images_dir):
            if os.path.exists(candidate_dir) and os.path.isfile(os.path.join(candidate_dir, filename)):
                return send_from_directory(candidate_dir, filename)
        if os.path.exists(dist_assets_dir):
            base_prefix = filename.split(".")[0]
            for f in os.listdir(dist_assets_dir):
                if base_prefix in f:
                    return send_from_directory(dist_assets_dir, f)
        return jsonify({"error": "image not found"}), 404

    @app.route("/favicon.ico")
    def serve_favicon():
        for candidate_dir in (public_images_dir, images_dir, dist_images_dir):
            if os.path.isfile(os.path.join(candidate_dir, default_badge_name)):
                return send_from_directory(candidate_dir, default_badge_name)
        return "", 204

    aistudio_public_dir = os.path.join(_SCRIPT_DIR, "public", "assets", "aistudio")
    aistudio_dist_dir = os.path.join(dist_dir, "assets", "aistudio")

    @app.route("/assets/aistudio/<path:filename>")
    @app.route("/public/assets/aistudio/<path:filename>")
    def serve_aistudio_assets(filename):
        if os.path.exists(aistudio_public_dir) and os.path.isfile(os.path.join(aistudio_public_dir, filename)):
            return send_from_directory(aistudio_public_dir, filename)
        if os.path.exists(aistudio_dist_dir) and os.path.isfile(os.path.join(aistudio_dist_dir, filename)):
            return send_from_directory(aistudio_dist_dir, filename)
        # Fallback to shipped F-35 badge if legacy PNG filename is absent
        if "badge" in filename.lower():
            for candidate_dir in (images_dir, public_images_dir):
                if os.path.isfile(os.path.join(candidate_dir, default_badge_name)):
                    return send_from_directory(candidate_dir, default_badge_name)
        return jsonify({"error": "asset not found"}), 404

    @app.route("/api/rounds", methods=["GET", "POST"])
    def api_rounds():
        if request.method == "POST":
            identity = current_user() or {}
            if identity.get("role") not in ("ceo", "supervisor"):
                return jsonify({"error": "forbidden"}), 403
            try:
                if os.getenv("F35_ALLOW_TEST_ROUND_INGEST", "false").lower() != "true":
                    return jsonify({"error": "Manual test-round ingestion is disabled. Set F35_ALLOW_TEST_ROUND_INGEST=true only for local simulation."}), 403
                data = request.get_json(force=True) or {}
                tail, total_count, resolved_jsonl = read_rounds_with_total(limit=1)
                next_r = data.get("round_number") or (tail[-1]["round_number"] + 1 if tail and "round_number" in tail[-1] else total_count + 1)
                crash = float(data.get("crash_multiplier") or data.get("crash") or 1.0)
                now_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                new_round = {
                    "round_number": data.get("round_number"),
                    "timestamp": now_str,
                    "crash_multiplier": crash,
                    "crash_detected_source": "manual_test_ingest",
                    "integrity_status": "SIMULATED",
                    "round_duration_seconds": float(data.get("round_duration_seconds", round(crash * 1.5, 1))),
                    "total_bets_placed": int(data.get("total_bets_placed", 1450)),
                    "bets_won": int(data.get("bets_won", 650 if crash >= 2.0 else 120)),
                    "bets_lost": int(data.get("bets_lost", 800 if crash >= 2.0 else 1330)),
                }
                jsonl_path = resolved_jsonl or os.path.join(_SCRIPT_DIR, ROUNDS_REL)
                if _db_manager is not None:
                    res = _db_manager.ingest_round(
                        new_round,
                        assign_round_number=not bool(new_round.get("round_number")),
                        jsonl_mirror_path=jsonl_path,
                        allow_jsonl_mirror=True,
                    )
                    if not res.get("accepted"):
                        return jsonify({"error": f"Round rejected by DB manager: {res.get('reason')}"}), 409
                    new_round = res.get("record") or new_round
                    next_r = res.get("round_number")
                else:
                    return jsonify({"error": "db_manager unavailable; refusing unvalidated JSONL write."}), 503

                # Never overwrite live engine signal_state.json with synthetic test data;
                # persist synthetic preview separately so manual operator mode stays isolated.
                test_sig_path = str(status_path("test_signal_state.json"))
                sig_data = {
                    "action": "WIN" if crash >= 2.0 else "LOSS",
                    "panel": 1,
                    "round_number": next_r,
                    "multiplier": crash,
                    "stake": 0.0,
                    "target": 2.0,
                    "source": "manual_test_ingest",
                    "simulated": True,
                    "timestamp": _utc_now_iso(),
                }
                with open(test_sig_path, "w", encoding="utf-8") as f:
                    json.dump(sig_data, f, indent=2)

                return jsonify({"success": True, "simulated": True, "round": new_round})
            except Exception as e:
                return jsonify({"error": str(e)}), 400

        try:
            limit_param = request.args.get("limit")
            limit = max(1, min(5000, int(limit_param))) if limit_param else 0
        except Exception:
            limit = 0
        rounds, total_count, resolved_jsonl = read_rounds_with_total(limit=limit)
        feed_status = round_data_status(resolved_jsonl)
        data_integrity = _get_data_integrity_snapshot(resolved_jsonl)
        round_feed_source = (
            "sqlite_db_manager"
            if int(data_integrity.get("canonical_rounds") or 0) > 0
            else ("jsonl_fallback" if rounds else "empty")
        )
        return jsonify({
            "rounds": _public_telemetry(rounds),
            "total": total_count,
            "roundFeedSource": round_feed_source,
            "dataIntegrity": data_integrity,
            "totalKnown": bool(round_feed_source == "sqlite_db_manager" or feed_status.get("total_known", False)),
            "indexing": feed_status.get("counting", False),
            "malformedRecords": feed_status.get("malformed", 0),
            "dataError": bool(feed_status.get("error") or data_integrity.get("status") == "degraded"),
            "liveFeedActive": bool(round_feed_source == "sqlite_db_manager" or (resolved_jsonl and os.path.exists(resolved_jsonl))),
            "timestamp": _utc_now_iso(),
        })

    @app.route("/api/toggle_mode", methods=["POST"])
    @allowed_roles("ceo", "supervisor")
    def api_toggle_mode():
        try:
            data = request.get_json(force=True) or {}
            status_path = resolve_path(STATE_BASENAME) or os.path.join(_SCRIPT_DIR, STATE_BASENAME)
            status_data = read_json_safe(status_path)
            new_dry = data.get("dry_run")
            if new_dry is None:
                new_dry = not status_data.get("dry_run", True)
            if not bool(new_dry) and os.getenv("F35_ALLOW_LIVE_MODE", "false").lower() != "true":
                return jsonify({"error": "Live mode switching is disabled. Set F35_ALLOW_LIVE_MODE=true in the local environment to opt in."}), 403
            status_data["dry_run"] = bool(new_dry)
            status_data["last_updated"] = _utc_now_iso()
            with open(status_path, "w", encoding="utf-8") as f:
                json.dump(status_data, f, indent=4)

            cfg_path = str(config_path())
            if os.path.exists(cfg_path):
                import re
                with open(cfg_path, "r", encoding="utf-8") as f:
                    content = f.read()
                content = re.sub(r"dry_run:\s*(true|false)", f"dry_run: {str(bool(new_dry)).lower()}", content)
                with open(cfg_path, "w", encoding="utf-8") as f:
                    f.write(content)

            return jsonify({
                "success": True,
                "dry_run": bool(new_dry),
                "mode": "DRY_RUN_SIMULATION" if new_dry else "LIVE_MONEY_MODE",
            })
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/sessions")
    @allowed_roles("ceo", "supervisor")
    def get_sessions():
        limit = min(500, int(request.args.get("limit", 100)))
        records = []
        if os.path.exists(SESSIONS_LEDGER_PATH):
            try:
                with open(SESSIONS_LEDGER_PATH, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            records.append(json.loads(line))
            except Exception:
                pass
        return jsonify({
            "sessions": records[-limit:],
            "total_records": len(records),
        })

    @app.route("/api/ack", methods=["POST"])
    def ack_signal():
        try:
            data = request.get_json(force=True) or {}
            identity = current_user() or {}
            live_state = build_state()
            ok, result, http_status = validate_and_build_ack_record(
                data,
                current_decision=live_state.get("decision") if isinstance(live_state.get("decision"), dict) else None,
                freshness=live_state.get("freshness") if isinstance(live_state.get("freshness"), dict) else None,
                operator=str(identity.get("username") or "anonymous"),
                operator_role=str(identity.get("role") or "user"),
                observer_ip=str(getattr(request, "remote_addr", "") or ""),
                require_actionable=True,
            )
            if not ok:
                return jsonify(result), http_status
            os.makedirs(os.path.dirname(ACKS_LEDGER_PATH) or ".", exist_ok=True)
            with open(ACKS_LEDGER_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(result) + "\n")
                f.flush()
            audit_event(identity.get("username"), identity.get("role"), "operator_ack_reported", {
                "ack_id": result["ack_id"],
                "decision_id": result["decision_id"],
                "panel": result["panel"],
                "target_round": result["target_round"],
                "approved_stake": result["approved_stake"],
                "actual_stake": result["actual_stake"],
            })
            return jsonify(result), 200
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 400

    @app.get("/api/acks")
    def list_acks():
        try:
            limit = max(1, min(200, int(request.args.get("limit", 50))))
        except Exception:
            limit = 50
        records: List[Dict[str, Any]] = []
        if os.path.isfile(ACKS_LEDGER_PATH):
            try:
                with open(ACKS_LEDGER_PATH, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            try:
                                records.append(json.loads(line))
                            except Exception:
                                continue
            except Exception:
                pass
        return jsonify({"acks": records[-limit:], "total": len(records)})

    @app.route("/api/blackbox")
    def get_blackbox():
        with blackbox_lock:
            return jsonify({
                "signals": _public_telemetry(list(blackbox_buffer)),
                "count": len(blackbox_buffer),
            })

    @app.route("/api/focus", methods=["GET", "POST"])
    def api_focus():
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            service = str(data.get("service") or "cockpit").strip().lower()
            if service not in ("cockpit", "live", "agm"):
                service = "cockpit"
            visible = bool(data.get("visible", True))
            focused = bool(data.get("focused", visible))
            snap = mark_active(service, visible=visible, focused=focused, force=bool(data.get("force", False)))
            return jsonify({"ok": True, "focus": snap})
        return jsonify({"ok": True, "focus": get_focus_snapshot()})

    @app.route("/api/events")
    def events_stream():
        last_event_id_raw = (request.headers.get("Last-Event-ID") or "").strip()
        try:
            client_last_seq = int(last_event_id_raw) if last_event_id_raw else None
        except ValueError:
            client_last_seq = None

        def generate() -> Generator[str, None, None]:
            last_sig_time = None
            last_auth_check = 0.0
            last_emit_mono = 0.0
            last_push_key = None
            needs_resync = True
            with _SSE_LOCK:
                _SSE_METRICS["active_clients"] += 1
                _SSE_METRICS["total_connections"] += 1
                cur_seq = int(_SSE_METRICS["seq"])
            try:
                if client_last_seq is not None and client_last_seq != cur_seq:
                    needs_resync = True
                while True:
                    loop_t0 = time.monotonic()
                    try:
                        now = loop_t0
                        if now - last_auth_check >= 15:
                            if not current_user():
                                break
                            last_auth_check = now
                        raw_state = build_state()
                        last_r = raw_state.get("last_round") or {}
                        sig_raw = raw_state.get("signal") or {}
                        push_key = (
                            raw_state.get("data_source"),
                            raw_state.get("health_state"),
                            raw_state.get("lifecycle_state"),
                            raw_state.get("actionable"),
                            (raw_state.get("decision") or {}).get("decision_id"),
                            raw_state.get("effective_p1_action"),
                            raw_state.get("effective_p2_action"),
                            raw_state.get("signal_fresh"),
                            raw_state.get("signal_stale"),
                            raw_state.get("status_stale"),
                            raw_state.get("cache_stale"),
                            sig_raw.get("timestamp"),
                            sig_raw.get("action"),
                            raw_state.get("account", {}).get("last_signal"),
                            raw_state.get("account", {}).get("last_stake"),
                            raw_state.get("account", {}).get("balance"),
                            last_r.get("round_number"),
                            last_r.get("crash_multiplier"),
                            raw_state.get("total_rounds"),
                            bool((raw_state.get("tail_lock") or {}).get("active")),
                            (raw_state.get("hunter") or {}).get("state"),
                        )
                        changed = (push_key != last_push_key)
                        should_emit = needs_resync or changed or ((now - last_emit_mono) >= 2.0)
                        if should_emit:
                            payload = _public_telemetry(raw_state)
                            sig = payload.get("signal") or {}
                            curr_sig_time = sig.get("timestamp")
                            if curr_sig_time and curr_sig_time != last_sig_time:
                                last_sig_time = curr_sig_time
                                record_blackbox_signal(sig)
                                action = str(sig.get("action") or "").upper()
                                panel = _i(sig.get("panel"), 1)
                                event_id = f"{sig.get('round_number', 0)}_{panel}_{curr_sig_time}"
                                if action == "WIN":
                                    sim_account.process_win(event_id, _f(sig.get("profit"), 0.0), panel=panel)
                                elif action == "LOSS":
                                    sim_account.process_loss(event_id, _f(sig.get("stake"), 0.0), panel=panel)
                                payload["sim_account"] = sim_account.to_dict()
                            seq = _next_sse_seq()
                            payload["sse_seq"] = seq
                            payload["sse_event_id"] = str(seq)
                            payload["sse_resync"] = bool(needs_resync)
                            last_push_key = push_key
                            last_emit_mono = now
                            with _SSE_LOCK:
                                _SSE_METRICS["events_emitted"] += 1
                                if needs_resync:
                                    _SSE_METRICS["resyncs_emitted"] += 1
                                if changed:
                                    _SSE_METRICS["last_change_ts"] = time.time()
                            needs_resync = False
                            yield f"id: {seq}\ndata: {json.dumps(payload)}\n\n"
                        else:
                            with _SSE_LOCK:
                                _SSE_METRICS["keepalives_emitted"] += 1
                            yield ": keepalive\n\n"
                    except Exception as e:
                        err_seq = _next_sse_seq()
                        with _SSE_LOCK:
                            _SSE_METRICS["exceptions"] += 1
                            _SSE_METRICS["last_error"] = f"{type(e).__name__}: {e}"[:240]
                        yield f"id: {err_seq}\nevent: error\ndata: {json.dumps({'ok': False, 'error': str(e), 'sse_seq': err_seq})}\n\n"
                    finally:
                        loop_ms = round(max(0.0, (time.monotonic() - loop_t0) * 1000.0), 3)
                        with _SSE_LOCK:
                            _SSE_METRICS["last_loop_ms"] = loop_ms
                            if loop_ms > _SSE_METRICS["max_loop_ms"]:
                                _SSE_METRICS["max_loop_ms"] = loop_ms
                    poll_sleep = recommended_poll_interval("cockpit", 0.35, 1.0, 2.0)
                    time.sleep(poll_sleep)
            finally:
                with _SSE_LOCK:
                    _SSE_METRICS["active_clients"] = max(0, int(_SSE_METRICS["active_clients"]) - 1)
                    _SSE_METRICS["total_disconnects"] += 1

        return Response(
            stream_with_context(generate()),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    @app.get("/api/security/summary")
    def security_summary():
        identity = current_user() or {}
        return jsonify({"user": identity, "permissions": sorted(ROLE_PERMISSIONS.get(identity.get("role"), set())), "active_accounts": user_count(), "local_only": True})

    @app.get("/api/security/users")
    @app.get("/api/security/audit")
    @allowed_roles("ceo")
    def security_admin_data():
        if request.path.endswith("/users"):
            return jsonify({"users": list_users()})
        return jsonify({"events": audit_records(request.args.get("limit", 100))})

    @app.post("/api/security/users")
    @allowed_roles("ceo")
    def security_create_user():
        payload = request.get_json(silent=True) or {}
        username, password, role = (str(payload.get(k, "")).strip() for k in ("username", "password", "role"))
        identity = current_user() or {}
        if username.casefold() == str(identity.get("username", "")).casefold() and role != "ceo":
            return jsonify({"error": "The active CEO cannot demote their own account."}), 400
        try:
            provision_user(username, password, role)
        except (ValueError, OSError) as exc:
            return jsonify({"error": str(exc)}), 400
        audit_event(identity.get("username"), identity.get("role"), "account_created", {"username": username, "role": role})
        return jsonify({"created": True}), 201

    @app.post("/api/security/users/<username>/disable")
    @allowed_roles("ceo")
    def security_disable_user(username: str):
        identity = current_user() or {}
        if username.casefold() == str(identity.get("username", "")).casefold():
            return jsonify({"error": "You cannot disable your own account."}), 400
        try:
            deactivate_user(username)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"disabled": True})

    @app.route("/api/admin/settings", methods=["GET", "PUT"])
    @allowed_roles("ceo", "supervisor")
    def admin_settings():
        cfg = config_path()
        env_file = Path(_SCRIPT_DIR) / ".env"
        if request.method == "GET":
            raw_env = env_file.read_text(encoding="utf-8") if env_file.is_file() else ""
            masked_lines = []
            secret_markers = ("TOKEN", "PASSWORD", "PASS", "SECRET", "KEY", "COOKIE", "CREDENTIAL", "AUTH")
            for raw_line in raw_env.splitlines():
                stripped = raw_line.strip()
                if stripped and not stripped.startswith("#") and "=" in stripped:
                    k, v = raw_line.split("=", 1)
                    ku = k.strip().upper()
                    if any(marker in ku for marker in secret_markers) and v.strip().strip('"').strip("'"):
                        masked_lines.append(f'{k.strip()}="***REDACTED***"')
                        continue
                masked_lines.append(raw_line)
            return jsonify({
                "config_text": cfg.read_text(encoding="utf-8") if cfg.is_file() else "",
                "env_text": "\n".join(masked_lines),
            })
        payload = request.get_json(silent=True) or {}
        updates = ((cfg, payload.get("config_text")), (env_file, payload.get("env_text")))
        if any(not isinstance(content, str) or len(content.encode("utf-8")) > 1024 * 1024 for _, content in updates):
            return jsonify({"error": "Settings must be text no larger than 1 MiB."}), 400
        try:
            import yaml
            parsed_config = yaml.safe_load(payload["config_text"])
            if not isinstance(parsed_config, dict):
                raise ValueError("Configuration root must be a YAML mapping.")
        except Exception as exc:
            return jsonify({"error": f"Configuration was not saved: invalid YAML ({exc})."}), 400
        allowed_env = {
            "GEMINI_API_KEY", "APP_URL", "F35_DASH_PORT", "F35_DASH_HOST", "F35_DASH_USER", "F35_DASH_PASS", "F35_VITE_PORT",
            "F35_PROJECT_ROOT", "F35_CONFIG_FILE",
            "F35_DATA_DIR", "F35_DB_PATH", "F35_STATUS_DIR", "F35_STATUS_PATH",
            "F35_SIGNAL_PATH", "F35_ROUNDS_FILE", "AVIATOR_JSONL_PATH",
            "F35_MANUAL_JSONL_PATH", "F35_ALLOW_TEST_ROUND_INGEST",
            "F35_TAIL_LOCK_FILE", "CHARTPRO_PORT", "F35_CHART_LIVE_PORT",
            "AVIATOR_REFRESH_MS", "AVIATOR_HEAVY_REFRESH_MS", "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID", "TELEGRAM_ENABLED", "COCKPIT_NET_PROBE",
            "F35_LIVE_DASH_REFRESH_MS",
        }
        seen_env: set[str] = set()
        for line_number, raw_line in enumerate(payload["env_text"].splitlines(), 1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                return jsonify({"error": f".env line {line_number} must use KEY=VALUE format."}), 400
            key = line.split("=", 1)[0].strip()
            env_value = line.split("=", 1)[1].strip().strip('"').strip("'")
            if not key.replace("_", "").isalnum() or key[0].isdigit():
                return jsonify({"error": f".env line {line_number} has an invalid variable name."}), 400
            if key.upper() not in allowed_env:
                return jsonify({"error": f"{key} is not an approved Cockpit setting."}), 400
            if key.upper() == "F35_DASH_HOST" and env_value not in ("127.0.0.1", "localhost"):
                return jsonify({"error": "F35_DASH_HOST must remain localhost or 127.0.0.1."}), 400
            if key.upper() == "F35_PROJECT_ROOT" and env_value:
                if Path(env_value).expanduser().resolve() != Path(_SCRIPT_DIR).resolve():
                    return jsonify({"error": "F35_PROJECT_ROOT must stay on this project folder."}), 400
            if key.upper() == "F35_CONFIG_FILE" and env_value:
                try:
                    Path(env_value).expanduser().resolve().relative_to(Path(_SCRIPT_DIR).resolve())
                except ValueError:
                    return jsonify({"error": "F35_CONFIG_FILE must point inside the project folder."}), 400
            if key.upper() in seen_env:
                return jsonify({"error": f".env variable {key} appears more than once."}), 400
            seen_env.add(key.upper())
        existing_env: dict[str, str] = {}
        if env_file.is_file():
            for existing_line in env_file.read_text(encoding="utf-8").splitlines():
                s = existing_line.strip()
                if s and not s.startswith("#") and "=" in s:
                    ek, ev = existing_line.split("=", 1)
                    existing_env[ek.strip().upper()] = ev
        restored_env_lines: list[str] = []
        for raw_line in payload["env_text"].splitlines():
            s = raw_line.strip()
            if s and not s.startswith("#") and "=" in s:
                ek, ev = raw_line.split("=", 1)
                if ev.strip().strip('"').strip("'") == "***REDACTED***" and ek.strip().upper() in existing_env:
                    restored_env_lines.append(f"{ek.strip()}={existing_env[ek.strip().upper()]}")
                    continue
            restored_env_lines.append(raw_line)
        final_env_text = "\n".join(restored_env_lines)
        updates = ((cfg, payload.get("config_text")), (env_file, final_env_text))
        try:
            if cfg.is_symlink() or env_file.is_symlink():
                return jsonify({"error": "Refusing to replace settings files that are symbolic links."}), 400
            backups = Path(_SCRIPT_DIR) / ".security" / "settings-backup"
            backups.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            staged = []
            for target, content in updates:
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_file():
                    import shutil
                    shutil.copy2(target, backups / f"{stamp}-{target.name}.bak")
                temporary = target.with_name(target.name + f".{stamp}.pending")
                temporary.write_text(content, encoding="utf-8", newline="\n")
                staged.append((target, temporary))
            for target, temporary in staged:
                os.replace(temporary, target)
        except OSError:
            return jsonify({"error": "Settings could not be saved. Check project folder permissions."}), 500
        identity = current_user() or {}
        audit_event(identity.get("username"), identity.get("role"), "settings_updated", {"files": [cfg.name, ".env"]})
        return jsonify({"saved": True, "restart_required": True})

    return app


if __name__ == "__main__":
    host = loopback_host(os.getenv("F35_DASH_HOST", "127.0.0.1"))
    print("=" * 68)
    print("  F-35 TACTICAL COCKPIT DASHBOARD SERVER (UNIFIED PRODUCTION-GRADE)")
    print("  Tagline: 'WE LOCK. WE STRIKE. IT NEVER ESCAPES.'")
    print("  Auth: local accounts and roles are enforced across all dashboards")
    print(f"  Project this dashboard on your big screen: http://{host}:{PORT}")
    print("=" * 68)
    if _db_manager is not None:
        try:
            _db_manager.init_db()
        except Exception as exc:
            print(f"[DB] Warning: schema initialization failed during startup: {exc}", file=sys.stderr)
    app = create_app()
    if app:
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise RuntimeError("The desktop cockpit only supports loopback binding; do not expose it to a network.")
        app.run(host=host, port=PORT, threaded=True, use_reloader=False)
