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
import json
from round_event_processor import (
    RoundEventProcessor,
    RoundEventStatus,
)
from boxcar_recovery_engine import BoxcarRecoveryEngine
from heavy_tail_engine import HeavyTailEngine
from pbdrm_shadow_engine import PBDRMShadowEngine
from system_health_monitor import DiagnosticSeverity, SystemHealthMonitor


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

            # Unknown order must NOT settle or reconcile before explicit resolve_unknown()
            e_unk = led.propose(round_id=102, panel_id="P1", strategy_id="AGM", proposed_base="5")
            led.authorize(e_unk.event_id, approved_combined_int=5)
            led.reserve(e_unk.event_id)
            led.mark_submitted(e_unk.event_id, 5)
            led.mark_placement(e_unk.event_id, LifecycleStatus.UNKNOWN)
            ok_u, _ = led.settle(e_unk.event_id, won=False)
            self.assertFalse(ok_u)
            with self.assertRaises(ValueError):
                led.reconcile(e_unk.event_id, "must not bypass resolve_unknown")

            # Simulated P2 dry-run order must NEVER settle
            e_sim = led.propose(round_id=103, panel_id="P2", strategy_id="P2_COMPOUND", proposed_base="10")
            led.authorize(e_sim.event_id, approved_combined_int=10)
            led.mark_simulated(e_sim.event_id, 10, "dry_run")
            ok_s, _ = led.settle(e_sim.event_id, won=True)
            self.assertFalse(ok_s)

            # Restart recovery & exact conservation check
            led2 = BetLifecycleLedger("0", state_path=path)
            exact, diff, info = led2.verify_conservation()
            self.assertTrue(exact, info)
            self.assertEqual(diff, Decimal("0.00"))
            self.assertEqual(led2.ending_equity, Decimal("1010.00"))
            self.assertEqual(len(led2.get_unknown_orders()), 1)

            # Explicit resolve_unknown -> ACCEPTED -> SETTLED works cleanly
            led2.resolve_unknown(e_unk.event_id, accepted=True, evidence="sportpesa_bet_history_id_99")
            ok_res, pnl_res = led2.settle(e_unk.event_id, won=False)
            self.assertTrue(ok_res)
            self.assertEqual(pnl_res, Decimal("-5.00"))
            self.assertEqual(led2.ending_equity, Decimal("1005.00"))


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

    def test_zero_executable_math_ceil_in_betting_manager_f08(self):
        bad_lines = []
        for idx, line in enumerate(self.src.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            code_part = line.split("#", 1)[0]
            if "math.ceil(" in code_part:
                bad_lines.append((idx, stripped))
        self.assertEqual(bad_lines, [], f"Found executable math.ceil calls: {bad_lines}")

    def test_no_detached_retry_or_fallback_click_f04(self):
        m_wrap = re.search(r"async def execute_bet\(.*?(?=\n    async def _execute_bet_internal)", self.src, re.S)
        self.assertIsNotNone(m_wrap)
        wrap_code = "\n".join(ln for ln in m_wrap.group(0).splitlines() if not ln.strip().startswith("#"))
        self.assertNotIn("Retrying with fresh panels", wrap_code)
        self.assertEqual(wrap_code.count("await self._execute_bet_internal"), 1)

        m_int = re.search(r"async def _execute_bet_internal\(.*?(?=\n    async def cancel_pending_bet)", self.src, re.S)
        self.assertIsNotNone(m_int)
        int_code = "\n".join(ln for ln in m_int.group(0).splitlines() if not ln.strip().startswith("#"))
        self.assertEqual(int_code.count("await btn.click("), 1, "Fallback second btn.click() must not exist!")
        self.assertIn("verify_and_begin_submit", int_code)

    def test_unknown_order_lock_enforced_and_state_retained_f05(self):
        self.assertIn("_p1_unknown_order", self.src)
        self.assertIn("PANEL_UNKNOWN_LOCK", self.src)
        self.assertIn("P1 UNKNOWN PRESERVED", self.src)
        self.assertIn("P2 UNKNOWN PRESERVED", self.src)
        self.assertIn("exec_adapter.can_prepare", self.src)

    def test_p0_and_shadow_engines_wired_into_betting_manager(self):
        for symbol in (
            "CapitalAuthorizationService",
            "BetLifecycleLedger",
            "ExecutionAdapter",
            "RoundEventProcessor",
            "BoxcarRecoveryEngine",
            "HeavyTailEngine",
            "PBDRMShadowEngine",
            "SystemHealthMonitor",
            "SIMULATED_PLACED",
            "get_unified_runtime_status",
        ):
            self.assertIn(symbol, self.src, f"Expected {symbol} wired into betting_manager.py")


class TestDefectClosuresF01F03F09(unittest.TestCase):
    def test_f01_duplicate_reservation_rejected_and_persisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "cap.json")
            svc = CapitalAuthorizationService(reserve_floor_kes="5.00", state_path=p)
            r1 = svc.authorize_panel(reservation_id="dup_1", panel_id="P1", proposed_base="10", authoritative_balance="50")
            self.assertTrue(r1.approved)
            # Duplicate reservation_id MUST be rejected, never silently overwritten
            r_dup = svc.authorize_panel(reservation_id="dup_1", panel_id="P1", proposed_base="20", authoritative_balance="50")
            self.assertFalse(r_dup.approved)
            self.assertIn("DUPLICATE_RESERVATION_ID", r_dup.reason)
            self.assertEqual(svc.get_reservation("dup_1"), Decimal("10"))
            # Restart persistence
            svc.mark_unknown("dup_1", "click_uncertain")
            svc2 = CapitalAuthorizationService(reserve_floor_kes="5.00", state_path=p)
            self.assertEqual(svc2.get_reservation("dup_1"), Decimal("10"))
            self.assertIn("dup_1", svc2.list_reservations(state="UNKNOWN"))

    def test_f03_round_processor_persists_processing_before_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "rep.json")
            rp = RoundEventProcessor(state_path=p)
            ok, rec, why = rp.begin(500, 2.15, round_event_id="ev_500")
            self.assertTrue(ok)
            self.assertEqual(why, "ADMITTED")
            # Inspect disk IMMEDIATELY before commit() -> must contain PROCESSING!
            with open(p, "r", encoding="utf-8") as fh:
                disk = json.load(fh)
            statuses = {e["event_id"]: e["status"] for e in disk["events"]}
            self.assertEqual(statuses.get("ev_500"), "PROCESSING")
            self.assertIsNone(disk["last_committed_round_no"])
            # Simulated crash restart promotes PROCESSING -> FAILED_RETRYABLE (watermark untouched)
            rp2 = RoundEventProcessor(state_path=p)
            self.assertIsNone(rp2.last_committed_round_no)
            self.assertEqual(len(rp2.get_retryable()), 1)
            ok2, rec2, why2 = rp2.begin(500, 2.15, round_event_id="ev_500")
            self.assertTrue(ok2)
            self.assertEqual(why2, "REPLAY_ADMITTED")
            rp2.commit(rec2.event_id)
            self.assertEqual(rp2.last_committed_round_no, 500)

    def test_f09_execution_adapter_persists_and_promotes_submitting_on_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "exec.json")
            ad = ExecutionAdapter(state_path=p)
            ad.prepare("ord_crash", "P1", 700, 15)
            ok, _ = ad.verify_and_begin_submit("ord_crash", "15.00")
            self.assertTrue(ok)
            # Simulate hard crash mid-click before outcome is recorded
            ad2 = ExecutionAdapter(state_path=p)
            rec = ad2.get_order("ord_crash")
            self.assertIsNotNone(rec)
            self.assertEqual(rec.state, OrderState.UNKNOWN)
            can_p, why_p = ad2.can_prepare("P1")
            self.assertFalse(can_p)
            self.assertIn("UNKNOWN", why_p)

    def test_injector_actual_injection_stake_used_for_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            inj = FinalStakeInjector(
                config={"enabled": True, "min_balance_required": 100, "max_injection_bets": 3},
                state_path=os.path.join(tmp, "inj2.json"),
            )
            inj.sequence_allocated_reserve = Decimal("30")
            inj.state = InjectorState.ARMED
            bid = inj.commit_injection(Decimal("5"), Decimal("10"), 10, Decimal("500"))
            self.assertTrue(bid)
            self.assertTrue(inj.settle("loss", injected_amount=Decimal("7"), bet_id=bid))
            self.assertEqual(inj.sequence_used_reserve, Decimal("7.00"))


