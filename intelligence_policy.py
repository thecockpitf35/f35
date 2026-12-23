# -*- coding: utf-8 -*-
"""
intelligence_policy.py — Explicit activation policy, evidence schema,
7-step decision precedence contract, and authoritative T/M arbiter.

Boundary & Security Engineer / Temporal Systems Architect / Ledger Engineer
(Issues #3, #7, #8, #16, #17, #18):
- Isolates shadow-only fusion & intelligence modules from live CRA/stake/T-M decisions.
- Declares canonical evidence schema for every configured fusion module ID.
- Reconciles T/M proposals into one approved (T, M) pair and forbids mid-sequence M shrinkage.
- Provides a central 7-step decision precedence validator.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Tuple


POLICY_VERSION = "2.2.0"


class ModuleMode(str, Enum):
    ACTIVE = "ACTIVE"
    SHADOW = "SHADOW"
    DISABLED = "DISABLED"


@dataclass(frozen=True)
class EvidenceSpec:
    module_id: str
    producer: str
    consumer: str
    required_fields: Tuple[str, ...]
    max_staleness_rounds: int = 1
    critical: bool = False
    default_mode: ModuleMode = ModuleMode.SHADOW
    wired_in_live_manager: bool = True
    notes: str = ""


# Canonical registry mapping EVERY fusion weight ID to its producer/consumer/wiring status (Issues #7, #8).
CANONICAL_EVIDENCE_SCHEMA: Dict[str, EvidenceSpec] = {
    "A1_SPELL": EvidenceSpec(
        module_id="A1_SPELL",
        producer="betting_manager._intel_tick -> spell_engine.as_module_evidence",
        consumer="ModuleFusion.evidence_from_spell",
        required_fields=("module_id", "score", "confidence"),
        max_staleness_rounds=1,
        critical=False,
        default_mode=ModuleMode.SHADOW,
        wired_in_live_manager=True,
    ),
    "A3_NRO": EvidenceSpec(
        module_id="A3_NRO",
        producer="betting_manager._intel_tick -> engine.neural_optimizer (last_decision_snapshot + threshold heads)",
        consumer="ModuleFusion.evidence_from_nro",
        required_fields=("module_id", "score", "confidence"),
        max_staleness_rounds=1,
        critical=False,
        default_mode=ModuleMode.SHADOW,
        wired_in_live_manager=True,
        notes="Previously read nonexistent engine.last_nro / self.nro.last_output.",
    ),
    "A4_HAZARD": EvidenceSpec(
        module_id="A4_HAZARD",
        producer="betting_manager._intel_tick -> _last_hazard / hazard_engine.last_result",
        consumer="ModuleFusion.evidence_from_hazard",
        required_fields=("module_id", "score", "confidence"),
        max_staleness_rounds=1,
        critical=True,
        default_mode=ModuleMode.ACTIVE,
        wired_in_live_manager=True,
    ),
    "A5_TRAJECTORY": EvidenceSpec(
        module_id="A5_TRAJECTORY",
        producer="betting_manager._intel_tick -> _last_trajectory",
        consumer="ModuleFusion.evidence_from_trajectory",
        required_fields=("module_id", "score", "confidence"),
        max_staleness_rounds=1,
        critical=False,
        default_mode=ModuleMode.ACTIVE,
        wired_in_live_manager=True,
    ),
    "A6_WHALE": EvidenceSpec(
        module_id="A6_WHALE",
        producer="UNWIRED_IN_INTEL_TICK (helper ModuleFusion.evidence_from_whale exists)",
        consumer="ModuleFusion.evidence_from_whale",
        required_fields=("module_id", "score", "confidence"),
        max_staleness_rounds=1,
        critical=False,
        default_mode=ModuleMode.DISABLED,
        wired_in_live_manager=False,
        notes="Disabled by default until whale feed is explicitly emitted in _intel_tick.",
    ),
    "A7_OVERLOAD": EvidenceSpec(
        module_id="A7_OVERLOAD",
        producer="betting_manager._intel_tick -> overload_detector.get_status",
        consumer="ModuleFusion.evidence_from_overload",
        required_fields=("module_id", "score", "confidence"),
        max_staleness_rounds=1,
        critical=True,
        default_mode=ModuleMode.ACTIVE,
        wired_in_live_manager=True,
    ),
    "A9_P2_QUALITY": EvidenceSpec(
        module_id="A9_P2_QUALITY",
        producer="UNWIRED (no producer in betting_manager.py or module_fusion.py)",
        consumer="ModuleFusion.fuse (weight only)",
        required_fields=("module_id", "score", "confidence"),
        max_staleness_rounds=1,
        critical=False,
        default_mode=ModuleMode.DISABLED,
        wired_in_live_manager=False,
        notes="Configured weight without producer; excluded from active fusion mass.",
    ),
    "A10_EV": EvidenceSpec(
        module_id="A10_EV",
        producer="UNWIRED (no producer in betting_manager.py or module_fusion.py)",
        consumer="ModuleFusion.fuse (weight only)",
        required_fields=("module_id", "score", "confidence"),
        max_staleness_rounds=1,
        critical=False,
        default_mode=ModuleMode.DISABLED,
        wired_in_live_manager=False,
        notes="Configured weight without producer; excluded from active fusion mass.",
    ),
    "A11_GAP_OVERDUE": EvidenceSpec(
        module_id="A11_GAP_OVERDUE",
        producer="betting_manager._intel_tick -> gap_markov.as_evidences",
        consumer="ModuleFusion.evidence_from_gap_overdue",
        required_fields=("module_id", "score", "confidence"),
        max_staleness_rounds=1,
        critical=False,
        default_mode=ModuleMode.SHADOW,
        wired_in_live_manager=True,
    ),
    "A12_MARKOV": EvidenceSpec(
        module_id="A12_MARKOV",
        producer="betting_manager._intel_tick -> gap_markov.as_evidences",
        consumer="ModuleFusion.evidence_from_markov",
        required_fields=("module_id", "score", "confidence"),
        max_staleness_rounds=1,
        critical=False,
        default_mode=ModuleMode.SHADOW,
        wired_in_live_manager=True,
    ),
    "A13_TAIL_RENEWAL": EvidenceSpec(
        module_id="A13_TAIL_RENEWAL",
        producer="betting_manager._intel_tick -> tail_renewal.as_evidences",
        consumer="ModuleFusion.evidence_from_tail_renewal",
        required_fields=("module_id", "score", "confidence"),
        max_staleness_rounds=1,
        critical=False,
        default_mode=ModuleMode.SHADOW,
        wired_in_live_manager=True,
        notes="Wired in _intel_tick and explicitly declared in config_enhanced.yaml.",
    ),
}

CRITICAL_MODULE_IDS: Tuple[str, ...] = tuple(
    sorted(mid for mid, spec in CANONICAL_EVIDENCE_SCHEMA.items() if spec.critical)
)


@dataclass(frozen=True)
class IntelligencePolicy:
    """Single explicit activation boundary for intelligence outputs."""
    fusion_live_enabled: bool = False
    spell_live_enabled: bool = False
    online_learning_live_enabled: bool = False
    hunter_a_live_enabled: bool = False
    hunter_b_live_enabled: bool = False
    soft_knobs_use_shadow_fusion: bool = False
    require_critical_evidence: bool = False
    module_modes: Tuple[Tuple[str, str], ...] = field(default_factory=tuple)

    def mode_for(self, module_id: str) -> ModuleMode:
        override = dict(self.module_modes).get(module_id)
        if override is not None:
            try:
                return ModuleMode(str(override).upper())
            except ValueError:
                return ModuleMode.SHADOW
        spec = CANONICAL_EVIDENCE_SCHEMA.get(module_id)
        if spec is None:
            return ModuleMode.SHADOW
        if not spec.wired_in_live_manager:
            return ModuleMode.DISABLED
        if not self.fusion_live_enabled and spec.default_mode == ModuleMode.ACTIVE:
            return ModuleMode.SHADOW
        return spec.default_mode

    @classmethod
    def from_config(cls, config: Optional[Mapping[str, Any]]) -> "IntelligencePolicy":
        cfg = config if isinstance(config, Mapping) else {}
        intel = cfg.get("intelligence") if isinstance(cfg.get("intelligence"), Mapping) else {}
        fusion = intel.get("fusion") if isinstance(intel.get("fusion"), Mapping) else {}
        spell = intel.get("spell") if isinstance(intel.get("spell"), Mapping) else {}
        ol = intel.get("online_learning") if isinstance(intel.get("online_learning"), Mapping) else {}
        hunter = cfg.get("p2_hunter") if isinstance(cfg.get("p2_hunter"), Mapping) else {}

        fusion_enabled = bool(fusion.get("enabled", True))
        fusion_shadow = bool(fusion.get("shadow_mode", True))
        spell_enabled = bool(spell.get("enabled", True))
        spell_shadow = bool(spell.get("shadow_mode", True))
        ol_enabled = bool(ol.get("enabled", True))
        ol_shadow = bool(ol.get("shadow_mode", True))

        # Shadow ALWAYS wins over apply_* flags (fail-closed isolation).
        return cls(
            fusion_live_enabled=bool(fusion_enabled and not fusion_shadow),
            spell_live_enabled=bool(spell_enabled and not spell_shadow),
            online_learning_live_enabled=bool(ol_enabled and not ol_shadow),
            hunter_a_live_enabled=bool(hunter.get("enabled", False) and not hunter.get("shadow_mode", True)),
            hunter_b_live_enabled=bool(hunter.get("hunter_b_enabled", False) and not hunter.get("hunter_b_shadow_mode", True)),
            soft_knobs_use_shadow_fusion=False,
            require_critical_evidence=bool(fusion.get("require_critical_evidence", False)),
        )


def _finite_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return default
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return default
    return fv if math.isfinite(fv) else default


def validate_evidence(
    evidence: Mapping[str, Any],
    *,
    target_sequence: int,
    max_age: int,
    watermark_key: str = "observed_through_sequence",
) -> Tuple[bool, str]:
    """Fail-closed freshness check enforced at every evidence boundary (R01, R07)."""
    if not isinstance(evidence, Mapping):
        return False, "invalid_evidence_type"
    raw_sequence = evidence.get(watermark_key)
    if raw_sequence is None:
        return False, "missing_observation_watermark"
    if isinstance(raw_sequence, bool):
        return False, "invalid_observation_watermark"
    try:
        observed = int(raw_sequence)
        target = int(target_sequence)
    except (TypeError, ValueError):
        return False, "invalid_observation_watermark"
    if observed >= target:
        return False, "future_or_target_round_evidence"
    age = target - observed
    if age > max(0, int(max_age)):
        return False, "stale_evidence"
    return True, "accepted"


def _neutral_fusion_packet(reason: str, *, mode: str = ModuleMode.ACTIVE.value) -> Dict[str, Any]:
    return {
        "enabled": False,
        "mode": mode,
        "action_score": 0.0,
        "veto": False,
        "veto_reason": "",
        "p_hat": None,
        "probability_semantics": "none",
        "contributions": [],
        "reason": str(reason),
    }


def decision_fusion_packet(
    fusion: Optional[Mapping[str, Any]],
    policy: IntelligencePolicy,
    *,
    expected_round: Optional[int] = None,
    target_round: Optional[int] = None,
    max_staleness_rounds: int = 1,
    require_calibrated_probability: bool = False,
) -> Dict[str, Any]:
    """
    Boundary gate admitting fusion output into live decision / CRA / soft-knob paths.
    Rejects shadow, disabled, missing-watermark, invalid, future-dated, target-leaking,
    stale, non-finite, and (when required) uncalibrated packets BEFORE any decision effect.
    """
    if not policy.fusion_live_enabled:
        return _neutral_fusion_packet("fusion_shadow_only", mode=ModuleMode.SHADOW.value)
    if not isinstance(fusion, Mapping) or not fusion:
        return _neutral_fusion_packet("fusion_unavailable")

    # Explicit ordering & missing-watermark check BEFORE staleness math (issues2.txt P1)
    if expected_round is not None or target_round is not None:
        raw_round = fusion.get("observed_through_round")
        if raw_round is None:
            raw_round = fusion.get("round_no")
        if raw_round is None:
            return _neutral_fusion_packet("fusion_missing_round_metadata")
        if isinstance(raw_round, bool):
            return _neutral_fusion_packet("fusion_invalid_round")
        try:
            evidence_round = int(raw_round)
        except (TypeError, ValueError):
            return _neutral_fusion_packet("fusion_invalid_round")

        if target_round is not None:
            if isinstance(target_round, bool):
                return _neutral_fusion_packet("fusion_invalid_round")
            try:
                tgt = int(target_round)
            except (TypeError, ValueError):
                return _neutral_fusion_packet("fusion_invalid_round")
            if evidence_round >= tgt:
                return _neutral_fusion_packet(f"fusion_target_or_future_round(ev={evidence_round}>=tgt={tgt})")

        if expected_round is not None:
            if isinstance(expected_round, bool):
                return _neutral_fusion_packet("fusion_invalid_round")
            try:
                expected = int(expected_round)
            except (TypeError, ValueError):
                return _neutral_fusion_packet("fusion_invalid_round")
            if evidence_round > expected:
                return _neutral_fusion_packet(f"fusion_future_round(ev={evidence_round}>exp={expected})")
            if expected - evidence_round > max(0, int(max_staleness_rounds)):
                return _neutral_fusion_packet(f"fusion_stale(round={evidence_round},expected={expected})")

    score = _finite_float(fusion.get("action_score"))
    p_hat = _finite_float(fusion.get("p_hat"))
    if score is None or (p_hat is not None and not (0.0 <= p_hat <= 1.0)):
        return _neutral_fusion_packet("fusion_non_finite_or_invalid_prob")

    prob_sem = str(
        fusion.get("probability_semantics")
        or fusion.get("calibration_status")
        or "uncalibrated_sigmoid_heuristic"
    )
    if require_calibrated_probability and prob_sem != "calibrated":
        return _neutral_fusion_packet("not_a_calibrated_probability")

    if fusion.get("decision_eligible") is False:
        reason_detail = str(fusion.get("veto_reason") or "critical_evidence_or_no_contributors")
        return _neutral_fusion_packet(f"fusion_decision_ineligible:{reason_detail}")

    return {
        "enabled": True,
        "mode": ModuleMode.ACTIVE.value,
        "action_score": max(-1.0, min(1.0, score)),
        "veto": bool(fusion.get("veto", False)),
        "veto_reason": str(fusion.get("veto_reason", "") or ""),
        "p_hat": p_hat,
        "probability_semantics": prob_sem,
        "observed_through_round": fusion.get("observed_through_round", fusion.get("round_no")),
        "contributions": list(fusion.get("contributions") or []),
        "manifest": dict(fusion.get("manifest") or {}) if isinstance(fusion.get("manifest"), Mapping) else {},
        "reason": "fusion_promoted",
    }


@dataclass(frozen=True)
class TMProposal:
    source: str
    proposed_T: Optional[int] = None
    proposed_M: Optional[int] = None
    reason: str = ""
    priority: int = 10  # lower wins ties only when bounds allow; hard safety checks always run last


@dataclass(frozen=True)
class TMDecision:
    final_T: int
    final_M: int
    base_T: int
    base_M: int
    hist_max_cold: int
    coverage_required: int
    active_sequence: bool
    accepted_sources: Tuple[str, ...]
    rejected_changes: Tuple[Dict[str, Any], ...]
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "final_T": self.final_T,
            "final_M": self.final_M,
            "base_T": self.base_T,
            "base_M": self.base_M,
            "hist_max_cold": self.hist_max_cold,
            "coverage_required": self.coverage_required,
            "active_sequence": self.active_sequence,
            "accepted_sources": list(self.accepted_sources),
            "rejected_changes": list(self.rejected_changes),
            "reason": self.reason,
        }


class AuthoritativeTMPolicy:
    """
    Single arbiter reconciling T/M proposals from NRO, dynamic regime, spell hints,
    and cold monitor into one approved (T, M) pair (Issue #17).
    - Enforces bounds [t_min, t_max] and [m_min, m_max].
    - Enforces full cold-streak coverage M >= max(m_min, hist_max_cold - T + 1) when required.
    - NEVER shrinks M mid-sequence (or alters T mid-sequence if locked).
    """

    def __init__(
        self,
        *,
        base_T: int = 5,
        base_M: int = 11,
        t_range: Tuple[int, int] = (2, 7),
        m_range: Tuple[int, int] = (6, 12),
        hist_max_cold: int = 15,
        require_full_cover: bool = True,
        lock_during_sequence: bool = True,
    ):
        self.base_T = int(base_T)
        self.base_M = int(base_M)
        self.t_min, self.t_max = int(t_range[0]), int(t_range[1])
        self.m_min, self.m_max = int(m_range[0]), int(m_range[1])
        self.hist_max_cold = int(hist_max_cold)
        self.require_full_cover = bool(require_full_cover)
        self.lock_during_sequence = bool(lock_during_sequence)

    def required_m_for(self, T: int) -> int:
        return max(self.m_min, self.hist_max_cold - int(T) + 1)

    def reconcile(
        self,
        *,
        current_T: int,
        current_M: int,
        proposals: List[TMProposal],
        active_sequence: bool = False,
        locked_T: Optional[int] = None,
        locked_M: Optional[int] = None,
    ) -> TMDecision:
        cur_T = int(current_T)
        cur_M = int(current_M)
        accepted: List[str] = []
        rejected: List[Dict[str, Any]] = []

        if active_sequence and self.lock_during_sequence:
            eff_T = int(locked_T if locked_T is not None else cur_T)
            eff_M = int(locked_M if locked_M is not None else cur_M)
            for p in proposals:
                if (p.proposed_T is not None and int(p.proposed_T) != eff_T) or (
                    p.proposed_M is not None and int(p.proposed_M) != eff_M
                ):
                    rejected.append({
                        "source": p.source,
                        "proposed_T": p.proposed_T,
                        "proposed_M": p.proposed_M,
                        "reason": "rejected_active_sequence_lock",
                    })
            return TMDecision(
                final_T=eff_T,
                final_M=eff_M,
                base_T=self.base_T,
                base_M=self.base_M,
                hist_max_cold=self.hist_max_cold,
                coverage_required=self.required_m_for(eff_T),
                active_sequence=True,
                accepted_sources=tuple(),
                rejected_changes=tuple(rejected),
                reason="active_sequence_contract_locked",
            )

        target_T = cur_T
        target_M = cur_M
        for p in sorted(proposals, key=lambda x: x.priority):
            if p.proposed_T is not None:
                cand_T = max(self.t_min, min(self.t_max, int(p.proposed_T)))
                if cand_T != int(p.proposed_T):
                    rejected.append({
                        "source": p.source,
                        "proposed_T": p.proposed_T,
                        "reason": f"clamped_to_range[{self.t_min},{self.t_max}]->{cand_T}",
                    })
                if cand_T != target_T:
                    target_T = cand_T
                    accepted.append(f"{p.source}:T={cand_T}")
            if p.proposed_M is not None:
                cand_M = max(self.m_min, min(self.m_max, int(p.proposed_M)))
                if cand_M != int(p.proposed_M):
                    rejected.append({
                        "source": p.source,
                        "proposed_M": p.proposed_M,
                        "reason": f"clamped_to_range[{self.m_min},{self.m_max}]->{cand_M}",
                    })
                if active_sequence and cand_M < cur_M:
                    rejected.append({
                        "source": p.source,
                        "proposed_M": p.proposed_M,
                        "reason": f"rejected_mid_sequence_shrink({cand_M}<{cur_M})",
                    })
                elif cand_M != target_M:
                    target_M = cand_M
                    accepted.append(f"{p.source}:M={cand_M}")

        cov_req = self.required_m_for(target_T)
        if self.require_full_cover and target_M < cov_req:
            old_M = target_M
            target_M = min(self.m_max, cov_req)
            rejected.append({
                "source": "AUTHORITATIVE_TM_COVERAGE",
                "proposed_M": old_M,
                "reason": f"raised_for_full_cover(T={target_T},req={cov_req},clamped={target_M})",
            })
            if target_M < cov_req:
                # If m_max cannot cover hist_max_cold at target_T, raise T minimally until covered
                needed_T = max(self.t_min, self.hist_max_cold - target_M + 1)
                if needed_T <= self.t_max and needed_T > target_T:
                    rejected.append({
                        "source": "AUTHORITATIVE_TM_COVERAGE",
                        "proposed_T": target_T,
                        "reason": f"raised_T_for_cover({target_T}->{needed_T})",
                    })
                    target_T = needed_T
                    cov_req = self.required_m_for(target_T)

        if active_sequence and target_M < cur_M:
            rejected.append({
                "source": "AUTHORITATIVE_TM_NO_SHRINK",
                "proposed_M": target_M,
                "reason": f"floor_locked_at_cur_M({cur_M})",
            })
            target_M = cur_M

        return TMDecision(
            final_T=int(target_T),
            final_M=int(target_M),
            base_T=self.base_T,
            base_M=self.base_M,
            hist_max_cold=self.hist_max_cold,
            coverage_required=int(cov_req),
            active_sequence=bool(active_sequence),
            accepted_sources=tuple(accepted),
            rejected_changes=tuple(rejected),
            reason="reconciled",
        )


PRECEDENCE_STAGES: Tuple[str, ...] = (
    "1_validate_round_freshness_session",
    "2_prior_only_prediction",
    "3_strategy_eligibility",
    "4_proposed_stake_and_sequence_state",
    "5_cra_reserve_coverage_limits",
    "6_final_execution_gate",
    "7_persist_immutable_trace_and_publish",
)


def validate_precedence_order(executed_stages: List[str]) -> Tuple[bool, str]:
    """Verify that decision pipeline stages ran strictly in the declared 7-step order (Issue #16)."""
    if tuple(executed_stages) == PRECEDENCE_STAGES:
        return True, "ok"
    idx_map = {name: i for i, name in enumerate(PRECEDENCE_STAGES)}
    last_idx = -1
    for st in executed_stages:
        if st not in idx_map:
            return False, f"unknown_stage:{st}"
        if idx_map[st] <= last_idx:
            return False, f"out_of_order_stage:{st}"
        last_idx = idx_map[st]
    missing = [s for s in PRECEDENCE_STAGES if s not in executed_stages]
    if missing:
        return False, f"missing_stages:{','.join(missing)}"
    return True, "ok"


class EvaluationMode(str, Enum):
    DIAGNOSTIC = "diagnostic"
    VALIDATION = "validation"
    FINAL_OOS = "final_oos"


@dataclass(frozen=True)
class EvaluationReport:
    """Explicit evaluation gate contract separating diagnostic, validation, and final OOS runs (R10, R25, R26, R29)."""
    mode: EvaluationMode
    candidate_frozen: bool = False
    baseline_matched: bool = False
    temporal_integrity_passed: bool = False
    data_provenance_verified: bool = False
    minimum_sample_requirements_met: bool = False
    uncertainty_criteria_passed: bool = False
    risk_constraints_passed: bool = False
    holdout_untouched: bool = False
    sample_count: int = 0
    dataset_sha256: str = ""
    config_hash: str = ""
    notes: Tuple[str, ...] = field(default_factory=tuple)


def promotion_eligible(report: EvaluationReport) -> Tuple[bool, List[str]]:
    """Compute promotion eligibility strictly from verified report fields; returns (ok, blocking_reasons)."""
    blockers: List[str] = []
    if report.mode != EvaluationMode.FINAL_OOS:
        blockers.append(f"mode_not_final_oos:{report.mode.value}")
    if not report.candidate_frozen:
        blockers.append("candidate_not_frozen")
    if not report.baseline_matched:
        blockers.append("baseline_not_matched")
    if not report.temporal_integrity_passed:
        blockers.append("temporal_integrity_failed")
    if not report.data_provenance_verified:
        blockers.append("data_provenance_unverified")
    if not report.minimum_sample_requirements_met:
        blockers.append("minimum_sample_requirements_not_met")
    if not report.uncertainty_criteria_passed:
        blockers.append("uncertainty_criteria_not_passed")
    if not report.risk_constraints_passed:
        blockers.append("risk_constraints_not_passed")
    if not report.holdout_untouched:
        blockers.append("final_holdout_not_untouched")
    return (len(blockers) == 0), blockers


def startup_gate(
    config: Mapping[str, Any],
    validator_fn: Any,
    policy: Optional[IntelligencePolicy] = None,
    *,
    source_path: str = "<runtime>",
    block_on_errors: bool = True,
) -> Dict[str, Any]:
    """
    Runtime configuration startup gate (R14, R16, R18).
    Validates config via validator_fn, enforces shadow isolation and CRA authority invariants,
    and raises RuntimeError when block_on_errors=True and ERROR findings exist.
    """
    report = validator_fn(dict(config), source_path=source_path)
    errors = [f for f in getattr(report, "findings", []) if getattr(f, "severity", "") == "ERROR"]
    eff_policy = policy if policy is not None else IntelligencePolicy.from_config(config)

    # Verify shadow modules cannot actuate through policy object
    intel = config.get("intelligence") if isinstance(config.get("intelligence"), Mapping) else {}
    spell = intel.get("spell") if isinstance(intel.get("spell"), Mapping) else {}
    fusion = intel.get("fusion") if isinstance(intel.get("fusion"), Mapping) else {}
    if spell.get("shadow_mode", True) and eff_policy.spell_live_enabled:
        raise RuntimeError("Shadow isolation violation: spell_live_enabled=True while spell.shadow_mode=True")
    if fusion.get("shadow_mode", True) and eff_policy.fusion_live_enabled:
        raise RuntimeError("Shadow isolation violation: fusion_live_enabled=True while fusion.shadow_mode=True")

    cra = config.get("capital_risk_authority") if isinstance(config.get("capital_risk_authority"), Mapping) else {}
    if cra.get("abort_active_on_high") is True:
        raise RuntimeError("CRA sequence-lock violation: capital_risk_authority.abort_active_on_high must be False")

    if block_on_errors and errors:
        msg = "; ".join(f"{e.finding_id}: {e.observed}" for e in errors)
        raise RuntimeError(f"Unsafe configuration blocked at startup: {msg}")

    return {
        "valid": bool(getattr(report, "valid", len(errors) == 0)),
        "effective_config_hash": str(getattr(report, "effective_config_hash", "")),
        "error_count": len(errors),
        "error_ids": [str(getattr(e, "finding_id", "")) for e in errors],
        "warn_count": sum(1 for f in getattr(report, "findings", []) if getattr(f, "severity", "") == "WARN"),
        "policy": eff_policy,
    }


def live_execution_gate(
    config: Mapping[str, Any],
    validator_fn: Any,
    *,
    dry_run: bool,
    policy: Optional[IntelligencePolicy] = None,
    ledger_healthy: bool = True,
    override_authorization: Optional[Mapping[str, Any]] = None,
    now_ts: Optional[float] = None,
    source_path: str = "<live-action>",
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Execution-boundary safety gate (B4):
    - In dry_run mode, real live orders are ALWAYS blocked (returns allow_real_order=False).
    - Shadow-isolation and CRA sequence-lock violations can NEVER be overridden.
    - Silent env overrides (e.g. F35_ALLOW_CONFIG_ERRORS) are NOT accepted.
    - Config ERROR findings block live execution unless a non-expired, hash-bound,
      auditable override_authorization dict is supplied with authorized_by, ticket_id,
      reason, expires_at, and matching config_hash.
    """
    import time as _time
    eff_now = float(_time.time() if now_ts is None else now_ts)
    meta: Dict[str, Any] = {
        "dry_run": bool(dry_run),
        "ledger_healthy": bool(ledger_healthy),
        "override_used": False,
        "error_ids": [],
        "effective_config_hash": "",
    }
    if dry_run:
        return False, "dry_run_blocks_real_order", meta

    try:
        gate = startup_gate(
            config,
            validator_fn,
            policy=policy,
            source_path=source_path,
            block_on_errors=False,
        )
    except RuntimeError as exc:
        return False, f"hard_invariant_violation:{exc}", meta

    meta["effective_config_hash"] = gate["effective_config_hash"]
    meta["error_ids"] = list(gate.get("error_ids") or [])

    if not ledger_healthy:
        return False, "prediction_ledger_unhealthy", meta

    if gate["error_count"] > 0:
        if isinstance(override_authorization, Mapping):
            auth_by = str(override_authorization.get("authorized_by") or "").strip()
            ticket = str(override_authorization.get("ticket_id") or "").strip()
            reason = str(override_authorization.get("reason") or "").strip()
            cfg_hash = str(override_authorization.get("config_hash") or "").strip()
            try:
                expires_at = float(override_authorization.get("expires_at", 0.0) or 0.0)
            except (TypeError, ValueError):
                expires_at = 0.0
            if (
                auth_by
                and ticket
                and reason
                and cfg_hash == gate["effective_config_hash"]
                and expires_at > eff_now
            ):
                meta["override_used"] = True
                meta["override_audit"] = {
                    "authorized_by": auth_by,
                    "ticket_id": ticket,
                    "reason": reason,
                    "config_hash": cfg_hash,
                    "expires_at": expires_at,
                    "checked_at": eff_now,
                }
                return True, "authorized_override_live_allowed", meta
            return False, "invalid_or_expired_override_authorization", meta
        return False, f"config_errors_block_live({','.join(meta['error_ids'])})", meta

    return True, "live_gate_passed", meta


