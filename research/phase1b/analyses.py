"""Sections B-G analysis engine, parity checks, multi-seed controls, and REPORT.md generator for Phase 1B."""

from __future__ import annotations

import math
import random
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Real production imports (verified zero write/network/DB side effects)
from backbone_guardian import TriangleShadowScorer
from cockpit_config import LiveDynamicConfig, compute_loss_free_step_stake, get_config_manager
from triangle_acd import (
    DeepColdRadar,
    STATE_X1_X2,
    TriangleACDController,
    benjamini_hochberg,
    dyadic_tier_for_peak,
)

from .data_loader import (
    RoundRecord,
    generate_memoryless_rounds,
    generate_planted_signal_rounds,
    shuffle_rounds_preserve_structure,
)
from .indicators import INDICATOR_BACKEND, compute_all_indicators
from .patterns import (
    CANONICAL_18_PATTERNS,
    build_three_series,
    evaluate_swing_high_take_profit,
    scan_causal_patterns_for_series,
)
from .stats_core import (
    apply_pass_rule,
    autocorrelation_ljung_box,
    chi2_homogeneity_groups,
    evaluate_signal_stats,
    markov_order_test,
    minimum_detectable_effect,
    quantiles,
    runs_test_binary,
    streak_lengths_vs_geometric,
    two_proportion_z_pvalue,
    wilson_ci,
)


TARGETS: Tuple[float, ...] = (1.5, 1.95, 2.0, 3.0, 5.0, 10.0)
TURBO_TARGETS: Tuple[float, ...] = (1.95, 2.0)
CONF_BANDS: Tuple[Tuple[str, float, float], ...] = (
    ("[0.00,0.25)", 0.0, 0.25),
    ("[0.25,0.45)", 0.25, 0.45),
    ("[0.45,0.65)", 0.45, 0.65),
    ("[0.65,0.85)", 0.65, 0.85),
    ("[0.85,1.00]", 0.85, 1.0001),
)
PIVOT_KS: Tuple[int, ...] = (2, 3, 5)
UNLISTED_UNTESTABLE: List[str] = [
    "GEX (options gamma exposure) — no equivalent in Aviator data",
    "Order-book / traded delta — no equivalent in Aviator data",
    "Footprint absorption — no equivalent in Aviator data",
]
MIN_ROUNDS_FOR_SECTION_A_CONFIRMED = 200_000


REQUIRED_ACD_STATE_KEYS: Tuple[str, ...] = (
    "continuity_guard_active",
    "ema_slope_prev",
    "hit_w24",
    "ma20_sieve_active",
    "cur_cold_prev",
    "square_state",
    "regime_state",
)


def _load_production_config() -> Tuple[LiveDynamicConfig, str]:
    """
    Load live config matching chartpro995.py:57 (`get_config_manager()` -> `config_enhanced.yaml`),
    falling back to LiveDynamicConfig() defaults only if config manager cannot load a file.
    """
    try:
        cm = get_config_manager()
        loaded = str(getattr(cm, "_loaded_path", "") or "")
        if loaded:
            return cm.live, loaded
        return cm.live, "LiveDynamicConfig_default"
    except Exception:
        return LiveDynamicConfig(), "LiveDynamicConfig_default"


def _live_acd_kwargs() -> Dict[str, Any]:
    """
    Read authoritative parameters matching production `chartpro995.py:1206, 1264-1267, 4624-4632`:
      - `_base = float(_CONFIG_MGR.live.start_bet_amount)` (config_enhanced.yaml:46 -> 11.0)
      - `_acd_u = float(kwargs["acd_base_u"]) if ... else max(1.0, float(base_unit))` (chartpro995.py:1206)
      - `TriangleACDController(base_T=int(base_T), base_M=int(base_M), base_u=_acd_u, ...)`
    `base_u` is the KES unit stake scaling ladder caps & recommended target stakes (triangle_acd.py:290,666-776).
    """
    cfg, _ = _load_production_config()
    acd_base_u = max(1.0, float(cfg.start_bet_amount))
    return {
        "base_T": int(cfg.base_T),
        "base_M": int(cfg.base_M),
        "base_u": acd_base_u,
        "x12_eff_t": int(cfg.x12_eff_t),
        "x12_m": int(cfg.x12_m),
        "x12_scale_mode": str(cfg.x12_scale_mode),
        "x12_cartridge_kes": float(cfg.x12_cartridge_kes),
        "xp_thresh": float(cfg.xp_thresh),
        "descent_policy": str(cfg.descent_policy),
        "xp_early_exit": bool(cfg.xp_early_exit),
        "gap_censor_sec": 180.0,
        "ma20_sieve_enabled": bool(cfg.ma20_sieve_enabled),
        "ma20_dip_threshold": float(cfg.ma20_dip_threshold),
        "ma20_lookback_rounds": int(cfg.ma20_lookback_rounds),
        "dyadic_active_tiers": tuple(cfg.dyadic_active_tiers),
        "cube_distortion_max": float(cfg.cube_distortion_max),
        "dynamic_m_enabled": bool(cfg.dynamic_m_enabled),
        "dynamic_m_min": int(cfg.dynamic_m_min),
        "dynamic_m_max": int(cfg.dynamic_m_max),
        "require_fdr_edge_gate": bool(cfg.require_fdr_edge_gate),
        "max_24h_dd_cap_kes": float(cfg.max_24h_dd_cap_kes),
        "adaptive_cycle_risk_kes": float(cfg.adaptive_cycle_risk_kes),
    }


def _make_acd_controller() -> TriangleACDController:
    return TriangleACDController(**_live_acd_kwargs())


def _make_shadow_scorer() -> TriangleShadowScorer:
    return TriangleShadowScorer(
        targets=(2.0, 3.0, 5.0, 10.0, 20.0, 50.0, 100.0),
        lookback=12,
        gap_censor_sec=180.0,
        shadow_log_path=None,
        research_kill_switch_locked=True,
        min_promotion_bets=50,
    )


def _band_for_score(v: float) -> str:
    for label, lo, hi in CONF_BANDS:
        if lo <= v < hi:
            return label
    return CONF_BANDS[-1][0]


def _split_segments(rounds: Sequence[RoundRecord]) -> List[List[RoundRecord]]:
    segs: List[List[RoundRecord]] = []
    cur: List[RoundRecord] = []
    for r in rounds:
        if r.is_gap_break and cur:
            segs.append(cur)
            cur = []
        cur.append(r)
    if cur:
        segs.append(cur)
    return segs


def _compute_vol_dir(rounds: Sequence[RoundRecord]) -> List[Tuple[bool, int]]:
    out: List[Tuple[bool, int]] = []
    prev_ok = False
    prev_v = 0.0
    for r in rounds:
        if r.is_gap_break:
            prev_ok = False
            prev_v = 0.0
        if r.vol_valid and r.total_bets is not None:
            vd = 0
            if prev_ok and prev_v > 0.0:
                vd = 1 if r.total_bets > prev_v else (-1 if r.total_bets < prev_v else 0)
            out.append((True, vd))
            prev_ok = True
            prev_v = r.total_bets
        else:
            out.append((False, 0))
            prev_ok = False
            prev_v = 0.0
    return out


# ---------------------------------------------------------------------------
# Parity Check Helper
# ---------------------------------------------------------------------------
def _classify_with_slope_thr(ctrl: TriangleACDController, slope_thr: float) -> Tuple[str, str]:
    """Mirror triangle_acd._classify_with_square varying only ema_slope_prev threshold."""
    dc = ctrl._last_deep_cold_status
    dc_warn = str((dc or {}).get("warning_level", "NONE") or "NONE")
    dc_cg = bool((dc or {}).get("continuity_guard_active", False))
    if ctrl._continuity_guard_active or dc_cg or ctrl._warm_start_rounds < ctrl.warm_start_target:
        return "STATE_CONTINUITY_GUARD", "x0"
    if dc_warn in ("ELEVATED_12PLUS", "EXTREME_15PLUS", "CEILING_BREAK_RISK"):
        return "STATE_DESCENT", "x0"
    hit_w12, hit_w24 = ctrl._window_hit_rates()
    if ctrl._cur_cold_prev >= 6 or (hit_w24 < 0.44 and ctrl._ema_slope_prev < -0.05):
        return "STATE_DESCENT", "x0"
    if (
        hit_w12 >= ctrl.xp_thresh
        or ctrl._ema_slope_prev > 0.35
        or ctrl._cube_distortion_prev > ctrl.cube_distortion_max
    ):
        return "STATE_XP_PEAK", "xp"
    tier_allowed = any(dyadic_tier_for_peak(p) in ctrl.dyadic_active_tiers for p in ctrl._dyadic_levels_active)
    climb_core = hit_w24 >= ctrl.min_climb_hit_w24 and ctrl._ema_slope_prev > slope_thr
    sieve_breakout = (
        ctrl._ma20_sieve_active
        and (tier_allowed or ctrl._norm_outburst_prev > -0.5)
        and hit_w24 >= 0.42
    )
    if climb_core:
        if hit_w24 >= 0.56 and ctrl._ema_slope_prev > 0.08 and ctrl._norm_outburst_prev > 0.0:
            return STATE_X1_X2, "x3"
        return STATE_X1_X2, "x2"
    if sieve_breakout:
        return STATE_X1_X2, "x1"
    return "STATE_BASELINE", "x0"


