# -*- coding: utf-8 -*-
"""
Module Fusion Two-Stage Eligibility & Registry Contract Tests.
================================================================
Pure Python stdlib (no Flask/NumPy/PyYAML required).
Zero vacuous assertions.

Covers:
  1. Legacy 1.03 sum config rejected with hard ERROR (CFG-FUS-001)
  2. Unwired modules (A6_WHALE, A9_P2_QUALITY, A10_EV) have zero contribution & disabled status
  3. Unknown module IDs rejected at init & fuse() with unknown_module_id_not_in_canonical_registry (no 0.08 fallback)
  4. Missing-round vs contributing-module manifest accuracy and exact normalization (0.6/0.4 -> 1.0 when one absent)
  5. Stale & future-dated evidence rejection
  6. Missing critical evidence (A4_HAZARD / A7_OVERLOAD) blocks decision_eligible & live decision_fusion_packet
  7. Corrupt, wrong-version, bad-checksum, unknown-ID, unwired-ID, negative/NaN, and non-unit persisted weights rejection (zero partial mutation)
  8. Shadow-only non-interference with T/M, CRA, and stake
  9. Strict config_validator.py enforcement for all CFG-FUS-001..009 rules & reconciled config_enhanced.yaml
 10. Offline shadow/dry-run producer -> fusion -> decision_fusion_packet -> AuthTM/CRA wiring trace
"""
from __future__ import annotations

import copy
import json
import math
import os
import tempfile
import unittest
from pathlib import Path

from capital_risk_authority import CapitalRiskAuthority
from config_validator import load_yaml_config, validate_config
from intelligence_policy import (
    CANONICAL_EVIDENCE_SCHEMA,
    CRITICAL_MODULE_IDS,
    POLICY_VERSION,
    AuthoritativeTMPolicy,
    IntelligencePolicy,
    TMProposal,
    decision_fusion_packet,
)
from module_fusion import (
    DEFAULT_WEIGHTS,
    WEIGHTS_SCHEMA_VERSION,
    GapMarkovTracker,
    ModuleEvidence,
    ModuleFusion,
    TailRenewalTracker,
    compute_weights_checksum,
    validate_persisted_weights_payload,
)


def _base_valid_cfg() -> dict:
    return {
        "strategy": {"T": 5, "M": 11, "base_M": 11, "hist_max_cold": 15, "base_unit": 11.0},
        "bot": {"start_bet_amount": 11.0, "dry_run": True},
        "capital_risk_authority": {"abort_active_on_high": False},
        "secondary_telegram": {"open_registration": False},
        "intelligence": {
            "enabled": True,
            "spell": {"enabled": True, "shadow_mode": True, "apply_to_injector": False, "apply_t_floor_hint": False},
            "online_learning": {"enabled": True, "shadow_mode": True},
            "tail_renewal": {"enabled": True},
            "fusion": {
                "enabled": True,
                "shadow_mode": True,
                "require_critical_evidence": True,
                "weights": dict(DEFAULT_WEIGHTS),
            },
        },
    }


def _signed_weights_payload(weights: dict, *, schema_version: int = WEIGHTS_SCHEMA_VERSION) -> dict:
    return {
        "schema_version": schema_version,
        "policy_version": POLICY_VERSION,
        "weights": weights,
        "checksum": compute_weights_checksum(weights),
    }


