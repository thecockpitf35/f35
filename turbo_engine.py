"""
turbo_engine.py — Production Turbo Window Engine for THE COCKPIT (F-35).

Provides a standalone, closed-window, capital-vetoed execution mode separate from
FinalStakeInjector. Every activation MUST declare:
  1. A finite window bound: `rounds=<N>` or `wins=<N>` (never open-ended).
  2. A finite fixed starting stake: `stake=<KES>` (integerized ROUND_DOWN).
  3. An explicit closing policy (`RESTORE` or `STOP`), plus automatic hard backstops:
     wall-clock TTL, hard round backstop (even in `wins` mode), stop-loss cap,
     optional profit target, balance solvency floor, operator abort, and global halt.

Before activating, the engine runs an exact capital-survival and ruin-probability
veto gate using a conservative provably fair Pareto/geometric model (no assumed
cold-streak edge). Corrupt or tampered persisted state fails closed.
"""

from __future__ import annotations

import enum
import hashlib
import hmac
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from stake_policy import floor_kes_int

logger = logging.getLogger("BettingManager")

HOUSE_EDGE_DEFAULT = 0.03


class TurboState(str, enum.Enum):
    IDLE = "IDLE"
    ACTIVE = "ACTIVE"
    CLOSING_WAIT_IDLE = "CLOSING_WAIT_IDLE"
    CLOSED = "CLOSED"


class TurboClosePolicy(str, enum.Enum):
    RESTORE = "RESTORE"
    STOP = "STOP"


@dataclass
class TurboConfig:
    enabled: bool = True
    default_T: int = 5
    default_M: int = 11
    default_target: float = 2.0
    hist_max_cold: int = 15
    house_edge: float = HOUSE_EDGE_DEFAULT
    min_stake: float = 1.0
    max_stake_cap: float = 500.0
    max_bet_amount: float = 8192.0
    abs_min_T: int = 2
    abs_max_T: int = 7
    abs_min_M: int = 6
    abs_max_M: int = 12
    min_target: float = 1.50
    max_target: float = 3.00
    hard_max_rounds: int = 200
    hard_max_wins: int = 25
    wins_backstop_rounds_per_win: int = 25
    default_ttl_sec: float = 1800.0
    max_ttl_sec: float = 7200.0
    max_balance_frac: float = 0.85
    reserve_floor: float = 100.0
    max_seq_ruin_prob: float = 0.01
    max_window_ruin_prob: float = 0.05
    freeze_drawdown_frac: float = 0.45
    require_full_cover_veto: bool = True
    close_on_restart: bool = True
    defer_close_until_seq_idle: bool = True
    default_close_policy: str = TurboClosePolicy.RESTORE.value
    allow_stake_override_up: bool = False
    intel_vetoes_enabled: bool = True
    block_on_cold_trap: bool = True
    block_on_cold_prob_c9: float = 0.20
    block_on_cold_prob_c12: float = 0.08
    block_on_governor_defensive: bool = True
    block_on_governor_session_critical: bool = True
    block_on_spell_sigma: float = 2.0
    block_on_fusion_hard_veto: bool = True
    block_on_hazard_levels: Tuple[str, ...] = ("HIGH", "CRITICAL")

    @classmethod
    def from_dict(cls, raw: Optional[Dict[str, Any]], root_cfg: Optional[Dict[str, Any]] = None) -> "TurboConfig":
        d = raw if isinstance(raw, dict) else {}
        root = root_cfg if isinstance(root_cfg, dict) else {}
        bot = root.get("bot") if isinstance(root.get("bot"), dict) else {}
        strat = root.get("strategy") if isinstance(root.get("strategy"), dict) else {}
        cra = root.get("capital_risk_authority") if isinstance(root.get("capital_risk_authority"), dict) else {}

        def _f(val: Any, default: float) -> float:
            try:
                out = float(val)
                return out if math.isfinite(out) else default
            except (TypeError, ValueError):
                return default

        def _i(val: Any, default: int) -> int:
            try:
                return int(val)
            except (TypeError, ValueError):
                return default

        cp = str(d.get("default_close_policy", TurboClosePolicy.RESTORE.value) or TurboClosePolicy.RESTORE.value).upper()
        if cp not in (TurboClosePolicy.RESTORE.value, TurboClosePolicy.STOP.value):
            cp = TurboClosePolicy.RESTORE.value

        m_rng = strat.get("M_range")
        m_cap = _i(m_rng[1], 12) if isinstance(m_rng, (list, tuple)) and len(m_rng) == 2 else 12
        cra_m = _i(cra.get("max_sequence_depth", m_cap), m_cap)

        return cls(
            enabled=bool(d.get("enabled", True)),
            default_T=max(2, _i(d.get("default_T", strat.get("T", 5)), 5)),
            default_M=max(6, _i(d.get("default_M", strat.get("M", 11)), 11)),
            default_target=max(1.50, _f(d.get("default_target", strat.get("min_multiplier_target", 2.0)), 2.0)),
            hist_max_cold=max(10, _i(d.get("hist_max_cold", strat.get("hist_max_cold", 15)), 15)),
            house_edge=max(0.0, min(0.20, _f(d.get("house_edge", HOUSE_EDGE_DEFAULT), HOUSE_EDGE_DEFAULT))),
            min_stake=max(1.0, _f(d.get("min_stake", bot.get("min_stake", 1.0)), 1.0)),
            max_stake_cap=max(1.0, _f(d.get("max_stake_cap", 500.0), 500.0)),
            max_bet_amount=max(1.0, _f(d.get("max_bet_amount", bot.get("max_bet_amount", 8192.0)), 8192.0)),
            abs_min_T=max(2, _i(d.get("abs_min_T", strat.get("min_T", 4)), 4)),
            abs_max_T=max(2, _i(d.get("abs_max_T", strat.get("max_T", 7)), 7)),
            abs_min_M=max(4, _i(d.get("abs_min_M", 6), 6)),
            abs_max_M=max(6, min(18, _i(d.get("abs_max_M", min(m_cap, cra_m)), min(m_cap, cra_m)))),
            min_target=max(1.20, _f(d.get("min_target", 1.50), 1.50)),
            max_target=max(1.50, _f(d.get("max_target", 3.00), 3.00)),
            hard_max_rounds=max(1, _i(d.get("hard_max_rounds", 200), 200)),
            hard_max_wins=max(1, _i(d.get("hard_max_wins", 25), 25)),
            wins_backstop_rounds_per_win=max(5, _i(d.get("wins_backstop_rounds_per_win", 25), 25)),
            default_ttl_sec=max(30.0, _f(d.get("default_ttl_sec", 1800.0), 1800.0)),
            max_ttl_sec=max(60.0, _f(d.get("max_ttl_sec", 7200.0), 7200.0)),
            max_balance_frac=max(0.10, min(0.95, _f(d.get("max_balance_frac", 0.85), 0.85))),
            reserve_floor=max(0.0, _f(d.get("reserve_floor", cra.get("reserve_floor", bot.get("bare_min_balance", 100.0))), 100.0)),
            max_seq_ruin_prob=max(0.0001, min(0.25, _f(d.get("max_seq_ruin_prob", 0.01), 0.01))),
            max_window_ruin_prob=max(0.0001, min(0.50, _f(d.get("max_window_ruin_prob", 0.05), 0.05))),
            freeze_drawdown_frac=max(0.05, min(0.95, _f(d.get("freeze_drawdown_frac", cra.get("freeze_drawdown", 0.45)), 0.45))),
            require_full_cover_veto=bool(d.get("require_full_cover_veto", True)),
            close_on_restart=bool(d.get("close_on_restart", True)),
            defer_close_until_seq_idle=bool(d.get("defer_close_until_seq_idle", True)),
            default_close_policy=cp,
            allow_stake_override_up=bool(d.get("allow_stake_override_up", False)),
            intel_vetoes_enabled=bool(iv.get("enabled", True)) if (iv := (d.get("intelligence_vetoes") if isinstance(d.get("intelligence_vetoes"), dict) else {})) is not None else True,
            block_on_cold_trap=bool(iv.get("block_on_cold_trap", True)),
            block_on_cold_prob_c9=max(0.0, min(1.0, _f(iv.get("block_on_cold_prob_c9", 0.20), 0.20))),
            block_on_cold_prob_c12=max(0.0, min(1.0, _f(iv.get("block_on_cold_prob_c12", 0.08), 0.08))),
            block_on_governor_defensive=bool(iv.get("block_on_governor_defensive", True)),
            block_on_governor_session_critical=bool(iv.get("block_on_governor_session_critical", True)),
            block_on_spell_sigma=max(0.0, _f(iv.get("block_on_spell_sigma", 2.0), 2.0)),
            block_on_fusion_hard_veto=bool(iv.get("block_on_fusion_hard_veto", True)),
            block_on_hazard_levels=tuple(
                str(x).upper().strip()
                for x in (iv.get("block_on_hazard_levels", ["HIGH", "CRITICAL"]) if isinstance(iv.get("block_on_hazard_levels"), (list, tuple)) else ["HIGH", "CRITICAL"])
                if str(x).strip()
            ),
        )


