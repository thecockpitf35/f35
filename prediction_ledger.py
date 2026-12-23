# -*- coding: utf-8 -*-
"""
prediction_ledger.py — Immutable round-keyed prediction packets & pairing ledger.

Temporal Systems Architect (Issues #1, #6, #22, #24):
- Freezes pre-outcome prediction records keyed to the exact `target_round`.
- Prevents settlement calibration or model updates from reading mutable "latest" state.
- Enforces single-consumption (duplicate-settlement guard) and strict round matching.
- Supports atomic JSON snapshot/restore so pending predictions survive restarts cleanly.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple


def _finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _finite_probability(value: Any) -> Optional[float]:
    v = _finite_float(value)
    if v is None or v < 0.0 or v > 1.0:
        return None
    return v


def make_trace_id(target_round: int, panel: int = 1, created_at: Optional[float] = None) -> str:
    ts = float(created_at if created_at is not None else time.time())
    basis = f"r={int(target_round)}|p={int(panel)}|t={ts:.6f}"
    return f"TRC-{int(target_round)}-P{int(panel)}-{hashlib.sha256(basis.encode('utf-8')).hexdigest()[:10]}"


@dataclass(frozen=True)
class PredictionRecord:
    target_round: int
    observed_through_round: int
    created_at: float
    trace_id: str
    panel: int
    feature_schema_hash: str
    model_version: str
    fusion_version: str
    target_event: str
    p_hat: Optional[float]
    action_score: Optional[float]
    veto: bool
    fusion_active: bool
    contributions: Tuple[Tuple[str, float], ...]
    module_scores: Tuple[Tuple[str, float], ...]
    weights: Tuple[Tuple[str, float], ...]
    evidence_rounds: Tuple[Tuple[str, Optional[int]], ...]
    evidence_status: Tuple[Tuple[str, str], ...]
    manifest_summary: Tuple[Tuple[str, int], ...] = field(default_factory=tuple)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target_round": self.target_round,
            "observed_through_round": self.observed_through_round,
            "created_at": self.created_at,
            "trace_id": self.trace_id,
            "panel": self.panel,
            "feature_schema_hash": self.feature_schema_hash,
            "model_version": self.model_version,
            "fusion_version": self.fusion_version,
            "target_event": self.target_event,
            "p_hat": self.p_hat,
            "action_score": self.action_score,
            "veto": self.veto,
            "fusion_active": self.fusion_active,
            "contributions": [[k, v] for k, v in self.contributions],
            "module_scores": [[k, v] for k, v in self.module_scores],
            "weights": [[k, v] for k, v in self.weights],
            "evidence_rounds": [[k, v] for k, v in self.evidence_rounds],
            "evidence_status": [[k, v] for k, v in self.evidence_status],
            "manifest_summary": [[k, v] for k, v in self.manifest_summary],
        }

    def contributions_as_dicts(self) -> List[Dict[str, Any]]:
        score_map = dict(self.module_scores)
        return [
            {
                "module_id": mid,
                "contribution": float(contrib),
                "score": float(score_map.get(mid, 0.0)),
            }
            for mid, contrib in self.contributions
        ]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PredictionRecord":
        return cls(
            target_round=int(data["target_round"]),
            observed_through_round=int(data.get("observed_through_round", int(data["target_round"]) - 1)),
            created_at=float(data.get("created_at", 0.0)),
            trace_id=str(data.get("trace_id", "")),
            panel=int(data.get("panel", 1)),
            feature_schema_hash=str(data.get("feature_schema_hash", "unknown")),
            model_version=str(data.get("model_version", "unknown")),
            fusion_version=str(data.get("fusion_version", "unknown")),
            target_event=str(data.get("target_event", "crash>=2.0x")),
            p_hat=_finite_probability(data.get("p_hat")),
            action_score=_finite_float(data.get("action_score")),
            veto=bool(data.get("veto", False)),
            fusion_active=bool(data.get("fusion_active", False)),
            contributions=tuple((str(k), float(v)) for k, v in (data.get("contributions") or [])),
            module_scores=tuple((str(k), float(v)) for k, v in (data.get("module_scores") or [])),
            weights=tuple((str(k), float(v)) for k, v in (data.get("weights") or [])),
            evidence_rounds=tuple(
                (str(k), None if v is None else int(v)) for k, v in (data.get("evidence_rounds") or [])
            ),
            evidence_status=tuple((str(k), str(v)) for k, v in (data.get("evidence_status") or [])),
            manifest_summary=tuple((str(k), int(v)) for k, v in (data.get("manifest_summary") or [])),
        )


def freeze_prediction(
    *,
    target_round: int,
    observed_through_round: Optional[int] = None,
    fusion: Optional[Mapping[str, Any]] = None,
    panel: int = 1,
    feature_schema_hash: str = "unknown",
    model_version: str = "unknown",
    fusion_version: str = "unknown",
    target_event: str = "crash>=2.0x",
    fusion_active: bool = False,
    evidence_rounds: Optional[Mapping[str, Optional[int]]] = None,
    evidence_status: Optional[Mapping[str, str]] = None,
    trace_id: Optional[str] = None,
) -> PredictionRecord:
    """Create an immutable pre-round prediction record strictly before target outcome."""
    obs_round = int(target_round - 1 if observed_through_round is None else observed_through_round)
    if obs_round >= int(target_round):
        raise ValueError(
            f"Causal violation: observed_through_round={obs_round} must be < target_round={int(target_round)}"
        )

    f = fusion if isinstance(fusion, Mapping) else {}
    raw_contribs = f.get("contributions") or []
    contrib_items: List[Tuple[str, float]] = []
    score_items: List[Tuple[str, float]] = []
    ev_rounds: Dict[str, Optional[int]] = dict(evidence_rounds or {})
    ev_status: Dict[str, str] = dict(evidence_status or {})

    for item in raw_contribs:
        if not isinstance(item, Mapping):
            continue
        mid = item.get("module_id")
        if not mid:
            continue
        mid_s = str(mid)
        c_val = _finite_float(item.get("contribution", item.get("score", 0.0)))
        s_val = _finite_float(item.get("score", 0.0))
        if c_val is not None:
            contrib_items.append((mid_s, c_val))
        if s_val is not None:
            score_items.append((mid_s, s_val))

    manifest = f.get("manifest") if isinstance(f.get("manifest"), Mapping) else {}
    manifest_summary: List[Tuple[str, int]] = []
    if manifest:
        for bucket in ("accepted", "missing", "stale", "rejected", "shadow_only", "disabled"):
            vals = manifest.get(bucket) or []
            if isinstance(vals, list):
                manifest_summary.append((bucket, len(vals)))
                for entry in vals:
                    if isinstance(entry, Mapping) and entry.get("module_id"):
                        mid_s = str(entry["module_id"])
                        ev_status.setdefault(mid_s, bucket)
                        if "round_no" in entry:
                            rn = entry.get("round_no")
                            ev_rounds.setdefault(mid_s, None if rn is None else int(rn))
                    elif isinstance(entry, str):
                        ev_status.setdefault(entry, bucket)

    weight_items: List[Tuple[str, float]] = []
    raw_weights = f.get("weights_used") or {}
    if isinstance(raw_weights, Mapping):
        for k, v in raw_weights.items():
            fv = _finite_float(v)
            if fv is not None:
                weight_items.append((str(k), fv))

    created_at = time.time()
    tid = trace_id or make_trace_id(int(target_round), int(panel), created_at)
    return PredictionRecord(
        target_round=int(target_round),
        observed_through_round=obs_round,
        created_at=created_at,
        trace_id=tid,
        panel=int(panel),
        feature_schema_hash=str(feature_schema_hash),
        model_version=str(model_version),
        fusion_version=str(fusion_version),
        target_event=str(target_event),
        p_hat=_finite_probability(f.get("p_hat")),
        action_score=_finite_float(f.get("action_score")),
        veto=bool(f.get("veto", False)),
        fusion_active=bool(fusion_active),
        contributions=tuple(sorted(contrib_items)),
        module_scores=tuple(sorted(score_items)),
        weights=tuple(sorted(weight_items)),
        evidence_rounds=tuple(sorted(ev_rounds.items())),
        evidence_status=tuple(sorted(ev_status.items())),
        manifest_summary=tuple(sorted(manifest_summary)),
    )


def validate_settlement_pair(
    prediction: Optional[PredictionRecord],
    settled_round: int,
    *,
    require_p_hat: bool = True,
) -> PredictionRecord:
    if prediction is None:
        raise LookupError(f"No frozen prediction for settled round {settled_round}")
    if prediction.target_round != int(settled_round):
        raise ValueError(
            f"Prediction/settlement mismatch: prediction targets "
            f"{prediction.target_round}, settlement is {settled_round}"
        )
    if prediction.observed_through_round >= int(settled_round):
        raise ValueError(
            f"Causal violation on settlement for round {settled_round}: "
            f"observed_through_round={prediction.observed_through_round}"
        )
    if require_p_hat and prediction.p_hat is None:
        raise ValueError(f"Invalid or missing p_hat for round {settled_round}")
    return prediction


def _atomic_write_json(path: str, payload: Mapping[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".tmp_pred_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


class PredictionLedger:
    """
    Round-keyed pending prediction store with:
    - duplicate-freeze guard (first frozen prediction wins unless force=True)
    - single-consume settlement pairing (never falls back to latest)
    - duplicate-settlement rejection
    - mismatch / skip audit log
    - bounded retention + atomic persistence for restart recovery
    """

    def __init__(self, max_settled_history: int = 5000, max_pending: int = 512):
        self.pending: Dict[Tuple[int, int], PredictionRecord] = {}
        self.settled_keys: Set[Tuple[int, int]] = set()
        self._settled_order: List[Tuple[int, int]] = []
        self.max_settled_history = max(100, int(max_settled_history))
        self.max_pending = max(16, int(max_pending))
        self.mismatches: List[Dict[str, Any]] = []

    def freeze(self, record: PredictionRecord, *, allow_overwrite: bool = False) -> bool:
        key = (int(record.panel), int(record.target_round))
        if key in self.settled_keys:
            self.mismatches.append({
                "kind": "freeze_after_settle",
                "panel": key[0],
                "target_round": key[1],
                "ts": time.time(),
            })
            return False
        if key in self.pending and not allow_overwrite:
            self.mismatches.append({
                "kind": "duplicate_freeze_ignored",
                "panel": key[0],
                "target_round": key[1],
                "ts": time.time(),
            })
            return False
        self.pending[key] = record
        if len(self.pending) > self.max_pending:
            oldest_key = min(self.pending.keys(), key=lambda k: k[1])
            dropped = self.pending.pop(oldest_key, None)
            if dropped is not None:
                self.mismatches.append({
                    "kind": "evicted_unsettled",
                    "panel": oldest_key[0],
                    "target_round": oldest_key[1],
                    "ts": time.time(),
                })
        return True

    def peek(self, target_round: int, panel: int = 1) -> Optional[PredictionRecord]:
        return self.pending.get((int(panel), int(target_round)))

    def consume_for_settlement(
        self,
        settled_round: int,
        *,
        panel: int = 1,
        require_p_hat: bool = True,
    ) -> Optional[PredictionRecord]:
        key = (int(panel), int(settled_round))
        if key in self.settled_keys:
            self.mismatches.append({
                "kind": "duplicate_settlement_skipped",
                "panel": key[0],
                "target_round": key[1],
                "ts": time.time(),
            })
            return None
        record = self.pending.pop(key, None)
        if record is None:
            self.mismatches.append({
                "kind": "missing_frozen_prediction",
                "panel": key[0],
                "target_round": key[1],
                "ts": time.time(),
            })
            return None
        try:
            validated = validate_settlement_pair(
                record, int(settled_round), require_p_hat=require_p_hat
            )
        except Exception as exc:
            self.mismatches.append({
                "kind": "invalid_settlement_pair",
                "panel": key[0],
                "target_round": key[1],
                "error": str(exc),
                "ts": time.time(),
            })
            return None
        self.settled_keys.add(key)
        self._settled_order.append(key)
        if len(self._settled_order) > self.max_settled_history:
            drop = self._settled_order.pop(0)
            self.settled_keys.discard(drop)
        return validated

    def to_state(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "pending": [rec.to_dict() for rec in sorted(self.pending.values(), key=lambda r: (r.panel, r.target_round))],
            "settled_keys": [[p, r] for p, r in self._settled_order[-self.max_settled_history:]],
            "mismatches_tail": self.mismatches[-100:],
        }

    def save(self, path: str) -> None:
        _atomic_write_json(path, self.to_state())

    def load(self, path: str) -> bool:
        if not path or not os.path.isfile(path):
            return False
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get("version") != 1:
            return False
        self.pending = {}
        for item in data.get("pending") or []:
            rec = PredictionRecord.from_dict(item)
            self.pending[(rec.panel, rec.target_round)] = rec
        self._settled_order = []
        self.settled_keys = set()
        for pair in data.get("settled_keys") or []:
            if isinstance(pair, list) and len(pair) == 2:
                key = (int(pair[0]), int(pair[1]))
                if key not in self.settled_keys:
                    self.settled_keys.add(key)
                    self._settled_order.append(key)
        self.mismatches = list(data.get("mismatches_tail") or [])
        return True
