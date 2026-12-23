# -*- coding: utf-8 -*-
"""
Deterministic Remediation Regression Suite (Issues #1-#29 & issues2.txt Matrix).
================================================================================
Pure Python stdlib (executes without Flask/NumPy/PyYAML).
Zero vacuous assertions (no unconditional boolean fallback, no skipped checks).

Required 15-case regression matrix + supporting contract tests:
  1. Future evidence (observed >= target_sequence & future observed_through_round)
  2. Missing watermark (require_fresh_metadata=True & fusion_missing_round_metadata)
  3. Reused provider round IDs (100, 101, 1, 2 with distinct event_ids — zero collisions)
  4. Duplicate settlement (exact identical retry idempotent)
  5. Conflicting settlement (different outcome raises ValueError + mismatch record)
  6. No-bet calibration (consume_for_scoring evaluates HOLD/no-bet rounds independently)
  7. Restart recovery (freeze -> save -> fresh PredictionLedger().load -> settle matches)
  8. Corrupt checkpoint / bad checksum / schema-hash mismatch / head-name mismatch rejected
     without partial state mutation + real restore_last_good_checkpoint() verification
  9. Shadow isolation (inverted shadow fusion leaves CRA & packet unchanged + startup_gate)
 10. Config contradiction (startup_gate(..., block_on_errors=True) raises RuntimeError)
 11. Synthetic provenance (run_analysis.py fails closed without --synthetic)
 12. Conflicting history (run_analysis.py separates exact duplicates vs conflicting round IDs)
 13. Replay causality (mutating future crash does not alter earlier BacktestHarness decisions)
 14. Promotion gate (DIAGNOSTIC/VALIDATION & incomplete FINAL_OOS blocked; full FINAL_OOS passes)
 15. Performance (200-round fusion + ledger + CRA latency & tracemalloc peak memory)
Plus: uncalibrated p_hat rejection, AuthoritativeTMPolicy, precedence contract,
OnlineCalibrator safeguards, analyze_entry_signals diagnostic labels, full_history_audit.
"""
from __future__ import annotations

import copy
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest
from pathlib import Path

from backtest_harness import BacktestHarness
from capital_risk_authority import CapitalRiskAuthority
from config_validator import load_yaml_config, validate_config
from full_history_audit import audit_history_file
from intelligence_policy import (
    AuthoritativeTMPolicy,
    EvaluationMode,
    EvaluationReport,
    IntelligencePolicy,
    PRECEDENCE_STAGES,
    TMProposal,
    decision_fusion_packet,
    live_execution_gate,
    promotion_eligible,
    startup_gate,
    validate_evidence,
    validate_precedence_order,
)
from module_fusion import ModuleEvidence, ModuleFusion
from neural_optimizer import (
    DEFAULT_OUTPUT_HEAD_NAMES,
    MLPNetwork,
    RealTimeNeuralOptimizer,
    build_feature_manifest,
    canonical_schema_hash,
)
from online_calibrator import OnlineCalibrator, _normalize_bounded_weights
from prediction_ledger import (
    PredictionKey,
    PredictionLedger,
    RoundContext,
    freeze_prediction,
    validate_settlement_pair,
)
from run_analysis import ADJUDICATION_RULES, load_crashes_with_provenance, write_quarantine_artifact
from strategies_martingale import MartingaleConfig, MartingaleStrategy


