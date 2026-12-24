#!/usr/bin/env python3
"""
test_double_entry_and_db_center.py — Pure-stdlib regression & fault-injection suite
covering StripTracker, round_integrity, db_manager (Single Source of Truth),
scraper_rebuilt single-writer architecture, dashboard_server canonical telemetry parity,
and scripts/clean_rounds_log.py.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db_manager
from round_integrity import is_duplicate_crash_event, is_shifted_payout_sequence
from strip_tracker import StripTracker


class TestStripTracker(unittest.TestCase):
    def test_unchanged_rerender_emits_nothing(self):
        t = StripTracker(seed=[1.17, 1.04, 2.30, 5.10])
        for _ in range(5):
            new_r, gap, info = t.update([1.17, 1.04, 2.30, 5.10])
            self.assertEqual(new_r, [])
            self.assertFalse(gap)
            self.assertEqual(info["status"], "unchanged")

    def test_consecutive_identical_repeats_preserved_with_distinct_ids(self):
        t = StripTracker(seed=[1.04, 1.17, 2.30, 5.10])
        new1, gap1, info1 = t.update([1.04, 1.04, 1.17, 2.30, 5.10])
        self.assertFalse(gap1)
        self.assertEqual(new1, [1.04])
        self.assertEqual(len(info1["event_ids"]), 1)

        new2, gap2, info2 = t.update([1.04, 1.04, 1.04, 1.17, 2.30])
        self.assertFalse(gap2)
        self.assertEqual(new2, [1.04])
        self.assertNotEqual(info1["event_ids"][0], info2["event_ids"][0])

    def test_triple_100x_streak_all_emitted(self):
        t = StripTracker(seed=[2.50, 1.40, 3.10, 1.80])
        emitted = []
        for strip in (
            [1.00, 2.50, 1.40, 3.10],
            [1.00, 1.00, 2.50, 1.40],
            [1.00, 1.00, 1.00, 2.50],
        ):
            new_r, gap, _ = t.update(strip)
            self.assertFalse(gap)
            emitted.extend(new_r)
        self.assertEqual(emitted, [1.00, 1.00, 1.00])

    def test_multi_round_catchup_chronological(self):
        t = StripTracker(seed=[1.17, 1.04, 2.30, 5.10])
        new_r, gap, info = t.update([8.40, 1.25, 1.17, 1.04, 2.30])
        self.assertFalse(gap)
        self.assertEqual(new_r, [1.25, 8.40])
        self.assertEqual(info["status"], "advanced")
        self.assertEqual(len(info["event_ids"]), 2)

    def test_empty_malformed_and_short_strips_ignored(self):
        t = StripTracker(seed=[1.17, 1.04, 2.30, 5.10, 1.90])
        for bad in ([], ["bad", None, -1.0, 0.5, float("nan")], [1.17]):
            new_r, gap, info = t.update(bad)
            self.assertEqual(new_r, [])
            self.assertFalse(gap)
        self.assertEqual(t.snapshot(), [1.17, 1.04, 2.30, 5.10, 1.90])

    def test_stale_backward_dom_slice_ignored(self):
        t = StripTracker(seed=[1.04, 1.17, 2.30, 5.10])
        new_r, gap, info = t.update([1.17, 2.30, 5.10])
        self.assertEqual(new_r, [])
        self.assertFalse(gap)
        self.assertEqual(info["status"], "stale_dom_slice")
        self.assertEqual(t.snapshot(), [1.04, 1.17, 2.30, 5.10])

    def test_unmatched_gap_requires_confirmation(self):
        t = StripTracker(seed=[1.17, 1.04, 2.30, 5.10], gap_confirm_polls=2)
        new1, gap1, info1 = t.update([9.10, 7.20, 4.30, 2.10])
        self.assertEqual(new1, [])
        self.assertFalse(gap1)
        self.assertEqual(info1["status"], "gap_pending")
        self.assertEqual(t.snapshot(), [1.17, 1.04, 2.30, 5.10])

        new2, gap2, info2 = t.update([9.10, 7.20, 4.30, 2.10])
        self.assertEqual(new2, [])
        self.assertTrue(gap2)
        self.assertEqual(info2["status"], "gap")
        self.assertEqual(t.snapshot(), [9.10, 7.20, 4.30, 2.10])

    def test_initial_seed_does_not_emit_history(self):
        t = StripTracker()
        new_r, gap, info = t.update([1.50, 2.00, 3.00])
        self.assertEqual(new_r, [])
        self.assertFalse(gap)
        self.assertEqual(info["status"], "seeded_initial")

    def test_confirm_polls_two_blocks_single_frame_glitch(self):
        t = StripTracker(seed=[1.17, 1.04, 2.30, 5.10], confirm_polls=2)
        new1, gap1, info1 = t.update([3.40, 1.17, 1.04, 2.30])
        self.assertEqual(new1, [])
        self.assertFalse(gap1)
        self.assertEqual(info1["status"], "confirming")
        self.assertEqual(t.snapshot(), [1.17, 1.04, 2.30, 5.10])

        # Second identical reading confirms and emits
        new2, gap2, info2 = t.update([3.40, 1.17, 1.04, 2.30])
        self.assertFalse(gap2)
        self.assertEqual(new2, [3.40])
        self.assertEqual(info2["status"], "advanced")

    def test_strong_min_overlap_rejects_short_pattern_collision(self):
        base = [1.20, 1.50, 2.10, 3.20, 4.30, 5.40, 6.50, 7.60, 8.70, 9.80]
        t = StripTracker(seed=base, min_anchor=2, min_overlap=8, max_compare=20)
        # Shares only the first 2 bubbles [1.20, 1.50], remaining 8 bubbles differ completely
        colliding = [2.90, 1.20, 1.50, 9.99, 8.88, 7.77, 6.66, 5.55, 4.44, 3.33]
        new_r, gap, info = t.update(colliding)
        self.assertEqual(new_r, [])
        self.assertFalse(gap)
        self.assertEqual(info["status"], "gap_pending")
        self.assertEqual(t.snapshot(), base)

    def test_min_strip_len_rejects_half_rendered_frame(self):
        base = [1.10, 1.20, 1.30, 1.40, 1.50, 1.60, 1.70, 1.80]
        t = StripTracker(seed=base, min_strip_len=8, confirm_polls=2)
        new_r, gap, info = t.update([1.10, 1.20, 1.30, 1.40])
        self.assertEqual(new_r, [])
        self.assertFalse(gap)
        self.assertEqual(info["status"], "transient_short")
        self.assertEqual(t.snapshot(), base)


class TestRoundIntegrityDedup(unittest.TestCase):
    def test_blocks_flicker_and_truncated_sig_same_mult(self):
        now = datetime.now(timezone.utc)
        self.assertFalse(is_shifted_payout_sequence("1.04|1.17|2.30|5.10", "1.04|1.17|2.30"))
        self.assertFalse(is_shifted_payout_sequence("1.04|1.17|2.30|5.10", "1.04|9.99|2.30|5.10"))
        self.assertTrue(
            is_duplicate_crash_event(
                crash_val=1.04,
                now=now + timedelta(seconds=1.0),
                last_dispatched_mult=1.04,
                last_dispatched_time=now,
                dom_sig_changed=True,
                last_dom_sig="1.04|1.17|2.30|5.10",
                new_dom_sig="1.04|1.17|2.30",
            )
        )

    def test_allows_verified_forward_shift_same_mult(self):
        now = datetime.now(timezone.utc)
        self.assertTrue(is_shifted_payout_sequence("1.04|1.17|2.30|5.10", "1.04|1.04|1.17|2.30"))
        self.assertFalse(
            is_duplicate_crash_event(
                crash_val=1.04,
                now=now + timedelta(seconds=1.0),
                last_dispatched_mult=1.04,
                last_dispatched_time=now,
                dom_sig_changed=True,
                last_dom_sig="1.04|1.17|2.30|5.10",
                new_dom_sig="1.04|1.04|1.17|2.30",
            )
        )

    def test_server_round_id_strictly_authoritative(self):
        now = datetime.now(timezone.utc)
        self.assertTrue(
            is_duplicate_crash_event(
                crash_val=1.00,
                now=now + timedelta(seconds=30),
                last_dispatched_mult=1.00,
                last_dispatched_time=now,
                last_server_round_id="SRV-100",
                new_server_round_id="SRV-100",
            )
        )
        self.assertFalse(
            is_duplicate_crash_event(
                crash_val=1.00,
                now=now + timedelta(seconds=0.5),
                last_dispatched_mult=1.00,
                last_dispatched_time=now,
                last_server_round_id="SRV-100",
                new_server_round_id="SRV-101",
            )
        )


class TestDbManagerDataCenter(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="f35_db_center_")
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.jsonl_path = os.path.join(self.tmpdir, "all_rounds.jsonl")
        self._orig_db = db_manager.get_db_path()
        os.environ["F35_DISABLE_AUTO_REBUILD"] = "1"
        db_manager.set_db_path(self.db_path, initialize=True)

    def tearDown(self):
        db_manager.set_db_path(self._orig_db, initialize=False)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_rejects_and_quarantines_invalid_multipliers(self):
        for bad in (None, float("nan"), float("inf"), 0.5, -3.0, "not-a-num", 2_000_000):
            res = db_manager.ingest_round(
                {"crash_multiplier": bad, "crash_detected_source": "dom_observer"},
                assign_round_number=True,
                jsonl_mirror_path=self.jsonl_path,
                allow_jsonl_mirror=True,
            )
            self.assertFalse(res["accepted"])
            self.assertTrue(res["quarantined"])
        status = db_manager.get_integrity_status(self.jsonl_path)
        self.assertEqual(status["canonical_rounds"], 0)
        self.assertEqual(status["quarantined_invalid"], 7)

    def test_concurrent_duplicate_submission_inserts_exactly_once(self):
        results = []
        lock = threading.Lock()
        barrier = threading.Barrier(10)

        def worker(i: int):
            barrier.wait()
            r = db_manager.ingest_round(
                {
                    "crash_multiplier": 1.17,
                    "crash_detected_source": "history_strip",
                    "strip_event_id": "STRIP-SHARED-EVENT-001",
                    "round_event_id": "EVT-SHARED-001",
                    "round_end_time": "2026-12-24T01:00:00+00:00",
                },
                assign_round_number=True,
                jsonl_mirror_path=self.jsonl_path,
                allow_jsonl_mirror=True,
            )
            with lock:
                results.append(r)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        accepted = [r for r in results if r["accepted"]]
        rejected = [r for r in results if not r["accepted"]]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(len(rejected), 9)
        self.assertEqual(accepted[0]["round_number"], 1)
        status = db_manager.get_integrity_status(self.jsonl_path)
        self.assertEqual(status["canonical_rounds"], 1)
        self.assertEqual(status["jsonl_count"], 1)
        self.assertTrue(status["db_jsonl_in_sync"])
        self.assertEqual(status["quarantined_duplicates"], 9)

    def test_preserves_genuine_consecutive_repeats_and_blocks_legacy_dom_dupes(self):
        # Two real consecutive 1.00x rounds with distinct strip_event_ids
        r1 = db_manager.ingest_round(
            {
                "crash_multiplier": 1.00,
                "crash_detected_source": "history_strip",
                "strip_event_id": "STRIP-A",
                "round_end_time": "2026-12-24T01:00:00+00:00",
            },
            assign_round_number=True,
            jsonl_mirror_path=self.jsonl_path,
            allow_jsonl_mirror=True,
        )
        r2 = db_manager.ingest_round(
            {
                "crash_multiplier": 1.00,
                "crash_detected_source": "history_strip",
                "strip_event_id": "STRIP-B",
                "round_end_time": "2026-12-24T01:00:08+00:00",
            },
            assign_round_number=True,
            jsonl_mirror_path=self.jsonl_path,
            allow_jsonl_mirror=True,
        )
        self.assertTrue(r1["accepted"] and r2["accepted"])
        self.assertEqual((r1["round_number"], r2["round_number"]), (1, 2))

        # Legacy dom_observer tries to double-log 1.00x within 5s
        r3 = db_manager.ingest_round(
            {
                "crash_multiplier": 1.00,
                "crash_detected_source": "dom_observer",
                "round_end_time": "2026-12-24T01:00:10+00:00",
            },
            assign_round_number=True,
            near_dup_window_sec=20.0,
            jsonl_mirror_path=self.jsonl_path,
            allow_jsonl_mirror=True,
        )
        self.assertFalse(r3["accepted"])
        self.assertEqual(r3["reason"], "unverified_near_duplicate")
        q = db_manager.get_recent_quarantine(5)
        self.assertEqual(q[0]["writer_pair"], "history_strip -> dom_observer")

    def test_parity_mismatch_detected_explicitly(self):
        db_manager.ingest_round(
            {
                "crash_multiplier": 2.15,
                "crash_detected_source": "history_strip",
                "strip_event_id": "S1",
            },
            assign_round_number=True,
            jsonl_mirror_path=self.jsonl_path,
            allow_jsonl_mirror=True,
        )
        st_ok = db_manager.get_integrity_status(self.jsonl_path)
        self.assertTrue(st_ok["db_jsonl_in_sync"])
        self.assertEqual(st_ok["parity_status"], "in_sync")

        # Simulate rogue writer appending directly to JSONL
        with open(self.jsonl_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"round_number": 99, "crash_multiplier": 1.05}) + "\n")

        st_bad = db_manager.get_integrity_status(self.jsonl_path)
        self.assertFalse(st_bad["db_jsonl_in_sync"])
        self.assertEqual(st_bad["status"], "degraded")
        self.assertEqual(st_bad["parity_status"], "jsonl_ahead")

    def test_rebuild_quarantines_corrupt_and_dom_duplicates(self):
        base = datetime(2026, 12, 24, 1, 0, 0, tzinfo=timezone.utc)
        rows = [
            {"round_number": 1, "crash_multiplier": 1.17, "crash_detected_source": "dom_observer", "round_end_time": base.isoformat()},
            # Duplicate dom_observer -> dom_observer 2s later with NEW round_number!
            {"round_number": 2, "crash_multiplier": 1.17, "crash_detected_source": "dom_observer", "round_end_time": (base + timedelta(seconds=2)).isoformat()},
            # Genuine next round 1.04
            {"round_number": 3, "crash_multiplier": 1.04, "crash_detected_source": "dom_observer", "round_end_time": (base + timedelta(seconds=15)).isoformat()},
            # Duplicate dom_observer -> dom_observer 1s later
            {"round_number": 4, "crash_multiplier": 1.04, "crash_detected_source": "dom_observer", "round_end_time": (base + timedelta(seconds=16)).isoformat()},
            # Invalid multiplier
            {"round_number": 5, "crash_multiplier": 0.2, "crash_detected_source": "dom_observer", "round_end_time": (base + timedelta(seconds=30)).isoformat()},
            # Genuine consecutive 1.04 via history_strip
            {"round_number": 6, "crash_multiplier": 1.04, "crash_detected_source": "history_strip", "strip_event_id": "ST-REAL-1", "round_end_time": (base + timedelta(seconds=35)).isoformat()},
            {"round_number": 7, "crash_multiplier": 1.04, "crash_detected_source": "history_strip", "strip_event_id": "ST-REAL-2", "round_end_time": (base + timedelta(seconds=42)).isoformat()},
        ]
        with open(self.jsonl_path, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

        imported = db_manager.rebuild_rounds_from_jsonl([self.jsonl_path])
        self.assertEqual(imported, 4)  # 1.17, 1.04, 1.04 (strip), 1.04 (strip)
        st = db_manager.get_integrity_status(self.jsonl_path)
        self.assertEqual(st["canonical_rounds"], 4)
        self.assertEqual(st["quarantined_total"], 3)
        self.assertIn("dom_observer -> dom_observer", st["quarantine_by_writer_pair"])

        # get_recent_crashes must NOT silently fall back to raw 7-line JSONL when DB has 4 rows!
        crashes = db_manager.get_recent_crashes(100)
        self.assertEqual(crashes, [1.17, 1.04, 1.04, 1.04])

    def test_harmonize_and_better_round_record(self):
        raw = {
            "round_number": 10,
            "crash_multiplier": "2.35",
            "timestamp": "20261224_040010",  # Nairobi UTC+3 -> 2026-12-24T01:00:10+00:00
            "round_start_time": "2026-12-24T01:00:00+00:00",
            "round_end_time": "2026-12-24T01:00:10+00:00",
            "player_count_peak": "",
            "total_bets_placed": "",
        }
        harm, missing = db_manager.harmonize_round_record(raw)
        self.assertIsNone(harm["player_count_peak"])
        self.assertIsNone(harm["total_bets_placed"])
        self.assertEqual(harm["round_duration_seconds"], 10.0)
        self.assertEqual(harm["crash_detected_source"], "legacy_unknown")
        self.assertEqual(harm["integrity_status"], "LEGACY_UNVERIFIED")
        self.assertTrue(harm["round_event_id"])
        self.assertIn("player_count_peak", missing)
        self.assertIn("crash_detected_source", missing)

        sparse_salvage = {"crash_multiplier": 1.50, "crash_detected_source": "dom_salvage"}
        rich_obs = {
            "crash_multiplier": 1.50,
            "crash_detected_source": "dom_observer",
            "integrity_status": "LIVE",
            "player_count_peak": 120,
            "total_bets_placed": 240,
        }
        strip_rec_live = {
            "crash_multiplier": 1.50,
            "crash_detected_source": "history_strip",
            "integrity_status": "LIVE",
            "player_count_peak": 120,
            "total_bets_placed": 240,
        }
        strip_rec_blank = {"crash_multiplier": 1.50, "crash_detected_source": "history_strip", "integrity_status": "LIVE"}
        self.assertTrue(db_manager.better_round_record(rich_obs, sparse_salvage))
        self.assertTrue(db_manager.better_round_record(strip_rec_live, rich_obs))
        # A blank multiplier-only row must NEVER overwrite a live row with real telemetry!
        self.assertTrue(db_manager.better_round_record(rich_obs, strip_rec_blank))

    def test_audit_and_clean_jsonl_winner_drop_bom_unreadable_fast_repeats_and_gaps(self):
        base = datetime(2026, 12, 24, 1, 0, 0, tzinfo=timezone.utc)
        src = os.path.join(self.tmpdir, "bom_rounds.jsonl")
        out = os.path.join(self.tmpdir, "bom_cleaned.jsonl")
        rem = os.path.join(self.tmpdir, "bom_removed.jsonl")
        unr = os.path.join(self.tmpdir, "bom_unreadable.jsonl")
        records = [
            # Line 1: sparse dom_salvage (loser!)
            {"round_number": 1, "crash_multiplier": 1.42, "crash_detected_source": "dom_salvage", "round_end_time": base.isoformat()},
            # Line 2: richer dom_observer 1.5s later (winner MUST replace loser in kept!)
            {
                "round_number": 2,
                "crash_multiplier": 1.42,
                "crash_detected_source": "dom_observer",
                "integrity_status": "LIVE",
                "player_count_peak": 88,
                "round_end_time": (base + timedelta(seconds=1.5)).isoformat(),
            },
            # Intentional sequence gap #2 -> #5 (missing 3, 4; MUST NOT fabricate!)
            {"round_number": 5, "crash_multiplier": 1.00, "crash_detected_source": "history_strip", "strip_event_id": "FAST-1", "round_end_time": (base + timedelta(seconds=10)).isoformat()},
            {"round_number": 6, "crash_multiplier": 1.00, "crash_detected_source": "history_strip", "strip_event_id": "FAST-2", "round_end_time": (base + timedelta(seconds=12)).isoformat()},
            # Invalid multiplier -> isolated in unreadable ONLY
            {"round_number": 7, "crash_multiplier": 0.40, "crash_detected_source": "dom_observer", "round_end_time": (base + timedelta(seconds=20)).isoformat()},
        ]
        raw_text = "\ufeff" + "\n".join(json.dumps(r) for r in records) + "\n{BROKEN JSON LINE\n"
        Path(src).write_text(raw_text, encoding="utf-8")

        rep = db_manager.audit_and_clean_jsonl(
            input_path=src,
            output_path=out,
            removed_path=rem,
            unreadable_path=unr,
            window_sec=5.0,
            mult_tol=0.005,
            dry_run=False,
        )
        self.assertEqual(rep["kept_count"], 3)
        self.assertEqual(rep["unreadable_count"], 2)
        self.assertEqual(rep["malformed_count"], 1)
        self.assertEqual(rep["sequence_gap_count"], 1)
        self.assertEqual(rep["sequence_gaps"][0]["missing_count"], 2)

        kept = [json.loads(l) for l in Path(out).read_text(encoding="utf-8").splitlines() if l.strip()]
        removed = [json.loads(l) for l in Path(rem).read_text(encoding="utf-8").splitlines() if l.strip()]
        unreadable = [json.loads(l) for l in Path(unr).read_text(encoding="utf-8").splitlines() if l.strip()]

        # Winner MUST be kept, loser MUST be in removed!
        self.assertEqual(kept[0]["crash_detected_source"], "dom_observer")
        self.assertEqual(kept[0]["player_count_peak"], 88)
        self.assertEqual(removed[0]["record"]["crash_detected_source"], "dom_salvage")
        # Both genuine fast 1.00x history_strip rounds survive!
        self.assertEqual([r["strip_event_id"] for r in kept[1:]], ["FAST-1", "FAST-2"])
        # Corrupt/invalid lines stay isolated in unreadable.jsonl (never mixed into kept!)
        self.assertEqual(len(unreadable), 2)
        self.assertTrue(all(isinstance(r, dict) and r.get("crash_multiplier", 0) >= 1.0 for r in kept))

    def test_clean_database_rounds_dry_run_and_apply_with_mirror_sync(self):
        base = datetime(2026, 12, 24, 3, 0, 0, tzinfo=timezone.utc)
        conn = db_manager.get_db_connection()
        conn.executemany(
            """INSERT INTO rounds
               (round_number, timestamp, crash_multiplier, round_start_time, round_end_time,
                duration, player_count_peak, player_count_final, total_bets_placed,
                bets_won, bets_lost, source, round_event_id, server_round_id,
                integrity_status, strip_event_id, strip_anchor, is_catchup)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (1, base.isoformat(), 1.17, base.isoformat(), base.isoformat(), None, "", None, "", None, None, "dom_observer", None, None, "LIVE", None, None, 0),
                # Leaked near-duplicate dom_observer 1.2s later
                (2, (base + timedelta(seconds=1.2)).isoformat(), 1.17, None, (base + timedelta(seconds=1.2)).isoformat(), None, None, None, None, None, None, "dom_observer", None, None, "LIVE", None, None, 0),
                # Corrupt multiplier inserted directly bypassing ingest_round
                (3, (base + timedelta(seconds=5)).isoformat(), 0.50, None, (base + timedelta(seconds=5)).isoformat(), None, None, None, None, None, None, "dom_observer", None, None, "LIVE", None, None, 0),
                # Sequence gap: jumps to round_number 6 (missing 4, 5)
                (6, (base + timedelta(seconds=20)).isoformat(), 2.40, None, (base + timedelta(seconds=20)).isoformat(), None, 50, 40, 100, 30, 70, "history_strip", "EVT-6", None, "LIVE", "STRIP-6", None, 0),
            ],
        )

        # Dry-run MUST make zero mutations
        dry = db_manager.clean_database_rounds(dry_run=True, window_sec=3.5, mult_tol=0.005)
        self.assertEqual(dry["total_rows"], 4)
        self.assertEqual(dry["kept_count"], 2)
        self.assertEqual(dry["removed_count"], 2)
        self.assertGreaterEqual(dry["harmonized_count"], 1)
        self.assertEqual(dry["sequence_gap_count"], 1)
        self.assertEqual(dry["sequence_gaps"][0]["prev_round_number"], 1)
        self.assertEqual(dry["sequence_gaps"][0]["next_round_number"], 6)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM rounds").fetchone()[0], 4)

        # Apply cleanup with backup + mirror sync
        applied = db_manager.clean_database_rounds(
            dry_run=False,
            window_sec=3.5,
            mult_tol=0.005,
            reindex=False,
            mirror_jsonl_path=self.jsonl_path,
            backup_dir=self.tmpdir,
        )
        self.assertTrue(applied["backup_path"] and os.path.isfile(applied["backup_path"]))
        self.assertTrue(applied["mirror_synced"])
        rows = [dict(r) for r in conn.execute("SELECT * FROM rounds ORDER BY round_number").fetchall()]
        self.assertEqual([r["round_number"] for r in rows], [1, 6])
        self.assertIsNone(rows[0]["player_count_peak"])  # "" harmonized -> NULL
        self.assertTrue(rows[0]["round_event_id"])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM round_quarantine").fetchone()[0], 2)
        audit_types = [r[0] for r in conn.execute("SELECT event_type FROM round_integrity_audit").fetchall()]
        self.assertIn("DB_CLEANUP", audit_types)
        self.assertIn("SEQUENCE_GAP", audit_types)

        st = db_manager.get_integrity_status(self.jsonl_path)
        self.assertEqual(st["parity_status"], "in_sync")
        self.assertEqual(st["canonical_rounds"], 2)
        self.assertEqual(st["jsonl_count"], 2)
        self.assertEqual(st["sequence_gaps_recorded"], 1)
        self.assertTrue(st["last_cleanup_utc"])


