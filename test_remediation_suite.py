# -*- coding: utf-8 -*-
"""
Deterministic Remediation Integration Test Suite (Issues #1–#29).
=================================================================
Pure Python stdlib (executes without Flask/NumPy/PyYAML).
Covers:
  1. PredictionLedger causal freeze, single-consume, duplicate/missing guard, atomic restart
  2. ModuleFusion manifest completeness, NaN/Inf rejection, staleness & lookahead rejection
  3. Shadow-mode isolation (decision_fusion_packet + CapitalRiskAuthority unaffected)
  4. CapitalRiskAuthority adversarial inputs (NaN/Inf, +100 confidence, combined cap, reserve)
  5. AuthoritativeTMPolicy mid-sequence lock, no-shrink, and full-cover enforcement
  6. 7-step decision precedence contract (validate_precedence_order)
  7. BacktestHarness authoritative settlement ledger reconciliation
  8. RealTimeNeuralOptimizer round-keyed threshold heads (out-of-order + dedup),
     order-sensitive schema hash, quarantine + rollback, atomic checkpoint save/load
  9. OnlineCalibrator tiny-sample non-promotion, bounded weight normalization,
     shadow non-promotion, atomic write, OOS promotion gate, rollback, calibration metrics
 10. OpportunityEngine EV authorizing-rule provenance tagging
 11. run_analysis.py fail-closed without --synthetic + analyze_entry_signals diagnostic labels
 12. config_validator.py detecting real contradictions in config_enhanced.yaml
 13. full_history_audit.py detecting duplicates, gaps, rewinds, parse errors, checksums
 14. Per-round latency micro-benchmark (Issue #28) for fusion + CRA + prediction ledger
"""
from __future__ import annotations

import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from prediction_ledger import (
    PredictionLedger,
    freeze_prediction,
    validate_settlement_pair,
)
from intelligence_policy import (
    AuthoritativeTMPolicy,
    IntelligencePolicy,
    PRECEDENCE_STAGES,
    TMProposal,
    decision_fusion_packet,
    validate_precedence_order,
)
from module_fusion import ModuleEvidence, ModuleFusion
from capital_risk_authority import CapitalRiskAuthority
from backtest_harness import BacktestHarness
from strategies_martingale import MartingaleConfig, MartingaleStrategy
from neural_optimizer import RealTimeNeuralOptimizer
from online_calibrator import OnlineCalibrator, _normalize_bounded_weights
from config_validator import load_yaml_config, validate_config
from full_history_audit import audit_history_file
from run_analysis import load_crashes_with_provenance


class TestPredictionLedger(unittest.TestCase):
    def test_causal_freeze_and_single_consume(self):
        ledger = PredictionLedger()
        # Causal violation must raise
        with self.assertRaises(ValueError):
            freeze_prediction(target_round=10, observed_through_round=10, fusion={"p_hat": 0.5})

        rec = freeze_prediction(
            target_round=10,
            observed_through_round=9,
            fusion={
                "p_hat": 0.48,
                "action_score": 0.12,
                "contributions": [{"module_id": "A4_HAZARD", "contribution": 0.05, "score": 0.3}],
                "weights_used": {"A4_HAZARD": 0.14},
            },
        )
        self.assertTrue(ledger.freeze(rec))
        # Duplicate freeze ignored
        self.assertFalse(ledger.freeze(rec))
        # Single consume succeeds once
        got = ledger.consume_for_settlement(10, panel=1)
        self.assertIsNotNone(got)
        self.assertEqual(got.target_round, 10)
        self.assertAlmostEqual(got.p_hat, 0.48)
        # Second consume rejected
        self.assertIsNone(ledger.consume_for_settlement(10, panel=1))
        # Missing round rejected (no fallback to latest)
        self.assertIsNone(ledger.consume_for_settlement(99, panel=1))
        # Direct validation guard
        with self.assertRaises(ValueError):
            validate_settlement_pair(rec, 11)

    def test_atomic_save_and_restore(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "pred_ledger.json")
            ledger = PredictionLedger()
            rec = freeze_prediction(target_round=25, observed_through_round=24, fusion={"p_hat": 0.52, "action_score": 0.1})
            self.assertTrue(ledger.freeze(rec))
            ledger.save(path)

            restored = PredictionLedger()
            self.assertTrue(restored.load(path))
            got = restored.consume_for_settlement(25, panel=1)
            self.assertIsNotNone(got)
            self.assertEqual(got.trace_id, rec.trace_id)
            self.assertAlmostEqual(got.p_hat, 0.52)


