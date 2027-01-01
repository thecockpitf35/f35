"""
test_turbo_engine.py — Comprehensive verification suite for standalone TurboEngine,
capital/ruin veto math, closed-window lifecycle, persistence integrity, Telegram
command routing, and BettingManager integration.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from config_validator import load_yaml_config, validate_config
from telegram_pipeline import CommandLane, OutboundPriority, classify_command
from turbo_engine import (
    TurboClosePolicy,
    TurboConfig,
    TurboEngine,
    TurboState,
    compute_ladder_geometry,
    compute_ruin_metrics,
    parse_turbo_args,
)


def _make_engine(tmpdir: str, *, cfg_override: dict | None = None, now_box: list[float] | None = None) -> TurboEngine:
    root_cfg = load_yaml_config("config_enhanced.yaml")
    t_cfg = dict(root_cfg.get("turbo", {}))
    if cfg_override:
        t_cfg.update(cfg_override)
    state_path = os.path.join(tmpdir, "turbo_state.json")
    now_fn = (lambda: now_box[0]) if now_box is not None else None
    return TurboEngine(t_cfg, root_config=root_cfg, state_path=state_path, now_fn=now_fn)


class TestTurboGeometryAndParsing(unittest.TestCase):
    def test_exact_2x_doubling_ladder(self):
        steps, total, peak = compute_ladder_geometry(8.0, 11, 2.0)
        self.assertEqual(len(steps), 11)
        self.assertEqual(steps[0], 8)
        self.assertEqual(steps[-1], 8192)
        self.assertEqual(peak, 8192)
        self.assertEqual(total, 16376)

    def test_non_2x_recovery_steps_are_net_positive(self):
        target = 1.60
        steps, total, peak = compute_ladder_geometry(5.0, 8, target)
        self.assertEqual(len(steps), 8)
        self.assertEqual(total, sum(steps))
        self.assertEqual(peak, max(steps))
        cum_loss = 0
        for idx, s in enumerate(steps):
            net_win = s * (target - 1.0) - cum_loss
            self.assertGreater(net_win, 0.0, f"step {idx} stake {s} fails net-positive recovery")
            cum_loss += s

    def test_ruin_metrics_match_pareto_baseline(self):
        # At 2.0x with 3% house edge: p_hit = 0.485, q_miss = 0.515
        m = compute_ruin_metrics(T=5, M=11, target_mult=2.0, house_edge=0.03, rounds_bound=200, wins_bound=None)
        self.assertAlmostEqual(m["p_hit"], 0.485, places=6)
        self.assertAlmostEqual(m["p_seq_bust"], 0.515 ** 11, places=6)
        self.assertGreater(m["p_window_ruin"], 0.0)
        self.assertLess(m["p_window_ruin"], 0.05)

    def test_parser_rejects_open_ended_requests(self):
        # Bare / no window / no stake
        for bad_args in ([], ["rounds=25"], ["wins=3"], ["stake=5"], ["25r"], ["3w"]):
            req, err = parse_turbo_args(bad_args, command="/turbo_on")
            self.assertIsNone(req, f"Expected rejection for {bad_args}")
            self.assertTrue(bool(err))

    def test_parser_supports_kv_and_shorthand(self):
        req_kv, err_kv = parse_turbo_args(
            ["rounds=25", "stake=5", "T=5", "M=11", "target=2.0", "sl=250", "tp=100", "ttl=600", "close=stop"],
            command="/turbo_on",
        )
        self.assertIsNone(err_kv)
        self.assertIsNotNone(req_kv)
        assert req_kv is not None
        self.assertEqual(req_kv.rounds, 25)
        self.assertIsNone(req_kv.wins)
        self.assertEqual(req_kv.start_stake, 5.0)
        self.assertEqual(req_kv.close_policy, "STOP")

        req_r, err_r = parse_turbo_args(["25r", "5"], command="/turbo_on")
        self.assertIsNone(err_r)
        assert req_r is not None
        self.assertEqual((req_r.rounds, req_r.wins, req_r.start_stake), (25, None, 5.0))

        req_w, err_w = parse_turbo_args(["3w", "5"], command="/turbo_on")
        self.assertIsNone(err_w)
        assert req_w is not None
        self.assertEqual((req_w.rounds, req_w.wins, req_w.start_stake), (None, 3, 5.0))


class TestTurboVetoGate(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.now = [1000.0]
        self.eng = _make_engine(self.td.name, now_box=self.now)

    def tearDown(self):
        self.td.cleanup()

    def test_approves_safe_stake_8_and_vetoes_stake_9_at_20100(self):
        req_ok, _ = parse_turbo_args(["rounds=50", "stake=8", "T=5", "M=11", "target=2.0"])
        assert req_ok is not None
        v_ok = self.eng.evaluate_veto(req_ok, balance=20100.0)
        self.assertTrue(v_ok.approved, v_ok.reasons)
        self.assertEqual(v_ok.fixed_start_stake, 8)
        self.assertEqual(v_ok.ladder_cost, 16376)

        req_hi, _ = parse_turbo_args(["rounds=50", "stake=9", "T=5", "M=11", "target=2.0"])
        assert req_hi is not None
        v_hi = self.eng.evaluate_veto(req_hi, balance=20100.0)
        self.assertFalse(v_hi.approved)
        self.assertEqual(v_hi.max_safe_stake, 8)

    def test_vetoes_high_ruin_low_M_and_missing_full_cover(self):
        req_low_m, _ = parse_turbo_args(["rounds=30", "stake=1", "T=5", "M=6", "target=2.0"])
        assert req_low_m is not None
        v_low_m = self.eng.evaluate_veto(req_low_m, balance=20100.0)
        self.assertFalse(v_low_m.approved)
        self.assertTrue(any("ruin" in r.lower() or "cover" in r.lower() for r in v_low_m.reasons))

        req_gap, _ = parse_turbo_args(["rounds=30", "stake=1", "T=4", "M=11", "target=2.0"])
        assert req_gap is not None
        v_gap = self.eng.evaluate_veto(req_gap, balance=20100.0)
        self.assertFalse(v_gap.approved)
        self.assertTrue(any("cover" in r.lower() or "16" in r for r in v_gap.reasons))

    def test_vetoes_operator_halt_active_seq_and_cra_block(self):
        req, _ = parse_turbo_args(["rounds=20", "stake=5"])
        assert req is not None
        self.assertFalse(self.eng.evaluate_veto(req, balance=20100.0, operator_halted=True).approved)
        self.assertFalse(self.eng.evaluate_veto(req, balance=20100.0, primary_seq_active=True).approved)
        self.assertFalse(self.eng.evaluate_veto(req, balance=20100.0, cra_blocked_reason="DD freeze").approved)

    def test_vetoes_out_of_bounds_window_and_ttl(self):
        for args in (
            ["rounds=999", "stake=2"],
            ["wins=100", "stake=2"],
            ["rounds=10", "stake=2", "ttl=10"],
            ["rounds=10", "stake=2", "ttl=99999"],
            ["rounds=10", "stake=2", "target=5.0"],
            ["rounds=10", "stake=2", "T=1"],
            ["rounds=10", "stake=2", "M=15"],
        ):
            req, err = parse_turbo_args(args)
            if err:
                continue
            assert req is not None
            v = self.eng.evaluate_veto(req, balance=20100.0)
            self.assertFalse(v.approved, f"Expected veto for {args}")


class TestTurboClosingLifecycle(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.now = [1000.0]
        self.eng = _make_engine(self.td.name, now_box=self.now)

    def tearDown(self):
        self.td.cleanup()

    def _activate(self, args: list[str], balance: float = 20100.0):
        req, err = parse_turbo_args(args)
        self.assertIsNone(err)
        assert req is not None
        ok, veto, win = self.eng.activate(req, balance=balance, round_no=100)
        self.assertTrue(ok, veto.reasons)
        self.assertTrue(veto.approved, veto.reasons)
        self.assertIsNotNone(win)
        return win

    def test_close_rounds_complete_and_deferred_while_seq_active(self):
        self._activate(["rounds=2", "stake=5"])
        self.assertIsNone(self.eng.on_round_tick(101, balance=20100.0, primary_seq_active=False))
        # On round 2 while sequence is active, enter CLOSING_WAIT_IDLE
        res_defer = self.eng.on_round_tick(102, balance=20100.0, primary_seq_active=True)
        self.assertIsNone(res_defer)
        self.assertEqual(self.eng.state, TurboState.CLOSING_WAIT_IDLE)
        # No new entries allowed while closing
        sig, _, _, owns, _ = self.eng.evaluate_signal(
            "BET", 8.0, "primary", current_streak=6, active_seq=False, martingale_step=0, balance=20100.0
        )
        self.assertEqual(sig, "WAIT")
        self.assertFalse(owns)
        # Once sequence clears, closes cleanly
        closed = self.eng.record_bet_settlement(won=True, actual_stake=5.0, pnl_delta=5.0, primary_seq_active=False)
        self.assertIsNotNone(closed)
        assert closed is not None
        self.assertEqual(closed["close_reason"], "WINDOW_ROUNDS_COMPLETE")
        self.assertEqual(self.eng.state, TurboState.IDLE)

    def test_close_wins_target_and_max_rounds_backstop(self):
        self._activate(["wins=1", "stake=5"])
        self.eng.record_bet_placed(1)
        closed = self.eng.record_bet_settlement(won=True, actual_stake=5.0, pnl_delta=5.0, primary_seq_active=False)
        assert closed is not None
        self.assertEqual(closed["close_reason"], "WINDOW_WINS_TARGET")

        self._activate(["wins=2", "max_rounds=2", "stake=5"])
        self.eng.on_round_tick(101, balance=20100.0, primary_seq_active=False)
        closed2 = self.eng.on_round_tick(102, balance=20100.0, primary_seq_active=False)
        assert closed2 is not None
        self.assertEqual(closed2["close_reason"], "MAX_ROUNDS_BACKSTOP")

    def test_close_stop_loss_profit_target_ttl_insolvency_abort(self):
        self._activate(["rounds=20", "stake=5", "sl=10"])
        closed = self.eng.record_bet_settlement(won=False, actual_stake=10.0, pnl_delta=-10.0, primary_seq_active=False)
        assert closed is not None
        self.assertEqual(closed["close_reason"], "STOP_LOSS_HIT")

        self._activate(["rounds=20", "stake=5", "tp=10"])
        closed = self.eng.record_bet_settlement(won=True, actual_stake=10.0, pnl_delta=10.0, primary_seq_active=False)
        assert closed is not None
        self.assertEqual(closed["close_reason"], "PROFIT_TARGET_HIT")

        self._activate(["rounds=20", "stake=5", "ttl=60"])
        self.now[0] += 61.0
        closed = self.eng.on_round_tick(101, balance=20100.0, primary_seq_active=False)
        assert closed is not None
        self.assertEqual(closed["close_reason"], "WALL_CLOCK_EXPIRED")

        self._activate(["rounds=20", "stake=5"])
        closed = self.eng.on_round_tick(101, balance=50.0, primary_seq_active=False)
        assert closed is not None
        self.assertEqual(closed["close_reason"], "CAPITAL_INSOLVENT")

        self._activate(["rounds=20", "stake=5"])
        ab = self.eng.abort("OPERATOR_ABORT")
        self.assertIsNotNone(ab["closed"])
        self.assertEqual(ab["closed"]["close_reason"], "OPERATOR_ABORT")

    def test_overlap_refused(self):
        self._activate(["rounds=20", "stake=5"])
        req2, _ = parse_turbo_args(["rounds=10", "stake=2"])
        assert req2 is not None
        ok2, veto2, win2 = self.eng.activate(req2, balance=20100.0, round_no=101)
        self.assertFalse(ok2)
        self.assertIsNone(win2)
        self.assertFalse(veto2.approved)

    def test_restart_auto_closes_and_tampered_state_fails_closed(self):
        self._activate(["rounds=20", "stake=5"])
        # Re-open engine simulating process restart
        restarted = _make_engine(self.td.name, now_box=self.now)
        self.assertEqual(restarted.state, TurboState.IDLE)
        self.assertIsNotNone(restarted.last_closed_window)
        assert restarted.last_closed_window is not None
        self.assertEqual(restarted.last_closed_window["close_reason"], "RESTART_AUTO_CLOSE")

        # Tamper JSON digest on disk
        path = os.path.join(self.td.name, "turbo_state.json")
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        data["payload"]["state"] = "ACTIVE"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

        corrupt = _make_engine(self.td.name, now_box=self.now)
        self.assertEqual(corrupt.state, TurboState.IDLE)
        self.assertIsNone(corrupt.active_window)
        self.assertTrue(bool(corrupt.state_error))
        self.assertEqual(corrupt.last_closed_window["close_reason"], "CORRUPT_STATE_FAIL_CLOSED")


class TestTurboCommandsAndIntegration(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.eng = _make_engine(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_pipeline_classifications_for_new_and_existing_turbo_cmds(self):
        p_check = classify_command("/turbo_check rounds=20 stake=5")
        self.assertEqual(p_check.lane, CommandLane.TURBO_PRIORITY)
        self.assertFalse(p_check.risk_increasing)
        self.assertEqual(p_check.outbound_priority, OutboundPriority.EXPRESS)

        p_hist = classify_command("/turbo_history")
        self.assertEqual(p_hist.lane, CommandLane.TURBO_PRIORITY)
        self.assertFalse(p_hist.risk_increasing)

        p_on = classify_command("/turbo_on rounds=20 stake=5")
        self.assertEqual(p_on.lane, CommandLane.TURBO_PRIORITY)
        self.assertTrue(p_on.risk_increasing)

        p_off = classify_command("/turbo_off")
        self.assertEqual(p_off.lane, CommandLane.CRITICAL_SAFETY)
        self.assertTrue(p_off.is_turbo_abort)

    def test_all_handle_commands_work_and_never_leave_open(self):
        msg_bare, _ = self.eng.handle_command("/turbo_on", [], balance=20100.0)
        self.assertIn("REFUSED", msg_bare.upper())
        self.assertEqual(self.eng.state, TurboState.IDLE)

        msg_check, _ = self.eng.handle_command("/turbo_check", ["25r", "5"], balance=20100.0)
        self.assertIn("APPROVED", msg_check.upper())
        self.assertEqual(self.eng.state, TurboState.IDLE)

        msg_on, _ = self.eng.handle_command("/turbo_on", ["25r", "5", "close=stop"], balance=20100.0)
        self.assertIn("ACTIVATED", msg_on.upper())
        self.assertEqual(self.eng.state, TurboState.ACTIVE)

        msg_st, _ = self.eng.handle_command("/turbo_status", [], balance=20100.0)
        self.assertIn("ACTIVE", msg_st.upper())

        msg_cfg, _ = self.eng.handle_command("/turbo_config", [], balance=20100.0)
        self.assertIn("HARD MAX ROUNDS", msg_cfg.upper())

        msg_off, closed = self.eng.handle_command("/turbo_abort", [], balance=20100.0)
        self.assertIsNotNone(closed)
        assert closed is not None
        self.assertEqual(closed["close_policy"], TurboClosePolicy.STOP.value)
        self.assertIn("ABORT", msg_off.upper())

        msg_hist, _ = self.eng.handle_command("/turbo_history", [], balance=20100.0)
        self.assertIn("OPERATOR_ABORT", msg_hist)

        msg_set, _ = self.eng.handle_command("/turbo_set", ["max_window_ruin_prob=0.03"], balance=20100.0)
        self.assertIn("0.03", msg_set)
        self.assertAlmostEqual(self.eng.cfg.max_window_ruin_prob, 0.03, places=6)

    def test_config_validator_has_zero_errors_with_turbo_block(self):
        cfg = load_yaml_config("config_enhanced.yaml")
        report = validate_config(cfg)
        errors = [f for f in report.findings if f.severity == "ERROR"]
        self.assertEqual(errors, [], f"Unexpected validator errors: {errors}")

    def test_config_validator_catches_invalid_turbo_bounds(self):
        cfg = load_yaml_config("config_enhanced.yaml")
        cfg["turbo"]["max_seq_ruin_prob"] = 0.99
        cfg["turbo"]["hard_max_rounds"] = 0
        report = validate_config(cfg)
        turbo_errs = [f for f in report.findings if f.finding_id == "CFG-TURBO-001"]
        self.assertTrue(len(turbo_errs) >= 1)

    def test_betting_manager_turbo_handler_and_abort_integration(self):
        import ast
        import logging
        from typing import Any, Dict, List, Optional, Tuple

        with open("betting_manager.py", "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename="betting_manager.py")
        wanted = {
            "_apply_turbo_close_policy",
            "_format_turbo_close_alert",
            "_build_turbo_intel_snapshot",
            "_get_turbo_cra_blocked_reason",
            "_handle_turbo_engine_command",
            "get_turbo_control_status",
            "process_telegram_command",
        }
        ns: Dict[str, Any] = {
            "asyncio": asyncio,
            "logger": logging.getLogger("test_turbo_bm"),
            "Any": Any,
            "Dict": Dict,
            "List": List,
            "Optional": Optional,
            "Tuple": Tuple,
        }
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "BettingManager":
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in wanted:
                        mod = ast.Module(body=[item], type_ignores=[])
                        exec(compile(mod, "betting_manager.py", "exec"), ns)

        fake = SimpleNamespace()
        fake.config = load_yaml_config("config_enhanced.yaml")
        fake.turbo_engine = _make_engine(self.td.name)
        fake.injector = SimpleNamespace(
            enabled=True,
            state=SimpleNamespace(value="ARMED"),
            disable=lambda reason="": setattr(fake.injector, "enabled", False) or {"enabled": False, "state": "IDLE", "verified": True},
        )
        fake._tg_pipeline = SimpleNamespace(turbo_abort_epoch=0, safety_halt_epoch=0)
        fake.current_balance = 20100.0
        fake.last_round_processed = 100
        fake._operator_halt_active = False
        fake._operator_halt_reason = ""
        fake.engine = SimpleNamespace(active_bet_sequence=False)
        fake._last_cra_decision = None
        fake.auto_bet_enabled = True
        fake.scraper = SimpleNamespace(system_mode="ACTIVE")
        fake.save_config_file = lambda: None
        fake.save_status = lambda: None
        fake.primary_chat_id = "123"
        fake.telegram_chat_id = "123"
        fake.secondary_chat_id = ""
        sent = []

        async def _send(msg, **kw):
            sent.append(msg)

        fake.send_telegram_alert = _send
        fake.get_telegram_pipeline_status = lambda: {"commands": {"running": True, "turbo_abort_epoch": fake._tg_pipeline.turbo_abort_epoch, "safety_halt_epoch": 0}, "outbound": {"running": True}}
        for name in wanted:
            setattr(fake, name, ns[name].__get__(fake, SimpleNamespace))
        fake._turbo_command_handler = fake._handle_turbo_engine_command

        tc = fake.get_turbo_control_status()
        self.assertTrue(tc["separate_turbo_mode_present"])
        self.assertEqual(tc["mapped_execution_module"], "TurboEngine")

        # Activate via real process_telegram_command
        res_on = asyncio.run(fake.process_telegram_command("/turbo_on rounds=20 stake=5 close=stop", "123", "tok"))
        self.assertIn("ACTIVATED", res_on.upper())
        self.assertTrue(fake.turbo_engine.is_active())

        # Abort disables injector, bumps epoch, closes Turbo window, and enforces close_policy=STOP
        res_off = asyncio.run(fake.process_telegram_command("/turbo_off", "123", "tok"))
        self.assertIn("ABORT", res_off.upper())
        self.assertFalse(fake.turbo_engine.is_active())
        self.assertFalse(fake.injector.enabled)
        self.assertEqual(fake._tg_pipeline.turbo_abort_epoch, 1)
        self.assertFalse(fake.auto_bet_enabled)
        self.assertEqual(fake.scraper.system_mode, "STOPPED")


class TestTurboIntelligenceVetoes(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.eng = _make_engine(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def _check(self, intel: dict | None = None, args: list[str] | None = None):
        req, err = parse_turbo_args(args or ["rounds=25", "stake=5"])
        self.assertIsNone(err)
        assert req is not None
        return self.eng.evaluate_veto(req, balance=20100.0, intel_snapshot=intel)

    def test_cold_monitor_trap_and_probabilities_veto(self):
        # Trap alarm blocks
        v_trap = self._check({"cold": {"trap_detected": True, "trap_reasons": ["Overdue C10"], "prob_c9": 0.10, "prob_c12": 0.02}})
        self.assertFalse(v_trap.approved)
        self.assertTrue(any("trap" in r.lower() for r in v_trap.reasons))

        # P(Class 9+) >= 0.20 blocks
        v_c9 = self._check({"cold": {"trap_detected": False, "prob_c9": 0.22, "prob_c12": 0.02}})
        self.assertFalse(v_c9.approved)
        self.assertTrue(any("class 9+" in r.lower() for r in v_c9.reasons))

        # P(Class 12+) >= 0.08 blocks
        v_c12 = self._check({"cold": {"trap_detected": False, "prob_c9": 0.12, "prob_c12": 0.09}})
        self.assertFalse(v_c12.approved)
        self.assertTrue(any("class 12+" in r.lower() for r in v_c12.reasons))

        # Moderate P(Class 6+) warns only
        v_c6 = self._check({"cold": {"trap_detected": False, "prob_c6": 0.40, "prob_c9": 0.10, "prob_c12": 0.02}})
        self.assertTrue(v_c6.approved)
        self.assertTrue(any("class 6+" in w.lower() for w in v_c6.warnings))

    def test_governor_posture_and_session_critical_veto(self):
        for bad_posture in ("DEFENSIVE", "BOTH"):
            v = self._check({"governor": {"posture": bad_posture, "session_critical": False, "buffer_used_fraction": 0.2}})
            self.assertFalse(v.approved, bad_posture)
            self.assertTrue(any(bad_posture.lower() in r.lower() for r in v.reasons))

        v_crit = self._check({"governor": {"posture": "BASELINE", "session_critical": True, "buffer_used_fraction": 0.85}})
        self.assertFalse(v_crit.approved)
        self.assertTrue(any("critical" in r.lower() for r in v_crit.reasons))

        for ok_posture in ("BASELINE", "AGGRESSIVE"):
            v_ok = self._check({"governor": {"posture": ok_posture, "session_critical": False, "buffer_used_fraction": 0.1}})
            self.assertTrue(v_ok.approved, v_ok.reasons)

    def test_spell_fusion_and_hazard_vetoes(self):
        # Spell warming up warns only
        v_warm = self._check({"spell": {"ready": False, "deviation_sigma": 4.0, "current_dry_spell": 9}})
        self.assertTrue(v_warm.approved)
        self.assertTrue(any("warming up" in w.lower() for w in v_warm.warnings))

        # Spell ready with sigma >= 2.0 blocks
        v_sp = self._check({"spell": {"ready": True, "deviation_sigma": 2.4, "current_dry_spell": 8}})
        self.assertFalse(v_sp.approved)
        self.assertTrue(any("spellengine" in r.lower() for r in v_sp.reasons))

        # Fusion hard_veto blocks
        v_fus = self._check({"fusion": {"hard_veto": True, "veto_reason": "stale evidence", "score": -0.6}})
        self.assertFalse(v_fus.approved)
        self.assertTrue(any("modulefusion" in r.lower() for r in v_fus.reasons))

        # Hazard HIGH/CRITICAL block; ELEVATED/NORMAL pass
        for lvl in ("HIGH", "CRITICAL"):
            v_h = self._check({"hazard": {"level": lvl, "p_fail": 0.15}})
            self.assertFalse(v_h.approved, lvl)
        for lvl in ("NORMAL", "ELEVATED"):
            v_h_ok = self._check({"hazard": {"level": lvl, "p_fail": 0.02}})
            self.assertTrue(v_h_ok.approved, lvl)

    def test_intel_vetoes_can_be_toggled_while_solvency_stays_active(self):
        msg, _ = self.eng.handle_command("/turbo_set", ["intel_vetoes_enabled=false"], balance=20100.0)
        self.assertIn("False", msg)
        bad_intel = {
            "cold": {"trap_detected": True, "prob_c9": 0.5, "prob_c12": 0.2},
            "governor": {"posture": "DEFENSIVE", "session_critical": True},
        }
        # Intel bypassed with warning when stake is solvent
        v_ok = self._check(bad_intel, ["rounds=20", "stake=5"])
        self.assertTrue(v_ok.approved)
        self.assertTrue(any("disabled" in w.lower() for w in v_ok.warnings))
        # Solvency veto still enforced!
        v_insolv = self._check(bad_intel, ["rounds=20", "stake=9"])
        self.assertFalse(v_insolv.approved)

    def test_config_validator_catches_invalid_intelligence_vetoes(self):
        cfg = load_yaml_config("config_enhanced.yaml")
        cfg["turbo"]["intelligence_vetoes"]["block_on_cold_prob_c9"] = 1.5
        cfg["turbo"]["intelligence_vetoes"]["block_on_spell_sigma"] = -1.0
        cfg["turbo"]["intelligence_vetoes"]["block_on_hazard_levels"] = "HIGH"
        report = validate_config(cfg)
        turbo_errs = [f for f in report.findings if f.finding_id == "CFG-TURBO-001"]
        self.assertTrue(len(turbo_errs) >= 1)
        self.assertIn("block_on_cold_prob_c9", turbo_errs[0].observed)
        self.assertIn("block_on_spell_sigma", turbo_errs[0].observed)
        self.assertIn("block_on_hazard_levels", turbo_errs[0].observed)

    def test_bm_cra_activation_veto_and_live_intel_snapshot(self):
        import ast
        import logging
        from typing import Any, Dict, List, Optional, Tuple

        with open("betting_manager.py", "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename="betting_manager.py")
        wanted = {
            "_apply_turbo_close_policy",
            "_format_turbo_close_alert",
            "_build_turbo_intel_snapshot",
            "_get_turbo_cra_blocked_reason",
            "_handle_turbo_engine_command",
            "process_telegram_command",
        }
        ns: Dict[str, Any] = {
            "asyncio": asyncio,
            "logger": logging.getLogger("test_turbo_intel_bm"),
            "Any": Any,
            "Dict": Dict,
            "List": List,
            "Optional": Optional,
            "Tuple": Tuple,
        }
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "BettingManager":
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in wanted:
                        exec(compile(ast.Module(body=[item], type_ignores=[]), "betting_manager.py", "exec"), ns)

        fake = SimpleNamespace()
        fake.config = load_yaml_config("config_enhanced.yaml")
        fake.turbo_engine = _make_engine(self.td.name)
        fake.injector = None
        fake._tg_pipeline = SimpleNamespace(turbo_abort_epoch=0, safety_halt_epoch=0)
        fake.current_balance = 20100.0
        fake.last_round_processed = 200
        fake._operator_halt_active = False
        fake._operator_halt_reason = ""
        fake.engine = SimpleNamespace(active_bet_sequence=False, martingale_step=0, current_streak=0, base_stake=8.0, current_M=11, current_T=5)
        fake.capital_risk = SimpleNamespace(shadow_mode=False)
        fake.last_capital_risk_decision = SimpleNamespace(action=SimpleNamespace(value="FREEZE"), max_stake=0.0, reason="dd_freeze")
        fake.cold_monitor = SimpleNamespace(enabled=True, evaluate_cold_risk=lambda eng, rno: {"trap_detected": True, "trap_reasons": ["C10 overdue"], "prob_c9": 0.25, "prob_c12": 0.04, "prob_c6": 0.45})
        fake.governor = SimpleNamespace(enabled=True, current_posture="DEFENSIVE", session_risk_state=lambda: {"critical": False, "buffer_used_fraction": 0.3})
        fake.spell_engine = SimpleNamespace(enabled=True, get_stats=lambda: SimpleNamespace(deviation_sigma=2.5, current_dry_spell=9), get_advice=lambda: {"ready": True, "tags": ["DEEP_DRY_SPELL"]})
        fake._last_fusion = {"hard_veto": True, "veto_reason": "low_confidence", "score": -0.4}
        fake.sequence_hazard = SimpleNamespace(compute_hazard=lambda **kw: {"level": "HIGH", "p_fail": 0.12})

        async def _send(msg, **kw):
            pass

        fake.send_telegram_alert = _send
        fake.get_telegram_pipeline_status = lambda: {"commands": {"running": True}, "outbound": {"running": True}}
        for name in wanted:
            setattr(fake, name, ns[name].__get__(fake, SimpleNamespace))
        fake._turbo_command_handler = fake._handle_turbo_engine_command

        res = asyncio.run(fake.process_telegram_command("/turbo_on rounds=20 stake=5", "123", "tok"))
        self.assertIn("VETOED", res.upper())
        self.assertIn("FREEZE", res)
        self.assertIn("ColdPreHitMonitor", res)
        self.assertIn("AdaptiveGovernor", res)
        self.assertIn("SpellEngine", res)
        self.assertIn("ModuleFusion", res)
        self.assertIn("SequenceHazardEngine", res)
        self.assertIn("Intel Gate:", res)
        self.assertFalse(fake.turbo_engine.is_active())

        # CRA shadow_mode=True ignores last_capital_risk_decision
        fake.capital_risk.shadow_mode = True
        self.assertEqual(fake._get_turbo_cra_blocked_reason(), "")

    def test_non_interference_across_all_turbo_states(self):
        now = [1000.0]
        # 1. IDLE: evaluate_signal is a pure pass-through
        eng_idle = _make_engine(self.td.name, now_box=now)
        self.assertFalse(eng_idle.is_active(primary_seq_active=False))
        self.assertEqual(
            eng_idle.evaluate_signal("BET", 8.0, "agm", current_streak=5, active_seq=False, martingale_step=0, balance=20100.0),
            ("BET", 8.0, "agm", False, 2.0),
        )

        # 2. DISABLED: refuses activation and stays pass-through
        eng_dis = _make_engine(self.td.name, cfg_override={"enabled": False}, now_box=now)
        req, _ = parse_turbo_args(["rounds=20", "stake=5"])
        assert req is not None
        ok, veto, _ = eng_dis.activate(req, balance=20100.0, round_no=1)
        self.assertFalse(ok)
        self.assertFalse(eng_dis.is_active())
        self.assertEqual(
            eng_dis.evaluate_signal("BET", 8.0, "agm", current_streak=5, active_seq=False, martingale_step=0, balance=20100.0),
            ("BET", 8.0, "agm", False, 2.0),
        )

        # 3. TTL expiry while sequence is ACTIVE defers to CLOSING_WAIT_IDLE (does NOT drop mid-ladder)
        eng_ttl = _make_engine(self.td.name, now_box=now)
        req_ttl, _ = parse_turbo_args(["rounds=20", "stake=5", "ttl=60"])
        assert req_ttl is not None
        ok_t, veto_t, _ = eng_ttl.activate(req_ttl, balance=20100.0, round_no=1)
        self.assertTrue(ok_t, veto_t.reasons)
        now[0] += 65.0  # TTL expired!
        self.assertTrue(eng_ttl.is_active(primary_seq_active=True))
        self.assertEqual(eng_ttl.state, TurboState.CLOSING_WAIT_IDLE)
        # Active ladder step still runs until settled
        sig_mid, stk_mid, _, owns_mid, _ = eng_ttl.evaluate_signal(
            "WAIT", 0.0, "agm", current_streak=0, active_seq=True, martingale_step=1, balance=20100.0
        )
        self.assertEqual((sig_mid, stk_mid, owns_mid), ("BET", 10.0, True))
        # Once sequence clears, closes cleanly back to IDLE pass-through
        closed = eng_ttl.record_bet_settlement(won=True, actual_stake=10.0, pnl_delta=10.0, primary_seq_active=False)
        self.assertIsNotNone(closed)
        assert closed is not None
        self.assertEqual(closed["close_reason"], "WALL_CLOCK_EXPIRED")
        self.assertEqual(eng_ttl.state, TurboState.IDLE)
        self.assertEqual(
            eng_ttl.evaluate_signal("BET", 8.0, "agm", current_streak=5, active_seq=False, martingale_step=0, balance=20100.0),
            ("BET", 8.0, "agm", False, 2.0),
        )


if __name__ == "__main__":
    unittest.main()
