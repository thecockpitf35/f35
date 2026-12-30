# -*- coding: utf-8 -*-
"""
Session Lifecycle & Profile Rotation Manager (Phases 1 & 5).

Tracks explicit session identity (session_id, start timestamp, fingerprint,
TTL, round cap, HTTP anomaly cap), rotates browser profiles safely by keeping
a backup copy (instead of blind deletion), persists the active session marker
and fingerprint across L1/L2 recoveries, and enforces cross-session
anti-correlation checks.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger("SessionManager")


@dataclass
class SessionState:
    session_id: str
    started_at: datetime
    fingerprint: dict = field(default_factory=dict)
    ttl_hours: float = 8.0
    max_rounds: int = 1500
    max_http_anomalies: int = 20
    rounds_at_start: int = 0

    def age_hours(self, now: Optional[datetime] = None) -> float:
        ref = now if now is not None else datetime.now(timezone.utc)
        started = self.started_at if self.started_at.tzinfo else self.started_at.replace(tzinfo=timezone.utc)
        return max(0.0, (ref - started).total_seconds() / 3600.0)

    def expired(
        self,
        rounds_seen: int,
        anomaly_count: int,
        now: Optional[datetime] = None,
    ) -> Optional[str]:
        age = self.age_hours(now=now)
        if self.ttl_hours > 0 and age >= self.ttl_hours:
            return f"ttl_exceeded({age:.1f}h>={self.ttl_hours:.1f}h)"
        session_rounds = max(0, int(rounds_seen) - int(self.rounds_at_start))
        if self.max_rounds > 0 and session_rounds >= self.max_rounds:
            return f"max_rounds({session_rounds}>={self.max_rounds})"
        if self.max_http_anomalies > 0 and int(anomaly_count) >= self.max_http_anomalies:
            return f"http_anomalies({int(anomaly_count)}>={self.max_http_anomalies})"
        return None


class SessionManager:
    """Owns the browser profile directory lifecycle and active session identity."""

    def __init__(
        self,
        profile_dir: str,
        ttl_hours: float = 8.0,
        max_rounds: int = 1500,
        max_http_anomalies: int = 20,
        marker_dir: Optional[str] = None,
    ) -> None:
        self.profile_dir = str(profile_dir)
        self.ttl_hours = float(ttl_hours)
        self.max_rounds = int(max_rounds)
        self.max_http_anomalies = int(max_http_anomalies)
        base_dir = Path(marker_dir) if marker_dir else Path(self.profile_dir).resolve().parent
        self.marker_path = base_dir / "session_started.txt"
        self.fingerprint_path = base_dir / "session_fingerprint.json"
        self.state: Optional[SessionState] = None

    def new_session(
        self,
        fingerprint: dict,
        rounds_at_start: int = 0,
        persist_marker: bool = True,
    ) -> SessionState:
        now = datetime.now(timezone.utc)
        self.state = SessionState(
            session_id=f"s_{int(time.time())}_{os.getpid()}",
            started_at=now,
            fingerprint=dict(fingerprint or {}),
            ttl_hours=self.ttl_hours,
            max_rounds=self.max_rounds,
            max_http_anomalies=self.max_http_anomalies,
            rounds_at_start=int(rounds_at_start or 0),
        )
        if persist_marker:
            self._touch_marker()
        self.save_fingerprint(self.state.fingerprint)
        return self.state

    def _touch_marker(self) -> None:
        try:
            self.marker_path.parent.mkdir(parents=True, exist_ok=True)
            self.marker_path.write_text(
                datetime.now(timezone.utc).isoformat(timespec="seconds") + "\n",
                encoding="utf-8",
            )
        except OSError as e:
            logger.debug("Could not touch session marker %s: %s", self.marker_path, e)

    def marker_age_hours(self) -> float:
        try:
            if not self.marker_path.exists():
                self._touch_marker()
                return 0.0
            return max(0.0, (time.time() - self.marker_path.stat().st_mtime) / 3600.0)
        except OSError:
            return 0.0

    def reset_due(
        self,
        *,
        can_auto_login: bool,
        failed_starts: int = 0,
        min_early_reset_hours: float = 6.0,
    ) -> bool:
        """Return True when a profile rotation is due and safe to re-authenticate."""
        if self.ttl_hours <= 0 or not can_auto_login:
            return False
        age = self.marker_age_hours()
        if age >= self.ttl_hours:
            return True
        return int(failed_starts) >= 3 and age >= float(min_early_reset_hours)

    def save_fingerprint(self, fp: dict) -> None:
        try:
            self.fingerprint_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.fingerprint_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(fp or {}, indent=2), encoding="utf-8")
            os.replace(tmp, self.fingerprint_path)
        except OSError as e:
            logger.debug("Could not persist session fingerprint: %s", e)

    def load_fingerprint(self) -> Optional[dict]:
        try:
            if not self.fingerprint_path.exists():
                return None
            data = json.loads(self.fingerprint_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("user_agent") and data.get("viewport"):
                return data
        except Exception:
            pass
        return None

    def rotate_profile(self, keep_backup: bool = True) -> bool:
        """
        Safely move the active browser profile aside (preserving one backup in
        `<profile_dir>_backup` by default) so the next login starts clean without
        permanently losing the last working manual session.
        """
        backup = self.profile_dir + "_backup"
        try:
            if os.path.exists(self.profile_dir):
                if keep_backup:
                    if os.path.exists(backup):
                        shutil.rmtree(backup, ignore_errors=True)
                    os.replace(self.profile_dir, backup)
                else:
                    shutil.rmtree(self.profile_dir, ignore_errors=True)
            os.makedirs(self.profile_dir, exist_ok=True)
            self._touch_marker()
            logger.warning(
                "Session reset: old profile rotated to %s; starting fresh profile.",
                backup if keep_backup else "(removed)",
            )
            return True
        except OSError as e:
            logger.error("Session reset skipped, profile is in use: %s", e)
            return False

    @staticmethod
    def should_rotate(last_fingerprint: Optional[dict], new_fingerprint: dict) -> bool:
        """
        Reject a candidate fingerprint if it shares too many identity fields with
        the previous session (anti-correlation across consecutive sessions).
        Requires at least 2 of 5 core identity dimensions to differ.
        """
        if not last_fingerprint:
            return True
        keys = ("user_agent", "platform", "locale", "webgl_vendor", "viewport")
        same_fields = sum(
            1 for k in keys if last_fingerprint.get(k) == new_fingerprint.get(k)
        )
        return same_fields <= 3
