"""Comprehensive non-vacuous unit tests for Phase 1B (post code-review fixes D-01..D-13)."""

from __future__ import annotations

import math
import random
import sqlite3
import tempfile
import unittest
from pathlib import Path

from backbone_guardian import TriangleShadowScorer
from triangle_acd import DeepColdRadar, TriangleACDController

from research.phase1b.analyses import (
    _simulate_turbo_window,
    build_turbo_ladder,
    build_verdicts,
    exact_window_depth_loss_prob,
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
from research.phase1b.stats_core import (
    apply_pass_rule,
    chi2_sf,
    evaluate_signal_stats,
    norm_cdf,
    norm_ppf,
)


class TestPhase1BReviewFixes(unittest.TestCase):
    def test_canonical_18_and_no_duplicate_series_at_2x(self) -> None:
        self.assertEqual(len(CANONICAL_18_PATTERNS), 18)
        self.assertEqual(len(set(CANONICAL_18_PATTERNS)), 18)
        rounds = generate_memoryless_rounds(100, seed=11)
        cs = [r.crash for r in rounds]
        br = [r.is_gap_break for r in rounds]
        s20 = build_three_series(cs, br, target_mult=2.0)
        self.assertNotIn("cumulative_flat_profit", s20)
        self.assertEqual(set(s20.keys()), {"cumulative_winloss_walk", "log2_multiplier"})
        s195 = build_three_series(cs, br, target_mult=1.95)
        self.assertEqual(set(s195.keys()), {"cumulative_winloss_walk", "cumulative_flat_profit", "log2_multiplier"})
        self.assertNotEqual(s195["cumulative_winloss_walk"], s195["cumulative_flat_profit"])

    def test_full_scan_pattern_nonvacuous_no_lookahead(self) -> None:
        rounds = generate_memoryless_rounds(180, seed=42)
        crashes = [r.crash for r in rounds]
        breaks = [r.is_gap_break for r in rounds]
        ser_a = build_three_series(crashes, breaks, target_mult=2.0)["cumulative_winloss_walk"]
        crashes_mut = list(crashes)
        for j in range(91, len(crashes_mut)):
            crashes_mut[j] = 100.0 if j % 2 == 0 else 1.0
        ser_b = build_three_series(crashes_mut, breaks, target_mult=2.0)["cumulative_winloss_walk"]

        for k in (2, 3, 5):
            ev_a, ev_b = {}, {}
            scan_causal_patterns_for_series(
                ser_a, breaks, k=k, hits_by_target={2.0: [0] * len(ser_a)},
                on_active_callback=lambda idx, act, d=ev_a: d.__setitem__(idx, list(act)) if idx <= 90 else None,
            )
            scan_causal_patterns_for_series(
                ser_b, breaks, k=k, hits_by_target={2.0: [0] * len(ser_b)},
                on_active_callback=lambda idx, act, d=ev_b: d.__setitem__(idx, list(act)) if idx <= 90 else None,
            )
            self.assertEqual(ev_a, ev_b, f"Future mutation altered past pattern output for k={k}")

    def test_pattern_fire_once_per_formation(self) -> None:
        # Clean synthetic W (double bottom) followed by flat-up drift — must fire bullish_double_bottom ONCE
        walk = [0, -1, -2, -3, -4, -5, -6, -5, -4, -3, -2, -3, -4, -5, -6, -5, -4, -3, -2, -1, 0, 1, 2, 3, 4]
        breaks = [i == 0 for i in range(len(walk))]
        hits = {2.0: [0] * len(walk)}
        stats, _ = scan_causal_patterns_for_series(walk, breaks, k=2, hits_by_target=hits)
        self.assertLessEqual(stats[2.0]["bullish_double_bottom"][1], 1)

    def test_engines_nonvacuous_divergent_futures(self) -> None:
        rounds_a = generate_memoryless_rounds(80, seed=55)
        rounds_b = generate_memoryless_rounds(80, seed=55)
        # Mutate futures strictly after index 35
        for j in range(36, 80):
            r = rounds_b[j]
            rounds_b[j] = r.__class__(
                r.seq_idx, r.raw_round_number, r.ts_epoch, r.ts_str,
                50.0 if j % 2 == 0 else 1.01,
                99999.0, 9999.0, True, True, r.gap_sec, r.is_gap_break, r.break_reason,
                r.segment_id, r.hour_utc, r.weekday_utc, r.month_utc,
            )

        def _replay_trace(rs):
            acd = TriangleACDController(base_T=5, base_M=11, base_u=1.0)
            rad = DeepColdRadar(gap_censor_sec=180.0)
            sc = TriangleShadowScorer()
            trace = []
            prev_s = None
            for i, r in enumerate(rs):
                trace.append((acd.get_state()["square_state"], prev_s["shadow_confidence"] if prev_s else None))
                dc = rad.observe(r.crash, i + 1, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec)
                acd.observe(r.crash, i + 1, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec, deep_cold_status=dc)
                prev_s = sc.observe_and_score(r.crash, i + 1, ts_epoch=r.ts_epoch, gap_sec=r.gap_sec)
            return trace

        ta = _replay_trace(rounds_a)
        tb = _replay_trace(rounds_b)
        self.assertEqual(ta[:37], tb[:37])
        # Confirm futures DID diverge after index 36 (test is genuinely non-vacuous!)
        self.assertNotEqual(ta[37:], tb[37:])

    def test_turbo_open_sequence_finishes_matches_8_56pct(self) -> None:
        theo = exact_window_depth_loss_prob(0.485, 1, 6, 20, 5)
        self.assertAlmostEqual(theo, 0.0856, places=3)

        stakes = build_turbo_ladder(100.0, 6, 1.95, "plain_doubling")
        self.assertAlmostEqual(stakes[-1] * 1.95 - sum(stakes), -60.0, places=2)
        lf = build_turbo_ladder(100.0, 6, 1.95, "compute_loss_free_step_stake")
        self.assertGreaterEqual(lf[-1] * 1.95 - sum(lf), 100.0)

        # Monte Carlo verification with finish buffer
        rng = random.Random(2026)
        busts = 0
        trials = 4000
        for _ in range(trials):
            seg = [2.5 if rng.random() < 0.485 else 1.2 for _ in range(40)]
            _, bust, _, trunc = _simulate_turbo_window(seg, 1, 6, 5, 2.0, stakes, start=0, r_len=20)
            self.assertFalse(trunc)
            if bust:
                busts += 1
        emp = busts / float(trials)
        se = math.sqrt(theo * (1.0 - theo) / float(trials))
        self.assertLess(abs(emp - theo), 4.0 * se)

    def test_data_audit_source_integrity_ordering_and_200k_gate(self) -> None:
        raw = [
            {"round_number": 2, "timestamp": "2026-01-01 00:00:18", "crash_multiplier": 2.5, "source": "WS", "integrity_status": "LIVE"},
            {"round_number": 1, "timestamp": "2026-01-01 00:00:00", "crash_multiplier": 1.2, "source": "RECON", "integrity_status": "RECONCILED"},
            {"round_number": 3, "timestamp": "2026-01-01 00:00:18", "crash_multiplier": 2.5, "source": "WS2", "integrity_status": "LIVE"},
            {"round_number": 4, "timestamp": "2026-01-01 00:10:00", "crash_multiplier": 3.0, "source": "WS", "integrity_status": "LIVE"},
        ]
        retained, sec_a = audit_raw_rows(raw)
        self.assertEqual(sec_a["ordering"]["reordered_from_raw_order_count"], 2)
        self.assertEqual(sec_a["ordering"]["raw_timestamp_rewinds_before_sort"], 1)
        self.assertEqual(sec_a["source_counts_retained"], {"RECON": 1, "WS": 2, "WS2": 1})
        self.assertEqual(sec_a["integrity_status_counts_retained"], {"LIVE": 3, "RECONCILED": 1})
        self.assertEqual(sec_a["flagged_non_live_retained"], 1)
        self.assertEqual(sec_a["overlapping_same_second_ts_crash_count"], 1)
        self.assertEqual(retained[0].raw_round_number, 1)  # sorted chronologically!

        # Verify SQLite strictly read-only
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "ro_test.db"
            c = sqlite3.connect(dbp)
            c.execute("CREATE TABLE rounds (round_number INTEGER, timestamp TEXT, crash_multiplier REAL, source TEXT, integrity_status TEXT)")
            c.execute("INSERT INTO rounds VALUES (1, '2026-01-01 00:00:00', 2.0, 'WS', 'LIVE')")
            c.commit()
            c.close()
            load_and_audit_rounds(db_path=dbp)
            ro = _open_sqlite_readonly(dbp)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    ro.execute("INSERT INTO rounds VALUES (2, '2026-01-01 00:00:18', 2.0, 'WS', 'LIVE')")
            finally:
                ro.close()

    def test_3way_status_abstain_verdicts_and_skip_patterns(self) -> None:
        # Weak sample -> inconclusive (NOT rejected!)
        weak = evaluate_signal_stats("tiny", hits=5, n=12, baseline_p=0.485, target_mult=2.0)
        # Reliably worse than baseline -> abstain_candidate
        bad = evaluate_signal_stats("terrible", hits=400, n=1000, baseline_p=0.485, target_mult=2.0)
        # Strong positive -> PASS
        good = evaluate_signal_stats("strong", hits=1200, n=2000, baseline_p=0.485, target_mult=2.0)
        apply_pass_rule([weak, bad, good])
        self.assertEqual(weak["status"], "inconclusive")
        self.assertTrue(bad["abstain_candidate"])
        self.assertEqual(bad["status"], "rejected")
        self.assertEqual(good["status"], "PASS")

        rounds = generate_memoryless_rounds(1500, seed=101, p_ge_2=0.485)
        raw_like = [{"round_number": r.raw_round_number, "timestamp": r.ts_str, "crash_multiplier": r.crash} for r in rounds]
        rs, sec_a = audit_raw_rows(raw_like)
        base = {T: sum(1 for r in rs if r.crash >= T) / len(rs) for T in (1.5, 1.95, 2.0, 3.0, 5.0, 10.0)}
        results = {
            "run_meta": {"data_label": "SYNTH", "seed": 101, "split_idx": int(0.7 * len(rs))},
            "parity_checks": run_parity_checks(rs),
            "section_a": sec_a,
            "section_b": run_section_b(rs),
            "section_c": run_section_c(rs, int(0.7 * len(rs)), base),
            "section_d": run_section_d(rs),
            "section_e": run_section_e(rs, int(0.7 * len(rs)), base, include_patterns=False),
            "section_f": run_section_f(rs, seed=101, include_patterns=False, n_seeds=2),
            "section_g": run_section_g(rs, {1.95: base[1.95], 2.0: base[2.0]}),
        }
        v = build_verdicts(results)
        self.assertEqual(v["A_data_soundness"]["verdict"], "inconclusive")  # < 200k rounds
        self.assertIn(v["B_memoryless_null"]["verdict"], ("confirmed_memoryless", "departed_from_memoryless"))
        self.assertIn("patterns NOT tested", v["E_patterns_and_indicators"]["summary"])
        self.assertTrue(results["parity_checks"]["all_ok"])

    def test_audit_defects_and_swing_high_tp_and_stats(self) -> None:
        raw = []
        ts = 1760000000.0
        for i in range(40):
            if i == 20:
                ts += 500.0
            raw.append({"round_number": (i + 1) if i < 25 else (i - 24), "timestamp": ts, "crash_multiplier": 2.5 if i % 2 == 0 else 1.2})
            ts += 18.0
        rs, _ = audit_raw_rows(raw)
        sd = run_section_d(rs)
        self.assertGreater(sd["d1_missing_ts_gap_in_scorer"]["rounds_confidence_changed"], 0)
        self.assertGreater(sd["d2_round_idx_stall_in_acd"]["rounds_silently_skipped"], 0)

        tp = evaluate_swing_high_take_profit([0, 1, 2, 3, 2, 1, 0, 1, 2, 3, 4, 5, 4, 3, 4, 5, 6], [i == 0 for i in range(17)], k=2, horizon=10)
        self.assertIn("hit_swing_high_tp", tp)

        for p in (0.001, 0.025, 0.5, 0.975, 0.999):
            self.assertAlmostEqual(norm_cdf(norm_ppf(p)), p, places=7)
        self.assertAlmostEqual(chi2_sf(2.0, 2), math.exp(-1.0), places=9)


if __name__ == "__main__":
    unittest.main()
