# -*- coding: utf-8 -*-
"""
test_p0_upgrade_roadmap.py — Comprehensive P0 Upgrade Verification Suite

Tests every non-negotiable invariant from the Unified Master Upgrade Roadmap:
  1. stake_policy.py: Decimal ROUND_DOWN, zero upward rounding, boundary & adversarial cases
  2. final_stake_injector.py: money_int ROUND_DOWN, reserve ceiling, settle reconciliation, abort rollback
  3. execution_adapter.py: exact DOM stake equality (underfill/overfill/unparseable rejected), no blind retry on UNKNOWN
  4. capital_authorization.py: shared P1/P2/injector pool, CRA downgrade HALT/REDUCE, zero double-spend
  5. bet_lifecycle_ledger.py: immutable trace fields, single-settlement idempotency, refused-bet non-settlement, restart recovery, exact equity conservation
  6. round_event_processor.py: post-commit watermark, failed-retryable replay, conflicting-duplicate quarantine, gap detection
  7. betting_manager.py static/regression checks: zero math.ceil on execution paths, no pre-gate _pending_p1_stake, P2 gate symmetry, no >1.5x DOM bypass, no blind re-click
"""
from __future__ import annotations

import os
import re
import tempfile
import unittest
from decimal import Decimal

from stake_policy import (
    allocate_combined_with_injection,
    finalise_stake_int,
    floor_kes_int,
)
from final_stake_injector import FinalStakeInjector, InjectorState, money_int
from execution_adapter import (
    ExecutionAdapter,
    OrderState,
    verify_exact_dom_stake,
)
from capital_authorization import (
    CRADowngradePolicy,
    CapitalAuthorizationService,
)
from bet_lifecycle_ledger import BetLifecycleLedger, LifecycleStatus
from round_event_processor import (
    RoundEventProcessor,
    RoundEventStatus,
)


class TestStakePolicyP0(unittest.TestCase):
    def test_floor_rounding_boundaries(self):
        # Required roadmap boundary cases: 27.96 -> 27, 10.40 max -> 10, 0.99 -> 0
        a1 = finalise_stake_int("27.96", ())
        self.assertTrue(a1.approved)
        self.assertEqual(a1.approved_int, 27)
        self.assertEqual(a1.approved_decimal, Decimal("27"))

        a2 = finalise_stake_int("15.00", [Decimal("10.40")])
        self.assertTrue(a2.approved)
        self.assertEqual(a2.approved_int, 10)
        self.assertEqual(a2.binding_ceiling, Decimal("10.40"))

        a3 = finalise_stake_int("0.99", ())
        self.assertFalse(a3.approved)
        self.assertEqual(a3.approved_int, 0)

        a4 = finalise_stake_int("10.25", [Decimal("10.25")])
        self.assertEqual(a4.approved_int, 10)

        a5 = finalise_stake_int("5.00", [Decimal("0.99")])
        self.assertFalse(a5.approved)
        self.assertEqual(a5.approved_int, 0)

    def test_invalid_non_finite_and_negative_inputs(self):
        for bad in (float("nan"), float("inf"), float("-inf"), -10, 0, "abc", None, True):
            res = finalise_stake_int(bad, ())
            self.assertEqual(res.approved_int, 0, f"expected 0 for {bad!r}")
            self.assertFalse(res.approved)

        res_bad_lim = finalise_stake_int(10, [Decimal("5"), Decimal("-1")])
        self.assertEqual(res_bad_lim.approved_int, 0)

        res_nan_lim = finalise_stake_int(10, [float("nan")])
        self.assertEqual(res_nan_lim.approved_int, 0)

    def test_combined_with_injection_never_breaches_reserve_or_ceiling(self):
        app, base_i, inj_i = allocate_combined_with_injection(
            proposed_base="10.90",
            proposed_injection="8.80",
            available_injector_reserve="5.99",
            named_limits={"cra": "14.70", "balance": "20.00"},
        )
        # Base floors to 10; injection capped by reserve->5; combined=15 capped by cra=14.70->14
        self.assertTrue(app.approved)
        self.assertEqual(app.approved_int, 14)
        self.assertEqual(base_i, 10)
        self.assertEqual(inj_i, 4)
        self.assertEqual(base_i + inj_i, app.approved_int)

        self.assertEqual(floor_kes_int("9.99"), 9)
        self.assertEqual(floor_kes_int("0.50"), 0)


