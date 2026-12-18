#!/usr/bin/env python3
"""
p1_yield_optimizer.py — Phase-1 Structural Yield & Risk Audit for Panel 1 (P1).

Investigates how to raise P1's 24-hour net yield and Calmar ratio without lowering
(T, M) into negative-EV volume-bleed traps:
  - Pillar 1: Archive Target & Streak-Dependence Physics
              * Empirical hit-rate & house edge across cashout targets (1.50x..3.00x)
              * Conditional P(next < 2x | cold_streak == k) to verify memorylessness vs clustering
  - Pillar 2: Structural P1 Optimization Grid (30+ variants vs P1_BASELINE_T5_M10)
              * Family A: (T, M, t_cap) defensive & efficiency sweep (T=4..8, M=8..11, cap=4..7)
              * Family B: Vault lock & unit-sizing policies (0%, 25%, 50%, total-equity capped sizing, replenish)
              * Family C: Cashout target optimization with exact recovery stakes (1.65x..2.50x)
              * Family D: Anti-cluster cooldowns, DD-adaptive T, & 50/50 Dual-Cartridge P1 split
  - Pillar 3: Full 24h Metrics, 5-Fold Chronological Walk-Forward, 1,000-Path Block Bootstrap,
              Exact Double-Entry Conservation, & Strict GO/NO-GO Promotion Gating.
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
import json
import math
from pathlib import Path
import statistics
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import p1_sweetspot_audit as psa  # noqa: E402


# =============================================================================
# 1. Pillar 1: Archive Cashout Target & Cold-Streak Continuation Physics
# =============================================================================
def audit_archive_target_and_streak_physics(
    records: Sequence[psa.RoundRecord],
    targets: Tuple[float, ...] = (1.50, 1.65, 1.80, 1.95, 2.00, 2.10, 2.25, 2.50, 3.00),
    max_k: int = 12,
    gap_sec: float = 180.0,
) -> Dict[str, Any]:
    n = len(records)
    target_stats: Dict[str, Any] = {}
    for tgt in targets:
        hits = sum(1 for r in records if r.crash >= tgt)
        rate = (float(hits) / float(n)) if n > 0 else 0.0
        lo, hi = psa._wilson_ci(hits, n)
        ev_per_unit = rate * tgt - 1.0
        target_stats[f"{tgt:.2f}x"] = {
            "target": tgt,
            "n_rounds": n,
            "hits": hits,
            "hit_rate": round(rate, 5),
            "wilson_ci95": [round(lo, 5), round(hi, 5)],
            "ev_per_unit_pct": round(ev_per_unit * 100.0, 4),
        }

    # Gap-censored cold-streak continuation rate P(crash < 2.0x | current_cold_streak == k)
    streak_n = [0] * (max_k + 1)
    streak_fail = [0] * (max_k + 1)
    streak_ge2 = [0] * (max_k + 1)
    cold = 0
    total_valid = 0
    total_ge2 = 0

    for i, rec in enumerate(records):
        if (
            i > 0
            and rec.timestamp is not None
            and records[i - 1].timestamp is not None
        ):
            dt = rec.timestamp - records[i - 1].timestamp
            if dt > gap_sec or dt < 0:
                cold = 0
                continue
        if i > 0:
            total_valid += 1
            if rec.crash >= 2.0:
                total_ge2 += 1
            k_bin = min(cold, max_k)
            streak_n[k_bin] += 1
            if rec.crash >= 2.0:
                streak_ge2[k_bin] += 1
            else:
                streak_fail[k_bin] += 1
        cold = 0 if rec.crash >= 2.0 else (cold + 1)

    p_uncond_ge2 = (float(total_ge2) / float(total_valid)) if total_valid > 0 else 0.489
    streak_rows: Dict[str, Any] = {}
    pvals: List[float] = []
    keys_order: List[str] = []
    for k in range(max_k + 1):
        cnt = streak_n[k]
        hits = streak_ge2[k]
        p_hit = (float(hits) / float(cnt)) if cnt > 0 else 0.0
        lo, hi = psa._wilson_ci(hits, cnt)
        pv = psa._two_sided_binomial_p(hits, cnt, p_uncond_ge2) if cnt >= 20 else 1.0
        lbl = f"cold_{k}" if k < max_k else f"cold_{max_k}plus"
        keys_order.append(lbl)
        pvals.append(pv)
        streak_rows[lbl] = {
            "n": cnt,
            "ge2x_hits": hits,
            "ge2x_rate": round(p_hit, 5),
            "lift_vs_uncond": round(p_hit - p_uncond_ge2, 5),
            "wilson_ci95": [round(lo, 5), round(hi, 5)],
            "raw_p_value": round(pv, 6),
        }

    qvals = psa._benjamini_hochberg(pvals)
    for lbl, qv in zip(keys_order, qvals):
        streak_rows[lbl]["bh_fdr_q"] = qv

    return {
        "unconditional_ge2x_rate": round(p_uncond_ge2, 5),
        "cashout_targets": target_stats,
        "cold_streak_continuation": streak_rows,
    }


# =============================================================================
# 2. Sub-Cartridge Engine & Exact Debt-Recovery Sizing
# =============================================================================
def compute_unit_schedule(target_mult: float, t_cap: int) -> Tuple[float, ...]:
    """
    Returns per-step unit multipliers for a single cycle capped at `t_cap` steps
    such that winning at any step k yields >= +1.0x base unit net profit.
    For target == 2.0, this simplifies identically to powers of 2: (1, 2, 4, 8, ...).
    """
    if abs(target_mult - 2.0) < 1e-9:
        return tuple(float(2 ** k) for k in range(t_cap))
    net_edge = max(0.05, target_mult - 1.0)
    mults: List[float] = []
    spent = 0.0
    for _k in range(t_cap):
        # Need s * net_edge >= spent + 1.0
        raw_s = (spent + 1.0) / net_edge
        s_val = max(1.0, round(raw_s, 4))
        mults.append(s_val)
        spent += s_val
    return tuple(mults)


@dataclass
class P1YieldSpec:
    name: str
    family: str  # BASELINE | TM_SWEEP | VAULT_POLICY | TARGET_OPT | RISK_SHIELD | DUAL_SPLIT
    initial_p1_bankroll: float = 20000.0
    entry_t: int = 5
    base_m: int = 10
    t_cap: int = 6
    target_mult: float = 2.0
    vault_share: float = 0.50
    sizing_mode: str = "wager_only"  # wager_only | eq_50_vault | eq_100_vault | replenish_floor
    post_stop_cooldown: int = 0
    dd_adaptive_t: bool = False
    dd_step1_pct: float = 0.12
    dd_step2_pct: float = 0.20
    # Optional 50/50 secondary sub-cartridge running concurrently on half bankroll
    split_mode: bool = False
    split_share_a: float = 0.50
    b_entry_t: int = 7
    b_base_m: int = 9
    b_t_cap: int = 5
    b_target_mult: float = 2.0
    b_vault_share: float = 0.50


class _CartridgeState:
    __slots__ = (
        "initial_wager",
        "wager",
        "vault",
        "realized_pnl",
        "entry_t",
        "base_m",
        "t_cap",
        "target_mult",
        "vault_share",
        "sizing_mode",
        "post_stop_cooldown",
        "dd_adaptive_t",
        "dd_step1_pct",
        "dd_step2_pct",
        "unit_sched",
        "total_sched_units",
        "dyadic_cap_frac",
        "seq_active",
        "seq_step",
        "seq_unit",
        "seq_spent",
        "cooldown_left",
        "wins",
        "stops",
        "units_used",
        "peak_eq",
        "eq_24h_q",
    )

    def __init__(
        self,
        bankroll: float,
        entry_t: int,
        base_m: int,
        t_cap: int,
        target_mult: float,
        vault_share: float,
        sizing_mode: str,
        post_stop_cooldown: int,
        dd_adaptive_t: bool,
        dd_step1_pct: float,
        dd_step2_pct: float,
        ts0: float,
    ) -> None:
        self.initial_wager = float(bankroll)
        self.wager = float(bankroll)
        self.vault = 0.0
        self.realized_pnl = 0.0
        self.entry_t = int(entry_t)
        self.base_m = int(base_m)
        self.t_cap = int(t_cap)
        self.target_mult = float(target_mult)
        self.vault_share = float(vault_share)
        self.sizing_mode = str(sizing_mode)
        self.post_stop_cooldown = int(post_stop_cooldown)
        self.dd_adaptive_t = bool(dd_adaptive_t)
        self.dd_step1_pct = float(dd_step1_pct)
        self.dd_step2_pct = float(dd_step2_pct)

        self.unit_sched = compute_unit_schedule(self.target_mult, self.t_cap)
        self.total_sched_units = sum(self.unit_sched)
        self.dyadic_cap_frac = float((2 ** self.t_cap) - 1) / float(max(1, (2 ** self.base_m) - 1))

        self.seq_active = False
        self.seq_step = 0
        self.seq_unit = 0.0
        self.seq_spent = 0.0
        self.cooldown_left = 0

        self.wins = 0
        self.stops = 0
        self.units_used: List[float] = []
        self.peak_eq = float(bankroll)
        self.eq_24h_q: deque = deque([(ts0, float(bankroll))])

    def step(self, crash: float, cold_before: int, ts_cursor: float) -> Tuple[float, float]:
        while self.eq_24h_q and self.eq_24h_q[0][0] < ts_cursor - 86400.0:
            self.eq_24h_q.popleft()
        eq_cur = self.wager + self.vault
        pk24 = self.eq_24h_q[0][1] if self.eq_24h_q else self.initial_wager
        dd24 = max(0.0, pk24 - eq_cur) / max(1e-9, pk24)

        if self.cooldown_left > 0:
            self.cooldown_left -= 1

        # Optional vault replenish if wager drops below 40% of initial & vault has surplus
        if self.sizing_mode == "replenish_floor" and (not self.seq_active):
            floor_thresh = 0.40 * self.initial_wager
            if self.wager < floor_thresh and self.vault > 0.25 * self.initial_wager:
                pull = min(self.vault - 0.25 * self.initial_wager, floor_thresh - self.wager)
                if pull > 1.0:
                    self.vault -= pull
                    self.wager += pull

        # Entry decision strictly before outcome using causal cold_before
        if not self.seq_active and self.wager >= 1.0 and self.cooldown_left == 0:
            eff_t = self.entry_t
            if self.dd_adaptive_t:
                if dd24 >= self.dd_step2_pct:
                    eff_t += 2
                elif dd24 >= self.dd_step1_pct:
                    eff_t += 1

            if cold_before >= eff_t:
                if self.sizing_mode == "eq_50_vault":
                    ref_eq = self.wager + 0.50 * self.vault
                elif self.sizing_mode == "eq_75_vault":
                    ref_eq = self.wager + 0.75 * self.vault
                elif self.sizing_mode == "eq_100_vault":
                    ref_eq = self.wager + self.vault
                else:
                    ref_eq = self.wager

                if abs(self.target_mult - 2.0) < 1e-9:
                    denom = float((2 ** self.base_m) - 1)
                    u_cand = max(1.0, math.floor(ref_eq / denom))
                else:
                    # Keep exact same cycle risk budget ratio as base_m/t_cap at 2.0x
                    cycle_budget = ref_eq * self.dyadic_cap_frac
                    u_cand = max(1.0, math.floor(cycle_budget / max(1.0, self.total_sched_units)))

                # Hard safety: full worst-case sequence (including ceil() rounding on non-2x targets) must be affordable
                round_reserve = float(self.t_cap) if abs(self.target_mult - 2.0) > 1e-9 else 0.0
                max_afford_u = math.floor(max(0.0, self.wager - round_reserve) / max(1.0, self.total_sched_units))
                u_final = min(u_cand, max_afford_u) if max_afford_u >= 1.0 else (1.0 if self.wager >= 1.0 else 0.0)
                if u_final >= 1.0 and u_final <= self.wager + 1e-9:
                    self.seq_active = True
                    self.seq_step = 0
                    self.seq_unit = float(u_final)
                    self.seq_spent = 0.0
                    self.units_used.append(self.seq_unit)

        r_pnl = 0.0
        acted = 0.0
        if self.seq_active:
            raw_stake = self.seq_unit * self.unit_sched[self.seq_step]
            stake = float(math.ceil(raw_stake)) if abs(self.target_mult - 2.0) > 1e-9 else raw_stake
            if 1.0 <= stake <= self.wager + 1e-9:
                self.wager -= stake
                self.seq_spent += stake
                acted = stake
                if crash >= self.target_mult:
                    gross = stake * self.target_mult
                    net_win = gross - self.seq_spent
                    self.wager += gross
                    r_pnl = gross - stake
                    self.realized_pnl += r_pnl
                    if net_win > 0.0 and self.vault_share > 0.0:
                        v_cut = min(self.wager, net_win * self.vault_share)
                        self.wager -= v_cut
                        self.vault += v_cut
                    self.wins += 1
                    self.seq_active = False
                    self.seq_step = 0
                    self.seq_spent = 0.0
                else:
                    r_pnl = -stake
                    self.realized_pnl += r_pnl
                    self.seq_step += 1
                    if self.seq_step >= self.t_cap:
                        self.stops += 1
                        self.seq_active = False
                        self.seq_step = 0
                        self.seq_spent = 0.0
                        if self.post_stop_cooldown > 0:
                            self.cooldown_left = self.post_stop_cooldown
            else:
                self.seq_active = False
                self.seq_step = 0
                self.seq_spent = 0.0

        eq_after = self.wager + self.vault
        if eq_after > self.peak_eq:
            self.peak_eq = eq_after
        while self.eq_24h_q and self.eq_24h_q[-1][1] <= eq_after:
            self.eq_24h_q.pop()
        self.eq_24h_q.append((ts_cursor, eq_after))
        return r_pnl, acted


def simulate_p1_yield_variant(
    records: Sequence[psa.RoundRecord],
    spec: P1YieldSpec,
    gap_sec: float = 180.0,
) -> Dict[str, Any]:
    n = len(records)
    ts0 = float(records[0].timestamp) if (n > 0 and records[0].timestamp is not None) else 0.0

    if spec.split_mode:
        b_a = round(spec.initial_p1_bankroll * spec.split_share_a, 2)
        b_b = round(spec.initial_p1_bankroll - b_a, 2)
    else:
        b_a = float(spec.initial_p1_bankroll)
        b_b = 0.0

    cart_a = _CartridgeState(
        bankroll=b_a,
        entry_t=spec.entry_t,
        base_m=spec.base_m,
        t_cap=spec.t_cap,
        target_mult=spec.target_mult,
        vault_share=spec.vault_share,
        sizing_mode=spec.sizing_mode,
        post_stop_cooldown=spec.post_stop_cooldown,
        dd_adaptive_t=spec.dd_adaptive_t,
        dd_step1_pct=spec.dd_step1_pct,
        dd_step2_pct=spec.dd_step2_pct,
        ts0=ts0,
    )
    cart_b = (
        _CartridgeState(
            bankroll=b_b,
            entry_t=spec.b_entry_t,
            base_m=spec.b_base_m,
            t_cap=spec.b_t_cap,
            target_mult=spec.b_target_mult,
            vault_share=spec.b_vault_share,
            sizing_mode="wager_only",
            post_stop_cooldown=0,
            dd_adaptive_t=False,
            dd_step1_pct=0.12,
            dd_step2_pct=0.20,
            ts0=ts0,
        )
        if spec.split_mode
        else None
    )

    cold_streak = 0
    ts_cursor = ts0
    equity_curve: List[float] = [float(spec.initial_p1_bankroll)]
    round_pnls: List[float] = []
    round_activity: List[float] = []

    for i in range(n):
        rec = records[i]
        if (
            i > 0
            and rec.timestamp is not None
            and records[i - 1].timestamp is not None
        ):
            dt = rec.timestamp - records[i - 1].timestamp
            if dt > gap_sec or dt < 0:
                cold_streak = 0

        ts_cursor = float(rec.timestamp) if rec.timestamp is not None else (ts_cursor + 5.0)
        c = float(rec.crash)

        rp_a, act_a = cart_a.step(c, cold_streak, ts_cursor)
        rp_b, act_b = cart_b.step(c, cold_streak, ts_cursor) if cart_b is not None else (0.0, 0.0)

        cold_streak = 0 if c >= 2.0 else (cold_streak + 1)

        eq_tot = cart_a.wager + cart_a.vault + (cart_b.wager + cart_b.vault if cart_b is not None else 0.0)
        equity_curve.append(eq_tot)
        round_pnls.append(rp_a + rp_b)
        round_activity.append(act_a + act_b)

    windows = psa.slice_24h_windows(records)
    win_pnls: List[float] = []
    active_win_pnls: List[float] = []
    win_dds: List[float] = []
    for s_idx, e_idx, _hr in windows:
        sub_eq = equity_curve[s_idx : e_idx + 1]
        if len(sub_eq) < 2:
            continue
        wp = sub_eq[-1] - sub_eq[0]
        win_pnls.append(wp)
        if sum(round_activity[s_idx:e_idx]) > 1e-6:
            active_win_pnls.append(wp)
        w_pk = sub_eq[0]
        w_mdd = 0.0
        for v in sub_eq:
            if v > w_pk:
                w_pk = v
            if w_pk > 0:
                dv = (w_pk - v) / w_pk
                if dv > w_mdd:
                    w_mdd = dv
        win_dds.append(w_mdd * 100.0)

    total_wager = cart_a.wager + (cart_b.wager if cart_b is not None else 0.0)
    total_vault = cart_a.vault + (cart_b.vault if cart_b is not None else 0.0)
    total_realized = cart_a.realized_pnl + (cart_b.realized_pnl if cart_b is not None else 0.0)
    total_eq = total_wager + total_vault
    total_net = total_eq - spec.initial_p1_bankroll
    cons_err = abs(total_eq - (spec.initial_p1_bankroll + total_realized))

    pk_all = float(spec.initial_p1_bankroll)
    max_dd_frac = 0.0
    max_dd_abs = 0.0
    for v in equity_curve:
        if v > pk_all:
            pk_all = v
        if pk_all > 0:
            drop_abs = pk_all - v
            drop_frac = drop_abs / pk_all
            if drop_frac > max_dd_frac:
                max_dd_frac = drop_frac
            if drop_abs > max_dd_abs:
                max_dd_abs = drop_abs

    all_units = cart_a.units_used + (cart_b.units_used if cart_b is not None else [])
    total_wins = cart_a.wins + (cart_b.wins if cart_b is not None else 0)
    total_stops = cart_a.stops + (cart_b.stops if cart_b is not None else 0)
    total_turnover = sum(round_activity)
    roi_pct = (100.0 * total_net / total_turnover) if total_turnover > 0 else 0.0
    calmar = total_net / max(1.0, max_dd_abs)

    sorted_24 = sorted(win_pnls)
    sorted_act_24 = sorted(active_win_pnls)
    return {
        "name": spec.name,
        "family": spec.family,
        "params": f"T={spec.entry_t}/M={spec.base_m}/cap={spec.t_cap}/tgt={spec.target_mult:.2f}x/v={spec.vault_share:.2f}",
        "total_net_pnl": round(total_net, 2),
        "p1_vault": round(total_vault, 2),
        "p1_wager_end": round(total_wager, 2),
        "turnover": round(total_turnover, 2),
        "volume_roi_pct": round(roi_pct, 4),
        "windows_24h": len(win_pnls),
        "active_windows_24h": len(active_win_pnls),
        "mean_24h_pnl": round(statistics.mean(sorted_24), 2) if sorted_24 else 0.0,
        "median_24h_pnl": round(psa._percentile(sorted_24, 0.50), 2),
        "active_median_24h_pnl": round(psa._percentile(sorted_act_24, 0.50), 2),
        "worst_24h_pnl": round(sorted_24[0], 2) if sorted_24 else 0.0,
        "max_dd_pct": round(max_dd_frac * 100.0, 2),
        "max_24h_dd_pct": round(max(win_dds) if win_dds else 0.0, 2),
        "calmar_ratio": round(calmar, 3),
        "wins": total_wins,
        "stops": total_stops,
        "avg_unit": round(statistics.mean(all_units), 2) if all_units else 0.0,
        "double_entry_conserved": cons_err < 1e-6,
        "conservation_error": round(cons_err, 8),
        "_round_pnls": round_pnls,
    }


# =============================================================================
# 3. Full Yield Optimizer Grid & Walk-Forward / Bootstrap Pipeline
# =============================================================================
def build_yield_specs(initial_p1_bankroll: float) -> List[P1YieldSpec]:
    specs: List[P1YieldSpec] = [
        P1YieldSpec(
            name="P1_BASELINE_T5_M10_C6",
            family="BASELINE",
            initial_p1_bankroll=initial_p1_bankroll,
            entry_t=5,
            base_m=10,
            t_cap=6,
            vault_share=0.50,
        )
    ]

    # Family A: (T, M, t_cap) defensive & efficiency grid
    tm_grid = (
        ("T4_M10_C6", 4, 10, 6),
        ("T4_M11_C6", 4, 11, 6),
        ("T5_M9_C5", 5, 9, 5),
        ("T5_M9_C6", 5, 9, 6),
        ("T5_M10_C5", 5, 10, 5),
        ("T5_M10_C7", 5, 10, 7),
        ("T5_M11_C6", 5, 11, 6),
        ("T5_M11_C7", 5, 11, 7),
        ("T6_M9_C5", 6, 9, 5),
        ("T6_M9_C6", 6, 9, 6),
        ("T6_M10_C5", 6, 10, 5),
        ("T6_M10_C6", 6, 10, 6),
        ("T6_M10_C7", 6, 10, 7),
        ("T7_M8_C5", 7, 8, 5),
        ("T7_M9_C5", 7, 9, 5),
        ("T7_M9_C6", 7, 9, 6),
        ("T7_M10_C6", 7, 10, 6),
        ("T8_M8_C5", 8, 8, 5),
        ("T8_M9_C5", 8, 9, 5),
    )
    for lbl, t_val, m_val, cap_val in tm_grid:
        specs.append(
            P1YieldSpec(
                name=f"TM_{lbl}",
                family="TM_SWEEP",
                initial_p1_bankroll=initial_p1_bankroll,
                entry_t=t_val,
                base_m=m_val,
                t_cap=cap_val,
                vault_share=0.50,
            )
        )

    # Family B: Vault lock & sizing policies (addressing vault-drain unit shrinkage)
    vault_configs = (
        ("VAULT_00_REINVEST_T5_M10", 5, 10, 6, 0.00, "wager_only"),
        ("VAULT_25_LOCK_T5_M10", 5, 10, 6, 0.25, "wager_only"),
        ("VAULT_50_EQ50_SZ_T5_M10", 5, 10, 6, 0.50, "eq_50_vault"),
        ("VAULT_50_EQ100_SZ_T5_M10", 5, 10, 6, 0.50, "eq_100_vault"),
        ("VAULT_50_REPLENISH_T5_M10", 5, 10, 6, 0.50, "replenish_floor"),
        ("VAULT_25_LOCK_T6_M9", 6, 9, 6, 0.25, "wager_only"),
        ("VAULT_50_EQ50_SZ_T6_M9", 6, 9, 6, 0.50, "eq_50_vault"),
        ("VAULT_50_EQ50_SZ_T6_M9_C5", 6, 9, 5, 0.50, "eq_50_vault"),
        ("VAULT_50_EQ100_SZ_T6_M9_C5", 6, 9, 5, 0.50, "eq_100_vault"),
        ("VAULT_50_EQ100_SZ_T7_M9_C5", 7, 9, 5, 0.50, "eq_100_vault"),
    )
    for lbl, t_v, m_v, c_v, v_sh, sz_m in vault_configs:
        specs.append(
            P1YieldSpec(
                name=lbl,
                family="VAULT_POLICY",
                initial_p1_bankroll=initial_p1_bankroll,
                entry_t=t_v,
                base_m=m_v,
                t_cap=c_v,
                vault_share=v_sh,
                sizing_mode=sz_m,
            )
        )

    # Family C: Cashout target optimization with exact recovery stakes
    for tgt, t_v, m_v, c_v in (
        (1.65, 5, 10, 5),
        (1.80, 5, 10, 5),
        (1.95, 5, 10, 6),
        (2.10, 5, 10, 6),
        (2.25, 5, 10, 6),
        (2.50, 5, 10, 7),
    ):
        specs.append(
            P1YieldSpec(
                name=f"TGT_{int(round(tgt * 100))}_T{t_v}_M{m_v}_C{c_v}",
                family="TARGET_OPT",
                initial_p1_bankroll=initial_p1_bankroll,
                entry_t=t_v,
                base_m=m_v,
                t_cap=c_v,
                target_mult=tgt,
                vault_share=0.50,
            )
        )

    # Family D: Anti-cluster cooldowns, DD-adaptive T, & 50/50 Dual-Cartridge split
    specs.extend([
        P1YieldSpec(
            name="SHIELD_CD10_T5_M10",
            family="RISK_SHIELD",
            initial_p1_bankroll=initial_p1_bankroll,
            entry_t=5,
            base_m=10,
            t_cap=6,
            post_stop_cooldown=10,
        ),
        P1YieldSpec(
            name="SHIELD_CD25_T5_M10",
            family="RISK_SHIELD",
            initial_p1_bankroll=initial_p1_bankroll,
            entry_t=5,
            base_m=10,
            t_cap=6,
            post_stop_cooldown=25,
        ),
        P1YieldSpec(
            name="SHIELD_ADAPTIVE_T_DD",
            family="RISK_SHIELD",
            initial_p1_bankroll=initial_p1_bankroll,
            entry_t=5,
            base_m=10,
            t_cap=6,
            dd_adaptive_t=True,
        ),
        P1YieldSpec(
            name="SHIELD_ADAPTIVE_T_EQ50",
            family="RISK_SHIELD",
            initial_p1_bankroll=initial_p1_bankroll,
            entry_t=5,
            base_m=10,
            t_cap=6,
            sizing_mode="eq_50_vault",
            dd_adaptive_t=True,
        ),
        P1YieldSpec(
            name="DUAL_SPLIT_50_50_T5_T7",
            family="DUAL_SPLIT",
            initial_p1_bankroll=initial_p1_bankroll,
            entry_t=5,
            base_m=10,
            t_cap=6,
            split_mode=True,
            split_share_a=0.50,
            b_entry_t=7,
            b_base_m=9,
            b_t_cap=5,
        ),
    ])

    # Family E: Synergy & sensitivity ablation combining top promoted levers
    synergy_configs = (
        ("SYN_T6M9C5_EQ50_TGT195", 6, 9, 5, 1.95, "eq_50_vault", 0),
        ("SYN_T6M9C5_EQ50_CD10", 6, 9, 5, 2.00, "eq_50_vault", 10),
        ("SYN_T6M9C5_EQ50_TGT195_CD10", 6, 9, 5, 1.95, "eq_50_vault", 10),
        ("SYN_T6M9C5_EQ50_TGT190_CD10", 6, 9, 5, 1.90, "eq_50_vault", 10),
        ("SYN_T6M9C5_EQ50_TGT198_CD10", 6, 9, 5, 1.98, "eq_50_vault", 10),
        ("SYN_T6M9C5_EQ50_TGT195_CD25", 6, 9, 5, 1.95, "eq_50_vault", 25),
        ("SYN_T6M9C5_EQ75_TGT195_CD10", 6, 9, 5, 1.95, "eq_75_vault", 10),
        ("SYN_T6M9C5_EQ100_TGT195_CD10", 6, 9, 5, 1.95, "eq_100_vault", 10),
        ("SYN_T5M10C6_EQ50_TGT195_CD10", 5, 10, 6, 1.95, "eq_50_vault", 10),
    )
    for lbl, t_v, m_v, c_v, tgt_v, sz_m, cd_v in synergy_configs:
        specs.append(
            P1YieldSpec(
                name=lbl,
                family="SYNERGY",
                initial_p1_bankroll=initial_p1_bankroll,
                entry_t=t_v,
                base_m=m_v,
                t_cap=c_v,
                target_mult=tgt_v,
                vault_share=0.50,
                sizing_mode=sz_m,
                post_stop_cooldown=cd_v,
            )
        )
    return specs


def run_p1_yield_optimizer_audit(
    records: Sequence[psa.RoundRecord],
    initial_p1_bankroll: float = 20000.0,
    n_folds: int = 5,
    n_bootstrap_paths: int = 1000,
    gap_sec: float = 180.0,
    seed: int = 20261216,
) -> Dict[str, Any]:
    physics = audit_archive_target_and_streak_physics(records, gap_sec=gap_sec)
    specs = build_yield_specs(initial_p1_bankroll)

    n = len(records)
    fold_len = max(1, n // max(1, int(n_folds)))
    fold_slices: List[Tuple[int, int, int]] = []
    for f_i in range(int(n_folds)):
        s_i = f_i * fold_len
        e_i = n if f_i == (int(n_folds) - 1) else min(n, (f_i + 1) * fold_len)
        if e_i > s_i:
            fold_slices.append((f_i + 1, s_i, e_i))

    variants: Dict[str, Any] = {}
    base_res: Optional[Dict[str, Any]] = None
    base_mc: Optional[Dict[str, Any]] = None
    base_prof_folds = 0

    for spec in specs:
        full = simulate_p1_yield_variant(records, spec, gap_sec=gap_sec)
        r_pnls = full.pop("_round_pnls", [])
        mc = psa.block_bootstrap_mc(
            r_pnls,
            initial_bankroll=initial_p1_bankroll,
            n_paths=n_bootstrap_paths,
            block_len=50,
            seed=seed,
        )

        fold_rows: List[Dict[str, Any]] = []
        for fid, s_i, e_i in fold_slices:
            f_sim = simulate_p1_yield_variant(records[s_i:e_i], spec, gap_sec=gap_sec)
            f_sim.pop("_round_pnls", None)
            fold_rows.append({
                "fold": fid,
                "net_pnl": f_sim["total_net_pnl"],
                "max_dd_pct": f_sim["max_dd_pct"],
                "stops": f_sim["stops"],
                "conserved": f_sim["double_entry_conserved"],
            })

        prof_folds = sum(1 for fr in fold_rows if fr["net_pnl"] > 0.0)
        worst_fold = min((fr["net_pnl"] for fr in fold_rows), default=0.0)

        if spec.family == "BASELINE":
            base_res = full
            base_mc = mc
            base_prof_folds = prof_folds

        pnl_delta = round(full["total_net_pnl"] - (base_res["total_net_pnl"] if base_res else 0.0), 2)
        med24_delta = round(full["median_24h_pnl"] - (base_res["median_24h_pnl"] if base_res else 0.0), 2)
        dd_delta = round(full["max_dd_pct"] - (base_res["max_dd_pct"] if base_res else 0.0), 2)

        promotes = (
            spec.family != "BASELINE"
            and full["double_entry_conserved"]
            and full["total_net_pnl"] > 0.0
            and pnl_delta > 0.0
            and med24_delta >= 0.0
            and prof_folds >= max(3, base_prof_folds)
            and full["calmar_ratio"] >= (base_res["calmar_ratio"] if base_res else 0.0)
            and full["max_dd_pct"] <= ((base_res["max_dd_pct"] if base_res else 100.0) + 2.0)
            and mc["prob_profitable"] >= (base_mc["prob_profitable"] if base_mc else 0.0)
        )

        variants[spec.name] = {
            **full,
            "pnl_delta_vs_base": pnl_delta,
            "med24h_delta_vs_base": med24_delta,
            "dd_delta_vs_base": dd_delta,
            "wf_profitable_folds": prof_folds,
            "wf_folds_total": len(fold_rows),
            "wf_worst_fold_pnl": round(worst_fold, 2),
            "mc_prob_profitable": mc["prob_profitable"],
            "mc_mean_pnl": mc["mean_pnl"],
            "mc_p5_pnl": mc["p5_pnl"],
            "mc_p95_pnl": mc["p95_pnl"],
            "phase2_promote_gate": promotes,
        }

    ranked = sorted(
        (v for k, v in variants.items() if k != "P1_BASELINE_T5_M10_C6"),
        key=lambda x: (
            1 if x["phase2_promote_gate"] else 0,
            x["calmar_ratio"],
            x["total_net_pnl"],
        ),
        reverse=True,
    )
    promoted = [v["name"] for v in ranked if v["phase2_promote_gate"]]

    return {
        "total_rounds": n,
        "initial_p1_bankroll": initial_p1_bankroll,
        "pillar_1_archive_physics": physics,
        "baseline": variants["P1_BASELINE_T5_M10_C6"],
        "top_15_variants": ranked[:15],
        "promoted_for_phase2": promoted,
        "phase2_go_decision": "GO_PROMOTE_BEST" if promoted else "NO_GO_KEEP_BASELINE",
        "all_variants": variants,
    }


def format_yield_markdown_report(report: Dict[str, Any]) -> str:
    p1 = report["pillar_1_archive_physics"]
    lines: List[str] = [
        "# Phase-1 Panel 1 Yield & Risk Optimizer Audit",
        f"- **Total Rounds:** {report['total_rounds']:,}",
        f"- **Initial P1 Bankroll:** {report['initial_p1_bankroll']:.2f}",
        f"- **Phase-2 Decision:** `{report['phase2_go_decision']}`",
        "",
        "## Pillar 1A: Empirical Edge by Cashout Target",
        "| Target | Hit Rate | 95% Wilson CI | EV / Unit (%) |",
        "|---|---:|---|---:|",
    ]
    for tgt_lbl, st in p1["cashout_targets"].items():
        lines.append(
            f"| `{tgt_lbl}` | {st['hit_rate']:.5f} | [{st['wilson_ci95'][0]:.4f}, {st['wilson_ci95'][1]:.4f}] | "
            f"{st['ev_per_unit_pct']:+.4f}% |"
        )

    lines.extend([
        "",
        "## Pillar 1B: Conditional P(next >= 2.0x | cold_streak == k)",
        f"- **Unconditional `>=2.0x` rate:** {p1['unconditional_ge2x_rate']:.5f}",
        "",
        "| Streak Bin | N | Next >=2x | Lift | BH-FDR q |",
        "|---|---:|---:|---:|---:|",
    ])
    for lbl, st in p1["cold_streak_continuation"].items():
        lines.append(
            f"| `{lbl}` | {st['n']} | {st['ge2x_rate']:.5f} | {st['lift_vs_uncond']:+.5f} | {st['bh_fdr_q']:.4f} |"
        )

    b = report["baseline"]
    lines.extend([
        "",
        "## Pillar 2 & 3: Baseline vs Top 15 P1 Yield Candidates",
        "| Variant | Family | Net PnL | Delta | Med24h | MaxDD% | Calmar | W/S | WF Folds | MC P(Prof) | Gate |",
        "|---|---|---:|---:|---:|---:|---:|---|---:|---:|---|",
        f"| `{b['name']}` | `{b['family']}` | {b['total_net_pnl']:.2f} | 0.00 | {b['median_24h_pnl']:.2f} | "
        f"{b['max_dd_pct']:.2f}% | {b['calmar_ratio']:.3f} | {b['wins']}/{b['stops']} | "
        f"{b['wf_profitable_folds']}/{b['wf_folds_total']} | {b['mc_prob_profitable']:.3f} | BASELINE |",
    ])
    for v in report["top_15_variants"]:
        gate = "PASS" if v["phase2_promote_gate"] else "FAIL"
        lines.append(
            f"| `{v['name']}` | `{v['family']}` | {v['total_net_pnl']:.2f} | {v['pnl_delta_vs_base']:+.2f} | "
            f"{v['median_24h_pnl']:.2f} | {v['max_dd_pct']:.2f}% | {v['calmar_ratio']:.3f} | "
            f"{v['wins']}/{v['stops']} | {v['wf_profitable_folds']}/{v['wf_folds_total']} | "
            f"{v['mc_prob_profitable']:.3f} | {gate} |"
        )

    syn_rows = [v for v in report["all_variants"].values() if v["family"] == "SYNERGY"]
    if syn_rows:
        lines.extend([
            "",
            "## Pillar 4: Synergy & Neighbor Sensitivity Ablation",
            "| Variant | Net PnL | Delta | Med24h | MaxDD% | Calmar | W/S | AvgUnit | WF Folds | MC P(Prof) | Gate |",
            "|---|---:|---:|---:|---:|---:|---|---:|---:|---:|---|",
        ])
        for v in sorted(syn_rows, key=lambda x: (x["calmar_ratio"], x["total_net_pnl"]), reverse=True):
            gate = "PASS" if v["phase2_promote_gate"] else "FAIL"
            lines.append(
                f"| `{v['name']}` | {v['total_net_pnl']:.2f} | {v['pnl_delta_vs_base']:+.2f} | "
                f"{v['median_24h_pnl']:.2f} | {v['max_dd_pct']:.2f}% | {v['calmar_ratio']:.3f} | "
                f"{v['wins']}/{v['stops']} | {v['avg_unit']:.1f} | "
                f"{v['wf_profitable_folds']}/{v['wf_folds_total']} | {v['mc_prob_profitable']:.3f} | {gate} |"
            )
    return "\n".join(lines) + "\n"


def _main() -> None:
    parser = argparse.ArgumentParser(description="Phase-1 Panel 1 Yield & Risk Optimizer")
    parser.add_argument("--archive", type=str, default=str(Path("round_data") / "all_rounds.jsonl"))
    parser.add_argument("--p1-bankroll", type=float, default=20000.0)
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--bootstrap-paths", type=int, default=1000)
    parser.add_argument("--out-dir", type=str, default="logs")
    parser.add_argument("--synthetic", action="store_true")
    args = parser.parse_args()

    archive_path = Path(args.archive)
    if archive_path.exists():
        recs = psa.load_round_records_from_path(str(archive_path))
        src_label = str(archive_path)
    elif args.synthetic:
        recs = psa._generate_synthetic_stress_records()
        src_label = "SYNTHETIC_STRESS_FALLBACK"
    else:
        print(f"File not found: {archive_path.resolve()}")
        return

    rep = run_p1_yield_optimizer_audit(
        recs,
        initial_p1_bankroll=args.p1_bankroll,
        n_folds=args.folds,
        n_bootstrap_paths=args.bootstrap_paths,
    )
    rep["source"] = src_label

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "p1_yield_optimizer.json"
    md_path = out_dir / "p1_yield_optimizer.md"
    json_path.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    md_path.write_text(format_yield_markdown_report(rep), encoding="utf-8")

    p1 = rep["pillar_1_archive_physics"]
    print(
        f"Source={src_label} | Rounds={rep['total_rounds']:,} | Uncond>=2x={p1['unconditional_ge2x_rate']:.5f} "
        f"| Decision={rep['phase2_go_decision']}"
    )
    print("=== PILLAR 1: CASHOUT TARGET HOUSE EDGE ===")
    for lbl, st in p1["cashout_targets"].items():
        print(f"Target={lbl:<6} | HitRate={st['hit_rate']:.5f} | EV/Unit={st['ev_per_unit_pct']:>+7.4f}%")

    def _print_row(v: Dict[str, Any]) -> None:
        gate = "BASE" if v["family"] == "BASELINE" else ("PASS" if v["phase2_promote_gate"] else "FAIL")
        print(
            f"{v['name']:<29} | PnL={v['total_net_pnl']:>8.2f} ({v['pnl_delta_vs_base']:>+8.2f}) | "
            f"Med24={v['median_24h_pnl']:>7.2f} | DD={v['max_dd_pct']:>5.2f}% | "
            f"Cal={v['calmar_ratio']:>6.3f} | W/S={v['wins']:>4}/{v['stops']:<3} | "
            f"U={v['avg_unit']:>5.1f} | WF={v['wf_profitable_folds']}/{v['wf_folds_total']} | "
            f"MCp={v['mc_prob_profitable']:.3f} | Eq={v['double_entry_conserved']} | {gate}"
        )

    print("\n=== PILLAR 2 & 3: BASELINE vs TOP 15 P1 YIELD CANDIDATES ===")
    for v in [rep["baseline"]] + rep["top_15_variants"]:
        _print_row(v)

    syn_rows = sorted(
        (v for v in rep["all_variants"].values() if v["family"] == "SYNERGY"),
        key=lambda x: (x["calmar_ratio"], x["total_net_pnl"]),
        reverse=True,
    )
    if syn_rows:
        print("\n=== PILLAR 4: SYNERGY & SENSITIVITY ABLATION ===")
        _print_row(rep["baseline"])
        for v in syn_rows:
            _print_row(v)

    print(f"\nSaved full reports to {json_path} and {md_path}")


if __name__ == "__main__":
    _main()
