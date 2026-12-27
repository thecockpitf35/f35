#!/usr/bin/env python3
"""Pure-stdlib unit tests extracting production Telegram code directly from betting_manager.py."""

import ast
import asyncio
import io
import json
import logging
import os
import re
import ssl
import tempfile
import time
import types
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, patch

import f35_telegram_broadcaster as f35_b
from telegram_pipeline import OutboundPriority


FAKE_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567"
FAKE_TOKEN_2 = "987654321:ZYXWVUTSRQPONMLKJIHGFEDCBA7654321"

_TARGET_TOPLEVEL = {
    "_redact_telegram_secret",
    "_normalize_telegram_id_list",
    "_is_telegram_markdown_error",
    "_telegram_token_rejection_reason",
    "_sanitize_telegram_token",
    "_sanitize_telegram_chat_id",
    "send_telegram_request",
    "async_telegram_request",
}
_TARGET_METHODS = {
    "get_secondary_telegram_config",
    "get_primary_telegram_credentials",
    "get_secondary_telegram_credentials",
    "_resolve_primary_admin_ids",
    "_tg_health_bucket",
    "get_telegram_health_status",
    "_dispatch_f35_broadcast",
    "ensure_telegram_bots_running",
    "send_telegram_alert",
    "_delete_telegram_webhook",
    "_get_telegram_updates",
    "_dispatch_secondary_telegram_alert",
    "run_telegram_bot",
    "run_secondary_telegram_bot",
    "process_telegram_command",
}