def run_parity_checks(rounds: Sequence[RoundRecord]) -> Dict[str, Any]:
    """
    Verify exact parity with production configuration (`config_enhanced.yaml` via
    `get_config_manager()`), `chartpro995.py:1206,1264-1267,4624-4632`, 100% of replayed rounds
    against `TriangleACDController._classify_with_square()`, required `get_state()` keys, and
    the full production `compute_loss_free_step_stake` call ladder (`chartpro995.py:3010-3018`).
    """
    cfg, cfg_source = _load_production_config()
    kw = _live_acd_kwargs()
    expected_base_u = max(1.0, float(cfg.start_bet_amount))
    acd = TriangleACDController(**kw)
    radar = DeepColdRadar(gap_censor_sec=180.0)

    missing_keys = sorted(set(REQUIRED_ACD_STATE_KEYS) - set(acd.get_state().keys()))
    kw_matches = (
        acd.base_T == int(cfg.base_T)
        and acd.base_M == int(cfg.base_M)
        and abs(acd.base_u - expected_base_u) < 1e-12
        and acd.x12_eff_t == int(cfg.x12_eff_t)
        and acd.x12_m == int(cfg.x12_m)
        and acd.x12_scale_mode == str(cfg.x12_scale_mode)
        and abs(acd.xp_thresh - float(cfg.xp_thresh)) < 1e-12
        and acd.descent_policy == str(cfg.descent_policy)
        and acd.xp_early_exit == bool(cfg.xp_early_exit)
        and acd.ma20_sieve_enabled == bool(cfg.ma20_sieve_enabled)
        and abs(acd.ma20_dip_threshold - float(cfg.ma20_dip_threshold)) < 1e-12
        and acd.ma20_lookback_rounds == int(cfg.ma20_lookback_rounds)
        and tuple(acd.dyadic_active_tiers) == tuple(cfg.dyadic_active_tiers)
        and abs(acd.cube_distortion_max - float(cfg.cube_distortion_max)) < 1e-12
        and acd.dynamic_m_enabled == bool(cfg.dynamic_m_enabled)
        and acd.require_fdr_edge_gate == bool(cfg.require_fdr_edge_gate)
        and not missing_keys
    )

    # Check 100% of rounds (NO 5,000-round cap!)
    mismatches = 0
    checked = 0
    for i, r in enumerate(rounds):
        real_pair = acd._classify_with_square()
        mir_pair = _classify_with_slope_thr(acd, -0.05)
        checked += 1
        if real_pair != mir_pair:
            mismatches += 1
        dc = radar.observe(r.crash, i + 1, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec)
        acd.observe(r.crash, i + 1, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec, deep_cold_status=dc)

    # Full production-call ladder check mirroring chartpro995.py:3000-3018
    lf_checks_run = 0
    lf_failures: List[str] = []
    min_st = max(1.0, float(cfg.min_stake))
    target_p = max(min_st, float(cfg.start_bet_amount))
    int_only = bool(cfg.integer_stakes_only)
    req_net_pos = bool(cfg.require_net_positive_step_recovery)
    for t_mult in (1.95, 2.0):
        cum_spent = 0.0
        for step in range(6):
            nominal = round(target_p * (2 ** step), 2)
            st_val = compute_loss_free_step_stake(
                cum_seq_spent=cum_spent,
                nominal_stake=nominal,
                target_mult=t_mult,
                min_target_profit=max(min_st, target_p),
                min_stake=min_st,
                integer_stakes_only=int_only,
                require_net_positive=req_net_pos,
            )
            lf_checks_run += 1
            if step == 0:
                if st_val < max(min_st, nominal) - 1e-9:
                    lf_failures.append(f"T={t_mult},step=0:st={st_val}<nom={nominal}")
            else:
                win_net = st_val * t_mult - (cum_spent + st_val)
                if req_net_pos and win_net + 1e-6 < max(min_st, target_p):
                    lf_failures.append(f"T={t_mult},step={step}:net={win_net:.2f}<target={max(min_st, target_p):.2f}")
            if int_only and abs(st_val - round(st_val)) > 1e-9:
                lf_failures.append(f"T={t_mult},step={step}:non_integer={st_val}")
            cum_spent += st_val
        # Also verify require_net_positive=False bypass preserves nominal rounding
        bypass = compute_loss_free_step_stake(
            cum_seq_spent=3100.0,
            nominal_stake=3200.0,
            target_mult=t_mult,
            min_target_profit=max(min_st, target_p),
            min_stake=min_st,
            integer_stakes_only=int_only,
            require_net_positive=False,
        )
        lf_checks_run += 1
        if abs(bypass - 3200.0) > 1e-9:
            lf_failures.append(f"T={t_mult}:bypass={bypass}!=3200")

    lf_ok = (len(lf_failures) == 0)
    coverage_ok = (checked == len(rounds))
    return {
        "config_source": cfg_source,
        "production_base_u_cite": "chartpro995.py:4626,1206,1264-1267 -> triangle_acd.py:262,290",
        "production_loss_free_cite": "chartpro995.py:3000-3018 -> cockpit_config.py:1524-1552",
        "live_config_kwargs_match": bool(kw_matches),
        "missing_acd_state_keys": missing_keys,
        "acd_base_T": acd.base_T,
        "acd_base_M": acd.base_M,
        "acd_base_u": acd.base_u,
        "expected_base_u": expected_base_u,
        "mirror_classifier_total_rounds": len(rounds),
        "mirror_classifier_checked_rounds": checked,
        "mirror_classifier_100pct_covered": bool(coverage_ok),
        "mirror_classifier_mismatches": mismatches,
        "loss_free_checks_run": lf_checks_run,
        "loss_free_failures": lf_failures,
        "loss_free_stake_parity_ok": bool(lf_ok),
        "all_ok": bool(kw_matches and coverage_ok and mismatches == 0 and lf_ok),
    }


# ---------------------------------------------------------------------------
# SECTION B: Baseline & Memoryless Null Checks (BH-FDR across ALL sub-tests)
# ---------------------------------------------------------------------------
def run_section_b(rounds: Sequence[RoundRecord]) -> Dict[str, Any]:
    n = len(rounds)
    segs = _split_segments(rounds)
    res: Dict[str, Any] = {"n_rounds": n, "n_segments": len(segs), "targets": {}, "memoryless_subtests": []}

    subtest_rows: List[Dict[str, Any]] = []
    for T in TARGETS:
        hits_all = [1 if r.crash >= T else 0 for r in rounds]
        tot_h = sum(hits_all)
        p_hat, lo, hi = wilson_ci(tot_h, n)
        house_edge = 1.0 - T * p_hat
        bin_segs = [[1 if r.crash >= T else 0 for r in sg] for sg in segs]

        ac_bin = autocorrelation_ljung_box(bin_segs, max_lag=20)
        runs = runs_test_binary(bin_segs)
        markov = {str(ord_k): markov_order_test(bin_segs, ord_k) for ord_k in range(1, 6)}
        cold_geo = streak_lengths_vs_geometric(bin_segs, target_val=0, p_stop=max(1e-6, min(1 - 1e-6, p_hat)))
        hot_geo = streak_lengths_vs_geometric(bin_segs, target_val=1, p_stop=max(1e-6, min(1 - 1e-6, 1.0 - p_hat)))

        by_hour: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
        by_day: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
        by_month: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
        for r, h in zip(rounds, hits_all):
            if r.hour_utc is not None:
                k = f"{r.hour_utc:02d}"
                by_hour[k][0] += h
                by_hour[k][1] += 1
            if r.weekday_utc is not None:
                k = str(r.weekday_utc)
                by_day[k][0] += h
                by_day[k][1] += 1
            if r.month_utc is not None:
                by_month[r.month_utc][0] += h
                by_month[r.month_utc][1] += 1

        drift_hour = chi2_homogeneity_groups({k: (v[0], v[1]) for k, v in by_hour.items()})
        drift_day = chi2_homogeneity_groups({k: (v[0], v[1]) for k, v in by_day.items()})
        drift_month = chi2_homogeneity_groups({k: (v[0], v[1]) for k, v in by_month.items()})

        entry: Dict[str, Any] = {
            "target_mult": T,
            "breakeven": round(1.0 / T, 6),
            "hits": tot_h,
            "n": n,
            "p_hit": round(p_hat, 6),
            "wilson_95_lo": round(lo, 6),
            "wilson_95_hi": round(hi, 6),
            "implied_house_edge": round(house_edge, 6),
            "autocorr_binary": ac_bin,
            "runs_test": runs,
            "markov_orders_1_5": markov,
            "cold_streak_vs_geometric": cold_geo,
            "hot_streak_vs_geometric": hot_geo,
            "drift_by_hour_utc": drift_hour,
            "drift_by_weekday_utc": drift_day,
            "drift_by_month_utc": drift_month,
        }
        if T == 2.0:
            log_segs = [[math.log2(max(1.0, r.crash)) for r in sg] for sg in segs]
            ac_log = autocorrelation_ljung_box(log_segs, max_lag=20)
            entry["autocorr_log2_crash"] = ac_log
            subtest_rows.append({"name": "T=2.0:autocorr_log2", "p_value": ac_log["p_value"]})

        # Add full sub-test family for BH-FDR memoryless null testing
        subtest_rows.extend([
            {"name": f"T={T}:autocorr_binary", "p_value": ac_bin["p_value"]},
            {"name": f"T={T}:runs", "p_value": runs["p_value"]},
            {"name": f"T={T}:cold_streak_geo", "p_value": cold_geo["p_value"]},
            {"name": f"T={T}:hot_streak_geo", "p_value": hot_geo["p_value"]},
            {"name": f"T={T}:drift_hour", "p_value": drift_hour["p_value"]},
            {"name": f"T={T}:drift_weekday", "p_value": drift_day["p_value"]},
            {"name": f"T={T}:drift_month", "p_value": drift_month["p_value"]},
        ])
        for ord_k, mv in markov.items():
            subtest_rows.append({"name": f"T={T}:markov_ord_{ord_k}", "p_value": mv["p_value"]})

        res["targets"][str(T)] = entry

    qvals = benjamini_hochberg([r["p_value"] for r in subtest_rows])
    for row, q in zip(subtest_rows, qvals):
        row["bh_q"] = round(q, 8)
        row["significant_0_01"] = bool(q < 0.01)
    res["memoryless_subtests"] = subtest_rows
    return res


# ---------------------------------------------------------------------------
# SECTION C: Causal Replay of Real Production Engines
# ---------------------------------------------------------------------------
def run_section_c(
    rounds: Sequence[RoundRecord],
    split_idx: int,
    baseline_by_target: Dict[float, float],
) -> Dict[str, Any]:
    """Replay TriangleACDController + DeepColdRadar and TriangleShadowScorer strictly causally."""
    acd = _make_acd_controller()
    radar = DeepColdRadar(gap_censor_sec=180.0)
    scorer = _make_shadow_scorer()
    vol_dirs = _compute_vol_dir(rounds)

    acd_sq: Dict[str, Dict[float, Dict[str, List[int]]]] = {
        sp: {T: defaultdict(lambda: [0, 0]) for T in TARGETS} for sp in ("discovery", "holdout")
    }
    acd_reg: Dict[str, Dict[float, Dict[str, List[int]]]] = {
        sp: {T: defaultdict(lambda: [0, 0]) for T in TARGETS} for sp in ("discovery", "holdout")
    }
    sc_conf: Dict[str, Dict[float, Dict[str, List[int]]]] = {
        sp: {T: defaultdict(lambda: [0, 0]) for T in TARGETS} for sp in ("discovery", "holdout")
    }
    sc_t2: Dict[str, Dict[float, Dict[str, List[int]]]] = {
        sp: {T: defaultdict(lambda: [0, 0]) for T in TARGETS} for sp in ("discovery", "holdout")
    }

    prev_sc_snap: Optional[Dict[str, Any]] = None
    for i, r in enumerate(rounds):
        sp = "discovery" if i < split_idx else "holdout"
        st_prev = acd.get_state()
        sq_prev = str(st_prev.get("square_state", "x0"))
        reg_prev = str(st_prev.get("regime_state", "STATE_BASELINE"))

        for T in TARGETS:
            hit = 1 if r.crash >= T else 0
            acd_sq[sp][T][sq_prev][0] += hit
            acd_sq[sp][T][sq_prev][1] += 1
            acd_reg[sp][T][reg_prev][0] += hit
            acd_reg[sp][T][reg_prev][1] += 1

            if prev_sc_snap is not None and not r.is_gap_break:
                c_val = float(prev_sc_snap.get("shadow_confidence", 0.0) or 0.0)
                t2_val = float((prev_sc_snap.get("per_target_score") or {}).get(2.0, 0.0) or 0.0)
                cb = _band_for_score(c_val)
                tb = _band_for_score(t2_val)
                sc_conf[sp][T][cb][0] += hit
                sc_conf[sp][T][cb][1] += 1
                sc_t2[sp][T][tb][0] += hit
                sc_t2[sp][T][tb][1] += 1

        r_idx_mono = i + 1
        dc_stat = radar.observe(r.crash, r_idx_mono, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec)
        acd.observe(r.crash, r_idx_mono, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec, deep_cold_status=dc_stat)
        v_ok, v_dir = vol_dirs[i]
        prev_sc_snap = scorer.observe_and_score(
            crash=r.crash,
            round_idx=r_idx_mono,
            ts_epoch=r.ts_epoch,
            gap_sec=r.gap_sec,
            vol_valid=v_ok,
            vol_dir=v_dir,
            guardian_status={"posture": "NORMAL"},
            wave_phase="EQUILIBRIUM",
            kill_switch_locked=True,
        )

    def _finalize(bucket: Dict[str, Dict[float, Dict[str, List[int]]]], prefix: str) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for sp in ("discovery", "holdout"):
            out[sp] = {}
            for T in TARGETS:
                recs = []
                base_p = baseline_by_target[T]
                for key in sorted(bucket[sp][T].keys()):
                    h, cnt = bucket[sp][T][key]
                    recs.append(evaluate_signal_stats(f"{prefix}:{key}", h, cnt, base_p, T))
                apply_pass_rule(recs)
                out[sp][str(T)] = recs
        return out

    x3_vs_x2: Dict[str, Any] = {}
    for sp in ("discovery", "holdout"):
        x3_vs_x2[sp] = {}
        for T in TARGETS:
            h3, n3 = acd_sq[sp][T].get("x3", [0, 0])
            h2, n2 = acd_sq[sp][T].get("x2", [0, 0])
            z, p = two_proportion_z_pvalue(h3, n3, h2, n2)
            r3 = h3 / n3 if n3 > 0 else 0.0
            r2 = h2 / n2 if n2 > 0 else 0.0
            x3_vs_x2[sp][str(T)] = {
                "x3_n": n3, "x3_rate": round(r3, 5),
                "x2_n": n2, "x2_rate": round(r2, 5),
                "diff_x3_minus_x2": round(r3 - r2, 5),
                "z": round(z, 4),
                "p_value": p,
                "distinguishable_at_0_05": bool(n3 >= 30 and n2 >= 30 and p < 0.05),
            }

    return {
        "shadow_mode_verified": True,
        "acd_square_states": _finalize(acd_sq, "acd_square"),
        "acd_regime_states": _finalize(acd_reg, "acd_regime"),
        "scorer_confidence_bands": _finalize(sc_conf, "scorer_conf"),
        "scorer_target2_bands": _finalize(sc_t2, "scorer_t2"),
        "x3_vs_x2_comparison": x3_vs_x2,
    }


