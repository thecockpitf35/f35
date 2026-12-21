# -*- coding: utf-8 -*-
"""
=============================================================================
GOVERNOR STATE & DATA CONTRACTS (v1.0 - CANONICAL ARCHITECTURE)
=============================================================================
Provides strictly typed, immutable data contracts separating:
1. Pre-round Observation State (ObservationState)
2. Normalized Signals (SignalRecord, SignalRegistry)
3. Target Forecasts & Multiplier Models (TargetForecast)
4. Opportunity Assessment (OpportunityDecision, OpportunityState)
5. Capital Allocation & Vault Reserves (RiskBudget, SequenceState)
=============================================================================
"""

from dataclasses import dataclass, field
from typing import Dict, List, Any, Optional, Tuple
from enum import Enum
import time


class OpportunityQuality(Enum):
    NONE = "NONE"
    MARGINAL = "MARGINAL"
    STANDARD = "STANDARD"
    HIGH = "HIGH"
    PRIME = "PRIME"


class RateState(Enum):
    RATE_LOW = "RATE_LOW"
    RATE_NORMAL = "RATE_NORMAL"
    RATE_HIGH = "RATE_HIGH"
    RATE_STABLE = "RATE_STABLE"
    RATE_RECOVERING = "RATE_RECOVERING"
    RATE_DETERIORATING = "RATE_DETERIORATING"


class PreHitState(Enum):
    PRE_HIT_NORMAL = "PRE_HIT_NORMAL"
    PRE_HIT_RESTRICTED = "PRE_HIT_RESTRICTED"
    PRE_HIT_FROZEN = "PRE_HIT_FROZEN"


class PostHitState(Enum):
    POST_HIT_UNPROVEN = "POST_HIT_UNPROVEN"
    POST_HIT_NEUTRAL = "POST_HIT_NEUTRAL"
    POST_HIT_SUPPORTED = "POST_HIT_SUPPORTED"
    POST_HIT_DECAYING = "POST_HIT_DECAYING"


class OpportunityStatus(Enum):
    NO_OPPORTUNITY = "NO_OPPORTUNITY"
    WATCH = "WATCH"
    QUALIFIED = "QUALIFIED"
    STRONG = "STRONG"
    DECAYED = "DECAYED"


class RiskPermission(Enum):
    PERMITTED = "PERMITTED"
    RESTRICTED = "RESTRICTED"
    FROZEN = "FROZEN"


class CapitalPermission(Enum):
    AUTHORIZED = "AUTHORIZED"
    STAND_DOWN = "STAND_DOWN"
    RECOVER = "RECOVER"


class SequencePhase(Enum):
    IDLE = "IDLE"
    STEP_PENDING = "STEP_PENDING"
    STEP_SETTLED_WON = "STEP_SETTLED_WON"
    STEP_SETTLED_LOST = "STEP_SETTLED_LOST"
    REEVALUATION = "REEVALUATION"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@dataclass
class CycleState:
    """Oscillation and cyclic periodicity state container."""
    detected: bool = False
    period: float = 0.0
    phase: float = 0.0
    amplitude: float = 0.0
    r2: float = 0.0
    snr: float = 0.0
    confidence: float = 0.0
    sample_count: int = 0
    signal_tag: str = "NEUTRAL"


@dataclass
class SignalRecord:
    """Unified representation of an individual analytical signal."""
    name: str
    direction: float        # -1.0 (strongly hostile) to +1.0 (strongly favorable)
    magnitude: float        # Normalized strength 0.0 to 1.0
    confidence: float       # Statistical reliability 0.0 to 1.0
    sample_size: int = 0
    stability: float = 1.0
    uncertainty: float = 0.0
    raw_metrics: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


@dataclass
class TargetForecast:
    """Target-specific probabilistic and expectation forecast."""
    target: float           # e.g., 1.70, 2.0, 3.0, 5.0, 10.0
    base_prob: float
    recent_prob: float
    conditional_prob: float
    regime_prob: float
    composite_prob: float   # Final fused probability
    continuation_prob: float # P(success step k+1 | success step k)
    expected_value: float   # EV per unit stake
    variance: float         # Trajectory drawdown variance
    uncertainty: float
    sample_size: int
    confidence: float
    recommended_action: str = "HOLD"


# Backward compatibility aliases for legacy Governor & Compounding consumers
ForecastState = TargetForecast
Forecast = TargetForecast


@dataclass
class RunForecast:
    """Run-level probabilistic and sequence forecast container."""
    target: float = 2.0
    run_length: int = 1
    probability: float = 0.0
    expected_rounds: float = 0.0
    expected_hours: float = 0.0
    confidence: float = 0.0
    sample_size: int = 0
    recommended_action: str = "HOLD"
    base_prob: float = 0.0
    recent_prob: float = 0.0
    conditional_prob: float = 0.0
    regime_prob: float = 0.0
    composite_prob: float = 0.0
    continuation_prob: float = 0.0
    expected_value: float = 0.0
    variance: float = 0.0
    uncertainty: float = 0.0
    timestamp: float = field(default_factory=time.time)


