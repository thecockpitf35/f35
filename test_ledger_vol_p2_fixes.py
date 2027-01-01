"""Regression tests for Bets Vol parsing, P1 net-cycle vault banking,
active_seq_drawdown recovery floor integrity, and P2 bounded recovery
martingale with clean-win-only 50% compounding.

Designed to run standalone even when optional web deps (flask) are absent.
"""
import ast
import asyncio
import json
import math
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from datetime import datetime, timezone

try:
    import pandas as pd  # type: ignore
except ImportError:
    class _MiniPD:
        @staticmethod
        def to_datetime(val, format=None):
            if format:
                return datetime.strptime(val, format)
            s = str(val).replace("Z", "+00:00")
            return datetime.fromisoformat(s)
        class Timestamp:
            def __init__(self, dt):
                self.dt = dt
                self.tzinfo = getattr(dt, "tzinfo", None)
                self.value = int(dt.timestamp() * 1e9) if isinstance(dt, datetime) else 0
            def tz_convert(self, _tz):
                return self
            def tz_localize(self, _tz):
                return _MiniPD.Timestamp(self.dt.replace(tzinfo=None) if _tz is None else self.dt)
    pd = _MiniPD()

try:
    import numpy as np  # type: ignore
except ImportError:
    class _MiniNP:
        @staticmethod
        def isfinite(x):
            return math.isfinite(float(x))
    np = _MiniNP()

try:
    import feed_reliability  # type: ignore
    _PARSE_JSONL_RECORD = feed_reliability.parse_jsonl_record
except ImportError:
    _PARSE_JSONL_RECORD = None


def _load_method_from_file(path: str, class_name: str, method_name: str, extra_ns: dict):
    src = open(path, "r", encoding="utf-8").read()
    tree = ast.parse(src, filename=path)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == method_name:
                    mod = ast.Module(body=[item], type_ignores=[])
                    ns = dict(extra_ns)
                    exec(compile(mod, path, "exec"), ns)
                    return ns[method_name]
    raise RuntimeError(f"Method {class_name}.{method_name} not found in {path}")


def _load_function_from_file(path: str, func_name: str, extra_ns: dict):
    src = open(path, "r", encoding="utf-8").read()
    tree = ast.parse(src, filename=path)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            mod = ast.Module(body=[node], type_ignores=[])
            ns = dict(extra_ns)
            exec(compile(mod, path, "exec"), ns)
            return ns[func_name]
    raise RuntimeError(f"Function {func_name} not found in {path}")


