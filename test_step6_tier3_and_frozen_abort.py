# -*- coding: utf-8 -*-
"""
Unit and Integration Verification Suite:
1. Tier 3 Reserve Envelope End-to-End Wiring & Solvency Headroom Clamping
2. FROZEN State Preservation during abort_sequence & Manual Bet Resolution
3. Telegram Command Bounds & Help Menu Integration
"""

import os
import unittest
import tempfile
from decimal import Decimal
from unittest.mock import MagicMock

from final_stake_injector import FinalStakeInjector, InjectorState, PendingBet
from injector_intelligence import InjectorIntelligenceAdvisor, InjectorContext, money


class TestTier3ReserveEnvelopeAndFrozenAbort(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.state_path = os.path.join(self.tmp_dir, "injector_state.json")
        self.telemetry_path = os.path.join(self.tmp_dir, "intel_telemetry.jsonl")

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
                "adaptive_reserve_enabled": True,
                "trigger_min": 3,
                "trigger_max": 8,
                "boost_min": 0.85,
                "boost_mid": 1.20,
                "boost_max": 1.50,
                "envelope_min": 0.85,
                "envelope_max": 1.30,
                "state_path": self.telemetry_path,
            }
        }
        self.injector = FinalStakeInjector(self.config)

    def tearDown(self):
        for p in [self.state_path, self.telemetry_path]:
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass

    def test_tier3_envelope_modulation_exploit_and_defend(self):
        """Verify advisor modulates reserve envelope under EXPLOIT and DEFEND regimes."""
        adv = self.injector.advisor
        base_stake = Decimal("25")
        # Standard baseline reserve for 6 bets with start stake 25 is 25 * 63 = 1575
        factor = Decimal((2 ** 6) - 1)
        expected_base_reserve = base_stake * factor

        # 1. Neutral regime
        ctx_neutral = InjectorContext(
            base_stake=base_stake,
            trigger_after_losses=5,
            available_balance=Decimal("5000"),
            safety_buffer=Decimal("5"),
            sequence_allocated_reserve=expected_base_reserve,
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=6,
            start_stake_base=base_stake,
            composite={"action": "STANDARD", "signal_strength": 0.5},
        )
        dec_neutral = adv.advise(ctx_neutral)
        self.assertEqual(dec_neutral.effective_reserve_ceiling, expected_base_reserve)

        # 2. Aggressive exploit regime -> ceiling expands by envelope_max (1.30x)
        ctx_exploit = InjectorContext(
            base_stake=base_stake,
            trigger_after_losses=5,
            available_balance=Decimal("5000"),
            safety_buffer=Decimal("5"),
            sequence_allocated_reserve=expected_base_reserve,
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=6,
            start_stake_base=base_stake,
            composite={"action": "EXPLOIT_AGGRESSIVE", "signal_strength": 0.85},
        )
        dec_exploit = adv.advise(ctx_exploit)
        expected_expanded = money(expected_base_reserve * Decimal("1.30"))
        self.assertEqual(dec_exploit.effective_reserve_ceiling, expected_expanded)
        self.assertIn("envelope_up:1.30", dec_exploit.triggers.get("envelope_tag", ""))

        # 3. Defend regime -> ceiling contracts by envelope_min (0.85x)
        ctx_defend = InjectorContext(
            base_stake=base_stake,
            trigger_after_losses=5,
            available_balance=Decimal("5000"),
            safety_buffer=Decimal("5"),
            sequence_allocated_reserve=expected_base_reserve,
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=6,
            start_stake_base=base_stake,
            composite={"action": "DEFEND", "signal_strength": 0.80},
        )
        dec_defend = adv.advise(ctx_defend)
        expected_contracted = money(expected_base_reserve * Decimal("0.85"))
        self.assertEqual(dec_defend.effective_reserve_ceiling, expected_contracted)
        self.assertIn("envelope_down:0.85", dec_defend.triggers.get("envelope_tag", ""))

    def test_tier3_envelope_solvency_headroom_clamping(self):
        """Verify reserve envelope is clamped when available balance headroom is constrained."""
        adv = self.injector.advisor
        base_stake = Decimal("25")
        # Balance is 1600 KES, safety buffer is 5 KES -> headroom is 1595 KES
        # Base reserve is 1575 KES. With 1.30x expansion, ceiling would be 2047.50 KES, exceeding headroom!
        ctx_constrained = InjectorContext(
            base_stake=base_stake,
            trigger_after_losses=5,
            available_balance=Decimal("1600"),
            safety_buffer=Decimal("5"),
            sequence_allocated_reserve=Decimal("1575"),
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=6,
            start_stake_base=base_stake,
            composite={"action": "EXPLOIT_AGGRESSIVE", "signal_strength": 0.90},
        )
        dec = adv.advise(ctx_constrained)
        # Headroom = 1600 - 5 = 1595. Ceiling should be clamped to 1595
        self.assertLessEqual(dec.effective_reserve_ceiling, Decimal("1595"))
        self.assertIn("capped_to_headroom", dec.triggers.get("envelope_tag", ""))

    def test_preview_and_commit_injection_wires_tier3_reserve(self):
        """Verify preview_injection outputs effective_reserve_ceiling and commit propagates it."""
        bal = Decimal("5000")
        mock_engine = MagicMock()
        mock_engine.last_composite = {"action": "EXPLOIT_AGGRESSIVE", "signal_strength": 0.85}

        prev = self.injector.preview_injection(
            base_stake=Decimal("16"),
            martingale_step=5,
            active_sequence=True,
            available_balance=bal,
            engine=mock_engine,
            depth_confidence=0.85,
        )
        self.assertTrue(prev["inject"])
        dec = prev.get("decision")
        self.assertIsNotNone(dec)
        self.assertIsNotNone(dec.effective_reserve_ceiling)
        self.assertEqual(prev["effective_reserve_ceiling"], dec.effective_reserve_ceiling)

        # Commit injection with override_reserve_ceiling
        bet_id = self.injector.commit_injection(
            base_stake=Decimal("16"),
            injection_stake=prev["injection_stake"],
            round_number=201,
            balance=bal,
            override_start_stake=dec.effective_stake,
            override_reserve_ceiling=dec.effective_reserve_ceiling,
        )
        self.assertTrue(bet_id.startswith("bet_"))
        self.assertEqual(self.injector.state, InjectorState.ACTIVE)
        # Verify sequence_allocated_reserve is set to the advisor's effective_reserve_ceiling
        self.assertEqual(self.injector.sequence_allocated_reserve, dec.effective_reserve_ceiling)

    def test_frozen_state_abort_sequence_preservation(self):
        """Verify that abort_sequence does not erase pending_bet or overwrite FROZEN state."""
        bal = Decimal("5000")
        prev = self.injector.preview_injection(
            base_stake=Decimal("16"),
            martingale_step=5,
            active_sequence=True,
            available_balance=bal,
        )
        bet_id = self.injector.commit_injection(
            base_stake=Decimal("16"),
            injection_stake=prev["injection_stake"],
            round_number=301,
            balance=bal,
        )
        self.assertIsNotNone(self.injector.pending_bet)
        self.assertEqual(self.injector.pending_bet.bet_id, bet_id)

        # Simulate settle with unrecognized outcome -> state transitions to FROZEN
        settle_res = self.injector.settle(
            outcome="UNKNOWN_DISCONNECT",
            injected_amount=prev["injection_stake"],
            bet_id=bet_id,
        )
        self.assertFalse(settle_res)
        self.assertEqual(self.injector.state, InjectorState.FROZEN)
        self.assertIsNotNone(self.injector.pending_bet)

        # External abort request occurs (e.g. from cycle abort or timeout)
        self.injector.abort_sequence("telegram_cycle_abort")

        # Crucial invariant: FROZEN state and pending_bet MUST be preserved for manual resolution
        self.assertEqual(self.injector.state, InjectorState.FROZEN)
        self.assertIsNotNone(self.injector.pending_bet)
        self.assertEqual(self.injector.pending_bet.bet_id, bet_id)
        self.assertIn("abort_deferred_frozen", self.injector.last_abort_reason)

        # Manual resolution should succeed cleanly
        success, msg = self.injector.manual_resolve("win")
        self.assertTrue(success)
        self.assertEqual(self.injector.state, InjectorState.IDLE)
        self.assertIsNone(self.injector.pending_bet)

    def test_defensive_rearm_when_engine_restores_active_sequence(self):
        """Verify defensive re-arm when engine restores an active sequence but injector state file is missing/IDLE."""
        # Injector starts in IDLE (e.g. missing state file)
        self.assertEqual(self.injector.state, InjectorState.IDLE)
        init_bal = Decimal("2500")

        # Simulate BettingManager startup check: engine restored active_bet_sequence=True
        engine_active_sequence = True
        martingale_step = 3

        if (
            engine_active_sequence
            and self.injector.enabled
            and self.injector.state == InjectorState.IDLE
            and init_bal >= self.injector.min_balance_required
        ):
            rearmed = self.injector.start_sequence(init_bal)
            self.assertTrue(rearmed)

        # Injector must now be ARMED, with valid sequence_id and allocated reserve
        self.assertEqual(self.injector.state, InjectorState.ARMED)
        self.assertTrue(self.injector.is_active_sequence())
        self.assertIsNotNone(self.injector.sequence_id)
        self.assertGreater(self.injector.sequence_allocated_reserve, Decimal("0"))

    def test_restore_from_dict_and_preserve_sequence_id_and_widening(self):
        """Verify restore_from_dict restores sequence_id, widening, and state accurately."""
        saved_data = {
            "state": "ARMED",
            "sequence_id": "inj_orig_123456_test",
            "injection_step": 0,
            "allow_stop_loss_widening": True,
            "sequence_allocated_reserve": "450.00",
            "sequence_used_reserve": "0.00",
            "sequence_start_stake": "15.00",
            "sequence_start_balance": "2500.00",
        }
        res = self.injector.restore_from_dict(saved_data)
        self.assertTrue(res)
        self.assertEqual(self.injector.sequence_id, "inj_orig_123456_test")
        self.assertTrue(self.injector.allow_stop_loss_widening)
        self.assertEqual(self.injector.state, InjectorState.ARMED)
        self.assertEqual(self.injector.sequence_allocated_reserve, Decimal("450.00"))

    def test_neutral_effective_reserve_ceiling_headroom_capping(self):
        """Verify _neutral applies headroom clamping when adaptive reserve is enabled."""
        from injector_intelligence import InjectorContext
        adv = self.injector.advisor
        adv.adaptive_reserve_enabled = True

        # Headroom = 2000 - 500 - 1400 = 100
        # sequence_allocated_reserve = 500 > headroom
        ctx = InjectorContext(
            base_stake=Decimal("16"),
            trigger_after_losses=5,
            available_balance=Decimal("2000"),
            safety_buffer=Decimal("500"),
            sequence_allocated_reserve=Decimal("500"),
            sequence_used_reserve=Decimal("0"),
            injection_step=0,
            max_injection_bets=5,
            start_stake_base=Decimal("10"),
            other_exposure=Decimal("1400"),
        )
        dec = adv._neutral(ctx, "fallback_test")
        # effective_reserve_ceiling should be clamped to headroom (100.00), not the raw 500.00
        self.assertEqual(dec.effective_reserve_ceiling, Decimal("100.00"))
        self.assertEqual(dec.triggers.get("envelope_tag"), "neutral_fallback")


if __name__ == "__main__":
    unittest.main()
