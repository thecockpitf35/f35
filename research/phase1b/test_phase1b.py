"""Comprehensive non-vacuous unit tests for Phase 1B (Round 1 + Round 2 fixes D-01..D-25)."""

from __future__ import annotations

import argparse
import math
import random
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backbone_guardian import TriangleShadowScorer
from triangle_acd import DeepColdRadar, TriangleACDController

from research.phase1b.analyses import (
    REQUIRED_ACD_STATE_KEYS,
    _simulate_turbo_window,
    apply_global_multiplicity,
    build_turbo_ladder,
    build_verdicts,
    exact_window_depth_loss_prob,
    render_report_md,
    run_parity_checks,
    run_section_b,
    run_section_c,
    run_section_d,
    run_section_e,
    run_section_f,
    run_section_g,
)
from research.phase1b.data_loader import (
    _open_sqlite_readonly,
    audit_raw_rows,
    compare_available_sources,
    filter_rounds_live_only,
    generate_memoryless_rounds,
    load_and_audit_rounds,
)
from research.phase1b.indicators import compute_all_indicators
from research.phase1b.patterns import (
    CANONICAL_18_PATTERNS,
    build_three_series,
    evaluate_swing_high_take_profit,
    scan_causal_patterns_for_series,
)
from research.phase1b.run_phase1b import run_pipeline
from research.phase1b.stats_core import (
    apply_pass_rule,
    chi2_sf,
    evaluate_signal_stats,
    norm_cdf,
    norm_ppf,
)


