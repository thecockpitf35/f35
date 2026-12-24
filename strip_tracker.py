#!/usr/bin/env python3
"""
strip_tracker.py — Authoritative ordered history-strip tracker for Aviator.

Pure Python stdlib. Compares the newest-first payout strip against the previous
confirmed strip snapshot using forward suffix/prefix overlap alignment:
  - Unchanged re-renders / DOM node replacements emit ZERO rounds.
  - Genuine back-to-back identical multipliers (e.g. 1.04x -> 1.04x) are BOTH emitted.
  - Transient shorter strips, empty frames, malformed text, and stale backward slices
    are ignored safely without advancing or losing the baseline anchor.
  - Multi-round reload/reconnect catch-ups emit missing rounds chronologically.
  - Unmatched jumps require confirmation across consecutive polls before flagging
    an explicit gap and re-anchoring (so single glitch frames never corrupt state).
"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Dict, List, Optional, Tuple


MIN_VALID_MULT = 1.0
MAX_VALID_MULT = 1_000_000.0


def normalize_strip(values: Any, max_len: int = 80) -> List[float]:
    """Convert raw strip items into clean rounded floats (newest first)."""
    if not isinstance(values, (list, tuple)):
        return []
    out: List[float] = []
    for raw in values:
        if raw is None or isinstance(raw, bool):
            continue
        try:
            if isinstance(raw, str):
                s = raw.lower().replace("x", "").replace(",", "").strip()
                if not s:
                    continue
                val = float(s)
            else:
                val = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val) or val < MIN_VALID_MULT or val > MAX_VALID_MULT:
            continue
        out.append(round(val, 2))
        if max_len > 0 and len(out) >= max_len:
            break
    return out


def _close(a: float, b: float, tol: float = 0.005) -> bool:
    return abs(float(a) - float(b)) <= tol


def _seq_match(a: List[float], b: List[float], tol: float = 0.005) -> bool:
    if len(a) != len(b):
        return False
    return all(_close(x, y, tol) for x, y in zip(a, b))


def compute_strip_event_id(anchor_head: List[float], emitted_prefix: List[float], mult: float) -> str:
    """
    Deterministic identity for a newly observed round advancing from `anchor_head`.
    Two genuine consecutive identical multipliers produce DISTINCT IDs because the
    anchor advances after each confirmed round.
    """
    anchor_str = "|".join(f"{float(v):.2f}" for v in anchor_head[:10])
    prefix_str = "|".join(f"{float(v):.2f}" for v in emitted_prefix[:10])
    basis = f"strip|{anchor_str}=>{prefix_str}|{float(mult):.2f}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


class StripTracker:
    """
    Tracks an ordered newest-first history strip and emits only genuinely new
    rounds in chronological (oldest -> newest) order.
    """

    def __init__(
        self,
        seed: Optional[List[float]] = None,
        *,
        tol: float = 0.005,
        min_anchor: int = 2,
        max_strip: int = 80,
        gap_confirm_polls: int = 2,
        allow_reanchor_on_gap: bool = True,
    ) -> None:
        self.tol = float(tol)
        self.min_anchor = max(1, int(min_anchor))
        self.max_strip = max(10, int(max_strip))
        self.gap_confirm_polls = max(1, int(gap_confirm_polls))
        self.allow_reanchor_on_gap = bool(allow_reanchor_on_gap)

        self._anchor: List[float] = []
        self._pending_gap_strip: Optional[List[float]] = None
        self._pending_gap_hits: int = 0
        self.gap_count: int = 0
        self.emitted_count: int = 0

        if seed:
            self.seed(seed)

    @property
    def seeded(self) -> bool:
        return bool(self._anchor)

    def snapshot(self) -> List[float]:
        """Return a copy of the current anchor strip (newest first)."""
        return list(self._anchor)

    def seed(self, strip_newest_first: List[float]) -> bool:
        """Initialize or replace the baseline anchor without emitting any rounds."""
        cleaned = normalize_strip(strip_newest_first, max_len=self.max_strip)
        if not cleaned:
            return False
        self._anchor = cleaned
        self._pending_gap_strip = None
        self._pending_gap_hits = 0
        return True

    def _clear_pending_gap(self) -> None:
        self._pending_gap_strip = None
        self._pending_gap_hits = 0

    def _is_unchanged(self, curr: List[float], prev: List[float]) -> bool:
        overlap = min(len(curr), len(prev))
        if overlap <= 0:
            return False
        return _seq_match(curr[:overlap], prev[:overlap], self.tol)

    def _find_forward_shift(self, curr: List[float], prev: List[float]) -> Optional[Tuple[int, int]]:
        """
        Find smallest shift >= 1 where curr[shift : shift + overlap] matches prev[:overlap].
        Returns (shift, overlap) or None.
        """
        max_shift = len(curr) - 1
        for shift in range(1, max_shift + 1):
            overlap = min(len(curr) - shift, len(prev))
            if overlap <= 0:
                break
            req_overlap = min(self.min_anchor, len(prev), len(curr) - shift)
            # When the strip has plenty of history, require at least min_anchor (e.g. 2)
            # matching bubbles so a single repeated 1.00x cannot trigger a false shift.
            if len(prev) >= self.min_anchor and len(curr) - shift >= self.min_anchor and overlap < self.min_anchor:
                continue
            if overlap < req_overlap:
                continue
            if _seq_match(curr[shift : shift + overlap], prev[:overlap], self.tol):
                return shift, overlap
        return None

    def _is_stale_backward_slice(self, curr: List[float], prev: List[float]) -> bool:
        """
        Detect a transient DOM frame that temporarily hid the newest bubble(s)
        so prev[back_shift : back_shift + overlap] matches curr[:overlap].
        """
        max_back = min(len(prev) - 1, 5)
        for back_shift in range(1, max_back + 1):
            overlap = min(len(curr), len(prev) - back_shift)
            req = min(self.min_anchor, len(curr), len(prev) - back_shift)
            if overlap < max(1, req):
                continue
            if len(curr) >= self.min_anchor and overlap < self.min_anchor:
                continue
            if _seq_match(curr[:overlap], prev[back_shift : back_shift + overlap], self.tol):
                return True
        return False

    def update(self, strip_newest_first: Any) -> Tuple[List[float], bool, Dict[str, Any]]:
        """
        Compare a fresh newest-first strip reading against the confirmed anchor.

        Returns:
          (new_rounds_chronological, gap_detected, info_dict)

        info_dict includes:
          - status: empty | seeded_initial | unchanged | transient_short |
                    advanced | stale_dom_slice | gap_pending | gap
          - event_ids: list of deterministic strip_event_ids aligned with new_rounds_chronological
          - anchor_head: list of previous anchor head values before advancement
        """
        curr = normalize_strip(strip_newest_first, max_len=self.max_strip)
        if not curr:
            return [], False, {"status": "empty", "event_ids": []}

        # First-ever observation without a seed: anchor without emitting historical bubbles.
        if not self._anchor:
            self._anchor = curr
            self._clear_pending_gap()
            return [], False, {"status": "seeded_initial", "event_ids": [], "anchor_head": list(curr[:6])}

        prev = self._anchor

        # Guard against transient partial DOM renders (e.g., 1-2 bubbles during re-layout).
        if len(prev) >= 5 and len(curr) < min(3, len(prev)):
            return [], False, {
                "status": "transient_short",
                "event_ids": [],
                "curr_len": len(curr),
                "prev_len": len(prev),
            }

        # Exact prefix match -> page re-render or no new round.
        if self._is_unchanged(curr, prev):
            self._clear_pending_gap()
            # Grow anchor safely if a longer strip became visible with exact same prefix.
            if len(curr) > len(prev):
                self._anchor = curr
            return [], False, {"status": "unchanged", "event_ids": []}

        # Forward advancement: new bubble(s) prepended at index 0.
        match = self._find_forward_shift(curr, prev)
        if match is not None:
            shift, overlap = match
            new_chrono = list(reversed(curr[:shift]))
            event_ids: List[str] = []
            running_anchor = list(prev)
            for mult in new_chrono:
                emitted_prefix = [mult] + running_anchor[:9]
                eid = compute_strip_event_id(running_anchor, emitted_prefix, mult)
                event_ids.append(eid)
                running_anchor = ([mult] + running_anchor)[: self.max_strip]

            self._anchor = curr[: self.max_strip]
            self._clear_pending_gap()
            self.emitted_count += len(new_chrono)
            return new_chrono, False, {
                "status": "advanced",
                "shift": shift,
                "overlap": overlap,
                "event_ids": event_ids,
                "prev_head": list(prev[:6]),
                "curr_head": list(curr[:6]),
            }

        # Backward slice / flicker where DOM temporarily omitted the top bubble(s).
        if self._is_stale_backward_slice(curr, prev):
            self._clear_pending_gap()
            return [], False, {
                "status": "stale_dom_slice",
                "event_ids": [],
                "prev_head": list(prev[:6]),
                "curr_head": list(curr[:6]),
            }

        # Unmatched jump — confirm across consecutive polls before flagging gap & re-anchoring.
        if self._pending_gap_strip is not None and self._is_unchanged(curr, self._pending_gap_strip):
            self._pending_gap_hits += 1
        else:
            self._pending_gap_strip = curr
            self._pending_gap_hits = 1

        if self._pending_gap_hits < self.gap_confirm_polls:
            return [], False, {
                "status": "gap_pending",
                "event_ids": [],
                "confirm_hits": self._pending_gap_hits,
                "confirm_needed": self.gap_confirm_polls,
                "prev_head": list(prev[:6]),
                "curr_head": list(curr[:6]),
            }

        prev_head = list(prev[:8])
        curr_head = list(curr[:8])
        self.gap_count += 1
        if self.allow_reanchor_on_gap:
            self._anchor = curr[: self.max_strip]
        self._clear_pending_gap()
        return [], True, {
            "status": "gap",
            "event_ids": [],
            "prev_head": prev_head,
            "curr_head": curr_head,
            "gap_count": self.gap_count,
        }