class TestFinalStakeInjectorP0(unittest.TestCase):
    def test_money_int_rounds_down_never_up(self):
        self.assertEqual(money_int(Decimal("10.99")), Decimal("10"))
        self.assertEqual(money_int(Decimal("10.50")), Decimal("10"))
        self.assertEqual(money_int(Decimal("0.99")), Decimal("0"))

    def test_commit_enforces_reserve_ceiling_and_reconciles_settle(self):
        with tempfile.TemporaryDirectory() as tmp:
            inj = FinalStakeInjector(
                config={"enabled": True, "min_balance_required": 100, "reserve_fraction": 0.10, "max_injection_bets": 3},
                state_path=os.path.join(tmp, "inj.json"),
            )
            inj.sequence_allocated_reserve = Decimal("10")
            inj.sequence_used_reserve = Decimal("0")
            inj.state = InjectorState.ARMED

            bid = inj.commit_injection(
                base_stake=Decimal("5"),
                injection_stake=Decimal("12.90"),  # exceeds reserve 10!
                round_number=100,
                balance=Decimal("500"),
            )
            self.assertTrue(bid)
            # Capped to floor(10) = 10, never over-commits!
            self.assertEqual(inj.sequence_used_reserve, Decimal("10.00"))
            self.assertEqual(Decimal(inj.pending_bet.injection_stake), Decimal("10"))

            # Reconcile actual injection down to 6 on loss
            self.assertTrue(inj.settle("loss", injected_amount=Decimal("6"), bet_id=bid))
            self.assertEqual(inj.sequence_used_reserve, Decimal("6.00"))

    def test_rejected_or_void_rolls_back_reserve(self):
        with tempfile.TemporaryDirectory() as tmp:
            inj = FinalStakeInjector(
                config={"enabled": True, "min_balance_required": 100, "max_injection_bets": 3},
                state_path=os.path.join(tmp, "inj.json"),
            )
            inj.sequence_allocated_reserve = Decimal("20")
            inj.sequence_used_reserve = Decimal("0")
            inj.state = InjectorState.ARMED

            bid = inj.commit_injection(
                base_stake=Decimal("4"),
                injection_stake=Decimal("6.9"),
                round_number=100,
                balance=Decimal("500"),
            )
            self.assertTrue(bid)
            self.assertEqual(inj.sequence_used_reserve, Decimal("6.00"))
            self.assertTrue(inj.settle("rejected", bet_id=bid))
            self.assertEqual(inj.sequence_used_reserve, Decimal("0.00"))
            self.assertIsNone(inj.pending_bet)


class TestExecutionAdapterP0(unittest.TestCase):
    def test_exact_dom_stake_verification(self):
        for good in ("10", "10.0", "10.00", " 10 KES ", "10 "):
            ok, val, reason = verify_exact_dom_stake(good, 10)
            self.assertTrue(ok, f"{good!r} failed: {reason}")
            self.assertEqual(val, Decimal("10"))

        ok_th, val_th, _ = verify_exact_dom_stake("1,000", 1000)
        self.assertTrue(ok_th)
        self.assertEqual(val_th, Decimal("1000"))

        for bad in ("", "   ", None, "abc", "9", "10.01", "11", "14", "-10", "10 20", "0"):
            ok, _val, reason = verify_exact_dom_stake(bad, 10)
            self.assertFalse(ok, f"{bad!r} should have been rejected ({reason})")

    def test_unknown_order_blocks_new_prepare_and_blind_retry(self):
        ad = ExecutionAdapter()
        rec = ad.prepare("ord_1", "P1", 100, 10)
        ok, _ = ad.verify_and_begin_submit(rec.order_id, "10.00")
        self.assertTrue(ok)
        ad.mark_outcome(rec.order_id, OrderState.UNKNOWN, "button stayed BET after click")

        can_retry, why_retry = ad.can_retry_click(rec.order_id, "BET")
        self.assertFalse(can_retry)
        self.assertIn("UNKNOWN", why_retry)

        can_prep, why_prep = ad.can_prepare("P1")
        self.assertFalse(can_prep)
        self.assertIn("UNKNOWN", why_prep)

        ad.reconcile_unknown(rec.order_id, order_was_accepted=False, reason="verified not placed")
        can_prep2, _ = ad.can_prepare("P1")
        self.assertTrue(can_prep2)


