#!/usr/bin/env python3
"""
Comprehensive Compounding Engine Verification:
1. Tests P2CompoundingEngine lifecycle (register -> step 1 bet -> step 1 win -> reinvest -> step 2 bet -> completion).
2. Tests BettingManager live compounding state machine end-to-end:
   - State transition IDLE -> WAITING_BET_1 -> BET_1_PENDING
   - Settlement of Bet 1 WIN -> SKIPPING_ROUND
   - Skipping round pass -> COMPOUNDING (step 0) -> COMPOUNDING_PENDING (Bet placed automatically)
   - Settle Compounding Bet 1 WIN -> profit banked, reinvested pool compounded into next stake
   - Settle Compounding Bet 2 WIN -> target rounds reached -> COMPLETED, profits banked into cushion & reserved profits.
   - Verifies safety aborts (hard block when P1 step >= 6, soft block when trailing 2x rate collapses).
"""

import asyncio
import unittest
from collections import deque

from p2_compounding_engine import P2CompoundingEngine, CompoundingConfig
from betting_manager import BettingManager


class TestCompoundingEnginePipeline(unittest.TestCase):

    def test_p2_compounding_engine_lifecycle(self):
        """Verify P2CompoundingEngine executes compounding bets and settles properly."""
        config = CompoundingConfig(
            mode="fixed",
            depth=2,
            target=2.00,
            reinvestment_pct=0.50,
            skip_rule="never_skip",
            base_seed_stake=10.0
        )
        engine = P2CompoundingEngine(config)

        # 1. Register opportunity
        self.assertTrue(engine.register_opportunity(round_no=100, seed_stake=10.0))
        self.assertEqual(engine.state, "STEP_1_PENDING")
        self.assertEqual(engine.current_stake, 10.0)

        # 2. Step 1 wins with crash = 2.50x
        market_state = {"round_no": 100, "hot_streak_len": 1, "cold_streak_len": 0, "governor_posture": "NORMAL"}
        r1 = engine.handle_round_outcome(round_no=100, crash=2.50, market_state=market_state)
        self.assertTrue(r1["won"])
        self.assertEqual(engine.current_step, 1)

        # In fixed never_skip mode, step 1 win transitions to COMPOUNDING with compounded stake
        # Profit on 10 KES @ 2.0x = 10 KES profit
        # 50% vaulted = 5 KES, 50% reinvested = 5 KES
        # Compounded stake for step 2 = seed 10 + 5 = 15 KES
        self.assertEqual(engine.state, "COMPOUNDING")
        self.assertEqual(engine.current_stake, 15.0)
        self.assertEqual(engine.vault_banked_profit, 5.0)

        # 3. Step 2 wins with crash = 3.00x (target reached: depth=2)
        r2 = engine.handle_round_outcome(round_no=101, crash=3.00, market_state=market_state)
        self.assertTrue(r2["won"])
        self.assertEqual(r2["sequence_status"], "COMPLETED")
        self.assertEqual(engine.state, "IDLE") # Reset to IDLE ready for next sequence
        self.assertEqual(len(engine.completed_sequences), 1)

import os
import tempfile
from unittest.mock import patch


def _make_isolated_bm(tmp_dir, cfg):
    status_path = os.path.join(tmp_dir, "betting_status.json")
    errors_path = os.path.join(tmp_dir, "betting_errors.csv")
    signal_path = os.path.join(tmp_dir, "signal_state.json")
    patcher = patch.multiple(
        "betting_manager",
        BETTING_STATUS_PATH=status_path,
        BETTING_ERRORS_PATH=errors_path,
        F35_SIGNAL_PATH=signal_path,
    )
    return patcher


class _IsolatedCompoundingContext:
    def __init__(self, cfg):
        self.cfg = cfg
        self.tmp = tempfile.TemporaryDirectory()
        self.patcher = None

    def __enter__(self):
        self.patcher = patch.multiple(
            "betting_manager",
            BETTING_STATUS_PATH=os.path.join(self.tmp.name, "betting_status.json"),
            BETTING_ERRORS_PATH=os.path.join(self.tmp.name, "betting_errors.csv"),
            F35_SIGNAL_PATH=os.path.join(self.tmp.name, "signal_state.json"),
        )
        self.patcher.start()
        bm = BettingManager(config=self.cfg)
        bm.save_config_file = lambda *a, **kw: True
        bm.reserved_profits_banked = 0.0
        return bm

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if self.patcher:
                self.patcher.stop()
        finally:
            self.tmp.cleanup()


def _run_with_isolation():
    pass