def _load_telegram_ns():
    src = Path("betting_manager.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="betting_manager.py")
    top_nodes = []
    class_methods = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in _TARGET_TOPLEVEL:
            top_nodes.append(node)
        elif isinstance(node, ast.ClassDef) and node.name == "BettingManager":
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in _TARGET_METHODS:
                    class_methods.append(item)

    bm_cls_node = ast.ClassDef(
        name="BettingManager",
        bases=[],
        keywords=[],
        body=class_methods,
        decorator_list=[],
    )
    ast.fix_missing_locations(bm_cls_node)
    mod = ast.Module(body=top_nodes + [bm_cls_node], type_ignores=[])
    ast.fix_missing_locations(mod)

    ns = {
        "asyncio": asyncio,
        "json": json,
        "logging": logging,
        "logger": logging.getLogger("AviatorBettingManager"),
        "os": os,
        "re": re,
        "time": time,
        "urllib": urllib,
        "Any": Any,
        "Dict": Dict,
        "List": List,
        "Optional": Optional,
        "OutboundPriority": OutboundPriority,
        "_TRUSTSTORE_ACTIVE": False,
        "_TG_DIAG_CACHE": {"sig": None, "last_alert_skip_ts": 0.0, "last_net_err_ts": 0.0},
    }
    exec(compile(mod, "betting_manager.py", "exec"), ns)
    return ns


BM_NS = _load_telegram_ns()
BettingManager = BM_NS["BettingManager"]
_TG_DIAG_CACHE = BM_NS["_TG_DIAG_CACHE"]
_normalize_telegram_id_list = BM_NS["_normalize_telegram_id_list"]
_redact_telegram_secret = BM_NS["_redact_telegram_secret"]
_sanitize_telegram_token = BM_NS["_sanitize_telegram_token"]
_telegram_token_rejection_reason = BM_NS["_telegram_token_rejection_reason"]
send_telegram_request = BM_NS["send_telegram_request"]


class _FakeResponse:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _make_bare_bm(config: dict):
    bm = BettingManager()
    bm.config = config
    bm.telegram_bot_task = None
    bm.secondary_telegram_bot_task = None
    bm.telegram_hourly_task = None
    bm.daily_summary_task = None
    bm.auto_backtest_task = None
    bm.scraper = None
    bm.dry_run = True
    bm.auto_bet_enabled = False
    bm._should_forward_to_secondary = lambda *a, **kw: False
    return bm


class TestTelegramHelpers(unittest.TestCase):
    def test_redact_secret_strips_tokens(self):
        raw = f"https://api.telegram.org/bot{FAKE_TOKEN}/getUpdates failed with {FAKE_TOKEN}"
        redacted = _redact_telegram_secret(raw, FAKE_TOKEN)
        self.assertNotIn(FAKE_TOKEN, redacted)
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ", redacted)

    def test_normalize_id_list_handles_null_scalar_csv_and_list(self):
        self.assertEqual(_normalize_telegram_id_list(None), [])
        self.assertEqual(_normalize_telegram_id_list(1234567890), ["1234567890"])
        self.assertEqual(_normalize_telegram_id_list("1234567890, 9876543210"), ["1234567890", "9876543210"])
        self.assertEqual(_normalize_telegram_id_list([1234567890, "1234567890", "0", None]), ["1234567890"])

    def test_token_rejection_reasons(self):
        self.assertEqual(_telegram_token_rejection_reason(""), "")
        self.assertEqual(_telegram_token_rejection_reason(None), "")
        self.assertEqual(_telegram_token_rejection_reason("dummy"), "placeholder_value")
        self.assertEqual(_telegram_token_rejection_reason("no_colon_here"), "missing_colon")
        self.assertEqual(_telegram_token_rejection_reason("abc:ABCDEFGHIJKLMNOP"), "bot_id_not_numeric")
        self.assertEqual(_telegram_token_rejection_reason("12345:short"), "secret_too_short")
        self.assertEqual(_telegram_token_rejection_reason(FAKE_TOKEN), "")
        self.assertEqual(_sanitize_telegram_token(FAKE_TOKEN), FAKE_TOKEN)
        self.assertEqual(_sanitize_telegram_token("abc:ABCDEFGHIJKLMNOP"), "")

    def test_truststore_injection_present_in_source(self):
        src = Path("betting_manager.py").read_text(encoding="utf-8")
        self.assertIn("truststore.inject_into_ssl()", src)


class TestTelegramCredentialsAndDiagnostics(unittest.TestCase):
    def setUp(self):
        _TG_DIAG_CACHE["sig"] = None
        _TG_DIAG_CACHE["last_alert_skip_ts"] = 0.0
        _TG_DIAG_CACHE["last_net_err_ts"] = 0.0

    def test_yaml_credentials_and_null_admin_ids(self):
        bm = _make_bare_bm({
            "telegram": {
                "enabled": True,
                "bot_token": FAKE_TOKEN,
                "chat_id": "",
                "admin_user_ids": None,
            }
        })
        env_clean = {k: v for k, v in os.environ.items() if "TELEGRAM" not in k}
        with patch.dict(os.environ, env_clean, clear=True):
            tok, cid, enabled = bm.get_primary_telegram_credentials()
        self.assertEqual(tok, FAKE_TOKEN)
        self.assertEqual(cid, "")
        self.assertTrue(enabled)

    def test_admin_id_fallback_when_chat_id_empty(self):
        bm = _make_bare_bm({
            "telegram": {
                "enabled": True,
                "bot_token": FAKE_TOKEN,
                "chat_id": "",
                "admin_user_ids": [1112223334],
            }
        })
        env_clean = {k: v for k, v in os.environ.items() if "TELEGRAM" not in k}
        with patch.dict(os.environ, env_clean, clear=True):
            tok, cid, enabled = bm.get_primary_telegram_credentials()
        self.assertEqual(tok, FAKE_TOKEN)
        self.assertEqual(cid, "1112223334")
        self.assertTrue(enabled)

    def test_env_override_logs_warning_without_leaking_token(self):
        bm = _make_bare_bm({
            "telegram": {
                "enabled": True,
                "bot_token": FAKE_TOKEN,
                "chat_id": "111222333",
                "admin_user_ids": [111222333],
            }
        })
        env_override = {
            "TELEGRAM_BOT_TOKEN": FAKE_TOKEN_2,
            "TELEGRAM_CHAT_ID": "444555666",
            "TELEGRAM_ENABLED": "false",
        }
        with patch.dict(os.environ, env_override, clear=False), \
             self.assertLogs("AviatorBettingManager", level="WARNING") as cm:
            tok, cid, enabled = bm.get_primary_telegram_credentials()
        self.assertEqual(tok, FAKE_TOKEN_2)
        self.assertEqual(cid, "444555666")
        self.assertFalse(enabled)
        joined = "\n".join(cm.output)
        self.assertIn("TELEGRAM_ENABLED env/.env override active", joined)
        self.assertIn("TELEGRAM_BOT_TOKEN in env/.env is overriding", joined)
        self.assertIn("TELEGRAM_CHAT_ID in env/.env is overriding", joined)
        self.assertNotIn(FAKE_TOKEN, joined)
        self.assertNotIn(FAKE_TOKEN_2, joined)


class TestTelegramTransport(unittest.TestCase):
    def setUp(self):
        _TG_DIAG_CACHE["last_net_err_ts"] = 0.0

    def test_send_telegram_request_surfaces_ssl_error_redacted(self):
        ssl_err = ssl.SSLCertVerificationError(f"cert failed for bot{FAKE_TOKEN}")
        with patch("urllib.request.urlopen", side_effect=ssl_err), \
             self.assertLogs("AviatorBettingManager", level="WARNING") as cm:
            res = send_telegram_request(FAKE_TOKEN, "sendMessage", {"chat_id": "1", "text": "hi"})
        self.assertIsInstance(res, dict)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("transport_error"))
        self.assertIn("SSLCertVerificationError", res["description"])
        self.assertNotIn(FAKE_TOKEN, res["description"])
        self.assertNotIn(FAKE_TOKEN, "\n".join(cm.output))

    def test_http_401_does_not_retry_plaintext(self):
        err_body = json.dumps({"ok": False, "error_code": 401, "description": "Unauthorized"}).encode("utf-8")
        http_err = urllib.error.HTTPError(
            url="https://api.telegram.org/test",
            code=401,
            msg="Unauthorized",
            hdrs=None,
            fp=io.BytesIO(err_body),
        )
        with patch("urllib.request.urlopen", side_effect=http_err) as m_open:
            res = send_telegram_request(
                FAKE_TOKEN,
                "sendMessage",
                {"chat_id": "1", "text": "*hi*", "parse_mode": "Markdown"},
            )
        self.assertEqual(m_open.call_count, 1)
        self.assertEqual(res["error_code"], 401)
        self.assertFalse(res["ok"])

    def test_http_400_markdown_error_retries_plaintext(self):
        err_body = json.dumps({
            "ok": False,
            "error_code": 400,
            "description": "Bad Request: can't parse entities: Can't find end of the entity",
        }).encode("utf-8")
        http_err = urllib.error.HTTPError(
            url="https://api.telegram.org/test",
            code=400,
            msg="Bad Request",
            hdrs=None,
            fp=io.BytesIO(err_body),
        )
        ok_resp = _FakeResponse({"ok": True, "result": {"message_id": 7}})
        with patch("urllib.request.urlopen", side_effect=[http_err, ok_resp]) as m_open:
            res = send_telegram_request(
                FAKE_TOKEN,
                "sendMessage",
                {"chat_id": "1", "text": "*broken", "parse_mode": "Markdown"},
            )
        self.assertEqual(m_open.call_count, 2)
        self.assertTrue(res["ok"])

    def test_get_updates_returns_structured_transport_error(self):
        bm = _make_bare_bm({"telegram": {"enabled": True, "bot_token": FAKE_TOKEN}})
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("timed out")):
            res = bm._get_telegram_updates(FAKE_TOKEN, offset=0, timeout=1)
        self.assertIsInstance(res, dict)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("transport_error"))
        self.assertIn("URLError", res["description"])


