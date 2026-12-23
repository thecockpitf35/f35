"""Bounded-memory, cached reader for the append-only round JSONL feed."""

from __future__ import annotations

import json
import os
import threading
from collections import deque
from pathlib import Path
from typing import Any


class RoundDataStore:
    """Serve recent rounds quickly while a background task counts old history."""

    def __init__(self, max_tail: int = 2500, chunk_bytes: int = 1024 * 1024, max_append_bytes: int = 8 * 1024 * 1024):
        self.max_tail = max_tail
        self.chunk_bytes = chunk_bytes
        self.max_append_bytes = max_append_bytes
        self._lock = threading.RLock()
        self._generation = 0
        self._path: str | None = None
        self._size = 0
        self._mtime_ns = 0
        self._read_offset = 0
        self._pending = b""
        self._tail: deque[dict[str, Any]] = deque(maxlen=max_tail)
        self._total = 0
        self._append_count = 0
        self._total_known = False
        self._counting = False
        self._malformed = 0
        self._error: str | None = None

    @staticmethod
    def _decode_record(raw: bytes) -> dict[str, Any] | None:
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    def _tail_from_end(self, path: str, size: int) -> tuple[list[dict[str, Any]], int]:
        """Read only enough of the file's end to seed the live view."""
        records: deque[dict[str, Any]] = deque(maxlen=self.max_tail)
        if size <= 0:
            return [], 0
        chunk_size = 256 * 1024
        max_seed_bytes = 32 * 1024 * 1024
        chunks: list[bytes] = []
        cursor = size
        newline_count = 0
        while cursor > 0 and newline_count <= self.max_tail and size - cursor < max_seed_bytes:
            start = max(0, cursor - chunk_size)
            with open(path, "rb") as stream:
                stream.seek(start)
                chunk = stream.read(cursor - start)
            if not chunk:
                break
            chunks.append(chunk)
            newline_count += chunk.count(b"\n")
            cursor = start
        payload = b"".join(reversed(chunks))
        if cursor > 0:
            first_newline = payload.find(b"\n")
            payload = payload[first_newline + 1:] if first_newline >= 0 else b""
        lines = payload.split(b"\n")
        # A final unterminated record is deliberately withheld until its newline arrives.
        unterminated_bytes = len(lines.pop()) if lines else 0
        for line in lines:
            if not line.strip():
                continue
            record = self._decode_record(line)
            if record is not None:
                records.append(record)
        return list(records), max(0, size - unterminated_bytes)

    def _start_count(self, path: str, size: int, generation: int) -> None:
        def count_snapshot() -> None:
            count = malformed = 0
            pending = b""
            try:
                with open(path, "rb") as stream:
                    remaining = size
                    while remaining > 0:
                        chunk = stream.read(min(self.chunk_bytes, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        parts = (pending + chunk).split(b"\n")
                        pending = parts.pop()
                        for line in parts:
                            if not line.strip():
                                continue
                            if self._decode_record(line) is None:
                                malformed += 1
                            else:
                                count += 1
                        # Let request handlers and UI polling run between bounded chunks.
                        threading.Event().wait(0.001)
                with self._lock:
                    if generation != self._generation:
                        return
                    self._total = count + self._append_count
                    self._malformed += malformed
                    self._total_known = remaining == 0
                    self._counting = False
                    self._error = None
            except OSError as exc:
                with self._lock:
                    if generation == self._generation:
                        self._counting = False
                        self._error = str(exc)

        threading.Thread(target=count_snapshot, name="f35-round-index", daemon=True).start()

    def _reset(self, path: str, size: int, mtime_ns: int) -> None:
        self._generation += 1
        self._path = path
        self._size = size
        self._mtime_ns = mtime_ns
        self._read_offset = size
        self._pending = b""
        self._tail.clear()
        self._total = 0
        self._append_count = 0
        self._total_known = False
        self._counting = True
        self._malformed = 0
        self._error = None
        generation = self._generation
        try:
            seeded, complete_offset = self._tail_from_end(path, size)
            self._tail.extend(seeded)
            self._read_offset = complete_offset
            # Count only bytes up to the last complete newline; unterminated tail is read on next append.
            self._start_count(path, complete_offset, generation)
        except OSError as exc:
            self._counting = False
            self._error = str(exc)

    def _read_appends(self, path: str, size: int) -> None:
        if size <= self._read_offset:
            return
        stop = min(size, self._read_offset + self.max_append_bytes)
        try:
            with open(path, "rb") as stream:
                stream.seek(self._read_offset)
                chunk = stream.read(stop - self._read_offset)
            combined = self._pending + chunk
            lines = combined.split(b"\n")
            self._pending = lines.pop()
            added = malformed = 0
            for line in lines:
                if not line.strip():
                    continue
                record = self._decode_record(line)
                if record is None:
                    malformed += 1
                    continue
                self._tail.append(record)
                added += 1
            self._read_offset += len(chunk)
            self._append_count += added
            if self._total_known:
                self._total += added
            self._malformed += malformed
            self._error = None
        except OSError as exc:
            self._error = str(exc)

    def _resolve_cached(self, path: str | os.PathLike[str]) -> str:
        raw = os.fspath(path)
        cached = getattr(self, "_resolved_cache", None)
        if cached is None:
            cached = {}
            self._resolved_cache = cached
        resolved = cached.get(raw)
        if resolved is None:
            resolved = str(Path(raw).expanduser().resolve())
            if len(cached) > 32:
                cached.clear()
            cached[raw] = resolved
        return resolved

    def snapshot(self, path: str | os.PathLike[str] | None, limit: int = 100) -> dict[str, Any]:
        with self._lock:
            if not path:
                return {"rounds": [], "total": 0, "total_known": True, "counting": False, "malformed": 0, "error": None}
            resolved = self._resolve_cached(path)
            try:
                stat = os.stat(resolved)
                if not os.path.isfile(resolved):
                    raise OSError("Round data path is not a file")
            except OSError as exc:
                if resolved == self._path:
                    self._path = None
                    self._tail.clear()
                    self._total = 0
                    self._total_known = True
                    self._counting = False
                return {"rounds": [], "total": 0, "total_known": True, "counting": False, "malformed": 0, "error": str(exc)}

            size, mtime_ns = stat.st_size, stat.st_mtime_ns
            changed_without_append = resolved == self._path and size == self._read_offset and mtime_ns != self._mtime_ns
            if resolved != self._path or size < self._read_offset or changed_without_append:
                self._reset(resolved, size, mtime_ns)
            elif size > self._read_offset:
                self._read_appends(resolved, size)
                self._size, self._mtime_ns = size, mtime_ns

            tail_len = len(self._tail)
            if limit > 0 and tail_len > limit:
                if limit == 1:
                    records = [self._tail[-1]]
                else:
                    # Copy only the requested tail slice instead of all max_tail records.
                    records = [self._tail[i] for i in range(tail_len - limit, tail_len)]
            else:
                records = list(self._tail)
            return {
                "rounds": records,
                "total": self._total if self._total_known else None,
                "total_known": self._total_known,
                "counting": self._counting,
                "malformed": self._malformed,
                "error": self._error,
            }


ROUND_DATA_STORE = RoundDataStore()