@dataclass
class TurboRequest:
    start_stake: float
    rounds: Optional[int] = None
    wins: Optional[int] = None
    max_rounds: Optional[int] = None
    T: Optional[int] = None
    M: Optional[int] = None
    target: Optional[float] = None
    stop_loss: Optional[float] = None
    profit_target: Optional[float] = None
    ttl_sec: Optional[float] = None
    close_policy: Optional[str] = None
    source: str = "telegram"
    actor: str = ""
    guardian_override: bool = False


@dataclass
class TurboVetoResult:
    approved: bool
    reasons: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    fixed_start_stake: int = 0
    T: int = 5
    M: int = 11
    target_mult: float = 2.0
    max_rounds: int = 0
    target_wins: Optional[int] = None
    ttl_sec: float = 1800.0
    ladder_cost: float = 0.0
    peak_step_stake: float = 0.0
    spendable_balance: float = 0.0
    max_allowed_cost: float = 0.0
    p_hit: float = 0.485
    p_seq_bust: float = 0.0
    p_window_ruin: float = 0.0
    estimated_sequences: int = 1
    max_safe_stake: int = 0
    full_cover_required_m: int = 11
    covers_hist_max_cold: bool = True
    effective_stop_loss: float = 0.0
    close_policy: str = TurboClosePolicy.RESTORE.value
    intel_veto_reasons: List[str] = field(default_factory=list)
    intel_summary: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TurboWindow:
    window_id: str
    mode: str  # "rounds" | "wins" | "hybrid"
    start_stake: int
    T: int
    M: int
    target: float
    max_rounds: int
    target_wins: Optional[int]
    stop_loss: float
    profit_target: Optional[float]
    ttl_sec: float
    close_policy: str
    activated_at: float
    expires_at: float
    activation_balance: float
    start_round_no: int = 0
    source: str = "telegram"
    actor: str = ""
    rounds_elapsed: int = 0
    bets_placed: int = 0
    wins_achieved: int = 0
    losses: int = 0
    seq_completed: int = 0
    seq_won: int = 0
    seq_lost: int = 0
    window_pnl: float = 0.0
    peak_pnl: float = 0.0
    min_pnl: float = 0.0
    max_step_reached: int = 0
    current_seq_loss: float = 0.0
    current_seq_step: int = 0
    last_round_no: int = -1
    pending_close_reason: str = ""
    close_reason: str = ""
    closed_at: float = 0.0
    veto_snapshot: Dict[str, Any] = field(default_factory=dict)
    guardian_override: bool = False  # explicit per-window Guardian STAND-DOWN bypass

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TurboWindow":
        allowed = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        filtered = {k: v for k, v in data.items() if k in allowed}
        return cls(**filtered)


def compute_ladder_geometry(start_stake: int, M: int, target_mult: float) -> Tuple[List[int], float, float]:
    """
    Build exact integer recovery ladder for a fixed starting stake, M steps, and target multiplier.
    Returns (steps, total_cost, peak_step).
    For target_mult == 2.0 this reproduces pure doubling: s, 2s, 4s, ..., 2^(M-1)*s.
    For other targets, each step covers cumulative losses + initial target profit (ROUND_UP to guarantee net positive win).
    """
    s0 = max(1, int(start_stake))
    steps_n = max(1, int(M))
    tgt = max(1.05, float(target_mult))
    edge = tgt - 1.0
    target_profit = float(s0) * edge

    if abs(tgt - 2.0) < 1e-9:
        steps = [s0 * (2 ** k) for k in range(steps_n)]
    else:
        steps = []
        cum = 0
        for k in range(steps_n):
            if k == 0:
                stk = s0
            else:
                needed = (cum + target_profit) / edge
                stk = max(s0, int(math.ceil(needed - 1e-9)))
            steps.append(stk)
            cum += stk
    total = float(sum(steps))
    peak = float(max(steps))
    return steps, total, peak


def compute_ruin_metrics(
    *,
    T: int,
    M: int,
    target_mult: float,
    house_edge: float,
    rounds_bound: int,
    wins_bound: Optional[int],
) -> Dict[str, Any]:
    """
    Conservative provably fair geometric ruin probability for an M-step Turbo window.
    Assumes i.i.d. rounds (no unverified cold-streak edge).
    """
    p_hit = max(0.01, min(0.99, (1.0 - max(0.0, float(house_edge))) / max(1.01, float(target_mult))))
    q_miss = 1.0 - p_hit
    p_seq_bust = float(q_miss ** max(1, int(M)))

    if wins_bound is not None and wins_bound > 0:
        n_seq = max(1, int(wins_bound))
        if rounds_bound > 0:
            max_by_rounds = max(1, int(math.ceil(rounds_bound / max(1.0, float(T) + 1.0))))
            n_seq = max(n_seq, min(max_by_rounds, n_seq))
    else:
        n_seq = max(1, int(math.ceil(max(1, int(rounds_bound)) / max(1.0, float(T) + 1.0))))

    p_win_ruin = 1.0 - ((1.0 - p_seq_bust) ** n_seq)
    return {
        "p_hit": p_hit,
        "q_miss": q_miss,
        "p_seq_bust": p_seq_bust,
        "estimated_sequences": int(n_seq),
        "p_window_ruin": float(max(0.0, min(1.0, p_win_ruin))),
    }


def evaluate_intelligence_vetoes(
    cfg: TurboConfig,
    intel_snapshot: Optional[Dict[str, Any]],
) -> Tuple[List[str], List[str], Dict[str, Any]]:
    """
    Evaluate live market-intelligence veto signals (cold-streak cycle alarms,
    governor posture, spell deviation, module fusion hard veto, and sequence hazard).
    Returns (veto_reasons, warnings, compact_summary).
    """
    if not intel_snapshot or not isinstance(intel_snapshot, dict):
        return [], [], {}

    veto_reasons: List[str] = []
    warnings: List[str] = []
    summary: Dict[str, Any] = {}

    if not cfg.intel_vetoes_enabled:
        warnings.append("Live intelligence vetoes are disabled (`turbo.intelligence_vetoes.enabled: false`).")
        return veto_reasons, warnings, {"enabled": False}

    # 1. ColdPreHitMonitor (probable cold-streak cycle / false-flag trap)
    cold = intel_snapshot.get("cold")
    if isinstance(cold, dict):
        trap = bool(cold.get("trap_detected", False))
        prob_c9 = float(cold.get("prob_c9", 0.0) or 0.0)
        prob_c12 = float(cold.get("prob_c12", 0.0) or 0.0)
        prob_c6 = float(cold.get("prob_c6", 0.0) or 0.0)
        summary["cold"] = {
            "trap": trap,
            "p_c6": round(prob_c6, 3),
            "p_c9": round(prob_c9, 3),
            "p_c12": round(prob_c12, 3),
            "action": str(cold.get("action", "") or ""),
        }
        if cfg.block_on_cold_trap and trap:
            t_rsn = ", ".join(str(x) for x in (cold.get("trap_reasons") or [])[:2])
            veto_reasons.append(
                f"ColdPreHitMonitor trap alarm active{f' ({t_rsn})' if t_rsn else ''}."
            )
        if cfg.block_on_cold_prob_c12 > 0.0 and prob_c12 >= cfg.block_on_cold_prob_c12:
            veto_reasons.append(
                f"ColdPreHitMonitor P(Class 12+)={prob_c12:.2f} >= limit {cfg.block_on_cold_prob_c12:.2f}."
            )
        elif cfg.block_on_cold_prob_c9 > 0.0 and prob_c9 >= cfg.block_on_cold_prob_c9:
            veto_reasons.append(
                f"ColdPreHitMonitor P(Class 9+)={prob_c9:.2f} >= limit {cfg.block_on_cold_prob_c9:.2f}."
            )
        elif prob_c6 >= 0.35:
            warnings.append(f"Moderate cold-streak risk: P(Class 6+)={prob_c6:.2f}.")

    # 2. AdaptiveGovernor (CSG/HSG posture & session stop-loss buffer)
    gov = intel_snapshot.get("governor")
    if isinstance(gov, dict):
        posture = str(gov.get("posture", "BASELINE") or "BASELINE").upper()
        sess_crit = bool(gov.get("session_critical", False))
        buf_used = float(gov.get("buffer_used_fraction", 0.0) or 0.0)
        summary["governor"] = {
            "posture": posture,
            "session_critical": sess_crit,
            "buffer_used": round(buf_used, 3),
        }
        if cfg.block_on_governor_defensive and posture in ("DEFENSIVE", "BOTH"):
            veto_reasons.append(
                f"AdaptiveGovernor posture is `{posture}` (ColdStreakGovernor defensive alarm active)."
            )
        if cfg.block_on_governor_session_critical and sess_crit:
            veto_reasons.append(
                f"AdaptiveGovernor session risk critical ({buf_used*100:.0f}% of stop-loss buffer consumed)."
            )

    # 3. SpellEngine (overdue dry spell deviation sigma)
    spell = intel_snapshot.get("spell")
    if isinstance(spell, dict):
        ready = bool(spell.get("ready", False))
        sigma = float(spell.get("deviation_sigma", 0.0) or 0.0)
        dry = int(spell.get("current_dry_spell", 0) or 0)
        summary["spell"] = {"ready": ready, "sigma": round(sigma, 2), "dry_spell": dry}
        if ready:
            if cfg.block_on_spell_sigma > 0.0 and sigma >= cfg.block_on_spell_sigma:
                veto_reasons.append(
                    f"SpellEngine cold-spell deviation σ={sigma:.2f} >= limit {cfg.block_on_spell_sigma:.2f} (dry={dry}r)."
                )
        else:
            warnings.append("SpellEngine still warming up (cold-spell σ check skipped).")

    # 4. ModuleFusion hard veto
    fusion = intel_snapshot.get("fusion")
    if isinstance(fusion, dict):
        hard_veto = bool(fusion.get("hard_veto", False))
        veto_rsn = str(fusion.get("veto_reason", "") or "")
        score = float(fusion.get("score", 0.0) or 0.0)
        summary["fusion"] = {"hard_veto": hard_veto, "score": round(score, 3), "veto_reason": veto_rsn}
        if cfg.block_on_fusion_hard_veto and hard_veto:
            veto_reasons.append(
                f"ModuleFusion hard veto active{f': {veto_rsn}' if veto_rsn else ''}."
            )

    # 5. SequenceHazardEngine level
    hazard = intel_snapshot.get("hazard")
    if isinstance(hazard, dict):
        level = str(hazard.get("level", "NORMAL") or "NORMAL").upper()
        p_fail = float(hazard.get("p_fail", 0.0) or 0.0)
        summary["hazard"] = {"level": level, "p_fail": round(p_fail, 4)}
        if cfg.block_on_hazard_levels and level in cfg.block_on_hazard_levels:
            veto_reasons.append(
                f"SequenceHazardEngine level is `{level}` (p_fail={p_fail*100:.2f}%)."
            )

    return veto_reasons, warnings, summary


