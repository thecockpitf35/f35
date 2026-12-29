#!/usr/bin/env python3
"""
test_dashboard_reliability.py — Pure-stdlib offline verification suite for
DASH-001..006 (chartpro995.py, dashboard_server.py, round_data_store.py).

Runs offline without Flask, Dash, Plotly, pandas, NumPy, or pytest.
Executes exact production helper definitions extracted via AST/module load and
verifies fail-fast dependency gating via subprocess.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent


def _load_chartpro_primitives() -> Dict[str, Any]:
    """Load DASH-001/002/003 pure-stdlib helpers directly from chartpro995.py AST."""
    src = (REPO_ROOT / "chartpro995.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="chartpro995.py")
    wanted_classes = {"_FeedHealthTracker", "_CallbackTelemetry", "_CoalescingScheduler"}
    wanted_funcs = {"_clamp_period", "_clamp_points_limit"}
    wanted_assigns = {
        "MAX_ROWS_IN_MEMORY",
        "MAX_LOADED_ROWS_CAP",
        "MAX_RENDER_POINTS",
        "MAX_INDICATOR_PERIOD",
        "MAX_CHART_PAYLOAD_BYTES_EST",
    }
    ns: Dict[str, Any] = {
        "Any": Any,
        "Dict": Dict,
        "Optional": Optional,
        "Tuple": Tuple,
        "threading": threading,
        "time": time,
        "MAX_ROWS_IN_MEMORY": 50000,
    }
    selected = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name in wanted_classes:
            selected.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in wanted_funcs:
            selected.append(node)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id in wanted_assigns:
                    selected.append(node)
                    break
    mod = ast.Module(body=selected, type_ignores=[])
    ast.fix_missing_locations(mod)
    exec(compile(mod, "chartpro995.py", "exec"), ns)
    return ns


class _FakeRequest:
    def __init__(self, path: str = "/", headers: Optional[Dict[str, str]] = None, args: Optional[Dict[str, str]] = None):
        self.path = path
        self.headers = headers or {}
        self.args = args or {}
        self.method = "GET"


class _FakeResponse:
    def __init__(self, body: Any, status: int = 200, mimetype: str = "text/plain", headers: Optional[Dict[str, str]] = None):
        self.body = body
        self.status = status
        self.mimetype = mimetype
        self.headers = dict(headers or {})


class _FakeFlaskApp:
    def __init__(self, *args, **kwargs):
        self.routes: Dict[str, Any] = {}
        self.after_request_fns: List[Any] = []

    def route(self, rule: str, **kwargs):
        def deco(fn):
            self.routes[rule] = fn
            return fn
        return deco

    def get(self, rule: str, **kwargs):
        return self.route(rule, **kwargs)

    def post(self, rule: str, **kwargs):
        return self.route(rule, **kwargs)

    def after_request(self, fn):
        self.after_request_fns.append(fn)
        return fn

    def before_request(self, fn):
        return fn


def _import_dashboard_server_stubbed():
    """Import dashboard_server with minimal in-memory Flask/auth stubs for offline tests."""
    saved = {k: sys.modules.get(k) for k in ("flask", "security_manager", "runtime_paths", "dashboard_server")}

    flask_mod = types.ModuleType("flask")
    fake_req = _FakeRequest()
    flask_mod.Flask = _FakeFlaskApp
    flask_mod.Response = _FakeResponse
    flask_mod.request = fake_req
    flask_mod.jsonify = lambda obj: _FakeResponse(obj, 200, "application/json")
    flask_mod.send_from_directory = lambda d, f: _FakeResponse(f"{d}/{f}", 200, "text/html")
    flask_mod.stream_with_context = lambda gen: gen

    sec_mod = types.ModuleType("security_manager")
    sec_mod.ROLE_PERMISSIONS = {"ceo": {"read", "write"}}
    sec_mod.allowed_roles = lambda *roles: (lambda fn: fn)
    sec_mod.audit_event = lambda *a, **kw: None
    sec_mod.audit_records = lambda *a, **kw: []
    sec_mod.current_user = lambda: {"username": "tester", "role": "ceo"}
    sec_mod.deactivate_user = lambda *a, **kw: None
    sec_mod.install_auth = lambda app, **kw: None
    sec_mod.list_users = lambda *a, **kw: []
    sec_mod.loopback_host = lambda *a, **kw: "127.0.0.1"
    sec_mod.provision_user = lambda *a, **kw: None
    sec_mod.user_count = lambda: 1

    rp_mod = types.ModuleType("runtime_paths")
    rp_mod.PROJECT_ROOT = REPO_ROOT
    rp_mod.config_path = lambda *a, **kw: REPO_ROOT / "config_enhanced.yaml"
    rp_mod.rounds_path = lambda *a, **kw: REPO_ROOT / "data" / "all_rounds.jsonl"
    rp_mod.status_path = lambda *a, **kw: REPO_ROOT / "data" / "betting_status.json"

    sys.modules["flask"] = flask_mod
    sys.modules["security_manager"] = sec_mod
    sys.modules["runtime_paths"] = rp_mod
    sys.modules.pop("dashboard_server", None)

    ds = importlib.import_module("dashboard_server")
    return ds, flask_mod, saved


def _restore_modules(saved: Dict[str, Any]) -> None:
    for name, mod in saved.items():
        if mod is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = mod


class TestDashboardReliability(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cp = _load_chartpro_primitives()

    # ── DASH-001: Explicit Stale & Error Tracking ───────────────────────────
    def test_dash001_feed_health_failure_stale_and_recovery(self):
        tracker = self.cp["_FeedHealthTracker"](stale_after_sec=45.0)
        snap0 = tracker.snapshot()
        self.assertTrue(snap0["stale"])
        self.assertEqual(snap0["stale_reason"], "not_yet_refreshed")

        tracker.record_success(rows=250, feed_version=3, feed_age_sec=1.2, engine_state="ONLINE")
        snap1 = tracker.snapshot()
        self.assertFalse(snap1["stale"])
        self.assertEqual(snap1["last_good_rows"], 250)
        self.assertEqual(snap1["consecutive_failures"], 0)

        tracker.record_failure(RuntimeError("disk read failed"), last_good_rows=250)
        snap2 = tracker.snapshot()
        self.assertTrue(snap2["stale"])
        self.assertEqual(snap2["stale_reason"], "refresh_exception")
        self.assertTrue(snap2["using_last_good"])
        self.assertEqual(snap2["consecutive_failures"], 1)
        self.assertEqual(snap2["total_failures"], 1)
        self.assertIn("disk read failed", snap2["last_error"])

        # Age exceedance marks stale explicitly even without exception
        tracker.record_success(rows=250, feed_version=4, feed_age_sec=120.0, engine_state="STALE")
        snap3 = tracker.snapshot()
        self.assertTrue(snap3["stale"])
        self.assertEqual(snap3["consecutive_failures"], 0)
        self.assertIn("feed_age_exceeded", snap3["stale_reason"])

        # Clean recovery clears stale flag and last error
        tracker.record_success(rows=255, feed_version=5, feed_age_sec=0.5, engine_state="ONLINE")
        snap4 = tracker.snapshot()
        self.assertFalse(snap4["stale"])
        self.assertEqual(snap4["stale_reason"], "")
        self.assertEqual(snap4["last_error"], "")

    # ── DASH-002: Bounded Work & Callback Telemetry ─────────────────────────
    def test_dash002_bounds_and_callback_telemetry(self):
        clamp_period = self.cp["_clamp_period"]
        clamp_points = self.cp["_clamp_points_limit"]
        self.assertEqual(clamp_period(999999, 20), self.cp["MAX_INDICATOR_PERIOD"])
        self.assertEqual(clamp_period(-5, 20), 2)
        self.assertEqual(clamp_period("bad", 14), 14)
        self.assertEqual(clamp_points(-1), self.cp["MAX_LOADED_ROWS_CAP"])
        self.assertEqual(clamp_points(99999999), self.cp["MAX_LOADED_ROWS_CAP"])
        self.assertEqual(clamp_points(5), 50)
        self.assertEqual(self.cp["MAX_RENDER_POINTS"], 1800)

        tel = self.cp["_CallbackTelemetry"]()
        tel.record("update_chart", duration_ms=12.4, input_rows=5000, rendered_points=1800,
                   feed_version=7, payload_est_bytes=288000, stale=False)
        tel.record("update_chart", duration_ms=44.8, input_rows=5000, rendered_points=0,
                   feed_version=8, stale=True, exc=ValueError("bad series"))
        snap = tel.snapshot()["update_chart"]
        self.assertEqual(snap["calls"], 2)
        self.assertEqual(snap["exceptions"], 1)
        self.assertAlmostEqual(snap["max_duration_ms"], 44.8, places=2)
        self.assertTrue(snap["last_stale"])
        self.assertIn("bad series", snap["last_error"])

    # ── DASH-003: Coalescing Refresh Scheduler ──────────────────────────────
    def test_dash003_coalescing_scheduler_runs_single_followup_at_latest_version(self):
        sched = self.cp["_CoalescingScheduler"]("chart")
        started = threading.Event()
        release = threading.Event()
        seen_versions: List[int] = []
        seen_lock = threading.Lock()

        def worker(ver: int):
            with seen_lock:
                seen_versions.append(ver)
            if len(seen_versions) == 1:
                started.set()
                release.wait(timeout=3.0)
            return f"rendered_v{ver}"

        out_primary: Dict[str, Any] = {}
        t_primary = threading.Thread(
            target=lambda: out_primary.setdefault("res", sched.run_coalesced(1, worker, "NO_UPDATE"))
        )
        t_primary.start()
        self.assertTrue(started.wait(timeout=2.0))

        # Flood 15 concurrent ticks while v1 is in flight (versions 2..16)
        peer_results: List[Any] = []
        peers = []
        for v in range(2, 17):
            def _call(vv=v):
                peer_results.append(sched.run_coalesced(vv, worker, "NO_UPDATE"))
            th = threading.Thread(target=_call)
            peers.append(th)
            th.start()
        for th in peers:
            th.join(timeout=2.0)

        release.set()
        t_primary.join(timeout=2.0)

        self.assertEqual(seen_versions, [1, 16])
        self.assertEqual(out_primary["res"], "rendered_v16")
        self.assertTrue(all(r == "NO_UPDATE" for r in peer_results))
        snap = sched.snapshot()
        self.assertEqual(snap["coalesced_count"], 15)
        self.assertEqual(snap["followup_runs"], 1)
        self.assertEqual(snap["completed_runs"], 2)
        self.assertFalse(snap["in_flight"])
        self.assertFalse(snap["pending"])

        # Exception leaves scheduler unlocked and usable
        def boom(_v):
            raise RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            sched.run_coalesced(17, boom, "NO_UPDATE")
        self.assertFalse(sched.snapshot()["in_flight"])
        self.assertEqual(sched.run_coalesced(18, lambda v: f"ok_{v}", "NO_UPDATE"), "ok_18")

    # ── DASH-005: Single-Flight State Cache & Stampede Protection ───────────
    def test_dash005_single_flight_no_stampede_and_timeout_stale(self):
        ds, _, saved = _import_dashboard_server_stubbed()
        try:
            # Reset cache globals cleanly
            with ds._STATE_CACHE_COND:
                ds._STATE_CACHE_SIG = None
                ds._STATE_CACHE_AT = 0.0
                ds._STATE_CACHE_BASE = None
                ds._STATE_BUILDING = False
                for k in ("builds", "cache_hits", "single_flight_waits", "single_flight_timeouts", "errors"):
                    ds._STATE_BUILD_METRICS[k] = 0
                ds._STATE_BUILD_METRICS["last_successful_build_ts"] = None
                ds._STATE_BUILD_METRICS["last_error"] = ""

            build_calls = 0
            build_lock = threading.Lock()
            entered = threading.Event()
            release = threading.Event()

            orig_uncached = ds._build_state_uncached

            def slow_build(sp, sigp):
                nonlocal build_calls
                with build_lock:
                    build_calls += 1
                entered.set()
                release.wait(timeout=3.0)
                return {"ok": True, "data_source": "live", "signal": {}, "account": {}, "game": {}}

            ds._build_state_uncached = slow_build
            ds._STATE_BUILD_WAIT_TIMEOUT_SEC = 1.5
            results: List[Dict[str, Any]] = []
            res_lock = threading.Lock()

            def call():
                r = ds.build_state()
                with res_lock:
                    results.append(r)

            threads = [threading.Thread(target=call) for _ in range(10)]
            threads[0].start()
            self.assertTrue(entered.wait(timeout=2.0))
            for th in threads[1:]:
                th.start()
            time.sleep(0.05)
            release.set()
            for th in threads:
                th.join(timeout=3.0)

            self.assertEqual(build_calls, 1)
            self.assertEqual(len(results), 10)
            metrics = ds.get_state_cache_metrics()
            self.assertEqual(metrics["builds"], 1)
            self.assertGreaterEqual(metrics["single_flight_waits"], 1)
            self.assertIsNotNone(metrics["last_successful_build_ts"])
            self.assertGreaterEqual(metrics["last_build_duration_ms"], 0.0)

            # Timeout test: seed stale cache, expire TTL, hold slow build past peer wait timeout
            with ds._STATE_CACHE_COND:
                ds._STATE_CACHE_AT = 0.0
            ds._STATE_BUILD_WAIT_TIMEOUT_SEC = 0.08
            entered.clear()
            release.clear()

            t_slow = threading.Thread(target=ds.build_state)
            t_slow.start()
            self.assertTrue(entered.wait(timeout=2.0))
            peer = ds.build_state()
            self.assertTrue(peer["cache_stale"])
            self.assertTrue(peer["build_in_progress"])
            self.assertEqual(peer["stale_reason"], "single_flight_wait_timeout")
            release.set()
            t_slow.join(timeout=3.0)

            ds._build_state_uncached = orig_uncached
        finally:
            _restore_modules(saved)

    # ── DASH-004: SSE Monotonic IDs, Headers, Reconnect Resync, Diagnostic / ─
    def test_dash004_sse_headers_ids_resync_cleanup_and_diagnostic_root(self):
        ds, flask_mod, saved = _import_dashboard_server_stubbed()
        try:
            app = ds.create_app()

            # Diagnostic root page when dist/ is absent
            root_res = app.routes["/"]()
            self.assertIsInstance(root_res, tuple)
            body, status_code, headers = root_res
            self.assertEqual(status_code, 503)
            self.assertNotIn("http-equiv=\"refresh\"", body.lower())
            self.assertIn("dist/", body.lower())
            self.assertIn("text/html", headers.get("Content-Type", ""))

            # after_request preserves SSE no-buffering headers on /api/events
            flask_mod.request.path = "/api/events"
            flask_mod.request.headers = {"Last-Event-ID": "0"}
            resp = app.routes["/api/events"]()
            for fn in app.after_request_fns:
                resp = fn(resp)
            self.assertEqual(resp.headers.get("Cache-Control"), "no-cache, no-transform")
            self.assertEqual(resp.headers.get("X-Accel-Buffering"), "no")
            self.assertEqual(resp.headers.get("Connection"), "keep-alive")

            # Consume two frames (initial resync + verify cleanup on close)
            orig_rec = ds.recommended_poll_interval
            ds.recommended_poll_interval = lambda *a, **kw: 0.01
            gen = resp.body
            chunk1 = next(gen)
            self.assertIn("id: ", chunk1)
            self.assertNotIn("event: state", chunk1)
            self.assertIn("data: ", chunk1)
            data_line = [ln for ln in chunk1.splitlines() if ln.startswith("data: ")][0]
            payload1 = json.loads(data_line[len("data: "):])
            seq1 = int(payload1["sse_seq"])
            self.assertTrue(payload1["sse_resync"])
            self.assertEqual(ds.get_sse_metrics()["active_clients"], 1)

            # Force disconnect via gen.close() -> active_clients must drop to 0
            gen.close()
            self.assertEqual(ds.get_sse_metrics()["active_clients"], 0)
            self.assertGreaterEqual(ds.get_sse_metrics()["total_disconnects"], 1)

            # Reconnect with Last-Event-ID behind current seq -> immediate resync with monotonic seq2 > seq1
            flask_mod.request.headers = {"Last-Event-ID": str(max(0, seq1 - 1))}
            resp2 = app.routes["/api/events"]()
            gen2 = resp2.body
            chunk2 = next(gen2)
            data_line2 = [ln for ln in chunk2.splitlines() if ln.startswith("data: ")][0]
            payload2 = json.loads(data_line2[len("data: "):])
            self.assertGreater(int(payload2["sse_seq"]), seq1)
            self.assertTrue(payload2["sse_resync"])
            gen2.close()
            self.assertEqual(ds.get_sse_metrics()["active_clients"], 0)
            ds.recommended_poll_interval = orig_rec

            # /healthz exposes state_cache, sse, and dist_compiled
            hz = app.routes["/healthz"]().body
            self.assertIn("state_cache", hz)
            self.assertIn("sse", hz)
            self.assertFalse(hz["dist_compiled"])
        finally:
            _restore_modules(saved)

    # ── DASH-006: Fail-Fast Dependency Gate ─────────────────────────────────
    def test_dash006_startup_fails_fast_without_deps_and_flags_smoke_override(self):
        src = (REPO_ROOT / "chartpro995.py").read_text(encoding="utf-8")
        self.assertIn("_ALLOW_DUMMY_IMPORTS", src)
        self.assertIn("CHARTPRO_ALLOW_DUMMY_IMPORTS", src)
        self.assertIn("using_dummy_stubs", src)
        self.assertIn("pip install -r requirements.txt", src)

        # Extract and run the exact DASH-006 dependency check block in a clean subprocess
        start_marker = "# ── Fail-fast rendering dependency check (DASH-006)"
        end_marker = "# Streak Transition (Markov-based)"
        i0 = src.index(start_marker)
        i1 = src.index(end_marker)
        snippet = (
            "import os, sys\n"
            "from typing import Any, Dict, List\n"
            "class _BlockRenderDeps:\n"
            "    _blocked = {'pandas', 'numpy', 'dash', 'plotly'}\n"
            "    def find_spec(self, fullname, path, target=None):\n"
            "        if fullname.split('.')[0] in self._blocked:\n"
            "            raise ImportError(f'blocked {fullname} for DASH-006 test')\n"
            "        return None\n"
            "sys.meta_path.insert(0, _BlockRenderDeps())\n"
            + src[i0:i1]
            + "\nprint('SMOKE_OK', get_render_stack_status()['using_dummy_stubs'])\n"
        )

        # Normal mode (no --smoke, no env flag) must fail fast naming missing deps
        env_normal = dict(os.environ)
        env_normal.pop("CHARTPRO_ALLOW_DUMMY_IMPORTS", None)
        proc_fail = subprocess.run(
            [sys.executable, "-c", snippet],
            capture_output=True,
            text=True,
            env=env_normal,
            timeout=15,
        )
        self.assertNotEqual(proc_fail.returncode, 0)
        self.assertIn("DASH-006", proc_fail.stderr)
        self.assertIn("pandas>=2.1.0", proc_fail.stderr)
        self.assertIn("dash>=2.14.0", proc_fail.stderr)

        # Explicit smoke override allows stubs AND flags using_dummy_stubs=True
        env_smoke = dict(os.environ)
        env_smoke["CHARTPRO_ALLOW_DUMMY_IMPORTS"] = "1"
        proc_ok = subprocess.run(
            [sys.executable, "-c", snippet],
            capture_output=True,
            text=True,
            env=env_smoke,
            timeout=15,
        )
        self.assertEqual(proc_ok.returncode, 0, msg=proc_ok.stderr)
        self.assertIn("SMOKE_OK True", proc_ok.stdout)

    # ── File / Feed Fault Injection (RoundDataStore) ────────────────────────
    def test_round_data_store_fault_injection(self):
        from round_data_store import RoundDataStore

        store = RoundDataStore(max_tail=50, chunk_bytes=65536)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "rounds.jsonl")

            # Missing file
            s_missing = store.snapshot(p, limit=10)
            self.assertEqual(s_missing["rounds"], [])
            self.assertIsNotNone(s_missing["error"])

            # Valid rows + malformed row + truncated trailing line (no newline)
            with open(p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"round_number": 1, "crash_multiplier": 1.5}) + "\n")
                f.write("{corrupt json line\n")
                f.write(json.dumps({"round_number": 2, "crash_multiplier": 3.2}) + "\n")
                f.write('{"round_number": 3, "crash_mul')

            s1 = store.snapshot(p, limit=10)
            deadline = time.monotonic() + 1.0
            while s1["counting"] and time.monotonic() < deadline:
                time.sleep(0.01)
                s1 = store.snapshot(p, limit=10)
            self.assertEqual([r["round_number"] for r in s1["rounds"]], [1, 2])
            self.assertGreaterEqual(s1["malformed"], 1)
            self.assertIsNone(s1["error"])

            # Finish truncated write -> row 3 appears cleanly without loss
            with open(p, "a", encoding="utf-8") as f:
                f.write('tiplier": 4.4}\n')

            s2 = store.snapshot(p, limit=10)
            self.assertEqual([r["round_number"] for r in s2["rounds"]], [1, 2, 3])

            # Rotation/truncation resets cleanly and picks up new generation
            with open(p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"round_number": 100, "crash_multiplier": 2.0}) + "\n")

            s3 = store.snapshot(p, limit=10)
            self.assertEqual([r["round_number"] for r in s3["rounds"]], [100])


if __name__ == "__main__":
    unittest.main(verbosity=2)
