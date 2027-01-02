#!/usr/bin/env python3
"""
STREAK DASHBOARD PRO — merged & hardened.
Includes Streak Transition Matrix & Entry Advisor (Markov-based).
"""

import os
import sys
import json
import csv
import threading
import traceback
import time
import atexit
import logging
from datetime import datetime, timezone
from collections import Counter
import math
import random
from collections import deque, defaultdict
from typing import Optional, List, Dict, Tuple, Any, Union
from runtime_paths import PROJECT_ROOT, config_path, load_runtime_config, patterns_path, rounds_path
from security_manager import allowed_roles, install_auth, loopback_host

HOST = loopback_host(os.environ.get("F35_DASH_HOST", "127.0.0.1"))

from dashboard_focus import mark_active as _mark_focus_active, recommended_poll_interval as _recommended_poll_interval
from feed_reliability import (
    FeedReliabilityEngine,
    local_tz_label,
    utc_naive_to_local,
    utc_naive_to_local_series,
)
from chart_indicators import (
    compute_sma,
    compute_ema,
    compute_bollinger_bands as _ci_bollinger_bands,
    compute_wilder_rsi,
    compute_macd,
    compute_directional_volume_colors,
    clean_volume_series,
    decimate_minmax_indices,
)
from drawing_tools import DrawingStore
try:
    from cockpit_config import (
        DEFAULT_INVARIANTS as _CFG_INVARIANTS,
        DEFAULT_THRESHOLDS as _CFG_THRESHOLDS,
        CapitalProtectionLedger,
        compute_loss_free_step_stake,
        resolve_adaptive_m_ceiling,
        get_cartridge_profile,
        validate_cartridge_contract,
        check_pre_step_solvency_and_stop_loss,
        get_config_manager,
    )
    _CONFIG_MGR = get_config_manager()
except Exception:
    _CFG_INVARIANTS = None
    _CFG_THRESHOLDS = (1.5, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0, 200.0, 250.0, 500.0)
    CapitalProtectionLedger = None
    compute_loss_free_step_stake = None
    resolve_adaptive_m_ceiling = None
    get_cartridge_profile = None
    validate_cartridge_contract = None
    check_pre_step_solvency_and_stop_loss = None
    _CONFIG_MGR = None

try:
    from backbone_guardian import (
        BackboneGuardian,
        CausalSignalCalibrator,
        DeepColdRadar,
        TriangleShadowScorer,
        POSTURE_STAND_DOWN,
        POSTURE_EXPOSURE,
        compute_campaign_schedule,
    )
except Exception:
    BackboneGuardian = None
    CausalSignalCalibrator = None
    DeepColdRadar = None
    TriangleShadowScorer = None
    POSTURE_STAND_DOWN = "STAND-DOWN"
    POSTURE_EXPOSURE = {"NORMAL": 1.0, "CAUTIOUS": 0.5, "DEFENSIVE": 0.25, "STAND-DOWN": 0.0}
    compute_campaign_schedule = None

try:
    from triangle_acd import (
        TriangleACDController,
        ShadowEventLogger,
        STATE_BASELINE as _TRI_STATE_BASELINE,
        STATE_X1_X2 as _TRI_STATE_X1_X2,
        STATE_DESCENT as _TRI_STATE_DESCENT,
        STATE_XP_PEAK as _TRI_STATE_XP_PEAK,
        STATE_CONTINUITY_GUARD as _TRI_STATE_CONTINUITY_GUARD,
    )
except Exception:
    TriangleACDController = None
    ShadowEventLogger = None
    _TRI_STATE_BASELINE = "STATE_BASELINE"
    _TRI_STATE_X1_X2 = "STATE_X1_X2"
    _TRI_STATE_DESCENT = "STATE_DESCENT"
    _TRI_STATE_XP_PEAK = "STATE_XP_PEAK"
    _TRI_STATE_CONTINUITY_GUARD = "STATE_CONTINUITY_GUARD"

try:
    from dual_panel_sniper import DualPanelSniperConfig, DualPanelExecutionEngine
except Exception:
    DualPanelSniperConfig = None
    DualPanelExecutionEngine = None

try:
    from network_guardian import NetworkGuardian, NET_GREEN, NET_CAUTIOUS, NET_LOCKOUT
except Exception:
    NetworkGuardian = None
    NET_GREEN = "NET_GREEN"
    NET_CAUTIOUS = "NET_CAUTIOUS"
    NET_LOCKOUT = "NET_LOCKOUT"

logger = logging.getLogger("AGMEngine")

# ── AGM Logging paths ─────────────────────────────────────────────────────────
# Prefer a local logs/ folder (writable). Fall back to CWD, then temp.
def _resolve_log_dir() -> str:
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs"),
        os.path.join(os.getcwd(), "logs"),
        os.getcwd(),
        os.path.join(os.path.expanduser("~"), "f35_logs"),
        os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp",
    ]
    for d in candidates:
        if not d:
            continue
        try:
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, ".write_probe")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            try:
                os.remove(probe)
            except Exception:
                pass
            return d
        except Exception:
            continue
    return os.getcwd()

_LOG_DIR = _resolve_log_dir()
BETS_LOG_PATH = os.path.join(_LOG_DIR, "bets_crash.csv")
PRED_LOG_PATH = os.path.join(_LOG_DIR, "predictions_crash.csv")

_csv_write_lock = threading.Lock()
_csv_fallback_paths: dict = {}  # original path -> working path


def _append_csv(path: str, row: dict, header: list):
    """
    Append one row to a CSV, writing header on first use.
    Never raises into Dash callbacks: on PermissionError / OSError, retries
    alternate paths (logs/, home, temp) and silently skips if all fail.
    """
    import csv as _csv

    # If we already discovered a working alternate for this logical file, use it
    path = _csv_fallback_paths.get(path, path)

    candidates = [path]
    base_name = os.path.basename(path)
    for d in (
        _LOG_DIR,
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs"),
        os.path.join(os.getcwd(), "logs"),
        os.getcwd(),
        os.path.join(os.path.expanduser("~"), "f35_logs"),
        os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp",
    ):
        if not d:
            continue
        alt = os.path.join(d, base_name)
        if alt not in candidates:
            candidates.append(alt)

    last_err = None
    with _csv_write_lock:
        for cand in candidates:
            try:
                parent = os.path.dirname(cand) or "."
                if parent and not os.path.isdir(parent):
                    os.makedirs(parent, exist_ok=True)
                exists = os.path.isfile(cand) and os.path.getsize(cand) > 0
                with open(cand, "a", newline="", encoding="utf-8") as f:
                    w = _csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
                    if not exists:
                        w.writeheader()
                    w.writerow(row)
                if cand != path:
                    _csv_fallback_paths[path] = cand
                    try:
                        logger.warning(f"CSV write redirected: {path} → {cand}")
                    except Exception:
                        pass
                return
            except (PermissionError, OSError) as e:
                last_err = e
                continue
            except Exception as e:
                last_err = e
                continue
    try:
        logger.error(f"CSV append failed for {path}: {last_err}")
    except Exception:
        pass

# ── Manual-mode CLI flag ──────────────────────────────────────────────────
# Run:   python chartpro995.py          → auto mode (reads scraper JSONL)
# Run:   python chartpro995.py --manual → manual mode (browser entry panel)
MANUAL_MODE: bool = "--manual" in sys.argv

# ── Fail-fast rendering dependency check (DASH-006) ─────────────────────────
# Dummy fallback shims are restricted to explicit smoke-test mode only.
# Normal startup fails fast naming exact missing packages and supported versions.
_ALLOW_DUMMY_IMPORTS: bool = (
    "--smoke" in sys.argv
    or os.environ.get("CHARTPRO_ALLOW_DUMMY_IMPORTS", "0").strip().lower() in ("1", "true", "yes")
)

_SUPPORTED_RENDER_DEPS: Dict[str, str] = {
    "pandas": ">=2.1.0",
    "numpy": ">=1.26.0",
    "dash": ">=2.14.0",
    "plotly": ">=5.18.0",
}

_RENDER_STACK_STATUS: Dict[str, Any] = {
    "initialized": False,
    "using_dummy_stubs": False,
    "missing_packages": [],
    "versions": {},
    "supported_versions": dict(_SUPPORTED_RENDER_DEPS),
    "smoke_override": _ALLOW_DUMMY_IMPORTS,
}

_missing_deps: List[str] = []
try:
    import pandas as pd
    _RENDER_STACK_STATUS["versions"]["pandas"] = str(getattr(pd, "__version__", "unknown"))
except ImportError:
    pd = None  # type: ignore[assignment]
    _missing_deps.append("pandas")

try:
    import numpy as np
    _RENDER_STACK_STATUS["versions"]["numpy"] = str(getattr(np, "__version__", "unknown"))
except ImportError:
    np = None  # type: ignore[assignment]
    _missing_deps.append("numpy")

try:
    import dash
    from dash import dcc, html, Input, Output, State
    _RENDER_STACK_STATUS["versions"]["dash"] = str(getattr(dash, "__version__", "unknown"))
except ImportError:
    dash = None  # type: ignore[assignment]
    _missing_deps.append("dash")

try:
    import plotly
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    _RENDER_STACK_STATUS["versions"]["plotly"] = str(getattr(plotly, "__version__", "unknown"))
except ImportError:
    go = None  # type: ignore[assignment]
    make_subplots = None  # type: ignore[assignment]
    _missing_deps.append("plotly")

if _missing_deps:
    _RENDER_STACK_STATUS["missing_packages"] = list(_missing_deps)
    _missing_spec = ", ".join(f"{pkg}{_SUPPORTED_RENDER_DEPS[pkg]}" for pkg in _missing_deps)
    if not _ALLOW_DUMMY_IMPORTS:
        raise RuntimeError(
            f"chartpro995 startup aborted (DASH-006): missing required rendering dependencies: "
            f"{_missing_spec}. Install them with `pip install -r requirements.txt` "
            f"(dummy stubs are disabled outside explicit --smoke / CHARTPRO_ALLOW_DUMMY_IMPORTS=1 mode)."
        )
    _RENDER_STACK_STATUS["using_dummy_stubs"] = True

    class _DummyPD:
        class DataFrame:
            def __init__(self, *args, **kwargs):
                self.empty = True
                self.columns = list(kwargs.get("columns", []))
            def __len__(self):
                return 0
        class Series:
            def __init__(self, *args, **kwargs):
                pass
        def __getattr__(self, name):
            return lambda *args, **kwargs: None

    if pd is None:
        pd = _DummyPD()

    class _DummyComponent:
        def __init__(self, *args, **kwargs):
            pass
        @property
        def server(self):
            return self
        def route(self, *args, **kwargs):
            return lambda fn: fn
        def callback(self, *args, **kwargs):
            return lambda fn: fn
        def clientside_callback(self, *args, **kwargs):
            return None
        def __call__(self, *args, **kwargs):
            return self
        def __getattr__(self, name):
            return lambda *args, **kwargs: self

    class _DummyDashModule:
        Dash = _DummyComponent
        dcc = _DummyComponent()
        html = _DummyComponent()
        Input = _DummyComponent()
        Output = _DummyComponent()
        State = _DummyComponent()
        no_update = object()
        def __getattr__(self, name):
            return _DummyComponent()

    if dash is None:
        dash = _DummyDashModule()
        dcc = dash.dcc
        html = dash.html
        Input = dash.Input
        Output = dash.Output
        State = dash.State
    if go is None:
        go = _DummyComponent()
    if make_subplots is None:
        make_subplots = lambda *args, **kwargs: _DummyComponent()
else:
    _RENDER_STACK_STATUS["initialized"] = True


def get_render_stack_status() -> Dict[str, Any]:
    return {
        "initialized": bool(_RENDER_STACK_STATUS["initialized"]),
        "using_dummy_stubs": bool(_RENDER_STACK_STATUS["using_dummy_stubs"]),
        "missing_packages": list(_RENDER_STACK_STATUS["missing_packages"]),
        "versions": dict(_RENDER_STACK_STATUS["versions"]),
        "supported_versions": dict(_RENDER_STACK_STATUS["supported_versions"]),
        "smoke_override": bool(_RENDER_STACK_STATUS["smoke_override"]),
    }

# =============================================================================
# Streak Transition (Markov-based)
# =============================================================================
class _StreakTransition:
    """Markov-based streak transition analysis."""

    @staticmethod
    def extract_streak_lengths(binary: list) -> list:
        """Convert a binary 0/1 sequence into a list of consecutive run lengths."""
        if not binary:
            return []
        streaks, current, count = [], binary[0], 1
        for val in binary[1:]:
            if val == current:
                count += 1
            else:
                streaks.append(count)
                current, count = val, 1
        streaks.append(count)
        return streaks

    @staticmethod
    def extract_alternating_runs(binary: list) -> list:
        """Extract alternating runs with their binary types as a list of tuples (type, length)."""
        if not binary:
            return []
        runs = []
        current, count = binary[0], 1
        for val in binary[1:]:
            if val == current:
                count += 1
            else:
                runs.append((current, count))
                current, count = val, 1
        runs.append((current, count))
        return runs

    @staticmethod
    def build_separated_transition_matrices(runs: list) -> tuple:
        """Build two distinct transition matrices: zero_to_one (M -> H) and one_to_zero (H -> M')."""
        from collections import defaultdict
        zero_to_one_counts = defaultdict(lambda: defaultdict(int))
        one_to_zero_counts = defaultdict(lambda: defaultdict(int))
        
        for i in range(len(runs) - 1):
            curr_type, curr_len = runs[i]
            next_type, next_len = runs[i + 1]
            if curr_type == 0 and next_type == 1:
                zero_to_one_counts[curr_len][next_len] += 1
            elif curr_type == 1 and next_type == 0:
                one_to_zero_counts[curr_len][next_len] += 1
                
        # Turn into probability matrices
        m_zero_to_one = {}
        for cur, nexts in zero_to_one_counts.items():
            total = sum(nexts.values())
            m_zero_to_one[cur] = {nxt: cnt / total for nxt, cnt in nexts.items()}
            
        m_one_to_zero = {}
        for cur, nexts in one_to_zero_counts.items():
            total = sum(nexts.values())
            m_one_to_zero[cur] = {nxt: cnt / total for nxt, cnt in nexts.items()}
            
        return m_zero_to_one, m_one_to_zero

    @staticmethod
    def build_transition_matrix(streaks: list) -> dict:
        from collections import defaultdict
        counts: dict = defaultdict(lambda: defaultdict(int))
        for i in range(len(streaks) - 1):
            counts[streaks[i]][streaks[i + 1]] += 1
        matrix: dict = {}
        for cur, nexts in counts.items():
            total = sum(nexts.values())
            matrix[cur] = {nxt: cnt / total for nxt, cnt in nexts.items()}
        return matrix

    @staticmethod
    def entry_advisor(current_streak: int, prob_matrix: dict, strategy: str = "conservative") -> str:
        if current_streak not in prob_matrix:
            return "WAIT — insufficient data for this streak length"
        nexts = prob_matrix[current_streak]
        if not nexts:
            return "WAIT — no transition data"
        most_likely_next = max(nexts, key=nexts.get)
        most_likely_prob  = nexts[most_likely_next]
        if strategy == "aggressive":
            hit_prob = nexts.get(1, 0.0)
            if hit_prob >= 0.45:
                return f"BET — {hit_prob*100:.1f}% chance of immediate hit (next streak = 1)"
            return f"WAIT — only {hit_prob*100:.1f}% chance of immediate hit"
        else:
            if most_likely_next <= 2:
                return f"BET — most likely next streak = {most_likely_next} (p={most_likely_prob*100:.1f}%)"
            return f"WAIT — most likely next streak = {most_likely_next} (p={most_likely_prob*100:.1f}%)"


# Singleton so existing code calling st.xxx() works unchanged
st = _StreakTransition()

# =============================================================================
# Configuration
# =============================================================================
MANUAL_DATA_PATH: str = str(PROJECT_ROOT / "round_data" / "manualcrashdata.jsonl")

if MANUAL_MODE:
    JSONL_PATH = os.environ.get("F35_MANUAL_JSONL_PATH", "").strip() or MANUAL_DATA_PATH
else:
    JSONL_PATH = str(rounds_path())

REFRESH_INTERVAL_MS = int(os.environ.get("AVIATOR_REFRESH_MS", "1500"))  # LIVE telemetry only (status/AGM/hunter)  # live status / lock-on (was 400 — caused freeze)
HEAVY_REFRESH_MS = int(os.environ.get("AVIATOR_HEAVY_REFRESH_MS", "5000"))  # charts/stats — not full page reload  # charts / heavy panels
STALE_AFTER_SECONDS = 45

SAVE_DIR = str(PROJECT_ROOT / "live_streak")
os.makedirs(SAVE_DIR, exist_ok=True)
AGG_CSV_PATH = os.path.join(SAVE_DIR, "streak_history_all_thresholds.csv")
PER_ROUND_CSV_PATH = os.path.join(SAVE_DIR, "per_round_binary_data.csv")


# --- SHTC (Signal–Hit Timing Calibrator) & Backbone Guardian ---
_GAP_CENSOR_SEC = float(_CFG_INVARIANTS.gap_censor_sec) if _CFG_INVARIANTS is not None else 180.0
_HOUSE_EDGE = float(_CFG_INVARIANTS.house_edge) if _CFG_INVARIANTS is not None else 0.03
try:
    from signal_hit_timing import get_shtc, DEFAULT_TRACKED_T
    _SHTC = get_shtc({"shadow_mode": False, "enabled": True, "gap_censor_sec": _GAP_CENSOR_SEC, "house_edge": _HOUSE_EDGE})
except Exception as _shtc_exc:
    _SHTC = None
    DEFAULT_TRACKED_T = (2.0, 5.0, 10.0, 20.0, 50.0, 100.0, 200.0, 250.0, 500.0)
    print(f"[SHTC] unavailable: {_shtc_exc}")

_GUARDIAN = BackboneGuardian(house_edge=_HOUSE_EDGE, gap_censor_sec=_GAP_CENSOR_SEC) if BackboneGuardian is not None else None
_DEEP_COLD_RADAR = DeepColdRadar(gap_censor_sec=_GAP_CENSOR_SEC) if DeepColdRadar is not None else None
_SIGNAL_CALIBRATOR = CausalSignalCalibrator(house_edge=_HOUSE_EDGE) if CausalSignalCalibrator is not None else None
_TRIANGLE_SHADOW = (
    TriangleShadowScorer(
        gap_censor_sec=_GAP_CENSOR_SEC,
        shadow_log_path=os.path.join(_resolve_log_dir(), "panel2_shadow_log.jsonl"),
    )
    if TriangleShadowScorer is not None
    else None
)
_shtc_sync_lock = threading.Lock()
_SHTC_SYNC_STATE = {
    "gen": -1,
    "last_ridx": 0,
    "hydrated_archive": False,
    "vol_valid": True,
    "vol_rel_chg": 0.0,
    "player_rel_chg": 0.0,
}

THRESHOLDS = list(_CFG_THRESHOLDS)
MAX_ROWS_IN_MEMORY = 50000

DEFAULT_MA_PERIOD = 20
DEFAULT_RSI_PERIOD = 14
DEFAULT_MACD_FAST = 12
DEFAULT_MACD_SLOW = 26
DEFAULT_MACD_SIGNAL = 9
DEFAULT_BB_PERIOD = 20
DEFAULT_BB_STD = 2.0
DEFAULT_VOL_MA_PERIOD = 10
DEFAULT_PLAYERS_MA_PERIOD = 10
DEFAULT_TRACKED_MA_PERIOD = 10

# =============================================================================
# Incremental, thread-safe data store with lock and performance cache
# =============================================================================
_lock = threading.Lock()
_engine_lock = threading.RLock()
_state = {
    "df": pd.DataFrame(columns=["timestamp", "crash", "total_bets", "players", "session_id"]),
    "file_pos": 0,
    "last_size": -1,
    "last_new_row_time": None,
    "last_session_id": None,
    "session_boundaries": [],   # row positions where a new session started
    "last_checked_time": 0.0,    # timestamp of last os.stat/file refresh to prevent thundering herd
    "_processed_len": 0,         # AGM engine processed rows
    "_last_agm_round_idx": 0,    # monotonic round_idx cursor for AGM engine
    "_agm_gen": 1,               # FeedReliabilityEngine generation for AGM cursor
    "_csv_processed_len": 0,     # CSV logging processed rows
    "_last_csv_round_idx": 0,    # monotonic round_idx cursor for CSV writer
    "_csv_gen": 1,               # FeedReliabilityEngine generation for CSV cursor
    "_session_anchor": 0,        # offset of current session
    "_session_anchor_round_idx": 0,
}

_AGM_REFRESH_MS_BASE = REFRESH_INTERVAL_MS
_AGM_HEAVY_MS_BASE = HEAVY_REFRESH_MS
_AGM_REFRESH_MS_UNFOCUSED = max(_AGM_REFRESH_MS_BASE * 3, 4500)
_AGM_HEAVY_MS_UNFOCUSED = max(_AGM_HEAVY_MS_BASE * 3, 15000)


def _agm_poll_interval() -> float:
    return _recommended_poll_interval("agm", 0.35, 1.25, 2.5)


def _view_allows(view_name: Optional[str], allowed: tuple[str, ...]) -> bool:
    return (view_name or "all") in allowed


_drawing_store = DrawingStore(os.path.join(SAVE_DIR, "chart_drawings.json"))
_feed_engine = FeedReliabilityEngine(
    jsonl_path=JSONL_PATH,
    ring_capacity=MAX_ROWS_IN_MEMORY,
    initial_tail_rows=4000,
    stale_after_sec=STALE_AFTER_SECONDS,
    poll_interval_sec=0.35,
    poll_interval_provider=_agm_poll_interval,
)
_NET_GUARDIAN = (
    NetworkGuardian(
        status_path=os.path.join(_LOG_DIR, "network_status.json"),
        enable_active_network_probe=(os.environ.get("COCKPIT_NET_PROBE", "0") == "1"),
    )
    if NetworkGuardian is not None
    else None
)

# ── DASH-001 / DASH-002 / DASH-003 Reliability Primitives ───────────────────
MAX_LOADED_ROWS_CAP = MAX_ROWS_IN_MEMORY
MAX_RENDER_POINTS = 1800
MAX_INDICATOR_PERIOD = 500
MAX_CHART_PAYLOAD_BYTES_EST = 4_000_000


def _clamp_period(val: Any, default: int, min_v: int = 2, max_v: int = MAX_INDICATOR_PERIOD) -> int:
    try:
        parsed = int(val) if val is not None else int(default)
    except (TypeError, ValueError):
        parsed = int(default)
    return max(min_v, min(max_v, parsed))


def _clamp_points_limit(points_limit: Any, max_cap: int = MAX_LOADED_ROWS_CAP) -> int:
    try:
        parsed = int(points_limit) if points_limit is not None else max_cap
    except (TypeError, ValueError):
        parsed = max_cap
    if parsed <= 0:
        return max_cap
    return max(50, min(max_cap, parsed))


class _FeedHealthTracker:
    """Thread-safe explicit feed refresh & staleness tracker (DASH-001)."""

    def __init__(self, stale_after_sec: float = 45.0):
        self._lock = threading.Lock()
        self.stale_after_sec = float(stale_after_sec)
        self.last_success_ts: Optional[float] = None
        self.last_error_ts: Optional[float] = None
        self.last_error: str = ""
        self.consecutive_failures: int = 0
        self.total_failures: int = 0
        self.total_refreshes: int = 0
        self.stale: bool = True
        self.stale_reason: str = "not_yet_refreshed"
        self.using_last_good: bool = False
        self.feed_age_sec: float = -1.0
        self.feed_version: int = 0
        self.engine_state: str = "WAITING"
        self.last_good_rows: int = 0

    def record_success(
        self,
        rows: int,
        feed_version: int,
        feed_age_sec: float,
        engine_state: str,
    ) -> None:
        now = time.time()
        with self._lock:
            self.total_refreshes += 1
            self.last_success_ts = now
            self.consecutive_failures = 0
            self.using_last_good = False
            self.feed_version = int(feed_version)
            self.last_good_rows = int(rows)
            self.feed_age_sec = float(feed_age_sec)
            self.engine_state = str(engine_state or "WAITING")
            if self.engine_state == "BACKOFF":
                self.stale = True
                self.stale_reason = "feed_engine_backoff"
            elif self.engine_state == "STALE" or (
                self.feed_age_sec >= 0 and self.feed_age_sec > self.stale_after_sec
            ):
                self.stale = True
                self.stale_reason = f"feed_age_exceeded_{self.stale_after_sec:.0f}s"
            elif self.engine_state == "WAITING" and rows == 0:
                self.stale = True
                self.stale_reason = "waiting_for_data"
            else:
                self.stale = False
                self.stale_reason = ""
                self.last_error = ""

    def record_failure(self, exc: BaseException, last_good_rows: int = 0) -> None:
        now = time.time()
        with self._lock:
            self.total_refreshes += 1
            self.total_failures += 1
            self.consecutive_failures += 1
            self.last_error_ts = now
            self.last_error = f"{type(exc).__name__}: {exc}"[:240]
            self.stale = True
            self.stale_reason = "refresh_exception"
            self.using_last_good = bool(last_good_rows > 0)
            self.last_good_rows = int(last_good_rows)
            if self.last_success_ts is not None:
                self.feed_age_sec = round(max(0.0, now - self.last_success_ts), 2)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = time.time()
            refresh_age = (
                round(max(0.0, now - self.last_success_ts), 2)
                if self.last_success_ts is not None
                else None
            )
            return {
                "engine_state": self.engine_state,
                "stale": bool(self.stale),
                "stale_reason": self.stale_reason,
                "using_last_good": bool(self.using_last_good),
                "last_success_ts": self.last_success_ts,
                "last_refresh_age_sec": refresh_age,
                "feed_age_sec": self.feed_age_sec,
                "feed_version": self.feed_version,
                "last_good_rows": self.last_good_rows,
                "consecutive_failures": self.consecutive_failures,
                "total_failures": self.total_failures,
                "total_refreshes": self.total_refreshes,
                "last_error_ts": self.last_error_ts,
                "last_error": self.last_error,
            }


class _CallbackTelemetry:
    """Thread-safe per-callback timing, sizing, and error telemetry (DASH-002)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._stats: Dict[str, Dict[str, Any]] = {}

    def record(
        self,
        name: str,
        duration_ms: float,
        input_rows: int = 0,
        rendered_points: int = 0,
        feed_version: int = 0,
        payload_est_bytes: int = 0,
        stale: bool = False,
        exc: Optional[BaseException] = None,
    ) -> None:
        now = time.time()
        with self._lock:
            entry = self._stats.setdefault(name, {
                "calls": 0,
                "exceptions": 0,
                "last_duration_ms": 0.0,
                "max_duration_ms": 0.0,
                "last_input_rows": 0,
                "last_rendered_points": 0,
                "last_feed_version": 0,
                "last_payload_est_bytes": 0,
                "last_stale": False,
                "last_error": "",
                "last_success_ts": None,
                "last_error_ts": None,
            })
            dur = round(max(0.0, float(duration_ms)), 3)
            entry["calls"] += 1
            entry["last_duration_ms"] = dur
            if dur > entry["max_duration_ms"]:
                entry["max_duration_ms"] = dur
            entry["last_input_rows"] = int(input_rows)
            entry["last_rendered_points"] = int(rendered_points)
            entry["last_feed_version"] = int(feed_version)
            entry["last_payload_est_bytes"] = int(payload_est_bytes)
            entry["last_stale"] = bool(stale)
            if exc is not None:
                entry["exceptions"] += 1
                entry["last_error"] = f"{type(exc).__name__}: {exc}"[:240]
                entry["last_error_ts"] = now
            else:
                entry["last_success_ts"] = now

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._stats.items()}


class _CoalescingScheduler:
    """
    Bounded O(1) coalescing refresh scheduler (DASH-003).
    Never queues unbounded work: if N ticks arrive while a callback is running,
    stores only the newest requested feed version and executes exactly one
    follow-up pass after the in-flight execution finishes.
    """

    def __init__(self, name: str):
        self.name = name
        self._lock = threading.Lock()
        self._in_flight: bool = False
        self._pending: bool = False
        self._latest_version: int = 0
        self.coalesced_count: int = 0
        self.followup_runs: int = 0
        self.completed_runs: int = 0
        self.last_run_version: int = 0
        self.dropped_count: int = 0

    def try_enter(self, version: int) -> bool:
        ver = int(version)
        with self._lock:
            if ver > self._latest_version:
                self._latest_version = ver
            if self._in_flight:
                self._pending = True
                self.coalesced_count += 1
                return False
            self._in_flight = True
            self._pending = False
            return True

    def finish_or_take_followup(self) -> Tuple[bool, Optional[int]]:
        with self._lock:
            self.completed_runs += 1
            if self._pending:
                self._pending = False
                self.followup_runs += 1
                return True, self._latest_version
            self._in_flight = False
            return False, None

    def run_coalesced(self, version: int, fn, no_update_value: Any = None) -> Any:
        if not self.try_enter(version):
            return no_update_value
        cur_ver = int(version)
        result = no_update_value
        try:
            while True:
                with self._lock:
                    self.last_run_version = cur_ver
                result = fn(cur_ver)
                has_more, next_ver = self.finish_or_take_followup()
                if not has_more:
                    return result
                cur_ver = int(next_ver if next_ver is not None else cur_ver)
        except Exception:
            with self._lock:
                self._in_flight = False
                self._pending = False
            raise

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "name": self.name,
                "in_flight": self._in_flight,
                "pending": self._pending,
                "latest_version": self._latest_version,
                "last_run_version": self.last_run_version,
                "coalesced_count": self.coalesced_count,
                "followup_runs": self.followup_runs,
                "completed_runs": self.completed_runs,
                "dropped_count": self.dropped_count,
            }


_feed_health = _FeedHealthTracker(stale_after_sec=STALE_AFTER_SECONDS)
_CALLBACK_TELEMETRY = _CallbackTelemetry()
_SCHEDULERS: Dict[str, _CoalescingScheduler] = {
    name: _CoalescingScheduler(name)
    for name in ("chart", "stats", "binary", "advisor", "counters", "agm", "csv", "nro", "dist")
}

# Thread-safe global callback output cache & non-blocking per-callback in-flight guards
_cache_lock = threading.Lock()
_HEAVY_CB_LOCK = threading.Lock()  # serialize heavy SHTC UI work
_AGM_INFLIGHT_LOCK = threading.Lock()
_CSV_INFLIGHT_LOCK = threading.Lock()
_CHART_INFLIGHT_LOCK = threading.Lock()
_STATS_INFLIGHT_LOCK = threading.Lock()
_BINARY_INFLIGHT_LOCK = threading.Lock()
_ADVISOR_INFLIGHT_LOCK = threading.Lock()
_NRO_INFLIGHT_LOCK = threading.Lock()
_DIST_INFLIGHT_LOCK = threading.Lock()
_COUNTERS_INFLIGHT_LOCK = threading.Lock()
_callback_cache = {}


def _read_new_lines(path: str, file_pos: int):
    try:
        with open(path, "rb") as f:
            f.seek(file_pos)
            chunk = f.read()
    except FileNotFoundError:
        return [], file_pos
    except Exception:
        return [], file_pos

    if not chunk:
        return [], file_pos

    if chunk.endswith(b"\n"):
        complete = chunk
        new_pos = file_pos + len(chunk)
    else:
        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            return [], file_pos
        complete = chunk[: last_nl + 1]
        new_pos = file_pos + last_nl + 1

    lines = complete.decode("utf-8", errors="replace").splitlines()
    return lines, new_pos


def _parse_line(line: str):
    line = line.strip()
    if not line:
        return None
    try:
        rec = json.loads(line)
    except Exception:
        return None
    ts_str = rec.get("round_end_time") or rec.get("timestamp")
    if not ts_str:
        return None
    try:
        dt = pd.to_datetime(ts_str)
    except Exception:
        try:
            dt = pd.to_datetime(ts_str, format="%Y%m%d_%H%M%S")
        except Exception:
            return None
    total_bets = 0.0
    for _bk in ("total_bets_placed", "total_bets", "live_bets_peak", "bets_count_raw_last"):
        _cand = rec.get(_bk)
        if _cand is None or _cand == "":
            continue
        _s = str(_cand).strip()
        if "/" in _s:
            _s = _s.split("/", 1)[0].strip()
        _s = _s.replace(",", "")
        try:
            _v = float(_s)
            if math.isfinite(_v) and _v > 0.0:
                total_bets = _v
                break
        except (TypeError, ValueError):
            continue
    players = rec.get("player_count_final") or rec.get("player_count_peak") or 0
    session_id = rec.get("session_id")

    return {
        "timestamp": dt,
        "crash": rec.get("crash_multiplier", 0),
        "total_bets": total_bets,
        "players": players,
        "session_id": session_id,
    }


# =============================================================================
# SESSION BOUNDARY DETECTOR
# =============================================================================
SESSION_GAP_THRESHOLD_SEC = int(_CFG_INVARIANTS.session_gap_threshold_sec) if _CFG_INVARIANTS is not None else 900   # 15 minutes


def _detect_session_gaps(df: pd.DataFrame) -> list:
    if df.empty:
        return []
    boundaries = [0]
    sid_col = df["session_id"].values if "session_id" in df.columns else [None] * len(df)
    ts_col = df["timestamp"].values
    for i in range(1, len(df)):
        explicit_break = (
            sid_col[i] is not None and sid_col[i - 1] is not None
            and sid_col[i] != sid_col[i - 1]
        )
        gap_sec = (pd.Timestamp(ts_col[i]) - pd.Timestamp(ts_col[i - 1])).total_seconds()
        time_break = gap_sec > SESSION_GAP_THRESHOLD_SEC
        if explicit_break or time_break:
            boundaries.append(i)
    return boundaries


def get_current_session_df(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    boundaries = _detect_session_gaps(df)
    if not boundaries:
        return df
    start = boundaries[-1]
    return df.iloc[start:].reset_index(drop=True)



def read_tail_lock_alert() -> dict:
    """Read BM-published tail renewal lock-on (non-blocking)."""
    paths = ["tail_lock_alert.json", os.path.join("analysis_report", "tail_lock_alert.json")]
    for pth in paths:
        try:
            if not os.path.isfile(pth):
                continue
            # Stale > 45s → inactive
            age = time.time() - os.path.getmtime(pth)
            with open(pth, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                continue
            if age > 45:
                data = dict(data)
                data["active"] = False
                data["stale"] = True
            data["file_age_s"] = round(age, 2)
            return data
        except Exception:
            continue
    return {"active": False}

def refresh_data(requested_rows: Optional[int] = None) -> pd.DataFrame:
    """
    Non-blocking snapshot reader backed by the background FeedReliabilityEngine.
    Separates file I/O, deduplication, ordering, and chunked history paging from
    Dash HTTP callbacks while recording explicit feed health / stale / error state (DASH-001).
    """
    try:
        if "--smoke" not in sys.argv and "--backtest" not in sys.argv:
            _feed_engine.start()
            if _feed_engine.get_version() == 0:
                _feed_engine.poll_once()
            if requested_rows is not None:
                _feed_engine.ensure_history_loaded(_clamp_points_limit(requested_rows))
        df, feed_ver = _feed_engine.get_dataframe_snapshot()
        h = _feed_engine.get_health_fast()
        with _lock:
            _state["df"] = df
            if h.last_ingest_epoch > 0:
                _state["last_new_row_time"] = datetime.fromtimestamp(h.last_ingest_epoch)
        _feed_health.record_success(
            rows=len(df) if df is not None else 0,
            feed_version=feed_ver,
            feed_age_sec=h.last_data_age_sec,
            engine_state=h.state,
        )
        return df
    except Exception as exc:
        traceback.print_exc()
        with _lock:
            cached = _state.get("df")
        last_rows = len(cached) if (cached is not None and hasattr(cached, "__len__")) else 0
        _feed_health.record_failure(exc, last_good_rows=last_rows)
        return cached


# =============================================================================
# Streak / stats helpers
# =============================================================================
def compute_streaks_for_threshold(df: pd.DataFrame, threshold: float):
    if df is None or df.empty:
        return [], [], []
    binary = (df["crash"] >= threshold).astype(int).tolist()
    zero_streaks, one_streaks = [], []
    current, count = None, 0
    for val in binary:
        if val == current:
            count += 1
        else:
            if current is not None:
                (zero_streaks if current == 0 else one_streaks).append(count)
            current, count = val, 1
    if current is not None:
        (zero_streaks if current == 0 else one_streaks).append(count)
    return binary, zero_streaks, one_streaks


def compute_stats(streaks):
    if not streaks:
        return {"Count": 0, "Mean": None, "Median": None, "Max": None, "Min": None, "Mode": None}
    arr = np.array(streaks)
    return {
        "Count": len(streaks),
        "Mean": round(float(np.mean(arr)), 2),
        "Median": round(float(np.median(arr)), 2),
        "Max": int(np.max(arr)),
        "Min": int(np.min(arr)),
        "Mode": Counter(streaks).most_common(1)[0][0],
    }


def get_current_streak_fast(df: pd.DataFrame, threshold: float):
    if df is None or df.empty:
        return 0, 0
    arr = (df["crash"].values >= threshold)
    last = bool(arr[-1])
    count = 0
    for v in arr[::-1]:
        if bool(v) == last:
            count += 1
        else:
            break
    return (count, 0) if not last else (0, count)


def compute_moving_average(series: pd.Series, period: int, segment_breaks=None):
    return compute_sma(series, period, segment_breaks=segment_breaks)


def compute_rsi(series: pd.Series, period: int, segment_breaks=None):
    rsi, _ = compute_wilder_rsi(series, period, segment_breaks=segment_breaks)
    return rsi


def compute_bollinger_bands(series: pd.Series, period: int, std_dev: float, segment_breaks=None):
    return _ci_bollinger_bands(series, period, std_dev, segment_breaks=segment_breaks)


def directional_bar_colors(
    series: pd.Series,
    up_color: str,
    down_color: str,
    flat_color: str,
    compare_mode: str = "prev",
):
    colors, _ = compute_directional_volume_colors(
        series,
        up_color=up_color,
        down_color=down_color,
        flat_color=flat_color,
        compare_mode=compare_mode,
    )
    return colors


def compute_tracked_numbers(df: pd.DataFrame, threshold: float) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=["timestamp", "tracked"])
    is_hit = (df["crash"].values >= threshold)
    timestamps = df["timestamp"].values
    counter = 0
    records = []
    for i in range(len(is_hit)):
        if is_hit[i]:
            records.append((timestamps[i], counter))
            counter = 0
        else:
            counter += 1
    if not records:
        return pd.DataFrame(columns=["timestamp", "tracked"])
    return pd.DataFrame(records, columns=["timestamp", "tracked"])


def compute_hit_streaks(df: pd.DataFrame, threshold: float) -> pd.DataFrame:
    """Track the consecutive hits (at or above threshold) before a miss occurs."""
    if df is None or df.empty:
        return pd.DataFrame(columns=["timestamp", "tracked"])
    is_hit = (df["crash"].values >= threshold)
    timestamps = df["timestamp"].values
    counter = 0
    records = []
    for i in range(len(is_hit)):
        if not is_hit[i]:
            if counter > 0:
                records.append((timestamps[i], counter))
                counter = 0
        else:
            counter += 1
    if not records:
        return pd.DataFrame(columns=["timestamp", "tracked"])
    return pd.DataFrame(records, columns=["timestamp", "tracked"])


def build_frequency_table_layout(tracked_df, df, title, row_label, t):
    tracked_values = tracked_df["tracked"].tolist() if not tracked_df.empty else []
    columns, freqs = compute_tracked_frequency_table(tracked_values)
    gap_stats = compute_class_gap_stats(tracked_df, df, columns)

    c_base = {"padding": "8px 12px", "border": f"1px solid {t['border']}",
               "color": t["text"], "textAlign": "center", "minWidth": "42px",
               "whiteSpace": "nowrap", "fontVariantNumeric": "tabular-nums"}
    hdr   = {**c_base, "background": t["bg"] if t.get("bg") else "#f0f0f0",
             "fontWeight": "bold"}
    lbl   = {**hdr, "textAlign": "left", "position": "sticky", "left": "0",
             "minWidth": "165px", "zIndex": "1"}
    val   = c_base
    val_h = {**c_base, "fontWeight": "bold", "color": t["accent"]}
    na_cell = {**c_base, "color": t["subtext"]}

    def gap_cell(stats, key):
        if stats is None or stats.get(key) is None:
            return html.Td("—", style=na_cell)
        raw = stats[key]
        display = str(raw) if isinstance(raw, int) else f"{raw:.1f}"
        return html.Td(display, style=val)

    if columns:
        col_headers = [html.Th(str(c), style=hdr) for c in columns[:12]]

        freq_row = html.Tr(
            [html.Td("Frequency", style={**lbl, "background": t["panel_bg"]})] +
            [html.Td(str(f), style=val_h) for f in freqs[:12]]
        )
        avg_row = html.Tr(
            [html.Td("Avg rounds between", style={**lbl, "background": t["panel_bg"]})] +
            [gap_cell(gap_stats.get(c), "avg") for c in columns[:12]]
        )
        max_row = html.Tr(
            [html.Td("Max rounds between", style={**lbl, "background": t["panel_bg"]})] +
            [gap_cell(gap_stats.get(c), "max") for c in columns[:12]]
        )
        min_row = html.Tr(
            [html.Td("Min rounds between", style={**lbl, "background": t["panel_bg"]})] +
            [gap_cell(gap_stats.get(c), "min") for c in columns[:12]]
        )
        mode_row = html.Tr(
            [html.Td("Mode rounds between", style={**lbl, "background": t["panel_bg"]})] +
            [gap_cell(gap_stats.get(c), "mode") for c in columns[:12]]
        )
        median_row = html.Tr(
            [html.Td("Median rounds between", style={**lbl, "background": t["panel_bg"]})] +
            [gap_cell(gap_stats.get(c), "median") for c in columns[:12]]
        )

        # ─── Dual-Curve Post-Hit Renewal Calculation ───
        import re
        match = re.search(r"(\d+(\.\d+)?)x", title)
        threshold = float(match.group(1)) if match else 2.0

        if not df.empty:
            is_hit = (df["crash"].values >= threshold)
            p_empirical = float(np.mean(is_hit))
        else:
            p_empirical = 0.483

        p_empirical = max(0.01, min(0.99, p_empirical)) # Safe guard boundaries
        q_empirical = 1.0 - p_empirical
        is_pre_hit = "Pre-Hit" in title or "zero" in row_label or "Miss" in title

        exp_gaps = []
        for c in columns[:12]:
            if is_pre_hit:
                # E[cold_gap(k)] = 1 / (p^2 * q^k)
                val_exp = (1.0 / (p_empirical ** 2)) * ((1.0 / q_empirical) ** c)
            else:
                # E[hot_gap(k)] = 1 / (q^2 * p^k)
                val_exp = (1.0 / (q_empirical ** 2)) * ((1.0 / p_empirical) ** c)
            exp_gaps.append(val_exp)

        def format_gap_val(g):
            if g == float("inf") or np.isinf(g) or np.isnan(g):
                return "—"
            if g > 100000:
                return f"{g:.1e}"
            return f"{g:.1f}"

        exp_row = html.Tr(
            [html.Td("Theoretical E[gap]", style={**lbl, "background": t["panel_bg"], "fontStyle": "italic"})] +
            [html.Td(format_gap_val(g), style={**val, "fontStyle": "italic", "color": t["flat"]}) for g in exp_gaps]
        )

        df_ts = np.sort(df["timestamp"].values)
        live_streaks = []
        for c in columns[:12]:
            class_rows = tracked_df[tracked_df["tracked"] == c]
            if class_rows.empty:
                val_streak = len(df_ts)
            else:
                last_ts = class_rows["timestamp"].max()
                positions = np.searchsorted(df_ts, [last_ts], side="left")
                if len(positions) > 0:
                    last_idx = int(positions[0])
                    val_streak = len(df_ts) - 1 - last_idx
                else:
                    val_streak = len(df_ts)
            live_streaks.append(val_streak)

        val_live = {**c_base, "fontWeight": "bold", "color": t["accent"]}
        live_streak_row = html.Tr(
            [html.Td(row_label, style={**lbl, "background": t["panel_bg"]})] +
            [html.Td(str(s), style=val_live) for s in live_streaks]
        )

        ratio_cells = []
        for s, g in zip(live_streaks, exp_gaps):
            if g == float("inf") or g == 0 or np.isinf(g) or np.isnan(g):
                ratio_cells.append(html.Td("—", style=na_cell))
            else:
                ratio = s / g
                style_cell = {**val}
                display_text = f"{ratio:.2f}x"
                if ratio >= 3.0:
                    # Critical drought! Highlight in prominent warning style
                    style_cell = {**val, "fontWeight": "bold", "color": "#ef4444", "background": "rgba(239, 68, 68, 0.15)", "borderRadius": "4px"}
                    display_text = f"⚠️ {ratio:.2f}x"
                elif ratio >= 1.5:
                    # Moderate/Elevated drought
                    style_cell = {**val, "fontWeight": "bold", "color": "#f59e0b", "background": "rgba(245, 158, 11, 0.10)"}
                    display_text = f"🟡 {ratio:.2f}x"
                elif ratio <= 0.5:
                    # Fast arrival / safe
                    style_cell = {**val, "color": "#10b981", "background": "rgba(16, 185, 129, 0.05)"}
                ratio_cells.append(html.Td(display_text, style=style_cell))

        ratio_row = html.Tr(
            [html.Td("Live/Expected Ratio", style={**lbl, "background": t["panel_bg"], "fontWeight": "600"})] +
            ratio_cells
        )

        return html.Div([
            html.H5(title, style={"color": t["text"], "marginTop": "18px", "fontWeight": "600", "fontSize": "13px"}),
            html.Div(
                html.Table(
                    [html.Tr([html.Th("Class (streak length)", style=lbl)] + col_headers),
                     freq_row, avg_row, max_row, min_row, mode_row, median_row, exp_row, live_streak_row, ratio_row],
                    style={"borderCollapse": "collapse", "fontSize": "13px",
                           "margin": "auto", "background": t["panel_bg"],
                           "tableLayout": "auto"},
                ),
                style={"overflowX": "auto", "overflowY": "hidden", "maxWidth": "100%", "marginTop": "8px", "borderRadius": "6px"},
            )
        ])
    else:
        return html.Div(f"No {title.lower()} recorded yet.", style={"color": t["subtext"], "marginTop": "14px", "textAlign": "center"})


def compute_tracked_frequency_table(tracked_values):
    if not tracked_values:
        return [], []
    lo, hi = min(tracked_values), max(tracked_values)
    counts = Counter(tracked_values)
    columns = list(range(lo, hi + 1))
    freqs = [counts.get(v, 0) for v in columns]
    return columns, freqs


def compute_class_gap_stats(tracked_df: pd.DataFrame, df: pd.DataFrame, columns: list) -> dict:
    if tracked_df.empty or df.empty:
        return {c: None for c in columns}
    df_ts = np.sort(df["timestamp"].values)
    result = {}
    for c in columns:
        class_rows = tracked_df[tracked_df["tracked"] == c].sort_values("timestamp")
        if len(class_rows) < 2:
            result[c] = None
            continue
        positions = np.searchsorted(df_ts, class_rows["timestamp"].values, side="left")
        gaps = np.diff(positions.astype(np.int64))
        gaps = gaps[gaps > 0]
        if len(gaps) == 0:
            result[c] = None
            continue
        mode_val = Counter(gaps.tolist()).most_common(1)[0][0]
        result[c] = {
            "avg": round(float(np.mean(gaps)), 2),
            "max": int(np.max(gaps)),
            "min": int(np.min(gaps)),
            "mode": mode_val,
            "median": round(float(np.median(gaps)), 2),
        }
    return result


# =============================================================================
# CSV persistence
# =============================================================================
def append_per_round_csv(new_records, full_df):
    if not new_records or full_df is None or full_df.empty:
        return
    header_needed = not os.path.exists(PER_ROUND_CSV_PATH)
    crashes_arr = full_df["crash"].to_numpy(dtype=float)
    ridx_arr = (
        full_df["round_idx"].to_numpy(dtype=np.int64)
        if "round_idx" in full_df.columns
        else np.arange(1, len(full_df) + 1, dtype=np.int64)
    )
    ridx_to_pos = {int(r): i for i, r in enumerate(ridx_arr)}

    # Precompute current_zero / current_one streaks in O(N) once per threshold
    cz_map = {}
    co_map = {}
    bin_map = {}
    for t in THRESHOLDS:
        hits = crashes_arr >= t
        cz_arr = np.zeros(len(hits), dtype=np.int64)
        co_arr = np.zeros(len(hits), dtype=np.int64)
        cz = 0
        co = 0
        for i in range(len(hits)):
            if hits[i]:
                co += 1
                cz = 0
            else:
                cz += 1
                co = 0
            cz_arr[i] = cz
            co_arr[i] = co
        bin_map[t] = hits
        cz_map[t] = cz_arr
        co_map[t] = co_arr

    rows = []
    for rec in new_records:
        r_idx = rec.get("round_idx")
        if r_idx is not None and int(r_idx) in ridx_to_pos:
            pos = ridx_to_pos[int(r_idx)]
        else:
            matches = full_df.index[full_df["timestamp"] == rec["timestamp"]]
            pos = int(matches[-1]) if len(matches) else len(full_df) - 1
        row = {"timestamp": rec["timestamp"], "crash_multiplier": rec["crash"]}
        for t in THRESHOLDS:
            row[f"threshold_{t}_binary"] = int(bin_map[t][pos])
            row[f"threshold_{t}_current_zero"] = int(cz_map[t][pos])
            row[f"threshold_{t}_current_one"] = int(co_map[t][pos])
        rows.append(row)
    try:
        with open(PER_ROUND_CSV_PATH, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=rows[0].keys())
            if header_needed:
                writer.writeheader()
            writer.writerows(rows)
    except Exception as e:
        print(f"⚠️ per-round CSV save failed: {e}")


def append_aggregate_csv(df, all_streaks):
    try:
        row = {"timestamp": datetime.now().isoformat(), "total_rounds": len(df)}
        for t in THRESHOLDS:
            s = all_streaks[t]
            p = f"thr{t}"
            row[f"{p}_zero_count"] = s["stats_zero"]["Count"]
            row[f"{p}_one_count"] = s["stats_one"]["Count"]
            row[f"{p}_current_zero"] = s["current_zero"]
            row[f"{p}_current_one"] = s["current_one"]
        file_exists = os.path.isfile(AGG_CSV_PATH)
        with open(AGG_CSV_PATH, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=row.keys())
            if not file_exists:
                writer.writeheader()
            writer.writerow(row)
    except Exception as e:
        print(f"⚠️ aggregate CSV save failed: {e}")


# =============================================================================
# AGM STRATEGY ENGINE — Adaptive Geometric Martingale
# =============================================================================
HIST_MAX_COLD = 15  # observed max consecutive <2.00x

class AGMEngine:
    """
    Adaptive Geometric Martingale engine.
    """
    COOLDOWN_PARAMS = {
        3: (0.50, 0.40), 4: (0.55, 0.38), 5: (0.60, 0.35),
        6: (0.65, 0.30), 7: (0.70, 0.28), 8: (0.75, 0.25),
        9: (0.78, 0.22), 10: (0.80, 0.20),
    }

    def _cfg(self):
        return getattr(self, "_config_mgr", None) or _CONFIG_MGR

    def _emit_shield_ledger(self, round_no: Optional[int] = None, snap: Optional[Dict[str, Any]] = None) -> str:
        ledger = getattr(self, "protection_ledger", None)
        if ledger is None or not hasattr(ledger, "format_shield_ledger_line"):
            return ""
        bal = getattr(self, "current_balance", None)
        line = ledger.format_shield_ledger_line(round_idx=round_no, snap=snap, current_balance=bal)
        if line:
            self.shield_emissions_count = int(getattr(self, "shield_emissions_count", 0) or 0) + 1
            self.last_shield_ledger_line = line
            logger.info(line)
        return line

    def __init__(self, base_unit=1.0, base_T=6, base_M=15,
                 profit_target=50.0, stop_loss=-100.0, pure_martingale=False,
                 nro_dynamic_t_m=None, min_stake=None, **kwargs):
        # Pull resolved 3-tier configuration from CockpitConfigManager (mtime-cached, zero I/O storms)
        cfg_mgr = kwargs.get("config_manager") or _CONFIG_MGR
        self._config_mgr = cfg_mgr
        live_cfg = None
        if cfg_mgr is not None:
            cfg_mgr.reload_if_changed(force=False)
            live_cfg = cfg_mgr.live

        self.base_unit     = base_unit
        self.base_T        = base_T
        self.base_M        = base_M
        self.profit_target = profit_target
        self.stop_loss     = stop_loss
        self.pure_martingale = pure_martingale

        if min_stake is None:
            min_stake = float(live_cfg.min_stake) if live_cfg is not None else 1.0
        self.min_stake = float(min_stake)
        self.auto_scale_stake = bool(live_cfg.auto_scale_stake) if live_cfg is not None else True
        self.auto_scale_max_units = int(live_cfg.auto_scale_max_units) if live_cfg is not None else 20
        self.auto_scale_reference = float(live_cfg.auto_scale_reference) if live_cfg is not None else 1682.0
        self.auto_scale_max_start = float(live_cfg.auto_scale_max_start) if live_cfg is not None else 0.0
        self.integer_stakes_only = bool(live_cfg.integer_stakes_only) if live_cfg is not None else True
        self.max_bet_amount = float(live_cfg.max_bet_amount) if live_cfg is not None else 12276.0
        self.manual_base_stake = float(getattr(self, "base_stake", 1.0) or 1.0)
        self.bare_min_balance = float(live_cfg.bare_min_balance) if live_cfg is not None else 100.0
        self.base_capital_unit = float(live_cfg.base_capital_unit) if live_cfg is not None else 64.0
        self.sec_reserve_rounds = int(live_cfg.sec_reserve_rounds) if live_cfg is not None else 10
        self.sec_reserve_unit = float(live_cfg.sec_reserve_unit) if live_cfg is not None else 10.0
        self.max_start_stake_cap = float(live_cfg.max_start_stake) if live_cfg is not None else 12.0
        self.initial_session_balance = float(kwargs["initial_balance"]) if kwargs.get("initial_balance") is not None else None
        if kwargs.get("initial_balance") is not None:
            self.current_balance = float(kwargs["initial_balance"])
        self.last_sl_scale_time = 0.0
        self.sl_scale_multiplier = 1.0
        self.stake_scaling_enabled = bool(live_cfg.stake_scaling_enabled) if live_cfg is not None else True
        self.disable_profit_stake_rescaling = bool(live_cfg.disable_profit_stake_rescaling) if live_cfg is not None else True
        self.max_scaled_stake = float(live_cfg.max_scaled_stake) if live_cfg is not None else 12.0
        self.tripling_count = 0
        self.tripling_anchor_balance = None

        if kwargs.get("max_daily_loss") is not None:
            self.max_daily_loss = -abs(float(kwargs["max_daily_loss"]))
        elif float(stop_loss) != -100.0:
            self.max_daily_loss = -abs(float(stop_loss))
        elif live_cfg is not None:
            self.max_daily_loss = -abs(float(getattr(live_cfg, "max_daily_loss", live_cfg.stop_loss)))
        else:
            self.max_daily_loss = -abs(float(stop_loss))

        self.cartridge_profile = str(
            kwargs.get("cartridge_profile")
            or (getattr(live_cfg, "cartridge_profile", "full_80k_baseline") if live_cfg is not None else "full_80k_baseline")
        )
        self.cartridge_budget_kes = float(
            kwargs.get("cartridge_budget_kes")
            if kwargs.get("cartridge_budget_kes") is not None
            else (getattr(live_cfg, "cartridge_budget_kes", 0.0) if live_cfg is not None else 0.0)
        )
        self.decouple_legacy_overload_gate = bool(
            kwargs.get("decouple_legacy_overload_gate")
            if kwargs.get("decouple_legacy_overload_gate") is not None
            else (getattr(live_cfg, "decouple_legacy_overload_gate", True) if live_cfg is not None else True)
        )
        self.require_positive_session_pnl_for_skim = bool(
            kwargs.get("require_positive_session_pnl_for_skim")
            if kwargs.get("require_positive_session_pnl_for_skim") is not None
            else (getattr(live_cfg, "require_positive_session_pnl_for_skim", True) if live_cfg is not None else True)
        )
        self.p2_promoted = bool(
            kwargs.get("p2_promoted")
            if kwargs.get("p2_promoted") is not None
            else (getattr(live_cfg, "p2_promoted", False) if live_cfg is not None else False)
        )
        self.pause_sidecars = False
        self.stop_loss_overshoot_kes = 0.0
        self.shield_emissions_count = 0
        self.last_shield_ledger_line = ""
        self.active_seq_T = int(base_T)
        self.active_seq_unit = float(base_unit)

        init_bal_hint = float(
            kwargs.get("initial_balance")
            or (live_cfg.dry_run_balance if live_cfg is not None else 0.0)
            or 0.0
        )
        _m16_runway = 65535.0 * max(1.0, float(getattr(self, "min_stake", 1.0) or 1.0))
        self.protection_ledger = (
            CapitalProtectionLedger(
                initial_principal=init_bal_hint,
                shield_enabled=bool(live_cfg.principal_shield_enabled) if live_cfg is not None else True,
                shield_trigger_mult=float(live_cfg.principal_shield_trigger_mult) if live_cfg is not None else 2.0,
                retention_enabled=bool(live_cfg.rolling_24h_profit_retention_enabled) if live_cfg is not None else True,
                retain_fraction=float(live_cfg.rolling_24h_retain_fraction) if live_cfg is not None else 0.75,
                window_sec=float(live_cfg.rolling_24h_window_sec) if live_cfg is not None else 86400.0,
                vault_frac=float(live_cfg.p1_to_vault_fraction) if live_cfg is not None else 0.50,
                p2_frac=float(live_cfg.p1_to_p2_fraction) if live_cfg is not None else 0.25,
                shield_tiers_enabled=bool(getattr(live_cfg, "principal_shield_tiers_enabled", True)) if live_cfg is not None else True,
                min_working_runway_kes=_m16_runway if init_bal_hint >= _m16_runway else 0.0,
                promote_expired_to_permanent=bool(getattr(live_cfg, "rolling_24h_promote_expired_to_permanent", True)) if live_cfg is not None else True,
                require_positive_session_pnl=self.require_positive_session_pnl_for_skim,
                p2_promoted=self.p2_promoted,
            )
            if CapitalProtectionLedger is not None
            else None
        )
        self.deep_cold_radar = DeepColdRadar(gap_censor_sec=_GAP_CENSOR_SEC) if DeepColdRadar is not None else None
        self.last_deep_cold_status = {}
        self.last_protection_state = {}

        # Triangle ACD Causal Climb Regime Controller & 72h Shadow Event Logger
        self.triangle_acd_enabled = (
            bool(kwargs["triangle_acd_enabled"])
            if kwargs.get("triangle_acd_enabled") is not None
            else (bool(getattr(live_cfg, "triangle_acd_enabled", True)) if live_cfg is not None else True)
        )
        self.triangle_acd_shadow_mode = (
            bool(kwargs["triangle_acd_shadow_mode"])
            if kwargs.get("triangle_acd_shadow_mode") is not None
            else (bool(getattr(live_cfg, "triangle_acd_shadow_mode", True)) if live_cfg is not None else True)
        )
        _x12_t = int(kwargs["x12_eff_t"]) if kwargs.get("x12_eff_t") is not None else (int(getattr(live_cfg, "x12_eff_t", 3)) if live_cfg is not None else 3)
        _x12_m = int(kwargs["x12_m"]) if kwargs.get("x12_m") is not None else (int(getattr(live_cfg, "x12_m", 7)) if live_cfg is not None else 7)
        _x12_sm = str(kwargs.get("x12_scale_mode") or (getattr(live_cfg, "x12_scale_mode", "capped_15x") if live_cfg is not None else "capped_15x"))
        _x12_cart = float(kwargs["x12_cartridge_kes"]) if kwargs.get("x12_cartridge_kes") is not None else (float(getattr(live_cfg, "x12_cartridge_kes", 14466.0)) if live_cfg is not None else 14466.0)
        _xp_thr = float(kwargs["xp_thresh"]) if kwargs.get("xp_thresh") is not None else (float(getattr(live_cfg, "xp_thresh", 0.75)) if live_cfg is not None else 0.75)
        _dp_pol = str(kwargs.get("descent_policy") or (getattr(live_cfg, "descent_policy", "let_finish") if live_cfg is not None else "let_finish"))
        _xp_ee = bool(kwargs["xp_early_exit"]) if kwargs.get("xp_early_exit") is not None else (bool(getattr(live_cfg, "xp_early_exit", False)) if live_cfg is not None else False)
        _acd_u = float(kwargs["acd_base_u"]) if kwargs.get("acd_base_u") is not None else max(1.0, float(base_unit))
        _ma20_en = (
            bool(kwargs["ma20_sieve_enabled"])
            if kwargs.get("ma20_sieve_enabled") is not None
            else (bool(getattr(live_cfg, "ma20_sieve_enabled", True)) if live_cfg is not None else True)
        )
        _ma20_dip = (
            float(kwargs["ma20_dip_threshold"])
            if kwargs.get("ma20_dip_threshold") is not None
            else (float(getattr(live_cfg, "ma20_dip_threshold", 2.0)) if live_cfg is not None else 2.0)
        )
        _ma20_lb = (
            int(kwargs["ma20_lookback_rounds"])
            if kwargs.get("ma20_lookback_rounds") is not None
            else (int(getattr(live_cfg, "ma20_lookback_rounds", 5)) if live_cfg is not None else 5)
        )
        _dy_tiers = (
            tuple(kwargs["dyadic_active_tiers"])
            if kwargs.get("dyadic_active_tiers") is not None
            else (tuple(getattr(live_cfg, "dyadic_active_tiers", ("LOW_2_16", "MID_32_128"))) if live_cfg is not None else ("LOW_2_16", "MID_32_128"))
        )
        _cube_max = (
            float(kwargs["cube_distortion_max"])
            if kwargs.get("cube_distortion_max") is not None
            else (float(getattr(live_cfg, "cube_distortion_max", 2.5)) if live_cfg is not None else 2.5)
        )
        _dyn_m = (
            bool(kwargs["dynamic_m_enabled"])
            if kwargs.get("dynamic_m_enabled") is not None
            else (bool(getattr(live_cfg, "dynamic_m_enabled", False)) if live_cfg is not None else False)
        )
        _dyn_m_min = (
            int(kwargs["dynamic_m_min"])
            if kwargs.get("dynamic_m_min") is not None
            else (int(getattr(live_cfg, "dynamic_m_min", 7)) if live_cfg is not None else 7)
        )
        _dyn_m_max = (
            int(kwargs["dynamic_m_max"])
            if kwargs.get("dynamic_m_max") is not None
            else (int(getattr(live_cfg, "dynamic_m_max", 10)) if live_cfg is not None else 10)
        )
        _fdr_gate = (
            bool(kwargs["require_fdr_edge_gate"])
            if kwargs.get("require_fdr_edge_gate") is not None
            else (bool(getattr(live_cfg, "require_fdr_edge_gate", False)) if live_cfg is not None else False)
        )
        _fdr_passed = bool(kwargs.get("fdr_edge_passed", False))
        _dd_cap = (
            float(kwargs["max_24h_dd_cap_kes"])
            if kwargs.get("max_24h_dd_cap_kes") is not None
            else (float(getattr(live_cfg, "max_24h_dd_cap_kes", 8192.0)) if live_cfg is not None else 8192.0)
        )
        _acr_kes = (
            float(kwargs["adaptive_cycle_risk_kes"])
            if kwargs.get("adaptive_cycle_risk_kes") is not None
            else (float(getattr(live_cfg, "adaptive_cycle_risk_kes", 5100.0)) if live_cfg is not None else 5100.0)
        )
        self.triangle_acd = (
            TriangleACDController(
                base_T=int(base_T),
                base_M=int(base_M),
                base_u=_acd_u,
                x12_eff_t=_x12_t,
                x12_m=_x12_m,
                x12_scale_mode=_x12_sm,
                x12_cartridge_kes=_x12_cart,
                xp_thresh=_xp_thr,
                descent_policy=_dp_pol,
                xp_early_exit=_xp_ee,
                gap_censor_sec=_GAP_CENSOR_SEC,
                ma20_sieve_enabled=_ma20_en,
                ma20_dip_threshold=_ma20_dip,
                ma20_lookback_rounds=_ma20_lb,
                dyadic_active_tiers=_dy_tiers,
                cube_distortion_max=_cube_max,
                dynamic_m_enabled=_dyn_m,
                dynamic_m_min=_dyn_m_min,
                dynamic_m_max=_dyn_m_max,
                require_fdr_edge_gate=_fdr_gate,
                fdr_edge_passed=_fdr_passed,
                max_24h_dd_cap_kes=_dd_cap,
                adaptive_cycle_risk_kes=_acr_kes,
            )
            if (TriangleACDController is not None and self.triangle_acd_enabled)
            else None
        )
        _s_log_path = kwargs.get("triangle_acd_shadow_log_path")
        if _s_log_path is None:
            _s_log_path = (
                str(getattr(live_cfg, "triangle_acd_shadow_log_path", "") or "")
                if (live_cfg is not None and cfg_mgr is not None and getattr(cfg_mgr, "_loaded_path", None))
                else ""
            )
        _s_win_h = float(
            kwargs.get("triangle_acd_shadow_window_hours")
            if kwargs.get("triangle_acd_shadow_window_hours") is not None
            else (getattr(live_cfg, "triangle_acd_shadow_window_hours", 72.0) if live_cfg is not None else 72.0)
        )
        self.shadow_event_logger = (
            ShadowEventLogger(log_path=str(_s_log_path), window_hours=_s_win_h)
            if ShadowEventLogger is not None
            else None
        )
        self.active_seq_is_x12 = False
        self.active_seq_locked_cap = 0.0
        self.last_triangle_acd_state: Dict[str, Any] = {}
        self._last_obs_ts_epoch: Optional[float] = None
        self._shadow_x12_seq: Optional[Dict[str, Any]] = None
        self.dual_panel_sniper = None
        self.last_dual_panel_sniper_state: Dict[str, Any] = {}
        if (
            DualPanelExecutionEngine is not None
            and DualPanelSniperConfig is not None
            and (live_cfg is None or bool(getattr(live_cfg, "dual_panel_sniper_enabled", True)))
        ):
            try:
                _dps_cfg = DualPanelSniperConfig(
                    initial_bankroll=max(100.0, float(init_bal_hint)),
                    p1_allocation_pct=float(getattr(live_cfg, "p1_allocation_pct", 0.80)) if live_cfg is not None else 0.80,
                    p2_allocation_pct=float(getattr(live_cfg, "p2_allocation_pct", 0.20)) if live_cfg is not None else 0.20,
                    m_base=int(getattr(live_cfg, "p1_m_base", 9)) if live_cfg is not None else 9,
                    p1_base_t=int(getattr(live_cfg, "p1_base_t", 6)) if live_cfg is not None else 6,
                    p1_t_cap=int(getattr(live_cfg, "p1_t_cap", 5)) if live_cfg is not None else 5,
                    p1_target_mult=float(getattr(live_cfg, "p1_target_mult", 1.95)) if live_cfg is not None else 1.95,
                    p1_vault_share=float(getattr(live_cfg, "p1_vault_share", 0.50)) if live_cfg is not None else 0.50,
                    p1_vault_equity_weight=float(getattr(live_cfg, "p1_vault_equity_weight", 0.75)) if live_cfg is not None else 0.75,
                    p1_post_stop_cooldown=int(getattr(live_cfg, "p1_post_stop_cooldown", 10)) if live_cfg is not None else 10,
                    m_low_up=int(getattr(live_cfg, "p2_sniper_m_low_up", 5)) if live_cfg is not None else 5,
                    m_low_dn=int(getattr(live_cfg, "p2_sniper_m_low_dn", 5)) if live_cfg is not None else 5,
                    t_cap_up=int(getattr(live_cfg, "p2_sniper_t_cap_up", 1)) if live_cfg is not None else 1,
                    t_cap_dn=int(getattr(live_cfg, "p2_sniper_t_cap_dn", 2)) if live_cfg is not None else 2,
                    p2_compound_depth_target=int(getattr(live_cfg, "p2_compound_depth_target", 5)) if live_cfg is not None else 5,
                    p2_reload_profit_share=float(getattr(live_cfg, "p2_reload_profit_share", 0.75)) if live_cfg is not None else 0.75,
                    p2_vault_lock_share=float(getattr(live_cfg, "p2_vault_lock_share", 0.25)) if live_cfg is not None else 0.25,
                    p2_min_idle_rounds_between_shots=int(getattr(live_cfg, "p2_min_idle_rounds_between_shots", 0)) if live_cfg is not None else 0,
                    p2_allowed_signals=tuple(getattr(live_cfg, "p2_sniper_allowed_signals", ("ma_cross_macd_up", "ma_cross_macd_dn"))) if live_cfg is not None else ("ma_cross_macd_up", "ma_cross_macd_dn"),
                    p2_shadow_mode=bool(getattr(live_cfg, "p2_sniper_shadow_mode", True)) if live_cfg is not None else True,
                    dynamic_target_enabled=bool(getattr(live_cfg, "dynamic_target_enabled", True)) if live_cfg is not None else True,
                    candidate_targets=tuple(getattr(live_cfg, "candidate_targets", (1.5, 1.75, 2.0, 2.25, 2.5, 3.0))) if live_cfg is not None else (1.5, 1.75, 2.0, 2.25, 2.5, 3.0),
                    lock_after_compound_step=int(getattr(live_cfg, "lock_after_compound_step", 5)) if live_cfg is not None else 5,
                    lock_profit_floor_pct=float(getattr(live_cfg, "lock_profit_floor_pct", 0.50)) if live_cfg is not None else 0.50,
                    max_24h_drawdown_pct=float(getattr(live_cfg, "max_24h_drawdown_pct", 0.25)) if live_cfg is not None else 0.25,
                )
                self.dual_panel_sniper = DualPanelExecutionEngine(cfg=_dps_cfg)
            except Exception as exc:
                logger.warning(f"⚠️ Failed to initialize DualPanelExecutionEngine: {exc}")
                self.dual_panel_sniper = None

        # Dampen-only & post-deep cold T-floor config bindings
        self.allow_upsize = bool(live_cfg.allow_upsize) if live_cfg is not None else False
        self.max_stake_multiplier = float(live_cfg.max_stake_multiplier) if live_cfg is not None else 1.0
        self.min_stake_multiplier = float(live_cfg.min_stake_multiplier) if live_cfg is not None else 0.70
        self._post_deep_cold_depth = int(live_cfg.post_deep_cold_depth) if live_cfg is not None else 5
        self._post_deep_t_min = int(live_cfg.post_deep_t_min) if live_cfg is not None else 4
        self._post_deep_t_floor_rounds = int(live_cfg.post_deep_t_floor_rounds) if live_cfg is not None else 8
        self._post_deep_t_floor_left = 0

        if nro_dynamic_t_m is None:
            nro_dynamic_t_m = bool(live_cfg.nro_dynamic_t_m) if live_cfg is not None else True
        if live_cfg is not None:
            self.t_low_cover_kappa = float(live_cfg.t_low_cover_kappa)
            self.t_low_max_unit = float(live_cfg.t_low_max_unit)
            if cfg_mgr is not None and cfg_mgr._loaded_path:
                self.base_T = int(live_cfg.base_T)
                self.base_M = int(live_cfg.base_M)
        self.nro_dynamic_t_m = nro_dynamic_t_m

        self.p_hit = float(live_cfg.baseline_hit_prob) if live_cfg is not None else 0.485
        self.q     = 1.0 - self.p_hit

        self.total_rounds    = 0
        self.current_streak  = 0
        self.streak_history  = deque(maxlen=500)
        self.class_gaps      = {k: deque(maxlen=30) for k in range(30)}
        self.last_occurrence = {k: None for k in range(30)}

        # Post-Hit / Hot Streak state tracking
        self.current_hot_streak = 0
        self.hot_streak_history = deque(maxlen=500)
        self.hot_class_gaps = {k: deque(maxlen=30) for k in range(30)}
        self.last_hot_occurrence = {k: None for k in range(30)}

        self.current_T       = self.base_T
        self.current_M       = self.base_M
        self.cooldown_factor = 0.25
        self.in_cooldown     = False
        self.cooldown_remaining = 0

        # Tier-2/Tier-3 coherent bounds (never clobbered by legacy unvalidated constants)
        self.T_ANCHOR = int(live_cfg.dynamic_T_anchor) if live_cfg is not None else 5
        self.hist_max_cold_streak = int(live_cfg.dynamic_hist_max_cold) if live_cfg is not None else HIST_MAX_COLD
        self.max_T = int(live_cfg.dynamic_T_max) if live_cfg is not None else 7
        self.min_T = int(live_cfg.dynamic_T_min) if live_cfg is not None else 2
        self.max_cooldown_rounds = int(live_cfg.max_cooldown_rounds) if live_cfg is not None else 12
        self.overload_entry_threshold = float(live_cfg.overload_entry_threshold) if live_cfg is not None else 0.85

        self.profit          = 0.0
        self.gross_loss      = 0.0
        self.session_active  = True

        self.last_signal     = "WAIT"
        self.last_reason     = "Initialising…"
        self.last_prediction = {}
        self.last_chisq      = None

        # Martingale state & sequence tracking
        self.active_bet_sequence = False
        self.martingale_step = 0
        self.martingale_start_stake = 0.0
        self.active_seq_drawdown = 0.0
        self.active_seq_actual_start_stake = 0.0
        self.active_seq_last_stake = 0.0
        self.active_seq_target_profit = 1.0
        self.active_seq_target_mult = 2.0

        # ETI x Chi-Square composite signal tracking state
        self.recent_crashes      = deque(maxlen=200)
        self.composite_history   = deque(maxlen=50)
        self.quadrant_streak     = 0
        self.last_quadrant       = None
        self.last_composite      = None

        # Intelligent Layer state
        self.intelligent_layer_active = False
        self.intelligent_layer_reason = ""
        self.stake_multiplier_override = 1.0
        self.t_target_override = None
        self.adjuster_locked = False

        # Tracking for multi-threshold crash occurrence rounds & exploitation shift signals
        self.last_crash_threshold_rounds = {1.5: 0, 2: 0, 2.5: 0, 3: 0, 5: 0, 10: 0, 20: 0, 50: 0, 100: 0, 200: 0, 250: 0, 500: 0}
        self.is_exploitation_shift = False

        # Initialize Neural Regime Optimizer
        from neural_optimizer import RealTimeNeuralOptimizer
        self.neural_optimizer = RealTimeNeuralOptimizer(base_T=self.base_T, learning_rate=0.005)

        # Initialize Pre-Cursor Pattern Mining Tracker
        from pattern_tracker import PreCursorPatternTracker
        self.feature_history = deque(maxlen=40)
        self.pattern_tracker = PreCursorPatternTracker(
            feature_dim=None,
            window_size=10,
            storage_path=str(patterns_path()),
            classes=[1.5, 2.0, 2.5, 3.0, 5.0, 10.0, 20.0, 50.0, 100.0, 200.0, 250.0, 500.0],
            min_occurrences=10
        )

        # Rolling Lead-Lag Cross-Correlation Micro-Trend Tracking
        self.lead_lag_history = deque(maxlen=200)
        self.lead_lag_correlations = deque(maxlen=100)
        self.lead_lag_trend_signal = 0.0
        self.last_lead_lag_calc_round = 0
        self.round_counter_since_calibration = 0

    def _acd_shadow_fields(self) -> Dict[str, Any]:
        st = getattr(self, "last_triangle_acd_state", None) or {}
        if not st and getattr(self, "triangle_acd", None) is not None:
            st = self.triangle_acd.get_state()
        return {
            "dyadic_tier": str(st.get("dyadic_tier", "NONE")),
            "ma20_raw_prev": float(st.get("ma20_raw_prev", 0.0) or 0.0),
            "ma20_sieve_active": bool(st.get("ma20_sieve_active", False)),
            "square_state": str(st.get("square_state", "x0")),
            "cube_distortion_prev": float(st.get("cube_distortion_prev", 0.0) or 0.0),
        }

    def get_current_window(self) -> Optional[list]:
        """Returns the last 10 normalized state feature vectors from history."""
        if not hasattr(self, "feature_history") or len(self.feature_history) < 10:
            return None
        return list(self.feature_history)[-10:]

    def get_class(self, crash: float) -> str:
        """
        Maps continuous crash multiplier to discrete VATAR class Z..P.
        """
        if crash < 1.001:
            return "Z"
        elif crash < 1.10:
            return "A"
        elif crash < 1.20:
            return "B"
        elif crash < 1.30:
            return "C"
        elif crash < 1.40:
            return "D"
        elif crash < 1.50:
            return "E"
        elif crash < 1.60:
            return "F"
        elif crash < 1.70:
            return "G"
        elif crash < 1.80:
            return "H"
        elif crash < 1.99:
            return "I"
        elif crash < 2.99:
            return "J"
        elif crash < 4.99:
            return "K"
        elif crash < 9.99:
            return "L"
        elif crash < 20.0:
            return "M"
        elif crash < 50.0:
            return "N"
        elif crash < 100.0:
            return "O"
        else:
            return "P"

    def compute_class_stats(self, crashes: list, windows: list = None) -> dict:
        """
        Computes per-class frequency ratios and statistical distribution metrics over multiple observation windows.
        Returns nested dict: {class_name: {window: {freq_ratio, mean, median, mode, std, count}}}
        """
        if windows is None:
            windows = [20, 50, 100]
        if not crashes:
            return {}
        all_classes = ["Z","A","B","C","D","E","F","G","H","I","J","K","L","M","N","O","P"]
        results = {cls: {} for cls in all_classes}
        mapped_classes = [self.get_class(c) for c in crashes]
        
        for w in windows:
            sub_crashes = crashes[-w:] if len(crashes) >= w else crashes
            sub_mapped = mapped_classes[-w:] if len(mapped_classes) >= w else mapped_classes
            total_obs = len(sub_crashes)
            if total_obs == 0:
                continue
                
            for cls in all_classes:
                cls_vals = [sub_crashes[i] for i, c_name in enumerate(sub_mapped) if c_name == cls]
                count = len(cls_vals)
                freq_ratio = count / float(total_obs)
                if count > 0:
                    mean_val = sum(cls_vals) / float(count)
                    median_val = sorted(cls_vals)[count // 2]
                    mode_val = max(set(cls_vals), key=cls_vals.count)
                    if count > 1:
                        var_val = sum((x - mean_val) ** 2 for x in cls_vals) / float(count - 1)
                        std_val = math.sqrt(var_val)
                    else:
                        std_val = 0.0
                else:
                    mean_val = 0.0
                    median_val = 0.0
                    mode_val = 0.0
                    std_val = 0.0
                    
                results[cls][w] = {
                    "freq_ratio": freq_ratio,
                    "mean": mean_val,
                    "median": median_val,
                    "mode": mode_val,
                    "std": std_val,
                    "count": count
                }
        return results

    def _load_t_regime_policy(self) -> dict:
        """Authoritative cached t_regime_policy from CockpitConfigManager (zero repeated disk I/O)."""
        if _CONFIG_MGR is not None:
            pol = _CONFIG_MGR.get_t_regime_policy()
        else:
            pol = {
                "enabled": True,
                "low_T_floor": int(getattr(self, "min_T", 2) or 2),
                "normal_floor": 4,
                "hot_floor": int(getattr(self, "min_T", 2) or 2),
                "max_step_down": 2,
                "safe_actions": ("EXPLOIT_AGGRESSIVE", "EXPLOIT_MILD", "STANDARD"),
                "unsafe_actions": ("DEFEND",),
                "safe_quadrant_substrings": ("HOT", "EQUILIBRIUM", "EXPLOIT"),
                "unsafe_quadrant_substrings": ("COLD", "DEFEND", "OVERLOAD"),
            }
        abs_min = int(getattr(self, "min_T", 2) or 2)
        pol["low_T_floor"] = max(abs_min, int(pol["low_T_floor"]))
        pol["hot_floor"] = max(abs_min, int(pol["hot_floor"]))
        pol["normal_floor"] = max(pol["low_T_floor"], int(pol["normal_floor"]))
        return pol

    def _regime_allows_low_T(self, target_t: int, pol: dict) -> tuple:
        """If target_t < normal_floor, require safe action/quadrant."""
        normal_floor = int(pol.get("normal_floor", 4))
        if target_t >= normal_floor:
            return True, "at_or_above_normal_floor"
        if not pol.get("enabled", True):
            return False, f"t_regime_policy disabled; cannot go below normal_floor={normal_floor}"
        comp = getattr(self, "last_composite", None) or {}
        action = str(comp.get("action", "STANDARD") or "STANDARD").upper()
        quad = str(comp.get("quadrant", "") or "").upper()
        unsafe_a = {str(x).upper() for x in pol.get("unsafe_actions", ())}
        safe_a = {str(x).upper() for x in pol.get("safe_actions", ())}
        if action in unsafe_a:
            return False, f"unsafe action {action} blocks T<{normal_floor}"
        for sub in pol.get("unsafe_quadrant_substrings", ()):
            if sub and sub.upper() in quad and "HOT" not in quad:
                # pure COLD / DEFEND / OVERLOAD quadrants
                if "HOT" not in quad and "EQUILIBRIUM" not in quad:
                    return False, f"unsafe quadrant {quad} blocks T<{normal_floor}"
        # Prefer explicit safe action or safe quadrant hint
        safe_q = any(sub.upper() in quad for sub in pol.get("safe_quadrant_substrings", ()) if sub)
        if action in safe_a or safe_q or action == "STANDARD":
            # STANDARD at low T only if not in hard-cold quadrant
            if action == "STANDARD" and ("COLD" in quad and "HOT" not in quad and "EQUILIBRIUM" not in quad):
                return False, f"STANDARD+{quad} blocks T<{normal_floor}"
            return True, f"safe regime action={action} quad={quad}"
        return False, f"regime action={action} quad={quad} not approved for T<{normal_floor}"

    def verify_negative_t_adjustment(self, target_t: int) -> tuple:
        """
        Allow lowering T toward strategy.min_T (config, may be 2) unless deep-cold
        evidence or regime policy forbids it. M is paired separately in adapt().
        """
        if getattr(self, "adjuster_locked", False):
            return False, "Rejection: T & M Adjuster is LOCKED."

        min_t = int(getattr(self, "min_T", 2))
        target_t = int(target_t)
        if target_t >= self.base_T:
            return True, "No negative adjustment proposed."
        if target_t < min_t:
            return False, f"Rejection: target_t {target_t} below min_T={min_t}."

        pol = self._load_t_regime_policy()
        ok_reg, reg_reason = self._regime_allows_low_T(target_t, pol)
        if not ok_reg:
            return False, f"Rejection: {reg_reason}"

        recent = list(self.streak_history)[-50:]
        deep8 = sum(1 for s in recent if s >= 8)
        deep12 = sum(1 for s in recent if s >= 12)
        class5 = sum(1 for s in recent if s == 5)
        class6 = sum(1 for s in recent if s == 6)

        if deep12 >= 1:
            return False, "Rejection: extreme tail (12+) seen in recent window."
        if deep8 >= 3:
            return False, f"Rejection: {deep8} Class-8+ colds in last 50 — keep T defensive."

        try:
            comp = getattr(self, "last_composite", None) or {}
            curr_quad = comp.get("quadrant", "Q1_NORMAL_COLD") if comp else "Q1_NORMAL_COLD"
            if hasattr(self, "neural_optimizer") and self.neural_optimizer and hasattr(self.neural_optimizer, "markov_classifier") and self.neural_optimizer.markov_classifier:
                m_probs = self.neural_optimizer.markov_classifier.get_transition_probs_from_state(curr_quad)
            else:
                m_probs = [0.25, 0.25, 0.25, 0.25]
            p_to_cold = m_probs[1] if len(m_probs) > 1 else 0.25
        except Exception:
            p_to_cold = 0.25
        if p_to_cold >= 0.55 and deep8 >= 1:
            return False, f"Rejection: strong cold transition (P={p_to_cold:.2f}) with recent depth."

        if class5 + class6 >= 4 and deep8 <= 1:
            return True, f"Approved: Class-5/6 density high ({class5}+{class6}), deep risk low. {reg_reason}"

        return True, f"Approved: insufficient deep-cold evidence to block lower T. {reg_reason}"


    def _feed_guardian(self, crash: float, ts_epoch: Optional[float] = None, gap_sec: Optional[float] = None) -> None:
        """Feed BackboneGuardian from the live betting engine (opt-in via feed_guardian).

        Without this only dashboard callbacks feed the Guardian, so STAND-DOWN never
        fires in the betting process. Uses its own monotonic index because the
        Guardian ignores indices that do not increase.
        """
        if _GUARDIAN is None or not getattr(self, "feed_guardian", False):
            return
        try:
            last = int(_GUARDIAN.get_status().get("last_round_idx", 0) or 0)
            _GUARDIAN.observe(crash, last + 1, ts_epoch=ts_epoch, gap_sec=gap_sec)
        except Exception as exc:
            logger.warning(f"Guardian feed failed: {exc}")

    def warm_start(self, crashes: list):
        """
        Warms up the engine's statistical indicators (recent_crashes, streak_history,
        class_gaps, etc.) using historical crashes without triggering decisions, settles, or logging.
        """
        self._is_warming_up = True
        try:
            self.recent_crashes.clear()
            self.streak_history.clear()
            self.current_streak = 0
            self.current_hot_streak = 0
            self.total_rounds = 0
            
            # Initialize occurrence maps
            self.last_occurrence = {k: None for k in range(30)}
            self.last_hot_occurrence = {k: None for k in range(30)}
            self.last_crash_threshold_rounds = {2: 0, 3: 0, 5: 0, 10: 0, 20: 0, 50: 0, 100: 0, 200: 0, 250: 0, 500: 0}
            for d in self.class_gaps.values():
                d.clear()
            for d in self.hot_class_gaps.values():
                d.clear()

            for past_crash in crashes[-600:]:
                self._feed_guardian(past_crash)

            # Feed crashes sequentially
            for i, crash in enumerate(crashes, start=1):
                # Record state for the round *before* the crash updates the state
                self.neural_optimizer.record_state(i, self)

                # Record feature vector for pattern sequence mining
                feat_vec = self.neural_optimizer.build_features(self)
                self.feature_history.append(feat_vec)

                # Record 10-step trajectory preceding a qualifying multiplier
                if crash >= 2.0 and len(self.feature_history) > 10:
                    preceding_window = list(self.feature_history)[-11:-1]
                    if len(preceding_window) == 10:
                        self.pattern_tracker.add_sequence(crash, preceding_window, auto_save=False)

                self.total_rounds = i
                self.recent_crashes.append(crash)
                
                # Update last crash threshold rounds
                for x in [1.5, 2, 2.5, 3, 5, 10, 20, 50, 100, 200, 250, 500]:
                    if crash >= x:
                        self.last_crash_threshold_rounds[x] = i
                
                if crash >= 2.0:
                    # Cold streak ends
                    cls = self.current_streak
                    prev = self.last_occurrence.get(cls)
                    if prev is not None:
                        self.class_gaps.setdefault(cls, deque(maxlen=30)).append(i - prev)
                    self.last_occurrence[cls] = i
                    self.streak_history.append(self.current_streak)

                    # Retrospectively train on non-leaking remaining cold rounds (end - r),
                    # weighted by 1/(cls+1) so long streaks do not dominate updates.
                    _nro_w = 1.0 / float(cls + 1)
                    for r in range(i - cls, i + 1):
                        self.neural_optimizer.process_outcome(
                            r,
                            cls,
                            remaining_cold=float(i - r),
                            streak_end_round=i,
                            p_hit=getattr(self, "p_hit", None),
                            weight=_nro_w,
                        )

                    self.current_streak = 0
                    self.current_hot_streak += 1
                else:
                    # Hot streak ends
                    hls = self.current_hot_streak
                    prev_hot = self.last_hot_occurrence.get(hls)
                    if prev_hot is not None:
                        self.hot_class_gaps.setdefault(hls, deque(maxlen=30)).append(i - prev_hot)
                    self.last_hot_occurrence[hls] = i
                    self.hot_streak_history.append(self.current_hot_streak)
                    self.current_hot_streak = 0
                    self.current_streak += 1

            # Save learned patterns once after warm-start completes
            if hasattr(self, "pattern_tracker") and self.pattern_tracker is not None:
                self.pattern_tracker.save()

            # Call adapt once to settle parameters based on the warmed up data
            self.adapt()
        finally:
            self._is_warming_up = False

    def expected_gap(self, k: int) -> float:
        return (1.0 / self.p_hit**2) * (1.0 / self.q) ** k

    def expected_hot_gap(self, k: int) -> float:
        return (1.0 / self.q**2) * (1.0 / self.p_hit) ** k

    def live_cold_gap(self, k: int) -> int:
        last = self.last_occurrence.get(k)
        return (self.total_rounds - last) if last is not None else self.total_rounds

    def live_hot_gap(self, k: int) -> int:
        last = self.last_hot_occurrence.get(k)
        return (self.total_rounds - last) if last is not None else self.total_rounds

    def get_dual_curve_anomalies(self) -> dict:
        """Analyze both cold (pre-hit) and hot (post-hit) curves for statistical anomalies."""
        cold_anomalies = {}
        hot_anomalies = {}
        
        # Check active streak lengths (classes 1 to 10)
        for k in range(1, 11):
            exp_cold = self.expected_gap(k)
            live_cold = self.live_cold_gap(k)
            ratio_cold = live_cold / exp_cold if exp_cold > 0 else 0.0
            if ratio_cold >= 3.0:
                cold_anomalies[k] = {"type": "drought", "ratio": ratio_cold, "live": live_cold, "expected": exp_cold}

            exp_hot = self.expected_hot_gap(k)
            live_hot = self.live_hot_gap(k)
            ratio_hot = live_hot / exp_hot if exp_hot > 0 else 0.0
            if ratio_hot >= 3.0:
                hot_anomalies[k] = {"type": "drought", "ratio": ratio_hot, "live": live_hot, "expected": exp_hot}
                
        return {
            "cold": cold_anomalies,
            "hot": hot_anomalies,
            "max_hot_ratio": max([a["ratio"] for a in hot_anomalies.values()]) if hot_anomalies else 0.0,
            "max_cold_ratio": max([a["ratio"] for a in cold_anomalies.values()]) if cold_anomalies else 0.0,
        }

    def median_gap(self, k: int) -> float:
        return math.log(2) * self.expected_gap(k)

    def se_ratio(self, k: int) -> float:
        gaps = self.class_gaps.get(k)
        if not gaps or len(gaps) < 2:
            return float("inf")
        arr = list(gaps)
        mean_ = sum(arr) / len(arr)
        if mean_ == 0:
            return float("inf")
        std_ = (sum((x - mean_)**2 for x in arr) / (len(arr)-1)) ** 0.5
        return (std_ / len(arr)**0.5) / mean_

    def overload_score(self) -> float:
        history_snapshot = list(self.streak_history)
        if len(history_snapshot) < 50:
            return 0.0
        obs = sum(1 for s in history_snapshot if s > self.current_T)
        exp = len(history_snapshot) * (self.q ** (self.current_T + 1))
        return (obs / max(exp, 1e-9)) - 1.0

    def chisquare_regime_test_full(self, window: int = 500, min_class_count: int = 5) -> dict:
        """
        Extended, directional chi-square regime goodness-of-fit test.
        Returns:
          - chi2, dof, p_value
          - significant: true if p_value < 0.05
          - direction: 'HOT' (deficit of long cold streaks), 'COLD' (excess of long cold streaks), or 'NEUTRAL'
          - signed_stat: positive = cold-skewed, negative = hot-skewed
          - effect_size: Cramér's V (strength of deviation)
          - residuals: per-class signed Pearson residuals (observed - expected) / sqrt(expected)
          - p_hat: MLE estimate of p over the window
          - p_hat_ci_low, p_hat_ci_high: Wilson 95% confidence interval boundaries for p
          - p_regime: classification of p_hat CI relative to baseline p_hit
        """
        recent = list(self.streak_history)[-window:]
        n = len(recent)
        if n < 50:
            return None

        from collections import Counter as _Counter
        obs_counts = _Counter(recent)
        max_k = max(obs_counts.keys()) if obs_counts else 0

        # Build bins with Cochran's rule (expected >= min_class_count)
        bins_obs, bins_exp, bin_labels = [], [], []
        tail_obs, tail_exp = 0, 0.0
        cum_p = 0.0

        for k in range(0, max_k + 1):
            p_k   = (self.q ** k) * self.p_hit
            exp_k = n * p_k
            cum_p += p_k
            if exp_k < min_class_count:
                tail_obs += obs_counts.get(k, 0)
                tail_exp += exp_k
                continue
            bins_obs.append(obs_counts.get(k, 0))
            bins_exp.append(exp_k)
            bin_labels.append(k)

        tail_exp += n * (1.0 - cum_p)
        if tail_exp >= 1.0:
            bins_obs.append(tail_obs)
            bins_exp.append(tail_exp)
            bin_labels.append('tail')

        if len(bins_obs) < 2:
            return None

        # ── Core chi-square ──────────────────────────────────────────────────────
        chi2 = sum(((o - e) ** 2) / e for o, e in zip(bins_obs, bins_exp) if e > 0)
        dof  = len(bins_obs) - 1
        p_value = self._chi2_sf(chi2, dof)

        # ── Per-class signed residuals ───────────────────────────────────────────
        residuals = {}
        for label, o, e in zip(bin_labels, bins_obs, bins_exp):
            if e > 0:
                residuals[str(label)] = round((o - e) / e**0.5, 4)

        # ── Direction ────────────────────────────────────────────────────────────
        low_resid  = sum(v for k, v in residuals.items() if k not in ('tail',) and int(k) <= 2)
        high_resid = sum(v for k, v in residuals.items() if k == 'tail' or (k not in ('tail',) and int(k) >= 3))
        signed_stat = high_resid - low_resid

        if abs(signed_stat) < 0.5:
            direction = 'NEUTRAL'
        elif signed_stat > 0:
            direction = 'COLD'
        else:
            direction = 'HOT'

        # ── Effect size: Cramér's V ──────────────────────────────────────────────
        effect_size = (chi2 / (n * max(dof, 1))) ** 0.5

        # ── Rolling p_hat (MLE from window) ──────────────────────────────────────
        total_misses = sum(k * cnt for k, cnt in obs_counts.items())
        total_rounds = n + total_misses
        p_hat = n / total_rounds if total_rounds > 0 else self.p_hit

        # Wilson 95% CI on p_hat
        z = 1.96
        denom  = 1 + z**2 / total_rounds
        centre = (p_hat + z**2 / (2 * total_rounds)) / denom
        margin = z * (p_hat*(1-p_hat)/total_rounds + z**2/(4*total_rounds**2))**0.5 / denom
        ci_low  = max(0.0, centre - margin)
        ci_high = min(1.0, centre + margin)

        if ci_low > self.p_hit:
            p_regime = 'HOT'
        elif ci_high < self.p_hit:
            p_regime = 'COLD'
        else:
            p_regime = 'NORMAL'

        return {
            "chi2":          round(chi2, 3),
            "dof":           dof,
            "p_value":       round(p_value, 5),
            "significant":   p_value < 0.05,
            "direction":     direction,
            "signed_stat":   round(signed_stat, 4),
            "effect_size":   round(effect_size, 4),
            "residuals":     residuals,
            "p_hat":         round(p_hat, 4),
            "p_hat_ci_low":  round(ci_low, 4),
            "p_hat_ci_high": round(ci_high, 4),
            "p_regime":      p_regime,
            "n_streaks":     n,
            "n_classes":     len(bins_obs),
        }

    def compute_eti(self, recent_crashes: list, window: int = 30) -> dict:
        """
        Elastic Tension Index over the last `window` rounds.
        ETI = (Expected_Hits - Actual_Hits) / Expected_Hits * 100
        Positive ETI  → cold deficit  (fewer hits than expected)
        Negative ETI  → hot surplus   (more hits than expected)
        ETI near zero → equilibrium
        """
        segment = recent_crashes[-window:]
        n = len(segment)
        if n == 0:
            return {"eti": 0.0, "phase": "EQUILIBRIUM", "actual_hits": 0,
                    "expected": 0.0, "tension_pct": 0.0}

        actual   = sum(1 for c in segment if c >= 2.0)
        expected = n * self.p_hit

        eti = (expected - actual) / expected * 100 if expected > 0 else 0.0

        # Phase classification using 1-sigma bands
        sigma = (n * self.p_hit * self.q) ** 0.5
        sigma_pct = sigma / expected * 100 if expected > 0 else 0.0

        if eti > sigma_pct:
            phase = 'COLD'
        elif eti < -sigma_pct:
            phase = 'HOT'
        else:
            phase = 'EQUILIBRIUM'

        return {
            "eti":         round(eti, 2),
            "phase":       phase,
            "actual_hits": actual,
            "expected":    round(expected, 2),
            "sigma_pct":   round(sigma_pct, 2),
            "tension_pct": round(min(100.0, max(-100.0, eti)), 2),
            "n_rounds":    n,
        }

    def eti_multi_window(self, recent_crashes: list) -> dict:
        """
        ETI computed at three distinct timescales to analyze transition dynamics.
        """
        short  = self.compute_eti(recent_crashes, window=15)
        medium = self.compute_eti(recent_crashes, window=30)
        long_  = self.compute_eti(recent_crashes, window=60)

        phases = [short["phase"], medium["phase"], long_["phase"]]

        trend_sequence = {
            ('HOT',  'HOT',  'HOT'):          'ENTRENCHED_HOT',
            ('COLD', 'COLD', 'COLD'):         'ENTRENCHED_COLD',
            ('HOT',  'HOT',  'EQUILIBRIUM'):  'HOT_BUILDING',
            ('HOT',  'HOT',  'COLD'):         'TRANSITIONING_HOT',
            ('HOT',  'EQUILIBRIUM', 'COLD'):  'COLD_FADING',
            ('COLD', 'COLD', 'EQUILIBRIUM'):  'COLD_BUILDING',
            ('COLD', 'EQUILIBRIUM', 'HOT'):   'HOT_FADING',
            ('EQUILIBRIUM', 'EQUILIBRIUM', 'EQUILIBRIUM'): 'STABLE',
        }
        trend = trend_sequence.get(tuple(phases), 'MIXED')

        return {
            "short":   short,
            "medium":  medium,
            "long":    long_,
            "trend":   trend,
            "phases":  phases,
        }

    def composite_regime_signal(self, recent_crashes: list, eti_window: int = 30) -> dict:
        """
        Calculates the complete dual-curve ETI × Chi-Square composite signal.
        Enforces a 200-streak gate for exploitation to ensure CI is narrow enough.
        """
        eti_result  = self.compute_eti(recent_crashes, eti_window)
        chisq_result = self.chisquare_regime_test_full()

        eti_phase   = eti_result.get("phase", "EQUILIBRIUM")
        chisq_sig   = chisq_result.get("significant", False) if chisq_result else False
        chisq_dir   = chisq_result.get("direction", "NEUTRAL") if chisq_result else "NEUTRAL"
        p_regime    = chisq_result.get("p_regime", "NORMAL") if chisq_result else "NORMAL"
        effect_size = chisq_result.get("effect_size", 0.0) if chisq_result else 0.0
        p_value     = chisq_result.get("p_value", 1.0) if chisq_result else 1.0
        p_hat       = chisq_result.get("p_hat", self.p_hit) if chisq_result else self.p_hit

        n_streaks   = len(self.streak_history)
        enough_data = n_streaks >= 30

        # Quadrant classification
        if eti_phase == 'COLD' and not chisq_sig:
            quadrant = 'Q1_NORMAL_COLD'
            action   = 'STANDARD'
            t_adj    = 0
            stake_m  = 1.0
            label    = '❄️ Normal Cold Variance'
            reason   = 'Cold deficit within expected geometric variance. Memoryless. No adjustment.'

        elif eti_phase == 'COLD' and chisq_sig:
            quadrant = 'Q2_CONFIRMED_COLD_SHIFT'
            action   = 'DEFEND'
            t_adj    = +1
            stake_m  = max(0.5, round(1.0 - effect_size * 2.0, 3))
            label    = '🔴 Confirmed Cold Regime Shift'
            reason   = (f'χ² significant (p={p_value:.4f}) + cold deficit. '
                        f'p_hat={p_hat:.4f} < baseline 0.483. '
                        f'Raise T, reduce exposure.')

        elif eti_phase in ('HOT', 'EQUILIBRIUM') and not chisq_sig:
            quadrant = 'Q3_NORMAL_HOT'
            if enough_data and eti_phase == 'HOT':
                action   = 'EXPLOIT_MILD'
                t_adj    = -1
                eti_mag  = abs(eti_result.get("eti", 0.0))
                stake_m  = min(1.5, round(1.0 + (eti_mag / 100.0) * 1.5, 3))
                label    = '🟡 Normal Hot Variance — Mild Exploit'
                reason   = (f'Hot surplus within expected variance. ETI={eti_result.get("eti",0):.1f}%. '
                            f'Lowering T by 1, stake ×{stake_m:.2f}.')
            else:
                action   = 'STANDARD'
                t_adj    = 0
                stake_m  = 1.0
                label    = '⚖️ Dynamic Equilibrium'
                reason   = 'Perfect balance on baseline. No adjustments.'

        else:  # ETI HOT/EQUIL + chisq_sig
            if enough_data and chisq_dir == 'HOT':
                quadrant = 'Q4_CONFIRMED_HOT_SHIFT'
                action   = 'EXPLOIT_AGGRESSIVE'
                t_adj    = -1
                stake_m  = 1.5
                label    = '🟢 Confirmed Hot Regime Shift — Aggressive Exploit'
                reason   = (f'χ² significant (p={p_value:.4f}) + hot surplus. '
                            f'p_hat={p_hat:.4f} > 0.483 confirmed. '
                            f'Maximum exploitation: T-1, stake ×1.5.')
            else:
                quadrant = 'Q1_NORMAL_COLD'
                action   = 'STANDARD'
                t_adj    = 0
                stake_m  = 1.0
                label    = '⚖️ Dynamic Equilibrium'
                reason   = 'Baseline stable. Exploitation gated/held.'

        # ── Signal strength (0.0 → 1.0) ──────────────────────────────────────────
        chisq_strength = 1.0 - p_value
        eti_strength   = min(1.0, abs(eti_result.get("eti", 0.0)) / 50.0)
        signal_strength = (chisq_strength * 0.70 + eti_strength * 0.30)

        return {
            "quadrant":       quadrant,
            "action":         action,
            "label":          label,
            "reason":         reason,
            "t_adjustment":   t_adj,
            "stake_mult":     round(stake_m, 3),
            "signal_strength": round(signal_strength, 4),
            "eti":            eti_result,
            "chisq":          chisq_result,
            "enough_data":    enough_data,
        }

    def select_secondary_panel_cashout(self, min_target: float = 1.5, max_target: Optional[float] = None, regime_action: Optional[str] = None) -> float:
        """
        Scores & ranks candidate multiplier targets [min_target, max_target] by assimilating:
          1. Causal SHTC telemetry (`gap_z`, `gap_pct`, `km_hazard`, `reliability_weight`)
             through `_SIGNAL_CALIBRATOR` (which locks uncalibrated SHTC timing weights to
             0.00 via its OOS Kill-Switch unless walk-forward FDR + EV lift is proven),
          2. Pre-Cursor Pattern Mining prototype similarity & probability,
          3. Empirical historical accuracy, and
          4. BackboneGuardian posture ceilings & exposure scaling (`NORMAL/CAUTIOUS/DEFENSIVE/STAND-DOWN`).
        """
        thresholds = [1.5, 2.0, 2.5, 3.0, 5.0, 10.0, 20.0, 50.0, 100.0, 200.0, 250.0, 500.0]

        comp = self.last_composite or {}
        action = regime_action or comp.get("action", "STANDARD")

        # Pull causal Guardian status & SHTC microstructure snapshot
        g_stat = _GUARDIAN.get_status() if _GUARDIAN is not None else {"posture": "NORMAL", "exposure_mult": 1.0, "cap_mult": 1.0}
        g_posture = str(g_stat.get("posture", "NORMAL"))

        shtc_feats = None
        if _SHTC is not None:
            try:
                shtc_feats = _SHTC.extract_causal_signal_features(
                    thresholds=thresholds,
                    vol_valid=bool(_SHTC_SYNC_STATE.get("vol_valid", True)),
                    vol_rel_chg=float(_SHTC_SYNC_STATE.get("vol_rel_chg", 0.0)),
                    player_rel_chg=float(_SHTC_SYNC_STATE.get("player_rel_chg", 0.0)),
                )
            except Exception:
                shtc_feats = None

        # Determine ceiling threshold based on regime intensity + Guardian posture + Wave/Sub-2x gate
        if action == "EXPLOIT_AGGRESSIVE":
            regime_ceiling = 5.0
        elif action == "EXPLOIT_MILD":
            regime_ceiling = 3.0
        elif action == "DEFEND":
            regime_ceiling = 1.5
        else:
            regime_ceiling = 2.0

        wave_phase = str((shtc_feats or {}).get("wave_phase", "EQUILIBRIUM"))
        if _CONFIG_MGR is not None:
            dyn_ceil = float(_CONFIG_MGR.live.secondary_target_ceiling)
            sec_min_cfg = float(_CONFIG_MGR.live.sec_target_min)
            sec_max_cfg = float(_CONFIG_MGR.live.sec_target_max)
            regime_ceiling = min(regime_ceiling, dyn_ceil, sec_max_cfg)
            min_target = max(min_target, sec_min_cfg)
        elif wave_phase in ("SUB2X_GRIND", "POST_OUTAGE_REWARM"):
            regime_ceiling = min(regime_ceiling, 2.0)

        if g_posture == POSTURE_STAND_DOWN or g_posture == "DEFENSIVE":
            regime_ceiling = min(regime_ceiling, 1.5)
        elif g_posture == "CAUTIOUS":
            regime_ceiling = min(regime_ceiling, 2.0)

        eff_max = min(regime_ceiling, max_target) if max_target is not None else regime_ceiling
        eff_min = min_target if min_target is not None else 1.5
        if max_target is not None and max_target > regime_ceiling and g_posture == "NORMAL" and wave_phase not in ("SUB2X_GRIND", "POST_OUTAGE_REWARM"):
            eff_max = max_target

        cache_key = (eff_min, eff_max, action, g_posture, wave_phase)
        cached_data = getattr(self, "_sec_target_cache", None)
        if cached_data is not None:
            last_round, last_key, last_target = cached_data
            if last_key == cache_key and (self.total_rounds - last_round < 5) and not getattr(self, "_is_backtesting", False):
                return float(last_target)

        valid_thresholds = [x for x in thresholds if eff_min - 1e-4 <= x <= eff_max + 1e-4]
        if not valid_thresholds:
            valid_thresholds = [min(thresholds, key=lambda x: abs(x - eff_min))]

        # Query Pre-Cursor Pattern Mining Intelligence Layer
        pattern_advice = None
        pattern_probs = {}
        pattern_scores = {}
        if hasattr(self, "pattern_tracker") and self.pattern_tracker is not None:
            cur_window = self.get_current_window()
            if cur_window is not None:
                pattern_advice = self.pattern_tracker.get_best_target_advice(
                    cur_window,
                    regime_action=action,
                    min_target=eff_min,
                    max_target=eff_max,
                )
                try:
                    pattern_probs = self.pattern_tracker.compute_class_probabilities(cur_window)
                    pattern_scores = self.pattern_tracker.get_all_scores(cur_window)
                except Exception:
                    pass

        tri_feats = _TRIANGLE_SHADOW.get_snapshot() if _TRIANGLE_SHADOW is not None else None
        self.last_panel2_shadow = tri_feats

        # Score each candidate through CausalSignalCalibrator (SHTC + Pattern + Triangle + Guardian)
        candidate_composite_scores = {}
        candidate_breakdowns = {}
        for c in valid_thresholds:
            c_prob = pattern_probs.get(c, 1.0 / max(1, len(valid_thresholds)))
            c_sim = pattern_scores.get(c, {}).get("similarity", 0.50) if pattern_scores else 0.50
            hist_wr = pattern_scores.get(c, {}).get("details", {}).get("historical_win_rate", 0.50) if pattern_scores else 0.50

            if _SIGNAL_CALIBRATOR is not None:
                scored = _SIGNAL_CALIBRATOR.score_candidate_target(
                    target=c,
                    shtc_features=shtc_feats,
                    guardian_status=g_stat,
                    pattern_sim=c_sim,
                    pattern_prob=c_prob,
                    hist_accuracy=hist_wr,
                    triangle_features=tri_feats,
                )
                candidate_composite_scores[c] = float(scored["total_score"])
                candidate_breakdowns[c] = scored
            else:
                score_pattern = 0.60 * c_sim + 0.40 * min(1.0, c_prob * 2.5)
                candidate_composite_scores[c] = 0.60 * score_pattern + 0.40 * min(1.0, hist_wr)

        self.last_target_ranking = candidate_breakdowns

        # Temperature-softmax distribution over calibrated candidate scores
        temperature = 0.15
        max_s = max(candidate_composite_scores.values()) if candidate_composite_scores else 1.0
        exp_scores = {c: math.exp((s - max_s) / temperature) for c, s in candidate_composite_scores.items()}
        sum_exp = sum(exp_scores.values()) or 1.0
        prob_dist = {c: exp_scores[c] / sum_exp for c in exp_scores}

        sorted_candidates = sorted(candidate_composite_scores.keys(), key=lambda x: candidate_composite_scores[x], reverse=True)
        best_threshold = sorted_candidates[0]
        if prob_dist.get(best_threshold, 0.0) < 0.45 and not getattr(self, "_is_backtesting", False):
            r_val = random.random()
            cum = 0.0
            for c, p in prob_dist.items():
                cum += p
                if r_val <= cum:
                    best_threshold = c
                    break

        if pattern_advice and pattern_advice.get("advised", False) and g_posture not in (POSTURE_STAND_DOWN, "DEFENSIVE"):
            adv_target = pattern_advice.get("target_class")
            if adv_target in valid_thresholds or (adv_target and eff_min - 1e-4 <= adv_target <= eff_max + 1e-4):
                best_threshold = adv_target

        final_target = float(best_threshold)
        self._sec_target_cache = (self.total_rounds, cache_key, final_target)
        return final_target

    def select_conservative_secondary_target(self, min_target: float = 1.5, max_target: Optional[float] = None, regime_action: Optional[str] = None) -> float:
        """Alias for select_secondary_panel_cashout with regime-adaptive bounds."""
        return self.select_secondary_panel_cashout(min_target=min_target, max_target=max_target, regime_action=regime_action)

    def chisquare_regime_test(self, window: int = 500, min_class_count: int = 5):
        recent = list(self.streak_history)[-window:]
        n = len(recent)
        if n < 50:
            return None

        from collections import Counter as _Counter
        obs_counts = _Counter(recent)
        max_k = max(obs_counts.keys()) if obs_counts else 0

        bins_obs, bins_exp = [], []
        cum_p = 0.0
        tail_obs = 0
        tail_exp_total = 0.0
        for k in range(0, max_k + 1):
            p_k = (self.q ** k) * self.p_hit
            exp_k = n * p_k
            cum_p += p_k
            if exp_k < min_class_count:
                tail_obs += obs_counts.get(k, 0)
                tail_exp_total += exp_k
                continue
            bins_obs.append(obs_counts.get(k, 0))
            bins_exp.append(exp_k)

        tail_exp_total += n * (1.0 - cum_p)
        if tail_exp_total >= 1.0:
            bins_obs.append(tail_obs)
            bins_exp.append(tail_exp_total)

        if len(bins_obs) < 2:
            return None

        chi2 = sum(((o - e) ** 2) / e for o, e in zip(bins_obs, bins_exp) if e > 0)
        dof = len(bins_obs) - 1

        p_value = self._chi2_sf(chi2, dof)

        return {
            "chi2": round(chi2, 3),
            "dof": dof,
            "p_value": round(p_value, 5),
            "significant": p_value < 0.05,
            "n_classes_tested": len(bins_obs),
            "n_streaks": n,
        }

    @staticmethod
    def _chi2_sf(x: float, k: int) -> float:
        if x <= 0 or k <= 0:
            return 1.0
        a = k / 2.0
        xx = x / 2.0
        if xx < a + 1.0:
            term = 1.0 / a
            total = term
            n_ = a
            for _ in range(200):
                n_ += 1.0
                term *= xx / n_
                total += term
                if abs(term) < abs(total) * 1e-12:
                    break
            gln = math.lgamma(a)
            P = total * math.exp(-xx + a * math.log(xx) - gln)
            return max(0.0, min(1.0, 1.0 - P))
        else:
            tiny = 1e-300
            b = xx + 1.0 - a
            c = b
            d = 1.0 / b
            h = d
            for i in range(1, 200):
                an_ = -i * (i - a)
                b += 2.0
                d = an_ * d + b
                if abs(d) < tiny:
                    d = tiny
                c = b + an_ / c
                if abs(c) < tiny:
                    c = tiny
                d = 1.0 / d
                delta = d * c
                h *= delta
                if abs(delta - 1.0) < 1e-12:
                    break
            gln = math.lgamma(a)
            Q = math.exp(-xx + a * math.log(xx) - gln) * h
            return max(0.0, min(1.0, Q))

    def cluster_warning(self) -> bool:
        for k in range(self.current_T + 1, min(20, self.current_T + 8)):
            gaps = self.class_gaps.get(k)
            if not gaps or len(gaps) < 3:
                continue
            arr = list(gaps)
            mean_ = sum(arr) / len(arr)
            std_  = (sum((x - mean_)**2 for x in arr) / len(arr)) ** 0.5
            if std_ == 0:
                continue
            current_gap = (self.total_rounds - (self.last_occurrence.get(k) or self.total_rounds))
            if current_gap < mean_ - std_:
                return True
        return False


    def evaluate_low_t_unit_ok(self, balance: float = None) -> bool:
        """R1: True if bankroll can fund T<=2 at economic floor unit with full M cover."""
        try:
            bal = float(balance if balance is not None else getattr(self, "current_balance", 0.0) or 0.0)
            if _CONFIG_MGR is not None:
                hist = max(int(getattr(self, "hist_max_cold_streak", 15) or 15), int(_CONFIG_MGR.live.dynamic_hist_max_cold))
                floor_u = float(_CONFIG_MGR.live.t2_unit_floor)
                kappa = float(_CONFIG_MGR.live.t2_cover_kappa)
                frac = float(_CONFIG_MGR.live.t2_max_balance_frac)
            else:
                hist = int(getattr(self, "hist_max_cold_streak", 15) or 15)
                floor_u, kappa, frac = 5.0, 1.05, 0.85
            T = 2
            M = max(6, hist - T + 1)  # 14+
            need = floor_u * ((2 ** M) - 1) * kappa
            ok = bal * frac >= need
            self._low_t_unit_ok = bool(ok)
            return bool(ok)
        except Exception:
            self._low_t_unit_ok = False
            return False

    def se_pause(self) -> bool:
        _, thr = self.COOLDOWN_PARAMS.get(min(self.current_T, 10), (0.65, 0.30))
        if _CONFIG_MGR is not None:
            thr = thr * float(_CONFIG_MGR.live.se_pause_thr_mult)
        gaps = self.class_gaps.get(self.current_T)
        if not gaps or len(gaps) < 3:
            return False

        comp = getattr(self, "last_composite", None)
        if comp and isinstance(comp, dict):
            action = comp.get("action", "")
            sig_strength = float(comp.get("signal_strength", 0.5) or 0.5)
            if action in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE"):
                thr = thr + (0.05 + 0.08 * sig_strength)
            elif action == "DEFENSE":
                thr = max(0.15, thr - (0.03 + 0.04 * sig_strength))

        return self.se_ratio(self.current_T) > thr

    def compute_dynamic_T(self) -> int:
        """
        T-Intelligence v3 — wave-, session-, & sub-2x-cycle-aware defender.
        Returns integer T in [min_T, max_T].
        """
        live_anchor = int(_CONFIG_MGR.live.dynamic_T_anchor) if _CONFIG_MGR is not None else int(getattr(self, "T_ANCHOR", 5))
        self.T_ANCHOR = live_anchor
        anchor = live_anchor
        base = int(getattr(self, "base_T", anchor) or anchor)
        min_t = int(_CONFIG_MGR.live.dynamic_T_min) if _CONFIG_MGR is not None else int(getattr(self, "min_T", 2))
        max_t = int(_CONFIG_MGR.live.dynamic_T_max) if _CONFIG_MGR is not None else int(getattr(self, "max_T", 7))
        # Prefer anchor as the neutral center when base was scaled too high (7–9)
        neutral = min(base, anchor) if base > anchor + 1 else base
        neutral = max(min_t, min(max_t, neutral if neutral else anchor))

        recent = list(self.streak_history)[-60:]
        n = max(1, len(recent))
        c5 = sum(1 for s in recent if s == 5)
        c6 = sum(1 for s in recent if s == 6)
        c7 = sum(1 for s in recent if s == 7)
        deep8 = sum(1 for s in recent if s >= 8)
        deep10 = sum(1 for s in recent if s >= 10)
        deep12 = sum(1 for s in recent if s >= 12)
        max_recent = max(recent) if recent else 0

        # Composite / ETI context (soft only)
        comp = getattr(self, "last_composite", None) or {}
        action = str(comp.get("action", "STANDARD") or "STANDARD")
        try:
            eti_val = float(comp.get("eti_value", 0.0) or 0.0)
        except Exception:
            eti_val = 0.0
        try:
            if hasattr(self, "neural_optimizer") and self.neural_optimizer:
                nn_t_adj, _, disparity = self.neural_optimizer.get_optimal_adjustment(self)
            else:
                nn_t_adj, disparity = 0, 0.0
        except Exception:
            nn_t_adj, disparity = 0, 0.0
        try:
            disparity = float(disparity)
        except Exception:
            disparity = 0.0

        T = neutral
        reasons = []

        # --- A. FACTUAL DEEP-COLD DEFENSE (raise only when evidence is strong) ---
        if deep12 >= 1 or max_recent >= 12 or self.current_streak >= 12:
            T = min(max_t, max(T, neutral + 2))
            reasons.append(f"extreme-tail defense → T={T}")
        elif deep10 >= 2 or deep8 >= 4:
            T = min(max_t, max(T, neutral + 2))
            reasons.append(f"dense deep-cold (8+/10+) → T={T}")
        elif deep8 >= 2 or deep10 >= 1:
            T = min(max_t, max(T, neutral + 1))
            reasons.append(f"elevated depth → T={T}")
        # Active streak already past anchor: nudge T up so we don't enter mid-danger
        elif self.current_streak >= max(neutral + 2, 7) and not self.active_bet_sequence:
            T = min(max_t, max(T, self.current_streak))  # wait for break or match streak
            # but never above max_t; if streak is 8 and max 7, stay at 7 and fire at 7
            T = min(max_t, T)
            reasons.append(f"active streak {self.current_streak} alignment → T={T}")

        # --- B. CLASS-5 PRECURSOR EXPLOIT (lower T — safe profit windows) ---
        # Observation: class-5 colds occur often before rare larger depths.
        # High c5/c6 density with low deep8 → safe to operate at anchor or below.
        elif (c5 + c6) >= max(3, n // 8) and deep8 <= 1 and deep10 == 0:
            try:
                _pol = self._load_t_regime_policy()
                _step = max(1, int(_pol.get("max_step_down", 2) or 2))
                _prefer_t4 = bool(_pol.get("prefer_t4_before_t2", True))
                _nfloor = max(min_t, int(_pol.get("normal_floor", 4) or 4))
            except Exception:
                _step, _prefer_t4, _nfloor = 1, True, 4
            if _prefer_t4 and neutral > _nfloor:
                proposed = max(_nfloor, neutral - 1)
            else:
                proposed = max(min_t, neutral - _step)
            is_valid, rej = self.verify_negative_t_adjustment(proposed)
            if is_valid:
                T = proposed
                reasons.append(f"Class-5/6 density exploit ({c5}+{c6}) → T={T}")
            else:
                proposed1 = max(min_t, neutral - 1)
                is_valid1, rej1 = self.verify_negative_t_adjustment(proposed1)
                if is_valid1:
                    T = proposed1
                    reasons.append(f"Class-5/6 soft ({c5}+{c6}) → T={T}")
                else:
                    T = neutral
                    reasons.append(f"Class-5 signal held at anchor ({rej})")

        # --- C. HOT / EXPLOIT REGIME (soft lower) ---
        # Negative remaining-cold residual (< 0) = fewer cold rounds remaining than IID baseline (HOT)
        elif action in ("EXPLOIT_AGGRESSIVE", "EXPLOIT_MILD") or disparity < -0.35 or eti_val < -15.0:
            # R2: prefer T=4 (one step from anchor) over T=2 unless low-T capital OK
            try:
                _pol = self._load_t_regime_policy()
                _step = max(1, min(2, int(_pol.get("max_step_down", 1) or 1)))  # default 1 step
                _floor = max(min_t, int(_pol.get("hot_floor", min_t) or min_t))
                _normal = max(_floor, int(_pol.get("normal_floor", 4) or 4))
            except Exception:
                _step, _floor, _normal = 1, min_t, max(min_t, 4)
            candidates = []
            # Always prefer normal_floor first (T≈4) for economic mass
            candidates.append(max(min_t, min(_normal, neutral)))
            candidates.append(max(min_t, neutral - 1))
            # T=2 / hot_floor only when post-deep ban clear AND capital allows low-T unit
            _post_ban = int(getattr(self, "_post_deep_t_floor_left", 0) or 0) > 0
            _cap_ok = bool(getattr(self, "_low_t_unit_ok", False))
            if (not _post_ban) and _cap_ok and (
                action in ("EXPLOIT_AGGRESSIVE", "EXPLOIT_MILD") or disparity < -0.50 or eti_val < -20.0
            ):
                candidates.append(_floor)
            candidates.append(max(min_t, neutral - _step))
            candidates.append(max(min_t, neutral - 1))
            # unique preserve order
            seen = set()
            ordered = []
            for c in candidates:
                c = int(max(min_t, min(max_t, c)))
                if c not in seen:
                    seen.add(c)
                    ordered.append(c)
            chosen = None
            last_rej = ""
            for proposed in ordered:
                is_valid, rej = self.verify_negative_t_adjustment(proposed)
                if is_valid:
                    chosen = proposed
                    last_rej = rej
                    break
                last_rej = rej
            if chosen is not None:
                T = chosen
                reasons.append(f"hot/exploit regime → T={T}")
            else:
                T = neutral
                reasons.append(f"exploit blocked ({last_rej})")

        # --- D. MILD DEFENSE from disparity only if already seeing depth ---
        # Positive remaining-cold residual (> 0) = more cold rounds remaining than IID baseline (COLD)
        elif (action == "DEFEND" or disparity > 0.50) and deep8 >= 1:
            T = min(max_t, neutral + 1)
            reasons.append(f"defend+depth → T={T}")

        # --- E. Soft NRO nudge (±1 max), still evidence-gated for lowers ---
        else:
            if nn_t_adj <= -1:
                proposed = max(min_t, neutral - 1)
                is_valid, rej = self.verify_negative_t_adjustment(proposed)
                T = proposed if is_valid else neutral
                reasons.append(f"NRO lower → T={T}" if is_valid else f"NRO lower rejected")
            elif nn_t_adj >= 1 and deep8 >= 1:
                T = min(max_t, neutral + 1)
                reasons.append(f"NRO raise with depth → T={T}")
            else:
                T = neutral
                reasons.append(f"anchor hold T={T}")

        # Final clamp & DeepColdRadar / CONTINUITY_GUARD T-defense
        cfg_m = self._cfg()
        dc_st = getattr(self, "last_deep_cold_status", None) or (
            self.deep_cold_radar.get_status() if getattr(self, "deep_cold_radar", None) is not None else {}
        )
        dc_bump = int(dc_st.get("recommended_T_bump", 0) or 0)
        if dc_bump > 0:
            T = min(max_t, max(int(T), neutral + dc_bump))
            reasons.append(f"DeepColdRadar({dc_st.get('warning_level', 'ELEVATED')}) → T={T}")
        dc_floor = int(dc_st.get("recommended_T_floor", 0) or 0)
        if dc_floor > 0:
            cg_t = min(max_t, max(base, dc_floor))
            if T < cg_t:
                T = cg_t
                reasons.append(f"ContinuityGuard → T={T} (warm {dc_st.get('warm_start_rounds', 0)}/10)")

        T = max(min_t, min(max_t, int(T)))
        # Rolling 24h Drawdown Brake: clamp T >= max(5, neutral) when trailing 24h PnL retraces >25%
        try:
            _prot_st = getattr(self, "last_protection_state", None) or {}
            _brake_on = bool(_prot_st.get("rolling_24h_drawdown_brake_active", False))
            _brake_cfg = bool(getattr(cfg_m.live, "rolling_24h_drawdown_brake_enabled", True)) if cfg_m is not None else True
            if _brake_on and _brake_cfg:
                _brake_t = min(max_t, max(5, neutral))
                if T < _brake_t:
                    T = _brake_t
                    reasons.append(f"Rolling24hBrake → T={T}")
        except Exception:
            pass
        # R5: after deep cold, ban T<=3 for N rounds (keep T>=4 profitable grind)
        try:
            _pdl = int(getattr(self, "_post_deep_t_floor_left", 0) or 0)
            _pfloor = int(getattr(self, "_post_deep_t_min", 4) or 4)
            if _pdl > 0 and T < _pfloor:
                T = min(max_t, max(int(T), _pfloor))
                reasons.append(f"post-deep T floor → T={T} ({_pdl}r left)")
        except Exception:
            pass

        self.intelligent_layer_active = T != neutral or bool(reasons)
        self.intelligent_layer_reason = (
            f"T-Intel v3: {'; '.join(reasons) if reasons else 'anchor'} "
            f"| c5={c5} c6={c6} d8={deep8} d10={deep10} d12={deep12} "
            f"| neutral={neutral} final={T}"
        )
        return T


    def adapt(self):
        # 0. Enforce Lock State if adjuster_locked is True
        if getattr(self, "adjuster_locked", False):
            self.current_T = self.base_T
            self.current_M = self.base_M
            self.intelligent_layer_active = False
            self.intelligent_layer_reason = f"T & M Adjuster is LOCKED by user command (T={self.base_T}, M={self.base_M})."
            return

        # CRITICAL: Never rewrite T/M mid-martingale — shrinking M aborts live sequences
        if getattr(self, "active_bet_sequence", False):
            seq_M = int(getattr(self, "active_seq_M", 0) or 0)
            if seq_M >= 1:
                self.current_M = seq_M
            self.intelligent_layer_active = True
            self.intelligent_layer_reason = (
                f"Sequence LOCK active: T={getattr(self, 'current_T', self.base_T)} "
                f"M={self.current_M} frozen (step={getattr(self, 'martingale_step', 0)})"
            )
            return

        # Initialize default overrides
        self.intelligent_layer_active = False
        self.intelligent_layer_reason = ""
        self.stake_multiplier_override = 1.0
        self.t_target_override = None

        if not getattr(self, "nro_dynamic_t_m", True):
            self.current_T = self.base_T
            self.current_M = self.base_M
            return

        # Compute multi-factor dynamic T
        self.current_T = self.compute_dynamic_T()

        # Sync anchored dynamic hist_max_cold_streak from Tier-2 config & DeepColdRadar (never shrink below 15)
        dc_obs_max = int((getattr(self, "last_deep_cold_status", None) or {}).get("obs_max_cold", 15) or 15)
        if _CONFIG_MGR is not None:
            self.hist_max_cold_streak = max(
                int(getattr(self, "hist_max_cold_streak", 15) or 15),
                int(_CONFIG_MGR.live.dynamic_hist_max_cold),
                dc_obs_max,
            )
            self.overload_entry_threshold = float(_CONFIG_MGR.live.overload_entry_threshold)
            self.max_cooldown_rounds = int(_CONFIG_MGR.live.max_cooldown_rounds)
        else:
            self.hist_max_cold_streak = max(int(getattr(self, "hist_max_cold_streak", 15) or 15), dc_obs_max)

        HIST_MAX_COLD = int(getattr(self, "hist_max_cold_streak", 15))
        bal_hint = float(getattr(self, "current_balance", 0.0) or 0.0)
        if getattr(self, "protection_ledger", None) is not None and bal_hint > 0.0:
            riskable_hint, _ = self.protection_ledger.get_riskable_balance(bal_hint)
        else:
            riskable_hint = bal_hint
        base_u_hint = max(1.0, float(getattr(self, "min_stake", 1.0) or 1.0))
        if resolve_adaptive_m_ceiling is not None and riskable_hint > 0.0:
            paired_M, _ = resolve_adaptive_m_ceiling(
                balance=riskable_hint,
                unit=base_u_hint,
                obs_max_cold=HIST_MAX_COLD,
                T_entry=int(self.current_T),
                prioritize_m16=bool(_CONFIG_MGR.live.prioritize_m16_enabled) if _CONFIG_MGR is not None else True,
                m_default=int(_CONFIG_MGR.live.m_target_default) if _CONFIG_MGR is not None else 16,
                extend_17_18=bool(_CONFIG_MGR.live.m_extend_to_17_18_enabled) if _CONFIG_MGR is not None else True,
                buffer_steps=int(_CONFIG_MGR.live.m_extend_buffer_steps) if _CONFIG_MGR is not None else 2,
                retained_cushion=0.0,
                min_cover_base=6,
                max_wallet_balance=bal_hint,
            )
        else:
            paired_M = max(6, min(HIST_MAX_COLD, max(6, HIST_MAX_COLD - int(self.current_T) + 1)))
        self.current_M = int(paired_M)

        if self.current_T > self.base_T:
            min_sm = float(_CONFIG_MGR.live.min_stake_multiplier) if _CONFIG_MGR is not None else float(getattr(self, "min_stake_multiplier", 0.70))
            self.stake_multiplier_override = max(min_sm, 0.70 if (self.current_T - self.base_T >= 2) else 0.80)
        elif self.current_T < self.base_T:
            allow_up = bool(_CONFIG_MGR.live.allow_upsize) if _CONFIG_MGR is not None else bool(getattr(self, "allow_upsize", False))
            max_sm = float(_CONFIG_MGR.live.max_stake_multiplier) if _CONFIG_MGR is not None else float(getattr(self, "max_stake_multiplier", 1.0))
            if allow_up:
                self.stake_multiplier_override = min(max_sm, 1.25 if (self.base_T - self.current_T >= 1) else 1.15)
            else:
                self.stake_multiplier_override = min(1.0, max_sm)
        else:
            self.stake_multiplier_override = 1.0

        self.intelligent_layer_reason = (
            (self.intelligent_layer_reason + " | " if self.intelligent_layer_reason else "")
            + f"T/M pair T={self.current_T}→M={self.current_M} (cover {self.current_T + self.current_M} ≥ {HIST_MAX_COLD})"
        )

        # Cooldown adjustments
        cf_default, _ = self.COOLDOWN_PARAMS.get(min(self.current_T, 10), (0.65, 0.30))
        comp = self.last_composite or {}
        action = comp.get("action", "STANDARD")
        if action == "DEFEND":
            self.cooldown_factor = min(0.85, cf_default + 0.10)
        elif action in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE"):
            self.cooldown_factor = max(0.45, cf_default - 0.05)
        else:
            self.cooldown_factor = cf_default

    def observe(self, crash: float, round_no: int, player_count=None, total_win=None,
                total_bets: Optional[float] = None,
                ts_epoch: Optional[float] = None, gap_sec: Optional[float] = None):
        self._feed_guardian(crash, ts_epoch=ts_epoch, gap_sec=gap_sec)

        # 1. Record pre-outcome NRO state strictly BEFORE round_no's crash updates any observer.
        self.neural_optimizer.record_state(round_no, self)

        # Reuse the recorded pre-outcome feature vector (avoids mutating _class_stats_prev twice per round).
        feat_vec = self.neural_optimizer.unsettled_rounds.get(int(round_no))
        if feat_vec is None:
            feat_vec = self.neural_optimizer.build_features(self)
        self.feature_history.append(list(feat_vec))

        # 2. Update moving averages & round-keyed threshold heads with round_no's settled crash.
        self.neural_optimizer.update_moving_averages(player_count, total_win, crash, round_no=int(round_no))

        # If a qualifying crash multiplier occurred and we have enough preceding history, record trajectory
        if crash >= 2.0 and len(self.feature_history) > 10:
            preceding_window = list(self.feature_history)[-11:-1]
            if len(preceding_window) == 10:
                self.pattern_tracker.add_sequence(crash, preceding_window)

        # 2. Update states with the current round's crash first so we are completely up-to-date
        self.total_rounds = round_no
        self.recent_crashes.append(crash)
        if int(getattr(self, "_post_deep_t_floor_left", 0) or 0) > 0:
            self._post_deep_t_floor_left = max(0, int(self._post_deep_t_floor_left) - 1)

        # Update DeepColdRadar continuously (unpooled 12+ tracking + CONTINUITY_GUARD)
        self._last_obs_ts_epoch = ts_epoch
        if getattr(self, "deep_cold_radar", None) is not None:
            try:
                self.last_deep_cold_status = self.deep_cold_radar.observe(
                    crash, round_no, ts_epoch=ts_epoch, gap_sec=gap_sec
                )
                if _DEEP_COLD_RADAR is not None and not getattr(self, "_is_backtesting", False):
                    _DEEP_COLD_RADAR.observe(crash, round_no, ts_epoch=ts_epoch, gap_sec=gap_sec)
                self.pause_sidecars = bool(self.last_deep_cold_status.get("pause_sidecars", False))
                if (
                    bool(self.last_deep_cold_status.get("continuity_guard_active", False))
                    and int(self.last_deep_cold_status.get("warm_start_rounds", 0) or 0) == 1
                    and not getattr(self, "active_bet_sequence", False)
                ):
                    self.current_streak = 0
                dc_max = int(self.last_deep_cold_status.get("obs_max_cold", 15) or 15)
                if dc_max > int(getattr(self, "hist_max_cold_streak", 15) or 15):
                    self.hist_max_cold_streak = dc_max
            except Exception:
                pass

        # Settle shadow X12 sequence if tracking in shadow mode before causal ACD update
        _sh_seq = getattr(self, "_shadow_x12_seq", None)
        if _sh_seq is not None:
            _sh_bet = float(_sh_seq.get("pending_bet", 0.0) or 0.0)
            if _sh_bet > 0.0:
                _sh_spent = float(_sh_seq.get("spent", 0.0) or 0.0) + _sh_bet
                _sh_seq["spent"] = _sh_spent
                _sh_step = int(_sh_seq.get("step", 0) or 0) + 1
                _sh_seq["step"] = _sh_step
                if crash >= 2.0:
                    _sh_gross = _sh_bet * 2.0
                    if getattr(self, "shadow_event_logger", None) is not None:
                        self.shadow_event_logger.log_event(
                            "x12_close",
                            payload={
                                "shadow": True,
                                "won": True,
                                "steps_taken": _sh_step,
                                "cum_seq_spent_kes": round(_sh_spent, 2),
                                "gross_payout_kes": round(_sh_gross, 2),
                                "net_cycle_pnl_kes": round(_sh_gross - _sh_spent, 2),
                                "reason": "SHADOW_CYCLE_WIN",
                                **self._acd_shadow_fields(),
                            },
                            ts_epoch=ts_epoch,
                            round_idx=round_no,
                        )
                    self._shadow_x12_seq = None
                elif _sh_step >= int(_sh_seq.get("M", 7) or 7):
                    if getattr(self, "shadow_event_logger", None) is not None:
                        self.shadow_event_logger.log_event(
                            "x12_close",
                            payload={
                                "shadow": True,
                                "won": False,
                                "steps_taken": _sh_step,
                                "cum_seq_spent_kes": round(_sh_spent, 2),
                                "gross_payout_kes": 0.0,
                                "net_cycle_pnl_kes": round(-_sh_spent, 2),
                                "reason": "SHADOW_DEPTH_CEILING",
                                **self._acd_shadow_fields(),
                            },
                            ts_epoch=ts_epoch,
                            round_idx=round_no,
                        )
                    self._shadow_x12_seq = None
                else:
                    _sh_seq["pending_bet"] = 0.0

        # Strictly causal (< t) Triangle ACD regime update
        if getattr(self, "triangle_acd", None) is not None and bool(getattr(self, "triangle_acd_enabled", True)):
            try:
                self.last_triangle_acd_state = self.triangle_acd.observe(
                    crash,
                    round_no,
                    ts_epoch=ts_epoch,
                    gap_sec=gap_sec,
                    deep_cold_status=getattr(self, "last_deep_cold_status", None),
                )
                if (
                    bool(self.last_triangle_acd_state.get("continuity_guard_active", False))
                    and int(self.last_triangle_acd_state.get("warm_start_rounds", 0) or 0) == 1
                    and not getattr(self, "active_bet_sequence", False)
                ):
                    self.current_streak = 0
            except Exception:
                pass

        # Strictly causal (<= t-1) Dual-Panel P2 Sniper shadow tracker
        if getattr(self, "dual_panel_sniper", None) is not None:
            try:
                _dps_dec, _dps_set = self.dual_panel_sniper.step_round(
                    crash,
                    ts_epoch=ts_epoch,
                    total_bets=total_bets,
                    player_count=player_count,
                )
                self.last_dual_panel_sniper_state = {
                    "p1_target_mult": float(self.dual_panel_sniper.cfg.p1_target_mult),
                    "p1_vault_kes": round(float(self.dual_panel_sniper.p1_vault_kes), 2),
                    "p1_realized_pnl": round(float(self.dual_panel_sniper.p1_realized_pnl), 2),
                    "p2_state": _dps_set.get("p2_state"),
                    "p2_compound_step": _dps_set.get("p2_compound_step"),
                    "p2_vault_kes": round(float(self.dual_panel_sniper.p2_vault_kes), 2),
                    "p2_realized_pnl": round(float(self.dual_panel_sniper.p2_realized_pnl), 2),
                    "last_decision": _dps_dec,
                }
            except Exception:
                pass

        # Update last crash threshold rounds
        if not hasattr(self, "last_crash_threshold_rounds"):
            self.last_crash_threshold_rounds = {1.5: 0, 2: 0, 2.5: 0, 3: 0, 5: 0, 10: 0, 20: 0, 50: 0, 100: 0, 200: 0, 250: 0, 500: 0}
        for x in [1.5, 2, 2.5, 3, 5, 10, 20, 50, 100, 200, 250, 500]:
            if crash >= x:
                self.last_crash_threshold_rounds[x] = round_no

        # Per-row volume telemetry for shadow triangle scoring (falls back to _SHTC_SYNC_STATE only if total_win is omitted)
        row_v_ok = bool(_SHTC_SYNC_STATE.get("vol_valid", True))
        _sync_chg = float(_SHTC_SYNC_STATE.get("vol_rel_chg", 0.0) or 0.0)
        row_v_dir = 1 if _sync_chg > 0 else (-1 if _sync_chg < 0 else 0)
        if total_win is not None:
            try:
                tw_f = float(total_win)
            except (TypeError, ValueError):
                tw_f = 0.0
            row_v_ok = math.isfinite(tw_f) and tw_f > 0.0
            prev_v_ok = bool(getattr(self, "_last_obs_vol_valid", False))
            prev_v_val = float(getattr(self, "_last_obs_bets_vol", 0.0) or 0.0)
            if row_v_ok and prev_v_ok and prev_v_val > 0.0:
                row_v_dir = 1 if tw_f > prev_v_val else (-1 if tw_f < prev_v_val else 0)
            else:
                row_v_dir = 0
            self._last_obs_vol_valid = row_v_ok
            self._last_obs_bets_vol = tw_f if row_v_ok else 0.0

        if _TRIANGLE_SHADOW is not None and not getattr(self, "_is_backtesting", False):
            try:
                _g_st = _GUARDIAN.get_status() if _GUARDIAN is not None else None
                _w_ph = str((_CONFIG_MGR.wave_tracker.get_state() if _CONFIG_MGR is not None else {}).get("phase", "EQUILIBRIUM"))
                _ks_lk = not bool(_SIGNAL_CALIBRATOR.shtc_signal_active) if _SIGNAL_CALIBRATOR is not None else True
                self.last_panel2_shadow = _TRIANGLE_SHADOW.observe_and_score(
                    crash=crash,
                    round_idx=round_no,
                    vol_valid=row_v_ok,
                    vol_dir=row_v_dir,
                    guardian_status=_g_st,
                    wave_phase=_w_ph,
                    kill_switch_locked=_ks_lk,
                )
            except Exception:
                pass

        if crash >= 2.0:
            # Cold streak ends! Record length.
            cls = self.current_streak
            deep_thr = int(_CONFIG_MGR.live.post_deep_cold_depth) if _CONFIG_MGR is not None else int(getattr(self, "_post_deep_cold_depth", 5) or 5)
            deep_rounds = int(_CONFIG_MGR.live.post_deep_t_floor_rounds) if _CONFIG_MGR is not None else int(getattr(self, "_post_deep_t_floor_rounds", 8) or 8)
            if _CONFIG_MGR is not None:
                self._post_deep_t_min = int(_CONFIG_MGR.live.post_deep_t_min)
            if cls >= deep_thr:
                self._post_deep_t_floor_left = max(int(getattr(self, "_post_deep_t_floor_left", 0) or 0), deep_rounds)

            self.neural_optimizer.track_hot_regime_metrics(self, crash, ended_cold_streak=cls)
            prev = self.last_occurrence.get(cls)
            if prev is not None:
                self.class_gaps.setdefault(cls, deque(maxlen=30)).append(round_no - prev)
            self.last_occurrence[cls] = round_no
            self.streak_history.append(self.current_streak)

            # Retrospectively train on non-leaking remaining cold rounds (end - r),
            # weighted by 1/(cls+1) so long streaks do not dominate updates.
            _nro_w = 1.0 / float(cls + 1)
            for r in range(round_no - cls, round_no + 1):
                self.neural_optimizer.process_outcome(
                    r,
                    cls,
                    remaining_cold=float(round_no - r),
                    streak_end_round=round_no,
                    p_hit=getattr(self, "p_hit", None),
                    weight=_nro_w,
                )

            self.current_streak = 0

            # Hot streak continues!
            self.current_hot_streak += 1
        else:
            # Hot streak ends! Record length.
            hls = self.current_hot_streak
            self.neural_optimizer.track_hot_regime_metrics(self, crash, ended_hot_streak=hls)
            prev_hot = self.last_hot_occurrence.get(hls)
            if prev_hot is not None:
                self.hot_class_gaps.setdefault(hls, deque(maxlen=30)).append(round_no - prev_hot)
            self.last_hot_occurrence[hls] = round_no
            self.hot_streak_history.append(self.current_hot_streak)
            self.current_hot_streak = 0

            # Cold streak continues!
            self.current_streak += 1

        if self.in_cooldown:
            self.cooldown_remaining -= 1
            if self.cooldown_remaining <= 0:
                self.in_cooldown = False

        # Update composite quadrant streak/persistence
        prev_action = None
        if self.last_composite is not None:
            prev_action = self.last_composite.get("action")

        comp = self.composite_regime_signal(list(self.recent_crashes))
        quadrant = comp["quadrant"]
        if quadrant == self.last_quadrant:
            self.quadrant_streak += 1
        else:
            self.quadrant_streak = 1
            self.last_quadrant = quadrant

        comp["persistence"] = self.quadrant_streak
        persistence_mult = min(3.0, 1.0 + (self.quadrant_streak - 1) * 0.5)
        comp["persistence_mult"] = round(persistence_mult, 2)
        self.last_composite = comp

        current_action = comp.get("action")
        self.is_exploitation_shift = (
            prev_action not in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE") and
            current_action in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE")
        )

        # Update lead-lag cross-correlation buffer
        if player_count is not None or total_win is not None:
            self.update_lead_lag_data({
                "crash_multiplier": crash,
                "total_win_peak_kes": float(total_win or 0.0),
                "player_count_peak": float(player_count or 0.0)
            })
            self.compute_lead_lag_signal(lag=2)

        # Trigger dynamic capital & solvency re-calibration every 50 rounds
        self.round_counter_since_calibration = getattr(self, "round_counter_since_calibration", 0) + 1
        if self.round_counter_since_calibration >= 50:
            self.round_counter_since_calibration = 0
            self.auto_calibrate_capital()

        # Settle parameters on every single round end for continuous optimization
        self.adapt()

        # 2. Decide for the UPCOMING round now that we have updated our states
        sig, stake, reason = self.decide()

        # Return the up-to-date decision for logging/settlement
        return sig, stake, reason

    def decide(self):
        ol   = self.overload_score()
        cl   = self.cluster_warning()
        sp   = self.se_pause()
        mgap = self.median_gap(self.current_T)
        max_cd = int(getattr(self, "max_cooldown_rounds", 12))
        cooldown_rounds = min(max_cd, max(3, int(self.current_T)))

        # Get composite signal
        recent_list = list(self.recent_crashes)
        comp = self.last_composite
        if comp is None:
            comp = self.composite_regime_signal(recent_list)
            self.last_composite = comp

        quadrant = comp["quadrant"]
        action = comp["action"]
        stake_mult = comp["stake_mult"]
        chisq_sig = comp["chisq"]["significant"] if comp["chisq"] else False
        chisq_p = comp["chisq"]["p_value"] if comp["chisq"] else None

        self.last_prediction = {
            "round_id":   self.total_rounds,
            "T":          self.current_T,
            "M":          self.current_M,
            "streak":     self.current_streak,
            "mean_gap":   round(self.expected_gap(self.current_T), 2),
            "median_gap": round(mgap, 2),
            "cooldown":   cooldown_rounds,
            "overload":   round(ol, 4),
            "cluster":    int(cl),
            "se_pause":   int(sp),
            "chisq_p":    chisq_p,
            "chisq_sig":  int(chisq_sig),
        }

        # ── Martingale Active Sequence (MUST respect frozen depth + Pre-Step Stop-Loss & Net-Pos Guard) ──
        cfg_m = self._cfg()
        if self.active_bet_sequence:
            actual_start = getattr(self, "active_seq_actual_start_stake", 0.0) or self.martingale_start_stake
            if not actual_start or actual_start <= 0:
                actual_start = float(getattr(self, "martingale_start_stake", 0.0) or getattr(self, "base_unit", 1.0) or 1.0)
            prev_final = float(getattr(self, "active_seq_last_stake", 0.0) or 0.0)
            base_double = round(actual_start * (2 ** self.martingale_step), 2)
            injected_double = round(prev_final * 2.0, 2) if (self.martingale_step > 0 and prev_final > 0.0) else 0.0
            doubling_stake = max(base_double, injected_double)
            seq_drawdown = float(getattr(self, "active_seq_drawdown", 0.0) or 0.0)
            target_p = float(getattr(self, "active_seq_target_profit", max(1.0, float(getattr(self, "base_unit", 1.0) or 1.0))))
            target_mult = float(getattr(self, "active_seq_target_mult", 2.0) or 2.0)
            min_st = float(getattr(self, "min_stake", 1.0) or 1.0)
            int_only = bool(getattr(self, "integer_stakes_only", True))
            req_net_pos = bool(cfg_m.live.require_net_positive_step_recovery) if cfg_m is not None else True
            pure_surplus_only = bool(cfg_m.live.enforce_pure_surplus_vault_split) if cfg_m is not None else True
            if compute_loss_free_step_stake is not None:
                final_stake = compute_loss_free_step_stake(
                    cum_seq_spent=seq_drawdown,
                    nominal_stake=doubling_stake,
                    target_mult=target_mult,
                    min_target_profit=max(min_st, target_p),
                    min_stake=min_st,
                    integer_stakes_only=int_only,
                    require_net_positive=req_net_pos,
                )
            else:
                edge_m = max(0.05, target_mult - 1.0)
                recovery_full = float(math.ceil((seq_drawdown + max(1.0, target_p)) / edge_m))
                final_stake = max(doubling_stake, recovery_full)
            balance = getattr(self, "current_balance", 10000.0)
            raw_bal = float(balance if balance is not None else 10000.0)
            riskable_bal = raw_bal
            if getattr(self, "protection_ledger", None) is not None and raw_bal > 0.0:
                riskable_bal, prot_info = self.protection_ledger.get_riskable_balance(raw_bal)
                self.last_protection_state = prot_info

            # Frozen sequence depth only — never follow live current_M shrink
            seq_M = int(getattr(self, "active_seq_M", 0) or 0)
            if seq_M < 1:
                seq_M = max(1, int(getattr(self, "current_M", 10) or 10))
                self.active_seq_M = seq_M
            self.current_M = seq_M

            def _abort_active_sequence(reason_msg: str, x12_close_reason: str = "ABORTED") -> Tuple[str, float, str]:
                was_x12 = bool(getattr(self, "active_seq_is_x12", False))
                steps_done = int(getattr(self, "martingale_step", 0) or 0)
                if seq_drawdown > 0.0 and getattr(self, "protection_ledger", None) is not None:
                    self.last_protection_state = self.protection_ledger.record_cycle_settlement(
                        gross_win_payout=0.0,
                        cum_seq_spent=seq_drawdown,
                        ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                        enforce_pure_surplus_split=pure_surplus_only,
                        cumulative_session_pnl=float(getattr(self, "profit", 0.0) or 0.0),
                    )
                    self._emit_shield_ledger(round_no=getattr(self, "total_rounds", None), snap=self.last_protection_state)
                if was_x12 and getattr(self, "shadow_event_logger", None) is not None:
                    self.shadow_event_logger.log_event(
                        "x12_close",
                        payload={
                            "shadow": False,
                            "won": False,
                            "steps_taken": steps_done,
                            "cum_seq_spent_kes": round(seq_drawdown, 2),
                            "gross_payout_kes": 0.0,
                            "net_cycle_pnl_kes": round(-seq_drawdown, 2),
                            "reason": x12_close_reason,
                            **self._acd_shadow_fields(),
                        },
                        ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                        round_idx=getattr(self, "total_rounds", None),
                    )
                if was_x12 and getattr(self, "triangle_acd", None) is not None:
                    self.triangle_acd.record_x12_outcome(False)
                self.active_bet_sequence = False
                self.active_seq_is_x12 = False
                self.active_seq_locked_cap = 0.0
                self.martingale_step = 0
                self.martingale_start_stake = 0.0
                self.active_seq_drawdown = 0.0
                self.active_seq_actual_start_stake = 0.0
                self.active_seq_last_stake = 0.0
                self.active_seq_M = 0
                self.current_streak = 0
                self.in_cooldown = True
                max_cd = int(getattr(self, "max_cooldown_rounds", 12))
                self.cooldown_remaining = min(max_cd, max(5, int(self.current_T)))
                self.last_signal = "WAIT"
                self.last_reason = reason_msg
                return self.last_signal, 0.0, self.last_reason

            if bool(getattr(self, "active_seq_is_x12", False)) and getattr(self, "triangle_acd", None) is not None:
                exit_early, exit_reason = self.triangle_acd.should_exit_open_x12(
                    getattr(self, "last_deep_cold_status", None)
                )
                if exit_early:
                    return _abort_active_sequence(
                        f"🛑 [Triangle ACD {exit_reason}] Closed open X12 sequence cleanly before step {self.martingale_step + 1}/{seq_M}.",
                        x12_close_reason=exit_reason,
                    )

            if self.martingale_step >= seq_M:
                return _abort_active_sequence(
                    f"🛑 [Martingale Depth Exhausted] Sequence reached frozen maximum depth M={seq_M}. "
                    f"Sequence terminated to protect remaining capital.",
                    x12_close_reason="DEPTH_CEILING_REACHED",
                )

            # Pre-Step Solvency & Stop-Loss Guard: cum_seq_spent + s_k <= min(riskable, |max_daily_loss|, cartridge_budget)
            prior_session_dd = max(0.0, -(float(getattr(self, "profit", 0.0) or 0.0) + seq_drawdown))
            mdl_raw = abs(float(getattr(self, "max_daily_loss", getattr(self, "stop_loss", -8500.0)) or 0.0))
            eff_daily_cap = max(0.0, mdl_raw - prior_session_dd) if mdl_raw > 0.0 else 0.0
            cart_budget = float(getattr(self, "cartridge_budget_kes", 0.0) or 0.0)
            locked_cap = float(getattr(self, "active_seq_locked_cap", 0.0) or 0.0)
            eff_cart_budget = (
                min(cart_budget, locked_cap)
                if (cart_budget > 0.0 and locked_cap > 0.0)
                else (locked_cap if locked_cap > 0.0 else cart_budget)
            )
            if mdl_raw > 0.0 and eff_daily_cap <= 1e-6:
                if getattr(self, "shadow_event_logger", None) is not None:
                    self.shadow_event_logger.log_event(
                        "solvency_guard_trip",
                        payload={
                            "is_x12": bool(getattr(self, "active_seq_is_x12", False)),
                            "step": self.martingale_step + 1,
                            "req_stake_kes": round(final_stake, 2),
                            "projected_kes": round(seq_drawdown + final_stake, 2),
                            "step_limit_kes": 0.0,
                            "equity_kes": round(raw_bal, 2),
                            "reason": "DAILY_LOSS_BUDGET_EXHAUSTED",
                        },
                        ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                        round_idx=getattr(self, "total_rounds", None),
                    )
                return _abort_active_sequence(
                    f"🛑 [Pre-Step Solvency & Stop-Loss Guard] Remaining daily loss budget exhausted "
                    f"(prior_dd={prior_session_dd:.2f} KES >= limit={mdl_raw:.2f} KES). Aborted BEFORE submission.",
                    x12_close_reason="DAILY_LOSS_BUDGET_EXHAUSTED",
                )
            if check_pre_step_solvency_and_stop_loss is not None:
                sol_ok, proj_spend, step_lim, sol_msg = check_pre_step_solvency_and_stop_loss(
                    cum_seq_spent=seq_drawdown,
                    step_stake=final_stake,
                    riskable_balance=riskable_bal,
                    max_daily_loss=eff_daily_cap if mdl_raw > 0.0 else None,
                    cartridge_budget_kes=eff_cart_budget if eff_cart_budget > 0.0 else None,
                )
            else:
                cum_limits: List[float] = []
                if mdl_raw > 0.0:
                    cum_limits.append(eff_daily_cap)
                if eff_cart_budget > 0.0:
                    cum_limits.append(eff_cart_budget)
                cum_lim = min(cum_limits) if cum_limits else (seq_drawdown + max(0.0, riskable_bal))
                step_lim = min(max(0.0, riskable_bal), max(0.0, cum_lim - seq_drawdown))
                proj_spend = seq_drawdown + final_stake
                sol_ok = (final_stake > 0.0) and (final_stake <= step_lim + 1e-6)
                sol_msg = "PRE_STEP_STOP_LOSS_GUARD" if not sol_ok else "STEP_SOLVENT"

            wallet_tight = (balance is not None) and (raw_bal < final_stake or raw_bal - final_stake < 5.0)
            if (not sol_ok) or wallet_tight:
                # Only allow compressed stake if it ALSO clears step_lim, raw_bal - 5.0, AND guarantees strict net-positive win
                cap_headroom = max(0.0, min(step_lim, raw_bal - 5.0))
                compressed_stake = (
                    max(min_st, float(math.floor(cap_headroom)))
                    if int_only
                    else max(min_st, float(math.floor(cap_headroom * 100.0) / 100.0))
                ) if cap_headroom >= min_st else 0.0
                net_if_win = (compressed_stake * max(0.05, target_mult - 1.0)) - seq_drawdown
                if (
                    compressed_stake >= min_st
                    and compressed_stake <= step_lim + 1e-6
                    and raw_bal >= compressed_stake
                    and compressed_stake >= doubling_stake
                    and (net_if_win > 0.0 if req_net_pos else net_if_win >= 0.0)
                ):
                    final_stake = min(final_stake, compressed_stake)
                    if bool(getattr(self, "active_seq_is_x12", False)) and getattr(self, "shadow_event_logger", None) is not None:
                        self.shadow_event_logger.log_event(
                            "x12_step",
                            payload={
                                "shadow": False,
                                "step": self.martingale_step + 1,
                                "M": seq_M,
                                "step_stake_kes": round(final_stake, 2),
                                "cum_seq_spent_kes": round(seq_drawdown, 2),
                                "regime_state": str((getattr(self, "last_triangle_acd_state", None) or {}).get("regime_state", _TRI_STATE_X1_X2)),
                                **self._acd_shadow_fields(),
                            },
                            ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                            round_idx=getattr(self, "total_rounds", None),
                        )
                    self.last_signal = "BET"
                    self.last_stake = final_stake
                    self.last_reason = (
                        f"Martingale Step {self.martingale_step + 1}/{seq_M} | "
                        f"Stake: {final_stake:.2f} (cap-compressed net+{net_if_win:.2f}, sequence CONTINUES) | "
                        f"Frozen M={seq_M}"
                    )
                    return self.last_signal, final_stake, self.last_reason

                if getattr(self, "shadow_event_logger", None) is not None:
                    self.shadow_event_logger.log_event(
                        "solvency_guard_trip",
                        payload={
                            "is_x12": bool(getattr(self, "active_seq_is_x12", False)),
                            "step": self.martingale_step + 1,
                            "req_stake_kes": round(final_stake, 2),
                            "projected_kes": round(proj_spend, 2),
                            "step_limit_kes": round(step_lim, 2),
                            "equity_kes": round(raw_bal, 2),
                            "reason": sol_msg,
                        },
                        ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                        round_idx=getattr(self, "total_rounds", None),
                    )
                return _abort_active_sequence(
                    f"🛑 [Pre-Step Solvency & Stop-Loss Guard] Step {self.martingale_step + 1}/{seq_M} stake {final_stake:.2f} KES "
                    f"(step_limit={step_lim:.2f} KES, projected={proj_spend:.2f} KES, bal={raw_bal:.2f} KES, {sol_msg}). "
                    f"Aborted BEFORE submission to guarantee zero stop-loss overshoot & zero net-loss wins.",
                    x12_close_reason=f"PRE_STEP_GUARD({sol_msg})",
                )

            if bool(getattr(self, "active_seq_is_x12", False)) and getattr(self, "shadow_event_logger", None) is not None:
                self.shadow_event_logger.log_event(
                    "x12_step",
                    payload={
                        "shadow": False,
                        "step": self.martingale_step + 1,
                        "M": seq_M,
                        "step_stake_kes": round(final_stake, 2),
                        "cum_seq_spent_kes": round(seq_drawdown, 2),
                        "regime_state": str((getattr(self, "last_triangle_acd_state", None) or {}).get("regime_state", _TRI_STATE_X1_X2)),
                        **self._acd_shadow_fields(),
                    },
                    ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                    round_idx=getattr(self, "total_rounds", None),
                )

            # Pre-Bet Intelligent Network & Datalink Gate (Continuation Step)
            if _NET_GUARDIAN is not None and not getattr(self, "_is_backtesting", False):
                try:
                    _ng_gate = _NET_GUARDIAN.evaluate_execution_gate(
                        is_mid_sequence=True,
                        bet_confirmed_in_flight=False,
                    )
                    if not _ng_gate.get("allow_live_bet", True):
                        self.last_signal = "WAIT"
                        self.last_reason = f"📡 [{_ng_gate.get('posture', 'NET_CAUTIOUS')}] {_ng_gate.get('reason', 'Unstable internet')}"
                        return self.last_signal, 0.0, self.last_reason
                except Exception:
                    pass

            self.last_signal = "BET"
            _x12_tag = " [Triangle ACD X12]" if bool(getattr(self, "active_seq_is_x12", False)) else ""
            self.last_reason = (f"Martingale Step {self.martingale_step + 1}/{self.current_M}{_x12_tag} "
                                f"| Stake: {final_stake:.2f} (Start: {actual_start:.2f}, DD: {seq_drawdown:.2f}) "
                                f"| Streak: {self.current_streak}")
            return self.last_signal, final_stake, self.last_reason

        if not self.session_active:
            self.last_signal = "STOP"
            self.last_reason = "Session ended (profit target or stop-loss hit)"
            return self.last_signal, 0.0, self.last_reason

        if self.profit >= self.profit_target or self.profit <= self.stop_loss:
            self.session_active = False
            self.last_signal = "STOP"
            self.last_reason = "Profit target / stop-loss reached"
            return self.last_signal, 0.0, self.last_reason

        # ── Advisor checks (Only apply when starting a new sequence) ──
        try:
            self.evaluate_low_t_unit_ok(getattr(self, "current_balance", None))
        except Exception:
            pass
        if getattr(self, "pure_martingale", False):
            pass
        else:
            # Pre-Bet Intelligent Network & Datalink Gate (New Sequence Entry)
            if _NET_GUARDIAN is not None and not getattr(self, "_is_backtesting", False):
                try:
                    _ng_gate = _NET_GUARDIAN.evaluate_execution_gate(
                        is_mid_sequence=False,
                        bet_confirmed_in_flight=False,
                    )
                    if not _ng_gate.get("allow_live_bet", True):
                        self.last_signal = "WAIT"
                        self.last_reason = f"📡 [{_ng_gate.get('posture', 'NET_CAUTIOUS')}] {_ng_gate.get('reason', 'Unstable internet')}"
                        return self.last_signal, 0.0, self.last_reason
                except Exception:
                    pass

            # Autonomous Backbone Change-Point Defense: freeze new sequence starts on STAND-DOWN
            if _GUARDIAN is not None:
                try:
                    g_stat = _GUARDIAN.get_status()
                    if g_stat.get("posture") == POSTURE_STAND_DOWN and self.current_streak < self.current_T + 2:
                        self.last_signal = "WAIT"
                        self.last_reason = (
                            f"🛡️ [Backbone Guardian STAND-DOWN] {g_stat.get('reason', 'Structural drift detected')} — "
                            f"revalidating ({g_stat.get('clean_streak', 0)}/{g_stat.get('revalidation_target', 120)})"
                        )
                        return self.last_signal, 0.0, self.last_reason
                except Exception:
                    pass

            if action == "DEFEND":
                if self.current_streak < self.current_T:
                    self.last_signal = "WAIT"
                    self.last_reason = f"Confirmed COLD Regime Shift (p={chisq_p:.4f}) — protecting capital"
                    return self.last_signal, 0.0, self.last_reason

            # Legacy class-8 overload gate is decoupled by default (telemetry only; 0 live overrides)
            if not bool(getattr(self, "decouple_legacy_overload_gate", True)):
                ol_thr = float(cfg_m.live.overload_entry_threshold) if cfg_m is not None else float(getattr(self, "overload_entry_threshold", 0.85))
                if (ol > ol_thr or cl) and self.current_streak < self.current_T:
                    _soft_ol = bool(cfg_m.live.overload_soft_near_t) if cfg_m is not None else True
                    _ssm = float(cfg_m.live.overload_soft_size_mult) if cfg_m is not None else 0.90
                    _margin = int(cfg_m.live.overload_soft_streak_margin) if cfg_m is not None else 2
                    _near = max(0, int(self.current_T) - _margin)
                    if _soft_ol and int(self.current_streak) >= _near:
                        self._se_soft_size_mult = min(
                            float(getattr(self, "_se_soft_size_mult", 1.0) or 1.0),
                            max(0.80, min(0.95, _ssm)),
                        )
                    else:
                        self.last_signal = "WAIT"
                        self.last_reason = f"High-risk regime (overload={ol:.2f}, cluster={cl}, thr={ol_thr:.2f})"
                        return self.last_signal, 0.0, self.last_reason

            if sp and self.current_streak < self.current_T:
                _near = max(0, int(self.current_T) - 2)
                if int(self.current_streak) >= _near:
                    _ssm = float(cfg_m.live.se_soft_size_mult) if cfg_m is not None else 0.90
                    self._se_soft_size_mult = min(
                        float(getattr(self, "_se_soft_size_mult", 1.0) or 1.0),
                        max(0.80, min(0.95, _ssm)),
                    )
                else:
                    self.last_signal = "WAIT"
                    self.last_reason = f"SE/mean too high for class {self.current_T} — estimate unreliable"
                    return self.last_signal, 0.0, self.last_reason

            if self.in_cooldown:
                self.last_signal = "WAIT"
                self.last_reason = f"Cooldown: {self.cooldown_remaining} rounds remaining"
                return self.last_signal, 0.0, self.last_reason

        # ── Triangle ACD Causal Climb Entry (`STATE_X1_X2`) / 72h Shadow Tracker ──
        if (
            getattr(self, "triangle_acd", None) is not None
            and bool(getattr(self, "triangle_acd_enabled", True))
            and not getattr(self, "pure_martingale", False)
        ):
            _tri_raw_bal = float(getattr(self, "current_balance", 10000.0) or 0.0)
            _tri_riskable = _tri_raw_bal
            if getattr(self, "protection_ledger", None) is not None and _tri_raw_bal > 0.0:
                if self.protection_ledger.initial_principal <= 0.0:
                    self.protection_ledger.initial_principal = float(getattr(self, "initial_session_balance", None) or _tri_raw_bal)
                _tri_riskable, _tri_prot = self.protection_ledger.get_riskable_balance(_tri_raw_bal)
                self.last_protection_state = _tri_prot
            _tri_mdl = abs(float(getattr(self, "max_daily_loss", getattr(self, "stop_loss", -8500.0)) or 0.0))
            _tri_prior_loss = max(0.0, -float(getattr(self, "profit", 0.0) or 0.0))
            _tri_eff_daily = max(0.0, _tri_mdl - _tri_prior_loss) if _tri_mdl > 0.0 else None

            if getattr(self, "_shadow_x12_seq", None) is not None and bool(getattr(self, "triangle_acd_shadow_mode", True)):
                _sh_seq = self._shadow_x12_seq
                _exit_sh, _exit_sh_reason = self.triangle_acd.should_exit_open_x12(getattr(self, "last_deep_cold_status", None))
                if _exit_sh:
                    if getattr(self, "shadow_event_logger", None) is not None:
                        self.shadow_event_logger.log_event(
                            "x12_close",
                            payload={
                                "shadow": True,
                                "won": False,
                                "steps_taken": int(_sh_seq.get("step", 0) or 0),
                                "cum_seq_spent_kes": round(float(_sh_seq.get("spent", 0.0) or 0.0), 2),
                                "gross_payout_kes": 0.0,
                                "net_cycle_pnl_kes": round(-float(_sh_seq.get("spent", 0.0) or 0.0), 2),
                                "reason": f"SHADOW_{_exit_sh_reason}",
                                **self._acd_shadow_fields(),
                            },
                            ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                            round_idx=getattr(self, "total_rounds", None),
                        )
                    self._shadow_x12_seq = None
                else:
                    _sh_step = int(_sh_seq.get("step", 0) or 0)
                    _sh_spent = float(_sh_seq.get("spent", 0.0) or 0.0)
                    _sh_u = float(_sh_seq.get("unit", 2.0) or 2.0)
                    _sh_M = int(_sh_seq.get("M", 7) or 7)
                    _sh_cap = float(_sh_seq.get("locked_cap", 0.0) or 0.0)
                    _sh_bet = _sh_u * float(2 ** _sh_step)
                    if _sh_spent + _sh_bet <= _sh_cap + 1e-6 and _tri_raw_bal >= _sh_bet:
                        _sh_seq["pending_bet"] = _sh_bet
                        if getattr(self, "shadow_event_logger", None) is not None:
                            self.shadow_event_logger.log_event(
                                "x12_step",
                                payload={
                                    "shadow": True,
                                    "step": _sh_step + 1,
                                    "M": _sh_M,
                                    "step_stake_kes": round(_sh_bet, 2),
                                    "cum_seq_spent_kes": round(_sh_spent, 2),
                                    "regime_state": str((getattr(self, "last_triangle_acd_state", None) or {}).get("regime_state", _TRI_STATE_X1_X2)),
                                    **self._acd_shadow_fields(),
                                },
                                ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                                round_idx=getattr(self, "total_rounds", None),
                            )
                    else:
                        if getattr(self, "shadow_event_logger", None) is not None:
                            self.shadow_event_logger.log_event(
                                "solvency_guard_trip",
                                payload={
                                    "shadow": True,
                                    "is_x12": True,
                                    "step": _sh_step + 1,
                                    "req_stake_kes": round(_sh_bet, 2),
                                    "projected_kes": round(_sh_spent + _sh_bet, 2),
                                    "step_limit_kes": round(max(0.0, _sh_cap - _sh_spent), 2),
                                    "equity_kes": round(_tri_raw_bal, 2),
                                    "reason": "SHADOW_CARTRIDGE_CAP",
                                },
                                ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                                round_idx=getattr(self, "total_rounds", None),
                            )
                        self._shadow_x12_seq = None

            _tri_prot_cur = getattr(self, "last_protection_state", None) or {}
            _tri_24h_dd = max(0.0, float(_tri_prot_cur.get("rolling_24h_drawdown_kes", 0.0) or 0.0))
            _tri_24h_brake = bool(_tri_prot_cur.get("rolling_24h_drawdown_brake_active", False))
            _x12_cand = self.triangle_acd.evaluate_x12_contract(
                riskable_equity=_tri_riskable,
                max_daily_loss=_tri_eff_daily,
                deep_cold_status=getattr(self, "last_deep_cold_status", None),
                rolling_24h_dd_kes=_tri_24h_dd,
                rolling_24h_brake_active=_tri_24h_brake,
            )
            _acd_sf = self._acd_shadow_fields()
            self.last_prediction["triangle_acd_state"] = _x12_cand.regime_state
            self.last_prediction["triangle_acd_reason"] = _x12_cand.reason
            self.last_prediction["dyadic_tier"] = _acd_sf["dyadic_tier"]
            self.last_prediction["ma20_raw_prev"] = _acd_sf["ma20_raw_prev"]
            self.last_prediction["ma20_sieve_active"] = _acd_sf["ma20_sieve_active"]
            self.last_prediction["square_state"] = _acd_sf["square_state"]
            self.last_prediction["cube_distortion_prev"] = _acd_sf["cube_distortion_prev"]
            if getattr(self, "dual_panel_sniper", None) is not None:
                _dps_preview = self.dual_panel_sniper.peek_snapshot()
                self.last_prediction["p1_sniper_target_mult"] = _dps_preview.get("p1_target_mult")
                self.last_prediction["p1_sniper_vault_kes"] = _dps_preview.get("p1_vault_kes")
                self.last_prediction["p2_sniper_state"] = _dps_preview.get("p2_state")
                self.last_prediction["p2_sniper_compound_step"] = _dps_preview.get("p2_compound_step")
                self.last_prediction["p2_sniper_target"] = _dps_preview.get("p2_target")
                self.last_prediction["p2_sniper_signal"] = _dps_preview.get("p2_signal")
                self.last_prediction["p2_sniper_vault_kes"] = _dps_preview.get("p2_vault_kes")
            if _x12_cand.should_upscale and _tri_raw_bal >= _x12_cand.unit:
                if bool(getattr(self, "triangle_acd_shadow_mode", True)):
                    if getattr(self, "_shadow_x12_seq", None) is None:
                        self._shadow_x12_seq = {
                            "T": _x12_cand.T,
                            "M": _x12_cand.M,
                            "unit": float(_x12_cand.unit),
                            "locked_cap": float(_x12_cand.locked_cap_kes),
                            "step": 0,
                            "spent": 0.0,
                            "pending_bet": float(_x12_cand.unit),
                        }
                        if getattr(self, "shadow_event_logger", None) is not None:
                            self.shadow_event_logger.log_event(
                                "x12_open",
                                payload={
                                    "shadow": True,
                                    "T": _x12_cand.T,
                                    "M": _x12_cand.M,
                                    "unit_kes": round(_x12_cand.unit, 2),
                                    "locked_cap_kes": round(_x12_cand.locked_cap_kes, 2),
                                    "scale_mode": self.triangle_acd.x12_scale_mode,
                                    "regime_state": _x12_cand.regime_state,
                                    **_acd_sf,
                                },
                                ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                                round_idx=getattr(self, "total_rounds", None),
                            )
                            self.shadow_event_logger.log_event(
                                "x12_step",
                                payload={
                                    "shadow": True,
                                    "step": 1,
                                    "M": _x12_cand.M,
                                    "step_stake_kes": round(_x12_cand.unit, 2),
                                    "cum_seq_spent_kes": 0.0,
                                    "regime_state": _x12_cand.regime_state,
                                    **_acd_sf,
                                },
                                ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                                round_idx=getattr(self, "total_rounds", None),
                            )
                else:
                    _stake_fl = float(getattr(self, "min_stake", 1.0) or 1.0)
                    _max_bet_cap = float(getattr(self, "max_bet_amount", 65536.0) or 65536.0)
                    _bare_min = float(getattr(self, "bare_min_balance", 100.0) or 100.0)
                    if (
                        _tri_riskable >= _bare_min
                        and _x12_cand.unit >= _stake_fl
                        and _x12_cand.unit <= _max_bet_cap
                    ):
                        self.current_T = int(_x12_cand.T)
                        self.current_M = int(_x12_cand.M)
                        self.active_seq_T = int(_x12_cand.T)
                        self.active_seq_M = int(_x12_cand.M)
                        self.active_seq_unit = float(_x12_cand.unit)
                        self.active_seq_is_x12 = True
                        self.active_seq_locked_cap = float(_x12_cand.locked_cap_kes)
                        self.active_bet_sequence = True
                        self.martingale_step = 0
                        self.martingale_start_stake = float(_x12_cand.unit)
                        self.active_seq_actual_start_stake = float(_x12_cand.unit)
                        self.active_seq_last_stake = 0.0
                        self.active_seq_target_profit = max(_stake_fl, float(_x12_cand.unit))
                        self.active_seq_drawdown = 0.0
                        self.active_seq_target_mult = 2.0
                        if getattr(self, "shadow_event_logger", None) is not None:
                            self.shadow_event_logger.log_event(
                                "x12_open",
                                payload={
                                    "shadow": False,
                                    "T": self.active_seq_T,
                                    "M": self.active_seq_M,
                                    "unit_kes": round(self.active_seq_unit, 2),
                                    "locked_cap_kes": round(self.active_seq_locked_cap, 2),
                                    "scale_mode": self.triangle_acd.x12_scale_mode,
                                    "regime_state": _x12_cand.regime_state,
                                    **_acd_sf,
                                },
                                ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                                round_idx=getattr(self, "total_rounds", None),
                            )
                            self.shadow_event_logger.log_event(
                                "x12_step",
                                payload={
                                    "shadow": False,
                                    "step": 1,
                                    "M": self.active_seq_M,
                                    "step_stake_kes": round(self.active_seq_unit, 2),
                                    "cum_seq_spent_kes": 0.0,
                                    "regime_state": _x12_cand.regime_state,
                                    **_acd_sf,
                                },
                                ts_epoch=getattr(self, "_last_obs_ts_epoch", None),
                                round_idx=getattr(self, "total_rounds", None),
                            )
                        self.last_signal = "BET"
                        self.last_reason = (
                            f"📐 [Triangle ACD X12 Climb] {_x12_cand.reason} "
                            f"| Locked Contract (T={self.active_seq_T}, M={self.active_seq_M}, u={self.active_seq_unit:.2f}) "
                            f"| Step 1/{self.active_seq_M}"
                        )
                        return self.last_signal, self.active_seq_unit, self.last_reason

        # ── Trigger a new martingale sequence when cold streak reaches dynamic T ──
        if self.current_streak >= self.current_T:
            balance = getattr(self, "current_balance", 10000.0)
            stake_floor = getattr(self, "min_stake", 1.0)

            allow_up = bool(cfg_m.live.allow_upsize) if cfg_m is not None else bool(getattr(self, "allow_upsize", False))
            max_sm = float(cfg_m.live.max_stake_multiplier) if cfg_m is not None else float(getattr(self, "max_stake_multiplier", 1.0))
            regime_mult = 1.0
            if allow_up and action in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE"):
                signed_adj = self.current_T - self.base_T
                if signed_adj > 0:
                    if signed_adj == 2:
                        regime_mult = min(max_sm, 1.5)
                    elif signed_adj > 2:
                        regime_mult = min(max_sm, 2.0)
            regime_mult = min(regime_mult, max_sm if allow_up else 1.0)

            # Assimilate BackboneGuardian posture AND WaveSessionTracker campaign_cap_mult coherently
            if _GUARDIAN is not None:
                try:
                    g_s = _GUARDIAN.get_status()
                    g_exp = float(g_s.get("exposure_mult", 1.0))
                    if g_exp < 1.0:
                        regime_mult = min(regime_mult, max(0.25, g_exp))
                    self.last_prediction["guardian_posture"] = g_s.get("posture", "NORMAL")
                    self.last_prediction["guardian_exp"] = g_exp
                except Exception:
                    pass
            if cfg_m is not None:
                cap_m = float(cfg_m.live.campaign_cap_mult)
                if 0.0 < cap_m < 1.0:
                    regime_mult = min(regime_mult, max(0.25, cap_m))
                self.last_prediction["wave_phase"] = cfg_m.wave_tracker.phase
            if _SIGNAL_CALIBRATOR is not None:
                self.last_prediction["shtc_weight_active"] = bool(_SIGNAL_CALIBRATOR.shtc_signal_active)

            # Register initial principal lazily & subtract protected Shield + 24h Floor before sizing
            raw_bal = float(balance or 0.0)
            riskable_bal = raw_bal
            if getattr(self, "protection_ledger", None) is not None and raw_bal > 0.0:
                if self.protection_ledger.initial_principal <= 0.0:
                    self.protection_ledger.initial_principal = float(getattr(self, "initial_session_balance", None) or raw_bal)
                riskable_bal, prot_info = self.protection_ledger.get_riskable_balance(raw_bal)
                self.last_protection_state = prot_info
                self.last_prediction["protected_floor"] = prot_info["total_protected_floor"]
                self.last_prediction["riskable_balance"] = prot_info["riskable_balance"]
                if riskable_bal < float(getattr(self, "bare_min_balance", 100.0)):
                    self.active_bet_sequence = False
                    self.active_seq_actual_start_stake = 0.0
                    self.active_seq_last_stake = 0.0
                    self.active_seq_drawdown = 0.0
                    self.last_signal = "WAIT"
                    self.last_reason = (
                        f"🛡️ [Principal Shield & 24h Retention] Riskable equity {riskable_bal:.2f} KES "
                        f"below bare_min (Protected floor={prot_info['total_protected_floor']:.2f} KES)"
                    )
                    return self.last_signal, 0.0, self.last_reason

            alloc = self.allocate_system_capital(riskable_bal)
            paired_M = int(alloc["M"])
            self.current_M = paired_M

            start_stake, eff_M, intel_reason = self.compute_intelligent_martingale_parameters(
                balance=riskable_bal,
                regime_mult=regime_mult
            )

            # DeepColdRadar regime lock: EXTREME_15PLUS / CEILING_BREAK_RISK locks start stake N to 1u
            dc_st = getattr(self, "last_deep_cold_status", None) or {}
            if bool(dc_st.get("lock_N_to_1u", False)):
                start_stake = min(float(start_stake), float(stake_floor))
                intel_reason = f"{intel_reason} | DeepColdLock=1u"

            if start_stake < stake_floor or eff_M < 1:
                self.active_bet_sequence = False
                self.active_seq_actual_start_stake = 0.0
                self.active_seq_last_stake = 0.0
                self.active_seq_drawdown = 0.0
                self.last_signal = "WAIT"
                self.last_reason = f"🛑 [Solvency/Stop-Loss Guard] Cannot place bet: {intel_reason}"
                return self.last_signal, 0.0, self.last_reason

            # R1: T<=2 must clear economic unit floor or snap back (from CockpitConfigManager)
            try:
                if int(self.current_T) <= 2:
                    if cfg_m is not None:
                        floor_u = float(cfg_m.live.t2_unit_floor)
                        kappa = float(cfg_m.live.t2_cover_kappa)
                        frac = float(cfg_m.live.t2_max_balance_frac)
                    else:
                        floor_u, kappa, frac = 5.0, 1.05, 0.85
                    hist = int(getattr(self, "hist_max_cold_streak", 15) or 15)
                    M_need = max(int(self.current_M or 14), hist - 2 + 1)
                    bal = float(riskable_bal or 0.0)
                    need = floor_u * ((2 ** M_need) - 1) * kappa
                    if bal * frac >= need and float(start_stake) < floor_u - 1e-9:
                        start_stake = float(floor_u)
                        intel_reason = f"{intel_reason} | T2UnitFloor→{floor_u:.0f}"
                    elif float(start_stake) < floor_u - 1e-9:
                        self.active_bet_sequence = False
                        self.active_seq_actual_start_stake = 0.0
                        self.active_seq_last_stake = 0.0
                        self.active_seq_drawdown = 0.0
                        self.last_signal = "WAIT"
                        self.last_reason = (
                            f"[R1 T2 gate] unit {start_stake:.2f} < floor {floor_u:.0f} and "
                            f"cover cost {need:.0f} not funded — skip low-T entry"
                        )
                        return self.last_signal, 0.0, self.last_reason
            except Exception:
                pass

            # Prefer full paired M; only accept reduced eff_M if dual-panel proved min-stake cannot fund it
            if eff_M < paired_M and start_stake <= stake_floor + 1e-9:
                self.current_M = max(1, int(eff_M))
                intel_reason = f"{intel_reason} | M compressed {paired_M}→{self.current_M} (capital floor)"
            else:
                self.current_M = paired_M

            final_stake = float(start_stake)
            try:
                _ssm = float(getattr(self, "_se_soft_size_mult", 1.0) or 1.0)
                if 0.5 <= _ssm < 0.999 and final_stake > 0:
                    final_stake = max(float(stake_floor), round(final_stake * _ssm, 2))
                    self._se_soft_size_mult = 1.0
                if bool(getattr(self, "integer_stakes_only", True)):
                    final_stake = float(max(int(stake_floor), int(math.floor(final_stake))))
                max_bet_cap = float(getattr(self, "max_bet_amount", 12276.0) or 12276.0)
                final_stake = min(final_stake, max_bet_cap)
            except Exception:
                pass

            # Upfront Contract Lock: u * (2^M - 1) <= min(cartridge_budget, riskable_bal, remaining_daily_loss)
            cart_budget = float(getattr(self, "cartridge_budget_kes", 0.0) or 0.0)
            mdl_raw = abs(float(getattr(self, "max_daily_loss", getattr(self, "stop_loss", -8500.0)) or 0.0))
            prior_loss = max(0.0, -float(getattr(self, "profit", 0.0) or 0.0))
            eff_daily_cap = max(0.0, mdl_raw - prior_loss) if mdl_raw > 0.0 else 0.0
            eff_M_lock = int(self.current_M)
            c_cost = float(final_stake) * float((2 ** eff_M_lock) - 1)
            if validate_cartridge_contract is not None:
                c_ok, c_cost, c_cap, c_msg = validate_cartridge_contract(
                    unit=final_stake,
                    M=eff_M_lock,
                    cartridge_budget_kes=cart_budget if cart_budget > 0.0 else None,
                    riskable_balance=riskable_bal,
                    max_daily_loss=eff_daily_cap if mdl_raw > 0.0 else None,
                )
                if not c_ok:
                    # Step unit down toward stake_floor first, then step M down to largest solvent depth >= 6
                    while not c_ok and final_stake > stake_floor + 1e-9:
                        final_stake = max(stake_floor, math.floor(final_stake * 0.5))
                        c_ok, c_cost, c_cap, c_msg = validate_cartridge_contract(
                            unit=final_stake,
                            M=eff_M_lock,
                            cartridge_budget_kes=cart_budget if cart_budget > 0.0 else None,
                            riskable_balance=riskable_bal,
                            max_daily_loss=eff_daily_cap if mdl_raw > 0.0 else None,
                        )
                    while not c_ok and eff_M_lock > 6:
                        eff_M_lock -= 1
                        c_ok, c_cost, c_cap, c_msg = validate_cartridge_contract(
                            unit=final_stake,
                            M=eff_M_lock,
                            cartridge_budget_kes=cart_budget if cart_budget > 0.0 else None,
                            riskable_balance=riskable_bal,
                            max_daily_loss=eff_daily_cap if mdl_raw > 0.0 else None,
                        )
                    if not c_ok:
                        self.active_bet_sequence = False
                        self.active_seq_actual_start_stake = 0.0
                        self.active_seq_last_stake = 0.0
                        self.active_seq_drawdown = 0.0
                        self.last_signal = "WAIT"
                        self.last_reason = f"🛑 [Upfront Contract Lock] {c_msg} (T={self.current_T}, M={eff_M_lock}, u={final_stake:.2f})"
                        return self.last_signal, 0.0, self.last_reason
                    if eff_M_lock != int(self.current_M):
                        intel_reason = f"{intel_reason} | ContractCapM={eff_M_lock} (cap={c_cap:.0f})"
                        self.current_M = eff_M_lock

            # Hard Step-1 streak invariant: never lock a new standard sequence when streak < T
            if int(getattr(self, "current_streak", 0) or 0) < int(getattr(self, "current_T", 1) or 1):
                self.active_bet_sequence = False
                self.active_seq_actual_start_stake = 0.0
                self.active_seq_last_stake = 0.0
                self.active_seq_drawdown = 0.0
                self.last_signal = "WAIT"
                self.last_reason = (
                    f"🛑 [Step-1 Streak Guard] Blocked new sequence at streak "
                    f"{self.current_streak} < T={self.current_T}"
                )
                return self.last_signal, 0.0, self.last_reason

            # Freeze contract (T, M, u) for the entire sequence — zero mid-cycle mutation
            self.active_seq_T = int(self.current_T)
            self.active_seq_M = int(self.current_M)
            self.active_seq_unit = float(final_stake)
            self.active_seq_is_x12 = False
            self.active_seq_locked_cap = float(c_cost)
            self.active_bet_sequence = True
            self.martingale_step = 0
            self.martingale_start_stake = final_stake
            self.active_seq_actual_start_stake = final_stake
            self.active_seq_last_stake = 0.0
            self.active_seq_target_profit = max(stake_floor, final_stake)
            self.active_seq_drawdown = 0.0
            self.active_seq_target_mult = 2.0
            self._capital_alloc_mode = alloc.get("mode")

            self.last_signal = "BET"
            self.last_reason = (f"Trigger reached! (Streak {self.current_streak} >= T={self.active_seq_T}) "
                                f"| Locked Contract (T={self.active_seq_T}, M={self.active_seq_M}, u={self.active_seq_unit:.2f}) "
                                f"| Step 1/{self.active_seq_M} | Stake: {final_stake:.2f} KES | {intel_reason}")
            return self.last_signal, final_stake, self.last_reason

        self.last_signal = "WAIT"
        self.last_reason = f"Streak {self.current_streak} < T={self.current_T} | {comp['label']}"
        return self.last_signal, 0.0, self.last_reason


    def allocate_system_capital(self, balance: float) -> dict:
        """
        Capital hierarchy with optional proportional auto-scale.

        Base buckets at unit=1 (KES):
          P1 full ladder M steps:  (2^M - 1)   e.g. M=10 → 1023
          P2 operating:            150
          P2 recovery:             254
          Injector:                254
          Full system reference:   ~1682

        auto_scale_stake ON  → N = floor(bal / full_system_ref), unit = base_unit * N
                               all buckets scale with N; start stake scales; M stays full.
        auto_scale_stake OFF → unit locked to config base_stake / min_stake (manual).
                               M still protected; only compress if unit=min cannot fund.

        Priority when short: P1 full depth → P2 → Injector → P2 recovery.
        """
        bal = max(0.0, float(balance or 0.0))
        T = int(getattr(self, "current_T", getattr(self, "base_T", 5)) or 5)
        dc_obs = int((getattr(self, "last_deep_cold_status", None) or {}).get("obs_max_cold", 15) or 15)
        hist = max(int(getattr(self, "hist_max_cold_streak", 15) or 15), dc_obs)

        # P0 SCALE PIN: single source of truth for base unit (never mix 12 vs 1 silently)
        base_unit = max(1.0, float(
            getattr(self, "manual_base_stake", None)
            or getattr(self, "base_stake", None)
            or getattr(self, "start_bet_amount", None)
            or getattr(self, "min_stake", 1.0)
            or 1.0
        ))
        # Canonical P0 SCALE PIN: honor configured base_unit (never silently rewrite >2.0 to 1.0)
        disable_rescaling = bool(getattr(self, "disable_profit_stake_rescaling", True))
        if _CONFIG_MGR is not None:
            disable_rescaling = bool(_CONFIG_MGR.live.disable_profit_stake_rescaling)
        auto_scale = bool(getattr(self, "auto_scale_stake", True))
        max_units = int(getattr(self, "auto_scale_max_units", 32) or 32)

        # Lock stake-scaling reference balance to initial_session_balance when disable_profit_stake_rescaling is True
        init_bal_lock = float(getattr(self, "initial_session_balance", 0.0) or 0.0)
        scale_bal = min(bal, init_bal_lock) if (disable_rescaling and init_bal_lock > 0.0) else bal

        # Prioritize M=16 with capital-gated extension to 17/18 when riskable equity covers (2^M - 1) * unit
        if resolve_adaptive_m_ceiling is not None:
            M, m_mode = resolve_adaptive_m_ceiling(
                balance=bal,
                unit=base_unit,
                obs_max_cold=hist,
                T_entry=T,
                prioritize_m16=bool(_CONFIG_MGR.live.prioritize_m16_enabled) if _CONFIG_MGR is not None else True,
                m_default=int(_CONFIG_MGR.live.m_target_default) if _CONFIG_MGR is not None else 16,
                extend_17_18=bool(_CONFIG_MGR.live.m_extend_to_17_18_enabled) if _CONFIG_MGR is not None else True,
                buffer_steps=int(_CONFIG_MGR.live.m_extend_buffer_steps) if _CONFIG_MGR is not None else 2,
                retained_cushion=0.0,
                min_cover_base=6,
                max_wallet_balance=bal,
            )
        else:
            M = max(6, hist - T + 1)
            m_mode = f"LEGACY_M{M}"

        # Reference cost of one full-system pack at unit=1
        ref_p1 = (2 ** M) - 1
        ref_full = float(getattr(self, "auto_scale_reference", 0.0) or 0.0)
        if ref_full <= 0:
            ref_full = ref_p1 + 150.0 + 254.0 + 254.0  # ~1681 at M=10

        # Protect depth M=16/17/18 before allowing N>1 pack upsizing; lock to scale_bal when profit rescaling is disabled
        if not auto_scale:
            N = 1
        else:
            eff_ref = max(ref_full, float(ref_p1) * base_unit)
            if scale_bal >= eff_ref:
                N = max(1, min(max_units, int(math.floor(scale_bal / eff_ref))))
            else:
                N = 1

        unit = base_unit * float(N)

        # Ensure full M ladder fits; if not, reduce N (never M) first
        while N > 1 and unit * ((2 ** M) - 1) > bal * 0.92:
            N -= 1
            unit = base_unit * float(N)

        # ------------------------------------------------------------------
        # P1: Low-T unit band (cover-gated). When T<=3, allow unit 1→2→3 only if
        # bankroll funds kappa * unit * (2^M - 1). Never raise unit without cover.
        # ------------------------------------------------------------------
        try:
            if T <= 3 and auto_scale:
                kappa = float(getattr(self, "t_low_cover_kappa", 1.0) or 1.0)
                max_u = float(getattr(self, "t_low_max_unit", 3.0) or 3.0)
                ladder = float((2 ** M) - 1)
                if ladder > 0 and kappa > 0:
                    max_affordable = int(math.floor((bal * 0.92) / (kappa * ladder)))
                    max_affordable = max(1, max_affordable)
                    target_u = min(int(max_u), max_affordable)
                    if target_u >= 2 and unit + 1e-9 < float(target_u):
                        unit = float(target_u)
                        N = max(1, int(round(unit / max(1.0, base_unit))))
                        # Re-check cover after bump
                        while unit > 1.0 and unit * ladder > bal * 0.92:
                            unit = max(1.0, unit - 1.0)
                            N = max(1, int(round(unit / max(1.0, base_unit))))
        except Exception:
            pass

        p1_full = unit * ((2 ** M) - 1)
        # Fixed design buckets at unit scale (150/254/254 per unit of base at N)
        p2_ops = 150.0 * float(N) * base_unit
        p2_rec = 254.0 * float(N) * base_unit
        inj = 254.0 * float(N) * base_unit

        injector_on = False
        p2_on = False
        p2_recovery_on = False
        p1_budget = bal
        mode = "P1_ONLY"

        if bal >= p1_full + p2_ops + inj + p2_rec:
            injector_on = p2_on = p2_recovery_on = True
            p1_budget = p1_full
            mode = "FULL_SYSTEM"
        elif bal >= p1_full + p2_ops + inj:
            injector_on = p2_on = True
            p1_budget = p1_full
            mode = "P1_P2_INJECTOR"
        elif bal >= p1_full + p2_ops:
            p2_on = True
            p1_budget = p1_full
            mode = "P1_P2"
        elif bal >= p1_full:
            p1_budget = p1_full
            mode = "P1_FULL"
        else:
            p1_budget = bal * 0.90
            mode = "P1_COMPRESSED"
            # Last-resort M compress only when even min unit cannot fund
            min_u = max(1.0, float(getattr(self, "min_stake", 1.0) or 1.0))
            if unit > min_u:
                unit = min_u
                p1_full = unit * ((2 ** M) - 1)
                if bal < p1_full:
                    # shrink M
                    while M > 4 and unit * ((2 ** M) - 1) > bal * 0.90:
                        M -= 1
                    p1_full = unit * ((2 ** M) - 1)
                    p1_budget = min(bal * 0.90, p1_full)

        return {
            "mode": mode,
            "balance": round(bal, 2),
            "T": T,
            "M": M,
            "unit": round(unit, 2),
            "scale_N": int(N if auto_scale else 1),
            "auto_scale": auto_scale,
            "p1_full_cost": round(p1_full, 2),
            "p1_budget": round(p1_budget, 2),
            "p2_ops": round(p2_ops if p2_on else 0.0, 2),
            "p2_recovery": round(p2_rec if p2_recovery_on else 0.0, 2),
            "injector": round(inj if injector_on else 0.0, 2),
            "panel2_enabled": p2_on,
            "injector_enabled": injector_on,
            "p2_recovery_enabled": p2_recovery_on,
            "ref_full_system": round(ref_full, 2),
        }

    def compute_dual_panel_parameters(
        self,
        balance: Optional[float] = None,
        regime_mult: float = 1.0,
        signal_quality_mult: float = 1.0
    ) -> Tuple[float, float, int, float, float, str]:
        """
        Computes synchronized, mathematically sound staking parameters for BOTH Panel 1 (Primary)
        and Panel 2 (Secondary) with dynamic bankroll awareness.
        
        Mathematical Specification:
        1. Panel 1 requires 64 * P1_start to guarantee Martingale depth M=6 (sequence cost = 63 * P1_start).
        2. Panel 2 reserve set aside is at least 10 rounds of the Panel 1 start stake (sec_reserve_rounds * P1_start).
        3. Panel 2 first bet stake is determined directly by the primary panel's start stake (P2_start = P1_start).
        4. Total required starting amount is configured by bare_min_balance (default 100.0 KES in config.yaml).
        
        Returns:
            (p1_start, p2_start, effective_M, p1_stop_loss, p2_reserve_budget, rationale)
        """
        import time
        bal = balance if balance is not None else getattr(self, "current_balance", 10000.0)
        stake_floor = float(getattr(self, "min_stake", 1.0))
        base_p1_unit = float(getattr(self, "base_capital_unit", 64.0))
        bare_min_bal = float(getattr(self, "bare_min_balance", 100.0))
        sec_res_rounds = int(getattr(self, "sec_reserve_rounds", 10))
        max_start_cap = float(getattr(self, "max_start_stake_cap", 50.0) or 50.0)
        # Auto-scale: config max_start_stake must NOT force 1–2 KES when bankroll is large.
        # Cap becomes max(config_cap, hierarchy unit, 50) when auto_scale is on.
        if bool(getattr(self, "auto_scale_stake", True)):
            try:
                _al = self.allocate_system_capital(float(bal))
                _u = float(_al.get("unit", 1.0) or 1.0)
                max_start_cap = max(max_start_cap, _u, 50.0)
            except Exception:
                max_start_cap = max(max_start_cap, 50.0)
 # Check bare minimum capital requirement (configured in config.yaml, default 100 KES)
        if bal < bare_min_bal:
            return 0.0, 0.0, 0, 0.0, 0.0, (
                f"🛑 [Capital Protection] Balance {bal:.2f} KES < bare minimum {bare_min_bal:.2f} KES required "
                f"(Panel 1: {base_p1_unit:.0f} KES + Panel 2 {sec_res_rounds} rounds reserve: {sec_res_rounds * stake_floor:.0f} KES + safety margin). "
                f"Live wagering disabled on both panels; simulation recommended."
            )

        # Register or track opening session balance for growth watcher
        if getattr(self, "initial_session_balance", None) is None and bal > 0:
            self.initial_session_balance = bal
            self.tripling_anchor_balance = bal
            self.tripling_count = 0
            self.last_sl_scale_time = time.time()
            self.sl_scale_multiplier = 1.0

        disable_rescaling = bool(getattr(self, "disable_profit_stake_rescaling", True))
        if _CONFIG_MGR is not None:
            disable_rescaling = bool(_CONFIG_MGR.live.disable_profit_stake_rescaling)

        # Compounding Capital Growth & Active Drawdown Stake Reduction:
        # Strictly bypassed whenever disable_profit_stake_rescaling=True so session profits
        # never upscale or re-base future martingale stakes onto deep cold tails.
        stake_scaling_active = (not disable_rescaling) and bool(getattr(self, "stake_scaling_enabled", True))
        max_scaled_cap = float(getattr(self, "max_scaled_stake", 50.0))
        tripling_growth_mult = 1.0

        if stake_scaling_active and bal > 0:
            anchor_bal = float(getattr(self, "tripling_anchor_balance", None) or getattr(self, "initial_session_balance", bal) or bal)
            if anchor_bal > 0:
                # Step up on balance growth
                while bal >= (3.0 * anchor_bal):
                    self.tripling_count = getattr(self, "tripling_count", 0) + 1
                    self.tripling_anchor_balance = anchor_bal * 3.0
                    anchor_bal = self.tripling_anchor_balance
                    logger.info(f"🚀 [Capital Tripled] Account balance reached {bal:.2f} KES! Tripling step {self.tripling_count} reached. New anchor balance: {anchor_bal:.2f} KES.")

                # Step down on active drawdown
                while getattr(self, "tripling_count", 0) > 0 and bal < (anchor_bal / 2.0):
                    self.tripling_count -= 1
                    self.tripling_anchor_balance = max(float(getattr(self, "initial_session_balance", bal) or bal), anchor_bal / 3.0)
                    anchor_bal = self.tripling_anchor_balance
                    logger.info(f"🛡️ [Drawdown Stake Reduction] Balance dropped to {bal:.2f} KES. Tripling step reduced to {self.tripling_count}. New anchor: {anchor_bal:.2f} KES.")

                count = getattr(self, "tripling_count", 0)
                if count > 0:
                    tripling_growth_mult = float(2 ** count)

        # Intelligent Watcher profit scaling check (also bypassed when profit rescaling is disabled)
        verified_profit = float(getattr(self, "profit", 0.0))
        opening_bal = float(getattr(self, "initial_session_balance", bal) or bal)
        now_ts = time.time()
        last_scale_ts = float(getattr(self, "last_sl_scale_time", 0.0))
        cooldown_sec = 600.0

        is_market_stable = True
        try:
            comp = self.last_composite or {}
            quadrant = comp.get("quadrant", "Q1_NORMAL_COLD")
            if "CRASH" in quadrant or "VOLATILE" in quadrant:
                is_market_stable = False
        except Exception:
            pass

        if (
            not disable_rescaling
            and opening_bal > 0
            and verified_profit >= (2.0 * opening_bal * self.sl_scale_multiplier)
            and (now_ts - last_scale_ts) >= cooldown_sec
            and is_market_stable
            and self.sl_scale_multiplier < 4.0
        ):
            self.sl_scale_multiplier *= 2.0
            self.last_sl_scale_time = now_ts

        # Dual-Panel Combined Unit Cost: Base P1 (64 KES) + P2 10-round reserve (10 KES) = 74 KES per unit
        dual_unit_capital = base_p1_unit + (sec_res_rounds * stake_floor)
        U = bal / max(1.0, dual_unit_capital)

        # Stake from capital hierarchy (auto-scale unit or locked manual base)
        _pre_alloc = self.allocate_system_capital(bal)
        _need_full_m = int(_pre_alloc["M"])
        auto_scale = bool(_pre_alloc.get("auto_scale", getattr(self, "auto_scale_stake", True)))
        hierarchy_unit = float(_pre_alloc.get("unit", stake_floor) or stake_floor)

        if auto_scale:
            # Proportional: use hierarchy unit as P1 start (already N * base_unit)
            calculated_p1 = max(stake_floor, hierarchy_unit)
            # Cap by max_start only as soft ceiling when auto-scale max_units already applied
            hard_cap = float(getattr(self, "auto_scale_max_start", 0.0) or 0.0)
            if hard_cap > 0:
                calculated_p1 = min(calculated_p1, hard_cap)
            unit_multiplier = max(1, int(round(calculated_p1 / max(stake_floor, 1.0))))
        else:
            # Manual lock: config base stake only — do not grow with balance
            manual = float(
                getattr(self, "manual_base_stake", None)
                or getattr(self, "base_stake", None)
                or stake_floor
            )
            calculated_p1 = max(stake_floor, min(manual, max_start_cap))
            unit_multiplier = max(1, int(round(calculated_p1 / max(stake_floor, 1.0))))

        # Always ensure full M still fits in p1 budget (shrink stake, not M)
        max_s = float(_pre_alloc["p1_budget"]) / max(1.0, float((2 ** _need_full_m) - 1))
        if calculated_p1 > max_s + 1e-9:
            calculated_p1 = max(stake_floor, math.floor(max_s))
            unit_multiplier = max(1, int(calculated_p1 / max(stake_floor, 1.0)))

        # Apply capital tripling doubling multiplier if active
        if tripling_growth_mult > 1.0:
            scaled_p1 = calculated_p1 * tripling_growth_mult
            effective_cap = min(max_start_cap, max_scaled_cap)
            if scaled_p1 > effective_cap:
                scaled_p1 = effective_cap
            calculated_p1 = scaled_p1

        # ── Dynamic Stop Loss & Maximum Survival Budget ──
        # Decouple the initial starting stake cap from total bankroll survival budget!
        p2_est_reserve = float(sec_res_rounds * calculated_p1)
        bare_min = float(getattr(self, "bare_min_balance", 64.0))
        affordable_p1_capital = max(0.0, bal - bare_min - p2_est_reserve)
        
        # Capital hierarchy drives P1 budget — NOT the nominal session stop_loss
        # (session SL of -132 was incorrectly used as max sequence spend, forcing M≈6)
        alloc = self.allocate_system_capital(bal)
        target_M = int(alloc["M"])
        self.current_M = target_M
        full_seq_cost = float(alloc["p1_full_cost"])

        # P1 may use its allocated budget (full sequence cost when solvent)
        target_p1_sl_budget = float(alloc["p1_budget"])
        if target_p1_sl_budget <= 0:
            target_p1_sl_budget = max(0.0, bal - bare_min)
        target_p1_sl_budget = min(target_p1_sl_budget, bal)

        dynamic_sl = -max(full_seq_cost, target_p1_sl_budget)
        # Keep configured session SL for *session profit* stops only; sequence depth uses alloc M
        if getattr(self, "configured_stop_loss", None) is None:
            # Session SL should be at least one full P1 sequence so we don't abort early
            self.stop_loss = -max(abs(float(getattr(self, "stop_loss", full_seq_cost) or full_seq_cost)), full_seq_cost)
        self._last_capital_alloc = alloc

        # Calculate Primary Martingale Depth for Maximum Survival
        # GOD-MODE: NEVER shrink M for convenience. Full cold-cover depth is mandatory.
        # target_M already = max(6, hist_max_cold - T + 1) (e.g. T=5 → M=11).
        # If capital is tight, LOWER START STAKE toward min_stake before touching M.
        # Only if even stake_floor cannot fund full M do we reduce M (last resort).
        effective_M = max(1, int(target_M))

        intel_mult = getattr(self, "stake_multiplier_override", 1.0) if getattr(self, "intelligent_layer_active", False) else 1.0
        combined_mult = regime_mult * intel_mult * signal_quality_mult
        final_p1 = calculated_p1 * combined_mult

        # P0 SCALE PIN: defensive mults may reduce, but not below min(hierarchy_unit, affordable)
        # when auto-scale is on — prevents silent collapse 7→1 while bankroll is large
        if auto_scale and hierarchy_unit > stake_floor + 1e-9:
            # Only allow compress if ladder truly unaffordable
            _depth = max(1.0, float((2 ** int(_need_full_m)) - 1))
            _afford = float(target_p1_sl_budget) / _depth
            floor_unit = min(hierarchy_unit, max(stake_floor, math.floor(_afford)))
            if final_p1 + 1e-9 < floor_unit and _afford >= hierarchy_unit * 0.98:
                final_p1 = hierarchy_unit

        # P1 budget = wagerable share after optional P2/injector reservation
        p1_budget = float(target_p1_sl_budget)
        depth_cost_factor = (2 ** effective_M) - 1
        # Stake that fully funds M steps inside p1_budget
        max_affordable_stake = p1_budget / max(1.0, float(depth_cost_factor))
        effective_start_cap = max(max_start_cap, hierarchy_unit) if auto_scale else max_start_cap
        if float(getattr(self, "max_scaled_stake", 0) or 0) > 0 and not auto_scale:
            effective_start_cap = min(effective_start_cap, float(self.max_scaled_stake))
        elif float(getattr(self, "max_scaled_stake", 0) or 0) > 0 and auto_scale:
            # Soft ceiling only — never below hierarchy unit
            effective_start_cap = max(hierarchy_unit, min(effective_start_cap, max(float(self.max_scaled_stake), hierarchy_unit)))
        final_p1 = min(final_p1, effective_start_cap, max_affordable_stake)
        final_p1 = max(stake_floor, final_p1)

        if float(stake_floor).is_integer():
            final_p1 = float(max(int(stake_floor), int(math.floor(final_p1))))
        else:
            final_p1 = round(final_p1, 2)

        # P0 SCALE PIN: reduce stake gradually — never snap from N-scaled unit to min_stake in one jump
        while final_p1 * ((2 ** effective_M) - 1) > p1_budget + 1e-9 and effective_M > 1:
            if final_p1 > stake_floor + 1e-9:
                # Halve toward floor (keeps scale proportional) instead of collapsing to 1
                nxt = max(stake_floor, math.floor(final_p1 * 0.5))
                if nxt >= final_p1 - 1e-9:
                    nxt = max(stake_floor, final_p1 - 1.0)
                final_p1 = float(nxt)
                continue
            effective_M -= 1

        # Panel 2 First Bet Stake & Reserve Calculation:
        # The secondary panel first stake is determined directly by the primary start stake
        final_p2 = final_p1
        p2_reserve_budget = float(sec_res_rounds * final_p1)

        p1_max_cost = final_p1 * ((2 ** effective_M) - 1)
        total_reserved = p1_max_cost + p2_reserve_budget
        rebuild_reserve = max(0.0, bal - total_reserved)

        tripling_note = f" | Growth Scaling={tripling_growth_mult:.0f}x (Tripled {self.tripling_count}x)" if tripling_growth_mult > 1.0 else ""
        rationale = (
            f"Dual-Panel Self-Aware Staking: Bal={bal:.2f} KES | Dual Units={U:.2f} (N={unit_multiplier}){tripling_note} "
            f"| P1 Start={final_p1:.2f} KES (Depth M={effective_M}, SL={dynamic_sl:.2f} KES) "
            f"| P2 Start={final_p2:.2f} KES (Reserve={p2_reserve_budget:.2f} KES, {sec_res_rounds} rounds) "
            f"| Total Reserved={total_reserved:.2f} KES | Buffer Reserve={rebuild_reserve:.2f} KES"
        )
        return final_p1, final_p2, effective_M, dynamic_sl, p2_reserve_budget, rationale

    def get_stop_loss_advisor_metrics(self, balance: Optional[float] = None) -> dict:
        """
        Intelligent Stop-Loss Auto-Setting Advisor:
        Analyzes the current stop loss setting against live account balance and capital headroom.
        If nominal stop-loss magnitude is higher than the available balance or affordable budget,
        dynamically clamps and aligns it to protect against false alerts and catastrophic liquidation.
        """
        bal = balance if balance is not None else getattr(self, "current_balance", 1000.0)
        nominal_sl = float(getattr(self, "configured_stop_loss", None) or getattr(self, "stop_loss", -100.0))
        bare_min = float(getattr(self, "bare_min_balance", 64.0))
        base_p1_u = float(getattr(self, "base_capital_unit", 64.0))
        sec_rounds = int(getattr(self, "sec_reserve_rounds", 10))
        stake_floor = float(getattr(self, "min_stake", 1.0))
        affordable = max(0.0, bal - bare_min)
        
        # Effective stop loss can never exceed available balance or affordable budget
        eff_sl_mag = min(abs(nominal_sl), affordable if affordable > 0 else max(1.0, bal))
        effective_sl = -eff_sl_mag
        current_loss = abs(min(0.0, float(getattr(self, "profit", 0.0))))
        headroom = max(0.0, eff_sl_mag - current_loss)
        is_constrained = (abs(nominal_sl) > bal or (affordable > 0 and abs(nominal_sl) > affordable))
        
        # Dual-panel allocation telemetry
        p1_s, p2_s, eff_m, dyn_sl, p2_res, rat = self.compute_dual_panel_parameters(bal)
        p1_cost = p1_s * ((2 ** eff_m) - 1) if eff_m > 0 else 0.0
        total_req = p1_cost + p2_res
        
        # Calculate maximum survivable Martingale depth M given current balance
        start_stake = max(stake_floor, p1_s)
        survivable_M = int(math.floor(math.log2(1.0 + (eff_sl_mag / max(0.01, start_stake))))) if start_stake > 0 else 0
        survivable_M = max(0, min(survivable_M, 20))
        
        return {
            "nominal_stop_loss": nominal_sl,
            "configured_stop_loss": nominal_sl,
            "effective_stop_loss": effective_sl,
            "affordable_loss_budget": affordable,
            "target_p1_sl_budget": eff_sl_mag,
            "headroom": headroom,
            "capital_headroom": headroom,
            "is_constrained": is_constrained,
            "is_solvency_clamped": is_constrained,
            "current_loss": current_loss,
            "bare_min_balance": bare_min,
            "current_balance": bal,
            "max_survivable_m": survivable_M,
            "max_survivable_M": survivable_M,
            "panel1_start_stake": p1_s,
            "panel2_start_stake": p2_s,
            "panel1_sequence_cost": p1_cost,
            "sec_reserve_allocated": p2_res,
            "total_capital_required": total_req,
            "sl_scale_multiplier": getattr(self, "sl_scale_multiplier", 1.0)
        }

    def compute_capital_survival_audit(self, balance: Optional[float] = None, base_stake: Optional[float] = None, start_stake: Optional[float] = None) -> dict:
        """
        Deep Capital Solvency & Extreme Cold Streak Survival Audit Engine.
        Computes maximum survivable Martingale depth M and maximum survivable cold streaks
        based on empirical limits from 64,294 historical rounds (max cold streak = 15 rounds).
        """
        bal = float(balance if balance is not None else getattr(self, "current_balance", 1000.0) or 0.0)
        stake_floor = float(getattr(self, "min_stake", 1.0))
        target_stake = start_stake if start_stake is not None else base_stake
        s_base = float(target_stake if target_stake is not None else max(stake_floor, float(getattr(self, "base_stake", getattr(self, "base_unit", 1.0)))))
        T_entry = int(getattr(self, "current_T", getattr(self, "base_T", 6)))
        M_target = int(getattr(self, "current_M", getattr(self, "base_M", 8)))
        sec_res_rounds = int(getattr(self, "sec_reserve_rounds", 10))

        # Max historical cold streak from 64,294 rounds backtest database
        MAX_HISTORICAL_COLD_STREAK = 15

        # Maximum Martingale steps survivable before capital exhaustion:
        # Sum(s * 2^i, i=0..M-1) = s * (2^M - 1) <= bal  =>  2^M <= 1 + bal/s  =>  M = floor(log2(1 + bal/s))
        if bal >= s_base and s_base > 0:
            max_m_surv = int(math.floor(math.log2(1.0 + (bal / s_base))))
        else:
            max_m_surv = 0

        # Maximum cold streak survivable without account liquidation (T_entry + max_m_surv)
        max_cold_streak_surv = T_entry + max_m_surv
        safety_margin_rounds = max_cold_streak_surv - MAX_HISTORICAL_COLD_STREAK

        # Exact cumulative capital cost for target M and for 15-round cold streak
        cost_target_m = s_base * ((2 ** M_target) - 1) if M_target > 0 else 0.0
        steps_for_15_streak = max(1, MAX_HISTORICAL_COLD_STREAK - T_entry + 1)
        cost_for_15_streak = s_base * ((2 ** steps_for_15_streak) - 1)

        # Panel 2 reserve budget
        p2_reserve = s_base * sec_res_rounds

        # Recommended capital tiers for starting stake s_base
        # Level 1: 15-Round Survival (Standard Defense: 9-10 steps + P2 + buffer)
        req_standard_15 = cost_for_15_streak + p2_reserve + (s_base * 50.0)
        # Level 2: 17-Round Survival (Bulletproof 11-step defense + P2 + scaling headroom)
        req_bulletproof_17 = (s_base * 2047.0) + p2_reserve + (s_base * 100.0)

        # Solvency Tier Classification
        if max_cold_streak_surv >= 17:
            tier_badge = "🟢 BULLETPROOF IMMUNITY"
            tier_desc = f"Survives up to {max_cold_streak_surv} cold rounds (exceeds all 64,294 historical extremes by +{safety_margin_rounds} rounds). 0.00% bust risk."
            risk_level = "MINIMAL"
            is_optimal = True
        elif max_cold_streak_surv >= 15:
            tier_badge = "🟡 HIGH SAFETY"
            tier_desc = f"Survives up to {max_cold_streak_surv} cold rounds (covers 100% of 64,294 historical rounds, including rare 15-streak outliers)."
            risk_level = "LOW"
            is_optimal = True
        elif max_cold_streak_surv >= 12:
            tier_badge = "🟠 MODERATE DEFENSE"
            tier_desc = f"Survives up to {max_cold_streak_surv} cold rounds (covers 99.8% of historical rounds; exposed to extreme 13-15 cold runs)."
            risk_level = "MODERATE"
            is_optimal = False
        else:
            tier_badge = "🔴 ELEVATED RISK"
            tier_desc = f"Survives only {max_cold_streak_surv} cold rounds (<12 rounds). Capital insufficient to absorb deep Martingale sequences."
            risk_level = "HIGH"
            is_optimal = False

        # Recommended Start Stake for current balance to achieve Bulletproof status
        # s_rec = bal / (2^(17 - T_entry) - 1)
        denom_17 = (2 ** max(1, 17 - T_entry)) - 1
        rec_start_stake_for_current_bal = max(stake_floor, round(bal / max(1.0, denom_17 + sec_res_rounds), 2))

        return {
            "current_balance": bal,
            "base_stake": s_base,
            "entry_T": T_entry,
            "configured_M": M_target,
            "max_survivable_m": max_m_surv,
            "max_survivable_cold_streak": max_cold_streak_surv,
            "max_historical_cold_streak": MAX_HISTORICAL_COLD_STREAK,
            "safety_margin_rounds": safety_margin_rounds,
            "cost_target_m": cost_target_m,
            "cost_for_15_streak": cost_for_15_streak,
            "p2_reserve": p2_reserve,
            "recommended_standard_capital": round(req_standard_15, 2),
            "recommended_bulletproof_capital": round(req_bulletproof_17, 2),
            "solvency_tier": tier_badge,
            "solvency_description": tier_desc,
            "risk_level": risk_level,
            "is_optimal": is_optimal,
            "rec_start_stake_for_current_bal": rec_start_stake_for_current_bal
        }

    def compute_minimum_balance(self, start_stake: Optional[float] = None, safety_factor: float = 1.0) -> dict:
        """
        On startup, /status, and /solvency, dynamically computes the minimum safe balance
        for the current start_bet_amount across solvency tiers and formula specifications.
        """
        stake_floor = float(getattr(self, "min_stake", 1.0))
        s_base = float(start_stake if start_stake is not None else getattr(self, "base_unit", getattr(self, "base_stake", 1.0)) or 1.0)
        s_base = max(stake_floor, s_base)
        T_entry = int(getattr(self, "current_T", getattr(self, "base_T", 6)))
        M_target = int(getattr(self, "current_M", getattr(self, "base_M", 8)))
        sec_res_rounds = int(getattr(self, "sec_reserve_rounds", 10))

        # Formula requirement: ((2 ** (M + 2) - 1) * start_stake) + (sec_reserve_rounds * start_stake)
        formula_min_balance = (((2 ** (M_target + 2)) - 1) * s_base) + (sec_res_rounds * s_base)

        # High Safety (full 15-round cold cover: M = max(6, 15 - T_entry + 1))
        m_high = max(6, 15 - T_entry + 1)
        high_safety_min = (s_base * ((2 ** m_high) - 1)) + (sec_res_rounds * s_base) + (s_base * 50.0)

        # Bulletproof (full 17-round cold cover: M = max(6, 17 - T_entry + 1))
        m_bulletproof = max(6, 17 - T_entry + 1)
        bulletproof_min = (s_base * ((2 ** m_bulletproof) - 1)) + (sec_res_rounds * s_base) + (s_base * 100.0)

        return {
            "start_stake": s_base,
            "T": T_entry,
            "M": M_target,
            "formula_min_balance": round(formula_min_balance * safety_factor, 2),
            "high_safety_m": m_high,
            "high_safety_rounds": 15,
            "high_safety_min_balance": round(high_safety_min * safety_factor, 2),
            "bulletproof_m": m_bulletproof,
            "bulletproof_rounds": 17,
            "bulletproof_min_balance": round(bulletproof_min * safety_factor, 2),
            "sec_reserve_budget": round(sec_res_rounds * s_base, 2),
            "safety_factor": safety_factor
        }

    def auto_calibrate_capital(self, balance: Optional[float] = None) -> dict:
        """
        Automatically adjusts start_bet_amount, effective M, and T based on the live balance
        so that the solvency tier remains constant (surviving >= 15-17 cold rounds).
        """
        bal = float(balance if balance is not None else getattr(self, "current_balance", 0.0) or 0.0)
        s_base = float(getattr(self, "base_unit", getattr(self, "base_stake", 1.0)) or 1.0)
        
        # Calculate dynamic parameters from dual-panel engine
        p1_start, p2_start, eff_M, dyn_sl, p2_res, rat = self.compute_dual_panel_parameters(balance=bal)
        if p1_start > 0:
            self.base_unit = p1_start
            s_base = p1_start
            
        m_surv = int(math.floor(math.log2(1.0 + (max(0.0, bal) / max(0.01, s_base))))) if bal >= s_base else 0
        
        t_adjustment = 0
        old_T = self.current_T
        if m_surv < 7:
            target_T = 8 if m_surv <= 4 else 7
            if not getattr(self, "adjuster_locked", False):
                self.current_T = max(self.base_T, target_T)
                t_adjustment = self.current_T - old_T
        elif m_surv >= 12:
            target_T = 5 if m_surv >= 14 else 6
            if not getattr(self, "adjuster_locked", False):
                self.current_T = min(self.base_T, target_T)
                t_adjustment = self.current_T - old_T

        audit = self.compute_capital_survival_audit(bal, s_base)
        min_req = self.compute_minimum_balance(s_base)

        return {
            "calibrated_balance": bal,
            "calibrated_start_stake": s_base,
            "survivable_m": m_surv,
            "calibrated_T": self.current_T,
            "t_adjustment": t_adjustment,
            "solvency_tier": audit.get("solvency_tier"),
            "risk_level": audit.get("risk_level"),
            "bulletproof_min_balance": min_req.get("bulletproof_min_balance"),
            "high_safety_min_balance": min_req.get("high_safety_min_balance")
        }

    def update_lead_lag_data(self, round_data: dict):
        """
        Appends round telemetry to rolling buffer for cross-correlation micro-trend analysis.
        """
        if not round_data or not isinstance(round_data, dict):
            return
        c_mult = float(round_data.get("crash_multiplier", 0.0) or 0.0)
        win_peak = float(round_data.get("total_win_peak_kes", 0.0) or 0.0)
        p_count = float(round_data.get("player_count_peak", 0.0) or 0.0)
        
        self.lead_lag_history.append({
            "crash_multiplier": c_mult,
            "total_win_peak_kes": win_peak,
            "player_count_peak": p_count
        })

    def compute_lead_lag_signal(self, lag: int = 2) -> dict:
        """
        Computes rolling cross-correlation between total_win_peak_kes and subsequent crash_multiplier
        at lag +2. Modulates AGM decision when correlation exceeds |0.10|.
        """
        if len(self.lead_lag_history) < 25:
            return {
                "correlation": 0.0,
                "lag": lag,
                "trend_signal": "NEUTRAL",
                "active_override": False,
                "reason": "Insufficient rolling history (<25 rounds)"
            }
        
        hist = list(self.lead_lag_history)
        
        x_vals = [h.get("total_win_peak_kes", 0.0) for h in hist[:-lag]]
        y_vals = [h.get("crash_multiplier", 0.0) for h in hist[lag:]]
        
        mean_x = sum(x_vals) / len(x_vals) if x_vals else 0.0
        mean_y = sum(y_vals) / len(y_vals) if y_vals else 0.0
        
        cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(x_vals, y_vals))
        var_x = sum((x - mean_x) ** 2 for x in x_vals)
        var_y = sum((y - mean_y) ** 2 for y in y_vals)
        
        denom = math.sqrt(var_x * var_y)
        corr = (cov / denom) if denom > 1e-9 else 0.0
        
        self.lead_lag_correlations.append(corr)
        self.lead_lag_trend_signal = corr
        
        active_override = abs(corr) >= 0.10
        if corr >= 0.10:
            trend_signal = "HOT_SURGE_PREDICTED"
            reason = f"Positive lead-lag correlation (+{corr:.3f} >= +0.10 at lag +{lag}): High win activity predicts higher multipliers in 2 rounds."
        elif corr <= -0.10:
            trend_signal = "COLD_COMPRESSION_PREDICTED"
            reason = f"Negative lead-lag correlation ({corr:.3f} <= -0.10 at lag +{lag}): Contraction signals potential cold clustering in 2 rounds."
        else:
            trend_signal = "NEUTRAL"
            reason = f"Lead-lag correlation ({corr:+.3f}) within normal noise band [-0.10, +0.10]."

        return {
            "correlation": round(corr, 4),
            "lag": lag,
            "trend_signal": trend_signal,
            "active_override": active_override,
            "reason": reason
        }

    def compute_intelligent_martingale_parameters(
        self,
        balance: Optional[float] = None,
        regime_mult: float = 1.0,
        signal_quality_mult: float = 1.0
    ) -> Tuple[float, int, str]:
        """
        Intelligently determines starting stake, effective depth M, dynamic stop loss, and rebuild reserve.
        Utilizes the synchronized Dual-Panel Staking Engine.
        """
        p1_start, p2_start, eff_M, dyn_sl, p2_res, rationale = self.compute_dual_panel_parameters(
            balance=balance,
            regime_mult=regime_mult,
            signal_quality_mult=signal_quality_mult
        )
        return p1_start, eff_M, rationale

    def settle(self, won: bool, stake: float, round_no: int, actual_stake: Optional[float] = None, cashout_mult: Optional[float] = None, ts_epoch: Optional[float] = None):
        if stake <= 0:
            return
        if actual_stake is None:
            actual_stake = stake
        target_mult = float(cashout_mult if cashout_mult is not None else getattr(self, "active_seq_target_mult", 2.0) or 2.0)
        prior_dd = float(getattr(self, "active_seq_drawdown", 0.0) or 0.0)
        cfg_m = self._cfg()
        pure_surplus_only = bool(cfg_m.live.enforce_pure_surplus_vault_split) if cfg_m is not None else True

        if won:
            gross_win = float(actual_stake) * target_mult
            round_net = gross_win - float(actual_stake)
            self.profit += round_net
            total_seq_cost = prior_dd + float(actual_stake)
            was_x12 = bool(getattr(self, "active_seq_is_x12", False))
            steps_taken = int(getattr(self, "martingale_step", 0) or 0) + 1
            if getattr(self, "protection_ledger", None) is not None:
                self.last_protection_state = self.protection_ledger.record_cycle_settlement(
                    gross_win_payout=gross_win,
                    cum_seq_spent=total_seq_cost,
                    ts_epoch=ts_epoch,
                    enforce_pure_surplus_split=pure_surplus_only,
                    cumulative_session_pnl=self.profit,
                )
                self._emit_shield_ledger(round_no=round_no, snap=self.last_protection_state)
            if was_x12 and getattr(self, "shadow_event_logger", None) is not None:
                self.shadow_event_logger.log_event(
                    "x12_close",
                    payload={
                        "shadow": False,
                        "won": True,
                        "steps_taken": steps_taken,
                        "cum_seq_spent_kes": round(total_seq_cost, 2),
                        "gross_payout_kes": round(gross_win, 2),
                        "net_cycle_pnl_kes": round(gross_win - total_seq_cost, 2),
                        "reason": "CYCLE_WIN",
                        **self._acd_shadow_fields(),
                    },
                    ts_epoch=ts_epoch if ts_epoch is not None else getattr(self, "_last_obs_ts_epoch", None),
                    round_idx=round_no,
                )
            if was_x12 and getattr(self, "triangle_acd", None) is not None:
                self.triangle_acd.record_x12_outcome(True)
            # Reset martingale state
            self.active_bet_sequence = False
            self.active_seq_is_x12 = False
            self.active_seq_locked_cap = 0.0
            self.martingale_step = 0
            self.martingale_start_stake = 0.0
            self.active_seq_drawdown = 0.0
            self.active_seq_M = 0
            self.active_seq_actual_start_stake = 0.0
            self.active_seq_last_stake = 0.0

            if getattr(self, "pure_martingale", False):
                self.in_cooldown = False
                self.cooldown_remaining = 0
            else:
                # Short post-sequence cooldown (memoryless: frequency > long pauses)
                max_cd = int(getattr(self, "max_cooldown_rounds", 12))
                self.cooldown_remaining = min(max_cd, max(3, int(self.current_T)))
                self.in_cooldown = True
        else:
            self.gross_loss += actual_stake
            self.profit     -= actual_stake
            # Increment martingale step (uses actual risked stake for exact loss-free recovery drawdown)
            if self.active_bet_sequence:
                self.active_seq_drawdown = prior_dd + float(actual_stake)
                self.active_seq_last_stake = float(actual_stake)
                self.martingale_step += 1
                seq_M = int(getattr(self, "active_seq_M", self.current_M) or self.current_M)
                if self.martingale_step >= seq_M:
                    was_x12 = bool(getattr(self, "active_seq_is_x12", False))
                    if getattr(self, "protection_ledger", None) is not None:
                        self.last_protection_state = self.protection_ledger.record_cycle_settlement(
                            gross_win_payout=0.0,
                            cum_seq_spent=self.active_seq_drawdown,
                            ts_epoch=ts_epoch,
                            enforce_pure_surplus_split=pure_surplus_only,
                            cumulative_session_pnl=self.profit,
                        )
                        self._emit_shield_ledger(round_no=round_no, snap=self.last_protection_state)
                    if was_x12 and getattr(self, "shadow_event_logger", None) is not None:
                        self.shadow_event_logger.log_event(
                            "x12_close",
                            payload={
                                "shadow": False,
                                "won": False,
                                "steps_taken": self.martingale_step,
                                "cum_seq_spent_kes": round(self.active_seq_drawdown, 2),
                                "gross_payout_kes": 0.0,
                                "net_cycle_pnl_kes": round(-self.active_seq_drawdown, 2),
                                "reason": "DEPTH_CEILING_REACHED",
                                **self._acd_shadow_fields(),
                            },
                            ts_epoch=ts_epoch if ts_epoch is not None else getattr(self, "_last_obs_ts_epoch", None),
                            round_idx=round_no,
                        )
                    if was_x12 and getattr(self, "triangle_acd", None) is not None:
                        self.triangle_acd.record_x12_outcome(False)
                    # Martingale depth hit stop loss! Terminate sequence.
                    self.active_bet_sequence = False
                    self.active_seq_is_x12 = False
                    self.active_seq_locked_cap = 0.0
                    self.martingale_step = 0
                    self.martingale_start_stake = 0.0
                    self.active_seq_drawdown = 0.0
                    self.active_seq_M = 0
                    self.active_seq_actual_start_stake = 0.0
                    self.active_seq_last_stake = 0.0

        _append_csv(BETS_LOG_PATH, {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "round_id":  round_no,
            "stake":     round(stake, 4),
            "outcome":   "win" if won else "loss",
            "profit":    round(self.profit, 4),
            "T":         self.current_T,
            "M":         self.current_M,
            "reason":    self.last_reason,
        }, ["timestamp","round_id","stake","outcome","profit","T","M","reason"])

    def log_pred(self, round_no: int):
        """Best-effort prediction log — never raises (Dash callback safe)."""
        try:
            p = self.last_prediction or {}
            _append_csv(PRED_LOG_PATH, {
                "timestamp":   datetime.now(timezone.utc).isoformat(),
                "round_id":    round_no,
                "signal":      self.last_signal,
                "reason":      self.last_reason,
                "T":           p.get("T"),
                "M":           p.get("M"),
                "streak":      p.get("streak"),
                "mean_gap":    p.get("mean_gap"),
                "median_gap":  p.get("median_gap"),
                "cooldown":    p.get("cooldown"),
                "overload":    p.get("overload"),
                "cluster":     p.get("cluster"),
                "se_pause":    p.get("se_pause"),
                "profit":      round(getattr(self, "profit", 0.0) or 0.0, 4),
            }, ["timestamp","round_id","signal","reason","T","M","streak",
                "mean_gap","median_gap","cooldown","overload","cluster","se_pause","profit"])
        except Exception as e:
            try:
                logger.debug(f"log_pred skipped: {e}")
            except Exception:
                pass


# ── Global engine instance ──────────────────────────────────────────────────
if _CONFIG_MGR is not None:
    _T = int(_CONFIG_MGR.live.base_T)
    _M = int(_CONFIG_MGR.live.base_M)
    _base = float(_CONFIG_MGR.live.start_bet_amount)
    _pt = float(_CONFIG_MGR.live.profit_target)
    _sl = float(_CONFIG_MGR.live.stop_loss)
else:
    _T, _M, _base, _pt, _sl = 6, 15, 1.0, 50.0, -100.0

_engine = AGMEngine(base_unit=_base, base_T=_T, base_M=_M,
                    profit_target=_pt, stop_loss=_sl)


def run_smoke_test(n: int = 2000) -> dict:
    for p in [BETS_LOG_PATH, PRED_LOG_PATH]:
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass
    e   = AGMEngine()
    rng = random.Random(42)
    bets = wins = losses = 0
    for i in range(1, n + 1):
        crash = 2.5 if rng.random() < 0.483 else 1.0
        sig, stake, _ = e.observe(crash, i)
        e.log_pred(i)
        if sig == "BET" and stake > 0:
            bets += 1
            won  = crash >= 2.0
            wins   += int(won)
            losses += int(not won)
            e.settle(won, stake, i)
    return {
        "rounds": n, "bets": bets, "wins": wins, "losses": losses,
        "net_profit": round(e.profit, 2),
        "final_signal": e.last_signal,
        "final_T": e.current_T,
        "final_M": e.current_M,
    }


# =============================================================================
# BACKTEST ENGINE
# =============================================================================
def load_crash_sequence_for_backtest(jsonl_path: str = None, use_current_session_only: bool = True) -> list:
    path = jsonl_path or JSONL_PATH
    if not os.path.exists(path):
        return []
    records = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            rec = _parse_line(line)
            if rec is not None:
                records.append(rec)
    if not records:
        return []
    df = pd.DataFrame(records).sort_values("timestamp").reset_index(drop=True)
    if use_current_session_only:
        df_session = get_current_session_df(df)
        if len(df_session) >= 100:
            df = df_session
        else:
            print(f"⚠️ Current session has only {len(df_session)} rounds. Falling back to full historical data ({len(df)} rounds) to allow backtest.")
    return df["crash"].astype(float).tolist()


def backtest_single_run(crashes: list, base_T: int, base_M: int,
                         cooldown_factor_override: float = None,
                         base_unit: float = 1.0,
                         profit_target: float = 50.0,
                         stop_loss: float = -100.0) -> dict:
    e = AGMEngine(base_unit=base_unit, base_T=base_T, base_M=base_M,
                  profit_target=profit_target, stop_loss=stop_loss)
    e._is_backtesting = True
    if cooldown_factor_override is not None:
        e.cooldown_factor = cooldown_factor_override

    bets = wins = losses = 0
    max_drawdown = 0.0
    peak_profit = 0.0
    ruin_round = None

    for i, crash in enumerate(crashes, start=1):
        sig, stake, _ = e.observe(crash, i)
        if cooldown_factor_override is not None:
            e.cooldown_factor = cooldown_factor_override
        if sig == "BET" and stake > 0:
            bets += 1
            won = crash >= 2.0
            wins   += int(won)
            losses += int(not won)
            e.settle(won, stake, i)
            peak_profit = max(peak_profit, e.profit)
            drawdown = peak_profit - e.profit
            max_drawdown = max(max_drawdown, drawdown)
            if not e.session_active and ruin_round is None and e.profit <= stop_loss:
                ruin_round = i

    win_rate = (wins / bets) if bets else 0.0
    return {
        "base_T": base_T, "base_M": base_M,
        "cooldown_factor": cooldown_factor_override if cooldown_factor_override is not None else "adaptive",
        "rounds": len(crashes), "bets": bets, "wins": wins, "losses": losses,
        "win_rate": round(win_rate, 4),
        "net_profit": round(e.profit, 2),
        "max_drawdown": round(max_drawdown, 2),
        "ruined": ruin_round is not None,
        "ruin_round": ruin_round,
        "final_T": e.current_T, "final_M": e.current_M,
    }


def run_backtest_sweep(crashes: list = None,
                        T_range=range(3, 9),
                        M_range=(12, 15, 18),
                        cooldown_factors=(0.45, 0.55, 0.65, 0.75),
                        base_unit: float = 1.0,
                        profit_target: float = 50.0,
                        stop_loss: float = -100.0,
                        jsonl_path: str = None) -> list:
    if crashes is None:
        crashes = load_crash_sequence_for_backtest(jsonl_path)
    if len(crashes) < 100:
        return []

    results = []
    for T in T_range:
        for M in M_range:
            for cf in cooldown_factors:
                r = backtest_single_run(
                    crashes, base_T=T, base_M=M, cooldown_factor_override=cf,
                    base_unit=base_unit, profit_target=profit_target, stop_loss=stop_loss,
                )
                r["risk_adjusted_score"] = round(
                    r["net_profit"] / max(r["max_drawdown"], 1.0), 4
                )
                results.append(r)

    results.sort(key=lambda r: r["risk_adjusted_score"], reverse=True)
    return results


def save_backtest_results(results: list, path: str = "backtest_results.csv"):
    if not results:
        return
    header = list(results[0].keys())
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=header)
        w.writeheader()
        for r in results:
            w.writerow(r)


# =============================================================================
# Primary Badge, Full-Screen Backdrop & Eye-Friendly Theme System
# =============================================================================
def _find_cockpit_badge_file() -> Optional[str]:
    """Locate The Cockpit Armageddon v15.3 primary badge image on disk."""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    names = [
        "The_Cockpit_Armageddon_Trading_Badge_Updated_d97c5d81.png",
        "f35_aviator_logo_1790611390286.jpg",
        "cockpit_badge.png",
        "The_Cockpit_Badge.png",
    ]
    for badge_name in names:
        candidates = [
            os.path.join(base_dir, badge_name),
            os.path.join(base_dir, "assets", badge_name),
            os.path.join(base_dir, "src", "assets", "images", badge_name),
            os.path.join(base_dir, "public", "assets", "images", badge_name),
            os.path.join(base_dir, "dist", "assets", "images", badge_name),
            os.path.join(base_dir, "public", "assets", "aistudio", badge_name),
            os.path.join(base_dir, "..", "assets", "aistudio", badge_name),
            os.path.join(os.getcwd(), badge_name),
            os.path.join(os.getcwd(), "assets", badge_name),
            os.path.join(os.getcwd(), "src", "assets", "images", badge_name),
            os.path.join(os.getcwd(), "public", "assets", "images", badge_name),
            os.path.join(os.getcwd(), "dist", "assets", "images", badge_name),
            os.path.join(os.getcwd(), "public", "assets", "aistudio", badge_name),
        ]
        for p in candidates:
            if os.path.isfile(p):
                return p
    return None


def _find_cockpit_backdrop_file() -> Optional[str]:
    """Locate The Cockpit full-screen initialization backdrop image on disk."""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    names = ["image_4ce459cf.png", "cockpit_backdrop.png", "The_Cockpit_Backdrop.png"]
    for name in names:
        candidates = [
            os.path.join(base_dir, name),
            os.path.join(base_dir, "assets", name),
            os.path.join(base_dir, "src", "assets", "images", name),
            os.path.join(base_dir, "public", "assets", "images", name),
            os.path.join(base_dir, "dist", "assets", "images", name),
            os.path.join(base_dir, "..", "assets", "aistudio", name),
            os.path.join(os.getcwd(), name),
            os.path.join(os.getcwd(), "assets", name),
            os.path.join(os.getcwd(), "src", "assets", "images", name),
            os.path.join(os.getcwd(), "public", "assets", "images", name),
            os.path.join(os.getcwd(), "dist", "assets", "images", name),
            os.path.join(os.getcwd(), "public", "assets", "aistudio", name),
        ]
        for p in candidates:
            if os.path.isfile(p):
                return p
    return None


_BADGE_FALLBACK_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 240">'
    '<defs><radialGradient id="g" cx="50%" cy="42%" r="58%">'
    '<stop offset="0%" stop-color="#1d4ed8"/><stop offset="65%" stop-color="#0b152b"/>'
    '<stop offset="100%" stop-color="#050914"/></radialGradient>'
    '<linearGradient id="rim" x1="0%" y1="0%" x2="100%" y2="100%">'
    '<stop offset="0%" stop-color="#fbbf24"/><stop offset="50%" stop-color="#f59e0b"/>'
    '<stop offset="100%" stop-color="#38bdf8"/></linearGradient></defs>'
    '<circle cx="120" cy="120" r="114" fill="url(#g)" stroke="url(#rim)" stroke-width="5"/>'
    '<circle cx="120" cy="120" r="96" fill="none" stroke="rgba(56,189,248,0.28)" stroke-width="1.5"/>'
    '<path d="M120 34 L136 92 L192 122 L136 130 L124 166 L146 184 L120 176 L94 184 L116 166 L104 130 L48 122 L104 92 Z" '
    'fill="#e2e8f0" stroke="#38bdf8" stroke-width="2"/>'
    '<circle cx="120" cy="120" r="16" fill="none" stroke="#fbbf24" stroke-width="2.5"/>'
    '<line x1="120" y1="98" x2="120" y2="142" stroke="#fbbf24" stroke-width="2"/>'
    '<line x1="98" y1="120" x2="142" y2="120" stroke="#fbbf24" stroke-width="2"/>'
    '</svg>'
)

_BACKDROP_FALLBACK_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1600 900">'
    '<defs><radialGradient id="bg" cx="50%" cy="35%" r="75%">'
    '<stop offset="0%" stop-color="#172554"/><stop offset="50%" stop-color="#0c1428"/>'
    '<stop offset="100%" stop-color="#050811"/></radialGradient></defs>'
    '<rect width="1600" height="900" fill="url(#bg)"/>'
    '<circle cx="800" cy="360" r="320" fill="none" stroke="rgba(56,189,248,0.14)" stroke-width="2"/>'
    '<circle cx="800" cy="360" r="220" fill="none" stroke="rgba(245,158,11,0.14)" stroke-width="1.5"/>'
    '</svg>'
)

COCKPIT_BADGE_PATH = _find_cockpit_badge_file()
COCKPIT_BACKDROP_PATH = _find_cockpit_backdrop_file()
COCKPIT_BADGE_SRC = "/cockpit-badge.png"
COCKPIT_BACKDROP_SRC = "/cockpit-backdrop.png"

THEMES = {
    "light": {
        "bg": "#f4f6f9", "panel_bg": "#fbfcfd", "text": "#162032", "subtext": "#526075",
        "grid": "#e1e7ef", "border": "#d5dde8", "template": "plotly_white",
        "accent": "#2563eb", "up": "#059669", "down": "#dc2626", "flat": "#64748b",
        "watermark": "rgba(22,32,50,0.03)",
    },
    "dark": {
        "bg": "#121620", "panel_bg": "#181e2c", "text": "#e4e9f2", "subtext": "#9aa7bd",
        "grid": "#232b3d", "border": "#2d364a", "template": "plotly_dark",
        "accent": "#3b82f6", "up": "#10b981", "down": "#f05252", "flat": "#9aa7bd",
        "watermark": "rgba(228,233,242,0.03)",
    },
}


def _get_theme(theme: Optional[str]) -> dict:
    return THEMES.get(theme if theme in THEMES else "dark", THEMES["dark"])


def theme_card_style(t: dict, extra: dict = None):
    style = {
        "border": f"1px solid {t['border']}", "borderRadius": "8px", "padding": "16px 20px",
        "margin": "8px", "minWidth": "170px", "textAlign": "center",
        "boxShadow": "0 2px 6px rgba(0,0,0,0.06)", "background": t["panel_bg"],
        "color": t["text"], "flex": "1",
    }
    if extra:
        style.update(extra)
    return style


# =============================================================================
# Dash app definition
# =============================================================================
app = dash.Dash(__name__, suppress_callback_exceptions=True, update_title=None)
app.title = "THE COCKPIT · Armageddon v15.3"
server = app.server
install_auth(server, service_name="analytics", dashboard_port=int(os.environ.get("F35_DASH_PORT", "5000")))


_DB_INTEGRITY_LOCK = threading.Lock()
_DB_INTEGRITY_TTL_SEC = float(os.environ.get("F35_CHART_INTEGRITY_TTL_SEC", "60.0"))
_DB_INTEGRITY_COLD_WAIT_SEC = float(os.environ.get("F35_CHART_INTEGRITY_COLD_WAIT_SEC", "0.15"))
_DB_INTEGRITY_CACHE: Optional[Dict[str, Any]] = None
_DB_INTEGRITY_CACHE_AT = 0.0
_DB_INTEGRITY_REFRESHING = False


def _get_db_integrity_snapshot() -> Dict[str, Any]:
    global _DB_INTEGRITY_CACHE, _DB_INTEGRITY_CACHE_AT, _DB_INTEGRITY_REFRESHING
    now_mono = time.monotonic()
    done_event: Optional[threading.Event] = None
    start_bg = False

    with _DB_INTEGRITY_LOCK:
        cached = _DB_INTEGRITY_CACHE
        if cached is not None and (now_mono - _DB_INTEGRITY_CACHE_AT) < _DB_INTEGRITY_TTL_SEC:
            return dict(cached)
        if not _DB_INTEGRITY_REFRESHING:
            _DB_INTEGRITY_REFRESHING = True
            done_event = threading.Event()
            start_bg = True

    if start_bg and done_event is not None:
        target_path = str(rounds_path())

        def _bg_integrity(ev: threading.Event, path_arg: str) -> None:
            global _DB_INTEGRITY_CACHE, _DB_INTEGRITY_CACHE_AT, _DB_INTEGRITY_REFRESHING
            try:
                import db_manager as _dbm
                res = _dbm.get_integrity_status(jsonl_path=path_arg)
                if not isinstance(res, dict):
                    res = {
                        "status": "unavailable",
                        "source_of_truth": "sqlite_db_manager",
                        "error": "invalid_integrity_response",
                        "canonical_rounds": 0,
                        "db_jsonl_in_sync": False,
                        "parity_status": "unavailable",
                    }
            except Exception as exc:
                res = {
                    "status": "unavailable",
                    "source_of_truth": "sqlite_db_manager",
                    "error": str(exc),
                    "canonical_rounds": 0,
                    "db_jsonl_in_sync": False,
                    "parity_status": "unavailable",
                }
            finally:
                with _DB_INTEGRITY_LOCK:
                    _DB_INTEGRITY_CACHE = dict(res)
                    _DB_INTEGRITY_CACHE_AT = time.monotonic()
                    _DB_INTEGRITY_REFRESHING = False
                ev.set()

        t = threading.Thread(
            target=_bg_integrity,
            args=(done_event, target_path),
            name="chartpro995-integrity-refresh",
            daemon=True,
        )
        t.start()
        if cached is None and _DB_INTEGRITY_COLD_WAIT_SEC > 0:
            done_event.wait(timeout=_DB_INTEGRITY_COLD_WAIT_SEC)

    with _DB_INTEGRITY_LOCK:
        if _DB_INTEGRITY_CACHE is not None:
            return dict(_DB_INTEGRITY_CACHE)
        return {
            "status": "indexing",
            "source_of_truth": "sqlite_db_manager",
            "canonical_rounds": 0,
            "db_jsonl_in_sync": False,
            "parity_status": "indexing",
            "indexing": True,
        }


@server.route("/healthz")
def healthz():
    from flask import jsonify
    rs = get_render_stack_status()
    fh = _feed_health.snapshot()
    di = _get_db_integrity_snapshot()
    healthy = bool(rs["initialized"] and not rs["using_dummy_stubs"] and di.get("status") != "unavailable")
    return jsonify({
        "status": "ok" if healthy else "degraded",
        "service": "chartpro995",
        "port": int(os.environ.get("CHARTPRO_PORT", "8051")),
        "render_stack": rs,
        "feed_health": fh,
        "data_integrity": di,
    }), (200 if healthy else 503)


@server.route("/cockpit-badge.png")
def _serve_cockpit_badge():
    import mimetypes
    from flask import send_file, Response
    path = _find_cockpit_badge_file()
    if path:
        mime = mimetypes.guess_type(path)[0] or "image/png"
        return send_file(path, mimetype=mime, max_age=86400)
    return Response(_BADGE_FALLBACK_SVG, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=3600"})


@server.route("/cockpit-backdrop.png")
def _serve_cockpit_backdrop():
    import mimetypes
    from flask import send_file, Response
    path = _find_cockpit_backdrop_file()
    if path:
        mime = mimetypes.guess_type(path)[0] or "image/png"
        return send_file(path, mimetype=mime, max_age=86400)
    return Response(_BACKDROP_FALLBACK_SVG, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=3600"})


@server.route("/assets/images/<path:filename>")
@server.route("/src/assets/images/<path:filename>")
def _serve_chartpro_image(filename):
    from flask import send_from_directory, abort
    root_dir = os.path.dirname(os.path.abspath(__file__))
    for candidate in (
        os.path.join(root_dir, "src", "assets", "images"),
        os.path.join(root_dir, "public", "assets", "images"),
        os.path.join(root_dir, "dist", "assets", "images"),
    ):
        if os.path.isfile(os.path.join(candidate, filename)):
            return send_from_directory(candidate, filename)
    abort(404)


@server.route("/favicon.ico")
def _serve_chartpro_favicon():
    return _serve_cockpit_badge()


@server.route("/api/network-health")
@allowed_roles("ceo", "supervisor")
def _api_network_health():
    from flask import jsonify
    fh = _feed_engine.get_health_fast()
    if _NET_GUARDIAN is not None:
        _NET_GUARDIAN.report_feed_health(
            state=fh.state,
            last_data_age_sec=fh.last_data_age_sec,
            gap_breaks_in_window=fh.gap_breaks_in_window,
        )
        return jsonify(_NET_GUARDIAN.get_snapshot().to_dict())
    return jsonify({
        "posture": "NET_GREEN" if fh.state == "ONLINE" else "NET_CAUTIOUS",
        "live_bets_allowed": fh.state == "ONLINE",
        "feed_state": fh.state,
        "feed_age_sec": fh.last_data_age_sec,
    })


@server.route("/api/boot-status")
@allowed_roles("ceo", "supervisor")
def _api_boot_status():
    from flask import jsonify
    fh = _feed_engine.get_health_fast()
    rh = _feed_health.snapshot()
    rs = get_render_stack_status()
    di = _get_db_integrity_snapshot()
    net = _NET_GUARDIAN.get_snapshot().to_dict() if _NET_GUARDIAN is not None else {"posture": "NET_GREEN", "score": 100}
    return jsonify({
        "feed_state": fh.state,
        "feed_health": rh,
        "render_stack": rs,
        "data_integrity": di,
        "callbacks": _CALLBACK_TELEMETRY.snapshot(),
        "schedulers": {k: s.snapshot() for k, s in _SCHEDULERS.items()},
        "loaded_rows": int(fh.loaded_rows or 0),
        "total_indexed_rows": int(fh.total_indexed_rows or 0),
        "network_posture": net.get("posture", "NET_GREEN"),
        "network_score": net.get("score", 100),
        "ready": bool(rs["initialized"] and not rs["using_dummy_stubs"] and fh.state in ("ONLINE", "WAITING")),
    })

threshold_options = [{"label": f"≥ {t}", "value": t} for t in THRESHOLDS]

_ALL_INDICATOR_OPTIONS = [
    {"label": "Moving Average (Price)", "value": "MA"},
    {"label": "RSI (Wilder)", "value": "RSI"},
    {"label": "MACD (12, 26, 9)", "value": "MACD"},
    {"label": "Bollinger Bands", "value": "BB"},
    {"label": "Volume (Total Bets — Directional)", "value": "VOL"},
    {"label": "Volume Moving Average", "value": "VOL_MA"},
    {"label": "Player Count (Directional)", "value": "PLAYERS"},
    {"label": "Player Count Moving Average", "value": "PLAYERS_MA"},
    {"label": "Tracked Pre-Hit Streak", "value": "TRACKED"},
    {"label": "Tracked Streak Moving Average", "value": "TRACKED_MA"},
]
_MANUAL_INDICATOR_OPTIONS = [
    {"label": "Moving Average (Price)", "value": "MA"},
    {"label": "RSI (Wilder)", "value": "RSI"},
    {"label": "MACD (12, 26, 9)", "value": "MACD"},
    {"label": "Bollinger Bands", "value": "BB"},
    {"label": "Tracked Pre-Hit Streak", "value": "TRACKED"},
    {"label": "Tracked Streak Moving Average", "value": "TRACKED_MA"},
]
INDICATOR_OPTIONS = _MANUAL_INDICATOR_OPTIONS if MANUAL_MODE else _ALL_INDICATOR_OPTIONS
DEFAULT_INDICATORS = ["MA", "RSI", "MACD"] if MANUAL_MODE else ["MA", "RSI", "MACD", "VOL"]

# Layout
app.layout = html.Div([
    # Store settings locally across refreshes
    dcc.Store(id="theme-store", data="dark", storage_type="local"),
    dcc.Store(id="manual-last-ts", data=""),
    dcc.Store(id="agm-mode-store", data="auto"),
    dcc.Store(id="drawing-draft-store", data=None),
    dcc.Store(id="drawing-version-store", data=0),
    dcc.Store(id="splash-done-store", data=False),
    dcc.Store(id="splash-stage-store", data={
        "pct": 20, "stage": 1,
        "label": "Command: Weapons free — engage target lock. Mounting 50K archive index...",
        "auto_done": False, "rows": 0,
    }),
    dcc.Store(id="splash-audio-muted", data=False, storage_type="local"),

    # ── Startup Splash / Loading Screen with Full-Screen Backdrop & Primary Badge ────────
    html.Div([
        html.Div([
            html.Div([
                html.Img(
                    id="splash-badge-img",
                    src=COCKPIT_BADGE_SRC,
                    alt="The Cockpit Armageddon v15.3 Primary Badge",
                    style={"width": "168px", "height": "168px", "borderRadius": "50%",
                           "objectFit": "contain", "border": "2px solid rgba(245,158,11,0.55)",
                           "background": "rgba(10,16,30,0.92)",
                           "boxShadow": "0 0 38px rgba(59,130,246,0.34), 0 0 18px rgba(245,158,11,0.22)"},
                ),
            ], style={"display": "flex", "justifyContent": "center", "marginBottom": "16px"}),
            # Exact vertical text stack directly below badge:
            html.H1("THE COCKPIT",
                    style={"margin": "0 0 4px 0", "fontSize": "28px", "fontWeight": "900",
                           "letterSpacing": "0.08em", "textAlign": "center", "color": "#f8fafc",
                           "textShadow": "0 2px 14px rgba(0,0,0,0.65)"}),
            html.Div("WE LOCK, WE STRIKE, IT NEVER ESCAPES.",
                     style={"margin": "0 0 6px 0", "fontSize": "12px", "fontWeight": "800",
                            "letterSpacing": "0.18em", "textAlign": "center", "color": "#fbbf24",
                            "textShadow": "0 1px 10px rgba(245,158,11,0.35)"}),
            html.Div("Armageddon v15.3 · Version 15.3",
                     style={"fontSize": "11px", "fontWeight": "600", "letterSpacing": "0.14em",
                            "textTransform": "uppercase", "textAlign": "center", "color": "#94a3b8",
                            "marginBottom": "20px"}),
            html.Div([
                html.Span(id="splash-stage-label",
                          children="Command: Weapons free — engage target lock. Mounting 50K archive index...",
                          style={"fontSize": "12px", "fontWeight": "600", "color": "#e2e8f0"}),
                html.Span(id="splash-progress-pct", children="20%",
                          style={"fontSize": "12px", "fontWeight": "800", "color": "#38bdf8",
                                 "fontVariantNumeric": "tabular-nums", "marginLeft": "10px"}),
            ], style={"display": "flex", "justifyContent": "space-between", "alignItems": "center", "marginBottom": "8px"}),
            html.Div([
                html.Div(id="splash-progress-fill",
                         style={"width": "20%", "height": "100%", "borderRadius": "999px",
                                "background": "linear-gradient(90deg, #2563eb, #38bdf8, #f59e0b)",
                                "transition": "width 0.25s ease"}),
            ], style={"width": "100%", "height": "8px", "borderRadius": "999px",
                      "backgroundColor": "rgba(30,41,59,0.9)", "overflow": "hidden", "marginBottom": "14px"}),
            html.Div([
                html.Div(id="splash-radio-transcript",
                         children="COMMS [CH-1]: Command — Weapons free. Pilot — Target locked.",
                         style={"fontSize": "11px", "fontFamily": "Consolas, monospace",
                                "color": "#bae6fd", "letterSpacing": "0.02em"}),
                html.Div(id="splash-audio-hint",
                         children="Radio telemetry active · Click anywhere if browser pauses audio",
                         style={"fontSize": "10px", "color": "#94a3b8", "marginTop": "4px"}),
            ], style={"padding": "10px 12px", "borderRadius": "8px",
                      "backgroundColor": "rgba(8,14,28,0.72)",
                      "border": "1px solid rgba(56,189,248,0.22)", "marginBottom": "16px"}),
            html.Div([
                html.Button("🔊 Radio Audio: ON", id="splash-audio-toggle-btn", n_clicks=0,
                            style={"padding": "8px 14px", "borderRadius": "6px",
                                   "border": "1px solid rgba(148,163,184,0.35)",
                                   "backgroundColor": "rgba(15,23,42,0.82)", "color": "#e2e8f0",
                                   "fontWeight": "600", "fontSize": "12px", "cursor": "pointer"}),
                html.Button("Enter Cockpit →", id="splash-dismiss-btn", n_clicks=0,
                            style={"padding": "8px 18px", "borderRadius": "6px", "border": "none",
                                   "backgroundColor": "#2563eb", "color": "#ffffff",
                                   "fontWeight": "700", "fontSize": "12px", "cursor": "pointer",
                                   "boxShadow": "0 4px 16px rgba(37,99,235,0.4)"}),
            ], style={"display": "flex", "justifyContent": "space-between", "alignItems": "center", "gap": "10px"}),
            html.Div(id="splash-audio-sink", style={"display": "none"}),
        ], id="cockpit-splash-card",
           style={"width": "100%", "maxWidth": "500px", "padding": "30px 32px", "borderRadius": "18px",
                  "backgroundColor": "rgba(13, 19, 33, 0.84)", "backdropFilter": "blur(14px)",
                  "border": "1px solid rgba(245, 158, 11, 0.35)",
                  "boxShadow": "0 24px 64px rgba(0,0,0,0.65)"}),
    ], id="cockpit-splash-overlay",
       style={"display": "flex", "position": "fixed", "inset": "0", "zIndex": "999999",
              "alignItems": "center", "justifyContent": "center", "padding": "24px",
              "backgroundColor": "#080d18",
              "backgroundImage": f"radial-gradient(circle at 50% 35%, rgba(16,26,48,0.45) 0%, rgba(8,13,24,0.82) 68%, rgba(5,9,18,0.95) 100%), url('{COCKPIT_BACKDROP_SRC}')",
              "backgroundSize": "cover", "backgroundPosition": "center center",
              "backgroundRepeat": "no-repeat"}),

    # ── Manual-entry panel (visible in --manual mode) ─────────────
    html.Div([
        html.Div([
            html.Span("📝 MANUAL ENTRY PANEL", style={"fontWeight": "800", "fontSize": "14px",
                                               "letterSpacing": "0.5px", "color": "#ff9800"}),
            html.Span("  — Input crash multiplier below to log manually",
                      style={"fontSize": "13px", "opacity": "0.8"}),
        ], style={"marginBottom": "12px"}),
        html.Div([
            dcc.Input(
                id="manual-crash-input",
                type="number", min=1.0, step=0.01,
                placeholder="e.g. 2.35",
                style={"width": "140px", "fontSize": "16px", "padding": "8px 12px",
                       "borderRadius": "6px", "marginRight": "10px", "fontWeight": "bold"},
            ),
            html.Button("✅ Submit", id="manual-submit-btn", n_clicks=0,
                        style={"padding": "8px 22px", "fontWeight": "700", "fontSize": "14px",
                               "borderRadius": "6px", "border": "none",
                               "backgroundColor": "#ff9800", "color": "#000",
                               "cursor": "pointer", "marginRight": "16px"}),
            html.Span(id="manual-status", style={"fontSize": "13px", "fontWeight": "600"}),
        ], style={"display": "flex", "alignItems": "center", "flexWrap": "wrap", "gap": "6px"}),
        html.Div(id="manual-last-entries",
                 style={"marginTop": "12px", "fontSize": "13px", "opacity": "0.85"}),
    ], id="manual-panel",
       style={"border": "1px solid #ff9800", "borderRadius": "8px",
              "padding": "16px 20px", "margin": "16px", "background": "rgba(255, 152, 0, 0.03)"}),

    html.Div(
        "🤖 Reading data live from scraper logs." if not MANUAL_MODE else "",
        style={"textAlign":"center","fontSize":"12px","opacity":"0.5","marginTop":"10px","marginBottom":"10px"}
    ),

    # ---- Top header bar ----
    html.Div([
        html.Div([
            html.Img(
                src=COCKPIT_BADGE_SRC,
                alt="The Cockpit Armageddon v15.3",
                style={"width": "40px", "height": "40px", "borderRadius": "50%",
                       "objectFit": "contain", "marginRight": "12px",
                       "border": "1px solid rgba(245,158,11,0.45)", "backgroundColor": "#0e131e"},
            ),
            html.Div([
                html.Div("THE COCKPIT", style={"fontSize": "18px", "fontWeight": "800", "letterSpacing": "-0.02em", "lineHeight": "1.15"}),
                html.Div("Armageddon v15.3 · Aviator Streak Terminal Pro", style={"fontSize": "11px", "fontWeight": "600", "opacity": "0.72", "letterSpacing": "0.04em"}),
            ]),
        ], style={"display": "flex", "alignItems": "center"}),
        html.Div(id="status-bar", style={"fontSize": "14px", "fontWeight": "500"}),
        # Top-right AGM status block
        html.Div([
            html.Div(id="agm-signal-box",
                     style={"display":"inline-block","padding":"6px 14px","borderRadius":"6px",
                            "fontWeight":"bold","fontSize":"16px","marginRight":"12px"}),
            html.Div(id="agm-last15",
                     style={"display":"inline-block","fontSize":"13px","fontWeight":"600"}),
        ], style={"display":"flex","alignItems":"center","flexWrap":"wrap","gap":"6px"}),
        html.Div([
            html.Button("🌙 Dark", id="theme-toggle-btn", n_clicks=0,
                        style={"padding": "8px 16px", "borderRadius": "6px", "border": "none",
                               "cursor": "pointer", "fontWeight": "600"}),
            html.Button("📖 Operational Guide", id="guide-toggle-btn", n_clicks=0,
                        style={"padding": "8px 16px", "borderRadius": "6px", "border": "none",
                               "cursor": "pointer", "fontWeight": "600", "marginLeft": "8px",
                               "backgroundColor": "#009688", "color": "#ffffff"}),
            html.Button("📥 Download .py", id="download-btn", n_clicks=0,
                        style={"padding": "8px 16px", "borderRadius": "6px", "border": "none",
                               "cursor": "pointer", "fontWeight": "600", "marginLeft": "8px"}),
            dcc.Download(id="download-script"),
        ], style={"display": "flex", "alignItems": "center"}),
    ], id="top-bar", style={"display": "flex", "justifyContent": "space-between",
                             "alignItems": "center", "padding": "16px 24px",
                             "flexWrap": "wrap", "gap": "12px"}),

    # Collapsible Operational Guide
    html.Div([
        html.H3("📖 Operational Guide & Diagnostic Reference", style={"textAlign": "center", "fontWeight": "800", "marginBottom": "20px"}),
        dcc.Tabs(id="guide-tabs", value="signals", children=[
            dcc.Tab(label="📶 Signals & Metrics", value="signals",
                    style={"padding": "10px 16px", "fontWeight": "bold"},
                    selected_style={"padding": "10px 16px", "fontWeight": "bold", "borderTop": "3px solid #009688"}),
            dcc.Tab(label="📈 Betting Strategy & AGM", value="strategy",
                    style={"padding": "10px 16px", "fontWeight": "bold"},
                    selected_style={"padding": "10px 16px", "fontWeight": "bold", "borderTop": "3px solid #009688"}),
            dcc.Tab(label="🎨 System Colors", value="colors",
                    style={"padding": "10px 16px", "fontWeight": "bold"},
                    selected_style={"padding": "10px 16px", "fontWeight": "bold", "borderTop": "3px solid #009688"}),
            dcc.Tab(label="🌐 Dual-Channel Intercept", value="architecture",
                    style={"padding": "10px 16px", "fontWeight": "bold"},
                    selected_style={"padding": "10px 16px", "fontWeight": "bold", "borderTop": "3px solid #009688"}),
            dcc.Tab(label="⚙️ Calibration & Logs", value="calibration",
                    style={"padding": "10px 16px", "fontWeight": "bold"},
                    selected_style={"padding": "10px 16px", "fontWeight": "bold", "borderTop": "3px solid #009688"}),
            dcc.Tab(label="🤖 Auto Betting & UI Monitor", value="autobetting",
                    style={"padding": "10px 16px", "fontWeight": "bold"},
                    selected_style={"padding": "10px 16px", "fontWeight": "bold", "borderTop": "3px solid #009688"}),
        ], style={"height": "40px", "marginBottom": "20px"}),
        html.Div(id="guide-tabs-content")
    ], id="guide-panel-container", style={"display": "none"}),

    # Persistent Dropdown View Selector (eliminates vertical bloat without unmounting callbacks)
    html.Div([
        html.Label("Dashboard View:", style={"fontWeight": "700", "fontSize": "13px", "marginRight": "10px"}),
        dcc.Dropdown(
            id="dashboard-view-select",
            options=[
                {"label": "All / Overview (Full Dashboard)", "value": "all"},
                {"label": "Chart Terminal + Counters & SHTC", "value": "chart_focus"},
                {"label": "Streak Counters & SHTC Residuals", "value": "counters_shtc"},
                {"label": "Real-Time Multiplier Chart Only", "value": "chart_only"},
                {"label": "Streak Stats & Binary Pre/Post Gaps", "value": "stats_binary"},
                {"label": "Markov Transition & Entry Advisor", "value": "advisor"},
                {"label": "AGM Engine, NRO & Backtest Sweep", "value": "agm_nro"},
                {"label": "Multiplier Distribution & Renewal Gaps", "value": "dist"},
            ],
            value="all",
            clearable=False,
            searchable=False,
            style={"width": "340px", "fontSize": "13px", "color": "#111827"},
            persistence=True,
            persistence_type="local",
        ),
    ], id="dashboard-view-bar", style={"display": "flex", "alignItems": "center", "justifyContent": "center",
                                      "flexWrap": "wrap", "gap": "8px", "padding": "10px 16px",
                                      "margin": "0 16px 14px 16px", "borderRadius": "8px",
                                      "border": "1px solid rgba(128,128,128,0.22)",
                                      "background": "rgba(128,128,128,0.06)"}),

    html.Div([
        # Counter cards row
        html.Div(id="counters-row",
                 style={"display": "flex", "flexWrap": "wrap", "gap": "10px",
                        "justifyContent": "center", "padding": "0 16px"}),

        # Signal–Hit Timing Calibrator (residuals) — high thresholds incl. 250
        html.Div([
            html.H4("⏱️ Signal timing residuals (SHTC)", id="shtc-title",
                    style={"textAlign": "center", "fontWeight": "700", "fontSize": "15px",
                           "margin": "12px 0 6px 0"}),
            html.Div(id="shtc-residuals-panel",
                     style={"overflowX": "auto", "padding": "0 12px 8px 12px"}),
        ], id="shtc-panel-wrap"),

        html.Hr(id="hr-1", style={"margin": "16px 0"}),
    ], id="sec-counters-shtc", style={"display": "block"}),

    # ---- Chart section ----
    html.Div([
        html.H3("📈 Real-Time Multiplier Feed & Analytics", id="chart-title",
                style={"textAlign": "center", "fontWeight": "700", "fontSize": "20px", "marginBottom": "16px"}),
        
        # Configuration Grid for controls
        html.Div([
            html.Div([
                html.Label("Chart threshold:", style={"fontWeight": "600", "fontSize": "13px", "marginBottom": "4px", "display": "block"}),
                dcc.Dropdown(id="chart-threshold", options=threshold_options,
                             value=2.0, clearable=False, style={"width": "120px"},
                             persistence=True, persistence_type="local"),
            ], style={"margin": "8px", "flex": "1", "minWidth": "120px"}),

            html.Div([
                html.Label("Indicators:", style={"fontWeight": "600", "fontSize": "13px", "marginBottom": "4px", "display": "block"}),
                dcc.Dropdown(
                    id="indicator-select",
                    options=INDICATOR_OPTIONS,
                    multi=True, value=DEFAULT_INDICATORS, style={"width": "100%"},
                    persistence=True, persistence_type="local",
                ),
            ], style={"margin": "8px", "flex": "2", "minWidth": "240px"}),

            html.Div([
                html.Label("Points to display:", style={"fontWeight": "600", "fontSize": "13px", "marginBottom": "4px", "display": "block"}),
                dcc.Dropdown(
                    id="points-limit",
                    options=[
                        {"label": "Last 100", "value": 100},
                        {"label": "Last 300", "value": 300},
                        {"label": "Last 1000", "value": 1000},
                        {"label": "Last 5000", "value": 5000},
                        {"label": "Last 15000", "value": 15000},
                        {"label": "Last 50000", "value": 50000},
                        {"label": "All (Full History)", "value": -1},
                    ],
                    value=1000, clearable=False, style={"width": "170px"},
                    persistence=True, persistence_type="local",
                ),
            ], style={"margin": "8px", "flex": "1", "minWidth": "170px"}),

            html.Div([
                html.Label("X-Axis Timeline:", style={"fontWeight": "600", "fontSize": "13px", "marginBottom": "4px", "display": "block"}),
                dcc.Dropdown(
                    id="axis-mode",
                    options=[
                        {"label": "Compressed Rounds (No Gaps)", "value": "index"},
                        {"label": "Wall-Clock Time", "value": "time"},
                    ],
                    value="index", clearable=False, style={"width": "210px"},
                    persistence=True, persistence_type="local",
                ),
            ], style={"margin": "8px", "flex": "1", "minWidth": "190px"}),

            html.Div([
                html.Label("Y-Scale / Vol Dir:", style={"fontWeight": "600", "fontSize": "13px", "marginBottom": "4px", "display": "block"}),
                html.Div([
                    dcc.Dropdown(
                        id="y-scale-mode",
                        options=[{"label": "Log", "value": "log"}, {"label": "Linear", "value": "linear"}],
                        value="log", clearable=False, style={"width": "95px"},
                        persistence=True, persistence_type="local",
                    ),
                    dcc.Dropdown(
                        id="vol-compare-mode",
                        options=[
                            {"label": "vs Prev (i-1)", "value": "prev"},
                            {"label": "vs Next (i+1)", "value": "next"},
                        ],
                        value="prev", clearable=False, style={"width": "130px"},
                        persistence=True, persistence_type="local",
                    ),
                ], style={"display": "flex", "gap": "6px"}),
            ], style={"margin": "8px", "flex": "1", "minWidth": "230px"}),
        ], style={"display": "flex", "flexWrap": "wrap", "justifyContent": "center", "padding": "0 16px"}),

        # Interactive Drawing Toolbar
        html.Div([
            html.Span("Chart Tools:", style={"fontWeight": "700", "fontSize": "12px", "marginRight": "6px"}),
            dcc.RadioItems(
                id="drawing-tool-mode",
                options=[
                    {"label": " Crosshair", "value": "none"},
                    {"label": " Trend Line (2-click)", "value": "trendline"},
                    {"label": " H-Level S/R (1-click)", "value": "sr_level"},
                    {"label": " S/R Zone (2-click)", "value": "sr_zone"},
                ],
                value="none",
                inline=True,
                labelStyle={"marginRight": "12px", "fontSize": "12px", "fontWeight": "600", "cursor": "pointer"},
            ),
            html.Button("Undo Drawing", id="drawing-undo-btn", n_clicks=0,
                        style={"padding": "4px 10px", "fontSize": "12px", "borderRadius": "4px",
                               "border": "1px solid #555", "cursor": "pointer", "marginLeft": "8px"}),
            html.Button("Clear All", id="drawing-clear-btn", n_clicks=0,
                        style={"padding": "4px 10px", "fontSize": "12px", "borderRadius": "4px",
                               "border": "1px solid #f23645", "color": "#f23645", "background": "transparent",
                               "cursor": "pointer", "marginLeft": "6px"}),
            html.Span(id="drawing-hint-text", style={"fontSize": "12px", "marginLeft": "10px", "opacity": "0.8"}),
        ], style={"display": "flex", "flexWrap": "wrap", "alignItems": "center", "justifyContent": "center",
                  "padding": "8px 16px", "gap": "6px"}),

        # Technical sliders row
        html.Div([
            html.Div([
                html.Label("MA period:", style={"fontWeight": "600", "fontSize": "12px", "marginBottom": "4px", "display": "block"}),
                dcc.Slider(id="ma-period", min=2, max=100, step=1, value=DEFAULT_MA_PERIOD,
                           marks={i: str(i) for i in range(0, 101, 20)},
                           persistence=True, persistence_type="local"),
            ], style={"margin": "12px", "width": "180px"}),

            html.Div([
                html.Label("RSI period:", style={"fontWeight": "600", "fontSize": "12px", "marginBottom": "4px", "display": "block"}),
                dcc.Slider(id="rsi-period", min=2, max=50, step=1, value=DEFAULT_RSI_PERIOD,
                           marks={i: str(i) for i in range(0, 51, 10)},
                           persistence=True, persistence_type="local"),
            ], style={"margin": "12px", "width": "180px"}),

            html.Div([
                html.Label("MACD (fast/slow/sig):", style={"fontWeight": "600", "fontSize": "12px", "marginBottom": "4px", "display": "block"}),
                html.Div([
                    dcc.Input(id="macd-fast", type="number", min=2, max=50, value=DEFAULT_MACD_FAST,
                              style={"width": "52px", "padding": "3px 6px", "borderRadius": "4px", "fontSize": "12px"}),
                    dcc.Input(id="macd-slow", type="number", min=5, max=100, value=DEFAULT_MACD_SLOW,
                              style={"width": "52px", "padding": "3px 6px", "borderRadius": "4px", "fontSize": "12px"}),
                    dcc.Input(id="macd-signal", type="number", min=2, max=50, value=DEFAULT_MACD_SIGNAL,
                              style={"width": "52px", "padding": "3px 6px", "borderRadius": "4px", "fontSize": "12px"}),
                ], style={"display": "flex", "gap": "6px"}),
            ], style={"margin": "12px", "width": "180px"}),

            html.Div([
                html.Label("BB period / std:", style={"fontWeight": "600", "fontSize": "12px", "marginBottom": "4px", "display": "block"}),
                dcc.Slider(id="bb-period", min=2, max=100, step=1, value=DEFAULT_BB_PERIOD,
                           marks={i: str(i) for i in range(0, 101, 20)},
                           persistence=True, persistence_type="local"),
                html.Div(style={"height": "10px"}),
                dcc.Slider(id="bb-std", min=0.5, max=4, step=0.1, value=DEFAULT_BB_STD,
                           marks={i: str(i) for i in range(1, 5)},
                           persistence=True, persistence_type="local"),
            ], style={"margin": "12px", "width": "200px"}),

            html.Div([
                html.Label("Volume MA period:", style={"fontWeight": "600", "fontSize": "12px", "marginBottom": "4px", "display": "block"}),
                dcc.Slider(id="vol-ma-period", min=2, max=100, step=1, value=DEFAULT_VOL_MA_PERIOD,
                           marks={i: str(i) for i in range(0, 101, 20)},
                           persistence=True, persistence_type="local"),
            ], style={"margin": "12px", "width": "180px"}),

            html.Div([
                html.Label("Players MA period:", style={"fontWeight": "600", "fontSize": "12px", "marginBottom": "4px", "display": "block"}),
                dcc.Slider(id="players-ma-period", min=2, max=100, step=1, value=DEFAULT_PLAYERS_MA_PERIOD,
                           marks={i: str(i) for i in range(0, 101, 20)},
                           persistence=True, persistence_type="local"),
            ], style={"margin": "12px", "width": "180px"}),

            html.Div([
                html.Label("Tracked-streak MA:", style={"fontWeight": "600", "fontSize": "12px", "marginBottom": "4px", "display": "block"}),
                dcc.Slider(id="tracked-ma-period", min=2, max=50, step=1, value=DEFAULT_TRACKED_MA_PERIOD,
                           marks={i: str(i) for i in range(0, 51, 10)},
                           persistence=True, persistence_type="local"),
            ], style={"margin": "12px", "width": "180px"}),
        ], style={"display": "flex", "flexWrap": "wrap", "justifyContent": "center", "padding": "0 16px", "gap": "10px"}),

        dcc.Graph(id="crash-graph", responsive=True, style={"height": "78vh", "width": "100%"},
                  config={"displayModeBar": True, "scrollZoom": True, "edits": {"shapePosition": True}}),
        html.Hr(id="hr-2", style={"margin": "16px 0"}),
    ], id="sec-chart", style={"display": "block"}),

    # ---- Stats & Binary panels side by side ----
    html.Div([
        html.Div([
            html.Div([
                html.H3("📊 Streak Stats", id="stats-title", style={"textAlign": "center", "fontWeight": "700"}),
                html.Div([
                    html.Label("Stats threshold:", style={"fontWeight": "500", "fontSize": "12px", "marginRight": "8px"}),
                    dcc.Dropdown(id="stats-threshold", options=threshold_options,
                                 value=2.0, clearable=False, style={"width": "110px", "display": "inline-block"},
                                 persistence=True, persistence_type="local"),
                ], style={"textAlign": "center", "marginBottom": "12px"}),
                html.Div(id="stats-div"),
            ], style={"flex": "1", "minWidth": "320px", "margin": "12px", "padding": "16px", "borderRadius": "8px"}),

            html.Div([
                html.H3("🔢 Binary Sequence", id="binary-title", style={"textAlign": "center", "fontWeight": "700"}),
                html.Div([
                    html.Label("Binary threshold:", style={"fontWeight": "500", "fontSize": "12px", "marginRight": "8px"}),
                    dcc.Dropdown(id="binary-threshold", options=threshold_options,
                                 value=2.0, clearable=False, style={"width": "110px", "display": "inline-block"},
                                 persistence=True, persistence_type="local"),
                ], style={"textAlign": "center", "marginBottom": "12px"}),
                html.Div(id="binary-div"),
            ], style={"flex": "1", "minWidth": "320px", "margin": "12px", "padding": "16px", "borderRadius": "8px"}),
        ], style={"display": "flex", "flexWrap": "wrap", "justifyContent": "center", "padding": "0 16px"}),
        html.Hr(id="hr-advisor-divider"),
    ], id="sec-stats-binary", style={"display": "block"}),

    # ---- Transition Matrix & Entry Advisor ----
    html.Div([
        html.Div([
            html.H3("🔄 Streak Transition & Entry Advisor", style={"textAlign": "center", "fontWeight": "700"}),
            html.Div([
                html.Div([
                    html.Label("Advisor threshold:", style={"fontWeight": "500", "fontSize": "12px", "display": "block", "marginBottom": "4px"}),
                    dcc.Dropdown(id="advisor-threshold", options=threshold_options,
                                 value=2.0, clearable=False, style={"width": "120px", "margin": "auto"},
                                 persistence=True, persistence_type="local"),
                ], style={"display": "inline-block", "margin": "8px"}),
                html.Div([
                    html.Label("Strategy:", style={"fontWeight": "500", "fontSize": "12px", "display": "block", "marginBottom": "4px"}),
                    dcc.Dropdown(
                        id="advisor-strategy",
                        options=[
                            {"label": "Conservative (shorter next)", "value": "conservative"},
                            {"label": "Aggressive (immediate hit)", "value": "aggressive"},
                        ],
                        value="conservative", clearable=False, style={"width": "200px", "margin": "auto"},
                        persistence=True, persistence_type="local",
                    ),
                ], style={"display": "inline-block", "margin": "8px"}),
            ], style={"display": "flex", "flexWrap": "wrap", "justifyContent": "center", "marginBottom": "16px"}),
            html.Div(id="advisor-div", style={"textAlign": "center", "fontSize": "16px", "margin": "12px"}),
            html.Div(id="transition-matrix-div", style={"overflowX": "auto", "maxWidth": "100%", "padding": "12px"}),
        ], style={"margin": "24px 16px"}),
        html.Hr(id="hr-agm"),
    ], id="sec-advisor", style={"display": "block"}),

    # ── AGM Engine Status panel ────────────────────────────────────────
    html.Div([
        html.Div([
            html.H3("📡 AGM Prediction Engine", style={"textAlign":"center", "fontWeight": "700"}),
            html.Div([
                html.Label("Engine mode:", style={"marginRight":"8px", "fontWeight": "500"}),
                dcc.Dropdown(
                    id="agm-mode-dropdown",
                    options=[
                        {"label": "Auto (engine monitors + logs)", "value": "auto"},
                        {"label": "Observe only (no CSV write)",   "value": "observe"},
                    ],
                    value="auto", clearable=False,
                    style={"width":"240px","display":"inline-block"},
                    persistence=True, persistence_type="local",
                ),
            ], style={"textAlign":"center","marginBottom":"16px"}),
            html.Div(id="agm-status-div",
                     style={"textAlign":"center","fontSize":"15px","padding":"12px", "borderRadius": "8px", "margin": "0 auto", "maxWidth": "900px"}),

            # ── Neural Regime Optimizer Dashboard ────────────────────────────────
            html.Hr(id="hr-nro", style={"margin": "24px 0"}),
            html.Div([
                html.H3("🧠 Neural Regime Optimizer (NRO) Dashboard", style={"textAlign":"center", "fontWeight": "800"}),
                html.P("Real-time deep learning and regime shift detection using MLP online learning",
                       style={"textAlign":"center", "fontSize":"13px", "opacity":"0.7", "marginTop":"-8px", "marginBottom":"16px"}),

                # Grid of stats (adjustments, MAE, active bounds)
                html.Div([
                    html.Div(id="nro-metric-predicted-disparity", style={"flex": "1", "minWidth": "220px"}),
                    html.Div(id="nro-metric-adjustments", style={"flex": "1", "minWidth": "220px"}),
                    html.Div(id="nro-metric-mae", style={"flex": "1", "minWidth": "220px"}),
                    html.Div(id="nro-metric-bounds", style={"flex": "1", "minWidth": "220px"}),
                ], style={"display": "flex", "flexWrap": "wrap", "justifyContent": "center", "padding": "0 16px"}),

                # Dual Charts (Regime transitions & MAE tracking)
                html.Div([
                    html.Div([
                        dcc.Graph(id="nro-transitions-graph", config={"displayModeBar": False}),
                    ], style={"flex": "1", "minWidth": "450px", "padding": "8px"}),
                    html.Div([
                        dcc.Graph(id="nro-mae-graph", config={"displayModeBar": False}),
                    ], style={"flex": "1", "minWidth": "450px", "padding": "8px"}),
                ], style={"display": "flex", "flexWrap": "wrap", "justifyContent": "center", "margin": "16px 0"}),
            ], style={"margin": "24px 16px"}),

            # ── Backtest engine trigger ──────────────────────────────────────
            html.Hr(style={"margin":"20px 0"}),
            html.Div([
                html.Button("🔬 Run Parameter Sweep Backtest", id="backtest-run-btn", n_clicks=0,
                            style={"padding":"12px 28px","fontWeight":"700","fontSize":"14px",
                                   "borderRadius":"6px","border":"none","cursor":"pointer",
                                   "backgroundColor":"#8957e5","color":"#fff", "boxShadow": "0 2px 8px rgba(137,87,229,0.3)"}),
                html.Span("  Sweeps T×M×cooldown against current-session history",
                          style={"fontSize":"12px","marginLeft":"12px","opacity":"0.7"}),
            ], style={"textAlign":"center","marginBottom":"16px"}),
            dcc.Loading(
                html.Div(id="backtest-results-div",
                         style={"overflowX":"auto","maxWidth":"100%","padding":"12px"}),
                type="circle",
            ),
        ], style={"margin":"24px 16px"}),
        html.Hr(style={"margin":"24px 0", "borderColor": "rgba(128,128,128,0.2)"}),
    ], id="sec-agm-nro", style={"display": "block"}),

    # ── Multiplier Distribution & Statistical Gap Analysis ───────────
    html.Div([
        html.Div([
            html.H3("📊 Crash Multiplier Distribution & Statistical Gap Analysis", style={"textAlign": "center", "fontWeight": "800"}),
            html.P("Real-time multiplier occurrences, probability density function (PDF), and live gap/renewal analysis",
                   style={"textAlign": "center", "fontSize": "13px", "opacity": "0.7", "marginTop": "-8px", "marginBottom": "20px"}),

            # Ready Analysis Tools bar
            html.Div([
                # Bins Preset Selector
                html.Div([
                    html.Label("Bin Stratification", style={"fontWeight": "600", "fontSize": "11px", "display": "block", "marginBottom": "4px", "textTransform": "uppercase", "letterSpacing": "0.5px"}),
                    dcc.Dropdown(
                        id="dist-bin-preset",
                        options=[
                            {"label": "Standard Aviator Classes", "value": "standard"},
                            {"label": "Decile Split (1x - 10x)", "value": "decile"},
                            {"label": "Fibonacci Thresholds", "value": "fibonacci"},
                            {"label": "Custom Classes...", "value": "custom"},
                        ],
                        value="standard",
                        clearable=False,
                        searchable=False,
                        style={"width": "180px", "fontSize": "12px", "color": "#000"},
                    )
                ], style={"marginRight": "16px", "marginBottom": "12px"}),

                # Custom Bins Definition
                html.Div([
                    html.Label("Custom Boundaries (Comma separated)", style={"fontWeight": "600", "fontSize": "11px", "display": "block", "marginBottom": "4px", "textTransform": "uppercase", "letterSpacing": "0.5px"}),
                    dcc.Input(
                        id="dist-custom-bins",
                        type="text",
                        value="1.0, 1.15, 1.3, 1.5, 2.0, 3.0, 5.0, 10.0, 30.0",
                        placeholder="e.g. 1.0, 1.5, 2.0, 5.0",
                        style={"fontSize": "12px", "padding": "6px 10px", "borderRadius": "4px", "border": "1px solid #ccc", "width": "220px"},
                    )
                ], id="dist-custom-bins-container", style={"marginRight": "16px", "marginBottom": "12px", "display": "none"}),

                # Data Scope Selector
                html.Div([
                    html.Label("Data Filter Scope", style={"fontWeight": "600", "fontSize": "11px", "display": "block", "marginBottom": "4px", "textTransform": "uppercase", "letterSpacing": "0.5px"}),
                    dcc.Dropdown(
                        id="dist-scope",
                        options=[
                            {"label": "All Session History", "value": "all"},
                            {"label": "Last 2000 Rounds", "value": "2000"},
                            {"label": "Last 1000 Rounds", "value": "1000"},
                            {"label": "Last 500 Rounds", "value": "500"},
                            {"label": "Last 200 Rounds", "value": "200"},
                        ],
                        value="all",
                        clearable=False,
                        searchable=False,
                        style={"width": "160px", "fontSize": "12px", "color": "#000"},
                    )
                ], style={"marginRight": "16px", "marginBottom": "12px"}),

                # Y-Axis Scaling (Linear vs Log)
                html.Div([
                    html.Label("Y-Axis Scale", style={"fontWeight": "600", "fontSize": "11px", "display": "block", "marginBottom": "4px", "textTransform": "uppercase", "letterSpacing": "0.5px"}),
                    dcc.RadioItems(
                        id="dist-scale-type",
                        options=[
                            {"label": "Linear Density", "value": "linear"},
                            {"label": "Logarithmic", "value": "log"},
                        ],
                        value="linear",
                        inline=True,
                        labelStyle={"marginRight": "12px", "fontSize": "12px", "fontWeight": "500"},
                    )
                ], style={"marginRight": "16px", "marginBottom": "12px", "display": "flex", "flexDirection": "column", "justifyContent": "center"}),

            ], style={"display": "flex", "flexWrap": "wrap", "justifyContent": "center", "alignItems": "flex-end", "background": "rgba(128,128,128,0.05)", "padding": "16px", "borderRadius": "8px", "border": "1px solid rgba(128,128,128,0.1)", "margin": "0 16px 20px 16px"}),

            # Statistical highlights
            html.Div(id="dist-summary-cards", style={"display": "flex", "flexWrap": "wrap", "gap": "12px", "justifyContent": "center", "marginBottom": "20px"}),

            # Grid layout
            html.Div([
                # Left: Graph
                html.Div([
                    html.Div([
                        html.H4("📊 Multiplier Probability Distribution Density", style={"fontSize": "14px", "fontWeight": "700", "marginBottom": "10px"}),
                        dcc.Graph(id="dist-bar-chart", config={"displayModeBar": False}),
                    ], style={"padding": "16px", "borderRadius": "8px", "border": "1px solid rgba(128,128,128,0.15)"})
                ], style={"flex": "1", "minWidth": "450px", "padding": "8px"}),

                # Right: Table
                html.Div([
                    html.Div([
                        html.H4("🧮 Multiplier Class Statistical & Renewal Gap Table", style={"fontSize": "14px", "fontWeight": "700", "marginBottom": "10px"}),
                        html.Div(id="dist-gap-table-container"),
                    ], style={"padding": "16px", "borderRadius": "8px", "border": "1px solid rgba(128,128,128,0.15)", "height": "100%", "display": "flex", "flexDirection": "column"})
                ], style={"flex": "1", "minWidth": "450px", "padding": "8px"}),
            ], style={"display": "flex", "flexWrap": "wrap", "justifyContent": "center", "margin": "0 8px"}),
        ], style={"margin": "24px 16px"}),
    ], id="sec-dist", style={"display": "block"}),

    dcc.Interval(id="splash-interval", interval=400, n_intervals=0, max_intervals=35),
    dcc.Interval(id="interval", interval=REFRESH_INTERVAL_MS, n_intervals=0),
    dcc.Interval(id="interval-heavy", interval=HEAVY_REFRESH_MS, n_intervals=0),
    dcc.Store(id="agm-visibility-store", data={"visible": True, "focused": True, "seq": 0}),
    html.Div(id="agm-visibility-sink", style={"display": "none"}),
    dcc.Store(id="tail-lock-store", data={"active": False, "seq": 0}),
    html.Div(
        id="tail-lock-overlay",
        style={
            "display": "none", "position": "fixed", "inset": "0", "zIndex": 99999,
            "pointerEvents": "none", "background": "radial-gradient(circle at center, rgba(255,0,0,0.12), transparent 70%)",
            "border": "3px solid #ff1a1a", "boxShadow": "inset 0 0 40px rgba(255,0,40,0.45)",
            "animation": "f35lockpulse 0.35s ease-in-out infinite alternate",
        },
        children=[
            html.Div(
                id="tail-lock-banner",
                style={
                    "position": "absolute", "top": "12%", "left": "50%", "transform": "translateX(-50%)",
                    "background": "rgba(80,0,0,0.92)", "color": "#ff3b3b", "padding": "14px 28px",
                    "fontFamily": "Consolas, monospace", "fontWeight": "800", "fontSize": "22px",
                    "letterSpacing": "0.12em", "border": "2px solid #ff1a1a",
                    "textShadow": "0 0 12px #ff0000", "textAlign": "center",
                },
                children="⚠ TAIL LOCK — RENEWAL",
            ),
            html.Div(
                id="tail-lock-detail",
                style={
                    "position": "absolute", "top": "20%", "left": "50%", "transform": "translateX(-50%)",
                    "color": "#ffb3b3", "fontFamily": "Consolas, monospace", "fontSize": "14px",
                    "textAlign": "center",
                },
            ),
        ],
    ),
    html.Audio(id="tail-lock-audio", autoPlay=False, controls=False, style={"display": "none"}),
    html.Div(
        id="hunter-signal-banner",
        style={
            "display": "none", "position": "fixed", "bottom": "18px", "right": "18px", "zIndex": 99998,
            "minWidth": "280px", "maxWidth": "380px", "padding": "14px 16px",
            "background": "rgba(10,18,32,0.94)", "border": "2px solid #ff2d55", "borderRadius": "10px",
            "color": "#e8f4f2", "fontFamily": "Consolas, monospace", "fontSize": "13px",
            "boxShadow": "0 0 20px rgba(255,45,85,0.35)",
        },
        children=[
            html.Div("P2 HUNTER", style={"fontWeight": "800", "color": "#ff2d55", "letterSpacing": "0.08em", "marginBottom": "6px"}),
            html.Div(id="hunter-banner-line1", children="—"),
            html.Div(id="hunter-banner-line2", children="—", style={"color": "#7a8fa3", "marginTop": "4px", "fontSize": "12px"}),
        ],
    ),


    html.Div(id="csv-save-sentinel", style={"display": "none"}),
], id="main-container", className="theme-dark",
   style={"minHeight": "100vh", "paddingBottom": "40px",
          "transition": "background-color 0.2s ease, color 0.2s ease"})


# =============================================================================
# Callbacks
# =============================================================================

def _manual_last_entries_div(theme: str):
    t = _get_theme(theme)
    if not os.path.exists(MANUAL_DATA_PATH):
        return html.Span("No manual entries logged yet.", style={"color": t["subtext"]})
    recs = []
    try:
        with open(MANUAL_DATA_PATH, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        recs.append(json.loads(line))
                    except Exception:
                        pass
    except Exception:
        pass
    if not recs:
        return html.Span("No manual entries logged yet.", style={"color": t["subtext"]})
    last15 = recs[-15:]
    total  = len(recs)
    spans  = []
    for r in last15:
        v   = r.get("crash_multiplier", 0)
        col = t["up"] if v >= 2.0 else t["down"]
        spans.append(html.Span(
            f"{v:.2f}x ",
            style={"color": col, "fontWeight": "700", "marginRight": "6px",
                   "fontSize": "14px"},
        ))
    return html.Div([
        html.Span(f"Last {len(last15)} of {total} entries: ",
                  style={"color": t["subtext"], "marginRight": "8px"}),
        *spans,
    ])


@app.callback(
    [Output("manual-status",      "children"),
     Output("manual-status",      "style"),
     Output("manual-crash-input", "value"),
     Output("manual-last-entries","children"),
     Output("manual-last-ts",     "data")],
    [Input("manual-submit-btn",   "n_clicks"),
     Input("manual-crash-input",  "n_submit")],
    [State("manual-crash-input",  "value"),
     State("manual-last-ts",      "data"),
     State("theme-store",         "data")],
    prevent_initial_call=True,
)
def manual_submit(n_clicks, n_submit, crash_value, last_ts, theme):
    t = _get_theme(theme)
    err_style = {"fontSize": "13px", "fontWeight": "600", "color": t["down"]}
    ok_style  = {"fontSize": "13px", "fontWeight": "600", "color": t["up"]}

    if not MANUAL_MODE:
        return (dash.no_update,) * 5

    if crash_value is None:
        return "⚠️ Please enter a multiplier", err_style, dash.no_update, dash.no_update, last_ts
    try:
        v = round(float(crash_value), 2)
    except (ValueError, TypeError):
        return "⚠️ Invalid format", err_style, None, dash.no_update, last_ts
    if v < 1.0:
        return "⚠️ Multiplier must be ≥ 1.00", err_style, dash.no_update, dash.no_update, last_ts

    ts = datetime.now().isoformat()
    if ts[:19] == (last_ts or "")[:19]:
        return dash.no_update, dash.no_update, None, dash.no_update, last_ts

    record = {
        "round_end_time":   ts,
        "crash_multiplier": v,
        "source":           "manual",
    }
    try:
        os.makedirs("round_data", exist_ok=True)
        with open(MANUAL_DATA_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except Exception as exc:
        return f"❌ Save failed: {exc}", err_style, dash.no_update, dash.no_update, last_ts

    return (
        f"✅ Logged {v:.2f}x successfully!",
        ok_style,
        None,
        _manual_last_entries_div(theme),
        ts,
    )


@app.callback(
    Output("theme-store", "data"),
    Input("theme-toggle-btn", "n_clicks"),
    State("theme-store", "data"),
    prevent_initial_call=True,
)
def toggle_theme(n_clicks, current):
    return "light" if current == "dark" else "dark"
@app.callback(
    [Output("main-container", "style"),
     Output("main-container", "className"),
     Output("top-bar", "style"),
     Output("theme-toggle-btn", "children"),
     Output("theme-toggle-btn", "style"),
     Output("download-btn", "style"),
     Output("hr-1", "style"),
     Output("hr-2", "style"),
     Output("hr-advisor-divider", "style")],
    Input("theme-store", "data"),
)
def apply_theme(theme):
    t = THEMES.get(theme, THEMES["dark"])
    container_style = {
        "minHeight": "100vh", "paddingBottom": "40px",
        "transition": "background-color 0.2s ease, color 0.2s ease",
        "backgroundColor": t["bg"], "color": t["text"],
        "fontFamily": "'Plus Jakarta Sans', 'Inter', system-ui, -apple-system, sans-serif",
        "lineHeight": "1.5",
    }
    container_class = "theme-dark" if theme == "dark" else "theme-light"
    top_bar_style = {
        "display": "flex", "justifyContent": "space-between", "alignItems": "center",
        "padding": "14px 24px", "flexWrap": "wrap", "gap": "12px",
        "backgroundColor": t["panel_bg"], "borderBottom": f"1px solid {t['border']}",
        "boxShadow": "0 2px 4px rgba(0,0,0,0.03)"
    }
    btn_label = "☀️ Daylight Paper" if theme == "dark" else "🌙 Cockpit Slate"
    btn_style = {
        "padding": "8px 16px", "borderRadius": "6px", "border": f"1px solid {t['border']}",
        "cursor": "pointer", "fontWeight": "600",
        "backgroundColor": t["accent"], "color": "#f8fafc",
    }
    dl_style = {
        "padding": "8px 16px", "borderRadius": "6px", "border": f"1px solid {t['border']}",
        "cursor": "pointer", "fontWeight": "600", "marginLeft": "8px",
        "backgroundColor": t["up"], "color": "#f8fafc",
    }
    hr_style = {"borderColor": t["border"], "margin": "20px 0"}
    return container_style, container_class, top_bar_style, btn_label, btn_style, dl_style, hr_style, hr_style, hr_style


@app.callback(
    [
        Output("splash-stage-store", "data"),
        Output("splash-interval", "disabled"),
    ],
    Input("splash-interval", "n_intervals"),
    State("splash-done-store", "data"),
)
def update_startup_splash(n_intervals, already_done):
    """
    Completely non-blocking startup progression: never waits on refresh_data(),
    _engine_lock, or file I/O. Advances smoothly from 20% -> 100% using lock-free
    feed telemetry so the splash never stalls even if heavy callbacks are busy.
    """
    if already_done:
        return {"pct": 100, "stage": 3, "label": "Pilot: Fox Two — target destroyed. Entering The Cockpit.", "auto_done": True, "rows": 0}, True

    h = _feed_engine.get_health_fast()
    n_loaded = int(h.loaded_rows or 0)
    n_total = max(n_loaded, int(h.total_indexed_rows or 0))
    tick = int(n_intervals or 0)

    if tick <= 0:
        return {
            "pct": 25,
            "stage": 1,
            "label": f"Command: Weapons free — engage lock ({n_loaded:,}/{n_total:,} rounds indexed)...",
            "auto_done": False,
            "rows": n_loaded,
        }, False
    if tick == 1:
        return {
            "pct": 52,
            "stage": 1,
            "label": f"Pilot: Copy command. Target locked — syncing ring buffer ({n_loaded:,} rows)...",
            "auto_done": False,
            "rows": n_loaded,
        }, False
    if tick in (2, 3):
        return {
            "pct": 86,
            "stage": 2,
            "label": f"Pilot: Solid lock on trajectory. Requesting permission to fire ({n_loaded:,} rows)...",
            "auto_done": False,
            "rows": n_loaded,
        }, False
    return {
        "pct": 100,
        "stage": 3,
        "label": "Pilot: Fox Two — target destroyed. Cockpit telemetry synchronized.",
        "auto_done": True,
        "rows": n_loaded,
    }, True


app.clientside_callback(
    """
    function(stageData, dismissClicks, theme) {
        var s = stageData || {pct: 20, stage: 1, label: "Initializing...", auto_done: false};
        var isLight = (theme === "light");
        var bgOverlay = isLight
            ? "radial-gradient(circle at 50% 35%, rgba(226,232,240,0.28) 0%, rgba(15,23,42,0.78) 65%, rgba(8,13,24,0.92) 100%), url('/cockpit-backdrop.png')"
            : "radial-gradient(circle at 50% 35%, rgba(16,26,48,0.45) 0%, rgba(8,13,24,0.82) 68%, rgba(5,9,18,0.95) 100%), url('/cockpit-backdrop.png')";
        var dismissed = (dismissClicks || 0) > 0 || Boolean(s.auto_done);
        var overlayStyle = {
            display: dismissed ? "none" : "flex",
            position: "fixed",
            inset: "0",
            zIndex: "999999",
            alignItems: "center",
            justifyContent: "center",
            padding: "24px",
            backgroundColor: "#080d18",
            backgroundImage: bgOverlay,
            backgroundSize: "cover",
            backgroundPosition: "center center",
            backgroundRepeat: "no-repeat"
        };
        var pct = dismissed ? 100 : Math.max(20, Math.min(100, Number(s.pct || 20)));
        var fillStyle = {
            width: pct + "%",
            height: "100%",
            borderRadius: "999px",
            background: "linear-gradient(90deg, #2563eb, #38bdf8, #f59e0b)",
            transition: "width 0.25s ease"
        };
        return [
            overlayStyle,
            fillStyle,
            pct + "%",
            s.label || "Cockpit telemetry synchronized",
            dismissed
        ];
    }
    """,
    [
        Output("cockpit-splash-overlay", "style"),
        Output("splash-progress-fill", "style"),
        Output("splash-progress-pct", "children"),
        Output("splash-stage-label", "children"),
        Output("splash-done-store", "data"),
    ],
    [
        Input("splash-stage-store", "data"),
        Input("splash-dismiss-btn", "n_clicks"),
        Input("theme-store", "data"),
    ],
)


app.clientside_callback(
    """
    function(nClicks, currentMuted) {
        if (!nClicks || nClicks <= 0) {
            var m0 = Boolean(currentMuted);
            return [m0, m0 ? "🔇 Radio Audio: OFF" : "🔊 Radio Audio: ON"];
        }
        var nextMuted = !Boolean(currentMuted);
        if (nextMuted && window.speechSynthesis) {
            try { window.speechSynthesis.cancel(); } catch (e) {}
        }
        return [nextMuted, nextMuted ? "🔇 Radio Audio: OFF" : "🔊 Radio Audio: ON"];
    }
    """,
    [
        Output("splash-audio-muted", "data"),
        Output("splash-audio-toggle-btn", "children"),
    ],
    Input("splash-audio-toggle-btn", "n_clicks"),
    State("splash-audio-muted", "data"),
)


app.clientside_callback(
    """
    function(stageData, dismissClicks, muted) {
        var s = stageData || {pct: 20, stage: 1};
        var targetStage = (dismissClicks && dismissClicks > 0) ? 3 : Number(s.stage || 1);
        var cues = {
            1: {
                transcript: "COMMS [CH-1]: Command — Weapons free. Pilot — Target locked.",
                speech: "Command: Weapons free, engage lock. Pilot: Copy command, target locked.",
                tones: [[740, 1180, 0, 0.08], [1180, 1480, 0.10, 0.09]]
            },
            2: {
                transcript: "COMMS [CH-1]: Pilot — Solid lock on trajectory. Requesting permission to fire.",
                speech: "Pilot: Solid lock on target. Requesting permission to fire.",
                tones: [[920, 1520, 0, 0.08], [1520, 1520, 0.11, 0.07], [1680, 1880, 0.21, 0.09]]
            },
            3: {
                transcript: "COMMS [CH-1]: Pilot — Fox Two! Target destroyed. Cockpit ready.",
                speech: "Pilot: Fox Two, target destroyed. Welcome to The Cockpit.",
                tones: [[1200, 2100, 0, 0.11], [1760, 880, 0.13, 0.14], [1320, 1980, 0.30, 0.08]]
            }
        };
        var cue = cues[targetStage] || cues[1];
        if (muted) {
            return [cue.transcript, "Radio audio muted — click unmute anytime", "muted"];
        }

        function fireCue(stageKey) {
            var c = cues[stageKey];
            if (!c) return;
            try {
                var AC = window.AudioContext || window.webkitAudioContext;
                if (AC) {
                    if (!window.__cockpitSplashAudioCtx) {
                        window.__cockpitSplashAudioCtx = new AC();
                    }
                    var ctx = window.__cockpitSplashAudioCtx;
                    if (ctx.state === "suspended") {
                        ctx.resume().catch(function() {});
                    }
                    if (ctx.state === "running") {
                        var now = ctx.currentTime;
                        c.tones.forEach(function(t) {
                            var o = ctx.createOscillator();
                            var g = ctx.createGain();
                            o.type = "triangle";
                            o.frequency.setValueAtTime(t[0], now + t[2]);
                            o.frequency.exponentialRampToValueAtTime(t[1], now + t[2] + t[3]);
                            g.gain.setValueAtTime(0.0001, now + t[2]);
                            g.gain.exponentialRampToValueAtTime(0.08, now + t[2] + 0.015);
                            g.gain.exponentialRampToValueAtTime(0.0001, now + t[2] + t[3]);
                            o.connect(g);
                            g.connect(ctx.destination);
                            o.start(now + t[2]);
                            o.stop(now + t[2] + t[3] + 0.02);
                        });
                    }
                }
                if (window.speechSynthesis && typeof SpeechSynthesisUtterance !== "undefined") {
                    window.speechSynthesis.cancel();
                    var u = new SpeechSynthesisUtterance(c.speech);
                    u.rate = 1.08;
                    u.pitch = 0.94;
                    u.volume = 0.85;
                    window.speechSynthesis.speak(u);
                }
            } catch (err) {}
        }

        if (!window.__cockpitSplashUnlockBound) {
            window.__cockpitSplashUnlockBound = true;
            var unlockHandler = function() {
                try {
                    if (window.__cockpitSplashAudioCtx && window.__cockpitSplashAudioCtx.state === "suspended") {
                        window.__cockpitSplashAudioCtx.resume().then(function() {
                            if (window.__cockpitPendingStage) {
                                var ps = window.__cockpitPendingStage;
                                window.__cockpitPendingStage = 0;
                                fireCue(ps);
                            }
                        }).catch(function() {});
                    } else if (window.__cockpitPendingStage) {
                        var ps2 = window.__cockpitPendingStage;
                        window.__cockpitPendingStage = 0;
                        fireCue(ps2);
                    }
                } catch (e) {}
            };
            document.addEventListener("pointerdown", unlockHandler, {passive: true});
            document.addEventListener("keydown", unlockHandler, {passive: true});
        }

        if ((window.__cockpitAudioLastStage || 0) !== targetStage) {
            window.__cockpitAudioLastStage = targetStage;
            window.__cockpitPendingStage = targetStage;
            fireCue(targetStage);
        }

        var ctxState = (window.__cockpitSplashAudioCtx && window.__cockpitSplashAudioCtx.state) || "ready";
        var hint = (ctxState === "suspended")
            ? "Autoplay paused by browser — click anywhere to hear pilot radio comms"
            : "Fighter-pilot telemetry comms active (3-stage launch cues)";
        return [cue.transcript, hint, String(targetStage)];
    }
    """,
    [
        Output("splash-radio-transcript", "children"),
        Output("splash-audio-hint", "children"),
        Output("splash-audio-sink", "title"),
    ],
    [
        Input("splash-stage-store", "data"),
        Input("splash-dismiss-btn", "n_clicks"),
        Input("splash-audio-muted", "data"),
    ],
)


@app.callback(
    [
        Output("sec-counters-shtc", "style"),
        Output("sec-chart", "style"),
        Output("sec-stats-binary", "style"),
        Output("sec-advisor", "style"),
        Output("sec-agm-nro", "style"),
        Output("sec-dist", "style"),
    ],
    Input("dashboard-view-select", "value"),
)
def toggle_dashboard_view(view):
    v = view or "all"
    show = {"display": "block"}
    hide = {"display": "none"}
    if v == "all":
        return show, show, show, show, show, show
    if v == "chart_focus":
        return show, show, hide, hide, hide, hide
    return (
        show if v == "counters_shtc" else hide,
        show if v == "chart_only" else hide,
        show if v == "stats_binary" else hide,
        show if v == "advisor" else hide,
        show if v == "agm_nro" else hide,
        show if v == "dist" else hide,
    )


app.clientside_callback(
    f"""
    function(nFast, nClicks, viewMode) {{
        var hidden = Boolean(document.hidden);
        var focused = !hidden && document.hasFocus();
        if (!window.__f35AgmVisBound) {{
            window.__f35AgmVisBound = true;
            window.__f35AgmVisSeq = 0;
            var notify = function() {{
                window.__f35AgmVisSeq = (window.__f35AgmVisSeq || 0) + 1;
                try {{
                    var btn = document.getElementById('agm-visibility-sink');
                    if (btn) btn.click();
                }} catch (e) {{}}
            }};
            document.addEventListener('visibilitychange', notify);
            window.addEventListener('focus', notify);
            window.addEventListener('blur', notify);
        }}
        var seq = window.__f35AgmVisSeq || 0;
        var prev = window.__f35AgmLastVis || null;
        var visChanged = !prev || prev.visible !== !hidden || prev.focused !== focused || prev.seq !== seq;
        var viewChanged = (window.__f35AgmLastView !== undefined) && (window.__f35AgmLastView !== viewMode);
        window.__f35AgmLastView = viewMode;
        if (visChanged && !hidden && prev && !prev.visible) {{
            setTimeout(function() {{ try {{ window.dispatchEvent(new Event('resize')); }} catch (e) {{}} }}, 120);
        }} else if (viewChanged && !hidden) {{
            setTimeout(function() {{ try {{ window.dispatchEvent(new Event('resize')); }} catch (e) {{}} }}, 120);
        }}
        window.__f35AgmLastVis = {{visible: !hidden, focused: focused, seq: seq}};

        var fastMs = hidden ? {_AGM_REFRESH_MS_UNFOCUSED} : (focused ? {_AGM_REFRESH_MS_BASE} : {_AGM_REFRESH_MS_UNFOCUSED});
        var heavyMs = hidden ? {_AGM_HEAVY_MS_UNFOCUSED} : (focused ? {_AGM_HEAVY_MS_BASE} : {_AGM_HEAVY_MS_UNFOCUSED});
        var noUp = window.dash_clientside.no_update;
        var prevCtrl = window.__f35AgmLastCtrl || null;
        var ctrlChanged = !prevCtrl || prevCtrl[0] !== hidden || prevCtrl[1] !== fastMs || prevCtrl[2] !== heavyMs;
        window.__f35AgmLastCtrl = [hidden, fastMs, heavyMs];
        return [
            ctrlChanged ? hidden : noUp,
            ctrlChanged ? hidden : noUp,
            ctrlChanged ? fastMs : noUp,
            ctrlChanged ? heavyMs : noUp,
            visChanged ? {{visible: !hidden, focused: focused, seq: seq}} : noUp,
        ];
    }}
    """,
    [
        Output("interval", "disabled"),
        Output("interval-heavy", "disabled"),
        Output("interval", "interval"),
        Output("interval-heavy", "interval"),
        Output("agm-visibility-store", "data"),
    ],
    [
        Input("interval", "n_intervals"),
        Input("agm-visibility-sink", "n_clicks"),
        Input("dashboard-view-select", "value"),
    ],
)


@app.callback(
    Output("agm-visibility-sink", "title"),
    Input("agm-visibility-store", "data"),
)
def _report_agm_focus(vis_state):
    vis = vis_state if isinstance(vis_state, dict) else {}
    is_visible = bool(vis.get("visible", True))
    is_focused = bool(vis.get("focused", is_visible))
    _mark_focus_active("agm", visible=is_visible, focused=is_focused)
    if is_visible and is_focused:
        try:
            _feed_engine.wake()
            _feed_engine.poll_once()
        except Exception:
            pass
    return dash.no_update


@app.callback(
    [Output("guide-panel-container", "style"),
     Output("guide-toggle-btn", "style"),
     Output("guide-toggle-btn", "children")],
    [Input("guide-toggle-btn", "n_clicks"),
     Input("theme-store", "data")],
    [State("guide-panel-container", "style")]
)
def toggle_and_theme_guide(n_clicks, theme, current_style):
    t = _get_theme(theme)
    is_open = (n_clicks or 0) % 2 == 1
    panel_style = (current_style or {}).copy()
    panel_style.update({
        "display": "block" if is_open else "none",
        "backgroundColor": t["panel_bg"],
        "border": f"1px solid {t['border']}",
        "color": t["text"],
        "margin": "16px",
        "padding": "24px",
        "borderRadius": "8px",
        "boxShadow": "0 4px 12px rgba(0,0,0,0.1)"
    })
    btn_label = "📖 Close Guide" if is_open else "📖 Operational Guide"
    btn_style = {
        "padding": "8px 16px", "borderRadius": "6px", "border": f"1px solid {t['border']}",
        "cursor": "pointer", "fontWeight": "600", "marginLeft": "8px",
        "backgroundColor": "#009688" if not is_open else "#f23645", "color": "#ffffff",
    }
    return panel_style, btn_style, btn_label


@app.callback(
    Output("guide-tabs-content", "children"),
    [Input("guide-tabs", "value"),
     Input("theme-store", "data")],
)
def render_guide_tabs_content(tab_name, theme):
    t = _get_theme(theme)
    card_bg = t["bg"]
    border_color = t["border"]
    text_color = t["text"]
    subtext_color = t["subtext"]
    accent_color = t["accent"]
    up_color = t["up"]
    down_color = t["down"]
    
    if tab_name == "signals":
        return html.Div([
            html.H4("📶 Signal Interpretation & Operational Calibration", 
                    style={"fontSize": "16px", "fontWeight": "700", "marginBottom": "16px", "color": up_color}),
            html.P("Our dual-channel system extracts five core telemetry signals. Understanding these is vital for calibration.",
                   style={"fontSize": "13px", "color": subtext_color, "marginBottom": "20px"}),
            html.Div([
                html.Div([
                    html.Strong("1. Crash Multiplier (Speed Signal)", style={"fontSize": "14px", "fontWeight": "700"}),
                    html.Span("metricKey: crash_multiplier", style={"fontFamily": "monospace", "fontSize": "11px", "marginLeft": "12px", "color": accent_color}),
                ], style={"display": "flex", "alignItems": "baseline", "justifyContent": "space-between", "borderBottom": f"1px solid {border_color}", "paddingBottom": "8px", "marginBottom": "10px"}),
                html.P("Captures the exact point where the virtual plane takes off and exits the frame (Crash). Determines the yield of the round. High values (10x+) indicate extreme momentum, while rapid consecutive 1.00x crashes (aka 'instant-takeoffs') indicate severe cold streaks or operator margin balancing.",
                       style={"fontSize": "12px", "lineHeight": "1.5", "marginBottom": "10px"}),
                html.Div([
                    html.Div([html.Strong("Low Zone: "), "1.00x - 1.20x (Cold/High Loss)"], style={"flex": "1", "fontSize": "11px", "color": down_color}),
                    html.Div([html.Strong("Nominal: "), "1.21x - 9.99x (Stable)"], style={"flex": "1", "fontSize": "11px", "color": subtext_color}),
                    html.Div([html.Strong("Peak Zone: "), "10.00x - 100.00x+ (Spike)"], style={"flex": "1", "fontSize": "11px", "color": up_color}),
                ], style={"display": "flex", "gap": "10px", "background": card_bg, "padding": "8px 12px", "borderRadius": "4px", "marginBottom": "10px"}),
                html.Div([
                    html.Strong("Recommended Playbook Reaction: ", style={"color": up_color, "fontSize": "11px"}),
                    "If 3+ consecutive rounds crash below 1.15x, the cloud client shifts to protective cooling delays. High multipliers (>50x) trigger automatic memory recycle checkpoints immediately post-round to flush heavy DOM state."
                ], style={"fontSize": "11px", "opacity": "0.9"})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "16px"}),
            html.Div([
                html.Div([
                    html.Strong("2. Live Betting Volume (Momentum Signal)", style={"fontSize": "14px", "fontWeight": "700"}),
                    html.Span("metricKey: live_bets_peak / bets_count_raw_last", style={"fontFamily": "monospace", "fontSize": "11px", "marginLeft": "12px", "color": accent_color}),
                ], style={"display": "flex", "alignItems": "baseline", "justifyContent": "space-between", "borderBottom": f"1px solid {border_color}", "paddingBottom": "8px", "marginBottom": "10px"}),
                html.P("Extracted from 'span.bets-count' (e.g. '1,420/2,300'). Measures the numerator of active players still inside vs. total bets. Reflects the live volume of participants. A steep descent in the active numerator represents mass cashing out, helping model real-time crowd risk aversion metrics.",
                       style={"fontSize": "12px", "lineHeight": "1.5", "marginBottom": "10px"}),
                html.Div([
                    html.Div([html.Strong("Low Zone: "), "< 300 active players"], style={"flex": "1", "fontSize": "11px", "color": down_color}),
                    html.Div([html.Strong("Nominal: "), "300 - 1,500 active players"], style={"flex": "1", "fontSize": "11px", "color": subtext_color}),
                    html.Div([html.Strong("Peak Zone: "), "1,500+ active players"], style={"flex": "1", "fontSize": "11px", "color": up_color}),
                ], style={"display": "flex", "gap": "10px", "background": card_bg, "padding": "8px 12px", "borderRadius": "4px", "marginBottom": "10px"}),
                html.Div([
                    html.Strong("Recommended Playbook Reaction: ", style={"color": up_color, "fontSize": "11px"}),
                    "Sudden drops in numerator speed are tracked via non-blocking async loops. Extremely high peaks (>2,000) raise telemetry write throttling thresholds automatically to save container CPU."
                ], style={"fontSize": "11px", "opacity": "0.9"})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "16px"}),
            html.Div([
                html.Div([
                    html.Strong("3. Player Ticker (Liquidity Signal)", style={"fontSize": "14px", "fontWeight": "700"}),
                    html.Span("metricKey: player_count_peak / player_count_final", style={"fontFamily": "monospace", "fontSize": "11px", "marginLeft": "12px", "color": accent_color}),
                ], style={"display": "flex", "alignItems": "baseline", "justifyContent": "space-between", "borderBottom": f"1px solid {border_color}", "paddingBottom": "8px", "marginBottom": "10px"}),
                html.P("Captures peak active players registered in the lobby, compared to those remaining after crash. The difference (Peak minus Final) shows the proportion of participants who rode the wave vs. those who safely exited. If final players is high on a high multiplier, massive operator liabilities are generated.",
                       style={"fontSize": "12px", "lineHeight": "1.5", "marginBottom": "10px"}),
                html.Div([
                    html.Div([html.Strong("Low Zone: "), "< 500 lobby saturation"], style={"flex": "1", "fontSize": "11px", "color": down_color}),
                    html.Div([html.Strong("Nominal: "), "500 - 3,000 lobby saturation"], style={"flex": "1", "fontSize": "11px", "color": subtext_color}),
                    html.Div([html.Strong("Peak Zone: "), "3,000+ lobby saturation"], style={"flex": "1", "fontSize": "11px", "color": up_color}),
                ], style={"display": "flex", "gap": "10px", "background": card_bg, "padding": "8px 12px", "borderRadius": "4px", "marginBottom": "10px"}),
                html.Div([
                    html.Strong("Recommended Playbook Reaction: ", style={"color": up_color, "fontSize": "11px"}),
                    "Peak counts are parsed at a lowered frequency (1.0s interval) in our optimized script. This saves massive Chromium CPU compared to the legacy 50ms polling loop."
                ], style={"fontSize": "11px", "opacity": "0.9"})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "16px"}),
            html.Div([
                html.Div([
                    html.Strong("4. Total Win Payout (Heat Signal)", style={"fontSize": "14px", "fontWeight": "700"}),
                    html.Span("metricKey: total_win_peak_kes", style={"fontFamily": "monospace", "fontSize": "11px", "marginLeft": "12px", "color": accent_color}),
                ], style={"display": "flex", "alignItems": "baseline", "justifyContent": "space-between", "borderBottom": f"1px solid {border_color}", "paddingBottom": "8px", "marginBottom": "10px"}),
                html.P("Extracts KES payouts displayed in the cashout banner ('app-total-win-widget span.cashout-value'). Measures the absolute monetary extraction from the current round. Helps correlate player volume spikes with high-multiplier payouts to locate extreme profit patterns.",
                       style={"fontSize": "12px", "lineHeight": "1.5", "marginBottom": "10px"}),
                html.Div([
                    html.Div([html.Strong("Low Zone: "), "< 10,000 KES Payout"], style={"flex": "1", "fontSize": "11px", "color": down_color}),
                    html.Div([html.Strong("Nominal: "), "10,000 - 150,000 KES Payout"], style={"flex": "1", "fontSize": "11px", "color": subtext_color}),
                    html.Div([html.Strong("Peak Zone: "), "150,000+ KES Payout"], style={"flex": "1", "fontSize": "11px", "color": up_color}),
                ], style={"display": "flex", "gap": "10px", "background": card_bg, "padding": "8px 12px", "borderRadius": "4px", "marginBottom": "10px"}),
                html.Div([
                    html.Strong("Recommended Playbook Reaction: ", style={"color": up_color, "fontSize": "11px"}),
                    "High cashout volume forces the scraper to pause memory-flush recycles until the lobby has completely settled to avoid corrupting records mid-write."
                ], style={"fontSize": "11px", "opacity": "0.9"})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "16px"}),
            html.Div([
                html.Div([
                    html.Strong("5. Lost Rounds (Diagnostic Signal)", style={"fontSize": "14px", "fontWeight": "700"}),
                    html.Span("metricKey: lost_round_number / reason", style={"fontFamily": "monospace", "fontSize": "11px", "marginLeft": "12px", "color": accent_color}),
                ], style={"display": "flex", "alignItems": "baseline", "justifyContent": "space-between", "borderBottom": f"1px solid {border_color}", "paddingBottom": "8px", "marginBottom": "10px"}),
                html.P("Tracks rounds skipped during reload self-heals or connection dropouts. Diagnostic indicator showing system integrity. Ideally, lost rounds should remain at 0. A rise indicates network latency, Playwright-RPC time outs, or SportPesa server throttles.",
                       style={"fontSize": "12px", "lineHeight": "1.5", "marginBottom": "10px"}),
                html.Div([
                    html.Div([html.Strong("Low Zone: "), "0 - 1 (Excellent stability)"], style={"flex": "1", "fontSize": "11px", "color": up_color}),
                    html.Div([html.Strong("Nominal: "), "2 - 3 (Minor self-heals occured)"], style={"flex": "1", "fontSize": "11px", "color": subtext_color}),
                    html.Div([html.Strong("Peak Zone: "), "4+ (High strain / network blocks)"], style={"flex": "1", "fontSize": "11px", "color": down_color}),
                ], style={"display": "flex", "gap": "10px", "background": card_bg, "padding": "8px 12px", "borderRadius": "4px", "marginBottom": "10px"}),
                html.Div([
                    html.Strong("Recommended Playbook Reaction: ", style={"color": up_color, "fontSize": "11px"}),
                    "Triggers a soft reload on consecutive missed rounds. If lost rounds are due to 'iframe query timed out', the health auditor executes a full Chromium container restart."
                ], style={"fontSize": "11px", "opacity": "0.9"})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}"}),
        ])
    elif tab_name == "strategy":
        return html.Div([
            html.H4("📈 Adaptive Geometric Martingale (AGM) Strategy & Signal Playbook", 
                    style={"fontSize": "16px", "fontWeight": "700", "marginBottom": "16px", "color": up_color}),
            html.P("Our prediction engine relies on statistical reversion-to-the-mean logic combined with non-stationary regime modeling. This prevents the classic martingale bankroll wipeout by introducing strict, dynamic boundaries.",
                   style={"fontSize": "13px", "color": subtext_color, "marginBottom": "20px"}),
            
            # Section 1: Core Betting Logic
            html.Div([
                html.H5("🤖 1. The Core Betting Logic & Mathematical Strategy", style={"fontSize": "14px", "fontWeight": "700", "color": accent_color, "marginBottom": "12px"}),
                html.P([
                    html.Strong("The Trigger Gate (Target T): "),
                    "Instead of betting on every round, the system operates on a 'trigger delay'. It actively monitors the game for consecutive crashes below 2.00x (Cold Streaks). The system stays idle until the active cold streak length reaches or exceeds a pre-calculated target ",
                    html.Code("T", style={"fontFamily": "monospace", "fontWeight": "bold", "color": up_color}),
                    ". This filters out noise and centers our capital entry points on highly stretched probability distributions."
                ], style={"fontSize": "12px", "lineHeight": "1.5", "marginBottom": "12px"}),
                html.P([
                    html.Strong("Double-Up Martingale with Dynamic Ceiling (Target M / Stop Loss): "),
                    "Once a sequence is initiated at streak length T, the first round is placed at base stake. On subsequent losses within the sequence, the bet doubles up: ",
                    html.Code("Stake = Base * 2^step", style={"fontFamily": "monospace", "background": card_bg, "padding": "2px 6px", "borderRadius": "3px", "fontSize": "11px"}),
                    ". To protect against an extreme streak extending beyond expectation, the system sets a dynamic ceiling ",
                    html.Code("M", style={"fontFamily": "monospace", "fontWeight": "bold", "color": down_color}),
                    " that acts as an absolute Stop-Loss. If step M is reached without a win (2.00x+), the sequence aborts, state is reset, and the loss is realized. This prevents infinite exponential exposure during catastrophic streaks."
                ], style={"fontSize": "12px", "lineHeight": "1.5", "marginBottom": "12px"}),
                html.Div([
                    html.Div([html.Strong("Normal Base Trigger:"), " T = 6"], style={"flex": "1", "fontSize": "11px", "color": text_color}),
                    html.Div([html.Strong("Normal Base Ceiling:"), " M = 15"], style={"flex": "1", "fontSize": "11px", "color": text_color}),
                    html.Div([html.Strong("Double-Up Limit:"), " Realized Stop Loss at Step M"], style={"flex": "2", "fontSize": "11px", "color": down_color, "fontWeight": "bold"}),
                ], style={"display": "flex", "gap": "10px", "background": card_bg, "padding": "8px 12px", "borderRadius": "4px", "border": f"1px solid {border_color}"})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "16px"}),

            # Section 2: Regime-State Indicators
            html.Div([
                html.H5("📊 2. Deep Signal Understanding & Regime-State Analysis", style={"fontSize": "14px", "fontWeight": "700", "color": accent_color, "marginBottom": "12px"}),
                html.P([
                    "When the system issues a bet recommendation, it is not simply applying a memoryless static formula. The advice is backed by continuous ",
                    html.Strong("Complex Regime Analysis"),
                    " that models the game state. By assessing the actual deviation of target T against the statistical distribution, it ensures that entry points occur only when the risk is statistically bound."
                ], style={"fontSize": "12px", "lineHeight": "1.5", "marginBottom": "12px"}),
                html.Div([
                    html.Strong("Core Mathematical Indicators:"),
                    html.Ul([
                        html.Li([
                            html.Strong("Elastic Tension Index (ETI): "),
                            "Calculated as ETI = (Expected_Hits - Actual_Hits) / Expected_Hits * 100 over rolling 15, 30, and 60-round windows. "
                            "Positive values indicate a cold deficit (undersupply of 2.00x+ payouts), while negative values indicate a hot surplus."
                        ], style={"marginBottom": "6px"}),
                        html.Li([
                            html.Strong("Chi-Square Goodness-of-Fit Test (χ²): "),
                            "Audits streak history against the expected geometric distribution. Calculates p-value. A significant result (p < 0.05) "
                            "signals a major regime shift (non-stationary distribution) where standard probability model assumptions break down."
                        ], style={"marginBottom": "6px"}),
                        html.Li([
                            html.Strong("Overload & Cluster Warning: "),
                            "Measures the density of long streaks (streaks > T). High values indicate clustered 'instant-takeoffs', raising the probability "
                            "that a streak will breach the stop-loss ceiling M."
                        ]),
                    ], style={"paddingLeft": "20px", "marginTop": "6px", "lineHeight": "1.6"})
                ], style={"background": card_bg, "padding": "12px 16px", "borderRadius": "4px", "border": f"1px solid {border_color}", "marginBottom": "12px", "fontSize": "11px"}),
                html.P([
                    "The system maps these indicators into ",
                    html.Strong("Four Dynamic Quadrants"),
                    " to adaptively realign target T and ceiling M in real-time:"
                ], style={"fontSize": "12px", "marginBottom": "12px"}),
                html.Table([
                    html.Thead(html.Tr([
                        html.Th("Regime Quadrant", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}"}),
                        html.Th("Mathematical Condition", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}"}),
                        html.Th("T / M Adaptations", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}"}),
                        html.Th("Playbook Action", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}"}),
                    ])),
                    html.Tbody([
                        html.Tr([
                            html.Td("❄️ Q1: Normal Cold Variance", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px", "fontWeight": "600"}),
                            html.Td("Positive ETI (Cold) + χ² Not Significant (p >= 0.05)", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("T = Base (6), M = Base (15)", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px", "fontFamily": "monospace"}),
                            html.Td("STANDARD - Safe Entry", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px", "color": "#009688", "fontWeight": "bold"}),
                        ]),
                        html.Tr([
                            html.Td("🔴 Q2: Confirmed Cold Shift", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px", "fontWeight": "600"}),
                            html.Td("Positive ETI (Cold) + χ² Significant (p < 0.05)", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("T is raised (+1), M is tightened (-1 / Stop-Loss compressed)", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("DEFEND - Entry Blocked / High Danger", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px", "color": down_color, "fontWeight": "bold"}),
                        ]),
                        html.Tr([
                            html.Td("🟡 Q3: Normal Hot Variance", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px", "fontWeight": "600"}),
                            html.Td("Negative ETI (Hot) + χ² Not Significant (p >= 0.05)", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("T is lowered (-1), M remains Base", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("EXPLOIT MILD - Stake multiplier increased x1.2", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px", "color": "#ff9800", "fontWeight": "bold"}),
                        ]),
                        html.Tr([
                            html.Td("🟢 Q4: Confirmed Hot Shift", style={"padding": "8px", "fontSize": "11px", "fontWeight": "600"}),
                            html.Td("Negative ETI (Hot) + χ² Significant (p < 0.05)", style={"padding": "8px", "fontSize": "11px"}),
                            html.Td("T is lowered (-1), M is relaxed (+1 / Stop-Loss expanded)", style={"padding": "8px", "fontSize": "11px"}),
                            html.Td("AGGRESSIVE EXPLOIT - Stake multiplier x1.5", style={"padding": "8px", "fontSize": "11px", "color": up_color, "fontWeight": "bold"}),
                        ]),
                    ])
                ], style={"width": "100%", "borderCollapse": "collapse", "background": card_bg, "borderRadius": "4px", "overflow": "hidden"})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "16px"}),

            # Section 3: Comprehensive Tutorial on Signals (Manual Mode)
            html.Div([
                html.H5("📶 3. Comprehensive Manual Signals Tutorial", style={"fontSize": "14px", "fontWeight": "700", "color": accent_color, "marginBottom": "12px"}),
                html.P([
                    "If the telemetry dashboard is set to ",
                    html.Strong("Manual Mode"),
                    ", operators must interpret metrics displayed in real-time to find perfect, safe entry points and determine their own trigger target T:"
                ], style={"fontSize": "12px", "lineHeight": "1.5", "marginBottom": "12px"}),
                html.Div([
                    html.Strong("🚀 Step 1: Check the Chi-Square Significance (Trend Non-Stationarity)"),
                    html.P("Locate the p-value metric. If p < 0.05, the game is experiencing an intense, structured trend (high-risk non-stationarity). Avoid standard entries. If p >= 0.05, standard memoryless variance is active, making reversion indicators highly accurate.", style={"fontSize": "11px", "marginTop": "4px", "marginBottom": "10px"}),
                    
                    html.Strong("🌊 Step 2: Read the Elastic Tension Index (ETI)"),
                    html.P("Check the short (15-round) and medium (30-round) ETI percentage. "
                           "An ETI between +20% and +35% with a stable p-value indicates a ripe, high-probability entry window (payouts are overdue, but the regime isn't broken). "
                           "If ETI spikes above +40% with a significant p-value (p < 0.05), you are in a cold-regime trap (Q2) — suspend manual entry immediately until ETI cools down or increase your target T to at least 8.", style={"fontSize": "11px", "marginTop": "4px", "marginBottom": "10px"}),
                    
                    html.Strong("⚠️ Step 3: Audit the Overload and Cluster Alerts"),
                    html.P("If the 'Overload Score' exceeds +0.25, long cold streaks are occurring in close proximity. This indicates severe developer-side margin balancing. Keep triggers high (T >= 7) and compress your stop-loss (M <= 12) to protect capital. "
                           "If 'Overload Score' is negative (e.g. -0.15), the system is clearing streaks quickly, indicating a smooth, safe environment for manual exploitation.", style={"fontSize": "11px", "marginTop": "4px"}),
                ], style={"background": card_bg, "padding": "16px", "borderRadius": "4px", "border": f"1px solid {border_color}", "fontSize": "11px"})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}"}),
        ])
    elif tab_name == "colors":
        return html.Div([
            html.H4("🎨 Telemetry Dashboard Color-Alert Framework", 
                    style={"fontSize": "16px", "fontWeight": "700", "marginBottom": "16px", "color": up_color}),
            html.P("Our interface uses a highly standardized, color-coded visual indicator system. This lets telemetry operators scan system health at a glance, immediately identifying bottlenecks, state shifts, and database errors.",
                   style={"fontSize": "13px", "color": subtext_color, "marginBottom": "20px"}),
            html.Div([
                html.Div([
                    html.Div("Crimson Warning (#EF4444)", style={"fontWeight": "bold", "color": "#f23645", "marginBottom": "6px"}),
                    html.P("Critical warnings, connection drops, memory spikes (>1.2GB) or extreme low crash multipliers (<1.10x).", style={"fontSize": "12px", "color": text_color})
                ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "borderLeft": "5px solid #f23645", "flex": "1", "minWidth": "250px"}),
                html.Div([
                    html.Div("Stable Emerald (#10B981)", style={"fontWeight": "bold", "color": "#089981", "marginBottom": "6px"}),
                    html.P("Nominal operational status, active socket stream, successful mutation observer hooks, and completed JSONL persists.", style={"fontSize": "12px", "color": text_color})
                ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "borderLeft": "5px solid #089981", "flex": "1", "minWidth": "250px"}),
                html.Div([
                    html.Div("Strategic Amber (#F59E0B)", style={"fontWeight": "bold", "color": "#f59e0b", "marginBottom": "6px"}),
                    html.P("Moderately high multipliers (2.00x - 9.99x) or warning self-heals. Signifies stable action with average system strain.", style={"fontSize": "12px", "color": text_color})
                ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "borderLeft": "5px solid #f59e0b", "flex": "1", "minWidth": "250px"}),
                html.Div([
                    html.Div("Profound Indigo (#6366F1)", style={"fontWeight": "bold", "color": "#6366f1", "marginBottom": "6px"}),
                    html.P("System background processes. Periodic memory flush ticks, garbage collection routines, and websocket frame intercepts.", style={"fontSize": "12px", "color": text_color})
                ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "borderLeft": "5px solid #6366f1", "flex": "1", "minWidth": "250px"}),
                html.Div([
                    html.Div("Legendary Amethyst (#8B5CF6)", style={"fontWeight": "bold", "color": "#8b5cf6", "marginBottom": "6px"}),
                    html.P("Super high multipliers (10.00x - 100.00x+) indicating legendary round durations. Initiates automatic post-round grace extensions.", style={"fontSize": "12px", "color": text_color})
                ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "borderLeft": "5px solid #8b5cf6", "flex": "1", "minWidth": "250px"}),
            ], style={"display": "flex", "flexWrap": "wrap", "gap": "16px"})
        ])
    elif tab_name == "architecture":
        return html.Div([
            html.H4("🌐 Dual-Channel Intercept Logic Flow", 
                    style={"fontSize": "16px", "fontWeight": "700", "marginBottom": "16px", "color": up_color}),
            html.P("Our optimized python cloud monitor operates a sophisticated Dual-Channel Intercept System. This architecture eliminates missing rounds during browser reloads or WebSocket timeouts.",
                   style={"fontSize": "13px", "color": subtext_color, "marginBottom": "20px"}),
            html.Div([
                html.Strong("CHANNEL A: Socket Intercept", style={"color": accent_color, "fontSize": "14px", "display": "block", "marginBottom": "6px"}),
                html.P("Exposes a listener on Playwright's websocket.on('framereceived'). Extracts the binary stream, searches for 'multiplier' strings, and instantly registers the climb sequence. MAIN TELEMETRY LANE – Latency: <1ms.", style={"fontSize": "12px", "color": text_color})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "16px"}),
            html.Div([
                html.Strong("CHANNEL B: Mutation Callback (Fast Path)", style={"color": up_color, "fontSize": "14px", "display": "block", "marginBottom": "6px"}),
                html.P("Exposes a Javascript callback onDomCrashValueDetected. Attaches directly to the payouts container in Chromium DOM, bypassing JSON-RPC communication polling loops. FAST PATH FAIL-SAFE – Latency: <3ms.", style={"fontSize": "12px", "color": text_color})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "16px"}),
            html.Div([
                html.Strong("Chronological Recovery Fail-Safe Sequence (Anti-Boot Gap)", style={"color": "#ff9800", "fontSize": "14px", "display": "block", "marginBottom": "10px"}),
                html.P("A critical hazard in traditional web scraping is the Boot Gap — rounds played during reloads, network timeouts, or docker containers scaling up. Legacy scripts missed these forever, corrupting statistics. Our recovery algorithm handles this cleanly:", style={"fontSize": "12px", "color": text_color, "marginBottom": "10px"}),
                html.Ol([
                    html.Li([html.Strong("Presence Verification:"), " Upon loading, the recovery module enters a structured sleep loop, waiting up to 45 seconds for the .payouts-block container to fully load and display visible historical multipliers."]),
                    html.Li([html.Strong("Sequence Match Anchor:"), " The engine retrieves the last 15 recorded rounds from the local JSONL. It performs a descending slide-sequence match (trying lengths of 5 down to 1) comparing DOM payouts against the recorded multipliers."]),
                    html.Li([html.Strong("Chronological Alignment:"), " If an exact anchor match is located at DOM Index i, the engine identifies that all multipliers from index 0 to i-1 are missed rounds."]),
                    html.Li([html.Strong("Chronological Insertion:"), " Gaps are filled chronologically, generating estimated end times and timestamps based on total reload duration. Scraper's current round number adjusts immediately to prevent offset collisions."]),
                ], style={"fontSize": "12px", "paddingLeft": "20px", "lineHeight": "1.8"})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}"}),
        ])
    elif tab_name == "calibration":
        return html.Div([
            html.H4("⚙️ Calibration Parameters & Terminal Logs Dictionary", 
                    style={"fontSize": "16px", "fontWeight": "700", "marginBottom": "16px", "color": up_color}),
            html.Div([
                html.Strong("Calibration Parameters (config_enhanced.yaml)", style={"fontSize": "14px", "color": accent_color, "display": "block", "marginBottom": "10px"}),
                html.Div([
                    html.P([html.Strong("memory_flush_interval (RAM Recycle Threshold): "), "The number of rounds before the scraper forces a soft page reload and calls python's garbage collector. Nominally set to 150. This keeps Chrome's memory heap locked below 120MB indefinitely."], style={"fontSize": "12px", "marginBottom": "8px"}),
                    html.P([html.Strong("no_crash_reload (WS Stream Quiet Threshold): "), "The maximum seconds the health monitor waits with no WS activity before assuming a quiet-period stream disconnect and triggering a reload. Nominally set to 240s."], style={"fontSize": "12px", "marginBottom": "8px"}),
                    html.P([html.Strong("round_stale_after (Long Round Ceiling): "), "Tolerant limit of highly elongated rounds (extreme 1000x+ climbs). Nominally set to 90.0s to safely allow long runs while catching frozen tabs."], style={"fontSize": "12px"})
                ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "20px"}),
                html.Strong("Terminal Logs Interpretation Dictionary", style={"fontSize": "14px", "color": up_color, "display": "block", "marginBottom": "10px"}),
                html.Table([
                    html.Thead(html.Tr([
                        html.Th("Terminal Log Message Pattern", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}"}),
                        html.Th("Signal Interpretation", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}"}),
                    ])),
                    html.Tbody([
                        html.Tr([
                            html.Td("🔍 Initiating missed rounds recovery check...", style={"fontFamily": "monospace", "padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("The scraper has successfully booted or completed a reload. It is starting the sequence audit in the DOM to check for gaps.", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                        ]),
                        html.Tr([
                            html.Td("⚠️ No historical multipliers found in .payouts-block.", style={"fontFamily": "monospace", "padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("The scraper checked DOM payouts before they loaded. Our rebuilt script fixes this by sleeping and retrying until elements appear.", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                        ]),
                        html.Tr([
                            html.Td("🌐 BlueBox WebSocket Handshake intercepted: ...", style={"fontFamily": "monospace", "padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("Playwright successfully mapped Chromium's network layer and established a full duplex intercept with Spribe gaming sockets.", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                        ]),
                        html.Tr([
                            html.Td("🛫 Round #2146 initiated. Multiplier starting to climb...", style={"fontFamily": "monospace", "padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("WebSocket registered a fresh round initiation. Active bets metrics are wiped, and lobbies are monitored for cashout actions.", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                        ]),
                        html.Tr([
                            html.Td("⚡ Fast Path DOM MutationObserver fully integrated.", style={"fontFamily": "monospace", "padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("MutationObserver successfully attached to '.payouts-block' DOM elements. Real-time crash detection backup is fully operational.", style={"padding": "8px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                        ]),
                        html.Tr([
                            html.Td("⚠️ Health Auditor scheduled self-healing reload. Reasons: ...", style={"fontFamily": "monospace", "padding": "8px", "fontSize": "11px"}),
                            html.Td("The Health Monitor detected an iframe lockup or response timeout. It scheduled a non-destructive page refresh to clear state.", style={"padding": "8px", "fontSize": "11px"}),
                        ]),
                    ])
                ], style={"width": "100%", "borderCollapse": "collapse", "background": card_bg, "borderRadius": "6px", "overflow": "hidden"})
            ])
        ])
    elif tab_name == "autobetting":
        # Load betting status & error logs
        status_data = {
            "last_updated": "Never",
            "auto_bet_enabled": False,
            "dry_run": False,
            "panels_count": 0,
            "last_signal": "WAIT",
            "last_stake": 0.0,
            "last_reason": "No data",
            "strategy": {
                "current_streak": 0,
                "current_T": 6,
                "current_M": 15,
                "martingale_step": 0,
                "profit": 0.0
            },
            "panels": []
        }
        _status_file = "betting_status.json"
        try:
            from runtime_paths import status_path as _rp_status_path
            _status_file = str(_rp_status_path("betting_status.json", env_names=("F35_STATUS_FILE", "F35_STATUS_PATH")))
        except Exception:
            pass
        _status_stale = True
        if os.path.exists(_status_file):
            try:
                _st_age = max(0.0, time.time() - os.path.getmtime(_status_file))
                _status_stale = _st_age > 45.0
                with open(_status_file, "r", encoding="utf-8") as f:
                    status_data = json.load(f)
            except Exception:
                pass

        errors_list = []
        if os.path.exists("betting_errors.csv"):
            try:
                with open("betting_errors.csv", "r", newline="", encoding="utf-8") as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        errors_list.append(row)
            except Exception:
                pass
        errors_list.reverse()
        errors_list = errors_list[:10]

        # Build Status Metrics Cards
        auto_enabled = status_data.get("auto_bet_enabled", False)
        dry_run = status_data.get("dry_run", True)
        status_badge_text = "🟢 ACTIVE AUTO-BET" if auto_enabled else "🔴 INACTIVE/OFF"
        status_badge_color = up_color if auto_enabled else down_color
        
        mode_badge_text = "🧪 DRY RUN SIMULATION" if dry_run else "⚡ LIVE MONEY MODE"
        mode_badge_color = "#ff9800" if dry_run else "#f44336" if auto_enabled else subtext_color

        strategy_info = status_data.get("strategy", {})
        _raw_sig = str(status_data.get("last_signal", "WAIT")).upper()
        _dec = status_data.get("decision") if isinstance(status_data.get("decision"), dict) else {}
        _dec_id = str(_dec.get("decision_id") or "")
        _sig_disp = "WAIT (STALE)" if _status_stale else f"{_raw_sig} ({status_data.get('last_stake', 0.0):.2f} KES)"

        metrics_grid = html.Div([
            html.Div([
                html.Span("🤖 Auto-Bet Status", style={"fontSize": "12px", "color": subtext_color, "display": "block"}),
                html.Span(status_badge_text, style={"fontSize": "15px", "fontWeight": "800", "color": status_badge_color})
            ], style={"background": card_bg, "padding": "10px 14px", "borderRadius": "6px", "border": f"1px solid {border_color}", "flex": "1", "minWidth": "140px"}),
            
            html.Div([
                html.Span("⚙️ Operating Mode", style={"fontSize": "12px", "color": subtext_color, "display": "block"}),
                html.Span(mode_badge_text, style={"fontSize": "15px", "fontWeight": "800", "color": mode_badge_color})
            ], style={"background": card_bg, "padding": "10px 14px", "borderRadius": "6px", "border": f"1px solid {border_color}", "flex": "1", "minWidth": "140px"}),

            html.Div([
                html.Span("📊 Analytical Preview (Not a Wager Directive)", style={"fontSize": "11px", "color": subtext_color, "display": "block"}),
                html.Span(_sig_disp,
                          style={"fontSize": "15px", "fontWeight": "800", "color": ("#fbbf24" if _status_stale else (up_color if _raw_sig == "BET" else accent_color))}),
                html.Span(f"Auth: Cockpit{' · ' + _dec_id if _dec_id else ''}", style={"fontSize": "10px", "color": subtext_color, "display": "block"})
            ], style={"background": card_bg, "padding": "10px 14px", "borderRadius": "6px", "border": f"1px solid {border_color}", "flex": "1", "minWidth": "160px"}),

            html.Div([
                html.Span("🔄 Martingale Step / Limit M", style={"fontSize": "12px", "color": subtext_color, "display": "block"}),
                html.Span(f"Step {strategy_info.get('martingale_step', 0)} / Depth {strategy_info.get('current_M', 15)}", 
                          style={"fontSize": "15px", "fontWeight": "800", "color": "#ff9800"})
            ], style={"background": card_bg, "padding": "10px 14px", "borderRadius": "6px", "border": f"1px solid {border_color}", "flex": "1", "minWidth": "140px"}),

            html.Div([
                html.Span("💰 Accumulated Session Profit", style={"fontSize": "12px", "color": subtext_color, "display": "block"}),
                html.Span(f"{strategy_info.get('profit', 0.0):+.2f} KES", 
                          style={"fontSize": "15px", "fontWeight": "800", "color": up_color if strategy_info.get('profit', 0.0) >= 0 else down_color})
            ], style={"background": card_bg, "padding": "10px 14px", "borderRadius": "6px", "border": f"1px solid {border_color}", "flex": "1", "minWidth": "140px"}),
        ], style={"display": "flex", "flexWrap": "wrap", "gap": "10px", "marginBottom": "20px"})

        # Build Panels Monitor Row
        panels = status_data.get("panels", [])
        panels_rows = []
        if not panels:
            panels_rows.append(html.Tr([
                html.Td("No active betting panels currently detected. Ensure the Spribe Aviator iframe is loaded and active.", 
                        colSpan=6, style={"textAlign": "center", "padding": "15px", "color": subtext_color, "fontSize": "12px"})
            ]))
        else:
            for p in panels:
                p_idx = p.get("panel_index", 0)
                tab = p.get("active_tab", "Unknown")
                co_toggle = p.get("cashout_toggle", "Unknown")
                co_mult = p.get("cashout_multiplier", "Unknown")
                stake = p.get("stake", "Unknown")
                btn_state = p.get("button_state", "Unknown")
                btn_text = p.get("button_text", "")
                
                # Colors
                tab_color = up_color if tab == "Auto" else subtext_color
                co_toggle_color = up_color if co_toggle == "ON" else down_color
                btn_color = up_color if btn_state == "BET" else "#ff9800" if btn_state == "CANCEL" else down_color if btn_state == "CASHOUT" else text_color

                panels_rows.append(html.Tr([
                    html.Td(f"Panel #{p_idx + 1}", style={"padding": "10px", "fontWeight": "bold", "borderBottom": f"1px solid {border_color}"}),
                    html.Td(tab, style={"padding": "10px", "color": tab_color, "fontWeight": "600", "borderBottom": f"1px solid {border_color}"}),
                    html.Td(co_toggle, style={"padding": "10px", "color": co_toggle_color, "fontWeight": "600", "borderBottom": f"1px solid {border_color}"}),
                    html.Td(f"{co_mult}x", style={"padding": "10px", "fontFamily": "monospace", "fontWeight": "bold", "borderBottom": f"1px solid {border_color}"}),
                    html.Td(f"{stake} KES", style={"padding": "10px", "fontFamily": "monospace", "fontWeight": "bold", "borderBottom": f"1px solid {border_color}"}),
                    html.Td(html.Span(btn_text if btn_text else btn_state, style={"color": "#fff", "background": btn_color, "padding": "3px 8px", "borderRadius": "4px", "fontSize": "11px", "fontWeight": "bold"}), style={"padding": "10px", "borderBottom": f"1px solid {border_color}"}),
                ]))

        panels_table = html.Div([
            html.Strong("🖥️ Live Bet UI Monitor (Browser Controls telemetry)", style={"fontSize": "14px", "color": accent_color, "display": "block", "marginBottom": "10px"}),
            html.Table([
                html.Thead(html.Tr([
                    html.Th("Control Panel", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}", "fontSize": "12px", "color": subtext_color}),
                    html.Th("Active Tab", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}", "fontSize": "12px", "color": subtext_color}),
                    html.Th("Auto Cashout", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}", "fontSize": "12px", "color": subtext_color}),
                    html.Th("Cashout Limit", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}", "fontSize": "12px", "color": subtext_color}),
                    html.Th("Current Stake", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}", "fontSize": "12px", "color": subtext_color}),
                    html.Th("Button Live Text", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}", "fontSize": "12px", "color": subtext_color}),
                ])),
                html.Tbody(panels_rows)
            ], style={"width": "100%", "borderCollapse": "collapse", "background": card_bg, "borderRadius": "6px", "overflow": "hidden", "marginBottom": "20px"})
        ])

        # Build Errors Log table
        error_rows = []
        if not errors_list:
            error_rows.append(html.Tr([
                html.Td("No automated betting execution errors logged. Operational parameters are nominal.", 
                        colSpan=6, style={"textAlign": "center", "padding": "15px", "color": up_color, "fontSize": "12px", "fontWeight": "600"})
            ]))
        else:
            for err in errors_list:
                ts = err.get("timestamp", "")
                if ts:
                    try:
                        local_err_dt = utc_naive_to_local(ts)
                        if local_err_dt is not None:
                            ts = local_err_dt.strftime("%H:%M:%S")
                    except Exception:
                        pass
                p_idx = err.get("panel_index", "-1")
                p_str = f"Panel #{int(p_idx) + 1}" if p_idx != "-1" else "N/A"
                action = err.get("action", "")
                err_type = err.get("error_type", "")
                msg = err.get("message", "")
                stk = err.get("stake", "0.0")
                target = err.get("target_multiplier", "0.0")

                error_rows.append(html.Tr([
                    html.Td(ts, style={"padding": "8px", "fontFamily": "monospace", "fontSize": "11px", "borderBottom": f"1px solid {border_color}", "color": subtext_color}),
                    html.Td(p_str, style={"padding": "8px", "fontSize": "11px", "borderBottom": f"1px solid {border_color}"}),
                    html.Td(action, style={"padding": "8px", "fontWeight": "600", "fontSize": "11px", "borderBottom": f"1px solid {border_color}"}),
                    html.Td(err_type, style={"padding": "8px", "color": down_color, "fontWeight": "bold", "fontSize": "11px", "borderBottom": f"1px solid {border_color}"}),
                    html.Td(msg, style={"padding": "8px", "fontSize": "11px", "borderBottom": f"1px solid {border_color}", "maxWidth": "300px", "overflow": "hidden", "textOverflow": "ellipsis", "whiteSpace": "nowrap"}),
                    html.Td(f"{stk} KES / {target}x", style={"padding": "8px", "fontFamily": "monospace", "fontSize": "11px", "borderBottom": f"1px solid {border_color}"}),
                ]))

        error_table = html.Div([
            html.Strong("🚨 Live Betting Error Log (Failure diagnostics)", style={"fontSize": "14px", "color": down_color, "display": "block", "marginBottom": "10px"}),
            html.Table([
                html.Thead(html.Tr([
                    html.Th("Time (UTC)", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}", "fontSize": "12px", "color": subtext_color}),
                    html.Th("Panel", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}", "fontSize": "12px", "color": subtext_color}),
                    html.Th("Action", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}", "fontSize": "12px", "color": subtext_color}),
                    html.Th("Error Type", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}", "fontSize": "12px", "color": subtext_color}),
                    html.Th("Diagnostic Message", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}", "fontSize": "12px", "color": subtext_color}),
                    html.Th("Stake/Limit", style={"textAlign": "left", "padding": "8px", "borderBottom": f"2px solid {border_color}", "fontSize": "12px", "color": subtext_color}),
                ])),
                html.Tbody(error_rows)
            ], style={"width": "100%", "borderCollapse": "collapse", "background": card_bg, "borderRadius": "6px", "overflow": "hidden"})
        ])

        manual_section = html.Div([
            html.Hr(style={"border": f"1px solid {border_color}", "margin": "30px 0"}),
            html.H4("📘 Operating Manual: Automated Betting Manager (betting_manager.py)", 
                    style={"fontSize": "16px", "fontWeight": "700", "marginBottom": "16px", "color": accent_color}),
            html.P("This user guide details the structural architecture, system parameters, metrics, telemetry monitoring, and diagnostic procedures of our automated bet executive module.",
                   style={"fontSize": "13px", "color": subtext_color, "marginBottom": "20px"}),
            
            # Sub-section 1: Core Architecture
            html.Div([
                html.H5("🏗️ 1. Architectural Role & Orchestration", style={"fontSize": "14px", "fontWeight": "700", "color": text_color, "marginBottom": "10px"}),
                html.P([
                    "The ", html.Code("betting_manager.py", style={"fontFamily": "monospace", "background": card_bg, "padding": "2px 4px", "borderRadius": "3px"}),
                    " module acts as the physical actuator for our ", html.Strong("Adaptive Geometric Martingale (AGM)"), " engine. "
                    "When the mathematical model registers a ripe probability state (such as a deep cold streak reaching the target threshold T), the Betting Manager intercepts the browser's DOM layer, "
                    "configures betting wagers and cashout points in the Spribe Aviator iframe, and physically places the wager."
                ], style={"fontSize": "12px", "lineHeight": "1.6", "color": text_color}),
                html.Ul([
                    html.Li([html.Strong("Deterministic Safeguards:"), " Integrates with the mathematical analyzer to enforce base stake limitations and stops betting wagers instantly once the dynamic stop-loss ceiling M is reached."]),
                    html.Li([html.Strong("Warm-Start Integration:"), " Upon boot or reload, the manager reads historical rounds from all_rounds.jsonl (up to 1500 records) to align state without losing track of current streak lengths."]),
                ], style={"fontSize": "12px", "paddingLeft": "20px", "lineHeight": "1.6", "marginTop": "8px", "color": subtext_color})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "16px"}),

            # Sub-section 2: Metrics Interpretation
            html.Div([
                html.H5("📊 2. Reading and Interpreting Live Metrics", style={"fontSize": "14px", "fontWeight": "700", "color": text_color, "marginBottom": "10px"}),
                html.Div([
                    html.Div([
                        html.Strong("🤖 Auto-Bet Status:"),
                        html.P("Indicates whether automated bet placement is globally enabled or disabled in config_enhanced.yaml. Safe entry requires this to be OFF during general network maintenance.", style={"fontSize": "11px", "color": subtext_color, "marginTop": "4px"})
                    ], style={"flex": "1", "minWidth": "200px"}),
                    html.Div([
                        html.Strong("🧪 Operating Mode:"),
                        html.P("Switches between 'DRY RUN' (simulated clicks and inputs – excellent for visual testing) and 'LIVE MONEY' (real bet execution inside the SportPesa account).", style={"fontSize": "11px", "color": subtext_color, "marginTop": "4px"})
                    ], style={"flex": "1", "minWidth": "200px"}),
                ], style={"display": "flex", "flexWrap": "wrap", "gap": "15px", "marginBottom": "12px"}),
                html.Div([
                    html.Div([
                        html.Strong("🎯 Next Signal / Stake:"),
                        html.P("Decided by the AGM analyzer. Shows 'BET' when conditions are perfect, accompanied by the calculated stake (doubling on losses, resetting on wins).", style={"fontSize": "11px", "color": subtext_color, "marginTop": "4px"})
                    ], style={"flex": "1", "minWidth": "200px"}),
                    html.Div([
                        html.Strong("🔄 Martingale Step / Limit M:"),
                        html.P("Shows current active doubling step in the sequence. If the game reaches depth M without a 2.00x+ win, the manager aborts further bets to save the bankroll.", style={"fontSize": "11px", "color": subtext_color, "marginTop": "4px"})
                    ], style={"flex": "1", "minWidth": "200px"}),
                ], style={"display": "flex", "flexWrap": "wrap", "gap": "15px"})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "16px"}),

            # Sub-section 3: Telemetry & Controls
            html.Div([
                html.H5("🖥️ 3. Live Bet UI Telemetry Monitor & Control Panels", style={"fontSize": "14px", "fontWeight": "700", "color": text_color, "marginBottom": "10px"}),
                html.P([
                    "The ", html.Strong("Live Bet UI Monitor"), " shows the exact state scraped directly from the Spribe Aviator iframe elements in real-time. "
                    "This lets operators verify that what the physical bot sees matches the internal state variables:"
                ], style={"fontSize": "12px", "lineHeight": "1.6", "color": text_color, "marginBottom": "10px"}),
                html.Ol([
                    html.Li([html.Strong("Active Tab (Bet vs Auto):"), " Verifies if the script successfully switched the UI to the 'Auto' tab. Auto cashout only triggers when the panel is on 'Auto'."]),
                    html.Li([html.Strong("Auto Cashout Switch:"), " Verifies if 'Auto Cash Out' is active (ON) inside the panel, acting as a critical fail-safe to prevent missed exits."]),
                    html.Li([html.Strong("Cashout Limit:"), " Tracks the actual text inside the cashout point input box (set to 2.00x for standard geometric play)."]),
                    html.Li([html.Strong("Current Stake:"), " Validates the cash amount typed into the first control panel spinner."]),
                    html.Li([html.Strong("Button Live Text:"), " Displays the current textual status of the main action button ('BET', 'CANCEL', or 'CASHOUT')."]),
                ], style={"fontSize": "12px", "paddingLeft": "20px", "lineHeight": "1.6", "color": subtext_color})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "16px"}),

            # Sub-section 4: Diagnostic Logs & Troubleshooting
            html.Div([
                html.H5("🚨 4. Error Diagnostics & Playbook Troubleshooting", style={"fontSize": "14px", "fontWeight": "700", "color": text_color, "marginBottom": "10px"}),
                html.P("In automated execution, latency and DOM mutations present significant challenges. Use the Live Betting Error Log to solve common wagers execution failures:", style={"fontSize": "12px", "lineHeight": "1.5", "marginBottom": "10px"}),
                html.Table([
                    html.Thead(html.Tr([
                        html.Th("Error Code / Type", style={"textAlign": "left", "padding": "6px", "borderBottom": f"2px solid {border_color}", "fontSize": "11px"}),
                        html.Th("Root Cause Diagnostic", style={"textAlign": "left", "padding": "6px", "borderBottom": f"2px solid {border_color}", "fontSize": "11px"}),
                        html.Th("Standard Mitigation Procedure", style={"textAlign": "left", "padding": "6px", "borderBottom": f"2px solid {border_color}", "fontSize": "11px"}),
                    ])),
                    html.Tbody([
                        html.Tr([
                            html.Td("DOM_NOT_FOUND", style={"padding": "6px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px", "fontWeight": "bold", "color": down_color}),
                            html.Td("The scraper could not find the 'app-bet-control' or '.bet-block' containers inside the game frame.", style={"padding": "6px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("Verify the Aviator game is fully loaded and SportPesa server has not redirected you. Refresh the tab if iframe is frozen.", style={"padding": "6px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                        ]),
                        html.Tr([
                            html.Td("SWITCHER_MISSING", style={"padding": "6px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px", "fontWeight": "bold", "color": down_color}),
                            html.Td("The 'Auto Cash Out' toggler element could not be queried or clicked in the located panel.", style={"padding": "6px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("Spribe may have pushed a micro UI layout update. Verify the CSS class names or fallback element handles in find_betting_panels().", style={"padding": "6px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                        ]),
                        html.Tr([
                            html.Td("STATE_MISMATCH", style={"padding": "6px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px", "fontWeight": "bold", "color": "#ff9800"}),
                            html.Td("Clicking 'BET' did not successfully transition the button into a pending 'CANCEL' or 'CASHOUT' state.", style={"padding": "6px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                            html.Td("Check if your SportPesa account has sufficient KES balance for the calculated stake, or if the round had already started.", style={"padding": "6px", "borderBottom": f"1px solid {border_color}", "fontSize": "11px"}),
                        ]),
                    ])
                ], style={"width": "100%", "borderCollapse": "collapse", "background": card_bg, "borderRadius": "4px", "overflow": "hidden"})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}", "marginBottom": "16px"}),

            # Sub-section 5: Telegram Remote Control
            html.Div([
                html.H5("🤖 5. Telegram Remote Control & Alert Service", style={"fontSize": "14px", "fontWeight": "700", "color": text_color, "marginBottom": "10px"}),
                html.P([
                    "The integration of our live-updating Telegram Bot provides a robust remote control and alerts system that operates directly on the main host server. "
                    "By querying Telegram's API in an isolated background thread, the bot intercepts commands, delivers real-time notifications, and acts as a complete physical remote."
                ], style={"fontSize": "12px", "lineHeight": "1.6", "color": text_color, "marginBottom": "12px"}),
                
                html.Div([
                    html.Div([
                        html.Strong("🔔 Hourly & Event Alerts:"),
                        html.Ul([
                            html.Li("Hourly general system heartbeat summary containing active modes, streak metrics, current bankroll session profits, and browser telemetry."),
                            html.Li("Instant notifications when real/simulated bets are successfully placed (detailing stake sizes and current sequence steps)."),
                            html.Li("Instant settlement reports on round crash end (won/lost outcomes, stake wagers, and updated session profits)."),
                            html.Li("Early warnings when cold streaks reach target threshold levels or approach critical stop-loss martingale depths.")
                        ], style={"paddingLeft": "15px", "marginTop": "4px"})
                    ], style={"flex": "1", "minWidth": "250px", "fontSize": "11px", "color": subtext_color}),
                    
                    html.Div([
                        html.Strong("🎮 Bot Command List:"),
                        html.Ul([
                            html.Li([html.Code("/status", style={"fontFamily": "monospace", "background": card_bg}), " - Requests immediate telemetry status report & metrics."]),
                            html.Li([html.Code("/toggle", style={"fontFamily": "monospace", "background": card_bg}), " - Globally enable/disable automated betting wagers (saves to config)."]),
                            html.Li([html.Code("/mode", style={"fontFamily": "monospace", "background": card_bg}), " - Toggle operating mode between 'LIVE MONEY' and 'DRY RUN' simulation."]),
                            html.Li([html.Code("/set_t <value>", style={"fontFamily": "monospace", "background": card_bg}), " - Set base streak threshold T dynamically (1 to 15)."]),
                            html.Li([html.Code("/set_m <value>", style={"fontFamily": "monospace", "background": card_bg}), " - Set maximum Martingale depth limit M dynamically (1 to 20)."]),
                            html.Li([html.Code("/set_stake <value>", style={"fontFamily": "monospace", "background": card_bg}), " - Adjust base AGM stake wagers in KES (1.0 to 5,000.0)."]),
                            html.Li([html.Code("/help", style={"fontFamily": "monospace", "background": card_bg}), " - Dispatches the remote command menu."])
                        ], style={"paddingLeft": "15px", "marginTop": "4px", "listStyleType": "none"})
                    ], style={"flex": "1", "minWidth": "250px", "fontSize": "11px", "color": subtext_color}),
                ], style={"display": "flex", "flexWrap": "wrap", "gap": "20px", "marginBottom": "12px"}),
                
                html.P([
                    html.Strong("🔐 Secure Connection:"),
                    " The bot executes a strict security handshake on every incoming message. Commands sent from unauthorized Telegram Chat IDs are automatically ignored and logged in telemetry, preventing bad actors from gaining access to your physical system control loops."
                ], style={"fontSize": "11px", "color": subtext_color})
            ], style={"background": card_bg, "padding": "16px", "borderRadius": "6px", "border": f"1px solid {border_color}"})
        ])

        return html.Div([
            html.H4("🤖 Real-Time Betting Engine Control Room & UI Telemetry", 
                    style={"fontSize": "16px", "fontWeight": "700", "marginBottom": "16px", "color": up_color}),
            html.P("This diagnostic panel provides absolute transparency into the automatic bet placement executive. It matches current target 't' and depth 'M' with real-time UI state polling.",
                   style={"fontSize": "13px", "color": subtext_color, "marginBottom": "20px"}),
            metrics_grid,
            panels_table,
            error_table,
            manual_section
        ])


@app.callback(
    Output("status-bar", "children"),
    [Input("interval", "n_intervals"), Input("theme-store", "data"), Input("agm-visibility-store", "data")],
)
def update_status(n, theme, _vis=None):
    t = _get_theme(theme)
    df = refresh_data()
    h = _feed_engine.get_health_fast()
    now = datetime.now()
    tz_lbl = local_tz_label()
    if df.empty:
        return html.Span(f"⏳ Waiting for crash log file at {os.path.basename(JSONL_PATH)}...",
                          style={"color": t["subtext"], "fontWeight": "bold"})

    fh_snap = _feed_health.snapshot()
    if fh_snap.get("consecutive_failures", 0) > 0:
        err_short = str(fh_snap.get("last_error") or "refresh error")[:90]
        badge = html.Span(
            f"🔴 FEED ERR (x{fh_snap['consecutive_failures']} · STALE)",
            style={"color": t["down"], "fontWeight": "700", "fontSize": "13px"},
        )
        extra_err = f" | LastErr: {err_short}"
    elif h.state == "ONLINE" and not fh_snap.get("stale", False):
        badge = html.Span("🟢 ONLINE", style={"color": t["up"], "fontWeight": "700", "fontSize": "13px"})
        extra_err = ""
    elif h.state == "BACKOFF":
        badge = html.Span(f"🟠 RETRY ({h.backoff_sec:.1f}s)", style={"color": "#ff9800", "fontWeight": "700", "fontSize": "13px"})
        extra_err = f" | Err: {str(h.last_error)[:60]}" if h.last_error else ""
    else:
        reason = fh_snap.get("stale_reason") or h.state
        badge = html.Span(f"🟡 STALE ({reason})", style={"color": t["down"], "fontWeight": "700", "fontSize": "13px"})
        extra_err = ""

    data_clock = "—"
    try:
        local_data_ts = utc_naive_to_local(df["timestamp"].iloc[-1])
        if local_data_ts is not None:
            data_clock = local_data_ts.strftime("%H:%M:%S")
    except Exception:
        pass
    age_txt = f"{h.last_data_age_sec:.0f}s ago" if h.last_data_age_sec >= 0 else "age?"
    gap_cnt = int(getattr(h, "gap_breaks_in_window", 0) or 0)
    vdrop_cnt = int(getattr(h, "vol_dropout_count", 0) or 0)
    return html.Span([
        badge, "  ",
        f"{len(df):,}/{max(len(df), h.total_indexed_rows):,} rounds | ",
        f"Latest: {float(df['crash'].iloc[-1]):.2f}x | ",
        f"Dedup: {h.dedup_dropped} | ",
        f"Gaps: {gap_cnt} · VolDrop: {vdrop_cnt} | ",
        f"Data: {data_clock} {tz_lbl} ({age_txt}) | ",
        f"UI: {now.strftime('%H:%M:%S')} {tz_lbl}{extra_err}",
    ], style={"color": t["text"]})


def _sync_shtc_and_guardian(df: pd.DataFrame) -> None:
    """
    Synchronize SHTC and BackboneGuardian strictly in canonical `round_idx` space.
    - Hydrates full JSONL archive history once per generation (no 2,500-row index mismatch).
    - Replays every unseen round (`round_idx > last_ridx`) chronologically so hits like
      155.09x never get skipped between 5-second heavy ticks.
    - Guarantees SHTC.live_dry == TopCard.Below across all tracked thresholds.
    """
    if df is None or df.empty:
        return
    with _shtc_sync_lock:
        cur_gen = _feed_engine.get_generation()
        ridx_series = df["round_idx"] if "round_idx" in df.columns else pd.Series(np.arange(1, len(df) + 1), index=df.index)
        cur_max_ridx = int(ridx_series.iloc[-1])
        first_ridx = int(ridx_series.iloc[0])

        gen_changed = (_SHTC_SYNC_STATE["gen"] != cur_gen)
        if gen_changed:
            _SHTC_SYNC_STATE["gen"] = cur_gen
            _SHTC_SYNC_STATE["last_ridx"] = 0
            _SHTC_SYNC_STATE["hydrated_archive"] = False
            if _SHTC is not None:
                _SHTC.reset(targets=list(DEFAULT_TRACKED_T))
            if _GUARDIAN is not None:
                _GUARDIAN.reset()

        # One-time full-archive hydration for SHTC + Guardian baseline calibration
        if _SHTC is not None and not _SHTC_SYNC_STATE["hydrated_archive"]:
            hydrated_rows = 0
            if not MANUAL_MODE and os.path.isfile(JSONL_PATH) and hasattr(_SHTC, "bootstrap_from_jsonl"):
                try:
                    hydrated_rows = _SHTC.bootstrap_from_jsonl(JSONL_PATH, targets=list(DEFAULT_TRACKED_T))
                except Exception:
                    hydrated_rows = 0
            if hydrated_rows <= 0:
                try:
                    crashes_arr = df["crash"].astype(float).tolist()
                    ridx_list = [int(x) for x in ridx_series.tolist()]
                    ts_list = df["timestamp"].tolist() if "timestamp" in df.columns else None
                    _SHTC.bootstrap_from_crashes(
                        crashes_arr,
                        targets=list(DEFAULT_TRACKED_T),
                        start_round_idx=first_ridx,
                        round_indices=ridx_list,
                        timestamps=ts_list,
                    )
                except Exception:
                    pass
            _SHTC_SYNC_STATE["hydrated_archive"] = True
            _SHTC_SYNC_STATE["last_ridx"] = _SHTC.get_last_round_idx() if hasattr(_SHTC, "get_last_round_idx") else cur_max_ridx

            if _GUARDIAN is not None:
                try:
                    base_map = {r["T"]: r for r in _SHTC.dashboard_rows(list(DEFAULT_TRACKED_T))}
                    _GUARDIAN.set_baseline(base_map)
                except Exception:
                    pass
            if _CONFIG_MGR is not None:
                try:
                    gaps_map = _SHTC.get_gaps_snapshot() if hasattr(_SHTC, "get_gaps_snapshot") else None
                    max_cold_obs = None
                    if 2.0 in (gaps_map or {}):
                        # Gaps above 2.0x minus 1 approximate completed <2x streaks
                        max_cold_obs = max((max(0, g - 1) for g in gaps_map[2.0]), default=0)
                    _CONFIG_MGR.update_anchored_reference(
                        gaps_by_target=gaps_map,
                        max_cold_streak_observed=max_cold_obs,
                        archive_rounds=int(_SHTC.get_last_round_idx() or len(df)),
                    )
                except Exception:
                    pass

        # Replay unseen canonical rows chronologically into SHTC, Guardian & Config/Wave Engine
        shtc_cursor = _SHTC.get_last_round_idx() if (_SHTC is not None and hasattr(_SHTC, "get_last_round_idx")) else _SHTC_SYNC_STATE["last_ridx"]
        guard_cursor = _GUARDIAN.get_status().get("last_round_idx", 0) if _GUARDIAN is not None else cur_max_ridx
        min_cursor = min(shtc_cursor, guard_cursor)

        if cur_max_ridx > min_cursor:
            unseen = df[ridx_series > min_cursor]
            if not unseen.empty:
                # For Guardian on initial cold startup, seed with tail 600 rows for instant KS/ACF readiness
                if guard_cursor == 0 and len(unseen) > 600 and _GUARDIAN is not None:
                    unseen_g = unseen.tail(600)
                else:
                    unseen_g = unseen

                for _, row in unseen.iterrows():
                    r_idx = int(row["round_idx"]) if "round_idx" in row else 0
                    c_val = float(row["crash"])
                    ts_val = row.get("timestamp")
                    ts_ep = ts_val.timestamp() if hasattr(ts_val, "timestamp") else None
                    if _SHTC is not None and r_idx > shtc_cursor:
                        _SHTC.observe_crash(c_val, r_idx, ts_epoch=ts_ep)
                        shtc_cursor = r_idx

                if _GUARDIAN is not None:
                    drift_z_ref = 0.0
                    if _SHTC is not None:
                        try:
                            feats_tmp = _SHTC.extract_causal_signal_features(list(DEFAULT_TRACKED_T))
                            drift_z_ref = float(feats_tmp.get("max_regime_drift_z", 0.0))
                        except Exception:
                            drift_z_ref = 0.0
                    for _, row in unseen_g.iterrows():
                        r_idx = int(row["round_idx"]) if "round_idx" in row else 0
                        if r_idx <= guard_cursor:
                            continue
                        c_val = float(row["crash"])
                        ts_val = row.get("timestamp")
                        ts_ep = ts_val.timestamp() if hasattr(ts_val, "timestamp") else None
                        v_ok = bool(row.get("vol_valid", True))
                        g_sec = row.get("gap_sec")
                        g_stat = _GUARDIAN.observe(
                            c_val,
                            r_idx,
                            ts_epoch=ts_ep,
                            vol_valid=v_ok,
                            gap_sec=float(g_sec) if g_sec is not None else None,
                            shtc_drift_z=drift_z_ref,
                        )
                        if _CONFIG_MGR is not None:
                            _CONFIG_MGR.step_round(
                                c_val,
                                r_idx,
                                ts_epoch=ts_ep,
                                gap_sec=float(g_sec) if g_sec is not None else None,
                                guardian_status=g_stat,
                                calibrator_status=_SIGNAL_CALIBRATOR.get_status() if _SIGNAL_CALIBRATOR is not None else None,
                            )
                        guard_cursor = r_idx

        # Update causal volume & player flow microstructure snapshot for AGMEngine scoring
        try:
            if len(df) >= 2 and "total_bets" in df.columns:
                b_cur = float(df["total_bets"].iloc[-1] or 0.0)
                b_prev = float(df["total_bets"].iloc[-2] or 0.0)
                v_ok_cur = bool(df["vol_valid"].iloc[-1]) if "vol_valid" in df.columns else (b_cur > 0.0)
                v_ok_prev = bool(df["vol_valid"].iloc[-2]) if "vol_valid" in df.columns else (b_prev > 0.0)
                _SHTC_SYNC_STATE["vol_valid"] = bool(v_ok_cur)
                if v_ok_cur and v_ok_prev and b_prev > 0.0:
                    _SHTC_SYNC_STATE["vol_rel_chg"] = (b_cur - b_prev) / b_prev
                else:
                    _SHTC_SYNC_STATE["vol_rel_chg"] = 0.0
            if len(df) >= 2 and "players" in df.columns:
                p_cur = float(df["players"].iloc[-1] or 0.0)
                p_prev = float(df["players"].iloc[-2] or 0.0)
                if p_cur > 0.0 and p_prev > 0.0:
                    _SHTC_SYNC_STATE["player_rel_chg"] = (p_cur - p_prev) / p_prev
                else:
                    _SHTC_SYNC_STATE["player_rel_chg"] = 0.0
        except Exception:
            pass

        _SHTC_SYNC_STATE["last_ridx"] = cur_max_ridx


@app.callback(
    Output("counters-row", "children"),
    [Input("interval", "n_intervals"), Input("theme-store", "data"), Input("agm-visibility-store", "data")],
)
def update_counters(n, theme, _vis=None):
    return _SCHEDULERS["counters"].run_coalesced(
        _feed_engine.get_version(),
        lambda _ver: _update_counters_impl(n, theme, _vis),
        no_update_value=dash.no_update,
    )


def _update_counters_impl(n, theme, _vis=None):
    t0 = time.monotonic()
    try:
        df = refresh_data()
        last_row_ts = df["timestamp"].iloc[-1] if not df.empty else None
        last_r_idx = int(df["round_idx"].iloc[-1]) if (not df.empty and "round_idx" in df.columns) else len(df)
        cache_key = (len(df), last_r_idx, last_row_ts, theme)

        try:
            trig_id = dash.callback_context.triggered_id
        except Exception:
            trig_id = None

        with _cache_lock:
            if "update_counters" in _callback_cache and _callback_cache["update_counters"].get("key") == cache_key:
                if n and n > 0 and trig_id != "agm-visibility-store":
                    return dash.no_update
                return _callback_cache["update_counters"]["value"]

        if not df.empty:
            _sync_shtc_and_guardian(df)

        t = _get_theme(theme)
        if df.empty:
            val = html.Div("No logs processed yet.", style={"color": t["subtext"], "padding": "20px", "textAlign": "center"})
        else:
            cards = []
            for thr in THRESHOLDS:
                cz, co = get_current_streak_fast(df, thr)
                card_style = dict(theme_card_style(t))
                card_style.update({"minWidth": "120px", "flex": "1 1 120px", "maxWidth": "160px"})
                cards.append(html.Div([
                    html.Div(f"≥ {thr:g}x", style={"fontWeight": "600", "fontSize": "12px", "color": t["subtext"], "marginBottom": "6px"}),
                    html.Div([
                        html.Span("Below: ", style={"fontSize": "11px", "color": t["subtext"]}),
                        html.Span(f"{cz}", style={"color": t["down"], "fontSize": "16px", "fontWeight": "700", "marginRight": "8px"}),
                        html.Span("Above: ", style={"fontSize": "11px", "color": t["subtext"]}),
                        html.Span(f"{co}", style={"color": t["up"], "fontSize": "16px", "fontWeight": "700"}),
                    ], style={"display": "flex", "justifyContent": "center", "alignItems": "center", "gap": "2px"}),
                ], style=card_style))
            val = cards

        with _cache_lock:
            _callback_cache["update_counters"] = {"key": cache_key, "value": val}
        _CALLBACK_TELEMETRY.record(
            "update_counters",
            duration_ms=(time.monotonic() - t0) * 1000.0,
            input_rows=len(df) if df is not None else 0,
            rendered_points=len(THRESHOLDS),
            feed_version=_feed_engine.get_version(),
            stale=bool(_feed_health.snapshot().get("stale")),
        )
        return val
    except Exception as exc:
        traceback.print_exc()
        _CALLBACK_TELEMETRY.record(
            "update_counters",
            duration_ms=(time.monotonic() - t0) * 1000.0,
            feed_version=_feed_engine.get_version(),
            stale=True,
            exc=exc,
        )
        return dash.no_update


@app.callback(
    Output("shtc-residuals-panel", "children"),
    [Input("interval", "n_intervals"),
     Input("theme-store", "data"),
     Input("dashboard-view-select", "value"),
     Input("agm-visibility-store", "data")],
)
def update_shtc_residuals(n, theme, view_mode="all", _vis=None):
    """SHTC residual table — canonical round_idx synced in lockstep with TopCard counters."""
    if not _view_allows(view_mode, ("all", "chart_focus", "counters_shtc")):
        return dash.no_update
    if not _HEAVY_CB_LOCK.acquire(blocking=False):
        return dash.no_update
    try:
        t = _get_theme(theme)
        text_c = t.get("text", "#eee")
        sub = t.get("subtext", "#aaa")
        panel = t.get("panel_bg", "#1a1a2e")
        border = t.get("border", "#333")

        df = refresh_data()
        last_r_idx = int(df["round_idx"].iloc[-1]) if (df is not None and not df.empty and "round_idx" in df.columns) else (len(df) if df is not None else 0)
        shtc_cache_key = (_feed_engine.get_version(), len(df) if df is not None else 0, last_r_idx, theme)
        try:
            trig_id = dash.callback_context.triggered_id
        except Exception:
            trig_id = None
        with _cache_lock:
            cached_shtc = _callback_cache.get("update_shtc_residuals")
            if cached_shtc is not None and cached_shtc.get("key") == shtc_cache_key:
                if n and n > 0 and trig_id not in ("dashboard-view-select", "agm-visibility-store"):
                    return dash.no_update
                return cached_shtc["value"]
        if _SHTC is not None and df is not None and not df.empty:
            _sync_shtc_and_guardian(df)
            try:
                eng = globals().get("_engine") or globals().get("engine")
                n_rows = int(df["round_idx"].iloc[-1]) if "round_idx" in df.columns else int(len(df))
                if eng is not None and str(getattr(eng, "last_signal", "") or "").upper() == "BET":
                    streak = int(getattr(eng, "current_streak", 0) or 0)
                    _SHTC.open_episode("agm_bet", 2.0, n_rows, streak=streak, p_hat=0.5)
            except Exception:
                pass

        rows = []
        if _SHTC is not None:
            try:
                rows = _SHTC.dashboard_rows(list(DEFAULT_TRACKED_T))
            except Exception:
                rows = []

        # Reconcile live_dry against TopCard get_current_streak_fast when latest hit is inside df
        topcard_below_map = {}
        if df is not None and not df.empty:
            for thr_v in DEFAULT_TRACKED_T:
                cz, _ = get_current_streak_fast(df, float(thr_v))
                topcard_below_map[float(thr_v)] = int(cz)

        header = [
            "T", "n", "mean", "med", "mode", "SD", "SE", "p10", "p90",
            "miss%", "live_dry", "dry/mean", "gap_z", "pct%", "drift", "status",
        ]
        th_style = {"padding": "5px 6px", "fontSize": "11px", "color": sub, "borderBottom": f"1px solid {border}", "whiteSpace": "nowrap"}
        td_style = {"padding": "5px 6px", "fontSize": "12px", "color": text_c, "textAlign": "center", "whiteSpace": "nowrap", "fontVariantNumeric": "tabular-nums"}
        head_cells = [html.Th(h, style=th_style) for h in header]
        body = []
        for r in rows:
            t_val = float(r.get("T", 0) or 0)
            st_txt = str(r.get("status", ""))
            st_color = "#4caf50" if st_txt == "RELIABLE" else ("#f59e0b" if st_txt.startswith("THIN") else "#ef4444")
            mean_v = float(r.get("mean", 0) or 0)
            dry_v = int(r.get("live_dry", 0) or 0)
            if t_val in topcard_below_map and df is not None and topcard_below_map[t_val] < len(df):
                dry_v = topcard_below_map[t_val]
            ratio_v = (float(dry_v) / mean_v) if mean_v > 0 else float(r.get("dry_mean_ratio") or 0.0)
            ratio_str = f"{ratio_v:.2f}x" if mean_v > 0 or ratio_v > 0 else "—"
            ratio_col = (
                "#ef4444" if ratio_v >= 3.0
                else "#f59e0b" if ratio_v >= 1.5
                else "#10b981" if ratio_v <= 0.5
                else text_c
            )
            gz_v = float(r.get("gap_z", 0.0) or 0.0)
            gpct_v = 100.0 * float(r.get("gap_pct", 0.0) or 0.0)
            dr_v = float(r.get("regime_drift_z", 0.0) or 0.0)
            dr_col = "#ef4444" if abs(dr_v) >= 2.5 else ("#f59e0b" if abs(dr_v) >= 1.7 else sub)
            cens_tag = " · GAP" if r.get("censored_live") else ""
            row_bg = "rgba(156,39,176,0.12)" if t_val == 250.0 else "transparent"
            cells = [
                html.Td(f"{t_val:g}x", style={**td_style, "fontWeight": "700"}),
                html.Td(str(r.get("n", 0)), style=td_style),
                html.Td(f"{mean_v:.1f}", style=td_style),
                html.Td(f"{float(r.get('median', 0)):.1f}", style=td_style),
                html.Td(f"{float(r.get('mode', 0)):.0f}", style=td_style),
                html.Td(f"{float(r.get('sd', 0)):.2f}", style=td_style),
                html.Td(f"{float(r.get('se', 0)):.2f}", style=td_style),
                html.Td(f"{float(r.get('p10', 0)):.0f}", style=td_style),
                html.Td(f"{float(r.get('p90', 0)):.0f}", style=td_style),
                html.Td(f"{100*float(r.get('miss_rate', 0)):.0f}%", style=td_style),
                html.Td(f"{dry_v}{cens_tag}", style={**td_style, "fontWeight": "700"}),
                html.Td(ratio_str, style={**td_style, "color": ratio_col, "fontWeight": "700"}),
                html.Td(f"{gz_v:+.2f}", style={**td_style, "color": ratio_col}),
                html.Td(f"{gpct_v:.0f}%", style=td_style),
                html.Td(f"{dr_v:+.1f}σ", style={**td_style, "color": dr_col}),
                html.Td(st_txt, style={**td_style, "color": st_color, "fontWeight": "600"}),
            ]
            body.append(html.Tr(cells, style={"background": row_bg}))
        if not body:
            body = [html.Tr([html.Td("No residual episodes yet — open signals via hunter/P2/AGM.",
                                     colSpan=len(header),
                                     style={**td_style, "color": sub})])]
        table = html.Table([
            html.Thead(html.Tr(head_cells)),
            html.Tbody(body),
        ], style={"width": "100%", "borderCollapse": "collapse", "background": panel})

        guard_note = ""
        if _GUARDIAN is not None:
            gs = _GUARDIAN.get_status()
            guard_note = (
                f" | 🛡️ Guardian: {gs.get('posture')} (exp ×{gs.get('exposure_mult', 1.0):.2f}, "
                f"CUSUM_cold={gs.get('max_cusum_cold', 0):.2f}, KS_p={gs.get('ks_p', 1.0):.3f})"
            )
        cal_note = ""
        if _SIGNAL_CALIBRATOR is not None:
            cs = _SIGNAL_CALIBRATOR.get_status()
            cal_note = f" | ⚙️ SHTC Signal Weight: {cs.get('total_shtc_weight', 0.0):.2f} ({'ACTIVE' if cs.get('shtc_signal_active') else 'ADVISORY/KILL-SWITCH'})"
        wave_note = ""
        if _CONFIG_MGR is not None:
            csnap = _CONFIG_MGR.get_snapshot()
            wv = csnap.get("wave") or {}
            lv = csnap.get("live") or {}
            n_conf = len(csnap.get("conflicts") or [])
            wave_note = (
                f" | 🌊 Wave: {wv.get('phase')} (sub2x={float(wv.get('sub2x_pressure', 0.0)):.2f}, "
                f"anchorT={lv.get('dynamic_T_anchor')}, ceil={lv.get('secondary_target_ceiling')}x, "
                f"conflicts={n_conf})"
            )
        note = html.Div(
            "SHTC (canonical round_idx, gap-censored >180s, right-censored survival pct%): "
            f"live_dry == TopCard Below.{guard_note}{cal_note}{wave_note}",
            style={"fontSize": "11px", "color": sub, "textAlign": "center", "marginTop": "6px"},
        )
        val = html.Div([table, note])
        with _cache_lock:
            _callback_cache["update_shtc_residuals"] = {"key": shtc_cache_key, "value": val}
        return val
    except Exception as exc:
        return html.Div(f"SHTC panel error: {exc}", style={"color": "#f66", "padding": "8px", "fontSize": "12px"})
    finally:
        try:
            _HEAVY_CB_LOCK.release()
        except Exception:
            pass


@app.callback(
    [Output("drawing-draft-store", "data"),
     Output("drawing-version-store", "data"),
     Output("drawing-hint-text", "children")],
    [Input("crash-graph", "clickData"),
     Input("crash-graph", "relayoutData"),
     Input("drawing-undo-btn", "n_clicks"),
     Input("drawing-clear-btn", "n_clicks")],
    [State("drawing-tool-mode", "value"),
     State("drawing-draft-store", "data"),
     State("drawing-version-store", "data")],
    prevent_initial_call=True,
)
def handle_chart_drawing_interaction(click_data, relayout_data, undo_clicks, clear_clicks, tool_mode, draft, ver):
    ctx = dash.callback_context
    trig = ctx.triggered[0]["prop_id"].split(".")[0] if ctx.triggered else ""
    ver = int(ver or 0)

    if trig == "drawing-clear-btn":
        _drawing_store.clear_all()
        return None, ver + 1, "Drawings cleared"

    if trig == "drawing-undo-btn":
        items = _drawing_store.list_all()
        if items:
            _drawing_store.delete_by_id(items[-1]["id"])
            return None, ver + 1, "Removed last drawing"
        return None, ver, "No drawings to remove"

    if trig == "crash-graph" and relayout_data:
        if _drawing_store.apply_plotly_relayout_edits(relayout_data):
            return draft, ver + 1, "Saved shape edit"

    if trig == "crash-graph" and click_data and tool_mode and tool_mode != "none":
        pts = click_data.get("points") or []
        if not pts:
            return dash.no_update, dash.no_update, dash.no_update
        pt = pts[0]
        x_val = pt.get("x")
        y_val = float(pt.get("y", 1.0))

        if tool_mode == "sr_level":
            kind = "resistance" if y_val >= 2.0 else "support"
            _drawing_store.add_sr_level(y=y_val, kind=kind)
            return None, ver + 1, f"Added {kind} level at {y_val:.2f}x"

        if tool_mode in ("trendline", "sr_zone"):
            if not draft:
                return {"x0": x_val, "y0": y_val, "tool": tool_mode}, ver, f"Anchor 1 set ({y_val:.2f}x) — click point 2"
            if tool_mode == "trendline":
                _drawing_store.add_trendline(draft["x0"], draft["y0"], x_val, y_val)
                return None, ver + 1, "Trend line added"
            else:
                kind = "support" if min(draft["y0"], y_val) < 2.0 else "resistance"
                _drawing_store.add_sr_zone(draft["x0"], x_val, draft["y0"], y_val, kind=kind)
                return None, ver + 1, "S/R Zone added"

    return dash.no_update, dash.no_update, ""


@app.callback(
    Output("crash-graph", "figure"),
    [Input("interval-heavy", "n_intervals"),
     Input("chart-threshold", "value"),
     Input("indicator-select", "value"),
     Input("ma-period", "value"),
     Input("rsi-period", "value"),
     Input("macd-fast", "value"),
     Input("macd-slow", "value"),
     Input("macd-signal", "value"),
     Input("bb-period", "value"),
     Input("bb-std", "value"),
     Input("vol-ma-period", "value"),
     Input("players-ma-period", "value"),
     Input("tracked-ma-period", "value"),
     Input("points-limit", "value"),
     Input("axis-mode", "value"),
     Input("y-scale-mode", "value"),
     Input("vol-compare-mode", "value"),
     Input("drawing-version-store", "data"),
     Input("theme-store", "data"),
     Input("dashboard-view-select", "value"),
     Input("agm-visibility-store", "data")],
    [State("crash-graph", "relayoutData")],
)
def update_chart(n, threshold, indicators, ma_period, rsi_period, macd_fast, macd_slow,
                  macd_signal, bb_period, bb_std, vol_ma_period, players_ma_period,
                  tracked_ma_period, points_limit, axis_mode, y_scale_mode,
                  vol_compare_mode, drawing_ver, theme, view_mode, _vis, relayout_data):
    if not _view_allows(view_mode, ("all", "chart_focus", "chart_only")):
        return dash.no_update
    return _SCHEDULERS["chart"].run_coalesced(
        _feed_engine.get_version(),
        lambda _ver: _update_chart_impl(
            n, threshold, indicators, ma_period, rsi_period, macd_fast, macd_slow,
            macd_signal, bb_period, bb_std, vol_ma_period, players_ma_period,
            tracked_ma_period, points_limit, axis_mode, y_scale_mode,
            vol_compare_mode, drawing_ver, theme, relayout_data,
        ),
        no_update_value=dash.no_update,
    )


def _update_chart_impl(n, threshold, indicators, ma_period, rsi_period, macd_fast, macd_slow,
                  macd_signal, bb_period, bb_std, vol_ma_period, players_ma_period,
                  tracked_ma_period, points_limit, axis_mode, y_scale_mode,
                  vol_compare_mode, drawing_ver, theme, relayout_data):
    _cb_t0 = time.monotonic()
    # Bounded indicator periods & row requests (DASH-002)
    ma_period = _clamp_period(ma_period, DEFAULT_MA_PERIOD)
    rsi_period = _clamp_period(rsi_period, DEFAULT_RSI_PERIOD)
    macd_fast = _clamp_period(macd_fast, DEFAULT_MACD_FAST)
    macd_slow = _clamp_period(macd_slow, DEFAULT_MACD_SLOW)
    macd_signal = _clamp_period(macd_signal, DEFAULT_MACD_SIGNAL)
    bb_period = _clamp_period(bb_period, DEFAULT_BB_PERIOD)
    vol_ma_period = _clamp_period(vol_ma_period, DEFAULT_VOL_MA_PERIOD)
    players_ma_period = _clamp_period(players_ma_period, DEFAULT_PLAYERS_MA_PERIOD)
    tracked_ma_period = _clamp_period(tracked_ma_period, DEFAULT_TRACKED_MA_PERIOD)

    # Lazy full-history loading: honor requested points_limit capped at MAX_LOADED_ROWS_CAP
    requested = _clamp_points_limit(points_limit, MAX_LOADED_ROWS_CAP)
    df = refresh_data(requested_rows=requested)

    # Also auto-page earlier chunks if user panned left near the start of the loaded window
    if relayout_data and isinstance(relayout_data, dict):
        x0 = relayout_data.get("xaxis.range[0]")
        if x0 is not None and not df.empty and "round_idx" in df.columns:
            try:
                if float(x0) <= float(df["round_idx"].iloc[0]) + 50:
                    df = refresh_data(requested_rows=min(MAX_LOADED_ROWS_CAP, len(df) + 4000))
            except Exception:
                pass

    feed_ver = _feed_engine.get_version()
    cache_key = (
        feed_ver,
        len(df),
        threshold,
        tuple(indicators) if indicators else (),
        ma_period,
        rsi_period,
        macd_fast,
        macd_slow,
        macd_signal,
        bb_period,
        bb_std,
        vol_ma_period,
        players_ma_period,
        tracked_ma_period,
        points_limit,
        axis_mode,
        y_scale_mode,
        vol_compare_mode,
        drawing_ver,
        theme,
    )

    try:
        trig_id = dash.callback_context.triggered_id
    except Exception:
        trig_id = None

    with _cache_lock:
        if "update_chart" in _callback_cache and _callback_cache["update_chart"].get("key") == cache_key:
            if n and n > 0 and trig_id not in ("dashboard-view-select", "agm-visibility-store"):
                return dash.no_update
            return _callback_cache["update_chart"]["value"]

    t = _get_theme(theme)
    try:
        indicators = indicators or []
        if df.empty:
            fig = go.Figure()
            fig.add_annotation(text="Waiting for active rounds...",
                                x=0.5, y=0.5, showarrow=False,
                                font=dict(size=16, color=t["subtext"]))
            fig.update_layout(template=t["template"], uirevision="keep",
                               paper_bgcolor=t["panel_bg"], plot_bgcolor=t["panel_bg"])
            return fig

        show_rsi = "RSI" in indicators
        show_macd = "MACD" in indicators
        show_vol = "VOL" in indicators or "VOL_MA" in indicators
        show_players = "PLAYERS" in indicators or "PLAYERS_MA" in indicators
        show_tracked = "TRACKED" in indicators or "TRACKED_MA" in indicators

        panel_rows = ["price"]
        if show_rsi:
            panel_rows.append("rsi")
        if show_macd:
            panel_rows.append("macd")
        if show_vol:
            panel_rows.append("vol")
        if show_players:
            panel_rows.append("players")
        if show_tracked:
            panel_rows.append("tracked")
        n_rows = len(panel_rows)
        row_of = {name: i + 1 for i, name in enumerate(panel_rows)}

        if n_rows == 1:
            row_heights = [1.0]
        else:
            price_h = 0.48 if n_rows >= 3 else 0.56
            sub_h = (1.0 - price_h) / (n_rows - 1)
            row_heights = [price_h] + [sub_h] * (n_rows - 1)

        fig = make_subplots(rows=n_rows, cols=1, shared_xaxes=True,
                             row_heights=row_heights, vertical_spacing=0.03)

        # Full-history slicing without the 1000-row truncation bug
        if points_limit and points_limit > 0:
            display_limit = int(points_limit)
        else:
            display_limit = len(df)

        max_warmup = max(
            ma_period or 0,
            rsi_period or 0,
            (macd_slow or 26) + (macd_signal or 9),
            bb_period or 0,
            vol_ma_period or 0,
            players_ma_period or 0,
            tracked_ma_period or 0,
            60,
        )
        slice_len = min(len(df), display_limit + max_warmup)
        df_calc = df.tail(slice_len).copy()
        df_display = df_calc.tail(min(len(df_calc), display_limit)).copy()

        # Isolate warm-ups across feed outage breaks (gap > 180s) and mask Bets-Vol dropouts
        if "is_gap_break" in df_calc.columns:
            seg_breaks = df_calc["is_gap_break"]
        else:
            seg_breaks = df_calc["timestamp"].diff().dt.total_seconds().fillna(0.0) > 180.0
        vol_mask = df_calc["vol_valid"] if "vol_valid" in df_calc.columns else (df_calc["total_bets"].astype(float) > 0.0)
        players_mask = df_calc["players_valid"] if "players_valid" in df_calc.columns else (df_calc["players"].astype(float) > 0.0)
        vol_clean = clean_volume_series(df_calc["total_bets"], valid_mask=vol_mask)
        players_clean = clean_volume_series(df_calc["players"], valid_mask=players_mask)

        # Compute full-precision gap-isolated indicators on df_calc BEFORE decimation so warm-up is exact
        ma_full = compute_moving_average(df_calc["crash"], ma_period, segment_breaks=seg_breaks) if ("MA" in indicators and ma_period) else None
        bb_upper_full = bb_lower_full = None
        if "BB" in indicators and bb_period:
            _, bb_upper_full, bb_lower_full = compute_bollinger_bands(df_calc["crash"], bb_period, bb_std, segment_breaks=seg_breaks)
        rsi_full = rsi_ma_full = None
        if show_rsi and rsi_period:
            rsi_full, rsi_ma_full = compute_wilder_rsi(df_calc["crash"], rsi_period, max(5, int(rsi_period)), segment_breaks=seg_breaks)
        macd_res = None
        if show_macd:
            macd_res = compute_macd(df_calc["crash"], macd_fast or 12, macd_slow or 26, macd_signal or 9, segment_breaks=seg_breaks)
        vol_colors_full, _ = compute_directional_volume_colors(
            df_calc["total_bets"], up_color=t["up"], down_color=t["down"],
            flat_color=t["flat"], compare_mode=vol_compare_mode or "prev", valid_mask=vol_mask,
        )
        vol_ma_full = compute_moving_average(vol_clean, vol_ma_period, segment_breaks=seg_breaks) if ("VOL_MA" in indicators and vol_ma_period) else None
        players_colors_full, _ = compute_directional_volume_colors(
            df_calc["players"], up_color=t["up"], down_color=t["down"],
            flat_color=t["flat"], compare_mode=vol_compare_mode or "prev", valid_mask=players_mask,
        )
        players_ma_full = compute_moving_average(players_clean, players_ma_period, segment_breaks=seg_breaks) if ("PLAYERS_MA" in indicators and players_ma_period) else None

        # Align indicator arrays to df_display, then apply bounded spike-preserving Min-Max decimation
        disp_idx = df_display.index
        keep_pos = decimate_minmax_indices(df_display["crash"].to_numpy(dtype=float), max_points=MAX_RENDER_POINTS)
        df_plot = df_display.iloc[keep_pos]
        plot_idx = df_plot.index

        use_index_axis = (axis_mode or "index") == "index"
        local_ts = utc_naive_to_local_series(df_plot["timestamp"])
        tz_lbl = local_tz_label()
        x_vals = df_plot["round_idx"] if (use_index_axis and "round_idx" in df_plot.columns) else (
            np.arange(len(df_plot)) if use_index_axis else local_ts
        )
        ts_text = local_ts.dt.strftime(f"%Y-%m-%d %H:%M:%S {tz_lbl}").tolist()

        price_row = row_of["price"]
        show_markers = len(df_plot) <= 350
        fig.add_trace(go.Scattergl(
            x=x_vals, y=df_plot["crash"],
            mode="lines+markers" if show_markers else "lines",
            name="Crash multiplier",
            line=dict(color=t["accent"], width=1.6),
            marker=dict(size=4, color=t["accent"]),
            customdata=ts_text,
            hovertemplate="Round %{x} | %{customdata}<br>Crash: %{y:.2f}x<extra></extra>",
        ), row=price_row, col=1)

        fig.add_hline(y=threshold, line=dict(color=t["down"], dash="dash", width=1.2),
                       annotation_text=f"Target {threshold}x",
                       annotation_position="top right", row=price_row, col=1)

        if ma_full is not None:
            fig.add_trace(go.Scattergl(
                x=x_vals, y=ma_full.loc[plot_idx],
                mode="lines", name=f"MA ({ma_period})",
                line=dict(color="#ff9800", width=1.8),
                connectgaps=False,
            ), row=price_row, col=1)

        if bb_upper_full is not None and bb_lower_full is not None:
            fig.add_trace(go.Scattergl(
                x=x_vals, y=bb_upper_full.loc[plot_idx],
                mode="lines", name=f"BB Upper ({bb_period})",
                line=dict(color="rgba(8,153,129,0.55)", width=1),
                connectgaps=False,
            ), row=price_row, col=1)
            fig.add_trace(go.Scattergl(
                x=x_vals, y=bb_lower_full.loc[plot_idx],
                mode="lines", name=f"BB Lower ({bb_period})",
                line=dict(color="rgba(8,153,129,0.55)", width=1),
                fill="tonexty", fillcolor="rgba(8,153,129,0.06)",
                connectgaps=False,
            ), row=price_row, col=1)

        if show_rsi and rsi_full is not None:
            rsi_row = row_of["rsi"]
            fig.add_hrect(y0=30, y1=70, fillcolor="rgba(171,71,188,0.08)", line_width=0, row=rsi_row, col=1)
            fig.add_trace(go.Scattergl(
                x=x_vals, y=rsi_full.loc[plot_idx],
                mode="lines", name=f"RSI ({rsi_period})",
                line=dict(color="#ab47bc", width=1.8),
                connectgaps=False,
            ), row=rsi_row, col=1)
            if rsi_ma_full is not None:
                fig.add_trace(go.Scattergl(
                    x=x_vals, y=rsi_ma_full.loc[plot_idx],
                    mode="lines", name="RSI MA",
                    line=dict(color="#f59e0b", width=1.3),
                    connectgaps=False,
                ), row=rsi_row, col=1)
            fig.add_hline(y=70, line=dict(color=t["down"], dash="dot", width=1), row=rsi_row, col=1)
            fig.add_hline(y=30, line=dict(color=t["up"], dash="dot", width=1), row=rsi_row, col=1)
            fig.update_yaxes(title_text="RSI", range=[0, 100], side="right", row=rsi_row, col=1, gridcolor=t["grid"])

        if show_macd and macd_res is not None:
            macd_row = row_of["macd"]
            hist_vals = macd_res["hist"].loc[plot_idx]
            hist_colors = [
                t["up"] if (pd.notna(v) and v >= 0) else t["down"] for v in hist_vals
            ]
            fig.add_trace(go.Bar(
                x=x_vals, y=hist_vals,
                name="MACD Hist",
                marker=dict(color=hist_colors, line=dict(width=0)),
                opacity=0.75,
            ), row=macd_row, col=1)
            fig.add_trace(go.Scattergl(
                x=x_vals, y=macd_res["macd"].loc[plot_idx],
                mode="lines", name=f"MACD ({macd_fast},{macd_slow})",
                line=dict(color="#2962ff", width=1.6),
                connectgaps=False,
            ), row=macd_row, col=1)
            fig.add_trace(go.Scattergl(
                x=x_vals, y=macd_res["signal"].loc[plot_idx],
                mode="lines", name=f"Signal ({macd_signal})",
                line=dict(color="#ff6d00", width=1.5),
                connectgaps=False,
            ), row=macd_row, col=1)
            fig.add_hline(y=0, line=dict(color=t["subtext"], dash="dot", width=0.8), row=macd_row, col=1)
            fig.update_yaxes(title_text="MACD", side="right", row=macd_row, col=1, gridcolor=t["grid"])

        if show_vol:
            vol_row = row_of["vol"]
            # Map df_calc indices to directional colors aligned to plot_idx
            calc_pos = {idx: pos for pos, idx in enumerate(df_calc.index)}
            bar_cols = [vol_colors_full[calc_pos[idx]] for idx in plot_idx]
            vol_plot_y = vol_clean.loc[plot_idx] if vol_clean is not None else pd.to_numeric(df_plot["total_bets"], errors="coerce")
            has_nonzero_vol = bool(vol_plot_y.notna().any() and (vol_plot_y.fillna(0.0) > 0.0).any())
            if "VOL" in indicators:
                fig.add_trace(go.Bar(
                    x=x_vals, y=vol_plot_y,
                    name=f"Bets Vol ({'vs prev' if vol_compare_mode == 'prev' else 'vs next'})",
                    marker=dict(color=bar_cols, line=dict(width=0)),
                    opacity=0.82,
                    customdata=ts_text,
                    hovertemplate="Round %{x} | %{customdata}<br>Bets: %{y:,.0f}<extra></extra>",
                ), row=vol_row, col=1)
            if vol_ma_full is not None and has_nonzero_vol:
                fig.add_trace(go.Scattergl(
                    x=x_vals, y=vol_ma_full.loc[plot_idx],
                    mode="lines", name=f"Volume MA ({vol_ma_period})",
                    line=dict(color="#f59e0b", width=1.6),
                    connectgaps=False,
                ), row=vol_row, col=1)
            if not has_nonzero_vol:
                fig.add_annotation(
                    text="No non-zero Bets Vol captured in this window (check scraper bets-count telemetry)",
                    xref=f"x{vol_row} domain" if vol_row > 1 else "x domain",
                    yref=f"y{vol_row} domain" if vol_row > 1 else "y domain",
                    x=0.5, y=0.5, showarrow=False,
                    font=dict(size=11, color=t["subtext"]),
                )
            fig.update_yaxes(title_text="Bets Vol", side="right", rangemode="tozero", row=vol_row, col=1, gridcolor=t["grid"])

        if show_players:
            players_row = row_of["players"]
            calc_pos = {idx: pos for pos, idx in enumerate(df_calc.index)}
            p_cols = [players_colors_full[calc_pos[idx]] for idx in plot_idx]
            if "PLAYERS" in indicators:
                fig.add_trace(go.Bar(
                    x=x_vals, y=df_plot["players"],
                    name=f"Players ({'vs prev' if vol_compare_mode == 'prev' else 'vs next'})",
                    marker=dict(color=p_cols, line=dict(width=0)),
                    opacity=0.82,
                    customdata=ts_text,
                    hovertemplate="Round %{x} | %{customdata}<br>Players: %{y:,.0f}<extra></extra>",
                ), row=players_row, col=1)
            if players_ma_full is not None:
                fig.add_trace(go.Scattergl(
                    x=x_vals, y=players_ma_full.loc[plot_idx],
                    mode="lines", name=f"Players MA ({players_ma_period})",
                    line=dict(color=t["accent"], width=1.6),
                    connectgaps=False,
                ), row=players_row, col=1)
            fig.update_yaxes(title_text="Players", side="right", row=players_row, col=1, gridcolor=t["grid"])

        if show_tracked:
            tracked_row = row_of["tracked"]
            tracked_df = compute_tracked_numbers(df_calc, threshold)
            if not tracked_df.empty:
                tracked_display = tracked_df.tail(min(len(tracked_df), display_limit))
                if use_index_axis:
                    if "round_idx" in tracked_display.columns:
                        tx_vals = tracked_display["round_idx"]
                    elif "round_idx" in df_calc.columns:
                        tx_vals = df_calc.loc[tracked_display.index, "round_idx"]
                    else:
                        tx_vals = np.arange(len(tracked_display))
                else:
                    tx_vals = utc_naive_to_local_series(tracked_display["timestamp"])
                if "TRACKED" in indicators:
                    fig.add_trace(go.Scatter(
                        x=tx_vals, y=tracked_display["tracked"],
                        mode="lines+markers", fill="tozeroy", name="Pre-Hit Streak",
                        line=dict(color=t["accent"], width=1.8),
                        marker=dict(size=4),
                        fillcolor="rgba(41,98,255,0.25)",
                    ), row=tracked_row, col=1)
                if "TRACKED_MA" in indicators and tracked_ma_period:
                    tracked_ma_full = compute_moving_average(tracked_df["tracked"].astype(float), tracked_ma_period)
                    fig.add_trace(go.Scatter(
                        x=tx_vals, y=tracked_ma_full.loc[tracked_display.index],
                        mode="lines", name=f"Streak MA ({tracked_ma_period})",
                        line=dict(color="#ff9800", width=1.6),
                    ), row=tracked_row, col=1)
            fig.update_yaxes(title_text="Pre-Hit", side="right", row=tracked_row, col=1, gridcolor=t["grid"])

        # Apply persisted Trend Lines & Support/Resistance Zones/Levels
        x_min_val = x_vals.iloc[0] if hasattr(x_vals, "iloc") else x_vals[0]
        x_max_val = x_vals.iloc[-1] if hasattr(x_vals, "iloc") else x_vals[-1]

        def _resolve_drawing_x(raw_x: Any) -> Any:
            if use_index_axis:
                if isinstance(raw_x, (int, float, np.integer, np.floating)):
                    return raw_x
                try:
                    ts_target = pd.Timestamp(raw_x)
                    pos = int(np.searchsorted(df["timestamp"].to_numpy(), ts_target.to_datetime64()))
                    pos = max(0, min(len(df) - 1, pos))
                    return int(df["round_idx"].iloc[pos]) if "round_idx" in df.columns else pos
                except Exception:
                    return x_min_val
            else:
                if isinstance(raw_x, (int, float, np.integer, np.floating)) and "round_idx" in df.columns:
                    r_arr = df["round_idx"].to_numpy(dtype=np.int64)
                    pos = int(np.searchsorted(r_arr, int(raw_x)))
                    pos = max(0, min(len(df) - 1, pos))
                    return df["timestamp"].iloc[pos]
                return raw_x

        draw_shapes, draw_annots = _drawing_store.to_plotly_shapes_and_annotations(
            x_min=x_min_val,
            x_max=x_max_val,
            xref="x",
            yref="y",
            x_resolver=_resolve_drawing_x,
        )

        # Preserve Target line, RSI 30-70 band/lines, and MACD zero-line shapes/annotations
        # AFTER editable DrawingStore shapes so shapes[0..N-1] maps 1:1 to DrawingStore!
        existing_shapes = []
        for shp in list(fig.layout.shapes or []):
            sd = shp.to_plotly_json() if hasattr(shp, "to_plotly_json") else dict(shp)
            sd["editable"] = False
            existing_shapes.append(sd)
        existing_annots = [
            ann.to_plotly_json() if hasattr(ann, "to_plotly_json") else dict(ann)
            for ann in list(fig.layout.annotations or [])
        ]

        # Highlighted latest value pill on right Y-axis (TradingView style)
        # Note: Plotly log10 axes expect annotation y-coordinates in log10 units.
        y_type = "log" if (y_scale_mode or "log") == "log" else "linear"
        last_crash = float(df_plot["crash"].iloc[-1])
        if not math.isfinite(last_crash):
            last_crash = 1.0
        pill_col = t["up"] if last_crash >= threshold else t["down"]
        pill_y = math.log10(max(last_crash, 1e-6)) if y_type == "log" else last_crash
        draw_annots.append(dict(
            x=1.0, xref="paper", y=pill_y, yref="y",
            text=f" {last_crash:.2f}x ", showarrow=False, xanchor="left",
            font=dict(size=11, color="#ffffff", family="monospace"),
            bgcolor=pill_col, borderpad=3,
        ))

        # Detect whether user is actively zoomed into a sub-range vs stuck on a stale/wider range.
        user_zoomed = False
        stale_range = False
        if use_index_axis and len(df_plot) >= 2:
            lo_x = float(x_min_val)
            hi_x = float(x_max_val)
            span_x = max(1.0, hi_x - lo_x)
            pad_x = max(1.0, span_x * 0.01)
            if isinstance(relayout_data, dict):
                rx0 = relayout_data.get("xaxis.range[0]")
                rx1 = relayout_data.get("xaxis.range[1]")
                if rx0 is not None and rx1 is not None:
                    try:
                        fx0, fx1 = float(rx0), float(rx1)
                        if fx1 > hi_x + max(5.0, span_x * 0.05) or fx0 < lo_x - max(5.0, span_x * 0.05):
                            stale_range = True
                        elif (fx1 - fx0) < span_x * 0.98 and fx1 > lo_x and fx0 < hi_x:
                            user_zoomed = True
                    except (TypeError, ValueError):
                        stale_range = False

        # Keep uirevision constant across live ticks (preserving cursor-anchored scrollZoom),
        # while changing when range preset, axis mode, y-scale toggles, or a stale wider range occurs.
        ui_rev = f"keep-{points_limit}-{axis_mode}-{y_scale_mode}{'-fit' if stale_range else ''}"

        fig.update_layout(
            title=dict(
                text=f"Live Multiplier Feed — {len(df_display):,} rounds (rendered {len(df_plot):,} pts)",
                font=dict(size=14, color=t["text"]),
            ),
            autosize=True,
            template=t["template"],
            paper_bgcolor=t["panel_bg"],
            plot_bgcolor=t["panel_bg"],
            font=dict(color=t["text"]),
            hovermode="x unified",
            hoverlabel=dict(bgcolor=t["panel_bg"], font=dict(color=t["text"]), bordercolor=t["border"]),
            legend=dict(x=0.01, y=0.99, bgcolor="rgba(0,0,0,0)", font=dict(color=t["text"], size=10),
                        bordercolor=t["border"], borderwidth=1),
            margin=dict(l=20, r=76, t=54, b=40),
            barmode="overlay",
            uirevision=ui_rev,
            shapes=draw_shapes + existing_shapes,
            annotations=draw_annots + existing_annots,
        )

        for r in range(1, n_rows + 1):
            fig.update_xaxes(
                showspikes=True, spikemode="across", spikesnap="cursor",
                spikecolor=t["subtext"], spikethickness=1, spikedash="dot",
                gridcolor=t["grid"], zerolinecolor=t["grid"], linecolor=t["border"],
                tickfont=dict(color=t["text"]), title_font=dict(color=t["text"]),
                row=r, col=1,
            )
            fig.update_yaxes(
                side="right",
                showspikes=True, spikecolor=t["subtext"], spikethickness=1, spikedash="dot",
                gridcolor=t["grid"], zerolinecolor=t["grid"], linecolor=t["border"],
                tickfont=dict(color=t["text"]), title_font=dict(color=t["text"]),
                row=r, col=1,
            )

        if not use_index_axis:
            fig.update_xaxes(
                rangeselector=dict(
                    buttons=[
                        dict(count=15, label="15m", step="minute", stepmode="backward"),
                        dict(count=1, label="1h", step="hour", stepmode="backward"),
                        dict(count=4, label="4h", step="hour", stepmode="backward"),
                        dict(step="all", label="All"),
                    ],
                    bgcolor=t["panel_bg"], activecolor=t["accent"],
                    font=dict(color=t["text"], size=10),
                    bordercolor=t["border"], borderwidth=1,
                ),
                row=1, col=1,
            )
            fig.update_xaxes(title_text=f"Timeline ({tz_lbl})", tickformat="%H:%M:%S", row=n_rows, col=1)
        else:
            # Show clean local timestamp labels mapped onto compressed round indices
            n_ticks = min(8, len(df_plot))
            xaxis_bottom_kwargs: Dict[str, Any] = {
                "title_text": f"Round Index (Gap-Compressed Timeline · {tz_lbl})",
                "row": n_rows,
                "col": 1,
            }
            if n_ticks >= 2:
                tick_pos = np.linspace(0, len(df_plot) - 1, n_ticks, dtype=int)
                tick_vals = [int(x_vals.iloc[i] if hasattr(x_vals, "iloc") else x_vals[i]) for i in tick_pos]
                tick_text = [local_ts.iloc[i].strftime("%m-%d %H:%M") for i in tick_pos]
                xaxis_bottom_kwargs.update(tickmode="array", tickvals=tick_vals, ticktext=tick_text)
                if not user_zoomed:
                    lo_x = float(x_min_val)
                    hi_x = float(x_max_val)
                    pad_x = max(1.0, (hi_x - lo_x) * 0.01)
                    xaxis_bottom_kwargs.update(range=[lo_x, hi_x + pad_x], autorange=False)
            fig.update_xaxes(**xaxis_bottom_kwargs)

        price_yaxis_kwargs = dict(
            title_text="Multiplier", type=y_type, side="right",
            title_font=dict(color=t["text"]), tickfont=dict(color=t["text"]),
            row=price_row, col=1, gridcolor=t["grid"],
        )
        if y_type == "linear":
            price_yaxis_kwargs["rangemode"] = "nonnegative"
        fig.update_yaxes(**price_yaxis_kwargs)

        fh_chart = _feed_health.snapshot()
        if fh_chart.get("stale"):
            stale_lbl = fh_chart.get("stale_reason") or "stale"
            fig.add_annotation(
                text=f"STALE DATA ({stale_lbl})",
                xref="paper", yref="paper", x=0.01, y=0.99,
                showarrow=False, font=dict(size=11, color=t["down"]),
                bgcolor=t["panel_bg"], bordercolor=t["down"], borderwidth=1,
            )

        with _cache_lock:
            _callback_cache["update_chart"] = {"key": cache_key, "value": fig}
        _est_bytes = min(MAX_CHART_PAYLOAD_BYTES_EST * 2, len(df_plot) * max(1, n_rows) * 160)
        _CALLBACK_TELEMETRY.record(
            "update_chart",
            duration_ms=(time.monotonic() - _cb_t0) * 1000.0,
            input_rows=len(df),
            rendered_points=len(df_plot),
            feed_version=feed_ver,
            payload_est_bytes=_est_bytes,
            stale=bool(fh_chart.get("stale")),
        )
        return fig

    except Exception as exc:
        traceback.print_exc()
        _CALLBACK_TELEMETRY.record(
            "update_chart",
            duration_ms=(time.monotonic() - _cb_t0) * 1000.0,
            input_rows=len(df) if df is not None else 0,
            rendered_points=0,
            feed_version=feed_ver,
            stale=True,
            exc=exc,
        )
        fig = go.Figure()
        fig.add_annotation(
            text=f"Error loading chart ({type(exc).__name__}: {str(exc)[:100]}).",
            x=0.5, y=0.5, showarrow=False, font=dict(color=t["down"]),
        )
        fig.update_layout(template=t["template"], uirevision="keep",
                           paper_bgcolor=t["panel_bg"], plot_bgcolor=t["panel_bg"],
                           font=dict(color=t["text"]))
        return fig


@app.callback(
    Output("stats-div", "children"),
    [Input("interval-heavy", "n_intervals"), Input("stats-threshold", "value"),
     Input("theme-store", "data"), Input("dashboard-view-select", "value")],
)
def update_stats_callback(n, threshold, theme, view_mode="all"):
    if not _view_allows(view_mode, ("all", "stats_binary")):
        return dash.no_update
    return _SCHEDULERS["stats"].run_coalesced(
        _feed_engine.get_version(),
        lambda _ver: _update_stats_impl(n, threshold, theme),
        no_update_value=dash.no_update,
    )


def _update_stats_impl(n, threshold, theme):
    df = refresh_data()
    last_row_ts = df["timestamp"].iloc[-1] if not df.empty else None
    last_r_idx = int(df["round_idx"].iloc[-1]) if (not df.empty and "round_idx" in df.columns) else len(df)
    cache_key = (len(df), last_r_idx, last_row_ts, threshold, theme)

    with _cache_lock:
        if "update_stats_callback" in _callback_cache and _callback_cache["update_stats_callback"].get("key") == cache_key:
            return dash.no_update if (n and n > 0) else _callback_cache["update_stats_callback"]["value"]

    t = _get_theme(theme)
    if df.empty:
        val_out = html.Div("Waiting for stats sync...", style={"color": t["subtext"], "padding": "12px", "textAlign": "center"})
    else:
        _, zero_streaks, one_streaks = compute_streaks_for_threshold(df, threshold)
        zstats, ostats = compute_stats(zero_streaks), compute_stats(one_streaks)

        tracked_df = compute_tracked_numbers(df, threshold)
        tracked_avg = round(float(tracked_df["tracked"].mean()), 2) if not tracked_df.empty else None
        tracked_n = len(tracked_df)

        cell = {"padding": "10px 14px", "border": f"1px solid {t['border']}", "color": t["text"],
                "fontVariantNumeric": "tabular-nums"}
        header = {**cell, "background": t["panel_bg"] if theme == "light" else t["bg"],
                  "fontWeight": "bold"}
        tracked_cell = {**cell, "fontWeight": "bold", "color": t["accent"]}
        skew_delta = round(float(zstats.get("Mean", 0) or 0) - float(zstats.get("Median", 0) or 0), 2)
        val_out = html.Table([
            html.Tr([html.Th("Metric", style=header),
                     html.Th(f"Below {threshold}", style=header),
                     html.Th(f"At/Above {threshold}", style=header)]),
            *[html.Tr([html.Td(k, style=cell), html.Td(zstats[k], style=cell), html.Td(ostats[k], style=cell)])
              for k in ["Count", "Mean", "Median", "Max", "Min", "Mode"]],
            html.Tr([
                html.Td("Avg Pre-Hit Streak", style=tracked_cell),
                html.Td(tracked_avg if tracked_avg is not None else "—", style=tracked_cell),
                html.Td(f"n={tracked_n} · skew {skew_delta:+.1f}", style=cell),
            ]),
        ], style={"border": f"1px solid {t['border']}", "margin": "auto", "fontSize": "13px",
                  "borderCollapse": "collapse", "background": t["panel_bg"], "borderRadius": "6px", "overflow": "hidden"})

    with _cache_lock:
        _callback_cache["update_stats_callback"] = {"key": cache_key, "value": val_out}
    return val_out


@app.callback(
    Output("binary-div", "children"),
    [Input("interval-heavy", "n_intervals"), Input("binary-threshold", "value"),
     Input("theme-store", "data"), Input("dashboard-view-select", "value")],
)
def update_binary_callback(n, threshold, theme, view_mode="all"):
    if not _view_allows(view_mode, ("all", "stats_binary")):
        return dash.no_update
    return _SCHEDULERS["binary"].run_coalesced(
        _feed_engine.get_version(),
        lambda _ver: _update_binary_impl(n, threshold, theme),
        no_update_value=dash.no_update,
    )


def _update_binary_impl(n, threshold, theme):
    df = refresh_data()
    last_row_ts = df["timestamp"].iloc[-1] if not df.empty else None
    last_r_idx = int(df["round_idx"].iloc[-1]) if (not df.empty and "round_idx" in df.columns) else len(df)
    cache_key = (len(df), last_r_idx, last_row_ts, threshold, theme)

    with _cache_lock:
        if "update_binary_callback" in _callback_cache and _callback_cache["update_binary_callback"].get("key") == cache_key:
            return dash.no_update if (n and n > 0) else _callback_cache["update_binary_callback"]["value"]

    t = _get_theme(theme)
    if df.empty:
        val_out = html.Div("Waiting for binary sync...", style={"color": t["subtext"], "padding": "12px", "textAlign": "center"})
    else:
        binary = (df["crash"] >= threshold).astype(int).tolist()[-50:]
        spans = [html.Span(str(b), style={"color": t["up"] if b else t["down"],
                                           "fontWeight": "800", "fontSize": "18px",
                                           "marginRight": "4px"})
                 for b in binary]

        tracked_df_zero = compute_tracked_numbers(df, threshold)
        tracked_df_one = compute_hit_streaks(df, threshold)

        pre_hit_table = build_frequency_table_layout(
            tracked_df_zero, df,
            f"Pre-Hit (Miss) Streak Distribution (Below {threshold}x)",
            "Live zero streak", t
        )
        post_hit_table = build_frequency_table_layout(
            tracked_df_one, df,
            f"Post-Hit (Hit) Streak Distribution (At/Above {threshold}x)",
            "Live hit streak", t
        )

        val_out = html.Div([
            html.H5(f"Last {len(binary)} rounds (≥ {threshold}x)", style={"color": t["text"], "fontWeight": "600", "fontSize": "13px", "marginBottom": "6px"}),
            html.Div(spans, style={"padding": "8px", "background": t["panel_bg"], "borderRadius": "6px", "display": "inline-block", "boxShadow": "0 1px 3px rgba(0,0,0,0.05)"}),
            pre_hit_table,
            html.Hr(style={"margin": "16px 0", "borderColor": t["border"], "borderStyle": "dashed"}),
            post_hit_table,
        ], style={"textAlign": "center"})

    with _cache_lock:
        _callback_cache["update_binary_callback"] = {"key": cache_key, "value": val_out}
    return val_out


@app.callback(
    [Output("advisor-div", "children"),
     Output("transition-matrix-div", "children")],
    [Input("interval-heavy", "n_intervals"),
     Input("advisor-threshold", "value"),
     Input("advisor-strategy", "value"),
     Input("theme-store", "data"),
     Input("dashboard-view-select", "value")],
)
def update_advisor_callback(n, threshold, strategy, theme, view_mode="all"):
    if not _view_allows(view_mode, ("all", "advisor")):
        return dash.no_update, dash.no_update
    return _SCHEDULERS["advisor"].run_coalesced(
        _feed_engine.get_version(),
        lambda _ver: _update_advisor_impl(n, threshold, strategy, theme),
        no_update_value=(dash.no_update, dash.no_update),
    )


def _update_advisor_impl(n, threshold, strategy, theme):
    df = refresh_data()
    last_row_ts = df["timestamp"].iloc[-1] if not df.empty else None
    last_r_idx = int(df["round_idx"].iloc[-1]) if (not df.empty and "round_idx" in df.columns) else len(df)
    cache_key = (len(df), last_r_idx, last_row_ts, threshold, strategy, theme)

    with _cache_lock:
        if "update_advisor_callback" in _callback_cache and _callback_cache["update_advisor_callback"].get("key") == cache_key:
            if n and n > 0:
                return dash.no_update, dash.no_update
            res = _callback_cache["update_advisor_callback"]["value"]
            return res[0], res[1]

    t = _get_theme(theme)
    if df.empty:
        val0, val1 = html.Div("Waiting for data sync...", style={"color": t["subtext"]}), ""
    else:
        binary_full = (df["crash"] >= threshold).astype(int).tolist()
        runs = st.extract_alternating_runs(binary_full)
        streaks = st.extract_streak_lengths(binary_full)

        if len(runs) < 2:
            val0, val1 = html.Div("Insufficient historical runs to analyze gravity flow (need ≥ 2).",
                            style={"color": t["subtext"]}), ""
        else:
            m_zero_to_one, m_one_to_zero = st.build_separated_transition_matrices(runs)
            
            # Determine current streak type and length
            current_type = binary_full[-1]
            current_streak = runs[-1][1] if runs else 0
            
            # Use appropriate matrix for advice
            if current_type == 0:
                advice = st.entry_advisor(current_streak, m_zero_to_one, strategy)
            else:
                advice = st.entry_advisor(current_streak, m_one_to_zero, strategy)
                
            advice_color = t["up"] if advice.startswith("BET") else t["down"]

            # ---- Gravitational & Thermodynamic Calculations ----
            recent_window = 30
            last_bin_win = binary_full[-recent_window:] if len(binary_full) >= recent_window else binary_full
            recent_hits = sum(last_bin_win)
            
            p_empirical = sum(binary_full) / len(binary_full) if binary_full else 0.5
            expected_hits = len(last_bin_win) * p_empirical
            deviation = recent_hits - expected_hits
            
            max_dev = len(last_bin_win) * (p_empirical if p_empirical < 0.5 else 1.0 - p_empirical)
            max_dev = max_dev if max_dev > 0 else 1.0
            tension_index = min(100.0, (abs(deviation) / max_dev) * 100.0)
            
            if deviation < -1.5:
                cycle_phase = "❄️ Cold Cycle Deficit"
                phase_color = t["down"]
                tension_desc = "Stretched spring pulling UP (high recovery probability)"
            elif deviation > 1.5:
                cycle_phase = "🔥 Hot Cycle Surplus"
                phase_color = t["up"]
                tension_desc = "Compressed spring pushing DOWN (regression to mean)"
            else:
                cycle_phase = "⚖️ Dynamic Equilibrium"
                phase_color = t["flat"]
                tension_desc = "Perfect balance on gravitational baseline"

            # Pearson Correlation between Zero streaks and subsequent One streaks
            plunges = []
            spikes = []
            for i in range(len(runs) - 1):
                curr_type, curr_len = runs[i]
                next_type, next_len = runs[i+1]
                if curr_type == 0 and next_type == 1:
                    plunges.append(curr_len)
                    spikes.append(next_len)
                    
            corr_display = "Insufficient data (need ≥ 5 transitions)"
            corr_color = t["subtext"]
            if len(plunges) >= 5:
                try:
                    import numpy as np
                    r = np.corrcoef(plunges, spikes)[0, 1]
                    if not np.isnan(r):
                        corr_display = f"{r:+.3f}"
                        if abs(r) < 0.15:
                            corr_display += " (Verified Independent / Memoryless 🔌)"
                            corr_color = t["up"]
                        else:
                            corr_color = f"rgba({t['accent'][1:]}, 0.85)" if t['accent'].startswith('#') else t['accent']
                except Exception:
                    pass

            # Layout for the Advisor panel
            advisor_html = html.Div([
                # Row 1: Markov & Current Streak Info
                html.Div([
                    html.Div([
                        html.Span("Current streak size: ", style={"fontWeight": "500", "color": t["subtext"]}),
                        html.Span(f"{current_streak} {'Misses' if current_type == 0 else 'Hits'}", 
                                  style={"fontWeight": "800", "color": t["accent"], "fontSize": "18px"}),
                    ], style={"flex": "1", "minWidth": "200px"}),
                    html.Div([
                        html.Span("Markov Advisor: ", style={"fontWeight": "600", "fontSize": "13px"}),
                        html.Span(advice, style={"fontWeight": "800", "color": advice_color, "fontSize": "18px"}),
                    ], style={"flex": "2", "minWidth": "300px"}),
                ], style={"display": "flex", "flexWrap": "wrap", "gap": "12px", "justifyContent": "center", "marginBottom": "16px"}),
                
                # Row 2: Gravitational Flow & Thermodynamics
                html.Div([
                    html.Div([
                        html.H6("⚖️ Gravitational Flow Analyzer", style={"margin": "0 0 8px 0", "fontWeight": "700", "color": t["text"]}),
                        html.Div([
                            html.Span("System Phase: ", style={"color": t["subtext"], "fontSize": "12px"}),
                            html.Span(cycle_phase, style={"fontWeight": "700", "color": phase_color, "fontSize": "13px"}),
                        ]),
                        html.Div([
                            html.Span("Elastic Tension (U): ", style={"color": t["subtext"], "fontSize": "12px"}),
                            html.Span(f"{tension_index:.1f}%", style={"fontWeight": "700", "color": t["accent"], "fontSize": "13px"}),
                        ]),
                        html.Div(tension_desc, style={"fontSize": "11px", "color": t["subtext"], "fontStyle": "italic", "marginTop": "4px"}),
                    ], style={"flex": "1", "minWidth": "250px", "padding": "12px", "border": f"1px solid {t['border']}", "borderRadius": "6px", "background": t["panel_bg"]}),
                    
                    html.Div([
                        html.H6("🔬 Plunge-to-Spike Correlation", style={"margin": "0 0 8px 0", "fontWeight": "700", "color": t["text"]}),
                        html.Div([
                            html.Span("Empirical Correlation (r): ", style={"color": t["subtext"], "fontSize": "12px"}),
                            html.Span(corr_display, style={"fontWeight": "700", "color": corr_color, "fontSize": "13px"}),
                        ]),
                        html.Div("Measures if deeper cold cycles force corresponding spikes.", style={"fontSize": "11px", "color": t["subtext"], "marginTop": "4px"}),
                        html.Div("r ≈ 0 proves that transition heights are completely memoryless!", style={"fontSize": "10px", "color": t["flat"], "fontStyle": "italic", "marginTop": "2px"}),
                    ], style={"flex": "1", "minWidth": "250px", "padding": "12px", "border": f"1px solid {t['border']}", "borderRadius": "6px", "background": t["panel_bg"]}),
                ], style={"display": "flex", "flexWrap": "wrap", "gap": "16px", "justifyContent": "center"}),
            ], style={"textAlign": "center"})

            # Generate BOTH transition matrix tables
            def build_matrix_table(prob_matrix, title, row_label, t):
                common_currents = sorted(list(prob_matrix.keys()))[:10]
                if not common_currents:
                    return html.Div(f"No transitions available for {title}", style={"color": t["subtext"], "textAlign": "center", "fontSize": "12px"})
                    
                all_next = set()
                for cur in common_currents:
                    all_next.update(prob_matrix[cur].keys())
                sorted_next = sorted(all_next)[:10]
                
                header = html.Tr([html.Th(row_label, style={"padding": "6px 8px", "border": f"1px solid {t['border']}",
                                                            "backgroundColor": t["bg"], "fontWeight": "bold"})] +
                                 [html.Th(f"→ {nxt}", style={"padding": "6px 8px", "border": f"1px solid {t['border']}",
                                                             "backgroundColor": t["bg"], "fontWeight": "bold"})
                                  for nxt in sorted_next])
                                  
                rows_list = []
                for cur in common_currents:
                    row_cells = [html.Td(str(cur), style={"padding": "6px 8px", "border": f"1px solid {t['border']}",
                                                          "fontWeight": "bold", "backgroundColor": t["panel_bg"]})]
                    for nxt in sorted_next:
                        prob = prob_matrix[cur].get(nxt, 0.0)
                        if prob > 0:
                            display = f"{prob*100:.1f}%"
                            if prob == max(prob_matrix[cur].values()):
                                display = html.Span(display, style={"fontWeight": "800", "color": t["accent"]})
                        else:
                            display = "0.0%"
                        row_cells.append(html.Td(display, style={"padding": "6px 8px", "border": f"1px solid {t['border']}",
                                                                 "textAlign": "right", "backgroundColor": t["panel_bg"]}))
                    rows_list.append(html.Tr(row_cells))
                    
                return html.Div([
                    html.H5(title, style={"textAlign": "center", "color": t["text"], "fontWeight": "700", "fontSize": "13px", "marginBottom": "6px"}),
                    html.Table([header] + rows_list,
                               style={"borderCollapse": "collapse", "margin": "auto",
                                      "fontSize": "11px", "background": t["panel_bg"],
                                      "width": "100%", "borderRadius": "4px", "overflow": "hidden"})
                ], style={"flex": "1", "minWidth": "280px", "margin": "6px"})

            table_zero_to_one = build_matrix_table(m_zero_to_one, "Cold-to-Hot (Zero → One) Streak Transition Matrix", "Cold Length", t)
            table_one_to_zero = build_matrix_table(m_one_to_zero, "Hot-to-Cold (One → Zero) Streak Transition Matrix", "Hot Length", t)

            matrix_container = html.Div([
                table_zero_to_one,
                table_one_to_zero
            ], style={"display": "flex", "flexWrap": "wrap", "justifyContent": "center", "gap": "16px"})

            val0, val1 = advisor_html, matrix_container

    with _cache_lock:
        _callback_cache["update_advisor_callback"] = {"key": cache_key, "value": (val0, val1)}
    return val0, val1


@app.callback(
    Output("agm-mode-store", "data"),
    Input("agm-mode-dropdown", "value"),
)
def set_agm_mode(v):
    return v or "auto"


@app.callback(
    Output("hr-agm", "style"),
    Input("theme-store", "data"),
)
def theme_hr_agm(theme):
    return {"borderColor": _get_theme(theme)["border"]}


@app.callback(
    [Output("agm-signal-box",  "children"),
     Output("agm-signal-box",  "style"),
     Output("agm-last15",      "children"),
     Output("agm-status-div",  "children")],
    [Input("interval",             "n_intervals"),
     Input("agm-mode-store",       "data"),
     Input("theme-store",          "data"),
     Input("agm-visibility-store", "data")],
)
def update_agm(n, agm_mode, theme, _vis=None):
    if not _AGM_INFLIGHT_LOCK.acquire(blocking=False):
        return dash.no_update, dash.no_update, dash.no_update, dash.no_update
    try:
        return _update_agm_impl(n, agm_mode, theme)
    finally:
        _AGM_INFLIGHT_LOCK.release()


def _update_agm_impl(n, agm_mode, theme):
    df = refresh_data()
    if not df.empty:
        _sync_shtc_and_guardian(df)
    cur_gen = _feed_engine.get_generation()

    with _engine_lock:
        if _state.get("_agm_gen", 1) != cur_gen:
            _state["_agm_gen"] = cur_gen
            _state["_processed_len"] = 0
            _state["_last_agm_round_idx"] = 0
            _state["_session_anchor"] = 0
            _state["_session_anchor_round_idx"] = 0

        if not df.empty:
            ridx_col = df["round_idx"] if "round_idx" in df.columns else pd.Series(np.arange(1, len(df) + 1), index=df.index)
            boundaries = _detect_session_gaps(df)
            latest_boundary = boundaries[-1] if boundaries else 0
            boundary_round_idx = int(ridx_col.iloc[latest_boundary])
            prev_anchor_ridx = int(_state.get("_session_anchor_round_idx", 0) or 0)

            # Only reset AGM when a genuine NEW session boundary appears ahead of the previous anchor
            if boundary_round_idx > prev_anchor_ridx and boundary_round_idx > int(_state.get("_last_agm_round_idx", 0) or 0) - 1:
                _engine.__init__(
                    base_unit=_engine.base_unit, base_T=_engine.base_T,
                    base_M=_engine.base_M, profit_target=_engine.profit_target,
                    stop_loss=_engine.stop_loss,
                    nro_dynamic_t_m=getattr(_engine, "nro_dynamic_t_m", None),
                    min_stake=getattr(_engine, "min_stake", None),
                )
                if latest_boundary > 0:
                    warm_start_len = min(latest_boundary, 1500)
                    crashes_warm = df["crash"].iloc[latest_boundary - warm_start_len : latest_boundary].astype(float).tolist()
                    _engine.warm_start(crashes_warm)

                _state["_last_agm_round_idx"] = boundary_round_idx - 1
                _state["_session_anchor"] = latest_boundary
                _state["_session_anchor_round_idx"] = boundary_round_idx
                _state["session_boundaries"] = (_state["session_boundaries"] + [boundary_round_idx])[-200:]

            last_seen_ridx = int(_state.get("_last_agm_round_idx", 0) or 0)
            anchor_ridx = int(_state.get("_session_anchor_round_idx", int(ridx_col.iloc[0])) or 1)
            new_rows = df[ridx_col > last_seen_ridx]

            # Fast warm-start on large initial/catch-up bursts (avoids 4,000+ sequential CSV opens under _engine_lock)
            if len(new_rows) > 12:
                live_tail_n = 5
                warm_slice = new_rows.iloc[:-live_tail_n]
                if not warm_slice.empty:
                    _engine.warm_start(warm_slice["crash"].astype(float).tail(1500).tolist())
                    last_warm_ridx = int(warm_slice["round_idx"].iloc[-1]) if "round_idx" in warm_slice.columns else (last_seen_ridx + len(warm_slice))
                    last_seen_ridx = last_warm_ridx
                    _state["_last_agm_round_idx"] = last_warm_ridx
                    _state["_processed_len"] = last_warm_ridx
                new_rows = new_rows.iloc[-live_tail_n:]

            for _, row in new_rows.iterrows():
                r_idx = int(row["round_idx"]) if "round_idx" in row else (last_seen_ridx + 1)
                rno = max(1, (r_idx - anchor_ridx) + 1)
                sig, stake, reason = _engine.observe(
                    float(row["crash"]), rno,
                    player_count=float(row.get("players", 0) or 0),
                    total_win=None,
                    total_bets=float(row.get("total_bets", 0) or 0),
                )
                if agm_mode == "auto":
                    _engine.log_pred(rno)
                    if sig == "BET" and stake > 0:
                        won = float(row["crash"]) >= 2.0
                        _engine.settle(won, stake, rno)
                last_seen_ridx = r_idx
                _state["_last_agm_round_idx"] = r_idx
                _state["_processed_len"] = r_idx

    last_row_ts = df["timestamp"].iloc[-1] if not df.empty else None
    cache_key = (_state.get("_last_agm_round_idx", 0), last_row_ts, agm_mode, theme)

    try:
        trig_id = dash.callback_context.triggered_id
    except Exception:
        trig_id = None

    with _cache_lock:
        if "update_agm" in _callback_cache and _callback_cache["update_agm"].get("key") == cache_key:
            if n and n > 0 and trig_id != "agm-visibility-store":
                return dash.no_update, dash.no_update, dash.no_update, dash.no_update
            res = _callback_cache["update_agm"]["value"]
            return res[0], res[1], res[2], res[3]

    t   = _get_theme(theme)
    signal = _engine.last_signal
    sig_colors = {
        "BET":  ("#2ea043", "#ffffff"),
        "WAIT": ("#d29922", "#000000"),
        "STOP": ("#f85149", "#ffffff"),
    }
    bg, fg = sig_colors.get(signal, ("#888888", "#ffffff"))
    sig_style = {
        "display": "inline-block", "padding": "6px 14px",
        "borderRadius": "6px", "fontWeight": "800",
        "fontSize": "15px", "marginRight": "12px",
        "backgroundColor": bg, "color": fg,
        "boxShadow": f"0 2px 6px {bg}44"
    }
    sig_text = f"{signal} | T={_engine.current_T} M={_engine.current_M}"

    if df.empty:
        last15_div = html.Span("No activity logs", style={"color": t["subtext"]})
    else:
        vals = df["crash"].tail(15).tolist()
        last15_div = html.Span([
            html.Span(f"{v:.2f}x ",
                      style={"color": t["up"] if v >= 2.0 else t["down"],
                             "fontWeight": "800", "fontSize": "13px"})
            for v in vals
        ])

    # Status Panel
    p  = _engine.last_prediction
    ol = p.get("overload", 0)
    cl = p.get("cluster", 0)
    sp = p.get("se_pause", 0)
    chisq_sig = bool(p.get("chisq_sig", 0))
    chisq_p   = p.get("chisq_p")
    cs        = _engine.last_chisq

    regime_color = t["down"] if (ol > 0.25 or cl or chisq_sig) else t["up"]
    if chisq_sig:
        regime_label = "🔴 REGIME SHIFT (χ² verified)"
    elif ol > 0.25 or cl:
        regime_label = "⚠️ HIGH RISK"
    elif sp:
        regime_label = "⚠️ NOISY SYSTEM"
    else:
        regime_label = "✅ GEOMETRIC NORMAL"

    # Get composite signal metrics
    recent_list = list(_engine.recent_crashes)
    comp = _engine.last_composite
    if comp is None:
        comp = _engine.composite_regime_signal(recent_list)
        _engine.last_composite = comp

    eti_res = comp["eti"]
    chisq_res = comp["chisq"]
    quadrant = comp["quadrant"]
    action = comp["action"]
    stake_mult = comp["stake_mult"]
    sig_strength = comp["signal_strength"]

    # Calculate multi-timescale ETI trends
    eti_multi = _engine.eti_multi_window(recent_list)

    # Badges for timescales
    def make_badge(phase, val):
        b_color = t["flat"]
        if phase == "HOT":
            b_color = t["up"]
        elif phase == "COLD":
            b_color = t["down"]
        return html.Span(f"{val:+.1f}% ({phase})", style={
            "padding": "2px 6px", "borderRadius": "4px", "fontWeight": "bold",
            "fontSize": "11px", "backgroundColor": b_color + "18", "color": b_color,
            "marginRight": "6px", "border": f"1px solid {b_color}33"
        })

    short_badge  = make_badge(eti_multi["short"]["phase"], eti_multi["short"]["eti"])
    medium_badge = make_badge(eti_multi["medium"]["phase"], eti_multi["medium"]["eti"])
    long_badge   = make_badge(eti_multi["long"]["phase"], eti_multi["long"]["eti"])

    # Signal strength visual progress bar
    strength_pct = min(100, max(1, int(sig_strength * 100)))
    strength_color = t["accent"]
    if action == "DEFEND":
        strength_color = t["down"]
    elif "EXPLOIT" in action:
        strength_color = t["up"]

    bar_html = html.Div([
        html.Div(style={
            "width": f"{strength_pct}%",
            "height": "6px",
            "borderRadius": "3px",
            "backgroundColor": strength_color,
            "transition": "width 0.5s ease-in-out"
        })
    ], style={
        "width": "100%",
        "height": "6px",
        "borderRadius": "3px",
        "backgroundColor": t["border"],
        "marginTop": "4px",
        "marginBottom": "4px"
    })

    # Wilson interval and dual curve check
    p_hat_str = "Waiting for data..."
    p_hat_color = t["text"]
    if chisq_res:
        p_hat_str = f"{chisq_res['p_hat']:.3f} [{chisq_res['p_hat_ci_low']:.3f}, {chisq_res['p_hat_ci_high']:.3f}]"
        if chisq_res["p_regime"] == "HOT":
            p_hat_color = t["up"]
        elif chisq_res["p_regime"] == "COLD":
            p_hat_color = t["down"]

    # Post-hit renewal check
    best_k = 1
    max_ratio = -1.0
    for k in range(1, 11):
        exp_hot = _engine.expected_hot_gap(k)
        live_hot = _engine.live_hot_gap(k)
        ratio_hot = live_hot / exp_hot if exp_hot > 0 else 0.0
        if ratio_hot > max_ratio:
            max_ratio = ratio_hot
            best_k = k

    lhg = _engine.live_hot_gap(best_k)
    ehg = _engine.expected_hot_gap(best_k)
    ratio = max_ratio if max_ratio >= 0 else None

    ratio_color = t["flat"]
    if ratio is not None:
        if ratio > 1.15:
            ratio_color = t["down"]  # Cold hot-streak gaps (less frequent hits)
        elif ratio < 0.85:
            ratio_color = t["up"]    # Rich hot-streak gaps (more frequent hits)

    dual_curve_text = "N/A" if ratio is None else f"H{best_k}: {lhg:.1f}r / {ehg:.1f}r ({ratio:.2f}x)"

    chisq_line = (
        f"Waiting for ≥ 50 historical streaks..."
        if cs is None else
        f"χ² = {cs['chi2']} | dof = {cs['dof']} | p = {cs['p_value']:.4f} "
        f"({'[SIGNIFICANT]' if cs['significant'] else '[STABLE]'}) "
        f"({cs.get('n_classes_tested', cs.get('n_classes', 0))} bins)"
    )

    guardian_div = None
    if _GUARDIAN is not None:
        gs = _GUARDIAN.get_status()
        g_posture = gs.get("posture", "NORMAL")
        g_col = (
            t["down"] if g_posture == POSTURE_STAND_DOWN
            else "#ff9800" if g_posture in ("DEFENSIVE", "CAUTIOUS")
            else t["up"]
        )
        cal_txt = ""
        if _SIGNAL_CALIBRATOR is not None:
            cs_stat = _SIGNAL_CALIBRATOR.get_status()
            cal_txt = f" · SHTC_w={cs_stat.get('total_shtc_weight', 0.0):.2f} ({'ACTIVE' if cs_stat.get('shtc_signal_active') else 'KILL-SWITCH'})"
        guardian_div = html.Div([
            html.Span("🛡️ Backbone Guardian Posture: ", style={"fontWeight": "700", "color": t["subtext"], "fontSize": "12px"}),
            html.Span(
                f"{g_posture} (Size ×{gs.get('exposure_mult', 1.0):.2f} | Cap ×{gs.get('cap_mult', 1.0):.2f})",
                style={"fontWeight": "800", "color": g_col, "fontSize": "12px", "marginRight": "12px"},
            ),
            html.Span(
                f"CUSUM_cold={gs.get('max_cusum_cold', 0):.2f} · KS_D={gs.get('ks_d', 0):.3f} (p={gs.get('ks_p', 1):.3f}) · "
                f"ACF1={gs.get('acf1', 0):+.3f} · VolDrop={gs.get('vol_dropout_rate', 0)*100:.0f}% · "
                f"Clean={gs.get('clean_streak', 0)}/{gs.get('revalidation_target', 120)}{cal_txt} · {gs.get('reason', '')}",
                style={"fontSize": "11px", "color": t["subtext"]},
            ),
        ], style={"marginTop": "6px", "paddingTop": "6px", "borderTop": f"1px dashed {t['border']}"})

    footer_children = [
        html.Span("System Advisor Directive: ", style={"fontWeight": "600", "color": t["subtext"], "fontSize": "12px"}),
        html.Span(_engine.last_reason, style={"fontSize": "13px", "fontWeight": "600", "color": t["accent"], "fontStyle": "italic"}),
    ]
    if guardian_div is not None:
        footer_children.append(guardian_div)

    # 3-Column Bento Grid Layout
    status_div = html.Div([
        # Header Row
        html.Div([
            html.Div([
                html.Span("Active Signal: ", style={"fontWeight":"500","color":t["subtext"]}),
                html.Span(signal, style={"fontWeight":"800","color":bg,"fontSize":"18px", "marginRight": "16px"}),
                html.Span("System Regime: ", style={"fontWeight":"500","color":t["subtext"]}),
                html.Span(regime_label, style={"fontWeight":"800","color":regime_color}),
            ], style={"flex": "1"}),
            html.Div([
                html.Span(f"Net Profit/Loss: ", style={"fontWeight":"600","color":t["text"]}),
                html.Span(f"{_engine.profit:+.2f} units",
                          style={"fontWeight":"800", "color": t["up"] if _engine.profit >= 0 else t["down"]}),
                html.Span(f"  |  Rounds Processed: {_state['_processed_len']}", style={"color":t["subtext"], "fontSize": "11px", "marginLeft": "12px"}),
            ], style={"textAlign": "right"})
        ], style={"display": "flex", "flexWrap": "wrap", "justifyContent": "space-between", "alignItems": "center", "borderBottom": f"1px solid {t['border']}", "paddingBottom": "10px", "marginBottom": "12px"}),

        # Bento Grid
        html.Div([
            # Column 1: Composite Signal & Action
            html.Div([
                html.H6("🧭 Regime x ETI Composite Quadrant", style={"fontWeight": "700", "fontSize": "12px", "color": t["text"], "marginBottom": "8px"}),
                html.Div([
                    html.Span("Quadrant: ", style={"color": t["subtext"]}),
                    html.Span(quadrant.replace('_', ' '), style={"fontWeight": "700", "color": strength_color}),
                ], style={"marginBottom": "4px"}),
                html.Div([
                    html.Span("Target Action: ", style={"color": t["subtext"]}),
                    html.Span(action, style={"fontWeight": "700", "color": strength_color}),
                ], style={"marginBottom": "4px"}),
                html.Div([
                    html.Span("Stake Modifier: ", style={"color": t["subtext"]}),
                    html.Span(f"×{stake_mult:.2f}", style={"fontWeight": "700", "color": t["accent"]}),
                ], style={"marginBottom": "4px"}),
                html.Div([
                    html.Span(f"Signal Strength: {strength_pct}%", style={"color": t["subtext"]}),
                    bar_html
                ], style={"marginBottom": "6px"}),
                html.Div(comp["reason"], style={"fontSize": "11px", "color": t["subtext"], "fontStyle": "italic", "lineHeight": "1.3"}),
            ], style={"flex": "1", "minWidth": "250px", "padding": "12px", "border": f"1px solid {t['border']}", "borderRadius": "6px", "background": t["bg"]}),

            # Column 2: Elastic Tension Index (ETI)
            html.Div([
                html.H6("📈 Elastic Tension Index (ETI)", style={"fontWeight": "700", "fontSize": "12px", "color": t["text"], "marginBottom": "8px"}),
                html.Div([
                    html.Div([
                        html.Span(f"{eti_res.get('eti', 0.0):+.1f}%", style={"fontSize": "22px", "fontWeight": "800", "color": t["down"] if eti_res.get("phase") == "COLD" else t["up"]}),
                        html.Span(f" ({eti_res.get('phase')})", style={"fontSize": "12px", "fontWeight": "600", "color": t["subtext"]})
                    ], style={"marginBottom": "6px"}),
                    html.Div([
                        html.Span("Actual vs Exp Hits: ", style={"color": t["subtext"]}),
                        html.Span(f"{eti_res.get('actual_hits')} / {eti_res.get('expected')}", style={"fontWeight": "700", "color": t["text"]}),
                    ], style={"marginBottom": "8px"}),
                    html.Div("Multi-Timescale ETI: ", style={"color": t["subtext"], "fontSize": "11px", "fontWeight": "600", "marginBottom": "4px"}),
                    html.Div([short_badge, medium_badge, long_badge], style={"display": "flex", "flexWrap": "wrap", "gap": "4px", "marginBottom": "6px"}),
                    html.Div([
                        html.Span("Tension Trend: ", style={"color": t["subtext"]}),
                        html.Span(eti_multi["trend"].replace('_', ' '), style={"fontWeight": "700", "color": t["accent"]})
                    ], style={"fontSize": "11px"})
                ])
            ], style={"flex": "1", "minWidth": "250px", "padding": "12px", "border": f"1px solid {t['border']}", "borderRadius": "6px", "background": t["bg"]}),

            # Column 3: Goodness-of-Fit & Dual-Curve Renewal Check
            html.Div([
                html.H6("🔬 Dual-Curve Renewal & Goodness-of-Fit", style={"fontWeight": "700", "fontSize": "12px", "color": t["text"], "marginBottom": "8px"}),
                html.Div([
                    html.Span("MLE p_hat (95% CI): ", style={"color": t["subtext"]}),
                    html.Span(p_hat_str, style={"fontWeight": "700", "color": p_hat_color}),
                ], style={"marginBottom": "4px"}),
                html.Div([
                    html.Span("Post-Hit Renewal Check: ", style={"color": t["subtext"]}),
                    html.Span(dual_curve_text, style={"fontWeight": "700", "color": ratio_color}),
                ], style={"marginBottom": "4px"}),
                html.Div([
                    html.Span("Chi-Square Test: ", style={"color": t["subtext"]}),
                    html.Span(chisq_line, style={"fontSize": "11px", "color": t["text"]}),
                ], style={"marginBottom": "6px"}),
                html.Div([
                    html.Span(f"Current Streak: {_engine.current_streak} | ", style={"color":t["text"], "fontWeight": "600"}),
                    html.Span(f"T: {_engine.current_T} | ", style={"color":t["text"], "fontWeight": "600"}),
                    html.Span(f"M: {_engine.current_M}", style={"color":t["text"], "fontWeight": "600"}),
                ], style={"fontSize": "11px", "marginBottom": "4px"}),
                html.Div([
                    html.Span(f"Overload: {ol:+.3f} | ", style={"color":t["subtext"]}),
                    html.Span(f"Cluster Lock: {bool(cl)} | ", style={"color":t["subtext"]}),
                    html.Span(f"Cooldown: {_engine.cooldown_remaining if _engine.in_cooldown else 0}r", style={"color":t["subtext"]}),
                ], style={"fontSize": "11px"}),
            ], style={"flex": "1", "minWidth": "250px", "padding": "12px", "border": f"1px solid {t['border']}", "borderRadius": "6px", "background": t["bg"]})
        ], style={"display": "flex", "flexWrap": "wrap", "gap": "12px", "marginBottom": "12px"}),

        # Footer Row / Action Reason + Autonomous Backbone Guardian Posture
        html.Div(footer_children, style={"borderTop": f"1px solid {t['border']}", "paddingTop": "10px", "marginTop": "8px"})
    ], style={"color":t["text"], "background": t["panel_bg"], "border": f"1px solid {t['border']}", "padding": "16px", "borderRadius": "8px", "boxShadow": "0 2px 8px rgba(0,0,0,0.03)"})

    with _cache_lock:
        _callback_cache["update_agm"] = {"key": cache_key, "value": (sig_text, sig_style, last15_div, status_div)}

    return sig_text, sig_style, last15_div, status_div


@app.callback(
    Output("backtest-results-div", "children"),
    Input("backtest-run-btn", "n_clicks"),
    State("theme-store", "data"),
    prevent_initial_call=True,
)
def run_backtest_callback(n_clicks, theme):
    t = _get_theme(theme)
    crashes = load_crash_sequence_for_backtest()
    if len(crashes) < 100:
        return html.Div(
            f"Not enough historical data to sweep backtest yet "
            f"({len(crashes)} rounds in current session — need at least 100).",
            style={"color": t["subtext"], "textAlign": "center", "fontWeight": "500", "padding": "12px"}
        )

    results = run_backtest_sweep(crashes)
    if not results:
        return html.Div("Backtest failed to run.", style={"color": t["subtext"], "textAlign": "center"})

    save_backtest_results(results)
    top = results[:15]

    cell = {"padding": "8px 12px", "border": f"1px solid {t['border']}",
            "color": t["text"], "textAlign": "center"}
    header = {**cell, "background": t["bg"], "fontWeight": "bold"}

    cols = ["base_T", "base_M", "cooldown_factor", "bets", "win_rate",
            "net_profit", "max_drawdown", "ruined", "risk_adjusted_score"]
    header_row = html.Tr([html.Th(c.replace("_", " ").title(), style=header) for c in cols])
    rows = []
    for i, r in enumerate(top):
        row_style = {**cell}
        if i == 0:
            row_style["backgroundColor"] = t["accent"]
            row_style["color"] = "#ffffff"
            row_style["fontWeight"] = "bold"
        rows.append(html.Tr([html.Td(r[c], style=row_style) for c in cols]))

    table = html.Div(
        html.Table([header_row] + rows,
                   style={"borderCollapse": "collapse", "fontSize": "13px",
                          "margin": "auto", "background": t["panel_bg"], "borderRadius": "6px"}),
        style={"overflowX": "auto", "maxWidth": "100%", "borderRadius": "6px"}
    )

    return html.Div([
        html.Div(
            f"Successfully swept {len(results)} parameters across {len(crashes)} rounds. "
            f"Top row highlighted represents the optimal risk-adjusted parameter combination. "
            f"Full results export saved to backtest_results.csv.",
            style={"color": t["subtext"], "fontSize": "13px", "marginBottom": "12px",
                   "textAlign": "center", "fontWeight": "500"}
        ),
        table,
    ])


@app.callback(Output("csv-save-sentinel", "children"), Input("interval-heavy", "n_intervals"))
def save_csv(n):
    if not _CSV_INFLIGHT_LOCK.acquire(blocking=False):
        return dash.no_update
    try:
        cur_ver = _feed_engine.get_version()
        if n and n > 0 and _state.get("_last_csv_feed_ver") == cur_ver:
            return dash.no_update
        _state["_last_csv_feed_ver"] = cur_ver
        df = refresh_data()
        if df.empty:
            return ""

        cur_gen = _feed_engine.get_generation()
        if _state.get("_csv_gen", 1) != cur_gen:
            _state["_csv_gen"] = cur_gen
            _state["_last_csv_round_idx"] = 0
            _state["_csv_processed_len"] = 0

        ridx_col = df["round_idx"] if "round_idx" in df.columns else pd.Series(np.arange(1, len(df) + 1), index=df.index)
        last_csv_ridx = int(_state.get("_last_csv_round_idx", 0) or 0)
        new_df_slice = df[ridx_col > last_csv_ridx]

        # On initial cold-start catch-up, sync cursor to tail (write only latest live rows)
        # so startup never replays 4,000+ historical CSV writes on tick 1.
        if last_csv_ridx == 0 and len(new_df_slice) > 25:
            new_df_slice = new_df_slice.tail(5)

        if not new_df_slice.empty:
            new_records = []
            max_ridx = last_csv_ridx
            for _, row in new_df_slice.iterrows():
                r_idx = int(row["round_idx"]) if "round_idx" in row else (max_ridx + 1)
                max_ridx = max(max_ridx, r_idx)
                new_records.append({
                    "round_idx": r_idx,
                    "timestamp": row["timestamp"],
                    "crash": row["crash"],
                    "total_bets": row["total_bets"],
                    "players": row["players"],
                    "session_id": row["session_id"],
                })
            try:
                append_per_round_csv(new_records, df)
                all_streaks = {}
                for t in THRESHOLDS:
                    _, zero_s, one_s = compute_streaks_for_threshold(df, t)
                    cz, co = get_current_streak_fast(df, t)
                    all_streaks[t] = {
                        "stats_zero": compute_stats(zero_s),
                        "stats_one": compute_stats(one_s),
                        "current_zero": cz,
                        "current_one": co,
                    }
                append_aggregate_csv(df, all_streaks)
            except Exception as e:
                print(f"⚠️ CSV save error: {e}")
            _state["_last_csv_round_idx"] = max_ridx
            _state["_csv_processed_len"] = max_ridx
        return ""
    finally:
        _CSV_INFLIGHT_LOCK.release()


@app.callback(
    Output("download-script", "data"),
    Input("download-btn", "n_clicks"),
    prevent_initial_call=True,
)
def download_script_callback(n_clicks):
    try:
        with open(__file__, "r", encoding="utf-8") as f:
            content = f.read()
        fname = os.path.basename(__file__)
    except Exception:
        fname = "chartpro995.py"
        with open(fname, "r", encoding="utf-8") as f:
            content = f.read()
    return dict(content=content, filename=fname)


@app.callback(
    [Output("nro-metric-predicted-disparity", "children"),
     Output("nro-metric-predicted-disparity", "style"),
     Output("nro-metric-adjustments", "children"),
     Output("nro-metric-adjustments", "style"),
     Output("nro-metric-mae", "children"),
     Output("nro-metric-mae", "style"),
     Output("nro-metric-bounds", "children"),
     Output("nro-metric-bounds", "style"),
     Output("nro-transitions-graph", "figure"),
     Output("nro-mae-graph", "figure"),
     Output("hr-nro", "style")],
    [Input("interval-heavy", "n_intervals"),
     Input("theme-store", "data"),
     Input("dashboard-view-select", "value")]
)
def update_nro_dashboard(n, theme, view_mode="all"):
    if not _view_allows(view_mode, ("all", "agm_nro")):
        return (dash.no_update,) * 11
    if not _NRO_INFLIGHT_LOCK.acquire(blocking=False):
        return (dash.no_update,) * 11
    try:
        return _update_nro_dashboard_impl(n, theme)
    finally:
        _NRO_INFLIGHT_LOCK.release()


def _update_nro_dashboard_impl(n, theme):
    t = _get_theme(theme)
    hr_style = {"borderColor": t["border"], "margin": "24px 0"}
    
    # Defaults
    card_style = theme_card_style(t)
    
    no_nro_res = (
        [html.H5("Regime Disparity", style={"fontSize": "12px", "color": t["subtext"], "margin": "0"}), html.Div("N/A", style={"fontSize": "24px", "fontWeight": "800"})],
        card_style,
        [html.H5("Target Adjustments", style={"fontSize": "12px", "color": t["subtext"], "margin": "0"}), html.Div("N/A", style={"fontSize": "24px", "fontWeight": "800"})],
        card_style,
        [html.H5("Network MAE", style={"fontSize": "12px", "color": t["subtext"], "margin": "0"}), html.Div("N/A", style={"fontSize": "24px", "fontWeight": "800"})],
        card_style,
        [html.H5("Movement Bounds", style={"fontSize": "12px", "color": t["subtext"], "margin": "0"}), html.Div("N/A", style={"fontSize": "24px", "fontWeight": "800"})],
        card_style,
        go.Figure(),
        go.Figure(),
        hr_style
    )

    with _engine_lock:
        if not hasattr(_engine, "neural_optimizer") or _engine.neural_optimizer is None:
            return no_nro_res

        nro = _engine.neural_optimizer
        is_active = getattr(_engine, "nro_dynamic_t_m", True)
        nro_cache_key = (
            _state.get("_last_agm_round_idx", 0),
            len(nro.mae_history),
            len(nro.disparity_history),
            bool(is_active),
            theme,
        )
        with _cache_lock:
            if "update_nro_dashboard" in _callback_cache and _callback_cache["update_nro_dashboard"].get("key") == nro_cache_key:
                if n and n > 0:
                    return (dash.no_update,) * 11
                return _callback_cache["update_nro_dashboard"]["value"]
        try:
            t_adj, m_adj, predicted_disparity = nro.get_optimal_adjustment(_engine)
        except Exception:
            t_adj, m_adj, predicted_disparity = 0, 0, 0.0
        mae_hist_copy = list(nro.mae_history)
        history = list(nro.disparity_history)
        t_min, t_max = nro.t_min, nro.t_max
        m_min, m_max = nro.m_min, nro.m_max

        try:
            skill_diag = nro.get_skill_diagnostics() if hasattr(nro, "get_skill_diagnostics") else {}
        except Exception:
            skill_diag = {}
    disp_color = t["flat"]
    if predicted_disparity > 0.4:
        disp_color = t["down"] # Cold risk (more cold rounds remaining vs IID)
    elif predicted_disparity < -0.4:
        disp_color = t["up"] # Hot advantage (fewer cold rounds remaining vs IID)

    skill_verdict = skill_diag.get("verdict", "UNVERIFIED")
    mse_lift_val = skill_diag.get("mse_lift_pct")
    lift_str = f"{mse_lift_val * 100:+.1f}% MSE vs IID" if isinstance(mse_lift_val, (int, float)) else "warming up"
    disp_children = [
        html.H5("Remaining Cold Residual", style={"fontSize": "12px", "color": t["subtext"], "margin": "0"}),
        html.Div(f"{predicted_disparity:+.3f}", style={"fontSize": "24px", "fontWeight": "800", "color": disp_color}),
        html.Span(f"Rounds remaining vs IID ({lift_str})", style={"fontSize": "10px", "opacity": "0.7"})
    ]

    # 2. Recommended Adjustments
    active_status_str = " (Active)" if is_active else " (Inactive)"
    t_adj_str = f"T: {t_adj:+.0f}" if t_adj != 0 else "T: Flat"
    m_adj_str = f"M: {m_adj:+.0f}" if m_adj != 0 else "M: Flat"
    adj_color = t["accent"] if (is_active and (t_adj != 0 or m_adj != 0)) else t["flat"]
    adj_children = [
        html.H5("Dynamic Adjustments" + active_status_str, style={"fontSize": "12px", "color": t["subtext"], "margin": "0"}),
        html.Div(f"{t_adj_str} | {m_adj_str}", style={"fontSize": "20px", "fontWeight": "800", "color": adj_color}),
        html.Span(f"Skill gate: {skill_verdict}" if is_active else "NRO de-activated (Fixed T/M)", style={"fontSize": "10px", "opacity": "0.7"})
    ]

    # 3. Network MAE
    mae_val = 0.0
    if mae_hist_copy:
        mae_val = sum(mae_hist_copy) / len(mae_hist_copy)
    base_mae_val = skill_diag.get("baseline_mae")
    mae_sub = (
        f"OOS vs IID null {base_mae_val:.3f} ({len(mae_hist_copy)} rounds)"
        if isinstance(base_mae_val, (int, float))
        else f"Over {len(mae_hist_copy)} historical rounds"
    )
    mae_children = [
        html.H5("Network MAE (Residual Cold)", style={"fontSize": "12px", "color": t["subtext"], "margin": "0"}),
        html.Div(f"{mae_val:.4f}", style={"fontSize": "24px", "fontWeight": "800", "color": t["up"] if (isinstance(base_mae_val, (int, float)) and mae_val < base_mae_val) else t["text"]}),
        html.Span(mae_sub, style={"fontSize": "10px", "opacity": "0.7"})
    ]

    # 4. Movement Bounds
    bounds_children = [
        html.H5("NRO Movement Bounds", style={"fontSize": "12px", "color": t["subtext"], "margin": "0"}),
        html.Div(f"T: [{t_min}, {t_max}]", style={"fontSize": "16px", "fontWeight": "800", "color": t["text"]}),
        html.Div(f"M: [{m_min}, {m_max}]", style={"fontSize": "14px", "fontWeight": "600", "color": t["subtext"]}),
    ]

    # 5. Transitions Graph
    fig_transitions = go.Figure()
    if history:
        rounds = [h["round_no"] for h in history]
        predicted = [h["predicted"] for h in history]
        actual = [h["actual"] for h in history]
        
        fig_transitions.add_trace(go.Scatter(
            x=rounds, y=actual, mode="markers", name="Actual Residual Cold",
            marker=dict(color=t["flat"], size=6, opacity=0.6)
        ))
        fig_transitions.add_trace(go.Scatter(
            x=rounds, y=predicted, mode="lines+markers", name="Predicted Residual",
            line=dict(color=t["accent"], width=2),
            marker=dict(size=4)
        ))
    else:
        fig_transitions.add_annotation(text="Neural network warming up...", showarrow=False, font=dict(color=t["subtext"]))
        
    fig_transitions.update_layout(
        title=dict(text="🔄 Remaining Cold Rounds Residual (Predicted vs Actual)", font=dict(size=13, color=t["text"])),
        xaxis=dict(title=dict(text="Round Number", font=dict(color=t["text"])), gridcolor=t["grid"], tickfont=dict(color=t["subtext"])),
        yaxis=dict(title=dict(text="Remaining Cold vs IID", font=dict(color=t["text"])), gridcolor=t["grid"], tickfont=dict(color=t["subtext"])),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        margin=dict(l=40, r=20, t=40, b=30), height=300,
        legend=dict(font=dict(color=t["text"], size=10), bgcolor="rgba(0,0,0,0)"),
        template=t["template"]
    )

    # 6. MAE Convergence Graph
    fig_mae = go.Figure()
    if history:
        rounds = [h["round_no"] for h in history]
        abs_errors = [abs(h["predicted"] - h["actual"]) for h in history]
        rolling_mae = []
        for idx in range(len(abs_errors)):
            window = abs_errors[max(0, idx-29):idx+1]
            rolling_mae.append(sum(window)/len(window))
            
        fig_mae.add_trace(go.Scatter(
            x=rounds, y=abs_errors, mode="markers", name="Absolute Error",
            marker=dict(color=t["down"], size=4, opacity=0.3)
        ))
        fig_mae.add_trace(go.Scatter(
            x=rounds, y=rolling_mae, mode="lines", name="30-Round MAE Trend",
            line=dict(color=t["up"], width=2)
        ))
    else:
        fig_mae.add_annotation(text="Awaiting training patterns...", showarrow=False, font=dict(color=t["subtext"]))
        
    fig_mae.update_layout(
        title=dict(text="📉 Neural Mean Absolute Error (MAE) Convergence", font=dict(size=13, color=t["text"])),
        xaxis=dict(title=dict(text="Round Number", font=dict(color=t["text"])), gridcolor=t["grid"], tickfont=dict(color=t["subtext"])),
        yaxis=dict(title=dict(text="Absolute Error", font=dict(color=t["text"])), gridcolor=t["grid"], tickfont=dict(color=t["subtext"])),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        margin=dict(l=40, r=20, t=40, b=30), height=300,
        legend=dict(font=dict(color=t["text"], size=10), bgcolor="rgba(0,0,0,0)"),
        template=t["template"]
    )

    nro_result = (
        disp_children, card_style,
        adj_children, card_style,
        mae_children, card_style,
        bounds_children, card_style,
        fig_transitions,
        fig_mae,
        hr_style
    )
    with _cache_lock:
        _callback_cache["update_nro_dashboard"] = {"key": nro_cache_key, "value": nro_result}
    return nro_result


# =============================================================================
# Multiplier Distribution Bins & Statistical Gaps Analysis Logic
# =============================================================================
def get_multiplier_bins(preset, custom_str):
    if preset == "standard":
        return [
            (1.0, 1.2, "1.00 - 1.19x"),
            (1.2, 1.5, "1.20 - 1.49x"),
            (1.5, 2.0, "1.50 - 1.99x"),
            (2.0, 3.0, "2.00 - 2.99x"),
            (3.0, 5.0, "3.00 - 4.99x"),
            (5.0, 10.0, "5.00 - 9.99x"),
            (10.0, 20.0, "10.00 - 19.99x"),
            (20.0, 50.0, "20.00 - 49.99x"),
            (50.0, 100.0, "50.00 - 99.99x"),
            (100.0, float("inf"), "100.00x+"),
        ]
    elif preset == "decile":
        return [
            (1.0, 2.0, "1.0 - 1.9x"),
            (2.0, 3.0, "2.0 - 2.9x"),
            (3.0, 4.0, "3.0 - 3.9x"),
            (4.0, 5.0, "4.0 - 4.9x"),
            (5.0, 6.0, "5.0 - 5.9x"),
            (6.0, 7.0, "6.0 - 6.9x"),
            (7.0, 8.0, "7.0 - 7.9x"),
            (8.0, 9.0, "8.0 - 8.9x"),
            (9.0, 10.0, "9.0 - 9.9x"),
            (10.0, float("inf"), "10.0x+"),
        ]
    elif preset == "fibonacci":
        return [
            (1.0, 2.0, "1.0 - 1.9x"),
            (2.0, 3.0, "2.0 - 2.9x"),
            (3.0, 5.0, "3.0 - 4.9x"),
            (5.0, 8.0, "5.0 - 7.9x"),
            (8.0, 13.0, "8.0 - 12.9x"),
            (13.0, 21.0, "13.0 - 20.9x"),
            (21.0, 34.0, "21.0 - 33.9x"),
            (34.0, 55.0, "34.0 - 54.9x"),
            (55.0, 89.0, "55.0 - 88.9x"),
            (89.0, float("inf"), "89.0x+"),
        ]
    elif preset == "custom":
        try:
            vals = sorted([float(x.strip()) for x in custom_str.split(",") if x.strip()])
            if not vals:
                raise ValueError()
            if vals[0] > 1.0:
                vals.insert(0, 1.0)
            bins = []
            for i in range(len(vals) - 1):
                bins.append((vals[i], vals[i+1], f"{vals[i]:.2f} - {vals[i+1]:.2f}x"))
            bins.append((vals[-1], float("inf"), f"{vals[-1]:.2f}x+"))
            return bins
        except Exception:
            return [
                (1.0, 2.0, "1.00 - 1.99x"),
                (2.0, 5.0, "2.00 - 4.99x"),
                (5.0, 10.0, "5.00 - 9.99x"),
                (10.0, float("inf"), "10.00x+"),
            ]
    return []


def compute_dist_class_gap_stats(df_scoped, bins):
    if df_scoped.empty:
        return {}
    df_ts = df_scoped.sort_values("timestamp")
    crashes = df_ts["crash"].values
    
    result = {}
    for idx, (L, R, label) in enumerate(bins):
        mask = (crashes >= L) & (crashes < R)
        match_indices = np.where(mask)[0]
        
        freq = len(match_indices)
        pct = (freq / len(df_ts) * 100.0) if len(df_ts) > 0 else 0.0
        
        if freq >= 2:
            gaps = np.diff(match_indices)
            gaps = gaps[gaps > 0]
        else:
            gaps = np.array([])
            
        if len(gaps) > 0:
            avg_gap = float(np.mean(gaps))
            max_gap = int(np.max(gaps))
            min_gap = int(np.min(gaps))
            median_gap = float(np.median(gaps))
            mode_val = Counter(gaps.tolist()).most_common(1)[0][0]
        else:
            avg_gap = None
            max_gap = None
            min_gap = None
            median_gap = None
            mode_val = None
            
        p_L = 1.0 if L < 1.01 else (0.97 / L)
        p_R = 0.0 if np.isinf(R) or R is None else (0.97 / R)
        p_theory = max(0.0001, p_L - p_R)
        expected_gap_theory = 1.0 / p_theory
        
        if freq > 0:
            last_match_idx = match_indices[-1]
            live_gap = len(df_ts) - 1 - last_match_idx
        else:
            live_gap = len(df_ts)
            
        ratio = live_gap / expected_gap_theory if expected_gap_theory > 0 else 0.0
        
        result[idx] = {
            "label": label,
            "freq": freq,
            "pct": pct,
            "avg": avg_gap,
            "max": max_gap,
            "min": min_gap,
            "median": median_gap,
            "mode": mode_val,
            "theory_egap": expected_gap_theory,
            "live_gap": live_gap,
            "ratio": ratio
        }
    return result


@app.callback(
    Output("dist-custom-bins-container", "style"),
    Input("dist-bin-preset", "value")
)
def toggle_custom_bins_input(preset):
    if preset == "custom":
        return {"marginRight": "16px", "marginBottom": "12px", "display": "block"}
    else:
        return {"marginRight": "16px", "marginBottom": "12px", "display": "none"}


@app.callback(
    [Output("dist-bar-chart", "figure"),
     Output("dist-gap-table-container", "children"),
     Output("dist-summary-cards", "children")],
    [Input("interval-heavy", "n_intervals"),
     Input("dist-bin-preset", "value"),
     Input("dist-custom-bins", "value"),
     Input("dist-scope", "value"),
     Input("dist-scale-type", "value"),
     Input("theme-store", "data"),
     Input("dashboard-view-select", "value")]
)
def update_multiplier_distribution(n, preset, custom_bins_str, scope, scale_type, theme, view_mode="all"):
    if not _view_allows(view_mode, ("all", "dist")):
        return dash.no_update, dash.no_update, dash.no_update
    if not _DIST_INFLIGHT_LOCK.acquire(blocking=False):
        return dash.no_update, dash.no_update, dash.no_update
    try:
        return _update_multiplier_distribution_impl(n, preset, custom_bins_str, scope, scale_type, theme)
    finally:
        _DIST_INFLIGHT_LOCK.release()


def _update_multiplier_distribution_impl(n, preset, custom_bins_str, scope, scale_type, theme):
    t = _get_theme(theme)
    df = refresh_data()
    dist_cache_key = (_feed_engine.get_version(), len(df), preset, custom_bins_str, scope, scale_type, theme)
    with _cache_lock:
        if "update_multiplier_distribution" in _callback_cache and _callback_cache["update_multiplier_distribution"].get("key") == dist_cache_key:
            if n and n > 0:
                return dash.no_update, dash.no_update, dash.no_update
            return _callback_cache["update_multiplier_distribution"]["value"]
    
    if df.empty:
        fig = go.Figure()
        fig.add_annotation(text="Awaiting session data...", showarrow=False, font=dict(color=t["subtext"]))
        fig.update_layout(
            paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
            template=t["template"], font=dict(color=t["text"])
        )
        table_div = html.Div("Awaiting session data...", style={"color": t["subtext"], "textAlign": "center", "padding": "20px"})
        cards_div = html.Div()
        return fig, table_div, cards_div
        
    try:
        if scope != "all" and scope is not None:
            scope_val = int(scope)
            df_scoped = df.tail(scope_val).copy()
        else:
            df_scoped = df.copy()
    except Exception:
        df_scoped = df.copy()
        
    bins = get_multiplier_bins(preset, custom_bins_str)
    stats_data = compute_dist_class_gap_stats(df_scoped, bins)
    
    total_rounds = len(df_scoped)
    max_multiplier = df_scoped["crash"].max() if not df_scoped.empty else 0.0
    median_multiplier = df_scoped["crash"].median() if not df_scoped.empty else 0.0
    
    under_1_2 = (df_scoped["crash"] < 1.2).mean() * 100.0 if total_rounds > 0 else 0.0
    above_2 = (df_scoped["crash"] >= 2.0).mean() * 100.0 if total_rounds > 0 else 0.0
    above_10 = (df_scoped["crash"] >= 10.0).mean() * 100.0 if total_rounds > 0 else 0.0
    
    def make_card(title, value, subtitle, border_color=None):
        card_style = {
            "background": t["panel_bg"],
            "border": f"1px solid {border_color if border_color else t['border']}",
            "borderRadius": "8px",
            "padding": "12px 16px",
            "minWidth": "160px",
            "flex": "1",
            "textAlign": "center",
            "boxShadow": "0 2px 4px rgba(0,0,0,0.05)"
        }
        return html.Div([
            html.Div(title, style={"fontSize": "10px", "color": t["subtext"], "textTransform": "uppercase", "fontWeight": "bold", "letterSpacing": "0.5px"}),
            html.Div(value, style={"fontSize": "20px", "fontWeight": "800", "color": t["text"], "margin": "4px 0"}),
            html.Div(subtitle, style={"fontSize": "11px", "color": t["flat"]})
        ], style=card_style)
        
    cards = [
        make_card("Total Analyzed", f"{total_rounds}", "Rounds in scope"),
        make_card("Median Crash", f"{median_multiplier:.2f}x", "50% percentile point"),
        make_card("Peak Payout", f"{max_multiplier:.2f}x", "Max crash value"),
        make_card("Instant Loss (<1.2x)", f"{under_1_2:.1f}%", "Lobby drain rate", border_color="#ef4444" if under_1_2 > 33 else None),
        make_card("Double+ (≥2.0x)", f"{above_2:.1f}%", "Win-rate potential", border_color="#10b981" if above_2 > 45 else None),
        make_card("Big Wins (≥10.0x)", f"{above_10:.1f}%", "Streak target rate", border_color="#f59e0b" if above_10 > 8 else None)
    ]
    cards_div = html.Div(cards, style={"display": "flex", "flexWrap": "wrap", "gap": "10px", "width": "100%", "justifyContent": "center"})
    
    bin_labels = [v["label"] for v in stats_data.values()]
    bin_counts = [v["freq"] for v in stats_data.values()]
    bin_pcts = [v["pct"] for v in stats_data.values()]
    
    colors = []
    for (L, R, _) in bins:
        if L < 1.5:
            colors.append(t["down"])
        elif L < 10.0:
            colors.append(t["accent"])
        else:
            colors.append(t["up"])
            
    fig = go.Figure()
    fig.add_trace(go.Bar(
        x=bin_labels,
        y=bin_counts,
        text=[f"{pct:.1f}%" for pct in bin_pcts],
        textposition="auto",
        marker_color=colors,
        marker_line_color=t["border"],
        marker_line_width=1,
        hovertemplate="Class: %{x}<br>Count: %{y}<br>Percentage: %{text}<extra></extra>"
    ))
    
    fig.update_layout(
        template=t["template"],
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        margin=dict(l=40, r=20, t=10, b=40),
        height=320,
        font=dict(color=t["text"], size=11),
        xaxis=dict(
            gridcolor=t["grid"], 
            tickfont=dict(color=t["subtext"]),
            title=dict(text="Multiplier Classes", font=dict(color=t["text"], size=12))
        ),
        yaxis=dict(
            gridcolor=t["grid"], 
            tickfont=dict(color=t["subtext"]),
            type="log" if scale_type == "log" else "linear",
            title=dict(text="Frequency (Log)" if scale_type == "log" else "Frequency (Count)", font=dict(color=t["text"], size=12))
        ),
    )
    
    c_base = {"padding": "6px 10px", "border": f"1px solid {t['border']}",
               "color": t["text"], "textAlign": "center", "minWidth": "42px",
               "whiteSpace": "nowrap", "fontVariantNumeric": "tabular-nums"}
    hdr   = {**c_base, "background": t["bg"] if t.get("bg") else "#f0f0f0", "fontWeight": "bold"}
    lbl   = {**hdr, "textAlign": "left", "position": "sticky", "left": "0", "minWidth": "165px", "zIndex": "1"}
    val   = c_base
    val_h = {**c_base, "fontWeight": "bold", "color": t["accent"]}
    na_cell = {**c_base, "color": t["subtext"]}
    
    col_headers = [html.Th(v["label"], style=hdr) for v in stats_data.values()]
    
    freq_row = html.Tr(
        [html.Td("Frequency (Count)", style={**lbl, "background": t["panel_bg"]})] +
        [html.Td(f"{v['freq']} ({v['pct']:.1f}%)", style=val_h) for v in stats_data.values()]
    )
    
    def format_val(v, decimals=1):
        if v is None or np.isnan(v):
            return html.Td("—", style=na_cell)
        return html.Td(f"{v:.{decimals}f}" if isinstance(v, float) else str(v), style=val)
        
    avg_row = html.Tr(
        [html.Td("Avg rounds between", style={**lbl, "background": t["panel_bg"]})] +
        [format_val(v["avg"], 1) for v in stats_data.values()]
    )
    max_row = html.Tr(
        [html.Td("Max rounds between", style={**lbl, "background": t["panel_bg"]})] +
        [format_val(v["max"], 0) for v in stats_data.values()]
    )
    min_row = html.Tr(
        [html.Td("Min rounds between", style={**lbl, "background": t["panel_bg"]})] +
        [format_val(v["min"], 0) for v in stats_data.values()]
    )
    mode_row = html.Tr(
        [html.Td("Mode rounds between", style={**lbl, "background": t["panel_bg"]})] +
        [format_val(v["mode"], 0) for v in stats_data.values()]
    )
    median_row = html.Tr(
        [html.Td("Median rounds between", style={**lbl, "background": t["panel_bg"]})] +
        [format_val(v["median"], 1) for v in stats_data.values()]
    )
    
    def format_theory_val(egap):
        if egap == float("inf") or np.isinf(egap) or np.isnan(egap):
            return html.Td("—", style=na_cell)
        if egap > 100000:
            return html.Td(f"{egap:.1e}", style={**val, "fontStyle": "italic", "color": t["flat"]})
        return html.Td(f"{egap:.1f}", style={**val, "fontStyle": "italic", "color": t["flat"]})
        
    exp_row = html.Tr(
        [html.Td("Theoretical E[gap]", style={**lbl, "background": t["panel_bg"], "fontStyle": "italic"})] +
        [format_theory_val(v["theory_egap"]) for v in stats_data.values()]
    )
    
    live_streak_row = html.Tr(
        [html.Td("Live gap (current streak)", style={**lbl, "background": t["panel_bg"]})] +
        [html.Td(str(v["live_gap"]), style={**val, "fontWeight": "bold", "color": t["accent"]}) for v in stats_data.values()]
    )
    
    ratio_cells = []
    for v in stats_data.values():
        ratio = v["ratio"]
        egap = v["theory_egap"]
        if egap == float("inf") or np.isinf(egap) or np.isnan(egap):
            ratio_cells.append(html.Td("—", style=na_cell))
        else:
            style_cell = {**val}
            display_text = f"{ratio:.2f}x"
            if ratio >= 3.0:
                style_cell = {**val, "fontWeight": "bold", "color": "#ef4444", "background": "rgba(239, 68, 68, 0.15)", "borderRadius": "4px"}
                display_text = f"⚠️ {ratio:.2f}x"
            elif ratio >= 1.5:
                style_cell = {**val, "fontWeight": "bold", "color": "#f59e0b", "background": "rgba(245, 158, 11, 0.10)"}
                display_text = f"🟡 {ratio:.2f}x"
            elif ratio <= 0.5:
                style_cell = {**val, "color": "#10b981", "background": "rgba(16, 185, 129, 0.05)"}
            ratio_cells.append(html.Td(display_text, style=style_cell))
            
    ratio_row = html.Tr(
        [html.Td("Live/Expected Ratio", style={**lbl, "background": t["panel_bg"], "fontWeight": "600"})] +
        ratio_cells
    )
    
    table_element = html.Div(
        html.Table(
            [html.Tr([html.Th("Class (multiplier bin)", style=lbl)] + col_headers),
             freq_row, avg_row, max_row, min_row, mode_row, median_row, exp_row, live_streak_row, ratio_row],
            style={"borderCollapse": "collapse", "fontSize": "11px", "margin": "0", "background": t["panel_bg"], "tableLayout": "auto", "width": "100%"},
        ),
        style={"overflowX": "auto", "maxWidth": "100%", "marginTop": "8px", "borderRadius": "6px"}
    )
    
    dist_result = (fig, table_element, cards_div)
    with _cache_lock:
        _callback_cache["update_multiplier_distribution"] = {"key": dist_cache_key, "value": dist_result}
    return dist_result


# =============================================================================
# Run application
# =============================================================================


# =============================================================================
# Tail-renewal / harmonic LOCK-ON alert (F-35 style) — light callback only
# =============================================================================
@app.callback(
    Output("tail-lock-overlay", "style"),
    Output("tail-lock-banner", "children"),
    Output("tail-lock-detail", "children"),
    Output("tail-lock-store", "data"),
    Input("interval", "n_intervals"),
    State("tail-lock-store", "data"),
    prevent_initial_call=False,
)
def update_tail_lock_overlay(n, prev):
    prev = prev or {"active": False, "seq": 0}
    data = read_tail_lock_alert()
    active = bool(data.get("active")) and not bool(data.get("stale"))
    target = float(data.get("target") or 0.0)
    z_max = float(data.get("z_max") or 0.0)
    theta = data.get("theta")
    gap = data.get("gap")
    shadow = bool(data.get("shadow", True))
    reason = str(data.get("reason") or "")
    tl_key = (active, round(target, 3), round(z_max, 3), theta, gap, shadow, reason[:120])
    with _cache_lock:
        if "update_tail_lock_overlay" in _callback_cache and _callback_cache["update_tail_lock_overlay"].get("key") == tl_key and n and n > 0:
            return dash.no_update, dash.no_update, dash.no_update, dash.no_update
    mode = "SHADOW" if shadow else "LIVE"
    banner = f"⚠ TAIL LOCK — RENEWAL {mode}  |  TARGET {target:.2f}x"
    detail = f"z_max={z_max:.2f}  θ≥{theta}  gap={gap}  |  {reason[:120]}"
    base_style = {
        "position": "fixed", "inset": "0", "zIndex": 99999,
        "pointerEvents": "none",
        "background": "radial-gradient(circle at center, rgba(255,0,0,0.14), transparent 70%)",
        "border": "3px solid #ff1a1a",
        "boxShadow": "inset 0 0 40px rgba(255,0,40,0.5)",
        "animation": "f35lockpulse 0.35s ease-in-out infinite alternate",
    }
    if active:
        style = {**base_style, "display": "block"}
        seq = int(prev.get("seq", 0) or 0) + (0 if prev.get("active") else 1)
        store = {"active": True, "seq": seq, "target": target, "z_max": z_max}
    else:
        style = {**base_style, "display": "none"}
        store = {"active": False, "seq": int(prev.get("seq", 0) or 0), "target": target}
    with _cache_lock:
        _callback_cache["update_tail_lock_overlay"] = {"key": tl_key, "value": None}
    return style, banner, detail, store


app.clientside_callback(
    """
    function(store) {
        if (!store || !store.active) { return window.dash_clientside.no_update; }
        try {
            var AC = window.AudioContext || window.webkitAudioContext;
            if (!AC) { return window.dash_clientside.no_update; }
            if (!window.__f35LockAudioCtx) { window.__f35LockAudioCtx = new AC(); }
            var ctx = window.__f35LockAudioCtx;
            if (ctx.state === 'suspended') { ctx.resume(); }
            var now = ctx.currentTime;
            // F-35-style lock: rising chirp + pulse train
            function tone(f0, f1, t0, dur, type, gain) {
                var o = ctx.createOscillator();
                var g = ctx.createGain();
                o.type = type || 'square';
                o.frequency.setValueAtTime(f0, t0);
                o.frequency.exponentialRampToValueAtTime(Math.max(f1, 30), t0 + dur);
                g.gain.setValueAtTime(0.0001, t0);
                g.gain.exponentialRampToValueAtTime(gain || 0.15, t0 + 0.02);
                g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
                o.connect(g); g.connect(ctx.destination);
                o.start(t0); o.stop(t0 + dur + 0.02);
            }
            // missile lock sequence
            tone(600, 1400, now, 0.12, 'sawtooth', 0.12);
            tone(900, 1800, now + 0.14, 0.10, 'square', 0.10);
            for (var i = 0; i < 6; i++) {
                tone(1200 + i * 40, 1200 + i * 40, now + 0.28 + i * 0.07, 0.05, 'square', 0.08);
            }
            tone(1500, 2200, now + 0.75, 0.18, 'sawtooth', 0.14);
        } catch (e) {}
        return window.dash_clientside.no_update;
    }
    """,
    Output("tail-lock-audio", "title"),  # dummy sink
    Input("tail-lock-store", "data"),
    prevent_initial_call=True,
)



# --- P2 Hunter live banner (manual copy from signal_state.json) ---
@app.callback(
    Output("hunter-signal-banner", "style"),
    Output("hunter-banner-line1", "children"),
    Output("hunter-banner-line2", "children"),
    Input("interval", "n_intervals"),
    prevent_initial_call=False,
)
def _update_hunter_banner(n):
    base_style = {
        "display": "none", "position": "fixed", "bottom": "18px", "right": "18px", "zIndex": 99998,
        "minWidth": "280px", "maxWidth": "380px", "padding": "14px 16px",
        "background": "rgba(10,18,32,0.94)", "border": "2px solid #ff2d55", "borderRadius": "10px",
        "color": "#e8f4f2", "fontFamily": "Consolas, monospace", "fontSize": "13px",
        "boxShadow": "0 0 20px rgba(255,45,85,0.35)",
    }
    try:
        path = os.path.join(os.getcwd(), "signal_state.json")
        try:
            from runtime_paths import status_path as _rp_status_path
            path = str(_rp_status_path("signal_state.json", env_names=("F35_SIGNAL_FILE", "F35_SIGNAL_PATH")))
        except Exception:
            pass
        if not os.path.isfile(path):
            h_missing_key = ("missing",)
            with _cache_lock:
                if "hunter_banner" in _callback_cache and _callback_cache["hunter_banner"].get("key") == h_missing_key and n and n > 0:
                    return dash.no_update, dash.no_update, dash.no_update
                _callback_cache["hunter_banner"] = {"key": h_missing_key}
            return base_style, "—", "no signal_state.json"
        st_sig = os.stat(path)
        sig_age_s = max(0.0, time.time() - st_sig.st_mtime)
        sig_is_stale = sig_age_s > 20.0
        h_sig_key = (int(st_sig.st_mtime_ns), int(st_sig.st_size), bool(sig_is_stale))
        with _cache_lock:
            if "hunter_banner" in _callback_cache and _callback_cache["hunter_banner"].get("key") == h_sig_key and n and n > 0:
                return dash.no_update, dash.no_update, dash.no_update
        with open(path, "r", encoding="utf-8") as f:
            import json as _json
            sig = _json.load(f)
        h = sig.get("hunter") if isinstance(sig.get("hunter"), dict) else {}
        if not h:
            with _cache_lock:
                _callback_cache["hunter_banner"] = {"key": h_sig_key}
            return base_style, "—", "hunter idle"
        act = str(h.get("action") or h.get("state") or "IDLE").upper()
        state = str(h.get("state") or act)
        tier = str(h.get("tier") or "A")
        stake = float(h.get("stake") or 0)
        target = float(h.get("target") or 0)
        score = float(h.get("score") or 0)
        shadow = bool(h.get("shadow", True))
        trans = str(h.get("transition") or "")
        clock = str(h.get("clock") or "")
        reason = str(h.get("arm_reason") or h.get("reason") or "")[:120]
        # Never show an active Hunter BET banner when the signal file is stale (>20s).
        if sig_is_stale:
            with _cache_lock:
                _callback_cache["hunter_banner"] = {"key": h_sig_key}
            return base_style, f"STALE ({sig_age_s:.0f}s) · ANALYTICAL PREVIEW", "Signal stale — alert suppressed"
        hot = act in ("ARMED", "BET", "HUNTER_BET", "SHADOW_BET") or state in ("ARMED", "BET_PENDING")
        style = dict(base_style)
        style["display"] = "block" if hot or act not in ("STANDBY", "WAIT", "IDLE", "") else "none"
        if tier == "B":
            style["border"] = "2px solid #ff2d55"
        else:
            style["border"] = "2px solid #00e5cc"
        mode = "SHADOW PREVIEW" if shadow else "ADVISORY"
        line1 = f"{mode} {tier} · {state}/{act} · {stake:.2f} → {target:.2f}x · score {score:.3f}"
        line2 = f"NOT A DIRECTIVE · trans={trans or '—'} · {clock or '—'} · {reason}"
        with _cache_lock:
            _callback_cache["hunter_banner"] = {"key": h_sig_key}
        if not hot and style["display"] == "none":
            return style, line1, line2
        style["display"] = "block"
        return style, line1, line2
    except Exception as e:
        return base_style, "hunter error", str(e)[:80]


if __name__ == "__main__":
    if "--smoke" in sys.argv:
        print("🔥 Running AGM smoke test (2000 synthetic rounds)...")
        result = run_smoke_test(2000)
        import json as _json
        print(_json.dumps(result, indent=2))
        print(f"   Bets log   : {os.path.abspath(BETS_LOG_PATH)}")
        print(f"   Preds log  : {os.path.abspath(PRED_LOG_PATH)}")
        sys.exit(0)

    if "--backtest" in sys.argv:
        print("🔬 Running offline backtest sweep against current JSONL history...")
        crashes = load_crash_sequence_for_backtest()
        print(f"   Loaded {len(crashes)} rounds from current session ({os.path.abspath(JSONL_PATH)})")
        if len(crashes) < 100:
            print("   ⚠️ Need at least 100 rounds for a meaningful sweep. Aborting.")
            sys.exit(1)
        results = run_backtest_sweep(crashes)
        save_backtest_results(results)
        print(f"   Swept {len(results)} (T, M, cooldown_factor) combinations")
        print(f"   Results written to: {os.path.abspath('backtest_results.csv')}")
        print("\n   Top 10 by risk-adjusted score (net_profit / max_drawdown):")
        print(f"   {'T':>3} {'M':>3} {'cf':>5} {'bets':>5} {'win%':>6} {'profit':>8} {'drawdn':>8} {'ruined':>7} {'score':>7}")
        for r in results[:10]:
            print(f"   {r['base_T']:>3} {r['base_M']:>3} {r['cooldown_factor']:>5} "
                  f"{r['bets']:>5} {r['win_rate']*100:>5.1f}% {r['net_profit']:>8.2f} "
                  f"{r['max_drawdown']:>8.2f} {str(r['ruined']):>7} {r['risk_adjusted_score']:>7.2f}")
        sys.exit(0)

    mode_label = "MANUAL" if MANUAL_MODE else "AUTO"
    print("📈 Streak Dashboard Pro + AGM Engine")
    print(f"   Mode           : {mode_label}")
    print(f"   Reading from   : {os.path.abspath(JSONL_PATH)}")
    if MANUAL_MODE:
        print(f"   Manual data    : {os.path.abspath(MANUAL_DATA_PATH)}")
    print(f"   Refresh rate   : {REFRESH_INTERVAL_MS} ms")
    print(f"   Bets log       : {os.path.abspath(BETS_LOG_PATH)}")
    print(f"   Preds log      : {os.path.abspath(PRED_LOG_PATH)}")
    print(f"   Per-round CSV  : {PER_ROUND_CSV_PATH}")
    print(f"   Aggregate CSV  : {AGG_CSV_PATH}")
    _port = int(os.environ.get("CHARTPRO_PORT", "8051"))
    print(f"   Serving       : http://{HOST}:{_port}")
    atexit.register(_feed_engine.stop)
    _feed_engine.start()
    if _NET_GUARDIAN is not None:
        atexit.register(_NET_GUARDIAN.stop)
        _NET_GUARDIAN.start()
    try:
        app.run(debug=False, host=HOST, port=_port, threaded=True, use_reloader=False)
    finally:
        if _NET_GUARDIAN is not None:
            _NET_GUARDIAN.stop()
        _feed_engine.stop()
