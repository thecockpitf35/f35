from dataclasses import dataclass, field
from datetime import datetime
import json
import math
from pathlib import Path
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
    m_base: int = 10
    p1_t_cap: int = 6
    p1_vault_share: float = 0.50
    m_low_up: int = 5
    m_low_dn: int = 5
    t_cap_up: int = 1
    t_cap_dn: int = 2
    p2_compound_depth_target: int = 10
    p2_reload_profit_share: float = 0.75
    p2_vault_lock_share: float = 0.25
    lock_after_compound_step: int = 5
    lock_profit_floor_pct: float = 0.50
    candidate_targets: Tuple[float, ...] = (1.5, 1.75, 2.0, 2.25, 2.5, 3.0)
    min_sample_n: int = 40
    min_ev_edge: float = 0.015
    gap_threshold_sec: float = 180.0
    max_24h_drawdown_pct: float = 0.25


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
            obj.get("timestamp") or obj.get("round_end_time") or obj.get("round_start_time")
        )
        bets = obj.get("total_bets_placed")
        peak = obj.get("player_count_peak")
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
    Falls back to 3,600-round blocks if timestamps are missing/non-monotonic.
    """
    n = len(records)
    if n == 0:
        return []
    ts_list = [r.timestamp for r in records]
    valid_ts = sum(1 for t in ts_list if t is not None)
    if valid_ts < max(10, int(0.8 * n)):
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
        while end_idx < n:
            t_cur = ts_list[end_idx]
            if t_cur is None:
                end_idx += 1
                continue
            if t_cur < t0:
                break
            if (t_cur - t0) >= window_sec:
                break
            end_idx += 1
        t_last = ts_list[end_idx - 1]
        span_hr = (
            ((t_last - t0) / 3600.0)
            if (t_last is not None and t_last >= t0)
            else 24.0
        )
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
    macd_line: Optional[float] = None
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
            ema12 = ema26 = macd_line = sig_line = None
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
    Empirical-Bayes target locker conditioned on (signal_key, traffic_tercile).
    Updates strictly after round `i` resolves.
    """

    def __init__(self, cfg: SniperBenchmarkConfig):
        self.cfg = cfg
        self.counts: Dict[Tuple[str, str, float], int] = {}
        self.hits: Dict[Tuple[str, str, float], float] = {}

    def select_target(
        self, signal_key: str, traffic_tercile: str
    ) -> Tuple[float, bool]:
        best_t = 2.0
        best_ev = (0.99 / 2.0) * 2.0 - 1.0
        overridden = False
        for t_cand in self.cfg.candidate_targets:
            key = (signal_key, traffic_tercile, float(t_cand))
            n_obs = self.counts.get(key, 0)
            prior_p = min(0.95, 0.99 / float(t_cand))
            prior_n = float(self.cfg.min_sample_n)
            post_p = ((self.hits.get(key, 0.0)) + prior_p * prior_n) / (
                n_obs + prior_n
            )
            ev = post_p * float(t_cand) - 1.0
            if n_obs >= self.cfg.min_sample_n and ev >= (
                best_ev + self.cfg.min_ev_edge
            ):
                best_ev = ev
                best_t = float(t_cand)
                overridden = best_t != 2.0
        return best_t, overridden

    def observe(
        self, signal_key: str, traffic_tercile: str, realized_mult: float
    ) -> None:
        if signal_key == "NONE":
            return
        for t_cand in self.cfg.candidate_targets:
            key = (signal_key, traffic_tercile, float(t_cand))
            self.counts[key] = self.counts.get(key, 0) + 1
            if realized_mult >= float(t_cand):
                self.hits[key] = self.hits.get(key, 0.0) + 1.0