def _make_bm_stub():
    logger = MagicMock()
    extra = {"logger": logger, "math": math, "asyncio": asyncio}
    bank_to_reserve = _load_method_from_file("betting_manager.py", "BettingManager", "bank_to_reserve", extra)
    credit_p2_generation = _load_method_from_file("betting_manager.py", "BettingManager", "credit_p2_generation", extra)
    on_panel1_profit = _load_method_from_file("betting_manager.py", "BettingManager", "on_panel1_profit", extra)

    bm = SimpleNamespace()
    bm.config = {
        "capital_protection": {"require_net_positive_step_recovery": True},
        "control": {
            "max_recovery_stake": 50.0,
            "sec_loss_cooldown_rounds": 5,
            "sec_profit_retain_fraction": 0.50,
            "p2_compounding": {"fixed_depth": 1, "allow_compound_after_win": True},
            "p2_recovery": {
                "bet1_martingale_enabled": True,
                "bet1_martingale_max_depth": 2,
                "bet1_martingale_max_stake_mult": 4.0,
                "bet1_martingale_cooldown_rounds": 1,
            },
        },
        "bot": {"integer_stakes_only": True},
    }
    bm.dry_run = True
    bm.dry_run_balance = 20000.0
    bm.current_balance = 20000.0
    bm.real_balance = 20000.0
    bm.opening_balance = 20000.0
    bm.reserved_profits_banked = 158.50
    bm.p2_generation_budget = 100.0
    bm.p1_to_vault_fraction = 0.50
    bm.p1_to_p2_fraction = 0.25
    bm.min_stake = 1.0
    bm.max_bet_amount = 5000.0
    bm.panel1_enabled = True
    bm.panel2_enabled = True
    bm.recovery_enabled = True
    bm._pending_recovery_stake = 0.0
    bm.sec_pending_recovery_cap_units = 3.0
    bm.sec_profit_retain_fraction = 0.50
    bm.sec_loss_cooldown_rounds = 5
    bm.p2_fixed_depth = 1
    bm.p2_allow_compound_after_win = True
    bm.p2_bet1_martingale_enabled = True
    bm.p2_bet1_martingale_max_depth = 2
    bm.p2_bet1_martingale_max_stake_mult = 4.0
    bm.p2_bet1_martingale_cooldown_rounds = 1
    bm.sec_state = "IDLE"
    bm.sec_base_stake = 8.0
    bm.sec_current_stake = 8.0
    bm.sec_target_rounds = 1
    bm.sec_compound_step = 0
    bm.sec_bet_round_no = 0
    bm.sec_target_multiplier = 2.0
    bm.sec_configured_multiplier = None
    bm.auto_cashout_configured_sec = False
    bm.sec_cooldown_rounds = 0
    bm.sec_consecutive_hits = 0
    bm.sec_recovery_step = 0
    bm.sec_recovery_cum_loss = 0.0
    bm.sec_recovery_active_on_bet = False
    bm.sec_compounding_postponed = False
    bm._p2_pending_chain_profit = 0.0
    bm._compound_chains_started = 0
    bm._compound_chains_completed = 0
    bm._compound_total_profit = 0.0
    bm.opportunity_engine = None
    bm.profit_cushion = MagicMock()
    bm.engine = SimpleNamespace(
        profit=0.0,
        gross_loss=0.0,
        base_unit=8.0,
        current_T=5,
        current_M=11,
        martingale_step=0,
        active_bet_sequence=False,
        active_seq_drawdown=0.0,
        active_seq_target_profit=3.0,
        active_seq_target_mult=2.0,
        martingale_start_stake=3.0,
        active_seq_actual_start_stake=3.0,
        recent_crashes=[2.5, 1.3, 2.2, 2.4, 3.0],
        pattern_tracker=None,
    )
    bm.get_ledger_balance = lambda: float(bm.dry_run_balance)
    bm.get_wagerable_balance = lambda: max(0.0, float(bm.dry_run_balance) - float(bm.reserved_profits_banked))
    bm._cap_p2_unit = lambda s: float(s)
    bm.bank_to_reserve = lambda amount, source="unspecified": bank_to_reserve(bm, amount, source=source)
    bm.credit_p2_generation = lambda amount, source="panel1": credit_p2_generation(bm, amount, source=source)
    bm.on_panel1_profit = lambda net_profit: on_panel1_profit(bm, net_profit)
    bm.send_telegram_alert = MagicMock(return_value=asyncio.sleep(0))
    return bm


