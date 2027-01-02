# -*- coding: utf-8 -*-
"""
Standalone unit tests for browser self-healing recovery supervisor and
SportPesa post-Play automated login flow.

Executes the real AviatorScraper methods directly on lightweight stubs via AST
extraction (no Playwright, Chromium, or Flask required).
"""
from __future__ import annotations

import ast
import asyncio
import os
import random
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch


def _load_scraper_probe():
    src = Path("scraper_rebuilt.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    cls_node = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "AviatorScraper"
    )
    wanted = {
        "_is_target_closed_error",
        "_is_context_alive",
        "_has_unresolved_sequence_or_bets",
        "_pause_betting_for_recovery",
        "release_recovery_hold",
        "_should_hold_betting_after_recovery",
        "_on_context_closed",
        "_on_page_closed",
        "_on_page_crashed",
        "_bind_browser_events",
        "_is_browser_responsive",
        "_get_recovery_lock",
        "_relaunch_browser",
        "_request_recovery",
        "_force_reload",
        "_graded_recovery",
        "_recreate_page",
        "_is_login_in_progress",
        "_fill_login_field",
        "_attempt_form_login",
        "_can_auto_login",
    }
    methods = [
        n for n in cls_node.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in wanted
    ]
    mod_ns = {
        "asyncio": asyncio,
        "datetime": datetime,
        "os": os,
        "random": random,
        "time": time,
        "PROJECT_ROOT": Path("."),
        "logger": MagicMock(),
        "Stealth": MagicMock,
        "CFG": {
            "game_url": "https://ke.sportpesa.com/en/casino/aviator",
            "reload_cmd_timeout": 5.0,
            "recovery_max_retries": 3,
            "recovery_confirm_rounds": 2,
            "rhythm_jitter_enabled": False,
            "apply_playwright_stealth": False,
        },
    }
    wrapper = ast.Module(
        body=[ast.ClassDef(name="_Probe", bases=[], keywords=[], body=methods, decorator_list=[])],
        type_ignores=[],
    )
    ast.fix_missing_locations(wrapper)
    exec(compile(wrapper, "scraper_recovery_probe", "exec"), mod_ns)
    return mod_ns["_Probe"], src


