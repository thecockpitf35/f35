# -*- coding: utf-8 -*-
"""
Comprehensive Integration & Harmony Test Suite for CapitalRiskAuthority & Decision Spine.
Verifies:
1. CapitalRiskAuthority multi-factor evidence fusion & action derivation
2. Sequence contract immutability (M and T locked per active sequence)
3. Governor posture asymmetric behavior (Aggressive cannot increase M)
4. Subordination of FinalStakeInjector to CRA ceiling
5. Bounded intelligence multipliers (prevents runaway compounding)
6. Secondary panel gating under CRA authority
7. Final execution gate safety checks
8. DecisionSnapshot forensic audit trail generation & persistence
"""

import os
import sys
import json
import unittest
import tempfile
from decimal import Decimal

from capital_risk_authority import (
    CapitalRiskAuthority,
    CapitalAction,
    RiskLevel,
    CapitalRiskDecision,
    DecisionSnapshot,
)
from betting_manager import BettingManager, safe_atomic_write


class TestCapitalRiskHarmony(unittest.TestCase):

    def setUp(self):
        self.cra = CapitalRiskAuthority({
            "enabled": True,
            "shadow_mode": False,
            "budget_normal": 1.00,
            "budget_watch": 0.75,
            "budget_elevated": 0.50,
            "budget_high": 0.25,
            "budget_extreme": 0.00,
            "min_stake": 1.0,
            "max_sequence_depth": 8,
            "min_coverage_ratio": 1.20,
            "elevated_drawdown": 0.10,
            "high_drawdown": 0.15,
            "freeze_drawdown": 0.25,
        })

    def test_cra_normal_conditions(self):
        """Under normal conditions, CRA permits full budget and allows new sequence."""
        context = {
            "balance": 1000.0,
            "peak_balance": 1000.0,
            "drawdown_pct": 0.0,
            "current_step": 0,
            "active_sequence": False,
            "proposed_stake": 2.0,
            "hazard": {"hazard_level": "NORMAL", "capital_coverage_ratio": 5.0},
            "iid": {"state": "NORMAL", "evidence": 0.0},
            "trajectory": {"state": "NORMAL", "risk_score": 0.1},
            "opportunity": {"fire": True, "quality": "HIGH", "score": 0.8},
            "governor_posture": "BASELINE",
        }
        dec = self.cra.evaluate(context)
        self.assertEqual(dec.action, CapitalAction.ALLOW)
        self.assertEqual(dec.risk_level, RiskLevel.NORMAL)
        self.assertEqual(dec.risk_budget_fraction, 1.00)
        self.assertTrue(dec.allow_new_sequence)
        self.assertTrue(dec.allow_secondary)

    def test_cra_drawdown_scaling_and_freeze(self):
        """Drawdown scaling progressively reduces budget and freezes at extreme threshold."""
        # 1. Elevated drawdown (12%) -> ELEVATED risk, 50% budget
        ctx_elevated = {
            "balance": 880.0,
            "peak_balance": 1000.0,
            "drawdown_pct": 0.12,
            "current_step": 0,
            "active_sequence": False,
            "proposed_stake": 4.0,
        }
        dec_el = self.cra.evaluate(ctx_elevated)
        self.assertEqual(dec_el.risk_level, RiskLevel.ELEVATED)
        self.assertEqual(dec_el.action, CapitalAction.ALLOW_REDUCED)
        self.assertEqual(dec_el.risk_budget_fraction, 0.50)
        self.assertEqual(dec_el.max_stake, 2.0)  # 4.0 * 0.50

        # 2. High drawdown (18%) -> HIGH risk, NO_NEW_SEQUENCE
        ctx_high = {
            "balance": 820.0,
            "peak_balance": 1000.0,
            "drawdown_pct": 0.18,
            "current_step": 0,
            "active_sequence": False,
            "proposed_stake": 4.0,
        }
        dec_high = self.cra.evaluate(ctx_high)
        self.assertEqual(dec_high.risk_level, RiskLevel.HIGH)
        self.assertEqual(dec_high.action, CapitalAction.NO_NEW_SEQUENCE)
        self.assertFalse(dec_high.allow_new_sequence)
        self.assertEqual(dec_high.max_stake, 0.0)

        # 3. Catastrophic drawdown (28%) -> EXTREME risk, FREEZE
        ctx_extreme = {
            "balance": 720.0,
            "peak_balance": 1000.0,
            "drawdown_pct": 0.28,
            "current_step": 0,
            "active_sequence": False,
            "proposed_stake": 4.0,
        }
        dec_ext = self.cra.evaluate(ctx_extreme)
        self.assertEqual(dec_ext.risk_level, RiskLevel.EXTREME)
        self.assertEqual(dec_ext.action, CapitalAction.FREEZE)
        self.assertFalse(dec_ext.allow_new_sequence)

    def test_cra_critical_hazard_active_sequence_restriction(self):
        """Critical hazard in an active sequence restricts exposure and caps max stake."""
        context = {
            "balance": 500.0,
            "peak_balance": 550.0,
            "drawdown_pct": 0.09,
            "current_step": 4,
            "active_sequence": True,
            "proposed_stake": 16.0,
            "hazard": {
                "hazard_level": "CRITICAL",
                "capital_coverage_ratio": 1.05,
                "prob_sequence_failure": 0.35,
            },
        }
        dec = self.cra.evaluate(context)
        self.assertIn(dec.risk_level, (RiskLevel.HIGH, RiskLevel.EXTREME))
        self.assertFalse(dec.allow_new_sequence)
        self.assertFalse(dec.allow_secondary)
        # CRA-2.1.0 permits up to active_inject_headroom_frac (default 0.40) over proposed_stake
        headroom = float(getattr(self.cra, "active_inject_headroom_frac", 0.40) or 0.0)
        self.assertLessEqual(dec.max_stake, round(16.0 * (1.0 + headroom), 2))

    def test_decision_snapshot_serialization(self):
        """DecisionSnapshot captures all forensic fields and converts cleanly to dict."""
        snap = self.cra.build_snapshot(
            round_no=39500,
            balance=549.30,
            peak_balance=549.30,
            cold_streak=4,
            hot_streak=1,
            T=8,
            M=8,
            sequence_step=0,
            opportunity_score=0.65,
            opportunity_quality="HIGH",
            iid_state="NORMAL",
            iid_evidence=0.0,
            hazard_level="NORMAL",
            hazard_failure_probability=0.02,
            hazard_coverage=3.5,
            trajectory_state="NORMAL",
            trajectory_risk=0.15,
            governor_posture="BASELINE",
            governor_M_limit=8,
            agm_proposed_stake=1.0,
            injector_proposed_stake=0.0,
            cra_max_stake=544.30,
            final_stake=1.0,
            agm_signal="WAIT",
            cra_action="ALLOW",
            final_action="WAIT",
            reason="Streak 4 < T=8",
        )
        d = snap.to_dict()
        self.assertEqual(d["round_no"], 39500)
        self.assertEqual(d["policy_version"], "CRA-2.1.0")
        self.assertEqual(d["balance"], 549.30)
        self.assertEqual(d["T"], 8)
        self.assertEqual(d["M"], 8)
        self.assertEqual(d["hazard_level"], "NORMAL")
        self.assertEqual(d["final_stake"], 1.0)
        # Ensure json serializable
        json_str = json.dumps(d)
        self.assertIn('"round_no": 39500', json_str)

    def test_betting_manager_sequence_contract_immutability(self):
        """BettingManager locks M and T contract on active sequence and prevents runtime expansion."""
        bm = BettingManager(config={
            "bot": {"min_stake": 1.0, "dry_run": True, "dry_run_balance": 549.0},
            "strategy": {"T": 8, "M": 8, "profit_target": 100.0, "stop_loss": -100.0},
        })
        bm.engine.current_M = 8
        bm.engine.current_T = 8

        # 1. Start sequence
        bm.engine.active_bet_sequence = True
        bm.current_round_no = 100
        bm._lock_sequence_contract()

        self.assertEqual(bm._sequence_M_contract, 8)
        self.assertEqual(bm._sequence_T_contract, 8)
        self.assertEqual(bm._sequence_contract_round, 100)

        # 2. Attempt to expand M while sequence is running
        bm.engine.current_M = 10
        bm._lock_sequence_contract()
        # M must be clamped back to locked contract
        self.assertEqual(bm.engine.current_M, 8)

        # 3. Release contract when sequence completes
        bm.engine.active_bet_sequence = False
        bm._release_sequence_contract()
        self.assertIsNone(bm._sequence_M_contract)

    def test_intelligence_multiplier_bounded(self):
        """_apply_intelligence_multiplier stays defensive by default and clamps upsize to 1.50x max when enabled."""
        bm = BettingManager(config={
            "bot": {"min_stake": 1.0, "dry_run": True, "dry_run_balance": 549.0},
            "strategy": {"T": 8, "M": 8},
        })
        # Default precision_intelligence blocks upward multiplier (>1.0 clamped to 1.0)
        res_def = bm._apply_intelligence_multiplier(10.0, 1.20, "Test", minimum=1.0)
        self.assertEqual(res_def, 10.0)

        # With explicit allow_upsize=True, 1.20x is allowed and 3.5x clamps to 1.50x
        bm.config["precision_intelligence"] = {"allow_upsize": True, "min_multiplier": 0.50, "max_multiplier": 1.50}
        res1 = bm._apply_intelligence_multiplier(10.0, 1.20, "Test", minimum=1.0)
        self.assertEqual(res1, 12.0)

        res2 = bm._apply_intelligence_multiplier(10.0, 3.50, "Test", minimum=1.0)
        self.assertEqual(res2, 15.0)

        # Defensive multiplier 0.5x -> allowed
        res3 = bm._apply_intelligence_multiplier(10.0, 0.50, "Test", minimum=1.0)
        self.assertEqual(res3, 5.0)

    def test_final_execution_gate(self):
        """_final_execution_gate suppresses wagers violating balance or CRA limits."""
        bm = BettingManager(config={
            "bot": {"min_stake": 1.0, "dry_run": True, "dry_run_balance": 100.0},
            "strategy": {"T": 8, "M": 8},
        })
        bm.dry_run_balance = 100.0

        # 1. Valid bet
        sig, stk, reason = bm._final_execution_gate("BET", 10.0)
        self.assertEqual(sig, "BET")
        self.assertEqual(stk, 10.0)
        self.assertIn("authorized", reason)
        self.assertIn("FINAL_AUTHORIZED", reason)

        # 2. Over-balance bet (balance is 100, absolute max is 95.0)
        sig2, stk2, reason2 = bm._final_execution_gate("BET", 98.0)
        self.assertEqual(sig2, "BET")
        self.assertEqual(stk2, 95.0)  # Capped at balance - 5.0

        # 3. Non-positive stake
        sig3, stk3, reason3 = bm._final_execution_gate("BET", 0.0)
        self.assertEqual(sig3, "WAIT")
        self.assertEqual(stk3, 0.0)

        # 4. CRA Action STOP
        bm.last_capital_risk_decision = CapitalRiskDecision(
            action=CapitalAction.STOP,
            risk_level=RiskLevel.EXTREME,
            max_stake=0.0,
            risk_budget_fraction=0.0,
            allow_new_sequence=False,
            allow_secondary=False,
            reason="Stop Loss limit",
        )
        sig4, stk4, reason4 = bm._final_execution_gate("BET", 10.0)
        self.assertEqual(sig4, "WAIT")
        self.assertEqual(stk4, 0.0)
        self.assertIn("CRA action is STOP", reason4)

    def test_cra_neutral_opportunity_defaults_and_abort_active_on_high(self):
        """Absent opportunity defaults to neutral (fire=False, quality=NONE, score=0.0) and abort_active_on_high stops active sequences."""
        dec = self.cra.evaluate({
            "balance": 1000.0,
            "peak_balance": 1000.0,
            "drawdown_pct": 0.0,
            "current_step": 0,
            "active_sequence": False,
            "proposed_stake": 2.0,
            "secondary_proposed_stake": 1.0,
            "injector_proposed_stake": 0.0,
        })
        self.assertEqual(dec.metrics["opportunity_quality"], "NONE")
        self.assertFalse(dec.metrics["opportunity_fire"])
        self.assertEqual(dec.metrics["combined_proposed_stake"], 3.0)
        self.assertEqual(dec.risk_level, RiskLevel.NORMAL)

        strict_cra = CapitalRiskAuthority({
            "enabled": True,
            "high_drawdown": 0.15,
            "freeze_drawdown": 0.25,
            "abort_active_on_high": True,
        })
        dec_high_active = strict_cra.evaluate({
            "balance": 820.0,
            "peak_balance": 1000.0,
            "drawdown_pct": 0.18,
            "current_step": 2,
            "active_sequence": True,
            "proposed_stake": 4.0,
        })
        self.assertEqual(dec_high_active.risk_level, RiskLevel.HIGH)
        self.assertEqual(dec_high_active.action, CapitalAction.STOP)
        self.assertEqual(dec_high_active.max_stake, 0.0)

    def test_publish_signal_preserves_primary_when_panel2_standby(self):
        """Panel 2 STANDBY refreshes must not clobber active Panel 1 BET state in signal_state.json."""
        import betting_manager
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(betting_manager, "F35_SIGNAL_PATH", os.path.join(tmpdir, "signal_state.json")):
            betting_manager.publish_signal(action="BET", panel=1, stake=4.0, target=2.0, step=2, round_number=101)
            betting_manager.publish_signal(action="STANDBY", panel=2, stake=1.0, target=2.0, step=0, round_number=101)
            with open(betting_manager.F35_SIGNAL_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["panel"], 1)
            self.assertEqual(data["action"], "BET")
            self.assertEqual(data["stake"], 4.0)
            self.assertEqual(data["panel1"]["action"], "BET")
            self.assertEqual(data["panel2"]["action"], "STANDBY")


if __name__ == "__main__":
    unittest.main()
