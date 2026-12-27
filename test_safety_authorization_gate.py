#!/usr/bin/env python3
"""
test_safety_authorization_gate.py — Final Take-Off Gate regression suite.

Verifies every mandatory Panel 1 and Panel 2 safety gate independently,
combined multi-gate lockouts, exact post-gate approved_stake alignment,
risk_restrictions <-> BET mutual exclusion, and advisory/dry-run isolation.

Executes the REAL BettingManager._evaluate_panel_authorizations and
BettingManager.save_status methods extracted via AST (pure Python stdlib,
zero Flask/Dash/Selenium/YAML dependencies).
"""

from __future__ import annotations

import ast
import asyncio
import copy
import json
import math
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import decision_contract as dc

REPO_ROOT = Path(__file__).resolve().parent


def _extract_bm_methods() -> Dict[str, Any]:
    """Load real _evaluate_panel_authorizations and save_status from betting_manager.py."""
    src = (REPO_ROOT / "betting_manager.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="betting_manager.py")
    target_names = {"_evaluate_panel_authorizations", "save_status"}
    nodes: List[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in target_names:
            nodes.append(node)
    if len(nodes) != len(target_names):
        found = {n.name for n in nodes if isinstance(n, ast.FunctionDef)}
        raise RuntimeError(f"Expected {target_names}, found {found}")

    captured: Dict[str, Any] = {"status_writes": [], "signal_writes": []}

    class _Logger:
        def error(self, *a, **kw):
            captured["errors"].append(a)

        def warning(self, *a, **kw):
            captured["warnings"].append(a)

        def info(self, *a, **kw):
            pass

        def debug(self, *a, **kw):
            pass

    captured["errors"] = []
    captured["warnings"] = []

    def _fake_safe_atomic_write(path, data, is_json=True):
        captured["status_writes"].append((path, copy.deepcopy(data)))

    def _fake_publish_signal(**kwargs):
        captured["signal_writes"].append(copy.deepcopy(kwargs))

    ns: Dict[str, Any] = {
        "asyncio": asyncio,
        "Dict": Dict,
        "List": List,
        "Optional": Optional,
        "Any": Any,
        "Tuple": Tuple,
        "math": math,
        "datetime": datetime,
        "timezone": timezone,
        "logger": _Logger(),
        "BETTING_STATUS_PATH": "betting_status.json",
        "DEFAULT_DECISION_TTL_SECONDS": dc.DEFAULT_DECISION_TTL_SECONDS,
        "_build_decision_snapshot": dc.build_authoritative_decision_snapshot,
        "safe_atomic_write": _fake_safe_atomic_write,
        "async_safe_atomic_write": _fake_safe_atomic_write,
        "publish_signal": _fake_publish_signal,
    }
    mod = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(mod)
    exec(compile(mod, "betting_manager.py", "exec"), ns)
    ns["_captured"] = captured
    return ns


class _FakeEnum:
    def __init__(self, value: str) -> None:
        self.value = value


class _FakeCRA:
    def __init__(
        self,
        action: str = "ALLOW",
        risk_level: str = "NORMAL",
        max_stake: float = 100.0,
        risk_budget_fraction: float = 1.0,
        allow_secondary: bool = True,
        reason: str = "nominal",
    ) -> None:
        self.action = _FakeEnum(action)
        self.risk_level = _FakeEnum(risk_level)
        self.max_stake = max_stake
        self.risk_budget_fraction = risk_budget_fraction
        self.allow_secondary = allow_secondary
        self.reason = reason

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": self.action.value,
            "risk_level": self.risk_level.value,
            "max_stake": self.max_stake,
            "risk_budget_fraction": self.risk_budget_fraction,
            "allow_secondary": self.allow_secondary,
            "reason": self.reason,
        }


class _FakeExecAdapter:
    def __init__(self, p1_ok: bool = True, p2_ok: bool = True) -> None:
        self.p1_ok = p1_ok
        self.p2_ok = p2_ok

    def can_prepare(self, panel_id: str) -> Tuple[bool, str]:
        if panel_id == "P1":
            return (self.p1_ok, "OK" if self.p1_ok else "UNKNOWN_LOCK")
        return (self.p2_ok, "OK" if self.p2_ok else "UNKNOWN_LOCK")


def _make_bm(ns: Dict[str, Any], **overrides: Any) -> Any:
    bm = types.SimpleNamespace()
    bm._evaluate_panel_authorizations = types.MethodType(ns["_evaluate_panel_authorizations"], bm)
    bm.save_status = types.MethodType(ns["save_status"], bm)
    bm.dry_run = True
    bm.auto_bet_enabled = False
    bm.current_balance = 500.0
    bm.dry_run_balance = 500.0
    bm.dry_run_opening_balance = 500.0
    bm.dry_run_peak_balance = 500.0
    bm.real_balance = None
    bm.real_opening_balance = None
    bm.reserved_profits_banked = 0.0
    bm._peak_balance = 500.0
    bm.bare_min_balance = 50.0
    bm.min_stake = 1.0
    bm.panel1_enabled = True
    bm.panel2_enabled = True
    bm.recovery_enabled = False
    bm.secondary_target_mode = "dynamic"
    bm._pending_recovery_stake = 0.0
    bm.is_profit_target_locked = False
    bm.is_stop_loss_locked = False
    bm.session_lock_reason = ""
    bm._sg_enabled = True
    bm._sg_freeze_new = False
    bm._sg_pending_credits = []
    bm._sg_cumulative_gap = 0.0
    bm._p1_unknown_order = False
    bm._p2_unknown_order = False
    bm._last_tail_lock_pub = None
    bm._last_fusion = None
    bm._last_completed_round_number = 100
    bm._last_crash_multiplier = 1.45
    bm._last_completed_at_utc = dc.utc_now_iso()
    bm._last_crash_detected_epoch = time.time() - 0.1
    bm.last_signal = "BET"
    bm.last_stake = 8.0
    bm.last_reason = "streak>=T"
    bm.sec_state = "WAITING_BET_1"
    bm.sec_current_stake = 4.0
    bm.sec_target_multiplier = 2.5
    bm.sec_compound_step = 0
    bm.sec_target_rounds = 3
    bm.panels = [object(), object()]
    bm.scraper = types.SimpleNamespace(round_number=100, system_mode="RUNNING")
    bm.engine = types.SimpleNamespace(
        session_active=True,
        active_bet_sequence=False,
        martingale_step=1,
        current_M=8,
        base_M=8,
        current_T=7,
        base_T=7,
        current_streak=7,
        martingale_start_stake=8.0,
        profit=0.0,
        profit_target=50.0,
        stop_loss=-100.0,
        strategy_name="AGM_MARTINGALE",
    )
    bm.capital_risk = types.SimpleNamespace(shadow_mode=False)
    bm.last_capital_risk_decision = _FakeCRA()
    bm.exec_adapter = _FakeExecAdapter()
    bm._last_p1_authorized_stake = None
    bm._last_p2_authorized_stake = None
    bm._sequence_M_contract = 8
    bm._sequence_T_contract = 7
    bm._sequence_contract_round = 100
    for k, v in overrides.items():
        setattr(bm, k, v)
    return bm


class TestIndependentSafetyGates(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ns = _extract_bm_methods()

    def setUp(self) -> None:
        self.ns["_captured"]["status_writes"].clear()
        self.ns["_captured"]["signal_writes"].clear()
        self.ns["_captured"]["errors"].clear()
        self.ns["_captured"]["warnings"].clear()

    def _run_save(self, bm: Any, panels_info: list = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        bm.save_status(panels_info=panels_info)
        unexpected = [e for e in self.ns["_captured"]["errors"] if "Failed to save betting status" in str(e)]
        self.assertEqual(unexpected, [], f"save_status logged unexpected errors: {unexpected}")
        self.assertEqual(len(self.ns["_captured"]["status_writes"]), 1)
        self.assertEqual(len(self.ns["_captured"]["signal_writes"]), 1)
        return self.ns["_captured"]["status_writes"][0][1], self.ns["_captured"]["signal_writes"][0]

    def _assert_freshness_consistent(self, status_data: Dict[str, Any], signal_data: Dict[str, Any]) -> Dict[str, Any]:
        dec = status_data["decision"]
        val = dc.validate_decision_consistency(dec, status_data=status_data, now_ts=time.time())
        self.assertTrue(val["consistent"], f"Decision inconsistent: {val['issues']}")
        return dc.evaluate_dashboard_freshness(
            data_source="live",
            status_age_seconds=0.5,
            signal_age_seconds=0.5,
            signal_stale_flag=False,
            status_stale_flag=False,
            data_integrity={"status": "ok"},
            decision=dec,
            status_data=status_data,
            raw_p1_action=dec["panel1"]["action"],
            raw_p2_action=dec["panel2"]["action"],
            now_ts=time.time(),
        )

    def test_baseline_both_panels_pass_dry_run_and_absent_advisories(self) -> None:
        bm = _make_bm(self.ns, dry_run=True, _last_fusion=None, _last_tail_lock_pub=None)
        status, signal = self._run_save(bm)
        dec = status["decision"]
        self.assertIn("dry_run_virtual_mode", dec["risk_restrictions"])
        self.assertEqual(dec["panel1"]["action"], "BET")
        self.assertEqual(dec["panel1"]["approved_stake"], 8.0)
        self.assertTrue(dec["panel1"]["authorized"])
        self.assertEqual(dec["panel2"]["action"], "BET")
        self.assertEqual(dec["panel2"]["approved_stake"], 4.0)
        self.assertTrue(dec["panel2"]["authorized"])
        self.assertEqual(dec["lifecycle_state"], "DECISION_READY")
        self.assertEqual(status["last_signal"], "BET")
        self.assertEqual(status["last_stake"], 8.0)
        self.assertEqual(signal["action"], "BET")
        fr = self._assert_freshness_consistent(status, signal)
        self.assertTrue(fr["actionable"])
        self.assertTrue(fr["p1_actionable"])
        self.assertTrue(fr["p2_actionable"])

    def test_panel1_disabled_blocks_p1_only(self) -> None:
        bm = _make_bm(self.ns, panel1_enabled=False)
        status, signal = self._run_save(bm)
        dec = status["decision"]
        self.assertIn("panel1_disabled", dec["risk_restrictions"])
        self.assertEqual(dec["panel1"]["action"], "WAIT")
        self.assertEqual(dec["panel1"]["approved_stake"], 0.0)
        self.assertFalse(dec["panel1"]["authorized"])
        self.assertEqual(status["last_signal"], "WAIT")
        self.assertEqual(status["last_stake"], 0.0)
        self.assertEqual(signal["action"], "STANDBY")
        self.assertEqual(dec["panel2"]["action"], "BET")
        self.assertEqual(dec["panel2"]["approved_stake"], 4.0)
        self.assertTrue(dec["panel2"]["authorized"])
        fr = self._assert_freshness_consistent(status, signal)
        self.assertFalse(fr["p1_actionable"])
        self.assertTrue(fr["p2_actionable"])
        self.assertEqual(fr["effective_p1_action"], "WAIT")
        self.assertEqual(fr["effective_p2_action"], "BET")
        # Ack rejected for P1, accepted for P2
        ok1, _, code1 = dc.validate_and_build_ack_record(
            {"decision_id": dec["decision_id"], "target_round": 101, "panel": 1},
            current_decision=dec, freshness=fr,
        )
        ok2, _, code2 = dc.validate_and_build_ack_record(
            {"decision_id": dec["decision_id"], "target_round": 101, "panel": 2},
            current_decision=dec, freshness=fr,
        )
        self.assertFalse(ok1)
        self.assertEqual(code1, 409)
        self.assertTrue(ok2)
        self.assertEqual(code2, 200)

    def test_panel2_disabled_blocks_p2_only(self) -> None:
        bm = _make_bm(self.ns, panel2_enabled=False)
        status, signal = self._run_save(bm)
        dec = status["decision"]
        self.assertIn("panel2_disabled", dec["risk_restrictions"])
        self.assertEqual(dec["panel1"]["action"], "BET")
        self.assertEqual(dec["panel1"]["approved_stake"], 8.0)
        self.assertEqual(dec["panel2"]["action"], "WAIT")
        self.assertEqual(dec["panel2"]["approved_stake"], 0.0)
        self.assertFalse(dec["panel2"]["authorized"])
        fr = self._assert_freshness_consistent(status, signal)
        self.assertTrue(fr["p1_actionable"])
        self.assertFalse(fr["p2_actionable"])
        self.assertEqual(fr["effective_p1_action"], "BET")
        self.assertEqual(fr["effective_p2_action"], "WAIT")

    def test_global_locks_independently_block_both_panels(self) -> None:
        cases = [
            ("settlement_guard_frozen", {"_sg_freeze_new": True, "_sg_enabled": True}),
            ("profit_target_locked", {"is_profit_target_locked": True}),
            ("stop_loss_locked", {"is_stop_loss_locked": True}),
            ("session_inactive", {"engine": types.SimpleNamespace(session_active=False, active_bet_sequence=False, martingale_step=0, martingale_start_stake=0.0, current_M=8, base_M=8, current_T=7, base_T=7, current_streak=0, profit=0.0, profit_target=50.0, stop_loss=-100.0, strategy_name="AGM")}),
            ("tail_lock_active", {"_last_tail_lock_pub": {"active": True, "p_hat": 0.12}}),
            ("system_mode_not_running", {"auto_bet_enabled": True, "scraper": types.SimpleNamespace(round_number=100, system_mode="PAUSED")}),
            ("panels_unavailable", {"auto_bet_enabled": True, "panels": []}),
            ("cra_blocked", {"last_capital_risk_decision": _FakeCRA(action="STOP")}),
            ("cra_blocked", {"last_capital_risk_decision": _FakeCRA(action="FREEZE")}),
            ("cra_blocked", {"last_capital_risk_decision": _FakeCRA(action="BLOCK")}),
            ("cra_blocked", {"last_capital_risk_decision": _FakeCRA(action="DENY")}),
            ("cra_blocked", {"last_capital_risk_decision": _FakeCRA(action="HOLD")}),
            ("cra_zero_max_stake", {"last_capital_risk_decision": _FakeCRA(action="ALLOW", max_stake=0.0)}),
        ]
        for expected_code, kwargs in cases:
            with self.subTest(expected_code=expected_code, kwargs=list(kwargs.keys())):
                self.ns["_captured"]["status_writes"].clear()
                self.ns["_captured"]["signal_writes"].clear()
                self.ns["_captured"]["errors"].clear()
                bm = _make_bm(self.ns, **kwargs)
                status, signal = self._run_save(bm)
                dec = status["decision"]
                self.assertIn(expected_code, dec["risk_restrictions"])
                self.assertEqual(dec["panel1"]["action"], "WAIT")
                self.assertEqual(dec["panel1"]["approved_stake"], 0.0)
                self.assertFalse(dec["panel1"]["authorized"])
                self.assertEqual(dec["panel2"]["action"], "WAIT")
                self.assertEqual(dec["panel2"]["approved_stake"], 0.0)
                self.assertFalse(dec["panel2"]["authorized"])
                self.assertEqual(dec["lifecycle_state"], "WAIT_BLOCKED")
                self.assertEqual(dec["authorization_stage"], "BLOCKED")
                self.assertEqual(status["last_signal"], "WAIT")
                self.assertEqual(status["last_stake"], 0.0)
                self.assertEqual(signal["action"], "STANDBY")
                fr = self._assert_freshness_consistent(status, signal)
                self.assertFalse(fr["actionable"])
                self.assertFalse(fr["p1_actionable"])
                self.assertFalse(fr["p2_actionable"])

    def test_disabled_settlement_guard_and_inactive_tail_lock_do_not_block(self) -> None:
        bm = _make_bm(
            self.ns,
            _sg_enabled=False,
            _sg_freeze_new=True,
            _last_tail_lock_pub={"active": False},
        )
        status, signal = self._run_save(bm)
        dec = status["decision"]
        self.assertEqual(dec["panel1"]["action"], "BET")
        self.assertEqual(dec["panel2"]["action"], "BET")
        fr = self._assert_freshness_consistent(status, signal)
        self.assertTrue(fr["actionable"])

    def test_unknown_order_locks_block_only_affected_panel(self) -> None:
        # P1 flag
        bm1 = _make_bm(self.ns, _p1_unknown_order=True)
        st1, sg1 = self._run_save(bm1)
        self.assertEqual(st1["decision"]["panel1"]["action"], "WAIT")
        self.assertEqual(st1["decision"]["panel2"]["action"], "BET")
        self._assert_freshness_consistent(st1, sg1)

        # P2 flag
        self.ns["_captured"]["status_writes"].clear()
        self.ns["_captured"]["signal_writes"].clear()
        bm2 = _make_bm(self.ns, _p2_unknown_order=True)
        st2, sg2 = self._run_save(bm2)
        self.assertEqual(st2["decision"]["panel1"]["action"], "BET")
        self.assertEqual(st2["decision"]["panel2"]["action"], "WAIT")
        self._assert_freshness_consistent(st2, sg2)

        # exec_adapter.can_prepare("P1") == False
        self.ns["_captured"]["status_writes"].clear()
        self.ns["_captured"]["signal_writes"].clear()
        bm3 = _make_bm(self.ns, exec_adapter=_FakeExecAdapter(p1_ok=False, p2_ok=True))
        st3, sg3 = self._run_save(bm3)
        self.assertIn("p1_unknown_order_lock", st3["decision"]["risk_restrictions"])
        self.assertEqual(st3["decision"]["panel1"]["action"], "WAIT")
        self.assertEqual(st3["decision"]["panel2"]["action"], "BET")
        self._assert_freshness_consistent(st3, sg3)

        # exec_adapter.can_prepare("P2") == False
        self.ns["_captured"]["status_writes"].clear()
        self.ns["_captured"]["signal_writes"].clear()
        bm4 = _make_bm(self.ns, exec_adapter=_FakeExecAdapter(p1_ok=True, p2_ok=False))
        st4, sg4 = self._run_save(bm4)
        self.assertIn("p2_unknown_order_lock", st4["decision"]["risk_restrictions"])
        self.assertEqual(st4["decision"]["panel1"]["action"], "BET")
        self.assertEqual(st4["decision"]["panel2"]["action"], "WAIT")
        self._assert_freshness_consistent(st4, sg4)

    def test_cra_no_new_sequence_and_secondary_denials(self) -> None:
        # New sequence blocked for P1
        bm1 = _make_bm(self.ns, last_capital_risk_decision=_FakeCRA(action="NO_NEW_SEQUENCE"))
        st1, sg1 = self._run_save(bm1)
        self.assertIn("p1_cra_no_new_sequence", st1["decision"]["risk_restrictions"])
        self.assertEqual(st1["decision"]["panel1"]["action"], "WAIT")
        self.assertEqual(st1["decision"]["panel2"]["action"], "BET")
        self._assert_freshness_consistent(st1, sg1)

        # Active sequence allowed to continue under NO_NEW_SEQUENCE
        self.ns["_captured"]["status_writes"].clear()
        self.ns["_captured"]["signal_writes"].clear()
        bm1b = _make_bm(self.ns, last_capital_risk_decision=_FakeCRA(action="NO_NEW_SEQUENCE"))
        bm1b.engine.active_bet_sequence = True
        st1b, _ = self._run_save(bm1b)
        self.assertEqual(st1b["decision"]["panel1"]["action"], "BET")

        # P2 CRA denials
        for bad_cra in (
            _FakeCRA(allow_secondary=False),
            _FakeCRA(risk_level="HIGH"),
            _FakeCRA(risk_level="EXTREME"),
            _FakeCRA(risk_budget_fraction=0.49),
            _FakeCRA(action="WAIT"),
        ):
            with self.subTest(cra=bad_cra.to_dict()):
                self.ns["_captured"]["status_writes"].clear()
                self.ns["_captured"]["signal_writes"].clear()
                bm = _make_bm(self.ns, last_capital_risk_decision=bad_cra)
                st, sg = self._run_save(bm)
                self.assertIn("p2_cra_denied", st["decision"]["risk_restrictions"])
                self.assertEqual(st["decision"]["panel1"]["action"], "BET")
                self.assertEqual(st["decision"]["panel2"]["action"], "WAIT")
                self._assert_freshness_consistent(st, sg)

        # Shadow CRA must NOT falsely block either panel
        self.ns["_captured"]["status_writes"].clear()
        self.ns["_captured"]["signal_writes"].clear()
        bm_sh = _make_bm(
            self.ns,
            capital_risk=types.SimpleNamespace(shadow_mode=True),
            last_capital_risk_decision=_FakeCRA(action="STOP", max_stake=0.0, allow_secondary=False),
        )
        st_sh, _ = self._run_save(bm_sh)
        self.assertEqual(st_sh["decision"]["panel1"]["action"], "BET")
        self.assertEqual(st_sh["decision"]["panel2"]["action"], "BET")

    def test_capital_solvency_floor_and_combined_p1_p2_budget(self) -> None:
        # Below bare_min blocks both
        bm_low = _make_bm(self.ns, current_balance=40.0, bare_min_balance=50.0)
        st_low, _ = self._run_save(bm_low)
        self.assertEqual(st_low["decision"]["panel1"]["action"], "WAIT")
        self.assertEqual(st_low["decision"]["panel2"]["action"], "WAIT")
        self.assertIn("p1_insufficient_capital", st_low["decision"]["risk_restrictions"])
        self.assertIn("p2_insufficient_capital", st_low["decision"]["risk_restrictions"])

        # Combined budget: balance=100, reserve=5 -> headroom 95? Better: bal=15, bare_min=10 -> headroom=10
        # P1=8 fits (10-8=2 >= 0); P2=4 exceeds remaining headroom (2 < 4)!
        self.ns["_captured"]["status_writes"].clear()
        self.ns["_captured"]["signal_writes"].clear()
        bm_comb = _make_bm(self.ns, current_balance=15.0, bare_min_balance=10.0, last_stake=8.0, sec_current_stake=4.0)
        st_comb, sg_comb = self._run_save(bm_comb)
        self.assertEqual(st_comb["decision"]["panel1"]["action"], "BET")
        self.assertEqual(st_comb["decision"]["panel1"]["approved_stake"], 8.0)
        self.assertEqual(st_comb["decision"]["panel2"]["action"], "WAIT")
        self.assertEqual(st_comb["decision"]["panel2"]["approved_stake"], 0.0)
        self.assertIn("p2_insufficient_capital", st_comb["decision"]["risk_restrictions"])
        self._assert_freshness_consistent(st_comb, sg_comb)

        # Below min_stake blocks only affected panel
        self.ns["_captured"]["status_writes"].clear()
        self.ns["_captured"]["signal_writes"].clear()
        bm_min = _make_bm(self.ns, min_stake=5.0, last_stake=8.0, sec_current_stake=4.0)
        st_min, _ = self._run_save(bm_min)
        self.assertEqual(st_min["decision"]["panel1"]["action"], "BET")
        self.assertEqual(st_min["decision"]["panel2"]["action"], "WAIT")
        self.assertIn("p2_below_min_stake", st_min["decision"]["risk_restrictions"])

    def test_approved_stake_matches_exact_post_gate_value_and_floors_down(self) -> None:
        # Raw proposed/cached stakes are 20.9 and 15.9, post-gate authorized stakes are 7.0 and 3.0
        bm = _make_bm(
            self.ns,
            last_stake=20.9,
            sec_current_stake=15.9,
            _last_p1_authorized_stake=7.0,
            _last_p2_authorized_stake=3.0,
        )
        st, sig = self._run_save(bm)
        self.assertEqual(st["decision"]["panel1"]["approved_stake"], 7.0)
        self.assertEqual(st["decision"]["panel1"]["proposed_stake"], 20.9)
        self.assertEqual(st["last_stake"], 7.0)
        self.assertEqual(sig["stake"], 7.0)
        self.assertEqual(st["decision"]["panel2"]["approved_stake"], 3.0)
        self.assertEqual(st["decision"]["panel2"]["proposed_stake"], 15.9)

        # CRA max_stake caps P1 and residual caps P2
        self.ns["_captured"]["status_writes"].clear()
        self.ns["_captured"]["signal_writes"].clear()
        bm_cap = _make_bm(
            self.ns,
            last_stake=10.8,
            sec_current_stake=9.9,
            last_capital_risk_decision=_FakeCRA(max_stake=12.0),
        )
        st_cap, _ = self._run_save(bm_cap)
        self.assertEqual(st_cap["decision"]["panel1"]["approved_stake"], 10.0)
        self.assertEqual(st_cap["decision"]["panel2"]["approved_stake"], 2.0)

        # Post-gate suppression (0.0) overrides stale raw BET/stake
        self.ns["_captured"]["status_writes"].clear()
        self.ns["_captured"]["signal_writes"].clear()
        bm_sup = _make_bm(
            self.ns,
            last_stake=16.0,
            sec_current_stake=8.0,
            _last_p1_authorized_stake=0.0,
            _last_p2_authorized_stake=0.0,
        )
        st_sup, sig_sup = self._run_save(bm_sup)
        self.assertEqual(st_sup["decision"]["panel1"]["action"], "WAIT")
        self.assertEqual(st_sup["decision"]["panel1"]["approved_stake"], 0.0)
        self.assertEqual(st_sup["decision"]["panel2"]["action"], "WAIT")
        self.assertEqual(st_sup["decision"]["panel2"]["approved_stake"], 0.0)
        self.assertEqual(st_sup["last_signal"], "WAIT")
        self.assertEqual(st_sup["last_stake"], 0.0)
        self.assertEqual(sig_sup["action"], "STANDBY")

    def test_simultaneous_multi_gate_combinations(self) -> None:
        bm = _make_bm(
            self.ns,
            _sg_freeze_new=True,
            _last_tail_lock_pub={"active": True},
            _p2_unknown_order=True,
            is_stop_loss_locked=True,
            panel1_enabled=False,
            last_capital_risk_decision=_FakeCRA(action="FREEZE"),
        )
        status, signal = self._run_save(bm)
        dec = status["decision"]
        for code in (
            "settlement_guard_frozen",
            "tail_lock_active",
            "p2_unknown_order_lock",
            "stop_loss_locked",
            "panel1_disabled",
            "cra_blocked",
        ):
            self.assertIn(code, dec["risk_restrictions"])
        self.assertEqual(dec["panel1"]["action"], "WAIT")
        self.assertEqual(dec["panel2"]["action"], "WAIT")
        self.assertEqual(dec["panel1"]["approved_stake"], 0.0)
        self.assertEqual(dec["panel2"]["approved_stake"], 0.0)
        fr = self._assert_freshness_consistent(status, signal)
        self.assertFalse(fr["actionable"])

    def test_decision_contract_refuses_every_blocking_restriction_with_bet(self) -> None:
        now = time.time()
        for code in sorted(dc.ALL_BLOCKING_RESTRICTIONS):
            with self.subTest(restriction=code):
                snap = dc.build_authoritative_decision_snapshot(
                    completed_round_number=50,
                    target_round_number=51,
                    lifecycle_state="DECISION_READY",
                    authorization_stage="FINAL_MANUAL_DIRECTIVE",
                    panel1={"action": "BET", "approved_stake": 10.0, "authorized": True},
                    panel2={"action": "BET", "approved_stake": 5.0, "authorized": True},
                    risk_restrictions=[code, "dry_run_virtual_mode"],
                    now_ts=now,
                )
                if code in dc.GLOBAL_BLOCKING_RESTRICTIONS:
                    self.assertEqual(snap["panel1"]["action"], "WAIT")
                    self.assertEqual(snap["panel2"]["action"], "WAIT")
                    self.assertEqual(snap["panel1"]["approved_stake"], 0.0)
                    self.assertEqual(snap["panel2"]["approved_stake"], 0.0)
                    self.assertEqual(snap["lifecycle_state"], "WAIT_BLOCKED")
                    self.assertEqual(snap["authorization_stage"], "BLOCKED")
                elif code in dc.PANEL1_BLOCKING_RESTRICTIONS:
                    self.assertEqual(snap["panel1"]["action"], "WAIT")
                    self.assertEqual(snap["panel1"]["approved_stake"], 0.0)
                    self.assertEqual(snap["panel2"]["action"], "BET")
                elif code in dc.PANEL2_BLOCKING_RESTRICTIONS:
                    self.assertEqual(snap["panel1"]["action"], "BET")
                    self.assertEqual(snap["panel2"]["action"], "WAIT")
                    self.assertEqual(snap["panel2"]["approved_stake"], 0.0)

        # Tampering risk_restrictions into a forged BET snapshot must fail validate_decision_consistency
        clean = dc.build_authoritative_decision_snapshot(
            completed_round_number=50,
            target_round_number=51,
            lifecycle_state="DECISION_READY",
            panel1={"action": "BET", "approved_stake": 10.0, "authorized": True},
            now_ts=now,
        )
        forged = json.loads(json.dumps(clean))
        forged["risk_restrictions"] = ["stop_loss_locked"]
        forged["integrity_hash"] = dc.compute_decision_integrity_hash(forged)
        res = dc.validate_decision_consistency(forged, now_ts=now + 1.0)
        self.assertFalse(res["consistent"])
        self.assertTrue(any("blocking_restriction_coexists_with_p1_bet" in i for i in res["issues"]))

    def test_pre_execution_publish_never_leaks_bet_in_manual_mode(self) -> None:
        bm_src = (REPO_ROOT / "betting_manager.py").read_text(encoding="utf-8")
        # Ensure the pre-execution publish_signal before balance protection is unconditionally STANDBY / stake=0.0
        marker = "Always publish pre-gate snapshot as EVALUATING_NEXT_ROUND / STANDBY (stake=0.0)"
        self.assertIn(marker, bm_src)
        idx = bm_src.index(marker)
        block = bm_src[idx:idx + 900]
        self.assertIn('action="STANDBY"', block)
        self.assertIn("stake=0.0", block)
        self.assertIn('lifecycle_state="EVALUATING_NEXT_ROUND"', block)


class _ScriptedExecAdapter:
    """Controlled execution adapter mock returning per-panel scripted results or exceptions."""

    def __init__(self, p1_seq: List[Any], p2_seq: List[Any]) -> None:
        self._p1_seq = list(p1_seq)
        self._p2_seq = list(p2_seq)
        self._p1_idx = 0
        self._p2_idx = 0

    def can_prepare(self, panel_id: str) -> Any:
        if panel_id == "P1":
            item = self._p1_seq[min(self._p1_idx, len(self._p1_seq) - 1)]
            self._p1_idx += 1
        else:
            item = self._p2_seq[min(self._p2_idx, len(self._p2_seq) - 1)]
            self._p2_idx += 1
        if isinstance(item, Exception):
            raise item
        return item


class TestAdapterReadinessFailClosed(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ns = _extract_bm_methods()

    def setUp(self) -> None:
        self.ns["_captured"]["status_writes"].clear()
        self.ns["_captured"]["signal_writes"].clear()
        self.ns["_captured"]["errors"].clear()
        self.ns["_captured"]["warnings"].clear()

    def _run_save(self, bm: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        self.ns["_captured"]["status_writes"].clear()
        self.ns["_captured"]["signal_writes"].clear()
        self.ns["_captured"]["errors"].clear()
        self.ns["_captured"]["warnings"].clear()
        bm.save_status()
        unexpected = [e for e in self.ns["_captured"]["errors"] if "Failed to save betting status" in str(e)]
        self.assertEqual(unexpected, [], f"Unexpected save_status errors: {unexpected}")
        self.assertEqual(len(self.ns["_captured"]["status_writes"]), 1)
        self.assertEqual(len(self.ns["_captured"]["signal_writes"]), 1)
        return self.ns["_captured"]["status_writes"][0][1], self.ns["_captured"]["signal_writes"][0]

    def _freshness(self, status: Dict[str, Any]) -> Dict[str, Any]:
        dec = status["decision"]
        val = dc.validate_decision_consistency(dec, status_data=status, now_ts=time.time())
        self.assertTrue(val["consistent"], f"Decision inconsistent: {val['issues']}")
        return dc.evaluate_dashboard_freshness(
            data_source="live",
            status_age_seconds=0.5,
            signal_age_seconds=0.5,
            signal_stale_flag=False,
            status_stale_flag=False,
            data_integrity={"status": "ok"},
            decision=dec,
            status_data=status,
            raw_p1_action=dec["panel1"]["action"],
            raw_p2_action=dec["panel2"]["action"],
            now_ts=time.time(),
        )

    def test_adapter_unavailable_missing_or_without_can_prepare_blocks_both(self) -> None:
        for bad_adapter in (None, types.SimpleNamespace(), types.SimpleNamespace(can_prepare="not_callable")):
            with self.subTest(adapter=repr(bad_adapter)):
                bm = _make_bm(self.ns, exec_adapter=bad_adapter)
                status, signal = self._run_save(bm)
                dec = status["decision"]
                self.assertIn("p1_adapter_unavailable", dec["risk_restrictions"])
                self.assertIn("p2_adapter_unavailable", dec["risk_restrictions"])
                self.assertEqual(dec["panel1"]["action"], "WAIT")
                self.assertEqual(dec["panel1"]["approved_stake"], 0.0)
                self.assertEqual(dec["panel2"]["action"], "WAIT")
                self.assertEqual(dec["panel2"]["approved_stake"], 0.0)
                self.assertEqual(dec["lifecycle_state"], "WAIT_BLOCKED")
                self.assertEqual(status["last_signal"], "WAIT")
                self.assertEqual(status["last_stake"], 0.0)
                self.assertEqual(signal["action"], "STANDBY")
                fr = self._freshness(status)
                self.assertFalse(fr["actionable"])
                self.assertFalse(fr["p1_actionable"])
                self.assertFalse(fr["p2_actionable"])
                self.assertIn("p1_adapter_unavailable", fr["p1_blocking_reasons"])
                self.assertIn("p2_adapter_unavailable", fr["p2_blocking_reasons"])

    def test_p1_exception_blocks_p1_only_while_p2_passes(self) -> None:
        adapter = _ScriptedExecAdapter([RuntimeError("state lock failed")], [(True, "OK")])
        bm = _make_bm(self.ns, exec_adapter=adapter)
        status, signal = self._run_save(bm)
        dec = status["decision"]
        self.assertIn("p1_adapter_check_failed", dec["risk_restrictions"])
        self.assertNotIn("p2_adapter_check_failed", dec["risk_restrictions"])
        self.assertEqual(dec["panel1"]["action"], "WAIT")
        self.assertEqual(dec["panel1"]["approved_stake"], 0.0)
        self.assertFalse(dec["panel1"]["authorized"])
        self.assertEqual(dec["panel2"]["action"], "BET")
        self.assertEqual(dec["panel2"]["approved_stake"], 4.0)
        self.assertTrue(dec["panel2"]["authorized"])
        self.assertEqual(status["last_signal"], "WAIT")
        self.assertEqual(status["last_stake"], 0.0)
        self.assertEqual(signal["action"], "STANDBY")
        self.assertEqual(dec["decision_evidence"]["p1_authority"]["adapter_readiness"]["status"], "EXCEPTION")
        self.assertEqual(dec["decision_evidence"]["p2_authority"]["adapter_readiness"]["status"], "READY")
        fr = self._freshness(status)
        self.assertFalse(fr["p1_actionable"])
        self.assertTrue(fr["p2_actionable"])
        self.assertEqual(fr["effective_p1_action"], "WAIT")
        self.assertEqual(fr["effective_p2_action"], "BET")
        ok1, _, code1 = dc.validate_and_build_ack_record(
            {"decision_id": dec["decision_id"], "target_round": 101, "panel": 1},
            current_decision=dec, freshness=fr,
        )
        ok2, _, code2 = dc.validate_and_build_ack_record(
            {"decision_id": dec["decision_id"], "target_round": 101, "panel": 2},
            current_decision=dec, freshness=fr,
        )
        self.assertFalse(ok1)
        self.assertEqual(code1, 409)
        self.assertTrue(ok2)
        self.assertEqual(code2, 200)

    def test_p2_exception_blocks_p2_only_while_p1_passes(self) -> None:
        adapter = _ScriptedExecAdapter([(True, "OK")], [OSError("disk error")])
        bm = _make_bm(self.ns, exec_adapter=adapter)
        status, signal = self._run_save(bm)
        dec = status["decision"]
        self.assertIn("p2_adapter_check_failed", dec["risk_restrictions"])
        self.assertNotIn("p1_adapter_check_failed", dec["risk_restrictions"])
        self.assertEqual(dec["panel1"]["action"], "BET")
        self.assertEqual(dec["panel1"]["approved_stake"], 8.0)
        self.assertTrue(dec["panel1"]["authorized"])
        self.assertEqual(dec["panel2"]["action"], "WAIT")
        self.assertEqual(dec["panel2"]["approved_stake"], 0.0)
        self.assertFalse(dec["panel2"]["authorized"])
        self.assertEqual(status["last_signal"], "BET")
        self.assertEqual(signal["action"], "BET")
        fr = self._freshness(status)
        self.assertTrue(fr["p1_actionable"])
        self.assertFalse(fr["p2_actionable"])
        self.assertEqual(fr["effective_p1_action"], "BET")
        self.assertEqual(fr["effective_p2_action"], "WAIT")

    def test_both_panels_raising_exceptions_independently_block_both(self) -> None:
        adapter = _ScriptedExecAdapter([ValueError("p1 bad")], [KeyError("p2 bad")])
        bm = _make_bm(self.ns, exec_adapter=adapter)
        status, _ = self._run_save(bm)
        dec = status["decision"]
        self.assertIn("p1_adapter_check_failed", dec["risk_restrictions"])
        self.assertIn("p2_adapter_check_failed", dec["risk_restrictions"])
        self.assertEqual(dec["panel1"]["action"], "WAIT")
        self.assertEqual(dec["panel2"]["action"], "WAIT")
        self.assertEqual(dec["panel1"]["approved_stake"], 0.0)
        self.assertEqual(dec["panel2"]["approved_stake"], 0.0)
        self.assertEqual(dec["lifecycle_state"], "WAIT_BLOCKED")
        fr = self._freshness(status)
        self.assertFalse(fr["actionable"])

    def test_one_panel_exception_other_panel_explicit_denial(self) -> None:
        # P1 raises, P2 explicitly denied (non-UNKNOWN in-flight order)
        adapter = _ScriptedExecAdapter(
            [RuntimeError("p1 boom")],
            [(False, "PANEL_ORDER_IN_FLIGHT(o123:SUBMITTING)")],
        )
        bm = _make_bm(self.ns, exec_adapter=adapter)
        status, _ = self._run_save(bm)
        dec = status["decision"]
        self.assertIn("p1_adapter_check_failed", dec["risk_restrictions"])
        self.assertIn("p2_adapter_not_ready", dec["risk_restrictions"])
        self.assertEqual(dec["decision_evidence"]["p1_authority"]["adapter_readiness"]["status"], "EXCEPTION")
        self.assertEqual(dec["decision_evidence"]["p2_authority"]["adapter_readiness"]["status"], "DENIED")
        self.assertEqual(dec["panel1"]["action"], "WAIT")
        self.assertEqual(dec["panel2"]["action"], "WAIT")
        self.assertEqual(dec["panel1"]["approved_stake"], 0.0)
        self.assertEqual(dec["panel2"]["approved_stake"], 0.0)
        fr = self._freshness(status)
        self.assertFalse(fr["actionable"])
        self.assertIn("p1_adapter_check_failed", fr["p1_blocking_reasons"])
        self.assertIn("p2_adapter_not_ready", fr["p2_blocking_reasons"])

    def test_explicit_denial_with_and_without_unknown_for_both_panels(self) -> None:
        bm_inflight = _make_bm(
            self.ns,
            exec_adapter=_ScriptedExecAdapter(
                [(False, "PANEL_ORDER_IN_FLIGHT(p1_1:ACCEPTED)")],
                [(False, "PANEL_BLOCKED_UNKNOWN_ORDER(p2_9)")],
            ),
        )
        st, _ = self._run_save(bm_inflight)
        dec = st["decision"]
        self.assertIn("p1_adapter_not_ready", dec["risk_restrictions"])
        self.assertIn("p2_unknown_order_lock", dec["risk_restrictions"])
        self.assertEqual(dec["panel1"]["action"], "WAIT")
        self.assertEqual(dec["panel2"]["action"], "WAIT")
        self.assertEqual(dec["panel1"]["approved_stake"], 0.0)
        self.assertEqual(dec["panel2"]["approved_stake"], 0.0)
        self._freshness(st)

    def test_prior_success_never_reused_after_exception(self) -> None:
        adapter = _ScriptedExecAdapter(
            [(True, "OK"), RuntimeError("transient fault")],
            [(True, "OK"), (True, "OK")],
        )
        bm = _make_bm(self.ns, exec_adapter=adapter)
        # Evaluation 1: both pass
        st1, _ = self._run_save(bm)
        self.assertEqual(st1["decision"]["panel1"]["action"], "BET")
        self.assertEqual(st1["decision"]["panel1"]["approved_stake"], 8.0)
        self.assertEqual(st1["decision"]["panel2"]["action"], "BET")
        self.assertEqual(st1["decision"]["panel2"]["approved_stake"], 4.0)
        # Evaluation 2: P1 throws -> MUST immediately fail closed (no stale READY cache!)
        st2, _ = self._run_save(bm)
        self.assertEqual(st2["decision"]["panel1"]["action"], "WAIT")
        self.assertEqual(st2["decision"]["panel1"]["approved_stake"], 0.0)
        self.assertIn("p1_adapter_check_failed", st2["decision"]["risk_restrictions"])
        self.assertEqual(st2["decision"]["panel2"]["action"], "BET")
        self.assertEqual(st2["decision"]["panel2"]["approved_stake"], 4.0)
        self._freshness(st2)

    def test_malformed_non_boolean_responses_fail_closed(self) -> None:
        for bad_resp in (None, True, "OK", 1, (1, "OK"), ("true", "OK"), (True,), (True, "OK", "extra")):
            with self.subTest(bad_resp=repr(bad_resp)):
                bm = _make_bm(
                    self.ns,
                    exec_adapter=_ScriptedExecAdapter([bad_resp], [(True, "OK")]),
                )
                st, _ = self._run_save(bm)
                dec = st["decision"]
                self.assertIn("p1_adapter_check_failed", dec["risk_restrictions"])
                self.assertEqual(dec["decision_evidence"]["p1_authority"]["adapter_readiness"]["status"], "INVALID_RESPONSE")
                self.assertEqual(dec["panel1"]["action"], "WAIT")
                self.assertEqual(dec["panel1"]["approved_stake"], 0.0)
                self.assertEqual(dec["panel2"]["action"], "BET")
                self.assertEqual(dec["panel2"]["approved_stake"], 4.0)
                self._freshness(st)

    def test_exception_and_denial_messages_never_leak_secrets(self) -> None:
        secret_tok = "SECRET_BOT_TOKEN_987654321"
        secret_pw = "db_password=UltraSecret!"
        bm = _make_bm(
            self.ns,
            exec_adapter=_ScriptedExecAdapter(
                [RuntimeError(f"Bearer {secret_tok} {secret_pw}")],
                [(False, f"denied with {secret_tok} {secret_pw}")],
            ),
        )
        st, sig = self._run_save(bm)
        combined_dump = json.dumps({
            "status": st,
            "signal": sig,
            "errors": [str(x) for x in self.ns["_captured"]["errors"]],
            "warnings": [str(x) for x in self.ns["_captured"]["warnings"]],
        })
        self.assertNotIn(secret_tok, combined_dump)
        self.assertNotIn(secret_pw, combined_dump)
        self.assertIn("RuntimeError", combined_dump)

    def test_dashboard_and_contract_reflect_adapter_wait_and_reason(self) -> None:
        bm_src = (REPO_ROOT / "betting_manager.py").read_text(encoding="utf-8")
        # Confirm silent exception swallow is completely gone from _evaluate_panel_authorizations
        start = bm_src.index("def _evaluate_panel_authorizations(")
        end = bm_src.index("def save_status(", start)
        eval_body = bm_src[start:end]
        self.assertNotIn("except Exception:\n                pass", eval_body)
        self.assertIn("ADAPTER_CHECK_FAILED", bm_src)

        f35_src = (REPO_ROOT / "src" / "F35CockpitDashboard.tsx").read_text(encoding="utf-8")
        self.assertIn("BLOCKED (${p1Blocks.join(', ')}) — Panel 1 WAIT enforced.", f35_src)
        self.assertIn("BLOCKED (${p2Blocks.join(', ')}) — Panel 2 WAIT enforced.", f35_src)


if __name__ == "__main__":
    unittest.main()
