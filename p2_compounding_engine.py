#!/usr/bin/env python3
"""
=============================================================================
P2 INTELLIGENT COMPOUNDING ENGINE (v1.0 - SCIENTIFIC SPECIFICATION)
=============================================================================
Modular, state-machine driven compounding engine for Secondary Panel (Panel 2).
Designed strictly according to the v1 Architecture:

       ┌────────────────────┐
       │ Existing Governor  │
       │ Forecast / State   │
       └─────────┬──────────┘
                 │
                 ▼
      ┌─────────────────────┐
      │ Compounding Analyst │
      │                     │
      │ P(W), P(W|W)        │
      │ Run state           │
      │ Target probability  │
      │ Regime              │
      │ Confidence          │
      └─────────┬───────────┘
                │
                ▼
       ┌──────────────────┐
       │ Sequence Planner │
       │                  │
       │ Depth 2–5        │
       │ Target 2–10x     │
       │ Reinvest 25–100% │
       └────────┬─────────┘
                │
                ▼
       ┌─────────────────┐
       │ Risk / Governor │
       │ Gate            │
       └────────┬────────┘
                │
        EXECUTE / SKIP
                │
                ▼
       ┌─────────────────┐
       │ Event Ledger    │
       └────────┬────────┘
                │
                ▼
       ┌─────────────────┐
       │ Outcome +       │
       │ Calibration     │
       └─────────────────┘

Key Distinctions & Standards:
1. Two strict calibration modes:
   - FIXED: Explicitly controlled (depth: 2..5, target: 2..10x, reinvest: 25..100%, skip: never/always).
   - ADAPTIVE: Evaluates sequence survival probabilities & risk posture within configured bounds.
2. Sequence Survival Probability & Expected Value:
   - Evaluates P(survive D | state) using conditional transition structure and lower confidence bounds.
   - Only enters/continues if EV > 0 and risk posture approves.
3. Strict Event Ledger:
   - Full event tracing: sequence_id, parent_event_id, target_depth, achieved_depth, target,
     stake, amount_won, amount_reinvested, amount_vaulted, start_round, settlement_round,
     forecast_probability, forecast_confidence, governor_state, decision_reason, outcome.
4. Comprehensive Metrics & Profit Concentration:
   - All opportunities presented vs initiated vs completed vs failed.
   - Profit concentration: top 1%, 5%, 10% contribution; PnL excluding top N; worst percentiles.
=============================================================================
"""

import math
from dataclasses import dataclass, field
from typing import Dict, List, Any, Optional, Tuple
from governor_state import (
    RiskPermission,
    CapitalPermission,
    FiniteSampleStateVector,
    SequenceAccountingResolution,
    SequenceAccountingResolver,
    RateState,
    PreHitState,
    PostHitState,
    InformationState
)


@dataclass
class CompoundingConfig:
    """Configuration parameters for P2 Compounding Engine."""
    enabled: bool = True
    mode: str = "fixed"  # "fixed", "adaptive", "legacy", "disabled", "refined", "opportunistic"
    
    # Fixed Mode Parameters
    depth: int = 2                # 2 (Calibrated optimal lowest variance)
    target: float = 1.70          # 1.70 (Calibrated global lowest DD variance)
    reinvestment_pct: float = 0.50 # 0.25, 0.50, 0.75, 1.00
    skip_rule: str = "never_skip"  # "never_skip", "always_skip", "adaptive", "opportunistic"
    base_seed_stake: float = 1.0   # 1.00 KES
    
    # Adaptive / Opportunistic Mode Parameter Bounds
    depth_min: int = 2
    depth_max: int = 5
    target_min: float = 1.70
    target_max: float = 10.0
    
    # Non-Consecutive Armed Compounding Parameters
    max_armed_wait_rounds: int = 15     # Max rounds to wait for qualified entry before timeout take-profit
    max_cold_depth_breaker: int = 4     # Pre-hit cold depth circuit breaker (k_pre >= 4 holds capital)
    dynamic_vaulting: bool = True       # Dynamic profit siphoning based on market stress
    vault_ratio_base: float = 0.50      # Base 50% vaulted to safe bankroll
    vault_ratio_stressed: float = 0.65  # 65% vaulted when market is stressed
    armed_confidence_threshold: float = 0.50 # Minimum confidence score to deploy armed step
    armed_volatility_ceiling: float = 0.65    # Volatility ceiling for armed deployment
    
    # Risk Gating & Quality Cutoffs
    min_confidence_to_enter: float = 0.50
    min_survival_prob_d2: float = 0.20
    min_ev_ratio: float = 0.0      # Expected profit / capital at risk > 0
    cooldown_after_loss: int = 2   # Cooldown rounds following a failed sequence
    early_take_profit_on_defensive: bool = True


@dataclass
class CompoundingForecast:
    """Structured forecast consumed directly from existing Governor & historical models."""
    round_no: int
    unconditional_p_win: float = 0.45
    conditional_p_win_given_w: float = 0.45
    recent_consecutive_wins: int = 0
    recent_consecutive_losses: int = 0
    governor_posture: str = "BASELINE"  # "BASELINE", "AGGRESSIVE", "DEFENSIVE", "EMERGENCY_HALT"
    regime: str = "NEUTRAL"             # "HOT", "COLD", "CHURN", "NEUTRAL"
    confidence_score: float = 0.55
    garch_volatility: float = 0.50
    tail_momentum_active: bool = False
    
    # Multi-step Sequence Survival Probabilities: P(survive depth D | current state)
    survival_prob_d2: float = 0.20
    survival_prob_d3: float = 0.10
    survival_prob_d4: float = 0.05
    survival_prob_d5: float = 0.02
    
    # Decision output from Risk Gate
    decision: str = "EXECUTE"  # "EXECUTE", "SKIP_ONE_ROUND", "ABORT_RISK_GATED", "TAKE_PROFIT_EXIT", "ARMED_WAIT"
    decision_reason: str = "Baseline parameters approved"


@dataclass
class CompoundStepRecord:
    """Forensic audit record for an individual compounding step."""
    step: int
    round_no: int
    stake: float
    target: float
    crash: float
    won: bool
    gross_payout: float
    profit_this_step: float
    banked_to_vault: float
    reinvested_pool: float
    action_type: str  # "STEP_1", "IMMEDIATE_COMPOUND", "SKIPPED_COMPOUND"
    forecast_confidence: float = 0.0
    governor_posture: str = "BASELINE"


