# -*- coding: utf-8 -*-
"""
Unit tests for Non-Consecutive Opportunistic Compounding (P2CompoundingEngine)
"""
from p2_compounding_engine import P2CompoundingEngine, CompoundingConfig


def test_armed_state_transition_after_step1_win():
    config = CompoundingConfig(mode="refined", skip_rule="opportunistic", base_seed_stake=1.0, depth=2, target=2.0)
    engine = P2CompoundingEngine(config)

    # Initiate Step 1
    assert engine.register_opportunity(round_no=1, seed_stake=1.0) is True
    assert engine.state == "STEP_1_PENDING"

    # Step 1 win with crash = 2.50x
    market_state = {"governor_posture": "NORMAL", "garch_volatility": 0.40, "regime": "NEUTRAL", "tail_momentum_active": False}
    t1 = engine.handle_round_outcome(round_no=1, crash=2.50, market_state=market_state)

    assert t1["won"] is True
    assert engine.state == "ARMED_WAITING_OPPORTUNITY"
    assert t1["sequence_status"] == "ARMED_WAITING_OPPORTUNITY"
    assert engine.current_step == 1
    assert engine.vault_banked_profit > 0.0
    assert engine.reinvested_pool > 0.0


def test_armed_holding_during_unfavorable_conditions():
    config = CompoundingConfig(mode="refined", skip_rule="opportunistic", base_seed_stake=1.0, depth=2, target=2.0)
    engine = P2CompoundingEngine(config)

    engine.register_opportunity(round_no=1, seed_stake=1.0)
    market_ok = {"governor_posture": "NORMAL", "garch_volatility": 0.40, "regime": "NEUTRAL", "tail_momentum_active": False}
    engine.handle_round_outcome(round_no=1, crash=2.50, market_state=market_ok)
    assert engine.state == "ARMED_WAITING_OPPORTUNITY"

    # Round 2: Unfavorable elevated volatility -> holds capital
    market_turbulent = {"governor_posture": "NORMAL", "garch_volatility": 0.85, "regime": "NEUTRAL", "tail_momentum_active": False}
    t2 = engine.handle_round_outcome(round_no=2, crash=1.20, market_state=market_turbulent)

    assert t2["bet_placed"] is False
    assert engine.state == "ARMED_WAITING_OPPORTUNITY"
    assert engine.armed_wait_counter == 1
    assert engine.total_armed_skips == 1


def test_armed_execution_when_opportunity_qualifies():
    config = CompoundingConfig(mode="refined", skip_rule="opportunistic", base_seed_stake=1.0, depth=2, target=2.0)
    engine = P2CompoundingEngine(config)

    engine.register_opportunity(round_no=1, seed_stake=1.0)
    market_ok = {"governor_posture": "NORMAL", "garch_volatility": 0.40, "regime": "NEUTRAL", "tail_momentum_active": False}
    engine.handle_round_outcome(round_no=1, crash=2.50, market_state=market_ok)

    # Round 2 holds
    market_turbulent = {"governor_posture": "NORMAL", "garch_volatility": 0.85, "regime": "NEUTRAL", "tail_momentum_active": False}
    engine.handle_round_outcome(round_no=2, crash=1.20, market_state=market_turbulent)

    # Round 3: Opportunity qualifies! Executes Step 2 bet and wins
    t3 = engine.handle_round_outcome(round_no=3, crash=2.20, market_state=market_ok)
    assert t3["bet_placed"] is True
    assert t3["won"] is True
    assert t3["sequence_status"] == "COMPLETED"
    assert engine.state == "IDLE"
    assert t3["profit"] > 0.0


def test_armed_timeout_ttl_exit():
    config = CompoundingConfig(mode="refined", skip_rule="opportunistic", base_seed_stake=1.0, depth=2, target=2.0, max_armed_wait_rounds=3)
    engine = P2CompoundingEngine(config)

    engine.register_opportunity(round_no=1, seed_stake=1.0)
    market_ok = {"governor_posture": "NORMAL", "garch_volatility": 0.40, "regime": "NEUTRAL", "tail_momentum_active": False}
    engine.handle_round_outcome(round_no=1, crash=2.50, market_state=market_ok)

    # Rounds 2, 3 hold due to cold streak breaker
    market_cold = {"governor_posture": "NORMAL", "garch_volatility": 0.40, "regime": "NEUTRAL", "cold_streak_len": 5, "tail_momentum_active": False}
    engine.handle_round_outcome(round_no=2, crash=1.10, market_state=market_cold)
    engine.handle_round_outcome(round_no=3, crash=1.10, market_state=market_cold)

    # Round 4 reaches TTL (3 rounds wait)
    t4 = engine.handle_round_outcome(round_no=4, crash=1.10, market_state=market_cold)
    assert t4["sequence_status"] == "TIMEOUT_TAKE_PROFIT"
    assert engine.state == "IDLE"
    assert t4["profit"] > 0.0  # Profit banked from Step 1


def test_defensive_take_profit_exit():
    config = CompoundingConfig(mode="refined", skip_rule="opportunistic", base_seed_stake=1.0, depth=2, target=2.0)
    engine = P2CompoundingEngine(config)

    engine.register_opportunity(round_no=1, seed_stake=1.0)
    market_ok = {"governor_posture": "NORMAL", "garch_volatility": 0.40, "regime": "NEUTRAL", "tail_momentum_active": False}
    engine.handle_round_outcome(round_no=1, crash=2.50, market_state=market_ok)

    # Sudden switch to DEFENSIVE posture
    market_def = {"governor_posture": "DEFENSIVE", "garch_volatility": 0.40, "regime": "NEUTRAL", "tail_momentum_active": False}
    t_def = engine.handle_round_outcome(round_no=2, crash=1.15, market_state=market_def)

    assert t_def["sequence_status"] == "DEFENSIVE_TAKE_PROFIT"
    assert engine.state == "IDLE"
    assert t_def["profit"] > 0.0


if __name__ == "__main__":
    test_armed_state_transition_after_step1_win()
    test_armed_holding_during_unfavorable_conditions()
    test_armed_execution_when_opportunity_qualifies()
    test_armed_timeout_ttl_exit()
    test_defensive_take_profit_exit()
    print("ALL OPPORTUNISTIC TESTS PASSED 100% SUCCESSFULLY!")