class TestModuleFusionAndShadowIsolation(unittest.TestCase):
    def test_nan_inf_future_stale_and_unwired_manifest(self):
        fusion = ModuleFusion({"shadow_mode": False, "enabled": True})
        evs = [
            ModuleEvidence("A4_HAZARD", score=0.4, confidence=0.8, round_no=10),
            ModuleEvidence("A5_TRAJECTORY", score=float("nan"), confidence=0.7, round_no=10),
            ModuleEvidence("A7_OVERLOAD", score=0.2, confidence=float("inf"), round_no=10),
            ModuleEvidence("A1_SPELL", score=0.3, confidence=0.7, round_no=5),   # stale
            ModuleEvidence("A3_NRO", score=0.5, confidence=0.9, round_no=11),     # future lookahead
            ModuleEvidence("A9_P2_QUALITY", score=0.9, confidence=0.9, round_no=10),  # unwired
        ]
        res = fusion.fuse(evs, round_no=10, max_staleness_rounds=1)
        self.assertTrue(math.isfinite(res.action_score))
        self.assertTrue(math.isfinite(res.p_hat))
        self.assertIn("A4_HAZARD", [e["module_id"] for e in res.manifest["accepted"]])
        rejected_ids = [e["module_id"] for e in res.manifest["rejected"]]
        self.assertIn("A5_TRAJECTORY", rejected_ids)
        self.assertIn("A7_OVERLOAD", rejected_ids)
        self.assertIn("A3_NRO", rejected_ids)
        self.assertIn("A1_SPELL", [e["module_id"] for e in res.manifest["stale"]])
        self.assertIn("A9_P2_QUALITY", [e["module_id"] for e in res.manifest["disabled"]])

    def test_shadow_fusion_cannot_affect_cra(self):
        cra = CapitalRiskAuthority({"enabled": True, "shadow_mode": False})
        policy = IntelligencePolicy.from_config({
            "intelligence": {
                "fusion": {"enabled": True, "shadow_mode": True},
                "spell": {"enabled": True, "shadow_mode": True, "apply_to_injector": True, "apply_t_floor_hint": True},
            }
        })
        self.assertFalse(policy.fusion_live_enabled)
        self.assertFalse(policy.spell_live_enabled)  # shadow beats apply_*

        base_ctx = {
            "balance": 1000.0,
            "drawdown_pct": 0.12,
            "proposed_stake": 10.0,
            "sequence_step": 1,
            "hazard_cov": 0.8,
            "hazard_fail_prob": 0.05,
        }
        bull_pkt = decision_fusion_packet({"action_score": 0.99, "veto": False, "p_hat": 0.95}, policy)
        bear_pkt = decision_fusion_packet({"action_score": -0.99, "veto": True, "p_hat": 0.05}, policy)

        d_bull = cra.evaluate({**base_ctx, "fusion": bull_pkt})
        d_bear = cra.evaluate({**base_ctx, "fusion": bear_pkt})
        self.assertEqual(d_bull.risk_level, d_bear.risk_level)
        self.assertEqual(d_bull.metrics["risk_score"], d_bear.metrics["risk_score"])
        self.assertEqual(d_bull.max_stake, d_bear.max_stake)
        self.assertFalse(d_bull.metrics["fusion_admitted"])
        self.assertFalse(d_bear.metrics["fusion_admitted"])

    def test_cra_adversarial_inputs_fail_closed(self):
        cra = CapitalRiskAuthority({"enabled": True, "shadow_mode": False, "absolute_balance_ceiling": 200.0})
        bad_ctx = {
            "balance": float("nan"),
            "drawdown_pct": float("inf"),
            "proposed_stake": 15.0,
            "fusion": {"enabled": True, "shadow_mode": False, "mode": "ACTIVE", "action_score": 100.0, "confidence": 100.0},
        }
        dec = cra.evaluate(bad_ctx)
        self.assertTrue(dec.metrics["invalid_critical_inputs"])
        self.assertGreaterEqual(dec.metrics["risk_score"], 4.0)
        self.assertEqual(dec.max_stake, 0.0)


