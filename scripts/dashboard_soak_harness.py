#!/usr/bin/env python3
"""
scripts/dashboard_soak_harness.py — Repeatable local/Windows soak & SLO harness.

Usage:
  # Quick offline baseline (container / CI):
  python scripts/dashboard_soak_harness.py --duration-sec 3 --clients 4 --inject-faults --output reports/soak_baseline.json

  # Full 24h / 72h Windows release soak (run against live dashboard_server.py):
  python scripts/dashboard_soak_harness.py --url http://127.0.0.1:5000 --duration-sec 86400 --clients 6 --output reports/soak_24h.json
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import tracemalloc
import types
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _pct(vals: List[float], p: float) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 3)


def _run_live_soak(args: argparse.Namespace) -> Dict[str, Any]:
    """HTTP/SSE soak mode for live Windows dashboard_server.py instances."""
    base_url = args.url.rstrip("/")
    state_latencies: List[float] = []
    errors: List[str] = []
    sse_events = 0
    sse_lock = threading.Lock()
    stop_ev = threading.Event()

    def sse_worker(cid: int):
        nonlocal sse_events
        req = urllib.request.Request(f"{base_url}/api/events", headers={"Accept": "text/event-stream"})
        while not stop_ev.is_set():
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    for raw in resp:
                        if stop_ev.is_set():
                            break
                        if raw.startswith(b"data:"):
                            with sse_lock:
                                sse_events += 1
            except Exception as exc:
                with sse_lock:
                    if len(errors) < 50:
                        errors.append(f"sse[{cid}]: {type(exc).__name__}: {exc}")
                time.sleep(0.5)

    threads = [threading.Thread(target=sse_worker, args=(i,), daemon=True) for i in range(args.clients)]
    for th in threads:
        th.start()

    t_start = time.monotonic()
    while (time.monotonic() - t_start) < args.duration_sec:
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(f"{base_url}/api/state", timeout=5) as resp:
                resp.read()
            state_latencies.append((time.monotonic() - t0) * 1000.0)
        except Exception as exc:
            with sse_lock:
                if len(errors) < 50:
                    errors.append(f"state: {type(exc).__name__}: {exc}")
        time.sleep(max(0.05, args.poll_interval_sec))

    stop_ev.set()
    for th in threads:
        th.join(timeout=2.0)

    p95 = _pct(state_latencies, 95)
    p99 = _pct(state_latencies, 99)
    return {
        "mode": "live_http",
        "target_url": base_url,
        "duration_sec": round(time.monotonic() - t_start, 2),
        "clients": args.clients,
        "state_requests": len(state_latencies),
        "sse_events_received": sse_events,
        "state_latency_ms": {"p50": _pct(state_latencies, 50), "p95": p95, "p99": p99},
        "slo_api_state_p95_under_250ms": (p95 is not None and p95 < 250.0),
        "error_count": len(errors),
        "sample_errors": errors[:10],
    }


def _run_offline_soak(args: argparse.Namespace) -> Dict[str, Any]:
    """Pure-stdlib offline soak against dashboard_server.build_state() & RoundDataStore."""
    from round_data_store import RoundDataStore

    # Install minimal Flask/auth stubs if Flask is absent
    saved = {}
    need_stubs = False
    try:
        import flask  # noqa: F401
    except ImportError:
        need_stubs = True

    if need_stubs:
        for k in ("flask", "security_manager", "runtime_paths", "dashboard_server"):
            saved[k] = sys.modules.get(k)
        flask_mod = types.ModuleType("flask")
        flask_mod.Flask = lambda *a, **kw: types.SimpleNamespace(
            route=lambda *r, **k: (lambda fn: fn),
            get=lambda *r, **k: (lambda fn: fn),
            post=lambda *r, **k: (lambda fn: fn),
            after_request=lambda fn: fn,
            before_request=lambda fn: fn,
        )
        flask_mod.Response = object
        flask_mod.request = types.SimpleNamespace(path="/", headers={}, args={})
        flask_mod.jsonify = lambda x: x
        flask_mod.send_from_directory = lambda d, f: f"{d}/{f}"
        flask_mod.stream_with_context = lambda g: g
        sec_mod = types.ModuleType("security_manager")
        sec_mod.ROLE_PERMISSIONS = {}
        sec_mod.allowed_roles = lambda *r: (lambda fn: fn)
        sec_mod.audit_event = lambda *a, **kw: None
        sec_mod.audit_records = lambda *a, **kw: []
        sec_mod.current_user = lambda: {"username": "soak", "role": "ceo"}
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

    tracemalloc.start()
    mem_start, _ = tracemalloc.get_traced_memory()
    threads_start = threading.active_count()
    state_latencies: List[float] = []
    store_latencies: List[float] = []
    faults_injected = 0
    fault_recoveries = 0
    errors = 0

    try:
        ds = importlib.import_module("dashboard_server")
        store = RoundDataStore(max_tail=500, chunk_bytes=65536)

        with tempfile.TemporaryDirectory() as td:
            rounds_path = os.path.join(td, "rounds.jsonl")
            with open(rounds_path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"round_number": 1, "crash_multiplier": 1.8}) + "\n")

            stop_ev = threading.Event()
            lat_lock = threading.Lock()
            t_start = time.monotonic()

            def client_loop():
                nonlocal errors
                while not stop_ev.is_set():
                    t0 = time.monotonic()
                    try:
                        ds.build_state()
                        ms = (time.monotonic() - t0) * 1000.0
                        with lat_lock:
                            state_latencies.append(ms)
                    except Exception:
                        with lat_lock:
                            errors += 1
                    time.sleep(0.02)

            workers = [threading.Thread(target=client_loop, daemon=True) for _ in range(max(1, args.clients))]
            for w in workers:
                w.start()

            seq = 2
            while (time.monotonic() - t_start) < args.duration_sec:
                t0 = time.monotonic()
                if args.inject_faults and seq % 10 == 0:
                    faults_injected += 1
                    with open(rounds_path, "a", encoding="utf-8") as f:
                        f.write("{malformed-json\n")
                        f.write('{"round_number": 999, "crash')
                    snap = store.snapshot(rounds_path, limit=50)
                    if snap["error"] is None:
                        fault_recoveries += 1
                    with open(rounds_path, "a", encoding="utf-8") as f:
                        f.write('_multiplier": 2.5}\n')
                elif args.inject_faults and seq % 25 == 0:
                    faults_injected += 1
                    with open(rounds_path, "w", encoding="utf-8") as f:
                        f.write(json.dumps({"round_number": seq, "crash_multiplier": 3.1}) + "\n")
                    snap = store.snapshot(rounds_path, limit=50)
                    if snap["rounds"] and snap["rounds"][-1]["round_number"] == seq:
                        fault_recoveries += 1
                else:
                    with open(rounds_path, "a", encoding="utf-8") as f:
                        f.write(json.dumps({"round_number": seq, "crash_multiplier": round(1.1 + (seq % 7) * 0.4, 2)}) + "\n")
                    store.snapshot(rounds_path, limit=50)
                store_latencies.append((time.monotonic() - t0) * 1000.0)
                seq += 1
                time.sleep(max(0.01, 1.0 / max(1.0, args.rounds_rate)))

            stop_ev.set()
            for w in workers:
                w.join(timeout=2.0)

        mem_end, mem_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        threads_end = threading.active_count()
        p95 = _pct(state_latencies, 95)
        p99 = _pct(state_latencies, 99)
        cache_metrics = ds.get_state_cache_metrics()

        return {
            "mode": "offline_stdlib_baseline",
            "soak_classification": "short_offline_baseline" if args.duration_sec < 3600 else "extended_offline",
            "duration_sec": round(time.monotonic() - t_start, 2),
            "clients": args.clients,
            "state_requests": len(state_latencies),
            "store_ops": len(store_latencies),
            "state_latency_ms": {"p50": _pct(state_latencies, 50), "p95": p95, "p99": p99},
            "store_latency_ms": {"p50": _pct(store_latencies, 50), "p95": _pct(store_latencies, 95), "p99": _pct(store_latencies, 99)},
            "cache_metrics": cache_metrics,
            "faults_injected": faults_injected,
            "fault_recoveries": fault_recoveries,
            "memory_delta_kb": round((mem_end - mem_start) / 1024.0, 2),
            "memory_peak_kb": round(mem_peak / 1024.0, 2),
            "thread_delta": threads_end - threads_start,
            "errors": errors,
            "slo_api_state_p95_under_250ms": (p95 is not None and p95 < 250.0),
        }
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def main() -> int:
    parser = argparse.ArgumentParser(description="Dashboard reliability soak & SLO harness")
    parser.add_argument("--url", default="", help="Live server URL (e.g. http://127.0.0.1:5000). Empty runs offline stdlib baseline.")
    parser.add_argument("--duration-sec", type=float, default=3.0, help="Duration in seconds (86400 for 24h, 259200 for 72h)")
    parser.add_argument("--clients", type=int, default=4, help="Concurrent reader/SSE clients")
    parser.add_argument("--rounds-rate", type=float, default=20.0, help="Rounds/sec for offline fault simulation")
    parser.add_argument("--poll-interval-sec", type=float, default=0.5, help="Poll interval for live /api/state checks")
    parser.add_argument("--inject-faults", action="store_true", help="Inject truncated/malformed/rotated JSONL faults (offline mode)")
    parser.add_argument("--output", default="", help="Optional JSON report output path")
    args = parser.parse_args()

    report = _run_live_soak(args) if args.url else _run_offline_soak(args)
    payload = json.dumps(report, indent=2)
    print(payload)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