HotForecast = RunForecast
ColdForecast = RunForecast


@dataclass
class EventForecast:
    """Macro event and tail distribution event forecast container."""
    p_rolling: float = 0.513
    rounds_per_hour: float = 120.0
    cold_events: Dict[str, Any] = field(default_factory=dict)
    hot_events: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


@dataclass
class StreakForecast:
    """Streak progression and expected termination forecast."""
    streak_len: int = 0
    streak_type: str = "COLD"
    continuation_prob: float = 0.0
    termination_prob: float = 0.0
    expected_remaining: float = 0.0
    confidence: float = 0.0
    timestamp: float = field(default_factory=time.time)


@dataclass
class SignalRegistry:
    """Registry and historical store of normalized analytical signals."""
    signals: Dict[str, SignalRecord] = field(default_factory=dict)
    composite_direction: float = 0.0
    composite_confidence: float = 0.0
    timestamp: float = field(default_factory=time.time)


@dataclass
class SequenceState:
    """Compounding sequence tracking and state container."""
    step: int = 0
    phase: SequencePhase = SequencePhase.IDLE
    current_target: float = 1.70
    allocated_stake: float = 0.0
    vault_locked: float = 0.0
    cumulative_profit: float = 0.0
    rounds_in_sequence: int = 0
    timestamp: float = field(default_factory=time.time)


@dataclass
class OpportunityState:
    """Definitive opportunity assessment state container."""
    round_no: int = 0
    is_opportunity: bool = False
    quality: OpportunityQuality = OpportunityQuality.NONE
    target: float = 1.70
    score: float = 0.0
    confidence: float = 0.0
    reason: str = "No qualified opportunity"
    timestamp: float = field(default_factory=time.time)


@dataclass
class PostureState:
    """Governor posture operational state."""
    posture: str = "BASELINE"
    csg_fired: bool = False
    hsg_fired: bool = False
    reason: str = "Normal operation"
    effective_params: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


@dataclass
class ModelHealth:
    """Telemetry and health diagnostic record for analytical models."""
    is_healthy: bool = True
    status: str = "HEALTHY"
    drift_detected: bool = False
    calibration_error: float = 0.0
    sample_count: int = 0
    last_calibrated: float = field(default_factory=time.time)
    diagnostics: Dict[str, Any] = field(default_factory=dict)


HealthState = ModelHealth
SystemHealth = ModelHealth


@dataclass
class CalibrationState:
    """Persistent calibration snapshot contract."""
    schema_version: int = 3
    p_cold_baseline: float = 0.513
    q_2x_baseline: float = 0.487
    q_5x_baseline: float = 0.194
    q_10x_baseline: float = 0.098
    last_calibrated_round: int = 0
    tail_ratios: Dict[str, float] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


@dataclass
class GovernorState:
    """Legacy compatibility contract for governor operational state."""
    round_no: int = 0
    posture: str = "BASELINE"
    cold_score: float = 0.0
    hot_score: float = 0.0
    csg_active: bool = False
    hsg_active: bool = False
    effective_params: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class DecisionProvenance:
    """
    Temporal Causality and Decision Provenance Tracking.
    Guarantees no-lookahead invariant: observation_through_round < decision_round.
    """
    decision_round: int
    observed_through_round: int
    state_version: int = 2
    data_cutoff_round: int = 0
    features_available: Tuple[str, ...] = ("rate", "run", "fssv", "oscillation")
    target: float = 1.70
    model_version: str = "P2_TriAuthority_v2"
    timestamp: float = field(default_factory=time.time)

    def validate(self) -> bool:
        if self.observed_through_round >= self.decision_round:
            raise ValueError(
                f"Temporal causality breach: observed_through_round ({self.observed_through_round}) "
                f"must be strictly less than decision_round ({self.decision_round})"
            )
        return True


@dataclass(frozen=True)
class ProbabilityEstimate:
    """
    Consistent statistical probability estimate with effective sample size
    and standard error matching the estimation window.
    """
    target: float
    point_estimate: float
    reference_p: float
    sample_size: int
    effective_n: int
    standard_error: float
    ci_lower: float
    ci_upper: float
    z_score: float
    method: str = "rolling_100"


@dataclass(frozen=True)
class InformationState:
    """
    Declarative information state produced by InformationAuthority.
    Separates purely observable empirical states from opportunity or capital actions.
    """
    round_no: int
    rate_state: RateState
    pre_hit_state: PreHitState
    post_hit_state: PostHitState
    rate_deviation_delta: float
    rate_pressure_z: float
    p_hat: float
    standard_error: float
    effective_sample_size: int
    continuation_prob: float
    confidence: float
    provenance: Optional[DecisionProvenance] = None
    prob_estimate: Optional[ProbabilityEstimate] = None
    diagnostics: Dict[str, Any] = field(default_factory=dict)


