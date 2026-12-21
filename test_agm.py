#!/usr/bin/env python3
import sys
import os

# Add current directory to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from chartlivepro3 import AGMEngine, _StreakTransition
    from neural_optimizer import MLPNetwork, RealTimeNeuralOptimizer
    print("✅ Successfully imported AGMEngine and RealTimeNeuralOptimizer!")
except Exception as e:
    print(f"❌ Import error: {e}")
    sys.exit(1)

def run_simulation():
    print("\n--- Starting AGM & Kelly Criterion Verification ---")
    
    # Initialize engine
    # Using base_M=12 so that survival limit permits starting stake >= base_unit (1.0 KES)
    engine = AGMEngine(
        base_unit=1.0,
        base_T=4,
        base_M=12,
        profit_target=5000.0,
        stop_loss=-2000.0,
        pure_martingale=False
    )
    
    # Simulate current balance and parameters
    engine.current_balance = 10000.0
    engine.current_streak = 0
    engine.cooldown_factor = 1.2
    
    # Mock indicator/regime methods that decide() calls
    engine.overload_score = lambda: 0.1
    engine.cluster_warning = lambda: False
    engine.se_pause = lambda: False
    engine.median_gap = lambda T: 4.5
    engine.expected_gap = lambda T: 4.5
    
    # Mock the last composite state
    engine.last_composite = {
        "quadrant": "Q4_ACCEL_HOT",
        "action": "ATTACK",
        "stake_mult": 1.0,
        "chisq": {"significant": False, "p_value": 0.05},
        "label": "Exploitation"
    }
    
    print(f"Initial Balance: {engine.current_balance} KES")
    print(f"Base T: {engine.current_T}, Base M: {engine.current_M}, Base Unit: {engine.base_unit}")
    
    # 1. Test Streak Transition
    print("\n1. Testing Streak Transition Matrix:")
    binary_data = [1, 1, 0, 1, 0, 0, 1, 1, 1, 0, 0, 1]
    streaks = _StreakTransition.extract_streak_lengths(binary_data)
    print(f"  Binary sequence: {binary_data}")
    print(f"  Extracted streak lengths: {streaks}")
    assert len(streaks) > 0, "Streak extraction failed!"
    print("  ✅ Streak transition extraction verified successfully.")
    
    # 2. Test Kelly Win Probability and Stake Sizing
    print("\n2. Testing Kelly Criterion Calculation:")
    # Simulate entering a betting trigger
    engine.current_streak = 4
    
    # Trigger the evaluation to start a martingale sequence
    signal, stake, reason = engine.decide()
    
    print(f"  Evaluated Signal: {signal}")
    print(f"  Calculated Starting Stake (Kelly): {stake} KES")
    print(f"  Evaluation Reason: {reason}")
    
    assert signal == "BET", "Engine failed to trigger on streak >= T!"
    assert stake >= engine.base_unit, f"Kelly stake {stake} is below base unit {engine.base_unit} for depth {engine.current_M}!"
    assert engine.active_bet_sequence is True, "Martingale sequence failed to activate!"
    assert engine.martingale_start_stake == stake, "Martingale start stake does not match calculated stake!"
    print("  ✅ Kelly Criterion starting stake calculation verified successfully.")
    
    # 3. Test Martingale Doubling Sequence and Settlement
    print("\n3. Testing Martingale Step Doubling and Recovery:")
    # We started on step 0 with stake
    start_stake = engine.martingale_start_stake
    print(f"  Step 1 (Step 0) Stake: {stake} KES")
    
    # Simulate a loss on Step 1
    print("  -> Round 1 Result: LOSS")
    engine.settle(won=False, stake=stake, round_no=1)
    
    # Request next bet
    signal, stake, reason = engine.decide()
    print(f"  Step 2 (Step 1) Evaluated Signal: {signal}")
    print(f"  Step 2 Stake: {stake} KES (Expected: {round(start_stake * 2, 2)})")
    print(f"  Step 2 Reason: {reason}")
    
    assert signal == "BET", "Martingale failed to continue betting sequence!"
    assert abs(stake - round(start_stake * 2, 2)) < 0.01, "Martingale doubling factor error!"
    assert engine.martingale_step == 1, "Martingale step index incorrect!"
    
    # Simulate another loss on Step 2
    print("  -> Round 2 Result: LOSS")
    engine.settle(won=False, stake=stake, round_no=2)
    
    # Request next bet
    signal, stake, reason = engine.decide()
    print(f"  Step 3 (Step 2) Evaluated Signal: {signal}")
    print(f"  Step 3 Stake: {stake} KES (Expected: {round(start_stake * 4, 2)})")
    
    assert abs(stake - round(start_stake * 4, 2)) < 0.01, "Martingale doubling factor error on step 3!"
    assert engine.martingale_step == 2, "Martingale step index incorrect on step 3!"
    
    # Simulate a win on Step 3
    print("  -> Round 3 Result: WIN")
    engine.settle(won=True, stake=stake, round_no=3)
    
    # Request next signal after win
    engine.current_streak = 0
    signal, stake, reason = engine.decide()
    print(f"  Post-Win Evaluated Signal: {signal}")
    print(f"  Post-Win Stake: {stake} KES")
    print(f"  Post-Win Reason: {reason}")
    
    assert signal == "WAIT", "Engine failed to go into wait after a sequence win!"
    assert stake == 0.0, "Stake must be 0 when waiting!"
    assert engine.active_bet_sequence is False, "Active bet sequence should be reset to False!"
    assert engine.martingale_step == 0, "Martingale step should be reset to 0!"
    print("  ✅ Martingale doubling, recovery, and state resets verified successfully.")
    
    # 4. Verify No Over-clamping on Extreme Kelly Calculations
    print("\n4. Verifying Safety and Clamping Limits under Extreme Bankroll Conditions:")
    # Very high bankroll
    engine.current_balance = 1000000.0
    engine.current_streak = 4
    engine.active_bet_sequence = False
    
    signal, stake, reason = engine.decide()
    print(f"  High Balance (1,000,000 KES) Starting Stake: {stake} KES")
    print(f"  Survival Limit constraint check: Total risk must not exceed balance.")
    total_required = stake * ((2 ** engine.current_M) - 1)
    print(f"  Total Capital Required for complete M depth: {total_required:.2f} KES")
    assert total_required <= engine.current_balance, "Risk exceeds bankroll, survival limit broken!"
    
    # Very low bankroll
    engine.current_balance = 50.0
    engine.current_streak = 4
    engine.active_bet_sequence = False
    
    signal, stake, reason = engine.decide()
    print(f"  Low Balance (50 KES) Starting Stake: {stake} KES")
    total_required = stake * ((2 ** engine.current_M) - 1)
    print(f"  Total Capital Required for complete M depth: {total_required:.2f} KES")
    assert total_required <= engine.current_balance, "Risk exceeds low bankroll, survival limit broken!"
    print("  ✅ Risk constraints and dynamic survival limit checks verified successfully.")
    
    print("\n🏆 ALL AGM AND KELLY CRITERION SYSTEMS VERIFIED FLAWLESSLY! 🏆")

if __name__ == "__main__":
    run_simulation()