# Re-bind isolated live tests inside TestCompoundingEnginePipeline
def _test_live_compounding(self):
    """Verify BettingManager prepares and transitions live compounding bets across rounds."""
    cfg = {
        "bot": {"dry_run": True, "dry_run_balance": 1000.0, "min_stake": 2.0, "enable_health_server": False},
        "strategy": {"T": 5, "M": 10, "profit_target": 100.0, "stop_loss": -200.0},
        "control": {
            "panel1_enabled": True,
            "panel2_enabled": True,
            "sec_consecutive_hits_required": 1,
            "sec_requalify_window": 5,
            "sec_requalify_hits": 1,
            "sec_profit_retain_fraction": 0.50
        }
    }
    with _IsolatedCompoundingContext(cfg) as bm:
        bm.is_stop_loss_locked = False
        bm.is_profit_target_locked = False
        bm.engine.session_active = True
        bm.session_lock_reason = ""
        bm.engine.profit = 0.0

        bm.sec_target_rounds = 2 # Chain of 2 compound rounds

        # 1. Arm secondary panel into WAITING_BET_1
        bm.sec_state = "WAITING_BET_1"
        bm.sec_base_stake = 10.0
        bm.sec_current_stake = 10.0
        bm.sec_target_multiplier = 2.00
        bm.sec_consecutive_hits = 2
        bm.sec_cooldown_rounds = 0

        # Simulate placement for Bet 1
        bm.sec_state = "BET_1_PENDING"
        bm.sec_bet_round_no = 200
        bm.sec_current_stake = 10.0

        # Run settlement on Round 200 with crash 2.20x (WIN)
        asyncio.run(bm._process_round_end(crash_val=2.20, round_no=200))

        # Bet 1 Won -> transitions to SKIPPING_ROUND
        self.assertEqual(bm.sec_state, "SKIPPING_ROUND")

        # Now Round 201 finishes (the skipped round)
        asyncio.run(bm._process_round_end(crash_val=1.50, round_no=201))

        self.assertEqual(bm.sec_state, "COMPOUNDING_PENDING")
        self.assertEqual(bm.sec_bet_round_no, 202)
        self.assertEqual(bm.sec_compound_step, 0)
        self.assertEqual(bm.sec_current_stake, 10.0)

        # Round 202 finishes with crash 2.40x (Compounding Step 1 WIN)
        asyncio.run(bm._process_round_end(crash_val=2.40, round_no=202))

        self.assertEqual(bm.sec_state, "COMPOUNDING_PENDING")
        self.assertEqual(bm.sec_bet_round_no, 203)
        self.assertEqual(bm.sec_compound_step, 1)
        self.assertEqual(bm.sec_current_stake, 15.0)
        # B2 banks 50% on Bet-1 WIN (5.0 KES) + 50% on Compound Step-1 WIN (5.0 KES)
        self.assertEqual(bm.reserved_profits_banked, 10.0)

        # Round 203 finishes with crash 2.10x (Compounding Step 2 WIN -> target reached)
        asyncio.run(bm._process_round_end(crash_val=2.10, round_no=203))

        self.assertEqual(bm.sec_state, "COMPLETED")
        self.assertGreaterEqual(bm.sec_cooldown_rounds, 2)
        self.assertEqual(bm._compound_chains_completed, 1)


def _test_compounding_aborts(self):
    """Verify safety guards: hard block when P1 step >= 6, soft block when trailing 2x rate < 20%."""
    with _IsolatedCompoundingContext({"bot": {"dry_run": True, "enable_health_server": False}}) as bm:
        bm.is_stop_loss_locked = False
        bm.is_profit_target_locked = False
        bm.engine.session_active = True
        bm.engine.profit = 0.0

        bm.sec_state = "COMPOUNDING"
        bm.sec_current_stake = 10.0
        bm.sec_target_rounds = 3
        bm.sec_compound_step = 1

        # Test Hard Block: Primary Martingale at Step 6 of 10
        bm.engine.active_bet_sequence = True
        bm.engine.martingale_step = 5 # Step 6 >= 6
        bm.engine.recent_crashes = deque([2.5]*10, maxlen=20) # healthy rate

        asyncio.run(bm._process_round_end(crash_val=1.20, round_no=300))
        self.assertEqual(bm.sec_state, "IDLE")
        self.assertGreaterEqual(bm._compound_chains_aborted_hard, 1)

        # Test Soft Block: Trailing 2x rate < 20%
        bm.sec_state = "COMPOUNDING"
        bm.engine.active_bet_sequence = False
        bm.engine.martingale_step = 0 # Primary idle
        bm.engine.recent_crashes = deque([1.10]*10, maxlen=20)

        asyncio.run(bm._process_round_end(crash_val=1.20, round_no=301))
        self.assertEqual(bm.sec_state, "IDLE")
        self.assertGreaterEqual(bm._compound_chains_aborted_soft, 1)


TestCompoundingEnginePipeline.test_betting_manager_live_compounding_state_flow = _test_live_compounding
TestCompoundingEnginePipeline.test_betting_manager_compounding_aborts = _test_compounding_aborts


if __name__ == "__main__":
    unittest.main()
