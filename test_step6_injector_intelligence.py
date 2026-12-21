"""
Comprehensive Step 6 Verification and Rollout Test Suite for
InjectorIntelligenceAdvisor & FinalStakeInjector Integration.
"""
import os
import sys
import unittest
import tempfile
import json
from decimal import Decimal

from injector_intelligence import (
    InjectorIntelligenceAdvisor,
    InjectorContext,
    DecisionDict,
)
from final_stake_injector import (
    FinalStakeInjector,
    InjectorState,
    money,
    money_int,
)


class TestInjectorIntelligenceAdvisorUnit(unittest.TestCase):
    """Unit tests for InjectorIntelligenceAdvisor logic and safety constraints."""

    def setUp(self):
        self.temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        self.temp_file.close()
        self.state_path = self.temp_file.name

        self.cfg = {
            "enabled": True,
            "adaptive_trigger_enabled": True,
            "adaptive_boost_enabled": True,
            "adaptive_reserve_enabled": True,
            "trigger_min": 3,
            "trigger_max": 8,
            "boost_min": 0.85,
            "boost_mid": 1.20,
            "boost_max": 1.50,
            "envelope_min": 0.85,
            "envelope_max": 1.30,
            "weights": {
                "composite_strength": 0.25,
                "nro_disparity": 0.20,
                "depth_confidence": 0.15,
                "seq_pattern_prob": 0.15,
                "chaos_confidence": 0.10,
                "markov_p_hot": 0.10,
                "cold_risk_inverse": 0.05,
            }
        }
        self.advisor = InjectorIntelligenceAdvisor(config=self.cfg, state_path=self.state_path)

    def tearDown(self):
        if os.path.exists(self.state_path):
            try:
                os.remove(self.state_path)
            except Exception:
                pass

    def test_weight_normalization(self):
        """Verify that weights always sum strictly to 1.0."""
        total = sum(self.advisor.weights.values())
        self.assertAlmostEqual(total, 1.0, places=5)

        # Test custom unbalanced weights
        self.advisor.set_weights({"composite_strength": 10.0, "nro_disparity": 10.0})
        self.assertAlmostEqual(sum(self.advisor.weights.values()), 1.0, places=5)

    def test_tier1_trigger_modulation(self):
        """Test Tier 1 adaptive trigger modulation under hot vs cold regimes."""
        # Ultra hot conditions: high confidence, high composite
        ctx_hot = InjectorContext(
            base_stake=Decimal("25"),
            trigger_after_losses=5,
            available_balance=Decimal("5000"),
            safety_buffer=Decimal("5"),
            sequence_allocated_reserve=Decimal("1575"),
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=6,
            start_stake_base=Decimal("25"),
            current_scale=1.0,
            composite={"action": "HOT", "confidence": 0.95, "quadrant": "Q4_TREND_HOT"},
            nro_disparity=-2.0,  # Negative disparity = favorable
            markov_probs=[0.05, 0.05, 0.10, 0.80],  # 80% chance hot
            martingale_step=4,
            depth_confidence=0.9,
            seq_pattern_prob=0.85,
            chaos_confidence=0.9,
            cold_risk_score=0.1,
        )
        dec_hot = self.advisor.advise(ctx_hot)
        # Hot conditions should decrease trigger threshold (earlier entry)
        self.assertLessEqual(dec_hot.adaptive_trigger, 5)
        self.assertGreaterEqual(dec_hot.adaptive_trigger, self.advisor.trigger_min)

        # Hostile / cold conditions
        ctx_cold = InjectorContext(
            base_stake=Decimal("25"),
            trigger_after_losses=5,
            available_balance=Decimal("5000"),
            safety_buffer=Decimal("5"),
            sequence_allocated_reserve=Decimal("1575"),
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=6,
            start_stake_base=Decimal("25"),
            current_scale=1.0,
            composite={"action": "COLD", "confidence": 0.2, "quadrant": "Q1_NORMAL_COLD"},
            nro_disparity=3.0,  # High positive disparity = unfavorable
            markov_probs=[0.80, 0.10, 0.05, 0.05],
            martingale_step=4,
            depth_confidence=0.2,
            seq_pattern_prob=0.2,
            chaos_confidence=0.2,
            cold_risk_score=0.9,
        )
        dec_cold = self.advisor.advise(ctx_cold)
        # Cold conditions should increase trigger threshold (defensive delay)
        self.assertGreaterEqual(dec_cold.adaptive_trigger, 5)
        self.assertLessEqual(dec_cold.adaptive_trigger, self.advisor.trigger_max)

    def test_tier2_stake_boosting_clamps(self):
        """Test Tier 2 stake boosting stays strictly within defined clamps."""
        ctx = InjectorContext(
            base_stake=Decimal("25"),
            trigger_after_losses=5,
            available_balance=Decimal("5000"),
            safety_buffer=Decimal("5"),
            sequence_allocated_reserve=Decimal("1575"),
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=6,
            start_stake_base=Decimal("25"),
            current_scale=1.0,
            composite={"confidence": 0.99},
            depth_confidence=0.99,
        )
        dec = self.advisor.advise(ctx)
        self.assertGreaterEqual(dec.stake_multiplier, self.advisor.boost_min)
        self.assertLessEqual(dec.stake_multiplier, self.advisor.boost_max)
        self.assertLessEqual(dec.stake_multiplier, self.advisor.HARD_BOOST_CEILING)

    def test_solvency_headroom_clamping(self):
        """Test that advisor never advises a stake whose sequence reserve exceeds balance."""
        # Low balance scenario: available_balance is 50 KES
        ctx_low_bal = InjectorContext(
            base_stake=Decimal("25"),
            trigger_after_losses=5,
            available_balance=Decimal("50"),
            safety_buffer=Decimal("5"),
            sequence_allocated_reserve=Decimal("0"),
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=6,
            start_stake_base=Decimal("25"),
            current_scale=1.0,
        )
        dec = self.advisor.advise(ctx_low_bal)
        # Reserve for 6 bets at 25 KES would be 25 * 63 = 1575 KES.
        # But balance is only 50 KES! Headroom = 45 KES.
        # So effective_stake must be clamped so total reserve fits in headroom.
        factor = (Decimal(2) ** 6) - Decimal(1)  # 63
        required_reserve = dec.effective_stake * factor
        self.assertLessEqual(required_reserve + Decimal("5"), Decimal("50"))

    def test_bayesian_calibration_and_telemetry(self):
        """Test telemetry recording, persistence, and Bayesian calibration."""
        ctx = InjectorContext(
            base_stake=Decimal("25"),
            trigger_after_losses=5,
            available_balance=Decimal("5000"),
            safety_buffer=Decimal("5"),
            sequence_allocated_reserve=Decimal("1575"),
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=6,
            start_stake_base=Decimal("25"),
            current_scale=1.0,
        )
        dec = self.advisor.advise(ctx)
        self.assertIsInstance(dec, DecisionDict)

        # Record 10 wins and 2 losses
        for _ in range(10):
            self.advisor.record_outcome(dec, won=True)
        for _ in range(2):
            self.advisor.record_outcome(dec, won=False)

        summ = self.advisor.get_summary()
        self.assertEqual(summ["telemetry_count"], 12)
        self.assertAlmostEqual(summ["win_rate"], 10 / 12, places=2)

        # Recalibrate
        cnt, cal = self.advisor.recalibrate()
        self.assertEqual(cnt, 12)
        self.assertGreater(len(cal), 0)

        # Verify reload from disk
        advisor2 = InjectorIntelligenceAdvisor(config=self.cfg, state_path=self.state_path)
        self.assertEqual(len(advisor2.telemetry), 12)

    def test_graceful_degradation_when_disabled(self):
        """Verify neutral decision when advisor is disabled."""
        self.advisor.enabled = False
        ctx = InjectorContext(
            base_stake=Decimal("25"),
            trigger_after_losses=5,
            available_balance=Decimal("5000"),
            safety_buffer=Decimal("5"),
            sequence_allocated_reserve=Decimal("1575"),
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=6,
            start_stake_base=Decimal("25"),
            current_scale=1.0,
        )
        dec = self.advisor.advise(ctx)
        self.assertEqual(dec.adaptive_trigger, 5)
        self.assertEqual(dec.stake_multiplier, 1.0)
        self.assertEqual(dec.effective_stake, Decimal("25"))


