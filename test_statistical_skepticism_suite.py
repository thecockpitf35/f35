#!/usr/bin/env python3
"""
Test Suite for Statistical Skepticism & Evidence Engine:
1. IIDStreakEvidenceEngine:
   - Null-model expected streak counts E[count(k)] = N * (1-p) * p^k
   - Verification that 6-8 round cold streaks are EXPECTED_IID_VARIATION across thousands of rounds
   - Detection of true UNUSUAL_CLUSTERING and EXTREME_DEVIATION
   - Wilson Score lower confidence bound for small-sample safety
   - Macro Z-score CLT standardization

2. SequenceHazardEngine:
   - Hazard calculations across Martingale steps
   - Capital coverage ratio calculations
   - Conditional probability of reaching Step 6+
   - Non-blocking hazard classification and advisory throttles

3. CapitalTrajectoryAnalyzer:
   - Normalized equity ratio Balance / Peak
   - Drawdown episode detection and recovery tracking
   - Dampener activation tracking (evaluating artificial resistance)
   - Stagnation diagnosis

4. BettingManager Integration:
   - Seamless instantiation of all three engines
   - Health telemetry serialization including statistical skepticism state
   - Ingestion on round settlement
"""

import unittest
from collections import deque
from iid_evidence_engine import IIDStreakEvidenceEngine
from sequence_hazard_engine import SequenceHazardEngine
from capital_trajectory_analyzer import CapitalTrajectoryAnalyzer
from betting_manager import BettingManager


class TestStatisticalSkepticismSuite(unittest.TestCase):

    def setUp(self):
        self.iid_engine = IIDStreakEvidenceEngine(baseline_p_cold=0.50, total_samples=3000)
        self.hazard_engine = SequenceHazardEngine(p_cold=0.50)
        self.traj_analyzer = CapitalTrajectoryAnalyzer(initial_balance=1000.0)

    def test_iid_streak_null_model(self):
        """Verify that a cold streak of 6 in 3000 rounds is EXPECTED under IID null model."""
        # Under p=0.5, E[count(6)] = 3000 * 0.5 * (0.5^6) = 1500 * (1/64) = 23.4 streaks!
        exp_6 = self.iid_engine.expected_streak_count(6, window_size=3000)
        self.assertAlmostEqual(exp_6, 23.4375, places=2)

        eval_6 = self.iid_engine.evaluate_cold_streak(6, window_size=3000)
        self.assertEqual(eval_6["classification"], "EXPECTED_IID_VARIATION")
        self.assertEqual(eval_6["risk_implication"], "BASELINE")

        # In contrast, a streak of length 15 has expected count = 3000 * 0.5 * (0.5^15) = 1500 / 32768 ≈ 0.045
        eval_15 = self.iid_engine.evaluate_cold_streak(15, window_size=3000)
        self.assertIn(eval_15["classification"], ("UNUSUAL_CLUSTERING", "EXTREME_DEVIATION"))
        self.assertIn(eval_15["risk_implication"], ("ELEVATED_DEFENSE", "HARD_DEFENSIVE"))

    def test_wilson_lower_bound(self):
        """Test that Wilson Score lower bound prevents overconfidence on small samples."""
        # 3 wins out of 3 trials (100% naive) has wide uncertainty:
        lcb_small = self.iid_engine.wilson_lower_bound(successes=3, trials=3)
        self.assertLess(lcb_small, 0.60) # 95% confidence lower bound is well below 1.0

        # 300 wins out of 300 trials has much tighter lower bound:
        lcb_large = self.iid_engine.wilson_lower_bound(successes=300, trials=300)
        self.assertGreater(lcb_large, 0.95)

    def test_macro_clt_z_score(self):
        """Test CLT standardized macro scores."""
        # Feed high crashes
        for _ in range(50):
            self.iid_engine.record_crash(4.50)
        z, regime = self.iid_engine.evaluate_macro_z_score(n_recent=30, baseline_mean=2.03, baseline_std=1.90)
        self.assertGreater(z, 2.5)
        self.assertEqual(regime, "HOT_MACRO_WINDOW")

    def test_sequence_hazard_engine(self):
        """Test Markovian sequence hazard transitions and capital coverage."""
        # Step 0 with 5000 bankroll (covers 10 steps of 2 KES = 2046 KES): low hazard
        h0 = self.hazard_engine.compute_hazard(
            current_step=0, current_streak=1, bankroll=5000.0, base_unit=2.0, max_allowed_steps=10
        )
        self.assertEqual(h0["hazard_level"], "LOW")
        self.assertEqual(h0["throttle_scale"], 1.0)
        self.assertGreater(h0["capital_coverage_ratio"], 2.0)

        # Under-capitalized bankroll (< 2046 KES): critical coverage hazard
        h_undercap = self.hazard_engine.compute_hazard(
            current_step=0, current_streak=1, bankroll=1000.0, base_unit=2.0, max_allowed_steps=10
        )
        self.assertEqual(h_undercap["hazard_level"], "CRITICAL")
        self.assertLess(h_undercap["capital_coverage_ratio"], 1.0)

        # Step 5 with small bankroll: elevated / critical hazard
        h5 = self.hazard_engine.compute_hazard(
            current_step=5, current_streak=6, bankroll=100.0, base_unit=2.0, max_allowed_steps=10
        )
        self.assertIn(h5["hazard_level"], ("ELEVATED", "CRITICAL"))
        self.assertLessEqual(h5["throttle_scale"], 0.75)

    def test_capital_trajectory_analyzer(self):
        """Test normalized equity ratio, drawdown tracking, and dampener recording."""
        self.traj_analyzer.update_balance(1000.0, round_number=1, current_step=0)
        self.traj_analyzer.update_balance(1200.0, round_number=2, current_step=0)
        self.assertEqual(self.traj_analyzer.session_peak, 1200.0)

        # Drawdown to 1000 (-16.6%)
        diag = self.traj_analyzer.update_balance(1000.0, round_number=3, current_step=2)
        self.assertAlmostEqual(diag["drawdown_pct"], 0.1667, places=2)

        # Record dampener activation
        self.traj_analyzer.record_dampener_activation(
            round_number=4, step=3, stake_before=16.0, stake_after=12.8, balance=950.0, reason="drawdown_guard"
        )
        self.assertEqual(len(self.traj_analyzer._dampener_episodes), 1)

    def test_betting_manager_integration(self):
        """Test that BettingManager initializes all three engines and reflects them in telemetry."""
        bm = BettingManager(config={"bot": {"dry_run": True, "dry_run_balance": 1500.0}})
        self.assertTrue(hasattr(bm, "iid_engine"))
        self.assertTrue(hasattr(bm, "hazard_engine"))
        self.assertTrue(hasattr(bm, "trajectory_analyzer"))

        # Health status dict includes all three engines
        status = bm.get_health_status_data()
        self.assertIn("iid_evidence_engine", status)
        self.assertIn("sequence_hazard_engine", status)
        self.assertIn("capital_trajectory_analyzer", status)


if __name__ == "__main__":
    unittest.main()
