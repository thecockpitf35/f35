#!/usr/bin/env python3
"""
verify_suite.py — Concrete verification suite for chartpro995.py and companion modules.

Executes:
  1. Syntax & AST layout/callback integrity checks on chartpro995.py
  2. Badge asset route resolution & lifecycle shutdown hook checks
  3. Real unit & persistence tests on drawing_tools.py (CRUD, atomic JSON, Plotly relayout)
  4. Real unit, chunking, truncation-recovery, dedup/reorder & ring-buffer tests on feed_reliability.py
  5. Numerical indicator tests on chart_indicators.py (auto-runs when numpy/pandas are installed)

Usage:
  python verify_suite.py
"""

from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _ensure_pd_np_shims_for_feed_tests() -> bool:
    """
    Provide minimal in-memory DataFrame/Timestamp/np shims ONLY when running inside
    a stdlib-only container (no numpy/pandas installed) so feed_reliability.py I/O,
    dedup, reordering, chunk indexing, and ring buffer logic can execute end-to-end.
    Returns True if real numpy/pandas were used, False if lightweight shims were injected.
    """
    try:
        import numpy  # noqa: F401
        import pandas  # noqa: F401
        return True
    except ImportError:
        pass

    import math
    from datetime import datetime, timezone

    np_mod = types.ModuleType("numpy")
    np_mod.int64 = int
    np_mod.float64 = float
    np_mod.ndarray = list
    np_mod.isfinite = math.isfinite
    np_mod.isnan = math.isnan
    np_mod.isinf = math.isinf
    np_mod.arange = lambda a, b=None, step=1, dtype=None: list(
        range(0 if b is None else int(a), int(a if b is None else b), int(step))
    )
    sys.modules["numpy"] = np_mod

    class _MiniSeries(list):
        def to_numpy(self, dtype=None):
            return list(self)

    class _MiniTimestamp:
        def __init__(self, dt: datetime, naive: bool = False):
            self._dt = dt.replace(tzinfo=None) if naive else (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))
            self.tzinfo = None if naive else self._dt.tzinfo
            ts_dt = self._dt if self._dt.tzinfo else self._dt.replace(tzinfo=timezone.utc)
            self.value = int(ts_dt.timestamp() * 1_000_000_000)

        def tz_convert(self, _tz: str) -> "_MiniTimestamp":
            return _MiniTimestamp(self._dt.astimezone(timezone.utc), naive=False)

        def tz_localize(self, tz) -> "_MiniTimestamp":
            return _MiniTimestamp(self._dt, naive=(tz is None))

        def to_pydatetime(self) -> datetime:
            return self._dt

    class _MiniDF:
        def __init__(self, rows=None, columns=None):
            self._rows = list(rows or [])
            self.columns = list(columns or (list(self._rows[0].keys()) if self._rows else []))

        @property
        def empty(self) -> bool:
            return len(self._rows) == 0

        def __len__(self) -> int:
            return len(self._rows)

        def __getitem__(self, key):
            return _MiniSeries(r.get(key) for r in self._rows)

        def copy(self):
            return _MiniDF([dict(r) for r in self._rows], list(self.columns))

    pd_mod = types.ModuleType("pandas")
    pd_mod.DataFrame = _MiniDF

    def _to_datetime(val, format=None, errors="raise"):
        if isinstance(val, datetime):
            return val
        s = str(val).strip()
        if format:
            return datetime.strptime(s, format)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)

    pd_mod.to_datetime = _to_datetime
    pd_mod.Timestamp = lambda x: x if isinstance(x, _MiniTimestamp) else _MiniTimestamp(_to_datetime(x))
    sys.modules["pandas"] = pd_mod
    return False


HAS_REAL_NUMPY_PANDAS = _ensure_pd_np_shims_for_feed_tests()

import drawing_tools  # noqa: E402
import feed_reliability  # noqa: E402
import cockpit_config  # noqa: E402


class TestChartProIntegrationContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.chart_path = HERE / "chartpro995.py"
        cls.source = cls.chart_path.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source, filename=str(cls.chart_path))

    def test_ast_valid_and_all_callback_ids_exist_in_layout(self) -> None:
        layout_ids = set()
        callback_ids = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "id" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        layout_ids.add(kw.value.value)
                func_name = ""
                if isinstance(node.func, ast.Name):
                    func_name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    func_name = node.func.attr
                if func_name in ("Output", "Input", "State") and node.args:
                    a0 = node.args[0]
                    if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                        callback_ids.add(a0.value)

        missing = sorted(callback_ids - layout_ids)
        self.assertEqual(missing, [], f"Dash callback IDs missing from layout: {missing}")
        self.assertGreaterEqual(len(layout_ids), 100)
        self.assertIn("dashboard-view-select", layout_ids)
        self.assertIn("cockpit-splash-overlay", layout_ids)
        self.assertIn("splash-interval", layout_ids)
        self.assertIn("splash-audio-toggle-btn", layout_ids)
        self.assertIn("vol-compare-mode", layout_ids)

    def test_no_duplicate_dash_outputs(self) -> None:
        seen_outputs = {}
        duplicates = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                func_name = ""
                if isinstance(node.func, ast.Name):
                    func_name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    func_name = node.func.attr
                if func_name == "Output" and len(node.args) >= 2:
                    a0, a1 = node.args[0], node.args[1]
                    if (
                        isinstance(a0, ast.Constant)
                        and isinstance(a0.value, str)
                        and isinstance(a1, ast.Constant)
                        and isinstance(a1.value, str)
                    ):
                        key = (a0.value, a1.value)
                        if key in seen_outputs:
                            duplicates.append((key, seen_outputs[key], node.lineno))
                        else:
                            seen_outputs[key] = node.lineno
        self.assertEqual(duplicates, [], f"Duplicate Dash Outputs found: {duplicates}")

    def test_required_hardening_symbols_and_shutdown_hooks(self) -> None:
        required_tokens = [
            "atexit.register(_feed_engine.stop)",
            "_engine_lock = threading.RLock()",
            "_feed_engine = FeedReliabilityEngine(",
            "_drawing_store = DrawingStore(",
            "def _find_cockpit_badge_file(",
            "def _find_cockpit_backdrop_file(",
            "def _serve_cockpit_backdrop(",
            "_BADGE_FALLBACK_SVG",
            "def _get_theme(",
            "def update_startup_splash(",
            "_AGM_INFLIGHT_LOCK.acquire(blocking=False)",
            "_CSV_INFLIGHT_LOCK.acquire(blocking=False)",
            "_CHART_INFLIGHT_LOCK.acquire(blocking=False)",
            "_NRO_INFLIGHT_LOCK.acquire(blocking=False)",
            "def toggle_dashboard_view(",
            "compute_wilder_rsi(",
            "compute_macd(",
            "compute_directional_volume_colors(",
            "decimate_minmax_indices(",
            "_SIGNAL_CALIBRATOR = CausalSignalCalibrator(",
            "_CONFIG_MGR = get_config_manager()",
            "extract_causal_signal_features(",
            "score_candidate_target(",
        ]
        for tok in required_tokens:
            self.assertIn(tok, self.source, f"Missing expected integration contract: {tok}")

    def test_splash_vertical_text_stack_and_nonblocking_contracts(self) -> None:
        # Exact vertical text stack order inside cockpit-splash-overlay
        idx_badge = self.source.index('id="splash-badge-img"')
        idx_title = self.source.index('html.H1("THE COCKPIT"', idx_badge)
        idx_motto = self.source.index('html.Div("WE LOCK, WE STRIKE, IT NEVER ESCAPES."', idx_title)
        idx_ver = self.source.index('html.Div("Armageddon v15.3 · Version 15.3"', idx_motto)
        idx_prog = self.source.index('id="splash-progress-pct"', idx_ver)
        self.assertTrue(idx_badge < idx_title < idx_motto < idx_ver < idx_prog)

        # update_startup_splash must be lock-free (calls get_health_fast, never calls refresh_data)
        splash_fn_node = next(
            (n for n in ast.walk(self.tree) if isinstance(n, ast.FunctionDef) and n.name == "update_startup_splash"),
            None,
        )
        self.assertIsNotNone(splash_fn_node)
        called_names = set()
        for n in ast.walk(splash_fn_node):
            if isinstance(n, ast.Call):
                if isinstance(n.func, ast.Name):
                    called_names.add(n.func.id)
                elif isinstance(n.func, ast.Attribute):
                    called_names.add(n.func.attr)
        used_names = {n.id for n in ast.walk(splash_fn_node) if isinstance(n, ast.Name)}
        self.assertIn("get_health_fast", called_names)
        self.assertNotIn("refresh_data", called_names)
        self.assertNotIn("_engine_lock", used_names)

        # No unsafe raw THEMES[theme] inside callbacks
        self.assertNotIn("THEMES[theme]", self.source)

    def test_badge_and_backdrop_assets_present_in_workspace(self) -> None:
        # Relative to public/python_upgrade -> public/assets/aistudio
        assets_dir = HERE.parent / "assets" / "aistudio"
        badge = assets_dir / "The_Cockpit_Armageddon_Trading_Badge_Updated_d97c5d81.png"
        backdrop = assets_dir / "image_4ce459cf.png"
        self.assertTrue(badge.is_file(), f"Primary badge missing at {badge}")
        self.assertGreater(badge.stat().st_size, 100_000)
        self.assertTrue(backdrop.is_file(), f"Splash backdrop missing at {backdrop}")
        self.assertGreater(backdrop.stat().st_size, 100_000)


class TestDrawingTools(unittest.TestCase):
    def test_crud_persistence_and_relayout_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fpath = os.path.join(td, "chart_drawings.json")
            store = drawing_tools.DrawingStore(fpath)
            self.assertEqual(store.list_all(), [])

            d1 = store.add_trendline(100, 1.5, 220, 4.25, label="Trend A")
            d2 = store.add_sr_level(2.0, kind="support")
            d3 = store.add_sr_zone(150, 260, 8.0, 12.0, kind="resistance")
            self.assertEqual(len(store.list_all()), 3)

            # Reload from disk into fresh instance
            reloaded = drawing_tools.DrawingStore(fpath)
            items = reloaded.list_all()
            self.assertEqual(len(items), 3)
            self.assertEqual(items[0]["id"], d1["id"])
            self.assertEqual(items[1]["type"], "sr_level")
            self.assertEqual(items[2]["type"], "sr_zone")

            # Plotly relayout shape edit sync (index 0 = trendline, index 1 = sr_level)
            changed = reloaded.apply_plotly_relayout_edits(
                {
                    "shapes[0].x0": 105,
                    "shapes[0].y0": 1.85,
                    "shapes[1].y0": 2.35,
                    "shapes[1].y1": 2.35,
                }
            )
            self.assertTrue(changed)
            updated = reloaded.list_all()
            self.assertEqual(updated[0]["x0"], 105)
            self.assertAlmostEqual(updated[0]["y0"], 1.85, places=4)
            self.assertAlmostEqual(updated[1]["y"], 2.35, places=4)

            # Non-shape relayout returns False
            self.assertFalse(reloaded.apply_plotly_relayout_edits({"xaxis.range[0]": 50}))

            # Shape conversion with custom x_resolver (round_idx -> timestamp)
            shapes, annots = reloaded.to_plotly_shapes_and_annotations(
                x_min=0,
                x_max=500,
                x_resolver=lambda x: f"R#{x}",
            )
            self.assertEqual(len(shapes), 3)
            self.assertEqual(shapes[0]["x0"], "R#105")
            self.assertEqual(shapes[1]["x0"], 0)
            self.assertEqual(shapes[1]["x1"], 500)
            self.assertGreaterEqual(len(annots), 1)

            # Delete & clear
            self.assertTrue(reloaded.delete_by_id(d3["id"]))
            self.assertEqual(len(reloaded.list_all()), 2)
            reloaded.clear_all()
            self.assertEqual(reloaded.list_all(), [])

    def test_corrupt_json_file_recovers_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fpath = os.path.join(td, "corrupt.json")
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("{bad json")
            store = drawing_tools.DrawingStore(fpath)
            self.assertEqual(store.list_all(), [])


class TestFeedReliability(unittest.TestCase):
    @staticmethod
    def _write_jsonl_rows(path: str, start_idx: int, count: int, mode: str = "a") -> None:
        with open(path, mode, encoding="utf-8") as f:
            for k in range(count):
                idx = start_idx + k
                rec = {
                    "round_id": f"rnd_{idx}",
                    "round_end_time": f"2026-12-12T{(idx // 3600) % 24:02d}:{(idx // 60) % 60:02d}:{idx % 60:02d}",
                    "crash_multiplier": round(1.0 + ((idx * 37) % 500) / 25.0, 2),
                    "total_bets_placed": 2000 + (idx % 700),
                    "player_count_final": 300 + (idx % 120),
                    "session_id": "sess_test",
                }
                f.write(json.dumps(rec) + "\n")

    def test_parse_jsonl_record_variants_and_malformed_rejection(self) -> None:
        self.assertIsNone(feed_reliability.parse_jsonl_record(""))
        self.assertIsNone(feed_reliability.parse_jsonl_record("{not-json"))
        self.assertIsNone(feed_reliability.parse_jsonl_record('{"crash_multiplier": 2.5}'))  # missing ts

        rec = feed_reliability.parse_jsonl_record(
            json.dumps(
                {
                    "round_end_time": "2026-12-12T10:15:30",
                    "crash_multiplier": 12.34,
                    "live_bets_peak": 4500,
                    "player_count_peak": 612,
                    "round_id": "r42",
                }
            )
        )
        self.assertIsNotNone(rec)
        self.assertAlmostEqual(rec["crash"], 12.34)
        self.assertEqual(rec["total_bets"], 4500)
        self.assertEqual(rec["players"], 612)
        self.assertEqual(rec["round_id"], "r42")
        self.assertGreater(rec["ts_ns"], 0)

    def test_dedup_and_out_of_order_reordering(self) -> None:
        buf = feed_reliability.DeduplicatingReorderBuffer(dedup_capacity=50)
        r1 = feed_reliability.parse_jsonl_record(
            '{"round_id":"1","round_end_time":"2026-12-12T10:00:01","crash_multiplier":1.5}'
        )
        r2 = feed_reliability.parse_jsonl_record(
            '{"round_id":"2","round_end_time":"2026-12-12T10:00:05","crash_multiplier":3.2}'
        )
        r3_ooo = feed_reliability.parse_jsonl_record(
            '{"round_id":"3","round_end_time":"2026-12-12T10:00:03","crash_multiplier":2.1}'
        )
        out = buf.accept_batch([r1, r2, dict(r2), r3_ooo])
        self.assertEqual(buf.dedup_dropped, 1)
        self.assertEqual(buf.reordered_count, 1)
        self.assertEqual([o["crash"] for o in out], [1.5, 2.1, 3.2])

        # Capacity eviction test
        batch = []
        for i in range(10, 130):
            rec = feed_reliability.parse_jsonl_record(
                json.dumps(
                    {
                        "round_id": f"ev_{i}",
                        "round_end_time": f"2026-12-12T11:{(i // 60) % 60:02d}:{i % 60:02d}",
                        "crash_multiplier": 1.25,
                    }
                )
            )
            batch.append(rec)
        buf.accept_batch(batch)
        self.assertLessEqual(len(buf._seen_set), 50)

    def test_history_chunk_index_lazy_paging_and_truncation_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            jpath = os.path.join(td, "all_rounds.jsonl")
            self._write_jsonl_rows(jpath, 0, 2600, mode="w")

            engine = feed_reliability.FeedReliabilityEngine(
                jsonl_path=jpath,
                ring_capacity=2200,
                initial_tail_rows=500,
                stale_after_sec=30.0,
            )
            self.assertGreater(engine.poll_once(), 0)
            h1 = engine.get_health()
            self.assertEqual(h1.total_indexed_rows, 2600)
            self.assertEqual(h1.loaded_rows, 500)
            self.assertEqual(h1.state, "ONLINE")

            # Lazy backward load up to requested 1,600 (within 2,200 ring capacity)
            added = engine.ensure_history_loaded(1600)
            self.assertGreater(added, 0)
            h2 = engine.get_health()
            self.assertEqual(h2.loaded_rows, 1600)

            # Append 900 live rows -> total 3,500; ring buffer strictly capped at 2,200
            self._write_jsonl_rows(jpath, 2600, 900, mode="a")
            engine.poll_once()
            h3 = engine.get_health()
            self.assertEqual(h3.total_indexed_rows, 3500)
            self.assertLessEqual(h3.loaded_rows, 2200)

            # Inject duplicate live line -> dedup_dropped increments cleanly
            with open(jpath, "r", encoding="utf-8") as f:
                last_line = f.readlines()[-1]
            with open(jpath, "a", encoding="utf-8") as f:
                f.write(last_line)
            engine.poll_once()
            self.assertGreaterEqual(engine.get_health().dedup_dropped, 1)

            # Exponential backoff with jitter stays bounded in [0.5 * ceiling, ceiling]
            for attempt in range(1, 8):
                b = engine._compute_backoff(attempt)
                ceiling = min(30.0, 0.5 * (2 ** min(attempt, 8)))
                self.assertGreaterEqual(b, 0.5 * ceiling - 1e-3)
                self.assertLessEqual(b, ceiling + 1e-3)

            # File truncation / rotation recovery resets generation & reloads cleanly
            gen_before = engine.get_generation()
            self._write_jsonl_rows(jpath, 10000, 120, mode="w")
            engine.poll_once()
            self.assertGreater(engine.get_generation(), gen_before)
            self.assertEqual(engine.get_health().loaded_rows, 120)
            engine.stop()

    def test_large_archive_tail_first_startup_no_churn(self) -> None:
        """
        Verify >8 MB archive initializes straight to live tail on poll #1 with zero
        subsequent 2 MB catch-up churn, while still supporting lazy backward paging.
        """
        with tempfile.TemporaryDirectory() as td:
            jpath = os.path.join(td, "large_all_rounds.jsonl")
            # Write ~52,000 rows (~9 MB+) with padding so file exceeds 8_000_000 bytes
            with open(jpath, "w", encoding="utf-8") as f:
                pad = "x" * 40
                for idx in range(52000):
                    rec = {
                        "round_id": f"lg_{idx}_{pad}",
                        "round_end_time": f"2026-12-12T{(idx // 3600) % 24:02d}:{(idx // 60) % 60:02d}:{idx % 60:02d}",
                        "crash_multiplier": round(1.0 + (idx % 200) / 10.0, 2),
                        "total_bets_placed": 3000 + (idx % 500),
                        "player_count_final": 400 + (idx % 90),
                    }
                    f.write(json.dumps(rec) + "\n")

            file_size = os.path.getsize(jpath)
            self.assertGreater(file_size, 8_500_000)

            engine = feed_reliability.FeedReliabilityEngine(
                jsonl_path=jpath,
                ring_capacity=5000,
                initial_tail_rows=600,
            )
            t0 = time.perf_counter()
            accepted = engine.poll_once()
            elapsed = time.perf_counter() - t0
            self.assertEqual(accepted, 600)
            self.assertLess(elapsed, 5.0)

            h = engine.get_health_fast()
            self.assertEqual(h.total_indexed_rows, 52000)
            self.assertEqual(h.loaded_rows, 600)
            self.assertEqual(h.version, 1)
            self.assertEqual(engine._last_file_pos, file_size)

            # Second poll with no new lines must do zero catch-up work
            self.assertEqual(engine.poll_once(), 0)
            self.assertEqual(engine.get_health_fast().version, 1)

            # Backward lazy paging still works across earlier chunks
            loaded_after = engine.ensure_history_loaded(1800)
            self.assertEqual(loaded_after, 1800)
            engine.stop()


import signal_hit_timing  # noqa: E402
import backbone_guardian  # noqa: E402


