# -*- coding: utf-8 -*-
"""
round_event_processor.py — Transactional Round-Event Lifecycle & Checkpointing (P0)

Fixes premature processed-event marking:
  RECEIVED -> VALIDATED -> PROCESSING -> PROCESSED
With explicit outcomes:
  QUARANTINED, FAILED_RETRYABLE, FAILED_TERMINAL, REPLAYED

The durable watermark/checkpoint ONLY advances after processing succeeds.
Failed retryable events remain eligible for replay and are never silently
dropped as duplicates.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple


class RoundEventStatus(str, Enum):
    RECEIVED = "RECEIVED"
    VALIDATED = "VALIDATED"
    PROCESSING = "PROCESSING"
    PROCESSED = "PROCESSED"
    QUARANTINED = "QUARANTINED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    FAILED_TERMINAL = "FAILED_TERMINAL"
    REPLAYED = "REPLAYED"


@dataclass
class RoundEventRecord:
    event_id: str
    round_no: int
    crash_val: float
    timestamp: str = ""
    session_id: str = "default"
    status: RoundEventStatus = RoundEventStatus.RECEIVED
    attempts: int = 0
    gap_missed: int = 0
    is_replay: bool = False
    error: str = ""
    fingerprint: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d


def build_event_id(
    round_no: int,
    crash_val: float,
    round_event_id: Optional[str] = None,
    round_timestamp: Optional[str] = None,
    session_id: str = "default",
) -> str:
    """Build a deterministic, stable event ID for round deduplication."""
    explicit = str(round_event_id or "").strip()
    if explicit:
        return explicit
    ts = str(round_timestamp or "").strip()
    if ts:
        return f"{session_id}|{int(round_no)}|{ts}|{float(crash_val):.6f}"
    return f"{session_id}|{int(round_no)}|{float(crash_val):.6f}"


def compute_fingerprint(round_no: int, crash_val: float, timestamp: str = "") -> str:
    raw = f"{int(round_no)}|{float(crash_val):.6f}|{str(timestamp or '').strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class RoundEventProcessor:
    """
    Durable, thread-safe round-event state tracker with post-commit checkpointing.
    """

    def __init__(
        self,
        *,
        state_path: Optional[str] = None,
        max_records: int = 20000,
        max_retry_attempts: int = 3,
        gap_session_break_threshold: int = 50,
    ):
        self.state_path = state_path
        self.max_records = max(100, int(max_records))
        self.max_retry_attempts = max(1, int(max_retry_attempts))
        self.gap_session_break_threshold = max(2, int(gap_session_break_threshold))
        self._lock = threading.RLock()
        self._events: Dict[str, RoundEventRecord] = {}
        self.last_committed_round_no: Optional[int] = None
        self.last_committed_event_id: Optional[str] = None
        self.total_processed: int = 0
        self.total_duplicates: int = 0
        self.total_quarantined: int = 0
        self.total_gaps: int = 0
        self.total_missed_rounds: int = 0
        self.session_boundaries: List[int] = []
        if self.state_path and os.path.exists(self.state_path):
            self._load()

    def begin(
        self,
        round_no: int,
        crash_val: float,
        *,
        round_event_id: Optional[str] = None,
        round_timestamp: Optional[str] = None,
        session_id: str = "default",
    ) -> Tuple[bool, RoundEventRecord, str]:
        """
        Validate and admit a round event for processing.

        Returns (should_process, record, reason).
        Does NOT advance last_committed_round_no or mark PROCESSED.
        """
        with self._lock:
            now = time.time()
            # Validation gate
            try:
                rno = int(round_no)
                cval = float(crash_val)
            except (TypeError, ValueError):
                bad_id = build_event_id(0, 0.0, round_event_id, round_timestamp, session_id)
                rec = RoundEventRecord(
                    event_id=bad_id, round_no=0, crash_val=0.0,
                    timestamp=str(round_timestamp or ""), session_id=session_id,
                    status=RoundEventStatus.QUARANTINED, error="NON_NUMERIC_FIELDS",
                    created_at=now, updated_at=now,
                )
                self._record_quarantine(rec)
                return False, rec, "QUARANTINED_NON_NUMERIC"

            if rno < 0 or not math.isfinite(cval) or cval < 1.0:
                bad_id = build_event_id(rno, cval if math.isfinite(cval) else 0.0, round_event_id, round_timestamp, session_id)
                rec = RoundEventRecord(
                    event_id=bad_id, round_no=rno,
                    crash_val=cval if math.isfinite(cval) else 0.0,
                    timestamp=str(round_timestamp or ""), session_id=session_id,
                    status=RoundEventStatus.QUARANTINED,
                    error=f"INVALID_RANGE(round={rno},crash={cval})",
                    created_at=now, updated_at=now,
                )
                self._record_quarantine(rec)
                return False, rec, "QUARANTINED_INVALID_RANGE"

            ts = str(round_timestamp or "").strip()
            event_id = build_event_id(rno, cval, round_event_id, ts, session_id)
            fp = compute_fingerprint(rno, cval, ts)

            existing = self._events.get(event_id)
            if existing is not None:
                # Conflicting duplicate: same event_id, different round payload
                if existing.fingerprint and existing.fingerprint != fp:
                    existing.status = RoundEventStatus.QUARANTINED
                    existing.error = f"CONFLICTING_DUPLICATE(old_fp={existing.fingerprint},new_fp={fp})"
                    existing.updated_at = now
                    self.total_quarantined += 1
                    self._save()
                    return False, existing, "QUARANTINED_CONFLICTING_DUPLICATE"

                if existing.status in (RoundEventStatus.PROCESSED, RoundEventStatus.REPLAYED):
                    self.total_duplicates += 1
                    return False, existing, "DUPLICATE_ALREADY_PROCESSED"

                if existing.status == RoundEventStatus.FAILED_TERMINAL:
                    return False, existing, "FAILED_TERMINAL"

                if existing.status == RoundEventStatus.FAILED_RETRYABLE:
                    if existing.attempts >= self.max_retry_attempts:
                        existing.status = RoundEventStatus.FAILED_TERMINAL
                        existing.updated_at = now
                        self._save()
                        return False, existing, "MAX_RETRIES_EXCEEDED"
                    existing.is_replay = True
                    existing.attempts += 1
                    existing.status = RoundEventStatus.PROCESSING
                    existing.updated_at = now
                    self._save()
                    return True, existing, "REPLAY_ADMITTED"

                if existing.status == RoundEventStatus.PROCESSING:
                    return False, existing, "ALREADY_IN_FLIGHT"

            # Check gap / session boundary against LAST COMMITTED round
            gap_missed = 0
            if self.last_committed_round_no is not None:
                if rno > self.last_committed_round_no + 1:
                    gap_missed = rno - self.last_committed_round_no - 1
                    self.total_gaps += 1
                    self.total_missed_rounds += gap_missed
                    if gap_missed >= self.gap_session_break_threshold:
                        self.session_boundaries.append(rno)
                elif rno <= self.last_committed_round_no and not round_event_id and not ts:
                    dup_rec = RoundEventRecord(
                        event_id=event_id, round_no=rno, crash_val=cval,
                        timestamp=ts, session_id=session_id,
                        status=RoundEventStatus.PROCESSED, fingerprint=fp,
                        created_at=now, updated_at=now,
                    )
                    self.total_duplicates += 1
                    return False, dup_rec, "DUPLICATE_ROUND_BELOW_WATERMARK"

            rec = RoundEventRecord(
                event_id=event_id,
                round_no=rno,
                crash_val=cval,
                timestamp=ts,
                session_id=session_id,
                status=RoundEventStatus.PROCESSING,
                attempts=1,
                gap_missed=gap_missed,
                fingerprint=fp,
                created_at=now,
                updated_at=now,
            )
            self._events[event_id] = rec
            self._trim()
            self._save()
            return True, rec, "ADMITTED"

    def commit(self, event_id: str) -> Optional[RoundEventRecord]:
        """Mark an in-flight event PROCESSED (or REPLAYED) and advance durable watermark."""
        with self._lock:
            rec = self._events.get(event_id)
            if rec is None:
                return None
            rec.status = RoundEventStatus.REPLAYED if rec.is_replay else RoundEventStatus.PROCESSED
            rec.error = ""
            rec.updated_at = time.time()
            if self.last_committed_round_no is None or rec.round_no >= self.last_committed_round_no:
                self.last_committed_round_no = rec.round_no
            self.last_committed_event_id = rec.event_id
            self.total_processed += 1
            self._save()
            return rec

    def fail(self, event_id: str, error: str, *, terminal: bool = False) -> Optional[RoundEventRecord]:
        """
        Mark an in-flight event failed WITHOUT advancing the watermark.
        Retryable failures stay eligible for replay until max_retry_attempts.
        """
        with self._lock:
            rec = self._events.get(event_id)
            if rec is None:
                return None
            if terminal or rec.attempts >= self.max_retry_attempts:
                rec.status = RoundEventStatus.FAILED_TERMINAL
            else:
                rec.status = RoundEventStatus.FAILED_RETRYABLE
            rec.error = str(error or "")[:500]
            rec.updated_at = time.time()
            self._save()
            return rec

    def process(
        self,
        round_no: int,
        crash_val: float,
        handler: Callable[[RoundEventRecord], Any],
        *,
        round_event_id: Optional[str] = None,
        round_timestamp: Optional[str] = None,
        session_id: str = "default",
    ) -> Tuple[bool, RoundEventRecord, str]:
        """Convenience wrapper ensuring watermark only advances on handler success."""
        ok, rec, reason = self.begin(
            round_no, crash_val,
            round_event_id=round_event_id,
            round_timestamp=round_timestamp,
            session_id=session_id,
        )
        if not ok:
            return False, rec, reason
        try:
            handler(rec)
        except Exception as exc:
            self.fail(rec.event_id, repr(exc))
            raise
        self.commit(rec.event_id)
        return True, rec, rec.status.value

    def get_retryable(self) -> List[RoundEventRecord]:
        with self._lock:
            return [
                r for r in self._events.values()
                if r.status == RoundEventStatus.FAILED_RETRYABLE
            ]

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            counts: Dict[str, int] = {}
            for r in self._events.values():
                counts[r.status.value] = counts.get(r.status.value, 0) + 1
            return {
                "last_committed_round_no": self.last_committed_round_no,
                "last_committed_event_id": self.last_committed_event_id,
                "total_processed": self.total_processed,
                "total_duplicates": self.total_duplicates,
                "total_quarantined": self.total_quarantined,
                "total_gaps": self.total_gaps,
                "total_missed_rounds": self.total_missed_rounds,
                "session_boundaries": list(self.session_boundaries[-10:]),
                "status_counts": counts,
            }

    def _record_quarantine(self, rec: RoundEventRecord) -> None:
        self._events[rec.event_id] = rec
        self.total_quarantined += 1
        self._trim()
        self._save()

    def _trim(self) -> None:
        while len(self._events) > self.max_records:
            oldest = next(iter(self._events))
            self._events.pop(oldest, None)

    def _save(self) -> None:
        if not self.state_path:
            return
        payload = {
            "last_committed_round_no": self.last_committed_round_no,
            "last_committed_event_id": self.last_committed_event_id,
            "total_processed": self.total_processed,
            "total_duplicates": self.total_duplicates,
            "total_quarantined": self.total_quarantined,
            "total_gaps": self.total_gaps,
            "total_missed_rounds": self.total_missed_rounds,
            "session_boundaries": self.session_boundaries[-50:],
            "events": [r.to_dict() for r in list(self._events.values())[-2000:]],
        }
        tmp = f"{self.state_path}.tmp"
        parent = os.path.dirname(os.path.abspath(self.state_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, self.state_path)

    def _load(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return
        self.last_committed_round_no = data.get("last_committed_round_no")
        self.last_committed_event_id = data.get("last_committed_event_id")
        self.total_processed = int(data.get("total_processed", 0) or 0)
        self.total_duplicates = int(data.get("total_duplicates", 0) or 0)
        self.total_quarantined = int(data.get("total_quarantined", 0) or 0)
        self.total_gaps = int(data.get("total_gaps", 0) or 0)
        self.total_missed_rounds = int(data.get("total_missed_rounds", 0) or 0)
        self.session_boundaries = list(data.get("session_boundaries", []))
        for item in data.get("events", []):
            try:
                rec = RoundEventRecord(
                    event_id=str(item["event_id"]),
                    round_no=int(item["round_no"]),
                    crash_val=float(item["crash_val"]),
                    timestamp=str(item.get("timestamp", "")),
                    session_id=str(item.get("session_id", "default")),
                    status=RoundEventStatus(item.get("status", "PROCESSED")),
                    attempts=int(item.get("attempts", 0)),
                    gap_missed=int(item.get("gap_missed", 0)),
                    is_replay=bool(item.get("is_replay", False)),
                    error=str(item.get("error", "")),
                    fingerprint=str(item.get("fingerprint", "")),
                    created_at=float(item.get("created_at", time.time())),
                    updated_at=float(item.get("updated_at", time.time())),
                )
                if rec.status == RoundEventStatus.PROCESSING:
                    rec.status = RoundEventStatus.FAILED_RETRYABLE
                    rec.error = "RESTART_RECOVERY_IN_FLIGHT"
                self._events[rec.event_id] = rec
            except Exception:
                continue
