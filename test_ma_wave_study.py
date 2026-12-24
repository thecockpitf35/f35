#!/usr/bin/env python3
"""Validation & control tests for refined ma_wave_study.py (pure stdlib)."""

from __future__ import annotations

import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ma_wave_study as mws


class TestMaWaveStudy(unittest.TestCase):
    def test_parse_ts_nairobi_compact_matches_utc_iso(self):
        t_nairobi = mws.parse_ts("20261224_040010")
        t_utc = mws.parse_ts("2026-12-24T01:00:10+00:00")
        self.assertIsNotNone(t_nairobi)
        self.assertIsNotNone(t_utc)
        self.assertAlmostEqual(t_nairobi, t_utc, places=3)

    def test_zero_lookahead_in_backbone_bundle(self):
        rng = random.Random(42)
        base = [max(1.0, round(97.0 / (1.0 - rng.random()) / 100.0, 2)) for _ in range(120)]
        mutated = list(base)
        for i in range(61, 120):
            mutated[i] = 500.0 if i % 2 == 0 else 1.00

        b1 = mws.compute_backbone_bundle(base, w=20, clip_cap=15.0, turbo_target=1.95)
        b2 = mws.compute_backbone_bundle(mutated, w=20, clip_cap=15.0, turbo_target=1.95)
        for key in ("ma", "ma_clip", "ma_log2", "ema_fast_log2", "ema_slow_log2", "med_w", "hit_ma_w", "shock_ma_w", "cold_streak", "since_big10"):
            self.assertEqual(b1[key][:61], b2[key][:61], f"Lookahead detected in {key}")

    def test_null_control_produces_no_false_turbo_edges(self):
        segs = mws.synthetic_rounds(30_000, seed=123)
        h1, h2 = mws.split_chronological_halves(segs)
        kw = dict(w=20, low=2.0, high=10.0, clip_cap=15.0, turbo_target=1.95, turbo_max_steps=6, turbo_stake=100.0)
        zones = mws.classify_turbo_zones(
            mws._evaluate_causal_signals(segs, **kw),
            mws._evaluate_causal_signals(h1, **kw),
            mws._evaluate_causal_signals(h2, **kw),
            min_n=200,
        )
        act = [z["name"] for z in zones if z["verdict"] == "CANDIDATE_ACTIVATION_EDGE"]
        self.assertEqual(act, [], f"False activation edges on pure noise: {act}")

    def test_positive_control_detects_real_cold_reversion_edge(self):
        rng = random.Random(7)
        seq = []
        cold = 0
        for _ in range(25_000):
            # Inject a genuine, strong edge: after 3+ misses, next round hits >=2x with 68% probability
            p_win = 0.68 if cold >= 3 else 0.44
            if rng.random() < p_win:
                seq.append(2.60)
                cold = 0
            else:
                seq.append(1.15)
                cold += 1
        segs = [seq]
        h1, h2 = mws.split_chronological_halves(segs)
        kw = dict(w=20, low=2.0, high=10.0, clip_cap=15.0, turbo_target=1.95, turbo_max_steps=6, turbo_stake=100.0)
        zones = mws.classify_turbo_zones(
            mws._evaluate_causal_signals(segs, **kw),
            mws._evaluate_causal_signals(h1, **kw),
            mws._evaluate_causal_signals(h2, **kw),
            min_n=200,
        )
        act = {z["name"] for z in zones if z["verdict"] == "CANDIDATE_ACTIVATION_EDGE"}
        self.assertIn("cold_streak_3plus", act)

    def test_duplicate_echo_and_recovered_provenance_filtering(self):
        with tempfile.TemporaryDirectory(prefix="f35_mws_") as td:
            db_path = os.path.join(td, "test.db")
            con = sqlite3.connect(db_path)
            con.execute(
                """CREATE TABLE rounds (
                    round_number INTEGER PRIMARY KEY,
                    timestamp TEXT,
                    round_end_time TEXT,
                    crash_multiplier REAL,
                    source TEXT,
                    integrity_status TEXT,
                    is_catchup INTEGER,
                    round_origin TEXT,
                    is_recovered INTEGER
                )"""
            )
            base = datetime(2026, 12, 24, 1, 0, 0, tzinfo=timezone.utc)
            rng = random.Random(9)
            rows = []
            rn = 1
            for i in range(600):
                m = 2.50 if rng.random() < 0.49 else 1.25
                ts = (base + timedelta(seconds=i * 12)).isoformat()
                rows.append((rn, ts, ts, m, "history_strip", "LIVE", 0, "LIVE_VERIFIED", 0))
                rn += 1
                # Inject duplicate dom_observer echo 1s later on every 4th round
                if i % 4 == 0:
                    ts2 = (base + timedelta(seconds=i * 12 + 1)).isoformat()
                    rows.append((rn, ts2, ts2, m, "dom_observer", "LIVE", 0, "LIVE_VERIFIED", 0))
                    rn += 1
            # Inject 5 recovered startup rows
            for j in range(5):
                ts = (base + timedelta(seconds=8000 + j * 10)).isoformat()
                rows.append((rn, ts, ts, 1.80, "history_strip_startup", "RECOVERED", 0, "RECOVERED_STARTUP", 1))
                rn += 1
            con.executemany("INSERT INTO rounds VALUES (?,?,?,?,?,?,?,?,?)", rows)
            con.commit()
            con.close()

            segs_live, meta_live = mws.load_segments(db_path, None, include_recovered=False, dedup_near_sec=0.0)
            segs_clean, meta_clean = mws.load_segments(db_path, None, include_recovered=False, dedup_near_sec=3.5)
            segs_all, meta_all = mws.load_segments(db_path, None, include_recovered=True, dedup_near_sec=3.5)

            self.assertEqual(meta_live["skipped_recovered"], 5)
            self.assertEqual(meta_clean["dropped_near_dup"], 150)
            self.assertEqual(meta_all["kept_rounds"], meta_clean["kept_rounds"] + 5)

            lh_raw = mws.compute_lags_and_hazards(segs_live, 1.95)
            lh_clean = mws.compute_lags_and_hazards(segs_clean, 1.95)
            self.assertGreater(lh_raw["lags"][0]["bin_r"], lh_clean["lags"][0]["bin_r"] + 0.15)

    def test_cli_demo_exports_artifacts(self):
        with tempfile.TemporaryDirectory(prefix="f35_mws_demo_") as td:
            proc = subprocess.run(
                [sys.executable, str(ROOT / "ma_wave_study.py"), "--demo", "--shuffles", "10", "--out", td],
                capture_output=True, text=True, check=True,
            )
            self.assertIn("Data Provenance & Duplicate-Echo Gate", proc.stdout)
            self.assertIn("Causal Turbo Mode Zones", proc.stdout)
            self.assertTrue((Path(td) / "report.json").is_file())
            self.assertTrue((Path(td) / "causal_turbo_zones.csv").is_file())
            self.assertTrue((Path(td) / "lag_and_hazard.csv").is_file())
            report = json.loads((Path(td) / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["candidate_activation_edges"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
