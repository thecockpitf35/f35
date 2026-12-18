#!/usr/bin/env python3
"""
network_guardian.py — Multi-Sensor Internet & Datalink Strength Analyzer
for THE COCKPIT Armageddon v15.3.

Monitors 4 orthogonal real-time sensors to prevent hung clicks, stalled rounds,
missed auto-cashouts, or desynced Martingale accounting when internet is slow,
jittery, or unstable:

  1. Target Host TCP/TLS Latency & P95 Jitter + Packet Loss
     (probes actual game_host:port + redundant DNS/upstream 1.1.1.1:443)
  2. Playwright / Live DOM & WebSocket Frame Heartbeat
     (ws_frame_age_ms, dom_lag_ms, bet_button_ready injected by scraper)
  3. FeedReliabilityEngine Ingestion Cadence
     (state == ONLINE/BACKOFF/STALE, last_data_age_sec, gap breaks)
  4. OS Link & Wi-Fi RSSI / NIC Error Deltas
     (psutil + Windows WLAN/netsh fallback when available)

Uses asymmetric hysteresis ("Fast Trip, Slow Recovery"):
  - Escalates to NET_CAUTIOUS or NET_LOCKOUT within 2 degraded ticks (~2s)
    or 1 unconfirmed bet timeout.
  - Requires `recovery_clean_sec` (default 20s) AND `recovery_clean_rounds`
    (default 2 rounds) before clearing back to NET_GREEN.
  - Separates PRE_BET (hard hold — blocks new bets) from IN_FLIGHT_CONFIRMED
    (server-side auto-cashout protects active bet; freezes next sequence step in
    PENDING_RECONCILE until round outcome & balance delta settle on reconnect).
"""

from __future__ import annotations

import json
import math
import os
import platform
import re
import socket
import ssl
import subprocess
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import urlparse

try:
    import psutil  # type: ignore
except Exception:
    psutil = None  # type: ignore


NET_GREEN = "NET_GREEN"
NET_CAUTIOUS = "NET_CAUTIOUS"
NET_LOCKOUT = "NET_LOCKOUT"


@dataclass(frozen=True)
class NetworkSensorThresholds:
    # Sensor 1: TCP/TLS RTT & Jitter
    cautious_rtt_ms: float = 220.0
    lockout_rtt_ms: float = 520.0
    cautious_jitter_p95_ms: float = 80.0
    lockout_jitter_p95_ms: float = 200.0
    cautious_loss_pct: float = 5.0
    lockout_loss_pct: float = 20.0

    # Sensor 2: Browser WS / DOM Heartbeat
    cautious_ws_age_ms: float = 2500.0
    lockout_ws_age_ms: float = 5500.0
    cautious_dom_lag_ms: float = 450.0
    lockout_dom_lag_ms: float = 1200.0

    # Sensor 3: FeedReliabilityEngine Staleness
    cautious_feed_age_sec: float = 18.0
    lockout_feed_age_sec: float = 35.0

    # Sensor 4: OS NIC & Wi-Fi Signal %
    cautious_wifi_pct: float = 45.0
    lockout_wifi_pct: float = 22.0

    # Asymmetric Hysteresis
    trip_ticks: int = 2
    recovery_clean_sec: float = 20.0
    recovery_clean_rounds: int = 2
    probe_interval_sec: float = 1.0
    probe_timeout_sec: float = 1.2