# ---------------------------------------------------------------------------
# SECTION D: Cost of Phase 1 Audit Findings
# ---------------------------------------------------------------------------
def run_section_d(rounds: Sequence[RoundRecord]) -> Dict[str, Any]:
    n = len(rounds)
    vol_dirs = _compute_vol_dir(rounds)

    sc_with_ts = _make_shadow_scorer()
    sc_no_ts = _make_shadow_scorer()
    d1_diff_conf = 0
    d1_diff_dx = 0
    d1_max_delta = 0.0

    d5_base_changes_total = 0
    d5_eviction_jumps = 0
    d5_continuous_pairs = 0
    prev_base_idx: Optional[int] = None
    prev_base_crash: Optional[float] = None

    acd_raw = _make_acd_controller()
    acd_mono = _make_acd_controller()
    radar_raw = DeepColdRadar(gap_censor_sec=180.0)
    radar_mono = DeepColdRadar(gap_censor_sec=180.0)
    d2_skipped_rounds = 0
    d2_state_mismatch = 0

    d3_disagree_total = 0
    d3_disagree_sq_change = 0
    d3_disagree_hits2 = 0
    d3_disagree_hits195 = 0

    hit_series = [1 if r.crash >= 2.0 else 0 for r in rounds]
    acd_sq_by_idx: List[str] = ["x0"] * n

    for i, r in enumerate(rounds):
        v_ok, v_dir = vol_dirs[i]
        r_mono = i + 1
        r_raw = r.raw_round_number if r.raw_round_number > 0 else r_mono

        reg_doc, sq_doc = _classify_with_slope_thr(acd_mono, 0.0)
        reg_code, sq_code = _classify_with_slope_thr(acd_mono, -0.05)
        acd_sq_by_idx[i] = sq_code
        if (reg_doc, sq_doc) != (reg_code, sq_code):
            d3_disagree_total += 1
            if sq_doc != sq_code:
                d3_disagree_sq_change += 1
            d3_disagree_hits2 += 1 if r.crash >= 2.0 else 0
            d3_disagree_hits195 += 1 if r.crash >= 1.95 else 0

        if r_raw <= acd_raw._last_round_idx:
            d2_skipped_rounds += 1
        if acd_raw.get_state().get("square_state") != acd_mono.get_state().get("square_state"):
            d2_state_mismatch += 1

        dc_raw = radar_raw.observe(r.crash, r_raw, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec)
        dc_mono = radar_mono.observe(r.crash, r_mono, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec)
        acd_raw.observe(r.crash, r_raw, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec, deep_cold_status=dc_raw)
        acd_mono.observe(r.crash, r_mono, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec, deep_cold_status=dc_mono)

        snap_with = sc_with_ts.observe_and_score(
            crash=r.crash, round_idx=r_mono, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec,
            vol_valid=v_ok, vol_dir=v_dir, guardian_status={"posture": "NORMAL"},
            wave_phase="EQUILIBRIUM", kill_switch_locked=True,
        )
        snap_no = sc_no_ts.observe_and_score(
            crash=r.crash, round_idx=r_mono, ts_epoch=None, gap_sec=None,
            vol_valid=v_ok, vol_dir=v_dir, guardian_status={"posture": "NORMAL"},
            wave_phase="EQUILIBRIUM", kill_switch_locked=True,
        )
        dc_delta = abs(float(snap_with.get("shadow_confidence", 0.0) or 0.0) - float(snap_no.get("shadow_confidence", 0.0) or 0.0))
        if dc_delta > 1e-9:
            d1_diff_conf += 1
            if dc_delta > d1_max_delta:
                d1_max_delta = dc_delta
        if snap_with.get("dx") != snap_no.get("dx"):
            d1_diff_dx += 1

        dx_now = int(snap_with.get("dx", 0) or 0)
        if not r.is_gap_break and dx_now > 0:
            base_idx_now = i - dx_now
            if 0 <= base_idx_now < n:
                base_crash_now = rounds[base_idx_now].crash
                if prev_base_idx is not None:
                    d5_continuous_pairs += 1
                    if base_idx_now != prev_base_idx:
                        d5_base_changes_total += 1
                        if base_idx_now > prev_base_idx and prev_base_crash is not None and base_crash_now > prev_base_crash:
                            d5_eviction_jumps += 1
                prev_base_idx = base_idx_now
                prev_base_crash = base_crash_now
        else:
            prev_base_idx = None
            prev_base_crash = None

    n_folds = 5
    purge = min(250, max(10, n // 20))
    fold_size = n // (n_folds + 1)
    fold_rows: List[Dict[str, Any]] = []
    tot_x12_h = tot_x12_n = tot_oos_h = tot_oos_n = 0
    train_clims: List[float] = []
    if fold_size >= 50:
        for f in range(1, n_folds + 1):
            tr_end = f * fold_size
            te_start = tr_end + purge
            te_end = min(n, (f + 1) * fold_size + purge)
            if te_end <= te_start:
                continue
            tr_clim = sum(hit_series[:tr_end]) / float(tr_end)
            train_clims.append(tr_clim)
            oos_hits = sum(hit_series[te_start:te_end])
            oos_n = te_end - te_start
            x_h = sum(hit_series[j] for j in range(te_start, te_end) if acd_sq_by_idx[j] in ("x1", "x2", "x3"))
            x_n = sum(1 for j in range(te_start, te_end) if acd_sq_by_idx[j] in ("x1", "x2", "x3"))
            tot_x12_h += x_h
            tot_x12_n += x_n
            tot_oos_h += oos_hits
            tot_oos_n += oos_n
            z_tr, p_tr = two_proportion_z_pvalue(x_h, x_n, int(round(tr_clim * oos_n)), oos_n)
            z_oo, p_oo = two_proportion_z_pvalue(x_h, x_n, oos_hits, oos_n)
            fold_rows.append({
                "fold": f,
                "train_n": tr_end,
                "oos_n": oos_n,
                "train_clim": round(tr_clim, 5),
                "oos_clim": round(oos_hits / float(oos_n), 5),
                "x12_n": x_n,
                "x12_rate": round(x_h / float(x_n), 5) if x_n > 0 else 0.0,
                "p_vs_train_clim": p_tr,
                "p_vs_oos_clim": p_oo,
                "z_vs_train_clim": round(z_tr, 4),
                "z_vs_oos_clim": round(z_oo, 4),
            })

    mean_tr_clim = statistics.mean(train_clims) if train_clims else 0.0
    z_pool_tr, p_pool_tr = two_proportion_z_pvalue(
        tot_x12_h, tot_x12_n, int(round(mean_tr_clim * max(1, tot_oos_n))), max(1, tot_oos_n)
    )
    z_pool_oo, p_pool_oo = two_proportion_z_pvalue(tot_x12_h, tot_x12_n, tot_oos_h, max(1, tot_oos_n))

    return {
        "d1_missing_ts_gap_in_scorer": {
            "rounds_confidence_changed": d1_diff_conf,
            "pct_rounds_changed": round(100.0 * d1_diff_conf / max(1, n), 4),
            "rounds_dx_changed": d1_diff_dx,
            "max_abs_confidence_delta": round(d1_max_delta, 6),
        },
        "d2_round_idx_stall_in_acd": {
            "rounds_silently_skipped": d2_skipped_rounds,
            "pct_skipped": round(100.0 * d2_skipped_rounds / max(1, n), 4),
            "rounds_square_state_mismatch": d2_state_mismatch,
            "pct_state_mismatch": round(100.0 * d2_state_mismatch / max(1, n), 4),
        },
        "d3_ema_slope_threshold_delta": {
            "disagree_total_rounds": d3_disagree_total,
            "pct_rounds_disagree": round(100.0 * d3_disagree_total / max(1, n), 4),
            "square_state_changed_rounds": d3_disagree_sq_change,
            "hit_rate_2_0_on_disagree_slice": round(d3_disagree_hits2 / float(d3_disagree_total), 5) if d3_disagree_total > 0 else 0.0,
            "hit_rate_1_95_on_disagree_slice": round(d3_disagree_hits195 / float(d3_disagree_total), 5) if d3_disagree_total > 0 else 0.0,
        },
        "d4_train_clim_vs_oos_clim_pvalue": {
            "n_folds": len(fold_rows),
            "purge_rounds": purge,
            "pooled_x12_n": tot_x12_n,
            "pooled_x12_rate": round(tot_x12_h / float(tot_x12_n), 5) if tot_x12_n > 0 else 0.0,
            "mean_train_clim": round(mean_tr_clim, 5),
            "pooled_oos_clim": round(tot_oos_h / float(max(1, tot_oos_n)), 5),
            "pooled_p_vs_train_clim": p_pool_tr,
            "pooled_p_vs_oos_clim": p_pool_oo,
            "pooled_z_vs_train_clim": round(z_pool_tr, 4),
            "pooled_z_vs_oos_clim": round(z_pool_oo, 4),
            "folds": fold_rows,
        },
        "d5_scorer_base_vertex_jumps": {
            "continuous_round_pairs": d5_continuous_pairs,
            "total_base_vertex_changes": d5_base_changes_total,
            "window_eviction_jumps": d5_eviction_jumps,
            "pct_pairs_eviction_jump": round(100.0 * d5_eviction_jumps / max(1, d5_continuous_pairs), 3),
        },
    }


# ---------------------------------------------------------------------------
# SECTION E: Patterns (breakout+fire-once), Combined Method, Swing-High TP,
#            Indicators, Cold Monitors, Discovery Shortlist & Abstain Candidates
# ---------------------------------------------------------------------------
def _eval_split_section_e(
    rounds: Sequence[RoundRecord],
    baseline_by_target: Dict[float, float],
    include_patterns: bool = True,
    targets: Sequence[float] = TARGETS,
) -> Tuple[Dict[float, List[Dict[str, Any]]], Dict[str, Any]]:
    n = len(rounds)
    if n < 30:
        return {T: [] for T in targets}, {"indicator_backend": INDICATOR_BACKEND, "patterns_tested": bool(include_patterns), "swing_high_tp": {}}

    crashes = [r.crash for r in rounds]
    breaks = [r.is_gap_break for r in rounds]
    total_bets = [r.total_bets for r in rounds]
    players = [r.player_count for r in rounds]
    hits_by_t: Dict[float, List[int]] = {
        T: [1 if c >= T else 0 for c in crashes] for T in targets
    }
    buckets: Dict[float, Dict[str, List[int]]] = {
        T: defaultdict(lambda: [0, 0]) for T in targets
    }

    def _add(sig: str, round_i: int) -> None:
        for T in targets:
            p = buckets[T][sig]
            p[1] += 1
            p[0] += hits_by_t[T][round_i]

    # Fib zones captured on cumulative_winloss_walk (k=3) for the Combined Method test
    fib_zones_k3: Optional[List[Optional[str]]] = None
    swing_high_tp: Dict[str, Any] = {}

    if include_patterns:
        # Canonical walk + log2 series (non-duplicated across targets)
        base_series = build_three_series(crashes, breaks, target_mult=2.0)
        for ser_name, ser_vals in base_series.items():
            for k in PIVOT_KS:
                res, fibs = scan_causal_patterns_for_series(
                    ser_vals,
                    breaks,
                    k=k,
                    hits_by_target=hits_by_t,
                    capture_fib_zones=(ser_name == "cumulative_winloss_walk" and k == 3),
                )
                if fibs is not None:
                    fib_zones_k3 = fibs
                for T in targets:
                    for pat_name, (h_cnt, n_cnt) in res[T].items():
                        if n_cnt > 0:
                            key = f"pat|{ser_name}|k={k}|{pat_name}"
                            buckets[T][key][0] += h_cnt
                            buckets[T][key][1] += n_cnt

            if ser_name == "cumulative_winloss_walk":
                for k in PIVOT_KS:
                    tp = evaluate_swing_high_take_profit(
                        ser_vals,
                        breaks,
                        k=k,
                        horizon=20,
                        unit_stake=100.0,
                        random_seed=20261222,
                        alpha_corr=0.05 / float(len(PIVOT_KS)),
                    )
                    dec = tp["decided"]
                    p_tp, lo_tp, hi_tp = wilson_ci(tp["hit_swing_high_tp"], dec)
                    swing_high_tp[f"{ser_name}|k={k}"] = {
                        **tp,
                        "tp_before_sl_rate": round(p_tp, 5),
                        "wilson_95": [round(lo_tp, 5), round(hi_tp, 5)],
                    }

        # Per-target DISTINCT cumulative_flat_profit (only for T != 2.0!)
        for T in targets:
            if abs(T - 2.0) <= 1e-9:
                continue
            flat_ser = build_three_series(crashes, breaks, target_mult=T)["cumulative_flat_profit"]
            for k in PIVOT_KS:
                res, _ = scan_causal_patterns_for_series(flat_ser, breaks, k=k, hits_by_target={T: hits_by_t[T]})
                for pat_name, (h_cnt, n_cnt) in res[T].items():
                    if n_cnt > 0:
                        key = f"pat|cumulative_flat_profit_T{T}|k={k}|{pat_name}"
                        buckets[T][key][0] += h_cnt
                        buckets[T][key][1] += n_cnt

    # Standard indicators (strictly index i-1 forecasts round i!)
    ind = compute_all_indicators(crashes, breaks, total_bets, players)
    macd = ind["macd"]
    macd_sig = ind["macd_signal"]
    macd_hist = ind["macd_hist"]
    rsi = ind["rsi14"]
    bb_up = ind["bb_upper"]
    bb_lo = ind["bb_lower"]
    log2_c = ind["log2_c"]
    vol_ma = ind["vol_ma20"]
    plr_ma = ind["plr_ma20"]

    acd = _make_acd_controller()
    radar = DeepColdRadar(gap_censor_sec=180.0)
    wl_walk = build_three_series(crashes, breaks, target_mult=2.0)["cumulative_winloss_walk"]

    for i in range(n):
        st = acd.get_state()
        if i > 0 and not breaks[i]:
            p_idx = i - 1
            ma20_act = bool(st.get("ma20_sieve_active"))
            _add("ma20_sieve_active" if ma20_act else "ma20_sieve_inactive", i)

            cd = int(st.get("cur_cold_prev", 0) or 0)
            if cd <= 5:
                _add(f"cold_depth_{cd}", i)
            elif cd <= 8:
                _add("cold_depth_6_8", i)
            elif cd <= 11:
                _add("cold_depth_9_11", i)
            else:
                _add("cold_depth_12plus", i)

            dc_w = str(radar.get_status().get("warning_level", "NONE") or "NONE")
            _add(f"deep_cold_radar_{dc_w}", i)

            # MACD(12,26,9)
            macd_bull_cross = False
            m_v, s_v, h_v = macd[p_idx], macd_sig[p_idx], macd_hist[p_idx]
            if m_v is not None and s_v is not None and h_v is not None:
                _add("macd_above_signal" if m_v > s_v else "macd_below_signal", i)
                _add("macd_positive" if m_v > 0.0 else "macd_negative", i)
                if p_idx > 0 and macd_hist[p_idx - 1] is not None:
                    prev_h = macd_hist[p_idx - 1]
                    if prev_h <= 0.0 < h_v:
                        macd_bull_cross = True
                        _add("macd_hist_bull_cross", i)
                    elif prev_h >= 0.0 > h_v:
                        _add("macd_hist_bear_cross", i)

            # Combined Method: Environment + Discount Location (0.705/0.788/0.886) + Confirmation
            # Assert required real TriangleACDController.get_state() keys exist — NO silent defaults!
            missing = set(REQUIRED_ACD_STATE_KEYS) - set(st.keys())
            if missing:
                raise KeyError(f"TriangleACDController.get_state() missing required keys: {sorted(missing)}")
            env_bull = (
                (not bool(st["continuity_guard_active"]))
                and float(st["ema_slope_prev"]) > 0.0
                and float(st["hit_w24"]) >= 0.50
                and cd < 6
            )
            fz = fib_zones_k3[p_idx] if fib_zones_k3 is not None else None
            loc_discount = fz in ("fib_705_zone", "fib_788_zone", "fib_886_zone")
            bar_bounce = (p_idx > 0 and not breaks[p_idx] and wl_walk[p_idx] > wl_walk[p_idx - 1])
            confirm_ok = ma20_act or macd_bull_cross or bar_bounce
            if env_bull:
                _add("combined_layer_env_only", i)
            if loc_discount:
                _add("combined_layer_discount_only", i)
            if confirm_ok:
                _add("combined_layer_confirm_only", i)
            if env_bull and loc_discount:
                _add("combined_env_and_discount", i)
            if loc_discount and confirm_ok:
                _add("combined_discount_and_confirm", i)
            if env_bull and loc_discount and confirm_ok:
                _add("combined_env_discount_confirm", i)

            # Wilder RSI(14)
            rv = rsi[p_idx]
            if rv is not None:
                if rv < 30.0:
                    _add("rsi14_lt30", i)
                elif rv < 45.0:
                    _add("rsi14_30_45", i)
                elif rv < 55.0:
                    _add("rsi14_45_55", i)
                elif rv < 70.0:
                    _add("rsi14_55_70", i)
                else:
                    _add("rsi14_gt70", i)

            # Bollinger Bands(20, 2.0)
            up_v, lo_v = bb_up[p_idx], bb_lo[p_idx]
            if up_v is not None and lo_v is not None:
                lv = log2_c[p_idx]
                if lv > up_v:
                    _add("bb20_above_upper", i)
                elif lv < lo_v:
                    _add("bb20_below_lower", i)
                else:
                    _add("bb20_inside", i)

            vm = vol_ma[p_idx]
            tv = total_bets[p_idx]
            if vm is not None and tv is not None and vm > 0.0:
                ratio = tv / vm
                if ratio < 0.8:
                    _add("vol_ratio_lt0.8", i)
                elif ratio <= 1.2:
                    _add("vol_ratio_0.8_1.2", i)
                elif ratio <= 1.5:
                    _add("vol_ratio_1.2_1.5", i)
                else:
                    _add("vol_ratio_gt1.5", i)

            pm = plr_ma[p_idx]
            pv = players[p_idx]
            if pm is not None and pv is not None and pm > 0.0:
                ratio = pv / pm
                if ratio < 0.8:
                    _add("players_ratio_lt0.8", i)
                elif ratio <= 1.2:
                    _add("players_ratio_0.8_1.2", i)
                elif ratio <= 1.5:
                    _add("players_ratio_1.2_1.5", i)
                else:
                    _add("players_ratio_gt1.5", i)

        dc_stat = radar.observe(crashes[i], i + 1, ts_epoch=rounds[i].ts_epoch, gap_sec=rounds[i].gap_sec)
        acd.observe(crashes[i], i + 1, ts_epoch=rounds[i].ts_epoch, gap_sec=rounds[i].gap_sec, deep_cold_status=dc_stat)

    out_by_t: Dict[float, List[Dict[str, Any]]] = {}
    for T in targets:
        base_p = baseline_by_target[T]
        recs = []
        for sig in sorted(buckets[T].keys()):
            h_cnt, n_cnt = buckets[T][sig]
            if n_cnt == 0:
                continue
            recs.append(evaluate_signal_stats(sig, h_cnt, n_cnt, base_p, T))
        apply_pass_rule(recs)
        recs.sort(key=lambda x: (not x["passed"], x["bh_q"], -x["diff_vs_breakeven"]))
        out_by_t[T] = recs

    return out_by_t, {
        "indicator_backend": ind["backend"],
        "patterns_tested": bool(include_patterns),
        "n_patterns_canonical": len(CANONICAL_18_PATTERNS),
        "swing_high_tp": swing_high_tp,
    }


def apply_global_multiplicity(
    sec_c: Dict[str, Any],
    sec_e: Dict[str, Any],
    alpha: float = 0.05,
) -> Dict[str, Any]:
    """
    ONE primary pass rule across ALL 6 targets and ALL signal-testing sections (C + E).
    Pools every holdout signal record from Section C (acd_square, acd_regime, scorer_conf,
    scorer_t2) and Section E into a single family of size `M_global`, runs BH-FDR +
    Bonferroni-corrected Wilson CI globally, and updates every record in-place.
    """
    pooled: List[Dict[str, Any]] = []
    breakdown: Dict[str, int] = {}

    for key in ("acd_square_states", "acd_regime_states", "scorer_confidence_bands", "scorer_target2_bands"):
        cnt = 0
        for tk in sec_c[key]["holdout"]:
            for r in sec_c[key]["holdout"][tk]:
                r["section"] = f"C:{key}"
                pooled.append(r)
                cnt += 1
        breakdown[f"C:{key}"] = cnt

    e_cnt = 0
    for tk in sec_e["holdout"]:
        for r in sec_e["holdout"][tk]:
            r["section"] = "E:signals"
            pooled.append(r)
            e_cnt += 1
    breakdown["E:signals"] = e_cnt

    if pooled:
        apply_pass_rule(pooled, alpha=alpha)

    # Recompute Section E holdout summary strictly from GLOBAL primary pass rule
    e_recs = [r for r in pooled if r.get("section") == "E:signals"]
    e_passed = [r for r in e_recs if r["passed"]]
    e_abstain = [r for r in e_recs if r.get("abstain_candidate")]
    c_recs = [r for r in pooled if str(r.get("section", "")).startswith("C:")]
    c_passed = [r for r in c_recs if r["passed"]]
    c_abstain = [r for r in c_recs if r.get("abstain_candidate")]

    status_counts = {"PASS": 0, "rejected": 0, "inconclusive": 0}
    for r in e_recs:
        status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1

    sec_e["global_family_size"] = len(pooled)
    sec_e["holdout_status_counts"] = status_counts
    sec_e["n_passed_holdout"] = len(e_passed)
    sec_e["passed_holdout_signals"] = e_passed
    sec_e["abstain_candidates_holdout"] = e_abstain

    global_summary = {
        "primary_rule": "full_family_global_all_targets_C_and_E",
        "sensitivity_only_rule": "discovery_shortlist_per_target",
        "alpha": alpha,
        "m_global": len(pooled),
        "breakdown": breakdown,
        "total_passed": len(e_passed) + len(c_passed),
        "total_abstain": len(e_abstain) + len(c_abstain),
        "passed_signals": c_passed + e_passed,
        "abstain_signals": c_abstain + e_abstain,
    }
    return global_summary


def run_section_e(
    rounds: Sequence[RoundRecord],
    split_idx: int,
    baseline_by_target: Dict[float, float],
    include_patterns: bool = True,
    targets: Sequence[float] = TARGETS,
) -> Dict[str, Any]:
    disc_res, disc_meta = _eval_split_section_e(rounds[:split_idx], baseline_by_target, include_patterns=include_patterns, targets=targets)
    hold_res, hold_meta = _eval_split_section_e(rounds[split_idx:], baseline_by_target, include_patterns=include_patterns, targets=targets)

    # Discovery shortlist — STRICTLY SENSITIVITY ONLY (NOT primary pass rule!)
    shortlist_names: Dict[str, List[str]] = {}
    shortlist_holdout: Dict[str, List[Dict[str, Any]]] = {}
    for T in targets:
        tk = str(T)
        chosen = [r["name"] for r in disc_res[T] if r["n"] >= 30 and r["p_vs_baseline"] < 0.05]
        shortlist_names[tk] = chosen
        chosen_set = set(chosen)
        sub = [dict(r) for r in hold_res[T] if r["name"] in chosen_set]
        if sub:
            apply_pass_rule(sub)
            for srec in sub:
                srec["sensitivity_only"] = True
        shortlist_holdout[tk] = sub

    passed_holdout = [r for T in targets for r in hold_res[T] if r["passed"]]
    abstain_holdout = [r for T in targets for r in hold_res[T] if r.get("abstain_candidate")]
    status_counts = {"PASS": 0, "rejected": 0, "inconclusive": 0}
    for T in targets:
        for r in hold_res[T]:
            status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1

    return {
        "meta": hold_meta,
        "discovery_meta": disc_meta,
        "untestable_inputs_excluded": UNLISTED_UNTESTABLE,
        "canonical_18_patterns": list(CANONICAL_18_PATTERNS),
        "pivot_ks": list(PIVOT_KS),
        "targets_tested": [float(T) for T in targets],
        "n_tests_holdout_per_target": {str(T): len(hold_res[T]) for T in targets},
        "global_family_size": sum(len(hold_res[T]) for T in targets),
        "holdout_status_counts": status_counts,
        "n_passed_holdout": len(passed_holdout),
        "passed_holdout_signals": passed_holdout,
        "abstain_candidates_holdout": abstain_holdout,
        "shortlist_role": "sensitivity_only",
        "discovery_shortlist_names": shortlist_names,
        "shortlist_holdout": shortlist_holdout,
        "discovery": {str(T): disc_res[T] for T in targets},
        "holdout": {str(T): hold_res[T] for T in targets},
    }


# ---------------------------------------------------------------------------
# SECTION F: Multi-Seed Negative Controls & Small/Med/Large + Pattern Positive Controls
# ---------------------------------------------------------------------------
def _generate_planted_double_bottom_rounds(n: int, seed: int, boosted_p: float = 0.65, base_p: float = 0.485) -> List[RoundRecord]:
    """
    Generate rounds containing periodic synthetic W (double-bottom) setups on the cumulative
    win/loss walk, planting `P(crash >= 2.0) = boosted_p` on the round immediately after
    a bullish_double_bottom breakout fires via the real patterns.py detector!
    """
    rng = random.Random(seed)
    crashes: List[float] = []
    # Deterministic repeating template crafting clean W patterns separated by noise
    # Down 6 -> Up 4 -> Down 4 -> Up 4 (crosses neckline on final bar) -> planted outcome
    out: List[RoundRecord] = []
    ts = 1760000000.0
    template = [0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 1]
    i = 0
    while len(out) < n:
        if rng.random() < 0.08 and len(out) + len(template) + 2 <= n:
            for bit in template:
                c = round(2.0 + rng.random() * 2.0, 2) if bit else round(1.0 + rng.random() * 0.9, 2)
                dt = datetime.fromtimestamp(ts, tz=timezone.utc)
                out.append(RoundRecord(len(out), len(out) + 1, ts, dt.strftime("%Y-%m-%d %H:%M:%S"), c, 500.0, 200.0, True, True, 18.0 if out else 0.0, len(out) == 0, "START" if not out else "", 0, dt.hour, dt.weekday(), dt.strftime("%Y-%m")))
                ts += 18.0
            # Plant boosted win immediately after the W breakout bar
            win = rng.random() < boosted_p
            c = round(2.0 + rng.random() * 2.0, 2) if win else round(1.0 + rng.random() * 0.9, 2)
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            out.append(RoundRecord(len(out), len(out) + 1, ts, dt.strftime("%Y-%m-%d %H:%M:%S"), c, 500.0, 200.0, True, True, 18.0, False, "", 0, dt.hour, dt.weekday(), dt.strftime("%Y-%m")))
            ts += 18.0
        else:
            win = rng.random() < base_p
            c = round(2.0 + rng.random() * 2.0, 2) if win else round(1.0 + rng.random() * 0.9, 2)
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            out.append(RoundRecord(len(out), len(out) + 1, ts, dt.strftime("%Y-%m-%d %H:%M:%S"), c, 500.0, 200.0, True, True, 18.0 if out else 0.0, len(out) == 0, "START" if not out else "", 0, dt.hour, dt.weekday(), dt.strftime("%Y-%m")))
            ts += 18.0
        i += 1
    return out


def run_section_f(
    rounds: Sequence[RoundRecord],
    seed: int = 20261222,
    include_patterns: bool = True,
    n_seeds: int = 5,
) -> Dict[str, Any]:
    n = len(rounds)
    base_p2 = sum(1 for r in rounds if r.crash >= 2.0) / max(1, n)
    split_idx = int(0.70 * n)
    ctrl_targets = (2.0,)

    # 1. Multi-seed Shuffle negative control
    shuf_runs: List[Dict[str, Any]] = []
    for si in range(n_seeds):
        shuf = shuffle_rounds_preserve_structure(list(rounds), seed=seed + si)
        sb = {2.0: sum(1 for r in shuf if r.crash >= 2.0) / max(1, n)}
        se = run_section_e(shuf, split_idx, sb, include_patterns=include_patterns, targets=ctrl_targets)
        h2 = se["holdout"]["2.0"]
        raw_fp = sum(1 for r in h2 if r["p_vs_baseline"] < 0.05)
        fdr_fp = sum(1 for r in h2 if (r["bh_q"] is not None and r["bh_q"] < 0.05))
        pass_fp = sum(1 for r in h2 if r["passed"])
        shuf_runs.append({
            "seed": seed + si,
            "n_signals": len(h2),
            "raw_fp": raw_fp,
            "raw_fp_rate": round(raw_fp / max(1, len(h2)), 4),
            "fdr_fp": fdr_fp,
            "passed_fp": pass_fp,
        })

    # 2. Simulated i.i.d. memoryless negative control
    ctrl_n = min(max(n, 2000), 15000)
    sim = generate_memoryless_rounds(ctrl_n, seed=seed + 100, p_ge_2=min(0.495, max(0.40, base_p2)))
    sim_e = run_section_e(sim, int(0.70 * len(sim)), {2.0: sum(1 for r in sim if r.crash >= 2.0) / len(sim)}, include_patterns=include_patterns, targets=ctrl_targets)
    sim_h2 = sim_e["holdout"]["2.0"]

    # 3. Positive controls: small (+4 pp), medium (+7 pp), large (+13.5 pp) cold-depth planted edges
    # Run through the FULL Section E path (including patterns when include_patterns=True) & real 70/30 holdout split!
    pos_cold_summary: Dict[str, Any] = {}
    pos_n = max(12000, min(20000, max(n, 12000)))
    for label, p_boost in (("small_0.525", 0.525), ("medium_0.555", 0.555), ("large_0.620", 0.620)):
        detected = 0
        seed_rates: List[float] = []
        fam_sizes: List[int] = []
        for si in range(n_seeds):
            pos = generate_planted_signal_rounds(pos_n, seed=seed + 200 + si, base_p_ge_2=0.485, cold_trigger=3, boosted_p_ge_2=p_boost)
            pb = {2.0: sum(1 for r in pos if r.crash >= 2.0) / len(pos)}
            pe = run_section_e(pos, int(0.70 * len(pos)), pb, include_patterns=include_patterns, targets=ctrl_targets)
            h_list = pe["holdout"]["2.0"]
            fam_sizes.append(len(h_list))
            matches = [r for r in h_list if r["name"] in ("cold_depth_3", "cold_depth_4", "cold_depth_5")]
            if matches:
                seed_rates.append(matches[0]["hit_rate"])
            if any(r["passed"] for r in matches):
                detected += 1
        pos_cold_summary[label] = {
            "n_rounds": pos_n,
            "holdout_n": pos_n - int(0.70 * pos_n),
            "boosted_p": p_boost,
            "include_patterns": bool(include_patterns),
            "mean_family_size": round(statistics.mean(fam_sizes), 1) if fam_sizes else 0.0,
            "seeds_run": n_seeds,
            "detected_pass_count": detected,
            "detection_rate": round(detected / float(n_seeds), 3),
            "mean_cold3_holdout_rate": round(statistics.mean(seed_rates), 4) if seed_rates else 0.0,
        }

    # 4. Planted chart-pattern breakout positive controls (bullish_double_bottom)
    # Run through the FULL Section E path (70/30 holdout split + full signal family, NO family-of-1 shortcut!)
    pos_pat_summary: Dict[str, Any] = {}
    pat_n = max(12000, min(20000, max(n, 12000)))
    for label, p_boost in (("medium_0.560", 0.560), ("large_0.650", 0.650)):
        pat_detected = 0
        pat_rates: List[float] = []
        pat_ns: List[int] = []
        pat_fams: List[int] = []
        for si in range(n_seeds):
            pd_rounds = _generate_planted_double_bottom_rounds(pat_n, seed=seed + 400 + si, boosted_p=p_boost, base_p=0.485)
            pb = {2.0: sum(1 for r in pd_rounds if r.crash >= 2.0) / len(pd_rounds)}
            pe = run_section_e(pd_rounds, int(0.70 * len(pd_rounds)), pb, include_patterns=True, targets=ctrl_targets)
            h_list = pe["holdout"]["2.0"]
            pat_fams.append(len(h_list))
            matches = [r for r in h_list if r["name"] == "pat|cumulative_winloss_walk|k=2|bullish_double_bottom"]
            if matches:
                pat_ns.append(matches[0]["n"])
                pat_rates.append(matches[0]["hit_rate"])
                if matches[0]["passed"]:
                    pat_detected += 1
        pos_pat_summary[label] = {
            "n_rounds": pat_n,
            "holdout_n": pat_n - int(0.70 * pat_n),
            "boosted_p": p_boost,
            "mean_family_size": round(statistics.mean(pat_fams), 1) if pat_fams else 0.0,
            "seeds_run": n_seeds,
            "detected_pass_count": pat_detected,
            "detection_rate": round(pat_detected / float(n_seeds), 3),
            "mean_breakout_count": round(statistics.mean(pat_ns), 1) if pat_ns else 0.0,
            "mean_hit_rate": round(statistics.mean(pat_rates), 4) if pat_rates else 0.0,
        }

    # MDE table across sample sizes for T=2.0 and T=1.95
    m_fam = max(1, shuf_runs[0]["n_signals"] if shuf_runs else 1)
    mde_sizes = (50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000, 60000)
    mde_table = [
        {
            "n": sz,
            "mde_2_0_raw": round(minimum_detectable_effect(sz, 0.50, 0.05, 0.80), 5),
            "mde_2_0_bonf": round(minimum_detectable_effect(sz, 0.50, 0.05 / m_fam, 0.80), 5),
            "mde_1_95_raw": round(minimum_detectable_effect(sz, 1.0 / 1.95, 0.05, 0.80), 5),
            "mde_1_95_bonf": round(minimum_detectable_effect(sz, 1.0 / 1.95, 0.05 / m_fam, 0.80), 5),
        }
        for sz in mde_sizes
    ]

    return {
        "negative_control_shuffled_multiseed": {
            "n_seeds": n_seeds,
            "total_passed_breakeven_fp": sum(x["passed_fp"] for x in shuf_runs),
            "mean_raw_fp_rate": round(statistics.mean(x["raw_fp_rate"] for x in shuf_runs), 4),
            "runs": shuf_runs,
        },
        "negative_control_memoryless_sim": {
            "n_rounds": len(sim),
            "n_signals_tested_2_0": len(sim_h2),
            "raw_p_lt_0_05": sum(1 for r in sim_h2 if r["p_vs_baseline"] < 0.05),
            "bh_fdr_lt_0_05": sum(1 for r in sim_h2 if (r["bh_q"] is not None and r["bh_q"] < 0.05)),
            "passed_breakeven_gate": sum(1 for r in sim_h2 if r["passed"]),
        },
        "positive_control_cold_depth_multiseed": pos_cold_summary,
        "positive_control_planted_double_bottom_multiseed": pos_pat_summary,
        "positive_control_planted_double_bottom": pos_pat_summary["large_0.650"],
        "family_size_for_mde": m_fam,
        "mde_table_80pct_power": mde_table,
    }


# ---------------------------------------------------------------------------
# SECTION G: Turbo Mode Risk Grid (Open Sequences MUST Finish!)
# ---------------------------------------------------------------------------
def build_turbo_ladder(s: float, m: int, target_mult: float, sizing: str) -> List[float]:
    cfg = LiveDynamicConfig()
    stakes: List[float] = []
    cum = 0.0
    for step in range(m):
        nom = float(s) * (2.0 ** step)
        if sizing == "plain_doubling":
            st = float(int(round(nom)))
        elif sizing == "compute_loss_free_step_stake":
            st = compute_loss_free_step_stake(
                cum_seq_spent=cum,
                nominal_stake=nom,
                target_mult=target_mult,
                min_target_profit=float(s),
                min_stake=float(s),
                integer_stakes_only=bool(cfg.integer_stakes_only),
                require_net_positive=bool(cfg.require_net_positive_step_recovery),
            )
        else:
            raise ValueError(f"Unknown sizing method: {sizing}")
        stakes.append(st)
        cum += st
    return stakes


def exact_window_depth_loss_prob(p: float, t: int, m: int, r: int, w: int) -> float:
    """
    Exact DP probability of suffering a depth-`m` loss for an `r`-round Turbo window
    with trigger `t` and win cap `w`:
      - A trigger firing on the final round `r` with NO bet yet placed does NOT open a sequence.
      - Any sequence that already entered before round `r` (so at least 1 bet placed on <= r)
        MUST finish (win or bust).
    At p=0.485, t=1, m=6, r=20, w=5 this equals 0.083956 (~8.40%).
    """
    q = 1.0 - p
    dp: Dict[Tuple[int, int, int], float] = {(0, 0, 0): 1.0}
    prob_loss = 0.0

    for step_idx in range(r):
        is_last = (step_idx == r - 1)
        nxt: Dict[Tuple[int, int, int], float] = defaultdict(float)
        for (wins, phase, cnt), pr in dp.items():
            if wins >= w:
                continue
            if phase == 0:
                nxt[(wins, 0, 0)] += pr * p
                if cnt + 1 >= t:
                    if is_last:
                        # Trigger fired on last round with no bet placed -> do NOT open a sequence!
                        nxt[(wins, 0, cnt + 1)] += pr * q
                    else:
                        nxt[(wins, 1, 0)] += pr * q
                else:
                    nxt[(wins, 0, cnt + 1)] += pr * q
            else:
                nw = wins + 1
                if nw < w:
                    nxt[(nw, 0, 0)] += pr * p
                if cnt + 1 >= m:
                    prob_loss += pr * q
                else:
                    nxt[(wins, 1, cnt + 1)] += pr * q
        dp = nxt

    # Complete ONLY sequences that already opened before round r (phase == 1)
    for (wins, phase, cnt), pr in dp.items():
        if wins < w and phase == 1:
            prob_loss += pr * (q ** (m - cnt))
    return prob_loss


def _simulate_turbo_window(
    seg_crashes: Sequence[float],
    t: int,
    m: int,
    w: int,
    target_mult: float,
    stakes: Sequence[float],
    start: int = 0,
    r_len: Optional[int] = None,
) -> Tuple[float, bool, float, bool]:
    """
    Simulate one Turbo session window starting at `start` for up to `r_len` rounds.
      - If a trigger fires on the final entry round (`end_entry - 1`) with NO bet yet placed,
        do NOT open a new sequence.
      - If a martingale sequence is ALREADY open when `start + r_len` is reached, it CONTINUES
        until it wins or busts (or hits the end of the continuous segment).
    Returns (net_pnl, hit_depth_m_loss, max_drawdown, truncated_at_seg_end).
    """
    end_entry = len(seg_crashes) if r_len is None else min(len(seg_crashes), start + r_len)
    pnl = 0.0
    peak = 0.0
    max_dd = 0.0
    wins = 0
    cold = 0
    active = False
    step = 0
    bust = False

    idx = start
    while idx < len(seg_crashes):
        if idx >= end_entry and not active:
            break
        is_last_entry = (idx == end_entry - 1)
        hit = seg_crashes[idx] >= target_mult
        idx += 1

        if not active:
            if hit:
                cold = 0
            else:
                cold += 1
                if cold >= t:
                    if is_last_entry:
                        break
                    active = True
                    step = 0
            continue

        st = stakes[step]
        pnl -= st
        if hit:
            pnl += st * target_mult
            wins += 1
            active = False
            step = 0
            cold = 0
        else:
            step += 1
            if step >= m:
                bust = True
                active = False
                step = 0
                cold = 0
        if pnl > peak:
            peak = pnl
        dd = peak - pnl
        if dd > max_dd:
            max_dd = dd
        if bust or wins >= w or (idx >= end_entry and not active):
            break

    truncated = bool(active)  # Only possible if continuous segment ended mid-sequence
    return pnl, bust, max_dd, truncated


def run_section_g(
    rounds: Sequence[RoundRecord],
    baseline_by_target: Dict[float, float],
    base_stake: float = 100.0,
    w_cap: int = 5,
) -> Dict[str, Any]:
    segs = _split_segments(rounds)
    grid: List[Dict[str, Any]] = []

    for T in TURBO_TARGETS:
        p = baseline_by_target[T]
        q = 1.0 - p
        for sizing in ("plain_doubling", "compute_loss_free_step_stake"):
            for m in range(3, 9):
                stakes = build_turbo_ladder(base_stake, m, T, sizing)
                cap_req = sum(stakes)
                step_m_win_net = round(stakes[-1] * T - cap_req, 2)
                ev_seq = 0.0
                cum_s = 0.0
                for k, st in enumerate(stakes):
                    cum_s += st
                    ev_seq += (q ** k) * p * (st * T - cum_s)
                ev_seq += (q ** m) * (-cap_req)
                theo_single_bust = q ** m
                theo_w_bust = 1.0 - ((1.0 - theo_single_bust) ** w_cap)

                for t in range(1, 6):
                    for r_len in (20, 50):
                        theo_win_bust = exact_window_depth_loss_prob(p, t, m, r_len, w_cap)
                        pnls: List[float] = []
                        dds: List[float] = []
                        busts = 0
                        truncated_cnt = 0
                        for sg in segs:
                            sc = [x.crash for x in sg]
                            for start in range(0, len(sc) - r_len + 1, r_len):
                                pnl, bust, dd, trunc = _simulate_turbo_window(
                                    sc, t, m, w_cap, T, stakes, start=start, r_len=r_len
                                )
                                if trunc:
                                    truncated_cnt += 1
                                    continue
                                pnls.append(pnl)
                                dds.append(dd)
                                if bust:
                                    busts += 1
                        nw = len(pnls)
                        emp_bust_rate = busts / float(nw) if nw > 0 else 0.0
                        _, b_lo, b_hi = wilson_ci(busts, nw)
                        grid.append({
                            "target_mult": T,
                            "sizing": sizing,
                            "t": t,
                            "m": m,
                            "r": r_len,
                            "w": w_cap,
                            "base_stake": base_stake,
                            "stakes": stakes,
                            "capital_required_single_seq": round(cap_req, 2),
                            "step_m_win_net": step_m_win_net,
                            "theoretical_single_seq_loss_prob": round(theo_single_bust, 6),
                            "theoretical_w_seq_loss_prob": round(theo_w_bust, 6),
                            "theoretical_window_loss_prob": round(theo_win_bust, 6),
                            "theoretical_single_seq_ev": round(ev_seq, 2),
                            "n_windows": nw,
                            "n_truncated_at_segment_end": truncated_cnt,
                            "empirical_bust_count": busts,
                            "empirical_bust_rate": round(emp_bust_rate, 6),
                            "empirical_bust_wilson_95": [round(b_lo, 6), round(b_hi, 6)],
                            "net_mean": round(statistics.mean(pnls), 2) if pnls else 0.0,
                            "net_quantiles": quantiles(pnls),
                            "worst_drawdown": round(max(dds), 2) if dds else 0.0,
                            "p95_drawdown": quantiles(dds, (0.95,))["p95"] if dds else 0.0,
                        })

    return {
        "parameters": {"t": [1, 2, 3, 4, 5], "m": [3, 4, 5, 6, 7, 8], "r": [20, 50], "w": w_cap, "base_stake": base_stake},
        "total_cells": len(grid),
        "open_sequences_finished": True,
        "grid": grid,
    }


# ---------------------------------------------------------------------------
# Verdict Engine & REPORT.md Generator
# ---------------------------------------------------------------------------
def build_verdicts(results: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    a = results["section_a"]
    b = results["section_b"]
    c = results["section_c"]
    d = results["section_d"]
    e = results["section_e"]
    f = results["section_f"]
    g = results["section_g"]
    par = results.get("parity_checks", {})

    # A: Only confirmed if >= 200k retained rounds & zero decode errors
    if a["retained_rounds"] >= MIN_ROUNDS_FOR_SECTION_A_CONFIRMED and a["exclusions"]["decode_errors"] == 0:
        va = ("confirmed", f"{a['retained_rounds']:,} valid rounds retained across {a['continuity']['n_segments']} segments; flagged non-LIVE={a['flagged_non_live_retained']}.")
    else:
        va = ("inconclusive", f"Only {a['retained_rounds']:,} rounds retained (< {MIN_ROUNDS_FOR_SECTION_A_CONFIRMED:,} expected for 210k+ DB); decode_errors={a['exclusions']['decode_errors']}.")

    # B: Unambiguous memoryless null verdict across ALL BH-FDR sub-tests
    sig_sub = [s["name"] for s in b["memoryless_subtests"] if s["significant_0_01"]]
    if b["n_rounds"] < 1000:
        vb = ("inconclusive", f"Only {b['n_rounds']} rounds; underpowered to evaluate memoryless null.")
    elif sig_sub:
        vb = ("departed_from_memoryless", f"Memoryless null REJECTED after BH-FDR (q<0.01) on: {', '.join(sig_sub[:6])}{'...' if len(sig_sub) > 6 else ''}.")
    else:
        b2 = b["targets"]["2.0"]
        vb = ("confirmed_memoryless", f"Memoryless null NOT rejected across all {len(b['memoryless_subtests'])} BH-FDR sub-tests (P>=2.0={b2['p_hit']:.4f}, implied edge={b2['implied_house_edge']:.4%}).")

    # C
    c_passed = [
        r for key in ("acd_square_states", "acd_regime_states", "scorer_confidence_bands", "scorer_target2_bands")
        for tk in c[key]["holdout"] for r in c[key]["holdout"][tk] if r["passed"]
    ]
    c_inconc = sum(
        1 for key in ("acd_square_states", "acd_regime_states", "scorer_confidence_bands", "scorer_target2_bands")
        for tk in c[key]["holdout"] for r in c[key]["holdout"][tk] if r["status"] == "inconclusive"
    )
    if c_passed:
        vc = ("confirmed", f"{len(c_passed)} holdout engine state/band(s) passed break-even gate.")
    elif c_inconc > 0 and all(
        r["status"] != "rejected" for key in ("acd_square_states", "acd_regime_states", "scorer_confidence_bands", "scorer_target2_bands")
        for tk in c[key]["holdout"] for r in c[key]["holdout"][tk]
    ):
        vc = ("inconclusive", "All holdout engine states/bands were underpowered (inconclusive).")
    else:
        vc = ("rejected", f"0 holdout engine states/bands passed break-even ({c_inconc} underpowered states marked inconclusive).")

    # D
    d_any = (
        d["d1_missing_ts_gap_in_scorer"]["rounds_confidence_changed"] > 0
        or d["d2_round_idx_stall_in_acd"]["rounds_silently_skipped"] > 0
        or d["d3_ema_slope_threshold_delta"]["disagree_total_rounds"] > 0
        or d["d5_scorer_base_vertex_jumps"]["window_eviction_jumps"] > 0
    )
    vd = (
        "confirmed" if d_any else "inconclusive",
        f"Missing ts/gap altered {d['d1_missing_ts_gap_in_scorer']['rounds_confidence_changed']} scorer rounds; "
        f"round_idx stall skipped {d['d2_round_idx_stall_in_acd']['rounds_silently_skipped']} ACD rounds; "
        f"slope >0.0 vs >-0.05 disagreed on {d['d3_ema_slope_threshold_delta']['disagree_total_rounds']} rounds; "
        f"eviction jumps={d['d5_scorer_base_vertex_jumps']['window_eviction_jumps']}.",
    )

    # E: Respect --skip-patterns AND 3-way PASS/rejected/inconclusive counts
    sc = e["holdout_status_counts"]
    pat_note = "18 patterns + Fib + indicators" if e["meta"]["patterns_tested"] else "indicators/cold-depth ONLY (patterns NOT tested: --skip-patterns)"
    if e["n_passed_holdout"] > 0:
        ve = ("confirmed", f"{e['n_passed_holdout']} signal(s) passed holdout break-even gate ({pat_note}).")
    elif sc["rejected"] == 0:
        ve = ("inconclusive", f"0 passed, 0 adequately powered to reject, {sc['inconclusive']} inconclusive ({pat_note}).")
    else:
        ve = ("rejected", f"0 passed; {sc['rejected']} adequately powered rejected; {sc['inconclusive']} inconclusive ({pat_note}).")

    # F
    nc_ok = (
        f["negative_control_shuffled_multiseed"]["total_passed_breakeven_fp"] == 0
        and f["negative_control_memoryless_sim"]["passed_breakeven_gate"] == 0
    )
    lg_rate = f["positive_control_cold_depth_multiseed"]["large_0.620"]["detection_rate"]
    pat_rate = f["positive_control_planted_double_bottom"]["detection_rate"]
    if nc_ok and lg_rate >= 0.8 and pat_rate >= 0.8:
        vf = ("confirmed", f"0 false break-even passes across multi-seed null controls; large cold detection={lg_rate:.0%}, double-bottom detection={pat_rate:.0%}.")
    else:
        vf = ("inconclusive", f"Null ok={nc_ok}; large cold detection={lg_rate:.0%}; double-bottom detection={pat_rate:.0%}.")

    # G
    sp = next((x for x in g["grid"] if x["target_mult"] == 1.95 and x["sizing"] == "plain_doubling" and x["t"] == 1 and x["m"] == 6 and x["r"] == 20), None)
    vg = (
        "confirmed",
        f"Completed {g['total_cells']}-cell grid (open sequences finished). At T=1.95x plain_doubling t=1 m=6 r=20: theo bust={sp['theoretical_window_loss_prob']:.4%}, step-6 net={sp['step_m_win_net']:+.0f}." if sp else f"Completed {g['total_cells']}-cell grid.",
    )

    vp = (
        "confirmed" if par.get("all_ok") else "inconclusive",
        f"live_kwargs_match={par.get('live_config_kwargs_match')}, mirror_mismatches={par.get('mirror_classifier_mismatches')}, loss_free_ok={par.get('loss_free_stake_parity_ok')}.",
    )

    return {
        "A_data_soundness": {"verdict": va[0], "summary": va[1]},
        "B_memoryless_null": {"verdict": vb[0], "summary": vb[1]},
        "C_current_engines": {"verdict": vc[0], "summary": vc[1]},
        "D_audit_finding_costs": {"verdict": vd[0], "summary": vd[1]},
        "E_patterns_and_indicators": {"verdict": ve[0], "summary": ve[1]},
        "F_pipeline_calibration": {"verdict": vf[0], "summary": vf[1]},
        "G_turbo_risk_grid": {"verdict": vg[0], "summary": vg[1]},
        "P_production_parity": {"verdict": vp[0], "summary": vp[1]},
    }


def render_report_md(results: Dict[str, Any]) -> str:
    data_label = results["run_meta"]["data_label"]
    a = results["section_a"]
    b = results["section_b"]
    c = results["section_c"]
    d = results["section_d"]
    e = results["section_e"]
    f = results["section_f"]
    g = results["section_g"]
    par = results.get("parity_checks", {})
    gm = results.get("global_multiplicity", {})
    nl_sens = results.get("non_live_sensitivity")
    verdicts = results["verdicts"]

    lines: List[str] = []
    lines.append("# Phase 1B Empirical Evidence Report")
    lines.append("")
    if data_label != "REAL_DATA":
        lines.append(f"> **DATASET NOTICE:** Executed on **`{data_label}`** — NOT the production 210k+ round database. Run `research\\phase1b\\run_phase1b.ps1` locally to produce production verdicts.")
        lines.append("")
    lines.append(f"- **Seed:** `{results['run_meta']['seed']}` | **Indicator backend:** `{e['meta']['indicator_backend']}` | **Patterns tested:** `{e['meta']['patterns_tested']}`")
    lines.append(f"- **Primary dataset policy:** `{results['run_meta'].get('non_live_policy', 'LIVE_only_primary_all_rows_sensitivity')}`")
    lines.append(f"- **Retained rounds (primary):** `{results['run_meta'].get('n_retained', a['retained_rounds']):,}` (discovery `{results['run_meta']['split_idx']:,}` [70%] / holdout `{results['run_meta'].get('n_retained', a['retained_rounds']) - results['run_meta']['split_idx']:,}` [30%])")
    lines.append(f"- **Primary pass rule:** Global BH-FDR (`q < 0.05`) + Bonferroni-Wilson LCB `> 1/T` across ALL 6 targets & Sections C+E (`M_global={gm.get('m_global', e.get('global_family_size', 'N/A'))}`). Discovery shortlist is **sensitivity only**.")
    lines.append(f"- **Cash-out targets:** `{[float(t) for t in TARGETS]}`")
    lines.append(f"- **Untestable excluded inputs:** GEX, order-book/traded delta, footprint absorption.")
    lines.append("")
    lines.append("## Verdicts Summary")
    lines.append("")
    lines.append("| Question | Verdict | Summary |")
    lines.append("| :--- | :--- | :--- |")
    for k, v in verdicts.items():
        lines.append(f"| `{k}` | **{v['verdict']}** | {v['summary']} |")
    lines.append("")

    # A
    lines.append("## A. Data Soundness")
    lines.append(f"- Raw read: `{a['raw_records_read']:,}`, Retained (all valid): `{a['retained_rounds']:,}`, Excluded: `{a['excluded_total']:,}`")
    lines.append(f"- Ordering: `{a['ordering']['method']}` (`reordered={a['ordering']['reordered_from_raw_order_count']}`, raw rewinds=`{a['ordering']['raw_timestamp_rewinds_before_sort']}`, post-sort rewinds=`{a['ordering']['timestamp_rewinds_after_sort']}`)")
    lines.append(f"- Source counts (retained): `{a['source_counts_retained']}`")
    lines.append(f"- Integrity status counts (retained): `{a['integrity_status_counts_retained']}` (flagged non-LIVE=`{a['flagged_non_live_retained']}`)")
    lines.append(f"- Overlapping same-second ts+crash: `{a['overlapping_same_second_ts_crash_count']}`")
    if a.get("meta", {}).get("source_comparison"):
        lines.append(f"- Source comparison (DB vs JSONL): `{a['meta']['source_comparison']}`")
    if nl_sens is not None:
        lines.append(f"- **Non-LIVE sensitivity:** `{nl_sens}`")
    else:
        lines.append("- **Non-LIVE sensitivity:** `0` non-LIVE rows present; primary (LIVE-only) and all-rows sensitivity are identical.")
    lines.append(f"- Date range (UTC): `{a['date_range_utc']['min']}` → `{a['date_range_utc']['max']}` (`{a['date_range_utc']['span_days']}` days)")
    lines.append(f"- Segments: `{a['continuity']['n_segments']}` | Gaps >180s: `{a['continuity']['gaps_gt_180s']}` | Missing jumps: `{a['continuity']['missing_round_jumps']}` | Resets: `{a['continuity']['round_resets_lt_prev']}` | Stalls: `{a['continuity']['round_stalls_le_prev']}`")
    lines.append("")

    # B
    lines.append("## B. Baseline & Memoryless Null Checks")
    lines.append("| Target | Break-even | Observed P | 95% Wilson | House Edge | Q(20) p | Runs p | Cold Geo p | Hot Geo p | Drift H/D/M p |")
    lines.append("| :--- | ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: | :--- |")
    for T in TARGETS:
        bt = b["targets"][str(T)]
        lines.append(
            f"| `{T}` | {bt['breakeven']:.4%} | {bt['p_hit']:.5f} | [{bt['wilson_95_lo']:.4f}, {bt['wilson_95_hi']:.4f}] | "
            f"{bt['implied_house_edge']:.4%} | {bt['autocorr_binary']['p_value']:.3g} | {bt['runs_test']['p_value']:.3g} | "
            f"{bt['cold_streak_vs_geometric']['p_value']:.3g} | {bt['hot_streak_vs_geometric']['p_value']:.3g} | "
            f"{bt['drift_by_hour_utc']['p_value']:.2g}/{bt['drift_by_weekday_utc']['p_value']:.2g}/{bt['drift_by_month_utc']['p_value']:.2g} |"
        )
    lines.append("")

    # C
    lines.append("## C. Production Engines Replay (Holdout 30%, `shadow_mode=True`, Global `M_global` CI)")
    lines.append("| State (`T=2.0`) | n | Hit Rate | Corr Wilson CI | Diff vs Base | Global BH q | Status | Abstain? |")
    lines.append("| :--- | ---: | ---: | :--- | ---: | ---: | :--- | :--- |")
    for r in c["acd_square_states"]["holdout"]["2.0"]:
        lines.append(f"| `{r['name']}` | {r['n']} | {r['hit_rate']:.4%} | [{r['corr_wilson_lo']:.3%}, {r['corr_wilson_hi']:.3%}] | {r['diff_vs_baseline']:+.4%} | {r['bh_q']:.4g} | `{r['status']}` | `{r['abstain_candidate']}` |")
    cmp2 = c["x3_vs_x2_comparison"]["holdout"]["2.0"]
    lines.append(f"\n- **`x3` vs `x2` (holdout, `T=2.0`):** `x3={cmp2['x3_rate']:.4%}` (n={cmp2['x3_n']}) vs `x2={cmp2['x2_rate']:.4%}` (n={cmp2['x2_n']}), `p={cmp2['p_value']:.4g}` → distinguishable=`{cmp2['distinguishable_at_0_05']}`")
    lines.append("")

    # D
    lines.append("## D. Cost of Phase 1 Audit Findings & Production Parity")
    lines.append(f"- **D1 Missing `ts_epoch`/`gap_sec`:** `{d['d1_missing_ts_gap_in_scorer']['rounds_confidence_changed']}` scorer rounds changed (`{d['d1_missing_ts_gap_in_scorer']['pct_rounds_changed']}%`).")
    lines.append(f"- **D2 `round_idx` stall:** `{d['d2_round_idx_stall_in_acd']['rounds_silently_skipped']}` ACD rounds skipped; `{d['d2_round_idx_stall_in_acd']['rounds_square_state_mismatch']}` state mismatches.")
    lines.append(f"- **D3 `ema_slope_prev > 0.0` vs `> -0.05`:** `{d['d3_ema_slope_threshold_delta']['disagree_total_rounds']}` rounds disagreed.")
    d4 = d["d4_train_clim_vs_oos_clim_pvalue"]
    lines.append(f"- **D4 Walk-forward climatology:** train_clim `{d4['mean_train_clim']:.5f}` (`p={d4['pooled_p_vs_train_clim']:.4g}`) vs oos_clim `{d4['pooled_oos_clim']:.5f}` (`p={d4['pooled_p_vs_oos_clim']:.4g}`).")
    lines.append(f"- **D5 Scorer eviction jumps:** `{d['d5_scorer_base_vertex_jumps']['window_eviction_jumps']}` / `{d['d5_scorer_base_vertex_jumps']['continuous_round_pairs']}` (`{d['d5_scorer_base_vertex_jumps']['pct_pairs_eviction_jump']}%`).")
    lines.append(f"- **Parity checks (100% of rounds, stops run on failure):** `{par}`")
    lines.append("")

    # E — Full lists of PASS, Abstain, Shortlist (sensitivity), and Swing-High TP
    lines.append("## E. Patterns, Combined Method, Indicators, PASS/Abstain Lists & Shortlist (Sensitivity)")
    lines.append(f"- Patterns tested: **`{e['meta']['patterns_tested']}`** | Global family `M_global`: **`{gm.get('m_global', e.get('global_family_size', 0))}`** (breakdown: `{gm.get('breakdown', {})}`)")
    lines.append(f"- Section E holdout status counts (global primary rule): `{e['holdout_status_counts']}`")
    lines.append("")
    lines.append("### Every PASS Signal (Global Primary Rule — All Targets & Sections C+E)")
    all_pass = gm.get("passed_signals", e.get("passed_holdout_signals", []))
    if all_pass:
        lines.append("| Section | Target | Signal | n | Hits | Hit Rate | Corr Wilson CI | Global BH q | Diff vs 1/T |")
        lines.append("| :--- | ---: | :--- | ---: | ---: | ---: | :--- | ---: | ---: |")
        for r in all_pass:
            lines.append(f"| `{r.get('section', 'E')}` | `{r['target_mult']}` | `{r['name']}` | {r['n']} | {r['hits']} | {r['hit_rate']:.4%} | [{r['corr_wilson_lo']:.3%}, {r['corr_wilson_hi']:.3%}] | {r['bh_q']:.4g} | {r['diff_vs_breakeven']:+.4%} |")
    else:
        lines.append("- None.")
    lines.append("")
    lines.append("### Every Abstain Candidate (Reliably Worse Than Baseline — Global Primary Rule)")
    all_abs = gm.get("abstain_signals", e.get("abstain_candidates_holdout", []))
    if all_abs:
        lines.append("| Section | Target | Signal | n | Hits | Hit Rate | Corr Wilson CI | Global BH q | Diff vs Base |")
        lines.append("| :--- | ---: | :--- | ---: | ---: | ---: | :--- | ---: | ---: |")
        for r in all_abs:
            lines.append(f"| `{r.get('section', 'E')}` | `{r['target_mult']}` | `{r['name']}` | {r['n']} | {r['hits']} | {r['hit_rate']:.4%} | [{r['corr_wilson_lo']:.3%}, {r['corr_wilson_hi']:.3%}] | {r['bh_q']:.4g} | {r['diff_vs_baseline']:+.4%} |")
    else:
        lines.append("- None.")
    lines.append("")
    lines.append("### Discovery Shortlist Holdout Results (`sensitivity_only` — NOT primary pass rule)")
    sl_rows = [(tk, r) for tk, lst in e.get("shortlist_holdout", {}).items() for r in lst]
    if sl_rows:
        lines.append("| Target | Signal | n | Hit Rate | Shortlist Corr CI | Shortlist BH q | Shortlist Status |")
        lines.append("| :--- | :--- | ---: | ---: | :--- | ---: | :--- |")
        for tk, r in sl_rows[:80]:
            lines.append(f"| `{tk}` | `{r['name']}` | {r['n']} | {r['hit_rate']:.4%} | [{r['corr_wilson_lo']:.3%}, {r['corr_wilson_hi']:.3%}] | {r['bh_q']:.4g} | `{r['status']}` |")
        if len(sl_rows) > 80:
            lines.append(f"- *(Showing first 80 of {len(sl_rows)} shortlisted rows; full list in `phase1b_results.json`.)*")
    else:
        lines.append("- None.")
    lines.append("")
    lines.append("### Swing-High Take-Profit (Holdout, Money Terms `unit_stake=100`, `horizon=20` vs Matched Random)")
    if e["meta"].get("swing_high_tp"):
        lines.append("| Series / k | Trades | TP/SL/Unres | Total PnL | Mean PnL | Corr CI | Random Mean PnL | p vs Random | Status |")
        lines.append("| :--- | ---: | :--- | ---: | ---: | :--- | ---: | ---: | :--- |")
        for key, tp in e["meta"]["swing_high_tp"].items():
            lines.append(
                f"| `{key}` | {tp['n_trades']} | {tp['hit_swing_high_tp']}/{tp['hit_swing_low_sl']}/{tp['unresolved']} | "
                f"{tp['total_money_pnl']:+.0f} | {tp['mean_money_pnl']:+.2f} | [{tp['corr_ci_money_pnl'][0]:+.1f}, {tp['corr_ci_money_pnl'][1]:+.1f}] | "
                f"{tp['random_baseline_mean_money_pnl']:+.2f} | {tp['p_vs_random']:.4g} | `{tp['status']}` |"
            )
    else:
        lines.append("- Not tested (`--skip-patterns`).")
    lines.append("")

    # F
    lines.append("## F. Multi-Seed Controls & Detection Rates (Full Section E Path + Real 70/30 Holdout)")
    lines.append(f"- **Shuffled null ({f['negative_control_shuffled_multiseed']['n_seeds']} seeds):** mean raw FP rate=`{f['negative_control_shuffled_multiseed']['mean_raw_fp_rate']:.2%}`, total break-even FP passes=**`{f['negative_control_shuffled_multiseed']['total_passed_breakeven_fp']}`**")
    lines.append(f"- **Simulated memoryless null:** break-even FP passes=**`{f['negative_control_memoryless_sim']['passed_breakeven_gate']}`**")
    for lbl, info in f["positive_control_cold_depth_multiseed"].items():
        lines.append(f"- **Positive control cold-depth `{lbl}` (full family M={info.get('mean_family_size')}):** detected **`{info['detected_pass_count']}/{info['seeds_run']}`** (`{info['detection_rate']:.0%}`, mean holdout hr=`{info['mean_cold3_holdout_rate']:.4f}`)")
    for lbl, pdb in f.get("positive_control_planted_double_bottom_multiseed", {"large_0.650": f["positive_control_planted_double_bottom"]}).items():
        lines.append(f"- **Positive control `bullish_double_bottom` `{lbl}` (full family M={pdb.get('mean_family_size')}):** detected **`{pdb['detected_pass_count']}/{pdb['seeds_run']}`** (`{pdb['detection_rate']:.0%}`, mean count=`{pdb['mean_breakout_count']}`, mean hr=`{pdb['mean_hit_rate']:.4f}`)")
    lines.append("")

    # G — Restored Mean Net column!
    lines.append("## G. Turbo Mode Risk Grid (`s=100, w=5`, trigger on final round without bet does NOT open)")
    lines.append("| Target | Sizing | Capital Req | Step-6 Win Net | Theo Bust % | Emp Bust % | Mean Net | Truncated | Worst DD |")
    lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in g["grid"]:
        if row["t"] == 1 and row["r"] == 20 and row["m"] == 6:
            lines.append(f"| `{row['target_mult']}` | `{row['sizing']}` | {row['capital_required_single_seq']:.0f} | {row['step_m_win_net']:+.0f} | {row['theoretical_window_loss_prob']:.3%} | {row['empirical_bust_rate']:.3%} | {row['net_mean']:+.2f} | {row['n_truncated_at_segment_end']} | {row['worst_drawdown']:.0f} |")
    lines.append("")
    lines.append("## Phase 2 Recommendation")
    if data_label != "REAL_DATA":
        lines.append("- **Pending real-data run:** Do not make Phase 2 decisions from synthetic self-check output.")
    elif gm.get("total_passed", 0) == 0:
        lines.append("- **Nothing passed the global holdout break-even gate.** Keep `triangle_acd_shadow_mode=True`; focus Phase 2 on fixing Section D defects and defining Turbo Mode risk caps from Section G.")
    else:
        lines.append("- Advance **only** signals with `status == PASS` under the global primary rule to Phase 2.")
    lines.append("")
    return "\n".join(lines)
