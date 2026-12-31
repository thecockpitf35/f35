#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
 FinalStakeInjector – Production-Grade Deep-Martingale Stake Injector
=============================================================================
Injects additional stake on top of the primary AGM stake when a Martingale
sequence has reached a configurable trigger depth. Fully isolated from the
primary engine's state and math. Handles crash recovery, idempotent settlement,
explicit state machine, Decimal arithmetic, and safe config mutability.
"""

from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, InvalidOperation
from dataclasses import dataclass, asdict
from enum import Enum
from datetime import datetime, timezone
from typing import Optional, Dict, Any, Tuple
import os
import json
import threading
import time
import uuid
import logging

from injector_intelligence import (
    InjectorIntelligenceAdvisor,
    InjectorContext,
    DecisionDict,
)

logger = logging.getLogger("FinalStakeInjector")
_file_lock = threading.Lock()

KES_CENT = Decimal("0.01")
KES_UNIT = Decimal("1")


def money(value) -> Decimal:
    """Quantize a Decimal to KES cents, rounding DOWN (never over-allocate)."""
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return value.quantize(KES_CENT, rounding=ROUND_DOWN)


def money_int(value) -> Decimal:
    """Quantize DOWN to whole KES (canonical P0 stake policy: never round up)."""
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return value.quantize(KES_UNIT, rounding=ROUND_DOWN)


class InjectorState(str, Enum):
    IDLE      = "IDLE"       # Not in a sequence; ready and eligible
    ARMED     = "ARMED"      # Sequence snapshot taken, no injections placed yet
    ACTIVE    = "ACTIVE"     # At least one injection placed
    EXHAUSTED = "EXHAUSTED"  # Max depth reached without a win
    ABORTED   = "ABORTED"    # Aborted (insufficient funds, config change, etc.)
    FROZEN    = "FROZEN"     # Unknown outcome, awaiting manual reconciliation


@dataclass
class PendingBet:
    bet_id: str
    round_number: int
    base_stake: str          # Decimal serialized as string
    injection_stake: str
    total_stake: str
    injection_index: int     # 0-based index of this injection within the sequence
    sequence_id: str
    status: str              # submitted | settled | rejected | unknown
    created_at: str
    actual_injection_stake: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "PendingBet":
        known = set(cls.__dataclass_fields__.keys())
        return cls(**{k: d.get(k) for k in known if k in d})


class FinalStakeInjector:
    SCHEMA_VERSION = 2

    # ------------------------------------------------------------------ #
    # Construction & Config
    # ------------------------------------------------------------------ #
    def __init__(self, config: Optional[Dict[str, Any]] = None,
                 state_path: str = "injector_state.json"):
        cfg = config or {}

        # --- Base configuration (validated) ---
        self.enabled              = self._as_bool(cfg.get("enabled", False))
        self.trigger_after_losses = self._clamp_int(cfg.get("trigger_after_losses", 5), 0, 15)
        self.start_stake_base     = self._as_decimal(cfg.get("start_stake", 25.0), min_v=Decimal("1"))
        self.max_injection_bets   = self._clamp_int(cfg.get("max_injection_bets", 6), 1, 12)
        self.scale_with_balance   = self._as_bool(cfg.get("scale_with_balance", True))
        self.min_balance_required = self._as_decimal(cfg.get("min_balance_required", 2040.0), min_v=Decimal("0"))
        self.reference_total_cap  = self._as_decimal(cfg.get("reference_total_capital", cfg.get("reference_balance", 4075.0)), min_v=Decimal("1"))
        self.reference_prim_cap   = self._as_decimal(cfg.get("reference_primary_capital", 2500.0), min_v=Decimal("0"))
        self.safety_buffer        = self._as_decimal(cfg.get("safety_buffer", 5.0), min_v=Decimal("0"))
        self.max_stake_policy     = str(cfg.get("max_stake_policy", "abort_sequence")).lower().strip()
        if self.max_stake_policy not in ("abort_sequence", "skip_injection"):
            self.max_stake_policy = "abort_sequence"
        self.min_scale            = self._as_decimal(cfg.get("min_scale", 0.5), min_v=Decimal("0.1"))
        self.max_scale            = self._as_decimal(cfg.get("max_scale", 4.0), min_v=self.min_scale)
        self.allow_stop_loss_widening = self._as_bool(cfg.get("allow_stop_loss_widening", False))
        self.stop_loss_multiplier     = self._as_decimal(cfg.get("stop_loss_multiplier", "1.5"), min_v=Decimal("1.0"))

        # --- Runtime state ---
        self.state: InjectorState = InjectorState.IDLE
        self.injection_step: int = 0                       # # of injections already committed in current sequence
        self.sequence_id: Optional[str] = None
        self.sequence_start_stake: Decimal = money(self.start_stake_base)
        self.sequence_allocated_reserve: Decimal = Decimal("0")
        self.sequence_used_reserve: Decimal = Decimal("0")
        self.sequence_start_balance: Decimal = Decimal("0")
        self.pending_bet: Optional[PendingBet] = None
        self.last_settled_bet_id: Optional[str] = None
        self.last_abort_reason: str = ""

        # --- Scaling state ---
        self.scaled_start_stake: Decimal = money(self.start_stake_base)
        self._current_scale: Decimal = Decimal("1")
        self._last_seen_balance: Optional[Decimal] = None
        self._initialized: bool = False

        # --- Intelligence advisor (optional) ---
        intel_cfg = cfg.get("intelligence", {}) if isinstance(cfg, dict) else {}
        if not isinstance(intel_cfg, dict):
            intel_cfg = {}
        state_path_intel = intel_cfg.get("state_path", "injector_telemetry.json")
        try:
            self.advisor = InjectorIntelligenceAdvisor(intel_cfg, state_path=state_path_intel)
        except Exception as e:
            logger.error(f"💉 [Injector] Failed to initialize advisor: {e}")
            self.advisor = None

        self._last_decision: Optional[DecisionDict] = None

        # Instance lock guards state transitions against concurrent disable/commit/settle races
        self._state_lock = threading.RLock()

        self.state_path = cfg.get("state_path", state_path) if isinstance(cfg, dict) else state_path
        self._load_state()

    def _get_state_lock(self) -> threading.RLock:
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._state_lock = lock
        return lock

    @staticmethod
    def _is_non_auto_rearm_reason(reason: str) -> bool:
        r = str(reason or "").lower()
        return any(
            tag in r
            for tag in (
                "operator_disabled",
                "operator_halt",
                "global_halt",
                "safety_halt",
                "config_disabled",
                "turbo_abort",
            )
        )

    @staticmethod
    def _as_bool(v) -> bool:
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on", "enabled")
        return bool(v)

    @staticmethod
    def _as_decimal(v, min_v: Optional[Decimal] = None) -> Decimal:
        try:
            d = Decimal(str(v))
            if not d.is_finite():
                raise InvalidOperation()
            if min_v is not None and d < min_v:
                d = min_v
            return d
        except Exception:
            return min_v if min_v is not None else Decimal("0")

    @staticmethod
    def _clamp_int(v, lo: int, hi: int) -> int:
        try:
            n = int(v)
        except Exception:
            n = lo
        return max(lo, min(hi, n))

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    def initialize_from_balance(self, balance: Decimal) -> None:
        """Compute scaled stake for the given balance. NEVER resets an active sequence."""
        bal = self._as_decimal(balance, min_v=Decimal("0"))
        self._last_seen_balance = bal
        self._apply_scaling(bal)
        self._initialized = True
        self.refresh_eligibility(bal)
        self._save_state()

    def refresh_eligibility(self, balance: Decimal) -> None:
        """Re-check the injector's ability to operate. Never resets scaling for active sequences."""
        with self._get_state_lock():
            bal = self._as_decimal(balance, min_v=Decimal("0"))
            self._last_seen_balance = bal

            if not self._initialized or self.state == InjectorState.IDLE:
                self._apply_scaling(bal)
                self._initialized = True

            eligible = self.enabled and bal >= self.min_balance_required

            # If a live sequence exists and we become ineligible, abort safely
            if self.state in (InjectorState.ARMED, InjectorState.ACTIVE) and not eligible:
                self.abort_sequence(
                    reason=f"ineligible (balance={bal} < min={self.min_balance_required} or disabled)"
                )
                return

            if not eligible:
                return
            if self.state == InjectorState.ABORTED:
                if self._is_non_auto_rearm_reason(self.last_abort_reason):
                    logger.info(
                        f"💉 [Injector] Holding ABORTED state (reason='{self.last_abort_reason}'); "
                        "not auto-re-arming on balance check."
                    )
                    return
                logger.info("💉 [Injector] Re-arming from ABORTED (balance restored).")
                self._transition(InjectorState.IDLE)

    def _apply_scaling(self, balance: Decimal) -> None:
        """Compute the scaled start stake from the current balance."""
        if not self.scale_with_balance:
            self.scaled_start_stake = money_int(self.start_stake_base)
            self._current_scale = Decimal("1")
            return
        ref = self.reference_total_cap if self.reference_total_cap > 0 else Decimal("4075")
        scale = balance / ref
        scale = max(self.min_scale, min(self.max_scale, scale))
        self._current_scale = scale
        raw = self.start_stake_base * scale
        if raw < Decimal("1"):
            raw = Decimal("1")
        self.scaled_start_stake = money_int(raw)

    def _compute_reserve(self, start_stake: Decimal) -> Decimal:
        factor = (Decimal(2) ** self.max_injection_bets) - Decimal(1)
        return money(start_stake * factor)

    def _build_context(
        self,
        base_stake: Decimal,
        martingale_step: int,
        available_balance: Decimal,
        other_exposure: Decimal = Decimal("0"),
        engine=None,
    ) -> InjectorContext:
        """Build the immutable context passed to the advisor."""
        comp: Dict[str, Any] = {}
        nro_disparity: Optional[float] = None
        markov_probs: List[float] = [0.25, 0.25, 0.25, 0.25]
        primary_M: Optional[int] = None

        if engine is not None:
            comp = getattr(engine, "last_composite", None) or {}
            if not isinstance(comp, dict):
                comp = {}
            raw_M = getattr(engine, "current_M", None) or getattr(engine, "base_M", None)
            if isinstance(raw_M, (int, float)):
                primary_M = int(raw_M)
            else:
                primary_M = None
            try:
                if hasattr(engine, "neural_optimizer") and engine.neural_optimizer is not None:
                    _, _, nro_disparity = engine.neural_optimizer.get_optimal_adjustment(engine)
                    mc = getattr(engine.neural_optimizer, "markov_classifier", None)
                    if mc is not None:
                        quadrant = comp.get("quadrant", "Q1_NORMAL_COLD")
                        probs = mc.get_transition_probs_from_state(quadrant)
                        if probs and len(probs) == 4:
                            markov_probs = [float(p) for p in probs]
            except Exception as e:
                logger.debug(f"💉 [Injector] Context probe note: {e}")

        alloc_res = self.sequence_allocated_reserve
        if alloc_res <= Decimal("0"):
            alloc_res = self._compute_reserve(base_stake)

        return InjectorContext(
            base_stake=base_stake,
            trigger_after_losses=self.trigger_after_losses,
            available_balance=available_balance,
            safety_buffer=self.safety_buffer,
            sequence_allocated_reserve=alloc_res,
            sequence_used_reserve=self.sequence_used_reserve,
            injection_step=self.injection_step,
            max_injection_bets=self.max_injection_bets,
            start_stake_base=self.start_stake_base,
            current_scale=self._current_scale,
            composite=comp,
            nro_disparity=nro_disparity,
            markov_probs=markov_probs,
            martingale_step=martingale_step,
            primary_M=primary_M,
            other_exposure=other_exposure,
        )

    # ------------------------------------------------------------------ #
    # Sequence lifecycle
    # ------------------------------------------------------------------ #
    def start_sequence(
        self,
        balance: Decimal,
        sequence_id: Optional[str] = None,
        override_start_stake: Optional[Decimal] = None,
        override_reserve_ceiling: Optional[Decimal] = None,
    ) -> bool:
        """Snapshot allocation for a new injection sequence."""
        with self._get_state_lock():
            bal = self._as_decimal(balance, min_v=Decimal("0"))

            if not self.enabled:
                return False
            if bal < self.min_balance_required:
                return False
            if self.state in (InjectorState.ARMED, InjectorState.ACTIVE, InjectorState.FROZEN, InjectorState.EXHAUSTED):
                return False
            if self.state == InjectorState.ABORTED and self._is_non_auto_rearm_reason(self.last_abort_reason):
                logger.warning(
                    f"💉 [Injector] start_sequence refused: ABORTED reason='{self.last_abort_reason}' requires explicit reset/re-enable."
                )
                return False

            # Dynamically calculate start stake for the new sequence from current balance snapshot
            self._apply_scaling(bal)
            self._initialized = True

            # Advisor may provide a boosted / calibrated first-sequence start stake
            if override_start_stake is not None and override_start_stake > 0:
                self.sequence_start_stake = money_int(override_start_stake)
            else:
                self.sequence_start_stake = money_int(self.scaled_start_stake)

            self.sequence_id = sequence_id or f"inj_{int(time.time())}_{uuid.uuid4().hex[:8]}"
            if override_reserve_ceiling is not None and override_reserve_ceiling > 0:
                self.sequence_allocated_reserve = money(override_reserve_ceiling)
            else:
                self.sequence_allocated_reserve = self._compute_reserve(self.sequence_start_stake)
            self.sequence_used_reserve      = Decimal("0")
            self.sequence_start_balance     = bal
            self.injection_step             = 0
            self.last_abort_reason          = ""
            self._transition(InjectorState.ARMED)

            logger.info(
                f"💉 [Injector] Sequence ARMED | id={self.sequence_id} | "
                f"start_stake={self.sequence_start_stake} | reserve={self.sequence_allocated_reserve} | "
                f"max_bets={self.max_injection_bets} | trigger_after={self.trigger_after_losses}"
            )
            self._save_state()
            return True

    def preview_injection(
        self,
        base_stake: Decimal,
        martingale_step: int,
        active_sequence: bool,
        available_balance: Decimal,
        other_exposure: Decimal = Decimal("0"),
        max_total_stake: Optional[Decimal] = None,
        engine=None,
        depth_confidence: Optional[float] = None,
        seq_pattern_prob: Optional[float] = None,
        chaos_confidence: Optional[float] = None,
        cold_risk_score: Optional[float] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """
        PURE function: determines whether an injection should be added now.
        Does not mutate state except auto-exhaustion check.

        When advisor is present, modulates effective trigger, stake, and reserve envelope.
        """
        result = {
            "inject":                    False,
            "injection_stake":           Decimal("0"),
            "total_stake":               money_int(base_stake),
            "reason":                    "",
            "abort_sequence":            False,
            "start_sequence":            False,
            "decision":                  None,
            "adaptive_trigger_used":     int(self.trigger_after_losses),
            "effective_reserve_ceiling": None,
        }

        if not self.enabled or not active_sequence:
            if not self.enabled:
                result["reason"] = "injector_disabled"
            return result

        # ------------------------------------------------------------------
        # Advisory layer evaluation
        # ------------------------------------------------------------------
        decision: Optional[DecisionDict] = None
        effective_trigger = int(self.trigger_after_losses)
        effective_base_stake = money_int(self.scaled_start_stake)

        if getattr(self, "advisor", None) is not None:
            try:
                ctx = self._build_context(
                    base_stake=money_int(self.scaled_start_stake),
                    martingale_step=martingale_step,
                    available_balance=available_balance,
                    other_exposure=other_exposure,
                    engine=engine,
                )
                ctx.depth_confidence = depth_confidence
                ctx.seq_pattern_prob = seq_pattern_prob
                ctx.chaos_confidence = chaos_confidence
                ctx.cold_risk_score  = cold_risk_score

                decision = self.advisor.advise(ctx)
                effective_trigger = int(decision.adaptive_trigger)
                effective_base_stake = money_int(decision.effective_stake)
                result["decision"] = decision
                result["adaptive_trigger_used"] = effective_trigger
                result["effective_reserve_ceiling"] = getattr(decision, "effective_reserve_ceiling", None)
                self._last_decision = decision
            except Exception as e:
                logger.warning(f"💉 [Injector] Advisor call failed, falling back to base: {e}")
                decision = None
                effective_trigger = int(self.trigger_after_losses)
                effective_base_stake = money_int(self.scaled_start_stake)
                result["adaptive_trigger_used"] = effective_trigger

        if martingale_step < effective_trigger:
            return result

        # ─────────────────────────────────────────────────────────────────
        # BUG FIX A: preview must respect min_balance_required, not just
        # check available_balance for the immediate bet. Otherwise the
        # physical stake is inflated by an injection that commit will
        # silently refuse — and the injector state never advances.
        # ─────────────────────────────────────────────────────────────────
        if available_balance < self.min_balance_required:
            result["reason"] = (
                f"balance {available_balance} < min_balance_required {self.min_balance_required}"
            )
            return result

        if self.state in (InjectorState.FROZEN, InjectorState.ABORTED, InjectorState.EXHAUSTED):
            result["reason"] = f"injector state={self.state.value}, holding"
            return result

        if self.state == InjectorState.IDLE:
            result["start_sequence"] = True

        if self.state in (InjectorState.ARMED, InjectorState.ACTIVE):
            if self.injection_step >= self.max_injection_bets:
                self._transition(InjectorState.EXHAUSTED)
                result["reason"] = "max_injection_bets reached"
                self._save_state()
                return result

        if self.state in (InjectorState.ARMED, InjectorState.ACTIVE):
            next_stake = money_int(self.sequence_start_stake * (Decimal(2) ** self.injection_step))
            remaining  = self.sequence_allocated_reserve - self.sequence_used_reserve
            if next_stake > remaining:
                self._transition(InjectorState.EXHAUSTED)
                result["reason"] = f"reserve exhausted ({remaining} < {next_stake})"
                self._save_state()
                return result
        else:
            # IDLE: use advisor-scaled / boosted stake for step 0
            next_stake = money_int(effective_base_stake)
            if decision is not None and getattr(decision, "effective_reserve_ceiling", None) is not None:
                remaining = money(decision.effective_reserve_ceiling)
            else:
                remaining = self._compute_reserve(next_stake)

        total_needed = base_stake + next_stake + other_exposure + self.safety_buffer
        if total_needed > available_balance:
            result["reason"] = (
                f"insufficient balance: need {total_needed} > have {available_balance}"
            )
            return result

        total_stake = money_int(base_stake + next_stake)

        if max_total_stake is not None and total_stake > max_total_stake:
            if self.max_stake_policy == "abort_sequence":
                result["abort_sequence"] = True
                result["reason"] = (
                    f"total {total_stake} > max {max_total_stake} (policy=abort)"
                )
                return result
            else:
                result["reason"] = (
                    f"skip: total {total_stake} > max {max_total_stake} (policy=skip)"
                )
                return result

        result["inject"]          = True
        result["injection_stake"] = next_stake
        result["total_stake"]     = total_stake
        adv_note = f" [advisor: {decision.reason}]" if decision is not None else ""
        result["reason"] = (
            f"Injection #{self.injection_step + 1}/{self.max_injection_bets}: "
            f"+{next_stake} KES (reserve {remaining - next_stake} left){adv_note}"
        )
        return result

    def commit_injection(
        self,
        base_stake: Decimal,
        injection_stake: Decimal,
        round_number: int,
        balance: Decimal,
        override_start_stake: Optional[Decimal] = None,
        override_reserve_ceiling: Optional[Decimal] = None,
        **kwargs,
    ) -> str:
        """Record that an injection bet has been placed. Returns bet_id or ''."""
        if injection_stake <= 0:
            return ""

        with self._get_state_lock():
            if not self.enabled:
                logger.warning(
                    f"💉 [Injector] commit_injection refused: module is disabled (state={self.state.value})."
                )
                return ""

            # Defensive: refuse to commit from terminal states
            if self.state in (InjectorState.FROZEN, InjectorState.ABORTED, InjectorState.EXHAUSTED):
                logger.warning(f"💉 [Injector] commit_injection refused: state={self.state.value}.")
                return ""

            if self.state == InjectorState.IDLE:
                if not self.start_sequence(
                    balance=balance,
                    override_start_stake=override_start_stake,
                    override_reserve_ceiling=override_reserve_ceiling,
                ):
                    logger.warning("💉 [Injector] commit_injection refused: could not start sequence.")
                    return ""

            # Canonical P0 floor rounding & reserve ceiling guard (never over-commit reserve)
            base_d = money(base_stake)
            inj_d = money_int(injection_stake)
            remaining_res = money(max(Decimal("0"), self.sequence_allocated_reserve - self.sequence_used_reserve))
            if inj_d > remaining_res:
                inj_d = money_int(remaining_res)
            if inj_d < KES_UNIT:
                logger.warning(
                    f"💉 [Injector] commit_injection refused: floored injection={inj_d} < 1 KES "
                    f"(requested={injection_stake}, remaining_reserve={remaining_res})."
                )
                return ""

            bet_id = f"bet_{int(time.time())}_{uuid.uuid4().hex[:8]}"
            total  = money(base_d + inj_d)

            self.sequence_used_reserve = money(self.sequence_used_reserve + inj_d)
            self.injection_step += 1
            self._transition(InjectorState.ACTIVE)

            self.pending_bet = PendingBet(
                bet_id=bet_id,
                round_number=int(round_number),
                base_stake=str(base_d),
                injection_stake=str(inj_d),
                total_stake=str(total),
                injection_index=self.injection_step - 1,
                sequence_id=self.sequence_id or "",
                status="submitted",
                created_at=datetime.now(timezone.utc).isoformat(),
            )
            self._save_state()
            logger.info(
                f"💉 [Injector] Committed injection #{self.injection_step} | bet_id={bet_id} | "
                f"base={base_stake} inj={injection_stake} total={total} KES | "
                f"reserve_used={self.sequence_used_reserve}/{self.sequence_allocated_reserve}"
            )
            return bet_id

    def settle(
        self,
        outcome: str,
        injected_amount: Decimal = Decimal("0"),
        bet_id: Optional[str] = None,
    ) -> bool:
        """
        Settle the pending bet. Idempotent per bet_id.
        outcome in {'win', 'loss', 'void', 'rejected', 'unknown', 'refunded'}.
        """
        with self._get_state_lock():
            return self._settle_unlocked(outcome=outcome, injected_amount=injected_amount, bet_id=bet_id)

    def _settle_unlocked(
        self,
        outcome: str,
        injected_amount: Decimal = Decimal("0"),
        bet_id: Optional[str] = None,
    ) -> bool:
        if bet_id is not None and self.last_settled_bet_id == bet_id:
            logger.info(f"💉 [Injector] bet_id={bet_id} already settled (idempotent).")
            return False

        if self.pending_bet is not None and bet_id is not None and self.pending_bet.bet_id != bet_id:
            logger.warning(
                f"💉 [Injector] settle() bet_id mismatch "
                f"({bet_id} != pending {self.pending_bet.bet_id}); ignoring."
            )
            return False

        outcome_norm = (outcome or "").strip().lower()

        # Reconcile actual injected_amount vs reserved pending_bet.injection_stake
        # whenever caller supplies an explicit non-zero/different confirmed amount.
        if (
            self.pending_bet is not None
            and injected_amount is not None
            and outcome_norm in ("win", "loss")
        ):
            try:
                actual_inj = money_int(injected_amount)
                committed_inj = money(self.pending_bet.injection_stake)
                if actual_inj >= Decimal("0") and injected_amount != Decimal("0"):
                    self.pending_bet.actual_injection_stake = str(actual_inj)
                    if actual_inj != committed_inj:
                        delta = money(actual_inj - committed_inj)
                        self.sequence_used_reserve = money(
                            max(Decimal("0"), self.sequence_used_reserve + delta)
                        )
                        logger.warning(
                            f"💉 [Injector] Reconciled reserve delta={delta:+} KES "
                            f"(committed={committed_inj}, actual={actual_inj}) for bet_id={bet_id}."
                        )
            except Exception as rec_err:
                logger.debug(f"💉 [Injector] Reserve reconciliation note: {rec_err}")

        if outcome_norm == "unknown":
            logger.error(
                f"💉 [Injector] UNKNOWN outcome for bet_id={bet_id}. FREEZING for manual reconcile."
            )
            self.last_abort_reason = "unknown_outcome_requires_reconcile"
            self._transition(InjectorState.FROZEN)
            self._save_state()
            return False

        if outcome_norm in ("void", "rejected", "refunded"):
            logger.info(
                f"💉 [Injector] Non-bettable outcome '{outcome_norm}' for bet_id={bet_id}; "
                f"rolling back reserve and progression."
            )
            if self.pending_bet is not None:
                try:
                    raw_inj = self.pending_bet.actual_injection_stake or self.pending_bet.injection_stake
                    inj_amt = Decimal(raw_inj)
                    self.sequence_used_reserve = money(
                        max(Decimal("0"), self.sequence_used_reserve - inj_amt)
                    )
                    self.injection_step = max(0, self.injection_step - 1)
                    if self.injection_step == 0:
                        if not self.enabled:
                            self._transition(InjectorState.ABORTED)
                            if not self._is_non_auto_rearm_reason(self.last_abort_reason):
                                self.last_abort_reason = f"operator_disabled_resolved_{outcome_norm}"
                        else:
                            self._transition(InjectorState.ARMED)
                except Exception as e:
                    logger.warning(f"💉 [Injector] Reserve rollback failed: {e}")
            elif self.state == InjectorState.FROZEN and not self.enabled:
                self._transition(InjectorState.ABORTED)
                if not self._is_non_auto_rearm_reason(self.last_abort_reason):
                    self.last_abort_reason = f"operator_disabled_resolved_{outcome_norm}"
            self.pending_bet = None
            if bet_id is not None:
                self.last_settled_bet_id = bet_id
            self._save_state()
            return True

        if outcome_norm == "win":
            logger.info(
                f"💉 [Injector] Sequence WON at injection step {self.injection_step}."
            )
            if getattr(self, "advisor", None) is not None and getattr(self, "_last_decision", None) is not None:
                try:
                    self.advisor.record_outcome(self._last_decision, won=True)
                except Exception as e:
                    logger.debug(f"💉 [Injector] Advisor record_outcome note: {e}")
            self._reset_to_idle()
            if bet_id is not None:
                self.last_settled_bet_id = bet_id
            self.pending_bet = None
            self._save_state()
            return True

        if outcome_norm == "loss":
            logger.info(
                f"💉 [Injector] Loss at injection step {self.injection_step} | "
                f"used reserve {self.sequence_used_reserve}/{self.sequence_allocated_reserve}"
            )
            if getattr(self, "advisor", None) is not None and getattr(self, "_last_decision", None) is not None:
                try:
                    self.advisor.record_outcome(self._last_decision, won=False)
                except Exception as e:
                    logger.debug(f"💉 [Injector] Advisor record_outcome note: {e}")
            self.pending_bet = None
            if bet_id is not None:
                self.last_settled_bet_id = bet_id

            if self.injection_step >= self.max_injection_bets:
                self._transition(InjectorState.EXHAUSTED)
                logger.warning("💉 [Injector] Sequence exhausted (max depth).")
            elif self.sequence_used_reserve >= self.sequence_allocated_reserve:
                self._transition(InjectorState.EXHAUSTED)
                logger.warning("💉 [Injector] Sequence exhausted (reserve depleted).")
            elif self.state == InjectorState.FROZEN:
                if not self.enabled:
                    self._transition(InjectorState.ABORTED)
                    if not self.last_abort_reason or self.last_abort_reason == "unknown_outcome_requires_reconcile":
                        self.last_abort_reason = "operator_disabled_resolved_loss"
                else:
                    self._transition(InjectorState.ACTIVE)

            self._save_state()
            return True

        logger.warning(f"💉 [Injector] Unrecognized outcome='{outcome_norm}'. Freezing.")
        self._transition(InjectorState.FROZEN)
        self.last_abort_reason = f"unrecognized_outcome:{outcome_norm}"
        self._save_state()
        return False

    # ------------------------------------------------------------------ #
    # Abort / Reset / Reconcile
    # ------------------------------------------------------------------ #
    def abort_sequence(self, reason: str) -> None:
        with self._get_state_lock():
            if self.state in (InjectorState.IDLE, InjectorState.ABORTED):
                return
            if self.state == InjectorState.FROZEN:
                logger.warning(
                    f"💉 [Injector] abort_sequence requested while FROZEN ({reason}); "
                    f"preserving pending bet for manual resolution."
                )
                self.last_abort_reason = f"abort_deferred_frozen: {reason}"
                self._save_state()
                return

            logger.warning(f"💉 [Injector] ABORT: {reason}")
            self.last_abort_reason = reason
            self.pending_bet = None
            self.injection_step = 0
            self.sequence_used_reserve = Decimal("0")
            self._transition(InjectorState.ABORTED)
            self._save_state()

    def disable(self, reason: str = "operator_disabled") -> Dict[str, Any]:
        """Atomically disable injector AND abort any armed/active sequence (preserving FROZEN)."""
        with self._get_state_lock():
            prev_state = self.state.value
            was_active = self.is_active_sequence()
            self.enabled = False
            if self.state in (InjectorState.ARMED, InjectorState.ACTIVE):
                self.abort_sequence(reason=reason)
            elif self.state == InjectorState.IDLE and reason:
                self.last_abort_reason = reason
                self._save_state()
            else:
                if self.state == InjectorState.ABORTED and reason and not self._is_non_auto_rearm_reason(self.last_abort_reason):
                    self.last_abort_reason = reason
                self._save_state()
            return {
                "enabled": bool(self.enabled),
                "previous_state": prev_state,
                "state": self.state.value,
                "sequence_aborted": bool(was_active and self.state == InjectorState.ABORTED),
                "frozen_pending": bool(self.state == InjectorState.FROZEN),
                "pending_bet": bool(self.pending_bet is not None),
                "verified": (not self.enabled) and (not self.is_active_sequence()),
            }

    def manual_resolve(self, outcome: str) -> Tuple[bool, str]:
        """Manual resolution for FROZEN state (via /injector_resolve)."""
        with self._get_state_lock():
            if self.state != InjectorState.FROZEN:
                return False, f"Not in FROZEN state (current: {self.state.value})."
            pending_id = self.pending_bet.bet_id if self.pending_bet else None
            inj_amt = Decimal(self.pending_bet.actual_injection_stake or self.pending_bet.injection_stake) if self.pending_bet else Decimal("0")
            self._settle_unlocked(outcome=outcome, injected_amount=inj_amt, bet_id=pending_id)
            return True, f"Manual resolution '{outcome}' applied."

    def reset_on_primary_cycle_complete(self, won: bool = True) -> None:
        """Called when the primary Martingale sequence completes (win or reset)."""
        with self._get_state_lock():
            if self.state == InjectorState.FROZEN:
                logger.warning("💉 [Injector] Primary cycle reset, but injector is FROZEN; keeping FROZEN until manual resolve.")
                return
            if not self.enabled or (self.state == InjectorState.ABORTED and self._is_non_auto_rearm_reason(self.last_abort_reason)):
                logger.info(
                    f"💉 [Injector] Primary cycle completed (won={won}); preserving disabled/halted state "
                    f"(enabled={self.enabled}, state={self.state.value}, reason='{self.last_abort_reason}')."
                )
                return
            logger.info(f"💉 [Injector] Primary cycle completed (won={won}); resetting injector state ({self.state.value} -> IDLE).")
            self._reset_to_idle()
            self._save_state()

    def _reset_to_idle(self) -> None:
        self.injection_step = 0
        self.sequence_used_reserve = Decimal("0")
        self.sequence_id = None
        self.last_abort_reason = ""
        self._transition(InjectorState.IDLE)

    def _transition(self, new_state: InjectorState) -> None:
        if self.state == new_state:
            return
        logger.info(f"💉 [Injector] state: {self.state.value} -> {new_state.value}")
        self.state = new_state

    # ------------------------------------------------------------------ #
    # Query helpers
    # ------------------------------------------------------------------ #
    @property
    def start_stake_scaled(self) -> Decimal:
        """Alias for scaled_start_stake."""
        return self.scaled_start_stake

    def is_active_sequence(self) -> bool:
        return self.state in (InjectorState.ARMED, InjectorState.ACTIVE)

    def has_pending_bet(self) -> bool:
        return self.pending_bet is not None

    def get_effective_stop_loss(self, base_stop_loss: Decimal) -> Decimal:
        """Returns the stop-loss to apply. Only widens when explicitly enabled."""
        if not self.allow_stop_loss_widening or not self.is_active_sequence():
            return base_stop_loss
        return base_stop_loss * self.stop_loss_multiplier

    def get_status_dict(self) -> Dict[str, Any]:
        remaining = self.sequence_allocated_reserve - self.sequence_used_reserve
        current_inj = (
            money(self.sequence_start_stake * (Decimal(2) ** self.injection_step))
            if self.is_active_sequence() else Decimal("0")
        )
        return {
            "schema_version": self.SCHEMA_VERSION,
            "module_role": "final_stake_injector",
            "separate_turbo_mode": False,
            "enabled": self.enabled,
            "state": self.state.value,
            "armed_or_active": self.is_active_sequence(),
            "frozen": self.state == InjectorState.FROZEN,
            "trigger_after_losses": self.trigger_after_losses,
            "max_injection_bets": self.max_injection_bets,
            "start_stake_base": str(self.start_stake_base),
            "scaled_start_stake": str(self.scaled_start_stake),
            "min_balance_required": str(self.min_balance_required),
            "allow_stop_loss_widening": self.allow_stop_loss_widening,
            "sequence_id": self.sequence_id or "",
            "injection_step": self.injection_step,
            "current_injection_stake": str(current_inj),
            "sequence_start_stake": str(self.sequence_start_stake),
            "sequence_allocated_reserve": str(self.sequence_allocated_reserve),
            "sequence_used_reserve": str(self.sequence_used_reserve),
            "sequence_remaining_reserve": str(money(max(Decimal("0"), remaining))),
            "sequence_start_balance": str(self.sequence_start_balance),
            "pending_bet": self.pending_bet.to_dict() if self.pending_bet else None,
            "last_settled_bet_id": self.last_settled_bet_id or "",
            "last_abort_reason": self.last_abort_reason,
            "intelligence": (
                self.advisor.get_summary()
                if getattr(self, "advisor", None) is not None
                else {}
            ),
        }

    def format_telegram_status(self, available_balance: Optional[Decimal] = None) -> str:
        """Render markdown status report for Telegram /injector_status command."""
        st_dict = self.get_status_dict()
        state_badge = {
            "IDLE": "⚪ IDLE (Eligible)",
            "ARMED": "🟡 ARMED (Ready to Inject)",
            "ACTIVE": "🟢 ACTIVE (In Sequence)",
            "EXHAUSTED": "🔴 EXHAUSTED (Max Depth Reached)",
            "ABORTED": "⚠️ ABORTED (Safety Abort)",
            "FROZEN": "🧊 FROZEN (Pending Manual Resolution)",
        }.get(self.state.value, self.state.value)

        bal_str = f"{available_balance:.2f} KES" if available_balance is not None else "N/A"
        next_inj = st_dict.get("current_injection_stake", "0.00")
        if self.state == InjectorState.IDLE:
            next_inj = str(self.scaled_start_stake)

        lines = [
            "💉 *FINAL STAKE INJECTOR (TURBO EXPLOIT) STATUS* 💉",
            "",
            f"• *Module Enabled:* `{'🟢 ON' if self.enabled else '🔴 OFF'}`",
            f"• *Current State:* `{state_badge}`",
            f"• *Active Balance:* `{bal_str}`",
            "",
            "⚙️ *Configuration & Thresholds:*",
            f"  • *Activation Trigger:* `>= {self.trigger_after_losses}` consecutive primary losses",
            f"  • *Base Starting Stake:* `{self.start_stake_base}` KES",
            f"  • *Current Scaled Stake:* `{self.scaled_start_stake}` KES (Scale: `{self._current_scale:.2f}x`)",
            f"  • *Max Sequence Depth:* `{self.max_injection_bets}` wagers",
            f"  • *Min Balance Floor:* `{self.min_balance_required}` KES",
            f"  • *Safety Buffer:* `{self.safety_buffer}` KES",
            f"  • *Stop-Loss Widening:* `{'YES (' + str(self.stop_loss_multiplier) + 'x)' if self.allow_stop_loss_widening else 'NO (Hard Protected)'}`",
            "",
            "📊 *Active Sequence Ledger:*",
            f"  • *Sequence ID:* `{self.sequence_id or 'None'}`",
            f"  • *Injection Step:* `#{self.injection_step} of {self.max_injection_bets}`",
            f"  • *Next Injection Stake:* `+{next_inj} KES`",
            f"  • *Allocated Reserve:* `{st_dict.get('sequence_allocated_reserve', '0.00')} KES`",
            f"  • *Used Reserve:* `{st_dict.get('sequence_used_reserve', '0.00')} KES`",
            f"  • *Remaining Reserve:* `{st_dict.get('sequence_remaining_reserve', '0.00')} KES`",
        ]

        if self.pending_bet:
            lines.extend([
                "",
                "⏳ *Pending Bet In Flight:*",
                f"  • *Bet ID:* `{self.pending_bet.bet_id}`",
                f"  • *Round:* `#{self.pending_bet.round_number}`",
                f"  • *Base Stake:* `{self.pending_bet.base_stake} KES`",
                f"  • *Injected Stake:* `+{self.pending_bet.injection_stake} KES`",
                f"  • *Total Wagered:* `{self.pending_bet.total_stake} KES`",
                f"  • *Submitted At:* `{self.pending_bet.created_at}`",
            ])

        if getattr(self, "advisor", None) is not None:
            adv_summ = self.advisor.get_summary()
            a_st = "🟢 ON" if adv_summ.get("enabled") else "🔴 OFF"
            t1 = "ON" if adv_summ.get("adaptive_trigger_enabled") else "OFF"
            t2 = "ON" if adv_summ.get("adaptive_boost_enabled") else "OFF"
            t_recs = adv_summ.get("telemetry_count", 0)
            lines.extend([
                "",
                "🧠 *Injector Intelligence Advisor:*",
                f"  • *Advisor Status:* `{a_st}` | T1 (Trigger): `{t1}` | T2 (Boost): `{t2}`",
                f"  • *Telemetry Records:* `{t_recs}` samples (Win Rate: `{adv_summ.get('win_rate', 0.0)*100:.1f}%`)",
            ])

        if self.last_abort_reason:
            lines.extend([
                "",
                f"⚠️ *Last Alert/Abort Reason:* `{self.last_abort_reason}`",
            ])

        lines.extend([
            "",
            "💡 *Commands:* `/injector [on/off]` | `/set_injector_trigger <losses>` | `/set_injector_stake <amount>` | `/set_injector_depth <bets>` | `/injector_resolve <outcome>`"
        ])

        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    # Persistence (atomic)
    # ------------------------------------------------------------------ #
    def _load_state(self) -> None:
        if not os.path.exists(self.state_path) or os.path.getsize(self.state_path) == 0:
            return
        try:
            with _file_lock:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            if not isinstance(data, dict):
                self.state = InjectorState.FROZEN
                self.last_abort_reason = "corrupt_state_non_dict_fail_closed"
                return
            try:
                self.state = InjectorState(data.get("state", "IDLE"))
            except Exception:
                self.state = InjectorState.FROZEN
                self.last_abort_reason = f"corrupt_state_value_fail_closed:{data.get('state')}"

            self.injection_step = int(data.get("injection_step", 0))
            self.sequence_id = data.get("sequence_id") or None
            self.sequence_start_stake       = Decimal(str(data.get("sequence_start_stake", "0")))
            self.sequence_allocated_reserve = Decimal(str(data.get("sequence_allocated_reserve", "0")))
            self.sequence_used_reserve      = Decimal(str(data.get("sequence_used_reserve", "0")))
            self.sequence_start_balance     = Decimal(str(data.get("sequence_start_balance", "0")))
            self.last_settled_bet_id        = data.get("last_settled_bet_id") or None
            self.last_abort_reason          = data.get("last_abort_reason", "") or self.last_abort_reason
            if "allow_stop_loss_widening" in data:
                self.allow_stop_loss_widening = bool(data["allow_stop_loss_widening"])
            pb = data.get("pending_bet")
            if pb and isinstance(pb, dict):
                try:
                    self.pending_bet = PendingBet.from_dict(pb)
                except Exception as e:
                    logger.warning(f"💉 [Injector] Could not restore pending_bet: {e}")
            logger.info(
                f"💉 [Injector] Loaded persisted state: state={self.state.value} step={self.injection_step} "
                f"pending={'yes' if self.pending_bet else 'no'}"
            )
        except Exception as e:
            logger.error(f"💉 [Injector] Failed to load state (failing closed to FROZEN): {e}")
            self.state = InjectorState.FROZEN
            self.last_abort_reason = f"load_state_corrupt_fail_closed:{type(e).__name__}"

    def restore_from_dict(self, data: Dict[str, Any]) -> bool:
        """Restores injector state from a status dict (e.g. from betting_status.json)."""
        if not isinstance(data, dict):
            return False
        with self._get_state_lock():
            try:
                raw_state = data.get("state", "IDLE")
                try:
                    self.state = InjectorState(raw_state)
                except Exception:
                    self.state = InjectorState.FROZEN
                    self.last_abort_reason = f"restore_invalid_state_fail_closed:{raw_state}"

                self.injection_step = int(data.get("injection_step", 0))
                self.sequence_id = data.get("sequence_id") or None
                self.sequence_start_stake = Decimal(str(data.get("sequence_start_stake", "0")))
                self.sequence_allocated_reserve = Decimal(str(data.get("sequence_allocated_reserve", "0")))
                self.sequence_used_reserve = Decimal(str(data.get("sequence_used_reserve", "0")))
                self.sequence_start_balance = Decimal(str(data.get("sequence_start_balance", "0")))
                self.last_settled_bet_id = data.get("last_settled_bet_id") or None
                self.last_abort_reason = data.get("last_abort_reason", "")
                if "allow_stop_loss_widening" in data:
                    self.allow_stop_loss_widening = bool(data["allow_stop_loss_widening"])
                pb = data.get("pending_bet")
                if pb and isinstance(pb, dict):
                    try:
                        self.pending_bet = PendingBet.from_dict(pb)
                    except Exception as e:
                        logger.warning(f"💉 [Injector] Could not restore pending_bet from dict: {e}")
                self._save_state()
                logger.info(
                    f"💉 [Injector] Restored state from status dict: state={self.state.value} "
                    f"seq_id={self.sequence_id} step={self.injection_step} widening={self.allow_stop_loss_widening}"
                )
                return True
            except Exception as e:
                logger.error(f"💉 [Injector] Failed to restore from dict: {e}")
                return False

    def _save_state(self) -> None:
        data = {
            "schema_version": self.SCHEMA_VERSION,
            "state": self.state.value,
            "injection_step": self.injection_step,
            "sequence_id": self.sequence_id,
            "allow_stop_loss_widening": self.allow_stop_loss_widening,
            "sequence_start_stake": str(self.sequence_start_stake),
            "sequence_allocated_reserve": str(self.sequence_allocated_reserve),
            "sequence_used_reserve": str(self.sequence_used_reserve),
            "sequence_start_balance": str(self.sequence_start_balance),
            "last_settled_bet_id": self.last_settled_bet_id,
            "last_abort_reason": self.last_abort_reason,
            "pending_bet": self.pending_bet.to_dict() if self.pending_bet else None,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        tmp = f"{self.state_path}.{os.getpid()}_{time.time_ns()}.tmp"
        try:
            with _file_lock:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                for attempt in range(8):
                    try:
                        os.replace(tmp, self.state_path)
                        return
                    except (PermissionError, OSError):
                        time.sleep(0.03 * (1.5 ** attempt))
                with open(self.state_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
        except Exception as e:
            logger.error(f"💉 [Injector] Failed to save state: {e}")
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass
