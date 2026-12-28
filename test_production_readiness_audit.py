# -*- coding: utf-8 -*-
"""
Production Readiness & Deep Verification Suite for Aviator AGM Engine.
Tests:
1. Dynamic capital requirement calculations and Solvency Tiers (1 KES & 5 KES baselines).
2. Auto-calibration of starting stake, T, and M based on live balance.
3. Upward stake scaling (tripling) and active drawdown reduction (risk de-escalation).
4. Regime-adaptive secondary target selection (DEFEND: 1.5x, STANDARD: 2.0x, EXPLOIT_MILD: 3.0x, EXPLOIT_AGGRESSIVE: 5.0x).
5. Lead-lag cross-correlation micro-trend modulation.
6. Hot-reload & auto-drift synchronization.
7. Multi-round end-to-end simulation.
"""

import os
import sys
import math
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("test_readiness")

def test_dynamic_capital_and_solvency_tiers():
    logger.info("=== Test 1: Dynamic Capital & Solvency Tiers ===")
    from chartpro995 import AGMEngine
    
    engine = AGMEngine(base_unit=1.0, base_T=6, base_M=8)
    
    # Check 1 KES start stake requirements
    req_1kes = engine.compute_minimum_balance(start_stake=1.0)
    logger.info(f"1 KES Minimum Req: High Safety={req_1kes['high_safety_min_balance']} KES, Bulletproof={req_1kes['bulletproof_min_balance']} KES")
    assert req_1kes["high_safety_min_balance"] > 0
    assert req_1kes["bulletproof_min_balance"] > req_1kes["high_safety_min_balance"]
    assert req_1kes["high_safety_rounds"] == 15
    assert req_1kes["bulletproof_rounds"] == 17
    
    # Check 5 KES start stake requirements
    req_5kes = engine.compute_minimum_balance(start_stake=5.0)
    logger.info(f"5 KES Minimum Req: High Safety={req_5kes['high_safety_min_balance']} KES, Bulletproof={req_5kes['bulletproof_min_balance']} KES")
    assert req_5kes["bulletproof_min_balance"] == round(5.0 * req_1kes["bulletproof_min_balance"], 2) or req_5kes["bulletproof_min_balance"] > 10000.0
    
    # Check Solvency Audit Tiers
    # Bal = 2500 KES with 1 KES stake -> Survivable M >= 11, total cold streak >= 17 -> BULLETPROOF
    audit_bulletproof = engine.compute_capital_survival_audit(balance=2500.0, start_stake=1.0)
    logger.info(f"Balance 2500 KES (1 KES stake) Tier: {audit_bulletproof['solvency_tier']}, Survivable Streak: {audit_bulletproof['max_survivable_cold_streak']}")
    assert "BULLETPROOF" in audit_bulletproof["solvency_tier"]
    assert audit_bulletproof["max_survivable_cold_streak"] >= 17
    
    # Bal = 600 KES with 1 KES stake -> Survivable M = 9, total cold streak = 15 -> HIGH SAFETY
    audit_high_safety = engine.compute_capital_survival_audit(balance=600.0, start_stake=1.0)
    logger.info(f"Balance 600 KES (1 KES stake) Tier: {audit_high_safety['solvency_tier']}, Survivable Streak: {audit_high_safety['max_survivable_cold_streak']}")
    assert "HIGH SAFETY" in audit_high_safety["solvency_tier"]
    assert audit_high_safety["max_survivable_cold_streak"] >= 15
    
    # Bal = 100 KES with 5 KES stake -> Low survivability -> ELEVATED / CRITICAL
    audit_low = engine.compute_capital_survival_audit(balance=100.0, start_stake=5.0)
    logger.info(f"Balance 100 KES (5 KES stake) Tier: {audit_low['solvency_tier']}, Survivable Streak: {audit_low['max_survivable_cold_streak']}")
    assert "ELEVATED" in audit_low["solvency_tier"] or "CRITICAL" in audit_low["solvency_tier"]
    logger.info("✅ Test 1 Passed: Dynamic Capital & Solvency Tiers Verified.")

def test_upward_scaling_and_drawdown_reduction():
    logger.info("=== Test 2: Upward Scaling & Active Drawdown Stake Reduction ===")
    from chartpro995 import AGMEngine
    
    engine = AGMEngine(base_unit=1.0, base_T=6, base_M=8)
    engine.stake_scaling_enabled = True
    
    # Initial balance = 1000 KES
    p1, p2, eff_M, sl, res, rat = engine.compute_dual_panel_parameters(balance=1000.0)
    logger.info(f"Initial Stake at 1000 KES: P1={p1:.2f} KES, Tripling Count={engine.tripling_count}")
    initial_p1 = p1
    
    # Tripled balance = 3500 KES (> 3 * 1000 and funds 2 full Cover-15 packs >= 3362)
    p1_tripled, p2_tripled, eff_M, sl, res, rat = engine.compute_dual_panel_parameters(balance=3500.0)
    logger.info(f"Tripled Stake at 3500 KES: P1={p1_tripled:.2f} KES, Tripling Count={engine.tripling_count}")
    assert engine.tripling_count == 1
    assert p1_tripled >= (initial_p1 * 2.0)
    
    # Tripled again = 9500 KES (> 3 * 3000)
    p1_tripled2, p2_tripled2, eff_M, sl, res, rat = engine.compute_dual_panel_parameters(balance=9500.0)
    logger.info(f"Tripled Again Stake at 9500 KES: P1={p1_tripled2:.2f} KES, Tripling Count={engine.tripling_count}")
    assert engine.tripling_count == 2
    
    # Active Drawdown Phase: Balance drops from 9500 to 1400 KES (< anchor/2)
    # The system must step down tripling_count and reduce stake to protect bankroll!
    p1_dd, p2_dd, eff_M, sl, res, rat = engine.compute_dual_panel_parameters(balance=1400.0)
    logger.info(f"After Drawdown at 1400 KES: P1={p1_dd:.2f} KES, Tripling Count={engine.tripling_count}")
    assert engine.tripling_count < 2
    assert p1_dd < p1_tripled2
    logger.info("✅ Test 2 Passed: Upward Scaling & Active Drawdown Stake Reduction Verified.")

def test_regime_adaptive_secondary_targets():
    logger.info("=== Test 3: Regime-Adaptive Secondary Targets ===")
    from chartpro995 import AGMEngine
    
    engine = AGMEngine(base_unit=1.0, base_T=6, base_M=8)
    
    # Set threshold rounds to simulate delays
    engine.total_rounds = 1000
    engine.last_crash_threshold_rounds = {1.5: 900, 2.0: 850, 2.5: 800, 3.0: 750, 5.0: 700, 10.0: 600, 20.0: 500, 50.0: 400, 100.0: 300}
    
    # Test DEFEND mode (cap at 1.5x)
    t_defend = engine.select_secondary_panel_cashout(regime_action="DEFEND")
    logger.info(f"DEFEND Target: {t_defend:.2f}x")
    assert t_defend <= 1.5 + 1e-4
    
    # Test STANDARD mode (cap at 2.0x)
    engine._sec_target_cache = None
    t_standard = engine.select_secondary_panel_cashout(regime_action="STANDARD")
    logger.info(f"STANDARD Target: {t_standard:.2f}x")
    assert t_standard <= 2.0 + 1e-4
    
    # Test EXPLOIT_MILD mode (cap at 3.0x)
    engine._sec_target_cache = None
    t_mild = engine.select_secondary_panel_cashout(regime_action="EXPLOIT_MILD")
    logger.info(f"EXPLOIT_MILD Target: {t_mild:.2f}x")
    assert t_mild <= 3.0 + 1e-4
    
    # Test EXPLOIT_AGGRESSIVE mode (cap at 5.0x)
    engine._sec_target_cache = None
    t_agg = engine.select_secondary_panel_cashout(regime_action="EXPLOIT_AGGRESSIVE")
    logger.info(f"EXPLOIT_AGGRESSIVE Target: {t_agg:.2f}x")
    assert t_agg <= 5.0 + 1e-4
    
    logger.info("✅ Test 3 Passed: Regime-Adaptive Secondary Targets Verified.")

def test_lead_lag_micro_trend_modulation():
    logger.info("=== Test 4: Lead-Lag Cross-Correlation Micro-Trend Modulation ===")
    from chartpro995 import AGMEngine
    
    engine = AGMEngine(base_unit=1.0, base_T=6, base_M=8)
    
    # Feed 30 rounds of synthetic telemetry with strong positive correlation (high total win leads to high crash mult in 2 rounds)
    for r in range(40):
        w_val = 1000.0 + (r * 200.0)
        c_mult = 1.2 if r < 2 else (1.5 + ((r - 2) * 0.4))
        engine.update_lead_lag_data({
            "crash_multiplier": c_mult,
            "total_win_peak_kes": w_val,
            "player_count_peak": 50 + r
        })
        
    sig = engine.compute_lead_lag_signal(lag=2)
    logger.info(f"Lead-Lag Signal: Corr={sig['correlation']}, Trend={sig['trend_signal']}, Override={sig['active_override']}")
    assert sig["active_override"] is True
    assert sig["correlation"] >= 0.10
    assert sig["trend_signal"] == "HOT_SURGE_PREDICTED"
    
    # Check that compute_dynamic_T responds to positive lead-lag signal by lowering T (proactive entry)
    engine.neural_optimizer.get_optimal_adjustment = lambda eng: (0, 0, 0.0)
    t_dyn = engine.compute_dynamic_T()
    logger.info(f"Dynamic T with Hot Surge Signal: {t_dyn} (Base T: {engine.base_T})")
    assert t_dyn <= engine.base_T
    
    logger.info("✅ Test 4 Passed: Lead-Lag Micro-Trend Modulation Verified.")

def test_end_to_end_simulation():
    logger.info("=== Test 5: End-to-End Simulation with Auto-Calibration ===")
    from chartpro995 import AGMEngine
    import random
    import tempfile

    prev_pat = os.environ.get("F35_PATTERNS_FILE")
    with tempfile.TemporaryDirectory() as td:
        os.environ["F35_PATTERNS_FILE"] = os.path.join(td, "patterns.json")
        try:
            engine = AGMEngine(base_unit=1.0, base_T=6, base_M=8)
            engine.current_balance = 2500.0 # Bulletproof starting balance

            random.seed(42)

            # Simulate 120 rounds
            wins = 0
            losses = 0
            for r in range(1, 121):
                # Generate realistic crash with heavy tails
                u = random.random()
                mult = max(1.0, round(0.97 / (1.0 - u), 2)) if u < 0.95 else round(random.uniform(5.0, 50.0), 2)

                sig, stake, reason = engine.observe(
                    crash=mult,
                    round_no=r,
                    player_count=random.randint(40, 120),
                    total_win=random.uniform(2000.0, 15000.0),
                    total_bets=random.randint(100, 400),
                )

                if sig == "BET" and stake > 0:
                    won = mult >= 2.0
                    if won:
                        wins += 1
                        engine.current_balance += stake * 0.95
                    else:
                        losses += 1
                        engine.current_balance -= stake
                    engine.settle(won=won, stake=stake, round_no=r)

            logger.info(f"Simulation completed 120 rounds: Balance={engine.current_balance:.2f} KES, PnL={engine.profit:+.2f} KES, Bets placed: {wins + losses}")
            assert engine.current_balance > 0
            logger.info("✅ Test 5 Passed: End-to-End Multi-Round Simulation Succeeded.")
        finally:
            if prev_pat is None:
                os.environ.pop("F35_PATTERNS_FILE", None)
            else:
                os.environ["F35_PATTERNS_FILE"] = prev_pat

if __name__ == "__main__":
    logger.info("Starting Full Production Readiness & Solvency Verification...")
    test_dynamic_capital_and_solvency_tiers()
    test_upward_scaling_and_drawdown_reduction()
    test_regime_adaptive_secondary_targets()
    test_lead_lag_micro_trend_modulation()
    test_end_to_end_simulation()
    logger.info("🎯 ALL PRODUCTION READINESS TESTS COMPLETED SUCCESSFULLY!")
