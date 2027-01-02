#!/usr/bin/env python3
"""Start and supervise the local F-35 cockpit services from the project root."""

from __future__ import annotations

import argparse
import os
import signal
import shutil
import socket
import subprocess
import sys
import time
import webbrowser
import urllib.request
import json
from pathlib import Path

from runtime_paths import PROJECT_ROOT, load_local_env
from security_manager import audit_event, authenticate_console, loopback_host


def _port(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid TCP port") from exc


def _wait_for_port(host: str, port: int, process: subprocess.Popen, label: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"{label} exited during startup with code {process.returncode}")
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.25)
    raise TimeoutError(f"{label} did not become available at http://{host}:{port} within {timeout:.0f}s")


def _wait_for_health(host: str, port: int, process: subprocess.Popen, label: str, timeout: float = 30.0) -> None:
    url = f"http://{host}:{port}/healthz"
    deadline = time.monotonic() + timeout
    last_detail = "no response yet"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"{label} exited during health check with code {process.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=15.0) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if payload.get("status") == "ok":
                return
            integrity = payload.get("data_integrity") or {}
            err = integrity.get("error") or payload.get("error") or ""
            last_detail = f"status={payload.get('status')!r}" + (f", error={err}" if err else "")
        except Exception as exc:
            last_detail = f"{type(exc).__name__}: {exc}"
        time.sleep(0.25)
    raise TimeoutError(f"{label} did not pass its health check at {url} within {timeout:.0f}s ({last_detail})")


def _pid_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        result = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=5)
        return result.returncode == 0 and str(pid) in result.stdout
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _build_ui() -> None:
    npm = shutil.which("npm")
    if not npm:
        raise RuntimeError("Node.js/npm is missing. Install Node.js, run `npm install`, then `npm run build`.")
    if not (PROJECT_ROOT / "node_modules").is_dir():
        raise RuntimeError("Frontend dependencies are not installed. Run `npm install` from the project folder first.")
    subprocess.run([npm, "run", "build"], cwd=PROJECT_ROOT, check=True)
    if not (PROJECT_ROOT / "dist" / "index.html").is_file():
        raise RuntimeError("Frontend build completed without creating dist/index.html")


def _spawn(label: str, script: str, log_dir: Path, env: dict[str, str]) -> tuple[subprocess.Popen, object]:
    script_path = PROJECT_ROOT / script
    if not script_path.is_file():
        raise FileNotFoundError(f"Required service script not found: {script_path}")
    log_stream = (log_dir / f"{Path(script).stem}.log").open("a", encoding="utf-8", buffering=1)
    kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
    try:
        proc = subprocess.Popen(
            [sys.executable, str(script_path)],
            cwd=PROJECT_ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_stream,
            stderr=subprocess.STDOUT,
            **kwargs,
        )
    except Exception:
        log_stream.close()
        raise
    print(f"Started {label}: PID {proc.pid}; log: {log_dir / (Path(script).stem + '.log')}")
    return proc, log_stream