class TestModuleFusionRegistryContract(unittest.TestCase):
    def test_01_legacy_103_sum_and_unwired_config_rejected_as_errors(self):
        cfg = _base_valid_cfg()
        cfg["intelligence"]["fusion"]["weights"] = {
            "A1_SPELL": 0.12,
            "A3_NRO": 0.14,
            "A4_HAZARD": 0.14,
            "A5_TRAJECTORY": 0.10,
            "A6_WHALE": 0.08,
            "A7_OVERLOAD": 0.10,
            "A9_P2_QUALITY": 0.07,
            "A10_EV": 0.08,
            "A11_GAP_OVERDUE": 0.10,
            "A12_MARKOV": 0.10,
        }
        rep = validate_config(cfg, source_path="legacy_103.yaml")
        self.assertFalse(rep.valid)
        by_id = [(f.finding_id, f.severity, f.path) for f in rep.findings]
        err_ids = {f.finding_id for f in rep.findings if f.severity == "ERROR"}
        self.assertIn("CFG-FUS-001", err_ids)  # sum = 1.03
        self.assertIn("CFG-FUS-002", err_ids)  # unwired modules
        self.assertIn("CFG-FUS-003", err_ids)  # missing explicit A13_TAIL_RENEWAL
        unwired_paths = {p for fid, sev, p in by_id if fid == "CFG-FUS-002" and sev == "ERROR"}
        self.assertEqual(
            unwired_paths,
            {
                "intelligence.fusion.weights.A6_WHALE",
                "intelligence.fusion.weights.A9_P2_QUALITY",
                "intelligence.fusion.weights.A10_EV",
            },
        )

    def test_02_reconciled_config_enhanced_yaml_passes_strict_validation(self):
        cfg = load_yaml_config("config_enhanced.yaml")
        rep = validate_config(cfg, source_path="config_enhanced.yaml")
        errors = [f for f in rep.findings if f.severity == "ERROR"]
        self.assertEqual(errors, [], f"Unexpected ERRORs in config_enhanced.yaml: {errors}")
        self.assertTrue(rep.valid)
        fw = cfg["intelligence"]["fusion"]["weights"]
        self.assertNotIn("A6_WHALE", fw)
        self.assertNotIn("A9_P2_QUALITY", fw)
        self.assertNotIn("A10_EV", fw)
        self.assertIn("A13_TAIL_RENEWAL", fw)
        self.assertAlmostEqual(sum(fw.values()), 1.0, places=6)
        self.assertTrue(cfg["intelligence"]["fusion"]["enabled"])
        self.assertTrue(cfg["intelligence"]["fusion"]["shadow_mode"])
        self.assertTrue(cfg["intelligence"]["fusion"]["require_critical_evidence"])

    def test_03_unwired_modules_zero_contribution_and_disabled(self):
        fusion = ModuleFusion({
            "enabled": True,
            "shadow_mode": False,
            "weights": {
                "A4_HAZARD": 0.5,
                "A7_OVERLOAD": 0.5,
                "A6_WHALE": 0.1,
                "A9_P2_QUALITY": 0.1,
                "A10_EV": 0.1,
            },
        })
        self.assertNotIn("A6_WHALE", fusion.weights)
        self.assertNotIn("A9_P2_QUALITY", fusion.weights)
        self.assertNotIn("A10_EV", fusion.weights)
        self.assertEqual(set(fusion.unwired_configured), {"A6_WHALE", "A9_P2_QUALITY", "A10_EV"})

        res = fusion.fuse(
            [
                ModuleEvidence("A4_HAZARD", score=0.4, confidence=0.8, round_no=10),
                ModuleEvidence("A7_OVERLOAD", score=0.2, confidence=0.8, round_no=10),
                ModuleEvidence("A6_WHALE", score=1.0, confidence=1.0, round_no=10),
                ModuleEvidence("A9_P2_QUALITY", score=1.0, confidence=1.0, round_no=10),
                ModuleEvidence("A10_EV", score=1.0, confidence=1.0, round_no=10),
            ],
            round_no=10,
            require_critical=True,
            require_fresh_metadata=True,
        )
        contrib_ids = {c["module_id"] for c in res.contributions}
        disabled_ids = {d["module_id"] for d in res.manifest["disabled"]}
        self.assertEqual(contrib_ids, {"A4_HAZARD", "A7_OVERLOAD"})
        self.assertTrue({"A6_WHALE", "A9_P2_QUALITY", "A10_EV"}.issubset(disabled_ids))
        for unw in ("A6_WHALE", "A9_P2_QUALITY", "A10_EV"):
            self.assertNotIn(unw, res.weights_used)

    def test_04_unknown_module_id_rejected_no_fallback_weight(self):
        with self.assertRaises(ValueError):
            ModuleFusion({"enabled": True, "strict_registry": True, "weights": {"A99_FAKE": 0.2, "A4_HAZARD": 0.8}})

        fusion = ModuleFusion({"enabled": True, "shadow_mode": False, "weights": {"A4_HAZARD": 0.6, "A7_OVERLOAD": 0.4}})
        res = fusion.fuse(
            [
                ModuleEvidence("A4_HAZARD", score=0.5, confidence=0.8, round_no=5),
                ModuleEvidence("A7_OVERLOAD", score=0.5, confidence=0.8, round_no=5),
                ModuleEvidence("A99_GHOST", score=-1.0, confidence=1.0, round_no=5),
            ],
            round_no=5,
            require_critical=True,
            require_fresh_metadata=True,
        )
        rej = {r["module_id"]: r["reason"] for r in res.manifest["rejected"]}
        self.assertEqual(rej.get("A99_GHOST"), "unknown_module_id_not_in_canonical_registry")
        self.assertNotIn("A99_GHOST", res.contributing_modules)
        self.assertNotIn("A99_GHOST", res.weights_used)
        self.assertAlmostEqual(res.action_score, 0.5, places=6)
        with self.assertRaises(ValueError):
            fusion.set_weight("A99_GHOST", 0.1)

    def test_05_exact_eligible_normalization_and_manifest_accuracy(self):
        fusion = ModuleFusion({
            "enabled": True,
            "shadow_mode": False,
            "weights": {"A4_HAZARD": 0.6, "A7_OVERLOAD": 0.4},
        })
        # No silent blending with DEFAULT_WEIGHTS
        self.assertEqual(set(fusion.weights.keys()), {"A4_HAZARD", "A7_OVERLOAD"})
        self.assertEqual(fusion.weights_source, "explicit_config")
        self.assertAlmostEqual(fusion._eligible_weights(["A4_HAZARD", "A7_OVERLOAD"])["A4_HAZARD"], 0.6, places=6)
        self.assertAlmostEqual(fusion._eligible_weights(["A4_HAZARD", "A7_OVERLOAD"])["A7_OVERLOAD"], 0.4, places=6)
        self.assertEqual(fusion._eligible_weights(["A4_HAZARD"]), {"A4_HAZARD": 1.0})
        # Unconfigured canonical module NEVER gets 0.08 fallback weight
        self.assertEqual(fusion._eligible_weights(["A1_SPELL"]), {})

        # Case A: Both present with equal confidence -> 0.6 / 0.4 base & conf-adjusted weights
        res_both = fusion.fuse(
            [
                ModuleEvidence("A4_HAZARD", score=0.5, confidence=0.8, round_no=10),
                ModuleEvidence("A7_OVERLOAD", score=-0.5, confidence=0.8, round_no=10),
            ],
            round_no=10,
            event_id="seq-10|tgt-11",
            require_critical=True,
            require_fresh_metadata=True,
        )
        self.assertAlmostEqual(res_both.normalized_base_weights["A4_HAZARD"], 0.6, places=6)
        self.assertAlmostEqual(res_both.normalized_base_weights["A7_OVERLOAD"], 0.4, places=6)
        self.assertAlmostEqual(sum(res_both.normalized_base_weights.values()), 1.0, places=6)
        self.assertAlmostEqual(res_both.action_score, 0.1, places=6)  # 0.6*0.5 + 0.4*(-0.5)
        self.assertTrue(res_both.decision_eligible)
        self.assertEqual(res_both.manifest["contributing_modules"], ["A4_HAZARD", "A7_OVERLOAD"])
        self.assertEqual(res_both.manifest["event_id"], "seq-10|tgt-11")
        self.assertEqual(res_both.manifest["watermarks"], {"A4_HAZARD": 10, "A7_OVERLOAD": 10})
        self.assertEqual(len(res_both.manifest["effective_config_hash"]), 16)
        self.assertEqual(res_both.manifest["policy_version"], POLICY_VERSION)
        for c in res_both.contributions:
            self.assertIn("normalized_base_weight", c)
            self.assertIn("confidence_adjusted_weight", c)

        # Case B: A7_OVERLOAD absent -> A4_HAZARD normalizes to EXACTLY 1.0
        res_one = fusion.fuse(
            [ModuleEvidence("A4_HAZARD", score=0.4, confidence=0.8, round_no=11)],
            round_no=11,
            require_critical=False,
            require_fresh_metadata=True,
        )
        self.assertEqual(res_one.normalized_base_weights, {"A4_HAZARD": 1.0})
        self.assertEqual(res_one.weights_used, {"A4_HAZARD": 1.0})
        self.assertAlmostEqual(res_one.action_score, 0.4, places=6)
        self.assertIn("A7_OVERLOAD", [m["module_id"] for m in res_one.manifest["missing"]])
        self.assertEqual(res_one.critical_missing_modules, ["A7_OVERLOAD"])

    def test_06_stale_future_and_missing_critical_block_decision_eligible(self):
        fusion = ModuleFusion({"enabled": True, "shadow_mode": False, "weights": dict(DEFAULT_WEIGHTS)})
        res = fusion.fuse(
            [
                ModuleEvidence("A1_SPELL", score=0.6, confidence=0.9, round_no=20),
                ModuleEvidence("A4_HAZARD", score=0.2, confidence=0.8, round_no=15),  # stale
                ModuleEvidence("A7_OVERLOAD", score=0.2, confidence=0.8, round_no=25),  # future lookahead
            ],
            round_no=20,
            require_critical=True,
            require_fresh_metadata=True,
        )
        self.assertIn("A4_HAZARD", [s["module_id"] for s in res.manifest["stale"]])
        self.assertIn("A7_OVERLOAD", [r["module_id"] for r in res.manifest["rejected"]])
        self.assertTrue(res.critical_missing)
        self.assertEqual(res.critical_missing_modules, ["A4_HAZARD", "A7_OVERLOAD"])
        self.assertFalse(res.decision_eligible)
        self.assertTrue(res.veto)
        self.assertIn("missing_critical_evidence", res.veto_reason)

        # decision_fusion_packet must ALSO block even when fusion_live_enabled=True
        live_pol = IntelligencePolicy(fusion_live_enabled=True, require_critical_evidence=True)
        pkt = decision_fusion_packet(res.to_dict(), live_pol, expected_round=20, target_round=21)
        self.assertFalse(pkt["enabled"])
        self.assertIn("fusion_decision_ineligible", pkt["reason"])

    def test_07_persisted_weights_file_strict_validation_zero_partial_mutation(self):
        fusion = ModuleFusion({"enabled": True, "shadow_mode": True, "weights": dict(DEFAULT_WEIGHTS)})
        orig = dict(fusion.weights)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "fusion_weights.json")

            bad_cases = [
                ("corrupt_json", "{not-json"),
                ("wrong_version", json.dumps(_signed_weights_payload(dict(DEFAULT_WEIGHTS), schema_version=1))),
                ("bad_checksum", json.dumps({**_signed_weights_payload(dict(DEFAULT_WEIGHTS)), "checksum": "0" * 64})),
                ("unknown_id", json.dumps(_signed_weights_payload({**dict(DEFAULT_WEIGHTS), "A88_BAD": 0.05}))),
                ("unwired_id", json.dumps(_signed_weights_payload({**dict(DEFAULT_WEIGHTS), "A6_WHALE": 0.05}))),
                ("negative_weight", json.dumps(_signed_weights_payload({**dict(DEFAULT_WEIGHTS), "A1_SPELL": -0.1}))),
                ("non_unit_sum", json.dumps(_signed_weights_payload({k: v * 1.1 for k, v in DEFAULT_WEIGHTS.items()}))),
            ]
            for label, content in bad_cases:
                Path(p).write_text(content, encoding="utf-8")
                ok = fusion._load_weights_file(p)
                self.assertFalse(ok, f"Expected rejection for {label}")
                self.assertIsNotNone(fusion.last_weights_load_error)
                self.assertEqual(fusion.weights, orig, f"Partial mutation detected for {label}")

            # Non-finite JSON value (NaN)
            ok_nan, errs_nan, _ = validate_persisted_weights_payload({
                "schema_version": WEIGHTS_SCHEMA_VERSION,
                "weights": {**dict(DEFAULT_WEIGHTS), "A1_SPELL": float("nan")},
                "checksum": "ignored",
            })
            self.assertFalse(ok_nan)
            self.assertTrue(any("non_numeric_or_non_finite_weight" in e for e in errs_nan))

            # Valid checksummed file loads cleanly
            good_w = dict(DEFAULT_WEIGHTS)
            good_w["A4_HAZARD"] = 0.16
            good_w["A5_TRAJECTORY"] = 0.09
            Path(p).write_text(json.dumps(_signed_weights_payload(good_w)), encoding="utf-8")
            self.assertTrue(fusion._load_weights_file(p))
            self.assertAlmostEqual(fusion.weights["A4_HAZARD"], 0.16, places=6)
            self.assertIsNone(fusion.last_weights_load_error)

            # Validator flags corrupt persisted overlay as CFG-FUS-009 ERROR
            Path(p).write_text("{corrupt", encoding="utf-8")
            rep = validate_config(_base_valid_cfg(), source_path="test.yaml", weights_path=p)
            self.assertIn("CFG-FUS-009", {f.finding_id for f in rep.findings if f.severity == "ERROR"})

    def test_08_validator_emits_hard_errors_for_all_fusion_violations(self):
        # Unknown ID + negative/non-finite weight + missing critical + empty active set
        c1 = _base_valid_cfg()
        c1["intelligence"]["fusion"]["weights"] = {"A99_UNK": 1.0}
        r1 = validate_config(c1)
        e1 = {f.finding_id for f in r1.findings if f.severity == "ERROR"}
        self.assertTrue({"CFG-FUS-004", "CFG-FUS-006", "CFG-FUS-007"}.issubset(e1))

        # Non-finite weight
        c2 = _base_valid_cfg()
        c2["intelligence"]["fusion"]["weights"]["A1_SPELL"] = float("inf")
        r2 = validate_config(c2)
        self.assertIn("CFG-FUS-005", {f.finding_id for f in r2.findings if f.severity == "ERROR"})

        # Zero weight
        c3 = _base_valid_cfg()
        c3["intelligence"]["fusion"]["weights"]["A1_SPELL"] = 0.0
        r3 = validate_config(c3)
        self.assertIn("CFG-FUS-005", {f.finding_id for f in r3.findings if f.severity == "ERROR"})

        # Shadow/live mismatch
        c4 = _base_valid_cfg()
        c4["intelligence"]["fusion"]["apply_to_decision"] = True
        c4["intelligence"]["online_learning"]["shadow_mode"] = False
        r4 = validate_config(c4)
        self.assertIn("CFG-FUS-008", {f.finding_id for f in r4.findings if f.severity == "ERROR"})

    def test_09_shadow_non_interference_and_offline_producer_to_decision_trace(self):
        cfg = copy.deepcopy(_base_valid_cfg())
        policy = IntelligencePolicy.from_config(cfg)
        self.assertFalse(policy.fusion_live_enabled)
        self.assertTrue(policy.require_critical_evidence)

        fusion = ModuleFusion(cfg["intelligence"]["fusion"])
        gm = GapMarkovTracker()
        tr = TailRenewalTracker()
        for r, cv in enumerate([1.2, 1.5, 1.1, 2.8, 1.4, 12.0], start=1):
            gm.update(cv, round_no=r)
            tr.update(cv, round_no=r)

        cur_round = 6
        evs = [
            fusion.evidence_from_spell({"score": -0.9, "confidence": 0.95, "round_no": cur_round}),
            fusion.evidence_from_nro({"p_ge_2x": 0.1, "mae": 0.02, "round_no": cur_round}),
            fusion.evidence_from_hazard({"hazard_level": "CRITICAL", "capital_coverage_ratio": 0.8, "round_no": cur_round}),
            fusion.evidence_from_trajectory({"state": "CRITICAL", "risk_score": 0.95, "round_no": cur_round}),
            fusion.evidence_from_overload({"score": 0.95, "threshold": 0.85, "cluster": True, "round_no": cur_round}),
        ]
        for ev in gm.as_evidences():
            ev.round_no = cur_round
            evs.append(ev)
        for ev in tr.as_evidences():
            ev.round_no = cur_round
            evs.append(ev)

        res = fusion.fuse(
            evs,
            round_no=cur_round,
            event_id="seq-6|tgt-7",
            policy=policy,
            require_critical=policy.require_critical_evidence,
            require_fresh_metadata=True,
        )
        self.assertEqual(len(res.contributing_modules), 8)
        self.assertTrue(res.decision_eligible)  # all critical wired producers present & fresh
        self.assertTrue(res.veto)  # raw shadow result saw critical hazard/overload
        self.assertEqual(res.operating_mode, "SHADOW")
        self.assertAlmostEqual(sum(res.normalized_base_weights.values()), 1.0, places=6)

        # Boundary gate isolates shadow fusion completely from live decision/CRA/T-M/stake
        pkt = decision_fusion_packet(res.to_dict(), policy, expected_round=cur_round, target_round=cur_round + 1)
        self.assertFalse(pkt["enabled"])
        self.assertEqual(pkt["reason"], "fusion_shadow_only")
        self.assertFalse(pkt["veto"])
        self.assertIsNone(pkt["p_hat"])

        cra = CapitalRiskAuthority({"enabled": True, "shadow_mode": False})
        d_base = cra.evaluate({"balance": 1000.0, "drawdown_pct": 0.05, "proposed_stake": 11.0, "fusion": None})
        d_shad = cra.evaluate({"balance": 1000.0, "drawdown_pct": 0.05, "proposed_stake": 11.0, "fusion": pkt})
        self.assertEqual(d_base.max_stake, d_shad.max_stake)
        self.assertEqual(d_base.risk_level, d_shad.risk_level)

        tm_pol = AuthoritativeTMPolicy(base_T=5, base_M=11, hist_max_cold=15)
        tm_dec = tm_pol.reconcile(proposals=[], current_T=5, current_M=11, active_sequence=False)
        self.assertEqual((tm_dec.final_T, tm_dec.final_M), (5, 11))


if __name__ == "__main__":
    unittest.main(verbosity=2)