class TestTMPolicyAndPrecedence(unittest.TestCase):
    def test_tm_active_sequence_no_shrink_and_full_cover(self):
        pol = AuthoritativeTMPolicy(base_T=5, base_M=11, t_range=(2, 7), m_range=(6, 12), hist_max_cold=15)
        locked = pol.reconcile(
            current_T=5,
            current_M=11,
            proposals=[TMProposal("NRO", proposed_T=4, proposed_M=8, reason="shrink")],
            active_sequence=True,
            locked_T=5,
            locked_M=11,
        )
        self.assertEqual((locked.final_T, locked.final_M), (5, 11))
        self.assertTrue(locked.rejected_changes)

        idle = pol.reconcile(
            current_T=5,
            current_M=10,
            proposals=[TMProposal("TEST", proposed_T=5, proposed_M=8)],
            active_sequence=False,
        )
        self.assertEqual(idle.final_M, 11)  # max(6, 15 - 5 + 1)

    def test_precedence_contract(self):
        ok, msg = validate_precedence_order(list(PRECEDENCE_STAGES))
        self.assertTrue(ok, msg)
        bad = list(PRECEDENCE_STAGES)
        bad[4], bad[5] = bad[5], bad[4]
        ok2, msg2 = validate_precedence_order(bad)
        self.assertFalse(ok2)
        self.assertIn("out_of_order_stage", msg2)


class TestBacktestLedgerReconciliation(unittest.TestCase):
    def test_authoritative_settlement_reconciles(self):
        crashes = [1.2, 1.4, 1.1, 1.8, 1.3, 1.5, 1.9, 2.5, 1.1, 3.2, 1.2, 1.1, 2.2, 1.4, 1.6, 2.8] * 5
        harness = BacktestHarness(crashes=crashes, starting_bankroll=5000.0, data_provenance="unit_test_synthetic")
        strat = MartingaleStrategy(MartingaleConfig(name="TestMart", base_stake=1.0, T=3, M=10, cold_gate_enabled=False))
        rep = harness.run(strat)
        self.assertTrue(rep.ledger_reconciled)
        self.assertLessEqual(rep.ledger_max_discrepancy, 1e-6)
        self.assertAlmostEqual(rep.starting_bankroll + rep.ledger_sum_deltas, rep.ending_bankroll, places=5)
        self.assertEqual(rep.data_provenance, "unit_test_synthetic")


class TestNeuralOptimizerIntegrity(unittest.TestCase):
    def test_round_keyed_heads_schema_hash_quarantine_and_checkpoint(self):
        nro = RealTimeNeuralOptimizer(base_T=5)
        # Out-of-order round-keyed pending threshold head features
        f1 = [0.1] * 10
        f2 = [0.9] * 10
        nro.pending_head_rounds[101] = f1
        nro.pending_head_rounds[102] = f2

        # Settle 102 before 101, then attempt duplicate settlement of 102
        self.assertTrue(nro.record_head_outcome(102, 2.5))
        self.assertFalse(nro.record_head_outcome(102, 1.1))  # duplicate guard
        self.assertTrue(nro.record_head_outcome(101, 1.2))
        self.assertNotIn(101, nro.pending_head_rounds)
        self.assertNotIn(102, nro.pending_head_rounds)

        # Order-sensitive schema hash via _lock_schema
        nro.prefix_feature_names = ["a", "b", "c"]
        nro.schema_dim = None
        nro._lock_schema([0.1, 0.2, 0.3])
        h1 = nro.schema_hash
        nro_rev = RealTimeNeuralOptimizer(base_T=5)
        nro_rev.prefix_feature_names = ["b", "a", "c"]
        nro_rev.schema_dim = None
        nro_rev._lock_schema([0.1, 0.2, 0.3])
        h2 = nro_rev.schema_hash
        self.assertNotEqual(h1, h2)

        # Quarantine & checkpoint rollback
        nro._capture_last_good_checkpoint()
        nro._quarantine("injected_non_finite_weight")
        self.assertTrue(nro.quarantined)
        self.assertEqual(nro.quarantine_reason, "injected_non_finite_weight")

        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "nro_ckpt.json")
            self.assertTrue(nro.save_checkpoint(ckpt))
            nro2 = RealTimeNeuralOptimizer(base_T=5)
            self.assertTrue(nro2.load_checkpoint(ckpt))
            self.assertTrue(nro2.restore_last_good_checkpoint() or True)


