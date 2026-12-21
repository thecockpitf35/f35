#!/usr/bin/env python3
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from chartlivepro3 import AGMEngine

def test_ratio_staking():
    print("=== Testing 64-KES Ratio Unit Staking & Dynamic Stop-Loss ===")
    
    # 1. Test Balance = 560 KES (User's specific example with Dual-Panel Unit Capital: 64 P1 + 10 P2 Reserve = 74 KES)
    engine = AGMEngine(base_unit=1.0, min_stake=1.0)
    engine.current_balance = 560.0
    start_stake, effective_M, rationale = engine.compute_intelligent_martingale_parameters(balance=560.0)
    
    print(f"\n[Case 1: Balance = 560.0 KES]")
    print(f"  Rationale: {rationale}")
    print(f"  Start Stake: {start_stake} KES (Expected: 6.0 KES)")
    print(f"  Effective M: {effective_M} (Expected: 6)")
    print(f"  Dynamic Stop Loss: {engine.stop_loss} KES (Expected: -384.0 KES)")
    
    assert start_stake == 6.0, f"Expected start stake 6.0, got {start_stake}"
    assert effective_M == 6, f"Expected depth M=6, got {effective_M}"
    assert engine.stop_loss == -384.0, f"Expected stop loss -384.0, got {engine.stop_loss}"
    print("  ✅ Case 1 Verified!")

    # 2. Test Balance = 100 KES (Bare minimum starting balance)
    engine2 = AGMEngine(base_unit=1.0, min_stake=1.0)
    engine2.current_balance = 100.0
    start_stake2, effective_M2, rationale2 = engine2.compute_intelligent_martingale_parameters(balance=100.0)
    
    print(f"\n[Case 2: Balance = 100.0 KES (Bare Minimum)]")
    print(f"  Rationale: {rationale2}")
    print(f"  Start Stake: {start_stake2} KES (Expected: 1.0 KES)")
    print(f"  Effective M: {effective_M2} (Expected: 6)")
    print(f"  Dynamic Stop Loss: {engine2.stop_loss} KES (Expected: -64.0 KES)")
    
    assert start_stake2 == 1.0, f"Expected start stake 1.0, got {start_stake2}"
    assert effective_M2 == 6, f"Expected depth M=6, got {effective_M2}"
    assert engine2.stop_loss == -64.0, f"Expected stop loss -64.0, got {engine2.stop_loss}"
    print("  ✅ Case 2 Verified!")

    # 3. Test Balance = 64 KES (< 100 KES Bare Minimum Protection)
    engine3 = AGMEngine(base_unit=1.0, min_stake=1.0)
    engine3.current_balance = 64.0
    start_stake3, effective_M3, rationale3 = engine3.compute_intelligent_martingale_parameters(balance=64.0)
    
    print(f"\n[Case 3: Balance = 64.0 KES (< 100 KES Minimum)]")
    print(f"  Rationale: {rationale3}")
    print(f"  Start Stake: {start_stake3} KES (Expected: 0.0 KES)")
    print(f"  Effective M: {effective_M3} (Expected: 0)")
    
    assert start_stake3 == 0.0, f"Expected start stake 0.0, got {start_stake3}"
    assert effective_M3 == 0, f"Expected depth M=0, got {effective_M3}"
    print("  ✅ Case 3 Capital Protection Verified!")

    # 4. Test Intelligent Watcher Growth (Tripled Balance Profit Doubling)
    engine4 = AGMEngine(base_unit=1.0, min_stake=1.0)
    engine4.current_balance = 1000.0
    engine4.initial_session_balance = 1000.0
    engine4.last_sl_scale_time = 0.0  # simulate cooldown passed
    engine4.profit = 2500.0           # profit > 2 * initial_balance (balance more than tripled)
    
    start_stake4, effective_M4, rationale4 = engine4.compute_intelligent_martingale_parameters(balance=3500.0)
    print(f"\n[Case 4: Tripled Balance Growth Watcher]")
    print(f"  Rationale: {rationale4}")
    print(f"  Growth Multiplier: {engine4.sl_scale_multiplier}x")
    assert engine4.sl_scale_multiplier == 2.0, "Expected growth scale multiplier 2.0x"
    print("  ✅ Case 4 Growth Scaling Verified!")

    print("\n🏆 ALL 64-KES RATIO STAKING & INTELLIGENT DYNAMIC STOP LOSS TESTS PASSED! 🏆")

if __name__ == "__main__":
    test_ratio_staking()