class TestSignalHitTimingAndGaps(unittest.TestCase):
    @staticmethod
    def _ref_below_streak(crashes: list, thr: float) -> int:
        cnt = 0
        for v in reversed(crashes):
            if float(v) < float(thr):
                cnt += 1
            else:
                break
        return cnt

    def test_canonical_round_idx_parity_100k_offset_and_hit_reset(self) -> None:
        # Simulate canonical global round_idx at 103,000+ (tail slice anchored at 100,705)
        # Previously chartpro995.py mixed local 0..2500 slice index with 103k global round_idx!
        base_ridx = 100705
        crashes = [1.45, 2.30, 105.0, 1.20, 55.2, 1.80, 12.4, 1.15, 3.10, 1.90]
        ridxs = [base_ridx + i for i in range(len(crashes))]

        shtc = signal_hit_timing.SignalHitTimingCalibrator({"gap_censor_sec": 180.0})
        shtc.bootstrap_from_crashes(
            crashes,
            targets=signal_hit_timing.DEFAULT_TRACKED_T,
            start_round_idx=base_ridx,
            round_indices=ridxs,
        )

        # Verify SHTC.live_dry == TopCard.Below across ALL thresholds (zero 100k+ jump!)
        for row in shtc.dashboard_rows():
            t = row["T"]
            expected_below = self._ref_below_streak(crashes, t)
            if expected_below < len(crashes):
                self.assertEqual(row["live_dry"], expected_below, f"Mismatch for T={t}")
            self.assertLess(row["live_dry"], 50)

        # Now feed a 155.09x hit at next canonical round_idx + cache invalidation check
        before_100 = shtc.get_target_stats(100.0)
        n_before = before_100["n"]
        next_r = ridxs[-1] + 1
        crashes.append(155.09)
        shtc.observe_crash(155.09, next_r)

        after_100 = shtc.get_target_stats(100.0)
        self.assertEqual(after_100["live_dry"], 0)
        self.assertEqual(after_100["dry_mean_ratio"], 0.0)
        self.assertEqual(after_100["n"], n_before + 1)
        self.assertEqual(after_100["live_dry"], self._ref_below_streak(crashes, 100.0))

        # Subsequent non-hit round advances live_dry by +1 identically
        crashes.append(1.32)
        shtc.observe_crash(1.32, next_r + 1)
        after_next = shtc.get_target_stats(100.0)
        self.assertEqual(after_next["live_dry"], 1)
        self.assertEqual(after_next["live_dry"], self._ref_below_streak(crashes, 100.0))

    def test_feed_outage_gap_censors_inter_hit_stats_and_jsonl_hydration(self) -> None:
        # 5.5-hour outage gap between 12:00:00 and 17:30:00 must NOT inflate inter-hit gap stats
        with tempfile.TemporaryDirectory() as td:
            jpath = os.path.join(td, "gap_test.jsonl")
            rows = [
                {"round_end_time": "2026-12-12T11:59:50", "crash_multiplier": 60.0, "total_bets_placed": 2200, "player_count_final": 310},
                {"round_end_time": "2026-12-12T11:59:55", "crash_multiplier": 1.4, "total_bets_placed": 2100, "player_count_final": 300},
                {"round_end_time": "2026-12-12T12:00:00", "crash_multiplier": 1.8, "total_bets_placed": 0, "player_count_final": 0},
                # 5.5-hour missing window!
                {"round_end_time": "2026-12-12T17:30:00", "crash_multiplier": 1.2, "total_bets_placed": 2400, "player_count_final": 340},
                {"round_end_time": "2026-12-12T17:30:10", "crash_multiplier": 75.0, "total_bets_placed": 2600, "player_count_final": 350},
                {"round_end_time": "2026-12-12T17:30:20", "crash_multiplier": 52.0, "total_bets_placed": 2700, "player_count_final": 360},
            ]
            with open(jpath, "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")

            shtc = signal_hit_timing.SignalHitTimingCalibrator({"gap_censor_sec": 180.0})
            processed = shtc.bootstrap_from_jsonl(jpath)
            self.assertEqual(processed, 6)
            st50 = shtc.get_target_stats(50.0)
            # Only the continuous gap (row 5 -> row 6 = 1) should be recorded; row 1 -> row 5 crossed outage!
            self.assertEqual(st50["n"], 1)
            self.assertEqual(st50["censored_breaks"], 1)
            self.assertEqual(st50["live_dry"], 0)

            # FeedReliabilityEngine must detect vol_valid=False dropout and is_gap_break=True
            eng = feed_reliability.FeedReliabilityEngine(jpath, ring_capacity=2000, initial_tail_rows=500)
            eng.poll_once()
            h = eng.get_health_fast()
            self.assertEqual(h.gap_breaks_in_window, 1)
            self.assertEqual(h.vol_dropout_count, 1)
            eng.stop()


