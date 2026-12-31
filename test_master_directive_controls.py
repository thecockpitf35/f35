#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Targeted verification suite for the F35 Master Engineering Directive controls:
  1. FinalStakeInjector disable / armed-sequence abort / commit refusal / fail-closed load
  2. Persistent operator_halt.json (atomic write, SHA-256 tamper check, corrupt fail-closed)
  3. Telegram /halt, /panic, /kill, /estop, /halt_reset, /run, /unlock, /injector, /turbo_off
     (loaded directly from betting_manager.py without Flask; external Telegram API mocked)
  4. Secondary observer denial for all privileged halt/injector/turbo commands
  5. _final_execution_gate halt enforcement & shadow-first EntryWindowPolicy hook
  6. Source-level guards against silent live min_balance mutation & fallback injector bypass
"""

import ast
import asyncio
import json
import logging
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Dict, Tuple
from unittest.mock import AsyncMock

from final_stake_injector import FinalStakeInjector, InjectorState
from intelligence_policy import EntryWindowPolicy
from telegram_pipeline import CommandLane, OutboundPriority, TelegramCommandPipeline, classify_command
from test_telegram_health import _make_bare_bm, BM_NS, FAKE_TOKEN, FAKE_TOKEN_2


class _FakePipeline:
    def __init__(self):
        self.safety_halt_epoch = 0
        self.turbo_abort_epoch = 0


def _load_real_bm_methods():
    """Compile real BettingManager methods directly from source without importing Flask."""
    with open("betting_manager.py", "r", encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename="betting_manager.py")
    wanted = {
        "_get_halt_lock",
        "_verify_operator_halt_payload",
        "_readback_verify_operator_halt",
        "_operator_halt_path",
        "_operator_halt_digest",
        "_load_operator_halt_state",
        "_persist_operator_halt",
        "get_operator_halt_status",
        "get_turbo_control_status",
        "_engage_operator_halt",
        "_clear_operator_halt",
        "_tag_reason",
        "_final_execution_gate",
        "recalibrate_session_with_available_returns",
        "master_reset_bulletproof",
        "get_telegram_pipeline_status",
    }
    BM_NS.setdefault("classify_command", classify_command)
    BM_NS.setdefault("OutboundPriority", OutboundPriority)
    BM_NS.setdefault("InjectorState", InjectorState)
    ns = dict(BM_NS)
    ns.update({
        "json": json,
        "os": os,
        "time": time,
        "datetime": datetime,
        "timezone": timezone,
        "Dict": Dict,
        "Any": Any,
        "Tuple": Tuple,
        "Decimal": Decimal,
        "InjectorState": InjectorState,
        "OutboundPriority": OutboundPriority,
        "classify_command": classify_command,
        "threading": threading,
        "_file_lock": threading.RLock(),
        "logger": logging.getLogger("test_master_directive"),
        "data_dir": lambda cfg: cfg.get("data_dir", "."),
    })
    methods = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "BettingManager":
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in wanted:
                    mod = ast.Module(body=[item], type_ignores=[])
                    exec(compile(mod, "betting_manager.py", "exec"), ns)
                    methods[item.name] = ns[item.name]
            break
    return methods


_REAL_BM_METHODS = _load_real_bm_methods()


def _attach_real_halt_methods(bm, tmp_dir: str):
    """Bind real BettingManager halt/turbo/gate methods with isolated temporary data_dir."""
    for name, fn in _REAL_BM_METHODS.items():
        setattr(bm, name, fn.__get__(bm, bm.__class__))
    bm.config.setdefault("data_dir", tmp_dir)
    bm.save_config_file = lambda *a, **kw: True
    bm.save_status = lambda *a, **kw: True
    bm._ensure_p0_authorities = lambda: None
    bm.send_telegram_alert = AsyncMock()
    bm._tg_pipeline = _FakePipeline()
    bm.get_telegram_pipeline_status = lambda: {
        "commands": {
            "running": True,
            "turbo_abort_epoch": bm._tg_pipeline.turbo_abort_epoch,
            "safety_halt_epoch": bm._tg_pipeline.safety_halt_epoch,
            "queue_depths": {},
        },
        "outbound": {"queue_depths": {}},
    }
    bm.auto_bet_enabled = True
    bm.scraper = None
    bm.engine = SimpleNamespace(
        session_active=True,
        profit=0.0,
        martingale_step=0,
        active_bet_sequence=False,
    )
    bm.is_stop_loss_locked = False
    bm.is_profit_target_locked = False
    bm.session_lock_reason = ""
    bm._p1_unknown_order = False
    bm._p2_unknown_order = False
    bm._get_authoritative_balance = lambda: 1000.0
    bm._get_peak_balance = lambda bal=1000.0: max(1000.0, float(bal))
    bm._get_drawdown_pct = lambda cur, peak: 0.0 if peak <= 0 else max(0.0, (peak - cur) / peak)
    bm._load_operator_halt_state()
    return bm


class TestFinalStakeInjectorHardening(unittest.TestCase):
    def test_disable_aborts_armed_and_blocks_commit_and_rearm(self):
        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, "inj.json")
            inj = FinalStakeInjector(
                {"enabled": True, "min_balance_required": 100, "start_stake": 10, "max_injection_bets": 4},
                state_path=sp,
            )
            self.assertTrue(inj.start_sequence(Decimal("1000"), sequence_id="seq1"))
            self.assertEqual(inj.state, InjectorState.ARMED)

            res = inj.disable(reason="operator_disabled")
            self.assertTrue(res["verified"])
            self.assertFalse(inj.enabled)
            self.assertEqual(inj.state, InjectorState.ABORTED)
            self.assertTrue(res["sequence_aborted"])

            # Direct commit while disabled MUST be refused
            self.assertEqual(inj.commit_injection(Decimal("10"), Decimal("10"), 1, Decimal("1000")), "")

            # Re-enable + refresh_eligibility MUST NOT silently auto-re-arm an operator_disabled abort
            inj.enabled = True
            inj.refresh_eligibility(Decimal("1000"))
            self.assertEqual(inj.state, InjectorState.ABORTED)

    def test_disable_preserves_frozen_pending_bet(self):
        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, "inj.json")
            inj = FinalStakeInjector(
                {"enabled": True, "min_balance_required": 100, "start_stake": 10, "max_injection_bets": 4},
                state_path=sp,
            )
            inj.commit_injection(Decimal("10"), Decimal("10"), 5, Decimal("1000"))
            inj.settle("unknown", bet_id=inj.pending_bet.bet_id)
            self.assertEqual(inj.state, InjectorState.FROZEN)

            res = inj.disable(reason="operator_halt:/halt")
            self.assertFalse(inj.enabled)
            self.assertEqual(inj.state, InjectorState.FROZEN)
            self.assertTrue(res["frozen_pending"])
            self.assertTrue(res["pending_bet"])
            self.assertTrue(res["verified"])

    def test_preview_skips_advisor_when_disabled(self):
        with tempfile.TemporaryDirectory() as td:
            inj = FinalStakeInjector({"enabled": False}, state_path=os.path.join(td, "inj.json"))
            called = {"n": 0}

            class _SpyAdvisor:
                def advise(self, ctx):
                    called["n"] += 1
                    raise AssertionError("advisor should not be called when disabled")

            inj.advisor = _SpyAdvisor()
            out = inj.preview_injection(Decimal("10"), 5, True, Decimal("1000"))
            self.assertFalse(out["inject"])
            self.assertEqual(out["reason"], "injector_disabled")
            self.assertEqual(called["n"], 0)

    def test_corrupt_or_unknown_persisted_state_fails_closed_to_frozen(self):
        with tempfile.TemporaryDirectory() as td:
            corrupt_path = os.path.join(td, "corrupt.json")
            with open(corrupt_path, "w", encoding="utf-8") as fh:
                fh.write("{not valid json")
            inj = FinalStakeInjector({"enabled": True}, state_path=corrupt_path)
            self.assertEqual(inj.state, InjectorState.FROZEN)

            bad_state_path = os.path.join(td, "bad_state.json")
            with open(bad_state_path, "w", encoding="utf-8") as fh:
                json.dump({"state": "MYSTERY_CORRUPT_STATE"}, fh)
            inj2 = FinalStakeInjector({"enabled": True}, state_path=bad_state_path)
            self.assertEqual(inj2.state, InjectorState.FROZEN)

            self.assertTrue(inj2.restore_from_dict({"state": "ALSO_INVALID"}))
            self.assertEqual(inj2.state, InjectorState.FROZEN)

    def test_start_sequence_refused_from_frozen_exhausted_and_operator_aborted(self):
        with tempfile.TemporaryDirectory() as td:
            inj = FinalStakeInjector(
                {"enabled": True, "min_balance_required": 100, "start_stake": 10, "max_injection_bets": 1},
                state_path=os.path.join(td, "inj.json"),
            )
            # 1. FROZEN refuses start_sequence
            inj.state = InjectorState.FROZEN
            self.assertFalse(inj.start_sequence(Decimal("1000"), sequence_id="s_frozen"))
            self.assertEqual(inj.state, InjectorState.FROZEN)

            # 2. EXHAUSTED refuses start_sequence
            inj.state = InjectorState.EXHAUSTED
            self.assertFalse(inj.start_sequence(Decimal("1000"), sequence_id="s_exh"))
            self.assertEqual(inj.state, InjectorState.EXHAUSTED)

            # 3. Operator-disabled ABORTED refuses start_sequence even if enabled toggled back on
            inj.state = InjectorState.ABORTED
            inj.last_abort_reason = "operator_disabled"
            self.assertFalse(inj.start_sequence(Decimal("1000"), sequence_id="s_op"))
            self.assertEqual(inj.state, InjectorState.ABORTED)

            # 4. Balance-abort ABORTED is allowed to start a new sequence once eligible
            inj.last_abort_reason = "insufficient_balance"
            self.assertTrue(inj.start_sequence(Decimal("1000"), sequence_id="s_bal"))
            self.assertEqual(inj.state, InjectorState.ARMED)

    def test_settle_void_while_disabled_never_rearms_to_armed(self):
        with tempfile.TemporaryDirectory() as td:
            inj = FinalStakeInjector(
                {"enabled": True, "min_balance_required": 100, "start_stake": 10, "max_injection_bets": 4},
                state_path=os.path.join(td, "inj.json"),
            )
            bid = inj.commit_injection(Decimal("10"), Decimal("10"), 1, Decimal("1000"))
            self.assertTrue(bid)
            inj.settle("unknown", bet_id=bid)
            self.assertEqual(inj.state, InjectorState.FROZEN)

            inj.disable(reason="operator_halt:/halt")
            self.assertEqual(inj.state, InjectorState.FROZEN)
            inj.manual_resolve("void")
            self.assertEqual(inj.state, InjectorState.ABORTED)
            self.assertNotEqual(inj.state, InjectorState.ARMED)
            self.assertIn("operator", inj.last_abort_reason.lower())

    def test_reset_on_primary_cycle_complete_preserves_disabled_and_frozen(self):
        with tempfile.TemporaryDirectory() as td:
            inj = FinalStakeInjector(
                {"enabled": True, "min_balance_required": 100, "start_stake": 10, "max_injection_bets": 4},
                state_path=os.path.join(td, "inj.json"),
            )
            inj.start_sequence(Decimal("1000"), sequence_id="s1")
            inj.disable(reason="operator_disabled")
            self.assertEqual(inj.state, InjectorState.ABORTED)
            inj.reset_on_primary_cycle_complete(won=True)
            self.assertEqual(inj.state, InjectorState.ABORTED)
            self.assertEqual(inj.last_abort_reason, "operator_disabled")

    def test_concurrent_disable_vs_commit_injection_no_post_disable_active(self):
        with tempfile.TemporaryDirectory() as td:
            for _ in range(15):
                inj = FinalStakeInjector(
                    {"enabled": True, "min_balance_required": 100, "start_stake": 10, "max_injection_bets": 4},
                    state_path=os.path.join(td, "inj.json"),
                )
                barrier = threading.Barrier(2)
                results = {}

                def do_disable():
                    barrier.wait()
                    results["disable"] = inj.disable(reason="operator_halt:/panic")

                def do_commit():
                    barrier.wait()
                    results["bid"] = inj.commit_injection(Decimal("10"), Decimal("10"), 9, Decimal("1000"))

                t1 = threading.Thread(target=do_disable)
                t2 = threading.Thread(target=do_commit)
                t1.start(); t2.start()
                t1.join(); t2.join()

                # Invariant: after disable() returns, injector MUST be disabled and NEVER left ARMED/ACTIVE.
                self.assertFalse(inj.enabled)
                self.assertNotIn(inj.state, (InjectorState.ARMED, InjectorState.ACTIVE))
                self.assertTrue(results["disable"]["verified"])


class TestOperatorHaltAndTelegramControls(unittest.TestCase):
    def test_pipeline_classifies_estop_and_halt_reset(self):
        for cmd in ("/stop", "/stop_app", "/halt", "/panic", "/kill", "/estop"):
            pol = classify_command(cmd)
            self.assertEqual(pol.lane, CommandLane.CRITICAL_SAFETY, cmd)
            self.assertTrue(pol.safety_halt, cmd)
            self.assertTrue(pol.is_global_halt, cmd)
            self.assertTrue(pol.is_turbo_abort, cmd)

        pol_reset = classify_command("/halt_reset")
        self.assertTrue(pol_reset.requires_fresh_single)

    def test_halt_aliases_work_without_scraper_and_persist_across_reload(self):
        for cmd in ("/stop", "/halt", "/panic", "/kill", "/estop"):
            with tempfile.TemporaryDirectory() as td:
                bm = _attach_real_halt_methods(_make_bare_bm({"bot": {"auto_bet": True}}), td)
                bm.injector = FinalStakeInjector(
                    {"enabled": True, "min_balance_required": 100, "start_stake": 10, "max_injection_bets": 4},
                    state_path=os.path.join(td, "inj.json"),
                )
                bm.injector.start_sequence(Decimal("1000"), sequence_id="armed_seq")
                self.assertEqual(bm.injector.state, InjectorState.ARMED)

                reply = asyncio.run(bm.process_telegram_command(cmd, "111", FAKE_TOKEN, is_secondary=False))
                self.assertIn("Verified", reply)
                self.assertIn("OPERATOR HALT", reply)
                self.assertTrue(bm._operator_halt_active)
                self.assertFalse(bm.auto_bet_enabled)
                self.assertFalse(bm.injector.enabled)
                self.assertEqual(bm.injector.state, InjectorState.ABORTED)
                self.assertEqual(bm._tg_pipeline.safety_halt_epoch, 1)
                self.assertEqual(bm._tg_pipeline.turbo_abort_epoch, 1)

                # Simulate fresh restart reading same operator_halt.json
                bm2 = _attach_real_halt_methods(_make_bare_bm({"bot": {"auto_bet": True}}), td)
                self.assertTrue(bm2._operator_halt_active)
                self.assertFalse(bm2.auto_bet_enabled)

                # /run and /unlock_session must refuse while halt is active
                run_reply = asyncio.run(bm2.process_telegram_command("/run", "111", FAKE_TOKEN, is_secondary=False))
                unlock_reply = asyncio.run(bm2.process_telegram_command("/unlock_session", "111", FAKE_TOKEN, is_secondary=False))
                self.assertIn("REFUSED", run_reply)
                self.assertIn("REFUSED", unlock_reply)
                self.assertFalse(bm2.auto_bet_enabled)

    def test_tampered_or_corrupt_halt_file_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            halt_path = os.path.join(td, "p0_state", "operator_halt.json")
            os.makedirs(os.path.dirname(halt_path), exist_ok=True)
            with open(halt_path, "w", encoding="utf-8") as fh:
                json.dump({"active": False, "reason": "tampered", "integrity_sha256": "deadbeef"}, fh)

            bm = _attach_real_halt_methods(_make_bare_bm({"bot": {"auto_bet": True}}), td)
            self.assertTrue(bm._operator_halt_active)
            self.assertTrue(bm._operator_halt_corrupt)
            self.assertFalse(bm.auto_bet_enabled)

            # Stripped or null integrity_sha256 MUST ALSO fail closed (no bypass!)
            for bad_payload in (
                {"active": False, "reason": "stripped_digest"},
                {"active": False, "reason": "null_digest", "integrity_sha256": None},
                {"active": False, "reason": "short_digest", "integrity_sha256": "abc"},
            ):
                with open(halt_path, "w", encoding="utf-8") as fh:
                    json.dump(bad_payload, fh)
                bm_bad = _attach_real_halt_methods(_make_bare_bm({"bot": {"auto_bet": True}}), td)
                self.assertTrue(bm_bad._operator_halt_active, bad_payload)
                self.assertTrue(bm_bad._operator_halt_corrupt, bad_payload)
                self.assertFalse(bm_bad.auto_bet_enabled, bad_payload)

    def test_failed_halt_persistence_never_reports_verified_but_still_halts_in_memory(self):
        with tempfile.TemporaryDirectory() as td:
            blocker_file = os.path.join(td, "not_a_dir")
            with open(blocker_file, "w", encoding="utf-8") as fh:
                fh.write("x")
            bm = _attach_real_halt_methods(_make_bare_bm({"bot": {"auto_bet": True}}), td)
            # Point data_dir at a regular file so makedirs/atomic write fails
            bm._operator_halt_path = lambda: os.path.join(blocker_file, "p0_state", "operator_halt.json")
            res = bm._engage_operator_halt(reason="disk_failure_test", source="test", command="/halt")
            self.assertTrue(res["operator_halt_active"])
            self.assertFalse(res["auto_bet_enabled"])
            self.assertFalse(res["halt_persisted"])
            self.assertFalse(res["verified"])

    def test_toggle_master_reset_recalibrate_turbo_and_clear_locks_blocked_while_halted(self):
        with tempfile.TemporaryDirectory() as td:
            bm = _attach_real_halt_methods(_make_bare_bm({"bot": {"auto_bet": True}}), td)
            bm.injector = FinalStakeInjector(
                {"enabled": True, "min_balance_required": 100, "start_stake": 10},
                state_path=os.path.join(td, "inj.json"),
            )
            bm.update_balance = AsyncMock()
            asyncio.run(bm.process_telegram_command("/halt", "111", FAKE_TOKEN, is_secondary=False))

            # /toggle attempting to re-enable auto_bet must refuse
            r_tog = asyncio.run(bm.process_telegram_command("/toggle", "111", FAKE_TOKEN, is_secondary=False))
            self.assertIn("REFUSED", r_tog)
            self.assertFalse(bm.auto_bet_enabled)

            # /master_reset and direct master_reset_bulletproof() must refuse
            r_mr = asyncio.run(bm.process_telegram_command("/master_reset", "111", FAKE_TOKEN, is_secondary=False))
            self.assertIn("REFUSED", r_mr)
            self.assertIn("REFUSED", bm.master_reset_bulletproof(2500.0))

            # Direct recalibrate_session_with_available_returns() must refuse
            self.assertIn("REFUSED", bm.recalibrate_session_with_available_returns(round_no=10))

            # /turbo_on and /boost must refuse while halted
            r_ton = asyncio.run(bm.process_telegram_command("/turbo_on", "111", FAKE_TOKEN, is_secondary=False))
            self.assertIn("REFUSED", r_ton)
            r_bst = asyncio.run(bm.process_telegram_command("/boost", "111", FAKE_TOKEN, is_secondary=False))
            self.assertIn("REFUSED", r_bst)

            # /clear_locks must refuse while halted
            r_cl = asyncio.run(bm.process_telegram_command("/clear_locks", "111", FAKE_TOKEN, is_secondary=False))
            self.assertIn("REFUSED", r_cl)

            # /unlock routes strictly to T/M adjuster unlock (and clarifies scope)
            bm.engine.adjuster_locked = True
            r_unl = asyncio.run(bm.process_telegram_command("/unlock", "111", FAKE_TOKEN, is_secondary=False))
            self.assertIn("T/M Adjuster Lock State Updated", r_unl)
            self.assertIn("/unlock_session", r_unl)
            # And MUST NOT clear persistent halt or re-enable auto-bet
            self.assertTrue(bm._operator_halt_active)
            self.assertFalse(bm.auto_bet_enabled)

    def test_recalibrate_preserves_frozen_injector_when_unhalted(self):
        with tempfile.TemporaryDirectory() as td:
            bm = _attach_real_halt_methods(_make_bare_bm({"bot": {"auto_bet": True}}), td)
            bm.injector = FinalStakeInjector(
                {"enabled": True, "min_balance_required": 100, "start_stake": 10},
                state_path=os.path.join(td, "inj.json"),
            )
            bid = bm.injector.commit_injection(Decimal("10"), Decimal("10"), 1, Decimal("1000"))
            bm.injector.settle("unknown", bet_id=bid)
            bm.dry_run = True
            bm.dry_run_balance = 1000.0
            bm.current_balance = 1000.0
            bm.reserved_profits_banked = 0.0
            bm.max_start_stake = 10.0
            bm.sec_base_stake = 10.0
            bm.engine.base_unit = 10.0
            bm.engine.current_T = 5
            bm.engine.current_M = 10
            bm.engine.stop_loss = -100.0
            bm.engine.profit_target = 100.0
            bm._sync_injector_balance = lambda: None
            bm.apply_scaled_calibration = lambda bal, **kw: {
                "tier_name": "STD", "total_immunity": 15,
            }
            bm.recalibrate_session_with_available_returns(round_no=5)
            self.assertEqual(bm.injector.state, InjectorState.FROZEN)

    def test_real_pipeline_turbo_abort_epoch_cancels_queued_turbo_on(self):
        from telegram_pipeline import IncomingCommand

        async def _run():
            executed = []
            notifications = []

            async def exec_fn(ic):
                executed.append(ic.cmd_text)
                return f"ran:{ic.cmd_text}"

            async def notify_fn(tok, cid, text, prio):
                notifications.append(text)
                return True

            pl = TelegramCommandPipeline(execute_fn=exec_fn, notify_fn=notify_fn)
            now = time.time()
            ic_turbo = IncomingCommand(
                update_id=1,
                cmd_text="/turbo_on",
                command="/turbo_on",
                args=(),
                chat_id="111",
                from_id="111",
                first_name="Admin",
                token=FAKE_TOKEN,
                is_secondary=False,
                message_date=now,
                received_at=now,
                policy=classify_command("/turbo_on"),
                enqueued_safety_epoch=pl.safety_halt_epoch,
                enqueued_turbo_abort_epoch=pl.turbo_abort_epoch,
            )
            # Turbo abort fires while /turbo_on is still queued
            pl.turbo_abort_epoch += 1
            await pl._execute_one("turbo", ic_turbo)
            self.assertEqual(executed, [])
            self.assertEqual(pl.stats["aborted_inflight"], 1)
            self.assertTrue(any("Aborted" in n for n in notifications))

        asyncio.run(_run())

    def test_halt_reset_refuses_when_frozen_or_unknown_and_keeps_off_when_cleared(self):
        with tempfile.TemporaryDirectory() as td:
            bm = _attach_real_halt_methods(_make_bare_bm({"bot": {"auto_bet": True}}), td)
            bm.injector = FinalStakeInjector(
                {"enabled": True, "min_balance_required": 100, "start_stake": 10},
                state_path=os.path.join(td, "inj.json"),
            )
            bm.injector.commit_injection(Decimal("10"), Decimal("10"), 1, Decimal("1000"))
            bm.injector.settle("unknown", bet_id=bm.injector.pending_bet.bet_id)
            asyncio.run(bm.process_telegram_command("/halt", "111", FAKE_TOKEN, is_secondary=False))

            # Refused while injector FROZEN
            r1 = asyncio.run(bm.process_telegram_command("/halt_reset", "111", FAKE_TOKEN, is_secondary=False))
            self.assertIn("Refused", r1)
            self.assertTrue(bm._operator_halt_active)

            # Resolve frozen bet -> still refused if P1 UNKNOWN order exists
            bm.injector.manual_resolve("loss")
            bm._p1_unknown_order = True
            r2 = asyncio.run(bm.process_telegram_command("/halt_reset", "111", FAKE_TOKEN, is_secondary=False))
            self.assertIn("Refused", r2)
            self.assertTrue(bm._operator_halt_active)

            # Clear P1 UNKNOWN -> halt_reset succeeds, keeping auto_bet and injector OFF
            bm._p1_unknown_order = False
            r3 = asyncio.run(bm.process_telegram_command("/halt_reset", "111", FAKE_TOKEN, is_secondary=False))
            self.assertIn("Verified", r3)
            self.assertFalse(bm._operator_halt_active)
            self.assertFalse(bm.auto_bet_enabled)
            self.assertFalse(bm.injector.enabled)

    def test_injector_off_and_turbo_off_abort_actual_injector(self):
        with tempfile.TemporaryDirectory() as td:
            bm = _attach_real_halt_methods(_make_bare_bm({"bot": {"auto_bet": True}}), td)
            bm.injector = FinalStakeInjector(
                {"enabled": True, "min_balance_required": 100, "start_stake": 10},
                state_path=os.path.join(td, "inj.json"),
            )
            bm.injector.start_sequence(Decimal("1000"), sequence_id="s1")

            r_off = asyncio.run(bm.process_telegram_command("/injector off", "111", FAKE_TOKEN, is_secondary=False))
            self.assertIn("Verified", r_off)
            self.assertFalse(bm.injector.enabled)
            self.assertEqual(bm.injector.state, InjectorState.ABORTED)

            # Re-enable and re-arm, then test /turbo_off
            asyncio.run(bm.process_telegram_command("/injector on", "111", FAKE_TOKEN, is_secondary=False))
            bm.injector.state = InjectorState.IDLE
            bm.injector.start_sequence(Decimal("1000"), sequence_id="s2")
            r_turbo_off = asyncio.run(bm.process_telegram_command("/turbo_off", "111", FAKE_TOKEN, is_secondary=False))
            self.assertIn("NONE (mapped to FinalStakeInjector)", r_turbo_off)
            self.assertIn("Verified", r_turbo_off)
            self.assertFalse(bm.injector.enabled)
            self.assertEqual(bm.injector.state, InjectorState.ABORTED)

            r_turbo_status = asyncio.run(bm.process_telegram_command("/turbo_status", "111", FAKE_TOKEN, is_secondary=False))
            self.assertIn("Separate Turbo Mode Present: `False`", r_turbo_status)

    def test_secondary_observer_denied_all_privileged_commands(self):
        with tempfile.TemporaryDirectory() as td:
            bm = _attach_real_halt_methods(
                _make_bare_bm({
                    "secondary_telegram": {
                        "enabled": True,
                        "bot_token": FAKE_TOKEN_2,
                        "allowed_commands": ["/status", "/help"],
                    }
                }),
                td,
            )
            for cmd in ("/halt", "/panic", "/kill", "/estop", "/halt_reset", "/injector off", "/turbo_off"):
                reply = asyncio.run(bm.process_telegram_command(cmd, "555", FAKE_TOKEN_2, is_secondary=True))
                self.assertIn("Access Denied", reply, cmd)
            self.assertFalse(bm._operator_halt_active)
            self.assertTrue(bm.auto_bet_enabled)


class TestFinalGateAndSourceGuards(unittest.TestCase):
    def test_final_execution_gate_blocks_on_operator_halt_and_respects_ewp_shadow(self):
        with tempfile.TemporaryDirectory() as td:
            bm = _attach_real_halt_methods(_make_bare_bm({}), td)
            bm.capital_auth = SimpleNamespace(
                total_reserved=Decimal("0"),
                minimum_stake_kes=1,
                authorize_panel=lambda **kw: SimpleNamespace(approved=True, approved_int=int(kw["proposed_base"]), binding_limit_name="none", reason="ok"),
            )
            bm._get_authoritative_balance = lambda: 1000.0
            bm.last_capital_risk_decision = None
            bm.entry_window_policy = EntryWindowPolicy({"enabled": True, "shadow_mode": True, "max_bets": 2})

            # Shadow EntryWindowPolicy does NOT block
            sig, stk, _ = bm._final_execution_gate("BET", 10.0)
            self.assertEqual((sig, stk), ("BET", 10.0))

            # Operator halt blocks unconditionally before capital_auth
            bm._operator_halt_active = True
            bm._operator_halt_reason = "test_halt"
            sig2, stk2, reason2 = bm._final_execution_gate("BET", 10.0)
            self.assertEqual((sig2, stk2), ("WAIT", 0.0))
            self.assertIn("OPERATOR_HALT_ACTIVE", reason2)

    def test_final_execution_gate_enforces_non_shadow_ewp_cap_and_hard_veto(self):
        with tempfile.TemporaryDirectory() as td:
            bm = _attach_real_halt_methods(_make_bare_bm({}), td)
            bm.capital_auth = SimpleNamespace(
                total_reserved=Decimal("0"),
                minimum_stake_kes=1,
                authorize_panel=lambda **kw: SimpleNamespace(approved=True, approved_int=int(kw["proposed_base"]), binding_limit_name="none", reason="ok"),
            )
            bm._get_authoritative_balance = lambda: 1000.0
            bm._get_peak_balance = lambda b=1000.0: 1000.0
            bm._get_drawdown_pct = lambda c, p: 0.0
            bm.last_capital_risk_decision = None
            bm._last_completed_round_number = 10
            bm._last_fusion = {"score": 0.65, "hard_veto": False}
            bm.entry_window_policy = EntryWindowPolicy({"enabled": True, "shadow_mode": False, "max_bets": 2})

            # Bet 1 & Bet 2 allowed and recorded
            sig1, stk1, _ = bm._final_execution_gate("BET", 10.0)
            self.assertEqual((sig1, stk1), ("BET", 10.0))
            bm.entry_window_policy.record_entry(round_no=11, stake=10.0)

            sig2, stk2, _ = bm._final_execution_gate("BET", 10.0)
            self.assertEqual((sig2, stk2), ("BET", 10.0))
            bm.entry_window_policy.record_entry(round_no=12, stake=10.0)

            # Bet 3 blocked by max_bets=2 cap!
            sig3, stk3, r3 = bm._final_execution_gate("BET", 10.0)
            self.assertEqual((sig3, stk3), ("WAIT", 0.0))
            self.assertIn("ENTRY_WINDOW_WINDOW_BET_LIMIT", r3)

            # HARD_VETO blocks EVEN during an active sequence!
            bm.entry_window_policy = EntryWindowPolicy({"enabled": True, "shadow_mode": False, "max_bets": 3})
            bm.engine.active_bet_sequence = True
            bm._last_fusion = {"score": 0.90, "hard_veto": True, "veto_reason": "overload_veto"}
            sig_v, stk_v, r_v = bm._final_execution_gate("BET", 10.0)
            self.assertEqual((sig_v, stk_v), ("WAIT", 0.0))
            self.assertIn("ENTRY_WINDOW_HARD_VETO", r_v)

    def test_source_guards_no_live_min_bal_mutation_and_fallback_respects_enabled(self):
        with open("betting_manager.py", "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("if self.dry_run and _ibal_d < getattr(self.injector, \"min_balance_required\"", src)
        self.assertIn("and bool(getattr(_inj_obj, \"enabled\", False))", src)
        self.assertIn("Refusing to re-enable injector while persistent operator halt is active", src)
        self.assertIn("def _engage_operator_halt(", src)
        self.assertIn("def _clear_operator_halt(", src)
        self.assertIn("separate_turbo_mode_present", src)


if __name__ == "__main__":
    unittest.main()