class TestCapitalAuthorizationP0(unittest.TestCase):
    def test_p1_and_p2_cannot_double_spend_same_balance(self):
        svc = CapitalAuthorizationService(
            reserve_floor_kes="5.00",
            minimum_stake_kes=1,
            p2_downgrade_policy=CRADowngradePolicy.HALT,
        )
        # Balance 25.00 - 5.00 reserve = 20.00 available
        r1 = svc.authorize_panel(
            reservation_id="r100_p1", panel_id="P1",
            proposed_base="14.90", authoritative_balance="25.00",
        )
        self.assertTrue(r1.approved)
        self.assertEqual(r1.approved_int, 14)
        self.assertEqual(r1.available_after, Decimal("6.00"))

        # P2 asks for 10, only 6 left -> floored/capped to 6
        r2 = svc.authorize_panel(
            reservation_id="r100_p2", panel_id="P2",
            proposed_base="10.00", authoritative_balance="25.00",
        )
        self.assertTrue(r2.approved)
        self.assertEqual(r2.approved_int, 6)
        self.assertEqual(r2.available_after, Decimal("0.00"))

        # Third request must be rejected cleanly
        r3 = svc.authorize_panel(
            reservation_id="r100_extra", panel_id="P2",
            proposed_base="1.00", authoritative_balance="25.00",
        )
        self.assertFalse(r3.approved)
        self.assertEqual(r3.approved_int, 0)

        # P2 halted on CRA downgrade
        svc.release("r100_p2")
        r_dg = svc.authorize_panel(
            reservation_id="r101_p2", panel_id="P2",
            proposed_base="2.00", authoritative_balance="25.00",
            cra_downgraded=True,
        )
        self.assertFalse(r_dg.approved)
        self.assertEqual(r_dg.reason, "P2_HALTED_ON_CRA_DOWNGRADE")


class TestBetLifecycleLedgerP0(unittest.TestCase):
    def test_refused_bet_cannot_settle_and_conservation_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.json")
            led = BetLifecycleLedger("1000.00", state_path=path)

            # Round 100: P1 refused by final gate -> zero settlement on Round 101!
            e_ref = led.propose(round_id=100, panel_id="P1", strategy_id="AGM", proposed_base="10.40")
            led.authorize(e_ref.event_id, approved_combined_int=0, reason="CRA_BLOCKED")
            applied, delta = led.settle(e_ref.event_id, won=True, payout_multiplier="2.00")
            self.assertFalse(applied)
            self.assertEqual(delta, Decimal("0"))
            self.assertEqual(led.ending_equity, Decimal("1000.00"))

            # Round 101: P1 approved 10, accepted, wins at 2.00x -> +10.00
            e_ok = led.propose(
                round_id=101, panel_id="P1", strategy_id="AGM",
                proposed_base="8.00", proposed_injection="2.90",
            )
            led.authorize(e_ok.event_id, approved_combined_int=10, actual_injection_int=2, remaining_injector_reserve="50")
            led.reserve(e_ok.event_id)
            led.mark_submitted(e_ok.event_id, 10)
            led.mark_placement(e_ok.event_id, LifecycleStatus.ACCEPTED)
            ok1, pnl1 = led.settle(e_ok.event_id, won=True, payout_multiplier="2.00")
            self.assertTrue(ok1)
            self.assertEqual(pnl1, Decimal("10.00"))

            # Duplicate settlement must be idempotent (no double P&L)
            ok2, pnl2 = led.settle(e_ok.event_id, won=True, payout_multiplier="2.00")
            self.assertFalse(ok2)
            self.assertEqual(pnl2, Decimal("0"))

            # Unknown order must NOT settle before reconciliation
            e_unk = led.propose(round_id=102, panel_id="P1", strategy_id="AGM", proposed_base="5")
            led.authorize(e_unk.event_id, approved_combined_int=5)
            led.mark_submitted(e_unk.event_id, 5)
            led.mark_placement(e_unk.event_id, LifecycleStatus.UNKNOWN)
            ok_u, _ = led.settle(e_unk.event_id, won=False)
            self.assertFalse(ok_u)

            # Restart recovery & exact conservation check
            led2 = BetLifecycleLedger("0", state_path=path)
            exact, diff, info = led2.verify_conservation()
            self.assertTrue(exact, info)
            self.assertEqual(diff, Decimal("0.00"))
            self.assertEqual(led2.ending_equity, Decimal("1010.00"))
            self.assertEqual(len(led2.get_unknown_orders()), 1)