class TestBetsVolParsing(unittest.TestCase):
    def _parse_rec(self, rec):
        line = json.dumps(rec)
        if _PARSE_JSONL_RECORD is not None:
            return _PARSE_JSONL_RECORD(line)
        from typing import Any, Dict, Optional
        fn = _load_function_from_file(
            "feed_reliability.py",
            "parse_jsonl_record",
            {
                "json": json,
                "pd": pd,
                "np": np,
                "math": math,
                "datetime": datetime,
                "timezone": timezone,
                "Any": Any,
                "Dict": Dict,
                "Optional": Optional,
            },
        )
        return fn(line)

    def test_feed_reliability_parses_comma_and_slash_and_raw_fallback(self):
        rec_raw = {
            "round_end_time": "2027-01-01T17:19:00Z",
            "crash_multiplier": 2.51,
            "total_bets_placed": 0,
            "bets_count_raw_last": "1,234/2,000",
            "player_count_final": "450",
        }
        parsed = self._parse_rec(rec_raw)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["total_bets"], 1234.0)
        self.assertTrue(parsed["vol_valid"])
        self.assertEqual(parsed["players"], 450.0)
        self.assertTrue(parsed["players_valid"])

    def test_feed_reliability_flags_missing_vol_invalid(self):
        rec_empty = {
            "round_end_time": "2027-01-01T17:19:00Z",
            "crash_multiplier": 1.77,
            "total_bets_placed": 0,
            "bets_count_raw_last": "",
            "player_count_final": 0,
        }
        parsed = self._parse_rec(rec_empty)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["total_bets"], 0.0)
        self.assertFalse(parsed["vol_valid"])

    def test_chartpro_parse_line_uses_raw_fallback(self):
        parse_line = _load_function_from_file(
            "chartpro995.py", "_parse_line", {"json": json, "pd": pd, "math": math}
        )
        line = json.dumps({
            "round_end_time": "2027-01-01T17:19:00Z",
            "crash_multiplier": 2.51,
            "total_bets_placed": "",
            "bets_count_raw_last": "890/1,500",
            "player_count_final": 310,
        })
        out = parse_line(line)
        self.assertIsNotNone(out)
        self.assertEqual(out["total_bets"], 890.0)
        self.assertEqual(out["players"], 310)

    def test_chartpro_empty_vol_annotation_and_tozero_present(self):
        src = open("chartpro995.py", "r", encoding="utf-8").read()
        self.assertIn("No non-zero Bets Vol captured in this window", src)
        self.assertIn('title_text="Bets Vol", side="right", rangemode="tozero"', src)

    def test_scraper_bets_count_fallback_selectors(self):
        src = open("scraper_rebuilt.py", "r", encoding="utf-8").read()
        self.assertIn("span.bets-count", src)
        self.assertIn('[class*="bets-count"]', src)
        self.assertIn(".all-bets-block .count", src)


class TestVaultAndRecoveryIntegrity(unittest.TestCase):
    def test_round_4580_losing_cycle_win_banks_zero_to_vault(self):
        """Winning 385 after 510 cumulative sequence loss (net -125) must NOT inflate vault."""
        bm = _make_bm_stub()
        prior_seq_dd = 510.0
        actual_settle = 385.0
        payout = actual_settle * 2.0
        net_cycle_pnl = round(payout - (prior_seq_dd + actual_settle), 2)
        self.assertEqual(net_cycle_pnl, -125.0)
        if net_cycle_pnl > 0:
            bm.on_panel1_profit(net_cycle_pnl)
        self.assertEqual(bm.reserved_profits_banked, 158.50)

    def test_net_positive_cycle_win_banks_only_net_surplus(self):
        """Winning 514 after 510 prior loss (net +4) banks only 50% * 4 = +2.00."""
        bm = _make_bm_stub()
        prior_seq_dd = 510.0
        actual_settle = 514.0
        net_cycle_pnl = round(actual_settle * 2.0 - (prior_seq_dd + actual_settle), 2)
        self.assertEqual(net_cycle_pnl, 4.0)
        gen = bm.on_panel1_profit(net_cycle_pnl)
        self.assertEqual(gen["vault"], 2.0)
        self.assertEqual(bm.reserved_profits_banked, 160.50)

    def test_source_guards_no_pre_settlement_drawdown_double_count_and_net_only_vault(self):
        src = open("betting_manager.py", "r", encoding="utf-8").read()
        self.assertNotIn(
            'self.engine.active_seq_drawdown = round(\n                        getattr(self.engine, "active_seq_drawdown", 0.0) + absorbed_rec',
            src,
        )
        self.assertNotIn(
            'self.engine.active_seq_drawdown = round(\n                            getattr(self.engine, "active_seq_drawdown", 0.0) + _committed_inj_f',
            src,
        )
        self.assertIn('expected_step_stake = max(nominal_step_stake, float(_rec["new_stake"]))', src)
        self.assertIn("if _active_net_pos_floor > 0 and stake < _active_net_pos_floor:", src)
        self.assertIn("net_p1 = float(_net_cycle_pnl) if float(_net_cycle_pnl) > 0 else 0.0", src)
        self.assertIn("self.profit_cushion.bank_primary(float(_net_cycle_pnl))", src)


