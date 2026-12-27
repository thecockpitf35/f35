#!/usr/bin/env python3
"""
adaptive_governor.py  (v3 — corrected signal set)
==================================================
Autonomous Adaptive Risk Governor for the Armageddon Supreme trading system.

Provides:
  - GapDetector: offline gap detection, active round rate
  - MetricEngine: tri-window topology, log-transform, multi-signal composite
  - ColdStreakGovernor (CSG): fires DEFENSIVE on cold-side risk
  - HotStreakGovernor (HSG): fires AGGRESSIVE on hot-side opportunity
  - PostureEnforcer: emits EffectiveParams per posture
  - SelfCalibrator: gap-aware self-learning across runs
  - AdaptiveGovernor: top-level orchestrator

Design corrections vs v2:
  - MA on raw crash -> MA on log(crash)      (fixes Pareto-tail noise)
  - RSI on raw deltas -> RSI on log deltas   (fixes outlier domination)
  - Single 500-round window -> tri-window    (100 / 500 / 5000)
  - 75/25 tail blend -> geometric tail_ratio = 1.0 at k>=13
  - GARCH / N-gram / Markov -> removed (mathematically inappropriate
    or redundant with the regime transition matrix)
  - Signal weights: z_p_meso (0.50), z_p_micro (0.20), z_log_ma (0.20),
    session_loss_accel (0.10)
  - Anchor size: 25 -> 100 rounds
  - Session loss acceleration sieve added
  - Diagnostic-only signals (ETI, player_count) logged, not gating
"""

import os
import json
import math
import re
import glob
import sqlite3
from datetime import datetime, timedelta
from collections import defaultdict, Counter, deque


# ============================================================================
# CONSTANTS
# ============================================================================
COLD_THRESHOLD = 2.0
HOT_THRESHOLDS = [2.0, 3.0, 5.0, 10.0, 20.0]

MICRO_WINDOW = 100
MESO_WINDOW = 500
MACRO_WINDOW = 5000

ROUNDS_PER_HOUR_ASSUMED = 180.0

# Fire / release thresholds (from gate calibration on 89,570 rounds)
CSG_FIRE_SIGMA = 2.5
CSG_RELEASE_SIGMA = 1.0
HSG_FIRE_SIGMA = 2.5
HSG_RELEASE_SIGMA = 1.0
HYSTERESIS_ROUNDS = 20

# Tail ratios. Geometric at the far tail; empirical at k=13 had only 5 observations.
# Geometric (1.0) is mathematically consistent with calibrated survival boundaries.
TAIL_RATIOS = {
    8:  1.0,
    9:  1.0,
    10: 1.0,
    11: 1.0,
    12: 1.0,
    13: 1.0,
    14: 1.0,
    15: 1.0,
}

# Defense trigger = min observed time-to-class-13 (2.0 days) + 0.75 day bias = 66 hours.
DEFENSE_TRIGGER_HOURS = 66.0

# Hot streak: fire when time to a run of 3 consecutive 5x is under 12 hours.
HOT_TARGET_HOURS = 12.0

# Warm-start base (delta=0.10, conf=0.95)
WARM_START_BASE = 96
WARM_START_ANCHOR = 100

# Gap detection default threshold in seconds (3 minutes = ~5.6 rounds of silence)
DEFAULT_GAP_THRESHOLD_SEC = 180

# Composite score weights
W_Z_P_MESO = 0.50
W_Z_P_MICRO = 0.20
W_Z_LOG_MA = 0.20
W_SESSION_LOSS_ACCEL = 0.10

W_Z_Q2_MESO = 0.50
W_Z_Q5_MESO = 0.30
W_Z_LOG_MA_HOT = 0.20

# Firing thresholds on composite scores
COLD_COMPOSITE_THRESHOLD = 1.5
HOT_COMPOSITE_THRESHOLD = 1.5

DEFAULT_STATE_PATH = "calibration_state.json"
DEFAULT_MODEL_PATH = "adaptive_governor_state.json"


