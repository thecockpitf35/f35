# -*- coding: utf-8 -*-
"""
Signal–Hit Timing Calibrator (SHTC)
====================================
Additive intelligence layer: measures rounds from discretionary signal fire
to first crash >= target T (or horizon miss), maintains per-T residual stats,
and emits soft HOLD / ADVANCE advice for hunter/P2 — never aborts P1 ladders.

Episode protocol:
  open  → discretionary signal (hunter / p2_seed / agm_bet log)
  close → first crash >= T within horizon H(T), else MISS at H
  lag e = r_hit - r_signal
  one open episode per (source, T)

Reliability:
  UNRELIABLE if n < n_min OR SE / max(|mean|, 1) > tau
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

# Extended high-tail lanes (parity with chart THRESHOLDS extension)
DEFAULT_TRACKED_T = (2.0, 5.0, 10.0, 20.0, 50.0, 100.0, 200.0, 250.0, 500.0)

DEFAULT_CFG = {
    "enabled": True,
    "shadow_mode": True,
    "n_min": 12,
    "se_mean_tau": 0.85,
    "k_band": 1.0,
    "rolling_window": 200,
    "persist_path": "analysis_report/signal_hit_residuals.jsonl",
    "horizon_cap": 400,
    "horizon_mult_of_mean_gap": 3.0,
    "default_gap_prior": {
        2.0: 2.0,
        5.0: 8.0,
        10.0: 12.0,
        20.0: 35.0,
        50.0: 100.0,
        100.0: 220.0,
        200.0: 450.0,
        250.0: 550.0,
        500.0: 1200.0,
    },
    # Controller: only discretionary paths
    "hold_sources": ["hunter", "p2_seed", "p2h", "dashboard"],
    "advance_sources": ["hunter", "p2h"],
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _median(xs: List[float]) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    n = len(s)
    mid = n // 2
    if n % 2:
        return float(s[mid])
    return 0.5 * (float(s[mid - 1]) + float(s[mid]))


def _mode(xs: List[float]) -> float:
    if not xs:
        return 0.0
    # integer-ish lags: round to nearest int for mode stability
    buckets: Dict[int, int] = {}
    for x in xs:
        k = int(round(float(x)))
        buckets[k] = buckets.get(k, 0) + 1
    best_k = max(buckets.items(), key=lambda kv: (kv[1], -kv[0]))[0]
    return float(best_k)


def _percentile(xs: List[float], p: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    if len(s) == 1:
        return float(s[0])
    p = max(0.0, min(100.0, float(p)))
    idx = (len(s) - 1) * (p / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return float(s[lo])
    w = idx - lo
    return float(s[lo]) * (1.0 - w) + float(s[hi]) * w


@dataclass
class Episode:
    source: str
    target: float
    signal_round: int
    streak: int = 0
    p_hat: float = 0.5
    opened_at: str = field(default_factory=_utc_now)
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ResidualStats:
    target: float
    n: int = 0
    mean: float = 0.0
    median: float = 0.0
    mode: float = 0.0
    variance: float = 0.0
    stdev: float = 0.0
    se: float = 0.0
    p10: float = 0.0
    p90: float = 0.0
    miss_rate: float = 0.0
    status: str = "UNRELIABLE"  # RELIABLE | UNRELIABLE
    hits: int = 0
    misses: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class SignalHitTimingCalibrator:
    """
    Thread-safe residual tracker + soft controller advice.
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = dict(DEFAULT_CFG)
        if config:
            cfg.update(config)
            if isinstance(config.get("default_gap_prior"), dict):
                pri = dict(DEFAULT_CFG["default_gap_prior"])
                pri.update({float(k): float(v) for k, v in config["default_gap_prior"].items()})
                cfg["default_gap_prior"] = pri
        self.cfg = cfg
        self.enabled = bool(cfg.get("enabled", True))
        self.shadow_mode = bool(cfg.get("shadow_mode", True))
        self._lock = threading.RLock()
        # open episodes keyed by (source, target)
        self._open: Dict[Tuple[str, float], Episode] = {}
        # rolling lags (hits only for lag distribution) and outcomes
        win = int(cfg.get("rolling_window", 200) or 200)
        self._lags: Dict[float, Deque[float]] = defaultdict(lambda: deque(maxlen=win))
        self._outcomes: Dict[float, Deque[int]] = defaultdict(lambda: deque(maxlen=win))  # 1 hit 0 miss
        self._last_hit_round: Dict[float, int] = {}
        self._current_round = 0
        self._persist_path = str(cfg.get("persist_path") or DEFAULT_CFG["persist_path"])
        self._stats_cache: Dict[float, ResidualStats] = {}
        self._last_advice: Dict[str, Any] = {"action": "NOMINAL", "shadow": True, "reasons": []}
        # ensure dir
        try:
            d = os.path.dirname(self._persist_path)
            if d:
                os.makedirs(d, exist_ok=True)
        except Exception:
            pass

    # ------------------------------------------------------------------ utils
    def _horizon(self, T: float) -> int:
        prior = float((self.cfg.get("default_gap_prior") or {}).get(float(T), 50.0) or 50.0)
        # if we have empirical mean lag, prefer 3x that
        st = self.stats_for(float(T))
        base = prior
        if st.n >= 5 and st.mean > 0:
            base = max(prior * 0.5, st.mean)
        mult = float(self.cfg.get("horizon_mult_of_mean_gap", 3.0) or 3.0)
        cap = int(self.cfg.get("horizon_cap", 400) or 400)
        return max(5, min(cap, int(math.ceil(base * mult))))

    def _persist(self, row: Dict[str, Any]) -> None:
        path = self._persist_path
        try:
            d = os.path.dirname(path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            # UI / bot must not crash on file errors
            pass

    # ------------------------------------------------------------------ episodes
    def open_episode(
        self,
        source: str,
        target: float,
        round_no: int,
        streak: int = 0,
        p_hat: float = 0.5,
        meta: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Open one episode per (source, T). Returns True if opened."""
        if not self.enabled:
            return False
        src = str(source or "unknown").lower()
        T = float(target)
        r = int(round_no)
        key = (src, T)
        with self._lock:
            if key in self._open:
                return False
            ep = Episode(
                source=src,
                target=T,
                signal_round=r,
                streak=int(streak or 0),
                p_hat=float(p_hat or 0.5),
                meta=dict(meta or {}),
            )
            self._open[key] = ep
            self._current_round = max(self._current_round, r)
        return True

    def observe_crash(self, crash: float, round_no: int) -> List[Dict[str, Any]]:
        """
        Close episodes on hit (crash >= T) or horizon miss.
        Returns list of resolved residual records.
        """
        if not self.enabled:
            return []
        c = float(crash or 0.0)
        r = int(round_no or 0)
        resolved: List[Dict[str, Any]] = []
        with self._lock:
            self._current_round = max(self._current_round, r)
            # track last hit rounds for live dry
            for T in DEFAULT_TRACKED_T:
                if c >= float(T):
                    self._last_hit_round[float(T)] = r
            dead: List[Tuple[str, float]] = []
            for key, ep in list(self._open.items()):
                T = float(ep.target)
                H = self._horizon(T)
                lag_so_far = r - int(ep.signal_round)
                hit = c >= T
                miss = (not hit) and lag_so_far >= H
                if not hit and not miss:
                    continue
                if hit:
                    e = float(max(0, lag_so_far))
                    self._lags[T].append(e)
                    self._outcomes[T].append(1)
                    miss_flag = False
                else:
                    e = float(H)
                    self._outcomes[T].append(0)
                    # do not push lag for pure miss into lag dist (optional: push H as censored)
                    # we record censored lag for completeness in jsonl only
                    miss_flag = True
                rec = {
                    "ts": _utc_now(),
                    "source": ep.source,
                    "target": T,
                    "signal_round": ep.signal_round,
                    "hit_round": r if hit else None,
                    "lag": e,
                    "miss": miss_flag,
                    "crash": c,
                    "streak": ep.streak,
                    "p_hat": ep.p_hat,
                    "horizon": H,
                    "meta": ep.meta,
                }
                resolved.append(rec)
                dead.append(key)
                # refresh stats cache for T
                self._stats_cache[T] = self._compute_stats(T)
            for key in dead:
                self._open.pop(key, None)
        for rec in resolved:
            self._persist(rec)
        return resolved

    # ------------------------------------------------------------------ bootstrap (dashboard / offline)
    def bootstrap_from_crashes(
        self,
        crashes: List[float],
        targets: Optional[List[float]] = None,
        max_samples_per_t: int = 500,
    ) -> Dict[str, int]:
        """
        Populate residual lag distributions from inter-hit gaps in a crash series.

        For each target T, the gap (in rounds) between consecutive crashes >= T
        is treated as a completed "renewal lag" sample. This fills the dashboard
        table without requiring a separate betting_manager process to open episodes.

        Also sets live_dry / last_hit_round from the series tail.
        Does not wipe signal-sourced samples already present unless empty for that T.
        """
        if not self.enabled or not crashes:
            return {}
        ts = [float(t) for t in (targets or list(DEFAULT_TRACKED_T))]
        counts: Dict[str, int] = {}
        n = len(crashes)
        with self._lock:
            self._current_round = max(self._current_round, n)
            for T in ts:
                hit_idx: List[int] = []
                for i, c in enumerate(crashes):
                    try:
                        cv = float(c)
                    except Exception:
                        continue
                    if cv >= T:
                        hit_idx.append(i)
                if not hit_idx:
                    counts[str(T)] = 0
                    continue
                # live dry = rounds after last hit
                self._last_hit_round[T] = hit_idx[-1] + 1  # 1-based-ish display index
                # Only seed lags if this T has few signal samples yet
                existing = len(self._lags.get(T) or [])
                if existing >= max(20, max_samples_per_t // 10):
                    counts[str(T)] = existing
                    self._stats_cache[T] = self._compute_stats(T)
                    continue
                gaps: List[float] = []
                for a, b in zip(hit_idx, hit_idx[1:]):
                    g = float(b - a)
                    if g > 0:
                        gaps.append(g)
                # Keep most recent window
                if len(gaps) > max_samples_per_t:
                    gaps = gaps[-max_samples_per_t:]
                # Replace bootstrap portion: clear if was empty or mostly bootstrap
                dq = self._lags[T]
                oq = self._outcomes[T]
                # If no prior samples, fill entirely from gaps
                if existing == 0:
                    dq.clear()
                    oq.clear()
                    for g in gaps:
                        dq.append(g)
                        oq.append(1)
                else:
                    # merge: append only new-style if deque short
                    need = max_samples_per_t - existing
                    for g in gaps[-need:]:
                        dq.append(g)
                        oq.append(1)
                self._stats_cache[T] = self._compute_stats(T)
                counts[str(T)] = len(self._lags.get(T) or [])
        return counts

    def load_persisted(self, path: Optional[str] = None) -> int:
        """Load prior residual rows from jsonl into rolling windows. Returns rows loaded."""
        p = path or self._persist_path
        if not p or not os.path.isfile(p):
            return 0
        loaded = 0
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        o = json.loads(line)
                    except Exception:
                        continue
                    T = float(o.get("target") or 0)
                    if T <= 0:
                        continue
                    miss = bool(o.get("miss"))
                    lag = o.get("lag")
                    with self._lock:
                        if not miss and lag is not None:
                            try:
                                self._lags[T].append(float(lag))
                                self._outcomes[T].append(1)
                            except Exception:
                                pass
                        else:
                            self._outcomes[T].append(0)
                        if o.get("hit_round") is not None:
                            try:
                                self._last_hit_round[T] = int(o["hit_round"])
                            except Exception:
                                pass
                    loaded += 1
            with self._lock:
                for T in list(self._lags.keys()):
                    self._stats_cache[float(T)] = self._compute_stats(float(T))
        except Exception:
            return loaded
        return loaded

    # ------------------------------------------------------------------ stats
    def _compute_stats(self, T: float) -> ResidualStats:
        T = float(T)
        lags = list(self._lags.get(T) or [])
        outs = list(self._outcomes.get(T) or [])
        n_out = len(outs)
        hits = sum(1 for x in outs if x == 1)
        misses = n_out - hits
        miss_rate = (misses / n_out) if n_out else 0.0
        n = len(lags)
        if n <= 0:
            return ResidualStats(target=T, n=0, miss_rate=miss_rate, hits=hits, misses=misses, status="UNRELIABLE")
        mean = sum(lags) / n
        var = sum((x - mean) ** 2 for x in lags) / n
        sd = math.sqrt(var)
        se = sd / math.sqrt(n) if n > 0 else 0.0
        n_min = int(self.cfg.get("n_min", 12) or 12)
        tau = float(self.cfg.get("se_mean_tau", 0.85) or 0.85)
        ratio = se / max(abs(mean), 1.0)
        status = "RELIABLE" if (n >= n_min and ratio <= tau) else "UNRELIABLE"
        return ResidualStats(
            target=T,
            n=n,
            mean=round(mean, 4),
            median=round(_median(lags), 4),
            mode=round(_mode(lags), 4),
            variance=round(var, 4),
            stdev=round(sd, 4),
            se=round(se, 4),
            p10=round(_percentile(lags, 10), 4),
            p90=round(_percentile(lags, 90), 4),
            miss_rate=round(miss_rate, 4),
            status=status,
            hits=hits,
            misses=misses,
        )

    def stats_for(self, T: float) -> ResidualStats:
        T = float(T)
        with self._lock:
            if T in self._stats_cache and (self._lags.get(T) is not None):
                # recompute cheaply when needed
                st = self._compute_stats(T)
                self._stats_cache[T] = st
                return st
            st = self._compute_stats(T)
            self._stats_cache[T] = st
            return st

    def all_stats(self, targets: Optional[List[float]] = None) -> List[ResidualStats]:
        ts = targets or list(DEFAULT_TRACKED_T)
        return [self.stats_for(float(t)) for t in ts]

    def live_dry(self, T: float, round_no: Optional[int] = None) -> int:
        """Rounds since last crash >= T."""
        T = float(T)
        with self._lock:
            r = int(round_no if round_no is not None else self._current_round)
            last = self._last_hit_round.get(T)
            if last is None:
                return 0
            return max(0, r - int(last))

    # ------------------------------------------------------------------ controller
    def advice(
        self,
        source: str,
        target: float,
        round_no: Optional[int] = None,
        geo_overdue: bool = False,
    ) -> Dict[str, Any]:
        """
        Soft controller for discretionary entries only.
        HOLD if live_dry << mean - k*SD and RELIABLE
        ADVANCE if live_dry >> mean + k*SD and geo_overdue and RELIABLE
        Never touches P1 ladder / M / purse (caller enforces).
        """
        src = str(source or "").lower()
        T = float(target)
        st = self.stats_for(T)
        dry = self.live_dry(T, round_no)
        k = float(self.cfg.get("k_band", 1.0) or 1.0)
        out: Dict[str, Any] = {
            "action": "NOMINAL",
            "shadow": bool(self.shadow_mode),
            "source": src,
            "target": T,
            "live_dry": dry,
            "stats": st.to_dict(),
            "reasons": [],
            "score_bias": 0.0,  # additive soft bias for hunter score
        }
        if not self.enabled:
            out["reasons"].append("shtc_disabled")
            self._last_advice = out
            return out
        if st.status != "RELIABLE":
            out["reasons"].append(f"UNRELIABLE n={st.n} se/mean={st.se / max(abs(st.mean), 1.0):.3f}")
            self._last_advice = out
            return out

        lo = st.mean - k * st.stdev
        hi = st.mean + k * st.stdev
        hold_sources = [str(x).lower() for x in (self.cfg.get("hold_sources") or [])]
        adv_sources = [str(x).lower() for x in (self.cfg.get("advance_sources") or [])]

        if src in hold_sources and dry < lo and st.mean > 0:
            out["action"] = "HOLD"
            out["reasons"].append(f"live_dry={dry} < mean-k*sd={lo:.1f}")
            out["score_bias"] = -0.08
        elif src in adv_sources and dry > hi and geo_overdue:
            out["action"] = "ADVANCE"
            out["reasons"].append(f"live_dry={dry} > mean+k*sd={hi:.1f} geo_overdue")
            out["score_bias"] = 0.06
        else:
            out["reasons"].append("within_band")

        self._last_advice = out
        return out

    def dashboard_rows(self, targets: Optional[List[float]] = None) -> List[Dict[str, Any]]:
        """Compact rows for UI."""
        rows = []
        for st in self.all_stats(targets):
            dry = self.live_dry(st.target)
            rows.append({
                "T": st.target,
                "n": st.n,
                "mean": st.mean,
                "median": st.median,
                "mode": st.mode,
                "sd": st.stdev,
                "se": st.se,
                "p10": st.p10,
                "p90": st.p90,
                "miss_rate": st.miss_rate,
                "status": st.status,
                "live_dry": dry,
            })
        return rows

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            open_n = len(self._open)
        return {
            "enabled": self.enabled,
            "shadow_mode": self.shadow_mode,
            "open_episodes": open_n,
            "last_advice": self._last_advice,
            "rows": self.dashboard_rows(),
        }


# Module-level singleton for dashboard + manager hooks
_global_shtc: Optional[SignalHitTimingCalibrator] = None
_global_lock = threading.Lock()


def get_shtc(config: Optional[Dict[str, Any]] = None) -> SignalHitTimingCalibrator:
    global _global_shtc
    with _global_lock:
        if _global_shtc is None:
            _global_shtc = SignalHitTimingCalibrator(config=config)
            try:
                n = _global_shtc.load_persisted()
                if n:
                    pass  # residuals restored from disk
            except Exception:
                pass
        return _global_shtc