class TestP2RecoveryAndCleanWinCompounding(unittest.TestCase):
    def _settle_p2(self, bm, state, stake, crash_val, round_no=100, target=2.0):
        bm.sec_state = state
        bm.sec_current_stake = stake
        bm.sec_target_multiplier = target
        bm.sec_bet_round_no = round_no
        won_sec = crash_val >= target
        profit_earned = round(stake * (target - 1.0), 2) if won_sec else -round(stake, 2)
        with open("betting_manager.py", "r", encoding="utf-8") as f:
            src = f.read()
        marker = "        # --- Handle Secondary Panel Outcome & Alerts ---\n"
        start = src.index(marker) + len(marker)
        end = src.index('\n        elif self.sec_state == "SKIPPING_ROUND":', start)
        block = src[start:end]
        indented = "\n".join("    " + ln for ln in block.splitlines())
        bm.send_telegram_alert = MagicMock(return_value=None)
        fake_asyncio = SimpleNamespace(create_task=lambda coro: None)
        ns = {"math": math, "asyncio": fake_asyncio, "logger": MagicMock()}
        exec(
            "def _run(self, had_active_sec, won_sec, round_no, target_mult, crash_val, stake_sec, payout_earned, profit_earned):\n"
            + indented,
            ns,
        )
        ns["_run"](
            bm,
            True,
            won_sec,
            round_no,
            target,
            crash_val,
            stake,
            stake * target if won_sec else 0.0,
            profit_earned,
        )

    def test_clean_bet1_win_compounds_50pct_and_holds_vault_until_chain_closes(self):
        bm = _make_bm_stub()
        bm._p2_compound_quality_ok = lambda: (True, "quality_ok")
        start_vault = bm.reserved_profits_banked
        self._settle_p2(bm, "BET_1_PENDING", stake=8.0, crash_val=2.50, round_no=101)
        self.assertEqual(bm.sec_state, "SKIPPING_ROUND")
        self.assertEqual(bm.sec_current_stake, 12.0)
        self.assertEqual(bm._p2_pending_chain_profit, 8.0)
        self.assertEqual(bm.reserved_profits_banked, start_vault)

        # Compound leg loses (-12 vs +8 Bet-1 = -4 net chain loss): vault stays UNCHANGED!
        self._settle_p2(bm, "COMPOUNDING_PENDING", stake=12.0, crash_val=1.30, round_no=103)
        self.assertEqual(bm.reserved_profits_banked, start_vault)
        self.assertEqual(bm._p2_pending_chain_profit, 0.0)
        self.assertEqual(bm._pending_recovery_stake, 4.0)

    def test_clean_bet1_win_then_compound_win_banks_exact_net_chain_profit(self):
        bm = _make_bm_stub()
        bm._p2_compound_quality_ok = lambda: (True, "quality_ok")
        start_vault = bm.reserved_profits_banked
        self._settle_p2(bm, "BET_1_PENDING", stake=8.0, crash_val=2.50, round_no=201)
        self._settle_p2(bm, "COMPOUNDING_PENDING", stake=12.0, crash_val=2.10, round_no=203)
        self.assertEqual(bm.sec_state, "COMPLETED")
        self.assertEqual(bm.reserved_profits_banked, start_vault + 20.0)

    def test_bet1_loss_arms_bounded_martingale_and_recovery_win_postpones_compounding(self):
        bm = _make_bm_stub()
        bm._p2_compound_quality_ok = lambda: (True, "quality_ok")
        start_vault = bm.reserved_profits_banked
        self._settle_p2(bm, "BET_1_PENDING", stake=8.0, crash_val=1.40, round_no=301)
        self.assertEqual(bm.sec_state, "WAITING_BET_1")
        self.assertEqual(bm.sec_recovery_step, 1)
        self.assertEqual(bm.sec_recovery_cum_loss, 8.0)
        self.assertEqual(bm.sec_current_stake, 16.0)
        self.assertTrue(bm.sec_compounding_postponed)
        self.assertEqual(bm.reserved_profits_banked, start_vault)

        # Recovery win on step 1/2: DOES NOT compound, postpones compounding, banks net cycle profit (16 - 8 = 8)
        self._settle_p2(bm, "BET_1_PENDING", stake=16.0, crash_val=2.40, round_no=303)
        self.assertEqual(bm.sec_state, "COMPLETED")
        self.assertEqual(bm.sec_recovery_step, 0)
        self.assertEqual(bm.sec_recovery_cum_loss, 0.0)
        self.assertTrue(bm.sec_compounding_postponed)
        self.assertEqual(bm.reserved_profits_banked, start_vault + 8.0)

    def test_bet1_recovery_depth_exhaustion_queues_to_p1(self):
        bm = _make_bm_stub()
        bm.p2_bet1_martingale_max_depth = 1
        self._settle_p2(bm, "BET_1_PENDING", stake=8.0, crash_val=1.20, round_no=401)
        self.assertEqual(bm.sec_recovery_step, 1)
        self.assertEqual(bm.sec_current_stake, 16.0)
        self._settle_p2(bm, "BET_1_PENDING", stake=16.0, crash_val=1.10, round_no=403)
        self.assertEqual(bm.sec_state, "IDLE")
        self.assertEqual(bm.sec_recovery_step, 0)
        self.assertEqual(bm.sec_recovery_cum_loss, 0.0)
        self.assertEqual(bm._pending_recovery_stake, 24.0)