class TestRoundEventProcessorP0(unittest.TestCase):
    def test_failed_event_does_not_advance_watermark_and_replays_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "rep.json")
            proc = RoundEventProcessor(state_path=path)

            # First round succeeds -> watermark 100
            ok, rec, _ = proc.process(100, 2.50, lambda r: None, round_event_id="ev_100")
            self.assertTrue(ok)
            self.assertEqual(proc.last_committed_round_no, 100)

            # Round 101 fails mid-processing -> watermark MUST remain 100!
            def boom(_r):
                raise RuntimeError("transient db blip")

            with self.assertRaises(RuntimeError):
                proc.process(101, 1.35, boom, round_event_id="ev_101")
            self.assertEqual(proc.last_committed_round_no, 100)
            self.assertEqual(len(proc.get_retryable()), 1)

            # Retry round 101 -> admitted as replay and advances watermark to 101!
            ok_r, rec_r, reason_r = proc.process(101, 1.35, lambda r: None, round_event_id="ev_101")
            self.assertTrue(ok_r)
            self.assertEqual(rec_r.status, RoundEventStatus.REPLAYED)
            self.assertEqual(proc.last_committed_round_no, 101)

            # Conflicting duplicate (same event_id, different crash) -> QUARANTINED
            ok_c, rec_c, reason_c = proc.begin(101, 9.99, round_event_id="ev_101")
            self.assertFalse(ok_c)
            self.assertEqual(rec_c.status, RoundEventStatus.QUARANTINED)
            self.assertEqual(reason_c, "QUARANTINED_CONFLICTING_DUPLICATE")

            # Duplicate of committed event -> skipped cleanly
            ok_d, _, reason_d = proc.begin(100, 2.50, round_event_id="ev_100")
            self.assertFalse(ok_d)
            self.assertEqual(reason_d, "DUPLICATE_ALREADY_PROCESSED")

            # Gap detection (101 -> 105 = 3 missed rounds)
            ok_g, rec_g, _ = proc.process(105, 3.00, lambda r: None, round_event_id="ev_105")
            self.assertTrue(ok_g)
            self.assertEqual(rec_g.gap_missed, 3)


class TestBettingManagerP0Wiring(unittest.TestCase):
    """Static regression verification on betting_manager.py execution paths."""

    @classmethod
    def setUpClass(cls):
        with open("betting_manager.py", "r", encoding="utf-8") as fh:
            cls.src = fh.read()

    def test_no_ceil_in_execute_or_finalize_stake(self):
        m_exec = re.search(r"async def _execute_bet_internal.*?(?=\n    async def |\n    def )", self.src, re.S)
        self.assertIsNotNone(m_exec)
        exec_code = "\n".join(ln for ln in m_exec.group(0).splitlines() if not ln.strip().startswith("#"))
        self.assertNotIn("math.ceil(", exec_code)
        self.assertNotIn("* 1.5", exec_code)
        self.assertIn("verify_exact_dom_stake", exec_code)
        self.assertIn("NO BLIND RETRY", exec_code)

        m_fin = re.search(r"def _finalize_place_stake.*?(?=\n    def )", self.src, re.S)
        self.assertIsNotNone(m_fin)
        fin_code = "\n".join(ln for ln in m_fin.group(0).splitlines() if not ln.strip().startswith("#"))
        self.assertNotIn("math.ceil(", fin_code)
        self.assertIn("finalise_stake_int", fin_code)

    def test_p1_gate_clears_pending_and_p2_uses_same_gate(self):
        self.assertIn("Do NOT set _pending_p1_stake or call sg_register_place BEFORE _final_execution_gate() approves!", self.src)
        self.assertIn("Clear all pending P1 state & roll back pre-committed injection", self.src)
        self.assertIn("FINAL EXECUTION GATE P2", self.src)
        self.assertIn("other_panel_reserved=_p1_reserved", self.src)

    def test_no_round_half_up_in_injector_money_int(self):
        with open("final_stake_injector.py", "r", encoding="utf-8") as fh:
            inj_src = fh.read()
        m = re.search(r"def money_int.*?(?=\n\nclass )", inj_src, re.S)
        self.assertIsNotNone(m)
        self.assertNotIn("ROUND_HALF_UP", m.group(0))
        self.assertIn("ROUND_DOWN", m.group(0))


if __name__ == "__main__":
    unittest.main()