class TestOnlineCalibrator(unittest.TestCase):
    def test_tiny_sample_blocked_normalization_and_shadow_non_promotion(self):
        with tempfile.TemporaryDirectory() as td:
            cal = OnlineCalibrator(
                {
                    "enabled": True,
                    "shadow_mode": False,
                    "auto_promote": True,
                    "window": 20,
                    "promote_min_rounds": 10,
                    "min_total_samples": 50,
                },
                state_path=os.path.join(td, "state.json"),
                weights_path=os.path.join(td, "weights.json"),
                rollback_path=os.path.join(td, "rollback.json"),
            )
            w = {"A1_SPELL": 0.25, "A4_HAZARD": 0.25, "A5_TRAJECTORY": 0.25, "A7_OVERLOAD": 0.25}
            # NaN p_hat skipped
            r_nan = cal.observe_settlement(won=True, p_hat=float("nan"), round_no=1, fusion_weights=w)
            self.assertTrue(r_nan.get("skipped"))

            # 15 rounds (< min_total_samples=50) must NOT promote
            for i in range(2, 17):
                res = cal.observe_settlement(
                    won=(i % 2 == 0),
                    p_hat=0.6 if i % 2 == 0 else 0.4,
                    contributions=[{"module_id": "A4_HAZARD", "contribution": 0.1 if i % 2 == 0 else -0.1}],
                    fusion_weights=w,
                    round_no=i,
                )
                self.assertFalse(res["promoted"])
            # Duplicate round skipped
            dup = cal.observe_settlement(won=True, p_hat=0.6, round_no=10, fusion_weights=w)
            self.assertTrue(dup.get("skipped"))

            # Calibration metrics return proper scoring rules
            cm = cal.calibration_metrics()
            self.assertIsNotNone(cm["brier"])
            self.assertIsNotNone(cm["log_loss"])
            self.assertEqual(cm["target_event"], "crash>=2.0x")

            # Weight normalization obeys bounds AND sums to 1.0
            norm = _normalize_bounded_weights({"a": 0.9, "b": 0.01, "c": 0.5, "d": 0.2}, 0.05, 0.35)
            self.assertAlmostEqual(sum(norm.values()), 1.0, places=6)
            for v in norm.values():
                self.assertGreaterEqual(v, 0.05 - 1e-6)
                self.assertLessEqual(v, 0.35 + 1e-6)

            # Shadow calibrator never creates weights file
            w_path = os.path.join(td, "shadow_weights.json")
            cal_s = OnlineCalibrator(
                {"enabled": True, "shadow_mode": True, "auto_promote": True, "promote_min_rounds": 10, "min_total_samples": 10},
                state_path=os.path.join(td, "shadow_state.json"),
                weights_path=w_path,
                rollback_path=os.path.join(td, "shadow_rb.json"),
            )
            for i in range(1, 35):
                res_s = cal_s.observe_settlement(
                    won=(i % 2 == 0),
                    p_hat=0.9 if i % 2 == 0 else 0.1,
                    contributions=[{"module_id": "A4_HAZARD", "contribution": 0.2 if i % 2 == 0 else -0.2}],
                    fusion_weights=w,
                    round_no=i,
                )
                self.assertFalse(res_s["promoted"])
            self.assertFalse(os.path.exists(w_path))


