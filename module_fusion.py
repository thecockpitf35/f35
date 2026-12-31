# -*- coding: utf-8 -*-
"""
Module Fusion — scored multi-evidence fusion for Armageddon Supreme.
====================================================================
Phase 2 additive layer. AGM remains sequence owner; CRA remains capital veto.

Each module returns:
  { module_id, score ∈ [-1,1], confidence ∈ [0,1], reason, tags? }

Fusion produces:
  action_score ∈ [-1,1]
  p_hat ≈ sigmoid(action_score)  (soft probability of favorable entry)
  reasons[] for signal_state / Telegram
  module_contributions[] for dashboard

Capital geometry ALWAYS outranks fusion: callers must still run CRA + full ladder check.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import tempfile
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from intelligence_policy import (
        CANONICAL_EVIDENCE_SCHEMA,
        CRITICAL_MODULE_IDS,
        POLICY_VERSION,
        IntelligencePolicy,
        ModuleMode,
        decision_fusion_packet,
    )
except Exception:
    CANONICAL_EVIDENCE_SCHEMA = {}
    CRITICAL_MODULE_IDS = ("A4_HAZARD", "A7_OVERLOAD")
    POLICY_VERSION = "2.2.0"
    IntelligencePolicy = None  # type: ignore
    ModuleMode = None  # type: ignore
    decision_fusion_packet = None  # type: ignore

logger = logging.getLogger("ModuleFusion")

WEIGHTS_SCHEMA_VERSION = 2

# Strictly wired canonical modules ONLY — unwired IDs (A6_WHALE, A9_P2_QUALITY, A10_EV)
# are intentionally excluded and must never receive default active weight mass.
DEFAULT_WEIGHTS: Dict[str, float] = {
    "A1_SPELL": 0.12,
    "A3_NRO": 0.13,
    "A4_HAZARD": 0.14,
    "A5_TRAJECTORY": 0.11,
    "A7_OVERLOAD": 0.14,
    "A11_GAP_OVERDUE": 0.12,
    "A12_MARKOV": 0.12,
    "A13_TAIL_RENEWAL": 0.12,
}

# Dashboard-calibrated geometric E[gap] anchors (p≈0.5); used when online hist is thin
DEFAULT_THEO_COLD_GAP: Dict[int, float] = {5: 121.8, 6: 239.4, 7: 470.9, 8: 926.0}
DEFAULT_THEO_HOT_GAP: Dict[int, float] = {2: 16.0}

# Empirical cold-to-hot next-streak distribution (dashboard Markov matrix row)
# P(next completed cold length | current cold length at decision)
DEFAULT_MARKOV_P_NEXT1: Dict[int, float] = {
    1: 0.503, 2: 0.486, 3: 0.546, 4: 0.526, 5: 0.518, 6: 0.515, 7: 0.533, 8: 0.481,
}

WEIGHTS_PATH = "analysis_report/fusion_weights.json"


def compute_weights_checksum(weights: Dict[str, float]) -> str:
    canonical = json.dumps(weights, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_valid_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def validate_persisted_weights_payload(
    data: Any,
    *,
    max_weight_bound: float = 0.40,
    max_markov_weight: float = 0.12,
    require_checksum: bool = True,
    require_version: bool = True,
) -> Tuple[bool, List[str], Dict[str, float]]:
    """
    Strictly validate a persisted fusion_weights.json payload (zero partial acceptance).
    Checks: dict schema, schema_version, SHA-256 checksum, canonical registry IDs,
    wired status, finite positive numeric bounds, and unit sum (tol=1e-3).
    """
    errors: List[str] = []
    if not isinstance(data, dict):
        return False, ["payload_not_a_dict"], {}

    if require_version:
        sv = data.get("schema_version")
        if sv != WEIGHTS_SCHEMA_VERSION:
            errors.append(f"invalid_or_missing_schema_version:{sv!r}(expected={WEIGHTS_SCHEMA_VERSION})")

    raw_w = data.get("weights")
    if not isinstance(raw_w, dict) or not raw_w:
        errors.append("missing_or_empty_weights_map")
        return False, errors, {}

    cleaned: Dict[str, float] = {}
    for k, v in raw_w.items():
        mid = str(k).strip()
        if not mid or mid not in CANONICAL_EVIDENCE_SCHEMA:
            errors.append(f"unknown_module_id_not_in_canonical_registry:{mid}")
            continue
        spec = CANONICAL_EVIDENCE_SCHEMA[mid]
        if not spec.wired_in_live_manager:
            errors.append(f"unwired_module_in_persisted_weights:{mid}")
            continue
        if not _is_valid_number(v):
            errors.append(f"non_numeric_or_non_finite_weight:{mid}={v!r}")
            continue
        fv = float(v)
        if fv <= 0.0:
            errors.append(f"non_positive_weight:{mid}={fv}")
            continue
        bound = min(float(max_weight_bound), float(max_markov_weight)) if mid == "A12_MARKOV" else float(max_weight_bound)
        if fv > bound + 1e-9:
            errors.append(f"weight_exceeds_bound:{mid}={fv}>{bound}")
            continue
        cleaned[mid] = fv

    if require_checksum:
        saved_cs = data.get("checksum")
        if not isinstance(saved_cs, str) or not saved_cs.strip():
            errors.append("missing_weights_checksum")
        else:
            expected_cs = compute_weights_checksum(raw_w)
            if saved_cs.strip() != expected_cs:
                errors.append("weights_checksum_mismatch")

    if not cleaned:
        errors.append("empty_valid_active_weight_set")
    else:
        w_sum = sum(cleaned.values())
        if not math.isfinite(w_sum) or abs(w_sum - 1.0) > 1e-3:
            errors.append(f"persisted_weights_sum_not_unit:{round(w_sum, 6)}")

    if errors:
        return False, errors, {}
    return True, [], cleaned


def _sigmoid(x: float) -> float:
    x = max(-20.0, min(20.0, x))
    return 1.0 / (1.0 + math.exp(-x))


@dataclass
class ModuleEvidence:
    module_id: str
    score: float = 0.0
    confidence: float = 0.0
    reason: str = ""
    tags: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)
    round_no: Optional[int] = None
    observed_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "module_id": self.module_id,
            "score": round(float(self.score), 4) if math.isfinite(float(self.score)) else None,
            "confidence": round(float(self.confidence), 4) if math.isfinite(float(self.confidence)) else None,
            "reason": self.reason,
            "tags": list(self.tags),
        }
        if self.round_no is not None:
            d["round_no"] = int(self.round_no)
        if self.observed_at is not None:
            d["observed_at"] = str(self.observed_at)
        if self.extra:
            d["extra"] = self.extra
        return d


CORRELATION_GROUPS: Dict[str, Tuple[str, ...]] = {
    "interarrival_overdue": ("A11_GAP_OVERDUE", "A12_MARKOV", "A13_TAIL_RENEWAL"),
    "risk_stress": ("A4_HAZARD", "A5_TRAJECTORY", "A7_OVERLOAD"),
    "adaptive_ml": ("A1_SPELL", "A3_NRO"),
}


def _module_correlation_group(module_id: str) -> str:
    for group_name, members in CORRELATION_GROUPS.items():
        if module_id in members:
            return group_name
    return "ungrouped"


def _apply_correlation_group_caps(
    weights: Dict[str, float],
    group_caps: Dict[str, float],
) -> Tuple[Dict[str, float], bool]:
    """
    Cap total normalized weight per correlation family and redistribute any excess
    proportionally across uncapped eligible families. Preserves sum == 1.0.
    No-op when group_caps is empty or no group exceeds its cap.
    """
    if not weights or not group_caps:
        return dict(weights), False
    total = sum(max(0.0, v) for v in weights.values())
    if total <= 1e-12:
        return dict(weights), False
    cur = {k: max(0.0, v) / total for k, v in weights.items()}

    groups: Dict[str, List[str]] = {}
    for mid in cur:
        groups.setdefault(_module_correlation_group(mid), []).append(mid)

    capped_groups = set()
    changed = False
    for _ in range(len(groups) + 2):
        excess = 0.0
        new_cap = False
        for gname, members in groups.items():
            if gname in capped_groups or gname not in group_caps:
                continue
            cap = float(group_caps[gname])
            g_sum = sum(cur[m] for m in members)
            if cap > 0.0 and g_sum > cap + 1e-9:
                scale = cap / g_sum
                for m in members:
                    cur[m] *= scale
                excess += (g_sum - cap)
                capped_groups.add(gname)
                new_cap = True
                changed = True
        if not new_cap or excess <= 1e-12:
            break
        free_members = [m for g, ms in groups.items() if g not in capped_groups for m in ms]
        free_sum = sum(cur[m] for m in free_members)
        if not free_members or free_sum <= 1e-12:
            break
        for m in free_members:
            cur[m] += excess * (cur[m] / free_sum)

    if not changed:
        return dict(weights), False
    renorm = sum(cur.values())
    if renorm > 1e-12:
        cur = {k: v / renorm for k, v in cur.items()}
    return cur, True


@dataclass
class FusionResult:
    action_score: float
    p_hat: float
    reasons: List[str]
    contributions: List[Dict[str, Any]]
    veto: bool
    veto_reason: str
    weights_used: Dict[str, float]
    timestamp: str
    shadow_mode: bool = False
    round_no: Optional[int] = None
    observed_through_round: Optional[int] = None
    event_id: Optional[str] = None
    target_event: str = "crash>=2.0x"
    calibration_status: str = "uncalibrated_sigmoid_heuristic"
    probability_semantics: str = "uncalibrated_sigmoid_heuristic"
    manifest: Dict[str, Any] = field(default_factory=dict)
    critical_missing: bool = False
    critical_missing_modules: List[str] = field(default_factory=list)
    decision_eligible: bool = False
    configured_modules: List[str] = field(default_factory=list)
    eligible_modules: List[str] = field(default_factory=list)
    contributing_modules: List[str] = field(default_factory=list)
    normalized_base_weights: Dict[str, float] = field(default_factory=dict)
    effective_config_hash: str = ""
    policy_version: str = POLICY_VERSION
    operating_mode: str = "SHADOW"
    watermarks: Dict[str, Optional[int]] = field(default_factory=dict)
    supporting_modules: List[str] = field(default_factory=list)
    conflicting_modules: List[str] = field(default_factory=list)
    neutral_modules: List[str] = field(default_factory=list)
    agreement_ratio: float = 1.0
    disagreement_score: float = 0.0
    conflict_damping_applied: bool = False
    correlation_group_weights: Dict[str, float] = field(default_factory=dict)
    correlation_damping_applied: bool = False
    veto_sources: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action_score": round(self.action_score, 4),
            "p_hat": round(self.p_hat, 4),
            "reasons": list(self.reasons),
            "contributions": list(self.contributions),
            "veto": self.veto,
            "veto_reason": self.veto_reason,
            "veto_sources": list(self.veto_sources),
            "weights_used": dict(self.weights_used),
            "normalized_base_weights": dict(self.normalized_base_weights),
            "configured_modules": list(self.configured_modules),
            "eligible_modules": list(self.eligible_modules),
            "contributing_modules": list(self.contributing_modules),
            "supporting_modules": list(self.supporting_modules),
            "conflicting_modules": list(self.conflicting_modules),
            "neutral_modules": list(self.neutral_modules),
            "agreement_ratio": round(self.agreement_ratio, 4),
            "disagreement_score": round(self.disagreement_score, 4),
            "conflict_damping_applied": bool(self.conflict_damping_applied),
            "correlation_group_weights": dict(self.correlation_group_weights),
            "correlation_damping_applied": bool(self.correlation_damping_applied),
            "timestamp": self.timestamp,
            "shadow_mode": bool(self.shadow_mode),
            "enabled": not bool(self.shadow_mode),
            "mode": self.operating_mode,
            "operating_mode": self.operating_mode,
            "probability_semantics": self.probability_semantics,
            "calibration_status": self.calibration_status,
            "round_no": self.round_no,
            "observed_through_round": self.observed_through_round,
            "event_id": self.event_id,
            "target_event": self.target_event,
            "manifest": dict(self.manifest),
            "critical_missing": bool(self.critical_missing),
            "critical_missing_modules": list(self.critical_missing_modules),
            "decision_eligible": bool(self.decision_eligible),
            "effective_config_hash": self.effective_config_hash,
            "policy_version": self.policy_version,
            "watermarks": dict(self.watermarks),
        }


class ModuleFusion:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = config or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.shadow_mode = bool(cfg.get("shadow_mode", False))
        self.min_confidence = float(cfg.get("min_confidence", 0.15))
        self.veto_score = float(cfg.get("veto_score", -0.55))
        self.entry_score = float(cfg.get("entry_score", 0.12))
        self.strict_registry = bool(cfg.get("strict_registry", False))
        self.use_persisted_weights = bool(cfg.get("use_persisted_weights", False))
        self.weights_path = str(cfg.get("weights_path") or WEIGHTS_PATH)
        self.max_persisted_weight = float(cfg.get("max_persisted_weight", 0.40))
        self.max_markov_weight = float(cfg.get("max_markov_weight", 0.12))
        self.weight_floor: Dict[str, float] = {}
        for _fk, _fv in (cfg.get("weight_floor") or {}).items():
            if _is_valid_number(_fv) and float(_fv) >= 0.0:
                self.weight_floor[str(_fk)] = float(_fv)
        self.correlation_group_caps: Dict[str, float] = {}
        for _gk, _gv in (cfg.get("correlation_group_caps") or {}).items():
            if _is_valid_number(_gv) and 0.0 < float(_gv) <= 1.0:
                self.correlation_group_caps[str(_gk)] = float(_gv)
        self.conflict_damping_factor = max(0.0, min(0.75, float(cfg.get("conflict_damping_factor", 0.0) or 0.0)))
        self.policy_version = POLICY_VERSION

        self.registry_errors: List[str] = []
        self.unwired_configured: List[str] = []
        self.last_weights_load_error: Optional[str] = None
        self.raw_configured_weights: Dict[str, Any] = {}
        self.active_configured_weights: Dict[str, float] = {}
        self.configured_modules: List[str] = []
        self.weights: Dict[str, float] = {}

        # Stage 0: No silent blending between DEFAULT_WEIGHTS and explicit YAML config.
        if "weights" in cfg and isinstance(cfg.get("weights"), dict):
            self.weights_source = "explicit_config"
            self.raw_configured_weights = dict(cfg["weights"])
        else:
            self.weights_source = "default_wired_only"
            self.raw_configured_weights = dict(DEFAULT_WEIGHTS)

        self._ingest_weight_map(self.raw_configured_weights)
        self.configured_modules = sorted(str(k).strip() for k in self.raw_configured_weights.keys() if str(k).strip())

        if self.strict_registry and self.registry_errors:
            raise ValueError(f"ModuleFusion strict_registry errors: {'; '.join(self.registry_errors)}")

        # Never silently overlay persisted files onto explicit config unless explicitly enabled.
        if self.use_persisted_weights:
            self._load_weights_file()

        self._normalize_weights()
        hash_payload = {
            "enabled": self.enabled,
            "shadow_mode": self.shadow_mode,
            "min_confidence": self.min_confidence,
            "veto_score": self.veto_score,
            "entry_score": self.entry_score,
            "weights_source": self.weights_source,
            "configured_weights": {str(k): str(v) for k, v in sorted(self.raw_configured_weights.items())},
            "policy_version": self.policy_version,
        }
        self.effective_config_hash = hashlib.sha256(
            json.dumps(hash_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]

        self.last_result: Optional[FusionResult] = None
        logger.info(
            f"[ModuleFusion] enabled={self.enabled} shadow={self.shadow_mode} "
            f"source={self.weights_source} hash={self.effective_config_hash} "
            f"weights={ {k: round(v, 3) for k, v in self.weights.items()} } "
            f"unwired={self.unwired_configured} registry_errors={len(self.registry_errors)}"
        )

    def _ingest_weight_map(self, raw_map: Dict[Any, Any]) -> None:
        """Strictly register ONLY canonical, wired, finite positive-weight modules."""
        self.active_configured_weights = {}
        self.registry_errors = []
        self.unwired_configured = []
        for k, v in raw_map.items():
            mid = str(k).strip()
            if not mid:
                self.registry_errors.append("empty_module_id")
                continue
            spec = CANONICAL_EVIDENCE_SCHEMA.get(mid)
            if spec is None:
                msg = f"unknown_module_id_not_in_canonical_registry:{mid}"
                self.registry_errors.append(msg)
                logger.error(f"[ModuleFusion] Rejected configured weight: {msg}")
                continue
            if not spec.wired_in_live_manager:
                self.unwired_configured.append(mid)
                logger.warning(f"[ModuleFusion] Unwired configured module disabled with zero weight: {mid}")
                continue
            if not _is_valid_number(v):
                msg = f"non_numeric_or_non_finite_weight:{mid}={v!r}"
                self.registry_errors.append(msg)
                logger.error(f"[ModuleFusion] Rejected configured weight: {msg}")
                continue
            fv = float(v)
            if fv <= 0.0:
                msg = f"non_positive_weight:{mid}={fv}"
                self.registry_errors.append(msg)
                logger.error(f"[ModuleFusion] Rejected configured weight: {msg}")
                continue
            self.active_configured_weights[mid] = fv
        self.weights = dict(self.active_configured_weights)

    def _load_weights_file(self, path: Optional[str] = None) -> bool:
        """
        Fail-closed atomic loader for persisted fusion_weights.json.
        Validates schema_version, checksum, canonical IDs, wired status, bounds, and unit sum
        BEFORE mutating self.weights (zero partial load on any error).
        """
        target = str(path or self.weights_path or WEIGHTS_PATH)
        if not os.path.isfile(target):
            self.last_weights_load_error = f"weights_file_not_found:{target}"
            return False
        try:
            with open(target, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            self.last_weights_load_error = f"weights_file_parse_error:{exc}"
            logger.error(f"[ModuleFusion] Persisted weights rejected ({self.last_weights_load_error}); retaining current weights")
            return False

        ok, errs, validated = validate_persisted_weights_payload(
            data,
            max_weight_bound=self.max_persisted_weight,
            max_markov_weight=self.max_markov_weight,
            require_checksum=True,
            require_version=True,
        )
        if not ok:
            self.last_weights_load_error = ";".join(errs)
            logger.error(
                f"[ModuleFusion] Persisted weights rejected ({self.last_weights_load_error}); "
                f"retaining current weights (zero partial mutation)"
            )
            return False

        self.active_configured_weights = dict(validated)
        self.weights = dict(validated)
        self.weights_source = "persisted_overlay"
        self.last_weights_load_error = None
        self._normalize_weights()
        return True

    def save_weights(self, path: Optional[str] = None) -> bool:
        target = str(path or self.weights_path or WEIGHTS_PATH)
        try:
            parent = os.path.dirname(os.path.abspath(target)) or "."
            os.makedirs(parent, exist_ok=True)
            norm = self._eligible_weights(self.weights.keys())
            if not norm:
                logger.error("[ModuleFusion] save_weights refused: empty valid weight set")
                return False
            payload = {
                "schema_version": WEIGHTS_SCHEMA_VERSION,
                "policy_version": self.policy_version,
                "weights": norm,
                "checksum": compute_weights_checksum(norm),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".tmp_fw_", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, target)
            except Exception:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                raise
            return True
        except Exception as e:
            logger.error(f"[ModuleFusion] save_weights fail: {e}")
            return False

    def _eligible_weights(self, eligible_ids: Iterable[str]) -> Dict[str, float]:
        """
        Stage 2 normalization: restrict strictly to canonical, wired, configured,
        finite positive-weight modules eligible for the current round.
        Never substitutes fallback defaults (e.g., 0.08).
        """
        valid: Dict[str, float] = {}
        for raw_id in eligible_ids:
            mid = str(raw_id).strip()
            spec = CANONICAL_EVIDENCE_SCHEMA.get(mid)
            if spec is None or not spec.wired_in_live_manager:
                continue
            if mid not in self.weights:
                continue
            raw_w = self.weights[mid]
            if not _is_valid_number(raw_w):
                continue
            fv = float(raw_w)
            if fv <= 0.0:
                continue
            valid[mid] = fv
        total = sum(valid.values())
        if total <= 1e-9 or not math.isfinite(total):
            return {}
        return {mid: w / total for mid, w in sorted(valid.items())}

    def _normalize_weights(self) -> None:
        self.weights = self._eligible_weights(self.weights.keys())

    def set_weight(self, module_id: str, value: float, clamp: Tuple[float, float] = (0.02, 0.40)) -> None:
        mid = str(module_id).strip()
        spec = CANONICAL_EVIDENCE_SCHEMA.get(mid)
        if spec is None:
            raise ValueError(f"unknown_module_id_not_in_canonical_registry:{mid}")
        if not spec.wired_in_live_manager:
            raise ValueError(f"unwired_module_cannot_receive_active_weight:{mid}")
        if not _is_valid_number(value):
            raise ValueError(f"non_numeric_or_non_finite_weight:{mid}={value!r}")
        lo, hi = clamp if isinstance(clamp, tuple) else (0.02, 0.40)
        self.weights[mid] = max(float(lo), min(float(hi), float(value)))
        self._normalize_weights()

    def fuse(
        self,
        evidences: List[Any],
        *,
        round_no: Optional[int] = None,
        event_id: Optional[str] = None,
        max_staleness_rounds: int = 1,
        policy: Optional[Any] = None,
        require_critical: bool = False,
        require_fresh_metadata: bool = False,
    ) -> FusionResult:
        """
        Two-stage fusion contract:
          Stage 1: Registry, wiring, finite/bounds, freshness, duplicate, and policy eligibility filtering.
          Stage 2: Exact normalization via _eligible_weights(eligible_ids) strictly over eligible contributors.
        """
        reasons: List[str] = []
        contribs: List[Dict[str, Any]] = []
        veto = False
        veto_reason = ""
        operating_mode = "DISABLED" if not self.enabled else ("SHADOW" if self.shadow_mode else "ACTIVE")
        manifest: Dict[str, Any] = {
            "accepted": [],
            "excluded": [],
            "missing": [],
            "stale": [],
            "rejected": [],
            "shadow_only": [],
            "disabled": [],
            "configured_modules": list(self.configured_modules),
            "configured_weights": {k: round(float(v), 6) for k, v in sorted(self.weights.items()) if _is_valid_number(v)},
            "eligible_modules": [],
            "contributing_modules": [],
            "normalized_base_weights": {},
            "confidence_adjusted_weights": {},
            "correlation_group_weights": {},
            "correlation_damping_applied": False,
            "supporting_modules": [],
            "conflicting_modules": [],
            "neutral_modules": [],
            "agreement_ratio": 1.0,
            "disagreement_score": 0.0,
            "conflict_damping_applied": False,
            "veto_sources": [],
            "critical_missing": [],
            "decision_eligible": False,
            "effective_config_hash": self.effective_config_hash,
            "policy_version": self.policy_version,
            "operating_mode": operating_mode,
            "round_no": round_no,
            "event_id": event_id,
            "watermarks": {},
        }

        if not self.enabled:
            res = FusionResult(
                action_score=0.0,
                p_hat=0.5,
                reasons=["[FUSION] disabled"],
                contributions=[],
                veto=False,
                veto_reason="",
                weights_used={},
                timestamp=datetime.now(timezone.utc).isoformat(),
                shadow_mode=bool(self.shadow_mode),
                round_no=round_no,
                observed_through_round=round_no,
                event_id=event_id,
                manifest=manifest,
                critical_missing=False,
                critical_missing_modules=[],
                decision_eligible=False,
                configured_modules=list(self.configured_modules),
                eligible_modules=[],
                contributing_modules=[],
                normalized_base_weights={},
                effective_config_hash=self.effective_config_hash,
                policy_version=self.policy_version,
                operating_mode=operating_mode,
                watermarks={},
            )
            self.last_result = res
            return res

        seen_ids = set()
        eligible_candidates: Dict[str, Tuple[ModuleEvidence, float, float, Any]] = {}
        watermarks: Dict[str, Optional[int]] = {}

        # ---------------- Stage 1: Validation & Eligibility ----------------
        for raw in evidences or []:
            try:
                if isinstance(raw, ModuleEvidence):
                    ev = raw
                elif isinstance(raw, dict):
                    mid = str(raw.get("module_id") or raw.get("id") or "").strip()
                    if not mid:
                        manifest["rejected"].append({"module_id": "UNK", "reason": "missing_module_id"})
                        continue
                    raw_score = raw.get("score")
                    raw_conf = raw.get("confidence")
                    if raw_score is None or raw_conf is None or isinstance(raw_score, bool) or isinstance(raw_conf, bool):
                        manifest["rejected"].append({"module_id": mid, "reason": "missing_score_or_confidence"})
                        continue
                    rno = raw.get("round_no")
                    if isinstance(rno, bool):
                        manifest["rejected"].append({"module_id": mid, "reason": "invalid_round_no"})
                        continue
                    ev = ModuleEvidence(
                        module_id=mid,
                        score=float(raw_score),
                        confidence=float(raw_conf),
                        reason=str(raw.get("reason") or ""),
                        tags=list(raw.get("tags") or []),
                        round_no=(None if rno is None else int(rno)),
                        observed_at=raw.get("observed_at"),
                        extra={k: v for k, v in raw.items() if k not in (
                            "module_id", "id", "score", "confidence", "reason", "tags", "round_no", "observed_at"
                        )},
                    )
                else:
                    manifest["rejected"].append({"module_id": "UNK", "reason": "invalid_evidence_type"})
                    continue
            except (TypeError, ValueError) as exc:
                mid_err = getattr(raw, "module_id", None) or (raw.get("module_id") if isinstance(raw, dict) else "UNK")
                manifest["rejected"].append({"module_id": str(mid_err or "UNK"), "reason": f"parse_error:{exc}"})
                continue

            mid = str(ev.module_id or "").strip()
            if not mid:
                manifest["rejected"].append({"module_id": "UNK", "reason": "empty_module_id"})
                continue

            # Strict canonical registry gate — never admit unknown IDs or substitute fallback weight
            spec = CANONICAL_EVIDENCE_SCHEMA.get(mid)
            if spec is None:
                manifest["rejected"].append({
                    "module_id": mid,
                    "round_no": ev.round_no,
                    "reason": "unknown_module_id_not_in_canonical_registry",
                })
                continue

            # Guard against NaN/Inf/bool BEFORE clamping
            if isinstance(ev.score, bool) or isinstance(ev.confidence, bool):
                manifest["rejected"].append({"module_id": mid, "reason": "non_numeric_score_or_conf"})
                continue
            try:
                raw_s = float(ev.score)
                raw_c = float(ev.confidence)
            except (TypeError, ValueError):
                manifest["rejected"].append({"module_id": mid, "reason": "non_numeric_score_or_conf"})
                continue
            if not math.isfinite(raw_s) or not math.isfinite(raw_c):
                manifest["rejected"].append({"module_id": mid, "reason": "non_finite_score_or_conf"})
                continue
            if raw_c < 0.0 or raw_c > 1.0:
                manifest["rejected"].append({"module_id": mid, "reason": f"confidence_out_of_range:{raw_c}"})
                continue

            # Duplicate guard within same round
            if mid in seen_ids:
                manifest["rejected"].append({"module_id": mid, "round_no": ev.round_no, "reason": "duplicate_module_evidence"})
                continue

            # Freshness check: missing watermark (when required), future lookahead, or stale
            staleness_lim = spec.max_staleness_rounds if spec is not None else max_staleness_rounds
            if require_fresh_metadata and ev.round_no is None:
                manifest["rejected"].append({
                    "module_id": mid,
                    "round_no": None,
                    "reason": "missing_observation_watermark",
                })
                continue
            if round_no is not None and ev.round_no is not None:
                age = int(round_no) - int(ev.round_no)
                if age < 0:
                    manifest["rejected"].append({
                        "module_id": mid,
                        "round_no": int(ev.round_no),
                        "reason": f"future_evidence_lookahead(ev={ev.round_no}>cur={round_no})",
                    })
                    continue
                if age > max(0, int(staleness_lim)):
                    manifest["stale"].append({
                        "module_id": mid,
                        "round_no": int(ev.round_no),
                        "reason": f"stale_age={age}>{staleness_lim}",
                    })
                    continue

            seen_ids.add(mid)
            watermarks[mid] = ev.round_no

            # Explicit unwired / disabled module gate (zero contribution)
            if not spec.wired_in_live_manager:
                manifest["disabled"].append({"module_id": mid, "round_no": ev.round_no, "reason": "unwired_or_disabled"})
                continue

            # Per-module mode gate if policy provided
            if policy is not None and hasattr(policy, "mode_for"):
                mode = policy.mode_for(mid)
                mode_val = mode.value if hasattr(mode, "value") else str(mode).upper()
                if mode_val == "DISABLED":
                    manifest["disabled"].append({"module_id": mid, "round_no": ev.round_no, "reason": "policy_disabled"})
                    continue
                if mode_val == "SHADOW" and not self.shadow_mode:
                    manifest["shadow_only"].append({
                        "module_id": mid,
                        "round_no": ev.round_no,
                        "score": round(max(-1.0, min(1.0, raw_s)), 4),
                        "confidence": round(raw_c, 4),
                        "reason": "policy_shadow_excluded",
                    })
                    continue

            # Configured positive weight check — NEVER fall back to 0.08
            cfg_w = self.weights.get(mid)
            if cfg_w is None or not _is_valid_number(cfg_w) or float(cfg_w) <= 0.0:
                manifest["disabled"].append({
                    "module_id": mid,
                    "round_no": ev.round_no,
                    "reason": "not_configured_or_non_positive_weight",
                })
                continue

            score = max(-1.0, min(1.0, raw_s))
            conf = max(0.0, min(1.0, raw_c))
            if conf < self.min_confidence and abs(score) < 0.05:
                manifest["excluded"].append({
                    "module_id": mid,
                    "round_no": ev.round_no,
                    "score": round(score, 4),
                    "confidence": round(conf, 4),
                    "reason": "below_min_confidence_neutral",
                })
                continue

            eligible_candidates[mid] = (ev, score, conf, spec)

        # ---------------- Stage 2: Exact Eligible-Set Normalization ----------------
        norm_base_weights = self._eligible_weights(eligible_candidates.keys())
        correlation_damping_applied = False
        if self.correlation_group_caps and norm_base_weights:
            norm_base_weights, correlation_damping_applied = _apply_correlation_group_caps(
                norm_base_weights,
                self.correlation_group_caps,
            )
        eligible_modules = sorted(eligible_candidates.keys())
        contributing_modules = sorted(norm_base_weights.keys())

        conf_raw: Dict[str, float] = {}
        for mid in contributing_modules:
            _, _, conf, _ = eligible_candidates[mid]
            conf_raw[mid] = norm_base_weights[mid] * max(conf, 0.05)
        conf_total = sum(conf_raw.values())
        conf_adj_weights: Dict[str, float] = (
            {mid: conf_raw[mid] / conf_total for mid in contributing_modules}
            if conf_total > 1e-9
            else {}
        )

        weighted_sum = 0.0
        supporting_modules: List[str] = []
        conflicting_modules: List[str] = []
        neutral_modules: List[str] = []
        pos_mass = 0.0
        neg_mass = 0.0
        veto_sources: List[str] = []
        corr_group_weights: Dict[str, float] = {}

        for mid in contributing_modules:
            ev, score, conf, spec = eligible_candidates[mid]
            nbw = norm_base_weights[mid]
            caw = conf_adj_weights[mid]
            contrib_val = score * caw
            weighted_sum += contrib_val
            grp = _module_correlation_group(mid)
            corr_group_weights[grp] = round(corr_group_weights.get(grp, 0.0) + caw, 6)

            if score >= 0.05:
                supporting_modules.append(mid)
                pos_mass += abs(contrib_val)
            elif score <= -0.05:
                conflicting_modules.append(mid)
                neg_mass += abs(contrib_val)
            else:
                neutral_modules.append(mid)

            contribs.append({
                "module_id": mid,
                "correlation_group": grp,
                "score": round(score, 4),
                "confidence": round(conf, 4),
                "normalized_base_weight": round(nbw, 6),
                "confidence_adjusted_weight": round(caw, 6),
                "weight": round(nbw, 6),
                "effective_weight": round(caw, 6),
                "contribution": round(contrib_val, 6),
                "reason": ev.reason,
                "tags": list(ev.tags),
                "round_no": ev.round_no,
            })
            manifest["accepted"].append({
                "module_id": mid,
                "correlation_group": grp,
                "round_no": ev.round_no,
                "score": round(score, 4),
                "confidence": round(conf, 4),
                "normalized_base_weight": round(nbw, 6),
                "confidence_adjusted_weight": round(caw, 6),
                "reason": "accepted",
            })
            if ev.reason:
                reasons.append(ev.reason)

            # Hard veto supremacy from hazard / overload style modules
            if mid in ("A4_HAZARD", "A7_OVERLOAD") and score <= -0.75 and conf >= 0.4:
                veto = True
                veto_sources.append(f"{mid}:{ev.reason or 'hard_veto'}")
                if not veto_reason:
                    veto_reason = ev.reason or f"{mid} hard veto"

        # Record missing / unwired canonical & configured modules explicitly in manifest
        all_tracked = set(self.configured_modules) | set(CANONICAL_EVIDENCE_SCHEMA.keys())
        for mid in sorted(all_tracked):
            if mid in seen_ids:
                continue
            spec = CANONICAL_EVIDENCE_SCHEMA.get(mid)
            if spec is None:
                manifest["rejected"].append({"module_id": mid, "reason": "unknown_module_id_not_in_canonical_registry"})
            elif not spec.wired_in_live_manager:
                manifest["disabled"].append({"module_id": mid, "reason": "no_live_producer"})
            elif mid in self.weights or spec.critical:
                manifest["missing"].append({
                    "module_id": mid,
                    "critical": bool(spec.critical),
                    "reason": "not_supplied",
                })

        # Critical evidence check covers ALL critical canonical modules regardless of YAML omission
        critical_missing_modules = sorted(
            mid for mid in CRITICAL_MODULE_IDS if mid not in eligible_candidates
        )
        critical_missing = len(critical_missing_modules) > 0

        # Contradiction / disagreement diagnostics
        total_dir_mass = pos_mass + neg_mass
        if total_dir_mass > 1e-9:
            disagreement_score = max(0.0, min(1.0, (2.0 * min(pos_mass, neg_mass)) / total_dir_mass))
            agreement_ratio = max(pos_mass, neg_mass) / total_dir_mass
        else:
            disagreement_score = 0.0
            agreement_ratio = 1.0

        action_score = weighted_sum if conf_adj_weights else 0.0
        conflict_damping_applied = False
        if self.conflict_damping_factor > 0.0 and disagreement_score > 0.0 and not veto:
            damp_mult = max(0.25, 1.0 - self.conflict_damping_factor * disagreement_score)
            action_score *= damp_mult
            conflict_damping_applied = True
        action_score = max(-1.0, min(1.0, action_score))
        p_hat = _sigmoid(action_score * 2.2)  # Uncalibrated heuristic stretch — NOT proven P(>=2x)

        decision_eligible = bool(
            self.enabled
            and len(contributing_modules) > 0
            and not (require_critical and critical_missing)
        )

        if require_critical and critical_missing:
            veto = True
            _cm_tag = f"missing_critical_evidence:{','.join(critical_missing_modules)}"
            veto_sources.append(_cm_tag)
            if not veto_reason:
                veto_reason = _cm_tag

        if action_score <= self.veto_score:
            veto = True
            _vs_tag = f"fused action_score={action_score:.3f} <= veto_threshold={self.veto_score}"
            veto_sources.append(_vs_tag)
            if not veto_reason:
                veto_reason = _vs_tag

        if not reasons:
            reasons.append("[FUSION] neutral / insufficient evidence")

        norm_base_rounded = {mid: round(norm_base_weights[mid], 6) for mid in contributing_modules}
        conf_adj_rounded = {mid: round(conf_adj_weights[mid], 6) for mid in contributing_modules}

        manifest["eligible_modules"] = eligible_modules
        manifest["contributing_modules"] = contributing_modules
        manifest["normalized_base_weights"] = norm_base_rounded
        manifest["confidence_adjusted_weights"] = conf_adj_rounded
        manifest["correlation_group_weights"] = corr_group_weights
        manifest["correlation_damping_applied"] = correlation_damping_applied
        manifest["supporting_modules"] = supporting_modules
        manifest["conflicting_modules"] = conflicting_modules
        manifest["neutral_modules"] = neutral_modules
        manifest["agreement_ratio"] = round(agreement_ratio, 4)
        manifest["disagreement_score"] = round(disagreement_score, 4)
        manifest["conflict_damping_applied"] = conflict_damping_applied
        manifest["veto_sources"] = veto_sources
        manifest["critical_missing"] = critical_missing_modules
        manifest["decision_eligible"] = decision_eligible
        manifest["watermarks"] = watermarks

        res = FusionResult(
            action_score=action_score,
            p_hat=p_hat,
            reasons=reasons[:24],
            contributions=contribs,
            veto=veto,
            veto_reason=veto_reason,
            weights_used=dict(norm_base_rounded),
            timestamp=datetime.now(timezone.utc).isoformat(),
            shadow_mode=bool(self.shadow_mode),
            round_no=round_no,
            observed_through_round=round_no,
            event_id=event_id,
            target_event="crash>=2.0x",
            calibration_status="uncalibrated_sigmoid_heuristic",
            probability_semantics="uncalibrated_sigmoid_heuristic",
            manifest=manifest,
            critical_missing=critical_missing,
            critical_missing_modules=critical_missing_modules,
            decision_eligible=decision_eligible,
            configured_modules=list(self.configured_modules),
            eligible_modules=eligible_modules,
            contributing_modules=contributing_modules,
            normalized_base_weights=norm_base_rounded,
            effective_config_hash=self.effective_config_hash,
            policy_version=self.policy_version,
            operating_mode=operating_mode,
            watermarks=watermarks,
            supporting_modules=supporting_modules,
            conflicting_modules=conflicting_modules,
            neutral_modules=neutral_modules,
            agreement_ratio=agreement_ratio,
            disagreement_score=disagreement_score,
            conflict_damping_applied=conflict_damping_applied,
            correlation_group_weights=corr_group_weights,
            correlation_damping_applied=correlation_damping_applied,
            veto_sources=veto_sources,
        )
        self.last_result = res
        if self.shadow_mode:
            logger.info(
                f"[ModuleFusion:shadow] score={action_score:.3f} p_hat={p_hat:.3f} "
                f"veto={veto} decision_eligible={decision_eligible} "
                f"contrib={len(contributing_modules)} missing={len(manifest['missing'])} "
                f"stale={len(manifest['stale'])} rejected={len(manifest['rejected'])}"
            )
        return res

    def to_decision_packet(self, policy: Optional[Any] = None, *, expected_round: Optional[int] = None) -> Dict[str, Any]:
        """Admit last_result through the explicit activation policy boundary."""
        raw = self.last_result.to_dict() if self.last_result is not None else None
        if policy is None and IntelligencePolicy is not None:
            policy = IntelligencePolicy(fusion_live_enabled=bool(self.enabled and not self.shadow_mode))
        if decision_fusion_packet is not None and policy is not None:
            return decision_fusion_packet(raw, policy, expected_round=expected_round)
        if not self.enabled or self.shadow_mode or raw is None or raw.get("decision_eligible") is False:
            return {"enabled": False, "action_score": 0.0, "veto": False, "p_hat": None, "contributions": [], "reason": "fusion_shadow_or_ineligible"}
        return raw

    # ---- helpers to build evidence from existing system objects ----

    @staticmethod
    def _extract_watermark(pkt: Dict[str, Any]) -> Optional[int]:
        for key in ("round_no", "observed_through_round", "observed_round", "last_round"):
            val = pkt.get(key)
            if val is not None and not isinstance(val, bool):
                try:
                    return int(val)
                except (TypeError, ValueError):
                    return None
        return None

    @staticmethod
    def evidence_from_spell(spell_packet: Dict[str, Any]) -> ModuleEvidence:
        stats = spell_packet.get("stats") if isinstance(spell_packet.get("stats"), dict) else {}
        wm = ModuleFusion._extract_watermark(spell_packet)
        if wm is None and stats:
            wm = ModuleFusion._extract_watermark(stats)
        return ModuleEvidence(
            module_id="A1_SPELL",
            score=float(spell_packet.get("score", 0.0) or 0.0),
            confidence=float(spell_packet.get("confidence", 0.0) or 0.0),
            reason=str(spell_packet.get("reason") or "[A1] spell"),
            tags=list(spell_packet.get("tags") or []),
            round_no=wm,
            extra={k: spell_packet.get(k) for k in (
                "would_inject", "would_lower_t", "suggested_t_floor", "inject_urgency", "stats"
            ) if k in spell_packet},
        )

    @staticmethod
    def evidence_from_hazard(hazard: Dict[str, Any]) -> ModuleEvidence:
        level = str(hazard.get("hazard_level", "NORMAL")).upper()
        score = 0.0
        if level in ("CRITICAL",):
            score = -0.95
        elif level in ("HIGH",):
            score = -0.7
        elif level in ("ELEVATED",):
            score = -0.35
        cov = float(hazard.get("capital_coverage_ratio", 999) or 999)
        if cov < 1.2:
            score = min(score, -0.6)
        return ModuleEvidence(
            module_id="A4_HAZARD",
            score=score,
            confidence=0.7 if level != "NORMAL" else 0.3,
            reason=f"[A4] hazard={level} cov={cov:.2f}",
            tags=[level],
            round_no=ModuleFusion._extract_watermark(hazard),
        )

    @staticmethod
    def evidence_from_trajectory(traj: Dict[str, Any]) -> ModuleEvidence:
        state = str(traj.get("state", "NORMAL")).upper()
        risk = float(traj.get("risk_score", 0.0) or 0.0)
        score = -min(1.0, risk)
        if state in ("CRITICAL", "EXTREME"):
            score = min(score, -0.8)
        return ModuleEvidence(
            module_id="A5_TRAJECTORY",
            score=score,
            confidence=0.55,
            reason=f"[A5] trajectory={state} risk={risk:.2f}",
            tags=[state],
            round_no=ModuleFusion._extract_watermark(traj),
        )

    @staticmethod
    def evidence_from_whale(whale_count: int = 0, whale_delta: int = 0) -> ModuleEvidence:
        # Soft confirm only — never strong alone
        score = 0.0
        if whale_count >= 2:
            score = 0.25
        elif whale_count >= 1:
            score = 0.12
        if whale_delta > 0:
            score = min(0.35, score + 0.1)
        return ModuleEvidence(
            module_id="A6_WHALE",
            score=score,
            confidence=0.35 if whale_count else 0.15,
            reason=f"[A6] whales={whale_count} Δ={whale_delta}",
            tags=["WHALE"] if whale_count else ["NO_WHALE"],
        )

    @staticmethod
    def evidence_from_overload(overload: Dict[str, Any]) -> ModuleEvidence:
        score = 0.0
        th_map = overload.get("thresholds") if isinstance(overload.get("thresholds"), dict) else {}
        thr = float(overload.get("threshold", th_map.get("surprise", 0.85)) or 0.85)
        val = float(overload.get("score", overload.get("overload", overload.get("combined_score", 0.0))) or 0.0)
        cluster = bool(overload.get("cluster", overload.get("is_overloaded", False)))
        if val >= thr or cluster:
            score = -0.8
        elif val >= thr * 0.75:
            score = -0.4
        return ModuleEvidence(
            module_id="A7_OVERLOAD",
            score=score,
            confidence=0.6 if abs(score) > 0.3 else 0.25,
            reason=f"[A7] overload={val:.2f} thr={thr:.2f} cluster={cluster}",
            tags=["CLUSTER"] if cluster else [],
            round_no=ModuleFusion._extract_watermark(overload),
        )

    @staticmethod
    def evidence_from_nro(nro: Dict[str, Any]) -> ModuleEvidence:
        # NRO may expose mae, class, p_ge_2x
        p = float(nro.get("p_ge_2x", nro.get("prob_ge_2x", 0.5)) or 0.5)
        mae = float(nro.get("mae", 0.05) or 0.05)
        score = max(-1.0, min(1.0, (p - 0.5) * 2.0))
        conf = max(0.15, min(0.85, 1.0 - mae * 8.0))
        return ModuleEvidence(
            module_id="A3_NRO",
            score=score,
            confidence=conf,
            reason=f"[A3] NRO p_ge_2x={p:.3f} mae={mae:.4f}",
            tags=[str(nro.get("class", "NRO"))],
            round_no=ModuleFusion._extract_watermark(nro),
        )

    @staticmethod
    def evidence_from_gap_overdue(
        live_expected: Dict[str, Any],
        *,
        overdue_soft: float = 1.5,
        overdue_strong: float = 2.5,
        round_no: Optional[int] = None,
    ) -> ModuleEvidence:
        """
        Soft Live/Expected flags for cold classes 5–8 and hot class 2.
        Positive score when a class is overdue (ratio high) — soft ± on p_hat only.
        Never a hard T override (memoryless spike proof).
        """
        cold = live_expected.get("cold") if isinstance(live_expected.get("cold"), dict) else {}
        hot = live_expected.get("hot") if isinstance(live_expected.get("hot"), dict) else {}
        max_ratio = 0.0
        best_tag = ""
        for k, meta in (cold or {}).items():
            try:
                r = float((meta or {}).get("live_expected_ratio", 0.0) or 0.0)
            except Exception:
                r = 0.0
            if r > max_ratio:
                max_ratio = r
                best_tag = f"C{k}"
        hot2_r = 0.0
        try:
            hot2_r = float((hot.get(2) or hot.get("2") or {}).get("live_expected_ratio", 0.0) or 0.0)
        except Exception:
            hot2_r = 0.0
        if hot2_r > max_ratio:
            max_ratio = hot2_r
            best_tag = "H2"

        score = 0.0
        conf = 0.25
        if max_ratio >= overdue_strong:
            score = min(0.55, 0.25 + 0.15 * (max_ratio - overdue_strong))
            conf = 0.55
        elif max_ratio >= overdue_soft:
            score = 0.18
            conf = 0.40
        elif 0 < max_ratio < 0.5:
            # recently seen class — mild caution only
            score = -0.08
            conf = 0.25

        wm = int(round_no) if round_no is not None else ModuleFusion._extract_watermark(live_expected)
        return ModuleEvidence(
            module_id="A11_GAP_OVERDUE",
            score=score,
            confidence=conf,
            reason=f"[A11] gap L/E max={max_ratio:.2f}x tag={best_tag or 'none'}",
            tags=[best_tag] if best_tag else ["GAP_NEUTRAL"],
            round_no=wm,
            extra={"live_expected": live_expected, "max_ratio": max_ratio},
        )

    @staticmethod
    def evidence_from_markov(
        current_cold: int,
        p_next1: float,
        *,
        threshold: float = 0.52,
        round_no: Optional[int] = None,
    ) -> ModuleEvidence:
        """
        Soft Markov prior: after short cold, P(next streak length=1) ~55%.
        Maps only to size_mult soft hint — never skips full M cover.
        """
        p = max(0.0, min(1.0, float(p_next1 or 0.5)))
        c = int(current_cold or 0)
        score = 0.0
        conf = 0.30
        if c >= 2:
            # favorable near-break geometry
            if p >= threshold:
                score = min(0.40, (p - 0.5) * 2.0)
                conf = 0.50
            else:
                score = -0.10
                conf = 0.35
        return ModuleEvidence(
            module_id="A12_MARKOV",
            score=score,
            confidence=conf,
            reason=f"[A12] markov cold={c} P(next=1)={p:.3f}",
            tags=[f"COLD{c}"],
            round_no=(int(round_no) if round_no is not None else None),
            extra={"p_next1": p, "current_cold": c, "size_hint": 1.0 if p >= threshold else 0.85},
        )



    @staticmethod
    def evidence_from_tail_renewal(
        packet: Dict[str, Any],
        z_soft: float = 1.0,
        z_strong: float = 1.75,
        *,
        round_no: Optional[int] = None,
    ) -> "ModuleEvidence":
        """Soft score from high-mult inter-arrival z-scores. Never hard-veto."""
        try:
            zmax = float(packet.get("z_max", 0.0) or 0.0)
            due = bool(packet.get("due", False))
            theta = packet.get("due_theta")
            gap = packet.get("due_gap")
        except Exception:
            zmax, due, theta, gap = 0.0, False, None, None
        score = 0.0
        conf = 0.25
        reason = "tail_renewal neutral"
        if zmax >= z_strong:
            score = min(0.85, 0.35 + 0.25 * (zmax - z_strong))
            conf = min(0.85, 0.45 + 0.15 * (zmax - z_strong))
            reason = f"tail_due θ={theta} z={zmax:.2f} gap={gap}"
        elif zmax >= z_soft:
            score = 0.20
            conf = 0.40
            reason = f"tail_soft θ={theta} z={zmax:.2f} gap={gap}"
        elif zmax <= -1.0:
            score = -0.15
            conf = 0.35
            reason = f"tail_early z={zmax:.2f}"
        wm = int(round_no) if round_no is not None else ModuleFusion._extract_watermark(packet)
        return ModuleEvidence(
            module_id="A13_TAIL_RENEWAL",
            score=float(score),
            confidence=float(conf),
            reason=reason,
            tags=["tail", "renewal", "soft"],
            round_no=wm,
            extra={"z_max": zmax, "due": due, "theta": theta, "gap": gap},
        )


class GapMarkovTracker:
    """
    Online cold/hot run tracker for Live/Expected ratios and Markov soft prior.
    Additive; does not alter AGM T/M.
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = config or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.threshold = float(cfg.get("cold_threshold", 2.0) or 2.0)
        self.cold_classes = [int(x) for x in (cfg.get("cold_classes") or [5, 6, 7, 8])]
        self.hot_classes = [int(x) for x in (cfg.get("hot_classes") or [2])]
        self.overdue_soft = float(cfg.get("overdue_soft", 1.5) or 1.5)
        self.overdue_strong = float(cfg.get("overdue_strong", 2.5) or 2.5)
        self.markov_p_thr = float(cfg.get("markov_p_next1_threshold", 0.52) or 0.52)
        self.theo_cold = dict(DEFAULT_THEO_COLD_GAP)
        for k, v in (cfg.get("theoretical_cold_gap") or {}).items():
            try:
                self.theo_cold[int(k)] = float(v)
            except Exception:
                pass
        self.theo_hot = dict(DEFAULT_THEO_HOT_GAP)
        for k, v in (cfg.get("theoretical_hot_gap") or {}).items():
            try:
                self.theo_hot[int(k)] = float(v)
            except Exception:
                pass
        self.n = 0
        self.current_cold = 0
        self.current_hot = 0
        self.cold_counts: Dict[int, int] = {}
        self.hot_counts: Dict[int, int] = {}
        self.last_seen_cold: Dict[int, int] = {}
        self.last_seen_hot: Dict[int, int] = {}
        self._transition_to_1: Dict[int, int] = {}  # cold_len -> times next was length 1
        self._transition_n: Dict[int, int] = {}
        self._prev_break_len: Optional[int] = None
        self._last_round_no: Optional[int] = None

    def update(self, crash: float, round_no: int = 0) -> None:
        if not self.enabled:
            return
        self.n += 1
        idx = int(round_no) if round_no else self.n
        self._last_round_no = int(round_no) if round_no else None
        try:
            cval = float(crash)
        except Exception:
            return
        if cval < self.threshold:
            if self.current_hot > 0:
                Lh = self.current_hot
                self.hot_counts[Lh] = self.hot_counts.get(Lh, 0) + 1
                self.last_seen_hot[Lh] = idx
                self.current_hot = 0
            self.current_cold += 1
        else:
            if self.current_cold > 0:
                Lc = self.current_cold
                self.cold_counts[Lc] = self.cold_counts.get(Lc, 0) + 1
                self.last_seen_cold[Lc] = idx
                # Markov: previous break → this break length relation is coarse;
                # track whether THIS completed cold length was 1 after a prior break
                if self._prev_break_len is not None:
                    prev = int(self._prev_break_len)
                    self._transition_n[prev] = self._transition_n.get(prev, 0) + 1
                    if Lc == 1:
                        self._transition_to_1[prev] = self._transition_to_1.get(prev, 0) + 1
                self._prev_break_len = Lc
                self.current_cold = 0
            self.current_hot += 1

    def live_expected_packet(self) -> Dict[str, Any]:
        cold: Dict[int, Dict[str, float]] = {}
        for k in self.cold_classes:
            theo = float(self.theo_cold.get(k, 2 ** (k + 2)))
            last = int(self.last_seen_cold.get(k, 0) or 0)
            live_gap = max(0, self.n - last) if last > 0 else 0
            ratio = (live_gap / theo) if theo > 1e-9 and last > 0 else 0.0
            cold[k] = {
                "live_gap": float(live_gap),
                "theoretical_gap": theo,
                "live_expected_ratio": round(ratio, 4),
                "count": int(self.cold_counts.get(k, 0)),
            }
        hot: Dict[int, Dict[str, float]] = {}
        for k in self.hot_classes:
            theo = float(self.theo_hot.get(k, 16.0))
            last = int(self.last_seen_hot.get(k, 0) or 0)
            live_gap = max(0, self.n - last) if last > 0 else 0
            ratio = (live_gap / theo) if theo > 1e-9 and last > 0 else 0.0
            hot[k] = {
                "live_gap": float(live_gap),
                "theoretical_gap": theo,
                "live_expected_ratio": round(ratio, 4),
                "count": int(self.hot_counts.get(k, 0)),
            }
        pkt: Dict[str, Any] = {"cold": cold, "hot": hot, "n": self.n, "current_cold": self.current_cold}
        if self._last_round_no is not None:
            pkt["round_no"] = int(self._last_round_no)
        return pkt

    def p_next1(self, cold_len: Optional[int] = None) -> float:
        c = int(cold_len if cold_len is not None else self.current_cold)
        # Prefer online estimate when enough samples
        n = int(self._transition_n.get(c, 0) or 0)
        if n >= 12:
            return float(self._transition_to_1.get(c, 0)) / float(n)
        return float(DEFAULT_MARKOV_P_NEXT1.get(c, 0.50))

    def as_evidences(self, *, round_no: Optional[int] = None) -> List[ModuleEvidence]:
        if not self.enabled:
            return []
        wm = int(round_no) if round_no is not None else self._last_round_no
        pkt = self.live_expected_packet()
        evs = [
            ModuleFusion.evidence_from_gap_overdue(
                pkt,
                overdue_soft=self.overdue_soft,
                overdue_strong=self.overdue_strong,
                round_no=wm,
            ),
            ModuleFusion.evidence_from_markov(
                self.current_cold,
                self.p_next1(),
                threshold=self.markov_p_thr,
                round_no=wm,
            ),
        ]
        return evs

    def size_mult_hint(self) -> float:
        p = self.p_next1()
        if self.current_cold >= 2 and p >= self.markov_p_thr:
            return 1.0
        if self.current_cold >= 2:
            return 0.85
        return 1.0


