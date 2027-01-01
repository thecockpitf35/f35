# -*- coding: utf-8 -*-
# =============================================================================
# CAPITAL RISK AUTHORITY  (CRA-2.1.0 — Harmony Patch)
# =============================================================================
# Central decision-fusion and capital-control layer.
#
# IMPORTANT:
#   This module does NOT replace AGM, OpportunityEngine, IID, Hazard,
#   Governor, TrajectoryAnalyzer, PatternTracker, ChaosClassifier, or Injector.
#
#   It determines how much authority each subsystem has over capital exposure.
#
# Decision hierarchy (authoritative order after harmony patch):
#   OBSERVATIONS
#       ↓
#   EVIDENCE (Opportunity, IID, Hazard, Trajectory, Governor)
#       ↓
#   AGM SIGNAL + STAKE-SHAPING GATES (VATAR / ensemble / chaos / drawdown)
#       ↓
#   RISK STATE FUSION  (this module)
#       ↓
#   CAPITAL BUDGET ALLOCATION
#       ↓
#   MAXIMUM PERMITTED STAKE CEILING
#       ↓
#   FINAL HARD CLAMP  (_final_execution_gate in BettingManager)
# =============================================================================

from __future__ import annotations
import logging
import math
from dataclasses import dataclass, asdict, field
from enum import Enum
from typing import Any, Dict, Optional
from datetime import datetime, timezone

logger = logging.getLogger("CapitalRiskAuthority")


def _safe_finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


class CapitalAction(str, Enum):
    ALLOW = "ALLOW"
    ALLOW_REDUCED = "ALLOW_REDUCED"
    WAIT = "WAIT"
    NO_NEW_SEQUENCE = "NO_NEW_SEQUENCE"
    FREEZE = "FREEZE"
    STOP = "STOP"


class RiskLevel(str, Enum):
    NORMAL = "NORMAL"
    WATCH = "WATCH"
    ELEVATED = "ELEVATED"
    HIGH = "HIGH"
    EXTREME = "EXTREME"


@dataclass
class CapitalRiskDecision:
    action: CapitalAction
    risk_level: RiskLevel
    max_stake: float
    risk_budget_fraction: float
    allow_new_sequence: bool
    allow_secondary: bool
    reason: str
    metrics: Dict[str, Any] = field(default_factory=dict)
    reason_code: str = "CRA_NOMINAL"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": self.action.value,
            "risk_level": self.risk_level.value,
            "max_stake": float(self.max_stake),
            "risk_budget_fraction": float(self.risk_budget_fraction),
            "allow_new_sequence": bool(self.allow_new_sequence),
            "allow_secondary": bool(self.allow_secondary),
            "reason": str(self.reason),
            "reason_code": str(self.reason_code),
            "metrics": dict(self.metrics),
            "policy_version": "CRA-2.1.0",
        }