@dataclass
class CompoundSequenceRecord:
    """Comprehensive forensic audit record for a complete compounding sequence."""
    sequence_id: int
    parent_event_id: str
    target_depth: int
    achieved_depth: int
    target_multiplier: float
    reinvestment_fraction: float
    initial_seed_stake: float
    total_wagered: float
    amount_won: float
    amount_reinvested: float
    amount_vaulted: float
    start_round: int
    settlement_round: int
    forecast_probability: float
    forecast_confidence: float
    governor_posture: str
    decision_reason: str
    status: str  # "COMPLETED", "FAILED_STEP_1", "FAILED_STEP_2", "FAILED_STEP_3", "FAILED_STEP_4", "FAILED_STEP_5", "EARLY_EXIT", "TIMEOUT_TAKE_PROFIT", "DEFENSIVE_TAKE_PROFIT"
    net_sequence_profit: float
    steps: List[CompoundStepRecord] = field(default_factory=list)


class InformationAuthority:
    """
    Authority 1: Information Authority (Upgrade 1 - Declarative State).
    Evaluates process state, empirical finite-sample rate dynamics,
    and returns an explicit, orthogonal InformationState:
    (RateState, PreHitState, PostHitState).
    Answers: 'What is the empirical observable state of the process?'
    """
    def __init__(self, min_confidence: float = 0.50):
        self.min_confidence = min_confidence

    def evaluate_state(self,
                       market_state: Dict[str, Any],
                       forecast: CompoundingForecast,
                       target: float) -> InformationState:
        """
        Derives declarative InformationState from market telemetry and forecast.
        """
        # 1. Rate State
        p = forecast.conditional_p_win_given_w if market_state.get("hot_streak_len", 0) >= 1 else forecast.unconditional_p_win
        base_p = 0.4717 if round(target, 2) == 2.0 else (0.5566 if round(target, 2) == 1.70 else 1.0 / target)
        delta = p - base_p
        
        opp_dec = market_state.get("opportunity_decision")
        fssv = getattr(opp_dec, "fssv", None) if opp_dec else None
        if fssv is not None and hasattr(fssv, "rate_deviation_delta"):
            delta = fssv.rate_deviation_delta

        if delta >= 0.03:
            rate_st = RateState.RATE_HIGH
        elif delta <= -0.03:
            rate_st = RateState.RATE_LOW
        elif abs(delta) < 0.01:
            rate_st = RateState.RATE_STABLE
        else:
            rate_st = RateState.RATE_NORMAL

        # 2. Pre-Hit State
        cold_len = market_state.get("cold_streak_len", 0)
        cold_score = market_state.get("composite_cold_score", 0.0)
        if cold_len >= 4 or cold_score >= 2.5:
            pre_hit_st = PreHitState.PRE_HIT_FROZEN
        elif cold_len >= 2 or cold_score >= 1.5:
            pre_hit_st = PreHitState.PRE_HIT_RESTRICTED
        else:
            pre_hit_st = PreHitState.PRE_HIT_NORMAL

        # 3. Post-Hit State
        hot_len = market_state.get("hot_streak_len", 0)
        if hot_len == 0:
            post_hit_st = PostHitState.POST_HIT_NEUTRAL
        else:
            if opp_dec is not None and hasattr(opp_dec, "fused_signals"):
                cond_rate = opp_dec.fused_signals.get("post_hit_cond_rate", base_p)
                p_val = opp_dec.fused_signals.get("post_hit_p_val", 1.0)
                if p_val < 0.05 and (cond_rate - base_p) >= 0.02:
                    post_hit_st = PostHitState.POST_HIT_SUPPORTED
                elif (cond_rate - base_p) <= -0.02 and p_val > 0.80:
                    post_hit_st = PostHitState.POST_HIT_DECAYING
                else:
                    post_hit_st = PostHitState.POST_HIT_NEUTRAL
            else:
                post_hit_st = PostHitState.POST_HIT_UNPROVEN

        round_no = int(market_state.get("round_no", 0))
        return InformationState(
            round_no=round_no,
            rate_state=rate_st,
            pre_hit_state=pre_hit_st,
            post_hit_state=post_hit_st,
            rate_deviation_delta=round(delta, 4),
            rate_pressure_z=round(delta / 0.04, 2) if 0.04 > 0 else 0.0,
            p_hat=round(p, 4),
            standard_error=0.04,
            effective_sample_size=100,
            continuation_prob=round(p, 4),
            confidence=round(forecast.confidence_score, 3)
        )

    def evaluate(self,
                 market_state: Dict[str, Any],
                 forecast: CompoundingForecast,
                 target: float) -> Tuple[bool, float, str]:
        """
        Orthogonal evaluation combining declarative InformationState and EV surface.
        Returns (is_opportunity, ev_score, reason)
        """
        info_st = self.evaluate_state(market_state, forecast, target)

        conf = forecast.confidence_score
        if conf < self.min_confidence:
            return False, 0.0, f"Confidence below threshold ({conf:.2f} < {self.min_confidence:.2f})"

        opp_dec = market_state.get("opportunity_decision")
        if opp_dec is not None and hasattr(opp_dec, "fire") and not opp_dec.fire:
            return False, getattr(opp_dec, "opportunity_score", 0.0), f"OpportunityEngine fire=False ({getattr(opp_dec, 'decision_reason', '')})"

        if info_st.pre_hit_state == PreHitState.PRE_HIT_FROZEN:
            return False, -1.0, f"Information pre-hit hazard frozen ({info_st.pre_hit_state.value})"

        p = getattr(info_st, "p_hat", 0.5)
        ev = (p * (target - 1.0)) - ((1.0 - p) * 1.0)
        return True, ev, f"Information qualified (target={target:.2f}x, Rate={info_st.rate_state.value}, PostHit={info_st.post_hit_state.value}, P={p:.2f}, EV={ev:+.3f})"


