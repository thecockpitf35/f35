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


ENTRY_WINDOW_POLICY_VERSION = "EW-1.0.0"


def _simple_ema_series(values: List[float], span: int) -> List[float]:
    if not values:
        return []
    alpha = 2.0 / (float(max(1, span)) + 1.0)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(alpha * float(v) + (1.0 - alpha) * out[-1])
    return out


def compute_researched_feature_digest(
    crashes: List[float],
    *,
    w: int = 20,
    clip_cap: float = 10.0,
    h2_window: int = 20,
    boxcar_status: Optional[Mapping[str, Any]] = None,
    round_no: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Strictly causal digest of F35's existing researched entry/regime features
    aligned with ma_wave_study.py, triangle_acd.py, and boxcar_recovery_engine.py.
    Uses ONLY crashes[0..end] (zero lookahead). Read-only advisory telemetry.
    """
    clean: List[float] = []
    for x in crashes or []:
        try:
            fx = float(x)
            if math.isfinite(fx) and fx >= 1.0:
                clean.append(fx)
        except (TypeError, ValueError):
            continue

    n = len(clean)
    if n == 0:
        return {
            "round_no": round_no,
            "samples": 0,
            "ready": False,
            "boxcar": dict(boxcar_status) if isinstance(boxcar_status, Mapping) else None,
        }

    w_eff = max(2, int(w))
    h2_w = max(4, int(h2_window))
    cap = max(2.0, float(clip_cap))
    log2_s = [math.log2(x) for x in clean]
    clip_s = [min(x, cap) for x in clean]

    # MA(W) raw vs clipped vs log2 + one-step causal slopes
    tail_now = clean[-w_eff:]
    tail_prev = clean[-(w_eff + 1) : -1] if n > w_eff else clean[:-1]
    clip_now = clip_s[-w_eff:]
    clip_prev = clip_s[-(w_eff + 1) : -1] if n > w_eff else clip_s[:-1]
    log2_now = log2_s[-w_eff:]
    log2_prev = log2_s[-(w_eff + 1) : -1] if n > w_eff else log2_s[:-1]

    ma_raw = sum(tail_now) / len(tail_now)
    ma_raw_prev = (sum(tail_prev) / len(tail_prev)) if tail_prev else ma_raw
    ma_clip = sum(clip_now) / len(clip_now)
    ma_clip_prev = (sum(clip_prev) / len(clip_prev)) if clip_prev else ma_clip
    ma_log2 = sum(log2_now) / len(log2_now)
    ma_log2_prev = (sum(log2_prev) / len(log2_prev)) if log2_prev else ma_log2

    ma_raw_slope = ma_raw - ma_raw_prev
    ma_clip_slope = ma_clip - ma_clip_prev
    ma_log2_slope = ma_log2 - ma_log2_prev
    ma20_below_2x = bool(ma_raw < 2.0)
    log2_submerged = bool(ma_log2 < math.log2(2.0))
    plateau_divergence = bool(n >= min(10, w_eff) and ma_raw > 2.0 and (ma_log2 <= math.log2(2.0) + 0.05 or ma_clip <= 2.0))

    # Fast/slow EMA on log2(crash) matching ma_wave_study.compute_backbone_bundle
    ema_fast_s = _simple_ema_series(log2_s, max(4, w_eff // 2))
    ema_slow_s = _simple_ema_series(log2_s, max(w_eff, 2 * w_eff))
    ef = ema_fast_s[-1]
    es = ema_slow_s[-1]
    ef_prev = ema_fast_s[-2] if n >= 2 else ef
    es_prev = ema_slow_s[-2] if n >= 2 else es
    spread = ef - es
    spread_prev = ef_prev - es_prev
    if spread_prev <= 0.0 and spread > 0.0:
        ema_cross = "BULL_CROSS"
    elif spread_prev >= 0.0 and spread < 0.0:
        ema_cross = "BEAR_CROSS"
    elif spread > 0.0:
        ema_cross = "BULL"
    elif spread < 0.0:
        ema_cross = "BEAR"
    else:
        ema_cross = "NEUTRAL"

    # Submerged turn-up & backbone recovery
    submerged_turn_up = bool(n >= 4 and log2_submerged and ma_log2_slope > 0.0)
    backbone_recovery = bool(submerged_turn_up and spread >= spread_prev)

    # Cold/hot streaks & shock cluster (<= 1.20x)
    cold_streak = 0
    for x in reversed(clean):
        if x < 2.0:
            cold_streak += 1
        else:
            break
    hot_streak = 0
    for x in reversed(clean):
        if x >= 2.0:
            hot_streak += 1
        else:
            break
    shock_streak = 0
    for x in reversed(clean):
        if x <= 1.20:
            shock_streak += 1
        else:
            break
    recent_hot_window = clean[-min(10, n) :]
    hot_count_recent = sum(1 for x in recent_hot_window if x >= 2.0)

    # H2 (>= 2.0x hit rate) & causal compression/decay from local rolling peak
    hits2 = [1.0 if x >= 2.0 else 0.0 for x in clean]
    h2_rates: List[float] = []
    if n >= h2_w:
        # Compute trailing rolling rates over last h2_w windows to detect local peak decay
        start_idx = max(h2_w - 1, n - h2_w)
        for i in range(start_idx, n):
            seg_i = hits2[i - h2_w + 1 : i + 1]
            h2_rates.append(sum(seg_i) / float(h2_w))
    else:
        h2_rates.append(sum(hits2) / float(n))
    h2_rate_recent = h2_rates[-1]
    h2_peak_recent = max(h2_rates)
    h2_decay_from_peak = max(0.0, h2_peak_recent - h2_rate_recent)

    boxcar_summary = None
    if isinstance(boxcar_status, Mapping):
        act = boxcar_status.get("active_plateau") if isinstance(boxcar_status.get("active_plateau"), Mapping) else None
        boxcar_summary = {
            "in_plateau": bool(boxcar_status.get("in_plateau", False)),
            "plateau_duration": int(act.get("duration_rounds", 0) or 0) if act else 0,
            "plateau_median": act.get("median_level") if act else None,
            "pending_recovery_count": int(boxcar_status.get("pending_recovery_count", 0) or 0),
            "right_censored_non_recoveries": int(boxcar_status.get("right_censored_non_recoveries", 0) or 0),
            "median_recovery_rounds": boxcar_status.get("median_recovery_rounds"),
            "betting_permission": False,
        }

    return {
        "round_no": round_no,
        "samples": n,
        "ready": n >= min(10, w_eff),
        "ma20_raw": round(ma_raw, 4),
        "ma20_clipped": round(ma_clip, 4),
        "ma20_log2": round(ma_log2, 4),
        "ma20_slope_raw": round(ma_raw_slope, 4),
        "ma20_slope_clipped": round(ma_clip_slope, 4),
        "ma20_log2_slope": round(ma_log2_slope, 4),
        "ma20_below_2x": ma20_below_2x,
        "ma20_plateau_divergence": plateau_divergence,
        "ema_fast_log2": round(ef, 4),
        "ema_slow_log2": round(es, 4),
        "ema_spread_log2": round(spread, 4),
        "ema_cross": ema_cross,
        "submerged_turn_up": submerged_turn_up,
        "backbone_recovery": backbone_recovery,
        "cold_streak": cold_streak,
        "hot_streak": hot_streak,
        "hot_count_recent": hot_count_recent,
        "shock_streak": shock_streak,
        "shock_cluster_2plus": shock_streak >= 2,
        "h2_rate_recent": round(h2_rate_recent, 4),
        "h2_peak_recent": round(h2_peak_recent, 4),
        "h2_decay_from_peak": round(h2_decay_from_peak, 4),
        "boxcar": boxcar_summary,
    }


def martingale_ladder_cost(
    base_stake: float,
    steps: int,
    *,
    target_multiplier: float = 2.0,
) -> Tuple[float, float]:
    """
    Compute cumulative stake cost and step growth factor for a recovery ladder.
    For target_multiplier == 2.0, step factor is 2.0x.
    For adverse sub-2.0x targets (e.g. 1.80x), net profit per win is (t - 1),
    so break-even escalation factor is t / (t - 1) > 2.0x, compounding faster!
    """
    u = max(0.0, float(base_stake))
    m = max(1, int(steps))
    t = max(1.05, float(target_multiplier))
    factor = t / (t - 1.0)
    total = 0.0
    cur = u
    for _ in range(m):
        total += cur
        cur *= factor
    return round(total, 4), round(factor, 4)


@dataclass
class EntryWindowState:
    window_id: str = ""
    policy_version: str = ENTRY_WINDOW_POLICY_VERSION
    status: str = "IDLE"  # IDLE | OPEN | CLOSED
    bet_index: int = 0
    max_bets: int = 3
    started_round: Optional[int] = None
    last_round: Optional[int] = None
    cumulative_exposure: float = 0.0
    consecutive_losses: int = 0
    entry_score_anchor: Optional[float] = None
    end_reason: str = ""
    rationale: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "window_id": self.window_id,
            "policy_version": self.policy_version,
            "status": self.status,
            "bet_index": int(self.bet_index),
            "max_bets": int(self.max_bets),
            "started_round": self.started_round,
            "last_round": self.last_round,
            "cumulative_exposure": round(float(self.cumulative_exposure), 2),
            "consecutive_losses": int(self.consecutive_losses),
            "entry_score_anchor": (
                round(float(self.entry_score_anchor), 4)
                if self.entry_score_anchor is not None
                else None
            ),
            "end_reason": self.end_reason,
            "rationale": self.rationale,
        }


class EntryWindowPolicy:
    """
    Bounded candidate entry-window policy (1–5 bets max).
    Reassesses eligibility, deterioration, hard vetoes, loss/drawdown/exposure
    caps, and sub-2x martingale feasibility before every candidate bet.
    Advisory/gating helper: never bypasses CRA, shadow isolation, or execution gates.
    """

    def __init__(self, config: Optional[Mapping[str, Any]] = None) -> None:
        cfg = dict(config or {})
        self.policy_version = ENTRY_WINDOW_POLICY_VERSION
        self.enabled = bool(cfg.get("enabled", False))
        self.shadow_mode = bool(cfg.get("shadow_mode", True))
        _raw_max_bets = cfg.get("max_bets", 3)
        self.max_bets = max(1, min(5, 3 if _raw_max_bets is None else int(_raw_max_bets)))
        _raw_max_rounds = cfg.get("max_window_rounds", 6)
        self.max_window_rounds = max(self.max_bets, 6 if _raw_max_rounds is None else int(_raw_max_rounds))
        _raw_max_losses = cfg.get("max_consecutive_losses", 3)
        self.max_consecutive_losses = max(1, 3 if _raw_max_losses is None else int(_raw_max_losses))
        _raw_exp = cfg.get("max_exposure_frac", 0.35)
        self.max_exposure_frac = max(0.05, min(1.0, 0.35 if _raw_exp is None else float(_raw_exp)))
        _raw_dd = cfg.get("max_drawdown_frac", 0.35)
        self.max_drawdown_frac = max(0.05, min(0.95, 0.35 if _raw_dd is None else float(_raw_dd)))
        _raw_det = cfg.get("max_score_deterioration", 0.30)
        self.max_score_deterioration = max(0.05, 0.30 if _raw_det is None else float(_raw_det))
        _raw_res = cfg.get("reserve_floor_kes", 5.0)
        self.reserve_floor_kes = max(0.0, 5.0 if _raw_res is None else float(_raw_res))
        self._seq = 0
        self.state = EntryWindowState(max_bets=self.max_bets)

    def _close(self, reason: str, rationale: str) -> None:
        self.state.status = "CLOSED"
        self.state.end_reason = reason
        self.state.rationale = rationale

    def _open_new(self, round_no: int, score: float) -> None:
        self._seq += 1
        self.state = EntryWindowState(
            window_id=f"EW-{round_no}-{self._seq}",
            policy_version=self.policy_version,
            status="OPEN",
            bet_index=0,
            max_bets=self.max_bets,
            started_round=int(round_no),
            last_round=int(round_no),
            cumulative_exposure=0.0,
            consecutive_losses=0,
            entry_score_anchor=float(score),
            end_reason="",
            rationale="window_opened",
        )

    def assess(
        self,
        *,
        round_no: int,
        proposed_stake: float,
        balance: float,
        drawdown_pct: float = 0.0,
        fusion_score: float = 0.0,
        hard_veto: bool = False,
        veto_reason: str = "",
        cra_allow_new_sequence: bool = True,
        shock_cluster: bool = False,
        ladder_steps: int = 1,
        target_multiplier: float = 2.0,
        has_candidate_signal: bool = False,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Reassess whether the next candidate bet (1..max_bets) is allowed."""
        bal = max(0.0, float(balance or 0.0))
        stake = max(0.0, float(proposed_stake or 0.0))
        spendable = max(0.0, bal - self.reserve_floor_kes)
        score = float(fusion_score or 0.0) if math.isfinite(float(fusion_score or 0.0)) else 0.0
        dd = max(0.0, float(drawdown_pct or 0.0))

        # Hard veto / CRA / survival checks ALWAYS outrank positive signal or active window
        if hard_veto:
            if self.state.status == "OPEN":
                self._close("HARD_VETO", veto_reason or "hard_veto")
            return False, f"HARD_VETO:{veto_reason or 'fusion_or_risk_veto'}", self.state.to_dict()
        if not cra_allow_new_sequence and self.state.bet_index == 0:
            if self.state.status == "OPEN":
                self._close("CRA_BLOCKED", "cra_denied_new_sequence")
            return False, "CRA_DENIED_NEW_SEQUENCE", self.state.to_dict()
        if dd >= self.max_drawdown_frac:
            if self.state.status == "OPEN":
                self._close("MAX_DRAWDOWN", f"dd={dd:.3f}>={self.max_drawdown_frac:.3f}")
            return False, f"MAX_DRAWDOWN:{dd:.3f}", self.state.to_dict()
        if shock_cluster:
            if self.state.status == "OPEN":
                self._close("SHOCK_CLUSTER", "consecutive_shocks_le_1.20x")
            return False, "SHOCK_CLUSTER_BLOCK", self.state.to_dict()

        if self.state.status == "OPEN":
            if self.state.bet_index >= self.max_bets:
                self._close("BET_LIMIT", f"reached_max_bets={self.max_bets}")
                return False, f"WINDOW_BET_LIMIT:{self.max_bets}", self.state.to_dict()
            if self.state.started_round is not None and (int(round_no) - int(self.state.started_round)) >= self.max_window_rounds:
                self._close("DURATION_LIMIT", f"exceeded_rounds={self.max_window_rounds}")
                return False, f"WINDOW_DURATION_LIMIT:{self.max_window_rounds}", self.state.to_dict()
            if self.state.consecutive_losses >= self.max_consecutive_losses:
                self._close("CONSECUTIVE_LOSS_LIMIT", f"losses={self.state.consecutive_losses}")
                return False, f"WINDOW_LOSS_LIMIT:{self.state.consecutive_losses}", self.state.to_dict()
            if (
                self.state.entry_score_anchor is not None
                and score < (self.state.entry_score_anchor - self.max_score_deterioration)
            ):
                self._close(
                    "EVIDENCE_DETERIORATION",
                    f"score={score:.3f}<anchor={self.state.entry_score_anchor:.3f}-{self.max_score_deterioration:.2f}",
                )
                return False, "WINDOW_EVIDENCE_DETERIORATION", self.state.to_dict()

        if not has_candidate_signal:
            return False, "NO_CANDIDATE_SIGNAL", self.state.to_dict()

        # Exposure & adverse sub-2x martingale ladder feasibility check
        max_exp = spendable * self.max_exposure_frac
        if (self.state.cumulative_exposure + stake) > max_exp + 1e-9:
            if self.state.status == "OPEN":
                self._close("EXPOSURE_LIMIT", f"cum={self.state.cumulative_exposure + stake:.2f}>cap={max_exp:.2f}")
            return False, f"WINDOW_EXPOSURE_LIMIT:{self.state.cumulative_exposure + stake:.2f}>{max_exp:.2f}", self.state.to_dict()

        ladder_cost, growth_factor = martingale_ladder_cost(
            stake,
            max(1, int(ladder_steps)),
            target_multiplier=target_multiplier,
        )
        if ladder_cost > spendable + 1e-9:
            if self.state.status == "OPEN":
                self._close("LADDER_INSOLVENT", f"cost={ladder_cost:.2f}>spendable={spendable:.2f}")
            meta = self.state.to_dict()
            meta["ladder_cost"] = ladder_cost
            meta["growth_factor"] = growth_factor
            return False, f"SUB2X_LADDER_INSOLVENT:{ladder_cost:.2f}>{spendable:.2f}(factor={growth_factor:.2f}x)", meta

        if self.state.status != "OPEN":
            self._open_new(round_no, score)

        next_idx = self.state.bet_index + 1
        meta = self.state.to_dict()
        meta["candidate_bet_index"] = next_idx
        meta["ladder_cost"] = ladder_cost
        meta["growth_factor"] = growth_factor
        return True, f"ALLOW_WINDOW_BET_{next_idx}_OF_{self.max_bets}", meta

    def record_entry(self, *, round_no: int, stake: float) -> None:
        if self.state.status == "OPEN":
            self.state.bet_index = min(self.max_bets, self.state.bet_index + 1)
            self.state.last_round = int(round_no)
            self.state.cumulative_exposure = round(self.state.cumulative_exposure + max(0.0, float(stake or 0.0)), 4)

    def record_settlement(self, *, won: bool, round_no: int) -> None:
        if self.state.status != "OPEN":
            return
        self.state.last_round = int(round_no)
        if won:
            self._close("WIN_COMPLETED", f"settled_win_at_bet_{self.state.bet_index}")
        else:
            self.state.consecutive_losses += 1
            if self.state.consecutive_losses >= self.max_consecutive_losses:
                self._close("CONSECUTIVE_LOSS_LIMIT", f"losses={self.state.consecutive_losses}")
            elif self.state.bet_index >= self.max_bets:
                self._close("BET_LIMIT", f"reached_max_bets={self.max_bets}")