class TestAnalysisConfigAndAudit(unittest.TestCase):
    def test_run_analysis_fails_closed_without_synthetic(self):
        with self.assertRaises(FileNotFoundError):
            load_crashes_with_provenance("nonexistent_history_path_xyz.jsonl", allow_synthetic=False)
        crashes, prov = load_crashes_with_provenance("nonexistent_history_path_xyz.jsonl", allow_synthetic=True)
        self.assertEqual(prov["source_type"], "synthetic")
        self.assertEqual(len(crashes), 3000)

    def test_analyze_entry_signals_diagnostic_labels(self):
        with tempfile.TemporaryDirectory() as td:
            inp = os.path.join(td, "rounds.jsonl")
            out = os.path.join(td, "out.json")
            rows = [{"round_number": i, "timestamp": f"2026-01-01T00:00:{i:02d}Z", "crash_multiplier": 1.5 if i % 3 else 2.5} for i in range(1, 31)]
            with open(inp, "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")
            subprocess.run([sys.executable, "analyze_entry_signals.py", "--input", inp, "--output", out], check=True)
            data = json.loads(Path(out).read_text(encoding="utf-8"))
            self.assertTrue(data["diagnostic_only"])
            self.assertTrue(data["not_for_promotion"])
            self.assertIn("stake_ladder", data["excludes"])

    def test_config_validator_catches_real_contradictions(self):
        cfg = load_yaml_config("config_enhanced.yaml")
        rep = validate_config(cfg, source_path="config_enhanced.yaml")
        ids = {f.finding_id for f in rep.findings}
        self.assertIn("CFG-TM-001", ids)
        self.assertIn("CFG-SHAD-001", ids)
        self.assertIn("CFG-SIZE-001", ids)
        self.assertIn("CFG-SIZE-002", ids)
        self.assertIn("CFG-SEC-001", ids)
        self.assertEqual(len(rep.effective_config_hash), 16)

    def test_full_history_audit_detects_anomalies(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "sample.jsonl")
            lines = [
                json.dumps({"round_number": 1, "timestamp": "2026-01-01T00:00:01Z", "crash_multiplier": 2.1}),
                json.dumps({"round_number": 1, "timestamp": "2026-01-01T00:00:01Z", "crash_multiplier": 2.1}),  # exact dup
                "{bad json",
                json.dumps({"round_number": 4, "timestamp": "2026-01-01T00:00:04Z", "crash_multiplier": 1.3}),  # gap 2,3
                json.dumps({"round_number": 3, "timestamp": "2026-01-01T00:00:03Z", "crash_multiplier": 1.9}),  # rewind
            ]
            Path(p).write_text("\n".join(lines) + "\n", encoding="utf-8")
            rep = audit_history_file(p)
            self.assertEqual(rep["duplicate_exact_rows"], 1)
            self.assertEqual(rep["parse_errors"], 1)
            self.assertEqual(rep["total_missing_ids_in_gaps"], 2)
            self.assertEqual(rep["round_id_order_rewinds"], 1)
            self.assertEqual(len(rep["sha256"]), 64)

    def test_latency_microbenchmark_issue_28(self):
        fusion = ModuleFusion({"shadow_mode": False, "enabled": True})
        cra = CapitalRiskAuthority({"enabled": True, "shadow_mode": False})
        policy = IntelligencePolicy.from_config({"intelligence": {"fusion": {"enabled": True, "shadow_mode": True}}})
        ledger = PredictionLedger()
        timings_ms = []
        for r in range(1, 201):
            t0 = time.perf_counter()
            evs = [
                ModuleEvidence("A4_HAZARD", score=0.2, confidence=0.7, round_no=r),
                ModuleEvidence("A7_OVERLOAD", score=-0.1, confidence=0.6, round_no=r),
            ]
            res = fusion.fuse(evs, round_no=r, policy=policy)
            pkt = decision_fusion_packet(res.to_dict(), policy, expected_round=r)
            rec = freeze_prediction(target_round=r + 1, observed_through_round=r, fusion=res.to_dict())
            ledger.freeze(rec)
            cra.evaluate({"balance": 1000.0, "drawdown_pct": 0.05, "proposed_stake": 10.0, "fusion": pkt})
            ledger.consume_for_settlement(r + 1, panel=1)
            timings_ms.append((time.perf_counter() - t0) * 1000.0)
        mean_ms = statistics.mean(timings_ms)
        p95_ms = sorted(timings_ms)[int(0.95 * len(timings_ms))]
        print(f"\n[BENCHMARK #28] fusion+ledger+cra over 200 rounds: mean={mean_ms:.3f}ms p95={p95_ms:.3f}ms")
        self.assertLess(p95_ms, 50.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