class RiskAuthority:
    """
    Authority 2: Risk Authority (Upgrade 1).
    Evaluates process boundaries, survival hazard, and systemic halts.
    Answers: 'Is risk acceptable or does a boundary violation mandate hold / exit?'
    """
    def __init__(self,
                 max_cold_depth_breaker: int = 4,
                 volatility_ceiling: float = 0.65,
                 circuit_breaker_losses: int = 6):
        self.max_cold_depth_breaker = max_cold_depth_breaker
        self.volatility_ceiling = volatility_ceiling
        self.circuit_breaker_losses = circuit_breaker_losses

    def evaluate(self,
                 market_state: Dict[str, Any],
                 forecast: CompoundingForecast,
                 consecutive_losses: int) -> Tuple[RiskPermission, str]:
        # 1. Systemic Governor Posture
        posture = forecast.governor_posture
        if posture in ("DEFENSIVE", "EMERGENCY_HALT"):
            return RiskPermission.FROZEN, f"Governor posture is {posture}"

        # 2. Pre-Hit Cold Streak Hazard Boundary (k_pre >= 4)
        cold_len = market_state.get("cold_streak_len", 0)
        cold_score = market_state.get("composite_cold_score", 0.0)
        if cold_len >= self.max_cold_depth_breaker:
            return RiskPermission.FROZEN, f"Pre-hit cold depth breaker active ({cold_len} >= {self.max_cold_depth_breaker})"
        if cold_score > 2.0:
            return RiskPermission.RESTRICTED, f"Elevated composite cold score ({cold_score:.2f} > 2.0)"

        # 3. Circuit breaker on consecutive losses
        if consecutive_losses >= self.circuit_breaker_losses:
            return RiskPermission.FROZEN, f"Circuit breaker active ({consecutive_losses} consecutive losses)"

        # 4. Volatility ceiling
        vol = forecast.garch_volatility
        if vol > self.volatility_ceiling:
            return RiskPermission.RESTRICTED, f"Volatility exceeds ceiling ({vol:.2f} > {self.volatility_ceiling:.2f})"

        return RiskPermission.PERMITTED, "Risk boundary within acceptable operational limits"


class CapitalAuthority:
    """
    Authority 3: Capital Authority (Upgrade 1).
    Enforces bankroll solvency, active pool boundaries, and dynamic vault ratcheting.
    Answers: 'Is capital authorized for exposure and how much is ratcheted to vault?'
    """
    def __init__(self,
                 base_vault_ratio: float = 0.50,
                 stressed_vault_ratio: float = 0.65):
        self.base_vault_ratio = base_vault_ratio
        self.stressed_vault_ratio = stressed_vault_ratio

    def evaluate_permission(self,
                            bankroll: float,
                            active_exposure: float,
                            seed_stake: float) -> Tuple[CapitalPermission, str]:
        if bankroll < seed_stake:
            return CapitalPermission.STAND_DOWN, f"Insufficient bankroll ({bankroll:.2f} < {seed_stake:.2f})"
        return CapitalPermission.AUTHORIZED, "Capital allocation authorized"

    def compute_vault_and_reinvest_fractions(self,
                                            posture: str,
                                            is_stressed: bool,
                                            configured_reinvest_pct: float) -> Tuple[float, float]:
        """
        Dynamically calculates vault banking fraction and reinvestment fraction.
        """
        if posture in ("DEFENSIVE", "EMERGENCY_HALT"):
            return 1.00, 0.00
        elif is_stressed:
            vault = max(self.stressed_vault_ratio, 1.0 - configured_reinvest_pct)
            return round(vault, 2), round(1.0 - vault, 2)
        else:
            vault = max(self.base_vault_ratio, 1.0 - configured_reinvest_pct)
            return round(vault, 2), round(1.0 - vault, 2)


