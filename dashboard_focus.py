"""Lightweight cross-dashboard focus coordinator for local Cockpit services.

Tracks which local dashboard (``cockpit`` on 5000, ``live`` on 8050, or
``agm`` on 8051) the observer is actively reading so background services can
yield CPU, RAM, and disk polling while keeping fresh catch-up instant on focus.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from runtime_paths import PROJECT_ROOT

ACTIVE_VIEW_TTL_SEC = float(os.environ.get("F35_ACTIVE_VIEW_TTL_SEC", "6.0"))
WRITE_COALESCE_SEC = float(os.environ.get("F35_FOCUS_WRITE_COALESCE_SEC", "1.25"))
STATE_DIR = PROJECT_ROOT / ".security"
STATE_PATH = STATE_DIR / "active_view.json"

_lock = threading.Lock()
_last_write_monotonic = 0.0
_last_written_payload: dict[str, Any] = {}
_cache_read_monotonic = 0.0
_cached_state: dict[str, Any] = {}


def _read_state_unlocked() -> dict[str, Any]:
    global _cache_read_monotonic, _cached_state
    now_mono = time.monotonic()
    if now_mono - _cache_read_monotonic < 0.75:
        return _cached_state
    _cache_read_monotonic = now_mono
    try:
        raw = STATE_PATH.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            _cached_state = data
            return data
    except Exception:
        pass
    return _cached_state


def _write_state_unlocked(payload: dict[str, Any]) -> None:
    global _last_write_monotonic, _last_written_payload, _cache_read_monotonic, _cached_state
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = STATE_PATH.with_name(f"{STATE_PATH.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp_path, STATE_PATH)
        _last_write_monotonic = time.monotonic()
        _last_written_payload = dict(payload)
        _cached_state = dict(payload)
        _cache_read_monotonic = _last_write_monotonic
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass


def mark_active(service: str, *, visible: bool = True, focused: bool = True, force: bool = False) -> dict[str, Any]:
    """Record heartbeat for a dashboard service with coalesced atomic writes."""
    svc = str(service or "").strip().lower()
    if not svc:
        return {}
    now_epoch = time.time()
    now_mono = time.monotonic()
    with _lock:
        current = dict(_read_state_unlocked())
        services = dict(current.get("services") or {})
        prev_entry = services.get(svc) if isinstance(services.get(svc), dict) else {}
        was_focused = bool(prev_entry.get("focused"))
        was_visible = bool(prev_entry.get("visible"))
        state_changed = (was_focused != bool(focused)) or (was_visible != bool(visible)) or (
            focused and current.get("primary") != svc
        )
        if not force and not state_changed and (now_mono - _last_write_monotonic) < WRITE_COALESCE_SEC:
            return _last_written_payload or current

        # Prune stale entries older than 5 minutes so the file stays tiny.
        cutoff = now_epoch - 300.0
        pruned: dict[str, dict[str, Any]] = {}
        for key, item in services.items():
            if isinstance(item, dict) and float(item.get("ts") or 0.0) >= cutoff:
                pruned[key] = item

        pruned[svc] = {
            "ts": round(now_epoch, 3),
            "visible": bool(visible),
            "focused": bool(focused),
        }

        primary = current.get("primary")
        if visible and focused:
            primary = svc
        elif not visible and primary == svc:
            primary = None
            best_ts = -1.0
            for key, item in pruned.items():
                if item.get("visible") and float(item.get("ts") or 0.0) >= best_ts:
                    best_ts = float(item.get("ts") or 0.0)
                    primary = key

        payload = {
            "primary": primary,
            "updated_at": round(now_epoch, 3),
            "services": pruned,
        }
        _write_state_unlocked(payload)
        return payload


def recommended_poll_interval(
    service: str,
    active_interval_sec: float,
    unfocused_interval_sec: float,
    hidden_interval_sec: float,
    *,
    ttl_sec: float = ACTIVE_VIEW_TTL_SEC,
) -> float:
    """Return adaptive poll interval giving the focused dashboard priority.

    - If this service is currently focused and visible: ``active_interval_sec``.
    - If no dashboard has reported a heartbeat yet (e.g. cold boot): ``active_interval_sec``.
    - If another dashboard is actively focused and this one is only visible or stale:
      ``unfocused_interval_sec`` (gentle backoff so side-by-side windows stay usable).
    - If this dashboard is explicitly hidden (or stale while another is active):
      ``hidden_interval_sec``.
    """
    svc = str(service or "").strip().lower()
    now_epoch = time.time()
    with _lock:
        data = _read_state_unlocked()
    services = data.get("services") if isinstance(data.get("services"), dict) else {}
    if not services:
        return float(active_interval_sec)

    active_others = [
        (key, item)
        for key, item in services.items()
        if key != svc
        and isinstance(item, dict)
        and item.get("visible")
        and (now_epoch - float(item.get("ts") or 0.0)) <= ttl_sec
    ]
    self_entry = services.get(svc) if isinstance(services.get(svc), dict) else None
    if self_entry is None:
        return float(hidden_interval_sec) if active_others else float(active_interval_sec)

    self_age = now_epoch - float(self_entry.get("ts") or 0.0)
    self_visible = bool(self_entry.get("visible")) and self_age <= ttl_sec
    self_focused = bool(self_entry.get("focused")) and self_visible

    if self_focused:
        return float(active_interval_sec)
    if self_visible:
        if any(bool(item.get("focused")) for _, item in active_others):
            return float(unfocused_interval_sec)
        return float(active_interval_sec)
    # Hidden or heartbeat expired
    if active_others:
        return float(hidden_interval_sec)
    return float(unfocused_interval_sec)


def get_focus_snapshot() -> dict[str, Any]:
    with _lock:
        return dict(_read_state_unlocked())
