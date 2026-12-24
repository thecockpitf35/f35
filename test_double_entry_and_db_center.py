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


if __name__ == "__main__":
    unittest.main(verbosity=2)
