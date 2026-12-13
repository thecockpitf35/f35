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


if __name__ == "__main__":
    print(f"Python Verification Environment: numpy/pandas={'REAL' if HAS_REAL_NUMPY_PANDAS else 'SHIMMED_IO_ONLY'}")
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=2)
    res = runner.run(suite)
    sys.exit(0 if res.wasSuccessful() else 1)