def parse_turbo_args(args: List[str], *, command: str = "/turbo_on") -> Tuple[Optional[TurboRequest], Optional[str]]:
    """
    Strictly parse Turbo activation / check arguments.
    Accepts key=value pairs (`rounds=25 stake=5 T=5 M=11 target=2.0 sl=500 tp=200 ttl=900 close=restore`)
    and concise shorthand (`25r 5`, `3w 5`).
    Rejects open-ended requests (missing rounds/wins) or missing stake.
    """
    tokens = [str(a).strip() for a in (args or []) if str(a).strip()]
    if tokens and tokens[0].lower() in ("on", "boost", "arm", "start", "activate", "live", "check"):
        tokens = tokens[1:]

    if not tokens:
        return None, (
            "Missing required window and stake. Open-ended Turbo activation is forbidden.\n"
            f"Usage: `{command} rounds=<N> stake=<KES>` or `{command} wins=<W> stake=<KES>` "
            "[max_rounds=<R>] [T=<t>] [M=<m>] [target=<x>] [sl=<kes>] [tp=<kes>] [ttl=<sec>] [close=restore|stop]"
        )

    kv: Dict[str, str] = {}
    positionals: List[str] = []
    for tok in tokens:
        if "=" in tok:
            k, v = tok.split("=", 1)
            kv[k.strip().lower()] = v.strip()
        else:
            positionals.append(tok)

    rounds: Optional[int] = None
    wins: Optional[int] = None
    max_rounds: Optional[int] = None
    stake: Optional[float] = None

    # Shorthand positional support: `25r 5` or `3w 5`
    for pos in positionals:
        pl = pos.lower()
        m_r = re.fullmatch(r"(\d+)(?:r|rounds?)", pl)
        m_w = re.fullmatch(r"(\d+)(?:w|wins?)", pl)
        if m_r and rounds is None:
            rounds = int(m_r.group(1))
        elif m_w and wins is None:
            wins = int(m_w.group(1))
        elif stake is None:
            try:
                stake = float(pl.replace("kes", ""))
            except ValueError:
                return None, f"Unrecognized argument `{pos}`. Use key=value pairs (e.g. `rounds=25 stake=5`)."
        else:
            return None, f"Unexpected extra argument `{pos}`."

    def _parse_int(key_names: Tuple[str, ...]) -> Tuple[Optional[int], Optional[str]]:
        for kn in key_names:
            if kn in kv:
                try:
                    return int(kv[kn]), None
                except ValueError:
                    return None, f"Parameter `{kn}` must be an integer (got `{kv[kn]}`)."
        return None, None

    def _parse_float(key_names: Tuple[str, ...]) -> Tuple[Optional[float], Optional[str]]:
        for kn in key_names:
            if kn in kv:
                try:
                    v = float(kv[kn])
                    if not math.isfinite(v):
                        return None, f"Parameter `{kn}` must be finite."
                    return v, None
                except ValueError:
                    return None, f"Parameter `{kn}` must be a number (got `{kv[kn]}`)."
        return None, None

    r_kv, err = _parse_int(("rounds", "r", "window_rounds"))
    if err:
        return None, err
    if r_kv is not None:
        rounds = r_kv

    w_kv, err = _parse_int(("wins", "w", "target_wins"))
    if err:
        return None, err
    if w_kv is not None:
        wins = w_kv

    mr_kv, err = _parse_int(("max_rounds", "backstop", "cap_rounds"))
    if err:
        return None, err
    if mr_kv is not None:
        max_rounds = mr_kv

    s_kv, err = _parse_float(("stake", "s", "start", "start_stake", "unit"))
    if err:
        return None, err
    if s_kv is not None:
        stake = s_kv

    t_kv, err = _parse_int(("t",))
    if err:
        return None, err
    m_kv, err = _parse_int(("m",))
    if err:
        return None, err
    tgt_kv, err = _parse_float(("target", "tgt", "exit", "mult"))
    if err:
        return None, err
    sl_kv, err = _parse_float(("sl", "stop_loss", "max_loss"))
    if err:
        return None, err
    tp_kv, err = _parse_float(("tp", "profit_target", "target_profit"))
    if err:
        return None, err
    ttl_kv, err = _parse_float(("ttl", "ttl_sec", "duration", "sec"))
    if err:
        return None, err

    close_pol = kv.get("close", kv.get("on_close"))
    if close_pol is not None:
        close_pol = close_pol.strip().upper()
        if close_pol not in (TurboClosePolicy.RESTORE.value, TurboClosePolicy.STOP.value):
            return None, f"Parameter `close` must be `restore` or `stop` (got `{close_pol}`)."

    if (rounds is None or rounds <= 0) and (wins is None or wins <= 0):
        return None, "Open-ended Turbo activation refused: specify a positive `rounds=<N>` or `wins=<W>`."
    if rounds is not None and rounds <= 0:
        return None, "`rounds` must be >= 1."
    if wins is not None and wins <= 0:
        return None, "`wins` must be >= 1."
    if stake is None or not math.isfinite(stake) or stake <= 0:
        return None, "Missing or invalid `stake=<KES>` (must be a positive number)."

    guardian_mode = kv.get("guardian", "respect").strip().lower()
    if guardian_mode not in ("respect", "override"):
        return None, f"Parameter `guardian` must be `respect` or `override` (got `{guardian_mode}`)."

    return TurboRequest(
        guardian_override=guardian_mode == "override",
        start_stake=float(stake),
        rounds=rounds,
        wins=wins,
        max_rounds=max_rounds,
        T=t_kv,
        M=m_kv,
        target=tgt_kv,
        stop_loss=sl_kv,
        profit_target=tp_kv,
        ttl_sec=ttl_kv,
        close_policy=close_pol,
    ), None


