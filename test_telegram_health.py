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
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, patch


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
    "ensure_telegram_bots_running",
    "send_telegram_alert",
    "_delete_telegram_webhook",
    "_get_telegram_updates",
    "_dispatch_secondary_telegram_alert",
    "run_telegram_bot",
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


if __name__ == "__main__":
    unittest.main()