class TestTemporalIdentityAndLedger(unittest.TestCase):
    def test_01_future_evidence_rejected_everywhere(self):
        ok, reason = validate_evidence(
            {"observed_through_sequence": 10},
            target_sequence=10,
            max_age=1,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "future_or_target_round_evidence")

        ok_fut, reason_fut = validate_evidence(
            {"observed_through_sequence": 12},
            target_sequence=10,
            max_age=1,
        )
        self.assertFalse(ok_fut)
        self.assertEqual(reason_fut, "future_or_target_round_evidence")

        # Causal violation in freeze_prediction
        with self.assertRaises(ValueError):
            freeze_prediction(target_round=10, observed_through_round=10, fusion={"p_hat": 0.5})
        with self.assertRaises(ValueError):
            freeze_prediction(
                target_round=10,
                observed_through_round=9,
                round_context=RoundContext(event_id="e1", sequence=5, provider_round_id="10", observed_through_sequence=5),
                fusion={"p_hat": 0.5},
            )

        # Future-dated packet rejected BEFORE staleness math in decision_fusion_packet
        active_pol = IntelligencePolicy.from_config({"intelligence": {"fusion": {"enabled": True, "shadow_mode": False}}})
        fut_pkt = decision_fusion_packet(
            {"observed_through_round": 11, "action_score": 0.8, "p_hat": 0.7},
            active_pol,
            expected_round=10,
            max_staleness_rounds=1,
        )
        self.assertFalse(fut_pkt["enabled"])
        self.assertIn("fusion_future_round", fut_pkt["reason"])

        tgt_pkt = decision_fusion_packet(
            {"observed_through_round": 10, "action_score": 0.8, "p_hat": 0.7},
            active_pol,
            expected_round=9,
            target_round=10,
        )
        self.assertFalse(tgt_pkt["enabled"])
        self.assertIn("fusion_target_or_future_round", tgt_pkt["reason"])

    def test_02_missing_watermark_rejected(self):
        ok, reason = validate_evidence({}, target_sequence=10, max_age=1)
        self.assertFalse(ok)
        self.assertEqual(reason, "missing_observation_watermark")

        active_pol = IntelligencePolicy.from_config({"intelligence": {"fusion": {"enabled": True, "shadow_mode": False}}})
        miss_pkt = decision_fusion_packet(
            {"action_score": 0.5, "p_hat": 0.6},
            active_pol,
            expected_round=10,
        )
        self.assertFalse(miss_pkt["enabled"])
        self.assertEqual(miss_pkt["reason"], "fusion_missing_round_metadata")

        # Producer watermarks dropped -> rejected when require_fresh_metadata=True
        fusion = ModuleFusion({"shadow_mode": False, "enabled": True})
        evs = [
            fusion.evidence_from_spell({"score": 0.4, "confidence": 0.8}),
            fusion.evidence_from_hazard({"fail_prob": 0.1, "confidence": 0.8}),
            fusion.evidence_from_nro({"t_adj": 1, "confidence": 0.7}),
            ModuleEvidence("A7_OVERLOAD", score=0.2, confidence=0.7, round_no=10),
        ]
        res = fusion.fuse(evs, round_no=10, require_fresh_metadata=True)
        accepted_ids = [e["module_id"] for e in res.manifest["accepted"]]
        rejected_map = {e["module_id"]: e["reason"] for e in res.manifest["rejected"]}
        self.assertEqual(accepted_ids, ["A7_OVERLOAD"])
        self.assertEqual(rejected_map["A1_SPELL"], "missing_observation_watermark")
        self.assertEqual(rejected_map["A4_HAZARD"], "missing_observation_watermark")
        self.assertEqual(rejected_map["A3_NRO"], "missing_observation_watermark")

        # Real watermarks preserved through helpers
        ev_sp = fusion.evidence_from_spell({"score": 0.3, "confidence": 0.7, "round_no": 10})
        self.assertEqual(ev_sp.round_no, 10)
        ev_hz = fusion.evidence_from_hazard({"fail_prob": 0.2, "confidence": 0.7, "observed_through_round": 9})
        self.assertEqual(ev_hz.round_no, 9)

    def test_03_reused_provider_round_ids_no_collision(self):
        ledger = PredictionLedger()
        # Provider resets round numbers: 100, 101, 1, 2, then 1, 2 again
        seq_map = [
            (1, "100", 100, 0.41),
            (2, "101", 101, 0.42),
            (3, "1", 1, 0.51),
            (4, "2", 2, 0.52),
            (5, "1", 1, 0.61),  # reused provider ID '1'
            (6, "2", 2, 0.62),  # reused provider ID '2'
        ]
        for seq, prid, tgt, phat in seq_map:
            ctx = RoundContext(event_id=f"ev-{seq}|pr-{prid}", sequence=seq, provider_round_id=prid, observed_through_sequence=seq - 1)
            rec = freeze_prediction(
                target_round=tgt,
                observed_through_round=tgt - 1,
                round_context=ctx,
                fusion={"p_hat": phat, "action_score": 0.1},
            )
            self.assertTrue(ledger.freeze_once(rec))

        self.assertEqual(len(ledger.pending), 6)
        # Ambiguous lookup without event_id must refuse to guess
        self.assertIsNone(ledger.peek(1, panel=1))
        # Exact event_id lookup retrieves each distinct record accurately
        r_first = ledger.get(PredictionKey(1, "ev-3|pr-1"))
        r_second = ledger.get(PredictionKey(1, "ev-5|pr-1"))
        self.assertIsNotNone(r_first)
        self.assertIsNotNone(r_second)
        self.assertAlmostEqual(r_first.p_hat, 0.51)
        self.assertAlmostEqual(r_second.p_hat, 0.61)

    def test_04_duplicate_settlement_idempotent(self):
        ledger = PredictionLedger()
        ctx = RoundContext(event_id="ev-10", sequence=10, provider_round_id="100", observed_through_sequence=9)
        rec = freeze_prediction(target_round=100, observed_through_round=99, round_context=ctx, fusion={"p_hat": 0.48})
        self.assertTrue(ledger.freeze_once(rec))
        # Exact same freeze_once retry is idempotent (False)
        self.assertFalse(ledger.freeze_once(rec))
        # Conflicting freeze_once payload raises ValueError
        rec_conflict = freeze_prediction(target_round=100, observed_through_round=99, round_context=ctx, fusion={"p_hat": 0.77})
        with self.assertRaises(ValueError):
            ledger.freeze_once(rec_conflict)

        outcome = {"target_round": 100, "sequence": 10, "won": True, "crash": 2.4}
        key = PredictionKey(1, "ev-10")
        s1 = ledger.consume_and_settle_atomically(key, outcome)
        self.assertEqual(s1["status"], "settled")
        s2 = ledger.consume_and_settle_atomically(key, outcome)
        self.assertEqual(s2["status"], "duplicate_idempotent")
        with self.assertRaises(LookupError):
            ledger.consume_and_settle_atomically(PredictionKey(1, "missing"), outcome)

    def test_05_conflicting_settlement_raises_and_logs(self):
        ledger = PredictionLedger()
        ctx = RoundContext(event_id="ev-20", sequence=20, provider_round_id="200", observed_through_sequence=19)
        rec = freeze_prediction(target_round=200, observed_through_round=199, round_context=ctx, fusion={"p_hat": 0.55})
        ledger.freeze_once(rec)
        key = PredictionKey(1, "ev-20")
        ledger.consume_and_settle_atomically(key, {"target_round": 200, "sequence": 20, "won": True, "crash": 2.1})
        with self.assertRaises(ValueError):
            ledger.consume_and_settle_atomically(key, {"target_round": 200, "sequence": 20, "won": False, "crash": 1.1})
        self.assertTrue(any(m["kind"] == "conflicting_settlement_outcome" for m in ledger.mismatches))

        # Direct pair validator still catches round mismatch
        with self.assertRaises(ValueError):
            validate_settlement_pair(rec, 201, event_id="ev-20", sequence=20)

    def test_06_no_bet_calibration_decoupled_from_wager(self):
        ledger = PredictionLedger()
        with tempfile.TemporaryDirectory() as td:
            cal = OnlineCalibrator(
                {"enabled": True, "shadow_mode": False, "auto_promote": False, "min_total_samples": 10},
                state_path=os.path.join(td, "state.json"),
                weights_path=os.path.join(td, "weights.json"),
                rollback_path=os.path.join(td, "rb.json"),
            )
            w = {"A4_HAZARD": 0.5, "A7_OVERLOAD": 0.5}
            for i in range(1, 6):
                ctx = RoundContext(event_id=f"ev-{i}", sequence=i, provider_round_id=str(i), observed_through_sequence=i - 1)
                action = "HOLD" if i <= 3 else "BET_P1"
                rec = freeze_prediction(
                    target_round=i,
                    observed_through_round=i - 1,
                    round_context=ctx,
                    fusion={
                        "p_hat": 0.55 if i % 2 else 0.45,
                        "action_score": 0.1,
                        "contributions": [{"module_id": "A4_HAZARD", "contribution": 0.05}],
                        "weights_used": w,
                    },
                    action_taken=action,
                )
                ledger.freeze_once(rec)
                # Score ALL rounds including HOLD/no-bet rounds
                scored = ledger.consume_for_scoring(
                    i, event_id=ctx.event_id, sequence=i, outcome={"crash": 2.3 if i % 2 else 1.2}
                )
                self.assertIsNotNone(scored)
                cal.observe_settlement(
                    won=(i % 2 == 1),
                    p_hat=scored.p_hat,
                    contributions=scored.contributions_as_dicts(),
                    fusion_weights=dict(scored.weights),
                    round_no=i,
                )
                # Wager settlement runs ONLY for actual bet rounds (4, 5)
                if action == "BET_P1":
                    settled = ledger.consume_for_settlement(
                        i, event_id=ctx.event_id, sequence=i, outcome={"crash": 2.3 if i % 2 else 1.2, "bet": True}
                    )
                    self.assertIsNotNone(settled)

            self.assertEqual(len(ledger.scored_keys), 5)
            self.assertEqual(len(ledger.settled_keys), 2)
            # Duplicate scoring on HOLD round returns None
            self.assertIsNone(
                ledger.consume_for_scoring(1, event_id="ev-1", sequence=1, outcome={"crash": 2.3})
            )
            # Conflicting scoring outcome raises ValueError
            with self.assertRaises(ValueError):
                ledger.consume_for_scoring(1, event_id="ev-1", sequence=1, outcome={"crash": 1.05})
            cm = cal.calibration_metrics()
            self.assertEqual(cm["n"], 5)

    def test_07_restart_recovery_matches_uninterrupted(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "pred_ledger.json")
            unint = PredictionLedger()
            saved = PredictionLedger()
            for seq, tgt in [(1, 100), (2, 101)]:
                ctx = RoundContext(event_id=f"ev-{seq}|t-{tgt}", sequence=seq, provider_round_id=str(tgt), observed_through_sequence=seq - 1)
                rec = freeze_prediction(target_round=tgt, observed_through_round=tgt - 1, round_context=ctx, fusion={"p_hat": 0.4 + seq * 0.05})
                unint.freeze_once(rec)
                saved.freeze_once(rec)
            # Settle first before restart
            o1 = {"target_round": 100, "sequence": 1, "won": False, "crash": 1.3}
            unint.consume_and_settle_atomically(PredictionKey(1, "ev-1|t-100"), o1)
            saved.consume_and_settle_atomically(PredictionKey(1, "ev-1|t-100"), o1)
            saved.save(path)

            # Corrupt copy must be rejected by checksum check
            bad_path = os.path.join(td, "bad_ledger.json")
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            raw["watermark"]["sequence"] = 999
            Path(bad_path).write_text(json.dumps(raw), encoding="utf-8")
            bad_ledger = PredictionLedger()
            self.assertFalse(bad_ledger.load(bad_path))
            self.assertTrue(any(m["kind"] == "ledger_checksum_mismatch" for m in bad_ledger.mismatches))

            # Clean restart recovers exact pending state and watermark
            restarted = PredictionLedger()
            self.assertTrue(restarted.load(path))
            self.assertEqual(restarted.watermark_sequence, 2)
            self.assertEqual(restarted.watermark_event_id, "ev-2|t-101")
            # Duplicate retry of already-settled event 1 remains idempotent after restart
            self.assertEqual(
                restarted.consume_and_settle_atomically(PredictionKey(1, "ev-1|t-100"), o1)["status"],
                "duplicate_idempotent",
            )
            # Conflicting retry after restart raises ValueError
            with self.assertRaises(ValueError):
                restarted.consume_and_settle_atomically(
                    PredictionKey(1, "ev-1|t-100"),
                    {"target_round": 100, "sequence": 1, "won": True, "crash": 3.0},
                )
            # Event 2 settles identically to uninterrupted ledger
            o2 = {"target_round": 101, "sequence": 2, "won": True, "crash": 2.6}
            r_u = unint.consume_and_settle_atomically(PredictionKey(1, "ev-2|t-101"), o2)
            r_r = restarted.consume_and_settle_atomically(PredictionKey(1, "ev-2|t-101"), o2)
            self.assertEqual(r_u["status"], r_r["status"])
            self.assertEqual(r_u["outcome_fingerprint"], r_r["outcome_fingerprint"])
            self.assertAlmostEqual(r_u["prediction"].p_hat, r_r["prediction"].p_hat)