@dataclass
class NetworkHealthSnapshot:
    posture: str = NET_GREEN  # NET_GREEN | NET_CAUTIOUS | NET_LOCKOUT
    score: int = 100          # 0..100 composite signal strength
    live_bets_allowed: bool = True
    shadow_only: bool = False
    pending_reconcile: bool = False
    reason: str = "All datalink sensors nominal"
    culprit_sensor: str = "NONE"

    # Sensor 1 telemetry
    target_host: str = "1.1.1.1"
    target_port: int = 443
    rtt_ms: float = 0.0
    rtt_ewma_ms: float = 0.0
    jitter_p95_ms: float = 0.0
    packet_loss_pct: float = 0.0
    upstream_rtt_ms: float = 0.0

    # Sensor 2 telemetry (Scraper DOM / WS)
    ws_frame_age_ms: float = 0.0
    dom_lag_ms: float = 0.0
    bet_button_ready: bool = True
    browser_probe_age_sec: float = 0.0

    # Sensor 3 telemetry (Feed Engine)
    feed_state: str = "ONLINE"
    feed_age_sec: float = 0.0
    feed_gap_breaks: int = 0

    # Sensor 4 telemetry (OS / Wi-Fi)
    os_link_up: bool = True
    wifi_signal_pct: Optional[float] = None
    interface_name: str = "auto"
    nic_drop_delta: int = 0

    # Hysteresis & recovery telemetry
    degraded_streak: int = 0
    clean_sec: float = 0.0
    clean_sec_required: float = 20.0
    clean_rounds: int = 0
    clean_rounds_required: int = 2
    simulated_degraded: bool = False
    updated_epoch: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, path)


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    k = max(0.0, min(1.0, pct / 100.0)) * (len(s) - 1)
    lo = int(math.floor(k))
    hi = min(len(s) - 1, lo + 1)
    frac = k - lo
    return float(s[lo] * (1.0 - frac) + s[hi] * frac)


def _extract_host_port(target_url_or_host: str, default_port: int = 443) -> Tuple[str, int]:
    raw = (target_url_or_host or "").strip()
    if not raw:
        return "1.1.1.1", default_port
    if "://" in raw:
        u = urlparse(raw)
        host = u.hostname or "1.1.1.1"
        port = int(u.port or (80 if u.scheme == "http" else 443))
        return host, port
    if ":" in raw and raw.count(":") == 1:
        h, p = raw.split(":", 1)
        try:
            return h.strip() or "1.1.1.1", int(p)
        except ValueError:
            return h.strip() or "1.1.1.1", default_port
    return raw, default_port


