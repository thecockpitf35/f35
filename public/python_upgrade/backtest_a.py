#!/usr/bin/env python3
"""
backtest_a.py — Refined Dual-Panel (P1 + P2 Sniper Reload Compounder) 24h Benchmark.

Fixes applied over the initial backtest_a draft:
  1. P1 Net-Profit Vault Skim: Skims `p1_vault_share` strictly from *net cycle profit*
     (`gross - p1_spent`) rather than step gross profit, avoiding working-capital bleed
     on multi-step recoveries.
  2. Cumulative Profit-Floor Ratchet (No Double-Skim): Tracks `p2_shot_spent` and
     `p2_chain_locked_profit` so intra-chain vault locks ratchet only the cumulative
     shortfall above `p2_seed_bankroll`, and `STOP_RESET` never re-sweeps vault funds.
  3. Vault Starvation & Auto-Replenish Telemetry: Counts `p2_starvation_rounds`,
     separates `active_windows_24h` / `active_median_24h_pnl` from idle `0.00` windows,
     and benchmarks `p2_fixed2x_replenish` (`auto_replenish_from_vault=True`).
  4. Rollback-Resilient 24h Window Slicer: Skips minor out-of-order clock glitches
     (`t_cur < t0`) instead of shattering 24h windows into 0-round fragments, and fixes
     the short-array threshold (`max(1, int(0.8 * n))`).
  5. Double-Entry Conservation Check: Verifies zero accounting drift across every run.
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
from datetime import datetime
import json
import math
from pathlib import Path
import random
import statistics
from typing import Any, Dict, List, Optional, Sequence, Tuple


@dataclass
class RoundRecord:
    crash: float
    timestamp: Optional[float] = None
    total_bets: Optional[int] = None
    player_peak: Optional[int] = None


@dataclass
class SniperBenchmarkConfig:
    initial_bankroll: float = 1000.0
    p1_allocation_pct: float = 0.80
    p2_allocation_pct: float = 0.20
    m_base: int = 9
    p1_base_t: int = 6
    p1_t_cap: int = 5
    p1_target_mult: float = 1.95
    p1_vault_share: float = 0.50
    p1_vault_equity_weight: float = 0.75
    p1_post_stop_cooldown: int = 10
    m_low_up: int = 5
    m_low_dn: int = 5
    t_cap_up: int = 1
    t_cap_dn: int = 2
    p2_compound_depth_target: int = 5
    p2_reload_profit_share: float = 0.75
    p2_vault_lock_share: float = 0.25
    lock_after_compound_step: int = 5
    lock_profit_floor_pct: float = 0.50
    p2_auto_replenish_from_vault: bool = False
    candidate_targets: Tuple[float, ...] = (1.5, 1.75, 2.0, 2.25, 2.5, 3.0)
    max_compound_target: float = 2.0
    min_sample_n: int = 40
    prior_strength: float = 80.0
    min_ev_edge: float = 0.015
    max_24h_drawdown_pct: float = 0.25
    max_consecutive_stops: int = 4
    stop_cooldown_rounds: int = 20
    gap_threshold_sec: float = 180.0


def compute_p1_unit_schedule(target_mult: float, t_cap: int) -> Tuple[float, ...]:
    cap = max(1, int(t_cap))
    tgt = float(target_mult)
    if abs(tgt - 2.0) < 1e-9:
        return tuple(float(2 ** k) for k in range(cap))
    net_edge = max(0.05, tgt - 1.0)
    mults: List[float] = []
    spent = 0.0
    for _k in range(cap):
        s_val = max(1.0, round((spent + 1.0) / net_edge, 4))
        mults.append(s_val)
        spent += s_val
    return tuple(mults)


def _extract_crash(rec: Any) -> Optional[float]:
    if isinstance(rec, (int, float)):
        v = float(rec)
        return v if v >= 1.0 else None
    if not isinstance(rec, dict):
        return None
    for k in ("crash_multiplier", "crash", "multiplier", "bust", "result", "odds"):
        if k in rec and rec[k] is not None:
            try:
                v = float(rec[k])
                if v >= 1.0:
                    return v
            except (TypeError, ValueError):
                continue
    return None


def _parse_timestamp(raw_ts: Any) -> Optional[float]:
    if raw_ts is None:
        return None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        return val / 1000.0 if val > 1e12 else val
    if isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        try:
            val = float(s)
            return val / 1000.0 if val > 1e12 else val
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def load_round_records_from_path(path: str) -> List[RoundRecord]:
    pth = Path(path)
    if not pth.exists():
        raise FileNotFoundError(path)
    records: List[RoundRecord] = []

    def _to_record(obj: Any) -> Optional[RoundRecord]:
        c = _extract_crash(obj)
        if c is None or not (1.0 <= c <= 1_000_000.0):
            return None
        if not isinstance(obj, dict):
            return RoundRecord(crash=c)
        ts = _parse_timestamp(
            obj.get("ts_epoch")
            or obj.get("timestamp")
            or obj.get("round_end_time")
            or obj.get("round_start_time")
        )
        bets = obj.get("total_bets_placed", obj.get("bets", obj.get("total_bets")))
        peak = obj.get("player_count_peak", obj.get("player_count"))
        return RoundRecord(
            crash=c,
            timestamp=ts,
            total_bets=int(bets) if isinstance(bets, (int, float)) else None,
            player_peak=int(peak) if isinstance(peak, (int, float)) else None,
        )

    if pth.suffix.lower() == ".jsonl" or str(path).endswith(".jsonl"):
        with open(pth, "r", encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = _to_record(json.loads(s))
                    if rec is not None:
                        records.append(rec)
                except json.JSONDecodeError:
                    continue
    else:
        with open(pth, "r", encoding="utf-8-sig", errors="replace") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key in ("rounds", "crashes", "data", "results"):
                if key in data and isinstance(data[key], list):
                    data = data[key]
                    break
        if isinstance(data, list):
            for item in data:
                rec = _to_record(item)
                if rec is not None:
                    records.append(rec)
    return records


def slice_24h_windows(
    records: Sequence[RoundRecord], window_sec: float = 86400.0
) -> List[Tuple[int, int, float]]:
    """
    Slices records into contiguous ~24-hour timestamp blocks.
    Skips minor out-of-order clock glitches (`t_cur < t0`) instead of creating
    0-round fragments; falls back to 3,600-round blocks if timestamps are absent.
    """
    n = len(records)
    if n == 0:
        return []
    ts_list = [r.timestamp for r in records]
    valid_ts = sum(1 for t in ts_list if t is not None)
    if valid_ts < max(1, int(0.8 * n)):
        step = 3600
        return [(s, min(n, s + step), 24.0) for s in range(0, n, step)]

    windows: List[Tuple[int, int, float]] = []
    start_idx = 0
    while start_idx < n:
        t0 = ts_list[start_idx]
        if t0 is None:
            end_idx = min(n, start_idx + 3600)
            windows.append((start_idx, end_idx, 24.0))
            start_idx = end_idx
            continue
        end_idx = start_idx + 1
        t_max = t0
        while end_idx < n:
            t_cur = ts_list[end_idx]
            if t_cur is None:
                end_idx += 1
                continue
            if t_cur < t0:
                end_idx += 1
                continue
            if (t_cur - t0) >= window_sec:
                break
            if t_cur > t_max:
                t_max = t_cur
            end_idx += 1
        span_hr = ((t_max - t0) / 3600.0) if t_max >= t0 else 24.0
        windows.append((start_idx, end_idx, round(span_hr, 2)))
        start_idx = end_idx
    return windows


def _compute_causal_features(
    records: Sequence[RoundRecord], gap_sec: float = 180.0
) -> List[Dict[str, Any]]:
    """
    Computes strictly causal (<= t-1) indicators and rolling traffic terciles.
    Resets indicator state cleanly across timestamp gaps > `gap_sec`.
    """
    n = len(records)
    out: List[Dict[str, Any]] = []

    hist_mults: List[float] = []
    hist_bets: List[int] = []
    ema12: Optional[float] = None
    ema26: Optional[float] = None
    sig_line: Optional[float] = None

    prev_ma20: Optional[float] = None
    prev2_ma20: Optional[float] = None
    prev_macd: Optional[float] = None
    prev2_macd: Optional[float] = None
    prev_sig: Optional[float] = None
    prev2_sig: Optional[float] = None

    k12 = 2.0 / 13.0
    k26 = 2.0 / 27.0
    k9 = 2.0 / 10.0

    for i in range(n):
        gap_reset = False
        if (
            i > 0
            and records[i].timestamp is not None
            and records[i - 1].timestamp is not None
        ):
            dt = records[i].timestamp - records[i - 1].timestamp
            if dt > gap_sec or dt < 0:
                gap_reset = True

        if gap_reset:
            hist_mults.clear()
            hist_bets.clear()
            ema12 = ema26 = sig_line = None
            prev_ma20 = prev2_ma20 = None
            prev_macd = prev2_macd = None
            prev_sig = prev2_sig = None

        ma20_now = (sum(hist_mults[-20:]) / 20.0) if len(hist_mults) >= 20 else None

        traffic_tercile = "UNKNOWN"
        if len(hist_bets) >= 30:
            sorted_b = sorted(hist_bets[-300:])
            q1 = sorted_b[len(sorted_b) // 3]
            q2 = sorted_b[(2 * len(sorted_b)) // 3]
            last_b = hist_bets[-1]
            if last_b <= q1:
                traffic_tercile = "LOW_TRAFFIC"
            elif last_b <= q2:
                traffic_tercile = "MID_TRAFFIC"
            else:
                traffic_tercile = "HIGH_TRAFFIC"

        ma_cross_macd_up = False
        ma_cross_macd_dn = False
        ma20_below_2x = False
        if prev_ma20 is not None and prev_macd is not None:
            ma20_below_2x = prev_ma20 < 2.0
            if prev2_ma20 is not None and prev2_macd is not None:
                ma_cross_macd_up = (prev2_ma20 <= prev2_macd) and (
                    prev_ma20 > prev_macd
                )
                ma_cross_macd_dn = (prev2_ma20 >= prev2_macd) and (
                    prev_ma20 < prev_macd
                )

        cold_streak = 0
        for m_val in reversed(hist_mults):
            if m_val < 2.0:
                cold_streak += 1
            else:
                break

        out.append({
            "ma_cross_macd_up": ma_cross_macd_up,
            "ma_cross_macd_dn": ma_cross_macd_dn,
            "ma20_below_2x": ma20_below_2x,
            "cold_streak": cold_streak,
            "traffic_tercile": traffic_tercile,
            "gap_reset": gap_reset,
        })

        c_i = records[i].crash
        hist_mults.append(c_i)
        if records[i].total_bets is not None:
            hist_bets.append(records[i].total_bets)

        prev2_ma20, prev_ma20 = prev_ma20, ma20_now
        if ema12 is None:
            ema12 = c_i
            ema26 = c_i
        else:
            ema12 = c_i * k12 + ema12 * (1.0 - k12)
            ema26 = c_i * k26 + ema26 * (1.0 - k26)
        cur_macd = ema12 - ema26
        if sig_line is None:
            sig_line = cur_macd
        else:
            sig_line = cur_macd * k9 + sig_line * (1.0 - k9)

        prev2_macd, prev_macd = prev_macd, cur_macd
        prev2_sig, prev_sig = prev_sig, sig_line

    return out


class CausalTargetLocker:
    """
    Empirical-Bayes target locker conditioned on `(signal_key, traffic_tercile)` with
    pooled `(signal_key, "ALL")` fallback when tercile counts are below `min_sample_n`.
    Updates strictly after round `i` resolves.
    """

    def __init__(self, cfg: SniperBenchmarkConfig):
        self.cfg = cfg
        self.counts: Dict[Tuple[str, str], int] = {}
        self.hits: Dict[Tuple[str, str], Dict[float, int]] = {}

    def _estimate_bucket(
        self, bucket: Tuple[str, str]
    ) -> Tuple[int, Dict[float, Tuple[float, float]]]:
        n_obs = self.counts.get(bucket, 0)
        h_map = self.hits.get(bucket, {})
        w0 = float(self.cfg.prior_strength)
        stats_by_t: Dict[float, Tuple[float, float]] = {}
        for t_cand in self.cfg.candidate_targets:
            t_f = float(t_cand)
            prior_p = min(0.95, 0.99 / t_f)
            post_p = (float(h_map.get(t_f, 0)) + prior_p * w0) / (float(n_obs) + w0)
            ev = post_p * t_f - 1.0
            stats_by_t[t_f] = (post_p, ev)
        return n_obs, stats_by_t

    def select_target(
        self, signal_key: str, traffic_tercile: str, max_target: Optional[float] = None
    ) -> Tuple[float, bool]:
        reg = str(traffic_tercile or "UNKNOWN")
        n_reg, st_reg = self._estimate_bucket((signal_key, reg))
        if reg != "UNKNOWN" and n_reg >= self.cfg.min_sample_n:
            n_use, st_use = n_reg, st_reg
        else:
            n_use, st_use = self._estimate_bucket((signal_key, "ALL"))

        _, ev_def = st_use.get(2.0, (0.99 / 2.0, -0.01))
        chosen_t = 2.0
        overridden = False
        cap_t = self.cfg.max_compound_target if max_target is None else max_target
        if n_use >= self.cfg.min_sample_n:
            allowed_items = [
                (k, v) for k, v in st_use.items() if float(k) <= float(cap_t) + 1e-9
            ]
            if allowed_items:
                best_t, (_best_p, best_ev) = max(
                    allowed_items,
                    key=lambda kv: (kv[1][1], -abs(kv[0] - 2.0)),
                )
                if (
                    abs(best_t - 2.0) > 1e-6
                    and best_ev >= self.cfg.min_ev_edge
                    and (best_ev - ev_def) >= self.cfg.min_ev_edge
                ):
                    chosen_t = float(best_t)
                    overridden = True
        return chosen_t, overridden

    def observe(
        self, signal_key: str, traffic_tercile: str, realized_mult: float
    ) -> None:
        if signal_key == "NONE":
            return
        reg = str(traffic_tercile or "UNKNOWN")
        for r_key in (reg, "ALL"):
            bk = (signal_key, r_key)
            self.counts[bk] = self.counts.get(bk, 0) + 1
            h_map = self.hits.setdefault(
                bk, {float(t): 0 for t in self.cfg.candidate_targets}
            )
            for t_cand in self.cfg.candidate_targets:
                t_f = float(t_cand)
                if realized_mult >= t_f:
                    h_map[t_f] = h_map.get(t_f, 0) + 1


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    n = len(sorted_vals)
    if n == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, float(q))) * float(n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - float(lo)
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def run_sniper_24h_benchmark(
    records: Sequence[RoundRecord],
    cfg: SniperBenchmarkConfig,
    mode: str = "combined_dynamic",
    compound_depth_target: Optional[int] = None,
    auto_replenish_from_vault: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Evaluates P1 Base + P2 Sniper Reload Compounder across `records` with strict
    double-entry conservation and 24-hour active vs idle window attribution.
    """
    depth_cap = (
        int(compound_depth_target)
        if compound_depth_target is not None
        else int(cfg.p2_compound_depth_target)
    )
    replenish = (
        bool(auto_replenish_from_vault)
        if auto_replenish_from_vault is not None
        else bool(cfg.p2_auto_replenish_from_vault)
    )
    feats = _compute_causal_features(records, gap_sec=cfg.gap_threshold_sec)
    locker = CausalTargetLocker(cfg)

    enable_p1 = mode in ("p1_only", "combined_dynamic", "combined_fixed2x")
    enable_p2 = mode != "p1_only"
    p1_seed = cfg.initial_bankroll * cfg.p1_allocation_pct if enable_p1 else 0.0
    p2_seed = cfg.initial_bankroll * cfg.p2_allocation_pct if enable_p2 else 0.0
    reserve_bankroll = max(0.0, cfg.initial_bankroll - (p1_seed + p2_seed))

    p1_wager = p1_seed
    p1_vault = 0.0
    p2_wager = p2_seed
    p2_vault = 0.0

    p1_active = False
    p1_step = 0
    p1_unit = 0.0
    p1_spent = 0.0
    p1_bets = 0
    p1_wins = 0
    p1_stops = 0
    p1_cooldown_left = 0
    p1_turnover = 0.0
    p2_turnover = 0.0
    p1_unit_sched = compute_p1_unit_schedule(cfg.p1_target_mult, cfg.p1_t_cap)
    p1_total_sched_units = sum(p1_unit_sched)
    p1_dyadic_cap_frac = float((2 ** cfg.p1_t_cap) - 1) / float(max(1, (2 ** cfg.m_base) - 1))

    p2_state = "IDLE_SCANNING"
    p2_step = 0
    p2_stake = 0.0
    p2_shot_spent = 0.0
    p2_target_locked = 2.0
    p2_signal_key = "NONE"
    p2_traffic = "UNKNOWN"
    p2_reload_chain_step = 0
    p2_chain_profit = 0.0
    p2_chain_locked_profit = 0.0

    shots_armed = 0
    shots_fired = 0
    p2_wins = 0
    p2_stops = 0
    chains_completed_depth = 0
    max_chain_reached = 0
    target_overrides = 0
    p2_starvation_rounds = 0
    p2_replenished_kes = 0.0
    p2_consecutive_stops = 0
    p2_cooldown_left = 0
    realized_pnl = 0.0

    ts_cursor = 0.0
    p2_eq_24h_q: deque = deque([(0.0, p2_seed)])
    equity_curve: List[float] = [cfg.initial_bankroll]
    round_activity: List[float] = []

    for i, rec in enumerate(records):
        f = feats[i]
        crash = rec.crash
        acted_vol = 0.0
        ts_cursor = float(rec.timestamp) if rec.timestamp is not None else (ts_cursor + 5.0)
        p2_eq_cur = p2_wager + p2_vault
        while p2_eq_24h_q and p2_eq_24h_q[0][0] < ts_cursor - 86400.0:
            p2_eq_24h_q.popleft()
        p2_24h_peak = max((v for _t, v in p2_eq_24h_q), default=p2_seed)
        p2_24h_dd = max(0.0, p2_24h_peak - p2_eq_cur) / max(1e-9, p2_24h_peak)
        p2_dd_brake = p2_24h_dd >= cfg.max_24h_drawdown_pct

        # ── Panel 1: Promoted SYN_T6M9C5_EQ75_TGT195_CD10 workhorse ──
        if enable_p1 and p1_wager >= 1.0:
            p1_stopped_this_round = False
            if not p1_active and p1_cooldown_left == 0 and f["cold_streak"] >= cfg.p1_base_t:
                ref_eq = p1_wager + float(cfg.p1_vault_equity_weight) * p1_vault
                is_non_2x = abs(float(cfg.p1_target_mult) - 2.0) > 1e-9
                if not is_non_2x:
                    denom = float((2 ** cfg.m_base) - 1)
                    u_cand = max(1.0, math.floor(ref_eq / denom))
                    round_reserve = 0.0
                else:
                    cycle_budget = ref_eq * p1_dyadic_cap_frac
                    u_cand = max(1.0, math.floor(cycle_budget / max(1.0, p1_total_sched_units)))
                    round_reserve = float(cfg.p1_t_cap)
                max_afford_u = math.floor(max(0.0, p1_wager - round_reserve) / max(1.0, p1_total_sched_units))
                u = float(min(u_cand, max_afford_u)) if max_afford_u >= 1.0 else (1.0 if p1_wager >= 1.0 else 0.0)
                if u >= 1.0 and u <= p1_wager + 1e-9:
                    p1_active = True
                    p1_step = 0
                    p1_unit = float(u)
                    p1_spent = 0.0
            if p1_active:
                raw_s1 = p1_unit * p1_unit_sched[p1_step]
                stake1 = float(math.ceil(raw_s1)) if abs(float(cfg.p1_target_mult) - 2.0) > 1e-9 else raw_s1
                if 1.0 <= stake1 <= p1_wager + 1e-9:
                    p1_wager -= stake1
                    p1_spent += stake1
                    p1_bets += 1
                    p1_turnover += stake1
                    acted_vol += stake1
                    if crash >= float(cfg.p1_target_mult):
                        gross1 = stake1 * float(cfg.p1_target_mult)
                        net_cycle_win = gross1 - p1_spent
                        p1_wager += gross1
                        realized_pnl += gross1 - stake1
                        if net_cycle_win > 0.0 and cfg.p1_vault_share > 0.0:
                            vault_cut = min(p1_wager, net_cycle_win * cfg.p1_vault_share)
                            p1_wager -= vault_cut
                            p1_vault += vault_cut
                        p1_wins += 1
                        p1_active = False
                        p1_step = 0
                        p1_spent = 0.0
                    else:
                        realized_pnl -= stake1
                        p1_step += 1
                        if p1_step >= cfg.p1_t_cap:
                            p1_stops += 1
                            p1_active = False
                            p1_step = 0
                            p1_spent = 0.0
                            if cfg.p1_post_stop_cooldown > 0:
                                p1_cooldown_left = int(cfg.p1_post_stop_cooldown)
                                p1_stopped_this_round = True
                else:
                    p1_active = False
                    p1_step = 0
                    p1_spent = 0.0
            if (not p1_stopped_this_round) and (not p1_active) and p1_cooldown_left > 0:
                p1_cooldown_left -= 1

        # ── Panel 2: Causal Sniper with Ratcheted Compound Vault ──
        if enable_p2:
            if p2_cooldown_left > 0 and p2_state == "IDLE_SCANNING":
                p2_cooldown_left -= 1

            if (
                replenish
                and (not p2_dd_brake)
                and p2_state in ("IDLE_SCANNING", "STOP_RESET")
                and p2_wager < max(1.0, 0.25 * p2_seed)
                and p2_vault > 0.0
            ):
                needed = max(0.0, p2_seed - p2_wager)
                topup = min(p2_vault, needed)
                if topup > 0.0:
                    p2_vault -= topup
                    p2_wager += topup
                    p2_replenished_kes += topup

            if p2_wager < 1.0 and p2_state in ("IDLE_SCANNING", "STOP_RESET"):
                p2_starvation_rounds += 1

            if p2_wager >= 1.0:
                if (
                    p2_state in ("IDLE_SCANNING", "HIT_RELOADED", "STOP_RESET")
                    and (not p2_dd_brake or p2_state == "HIT_RELOADED")
                    and p2_cooldown_left == 0
                ):
                    trig_up = f["ma_cross_macd_up"]
                    trig_dn = f["ma_cross_macd_dn"]
                    if trig_up or trig_dn:
                        p2_signal_key = "ma_cross_macd_up" if trig_up else "ma_cross_macd_dn"
                        p2_traffic = f["traffic_tercile"]
                        m_sel = cfg.m_low_up if trig_up else cfg.m_low_dn
                        t_cap_sig = cfg.t_cap_up if trig_up else cfg.t_cap_dn
                        denom2 = float((2 ** m_sel) - 1)
                        cap_mult = float((2 ** t_cap_sig) - 1)
                        base_p1 = max(1.0, p2_wager / denom2)
                        if p2_state == "HIT_RELOADED" and p2_chain_profit > p2_chain_locked_profit:
                            unlocked_prof = p2_chain_profit - p2_chain_locked_profit
                            reinvest_budget = base_p1 * cap_mult + unlocked_prof
                            p2_stake = min(
                                p2_wager / cap_mult,
                                max(base_p1, reinvest_budget / cap_mult),
                            )
                        else:
                            p2_reload_chain_step = 0
                            p2_chain_profit = 0.0
                            p2_chain_locked_profit = 0.0
                            p2_stake = min(p2_wager / cap_mult, base_p1)
                        if mode in ("p2_dynamic", "combined_dynamic"):
                            t_sel, did_ov = locker.select_target(p2_signal_key, p2_traffic)
                            p2_target_locked = t_sel
                            if did_ov:
                                target_overrides += 1
                        else:
                            p2_target_locked = 2.0
                        p2_step = 0
                        p2_shot_spent = 0.0
                        p2_state = "SIGNAL_ARMED"
                        shots_armed += 1

                if p2_state == "SIGNAL_ARMED":
                    p2_state = "IN_SHOT"

                if p2_state == "IN_SHOT":
                    t_cap_active = (
                        cfg.t_cap_up if p2_signal_key == "ma_cross_macd_up" else cfg.t_cap_dn
                    )
                    shot_stake = min(p2_wager, p2_stake * float(2 ** p2_step))
                    if 1.0 <= shot_stake <= p2_wager + 1e-9:
                        p2_wager -= shot_stake
                        p2_shot_spent += shot_stake
                        shots_fired += 1
                        p2_turnover += shot_stake
                        acted_vol += shot_stake
                        if crash >= p2_target_locked:
                            gross2 = shot_stake * p2_target_locked
                            net_cycle_win = gross2 - p2_shot_spent
                            realized_pnl += gross2 - shot_stake
                            p2_wins += 1
                            p2_consecutive_stops = 0
                            p2_reload_chain_step += 1
                            max_chain_reached = max(max_chain_reached, p2_reload_chain_step)

                            # Return principal + split only pure positive cycle net profit
                            p2_wager += p2_shot_spent
                            if net_cycle_win > 0.0:
                                reload_part = net_cycle_win * cfg.p2_reload_profit_share
                                vault_part = net_cycle_win * cfg.p2_vault_lock_share
                                unalloc_part = max(0.0, net_cycle_win - reload_part - vault_part)
                                p2_wager += reload_part
                                p2_vault += vault_part + unalloc_part
                                p2_chain_profit += net_cycle_win
                                p2_chain_locked_profit += vault_part + unalloc_part

                            # Ratchet profit floor without double-skimming across steps
                            if (
                                p2_reload_chain_step >= cfg.lock_after_compound_step
                                and p2_chain_profit > 0.0
                            ):
                                target_locked_floor = (
                                    p2_chain_profit * cfg.lock_profit_floor_pct
                                )
                                shortfall = target_locked_floor - p2_chain_locked_profit
                                if shortfall > 1e-6:
                                    transfer = min(shortfall, max(0.0, p2_wager - p2_seed))
                                    if transfer > 0.0:
                                        p2_wager -= transfer
                                        p2_vault += transfer
                                        p2_chain_locked_profit += transfer

                            if p2_reload_chain_step >= depth_cap:
                                chains_completed_depth += 1
                                excess = max(0.0, p2_wager - p2_seed)
                                if excess > 0.0:
                                    p2_wager -= excess
                                    p2_vault += excess
                                p2_reload_chain_step = 0
                                p2_chain_profit = 0.0
                                p2_chain_locked_profit = 0.0
                                p2_state = "IDLE_SCANNING"
                            else:
                                p2_state = "HIT_RELOADED"
                            p2_shot_spent = 0.0
                            p2_step = 0
                        else:
                            realized_pnl -= shot_stake
                            p2_step += 1
                            if p2_step >= t_cap_active:
                                p2_stops += 1
                                p2_consecutive_stops += 1
                                if p2_consecutive_stops >= cfg.max_consecutive_stops:
                                    p2_cooldown_left = cfg.stop_cooldown_rounds
                                    p2_consecutive_stops = 0
                                p2_reload_chain_step = 0
                                p2_chain_profit = 0.0
                                p2_chain_locked_profit = 0.0
                                p2_shot_spent = 0.0
                                p2_step = 0
                                p2_state = "IDLE_SCANNING"
                    else:
                        p2_reload_chain_step = 0
                        p2_chain_profit = 0.0
                        p2_chain_locked_profit = 0.0
                        p2_shot_spent = 0.0
                        p2_step = 0
                        p2_state = "IDLE_SCANNING"

        if f["ma_cross_macd_up"]:
            locker.observe("ma_cross_macd_up", f["traffic_tercile"], crash)
        if f["ma_cross_macd_dn"]:
            locker.observe("ma_cross_macd_dn", f["traffic_tercile"], crash)

        while p2_eq_24h_q and p2_eq_24h_q[-1][1] <= (p2_wager + p2_vault):
            p2_eq_24h_q.pop()
        p2_eq_24h_q.append((ts_cursor, p2_wager + p2_vault))
        round_activity.append(acted_vol)
        equity_curve.append(p1_wager + p1_vault + p2_wager + p2_vault + reserve_bankroll)

    windows = slice_24h_windows(records)
    win_pnls: List[float] = []
    active_win_pnls: List[float] = []
    win_dds: List[float] = []
    for s_idx, e_idx, _hr in windows:
        sub_eq = equity_curve[s_idx : e_idx + 1]
        if len(sub_eq) < 2:
            continue
        w_pnl = sub_eq[-1] - sub_eq[0]
        win_pnls.append(w_pnl)
        if sum(round_activity[s_idx:e_idx]) > 1e-6:
            active_win_pnls.append(w_pnl)
        w_peak = sub_eq[0]
        w_max_dd = 0.0
        for val in sub_eq:
            if val > w_peak:
                w_peak = val
            if w_peak > 0:
                dd_v = (w_peak - val) / w_peak
                if dd_v > w_max_dd:
                    w_max_dd = dd_v
        win_dds.append(w_max_dd * 100.0)

    total_eq = p1_wager + p1_vault + p2_wager + p2_vault + reserve_bankroll
    total_net_pnl = total_eq - cfg.initial_bankroll
    conservation_err = abs(total_eq - (cfg.initial_bankroll + realized_pnl))
    peak_all = cfg.initial_bankroll
    max_dd_all = 0.0
    for val in equity_curve:
        if val > peak_all:
            peak_all = val
        if peak_all > 0:
            d_v = (peak_all - val) / peak_all
            if d_v > max_dd_all:
                max_dd_all = d_v

    sorted_24h = sorted(win_pnls)
    sorted_active_24h = sorted(active_win_pnls)
    p5_24h = _percentile(sorted_24h, 0.05)
    med_24h = _percentile(sorted_24h, 0.50)
    active_med_24h = _percentile(sorted_active_24h, 0.50)
    mean_24h = statistics.mean(sorted_24h) if sorted_24h else 0.0
    worst_24h = sorted_24h[0] if sorted_24h else 0.0

    tot_turnover = p1_turnover + p2_turnover
    margin_pct = (100.0 * total_net_pnl / tot_turnover) if tot_turnover > 0.0 else 0.0
    return {
        "mode": mode,
        "depth_cap": depth_cap,
        "auto_replenish": replenish,
        "windows_24h": len(win_pnls),
        "active_windows_24h": len(active_win_pnls),
        "total_net_pnl": round(total_net_pnl, 2),
        "total_turnover": round(tot_turnover, 2),
        "p1_turnover": round(p1_turnover, 2),
        "p2_turnover": round(p2_turnover, 2),
        "profitability_margin_pct": round(margin_pct, 4),
        "p1_wins": p1_wins,
        "p1_stops": p1_stops,
        "p1_vault": round(p1_vault, 2),
        "p2_vault": round(p2_vault, 2),
        "p2_wager_end": round(p2_wager, 2),
        "p2_starvation_rounds": p2_starvation_rounds,
        "p2_replenished_kes": round(p2_replenished_kes, 2),
        "max_dd_pct": round(max_dd_all * 100.0, 2),
        "max_24h_dd_pct": round(max(win_dds) if win_dds else 0.0, 2),
        "mean_24h_pnl": round(mean_24h, 2),
        "median_24h_pnl": round(med_24h, 2),
        "active_median_24h_pnl": round(active_med_24h, 2),
        "p5_24h_pnl": round(p5_24h, 2),
        "worst_24h_pnl": round(worst_24h, 2),
        "shots_armed": shots_armed,
        "shots_fired": shots_fired,
        "p2_wins": p2_wins,
        "p2_stops": p2_stops,
        "max_chain_reached": max_chain_reached,
        "chains_completed_depth": chains_completed_depth,
        "target_overrides": target_overrides,
        "double_entry_conserved": conservation_err < 1e-6,
        "conservation_error": round(conservation_err, 8),
    }


