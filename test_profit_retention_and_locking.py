import unittest
from unittest.mock import MagicMock, AsyncMock, patch
import os
import tempfile

from chartpro995 import AGMEngine
from betting_manager import BettingManager


class TestProfitRetentionAndLocking(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._prev_patterns_env = os.environ.get("F35_PATTERNS_FILE")
        self._prev_ckpt_env = os.environ.get("F35_DISABLE_NRO_CHECKPOINT")
        os.environ["F35_PATTERNS_FILE"] = os.path.join(self._tmp_dir.name, "patterns.json")
        os.environ["F35_DISABLE_NRO_CHECKPOINT"] = "true"
        self.config = {
            "strategy": {
                "T": 5,
                "M": 12,
                "profit_target": 100.0,
                "stop_loss": -50.0,
                "profit_retain_fraction": 0.50,
                "auto_roll_forward": False,
            },
            "bot": {
                "start_bet_amount": 1.0,
                "dry_run": True,
                "dry_run_balance": 1000.0,
                "auto_bet": True,
            },
            "telegram": {
                "bot_token": "dummy",
                "chat_id": "12345"
            }
        }
        self.engine = AGMEngine(
            base_T=5,
            base_M=12,
            base_unit=1.0,
            profit_target=100.0,
            stop_loss=-50.0
        )
        self.manager = BettingManager(self.engine, self.config)
        self.engine = self.manager.engine
        self.engine.profit_target = 100.0
        self.engine.stop_loss = -50.0
        self.engine.profit = 0.0
        self.engine.session_active = True
        self.manager.is_profit_target_locked = False
        self.manager.is_stop_loss_locked = False
        self.manager.total_profit_retention_cycles = 0
        self.manager.session_lock_reason = ""
        self.manager.dry_run = True
        self.manager.current_balance = 1000.0
        self.manager.opening_balance = 1000.0
        self.manager.authoritative_balance = 1000.0
        self.manager.dry_run_balance = 1000.0
        self.manager.dry_run_opening_balance = 1000.0
        self.manager.reserved_profits_banked = 0.0
        self.manager.config_file_path = os.path.join(self._tmp_dir.name, "config_enhanced.yaml")
        self.manager.save_config_file = lambda *a, **k: True

    def tearDown(self):
        if self._prev_patterns_env is None:
            os.environ.pop("F35_PATTERNS_FILE", None)
        else:
            os.environ["F35_PATTERNS_FILE"] = self._prev_patterns_env
        if self._prev_ckpt_env is None:
            os.environ.pop("F35_DISABLE_NRO_CHECKPOINT", None)
        else:
            os.environ["F35_DISABLE_NRO_CHECKPOINT"] = self._prev_ckpt_env
        self._tmp_dir.cleanup()

    def test_profit_target_hits_and_locks_with_50_pct_retention(self):
        """Verify 50% profit is banked and session locks when target is reached."""
        self.manager.auto_roll_forward = False
        self.manager.profit_retain_fraction = 0.50
        self.engine.profit = 120.0
        self.manager.current_balance = 1120.0

        locked = self.manager.evaluate_session_limits_and_profit_retention(round_no=100, crash_val=2.50)

        self.assertTrue(locked)
        self.assertTrue(self.manager.is_profit_target_locked)
        self.assertFalse(self.engine.session_active)
        # 50% of 120 = 60 banked
        self.assertEqual(self.manager.reserved_profits_banked, 60.0)
        self.assertEqual(self.manager.total_profit_retention_cycles, 1)
        self.assertIn("Take-Profit Target Hit", self.manager.session_lock_reason)

    def test_auto_roll_forward_recalibrates_and_unlocks_with_available_returns(self):
        """Verify auto_roll_forward banks 50% and recalibrates the session for continuous play."""
        self.manager.auto_roll_forward = True
        self.manager.profit_retain_fraction = 0.50
        self.engine.profit = 100.0
        self.manager.current_balance = 1100.0

        locked = self.manager.evaluate_session_limits_and_profit_retention(round_no=100, crash_val=2.10)

        # Because auto_roll_forward is True, it banks 50% and recalibrates immediately
        self.assertFalse(locked)
        self.assertFalse(self.manager.is_profit_target_locked)
        self.assertTrue(self.engine.session_active)
        self.assertEqual(self.manager.reserved_profits_banked, 50.0)
        self.assertEqual(self.engine.profit, 0.0)
        self.assertEqual(self.manager.opening_balance, 1100.0)
        self.assertEqual(self.manager.total_profit_retention_cycles, 1)

    def test_manual_recalibration_resets_and_unlocked_with_returns(self):
        """Verify manual recalibration after session lock frees the engine while preserving banked profits."""
        self.manager.auto_roll_forward = False
        self.manager.profit_retain_fraction = 0.50
        self.engine.profit = 150.0
        self.manager.current_balance = 1150.0

        # Step 1: Hit target and lock
        self.manager.evaluate_session_limits_and_profit_retention(round_no=100, crash_val=3.0)
        self.assertTrue(self.manager.is_profit_target_locked)
        self.assertEqual(self.manager.reserved_profits_banked, 75.0)

        # Step 2: Manual recalibration
        report = self.manager.recalibrate_session_with_available_returns()
        
        self.assertFalse(self.manager.is_profit_target_locked)
        self.assertFalse(self.manager.is_stop_loss_locked)
        self.assertTrue(self.engine.session_active)
        self.assertEqual(self.engine.profit, 0.0)
        self.assertEqual(self.manager.opening_balance, 1150.0)
        self.assertEqual(self.manager.reserved_profits_banked, 75.0) # Banked profit preserved
        self.assertIn("RECALIBRATION", report)

    def test_stop_loss_locks_session(self):
        """Verify stop loss triggers locking and halts betting."""
        self.engine.profit = -60.0
        self.manager.current_balance = 940.0

        locked = self.manager.evaluate_session_limits_and_profit_retention(round_no=100, crash_val=1.20)

        self.assertTrue(locked)
        self.assertTrue(self.manager.is_stop_loss_locked)
        self.assertFalse(self.engine.session_active)
        self.assertIn("Stop-Loss Limit Reached", self.manager.session_lock_reason)

    def test_execute_bet_blocks_when_session_locked(self):
        """Verify execute_bet refuses to place bet when session is locked."""
        self.manager.is_profit_target_locked = True
        self.manager.session_lock_reason = "Profit target locked"
        self.engine.session_active = False

        result = self.manager._execute_bet_internal(0, 10.0)
        # Should return coroutine or boolean False
        import asyncio
        if asyncio.iscoroutine(result):
            loop = asyncio.new_event_loop()
            res_val = loop.run_until_complete(result)
            loop.close()
            self.assertFalse(res_val)
        else:
            self.assertFalse(result)


if __name__ == "__main__":
    unittest.main()
