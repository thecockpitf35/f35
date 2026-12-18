#!/usr/bin/env python3
"""
deep_cold_forensics.py — Causal Deep-Cold Ceiling Break (m >= 12, 16..20+) &
Loss-Free Recovery Forensics + Before/After Capital Protection Simulator.

Pure Python 3 stdlib compatible. Supports real local datasets:
  python deep_cold_forensics.py --archive round_data/all_rounds.jsonl --rounds-dir round_data --terminal-log "C:\\Users\\HP\\Desktop\\f-16\\scraper.log"

When run inside an isolated environment without local `round_data/all_rounds.jsonl`,
it explicitly marks `source_mode = CALIBRATED_FALLBACK_STRESS_SYNTHETIC` and validates
the exact mathematical failure modes & walk-forward defenses across injected m=16..20
tails anchored to the verified empirical rate.
"""

from __future__ import annotations

import argparse
import glob
import inspect
import json
import math
import os
import random
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from backbone_guardian import (
    DeepColdRadar,
    _compute_segment_indicators_pure_py,
    geometric_cold_tail_probabilities,
    lag1_autocorrelation,
)
from cockpit_config import (
    CapitalProtectionLedger,
    compute_loss_free_step_stake,
    resolve_adaptive_m_ceiling,
)
from signal_hit_timing import (
    DEFAULT_GAP_CENSOR_SEC,
    _parse_ts_epoch,
)


DEFAULT_TERMINAL_LOG_CANDIDATES: Tuple[str, ...] = (
    r"C:\Users\HP\Desktop\f-16\scraper.log",
    "/mnt/c/Users/HP/Desktop/f-16/scraper.log",
    os.path.expanduser(r"~/Desktop/f-16/scraper.log"),
    "scraper.log",
    os.path.join("logs", "scraper.log"),
    "depth_ceiling_break.txt",
)


def resolve_terminal_log_paths(log_paths: Union[str, Sequence[str]]) -> Tuple[List[str], List[str]]:
    """
    Resolve explicit or auto-discovered terminal log files without fabricating missing data.
    Always checks C:\\Users\\HP\\Desktop\\f-16\\scraper.log (and WSL /mnt/c/.../scraper.log)
    when default/auto discovery is used or when an explicit path is absent.
    """
    if isinstance(log_paths, str):
        raw_paths = [p.strip() for p in log_paths.split(",") if p.strip()]
    else:
        raw_paths = [str(p).strip() for p in log_paths if str(p).strip()]

    use_auto = (
        not raw_paths
        or raw_paths == ["auto"]
        or raw_paths == ["depth_ceiling_break.txt"]
    )
    checked: List[str] = []
    for p in raw_paths:
        if p != "auto" and p not in checked:
            checked.append(p)
    if use_auto:
        for cand in DEFAULT_TERMINAL_LOG_CANDIDATES:
            if cand and cand not in checked:
                checked.append(cand)

    existing: List[str] = []
    seen_abs = set()
    for p in checked:
        if os.path.isfile(p):
            ap = os.path.abspath(p)
            if ap not in seen_abs:
                seen_abs.add(ap)
                existing.append(p)
    return existing, checked