@dataclass
class OpportunityDecision:
    """Definitive opportunity assessment generated prior to round execution."""
    round_no: int
    fire: bool = False
    quality: OpportunityQuality = OpportunityQuality.NONE
    selected_target: float = 1.70
    recommended_depth: int = 1
    recommended_reinvest_pct: float = 0.50
    confidence_score: float = 0.0
    uncertainty_score: float = 0.0
    opportunity_score: float = 0.0
    target_scores: Dict[str, float] = field(default_factory=dict)
    fused_signals: Dict[str, float] = field(default_factory=dict)
    decision_reason: str = "No qualified opportunity"
    opportunity_status: OpportunityStatus = OpportunityStatus.NO_OPPORTUNITY
    provenance: Optional[DecisionProvenance] = None
    information_state: Optional[InformationState] = None
    timestamp: float = field(default_factory=time.time)


@dataclass
class RiskBudget:
    """Strict capital partitioning preventing runaway compounding feedback."""
    bankroll: float
    p1_core_reserve: float
    p2_seed_budget: float
    p2_active_exposure: float = 0.0
    p2_vault_locked: float = 0.0
    recovery_liability: float = 0.0
    session_drawdown: float = 0.0
    peak_balance: float = 0.0
    circuit_breaker_active: bool = False
    consecutive_misses: int = 0


GovernorDecision = OpportunityDecision
RiskState = RiskBudget


@dataclass
class ObservationState:
    """Immutable pre-round observation snapshot."""
    round_no: int
    last_crash: float
    recent_crashes: List[float]
    cold_streak_len: int
    hot_streak_len: int
    governor_posture: str
    garch_volatility: float = 0.50
    composite_cold_score: float = 0.0
    composite_hot_score: float = 0.0
    is_telemetry_only: bool = False
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class FiniteSampleStateVector:
    """
    Finite-Sample State Vector (FSSV).
    Multidimensional state representation capturing observable process dimensions
    prior to any action decision:
    - Rate state: rate deviation delta (\hat{p} - p_ref), standard error, rate pressure Z
    - Run state: pre-hit cold depth (k_pre), post-hit cluster length (k_post)
    - Empirical conditional state: empirical P(Hit | State), statistical significance
    - Volatility & Risk state: smoothed volatility, governor posture, tail entropy
    """
    round_no: int
    rate_deviation_delta: float
    standard_error: float
    rate_pressure_z: float
    pre_hit_depth: int
    post_hit_cluster_len: int
    post_hit_conditional_rate: float
    post_hit_p_val: float
    garch_volatility: float
    governor_posture: str
    tail_entropy: float = 0.0
    composite_cold_score: float = 0.0
    composite_hot_score: float = 0.0
    effective_sample_size: int = 100
    prob_estimate: Optional[ProbabilityEstimate] = None
    timestamp: float = field(default_factory=time.time)


@dataclass
class SequenceAccountingResolution:
    """Rigorous settlement resolution record."""
    resolution: str  # "PROFIT_BANKED", "CAPITAL_RETURNED", "PARTIAL_RECOVERY", "FULL_LOSS"
    seed_stake: float
    banked_vault: float
    active_pool_returned: float
    net_pnl: float
    roi_on_seed: float
    total_extracted: float
    details: str
    timestamp: float = field(default_factory=time.time)


class SequenceAccountingResolver:
    """
    Transactional ledger reconciliation engine enforcing the fundamental identity:
    Total Equity = Primary Bankroll + Active Reinvestment Pool + Safe Vault.
    Eliminates heuristic ambiguity by resolving every sequence conclusion objectively.
    """
    @staticmethod
    def resolve(seed_stake: float, banked_vault: float, active_pool_returned: float) -> SequenceAccountingResolution:
        total_extracted = round(banked_vault + active_pool_returned, 2)
        net_pnl = round(total_extracted - seed_stake, 2)
        roi = round((net_pnl / seed_stake) * 100.0, 2) if seed_stake > 0 else 0.0

        if net_pnl > 0.001:
            resolution = "PROFIT_BANKED"
            details = f"Extracted {total_extracted:.2f} KES exceeding seed {seed_stake:.2f} KES. Net gain: +{net_pnl:.2f} KES (+{roi:.1f}%)."
        elif abs(net_pnl) <= 0.001:
            resolution = "CAPITAL_RETURNED"
            details = f"Capital preserved. Extracted {total_extracted:.2f} KES equals seed {seed_stake:.2f} KES. Net PnL: 0.00 KES."
        elif net_pnl > -seed_stake + 0.001:
            resolution = "PARTIAL_RECOVERY"
            details = f"Partial capital recovery: Extracted {total_extracted:.2f} KES from seed {seed_stake:.2f} KES. Net loss: {net_pnl:.2f} KES ({roi:.1f}%)."
        else:
            resolution = "FULL_LOSS"
            details = f"Complete sequence loss of seed {seed_stake:.2f} KES. 0.00 KES returned."

        return SequenceAccountingResolution(
            resolution=resolution,
            seed_stake=seed_stake,
            banked_vault=banked_vault,
            active_pool_returned=active_pool_returned,
            net_pnl=net_pnl,
            roi_on_seed=roi,
            total_extracted=total_extracted,
            details=details
        )

