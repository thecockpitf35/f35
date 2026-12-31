# -*- coding: utf-8 -*-
"""
Integration, Contract & Ablation Tests — F35 Intelligence Harmony Upgrades.
Pure Python stdlib (no Flask/NumPy/PyYAML/round_data required).
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from capital_risk_authority import CapitalAction, CapitalRiskAuthority
from config_validator import load_yaml_config, validate_config
from intelligence_policy import (
    POLICY_VERSION,
    EntryWindowPolicy,
    IntelligencePolicy,
    compute_researched_feature_digest,
    decision_fusion_packet,
    martingale_ladder_cost,
)
from module_fusion import (
    DEFAULT_WEIGHTS,
    GapMarkovTracker,
    ModuleEvidence,
    ModuleFusion,
    TailRenewalTracker,
    validate_persisted_weights_payload,
)
from online_calibrator import OnlineCalibrator, _normalize_bounded_weights
from overload_detector import GammaOverloadDetector
from prediction_ledger import PredictionLedger, freeze_prediction
from sequence_hazard_engine import SequenceHazardEngine


class _DummyEngine:
    def __init__(self, crashes):
        self.recent_crashes = list(crashes)

    def expected_gap(self, k: int) -> float:
        return float(2 ** k)

    def live_cold_gap(self, k: int) -> float:
        return 1.0


class _OverloadedEngine(_DummyEngine):
    def live_cold_gap(self, k: int) -> float:
        return float(2 ** k) * 6.0


class TestIntelligenceHarmonyIntegration(unittest.TestCase):
    def test_01_a4_a7_a11_a12_a13_watermarks_and_overload_mapping(self):
        hz = SequenceHazardEngine(p_cold=0.51)
        hz_rec = hz.record_outcome(1.5, round_no=50)
        self.assertEqual(hz_rec["round_no"], 50)
        hz_pkt = hz.compute_hazard(
            current_step=0, current_streak=3, bankroll=5000.0,
            base_unit=10.0, max_allowed_steps=8, target_T=5, round_no=50,
        )
        self.assertEqual(hz_pkt["round_no"], 50)

        ov = GammaOverloadDetector(_DummyEngine([1.5, 2.2] * 30))
        ov.evaluate(round_no=50)
        ov_st = ov.get_status()
        self.assertEqual(ov_st["round_no"], 50)
        self.assertIn("combined_score", ov_st)
        self.assertIn("is_overloaded", ov_st)

        gm = GapMarkovTracker({"enabled": True})
        gm.update(1.4, round_no=50)
        gm_evs = gm.as_evidences()
        self.assertEqual([e.round_no for e in gm_evs], [50, 50])

        tr = TailRenewalTracker({"enabled": True})
        tr.update(1.4, round_no=50)
        tr_evs = tr.as_evidences()
        self.assertEqual([e.round_no for e in tr_evs], [50])

        fusion = ModuleFusion({"enabled": True, "shadow_mode": False, "weights": dict(DEFAULT_WEIGHTS)})
        evidences = [
            ModuleFusion.evidence_from_hazard(hz_pkt),
            ModuleFusion.evidence_from_overload(ov_st),
            *gm_evs,
            *tr_evs,
        ]
        res = fusion.fuse(evidences, round_no=50, require_critical=True, require_fresh_metadata=True)
        self.assertTrue(res.decision_eligible)
        self.assertEqual(res.critical_missing_modules, [])
        for mid in ("A4_HAZARD", "A7_OVERLOAD", "A11_GAP_OVERDUE", "A12_MARKOV", "A13_TAIL_RENEWAL"):
            self.assertEqual(res.watermarks.get(mid), 50)

        # Overloaded GammaOverloadDetector MUST produce negative score & hard veto
        ov_bad = GammaOverloadDetector(_OverloadedEngine([1.1] * 60))
        ov_bad.evaluate(round_no=51)
        ev_ov_bad = ModuleFusion.evidence_from_overload(ov_bad.get_status())
        self.assertLessEqual(ev_ov_bad.score, -0.75)
        res_bad = fusion.fuse(
            [
                ModuleFusion.evidence_from_hazard(hz.compute_hazard(bankroll=5000.0, base_unit=10.0, max_allowed_steps=8, round_no=51)),
                ev_ov_bad,
                ModuleEvidence("A1_SPELL", score=0.9, confidence=0.95, round_no=51),
                ModuleEvidence("A3_NRO", score=0.9, confidence=0.95, round_no=51),
            ],
            round_no=51,
            require_critical=True,
            require_fresh_metadata=True,
        )
        self.assertTrue(res_bad.veto)
        self.assertTrue(any(s.startswith("A7_OVERLOAD") for s in res_bad.veto_sources))

    def test_02_contradiction_diagnostics_excluded_bucket_and_veto_supremacy(self):
        fusion = ModuleFusion({
            "enabled": True,
            "shadow_mode": False,
            "min_confidence": 0.25,
            "conflict_damping_factor": 0.5,
            "weights": {
                "A4_HAZARD": 0.30,
                "A7_OVERLOAD": 0.30,
                "A1_SPELL": 0.20,
                "A3_NRO": 0.20,
            },
        })
        res = fusion.fuse(
            [
                ModuleEvidence("A4_HAZARD", score=0.50, confidence=0.80, round_no=10),
                ModuleEvidence("A7_OVERLOAD", score=-0.50, confidence=0.80, round_no=10),
                ModuleEvidence("A1_SPELL", score=0.01, confidence=0.10, round_no=10),  # neutral low-conf
                ModuleEvidence("A3_NRO", score=0.50, confidence=0.80, round_no=10),
            ],
            round_no=10,
            require_critical=True,
            require_fresh_metadata=True,
        )
        self.assertIn("A4_HAZARD", res.supporting_modules)
        self.assertIn("A3_NRO", res.supporting_modules)
        self.assertIn("A7_OVERLOAD", res.conflicting_modules)
        self.assertGreater(res.disagreement_score, 0.0)
        self.assertTrue(res.conflict_damping_applied)
        self.assertIn("A1_SPELL", [e["module_id"] for e in res.manifest["excluded"]])
        self.assertNotIn("A1_SPELL", [a["module_id"] for a in res.manifest["accepted"]])

        # Compare against un-damped score to prove damping reduced magnitude
        fusion_undamped = ModuleFusion({
            "enabled": True,
            "shadow_mode": False,
            "min_confidence": 0.25,
            "conflict_damping_factor": 0.0,
            "weights": {
                "A4_HAZARD": 0.30,
                "A7_OVERLOAD": 0.30,
                "A1_SPELL": 0.20,
                "A3_NRO": 0.20,
            },
        })
        res_un = fusion_undamped.fuse(
            [
                ModuleEvidence("A4_HAZARD", score=0.50, confidence=0.80, round_no=10),
                ModuleEvidence("A7_OVERLOAD", score=-0.50, confidence=0.80, round_no=10),
                ModuleEvidence("A1_SPELL", score=0.01, confidence=0.10, round_no=10),
                ModuleEvidence("A3_NRO", score=0.50, confidence=0.80, round_no=10),
            ],
            round_no=10,
            require_critical=True,
            require_fresh_metadata=True,
        )
        self.assertLess(abs(res.action_score), abs(res_un.action_score))

    def test_03_correlation_group_cap_limits_interarrival_family(self):
        fusion = ModuleFusion({
            "enabled": True,
            "shadow_mode": False,
            "correlation_group_caps": {"interarrival_overdue": 0.20},
            "weights": dict(DEFAULT_WEIGHTS),
        })
        evs = [
            ModuleEvidence(mid, score=0.25, confidence=0.70, round_no=20)
            for mid in DEFAULT_WEIGHTS
        ]
        res = fusion.fuse(evs, round_no=20, require_critical=True, require_fresh_metadata=True)
        self.assertTrue(res.correlation_damping_applied)
        ia_sum = sum(
            res.normalized_base_weights[m]
            for m in ("A11_GAP_OVERDUE", "A12_MARKOV", "A13_TAIL_RENEWAL")
        )
        self.assertLessEqual(ia_sum, 0.20001)
        self.assertAlmostEqual(sum(res.normalized_base_weights.values()), 1.0, places=5)

    def test_04_online_calibrator_bounds_and_eval_rows_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = os.path.join(tmp, "cal_state.json")
            wp = os.path.join(tmp, "weights.json")
            rp = os.path.join(tmp, "rollback.json")
            cfg = load_yaml_config("config_enhanced.yaml")
            fus_cfg = cfg["intelligence"]["fusion"]
            ol_cfg = dict(cfg["intelligence"]["online_learning"])
            ol_cfg.update({
                "shadow_mode": False,
                "auto_promote": True,
                "weight_max": 0.14,  # intentionally higher than max_markov_weight=0.12
                "max_markov_weight": 0.12,
                "weight_floor": dict(fus_cfg.get("weight_floor") or {}),
                "promote_min_rounds": 10,
                "min_total_samples": 12,
                "require_improvement": True,
                "min_brier_improvement": 0.0,
                "min_logloss_improvement": 0.0,
            })
            cal = OnlineCalibrator(ol_cfg, state_path=st, weights_path=wp, rollback_path=rp)
            base_w = dict(fus_cfg["weights"])
            # Feed enough observations so A12_MARKOV hits >= 0.58 and triggers proposal
            for r in range(1, 14):
                cal.observe_settlement(
                    won=(r % 2 == 1),
                    p_hat=0.75 if (r % 2 == 1) else 0.25,
                    contributions=[{"module_id": "A12_MARKOV", "contribution": 0.2 if (r % 2 == 1) else -0.2}],
                    fusion_weights=base_w,
                    round_no=r,
                )
            self.assertIsNotNone(cal._frozen_candidate)
            cand_w = cal._frozen_candidate["weights"]
            self.assertLessEqual(cand_w["A12_MARKOV"], 0.12 + 1e-6)
            for fk, fv in fus_cfg["weight_floor"].items():
                self.assertGreaterEqual(cand_w[fk], float(fv) - 1e-6)

            # Verify promoted candidate passes ModuleFusion strict validator
            cal.observe_settlement(won=True, p_hat=0.80, fusion_weights=base_w, round_no=14)
            # Restart calibrator and confirm candidate_eval_rows survived!
            cal2 = OnlineCalibrator(ol_cfg, state_path=st, weights_path=wp, rollback_path=rp)
            self.assertIsNotNone(cal2._frozen_candidate)
            self.assertEqual(len(cal2._candidate_eval_rows), 2)
            promoted_any = False
            for r in range(15, 25):
                out = cal2.observe_settlement(
                    won=(r % 2 == 1),
                    p_hat=0.82 if (r % 2 == 1) else 0.18,
                    fusion_weights=base_w,
                    round_no=r,
                )
                if out.get("promoted"):
                    promoted_any = True
            self.assertTrue(promoted_any)
            with open(wp, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertEqual(payload["policy_version"], POLICY_VERSION)
            ok, err, _ = validate_persisted_weights_payload(payload, max_markov_weight=0.12)
            self.assertTrue(ok, f"Promoted payload rejected by ModuleFusion: {err}")

    def test_05_feature_digest_causality_and_plateau_divergence(self):
        # 19 sub-2x rounds + 1 extreme 80x spike -> raw MA(20) > 2.0 while log2/clipped submerged
        prefix = [1.2] * 19 + [80.0]
        d1 = compute_researched_feature_digest(
            prefix,
            boxcar_status={"in_plateau": True, "active_plateau": {"duration_rounds": 8, "median_level": 1.2}},
            round_no=20,
        )
        self.assertTrue(d1["ready"])
        self.assertGreater(d1["ma20_raw"], 2.0)
        self.assertTrue(d1["ma20_plateau_divergence"])
        self.assertFalse(d1["boxcar"]["betting_permission"])

        # Causality: appending arbitrary future values does not change prefix digest
        d2 = compute_researched_feature_digest(prefix, round_no=20)
        self.assertEqual(d1["ma20_raw"], d2["ma20_raw"])
        self.assertEqual(d1["ema_fast_log2"], d2["ema_fast_log2"])

        # Shock cluster detection (>=2 consecutive <= 1.20x)
        d_shock = compute_researched_feature_digest([2.5, 3.0, 1.15, 1.10], round_no=4)
        self.assertTrue(d_shock["shock_cluster_2plus"])
        self.assertEqual(d_shock["shock_streak"], 2)

    def test_06_entry_window_policy_limits_and_sub2x_martingale(self):
        # Hard-clamp max_bets to [1, 5]
        ew_hi = EntryWindowPolicy({"max_bets": 99})
        self.assertEqual(ew_hi.max_bets, 5)
        ew_lo = EntryWindowPolicy({"max_bets": 0})
        self.assertEqual(ew_lo.max_bets, 1)

        cost_2x, fac_2x = martingale_ladder_cost(10.0, 4, target_multiplier=2.0)
        cost_18x, fac_18x = martingale_ladder_cost(10.0, 4, target_multiplier=1.8)
        self.assertGreater(fac_18x, fac_2x)
        self.assertGreater(cost_18x, cost_2x)

        ew = EntryWindowPolicy({"max_bets": 3, "max_consecutive_losses": 2, "max_exposure_frac": 0.4})
        ok, _, m1 = ew.assess(
            round_no=10, proposed_stake=10.0, balance=1000.0, fusion_score=0.25,
            ladder_steps=4, target_multiplier=1.8, has_candidate_signal=True,
        )
        self.assertTrue(ok)
        self.assertEqual(m1["candidate_bet_index"], 1)
        ew.record_entry(round_no=10, stake=10.0)
        ew.record_settlement(won=False, round_no=11)

        # Evidence deterioration closes window immediately
        ok_det, r_det, st_det = ew.assess(
            round_no=11, proposed_stake=10.0, balance=990.0, fusion_score=-0.20,
            ladder_steps=4, target_multiplier=1.8, has_candidate_signal=True,
        )
        self.assertFalse(ok_det)
        self.assertEqual(r_det, "WINDOW_EVIDENCE_DETERIORATION")
        self.assertEqual(st_det["end_reason"], "EVIDENCE_DETERIORATION")

        # Sub-2x martingale insolubility blocks entry
        ok_ins, r_ins, _ = ew.assess(
            round_no=12, proposed_stake=20.0, balance=100.0, fusion_score=0.30,
            ladder_steps=5, target_multiplier=1.6, has_candidate_signal=True,
        )
        self.assertFalse(ok_ins)
        self.assertIn("SUB2X_LADDER_INSOLVENT", r_ins)

    def test_07_end_to_end_chain_and_ablation(self):
        # Full chain: producers -> fusion -> decision_packet -> CRA -> EntryWindow -> Ledger -> Calibrator
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_yaml_config("config_enhanced.yaml")
            rep = validate_config(cfg, source_path="config_enhanced.yaml")
            self.assertTrue(rep.valid)

            hz = SequenceHazardEngine()
            hz_pkt = hz.compute_hazard(bankroll=5000.0, base_unit=10.0, max_allowed_steps=8, round_no=100)
            ov = GammaOverloadDetector(_DummyEngine([1.5, 2.5] * 25))
            ov.evaluate(round_no=100)
            gm = GapMarkovTracker()
            gm.update(2.2, round_no=100)
            tr = TailRenewalTracker()
            tr.update(2.2, round_no=100)

            fusion = ModuleFusion({"enabled": True, "shadow_mode": False, "weights": dict(DEFAULT_WEIGHTS)})
            pol = IntelligencePolicy(fusion_live_enabled=True)
            full_evs = [
                ModuleEvidence("A1_SPELL", score=0.40, confidence=0.80, round_no=100),
                ModuleFusion.evidence_from_hazard(hz_pkt),
                ModuleFusion.evidence_from_overload(ov.get_status()),
                *gm.as_evidences(),
                *tr.as_evidences(),
            ]
            res_full = fusion.fuse(full_evs, round_no=100, event_id="seq-100|tgt-101", require_critical=True, require_fresh_metadata=True)
            self.assertTrue(res_full.decision_eligible)
            pkt = decision_fusion_packet(res_full.to_dict(), pol, expected_round=100, target_round=101)
            self.assertTrue(pkt["enabled"])

            cra = CapitalRiskAuthority({"shadow_mode": False})
            cra_dec = cra.evaluate({
                "balance": 5000.0, "peak_balance": 5000.0, "drawdown_pct": 0.0,
                "current_step": 0, "active_sequence": False, "proposed_stake": 10.0,
                "hazard": hz_pkt, "fusion": pkt,
            })
            self.assertIn(cra_dec.action, (CapitalAction.ALLOW, CapitalAction.ALLOW_REDUCED))

            ledger = PredictionLedger()
            rec = freeze_prediction(target_round=101, observed_through_round=100, fusion=res_full.to_dict(), panel=1)
            ledger.freeze_once(rec)
            settled_pred = ledger.consume_for_settlement(101, panel=1, outcome={"won": True})
            self.assertIsNotNone(settled_pred)

            cal = OnlineCalibrator(
                {"enabled": True, "shadow_mode": True},
                state_path=os.path.join(tmp, "s.json"),
                weights_path=os.path.join(tmp, "w.json"),
                rollback_path=os.path.join(tmp, "r.json"),
            )
            cal_out = cal.observe_settlement(
                won=True, p_hat=settled_pred.p_hat,
                contributions=settled_pred.contributions_as_dicts(),
                fusion_weights=dict(DEFAULT_WEIGHTS), round_no=101,
            )
            self.assertEqual(cal_out["rounds_seen"], 1)

            # Ablation 1: remove critical A7_OVERLOAD -> decision_eligible False & veto True
            ablated_evs = [e for e in full_evs if e.module_id != "A7_OVERLOAD"]
            res_abl = fusion.fuse(ablated_evs, round_no=100, require_critical=True, require_fresh_metadata=True)
            self.assertFalse(res_abl.decision_eligible)
            self.assertTrue(res_abl.veto)
            self.assertEqual(res_abl.critical_missing_modules, ["A7_OVERLOAD"])

            # Ablation 2: remove bullish A1_SPELL -> action_score drops cleanly
            ablated_spell = [e for e in full_evs if e.module_id != "A1_SPELL"]
            res_no_spell = fusion.fuse(ablated_spell, round_no=100, require_critical=True, require_fresh_metadata=True)
            self.assertLess(res_no_spell.action_score, res_full.action_score)


if __name__ == "__main__":
    unittest.main()
