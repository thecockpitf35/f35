#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Whale Pattern Analysis — Aviator top-bet samples
================================================
Reads scraper round history (round_data/all_rounds.jsonl or --data paths) and
studies large-stake ("whale") activity for copy-trade intelligence.

Whale definition (configurable):
  stake >= --min-stake (default 30_000 KES)

Each bets_list_sample entry (top ~50) may contain:
  { bet, cashout_mult, win_amount, player_id? }

player_id is the masked handle (e.g. 2***5). Older data may lack it; the
script still analyses stake-level footprints and round-level whale presence.

Outputs under --out (default analysis_report/):
  whale_pattern_report.json
  whale_pattern_report.txt
  whale_players_summary.json
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _f(x, default=0.0) -> float:
    try:
        if x is None:
            return default
        return float(x)
    except (TypeError, ValueError):
        return default


def _mean(xs: List[float]) -> Optional[float]:
    return round(statistics.mean(xs), 4) if xs else None


def _median(xs: List[float]) -> Optional[float]:
    return round(statistics.median(xs), 4) if xs else None


def _stdev(xs: List[float]) -> Optional[float]:
    if len(xs) < 2:
        return None
    return round(statistics.pstdev(xs), 4)


def _pct(xs: List[float], p: float) -> Optional[float]:
    if not xs:
        return None
    ys = sorted(xs)
    k = (len(ys) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(ys[int(k)], 4)
    return round(ys[f] * (c - k) + ys[c] * (k - f), 4)


def discover_data_paths(explicit: List[str]) -> List[Path]:
    if explicit:
        return [Path(p) for p in explicit]
    roots = [
        Path("round_data"),
        Path("data"),
        Path("."),
        Path("/home/workdir/artifacts/round_data"),
        Path("/home/workdir/artifacts"),
    ]
    names = [
        "all_rounds.jsonl",
        "rounds.jsonl",
        "rounds.json",
        "all_rounds.json",
    ]
    found: List[Path] = []
    for root in roots:
        if not root.exists():
            continue
        for n in names:
            p = root / n
            if p.is_file() and p.stat().st_size > 0:
                found.append(p)
        # also any *.jsonl under round_data
        if root.name == "round_data" or (root / "round_data").exists():
            rd = root if root.name == "round_data" else root / "round_data"
            for p in sorted(rd.glob("*.jsonl")):
                if p not in found and p.stat().st_size > 0:
                    found.append(p)
    # de-dupe
    out, seen = [], set()
    for p in found:
        rp = str(p.resolve()) if p.exists() else str(p)
        if rp not in seen:
            seen.add(rp)
            out.append(p)
    return out


def load_rounds(paths: List[Path]) -> List[dict]:
    rounds: List[dict] = []
    seen_keys = set()
    for path in paths:
        if not path.exists():
            print(f"  skip missing: {path}")
            continue
        print(f"Loading {path} ...")
        if path.suffix == ".json" and path.name.endswith(".json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
                rows = data if isinstance(data, list) else data.get("rounds") or data.get("data") or []
            except Exception as e:
                print(f"  fail json: {e}")
                continue
            for o in rows:
                if not isinstance(o, dict):
                    continue
                key = (o.get("round_number"), o.get("timestamp") or o.get("round_end_time"))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                rounds.append(o)
            continue
        # jsonl
        n_new = 0
        with path.open(encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                if not isinstance(o, dict):
                    continue
                key = (o.get("round_number"), o.get("timestamp") or o.get("round_end_time"))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                rounds.append(o)
                n_new += 1
        print(f"  +{n_new} new | unique total: {len(rounds)}")
    # chronological
    def sort_key(o):
        rn = o.get("round_number")
        try:
            rn = int(rn)
        except Exception:
            rn = 0
        ts = o.get("round_end_time") or o.get("timestamp") or ""
        return (rn, str(ts))

    rounds.sort(key=sort_key)
    return rounds


# ---------------------------------------------------------------------------
# Domain
# ---------------------------------------------------------------------------

@dataclass
class WhaleBet:
    round_idx: int
    round_number: Any
    crash: float
    stake: float
    cashout_mult: float
    win_amount: float
    player_id: Optional[str]
    won: bool
    ts: str = ""


@dataclass
class PlayerSession:
    player_id: str
    bets: List[WhaleBet] = field(default_factory=list)

    def add(self, b: WhaleBet):
        self.bets.append(b)


def is_win(bet: dict, crash: float) -> bool:
    """Win if cashout recorded > 0 and (implicitly) before crash, or win_amount > 0."""
    co = _f(bet.get("cashout_mult"))
    win = _f(bet.get("win_amount"))
    if win > 0:
        return True
    if co > 0 and crash > 0 and co <= crash + 1e-9:
        return True
    if co > 0 and win == 0 and crash >= co:
        return True
    return False


def extract_whale_bets(round_obj: dict, idx: int, min_stake: float) -> List[WhaleBet]:
    crash = _f(round_obj.get("crash_multiplier") or round_obj.get("crash") or round_obj.get("multiplier"))
    ts = str(round_obj.get("round_end_time") or round_obj.get("timestamp") or "")
    rn = round_obj.get("round_number")
    out: List[WhaleBet] = []
    sample = round_obj.get("bets_list_sample") or round_obj.get("bets_list") or []
    if not isinstance(sample, list):
        return out
    for b in sample:
        if not isinstance(b, dict):
            continue
        stake = _f(b.get("bet") or b.get("stake"))
        if stake < min_stake:
            continue
        co = _f(b.get("cashout_mult") or b.get("cashout") or b.get("x"))
        win_amt = _f(b.get("win_amount") or b.get("win"))
        pid = b.get("player_id") or b.get("player") or b.get("username") or b.get("name")
        if isinstance(pid, str):
            pid = pid.strip() or None
        else:
            pid = None
        won = is_win(b, crash)
        # consistency: if win_amount positive force won
        if win_amt > 0:
            won = True
        out.append(
            WhaleBet(
                round_idx=idx,
                round_number=rn,
                crash=crash,
                stake=stake,
                cashout_mult=co,
                win_amount=win_amt,
                player_id=pid,
                won=won,
                ts=ts,
            )
        )
    return out


def streak_stats(outcomes: List[bool]) -> Dict[str, Any]:
    """outcomes True=win False=loss in chronological order for one player."""
    if not outcomes:
        return {}
    losses_before_win: List[int] = []
    run = 0
    loss_runs: List[int] = []
    win_runs: List[int] = []
    cur_loss = 0
    cur_win = 0
    for o in outcomes:
        if o:
            if cur_loss > 0:
                loss_runs.append(cur_loss)
                losses_before_win.append(cur_loss)
            cur_loss = 0
            cur_win += 1
        else:
            if cur_win > 0:
                win_runs.append(cur_win)
            cur_win = 0
            cur_loss += 1
    if cur_loss > 0:
        loss_runs.append(cur_loss)
    if cur_win > 0:
        win_runs.append(cur_win)
    return {
        "n": len(outcomes),
        "wins": sum(1 for o in outcomes if o),
        "losses": sum(1 for o in outcomes if not o),
        "win_rate": round(sum(1 for o in outcomes if o) / len(outcomes), 4),
        "mean_losses_before_win": _mean(losses_before_win),
        "median_losses_before_win": _median(losses_before_win),
        "max_loss_run": max(loss_runs) if loss_runs else 0,
        "mean_loss_run": _mean([float(x) for x in loss_runs]),
        "mean_win_run": _mean([float(x) for x in win_runs]),
        "loss_runs_sample": loss_runs[:30],
    }


def cumulative_loss_before_wins(bets: List[WhaleBet]) -> Dict[str, Any]:
    """Per win: how much stake was lost in the preceding loss streak."""
    amounts: List[float] = []
    n_attempts: List[int] = []
    pending_loss = 0.0
    pending_n = 0
    for b in bets:
        if b.won:
            amounts.append(pending_loss)
            n_attempts.append(pending_n)
            pending_loss = 0.0
            pending_n = 0
        else:
            pending_loss += b.stake
            pending_n += 1
    return {
        "mean_cum_loss_before_win": _mean(amounts),
        "median_cum_loss_before_win": _median(amounts),
        "mean_attempts_before_win": _mean([float(x) for x in n_attempts]),
        "median_attempts_before_win": _median([float(x) for x in n_attempts]),
        "n_completed_cycles": len(amounts),
    }


def cashout_target_stats(bets: List[WhaleBet]) -> Dict[str, Any]:
    targets = [b.cashout_mult for b in bets if b.cashout_mult > 0]
    win_targets = [b.cashout_mult for b in bets if b.won and b.cashout_mult > 0]
    # salvage: after >=2 losses, next win target lower than prior win targets mean
    return {
        "n_with_cashout": len(targets),
        "mean_cashout_target": _mean(targets),
        "median_cashout_target": _median(targets),
        "p25_cashout": _pct(targets, 25),
        "p75_cashout": _pct(targets, 75),
        "mean_winning_cashout": _mean(win_targets),
        "stdev_cashout": _stdev(targets),
    }


def detect_target_trim(bets: List[WhaleBet], min_loss_streak: int = 2) -> Dict[str, Any]:
    """
    After a loss streak >= min_loss_streak, if the next cashout target is lower
    than the player's recent winning targets, count as salvage trim.
    """
    recent_win_targets: Deque[float] = deque(maxlen=5)
    loss_streak = 0
    trim_events = 0
    trim_deltas: List[float] = []
    for b in bets:
        if b.won:
            if loss_streak >= min_loss_streak and b.cashout_mult > 0 and recent_win_targets:
                ref = statistics.mean(recent_win_targets)
                if b.cashout_mult < ref * 0.9:
                    trim_events += 1
                    trim_deltas.append(ref - b.cashout_mult)
            if b.cashout_mult > 0:
                recent_win_targets.append(b.cashout_mult)
            loss_streak = 0
        else:
            loss_streak += 1
    return {
        "trim_events": trim_events,
        "mean_trim_delta_x": _mean(trim_deltas),
        "trim_rate_per_player_bets": round(trim_events / max(1, len(bets)), 4),
    }


# ---------------------------------------------------------------------------
# Game-state context when whales appear
# ---------------------------------------------------------------------------

def rolling_regime(crashes: List[float], i: int, window: int = 20) -> Dict[str, Any]:
    start = max(0, i - window)
    w = crashes[start:i]  # prior only (no leak)
    if not w:
        return {"n": 0}
    cold = sum(1 for c in w if c < 2.0)
    hot = sum(1 for c in w if c >= 10.0)
    purple = sum(1 for c in w if c >= 10.0)   # high
    pink = sum(1 for c in w if 2.0 <= c < 10.0)
    # current cold streak ending at i-1
    streak = 0
    for c in reversed(w):
        if c < 2.0:
            streak += 1
        else:
            break
    return {
        "n": len(w),
        "mean_crash": _mean(w),
        "median_crash": _median(w),
        "cold_rate": round(cold / len(w), 4),
        "hot_ge10_rate": round(hot / len(w), 4),
        "purple_ge10": purple,
        "pink_2_10": pink,
        "cold_streak_pre": streak,
        "last_crash": w[-1] if w else None,
        "max_crash_window": max(w) if w else None,
    }


# ---------------------------------------------------------------------------
# Main analysis
# ---------------------------------------------------------------------------

def analyse(rounds: List[dict], min_stake: float = 30000.0, lookback: int = 20) -> Dict[str, Any]:
    crashes = [
        _f(r.get("crash_multiplier") or r.get("crash") or r.get("multiplier"))
        for r in rounds
    ]

    # Per-round whale presence
    whale_counts: List[int] = []
    whale_stake_sums: List[float] = []
    first_detect_crashes: List[float] = []  # crash of round where whale_count goes 0-> >0
    presence_regimes: List[Dict[str, Any]] = []
    all_whale_bets: List[WhaleBet] = []
    by_player: Dict[str, List[WhaleBet]] = defaultdict(list)
    stake_footprints: Counter = Counter()  # exact stake sizes among whales

    prev_wc = 0
    for i, r in enumerate(rounds):
        wb = extract_whale_bets(r, i, min_stake)
        wc = len(wb)
        whale_counts.append(wc)
        whale_stake_sums.append(sum(b.stake for b in wb))
        all_whale_bets.extend(wb)
        for b in wb:
            stake_footprints[round(b.stake, 2)] += 1
            if b.player_id:
                by_player[b.player_id].append(b)
        if prev_wc == 0 and wc > 0:
            first_detect_crashes.append(crashes[i])
            presence_regimes.append(rolling_regime(crashes, i, lookback))
        prev_wc = wc

    # Anonymous / footprint mode: group by repeated exact stake (doubles 40k/60k pattern)
    # Only used when player_id coverage is thin
    id_coverage = sum(1 for b in all_whale_bets if b.player_id) / max(1, len(all_whale_bets))

    # Player-level reports
    player_reports = []
    for pid, bets in sorted(by_player.items(), key=lambda kv: -len(kv[1])):
        outcomes = [b.won for b in bets]
        stakes = [b.stake for b in bets]
        report = {
            "player_id": pid,
            "n_bets": len(bets),
            "n_rounds": len({b.round_idx for b in bets}),
            "mean_stake": _mean(stakes),
            "median_stake": _median(stakes),
            "total_staked": round(sum(stakes), 2),
            "total_won_amount": round(sum(b.win_amount for b in bets), 2),
            "outcomes": streak_stats(outcomes),
            "cum_loss_cycles": cumulative_loss_before_wins(bets),
            "cashout": cashout_target_stats(bets),
            "salvage_trim": detect_target_trim(bets),
            "multi_bet_rounds": _multi_bet_rounds(bets),
        }
        player_reports.append(report)

    player_reports.sort(key=lambda r: -r["n_bets"])

    # Round-level correlation: whale count vs next crash / current crash
    paired_crash = [(whale_counts[i], crashes[i]) for i in range(len(rounds)) if whale_counts[i] > 0]
    high_whale = [crashes[i] for i in range(len(rounds)) if whale_counts[i] >= 2]
    no_whale = [crashes[i] for i in range(len(rounds)) if whale_counts[i] == 0]
    # increase events
    increase_crash = []
    decrease_crash = []
    for i in range(1, len(whale_counts)):
        if whale_counts[i] > whale_counts[i - 1]:
            increase_crash.append(crashes[i])
        elif whale_counts[i] < whale_counts[i - 1]:
            decrease_crash.append(crashes[i])

    # Global whale bet outcome stats
    global_outcomes = [b.won for b in all_whale_bets]
    global_cashouts = [b.cashout_mult for b in all_whale_bets if b.cashout_mult > 0]

    # Purple/pink cluster: when last 5 history has >=2 ge10, whale intensity
    cluster_whale_counts = []
    noncluster_whale_counts = []
    for i in range(len(rounds)):
        hist = crashes[max(0, i - 5) : i]
        purple_cluster = sum(1 for c in hist if c >= 10.0) >= 2
        if purple_cluster:
            cluster_whale_counts.append(whale_counts[i])
        else:
            noncluster_whale_counts.append(whale_counts[i])

    summary = {
        "meta": {
            "n_rounds": len(rounds),
            "min_stake": min_stake,
            "lookback": lookback,
            "n_whale_bets": len(all_whale_bets),
            "n_rounds_with_whale": sum(1 for c in whale_counts if c > 0),
            "player_id_coverage": round(id_coverage, 4),
            "n_identified_players": len(by_player),
        },
        "presence": {
            "mean_whales_per_round": _mean([float(c) for c in whale_counts]),
            "mean_whales_when_present": _mean([float(c) for c in whale_counts if c > 0]),
            "mean_whale_stake_sum_when_present": _mean(
                [s for c, s in zip(whale_counts, whale_stake_sums) if c > 0]
            ),
            "crash_at_first_detect": {
                "mean": _mean(first_detect_crashes),
                "median": _median(first_detect_crashes),
                "stdev": _stdev(first_detect_crashes),
                "n": len(first_detect_crashes),
            },
            "regime_at_first_detect_agg": _aggregate_regimes(presence_regimes),
            "crash_when_whale_count_increases": {
                "mean": _mean(increase_crash),
                "median": _median(increase_crash),
                "stdev": _stdev(increase_crash),
                "n": len(increase_crash),
            },
            "crash_when_whale_count_decreases": {
                "mean": _mean(decrease_crash),
                "median": _median(decrease_crash),
                "stdev": _stdev(decrease_crash),
                "n": len(decrease_crash),
            },
            "mean_crash_with_whales": _mean([c for c, _ in [(crashes[i], whale_counts[i]) for i in range(len(rounds)) if whale_counts[i] > 0]]),
            "mean_crash_no_whales": _mean(no_whale),
            "mean_crash_multi_whale": _mean(high_whale),
            "purple_cluster_vs_whale_intensity": {
                "mean_whales_in_purple_cluster": _mean([float(x) for x in cluster_whale_counts]),
                "mean_whales_outside_cluster": _mean([float(x) for x in noncluster_whale_counts]),
            },
        },
        "global_whale_outcomes": streak_stats(global_outcomes),
        "global_cashout": {
            "mean": _mean(global_cashouts),
            "median": _median(global_cashouts),
            "stdev": _stdev(global_cashouts),
            "p25": _pct(global_cashouts, 25),
            "p75": _pct(global_cashouts, 75),
            "n": len(global_cashouts),
        },
        "top_stake_footprints": stake_footprints.most_common(15),
        "top_players": player_reports[:40],
        "copy_trade_hints": build_copy_trade_hints(
            player_reports, presence_regimes, first_detect_crashes, min_stake
        ),
    }
    return summary


def _multi_bet_rounds(bets: List[WhaleBet]) -> Dict[str, Any]:
    by_round: Dict[int, int] = Counter()
    for b in bets:
        by_round[b.round_idx] += 1
    multi = [n for n in by_round.values() if n >= 2]
    return {
        "rounds_with_2plus_bets": len(multi),
        "max_bets_same_round": max(by_round.values()) if by_round else 0,
        "mean_bets_when_multi": _mean([float(x) for x in multi]),
    }


def _aggregate_regimes(regimes: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not regimes:
        return {}
    keys = ["mean_crash", "cold_rate", "hot_ge10_rate", "cold_streak_pre", "purple_ge10", "pink_2_10"]
    out = {}
    for k in keys:
        vals = [float(r[k]) for r in regimes if r.get(k) is not None]
        out[k] = {"mean": _mean(vals), "median": _median(vals), "n": len(vals)}
    return out


def build_copy_trade_hints(
    player_reports: List[dict],
    presence_regimes: List[dict],
    first_detect_crashes: List[float],
    min_stake: float,
) -> Dict[str, Any]:
    """
    Conservative exploitation guidance — not financial advice.
    Favours confirmation filters over blind copy of whale size.
    """
    hints = []
    # Preferred players: enough samples, win rate not catastrophic, moderate loss runs
    good = []
    for p in player_reports:
        oc = p.get("outcomes") or {}
        if (p.get("n_bets") or 0) < 8:
            continue
        wr = oc.get("win_rate") or 0
        max_lr = oc.get("max_loss_run") or 99
        mean_lbw = oc.get("mean_losses_before_win")
        if wr >= 0.35 and max_lr <= 12:
            good.append(p)
        hints.append(
            f"Player {p['player_id']}: n={p['n_bets']} WR={wr} "
            f"mean_loss_before_win={mean_lbw} max_loss_run={max_lr} "
            f"mean_cashout={(p.get('cashout') or {}).get('mean_cashout_target')}"
        )

    regime_note = {}
    if presence_regimes:
        agg = _aggregate_regimes(presence_regimes)
        regime_note = {
            "typical_cold_streak_when_whales_appear": (agg.get("cold_streak_pre") or {}).get("mean"),
            "typical_prior_mean_crash": (agg.get("mean_crash") or {}).get("mean"),
            "typical_hot_ge10_rate_prior": (agg.get("hot_ge10_rate") or {}).get("mean"),
        }

    return {
        "principle": (
            "Do NOT mirror whale stake size. Use whale presence as a soft confirmation "
            "filter on top of your existing T/M gate. Prefer small unit probes only when "
            "multiple independent whales appear after a measured cold streak."
        ),
        "min_stake_threshold_used": min_stake,
        "preferred_players": [
            {
                "player_id": p["player_id"],
                "n_bets": p["n_bets"],
                "win_rate": (p.get("outcomes") or {}).get("win_rate"),
                "mean_losses_before_win": (p.get("outcomes") or {}).get("mean_losses_before_win"),
                "mean_cashout": (p.get("cashout") or {}).get("mean_cashout_target"),
            }
            for p in good[:15]
        ],
        "entry_filters_suggested": [
            "Whale count in top-50 sample increases (0→≥1 or ≥2 concurrent)",
            "Prior lookback cold_streak_pre within historical whale-entry band (see regime_note)",
            "Your AGM T already satisfied — whale signal is confirmation, not a T override",
            "Cap copy stake at bot unit (1–N KES scaled), never whale notional",
            "Abort copy ladder if whale cohort disappears mid-sequence",
        ],
        "regime_note": regime_note,
        "first_detect_crash_mean": _mean(first_detect_crashes),
        "player_blurbs": hints[:20],
        "risks": [
            "Top-50 sample is truncated — missing whales possible",
            "Masked IDs can collide; prefer stake+id joint key when available",
            "Whales can be wrong; loss runs of 5–10+ observed",
            "Blind copy of 40k/60k stakes will ruin bankroll",
        ],
    }


def render_text(summary: Dict[str, Any]) -> str:
    m = summary["meta"]
    p = summary["presence"]
    lines = [
        "=" * 72,
        "WHALE PATTERN ANALYSIS REPORT",
        "=" * 72,
        f"Rounds: {m['n_rounds']} | Whale bets: {m['n_whale_bets']} | "
        f"Rounds with whale: {m['n_rounds_with_whale']}",
        f"Min stake: {m['min_stake']} | Player-id coverage: {m['player_id_coverage']} | "
        f"Identified players: {m['n_identified_players']}",
        "",
        "--- PRESENCE / REGIME ---",
        f"Mean whales/round: {p.get('mean_whales_per_round')}",
        f"Mean whales when present: {p.get('mean_whales_when_present')}",
        f"Crash @ first detect: mean={p['crash_at_first_detect'].get('mean')} "
        f"stdev={p['crash_at_first_detect'].get('stdev')} n={p['crash_at_first_detect'].get('n')}",
        f"Crash when whale count ↑: mean={p['crash_when_whale_count_increases'].get('mean')} "
        f"n={p['crash_when_whale_count_increases'].get('n')}",
        f"Crash when whale count ↓: mean={p['crash_when_whale_count_decreases'].get('mean')} "
        f"n={p['crash_when_whale_count_decreases'].get('n')}",
        f"Mean crash WITH whales: {p.get('mean_crash_with_whales')} | "
        f"WITHOUT: {p.get('mean_crash_no_whales')}",
        f"Purple-cluster mean whales: "
        f"{p['purple_cluster_vs_whale_intensity'].get('mean_whales_in_purple_cluster')} vs "
        f"outside {p['purple_cluster_vs_whale_intensity'].get('mean_whales_outside_cluster')}",
        "",
        "--- GLOBAL WHALE OUTCOMES ---",
        json.dumps(summary.get("global_whale_outcomes"), indent=2),
        "",
        "--- GLOBAL CASHOUT TARGETS ---",
        json.dumps(summary.get("global_cashout"), indent=2),
        "",
        "--- TOP STAKE FOOTPRINTS ---",
        str(summary.get("top_stake_footprints")),
        "",
        "--- TOP PLAYERS (up to 15) ---",
    ]
    for pr in (summary.get("top_players") or [])[:15]:
        oc = pr.get("outcomes") or {}
        ca = pr.get("cashout") or {}
        cl = pr.get("cum_loss_cycles") or {}
        lines.append(
            f"  {pr['player_id']}: bets={pr['n_bets']} mean_stake={pr.get('mean_stake')} "
            f"WR={oc.get('win_rate')} mean_loss_before_win={oc.get('mean_losses_before_win')} "
            f"max_loss_run={oc.get('max_loss_run')} mean_cashout={ca.get('mean_cashout_target')} "
            f"cum_loss_before_win={cl.get('mean_cum_loss_before_win')} "
            f"attempts_before_win={cl.get('mean_attempts_before_win')} "
            f"trim_events={(pr.get('salvage_trim') or {}).get('trim_events')}"
        )
    lines.append("")
    lines.append("--- COPY-TRADE HINTS ---")
    lines.append(json.dumps(summary.get("copy_trade_hints"), indent=2))
    lines.append("=" * 72)
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Whale pattern analysis for Aviator round samples")
    ap.add_argument("--data", nargs="*", default=[], help="Paths to all_rounds.jsonl / rounds.json")
    ap.add_argument("--data-dir", default="round_data", help="Directory to search for round files")
    ap.add_argument("--min-stake", type=float, default=30000.0, help="Whale stake threshold (KES)")
    ap.add_argument("--lookback", type=int, default=20, help="Prior rounds for regime context")
    ap.add_argument("--out", default="analysis_report", help="Output directory")
    args = ap.parse_args(argv)

    paths = discover_data_paths(list(args.data) if args.data else [])
    if not paths:
        # try data-dir explicitly
        dd = Path(args.data_dir)
        if dd.exists():
            paths = discover_data_paths([])
            extra = list(dd.glob("*.jsonl")) + list(dd.glob("*.json"))
            for e in extra:
                if e not in paths:
                    paths.append(e)
    if not paths:
        print("ERROR: no round data found. Pass --data path/to/all_rounds.jsonl")
        print("Expected fields per round: crash_multiplier, bets_list_sample[{bet,cashout_mult,win_amount,player_id?}]")
        return 2

    rounds = load_rounds(paths)
    if len(rounds) < 3:
        print(f"ERROR: only {len(rounds)} rounds loaded — need more history")
        return 2
    if len(rounds) < 50:
        print(f"WARNING: only {len(rounds)} rounds — stats will be noisy; prefer 1k+ rounds")

    print(f"Analysing {len(rounds)} rounds | min_stake={args.min_stake} ...")
    summary = analyse(rounds, min_stake=args.min_stake, lookback=args.lookback)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "whale_pattern_report.json"
    txt_path = out_dir / "whale_pattern_report.txt"
    players_path = out_dir / "whale_players_summary.json"

    json_path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    txt_path.write_text(render_text(summary), encoding="utf-8")
    players_path.write_text(
        json.dumps(summary.get("top_players") or [], indent=2, default=str), encoding="utf-8"
    )

    print(render_text(summary))
    print(f"\nWrote:\n  {json_path}\n  {txt_path}\n  {players_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