def probe_tcp_tls_rtt(host: str, port: int = 443, timeout_sec: float = 1.2, use_tls: bool = True) -> Tuple[bool, float]:
    """
    Measure connect (+ optional lightweight TLS handshake) RTT in milliseconds.
    Returns (ok, rtt_ms). Never raises.
    """
    t0 = time.perf_counter()
    sock: Optional[socket.socket] = None
    try:
        sock = socket.create_connection((host, int(port)), timeout=float(timeout_sec))
        if use_tls and int(port) == 443:
            ctx = ssl.create_default_context()
            with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                ssock.settimeout(float(timeout_sec))
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return True, round(elapsed_ms, 2)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return True, round(elapsed_ms, 2)
    except Exception:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return False, round(max(elapsed_ms, timeout_sec * 1000.0), 2)
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def sample_os_link_telemetry(prev_drop_total: Optional[int] = None) -> Tuple[bool, Optional[float], str, int, int]:
    """
    Sample Windows/Linux NIC link-up state, Wi-Fi signal %, interface name, and packet drops.
    Returns (os_link_up, wifi_signal_pct, interface_name, drop_delta, total_drops).
    """
    os_link_up = True
    wifi_pct: Optional[float] = None
    iface_name = "default"
    total_drops = 0
    drop_delta = 0

    if psutil is not None:
        try:
            stats = psutil.net_if_stats()
            active_ifaces = [
                name for name, st in stats.items()
                if st.isup and not name.lower().startswith(("lo", "loopback", "vethernet", "docker"))
            ]
            if stats:
                os_link_up = len(active_ifaces) > 0
            if active_ifaces:
                iface_name = active_ifaces[0]
            counters = psutil.net_io_counters(pernic=False)
            if counters is not None:
                total_drops = int(
                    getattr(counters, "dropin", 0)
                    + getattr(counters, "dropout", 0)
                    + getattr(counters, "errin", 0)
                    + getattr(counters, "errout", 0)
                )
                if prev_drop_total is not None and total_drops >= prev_drop_total:
                    drop_delta = total_drops - prev_drop_total
        except Exception:
            pass

    if platform.system().lower() == "windows":
        try:
            res = subprocess.run(
                ["netsh", "wlan", "show", "interfaces"],
                capture_output=True,
                text=True,
                timeout=0.8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0 and res.stdout:
                m_sig = re.search(r"Signal\s*:\s*(\d+)\s*%", res.stdout, re.IGNORECASE)
                if m_sig:
                    wifi_pct = float(m_sig.group(1))
                m_name = re.search(r"Name\s*:\s*(.+)", res.stdout, re.IGNORECASE)
                if m_name:
                    iface_name = m_name.group(1).strip()
        except Exception:
            pass

    return os_link_up, wifi_pct, iface_name, drop_delta, total_drops


class NetworkGuardian:
    """
    Thread-safe, lock-free-readable 4-sensor internet strength & execution gatekeeper.
    """

    def __init__(
        self,
        target_host: str = "",
        status_path: Optional[str] = None,
        thresholds: Optional[NetworkSensorThresholds] = None,
        enable_active_network_probe: bool = True,
    ) -> None:
        env_target = os.environ.get("COCKPIT_GAME_HOST") or os.environ.get("AVIATOR_GAME_URL") or "1.1.1.1"
        host, port = _extract_host_port(target_host or env_target, 443)
        self.target_host = host
        self.target_port = port
        self.thresholds = thresholds or NetworkSensorThresholds()
        self.status_path = status_path or os.path.join(os.getcwd(), "network_status.json")
        self.enable_active_network_probe = bool(enable_active_network_probe)

        self._lock = threading.RLock()
        self._rtt_window: Deque[float] = deque(maxlen=15)
        self._ok_window: Deque[bool] = deque(maxlen=20)
        self._rtt_ewma: float = 0.0
        self._prev_drops: Optional[int] = None

        # External injected sensor state (from scraper / feed engine)
        self._browser_ws_age_ms: float = 0.0
        self._browser_dom_lag_ms: float = 0.0
        self._browser_btn_ready: bool = True
        self._browser_last_report_ts: float = 0.0

        self._feed_state: str = "ONLINE"
        self._feed_age_sec: float = 0.0
        self._feed_gap_breaks: int = 0
        self._feed_last_report_ts: float = 0.0

        # State machine tracking
        self._posture: str = NET_GREEN
        self._degraded_streak: int = 0
        self._clean_since_ts: Optional[float] = time.time()
        self._clean_rounds_since_trip: int = 0
        self._pending_reconcile: bool = False
        self._in_flight_bet_confirmed: bool = False
        self._simulated_degraded: bool = False
        self._last_write_ts: float = 0.0

        self._snap = NetworkHealthSnapshot(
            target_host=self.target_host,
            target_port=self.target_port,
            clean_sec_required=self.thresholds.recovery_clean_sec,
            clean_rounds_required=self.thresholds.recovery_clean_rounds,
            updated_epoch=time.time(),
        )

        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_evt.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="NetworkGuardianProbe",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def _run_loop(self) -> None:
        while not self._stop_evt.is_set():
            try:
                self.poll_once()
            except Exception:
                pass
            self._stop_evt.wait(self.thresholds.probe_interval_sec)

    # ── External Sensor Hooks (Scraper & Feed Engine) ─────────────────────────
    def report_browser_probe(
        self,
        ws_frame_age_ms: float,
        dom_lag_ms: float,
        bet_button_ready: bool = True,
    ) -> None:
        with self._lock:
            self._browser_ws_age_ms = max(0.0, float(ws_frame_age_ms))
            self._browser_dom_lag_ms = max(0.0, float(dom_lag_ms))
            self._browser_btn_ready = bool(bet_button_ready)
            self._browser_last_report_ts = time.time()

    def report_feed_health(
        self,
        state: str,
        last_data_age_sec: float,
        gap_breaks_in_window: int = 0,
    ) -> None:
        with self._lock:
            self._feed_state = str(state or "ONLINE").upper()
            self._feed_age_sec = max(0.0, float(last_data_age_sec))
            self._feed_gap_breaks = max(0, int(gap_breaks_in_window))
            self._feed_last_report_ts = time.time()

    def notify_round_observed_clean(self) -> None:
        """Called by feed/scraper whenever a live round completes cleanly without gap."""
        with self._lock:
            if self._posture != NET_GREEN:
                self._clean_rounds_since_trip += 1

    def mark_bet_in_flight(self, confirmed: bool) -> None:
        """
        Called around live bet execution:
          - confirmed=True: server confirmed bet + auto-cashout set.
            If net drops mid-round, lock into PENDING_RECONCILE until settled.
          - confirmed=False: bet cleared/settled or not placed.
        """
        with self._lock:
            self._in_flight_bet_confirmed = bool(confirmed)
            if not confirmed:
                self._pending_reconcile = False

    def clear_reconcile_lock(self) -> None:
        with self._lock:
            self._pending_reconcile = False
            self._in_flight_bet_confirmed = False

    def set_simulated_degraded(self, active: bool) -> NetworkHealthSnapshot:
        with self._lock:
            self._simulated_degraded = bool(active)
        return self.poll_once(skip_socket_probe=True)

    def inject_probe_sample(
        self,
        rtt_ms: float,
        ok: bool = True,
        upstream_rtt_ms: Optional[float] = None,
        os_link_up: bool = True,
        wifi_signal_pct: Optional[float] = None,
        nic_drop_delta: int = 0,
        now_ts: Optional[float] = None,
    ) -> NetworkHealthSnapshot:
        """Deterministic hook for unit tests and replay diagnostics."""
        return self._evaluate_sample(
            ok=ok,
            rtt_ms=float(rtt_ms),
            upstream_rtt_ms=float(upstream_rtt_ms if upstream_rtt_ms is not None else rtt_ms),
            os_link_up=bool(os_link_up),
            wifi_signal_pct=wifi_signal_pct,
            interface_name="test-nic",
            nic_drop_delta=int(nic_drop_delta),
            now_ts=now_ts,
        )

    def poll_once(self, skip_socket_probe: bool = False) -> NetworkHealthSnapshot:
        ok = True
        rtt_ms = 24.0
        upstream_ms = 22.0
        if self.enable_active_network_probe and not skip_socket_probe:
            ok, rtt_ms = probe_tcp_tls_rtt(
                self.target_host,
                self.target_port,
                timeout_sec=self.thresholds.probe_timeout_sec,
                use_tls=(self.target_port == 443),
            )
            up_ok, up_rtt = probe_tcp_tls_rtt(
                "1.1.1.1",
                443,
                timeout_sec=self.thresholds.probe_timeout_sec,
                use_tls=True,
            )
            upstream_ms = up_rtt
            if not ok and not up_ok:
                ok = False
        os_up, wifi_pct, iface_name, drop_delta, total_drops = sample_os_link_telemetry(self._prev_drops)
        with self._lock:
            self._prev_drops = total_drops
        return self._evaluate_sample(
            ok=ok,
            rtt_ms=rtt_ms,
            upstream_rtt_ms=upstream_ms,
            os_link_up=os_up,
            wifi_signal_pct=wifi_pct,
            interface_name=iface_name,
            nic_drop_delta=drop_delta,
        )

    def _evaluate_sample(
        self,
        ok: bool,
        rtt_ms: float,
        upstream_rtt_ms: float,
        os_link_up: bool,
        wifi_signal_pct: Optional[float],
        interface_name: str,
        nic_drop_delta: int,
        now_ts: Optional[float] = None,
    ) -> NetworkHealthSnapshot:
        now = float(now_ts if now_ts is not None else time.time())
        thr = self.thresholds

        with self._lock:
            self._ok_window.append(bool(ok))
            if ok:
                self._rtt_window.append(float(rtt_ms))
                if self._rtt_ewma <= 0.0:
                    self._rtt_ewma = float(rtt_ms)
                else:
                    self._rtt_ewma = 0.25 * float(rtt_ms) + 0.75 * self._rtt_ewma

            loss_pct = (
                100.0 * sum(1 for x in self._ok_window if not x) / float(len(self._ok_window))
                if self._ok_window
                else 0.0
            )
            jitter_p95 = 0.0
            if len(self._rtt_window) >= 3:
                diffs = [
                    abs(self._rtt_window[i] - self._rtt_window[i - 1])
                    for i in range(1, len(self._rtt_window))
                ]
                jitter_p95 = _percentile(diffs, 95.0)

            browser_age = (now - self._browser_last_report_ts) if self._browser_last_report_ts > 0 else 0.0
            feed_age = self._feed_age_sec

            # Evaluate instant severity across all 4 sensors
            reasons_lockout: List[str] = []
            reasons_cautious: List[str] = []
            culprit = "NONE"

            if self._simulated_degraded:
                reasons_cautious.append("Simulated weak/unstable datalink active")
                culprit = "SIMULATOR"

            if not os_link_up:
                reasons_lockout.append("OS network adapter offline")
                culprit = "OS_NIC"
            elif wifi_signal_pct is not None and wifi_signal_pct <= thr.lockout_wifi_pct:
                reasons_lockout.append(f"Critical Wi-Fi signal ({wifi_signal_pct:.0f}%)")
                culprit = "WIFI_RSSI"
            elif wifi_signal_pct is not None and wifi_signal_pct <= thr.cautious_wifi_pct:
                reasons_cautious.append(f"Weak Wi-Fi signal ({wifi_signal_pct:.0f}%)")
                culprit = "WIFI_RSSI"

            if not ok or loss_pct >= thr.lockout_loss_pct:
                reasons_lockout.append(f"Packet loss {loss_pct:.0f}% / probe timeout")
                if culprit == "NONE":
                    culprit = "TARGET_RTT"
            elif loss_pct >= thr.cautious_loss_pct:
                reasons_cautious.append(f"Packet loss {loss_pct:.1f}%")
                if culprit == "NONE":
                    culprit = "TARGET_RTT"

            if self._rtt_ewma >= thr.lockout_rtt_ms:
                reasons_lockout.append(f"High target RTT ({self._rtt_ewma:.0f}ms)")
                if culprit == "NONE":
                    culprit = "TARGET_RTT"
            elif self._rtt_ewma >= thr.cautious_rtt_ms or jitter_p95 >= thr.cautious_jitter_p95_ms:
                if jitter_p95 >= thr.lockout_jitter_p95_ms:
                    reasons_lockout.append(f"Severe jitter spike (P95 {jitter_p95:.0f}ms)")
                else:
                    reasons_cautious.append(
                        f"Latency/jitter elevated (RTT {self._rtt_ewma:.0f}ms, P95 jitter {jitter_p95:.0f}ms)"
                    )
                if culprit == "NONE":
                    culprit = "TARGET_RTT"

            if self._browser_last_report_ts > 0:
                if not self._browser_btn_ready:
                    reasons_cautious.append("Site bet controls unavailable/loading")
                    if culprit == "NONE":
                        culprit = "BROWSER_DOM"
                if self._browser_ws_age_ms >= thr.lockout_ws_age_ms or self._browser_dom_lag_ms >= thr.lockout_dom_lag_ms:
                    reasons_lockout.append(
                        f"Browser/WS stall (ws={self._browser_ws_age_ms:.0f}ms, dom={self._browser_dom_lag_ms:.0f}ms)"
                    )
                    if culprit == "NONE":
                        culprit = "BROWSER_DOM"
                elif self._browser_ws_age_ms >= thr.cautious_ws_age_ms or self._browser_dom_lag_ms >= thr.cautious_dom_lag_ms:
                    reasons_cautious.append(
                        f"Browser/WS lag (ws={self._browser_ws_age_ms:.0f}ms, dom={self._browser_dom_lag_ms:.0f}ms)"
                    )
                    if culprit == "NONE":
                        culprit = "BROWSER_DOM"

            if self._feed_last_report_ts > 0:
                if self._feed_state in ("STALE", "BACKOFF") or feed_age >= thr.lockout_feed_age_sec:
                    reasons_lockout.append(f"Feed {self._feed_state} (age={feed_age:.1f}s)")
                    if culprit == "NONE":
                        culprit = "FEED_ENGINE"
                elif feed_age >= thr.cautious_feed_age_sec:
                    reasons_cautious.append(f"Feed cadence slow (age={feed_age:.1f}s)")
                    if culprit == "NONE":
                        culprit = "FEED_ENGINE"

            if nic_drop_delta >= 5:
                reasons_cautious.append(f"NIC packet drops (+{nic_drop_delta})")
                if culprit == "NONE":
                    culprit = "OS_NIC"

            instant_lockout = len(reasons_lockout) > 0
            instant_cautious = len(reasons_cautious) > 0

            # Asymmetric Hysteresis State Machine
            if instant_lockout or instant_cautious:
                self._degraded_streak += 1
                self._clean_since_ts = None
                self._clean_rounds_since_trip = 0
                if instant_lockout and (not os_link_up or not ok or self._degraded_streak >= thr.trip_ticks):
                    self._posture = NET_LOCKOUT
                    if self._in_flight_bet_confirmed:
                        self._pending_reconcile = True
                elif self._degraded_streak >= thr.trip_ticks or self._simulated_degraded:
                    if self._posture != NET_LOCKOUT:
                        self._posture = NET_CAUTIOUS
                    if self._in_flight_bet_confirmed:
                        self._pending_reconcile = True
            else:
                self._degraded_streak = 0
                if self._clean_since_ts is None:
                    self._clean_since_ts = now
                clean_elapsed = now - self._clean_since_ts
                if self._posture != NET_GREEN:
                    if (
                        clean_elapsed >= thr.recovery_clean_sec
                        and self._clean_rounds_since_trip >= thr.recovery_clean_rounds
                        and not self._pending_reconcile
                    ):
                        self._posture = NET_GREEN

            clean_elapsed = (now - self._clean_since_ts) if self._clean_since_ts is not None else 0.0

            # Score computation (0..100)
            score = 100
            if not os_link_up:
                score = 0
            else:
                score -= int(min(40, max(0.0, (self._rtt_ewma - 90.0) / 8.0)))
                score -= int(min(25, max(0.0, (jitter_p95 - 30.0) / 5.0)))
                score -= int(min(40, loss_pct * 2.0))
                if wifi_signal_pct is not None and wifi_signal_pct < 65.0:
                    score -= int(min(25, (65.0 - wifi_signal_pct) * 0.6))
                if self._simulated_degraded:
                    score = min(score, 52)
                if self._posture == NET_LOCKOUT:
                    score = min(score, 35)
                elif self._posture == NET_CAUTIOUS:
                    score = min(score, 68)
            score = max(0, min(100, score))

            live_allowed = (self._posture == NET_GREEN) and (not self._pending_reconcile)
            shadow_only = not live_allowed

            if reasons_lockout:
                reason = " | ".join(reasons_lockout)
            elif reasons_cautious:
                reason = " | ".join(reasons_cautious)
            elif self._pending_reconcile:
                reason = "Awaiting settled round & balance reconciliation before re-arming"
            elif self._posture != NET_GREEN:
                reason = (
                    f"Cooldown recovery: {clean_elapsed:.0f}/{thr.recovery_clean_sec:.0f}s clean, "
                    f"{self._clean_rounds_since_trip}/{thr.recovery_clean_rounds} rounds verified"
                )
            else:
                reason = "All 4 datalink sensors nominal — live execution clear"

            snap = NetworkHealthSnapshot(
                posture=self._posture,
                score=score,
                live_bets_allowed=live_allowed,
                shadow_only=shadow_only,
                pending_reconcile=self._pending_reconcile,
                reason=reason,
                culprit_sensor=culprit,
                target_host=self.target_host,
                target_port=self.target_port,
                rtt_ms=round(float(rtt_ms), 2),
                rtt_ewma_ms=round(float(self._rtt_ewma), 2),
                jitter_p95_ms=round(float(jitter_p95), 2),
                packet_loss_pct=round(float(loss_pct), 2),
                upstream_rtt_ms=round(float(upstream_rtt_ms), 2),
                ws_frame_age_ms=round(float(self._browser_ws_age_ms), 1),
                dom_lag_ms=round(float(self._browser_dom_lag_ms), 1),
                bet_button_ready=self._browser_btn_ready,
                browser_probe_age_sec=round(float(browser_age), 2),
                feed_state=self._feed_state,
                feed_age_sec=round(float(feed_age), 2),
                feed_gap_breaks=self._feed_gap_breaks,
                os_link_up=bool(os_link_up),
                wifi_signal_pct=round(float(wifi_signal_pct), 1) if wifi_signal_pct is not None else None,
                interface_name=interface_name,
                nic_drop_delta=int(nic_drop_delta),
                degraded_streak=int(self._degraded_streak),
                clean_sec=round(float(clean_elapsed), 1),
                clean_sec_required=float(thr.recovery_clean_sec),
                clean_rounds=int(self._clean_rounds_since_trip),
                clean_rounds_required=int(thr.recovery_clean_rounds),
                simulated_degraded=bool(self._simulated_degraded),
                updated_epoch=round(now, 3),
            )
            self._snap = snap

            if now - self._last_write_ts >= 0.9 or self._posture != NET_GREEN:
                try:
                    _atomic_write_json(self.status_path, snap.to_dict())
                    self._last_write_ts = now
                except Exception:
                    pass

            return snap

    def get_snapshot(self) -> NetworkHealthSnapshot:
        with self._lock:
            return self._snap

    def evaluate_execution_gate(
        self,
        is_mid_sequence: bool = False,
        bet_confirmed_in_flight: bool = False,
    ) -> Dict[str, Any]:
        """
        Pre-bet decision gate for AGMEngine / scraper execution.
        Distinguishes PRE_BET (hard hold) vs IN_FLIGHT_CONFIRMED (rely on server 1.95x
        auto-cashout & enter reconciliation lock until settled).
        """
        with self._lock:
            s = self._snap
            if s.posture == NET_GREEN and not s.pending_reconcile:
                return {
                    "allow_live_bet": True,
                    "posture": s.posture,
                    "mode": "LIVE_AUTHORIZED",
                    "shadow_only": False,
                    "reason": s.reason,
                    "score": s.score,
                }
            if bet_confirmed_in_flight:
                return {
                    "allow_live_bet": False,
                    "posture": s.posture,
                    "mode": "IN_FLIGHT_AUTOCASHOUT_WAIT_RECONCILE",
                    "shadow_only": True,
                    "reason": f"Datalink {s.posture} mid-round — relying on server auto-cashout & awaiting reconcile",
                    "score": s.score,
                }
            if is_mid_sequence:
                return {
                    "allow_live_bet": False,
                    "posture": s.posture,
                    "mode": "HOLD_SEQUENCE_NET_CAUTIOUS",
                    "shadow_only": True,
                    "reason": f"Datalink {s.posture} ({s.reason}) — holding next Martingale step to prevent hung bet",
                    "score": s.score,
                }
            return {
                "allow_live_bet": False,
                "posture": s.posture,
                "mode": "HOLD_NEW_ENTRY_NET_CAUTIOUS",
                "shadow_only": True,
                "reason": f"Datalink {s.posture} ({s.reason}) — blocking new live entry (shadow active)",
                "score": s.score,
            }