class TestTelegramAlertAndSupervision(unittest.TestCase):
    def setUp(self):
        _TG_DIAG_CACHE["sig"] = None
        _TG_DIAG_CACHE["last_alert_skip_ts"] = 0.0
        _TG_DIAG_CACHE["last_net_err_ts"] = 0.0

    def test_send_telegram_alert_logs_when_missing_creds(self):
        bm = _make_bare_bm({"telegram": {"enabled": True, "bot_token": "", "chat_id": ""}})
        env_clean = {k: v for k, v in os.environ.items() if "TELEGRAM" not in k}
        with patch.dict(os.environ, env_clean, clear=True), \
             self.assertLogs("AviatorBettingManager", level="WARNING") as cm:
            asyncio.run(bm.send_telegram_alert("hello"))
        self.assertIn("Telegram alert skipped", "\n".join(cm.output))

    def test_send_telegram_alert_logs_transport_failure(self):
        bm = _make_bare_bm({"telegram": {"enabled": True, "bot_token": FAKE_TOKEN, "chat_id": "111222333"}})
        env_clean = {k: v for k, v in os.environ.items() if "TELEGRAM" not in k}
        fake_fail = {"ok": False, "error_code": 0, "description": "SSLError: bad cert", "transport_error": True}
        orig_async = BM_NS["async_telegram_request"]
        BM_NS["async_telegram_request"] = AsyncMock(return_value=fake_fail)
        try:
            with patch.dict(os.environ, env_clean, clear=True), \
                 self.assertLogs("AviatorBettingManager", level="WARNING") as cm:
                asyncio.run(bm.send_telegram_alert("hello", target_chat_id="111222333", is_automatic=False))
        finally:
            BM_NS["async_telegram_request"] = orig_async
        joined = "\n".join(cm.output)
        self.assertIn("Telegram alert delivery failed", joined)
        self.assertIn("SSLError", joined)

    def test_ensure_telegram_bots_running_starts_hourly_and_daily_tasks(self):
        bm = _make_bare_bm({"telegram": {"enabled": True, "bot_token": FAKE_TOKEN, "chat_id": "111222333"}})
        bm.run_telegram_bot = AsyncMock()
        bm.run_secondary_telegram_bot = AsyncMock()
        bm.telegram_hourly_loop = AsyncMock()
        bm.send_daily_summary = AsyncMock()
        bm.auto_backtest_loop = AsyncMock()

        async def _run():
            env_clean = {k: v for k, v in os.environ.items() if "TELEGRAM" not in k}
            with patch.dict(os.environ, env_clean, clear=True):
                bm.ensure_telegram_bots_running()
                await asyncio.sleep(0)
            self.assertIsNotNone(bm.telegram_bot_task)
            self.assertIsNotNone(bm.telegram_hourly_task)
            self.assertIsNotNone(bm.daily_summary_task)
            self.assertIsNotNone(bm.auto_backtest_task)

        asyncio.run(_run())
        self.assertTrue(bm.run_telegram_bot.called)
        self.assertTrue(bm.telegram_hourly_loop.called)
        self.assertTrue(bm.send_daily_summary.called)
        self.assertTrue(bm.auto_backtest_loop.called)