class TestFinalStakeInjectorAdvisorIntegration(unittest.TestCase):
    """Integration tests between FinalStakeInjector and InjectorIntelligenceAdvisor."""

    def setUp(self):
        self.state_file = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        self.state_file.close()
        self.state_path = self.state_file.name

        self.telemetry_file = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        self.telemetry_file.close()
        self.telemetry_path = self.telemetry_file.name

        self.config = {
            "enabled": True,
            "trigger_after_losses": 5,
            "start_stake": 25.0,
            "max_injection_bets": 6,
            "scale_with_balance": False,
            "min_balance_required": 500.0,
            "safety_buffer": 5.0,
            "state_path": self.state_path,
            "intelligence": {
                "enabled": True,
                "adaptive_trigger_enabled": True,
                "adaptive_boost_enabled": True,
                "trigger_min": 3,
                "trigger_max": 8,
                "boost_min": 0.85,
                "boost_mid": 1.20,
                "boost_max": 1.50,
                "state_path": self.telemetry_path,
            }
        }
        self.injector = FinalStakeInjector(self.config)
        self.injector.advisor.state_path = self.telemetry_path

    def tearDown(self):
        for p in [self.state_path, self.telemetry_path]:
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass

    def test_preview_injection_with_advisor(self):
        """Verify preview_injection integrates advisor decisions seamlessly."""
        # When martingale_step < trigger, inject is False
        res1 = self.injector.preview_injection(
            base_stake=Decimal("10"),
            martingale_step=2,
            active_sequence=True,
            available_balance=Decimal("3000"),
        )
        self.assertFalse(res1["inject"])

        # When martingale_step reaches trigger under hot conditions (e.g. step=4 with depth_conf=0.95)
        res2 = self.injector.preview_injection(
            base_stake=Decimal("10"),
            martingale_step=4,
            active_sequence=True,
            available_balance=Decimal("3000"),
            depth_confidence=0.95,
            seq_pattern_prob=0.90,
        )
        # Should inject early or return valid decision
        self.assertIsNotNone(res2["decision"])
        self.assertIn("adaptive_trigger_used", res2)

    def test_sequence_lifecycle_commit_and_settle(self):
        """Test full sequence: start, preview, commit, win settlement, and telemetry update."""
        bal = Decimal("4000")
        prev = self.injector.preview_injection(
            base_stake=Decimal("20"),
            martingale_step=5,
            active_sequence=True,
            available_balance=bal,
        )
        self.assertTrue(prev["inject"])
        inj_stake = prev["injection_stake"]
        self.assertGreater(inj_stake, 0)

        bet_id = self.injector.commit_injection(
            base_stake=Decimal("20"),
            injection_stake=inj_stake,
            round_number=101,
            balance=bal,
        )
        self.assertTrue(bet_id.startswith("bet_"))
        self.assertEqual(self.injector.state, InjectorState.ACTIVE)
        self.assertEqual(self.injector.injection_step, 1)

        # Settle WIN
        settled = self.injector.settle("win", injected_amount=inj_stake, bet_id=bet_id)
        self.assertTrue(settled)
        self.assertEqual(self.injector.state, InjectorState.IDLE)
        self.assertIsNone(self.injector.pending_bet)

        # Telemetry should now have 1 win
        summ = self.injector.advisor.get_summary()
        self.assertEqual(summ["telemetry_count"], 1)
        self.assertEqual(summ["win_rate"], 1.0)