# ============================================================================
# UTILITIES & DATA SANITIZATION
# ============================================================================
def safe_float(v, default=None):
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def safe_int(v, default=None):
    try:
        return int(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def clean(arr):
    return [x for x in arr if x is not None]


def safe_mean(arr, default=0.0):
    a = clean(arr)
    return sum(a) / len(a) if a else default


def safe_stdev(arr, default=0.0):
    a = clean(arr)
    if len(a) < 2:
        return default
    m = sum(a) / len(a)
    return math.sqrt(sum((x - m) ** 2 for x in a) / (len(a) - 1))


def percentile(sorted_arr, p):
    if not sorted_arr:
        return 0.0
    idx = int(len(sorted_arr) * p)
    idx = max(0, min(idx, len(sorted_arr) - 1))
    return sorted_arr[idx]


def parse_timestamp(ts):
    if not ts:
        return None
    if isinstance(ts, datetime):
        return ts
    for fmt in ("%Y%m%d_%H%M%S",
                "%Y-%m-%dT%H:%M:%S.%f",
                "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S.%f",
                "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(str(ts), fmt)
        except (ValueError, TypeError):
            continue
    return None


def z_clip(x, cap=3.0):
    return max(-cap, min(cap, x))


def stream_rounds_deduped(cwd="."):
    """Streams and strictly deduplicates rounds across JSONL, DB, and JSON artifacts."""
    seen_ids = set()
    jsonl_paths = [
        os.path.join(cwd, "round_data", "all_rounds.jsonl"),
        os.path.join(cwd, "data", "all_rounds.jsonl"),
    ]
    db_path = os.path.join(cwd, "aviator_data.db")
    round_data_dir = os.path.join(cwd, "round_data")

    def emit(rid, raw):
        rid = safe_int(rid)
        if rid is None or rid in seen_ids:
            return None
        c = safe_float(raw.get("crash_multiplier") or raw.get("crash"))
        if c is None or c <= 0:
            return None
        seen_ids.add(rid)
        return {
            "round_number": rid,
            "crash_multiplier": c,
            "timestamp": raw.get("timestamp", ""),
            "player_count_peak": safe_int(raw.get("player_count_peak")),
            "player_count_at_crash": safe_int(raw.get("player_count_at_crash")),
            "player_count_final": safe_int(raw.get("player_count_final")),
            "total_bets_placed": safe_int(raw.get("total_bets_placed")),
            "total_win_peak_kes": safe_float(raw.get("total_win_peak_kes")),
        }

    for jp in jsonl_paths:
        if not os.path.exists(jp):
            continue
        try:
            with open(jp, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    rec = emit(r.get("round_number") or r.get("round_id"), r)
                    if rec:
                        yield rec
        except Exception:
            continue

    if os.path.exists(db_path):
        try:
            con = sqlite3.connect(db_path, timeout=10.0)
            con.row_factory = sqlite3.Row
            cur = con.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {r[0] for r in cur.fetchall()}
            if "rounds" in tables:
                cur.execute("SELECT * FROM rounds ORDER BY round_number ASC")
                for row in cur.fetchall():
                    r = dict(row)
                    rec = emit(r.get("round_number") or r.get("round_id"), r)
                    if rec:
                        yield rec
            con.close()
        except Exception:
            pass

    try:
        rfiles = sorted(glob.glob(os.path.join(round_data_dir, "round_*.json")))
    except Exception:
        rfiles = []
    for rf in rfiles:
        try:
            with open(rf, "r", encoding="utf-8") as f:
                r = json.load(f)
        except Exception:
            continue
        rec = emit(r.get("round_number") or r.get("round_id"), r)
        if rec:
            yield rec


# ============================================================================
# GAP DETECTOR
# ============================================================================
class GapDetector:
    """
    Detects offline periods in the round stream and computes the active rate.
    Swift: single incremental pass.
    """
    def __init__(self, gap_threshold_sec=DEFAULT_GAP_THRESHOLD_SEC):
        self.gap_threshold = gap_threshold_sec
        self.gaps = []
        self.active_segments = []
        self._last_ts = None
        self._segment_start_ts = None
        self._segment_start_round = None
        self._segment_rounds = 0
        self._total_active_sec = 0.0
        self._total_active_rounds = 0

    def observe(self, round_number, timestamp):
        ts = parse_timestamp(timestamp)
        if ts is None:
            return
        if self._last_ts is None:
            self._segment_start_ts = ts
            self._segment_start_round = round_number
            self._segment_rounds = 1
            self._last_ts = ts
            return

        delta = (ts - self._last_ts).total_seconds()
        if delta > self.gap_threshold:
            seg_sec = (self._last_ts - self._segment_start_ts).total_seconds()
            if seg_sec > 0 and self._segment_rounds > 1:
                self.active_segments.append({
                    "start_ts": self._segment_start_ts,
                    "end_ts": self._last_ts,
                    "start_round": self._segment_start_round,
                    "end_round": round_number - 1,
                    "duration_sec": seg_sec,
                    "n_rounds": self._segment_rounds,
                })
                self._total_active_sec += seg_sec
                self._total_active_rounds += self._segment_rounds
            self.gaps.append({
                "start_ts": self._last_ts,
                "end_ts": ts,
                "duration_sec": delta,
            })
            self._segment_start_ts = ts
            self._segment_start_round = round_number
            self._segment_rounds = 1
        else:
            self._segment_rounds += 1

        self._last_ts = ts

    def finalize(self):
        if self._last_ts and self._segment_start_ts:
            seg_sec = (self._last_ts - self._segment_start_ts).total_seconds()
            if seg_sec > 0 and self._segment_rounds > 1:
                self.active_segments.append({
                    "start_ts": self._segment_start_ts,
                    "end_ts": self._last_ts,
                    "start_round": self._segment_start_round,
                    "end_round": self._segment_start_round + self._segment_rounds - 1,
                    "duration_sec": seg_sec,
                    "n_rounds": self._segment_rounds,
                })
                self._total_active_sec += seg_sec
                self._total_active_rounds += self._segment_rounds

    def active_rate_per_hour(self):
        if self._total_active_sec <= 0:
            return ROUNDS_PER_HOUR_ASSUMED
        return self._total_active_rounds / self._total_active_sec * 3600

    def total_gap_hours(self):
        return sum(g["duration_sec"] for g in self.gaps) / 3600

    def summary(self):
        return {
            "n_gaps": len(self.gaps),
            "total_gap_hours": round(self.total_gap_hours(), 2),
            "n_active_segments": len(self.active_segments),
            "active_rate_per_hour": round(self.active_rate_per_hour(), 2),
            "total_active_rounds": self._total_active_rounds,
            "total_active_hours": round(self._total_active_sec / 3600, 2),
        }


# ============================================================================
# METRIC ENGINE (tri-window, log-transform, composite scoring)
# ============================================================================
class MetricEngine:
    """
    Multi-timescale, noise-sieved metric engine.

    Stores the crash stream and computes:
      - cold/hot rolling rates at micro (100), meso (500), macro (5000)
      - log-crash moving averages
      - log-RSI
      - session loss acceleration
      - theoretical time-to-event for cold classes and hot runs
      - composite cold and hot scores
    """

    def __init__(self):
        self.crashes = deque(maxlen=MACRO_WINDOW)
        self.timestamps = deque(maxlen=MACRO_WINDOW)
        self.player_counts = deque(maxlen=MACRO_WINDOW)
        self.bets_placed = deque(maxlen=MACRO_WINDOW)
        self.win_peaks = deque(maxlen=MACRO_WINDOW)

        # Log-crash RSI
        self.rsi_period = 14
        self._log_gains = deque(maxlen=self.rsi_period)
        self._log_losses = deque(maxlen=self.rsi_period)
        self._prev_log_crash = None

        # Bot behavior
        self.session_cumulative_loss = 0.0
        self.current_balance = 0.0
        self.initial_balance = 0.0
        self._loss_history = deque(maxlen=200)  # per-round net
        self.session_start_time = None
        self.session_count = 1

        # Composite score trajectory history
        self._composite_history = deque(maxlen=500)

        # Baselines (calibrated from history)
        self.p_cold_long = 0.513062
        self.p_cold_se = 0.001670
        self.q_rates = {h: 0.0 for h in HOT_THRESHOLDS}
        self.log_crash_mean = 0.0
        self.log_crash_std = 1.0

        self.calibrated = False

    def reset_session(self, session_start_time=None):
        """Resets session-specific state upon boundary detection (>3600s gap or restart)."""
        self.session_cumulative_loss = 0.0
        self._loss_history.clear()
        self.session_start_time = session_start_time or datetime.utcnow()
        self.session_count += 1

    def observe_round(self, crash, timestamp, metadata=None):
        crash = safe_float(crash)
        if crash is None or crash <= 0:
            return
        parsed_ts = parse_timestamp(timestamp)
        if self.timestamps and parsed_ts is not None and self.timestamps[-1] is not None:
            gap_seconds = (parsed_ts - self.timestamps[-1]).total_seconds()
            if gap_seconds > 3600:
                self.reset_session(parsed_ts)

        self.crashes.append(crash)
        self.timestamps.append(parsed_ts)

        log_c = math.log(max(crash, 1e-6))
        if self._prev_log_crash is not None:
            delta = log_c - self._prev_log_crash
            if delta > 0:
                self._log_gains.append(delta)
                self._log_losses.append(0.0)
            else:
                self._log_gains.append(0.0)
                self._log_losses.append(abs(delta))
        self._prev_log_crash = log_c

        # Persist composite score trajectory
        if len(self.crashes) >= 10:
            c_score = self.composite_cold_risk_score()
            h_score = self.composite_hot_risk_score()
            self._composite_history.append({
                "round": len(self.crashes),
                "cold": round(c_score, 3),
                "hot": round(h_score, 3),
                "timestamp": parsed_ts.isoformat() if parsed_ts else None,
            })

        if metadata:
            pc = safe_int(metadata.get("player_count_peak"))
            bp = safe_int(metadata.get("total_bets_placed"))
            wp = safe_float(metadata.get("total_win_peak_kes"))
            if pc is not None:
                self.player_counts.append(pc)
            if bp is not None:
                self.bets_placed.append(bp)
            if wp is not None:
                self.win_peaks.append(wp)

    def observe_bot_bet(self, step, outcome, stake, profit):
        p = safe_float(profit, 0.0)
        self.session_cumulative_loss += p
        self._loss_history.append(p)
        self.current_balance += p

    def calibrate(self, all_crashes):
        """Calibrate baselines from history, blended with the 89,570 population prior."""
        crashes = [c for c in all_crashes if c is not None and c > 0]
        if not crashes:
            return
        n = len(crashes)
        sample_p = sum(1 for c in crashes if c < COLD_THRESHOLD) / n

        # Population prior from 89,570 round ground-truth baseline
        n_prior = 89570
        p_prior = 0.513062
        self.p_cold_long = (n_prior * p_prior + n * sample_p) / (n_prior + n)
        self.p_cold_se = math.sqrt(self.p_cold_long * (1 - self.p_cold_long) / (n_prior + n))

        for h in HOT_THRESHOLDS:
            base_q = {2.0: 0.486938, 3.0: 0.3246, 5.0: 0.194105, 10.0: 0.098292, 20.0: 0.0491}.get(h, 0.20)
            sample_q = sum(1 for c in crashes if c >= h) / n
            self.q_rates[h] = (n_prior * base_q + n * sample_q) / (n_prior + n)

        logs = [math.log(max(c, 1e-6)) for c in crashes]
        prior_log_mean = 0.5280
        prior_log_std = 0.9850
        sample_log_mean = safe_mean(logs)
        sample_log_std = safe_stdev(logs) or 1.0

        self.log_crash_mean = (n_prior * prior_log_mean + n * sample_log_mean) / (n_prior + n)
        self.log_crash_std = (n_prior * prior_log_std + n * sample_log_std) / (n_prior + n)
        self.calibrated = True

    # ------------------------------------------------------------------
    # Rolling rates
    # ------------------------------------------------------------------
    def _window(self, window):
        c = list(self.crashes)
        return c[-window:] if len(c) >= window else c

    def rolling_p_cold(self, window=MESO_WINDOW):
        w = self._window(window)
        if not w:
            return self.p_cold_long
        return sum(1 for x in w if x < COLD_THRESHOLD) / len(w)

    def rolling_q(self, h, window=MESO_WINDOW):
        w = self._window(window)
        if not w:
            return self.q_rates.get(h, 0.0)
        return sum(1 for x in w if x >= h) / len(w)

    def _z_of_proportion(self, p, baseline, window):
        se = math.sqrt(max(baseline * (1 - baseline), 1e-9) / max(window, 1))
        if se <= 0:
            return 0.0
        return (p - baseline) / se

    def rolling_z_p_cold(self, window=MESO_WINDOW):
        p = self.rolling_p_cold(window)
        return self._z_of_proportion(p, self.p_cold_long, window)

    def rolling_z_q(self, h, window=MESO_WINDOW):
        q = self.rolling_q(h, window)
        baseline = self.q_rates.get(h, 0.0)
        if baseline <= 0:
            return 0.0
        return self._z_of_proportion(q, baseline, window)

    # ------------------------------------------------------------------
    # Log-space metrics
    # ------------------------------------------------------------------
    def log_crash_ma(self, window=MESO_WINDOW):
        w = self._window(window)
        if not w:
            return 0.0
        return safe_mean([math.log(max(c, 1e-6)) for c in w])

    def z_log_crash_ma(self, window=MESO_WINDOW):
        """Z-score of the rolling log-MA vs the global log mean."""
        if self.log_crash_std <= 0:
            return 0.0
        ma = self.log_crash_ma(window)
        se = self.log_crash_std / math.sqrt(max(len(self._window(window)), 1))
        if se <= 0:
            return 0.0
        return (ma - self.log_crash_mean) / se

    def log_rsi(self):
        if not self._log_gains or not self._log_losses:
            return 50.0
        avg_gain = safe_mean(self._log_gains)
        avg_loss = safe_mean(self._log_losses)
        if avg_loss == 0:
            return 100.0 if avg_gain > 0 else 50.0
        rs = avg_gain / avg_loss
        return 100.0 - (100.0 / (1.0 + rs))

    # ------------------------------------------------------------------
    # Session loss acceleration
    # ------------------------------------------------------------------
    def session_loss_acceleration(self):
        """
        Second-derivative proxy of session loss.
        Compares average loss in the last 50 rounds vs the previous 50.
        Returns a value clipped to [0, 3]. Higher = bleeding faster.
        """
        h = list(self._loss_history)
        if len(h) < 100:
            return 0.0
        recent = safe_mean(h[-50:])
        older = safe_mean(h[-100:-50])
        if older >= 0:
            return 0.0
        ratio = abs(recent) / max(abs(older), 1e-6)
        return min(3.0, max(0.0, ratio - 1.0))

    # ------------------------------------------------------------------
    # Composite scores
    # ------------------------------------------------------------------
    def composite_cold_risk_score(self):
        z_p_meso = self.rolling_z_p_cold(MESO_WINDOW)
        z_p_micro = self.rolling_z_p_cold(MICRO_WINDOW)
        # Negative log-MA z means recent log-crash is low = cold
        z_log_ma = -self.z_log_crash_ma(MESO_WINDOW)
        loss_accel = self.session_loss_acceleration()

        return (
            W_Z_P_MESO * z_clip(z_p_meso) +
            W_Z_P_MICRO * z_clip(z_p_micro) +
            W_Z_LOG_MA * z_clip(z_log_ma) +
            W_SESSION_LOSS_ACCEL * loss_accel
        )

    def composite_hot_risk_score(self):
        z_q2 = self.rolling_z_q(2.0, MESO_WINDOW)
        z_q5 = self.rolling_z_q(5.0, MESO_WINDOW)
        z_log_ma_hot = self.z_log_crash_ma(MESO_WINDOW)
        return (
            W_Z_Q2_MESO * z_clip(z_q2) +
            W_Z_Q5_MESO * z_clip(z_q5) +
            W_Z_LOG_MA_HOT * z_clip(z_log_ma_hot)
        )

    def composite_trajectory(self, lookback=100):
        """Computes trajectory of composite scores over the last lookback rounds."""
        if not self._composite_history or len(self._composite_history) < 2:
            return None
        entries = list(self._composite_history)
        current = entries[-1]
        past_idx = max(0, len(entries) - 1 - lookback)
        past = entries[past_idx]
        rounds_diff = current["round"] - past["round"]
        if rounds_diff <= 0:
            return None
        return {
            "lookback": lookback,
            "rounds_diff": rounds_diff,
            "cold_current": current["cold"],
            "cold_past": past["cold"],
            "cold_delta": round(current["cold"] - past["cold"], 3),
            "hot_current": current["hot"],
            "hot_past": past["hot"],
            "hot_delta": round(current["hot"] - past["hot"], 3),
        }

    # ------------------------------------------------------------------
    # Theoretical time-to-event
    # ------------------------------------------------------------------
    def theoretical_time_to_class_k(self, k, p_rolling=None, rounds_per_hour=None):
        if p_rolling is None:
            p_rolling = self.rolling_p_cold(MESO_WINDOW)
        if rounds_per_hour is None:
            rounds_per_hour = ROUNDS_PER_HOUR_ASSUMED
        if p_rolling <= 0 or p_rolling >= 1:
            return float("inf")
        tail_ratio = TAIL_RATIOS.get(k, 1.0)
        rate_per_round = (1 - p_rolling) * (p_rolling ** k) * tail_ratio
        rate_per_hour = rate_per_round * rounds_per_hour
        if rate_per_hour <= 0:
            return float("inf")
        return 1.0 / rate_per_hour

    def theoretical_time_to_hot_run(self, h, k, q_rolling=None, rounds_per_hour=None):
        if q_rolling is None:
            q_rolling = self.rolling_q(h, MESO_WINDOW)
        if rounds_per_hour is None:
            rounds_per_hour = ROUNDS_PER_HOUR_ASSUMED
        if q_rolling <= 0 or q_rolling >= 1:
            return float("inf")
        rate_per_round = (1 - q_rolling) * (q_rolling ** k)
        rate_per_hour = rate_per_round * rounds_per_hour
        if rate_per_hour <= 0:
            return float("inf")
        return 1.0 / rate_per_hour

    def theoretical_rounds_to_class_k(self, k, p_rolling=None):
        h = self.theoretical_time_to_class_k(k, p_rolling)
        if h == float("inf"):
            return float("inf")
        return h * ROUNDS_PER_HOUR_ASSUMED

    def theoretical_rounds_to_hot_run(self, h, k, q_rolling=None):
        hh = self.theoretical_time_to_hot_run(h, k, q_rolling)
        if hh == float("inf"):
            return float("inf")
        return hh * ROUNDS_PER_HOUR_ASSUMED

    # ------------------------------------------------------------------
    # Forecast + snapshot
    # ------------------------------------------------------------------
    def full_event_forecast(self, rounds_per_hour=None):
        if rounds_per_hour is None:
            rounds_per_hour = ROUNDS_PER_HOUR_ASSUMED

        p_roll = self.rolling_p_cold(MESO_WINDOW)
        out = {"p_rolling": round(p_roll, 6),
               "rounds_per_hour": round(rounds_per_hour, 2)}

        for k in (7, 8, 9, 10, 11, 12, 13, 14, 15):
            r = self.theoretical_rounds_to_class_k(k, p_roll)
            h = r / rounds_per_hour if r != float("inf") and rounds_per_hour > 0 else float("inf")
            out[f"cold_{k}_rounds"] = round(r, 1) if r != float("inf") else None
            out[f"cold_{k}_hours"] = round(h, 2) if h != float("inf") else None

        q2 = self.rolling_q(2.0, MESO_WINDOW)
        for k in (3, 5, 7, 10):
            r = self.theoretical_rounds_to_hot_run(2.0, k, q2)
            h = r / rounds_per_hour if r != float("inf") and rounds_per_hour > 0 else float("inf")
            out[f"hot2x_{k}_rounds"] = round(r, 1) if r != float("inf") else None
            out[f"hot2x_{k}_hours"] = round(h, 2) if h != float("inf") else None

        q5 = self.rolling_q(5.0, MESO_WINDOW)
        for k in (2, 3, 5):
            r = self.theoretical_rounds_to_hot_run(5.0, k, q5)
            h = r / rounds_per_hour if r != float("inf") and rounds_per_hour > 0 else float("inf")
            out[f"hot5x_{k}_rounds"] = round(r, 1) if r != float("inf") else None
            out[f"hot5x_{k}_hours"] = round(h, 2) if h != float("inf") else None

        q10 = self.rolling_q(10.0, MESO_WINDOW)
        for k in (2, 3):
            r = self.theoretical_rounds_to_hot_run(10.0, k, q10)
            h = r / rounds_per_hour if r != float("inf") and rounds_per_hour > 0 else float("inf")
            out[f"hot10x_{k}_rounds"] = round(r, 1) if r != float("inf") else None
            out[f"hot10x_{k}_hours"] = round(h, 2) if h != float("inf") else None

        return out

    def observed_vs_theoretical(self):
        z_p = self.rolling_z_p_cold(MESO_WINDOW)
        z_q2 = self.rolling_z_q(2.0, MESO_WINDOW)
        z_q5 = self.rolling_z_q(5.0, MESO_WINDOW)
        z_q10 = self.rolling_z_q(10.0, MESO_WINDOW)
        return {
            "z_p_cold": round(z_p, 3),
            "z_q_2x": round(z_q2, 3),
            "z_q_5x": round(z_q5, 3),
            "z_q_10x": round(z_q10, 3),
            "interpretation": self._interpret_z(z_p),
        }

    def _interpret_z(self, z):
        if z > 2.5:
            return "EXTREMELY cold-heavy"
        if z > 1.5:
            return "cold-heavy"
        if z > 0.5:
            return "mildly cold"
        if z < -2.5:
            return "EXTREMELY hot-heavy"
        if z < -1.5:
            return "hot-heavy"
        if z < -0.5:
            return "mildly hot"
        return "normal"

    def snapshot(self):
        ma_micro = self.log_crash_ma(MICRO_WINDOW)
        ma_meso = self.log_crash_ma(MESO_WINDOW)
        ma_macro = self.log_crash_ma(MACRO_WINDOW)

        return {
            "n_crashes": len(self.crashes),
            "p_cold_long": round(self.p_cold_long, 6),
            "p_cold_micro": round(self.rolling_p_cold(MICRO_WINDOW), 6),
            "p_cold_meso": round(self.rolling_p_cold(MESO_WINDOW), 6),
            "p_cold_macro": round(self.rolling_p_cold(MACRO_WINDOW), 6),
            "p_cold_rolling": round(self.rolling_p_cold(MESO_WINDOW), 6),
            "z_p_cold_micro": round(self.rolling_z_p_cold(MICRO_WINDOW), 3),
            "z_p_cold_meso": round(self.rolling_z_p_cold(MESO_WINDOW), 3),
            "z_p_cold": round(self.rolling_z_p_cold(MESO_WINDOW), 3),
            "q_2x_rolling": round(self.rolling_q(2.0, MESO_WINDOW), 6),
            "q_5x_rolling": round(self.rolling_q(5.0, MESO_WINDOW), 6),
            "q_10x_rolling": round(self.rolling_q(10.0, MESO_WINDOW), 6),
            "z_q_2x": round(self.rolling_z_q(2.0, MESO_WINDOW), 3),
            "z_q_5x": round(self.rolling_z_q(5.0, MESO_WINDOW), 3),
            "log_ma_micro": round(ma_micro, 4),
            "log_ma_meso": round(ma_meso, 4),
            "log_ma_macro": round(ma_macro, 4),
            "z_log_crash_ma_meso": round(self.z_log_crash_ma(MESO_WINDOW), 3),
            "log_rsi": round(self.log_rsi(), 2),
            "session_loss_accel": round(self.session_loss_acceleration(), 3),
            "session_cumulative_loss": round(self.session_cumulative_loss, 2),
            "session_count": self.session_count,
            "current_balance": round(self.current_balance, 2),
            "cold_risk_score": round(self.composite_cold_risk_score(), 3),
            "hot_risk_score": round(self.composite_hot_risk_score(), 3),
            "time_to_class_8_hours": round(self.theoretical_time_to_class_k(8), 2),
            "time_to_class_10_hours": round(self.theoretical_time_to_class_k(10), 2),
            "time_to_class_13_hours": round(self.theoretical_time_to_class_k(13), 2),
            "time_to_class_15_hours": round(self.theoretical_time_to_class_k(15), 2),
            "time_to_hot5_hours": round(self.theoretical_time_to_hot_run(5.0, 3), 2),
        }


# ============================================================================
# COLD STREAK GOVERNOR
# ============================================================================
class ColdStreakGovernor:
    def __init__(self, config_section):
        csg = config_section.get("csg", {}) if config_section else {}
        self.enabled = bool(csg.get("enabled", True))
        self.fire_sigma = float(csg.get("fire_sigma", CSG_FIRE_SIGMA))
        self.release_sigma = float(csg.get("release_sigma", CSG_RELEASE_SIGMA))
        self.hysteresis_rounds = int(csg.get("hysteresis_rounds", HYSTERESIS_ROUNDS))

        self.defense_trigger_hours = float(
            csg.get("defense_trigger_hours", DEFENSE_TRIGGER_HOURS))
        self.cold_risk_threshold = float(
            csg.get("cold_risk_threshold", COLD_COMPOSITE_THRESHOLD))
        self.release_trigger_hours = float(
            csg.get("release_trigger_hours", self.defense_trigger_hours * 1.5))
        self.release_risk_threshold = float(
            csg.get("release_risk_threshold", self.cold_risk_threshold * 0.5))

        self.max_fire_duration_hours = float(
            csg.get("max_fire_duration_hours", 48.0))
        self.max_fire_duration_rounds = int(
            csg.get("max_fire_duration_rounds", 10000))

        self.fired = False
        self.fired_at_round = 0
        self.fired_at_wall_time = None
        self.reason = ""
        self.release_counter = 0
        self.fire_count = 0
        self.release_count = 0
        self.forced_release_count = 0
        self.manual_release_count = 0

        self.recent_fire_release_cycles = 0
        self.last_fire_round = 0
        self.penalty_rounds_since = 0
        self.base_fire_sigma = self.fire_sigma
        self.base_cold_risk_threshold = self.cold_risk_threshold

    def evaluate(self, metric_engine, round_no, now=None):
        if not self.enabled:
            return False
        if now is None:
            now = datetime.utcnow()

        snap = metric_engine.snapshot()
        t13 = snap["time_to_class_13_hours"]
        score = snap["cold_risk_score"]

        theoretical_fire = t13 < self.defense_trigger_hours
        observed_fire = score > self.cold_risk_threshold
        theoretical_release = t13 > self.release_trigger_hours
        observed_release = score < self.release_risk_threshold

        if not self.fired:
            if theoretical_fire and observed_fire:
                self.fired = True
                self.fired_at_round = round_no
                self.fired_at_wall_time = now
                self.fire_count += 1
                self.reason = (
                    f"theoretical t13={t13:.1f}h < {self.defense_trigger_hours}h "
                    f"AND observed score={score:.2f} > {self.cold_risk_threshold}"
                )
                self.release_counter = 0
        else:
            hours_fired = (now - self.fired_at_wall_time).total_seconds() / 3600
            if hours_fired > self.max_fire_duration_hours:
                self._force_release(f"max_duration_exceeded ({hours_fired:.1f}h)")
                return False
            rounds_fired = round_no - self.fired_at_round
            if rounds_fired > self.max_fire_duration_rounds:
                self._force_release(f"max_rounds_exceeded ({rounds_fired})")
                return False
            if theoretical_release and observed_release:
                self.release_counter += 1
                if self.release_counter >= self.hysteresis_rounds:
                    self.fired = False
                    self.release_count += 1
                    self.reason = ""
                    self.release_counter = 0
                    if round_no - self.last_fire_round < 500:
                        self.recent_fire_release_cycles += 1
                    self.last_fire_round = round_no
            else:
                self.release_counter = 0

        return self.fired

    def _force_release(self, reason):
        self.fired = False
        self.reason = f"FORCED RELEASE: {reason}"
        self.release_counter = 0
        self.forced_release_count += 1
        self.recent_fire_release_cycles += 1
        self.last_fire_round = self.fired_at_round

    def manual_release(self):
        if self.fired:
            self.fired = False
            self.reason = "MANUAL RELEASE"
            self.release_counter = 0
            self.manual_release_count += 1
            return True
        return False

    def apply_flapping_penalty(self, decay_rate=0.1, decay_rounds=1000,
                               round_no=0):
        if self.recent_fire_release_cycles >= 3:
            bump = 0.5 * min(self.recent_fire_release_cycles - 2, 5)
            self.fire_sigma = self.base_fire_sigma + bump
            self.cold_risk_threshold = self.base_cold_risk_threshold + 0.3 * min(
                self.recent_fire_release_cycles - 2, 5)
        if round_no - self.penalty_rounds_since >= decay_rounds:
            self.penalty_rounds_since = round_no
            if self.recent_fire_release_cycles > 0:
                self.recent_fire_release_cycles = max(
                    0, self.recent_fire_release_cycles - 1)
            self.fire_sigma = max(self.base_fire_sigma,
                                  self.fire_sigma - decay_rate)
            self.cold_risk_threshold = max(self.base_cold_risk_threshold,
                                           self.cold_risk_threshold - decay_rate)

    def status(self):
        return {
            "enabled": self.enabled,
            "fired": self.fired,
            "reason": self.reason,
            "fire_count": self.fire_count,
            "release_count": self.release_count,
            "forced_release_count": self.forced_release_count,
            "manual_release_count": self.manual_release_count,
            "fired_at_round": self.fired_at_round,
            "fire_sigma_effective": round(self.fire_sigma, 3),
            "cold_risk_threshold_effective": round(self.cold_risk_threshold, 3),
            "recent_fire_release_cycles": self.recent_fire_release_cycles,
        }


# ============================================================================
# HOT STREAK GOVERNOR
# ============================================================================
class HotStreakGovernor:
    def __init__(self, config_section):
        hsg = config_section.get("hsg", {}) if config_section else {}
        self.enabled = bool(hsg.get("enabled", True))
        self.fire_sigma = float(hsg.get("fire_sigma", HSG_FIRE_SIGMA))
        self.release_sigma = float(hsg.get("release_sigma", HSG_RELEASE_SIGMA))
        self.hysteresis_rounds = int(hsg.get("hysteresis_rounds", HYSTERESIS_ROUNDS))

        self.hot_target_hours = float(hsg.get("hot_target_hours", HOT_TARGET_HOURS))
        self.hot_risk_threshold = float(
            hsg.get("hot_risk_threshold", HOT_COMPOSITE_THRESHOLD))
        self.release_target_hours = float(
            hsg.get("release_target_hours", self.hot_target_hours * 2.0))
        self.release_risk_threshold = float(
            hsg.get("release_risk_threshold", self.hot_risk_threshold * 0.5))

        self.max_fire_duration_hours = float(
            hsg.get("max_fire_duration_hours", 48.0))
        self.max_fire_duration_rounds = int(
            hsg.get("max_fire_duration_rounds", 10000))

        self.fired = False
        self.fired_at_round = 0
        self.fired_at_wall_time = None
        self.reason = ""
        self.release_counter = 0
        self.fire_count = 0
        self.release_count = 0
        self.forced_release_count = 0
        self.manual_release_count = 0

        self.recent_fire_release_cycles = 0
        self.last_fire_round = 0
        self.penalty_rounds_since = 0
        self.base_hot_risk_threshold = self.hot_risk_threshold

    def evaluate(self, metric_engine, round_no, now=None):
        if not self.enabled:
            return False
        if now is None:
            now = datetime.utcnow()

        snap = metric_engine.snapshot()
        t_hot5 = snap["time_to_hot5_hours"]
        score = snap["hot_risk_score"]

        theoretical_fire = t_hot5 < self.hot_target_hours
        observed_fire = score > self.hot_risk_threshold
        theoretical_release = t_hot5 > self.release_target_hours
        observed_release = score < self.release_risk_threshold

        if not self.fired:
            if theoretical_fire and observed_fire:
                self.fired = True
                self.fired_at_round = round_no
                self.fired_at_wall_time = now
                self.fire_count += 1
                self.reason = (
                    f"theoretical t_hot5={t_hot5:.1f}h < {self.hot_target_hours}h "
                    f"AND observed score={score:.2f} > {self.hot_risk_threshold}"
                )
                self.release_counter = 0
        else:
            hours_fired = (now - self.fired_at_wall_time).total_seconds() / 3600
            if hours_fired > self.max_fire_duration_hours:
                self._force_release(f"max_duration_exceeded ({hours_fired:.1f}h)")
                return False
            rounds_fired = round_no - self.fired_at_round
            if rounds_fired > self.max_fire_duration_rounds:
                self._force_release(f"max_rounds_exceeded ({rounds_fired})")
                return False
            if theoretical_release and observed_release:
                self.release_counter += 1
                if self.release_counter >= self.hysteresis_rounds:
                    self.fired = False
                    self.release_count += 1
                    self.reason = ""
                    self.release_counter = 0
                    if round_no - self.last_fire_round < 500:
                        self.recent_fire_release_cycles += 1
                    self.last_fire_round = round_no
            else:
                self.release_counter = 0

        return self.fired

    def _force_release(self, reason):
        self.fired = False
        self.reason = f"FORCED RELEASE: {reason}"
        self.release_counter = 0
        self.forced_release_count += 1
        self.recent_fire_release_cycles += 1
        self.last_fire_round = self.fired_at_round

    def manual_release(self):
        if self.fired:
            self.fired = False
            self.reason = "MANUAL RELEASE"
            self.release_counter = 0
            self.manual_release_count += 1
            return True
        return False

    def apply_flapping_penalty(self, decay_rate=0.1, decay_rounds=1000,
                               round_no=0):
        if self.recent_fire_release_cycles >= 3:
            self.hot_risk_threshold = self.base_hot_risk_threshold + 0.3 * min(
                self.recent_fire_release_cycles - 2, 5)
        if round_no - self.penalty_rounds_since >= decay_rounds:
            self.penalty_rounds_since = round_no
            if self.recent_fire_release_cycles > 0:
                self.recent_fire_release_cycles = max(
                    0, self.recent_fire_release_cycles - 1)
            self.hot_risk_threshold = max(self.base_hot_risk_threshold,
                                          self.hot_risk_threshold - decay_rate)

    def status(self):
        return {
            "enabled": self.enabled,
            "fired": self.fired,
            "reason": self.reason,
            "fire_count": self.fire_count,
            "release_count": self.release_count,
            "forced_release_count": self.forced_release_count,
            "manual_release_count": self.manual_release_count,
            "fired_at_round": self.fired_at_round,
            "hot_risk_threshold_effective": round(self.hot_risk_threshold, 3),
            "recent_fire_release_cycles": self.recent_fire_release_cycles,
        }


# ============================================================================
# POSTURE ENFORCER
# ============================================================================
class EffectiveParams:
    def __init__(self, **kw):
        self.T = kw.get("T", 7)
        self.M = kw.get("M", 10)
        self.base_stake = kw.get("base_stake", 1.0)
        self.allow_dynamic_t_lowering = kw.get("allow_dynamic_t_lowering", True)
        self.allow_boost = kw.get("allow_boost", True)
        self.allow_soft_double = kw.get("allow_soft_double", True)
        self.stake_multiplier_cap = kw.get("stake_multiplier_cap", 1.0)
        self.injector_active = kw.get("injector_active", True)
        self.reserves_available = kw.get("reserves_available", True)
        self.panel2_enabled = kw.get("panel2_enabled", True)
        self.sec_target_min = kw.get("sec_target_min", 1.5)
        self.sec_target_max = kw.get("sec_target_max", None)
        self.sec_compound_steps = kw.get("sec_compound_steps", 1)
        self.sec_compound_mult = kw.get("sec_compound_mult", 1.5)
        self.sec_consec_hits_required = kw.get("sec_consec_hits_required", 1)
        self.sec_cooldown_rounds = kw.get("sec_cooldown_rounds", 2)
        self.sec_primary_stake_mult = kw.get("sec_primary_stake_mult", 0.75)
        self.sec_hot_boost = kw.get("sec_hot_boost", 1.15)
        self.max_total_risk_fraction = kw.get("max_total_risk_fraction", 0.10)
        self.max_panel1_risk_fraction = kw.get("max_panel1_risk_fraction", 0.05)
        self.max_panel2_risk_fraction = kw.get("max_panel2_risk_fraction", 0.05)
        self.abort_on_breach = kw.get("abort_on_breach", True)
        self.posture = kw.get("posture", "BASELINE")

    def to_dict(self):
        return dict(self.__dict__)


class PostureEnforcer:
    def __init__(self, base_config):
        self.base = base_config

    def _cfg(self, section, key, default=None):
        return self.base.get(section, {}).get(key, default)

    def compute(self, csg_fired, hsg_fired, bankroll):
        if csg_fired and hsg_fired:
            posture = "BOTH"
        elif csg_fired:
            posture = "DEFENSIVE"
        elif hsg_fired:
            posture = "AGGRESSIVE"
        else:
            posture = "BASELINE"

        T = safe_int(self._cfg("strategy", "T", 7), 7)
        M = safe_int(self._cfg("strategy", "M", 10), 10)
        base_stake = safe_float(self._cfg("strategy", "base_stake", 1.0), 1.0)
        sec_target_min = safe_float(self._cfg("control", "sec_target_min", 1.5), 1.5)
        sec_compound_steps = safe_int(
            self._cfg("control", "sec_martingale_compound_steps", 1), 1)
        sec_consec = safe_int(
            self._cfg("control", "sec_consecutive_hits_required", 1), 1)
        sec_cooldown = safe_int(
            self._cfg("control", "sec_loss_cooldown_rounds", 2), 2)
        sec_stake_mult = safe_float(
            self._cfg("control", "sec_primary_active_stake_mult", 0.75), 0.75)
        hot_boost = safe_float(
            self._cfg("cold_monitor", "stake_hot_boost_mult", 1.15), 1.15)
        panel2_enabled_base = bool(self._cfg("control", "panel2_enabled", True))
        injector_enabled = bool(self._cfg("injector", "enabled", False))

        def m_safe(fraction):
            ratio = bankroll * fraction / max(base_stake, 1.0)
            if ratio <= 1:
                return 1
            return max(1, int(math.floor(math.log2(ratio + 1))))

        if posture == "DEFENSIVE":
            return EffectiveParams(
                T=T, M=min(M, m_safe(0.02)), base_stake=base_stake,
                allow_dynamic_t_lowering=False,
                allow_boost=False,
                allow_soft_double=False,
                stake_multiplier_cap=1.0,
                injector_active=False,
                reserves_available=False,
                panel2_enabled=False,
                sec_target_min=sec_target_min,
                sec_target_max=sec_target_min,
                sec_compound_steps=0,
                sec_compound_mult=1.0,
                sec_consec_hits_required=99,
                sec_cooldown_rounds=99,
                sec_primary_stake_mult=0.0,
                sec_hot_boost=1.0,
                max_total_risk_fraction=0.03,
                max_panel1_risk_fraction=0.02,
                max_panel2_risk_fraction=0.0,
                posture="DEFENSIVE",
            )
        elif posture == "AGGRESSIVE":
            return EffectiveParams(
                T=T, M=M, base_stake=base_stake,
                allow_dynamic_t_lowering=True,
                allow_boost=True,
                allow_soft_double=True,
                stake_multiplier_cap=1.5,
                injector_active=injector_enabled,
                reserves_available=True,
                panel2_enabled=True,
                sec_target_min=sec_target_min,
                sec_target_max=(sec_target_min * 2.0),
                sec_compound_steps=sec_compound_steps + 1,
                sec_compound_mult=1.5,
                sec_consec_hits_required=1,
                sec_cooldown_rounds=1,
                sec_primary_stake_mult=0.80,
                sec_hot_boost=hot_boost,
                max_total_risk_fraction=0.10,
                max_panel1_risk_fraction=0.05,
                max_panel2_risk_fraction=0.05,
                posture="AGGRESSIVE",
            )
        elif posture == "BOTH":
            return EffectiveParams(
                T=T, M=min(M, m_safe(0.02)), base_stake=base_stake,
                allow_dynamic_t_lowering=False,
                allow_boost=False,
                allow_soft_double=False,
                stake_multiplier_cap=1.0,
                injector_active=False,
                reserves_available=False,
                panel2_enabled=True,
                sec_target_min=sec_target_min,
                sec_target_max=(sec_target_min * 2.0),
                sec_compound_steps=sec_compound_steps + 1,
                sec_compound_mult=1.5,
                sec_consec_hits_required=1,
                sec_cooldown_rounds=1,
                sec_primary_stake_mult=0.0,
                sec_hot_boost=hot_boost,
                max_total_risk_fraction=0.07,
                max_panel1_risk_fraction=0.02,
                max_panel2_risk_fraction=0.05,
                posture="BOTH",
            )
        else:
            return EffectiveParams(
                T=T, M=M, base_stake=base_stake,
                allow_dynamic_t_lowering=True,
                allow_boost=True,
                allow_soft_double=True,
                stake_multiplier_cap=1.0,
                injector_active=injector_enabled,
                reserves_available=True,
                panel2_enabled=panel2_enabled_base,
                sec_target_min=sec_target_min,
                sec_target_max=self._cfg("control", "sec_target_max", None),
                sec_compound_steps=sec_compound_steps,
                sec_compound_mult=1.5,
                sec_consec_hits_required=sec_consec,
                sec_cooldown_rounds=sec_cooldown,
                sec_primary_stake_mult=sec_stake_mult,
                sec_hot_boost=hot_boost,
                max_total_risk_fraction=0.10,
                max_panel1_risk_fraction=0.05,
                max_panel2_risk_fraction=0.05,
                posture="BASELINE",
            )


# ============================================================================
# SELF CALIBRATOR
# ============================================================================
class SelfCalibrator:
    def __init__(self, state_path=DEFAULT_STATE_PATH,
                 anchor_size=WARM_START_ANCHOR):
        self.state_path = state_path
        self.anchor_size = anchor_size
        self.state = self._load_state()
        self.anchor = []
        self.mode = "COLD_START"
        self.warm_start_required = WARM_START_BASE
        self.warm_start_observed = 0

    def _load_state(self):
        if not os.path.exists(self.state_path):
            return None
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    def _save_state(self):
        if self.state is None:
            return
        try:
            self.state["last_calibrated_wall_time"] = datetime.utcnow().isoformat()
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(self.state, f, indent=2)
        except Exception:
            pass

    def startup(self, gap_detector, recent_crashes):
        self.anchor = list(recent_crashes[-self.anchor_size:])
        now = datetime.utcnow()

        if self.state is None:
            self.mode = "COLD_START"
            self.warm_start_required = WARM_START_BASE * 2
            self.state = self._default_state(gap_detector, now)
            self._save_state()
        else:
            self.mode = "WARM_START"
            last_ts = parse_timestamp(self.state.get("last_calibrated_wall_time"))
            offline_seconds = ((now - last_ts).total_seconds()
                               if last_ts else 0.0)
            offline_hours = offline_seconds / 3600
            active_rate = (gap_detector.active_rate_per_hour()
                           or ROUNDS_PER_HOUR_ASSUMED)
            n_off = offline_hours * active_rate
            staleness_factor = 1.0 + math.log(1.0 + n_off / 1000.0)
            self.warm_start_required = int(
                math.ceil(WARM_START_BASE * staleness_factor))
            self.state = self._update_state(gap_detector, now, n_off,
                                            staleness_factor)

        self.warm_start_observed = 0
        return self._startup_report(gap_detector, now)

    def _default_state(self, gap_detector, now):
        return {
            "schema_version": 3,
            "created_wall_time": now.isoformat(),
            "last_calibrated_wall_time": now.isoformat(),
            "last_calibrated_round": 0,
            "p_cold_baseline": 0.513062,
            "p_cold_se": 0.001670,
            "q_2x_baseline": 0.486938,
            "q_5x_baseline": 0.194105,
            "q_10x_baseline": 0.098292,
            "log_crash_mean": 0.0,
            "log_crash_std": 1.0,
            "tail_ratios": {str(k): v for k, v in TAIL_RATIOS.items()},
            "defense_trigger_hours": DEFENSE_TRIGGER_HOURS,
            "hot_target_hours": HOT_TARGET_HOURS,
            "csg_fire_sigma": CSG_FIRE_SIGMA,
            "csg_release_sigma": CSG_RELEASE_SIGMA,
            "hsg_fire_sigma": HSG_FIRE_SIGMA,
            "hsg_release_sigma": HSG_RELEASE_SIGMA,
            "composite_cold_threshold": COLD_COMPOSITE_THRESHOLD,
            "composite_hot_threshold": HOT_COMPOSITE_THRESHOLD,
            "active_rate_per_hour": gap_detector.active_rate_per_hour(),
            "n_active_rounds": gap_detector._total_active_rounds,
            "total_gap_hours": gap_detector.total_gap_hours(),
        }

    def _update_state(self, gap_detector, now, n_off, staleness_factor):
        st = dict(self.state)
        st["last_calibrated_wall_time"] = now.isoformat()
        st["active_rate_per_hour"] = gap_detector.active_rate_per_hour()
        st["n_active_rounds"] = gap_detector._total_active_rounds
        st["total_gap_hours"] = gap_detector.total_gap_hours()
        st["n_off_at_startup"] = n_off
        st["staleness_factor"] = staleness_factor
        return st

    def observe_warm_start_round(self):
        if self.mode in ("WARM_START", "COLD_START"):
            self.warm_start_observed += 1
            if self.warm_start_observed >= self.warm_start_required:
                self.mode = "LIVE"
                self._save_state()
                return True
        return False

    def recalibrate(self, metric_engine):
        if self.state is None:
            return
        st = self.state
        st["p_cold_rolling"] = metric_engine.rolling_p_cold(MESO_WINDOW)
        st["z_p_cold_meso"] = metric_engine.rolling_z_p_cold(MESO_WINDOW)
        st["z_p_cold_micro"] = metric_engine.rolling_z_p_cold(MICRO_WINDOW)
        st["q_2x_rolling"] = metric_engine.rolling_q(2.0, MESO_WINDOW)
        st["q_5x_rolling"] = metric_engine.rolling_q(5.0, MESO_WINDOW)
        st["q_10x_rolling"] = metric_engine.rolling_q(10.0, MESO_WINDOW)
        st["log_rsi"] = metric_engine.log_rsi()
        st["last_recalibrated_wall_time"] = datetime.utcnow().isoformat()
        self._save_state()

    def _startup_report(self, gap_detector, now):
        lines = []
        lines.append("=== Adaptive Governor Startup ===")
        lines.append(f"Mode: {self.mode}")
        lines.append(f"State file: {self.state_path}")
        lines.append(f"Last calibrated: "
                     f"{self.state.get('last_calibrated_wall_time', 'N/A')}")
        lines.append(f"Current time: {now.isoformat()}")
        lines.append("Gap analysis:")
        for k, v in gap_detector.summary().items():
            lines.append(f"  {k}: {v}")
        active_rate = max(gap_detector.active_rate_per_hour(), 1)
        lines.append(f"Warm-start required: {self.warm_start_required} rounds "
                     f"(~{self.warm_start_required / active_rate:.2f}h)")
        lines.append(f"Anchor size: {len(self.anchor)} rounds")
        return "\n".join(lines)

    def status(self):
        return {
            "mode": self.mode,
            "warm_start_required": self.warm_start_required,
            "warm_start_observed": self.warm_start_observed,
            "state_file_exists": os.path.exists(self.state_path),
        }


# ============================================================================
# ADAPTIVE GOVERNOR (top-level)
# ============================================================================
class AdaptiveGovernor:
    def __init__(self,
                 base_config,
                 bankroll=2500.0,
                 state_path=None,
                 model_path=None,
                 telegram_hook=None):
        self.base_config = base_config
        gov_cfg = base_config.get("governor", {})

        self.enabled = bool(gov_cfg.get("enabled", True))
        self.state_path = state_path or gov_cfg.get("state_path",
                                                    DEFAULT_STATE_PATH)
        self.model_path = model_path or gov_cfg.get("model_path",
                                                    DEFAULT_MODEL_PATH)

        self.telegram_hook = telegram_hook

        self.gap_detector = GapDetector(
            gap_threshold_sec=int(gov_cfg.get("gap_threshold_seconds", 180)))
        self.metric_engine = MetricEngine()
        self.csg = ColdStreakGovernor(gov_cfg)
        self.hsg = HotStreakGovernor(gov_cfg)
        self.enforcer = PostureEnforcer(base_config)
        self.calibrator = SelfCalibrator(
            state_path=self.state_path,
            anchor_size=int(gov_cfg.get("warm_start", {}).get("anchor_size",
                                                             WARM_START_ANCHOR)),
        )

        self.rounds_per_hour_assumed = float(
            gov_cfg.get("rounds_per_hour_assumed", ROUNDS_PER_HOUR_ASSUMED))
        self.calibration_cfg = gov_cfg.get("calibration", {})

        self.bankroll = bankroll
        self.round_count = 0
        self.startup_done = False
        self.startup_report = ""
        self.transitions = []

        self._load_model_state()

    def _load_model_state(self):
        if not os.path.exists(self.model_path):
            return
        try:
            with open(self.model_path, "r", encoding="utf-8") as f:
                st = json.load(f)
            if st.get("schema_version") in (1, 2, 3):
                self.csg.recent_fire_release_cycles = int(st.get("csg_cycles", 0))
                self.hsg.recent_fire_release_cycles = int(st.get("hsg_cycles", 0))
        except Exception:
            pass

    def _save_model_state(self):
        try:
            st = {
                "schema_version": 3,
                "last_saved": datetime.utcnow().isoformat(),
                "round_count": self.round_count,
                "csg_cycles": self.csg.recent_fire_release_cycles,
                "hsg_cycles": self.hsg.recent_fire_release_cycles,
                "csg_fire_count": self.csg.fire_count,
                "csg_release_count": self.csg.release_count,
                "csg_forced_release_count": self.csg.forced_release_count,
                "csg_manual_release_count": self.csg.manual_release_count,
                "hsg_fire_count": self.hsg.fire_count,
                "hsg_release_count": self.hsg.release_count,
                "hsg_forced_release_count": self.hsg.forced_release_count,
                "hsg_manual_release_count": self.hsg.manual_release_count,
            }
            with open(self.model_path, "w", encoding="utf-8") as f:
                json.dump(st, f, indent=2)
        except Exception:
            pass

    def _notify(self, event_type, payload):
        if self.telegram_hook is None:
            return
        try:
            self.telegram_hook(event_type, payload)
        except Exception:
            pass

    def startup(self, historical_rounds, recent_crashes=None):
        all_crashes = []
        for r in historical_rounds:
            self.gap_detector.observe(r["round_number"], r.get("timestamp"))
            self.metric_engine.observe_round(
                r["crash_multiplier"], r.get("timestamp"), metadata=r)
            all_crashes.append(r["crash_multiplier"])
        self.gap_detector.finalize()
        self.metric_engine.calibrate(all_crashes)

        if recent_crashes is None:
            recent_crashes = all_crashes[-self.calibrator.anchor_size:] \
                if all_crashes else []
        self.startup_report = self.calibrator.startup(self.gap_detector,
                                                      recent_crashes)
        self.startup_done = True

        self._notify("startup", {
            "mode": self.calibrator.mode,
            "warm_start_required": self.calibrator.warm_start_required,
            "active_rate": self.gap_detector.active_rate_per_hour(),
            "n_rounds": len(all_crashes),
        })
        return self.startup_report

    def observe_round(self, round_data):
        if not self.enabled:
            return
        self.round_count += 1
        now = datetime.utcnow()

        self.gap_detector.observe(round_data["round_number"],
                                  round_data.get("timestamp"))
        self.metric_engine.observe_round(
            round_data["crash_multiplier"],
            round_data.get("timestamp"),
            metadata=round_data,
        )

        if self.calibrator.mode != "LIVE":
            armed = self.calibrator.observe_warm_start_round()
            if armed:
                self.transitions.append({"round": self.round_count,
                                         "event": "armed"})
                self._notify("armed", {"round": self.round_count})

        if self.calibrator.mode == "LIVE":
            csg_was = self.csg.fired
            hsg_was = self.hsg.fired

            self.csg.evaluate(self.metric_engine, self.round_count, now=now)
            self.hsg.evaluate(self.metric_engine, self.round_count, now=now)

            if self.csg.fired != csg_was:
                if self.csg.fired:
                    self._notify("csg_fire", self.csg.status())
                else:
                    self._notify("csg_release", self.csg.status())
            if self.hsg.fired != hsg_was:
                if self.hsg.fired:
                    self._notify("hsg_fire", self.hsg.status())
                else:
                    self._notify("hsg_release", self.hsg.status())

            posture = self._current_posture(self.csg.fired, self.hsg.fired)
            if not self.transitions or self.transitions[-1].get("posture") != posture:
                self.transitions.append({
                    "round": self.round_count,
                    "posture": posture,
                    "csg_fired": self.csg.fired,
                    "hsg_fired": self.hsg.fired,
                })
                self._notify("posture_change", {
                    "posture": posture,
                    "round": self.round_count,
                })

        recal_every = int(self.calibration_cfg.get("recalibrate_every_rounds",
                                                   1000))
        save_every = int(self.calibration_cfg.get("save_state_every_rounds",
                                                  10000))
        decay_every = int(self.calibration_cfg.get(
            "decay_fire_penalty_every_rounds", 1000))
        decay_rate = float(self.calibration_cfg.get("fire_penalty_decay_rate",
                                                    0.1))

        if recal_every > 0 and self.round_count % recal_every == 0:
            self.calibrator.recalibrate(self.metric_engine)
            self.csg.apply_flapping_penalty(decay_rate=decay_rate,
                                            decay_rounds=decay_every,
                                            round_no=self.round_count)
            self.hsg.apply_flapping_penalty(decay_rate=decay_rate,
                                            decay_rounds=decay_every,
                                            round_no=self.round_count)
        if save_every > 0 and self.round_count % save_every == 0:
            self._save_model_state()

    def observe_bot_bet(self, step, outcome, stake, profit):
        self.metric_engine.observe_bot_bet(step, outcome, stake, profit)

    def set_bankroll(self, bankroll):
        self.bankroll = bankroll

    def _current_posture(self, csg_fired, hsg_fired):
        if csg_fired and hsg_fired:
            return "BOTH"
        if csg_fired:
            return "DEFENSIVE"
        if hsg_fired:
            return "AGGRESSIVE"
        return "BASELINE"

    def effective_params(self):
        return self.enforcer.compute(self.csg.fired, self.hsg.fired,
                                     self.bankroll)

    def _m_safe(self, bankroll, base_stake, risk_fraction):
        ratio = bankroll * risk_fraction / max(base_stake, 1.0)
        if ratio <= 1:
            return 1
        return max(1, int(math.floor(math.log2(ratio + 1))))

    def session_risk_state(self, stop_loss_threshold=None):
        cum_loss = self.metric_engine.session_cumulative_loss
        if stop_loss_threshold is None:
            stop_loss_threshold = safe_float(
                self.base_config.get("strategy", {}).get("stop_loss", -272.83),
                -272.83)
        if cum_loss >= 0:
            buffer_used = 0.0
        else:
            buffer_used = abs(cum_loss) / max(abs(stop_loss_threshold), 1.0)
        return {
            "session_cumulative_loss": round(cum_loss, 2),
            "stop_loss_threshold": stop_loss_threshold,
            "buffer_used_fraction": round(buffer_used, 4),
            "buffer_remaining_kes": round(
                max(0.0, abs(stop_loss_threshold) - abs(cum_loss)), 2),
            "at_risk": buffer_used > 0.50,
            "critical": buffer_used > 0.80,
        }

    def attach_research_snapshot(self, snapshot):
        """Store read-only shadow research & health telemetry for governance visibility."""
        self.last_research_snapshot = dict(snapshot) if isinstance(snapshot, dict) else None

    def snapshot(self):
        rounds_per_hour = (self.gap_detector.active_rate_per_hour()
                           or self.rounds_per_hour_assumed)
        metrics = self.metric_engine.snapshot()
        forecast = self.metric_engine.full_event_forecast(
            rounds_per_hour=rounds_per_hour)
        obs_vs_theo = self.metric_engine.observed_vs_theoretical()

        base_stake = safe_float(
            self.base_config.get("strategy", {}).get("base_stake", 1.0), 1.0)
        m_safe_def = self._m_safe(self.bankroll, base_stake, 0.02)
        m_safe_base = self._m_safe(self.bankroll, base_stake, 0.05)
        traj = self.metric_engine.composite_trajectory(lookback=100)

        return {
            "round_count": self.round_count,
            "enabled": self.enabled,
            "mode": self.calibrator.mode,
            "warm_start_observed": self.calibrator.warm_start_observed,
            "warm_start_required": self.calibrator.warm_start_required,
            "armed": self.calibrator.mode == "LIVE",
            "posture": self._current_posture(self.csg.fired, self.hsg.fired),
            "csg": self.csg.status(),
            "hsg": self.hsg.status(),
            "metrics": metrics,
            "forecast": forecast,
            "observed_vs_theoretical": obs_vs_theo,
            "research_context": getattr(self, "last_research_snapshot", None),
            "composite_trajectory": traj,
            "bankroll": self.bankroll,
            "m_safe_defensive": m_safe_def,
            "m_safe_baseline": m_safe_base,
            "n_transitions": len(self.transitions),
            "recent_transitions": self.transitions[-5:],
            "active_rate_per_hour": round(rounds_per_hour, 2),
            "total_active_hours": round(
                self.gap_detector._total_active_sec / 3600, 2),
            "n_gaps": len(self.gap_detector.gaps),
            "session_count": self.metric_engine.session_count,
        }

    # ------------------------------------------------------------------
    # Telegram command handlers
    # ------------------------------------------------------------------
    def cmd_status(self):
        return self.snapshot()

    get_status = snapshot
    status = snapshot

    def cmd_csg_release(self):
        if self.csg.manual_release():
            self._notify("csg_manual_release", {})
            return "CSG released manually"
        return "CSG was not fired"

    def cmd_hsg_release(self):
        if self.hsg.manual_release():
            self._notify("hsg_manual_release", {})
            return "HSG released manually"
        return "HSG was not fired"

    def cmd_gateway_reset(self):
        a = self.csg.manual_release()
        b = self.hsg.manual_release()
        self._notify("gateway_reset", {"csg": a, "hsg": b})
        return f"Gateway reset: CSG={a}, HSG={b}"

    def cmd_csg_enable(self, enabled=True):
        self.csg.enabled = bool(enabled)
        if not self.csg.enabled:
            self.csg.manual_release()
        return f"CSG enabled={self.csg.enabled}"

    def cmd_hsg_enable(self, enabled=True):
        self.hsg.enabled = bool(enabled)
        if not self.hsg.enabled:
            self.hsg.manual_release()
        return f"HSG enabled={self.hsg.enabled}"

    def cmd_set_threshold(self, param, value):
        try:
            v = float(value)
        except (TypeError, ValueError):
            return f"Invalid value: {value}"
        targets = {
            "defense_trigger_hours": ("csg", "defense_trigger_hours"),
            "cold_risk_threshold":   ("csg", "cold_risk_threshold"),
            "hot_target_hours":      ("hsg", "hot_target_hours"),
            "hot_risk_threshold":    ("hsg", "hot_risk_threshold"),
            "csg_fire_sigma":        ("csg", "fire_sigma"),
            "hsg_fire_sigma":        ("hsg", "fire_sigma"),
        }
        if param not in targets:
            return f"Unknown parameter: {param}"
        which, attr = targets[param]
        target = self.csg if which == "csg" else self.hsg
        setattr(target, attr, v)
        if attr == "cold_risk_threshold":
            target.base_cold_risk_threshold = v
        if attr == "hot_risk_threshold":
            target.base_hot_risk_threshold = v

        # If parameter affects the fire condition, reset fired state for fresh evaluation
        released = False
        if which == "csg" and self.csg.fired:
            self.csg.manual_release()
            released = True
            self._notify("csg_threshold_rearm", {"param": param, "value": v})
        elif which == "hsg" and self.hsg.fired:
            self.hsg.manual_release()
            released = True
            self._notify("hsg_threshold_rearm", {"param": param, "value": v})

        rel_str = " (gate reset for dynamic re-evaluation)" if released else ""
        return f"{param} set to {v}{rel_str}"

    def cmd_persist(self):
        self.calibrator._save_state()
        self._save_model_state()
        return "State persisted"

    def cmd_reset_calibration(self):
        try:
            if os.path.exists(self.state_path):
                os.rename(self.state_path, self.state_path + ".bak")
            if os.path.exists(self.model_path):
                os.rename(self.model_path, self.model_path + ".bak")
            return "Calibration reset (backups saved)"
        except Exception as e:
            return f"Reset failed: {e}"

    def cmd_force_warm_start(self, rounds=None):
        self.calibrator.mode = "WARM_START"
        if rounds:
            self.calibrator.warm_start_required = int(rounds)
        self.calibrator.warm_start_observed = 0
        return f"WARM_START forced for {self.calibrator.warm_start_required} rounds"


# ============================================================================
# SELF-TEST
# ============================================================================
if __name__ == "__main__":
    print("Adaptive Governor v3 loaded.")
    print("Signal set:")
    print("  Cold: z_p_meso(0.50), z_p_micro(0.20), -z_log_ma_meso(0.20), loss_accel(0.10)")
    print("  Hot:  z_q2_meso(0.50), z_q5_meso(0.30), z_log_ma_meso(0.20)")
    print("  Tail ratio at k=13: 1.0 (geometric)")
    print("  Defense trigger: 66h to class-13")
    print("  Hot trigger: 12h to 3x consecutive 5x")
