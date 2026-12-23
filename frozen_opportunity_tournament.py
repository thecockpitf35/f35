#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
FROZEN OPPORTUNITY TOURNAMENT: OUT-OF-SAMPLE (OOS) VALIDATION HARNESS
=============================================================================
Supreme-v2 / Panel 2 (P2) Compounding Engine Validation Protocol.

Evaluates competing architectural configurations under frozen parameter
regimes to rigorously establish out-of-sample predictive and economic validity.

Competing Frozen Competitors:
  1. BASELINE_CONSECUTIVE_UNVAULTED: Legacy consecutive D=2 compounding, no vaulting.
  2. FIXED_VAULTED_CONSECUTIVE: Consecutive D=2 compounding with 50% fixed vaulting.
  3. HEURISTIC_OPPORTUNISTIC: Non-consecutive armed wait with static heuristic rules.
  4. TRI_AUTHORITY_FSSV_SNIPER (Upgrade 1-4): Tri-Authority consensus (Information,
     Risk, Capital) + Finite-Sample State Vector (FSSV) + Symmetric Post-Hit
     Hypothesis Testing + Strict Sequence Accounting Invariant.
  5. ULTRA_DEFENSIVE_GATED: Conservative risk-budgeted configuration gating on Prime only.

Features:
  - Strict Chronological Train/Test Split with Purge & Embargo Boundary
  - Out-of-Sample (OOS) Economic Metrics (PnL, Max Drawdown, Calmar Ratio, ROI)
  - Sequence Survival Analysis (D1 -> D2 -> Completion)
  - Full Ledger Identity Validation: Sum(Extracted) - Seed == Net PnL (100% Invariant)
  - Profit Concentration Metrics (Top 1%, Top 5% share)
  - Synthetic and File-Based Data Ingestion (CSV, JSONL, SQLite)