class TestFusionShadowAuthorityAndConfig(unittest.TestCase):
    def test_nan_inf_future_stale_and_unwired_manifest(self):
        fusion = ModuleFusion({"shadow_mode": False, "enabled": True})
        evs = [
            ModuleEvidence("A4_HAZARD", score=0.4, confidence=0.8, round_no=10),
            ModuleEvidence("A5_TRAJECTORY", score=float("nan"), confidence=0.7, round_no=10),
            ModuleEvidence("A7_OVERLOAD", score=0.2, confidence=float("inf"), round_no=10),
            ModuleEvidence("A1_SPELL", score=0.3, confidence=0.7, round_no=5),   # stale
            ModuleEvidence("A3_NRO", score=0.5, confidence=0.9, round_no=11),     # future
            ModuleEvidence("A9_P2_QUALITY", score=0.9, confidence=0.9, round_no=10),  # unwired
        ]
        res = fusion.fuse(evs, round_no=10, max_staleness_rounds=1)
        self.assertTrue(math.isfinite(res.action_score))
        self.assertTrue(math.isfinite(res.p_hat))
        self.assertEqual(res.probability_semantics, "uncalibrated_sigmoid_heuristic")
        self.assertIn("A4_HAZARD", [e["module_id"] for e in res.manifest["accepted"]])
        rejected_ids = [e["module_id"] for e in res.manifest["rejected"]]
        self.assertIn("A5_TRAJECTORY", rejected_ids)
        self.assertIn("A7_OVERLOAD", rejected_ids)
        self.assertIn("A3_NRO", rejected_ids)
        self.assertIn("A1_SPELL", [e["module_id"] for e in res.manifest["stale"]])
        self.assertIn("A9_P2_QUALITY", [e["module_id"] for e in res.manifest["disabled"]])

    def test_uncalibrated_p_hat_rejected_when_required(self):
        active_pol = IntelligencePolicy.from_config({"intelligence": {"fusion": {"enabled": True, "shadow_mode": False}}})
        pkt = decision_fusion_packet(
            {"observed_through_round": 9, "action_score": 0.4, "p_hat": 0.62, "probability_semantics": "uncalibrated_sigmoid_heuristic"},
            active_pol,
            expected_round=9,
            target_round=10,
            require_calibrated_probability=True,
        )
        self.assertFalse(pkt["enabled"])
        self.assertEqual(pkt["reason"], "not_a_calibrated_probability")

    def test_09_shadow_fusion_cannot_affect_cra_and_startup_gate(self):
        cra = CapitalRiskAuthority({"enabled": True, "shadow_mode": False})
        policy = IntelligencePolicy.from_config({
            "intelligence": {
                "fusion": {"enabled": True, "shadow_mode": True},
                "spell": {"enabled": True, "shadow_mode": True, "apply_to_injector": True, "apply_t_floor_hint": True},
            }
        })
        self.assertFalse(policy.fusion_live_enabled)
        self.assertFalse(policy.spell_live_enabled)

        base_ctx = {
            "balance": 1000.0,
            "drawdown_pct": 0.12,
            "proposed_stake": 10.0,
            "sequence_step": 1,
            "hazard_cov": 0.8,
            "hazard_fail_prob": 0.05,
        }
        bull_pkt = decision_fusion_packet({"observed_through_round": 9, "action_score": 0.99, "veto": False, "p_hat": 0.95}, policy, expected_round=9)
        bear_pkt = decision_fusion_packet({"observed_through_round": 9, "action_score": -0.99, "veto": True, "p_hat": 0.05}, policy, expected_round=9)
        d_bull = cra.evaluate({**base_ctx, "fusion": bull_pkt})
        d_bear = cra.evaluate({**base_ctx, "fusion": bear_pkt})
        self.assertEqual(d_bull.risk_level, d_bear.risk_level)
        self.assertEqual(d_bull.metrics["risk_score"], d_bear.metrics["risk_score"])
        self.assertEqual(d_bull.max_stake, d_bear.max_stake)
        self.assertFalse(d_bull.metrics["fusion_admitted"])
        self.assertFalse(d_bear.metrics["fusion_admitted"])

        # startup_gate blocks forged policy violating shadow isolation
        forged = IntelligencePolicy(fusion_live_enabled=True, spell_live_enabled=True)
        with self.assertRaises(RuntimeError):
            startup_gate(
                {"intelligence": {"fusion": {"shadow_mode": True}, "spell": {"shadow_mode": True}}},
                validate_config,
                policy=forged,
                block_on_errors=False,
            )

    def test_10_config_contradiction_blocks_startup(self):
        # Synthetic contradictory config triggers all legacy rule checks & blocks startup
        bad_cfg = {
            "strategy": {"T": 5, "M": 10, "base_M": 11, "hist_max_cold": 15, "base_unit": 1.0},
            "bot": {"start_bet_amount": 11.0},
            "precision_intelligence": {"allow_upsize": True, "max_multiplier": 1.0},
            "intelligence": {
                "spell": {"shadow_mode": True, "apply_to_injector": True, "apply_t_floor_hint": True},
                "precision": {"size_mult_max": 1.05, "whale_size_mult": 1.04},
                "fusion": {"enabled": True, "shadow_mode": True, "weights": {"A4_HAZARD": 0.6, "A7_OVERLOAD": 0.4}},
            },
            "secondary_telegram": {"open_registration": True},
        }
        rep_bad = validate_config(bad_cfg, source_path="synthetic_bad.yaml")
        ids = {f.finding_id for f in rep_bad.findings}
        self.assertIn("CFG-TM-001", ids)
        self.assertIn("CFG-TM-002", ids)
        self.assertIn("CFG-SHAD-001", ids)
        self.assertIn("CFG-SIZE-001", ids)
        self.assertIn("CFG-SIZE-002", ids)
        self.assertIn("CFG-SEC-001", ids)
        self.assertEqual(len(rep_bad.effective_config_hash), 16)
        with self.assertRaises(RuntimeError):
            startup_gate(bad_cfg, validate_config, source_path="synthetic_bad.yaml", block_on_errors=True)

        # Reconciled real config_enhanced.yaml passes strict startup validation with zero ERRORs
        cfg = load_yaml_config("config_enhanced.yaml")
        rep = validate_config(cfg, source_path="config_enhanced.yaml")
        self.assertTrue(rep.valid, f"Unexpected ERRORs: {[f for f in rep.findings if f.severity == 'ERROR']}")
        self.assertEqual(len(rep.effective_config_hash), 16)

    def test_cra_adversarial_inputs_fail_closed(self):
        cra = CapitalRiskAuthority({"enabled": True, "shadow_mode": False, "absolute_balance_ceiling": 200.0})
        dec = cra.evaluate({
            "balance": float("nan"),
            "drawdown_pct": float("inf"),
            "proposed_stake": 15.0,
            "fusion": {"enabled": True, "shadow_mode": False, "mode": "ACTIVE", "action_score": 100.0, "confidence": 100.0},
        })
        self.assertTrue(dec.metrics["invalid_critical_inputs"])
        self.assertGreaterEqual(dec.metrics["risk_score"], 4.0)
        self.assertEqual(dec.max_stake, 0.0)

    def test_tm_policy_and_precedence(self):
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
        idle = pol.reconcile(current_T=5, current_M=10, proposals=[TMProposal("TEST", proposed_T=5, proposed_M=8)], active_sequence=False)
        self.assertEqual(idle.final_M, 11)

        ok, msg = validate_precedence_order(list(PRECEDENCE_STAGES))
        self.assertTrue(ok, msg)
        bad = list(PRECEDENCE_STAGES)
        bad[4], bad[5] = bad[5], bad[4]
        ok2, msg2 = validate_precedence_order(bad)
        self.assertFalse(ok2)
        self.assertIn("out_of_order_stage", msg2)