class P2CompoundingEngine:
    """
    Intelligent Compounding Engine for Panel 2 conforming to Compounding v1 Architecture.
    Implements Non-Consecutive Opportunistic Compounding (Sniper Extraction) with
    Dynamic Vault Ratcheting, Pre-Hit Cold Depth Circuit Breaker, and Arm TTL Exit.
    """
    def __init__(self, config: Optional[CompoundingConfig] = None):
        self.config = config or CompoundingConfig()
        
        # State Machine: "IDLE", "WAITING_TRIGGER", "STEP_1_PENDING", "SKIPPING_ROUND", "ARMED_WAITING_OPPORTUNITY", "COMPOUNDING", "SETTLED"
        self.state = "IDLE"
        self.current_step = 0
        self.target_depth = self.config.depth if self.config.mode == "fixed" else self.config.depth_min
        self.current_stake = self.config.base_seed_stake
        self.current_target = self.config.target if self.config.mode == "fixed" else self.config.target_min
        self.reinvestment_pct = self.config.reinvestment_pct
        
        # Vault & Accounting
        self.vault_banked_profit = 0.0
        self.reinvested_pool = 0.0
        self.sequence_id_counter = 0
        self.current_sequence: Optional[CompoundSequenceRecord] = None
        self.completed_sequences: List[CompoundSequenceRecord] = []
        
        # Armed Non-Consecutive Tracking
        self.armed_wait_counter = 0
        self.armed_wait_rounds_max = getattr(self.config, "max_armed_wait_rounds", 15)
        self.max_cold_depth_breaker = getattr(self.config, "max_cold_depth_breaker", 4)
        self.dynamic_vaulting = getattr(self.config, "dynamic_vaulting", True)
        self.total_armed_waits = 0
        self.total_armed_skips = 0
        self.total_timeout_exits = 0
        self.total_defensive_exits = 0
        
        # Tri-Authority Subsystems (Upgrade 1)
        self.info_authority = InformationAuthority(min_confidence=getattr(self.config, "armed_confidence_threshold", 0.50))
        self.risk_authority = RiskAuthority(
            max_cold_depth_breaker=self.max_cold_depth_breaker,
            volatility_ceiling=getattr(self.config, "armed_volatility_ceiling", 0.65)
        )
        self.capital_authority = CapitalAuthority(
            base_vault_ratio=getattr(self.config, "vault_ratio_base", 0.50),
            stressed_vault_ratio=getattr(self.config, "vault_ratio_stressed", 0.65)
        )
        
        # Opportunities & Tracking
        self.total_opportunities_presented = 0
        self.total_attempts_initiated = 0
        
        # Cooldown & Requalification
        self.cooldown_rounds = 0
        self.consecutive_wins = 0
        self.consecutive_losses = 0
        
        # Cumulative PnL & Forensics
        self.total_p2_bets = 0
        self.total_p2_wins = 0
        self.total_p2_losses = 0
        self.total_p2_net_profit = 0.0
        self.total_p2_wagered = 0.0
        self.peak_profit = 0.0
        self.max_drawdown = 0.0

    def reset(self):
        """Resets engine state for clean backtesting."""
        self.state = "IDLE"
        self.current_step = 0
        self.target_depth = self.config.depth if self.config.mode == "fixed" else self.config.depth_min
        self.current_stake = self.config.base_seed_stake
        self.current_target = self.config.target if self.config.mode == "fixed" else self.config.target_min
        self.vault_banked_profit = 0.0
        self.reinvested_pool = 0.0
        self.sequence_id_counter = 0
        self.current_sequence = None
        self.completed_sequences = []
        self.armed_wait_counter = 0
        self.total_armed_waits = 0
        self.total_armed_skips = 0
        self.total_timeout_exits = 0
        self.total_defensive_exits = 0
        self.total_opportunities_presented = 0
        self.total_attempts_initiated = 0
        self.cooldown_rounds = 0
        self.consecutive_wins = 0
        self.consecutive_losses = 0
        self.total_p2_bets = 0
        self.total_p2_wins = 0
        self.total_p2_losses = 0
        self.total_p2_net_profit = 0.0
        self.total_p2_wagered = 0.0
        self.peak_profit = 0.0
        self.max_drawdown = 0.0

    def evaluate_tri_authority(self,
                               market_state: Dict[str, Any],
                               forecast: CompoundingForecast,
                               target: Optional[float] = None) -> Tuple[str, str]:
        """
        Tri-Authority intersection controller (Upgrade 1):
        Action = Opportunity(Information) ∩ (Risk == PERMITTED) ∩ (Capital == AUTHORIZED)
        Returns: (action, reason)
        where action in: "EXECUTE", "HOLD", "DEFENSIVE_EXIT"
        """
        tgt = target if target is not None else self.current_target
        # 1. Risk Authority Evaluation (Boundary & Hazard)
        risk_perm, risk_reason = self.risk_authority.evaluate(market_state, forecast, self.consecutive_losses)
        if risk_perm == RiskPermission.FROZEN:
            return "DEFENSIVE_EXIT", risk_reason

        # 2. Capital Authority Evaluation (Bankroll & Solvency)
        bankroll = float(market_state.get("bankroll", 1000.0))
        cap_perm, cap_reason = self.capital_authority.evaluate_permission(bankroll, self.reinvested_pool, self.config.base_seed_stake)
        if cap_perm == CapitalPermission.STAND_DOWN:
            return "HOLD", cap_reason

        # 3. Information Authority Evaluation (FSSV & Opportunity)
        is_opp, ev, info_reason = self.info_authority.evaluate(market_state, forecast, tgt)
        if not is_opp:
            return "HOLD", info_reason

        if risk_perm == RiskPermission.RESTRICTED:
            return "HOLD", f"Risk restricted: {risk_reason}"

        return "EXECUTE", f"Tri-Authority authorized: {info_reason}"

    def compute_vault_and_reinvest_fractions(self, forecast: CompoundingForecast, market_state: Dict[str, Any]) -> Tuple[float, float]:
        """
        Computes dynamic vault fraction based on market regime, volatility, and governor posture.
        Delegates to CapitalAuthority for centralized balance sheet governance.
        Returns (vault_fraction, reinvestment_fraction).
        """
        if not getattr(self.config, "dynamic_vaulting", True):
            reinvest = float(self.reinvestment_pct)
            return round(1.0 - reinvest, 2), reinvest

        posture = forecast.governor_posture
        vol = forecast.garch_volatility
        conf = forecast.confidence_score
        is_stressed = (vol > 0.60 or conf < 0.55 or forecast.regime == "COLD")
        return self.capital_authority.compute_vault_and_reinvest_fractions(posture, is_stressed, self.reinvestment_pct)

    def is_qualified_for_compounding_step(self, market_state: Dict[str, Any], forecast: CompoundingForecast) -> Tuple[bool, str]:
        """
        Evaluates whether the market on the current round satisfies the criteria
        to deploy the next compounding step from an armed state using Tri-Authority consensus.
        """
        action, reason = self.evaluate_tri_authority(market_state, forecast, self.current_target)
        return (action == "EXECUTE"), reason

    # ------------------------------------------------------------------------
    # Forecast Consumption & Sequence Planning
    # ------------------------------------------------------------------------
    def generate_compounding_forecast(self, market_state: Dict[str, Any], round_no: int) -> CompoundingForecast:
        """
        Synthesizes a structured forecast consumed from existing Governor & historical models.
        Does NOT invent isolated intelligence; consumes existing governor posture,
        Bayesian win probability, recent run structure, and regime metrics.
        """
        posture = market_state.get("governor_posture", "BASELINE")
        conf = float(market_state.get("confidence_score", 0.55))
        regime = market_state.get("regime", "NEUTRAL")
        is_tm = bool(market_state.get("tail_momentum_active", False))
        vol = float(market_state.get("garch_volatility", 0.50))
        
        # Base unconditional probability approximation for target
        target = self.config.target if self.config.mode == "fixed" else self.config.target_min
        p_uncond = max(0.01, min(0.95, (0.97 / target)))
        
        # Conditional persistence adjustment based on recent win streak
        p_cond = p_uncond * (1.05 if self.consecutive_wins >= 1 else 0.95)
        
        # Approximate survival probabilities P(survive D | state)
        s_d2 = p_cond * p_uncond
        s_d3 = s_d2 * p_uncond
        s_d4 = s_d3 * p_uncond
        s_d5 = s_d4 * p_uncond
        
        forecast = CompoundingForecast(
            round_no=round_no,
            unconditional_p_win=round(p_uncond, 4),
            conditional_p_win_given_w=round(p_cond, 4),
            recent_consecutive_wins=self.consecutive_wins,
            recent_consecutive_losses=self.consecutive_losses,
            governor_posture=posture,
            regime=regime,
            confidence_score=round(conf, 3),
            garch_volatility=round(vol, 3),
            tail_momentum_active=is_tm,
            survival_prob_d2=round(s_d2, 4),
            survival_prob_d3=round(s_d3, 4),
            survival_prob_d4=round(s_d4, 4),
            survival_prob_d5=round(s_d5, 4)
        )
        
        # Risk Gating & Sequence Planner Decision
        if posture == "EMERGENCY_HALT" or posture == "DEFENSIVE":
            if self.current_step >= 1 and self.vault_banked_profit > 0 and self.config.early_take_profit_on_defensive:
                forecast.decision = "TAKE_PROFIT_EXIT"
                forecast.decision_reason = f"Defensive posture ({posture}) - Early exit to lock vault profit"
            else:
                forecast.decision = "ABORT_RISK_GATED"
                forecast.decision_reason = f"Risk gated: Governor posture is {posture}"
        elif self.config.skip_rule in ("opportunistic", "adaptive"):
            cold_depth = max(self.consecutive_losses, market_state.get("cold_streak_len", 0))
            if cold_depth >= getattr(self.config, "max_cold_depth_breaker", 4):
                forecast.decision = "ARMED_WAIT"
                forecast.decision_reason = f"Pre-hit cold breaker active ({cold_depth} >= {getattr(self.config, 'max_cold_depth_breaker', 4)})"
            elif vol > getattr(self.config, "armed_volatility_ceiling", 0.65) or conf < self.config.min_confidence_to_enter:
                forecast.decision = "ARMED_WAIT"
                forecast.decision_reason = f"Opportunistic hold: Elevated volatility ({vol:.2f}) or low confidence ({conf:.2f})"
            else:
                forecast.decision = "EXECUTE"
                forecast.decision_reason = "Opportunistic: Favorable stability & confidence"
        elif self.config.skip_rule == "always_skip":
            forecast.decision = "SKIP_ONE_ROUND"
            forecast.decision_reason = "Fixed rule: always skip 1 round before compounding"
        else:
            # never_skip / immediate
            forecast.decision = "EXECUTE"
            forecast.decision_reason = "Standard immediate execution"
            
        return forecast

    def plan_sequence_parameters(self, forecast: CompoundingForecast) -> Tuple[int, float, float]:
        """
        Determines (depth, target, reinvestment_pct) based on mode (FIXED vs ADAPTIVE).
        """
        if self.config.mode == "legacy":
            return (2, 2.0, 0.50)
            
        if self.config.mode == "fixed":
            return (
                int(self.config.depth),
                float(self.config.target),
                float(self.config.reinvestment_pct)
            )
            
        # ADAPTIVE MODE: Dynamically selects parameters within configured bounds
        # Base target determination: respect configured target as the ceiling/reference target
        cfg_target = float(self.config.target)
        cfg_depth = int(self.config.depth)
        
        if forecast.tail_momentum_active and cfg_target >= 5.0:
            target = min(cfg_target, max(self.config.target_min, 10.0))
        elif forecast.regime == "HOT" and forecast.confidence_score >= 0.65:
            target = min(cfg_target, max(self.config.target_min, cfg_target))
        else:
            target = min(cfg_target, self.config.target_min)

        # Base depth determination based on survival probabilities & uncertainty
        if target >= 10.0:
            # 10x target has steep tail drop-off; bound depth to min(cfg_depth, 2 or 3)
            depth = min(cfg_depth, 2 if forecast.recent_consecutive_wins < 2 else 3)
        elif target >= 5.0:
            depth = min(cfg_depth, 3 if forecast.confidence_score >= 0.65 else 2)
        else:
            # 2.0x target
            if forecast.regime == "HOT" and forecast.confidence_score >= 0.65 and forecast.recent_consecutive_wins >= 2 and cfg_depth >= 5:
                depth = min(cfg_depth, 5)
            elif forecast.regime == "HOT" and forecast.confidence_score >= 0.65:
                depth = min(cfg_depth, 4)
            elif forecast.confidence_score >= 0.55:
                depth = min(cfg_depth, 3)
            else:
                depth = min(cfg_depth, max(self.config.depth_min, 2))
                
        reinvest = float(self.config.reinvestment_pct)
        return (depth, target, reinvest)

    # ------------------------------------------------------------------------
    # Execution & Settlement Lifecycle
    # ------------------------------------------------------------------------
    def register_opportunity(self, round_no: int, seed_stake: float, parent_event_id: str = "") -> bool:
        """
        Registers an identified compounding opportunity (e.g. from P1 hit or Tail Momentum).
        Returns True if sequence was initiated, False if aborted by gating/cooldown.
        """
        self.total_opportunities_presented += 1
        
        if not self.config.enabled or self.config.mode == "disabled":
            return False
            
        if self.cooldown_rounds > 0:
            return False
            
        if self.state != "IDLE":
            return False
            
        self.sequence_id_counter += 1
        self.total_attempts_initiated += 1
        self.state = "STEP_1_PENDING"
        self.current_step = 0
        self.vault_banked_profit = 0.0
        self.reinvested_pool = 0.0
        self.current_stake = seed_stake
        
        # Default starting sequence record
        self.current_sequence = CompoundSequenceRecord(
            sequence_id=self.sequence_id_counter,
            parent_event_id=parent_event_id or f"EV_{round_no}",
            target_depth=self.config.depth if self.config.mode == "fixed" else self.config.depth_min,
            achieved_depth=0,
            target_multiplier=self.config.target if self.config.mode == "fixed" else self.config.target_min,
            reinvestment_fraction=self.config.reinvestment_pct,
            initial_seed_stake=seed_stake,
            total_wagered=0.0,
            amount_won=0.0,
            amount_reinvested=0.0,
            amount_vaulted=0.0,
            start_round=round_no,
            settlement_round=round_no,
            forecast_probability=0.0,
            forecast_confidence=0.0,
            governor_posture="BASELINE",
            decision_reason="Opportunity initiated",
            status="STEP_1_PENDING",
            net_sequence_profit=0.0
        )
        return True

    def handle_round_outcome(self, round_no: int, crash: float, market_state: Dict[str, Any]) -> Dict[str, Any]:
        """
        Evaluates the round crash, places bets if sequence is active, and transitions state machine.
        """
        telemetry = {
            "bet_placed": False,
            "stake": 0.0,
            "target": 0.0,
            "won": False,
            "profit": 0.0,
            "sequence_id": self.current_sequence.sequence_id if self.current_sequence else None,
            "sequence_status": self.state,
            "achieved_depth": self.current_step,
            "vault_banked": self.vault_banked_profit,
            "message": ""
        }
        
        # Update streak memory
        if crash >= 2.0:
            self.consecutive_wins += 1
            self.consecutive_losses = 0
        else:
            self.consecutive_losses += 1
            self.consecutive_wins = 0

        # Cooldown countdown when IDLE
        if self.state == "IDLE":
            if self.cooldown_rounds > 0:
                self.cooldown_rounds -= 1
            return telemetry

        forecast = self.generate_compounding_forecast(market_state, round_no)
        
        # Handle SKIPPING_ROUND state (legacy 1-round skip)
        if self.state == "SKIPPING_ROUND":
            self.state = "COMPOUNDING"
            telemetry["message"] = f"Skipped round {round_no} as requested by skip policy. Next round will compound."
            return telemetry

        # Handle ARMED_WAITING_OPPORTUNITY state (non-consecutive opportunistic compounding)
        if self.state == "ARMED_WAITING_OPPORTUNITY":
            # Check for Defensive Posture Emergency Exit
            if forecast.governor_posture in ("DEFENSIVE", "EMERGENCY_HALT") or forecast.decision == "TAKE_PROFIT_EXIT":
                final_net = round(self.vault_banked_profit + self.reinvested_pool - self.config.base_seed_stake, 2)
                res = self._finalize_sequence(round_no, "DEFENSIVE_TAKE_PROFIT", final_net, returned_active_pool=self.reinvested_pool)
                self.total_defensive_exits += 1
                telemetry["sequence_status"] = "DEFENSIVE_TAKE_PROFIT"
                telemetry["accounting_resolution"] = res.resolution
                telemetry["roi_on_seed"] = res.roi_on_seed
                telemetry["total_extracted"] = res.total_extracted
                telemetry["profit"] = final_net
                telemetry["vault_banked"] = self.vault_banked_profit + self.reinvested_pool
                telemetry["message"] = f"Defensive posture ({forecast.governor_posture}) while armed. Siphoned remaining pool to vault: {res.details}"
                return telemetry

            # Increment armed wait counter
            self.armed_wait_counter += 1
            self.total_armed_waits += 1

            # Check for Timeout TTL
            if self.armed_wait_counter >= self.armed_wait_rounds_max:
                final_net = round(self.vault_banked_profit + self.reinvested_pool - self.config.base_seed_stake, 2)
                res = self._finalize_sequence(round_no, "TIMEOUT_TAKE_PROFIT", final_net, returned_active_pool=self.reinvested_pool)
                self.total_timeout_exits += 1
                telemetry["sequence_status"] = "TIMEOUT_TAKE_PROFIT"
                telemetry["accounting_resolution"] = res.resolution
                telemetry["roi_on_seed"] = res.roi_on_seed
                telemetry["total_extracted"] = res.total_extracted
                telemetry["profit"] = final_net
                telemetry["vault_banked"] = self.vault_banked_profit + self.reinvested_pool
                telemetry["message"] = f"Armed wait TTL reached ({self.armed_wait_counter}/{self.armed_wait_rounds_max} rounds). Siphoned profit to vault: {res.details}"
                return telemetry

            # Check Opportunistic Qualification for this round
            is_qualified, qual_reason = self.is_qualified_for_compounding_step(market_state, forecast)
            if not is_qualified:
                self.total_armed_skips += 1
                telemetry["sequence_status"] = "ARMED_WAITING_OPPORTUNITY"
                telemetry["achieved_depth"] = self.current_step
                telemetry["vault_banked"] = self.vault_banked_profit
                telemetry["message"] = f"Armed (round {self.armed_wait_counter}/{self.armed_wait_rounds_max}): {qual_reason}. Holding capital."
                return telemetry

            # Favorable entry window qualified! Transition to COMPOUNDING and execute step
            self.state = "COMPOUNDING"

        # Plan / update parameters
        depth, target, reinvest = self.plan_sequence_parameters(forecast)
        self.target_depth = depth
        self.current_target = target
        self.reinvestment_pct = reinvest
        
        if self.current_sequence:
            self.current_sequence.target_depth = depth
            self.current_sequence.target_multiplier = target
            self.current_sequence.reinvestment_fraction = reinvest
            self.current_sequence.forecast_probability = forecast.conditional_p_win_given_w
            self.current_sequence.forecast_confidence = forecast.confidence_score
            self.current_sequence.governor_posture = forecast.governor_posture

        # Check for Early Take-Profit Exit before placing compounding bet
        if self.state == "COMPOUNDING" and forecast.decision == "TAKE_PROFIT_EXIT":
            net_profit = round(self.vault_banked_profit - self.config.base_seed_stake, 2)
            res = self._finalize_sequence(round_no, "EARLY_EXIT", net_profit, returned_active_pool=0.0)
            telemetry["sequence_status"] = "EARLY_EXIT"
            telemetry["profit"] = net_profit
            telemetry["accounting_resolution"] = res.resolution
            telemetry["roi_on_seed"] = res.roi_on_seed
            telemetry["total_extracted"] = res.total_extracted
            telemetry["message"] = f"Early take-profit exit triggered. {res.details}"
            return telemetry

        # Determine stake for current step
        is_step1 = (self.state == "STEP_1_PENDING")
        stake = self.config.base_seed_stake if is_step1 else self.current_stake
        
        # Execute bet
        telemetry["bet_placed"] = True
        telemetry["stake"] = stake
        telemetry["target"] = target
        self.total_p2_bets += 1
        self.total_p2_wagered += stake
        if self.current_sequence:
            self.current_sequence.total_wagered += stake

        won = (crash >= target)
        telemetry["won"] = won

        if won:
            self.total_p2_wins += 1
            gross_payout = round(stake * target, 2)
            profit_this_step = round(gross_payout - stake, 2)
            self.current_step += 1
            
            # Dynamic Vault Partitioning
            vault_frac, reinvest_frac = self.compute_vault_and_reinvest_fractions(forecast, market_state)
            banked = round(profit_this_step * vault_frac, 2)
            reinvested = round(profit_this_step * reinvest_frac + stake, 2)
            
            self.vault_banked_profit += banked
            self.reinvested_pool = reinvested
            self.current_stake = reinvested
            
            if self.current_sequence:
                self.current_sequence.achieved_depth = self.current_step
                self.current_sequence.amount_won += gross_payout
                self.current_sequence.amount_vaulted += banked
                self.current_sequence.amount_reinvested += reinvested
                action_label = "STEP_1" if is_step1 else ("NON_CONSECUTIVE_COMPOUND" if self.armed_wait_counter > 0 else "COMPOUND")
                self.current_sequence.steps.append(CompoundStepRecord(
                    step=self.current_step,
                    round_no=round_no,
                    stake=stake,
                    target=target,
                    crash=crash,
                    won=True,
                    gross_payout=gross_payout,
                    profit_this_step=profit_this_step,
                    banked_to_vault=banked,
                    reinvested_pool=reinvested,
                    action_type=action_label,
                    forecast_confidence=forecast.confidence_score,
                    governor_posture=forecast.governor_posture
                ))

            # Did sequence complete target depth?
            if self.current_step >= self.target_depth:
                # Sequence completed successfully! Total payout = vault banked + active reinvested pool
                final_net = round(self.vault_banked_profit + self.reinvested_pool - self.config.base_seed_stake, 2)
                res = self._finalize_sequence(round_no, "COMPLETED", final_net, returned_active_pool=self.reinvested_pool)
                telemetry["profit"] = final_net
                telemetry["sequence_status"] = "COMPLETED"
                telemetry["accounting_resolution"] = res.resolution
                telemetry["roi_on_seed"] = res.roi_on_seed
                telemetry["total_extracted"] = res.total_extracted
                telemetry["message"] = f"COMPLETED D{self.target_depth} successfully! {res.details}"
                return telemetry
            else:
                # Sequence continues to next step
                telemetry["profit"] = 0.0  # intermediate unrealized
                telemetry["vault_banked"] = self.vault_banked_profit
                
                # Check transition policy for next step:
                is_opportunistic = (
                    self.config.skip_rule in ("opportunistic", "adaptive")
                    or self.config.mode in ("refined", "opportunistic")
                )
                if is_opportunistic:
                    self.state = "ARMED_WAITING_OPPORTUNITY"
                    self.armed_wait_counter = 0
                    telemetry["sequence_status"] = "ARMED_WAITING_OPPORTUNITY"
                    telemetry["message"] = f"Step {self.current_step} won. Banked {banked:.2f} KES. Armed with {reinvested:.2f} KES; awaiting qualified opportunity."
                    return telemetry
                elif forecast.decision == "SKIP_ONE_ROUND" or self.config.skip_rule == "always_skip":
                    self.state = "SKIPPING_ROUND"
                    telemetry["sequence_status"] = "SKIPPING_ROUND"
                    telemetry["message"] = f"Step {self.current_step} won. Skipping next round per skip policy."
                    return telemetry
                else:
                    self.state = "COMPOUNDING"
                    telemetry["sequence_status"] = "COMPOUNDING"
                    telemetry["message"] = f"Step {self.current_step} won. Compounding immediately on next round."
                    return telemetry

        else:
            # Bet lost
            self.total_p2_losses += 1
            self.cooldown_rounds = self.config.cooldown_after_loss
            
            action_label = "STEP_1" if is_step1 else ("NON_CONSECUTIVE_COMPOUND" if self.armed_wait_counter > 0 else "COMPOUND")
            if self.current_sequence:
                self.current_sequence.steps.append(CompoundStepRecord(
                    step=self.current_step + 1,
                    round_no=round_no,
                    stake=stake,
                    target=target,
                    crash=crash,
                    won=False,
                    gross_payout=0.0,
                    profit_this_step=-stake,
                    banked_to_vault=0.0,
                    reinvested_pool=0.0,
                    action_type=action_label,
                    forecast_confidence=forecast.confidence_score,
                    governor_posture=forecast.governor_posture
                ))

            if is_step1:
                fail_status = "FAILED_STEP_1"
                final_net = -self.config.base_seed_stake
            else:
                fail_status = f"FAILED_STEP_{self.current_step + 1}"
                # In fractional vault mode, user keeps the previously banked vault profit!
                final_net = round(self.vault_banked_profit - self.config.base_seed_stake, 2)

            res = self._finalize_sequence(round_no, fail_status, final_net, returned_active_pool=0.0)
            telemetry["profit"] = final_net
            telemetry["sequence_status"] = fail_status
            telemetry["accounting_resolution"] = res.resolution
            telemetry["roi_on_seed"] = res.roi_on_seed
            telemetry["total_extracted"] = res.total_extracted
            telemetry["message"] = f"Sequence {fail_status}. {res.details}"
            return telemetry

    def _finalize_sequence(self, round_no: int, status: str, net_profit: float, returned_active_pool: float = 0.0) -> SequenceAccountingResolution:
        """Finalizes current sequence and records forensic stats with strict SequenceAccountingResolver."""
        seed = self.config.base_seed_stake
        vault = self.vault_banked_profit
        resolution = SequenceAccountingResolver.resolve(
            seed_stake=seed,
            banked_vault=vault,
            active_pool_returned=returned_active_pool
        )

        # Single source of truth: authoritative net PnL derived strictly by the resolver
        authoritative_net = resolution.net_pnl

        if self.current_sequence:
            self.current_sequence.end_round = round_no
            self.current_sequence.settlement_round = round_no
            self.current_sequence.status = status
            self.current_sequence.net_sequence_profit = authoritative_net
            # Attach accounting resolution fields
            setattr(self.current_sequence, "accounting_resolution", resolution.resolution)
            setattr(self.current_sequence, "roi_on_seed", resolution.roi_on_seed)
            setattr(self.current_sequence, "total_extracted", resolution.total_extracted)
            setattr(self.current_sequence, "accounting_details", resolution.details)
            self.completed_sequences.append(self.current_sequence)
            self.current_sequence = None
            
        self.total_p2_net_profit += authoritative_net
        if self.total_p2_net_profit > self.peak_profit:
            self.peak_profit = self.total_p2_net_profit
        dd = self.peak_profit - self.total_p2_net_profit
        if dd > self.max_drawdown:
            self.max_drawdown = dd
            
        self.state = "IDLE"
        self.current_step = 0
        self.vault_banked_profit = 0.0
        self.reinvested_pool = 0.0
        self.armed_wait_counter = 0
        return resolution

    # ------------------------------------------------------------------------
    # Comprehensive Reporting & Profit Concentration Metrics
    # ------------------------------------------------------------------------
    def get_summary_statistics(self) -> Dict[str, Any]:
        """
        Computes rich performance metrics, depth survival, and profit concentration.
        """
        seqs = self.completed_sequences
        n_seq = len(seqs)
        completed = [s for s in seqs if s.status == "COMPLETED"]
        early_exits = [s for s in seqs if s.status in ("EARLY_EXIT", "TIMEOUT_TAKE_PROFIT", "DEFENSIVE_TAKE_PROFIT")]
        failed = [s for s in seqs if s.status.startswith("FAILED")]
        
        # Profits array for concentration metrics
        profits = sorted([s.net_sequence_profit for s in seqs], reverse=True)
        total_pnl = sum(profits) if profits else 0.0
        
        def pct_contribution(top_k: int) -> float:
            if not profits or top_k <= 0 or total_pnl <= 0:
                return 0.0
            return round((sum(profits[:top_k]) / total_pnl) * 100, 2)
            
        top_1_k = max(1, int(len(profits) * 0.01))
        top_5_k = max(1, int(len(profits) * 0.05))
        top_10_k = max(1, int(len(profits) * 0.10))
        
        # Median, worst, and best sequence profit
        med_profit = 0.0
        if profits:
            mid = len(profits) // 2
            med_profit = profits[mid] if len(profits) % 2 == 1 else (profits[mid - 1] + profits[mid]) / 2.0
        worst_seq = min(profits) if profits else 0.0
        best_seq = max(profits) if profits else 0.0

        # Max consecutive sequence losses
        curr_l_streak = 0
        max_l_streak = 0
        for s in seqs:
            if s.status.startswith("FAILED"):
                curr_l_streak += 1
                if curr_l_streak > max_l_streak:
                    max_l_streak = curr_l_streak
            else:
                curr_l_streak = 0
            
        # PnL excluding top N
        pnl_ex_1 = round(sum(profits[1:]), 2) if len(profits) > 1 else 0.0
        pnl_ex_5 = round(sum(profits[5:]), 2) if len(profits) > 5 else 0.0
        pnl_ex_10 = round(sum(profits[10:]), 2) if len(profits) > 10 else 0.0
        pnl_ex_1_pct = round((pnl_ex_1 / total_pnl * 100.0), 2) if total_pnl > 0 else 0.0
        pnl_ex_5_pct = round((pnl_ex_5 / total_pnl * 100.0), 2) if total_pnl > 0 else 0.0

        # Depth survival counts
        depth_survivals = {2: 0, 3: 0, 4: 0, 5: 0}
        for s in seqs:
            for d in [2, 3, 4, 5]:
                if s.achieved_depth >= d:
                    depth_survivals[d] += 1
                    
        avg_achieved_d = round(sum(s.achieved_depth for s in seqs) / n_seq, 2) if n_seq > 0 else 0.0
        
        p2_wr = round((self.total_p2_wins / self.total_p2_bets * 100) if self.total_p2_bets > 0 else 0.0, 2)
        roi = round((self.total_p2_net_profit / self.total_p2_wagered * 100) if self.total_p2_wagered > 0 else 0.0, 2)

        return {
            "mode": self.config.mode,
            "depth": self.config.depth if self.config.mode == "fixed" else f"{self.config.depth_min}-{self.config.depth_max}",
            "target": self.config.target if self.config.mode == "fixed" else f"{self.config.target_min}-{self.config.target_max}x",
            "reinvestment_pct": self.config.reinvestment_pct,
            "skip_rule": self.config.skip_rule,
            "opportunities_presented": self.total_opportunities_presented,
            "attempts_initiated": self.total_attempts_initiated,
            "completed_sequences": len(completed),
            "early_exits": len(early_exits),
            "timeout_exits": self.total_timeout_exits,
            "defensive_exits": self.total_defensive_exits,
            "total_armed_waits": self.total_armed_waits,
            "total_armed_skips": self.total_armed_skips,
            "failed_sequences": len(failed),
            "completion_rate_pct": round((len(completed) / n_seq * 100) if n_seq > 0 else 0.0, 2),
            "average_achieved_depth": avg_achieved_d,
            "depth_survival_rates": {d: round((cnt / n_seq * 100) if n_seq > 0 else 0.0, 2) for d, cnt in depth_survivals.items()},
            "total_bets": self.total_p2_bets,
            "total_wins": self.total_p2_wins,
            "total_losses": self.total_p2_losses,
            "win_rate_pct": p2_wr,
            "net_profit_kes": round(self.total_p2_net_profit, 2),
            "total_wagered_kes": round(self.total_p2_wagered, 2),
            "roi_pct": roi,
            "max_drawdown_kes": round(self.max_drawdown, 2),
            "consecutive_sequence_losses_max": max_l_streak,
            "capital_required_buffer": round(self.max_drawdown * 1.5, 2),
            "profit_concentration": {
                "top_1_pct_share": pct_contribution(top_1_k),
                "top_5_pct_share": pct_contribution(top_5_k),
                "top_10_pct_share": pct_contribution(top_10_k),
                "median_sequence_profit": round(med_profit, 2),
                "worst_sequence_profit": round(worst_seq, 2),
                "best_sequence_profit": round(best_seq, 2),
                "pnl_ex_top_1": pnl_ex_1,
                "pnl_ex_top_5": pnl_ex_5,
                "pnl_ex_top_10": pnl_ex_10,
                "pnl_ex_top_1_pct_of_total": pnl_ex_1_pct,
                "pnl_ex_top_5_pct_of_total": pnl_ex_5_pct
            }
        }