class TestTelegramAuthAndFailClosed(unittest.TestCase):
    def setUp(self):
        _TG_DIAG_CACHE["sig"] = None
        _TG_DIAG_CACHE["last_alert_skip_ts"] = 0.0
        _TG_DIAG_CACHE["last_net_err_ts"] = 0.0

    def test_primary_admin_ids_fail_closed_on_empty_and_malformed(self):
        for bad_admins in (None, [], "", "abc", True, False, {}, [None, "0", "abc"]):
            bm = _make_bare_bm({"telegram": {"enabled": True, "bot_token": FAKE_TOKEN, "admin_user_ids": bad_admins}})
            self.assertEqual(bm._resolve_primary_admin_ids(""), [], f"Expected [] for {bad_admins!r}")

    def test_primary_admin_ids_accepts_multi_admin_and_chat_id(self):
        bm_csv = _make_bare_bm({"telegram": {"enabled": True, "bot_token": FAKE_TOKEN, "admin_user_ids": "111, 222, 333"}})
        self.assertEqual(bm_csv._resolve_primary_admin_ids("444"), ["111", "222", "333", "444"])
        bm_list = _make_bare_bm({"telegram": {"enabled": True, "bot_token": FAKE_TOKEN, "admin_user_ids": [111, "222", "0"]}})
        self.assertEqual(bm_list._resolve_primary_admin_ids("444"), ["111", "222", "444"])

    def test_primary_polling_denies_all_when_admin_ids_empty_and_records_journal(self):
        recorded = []

        class _FakeJournal:
            def get_offset(self, tok):
                return 0
            def get_unfinished(self):
                return []
            def get_ambiguous(self):
                return []
            def record_receipt(self, **kw):
                recorded.append(kw)
                return True, kw
            def advance_offset(self, tok, off):
                pass

        class _FakePipeline:
            journal = _FakeJournal()
            def __init__(self):
                self.submitted = []
            async def submit_batch(self, cmds):
                self.submitted.extend(cmds)

        fake_pl = _FakePipeline()
        bm = _make_bare_bm({
            "telegram": {"enabled": True, "bot_token": FAKE_TOKEN, "chat_id": "", "admin_user_ids": []},
            "secondary_telegram": {"enabled": False},
        })
        bm._ensure_telegram_pipeline = lambda: (fake_pl, None)
        bm._delete_telegram_webhook = lambda tok: None
        bm.process_telegram_command = AsyncMock()
        call_count = {"n": 0}

        def _fake_updates(tok, offset=0, timeout=1):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return {
                    "ok": True,
                    "result": [{
                        "update_id": 101,
                        "message": {
                            "chat": {"id": 999888},
                            "from": {"id": 999888, "first_name": "Attacker"},
                            "text": "/stop",
                            "date": time.time(),
                        },
                    }],
                }
            raise asyncio.CancelledError()

        bm._get_telegram_updates = _fake_updates
        env_clean = {k: v for k, v in os.environ.items() if "TELEGRAM" not in k}

        async def _run():
            with patch.dict(os.environ, env_clean, clear=True), \
                 patch("asyncio.sleep", new=AsyncMock(return_value=None)):
                await bm.run_telegram_bot()

        asyncio.run(_run())
        self.assertEqual(len(fake_pl.submitted), 0)
        self.assertFalse(bm.process_telegram_command.called)
        self.assertEqual(len(recorded), 1)
        self.assertFalse(recorded[0]["authorized"])
        self.assertEqual(recorded[0]["result_summary"], "unauthorized_denied")

    def test_secondary_registration_closed_by_default_even_with_empty_chat_id(self):
        recorded = []

        class _FakeJournal:
            def get_offset(self, tok):
                return 0
            def record_receipt(self, **kw):
                recorded.append(kw)
                return True, kw
            def advance_offset(self, tok, off):
                pass

        class _FakePipeline:
            journal = _FakeJournal()
            def __init__(self):
                self.submitted = []
            async def submit_batch(self, cmds):
                self.submitted.extend(cmds)

        fake_pl = _FakePipeline()
        bm = _make_bare_bm({
            "telegram": {"enabled": False},
            "secondary_telegram": {"enabled": True, "bot_token": FAKE_TOKEN_2, "chat_id": ""},
        })
        bm.secondary_subscribers = set()
        bm._load_secondary_subscribers = lambda: set()
        bm.register_secondary_subscriber = lambda cid: bm.secondary_subscribers.add(cid) or True
        bm._ensure_telegram_pipeline = lambda: (fake_pl, None)
        bm._delete_telegram_webhook = lambda tok: None
        call_count = {"n": 0}

        def _fake_updates(tok, offset=0, timeout=1):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return {
                    "ok": True,
                    "result": [{
                        "update_id": 201,
                        "message": {
                            "chat": {"id": 555666},
                            "from": {"id": 555666, "first_name": "Stranger"},
                            "text": "/status",
                            "date": time.time(),
                        },
                    }],
                }
            raise asyncio.CancelledError()

        bm._get_telegram_updates = _fake_updates
        env_clean = {k: v for k, v in os.environ.items() if "TELEGRAM" not in k}

        async def _run():
            with patch.dict(os.environ, env_clean, clear=True), \
                 patch("asyncio.sleep", new=AsyncMock(return_value=None)):
                await bm.run_secondary_telegram_bot()

        asyncio.run(_run())
        self.assertEqual(bm.secondary_subscribers, set())
        self.assertEqual(len(fake_pl.submitted), 0)
        self.assertEqual(len(recorded), 1)
        self.assertFalse(recorded[0]["authorized"])
        self.assertEqual(recorded[0]["result_summary"], "closed_registration_denied")

    def test_secondary_observer_blocked_from_admin_command(self):
        bm = _make_bare_bm({
            "secondary_telegram": {
                "enabled": True,
                "bot_token": FAKE_TOKEN_2,
                "allowed_commands": ["/status", "/help"],
            }
        })
        bm.send_telegram_alert = AsyncMock()
        res = asyncio.run(bm.process_telegram_command("/stop", "555666", FAKE_TOKEN_2, is_secondary=True))
        self.assertIn("Access Denied", res)
        self.assertTrue(bm.send_telegram_alert.called)


