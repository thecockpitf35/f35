#!/usr/bin/env python3
"""
strip_tracker.py — Authoritative ordered history-strip tracker for Aviator.

Pure Python stdlib. Combines suffix/prefix overlap alignment with two-poll
stability confirmation and adaptive strong overlap:
  - Unchanged re-renders / DOM node replacements emit ZERO rounds.
  - Genuine back-to-back identical multipliers (e.g. 1.04x -> 1.04x) are BOTH emitted.
  - Two-poll stability (`confirm_polls=2`) prevents half-rendered frames from emitting
    or corrupting the baseline anchor.
  - Adaptive strong overlap (`min_overlap=8`, `max_compare=20`) prevents false shifts
    from short repeating patterns when full history strips are visible.
  - Transient shorter strips, empty frames, malformed/NaN/<1.0 values, and stale
    backward slices are ignored safely without advancing or losing the baseline anchor.
  - Unmatched jumps require confirmation across consecutive polls before flagging
    an explicit gap and re-anchoring.
"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Dict, List, Optional, Tuple


MIN_VALID_MULT = 1.0
MAX_VALID_MULT = 1_000_000.0


def normalize_strip(values: Any, max_len: int = 80) -> List[float]:
    """Convert raw strip items into clean rounded finite floats >= 1.0 (newest first)."""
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
        min_overlap: Optional[int] = None,
        max_compare: int = 20,
        min_strip_len: Optional[int] = None,
        confirm_polls: int = 1,
        max_strip: int = 80,
        gap_confirm_polls: int = 2,
        allow_reanchor_on_gap: bool = True,
    ) -> None:
        self.tol = float(tol)
        self.min_anchor = max(1, int(min_anchor))
        self.min_overlap = max(self.min_anchor, int(min_overlap)) if min_overlap is not None else self.min_anchor
        self.max_compare = max(self.min_overlap, int(max_compare))
        self.min_strip_len = max(1, int(min_strip_len)) if min_strip_len is not None else 1
        self.confirm_polls = max(1, int(confirm_polls))
        self.max_strip = max(10, int(max_strip))
        self.gap_confirm_polls = max(1, int(gap_confirm_polls))
        self.allow_reanchor_on_gap = bool(allow_reanchor_on_gap)

        self._anchor: List[float] = []
        self._pending_strip: Optional[List[float]] = None
        self._pending_hits: int = 0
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
        self._clear_pending()
        self._clear_pending_gap()
        return True

    def _clear_pending(self) -> None:
        self._pending_strip = None
        self._pending_hits = 0

    def _clear_pending_gap(self) -> None:
        self._pending_gap_strip = None
        self._pending_gap_hits = 0

    def _required_overlap(self, available: int, prev_len: int, rem_curr_len: int) -> int:
        # Adaptive strong overlap: require min_overlap (e.g. 8) when both strips are long
        # enough, otherwise step down cleanly to min_anchor.
        if prev_len >= self.min_overlap and rem_curr_len >= self.min_overlap:
            return self.min_overlap
        return min(self.min_anchor, prev_len, rem_curr_len)

    def _is_unchanged(self, curr: List[float], prev: List[float]) -> bool:
        overlap = min(len(curr), len(prev), self.max_compare)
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
            rem_curr = len(curr) - shift
            overlap = min(rem_curr, len(prev), self.max_compare)
            if overlap <= 0:
                break
            req_overlap = self._required_overlap(overlap, len(prev), rem_curr)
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
            rem_prev = len(prev) - back_shift
            overlap = min(len(curr), rem_prev, self.max_compare)
            if overlap <= 0:
                continue
            req = min(self.min_anchor, len(curr), rem_prev)
            if overlap < max(1, req):
                continue
            if len(curr) >= self.min_anchor and overlap < self.min_anchor:
                continue
            if _seq_match(curr[:overlap], prev[back_shift : back_shift + overlap], self.tol):
                return True
        return False

    def _confirm_stability(self, curr: List[float]) -> bool:
        """Require `confirm_polls` consecutive matching readings before acting on changes."""
        if self.confirm_polls <= 1:
            return True
        if self._pending_strip is not None and len(curr) == len(self._pending_strip) and _seq_match(curr, self._pending_strip, self.tol):
            self._pending_hits += 1
        else:
            self._pending_strip = curr
            self._pending_hits = 1
        if self._pending_hits < self.confirm_polls:
            return False
        self._clear_pending()
        return True

    def update(self, strip_newest_first: Any) -> Tuple[List[float], bool, Dict[str, Any]]:
        """
        Compare a fresh newest-first strip reading against the confirmed anchor.

        Returns:
          (new_rounds_chronological, gap_detected, info_dict)

        info_dict includes:
          - status: empty | transient_short | confirming | seeded_initial | unchanged |
                    advanced | stale_dom_slice | gap_pending | gap
          - event_ids: list of deterministic strip_event_ids aligned with new_rounds_chronological
          - prev_head / curr_head: strip head snapshots
        """
        curr = normalize_strip(strip_newest_first, max_len=self.max_strip)
        if not curr:
            return [], False, {"status": "empty", "event_ids": []}

        # Guard against half-rendered pages before even touching pending/baseline state.
        if len(curr) < self.min_strip_len:
            return [], False, {
                "status": "transient_short",
                "event_ids": [],
                "curr_len": len(curr),
                "min_strip_len": self.min_strip_len,
            }

        # Guard against transient partial DOM renders when a healthy anchor already exists.
        if self._anchor and len(self._anchor) >= 5 and len(curr) < min(3, len(self._anchor)):
            return [], False, {
                "status": "transient_short",
                "event_ids": [],
                "curr_len": len(curr),
                "prev_len": len(self._anchor),
            }

        # Fast-path: exact match with confirmed anchor requires no confirmation wait.
        if self._anchor and self._is_unchanged(curr, self._anchor):
            self._clear_pending()
            self._clear_pending_gap()
            if len(curr) > len(self._anchor):
                self._anchor = curr
            return [], False, {"status": "unchanged", "event_ids": []}

        # First-ever observation without a seed: confirm stability, then anchor silently.
        if not self._anchor:
            if not self._confirm_stability(curr):
                return [], False, {
                    "status": "confirming",
                    "event_ids": [],
                    "confirm_hits": self._pending_hits,
                    "confirm_needed": self.confirm_polls,
                }
            self._anchor = curr
            self._clear_pending_gap()
            return [], False, {"status": "seeded_initial", "event_ids": [], "anchor_head": list(curr[:6])}

        prev = self._anchor

        # Backward slice / flicker where DOM temporarily omitted the top bubble(s).
        if self._is_stale_backward_slice(curr, prev):
            self._clear_pending()
            self._clear_pending_gap()
            return [], False, {
                "status": "stale_dom_slice",
                "event_ids": [],
                "prev_head": list(prev[:6]),
                "curr_head": list(curr[:6]),
            }

        # Forward advancement: require two-poll stability when confirm_polls > 1.
        match = self._find_forward_shift(curr, prev)
        if match is not None:
            if not self._confirm_stability(curr):
                return [], False, {
                    "status": "confirming",
                    "event_ids": [],
                    "confirm_hits": self._pending_hits,
                    "confirm_needed": self.confirm_polls,
                    "prev_head": list(prev[:6]),
                    "curr_head": list(curr[:6]),
                }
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

        # Unmatched jump — confirm across consecutive polls before flagging gap & re-anchoring.
        self._clear_pending()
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
