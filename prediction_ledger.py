# -*- coding: utf-8 -*-
"""
prediction_ledger.py — Canonical event identity, immutable prediction packets,
atomic settlement/evaluation pairing, and durable restart persistence.

Temporal & Ledger Architect (R01, R02, R05, R06, R09, R22, R24):
- Introduces RoundContext(event_id, sequence, provider_round_id, observed_through_sequence)
  and PredictionKey(panel, event_id) so reused/restarted provider round IDs (e.g. 100,101,1,2)
  never collide or mispair.
- Enforces strict pre-outcome cutoffs (observed_through_sequence < sequence and
  observed_through_round < target_round when round numbers are present).
- Distinguishes exact idempotent retries from conflicting predictions/outcomes (hard ValueError).
- Decouples prediction scoring (all rounds including HOLD/no-bet) from wager settlement.
- Supports atomic JSON save/load with schema validation and shared watermark recovery.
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


def _canonical_json_hash(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def make_trace_id(
    target_round: int,
    panel: int = 1,
    created_at: Optional[float] = None,
    event_id: Optional[str] = None,
) -> str:
    ts = float(created_at if created_at is not None else time.time())
    basis = f"r={int(target_round)}|p={int(panel)}|e={event_id or ''}|t={ts:.6f}"
    return f"TRC-{int(target_round)}-P{int(panel)}-{hashlib.sha256(basis.encode('utf-8')).hexdigest()[:10]}"


@dataclass(frozen=True)
class RoundContext:
    """Canonical internal event identity — never relies solely on provider round numbers."""
    event_id: str
    sequence: int
    provider_round_id: Optional[str]
    observed_through_sequence: int
    source_id: str = "default"

    def validate(self) -> None:
        if not self.event_id or not str(self.event_id).strip():
            raise ValueError("Missing canonical event_id")
        if isinstance(self.sequence, bool) or int(self.sequence) <= 0:
            raise ValueError(f"Invalid internal event sequence: {self.sequence!r}")
        if isinstance(self.observed_through_sequence, bool):
            raise ValueError(f"Invalid observed_through_sequence: {self.observed_through_sequence!r}")
        if int(self.observed_through_sequence) >= int(self.sequence):
            raise ValueError(
                f"Causal violation: observed_through_sequence={self.observed_through_sequence} "
                f"must be < sequence={self.sequence}"
            )


@dataclass(frozen=True)
class PredictionKey:
    panel: int
    event_id: str

    def as_tuple(self) -> Tuple[int, str]:
        return (int(self.panel), str(self.event_id))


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
    # Canonical identity & semantics fields (issues2.txt Fix A/B/D)
    event_id: str = ""
    sequence: int = 0
    provider_round_id: Optional[str] = None
    observed_through_sequence: int = -1
    source_id: str = "default"
    probability_semantics: str = "uncalibrated_sigmoid_heuristic"
    action_taken: str = "UNKNOWN"

    def prediction_key(self) -> PredictionKey:
        eid = self.event_id or f"legacy_r{int(self.target_round)}"
        return PredictionKey(panel=int(self.panel), event_id=eid)

    def content_fingerprint(self) -> str:
        """Deterministic payload hash excluding wall-clock created_at/trace_id for idempotency checks."""
        return _canonical_json_hash({
            "panel": self.panel,
            "event_id": self.event_id or f"legacy_r{self.target_round}",
            "sequence": self.sequence,
            "provider_round_id": self.provider_round_id,
            "target_round": self.target_round,
            "observed_through_round": self.observed_through_round,
            "observed_through_sequence": self.observed_through_sequence,
            "feature_schema_hash": self.feature_schema_hash,
            "model_version": self.model_version,
            "fusion_version": self.fusion_version,
            "target_event": self.target_event,
            "p_hat": self.p_hat,
            "action_score": self.action_score,
            "veto": self.veto,
            "fusion_active": self.fusion_active,
            "probability_semantics": self.probability_semantics,
            "contributions": list(self.contributions),
            "weights": list(self.weights),
        })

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
            "event_id": self.event_id,
            "sequence": self.sequence,
            "provider_round_id": self.provider_round_id,
            "observed_through_sequence": self.observed_through_sequence,
            "source_id": self.source_id,
            "probability_semantics": self.probability_semantics,
            "action_taken": self.action_taken,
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
        target_r = int(data["target_round"])
        event_id = str(data.get("event_id") or "")
        seq = int(data.get("sequence", 0) or 0)
        obs_seq = int(data.get("observed_through_sequence", seq - 1 if seq > 0 else -1))
        return cls(
            target_round=target_r,
            observed_through_round=int(data.get("observed_through_round", target_r - 1)),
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
            event_id=event_id,
            sequence=seq,
            provider_round_id=(None if data.get("provider_round_id") is None else str(data.get("provider_round_id"))),
            observed_through_sequence=obs_seq,
            source_id=str(data.get("source_id", "default")),
            probability_semantics=str(data.get("probability_semantics", "uncalibrated_sigmoid_heuristic")),
            action_taken=str(data.get("action_taken", "UNKNOWN")),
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
    round_context: Optional[RoundContext] = None,
    event_id: Optional[str] = None,
    sequence: Optional[int] = None,
    provider_round_id: Optional[str] = None,
    observed_through_sequence: Optional[int] = None,
    source_id: str = "default",
    probability_semantics: Optional[str] = None,
    action_taken: str = "UNKNOWN",
) -> PredictionRecord:
    """Create an immutable pre-round prediction record strictly before target outcome."""
    obs_round = int(target_round - 1 if observed_through_round is None else observed_through_round)
    if obs_round >= int(target_round):
        raise ValueError(
            f"Causal violation: observed_through_round={obs_round} must be < target_round={int(target_round)}"
        )

    if round_context is not None:
        round_context.validate()
        eff_event_id = round_context.event_id
        eff_seq = int(round_context.sequence)
        eff_obs_seq = int(round_context.observed_through_sequence)
        eff_provider_id = round_context.provider_round_id
        eff_source_id = round_context.source_id
    else:
        eff_event_id = str(event_id).strip() if event_id else f"legacy_r{int(target_round)}"
        eff_seq = int(sequence) if sequence is not None else 0
        eff_obs_seq = (
            int(observed_through_sequence)
            if observed_through_sequence is not None
            else (eff_seq - 1 if eff_seq > 0 else -1)
        )
        eff_provider_id = str(provider_round_id) if provider_round_id is not None else str(int(target_round))
        eff_source_id = str(source_id or "default")
        if eff_seq > 0 and eff_obs_seq >= eff_seq:
            raise ValueError(
                f"Causal violation: observed_through_sequence={eff_obs_seq} must be < sequence={eff_seq}"
            )

    f = fusion if isinstance(fusion, Mapping) else {}
    eff_prob_sem = str(
        probability_semantics
        or f.get("probability_semantics")
        or f.get("calibration_status")
        or "uncalibrated_sigmoid_heuristic"
    )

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
    tid = trace_id or make_trace_id(int(target_round), int(panel), created_at, event_id=eff_event_id)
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
        event_id=eff_event_id,
        sequence=eff_seq,
        provider_round_id=eff_provider_id,
        observed_through_sequence=eff_obs_seq,
        source_id=eff_source_id,
        probability_semantics=eff_prob_sem,
        action_taken=str(action_taken or "UNKNOWN"),
    )


def validate_settlement_pair(
    prediction: Optional[PredictionRecord],
    settled_round: int,
    *,
    event_id: Optional[str] = None,
    sequence: Optional[int] = None,
    require_p_hat: bool = True,
) -> PredictionRecord:
    if prediction is None:
        raise LookupError(f"No frozen prediction for settled round={settled_round} event_id={event_id}")
    if event_id is not None and prediction.event_id and prediction.event_id != str(event_id):
        raise ValueError(
            f"Prediction/settlement event_id mismatch: prediction={prediction.event_id}, "
            f"settlement={event_id}"
        )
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
    if sequence is not None and prediction.sequence > 0:
        if prediction.sequence != int(sequence):
            raise ValueError(
                f"Prediction/settlement sequence mismatch: prediction={prediction.sequence}, "
                f"settlement={sequence}"
            )
        if prediction.observed_through_sequence >= int(sequence):
            raise ValueError(
                f"Causal violation on settlement sequence {sequence}: "
                f"observed_through_sequence={prediction.observed_through_sequence}"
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
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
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
    Canonical event-keyed prediction store keyed on (panel, event_id):
    - Reused/restarted provider round IDs (e.g. 100, 101, 1, 2) never collide.
    - Separate dedup streams for all-round prediction evaluation vs wager settlement.
    - Exact idempotent retry vs hard ValueError on conflicting prediction/outcome.
    - Atomic JSON save/load with schema validation and shared watermark recovery.
    """

    SCHEMA_VERSION = 2

    def __init__(self, max_settled_history: int = 5000, max_pending: int = 512):
        # Keyed strictly by (panel, event_id)
        self.pending: Dict[Tuple[int, str], PredictionRecord] = {}
        # Secondary lookup from (panel, target_round) -> ordered list of event_ids (legacy compat only)
        self._by_round: Dict[Tuple[int, int], List[str]] = {}
        # Settled / evaluated keys + canonical outcome fingerprints for conflict detection
        self.settled_keys: Set[Tuple[int, str]] = set()
        self._settled_order: List[Tuple[int, str]] = []
        self._settled_outcomes: Dict[Tuple[int, str], str] = {}
        # Independent all-round prediction-scoring stream (includes HOLD/no-bet rounds)
        self.scored_keys: Set[Tuple[int, str]] = set()
        self._scored_order: List[Tuple[int, str]] = []
        self._scored_outcomes: Dict[Tuple[int, str], str] = {}
        # Recovery watermark
        self.watermark_sequence: int = 0
        self.watermark_event_id: str = ""
        self.watermark_round_no: int = 0
        self.max_settled_history = max(100, int(max_settled_history))
        self.max_pending = max(16, int(max_pending))
        self.mismatches: List[Dict[str, Any]] = []

    def _resolve_event_id(self, panel: int, target_round: int, event_id: Optional[str]) -> Optional[str]:
        if event_id is not None and str(event_id).strip():
            return str(event_id).strip()
        legacy = f"legacy_r{int(target_round)}"
        if (int(panel), legacy) in self.pending or (int(panel), legacy) in self.settled_keys:
            return legacy
        candidates = self._by_round.get((int(panel), int(target_round))) or []
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            self.mismatches.append({
                "kind": "ambiguous_provider_round_id",
                "panel": int(panel),
                "target_round": int(target_round),
                "candidates": list(candidates),
                "ts": time.time(),
            })
            return None
        return legacy

    def _index_pending(self, key: Tuple[int, str], record: PredictionRecord) -> None:
        rkey = (int(record.panel), int(record.target_round))
        lst = self._by_round.setdefault(rkey, [])
        if key[1] not in lst:
            lst.append(key[1])

    def _unindex_pending(self, key: Tuple[int, str], record: PredictionRecord) -> None:
        rkey = (int(record.panel), int(record.target_round))
        lst = self._by_round.get(rkey)
        if lst and key[1] in lst:
            lst.remove(key[1])
            if not lst:
                self._by_round.pop(rkey, None)

    def _advance_watermark(self, record: PredictionRecord) -> None:
        if record.sequence > self.watermark_sequence:
            self.watermark_sequence = int(record.sequence)
            self.watermark_event_id = str(record.event_id)
        if record.target_round > self.watermark_round_no and record.sequence == 0:
            self.watermark_round_no = int(record.target_round)

    def freeze(self, record: PredictionRecord, *, allow_overwrite: bool = False) -> bool:
        pkey = record.prediction_key().as_tuple()
        if pkey in self.settled_keys:
            self.mismatches.append({
                "kind": "freeze_after_settle",
                "panel": pkey[0],
                "event_id": pkey[1],
                "target_round": int(record.target_round),
                "ts": time.time(),
            })
            return False
        if pkey in self.pending and not allow_overwrite:
            self.mismatches.append({
                "kind": "duplicate_freeze_ignored",
                "panel": pkey[0],
                "event_id": pkey[1],
                "target_round": int(record.target_round),
                "ts": time.time(),
            })
            return False
        self.pending[pkey] = record
        self._index_pending(pkey, record)
        self._advance_watermark(record)
        if len(self.pending) > self.max_pending:
            oldest_key = min(
                self.pending.keys(),
                key=lambda k: (self.pending[k].sequence if self.pending[k].sequence > 0 else self.pending[k].target_round, self.pending[k].created_at),
            )
            dropped = self.pending.pop(oldest_key, None)
            if dropped is not None:
                self._unindex_pending(oldest_key, dropped)
                self.mismatches.append({
                    "kind": "evicted_unsettled",
                    "panel": oldest_key[0],
                    "event_id": oldest_key[1],
                    "target_round": int(dropped.target_round),
                    "ts": time.time(),
                })
        return True

    def freeze_once(self, record: PredictionRecord) -> bool:
        """
        Strict freeze semantics (Fix B):
        - New key: stores and returns True.
        - Exact same prediction payload: idempotent no-op, returns False.
        - Different payload for same (panel, event_id): raises ValueError.
        """
        pkey = record.prediction_key().as_tuple()
        existing = self.pending.get(pkey)
        if existing is not None:
            if existing.content_fingerprint() != record.content_fingerprint():
                self.mismatches.append({
                    "kind": "conflicting_prediction_freeze",
                    "panel": pkey[0],
                    "event_id": pkey[1],
                    "ts": time.time(),
                })
                raise ValueError(f"Conflicting prediction already frozen for {pkey}")
            return False
        return self.freeze(record)

    def get(self, key: PredictionKey) -> Optional[PredictionRecord]:
        return self.pending.get(key.as_tuple())

    def get_pending_prediction(self, event_id: str, panel: int = 1) -> Optional[PredictionRecord]:
        return self.pending.get((int(panel), str(event_id)))

    def peek(self, target_round: int, panel: int = 1, event_id: Optional[str] = None) -> Optional[PredictionRecord]:
        eid = self._resolve_event_id(int(panel), int(target_round), event_id)
        if eid is None:
            return None
        return self.pending.get((int(panel), eid))

    def _record_outcome_key(
        self,
        keys_set: Set[Tuple[int, str]],
        order_list: List[Tuple[int, str]],
        outcomes_map: Dict[Tuple[int, str], str],
        key: Tuple[int, str],
        outcome_fp: str,
    ) -> None:
        keys_set.add(key)
        order_list.append(key)
        outcomes_map[key] = outcome_fp
        if len(order_list) > self.max_settled_history:
            drop = order_list.pop(0)
            keys_set.discard(drop)
            outcomes_map.pop(drop, None)

    def consume_for_scoring(
        self,
        settled_round: int,
        *,
        event_id: Optional[str] = None,
        sequence: Optional[int] = None,
        panel: int = 1,
        outcome: Optional[Mapping[str, Any]] = None,
        require_p_hat: bool = True,
        pop_pending: bool = False,
    ) -> Optional[PredictionRecord]:
        """
        All-round prediction scoring stream (decoupled from wager settlement, R09).
        - Exact duplicate scoring submission returns None (idempotent).
        - Conflicting outcome for an already-scored key raises ValueError.
        """
        eid = self._resolve_event_id(int(panel), int(settled_round), event_id)
        if eid is None:
            return None
        key = (int(panel), eid)
        out_fp = _canonical_json_hash(outcome or {"round": int(settled_round)})

        if key in self.scored_keys:
            prev_fp = self._scored_outcomes.get(key)
            if prev_fp is not None and outcome is not None and prev_fp != out_fp:
                self.mismatches.append({
                    "kind": "conflicting_scoring_outcome",
                    "panel": key[0],
                    "event_id": key[1],
                    "ts": time.time(),
                })
                raise ValueError(f"Conflicting scoring outcome for {key}")
            self.mismatches.append({
                "kind": "duplicate_scoring_skipped",
                "panel": key[0],
                "event_id": key[1],
                "ts": time.time(),
            })
            return None

        record = self.pending.get(key)
        if record is None:
            self.mismatches.append({
                "kind": "missing_frozen_prediction_for_scoring",
                "panel": key[0],
                "event_id": key[1],
                "target_round": int(settled_round),
                "ts": time.time(),
            })
            return None
        validated = validate_settlement_pair(
            record,
            int(settled_round),
            event_id=(event_id if event_id is not None else None),
            sequence=sequence,
            require_p_hat=require_p_hat,
        )
        self._record_outcome_key(self.scored_keys, self._scored_order, self._scored_outcomes, key, out_fp)
        if pop_pending:
            self.pending.pop(key, None)
            self._unindex_pending(key, record)
        return validated

    def consume_for_settlement(
        self,
        settled_round: int,
        *,
        panel: int = 1,
        event_id: Optional[str] = None,
        sequence: Optional[int] = None,
        outcome: Optional[Mapping[str, Any]] = None,
        require_p_hat: bool = True,
    ) -> Optional[PredictionRecord]:
        """
        Single-consume settlement pairing keyed by (panel, event_id).
        Never falls back to latest fusion. Raises ValueError on conflicting outcome.
        """
        eid = self._resolve_event_id(int(panel), int(settled_round), event_id)
        if eid is None:
            return None
        key = (int(panel), eid)
        out_fp = _canonical_json_hash(outcome or {"round": int(settled_round)})

        if key in self.settled_keys:
            prev_fp = self._settled_outcomes.get(key)
            if prev_fp is not None and outcome is not None and prev_fp != out_fp:
                self.mismatches.append({
                    "kind": "conflicting_settlement_outcome",
                    "panel": key[0],
                    "event_id": key[1],
                    "ts": time.time(),
                })
                raise ValueError(f"Conflicting settlement outcome for {key}")
            self.mismatches.append({
                "kind": "duplicate_settlement_skipped",
                "panel": key[0],
                "event_id": key[1],
                "ts": time.time(),
            })
            return None
        record = self.pending.get(key)
        if record is None:
            self.mismatches.append({
                "kind": "missing_frozen_prediction",
                "panel": key[0],
                "event_id": key[1],
                "target_round": int(settled_round),
                "ts": time.time(),
            })
            return None
        try:
            validated = validate_settlement_pair(
                record,
                int(settled_round),
                event_id=(event_id if event_id is not None else None),
                sequence=sequence,
                require_p_hat=require_p_hat,
            )
        except Exception as exc:
            self.mismatches.append({
                "kind": "invalid_settlement_pair",
                "panel": key[0],
                "event_id": key[1],
                "target_round": int(settled_round),
                "error": str(exc),
                "ts": time.time(),
            })
            return None
        # Atomic in-memory transition: remove pending, unindex, record settled + outcome hash
        self.pending.pop(key, None)
        self._unindex_pending(key, record)
        self._record_outcome_key(self.settled_keys, self._settled_order, self._settled_outcomes, key, out_fp)
        return validated

    def consume_and_settle_atomically(
        self,
        key: PredictionKey,
        outcome: Mapping[str, Any],
        *,
        require_p_hat: bool = True,
    ) -> Dict[str, Any]:
        """
        Strict atomic transaction wrapper for PredictionKey + outcome dict:
        - Duplicate identical outcome returns {"status": "duplicate_idempotent", ...}
        - Conflicting outcome raises ValueError
        - Missing pending prediction raises LookupError
        """
        kt = key.as_tuple()
        out_fp = _canonical_json_hash(outcome)
        if kt in self.settled_keys:
            prev_fp = self._settled_outcomes.get(kt)
            if prev_fp is not None and prev_fp != out_fp:
                self.mismatches.append({
                    "kind": "conflicting_settlement_outcome",
                    "panel": kt[0],
                    "event_id": kt[1],
                    "ts": time.time(),
                })
                raise ValueError(f"Conflicting settlement outcome for {key}")
            return {"status": "duplicate_idempotent", "key": kt}

        record = self.pending.get(kt)
        if record is None:
            raise LookupError(f"No pending prediction for {key}")
        settled_round = int(outcome.get("target_round", outcome.get("round_no", record.target_round)))
        seq = outcome.get("sequence")
        validated = validate_settlement_pair(
            record,
            settled_round,
            event_id=key.event_id,
            sequence=(int(seq) if seq is not None else None),
            require_p_hat=require_p_hat,
        )
        self.pending.pop(kt, None)
        self._unindex_pending(kt, record)
        self._record_outcome_key(self.settled_keys, self._settled_order, self._settled_outcomes, kt, out_fp)
        return {
            "status": "settled",
            "prediction": validated,
            "outcome": dict(outcome),
            "outcome_fingerprint": out_fp,
        }

    def to_state(self) -> Dict[str, Any]:
        state_body = {
            "version": self.SCHEMA_VERSION,
            "watermark": {
                "sequence": self.watermark_sequence,
                "event_id": self.watermark_event_id,
                "round_no": self.watermark_round_no,
            },
            "pending": [
                rec.to_dict()
                for rec in sorted(self.pending.values(), key=lambda r: (r.panel, r.sequence, r.target_round, r.event_id))
            ],
            "settled_keys": [[p, eid] for p, eid in self._settled_order[-self.max_settled_history:]],
            "settled_outcomes": [[p, eid, self._settled_outcomes.get((p, eid), "")] for p, eid in self._settled_order[-self.max_settled_history:]],
            "scored_keys": [[p, eid] for p, eid in self._scored_order[-self.max_settled_history:]],
            "scored_outcomes": [[p, eid, self._scored_outcomes.get((p, eid), "")] for p, eid in self._scored_order[-self.max_settled_history:]],
            "mismatches_tail": self.mismatches[-100:],
        }
        state_body["checksum"] = _canonical_json_hash(state_body)
        return state_body

    def save(self, path: str) -> None:
        _atomic_write_json(path, self.to_state())

    def load(self, path: str) -> bool:
        if not path or not os.path.isfile(path):
            return False
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            self.mismatches.append({"kind": "corrupt_ledger_file", "path": path, "ts": time.time()})
            return False
        if not isinstance(data, dict):
            self.mismatches.append({"kind": "invalid_ledger_root", "path": path, "ts": time.time()})
            return False

        ver = data.get("version")
        if ver not in (1, 2):
            self.mismatches.append({"kind": "unsupported_ledger_version", "version": ver, "ts": time.time()})
            return False

        if ver == 2 and "checksum" in data:
            claimed = str(data.get("checksum") or "")
            body = {k: v for k, v in data.items() if k != "checksum"}
            actual = _canonical_json_hash(body)
            if claimed != actual:
                self.mismatches.append({
                    "kind": "ledger_checksum_mismatch",
                    "claimed": claimed,
                    "actual": actual,
                    "ts": time.time(),
                })
                return False

        new_pending: Dict[Tuple[int, str], PredictionRecord] = {}
        new_by_round: Dict[Tuple[int, int], List[str]] = {}
        try:
            for item in data.get("pending") or []:
                rec = PredictionRecord.from_dict(item)
                pkey = rec.prediction_key().as_tuple()
                new_pending[pkey] = rec
                rkey = (rec.panel, rec.target_round)
                lst = new_by_round.setdefault(rkey, [])
                if pkey[1] not in lst:
                    lst.append(pkey[1])
        except Exception as exc:
            self.mismatches.append({"kind": "corrupt_pending_record", "error": str(exc), "ts": time.time()})
            return False

        new_settled_order: List[Tuple[int, str]] = []
        new_settled_set: Set[Tuple[int, str]] = set()
        new_settled_outcomes: Dict[Tuple[int, str], str] = {}
        for row in data.get("settled_outcomes") or []:
            if isinstance(row, list) and len(row) == 3:
                key = (int(row[0]), str(row[1]))
                if key not in new_settled_set:
                    new_settled_set.add(key)
                    new_settled_order.append(key)
                    new_settled_outcomes[key] = str(row[2])
        for pair in data.get("settled_keys") or []:
            if isinstance(pair, list) and len(pair) == 2:
                eid = str(pair[1]) if ver == 2 else f"legacy_r{int(pair[1])}"
                key = (int(pair[0]), eid)
                if key not in new_settled_set:
                    new_settled_set.add(key)
                    new_settled_order.append(key)

        new_scored_order: List[Tuple[int, str]] = []
        new_scored_set: Set[Tuple[int, str]] = set()
        new_scored_outcomes: Dict[Tuple[int, str], str] = {}
        for row in data.get("scored_outcomes") or []:
            if isinstance(row, list) and len(row) == 3:
                key = (int(row[0]), str(row[1]))
                if key not in new_scored_set:
                    new_scored_set.add(key)
                    new_scored_order.append(key)
                    new_scored_outcomes[key] = str(row[2])
        for pair in data.get("scored_keys") or []:
            if isinstance(pair, list) and len(pair) == 2:
                key = (int(pair[0]), str(pair[1]))
                if key not in new_scored_set:
                    new_scored_set.add(key)
                    new_scored_order.append(key)

        # Commit atomically into instance state only after full validation passes
        self.pending = new_pending
        self._by_round = new_by_round
        self._settled_order = new_settled_order
        self.settled_keys = new_settled_set
        self._settled_outcomes = new_settled_outcomes
        self._scored_order = new_scored_order
        self.scored_keys = new_scored_set
        self._scored_outcomes = new_scored_outcomes
        wm = data.get("watermark") or {}
        if isinstance(wm, dict):
            self.watermark_sequence = int(wm.get("sequence", 0) or 0)
            self.watermark_event_id = str(wm.get("event_id", "") or "")
            self.watermark_round_no = int(wm.get("round_no", 0) or 0)
        self.mismatches = list(data.get("mismatches_tail") or [])
        return True