class TestIndependentBotMatrix(unittest.TestCase):
    """Covers all 6 independent primary/secondary bot enable/token combinations."""

    def setUp(self):
        _TG_DIAG_CACHE["sig"] = None
        _TG_DIAG_CACHE["last_alert_skip_ts"] = 0.0
        _TG_DIAG_CACHE["last_net_err_ts"] = 0.0

    def _run_case(self, prim_cfg, sec_cfg, custom_token=None, target_chat_id=None):
        bm = _make_bare_bm({"telegram": prim_cfg, "secondary_telegram": sec_cfg})
        calls = []

        async def _fake_send(tok, method, payload):
            calls.append((tok, payload["chat_id"]))
            return {"ok": True, "result": {"message_id": 1}}

        orig = BM_NS["async_telegram_request"]
        BM_NS["async_telegram_request"] = _fake_send
        env_clean = {k: v for k, v in os.environ.items() if "TELEGRAM" not in k}
        try:
            with patch.dict(os.environ, env_clean, clear=True):
                creds = bm.get_primary_telegram_credentials()
                asyncio.run(bm.send_telegram_alert(
                    "test",
                    target_chat_id=target_chat_id,
                    is_automatic=False,
                    custom_token=custom_token,
                ))
        finally:
            BM_NS["async_telegram_request"] = orig
        return creds, calls

    def test_1_primary_enabled_secondary_disabled(self):
        creds, calls = self._run_case(
            {"enabled": True, "bot_token": FAKE_TOKEN, "chat_id": "111"},
            {"enabled": False, "bot_token": FAKE_TOKEN_2, "chat_id": "222"},
        )
        self.assertEqual(creds, (FAKE_TOKEN, "111", True))
        self.assertEqual(calls, [(FAKE_TOKEN, "111")])
        # Secondary reply MUST be suppressed when secondary is disabled
        _, sec_calls = self._run_case(
            {"enabled": True, "bot_token": FAKE_TOKEN, "chat_id": "111"},
            {"enabled": False, "bot_token": FAKE_TOKEN_2, "chat_id": "222"},
            custom_token=FAKE_TOKEN_2,
            target_chat_id="222",
        )
        self.assertEqual(sec_calls, [])

    def test_2_primary_disabled_secondary_enabled_reply_succeeds(self):
        creds, sec_calls = self._run_case(
            {"enabled": False, "bot_token": FAKE_TOKEN, "chat_id": "111"},
            {"enabled": True, "bot_token": FAKE_TOKEN_2, "chat_id": "222"},
            custom_token=FAKE_TOKEN_2,
            target_chat_id="222",
        )
        self.assertEqual(creds, (FAKE_TOKEN, "111", False))
        self.assertEqual(sec_calls, [(FAKE_TOKEN_2, "222")])

    def test_3_both_enabled_independent_chats(self):
        _, prim_calls = self._run_case(
            {"enabled": True, "bot_token": FAKE_TOKEN, "chat_id": "111"},
            {"enabled": True, "bot_token": FAKE_TOKEN_2, "chat_id": "222"},
        )
        _, sec_calls = self._run_case(
            {"enabled": True, "bot_token": FAKE_TOKEN, "chat_id": "111"},
            {"enabled": True, "bot_token": FAKE_TOKEN_2, "chat_id": "222"},
            custom_token=FAKE_TOKEN_2,
            target_chat_id=None,
        )
        self.assertEqual(prim_calls, [(FAKE_TOKEN, "111")])
        # Even without explicit target_chat_id, secondary token routes to secondary chat_id
        self.assertEqual(sec_calls, [(FAKE_TOKEN_2, "222")])

    def test_4_both_disabled(self):
        _, prim_calls = self._run_case(
            {"enabled": False, "bot_token": FAKE_TOKEN, "chat_id": "111"},
            {"enabled": False, "bot_token": FAKE_TOKEN_2, "chat_id": "222"},
        )
        _, sec_calls = self._run_case(
            {"enabled": False, "bot_token": FAKE_TOKEN, "chat_id": "111"},
            {"enabled": False, "bot_token": FAKE_TOKEN_2, "chat_id": "222"},
            custom_token=FAKE_TOKEN_2,
            target_chat_id="222",
        )
        self.assertEqual(prim_calls, [])
        self.assertEqual(sec_calls, [])

    def test_5_primary_valid_secondary_invalid(self):
        creds, prim_calls = self._run_case(
            {"enabled": True, "bot_token": FAKE_TOKEN, "chat_id": "111"},
            {"enabled": True, "bot_token": "bad_token", "chat_id": "222"},
        )
        _, sec_calls = self._run_case(
            {"enabled": True, "bot_token": FAKE_TOKEN, "chat_id": "111"},
            {"enabled": True, "bot_token": "bad_token", "chat_id": "222"},
            custom_token="bad_token",
            target_chat_id="222",
        )
        self.assertEqual(creds, (FAKE_TOKEN, "111", True))
        self.assertEqual(prim_calls, [(FAKE_TOKEN, "111")])
        self.assertEqual(sec_calls, [])

    def test_6_primary_invalid_secondary_valid_no_cross_fallback(self):
        creds, sec_calls = self._run_case(
            {"enabled": True, "bot_token": "invalid_tok", "chat_id": ""},
            {"enabled": True, "bot_token": FAKE_TOKEN_2, "chat_id": "222"},
            custom_token=FAKE_TOKEN_2,
            target_chat_id="222",
        )
        # Primary MUST NOT steal secondary token or chat_id!
        self.assertEqual(creds, ("", "", True))
        self.assertEqual(sec_calls, [(FAKE_TOKEN_2, "222")])