def run_sniper_24h_benchmark(
    records: Sequence[RoundRecord],
    cfg: SniperBenchmarkConfig,
    mode: str = "combined_dynamic",
    compound_depth_target: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Evaluates P1 Base + P2 Sniper Reload Compounder across `records` and
    aggregates rolling/contiguous 24-hour performance.
    """
    depth_cap = (
        compound_depth_target
        if compound_depth_target is not None
        else cfg.p2_compound_depth_target
    )
    feats = _compute_causal_features(records, gap_sec=cfg.gap_threshold_sec)
    locker = CausalTargetLocker(cfg)

    p1_wager = cfg.initial_bankroll * cfg.p1_allocation_pct
    p1_vault = 0.0
    p2_wager = cfg.initial_bankroll * cfg.p2_allocation_pct
    p2_vault = 0.0

    p1_active = False
    p1_step = 0
    p1_unit = 0.0
    p1_bets = p1_wins = 0

    p2_state = "IDLE_SCANNING"
    p2_step = 0
    p2_stake = 0.0
    p2_target_locked = 2.0
    p2_signal_key = "NONE"
    p2_traffic = "UNKNOWN"
    p2_reload_chain_step = 0
    p2_chain_profit = 0.0
    p2_chain_floor_locked = False

    shots_armed = 0
    shots_fired = 0
    p2_wins = 0
    p2_stops = 0
    chains_completed_depth = 0
    max_chain_reached = 0
    target_overrides = 0
    equity_curve: List[float] = [cfg.initial_bankroll]

    for i, rec in enumerate(records):
        f = feats[i]
        crash = rec.crash

        if mode in ("p1_only", "combined_dynamic") and p1_wager > 0:
            if not p1_active and f["cold_streak"] >= 5:
                denom = float((2 ** cfg.m_base) - 1)
                u = max(1.0, math.floor(p1_wager / denom))
                if u <= p1_wager:
                    p1_active = True
                    p1_step = 0
                    p1_unit = float(u)
            if p1_active:
                stake1 = p1_unit * float(2 ** p1_step)
                if stake1 <= p1_wager + 1e-9:
                    p1_wager -= stake1
                    p1_bets += 1
                    if crash >= 2.0:
                        gross_p = stake1 * 1.0
                        vault_cut = gross_p * cfg.p1_vault_share
                        p1_wager += stake1 + (gross_p - vault_cut)
                        p1_vault += vault_cut
                        p1_wins += 1
                        p1_active = False
                        p1_step = 0
                    else:
                        p1_step += 1
                        if p1_step >= cfg.p1_t_cap:
                            p1_active = False
                            p1_step = 0
                else:
                    p1_active = False
                    p1_step = 0

        if mode != "p1_only" and p2_wager > 0:
            if p2_state in ("IDLE_SCANNING", "HIT_RELOADED", "STOP_RESET"):
                trig_up = f["ma_cross_macd_up"]
                trig_dn = f["ma_cross_macd_dn"]
                if trig_up or trig_dn:
                    p2_signal_key = "ma_cross_macd_up" if trig_up else "ma_cross_macd_dn"
                    p2_traffic = f["traffic_tercile"]
                    m_sel = cfg.m_low_up if trig_up else cfg.m_low_dn
                    denom2 = float((2 ** m_sel) - 1)
                    base_p1 = max(1.0, p2_wager / denom2)
                    if p2_state == "HIT_RELOADED" and p2_chain_profit > 0:
                        reinvest = p2_chain_profit * cfg.p2_reload_profit_share
                        p2_stake = min(p2_wager, max(base_p1, base_p1 + reinvest))
                    else:
                        p2_reload_chain_step = 0
                        p2_chain_profit = 0.0
                        p2_chain_floor_locked = False
                        p2_stake = min(p2_wager, base_p1)
                    if mode in ("p2_dynamic", "combined_dynamic"):
                        t_sel, did_ov = locker.select_target(p2_signal_key, p2_traffic)
                        p2_target_locked = t_sel
                        if did_ov:
                            target_overrides += 1
                    else:
                        p2_target_locked = 2.0
                    p2_step = 0
                    p2_state = "SIGNAL_ARMED"
                    shots_armed += 1

            if p2_state == "SIGNAL_ARMED":
                p2_state = "IN_SHOT"

            if p2_state == "IN_SHOT":
                t_cap_active = (
                    cfg.t_cap_up if p2_signal_key == "ma_cross_macd_up" else cfg.t_cap_dn
                )
                shot_stake = min(p2_wager, p2_stake * float(2 ** p2_step))
                if shot_stake >= 1.0 and shot_stake <= p2_wager + 1e-9:
                    p2_wager -= shot_stake
                    shots_fired += 1
                    if crash >= p2_target_locked:
                        net_win = shot_stake * (p2_target_locked - 1.0)
                        p2_wager += shot_stake + net_win
                        p2_wins += 1
                        p2_chain_profit += net_win
                        p2_reload_chain_step += 1
                        max_chain_reached = max(max_chain_reached, p2_reload_chain_step)

                        if (
                            p2_reload_chain_step >= cfg.lock_after_compound_step
                            and p2_chain_profit > 0
                        ):
                            lock_amt = min(
                                p2_wager,
                                max(0.0, p2_chain_profit * cfg.lock_profit_floor_pct),
                            )
                            p2_wager -= lock_amt
                            p2_vault += lock_amt
                            p2_chain_floor_locked = True

                        if p2_reload_chain_step >= depth_cap:
                            vault_sweep = min(
                                p2_wager,
                                max(0.0, p2_chain_profit * cfg.p2_vault_lock_share),
                            )
                            p2_wager -= vault_sweep
                            p2_vault += vault_sweep
                            chains_completed_depth += 1
                            p2_reload_chain_step = 0
                            p2_chain_profit = 0.0
                            p2_state = "IDLE_SCANNING"
                        else:
                            p2_state = "HIT_RELOADED"
                    else:
                        p2_step += 1
                        p2_chain_profit -= shot_stake
                        if p2_step >= t_cap_active:
                            p2_stops += 1
                            if p2_chain_floor_locked and p2_chain_profit > 0:
                                sweep = min(
                                    p2_wager, p2_chain_profit * cfg.lock_profit_floor_pct
                                )
                                p2_wager -= sweep
                                p2_vault += sweep
                            p2_reload_chain_step = 0
                            p2_chain_profit = 0.0
                            p2_step = 0
                            p2_state = "STOP_RESET"
                else:
                    p2_reload_chain_step = 0
                    p2_chain_profit = 0.0
                    p2_state = "IDLE_SCANNING"

        if f["ma_cross_macd_up"]:
            locker.observe("ma_cross_macd_up", f["traffic_tercile"], crash)
        if f["ma_cross_macd_dn"]:
            locker.observe("ma_cross_macd_dn", f["traffic_tercile"], crash)

        equity_curve.append(p1_wager + p1_vault + p2_wager + p2_vault)

    windows = slice_24h_windows(records)
    win_pnls: List[float] = []
    win_dds: List[float] = []
    for s_idx, e_idx, _hr in windows:
        sub_eq = equity_curve[s_idx : e_idx + 1]
        if len(sub_eq) < 2:
            continue
        win_pnls.append(sub_eq[-1] - sub_eq[0])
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

    total_eq = p1_wager + p1_vault + p2_wager + p2_vault
    total_net_pnl = total_eq - cfg.initial_bankroll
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
    p5_24h = (
        sorted_24h[max(0, int(0.05 * len(sorted_24h)))] if sorted_24h else 0.0
    )
    med_24h = statistics.median(sorted_24h) if sorted_24h else 0.0
    mean_24h = statistics.mean(sorted_24h) if sorted_24h else 0.0
    worst_24h = min(sorted_24h) if sorted_24h else 0.0

    return {
        "mode": mode,
        "depth_cap": depth_cap,
        "windows_24h": len(win_pnls),
        "total_net_pnl": round(total_net_pnl, 2),
        "p1_vault": round(p1_vault, 2),
        "p2_vault": round(p2_vault, 2),
        "max_dd_pct": round(max_dd_all * 100.0, 2),
        "max_24h_dd_pct": round(max(win_dds) if win_dds else 0.0, 2),
        "mean_24h_pnl": round(mean_24h, 2),
        "median_24h_pnl": round(med_24h, 2),
        "p5_24h_pnl": round(p5_24h, 2),
        "worst_24h_pnl": round(worst_24h, 2),
        "shots_armed": shots_armed,
        "p2_wins": p2_wins,
        "p2_stops": p2_stops,
        "max_chain_reached": max_chain_reached,
        "chains_completed_depth": chains_completed_depth,
        "target_overrides": target_overrides,
    }


if __name__ == "__main__":
    default_file = Path(r"round_data\all_rounds.jsonl")
    if default_file.exists():
        recs = load_round_records_from_path(str(default_file))
        with_ts = sum(1 for r in recs if r.timestamp is not None)
        with_bets = sum(1 for r in recs if r.total_bets is not None)
        cfg = SniperBenchmarkConfig(initial_bankroll=1000.0)
        print(
            f"Loaded {len(recs):,} records (timestamps={with_ts:,}, total_bets_placed={with_bets:,}) "
            f"| 24h windows: {len(slice_24h_windows(recs))}"
        )
        runs = [
            ("p1_only", 1),
            ("p2_fixed2x", 1),
            ("p2_fixed2x", 5),
            ("p2_fixed2x", 10),
            ("p2_dynamic", 10),
            ("combined_dynamic", 10),
        ]
        for m_name, d_cap in runs:
            res = run_sniper_24h_benchmark(
                recs, cfg, mode=m_name, compound_depth_target=d_cap
            )
            print(
                f"{res['mode']:<16} d={res['depth_cap']:<2} | "
                f"PnL={res['total_net_pnl']:>8.2f} | "
                f"Med24h={res['median_24h_pnl']:>7.2f} | "
                f"P5_24h={res['p5_24h_pnl']:>7.2f} | "
                f"MaxDD={res['max_dd_pct']:>6.2f}% | "
                f"P2Vault={res['p2_vault']:>7.2f} | "
                f"MaxChain={res['max_chain_reached']:<2} | "
                f"Ov={res['target_overrides']}"
            )
    else:
        print(f"File not found: {default_file.resolve()}")