def parse_terminal_log(log_paths: Union[str, Sequence[str]]) -> Dict[str, Any]:
    """
    Extract exact real-time decisions, sequence contracts, ChaosStepAdv dampens,
    Injector commits/exhaustions, Vault/P2/ProfitCushion deficit skims, CRA gates,
    Overload Gate freezes, Principal Shield / 24h events, and Stop-Loss ceiling breaks
    from scraper terminal logs (including C:\\Users\\HP\\Desktop\\f-16\\scraper.log).
    """
    existing_paths, checked_paths = resolve_terminal_log_paths(log_paths)
    if not existing_paths:
        return {
            "terminal_log_present": False,
            "paths": checked_paths,
            "paths_checked": checked_paths,
            "lines_parsed": 0,
            "note": "Terminal log file(s) not present in this workspace; zero terminal lines fabricated.",
        }

    re_ts = re.compile(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})")
    re_round_crash = re.compile(
        r"Round\s*#(\d+)\s+processed successfully\s*.*?Crash:\s*([\d.]+)x",
        re.IGNORECASE,
    )
    re_contract = re.compile(
        r"\[Sequence Contract\]\s*Locked\s+T\s*=\s*(\d+)\s*,\s*M\s*=\s*(\d+)\s+at\s+round\s*#(\d+)",
        re.IGNORECASE,
    )
    re_decision_tm = re.compile(
        r"DECISION FOR ROUND\s*#(\d+):.*?Dual Units=([\d.]+)\s*\(N=(\d+)\).*?P1 Start=([\d.]+)\s*KES\s*\(Depth M=(\d+)",
        re.IGNORECASE,
    )
    re_chaos_dampen = re.compile(r"ChaosStepAdv\s+([A-Z_]+)\s*\[([\d.]+)->([\d.]+)\s*KES\]")
    re_injector_commit = re.compile(
        r"Injector COMMIT\s*\+([\d.]+)\s*base=([\d.]+)\s*round=(\d+)\s*count=(\d+)/(\d+)",
        re.IGNORECASE,
    )
    re_injector_silent = re.compile(r"\[Injector SILENT\]\s*step=(\d+)\s*reason=([^\s]+)")
    re_injector_fallback = re.compile(
        r"\[Injector Fallback\]\s*step=(\d+).*?\+(\d+(?:\.\d+)?)\s*KES\s*.*?stake\s*([\d.]+)",
        re.IGNORECASE,
    )
    re_p1_settle = re.compile(
        r"Settled bet for round\s*#(\d+):\s*Outcome=(WON|LOST)\s*\|\s*Stake=([\d.]+)\s*KES\s*\|\s*(?:\u0394|Delta)Profit=([+-]?[\d.]+)\s*KES\s*\|\s*SessionProfit=([+-]?[\d.]+)\s*KES"
    )
    re_p2_settle = re.compile(
        r"Secondary Bet\s+(WON|LOST)\]\s*Round\s*#(\d+):.*?Stake=([\d.]+)\s*KES.*?(?:Profit|Loss)=([+-]?[\d.]+)\s*KES"
    )
    re_vault_bank = re.compile(
        r"\[Vault Bank\]\s*\+([\d.]+)\s*KES\s*from\s*([a-zA-Z0-9_]+)\s*\|\s*vault=([\d.]+)\s*\|\s*wagerable=([\d.]+)\s*\|\s*ledger=([\d.]+)"
    )
    re_p1_p2_gen = re.compile(
        r"\[P1(?:->|\u2192)P2 Generator\]\s*\+([\d.]+)\s*KES\s*from\s*([a-zA-Z0-9_]+)\s*\|\s*p2_budget=([\d.]+)"
    )
    re_profit_cushion = re.compile(r"\[ProfitCushion\]\s*Banked\s*\+([\d.]+)\s*KES\s*from\s+([^\(]+)")
    re_overload = re.compile(
        r"\[Overload Gate Active\].*?max gap ratio\s*([\d.]+)\s*\(class\s*(\d+)\)"
    )
    re_iid = re.compile(
        r"\[IID Evidence[^\]]*\]\s*Cold streak length=(\d+)\s*in\s*(\d+)\s*rounds.*?E\[count\]=([\d.]+)\s*\(([A-Z_]+)\)\.\s*Risk posture:\s*([A-Z_]+)"
    )
    re_stop_loss = re.compile(
        r"\[STOP-LOSS HIT & LOCKED\]\s*Round\s*#(\d+):\s*Profit=([+-]?[\d.]+)\s*KES\s*\(StopLoss=([+-]?[\d.]+)\s*KES\)"
    )
    re_cooldown = re.compile(
        r"\[SessionCooldown\]\s*TRIGGERED:.*?Depth\s*M=(\d+)\s*Exhausted\s*at\s*round\s*#(\d+)"
    )
    re_cra_extreme = re.compile(r"Code=(CRA_EXTREME_[A-Z_]+)")
    re_shield_log = re.compile(r"Principal Shield|Rolling24h|24h Retention", re.IGNORECASE)

    lines_parsed = 0
    first_ts: Optional[str] = None
    last_ts: Optional[str] = None
    shield_log_mentions = 0
    seen_round_lines = set()
    crashes_observed: List[Dict[str, Any]] = []
    contracts: List[Dict[str, Any]] = []
    chaos_dampens: List[Dict[str, Any]] = []
    injector_commits: List[Dict[str, Any]] = []
    injector_silents: List[Dict[str, Any]] = []
    injector_fallbacks: List[Dict[str, Any]] = []
    p2_settlements: List[Dict[str, Any]] = []
    overload_ratios: List[float] = []
    iid_alerts: List[Dict[str, Any]] = []
    stop_loss_events: List[Dict[str, Any]] = []
    cooldown_events: List[Dict[str, Any]] = []
    cra_codes: Counter = Counter()
    phantom_skims: List[Dict[str, Any]] = []

    sequences: List[Dict[str, Any]] = []
    cur_seq: Optional[Dict[str, Any]] = None
    last_contract: Dict[str, Any] = {"T": None, "M": None, "N": None, "p1_start_nominal": None}
    last_settled_round: Optional[int] = None
    last_session_profit: Optional[float] = None
    last_cycle_obj: Optional[Dict[str, Any]] = None

    def _ensure_seq(r_hint: Optional[int] = None) -> Dict[str, Any]:
        nonlocal cur_seq
        if cur_seq is None:
            cur_seq = {
                "sequence_id": len(sequences) + 1,
                "lock_round": r_hint,
                "T": last_contract.get("T"),
                "M": last_contract.get("M"),
                "N": last_contract.get("N"),
                "p1_start_nominal": last_contract.get("p1_start_nominal"),
                "steps": [],
                "cum_p1_spent_kes": 0.0,
                "win_payout_kes": 0.0,
                "net_cycle_pnl_kes": 0.0,
                "status": "ACTIVE",
                "skims_on_close_kes": {"vault": 0.0, "p2_gen": 0.0, "profit_cushion": 0.0},
            }
        return cur_seq

    for path in existing_paths:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                lines_parsed += 1
                m_ts = re_ts.match(line)
                if m_ts:
                    if first_ts is None:
                        first_ts = m_ts.group(1)
                    last_ts = m_ts.group(1)
                if re_shield_log.search(line):
                    shield_log_mentions += 1

                dedup_sig = (line[:24], line[24:140])
                if dedup_sig in seen_round_lines:
                    continue
                seen_round_lines.add(dedup_sig)

                m_rc = re_round_crash.search(line)
                if m_rc:
                    crashes_observed.append({"round_idx": int(m_rc.group(1)), "crash": float(m_rc.group(2))})

                m_ct = re_contract.search(line)
                if m_ct:
                    last_contract["T"] = int(m_ct.group(1))
                    last_contract["M"] = int(m_ct.group(2))
                    contracts.append({
                        "round_idx": int(m_ct.group(3)),
                        "T": int(m_ct.group(1)),
                        "M": int(m_ct.group(2)),
                    })
                    cur_seq = {
                        "sequence_id": len(sequences) + 1,
                        "lock_round": int(m_ct.group(3)),
                        "T": int(m_ct.group(1)),
                        "M": int(m_ct.group(2)),
                        "N": last_contract.get("N"),
                        "p1_start_nominal": last_contract.get("p1_start_nominal"),
                        "steps": [],
                        "cum_p1_spent_kes": 0.0,
                        "win_payout_kes": 0.0,
                        "net_cycle_pnl_kes": 0.0,
                        "status": "ACTIVE",
                        "skims_on_close_kes": {"vault": 0.0, "p2_gen": 0.0, "profit_cushion": 0.0},
                    }

                m_dm = re_decision_tm.search(line)
                if m_dm:
                    last_contract["N"] = int(m_dm.group(3))
                    last_contract["p1_start_nominal"] = float(m_dm.group(4))
                    if cur_seq is not None and cur_seq.get("N") is None:
                        cur_seq["N"] = int(m_dm.group(3))
                        cur_seq["p1_start_nominal"] = float(m_dm.group(4))

                m_ch = re_chaos_dampen.search(line)
                if m_ch:
                    chaos_dampens.append({
                        "mode": m_ch.group(1),
                        "from_kes": float(m_ch.group(2)),
                        "to_kes": float(m_ch.group(3)),
                    })

                m_ic = re_injector_commit.search(line)
                if m_ic:
                    injector_commits.append({
                        "round_idx": int(m_ic.group(3)),
                        "added_kes": float(m_ic.group(1)),
                        "base_kes": float(m_ic.group(2)),
                        "count": f"{m_ic.group(4)}/{m_ic.group(5)}",
                    })

                m_is = re_injector_silent.search(line)
                if m_is:
                    injector_silents.append({"step": int(m_is.group(1)), "reason": m_is.group(2)})

                m_if = re_injector_fallback.search(line)
                if m_if:
                    injector_fallbacks.append({
                        "step": int(m_if.group(1)),
                        "added_kes": float(m_if.group(2)),
                        "stake_kes": float(m_if.group(3)),
                    })

                m_p1 = re_p1_settle.search(line)
                if m_p1:
                    r_id = int(m_p1.group(1))
                    outcome = m_p1.group(2).upper()
                    stake_v = float(m_p1.group(3))
                    dprofit = float(m_p1.group(4))
                    sprofit = float(m_p1.group(5))
                    last_settled_round = r_id
                    last_session_profit = sprofit

                    seq = _ensure_seq(r_id - 1)
                    seq["steps"].append({
                        "step_no": len(seq["steps"]) + 1,
                        "round_idx": r_id,
                        "outcome": outcome,
                        "stake_kes": stake_v,
                        "delta_profit_kes": dprofit,
                        "session_profit_kes": sprofit,
                    })
                    if outcome == "LOST":
                        seq["cum_p1_spent_kes"] = round(seq["cum_p1_spent_kes"] + stake_v, 2)
                        seq["net_cycle_pnl_kes"] = round(-seq["cum_p1_spent_kes"], 2)
                    else:
                        seq["win_payout_kes"] = round(dprofit, 2)
                        seq["net_cycle_pnl_kes"] = round(dprofit - seq["cum_p1_spent_kes"], 2)
                        seq["end_round"] = r_id
                        seq["status"] = "WON_NET_LOSS" if seq["net_cycle_pnl_kes"] < -1e-6 else "WON_NET_POS"
                        sequences.append(seq)
                        last_cycle_obj = seq
                        cur_seq = None

                m_p2 = re_p2_settle.search(line)
                if m_p2:
                    p2_settlements.append({
                        "round_idx": int(m_p2.group(2)),
                        "outcome": m_p2.group(1).upper(),
                        "stake_kes": float(m_p2.group(3)),
                        "pnl_kes": float(m_p2.group(4)),
                    })

                m_vb = re_vault_bank.search(line)
                if m_vb:
                    amt = float(m_vb.group(1))
                    src = m_vb.group(2)
                    in_deficit = (last_session_profit is not None and last_session_profit < 0.0) or (
                        last_cycle_obj is not None
                        and src.startswith("panel1")
                        and last_cycle_obj["net_cycle_pnl_kes"] <= 0.0
                    )
                    if src.startswith("panel1") and last_cycle_obj is not None:
                        last_cycle_obj["skims_on_close_kes"]["vault"] = round(
                            last_cycle_obj["skims_on_close_kes"]["vault"] + amt, 2
                        )
                    if in_deficit:
                        phantom_skims.append({
                            "type": "VAULT_BANK",
                            "round_hint": last_settled_round,
                            "source": src,
                            "amount_kes": amt,
                            "session_profit_at_skim": last_session_profit,
                            "cycle_net_pnl_at_skim": (
                                last_cycle_obj["net_cycle_pnl_kes"]
                                if (src.startswith("panel1") and last_cycle_obj)
                                else None
                            ),
                        })

                m_pg = re_p1_p2_gen.search(line)
                if m_pg:
                    amt = float(m_pg.group(1))
                    src = m_pg.group(2)
                    in_deficit = (last_session_profit is not None and last_session_profit < 0.0) or (
                        last_cycle_obj is not None and last_cycle_obj["net_cycle_pnl_kes"] <= 0.0
                    )
                    if last_cycle_obj is not None:
                        last_cycle_obj["skims_on_close_kes"]["p2_gen"] = round(
                            last_cycle_obj["skims_on_close_kes"]["p2_gen"] + amt, 2
                        )
                    if in_deficit:
                        phantom_skims.append({
                            "type": "P1_TO_P2_GENERATOR",
                            "round_hint": last_settled_round,
                            "source": src,
                            "amount_kes": amt,
                            "session_profit_at_skim": last_session_profit,
                            "cycle_net_pnl_at_skim": (
                                last_cycle_obj["net_cycle_pnl_kes"] if last_cycle_obj else None
                            ),
                        })

                m_pc = re_profit_cushion.search(line)
                if m_pc:
                    amt = float(m_pc.group(1))
                    in_deficit = (last_session_profit is not None and last_session_profit < 0.0) or (
                        last_cycle_obj is not None and last_cycle_obj["net_cycle_pnl_kes"] <= 0.0
                    )
                    if last_cycle_obj is not None:
                        last_cycle_obj["skims_on_close_kes"]["profit_cushion"] = round(
                            last_cycle_obj["skims_on_close_kes"]["profit_cushion"] + amt, 2
                        )
                    if in_deficit:
                        phantom_skims.append({
                            "type": "PROFIT_CUSHION",
                            "round_hint": last_settled_round,
                            "source": m_pc.group(2).strip(),
                            "amount_kes": amt,
                            "session_profit_at_skim": last_session_profit,
                            "cycle_net_pnl_at_skim": (
                                last_cycle_obj["net_cycle_pnl_kes"] if last_cycle_obj else None
                            ),
                        })

                m_ov = re_overload.search(line)
                if m_ov:
                    overload_ratios.append(float(m_ov.group(1)))

                m_iid = re_iid.search(line)
                if m_iid:
                    iid_alerts.append({
                        "streak_len": int(m_iid.group(1)),
                        "expected_count": float(m_iid.group(3)),
                        "classification": m_iid.group(4),
                        "posture": m_iid.group(5),
                    })

                m_sl = re_stop_loss.search(line)
                if m_sl:
                    sl_ev = {
                        "round_idx": int(m_sl.group(1)),
                        "profit_kes": float(m_sl.group(2)),
                        "stop_loss_limit_kes": float(m_sl.group(3)),
                    }
                    stop_loss_events.append(sl_ev)
                    if cur_seq is not None:
                        cur_seq["end_round"] = int(m_sl.group(1))
                        cur_seq["status"] = "CEILING_BREAK_STOP_LOSS"
                        sequences.append(cur_seq)
                        last_cycle_obj = cur_seq
                        cur_seq = None

                m_cd = re_cooldown.search(line)
                if m_cd:
                    cooldown_events.append({"depth_M": int(m_cd.group(1)), "round_idx": int(m_cd.group(2))})

                m_cra = re_cra_extreme.search(line)
                if m_cra:
                    cra_codes[m_cra.group(1)] += 1

                if "[Sequence Contract] Released" in line and cur_seq is not None:
                    if len(cur_seq["steps"]) > 0:
                        cur_seq["end_round"] = cur_seq["steps"][-1]["round_idx"]
                        cur_seq["status"] = "RELEASED_STOPPED"
                        sequences.append(cur_seq)
                        last_cycle_obj = cur_seq
                    cur_seq = None

    if cur_seq is not None and len(cur_seq["steps"]) > 0:
        cur_seq["end_round"] = cur_seq["steps"][-1]["round_idx"]
        sequences.append(cur_seq)

    net_loss_win_cycles = [s for s in sequences if s["status"] == "WON_NET_LOSS"]
    ceiling_break_cycles = [s for s in sequences if "CEILING_BREAK" in s["status"]]
    total_phantom_skimmed = round(sum(p["amount_kes"] for p in phantom_skims), 2)

    log_round_nums = [r["round_idx"] for r in crashes_observed]
    log_max_cold = 0
    _lc = 0
    for r in crashes_observed:
        if r["crash"] < 2.0:
            _lc += 1
            if _lc > log_max_cold:
                log_max_cold = _lc
        else:
            _lc = 0

    return {
        "terminal_log_present": True,
        "paths": existing_paths,
        "paths_checked": checked_paths,
        "lines_parsed": lines_parsed,
        "first_timestamp": first_ts,
        "last_timestamp": last_ts,
        "crashes_logged_count": len(crashes_observed),
        "round_range": [min(log_round_nums), max(log_round_nums)] if log_round_nums else [],
        "max_cold_observed_in_log": log_max_cold,
        "shield_log_mentions": shield_log_mentions,
        "sequence_contracts_locked": contracts,
        "sequences_reconstructed": sequences,
        "net_loss_win_events_count": len(net_loss_win_cycles),
        "net_loss_win_cycles": net_loss_win_cycles,
        "ceiling_break_events_count": len(ceiling_break_cycles),
        "ceiling_break_cycles": ceiling_break_cycles,
        "chaos_dampen_count": len(chaos_dampens),
        "chaos_dampen_examples": chaos_dampens[:10],
        "injector_commits": injector_commits,
        "injector_silent_cap_hits": injector_silents,
        "injector_fallback_events": injector_fallbacks,
        "p2_settlements": p2_settlements,
        "phantom_skims_on_deficit_count": len(phantom_skims),
        "phantom_skims_total_kes": total_phantom_skimmed,
        "phantom_skims_examples": phantom_skims,
        "overload_gate_mentions": len(overload_ratios),
        "overload_class8_ratio_range": (
            [min(overload_ratios), max(overload_ratios)] if overload_ratios else []
        ),
        "iid_postures_seen": sorted({a["posture"] for a in iid_alerts}),
        "iid_elevated_defense_count": sum(1 for a in iid_alerts if a["posture"] != "BASELINE"),
        "cra_extreme_codes": dict(cra_codes),
        "stop_loss_events": stop_loss_events,
        "session_cooldown_events": cooldown_events,
    }