class TestF35IntegratedBroadcaster(unittest.TestCase):
    def _make_bm(self, targets):
        bm = _make_bare_bm({"f35_cockpit_broadcast": {"enabled": True}})
        bm._f35_channel_targets = lambda: targets
        bm.format_f35_broadcast_message = lambda payload: f"SIG {payload['action']} {payload['round_number']}"
        return bm

    def test_delivery_confirmation_403_failure_and_redaction(self):
        targets = [
            {"name": "VIP", "channel_id": "-1001", "bot_token": FAKE_TOKEN, "events": ["BET"], "delay_seconds": 0},
            {"name": "BAD", "channel_id": "-1002", "bot_token": FAKE_TOKEN_2, "events": ["BET"], "delay_seconds": 0},
        ]
        bm = self._make_bm(targets)

        async def _fake_req(tok, method, payload):
            if payload["chat_id"] == "-1001":
                return {"ok": True, "result": {"message_id": 10}}
            return {"ok": False, "error_code": 403, "description": f"Forbidden for {FAKE_TOKEN_2}"}

        orig = BM_NS["async_telegram_request"]
        BM_NS["async_telegram_request"] = _fake_req
        try:
            async def _run():
                bm._dispatch_f35_broadcast({"action": "BET", "stake": 10.0, "round_number": 77, "panel": 1})
                await asyncio.sleep(0.05)
            asyncio.run(_run())
        finally:
            BM_NS["async_telegram_request"] = orig

        st = bm._f35_broadcast_stats
        self.assertEqual(st["delivered"], 1)
        self.assertEqual(st["failed"], 1)
        self.assertEqual(st["per_channel"]["-1001"]["delivered"], 1)
        self.assertEqual(st["per_channel"]["-1002"]["failed"], 1)
        self.assertNotIn(FAKE_TOKEN_2, st["last_error"])

    def test_429_and_transient_retry_without_duplicate(self):
        targets = [
            {"name": "VIP", "channel_id": "-1001", "bot_token": FAKE_TOKEN, "events": ["WIN"], "delay_seconds": 0},
        ]
        bm = self._make_bm(targets)
        attempts = {"n": 0}

        async def _fake_req(tok, method, payload):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return {"ok": False, "error_code": 429, "parameters": {"retry_after": 1}, "description": "Too Many Requests"}
            if attempts["n"] == 2:
                raise urllib.error.URLError("temporary reset")
            return {"ok": True, "result": {"message_id": 99}}

        orig = BM_NS["async_telegram_request"]
        BM_NS["async_telegram_request"] = _fake_req
        try:
            async def _run():
                real_sleep = asyncio.sleep
                async def _yield_sleep(_delay=0):
                    await real_sleep(0)
                with patch("asyncio.sleep", side_effect=_yield_sleep):
                    bm._dispatch_f35_broadcast({"action": "WIN", "stake": 20.0, "round_number": 88, "panel": 1})
                    for _ in range(20):
                        await real_sleep(0)
                    # Duplicate round/action dispatch should be suppressed
                    bm._f35_last_broadcast = {}
                    bm._dispatch_f35_broadcast({"action": "WIN", "stake": 20.0, "round_number": 88, "panel": 1})
                    for _ in range(20):
                        await real_sleep(0)
            asyncio.run(_run())
        finally:
            BM_NS["async_telegram_request"] = orig

        st = bm._f35_broadcast_stats
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(st["delivered"], 1)
        self.assertEqual(st["rate_limited_429"], 1)
        self.assertEqual(st["retried"], 2)
        self.assertEqual(st["deduped"], 1)