def _stop(processes: list[subprocess.Popen], streams: list[object]) -> None:
    for proc in reversed(processes):
        if proc.poll() is not None:
            continue
        try:
            if os.name == "nt":
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                proc.send_signal(signal.SIGINT)
        except (OSError, ValueError):
            proc.terminate()
    for proc in reversed(processes):
        if proc.poll() is None:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
    for stream in streams:
        try:
            stream.close()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--with-scraper", action="store_true", help="Also start the browser scraper (dry-run is the configured default).")
    parser.add_argument("--no-charts", action="store_true", help="Start only the cockpit observer/UI service.")
    parser.add_argument("--build-ui", action="store_true", help="Build the React UI before starting services.")
    parser.add_argument("--open", action="store_true", help="Open the cockpit and chart pages in the default browser.")
    parser.add_argument("--stop", action="store_true", help="Stop the running local services after account authentication.")
    args = parser.parse_args()

    load_local_env()
    security_dir = PROJECT_ROOT / ".security"
    manifest_path = security_dir / "launcher.json"
    stop_path = security_dir / "stop.request"
    identity = authenticate_console({"ceo", "supervisor", "user"})
    if not identity:
        print("If this is the first run, create the CEO account with: python security_manager.py create-user --username YOUR_NAME --role ceo")
        return 2
    if args.stop:
        if not manifest_path.is_file():
            print("No managed Cockpit launcher is running.")
            return 0
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            launcher_pid = int(manifest.get("launcher_pid", 0))
            if not _pid_is_running(launcher_pid):
                raise ProcessLookupError
            stop_path.write_text("stop\n", encoding="ascii")
            audit_event(identity["username"], identity["role"], "launcher_stop_requested", {})
        except ProcessLookupError:
            manifest_path.unlink(missing_ok=True)
            print("No managed Cockpit launcher is running.")
            return 0
        except OSError as exc:
            print(f"Unable to request shutdown: {exc}", file=sys.stderr)
            return 1
        except (ValueError, json.JSONDecodeError):
            print("Launcher record is invalid; refusing to signal an unknown process.", file=sys.stderr)
            return 1
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and manifest_path.exists():
            time.sleep(0.25)
        if manifest_path.exists():
            print("Stop request was sent, but the launcher has not confirmed shutdown. Check its console.", file=sys.stderr)
            return 1
        print("Cockpit services stopped.")
        return 0

    if manifest_path.is_file():
        try:
            prior_pid = int(json.loads(manifest_path.read_text(encoding="utf-8")).get("launcher_pid", 0))
            if not _pid_is_running(prior_pid):
                raise ProcessLookupError
        except ProcessLookupError:
            manifest_path.unlink(missing_ok=True)
        except (OSError, ValueError, json.JSONDecodeError):
            manifest_path.unlink(missing_ok=True)
        else:
            print("A managed Cockpit launcher is already running. Use --stop before starting another instance.", file=sys.stderr)
            return 2
    if stop_path.exists():
        stop_path.unlink(missing_ok=True)
    audit_event(identity["username"], identity["role"], "launcher_start_requested", {"with_scraper": bool(args.with_scraper)})

    host = loopback_host(os.environ.get("F35_DASH_HOST", "127.0.0.1"))
    dashboard_port = _port("F35_DASH_PORT", 5000)
    chart_live_port = _port("F35_CHART_LIVE_PORT", 8050)
    chart_pro_port = _port("CHARTPRO_PORT", 8051)
    dist_index = PROJECT_ROOT / "dist" / "index.html"
    if args.build_ui or not dist_index.is_file():
        _build_ui()

    env = os.environ.copy()
    env["F35_PROJECT_ROOT"] = str(PROJECT_ROOT)
    env["F35_DASH_HOST"] = host
    env["F35_CHART_LIVE_PORT"] = str(chart_live_port)
    env["CHARTPRO_PORT"] = str(chart_pro_port)
    # Analytics and scraper startup logs contain Unicode symbols. Windows' legacy
    # console code page (for example cp1252) otherwise can crash before services bind.
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    log_dir = PROJECT_ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    processes: list[subprocess.Popen] = []
    streams: list[object] = []
    scraper_proc: subprocess.Popen | None = None
    scraper_stream: object | None = None
    scraper_restarts: list[float] = []
    scraper_restart_at: float | None = None
    try:
        max_scraper_restarts = max(0, int(os.environ.get("F35_SCRAPER_MAX_RESTARTS", "5")))
    except ValueError:
        max_scraper_restarts = 5

    def save_manifest() -> None:
        security_dir.mkdir(parents=True, exist_ok=True)
        payload = {"launcher_pid": os.getpid(), "started_at": time.time(), "services": [proc.pid for proc in processes if proc.poll() is None]}
        temporary = manifest_path.with_suffix(".pending")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(temporary, manifest_path)

    try:
        proc, log = _spawn("Cockpit observer/UI", "dashboard_server.py", log_dir, env)
        processes.append(proc); streams.append(log)
        save_manifest()
        _wait_for_port(host, dashboard_port, proc, "Cockpit observer/UI")
        _wait_for_health(host, dashboard_port, proc, "Cockpit observer/UI")
        urls = [f"http://{host}:{dashboard_port}"]

        if not args.no_charts:
            proc, log = _spawn("Live operations", "live_telemetry_dash.py", log_dir, env)
            processes.append(proc); streams.append(log)
            save_manifest()
            _wait_for_port(host, chart_live_port, proc, "Live operations", timeout=60.0)
            urls.append(f"http://{host}:{chart_live_port}")

            proc, log = _spawn("AGM analytics", "chartpro995.py", log_dir, env)
            processes.append(proc); streams.append(log)
            save_manifest()
            _wait_for_port(host, chart_pro_port, proc, "AGM analytics", timeout=90.0)
            urls.append(f"http://{host}:{chart_pro_port}")

        if args.with_scraper:
            scraper_proc, scraper_stream = _spawn("Round scraper", "scraper_rebuilt.py", log_dir, env)
            processes.append(scraper_proc); streams.append(scraper_stream)
            save_manifest()

        print("F-35 local services are ready:")
        for url in urls:
            print(f"  {url}")
        print(f"Health checks: http://{host}:{dashboard_port}/healthz" + (f" | http://{host}:{chart_pro_port}/healthz" if not args.no_charts else ""))
        allow_live = os.environ.get("F35_ALLOW_LIVE_MODE", "false").lower() == "true"
        print(f"Execution posture: {'LIVE OPT-IN ENABLED' if allow_live else 'DRY-RUN LOCKED (F35_ALLOW_LIVE_MODE!=true)'}")
        print("Stop with Ctrl+C or run `python cockpit_launcher.py --stop` and authenticate. Live mode remains locked unless explicitly enabled in the local .env.")
        if args.open:
            for url in urls:
                webbrowser.open(url)

        while True:
            if stop_path.exists():
                try:
                    stop_path.unlink()
                except OSError:
                    pass
                print("\nAuthenticated stop request received. Stopping F-35 services…")
                return 0
            now_mono = time.monotonic()
            # Restart only the scraper with bounded backoff if it exits unexpectedly.
            if scraper_restart_at is not None and now_mono >= scraper_restart_at:
                scraper_restart_at = None
                try:
                    if scraper_stream is not None:
                        scraper_stream.close()
                except Exception:
                    pass
                scraper_proc, scraper_stream = _spawn("Round scraper", "scraper_rebuilt.py", log_dir, env)
                processes.append(scraper_proc); streams.append(scraper_stream)
                save_manifest()
            failed = [(proc, proc.returncode) for proc in processes if proc.poll() is not None]
            for proc, code in failed:
                if scraper_proc is not None and proc is scraper_proc:
                    processes = [p for p in processes if p is not scraper_proc]
                    scraper_proc = None
                    scraper_restarts = [t for t in scraper_restarts if (now_mono - t) < 1800.0]
                    if len(scraper_restarts) >= max_scraper_restarts:
                        raise RuntimeError(
                            f"Round scraper exited repeatedly (code {code}); restart limit "
                            f"({max_scraper_restarts}/30m) reached. Check {log_dir / 'scraper_rebuilt.log'}."
                        )
                    scraper_restarts.append(now_mono)
                    delay = min(60.0, 5.0 * (2 ** (len(scraper_restarts) - 1)))
                    scraper_restart_at = now_mono + delay
                    print(
                        f"⚠️ Round scraper exited unexpectedly (PID {proc.pid}, code {code}). "
                        f"Restarting scraper only in {delay:.0f}s (attempt {len(scraper_restarts)}/{max_scraper_restarts} in 30m)..."
                    )
                    save_manifest()
                    continue
                raise RuntimeError(f"A supervised service exited unexpectedly (PID {proc.pid}, code {code}). Check its log in {log_dir}.")
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopping F-35 services…")
        return 0
    except Exception as exc:
        print(f"Launcher error: {exc}", file=sys.stderr)
        return 1
    finally:
        _stop(processes, streams)
        try:
            if manifest_path.is_file() and json.loads(manifest_path.read_text(encoding="utf-8")).get("launcher_pid") == os.getpid():
                manifest_path.unlink()
        except (OSError, json.JSONDecodeError):
            pass


if __name__ == "__main__":
    raise SystemExit(main())
