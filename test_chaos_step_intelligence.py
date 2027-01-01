#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unit and Integration Tests for MartingaleStepChaosClassifier and Dynamic Stake Advisor
"""

import os
import shutil
import tempfile
import json
import unittest
from martingale_step_chaos_classifier import (
    MartingaleStepChaosClassifier,
    crash_to_class,
    CLASS_RANKS
)
from betting_manager import BettingManager


class TestMartingaleStepChaosClassifier(unittest.TestCase):
    def setUp(self):
        self.test_storage = "test_step_chaos_patterns.json"
        if os.path.exists(self.test_storage):
            os.remove(self.test_storage)
        self.classifier = MartingaleStepChaosClassifier(
            storage_path=self.test_storage,
            min_ngram=2,
            max_ngram=4,
            smoothing=1.0
        )

    def tearDown(self):
        if os.path.exists(self.test_storage):
            os.remove(self.test_storage)
        tmp = f"{self.test_storage}.tmp"
        if os.path.exists(tmp):
            os.remove(tmp)

    def test_class_mapping(self):
        self.assertEqual(crash_to_class(1.00), "Z")
        self.assertEqual(crash_to_class(1.05), "A")
        self.assertEqual(crash_to_class(1.15), "B")
        self.assertEqual(crash_to_class(2.50), "J")
        self.assertEqual(crash_to_class(15.0), "M")
        self.assertEqual(crash_to_class(150.0), "P")

    def test_trajectory_similarity(self):
        # Exact matching
        sim_exact = self.classifier._compute_trajectory_similarity(["B", "C", "D"], ["B", "C", "D"])
        self.assertEqual(sim_exact, 1.0)

        # Close trajectory
        sim_close = self.classifier._compute_trajectory_similarity(["B", "C", "D"], ["B", "C", "E"])
        self.assertGreater(sim_close, 0.70)

        # Distant trajectory
        sim_far = self.classifier._compute_trajectory_similarity(["A", "A", "A"], ["P", "P", "P"])
        self.assertLess(sim_far, 0.30)

    def test_record_step_and_attractor_learning(self):
        # Record repeated wins on Step 1 for sequence B-C-D
        seq = ["A", "B", "C", "D"]
        for r in range(1, 6):
            self.classifier.record_step_outcome(
                classes_seq=seq,
                step=1,
                won=True,
                round_no=r * 10,
                eti=25.0,
                sma5=2.20,
                action="EXPLOIT_MILD"
            )

        analysis = self.classifier.analyze_step_trajectory(
            classes_seq=seq,
            step=1,
            current_round=60,
            eti=25.0,
            sma5=2.20,
            action="EXPLOIT_MILD"
        )
        self.assertEqual(analysis["step"], 1)
        self.assertGreaterEqual(analysis["chaos_confidence"], 0.70)
        self.assertIn("STEP_SUCCESS_ATTRACTOR", analysis["classification"])
        self.assertTrue(analysis["is_catalyst"])

    def test_step_1_alpha_boost_with_capital_invariant(self):
        # Seed an attractor
        seq = ["B", "C", "D"]
        for r in range(1, 6):
            self.classifier.record_step_outcome(
                classes_seq=seq,
                step=1,
                won=True,
                round_no=r * 10,
                eti=30.0,
                sma5=2.30,
                action="EXPLOIT_AGGRESSIVE"
            )

        # Test advice with ample bankroll (1000 KES, base_unit=1, max_M=8)
        advice = self.classifier.advise_step_stake(
            step=1,
            proposed_stake=1.0,
            available_balance=1000.0,
            base_unit=1.0,
            max_M=8,
            classes_seq=seq,
            current_round=70,
            eti=30.0,
            sma5=2.30,
            action="EXPLOIT_AGGRESSIVE"
        )
        self.assertIn("CHAOS_ALPHA_BOOST", advice["mode"])
        self.assertGreater(advice["advised_stake"], 1.0)
        self.assertEqual(advice["advised_stake"], 1.35)

        # Test capital invariant capping when bankroll is small (e.g. 50 KES available, remaining ladder factor = 2^8 - 1 = 255)
        # Max safe stake = floor(50 / 255) = 1.0 (min floor)
        advice_capped = self.classifier.advise_step_stake(
            step=1,
            proposed_stake=1.0,
            available_balance=50.0,
            base_unit=1.0,
            max_M=8,
            classes_seq=seq,
            current_round=70,
            eti=30.0,
            sma5=2.30,
            action="EXPLOIT_AGGRESSIVE"
        )
        # Should be constrained to safe floor
        self.assertEqual(advice_capped["advised_stake"], 1.0)
        self.assertIn("CAPITAL_CONSTRAINED_MAX", advice_capped["mode"])

    def test_active_martingale_step_soft_doubling(self):
        # Seed a chaotic divergence repeller at Step 3 (losses)
        seq = ["A", "A", "Z"]
        for r in range(1, 6):
            self.classifier.record_step_outcome(
                classes_seq=seq,
                step=3,
                won=False,
                round_no=r * 10,
                eti=-30.0,
                sma5=1.15,
                action="DEFEND"
            )

        advice = self.classifier.advise_step_stake(
            step=3,
            proposed_stake=4.0,
            available_balance=500.0,
            base_unit=1.0,
            max_M=8,
            classes_seq=seq,
            current_round=70,
            eti=-30.0,
            sma5=1.15,
            action="DEFEND"
        )
        self.assertEqual(advice["mode"], "SOFT_DOUBLE_HALF_STEP")
        self.assertLess(advice["advised_stake"], 4.0)
        self.assertEqual(advice["advised_stake"], 3.0)


class TestBettingManagerIntegration(unittest.TestCase):
    def test_betting_manager_chaos_step_integration(self):
        bm = BettingManager()
        self.assertTrue(hasattr(bm, "chaos_step_classifier"))
        self.assertIsNotNone(bm.chaos_step_classifier)

        # Check status dictionary contains chaos summary
        status = bm.get_status_dict()
        self.assertIn("chaos_step_classifier", status)
        chaos_summary = status["chaos_step_classifier"]
        self.assertIn("total_records", chaos_summary)
        self.assertIn("step_breakdown", chaos_summary)

    def test_telegram_chaos_commands(self):
        import asyncio
        from unittest.mock import AsyncMock
        bm = BettingManager()
        bm.send_telegram_alert = AsyncMock()
        # Never let test commands rewrite the real config_enhanced.yaml
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bm.config_file_path = shutil.copy(bm.config_file_path, tmp.name)
        
        async def run_cmds():
            # 1. /chaos_config
            res = await bm.process_telegram_command("/chaos_config", "12345", "token")
            self.assertIn("CHAOS & ATTRACTOR STAKING CONFIGURATION", res)
            self.assertIn("Soft Multiplier", res)

            # 2. /set_soft_double_mult
            res = await bm.process_telegram_command("/set_soft_double_mult 0.70", "12345", "token")
            self.assertIn("0.70x", res)
            self.assertEqual(bm.config["chaos"]["soft_double_multiplier"], 0.70)

            # 3. /set_soft_double_step
            res = await bm.process_telegram_command("/set_soft_double_step 4", "12345", "token")
            self.assertIn("Step `4`", res)
            self.assertEqual(bm.config["chaos"]["soft_double_min_step"], 4)

            # 4. /soft_double toggle
            res = await bm.process_telegram_command("/soft_double off", "12345", "token")
            self.assertIn("DISABLED", res)
            self.assertFalse(bm.config["chaos"]["soft_double_enabled"])

            res = await bm.process_telegram_command("/soft_double on", "12345", "token")
            self.assertIn("ENABLED", res)
            self.assertTrue(bm.config["chaos"]["soft_double_enabled"])

            # 5. /set_chaos_boost
            res = await bm.process_telegram_command("/set_chaos_boost 0.40", "12345", "token")
            self.assertIn("+40%", res)
            self.assertEqual(bm.config["chaos"]["max_boost_pct"], 0.40)

            # 6. /set_chaos_thresholds
            res = await bm.process_telegram_command("/set_chaos_thresholds 0.70 0.58 0.40", "12345", "token")
            self.assertIn("70%", res)
            self.assertIn("58%", res)
            self.assertIn("40%", res)
            self.assertEqual(bm.config["chaos"]["boost_threshold_high"], 0.70)
            self.assertEqual(bm.config["chaos"]["boost_threshold_med"], 0.58)
            self.assertEqual(bm.config["chaos"]["defend_threshold"], 0.40)

            # 7. /set_chaos_dampen
            res = await bm.process_telegram_command("/set_chaos_dampen 0.80", "12345", "token")
            self.assertIn("0.80x", res)
            self.assertEqual(bm.config["chaos"]["step_dampen_multiplier"], 0.80)

            # 8. /chaos toggle
            res = await bm.process_telegram_command("/chaos off", "12345", "token")
            self.assertIn("DISABLED", res)
            self.assertFalse(bm.config["chaos"]["enabled"])

            # 9. /help contains chaos section
            res = await bm.process_telegram_command("/help", "12345", "token")
            self.assertIn("Chaos & Soft-Doubling Intelligence Commands", res)
            self.assertIn("/chaos_config", res)

        asyncio.run(run_cmds())


if __name__ == "__main__":
    unittest.main()