class TestBrowserRecoverySupervisor(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.Probe, cls.src = _load_scraper_probe()

    def _make_stub(self):
        obj = self.Probe()
        obj._running = True
        obj._reloading = False
        obj._recovery_in_progress = False
        obj._recovery_lock = None
        obj._recently_reloaded = False
        obj._reload_time = None
        obj._last_reload_completed_time = None
        obj._last_recovery_ts = 0.0
        obj._recovery_retries = 0
        obj._browser_closed_event = False
        obj._intentional_page_close = False
        obj._browser_relaunch_count = 0
        obj._last_browser_relaunch_ts = 0.0
        obj._recovery_paused_betting = False
        obj._recovery_pause_reason = ""
        obj._recovery_confirm_rounds = 0
        obj._recovery_confirm_rounds_required = 2
        obj._recovery_interrupted_seq = False
        obj._recovery_interrupted_seq_alerted = False
        obj._recovery_hold_waiting_logged = False
        obj._login_submits = 0
        obj._login_alert_sent = False
        obj._last_login_attempt = None
        obj._load_error = None
        obj._load_error_url = None
        obj._close_context_bound = False
        obj._ws_context_bound = False
        obj._response_context_bound = False
        obj.round_active = False
        obj._round_ended = True
        obj.ws_connected = False
        obj.ws_tracker = {}
        obj.game_frame = None
        obj.telemetry = MagicMock()
        obj.betting_manager = MagicMock()
        obj.betting_manager.engine = MagicMock(active_bet_sequence=False, martingale_step=0)
        obj.betting_manager.send_telegram_alert = AsyncMock()
        obj._record_lost_round = MagicMock()
        obj._recover_missed_rounds = AsyncMock()
        obj._bet_busy = lambda: False
        obj._rotate_profile = MagicMock()
        obj._close_browser_resources = AsyncMock()
        obj._init_browser = AsyncMock(return_value=True)
        obj._ensure_game_ready = AsyncMock(return_value=False)
        obj._recreate_page = AsyncMock()

        async def _act(_label, fn):
            return await fn()

        obj._act = _act
        obj._spawned = []

        def _spawn(coro):
            task = asyncio.create_task(coro)
            obj._spawned.append(task)
            return task

        obj._spawn_background = _spawn
        obj.context = MagicMock()
        obj.context.pages = [MagicMock()]
        obj.context.browser = MagicMock()
        obj.context.browser.is_connected.return_value = True
        obj.page = MagicMock()
        obj.page.is_closed.return_value = False
        obj.page.reload = AsyncMock()
        obj.page.frames = []
        return obj

    async def asyncTearDown(self):
        pass

    async def test_dead_non_none_context_relaunches_preserving_profile(self):
        obj = self._make_stub()
        # Simulate closed browser where self.context is STILL a truthy dead handle!
        obj.context.browser.is_connected.return_value = False
        obj._reload_time = datetime.now()  # even inside 55s soft rate-limit window!

        ok = await obj._force_reload(reason="health_monitor_stall")
        await asyncio.gather(*obj._spawned, return_exceptions=True)

        self.assertTrue(ok)
        obj._recreate_page.assert_not_awaited()
        obj._close_browser_resources.assert_awaited_once()
        obj._init_browser.assert_awaited_once_with(fresh=False)
        obj._rotate_profile.assert_not_called()
        self.assertTrue(obj._recovery_paused_betting)

    async def test_l2_target_closed_error_escalates_to_l3_relaunch(self):
        obj = self._make_stub()
        obj.page.reload = AsyncMock(side_effect=RuntimeError("render stall"))
        obj._recreate_page = AsyncMock(
            side_effect=RuntimeError("Target page, context or browser has been closed")
        )

        ok = await obj._force_reload(reason="stall")
        await asyncio.gather(*obj._spawned, return_exceptions=True)

        self.assertTrue(ok)
        obj._recreate_page.assert_awaited_once()
        obj._close_browser_resources.assert_awaited_once()
        obj._init_browser.assert_awaited_once_with(fresh=False)

    async def test_single_owner_prevents_concurrent_graded_recovery(self):
        obj = self._make_stub()
        obj._reloading = True
        ok = await obj._graded_recovery(3, "http_410_document")
        self.assertFalse(ok)
        obj._init_browser.assert_not_awaited()

    async def test_context_close_event_schedules_relaunch_and_holds_interrupted_martingale(self):
        obj = self._make_stub()
        obj.betting_manager.engine.active_bet_sequence = True
        obj.betting_manager.engine.martingale_step = 4

        obj._on_context_closed()
        self.assertFalse(obj._is_context_alive())
        await asyncio.gather(*obj._spawned, return_exceptions=True)

        obj._init_browser.assert_awaited_once_with(fresh=False)
        obj.betting_manager.send_telegram_alert.assert_awaited()
        # Even after 2+ fresh rounds, interrupted martingale stays held for operator verification.
        obj._browser_closed_event = False
        obj.context.browser.is_connected.return_value = True
        obj.ws_connected = True
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))

    async def test_recovery_gate_releases_after_two_fresh_rounds_when_no_seq(self):
        obj = self._make_stub()
        obj._pause_betting_for_recovery("browser_context_closed")
        obj.ws_connected = True
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))  # 1/2
        self.assertFalse(obj._should_hold_betting_after_recovery(is_live_round=True))  # 2/2 -> release
        await asyncio.gather(*obj._spawned, return_exceptions=True)
        self.assertFalse(obj._recovery_paused_betting)

    async def test_intentional_page_close_does_not_trigger_recovery(self):
        obj = self._make_stub()
        obj._intentional_page_close = True
        obj._on_page_closed()
        self.assertEqual(obj._spawned, [])

    async def test_soft_reload_still_rate_limited_when_context_alive(self):
        obj = self._make_stub()
        obj._reload_time = datetime.now()
        ok = await obj._force_reload(reason="soft_stall", manual=False)
        self.assertFalse(ok)
        obj.page.reload.assert_not_awaited()

    async def test_manual_reload_bypasses_soft_rate_limit(self):
        obj = self._make_stub()
        obj._reload_time = datetime.now()
        obj._ensure_game_ready = AsyncMock(return_value=True)
        ok = await obj._force_reload(reason="manual", manual=True)
        await asyncio.gather(*obj._spawned, return_exceptions=True)
        self.assertTrue(ok)
        obj.page.reload.assert_awaited_once()

    def test_heartbeat_actively_recovers_and_launcher_restarts_scraper_only(self):
        self.assertIn("heartbeat_browser_closed", self.src)
        self.assertIn("self._request_recovery(", self.src)
        launcher_src = Path("cockpit_launcher.py").read_text(encoding="utf-8")
        self.assertIn("F35_SCRAPER_MAX_RESTARTS", launcher_src)
        self.assertIn("Restarting scraper only in", launcher_src)

    async def test_interrupted_sequence_hold_auto_releases_once_cleared(self):
        obj = self._make_stub()
        obj.betting_manager.engine.active_bet_sequence = True
        obj.betting_manager.engine.martingale_step = 3
        obj.betting_manager._p1_bet_active = False
        obj.betting_manager._p1_unknown_order = False
        obj.betting_manager._p2_unknown_order = False
        obj.betting_manager._p2_bet_active = False
        obj.betting_manager.sec_state = "IDLE"

        obj._pause_betting_for_recovery("browser_context_closed")
        obj.ws_connected = True
        # While sequence is unresolved, hold stays active across many fresh rounds.
        for _ in range(10):
            self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))
        self.assertTrue(obj._recovery_paused_betting)
        self.assertTrue(obj._recovery_interrupted_seq)

        # Once the sequence clears (e.g. open bet settles on forwarded live round), hold auto-releases!
        obj.betting_manager.engine.active_bet_sequence = False
        obj.betting_manager.engine.martingale_step = 0
        self.assertFalse(obj._should_hold_betting_after_recovery(is_live_round=True))
        await asyncio.gather(*obj._spawned, return_exceptions=True)
        self.assertFalse(obj._recovery_paused_betting)
        self.assertFalse(obj._recovery_interrupted_seq)
        self.assertFalse(obj._recovery_interrupted_seq_alerted)

    async def test_interrupted_sequence_hold_respects_pending_open_bets(self):
        obj = self._make_stub()
        obj.betting_manager.sec_state = "BET_1_PENDING"
        obj._pause_betting_for_recovery("page_crashed")
        obj.ws_connected = True
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))
        # Clearing pending bet releases on next live round.
        obj.betting_manager.sec_state = "COMPLETED"
        self.assertFalse(obj._should_hold_betting_after_recovery(is_live_round=True))
        await asyncio.gather(*obj._spawned, return_exceptions=True)
        self.assertFalse(obj._recovery_paused_betting)

    async def test_release_recovery_hold_force_and_readiness(self):
        obj = self._make_stub()
        obj.betting_manager.engine.active_bet_sequence = True
        obj.betting_manager.engine.martingale_step = 5
        obj._pause_betting_for_recovery("browser_context_closed")
        obj.ws_connected = False
        # Without force, refuses when stream is not live.
        self.assertFalse(obj.release_recovery_hold(reason="test", force=False))
        self.assertTrue(obj._recovery_paused_betting)
        # Operator force-release clears all hold flags.
        self.assertTrue(obj.release_recovery_hold(reason="telegram:/run", force=True))
        self.assertFalse(obj._recovery_paused_betting)
        self.assertFalse(obj._recovery_interrupted_seq)
        self.assertFalse(obj._recovery_interrupted_seq_alerted)
        self.assertEqual(obj._recovery_confirm_rounds, 0)
        # Calling again returns False when already clear.
        self.assertFalse(obj.release_recovery_hold(reason="telegram:/run", force=True))

    async def test_closed_tab_mid_sequence_still_engages_safety_hold(self):
        # 1) Real _on_page_closed handler
        obj = self._make_stub()
        obj.betting_manager.engine.active_bet_sequence = True
        obj.betting_manager.engine.martingale_step = 2
        obj._on_page_closed()
        await asyncio.gather(*obj._spawned, return_exceptions=True)
        self.assertTrue(obj._recovery_paused_betting)
        self.assertTrue(obj._recovery_interrupted_seq)
        obj.ws_connected = True
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))

        # 2) Even if a caller explicitly passes announce=False, sequence hold is still set!
        obj2 = self._make_stub()
        obj2.betting_manager.engine.active_bet_sequence = True
        obj2.betting_manager.engine.martingale_step = 2
        obj2._pause_betting_for_recovery("page_closed_unexpectedly", announce=False)
        obj2.ws_connected = True
        self.assertTrue(obj2._recovery_interrupted_seq)
        self.assertFalse(obj2._recovery_interrupted_seq_alerted)
        self.assertTrue(obj2._should_hold_betting_after_recovery(is_live_round=True))
        self.assertTrue(obj2._should_hold_betting_after_recovery(is_live_round=True))
        self.assertTrue(obj2._should_hold_betting_after_recovery(is_live_round=True))

    def test_live_rounds_forwarded_during_hold_and_catchup_still_skipped(self):
        tree = ast.parse(self.src)
        handle_calls_if = []
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                test_src = ast.unparse(node.test)
                body_src = ast.unparse(node)
                if "handle_round_end(" in body_src and "self.betting_manager" in test_src:
                    # Only inspect the tightest enclosing `if` around handle_round_end
                    if len(node.body) <= 5:
                        handle_calls_if.append(test_src)
        self.assertGreaterEqual(len(handle_calls_if), 2, f"Expected >=2 handle_round_end gates, got {handle_calls_if}")
        for cond in handle_calls_if:
            self.assertNotIn("_should_hold_betting_after_recovery", cond)
        self.assertTrue(any("not is_catchup" in c for c in handle_calls_if))

    def test_betting_manager_hold_gate_and_resume_commands(self):
        bm_src = Path("betting_manager.py").read_text(encoding="utf-8")
        tree = ast.parse(bm_src)
        cls_node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BettingManager")
        fn = next(
            n for n in cls_node.body
            if isinstance(n, ast.FunctionDef) and n.name == "_is_recovery_bet_hold_active"
        )
        ns = {}
        wrapper = ast.Module(body=[fn], type_ignores=[])
        ast.fix_missing_locations(wrapper)
        exec(compile(wrapper, "bm_hold_probe", "exec"), ns)
        check = ns["_is_recovery_bet_hold_active"]

        # None & MagicMock must never falsely trigger hold!
        self.assertFalse(check(MagicMock(scraper=None)))
        self.assertFalse(check(MagicMock(scraper=MagicMock())))
        # Explicit False flags -> not held
        s_clear = MagicMock(
            _recovery_paused_betting=False,
            _recovery_interrupted_seq=False,
            _reloading=False,
            _recovery_in_progress=False,
        )
        self.assertFalse(check(MagicMock(scraper=s_clear)))
        # Any explicit True flag -> held
        for flag in ("_recovery_paused_betting", "_recovery_interrupted_seq", "_reloading", "_recovery_in_progress"):
            kwargs = {
                "_recovery_paused_betting": False,
                "_recovery_interrupted_seq": False,
                "_reloading": False,
                "_recovery_in_progress": False,
            }
            kwargs[flag] = True
            self.assertTrue(check(MagicMock(scraper=MagicMock(**kwargs))), flag)

        # Verify handle_round_end suppresses new live/simulated bets & P2-Hunter during recovery hold
        self.assertIn('global_blocks.append("recovery_hold_active")', bm_src)
        self.assertIn("is_betting_active = self.auto_bet_enabled and mode == \"RUNNING\" and not recovery_hold_active", bm_src)
        self.assertIn("elif not recovery_hold_active:", bm_src)
        self.assertIn("if secondary_action != \"BET\" and is_betting_active and not rejoin_triggered_this_round:", bm_src)
        # Verify operator resume commands release recovery hold
        self.assertGreaterEqual(bm_src.count("release_recovery_hold("), 3)

    async def test_scraper_delegates_to_rejoin_manager_without_duplicate_alert(self):
        obj = self._make_stub()
        obj.betting_manager.is_recovery_rejoin_active = MagicMock(return_value=True)
        obj.betting_manager.notify_recovery_interruption = MagicMock(return_value=True)
        obj._pause_betting_for_recovery("page_closed_unexpectedly", announce=True)
        obj.betting_manager.notify_recovery_interruption.assert_called_once_with(
            reason="page_closed_unexpectedly"
        )
        # Rejoin manager sent its own alert, so scraper must not send a duplicate generic hold alert.
        obj.betting_manager.send_telegram_alert.assert_not_awaited()
        # Scraper keeps hold active while rejoin wait is active even if engine is parked.
        obj.betting_manager.engine.active_bet_sequence = False
        obj.betting_manager.engine.martingale_step = 0
        obj.ws_connected = True
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))
        self.assertTrue(obj._should_hold_betting_after_recovery(is_live_round=True))