class TestNoLossLadderAndInjectedDoubling(unittest.TestCase):
    def _run_active_progression(self, bm, sig="BET", stake=4.0, reason="trig"):
        with open("betting_manager.py", "r", encoding="utf-8") as f:
            src = f.read()
        marker = "        # --- Active Martingale Sequence Doubling Progression & Chaos Step Advisor Modulation ---\n"
        start = src.index(marker)
        end = src.index("        elif sig == \"BET\" and not self.engine.active_bet_sequence:", start)
        block = src[start:end]
        import textwrap
        body = textwrap.indent(textwrap.dedent(block), "    ")
        ns = {
            "math": math,
            "logger": MagicMock(),
            "floor_kes_int": lambda x, minimum_kes=1: max(minimum_kes, int(math.floor(float(x)))),
        }
        exec(
            "def _run(self, sig, stake, reason):\n"
            + body
            + "\n    return sig, stake, reason, _active_net_pos_floor\n",
            ns,
        )
        return ns["_run"](bm, sig, stake, reason)

    def test_injected_stake_doubles_onto_next_martingale_step(self):
        """Replay #4573-#4580 style: Step 3 injected to 22 -> Step 4 must be 44 (not 32); Step 4 injected to 60 -> Step 5 must be 120."""
        bm = _make_bm_stub()
        bm.engine.active_bet_sequence = True
        bm.engine.martingale_start_stake = 4.0
        bm.engine.active_seq_actual_start_stake = 4.0
        bm.engine.active_seq_target_profit = 4.0
        bm.engine.active_seq_target_mult = 2.0
        bm.engine.base_unit = 4.0

        # After Step 3 (4 + 8 + 22 = 34 lost, last_stake = 22)
        bm.engine.martingale_step = 3
        bm.engine.active_seq_drawdown = 34.0
        bm.engine.active_seq_last_stake = 22.0
        sig, step4_stake, reason, floor4 = self._run_active_progression(bm)
        self.assertEqual(sig, "BET")
        self.assertEqual(step4_stake, 44.0)
        self.assertGreaterEqual(floor4, 44.0)
        self.assertIn("InjDouble 2x22→44", reason)
        # Winning Step 4 at 2.0x yields net +10.00 KES (88 - 78)
        self.assertEqual(step4_stake * 2.0 - (34.0 + step4_stake), 10.0)

        # Suppose Step 4 got +16 injector (60 placed) and lost -> drawdown 94, last_stake 60
        bm.engine.martingale_step = 4
        bm.engine.active_seq_drawdown = 94.0
        bm.engine.active_seq_last_stake = 60.0
        sig, step5_stake, reason, floor5 = self._run_active_progression(bm)
        self.assertEqual(step5_stake, 120.0)
        self.assertGreaterEqual(floor5, 120.0)
        self.assertGreater(step5_stake * 2.0 - (94.0 + step5_stake), 0.0)

    def test_pure_ladder_doubles_on_seed_stake_without_injection(self):
        bm = _make_bm_stub()
        bm.engine.active_bet_sequence = True
        bm.engine.martingale_start_stake = 8.0
        bm.engine.active_seq_actual_start_stake = 8.0
        bm.engine.active_seq_target_profit = 8.0
        bm.engine.active_seq_target_mult = 2.0
        bm.engine.base_unit = 8.0
        bm.engine.martingale_step = 3
        bm.engine.active_seq_drawdown = 56.0  # 8 + 16 + 32
        bm.engine.active_seq_last_stake = 32.0
        _, step4_stake, reason, _ = self._run_active_progression(bm)
        self.assertEqual(step4_stake, 64.0)
        self.assertNotIn("InjDouble", reason)

    def test_mid_ladder_dampening_disabled_and_size_knob_seed_only(self):
        src = open("betting_manager.py", "r", encoding="utf-8").read()
        self.assertNotIn("ChaosStepAdv", src)
        self.assertNotIn("SOFT_DOUBLE_HALF_STEP", src)
        self.assertIn('if int(getattr(self.engine, "martingale_step", 0) or 0) == 0:', src)
        self.assertIn("self._seq_size_mult = None", src)

        # Verify SizeKnob runs on step 0 and skips step > 0
        marker = "            # Soft size mult (<=1.0): STRICTLY limited to starting seed stake"
        start = src.index(marker)
        end = src.index("            # Enforce net-positive recovery / doubled-ladder floor", start)
        block = src[start:end]
        import textwrap
        body = textwrap.indent(textwrap.dedent(block), "    ")
        ns = {"logger": MagicMock()}
        exec("def _run(self, stake, reason):\n" + body + "\n    return stake, reason\n", ns)

        bm = _make_bm_stub()
        bm._compute_soft_knobs = lambda: {"size_mult": 0.90}
        bm._seq_size_mult = 0.90

        # Step 0 (seed stake): dampening applies and updates seed start stake
        bm.engine.martingale_step = 0
        s0, r0 = ns["_run"](bm, 10.0, "")
        self.assertEqual(s0, 9.0)
        self.assertEqual(bm.engine.martingale_start_stake, 9.0)
        self.assertEqual(bm.engine.active_seq_actual_start_stake, 9.0)
        self.assertIn("SizeKnob 0.90x", r0)

        # Step 3 (mid-ladder): dampening MUST NOT apply
        bm.engine.martingale_step = 3
        bm._seq_size_mult = 0.90
        s3, r3 = ns["_run"](bm, 64.0, "")
        self.assertEqual(s3, 64.0)
        self.assertEqual(r3, "")
        self.assertIsNone(bm._seq_size_mult)

    def test_final_execution_gate_blocks_guaranteed_losing_mid_ladder_bet(self):
        from typing import Tuple
        bm = _make_bm_stub()
        bm.engine.active_bet_sequence = True
        bm.engine.active_seq_drawdown = 510.0
        bm.engine.active_seq_target_mult = 2.0
        bm._operator_halt_active = False
        bm.entry_window_policy = None
        bm._ensure_p0_authorities = lambda: None
        bm._get_authoritative_balance = lambda: 19839.0
        bm._tag_reason = lambda code, msg: f"[{code}] {msg}"
        bm.capital_risk = SimpleNamespace(shadow_mode=False)
        bm.last_capital_risk_decision = None
        released = []

        class _FakeAuth:
            minimum_stake_kes = 1
            total_reserved = 0.0
            def authorize_panel(self, reservation_id, panel_id, proposed_base, **kwargs):
                return SimpleNamespace(
                    approved=True,
                    approved_int=int(proposed_base),
                    reason="ok",
                    binding_limit_name="none",
                    binding_ceiling=proposed_base,
                )
            def release(self, rid):
                released.append(rid)

        bm.capital_auth = _FakeAuth()
        gate_fn = _load_method_from_file(
            "betting_manager.py",
            "BettingManager",
            "_final_execution_gate",
            {"Tuple": Tuple, "logger": MagicMock(), "time": __import__("time")},
        )

        # Exact Round #4580 bug: 193 stake against 510 cumulative loss -> BLOCKED
        sig, st, rsn = gate_fn(bm, "BET", 193.0, panel_id="P1", reservation_id="rid_193", commit_reservation=True)
        self.assertEqual(sig, "WAIT")
        self.assertEqual(st, 0.0)
        self.assertIn("NO_LOSS_LADDER_GUARD", rsn)
        self.assertEqual(released, ["rid_193"])

        # Break-even 510 under require_net_positive_step_recovery=True -> BLOCKED
        sig_be, st_be, rsn_be = gate_fn(bm, "BET", 510.0, panel_id="P1", reservation_id="rid_510", commit_reservation=True)
        self.assertEqual(sig_be, "WAIT")
        self.assertEqual(st_be, 0.0)
        self.assertIn("NO_LOSS_LADDER_GUARD", rsn_be)

        # Net-positive 511 -> APPROVED
        sig_ok, st_ok, rsn_ok = gate_fn(bm, "BET", 511.0, panel_id="P1", reservation_id="rid_511", commit_reservation=True)
        self.assertEqual(sig_ok, "BET")
        self.assertEqual(st_ok, 511.0)
        self.assertIn("FINAL_AUTHORIZED", rsn_ok)

    def test_cra_late_pass_refuses_cap_that_guarantees_loss(self):
        src = open("betting_manager.py", "r", encoding="utf-8").read()
        self.assertIn("NO_LOSS_LADDER_CRA_CAP", src)
        self.assertIn("NO_LOSS_LADDER_GUARD", src)
        self.assertIn("active_seq_last_stake", src)

    def test_status_persistence_saves_and_restores_active_seq_last_stake(self):
        src = open("betting_manager.py", "r", encoding="utf-8").read()
        self.assertIn('"active_seq_last_stake": float(getattr(self.engine, "active_seq_last_stake", 0.0) or 0.0),', src)
        self.assertIn('if "active_seq_last_stake" in strat:', src)

    def test_agm_engine_tracks_and_doubles_active_seq_last_stake(self):
        src = open("chartpro995.py", "r", encoding="utf-8").read()
        self.assertIn("self.active_seq_last_stake = 0.0", src)
        self.assertIn("self.active_seq_last_stake = float(actual_stake)", src)
        self.assertIn("injected_double = round(prev_final * 2.0, 2) if (self.martingale_step > 0 and prev_final > 0.0) else 0.0", src)
        self.assertIn("doubling_stake = max(base_double, injected_double)", src)


if __name__ == "__main__":
    unittest.main()