@dataclass
class DecisionSnapshot:
    round_no: int
    timestamp: str
    balance: float
    peak_balance: float
    drawdown_pct: float
    cold_streak: int
    hot_streak: int
    T: int
    M: int
    sequence_step: int
    opportunity_score: float
    opportunity_quality: str
    iid_state: str
    iid_evidence: float
    hazard_level: str
    hazard_failure_probability: float
    hazard_coverage: float
    trajectory_state: str
    trajectory_risk: float
    governor_posture: str
    governor_M_limit: int
    agm_proposed_stake: float
    injector_proposed_stake: float
    cra_max_stake: float
    final_stake: float
    agm_signal: str
    cra_action: str
    final_action: str
    reason: str
    reason_code: str = ""
    last_gate: str = ""
    policy_version: str = "CRA-2.1.0"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class CapitalRiskAuthority:
    POLICY_VERSION: str = "CRA-2.1.0"

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = config or {}
        self.enabled: bool = bool(cfg.get("enabled", True))
        self.shadow_mode: bool = bool(cfg.get("shadow_mode", False))
        self.abort_active_on_high: bool = bool(cfg.get("abort_active_on_high", False))

        # Risk budget allocations by risk tier
        self.budget_normal: float = float(cfg.get("budget_normal", 1.00))
        self.budget_watch: float = float(cfg.get("budget_watch", 0.75))
        self.budget_elevated: float = float(cfg.get("budget_elevated", 0.50))
        self.budget_high: float = float(cfg.get("budget_high", 0.25))
        self.budget_extreme: float = float(cfg.get("budget_extreme", 0.00))

        # Floors and maximums
        self.min_stake: float = float(cfg.get("min_stake", 1.0))
        self.max_sequence_depth: int = int(cfg.get("max_sequence_depth", 8))
        self.min_coverage_ratio: float = float(cfg.get("min_coverage_ratio", 1.20))

        # Drawdown safety brackets
        self.elevated_drawdown: float = float(cfg.get("elevated_drawdown", 0.10))
        self.high_drawdown: float = float(cfg.get("high_drawdown", 0.15))
        self.freeze_drawdown: float = float(cfg.get("freeze_drawdown", 0.25))
        # Headroom on ACTIVE sequences so reserved injector path-support is not
        # zeroed by max_stake == base proposed_stake (does not reopen new entries).
        self.active_inject_headroom_frac: float = float(
            cfg.get("active_inject_headroom_frac", 0.40) or 0.40
        )
        self.active_inject_headroom_frac = max(0.0, min(1.0, self.active_inject_headroom_frac))
        self.reserve_floor: float = max(0.0, float(cfg.get("reserve_floor", 5.0) or 5.0))

        logger.info(
            f"🧠 [CapitalRiskAuthority] Initialized | Policy={self.POLICY_VERSION} | "
            f"Enabled={self.enabled} | ShadowMode={self.shadow_mode} | "
            f"AbortActiveOnHigh={self.abort_active_on_high} | "
            f"ActiveInjectHeadroom={self.active_inject_headroom_frac:.2f} | "
            f"DrawdownLevels=[{self.elevated_drawdown:.2f}, {self.high_drawdown:.2f}, {self.freeze_drawdown:.2f}]"
        )

    def evaluate(self, context: Dict[str, Any]) -> CapitalRiskDecision:
        """
        Synthesizes all intelligence feeds into a single unified capital risk decision.

        Harmony notes:
        - Opportunity defaults are conservative (fire=False, quality=NONE, score=0)
          when evidence is absent — absence of evidence is NOT a green light.
        - Active funded martingale sequences are never aborted solely on drawdown score
          unless abort_active_on_high=True or true insolvency occurs.
        """
        reasons = []
        risk_score = 0.0
        invalid_critical = []

        raw_balance = _safe_finite(context.get("balance", 0.0))
        if raw_balance is None or raw_balance < 0.0:
            invalid_critical.append("balance")
            balance = 0.0
        else:
            balance = raw_balance

        raw_peak = _safe_finite(context.get("peak_balance", balance))
        peak_balance = balance if raw_peak is None or raw_peak < 0.0 else raw_peak

        raw_dd = _safe_finite(context.get("drawdown_pct", 0.0))
        if raw_dd is None or raw_dd < 0.0:
            invalid_critical.append("drawdown_pct")
            drawdown_pct = 1.0  # fail-closed
        else:
            drawdown_pct = raw_dd

        current_step = int(context.get("current_step", 0) or 0)
        active_sequence = bool(context.get("active_sequence", False))

        raw_prop = _safe_finite(context.get("proposed_stake", 0.0))
        raw_sec = _safe_finite(context.get("secondary_proposed_stake", 0.0))
        raw_inj = _safe_finite(context.get("injector_proposed_stake", 0.0))
        if raw_prop is None or raw_prop < 0.0:
            invalid_critical.append("proposed_stake")
            proposed_stake = 0.0
        else:
            proposed_stake = raw_prop
        secondary_proposed_stake = 0.0 if (raw_sec is None or raw_sec < 0.0) else raw_sec
        injector_proposed_stake = 0.0 if (raw_inj is None or raw_inj < 0.0) else raw_inj
        if raw_sec is None or raw_inj is None:
            invalid_critical.append("secondary_or_injector_stake")
        combined_proposed_stake = round(proposed_stake + secondary_proposed_stake + injector_proposed_stake, 2)

        hazard = context.get("hazard", {}) or {}
        hazard_level = str(hazard.get("hazard_level", "NORMAL")).upper()
        _hz_cov = _safe_finite(hazard.get("capital_coverage_ratio", 999.0))
        hazard_cov = 0.0 if _hz_cov is None else _hz_cov  # non-finite coverage -> conservative underfund
        _hz_fail = _safe_finite(hazard.get("prob_sequence_failure", 0.0))
        hazard_fail_prob = 1.0 if _hz_fail is None else max(0.0, min(1.0, _hz_fail))

        iid = context.get("iid", {}) or {}
        iid_state = str(iid.get("state", "NORMAL")).upper()
        _iid_ev = _safe_finite(iid.get("evidence", 0.0))
        iid_evidence = 0.0 if _iid_ev is None else _iid_ev

        trajectory = context.get("trajectory", {}) or {}
        trajectory_state = str(trajectory.get("state", "NORMAL")).upper()
        _tr_risk = _safe_finite(trajectory.get("risk_score", 0.0))
        trajectory_risk = 1.0 if _tr_risk is None else max(0.0, min(1.0, _tr_risk))

        opportunity = context.get("opportunity") or {}
        raw_opp_score = _safe_finite(opportunity.get("score"))
        opp_score = max(-1.0, min(1.0, raw_opp_score)) if raw_opp_score is not None else 0.0
        opp_quality = str(opportunity.get("quality") or "NONE").upper()
        opp_fire = bool(opportunity.get("fire", False))

        gov_posture = str(context.get("governor_posture", "BASELINE")).upper()

        # Fusion packet: STRICT shadow isolation & finite guard (Issues #3, #18).
        # Only explicitly promoted ACTIVE packets (enabled is True and mode != SHADOW)
        # may influence CRA risk_score. Model confidence can NEVER reduce risk by more than 0.15
        # and can NEVER offset drawdown/reserve/insolvency/invalid-input checks.
        fusion = context.get("fusion") or {}
        fusion_admitted = (
            isinstance(fusion, dict)
            and fusion.get("enabled") is True
            and not bool(fusion.get("shadow_mode", False))
            and str(fusion.get("mode", "ACTIVE")).upper() != "SHADOW"
            and str(fusion.get("reason", "")) != "fusion_shadow_only"
        )
        fusion_mode = "ACTIVE" if fusion_admitted else ("SHADOW_ISOLATED" if isinstance(fusion, dict) and fusion else "NONE")
        fusion_score = 0.0
        fusion_veto = False
        if fusion_admitted:
            _fs = _safe_finite(fusion.get("action_score"))
            if _fs is not None:
                fusion_score = max(-1.0, min(1.0, _fs))
                fusion_veto = bool(fusion.get("veto", False))
            else:
                fusion_mode = "REJECTED_NON_FINITE"

        # ---------------------------------------------------------------------
        # 1. Multi-Dimensional Evidence Fusion
        # ---------------------------------------------------------------------
        if invalid_critical:
            risk_score += 4.0
            reasons.append(f"invalid_critical_inputs={','.join(invalid_critical)}")

        if fusion_admitted:
            if fusion_veto and not active_sequence:
                risk_score += 1.25
                reasons.append(f"fusion_veto score={fusion_score:.3f}")
            elif fusion_score <= -0.45 and not active_sequence:
                risk_score += 0.6
                reasons.append(f"fusion_bearish score={fusion_score:.3f}")
            elif fusion_score >= 0.35:
                risk_score -= 0.15  # mild relief only — never overrides freeze/high DD/reserve
                reasons.append(f"fusion_bullish score={fusion_score:.3f}")

        # Drawdown severity
        if drawdown_pct >= self.freeze_drawdown:
            risk_score += 4.0
            reasons.append(f"drawdown={drawdown_pct*100:.1f}% >= freeze ({self.freeze_drawdown*100:.1f}%)")
        elif drawdown_pct >= self.high_drawdown:
            risk_score += 2.5
            reasons.append(f"drawdown={drawdown_pct*100:.1f}% >= high ({self.high_drawdown*100:.1f}%)")
        elif drawdown_pct >= self.elevated_drawdown:
            risk_score += 1.2
            reasons.append(f"drawdown={drawdown_pct*100:.1f}% >= elevated ({self.elevated_drawdown*100:.1f}%)")

        # Hazard / coverage scoring (idle must not be blocked by soft underfund alone).
        _cov_short = hazard_cov > 0 and hazard_cov < float(self.min_coverage_ratio)
        _fail = float(hazard_fail_prob or 0.0)
        _severe_fail = _fail >= 0.15
        _material_fail = _fail >= 0.05

        if hazard_level == "CRITICAL" and (_severe_fail or (active_sequence and _cov_short)):
            risk_score += 3.0
            reasons.append(f"hazard=CRITICAL (cov={hazard_cov:.2f}, fail_prob={_fail*100:.1f}%)")
        elif active_sequence and _cov_short:
            risk_score += 3.0
            reasons.append(
                f"hazard=ACTIVE_UNDERFUND (cov={hazard_cov:.2f}<{self.min_coverage_ratio:.2f}, "
                f"fail_prob={_fail*100:.1f}%)"
            )
        elif hazard_level == "HIGH" and (_material_fail or active_sequence or _cov_short):
            risk_score += 1.5
            reasons.append(f"hazard=HIGH (cov={hazard_cov:.2f}, fail_prob={_fail*100:.1f}%)")
        elif hazard_level == "ELEVATED" and (_material_fail or active_sequence):
            risk_score += 1.0
            reasons.append(f"hazard=ELEVATED (cov={hazard_cov:.2f}, fail_prob={_fail*100:.1f}%)")
        elif _cov_short and not active_sequence and not _severe_fail:
            risk_score += 0.25
            reasons.append(
                f"hazard=soft_cov (cov={hazard_cov:.2f}<{self.min_coverage_ratio:.2f}, "
                f"fail_prob={_fail*100:.1f}% — idle, not blocking)"
            )
        elif hazard_level in ("HIGH", "ELEVATED"):
            risk_score += 0.5
            reasons.append(f"hazard={hazard_level} (cov={hazard_cov:.2f}, mild)")

        # Sequence depth vs max depth
        if active_sequence and current_step >= self.max_sequence_depth:
            risk_score += 3.5
            reasons.append(f"sequence step {current_step} >= max allowed depth {self.max_sequence_depth}")

        # Capital Trajectory severity
        if trajectory_risk >= 0.70 or trajectory_state in ("DANGER", "HIGH_RISK", "CRITICAL"):
            risk_score += 2.0
            reasons.append(f"trajectory=HIGH_RISK (score={trajectory_risk:.2f}, state={trajectory_state})")
        elif trajectory_risk >= 0.40 or trajectory_state in ("WATCH", "CAUTION"):
            risk_score += 1.0
            reasons.append(f"trajectory=ELEVATED (score={trajectory_risk:.2f})")

        # IID Statistical Skepticism
        if iid_state in ("CRITICAL", "EXTREME"):
            risk_score += 1.5
            reasons.append(f"IID={iid_state} (evidence={iid_evidence:.2f})")
        elif iid_state in ("WARNING", "HIGH"):
            risk_score += 0.8
            reasons.append(f"IID={iid_state}")

        # Governor Posture
        if gov_posture == "DEFENSIVE":
            risk_score += 1.2
            reasons.append("governor=DEFENSIVE")

        # Opportunity Engine feedback
        if not opp_fire and opp_quality in ("POOR", "TERRIBLE", "VERY_LOW"):
            risk_score += 0.8
            reasons.append(f"opportunity=UNFAVORABLE (score={opp_score:.2f}, quality={opp_quality})")

        # ---------------------------------------------------------------------
        # 2. Derive Final Authoritative RiskLevel
        # ---------------------------------------------------------------------
        if risk_score >= 4.0:
            risk_level = RiskLevel.EXTREME
            budget_fraction = self.budget_extreme
        elif risk_score >= 2.5:
            risk_level = RiskLevel.HIGH
            budget_fraction = self.budget_high
        elif risk_score >= 1.2:
            risk_level = RiskLevel.ELEVATED
            budget_fraction = self.budget_elevated
        elif risk_score >= 0.6:
            risk_level = RiskLevel.WATCH
            budget_fraction = self.budget_watch
        else:
            risk_level = RiskLevel.NORMAL
            budget_fraction = self.budget_normal

        # ---------------------------------------------------------------------
        # 3. Derive Capital Action & Maximum Permitted Stake Ceiling
        # ---------------------------------------------------------------------
        absolute_balance_ceiling = max(0.0, balance - float(self.reserve_floor))
        combined_exceeds_ceiling = combined_proposed_stake > absolute_balance_ceiling + 1e-9

        if not self.enabled:
            return CapitalRiskDecision(
                action=CapitalAction.ALLOW,
                risk_level=RiskLevel.NORMAL,
                max_stake=absolute_balance_ceiling,
                risk_budget_fraction=1.0,
                allow_new_sequence=True,
                allow_secondary=True,
                reason="CRA disabled (pass-through mode)",
                reason_code="CRA_DISABLED",
                metrics={"risk_score": 0.0},
            )

        if risk_level == RiskLevel.EXTREME:
            # HARMONY: Never abort a funded in-flight martingale solely on risk score.
            # Only STOP active sequence if next stake cannot be funded (true insolvency).
            allow_new = False
            allow_sec = False
            if not active_sequence:
                action = CapitalAction.FREEZE
                max_stake = 0.0
                summary_reason = f"Extreme capital risk: {'; '.join(reasons)}"
                reason_code = "CRA_EXTREME_FREEZE"
            else:
                next_need = max(float(proposed_stake or 0.0), float(self.min_stake))
                if next_need > 0 and balance >= next_need + float(self.reserve_floor):
                    action = CapitalAction.ALLOW_REDUCED
                    max_stake = min(absolute_balance_ceiling, next_need)
                    summary_reason = (
                        f"Extreme risk but ACTIVE sequence continues (funded): "
                        f"{'; '.join(reasons)}"
                    )
                    reason_code = "CRA_EXTREME_CONTINUE_ACTIVE"
                else:
                    action = CapitalAction.STOP
                    max_stake = 0.0
                    summary_reason = (
                        f"Extreme risk + cannot fund next stake {next_need:.2f} "
                        f"with bal={balance:.2f}: {'; '.join(reasons)}"
                    )
                    reason_code = "CRA_EXTREME_STOP_INSOLVENT"
        elif risk_level == RiskLevel.HIGH:
            if not active_sequence:
                action = CapitalAction.NO_NEW_SEQUENCE
                max_stake = 0.0
                allow_new = False
                allow_sec = False
                summary_reason = f"High capital risk: blocked new sequence ({'; '.join(reasons)})"
                reason_code = "CRA_HIGH_NO_NEW_SEQUENCE"
            elif self.abort_active_on_high:
                action = CapitalAction.STOP
                max_stake = 0.0
                allow_new = False
                allow_sec = False
                summary_reason = f"High capital risk in active sequence (abort_active_on_high=True): {'; '.join(reasons)}"
                reason_code = "CRA_HIGH_ABORT_ACTIVE"
            else:
                action = CapitalAction.ALLOW_REDUCED
                _base = max(self.min_stake, float(proposed_stake or 0.0))
                _inj_head = _base * float(getattr(self, "active_inject_headroom_frac", 0.40) or 0.40)
                max_stake = min(absolute_balance_ceiling, _base + max(0.0, _inj_head))
                allow_new = False
                allow_sec = False
                summary_reason = f"High capital risk in active sequence: restricted exposure ({'; '.join(reasons)})"
                reason_code = "CRA_HIGH_REDUCED_ACTIVE"
        elif risk_level == RiskLevel.ELEVATED:
            action = CapitalAction.ALLOW_REDUCED
            if not active_sequence:
                max_stake = min(absolute_balance_ceiling, max(self.min_stake, round(proposed_stake * budget_fraction, 2)))
            else:
                _base = max(self.min_stake, float(proposed_stake or 0.0))
                _inj_head = _base * float(getattr(self, "active_inject_headroom_frac", 0.40) or 0.40)
                max_stake = min(absolute_balance_ceiling, _base + max(0.0, _inj_head))
            allow_new = True
            allow_sec = (budget_fraction >= 0.50 and gov_posture != "DEFENSIVE")
            summary_reason = f"Elevated capital risk: budget scaled to {budget_fraction*100:.0f}% ({'; '.join(reasons)})"
            reason_code = "CRA_ELEVATED_REDUCED"
        elif risk_level == RiskLevel.WATCH:
            action = CapitalAction.ALLOW
            _base = max(self.min_stake, float(proposed_stake or 0.0))
            _inj_head = _base * float(getattr(self, "active_inject_headroom_frac", 0.40) or 0.40)
            max_stake = min(absolute_balance_ceiling, _base + max(0.0, _inj_head))
            allow_new = True
            allow_sec = True
            summary_reason = f"Watch level: {'; '.join(reasons)}" if reasons else "Conditions within watch thresholds"
            reason_code = "CRA_WATCH"
        else:
            action = CapitalAction.ALLOW
            max_stake = absolute_balance_ceiling
            allow_new = True
            allow_sec = True
            summary_reason = "Nominal risk equilibrium: standard risk budget permitted"
            reason_code = "CRA_NOMINAL"

        # Enforce combined exposure ceiling (primary + secondary + injector) against balance reserve (Issue #19).
        if combined_exceeds_ceiling and max_stake >= absolute_balance_ceiling:
            max_stake = max(0.0, absolute_balance_ceiling)
            if not active_sequence and secondary_proposed_stake > 0.0:
                allow_sec = False
            if "combined_exposure_capped" not in summary_reason:
                summary_reason = f"{summary_reason} | combined_proposed={combined_proposed_stake:.2f}>ceil={absolute_balance_ceiling:.2f}"
        if max_stake > absolute_balance_ceiling:
            max_stake = absolute_balance_ceiling
        if not math.isfinite(max_stake) or max_stake < 0.0:
            max_stake = 0.0

        decision = CapitalRiskDecision(
            action=action,
            risk_level=risk_level,
            max_stake=round(max_stake, 2),
            risk_budget_fraction=budget_fraction,
            allow_new_sequence=allow_new,
            allow_secondary=allow_sec,
            reason=summary_reason,
            reason_code=reason_code,
            metrics={
                "risk_score": round(risk_score, 2),
                "drawdown_pct": round(drawdown_pct, 4),
                "hazard_level": hazard_level,
                "hazard_coverage": round(hazard_cov, 2),
                "trajectory_risk": round(trajectory_risk, 2),
                "iid_state": iid_state,
                "governor_posture": gov_posture,
                "opportunity_quality": opp_quality,
                "opportunity_fire": opp_fire,
                "fusion_mode": fusion_mode,
                "fusion_admitted": fusion_admitted,
                "cra_shadow_mode": self.shadow_mode,
                "abort_active_on_high": self.abort_active_on_high,
                "proposed_stake": round(proposed_stake, 2),
                "secondary_proposed_stake": round(secondary_proposed_stake, 2),
                "injector_proposed_stake": round(injector_proposed_stake, 2),
                "combined_proposed_stake": combined_proposed_stake,
                "combined_exceeds_ceiling": combined_exceeds_ceiling,
                "reserve_floor": float(self.reserve_floor),
                "invalid_critical_inputs": invalid_critical,
            }
        )
        return decision

    def build_snapshot(
        self,
        round_no: int,
        balance: float,
        peak_balance: float,
        cold_streak: int,
        hot_streak: int,
        T: int,
        M: int,
        sequence_step: int,
        opportunity_score: float,
        opportunity_quality: str,
        iid_state: str,
        iid_evidence: float,
        hazard_level: str,
        hazard_failure_probability: float,
        hazard_coverage: float,
        trajectory_state: str,
        trajectory_risk: float,
        governor_posture: str,
        governor_M_limit: int,
        agm_proposed_stake: float,
        injector_proposed_stake: float,
        cra_max_stake: float,
        final_stake: float,
        agm_signal: str,
        cra_action: str,
        final_action: str,
        reason: str,
        reason_code: str = "",
        last_gate: str = "",
    ) -> DecisionSnapshot:
        """Constructs an immutable DecisionSnapshot linking all forensic layers."""
        drawdown_pct = max(0.0, (peak_balance - balance) / peak_balance) if peak_balance > 0 else 0.0
        return DecisionSnapshot(
            round_no=int(round_no),
            timestamp=datetime.now(timezone.utc).isoformat(),
            balance=round(float(balance), 2),
            peak_balance=round(float(peak_balance), 2),
            drawdown_pct=round(float(drawdown_pct), 4),
            cold_streak=int(cold_streak),
            hot_streak=int(hot_streak),
            T=int(T),
            M=int(M),
            sequence_step=int(sequence_step),
            opportunity_score=round(float(opportunity_score), 4),
            opportunity_quality=str(opportunity_quality),
            iid_state=str(iid_state),
            iid_evidence=round(float(iid_evidence), 4),
            hazard_level=str(hazard_level),
            hazard_failure_probability=round(float(hazard_failure_probability), 4),
            hazard_coverage=round(float(hazard_coverage), 2),
            trajectory_state=str(trajectory_state),
            trajectory_risk=round(float(trajectory_risk), 4),
            governor_posture=str(governor_posture),
            governor_M_limit=int(governor_M_limit),
            agm_proposed_stake=round(float(agm_proposed_stake), 2),
            injector_proposed_stake=round(float(injector_proposed_stake), 2),
            cra_max_stake=round(float(cra_max_stake), 2),
            final_stake=round(float(final_stake), 2),
            agm_signal=str(agm_signal),
            cra_action=str(cra_action),
            final_action=str(final_action),
            reason=str(reason),
            reason_code=str(reason_code),
            last_gate=str(last_gate),
            policy_version=self.POLICY_VERSION,
        )