class TestPostPlayLoginFlow(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.Probe, cls.src = _load_scraper_probe()

    def _make_stub(self):
        obj = self.Probe()
        obj._last_login_attempt = None
        obj._login_submits = 0
        obj._login_alert_sent = False
        obj.page = MagicMock()
        obj.page.is_closed.return_value = False
        obj.page.url = "https://ke.sportpesa.com/en/casino/aviator"
        obj.page.frames = []
        obj.page.query_selector = AsyncMock(return_value=None)
        obj.page.query_selector_all = AsyncMock(return_value=[])

        async def _act(_label, fn):
            return await fn()

        obj._act = _act
        return obj

    def _make_input(self, drop_type_chars: bool = False):
        el = MagicMock()
        el.state = {"value": ""}
        el.is_visible = AsyncMock(return_value=True)
        el.click = AsyncMock()

        async def _fill(v):
            el.state["value"] = v

        async def _type(v, delay=0):
            # Simulate React dropping first char occasionally when drop_type_chars=True
            el.state["value"] = v[1:] if drop_type_chars else v

        async def _input_value():
            return el.state["value"]

        el.fill = AsyncMock(side_effect=_fill)
        el.type = AsyncMock(side_effect=_type)
        el.input_value = AsyncMock(side_effect=_input_value)
        return el

    def test_init_browser_follows_play_first_flow(self):
        init_pos = self.src.index("async def _init_browser(")
        init_body = self.src[init_pos:]
        play_pos = init_body.index("clicking Aviator PLAY button first")
        login_pos = init_body.index("if has_credentials and await self._is_login_in_progress():")
        self.assertLess(play_pos, login_pos)

    async def test_no_form_visible_does_not_start_cooldown(self):
        obj = self._make_stub()
        with patch.dict(os.environ, {"SP_USERNAME": "0700000000", "SP_PASSWORD": "test_password_placeholder", "SP_COOKIES_JSON": ""}, clear=False), \
             patch("asyncio.sleep", new=AsyncMock()):
            # Simulate deadline immediately expiring by advancing loop time via mock? Just use short patch.
            orig_loop = asyncio.get_running_loop()
            ticks = iter([0.0, 0.5, 11.0, 12.0])
            with patch.object(orig_loop, "time", side_effect=lambda: next(ticks, 99.0)):
                res = await obj._attempt_form_login()

        self.assertIsNone(res)
        self.assertIsNone(obj._last_login_attempt)
        self.assertEqual(obj._login_submits, 0)

    async def test_exact_selectors_react_fallback_and_confirmed_success(self):
        obj = self._make_stub()
        obj.page.url = "https://ke.sportpesa.com/login"
        user_el = self._make_input(drop_type_chars=True)  # forces React fill fallback
        pass_el = self._make_input(drop_type_chars=False)
        submit_el = MagicMock()
        submit_el.is_visible = AsyncMock(return_value=True)
        submit_el.is_enabled = AsyncMock(return_value=True)
        submitted = {"clicked": False}

        async def _click():
            submitted["clicked"] = True
            obj.page.url = "https://ke.sportpesa.com/casino/game/200"

        submit_el.click = AsyncMock(side_effect=_click)

        async def _qs(sel):
            if submitted["clicked"]:
                return None
            if sel == "#user":
                return user_el
            if sel == "#password":
                return pass_el
            if sel == '[data-testid="login-form-submit-button"]':
                return submit_el
            return None

        obj.page.query_selector = AsyncMock(side_effect=_qs)
        with patch.dict(os.environ, {"SP_USERNAME": " 0712345678 ", "SP_PASSWORD": " test_pw_123 ", "SP_COOKIES_JSON": ""}, clear=False), \
             patch("asyncio.sleep", new=AsyncMock()):
            res = await obj._attempt_form_login()

        self.assertTrue(res)
        self.assertEqual(user_el.state["value"], "0712345678")
        self.assertEqual(pass_el.state["value"], "test_pw_123")
        submit_el.click.assert_awaited_once()
        # Reset on confirmed login success
        self.assertEqual(obj._login_submits, 0)
        self.assertIsNotNone(obj._last_login_attempt)

    async def test_is_login_in_progress_detects_react_login_selectors(self):
        obj = self._make_stub()
        el = MagicMock()
        el.is_visible = AsyncMock(return_value=True)

        async def _qs(sel):
            return el if sel == '[data-testid="login-form-phone-input"]' else None

        obj.page.query_selector = AsyncMock(side_effect=_qs)
        self.assertTrue(await obj._is_login_in_progress())

    async def test_skips_when_cookies_json_set(self):
        obj = self._make_stub()
        with patch.dict(os.environ, {"SP_USERNAME": "0712345678", "SP_PASSWORD": "pw", "SP_COOKIES_JSON": "[]"}, clear=False):
            self.assertFalse(obj._can_auto_login())
            self.assertIsNone(await obj._attempt_form_login())


if __name__ == "__main__":
    unittest.main()