class TestBackboneGuardianAndSizing(unittest.TestCase):
    def test_campaign_sizing_and_ruin_schedule(self) -> None:
        s50 = backbone_guardian.compute_campaign_schedule(
            50.0,
            {"n": 100, "mean": 57.2, "median": 40.0, "sd": 53.08, "se": 8.09, "p10": 3.0, "p90": 142.0},
        )
        s100 = backbone_guardian.compute_campaign_schedule(
            100.0,
            {"n": 100, "mean": 79.3, "median": 66.0, "sd": 69.91, "se": 12.56, "p10": 7.0, "p90": 170.0},
        )
        self.assertEqual(s50["regimes"][2]["break_even_round"], 49)
        self.assertEqual(s100["regimes"][2]["break_even_round"], 99)
        for row in s50["regimes"] + s100["regimes"]:
            self.assertGreaterEqual(row["bankroll_1pct_ruin"], row["bankroll_5pct_ruin"])
            self.assertGreater(row["p_campaign_win"], 0.0)

    def test_guardian_detects_backbone_shift_and_enforces_revalidation(self) -> None:
        import random
        rng = random.Random(42)
        g = backbone_guardian.BackboneGuardian(revalidation_rounds=60)
        # Feed 250 deterministic IID Provably Fair Pareto draws: P(X >= x) = 0.97 / x
        for i in range(1, 251):
            u = max(1e-6, rng.random())
            raw_c = 0.97 / u
            c = 1.00 if raw_c < 1.0 else round(min(raw_c, 5000.0), 2)
            st = g.observe(c, i, ts_epoch=1700000000.0 + i * 5.0)
        self.assertEqual(st["posture"], backbone_guardian.POSTURE_NORMAL, f"Unexpected alarms: {st}")
        self.assertEqual(st["exposure_mult"], 1.0)

        # Inject severe cold backbone regime shift (all < 1.35x for 130 rounds) -> must lock DEFENSIVE/STAND-DOWN
        for i in range(251, 381):
            st = g.observe(1.12, i, ts_epoch=1700000000.0 + i * 5.0)
        self.assertIn(st["posture"], (backbone_guardian.POSTURE_DEFENSIVE, backbone_guardian.POSTURE_STAND_DOWN))
        self.assertLess(st["exposure_mult"], 1.0)

    def test_archive_analyzer_pipeline_on_temp_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            jpath = os.path.join(td, "sample_archive.jsonl")
            with open(jpath, "w", encoding="utf-8") as f:
                for idx in range(1, 1201):
                    # Deterministic multi-class sequence with rare 60x / 120x hits & an outage at idx=600
                    ts_off = idx * 5 + (20000 if idx >= 600 else 0)
                    hh = (ts_off // 3600) % 24
                    mm = (ts_off // 60) % 60
                    ss = ts_off % 60
                    crash = 120.0 if idx % 110 == 0 else (60.0 if idx % 55 == 0 else (2.4 if idx % 2 == 0 else 1.3))
                    rec = {
                        "round_end_time": f"2026-12-12T{hh:02d}:{mm:02d}:{ss:02d}",
                        "crash_multiplier": crash,
                        "total_bets_placed": 0 if idx == 400 else 2500 + (idx % 300),
                        "player_count_final": 320 + (idx % 40),
                    }
                    f.write(json.dumps(rec) + "\n")
            rep = backbone_guardian.analyze_real_archive(jpath, n_splits=3, purge_rounds=40)
            self.assertEqual(rep["total_rounds"], 1200)
            self.assertEqual(rep["outage_gaps_count"], 1)
            self.assertEqual(rep["vol_dropouts_count"], 1)
            self.assertIn("50x", rep["hazard_study"])
            self.assertIn("100x", rep["purged_walk_forward"])

    def test_causal_calibrator_kill_switch_and_right_censored_features(self) -> None:
        import random
        rng = random.Random(101)
        # 1. Pure IID Pareto sequence -> purged ablation MUST lock Kill-Switch (w_shtc=0.0)
        rows = []
        for i in range(1, 2501):
            u = max(1e-6, rng.random())
            c = max(1.0, round(min(0.97 / u, 5000.0), 2))
            rows.append((c, 1700000000.0 + i * 5.0, True, 2500.0, 320.0))

        abl = backbone_guardian.run_walkforward_ablation(rows, n_splits=4, purge_rounds=80, targets=(50.0, 100.0))
        self.assertIn("50x", abl["per_target"])
        self.assertIn("100x", abl["per_target"])
        for t_key in ("50x", "100x"):
            arms = abl["per_target"][t_key]["arms"]
            self.assertIn("baseline", arms)
            self.assertIn("plus_shtc", arms)
            self.assertIn("plus_shtc_guardian", arms)

        cal = backbone_guardian.CausalSignalCalibrator()
        cal_stat = cal.apply_walkforward_calibration({"purged_walk_forward": {}, "ablation": abl})
        self.assertFalse(cal_stat["shtc_signal_active"])
        self.assertEqual(cal_stat["total_shtc_weight"], 0.0)

        # Verify SHTC causal features & Guardian posture tail-penalty scoring
        shtc = signal_hit_timing.SignalHitTimingCalibrator()
        shtc.bootstrap_from_crashes([r[0] for r in rows[:400]], targets=signal_hit_timing.DEFAULT_TRACKED_T)
        feats = shtc.extract_causal_signal_features([1.5, 2.0, 5.0, 50.0, 100.0, 500.0], vol_valid=False, vol_rel_chg=2.5)
        # vol_valid=False must mask volatile volume surge cleanly to 0.0
        self.assertEqual(feats["vol_rel_chg"], 0.0)
        st500 = feats["per_target"][500.0]
        self.assertIn("gap_z", st500)
        self.assertIn("gap_pct", st500)
        self.assertIn("reliability_weight", st500)

        sc_norm = cal.score_candidate_target(5.0, feats, {"posture": "NORMAL", "exposure_mult": 1.0, "cap_mult": 1.0})
        sc_def = cal.score_candidate_target(5.0, feats, {"posture": "DEFENSIVE", "exposure_mult": 0.25, "cap_mult": 0.5})
        self.assertGreater(sc_norm["total_score"], sc_def["total_score"])
        self.assertEqual(sc_norm["shtc_weight_applied"], 0.0)

        sc_sd = cal.score_candidate_target(2.0, feats, {"posture": "STAND-DOWN", "exposure_mult": 0.0, "cap_mult": 0.0})
        self.assertEqual(sc_sd["total_score"], 0.0)


class TestCockpitConfigAndWaveModeling(unittest.TestCase):
    def test_precedence_and_legacy_yaml_conflict_audit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ypath = os.path.join(td, "config_enhanced.yaml")
            with open(ypath, "w", encoding="utf-8") as f:
                f.write(
                    "\n".join([
                        "bot:",
                        "  min_stake: 2.0",
                        "  bare_min_balance: 120.0",
                        "strategy:",
                        "  min_T: 1",
                        "  max_T: 7",
                        "  T: 6",
                        "  overload_entry_threshold: 0.50",
                        "  max_cooldown_rounds: 40",
                        "  house_edge: 0.12",
                        "intelligence:",
                        "  force_shtc_active: true",
                        "  precision:",
                        "    t2_unit_floor: 5.0",
                    ])
                )
            mgr = cockpit_config.CockpitConfigManager(yaml_paths=(ypath,))
            snap = mgr.get_snapshot()
            keys = {c["key"] for c in snap["conflicts"]}
            self.assertIn("house_edge", keys)
            self.assertIn("intelligence.force_shtc_active", keys)
            self.assertIn("strategy.min_T", keys)
            self.assertIn("strategy.overload_entry_threshold", keys)
            self.assertIn("strategy.max_cooldown_rounds", keys)

            # Tier-1 invariants & clamped bounds enforced cleanly
            self.assertAlmostEqual(snap["invariants"]["house_edge"], 0.03)
            self.assertGreaterEqual(snap["live"]["dynamic_T_min"], 2)
            self.assertGreaterEqual(snap["live"]["overload_entry_threshold"], 0.60)
            self.assertLessEqual(snap["live"]["max_cooldown_rounds"], 16)
            # Second reload with identical mtime is a no-op cache hit
            self.assertFalse(mgr.reload_if_changed(force=False))

    def test_wave_session_sub2x_cycle_winsorized_bands_and_antishock(self) -> None:
        # 1. Winsorization shields structural gap expectation from single extreme drought outlier
        clean_gaps = [18, 22, 19, 25, 17, 21, 20, 24, 16, 23, 19, 21, 20, 22]
        with_outlier = clean_gaps + [260]
        w_ref = cockpit_config.compute_winsorized_gap_reference(with_outlier, target=20.0)
        self.assertLess(w_ref["winsor_mean"], w_ref["raw_mean"])

        # 2. Wave tracker detects POST_OUTAGE -> SUB2X_GRIND -> SPIKE_EXPANSION without whipsaw
        mgr = cockpit_config.CockpitConfigManager(yaml_paths=())
        t0 = 1700000000.0
        # Warm equilibrium first
        for i in range(1, 35):
            c = 2.4 if i % 2 == 0 else 1.4
            snap = mgr.step_round(c, i, ts_epoch=t0 + i * 5.0)
        self.assertEqual(snap["wave"]["phase"], cockpit_config.WAVE_EQUILIBRIUM)

        # Inject sustained <2x grind cycle (24 rounds <2x with occasional brief recovery)
        for j in range(35, 65):
            c = 2.1 if j % 8 == 0 else 1.25
            snap = mgr.step_round(c, j, ts_epoch=t0 + j * 5.0)
        self.assertEqual(snap["wave"]["phase"], cockpit_config.WAVE_SUB2X_GRIND)
        self.assertGreater(snap["wave"]["sub2x_pressure"], 0.35)
        self.assertLessEqual(snap["live"]["secondary_target_ceiling"], 2.0)

        # Trigger STAND-DOWN via Guardian -> overrides cap_mult=0.0 coherently
        snap_sd = mgr.step_round(
            1.1,
            65,
            ts_epoch=t0 + 65 * 5.0,
            guardian_status={"posture": "STAND-DOWN", "cap_mult": 0.0},
        )
        self.assertEqual(snap_sd["live"]["campaign_cap_mult"], 0.0)
        self.assertEqual(snap_sd["live"]["secondary_target_ceiling"], 1.5)

        # Outage break > gap_censor_sec forces POST_OUTAGE_REWARM
        snap_gap = mgr.step_round(2.5, 66, ts_epoch=t0 + 65 * 5.0 + 400.0, gap_sec=400.0)
        self.assertEqual(snap_gap["wave"]["phase"], cockpit_config.WAVE_POST_OUTAGE)

    def test_static_vs_dynamic_config_ablation(self) -> None:
        import random
        rng = random.Random(77)
        rows = []
        t_cur = 1700000000.0
        for i in range(1, 451):
            t_cur += 5.0 if i != 220 else 600.0  # includes an outage boundary
            if 120 <= i <= 180:
                c = 1.25 if i % 6 != 0 else 2.2  # acute sub-2x grind wave
            else:
                u = max(1e-6, rng.random())
                c = max(1.0, round(min(0.97 / u, 500.0), 2))
            rows.append((c, t_cur, True, 2500.0, 320.0))

        rep = backbone_guardian.run_static_vs_dynamic_config_ablation(rows)
        self.assertIn("static_legacy_config", rep["arms"])
        self.assertIn("dynamic_wave_config", rep["arms"])
        self.assertGreater(rep["arms"]["static_legacy_config"]["legacy_false_overload_flags"], 0)
        self.assertIn(cockpit_config.WAVE_SUB2X_GRIND, rep["wave_phase_counts"])
        self.assertIn(cockpit_config.WAVE_POST_OUTAGE, rep["wave_phase_counts"])

    def test_production_yaml_v15_2_parsing_conflicts_and_engine_compliance(self) -> None:
        prod_yaml = HERE.parent / "assets" / "aistudio" / "config_enhanced__3__7c9bea21.yaml"
        self.assertTrue(prod_yaml.is_file(), f"Uploaded config YAML missing at {prod_yaml}")

        # 1. Verify stdlib fallback YAML parser handles multi-line lists and list-of-dicts identically
        raw_text = prod_yaml.read_text(encoding="utf-8")
        parsed = cockpit_config._fallback_parse_simple_yaml(raw_text)
        self.assertEqual(
            parsed["t_regime_policy"]["safe_actions"],
            ["EXPLOIT_AGGRESSIVE", "EXPLOIT_MILD", "STANDARD"],
        )
        self.assertEqual(parsed["t_regime_policy"]["unsafe_actions"], ["DEFEND"])
        self.assertIn("/status", parsed["secondary_telegram"]["allowed_commands"])
        self.assertEqual(len(parsed["f35_cockpit_broadcast"]["channels"]), 2)
        self.assertEqual(parsed["f35_cockpit_broadcast"]["channels"][0]["name"], "vip_private")
        self.assertEqual(parsed["f35_cockpit_broadcast"]["channels"][1]["events"], ["WIN"])

        # 2. Load exact production YAML via CockpitConfigManager and verify all v15.2 conflict audits
        mgr = cockpit_config.CockpitConfigManager(yaml_paths=(str(prod_yaml),))
        snap = mgr.get_snapshot()
        conflict_keys = {c["key"] for c in snap["conflicts"]}
        expected_conflicts = {
            "bot.max_start_stake_vs_auto_scale_max_units",
            "strategy.M_vs_base_M",
            "strategy.stop_loss_vs_dry_run_balance",
            "intelligence.precision.size_mult_max",
            "intelligence.precision.whale_size_mult",
            "intelligence.tail_renewal.prior_mu.20",
            "intelligence.tail_renewal.prior_mu.50",
            "capital_risk_authority.max_sequence_depth_vs_min_T_cover",
        }
        self.assertTrue(
            expected_conflicts.issubset(conflict_keys),
            f"Missing expected conflicts: {sorted(expected_conflicts - conflict_keys)}; got {sorted(conflict_keys)}",
        )

        live = snap["live"]
        self.assertEqual(live["base_T"], 5)
        self.assertEqual(live["base_M"], 11)
        self.assertFalse(live["allow_upsize"])
        self.assertEqual(live["max_stake_multiplier"], 1.0)
        self.assertAlmostEqual(live["baseline_hit_prob"], 0.485, places=4)
        self.assertEqual(live["auto_scale_max_units"], 20)
        self.assertAlmostEqual(live["auto_scale_reference"], 1682.0, places=2)
        self.assertAlmostEqual(live["sec_target_max"], 3.0, places=2)
        self.assertAlmostEqual(live["tail_renewal_priors"][20.0], 20.62, places=2)
        self.assertAlmostEqual(live["tail_renewal_priors"][50.0], 51.55, places=2)

        # Ensure spike expansion never breaches sec_target_max=3.0
        for i in range(1, 35):
            snap_sp = mgr.step_round(65.0 if i % 4 == 0 else 2.4, i, ts_epoch=1700000000.0 + i * 5.0)
        self.assertLessEqual(snap_sp["live"]["secondary_target_ceiling"], 3.0)

        # 3. Verify AGMEngine initialized with production YAML obeys dampen-only & post-deep T-floor
        added_shims = []
        if "neural_optimizer" not in sys.modules:
            try:
                import neural_optimizer  # noqa: F401
            except ImportError:
                no_mod = types.ModuleType("neural_optimizer")

                class _DummyMarkov:
                    @staticmethod
                    def get_transition_probs_from_state(_q):
                        return [0.25, 0.25, 0.25, 0.25]

                class _DummyNRO:
                    def __init__(self, base_T=5, learning_rate=0.005):
                        self.base_T = base_T
                        self.markov_classifier = _DummyMarkov()

                    def update_moving_averages(self, *a, **kw):
                        pass

                    def record_state(self, *a, **kw):
                        pass

                    def build_features(self, *a, **kw):
                        return [0.0] * 6

                    def track_hot_regime_metrics(self, *a, **kw):
                        pass

                    def process_outcome(self, *a, **kw):
                        pass

                    def get_optimal_adjustment(self, *a, **kw):
                        return 0, 0, 0.0

                no_mod.RealTimeNeuralOptimizer = _DummyNRO
                sys.modules["neural_optimizer"] = no_mod
                added_shims.append("neural_optimizer")

        if "pattern_tracker" not in sys.modules:
            try:
                import pattern_tracker  # noqa: F401
            except ImportError:
                pt_mod = types.ModuleType("pattern_tracker")

                class _DummyPT:
                    def __init__(self, *a, **kw):
                        pass

                    def add_sequence(self, *a, **kw):
                        pass

                    def save(self, *a, **kw):
                        pass

                    def get_best_target_advice(self, *a, **kw):
                        return None

                    def compute_class_probabilities(self, *a, **kw):
                        return {}

                    def get_all_scores(self, *a, **kw):
                        return {}

                pt_mod.PreCursorPatternTracker = _DummyPT
                sys.modules["pattern_tracker"] = pt_mod
                added_shims.append("pattern_tracker")

        import chartpro995

        orig_mgr = chartpro995._CONFIG_MGR
        try:
            chartpro995._CONFIG_MGR = mgr
            eng = chartpro995.AGMEngine()
            self.assertEqual(eng.base_T, 5)
            self.assertEqual(eng.base_M, 11)
            self.assertAlmostEqual(eng.p_hit, 0.485, places=4)
            self.assertEqual(eng.auto_scale_max_units, 20)
            self.assertAlmostEqual(eng.auto_scale_reference, 1682.0, places=2)
            self.assertFalse(eng.allow_upsize)

            # Force T < base_T and assert dampen-only lock prevents >1.0x stake upsize
            eng.current_T = 4
            eng.adapt()
            self.assertLessEqual(eng.stake_multiplier_override, 1.0)

            # Feed a 6-round cold streak ending on >=2.0x and check _post_deep_t_floor_left arms for 8 rounds
            for k in range(1, 7):
                eng.observe(1.25, k)
            eng.observe(2.40, 7)
            self.assertEqual(eng._post_deep_t_floor_left, 8)
            self.assertGreaterEqual(eng.compute_dynamic_T(), 4)

            sec_tgt = eng.select_secondary_panel_cashout(regime_action="EXPLOIT_AGGRESSIVE")
            self.assertGreaterEqual(sec_tgt, 1.5)
            self.assertLessEqual(sec_tgt, 3.0)
        finally:
            chartpro995._CONFIG_MGR = orig_mgr
            try:
                chartpro995._feed_engine.stop()
            except Exception:
                pass
            for sname in added_shims:
                sys.modules.pop(sname, None)



class TestChartIndicatorsIfAvailable(unittest.TestCase):
    @unittest.skipUnless(HAS_REAL_NUMPY_PANDAS, "numpy/pandas not installed in container")
    def test_real_python_indicators(self) -> None:
        import numpy as np
        import pandas as pd
        import chart_indicators

        s = pd.Series([1.2, 1.5, 2.1, 1.1, 3.0, 2.5, 4.2, 1.0, 1.8, 2.9, 5.0, 2.2, 1.3, 3.8, 2.6, 1.9, 2.4, 3.1])
        rsi, _ = chart_indicators.compute_wilder_rsi(s, period=14, ma_period=3)
        self.assertTrue(bool(np.isnan(rsi.iloc[:14]).all()))
        self.assertTrue(bool(np.isfinite(rsi.iloc[14:]).all()))

        cols_prev, signs_prev = chart_indicators.compute_directional_volume_colors(
            pd.Series([100, 150, 120, 120]), compare_mode="prev"
        )
        self.assertEqual(signs_prev, [0, 1, -1, 0])
        cols_next, signs_next = chart_indicators.compute_directional_volume_colors(
            pd.Series([100, 150, 120, 120]), compare_mode="next"
        )
        self.assertEqual(signs_next, [1, -1, 0, 0])

        arr = np.ones(10000)
        arr[4321] = 496.5
        keep = chart_indicators.decimate_minmax_indices(arr, max_points=1200)
        self.assertLessEqual(len(keep), 1204)
        self.assertIn(4321, set(keep.tolist()))


class TestTriangle100xResearchAndPanel2Shadow(unittest.TestCase):
    def test_zero_lookahead_leakage_and_scale_invariance(self) -> None:
        import triangle_100x_research as tri_mod
        from backbone_guardian import TriangleShadowScorer

        base_records = tri_mod.generate_fallback_dataset(n_rounds=120, seed=42, mode="fair")
        # Create a second series identical up to t=80, wildly mutated after t=80 (future 999x peaks)
        mutated_records = [dict(r) for r in base_records]
        for k in range(81, len(mutated_records)):
            mutated_records[k]["crash_multiplier"] = 999.0 if k % 2 == 0 else 1.01

        enr_a = tri_mod.enrich_rounds_causally(base_records)
        enr_b = tri_mod.enrich_rounds_causally(mutated_records)

        # At t=79 (index 79, round_idx 80), causal features and SHTC/Guardian/Wave snapshots must be identical
        feat_a = tri_mod._compute_causal_precursor_features(enr_a, 79, anchor_lookback=12)
        feat_b = tri_mod._compute_causal_precursor_features(enr_b, 79, anchor_lookback=12)
        self.assertEqual(feat_a, feat_b)

        # TriangleShadowScorer must also produce identical recommendations up to t=79
        s1 = TriangleShadowScorer()
        s2 = TriangleShadowScorer()
        snap1 = snap2 = None
        for k in range(80):
            snap1 = s1.observe_and_score(base_records[k]["crash_multiplier"], k + 1)
            snap2 = s2.observe_and_score(mutated_records[k]["crash_multiplier"], k + 1)
        self.assertEqual(snap1["dx"], snap2["dx"])
        self.assertEqual(snap1["slope_log"], snap2["slope_log"])
        self.assertEqual(snap1["recommended_shadow_target"], snap2["recommended_shadow_target"])

    def test_gap_isolation_and_chart_point_geometry(self) -> None:
        import triangle_100x_research as tri_mod
        from backbone_guardian import TriangleShadowScorer

        records = [
            {"round_idx": 1, "crash_multiplier": 1.15, "timestamp": "2026-12-13T10:00:00+00:00", "total_bets_placed": 1000},
            {"round_idx": 2, "crash_multiplier": 2.10, "timestamp": "2026-12-13T10:00:15+00:00", "total_bets_placed": 1200},
            {"round_idx": 3, "crash_multiplier": 4.50, "timestamp": "2026-12-13T10:00:30+00:00", "total_bets_placed": 1500},
            # 3-hour outage before round 4
            {"round_idx": 4, "crash_multiplier": 1.20, "timestamp": "2026-12-13T13:05:00+00:00", "total_bets_placed": 0},
            {"round_idx": 5, "crash_multiplier": 2.40, "timestamp": "2026-12-13T13:05:15+00:00", "total_bets_placed": 1100},
            {"round_idx": 6, "crash_multiplier": 150.0, "timestamp": "2026-12-13T13:05:30+00:00", "total_bets_placed": 1900},
        ]
        enr = tri_mod.enrich_rounds_causally(records)
        # Round 4 must break segment and mask 0 Bets Vol dropout
        self.assertTrue(enr[3].is_gap_break)
        self.assertFalse(enr[3].vol_valid)
        self.assertNotEqual(enr[2].segment_id, enr[3].segment_id)

        # Triangle spanning across outage (base=0 -> end=5) MUST be rejected
        self.assertIsNone(tri_mod.compute_right_triangle_geometry(enr, 0, 5))

        # Triangle inside post-outage segment (base=3 -> end=5) MUST succeed with exact trig identity
        tri = tri_mod.compute_right_triangle_geometry(enr, 3, 5)
        self.assertIsNotNone(tri)
        assert tri is not None
        self.assertEqual(tri["dx_rounds"], 2)
        self.assertAlmostEqual(tri["sin_theta"] ** 2 + tri["cos_theta"] ** 2, 1.0, places=5)

        pts = tri_mod.export_triangle_chart_points(enr, [tri], max_examples=5)
        self.assertEqual(pts["triangle_count"], 1)
        verts = {v["role"]: v for v in pts["triangles"][0]["vertices"]}
        self.assertEqual(verts["corner_90_vertex"]["round_idx"], verts["peak_vertex"]["round_idx"])
        self.assertEqual(verts["corner_90_vertex"]["multiplier"], verts["base_vertex"]["multiplier"])
        self.assertTrue(len(pts["triangles"][0]["hypotenuse_points"]) >= 2)

        # TriangleShadowScorer resets segment on gap break
        sc = TriangleShadowScorer()
        for idx, rec in enumerate(records):
            snap = sc.observe_and_score(
                rec["crash_multiplier"],
                rec["round_idx"],
                gap_sec=(11070.0 if idx == 3 else 15.0),
                vol_valid=(rec["total_bets_placed"] > 0),
            )
        self.assertEqual(snap["dx"], 2)

    def test_kill_switch_and_panel2_shadow_safety(self) -> None:
        from backbone_guardian import CausalSignalCalibrator, TriangleShadowScorer

        cal = CausalSignalCalibrator(house_edge=0.03)
        sc = TriangleShadowScorer()
        snap = None
        for i in range(1, 16):
            snap = sc.observe_and_score(
                crash=(1.2 * (1.35 ** (i % 5))),
                round_idx=i,
                guardian_status={"posture": "NORMAL"},
                wave_phase="EQUILIBRIUM",
                kill_switch_locked=True,
            )
        assert snap is not None
        self.assertEqual(snap["mode"], "SHADOW_ONLY")
        self.assertFalse(snap["promoted_live"])

        # Even if promoted_live were toggled, locked SHTC Kill-Switch OR SUB2X_GRIND keeps live weight 0.0
        scored = cal.score_candidate_target(
            target=5.0,
            shtc_features={"wave_phase": "SUB2X_GRIND", "sub2x_pressure": 0.75, "per_target": {}},
            guardian_status={"posture": "NORMAL", "exposure_mult": 1.0, "cap_mult": 1.0},
            triangle_features={**snap, "promoted_live": True},
        )
        self.assertEqual(scored["triangle_weight_applied"], 0.0)
        self.assertTrue(scored["kill_switch_locked"])

        # Session reset / round_idx rewind must break segment cleanly instead of producing negative/wrapped dx
        snap_rewound = sc.observe_and_score(crash=1.8, round_idx=1, guardian_status={"posture": "NORMAL"})
        self.assertEqual(snap_rewound["dx"], 0)
        # Missing volume coverage (<50%) must emit None for vol_green_share rather than silent 0.5
        for k in range(2, 7):
            snap_low_cov = sc.observe_and_score(
                crash=1.5 * k,
                round_idx=k,
                vol_valid=False,
                vol_dir=0,
                guardian_status={"posture": "NORMAL"},
            )
        self.assertIsNone(snap_low_cov["vol_green_share"])
        self.assertEqual(snap_low_cov["vol_valid_share"], 0.0)

    def test_triangle_isolation_stratified_export_and_sweep(self) -> None:
        import triangle_100x_research as tri_mod

        # Construct two >=100x peaks only 6 rounds apart so valley_w20 MUST isolate Peak #2 after Peak #1
        recs = []
        for idx in range(1, 30):
            c = 1.40
            v = 1200.0
            if idx == 15:
                c = 251.73
            elif idx == 16:
                c = 1.02
            elif idx in (17, 18, 19):
                v = 0.0  # consecutive volume dropout
            elif idx == 21:
                c = 106.32
            recs.append({
                "round_idx": idx,
                "crash_multiplier": c,
                "timestamp": f"2026-12-14T00:00:{idx:02d}+00:00",
                "total_bets_placed": v,
            })

        enr = tri_mod.enrich_rounds_causally(recs)
        anchors_p2 = tri_mod.find_anchor_candidates_for_peak(enr, 20)  # pos 20 is round_idx 21 (106.32x)
        self.assertGreater(anchors_p2["valley_w20"], 14)  # strictly after pos 14 (251.73x)
        # Spanning across prior >=100x peak (pos 12 -> pos 20) must be rejected when isolate_peaks=True
        self.assertIsNone(tri_mod.compute_right_triangle_geometry(enr, 12, 20, isolate_peaks=True))
        tri_iso = tri_mod.compute_right_triangle_geometry(enr, anchors_p2["valley_w20"], 20, isolate_peaks=True)
        self.assertIsNotNone(tri_iso)
        assert tri_iso is not None
        self.assertLess(tri_iso["interior_max_crash"], 100.0)
        # Missing/low volume coverage on [16..21] must return None (not 0.5)
        self.assertIsNone(tri_iso["vol_green_share"])

        # Stratified export & full research report on fallback dataset
        raw_fb = tri_mod.generate_fallback_dataset(n_rounds=1200, seed=77, mode="fair")
        rep, pts = tri_mod.run_full_triangle_research(raw_fb, source_label="UNIT_TEST_FAIR")
        self.assertEqual(pts["selection_method"], "stratified_archetype_dx_quantiles")
        self.assertIn("post_100x_decay_analysis", rep)
        self.assertIn("cashout_threshold_ev_sweep", rep)
        self.assertTrue(len(rep["cashout_threshold_ev_sweep"]) >= 30)
        self.assertIn("statistically_significant_5r", rep["optimal_height_H_star"])
        self.assertEqual(rep["kill_switch_verdict"]["status"], "LOCKED_SHADOW_ONLY")



def _install_optional_agm_shims() -> list:
    added = []
    if "neural_optimizer" not in sys.modules:
        try:
            import neural_optimizer  # noqa: F401
        except ImportError:
            no_mod = types.ModuleType("neural_optimizer")

            class _DummyMarkov:
                @staticmethod
                def get_transition_probs_from_state(_q):
                    return [0.25, 0.25, 0.25, 0.25]

            class _DummyNRO:
                def __init__(self, base_T=5, learning_rate=0.005):
                    self.base_T = base_T
                    self.markov_classifier = _DummyMarkov()

                def update_moving_averages(self, *a, **kw):
                    pass

                def record_state(self, *a, **kw):
                    pass

                def build_features(self, *a, **kw):
                    return [0.0] * 6

                def track_hot_regime_metrics(self, *a, **kw):
                    pass

                def process_outcome(self, *a, **kw):
                    pass

                def get_optimal_adjustment(self, *a, **kw):
                    return 0, 0, 0.0

            no_mod.RealTimeNeuralOptimizer = _DummyNRO
            sys.modules["neural_optimizer"] = no_mod
            added.append("neural_optimizer")

    if "pattern_tracker" not in sys.modules:
        try:
            import pattern_tracker  # noqa: F401
        except ImportError:
            pt_mod = types.ModuleType("pattern_tracker")

            class _DummyPT:
                def __init__(self, *a, **kw):
                    pass

                def add_sequence(self, *a, **kw):
                    pass

                def save(self, *a, **kw):
                    pass

                def get_best_target_advice(self, *a, **kw):
                    return None

                def compute_class_probabilities(self, *a, **kw):
                    return {}

                def get_all_scores(self, *a, **kw):
                    return {}

            pt_mod.PreCursorPatternTracker = _DummyPT
            sys.modules["pattern_tracker"] = pt_mod
            added.append("pattern_tracker")
    return added


class TestDeepColdProtectionAndForensics(unittest.TestCase):
    def test_loss_free_step_recovery_and_pure_surplus_vault_split(self) -> None:
        # Step k with cum_seq_spent=31 (steps 1,2,4,8,16 lost) & dampened nominal=26 (0.81x)
        # MUST be floored up to ceil(31 + 1) = 32 at 2.00x so winning guarantees Net >= +1.00!
        stake_2x = cockpit_config.compute_loss_free_step_stake(
            cum_seq_spent=31.0,
            nominal_stake=26.0,
            target_mult=2.0,
            min_target_profit=1.0,
            integer_stakes_only=True,
            require_net_positive=True,
        )
        self.assertGreaterEqual(stake_2x, 32.0)
        self.assertGreater((2.0 - 1.0) * stake_2x - 31.0, 0.0)

        # At 1.5x cashout, edge is 0.5x => recovering 31 + 1 requires ceil(32 / 0.5) = 64
        stake_15x = cockpit_config.compute_loss_free_step_stake(
            cum_seq_spent=31.0,
            nominal_stake=32.0,
            target_mult=1.5,
            min_target_profit=1.0,
            integer_stakes_only=True,
            require_net_positive=True,
        )
        self.assertEqual(stake_15x, 64.0)
        self.assertGreater((1.5 - 1.0) * stake_15x - 31.0, 0.0)

        # Pure-surplus Vault/P2 split: a net-negative cycle NEVER adds to Vault/P2
        ledger = cockpit_config.CapitalProtectionLedger(initial_principal=1000.0)
        neg_res = ledger.record_cycle_settlement(gross_win_payout=40.0, cum_seq_spent=60.0, ts_epoch=1000.0)
        self.assertAlmostEqual(neg_res["net_cycle_pnl"], -20.0)
        self.assertEqual(neg_res["vault_added"], 0.0)
        self.assertEqual(neg_res["p2_gen_added"], 0.0)

        # A positive cycle splits strictly on net surplus
        pos_res = ledger.record_cycle_settlement(gross_win_payout=64.0, cum_seq_spent=63.0, ts_epoch=1010.0)
        self.assertAlmostEqual(pos_res["net_cycle_pnl"], 1.0)
        self.assertAlmostEqual(pos_res["vault_added"], 0.50)
        self.assertAlmostEqual(pos_res["p2_gen_added"], 0.25)

    def test_disable_profit_stake_rescaling_and_principal_shield_24h_retention(self) -> None:
        # 1. Principal Shield activates once realized profit >= initial_principal (equity >= 2x)
        #    and Rolling 24h Floor retains 75% of rolling 24h high-water profit.
        ledger = cockpit_config.CapitalProtectionLedger(
            initial_principal=1000.0,
            shield_enabled=True,
            shield_trigger_mult=2.0,
            retention_enabled=True,
            retain_fraction=0.75,
            window_sec=86400.0,
        )
        t0 = 1765411200.0
        st1 = ledger.record_cycle_settlement(2000.0, 1000.0, ts_epoch=t0 + 60.0)
        self.assertTrue(st1["principal_shield_active"])
        self.assertAlmostEqual(st1["ring_fenced_principal"], 1000.0)
        self.assertAlmostEqual(st1["rolling_24h_floor"], 750.0)

        # With total balance 2000.0, protected = 1000 (principal) + 750 (24h floor) = 1750 -> riskable = 250!
        riskable, info = ledger.get_riskable_balance(2000.0)
        self.assertAlmostEqual(info["total_protected_floor"], 1750.0)
        self.assertAlmostEqual(riskable, 250.0)

        # 2. AGMEngine with disable_profit_stake_rescaling=True MUST NOT double stakes on 3x equity growth
        added_shims = _install_optional_agm_shims()
        import chartpro995
        try:
            eng = chartpro995.AGMEngine(initial_balance=2000.0)
            eng.disable_profit_stake_rescaling = True
            eng.initial_session_balance = 2000.0
            eng.profit = 6000.0
            eng.current_balance = 8000.0
            p1_start, _, _, _, _, _ = eng.compute_dual_panel_parameters(balance=8000.0)
            self.assertEqual(eng.tripling_count, 0)
            self.assertEqual(eng.sl_scale_multiplier, 1.0)
            self.assertAlmostEqual(p1_start, 1.0)
        finally:
            try:
                chartpro995._feed_engine.stop()
            except Exception:
                pass
            for sname in added_shims:
                sys.modules.pop(sname, None)

    def test_adaptive_m16_and_capital_gated_17_18_plus_deep_cold_radar(self) -> None:
        # Equity = 80,000, unit=1, obs_max_cold=15 -> prioritizes M=16 (cost 65,535 <= 80,000 < 131,071)
        m16, mode16 = cockpit_config.resolve_adaptive_m_ceiling(balance=80000.0, unit=1.0, obs_max_cold=15, T_entry=4)
        self.assertEqual(m16, 16)
        self.assertEqual(mode16, "PRIORITIZED_M16")

        # When obs_max_cold reaches 18 at T=4 (needing 18 + 2 - 4 + 1 = 17 steps) and equity funds M=17 (131,071+), unlock M=17
        m17, mode17 = cockpit_config.resolve_adaptive_m_ceiling(balance=145000.0, unit=1.0, obs_max_cold=18, T_entry=4)
        self.assertEqual(m17, 17)
        self.assertEqual(mode17, "CAPITAL_GATED_M17_BUFFER")

        # Equity 270,000 + obs_max=19 at T=4 (needing 19 + 2 - 4 + 1 = 18 steps) -> unlock M=18
        m18, mode18 = cockpit_config.resolve_adaptive_m_ceiling(balance=270000.0, unit=1.0, obs_max_cold=19, T_entry=4)
        self.assertEqual(m18, 18)
        self.assertEqual(mode18, "CAPITAL_GATED_M18_BUFFER")

        # DeepColdRadar ignores gaps cleanly and triggers CEILING_BREAK_RISK on 16-cold run
        radar = backbone_guardian.DeepColdRadar(min_alert_depth=12, initial_obs_max_cold=15, gap_censor_sec=180.0)
        for i in range(1, 17):
            st = radar.observe(1.20, i, ts_epoch=1700000000.0 + i * 5.0)
        self.assertEqual(st["current_cold"], 16)
        self.assertEqual(st["obs_max_cold"], 16)
        self.assertEqual(st["warning_level"], "CEILING_BREAK_RISK")
        self.assertEqual(st["recommended_T_bump"], 2)

        # Resolve with >= 2.0x and confirm histogram + arrival gap tracking
        st_end = radar.observe(2.50, 17, ts_epoch=1700000085.0)
        self.assertEqual(st_end["events_12plus_count"], 1)
        self.assertEqual(st_end["events_16plus_count"], 1)

        # Outage break clears active streak so offline disconnect never mimics cold streak
        radar.observe(1.10, 18, ts_epoch=1700000090.0)
        st_gap = radar.observe(1.15, 19, ts_epoch=1700000500.0)  # +410s outage
        self.assertEqual(st_gap["current_cold"], 1)

    def test_deep_cold_forensics_pipeline_and_no_lookahead(self) -> None:
        import deep_cold_forensics as dcf

        rows_a = dcf.generate_calibrated_stress_dataset(n_rounds=5000, seed=99)
        rows_b = [dict(r) for r in rows_a]
        # Mutate strictly after round 1500
        for k in range(1500, len(rows_b)):
            rows_b[k]["crash_multiplier"] = 1.05

        dc_a = dcf.analyze_deep_cold_events(rows_a[:1500])
        dc_b = dcf.analyze_deep_cold_events(rows_b[:1500])
        self.assertEqual(dc_a["events_12plus"], dc_b["events_12plus"])
        self.assertEqual(dc_a["max_cold_observed"], dc_b["max_cold_observed"])

        stress = dcf.simulate_before_vs_after_stress(rows_a, initial_principal=80000.0, base_unit=1.0)
        self.assertEqual(stress["arm_b_hardened"]["self_inflicted_net_loss_wins"], 0)
        self.assertEqual(stress["arm_b_hardened"]["rescaled_profit_upsizes"], 0)
        self.assertGreater(stress["arm_a_legacy"]["self_inflicted_net_loss_wins"], 0)
        self.assertGreater(stress["arm_a_legacy"]["ceiling_breaks"], stress["arm_b_hardened"]["ceiling_breaks"])

    def test_real_terminal_log_forensics_and_39381_kes_allocation(self) -> None:
        import deep_cold_forensics as dcf

        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        log_win = os.path.join(root_dir, "assets", "aistudio", "Paste_December_14__2026_-_12_33PM_47c5e171")
        log_brk = os.path.join(root_dir, "assets", "aistudio", "depth_ceiling_break_b27140fa.txt")
        yaml_real = os.path.join(root_dir, "assets", "aistudio", "config_enhanced__3__7c9bea21.yaml")

        if os.path.isfile(yaml_real):
            mgr = cockpit_config.CockpitConfigManager(yaml_paths=(yaml_real,))
            snap = mgr.get_snapshot()
            ckeys = {c["key"] for c in snap["conflicts"]}
            self.assertIn("capital_risk_authority.max_sequence_depth_vs_prioritize_m16", ckeys)
            self.assertIn("bot.max_bet_amount_vs_m16_step16", ckeys)
            self.assertIn("chaos.dampen_vs_require_net_positive_step_recovery", ckeys)

        if os.path.isfile(log_win) and os.path.isfile(log_brk):
            audit = dcf.parse_terminal_log([log_win, log_brk])
            self.assertTrue(audit["terminal_log_present"])
            self.assertEqual(audit["net_loss_win_events_count"], 1)
            self.assertEqual(audit["ceiling_break_events_count"], 1)

            nl_win = audit["net_loss_win_cycles"][0]
            self.assertAlmostEqual(nl_win["cum_p1_spent_kes"], 529.0)
            self.assertAlmostEqual(nl_win["win_payout_kes"], 456.0)
            self.assertAlmostEqual(nl_win["net_cycle_pnl_kes"], -73.0)
            self.assertAlmostEqual(nl_win["skims_on_close_kes"]["vault"], 228.0)
            self.assertAlmostEqual(nl_win["skims_on_close_kes"]["p2_gen"], 114.0)
            self.assertAlmostEqual(nl_win["skims_on_close_kes"]["profit_cushion"], 159.6)

            brk = audit["ceiling_break_cycles"][0]
            self.assertAlmostEqual(brk["cum_p1_spent_kes"], 28794.0)
            self.assertEqual(len(brk["steps"]), 12)
            self.assertEqual(brk["steps"][-1]["round_idx"], 105911)
            self.assertAlmostEqual(brk["steps"][-1]["session_profit_kes"], -28861.0)

        # Verify AGMEngine with exact 39,381.20 KES balance NEVER picks N=8 (M=12 trap)
        added_shims = _install_optional_agm_shims()
        import chartpro995
        try:
            eng = chartpro995.AGMEngine(initial_balance=39381.20)
            eng.current_T = 4
            alloc = eng.allocate_system_capital(39381.20)
            self.assertEqual(alloc["scale_N"], 1)
            self.assertAlmostEqual(alloc["unit"], 1.0)
            self.assertEqual(alloc["M"], 15)  # 4 + 15 = 19 cold rounds covered (survives 17-round break cleanly)
            self.assertEqual(alloc["mode"], "FULL_SYSTEM")
        finally:
            try:
                chartpro995._feed_engine.stop()
            except Exception:
                pass
            for sname in added_shims:
                sys.modules.pop(sname, None)

    def test_refined_v15_3_config_enhanced_zero_conflicts_and_compliance(self) -> None:
        refined_yaml = HERE / "config_enhanced.yaml"
        self.assertTrue(refined_yaml.is_file(), f"Refined config YAML missing at {refined_yaml}")

        raw_text = refined_yaml.read_text(encoding="utf-8")
        parsed = cockpit_config._fallback_parse_simple_yaml(raw_text)
        self.assertIn("capital_protection", parsed)
        self.assertTrue(parsed["capital_protection"]["disable_profit_stake_rescaling"])
        self.assertTrue(parsed["capital_protection"]["require_net_positive_step_recovery"])
        self.assertTrue(parsed["capital_protection"]["prioritize_m16_enabled"])
        self.assertEqual(parsed["capital_protection"]["m_target_default"], 16)
        self.assertTrue(parsed["intelligence"]["shtc_and_triangle"]["shtc_kill_switch_locked_by_default"])
        self.assertTrue(parsed["intelligence"]["shtc_and_triangle"]["triangle_research_kill_switch_locked"])
        self.assertTrue(parsed["intelligence"]["shtc_and_triangle"]["triangle_shadow_mode"])
        self.assertEqual(parsed["intelligence"]["shtc_and_triangle"]["gap_censor_sec"], 180.0)

        mgr = cockpit_config.CockpitConfigManager(yaml_paths=(str(refined_yaml),))
        snap = mgr.get_snapshot()
        self.assertEqual(snap["conflicts"], [], f"Expected zero conflicts in v15.3 YAML, got: {snap['conflicts']}")

        live = snap["live"]
        self.assertEqual(live["base_T"], 5)
        self.assertEqual(live["base_M"], 16)
        self.assertEqual(live["dynamic_T_min"], 4)
        self.assertEqual(live["dynamic_T_max"], 7)
        self.assertEqual(live["cra_max_sequence_depth"], 18)
        self.assertAlmostEqual(live["max_bet_amount"], 65536.0, places=2)
        self.assertAlmostEqual(live["stop_loss"], -8500.0, places=2)
        self.assertTrue(live["disable_profit_stake_rescaling"])
        self.assertTrue(live["require_net_positive_step_recovery"])
        self.assertTrue(live["enforce_pure_surplus_vault_split"])
        self.assertTrue(live["principal_shield_enabled"])
        self.assertTrue(live["rolling_24h_profit_retention_enabled"])
        self.assertTrue(live["prioritize_m16_enabled"])
        self.assertEqual(live["m_target_default"], 16)
        self.assertTrue(live["m_extend_to_17_18_enabled"])
        self.assertFalse(live["allow_upsize"])
        self.assertAlmostEqual(live["tail_renewal_priors"][10.0], 10.31, places=2)
        self.assertAlmostEqual(live["tail_renewal_priors"][20.0], 20.62, places=2)
        self.assertAlmostEqual(live["tail_renewal_priors"][50.0], 51.55, places=2)

        added_shims = _install_optional_agm_shims()
        import chartpro995
        try:
            eng = chartpro995.AGMEngine(initial_balance=75000.0, config_manager=mgr)
            alloc = eng.allocate_system_capital(75000.0)
            self.assertEqual(alloc["scale_N"], 1)
            self.assertGreaterEqual(alloc["M"], 16)
            self.assertTrue(eng.disable_profit_stake_rescaling)
        finally:
            try:
                chartpro995._feed_engine.stop()
            except Exception:
                pass
            for sname in added_shims:
                sys.modules.pop(sname, None)

    def test_radar_counter_continuity_tiered_shield_24h_permanent_and_arm_b_plus(self) -> None:
        import deep_cold_forensics as dcf

        # 1. Terminal log auto-discovery includes C:\Users\HP\Desktop\f-16\scraper.log & WSL equivalent
        _, checked = dcf.resolve_terminal_log_paths("auto")
        self.assertIn(r"C:\Users\HP\Desktop\f-16\scraper.log", checked)
        self.assertIn("/mnt/c/Users/HP/Desktop/f-16/scraper.log", checked)

        # 2. DeepColdRadar preserves rounds_since_12plus & all inter-event active gaps across outage breaks
        radar = backbone_guardian.DeepColdRadar(min_alert_depth=12, gap_censor_sec=180.0)
        ts = 1765411200.0
        r = 1
        # Event 1: rounds 1..12 cold, resolved at 13
        for _ in range(12):
            radar.observe(1.20, r, ts_epoch=ts)
            r += 1
            ts += 5.0
        radar.observe(3.50, r, ts_epoch=ts)  # round 13
        r += 1
        ts += 5.0
        # 500s outage gap (must NOT wipe last_12plus_round_idx=13!)
        ts += 500.0
        # Event 2: 14 cold rounds + resolve
        for _ in range(14):
            radar.observe(1.10, r, ts_epoch=ts)
            r += 1
            ts += 5.0
        radar.observe(4.10, r, ts_epoch=ts)  # round 28
        r += 1
        ts += 5.0
        # Another outage gap + 20 warm rounds
        ts += 600.0
        for _ in range(20):
            st = radar.observe(2.20, r, ts_epoch=ts)
            r += 1
            ts += 5.0
        self.assertEqual(st["events_12plus_count"], 2)
        self.assertEqual(st["last_12plus_round_idx"], 28)
        self.assertEqual(st["rounds_since_12plus"], 20)  # 48 - 28 = 20, NEVER 48!
        self.assertEqual(st["arrival_gap_stats_rounds"]["n"], 1)  # 2 - 1 = 1 across outage gap
        self.assertEqual(st["within_segment_arrival_gap_stats_rounds"]["n"], 0)

        # 3. Tiered Principal Shield + Permanent Multi-Day Profit Retention on 80,000 KES (M=16 runway preserved)
        ledger = cockpit_config.CapitalProtectionLedger(
            initial_principal=80000.0,
            shield_enabled=True,
            shield_trigger_mult=2.0,
            retention_enabled=True,
            retain_fraction=0.75,
            window_sec=86400.0,
            shield_tiers_enabled=True,
            min_working_runway_kes=65535.0,
            promote_expired_to_permanent=True,
        )
        t0 = 1765411200.0
        # Day 1..21: +157 KES/day = +3,297 KES
        for day in range(21):
            ledger.record_cycle_settlement(gross_win_payout=257.0, cum_seq_spent=100.0, ts_epoch=t0 + day * 86400.0)
        # Day 22: +161 KES -> total realized profit = +3,458 KES (+4.32%, total equity = 83,458 KES)
        st_22 = ledger.record_cycle_settlement(gross_win_payout=261.0, cum_seq_spent=100.0, ts_epoch=t0 + 21 * 86400.0)
        riskable, prot = ledger.get_riskable_balance(83458.0)
        self.assertTrue(prot["principal_shield_active"])
        self.assertFalse(prot["full_breakeven_shield_active"])
        self.assertEqual(prot["shield_tier"], "TIER_1_15PCT")
        self.assertAlmostEqual(prot["ring_fenced_principal"], 12000.0, places=2)
        # Permanent floor locks 75% of full +3,458 = 2,593.50 even though trailing 24h is only +161!
        self.assertAlmostEqual(st_22["permanent_retained_profit_floor"], 2593.50, places=2)
        self.assertAlmostEqual(prot["rolling_24h_floor"], 2593.50, places=2)
        self.assertAlmostEqual(prot["total_protected_floor"], 14593.50, places=2)
        self.assertGreaterEqual(riskable, 65535.0)  # M=16 runway 100% intact

        # Rolling 24h drawdown brake trips if trailing 24h gives back >25% of 24h peak gain
        st_dd = ledger.record_cycle_settlement(gross_win_payout=0.0, cum_seq_spent=80.0, ts_epoch=t0 + 21 * 86400.0 + 300.0)
        self.assertTrue(st_dd["rolling_24h_drawdown_brake_active"])

        # 4. Arm B+ drawdown compression & M=16/17/18 solvency tiers
        rows = dcf.generate_calibrated_stress_dataset(n_rounds=8500, seed=20261214)
        stress = dcf.simulate_before_vs_after_stress(rows, initial_principal=80000.0, base_unit=1.0)
        bp = stress["arm_b_plus_optimized"]
        self.assertEqual(bp["ceiling_breaks"], 0)
        self.assertEqual(bp["self_inflicted_net_loss_wins"], 0)
        self.assertLess(bp["max_drawdown"], stress["arm_b_hardened"]["max_drawdown"])
        tiers = stress["capital_tier_matrix"]
        self.assertEqual(tiers["80k_arm_b_plus"]["m17_uses"], 0)
        self.assertGreater(tiers["150k_m17_tier"]["m17_uses"], 0)
        self.assertGreater(tiers["285k_m18_tier"]["m18_uses"], 0)

    def test_forensics_legacy_signature_compatibility_and_fast_archive(self) -> None:
        import json
        import tempfile
        import deep_cold_forensics as dcf

        class _LegacyLedger:
            def __init__(self, initial_principal: float):
                self.initial_principal = float(initial_principal)

            def record_cycle_settlement(self, gross_win_payout: float, cum_seq_spent: float):
                return {"net_cycle_pnl": float(gross_win_payout) - float(cum_seq_spent)}

            def get_riskable_balance(self, current_balance: float):
                return float(current_balance), {"principal_shield_active": False}

        class _LegacyRadar:
            def __init__(self, min_alert_depth: int = 12, gap_censor_sec: float = 180.0):
                self._cur = 0
                self._events = []

            def observe(self, crash: float, round_idx: int, ts_epoch=None, gap_sec=None):
                self._cur = 0 if crash >= 2.0 else (self._cur + 1)
                return self.get_status()

            def get_status(self):
                return {
                    "current_cold": self._cur,
                    "events_12plus_count": len(self._events),
                    "rounds_since_12plus": None,
                    "recommended_T_bump": 0,
                }

        def _legacy_resolve_m(balance: float, unit: float, obs_max_cold: int, T_entry: int):
            return (16 if balance >= 65535.0 * unit else 12), "LEGACY_4ARG"

        orig_ledger = dcf.CapitalProtectionLedger
        orig_radar = dcf.DeepColdRadar
        orig_resolve = dcf.resolve_adaptive_m_ceiling
        try:
            dcf.CapitalProtectionLedger = _LegacyLedger  # type: ignore[assignment]
            dcf.DeepColdRadar = _LegacyRadar  # type: ignore[assignment]
            dcf.resolve_adaptive_m_ceiling = _legacy_resolve_m  # type: ignore[assignment]

            rows = dcf.generate_calibrated_stress_dataset(n_rounds=1200, seed=7)
            dc_stats = dcf.analyze_deep_cold_events(rows)
            stress = dcf.simulate_before_vs_after_stress(rows, initial_principal=80000.0, base_unit=1.0)
            md = dcf.build_markdown_report({
                "source_mode": "CALIBRATED_FALLBACK_STRESS_SYNTHETIC",
                "terminal_log_audit": {"terminal_log_present": False},
                "deep_cold_forensics": dc_stats,
                "before_vs_after_stress": stress,
            })
            self.assertIn("Total Protected Floor", md)
            final_bp = stress["arm_b_plus_optimized"]["protection_ledger_final"]
            self.assertEqual(final_bp["shield_tier"], "NONE")
            self.assertIn("total_protected_floor", final_bp)
        finally:
            dcf.CapitalProtectionLedger = orig_ledger
            dcf.DeepColdRadar = orig_radar
            dcf.resolve_adaptive_m_ceiling = orig_resolve

        # Verify fast_archive skips redundant round_*.json scan when archive already loaded rows
        with tempfile.TemporaryDirectory() as tmpd:
            arch = os.path.join(tmpd, "all_rounds.jsonl")
            rdir = os.path.join(tmpd, "round_data")
            os.makedirs(rdir, exist_ok=True)
            with open(arch, "w", encoding="utf-8") as af:
                af.write(json.dumps({"round_id": "1", "crash_multiplier": 2.5, "round_end_time": "2026-12-14T00:00:00Z"}) + "\n")
            with open(os.path.join(rdir, "round_2.json"), "w", encoding="utf-8") as rf:
                json.dump({"round_id": "2", "crash_multiplier": 3.1, "round_end_time": "2026-12-14T00:00:10Z"}, rf)

            recs_fast, mode_fast = dcf.load_round_records(archive_path=arch, rounds_dir=rdir, fast_archive=True)
            self.assertEqual(mode_fast, "REAL_ARCHIVE")
            self.assertEqual(len(recs_fast), 1)

            recs_full, mode_full = dcf.load_round_records(archive_path=arch, rounds_dir=rdir, fast_archive=False)
            self.assertEqual(mode_full, "REAL_ARCHIVE")
            self.assertEqual(len(recs_full), 2)

            recs_empty_dir, _ = dcf.load_round_records(archive_path=arch, rounds_dir="", fast_archive=False)
            self.assertEqual(len(recs_empty_dir), 1)

            # Verify zero-step stop-loss right after sequence lock never raises IndexError in build_markdown_report
            log_file = os.path.join(tmpd, "scraper.log")
            with open(log_file, "w", encoding="utf-8") as lf:
                lf.write("2026-12-14 01:00:00 [Sequence Contract] Locked T=4, M=12 at round #100\n")
                lf.write("2026-12-14 01:00:05 [STOP-LOSS HIT & LOCKED] Round #100: Profit=-8500.00 KES (StopLoss=-8500.00 KES)\n")
            ta_empty = dcf.parse_terminal_log(log_file)
            self.assertTrue(ta_empty["terminal_log_present"])
            self.assertEqual(len(ta_empty["stop_loss_events"]), 1)
            self.assertEqual(ta_empty["sequences_reconstructed"], [])
            md_empty_steps = dcf.build_markdown_report({
                "source_mode": "CALIBRATED_FALLBACK_STRESS_SYNTHETIC",
                "terminal_log_audit": {
                    **ta_empty,
                    "sequences_reconstructed": [{
                        "sequence_id": 1,
                        "status": "CEILING_BREAK_STOP_LOSS",
                        "T": 4,
                        "M": 12,
                        "N": 1,
                        "lock_round": 100,
                        "end_round": 100,
                        "steps": [],
                    }],
                },
                "deep_cold_forensics": dc_stats,
                "before_vs_after_stress": stress,
            })
            self.assertIn("0 steps (`#100..#100`)", md_empty_steps)

    def test_hardened_invariants_cartridges_continuity_and_13_spike_checks(self) -> None:
        import json
        import types
        import deep_cold_forensics as dcf

        added_shims = []
        if "neural_optimizer" not in sys.modules:
            try:
                import neural_optimizer  # noqa: F401
            except ImportError:
                no_mod = types.ModuleType("neural_optimizer")

                class _DummyMarkov:
                    @staticmethod
                    def get_transition_probs_from_state(_q):
                        return [0.25, 0.25, 0.25, 0.25]

                class _DummyNRO:
                    def __init__(self, base_T=5, learning_rate=0.005):
                        self.base_T = base_T
                        self.markov_classifier = _DummyMarkov()

                    def update_moving_averages(self, *a, **kw):
                        pass

                    def record_state(self, *a, **kw):
                        pass

                    def build_features(self, *a, **kw):
                        return [0.0] * 6

                    def track_hot_regime_metrics(self, *a, **kw):
                        pass

                    def process_outcome(self, *a, **kw):
                        pass

                    def get_optimal_adjustment(self, *a, **kw):
                        return 0, 0, 0.0

                no_mod.RealTimeNeuralOptimizer = _DummyNRO
                sys.modules["neural_optimizer"] = no_mod
                added_shims.append("neural_optimizer")

        if "pattern_tracker" not in sys.modules:
            try:
                import pattern_tracker  # noqa: F401
            except ImportError:
                pt_mod = types.ModuleType("pattern_tracker")

                class _DummyPT:
                    def __init__(self, *a, **kw):
                        pass

                    def add_sequence(self, *a, **kw):
                        pass

                    def save(self, *a, **kw):
                        pass

                    def get_best_target_advice(self, *a, **kw):
                        return None

                    def compute_class_probabilities(self, *a, **kw):
                        return {}

                    def get_all_scores(self, *a, **kw):
                        return {}

                pt_mod.PreCursorPatternTracker = _DummyPT
                sys.modules["pattern_tracker"] = pt_mod
                added_shims.append("pattern_tracker")

        import chartpro995

        try:
            # 1. Zero Net-Loss Wins: strict inequality even when min_target_profit == 0.0
            st_zero = cockpit_config.compute_loss_free_step_stake(
                cum_seq_spent=15.0,
                nominal_stake=15.0,
                target_mult=2.0,
                min_target_profit=0.0,
                min_stake=1.0,
                integer_stakes_only=True,
                require_net_positive=True,
            )
            self.assertGreater(st_zero * (2.0 - 1.0), 15.0)
            self.assertGreaterEqual(st_zero, 16.0)

            # 2. Pre-Step Solvency & Stop-Loss Guard in AGMEngine (aborts BEFORE step submission with 0.0 overshoot)
            eng_sl = chartpro995.AGMEngine(
                base_unit=1.0,
                base_T=4,
                base_M=6,
                profit_target=5000.0,
                stop_loss=-80.0,
                max_daily_loss=-80.0,
                initial_balance=1000.0,
                pure_martingale=True,
                nro_dynamic_t_m=False,
            )
            eng_sl._is_backtesting = True
            r = 1
            sig, stake = "WAIT", 0.0
            for _ in range(int(eng_sl.current_T) + 2):
                sig, stake, _ = eng_sl.observe(1.10, r); r += 1
                if sig == "BET":
                    break
            self.assertEqual(sig, "BET")
            self.assertAlmostEqual(stake, 1.0, places=2)
            # Lose steps 1..4 (1, 2, 4, 8 -> cum_spent = 15.0)
            for expected_stake in (1.0, 2.0, 4.0, 8.0):
                self.assertAlmostEqual(stake, expected_stake, places=2)
                eng_sl.settle(False, stake, r - 1)
                if expected_stake == 8.0:
                    # Simulate external/sidecar -50 KES mid-sequence so remaining daily cap = 80 - 50 = 30 (< 15 + 16 = 31)
                    eng_sl.profit -= 50.0
                sig, stake, _ = eng_sl.observe(1.10, r); r += 1
            self.assertEqual(sig, "WAIT")
            self.assertAlmostEqual(stake, 0.0, places=2)
            self.assertIn("Pre-Step Solvency", eng_sl.last_reason)
            self.assertGreaterEqual(eng_sl.shield_emissions_count, 1)
            self.assertIn("[SHIELD_LEDGER]", eng_sl.last_shield_ledger_line)

            # 3. Upfront Contract Lock & Cartridge Partitioning Matrix
            for cname, prof in cockpit_config.CARTRIDGE_PROFILES.items():
                ok, cost, cap, _ = cockpit_config.validate_cartridge_contract(
                    unit=prof.base_unit,
                    M=prof.max_M,
                    cartridge_budget_kes=prof.allocated_budget_kes,
                    riskable_balance=prof.allocated_budget_kes,
                    max_daily_loss=prof.allocated_budget_kes,
                )
                self.assertTrue(ok, f"Cartridge {cname} failed self-solvency: cost={cost}, cap={cap}")
                self.assertAlmostEqual(cost, prof.runway_cost_kes, places=2)
            bad_ok, bad_cost, bad_cap, bad_msg = cockpit_config.validate_cartridge_contract(
                unit=8.0, M=11, cartridge_budget_kes=13000.0
            )
            self.assertFalse(bad_ok)
            self.assertAlmostEqual(bad_cost, 16376.0, places=2)
            self.assertAlmostEqual(bad_cap, 13000.0, places=2)
            self.assertIn("REJECTED_RUNWAY_OVERFLOW", bad_msg)

            # AGMEngine rejects upfront contract when daily loss limit < minimum M=6 runway (63 > 20)
            eng_rej = chartpro995.AGMEngine(
                base_unit=1.0,
                base_T=4,
                base_M=6,
                stop_loss=-20.0,
                max_daily_loss=-20.0,
                initial_balance=1000.0,
                pure_martingale=True,
                nro_dynamic_t_m=False,
            )
            eng_rej._is_backtesting = True
            sig_rej = "WAIT"
            for r_j in range(1, int(eng_rej.current_T) + 2):
                sig_rej, _, _ = eng_rej.observe(1.10, r_j)
            self.assertEqual(sig_rej, "WAIT")
            self.assertIn("Upfront Contract Lock", eng_rej.last_reason)

            # 4. Pure-Surplus Session Gate & P2 Isolation
            ledger_ps = cockpit_config.CapitalProtectionLedger(
                initial_principal=10000.0,
                vault_frac=0.50,
                p2_frac=0.25,
                require_positive_session_pnl=True,
                p2_promoted=False,
            )
            t0 = 1765500000.0
            s_def = ledger_ps.record_cycle_settlement(
                gross_win_payout=20.0,
                cum_seq_spent=10.0,
                ts_epoch=t0,
                cumulative_session_pnl=-50.0,
            )
            self.assertEqual(s_def["vault_added"], 0.0)
            self.assertEqual(s_def["p2_gen_added"], 0.0)
            self.assertEqual(s_def["deficit_skims_blocked_count"], 1)
            s_pos = ledger_ps.record_cycle_settlement(
                gross_win_payout=120.0,
                cum_seq_spent=100.0,
                ts_epoch=t0 + 60.0,
                cumulative_session_pnl=40.0,
            )
            self.assertAlmostEqual(s_pos["vault_added"], 10.0, places=2)
            self.assertEqual(s_pos["p2_gen_added"], 0.0)  # p2_promoted=False keeps P2 isolated

            # 5. True Rolling-24h Drawdown Brake (no false brakes after Day 1 expires)
            ledger_24 = cockpit_config.CapitalProtectionLedger(
                initial_principal=80000.0,
                retention_enabled=True,
                retain_fraction=0.75,
                window_sec=86400.0,
                promote_expired_to_permanent=True,
            )
            ledger_24.record_cycle_settlement(gross_win_payout=600.0, cum_seq_spent=100.0, ts_epoch=t0)  # Day 1 +500
            ledger_24.record_cycle_settlement(gross_win_payout=120.0, cum_seq_spent=20.0, ts_epoch=t0 + 86500.0)  # Day 2 +100
            s_ok = ledger_24.record_cycle_settlement(gross_win_payout=0.0, cum_seq_spent=10.0, ts_epoch=t0 + 86560.0)  # -10 -> 90 >= 75% of 100
            self.assertFalse(s_ok["rolling_24h_drawdown_brake_active"])
            self.assertAlmostEqual(s_ok["rolling_24h_window_pnl"], 90.0, places=2)
            s_brk = ledger_24.record_cycle_settlement(gross_win_payout=0.0, cum_seq_spent=20.0, ts_epoch=t0 + 86620.0)  # -20 -> 70 < 75
            self.assertTrue(s_brk["rolling_24h_drawdown_brake_active"])

            # 6. CONTINUITY_GUARD & DeepColdRadar Hysteresis De-escalation
            radar = backbone_guardian.DeepColdRadar(min_alert_depth=12, gap_censor_sec=180.0)
            ts_r = t0
            for r_i in range(1, 6):
                radar.observe(1.10, r_i, ts_epoch=ts_r)
                ts_r += 5.0
            # Gap break (delta_round_idx > 1 and gap_sec > 180)
            st_gap = radar.observe(1.10, 10, ts_epoch=ts_r + 300.0)
            self.assertTrue(st_gap["continuity_guard_active"])
            self.assertEqual(st_gap["current_cold"], 1)  # reset prior 5 cold to 0 before counting round 10
            self.assertEqual(st_gap["recommended_T_floor"], 6)
            self.assertTrue(st_gap["pause_sidecars"])
            ts_r += 305.0
            r_cur = 11
            for _ in range(8):
                st_w = radar.observe(2.50, r_cur, ts_epoch=ts_r)
                r_cur += 1
                ts_r += 5.0
            self.assertTrue(st_w["continuity_guard_active"])  # warm_start_rounds == 9 < 10
            st_clr = radar.observe(2.50, r_cur, ts_epoch=ts_r)
            r_cur += 1
            ts_r += 5.0
            self.assertFalse(st_clr["continuity_guard_active"])  # cleared at 10 clean rounds

            # Hysteresis escalation at 8 cold -> stays ELEVATED after single 2.5x until 8 clean rounds
            for _ in range(8):
                st_esc = radar.observe(1.20, r_cur, ts_epoch=ts_r)
                r_cur += 1
                ts_r += 5.0
            self.assertEqual(st_esc["warning_level"], "ELEVATED_12PLUS")
            self.assertEqual(st_esc["recommended_T_bump"], 1)
            st_win1 = radar.observe(2.40, r_cur, ts_epoch=ts_r)
            r_cur += 1
            ts_r += 5.0
            self.assertEqual(st_win1["warning_level"], "ELEVATED_12PLUS")
            for _ in range(7):
                st_mid = radar.observe(2.40, r_cur, ts_epoch=ts_r)
                r_cur += 1
                ts_r += 5.0
                self.assertEqual(st_mid["warning_level"], "ELEVATED_12PLUS")
            st_norm = radar.observe(2.40, r_cur, ts_epoch=ts_r)
            self.assertEqual(st_norm["warning_level"], "NONE")
            self.assertEqual(st_norm["recommended_T_bump"], 0)

            # 7. AGMEngine Decoupled Overload Gate & 100% [SHIELD_LEDGER] emission on cycle closes
            eng_ol = chartpro995.AGMEngine(
                base_unit=1.0,
                base_T=4,
                base_M=10,
                initial_balance=5000.0,
                decouple_legacy_overload_gate=True,
                nro_dynamic_t_m=False,
            )
            eng_ol._is_backtesting = True
            eng_ol.overload_score = lambda: 0.99  # type: ignore[method-assign]
            eng_ol.cluster_warning = lambda: True  # type: ignore[method-assign]
            sig_ol, stake_ol = "WAIT", 0.0
            win_round = 1
            for r_ol in range(1, int(eng_ol.current_T) + 3):
                sig_ol, stake_ol, _ = eng_ol.observe(1.10, r_ol)
                win_round = r_ol
                if sig_ol == "BET":
                    break
            self.assertEqual(sig_ol, "BET")
            self.assertGreaterEqual(stake_ol, 1.0)
            eng_ol.settle(True, stake_ol, win_round)
            self.assertEqual(eng_ol.shield_emissions_count, 1)
            self.assertIn("[SHIELD_LEDGER]", eng_ol.last_shield_ledger_line)

            # 8. 13-Spike Protocol Checks A/B/C & Arm B+ Promotion Gate
            rows = dcf.generate_calibrated_stress_dataset(n_rounds=3000, seed=20261215)
            stress = dcf.simulate_before_vs_after_stress(rows, initial_principal=80000.0, base_unit=1.0)
            pgate = stress["promotion_gate_arm_b_plus"]
            self.assertTrue(pgate["all_gates_passed"], f"Promotion gate failed: {pgate}")
            self.assertIn("micro_13k_survival", stress["cartridge_matrix"])
            self.assertFalse(stress["cartridge_matrix"]["invalid_u8_m11_on_13k_check"]["accepted"])
            audit_syn = dcf.run_thirteen_spike_and_continuity_audit(rows)
            self.assertIn("check_a_gap_and_desync_audit", audit_syn)
            self.assertIn("check_b_contract_and_boundary", audit_syn)
            self.assertIn("check_c_split_sample_stability", audit_syn)

            rep_sample = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "aistudio", "deep_cold_forensics_report_c7aa8cac.json")
            if os.path.isfile(rep_sample):
                with open(rep_sample, "r", encoding="utf-8") as rf:
                    saved = json.load(rf)
                audit_saved = dcf.run_thirteen_spike_and_continuity_audit([], report_json_data=saved)
                cb = audit_saved["check_b_contract_and_boundary"]
                cc = audit_saved["check_c_split_sample_stability"]
                self.assertEqual(cb["count_13"], 9)
                self.assertEqual(cb["count_12"], 3)
                self.assertEqual(cc["half_1_12_vs_13"]["count_13"] + cc["half_2_12_vs_13"]["count_13"], 9)
        finally:
            try:
                chartpro995._feed_engine.stop()
            except Exception:
                pass
            for sname in added_shims:
                sys.modules.pop(sname, None)

    def test_triangle_acd_shadow_72h_logger_and_purged_walkforward(self) -> None:
        import json
        import tempfile
        import types
        import deep_cold_forensics as dcf
        import triangle_acd as tacd

        # 1. Config YAML triangle_acd section parses with zero conflicts
        refined_yaml = HERE / "config_enhanced.yaml"
        mgr = cockpit_config.CockpitConfigManager(yaml_paths=(str(refined_yaml),))
        snap = mgr.get_snapshot()
        self.assertEqual(snap["conflicts"], [])
        self.assertTrue(snap["live"]["triangle_acd_enabled"])
        self.assertTrue(snap["live"]["triangle_acd_shadow_mode"])
        self.assertEqual(snap["live"]["x12_eff_t"], 3)
        self.assertEqual(snap["live"]["x12_m"], 7)
        self.assertEqual(snap["live"]["x12_scale_mode"], "capped_15x")
        self.assertAlmostEqual(snap["live"]["x12_cartridge_kes"], 14466.0, places=2)
        self.assertEqual(snap["live"]["descent_policy"], "let_finish")
        self.assertTrue(snap["live"]["ma20_sieve_enabled"])
        self.assertAlmostEqual(snap["live"]["ma20_dip_threshold"], 2.0, places=4)
        self.assertEqual(snap["live"]["ma20_lookback_rounds"], 5)
        self.assertEqual(tuple(snap["live"]["dyadic_active_tiers"]), ("LOW_2_16", "MID_32_128"))
        self.assertAlmostEqual(snap["live"]["cube_distortion_max"], 2.5, places=4)

        # 2. Strictly causal (< t) TriangleACDController transitions & outage guard
        ctrl = tacd.TriangleACDController(
            base_T=5,
            base_M=15,
            base_u=2.0,
            x12_eff_t=3,
            x12_m=7,
            x12_scale_mode="capped_15x",
            x12_cartridge_kes=14466.0,
            xp_thresh=0.75,
            descent_policy="let_finish",
            xp_early_exit=False,
        )
        t0 = 1765600000.0
        r = 1
        # Warm-start < 10 rounds stays in CONTINUITY_GUARD (balanced equilibrium start)
        warm_eq = [1.3, 2.05, 1.4, 1.2, 2.1, 1.5, 1.3, 2.05, 1.4]
        for c_v in warm_eq:
            st = ctrl.observe(c_v, r, ts_epoch=t0 + r * 5.0)
            self.assertEqual(st["regime_state"], tacd.STATE_CONTINUITY_GUARD)
            r += 1

        # Build clean climb (hit_w24 >= 0.50 & ema_slope_prev > 0.0) without hitting XP_PEAK (>= 0.75)
        climb_seq = [2.4, 2.2, 1.4, 2.7, 1.3, 3.0, 2.5, 1.2, 3.2, 1.5, 3.4, 2.8, 1.4, 3.6, 1.3, 3.8, 1.2, 1.1, 1.1]
        for c_v in climb_seq:
            st = ctrl.observe(c_v, r, ts_epoch=t0 + r * 5.0)
            r += 1
        self.assertEqual(st["regime_state"], tacd.STATE_X1_X2)
        self.assertIn(st["square_state"], ("x1", "x2", "x3"))
        self.assertEqual(st["cur_cold_prev"], 3)

        # Contract evaluation across scale modes bounded by 14,466 KES cartridge
        c_3x = ctrl.evaluate_x12_contract(riskable_equity=80000.0, max_daily_loss=50000.0, scale_mode="capped_3x")
        self.assertTrue(c_3x.should_upscale)
        self.assertEqual(c_3x.unit, 6.0)
        self.assertEqual(c_3x.M, 7)

        c_15x = ctrl.evaluate_x12_contract(riskable_equity=80000.0, max_daily_loss=50000.0, scale_mode="capped_15x")
        self.assertTrue(c_15x.should_upscale)
        self.assertEqual(c_15x.unit, 30.0)
        self.assertAlmostEqual(c_15x.locked_cap_kes, 3810.0, places=2)

        c_20x = ctrl.evaluate_x12_contract(riskable_equity=80000.0, max_daily_loss=50000.0, scale_mode="capped_20x")
        self.assertTrue(c_20x.should_upscale)
        self.assertEqual(c_20x.unit, 40.0)
        self.assertAlmostEqual(c_20x.locked_cap_kes, 5080.0, places=2)

        c_max = ctrl.evaluate_x12_contract(riskable_equity=80000.0, max_daily_loss=50000.0, scale_mode="cartridge_max")
        self.assertTrue(c_max.should_upscale)
        self.assertEqual(c_max.unit, 113.0)  # floor(14466 / 127) = 113
        self.assertLessEqual(c_max.locked_cap_kes, 14466.0)

        # Reject u=8 M=13 on 13,000 KES cartridge (65,528 > 13,000)
        bad_ok, bad_cost, bad_cap, _ = cockpit_config.validate_cartridge_contract(
            unit=8.0, M=13, cartridge_budget_kes=13000.0
        )
        self.assertFalse(bad_ok)
        self.assertAlmostEqual(bad_cost, 65528.0, places=2)
        self.assertAlmostEqual(bad_cap, 13000.0, places=2)

        # Transition into STATE_DESCENT at cur_cold >= 6 -> blocks new X12 entry
        for _ in range(3):
            st_d = ctrl.observe(1.15, r, ts_epoch=t0 + r * 5.0)
            r += 1
        self.assertEqual(st_d["regime_state"], tacd.STATE_DESCENT)
        c_blk = ctrl.evaluate_x12_contract(riskable_equity=80000.0)
        self.assertFalse(c_blk.should_upscale)
        # descent_policy='let_finish' allows open X12 to finish; 'exit_on_descent' exits early
        self.assertFalse(ctrl.should_exit_open_x12()[0])
        ctrl.descent_policy = "exit_on_descent"
        self.assertTrue(ctrl.should_exit_open_x12()[0])

        # Outage break resets cur_cold and enforces CONTINUITY_GUARD warm-start >= 10
        st_gap = ctrl.observe(1.10, r + 5, ts_epoch=t0 + r * 5.0 + 400.0)
        self.assertEqual(st_gap["regime_state"], tacd.STATE_CONTINUITY_GUARD)
        self.assertEqual(st_gap["cur_cold_prev"], 1)
        self.assertEqual(st_gap["dyadic_tier"], "NONE")
        self.assertTrue(ctrl.should_exit_open_x12()[0])

        # STATE_XP_PEAK exhaustion blocks new X12 and respects xp_early_exit
        ctrl_xp = tacd.TriangleACDController(xp_thresh=0.75, xp_early_exit=True)
        for i_x in range(1, 15):
            st_xp = ctrl_xp.observe(3.5, i_x, ts_epoch=t0 + i_x * 5.0)
        self.assertEqual(st_xp["regime_state"], tacd.STATE_XP_PEAK)
        self.assertEqual(st_xp["square_state"], "xp")
        self.assertFalse(ctrl_xp.evaluate_x12_contract(riskable_equity=80000.0).should_upscale)
        self.assertTrue(ctrl_xp.should_exit_open_x12()[0])

        # 3. Structured 72h ShadowEventLogger strictly excludes within_72h_window == False
        with tempfile.TemporaryDirectory() as tmpd:
            s_path = os.path.join(tmpd, "shadow_72h.jsonl")
            s_log = tacd.ShadowEventLogger(log_path=s_path, window_hours=72.0, window_end_ts=t0 + 100.0 * 3600.0)
            # Outside 72h (ts = t0 + 10h)
            ev_old = s_log.log_event("x12_open", {"unit_kes": 30.0}, ts_epoch=t0 + 10.0 * 3600.0, round_idx=1)
            self.assertFalse(ev_old["within_72h_window"])
            s_log.log_event("x12_close", {"won": True, "steps_taken": 2, "cum_seq_spent_kes": 90.0, "net_cycle_pnl_kes": 30.0}, ts_epoch=t0 + 10.0 * 3600.0, round_idx=3)
            # Inside 72h (ts = t0 + 80h)
            ev_in = s_log.log_event("x12_open", {"unit_kes": 30.0, "dyadic_tier": "LOW_2_16", "square_state": "x2"}, ts_epoch=t0 + 80.0 * 3600.0, round_idx=10)
            self.assertTrue(ev_in["within_72h_window"])
            s_log.log_event("x12_step", {"step": 1, "step_stake_kes": 30.0}, ts_epoch=t0 + 80.0 * 3600.0, round_idx=10)
            s_log.log_event("x12_close", {"won": True, "steps_taken": 1, "cum_seq_spent_kes": 30.0, "net_cycle_pnl_kes": 30.0}, ts_epoch=t0 + 80.1 * 3600.0, round_idx=11)
            s_log.log_event("solvency_guard_trip", {"req_stake_kes": 3840.0}, ts_epoch=t0 + 81.0 * 3600.0, round_idx=12)
            s_log.emit_summary(ts_epoch=t0 + 82.0 * 3600.0)

            ev_res = tacd.evaluate_shadow_72h_log(s_path)
            self.assertEqual(ev_res["total_events_read"], 7)
            self.assertEqual(ev_res["excluded_outside_72h_count"], 2)
            self.assertEqual(ev_res["within_72h_events_count"], 5)
            self.assertEqual(ev_res["x12_opens"], 1)
            self.assertEqual(ev_res["x12_closes"], 1)
            self.assertEqual(ev_res["x12_wins"], 1)
            self.assertEqual(ev_res["solvency_guard_trips"], 1)
            self.assertAlmostEqual(ev_res["net_pnl_kes"], 30.0, places=2)

        # 4. AGMEngine integration: Live X12 climb entry + Pre-Step Guard + 100% [SHIELD_LEDGER] + Dyadic shadow telemetry
        added_shims = _install_optional_agm_shims()
        if "neural_optimizer" not in sys.modules:
            no_mod = types.ModuleType("neural_optimizer")
            class _DNRO:
                def __init__(self, base_T=5, learning_rate=0.005):
                    self.markov_classifier = type("_M", (), {"get_transition_probs_from_state": staticmethod(lambda _q: [0.25]*4)})()
                def update_moving_averages(self, *a, **kw): pass
                def record_state(self, *a, **kw): pass
                def build_features(self, *a, **kw): return [0.0]*6
                def track_hot_regime_metrics(self, *a, **kw): pass
                def process_outcome(self, *a, **kw): pass
                def get_optimal_adjustment(self, *a, **kw): return 0, 0, 0.0
            no_mod.RealTimeNeuralOptimizer = _DNRO
            sys.modules["neural_optimizer"] = no_mod
            added_shims.append("neural_optimizer")
        if "pattern_tracker" not in sys.modules:
            pt_mod = types.ModuleType("pattern_tracker")
            class _DPT:
                def __init__(self, *a, **kw): pass
                def add_sequence(self, *a, **kw): pass
                def save(self, *a, **kw): pass
                def get_best_target_advice(self, *a, **kw): return None
                def compute_class_probabilities(self, *a, **kw): return {}
                def get_all_scores(self, *a, **kw): return {}
            pt_mod.PreCursorPatternTracker = _DPT
            sys.modules["pattern_tracker"] = pt_mod
            added_shims.append("pattern_tracker")

        import chartpro995
        try:
            with tempfile.TemporaryDirectory() as tmpd_eng:
                s_eng_log = os.path.join(tmpd_eng, "eng_shadow.jsonl")
                eng = chartpro995.AGMEngine(
                    base_unit=2.0,
                    base_T=5,
                    base_M=15,
                    initial_balance=80000.0,
                    stop_loss=-50000.0,
                    max_daily_loss=-50000.0,
                    nro_dynamic_t_m=False,
                    triangle_acd_enabled=True,
                    triangle_acd_shadow_mode=False,
                    x12_eff_t=3,
                    x12_m=7,
                    x12_scale_mode="capped_15x",
                    x12_cartridge_kes=14466.0,
                    descent_policy="exit_on_descent",
                    triangle_acd_shadow_log_path=s_eng_log,
                )
                eng._is_backtesting = True
                warm_seq = [
                    1.3, 2.05, 1.4, 1.2, 2.1, 1.5, 1.3, 2.05, 1.4,
                    2.4, 2.2, 1.4, 2.7, 1.3, 3.0, 2.5, 1.2, 3.2, 1.5, 3.4, 2.8, 1.4, 3.6, 1.3, 3.8, 1.2, 1.1,
                ]
                r_e = 1
                sig_e, stake_e = "WAIT", 0.0
                for c_v in warm_seq:
                    sig_e, stake_e, _ = eng.observe(c_v, r_e, ts_epoch=t0 + r_e * 5.0)
                    r_e += 1
                # Trigger at cur_cold == 3 (< baseline T=5) via STATE_X1_X2
                sig_e, stake_e, _ = eng.observe(1.15, r_e, ts_epoch=t0 + r_e * 5.0)
                r_e += 1
                self.assertEqual(sig_e, "BET")
                self.assertAlmostEqual(stake_e, 30.0, places=2)
                self.assertTrue(eng.active_seq_is_x12)
                self.assertEqual(eng.active_seq_M, 7)
                for k_field in ("dyadic_tier", "ma20_raw_prev", "ma20_sieve_active", "square_state", "cube_distortion_prev"):
                    self.assertIn(k_field, eng.last_prediction)

                # Step 1 loses, Step 2 bets 60 and wins -> 100% [SHIELD_LEDGER] & x12_close logged with dyadic fields
                eng.settle(False, stake_e, r_e - 1, ts_epoch=t0 + (r_e - 1) * 5.0)
                sig_2, stake_2, _ = eng.observe(1.10, r_e, ts_epoch=t0 + r_e * 5.0)
                self.assertEqual(sig_2, "BET")
                self.assertAlmostEqual(stake_2, 60.0, places=2)
                eng.settle(True, stake_2, r_e, ts_epoch=t0 + r_e * 5.0)
                self.assertFalse(eng.active_seq_is_x12)
                self.assertGreaterEqual(eng.shield_emissions_count, 1)

                ev_eng = tacd.evaluate_shadow_72h_log(s_eng_log)
                self.assertEqual(ev_eng["x12_opens"], 1)
                self.assertEqual(ev_eng["x12_closes"], 1)
                self.assertEqual(ev_eng["x12_wins"], 1)
                self.assertAlmostEqual(ev_eng["net_pnl_kes"], 30.0, places=2)

                with open(s_eng_log, "r", encoding="utf-8") as sf:
                    logged_rows = [json.loads(ln) for ln in sf if ln.strip()]
                self.assertGreaterEqual(len(logged_rows), 3)
                for row_ev in logged_rows:
                    for k_field in ("dyadic_tier", "ma20_raw_prev", "ma20_sieve_active", "square_state", "cube_distortion_prev"):
                        self.assertIn(k_field, row_ev)

        finally:
            try:
                chartpro995._feed_engine.stop()
            except Exception:
                pass
            for sname in added_shims:
                sys.modules.pop(sname, None)

        # 5. Multi-depth (x12_m in {5, 6, 7}) 5-Fold Purged Walk-Forward Validation (purge = 250)
        rows_wf = dcf.generate_calibrated_stress_dataset(n_rounds=6000, seed=20261216)
        wf = tacd.run_triangle_acd_purged_walkforward(
            rows_wf,
            initial_principal=80000.0,
            n_splits=5,
            purge_rounds=250,
            x12_cartridge_kes=14466.0,
            x12_m_values=(5, 6, 7),
        )
        self.assertEqual(wf["n_splits"], 5)
        self.assertEqual(wf["purge_rounds"], 250)
        self.assertEqual(wf["x12_m_grid"], [5, 6, 7])
        variants = wf["variants"]
        for expected_v in (
            "arm1_baseline_defensive",
            "arm2_acd_m5_capped_15x_let_finish",
            "arm2_acd_m6_capped_15x_let_finish",
            "arm2_acd_capped_15x_let_finish",
            "arm2_acd_capped_15x_exit_on_descent",
            "arm2_acd_capped_20x_let_finish",
            "arm2_acd_capped_20x_exit_on_descent",
            "arm2_acd_cartridge_max_let_finish",
            "arm2_acd_cartridge_max_exit_on_descent",
        ):
            self.assertIn(expected_v, variants)
            vm = variants[expected_v]
            self.assertEqual(vm["ceiling_breaks"], 0, f"Ceiling break in {expected_v}")
            self.assertEqual(vm["deficit_skims"], 0, f"Deficit skim in {expected_v}")
            self.assertEqual(vm["stop_loss_overshoot_kes"], 0.0, f"Overshoot in {expected_v}")
            if vm["acd_enabled"]:
                self.assertGreater(vm["x12_opens"], 0, f"Expected active X12 entries in {expected_v}")
            self.assertGreaterEqual(vm["max_24h_dd"], 0.0)
            self.assertGreaterEqual(vm["drawdown_brake_triggers_pct"], 0.0)
            self.assertGreaterEqual(vm["shield_emission_coverage_pct"], 99.9)
            self.assertIn("bh_fdr_q", vm)
            self.assertIn("brier_score", vm)

    def test_dyadic_acd_ma20_sieve_cube_distortion_and_mining(self) -> None:
        import deep_cold_forensics as dcf
        import triangle_acd as tacd

        t0 = 1765600000.0
        # 1. All 10 nested Dyadic ACD (H_k, S_k) detectors + tier tagging + zero-lookahead invariance
        for peak, shoulder in tacd.DYADIC_LEVELS:
            c_ctrl = tacd.TriangleACDController(cube_distortion_max=100.0)
            r = 1
            for k in range(12):
                c_ctrl.observe(1.4 if k % 2 == 0 else 2.05, r, ts_epoch=t0 + r * 5.0)
                r += 1
            c_ctrl.observe(float(shoulder) + 0.1, r, ts_epoch=t0 + r * 5.0)
            c_ctrl.observe(float(peak) + 0.5, r + 1, ts_epoch=t0 + (r + 1) * 5.0)
            st_dy = c_ctrl.observe(float(shoulder) + 0.2, r + 2, ts_epoch=t0 + (r + 2) * 5.0)
            self.assertIn(peak, st_dy["dyadic_levels_active"])
            self.assertEqual(st_dy["dyadic_tier"], tacd.dyadic_tier_for_peak(peak))

        # Zero-lookahead check: altering future rounds (>= t) cannot change state at t
        seq_a = [1.2, 1.4, 2.1, 1.3, 1.5, 1.1, 1.8, 1.3, 1.2, 1.6, 1.4, 2.4, 4.5, 2.2, 1.3]
        seq_b = seq_a[:-1] + [500.0]
        ca = tacd.TriangleACDController()
        cb = tacd.TriangleACDController()
        for idx in range(len(seq_a) - 1):
            sa = ca.observe(seq_a[idx], idx + 1, ts_epoch=t0 + (idx + 1) * 5.0)
            sb = cb.observe(seq_b[idx], idx + 1, ts_epoch=t0 + (idx + 1) * 5.0)
            self.assertEqual(sa, sb)

        # 2. MA(20) <= 2.0 Dip-Hook + 100x plateau awareness
        c_ma = tacd.TriangleACDController(ma20_sieve_enabled=True, ma20_dip_threshold=2.0, ma20_lookback_rounds=5)
        dip_seq = [1.5] * 19 + [1.2]
        for i_m, v_m in enumerate(dip_seq, start=1):
            st_dip = c_ma.observe(v_m, i_m, ts_epoch=t0 + i_m * 5.0)
        self.assertLessEqual(st_dip["ma20_raw_prev"], 2.0)
        self.assertTrue(st_dip["recent_ma20_sub2x_dip"])
        # Upward hook on next round (2.6 replaces 1.5 -> MA(20)_{t-1} > MA(20)_{t-2})
        st_hook = c_ma.observe(2.6, 21, ts_epoch=t0 + 21 * 5.0)
        self.assertGreater(st_hook["ma20_slope_prev"], 0.0)
        self.assertTrue(st_hook["ma20_sieve_active"])

        # Single 100x spike inflates raw MA(20) above 2.0 while log2 MA remains <= 1.0 (plateau filtered)
        c_plat = tacd.TriangleACDController()
        plat_seq = [1.15] * 19 + [100.0]
        for i_p, v_p in enumerate(plat_seq, start=1):
            st_plat = c_plat.observe(v_p, i_p, ts_epoch=t0 + i_p * 5.0)
        self.assertGreater(st_plat["ma20_raw_prev"], 2.0)
        self.assertTrue(st_plat["ma20_plateau_filtered"])

        # 3. W=48 MAD outburst normalization + cube_distortion_prev > 2.5 triggers STATE_XP_PEAK ("xp")
        c_cube = tacd.TriangleACDController(cube_distortion_max=2.5)
        for i_c in range(1, 31):
            c_cube.observe(1.4 if i_c % 2 == 1 else 2.2, i_c, ts_epoch=t0 + i_c * 5.0)
        # Inject extreme 512x outburst burst -> cubed MAD deviation exceeds 2.5 -> blocks X12
        for j_c, spike_v in enumerate((512.0, 256.0, 128.0), start=31):
            st_ex = c_cube.observe(spike_v, j_c, ts_epoch=t0 + j_c * 5.0)
        self.assertGreater(st_ex["cube_distortion_prev"], 2.5)
        self.assertEqual(st_ex["regime_state"], tacd.STATE_XP_PEAK)
        self.assertEqual(st_ex["square_state"], "xp")
        self.assertFalse(c_cube.evaluate_x12_contract(riskable_equity=80000.0).should_upscale)

        # 4. Causal per-level pattern mining across 10 dyadic levels, MA(20) sieve, and square states
        rows_m = dcf.generate_calibrated_stress_dataset(n_rounds=3000, seed=20261217)
        mined = tacd.mine_dyadic_acd_and_sieve_patterns(rows_m)
        self.assertGreater(mined["total_causal_rounds"], 2500)
        self.assertEqual(len(mined["dyadic_levels"]), 10)
        for pk, _ in tacd.DYADIC_LEVELS:
            lv = mined["dyadic_levels"][str(pk)]
            self.assertIn("wilson_ci_95", lv)
            self.assertIn("bh_fdr_q", lv)
        for sq in tacd.VALID_SQUARE_STATES:
            self.assertIn(sq, mined["square_states"])
            self.assertIn("bh_fdr_q", mined["square_states"][sq])
        self.assertIn("dip_hook", mined["ma20_sieve"])
        self.assertIn("plateau_filtered", mined["ma20_sieve"])

    def test_round_id_discontinuity_audit_and_ledger_reconciliation(self) -> None:
        import deep_cold_forensics as dcf

        # 1. Opaque hex/UUID suffixes like '1a2b3c49' previously caused spurious discontinuities
        self.assertIsNone(dcf._extract_numeric_round_id("ab12cd79"))
        self.assertIsNone(dcf._extract_numeric_round_id("9f8e7d6c5b4a32"))
        self.assertEqual(dcf._extract_numeric_round_id("10455"), 10455)
        self.assertEqual(dcf._extract_numeric_round_id("round_420"), 420)
        self.assertEqual(dcf._extract_numeric_round_id("#99"), 99)

        t0 = 1765600000.0
        hex_ids = [
            "a1b2c312", "f4e5d603", "c1223399", "e4556601", "a7889955",
            "aa11bb04", "cc22dd88", "ee33ff02", "b9887710", "d5443307",
            "1234abcd", "deadbe99", "cafe0011", "beef0002", "face0077",
        ]
        records_hex = []
        for idx, rid in enumerate(hex_ids):
            records_hex.append({
                "round_id": rid,
                "round_idx": None,
                "crash_multiplier": 1.3 if idx < 13 else 2.5,
                "ts_epoch": t0 + idx * 15.0,
                "vol_valid": True,
            })

        diag = dcf._diagnose_round_id_sequence(records_hex)
        self.assertEqual(diag["round_id_format"], "OPAQUE_HASH_OR_UUID")
        self.assertGreater(diag["legacy_trailing_digit_false_discontinuities"], 0)

        audit_hex = dcf.run_thirteen_spike_and_continuity_audit(records_hex)
        ca = audit_hex["check_a_gap_and_desync_audit"]
        self.assertEqual(ca["archive_discontinuities_total"], 0)
        self.assertEqual(ca["events_12plus_bordering_discontinuity"], 0)
        self.assertEqual(ca["timestamp_gap_breaks_total"], 0)

        # Real > 180s timestamp gap immediately after a 12+ event IS still flagged
        records_gap = list(records_hex)
        records_gap[-1] = dict(records_gap[-1], ts_epoch=records_gap[-2]["ts_epoch"] + 400.0)
        audit_gap = dcf.run_thirteen_spike_and_continuity_audit(records_gap)
        ca_gap = audit_gap["check_a_gap_and_desync_audit"]
        self.assertEqual(ca_gap["timestamp_gap_breaks_total"], 1)
        self.assertGreaterEqual(ca_gap["events_12plus_bordering_discontinuity"], 1)

        # 2. Data & Double-Entry Accounting Audit
        stress_rows = dcf.generate_calibrated_stress_dataset(n_rounds=1200, seed=20261218)
        stress = dcf.simulate_before_vs_after_stress(stress_rows, initial_principal=80000.0)
        data_audit = dcf.build_data_and_accounting_audit(
            stress_rows,
            term_audit={"terminal_log_present": False, "crashes_logged_count": 0},
            dc_stats=dcf.analyze_deep_cold_events(stress_rows),
            stress=stress,
            audit_13=dcf.run_thirteen_spike_and_continuity_audit(stress_rows),
        )
        self.assertTrue(data_audit["double_entry_conservation"]["arm_b_hardened"]["passed"])
        self.assertTrue(data_audit["double_entry_conservation"]["arm_b_plus_optimized"]["passed"])

    def test_calibration_bootstrap_and_arm3_dynamic_m_controller(self) -> None:
        import deep_cold_forensics as dcf
        import triangle_acd as tacd

        # 1. Calibration diagnostics (10-bin reliability table & ECE)
        preds = [(0.52, 1.0), (0.52, 0.0), (0.48, 0.0), (0.48, 1.0)] * 25
        cal = tacd.compute_calibration_diagnostics(preds, climatology_p=0.50, n_bins=10)
        self.assertEqual(cal["n"], 100)
        self.assertEqual(len(cal["reliability_table"]), 10)
        self.assertLess(cal["ece"], 0.05)
        self.assertGreater(cal["brier_score"], 0.0)
        self.assertGreater(cal["log_loss"], 0.0)

        # 2. Moving block bootstrap (deterministic + identical zero-diff null == 1.0)
        base_s = [0.0, 2.0, -1.0, 1.0] * 100
        better_s = [x + 0.5 for x in base_s]
        mb_same = tacd.moving_block_bootstrap_test(base_s, base_s, block_len=20, n_boot=100)
        self.assertEqual(mb_same["p_value"], 1.0)
        mb_diff = tacd.moving_block_bootstrap_test(better_s, base_s, block_len=20, n_boot=100)
        self.assertAlmostEqual(mb_diff["observed_mean_diff_per_round"], 0.5, places=5)
        self.assertLessEqual(mb_diff["p_value"], 0.05)

        # 3. TriangleACDController dynamic m + anti-inversion cap + FDR edge gate
        t0 = 1765600000.0
        warm_seq = [
            1.3, 2.05, 1.4, 1.2, 2.1, 1.5, 1.3, 2.05, 1.4,
            2.4, 2.2, 1.4, 2.7, 1.3, 3.0, 2.5, 1.2, 3.2, 1.5, 3.4, 2.8, 1.4, 3.6, 1.3, 3.8, 1.2, 1.1, 1.15,
        ]
        # FDR gate enabled & passed=False -> must block X12 escalation
        ctrl_fdr = tacd.TriangleACDController(
            dynamic_m_enabled=True, require_fdr_edge_gate=True, fdr_edge_passed=False
        )
        for i, v in enumerate(warm_seq, start=1):
            ctrl_fdr.observe(v, i, ts_epoch=t0 + i * 5.0)
        c_fdr = ctrl_fdr.evaluate_x12_contract(riskable_equity=80000.0)
        self.assertFalse(c_fdr.should_upscale)
        self.assertIn("BLOCKED_BY_FDR_STATISTICAL_GATE", c_fdr.reason)

        # Dynamic m loosens toward dynamic_m_max under 24h DD stress & consecutive losses; anchor cap limits u
        ctrl_dyn = tacd.TriangleACDController(
            dynamic_m_enabled=True,
            dynamic_m_min=7,
            dynamic_m_max=10,
            x12_scale_mode="headroom_adaptive",
            max_24h_dd_cap_kes=8192.0,
            adaptive_cycle_risk_kes=5100.0,
        )
        for i, v in enumerate(warm_seq, start=1):
            ctrl_dyn.observe(v, i, ts_epoch=t0 + i * 5.0)
        c_calm = ctrl_dyn.evaluate_x12_contract(riskable_equity=80000.0, rolling_24h_dd_kes=0.0)
        self.assertTrue(c_calm.should_upscale)
        self.assertEqual(c_calm.M, 7)

        ctrl_dyn.record_x12_outcome(False)
        c_stress = ctrl_dyn.evaluate_x12_contract(riskable_equity=80000.0, rolling_24h_dd_kes=3600.0)
        self.assertTrue(c_stress.should_upscale)
        self.assertGreaterEqual(c_stress.M, 9)
        self.assertLess(c_stress.unit, c_calm.unit)

        # High DD blocks new X12 completely
        c_block = ctrl_dyn.evaluate_x12_contract(riskable_equity=80000.0, rolling_24h_dd_kes=6500.0)
        self.assertFalse(c_block.should_upscale)

        # 4. Walk-forward includes Arm 3 variants + causal calibration & block bootstrap
        rows_wf = dcf.generate_calibrated_stress_dataset(n_rounds=4500, seed=20261219)
        wf = tacd.run_triangle_acd_purged_walkforward(
            rows_wf,
            initial_principal=80000.0,
            n_splits=5,
            purge_rounds=250,
            x12_m_values=(7,),
        )
        self.assertIn("causal_calibration_and_bootstrap", wf)
        self.assertIn("best_risk_capped_variant", wf)
        oos_cal = wf["causal_calibration_and_bootstrap"]["oos_regime_calibration"]
        self.assertEqual(len(oos_cal["reliability_table"]), 10)
        for arm3_v in (
            "arm3_dynamic_m_fdr_gated",
            "arm3_dynamic_m_headroom_capped_15x",
            "arm3_dynamic_m_headroom_capped_20x",
            "arm3_dynamic_m_headroom_adaptive",
        ):
            self.assertIn(arm3_v, wf["variants"])
            vm = wf["variants"][arm3_v]
            self.assertIn("calmar_24h", vm)
            self.assertIn("passes_hard_risk_caps", vm)
            self.assertIn("log_loss", vm)
            self.assertIn("ece", vm)
            self.assertIn("bootstrap_p_value", vm)
            self.assertEqual(vm["ceiling_breaks"], 0)
            self.assertEqual(vm["deficit_skims"], 0)
            self.assertEqual(vm["stop_loss_overshoot_kes"], 0.0)

    def test_dual_panel_sniper_config_and_zero_conflicts(self) -> None:
        import dual_panel_sniper as dps

        cfg_path = HERE / "config.json"
        self.assertTrue(cfg_path.is_file(), f"config.json missing at {cfg_path}")
        cfg = dps.DualPanelSniperConfig.from_file(str(cfg_path))
        self.assertAlmostEqual(cfg.p1_allocation_pct, 0.80)
        self.assertAlmostEqual(cfg.p2_allocation_pct, 0.20)
        self.assertEqual(cfg.m_base, 9)
        self.assertEqual(cfg.p1_base_t, 6)
        self.assertEqual(cfg.p1_t_cap, 5)
        self.assertAlmostEqual(cfg.p1_target_mult, 1.95)
        self.assertAlmostEqual(cfg.p1_vault_share, 0.50)
        self.assertAlmostEqual(cfg.p1_vault_equity_weight, 0.75)
        self.assertEqual(cfg.p1_post_stop_cooldown, 10)
        self.assertEqual(cfg.t_cap_up, 1)
        self.assertEqual(cfg.t_cap_dn, 2)
        self.assertEqual(cfg.p2_compound_depth_target, 5)
        self.assertEqual(cfg.candidate_targets, (1.5, 1.75, 2.0, 2.25, 2.5, 3.0))

        # Validation rejects invalid depth, unbounded retries, or over-allocated splits
        with self.assertRaises(ValueError):
            dps.DualPanelSniperConfig(p2_compound_depth_target=11)
        with self.assertRaises(ValueError):
            dps.DualPanelSniperConfig(p2_compound_depth_target=0)
        with self.assertRaises(ValueError):
            dps.DualPanelSniperConfig(t_cap_up=3)
        with self.assertRaises(ValueError):
            dps.DualPanelSniperConfig(p1_allocation_pct=0.90, p2_allocation_pct=0.20)
        with self.assertRaises(ValueError):
            dps.DualPanelSniperConfig(p2_reload_profit_share=0.80, p2_vault_lock_share=0.30)
        with self.assertRaises(ValueError):
            dps.DualPanelSniperConfig(p1_target_mult=1.0)
        with self.assertRaises(ValueError):
            dps.DualPanelSniperConfig(p1_vault_equity_weight=1.5)
        with self.assertRaises(ValueError):
            dps.DualPanelSniperConfig(p1_post_stop_cooldown=-1)

        # config_enhanced.yaml loads dual_panel_sniper with zero conflicts
        mgr = cockpit_config.CockpitConfigManager(yaml_paths=(str(HERE / "config_enhanced.yaml"),))
        snap = mgr.get_snapshot()
        self.assertEqual(snap["conflicts"], [])
        self.assertTrue(snap["live"]["dual_panel_sniper_enabled"])
        self.assertTrue(snap["live"]["p2_sniper_shadow_mode"])
        self.assertEqual(snap["live"]["p2_compound_depth_target"], 5)
        self.assertEqual(snap["live"]["p1_m_base"], 9)
        self.assertEqual(snap["live"]["p1_base_t"], 6)
        self.assertEqual(snap["live"]["p1_t_cap"], 5)
        self.assertAlmostEqual(snap["live"]["p1_target_mult"], 1.95)
        self.assertAlmostEqual(snap["live"]["p1_vault_equity_weight"], 0.75)
        self.assertEqual(snap["live"]["p1_post_stop_cooldown"], 10)

    def test_dual_panel_sniper_strict_zero_lookahead_and_gap_censor(self) -> None:
        import dual_panel_sniper as dps
        import deep_cold_forensics as dcf

        rows_a = dcf.generate_calibrated_stress_dataset(n_rounds=100, seed=777)
        rows_b = [dict(r) for r in rows_a]
        # Mutate ONLY target round t=79 outcome & telemetry
        rows_a[79] = dict(rows_a[79], crash_multiplier=1.01, total_bets_placed=99999.0)
        rows_b[79] = dict(rows_b[79], crash_multiplier=250.0, total_bets_placed=10.0)

        cfg = dps.DualPanelSniperConfig()
        eng_a = dps.DualPanelExecutionEngine(cfg=cfg)
        eng_b = dps.DualPanelExecutionEngine(cfg=cfg)

        for i in range(79):
            ra, rb = rows_a[i], rows_b[i]
            eng_a.step_round(
                float(ra["crash_multiplier"]),
                ts_epoch=ra.get("ts_epoch"),
                total_bets=ra.get("total_bets_placed"),
                player_count=ra.get("player_count_peak"),
            )
            eng_b.step_round(
                float(rb["crash_multiplier"]),
                ts_epoch=rb.get("ts_epoch"),
                total_bets=rb.get("total_bets_placed"),
                player_count=rb.get("player_count_peak"),
            )

        dec_a = eng_a.decide_before_round(ts_epoch=rows_a[79].get("ts_epoch"))
        dec_b = eng_b.decide_before_round(ts_epoch=rows_b[79].get("ts_epoch"))
        self.assertEqual(dec_a, dec_b)

        # Gap censoring resets indicators cleanly after >180s outage
        feat = dps.CausalSignalFeatureEngine(gap_censor_sec=180.0)
        ts = 1765600000.0
        for i in range(35):
            st = feat.observe(1.4 if i % 2 == 0 else 2.6, ts_epoch=ts + i * 5.0)
        self.assertEqual(st["seg_len"], 35)
        self.assertIsNotNone(st["ma20"])
        st_gap = feat.observe(1.5, ts_epoch=ts + 35 * 5.0 + 400.0)
        self.assertEqual(st_gap["gap_breaks"], 1)
        self.assertEqual(st_gap["seg_len"], 1)
        self.assertIsNone(st_gap["ma20"])

    def test_dual_panel_sniper_memoryless_stops_sub2x_recovery_and_compounding(self) -> None:
        import dual_panel_sniper as dps

        # 1. Verify sub-2.0x (1.5x) attempt-1 recovery stays strictly net-positive & bounded
        cfg_sub2 = dps.DualPanelSniperConfig(
            initial_bankroll=1000.0,
            p1_allocation_pct=0.0,
            p2_allocation_pct=1.0,
            m_low_up=5,
            m_low_dn=5,
            t_cap_up=1,
            t_cap_dn=2,
            p2_allowed_signals=("ma_cross_macd_dn",),
            dynamic_target_enabled=False,
            default_target=1.5,
        )
        eng_sub2 = dps.DualPanelExecutionEngine(cfg=cfg_sub2, enable_p1=False, enable_p2=True, force_fixed_target=1.5)
        # Warm 40 rounds up then inject a ma_cross_macd_dn trigger
        t0 = 1765600000.0
        # Spike pushes MACD above MA20 (ma_cross_macd_dn), then decay crosses back (ma_cross_macd_up)
        crashes_warm = [1.5] * 28 + [60.0] * 2 + [1.2] * 25
        armed_step0 = False
        for idx, c in enumerate(crashes_warm):
            dec = eng_sub2.decide_before_round(ts_epoch=t0 + idx * 5.0)
            if eng_sub2.p2_state == dps.P2_STATE_IN_SHOT and not armed_step0:
                armed_step0 = True
                s0 = dec["p2_stake"]
                self.assertGreater(s0, 0.0)
                # Force attempt 0 loss (1.1x < 1.5x) -> must stake attempt 1 and win at 1.5x net-positively
                eng_sub2.settle_round(1.10, ts_epoch=t0 + idx * 5.0)
                dec1 = eng_sub2.decide_before_round(ts_epoch=t0 + (idx + 1) * 5.0)
                s1 = dec1["p2_stake"]
                self.assertGreater(s1, s0)
                self.assertLessEqual(s0 + s1, eng_sub2._p2_shot_max_exposure + 1e-4)
                st1 = eng_sub2.settle_round(1.50, ts_epoch=t0 + (idx + 1) * 5.0)
                self.assertGreater(s0 * (-1.0) + s1 * 0.50, 0.0)
                self.assertEqual(eng_sub2.p2_shots_won, 1)
                self.assertEqual(eng_sub2.p2_compound_step, 1)
                self.assertGreater(st1["total_equity"], 1000.0)
                break
            eng_sub2.settle_round(c, ts_epoch=t0 + idx * 5.0)
        self.assertTrue(armed_step0, "Expected synthetic stream to arm ma_cross_macd_dn")
        ok, err = eng_sub2.verify_conservation()
        self.assertTrue(ok, f"Conservation error: {err}")

        # 2. Verify STOP_RESET resets compound_step to 0 & enforces max_consecutive_stops cooldown
        cfg_stop = dps.DualPanelSniperConfig(
            initial_bankroll=1000.0,
            p1_allocation_pct=0.0,
            p2_allocation_pct=1.0,
            t_cap_up=1,
            t_cap_dn=2,
            max_consecutive_stops=2,
            stop_cooldown_rounds=8,
            p2_allowed_signals=("ma_cross_macd_up", "ma_cross_macd_dn"),
            dynamic_target_enabled=False,
        )
        eng_stop = dps.DualPanelExecutionEngine(cfg=cfg_stop, enable_p1=False, enable_p2=True, force_fixed_target=2.0)
        eng_stop.p2_compound_step = 4
        # Spike creates ma_cross_macd_dn -> sub-2.0x outcomes force bounded STOP_RESET
        seq = [1.5] * 28 + [60.0] + [1.1] * 15 + [60.0] + [1.1] * 15
        for idx, c in enumerate(seq):
            dec = eng_stop.decide_before_round(ts_epoch=t0 + idx * 5.0)
            c_out = 1.05 if dec["p2_stake"] > 0.0 else c
            eng_stop.settle_round(c_out, ts_epoch=t0 + idx * 5.0)
        self.assertGreaterEqual(eng_stop.p2_shots_stopped, 1)
        self.assertIn(f"{dps.P2_STATE_IN_SHOT}->{dps.P2_STATE_STOP_RESET}", eng_stop.p2_transition_counts)
        self.assertEqual(eng_stop.p2_compound_step, 0)
        ok_s, err_s = eng_stop.verify_conservation()
        self.assertTrue(ok_s, f"Conservation error on stop test: {err_s}")

        # 3. Verify win-compounding reload chain up to depth 10 + vault ratchet across idle gaps
        cfg_chain = dps.DualPanelSniperConfig(
            initial_bankroll=1000.0,
            p1_allocation_pct=0.80,
            p2_allocation_pct=0.20,
            p2_compound_depth_target=10,
            p2_reload_profit_share=0.75,
            p2_vault_lock_share=0.25,
            lock_after_compound_step=5,
            lock_profit_floor_pct=0.50,
            p2_allowed_signals=("ma_cross_macd_up", "ma_cross_macd_dn"),
            dynamic_target_enabled=False,
        )
        eng_ch = dps.DualPanelExecutionEngine(cfg=cfg_chain, force_fixed_target=2.0)
        # Repeat wave pattern that induces crosses, and whenever P2 is IN_SHOT force a >=2.0x win!
        wave_pat = ([1.5] * 28 + [60.0] * 2 + [1.2] * 25)
        r_idx = 0
        while eng_ch.p2_chains_completed < 1 and r_idx < 2500:
            dec = eng_ch.decide_before_round(ts_epoch=t0 + r_idx * 5.0)
            c_out = 2.50 if dec["p2_stake"] > 0.0 else wave_pat[r_idx % len(wave_pat)]
            eng_ch.settle_round(c_out, ts_epoch=t0 + r_idx * 5.0)
            r_idx += 1
        self.assertGreaterEqual(eng_ch.p2_chains_completed, 1)
        self.assertEqual(eng_ch.p2_compound_reach_counts[5], 1)
        self.assertEqual(eng_ch.p2_compound_reach_counts[10], 1)
        self.assertGreater(eng_ch.p2_vault_kes, 0.0)
        self.assertIn(f"{dps.P2_STATE_IN_SHOT}->{dps.P2_STATE_HIT_RELOADED}", eng_ch.p2_transition_counts)
        self.assertIn(f"{dps.P2_STATE_HIT_RELOADED}->{dps.P2_STATE_IDLE_SCANNING}", eng_ch.p2_transition_counts)
        ok_c, err_c = eng_ch.verify_conservation()
        self.assertTrue(ok_c, f"Conservation error on chain test: {err_c}")

    def test_dual_panel_validation_suite_and_target_locker(self) -> None:
        import dual_panel_sniper as dps
        import deep_cold_forensics as dcf

        # Dynamic Target Locker blocks overrides when N < min_sample_n and overrides cleanly on calibrated high EV
        cfg_tl = dps.DualPanelSniperConfig(min_sample_n=40, min_ev_edge=0.015, prior_strength=10.0)
        locker = dps.DynamicTargetLocker(cfg_tl)
        c_small = locker.select_and_lock("ma_cross_macd_up", "HIGH_TRAFFIC", compound_step=0)
        self.assertFalse(c_small.overridden_default)
        self.assertEqual(c_small.target_mult, 2.0)

        for _ in range(50):
            locker.observe_outcome(("ma_cross_macd_up",), "HIGH_TRAFFIC", 3.2)
        c_hi = locker.select_and_lock("ma_cross_macd_up", "HIGH_TRAFFIC", compound_step=2)
        self.assertTrue(c_hi.overridden_default)
        self.assertGreater(c_hi.target_mult, 2.0)
        self.assertGreater(c_hi.ev_est, 0.015)

        # Full 9-arm validation + 5-fold walk-forward + block bootstrap
        rows = dcf.generate_calibrated_stress_dataset(n_rounds=1200, seed=20261216)
        rep = dps.run_dual_panel_validation(
            rows,
            base_cfg=dps.DualPanelSniperConfig(),
            n_folds=5,
            n_bootstrap_paths=100,
            block_len=50,
        )
        expected_arms = (
            "p1_only",
            "p2_fixed2x_depth1",
            "p2_fixed2x_depth5",
            "p2_fixed2x_depth5_replenish",
            "p2_fixed2x_depth10",
            "p2_dynamic_target_depth1",
            "p2_dynamic_target_depth5",
            "p2_dynamic_target_depth10",
            "p1_p2_combined_fixed2x",
            "p1_p2_combined_dynamic_target",
        )
        for arm in expected_arms:
            self.assertIn(arm, rep["arms"])
            fa = rep["arms"][arm]["full_archive"]
            self.assertTrue(fa["double_entry_conserved"], f"Conservation failed in arm {arm}")
            self.assertIn("win24h_mean_pnl", fa)
            self.assertIn("active_windows_24h", fa)
            self.assertIn("active_win24h_median_pnl", fa)
            self.assertIn("p2_max_chain_reached", fa)
            self.assertEqual(rep["arms"][arm]["walkforward_5fold"]["folds_evaluated"], 5)
            mc = rep["arms"][arm]["block_bootstrap_1000"]
            self.assertIn("prob_profitable", mc)
            self.assertIn("p5_pnl", mc)
            self.assertIn("p95_pnl", mc)

        # Verify slice_24h_windows resists out-of-order clock glitches & load_round_records_from_path parses JSONL
        base_t = 1765600000.0
        recs_ts = [
            {"crash_multiplier": 1.5, "ts_epoch": base_t},
            {"crash_multiplier": 2.2, "ts_epoch": base_t - 10.0},  # minor rollback must NOT shatter window
            {"crash_multiplier": 1.8, "ts_epoch": base_t + 3600.0},
            {"crash_multiplier": 3.1, "ts_epoch": base_t + 86400.0 + 10.0},
        ]
        wins = dps.slice_24h_windows(recs_ts, window_sec=86400.0)
        self.assertEqual(len(wins), 2)
        self.assertEqual(wins[0][0], 0)
        self.assertEqual(wins[0][1], 3)

        import tempfile
        with tempfile.TemporaryDirectory() as td:
            jl = Path(td) / "sample_rounds.jsonl"
            jl.write_text(
                '{"crash_multiplier": 2.15, "timestamp": "2026-12-10T10:00:00Z", "total_bets_placed": 120}\n'
                '{"multiplier": 1.42, "round_end_time": 1765360805000, "player_count_peak": 45}\n',
                encoding="utf-8",
            )
            loaded = dps.load_round_records_from_path(str(jl))
            self.assertEqual(len(loaded), 2)
            self.assertAlmostEqual(loaded[0]["crash_multiplier"], 2.15)
            self.assertEqual(loaded[0]["total_bets_placed"], 120)
            self.assertAlmostEqual(loaded[1]["crash_multiplier"], 1.42)
            self.assertEqual(loaded[1]["player_count_peak"], 45)

        # Verify p1_t_cap + p1_vault_share + p2_auto_replenish_from_vault preserve exact double-entry conservation
        cfg_rep = dps.DualPanelSniperConfig(
            initial_bankroll=1000.0,
            p1_allocation_pct=0.80,
            p2_allocation_pct=0.20,
            p1_t_cap=6,
            p1_vault_share=0.50,
            p2_compound_depth_target=5,
            p2_auto_replenish_from_vault=True,
        )
        eng_rep = dps.DualPanelExecutionEngine(cfg=cfg_rep)
        for r in rows[:400]:
            eng_rep.step_round(
                float(r["crash_multiplier"]),
                ts_epoch=r.get("ts_epoch"),
                total_bets=r.get("total_bets_placed"),
                player_count=r.get("player_count_peak"),
            )
        ok_r, err_r = eng_rep.verify_conservation()
        self.assertTrue(ok_r, f"Conservation error with p1_vault_share + replenish: {err_r}")

    def test_refined_backtest_a_parity_and_accounting(self) -> None:
        import backtest_a

        cfg = backtest_a.SniperBenchmarkConfig()
        self.assertEqual(cfg.p2_compound_depth_target, 5)
        self.assertAlmostEqual(cfg.max_compound_target, 2.0)

        recs = backtest_a._generate_synthetic_stress_records(n=1500, seed=123)
        for m_name, d_cap, rep in (
            ("p1_only", 1, False),
            ("p2_fixed2x", 1, False),
            ("p2_fixed2x", 5, False),
            ("p2_fixed2x", 5, True),
            ("p2_fixed2x", 10, False),
            ("p2_dynamic", 5, False),
            ("combined_dynamic", 5, False),
        ):
            res = backtest_a.run_sniper_24h_benchmark(
                recs,
                cfg,
                mode=m_name,
                compound_depth_target=d_cap,
                auto_replenish_from_vault=rep,
            )
            self.assertTrue(
                res["double_entry_conserved"],
                f"Conservation error in {m_name} d={d_cap} rep={rep}: {res['conservation_error']}",
            )
            self.assertIn("active_windows_24h", res)
            self.assertIn("active_median_24h_pnl", res)
            self.assertIn("p2_starvation_rounds", res)

        # Verify rollback-resilient slice_24h_windows
        t0 = 1765600000.0
        rb_recs = [
            backtest_a.RoundRecord(crash=1.5, timestamp=t0),
            backtest_a.RoundRecord(crash=2.1, timestamp=t0 - 15.0),
            backtest_a.RoundRecord(crash=1.9, timestamp=t0 + 1800.0),
            backtest_a.RoundRecord(crash=2.8, timestamp=t0 + 86400.0 + 5.0),
        ]
        wins = backtest_a.slice_24h_windows(rb_recs, window_sec=86400.0)
        self.assertEqual(len(wins), 2)
        self.assertEqual(wins[0][0], 0)
        self.assertEqual(wins[0][1], 3)

        # Verify P1 net-profit vault skim preserves principal on multi-step wins
        p1_only_recs = [backtest_a.RoundRecord(crash=1.2, timestamp=t0 + i * 10.0) for i in range(5)]
        # Step 0 loss (u=1), Step 1 loss (2u=2), Step 2 win (4u=4, gross=8, spent=7, net=+1 -> vault=0.5, wager=+0.5)
        p1_only_recs.extend([
            backtest_a.RoundRecord(crash=1.2, timestamp=t0 + 50.0),
            backtest_a.RoundRecord(crash=1.2, timestamp=t0 + 60.0),
            backtest_a.RoundRecord(crash=2.5, timestamp=t0 + 70.0),
        ])
        cfg_p1 = backtest_a.SniperBenchmarkConfig(initial_bankroll=1000.0, p1_allocation_pct=1.0, p2_allocation_pct=0.0, m_base=4, p1_t_cap=4, p1_vault_share=0.50)
        res_p1 = backtest_a.run_sniper_24h_benchmark(p1_only_recs, cfg_p1, mode="p1_only")
        self.assertTrue(res_p1["double_entry_conserved"])
        self.assertGreater(res_p1["total_net_pnl"], 0.0)
        self.assertGreater(res_p1["p1_vault"], 0.0)


class TestPhase1SweetspotAudit(unittest.TestCase):
    def test_zero_lookahead_gap_censor_and_volume_dropout_masking(self) -> None:
        import p1_sweetspot_audit as psa

        base = psa._generate_synthetic_stress_records(n=140, seed=99)
        mutated = [
            psa.RoundRecord(
                crash=r.crash,
                timestamp=r.timestamp,
                total_bets=r.total_bets,
                player_peak=r.player_peak,
            )
            for r in base
        ]
        # Mutate round t=80 and all future rounds (crash spikes & zeroed volume)
        for k in range(80, len(mutated)):
            mutated[k].crash = 500.0 if k % 2 == 0 else 1.01
            mutated[k].total_bets = 0

        f_a = psa.compute_causal_sweetspot_features(base, gap_sec=180.0)
        f_b = psa.compute_causal_sweetspot_features(mutated, gap_sec=180.0)
        # Round t=80 decision features must depend strictly on <= 79 -> bit-for-bit identical
        self.assertEqual(f_a[:81], f_b[:81])

        # Gap censoring (>180s) resets seg_ready and cold_streak cleanly
        t0 = 1765600000.0
        gap_recs = [
            psa.RoundRecord(crash=1.2, timestamp=t0 + i * 10.0, total_bets=300 - i)
            for i in range(32)
        ]
        gap_recs.append(psa.RoundRecord(crash=1.3, timestamp=t0 + 32 * 10.0 + 400.0, total_bets=0))
        gap_recs.append(psa.RoundRecord(crash=2.5, timestamp=t0 + 32 * 10.0 + 410.0, total_bets=None))
        gf = psa.compute_causal_sweetspot_features(gap_recs, gap_sec=180.0)
        self.assertTrue(gf[31]["seg_ready"])
        self.assertTrue(gf[32]["gap_reset"])
        self.assertFalse(gf[32]["seg_ready"])
        self.assertEqual(gf[32]["cold_streak"], 0)
        # Volume dropout (0 and None) disables vol_valid & vol_contracting immediately on next decision
        self.assertFalse(gf[33]["vol_valid"])
        self.assertFalse(gf[33]["vol_contracting"])

    def test_modes_conservation_midcycle_lock_and_house_money_gating(self) -> None:
        import p1_sweetspot_audit as psa

        t0 = 1765600000.0
        recs = psa._generate_synthetic_stress_records(n=600, seed=2026)
        feats = psa.compute_causal_sweetspot_features(recs, gap_sec=180.0)

        for arch_mode in (
            "BASELINE",
            "MODE_A_FULL_SWITCH",
            "MODE_B_CUSHION_CARTRIDGE",
            "MODE_C_HOUSE_MONEY",
        ):
            spec = psa.P1SweetspotSpec(
                name=f"test_{arch_mode}",
                arch_mode=arch_mode,
                signal_name="S2_LOG2_EMA20_X2_RSI_VOL" if arch_mode != "BASELINE" else "NONE",
                initial_p1_bankroll=80000.0,
                turbo_t=2,
                turbo_m=6,
                turbo_t_cap=6,
                turbo_window_rounds=35,
                turbo_cartridge_pct=0.30,
                min_vault_cushion_kes=2000.0,
            )
            res = psa.simulate_p1_variant(recs, feats, spec)
            self.assertTrue(
                res["double_entry_conserved"],
                f"Conservation failed for {arch_mode}: err={res['conservation_error']}",
            )
            self.assertLess(res["conservation_error"], 1e-6)

        # MODE_C_HOUSE_MONEY must NEVER fire Turbo when p1_vault stays below min_vault_cushion_kes
        hm_recs = [psa.RoundRecord(crash=1.2, timestamp=t0 + i * 10.0, total_bets=500 - (i % 5)) for i in range(60)]
        hm_feats = [
            {
                "seg_ready": True,
                "gap_reset": False,
                "cold_streak": 4,
                "vol_valid": True,
                "vol_contracting": True,
                "spike_plateau": False,
                "S1_RAW_EMA20_X2_RSI_VOL": True,
            }
            for _ in range(len(hm_recs))
        ]
        hm_spec = psa.P1SweetspotSpec(
            name="hm_gated",
            arch_mode="MODE_C_HOUSE_MONEY",
            signal_name="S1_RAW_EMA20_X2_RSI_VOL",
            initial_p1_bankroll=80000.0,
            core_t=10,
            turbo_t=2,
            turbo_m=6,
            turbo_t_cap=6,
            min_vault_cushion_kes=500.0,
        )
        hm_res = psa.simulate_p1_variant(hm_recs, hm_feats, hm_spec)
        self.assertEqual(hm_res["turbo_entries"], 0)
        self.assertTrue(hm_res["double_entry_conserved"])

    def test_end_to_end_phase1_audit_and_markdown_export(self) -> None:
        import p1_sweetspot_audit as psa

        recs = psa._generate_synthetic_stress_records(n=1200, seed=77)
        rep = psa.run_phase1_sweetspot_audit(
            recs,
            initial_p1_bankroll=80000.0,
            n_folds=3,
            n_bootstrap_paths=60,
        )
        self.assertEqual(rep["total_rounds"], 1200)
        self.assertIn("pillar_a_signal_physics", rep)
        self.assertIn("baseline", rep)
        self.assertIn(rep["phase2_go_decision"], ("GO", "NO_GO_KEEP_BASELINE"))
        self.assertEqual(rep["baseline"]["unit_scale_ratio"], 1.0)
        self.assertTrue(rep["baseline"]["double_entry_conserved"])

        sigs = rep["pillar_a_signal_physics"]["signals"]
        for s_name in psa.SIGNAL_FAMILIES:
            self.assertIn(s_name, sigs)
            st = sigs[s_name]
            self.assertGreaterEqual(st["bh_fdr_q"], 0.0)
            self.assertLessEqual(st["bh_fdr_q"], 1.0)
            lo, hi = st["wilson_ci95"]
            self.assertLessEqual(lo, hi)

        for v in rep["all_variants"].values():
            self.assertTrue(v["double_entry_conserved"])
            self.assertEqual(v["wf_folds_total"], 3)

        md = psa.format_markdown_report(rep)
        self.assertIn("# Phase-1 Panel 1 Sweetspot Quantitative Audit", md)
        self.assertIn("P1_BASELINE_T5_M10", md)


class TestP1YieldOptimizer(unittest.TestCase):
    def test_unit_schedule_recovery_and_target_physics(self) -> None:
        import p1_sweetspot_audit as psa
        import p1_yield_optimizer as pyo

        self.assertEqual(pyo.compute_unit_schedule(2.0, 5), (1.0, 2.0, 4.0, 8.0, 16.0))
        for tgt in (1.65, 1.80, 2.25, 2.50):
            sched = pyo.compute_unit_schedule(tgt, 6)
            self.assertEqual(len(sched), 6)
            spent = 0.0
            for s in sched:
                spent += s
                self.assertGreaterEqual(s * tgt - spent, 1.0 - 1e-4)

        recs = psa._generate_synthetic_stress_records(n=600, seed=31)
        phys = pyo.audit_archive_target_and_streak_physics(recs)
        self.assertIn("2.00x", phys["cashout_targets"])
        self.assertIn("cold_0", phys["cold_streak_continuation"])
        for row in phys["cold_streak_continuation"].values():
            self.assertGreaterEqual(row["bh_fdr_q"], 0.0)
            self.assertLessEqual(row["bh_fdr_q"], 1.0)

    def test_all_yield_families_conservation_and_end_to_end(self) -> None:
        import p1_sweetspot_audit as psa
        import p1_yield_optimizer as pyo

        recs = psa._generate_synthetic_stress_records(n=1200, seed=88)
        rep = pyo.run_p1_yield_optimizer_audit(
            recs,
            initial_p1_bankroll=20000.0,
            n_folds=3,
            n_bootstrap_paths=60,
        )
        self.assertEqual(rep["total_rounds"], 1200)
        self.assertIn("DUAL_SPLIT_50_50_T5_T7", rep["all_variants"])
        self.assertIn("VAULT_50_EQ100_SZ_T6_M9_C5", rep["all_variants"])
        self.assertIn("TGT_180_T5_M10_C5", rep["all_variants"])
        self.assertIn("SHIELD_ADAPTIVE_T_DD", rep["all_variants"])
        self.assertIn("SYN_T6M9C5_EQ50_TGT195_CD10", rep["all_variants"])
        self.assertIn("SYN_T6M9C5_EQ75_TGT195_CD10", rep["all_variants"])
        self.assertIn("SYN_T6M9C5_EQ50_TGT190_CD10", rep["all_variants"])

        for v in rep["all_variants"].values():
            self.assertTrue(
                v["double_entry_conserved"],
                f"Conservation failed for {v['name']}: err={v['conservation_error']}",
            )
            self.assertEqual(v["wf_folds_total"], 3)
            if v["phase2_promote_gate"]:
                self.assertGreater(v["total_net_pnl"], 0.0)

        md = pyo.format_yield_markdown_report(rep)
        self.assertIn("# Phase-1 Panel 1 Yield & Risk Optimizer Audit", md)
        self.assertIn("P1_BASELINE_T5_M10_C6", md)
        self.assertIn("## Pillar 4: Synergy & Neighbor Sensitivity Ablation", md)
        self.assertIn("SYN_T6M9C5_EQ50_TGT195_CD10", md)


class TestPhase2PromotionAndAnalyzeData(unittest.TestCase):
    def test_promoted_p1_195x_schedule_cooldown_eq75_and_analyze_data_reports(self) -> None:
        import analyze_data
        import dual_panel_sniper as dps
        import tempfile

        sched = dps.compute_p1_unit_schedule(1.95, 5)
        self.assertEqual(len(sched), 5)
        spent = 0.0
        for s in sched:
            spent += s
            self.assertGreaterEqual(s * 1.95 - spent, 1.0 - 1e-4)

        # Verify cooldown=10 blocks re-entry for 10 full rounds after a 5-step stop
        cfg = dps.DualPanelSniperConfig(
            initial_bankroll=20000.0,
            p1_allocation_pct=1.0,
            p2_allocation_pct=0.0,
            m_base=9,
            p1_base_t=6,
            p1_t_cap=5,
            p1_target_mult=1.95,
            p1_vault_share=0.50,
            p1_vault_equity_weight=0.75,
            p1_post_stop_cooldown=10,
            max_24h_drawdown_pct=0.95,
        )
        eng = dps.DualPanelExecutionEngine(cfg=cfg, enable_p1=True, enable_p2=False)
        t0 = 1765600000.0
        # 6 cold rounds -> enters at idx 6, loses 5 steps (idx 6..10) -> stop!
        for i in range(11):
            dec, _ = eng.step_round(1.20, ts_epoch=t0 + i * 10.0)
            if i < 6:
                self.assertEqual(dec["p1_stake"], 0.0)
            else:
                self.assertGreater(dec["p1_stake"], 0.0)
                self.assertAlmostEqual(dec["p1_target"], 1.95)
        self.assertEqual(eng.p1_ceiling_stops, 1)
        # Next 10 rounds remain cold (1.20), must all stay blocked by cooldown=10
        for j in range(10):
            dec_cd, _ = eng.step_round(1.20, ts_epoch=t0 + (11 + j) * 10.0)
            self.assertEqual(dec_cd["p1_stake"], 0.0, f"Cooldown failed on round +{j + 1}")
        # 11th round after stop (cooldown expired, cold_streak >= 6) enters and wins at 2.10x!
        dec_re, _ = eng.step_round(2.10, ts_epoch=t0 + 220.0)
        self.assertGreater(dec_re["p1_stake"], 0.0)
        self.assertEqual(eng.p1_cycles_won, 1)
        self.assertGreater(eng.p1_vault_kes, 0.0)
        self.assertGreater(eng.p1_turnover, 0.0)
        ok, err = eng.verify_conservation()
        self.assertTrue(ok, f"Conservation error: {err}")

        # Verify analyze_data full backtest & .md/.html/.json outputs
        recs = analyze_data._generate_synthetic_live_stream(n=1500, seed=42)
        rep = analyze_data.run_profitability_backtest(
            records=recs,
            base_cfg=dps.DualPanelSniperConfig.from_file(str(HERE / "config.json")),
            n_folds=3,
            n_bootstrap_paths=60,
            block_len=40,
        )
        rep["source_label"] = "SYNTHETIC_UNIT_TEST"
        self.assertEqual(rep["promoted_profile"], "SYN_T6M9C5_EQ75_TGT195_CD10")
        for arm_id, arm in rep["arms"].items():
            fa = arm["full_archive"]
            self.assertTrue(fa["double_entry_conserved"], f"Conservation failed in {arm_id}")
            self.assertIn("profitability_margin_pct", fa)
            self.assertIn("total_turnover", fa)
            self.assertIn("edge_over_house_pct", fa)
            self.assertEqual(arm["walkforward"]["folds_evaluated"], 3)

        md_txt = analyze_data.format_markdown_report(rep)
        html_txt = analyze_data.format_html_report(rep)
        self.assertIn("# Live System Backtest & Profitability Margin Report", md_txt)
        self.assertIn("Profitability Margin (Net / Turnover)", md_txt)
        self.assertIn("<title>Live System Profitability Margin Report", html_txt)
        with tempfile.TemporaryDirectory() as td:
            p_md = Path(td) / "report.md"
            p_html = Path(td) / "report.html"
            p_md.write_text(md_txt, encoding="utf-8")
            p_html.write_text(html_txt, encoding="utf-8")
            self.assertTrue(p_md.is_file() and p_html.is_file())


class TestNetworkGuardianAndDesktopLauncher(unittest.TestCase):
    def test_network_guardian_hysteresis_and_execution_gating(self) -> None:
        import network_guardian as ng

        with tempfile.TemporaryDirectory() as td:
            status_path = os.path.join(td, "network_status.json")
            thr = ng.NetworkSensorThresholds(
                trip_ticks=2,
                recovery_clean_sec=10.0,
                recovery_clean_rounds=2,
            )
            guard = ng.NetworkGuardian(
                target_host="example.com:443",
                status_path=status_path,
                thresholds=thr,
                enable_active_network_probe=False,
            )

            # 1. Clean samples keep NET_GREEN and allow live bets
            t0 = 1000.0
            s0 = guard.inject_probe_sample(rtt_ms=55.0, ok=True, wifi_signal_pct=88.0, now_ts=t0)
            self.assertEqual(s0.posture, ng.NET_GREEN)
            self.assertTrue(s0.live_bets_allowed)

            # 2. Moderate RTT/jitter + weak Wi-Fi (40%) trips NET_CAUTIOUS on 2nd tick
            guard.inject_probe_sample(rtt_ms=145.0, ok=True, wifi_signal_pct=40.0, now_ts=t0 + 1.0)
            s2 = guard.inject_probe_sample(rtt_ms=160.0, ok=True, wifi_signal_pct=38.0, now_ts=t0 + 2.0)
            self.assertEqual(s2.posture, ng.NET_CAUTIOUS)
            self.assertFalse(s2.live_bets_allowed)
            self.assertTrue(s2.shadow_only)

            gate_new = guard.evaluate_execution_gate(is_mid_sequence=False, bet_confirmed_in_flight=False)
            self.assertFalse(gate_new["allow_live_bet"])
            self.assertEqual(gate_new["mode"], "HOLD_NEW_ENTRY_NET_CAUTIOUS")

            gate_inflight = guard.evaluate_execution_gate(is_mid_sequence=True, bet_confirmed_in_flight=True)
            self.assertEqual(gate_inflight["mode"], "IN_FLIGHT_AUTOCASHOUT_WAIT_RECONCILE")

            # 3. Clean recovery requires BOTH 10s clean AND 2 observed clean rounds
            s_early = guard.inject_probe_sample(rtt_ms=42.0, ok=True, wifi_signal_pct=92.0, now_ts=t0 + 5.0)
            self.assertEqual(s_early.posture, ng.NET_CAUTIOUS)

            for i in range(20):
                guard.inject_probe_sample(rtt_ms=40.0, ok=True, wifi_signal_pct=92.0, now_ts=t0 + 6.0 + i)
            guard.notify_round_observed_clean()
            guard.notify_round_observed_clean()
            s_recovered = guard.inject_probe_sample(rtt_ms=40.0, ok=True, wifi_signal_pct=92.0, now_ts=t0 + 36.0)
            self.assertEqual(s_recovered.posture, ng.NET_GREEN)
            self.assertTrue(s_recovered.live_bets_allowed)

            # 4. Adapter offline immediately triggers NET_LOCKOUT
            s_lock = guard.inject_probe_sample(rtt_ms=40.0, ok=False, os_link_up=False, now_ts=t0 + 17.0)
            self.assertEqual(s_lock.posture, ng.NET_LOCKOUT)
            self.assertFalse(s_lock.live_bets_allowed)
            self.assertTrue(os.path.isfile(status_path))

    def test_cockpit_auth_vault_and_cookie_safe_cache_prune(self) -> None:
        import cockpit_launcher as cl

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault = cl.CockpitAuthVault(root / "vault")
            self.assertFalse(vault.is_initialized())
            vault.initialize_first_run("FalconPilot", "9482", "MASTER-XYZ-99")
            self.assertTrue(vault.is_initialized())
            self.assertTrue(vault.verify_operator("FalconPilot", "9482"))
            self.assertFalse(vault.verify_operator("FalconPilot", "0000"))
            self.assertTrue(vault.verify_admin_master_key("MASTER-XYZ-99"))
            self.assertFalse(vault.verify_admin_master_key("WRONG"))

            # Cache prune deletes Cache/ but preserves Default/Cookies
            prof = root / "browser_profile"
            (prof / "Default" / "Cache").mkdir(parents=True)
            cache_file = prof / "Default" / "Cache" / "data_0"
            cache_file.write_bytes(b"x" * 2048)
            cookies_file = prof / "Default" / "Cookies"
            cookies_file.write_bytes(b"SESSION_COOKIE_DATA")

            reclaimed = cl.prune_browser_cache_keep_cookies(prof)
            self.assertGreaterEqual(reclaimed, 2048)
            self.assertFalse((prof / "Default" / "Cache").exists())
            self.assertTrue(cookies_file.is_file())


if __name__ == "__main__":
    print(f"Python Verification Environment: numpy/pandas={'REAL' if HAS_REAL_NUMPY_PANDAS else 'SHIMMED_IO_ONLY'}")
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=2)
    res = runner.run(suite)
    sys.exit(0 if res.wasSuccessful() else 1)