class TestNeuralOptimizerSchemaAndCheckpoints(unittest.TestCase):
    def test_08_manifest_checksum_head_mismatch_no_partial_load_and_real_restore(self):
        # Canonical 284-feature manifest matches build_features() layout
        m284 = build_feature_manifest()
        self.assertEqual(len(m284), 284)
        self.assertEqual(m284[0]["name"], "curr_streak")
        self.assertEqual(m284[28]["name"], "garch_vol")
        self.assertEqual(m284[29]["name"], "cls_Z_w20_freq_ratio")
        self.assertEqual(m284[-1]["name"], "cls_P_w100_dec")
        h_full = canonical_schema_hash(m284)
        self.assertEqual(len(h_full), 64)

        # Order-sensitive schema hash
        nro = RealTimeNeuralOptimizer(base_T=5)
        nro.pending_head_rounds[101] = [0.1] * 10
        nro.pending_head_rounds[102] = [0.9] * 10
        self.assertTrue(nro.record_head_outcome(102, 2.5))
        self.assertFalse(nro.record_head_outcome(102, 1.1))
        self.assertTrue(nro.record_head_outcome(101, 1.2))
        self.assertFalse(nro.pending_head_rounds)

        nro.prefix_feature_names = ["a", "b", "c"]
        nro.schema_dim = None
        nro._lock_schema([0.1, 0.2, 0.3])
        h1 = nro.schema_hash
        self.assertEqual(len(h1), 64)

        nro_rev = RealTimeNeuralOptimizer(base_T=5)
        nro_rev.prefix_feature_names = ["b", "a", "c"]
        nro_rev.schema_dim = None
        nro_rev._lock_schema([0.1, 0.2, 0.3])
        self.assertNotEqual(h1, nro_rev.schema_hash)

        # Initialize real network + running stats + threshold heads
        nro.net = MLPNetwork(input_dim=3, hidden_dims=[4], learning_rate=0.01)
        nro.feature_means = [1.0, 2.0, 3.0]
        nro.feature_stds = [0.5, 1.5, 2.5]
        nro.n_samples_seen = 42
        nro._ensure_threshold_heads(3)
        nro._capture_last_good_checkpoint()

        saved_weights = copy.deepcopy(nro.net.weights)
        saved_biases = copy.deepcopy(nro.net.biases)
        saved_means = list(nro.feature_means)
        saved_stds = list(nro.feature_stds)
        saved_hash = nro.schema_hash
        saved_heads = tuple(nro.output_head_names)

        # Without capture, restore_last_good_checkpoint must return False
        empty_nro = RealTimeNeuralOptimizer(base_T=5)
        self.assertFalse(empty_nro.restore_last_good_checkpoint())

        # Corrupt weights & quarantine -> real restore_last_good_checkpoint MUST recover exact state
        nro.net.weights[0][0][0] = float("nan")
        nro.feature_means[0] = 999.0
        nro._quarantine("injected_non_finite_weight")
        self.assertTrue(nro.quarantined)
        self.assertTrue(nro.restore_last_good_checkpoint())
        self.assertFalse(nro.quarantined)
        self.assertEqual(nro.net.weights, saved_weights)
        self.assertEqual(nro.net.biases, saved_biases)
        self.assertEqual(nro.feature_means, saved_means)
        self.assertEqual(nro.feature_stds, saved_stds)
        self.assertEqual(nro.schema_hash, saved_hash)
        self.assertEqual(nro.output_head_names, saved_heads)

        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "nro_ckpt.json")
            self.assertTrue(nro.save_checkpoint(ckpt))
            base_payload = json.loads(Path(ckpt).read_text(encoding="utf-8"))

            # Valid load into fresh instance succeeds & matches exactly
            nro_ok = RealTimeNeuralOptimizer(base_T=5)
            self.assertTrue(nro_ok.load_checkpoint(ckpt))
            self.assertEqual(nro_ok.net.weights, saved_weights)
            self.assertEqual(nro_ok.schema_hash, saved_hash)
            self.assertEqual(nro_ok.output_head_names, DEFAULT_OUTPUT_HEAD_NAMES)
            self.assertEqual(nro_ok.n_samples_seen, 42)

            # Live target with existing sentinel state — rejected loads MUST NOT partially mutate it
            target = RealTimeNeuralOptimizer(base_T=5)
            target.prefix_feature_names = ["x", "y", "z"]
            target._lock_schema([0.0, 0.0, 0.0])
            target.n_samples_seen = 7
            sentinel_hash = target.schema_hash

            # 8a: schema hash mismatch against live instance
            self.assertFalse(target.load_checkpoint(ckpt))
            self.assertEqual(target.schema_hash, sentinel_hash)
            self.assertEqual(target.n_samples_seen, 7)
            self.assertIsNone(target.net)

            # 8b: tampered checksum
            bad_cs = copy.deepcopy(base_payload)
            bad_cs["n_samples_seen"] = 999
            bad_cs_path = os.path.join(td, "bad_cs.json")
            Path(bad_cs_path).write_text(json.dumps(bad_cs), encoding="utf-8")
            fresh = RealTimeNeuralOptimizer(base_T=5)
            self.assertFalse(fresh.load_checkpoint(bad_cs_path))
            self.assertEqual(fresh.n_samples_seen, 0)
            self.assertIsNone(fresh.net)

            # 8c: output head name mismatch (recomputed checksum so head check itself is exercised)
            bad_hd = copy.deepcopy(base_payload)
            bad_hd["output_head_names"] = ["2.0", "4.0", "5.0", "10.0"]
            bad_hd["checkpoint_checksum"] = nro._checkpoint_checksum(bad_hd)
            bad_hd_path = os.path.join(td, "bad_hd.json")
            Path(bad_hd_path).write_text(json.dumps(bad_hd), encoding="utf-8")
            fresh2 = RealTimeNeuralOptimizer(base_T=5)
            self.assertFalse(fresh2.load_checkpoint(bad_hd_path))
            self.assertIsNone(fresh2.net)

            # 8d: corrupt JSON
            corrupt_path = os.path.join(td, "corrupt.json")
            Path(corrupt_path).write_text("{not valid json", encoding="utf-8")
            self.assertFalse(fresh2.load_checkpoint(corrupt_path))
            self.assertIsNone(fresh2.net)


