#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
 InjectorIntelligenceAdvisor – Regime-Aware Decision Layer
=============================================================================
Pure advisory module for FinalStakeInjector. Never mutates injector state.
Returns a bounded DecisionDict; the injector applies it only at safe points.

Three independent tiers:
  Tier 1 (trigger)  – shift entry timing ±1 based on regime
  Tier 2 (boost)    – scale first-injection stake by bounded multiplier
  Tier 3 (envelope) – adjust reserve ceiling (experimental, off by default)

All safety invariants enforced:
  - Boost applies ONLY at injection_step == 0
  - Multiplier hard-capped at boost_max (and solvency-clamped on full reserve)
  - Geometric-mean confidence with dynamic weight re-normalization (prevents default-value drag)
  - Bayesian calibration blend capped at 30% empirical weight
  - Integer stakes enforced (math.floor / money_int)
  - Failures fall back to neutral; never raises
"""

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, Dict, List, Any, Tuple
import math
import os
import json
import threading
import time
from collections import deque
import logging

logger = logging.getLogger("InjectorIntelligence")

KES_UNIT = Decimal("1")


def money(value) -> Decimal:
    """Rounds value to 2 decimal places using standard half-up."""
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def money_int(value) -> Decimal:
    """Quantize to whole integer KES."""
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return value.quantize(KES_UNIT, rounding=ROUND_HALF_UP)


# =============================================================================
# Data Structures
# =============================================================================

@dataclass
class InjectorContext:
    """Immutable snapshot of all inputs to the advisory decision."""
    # Injector state
    base_stake: Decimal
    trigger_after_losses: int
    available_balance: Decimal
    safety_buffer: Decimal
    sequence_allocated_reserve: Decimal
    sequence_used_reserve: Decimal
    injection_step: int
    max_injection_bets: int
    start_stake_base: Decimal
    current_scale: Decimal = Decimal("1.0")

    # AGM composite state
    composite: Dict[str, Any] = field(default_factory=dict)
    nro_disparity: Optional[float] = None
    markov_probs: List[float] = field(default_factory=lambda: [0.25, 0.25, 0.25, 0.25])
    primary_M: Optional[int] = None
    other_exposure: Decimal = Decimal("0")

    # Optional engine & tracker signals (may be None)
    depth_confidence: Optional[float] = None
    seq_pattern_prob: Optional[float] = None
    chaos_confidence: Optional[float] = None
    cold_risk_score: Optional[float] = None
    martingale_step: Optional[int] = None


@dataclass
class DecisionDict:
    """Result of an advisory evaluation. Safe to consume immediately."""
    adaptive_trigger: int
    stake_multiplier: float
    effective_stake: Decimal
    effective_reserve_ceiling: Decimal
    confidence: float
    reason: str
    triggers: Dict[str, Any] = field(default_factory=dict)


# =============================================================================
# Advisor
# =============================================================================

class InjectorIntelligenceAdvisor:
    SCHEMA = 1
    HARD_BOOST_CEILING = 2.0    # Absolute upper bound on any boost multiplier

    def __init__(self, config: Optional[Dict[str, Any]] = None,
                 state_path: str = "injector_telemetry.json"):
        cfg = config or {}
        self.enabled                    = self._bool(cfg.get("enabled", False))
        self.adaptive_trigger_enabled   = self._bool(cfg.get("adaptive_trigger_enabled", True))
        self.adaptive_boost_enabled     = self._bool(cfg.get("adaptive_boost_enabled", True))
        self.adaptive_reserve_enabled   = self._bool(cfg.get("adaptive_reserve_enabled", False))

        # Bounds (with hard sanity clamps)
        self.trigger_min = max(1, min(15, int(cfg.get("trigger_min", 3))))
        self.trigger_max = max(self.trigger_min, min(15, int(cfg.get("trigger_max", 8))))

        self.boost_min = self._clampf(cfg.get("boost_min", 0.85), 0.50, 1.00)
        self.boost_mid = self._clampf(cfg.get("boost_mid", 1.20), self.boost_min, self.HARD_BOOST_CEILING)
        self.boost_max = self._clampf(cfg.get("boost_max", 1.50), self.boost_mid, self.HARD_BOOST_CEILING)

        self.envelope_min = self._clampf(cfg.get("envelope_min", 0.85), 0.50, 1.00)
        self.envelope_max = self._clampf(cfg.get("envelope_max", 1.30), 1.00, 1.50)

        # Signal weights (auto-normalized)
        default_weights = {
            "composite_strength": 0.25,
            "nro_disparity":      0.20,
            "depth_confidence":   0.15,
            "seq_pattern_prob":   0.15,
            "chaos_confidence":   0.10,
            "markov_p_hot":       0.10,
            "cold_risk_inverse":  0.05,
        }
        raw_weights = cfg.get("weights") or default_weights
        if not isinstance(raw_weights, dict):
            raw_weights = default_weights
        for k, v in default_weights.items():
            raw_weights.setdefault(k, v)
        total_w = sum(float(v) for v in raw_weights.values()) or 1.0
        self.weights = {k: float(v) / total_w for k, v in raw_weights.items()}

        # Telemetry (bounded)
        self.telemetry: deque = deque(maxlen=2000)
        self.state_path = state_path
        self._lock = threading.Lock()
        self.bucket_win_rates: Dict[str, Dict[str, Any]] = {}

        self._load_telemetry()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def advise(self, ctx: InjectorContext) -> DecisionDict:
        """Pure advisory. Never raises; returns neutral decision on any error."""
        if not self.enabled:
            return self._neutral(ctx, "advisory_disabled")

        try:
            # Tier 1: Adaptive Trigger
            adaptive_trigger = int(ctx.trigger_after_losses)
            if self.adaptive_trigger_enabled:
                adaptive_trigger = self._tier1_trigger(ctx)
            adaptive_trigger = max(self.trigger_min, min(self.trigger_max, adaptive_trigger))

            # Tier 2: Adaptive Stake Boost
            stake_mult, boost_reason = 1.0, "boost_disabled"
            raw_conf = 0.50
            if self.adaptive_boost_enabled:
                stake_mult, boost_reason, raw_conf = self._tier2_boost(ctx)
            stake_mult = self._clampf(stake_mult, self.boost_min, self.boost_max)

            # Tier 3: Adaptive Envelope
            reserve_ceiling = ctx.sequence_allocated_reserve
            envelope_reason = "envelope_disabled"
            if self.adaptive_reserve_enabled:
                reserve_ceiling, envelope_reason = self._tier3_envelope(ctx)

            # Calculate proposed stake and clamp strictly against the full reserve solvency
            proposed = money_int(ctx.base_stake * Decimal(str(stake_mult)))
            effective_stake = self._clamp_to_solvency(proposed, ctx)

            conf = raw_conf

            reason = (
                f"trigger={adaptive_trigger} (base={ctx.trigger_after_losses}), "
                f"mult={stake_mult:.2f}× [{boost_reason}], "
                f"reserve_ceiling={reserve_ceiling} [{envelope_reason}]"
            )

            return DecisionDict(
                adaptive_trigger=adaptive_trigger,
                stake_multiplier=float(stake_mult),
                effective_stake=effective_stake,
                effective_reserve_ceiling=reserve_ceiling,
                confidence=conf,
                reason=reason,
                triggers={
                    "action":       str(ctx.composite.get("action", "STANDARD")),
                    "strength":     float(ctx.composite.get("signal_strength", 0.0) or 0.0),
                    "disparity":    float(ctx.nro_disparity or 0.0),
                    "p_cold":       float(ctx.markov_probs[1]) if len(ctx.markov_probs) > 1 else 0.25,
                    "p_hot":        float(ctx.markov_probs[3]) if len(ctx.markov_probs) > 3 else 0.25,
                    "step":         int(ctx.injection_step),
                    "envelope_tag": str(envelope_reason),
                }
            )
        except Exception as e:
            logger.warning(f"⚠️ [Intelligence] advise() fell back to neutral: {e}")
            return self._neutral(ctx, f"advisor_error:{e}")

    def record_outcome(self, decision: DecisionDict, won: bool) -> None:
        """Called after an injection settles. Feeds calibration loop asynchronously."""
        try:
            with self._lock:
                rec = {
                    "ts":       time.time(),
                    "conf":     float(decision.confidence),
                    "mult":     float(decision.stake_multiplier),
                    "trigger":  int(decision.adaptive_trigger),
                    "won":      bool(won),
                    "regime":   str(decision.triggers.get("action", "STANDARD")),
                    "step":     int(decision.triggers.get("step", 0)),
                }
                self.telemetry.append(rec)
                self._rebuild_calibration()
                self._save_telemetry()
        except Exception as e:
            logger.debug(f"[Intelligence] record_outcome note: {e}")

    def recalibrate(self) -> Tuple[int, Dict[str, Any]]:
        with self._lock:
            self._rebuild_calibration()
            self._save_telemetry()
            return len(self.telemetry), dict(self.bucket_win_rates)

    def set_bounds(self, trigger_min=None, trigger_max=None,
                   boost_min=None, boost_mid=None, boost_max=None,
                   envelope_min=None, envelope_max=None) -> str:
        """Runtime bounds update. Returns human-readable report."""
        try:
            if trigger_min is not None:
                self.trigger_min = max(1, min(15, int(trigger_min)))
            if trigger_max is not None:
                self.trigger_max = max(self.trigger_min, min(15, int(trigger_max)))
            if boost_min is not None:
                self.boost_min = self._clampf(float(boost_min), 0.50, 1.00)
            if boost_mid is not None:
                self.boost_mid = self._clampf(float(boost_mid), self.boost_min, self.HARD_BOOST_CEILING)
            if boost_max is not None:
                self.boost_max = self._clampf(float(boost_max), self.boost_mid, self.HARD_BOOST_CEILING)
            if envelope_min is not None:
                self.envelope_min = self._clampf(float(envelope_min), 0.50, 1.00)
            if envelope_max is not None:
                self.envelope_max = self._clampf(float(envelope_max), 1.00, 1.50)
            return (
                f"✅ Bounds updated.\n"
                f"• Trigger: [{self.trigger_min}, {self.trigger_max}]\n"
                f"• Boost:   {self.boost_min:.2f}× / {self.boost_mid:.2f}× / {self.boost_max:.2f}×\n"
                f"• Envelope: {self.envelope_min:.2f}× – {self.envelope_max:.2f}×"
            )
        except Exception as e:
            return f"❌ Bounds update failed: {e}"

    def set_weights(self, new_weights: Dict[str, float]) -> str:
        try:
            merged = dict(self.weights)
            for k, v in (new_weights or {}).items():
                if k in merged:
                    merged[k] = max(0.0, float(v))
            total = sum(merged.values()) or 1.0
            self.weights = {k: v / total for k, v in merged.items()}
            return "✅ Weights updated:\n" + "\n".join(f"  • {k}: {v:.3f}" for k, v in self.weights.items())
        except Exception as e:
            return f"❌ Weight update failed: {e}"

    def get_summary(self) -> Dict[str, Any]:
        with self._lock:
            n_telemetry = len(self.telemetry)
            n_wins = sum(1 for r in self.telemetry if r.get("won", False))
            win_rate = (n_wins / n_telemetry) if n_telemetry > 0 else 0.0
            return {
                "enabled":                  self.enabled,
                "adaptive_trigger_enabled": self.adaptive_trigger_enabled,
                "adaptive_boost_enabled":   self.adaptive_boost_enabled,
                "adaptive_reserve_enabled": self.adaptive_reserve_enabled,
                "telemetry_size":           n_telemetry,
                "telemetry_count":          n_telemetry,
                "win_rate":                 win_rate,
                "bucket_win_rates":         {k: dict(v) for k, v in self.bucket_win_rates.items()},
                "calibrated_multipliers":   {k: dict(v) for k, v in self.bucket_win_rates.items()},
                "bounds": {
                    "trigger_min": self.trigger_min,
                    "trigger_max": self.trigger_max,
                    "boost_min":   self.boost_min,
                    "boost_mid":   self.boost_mid,
                    "boost_max":   self.boost_max,
                    "envelope_min": self.envelope_min,
                    "envelope_max": self.envelope_max,
                },
                "weights": dict(self.weights),
            }

    def get_recent_telemetry(self, n: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self.telemetry)[-n:]

    # ------------------------------------------------------------------
    # Tier 1 — Adaptive Trigger
    # ------------------------------------------------------------------
    def _tier1_trigger(self, ctx: InjectorContext) -> int:
        base = int(ctx.trigger_after_losses)
        action = str(ctx.composite.get("action", "STANDARD"))
        strength = float(ctx.composite.get("signal_strength", 0.0) or 0.0)
        disparity = float(ctx.nro_disparity or 0.0)
        p_cold = float(ctx.markov_probs[1]) if len(ctx.markov_probs) > 1 else 0.25
        p_hot  = float(ctx.markov_probs[3]) if len(ctx.markov_probs) > 3 else 0.25

        shift = 0
        # Offensive advance (earlier entry when market is hot or exploitative)
        if (action in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE", "HOT")
                or (strength >= 0.55 and p_hot >= 0.40)
                or (disparity > 0.20 and p_hot >= 0.35)):
            shift = -1
        # Defensive delay (defer entry when market is cold or defensive)
        elif action == "DEFEND" or disparity < -0.35 or p_cold >= 0.45:
            shift = +1

        candidate = base + shift

        # Truncation defense: if primary_M is passed and known, ensure trigger + bets doesn't overshoot
        if ctx.primary_M is not None and ctx.primary_M > ctx.max_injection_bets:
            max_safe = max(base, ctx.primary_M - ctx.max_injection_bets + 1)
            candidate = min(candidate, max_safe)

        return candidate

    # ------------------------------------------------------------------
    # Tier 2 — Adaptive Stake Boost
    # ------------------------------------------------------------------
    def _tier2_boost(self, ctx: InjectorContext) -> Tuple[float, str, float]:
        # Hard invariant: boost only at the FIRST injection
        if int(ctx.injection_step) > 0:
            return 1.0, "no_boost_mid_sequence", 0.50

        action = str(ctx.composite.get("action", "STANDARD"))
        disparity = float(ctx.nro_disparity or 0.0)

        # Hard veto: never boost in DEFEND or negative disparity
        if action == "DEFEND" or disparity < -0.15:
            return self.boost_min, "defensive_veto", 0.35

        # Gather signals - only include values that are NOT None
        # Dynamic weight re-normalization avoids deflating confidence when optional trackers are off
        raw_signals: Dict[str, Optional[float]] = {
            "composite_strength": self._norm(float(ctx.composite.get("signal_strength", 0.0) or 0.0)),
            "nro_disparity":      self._norm(disparity, lo=-0.5, hi=0.5),
            "depth_confidence":   self._norm(float(ctx.depth_confidence)) if ctx.depth_confidence is not None else None,
            "seq_pattern_prob":   self._norm(float(ctx.seq_pattern_prob)) if ctx.seq_pattern_prob is not None else None,
            "chaos_confidence":   self._norm(float(ctx.chaos_confidence)) if ctx.chaos_confidence is not None else None,
            "markov_p_hot":       self._norm(float(ctx.markov_probs[3]) if len(ctx.markov_probs) > 3 else 0.25),
            "cold_risk_inverse":  1.0 - self._norm(float(ctx.cold_risk_score)) if ctx.cold_risk_score is not None else None,
        }

        active_signals = {}
        eps = 1e-3
        for k, v in raw_signals.items():
            if v is not None:
                active_signals[k] = max(eps, min(1.0, float(v)))

        if not active_signals:
            return 1.0, "neutral_no_signals", 0.50

        # Dynamically normalize weights of active signals
        active_weights = {k: self.weights[k] for k in active_signals if k in self.weights}
        w_sum = sum(active_weights.values()) or 1.0

        log_sum = sum((w / w_sum) * math.log(active_signals[k]) for k, w in active_weights.items())
        raw_conf = math.exp(log_sum)

        # Bayesian calibration blend (capped at 30% empirical weight)
        calibrated_conf = self._apply_calibration(raw_conf)

        if calibrated_conf < 0.40:
            return self.boost_min, f"dampen:{calibrated_conf:.2f}", calibrated_conf
        elif calibrated_conf < 0.55:
            return 1.0, f"neutral:{calibrated_conf:.2f}", calibrated_conf
        elif calibrated_conf < 0.70:
            return self.boost_mid, f"moderate:{calibrated_conf:.2f}", calibrated_conf
        else:
            return self.boost_max, f"strong:{calibrated_conf:.2f}", calibrated_conf

    # ------------------------------------------------------------------
    # Tier 3 — Envelope (experimental, off by default)
    # ------------------------------------------------------------------
    def _tier3_envelope(self, ctx: InjectorContext) -> Tuple[Decimal, str]:
        if int(ctx.injection_step) > 0:
            return ctx.sequence_allocated_reserve, "no_change_mid_sequence"

        action = str(ctx.composite.get("action", "STANDARD"))
        strength = float(ctx.composite.get("signal_strength", 0.0) or 0.0)
        base = ctx.sequence_allocated_reserve
        if base <= Decimal("0"):
            n_steps = max(1, ctx.max_injection_bets)
            factor = Decimal(str((2 ** n_steps) - 1))
            base = money(ctx.base_stake * factor)

        ceiling = base
        envelope_tag = "envelope_unchanged"
        if action == "EXPLOIT_AGGRESSIVE" and strength >= 0.70:
            ceiling = money(base * Decimal(str(self.envelope_max)))
            envelope_tag = f"envelope_up:{self.envelope_max:.2f}"
        elif action == "DEFEND":
            ceiling = money(base * Decimal(str(self.envelope_min)))
            envelope_tag = f"envelope_down:{self.envelope_min:.2f}"

        # Solvency constraint: reserve ceiling cannot exceed playable balance headroom
        other_exp = getattr(ctx, "other_exposure", Decimal("0")) or Decimal("0")
        headroom = ctx.available_balance - ctx.safety_buffer - other_exp
        if headroom > 0 and ceiling > headroom:
            ceiling = money(max(base, headroom))
            envelope_tag += ":capped_to_headroom"

        return ceiling, envelope_tag

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _bool(v) -> bool:
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on", "enabled")
        return bool(v)

    @staticmethod
    def _clampf(v, lo: float, hi: float) -> float:
        try:
            f = float(v)
            if not (f == f):  # NaN check
                return lo
            return max(lo, min(hi, f))
        except Exception:
            return lo

    @staticmethod
    def _norm(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
        if hi <= lo:
            return 0.5
        return max(0.0, min(1.0, (float(x) - lo) / (hi - lo)))

    def _clamp_to_solvency(self, proposed: Decimal, ctx: InjectorContext) -> Decimal:
        """
        Full Reserve Solvency Clamp:
        Ensures that not only the first bet, but the entire geometric reserve
        commitment S0 * (2^N - 1) fits within available balance headroom.
        """
        other_exp = getattr(ctx, "other_exposure", Decimal("0")) or Decimal("0")
        headroom = ctx.available_balance - ctx.safety_buffer - other_exp
        if headroom <= 0:
            return Decimal("0")

        # Factor for the full N-step reserve
        n_steps = max(1, ctx.max_injection_bets)
        reserve_factor = Decimal(str((2 ** n_steps) - 1))

        # Max start stake that allows the complete sequence to survive
        max_start_stake_for_full_reserve = headroom / reserve_factor
        clamped = min(proposed, max_start_stake_for_full_reserve)
        
        # Whole integer stake floor
        int_stake = Decimal(str(math.floor(float(clamped))))
        if int_stake < Decimal("1"):
            return Decimal("0")
        return int_stake

    def _neutral(self, ctx: InjectorContext, why: str) -> DecisionDict:
        headroom = max(Decimal("0"), ctx.available_balance - ctx.safety_buffer - ctx.other_exposure)
        base_res = ctx.sequence_allocated_reserve
        if base_res <= Decimal("0"):
            n_steps = max(1, ctx.max_injection_bets)
            factor = Decimal(str((2 ** n_steps) - 1))
            base_res = money(ctx.base_stake * factor)
        ceiling = min(base_res, headroom) if self.adaptive_reserve_enabled else base_res
        return DecisionDict(
            adaptive_trigger=int(ctx.trigger_after_losses),
            stake_multiplier=1.0,
            effective_stake=money_int(ctx.base_stake),
            effective_reserve_ceiling=money(ceiling),
            confidence=0.50,
            reason=f"neutral ({why})",
            triggers={
                "action": "NEUTRAL",
                "reason": why,
                "step": int(ctx.injection_step),
                "envelope_tag": "neutral_fallback",
            },
        )

    def _bucket_key(self, conf: float) -> str:
        if conf < 0.40: return "b_lt_40"
        if conf < 0.55: return "b_40_55"
        if conf < 0.70: return "b_55_70"
        return "b_ge_70"

    def _apply_calibration(self, conf: float) -> float:
        if not self.bucket_win_rates:
            return conf
        bucket = self._bucket_key(conf)
        stats = self.bucket_win_rates.get(bucket)
        if not stats or stats.get("n", 0) < 20:
            return conf
        # Laplace-smoothed empirical rate
        empirical = (stats["wins"] + 1.0) / (stats["n"] + 2.0)
        # Cap empirical influence at 30% for stability
        return 0.70 * conf + 0.30 * empirical

    def _rebuild_calibration(self) -> None:
        buckets: Dict[str, Dict[str, int]] = {}
        for rec in self.telemetry:
            if int(rec.get("trigger", 0)) == 0:
                continue
            b = self._bucket_key(float(rec.get("conf", 0.5)))
            s = buckets.setdefault(b, {"wins": 0, "n": 0})
            s["n"] += 1
            s["wins"] += 1 if rec.get("won", False) else 0
        self.bucket_win_rates = buckets

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _load_telemetry(self) -> None:
        if not os.path.exists(self.state_path) or os.path.getsize(self.state_path) == 0:
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            for rec in data.get("telemetry", []):
                self.telemetry.append(rec)
            self._rebuild_calibration()
            logger.info(f"📊 [Intelligence] Loaded {len(self.telemetry)} telemetry records.")
        except Exception as e:
            logger.debug(f"[Intelligence] telemetry load note: {e}")

    def _save_telemetry(self) -> None:
        tmp = f"{self.state_path}.{os.getpid()}_{time.time_ns()}.tmp"
        try:
            payload = {
                "schema": self.SCHEMA,
                "telemetry": list(self.telemetry),
            }
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            for attempt in range(6):
                try:
                    os.replace(tmp, self.state_path)
                    return
                except (PermissionError, OSError):
                    time.sleep(0.03 * (1.5 ** attempt))
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception as e:
            logger.debug(f"[Intelligence] telemetry save note: {e}")
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass

    def reload_config(self, config: Optional[Dict[str, Any]] = None) -> None:
        """Reload hyperparameters and weights dynamically in-memory."""
        cfg = config or {}
        if "enabled" in cfg:
            self.enabled = self._bool(cfg.get("enabled", False))
        if "adaptive_trigger_enabled" in cfg:
            self.adaptive_trigger_enabled = self._bool(cfg.get("adaptive_trigger_enabled", True))
        if "adaptive_boost_enabled" in cfg:
            self.adaptive_boost_enabled = self._bool(cfg.get("adaptive_boost_enabled", True))
        if "adaptive_reserve_enabled" in cfg:
            self.adaptive_reserve_enabled = self._bool(cfg.get("adaptive_reserve_enabled", False))

        t_min = int(cfg.get("trigger_min", self.trigger_min))
        t_max = int(cfg.get("trigger_max", self.trigger_max))
        self.set_bounds(trigger_min=t_min, trigger_max=t_max)

        if "boost_min" in cfg or "boost_mid" in cfg or "boost_max" in cfg:
            b_min = float(cfg.get("boost_min", self.boost_min))
            b_mid = float(cfg.get("boost_mid", self.boost_mid))
            b_max = float(cfg.get("boost_max", self.boost_max))
            self.set_bounds(boost_min=b_min, boost_mid=b_mid, boost_max=b_max)

        if "envelope_min" in cfg or "envelope_max" in cfg:
            e_min = float(cfg.get("envelope_min", self.envelope_min))
            e_max = float(cfg.get("envelope_max", self.envelope_max))
            self.set_bounds(envelope_min=e_min, envelope_max=e_max)

        if "weights" in cfg and isinstance(cfg["weights"], dict):
            self.set_weights(cfg["weights"])
        logger.info("🧠 [Intelligence] Reloaded advisor config from memory/disk.")

