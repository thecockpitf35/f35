# -*- coding: utf-8 -*-
"""
Unit tests for the merged scraper_rebuilt stealth & session-lifecycle upgrade.

Pure-stdlib tests (no Playwright/Chromium required) verifying:
  - SessionTelemetry URL redaction, rotation, anomaly & recovery counters
  - SessionManager TTL/round/anomaly expiry, backup-preserving profile rotation,
    fingerprint persistence, and anti-correlation checks
  - fingerprint.py determinism, platform coherence, Nairobi timezone, init script
  - BehaviorRhythm triangular cooldown bounds, micro-sleeps, opt-in skip gating
  - IdleBehavior dormancy during busy windows & clean cancellation
  - scraper_rebuilt.py AST/source safety guarantees (total_bets, ignore_https_errors=False,
    env-gated --no-sandbox, single-writer StripTracker preservation, re-entrancy guards)
"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from behavior_rhythm import BehaviorRhythm
from fingerprint import (
    build_stealth_init_script,
    choose_non_correlated_fingerprint,
    generate_fingerprint,
)
from idle_behavior import IdleBehavior
from session_manager import SessionManager, SessionState
from session_telemetry import SessionTelemetry, redact_url


class TestSessionTelemetry(unittest.TestCase):
    def test_redacts_query_and_fragment(self):
        url = "https://launch.spribegaming.com/aviator?token=SECRET123&user=abc#frag"
        self.assertEqual(redact_url(url), "https://launch.spribegaming.com/aviator")

    def test_records_only_errors_and_redacts_disk_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "telemetry.jsonl")
            tel = SessionTelemetry(path=path)
            tel.start_session("s_test", {"platform": "Win32"})
            tel.record_response(200, "https://ke.sportpesa.com/ok?t=1", "document")
            tel.record_response(302, "https://ke.sportpesa.com/redir?t=2", "document")
            tel.record_response(410, "https://launch.spribegaming.com/aviator?token=SECRETX#h", "document")
            tel.record_response(429, "https://ke.sportpesa.com/api?auth=SECRETY", "xhr")
            tel.record_challenge("cloudflare")
            tel.record_recovery(3, "http_410_repeated")

            self.assertEqual(tel.get_counter("http_200"), 0)
            self.assertEqual(tel.get_counter("http_410"), 1)
            self.assertEqual(tel.get_counter("http_429"), 1)
            self.assertEqual(tel.total_http_anomalies(), 2)
            self.assertEqual(tel.get_counter("challenge"), 1)
            self.assertEqual(tel.get_counter("recovery_L3"), 1)

            raw = Path(path).read_text(encoding="utf-8")
            self.assertNotIn("SECRETX", raw)
            self.assertNotIn("SECRETY", raw)
            self.assertNotIn("#h", raw)

            tel.reset_counter("http_410")
            self.assertEqual(tel.get_counter("http_410"), 0)

    def test_rotates_when_exceeding_max_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "telemetry.jsonl")
            tel = SessionTelemetry(path=path, max_bytes=64_000, backup_count=2)
            tel.start_session("s_rot")
            for i in range(650):
                tel.record_response(410, f"https://example.com/path/{i}/" + ("x" * 90), "xhr")
            self.assertTrue(os.path.exists(path))
            self.assertTrue(os.path.exists(f"{path}.1"))


class TestSessionManager(unittest.TestCase):
    def test_expiry_checks_ttl_rounds_and_anomalies(self):
        now = datetime.now(timezone.utc)
        st = SessionState(
            session_id="s_1",
            started_at=now - timedelta(hours=2),
            ttl_hours=8.0,
            max_rounds=100,
            max_http_anomalies=5,
            rounds_at_start=50,
        )
        self.assertIsNone(st.expired(rounds_seen=120, anomaly_count=2, now=now))
        self.assertIn("ttl_exceeded", st.expired(rounds_seen=60, anomaly_count=0, now=now + timedelta(hours=7)))
        self.assertIn("max_rounds", st.expired(rounds_seen=150, anomaly_count=0, now=now))
        self.assertIn("http_anomalies", st.expired(rounds_seen=60, anomaly_count=5, now=now))

    def test_rotate_profile_preserves_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = os.path.join(tmp, "profile")
            os.makedirs(profile_dir)
            marker = os.path.join(profile_dir, "Cookies")
            Path(marker).write_text("old-session-cookie", encoding="utf-8")

            mgr = SessionManager(profile_dir=profile_dir, ttl_hours=8.0, marker_dir=tmp)
            ok = mgr.rotate_profile(keep_backup=True)
            self.assertTrue(ok)
            self.assertTrue(os.path.isdir(profile_dir))
            self.assertFalse(os.path.exists(marker))
            backup_cookie = os.path.join(tmp, "profile_backup", "Cookies")
            self.assertEqual(Path(backup_cookie).read_text(encoding="utf-8"), "old-session-cookie")

    def test_reset_due_respects_auto_login_and_early_reset_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = os.path.join(tmp, "profile")
            os.makedirs(profile_dir)
            mgr = SessionManager(profile_dir=profile_dir, ttl_hours=8.0, marker_dir=tmp)
            mgr.marker_path.write_text("old", encoding="utf-8")

            old_7h = (datetime.now(timezone.utc) - timedelta(hours=7)).timestamp()
            os.utime(mgr.marker_path, (old_7h, old_7h))
            # Cannot auto-login -> never reset
            self.assertFalse(mgr.reset_due(can_auto_login=False, failed_starts=5))
            # Age 7h < 8h, failed_starts < 3 -> wait
            self.assertFalse(mgr.reset_due(can_auto_login=True, failed_starts=2))
            # Age 7h >= 6h and failed_starts >= 3 -> early reset allowed
            self.assertTrue(mgr.reset_due(can_auto_login=True, failed_starts=3))

    def test_fingerprint_persistence_and_anti_correlation(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = os.path.join(tmp, "profile")
            os.makedirs(profile_dir)
            mgr = SessionManager(profile_dir=profile_dir, ttl_hours=8.0, marker_dir=tmp)
            fp1 = generate_fingerprint(seed="seed_a")
            mgr.new_session(fp1)
            loaded = mgr.load_fingerprint()
            self.assertEqual(loaded, fp1)

            # Identical fingerprint rejected
            self.assertFalse(mgr.should_rotate(fp1, dict(fp1)))
            # Distinct fingerprint accepted
            fp2 = choose_non_correlated_fingerprint(fp1, should_rotate_fn=mgr.should_rotate)
            self.assertTrue(mgr.should_rotate(fp1, fp2))


class TestFingerprint(unittest.TestCase):
    def test_determinism_and_coherence(self):
        fp1 = generate_fingerprint(seed="coherent-seed")
        fp2 = generate_fingerprint(seed="coherent-seed")
        self.assertEqual(fp1, fp2)
        self.assertEqual(fp1["timezone"], "Africa/Nairobi")
        self.assertEqual(fp1["viewport"], fp1["screen"])
        if fp1["platform"] == "MacIntel":
            self.assertIn("Macintosh", fp1["user_agent"])
        else:
            self.assertIn("Windows", fp1["user_agent"])
        script = build_stealth_init_script(fp1)
        self.assertIn("hardwareConcurrency", script)
        self.assertIn(fp1["platform"], script)


class TestBehaviorRhythm(unittest.TestCase):
    def test_bounds_and_opt_in_skip(self):
        br = BehaviorRhythm(seed="rhythm-seed")
        for _ in range(200):
            delay = br.post_crash_delay(3.0)
            self.assertGreaterEqual(delay, 1.5)
            self.assertLessEqual(delay, 9.0)
            gap = br.action_spacing(2.0, 3.6)
            self.assertGreaterEqual(gap, 2.0)
            self.assertLessEqual(gap, 3.6)
            # Disabled skip must always return False
            self.assertFalse(br.should_skip_round(enabled=False))

        sleeps = [br.should_micro_sleep() for _ in range(120)]
        self.assertTrue(any(sleeps))
        dur = br.micro_sleep_seconds()
        self.assertGreaterEqual(dur, 120.0)
        self.assertLessEqual(dur, 1200.0)


class TestIdleBehavior(unittest.IsolatedAsyncioTestCase):
    async def test_skips_when_busy_and_acts_when_idle(self):
        page = MagicMock()
        page.is_closed.return_value = False
        page.viewport_size = {"width": 1600, "height": 900}
        page.mouse = MagicMock()
        page.mouse.move = AsyncMock()
        page.mouse.wheel = AsyncMock()
        page.mouse.click = AsyncMock()

        busy_flag = {"busy": True}
        idle = IdleBehavior(
            page_provider=lambda: page,
            is_busy_cb=lambda: busy_flag["busy"],
            rng=random.Random(1),
            micro_error_enabled=False,
            min_interval_sec=0.05,
            max_interval_sec=0.06,
        )
        self.assertFalse(await idle._perform_once())
        self.assertEqual(idle.actions_performed, 0)
        page.mouse.move.assert_not_awaited()
        page.mouse.wheel.assert_not_awaited()

        busy_flag["busy"] = False
        self.assertTrue(await idle._perform_once())
        self.assertEqual(idle.actions_performed, 1)

        idle.start()
        await asyncio.sleep(0.15)
        await idle.stop()
        self.assertGreaterEqual(idle.actions_performed, 2)


class TestScraperRebuiltMergeContracts(unittest.TestCase):
    def setUp(self):
        self.src = Path("scraper_rebuilt.py").read_text(encoding="utf-8")
        self.tree = ast.parse(self.src)

    def test_syntax_and_security_preservations(self):
        # Security invariants from current scraper MUST remain intact
        self.assertIn("ignore_https_errors=False", self.src)
        self.assertNotIn("ignore_https_errors=True", self.src)
        self.assertIn('os.getenv("SCRAPER_ALLOW_NO_SANDBOX", "").lower() == "true"', self.src)
        self.assertIn("RotatingFileHandler", self.src)

    def test_total_bets_and_single_writer_preserved(self):
        self.assertIn("total_bets=total_bets", self.src)
        self.assertIn("SOLE AUTHORITATIVE ROUND WRITER", self.src)
        self.assertIn("db_manager.ingest_round", self.src)

    def test_required_merged_methods_exist(self):
        cls = next(
            node for node in self.tree.body
            if isinstance(node, ast.ClassDef) and node.name == "AviatorScraper"
        )
        method_names = {
            n.name for n in cls.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        expected = {
            "_act",
            "_log_bad_response",
            "_graded_recovery",
            "_can_auto_login",
            "_session_reset_due",
            "_rotate_profile",
            "_bet_busy",
            "_fingerprint_selfcheck",
            "_fingerprint_drift_check",
            "_warm_session",
            "_is_idle_for_maintenance",
        }
        missing = expected - method_names
        self.assertFalse(missing, f"Missing expected methods on AviatorScraper: {missing}")

    def test_no_double_response_listener(self):
        self.assertIn("if not self._response_context_bound:", self.src)
        self.assertNotIn("self.page.on(\"response\",        self._log_bad_response)", self.src)

    def test_new_config_flags_and_safe_defaults(self):
        for key in (
            '"game_load_timeout"',
            '"session_ttl_hours"',
            '"session_max_rounds"',
            '"session_max_anomalies"',
            '"recovery_max_retries"',
            '"fingerprint_enabled"',
            '"fingerprint_selfcheck"',
            '"fingerprint_drift_check"',
            '"rhythm_jitter_enabled"',
            '"micro_sleep_enabled"',
            '"skip_round_enabled":  False',
            '"idle_behavior_enabled"',
            '"micro_error_enabled": False',
            '"session_warming"',
        ):
            self.assertIn(key, self.src, f"Missing config key/default: {key}")

    def test_reentrancy_and_backup_profile_guard(self):
        self.assertIn("if self._recovery_in_progress:", self.src)
        self.assertIn("keep_backup=True", self.src)


if __name__ == "__main__":
    unittest.main()