class TestProvenanceCausalityPromotionAndPerf(unittest.TestCase):
    def test_11_synthetic_provenance_fails_closed(self):
        with self.assertRaises(FileNotFoundError):
            load_crashes_with_provenance("nonexistent_history_path_xyz.jsonl", allow_synthetic=False)
        crashes, prov = load_crashes_with_provenance("nonexistent_history_path_xyz.jsonl", allow_synthetic=True)
        self.assertEqual(prov["source_type"], "synthetic")
        self.assertEqual(len(crashes), 3000)

    def test_12_conflicting_history_separated_from_exact_duplicates(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "history.jsonl")
            rows = [
                {"source_id": "provA", "round_number": 1, "timestamp": "2026-01-01T00:00:01Z", "crash_multiplier": 2.1},
                {"source_id": "provA", "round_number": 1, "timestamp": "2026-01-01T00:00:01Z", "crash_multiplier": 2.1},  # exact dup
                {"source_id": "provA", "round_number": 1, "timestamp": "2026-01-01T00:00:01Z", "crash_multiplier": 9.9},  # CONFLICT (must quarantine, no last-write-wins!)
                {"source_id": "provB", "round_number": 1, "timestamp": "2026-01-01T00:00:01Z", "crash_multiplier": 1.4},  # distinct source_id -> valid
                {"source_id": "provA", "round_number": 2, "timestamp": "2026-01-01T00:00:02Z", "crash_multiplier": 1.7},
            ]
            Path(p).write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            crashes, prov = load_crashes_with_provenance(p, allow_synthetic=False)
            self.assertEqual(crashes, [2.1, 1.4, 1.7])
            self.assertEqual(prov["exact_duplicate_count"], 1)
            self.assertEqual(prov["conflict_count"], 1)
            self.assertEqual(prov["valid_count"], 3)
            self.assertTrue(any(q["reason"] == "conflicting_round_id" for q in prov["quarantine_sample"]))

    def test_13_replay_causality_future_mutation_invariant(self):
        base_crashes = [1.2, 1.4, 1.1, 1.8, 1.3, 1.5, 1.9, 2.5, 1.1, 3.2, 1.2, 1.1, 2.2, 1.4, 1.6, 2.8] * 4
        mutated = list(base_crashes)
        for i in range(40, len(mutated)):
            mutated[i] = 50.0 if i % 2 == 0 else 1.01

        h1 = BacktestHarness(crashes=base_crashes, starting_bankroll=5000.0, data_provenance="unit_test_synthetic")
        h2 = BacktestHarness(crashes=mutated, starting_bankroll=5000.0, data_provenance="unit_test_synthetic")
        cfg = MartingaleConfig(name="CausalTest", base_stake=1.0, T=3, M=10, cold_gate_enabled=False)
        r1 = h1.run(MartingaleStrategy(cfg))
        r2 = h2.run(MartingaleStrategy(cfg))

        self.assertTrue(r1.ledger_reconciled)
        self.assertTrue(r2.ledger_reconciled)
        # Every ledger entry strictly before round 40 must match identically
        e1 = [e for e in r1.settlement_ledger if e.round_no < 40]
        e2 = [e for e in r2.settlement_ledger if e.round_no < 40]
        self.assertEqual(len(e1), 39)
        self.assertEqual(e1, e2)

    def test_14_promotion_gate_enforces_final_oos(self):
        diag = EvaluationReport(
            mode=EvaluationMode.DIAGNOSTIC,
            candidate_frozen=True, baseline_matched=True, temporal_integrity_passed=True,
            data_provenance_verified=True, minimum_sample_requirements_met=True,
            uncertainty_criteria_passed=True, risk_constraints_passed=True, holdout_untouched=True,
        )
        ok, blockers = promotion_eligible(diag)
        self.assertFalse(ok)
        self.assertIn("mode_not_final_oos:diagnostic", blockers)

        val = EvaluationReport(mode=EvaluationMode.VALIDATION, candidate_frozen=True, holdout_untouched=True)
        ok_v, blockers_v = promotion_eligible(val)
        self.assertFalse(ok_v)
        self.assertIn("mode_not_final_oos:validation", blockers_v)

        incomplete = EvaluationReport(
            mode=EvaluationMode.FINAL_OOS,
            candidate_frozen=True, baseline_matched=True, temporal_integrity_passed=True,
            data_provenance_verified=True, minimum_sample_requirements_met=True,
            uncertainty_criteria_passed=False, risk_constraints_passed=True, holdout_untouched=True,
        )
        ok_i, blockers_i = promotion_eligible(incomplete)
        self.assertFalse(ok_i)
        self.assertEqual(blockers_i, ["uncertainty_criteria_not_passed"])

        full = EvaluationReport(
            mode=EvaluationMode.FINAL_OOS,
            candidate_frozen=True, baseline_matched=True, temporal_integrity_passed=True,
            data_provenance_verified=True, minimum_sample_requirements_met=True,
            uncertainty_criteria_passed=True, risk_constraints_passed=True, holdout_untouched=True,
            sample_count=50000,
        )
        ok_f, blockers_f = promotion_eligible(full)
        self.assertTrue(ok_f)
        self.assertEqual(blockers_f, [])

    def test_online_calibrator_safeguards(self):
        with tempfile.TemporaryDirectory() as td:
            cal = OnlineCalibrator(
                {"enabled": True, "shadow_mode": False, "auto_promote": True, "window": 20, "promote_min_rounds": 10, "min_total_samples": 50},
                state_path=os.path.join(td, "state.json"),
                weights_path=os.path.join(td, "weights.json"),
                rollback_path=os.path.join(td, "rollback.json"),
            )
            w = {"A1_SPELL": 0.25, "A4_HAZARD": 0.25, "A5_TRAJECTORY": 0.25, "A7_OVERLOAD": 0.25}
            self.assertTrue(cal.observe_settlement(won=True, p_hat=float("nan"), round_no=1, fusion_weights=w).get("skipped"))
            for i in range(2, 17):
                res = cal.observe_settlement(
                    won=(i % 2 == 0), p_hat=0.6 if i % 2 == 0 else 0.4,
                    contributions=[{"module_id": "A4_HAZARD", "contribution": 0.1 if i % 2 == 0 else -0.1}],
                    fusion_weights=w, round_no=i,
                )
                self.assertFalse(res["promoted"])
            self.assertTrue(cal.observe_settlement(won=True, p_hat=0.6, round_no=10, fusion_weights=w).get("skipped"))
            norm = _normalize_bounded_weights({"a": 0.9, "b": 0.01, "c": 0.5, "d": 0.2}, 0.05, 0.35)
            self.assertAlmostEqual(sum(norm.values()), 1.0, places=6)
            for v in norm.values():
                self.assertGreaterEqual(v, 0.05 - 1e-6)
                self.assertLessEqual(v, 0.35 + 1e-6)

            w_path = os.path.join(td, "shadow_weights.json")
            cal_s = OnlineCalibrator(
                {"enabled": True, "shadow_mode": True, "auto_promote": True, "promote_min_rounds": 10, "min_total_samples": 10},
                state_path=os.path.join(td, "shadow_state.json"),
                weights_path=w_path,
                rollback_path=os.path.join(td, "shadow_rb.json"),
            )
            for i in range(1, 35):
                self.assertFalse(
                    cal_s.observe_settlement(
                        won=(i % 2 == 0), p_hat=0.9 if i % 2 == 0 else 0.1,
                        contributions=[{"module_id": "A4_HAZARD", "contribution": 0.2 if i % 2 == 0 else -0.2}],
                        fusion_weights=w, round_no=i,
                    )["promoted"]
                )
            self.assertFalse(os.path.exists(w_path))

    def test_analyze_entry_signals_and_full_history_audit(self):
        with tempfile.TemporaryDirectory() as td:
            inp = os.path.join(td, "rounds.jsonl")
            out = os.path.join(td, "out.json")
            rows = [{"round_number": i, "timestamp": f"2026-01-01T00:00:{i:02d}Z", "crash_multiplier": 1.5 if i % 3 else 2.5} for i in range(1, 31)]
            Path(inp).write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            subprocess.run([sys.executable, "analyze_entry_signals.py", "--input", inp, "--output", out], check=True)
            data = json.loads(Path(out).read_text(encoding="utf-8"))
            self.assertTrue(data["diagnostic_only"])
            self.assertTrue(data["not_for_promotion"])
            self.assertIn("stake_ladder", data["excludes"])

            p = os.path.join(td, "sample.jsonl")
            lines = [
                json.dumps({"round_number": 1, "timestamp": "2026-01-01T00:00:01Z", "crash_multiplier": 2.1}),
                json.dumps({"round_number": 1, "timestamp": "2026-01-01T00:00:01Z", "crash_multiplier": 2.1}),
                json.dumps({"round_number": 1, "timestamp": "2026-01-01T00:00:01Z", "crash_multiplier": 8.8}),
                "{bad json",
                json.dumps({"round_number": 4, "timestamp": "2026-01-01T00:00:04Z", "crash_multiplier": 1.3}),
                json.dumps({"round_number": 3, "timestamp": "2026-01-01T00:00:03Z", "crash_multiplier": 1.9}),
            ]
            Path(p).write_text("\n".join(lines) + "\n", encoding="utf-8")
            rep = audit_history_file(p)
            self.assertEqual(rep["duplicate_exact_rows"], 1)
            self.assertEqual(rep["duplicate_round_id_conflicts"], 1)
            self.assertEqual(rep["parse_errors"], 1)
            self.assertEqual(rep["total_missing_ids_in_gaps"], 2)
            self.assertEqual(rep["round_id_order_rewinds"], 1)
            self.assertEqual(len(rep["sha256"]), 64)

    def test_15_latency_and_memory_benchmark(self):
        fusion = ModuleFusion({"shadow_mode": False, "enabled": True})
        cra = CapitalRiskAuthority({"enabled": True, "shadow_mode": False})
        policy = IntelligencePolicy.from_config({"intelligence": {"fusion": {"enabled": True, "shadow_mode": True}}})
        ledger = PredictionLedger()
        timings_ms = []
        tracemalloc.start()
        for r in range(1, 201):
            t0 = time.perf_counter()
            evs = [
                ModuleEvidence("A4_HAZARD", score=0.2, confidence=0.7, round_no=r),
                ModuleEvidence("A7_OVERLOAD", score=-0.1, confidence=0.6, round_no=r),
            ]
            res = fusion.fuse(evs, round_no=r, policy=policy, require_fresh_metadata=True)
            pkt = decision_fusion_packet(res.to_dict(), policy, expected_round=r, target_round=r + 1)
            ctx = RoundContext(event_id=f"bench-{r}", sequence=r, provider_round_id=str(r + 1), observed_through_sequence=r - 1)
            rec = freeze_prediction(target_round=r + 1, observed_through_round=r, round_context=ctx, fusion=res.to_dict())
            ledger.freeze_once(rec)
            cra.evaluate({"balance": 1000.0, "drawdown_pct": 0.05, "proposed_stake": 10.0, "fusion": pkt})
            ledger.consume_and_settle_atomically(PredictionKey(1, f"bench-{r}"), {"target_round": r + 1, "sequence": r, "won": (r % 2 == 0)})
            timings_ms.append((time.perf_counter() - t0) * 1000.0)
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        mean_ms = statistics.mean(timings_ms)
        p95_ms = sorted(timings_ms)[int(0.95 * len(timings_ms))]
        print(
            f"\n[BENCHMARK #28] fusion+ledger+cra over 200 rounds: "
            f"mean={mean_ms:.3f}ms p95={p95_ms:.3f}ms peak_mem={peak_bytes / 1024.0:.1f}KiB"
        )
        self.assertLess(p95_ms, 50.0)