class TestRobustnessAndEdgeCases(unittest.TestCase):
    """Test resilience against edge cases: NaN, Infs, None, zero balance, extreme inputs."""

    def setUp(self):
        self.advisor = InjectorIntelligenceAdvisor({"enabled": True})

    def test_nan_and_inf_inputs(self):
        """Verify advisor gracefully handles NaN and Inf signal inputs without crashing."""
        ctx = InjectorContext(
            base_stake=Decimal("25"),
            trigger_after_losses=5,
            available_balance=Decimal("4000"),
            safety_buffer=Decimal("5"),
            sequence_allocated_reserve=Decimal("1575"),
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=6,
            start_stake_base=Decimal("25"),
            current_scale=Decimal("1.0"),
            composite={"action": "HOT", "confidence": float("nan"), "signal_strength": float("inf")},
            nro_disparity=float("-inf"),
            markov_probs=[float("nan"), 0.0, 0.0, 1.0],
            depth_confidence=float("nan"),
            seq_pattern_prob=float("inf"),
            chaos_confidence=-999.0,
            cold_risk_score=999.0,
        )
        dec = self.advisor.advise(ctx)
        self.assertIsInstance(dec, DecisionDict)
        self.assertGreaterEqual(dec.stake_multiplier, self.advisor.boost_min)
        self.assertLessEqual(dec.stake_multiplier, self.advisor.boost_max)
        self.assertGreaterEqual(dec.effective_stake, Decimal("0"))

    def test_zero_and_negative_balance(self):
        """Verify advisor handles zero or negative balance gracefully."""
        ctx = InjectorContext(
            base_stake=Decimal("25"),
            trigger_after_losses=5,
            available_balance=Decimal("-100"),
            safety_buffer=Decimal("5"),
            sequence_allocated_reserve=Decimal("0"),
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=6,
            start_stake_base=Decimal("25"),
            current_scale=Decimal("1.0"),
        )
        dec = self.advisor.advise(ctx)
        self.assertEqual(dec.effective_stake, Decimal("0"))


