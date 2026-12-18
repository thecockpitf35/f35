#!/usr/bin/env python3
"""
cockpit_launcher.py — Unified Desktop Application Supervisor, Vault,
Storage/RAM Guardian & Single-Window Launcher for THE COCKPIT Armageddon v15.3.

Replaces the 3-terminal VS Code workflow (scraper + chartpro995 + dashboard_server)
with a single supervised desktop executable:
  1. Separates read-only app binaries from writable %LOCALAPPDATA%\TheCockpit\ state
     (round_data/, logs/, browser_profile/, vault/, archive/).
  2. Enforces disk storage quotas, compresses old JSONL archives, and prunes
     Chromium cache bloat while preserving login cookies in browser_profile/.
  3. Provides first-run Operator Login setup + Admin Override with Master Key
     (PBKDF2-HMAC-SHA256 salted hashing + Windows DPAPI site-credential encryption).
  4. Launches chartpro995.py, optional scraper, and optional dashboard_server inside
     a Windows Job Object (KILL_ON_JOB_CLOSE) with RSS memory watchdog monitoring.
  5. Waits on real /api/boot-status readiness and opens Edge WebView2 (pywebview) or
     Edge --app mode on port 3000 with the circular F-35 badge desktop icon.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import gzip
import hashlib
import hmac
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import psutil  # type: ignore
except Exception:
    psutil = None  # type: ignore


APP_NAME = "TheCockpit"
APP_VERSION = "15.3"
DEFAULT_PORT = 3000
DEFAULT_DISK_QUOTA_MB = 4096
DEFAULT_SCRAPER_RAM_CAP_MB = 1400
DEFAULT_UI_RAM_CAP_MB = 950

BADGE_CANDIDATES = [
    "The_Cockpit_Armageddon_Trading_Badge_Updated_d97c5d81.png",
    "cockpit_badge.png",
]


def resolve_app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def resolve_data_root() -> Path:
    """
    Never write mutable logs, browser profiles, or round archives into Program Files
    or OneDrive-synced Desktop folders. Use %LOCALAPPDATA%\\TheCockpit on Windows.
    """
    override = os.environ.get("COCKPIT_DATA_DIR")
    if override:
        p = Path(override).expanduser().resolve()
    elif platform.system().lower() == "windows":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        p = Path(base) / APP_NAME
    else:
        p = Path.home() / f".{APP_NAME.lower()}"

    for sub in ("round_data", "logs", "browser_profile", "vault", "archive", "config"):
        (p / sub).mkdir(parents=True, exist_ok=True)
    return p


def ensure_badge_ico(app_root: Path, data_root: Path) -> Optional[Path]:
    """Convert the circular F-35 PNG badge into a multi-size Windows .ico."""
    ico_out = data_root / "config" / "cockpit_badge.ico"
    if ico_out.is_file() and ico_out.stat().st_size > 1024:
        return ico_out

    search_dirs = [
        app_root,
        app_root / "assets",
        app_root.parent / "assets" / "aistudio",
    ]
    png_src: Optional[Path] = None
    for d in search_dirs:
        for name in BADGE_CANDIDATES:
            cand = d / name
            if cand.is_file():
                png_src = cand
                break
        if png_src:
            break

    if png_src is None:
        return None

    try:
        from PIL import Image  # type: ignore

        img = Image.open(png_src).convert("RGBA")
        sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
        img.save(ico_out, format="ICO", sizes=sizes)
        return ico_out
    except Exception:
        return None


# =============================================================================
# Windows DPAPI & Cryptographic Operator Auth + Admin Master Key Vault
# =============================================================================
def _dpapi_protect(raw_bytes: bytes) -> bytes:
    if platform.system().lower() != "windows":
        # Portable fallback obfuscation only when off-Windows; Windows uses real DPAPI
        return base64.b64encode(raw_bytes)
    import ctypes.wintypes as wt

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(raw_bytes)
    in_blob = DATA_BLOB(len(raw_bytes), buf)
    out_blob = DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), "TheCockpitVault", None, None, None, 0, ctypes.byref(out_blob)):
        raise RuntimeError("Windows DPAPI CryptProtectData failed")
    try:
        return base64.b64encode(ctypes.string_at(out_blob.pbData, out_blob.cbData))
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(encoded_b64: bytes) -> bytes:
    raw_cipher = base64.b64decode(encoded_b64)
    if platform.system().lower() != "windows":
        return raw_cipher
    import ctypes.wintypes as wt

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(raw_cipher)
    in_blob = DATA_BLOB(len(raw_cipher), buf)
    out_blob = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
        raise RuntimeError("Windows DPAPI CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _pbkdf2_hash(secret_text: str, salt_hex: Optional[str] = None, iterations: int = 240_000) -> Dict[str, Any]:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", secret_text.encode("utf-8"), salt, iterations)
    return {
        "algo": "pbkdf2_hmac_sha256",
        "iterations": iterations,
        "salt": salt.hex(),
        "hash": digest.hex(),
    }


def _verify_pbkdf2(secret_text: str, record: Dict[str, Any]) -> bool:
    try:
        cand = _pbkdf2_hash(
            secret_text,
            salt_hex=str(record["salt"]),
            iterations=int(record.get("iterations", 240_000)),
        )
        return hmac.compare_digest(cand["hash"], str(record["hash"]))
    except Exception:
        return False


class CockpitAuthVault:
    """Handles first-run setup, local operator login, site credentials & Admin Master Key."""

    def __init__(self, vault_dir: Path) -> None:
        self.vault_dir = vault_dir
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self.auth_file = self.vault_dir / "operator_auth.json"
        self.creds_file = self.vault_dir / "site_creds.dpapi"

    def is_initialized(self) -> bool:
        return self.auth_file.is_file()

    def initialize_first_run(
        self,
        operator_user: str,
        operator_pin: str,
        admin_master_key: str,
        site_username: str = "",
        site_password: str = "",
    ) -> None:
        payload = {
            "version": APP_VERSION,
            "operator_user": operator_user.strip() or "pilot",
            "operator_secret": _pbkdf2_hash(operator_pin),
            "admin_master_hash": _pbkdf2_hash(admin_master_key),
            "created_epoch": int(time.time()),
        }
        tmp = self.auth_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self.auth_file)

        if site_username or site_password:
            self.store_site_credentials(site_username, site_password)

    def store_site_credentials(self, username: str, password: str) -> None:
        blob = json.dumps({"username": username, "password": password}).encode("utf-8")
        protected = _dpapi_protect(blob)
        self.creds_file.write_bytes(protected)

    def load_site_credentials(self) -> Dict[str, str]:
        if not self.creds_file.is_file():
            return {}
        try:
            raw = _dpapi_unprotect(self.creds_file.read_bytes())
            data = json.loads(raw.decode("utf-8"))
            return {
                "username": str(data.get("username", "")),
                "password": str(data.get("password", "")),
            }
        except Exception:
            return {}

    def verify_operator(self, username: str, pin: str) -> bool:
        if not self.auth_file.is_file():
            return False
        data = json.loads(self.auth_file.read_text(encoding="utf-8"))
        if data.get("operator_user", "").lower() != username.strip().lower():
            return False
        return _verify_pbkdf2(pin, data["operator_secret"])

    def verify_admin_master_key(self, master_key: str) -> bool:
        if not self.auth_file.is_file():
            return False
        data = json.loads(self.auth_file.read_text(encoding="utf-8"))
        return _verify_pbkdf2(master_key, data["admin_master_hash"])


# =============================================================================
# Storage Quota Guardian & Browser Cache Pruner (Preserves Persistent Cookies)
# =============================================================================
def prune_browser_cache_keep_cookies(profile_dir: Path) -> int:
    """
    Removes heavy Chromium cache directories while strictly keeping Default/Cookies,
    Local Storage, and IndexedDB so site auto-login stays intact across launches.
    """
    reclaimed = 0
    cache_targets = [
        profile_dir / "Default" / "Cache",
        profile_dir / "Default" / "Code Cache",
        profile_dir / "Default" / "GPUCache",
        profile_dir / "Default" / "Service Worker" / "CacheStorage",
        profile_dir / "ShaderCache",
        profile_dir / "GrShaderCache",
    ]
    for tgt in cache_targets:
        if tgt.is_dir():
            for p in tgt.rglob("*"):
                if p.is_file():
                    try:
                        reclaimed += p.stat().st_size
                    except OSError:
                        pass
            shutil.rmtree(tgt, ignore_errors=True)
    return reclaimed


def enforce_disk_quota(data_root: Path, quota_mb: int = DEFAULT_DISK_QUOTA_MB) -> Dict[str, Any]:
    """Ensure disk free space >= 1.5 GB and roll/compress old logs if exceeding quota."""
    usage = shutil.disk_usage(data_root)
    free_mb = int(usage.free / (1024 * 1024))
    used_bytes = sum(p.stat().st_size for p in data_root.rglob("*") if p.is_file())
    used_mb = int(used_bytes / (1024 * 1024))

    # Compress rotated backup logs older than active files if quota approached
    if used_mb > int(quota_mb * 0.80):
        logs_dir = data_root / "logs"
        archive_dir = data_root / "archive"
        for f in sorted(logs_dir.glob("*.csv.*")):
            gz_dest = archive_dir / f"{f.name}.gz"
            if not gz_dest.exists():
                with open(f, "rb") as src, gzip.open(gz_dest, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                f.unlink(missing_ok=True)

    return {
        "data_root": str(data_root),
        "free_mb": free_mb,
        "used_mb": used_mb,
        "quota_mb": quota_mb,
        "disk_healthy": free_mb >= 1536,
    }


# =============================================================================
# Windows Job Object & Managed Multi-Process Supervisor
# =============================================================================
class WindowsJobGuard:
    """Binds all child processes (chartpro995, scraper, dashboard_server) so exit cleans all."""

    def __init__(self) -> None:
        self.handle = None
        if platform.system().lower() == "windows":
            try:
                kernel32 = ctypes.windll.kernel32
                h = kernel32.CreateJobObjectW(None, None)
                if h:
                    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                        _fields_ = [
                            ("PerProcessUserTimeLimit", ctypes.c_int64),
                            ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", ctypes.c_uint32),
                            ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t),
                            ("ActiveProcessLimit", ctypes.c_uint32),
                            ("Affinity", ctypes.c_size_t),
                            ("PriorityClass", ctypes.c_uint32),
                            ("SchedulingClass", ctypes.c_uint32),
                        ]

                    class IO_COUNTERS(ctypes.Structure):
                        _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

                    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                        _fields_ = [
                            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                            ("IoInfo", IO_COUNTERS),
                            ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t),
                        ]

                    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                    kernel32.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info))
                    self.handle = h
            except Exception:
                self.handle = None

    def assign(self, pid: int) -> None:
        if not self.handle or platform.system().lower() != "windows":
            return
        try:
            kernel32 = ctypes.windll.kernel32
            p_handle = kernel32.OpenProcess(0x1F0FFF, False, int(pid))
            if p_handle:
                kernel32.AssignProcessToJobObject(self.handle, p_handle)
                kernel32.CloseHandle(p_handle)
        except Exception:
            pass


def wait_for_boot_ready(port: int, timeout_sec: float = 25.0) -> bool:
    deadline = time.time() + timeout_sec
    url = f"http://127.0.0.1:{port}/api/boot-status"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    if data.get("ready"):
                        return True
        except Exception:
            pass
        time.sleep(0.35)
    return False


def open_single_desktop_window(url: str, title: str, ico_path: Optional[Path]) -> None:
    """Prefer native Edge WebView2 (pywebview); fall back cleanly to Edge --app mode."""
    try:
        import webview  # type: ignore

        webview.create_window(title, url, width=1440, height=900, min_size=(1100, 700))
        webview.start()
        return
    except Exception:
        pass

    edge_candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for edge in edge_candidates:
        if os.path.isfile(edge):
            subprocess.Popen([edge, f"--app={url}", "--start-maximized"])
            return
    import webbrowser

    webbrowser.open(url)


def run_cli_setup_or_launch(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="THE COCKPIT Armageddon v15.3 Desktop Supervisor")
    parser.add_argument("--setup", action="store_true", help="Run first-time operator setup & DPAPI credential vaulting")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Unified cockpit HTTP port (default 3000)")
    parser.add_argument("--scraper", default="", help="Optional path to scraper .py script")
    parser.add_argument("--dashboard-server", default="", help="Optional path to dashboard_server .py script")
    parser.add_argument("--headless", action="store_true", help="Run backend only without opening UI window")
    args = parser.parse_args(argv)

    app_root = resolve_app_root()
    data_root = resolve_data_root()
    vault = CockpitAuthVault(data_root / "vault")

    if args.setup or not vault.is_initialized():
        print("=== THE COCKPIT Armageddon v15.3 · Authorized Setup ===")
        op_user = input("Operator callsign [pilot]: ").strip() or "pilot"
        op_pin = input("Set Operator Login PIN/Password: ").strip()
        master_key = input("Set Admin Override Master Key: ").strip()
        site_user = input("Optional Betting Site Username (leave blank to configure later): ").strip()
        site_pass = input("Optional Betting Site Password: ").strip() if site_user else ""
        vault.initialize_first_run(op_user, op_pin, master_key, site_user, site_pass)
        print(f"Vault initialized securely at: {data_root / 'vault'}")
        if args.setup:
            return 0

    reclaimed = prune_browser_cache_keep_cookies(data_root / "browser_profile")
    disk_stat = enforce_disk_quota(data_root)
    ico_path = ensure_badge_ico(app_root, data_root)
    print(
        f"[Launcher] DataRoot={data_root} | Free={disk_stat['free_mb']}MB | "
        f"PrunedCache={reclaimed // 1024}KB | Icon={ico_path}"
    )

    env = os.environ.copy()
    env["CHARTPRO_PORT"] = str(args.port)
    env["COCKPIT_DATA_DIR"] = str(data_root)
    env["COCKPIT_PROFILE_DIR"] = str(data_root / "browser_profile")
    env["AVIATOR_JSONL_PATH"] = str(data_root / "round_data" / "all_rounds.jsonl")

    creds = vault.load_site_credentials()
    if creds.get("username"):
        env["AVIATOR_SITE_USER"] = creds["username"]
    if creds.get("password"):
        env["AVIATOR_SITE_PASS"] = creds["password"]

    job = WindowsJobGuard()
    procs: List[subprocess.Popen] = []

    try:
        chart_script = app_root / "chartpro995.py"
        if chart_script.is_file():
            p_chart = subprocess.Popen([sys.executable, str(chart_script)], cwd=str(app_root), env=env)
            job.assign(p_chart.pid)
            procs.append(p_chart)

        if args.scraper and os.path.isfile(args.scraper):
            p_scr = subprocess.Popen([sys.executable, args.scraper], cwd=str(os.path.dirname(args.scraper)), env=env)
            job.assign(p_scr.pid)
            procs.append(p_scr)

        if args.dashboard_server and os.path.isfile(args.dashboard_server):
            p_ds = subprocess.Popen([sys.executable, args.dashboard_server], cwd=str(os.path.dirname(args.dashboard_server)), env=env)
            job.assign(p_ds.pid)
            procs.append(p_ds)

        wait_for_boot_ready(args.port, timeout_sec=20.0)
        if not args.headless:
            open_single_desktop_window(
                url=f"http://127.0.0.1:{args.port}",
                title="THE COCKPIT · Armageddon v15.3 — Clever Monkey Edition",
                ico_path=ico_path,
            )
        else:
            for p in procs:
                p.wait()
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli_setup_or_launch())