class TailRenewalTracker:
    """
    Inter-arrival tracker for extreme multipliers (renewal / 'harmonic' layer).
    Additive only — does not alter AGM T/M. Feeds fusion + P2-Hunter soft arm.
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = config or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.thetas = [float(x) for x in (cfg.get("thetas") or [10.0, 20.0, 50.0])]
        self.z_soft = float(cfg.get("z_soft", 1.0) or 1.0)
        self.z_strong = float(cfg.get("z_strong", 1.75) or 1.75)
        self.min_samples = int(cfg.get("min_samples", 8) or 8)
        self.prior_mu = {10.0: 10.3, 20.0: 35.0, 50.0: 100.0}  # rough E[gap] anchors
        for k, v in (cfg.get("prior_mu") or {}).items():
            try:
                self.prior_mu[float(k)] = float(v)
            except Exception:
                pass
        self.n = 0
        self.last_idx: Dict[float, Optional[int]] = {t: None for t in self.thetas}
        self.gaps: Dict[float, List[float]] = {t: [] for t in self.thetas}
        self._last_packet: Dict[str, Any] = {}
        self._last_round_no: Optional[int] = None

    def update(self, crash: float, round_no: int = 0) -> Dict[str, Any]:
        if not self.enabled:
            return {}
        self.n += 1
        idx = int(round_no) if round_no else self.n
        self._last_round_no = int(round_no) if round_no else None
        try:
            cval = float(crash)
        except Exception:
            return self._last_packet
        for th in self.thetas:
            if cval >= th:
                prev = self.last_idx.get(th)
                if prev is not None and idx > prev:
                    gap = float(idx - prev)
                    hist = self.gaps.setdefault(th, [])
                    hist.append(gap)
                    if len(hist) > 500:
                        del hist[: len(hist) - 500]
                self.last_idx[th] = idx
        self._last_packet = self.packet(round_no=idx)
        return self._last_packet

    def _stats(self, th: float) -> Tuple[float, float, int]:
        hist = self.gaps.get(th) or []
        n = len(hist)
        if n >= self.min_samples:
            mu = sum(hist) / n
            var = sum((x - mu) ** 2 for x in hist) / max(1, n - 1)
            sig = math.sqrt(max(var, 1e-6))
            return mu, max(sig, 1.0), n
        mu = float(self.prior_mu.get(th, 20.0))
        return mu, max(mu * 0.5, 3.0), n

    def packet(self, round_no: int = 0) -> Dict[str, Any]:
        idx = int(round_no) if round_no else self.n
        zs = {}
        gaps = {}
        for th in self.thetas:
            prev = self.last_idx.get(th)
            gap = float(idx - prev) if prev is not None else None
            mu, sig, n = self._stats(th)
            if gap is None:
                z = 0.0
            else:
                z = (gap - mu) / sig
            zs[str(th)] = round(z, 3)
            gaps[str(th)] = None if gap is None else int(gap)
        z_max = max(zs.values()) if zs else 0.0
        due_theta = None
        due_gap = None
        for th in self.thetas:
            if zs.get(str(th), 0.0) >= self.z_soft:
                if due_theta is None or zs[str(th)] > zs.get(str(due_theta), -999):
                    due_theta = th
                    due_gap = gaps.get(str(th))
        pkt: Dict[str, Any] = {
            "z_max": float(z_max),
            "z_by_theta": zs,
            "gap_by_theta": gaps,
            "due": bool(z_max >= self.z_soft),
            "due_theta": due_theta,
            "due_gap": due_gap,
            "n": self.n,
            "z_soft": self.z_soft,
            "z_strong": self.z_strong,
        }
        if round_no:
            pkt["round_no"] = int(round_no)
        elif self._last_round_no is not None:
            pkt["round_no"] = int(self._last_round_no)
        self._last_packet = pkt
        return pkt

    def as_evidences(self, *, round_no: Optional[int] = None) -> List[ModuleEvidence]:
        if not self.enabled:
            return []
        wm = int(round_no) if round_no is not None else self._last_round_no
        pkt = self._last_packet or self.packet()
        return [ModuleFusion.evidence_from_tail_renewal(pkt, self.z_soft, self.z_strong, round_no=wm)]

    def hunter_due(self, z_min: Optional[float] = None) -> bool:
        z_min = float(z_min if z_min is not None else self.z_soft)
        pkt = self._last_packet or self.packet()
        return float(pkt.get("z_max", 0.0) or 0.0) >= z_min