class TestShadowResearchAndHealthEnginesF10(unittest.TestCase):
    def test_boxcar_recovery_tracks_right_censored_non_recovery(self):
        eng = BoxcarRecoveryEngine(window_size=6, min_plateau_rounds=4, recovery_threshold=2.0, censor_after_rounds=5)
        for rno in range(1, 8):
            eng.update(rno, 1.50)
        st = eng.get_status()
        self.assertTrue(st["in_plateau"])
        self.assertFalse(st["betting_permission"])
        self.assertFalse(st["guaranteed_countdown"])
        # Break downward and stay below 2.0 past censor horizon
        for rno in range(8, 16):
            eng.update(rno, 1.05)
        st2 = eng.get_status()
        self.assertGreaterEqual(st2["right_censored_non_recoveries"], 1)

    def test_heavy_tail_engine_separates_classical_and_robust_dispersion(self):
        ht = HeavyTailEngine(window_size=30, short_window=10)
        for i in range(1, 25):
            ht.update(i, 100.0 if i == 20 else 1.40)
        st = ht.get_status()
        self.assertTrue(st["ready"])
        self.assertFalse(st["betting_permission"])
        self.assertGreater(st["classical"]["mean"], st["robust"]["median"])
        self.assertGreater(st["quantiles"]["p99"], st["quantiles"]["p50"])
        self.assertIn("tail_asymmetry_p95_p10", st)

    def test_pbdrm_shadow_locked_and_deterministic(self):
        p1 = PBDRMShadowEngine(window_size=30)
        p2 = PBDRMShadowEngine(window_size=30)
        self.assertFalse(p1.BETTING_PERMISSION)
        for i in range(1, 20):
            ctx = {"player_count": 100 + i * 5, "total_win": 1000.0 + i * 50.0}
            c = 2.5 if i % 2 == 0 else 1.3
            s1 = p1.update(i, c, player_context=ctx)
            s2 = p2.update(i, c, player_context=ctx)
        self.assertEqual(s1["shadow_p_ge_target"], s2["shadow_p_ge_target"])
        self.assertEqual(s1["calibration_brier"], s2["calibration_brier"])
        self.assertEqual(s1["promotion_gate"], "LOCKED_SHADOW_ONLY")
        self.assertIsNotNone(s1["player_context_associations"]["player_count"]["pearson_r"])
        self.assertEqual(
            s1["player_context_associations"]["player_count"]["interpretation"],
            "CORRELATIONAL_ONLY_NOT_CAUSAL",
        )

    def test_system_health_monitor_classifies_levels(self):
        with tempfile.TemporaryDirectory() as tmp:
            hm = SystemHealthMonitor(log_path=os.path.join(tmp, "diag.jsonl"))
            self.assertEqual(hm.evaluate()["overall_status"], "HEALTHY")
            hm.record(DiagnosticSeverity.LEVEL_2_DEGRADED, "shadow", "ERR", "blip")
            self.assertEqual(hm.evaluate()["overall_status"], "DEGRADED")
            hm.record(DiagnosticSeverity.LEVEL_3_CRITICAL, "exec", "UNK", "unknown")
            self.assertEqual(hm.evaluate(unknown_orders=1)["overall_status"], "CRITICAL_HOLD")


