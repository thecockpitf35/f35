"""
Regression tests for Configuration Reconciliation and Backtest Fidelity Audit.

Covers:
  1. config_validator.py: T/M solvency matrix across T_range and NRO deltas,
     CFG-TYPE-001, CFG-RANGE-001, CFG-UNIT-002, CFG-DUP-001, CFG-SCALE-001,
     CFG-SIZE-002, effective_runtime vs raw_summary, and unused-key consumer audit.
  2. betting_manager._compute_soft_knobs(): dampen-only lock (<= 1.0) even when
     config carries size_mult_max=1.05 and whale_size_mult=1.04 while allow_upsize=False.
  3. backtest_a4.run_pre_audit(): mixed-timestamp ordering preserves chronology
     instead of pushing all untimestamped rows to the end; round-number resets do
     not silently collapse distinct rounds sharing an integer round_id.
  4. backtest_a4.simulate_segment(): canonical ROUND_DOWN integer stakes via
     stake_policy.finalise_stake_int (no math.ceil inflation).
  5. backtest_a4._run_sequential_walk_forward(): stateful OOS continuity across
     fold boundaries (bankroll, vault, cold streak, depth) vs independent segment
     stress tests.
  6. backtest_a4.run_production_replay(): strict causality (mutating future outcome
     does not alter round-t decision), P1/P2 accounting isolation, rejected orders
     never contribute hypothetical winnings, shadow-only engines stay isolated
     from virtual cash, virtual equity conservation exact and physical ledger untouched.
  7. backtest_harness.BacktestHarness: per-panel metrics and rejected/blocked counts.
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import ast
import backtest_a4
import backtest_governor
from backtest_harness import BacktestHarness, Decision
import config_validator


ROOT = Path(__file__).resolve().parent
REAL_CONFIG_PATH = ROOT / "config_enhanced.yaml"


def _load_real_cfg() -> dict:
    return backtest_a4.load_config_file(REAL_CONFIG_PATH)


class TestConfigValidatorExpanded(unittest.TestCase):
    def test_real_config_valid_with_expected_reconciliation_warnings(self):
        rep = config_validator.validate_config(_load_real_cfg(), source_path=str(REAL_CONFIG_PATH))
        self.assertTrue(rep.valid)
        self.assertEqual(sum(1 for f in rep.findings if f.severity == "ERROR"), 0)
        codes = {f.finding_id for f in rep.findings}
        for cleared in (
            "CFG-TM-003",
            "CFG-TM-006",
            "CFG-SOLV-001",
            "CFG-SOLV-002",
            "CFG-SOLV-003",
            "CFG-UNIT-001",
            "CFG-SCALE-001",
            "CFG-SIZE-002",
            "CFG-CAP-001",
            "CFG-CAP-002",
            "CFG-CHAOS-001",
            "CFG-DD-001",
            "CFG-RES-001",
            "CFG-CTRL-001",
            "CFG-KELLY-001",
        ):
            self.assertNotIn(cleared, codes, f"Expected finding {cleared} to be resolved")
        # Structural solvency/NRO guard warnings stay transparent
        self.assertIn("CFG-TM-004", codes)
        self.assertIn("CFG-TM-005", codes)

        # Raw YAML vs effective runtime view (dampen-only lock aligned to 1.0)
        self.assertEqual(rep.raw_summary["precision_size_mult_max"], 1.0)
        self.assertEqual(rep.effective_runtime["precision_size_mult_max_effective"], 1.0)
        self.assertEqual(rep.effective_runtime["precision_whale_size_mult_effective"], 1.0)
        self.assertTrue(rep.effective_runtime["dry_run"])
        self.assertFalse(rep.effective_runtime["allow_missing_secondary_panel_sim"])

    def test_new_policy_conflict_rules_detected(self):
        cfg = _load_real_cfg()
        cfg["bot"]["auto_scale_stake"] = True
        cfg["capital_protection"]["prioritize_m16_enabled"] = True
        cfg["capital_protection"]["m_target_default"] = 16
        cfg["chaos"]["soft_double_enabled"] = True
        cfg["control"]["drawdown_threshold"] = 0.75
        cfg["control"]["sec_target_max"] = None
        cfg["capital_risk_authority"]["reserve_floor"] = 5.0
        cfg["cold_monitor"]["min_safe_t"] = 2
        cfg["kelly"]["fractional_kelly"] = 0.9
        cfg["strategy"]["base_stake"] = 10.0
        cfg["bot"]["start_bet_amount"] = 10.0  # 10*2047=20,470 > 20,100 triggers SOLV-001 & SOLV-003

        rep = config_validator.validate_config(cfg, source_path="synthetic")
        codes = {f.finding_id for f in rep.findings}
        for expected in (
            "CFG-CAP-001",
            "CFG-CAP-002",
            "CFG-CHAOS-001",
            "CFG-DD-001",
            "CFG-CTRL-001",
            "CFG-RES-001",
            "CFG-TM-006",
            "CFG-KELLY-001",
            "CFG-SOLV-001",
            "CFG-SOLV-003",
        ):
            self.assertIn(expected, codes, f"Expected new finding {expected}")

    def test_tm_matrix_covers_t_range_and_nro_deltas(self):
        rep = config_validator.validate_config(_load_real_cfg(), source_path=str(REAL_CONFIG_PATH))
        matrix = rep.tm_matrix
        self.assertTrue(len(matrix) >= 4)
        t_vals = {row["T"] for row in matrix if row.get("kind") == "range_scan"}
        self.assertEqual(t_vals, {4, 5, 6, 7})
        t5 = next(row for row in matrix if row.get("kind") == "range_scan" and row["T"] == 5)
        self.assertEqual(t5["M_plus1_rule"], 11)
        self.assertEqual(t5["M_header_rule"], 10)
        self.assertTrue(t5["balance_solvent_plus1"])
        self.assertTrue(t5["balance_solvent_header"])
        self.assertEqual(t5["cost_header_kes"], 8184.0)
        self.assertEqual(t5["cost_plus1_kes"], 16376.0)
        nro_rows = [row for row in matrix if str(row.get("kind", "")).startswith("nro_delta")]
        self.assertTrue(len(nro_rows) >= 1)

    def test_type_range_unit_and_duplicate_errors_detected(self):
        cfg = _load_real_cfg()
        cfg["bot"]["dry_run"] = "yes"  # invalid bool type
        cfg["strategy"]["base_stake"] = 25.0  # contradicts start_bet_amount=11.0
        cfg["control"]["p1_to_vault_fraction"] = 1.5  # out of range [0, 1]
        cfg["alerts"]["tail_risk_breaker_misses"] = 6
        cfg["strategy"]["tail_risk_breaker_misses"] = 8  # duplicate key mismatch

        rep = config_validator.validate_config(cfg, source_path="synthetic")
        codes = {f.finding_id for f in rep.findings}
        self.assertFalse(rep.valid)
        self.assertIn("CFG-TYPE-001", codes)
        self.assertIn("CFG-UNIT-002", codes)
        self.assertIn("CFG-RANGE-001", codes)
        self.assertIn("CFG-DUP-001", codes)

    def test_consumer_audit_identifies_unreferenced_keys(self):
        cfg = {"bot": {"start_bet_amount": 11.0}, "phantom_section": {"totally_unused_xyz_999": 42}}
        unused = config_validator.scan_unused_config_keys(cfg, repo_root=str(ROOT))
        self.assertIn("phantom_section.totally_unused_xyz_999", unused)
        self.assertNotIn("bot.start_bet_amount", unused)


class TestDampenOnlyCap(unittest.TestCase):
    def _exec_real_compute_soft_knobs(self, dummy_self):
        src_path = ROOT / "betting_manager.py"
        src = src_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(src_path))
        fn_node = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_compute_soft_knobs":
                fn_node = node
                break
        self.assertIsNotNone(fn_node, "Could not locate _compute_soft_knobs in betting_manager.py")
        mod = ast.Module(body=[fn_node], type_ignores=[])
        ns = {"decision_fusion_packet": None}
        exec(compile(mod, str(src_path), "exec"), ns)
        return ns["_compute_soft_knobs"](dummy_self)

    def test_compute_soft_knobs_enforces_dampen_only_cap(self):
        cfg = _load_real_cfg()
        cfg["precision_intelligence"]["allow_upsize"] = False
        cfg["precision_intelligence"]["max_multiplier"] = 1.0
        cfg["intelligence"]["precision"]["size_mult_max"] = 1.05
        cfg["intelligence"]["precision"]["whale_size_mult"] = 1.04
        cfg["intelligence"]["precision"]["whale_min_count"] = 1
        cfg["intelligence"]["precision"]["whale_soft_enabled"] = True

        class _DummyBot:
            def __init__(self, c):
                self.config = c
                self._whale_count = 5
                self.last_whale_count = 5
                self._last_fusion = {"enabled": True, "shadow_mode": False, "p_hat": 0.95, "action_score": 0.90, "veto": False}
                self.gap_markov = None
                self.intelligence_policy = None
                self.logger = MagicMock()
            def _precision_cfg(self):
                return dict(self.config["intelligence"]["precision"])

        knobs = self._exec_real_compute_soft_knobs(_DummyBot(cfg))
        self.assertLessEqual(float(knobs["size_mult"]), 1.0)

        # Partial allow_upsize (only precision_intelligence=True) must STAY clamped at 1.0
        cfg_partial = copy.deepcopy(cfg)
        cfg_partial["precision_intelligence"]["allow_upsize"] = True
        cfg_partial["precision_intelligence"]["max_multiplier"] = 1.05
        knobs_partial = self._exec_real_compute_soft_knobs(_DummyBot(cfg_partial))
        self.assertLessEqual(float(knobs_partial["size_mult"]), 1.0)

        # Positive control: when ALL THREE allow_upsize=True and max_multiplier=1.05, upsize IS permitted up to cap
        cfg_up = copy.deepcopy(cfg_partial)
        cfg_up["confidence"]["allow_upsize"] = True
        cfg_up["chaos"]["allow_upsize"] = True
        knobs_up = self._exec_real_compute_soft_knobs(_DummyBot(cfg_up))
        self.assertAlmostEqual(float(knobs_up["size_mult"]), 1.04, places=4)


class TestBacktestOrderingAndResets(unittest.TestCase):
    def test_mixed_timestamp_ordering_preserves_anchor_chronology(self):
        base_ts = 1_735_000_000.0
        raw_rows = [
            {"_line_no": 1, "round_number": 102, "round_end_time": base_ts + 20, "crash_multiplier": 1.2},
            {"_line_no": 2, "round_number": 101, "round_end_time": base_ts + 10, "crash_multiplier": 2.4},
            {"_line_no": 3, "round_number": 103, "crash_multiplier": 3.5},  # missing ts BETWEEN 102 & 104
            {"_line_no": 4, "round_number": 105, "round_end_time": base_ts + 50, "crash_multiplier": 1.5},
            {"_line_no": 5, "round_number": 104, "round_end_time": base_ts + 40, "crash_multiplier": 4.1},
        ]
        cfg = backtest_a4.A4Config(dedup_by_round=True)
        cleaned, pre_audit, _, _, _ = backtest_a4.run_pre_audit(raw_rows, cfg)
        ids = [r["_round_id"] for r in cleaned]
        # Block 1 sorted chronologically [101, 102], missing-ts row 103 stays anchored in middle,
        # Block 2 sorted chronologically [104, 105]. NEVER [101, 102, 104, 105, 103]!
        self.assertEqual(ids, [101, 102, 103, 104, 105])
        self.assertEqual(pre_audit["ordering_method"], "anchored_file_order")
        self.assertEqual(pre_audit["negative_dt_after_sort"], 0)
        self.assertTrue(pre_audit["data_quality_report"]["mixed_timestamps_present"])

    def test_round_number_reset_does_not_collapse_distinct_rounds(self):
        base_ts = 1_735_000_000.0
        raw_rows = [
            {"_line_no": 1, "round_number": 10, "round_end_time": base_ts, "crash_multiplier": 1.5},
            {"_line_no": 2, "round_number": 10, "round_end_time": base_ts + 1.0, "crash_multiplier": 1.5},  # true dup
            {"_line_no": 3, "round_number": 11, "round_end_time": base_ts + 20.0, "crash_multiplier": 2.2},
            # Game server reset round counter back to 10 hours later with different multiplier
            {"_line_no": 4, "round_number": 10, "round_end_time": base_ts + 3600.0, "crash_multiplier": 5.8},
        ]
        cfg = backtest_a4.A4Config(dedup_by_round=True)
        cleaned, pre_audit, _, _, continuity = backtest_a4.run_pre_audit(raw_rows, cfg)
        self.assertEqual(len(cleaned), 3)
        self.assertEqual(pre_audit["round_number_duplicates_collapsed"], 1)
        self.assertEqual(pre_audit["ambiguous_round_id_collisions"], 1)
        self.assertEqual(continuity["round_number_resets"], 1)
        self.assertAlmostEqual(cleaned[-1]["_mult"], 5.8)


class TestBacktestStakesWalkForwardAndProductionReplay(unittest.TestCase):
    def test_integer_stakes_use_round_down_not_ceil(self):
        # Non-2x target (1.95x) produces fractional raw stakes where ceil > floor.
        rounds = [{"_mult": 1.1, "_has_real_ts": False, "_ts": None, "_round_id": i + 1} for i in range(6)]
        rounds.append({"_mult": 3.0, "_has_real_ts": False, "_ts": None, "_round_id": 7})
        cfg = backtest_a4.A4Config(
            initial_liquid=1000.0,
            initial_vault=0.0,
            base_unit=11.0,
            entry_cold_trigger=2,
            max_depth=5,
            target_mult=1.95,
            integer_stakes=True,
            max_total_drawdown_pct=0.0,
        )
        stats, _, _, _, _ = backtest_a4.simulate_segment(rounds, cfg, 1000.0, 0.0, continuous_mode=True)
        self.assertTrue(stats["double_entry_conserved"])
        self.assertEqual(stats["max_stake_seen"], float(int(stats["max_stake_seen"])))
        # Ensure max stake didn't exceed floor of raw unit schedule * base_unit
        sched = backtest_a4.compute_unit_schedule(1.95, 5)
        raw_max = 11.0 * max(sched[: stats["max_step_reached"]])
        self.assertLessEqual(stats["max_stake_seen"], raw_max + 1e-9)

    def test_sequential_walk_forward_carries_state_across_folds(self):
        # Cold streak builds at end of fold 1 and MUST carry into fold 2.
        mults = [2.5, 2.5, 2.5, 2.5, 1.1, 1.1, 1.1, 1.1, 1.1, 3.0, 1.2, 2.8]
        rounds = [{"_mult": m, "_has_real_ts": False, "_ts": None, "_round_id": i + 1} for i, m in enumerate(mults)]
        cfg = backtest_a4.A4Config(
            initial_liquid=5000.0,
            initial_vault=0.0,
            base_unit=11.0,
            entry_cold_trigger=3,
            max_depth=6,
            target_mult=2.0,
            walk_forward_folds=2,
            max_total_drawdown_pct=0.0,
        )
        swf = backtest_a4._run_sequential_walk_forward(rounds, cfg, continuous_mode=True, warmup_frac=0.0, n_oos_folds=2)
        f1, f2 = swf["folds"]
        self.assertEqual(f1["evaluation_type"], "sequential_stateful_oos")
        # Fold 2 MUST start with Fold 1's ending equity, not reset to 5000.0
        self.assertAlmostEqual(f2["start_total"], f1["end_total"], places=6)
        self.assertTrue(f1["double_entry_conserved"])
        self.assertTrue(f2["double_entry_conserved"])
        self.assertTrue(f2["carried_in_cycle"] or f2["carried_cold_streak_in"] > 0)

    def test_production_replay_strict_causality_and_isolation(self):
        raw_cfg = _load_real_cfg()
        raw_cfg["strategy"]["T"] = 3
        raw_cfg["strategy"]["M"] = 8
        raw_cfg["strategy"]["base_stake"] = 11.0
        raw_cfg["bot"]["start_bet_amount"] = 11.0
        raw_cfg["bot"]["dry_run_balance"] = 5000.0
        raw_cfg["p2_hunter"]["shadow_mode"] = True

        # Prefix is identical; suffix at round 18 mutates from 1.1 -> 10.0.
        base_mults = [1.1] * 17 + [1.1, 2.5, 3.0]
        alt_mults = [1.1] * 17 + [10.0, 2.5, 3.0]

        def _mk(ms):
            return [{"_mult": m, "_has_real_ts": False, "_ts": None, "_round_id": i + 1} for i, m in enumerate(ms)]

        r_base = backtest_a4.run_production_replay(_mk(base_mults), raw_cfg, continuous_mode=True, max_rounds=17)
        r_alt = backtest_a4.run_production_replay(_mk(alt_mults), raw_cfg, continuous_mode=True, max_rounds=17)
        self.assertEqual(r_base["panel_1"], r_alt["panel_1"])
        self.assertEqual(r_base["net_pnl"], r_alt["net_pnl"])

        # Full replay checks shadow isolation, conservation, and physical untouched ledger
        r_full = backtest_a4.run_production_replay(_mk(alt_mults), raw_cfg, continuous_mode=True)
        self.assertTrue(r_full["available"])
        self.assertTrue(r_full["virtual_capital_conserved"])
        self.assertTrue(r_full["physical_ledger_untouched"])
        self.assertEqual(r_full["panel_2"]["bets_placed"], 0)
        self.assertGreater(r_full["shadow_recommendations"]["p2_shadow_signals"], 0)
        self.assertTrue(r_full["shadow_recommendations"]["isolated_from_virtual_cash"])
        self.assertAlmostEqual(
            r_full["net_pnl"],
            r_full["panel_1"]["net_pnl"] + r_full["panel_2"]["net_pnl"],
            places=2,
        )

    def test_production_replay_rejected_orders_never_win(self):
        raw_cfg = _load_real_cfg()
        raw_cfg["strategy"]["T"] = 2
        raw_cfg["strategy"]["M"] = 8
        raw_cfg["strategy"]["base_stake"] = 500.0
        raw_cfg["bot"]["start_bet_amount"] = 500.0
        raw_cfg["bot"]["dry_run_balance"] = 4.0  # below reserve_floor_kes=5.0 -> guaranteed rejection
        raw_cfg["p2_hunter"]["shadow_mode"] = True

        # 5 cold rounds ensure entry arms even after AuthoritativeTMPolicy reconciles T up to 4
        rounds = [{"_mult": 1.1, "_has_real_ts": False, "_ts": None, "_round_id": i + 1} for i in range(5)]
        rounds += [{"_mult": 50.0, "_has_real_ts": False, "_ts": None, "_round_id": i + 6} for i in range(5)]

        res = backtest_a4.run_production_replay(rounds, raw_cfg, continuous_mode=True)
        self.assertEqual(res["panel_1"]["bets_placed"], 0)
        self.assertGreater(res["panel_1"]["bets_rejected"], 0)
        self.assertEqual(res["panel_1"]["net_pnl"], 0.0)
        self.assertEqual(res["net_pnl"], 0.0)
        self.assertTrue(res["virtual_capital_conserved"])

    def test_write_outputs_includes_provenance_and_production_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            rounds_file = td / "sample.jsonl"
            lines = [
                json.dumps({"round_number": i + 1, "round_end_time": 1_735_000_000 + i * 20, "crash_multiplier": 1.2 if i % 3 != 0 else 2.5})
                for i in range(40)
            ]
            rounds_file.write_text("\n".join(lines), encoding="utf-8")

            raw_cfg = _load_real_cfg()
            cfg = backtest_a4.A4Config.from_dict(raw_cfg)
            rows, load_stats = backtest_a4.load_rounds_with_stats(rounds_file)
            cleaned, pre_audit, sessions, gaps, cont = backtest_a4.run_pre_audit(rows, cfg, load_stats=load_stats)
            res = backtest_a4.run_backtest_a4(
                cleaned,
                cfg,
                pre_audit,
                sessions=sessions,
                time_gaps=gaps,
                continuity=cont,
                mode="both",
                include_dual_panel=False,
                raw_cfg=raw_cfg,
                include_production_replay=True,
                warmup_frac=0.25,
            )
            out_dir = td / "out"
            backtest_a4.write_outputs(res, out_dir)
            payload = json.loads((out_dir / "backtest_a4_report.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["execution_mode"], "DRY_RUN_VIRTUAL")
            self.assertTrue(len(payload["dataset_sha256"]) == 64)
            self.assertIn("data_quality_report", payload)
            self.assertIn("sequential_walk_forward", payload)
            self.assertIn("production_replay", payload)
            self.assertTrue(payload["production_replay"]["virtual_capital_conserved"])

    def test_backtest_harness_tracks_per_panel_and_rejections(self):
        class _DummyStrat:
            name = "dummy"
            def reset(self, bankroll): self._b = float(bankroll)
            def bankroll(self): return self._b
            def decide(self, round_no, history):
                if round_no == 1:
                    return [Decision(panel=1, action="BET", stake=10.0, target=2.0)]
                if round_no == 2:
                    return [Decision(panel=2, action="REJECTED", stake=10.0, target=2.0, reason="TEST")]
                return [Decision(panel=1, action="BLOCKED", stake=10.0, target=2.0, reason="CAP")]
            def settle(self, crash, round_no):
                if round_no == 1:
                    self._b += 10.0
                    return 10.0
                return 0.0

        rep = BacktestHarness([2.5, 1.2, 5.0], starting_bankroll=100.0, config_hash="abc", dataset_sha256="def").run(_DummyStrat())
        self.assertTrue(rep.ledger_reconciled)
        self.assertEqual(rep.rejected_decisions, 1)
        self.assertEqual(rep.capital_blocked_decisions, 1)
        self.assertEqual(rep.panel_metrics[1]["bets_placed"], 1.0)
        self.assertEqual(rep.panel_metrics[1]["turnover"], 10.0)
        self.assertEqual(rep.panel_metrics[2]["rejected"], 1.0)
        self.assertEqual(rep.config_hash, "abc")
        self.assertEqual(rep.dataset_sha256, "def")

    def test_backtest_governor_load_config_reads_yaml_file(self):
        loaded = backtest_governor.load_config(str(REAL_CONFIG_PATH))
        self.assertEqual(loaded["strategy"]["T"], 5)
        self.assertEqual(loaded["strategy"]["base_stake"], 8.0)
        # Legacy zero-arg behavior preserved
        legacy = backtest_governor.load_config()
        self.assertEqual(legacy["strategy"]["T"], 7)


if __name__ == "__main__":
    unittest.main()