class TestCleanRoundsLogCLI(unittest.TestCase):
    def test_dry_run_and_write_preserve_original(self):
        with tempfile.TemporaryDirectory(prefix="f35_clean_") as td:
            src = os.path.join(td, "all_rounds.jsonl")
            out = os.path.join(td, "cleaned.jsonl")
            rem = os.path.join(td, "removed.jsonl")
            base = datetime(2026, 12, 24, 2, 0, 0, tzinfo=timezone.utc)
            lines = [
                {"round_number": 593, "crash_multiplier": 1.17, "crash_detected_source": "dom_observer", "round_end_time": base.isoformat()},
                {"round_number": 594, "crash_multiplier": 1.17, "crash_detected_source": "dom_observer", "round_end_time": (base + timedelta(seconds=1)).isoformat()},
                {"round_number": 595, "crash_multiplier": 1.04, "crash_detected_source": "dom_observer", "round_end_time": (base + timedelta(seconds=12)).isoformat()},
                {"round_number": 596, "crash_multiplier": 1.04, "crash_detected_source": "dom_observer", "round_end_time": (base + timedelta(seconds=13)).isoformat()},
                {"round_number": 597, "crash_multiplier": 1.04, "crash_detected_source": "history_strip", "strip_event_id": "X1", "round_end_time": (base + timedelta(seconds=20)).isoformat()},
                {"round_number": 598, "crash_multiplier": 1.04, "crash_detected_source": "history_strip", "strip_event_id": "X2", "round_end_time": (base + timedelta(seconds=27)).isoformat()},
            ]
            with open(src, "w", encoding="utf-8") as f:
                for row in lines:
                    f.write(json.dumps(row) + "\n")
            orig_bytes = Path(src).read_bytes()

            proc_dry = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "clean_rounds_log.py"), "--input", src, "--window", "20"],
                capture_output=True, text=True, check=True,
            )
            self.assertIn("DRY-RUN", proc_dry.stdout)
            self.assertIn("dom_observer -> dom_observer", proc_dry.stdout)
            self.assertFalse(os.path.exists(out))

            subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "clean_rounds_log.py"),
                    "--input", src, "--output", out, "--removed", rem, "--window", "20", "--write",
                ],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(Path(src).read_bytes(), orig_bytes)
            kept = [json.loads(l) for l in Path(out).read_text().splitlines() if l.strip()]
            removed = [json.loads(l) for l in Path(rem).read_text().splitlines() if l.strip()]
            self.assertEqual(len(kept), 4)
            self.assertEqual(len(removed), 2)
            self.assertTrue(all(r["writer_pair"] == "dom_observer -> dom_observer" for r in removed))

    def test_apply_in_place_creates_backup_and_isolates_unreadable(self):
        with tempfile.TemporaryDirectory(prefix="f35_apply_") as td:
            src = os.path.join(td, "all_rounds.jsonl")
            base = datetime(2026, 12, 24, 2, 0, 0, tzinfo=timezone.utc)
            content = "\n".join([
                json.dumps({"round_number": 1, "crash_multiplier": 1.25, "crash_detected_source": "dom_observer", "round_end_time": base.isoformat()}),
                json.dumps({"round_number": 2, "crash_multiplier": 1.25, "crash_detected_source": "dom_observer", "round_end_time": (base + timedelta(seconds=1)).isoformat()}),
                "{CORRUPT",
            ]) + "\n"
            Path(src).write_text(content, encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "clean_rounds_log.py"), "--input", src, "--time-window", "5", "--apply"],
                capture_output=True, text=True, check=True,
            )
            self.assertIn("Backup saved:", proc.stdout)
            backups = [f for f in os.listdir(td) if "backup_" in f]
            self.assertEqual(len(backups), 1)
            self.assertEqual(Path(os.path.join(td, backups[0])).read_text(encoding="utf-8"), content)
            cleaned = [json.loads(l) for l in Path(src).read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertEqual(len(cleaned), 1)
            unr_path = f"{src}.unreadable.jsonl"
            self.assertTrue(os.path.isfile(unr_path))
            self.assertIn("{CORRUPT", Path(unr_path).read_text(encoding="utf-8"))

    def test_clean_db_apply_and_sync_mirror_cli(self):
        with tempfile.TemporaryDirectory(prefix="f35_cli_db_") as td:
            db_file = os.path.join(td, "aviator_data.db")
            jsonl_file = os.path.join(td, "all_rounds.jsonl")
            base = datetime(2026, 12, 24, 4, 0, 0, tzinfo=timezone.utc)
            orig_db = db_manager.get_db_path()
            os.environ["F35_DISABLE_AUTO_REBUILD"] = "1"
            try:
                db_manager.set_db_path(db_file, initialize=True)
                conn = db_manager.get_db_connection()
                conn.executemany(
                    """INSERT INTO rounds
                       (round_number, timestamp, crash_multiplier, round_end_time, source, integrity_status)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    [
                        (1, base.isoformat(), 1.55, base.isoformat(), "dom_observer", "LIVE"),
                        (2, (base + timedelta(seconds=1)).isoformat(), 1.55, (base + timedelta(seconds=1)).isoformat(), "dom_observer", "LIVE"),
                        (5, (base + timedelta(seconds=18)).isoformat(), 3.10, (base + timedelta(seconds=18)).isoformat(), "history_strip", "LIVE"),
                    ],
                )
            finally:
                db_manager.set_db_path(orig_db, initialize=False)

            proc_dry = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "clean_rounds_log.py"), "--clean-db", "--db-path", db_file],
                capture_output=True, text=True, check=True,
            )
            self.assertIn("DRY-RUN", proc_dry.stdout)
            self.assertIn("Sequence gaps:    1", proc_dry.stdout)

            proc_apply = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "clean_rounds_log.py"),
                    "--clean-db", "--db-path", db_file, "--input", jsonl_file,
                    "--apply-db", "--sync-mirror", "--backup-dir", td,
                ],
                capture_output=True, text=True, check=True,
            )
            self.assertIn("Parity status:    in_sync", proc_apply.stdout)
            lines = [json.loads(l) for l in Path(jsonl_file).read_text(encoding="utf-8").splitlines() if l.strip()]
            # Rows 1 and 2 tie on source/status/completeness -> newer timestamp (row 2) wins cleanly
            self.assertEqual([r["round_number"] for r in lines], [2, 5])



class TestScraperSingleWriterArchitecture(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="f35_scraper_test_")
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.jsonl_path = os.path.join(self.tmpdir, "all_rounds.jsonl")
        self._orig_db = db_manager.get_db_path()
        os.environ["F35_DISABLE_AUTO_REBUILD"] = "1"
        db_manager.set_db_path(self.db_path, initialize=True)

        # Provide minimal stubs strictly inside the test harness for absent container packages.
        self._saved_mods = {}
        for mod_name in ("betting_manager", "yaml"):
            self._saved_mods[mod_name] = sys.modules.get(mod_name)
        if "betting_manager" not in sys.modules:
            fake_bm = types.ModuleType("betting_manager")
            class _FakeBettingManager:
                def __init__(self, frame, cfg):
                    self.game_frame = frame
                    self.calls = []
                async def handle_round_end(self, *args, **kwargs):
                    self.calls.append((args, kwargs))
            fake_bm.BettingManager = _FakeBettingManager
            sys.modules["betting_manager"] = fake_bm
        if "yaml" not in sys.modules:
            fake_yaml = types.ModuleType("yaml")
            fake_yaml.safe_load = lambda *_a, **_kw: {"bot": {"dry_run": True, "auto_bet": False}}
            fake_yaml.safe_dump = lambda *_a, **_kw: ""
            sys.modules["yaml"] = fake_yaml

        if "scraper_rebuilt" in sys.modules:
            self.sr = importlib.reload(sys.modules["scraper_rebuilt"])
        else:
            self.sr = importlib.import_module("scraper_rebuilt")
        self.sr.JSONL_PATH = self.jsonl_path

    def tearDown(self):
        for mod_name, orig in self._saved_mods.items():
            if orig is None:
                sys.modules.pop(mod_name, None)
            else:
                sys.modules[mod_name] = orig
        db_manager.set_db_path(self._orig_db, initialize=False)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_js_observer_fixes_nodechanged_and_reset_bug(self):
        js = self.sr.JS_INJECT_MUTATION_OBSERVER
        self.assertNotIn("nodeChanged", js)
        self.assertNotIn("window._lastDetectedPayoutEl = null;", js)
        self.assertIn("if (typeof window._lastDetectedPayoutSig !== 'string')", js)

    def test_observer_and_ws_crash_do_not_write_rounds(self):
        scraper = self.sr.AviatorScraper()
        scraper._strip_wake_event = asyncio.Event()
        for _ in range(10):
            scraper._on_dom_crash_value_detected("1.17x", "1.17|1.04|2.30|5.10")
        scraper._on_bluebox_frame('{"event":"crash","crashPoint":1.17,"roundId":"WS-1"}')
        self.assertEqual(db_manager.get_integrity_status(self.jsonl_path)["canonical_rounds"], 0)
        self.assertTrue(scraper._strip_wake_event.is_set())

    def test_strip_live_vs_catchup_and_stale_ws_id(self):
        scraper = self.sr.AviatorScraper()
        scraper._strip_wake_event = asyncio.Event()
        bm_calls = []

        async def _capture_bm(*args, **kwargs):
            bm_calls.append((args, kwargs))

        scraper.betting_manager.handle_round_end = _capture_bm

        # 1. Live single round with fresh WS server_round_id
        scraper._current_server_round_id = "WS-FRESH-1"
        asyncio.run(scraper._process_strip_rounds([1.00], [1.00, 2.50, 1.40], ["EV-1"], [2.50, 1.40]))
        self.assertEqual(len(bm_calls), 1)
        self.assertTrue(db_manager.has_server_round_id("WS-FRESH-1"))

        # 2. Second genuine 1.00x round where WS mistakenly STILL holds stale WS-FRESH-1
        scraper._current_server_round_id = "WS-FRESH-1"
        asyncio.run(scraper._process_strip_rounds([1.00], [1.00, 1.00, 2.50], ["EV-2"], [1.00, 2.50]))
        self.assertEqual(len(bm_calls), 2)
        rows = db_manager.get_canonical_rounds(10)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["server_round_id"], "WS-FRESH-1")
        self.assertIsNone(rows[1]["server_round_id"])

        # 3. Multi-round catch-up batch MUST NOT invoke betting_manager.handle_round_end!
        asyncio.run(scraper._process_strip_rounds([1.50, 3.20, 1.12], [1.12, 3.20, 1.50, 1.00], ["EV-3", "EV-4", "EV-5"], [1.00, 1.00]))
        self.assertEqual(len(bm_calls), 2)  # Unchanged!
        rows = db_manager.get_canonical_rounds(10)
        self.assertEqual(len(rows), 5)
        self.assertEqual([r["crash_multiplier"] for r in rows], [1.00, 1.00, 1.50, 3.20, 1.12])
        self.assertTrue(all(r["source"] == "history_strip_catchup" for r in rows[2:]))
        self.assertTrue(all(r["is_catchup"] == 1 for r in rows[2:]))
        self.assertTrue(all(r["round_origin"] == "RECOVERED_CATCHUP" for r in rows[2:]))
        self.assertTrue(all(r["is_recovered"] == 1 for r in rows[2:]))
        self.assertTrue(all(r["telemetry_mode"] == "multiplier_only" for r in rows[2:]))
        self.assertTrue(all(r["player_count_peak"] is None for r in rows[2:]))
        self.assertTrue(all(r["total_bets_placed"] is None for r in rows[2:]))

    def test_single_instance_lockfile(self):
        lp = os.path.join(self.tmpdir, "scraper.lock")
        self.assertTrue(self.sr._acquire_instance_lock(lp))
        # Write a different alive PID (parent PID) to simulate competing instance
        with open(lp, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getppid()}, f)
        self.assertFalse(self.sr._acquire_instance_lock(lp))
        # Dead PID stale lock gets cleaned up cleanly
        with open(lp, "w", encoding="utf-8") as f:
            json.dump({"pid": 99999999}, f)
        self.assertTrue(self.sr._acquire_instance_lock(lp))
        self.sr._release_instance_lock(lp)
        self.assertFalse(os.path.exists(lp))

    def test_pid_is_alive_windows_does_not_call_os_kill(self):
        import ctypes

        def _make_fake_kernel32(handle_val, exit_code_val, last_error_val=0):
            k32 = types.SimpleNamespace()

            class _Fn:
                def __init__(self, impl):
                    self._impl = impl
                    self.argtypes = None
                    self.restype = None

                def __call__(self, *args):
                    return self._impl(*args)

            def _open(access, inherit, pid):
                return handle_val

            def _get_exit(handle, out_ptr):
                out_ptr._obj.value = exit_code_val
                return True

            closed = []
            k32.OpenProcess = _Fn(_open)
            k32.GetExitCodeProcess = _Fn(_get_exit)
            k32.CloseHandle = _Fn(lambda h: closed.append(h) or True)
            k32._closed = closed
            return k32

        k32_alive = _make_fake_kernel32(handle_val=123, exit_code_val=259)
        with mock.patch.object(self.sr.os, "name", "nt"), \
             mock.patch.object(self.sr.os, "kill", side_effect=AssertionError("os.kill must not be called on Windows")), \
             mock.patch.object(ctypes, "WinDLL", return_value=k32_alive, create=True), \
             mock.patch.object(ctypes, "get_last_error", return_value=0, create=True):
            self.assertTrue(self.sr._pid_is_alive(4321))
        self.assertEqual(k32_alive._closed, [123])

        k32_dead = _make_fake_kernel32(handle_val=456, exit_code_val=0)
        with mock.patch.object(self.sr.os, "name", "nt"), \
             mock.patch.object(self.sr.os, "kill", side_effect=AssertionError("os.kill must not be called on Windows")), \
             mock.patch.object(ctypes, "WinDLL", return_value=k32_dead, create=True), \
             mock.patch.object(ctypes, "get_last_error", return_value=0, create=True):
            self.assertFalse(self.sr._pid_is_alive(4321))
        self.assertEqual(k32_dead._closed, [456])

        k32_denied = _make_fake_kernel32(handle_val=0, exit_code_val=0)
        with mock.patch.object(self.sr.os, "name", "nt"), \
             mock.patch.object(self.sr.os, "kill", side_effect=AssertionError("os.kill must not be called on Windows")), \
             mock.patch.object(ctypes, "WinDLL", return_value=k32_denied, create=True), \
             mock.patch.object(ctypes, "get_last_error", return_value=5, create=True):
            self.assertTrue(self.sr._pid_is_alive(4321))
        self.assertEqual(k32_denied._closed, [])

        with mock.patch.object(self.sr.os, "name", "nt"), \
             mock.patch.object(self.sr.os, "kill", side_effect=AssertionError("os.kill must not be called on Windows")), \
             mock.patch.object(ctypes, "WinDLL", return_value=k32_denied, create=True), \
             mock.patch.object(ctypes, "get_last_error", return_value=87, create=True):
            self.assertFalse(self.sr._pid_is_alive(4321))


class TestDashboardServerIntegrityParity(unittest.TestCase):
    def test_build_state_surfaces_canonical_integrity_and_divergence(self):
        with tempfile.TemporaryDirectory(prefix="f35_dash_integ_") as td:
            db_path = os.path.join(td, "dash.db")
            jsonl_path = os.path.join(td, "all_rounds.jsonl")
            orig_db = db_manager.get_db_path()
            orig_flask = sys.modules.get("flask")
            os.environ["F35_DISABLE_AUTO_REBUILD"] = "1"
            db_manager.set_db_path(db_path, initialize=True)
            if "flask" not in sys.modules:
                fake_flask = types.ModuleType("flask")
                fake_flask.Flask = None
                fake_flask.Response = object
                fake_flask.request = None
                fake_flask.jsonify = lambda x: x
                fake_flask.send_from_directory = lambda *a, **kw: None
                fake_flask.stream_with_context = lambda x: x
                fake_flask.has_request_context = lambda: False
                fake_flask.redirect = lambda x: x
                fake_flask.session = {}
                sys.modules["flask"] = fake_flask
            try:
                import dashboard_server as ds
                db_manager.ingest_round(
                    {"crash_multiplier": 2.40, "crash_detected_source": "history_strip", "strip_event_id": "D1"},
                    assign_round_number=True,
                    jsonl_mirror_path=jsonl_path,
                    allow_jsonl_mirror=True,
                )
                with mock.patch.object(ds, "resolve_path", side_effect=lambda rel: jsonl_path if "all_rounds" in str(rel) else None):
                    st = ds.build_state()
                self.assertEqual(st["round_feed_source"], "sqlite_db_manager")
                self.assertEqual(st["total_rounds"], 1)
                self.assertTrue(st["data_integrity"]["db_jsonl_in_sync"])
                self.assertEqual(st["data_integrity"]["canonical_rounds"], 1)

                # Introduce drift in JSONL -> build_state must surface degraded parity!
                with open(jsonl_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"round_number": 2, "crash_multiplier": 1.11}) + "\n")
                with mock.patch.object(ds, "resolve_path", side_effect=lambda rel: jsonl_path if "all_rounds" in str(rel) else None):
                    st2 = ds.build_state()
                self.assertFalse(st2["data_integrity"]["db_jsonl_in_sync"])
                self.assertEqual(st2["data_integrity"]["status"], "degraded")
                self.assertEqual(st2["data_integrity"]["parity_status"], "jsonl_ahead")
            finally:
                if orig_flask is None:
                    sys.modules.pop("flask", None)
                else:
                    sys.modules["flask"] = orig_flask
                db_manager.set_db_path(orig_db, initialize=False)


class TestRecoveredRoundsHolderAndProvenance(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="f35_rec_holder_")
        self.db_path = os.path.join(self.tmpdir, "rec.db")
        self.jsonl_path = os.path.join(self.tmpdir, "all_rounds.jsonl")
        self._orig_db = db_manager.get_db_path()
        os.environ["F35_DISABLE_AUTO_REBUILD"] = "1"
        db_manager.set_db_path(self.db_path, initialize=True)

    def tearDown(self):
        db_manager.set_db_path(self._orig_db, initialize=False)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_classify_round_origin_and_live_beats_recovered(self):
        live = {
            "crash_multiplier": 2.40,
            "crash_detected_source": "history_strip",
            "round_start_time": "2026-12-24T01:00:00+00:00",
            "round_duration_seconds": 8.4,
            "player_count_peak": 120,
            "player_count_final": 100,
            "total_bets_placed": 210,
            "bets_won": 80,
            "bets_lost": 130,
        }
        startup = {"crash_multiplier": 2.40, "crash_detected_source": "history_strip_startup"}
        legacy_zero_catchup = {
            "crash_multiplier": 1.85,
            "crash_detected_source": "history_strip_catchup",
            "is_catchup": True,
            "player_count_peak": 0,
            "player_count_final": 0,
            "total_bets_placed": 0,
            "round_duration_seconds": 0.0,
        }
        blank_legacy = {"crash_multiplier": 3.10, "crash_detected_source": "dom_observer"}

        c_live = db_manager.classify_round_origin(live)
        c_start = db_manager.classify_round_origin(startup)
        c_catch = db_manager.classify_round_origin(legacy_zero_catchup)
        c_blank = db_manager.classify_round_origin(blank_legacy)

        self.assertEqual(c_live["round_origin"], "LIVE_VERIFIED")
        self.assertFalse(c_live["is_recovered"])
        self.assertEqual(c_live["telemetry_mode"], "full")
        self.assertTrue(c_live["telemetry_eligible"])

        self.assertEqual(c_start["round_origin"], "RECOVERED_STARTUP")
        self.assertTrue(c_start["is_recovered"])
        self.assertEqual(c_start["telemetry_mode"], "multiplier_only")
        self.assertTrue(c_start["backtest_eligible"])
        self.assertFalse(c_start["telemetry_eligible"])

        self.assertEqual(c_catch["round_origin"], "RECOVERED_CATCHUP")
        self.assertTrue(c_catch["is_recovered"])
        self.assertEqual(c_catch["telemetry_mode"], "multiplier_only")
        self.assertFalse(c_catch["telemetry_eligible"])

        self.assertEqual(c_blank["round_origin"], "RECOVERED_MULT_ONLY")
        self.assertTrue(c_blank["is_recovered"])
        self.assertEqual(c_blank["telemetry_mode"], "multiplier_only")

        # Live verified round MUST always beat blank recovered/catch-up row!
        self.assertTrue(db_manager.better_round_record(live, startup))
        self.assertTrue(db_manager.better_round_record(live, legacy_zero_catchup))

    def test_holder_staging_auto_verification_and_reconcile_cli(self):
        t0 = datetime(2026, 12, 24, 5, 0, 0, tzinfo=timezone.utc)
        # 1. Stage two startup history-container multipliers (PENDING in holder)
        self.assertTrue(
            db_manager.record_recovered_round(
                2.45,
                round_origin="RECOVERED_STARTUP",
                source="history_strip_startup",
                event_time_utc=t0.isoformat(),
                strip_event_id="startup|1|2.45",
            )
        )
        # Duplicate staging with same strip_event_id is idempotent
        self.assertFalse(
            db_manager.record_recovered_round(
                2.45,
                round_origin="RECOVERED_STARTUP",
                source="history_strip_startup",
                event_time_utc=t0.isoformat(),
                strip_event_id="startup|1|2.45",
            )
        )
        self.assertTrue(
            db_manager.record_recovered_round(
                3.80,
                round_origin="RECOVERED_STARTUP",
                source="history_strip_startup",
                event_time_utc=(t0 + timedelta(seconds=120)).isoformat(),
                strip_event_id="startup|2|3.80",
            )
        )
        st_before = db_manager.get_integrity_status(self.jsonl_path)
        self.assertEqual(st_before["recovered_holder_total"], 2)
        self.assertEqual(st_before["recovered_holder_pending"], 2)

        # 2. Live round commits 2.45x within 3s -> automatically marks holder entry SUPERSEDED_BY_LIVE
        res_live = db_manager.ingest_round(
            {
                "crash_multiplier": 2.45,
                "crash_detected_source": "history_strip",
                "round_start_time": (t0 - timedelta(seconds=6)).isoformat(),
                "round_end_time": (t0 + timedelta(seconds=3)).isoformat(),
                "round_duration_seconds": 9.0,
                "player_count_peak": 140,
                "player_count_final": 120,
                "total_bets_placed": 260,
                "bets_won": 100,
                "bets_lost": 160,
                "strip_event_id": "LIVE-245",
            },
            assign_round_number=True,
            jsonl_mirror_path=self.jsonl_path,
            allow_jsonl_mirror=True,
        )
        self.assertTrue(res_live["accepted"])
        self.assertEqual(res_live["record"]["round_origin"], "LIVE_VERIFIED")
        self.assertFalse(res_live["record"]["is_recovered"])

        superseded = db_manager.get_recovered_rounds(status="SUPERSEDED_BY_LIVE")
        self.assertEqual(len(superseded), 1)
        self.assertEqual(superseded[0]["matched_round_number"], 1)

        # 3. Catch-up multiplier-only round enters rounds AND links into recovered_rounds as CANONICAL_RECOVERED
        res_cat = db_manager.ingest_round(
            {
                "crash_multiplier": 1.60,
                "crash_detected_source": "history_strip_catchup",
                "is_catchup": True,
                "round_end_time": (t0 + timedelta(seconds=30)).isoformat(),
                "strip_event_id": "CATCH-160",
            },
            assign_round_number=True,
            jsonl_mirror_path=self.jsonl_path,
            allow_jsonl_mirror=True,
        )
        self.assertTrue(res_cat["accepted"])
        self.assertEqual(res_cat["record"]["round_origin"], "RECOVERED_CATCHUP")
        self.assertTrue(res_cat["record"]["is_recovered"])
        self.assertEqual(res_cat["record"]["telemetry_mode"], "multiplier_only")

        # 4. Verify CLI --reconcile-recovered works cleanly
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "clean_rounds_log.py"), "--db-path", self.db_path, "--reconcile-recovered"],
            capture_output=True, text=True, check=True,
        )
        self.assertIn("Recovered Rounds Holder Verification", proc.stdout)
        self.assertIn("pending=1", proc.stdout)  # 3.80x remains pending until seen

        # 5. Verify full_history_audit & backtest_a4 surface recovered counts cleanly
        import full_history_audit as fha
        import backtest_a4 as ba4
        audit = fha.audit_history_file(self.db_path)
        self.assertEqual(audit["recovered_rows"], 1)
        self.assertEqual(audit["origin_counts"].get("RECOVERED_CATCHUP"), 1)
        rows_b, stats_b = ba4.load_rounds_with_stats(Path(self.db_path))
        self.assertEqual(len(rows_b), 2)
        self.assertEqual(stats_b["recovered_rounds"], 1)
        self.assertEqual(stats_b["multiplier_only_rounds"], 1)
        self.assertEqual(stats_b["origin_counts"].get("LIVE_VERIFIED"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