def _extract_bm_methods(method_names):
    """Extract actual production methods from betting_manager.py AST (pure stdlib, no Flask needed)."""
    import ast
    import logging
    from typing import Any, Optional, Tuple

    src = Path("betting_manager.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="betting_manager.py")
    bm_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BettingManager")
    want = set(method_names)
    selected = [n for n in bm_cls.body if isinstance(n, ast.FunctionDef) and n.name in want]
    missing = want - {n.name for n in selected}
    if missing:
        raise AssertionError(f"Missing BettingManager methods: {sorted(missing)}")
    mod = ast.Module(body=selected, type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {
        "Any": Any,
        "Optional": Optional,
        "Tuple": Tuple,
        "time": time,
        "logger": logging.getLogger("bm_test_harness"),
        "live_execution_gate": live_execution_gate,
        "_validate_runtime_config": validate_config,
    }
    exec(compile(mod, "betting_manager.py", "exec"), ns)
    return {k: ns[k] for k in method_names}


class _BMHarness:
    def __init__(self, td: str):
        methods = _extract_bm_methods([
            "_record_ledger_fault",
            "get_ledger_health",
            "_save_prediction_ledger",
            "_apply_authoritative_tm",
            "can_execute_live_order",
            "_intel_score_prediction",
            "_intel_observe_settlement",
        ])
        for name, fn in methods.items():
            setattr(self, name, fn.__get__(self, _BMHarness))
        self.prediction_ledger = PredictionLedger()
        self.prediction_ledger_path = os.path.join(td, "ledger.json")
        self._ledger_faults = {"load": 0, "save": 0, "freeze": 0, "score": 0, "settle": 0}
        self._ledger_last_error = ""
        self._ledger_healthy = True
        self._live_override_authorization = None
        self.dry_run = True
        self.config = {"bot": {"dry_run": True}, "intelligence": {"online_learning": {"enabled": True, "shadow_mode": True}}}
        self.intelligence_policy = IntelligencePolicy.from_config(self.config)
        self.authoritative_tm_policy = AuthoritativeTMPolicy(base_T=5, base_M=11, hist_max_cold=15)
        self.module_fusion = None
        self.online_calibrator = OnlineCalibrator(
            {"enabled": True, "shadow_mode": True, "auto_promote": False, "min_total_samples": 10},
            state_path=os.path.join(td, "cal_state.json"),
            weights_path=os.path.join(td, "cal_weights.json"),
            rollback_path=os.path.join(td, "cal_rb.json"),
        )


class TestReleaseBlockerEnforcements(unittest.TestCase):
    def test_b1_compileall_uses_compiled_regex(self):
        import compileall
        import re
        ok = compileall.compile_dir(".", quiet=1, rx=re.compile(r"(node_modules|\.git|__pycache__)"))
        self.assertTrue(ok)

    def test_b3_no_silent_env_override_or_tm_fallback_writes(self):
        bm_src = Path("betting_manager.py").read_text(encoding="utf-8")
        self.assertNotIn("F35_ALLOW_CONFIG_ERRORS", bm_src)
        self.assertNotIn("self.engine.current_T = sug", bm_src)
        self.assertNotIn("self.engine.current_M = int(gov_params.M)", bm_src)
        self.assertNotIn("self.engine.current_M = eff_M", bm_src)
        self.assertNotIn("self.engine.current_T = advised_t", bm_src)

        with tempfile.TemporaryDirectory() as td:
            bm = _BMHarness(td)

            class _Eng:
                current_T = 5
                current_M = 11
                base_T = 5
                base_M = 11
                active_bet_sequence = False

            bm.engine = _Eng()
            bm.authoritative_tm_policy = None
            dec = bm._apply_authoritative_tm([TMProposal(source="SPELL_HINT", proposed_T=3)], reason="test")
            self.assertIsNone(dec)
            self.assertEqual(bm.engine.current_T, 5)
            self.assertEqual(bm.engine.current_M, 11)

    def test_b4_live_execution_gate_blocks_dry_run_errors_and_bad_overrides(self):
        cfg = {
            "strategy": {"T": 5, "M": 10, "base_M": 11, "hist_max_cold": 15},
            "intelligence": {
                "fusion": {"enabled": True, "shadow_mode": True, "weights": {"A4_HAZARD": 0.5, "A7_OVERLOAD": 0.5}},
                "spell": {"shadow_mode": True, "apply_to_injector": True, "apply_t_floor_hint": False},
            },
        }
        # Even if legacy env var is set, gate MUST ignore it and block live execution
        old_env = os.environ.get("F35_ALLOW_CONFIG_ERRORS")
        os.environ["F35_ALLOW_CONFIG_ERRORS"] = "1"
        try:
            ok_dry, r_dry, _ = live_execution_gate(cfg, validate_config, dry_run=True)
            self.assertFalse(ok_dry)
            self.assertEqual(r_dry, "dry_run_blocks_real_order")

            ok_live, r_live, meta = live_execution_gate(cfg, validate_config, dry_run=False)
            self.assertFalse(ok_live)
            self.assertIn("config_errors_block_live", r_live)
            cfg_hash = meta["effective_config_hash"]
            self.assertTrue(len(cfg_hash) == 16)

            # Unhealthy ledger blocks live execution even with clean config
            ok_led, r_led, _ = live_execution_gate(
                {"intelligence": {"fusion": {"shadow_mode": True}, "spell": {"shadow_mode": True, "apply_to_injector": False, "apply_t_floor_hint": False}}, "strategy": {"T": 5, "M": 11, "base_M": 11, "hist_max_cold": 15}},
                validate_config,
                dry_run=False,
                ledger_healthy=False,
            )
            self.assertFalse(ok_led)
            self.assertEqual(r_led, "prediction_ledger_unhealthy")

            # Expired override rejected
            ok_exp, r_exp, _ = live_execution_gate(
                cfg, validate_config, dry_run=False, now_ts=1000.0,
                override_authorization={"authorized_by": "ops", "ticket_id": "T-1", "reason": "test", "config_hash": cfg_hash, "expires_at": 999.0},
            )
            self.assertFalse(ok_exp)
            self.assertEqual(r_exp, "invalid_or_expired_override_authorization")

            # Mismatched config hash rejected
            ok_hm, r_hm, _ = live_execution_gate(
                cfg, validate_config, dry_run=False, now_ts=1000.0,
                override_authorization={"authorized_by": "ops", "ticket_id": "T-1", "reason": "test", "config_hash": "deadbeefdeadbeef", "expires_at": 2000.0},
            )
            self.assertFalse(ok_hm)
            self.assertEqual(r_hm, "invalid_or_expired_override_authorization")

            # Valid auditable override passes config errors with audit record
            ok_ov, r_ov, meta_ov = live_execution_gate(
                cfg, validate_config, dry_run=False, now_ts=1000.0,
                override_authorization={"authorized_by": "lead_eng", "ticket_id": "CHG-42", "reason": "staged_test", "config_hash": cfg_hash, "expires_at": 2000.0},
            )
            self.assertTrue(ok_ov)
            self.assertEqual(r_ov, "authorized_override_live_allowed")
            self.assertTrue(meta_ov["override_used"])
            self.assertEqual(meta_ov["override_audit"]["ticket_id"], "CHG-42")

            # Hard shadow-isolation violation CANNOT be overridden even with valid ticket
            forged = IntelligencePolicy(fusion_live_enabled=True, spell_live_enabled=True)
            ok_hard, r_hard, _ = live_execution_gate(
                cfg, validate_config, dry_run=False, policy=forged, now_ts=1000.0,
                override_authorization={"authorized_by": "lead_eng", "ticket_id": "CHG-42", "reason": "staged_test", "config_hash": cfg_hash, "expires_at": 2000.0},
            )
            self.assertFalse(ok_hard)
            self.assertIn("hard_invariant_violation", r_hard)
        finally:
            if old_env is None:
                os.environ.pop("F35_ALLOW_CONFIG_ERRORS", None)
            else:
                os.environ["F35_ALLOW_CONFIG_ERRORS"] = old_env

    def test_b2_b5_production_scoring_settlement_interleaving_and_faults(self):
        with tempfile.TemporaryDirectory() as td:
            bm = _BMHarness(td)

            # 1) Score-first then settle -> OnlineCalibrator sees event EXACTLY once
            ctx1 = RoundContext(event_id="seq-1|tgt-1", sequence=1, provider_round_id="1", observed_through_sequence=0)
            rec1 = freeze_prediction(target_round=1, observed_through_round=0, round_context=ctx1, fusion={"p_hat": 0.6, "weights_used": {"A4_HAZARD": 1.0}, "contributions": [{"module_id": "A4_HAZARD", "contribution": 0.1}]})
            bm.prediction_ledger.freeze_once(rec1)
            r_sc1 = bm._intel_score_prediction(crash_val=2.5, round_no=1, event_id=ctx1.event_id, sequence=1)
            self.assertIsNotNone(r_sc1)
            bm._intel_observe_settlement(won=True, panel=1, round_no=1, stake=10.0, event_id=ctx1.event_id, sequence=1, crash_val=2.5)
            # Duplicate delivery of both score & settle
            self.assertIsNone(bm._intel_score_prediction(crash_val=2.5, round_no=1, event_id=ctx1.event_id, sequence=1))
            bm._intel_observe_settlement(won=True, panel=1, round_no=1, stake=10.0, event_id=ctx1.event_id, sequence=1, crash_val=2.5)
            self.assertEqual(bm.online_calibrator.calibration_metrics()["n"], 1)

            # 2) Settle-first then score -> OnlineCalibrator sees event EXACTLY once (now n==2)
            ctx2 = RoundContext(event_id="seq-2|tgt-2", sequence=2, provider_round_id="2", observed_through_sequence=1)
            rec2 = freeze_prediction(target_round=2, observed_through_round=1, round_context=ctx2, fusion={"p_hat": 0.4, "weights_used": {"A4_HAZARD": 1.0}, "contributions": [{"module_id": "A4_HAZARD", "contribution": -0.1}]})
            bm.prediction_ledger.freeze_once(rec2)
            bm._intel_observe_settlement(won=False, panel=1, round_no=2, stake=10.0, event_id=ctx2.event_id, sequence=2, crash_val=1.2)
            r_sc2 = bm._intel_score_prediction(crash_val=1.2, round_no=2, event_id=ctx2.event_id, sequence=2)
            # Already popped from pending by settlement -> returns None cleanly, never double-scores
            self.assertIsNone(r_sc2)
            self.assertEqual(bm.online_calibrator.calibration_metrics()["n"], 2)

            # 3) Repeated provider round ID ("1") with new independent event_id + restart mid-round
            ctx3 = RoundContext(event_id="seq-3|tgt-1", sequence=3, provider_round_id="1", observed_through_sequence=2)
            rec3 = freeze_prediction(target_round=1, observed_through_round=0, round_context=ctx3, fusion={"p_hat": 0.55, "weights_used": {"A4_HAZARD": 1.0}, "contributions": [{"module_id": "A4_HAZARD", "contribution": 0.05}]})
            bm.prediction_ledger.freeze_once(rec3)
            self.assertTrue(bm._save_prediction_ledger())

            # Simulate process restart into fresh harness loading persisted ledger
            bm2 = _BMHarness(td)
            self.assertTrue(bm2.prediction_ledger.load(bm.prediction_ledger_path))
            self.assertEqual(bm2.prediction_ledger.watermark_sequence, 3)
            bm2._intel_score_prediction(crash_val=2.2, round_no=1, event_id=ctx3.event_id, sequence=3)
            # cal_state.json persisted n=2 from bm; scoring ctx3 advances it to exactly n=3
            self.assertEqual(bm2.online_calibrator.calibration_metrics()["n"], 3)

            # 4) Missing prediction fails closed without fallback
            self.assertIsNone(bm2._intel_score_prediction(crash_val=3.0, round_no=99, event_id="missing-99", sequence=99))
            bm2._intel_observe_settlement(won=True, panel=1, round_no=99, stake=5.0, event_id="missing-99", sequence=99, crash_val=3.0)
            self.assertEqual(bm2.online_calibrator.calibration_metrics()["n"], 3)

            # 5) B2 save fault marks ledger unhealthy, increments counter, and blocks calibration update
            ctx4 = RoundContext(event_id="seq-4|tgt-4", sequence=4, provider_round_id="4", observed_through_sequence=3)
            rec4 = freeze_prediction(target_round=4, observed_through_round=3, round_context=ctx4, fusion={"p_hat": 0.7})
            bm2.prediction_ledger.freeze_once(rec4)
            bm2.prediction_ledger_path = os.path.join(td, "nonexistent_dir_is_file_guard")
            Path(bm2.prediction_ledger_path).write_text("blocker", encoding="utf-8")
            bm2.prediction_ledger_path = os.path.join(bm2.prediction_ledger_path, "cannot_create.json")
            res_fault = bm2._intel_score_prediction(crash_val=2.8, round_no=4, event_id=ctx4.event_id, sequence=4)
            self.assertIsNone(res_fault)
            health = bm2.get_ledger_health()
            self.assertFalse(health["healthy"])
            self.assertGreaterEqual(health["faults"]["save"], 1)
            self.assertEqual(bm2.online_calibrator.calibration_metrics()["n"], 3)

    def test_b6_full_uncapped_quarantine_artifact_and_promotion_block(self):
        with tempfile.TemporaryDirectory() as td:
            inp = os.path.join(td, "conflicts.jsonl")
            out = os.path.join(td, "quarantine.json")
            rows = []
            # 100 valid rows + 75 conflicting round IDs (exceeds old 50-row sample cap!)
            for i in range(1, 101):
                rows.append({"source_id": "srcA", "round_number": i, "timestamp": f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z", "crash_multiplier": 2.0})
            for i in range(1, 76):
                rows.append({"source_id": "srcA", "round_number": i, "timestamp": f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z", "crash_multiplier": 9.5})
            Path(inp).write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            crashes, prov = load_crashes_with_provenance(inp, allow_synthetic=False, max_conflict_rate=0.0)
            self.assertEqual(len(crashes), 100)
            self.assertEqual(prov["conflict_count"], 75)
            self.assertEqual(prov["quarantine_total_count"], 75)
            self.assertEqual(len(prov["quarantine_sample"]), 50)
            self.assertEqual(len(prov["quarantine_records"]), 75)
            self.assertTrue(prov["promotion_blocked"])
            self.assertEqual(prov["adjudication_rules"], ADJUDICATION_RULES)

            art_path = write_quarantine_artifact(prov, out)
            art = json.loads(Path(art_path).read_text(encoding="utf-8"))
            self.assertEqual(art["conflict_count"], 75)
            self.assertEqual(art["quarantine_total_count"], 75)
            self.assertEqual(len(art["quarantine_records"]), 75)
            self.assertTrue(art["promotion_blocked"])
            self.assertEqual(len(art["dataset_sha256"]), 64)

            # CLI --fail-on-conflict exits with code 2 when conflict_rate > tolerance
            proc = subprocess.run(
                [sys.executable, "run_analysis.py", "--history", inp, "--quarantine-out", out, "--fail-on-conflict"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)

