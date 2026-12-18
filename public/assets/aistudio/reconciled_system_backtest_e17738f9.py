#!/usr/bin/env python3
"""
reconciled_system_backtest.py — Config-aligned, zero-lookahead replay harness
built directly against `dual_panel_sniper.py` (`DualPanelSniperConfig` and
`DualPanelExecutionEngine`).

Key alignment fixes over earlier audit scripts:
1. Targets the REAL `DualPanelSniperConfig` P1 attributes in `dual_panel_sniper.py`:
     - `m_base`     (default 9; live screenshot M=14)
     - `p1_base_t`  (default 6; live screenshot T=4)
     - `p1_t_cap`   (default 5; set to `m_base` / `None` to remove the 5-step cap!)
     - `p1_target_mult` (default 1.95)
     - `p1_vault_share` (default 0.50)
     - `p1_vault_equity_weight` (default 0.75)
     - `p1_post_stop_cooldown` (default 10)
     - `p1_integer_stakes` (default True)
2. Reads real engine state (`eng._p1_active`, `eng._p1_step`, `eng._p1_unit`,
   `eng._p1_spent`, `eng._p1_streak`, `eng._p1_pending_bet`, `eng.p1_bankroll`,
   `eng.p1_vault_kes`, `eng.p1_ceiling_stops`) instead of missing `st["p1_step"]`.
3. Does NOT cut an active Martingale chain mid-sequence on stop-loss thresholds;
   evaluates nominal stop-loss (`-8500.00 KES` default) only when P1 is idle
   (`not eng._p1_active`).
4. Prints exact per-window equity, ceiling-stop events with real `p1_step` depth,
   cold streak lengths below `p1_target_mult` and `2.00x`, and optional
   multi-depth comparison (`--compare-caps 5 9 10 14`).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import types
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple


def _ensure_fallback_modules() -> None:
    if "cockpit_config" not in sys.modules:
        cc = types.ModuleType("cockpit_config")
        cc._fallback_parse_simple_yaml = lambda _text: {}
        sys.modules["cockpit_config"] = cc


def _load_yaml_config(yaml_path: str) -> Dict[str, Any]:
    if not yaml_path or not os.path.exists(yaml_path):
        return {}
    try:
        import yaml  # type: ignore
        with open(yaml_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        with open(yaml_path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
        cc_mod = sys.modules.get("cockpit_config")
        if cc_mod and hasattr(cc_mod, "_fallback_parse_simple_yaml"):
            parsed = cc_mod._fallback_parse_simple_yaml(raw)
            if isinstance(parsed, dict):
                return parsed
        return {}


def _extract_ts(rec: Dict[str, Any], dps: Any) -> Optional[float]:
    raw = rec.get("ts_epoch")
    if raw is None:
        raw = rec.get("timestamp") or rec.get("round_end_time") or rec.get("round_start_time")
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if hasattr(dps, "_parse_timestamp"):
        return dps._parse_timestamp(raw)
    return None


def _flatten_config(raw: Dict[str, Any]) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    if isinstance(raw.get("dual_panel_sniper"), dict):
        raw = raw["dual_panel_sniper"]
    for sec in ("bankroll", "p1_sniper", "p1", "p2_sniper", "dynamic_target_locker", "risk_24h"):
        val = raw.get(sec)
        if isinstance(val, dict):
            merged.update(val)
    for k, v in raw.items():
        if not isinstance(v, dict):
            merged[k] = v
    return merged


def build_aligned_config(
    dps: Any,
    yaml_cfg: Dict[str, Any],
    bankroll: float,
    m_base_override: Optional[int] = None,
    p1_base_t_override: Optional[int] = None,
    p1_t_cap_override: Optional[int] = None,
    p1_target_mult_override: Optional[float] = None,
    p1_post_stop_cooldown_override: Optional[int] = None,
    uncap_p1_to_m_base: bool = False,
) -> Tuple[Any, Dict[str, Any]]:
    flat = _flatten_config(yaml_cfg)
    cfg_fields = set(dps.DualPanelSniperConfig.__dataclass_fields__.keys())
    kwargs: Dict[str, Any] = {}
    applied_from_yaml: List[str] = []

    for k, v in flat.items():
        if k in cfg_fields and v is not None:
            kwargs[k] = v
            applied_from_yaml.append(k)

    # Always honor explicit CLI bankroll
    kwargs["initial_bankroll"] = float(bankroll)

    # Explicit aliases from cockpit/live configs if present
    alias_map = {
        "depth_m": "m_base",
        "m": "m_base",
        "target_t": "p1_base_t",
        "t": "p1_base_t",
        "t_cap": "p1_t_cap",
        "target_mult": "p1_target_mult",
    }
    for src_k, dst_k in alias_map.items():
        if src_k in flat and dst_k not in kwargs and flat[src_k] is not None:
            kwargs[dst_k] = flat[src_k]
            applied_from_yaml.append(f"{src_k}->{dst_k}")

    # Apply explicit CLI overrides
    if m_base_override is not None:
        kwargs["m_base"] = int(m_base_override)
    if p1_base_t_override is not None:
        kwargs["p1_base_t"] = int(p1_base_t_override)
    if uncap_p1_to_m_base:
        # Remove the 5-step cap so P1 uses the full m_base Martingale ladder
        kwargs["p1_t_cap"] = None
    elif p1_t_cap_override is not None:
        kwargs["p1_t_cap"] = int(p1_t_cap_override)
    if p1_target_mult_override is not None:
        kwargs["p1_target_mult"] = float(p1_target_mult_override)
    if p1_post_stop_cooldown_override is not None:
        kwargs["p1_post_stop_cooldown"] = int(p1_post_stop_cooldown_override)

    cfg = dps.DualPanelSniperConfig(**kwargs)
    meta = {
        "applied_from_yaml": sorted(applied_from_yaml),
        "effective_m_base": int(cfg.m_base),
        "effective_p1_base_t": int(cfg.p1_base_t),
        "effective_p1_t_cap": cfg.p1_t_cap,
        "effective_p1_eff_cap": int(cfg.p1_t_cap) if cfg.p1_t_cap is not None else int(cfg.m_base),
        "effective_p1_target_mult": float(cfg.p1_target_mult),
        "effective_p1_vault_share": float(cfg.p1_vault_share),
        "effective_p1_vault_equity_weight": float(cfg.p1_vault_equity_weight),
        "effective_p1_post_stop_cooldown": int(cfg.p1_post_stop_cooldown),
        "nominal_stop_loss_kes": float(flat.get("effective_stop_loss", flat.get("stop_loss", -8500.0))),
    }
    return cfg, meta


def run_aligned_replay(
    records: Sequence[Dict[str, Any]],
    dps: Any,
    cfg: Any,
    meta: Dict[str, Any],
    enable_p1: bool = True,
    enable_p2: bool = True,
) -> Dict[str, Any]:
    eng = dps.DualPanelExecutionEngine(cfg=cfg, enable_p1=enable_p1, enable_p2=enable_p2)

    stop_loss_mag = abs(float(meta.get("nominal_stop_loss_kes", -8500.0)))
    windows = dps.slice_24h_windows(records, window_sec=86400.0)
    win_by_round: List[int] = [1] * len(records)
    for w_idx, (s_i, e_i, _span_hr) in enumerate(windows, start=1):
        for r_i in range(s_i, e_i):
            win_by_round[r_i] = w_idx

    stop_events: List[Dict[str, Any]] = []
    settling_depth_counts: Counter[int] = Counter()
    max_step_seen = 0
    max_stake_seen = 0.0
    max_cold_streak_lt_target = 0
    max_cold_streak_lt_2 = 0
    cur_cold_lt_target = 0
    cur_cold_lt_2 = 0
    idle_stop_loss_breaches = 0
    chain_start_round: Optional[int] = None
    chain_spent_before_stop = 0.0
    prev_stop_round: Optional[int] = None
    prev_stop_ts: Optional[float] = None
    prev_stops_count = 0

    min_equity = eng.total_equity()
    max_equity = min_equity

    for idx, rec in enumerate(records):
        c = float(rec["crash_multiplier"])
        ts = _extract_ts(rec, dps)
        tb = rec.get("total_bets_placed", rec.get("bets", rec.get("total_bets")))
        pc = rec.get("player_count_peak", rec.get("player_count"))

        # Snapshot P1 state BEFORE step_round settles the round
        was_active = bool(eng._p1_active)
        step_before = int(eng._p1_step)
        spent_before = float(eng._p1_spent)

        dec, st = eng.step_round(
            c,
            ts_epoch=ts,
            total_bets=float(tb) if tb is not None else None,
            player_count=float(pc) if pc is not None else None,
        )

        s1 = float(dec.get("p1_stake", 0.0))
        if s1 > max_stake_seen:
            max_stake_seen = s1

        if (not was_active) and s1 > 0.0:
            chain_start_round = idx
        if s1 > 0.0:
            chain_spent_before_stop = spent_before + s1
            if (step_before + 1) > max_step_seen:
                max_step_seen = step_before + 1

        # Track pure cold streak counters
        cur_cold_lt_target = 0 if c >= float(cfg.p1_target_mult) else (cur_cold_lt_target + 1)
        cur_cold_lt_2 = 0 if c >= 2.0 else (cur_cold_lt_2 + 1)
        if cur_cold_lt_target > max_cold_streak_lt_target:
            max_cold_streak_lt_target = cur_cold_lt_target
        if cur_cold_lt_2 > max_cold_streak_lt_2:
            max_cold_streak_lt_2 = cur_cold_lt_2

        # Detect REAL P1 ceiling stop directly from engine counter `eng.p1_ceiling_stops`
        if eng.p1_ceiling_stops > prev_stops_count:
            prev_stops_count = eng.p1_ceiling_stops
            d_rounds = (idx - prev_stop_round) if prev_stop_round is not None else None
            d_sec = (
                round(ts - prev_stop_ts, 2)
                if (ts is not None and prev_stop_ts is not None)
                else None
            )
            depth_hit = step_before + 1
            settling_depth_counts[depth_hit] += 1
            stop_events.append({
                "stop_num": prev_stops_count,
                "window": win_by_round[idx],
                "stop_round": idx,
                "from_round": chain_start_round if chain_start_round is not None else max(0, idx - step_before),
                "depth_hit": depth_hit,
                "p1_eff_cap": int(eng._p1_eff_cap),
                "d_rounds": d_rounds,
                "d_sec": d_sec,
                "loss": round(-chain_spent_before_stop, 2),
                "stop_crash": c,
                "p1_bankroll_after": round(eng.p1_bankroll, 2),
                "p1_vault_after": round(eng.p1_vault_kes, 2),
                "TOT_after": round(eng.total_equity(), 2),
            })
            prev_stop_round = idx
            prev_stop_ts = ts
            chain_start_round = None
            chain_spent_before_stop = 0.0
        elif was_active and (not eng._p1_active) and s1 > 0.0:
            # Chain closed cleanly via win or solvency reset
            chain_start_round = None
            chain_spent_before_stop = 0.0

        eq_now = eng.total_equity()
        if eq_now < min_equity:
            min_equity = eq_now
        if eq_now > max_equity:
            max_equity = eq_now

        # Evaluate nominal stop-loss threshold ONLY when P1 Martingale is NOT active
        if (not eng._p1_active) and (eng.initial_bankroll - eq_now) >= stop_loss_mag:
            idle_stop_loss_breaches += 1

    eng_summary = eng.summary()
    return {
        "config_meta": meta,
        "engine_summary": eng_summary,
        "rounds_replayed": len(records),
        "windows_24h": len(windows),
        "max_step_seen": max_step_seen,
        "max_stake_seen": round(max_stake_seen, 2),
        "max_cold_streak_lt_target": max_cold_streak_lt_target,
        "max_cold_streak_lt_2": max_cold_streak_lt_2,
        "min_TOT": round(min_equity, 2),
        "max_TOT": round(max_equity, 2),
        "final_TOT": round(eng.total_equity(), 2),
        "idle_stop_loss_breaches": idle_stop_loss_breaches,
        "settling_depth_freq": dict(sorted(settling_depth_counts.items())),
        "total_ceiling_stop_loss": round(sum(e["loss"] for e in stop_events), 2),
        "worst_ceiling_stop_loss": round(min((e["loss"] for e in stop_events), default=0.0), 2),
        "stop_events": stop_events,
    }


def main() -> None:
    _ensure_fallback_modules()
    import dual_panel_sniper as dps

    parser = argparse.ArgumentParser(
        description="Reconciled backtest built directly against dual_panel_sniper.py (no mid-chain stop-loss cuts)"
    )
    parser.add_argument("--archive", type=str, default=os.path.join("round_data", "all_rounds.jsonl"))
    parser.add_argument("--config", type=str, default="config_enhanced.yaml")
    parser.add_argument("--bankroll", type=float, default=20388.0)
    parser.add_argument("--m-base", type=int, default=None, help="Override m_base (e.g., 9 or 14)")
    parser.add_argument("--p1-base-t", type=int, default=None, help="Override p1_base_t (e.g., 4 or 6)")
    parser.add_argument("--p1-t-cap", type=int, default=None, help="Override p1_t_cap (e.g., 5, 9, 10, 14)")
    parser.add_argument("--uncap-p1", action="store_true", help="Set p1_t_cap=None so P1 uses full m_base depth")
    parser.add_argument("--compare-caps", type=int, nargs="+", default=None, help="Compare multiple p1_t_cap values")
    parser.add_argument("--out-json", type=str, default="reconciled_system_backtest.json")
    args = parser.parse_args()

    yaml_cfg = _load_yaml_config(args.config)
    records = dps.load_round_records_from_path(args.archive)

    if args.compare_caps:
        rows: List[Dict[str, Any]] = []
        for cap_val in args.compare_caps:
            m_use = args.m_base if args.m_base is not None else max(9, int(cap_val))
            cfg, meta = build_aligned_config(
                dps=dps,
                yaml_cfg=yaml_cfg,
                bankroll=float(args.bankroll),
                m_base_override=m_use,
                p1_base_t_override=args.p1_base_t,
                p1_t_cap_override=int(cap_val),
                uncap_p1_to_m_base=False,
            )
            res = run_aligned_replay(records=records, dps=dps, cfg=cfg, meta=meta)
            es = res["engine_summary"]
            summary_row = {
                "m_base": meta["effective_m_base"],
                "p1_base_t": meta["effective_p1_base_t"],
                "p1_t_cap": meta["effective_p1_eff_cap"],
                "p1_ceiling_stops": es["p1_ceiling_stops"],
                "total_stop_loss": res["total_ceiling_stop_loss"],
                "worst_stop_loss": res["worst_ceiling_stop_loss"],
                "max_step_seen": res["max_step_seen"],
                "max_stake_seen": res["max_stake_seen"],
                "min_TOT": res["min_TOT"],
                "final_TOT": res["final_TOT"],
                "net_profit": es["net_profit"],
                "p1_pnl": es["p1_realized_pnl"],
                "p2_pnl": es["p2_realized_pnl"],
                "settling_depth_freq": res["settling_depth_freq"],
                "idle_stop_loss_breaches": res["idle_stop_loss_breaches"],
            }
            rows.append(summary_row)
            print(
                f"M={summary_row['m_base']:2d} T={summary_row['p1_base_t']:2d} cap={summary_row['p1_t_cap']:2d} | "
                f"stops={summary_row['p1_ceiling_stops']:3d} | stop_loss={summary_row['total_stop_loss']:10.2f} | "
                f"worst={summary_row['worst_stop_loss']:9.2f} | max_step={summary_row['max_step_seen']:2d} | "
                f"min_TOT={summary_row['min_TOT']:9.2f} | final_TOT={summary_row['final_TOT']:9.2f} | "
                f"net={summary_row['net_profit']:+9.2f} | sl_idle={summary_row['idle_stop_loss_breaches']}"
            )
        with open(args.out_json, "w", encoding="utf-8") as f:
            json.dump({"comparisons": rows}, f, indent=2)
    else:
        cfg, meta = build_aligned_config(
            dps=dps,
            yaml_cfg=yaml_cfg,
            bankroll=float(args.bankroll),
            m_base_override=args.m_base,
            p1_base_t_override=args.p1_base_t,
            p1_t_cap_override=args.p1_t_cap,
            uncap_p1_to_m_base=args.uncap_p1,
        )
        res = run_aligned_replay(records=records, dps=dps, cfg=cfg, meta=meta)
        es = res["engine_summary"]
        print(
            f"M={meta['effective_m_base']} T={meta['effective_p1_base_t']} cap={meta['effective_p1_eff_cap']} | "
            f"stops={es['p1_ceiling_stops']} | stop_loss={res['total_ceiling_stop_loss']:.2f} | "
            f"worst={res['worst_ceiling_stop_loss']:.2f} | max_step={res['max_step_seen']} | "
            f"min_TOT={res['min_TOT']:.2f} | final_TOT={res['final_TOT']:.2f} | "
            f"net={es['net_profit']:+.2f} | sl_idle={res['idle_stop_loss_breaches']}"
        )
        print("Settling depth freq:", res["settling_depth_freq"])
        print("Applied YAML fields:", meta["applied_from_yaml"])
        with open(args.out_json, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=2)


if __name__ == "__main__":
    main()