class TestStandaloneBroadcasterFixes(unittest.TestCase):
    def test_parse_signal_age_handles_naive_and_aware_utc(self):
        ref = datetime(2026, 12, 26, 12, 0, 10, tzinfo=timezone.utc)
        self.assertAlmostEqual(f35_b._parse_signal_age_seconds("2026-12-26T12:00:05", now_utc=ref), 5.0)
        self.assertAlmostEqual(f35_b._parse_signal_age_seconds("2026-12-26T12:00:04Z", now_utc=ref), 6.0)
        self.assertAlmostEqual(f35_b._parse_signal_age_seconds("2026-12-26T14:00:02+02:00", now_utc=ref), 8.0)

    def test_delayed_item_retained_when_rate_limited_and_requeued_on_failure(self):
        b = f35_b.F35CockpitBroadcaster()
        b.config = {"f35_cockpit_broadcast": {"enabled": True, "bot_token": FAKE_TOKEN, "channel_id": "-1001"}}
        b.delayed_queue.enqueue(time.time() - 1.0, FAKE_TOKEN, "-1001", "delayed-msg")
        with patch.object(b.rate_limiter, "acquire", return_value=False), \
             patch.object(f35_b, "SIGNAL_FILE", "/nonexistent_signal_file.json"):
            b.poll_and_broadcast()
        self.assertEqual(len(b.delayed_queue.items), 1)

        with patch.object(b.rate_limiter, "acquire", return_value=True), \
             patch.object(f35_b, "send_telegram_msg", return_value=(False, None)), \
             patch.object(f35_b, "SIGNAL_FILE", "/nonexistent_signal_file.json"):
            b.delayed_queue.items[0] = (time.time() - 1.0, FAKE_TOKEN, "-1001", "delayed-msg")
            b.poll_and_broadcast()
        self.assertEqual(len(b.delayed_queue.items), 0)
        self.assertEqual(len(b.retry_queue), 1)

    def test_health_server_binds_localhost_by_default(self):
        import inspect
        sig = inspect.signature(f35_b.run_health_server)
        self.assertEqual(sig.parameters["host"].default, "127.0.0.1")

    def test_dedup_prevents_double_live_send_and_401_no_plaintext_retry(self):
        err_body = json.dumps({"ok": False, "error_code": 401, "description": "Unauthorized"}).encode("utf-8")
        http_err = urllib.error.HTTPError("https://api.telegram.org/test", 401, "Unauthorized", None, io.BytesIO(err_body))
        with patch("urllib.request.urlopen", side_effect=http_err) as m_open:
            ok, ra = f35_b.send_telegram_msg(FAKE_TOKEN, "-1001", "*hi*")
        self.assertFalse(ok)
        self.assertIsNone(ra)
        self.assertEqual(m_open.call_count, 1)

        with tempfile.TemporaryDirectory() as td:
            sig_path = os.path.join(td, "sig.json")
            now_iso = datetime.now(timezone.utc).isoformat()
            Path(sig_path).write_text(json.dumps({
                "timestamp": now_iso, "action": "BET", "round_number": 55, "stake": 10.0,
                "panel1": {"action": "BET", "stake": 10.0, "target": 2.0, "step": 1},
            }), encoding="utf-8")
            b = f35_b.F35CockpitBroadcaster()
            b.config = {"f35_cockpit_broadcast": {"enabled": True, "bot_token": FAKE_TOKEN, "channel_id": "-1001"}}
            with patch.object(f35_b, "SIGNAL_FILE", sig_path), \
                 patch.object(f35_b, "send_telegram_msg", return_value=(True, None)) as m_send:
                b.poll_and_broadcast()
                # Force new timestamp for same round/action/stake — dedup key must suppress resend
                Path(sig_path).write_text(json.dumps({
                    "timestamp": (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(),
                    "action": "BET", "round_number": 55, "stake": 10.0,
                    "panel1": {"action": "BET", "stake": 10.0, "target": 2.0, "step": 1},
                }), encoding="utf-8")
                b.poll_and_broadcast()
            self.assertEqual(m_send.call_count, 1)


class TestTelegramHealthStatesAndLifecycle(unittest.TestCase):
    def test_health_status_distinguishes_all_states(self):
        env_clean = {k: v for k, v in os.environ.items() if "TELEGRAM" not in k}
        with patch.dict(os.environ, env_clean, clear=True):
            # DISABLED
            bm = _make_bare_bm({"telegram": {"enabled": False}, "secondary_telegram": {"enabled": False}})
            self.assertEqual(bm.get_telegram_health_status()["overall_status"], "DISABLED")

            # MISCONFIGURED (missing token)
            bm2 = _make_bare_bm({"telegram": {"enabled": True, "bot_token": ""}, "secondary_telegram": {"enabled": False}})
            self.assertEqual(bm2.get_telegram_health_status()["overall_status"], "MISCONFIGURED")

            # MISCONFIGURED_NO_ADMIN
            bm3 = _make_bare_bm({"telegram": {"enabled": True, "bot_token": FAKE_TOKEN, "chat_id": "", "admin_user_ids": []}, "secondary_telegram": {"enabled": False}})
            st3 = bm3.get_telegram_health_status()
            self.assertEqual(st3["overall_status"], "MISCONFIGURED")
            self.assertEqual(st3["primary"]["state"], "MISCONFIGURED_NO_ADMIN")

            # DEGRADED
            bm4 = _make_bare_bm({"telegram": {"enabled": True, "bot_token": FAKE_TOKEN, "admin_user_ids": [111]}, "secondary_telegram": {"enabled": False}})
            hb4 = bm4._tg_health_bucket()
            hb4["primary_polling"] = True
            hb4["primary_last_error"] = "code=401: Unauthorized"
            self.assertEqual(bm4.get_telegram_health_status()["overall_status"], "DEGRADED")

            # OPERATIONAL
            bm5 = _make_bare_bm({"telegram": {"enabled": True, "bot_token": FAKE_TOKEN, "admin_user_ids": [111]}, "secondary_telegram": {"enabled": False}})
            hb5 = bm5._tg_health_bucket()
            hb5["primary_polling"] = True
            hb5["primary_last_api_ok_ts"] = time.time()
            self.assertEqual(bm5.get_telegram_health_status()["overall_status"], "OPERATIONAL")

    def test_startup_without_event_loop_is_safe_noop(self):
        bm = _make_bare_bm({"telegram": {"enabled": True, "bot_token": FAKE_TOKEN, "chat_id": "111"}})
        bm.ensure_telegram_bots_running()
        self.assertIsNone(bm.telegram_bot_task)

    def test_restart_counter_increments_on_exited_task(self):
        bm = _make_bare_bm({"telegram": {"enabled": True, "bot_token": FAKE_TOKEN, "chat_id": "111"}})
        bm.run_telegram_bot = AsyncMock()
        bm.telegram_hourly_loop = AsyncMock()
        bm.send_daily_summary = AsyncMock()
        bm.auto_backtest_loop = AsyncMock()
        bm._tg_health_bucket()
        env_clean = {k: v for k, v in os.environ.items() if "TELEGRAM" not in k}

        async def _run():
            with patch.dict(os.environ, env_clean, clear=True):
                bm.ensure_telegram_bots_running()
                await bm.telegram_bot_task
                self.assertEqual(bm._tg_health_bucket()["primary_restarts"], 0)
                bm.ensure_telegram_bots_running()
                await asyncio.sleep(0)
                self.assertEqual(bm._tg_health_bucket()["primary_restarts"], 1)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
