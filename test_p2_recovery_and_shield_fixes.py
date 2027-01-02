import ast
import os
import re
import tempfile
import types
import unittest
from collections import deque

from cockpit_config import CapitalProtectionLedger
from pattern_tracker import PreCursorPatternTracker


def _load_bm_methods(*method_names):
    """Compile selected BettingManager methods without importing flask/chartpro995."""
    with open("betting_manager.py", "r", encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src)
    bm_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BettingManager")
    want = set(method_names)
    import asyncio
    import logging
    import math
    from typing import Tuple

    ns = {
        "asyncio": asyncio,
        "logger": logging.getLogger("test_p2"),
        "math": math,
        "Tuple": Tuple,
    }
    for node in bm_cls.body:
        if isinstance(node, ast.FunctionDef) and node.name in want:
            mod = ast.Module(body=[node], type_ignores=[])
            exec(compile(mod, "betting_manager.py", "exec"), ns)
    return {name: ns[name] for name in want}


class TestPrincipalShieldSmoothRamp(unittest.TestCase):
    def test_no_3000_kes_cliff_when_crossing_tier1_on_20k_account(self):
        ledger = CapitalProtectionLedger(
            initial_principal=20000.0,
            shield_enabled=True,
            shield_trigger_mult=2.0,
            retention_enabled=True,
            retain_fraction=0.75,
            shield_tiers_enabled=True,
            min_working_runway_kes=0.0,
            max_step_lock_fraction_of_win=0.25,
        )
        # Build up to +454 KES realized profit (just below +2.5% = +500 KES tier trigger)
        ledger.record_cycle_settlement(gross_win_payout=454.0, cum_seq_spent=0.0, ts_epoch=1000.0)
        r_before, st_before = ledger.get_riskable_balance(20454.0)
        self.assertEqual(st_before["ring_fenced_principal"], 0.0)

        # Win #6487-style +344 KES -> crosses +2.5% (+500 KES)!
        ledger.record_cycle_settlement(gross_win_payout=344.0, cum_seq_spent=0.0, ts_epoch=1100.0)
        r_after, st_after = ledger.get_riskable_balance(20798.0)

        # Must NEVER jump by 3,000 KES (15% of 20k) in one win!
        step_inc = st_after["ring_fenced_principal"] - st_before["ring_fenced_principal"]
        self.assertLessEqual(step_inc, 344.0 * 0.25 + 1e-6)
        self.assertAlmostEqual(st_after["ring_fenced_principal"], 51.6, places=2)
        # Riskable balance must rise smoothly (+34.40 KES = 10% of 344 win), never plunge ~3,000 KES
        self.assertAlmostEqual(r_after - r_before, 34.4, places=2)

    def test_subsequent_wins_ramp_smoothly_up_to_tier_cap(self):
        ledger = CapitalProtectionLedger(
            initial_principal=20000.0,
            shield_enabled=True,
            retain_fraction=0.75,
            shield_tiers_enabled=True,
            min_working_runway_kes=0.0,
            max_step_lock_fraction_of_win=0.25,
        )
        ledger.record_cycle_settlement(gross_win_payout=600.0, cum_seq_spent=0.0, ts_epoch=1000.0)
        # Combined floor capped at 90% of win (540): rolling_24h_floor=450 + ring_fenced=90
        self.assertEqual(ledger.ring_fenced_principal, 90.0)
        # Losing cycle must never increase ring-fenced principal
        ledger.record_cycle_settlement(gross_win_payout=0.0, cum_seq_spent=100.0, ts_epoch=1100.0)
        self.assertEqual(ledger.ring_fenced_principal, 90.0)


