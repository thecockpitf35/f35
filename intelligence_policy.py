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
        notes="Present in DEFAULT_WEIGHTS and _intel_tick, absent from config_enhanced.yaml.",
    ),
}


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


def decision_fusion_packet(
    fusion: Optional[Mapping[str, Any]],
    policy: IntelligencePolicy,
    *,
    expected_round: Optional[int] = None,
    max_staleness_rounds: int = 1,
) -> Dict[str, Any]:
    """
    Boundary gate admitting fusion output into live decision / CRA / soft-knob paths.
    Shadow, disabled, stale, malformed, or non-finite packets are neutralized to zero effect.
    """
    if not policy.fusion_live_enabled:
        return {
            "enabled": False,
            "mode": ModuleMode.SHADOW.value,
            "action_score": 0.0,
            "veto": False,
            "veto_reason": "",
            "p_hat": None,
            "contributions": [],
            "reason": "fusion_shadow_only",
        }
    if not isinstance(fusion, Mapping) or not fusion:
        return {
            "enabled": False,
            "mode": ModuleMode.ACTIVE.value,
            "action_score": 0.0,
            "veto": False,
            "veto_reason": "",
            "p_hat": None,
            "contributions": [],
            "reason": "fusion_unavailable",
        }
    if expected_round is not None:
        f_round = fusion.get("observed_through_round", fusion.get("round_no"))
        if f_round is not None:
            try:
                if int(expected_round) - int(f_round) > max(0, int(max_staleness_rounds)):
                    return {
                        "enabled": False,
                        "mode": ModuleMode.ACTIVE.value,
                        "action_score": 0.0,
                        "veto": False,
                        "veto_reason": "",
                        "p_hat": None,
                        "contributions": [],
                        "reason": f"fusion_stale(round={f_round},expected={expected_round})",
                    }
            except (TypeError, ValueError):
                return {
                    "enabled": False,
                    "mode": ModuleMode.ACTIVE.value,
                    "action_score": 0.0,
                    "veto": False,
                    "veto_reason": "",
                    "p_hat": None,
                    "contributions": [],
                    "reason": "fusion_invalid_round",
                }

    score = _finite_float(fusion.get("action_score"))
    p_hat = _finite_float(fusion.get("p_hat"))
    if score is None or (p_hat is not None and not (0.0 <= p_hat <= 1.0)):
        return {
            "enabled": False,
            "mode": ModuleMode.ACTIVE.value,
            "action_score": 0.0,
            "veto": False,
            "veto_reason": "",
            "p_hat": None,
            "contributions": [],
            "reason": "fusion_non_finite_or_invalid_prob",
        }

    return {
        "enabled": True,
        "mode": ModuleMode.ACTIVE.value,
        "action_score": max(-1.0, min(1.0, score)),
        "veto": bool(fusion.get("veto", False)),
        "veto_reason": str(fusion.get("veto_reason", "") or ""),
        "p_hat": p_hat,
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