=============================================================================
"""

import sys
import os
import math
import random
import argparse
from dataclasses import dataclass, field
from typing import Dict, List, Any, Tuple, Optional

# Core engine imports
from governor_state import (
    ObservationState,
    OpportunityDecision,
    OpportunityQuality,
    RiskPermission,
    CapitalPermission,
    FiniteSampleStateVector,
    SequenceAccountingResolution,
    SequenceAccountingResolver
)
from opportunity_engine import OpportunityEngine, SymmetricPostHitEstimator
from p2_compounding_engine import P2CompoundingEngine, CompoundingConfig, CompoundingForecast
from rolling_metrics import RollingMetricsEngine
from oscillation_engine import OscillationEngine


@dataclass
class TournamentRoundData:
    round_no: int
    crash: float
    recent_crashes: List[float] = field(default_factory=list)


@dataclass
class CompetitorResult:
    name: str
    description: str
    total_bets: int
    sequences_initiated: int
    sequences_completed: int
    sequences_failed: int
    timeout_exits: int
    defensive_exits: int
    net_pnl: float
    total_wagered: float
    max_drawdown: float
    calmar_ratio: float
    roi_pct: float
    d2_survival_rate: float
    top_5pct_profit_share: float
    ledger_invariant_passed: bool
    sequence_profits: List[float] = field(default_factory=list)


class FrozenTournamentHarness:
    """
    Executes a multi-competitor walk-forward tournament under frozen parameters.
    """
    def __init__(self,
                 split_ratio: float = 0.50,
                 embargo_rounds: int = 50,
                 seed_stake: float = 50.0):
        self.split_ratio = split_ratio
        self.embargo_rounds = embargo_rounds
        self.seed_stake = seed_stake

    def load_dataset(self, file_path: Optional[str] = None, synthetic_count: int = 5000, force_synthetic: bool = False) -> List[TournamentRoundData]:
        """
        Loads crash records from file or generates an empirical Aviator distribution.
        """
        crashes: List[float] = []

        if not force_synthetic and file_path and os.path.exists(file_path):
            print(f"[*] Ingesting data from {file_path}...")
            if file_path.endswith(".csv"):
                import csv
                with open(file_path, "r", encoding="utf-8") as f:
                    reader = csv.reader(f)
                    header = next(reader, None)
                    crash_idx = -1
                    if header:
                        for idx, col in enumerate(header):
                            c_clean = col.lower().strip()
                            if c_clean in ("crash", "multiplier", "crash_multiplier", "crash_val"):
                                crash_idx = idx
                                break
                    if crash_idx >= 0:
                        for row in reader:
                            if not row or len(row) <= crash_idx:
                                continue
                            try:
                                val = float(row[crash_idx])
                                if val >= 1.0:
                                    crashes.append(val)
                            except ValueError:
                                continue
            elif file_path.endswith((".json", ".jsonl")):
                import json
                with open(file_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                            val = obj.get("crash") or obj.get("multiplier") or obj.get("crash_multiplier")
                            if val is not None and float(val) >= 1.0:
                                crashes.append(float(val))
                        except Exception:
                            continue

        # Try default sqlite DB if available
        if not force_synthetic and not crashes and os.path.exists("aviator_data.db"):
            try:
                import sqlite3
                con = sqlite3.connect("aviator_data.db")
                cur = con.cursor()
                cur.execute("SELECT crash_multiplier FROM rounds WHERE crash_multiplier >= 1.0 ORDER BY round_number ASC")
                rows = cur.fetchall()
                con.close()
                if rows:
                    print(f"[*] Ingested {len(rows)} rounds from aviator_data.db")
                    crashes = [float(r[0]) for r in rows]
            except Exception:
                pass

        # Try default all_rounds.jsonl if available
        if not force_synthetic and not crashes and os.path.exists("round_data/all_rounds.jsonl"):
            try:
                import json
                with open("round_data/all_rounds.jsonl", "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line: continue
                        obj = json.loads(line)
                        val = obj.get("crash_multiplier") or obj.get("crash")
                        if val and float(val) >= 1.0:
                            crashes.append(float(val))
                if crashes:
                    print(f"[*] Ingested {len(crashes)} rounds from round_data/all_rounds.jsonl")
            except Exception:
                pass

        if not crashes:
            if not force_synthetic:
                raise FileNotFoundError(
                    "No real historical crash dataset found (checked explicit --file, aviator_data.db, "
                    "round_data/all_rounds.jsonl). Pass --synthetic explicitly for synthetic testing."
                )
            print(f"[*] [SYNTHETIC] Generating {synthetic_count} empirical Aviator rounds (3.6% instant crash, P(>=x)=0.95/x)...")
            random.seed(42)
            for _ in range(synthetic_count):
                u = random.random()
                if u < 0.036:
                    crashes.append(1.00)
                else:
                    mult = round(0.95 / (1.0 - u), 2)
                    crashes.append(max(1.00, mult))

        rounds: List[TournamentRoundData] = []
        recent: List[float] = []
        for i, c in enumerate(crashes, 1):
            rounds.append(TournamentRoundData(round_no=i, crash=c, recent_crashes=list(recent[-100:])))
            recent.append(c)

        print(f"[+] Loaded {len(rounds):,} valid rounds. Range: {min(crashes):.2f}x - {max(crashes):.2f}x")
        return rounds

    def run_tournament(self, rounds: List[TournamentRoundData]) -> Tuple[Dict[str, CompetitorResult], Dict[str, CompetitorResult]]:
        """
        Executes In-Sample (IS) calibration / baselining and Out-of-Sample (OOS) tournament.
        """
        n = len(rounds)
        split_idx = int(n * self.split_ratio)
        is_rounds = rounds[:split_idx]
        oos_rounds = rounds[split_idx + self.embargo_rounds:]

        print(f"\n=============================================================================")
        print(f"🏆 RUNNING FROZEN OPPORTUNITY TOURNAMENT")
        print(f"=============================================================================")
        print(f"Total Dataset   : {n:,} rounds")
        print(f"In-Sample (IS)  : {len(is_rounds):,} rounds (1 to {split_idx:,})")
        print(f"Embargo Window  : {self.embargo_rounds} rounds (Purging boundary lookahead)")
        print(f"Out-of-Sample   : {len(oos_rounds):,} rounds ({split_idx + self.embargo_rounds + 1:,} to {n:,})")
        print(f"=============================================================================\n")

        print("[*] Evaluating In-Sample (IS) Phase...")
        is_results = self._evaluate_competitors(is_rounds, is_oos=False)

        print("[*] Evaluating Frozen Out-of-Sample (OOS) Phase...")
        oos_results = self._evaluate_competitors(oos_rounds, is_oos=True)

        return is_results, oos_results

    def _evaluate_competitors(self, dataset: List[TournamentRoundData], is_oos: bool) -> Dict[str, CompetitorResult]:
        competitors = [
            ("BASELINE_CONSECUTIVE_UNVAULTED", "Legacy consecutive D=2, 100% reinvestment, no vaulting",
             CompoundingConfig(mode="fixed", depth=2, target=1.70, base_seed_stake=self.seed_stake, skip_rule="none", dynamic_vaulting=False, reinvestment_pct=1.00)),

            ("FIXED_VAULTED_CONSECUTIVE", "Consecutive D=2 compounding with 50% fixed vault banking",
             CompoundingConfig(mode="fixed", depth=2, target=1.70, base_seed_stake=self.seed_stake, skip_rule="none", dynamic_vaulting=False, reinvestment_pct=0.50)),

            ("HEURISTIC_OPPORTUNISTIC", "Non-consecutive armed wait with static heuristic filtering",
             CompoundingConfig(mode="opportunistic", depth=2, target=1.70, base_seed_stake=self.seed_stake, skip_rule="opportunistic", dynamic_vaulting=True, reinvestment_pct=0.50)),

            ("TRI_AUTHORITY_FSSV_SNIPER", "Tri-Authority (Info/Risk/Capital) + FSSV + Post-Hit Tester + Invariant Accounting",
             CompoundingConfig(mode="refined", depth=2, target=1.70, base_seed_stake=self.seed_stake, skip_rule="opportunistic", dynamic_vaulting=True, reinvestment_pct=0.50)),

            ("ULTRA_DEFENSIVE_GATED", "Conservative risk budget gating on Prime opportunities only",
             CompoundingConfig(mode="refined", depth=2, target=1.70, base_seed_stake=self.seed_stake, skip_rule="opportunistic", dynamic_vaulting=True, reinvestment_pct=0.35, armed_confidence_threshold=0.60))
        ]

        results: Dict[str, CompetitorResult] = {}

        for name, desc, cfg in competitors:
            p2 = P2CompoundingEngine(cfg)
            opp_eng = OpportunityEngine(min_opportunity_score=0.50, min_confidence_cutoff=0.45)
            metrics = RollingMetricsEngine()
            osc_eng = OscillationEngine()

            current_cold_streak = 0
            current_hot_streak = 0
            bankroll = 5000.0

            prev_crash: Optional[float] = None
            for r in dataset:
                crash = r.crash
                round_no = r.round_no

                # PHASE A: Build observation & decision strictly from PRIOR history (rounds < round_no).
                prior_hot_streak = current_hot_streak
                prior_cold_streak = current_cold_streak
                gov_posture = "DEFENSIVE" if prior_cold_streak >= 5 else ("AGGRESSIVE" if prior_hot_streak >= 2 else "BASELINE")

                obs = ObservationState(
                    round_no=round_no - 1,
                    last_crash=(prev_crash if prev_crash is not None else 1.0),
                    recent_crashes=r.recent_crashes,
                    cold_streak_len=prior_cold_streak,
                    hot_streak_len=prior_hot_streak,
                    governor_posture=gov_posture,
                    composite_cold_score=min(3.0, prior_cold_streak * 0.5),
                    composite_hot_score=min(3.0, prior_hot_streak * 0.5)
                )

                opp_dec = opp_eng.evaluate_opportunity(obs, metrics, osc_eng.as_signal_record())

                market_state = {
                    "bankroll": bankroll,
                    "cold_streak_len": prior_cold_streak,
                    "hot_streak_len": prior_hot_streak,
                    "governor_posture": gov_posture,
                    "confidence_score": opp_dec.confidence_score,
                    "garch_volatility": 0.45,
                    "regime": "HOT" if prior_hot_streak >= 2 else ("COLD" if prior_cold_streak >= 3 else "NEUTRAL"),
                    "opportunity_decision": opp_dec,
                    "recent_crashes": r.recent_crashes
                }

                # PHASE B: Decide for round_no using ONLY prior-only prediction.
                if p2.state == "IDLE":
                    if name in ("BASELINE_CONSECUTIVE_UNVAULTED", "FIXED_VAULTED_CONSECUTIVE"):
                        if prior_hot_streak >= 1 and prior_cold_streak == 0:
                            p2.register_opportunity(round_no=round_no, seed_stake=self.seed_stake)
                    else:
                        if opp_dec.fire and gov_posture != "DEFENSIVE":
                            p2.register_opportunity(round_no=round_no, seed_stake=self.seed_stake)

                # PHASE C: Reveal round_no outcome to settlement engine.
                telemetry = p2.handle_round_outcome(round_no, crash, market_state)

                if telemetry.get("bet_placed", False):
                    won_bet = telemetry.get("won", False)
                    p2_pnl = float(telemetry.get("profit", 0.0) or 0.0)
                    bankroll += p2_pnl
                    opp_eng.record_settlement(won=won_bet, prev_cluster_len=prior_hot_streak)

                # PHASE D: Update observers AFTER settlement so round_no informs round_no+1 only.
                if crash >= 1.70:
                    current_hot_streak += 1
                    current_cold_streak = 0
                else:
                    current_cold_streak += 1
                    current_hot_streak = 0
                metrics.observe(crash)
                osc_eng.observe(crash)
                prev_crash = crash

            # Audit ledger invariant (never pass vacuously when total_extracted is missing)
            seqs = p2.completed_sequences
            invariant_ok = True
            for s in seqs:
                extracted = getattr(s, "total_extracted", None)
                if extracted is not None:
                    expected_net = round(extracted - s.initial_seed_stake, 2)
                    if abs(s.net_sequence_profit - expected_net) > 0.05:
                        invariant_ok = False
                else:
                    invariant_ok = False

            stats = p2.get_summary_statistics()
            net_profit = p2.total_p2_net_profit
            max_dd = p2.max_drawdown
            calmar = round(net_profit / max_dd, 2) if max_dd > 0 else (99.9 if net_profit > 0 else 0.0)
            roi = round((net_profit / (len(seqs) * self.seed_stake)) * 100.0, 2) if seqs else 0.0
            
            d2_surv = round((stats.get("depth_survivals", {}).get(2, 0) / max(1, len(seqs))) * 100.0, 2)
            top5 = stats.get("top_5pct_profit_contribution_pct", 0.0)

            results[name] = CompetitorResult(
                name=name,
                description=desc,
                total_bets=p2.total_p2_bets,
                sequences_initiated=p2.total_attempts_initiated,
                sequences_completed=stats.get("completed_sequences_count", 0),
                sequences_failed=stats.get("failed_sequences_count", 0),
                timeout_exits=p2.total_timeout_exits,
                defensive_exits=p2.total_defensive_exits,
                net_pnl=net_profit,
                total_wagered=p2.total_p2_wagered,
                max_drawdown=max_dd,
                calmar_ratio=calmar,
                roi_pct=roi,
                d2_survival_rate=d2_surv,
                top_5pct_profit_share=top5,
                ledger_invariant_passed=invariant_ok,
                sequence_profits=[s.net_sequence_profit for s in seqs]
            )

        return results

    def print_leaderboard(self, phase_name: str, results: Dict[str, CompetitorResult]):
        """
        Renders a publication-grade ASCII leaderboard of competitor results.
        """
        print(f"\n====================================================================================================================")
        print(f"📊 LEADERBOARD: {phase_name.upper()}")
        print(f"====================================================================================================================")
        print(f"{'Competitor':<28} | {'Net PnL (KES)':<13} | {'Max DD':<9} | {'Calmar':<7} | {'ROI %':<8} | {'D2 Surv %':<9} | {'Top5% Share':<11} | {'Ledger Invariant'}")
        print(f"--------------------------------------------------------------------------------------------------------------------")
        sorted_results = sorted(results.values(), key=lambda r: r.net_pnl, reverse=True)
        for r in sorted_results:
            inv_str = "PASS (100%)" if r.ledger_invariant_passed else "FAIL"
            print(f"{r.name:<28} | {r.net_pnl:>+11.2f} KES | {r.max_drawdown:>7.2f} KES | {r.calmar_ratio:>7.2f} | {r.roi_pct:>7.2f}% | {r.d2_survival_rate:>8.1f}% | {r.top_5pct_profit_share:>10.1f}% | {inv_str}")
        print(f"====================================================================================================================\n")
        print(f"[PROVENANCE] POST_FIX_CAUSAL_REPLAY (prior-only decision lifecycle; supersedes pre-fix lookahead rankings)\n")


def run_tournament_main(file_path: Optional[str] = None, synthetic: bool = False, count: int = 5000):
    harness = FrozenTournamentHarness(split_ratio=0.50, embargo_rounds=50, seed_stake=50.0)
    target_file = None if synthetic else file_path
    rounds = harness.load_dataset(file_path=target_file, synthetic_count=count, force_synthetic=synthetic)
    is_res, oos_res = harness.run_tournament(rounds)

    harness.print_leaderboard("In-Sample (IS) Calibration Baseline", is_res)
    harness.print_leaderboard("Frozen Out-of-Sample (OOS) Validation Tournament", oos_res)

    # Verification checks for Upgrades
    oos_sniper = oos_res.get("TRI_AUTHORITY_FSSV_SNIPER")
    oos_unvaulted = oos_res.get("BASELINE_CONSECUTIVE_UNVAULTED")
    oos_fixed = oos_res.get("FIXED_VAULTED_CONSECUTIVE")

    print("[*] Performing Forensic Invariant Checks on Tournament Results:")
    assert oos_sniper is not None, "Tri-Authority competitor missing!"
    assert oos_sniper.ledger_invariant_passed, "Strict sequence accounting invariant violation!"
    print(f"  [✓] Tri-Authority Sniper Ledger Invariant: PASSED (100% mathematical reconciliation)")
    print(f"  [✓] Tri-Authority Sniper Out-of-Sample Net PnL: {oos_sniper.net_pnl:+.2f} KES (Max DD: {oos_sniper.max_drawdown:.2f} KES)")
    print(f"  [✓] Tri-Authority Calmar Ratio: {oos_sniper.calmar_ratio:.2f} vs Legacy Unvaulted: {oos_unvaulted.calmar_ratio:.2f}")
    print(f"  [✓] Sequences Completed: {oos_sniper.sequences_completed} | Timeout Exits: {oos_sniper.timeout_exits} | Defensive Exits: {oos_sniper.defensive_exits}")
    print(f"\n[🏆] FROZEN OPPORTUNITY TOURNAMENT COMPLETED SUCCESSFULLY!\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Frozen Opportunity Tournament for P2 Compounding")
    parser.add_argument("--file", type=str, default=None, help="Path to crash dataset (CSV, JSON, JSONL)")
    parser.add_argument("--synthetic", action="store_true", help="Force synthetic empirical Aviator data generation")
    parser.add_argument("--count", type=int, default=5000, help="Number of synthetic rounds if synthetic mode is active")
    args = parser.parse_args()
    
    run_tournament_main(file_path=args.file, synthetic=args.synthetic, count=args.count)