def _generate_synthetic_stress_records(n: int = 8500, seed: int = 42) -> List[RoundRecord]:
    rng = random.Random(seed)
    out: List[RoundRecord] = []
    t0 = 1700000000.0
    for i in range(n):
        u = max(1e-6, rng.random())
        mult = max(1.0, min(500.0, round(0.99 / u, 2)))
        out.append(
            RoundRecord(
                crash=mult,
                timestamp=t0 + i * 25.0,
                total_bets=rng.randint(80, 420),
                player_peak=rng.randint(30, 180),
            )
        )
    return out


def _main() -> None:
    parser = argparse.ArgumentParser(description="Refined Dual-Panel 24h Benchmark")
    parser.add_argument("--archive", type=str, default=str(Path("round_data") / "all_rounds.jsonl"))
    parser.add_argument("--synthetic", action="store_true", help="Run on synthetic fallback stream if archive missing")
    args = parser.parse_args()

    archive_path = Path(args.archive)
    if archive_path.exists():
        recs = load_round_records_from_path(str(archive_path))
        src_label = str(archive_path)
    elif args.synthetic:
        recs = _generate_synthetic_stress_records()
        src_label = "SYNTHETIC_STRESS_FALLBACK"
    else:
        print(f"File not found: {archive_path.resolve()}")
        return

    with_ts = sum(1 for r in recs if r.timestamp is not None)
    with_bets = sum(1 for r in recs if r.total_bets is not None)
    cfg = SniperBenchmarkConfig(initial_bankroll=1000.0)
    wins = slice_24h_windows(recs)
    print(
        f"Source={src_label} | Records={len(recs):,} (ts={with_ts:,}, bets={with_bets:,}) "
        f"| 24h_windows={len(wins)}"
    )
    runs = [
        ("p1_only", 1, False),
        ("p2_fixed2x", 1, False),
        ("p2_fixed2x", 5, False),
        ("p2_fixed2x", 5, True),
        ("p2_fixed2x", 10, False),
        ("p2_dynamic", 5, False),
        ("p2_dynamic", 10, False),
        ("combined_dynamic", 5, False),
    ]
    for m_name, d_cap, rep in runs:
        res = run_sniper_24h_benchmark(
            recs,
            cfg,
            mode=m_name,
            compound_depth_target=d_cap,
            auto_replenish_from_vault=rep,
        )
        tag = f"{res['mode']}{'_rep' if rep else ''}"
        print(
            f"{tag:<20} d={res['depth_cap']:<2} | "
            f"PnL={res['total_net_pnl']:>8.2f} | "
            f"Turn={res['total_turnover']:>9.2f} | "
            f"Margin={res['profitability_margin_pct']:>+6.2f}% | "
            f"ActW={res['active_windows_24h']:>2}/{res['windows_24h']:<2} | "
            f"Med24h={res['median_24h_pnl']:>7.2f} | "
            f"ActMed={res['active_median_24h_pnl']:>7.2f} | "
            f"MaxDD={res['max_dd_pct']:>5.2f}% | "
            f"P2Vault={res['p2_vault']:>7.2f} | "
            f"Starve={res['p2_starvation_rounds']:<5} | "
            f"MaxCh={res['max_chain_reached']:<2} | "
            f"ChDone={res['chains_completed_depth']:<2} | "
            f"Ov={res['target_overrides']} | "
            f"EqOK={res['double_entry_conserved']}"
        )


if __name__ == "__main__":
    _main()
