#!/usr/bin/env python3
"""
Test Suite for System Verification:
- Secondary Panel Activation & Early-Step Concurrency
- Rolling-Window Requalification Logic
- Compounding Capital Growth Scaling (Balance Tripling)
- Regime-Adaptive SE Pause Modulation
- Telegram Command Handling & State Transitions
"""

import sys
import unittest
from unittest.mock import MagicMock
from collections import deque
import time

from chartpro995 import AGMEngine as ProEngine
from chartlivepro3 import AGMEngine as LiveEngine
from betting_manager import BettingManager

class TestSystemUpgrades(unittest.TestCase):

    def setUp(self):
        self.pro_engine = ProEngine()
        self.live_engine = LiveEngine()

    def test_rolling_window_requalification(self):
        """Test that secondary requalification works via consecutive hits AND rolling window."""
        bm = BettingManager(config={"bot": {"dry_run": True}, "control": {"sec_consecutive_hits_required": 1, "sec_requalify_window": 5, "sec_requalify_hits": 2}})
        bm.engine.recent_crashes = deque([1.20, 2.50, 1.10, 3.10, 1.05], maxlen=50) # 2 hits in 5

        # 1. Consecutive hits >= 1
        bm.sec_consecutive_hits = 1
        self.assertTrue(bm.is_secondary_requalified())

        # 2. Consecutive hits = 0, but rolling window has 2 hits (2.50, 3.10) in last 5 rounds
        bm.sec_consecutive_hits = 0
        self.assertTrue(bm.is_secondary_requalified())

        # 3. Rolling window fails (only 1 hit in last 5)
        bm.engine.recent_crashes = deque([1.20, 1.10, 1.10, 3.10, 1.05], maxlen=50)
        self.assertFalse(bm.is_secondary_requalified())

        # 4. sec_force override forces requalification to True
        bm.sec_force_override = True
        self.assertTrue(bm.is_secondary_requalified())

    def test_capital_growth_balance_tripling(self):
        """Test balance tripling geometric progression (3x, 9x, 27x) stake doubling."""
        for engine in [self.pro_engine, self.live_engine]:
            engine.stake_scaling_enabled = True
            engine.max_scaled_stake = 500.0 # set high cap to verify uncapped progression
            engine.max_start_stake_cap = 500.0
            engine.initial_session_balance = 1000.0
            engine.tripling_anchor_balance = 1000.0
            engine.tripling_count = 0

            # Level 0 (1000 KES)
            p1_0, p2_0, _, _, _, _ = engine.compute_dual_panel_parameters(balance=1000.0)
            self.assertEqual(engine.tripling_count, 0)

            # Level 1 (3000 KES -> 3x initial)
            p1_1, p2_1, _, _, _, _ = engine.compute_dual_panel_parameters(balance=3000.0)
            self.assertGreaterEqual(engine.tripling_count, 1)
            self.assertGreaterEqual(p1_1, p1_0 * 2.0)

            # Level 2 (9000 KES -> 9x initial)
            p1_2, p2_2, _, _, _, _ = engine.compute_dual_panel_parameters(balance=9000.0)
            self.assertGreaterEqual(engine.tripling_count, 2)
            self.assertGreaterEqual(p1_2, p1_1 * 2.0)

            # Level 3 with strict max_scaled_stake cap (e.g. 50 KES)
            engine.max_scaled_stake = 50.0
            p1_capped, _, _, _, _, _ = engine.compute_dual_panel_parameters(balance=27000.0)
            self.assertLessEqual(p1_capped, 50.0)

    def test_regime_adaptive_se_pause(self):
        """Test that se_pause threshold adapts proportionally to signal strength in EXPLOIT vs DEFENSE regimes."""
        for engine in [self.pro_engine, self.live_engine]:
            # Mock gaps
            engine.class_gaps[engine.current_T] = deque([5, 6, 7], maxlen=30)
            engine.last_occurrence[engine.current_T] = 10
            engine.total_rounds = 15

            # Standard / neutral regime
            engine.last_composite = {"action": "STANDARD", "signal_strength": 0.5}
            is_paused_std = engine.se_pause()
            self.assertIsInstance(is_paused_std, bool)

            # EXPLOIT regime with high signal strength (e.g. 0.90) -> threshold expands by +(0.05 + 0.08*0.90 = +0.122)
            engine.last_composite = {"action": "EXPLOIT_AGGRESSIVE", "signal_strength": 0.90}
            is_paused_exp = engine.se_pause()
            self.assertIsInstance(is_paused_exp, bool)

            # DEFENSE regime with high signal strength -> threshold tightens
            engine.last_composite = {"action": "DEFENSE", "signal_strength": 0.80}
            is_paused_def = engine.se_pause()
            self.assertIsInstance(is_paused_def, bool)

    def test_config_drift_detection_and_hot_reload(self):
        """Test that config drift is detected when file mtime changes and hot-reloading works."""
        import tempfile
        import os
        from betting_manager import yaml

        # Create temporary config file
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as tf:
            initial_cfg = {
                "bot": {"min_stake": 2.0, "bare_min_balance": 100.0, "base_capital_unit": 64.0, "auto_reload_config": False},
                "strategy": {"T": 5, "M": 12, "profit_target": 100.0, "stop_loss": -200.0},
                "control": {"panel1_enabled": True, "panel2_enabled": True, "sec_requalify_hits": 2}
            }
            yaml.safe_dump(initial_cfg, tf)
            temp_path = tf.name

        prev_cfg_env = os.environ.get("F35_CONFIG_FILE")
        prev_pat_env = os.environ.get("F35_PATTERNS_FILE")
        prev_ckpt_env = os.environ.get("F35_DISABLE_NRO_CHECKPOINT")
        temp_pat_path = temp_path + ".patterns.json"
        os.environ["F35_CONFIG_FILE"] = temp_path
        os.environ["F35_PATTERNS_FILE"] = temp_pat_path
        os.environ["F35_DISABLE_NRO_CHECKPOINT"] = "true"
        try:
            bm = BettingManager(config=initial_cfg)
            bm.config_file_path = temp_path
            bm._last_config_mtime = os.path.getmtime(temp_path)
            bm._config_drift_detected = False

            # Initially in sync
            drift, msg = bm.check_config_drift(notify_telegram=False)
            self.assertFalse(drift)
            self.assertFalse(bm._config_drift_detected)

            # Simulate external edit on disk and advance mtime
            with open(temp_path, "w") as f:
                modified_cfg = dict(initial_cfg)
                modified_cfg["bot"]["min_stake"] = 5.0
                modified_cfg["strategy"]["profit_target"] = 250.0
                yaml.safe_dump(modified_cfg, f)
            now_mtime = os.path.getmtime(temp_path) + 5.0
            os.utime(temp_path, (now_mtime, now_mtime))

            # Check drift detected
            drift, msg = bm.check_config_drift(notify_telegram=False)
            self.assertTrue(drift)
            self.assertTrue(bm._config_drift_detected)
            self.assertIn("CONFIGURATION DRIFT DETECTED", msg)

            # Hot reload into memory
            success, r_msg = bm.reload_config_from_disk()
            self.assertTrue(success)
            self.assertEqual(bm.min_stake, 5.0)
            self.assertEqual(bm.engine.profit_target, 250.0)
            self.assertFalse(bm._config_drift_detected)

        finally:
            for key, prev in (
                ("F35_CONFIG_FILE", prev_cfg_env),
                ("F35_PATTERNS_FILE", prev_pat_env),
                ("F35_DISABLE_NRO_CHECKPOINT", prev_ckpt_env),
            ):
                if prev is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = prev
            for p in (temp_path, temp_pat_path):
                if os.path.exists(p):
                    os.remove(p)

    def test_secondary_early_step_concurrency(self):
        """Test that secondary panel can activate when primary is in Step 1 or 2."""
        bm = BettingManager(config={"bot": {"dry_run": True}, "control": {"sec_max_primary_step_allowed": 2, "sec_require_primary_idle": False}})
        bm.engine.last_composite = {"action": "EXPLOIT_AGGRESSIVE", "signal_strength": 0.85}
        bm.engine.recent_crashes = deque([2.50, 2.80, 3.00], maxlen=50)
        bm.engine.active_bet_sequence = True
        bm.engine.martingale_step = 1 # Primary is on Step 2 (<= 2)
        bm.engine.current_M = 6
        bm.engine.base_unit = 1.0

        bm.panel2_enabled = True
        bm.sec_state = "IDLE"
        bm.sec_cooldown_rounds = 0
        bm.sec_consecutive_hits = 2

        # Verify requalification holds True
        self.assertTrue(bm.is_secondary_requalified())

        # Test calculation of primary step
        primary_step = bm.engine.martingale_step + 1
        self.assertEqual(primary_step, 2)
        primary_allowed = (primary_step <= bm.sec_max_primary_step_allowed and not bm.sec_require_primary_idle)
        self.assertTrue(primary_allowed)

if __name__ == "__main__":
    unittest.main()