class TestRejoinderFinalIntegration(unittest.TestCase):
    def test_virtual_money_lifecycle_strictly_isolated_from_real_equity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger_virt.json")
            led = BetLifecycleLedger("1000.00", state_path=path)

            # Virtual win: PROPOSED -> AUTHORIZED -> RESERVED -> SIMULATED_SUBMITTED -> SIMULATED_PLACED -> SIMULATED_SETTLED
            ev = led.propose(round_id=200, panel_id="P1", strategy_id="AGM_PRIMARY", proposed_base="10.00", event_id="v_200")
            led.authorize(ev.event_id, approved_combined_int=10, reason="dry_ok")
            led.reserve(ev.event_id, "dry_res")
            led.mark_simulated_submitted(ev.event_id, 10, "dry_order=v_200")
            led.mark_simulated(ev.event_id, 10, "dry_run_p1")

            # Real settle() MUST refuse SIMULATED_PLACED entries
            ok_real, pnl_real = led.settle(ev.event_id, won=True, payout_multiplier="2.00")
            self.assertFalse(ok_real)
            self.assertEqual(pnl_real, Decimal("0"))

            # Virtual settle updates ONLY virtual_realized_pnl
            ok_v1, pnl_v1 = led.settle_simulated(ev.event_id, won=True, payout_multiplier="2.00", note="dry_win")
            self.assertTrue(ok_v1)
            self.assertEqual(pnl_v1, Decimal("10.00"))
            self.assertEqual(led.virtual_realized_pnl, Decimal("10.00"))
            self.assertEqual(led.realized_pnl, Decimal("0.00"))
            self.assertEqual(led.ending_equity, Decimal("1000.00"))

            # Duplicate virtual settlement is idempotent
            ok_v2, pnl_v2 = led.settle_simulated(ev.event_id, won=True, payout_multiplier="2.00", note="dup")
            self.assertFalse(ok_v2)
            self.assertEqual(pnl_v2, Decimal("0"))
            self.assertEqual(led.virtual_realized_pnl, Decimal("10.00"))

            # Virtual rejection: SIMULATED_SUBMITTED -> SIMULATED_REJECTED
            ev_r = led.propose(round_id=201, panel_id="P2", strategy_id="P2_COMPOUND", proposed_base="5.00", event_id="v_201")
            led.authorize(ev_r.event_id, approved_combined_int=5)
            led.reserve(ev_r.event_id)
            led.mark_simulated_submitted(ev_r.event_id, 5)
            led.mark_simulated_rejected(ev_r.event_id, "dry_invalid_dom")
            self.assertEqual(led.get_entry("v_201").placement_status, LifecycleStatus.SIMULATED_REJECTED)

            # Physical SUBMITTED -> SIMULATED_PLACED MUST be illegal
            ev_bad = led.propose(round_id=202, panel_id="P1", strategy_id="AGM", proposed_base="5.00", event_id="live_202")
            led.authorize(ev_bad.event_id, approved_combined_int=5)
            led.reserve(ev_bad.event_id)
            led.mark_submitted(ev_bad.event_id, 5)
            with self.assertRaises(ValueError):
                led.mark_simulated(ev_bad.event_id, 5, "illegal_cross_lane")

            # Restart preserves virtual ledger isolation and exact real conservation
            led2 = BetLifecycleLedger("0", state_path=path)
            self.assertEqual(led2.virtual_realized_pnl, Decimal("10.00"))
            self.assertEqual(led2.realized_pnl, Decimal("0.00"))
            exact, diff, info = led2.verify_conservation()
            self.assertTrue(exact, info)
            self.assertEqual(diff, Decimal("0.00"))
            vsum = led2.virtual_summary()
            self.assertEqual(vsum["virtual_settled_count"], 1)
            self.assertEqual(vsum["simulated_status_counts"].get("SIMULATED_REJECTED"), 1)
            self.assertTrue(vsum["isolated_from_real_equity"])

    def test_execution_adapter_dry_run_never_enters_submitting_or_clicks(self):
        ad = ExecutionAdapter()
        rec = ad.prepare("dry_ord_1", "P1", 300, 10)
        ok, why = ad.verify_and_begin_submit(rec.order_id, "10.00", dry_run=True)
        self.assertTrue(ok)
        self.assertEqual(why, "SIMULATED_SUBMITTED")
        self.assertEqual(ad.get_order(rec.order_id).state, OrderState.SIMULATED_SUBMITTED)
        self.assertEqual(ad.get_order(rec.order_id).click_count, 0)
        ad.mark_outcome(rec.order_id, OrderState.SIMULATED_PLACED, "dry_ok")
        can_prep, _ = ad.can_prepare("P1")
        self.assertTrue(can_prep)

        rec_bad = ad.prepare("dry_ord_2", "P2", 301, 10)
        ok_b, _ = ad.verify_and_begin_submit(rec_bad.order_id, "11.00", dry_run=True)
        self.assertFalse(ok_b)
        self.assertEqual(ad.get_order(rec_bad.order_id).state, OrderState.SIMULATED_REJECTED)
        self.assertEqual(ad.get_order(rec_bad.order_id).click_count, 0)

    def test_shadow_engines_persist_state_and_full_player_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            bp = os.path.join(tmp, "boxcar.json")
            hp = os.path.join(tmp, "heavy.json")
            pp = os.path.join(tmp, "pbdrm.json")

            bx = BoxcarRecoveryEngine(window_size=6, min_plateau_rounds=4, censor_after_rounds=4, state_path=bp)
            ht = HeavyTailEngine(window_size=30, short_window=10, state_path=hp)
            pb = PBDRMShadowEngine(window_size=30, state_path=pp)

            for r in range(1, 20):
                val = 1.50 if r <= 8 else (50.0 if r == 15 else 1.10)
                bx.update(r, val)
                ht.update(r, val)
                pb.update(r, val, player_context={
                    "player_count": 100 + r * 2,
                    "player_count_peak": 120 + r * 2,
                    "player_count_at_crash": 40 + r,
                    "player_count_final": 10 + r,
                    "total_bets_placed": 150 + r * 3,
                    "total_stake": 5000.0 + r * 100,
                    "total_win": 3000.0 + r * 80,
                    "total_win_peak_kes": 3200.0 + r * 90,
                    "cashout_ratio": 0.65 + (r * 0.005),
                })

            bx_s = bx.get_status()
            ht_s = ht.get_status()
            pb_s = pb.get_status()

            bx2 = BoxcarRecoveryEngine(window_size=6, min_plateau_rounds=4, censor_after_rounds=4, state_path=bp)
            ht2 = HeavyTailEngine(window_size=30, short_window=10, state_path=hp)
            pb2 = PBDRMShadowEngine(window_size=30, state_path=pp)

            self.assertEqual(bx2.get_status()["last_round_no"], bx_s["last_round_no"])
            self.assertEqual(bx2.get_status()["right_censored_non_recoveries"], bx_s["right_censored_non_recoveries"])
            self.assertEqual(ht2.get_status()["sample_size"], ht_s["sample_size"])
            self.assertEqual(pb2.get_status()["shadow_p_ge_target"], pb_s["shadow_p_ge_target"])
            self.assertEqual(pb2.get_status()["calibration_brier"], pb_s["calibration_brier"])
            for field in (
                "player_count",
                "player_count_peak",
                "player_count_at_crash",
                "player_count_final",
                "total_bets_placed",
                "total_stake",
                "total_win",
                "total_win_peak_kes",
                "cashout_ratio",
            ):
                self.assertIn(field, pb2.get_status()["player_context_associations"])
                self.assertEqual(
                    pb2.get_status()["player_context_associations"][field]["interpretation"],
                    "CORRELATIONAL_ONLY_NOT_CAUSAL",
                )

    def test_adaptive_governor_research_snapshot_is_read_only(self):
        from adaptive_governor import AdaptiveGovernor
        gov = AdaptiveGovernor(base_config={}, bankroll=2500.0)
        snap_before = gov.snapshot()
        self.assertIsNone(snap_before.get("research_context"))
        gov.attach_research_snapshot({"round_no": 42, "boxcar": {"in_plateau": False}})
        snap_after = gov.snapshot()
        self.assertEqual(snap_after["research_context"]["round_no"], 42)
        self.assertEqual(snap_after.get("state"), snap_before.get("state"))

    def test_reconcile_unknown_order_coordinates_all_authorities(self):
        import ast
        import types
        from typing import Optional

        with open("betting_manager.py", "r", encoding="utf-8") as fh:
            src = fh.read()
        tree = ast.parse(src)
        method_src = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "reconcile_unknown_order":
                method_src = ast.get_source_segment(src, node)
                break
        self.assertIsNotNone(method_src)
        # Dedent class method and bind onto a minimal stub harness
        lines = method_src.splitlines()
        indent = len(lines[0]) - len(lines[0].lstrip())
        dedented = "\n".join(ln[indent:] if len(ln) >= indent else ln for ln in lines)
        ns = {
            "Optional": Optional,
            "OrderState": OrderState,
            "LifecycleStatus": LifecycleStatus,
            "InjectorState": InjectorState,
            "DiagnosticSeverity": DiagnosticSeverity,
        }
        exec(dedented, ns)
        reconcile_fn = ns["reconcile_unknown_order"]

        with tempfile.TemporaryDirectory() as tmp:
            stub = types.SimpleNamespace()
            stub._ensure_p0_authorities = lambda: None
            stub.exec_adapter = ExecutionAdapter(state_path=os.path.join(tmp, "exec.json"))
            stub.bet_ledger = BetLifecycleLedger("500.00", state_path=os.path.join(tmp, "led.json"))
            stub.capital_auth = CapitalAuthorizationService(reserve_floor_kes="5.00", state_path=os.path.join(tmp, "cap.json"))
            stub.injector = FinalStakeInjector(config={"enabled": True, "min_balance_required": 100, "max_injection_bets": 3}, state_path=os.path.join(tmp, "inj.json"))
            stub.injector.sequence_allocated_reserve = Decimal("20")
            stub.injector.state = InjectorState.ARMED
            inj_bid = stub.injector.commit_injection(Decimal("5"), Decimal("5"), 500, Decimal("500"))
            stub.injector.settle("unknown", bet_id=inj_bid)
            stub.health_monitor = SystemHealthMonitor(log_path=os.path.join(tmp, "diag.jsonl"))
            stub._emit_diag = lambda sev, comp, code, msg, **kw: stub.health_monitor.record(sev, comp, code, msg, **kw)

            oid = "P1_r500_unk"
            stub.capital_auth.authorize_panel(reservation_id=oid, panel_id="P1", proposed_base="10", authoritative_balance="500")
            stub.capital_auth.mark_unknown(oid, "click_timeout")
            stub.exec_adapter.prepare(oid, "P1", 500, 10)
            stub.exec_adapter.verify_and_begin_submit(oid, "10.00", dry_run=False)
            stub.exec_adapter.mark_outcome(oid, OrderState.UNKNOWN, "click_timeout")
            ev = stub.bet_ledger.propose(round_id=500, panel_id="P1", strategy_id="AGM", proposed_base="10", event_id=oid)
            stub.bet_ledger.authorize(ev.event_id, approved_combined_int=10)
            stub.bet_ledger.reserve(ev.event_id)
            stub.bet_ledger.mark_submitted(ev.event_id, 10)
            stub.bet_ledger.mark_placement(ev.event_id, LifecycleStatus.UNKNOWN)

            stub._p1_unknown_order = True
            stub._p1_bet_active = True
            stub._pending_p1_stake = 10.0
            # Simulate post-restart missing in-memory IDs — must recover from exec_adapter!
            stub._active_p1_order_id = None
            stub._active_p1_event_id = None

            res = reconcile_fn(
                stub,
                "P1",
                order_was_accepted=True,
                evidence="bet_history_id_500",
                actual_stake_int=10,
                settle_won=True,
                payout_multiplier=2.0,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["settled"])
            self.assertTrue(res["panel_lock_cleared"])
            self.assertFalse(stub._p1_unknown_order)
            self.assertFalse(stub._p1_bet_active)
            self.assertEqual(stub.exec_adapter.get_order(oid).state, OrderState.SETTLED)
            self.assertEqual(stub.bet_ledger.ending_equity, Decimal("510.00"))
            self.assertIsNone(stub.capital_auth.get_reservation(oid))
            self.assertNotEqual(stub.injector.state, InjectorState.FROZEN)

    def test_dry_run_alerts_dashboard_and_telegram_reconcile_wiring(self):
        with open("betting_manager.py", "r", encoding="utf-8") as fh:
            bm = fh.read()
        with open("dashboard_server.py", "r", encoding="utf-8") as fh:
            ds = fh.read()

        self.assertIn("[DRY RUN / VIRTUAL] Simulated Bet Placed", bm)
        self.assertIn("mark_simulated_submitted", bm)
        self.assertIn("mark_simulated_rejected", bm)
        self.assertIn('"/reconcile_unknown"', bm)
        self.assertIn("attach_research_snapshot", bm)
        self.assertIn("self._active_p1_event_id = _p1_entry.event_id", bm)
        self.assertIn("self._active_p2_event_id = _p2_entry.event_id", bm)
        for key in ('"mode":', '"virtual_ledger":', '"unified_runtime":'):
            self.assertIn(key, ds)
            self.assertIn(key, bm)