class TestP2SixStepRecoveryPauseAndReserves(unittest.TestCase):
    def _make_stub(self):
        methods = _load_bm_methods(
            "_p2_effective_starting_cap",
            "_record_p2_reserve_credit",
            "_consume_p2_reserve_on_stop",
            "_record_p1_recovery_absorption",
            "_p2_compound_entry_ready",
        )
        eng = types.SimpleNamespace(
            base_unit=8.0,
            recent_crashes=deque([1.2, 1.3, 1.4, 2.5, 1.1, 1.3], maxlen=20),
            last_comp_action="STANDARD",
            last_comp_strength=0.2,
            last_deep_cold_status={},
        )
        bm = types.SimpleNamespace(
            engine=eng,
            min_stake=1.0,
            sec_base_stake=8.0,
            p2_bet1_martingale_max_depth=5,
            p2_double_cap_reserve_enabled=True,
            p2_own_reserve=0.0,
            p2_starting_cap=0.0,
            p2_cumulative_net_profit=0.0,
            p2_double_cap_milestones=0.0,
            p2_paused_for_p1_recovery=False,
            p2_pause_debt_remaining=0.0,
            p2_pause_target_budget=0.0,
            p2_reactivate_recovery_fraction=1.0,
            p2_compound_intel_entry_enabled=True,
            p2_compound_intel_min_hit_rate=0.50,
            _compute_soft_knobs=lambda: {"p2_allow": True},
            send_telegram_alert=lambda *a, **k: None,
        )
        for name, fn in methods.items():
            setattr(bm, name, types.MethodType(fn, bm))
        return bm

    def test_config_enables_6_total_steps_and_pause_reserve_flags(self):
        with open("config_enhanced.yaml", "r", encoding="utf-8") as f:
            raw = f.read()
        self.assertRegex(raw, r"bet1_martingale_max_depth:\s*5\b")
        self.assertRegex(raw, r"bet1_martingale_max_stake_mult:\s*32\.0\b")
        self.assertIn("pause_on_stop_until_recovered: true", raw)
        self.assertIn("double_cap_reserve_enabled: true", raw)
        self.assertIn("intel_entry_enabled: true", raw)

    def test_six_step_chain_cost_benchmark_and_double_cap_self_absorption(self):
        bm = self._make_stub()
        # 8 * (2^6 - 1) = 504 KES starting cap benchmark
        self.assertEqual(bm._p2_effective_starting_cap(), 504.0)
        bm._record_p2_reserve_credit(520.0, source="test_win")
        self.assertEqual(bm.p2_double_cap_milestones, 1)
        self.assertEqual(bm.p2_own_reserve, 520.0)

        absorbed, uncovered = bm._consume_p2_reserve_on_stop(504.0)
        self.assertEqual(absorbed, 504.0)
        self.assertEqual(uncovered, 0.0)
        self.assertEqual(bm.p2_own_reserve, 16.0)

    def test_pause_and_reactivate_when_p1_recovers_threshold(self):
        bm = self._make_stub()
        bm.p2_paused_for_p1_recovery = True
        bm.p2_pause_debt_remaining = 504.0
        bm.p2_pause_target_budget = 504.0
        bm.p2_reactivate_recovery_fraction = 1.0

        bm._record_p1_recovery_absorption(200.0, source="p1_step0_entry")
        self.assertTrue(bm.p2_paused_for_p1_recovery)
        self.assertEqual(bm.p2_pause_debt_remaining, 304.0)

        bm._record_p1_recovery_absorption(304.0, source="p1_deep_step")
        self.assertFalse(bm.p2_paused_for_p1_recovery)
        self.assertEqual(bm.p2_pause_debt_remaining, 0.0)

    def test_intel_compound_entry_waits_on_cold_then_fires_on_confirmed_momentum(self):
        bm = self._make_stub()
        ok, why = bm._p2_compound_entry_ready(round_no=100, primary_step_now=0)
        self.assertFalse(ok)
        self.assertIn("awaiting_support", why)

        bm.engine.recent_crashes = deque([1.4, 2.1, 2.8, 1.3, 2.4, 3.2], maxlen=20)
        ok2, why2 = bm._p2_compound_entry_ready(round_no=101, primary_step_now=0)
        self.assertTrue(ok2)
        self.assertIn("momentum_confirmed", why2)

        ok3, why3 = bm._p2_compound_entry_ready(round_no=102, primary_step_now=4)
        self.assertFalse(ok3)
        self.assertIn("p1_step=4", why3)

    def test_six_step_recovery_arms_steps_2_through_6_and_pauses_on_exhaustion(self):
        with open("betting_manager.py", "r", encoding="utf-8") as f:
            src = f.read()
        start = src.index("        # --- Handle Secondary Panel Outcome & Alerts ---\n")
        end = src.index("        elif self.sec_state == \"SKIPPING_ROUND\":\n", start)
        block = src[start:end]
        import asyncio
        import logging
        import math
        import textwrap

        def run_settle(bm, won_sec, stake, crash_val, round_no):
            fn = "def _run(self, had_active_sec, won_sec, round_no, target_mult, crash_val, stake_sec, payout_earned, profit_earned):\n" + textwrap.indent(block, "    ")
            fake_asyncio = types.SimpleNamespace(create_task=lambda coro: None)
            ns = {"asyncio": fake_asyncio, "logger": logging.getLogger("t"), "math": math}
            exec(fn, ns)
            ns["_run"](bm, True, won_sec, round_no, 2.0, crash_val, stake, stake * 2.0 if won_sec else 0.0, stake if won_sec else -stake)

        bm = self._make_stub()
        bm.sec_state = "BET_1_PENDING"
        bm.sec_current_stake = 8.0
        bm.sec_target_multiplier = 2.0
        bm.sec_recovery_step = 0
        bm.sec_recovery_cum_loss = 0.0
        bm.sec_recovery_active_on_bet = False
        bm.sec_compounding_postponed = False
        bm.sec_consecutive_hits = 0
        bm.sec_cooldown_rounds = 0
        bm.sec_loss_cooldown_rounds = 3
        bm.sec_pending_recovery_cap_units = 3.0
        bm.p2_bet1_martingale_enabled = True
        bm.p2_bet1_martingale_max_depth = 5
        bm.p2_bet1_martingale_max_stake_mult = 32.0
        bm.p2_bet1_martingale_cooldown_rounds = 1
        bm.p2_pause_on_stop_until_recovered = True
        bm.p2_generation_budget = 0.0
        bm.current_balance = 20000.0
        bm.panel1_enabled = True
        bm.recovery_enabled = True
        bm._pending_recovery_stake = 0.0
        bm._p2_pending_chain_profit = 0.0
        bm.config = {"control": {}}
        bm.get_wagerable_balance = lambda: 20000.0

        # Steps 1..5 lose (stakes 8, 16, 32, 64, 128) => must arm next recovery step each time!
        stakes = [8.0, 16.0, 32.0, 64.0, 128.0]
        for idx, stk in enumerate(stakes, start=1):
            bm.sec_state = "BET_1_PENDING"
            bm.sec_current_stake = stk
            run_settle(bm, False, stk, 1.20, 500 + idx)
            self.assertEqual(bm.sec_state, "WAITING_BET_1", f"Failed to arm after loss {idx}")
            self.assertEqual(bm.sec_recovery_step, idx)
            self.assertEqual(bm.sec_current_stake, stk * 2.0)

        # Step 6 (256 KES) loses => 6-step stop hit (cum loss = 504 KES) => P2 PAUSED for P1 recovery!
        bm.sec_state = "BET_1_PENDING"
        bm.sec_current_stake = 256.0
        run_settle(bm, False, 256.0, 1.15, 506)
        self.assertEqual(bm.sec_state, "IDLE")
        self.assertTrue(bm.p2_paused_for_p1_recovery)
        self.assertEqual(bm.p2_pause_debt_remaining, 504.0)
        self.assertEqual(bm._pending_recovery_stake, 504.0)


class TestPatternTrackerMinSampleFloor(unittest.TestCase):
    def test_calibrate_skips_low_sample_and_keeps_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            pt = PreCursorPatternTracker(storage_path=os.path.join(tmp, "patterns.json"))
            pt.similarity_threshold = 0.65
            dummy_win = [[0.5, 0.5] for _ in range(10)]
            traj = [(dummy_win, 2.5) for _ in range(25)]
            res = pt.calibrate(traj)
            self.assertTrue(res.get("skipped_low_sample"))
            self.assertEqual(pt.similarity_threshold, 0.65)


class TestP1StreakGuardAndFailedClick(unittest.TestCase):
    def test_guards_present_in_engine_and_manager(self):
        with open("betting_manager.py", "r", encoding="utf-8") as f:
            src = f.read()
        self.assertIn("FAILED_CLICK Hygiene", src)
        self.assertIn("Step-1 Streak Guard", src)
        self.assertIn("_record_p1_recovery_absorption", src)
        with open("chartpro995.py", "r", encoding="utf-8") as f:
            csrc = f.read()
        self.assertIn("Step-1 Streak Guard", csrc)


if __name__ == "__main__":
    unittest.main()