class TestPhase1BRound2(unittest.TestCase):
    # --- Item 1: apply_pass_rule must NOT reject profitable-looking signals via MDE ---
    def test_pass_rule_mde_regression_and_beats_baseline_not_breakeven(self) -> None:
        # 300-test family: 52% at n=2500 and 53% at n=3000 MUST be 'inconclusive', NOT 'rejected'!
        r_52 = evaluate_signal_stats("p52_n2500", hits=1300, n=2500, baseline_p=0.485, target_mult=2.0)
        r_53 = evaluate_signal_stats("p53_n3000", hits=1590, n=3000, baseline_p=0.485, target_mult=2.0)
        # Beats baseline (0.485) strongly, yet BELOW break-even (0.500) -> MUST NOT pass!
        r_mid = evaluate_signal_stats("beats_base_not_be", hits=4940, n=10000, baseline_p=0.485, target_mult=2.0)
        # Clearly below break-even (upper bound <= 0.500) -> MUST be rejected!
        r_bad = evaluate_signal_stats("clearly_bad", hits=400, n=1000, baseline_p=0.485, target_mult=2.0)
        # Clearly above break-even even in 300-test family -> PASS
        r_good = evaluate_signal_stats("clearly_good", hits=1200, n=2000, baseline_p=0.485, target_mult=2.0)
        # Tiny sample -> inconclusive
        r_tiny = evaluate_signal_stats("tiny", hits=5, n=12, baseline_p=0.485, target_mult=2.0)

        fam = [r_52, r_53, r_mid, r_bad, r_good, r_tiny]
        apply_pass_rule(fam, family_size=300)

        self.assertEqual(r_52["status"], "inconclusive")
        self.assertGreater(r_52["corr_wilson_hi"], 0.5)
        self.assertEqual(r_53["status"], "inconclusive")
        self.assertGreater(r_53["corr_wilson_hi"], 0.5)

        self.assertFalse(r_mid["passed"])
        self.assertGreater(r_mid["hit_rate"], r_mid["baseline_p"])
        self.assertLess(r_mid["hit_rate"], r_mid["breakeven"])
        self.assertNotEqual(r_mid["status"], "PASS")

        self.assertTrue(r_bad["abstain_candidate"])
        self.assertEqual(r_bad["status"], "rejected")
        self.assertEqual(r_good["status"], "PASS")
        self.assertEqual(r_tiny["status"], "inconclusive")

    # --- Item 2: Parity checks base_u, 100% round coverage, full ladder, and aborts on failure ---
    def test_parity_checks_full_coverage_and_abort_on_failure(self) -> None:
        rs = generate_memoryless_rounds(120, seed=7)
        par = run_parity_checks(rs)
        self.assertTrue(par["all_ok"])
        self.assertEqual(par["acd_base_u"], par["expected_base_u"])
        self.assertEqual(par["acd_base_u"], 11.0)  # config_enhanced.yaml:46 start_bet_amount
        self.assertTrue(par["mirror_classifier_100pct_covered"])
        self.assertEqual(par["mirror_classifier_checked_rounds"], len(rs))
        self.assertEqual(par["mirror_classifier_mismatches"], 0)
        self.assertEqual(par["missing_acd_state_keys"], [])
        self.assertGreaterEqual(par["loss_free_checks_run"], 14)
        self.assertTrue(par["loss_free_stake_parity_ok"])

        # Confirm run_pipeline STOPS with exit code 3 if parity fails
        with tempfile.TemporaryDirectory() as td:
            args = argparse.Namespace(
                db=None, jsonl=None, repo_root=td, allow_source_mismatch=False,
                out_dir=td, seed=20261222, skip_patterns=True,
                self_check_synthetic=True, synthetic_n=200,
            )
            bad_par = dict(par)
            bad_par["all_ok"] = False
            bad_par["mirror_classifier_mismatches"] = 1
            with mock.patch("research.phase1b.run_phase1b.run_parity_checks", return_value=bad_par):
                rc = run_pipeline(args)
            self.assertEqual(rc, 3)

    # --- Item 3: Combined method keys exist on real TriangleACDController.get_state() ---
    def test_required_acd_state_keys_present(self) -> None:
        ctrl = TriangleACDController(base_T=5, base_M=11, base_u=11.0)
        st = ctrl.get_state()
        for key in REQUIRED_ACD_STATE_KEYS:
            self.assertIn(key, st, f"Missing required key {key!r} on TriangleACDController.get_state()")

    # --- Item 4: Positive & negative controls run through FULL Section E path ---
    def test_controls_full_section_e_assertions(self) -> None:
        rs = generate_memoryless_rounds(1500, seed=101, p_ge_2=0.485)
        sf = run_section_f(rs, seed=101, include_patterns=True, n_seeds=1)
        # Negative controls: 0 false break-even passes
        self.assertEqual(sf["negative_control_shuffled_multiseed"]["total_passed_breakeven_fp"], 0)
        self.assertEqual(sf["negative_control_memoryless_sim"]["passed_breakeven_gate"], 0)
        # Positive controls ran through FULL Section E (family size > 100, NOT family-of-1!)
        lg_cold = sf["positive_control_cold_depth_multiseed"]["large_0.620"]
        self.assertGreater(lg_cold["mean_family_size"], 50)
        self.assertTrue(lg_cold["include_patterns"])
        lg_pat = sf["positive_control_planted_double_bottom_multiseed"]["large_0.650"]
        self.assertGreater(lg_pat["mean_family_size"], 50)
        self.assertEqual(lg_pat["detected_pass_count"], 1)
        self.assertIn("medium_0.560", sf["positive_control_planted_double_bottom_multiseed"])

    # --- Item 5: Turbo trigger on final round without bet does NOT open (8.40%, not 8.56%) ---
    def test_turbo_end_of_session_trigger_matches_8_40pct(self) -> None:
        theo = exact_window_depth_loss_prob(0.485, 1, 6, 20, 5)
        self.assertAlmostEqual(theo, 0.083956, places=4)

        stakes = build_turbo_ladder(100.0, 6, 1.95, "plain_doubling")
        self.assertAlmostEqual(stakes[-1] * 1.95 - sum(stakes), -60.0, places=2)
        lf = build_turbo_ladder(100.0, 6, 1.95, "compute_loss_free_step_stake")
        self.assertGreaterEqual(lf[-1] * 1.95 - sum(lf), 100.0)

        # Deterministic check: miss ONLY on final round r=20 (no bet placed) -> 0 PnL, no bust!
        seg_last_only = [2.5] * 19 + [1.2] + [1.2] * 20
        pnl, bust, dd, trunc = _simulate_turbo_window(seg_last_only, 1, 6, 5, 2.0, stakes, start=0, r_len=20)
        self.assertEqual(pnl, 0.0)
        self.assertFalse(bust)
        self.assertEqual(dd, 0.0)
        self.assertFalse(trunc)

        # Deterministic check: miss on round 19 (opens) AND round 20 (bet 1 lost) -> finishes sequence & busts on 5 more losses!
        seg_enter_19 = [2.5] * 18 + [1.2] * 10
        pnl2, bust2, _, trunc2 = _simulate_turbo_window(seg_enter_19, 1, 6, 5, 2.0, stakes, start=0, r_len=20)
        self.assertTrue(bust2)
        self.assertEqual(pnl2, -sum(stakes))
        self.assertFalse(trunc2)

        # Monte Carlo check matches 8.40%
        rng = random.Random(2026)
        busts = 0
        trials = 5000
        for _ in range(trials):
            seg = [2.5 if rng.random() < 0.485 else 1.2 for _ in range(40)]
            _, b_flag, _, tr_flag = _simulate_turbo_window(seg, 1, 6, 5, 2.0, stakes, start=0, r_len=20)
            self.assertFalse(tr_flag)
            if b_flag:
                busts += 1
        emp = busts / float(trials)
        se = math.sqrt(theo * (1.0 - theo) / float(trials))
        self.assertLess(abs(emp - theo), 4.0 * se)

    # --- Items 6, 7, 8: Global multiplicity, sensitivity-only shortlist, REPORT.md completeness ---
    def test_global_multiplicity_and_report_tables(self) -> None:
        rs = generate_memoryless_rounds(1500, seed=101, p_ge_2=0.485)
        split = int(0.7 * len(rs))
        base = {T: sum(1 for r in rs if r.crash >= T) / len(rs) for T in (1.5, 1.95, 2.0, 3.0, 5.0, 10.0)}
        sec_a = audit_raw_rows([{"round_number": r.raw_round_number, "timestamp": r.ts_str, "crash_multiplier": r.crash, "integrity_status": "LIVE"} for r in rs])[1]
        sec_b = run_section_b(rs)
        sec_c = run_section_c(rs, split, base)
        sec_d = run_section_d(rs)
        sec_e = run_section_e(rs, split, base, include_patterns=False)
        gm = apply_global_multiplicity(sec_c, sec_e, alpha=0.05)

        self.assertEqual(gm["m_global"], sec_e["global_family_size"])
        self.assertGreater(gm["m_global"], sum(sec_e["n_tests_holdout_per_target"].values()))
        self.assertEqual(sec_e["shortlist_role"], "sensitivity_only")
        # Every Section C & E holdout record carries the global family size
        for tk in sec_c["acd_square_states"]["holdout"]:
            for rec in sec_c["acd_square_states"]["holdout"][tk]:
                self.assertEqual(rec["family_size_used"], gm["m_global"])
        for tk in sec_e["holdout"]:
            for rec in sec_e["holdout"][tk]:
                self.assertEqual(rec["family_size_used"], gm["m_global"])

        # Fake one PASS and one abstain to verify REPORT.md prints BOTH lists
        sec_e["holdout"]["2.0"][0]["passed"] = True
        sec_e["holdout"]["2.0"][0]["status"] = "PASS"
        gm["passed_signals"] = [sec_e["holdout"]["2.0"][0]]
        sec_e["holdout"]["2.0"][-1]["abstain_candidate"] = True
        gm["abstain_signals"] = [sec_e["holdout"]["2.0"][-1]]

        results = {
            "run_meta": {"data_label": "SYNTH", "seed": 101, "n_retained": len(rs), "split_idx": split, "non_live_policy": "LIVE_only_primary"},
            "parity_checks": run_parity_checks(rs),
            "global_multiplicity": gm,
            "non_live_sensitivity": None,
            "section_a": sec_a,
            "section_b": sec_b,
            "section_c": sec_c,
            "section_d": sec_d,
            "section_e": sec_e,
            "section_f": {
                "negative_control_shuffled_multiseed": {"n_seeds": 1, "mean_raw_fp_rate": 0.0, "total_passed_breakeven_fp": 0},
                "negative_control_memoryless_sim": {"passed_breakeven_gate": 0},
                "positive_control_cold_depth_multiseed": {"large_0.620": {"detected_pass_count": 1, "seeds_run": 1, "detection_rate": 1.0, "mean_cold3_holdout_rate": 0.62, "mean_family_size": 120}},
                "positive_control_planted_double_bottom_multiseed": {"large_0.650": {"detected_pass_count": 1, "seeds_run": 1, "detection_rate": 1.0, "mean_breakout_count": 80, "mean_hit_rate": 0.65, "mean_family_size": 120}},
                "positive_control_planted_double_bottom": {"detected_pass_count": 1, "seeds_run": 1, "detection_rate": 1.0, "mean_breakout_count": 80, "mean_hit_rate": 0.65, "mean_family_size": 120},
            },
            "section_g": run_section_g(rs, {1.95: base[1.95], 2.0: base[2.0]}),
        }
        results["verdicts"] = build_verdicts(results)
        md = render_report_md(results)
        self.assertIn("### Every PASS Signal", md)
        self.assertIn(sec_e["holdout"]["2.0"][0]["name"], md)
        self.assertIn("### Every Abstain Candidate", md)
        self.assertIn(sec_e["holdout"]["2.0"][-1]["name"], md)
        self.assertIn("Discovery Shortlist Holdout Results (`sensitivity_only`", md)
        self.assertIn("| Mean Net |", md)
        self.assertIn("patterns NOT tested", results["verdicts"]["E_patterns_and_indicators"]["summary"])

    # --- Item 9: Swing-high TP money terms + matched random baseline + pass rule ---
    def test_swing_high_tp_money_terms_and_random_baseline(self) -> None:
        walk = [0, 1, 2, 3, 2, 1, 0, 1, 2, 3, 4, 5, 4, 3, 4, 5, 6]
        tp = evaluate_swing_high_take_profit(walk, [i == 0 for i in range(len(walk))], k=2, horizon=10, unit_stake=100.0)
        for key in (
            "n_trades", "unit_stake", "total_money_pnl", "mean_money_pnl",
            "corr_ci_money_pnl", "random_baseline_mean_money_pnl",
            "diff_vs_random_money_pnl", "p_vs_random", "passed", "status",
        ):
            self.assertIn(key, tp)
        self.assertEqual(tp["unit_stake"], 100.0)
        self.assertIn(tp["status"], ("PASS", "rejected", "inconclusive"))

    # --- Items 10, 11, 12: Source mismatch stop, extra SQLite cols, exclusions, non-LIVE filter ---
    def test_exclusions_non_live_filter_and_source_mismatch_stop(self) -> None:
        raw = [
            {"round_number": 1, "timestamp": "2026-01-01 00:00:00", "crash_multiplier": 0.5, "integrity_status": "LIVE"},  # impossible < 1.0
            {"round_number": 2, "timestamp": "2026-01-01 00:00:18", "crash_multiplier": float("nan"), "integrity_status": "LIVE"},  # NaN
            {"round_number": 3, "timestamp": "2026-01-01 00:00:36", "crash_multiplier": None, "integrity_status": "LIVE"},  # missing
            {"round_number": 4, "timestamp": "2026-01-01 00:00:54", "crash_multiplier": 2.5, "server_round_id": "S1", "integrity_status": "LIVE"},
            {"round_number": 5, "timestamp": "2026-01-01 00:01:12", "crash_multiplier": 3.0, "server_round_id": "S1", "integrity_status": "LIVE"},  # dup server_id
            {"round_number": 6, "timestamp": "2026-01-01 00:01:30", "crash_multiplier": 1.8, "round_event_id": "E1", "integrity_status": "LIVE"},
            {"round_number": 7, "timestamp": "2026-01-01 00:01:48", "crash_multiplier": 1.9, "round_event_id": "E1", "integrity_status": "LIVE"},  # dup event_id
            {"round_number": 8, "timestamp": "2026-01-01 00:02:06", "crash_multiplier": 2.1, "integrity_status": "LIVE"},
            {"round_number": 8, "timestamp": "2026-01-01 00:02:06", "crash_multiplier": 2.1, "integrity_status": "LIVE"},  # dup tuple
            {"round_number": 9, "timestamp": "2026-01-01 00:02:24", "crash_multiplier": 1.5, "crash_detected_source": "recovery_salvage", "reconciled_gap": True},
        ]
        all_rs, sec_a = audit_raw_rows(raw)
        self.assertEqual(sec_a["exclusions"]["impossible_crash_lt_1_or_nan"], 2)
        self.assertEqual(sec_a["exclusions"]["missing_crash"], 1)
        self.assertEqual(sec_a["exclusions"]["duplicate_server_round_id"], 1)
        self.assertEqual(sec_a["exclusions"]["duplicate_round_event_id"], 1)
        self.assertEqual(sec_a["exclusions"]["duplicate_round_ts_crash_tuple"], 1)
        self.assertEqual(len(all_rs), 4)
        self.assertEqual(sec_a["flagged_non_live_retained"], 1)
        live_rs = filter_rounds_live_only(all_rs)
        self.assertEqual(len(live_rs), 3)
        self.assertTrue(all(not r.is_non_live for r in live_rs))

        # SQLite crash_detected_source + reconciled_gap + read-only + DB-vs-JSONL mismatch stop (exit 4)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dbp = root / "aviator_data.db"
            c = sqlite3.connect(dbp)
            c.execute(
                "CREATE TABLE rounds (round_number INTEGER, timestamp TEXT, crash_multiplier REAL, "
                "source TEXT, integrity_status TEXT, crash_detected_source TEXT, reconciled_gap INTEGER)"
            )
            c.execute("INSERT INTO rounds VALUES (1, '2026-01-01 00:00:00', 2.0, 'WS', 'LIVE', 'ws_live', 0)")
            c.execute("INSERT INTO rounds VALUES (2, '2026-01-01 00:00:18', 1.4, 'WS', '', 'recovery_salvage', 1)")
            c.commit()
            c.close()

            loaded, sa_db = load_and_audit_rounds(db_path=dbp)
            self.assertEqual(sa_db["source_counts_retained"], {"recovery_salvage": 1, "ws_live": 1})
            self.assertEqual(sa_db["flagged_non_live_retained"], 1)
            ro = _open_sqlite_readonly(dbp)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    ro.execute("INSERT INTO rounds VALUES (3, '2026-01-01 00:00:36', 2.0, 'WS', 'LIVE', 'ws_live', 0)")
            finally:
                ro.close()

            jl_dir = root / "round_data"
            jl_dir.mkdir()
            (jl_dir / "all_rounds.jsonl").write_text('{"round_number":1,"timestamp":"2026-01-01 00:00:00","crash_multiplier":2.0}\n', encoding="utf-8")
            cmp = compare_available_sources(root)
            self.assertTrue(cmp["counts_differ"])
            self.assertEqual(cmp["recommended_primary"], "sqlite")

            with mock.patch.dict("os.environ", {"F35_DB_PATH": "", "F35_ROUNDS_FILE": "", "AVIATOR_JSONL_PATH": ""}):
                args = argparse.Namespace(
                    db=None, jsonl=None, repo_root=str(root), allow_source_mismatch=False,
                    out_dir=str(root / "out"), seed=20261222, skip_patterns=True,
                    self_check_synthetic=False, synthetic_n=100,
                )
                rc = run_pipeline(args)
                self.assertEqual(rc, 4)

    # --- Item 12: Restored indicator look-ahead test (non-vacuous divergent futures) ---
    def test_indicators_nonvacuous_no_lookahead(self) -> None:
        rs = generate_memoryless_rounds(120, seed=77)
        cs_a = [r.crash for r in rs]
        cs_b = list(cs_a)
        for j in range(61, len(cs_b)):
            cs_b[j] = 100.0 if j % 2 == 0 else 1.0
        br = [r.is_gap_break for r in rs]
        vb_a = [r.total_bets for r in rs]
        vb_b = list(vb_a)
        pl_a = [r.player_count for r in rs]
        pl_b = list(pl_a)
        for j in range(61, len(cs_b)):
            vb_b[j] = 99999.0
            pl_b[j] = 9999.0

        ia = compute_all_indicators(cs_a, br, vb_a, pl_a)
        ib = compute_all_indicators(cs_b, br, vb_b, pl_b)
        for key in ("sma20", "bb_upper", "bb_lower", "rsi14", "macd", "macd_signal", "macd_hist", "vol_ma20", "plr_ma20"):
            self.assertEqual(ia[key][:61], ib[key][:61], f"Lookahead leak detected in indicator {key}")
            self.assertNotEqual(ia[key][61:], ib[key][61:], f"Vacuous test for indicator {key}")

    # --- Restored pattern & engine non-vacuous look-ahead + duplicate series + fire-once + stats ---
    def test_patterns_engines_series_and_math_primitives(self) -> None:
        self.assertEqual(len(CANONICAL_18_PATTERNS), 18)
        self.assertEqual(len(set(CANONICAL_18_PATTERNS)), 18)
        rs = generate_memoryless_rounds(180, seed=42)
        cs = [r.crash for r in rs]
        br = [r.is_gap_break for r in rs]
        s20 = build_three_series(cs, br, target_mult=2.0)
        self.assertNotIn("cumulative_flat_profit", s20)
        s195 = build_three_series(cs, br, target_mult=1.95)
        self.assertIn("cumulative_flat_profit", s195)
        self.assertNotEqual(s195["cumulative_winloss_walk"], s195["cumulative_flat_profit"])

        cs_mut = list(cs)
        for j in range(91, len(cs_mut)):
            cs_mut[j] = 100.0 if j % 2 == 0 else 1.0
        sa = build_three_series(cs, br, target_mult=2.0)["cumulative_winloss_walk"]
        sb = build_three_series(cs_mut, br, target_mult=2.0)["cumulative_winloss_walk"]
        for k in (2, 3, 5):
            ea, eb = {}, {}
            scan_causal_patterns_for_series(sa, br, k=k, hits_by_target={2.0: [0] * len(sa)}, on_active_callback=lambda idx, act, d=ea: d.__setitem__(idx, list(act)) if idx <= 90 else None)
            scan_causal_patterns_for_series(sb, br, k=k, hits_by_target={2.0: [0] * len(sb)}, on_active_callback=lambda idx, act, d=eb: d.__setitem__(idx, list(act)) if idx <= 90 else None)
            self.assertEqual(ea, eb)

        walk = [0, -1, -2, -3, -4, -5, -6, -5, -4, -3, -2, -3, -4, -5, -6, -5, -4, -3, -2, -1, 0, 1, 2, 3, 4]
        st_w, _ = scan_causal_patterns_for_series(walk, [i == 0 for i in range(len(walk))], k=2, hits_by_target={2.0: [0] * len(walk)})
        self.assertLessEqual(st_w[2.0]["bullish_double_bottom"][1], 1)

        # Production engines divergent-future causality
        ra = generate_memoryless_rounds(80, seed=55)
        rb = generate_memoryless_rounds(80, seed=55)
        for j in range(36, 80):
            r = rb[j]
            rb[j] = r.__class__(
                r.seq_idx, r.raw_round_number, r.ts_epoch, r.ts_str,
                50.0 if j % 2 == 0 else 1.01, 99999.0, 9999.0, True, True,
                r.gap_sec, r.is_gap_break, r.break_reason, r.segment_id,
                r.hour_utc, r.weekday_utc, r.month_utc, r.source, r.integrity_status, r.is_non_live,
            )

        def _trace(seq):
            acd = TriangleACDController(base_T=5, base_M=11, base_u=11.0)
            rad = DeepColdRadar(gap_censor_sec=180.0)
            sc = TriangleShadowScorer()
            tr, prev_s = [], None
            for i, r in enumerate(seq):
                tr.append((acd.get_state()["square_state"], prev_s["shadow_confidence"] if prev_s else None))
                dc = rad.observe(r.crash, i + 1, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec)
                acd.observe(r.crash, i + 1, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec, deep_cold_status=dc)
                prev_s = sc.observe_and_score(r.crash, i + 1, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec)
            return tr

        ta, tb = _trace(ra), _trace(rb)
        self.assertEqual(ta[:37], tb[:37])
        self.assertNotEqual(ta[37:], tb[37:])

        for p in (0.001, 0.025, 0.5, 0.975, 0.999):
            self.assertAlmostEqual(norm_cdf(norm_ppf(p)), p, places=7)
        self.assertAlmostEqual(chi2_sf(2.0, 2), math.exp(-1.0), places=9)


if __name__ == "__main__":
    unittest.main()