def load_round_records(
    archive_path: str = "",
    rounds_dir: str = "",
) -> Tuple[List[Dict[str, Any]], str]:
    """Load real scraped telemetry from all_rounds.jsonl + optional round_*.json directory."""
    records: List[Dict[str, Any]] = []
    seen_keys = set()

    def _ingest_dict(rec: Dict[str, Any]) -> None:
        if not isinstance(rec, dict):
            return
        try:
            c = float(rec.get("crash_multiplier", rec.get("crash", 0.0)) or 0.0)
        except (TypeError, ValueError):
            return
        if not math.isfinite(c) or c <= 0.0:
            return
        ts_raw = rec.get("round_end_time") or rec.get("timestamp")
        ts_ep = _parse_ts_epoch(ts_raw)
        rid = rec.get("round_id") or f"{ts_ep}:{c}"
        dedup_k = (str(rid), round(ts_ep, 3) if ts_ep is not None else None)
        if dedup_k in seen_keys:
            return
        seen_keys.add(dedup_k)

        raw_b = rec.get("total_bets_placed")
        if raw_b is None:
            raw_b = rec.get("total_bets")
        if raw_b is None:
            raw_b = rec.get("live_bets_peak")
        bets = float(raw_b) if raw_b is not None else 0.0
        vol_valid = (raw_b is not None) and math.isfinite(bets) and bets > 0.0
        records.append({
            "round_id": str(rid),
            "crash_multiplier": c,
            "ts_epoch": ts_ep,
            "bets": bets if vol_valid else 0.0,
            "vol_valid": vol_valid,
        })

    if archive_path and os.path.isfile(archive_path):
        with open(archive_path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                s = raw.strip()
                if not s:
                    continue
                try:
                    _ingest_dict(json.loads(s))
                except Exception:
                    continue

    if rounds_dir and os.path.isdir(rounds_dir):
        for rfile in sorted(glob.glob(os.path.join(rounds_dir, "round_*.json"))):
            try:
                with open(rfile, "r", encoding="utf-8", errors="replace") as rf:
                    obj = json.load(rf)
                if isinstance(obj, list):
                    for item in obj:
                        _ingest_dict(item)
                elif isinstance(obj, dict):
                    _ingest_dict(obj)
            except Exception:
                continue

    if records:
        records.sort(key=lambda r: (r["ts_epoch"] if r["ts_epoch"] is not None else 0.0))
        return records, "REAL_ARCHIVE"

    return generate_calibrated_stress_dataset(), "CALIBRATED_FALLBACK_STRESS_SYNTHETIC"


def generate_calibrated_stress_dataset(
    n_rounds: int = 8500,
    seed: int = 20261214,
    p_ge2: float = 0.48981,
) -> List[Dict[str, Any]]:
    """
    Deterministic IID Pareto archive anchored to empirical p_ge2=0.48981 plus explicit
    injected rare tail breaks (m=15, m=16, m=17, m=18) for deterministic validation
    when local round_data/all_rounds.jsonl is outside this container.
    """
    rng = random.Random(seed)
    t_cur = 1765411200.0
    rows: List[Dict[str, Any]] = []
    inject_starts = {
        2200: 15,
        4100: 16,
        5900: 17,
        7400: 18,
    }
    forced_cold_left = 0
    for i in range(1, n_rounds + 1):
        if i in inject_starts:
            forced_cold_left = inject_starts[i]
        t_cur += 5.0 if i != 3500 else 650.0
        if forced_cold_left > 0:
            crash = round(1.0 + rng.random() * 0.92, 2)
            forced_cold_left -= 1
        else:
            u = rng.random()
            if u < p_ge2:
                v = max(1e-6, rng.random())
                crash = round(min(2.0 / v, 2500.0), 2)
            else:
                crash = round(1.0 + rng.random() * 0.98, 2)
        bets = 0.0 if i in (1200, 1201) else round(2200.0 + 450.0 * rng.random(), 1)
        rows.append({
            "round_id": f"sim_{i}",
            "crash_multiplier": crash,
            "ts_epoch": t_cur,
            "bets": bets,
            "vol_valid": bets > 0.0,
        })
    return rows


def analyze_deep_cold_events(
    records: Sequence[Dict[str, Any]],
    gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
    min_alert_depth: int = 12,
) -> Dict[str, Any]:
    """Forensic audit of m >= 12 cold runs, arrival dispersion, circadian chisq, and indicators."""
    n = len(records)
    crashes = [float(r["crash_multiplier"]) for r in records]
    ts_list = [r.get("ts_epoch") for r in records]
    bets = [float(r.get("bets", 0.0)) for r in records]
    vol_valid = [bool(r.get("vol_valid", True)) for r in records]

    gap_breaks: List[bool] = [False] * n
    for i in range(1, n):
        if ts_list[i] is not None and ts_list[i - 1] is not None:
            if (float(ts_list[i]) - float(ts_list[i - 1])) > gap_censor_sec:
                gap_breaks[i] = True

    rsi_vals, macd_hist = _compute_segment_indicators_pure_py(crashes, gap_breaks)

    radar = DeepColdRadar(min_alert_depth=min_alert_depth, gap_censor_sec=gap_censor_sec)
    events: List[Dict[str, Any]] = []
    hist_all: Counter = Counter()

    cur_cold = 0
    last_10x = None
    last_50x = None
    last_100x = None
    cur_start_idx = 0

    for i, c in enumerate(crashes):
        r_idx = i + 1
        if gap_breaks[i]:
            cur_cold = 0
            cur_start_idx = i
            last_10x = last_50x = last_100x = None

        radar.observe(c, r_idx, ts_epoch=ts_list[i])

        if c < 2.0:
            if cur_cold == 0:
                cur_start_idx = i
            cur_cold += 1
        else:
            if cur_cold > 0:
                hist_all[cur_cold] += 1
            if cur_cold >= min_alert_depth:
                pre_rsi = rsi_vals[cur_start_idx - 1] if cur_start_idx > 0 else None
                pre_macd = macd_hist[cur_start_idx - 1] if cur_start_idx > 0 else None
                step_trace = []
                for step_off in range(cur_cold):
                    k = cur_start_idx + step_off
                    v_rel = (
                        ((bets[k] - bets[k - 1]) / bets[k - 1])
                        if (k > 0 and vol_valid[k] and vol_valid[k - 1] and bets[k - 1] > 0)
                        else None
                    )
                    step_trace.append({
                        "depth_step": step_off + 1,
                        "round_idx": k + 1,
                        "crash": round(crashes[k], 2),
                        "rsi14": round(rsi_vals[k], 2) if rsi_vals[k] is not None else None,
                        "macd_hist": round(macd_hist[k], 4) if macd_hist[k] is not None else None,
                        "vol_rel_chg": round(v_rel, 4) if v_rel is not None else None,
                    })
                utc_hour = None
                if ts_list[i] is not None:
                    utc_hour = datetime.fromtimestamp(float(ts_list[i]), tz=timezone.utc).hour
                events.append({
                    "depth": cur_cold,
                    "start_round_idx": cur_start_idx + 1,
                    "end_round_idx": r_idx,
                    "resolving_crash": round(c, 2),
                    "utc_hour": utc_hour,
                    "pre_10x_gap": (cur_start_idx - last_10x) if last_10x is not None else None,
                    "pre_50x_gap": (cur_start_idx - last_50x) if last_50x is not None else None,
                    "pre_100x_gap": (cur_start_idx - last_100x) if last_100x is not None else None,
                    "pre_onset_rsi14": round(pre_rsi, 2) if pre_rsi is not None else None,
                    "pre_onset_macd_hist": round(pre_macd, 4) if pre_macd is not None else None,
                    "step_trace_sample": step_trace[:5] + (step_trace[-3:] if len(step_trace) > 5 else []),
                })
            cur_cold = 0

        if c >= 10.0:
            last_10x = i
        if c >= 50.0:
            last_50x = i
        if c >= 100.0:
            last_100x = i

    if cur_cold > 0:
        hist_all[cur_cold] += 1

    hits_2x = sum(1 for c in crashes if c >= 2.0)
    p_ge2 = hits_2x / float(max(1, n))

    r_status = radar.get_status()
    rho1, rho_z = lag1_autocorrelation([float(g) for g in getattr(radar, "_arrival_gaps_rounds", [])])

    geo_bench = geometric_cold_tail_probabilities(p_ge2=p_ge2, horizons=(10000, 50000, n, 105539, 250000))
    n_key = str(max(1, int(n)))
    h_bench = geo_bench["per_horizon"].get(n_key, {})
    exp_12plus = next((d["expected_count"] for d in h_bench.get("depths", []) if d["m"] == 12), 0.0)
    exp_15plus = next((d["expected_count"] for d in h_bench.get("depths", []) if d["m"] == 15), 0.0)
    exp_17plus = next((d["expected_count"] for d in h_bench.get("depths", []) if d["m"] == 17), 0.0)
    obs_12 = len(events)
    obs_15 = sum(1 for ev in events if ev["depth"] >= 15)
    obs_17 = sum(1 for ev in events if ev["depth"] >= 17)
    geometric_crosscheck = {
        "rounds": n,
        "expected_max_cold": h_bench.get("expected_max_cold", 0.0),
        "observed_max_cold": max(hist_all.keys(), default=0),
        "expected_12plus": exp_12plus,
        "observed_12plus": obs_12,
        "z_12plus_poisson": round((obs_12 - exp_12plus) / math.sqrt(max(1e-9, exp_12plus)), 3) if exp_12plus > 0 else 0.0,
        "expected_15plus": exp_15plus,
        "observed_15plus": obs_15,
        "expected_17plus": exp_17plus,
        "observed_17plus": obs_17,
        "radar_counter_audit": {
            "events_12plus_count": r_status.get("events_12plus_count"),
            "last_12plus_round_idx": r_status.get("last_12plus_round_idx"),
            "rounds_since_12plus": r_status.get("rounds_since_12plus"),
            "active_rounds_since_12plus": r_status.get("active_rounds_since_12plus"),
            "active_gaps_n": r_status.get("arrival_gap_stats_rounds", {}).get("n", 0),
            "within_segment_gaps_n": r_status.get("within_segment_arrival_gap_stats_rounds", {}).get("n", 0),
        },
    }

    hr_counts = Counter(ev["utc_hour"] for ev in events if ev.get("utc_hour") is not None)
    n_hr = sum(hr_counts.values())
    hr_chi2 = 0.0
    if n_hr >= 24:
        exp_h = n_hr / 24.0
        hr_chi2 = sum(((hr_counts.get(h, 0) - exp_h) ** 2) / exp_h for h in range(24))

    return {
        "total_rounds": n,
        "empirical_p_ge2": round(p_ge2, 5),
        "empirical_q_lt2": round(1.0 - p_ge2, 5),
        "max_cold_observed": max(hist_all.keys(), default=0),
        "radar_summary": r_status,
        "geometric_crosscheck": geometric_crosscheck,
        "arrival_gap_acf1": round(rho1, 4),
        "arrival_gap_acf1_z": round(rho_z, 2),
        "utc_hour_distribution": {str(h): hr_counts.get(h, 0) for h in range(24)},
        "utc_hour_chi2_23dof": round(hr_chi2, 2),
        "tail_depth_counts_12plus": {str(k): hist_all[k] for k in sorted(hist_all) if k >= 12},
        "events_12plus": events,
        "theoretical_benchmark": geo_bench,
    }


def _build_protection_ledger(
    initial_principal: float,
    min_working_runway_kes: float,
    tiered_shield: bool,
    promote_permanent_24h: bool,
) -> CapitalProtectionLedger:
    """Instantiate CapitalProtectionLedger while filtering kwargs to match cockpit_config's signature."""
    desired: Dict[str, Any] = {
        "initial_principal": initial_principal,
        "shield_enabled": True,
        "shield_trigger_mult": 2.0,
        "retention_enabled": True,
        "retain_fraction": 0.75,
        "window_sec": 86400.0,
        "vault_frac": 0.50,
        "p2_frac": 0.25,
        "shield_tiers_enabled": tiered_shield,
        "min_working_runway_kes": min_working_runway_kes,
        "promote_expired_to_permanent": promote_permanent_24h,
    }
    try:
        sig = inspect.signature(CapitalProtectionLedger.__init__)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if accepts_var_kw:
            filtered = desired
        else:
            filtered = {k: v for k, v in desired.items() if k in params and k != "self"}
        return CapitalProtectionLedger(**filtered)
    except (TypeError, ValueError):
        return CapitalProtectionLedger(initial_principal=initial_principal)


def _settle_ledger_cycle(
    ledger: CapitalProtectionLedger,
    gross_win_payout: float,
    cum_seq_spent: float,
    ts_epoch: Optional[float],
) -> Dict[str, float]:
    """Call record_cycle_settlement across cockpit_config versions and compute canonical cycle PnL."""
    fallback_net = float(gross_win_payout) - float(cum_seq_spent)
    try:
        sig = inspect.signature(ledger.record_cycle_settlement)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: Dict[str, Any] = {}
        if "ts_epoch" in params or accepts_var_kw:
            kwargs["ts_epoch"] = ts_epoch
        if "enforce_pure_surplus_split" in params or accepts_var_kw:
            kwargs["enforce_pure_surplus_split"] = True
        res = ledger.record_cycle_settlement(gross_win_payout, cum_seq_spent, **kwargs)
        if isinstance(res, dict) and "net_cycle_pnl" in res:
            return {"net_cycle_pnl": float(res["net_cycle_pnl"])}
    except TypeError:
        pass
    return {"net_cycle_pnl": fallback_net}


def _resolve_m_safe(
    balance: float,
    unit: float,
    obs_max_cold: int,
    T_entry: int,
    max_wallet_balance: float,
) -> int:
    """Resolve adaptive M ceiling safely even if older cockpit_config omits optional kwargs."""
    desired: Dict[str, Any] = {
        "balance": balance,
        "unit": unit,
        "obs_max_cold": obs_max_cold,
        "T_entry": T_entry,
        "prioritize_m16": True,
        "m_default": 16,
        "extend_17_18": True,
        "buffer_steps": 2,
        "retained_cushion": 0.0,
        "max_wallet_balance": max_wallet_balance,
    }
    try:
        sig = inspect.signature(resolve_adaptive_m_ceiling)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        filtered = desired if accepts_var_kw else {k: v for k, v in desired.items() if k in params}
        m_cand, _ = resolve_adaptive_m_ceiling(**filtered)
        return int(m_cand)
    except TypeError:
        m_cand, _ = resolve_adaptive_m_ceiling(balance, unit, obs_max_cold, T_entry)
        return int(m_cand)


def _simulate_hardened_arm(
    records: Sequence[Dict[str, Any]],
    initial_principal: float,
    base_unit: float,
    gap_censor_sec: float,
    base_T_entry: int = 4,
    tiered_shield: bool = True,
    promote_permanent_24h: bool = True,
    enable_24h_brake: bool = True,
    initial_obs_max_cold: int = 15,
) -> Dict[str, Any]:
    """Run a strictly causal hardened simulation arm (Arm B or Arm B+ / capital-tier probe)."""
    bal = float(initial_principal)
    unit = float(base_unit)
    m16_runway = ((2 ** 16) - 1) * base_unit
    ledger = _build_protection_ledger(
        initial_principal=initial_principal,
        min_working_runway_kes=m16_runway if initial_principal >= m16_runway else 0.0,
        tiered_shield=tiered_shield,
        promote_permanent_24h=promote_permanent_24h,
    )
    radar = DeepColdRadar(
        initial_obs_max_cold=initial_obs_max_cold,
        gap_censor_sec=gap_censor_sec,
    )
    seq_active = False
    seq_step = 0
    seq_M = 16
    seq_spent = 0.0
    streak = 0
    stats: Dict[str, Any] = {
        "base_T_entry": int(base_T_entry),
        "cycles_completed": 0,
        "cycles_won": 0,
        "self_inflicted_net_loss_wins": 0,
        "worst_net_loss_on_win_kes": 0.0,
        "ceiling_breaks": 0,
        "rescaled_profit_upsizes": 0,
        "m16_uses": 0,
        "m17_uses": 0,
        "m18_uses": 0,
        "m17_plus_uses": 0,
        "shield_blocked_entries": 0,
        "drawdown_brake_triggers": 0,
        "max_drawdown": 0.0,
        "max_drawdown_pct": 0.0,
        "peak_eq": bal,
    }

    prev_ts: Optional[float] = None
    for i, rec in enumerate(records):
        c = float(rec["crash_multiplier"])
        ts_ep = rec.get("ts_epoch")
        gap_sec = (float(ts_ep) - prev_ts) if (ts_ep is not None and prev_ts is not None) else 5.0
        is_gap = gap_sec > gap_censor_sec
        if is_gap:
            streak = 0

        dc_st = radar.get_status()
        riskable, prot_snap = ledger.get_riskable_balance(bal)
        if not isinstance(prot_snap, dict):
            prot_snap = {}
        t_bump = int(dc_st.get("recommended_T_bump", 0))
        if enable_24h_brake and bool(prot_snap.get("rolling_24h_drawdown_brake_active", False)):
            t_bump = max(t_bump, 1)
            stats["drawdown_brake_triggers"] += 1
        T_cur = min(7, int(base_T_entry) + t_bump)

        bet = 0.0
        if seq_active:
            nom = unit * (2 ** seq_step)
            req = compute_loss_free_step_stake(
                cum_seq_spent=seq_spent,
                nominal_stake=nom,
                target_mult=2.0,
                min_target_profit=unit,
                min_stake=base_unit,
                integer_stakes_only=True,
                require_net_positive=True,
            )
            if bal >= req and seq_step < seq_M:
                bet = req
            else:
                _settle_ledger_cycle(ledger, 0.0, seq_spent, ts_epoch=ts_ep)
                stats["cycles_completed"] += 1
                stats["ceiling_breaks"] += 1
                seq_active = False
                seq_step = 0
                seq_spent = 0.0
        elif streak >= T_cur:
            m_cand = _resolve_m_safe(
                balance=riskable,
                unit=unit,
                obs_max_cold=int(dc_st.get("obs_max_cold", initial_obs_max_cold)),
                T_entry=T_cur,
                max_wallet_balance=bal,
            )
            if riskable >= unit * ((2 ** min(m_cand, 16)) - 1):
                seq_M = m_cand
                if seq_M >= 18:
                    stats["m18_uses"] += 1
                    stats["m17_plus_uses"] += 1
                elif seq_M == 17:
                    stats["m17_uses"] += 1
                    stats["m17_plus_uses"] += 1
                elif seq_M == 16:
                    stats["m16_uses"] += 1
                seq_active = True
                seq_step = 0
                seq_spent = 0.0
                bet = unit
            else:
                stats["shield_blocked_entries"] += 1

        if bet > 0.0:
            bal -= bet
            seq_spent += bet
            if c >= 2.0:
                gross = bet * 2.0
                bal += gross
                settle = _settle_ledger_cycle(ledger, gross, seq_spent, ts_epoch=ts_ep)
                stats["cycles_completed"] += 1
                stats["cycles_won"] += 1
                if settle["net_cycle_pnl"] < -1e-6:
                    stats["self_inflicted_net_loss_wins"] += 1
                    stats["worst_net_loss_on_win_kes"] = min(
                        stats["worst_net_loss_on_win_kes"], settle["net_cycle_pnl"]
                    )
                seq_active = False
                seq_step = 0
                seq_spent = 0.0
            else:
                seq_step += 1
                if seq_step >= seq_M:
                    _settle_ledger_cycle(ledger, 0.0, seq_spent, ts_epoch=ts_ep)
                    stats["cycles_completed"] += 1
                    stats["ceiling_breaks"] += 1
                    seq_active = False
                    seq_step = 0
                    seq_spent = 0.0

        stats["peak_eq"] = max(stats["peak_eq"], bal)
        cur_dd = stats["peak_eq"] - bal
        if cur_dd > stats["max_drawdown"]:
            stats["max_drawdown"] = cur_dd
            stats["max_drawdown_pct"] = 100.0 * cur_dd / max(1.0, stats["peak_eq"])

        streak = 0 if c >= 2.0 else (streak + 1)
        radar.observe(c, i + 1, ts_epoch=ts_ep, gap_sec=gap_sec)
        if ts_ep is not None:
            prev_ts = float(ts_ep)

    _, final_prot = ledger.get_riskable_balance(bal)
    if not isinstance(final_prot, dict):
        final_prot = {}
    final_prot.setdefault("total_balance", round(bal, 2))
    final_prot.setdefault("ring_fenced_principal", 0.0)
    final_prot.setdefault("rolling_24h_floor", 0.0)
    final_prot.setdefault("total_protected_floor", float(final_prot.get("rolling_24h_floor", 0.0)))
    final_prot.setdefault("riskable_balance", round(max(0.0, bal - float(final_prot["total_protected_floor"])), 2))
    final_prot.setdefault("principal_shield_active", False)
    final_prot.setdefault("shield_tier", "NONE")
    final_prot.setdefault("rolling_24h_window_floor", float(final_prot.get("rolling_24h_floor", 0.0)))

    stats["ending_equity"] = round(bal, 2)
    stats["max_drawdown"] = round(stats["max_drawdown"], 2)
    stats["max_drawdown_pct"] = round(stats["max_drawdown_pct"], 2)
    stats["protection_ledger_final"] = final_prot
    return stats


def simulate_before_vs_after_stress(
    records: Sequence[Dict[str, Any]],
    initial_principal: float = 80000.0,
    base_unit: float = 1.0,
    gap_censor_sec: float = DEFAULT_GAP_CENSOR_SEC,
) -> Dict[str, Any]:
    """
    Strictly causal walk-forward Before vs. After comparison on identical sequences:
      - Arm A (Legacy Configured Behavior)
      - Arm B (Hardened Baseline T=4)
      - Arm B+ (Optimized Drawdown-Hardened & Capital-Protected T=5)
    """
    n = len(records)

    bal_a = float(initial_principal)
    unit_a = float(base_unit)
    seq_active_a = False
    seq_step_a = 0
    seq_spent_a = 0.0
    streak_a = 0
    stats_a = {
        "cycles_completed": 0,
        "cycles_won": 0,
        "self_inflicted_net_loss_wins": 0,
        "worst_net_loss_on_win_kes": 0.0,
        "ceiling_breaks": 0,
        "rescaled_profit_upsizes": 0,
        "vault_bank": 0.0,
        "max_drawdown": 0.0,
        "max_drawdown_pct": 0.0,
        "peak_eq": bal_a,
    }

    prev_ts: Optional[float] = None
    for rec in records:
        c = float(rec["crash_multiplier"])
        ts_ep = rec.get("ts_epoch")
        gap_sec = (float(ts_ep) - prev_ts) if (ts_ep is not None and prev_ts is not None) else 5.0
        if gap_sec > gap_censor_sec:
            streak_a = 0

        T_a, M_a = 4, 12
        if not seq_active_a and bal_a >= initial_principal * 1.25:
            new_u = min(10.0, max(unit_a, math.floor(bal_a / initial_principal) * base_unit))
            if new_u > unit_a:
                unit_a = new_u
                stats_a["rescaled_profit_upsizes"] += 1

        bet_a = 0.0
        if seq_active_a:
            nom_a = unit_a * (2 ** seq_step_a)
            if seq_step_a >= 4:
                nom_a = math.floor(nom_a * 0.85)
            if bal_a >= nom_a and seq_step_a < M_a:
                bet_a = nom_a
        elif streak_a >= T_a and bal_a >= unit_a:
            seq_active_a = True
            seq_step_a = 0
            seq_spent_a = 0.0
            bet_a = unit_a

        if bet_a > 0.0:
            bal_a -= bet_a
            seq_spent_a += bet_a
            if c >= 2.0:
                gross_a = bet_a * 2.0
                raw_net = gross_a - seq_spent_a
                skim_a = round(max(0.0, gross_a - bet_a) * 0.50, 2) if seq_step_a >= 4 else 0.0
                if skim_a > 0.0 and raw_net <= skim_a:
                    stats_a["vault_bank"] += skim_a
                    bal_a += (gross_a - skim_a)
                    eff_net = (gross_a - skim_a) - seq_spent_a
                else:
                    bal_a += gross_a
                    eff_net = raw_net
                stats_a["cycles_completed"] += 1
                stats_a["cycles_won"] += 1
                if eff_net < -1e-6:
                    stats_a["self_inflicted_net_loss_wins"] += 1
                    stats_a["worst_net_loss_on_win_kes"] = min(stats_a["worst_net_loss_on_win_kes"], eff_net)
                seq_active_a = False
                seq_step_a = 0
                seq_spent_a = 0.0
            else:
                seq_step_a += 1
                if seq_step_a >= M_a or bal_a < unit_a:
                    stats_a["cycles_completed"] += 1
                    stats_a["ceiling_breaks"] += 1
                    seq_active_a = False
                    seq_step_a = 0
                    seq_spent_a = 0.0

        eq_a = bal_a + stats_a["vault_bank"]
        stats_a["peak_eq"] = max(stats_a["peak_eq"], eq_a)
        cur_dd_a = stats_a["peak_eq"] - eq_a
        if cur_dd_a > stats_a["max_drawdown"]:
            stats_a["max_drawdown"] = cur_dd_a
            stats_a["max_drawdown_pct"] = 100.0 * cur_dd_a / max(1.0, stats_a["peak_eq"])

        streak_a = 0 if c >= 2.0 else (streak_a + 1)
        if ts_ep is not None:
            prev_ts = float(ts_ep)

    stats_a["ending_equity"] = round(bal_a + stats_a["vault_bank"], 2)
    stats_a["ending_active_balance"] = round(bal_a, 2)
    stats_a["max_drawdown"] = round(stats_a["max_drawdown"], 2)
    stats_a["max_drawdown_pct"] = round(stats_a["max_drawdown_pct"], 2)

    stats_b = _simulate_hardened_arm(
        records,
        initial_principal=initial_principal,
        base_unit=base_unit,
        gap_censor_sec=gap_censor_sec,
        base_T_entry=4,
        tiered_shield=False,
        promote_permanent_24h=False,
        enable_24h_brake=False,
    )
    stats_b_plus = _simulate_hardened_arm(
        records,
        initial_principal=initial_principal,
        base_unit=base_unit,
        gap_censor_sec=gap_censor_sec,
        base_T_entry=5,
        tiered_shield=True,
        promote_permanent_24h=True,
        enable_24h_brake=True,
    )

    tier_150k = _simulate_hardened_arm(
        records,
        initial_principal=150000.0,
        base_unit=base_unit,
        gap_censor_sec=gap_censor_sec,
        base_T_entry=5,
        tiered_shield=True,
        promote_permanent_24h=True,
        enable_24h_brake=True,
        initial_obs_max_cold=17,
    )
    tier_285k = _simulate_hardened_arm(
        records,
        initial_principal=285000.0,
        base_unit=base_unit,
        gap_censor_sec=gap_censor_sec,
        base_T_entry=5,
        tiered_shield=True,
        promote_permanent_24h=True,
        enable_24h_brake=True,
        initial_obs_max_cold=18,
    )

    return {
        "rounds_simulated": n,
        "initial_principal": initial_principal,
        "arm_a_legacy": stats_a,
        "arm_b_hardened": stats_b,
        "arm_b_plus_optimized": stats_b_plus,
        "capital_tier_matrix": {
            "m16_required_kes": 65535.0 * base_unit,
            "m17_required_kes": 131071.0 * base_unit,
            "m18_required_kes": 262143.0 * base_unit,
            "80k_arm_b_plus": {
                "m16_uses": stats_b_plus["m16_uses"],
                "m17_uses": stats_b_plus["m17_uses"],
                "m18_uses": stats_b_plus["m18_uses"],
                "max_drawdown": stats_b_plus["max_drawdown"],
            },
            "150k_m17_tier": {
                "m16_uses": tier_150k["m16_uses"],
                "m17_uses": tier_150k["m17_uses"],
                "m18_uses": tier_150k["m18_uses"],
                "ending_equity": tier_150k["ending_equity"],
                "max_drawdown": tier_150k["max_drawdown"],
            },
            "285k_m18_tier": {
                "m16_uses": tier_285k["m16_uses"],
                "m17_uses": tier_285k["m17_uses"],
                "m18_uses": tier_285k["m18_uses"],
                "ending_equity": tier_285k["ending_equity"],
                "max_drawdown": tier_285k["max_drawdown"],
            },
        },
    }


def build_markdown_report(report: Dict[str, Any]) -> str:
    dc = report["deep_cold_forensics"]
    sim = report["before_vs_after_stress"]
    ta = report["terminal_log_audit"]
    arm_a = sim["arm_a_legacy"]
    arm_b = sim["arm_b_hardened"]
    arm_bp = sim["arm_b_plus_optimized"]
    prot_b = arm_b["protection_ledger_final"]
    prot_bp = arm_bp["protection_ledger_final"]
    rs = dc["radar_summary"]
    geo = dc.get("geometric_crosscheck", {})
    tiers = sim.get("capital_tier_matrix", {})
    lines = [
        "# Deep Cold Ceiling Break & Loss-Free Recovery Forensics",
        "",
        f"- **Source Mode (Historical Archive)**: `{report['source_mode']}` ({dc['total_rounds']:,} rounds)",
        f"- **Terminal Log Attached**: `{ta.get('terminal_log_present')}` (`{ta.get('lines_parsed', 0)}` lines parsed; paths=`{ta.get('paths', [])}`)",
        f"- **Empirical `>= 2.0x` Hit Rate**: `{dc['empirical_p_ge2']:.5f}` (`q = {dc['empirical_q_lt2']:.5f}`)",
        f"- **Max Consecutive `< 2.0x` Observed**: `{dc['max_cold_observed']}` (Geometric IID E[max] = `{geo.get('expected_max_cold', 0.0):.2f}`)",
        f"- **12+ Cold Events**: `{rs.get('events_12plus_count', 0)}` observed vs `{geo.get('expected_12plus', 0.0):.2f}` IID expected (`z={geo.get('z_12plus_poisson', 0.0):+.2f}`); histogram = `{dc['tail_depth_counts_12plus']}`",
        f"- **Radar Continuity Audit**: `last_12plus_round_idx={rs.get('last_12plus_round_idx')}`, `rounds_since_12plus={rs.get('rounds_since_12plus')}`, active gaps `n={rs.get('arrival_gap_stats_rounds', {}).get('n', 0)}` (within-segment `n={rs.get('within_segment_arrival_gap_stats_rounds', {}).get('n', 0)}`)",
        "",
    ]

    if ta.get("terminal_log_present"):
        lines.extend([
            "## Verified Scraper Terminal Log Forensics",
            "",
            f"- **Timestamps**: `{ta.get('first_timestamp')}` .. `{ta.get('last_timestamp')}` | **Rounds**: `{ta.get('round_range')}` (`{ta.get('crashes_logged_count', 0):,}` crashes logged, max cold `{ta.get('max_cold_observed_in_log', 0)}`)",
            f"- **Sequence Contracts Locked**: `{len(ta.get('sequence_contracts_locked', []))}` contracts",
            f"- **Net-Loss Win Cycles**: `{ta.get('net_loss_win_events_count', 0)}`",
            f"- **Ceiling Break Cycles**: `{ta.get('ceiling_break_events_count', 0)}`",
            f"- **ChaosStepAdv Dampens**: `{ta.get('chaos_dampen_count', 0)}` | **Injector Max-Bet Blocks**: `{len(ta.get('injector_silent_cap_hits', []))}`",
            f"- **Phantom Vault/P2/ProfitCushion Skims While in Deficit**: `{ta.get('phantom_skims_on_deficit_count', 0)}` events (`{ta.get('phantom_skims_total_kes', 0.0):,.2f} KES`)",
            f"- **Overload Gate Active Mentions**: `{ta.get('overload_gate_mentions', 0)}` (`class 8 ratio = {ta.get('overload_class8_ratio_range')}`)",
            "",
        ])
        for sq in ta.get("sequences_reconstructed", [])[:25]:
            lines.append(
                f"  - Cycle #{sq['sequence_id']} (`{sq['status']}`, T={sq['T']}, M={sq['M']}, N={sq['N']}): "
                f"{len(sq['steps'])} steps (`#{sq['steps'][0]['round_idx']}..#{sq['steps'][-1]['round_idx']}`), "
                f"Lost Prior={sq['cum_p1_spent_kes']:,.2f} KES, Win Payout={sq['win_payout_kes']:,.2f} KES, "
                f"Net Cycle PnL={sq['net_cycle_pnl_kes']:+,.2f} KES, Skims={sq['skims_on_close_kes']}"
            )
        lines.append("")

    lines.extend([
        "## Before vs. After Architecture Walk-Forward Stress Comparison",
        "",
        "| Metric | Arm A (Legacy T=4/M=12 + Dampen + Gross Skim) | Arm B (Hardened T=4/M=16) | Arm B+ (Hardened T=5 + 24h Brake + Tiered Shield) |",
        "| --- | ---: | ---: | ---: |",
        f"| Initial Principal (KES) | {sim['initial_principal']:,.2f} | {sim['initial_principal']:,.2f} | {sim['initial_principal']:,.2f} |",
        f"| Ending Equity (KES) | {arm_a['ending_equity']:,.2f} | {arm_b['ending_equity']:,.2f} | {arm_bp['ending_equity']:,.2f} |",
        f"| Ceiling Breaks | {arm_a['ceiling_breaks']} | {arm_b['ceiling_breaks']} | {arm_bp['ceiling_breaks']} |",
        f"| Winning Steps Settling at Net Loss | {arm_a['self_inflicted_net_loss_wins']} ({arm_a['worst_net_loss_on_win_kes']:.2f} KES) | {arm_b['self_inflicted_net_loss_wins']} | {arm_bp['self_inflicted_net_loss_wins']} |",
        f"| Profit-Driven Stake Upsizes | {arm_a['rescaled_profit_upsizes']} | {arm_b['rescaled_profit_upsizes']} | {arm_bp['rescaled_profit_upsizes']} |",
        f"| Max Equity Drawdown (KES) | {arm_a['max_drawdown']:,.2f} | {arm_b['max_drawdown']:,.2f} | {arm_bp['max_drawdown']:,.2f} |",
        f"| Principal Shield Locked | N/A | active={prot_b.get('principal_shield_active', False)} ({float(prot_b.get('ring_fenced_principal', 0.0)):,.2f} KES) | active={prot_bp.get('principal_shield_active', False)} [{prot_bp.get('shield_tier', 'NONE')}] ({float(prot_bp.get('ring_fenced_principal', 0.0)):,.2f} KES) |",
        f"| Retained Profit Floor (24h / Perm) | 0.00 | {float(prot_b.get('rolling_24h_floor', 0.0)):,.2f} KES | {float(prot_bp.get('rolling_24h_floor', 0.0)):,.2f} KES (24h={float(prot_bp.get('rolling_24h_window_floor', 0.0)):,.2f}) |",
        f"| Total Protected Floor | 0.00 | {float(prot_b.get('total_protected_floor', 0.0)):,.2f} KES | {float(prot_bp.get('total_protected_floor', 0.0)):,.2f} KES |",
        "",
        "## Capital-Gated M=16 / 17 / 18 Solvency Matrix (1u = 1.0 KES)",
        "",
        f"- **M=16 Required (`2^16 - 1`)**: `{tiers.get('m16_required_kes', 65535.0):,.2f} KES` -> 80k Arm B+ M=16 uses=`{tiers.get('80k_arm_b_plus', {}).get('m16_uses', 0)}`, M=17+=`{tiers.get('80k_arm_b_plus', {}).get('m17_uses', 0)}`",
        f"- **M=17 Required (`2^17 - 1`)**: `{tiers.get('m17_required_kes', 131071.0):,.2f} KES` -> 150k tier M=17 uses=`{tiers.get('150k_m17_tier', {}).get('m17_uses', 0)}`, ending=`{tiers.get('150k_m17_tier', {}).get('ending_equity', 0.0):,.2f} KES`",
        f"- **M=18 Required (`2^18 - 1`)**: `{tiers.get('m18_required_kes', 262143.0):,.2f} KES` -> 285k tier M=18 uses=`{tiers.get('285k_m18_tier', {}).get('m18_uses', 0)}`, ending=`{tiers.get('285k_m18_tier', {}).get('ending_equity', 0.0):,.2f} KES`",
    ])
    return "\n".join(lines)


def _main() -> None:
    parser = argparse.ArgumentParser(description="Deep Cold Streak (m>=12) & Loss-Free Recovery Forensics")
    parser.add_argument("--archive", type=str, default=os.path.join("round_data", "all_rounds.jsonl"))
    parser.add_argument("--rounds-dir", type=str, default="round_data")
    parser.add_argument(
        "--terminal-log",
        type=str,
        default="auto",
        help="Single path, comma-separated paths, or 'auto' (checks C:\\Users\\HP\\Desktop\\f-16\\scraper.log + local logs)",
    )
    parser.add_argument("--principal", type=float, default=80000.0)
    parser.add_argument("--out-dir", type=str, default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs"))
    args = parser.parse_args()

    records, source_mode = load_round_records(archive_path=args.archive, rounds_dir=args.rounds_dir)
    term_audit = parse_terminal_log(args.terminal_log)
    dc_stats = analyze_deep_cold_events(records)
    stress = simulate_before_vs_after_stress(records, initial_principal=args.principal)

    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_mode": source_mode,
        "terminal_log_audit": term_audit,
        "deep_cold_forensics": dc_stats,
        "before_vs_after_stress": stress,
    }

    os.makedirs(args.out_dir, exist_ok=True)
    json_out = os.path.join(args.out_dir, "deep_cold_forensics_report.json")
    md_out = os.path.join(args.out_dir, "deep_cold_forensics_report.md")
    with open(json_out, "w", encoding="utf-8") as jf:
        json.dump(report, jf, indent=2)
    with open(md_out, "w", encoding="utf-8") as mf:
        mf.write(build_markdown_report(report))

    final_prot = stress["arm_b_plus_optimized"].get("protection_ledger_final", {})
    print(json.dumps({
        "source_mode": source_mode,
        "rounds_analyzed": dc_stats["total_rounds"],
        "max_cold_observed": dc_stats["max_cold_observed"],
        "rounds_since_12plus": dc_stats["radar_summary"]["rounds_since_12plus"],
        "terminal_log_present": term_audit.get("terminal_log_present", False),
        "terminal_log_paths": term_audit.get("paths", []),
        "terminal_net_loss_wins": term_audit.get("net_loss_win_events_count", 0),
        "terminal_ceiling_breaks": term_audit.get("ceiling_break_events_count", 0),
        "terminal_phantom_skims_kes": term_audit.get("phantom_skims_total_kes", 0.0),
        "arm_a_legacy_max_dd": stress["arm_a_legacy"]["max_drawdown"],
        "arm_b_hardened_max_dd": stress["arm_b_hardened"]["max_drawdown"],
        "arm_b_plus_max_dd": stress["arm_b_plus_optimized"]["max_drawdown"],
        "arm_b_plus_ending_eq": stress["arm_b_plus_optimized"]["ending_equity"],
        "arm_b_plus_protected_floor": float(final_prot.get("total_protected_floor", 0.0)),
        "report_json": json_out,
        "report_md": md_out,
    }, indent=2))


if __name__ == "__main__":
    _main()