class TestEndToEndSimulation(unittest.TestCase):
    """Multi-round end-to-end sequence simulation."""

    def test_multi_round_progression_and_settlement(self):
        """Simulate primary martingale stepping from 0 to 6 with injector triggering at loss 5."""
        temp_state = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        temp_state.close()
        temp_tele = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        temp_tele.close()

        try:
            cfg = {
                "enabled": True,
                "trigger_after_losses": 5,
                "start_stake": 25.0,
                "max_injection_bets": 6,
                "scale_with_balance": False,
                "min_balance_required": 500.0,
                "safety_buffer": 5.0,
                "state_path": temp_state.name,
                "intelligence": {
                    "enabled": True,
                    "adaptive_trigger_enabled": True,
                    "adaptive_boost_enabled": True,
                    "state_path": temp_tele.name,
                }
            }
            injector = FinalStakeInjector(cfg)

            # Rounds 1-4: Primary losses, step < trigger -> Injector stays IDLE
            bal = Decimal("4000")
            for step in range(1, 5):
                prev = injector.preview_injection(
                    base_stake=Decimal(str(2 ** (step - 1))),
                    martingale_step=step,
                    active_sequence=True,
                    available_balance=bal,
                )
                self.assertFalse(prev["inject"])
                self.assertEqual(injector.state, InjectorState.IDLE)

            # Round 5: Primary losses reached 5 -> Injector triggers
            prev5 = injector.preview_injection(
                base_stake=Decimal("16"),
                martingale_step=5,
                active_sequence=True,
                available_balance=bal,
                depth_confidence=0.8,
            )
            self.assertTrue(prev5["inject"])
            inj5 = prev5["injection_stake"]
            self.assertGreaterEqual(inj5, Decimal("20"))

            # Place bet
            bet_id_1 = injector.commit_injection(
                base_stake=Decimal("16"),
                injection_stake=inj5,
                round_number=105,
                balance=bal,
                override_start_stake=prev5["decision"].effective_stake if prev5.get("decision") else None,
            )
            self.assertEqual(injector.state, InjectorState.ACTIVE)
            self.assertEqual(injector.injection_step, 1)

            # Round 5 crashed < 2.00 (Loss)
            injector.settle("loss", injected_amount=inj5, bet_id=bet_id_1)
            self.assertEqual(injector.state, InjectorState.ACTIVE)

            # Round 6: Secondary injection in sequence (Step 1 -> Next stake doubles: ~50 KES)
            prev6 = injector.preview_injection(
                base_stake=Decimal("32"),
                martingale_step=6,
                active_sequence=True,
                available_balance=bal,
            )
            self.assertTrue(prev6["inject"])
            inj6 = prev6["injection_stake"]
            self.assertAlmostEqual(float(inj6), float(inj5) * 2.0, delta=2.0)

            bet_id_2 = injector.commit_injection(
                base_stake=Decimal("32"),
                injection_stake=inj6,
                round_number=106,
                balance=bal,
            )
            self.assertEqual(injector.injection_step, 2)

            # Round 6 crashed >= 2.00 (WIN!)
            injector.settle("win", injected_amount=inj6, bet_id=bet_id_2)
            self.assertEqual(injector.state, InjectorState.IDLE)
            self.assertEqual(injector.injection_step, 0)
            self.assertEqual(injector.sequence_used_reserve, Decimal("0"))

            # Verify telemetry captured both outcomes (1 loss, 1 win)
            adv_summ = injector.advisor.get_summary()
            self.assertEqual(adv_summ["telemetry_count"], 2)
            self.assertEqual(adv_summ["win_rate"], 0.5)

        finally:
            for p in [temp_state.name, temp_tele.name]:
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass


if __name__ == "__main__":
    unittest.main()
