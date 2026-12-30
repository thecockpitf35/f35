# -*- coding: utf-8 -*-
"""
Session Telemetry & Anomaly Recorder (Phase 0).

Records per-session HTTP anomalies (4xx/5xx), challenge detections, and graded
recovery events into a size-bounded JSONL file with strict URL redaction so
query-string tokens and fragments are never persisted to disk.
"""
from __future__ import annotations

import json
import os
import threading
from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, Optional
from urllib.parse import urlsplit, urlunsplit


def redact_url(url: object) -> str:
    """Strip query strings and fragments before persisting or logging URLs."""
    text = str(url or "")
    if not text:
        return "unknown"
    try:
        parts = urlsplit(text)
        if parts.scheme and parts.netloc:
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except Exception:
        pass
    return text.split("?", 1)[0].split("#", 1)[0]


class SessionTelemetry:
    """Records per-session HTTP anomalies, challenges, and recovery events."""

    def __init__(
        self,
        path: str = "round_data/session_telemetry.jsonl",
        max_bytes: int = 10_000_000,
        backup_count: int = 3,
    ) -> None:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.path = path
        self.max_bytes = max(64_000, int(max_bytes))
        self.backup_count = max(1, int(backup_count))
        self.session_id: Optional[str] = None
        self.counters: Dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def start_session(self, session_id: str, meta: Optional[dict] = None) -> None:
        with self._lock:
            self.session_id = str(session_id)
            self.counters = defaultdict(int)
        payload = {"meta": meta} if isinstance(meta, dict) and meta else {}
        self._emit("session_start", payload)

    def _rotate_if_needed_unlocked(self) -> None:
        try:
            if not os.path.exists(self.path):
                return
            if os.path.getsize(self.path) < self.max_bytes:
                return
            for idx in range(self.backup_count, 0, -1):
                src = self.path if idx == 1 else f"{self.path}.{idx - 1}"
                dst = f"{self.path}.{idx}"
                if os.path.exists(src):
                    os.replace(src, dst)
        except OSError:
            pass

    def _emit(self, event: str, payload: dict) -> None:
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "session_id": self.session_id,
            "event": event,
            **payload,
        }
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self._lock:
            try:
                self._rotate_if_needed_unlocked()
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line)
            except OSError:
                pass

    def record_response(self, status: int, url: object, resource_type: str = "") -> None:
        """Record only HTTP error responses (status >= 400 or status == 0)."""
        code = int(status or 0)
        if 200 <= code < 400:
            return
        safe_url = redact_url(url)
        with self._lock:
            self.counters[f"http_{code}"] += 1
        self._emit(
            "http_anomaly",
            {
                "status": code,
                "url": safe_url,
                "resource_type": str(resource_type or ""),
            },
        )

    def record_challenge(self, kind: str, detail: str = "") -> None:
        with self._lock:
            self.counters["challenge"] += 1
        payload = {"kind": str(kind or "unknown")}
        if detail:
            payload["detail"] = str(detail)[:240]
        self._emit("challenge", payload)

    def record_recovery(self, level: int, reason: str) -> None:
        lvl = int(level)
        with self._lock:
            self.counters[f"recovery_L{lvl}"] += 1
        self._emit("recovery", {"level": lvl, "reason": str(reason or "")[:300]})

    def record_event(self, event: str, payload: Optional[dict] = None) -> None:
        self._emit(str(event or "event"), dict(payload or {}))

    def get_counter(self, key: str) -> int:
        with self._lock:
            return int(self.counters.get(key, 0))

    def reset_counter(self, key: str) -> None:
        with self._lock:
            self.counters[key] = 0

    def total_http_anomalies(self) -> int:
        with self._lock:
            return sum(v for k, v in self.counters.items() if k.startswith("http_"))

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            return dict(self.counters)