class TurboEngine:
    """Thread-safe, closed-window Turbo execution controller with capital & ruin veto."""

    SCHEMA_VERSION = "1.0.0"

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        *,
        root_config: Optional[Dict[str, Any]] = None,
        state_path: Optional[str] = None,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._now = now_fn or time.time
        self.cfg = TurboConfig.from_dict(config, root_cfg=root_config)
        self.state_path = state_path or ""
        self.state: TurboState = TurboState.IDLE
        self.active_window: Optional[TurboWindow] = None
        self.last_closed_window: Optional[Dict[str, Any]] = None
        self.history: Deque[Dict[str, Any]] = deque(maxlen=25)
        self.state_error: str = ""
        if self.state_path:
            self._load_state()

    # ------------------------------------------------------------------ #
    # Persistence (atomic + SHA-256 integrity, fail-closed on corruption)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _digest_payload(payload: Dict[str, Any]) -> str:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def _save_state(self) -> None:
        if not self.state_path:
            return
        with self._lock:
            payload = {
                "schema_version": self.SCHEMA_VERSION,
                "state": self.state.value,
                "active_window": self.active_window.to_dict() if self.active_window else None,
                "last_closed_window": self.last_closed_window,
                "history": list(self.history),
                "saved_at": round(float(self._now()), 3),
            }
            envelope = {
                "payload": payload,
                "sha256": self._digest_payload(payload),
            }
            parent = os.path.dirname(os.path.abspath(self.state_path))
            os.makedirs(parent, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".turbo_state_", suffix=".tmp", dir=parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(envelope, fh, indent=2, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, self.state_path)
            except Exception as exc:
                logger.error(f"⚡ [TurboEngine] Failed to persist state: {exc}")
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _load_state(self) -> None:
        if not self.state_path or not os.path.exists(self.state_path):
            return
        with self._lock:
            try:
                with open(self.state_path, "r", encoding="utf-8") as fh:
                    env = json.load(fh)
                if not isinstance(env, dict) or "payload" not in env or "sha256" not in env:
                    raise ValueError("missing_envelope_or_digest")
                payload = env["payload"]
                if not isinstance(payload, dict):
                    raise ValueError("invalid_payload_type")
                expected = self._digest_payload(payload)
                if not hmac.compare_digest(str(env["sha256"]), expected):
                    raise ValueError("sha256_mismatch")

                raw_hist = payload.get("history")
                if isinstance(raw_hist, list):
                    self.history = deque(raw_hist[-25:], maxlen=25)
                self.last_closed_window = payload.get("last_closed_window")

                raw_win = payload.get("active_window")
                raw_state = str(payload.get("state", TurboState.IDLE.value))
                if raw_win and raw_state in (TurboState.ACTIVE.value, TurboState.CLOSING_WAIT_IDLE.value):
                    win = TurboWindow.from_dict(raw_win)
                    now = float(self._now())
                    self.active_window = win
                    self.state = TurboState(raw_state)
                    if self.cfg.close_on_restart:
                        self._finalize_close("RESTART_AUTO_CLOSE")
                    elif now >= win.expires_at:
                        self._finalize_close("WALL_CLOCK_EXPIRED")
                else:
                    self.state = TurboState.IDLE
                    self.active_window = None
            except Exception as exc:
                self.state_error = f"corrupt_state:{exc}"
                logger.error(f"⚡ [TurboEngine] Corrupt state file {self.state_path} — failing CLOSED: {exc}")
                self.active_window = None
                self.state = TurboState.IDLE
                self.last_closed_window = {
                    "close_reason": "CORRUPT_STATE_FAIL_CLOSED",
                    "error": str(exc),
                    "closed_at": float(self._now()),
                }

    # ------------------------------------------------------------------ #
    # Capital survival & ruin probability veto gate
    # ------------------------------------------------------------------ #
    def evaluate_veto(
        self,
        req: TurboRequest,
        *,
        balance: float,
        operator_halted: bool = False,
        primary_seq_active: bool = False,
        cra_blocked_reason: str = "",
        intel_snapshot: Optional[Dict[str, Any]] = None,
    ) -> TurboVetoResult:
        reasons: List[str] = []
        warnings: List[str] = []

        if not self.cfg.enabled:
            reasons.append("Turbo engine is disabled in configuration (`turbo.enabled: false`).")
        if operator_halted:
            reasons.append("Persistent operator halt is active — only abort/status commands are permitted.")
        if primary_seq_active:
            reasons.append("Primary Martingale sequence is already active — cannot hijack an in-flight ladder.")
        if cra_blocked_reason:
            reasons.append(f"CapitalRiskAuthority blocked new sequence: {cra_blocked_reason}")

        intel_reasons, intel_warnings, intel_summary = evaluate_intelligence_vetoes(self.cfg, intel_snapshot)
        reasons.extend(intel_reasons)
        warnings.extend(intel_warnings)

        # Window bounds (never open-ended)
        has_rounds = req.rounds is not None and int(req.rounds) > 0
        has_wins = req.wins is not None and int(req.wins) > 0
        if not has_rounds and not has_wins:
            reasons.append("No finite window bound provided (specify `rounds=<N>` or `wins=<W>`).")

        target_wins = int(req.wins) if has_wins else None
        if has_wins and target_wins > self.cfg.hard_max_wins:
            reasons.append(f"`wins={target_wins}` exceeds hard ceiling `hard_max_wins={self.cfg.hard_max_wins}`.")

        if has_rounds:
            max_rounds = int(req.rounds)
            if req.max_rounds is not None and int(req.max_rounds) > 0:
                max_rounds = min(max_rounds, int(req.max_rounds))
        elif has_wins:
            auto_backstop = min(self.cfg.hard_max_rounds, int(target_wins) * self.cfg.wins_backstop_rounds_per_win)
            max_rounds = int(req.max_rounds) if (req.max_rounds is not None and int(req.max_rounds) > 0) else auto_backstop
        else:
            max_rounds = 0

        if max_rounds <= 0:
            reasons.append("Computed `max_rounds` must be >= 1.")
        elif max_rounds > self.cfg.hard_max_rounds:
            reasons.append(f"`max_rounds={max_rounds}` exceeds hard ceiling `hard_max_rounds={self.cfg.hard_max_rounds}`.")

        # TTL bound (always finite)
        ttl_sec = float(req.ttl_sec if req.ttl_sec is not None else self.cfg.default_ttl_sec)
        if not math.isfinite(ttl_sec) or ttl_sec < 30.0:
            reasons.append(f"`ttl={ttl_sec}` must be finite and >= 30s.")
        elif ttl_sec > self.cfg.max_ttl_sec:
            reasons.append(f"`ttl={ttl_sec:.0f}s` exceeds hard ceiling `max_ttl_sec={self.cfg.max_ttl_sec:.0f}s`.")

        # T / M / Target bounds
        T = int(req.T if req.T is not None else self.cfg.default_T)
        M = int(req.M if req.M is not None else self.cfg.default_M)
        target_mult = float(req.target if req.target is not None else self.cfg.default_target)
        close_policy = (req.close_policy or self.cfg.default_close_policy).upper()
        if close_policy not in (TurboClosePolicy.RESTORE.value, TurboClosePolicy.STOP.value):
            reasons.append(f"Invalid close policy `{close_policy}` (expected RESTORE or STOP).")

        if T < self.cfg.abs_min_T or T > self.cfg.abs_max_T:
            reasons.append(f"`T={T}` outside allowed range [{self.cfg.abs_min_T}, {self.cfg.abs_max_T}].")
        if M < self.cfg.abs_min_M or M > self.cfg.abs_max_M:
            reasons.append(f"`M={M}` outside allowed range [{self.cfg.abs_min_M}, {self.cfg.abs_max_M}].")
        if not math.isfinite(target_mult) or target_mult < self.cfg.min_target or target_mult > self.cfg.max_target:
            reasons.append(f"`target={target_mult}` outside allowed range [{self.cfg.min_target:.2f}, {self.cfg.max_target:.2f}].")

        # Full cold-streak coverage check
        req_m_cover = max(self.cfg.abs_min_M, self.cfg.hist_max_cold - T + 1)
        covers_hist = (T + M) >= (self.cfg.hist_max_cold + 1)
        if not covers_hist:
            msg = (
                f"T={T}, M={M} gives T+M={T+M} < hist_max_cold+1 ({self.cfg.hist_max_cold + 1}); "
                f"full cover requires M >= {req_m_cover}."
            )
            if self.cfg.require_full_cover_veto:
                reasons.append(msg)
            else:
                warnings.append(msg)

        # Stake integerization (ROUND_DOWN — never round up)
        fixed_stake = int(floor_kes_int(max(0.0, float(req.start_stake or 0.0)), minimum_kes=0))
        if fixed_stake < int(math.ceil(self.cfg.min_stake)):
            reasons.append(f"Fixed stake `{req.start_stake}` rounds down to {fixed_stake} KES < min_stake ({self.cfg.min_stake:.0f}).")
        if fixed_stake > int(self.cfg.max_stake_cap):
            reasons.append(f"Fixed stake {fixed_stake} KES > turbo.max_stake_cap ({self.cfg.max_stake_cap:.0f}).")

        # Ladder geometry & solvency check
        bal = max(0.0, float(balance or 0.0)) if math.isfinite(float(balance or 0.0)) else 0.0
        spendable = max(0.0, bal - self.cfg.reserve_floor)
        max_allowed_cost = spendable * self.cfg.max_balance_frac

        safe_stake_calc = max(1, fixed_stake)
        _, ladder_cost, peak_step = compute_ladder_geometry(safe_stake_calc, M, target_mult)
        if fixed_stake >= 1:
            if ladder_cost > max_allowed_cost + 1e-9:
                reasons.append(
                    f"Insufficient survival margin: M={M} ladder cost {ladder_cost:,.0f} KES > "
                    f"allowed {max_allowed_cost:,.0f} KES ({self.cfg.max_balance_frac*100:.0f}% of "
                    f"{spendable:,.0f} spendable after {self.cfg.reserve_floor:,.0f} reserve)."
                )
            if peak_step > self.cfg.max_bet_amount + 1e-9:
                reasons.append(
                    f"Peak step-{M} stake {peak_step:,.0f} KES exceeds bot.max_bet_amount ({self.cfg.max_bet_amount:,.0f} KES)."
                )

        # Compute max safe integer stake passing BOTH solvency and peak-bet cap
        _, unit_cost, unit_peak = compute_ladder_geometry(1, M, target_mult)
        max_by_cost = int(math.floor(max_allowed_cost / max(1.0, unit_cost))) if max_allowed_cost > 0 else 0
        max_by_peak = int(math.floor(self.cfg.max_bet_amount / max(1.0, unit_peak))) if self.cfg.max_bet_amount > 0 else 0
        max_safe_stake = max(0, min(int(self.cfg.max_stake_cap), max_by_cost, max_by_peak))

        # Ruin probability gate (conservative Pareto/geometric)
        rm = compute_ruin_metrics(
            T=T,
            M=M,
            target_mult=target_mult,
            house_edge=self.cfg.house_edge,
            rounds_bound=max(1, max_rounds),
            wins_bound=target_wins,
        )
        if rm["p_seq_bust"] > self.cfg.max_seq_ruin_prob:
            reasons.append(
                f"Single-sequence ruin probability {rm['p_seq_bust']*100:.2f}% > "
                f"limit {self.cfg.max_seq_ruin_prob*100:.2f}% (M={M}, target={target_mult:.2f}x)."
            )
        if rm["p_window_ruin"] > self.cfg.max_window_ruin_prob:
            reasons.append(
                f"Window ruin probability {rm['p_window_ruin']*100:.2f}% across ~{rm['estimated_sequences']} seqs > "
                f"limit {self.cfg.max_window_ruin_prob*100:.2f}%."
            )

        # Effective stop-loss (bounded by CRA freeze_drawdown and spendable)
        sl_freeze_cap = max(1.0, bal * self.cfg.freeze_drawdown_frac)
        if req.stop_loss is not None and float(req.stop_loss) > 0:
            eff_sl = min(abs(float(req.stop_loss)), spendable if spendable > 0 else abs(float(req.stop_loss)))
            if abs(float(req.stop_loss)) > sl_freeze_cap + 1e-9:
                warnings.append(
                    f"Requested stop_loss ({float(req.stop_loss):,.0f}) exceeds CRA freeze cap ({sl_freeze_cap:,.0f}); clamped to {min(eff_sl, sl_freeze_cap):,.0f}."
                )
                eff_sl = min(eff_sl, sl_freeze_cap)
        else:
            eff_sl = round(min(ladder_cost, sl_freeze_cap) if bal > 0 else ladder_cost, 2)

        if req.profit_target is not None and float(req.profit_target) <= 0:
            reasons.append("Optional `tp` (profit_target) must be > 0.")

        return TurboVetoResult(
            approved=(len(reasons) == 0),
            reasons=reasons,
            warnings=warnings,
            fixed_start_stake=fixed_stake,
            T=T,
            M=M,
            target_mult=target_mult,
            max_rounds=max_rounds,
            target_wins=target_wins,
            ttl_sec=ttl_sec,
            ladder_cost=ladder_cost,
            peak_step_stake=peak_step,
            spendable_balance=spendable,
            max_allowed_cost=max_allowed_cost,
            p_hit=rm["p_hit"],
            p_seq_bust=rm["p_seq_bust"],
            p_window_ruin=rm["p_window_ruin"],
            estimated_sequences=rm["estimated_sequences"],
            max_safe_stake=max_safe_stake,
            full_cover_required_m=req_m_cover,
            covers_hist_max_cold=covers_hist,
            effective_stop_loss=round(eff_sl, 2),
            close_policy=close_policy,
            intel_veto_reasons=intel_reasons,
            intel_summary=intel_summary,
        )

    # ------------------------------------------------------------------ #
    # Lifecycle transitions
    # ------------------------------------------------------------------ #
    def is_active(self, *, primary_seq_active: bool = False) -> bool:
        with self._lock:
            self._check_expiry_unlocked(primary_seq_active=bool(primary_seq_active))
            return self.state in (TurboState.ACTIVE, TurboState.CLOSING_WAIT_IDLE) and self.active_window is not None

    def is_accepting_new_entries(self) -> bool:
        with self._lock:
            self._check_expiry_unlocked(primary_seq_active=False)
            return self.state == TurboState.ACTIVE and self.active_window is not None

    def _finalize_close(self, reason: str) -> Optional[Dict[str, Any]]:
        win = self.active_window
        if win is None:
            self.state = TurboState.IDLE
            return None
        win.close_reason = str(reason or "CLOSED")
        win.closed_at = float(self._now())
        snap = win.to_dict()
        self.last_closed_window = snap
        self.history.append(snap)
        self.active_window = None
        self.state = TurboState.IDLE
        self._save_state()
        logger.info(
            f"⚡ [TurboEngine] CLOSED window={win.window_id} reason={win.close_reason} "
            f"rounds={win.rounds_elapsed}/{win.max_rounds} wins={win.wins_achieved} "
            f"pnl={win.window_pnl:+.2f} KES policy={win.close_policy}"
        )
        return snap

    def _request_close_unlocked(self, reason: str, *, primary_seq_active: bool, force: bool = False) -> Optional[Dict[str, Any]]:
        if self.active_window is None:
            self.state = TurboState.IDLE
            return None
        if (not force) and primary_seq_active and self.cfg.defer_close_until_seq_idle:
            self.state = TurboState.CLOSING_WAIT_IDLE
            if not self.active_window.pending_close_reason:
                self.active_window.pending_close_reason = str(reason)
            self._save_state()
            logger.info(
                f"⚡ [TurboEngine] Close deferred until active sequence finishes: "
                f"window={self.active_window.window_id} pending_reason={self.active_window.pending_close_reason}"
            )
            return None
        return self._finalize_close(reason)

    def _check_expiry_unlocked(self, *, primary_seq_active: bool) -> Optional[Dict[str, Any]]:
        win = self.active_window
        if win is None:
            return None
        if self.state == TurboState.CLOSING_WAIT_IDLE and not primary_seq_active:
            return self._finalize_close(win.pending_close_reason or "CLOSED")
        if float(self._now()) >= float(win.expires_at):
            return self._request_close_unlocked("WALL_CLOCK_EXPIRED", primary_seq_active=primary_seq_active)
        return None

    def activate(
        self,
        req: TurboRequest,
        *,
        balance: float,
        round_no: int = 0,
        operator_halted: bool = False,
        primary_seq_active: bool = False,
        cra_blocked_reason: str = "",
        intel_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, TurboVetoResult, Optional[TurboWindow]]:
        with self._lock:
            self._check_expiry_unlocked(primary_seq_active=primary_seq_active)
            veto = self.evaluate_veto(
                req,
                balance=balance,
                operator_halted=operator_halted,
                primary_seq_active=primary_seq_active,
                cra_blocked_reason=cra_blocked_reason,
                intel_snapshot=intel_snapshot,
            )
            if self.active_window is not None:
                veto.approved = False
                veto.reasons.insert(
                    0,
                    f"Turbo window `{self.active_window.window_id}` is already {self.state.value} — "
                    "send `/turbo_abort` first or wait for it to close.",
                )
                return False, veto, None
            if not veto.approved:
                return False, veto, None

            now = float(self._now())
            mode = "hybrid" if (req.rounds and req.wins) else ("wins" if req.wins else "rounds")
            win = TurboWindow(
                window_id=f"turbo_{int(now)}_{uuid.uuid4().hex[:6]}",
                mode=mode,
                start_stake=veto.fixed_start_stake,
                T=veto.T,
                M=veto.M,
                target=veto.target_mult,
                max_rounds=veto.max_rounds,
                target_wins=veto.target_wins,
                stop_loss=veto.effective_stop_loss,
                profit_target=round(float(req.profit_target), 2) if req.profit_target else None,
                ttl_sec=veto.ttl_sec,
                close_policy=veto.close_policy,
                activated_at=now,
                expires_at=now + veto.ttl_sec,
                activation_balance=float(balance),
                start_round_no=int(round_no),
                source=req.source,
                actor=req.actor,
                guardian_override=req.guardian_override,
                veto_snapshot=veto.to_dict(),
            )
            self.active_window = win
            self.state = TurboState.ACTIVE
            self._save_state()
            logger.info(
                f"⚡ [TurboEngine] ACTIVATED window={win.window_id} mode={win.mode} "
                f"stake={win.start_stake} T={win.T} M={win.M} target={win.target:.2f}x "
                f"max_rounds={win.max_rounds} target_wins={win.target_wins} "
                f"guardian_override={win.guardian_override} "
                f"sl={win.stop_loss:.2f} ttl={win.ttl_sec:.0f}s policy={win.close_policy} "
                f"p_seq_bust={veto.p_seq_bust*100:.3f}% p_win_ruin={veto.p_window_ruin*100:.3f}%"
            )
            return True, veto, win

    def abort(self, reason: str = "OPERATOR_ABORT") -> Dict[str, Any]:
        with self._lock:
            was_active = self.active_window is not None
            wid = self.active_window.window_id if self.active_window else ""
            closed = self._finalize_close(reason) if was_active else None
            return {
                "was_active": was_active,
                "window_id": wid,
                "state": self.state.value,
                "closed": closed,
            }

    def on_round_tick(
        self,
        round_no: int,
        *,
        balance: float,
        primary_seq_active: bool,
    ) -> Optional[Dict[str, Any]]:
        """Advance window clock/round counters and execute deterministic closing rules."""
        with self._lock:
            win = self.active_window
            if win is None:
                return None

            # Already waiting for active sequence to settle
            if self.state == TurboState.CLOSING_WAIT_IDLE:
                if not primary_seq_active:
                    return self._finalize_close(win.pending_close_reason or "CLOSED")
                return None

            if int(round_no) != win.last_round_no:
                win.rounds_elapsed += 1
                win.last_round_no = int(round_no)

            # Check hard closing triggers in priority order
            if float(self._now()) >= float(win.expires_at):
                return self._request_close_unlocked("WALL_CLOCK_EXPIRED", primary_seq_active=primary_seq_active)
            if win.window_pnl <= -abs(win.stop_loss) + 1e-9:
                return self._request_close_unlocked("STOP_LOSS_HIT", primary_seq_active=primary_seq_active, force=True)
            if win.profit_target is not None and win.window_pnl >= win.profit_target - 1e-9:
                return self._request_close_unlocked("PROFIT_TARGET_HIT", primary_seq_active=primary_seq_active)
            if win.target_wins is not None and win.wins_achieved >= win.target_wins:
                return self._request_close_unlocked("WINDOW_WINS_TARGET", primary_seq_active=primary_seq_active)
            if win.rounds_elapsed >= win.max_rounds:
                reason = "MAX_ROUNDS_BACKSTOP" if win.mode == "wins" else "WINDOW_ROUNDS_COMPLETE"
                return self._request_close_unlocked(reason, primary_seq_active=primary_seq_active)
            if balance <= self.cfg.reserve_floor and not primary_seq_active:
                return self._request_close_unlocked("CAPITAL_INSOLVENT", primary_seq_active=False, force=True)

            self._save_state()
            return None

    def evaluate_signal(
        self,
        sig: str,
        stake: float,
        reason: str,
        *,
        current_streak: int,
        active_seq: bool,
        martingale_step: int,
        balance: float,
    ) -> Tuple[str, float, str, bool, float]:
        """
        Apply Turbo window terms to a round's primary signal.
        Returns (new_sig, new_stake, new_reason, owned_by_turbo, target_multiplier).
        """
        with self._lock:
            win = self.active_window
            if win is None:
                return sig, stake, reason, False, 2.0

            if self.state == TurboState.CLOSING_WAIT_IDLE:
                if not active_seq:
                    return "WAIT", 0.0, f"Turbo closing ({win.pending_close_reason})", False, win.target

            # Compute exact Turbo stake for this step
            steps, _, _ = compute_ladder_geometry(win.start_stake, win.M, win.target)
            if active_seq:
                if martingale_step >= win.M:
                    self._request_close_unlocked("SEQUENCE_MAX_DEPTH_REACHED", primary_seq_active=False, force=True)
                    return "STOP", 0.0, f"Turbo max depth M={win.M} reached", False, win.target
                t_stake = float(steps[martingale_step])
                if win.window_pnl - t_stake < -abs(win.stop_loss) - 1e-9:
                    self._request_close_unlocked("STOP_LOSS_GUARD", primary_seq_active=False, force=True)
                    return "STOP", 0.0, f"Turbo stop-loss: next step {t_stake:.0f} would exceed -{win.stop_loss:.0f}", False, win.target
                if balance < t_stake + self.cfg.reserve_floor:
                    self._request_close_unlocked("CAPITAL_INSOLVENT", primary_seq_active=False, force=True)
                    return "STOP", 0.0, f"Turbo insolvent (need {t_stake:.0f}+{self.cfg.reserve_floor:.0f}, bal={balance:.0f})", False, win.target
                return "BET", t_stake, f"TURBO[{win.window_id}] step {martingale_step+1}/{win.M} target={win.target:.2f}x", True, win.target

            # Not currently in a sequence — block new entries if closing
            if self.state != TurboState.ACTIVE:
                return "WAIT", 0.0, f"Turbo closing ({win.pending_close_reason})", False, win.target

            # Entry gate: fire when cold streak >= Turbo T (respecting solvency for step 0 + reserve)
            if int(current_streak) >= win.T:
                t_stake = float(steps[0])
                if win.window_pnl - t_stake < -abs(win.stop_loss) - 1e-9:
                    self._request_close_unlocked("STOP_LOSS_GUARD", primary_seq_active=False, force=True)
                    return "WAIT", 0.0, "Turbo stop-loss leaves no room for a new entry", False, win.target
                if balance < t_stake + self.cfg.reserve_floor:
                    self._request_close_unlocked("CAPITAL_INSOLVENT", primary_seq_active=False, force=True)
                    return "WAIT", 0.0, "Turbo insolvent for new entry", False, win.target
                return "BET", t_stake, f"TURBO[{win.window_id}] entry T={win.T} streak={current_streak} target={win.target:.2f}x", True, win.target

            return "WAIT", 0.0, f"TURBO[{win.window_id}] waiting streak {current_streak}/{win.T}", False, win.target

    def record_bet_placed(self, step: int) -> None:
        with self._lock:
            win = self.active_window
            if win is None:
                return
            win.bets_placed += 1
            win.current_seq_step = int(step)
            win.max_step_reached = max(win.max_step_reached, int(step))
            self._save_state()

    def record_bet_settlement(
        self,
        *,
        won: bool,
        actual_stake: float,
        pnl_delta: float,
        primary_seq_active: bool,
    ) -> Optional[Dict[str, Any]]:
        """Update Turbo window ledger and fire closing rules immediately on terminal condition."""
        with self._lock:
            win = self.active_window
            if win is None:
                return None

            win.window_pnl = round(win.window_pnl + float(pnl_delta), 2)
            win.peak_pnl = max(win.peak_pnl, win.window_pnl)
            win.min_pnl = min(win.min_pnl, win.window_pnl)
            if won:
                win.wins_achieved += 1
                win.current_seq_loss = 0.0
                win.current_seq_step = 0
                if not primary_seq_active:
                    win.seq_completed += 1
                    win.seq_won += 1
            else:
                win.losses += 1
                win.current_seq_loss = round(win.current_seq_loss + float(actual_stake), 2)
                if not primary_seq_active:
                    win.seq_completed += 1
                    win.seq_lost += 1
                    win.current_seq_loss = 0.0
                    win.current_seq_step = 0

            # Immediate closing checks
            if win.window_pnl <= -abs(win.stop_loss) + 1e-9:
                return self._request_close_unlocked("STOP_LOSS_HIT", primary_seq_active=primary_seq_active, force=True)
            if win.profit_target is not None and win.window_pnl >= win.profit_target - 1e-9:
                return self._request_close_unlocked("PROFIT_TARGET_HIT", primary_seq_active=primary_seq_active)
            if win.target_wins is not None and win.wins_achieved >= win.target_wins:
                return self._request_close_unlocked("WINDOW_WINS_TARGET", primary_seq_active=primary_seq_active)
            if win.rounds_elapsed >= win.max_rounds:
                reason = "MAX_ROUNDS_BACKSTOP" if win.mode == "wins" else "WINDOW_ROUNDS_COMPLETE"
                return self._request_close_unlocked(reason, primary_seq_active=primary_seq_active)
            if float(self._now()) >= float(win.expires_at):
                return self._request_close_unlocked("WALL_CLOCK_EXPIRED", primary_seq_active=primary_seq_active)
            if self.state == TurboState.CLOSING_WAIT_IDLE and not primary_seq_active:
                return self._finalize_close(win.pending_close_reason or "CLOSED")

            self._save_state()
            return None

    # ------------------------------------------------------------------ #
    # Status / Telegram command interface
    # ------------------------------------------------------------------ #
    def get_status_dict(self) -> Dict[str, Any]:
        with self._lock:
            win = self.active_window
            now = float(self._now())
            active_info = None
            if win is not None:
                active_info = {
                    **win.to_dict(),
                    "remaining_rounds": max(0, win.max_rounds - win.rounds_elapsed),
                    "remaining_wins": max(0, win.target_wins - win.wins_achieved) if win.target_wins is not None else None,
                    "remaining_ttl_sec": round(max(0.0, win.expires_at - now), 1),
                }
            return {
                "enabled": self.cfg.enabled,
                "state": self.state.value,
                "active_window": active_info,
                "last_closed_window": self.last_closed_window,
                "history_count": len(self.history),
                "state_error": self.state_error,
                "limits": {
                    "hard_max_rounds": self.cfg.hard_max_rounds,
                    "hard_max_wins": self.cfg.hard_max_wins,
                    "max_stake_cap": self.cfg.max_stake_cap,
                    "max_bet_amount": self.cfg.max_bet_amount,
                    "max_balance_frac": self.cfg.max_balance_frac,
                    "reserve_floor": self.cfg.reserve_floor,
                    "max_seq_ruin_prob": self.cfg.max_seq_ruin_prob,
                    "max_window_ruin_prob": self.cfg.max_window_ruin_prob,
                    "default_ttl_sec": self.cfg.default_ttl_sec,
                    "max_ttl_sec": self.cfg.max_ttl_sec,
                    "require_full_cover_veto": self.cfg.require_full_cover_veto,
                    "default_close_policy": self.cfg.default_close_policy,
                    "intel_vetoes_enabled": self.cfg.intel_vetoes_enabled,
                    "block_on_cold_trap": self.cfg.block_on_cold_trap,
                    "block_on_cold_prob_c9": self.cfg.block_on_cold_prob_c9,
                    "block_on_cold_prob_c12": self.cfg.block_on_cold_prob_c12,
                    "block_on_governor_defensive": self.cfg.block_on_governor_defensive,
                    "block_on_governor_session_critical": self.cfg.block_on_governor_session_critical,
                    "block_on_spell_sigma": self.cfg.block_on_spell_sigma,
                    "block_on_fusion_hard_veto": self.cfg.block_on_fusion_hard_veto,
                    "block_on_hazard_levels": list(self.cfg.block_on_hazard_levels),
                },
            }

    def format_status_message(self, *, abort_epoch: int = 0, safety_epoch: int = 0, injector_summary: str = "") -> str:
        st = self.get_status_dict()
        aw = st["active_window"]
        lc = st["last_closed_window"]
        lines = [
            "⚡ *TURBO ENGINE STATUS*",
            "",
            f"• *State:* `{st['state']}` | *Enabled:* `{st['enabled']}`",
            f"• *Abort Epoch:* `{abort_epoch}` | *Safety Epoch:* `{safety_epoch}`",
        ]
        if injector_summary:
            lines.append(f"• *FinalStakeInjector:* `{injector_summary}`")
        if aw:
            w_rem = f"{aw['remaining_wins']}/{aw['target_wins']}" if aw["target_wins"] is not None else "n/a"
            vs = aw.get("veto_snapshot") or {}
            lines.extend([
                "",
                f"*Active Window:* `{aw['window_id']}` (`{aw['mode']}`)",
                f"• Stake: `{aw['start_stake']} KES` | `T={aw['T']}` | `M={aw['M']}` | Target: `{aw['target']:.2f}x`",
                f"• Remaining: `{aw['remaining_rounds']}/{aw['max_rounds']}` rounds | `{w_rem}` wins | `{aw['remaining_ttl_sec']:.0f}s` TTL",
                f"• PnL: `{aw['window_pnl']:+.2f} KES` | SL: `-{aw['stop_loss']:.2f}` | TP: `{aw['profit_target'] if aw['profit_target'] is not None else 'none'}`",
                f"• Ruin Gate: `P_seq={vs.get('p_seq_bust', 0)*100:.3f}%` | `P_win={vs.get('p_window_ruin', 0)*100:.3f}%` | Ladder: `{vs.get('ladder_cost', 0):,.0f} KES`",
                f"• Close Policy: `{aw['close_policy']}` | Guardian: `{'OVERRIDE' if aw.get('guardian_override') else 'RESPECT'}`"
                + (f" | Pending: `{aw['pending_close_reason']}`" if aw.get("pending_close_reason") else ""),
            ])
        elif lc:
            lines.extend([
                "",
                f"*Last Closed Window:* `{lc.get('window_id', 'n/a')}`",
                f"• Reason: `{lc.get('close_reason', 'n/a')}` | PnL: `{float(lc.get('window_pnl', 0.0)):+.2f} KES`",
                f"• Progress: `{lc.get('rounds_elapsed', 0)}/{lc.get('max_rounds', 0)}` rounds | `{lc.get('wins_achieved', 0)}` wins",
            ])
        lines.extend([
            "",
            "*Commands:* `/turbo_on rounds=<N> stake=<S> [guardian=respect|override]` | `/turbo_on wins=<W> stake=<S>` | `/turbo_check ...` | `/turbo_abort` | `/turbo_config` | `/turbo_history`",
        ])
        return "\n".join(lines)

    def format_veto_message(self, veto: TurboVetoResult, *, title: str) -> str:
        badge = "✅ APPROVED" if veto.approved else "⛔ VETOED"
        lines = [
            f"⚡ *{title} — {badge}*",
            "",
            f"• Stake: `{veto.fixed_start_stake} KES` | `T={veto.T}` | `M={veto.M}` | Target: `{veto.target_mult:.2f}x`",
            f"• Window: `max_rounds={veto.max_rounds}` | `target_wins={veto.target_wins if veto.target_wins is not None else 'none'}` | `TTL={veto.ttl_sec:.0f}s` | `close={veto.close_policy}`",
            f"• Ladder Cost: `{veto.ladder_cost:,.0f} KES` (peak step `{veto.peak_step_stake:,.0f}`) | Allowed: `{veto.max_allowed_cost:,.0f} KES`",
            f"• Ruin Prob: `P_seq={veto.p_seq_bust*100:.3f}%` | `P_window={veto.p_window_ruin*100:.3f}%` (~`{veto.estimated_sequences}` seqs)",
            f"• Max Safe Stake: `{veto.max_safe_stake} KES` | Stop-Loss: `-{veto.effective_stop_loss:,.2f} KES`",
        ]
        if veto.intel_summary:
            intel_bits = []
            if "cold" in veto.intel_summary:
                c = veto.intel_summary["cold"]
                intel_bits.append(f"cold(trap={c['trap']}, c9={c['p_c9']:.2f}, c12={c['p_c12']:.2f})")
            if "governor" in veto.intel_summary:
                g = veto.intel_summary["governor"]
                intel_bits.append(f"gov={g['posture']}{'/CRIT' if g['session_critical'] else ''}")
            if "spell" in veto.intel_summary:
                s = veto.intel_summary["spell"]
                sp_txt = f"σ={s['sigma']:.2f}" if s["ready"] else "warm"
                intel_bits.append(f"spell={sp_txt}")
            if "fusion" in veto.intel_summary:
                f = veto.intel_summary["fusion"]
                fu_txt = "VETO" if f["hard_veto"] else f"{f['score']:+.2f}"
                intel_bits.append(f"fusion={fu_txt}")
            if "hazard" in veto.intel_summary:
                h = veto.intel_summary["hazard"]
                intel_bits.append(f"hazard={h['level']}")
            if intel_bits:
                lines.append(f"• Intel Gate: `{' | '.join(intel_bits)}`")
        if veto.reasons:
            lines.append("\n*Veto Reasons:*")
            lines.extend(f"  • {r}" for r in veto.reasons)
        if veto.warnings:
            lines.append("\n*Warnings:*")
            lines.extend(f"  • {w}" for w in veto.warnings)
        return "\n".join(lines)

    def handle_command(
        self,
        command: str,
        args: List[str],
        *,
        balance: float,
        round_no: int = 0,
        operator_halted: bool = False,
        primary_seq_active: bool = False,
        cra_blocked_reason: str = "",
        intel_snapshot: Optional[Dict[str, Any]] = None,
        abort_epoch: int = 0,
        safety_epoch: int = 0,
        injector_summary: str = "",
        actor: str = "",
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """
        Handle every `/turbo*` and `/boost` command deterministically.
        Returns (markdown_response, closed_window_or_none).
        """
        cmd = str(command or "").lower().strip()
        a0 = str(args[0]).lower().strip() if args else ""

        # Read-only status
        if cmd in ("/turbo_status", "/turbo_info", "/turbo_state") or (cmd == "/turbo" and a0 in ("", "status", "info", "state", "help")):
            return self.format_status_message(
                abort_epoch=abort_epoch,
                safety_epoch=safety_epoch,
                injector_summary=injector_summary,
            ), None

        # Config display
        if cmd == "/turbo_config" or (cmd == "/turbo" and a0 == "config"):
            lim = self.get_status_dict()["limits"]
            lines = [
                "⚙️ *TURBO ENGINE LIMITS & DEFAULTS*",
                "",
                f"• Hard Max Rounds: `{lim['hard_max_rounds']}` | Hard Max Wins: `{lim['hard_max_wins']}`",
                f"• Max Stake Cap: `{lim['max_stake_cap']:.0f} KES` | Max Bet: `{lim['max_bet_amount']:.0f} KES`",
                f"• Max Balance Fraction: `{lim['max_balance_frac']*100:.0f}%` | Reserve Floor: `{lim['reserve_floor']:.0f} KES`",
                f"• Max Seq Ruin Prob: `{lim['max_seq_ruin_prob']*100:.2f}%` | Max Window Ruin Prob: `{lim['max_window_ruin_prob']*100:.2f}%`",
                f"• Default TTL: `{lim['default_ttl_sec']:.0f}s` | Max TTL: `{lim['max_ttl_sec']:.0f}s`",
                f"• Full-Cover Veto: `{lim['require_full_cover_veto']}` | Default Close: `{lim['default_close_policy']}`",
                f"• Intel Vetoes: `enabled={lim['intel_vetoes_enabled']}` | `cold_trap={lim['block_on_cold_trap']}` | `c9>={lim['block_on_cold_prob_c9']:.2f}` | `c12>={lim['block_on_cold_prob_c12']:.2f}`",
                f"• Regime Gates: `gov_def={lim['block_on_governor_defensive']}` | `gov_crit={lim['block_on_governor_session_critical']}` | `spell_σ>={lim['block_on_spell_sigma']:.1f}` | `fusion_veto={lim['block_on_fusion_hard_veto']}` | `hazard={lim['block_on_hazard_levels']}`",
            ]
            return "\n".join(lines), None

        # History
        if cmd == "/turbo_history" or (cmd == "/turbo" and a0 == "history"):
            with self._lock:
                recent = list(self.history)[-5:]
            if not recent:
                return "📜 *Turbo History:* No closed Turbo windows recorded yet.", None
            lines = ["📜 *Recent Turbo Windows (last 5):*"]
            for w in reversed(recent):
                lines.append(
                    f"• `{w.get('window_id')}` | `{w.get('close_reason')}` | "
                    f"`{w.get('rounds_elapsed')}/{w.get('max_rounds')}r` | `{w.get('wins_achieved')}w` | "
                    f"`{float(w.get('window_pnl', 0.0)):+.2f} KES`"
                )
            return "\n".join(lines), None

        # Dry-run veto preview
        if cmd == "/turbo_check" or (cmd == "/turbo" and a0 == "check"):
            req, err = parse_turbo_args(args, command="/turbo_check")
            if err or req is None:
                return f"⛔ *TURBO CHECK REFUSED*\n\n{err}", None
            veto = self.evaluate_veto(
                req,
                balance=balance,
                operator_halted=operator_halted,
                primary_seq_active=primary_seq_active,
                cra_blocked_reason=cra_blocked_reason,
                intel_snapshot=intel_snapshot,
            )
            return self.format_veto_message(veto, title="TURBO PRE-FLIGHT CHECK (NO ACTIVATION)"), None

        # Set target / bounded config defaults (never while halted or active)
        if cmd in ("/turbo_target", "/turbo_exit_target", "/turbo_set"):
            if operator_halted:
                return "⛔ *TURBO CONFIG REFUSED* — Persistent operator halt is active.", None
            if self.is_active():
                return "⛔ *TURBO CONFIG REFUSED* — Cannot modify defaults while a Turbo window is ACTIVE.", None
            if cmd in ("/turbo_target", "/turbo_exit_target"):
                if not args:
                    return f"Usage: `{cmd} <{self.cfg.min_target:.2f}..{self.cfg.max_target:.2f}>`", None
                try:
                    tval = float(args[0])
                except ValueError:
                    return f"⛔ Invalid target `{args[0]}`.", None
                if not (self.cfg.min_target <= tval <= self.cfg.max_target):
                    return f"⛔ Target `{tval}` outside [{self.cfg.min_target:.2f}, {self.cfg.max_target:.2f}].", None
                self.cfg.default_target = round(tval, 2)
                return f"✅ Default Turbo target set to `{self.cfg.default_target:.2f}x`.", None

            # /turbo_set key=value
            if not args or "=" not in args[0]:
                return "Usage: `/turbo_set <key>=<value>` (e.g. `max_window_ruin_prob=0.03`, `default_ttl_sec=900`).", None
            k, v = args[0].split("=", 1)
            k, v = k.strip().lower(), v.strip()
            try:
                if k == "max_seq_ruin_prob":
                    fv = float(v)
                    if not (0.0001 <= fv <= 0.25):
                        return "⛔ `max_seq_ruin_prob` must be in [0.0001, 0.25].", None
                    self.cfg.max_seq_ruin_prob = fv
                elif k == "max_window_ruin_prob":
                    fv = float(v)
                    if not (0.0001 <= fv <= 0.50):
                        return "⛔ `max_window_ruin_prob` must be in [0.0001, 0.50].", None
                    self.cfg.max_window_ruin_prob = fv
                elif k == "max_balance_frac":
                    fv = float(v)
                    if not (0.10 <= fv <= 0.95):
                        return "⛔ `max_balance_frac` must be in [0.10, 0.95].", None
                    self.cfg.max_balance_frac = fv
                elif k == "default_ttl_sec":
                    fv = float(v)
                    if not (30.0 <= fv <= self.cfg.max_ttl_sec):
                        return f"⛔ `default_ttl_sec` must be in [30, {self.cfg.max_ttl_sec:.0f}].", None
                    self.cfg.default_ttl_sec = fv
                elif k == "require_full_cover_veto":
                    self.cfg.require_full_cover_veto = v.lower() in ("true", "1", "yes", "on")
                elif k == "default_close_policy":
                    cp = v.upper()
                    if cp not in (TurboClosePolicy.RESTORE.value, TurboClosePolicy.STOP.value):
                        return "⛔ `default_close_policy` must be `RESTORE` or `STOP`.", None
                    self.cfg.default_close_policy = cp
                elif k == "intel_vetoes_enabled":
                    self.cfg.intel_vetoes_enabled = v.lower() in ("true", "1", "yes", "on")
                elif k == "block_on_cold_trap":
                    self.cfg.block_on_cold_trap = v.lower() in ("true", "1", "yes", "on")
                elif k == "block_on_cold_prob_c9":
                    fv = float(v)
                    if not (0.0 <= fv <= 1.0):
                        return "⛔ `block_on_cold_prob_c9` must be in [0.0, 1.0].", None
                    self.cfg.block_on_cold_prob_c9 = fv
                elif k == "block_on_cold_prob_c12":
                    fv = float(v)
                    if not (0.0 <= fv <= 1.0):
                        return "⛔ `block_on_cold_prob_c12` must be in [0.0, 1.0].", None
                    self.cfg.block_on_cold_prob_c12 = fv
                elif k == "block_on_governor_defensive":
                    self.cfg.block_on_governor_defensive = v.lower() in ("true", "1", "yes", "on")
                elif k == "block_on_governor_session_critical":
                    self.cfg.block_on_governor_session_critical = v.lower() in ("true", "1", "yes", "on")
                elif k == "block_on_spell_sigma":
                    fv = float(v)
                    if not (0.0 <= fv <= 10.0):
                        return "⛔ `block_on_spell_sigma` must be in [0.0, 10.0].", None
                    self.cfg.block_on_spell_sigma = fv
                elif k == "block_on_fusion_hard_veto":
                    self.cfg.block_on_fusion_hard_veto = v.lower() in ("true", "1", "yes", "on")
                else:
                    return f"⛔ Unknown or immutable Turbo setting `{k}`.", None
            except ValueError:
                return f"⛔ Invalid value `{v}` for `{k}`.", None
            return f"✅ Turbo default `{k}` updated to `{getattr(self.cfg, k)}`.", None

        # Abort / close
        if cmd in ("/turbo_off", "/turbo_abort", "/turbo_exit", "/turbo_halt") or (cmd == "/turbo" and a0 in ("off", "abort", "exit", "stop", "halt")):
            res = self.abort(reason="OPERATOR_ABORT")
            if res["was_active"]:
                cl = res["closed"] or {}
                return (
                    f"🛑 *TURBO WINDOW ABORTED*\n\n"
                    f"• Window: `{res['window_id']}`\n"
                    f"• Reason: `OPERATOR_ABORT` | PnL: `{float(cl.get('window_pnl', 0.0)):+.2f} KES`\n"
                    f"• Progress: `{cl.get('rounds_elapsed', 0)}/{cl.get('max_rounds', 0)}` rounds | `{cl.get('wins_achieved', 0)}` wins\n"
                    f"• Abort Epoch: `{abort_epoch}` | State: `{res['state']}`"
                ), cl
            return (
                f"ℹ️ *No active Turbo window to abort.* Abort epoch bumped to `{abort_epoch}`.",
                None,
            )

        # Activate (strict closed-window + veto required!)
        if cmd in ("/turbo_on", "/turbo_boost", "/turbo_arm", "/turbo_activate", "/boost") or (
            cmd == "/turbo" and a0 in ("on", "boost", "arm", "start", "activate", "live")
        ):
            req, err = parse_turbo_args(args, command=cmd)
            if err or req is None:
                return f"⛔ *TURBO ACTIVATION REFUSED*\n\n{err}", None
            req.actor = actor
            ok, veto, win = self.activate(
                req,
                balance=balance,
                round_no=round_no,
                operator_halted=operator_halted,
                primary_seq_active=primary_seq_active,
                cra_blocked_reason=cra_blocked_reason,
                intel_snapshot=intel_snapshot,
            )
            if not ok or win is None:
                return self.format_veto_message(veto, title="TURBO ACTIVATION"), None
            msg = self.format_veto_message(veto, title=f"TURBO WINDOW ACTIVATED (`{win.window_id}`)")
            return msg, None

        # Reject bare /turbo without subcommand or unknown /turbo_* command (no open commands!)
        return (
            f"⛔ *Unknown or incomplete Turbo command `{cmd}`.*\n"
            "Use `/turbo_on rounds=<N> stake=<S>`, `/turbo_on wins=<W> stake=<S>`, "
            "`/turbo_check ...`, `/turbo_abort`, `/turbo_status`, `/turbo_config`, or `/turbo_history`."
        ), None