class TestSecondaryDryRunRejectionSemantics(unittest.TestCase):
    """Regression tests exercising real AST-extracted execute_bet / run_secondary_task dry-run paths."""

    @classmethod
    def setUpClass(cls):
        import ast
        import asyncio
        import logging
        import types
        from execution_adapter import verify_exact_dom_stake
        from stake_policy import finalise_stake_int

        with open("betting_manager.py", "r", encoding="utf-8") as fh:
            src = fh.read()
        tree = ast.parse(src, filename="betting_manager.py")

        methods = {}
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "BettingManager":
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in (
                        "_is_secondary_missing_panel_sim_authorized",
                        "execute_bet",
                        "_execute_bet_internal",
                    ):
                        methods[item.name] = ast.get_source_segment(src, item)

        run_sec_src = None
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "run_secondary_task":
                run_sec_src = ast.get_source_segment(src, node)
                break

        assert len(methods) == 3 and run_sec_src is not None

        def _dedent(code: str) -> str:
            lines = code.splitlines()
            indent = len(lines[0]) - len(lines[0].lstrip())
            return "\n".join(ln[indent:] if len(ln) >= indent else ln for ln in lines)

        class _FakeDB:
            @staticmethod
            def insert_bet(**kw):
                pass

        ns = {
            "asyncio": asyncio,
            "time": __import__("time"),
            "logger": logging.getLogger("TestP2DryRun"),
            "OrderState": OrderState,
            "LifecycleStatus": LifecycleStatus,
            "DiagnosticSeverity": DiagnosticSeverity,
            "finalise_stake_int": finalise_stake_int,
            "verify_exact_dom_stake": verify_exact_dom_stake,
            "db_manager": _FakeDB(),
        }
        cls_code = "class _Harness:\n"
        for m_src in methods.values():
            cls_code += "\n".join("    " + ln for ln in _dedent(m_src).splitlines()) + "\n\n"
        exec(cls_code, ns)
        cls.HarnessCls = ns["_Harness"]

        # Wrap extracted nested run_secondary_task so nonlocal vars bind cleanly in a driver coroutine
        wrapped = (
            "async def _drive_secondary(self, *, secondary_action, secondary_stake, primary_stake, p1_placed, round_no):\n"
            "    p2_placed = False\n"
            "    target_to_configure = 2.0\n"
        )
        for ln in _dedent(run_sec_src).splitlines():
            wrapped += "    " + ln + "\n"
        wrapped += (
            "    await run_secondary_task()\n"
            "    return p2_placed, target_to_configure, secondary_stake\n"
        )
        exec(wrapped, ns)
        cls.drive_secondary = staticmethod(ns["_drive_secondary"])
        cls.types = types
        cls.asyncio = asyncio

    def _build_bm(self, tmp, *, panels, allow_missing=None, config=None, dry_run=True, auto_bet=True):
        bm = self.HarnessCls()
        bm.config = dict(config or {})
        bm.dry_run = dry_run
        bm.dry_run_balance = 1000.0
        bm.auto_bet_enabled = auto_bet
        bm.is_profit_target_locked = False
        bm.is_stop_loss_locked = False
        bm.session_lock_reason = ""
        bm.min_stake = 1
        bm.current_round_no = 99
        bm.panels = panels
        bm.sec_state = "WAITING_BET_1"
        bm.sec_target_multiplier = 2.0
        bm.sec_configured_multiplier = 2.0
        bm.auto_cashout_configured_sec = True
        bm.sec_current_stake = 0.0
        bm.sec_compound_step = 0
        bm.sec_bet_round_no = 0
        bm._p1_unknown_order = False
        bm._p2_unknown_order = False
        bm._p2_bet_active = False
        bm._pending_p2_stake = 0.0
        bm._active_p2_event_id = None
        bm._active_p2_order_id = None
        bm._last_exec_outcome = "IDLE"
        bm._last_exec_reason = "IDLE"
        bm._last_exec_order_id = ""
        bm.engine = self.types.SimpleNamespace(session_active=True, martingale_step=0, current_M=6)
        bm.exec_adapter = ExecutionAdapter(state_path=os.path.join(tmp, "exec.json"))
        bm.bet_ledger = BetLifecycleLedger("1000.00", state_path=os.path.join(tmp, "led.json"))
        bm.capital_auth = CapitalAuthorizationService(reserve_floor_kes="5.00", state_path=os.path.join(tmp, "cap.json"))
        bm.health_monitor = SystemHealthMonitor(log_path=os.path.join(tmp, "diag.jsonl"))
        bm.logged_errors = []
        bm.consumed_p2_total = 0.0
        bm.alerts = []
        bm.click_attempts = 0
        if allow_missing is not None:
            bm.allow_missing_secondary_panel_sim = allow_missing

        bm._ensure_p0_authorities = lambda: None
        bm._emit_diag = lambda sev, comp, code, msg, **kw: bm.health_monitor.record(sev, comp, code, msg, **kw)
        bm.log_error = lambda *a, **kw: bm.logged_errors.append((a, kw))
        bm.consume_p2_generation = lambda amt: (setattr(bm, "consumed_p2_total", bm.consumed_p2_total + float(amt)) or float(amt))
        bm.sg_register_place = lambda *a, **kw: None

        async def _find_panels():
            return bm.panels

        async def _setup_ac(*a, **kw):
            return True

        async def _send_alert(msg, *a, **kw):
            bm.alerts.append(msg)

        async def _set_input(el, val, **kw):
            el.after_write()

        async def _get_btn(idx):
            btn = self.types.SimpleNamespace()
            async def _click(**kw):
                bm.click_attempts += 1
                raise AssertionError("Physical click MUST NEVER occur in dry_run!")
            btn.click = _click
            return "BET", btn

        bm.find_betting_panels = _find_panels
        bm.setup_auto_cashout = _setup_ac
        bm.send_telegram_alert = _send_alert
        bm._set_input_field_value = _set_input
        bm.get_button_state_and_el = _get_btn
        bm._final_execution_gate = lambda action, stake, other_panel_reserved=0.0, panel_id="P2", reservation_id="", commit_reservation=True: (
            "BET",
            float(int(stake)),
            "approved_test",
        ) if bm.capital_auth.authorize_panel(
            reservation_id=reservation_id,
            panel_id=panel_id,
            proposed_base=str(int(stake)),
            authoritative_balance="1000.00",
        ).approved else ("WAIT", 0.0, "cap_denied")
        return bm

    def _make_panel(self, readback_values):
        seq = list(readback_values)
        class _Input:
            async def input_value(self):
                if isinstance(seq[0], Exception):
                    raise seq[0]
                return seq[0]
            def after_write(self):
                if len(seq) > 1:
                    seq.pop(0)
        inp = _Input()
        class _Panel:
            async def query_selector_all(self, sel):
                return []
            async def query_selector(self, sel):
                return inp
        return _Panel()

    def test_1_missing_panel_authorized_sim_fallback_books_simulated_placed(self):
        with tempfile.TemporaryDirectory() as tmp:
            bm = self._build_bm(tmp, panels=[object()], allow_missing=True)
            p2_placed, _, _ = self.asyncio.run(
                self.drive_secondary(bm, secondary_action="BET", secondary_stake=20.0, primary_stake=0.0, p1_placed=False, round_no=100)
            )
            self.assertTrue(p2_placed)
            self.assertEqual(bm.click_attempts, 0)
            self.assertEqual(bm.consumed_p2_total, 20.0)
            self.assertEqual(bm.sec_state, "BET_1_PENDING")
            entry = bm.bet_ledger.get_entry(bm._active_p2_event_id)
            self.assertEqual(entry.placement_status, LifecycleStatus.SIMULATED_PLACED)
            self.assertEqual(bm.bet_ledger.virtual_summary()["simulated_status_counts"].get("SIMULATED_PLACED"), 1)
            self.assertEqual(bm.bet_ledger.realized_pnl, Decimal("0"))

    def test_2_missing_panel_unauthorized_records_simulated_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            bm = self._build_bm(tmp, panels=[object()], allow_missing=None)
            p2_placed, _, _ = self.asyncio.run(
                self.drive_secondary(bm, secondary_action="BET", secondary_stake=20.0, primary_stake=0.0, p1_placed=False, round_no=101)
            )
            self.assertFalse(p2_placed)
            self.assertIsNone(bm._active_p2_event_id)
            self.assertEqual(bm.consumed_p2_total, 0.0)
            self.assertEqual(bm.sec_state, "IDLE")
            self.assertEqual(bm.click_attempts, 0)
            vsum = bm.bet_ledger.virtual_summary()
            self.assertEqual(vsum["simulated_status_counts"].get("SIMULATED_PLACED", 0), 0)
            self.assertEqual(vsum["simulated_status_counts"].get("SIMULATED_REJECTED"), 1)
            self.assertEqual(vsum["virtual_realized_pnl"], "0.00")

    def test_3_dom_stake_mismatch_records_simulated_rejected_never_placed(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Initial read "10", after write DOM holds wrong value "200" != intended 20
            bad_panel = self._make_panel(["10", "200"])
            bm = self._build_bm(tmp, panels=[object(), bad_panel], allow_missing=True)
            p2_placed, _, _ = self.asyncio.run(
                self.drive_secondary(bm, secondary_action="BET", secondary_stake=20.0, primary_stake=0.0, p1_placed=False, round_no=102)
            )
            self.assertFalse(p2_placed)
            self.assertEqual(bm._last_exec_reason, "STAKE_CORRUPTION_ABORT")
            self.assertEqual(bm._last_exec_outcome, "SIMULATED_REJECTED")
            self.assertIsNone(bm._active_p2_event_id)
            self.assertEqual(bm.consumed_p2_total, 0.0)
            self.assertEqual(bm.sec_state, "IDLE")
            self.assertEqual(bm.click_attempts, 0)
            # Both ExecutionAdapter and BetLifecycleLedger MUST be SIMULATED_REJECTED
            oid = bm._last_exec_order_id
            self.assertEqual(bm.exec_adapter.get_order(oid).state, OrderState.SIMULATED_REJECTED)
            self.assertEqual(bm.exec_adapter.get_order(oid).click_count, 0)
            entry = bm.bet_ledger.get_entry(oid)
            self.assertEqual(entry.placement_status, LifecycleStatus.SIMULATED_REJECTED)
            self.assertEqual(entry.actual_submitted_int, 0)
            self.assertIsNone(bm.capital_auth.get_reservation(oid))

    def test_4_stake_verification_failure_records_simulated_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Readback fails after write (exception) AND adapter verify failure
            err_panel = self._make_panel(["10", RuntimeError("detached_input")])
            bm = self._build_bm(tmp, panels=[object(), err_panel], allow_missing=True)
            p2_placed, _, _ = self.asyncio.run(
                self.drive_secondary(bm, secondary_action="BET", secondary_stake=20.0, primary_stake=0.0, p1_placed=False, round_no=103)
            )
            self.assertFalse(p2_placed)
            self.assertEqual(bm._last_exec_reason, "STAKE_READBACK_ERROR")
            oid1 = bm._last_exec_order_id
            self.assertEqual(bm.exec_adapter.get_order(oid1).state, OrderState.SIMULATED_REJECTED)
            self.assertEqual(bm.bet_ledger.get_entry(oid1).placement_status, LifecycleStatus.SIMULATED_REJECTED)

            # Also verify ExecutionAdapter.verify_and_begin_submit returning False -> SIMULATED_REJECTED
            ok_panel = self._make_panel(["20"])
            bm.panels = [object(), ok_panel]
            bm.sec_state = "COMPOUNDING"
            bm.exec_adapter.verify_and_begin_submit = lambda oid, dom, *, dry_run=False: (False, "forced_verify_fail")
            p2_placed_2, _, _ = self.asyncio.run(
                self.drive_secondary(bm, secondary_action="BET", secondary_stake=20.0, primary_stake=0.0, p1_placed=False, round_no=104)
            )
            self.assertFalse(p2_placed_2)
            self.assertEqual(bm._last_exec_reason, "DRY_RUN_VERIFY_FAILED")
            self.assertEqual(bm.sec_state, "FAILED")
            self.assertEqual(bm.click_attempts, 0)
            oid2 = bm._last_exec_order_id
            self.assertEqual(bm.bet_ledger.get_entry(oid2).placement_status, LifecycleStatus.SIMULATED_REJECTED)

    def test_5_rejected_secondary_cannot_affect_virtual_counts_pnl_or_real_equity(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_panel = self._make_panel(["10", "999"])
            bm = self._build_bm(tmp, panels=[object(), bad_panel], allow_missing=True)
            self.asyncio.run(
                self.drive_secondary(bm, secondary_action="BET", secondary_stake=50.0, primary_stake=0.0, p1_placed=False, round_no=105)
            )
            oid = bm._last_exec_order_id
            # Attempted virtual or real settlement on rejected entry MUST be refused
            v_ok, v_pnl = bm.bet_ledger.settle_simulated(oid, won=True, payout_multiplier=2.0)
            r_ok, r_pnl = bm.bet_ledger.settle(oid, won=True, payout_multiplier=2.0)
            self.assertFalse(v_ok)
            self.assertEqual(v_pnl, Decimal("0"))
            self.assertFalse(r_ok)
            self.assertEqual(r_pnl, Decimal("0"))
            vsum = bm.bet_ledger.virtual_summary()
            self.assertEqual(vsum["simulated_status_counts"].get("SIMULATED_PLACED", 0), 0)
            self.assertEqual(vsum["virtual_settled_count"], 0)
            self.assertEqual(vsum["virtual_realized_pnl"], "0.00")
            self.assertEqual(bm.bet_ledger.realized_pnl, Decimal("0"))
            self.assertEqual(bm.bet_ledger.ending_equity, Decimal("1000.00"))
            conserved, diff, _ = bm.bet_ledger.verify_conservation()
            self.assertTrue(conserved)
            self.assertEqual(diff, Decimal("0.00"))
            self.assertEqual(bm.click_attempts, 0)

    def test_6_restart_and_reconciliation_preserve_terminal_simulated_rejected_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_panel = self._make_panel(["10", "50"])
            bm = self._build_bm(tmp, panels=[object(), bad_panel], allow_missing=False)
            self.asyncio.run(
                self.drive_secondary(bm, secondary_action="BET", secondary_stake=25.0, primary_stake=0.0, p1_placed=False, round_no=106)
            )
            oid = bm._last_exec_order_id
            led_path = os.path.join(tmp, "led.json")
            exec_path = os.path.join(tmp, "exec.json")

            # Restart reload from persisted JSON
            led2 = BetLifecycleLedger("1000.00", state_path=led_path)
            ad2 = ExecutionAdapter(state_path=exec_path)
            self.assertEqual(led2.get_entry(oid).placement_status, LifecycleStatus.SIMULATED_REJECTED)
            self.assertEqual(led2.get_entry(oid).settlement_status, "SIMULATED_REJECTED")
            self.assertEqual(ad2.get_order(oid).state, OrderState.SIMULATED_REJECTED)
            self.assertEqual(ad2.get_order(oid).click_count, 0)
            self.assertEqual(ad2.get_unresolved_for_panel("P2"), [])

            # Reconcile transitions SIMULATED_REJECTED -> RECONCILED cleanly with zero P&L
            rec_entry = led2.reconcile(oid, "audit_verified_dry_run_reject")
            self.assertEqual(rec_entry.placement_status, LifecycleStatus.RECONCILED)
            v_ok, _ = led2.settle_simulated(oid, won=True, payout_multiplier=2.0)
            self.assertFalse(v_ok)
            self.assertEqual(led2.virtual_realized_pnl, Decimal("0"))
            self.assertEqual(led2.realized_pnl, Decimal("0"))
            self.assertEqual(led2.ending_equity, Decimal("1000.00"))


if __name__ == "__main__":
    unittest.main()
