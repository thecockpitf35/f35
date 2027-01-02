# -*- coding: utf-8 -*-
"""
Unit tests for Interrupted-Sequence Rejoin Recovery (tab-close, crash, network
drop, and power-cut survival) and operator Telegram controls (/rejoin_status,
/resume_normal).

Extracts the real BettingManager and AviatorScraper methods directly via AST
so tests run standalone without Playwright, Chromium, or Flask.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock


def _load_bm_rejoin_probe(data_dir: str):
    src = Path("betting_manager.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    cls_node = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "BettingManager"
    )
    wanted = {
        "_recovery_rejoin_path",
        "_recovery_rejoin_digest",
        "_schedule_rejoin_alert",
        "_persist_recovery_rejoin_state",
        "_load_recovery_rejoin_state",
        "is_recovery_rejoin_active",
        "_park_engine_for_rejoin",
        "_compute_rejoin_stake",
        "_effective_rejoin_target",
        "_is_scraper_stream_confirming",
        "_arm_recovery_rejoin",
        "notify_recovery_interruption",
        "_evaluate_recovery_rejoin_tick",
        "cancel_recovery_rejoin",
        "format_recovery_rejoin_status",
        "_is_recovery_bet_hold_active",
    }
    methods = [
        n for n in cls_node.body
        if isinstance(n, ast.FunctionDef) and n.name in wanted
    ]
    mod_ns: Dict[str, Any] = {
        "Any": Any,
        "Dict": Dict,
        "Optional": Optional,
        "Tuple": Tuple,
        "data_dir": lambda _cfg=None: data_dir,
        "datetime": datetime,
        "timezone": timezone,
        "hashlib": hashlib,
        "json": json,
        "math": math,
        "os": os,
        "time": time,
        "_file_lock": threading.RLock(),
        "asyncio": MagicMock(),
        "logger": MagicMock(),
    }
    wrapper = ast.Module(
        body=[ast.ClassDef(name="_BMProbe", bases=[], keywords=[], body=methods, decorator_list=[])],
        type_ignores=[],
    )
    ast.fix_missing_locations(wrapper)
    exec(compile(wrapper, "bm_rejoin_probe", "exec"), mod_ns)
    return mod_ns["_BMProbe"], src


class TestRecoveryRejoinManager(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.Probe, self.bm_src = _load_bm_rejoin_probe(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_bm(
        self,
        *,
        step: int = 4,
        T: int = 5,
        M: int = 11,
        drawdown: float = 120.0,
        start_stake: float = 8.0,
        last_stake: float = 64.0,
        balance: float = 5000.0,
        streak: int = 9,
    ):
        bm = self.Probe()
        bm.min_stake = 1.0
        bm.current_balance = balance
        bm.get_wagerable_balance = lambda: bm.current_balance
        bm._recovery_rejoin = None
        bm._rejoin_pending_after_settlement = False
        bm._rejoin_pending_reason = ""
        bm._rejoin_insolvent_alerted = False
        bm._rejoin_restart_alert_pending = False
        bm.rejoin_on_restart = True
        bm._pending_p1_stake = 0.0
        bm._p1_bet_active = False
        bm._p1_unknown_order = False
        bm._turbo_seq_open = False
        bm._operator_halt_active = False
        bm.is_profit_target_locked = False
        bm.is_stop_loss_locked = False
        bm.scraper = MagicMock(
            _reloading=False,
            _recovery_in_progress=False,
            _browser_closed_event=False,
            ws_connected=True,
            _recovery_paused_betting=False,
            _recovery_interrupted_seq=False,
            _recovery_confirm_rounds=2,
            _recovery_confirm_rounds_required=2,
        )
        bm.scraper.release_recovery_hold = MagicMock(return_value=True)
        bm.alerts = []
        bm._schedule_rejoin_alert = lambda msg: bm.alerts.append(msg)
        bm.engine = MagicMock(
            active_bet_sequence=(step > 0 or drawdown > 0),
            martingale_step=step,
            current_T=T,
            base_T=T,
            current_M=M,
            active_seq_M=M,
            active_seq_drawdown=drawdown,
            martingale_start_stake=start_stake,
            active_seq_actual_start_stake=start_stake,
            active_seq_last_stake=last_stake,
            active_seq_target_profit=start_stake,
            active_seq_target_mult=2.0,
            base_unit=start_stake,
            current_streak=streak,
            session_active=True,
        )
        return bm

    def test_depth4_tab_close_waits_for_T_plus_4_then_rejoins_exact_step5(self):
        bm = self._make_bm(step=4, T=5, M=11, drawdown=120.0, start_stake=8.0, last_stake=64.0, streak=9)
        armed = bm.notify_recovery_interruption(reason="page_closed_unexpectedly", round_no=100)
        self.assertTrue(armed)
        self.assertTrue(bm.is_recovery_rejoin_active())
        self.assertTrue(bm._is_recovery_bet_hold_active())
        # Engine is parked cleanly so observe() tracks real streak without continuing Step 5 immediately.
        self.assertFalse(bm.engine.active_bet_sequence)
        self.assertEqual(bm.engine.martingale_step, 0)
        self.assertEqual(bm.engine.active_seq_drawdown, 0.0)
        # Persisted atomically on disk with valid SHA256.
        self.assertTrue(os.path.exists(bm._recovery_rejoin_path()))
        self.assertEqual(len(bm.alerts), 1)
        self.assertIn("RECOVERY REJOIN MODE ACTIVE", bm.alerts[0])
        self.assertIn("/resume_normal", bm.alerts[0])

        # Wait through streaks 0..8 (including 5, 6, 7, 8 which are >= T=5!).
        for r, s in enumerate(range(0, 9), start=101):
            bm.engine.current_streak = s
            # Simulate observe() falsely opening Step 1 at streak >= 5
            if s >= 5:
                bm.engine.active_bet_sequence = True
                bm.engine.martingale_step = 0
            res = bm._evaluate_recovery_rejoin_tick(round_no=r, crash_val=1.25, session_locked=False)
            self.assertEqual(res["action"], "WAIT", f"must wait at streak={s}")
            self.assertFalse(bm.engine.active_bet_sequence)
            self.assertTrue(bm.is_recovery_rejoin_active())

        # Exact match: streak == 9 (T=5 + D=4) -> rejoins at Step 5/11 with stake 128 KES!
        bm.engine.current_streak = 9
        res = bm._evaluate_recovery_rejoin_tick(round_no=110, crash_val=1.10, session_locked=False)
        self.assertEqual(res["action"], "REJOIN")
        self.assertEqual(res["depth"], 4)
        self.assertEqual(res["stake"], 128.0)
        self.assertFalse(bm.is_recovery_rejoin_active())
        self.assertFalse(os.path.exists(bm._recovery_rejoin_path()))
        self.assertTrue(bm.engine.active_bet_sequence)
        self.assertEqual(bm.engine.martingale_step, 4)
        self.assertEqual(bm.engine.active_seq_M, 11)
        self.assertEqual(bm.engine.active_seq_drawdown, 120.0)
        self.assertEqual(bm.engine.active_seq_last_stake, 64.0)
        self.assertEqual(bm.engine.active_seq_actual_start_stake, 8.0)
        bm.scraper.release_recovery_hold.assert_called_once_with(reason="rejoin_condition_met", force=False)
        self.assertIn("RECOVERY REJOIN TRIGGERED", bm.alerts[-1])

    def test_dynamic_trigger_tightening_and_loosening(self):
        bm = self._make_bm(step=4, T=5, M=11, drawdown=120.0, streak=0)
        bm._arm_recovery_rejoin(reason="page_closed_unexpectedly", round_no=1)

        # If live T tightens 5 -> 6, requires 6 + 4 = 10 (holds at 9).
        bm.engine.current_T = 6
        bm.engine.current_streak = 9
        self.assertEqual(bm._evaluate_recovery_rejoin_tick(round_no=2, crash_val=1.1, session_locked=False)["action"], "WAIT")
        bm.engine.current_streak = 10
        self.assertEqual(bm._evaluate_recovery_rejoin_tick(round_no=3, crash_val=1.1, session_locked=False)["action"], "REJOIN")

        # If live T loosens 5 -> 4, still requires original 5 + 4 = 9 (never early).
        bm2 = self._make_bm(step=4, T=5, M=11, drawdown=120.0, streak=0)
        bm2._arm_recovery_rejoin(reason="page_closed_unexpectedly", round_no=1)
        bm2.engine.current_T = 4
        bm2.engine.current_streak = 8
        self.assertEqual(bm2._evaluate_recovery_rejoin_tick(round_no=2, crash_val=1.1, session_locked=False)["action"], "WAIT")
        bm2.engine.current_streak = 9
        self.assertEqual(bm2._evaluate_recovery_rejoin_tick(round_no=3, crash_val=1.1, session_locked=False)["action"], "REJOIN")

    def test_stream_confirmation_and_balance_guard_delay_rejoin(self):
        bm = self._make_bm(step=3, T=5, M=11, drawdown=56.0, start_stake=8.0, last_stake=32.0, balance=5000.0, streak=8)
        bm._arm_recovery_rejoin(reason="browser_context_closed", round_no=50)
        bm.engine.current_streak = 8

        # Still confirming fresh live stream (1/2) -> wait!
        bm.scraper._recovery_paused_betting = True
        bm.scraper._recovery_confirm_rounds = 1
        bm.scraper._recovery_confirm_rounds_required = 2
        res = bm._evaluate_recovery_rejoin_tick(round_no=51, crash_val=1.2, session_locked=False)
        self.assertEqual(res["action"], "WAIT")
        self.assertIn("stream_confirming", res["reason"])

        # Stream confirmed, but insufficient balance for 64 KES + 5 KES reserve -> wait + single alert!
        bm.scraper._recovery_confirm_rounds = 2
        bm.current_balance = 60.0
        res = bm._evaluate_recovery_rejoin_tick(round_no=52, crash_val=1.2, session_locked=False)
        self.assertEqual(res["action"], "WAIT")
        self.assertIn("BALANCE", res["reason"])
        alert_count = len(bm.alerts)
        self.assertIn("INSUFFICIENT BALANCE", bm.alerts[-1])
        bm._evaluate_recovery_rejoin_tick(round_no=53, crash_val=1.2, session_locked=False)
        self.assertEqual(len(bm.alerts), alert_count)  # alert throttled once

        # Balance topped up -> rejoins cleanly!
        bm.current_balance = 500.0
        res = bm._evaluate_recovery_rejoin_tick(round_no=54, crash_val=1.2, session_locked=False)
        self.assertEqual(res["action"], "REJOIN")
        self.assertEqual(res["stake"], 64.0)

    def test_in_flight_bet_defers_rejoin_until_settlement(self):
        bm = self._make_bm(step=2, T=5, M=11, drawdown=24.0)
        bm._p1_bet_active = True
        armed = bm.notify_recovery_interruption(reason="page_closed_unexpectedly", round_no=20)
        self.assertFalse(armed)
        self.assertTrue(bm._rejoin_pending_after_settlement)
        self.assertFalse(bm.is_recovery_rejoin_active())
        self.assertTrue(bm._is_recovery_bet_hold_active())

    def test_power_cut_restart_restores_file_or_auto_arms_from_status(self):
        # 1) Exact file persistence & reload across restart
        bm1 = self._make_bm(step=4, T=5, M=11, drawdown=120.0, start_stake=8.0, last_stake=64.0)
        bm1._arm_recovery_rejoin(reason="page_crashed", round_no=77, announce=False)
        bm2 = self._make_bm(step=0, T=5, M=11, drawdown=0.0)
        bm2._load_recovery_rejoin_state()
        self.assertTrue(bm2.is_recovery_rejoin_active())
        self.assertTrue(bm2._rejoin_restart_alert_pending)
        self.assertEqual(bm2._recovery_rejoin["interrupted_depth"], 4)
        self.assertEqual(bm2._recovery_rejoin["drawdown"], 120.0)

        # 2) Corrupt digest ignored safely
        path = bm2._recovery_rejoin_path()
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        raw["drawdown"] = 99999.0
        Path(path).write_text(json.dumps(raw), encoding="utf-8")
        bm3 = self._make_bm(step=0, T=5, M=11, drawdown=0.0)
        bm3._load_recovery_rejoin_state()
        self.assertFalse(bm3.is_recovery_rejoin_active())

        # 3) No rejoin file, but load_status() restored mid-sequence loss -> auto-arms rejoin!
        os.remove(path)
        bm4 = self._make_bm(step=3, T=5, M=11, drawdown=56.0, start_stake=8.0, last_stake=32.0)
        bm4._pending_p1_stake = 0.0
        bm4._load_recovery_rejoin_state()
        self.assertTrue(bm4.is_recovery_rejoin_active())
        self.assertFalse(bm4.engine.active_bet_sequence)
        self.assertEqual(bm4._recovery_rejoin["reason"], "process_restart_mid_sequence")

    def test_max_depth_not_rejoined_past_M(self):
        bm = self._make_bm(step=11, T=5, M=11, drawdown=1024.0)
        self.assertFalse(bm._arm_recovery_rejoin(reason="tab_close", round_no=10))
        self.assertFalse(bm.is_recovery_rejoin_active())
        self.assertIn("MAX DEPTH REACHED", bm.alerts[-1])

    def test_no_loss_step0_does_not_arm_rejoin(self):
        bm = self._make_bm(step=0, T=5, M=11, drawdown=0.0)
        self.assertFalse(bm._arm_recovery_rejoin(reason="tab_close", round_no=10))
        self.assertFalse(bm.is_recovery_rejoin_active())

    def test_resume_normal_cancels_and_status_reports_progress(self):
        bm = self._make_bm(step=4, T=5, M=11, drawdown=120.0, streak=6)
        bm._arm_recovery_rejoin(reason="network_drop", round_no=40)
        bm.engine.current_streak = 6
        status = bm.format_recovery_rejoin_status()
        self.assertIn("WAITING", status)
        self.assertIn("6 / 9", status)
        self.assertIn("120.00 KES", status)
        self.assertIn("/resume_normal", status)

        cancelled = bm.cancel_recovery_rejoin(reason="telegram:/resume_normal", actor="owner")
        self.assertTrue(cancelled["was_active"])
        self.assertEqual(cancelled["interrupted_depth"], 4)
        self.assertEqual(cancelled["abandoned_drawdown"], 120.0)
        self.assertFalse(bm.is_recovery_rejoin_active())
        self.assertFalse(os.path.exists(bm._recovery_rejoin_path()))
        self.assertIn("IDLE", bm.format_recovery_rejoin_status())

    def test_betting_manager_wiring_and_commands(self):
        self.assertIn("if rejoin_wait_active:", self.bm_src)
        self.assertIn("elif rejoin_triggered_this_round:", self.bm_src)
        self.assertIn('global_blocks.append("recovery_rejoin_waiting")', self.bm_src)
        self.assertIn('elif command in ("/rejoin_status", "/recovery_status"):', self.bm_src)
        self.assertIn('elif command in ("/resume_normal", "/rejoin_cancel", "/skip_rejoin", "/cancel_rejoin"):', self.bm_src)
        self.assertIn("REJOIN WAIT PRESERVED", self.bm_src)
        self.assertIn("rejoin_triggered_this_round", self.bm_src)


if __name__ == "__main__":
    unittest.main()
