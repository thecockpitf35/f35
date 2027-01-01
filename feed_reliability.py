#!/usr/bin/env python3
"""
feed_reliability.py — High-frequency, fault-isolated ingestion & lazy history paging
for chartpro995.py.

Design guarantees:
  1. Separates I/O, parsing, deduplication, and ordering onto a dedicated background thread.
  2. Uses a bounded ring buffer + lazy backward byte-offset chunk index so full history
     (100,000+ rounds) is navigable without truncating at MAX_ROWS_IN_MEMORY or freezing UI.
  3. Fault isolation: exponential backoff with full jitter, stale-data detection,
     backpressure batch coalescing, and non-blocking immutable snapshot views for Dash.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

try:
    from zoneinfo import ZoneInfo
    _NAIROBI_TZ = ZoneInfo("Africa/Nairobi")
except Exception:
    _NAIROBI_TZ = timezone(timedelta(hours=3))

import numpy as np
import pandas as pd

try:
    from cockpit_config import DEFAULT_INVARIANTS as _CFG_INVARIANT
    DEFAULT_GAP_CENSOR_SEC: float = float(_CFG_INVARIANT.gap_censor_sec)
except ImportError:
    DEFAULT_GAP_CENSOR_SEC = 180.0


@dataclass(frozen=True)
class FeedHealth:
    state: str  # "ONLINE" | "BACKOFF" | "STALE" | "WAITING"
    total_indexed_rows: int
    loaded_rows: int
    version: int
    generation: int
    last_round_idx: int
    last_ingest_epoch: float
    last_data_age_sec: float
    consecutive_errors: int
    backoff_sec: float
    dedup_dropped: int
    reordered_count: int
    last_error: str = ""
    gap_breaks_in_window: int = 0
    vol_dropout_count: int = 0


class HistoryChunkIndex:
    """
    Maintains byte-offset checkpoints every `chunk_lines` lines in a JSONL file.
    Allows O(1) lazy loading of any historical slice [start_row : end_row] without
    holding the entire file in memory on startup.
    """

    def __init__(self, path: str, chunk_lines: int = 1000):
        self.path = path
        self.chunk_lines = max(100, int(chunk_lines))
        self.checkpoints: List[int] = [0]
        self.total_lines: int = 0
        self.indexed_bytes: int = 0
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self.checkpoints = [0]
            self.total_lines = 0
            self.indexed_bytes = 0

    def scan_incremental(self, max_scan_bytes: int = 8_000_000) -> Tuple[int, int]:
        """
        Scan newly appended bytes up to `max_scan_bytes` per tick (backpressure-safe)
        and update byte-offset checkpoints.
        Returns (new_lines_count, new_indexed_bytes).
        """
        if not os.path.exists(self.path):
            return 0, self.indexed_bytes

        with self._lock:
            try:
                file_size = os.path.getsize(self.path)
            except OSError:
                return 0, self.indexed_bytes

            if file_size < self.indexed_bytes:
                # Truncation / rotation detected
                self.checkpoints = [0]
                self.total_lines = 0
                self.indexed_bytes = 0

            if file_size == self.indexed_bytes:
                return 0, self.indexed_bytes

            added_lines = 0
            start_pos = self.indexed_bytes
            bytes_to_read = min(max_scan_bytes, file_size - start_pos)
            if bytes_to_read <= 0:
                return 0, self.indexed_bytes

            with open(self.path, "rb") as f:
                f.seek(start_pos)
                chunk = f.read(bytes_to_read)

            last_nl = chunk.rfind(b"\n")
            if last_nl == -1:
                return 0, self.indexed_bytes

            complete = chunk[: last_nl + 1]
            cursor = 0
            find_nl = complete.find
            chunk_lines = self.chunk_lines
            while True:
                nl = find_nl(b"\n", cursor)
                if nl == -1:
                    break
                line_end_offset = start_pos + nl + 1
                self.total_lines += 1
                added_lines += 1
                if self.total_lines % chunk_lines == 0:
                    self.checkpoints.append(line_end_offset)
                cursor = nl + 1

            self.indexed_bytes = start_pos + last_nl + 1
            return added_lines, self.indexed_bytes

    def scan_to_eof_fast(self, chunk_bytes: int = 8_000_000, max_total_bytes: int = 512_000_000) -> Tuple[int, int]:
        """
        Fast tail-first startup bootstrap: index byte checkpoints in bounded `chunk_bytes`
        reads right up to EOF (capped at `max_total_bytes` per call for safety) without
        JSON parsing so poll #1 jumps straight to the live tail without 2 MB catch-up churn.
        """
        total_added = 0
        scanned = 0
        while scanned < max_total_bytes:
            prev_pos = self.indexed_bytes
            added, new_pos = self.scan_incremental(max_scan_bytes=chunk_bytes)
            total_added += added
            if added == 0 or new_pos <= prev_pos:
                break
            scanned += (new_pos - prev_pos)
        return total_added, self.indexed_bytes

    def read_range(self, start_row: int, end_row: int) -> List[str]:
        """Read raw JSONL lines for global row indices [start_row, end_row)."""
        with self._lock:
            if start_row < 0:
                start_row = 0
            if end_row <= start_row or not os.path.exists(self.path):
                return []
            chunk_idx = min(start_row // self.chunk_lines, len(self.checkpoints) - 1)
            byte_offset = self.checkpoints[chunk_idx]
            cur_row = chunk_idx * self.chunk_lines

        lines: List[str] = []
        with open(self.path, "rb") as f:
            f.seek(byte_offset)
            while cur_row < end_row:
                raw = f.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    break
                if cur_row >= start_row:
                    lines.append(raw.decode("utf-8", errors="replace"))
                cur_row += 1
        return lines

    def read_range_indexed(self, start_row: int, end_row: int) -> List[Tuple[int, str]]:
        """Read (0-based line_idx, raw_line) pairs for [start_row, end_row)."""
        with self._lock:
            if start_row < 0:
                start_row = 0
            if end_row <= start_row or not os.path.exists(self.path):
                return []
            chunk_idx = min(start_row // self.chunk_lines, len(self.checkpoints) - 1)
            byte_offset = self.checkpoints[chunk_idx]
            cur_row = chunk_idx * self.chunk_lines

        pairs: List[Tuple[int, str]] = []
        with open(self.path, "rb") as f:
            f.seek(byte_offset)
            while cur_row < end_row:
                raw = f.readline()
                if not raw or not raw.endswith(b"\n"):
                    break
                if cur_row >= start_row:
                    pairs.append((cur_row, raw.decode("utf-8", errors="replace")))
                cur_row += 1
        return pairs


def local_tz_label() -> str:
    """Short local timezone abbreviation (e.g., 'EAT', 'UTC', 'PST')."""
    try:
        name = datetime.now().astimezone().tzname()
        if name:
            return str(name)
    except Exception:
        pass
    return "local"


def utc_naive_to_local(val: Any) -> Optional[datetime]:
    """
    Convert a UTC-naive datetime/Timestamp/ISO string (as stored internally by
    parse_jsonl_record) into a naive local-OS datetime for UI display only.
    Tz-aware inputs are converted via .astimezone().
    """
    if val is None or val == "":
        return None
    try:
        if isinstance(val, pd.Timestamp):
            dt = val.to_pydatetime()
        elif isinstance(val, datetime):
            dt = val
        else:
            dt = pd.to_datetime(val).to_pydatetime()
    except Exception:
        return None
    try:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().replace(tzinfo=None)
    except Exception:
        return dt.replace(tzinfo=None) if getattr(dt, "tzinfo", None) is not None else dt


def utc_naive_to_local_series(series: pd.Series) -> pd.Series:
    """Vectorized UTC-naive (or tz-aware) pandas Series -> naive local-OS timestamps."""
    if series is None or series.empty:
        return series
    try:
        local_tz = datetime.now().astimezone().tzinfo
        ts = pd.to_datetime(series, errors="coerce")
        if getattr(ts.dt, "tz", None) is None:
            ts = ts.dt.tz_localize("UTC")
        return ts.dt.tz_convert(local_tz).dt.tz_localize(None)
    except Exception:
        return series


def parse_jsonl_record(line: str) -> Optional[Dict[str, Any]]:
    """Fast, fault-tolerant single JSONL line parser."""
    s = line.strip()
    if not s:
        return None
    try:
        rec = json.loads(s)
    except Exception:
        return None
    if not isinstance(rec, dict):
        return None

    raw_end_time = str(rec.get("round_end_time") or "").strip()
    raw_legacy_ts = str(rec.get("timestamp") or "").strip()
    ts_str = raw_end_time or raw_legacy_ts
    if not ts_str:
        return None
    try:
        dt = pd.to_datetime(ts_str)
    except Exception:
        try:
            dt = pd.to_datetime(ts_str, format="%Y%m%d_%H%M%S")
        except Exception:
            return None
    try:
        ts_obj = pd.Timestamp(dt)
        # The legacy "timestamp" field is written by the scraper in Nairobi local time.
        # Without this, those rows land 3h in the future and always look fresh.
        if ts_obj.tzinfo is None and not raw_end_time:
            ts_obj = ts_obj.tz_localize(_NAIROBI_TZ)
        if ts_obj.tzinfo is not None:
            ts_obj = ts_obj.tz_convert("UTC").tz_localize(None)
        dt = ts_obj
    except Exception:
        return None

    try:
        crash = float(rec.get("crash_multiplier", 0.0) or 0.0)
    except (TypeError, ValueError):
        return None
    if crash <= 0.0 or not np.isfinite(crash):
        return None

    def _parse_vol_num(val):
        if val is None or val == "":
            return None
        if isinstance(val, (int, float)):
            return float(val)
        s = str(val).strip()
        if not s:
            return None
        if "/" in s:
            s = s.split("/", 1)[0].strip()
        s = s.replace(",", "")
        try:
            return float(s)
        except (TypeError, ValueError):
            return None

    raw_bets = None
    total_bets_f = 0.0
    for _bk in ("total_bets_placed", "total_bets", "live_bets_peak", "bets_count_raw_last"):
        _cand = rec.get(_bk)
        _parsed = _parse_vol_num(_cand)
        if _parsed is not None and np.isfinite(_parsed) and _parsed > 0.0:
            raw_bets = _cand
            total_bets_f = _parsed
            break
    if raw_bets is None:
        raw_bets = rec.get("total_bets_placed") if rec.get("total_bets_placed") is not None else rec.get("total_bets")

    raw_players = rec.get("player_count_final")
    if raw_players is None:
        raw_players = rec.get("player_count_peak")

    players_f = _parse_vol_num(raw_players)
    if players_f is None or not np.isfinite(players_f) or players_f < 0.0:
        players_f = 0.0

    # Dropout detection: missing fields or simultaneous 0-bets/0-players scraper dropout
    vol_valid = (raw_bets is not None) and (total_bets_f > 0.0)
    players_valid = (raw_players is not None) and (players_f > 0.0)

    round_id = (
        rec.get("server_round_id")
        or rec.get("round_id")
        or rec.get("id")
        or rec.get("round_event_id")
    )
    return {
        "timestamp": dt,
        "ts_ns": int(pd.Timestamp(dt).value),
        "crash": crash,
        "total_bets": total_bets_f,
        "players": players_f,
        "vol_valid": vol_valid,
        "players_valid": players_valid,
        "session_id": rec.get("session_id"),
        "round_id": str(round_id) if round_id is not None else "",
    }


class DeduplicatingReorderBuffer:
    """
    Bounded deduplication + out-of-order guard.
    Prevents duplicate ticks (re-reads, file-append retries, dual-channel repeats)
    and restores monotonic timestamp ordering within a bounded staging window.
    """

    def __init__(self, dedup_capacity: int = 25000):
        self.dedup_capacity = dedup_capacity
        self._seen_order: Deque[Tuple[int, str, float]] = deque()
        self._seen_set: Set[Tuple[int, str, float]] = set()
        self.dedup_dropped = 0
        self.reordered_count = 0
        self._last_ts_ns = 0

    def reset(self) -> None:
        self._seen_order.clear()
        self._seen_set.clear()
        self.dedup_dropped = 0
        self.reordered_count = 0
        self._last_ts_ns = 0

    def accept_batch(self, records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        accepted: List[Dict[str, Any]] = []
        needs_sort = False

        for rec in records:
            key = (
                int(rec["ts_ns"]),
                rec.get("round_id", ""),
                round(float(rec["crash"]), 4),
            )
            if key in self._seen_set:
                self.dedup_dropped += 1
                continue

            self._seen_set.add(key)
            self._seen_order.append(key)
            if len(self._seen_order) > self.dedup_capacity:
                evicted = self._seen_order.popleft()
                self._seen_set.discard(evicted)

            if rec["ts_ns"] < self._last_ts_ns:
                needs_sort = True
                self.reordered_count += 1
            else:
                self._last_ts_ns = rec["ts_ns"]

            accepted.append(rec)

        if needs_sort and len(accepted) > 1:
            accepted.sort(key=lambda r: r["ts_ns"])
            self._last_ts_ns = max(self._last_ts_ns, accepted[-1]["ts_ns"])

        return accepted


class FeedReliabilityEngine:
    """
    Background JSONL ingestion + lazy full-history paging + dirty-version snapshots.

    Callbacks NEVER perform raw file I/O or full-dataframe sorting: they call
    `get_window_snapshot()` or `ensure_history_loaded(start_idx)` and skip work
    whenever `version == last_rendered_version`.
    """

    def __init__(
        self,
        jsonl_path: str,
        ring_capacity: int = 50000,
        initial_tail_rows: int = 4000,
        stale_after_sec: float = 45.0,
        poll_interval_sec: float = 0.35,
        on_new_records: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
        poll_interval_provider: Optional[Callable[[], float]] = None,
    ):
        self.jsonl_path = jsonl_path
        self.ring_capacity = max(2000, int(ring_capacity))
        self.initial_tail_rows = max(500, int(initial_tail_rows))
        self.stale_after_sec = float(stale_after_sec)
        self.poll_interval_sec = float(poll_interval_sec)
        self.on_new_records = on_new_records
        self.poll_interval_provider = poll_interval_provider
        self.gap_censor_sec = DEFAULT_GAP_CENSOR_SEC

        self.index = HistoryChunkIndex(jsonl_path, chunk_lines=1000)
        self.dedup = DeduplicatingReorderBuffer(dedup_capacity=max(20000, ring_capacity))

        self._lock = threading.RLock()
        self._records: Deque[Dict[str, Any]] = deque(maxlen=self.ring_capacity)
        self._loaded_start_row: int = 0
        self._version: int = 0
        self._generation: int = 1
        self._tail_seq: int = 0
        self._last_file_pos: int = 0
        self._last_file_size: int = -1
        self._last_mtime: float = 0.0
        self._last_ingest_epoch: float = 0.0
        self._consecutive_errors: int = 0
        self._backoff_sec: float = 0.0
        self._last_error: str = ""
        self._initialized: bool = False
        self._cached_df: Optional[pd.DataFrame] = None
        self._cached_df_key: Optional[Tuple[int, int, Optional[int]]] = None
        self._cached_stats_version: int = -1
        self._cached_gap_breaks: int = 0
        self._cached_vol_dropouts: int = 0

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="FeedReliabilityWorker", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def wake(self) -> None:
        """Interrupt any idle poll sleep so focused tabs read new rounds immediately."""
        self._wake_event.set()

    def _compute_backoff(self, attempt: int) -> float:
        # Exponential backoff with full jitter: [0.5x, 1.0x] of capped exponential delay
        base = 0.5
        cap = 30.0
        ceiling = min(cap, base * (2 ** min(attempt, 8)))
        return round(ceiling * random.uniform(0.5, 1.0), 3)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            # Clear before poll so a wake() arriving mid-poll skips the next sleep.
            self._wake_event.clear()
            try:
                self.poll_once()
                if self._consecutive_errors > 0:
                    self._consecutive_errors = 0
                    self._backoff_sec = 0.0
                    self._last_error = ""
                wait_sec = self.poll_interval_sec
                if self.poll_interval_provider is not None:
                    try:
                        provided = float(self.poll_interval_provider())
                        if provided > 0:
                            wait_sec = provided
                    except Exception:
                        wait_sec = self.poll_interval_sec
                self._wake_event.wait(wait_sec)
            except Exception as exc:
                self._consecutive_errors += 1
                self._backoff_sec = self._compute_backoff(self._consecutive_errors)
                self._last_error = str(exc)
                self._wake_event.wait(self._backoff_sec)

    def poll_once(self) -> int:
        """
        Incrementally scan and ingest newly appended rows with backpressure coalescing.
        Returns count of newly accepted records.
        """
        if not os.path.exists(self.jsonl_path):
            return 0

        st = os.stat(self.jsonl_path)
        cur_size = int(st.st_size)
        cur_mtime = float(getattr(st, "st_mtime", 0.0) or 0.0)

        need_init = False
        with self._lock:
            if (
                self._initialized
                and cur_size == self._last_file_size
                and cur_mtime <= self._last_mtime + 1e-6
            ):
                return 0

            if cur_size < self._last_file_pos:
                # File rotated/truncated — reset cleanly and bump generation
                self.index.reset()
                self.dedup.reset()
                self._records.clear()
                self._loaded_start_row = 0
                self._tail_seq = 0
                self._last_file_pos = 0
                self._initialized = False
                self._generation += 1
                self._version += 1
            need_init = not self._initialized

        # Tail-first fast EOF indexing on initialization (handles >8 MB archives in one pass);
        # bounded incremental indexing thereafter for backpressure safety.
        if need_init:
            self.index.scan_to_eof_fast(chunk_bytes=8_000_000)
        else:
            self.index.scan_incremental(max_scan_bytes=8_000_000)

        with self._lock:
            if not self._initialized:
                total = self.index.total_lines
                start_row = max(0, total - self.initial_tail_rows)
                raw_pairs = self.index.read_range_indexed(start_row, total)
                parsed: List[Dict[str, Any]] = []
                for line_idx, raw_line in raw_pairs:
                    rec = parse_jsonl_record(raw_line)
                    if rec is not None:
                        rec["round_idx"] = line_idx + 1
                        parsed.append(rec)
                accepted = self.dedup.accept_batch(parsed)
                self._records.extend(accepted)
                self._annotate_gaps_unlocked()
                self._loaded_start_row = start_row
                self._tail_seq = total
                self._last_file_pos = self.index.indexed_bytes
                self._last_file_size = cur_size
                self._last_mtime = cur_mtime
                self._initialized = True
                if accepted:
                    self._last_ingest_epoch = time.time()
                    self._version += 1
                    if self.on_new_records:
                        self.on_new_records(accepted)
                return len(accepted)

            # Incremental tail read (max 2MB per poll to prevent UI starvation under bursts)
            if self.index.indexed_bytes <= self._last_file_pos:
                self._last_file_size = cur_size
                self._last_mtime = cur_mtime
                return 0

            read_from = self._last_file_pos
            read_to = min(self.index.indexed_bytes, read_from + 2_000_000)
            with open(self.jsonl_path, "rb") as f:
                f.seek(read_from)
                chunk = f.read(read_to - read_from)

            last_nl = chunk.rfind(b"\n")
            if last_nl == -1:
                return 0
            complete = chunk[: last_nl + 1]
            new_pos = read_from + last_nl + 1

            lines = complete.decode("utf-8", errors="replace").splitlines()
            parsed = []
            for raw_line in lines:
                self._tail_seq += 1
                rec = parse_jsonl_record(raw_line)
                if rec is not None:
                    rec["round_idx"] = self._tail_seq
                    parsed.append(rec)
            accepted = self.dedup.accept_batch(parsed)

            if accepted:
                # Maintain monotonic order across boundary if late row arrived
                boundary_reorder = (
                    len(self._records) > 0 and accepted[0]["ts_ns"] < self._records[-1]["ts_ns"]
                )
                prev_len = len(self._records)
                self._records.extend(accepted)
                evicted = max(0, prev_len + len(accepted) - self.ring_capacity)
                if evicted > 0:
                    self._loaded_start_row += evicted
                if boundary_reorder:
                    sorted_list = sorted(self._records, key=lambda r: r["ts_ns"])
                    # Re-normalize canonical round_idx monotonically after timestamp sort
                    # and bump generation so downstream cursors never skip reordered rows.
                    anchor_r = int(self._loaded_start_row) + 1
                    for offset, item in enumerate(sorted_list):
                        item["round_idx"] = anchor_r + offset
                    self._records = deque(sorted_list, maxlen=self.ring_capacity)
                    self._tail_seq = max(self._tail_seq, anchor_r + len(sorted_list) - 1)
                    self._generation += 1
                self._annotate_gaps_unlocked()
                self._last_ingest_epoch = time.time()
                self._version += 1
                if self.on_new_records:
                    self.on_new_records(accepted)

            self._last_file_pos = new_pos
            self._last_file_size = cur_size
            self._last_mtime = cur_mtime
            return len(accepted)

    def _annotate_gaps_unlocked(self) -> None:
        """Annotate consecutive inter-record gap_sec and is_gap_break across _records."""
        prev_ts_ns: Optional[int] = None
        thresh_ns = int(self.gap_censor_sec * 1_000_000_000)
        for rec in self._records:
            ts_ns = int(rec.get("ts_ns", 0) or 0)
            if prev_ts_ns is not None and ts_ns > prev_ts_ns:
                gap_ns = ts_ns - prev_ts_ns
                rec["gap_sec"] = round(gap_ns / 1_000_000_000.0, 3)
                rec["is_gap_break"] = gap_ns > thresh_ns
            else:
                rec["gap_sec"] = 0.0
                rec["is_gap_break"] = False
            prev_ts_ns = ts_ns

    def ensure_history_loaded(self, requested_rows: int) -> int:
        """
        Lazy backward chunk loader: when the user pans/zooms into older history or
        requests e.g. 5,000 / 20,000 / All rows, pages earlier chunks from disk
        up to `ring_capacity` without blocking live appends.
        Returns total rows currently in buffer.
        """
        with self._lock:
            if not self._initialized:
                return len(self._records)
            total = self.index.total_lines
            if requested_rows <= 0:
                target_start = max(0, total - self.ring_capacity)
            else:
                target_start = max(0, total - min(requested_rows, self.ring_capacity))

            if target_start >= self._loaded_start_row:
                return len(self._records)

            raw_pairs = self.index.read_range_indexed(target_start, self._loaded_start_row)
            parsed: List[Dict[str, Any]] = []
            for line_idx, raw_line in raw_pairs:
                rec = parse_jsonl_record(raw_line)
                if rec is not None:
                    rec["round_idx"] = line_idx + 1
                    parsed.append(rec)
            if parsed:
                combined = parsed + list(self._records)
                if len(combined) > self.ring_capacity:
                    overflow = len(combined) - self.ring_capacity
                    combined = combined[overflow:]
                    self._loaded_start_row = target_start + overflow
                else:
                    self._loaded_start_row = target_start
                self._records = deque(combined, maxlen=self.ring_capacity)
                self._annotate_gaps_unlocked()
                self._version += 1
            else:
                self._loaded_start_row = target_start
            return len(self._records)

    def get_version(self) -> int:
        with self._lock:
            return self._version

    def get_generation(self) -> int:
        with self._lock:
            return self._generation

    def _build_health_unlocked(self) -> FeedHealth:
        now = time.time()
        age = (now - self._last_ingest_epoch) if self._last_ingest_epoch > 0 else -1.0
        recs_len = len(self._records)
        # Age of the data itself, not only of the read: an old file read at startup is not fresh.
        # Record timestamps are naive UTC (see parse_jsonl_record).
        if recs_len:
            try:
                last_ts = int(self._records[-1].get("ts_ns", 0) or 0) / 1e9
                if last_ts > 0:
                    age = max(age, max(0.0, now - last_ts))
            except Exception:
                pass
        if self._consecutive_errors > 0:
            state = "BACKOFF"
        elif recs_len == 0:
            state = "WAITING"
        elif age > self.stale_after_sec:
            state = "STALE"
        else:
            state = "ONLINE"
        try:
            last_r_idx = int(self._records[-1].get("round_idx", 0)) if recs_len else 0
        except Exception:
            last_r_idx = 0
        if self._cached_stats_version != self._version:
            self._cached_gap_breaks = sum(1 for r in self._records if r.get("is_gap_break")) if recs_len else 0
            self._cached_vol_dropouts = sum(1 for r in self._records if not r.get("vol_valid", True)) if recs_len else 0
            self._cached_stats_version = self._version
        return FeedHealth(
            state=state,
            total_indexed_rows=self.index.total_lines,
            loaded_rows=recs_len,
            version=self._version,
            generation=self._generation,
            last_round_idx=last_r_idx,
            last_ingest_epoch=self._last_ingest_epoch,
            last_data_age_sec=round(max(0.0, age), 1) if age >= 0 else -1.0,
            consecutive_errors=self._consecutive_errors,
            backoff_sec=self._backoff_sec,
            dedup_dropped=self.dedup.dedup_dropped,
            reordered_count=self.dedup.reordered_count,
            last_error=self._last_error,
            gap_breaks_in_window=self._cached_gap_breaks,
            vol_dropout_count=self._cached_vol_dropouts,
        )

    def get_health(self) -> FeedHealth:
        with self._lock:
            return self._build_health_unlocked()

    def get_health_fast(self) -> FeedHealth:
        """Non-blocking health snapshot for startup splash & UI heartbeat callbacks."""
        acquired = self._lock.acquire(blocking=False)
        try:
            return self._build_health_unlocked()
        finally:
            if acquired:
                self._lock.release()

    def get_dataframe_snapshot(self, tail_n: Optional[int] = None) -> Tuple[pd.DataFrame, int]:
        """
        Return a version-cached DataFrame snapshot and its state version.
        Reuses the built DataFrame whenever `(version, generation, tail_n)` is unchanged
        so frequent UI callbacks never rebuild/reparse thousands of rows unnecessarily.
        Callers must treat the returned DataFrame as read-only.
        """
        with self._lock:
            version = self._version
            generation = self._generation
            base_idx = self._loaded_start_row
            cache_key = (version, generation, tail_n)
            if self._cached_df is not None and self._cached_df_key == cache_key:
                return self._cached_df, version
            if not self._records:
                empty_df = pd.DataFrame(
                    columns=[
                        "timestamp", "crash", "total_bets", "players",
                        "vol_valid", "players_valid", "gap_sec", "is_gap_break",
                        "session_id", "round_idx",
                    ]
                )
                self._cached_df = empty_df
                self._cached_df_key = cache_key
                return empty_df, version
            items = list(self._records)

        if tail_n is not None and tail_n > 0 and len(items) > tail_n:
            items = items[-tail_n:]

        df = pd.DataFrame(items)
        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
        if "round_idx" not in df.columns:
            df["round_idx"] = np.arange(base_idx + 1, base_idx + 1 + len(df), dtype=np.int64)
        with self._lock:
            if self._version == version and self._generation == generation:
                self._cached_df = df
                self._cached_df_key = cache_key
        return df, version
