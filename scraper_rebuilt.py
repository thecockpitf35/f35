#!/usr/bin/env python3
# =============================================================================
#  AVIATOR DATA SCRAPER  –  PRODUCTION-GRADE HEADLESS CLOUD MONITORING ENGINE
#  Designed for 1000+ continuous rounds without memory leaks or frozen threads.
# =============================================================================

import asyncio
import math
import re
import os
import sys
import json
import hashlib
from runtime_paths import PROJECT_ROOT, config_path, data_dir, effective_config_hash, load_runtime_config, rounds_path
import logging
import shutil
import random
import gc
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit
from typing import Optional

try:
    from zoneinfo import ZoneInfo
    _NAIROBI_TZ = ZoneInfo("Africa/Nairobi")
except Exception:
    _NAIROBI_TZ = timezone(timedelta(hours=3))


def _redact_url(url: object) -> str:
    """Strip query string and fragment before logging URLs to prevent token leaks."""
    text = str(url or "")
    if not text:
        return "unknown"
    try:
        parts = urlsplit(text)
        if parts.scheme and parts.netloc:
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except Exception:
        pass
    return text.split("?", 1)[0].split("#", 1)[0]


def _to_utc_iso(dt: Optional[datetime], timespec: str = "microseconds") -> Optional[str]:
    if dt is None:
        return None
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=_NAIROBI_TZ)
    return aware.astimezone(timezone.utc).isoformat(timespec=timespec)

from logging.handlers import RotatingFileHandler

# ---------------------------------------------------------------------------
# Logging Configuration (Configured first so module initializations are visible)
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(
            str(PROJECT_ROOT / "scraper.log"),
            maxBytes=20_000_000,
            backupCount=5,
            encoding="utf-8",
        ),
    ],
)
logger = logging.getLogger("AviatorCloudScraper")

# ---------------------------------------------------------------------------
# Decoupled, Resilient Imports for Playwright & Stealth
# ---------------------------------------------------------------------------
try:
    from playwright.async_api import async_playwright, Error as PlaywrightError
except ImportError:
    async_playwright = None
    PlaywrightError = Exception

try:
    from playwright_stealth.stealth import Stealth
except ImportError:
    try:
        from playwright_stealth import Stealth
    except ImportError:
        try:
            import playwright_stealth
            class Stealth:
                async def apply_stealth_async(self, context_or_page):
                    if hasattr(playwright_stealth, "stealth_async"):
                        await playwright_stealth.stealth_async(context_or_page)
                    elif hasattr(playwright_stealth, "apply_stealth_async"):
                        await playwright_stealth.apply_stealth_async(context_or_page)
        except ImportError:
            class Stealth:
                async def apply_stealth_async(self, context_or_page):
                    pass

from betting_manager import BettingManager

try:
    from chat_rain_claim import get_chat_rain_claimer, ChatRainClaimer
except Exception:
    get_chat_rain_claimer = None  # type: ignore
    ChatRainClaimer = None  # type: ignore
import db_manager
from strip_tracker import StripTracker
from round_integrity import (
    DurableRoundJournal,
    compute_round_event_id,
    extract_ws_event,
    find_payout_gap,
    is_duplicate_crash_event,
    is_shifted_payout_sequence,
    normalize_utc_dt,
    tail_read_jsonl,
    to_utc_iso as _ri_to_utc_iso,
)
from session_telemetry import SessionTelemetry
from session_manager import SessionManager
from fingerprint import (
    build_stealth_init_script,
    choose_non_correlated_fingerprint,
    detect_host_platform,
    generate_fingerprint,
)
from behavior_rhythm import BehaviorRhythm
from idle_behavior import IdleBehavior

# Initialize SQLite database and auto-sync historical rounds from JSONL if needed
db_manager.init_db()


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # Never call os.kill(pid, 0) on Windows: signal 0 maps to CTRL_C_EVENT
        # and kills the target process or console group.
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _acquire_instance_lock(lock_path: str) -> bool:
    """Acquire an exclusive PID lockfile so two scraper instances cannot double-log."""
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "pid": os.getpid(),
                    "started_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }))
            return True
        except FileExistsError:
            try:
                with open(lock_path, "r", encoding="utf-8") as f:
                    info = json.loads(f.read() or "{}")
                existing_pid = int(info.get("pid") or 0)
            except Exception:
                existing_pid = 0
            if existing_pid == os.getpid():
                return True
            if existing_pid > 0 and _pid_is_alive(existing_pid):
                logger.error(
                    "⛔ Another scraper instance is already running (pid=%d, lock=%s). Refusing to start duplicate writer.",
                    existing_pid, lock_path,
                )
                return False
            # Stale lock from crashed process — remove safely and retry once.
            try:
                os.remove(lock_path)
            except OSError:
                return False
    return False


def _release_instance_lock(lock_path: str) -> None:
    try:
        if not lock_path or not os.path.exists(lock_path):
            return
        with open(lock_path, "r", encoding="utf-8") as f:
            info = json.loads(f.read() or "{}")
        if int(info.get("pid") or 0) == os.getpid():
            os.remove(lock_path)
    except Exception:
        pass

# ---------------------------------------------------------------------------
# Configuration Management
# ---------------------------------------------------------------------------
CONFIG_FILE = str(config_path())
GAME_URL    = "https://ke.sportpesa.com/en/casino/aviator"

def _load_config() -> dict:
    defaults = {
        "game_url":            GAME_URL,
        "round_end_timeout":   420.0,
        "poll_interval":       0.15,
        "data_dir":            "round_data",
        "no_crash_reload":     160.0,     # Reload after 160s without crashes
        "round_stale_after":   100.0,     # Tolerant of long rounds
        "post_crash_delay":    3.0,       # Post-crash safety wait
        "container_timeout":   15.0,
        "first_crash_timeout": 200.0,
        "eval_timeout_base":   3.0,
        "eval_timeout_max":    10.0,
        "reload_cmd_timeout":  30.0,
        "memory_flush_interval": 150,     # Proactively reload page every 150 rounds to flush Chromium memory
        "reload_grace_period": 60.0,
        "silence_threshold":   180.0,
        "game_load_timeout":   300.0,     # Minimum patience for the game UI to appear
        "session_reset_hours": 24.0,      # Legacy alias (fallback when session_ttl_hours not explicitly set)
        "session_ttl_hours":   8.0,       # Proactive session TTL rotation (0 = off)
        "session_max_rounds":  1500,      # Soft round cap per session identity
        "session_max_anomalies": 20,      # HTTP 4xx/5xx anomaly cap per session
        "recovery_max_retries": 3,
        "fingerprint_enabled": True,      # Per-session metadata tracking & self-check
        "fingerprint_selfcheck": True,
        "fingerprint_drift_check": True,
        "spoof_user_agent":    False,     # Default False: let Chrome send its real UA matching Sec-CH-UA/TLS
        "fingerprint_js_override": False, # Default False: avoid Object.defineProperty navigator/screen mismatches
        "browser_channel":     "chrome",  # Prefer installed Google Chrome; falls back cleanly to bundled Chromium
        "apply_playwright_stealth": True, # Set False to test clean native browser without playwright-stealth patches
        "rhythm_jitter_enabled": True,    # Human-like jitter on actions & post-crash delays
        "micro_sleep_enabled": True,      # Idle pause windows deferred during active betting
        "skip_round_enabled":  False,     # Opt-in only; never breaks StripTracker canonical history
        "idle_behavior_enabled": True,    # Harmless background mouse/scroll while idle
        "micro_error_enabled": False,     # Opt-in harmless blank-margin click while idle
        "session_warming":     True,      # One-time homepage->scroll->game on fresh sessions
        "headless":            None,      # Will default intelligently if not set
    }
    raw = load_runtime_config()
    for k, v in raw.items():
        if isinstance(v, dict) and isinstance(defaults.get(k), dict):
            defaults[k].update(v)
        else:
            defaults[k] = v

    bot_cfg = raw.get("bot", {})
    browser_cfg = raw.get("browser", {})
    timing = raw.get("timing", {})
    defaults["game_url"] = browser_cfg.get("game_url", bot_cfg.get("game_url", raw.get("game_url", defaults["game_url"])))
    defaults["headless"] = browser_cfg.get("headless", bot_cfg.get("headless", raw.get("headless", defaults["headless"])))
    defaults["round_end_timeout"] = float(raw.get("round_end_timeout", browser_cfg.get("round_end_timeout", timing.get("round_end_timeout", defaults["round_end_timeout"]))))
    defaults["poll_interval"] = float(raw.get("poll_interval", browser_cfg.get("poll_interval", timing.get("poll_interval", defaults["poll_interval"]))))
    defaults["no_crash_reload"] = float(raw.get("no_crash_reload", timing.get("no_crash_reload", defaults["no_crash_reload"])))
    defaults["round_stale_after"] = float(raw.get("round_stale_after", timing.get("round_stale_after", defaults["round_stale_after"])))
    defaults["post_crash_delay"] = float(raw.get("post_crash_delay", timing.get("post_crash_delay", defaults["post_crash_delay"])))
    defaults["container_timeout"] = float(raw.get("container_timeout", timing.get("container_timeout", defaults["container_timeout"])))
    defaults["first_crash_timeout"] = float(raw.get("first_crash_timeout", timing.get("first_crash_timeout", defaults["first_crash_timeout"])))
    defaults["eval_timeout_base"] = float(raw.get("eval_timeout_base", timing.get("eval_timeout_base", defaults["eval_timeout_base"])))
    defaults["eval_timeout_max"] = float(raw.get("eval_timeout_max", timing.get("eval_timeout_max", defaults["eval_timeout_max"])))
    defaults["reload_cmd_timeout"] = float(raw.get("reload_cmd_timeout", timing.get("reload_cmd_timeout", defaults["reload_cmd_timeout"])))
    defaults["memory_flush_interval"] = int(raw.get("memory_flush_interval", timing.get("memory_flush_interval", defaults["memory_flush_interval"])))
    defaults["reload_grace_period"] = float(raw.get("reload_grace_period", timing.get("reload_grace_period", defaults["reload_grace_period"])))
    defaults["silence_threshold"] = float(raw.get("silence_threshold", defaults["silence_threshold"]))
    defaults["game_load_timeout"] = float(raw.get("game_load_timeout", timing.get("game_load_timeout", defaults["game_load_timeout"])))
    if "session_reset_hours" in raw:
        defaults["session_reset_hours"] = float(raw.get("session_reset_hours", defaults["session_reset_hours"]))
    if "session_ttl_hours" in raw:
        defaults["session_ttl_hours"] = float(raw["session_ttl_hours"])
    elif "session_reset_hours" in raw:
        defaults["session_ttl_hours"] = float(raw["session_reset_hours"])
    defaults["session_max_rounds"] = int(raw.get("session_max_rounds", defaults["session_max_rounds"]))
    defaults["session_max_anomalies"] = int(raw.get("session_max_anomalies", defaults["session_max_anomalies"]))
    defaults["recovery_max_retries"] = int(raw.get("recovery_max_retries", defaults["recovery_max_retries"]))
    defaults["fingerprint_enabled"] = bool(raw.get("fingerprint_enabled", browser_cfg.get("fingerprint_enabled", defaults["fingerprint_enabled"])))
    defaults["fingerprint_selfcheck"] = bool(raw.get("fingerprint_selfcheck", browser_cfg.get("fingerprint_selfcheck", defaults["fingerprint_selfcheck"])))
    defaults["fingerprint_drift_check"] = bool(raw.get("fingerprint_drift_check", browser_cfg.get("fingerprint_drift_check", defaults["fingerprint_drift_check"])))
    defaults["spoof_user_agent"] = bool(raw.get("spoof_user_agent", browser_cfg.get("spoof_user_agent", defaults["spoof_user_agent"])))
    defaults["fingerprint_js_override"] = bool(raw.get("fingerprint_js_override", browser_cfg.get("fingerprint_js_override", defaults["fingerprint_js_override"])))
    defaults["browser_channel"] = str(raw.get("browser_channel", browser_cfg.get("browser_channel", defaults["browser_channel"])) or "").strip()
    defaults["apply_playwright_stealth"] = bool(raw.get("apply_playwright_stealth", browser_cfg.get("apply_playwright_stealth", defaults["apply_playwright_stealth"])))
    defaults["rhythm_jitter_enabled"] = bool(raw.get("rhythm_jitter_enabled", bot_cfg.get("rhythm_jitter_enabled", defaults["rhythm_jitter_enabled"])))
    defaults["micro_sleep_enabled"] = bool(raw.get("micro_sleep_enabled", bot_cfg.get("micro_sleep_enabled", defaults["micro_sleep_enabled"])))
    defaults["skip_round_enabled"] = bool(raw.get("skip_round_enabled", bot_cfg.get("skip_round_enabled", defaults["skip_round_enabled"])))
    defaults["idle_behavior_enabled"] = bool(raw.get("idle_behavior_enabled", bot_cfg.get("idle_behavior_enabled", defaults["idle_behavior_enabled"])))
    defaults["micro_error_enabled"] = bool(raw.get("micro_error_enabled", bot_cfg.get("micro_error_enabled", defaults["micro_error_enabled"])))
    defaults["session_warming"] = bool(raw.get("session_warming", browser_cfg.get("session_warming", defaults["session_warming"])))
    return defaults

CFG = _load_config()
logger.info(
    "Runtime config loaded: path=%s hash=%s dry_run=%s auto_bet=%s",
    CONFIG_FILE,
    effective_config_hash(CFG),
    bool((CFG.get("bot") or {}).get("dry_run", True)),
    bool((CFG.get("bot") or {}).get("auto_bet", False)),
)

# Output Directory Initialization
DATA_DIR = str(data_dir(CFG))
os.makedirs(DATA_DIR, exist_ok=True)
JSONL_PATH = str(rounds_path(CFG))
os.makedirs(os.path.dirname(os.path.abspath(JSONL_PATH)), exist_ok=True)
RECONCILE_AUDIT_PATH = os.path.join(DATA_DIR, "reconciliation_audit.jsonl")
_JOURNAL = DurableRoundJournal(JSONL_PATH, RECONCILE_AUDIT_PATH)

def _get_last_recorded_round() -> Optional[dict]:
    if not os.path.exists(JSONL_PATH):
        return None
    try:
        with open(JSONL_PATH, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - 1024 * 1024))
            payload = f.read().decode("utf-8", errors="replace")
        lines = payload.splitlines()
        if size > 1024 * 1024 and lines:
            lines = lines[1:]
        for line in reversed(lines):
            line = line.strip()
            if line:
                try:
                    record = json.loads(line)
                    if isinstance(record, dict):
                        return record
                except Exception:
                    continue
    except Exception as e:
        logger.warning(f"Failed to read last recorded round from {JSONL_PATH}: {e}")
    return None

# ---------------------------------------------------------------------------
# Highly-Optimized JavaScript Evaluator Scripts (Low Overhead)
# ---------------------------------------------------------------------------
JS_GET_PLAYER_COUNT = r"""() => {
    const el = document.querySelector('.player-count, .players-count, [class*="player-count"]');
    if (el) {
        const n = parseInt(el.innerText.trim().replace(/,/g,''), 10);
        return isNaN(n) ? 0 : n;
    }
    return 0;
}"""

JS_GET_TOTAL_WIN = r"""() => {
    const el = document.querySelector('app-total-win-widget div.header span.cashout-value, span.cashout-value, .cashout-value');
    if (el) {
        const v = parseFloat(el.innerText.trim().replace(/,/g,''));
        return isNaN(v) ? 0.0 : v;
    }
    return 0.0;
}"""

JS_GET_BETS_LIST = r"""() => {
    // Confirmed live DOM (Spribe bets list):
    //   app-bets-list-item > .bet-list-item
    //     .bet-list-item-column.player > img.avatar + div.username   (e.g. "2***5")
    //     .bet-list-item-column.bet > app-bet-amount > div           (e.g. "60,000.00")
    //     .bet-list-item-column.x > div[appcoloredmultiplier]        (e.g. "1.06x")
    //     .bet-list-item-column.win
    const items = [];
    const rows = document.querySelectorAll(
        'cdk-virtual-scroll-viewport app-bets-list-item, div.cdk-virtual-scroll-content-wrapper app-bets-list-item, app-bets-list-item'
    );
    for (const row of rows) {
        const betDiv = row.querySelector(
            '.bet-list-item-column.bet app-bet-amount div, .bet-list-item-column.bet div, app-bet-amount div'
        );
        let bet = betDiv ? parseFloat(String(betDiv.innerText || '').replace(/,/g, '').trim()) || 0 : 0;

        const xDiv = row.querySelector(
            '.bet-list-item-column.x div[appcoloredmultiplier], .bet-list-item-column.x div'
        );
        let co = 0;
        if (xDiv && String(xDiv.innerText || '').trim()) {
            co = parseFloat(String(xDiv.innerText).replace(/x/gi, '').trim()) || 0;
        }

        const winDiv = row.querySelector('.bet-list-item-column.win');
        let win = 0;
        if (winDiv && String(winDiv.innerText || '').trim()) {
            win = parseFloat(String(winDiv.innerText).replace(/,/g, '').trim()) || 0;
        }

        // Locked selector: div.username inside .bet-list-item-column.player
        let player = '';
        const un = row.querySelector('.bet-list-item-column.player .username, div.username');
        if (un) {
            player = String(un.innerText || un.textContent || '').trim();
        }
        if (!player) {
            const col = row.querySelector('.bet-list-item-column.player');
            if (col) {
                const raw = String(col.innerText || col.textContent || '').trim();
                const m = raw.match(/[\w*]{2,16}/);
                if (m) player = m[0];
            }
        }

        if (bet > 0) {
            items.push({
                bet: bet,
                cashout_mult: co,
                win_amount: win,
                player_id: player || null
            });
        }
    }
    return items.slice(0, 50);
}"""

JS_GET_BETS_COUNTS = r"""() => {
    const selectors = [
        'span.bets-count',
        '.bets-count',
        '[class*="bets-count"]',
        '[class*="bet-count"]',
        '.all-bets-block .count',
    ];
    for (const sel of selectors) {
        const el = document.querySelector(sel);
        if (el) {
            const txt = String(el.innerText || el.textContent || '').trim();
            if (txt && /\d/.test(txt)) return txt;
        }
    }
    return '';
}"""

# Deduplicated payout-bubble reader: avoids double-counting nested <div class="payout"><app-bubble-multiplier> elements.
JS_GET_PAYOUTS_DEDUP = r"""() => {
    const container = document.querySelector(
        '.payouts-block, app-payouts-block, .payouts-wrapper, .payouts-slider, ' +
        '.payout-list, .result-history, .payouts, div.payouts, app-stats-widget, .stats-widget'
    ) || document.querySelector('.bubble-multiplier-wrapper, [class*="payout"]') || document.body;
    if (!container) return { status: 'no_container', values: [], sig: '' };

    const selectorGroups = [
        '.payouts-block .payout, app-payouts-block .payout, .payouts-wrapper .payout, .payouts div.payout',
        'app-bubble-multiplier, .bubble-multiplier',
        '[class*="payout-item"], [class*="bubble-multiplier"] div, .bubble-multiplier-wrapper div',
    ];
    let elList = [];
    for (const sel of selectorGroups) {
        const found = Array.from(container.querySelectorAll(sel));
        if (found.length > 0) {
            elList = found;
            break;
        }
    }
    if (elList.length === 0) return { status: 'empty_container', values: [], sig: '' };

    // Drop any descendant whose ancestor is already in elList to prevent double-counting.
    const elSet = new Set(elList);
    const topEls = elList.filter((el) => {
        let p = el.parentElement;
        while (p && p !== container) {
            if (elSet.has(p)) return false;
            p = p.parentElement;
        }
        return true;
    });

    const values = [];
    for (const el of topEls) {
        const txt = String(el.innerText || el.textContent || '').replace(/x/gi, '').trim();
        const m = txt.match(/^\d+(?:\.\d+)?$/);
        if (!m) continue;
        const val = parseFloat(m[0]);
        if (!isNaN(val) && val >= 1.0 && val <= 1000000) {
            values.push(val);
        }
    }
    return {
        status: 'success',
        values: values,
        sig: values.slice(0, 5).map((v) => v.toFixed(2)).join('|'),
    };
}"""

# ---------------------------------------------------------------------------
# JavaScript MutationObserver Script to Listen for Crash Events inside DOM
# ---------------------------------------------------------------------------
JS_INJECT_MUTATION_OBSERVER = r"""() => {
    try {
        const findContainer = () => document.querySelector(
            '.payouts-block, app-payouts-block, .payouts-wrapper, .payouts-slider, ' +
            '.payout-list, .result-history, .payouts, div.payouts, app-stats-widget, .stats-widget'
        ) || document.querySelector('.bubble-multiplier-wrapper, [class*="payout"]');

        const target = findContainer() || document.querySelector('app-game, app-stage, .stage-board, .game-container, app-root') || document.body;
        if (!target) return "target_not_found";

        if (window._crashObserver && window._crashObserverTarget === target && target.isConnected) {
            return "already_active";
        }

        if (window._crashObserver) {
            try { window._crashObserver.disconnect(); } catch (e) {}
            window._crashObserver = null;
        }

        window._crashObserverTarget = target;
        // Preserve previous signature across re-attaches so framework reflows never cause false fires.
        if (typeof window._lastDetectedPayoutStr !== 'string') window._lastDetectedPayoutStr = "";
        if (typeof window._lastDetectedPayoutSig !== 'string') window._lastDetectedPayoutSig = "";

        const readDedupSig = () => {
            const container = findContainer() || target;
            if (!container) return null;
            const selectorGroups = [
                '.payouts-block .payout, app-payouts-block .payout, .payouts-wrapper .payout, .payouts div.payout',
                'app-bubble-multiplier, .bubble-multiplier',
                '[class*="payout-item"], [class*="bubble-multiplier"] div, .bubble-multiplier-wrapper div',
            ];
            let elList = [];
            for (const sel of selectorGroups) {
                const found = Array.from(container.querySelectorAll(sel));
                if (found.length > 0) {
                    elList = found;
                    break;
                }
            }
            if (elList.length === 0) return null;
            const elSet = new Set(elList);
            const topEls = elList.filter((el) => {
                let p = el.parentElement;
                while (p && p !== container) {
                    if (elSet.has(p)) return false;
                    p = p.parentElement;
                }
                return true;
            });
            const values = [];
            for (const el of topEls) {
                const txt = String(el.innerText || el.textContent || '').replace(/x/gi, '').trim();
                const m = txt.match(/^\d+(?:\.\d+)?$/);
                if (!m) continue;
                const val = parseFloat(m[0]);
                if (!isNaN(val) && val >= 1.0 && val <= 1000000) {
                    values.push(val);
                }
            }
            if (values.length === 0) return null;
            return {
                head: values[0].toFixed(2),
                sig: values.slice(0, 6).map((v) => v.toFixed(2)).join('|'),
            };
        };

        const notifyCallback = (valStr, sig) => {
            if (!valStr || !sig) return;
            const cb = window.onDomCrashValueDetected ||
                       (window.top && window.top.onDomCrashValueDetected) ||
                       (window.parent && window.parent.onDomCrashValueDetected);
            if (typeof cb === 'function') {
                try { cb(valStr, sig); } catch (e) {}
            }
        };

        // Prime signature silently on first attach without firing a fake crash event.
        if (!window._lastDetectedPayoutSig) {
            const initial = readDedupSig();
            if (initial) {
                window._lastDetectedPayoutStr = initial.head;
                window._lastDetectedPayoutSig = initial.sig;
            }
        }

        const observer = new MutationObserver(() => {
            try {
                const snap = readDedupSig();
                if (!snap) return;
                // Trigger ONLY on verified value-sequence change — NEVER on bare DOM node replacement.
                if (snap.sig !== window._lastDetectedPayoutSig) {
                    window._lastDetectedPayoutStr = snap.head;
                    window._lastDetectedPayoutSig = snap.sig;
                    notifyCallback(snap.head, snap.sig);
                }
            } catch (err) {}
        });

        observer.observe(target, { childList: true, subtree: true, characterData: true });
        window._crashObserver = observer;
        window._crashObserverActive = true;
        return "observer_injected";
    } catch (e) {
        return "error: " + e.message;
    }
}"""

# ---------------------------------------------------------------------------
# Adaptive Network Latency Tracker
# ---------------------------------------------------------------------------
class LatencyTracker:
    def __init__(self):
        self.ema_seconds = 0.15
        self.alpha = 0.2
        self.last_success: Optional[datetime] = None
        self.consecutive_failures = 0

    def record_success(self, elapsed: float):
        self.ema_seconds = (self.alpha * elapsed) + (1 - self.alpha) * self.ema_seconds
        self.last_success = datetime.now()
        self.consecutive_failures = 0

    def record_failure(self):
        self.consecutive_failures += 1

    def adaptive_timeout(self, base: float, hard_max: float) -> float:
        if self.ema_seconds <= 0.5:
            return base
        scaled = base * min(self.ema_seconds / 0.3, 4.0)
        return min(max(scaled, base), hard_max)

LATENCY = LatencyTracker()

# ---------------------------------------------------------------------------
# Safe Context Evaluation Wrappers
# ---------------------------------------------------------------------------
async def safe_frame_eval(frame, js: str, default=None, timeout: float = 3.0):
    if not frame:
        return default
    t0 = asyncio.get_event_loop().time()
    eff_timeout = LATENCY.adaptive_timeout(timeout, CFG.get("eval_timeout_max", 10.0))
    try:
        result = await asyncio.wait_for(frame.evaluate(js), timeout=eff_timeout)
        LATENCY.record_success(asyncio.get_event_loop().time() - t0)
        return result
    except asyncio.TimeoutError:
        LATENCY.record_failure()
        return default
    except Exception:
        LATENCY.record_failure()
        return default

# ---------------------------------------------------------------------------
# Robust Data Persistence Layer
# ---------------------------------------------------------------------------
def save_round(
    record: dict,
    *,
    assign_round_number: bool = False,
    strip_head: Optional[list] = None,
) -> Optional[dict]:
    """
    Persist a round through the authoritative SQLite data center (`db_manager.ingest_round`),
    which validates, deduplicates, quarantines rejects, and atomically mirrors only accepted
    canonical rows to JSONL. Returns the accepted canonical record dict (or None if rejected).
    """
    res = db_manager.ingest_round(
        record,
        assign_round_number=assign_round_number,
        jsonl_mirror_path=JSONL_PATH,
        allow_jsonl_mirror=True,
        strip_head=strip_head,
    )
    if not res.get("accepted"):
        logger.debug(
            "⏭️ Canonical DB rejected round (reason=%s, src=%s, mult=%s)",
            res.get("reason"),
            record.get("crash_detected_source"),
            record.get("crash_multiplier"),
        )
        return None
    canonical = res.get("record") or record
    rnum = res.get("round_number")
    if res.get("mirror_error"):
        logger.warning("⚠️ Round #%s committed to SQLite but JSONL mirror failed: %s", rnum, res["mirror_error"])
    logger.info(
        "✅ Round #%s processed (%s) → Crash: %sx | SQLite canonical -> mirror %s",
        rnum,
        canonical.get("crash_detected_source", "history_strip"),
        canonical.get("crash_multiplier"),
        JSONL_PATH,
    )
    return canonical

# ---------------------------------------------------------------------------
# Rebuilt Aviator Scraper (Autonomous Headless-First Mode)
# ---------------------------------------------------------------------------
class AviatorScraper:
    def __init__(self):
        self.page       : Optional[object] = None
        self.game_frame : Optional[object] = None
        self.context    : Optional[object] = None
        self.playwright : Optional[object] = None
        # expose_function is page-scoped; do not repeat that CDP call on every poll.
        self._dom_callback_page = None
        self._ws_context_bound = False

        # Initialize round number from canonical SQLite DB (fallback JSONL only if DB is empty)
        db_tail = db_manager.get_recent_rounds(limit=1)
        if db_tail:
            self.round_number = int(db_tail[0].get("round_number") or 0)
            logger.info(f"📈 Initialized round number from canonical SQLite DB: #{self.round_number}")
        else:
            last_round = _get_last_recorded_round()
            if last_round:
                self.round_number = int(last_round.get("round_number") or 0)
                logger.info(f"📈 Initialized round number from JSONL history: #{self.round_number}")
            else:
                self.round_number = 0

        self._instance_lock_path = os.path.join(DATA_DIR, "scraper.lock")
        self._strip_wake_event: Optional[asyncio.Event] = None
        self._strip_tracker: Optional[StripTracker] = None
        self._last_strip_catchup_count = 0

        # Initialize proactive memory flush round threshold relative to current round_number
        self._next_flush_round = self.round_number + CFG.get("memory_flush_interval", 200)

        self.round_active        = False
        self._cooldown_active    = False
        self._round_debounce_until : Optional[datetime] = None
        self._round_start_time   : Optional[datetime] = None
        self._round_ended        = False
        self._round_end_inflight = False
        self._round_end_timer    : Optional[asyncio.Task] = None
        self._current_round_id   = 0
        self._active_round_id    = 0
        self._current_server_round_id = ""
        self._counter_resume_at = 0.0
        self._last_dispatched_mult: Optional[float] = None
        self._last_dispatched_time: Optional[datetime] = None
        self._last_dispatched_server_round_id = ""
        self._last_dispatched_dom_sig = ""
        self._last_dom_sig_seen = ""
        self._pending_reconcile_key = ""
        self._pending_reconcile_hits = 0
        self._last_reconcile_alert_time: Optional[datetime] = None

        self._save_lock          = asyncio.Lock()
        self._recovery_in_progress = False

        self.ws_tracker = {
            "in_round":      False,
            "current_max":   0.0,
            "last_value":    0.0,
            "round_settled": False,
        }

        # Player Ticker Counters
        self.player_count_peak           = 0
        self.player_count_min_after_peak = 999999
        self.peak_reached                = False
        self.player_count_final          = 0
        self.total_win_peak              = 0.0

        # Dynamic Numerator Layout State Parameters
        self.live_bets_peak       = 0
        self.live_bets_at_crash   = 0
        self.last_raw_bets_string = ""

        self._history_count = 0
        self._history_first_value = 0.0
        self._last_crash_time = None
        self._keep_alive_task    : Optional[asyncio.Task] = None
        self._health_task        : Optional[asyncio.Task] = None
        self._live_bets_task     : Optional[asyncio.Task] = None
        self._dom_watchdog_task  : Optional[asyncio.Task] = None
        self._reconciler_task    : Optional[asyncio.Task] = None
        self._player_task        : Optional[asyncio.Task] = None
        self._total_win_task     : Optional[asyncio.Task] = None
        self._heartbeat_task     : Optional[asyncio.Task] = None
        self._background_tasks   : set[asyncio.Task] = set()

        self._running = True
        self.ws_connected = False
        self._active_game_ws = None
        self._last_ws_activity   : Optional[datetime] = None
        self._last_poll_success  : Optional[datetime] = None
        self._lost_rounds = 0
        self._lost_rounds_log = os.path.join(DATA_DIR, "lost_rounds.jsonl")

        self._reloading = False
        self._recovery_lock: Optional[asyncio.Lock] = None
        self._action_lock = asyncio.Lock()
        self._last_action_end = 0.0
        self._failed_starts = 0
        self._last_login_attempt = None
        self._login_submits = 0
        self._login_alert_sent = False
        self._load_error = None
        self._load_error_url: Optional[str] = None
        self._response_context_bound = False
        self._close_context_bound = False
        self._browser_closed_event = False
        self._intentional_page_close = False
        self._browser_relaunch_count = 0
        self._last_browser_relaunch_ts = 0.0
        self._recovery_paused_betting = False
        self._recovery_pause_reason = ""
        self._recovery_confirm_rounds = 0
        self._recovery_confirm_rounds_required = int(CFG.get("recovery_confirm_rounds", 2) or 2)
        self._recovery_interrupted_seq = False
        self._recovery_interrupted_seq_alerted = False
        self._recovery_hold_waiting_logged = False
        self._last_recovery_ts = 0.0
        self._recovery_retries = 0
        self._last_drift_check_ts = 0.0
        self._micro_sleep_until: Optional[float] = None
        self._skip_next_round_action = False
        self._ttl_recovery_scheduled = False

        # Session-aware stealth & lifecycle subsystems (Phases 0-6)
        self.telemetry = SessionTelemetry(os.path.join(DATA_DIR, "session_telemetry.jsonl"))
        self.session_manager = SessionManager(
            profile_dir=str(PROJECT_ROOT / "profile"),
            ttl_hours=float(CFG.get("session_ttl_hours", 8.0)),
            max_rounds=int(CFG.get("session_max_rounds", 1500)),
            max_http_anomalies=int(CFG.get("session_max_anomalies", 20)),
            marker_dir=str(PROJECT_ROOT),
        )
        self.session_id: Optional[str] = None
        self.session_started_at: Optional[datetime] = None
        self.session_fingerprint: Optional[dict] = self.session_manager.load_fingerprint()
        self._last_session_fingerprint: Optional[dict] = self.session_fingerprint
        self.rhythm = BehaviorRhythm()
        self.idle_behavior: Optional[IdleBehavior] = None

        self._recently_reloaded = False
        self._reload_time = None
        self._last_reload_completed_time = None
        self._reload_grace_period = float(CFG.get("reload_grace_period", 55.0))

        # Standalone Betting Manager
        self.betting_manager = BettingManager(None, CFG)
        self.betting_manager.scraper = self

        # Chat Rain claimer (optional, isolated — never blocks AGM)
        self.chat_rain = None
        try:
            if get_chat_rain_claimer is not None:
                self.chat_rain = get_chat_rain_claimer(CFG)
                # Wire Telegram notify through betting manager when available
                if self.chat_rain and self.betting_manager:
                    async def _rain_notify(msg: str):
                        try:
                            await self.betting_manager.send_telegram_alert(msg)
                        except Exception:
                            pass
                    self.chat_rain.notify = _rain_notify
                    # Allow BM to record live stakes into rain window
                    setattr(self.betting_manager, "chat_rain", self.chat_rain)
        except Exception as _rain_init_err:
            logger.debug(f"Chat rain claimer not active: {_rain_init_err}")
            self.chat_rain = None

        # Heartbeat & remote control variables
        self.system_mode = "RUNNING" # Modes: "RUNNING", "STOPPED", "SLEEP", "SCRAPING_ONLY"
        self._last_heartbeat_alert_time = None
        self._manual_reload_in_progress = False
        self._manual_reload_chat_id = None
        self._diag = {
            "frame_selections":        0,
            "frame_validations_ok":    0,
            "observer_injections":     0,
            "observer_verified":       0,
            "ws_frames_received":      0,
            "crash_events_dispatched": 0,
            "rounds_persisted":        0,
        }

    def _decode_multiplier(self, raw) -> Optional[float]:
        return extract_ws_event(raw).get("multiplier")

    def _on_bluebox_ws(self, ws):
        safe_url = _redact_url(getattr(ws, "url", ""))
        url_lower = safe_url.lower()
        logger.info(f"🔌 WebSocket created / detected: {safe_url}")

        # Ignore unrelated auxiliary sockets so they cannot hijack or sever game tracking.
        is_game_socket = any(
            x in url_lower
            for x in ("bluebox/websocket", "spribegaming.com", "spribe", "aviator")
        )
        if not is_game_socket:
            logger.debug(f"ℹ️ Ignoring non-game WebSocket: {safe_url}")
            return

        logger.info(f"🌐 BlueBox WebSocket Handshake intercepted: {safe_url}")
        self.ws_connected = True
        self._last_ws_activity = datetime.now()
        if "bluebox" in url_lower or "spribegaming" in url_lower or self._active_game_ws is None:
            self._active_game_ws = ws

        def _frame_handler(payload):
            self._on_bluebox_frame(payload, ws=ws)

        def _close_handler():
            self._on_bluebox_ws_close(ws)

        ws.on("framereceived", _frame_handler)
        ws.on("close", _close_handler)

    def _on_bluebox_ws_close(self, ws=None):
        active_ws = getattr(self, "_active_game_ws", None)
        safe_url = _redact_url(getattr(ws, "url", "")) if ws is not None else ""
        if ws is None or active_ws is None or ws == active_ws:
            logger.warning(f"⚠️ Primary BlueBox Game WebSocket severed connectivity{f': {safe_url}' if safe_url else ''}.")
            self.ws_connected = False
            self._active_game_ws = None
        else:
            logger.debug(f"ℹ️ Auxiliary WebSocket closed: {safe_url}")

    def _in_bounce_guard(self, now: datetime) -> bool:
        """Short sub-second debounce against duplicate crash callbacks for the SAME round."""
        until = getattr(self, "_round_debounce_until", None)
        return until is not None and now < until

    def _capture_round_snapshot(self, crash_val: float, end_time: datetime, server_round_id: str = "") -> dict:
        """Synchronously snapshot all mutable per-round counters BEFORE any await."""
        sid = str(server_round_id or self._current_server_round_id or "").strip()
        snap = {
            "round_number": int(self.round_number),
            "round_start_time": self._round_start_time,
            "round_end_time": end_time,
            "crash_multiplier": float(crash_val),
            "server_round_id": sid,
            "player_count_peak": int(self.player_count_peak or 0),
            "player_count_min_after_peak": int(self.player_count_min_after_peak if self.player_count_min_after_peak < 999999 else (self.player_count_final or 0)),
            "player_count_final": int(self.player_count_final or 0),
            "total_win_peak_kes": float(self.total_win_peak or 0.0),
            "total_bets_placed": int(self.live_bets_peak or 0),
            "bets_lost": int(self.live_bets_at_crash or 0),
            "bets_count_raw_last": str(self.last_raw_bets_string or ""),
        }
        # Reset live per-round accumulators immediately so a fast next round cannot corrupt this snapshot.
        self.player_count_peak = 0
        self.player_count_min_after_peak = 999999
        self.peak_reached = False
        self.player_count_final = 0
        self.total_win_peak = 0.0
        self.live_bets_peak = 0
        self.live_bets_at_crash = 0
        self.last_raw_bets_string = ""
        self._current_server_round_id = ""
        # Skip the just-finished round's leftover on-screen totals
        self._counter_resume_at = time.monotonic() + 2.0
        return snap

    def _can_poll_counters(self) -> bool:
        """Poll during a tracked round, or between strip-detected crashes after a short settle."""
        return bool(self.round_active) or time.monotonic() >= getattr(self, "_counter_resume_at", 0.0)

    def _on_bluebox_frame(self, payload, ws=None):
        now = datetime.now()
        self._last_ws_activity = now
        self._verify_manual_reload_live()
        ev = extract_ws_event(payload)
        mult = ev.get("multiplier")
        srv_id = str(ev.get("server_round_id") or "").strip()
        is_crash = bool(ev.get("is_crash"))

        if srv_id and not self._current_server_round_id:
            self._current_server_round_id = srv_id

        if mult is None:
            return
        self._diag["ws_frames_received"] += 1

        # If this websocket yielded a valid multiplier, it is definitively our active game stream!
        if ws is not None:
            self._active_game_ws = ws
            self.ws_connected = True

        # Fast-path explicit server crash event: record telemetry & wake the StripTracker loop.
        # WebSocket NEVER creates or writes rounds directly — the ordered history strip is sole authority.
        if is_crash and mult >= 1.0:
            effective_sid = srv_id or self._current_server_round_id
            if effective_sid and db_manager.has_server_round_id(effective_sid):
                logger.debug("WS crash event carried already-committed server_round_id=%s; ignoring stale ID.", effective_sid)
                self._current_server_round_id = ""
            elif effective_sid and not self._current_server_round_id:
                self._current_server_round_id = effective_sid
            self._last_crash_time = now
            self.ws_tracker["in_round"] = False
            self.ws_tracker["round_settled"] = True
            self.ws_tracker["current_max"] = 0.0
            self.round_active = False
            wake = getattr(self, "_strip_wake_event", None)
            if wake is not None:
                wake.set()
            return

        tracker = self.ws_tracker
        in_round = bool(tracker.get("in_round", False))
        if mult >= 1.0:
            if not in_round and self._in_bounce_guard(now):
                if not srv_id or srv_id == self._last_dispatched_server_round_id:
                    return

            if not in_round:
                if self._round_end_timer and not self._round_end_timer.done():
                    self._round_end_timer.cancel()
                    self._round_end_timer = None
                self._active_round_id += 1
                self._current_round_id = self._active_round_id
                # Only adopt WS server_round_id if it has not already been committed to canonical DB.
                self._current_server_round_id = srv_id if (srv_id and not db_manager.has_server_round_id(srv_id)) else ""
                self._round_ended = False
                self._round_end_inflight = False
                self.round_active = True
                self._round_start_time = now

                # Reset per-round telemetry accumulators cleanly
                self.player_count_peak = 0
                self.player_count_min_after_peak = 999999
                self.peak_reached = False
                self.player_count_final = 0
                self.total_win_peak = 0.0
                self.live_bets_peak = 0
                self.live_bets_at_crash = 0
                self.last_raw_bets_string = ""

                tracker["in_round"] = True
                tracker["round_settled"] = False
                tracker["current_max"] = mult
                logger.info(
                    f"🛫 Active round telemetry initiated"
                    f"{f' (srv={self._current_server_round_id})' if self._current_server_round_id else ''}. Multiplier climbing..."
                )
                self._round_end_timer = asyncio.ensure_future(
                    self._round_end_timeout_handler()
                )
            else:
                if srv_id and not self._current_server_round_id and not db_manager.has_server_round_id(srv_id):
                    self._current_server_round_id = srv_id
                if mult > tracker.get("current_max", 0.0):
                    tracker["current_max"] = mult
            tracker["last_value"] = mult
            return
        tracker["last_value"] = mult

    # ---------------------------------------------------------------------------
    # Exposed DOM Callback – Wake-only signal for the single StripTracker writer
    # ---------------------------------------------------------------------------
    def _on_dom_crash_value_detected(self, val_str: str, dom_sig: str = ""):
        """
        Wake-only callback mapped into Chrome's window context.
        NEVER writes or dispatches rounds directly (eliminating dom_observer -> dom_observer duplicates);
        it wakes the authoritative StripTracker loop for low-latency strip confirmation.
        """
        try:
            sig_str = str(dom_sig or "").strip()
            if sig_str and self._last_dom_sig_seen and not is_shifted_payout_sequence(self._last_dom_sig_seen, sig_str):
                return
            self._last_dom_sig_seen = sig_str
            wake = getattr(self, "_strip_wake_event", None)
            if wake is not None:
                wake.set()
        except Exception as e:
            logger.debug(f"DOM wake signal ignored: {val_str} ({e})")

    def _dispatch_round_end(
        self,
        crash_val: float,
        source: str = "unknown",
        server_round_id: str = "",
        dom_sig: str = "",
    ):
        if self._round_ended or self._round_end_inflight:
            return
        if self.ws_tracker.get("round_settled", False):
            return
        now = datetime.now()
        self._round_end_inflight = True
        self._diag["crash_events_dispatched"] += 1
        eff_sid = str(server_round_id or self._current_server_round_id or "").strip()
        snapshot = self._capture_round_snapshot(crash_val, end_time=now, server_round_id=eff_sid)

        self._last_dispatched_mult = float(crash_val)
        self._last_dispatched_time = now
        self._last_dispatched_server_round_id = eff_sid
        if dom_sig:
            self._last_dispatched_dom_sig = dom_sig
        self._round_debounce_until = now + timedelta(milliseconds=350)

        if self._round_end_timer and not self._round_end_timer.done():
            self._round_end_timer.cancel()
            self._round_end_timer = None
        self.ws_tracker["in_round"] = False
        self.ws_tracker["round_settled"] = True
        self.ws_tracker["current_max"] = 0.0
        self.round_active = False
        self._round_ended = True
        self._spawn_background(self._on_round_end(crash_val, source=source, snapshot=snapshot))

    async def _round_end_timeout_handler(self):
        hard_ceiling = CFG["round_end_timeout"]
        stale_after  = CFG["round_stale_after"]
        check_every  = 5.0
        elapsed = 0.0
        recovery_triggered = False
        while elapsed < hard_ceiling:
            await asyncio.sleep(check_every)
            elapsed += check_every
            if not self.round_active or self._round_ended or self._round_end_inflight:
                return
            now = datetime.now()
            last_ws   = self._last_ws_activity  or datetime.min
            last_poll = self._last_poll_success or datetime.min
            idle = (now - max(last_ws, last_poll)).total_seconds()
            if idle > stale_after and not recovery_triggered:
                recovery_triggered = True
                logger.warning(f"⚠️ Round #{self.round_number} activity idle for {idle:.0f}s. Triggering reload recovery to restore stream...")
                asyncio.ensure_future(self._force_reload())
                return
                    
        if self.round_active and not self._round_ended and not self._round_end_inflight:
            self._record_lost_round(reason="hard_ceiling_timeout")
            self.round_active = False
            self._round_ended = True
            self.ws_tracker["in_round"] = False
            self.ws_tracker["round_settled"] = True
            logger.warning(f"⚠️ Hard ceiling timeout reached ({hard_ceiling:.0f}s). Triggering self-healing reload...")
            asyncio.ensure_future(self._force_reload())

    def _record_lost_round(self, reason: str):
        self._lost_rounds += 1
        entry = {
            "lost_round_number": self.round_number,
            "reason": reason,
            "timestamp": _to_utc_iso(datetime.now()),
            "round_start_time": _to_utc_iso(self._round_start_time) if self._round_start_time else None,
        }
        try:
            with open(self._lost_rounds_log, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
                f.flush()
        except Exception:
            pass
        _JOURNAL.write_audit("LOST_ROUND", entry)

    async def _salvage_missed_round(
        self,
        crash_val: float,
        server_round_id: str = "",
        dom_sig: str = "",
        source: str = "dom_salvage",
    ):
        """Disabled as a writer: wake StripTracker instead of creating competing round records."""
        wake = getattr(self, "_strip_wake_event", None)
        if wake is not None:
            wake.set()
        logger.debug("Salvage call redirected to StripTracker wake (src=%s, mult=%s).", source, crash_val)

    async def _recover_missed_rounds(self):
        """Disabled as a writer: StripTracker performs deterministic reload/restart catch-up."""
        wake = getattr(self, "_strip_wake_event", None)
        if wake is not None:
            wake.set()
        logger.info("ℹ️ Reload catch-up delegated to authoritative StripTracker loop.")
        return

    async def _apply_reconciled_gap(self, gap: dict, last_rounds: list, dom_mults: list) -> None:
        """Persist missing rounds detected by the continuous sequence reconciler with audit logging."""
        kind = str(gap.get("kind") or "")
        missing = [float(x) for x in (gap.get("missing") or [])]
        if not missing:
            return
        now_utc = datetime.now(timezone.utc)

        if kind == "interior_gap":
            left_idx = int(gap["left_rec_idx"])
            right_idx = int(gap["right_rec_idx"])
            left_rec = last_rounds[left_idx]
            right_rec = last_rounds[right_idx]
            left_dt = normalize_utc_dt(left_rec.get("round_end_time") or left_rec.get("timestamp"), default_tz=_NAIROBI_TZ) or (now_utc - timedelta(seconds=20))
            right_dt = normalize_utc_dt(right_rec.get("round_end_time") or right_rec.get("timestamp"), default_tz=_NAIROBI_TZ) or now_utc
            if right_dt <= left_dt:
                right_dt = left_dt + timedelta(seconds=max(2.0, 2.0 * len(missing)))
            span = (right_dt - left_dt).total_seconds()
            fp = f"int|{left_rec.get('round_number', left_idx)}|{right_rec.get('round_number', right_idx)}|{'-'.join(f'{m:.2f}' for m in missing)}"
            if _JOURNAL.has_fingerprint(fp):
                return
            async with self._save_lock:
                for i, mult in enumerate(missing, start=1):
                    end_utc = left_dt + timedelta(seconds=span * (i / (len(missing) + 1)))
                    start_utc = end_utc - timedelta(seconds=min(span / (len(missing) + 1), max(1.5, 4.0 + 3.0 * math.log(max(mult, 1.0)))))
                    self.round_number += 1
                    rnum = int(self.round_number)
                    ev_id = compute_round_event_id(rnum, start_utc, end_utc, mult)
                    record = {
                        "round_number":           rnum,
                        "timestamp":              end_utc.astimezone(_NAIROBI_TZ).strftime("%Y%m%d_%H%M%S"),
                        "round_start_time":       _ri_to_utc_iso(start_utc),
                        "round_end_time":         _ri_to_utc_iso(end_utc),
                        "round_duration_seconds": round((end_utc - start_utc).total_seconds(), 2),
                        "crash_multiplier":       float(mult),
                        "crash_detected_source":  "reconciled_interior",
                        "integrity_status":       "RECONCILED",
                        "reconciled_gap":         True,
                        "reconcile_fingerprint":  fp if i == 1 else f"{fp}-{i}",
                        "anchor_left_mult":       float(gap.get("left_mult", 0.0)),
                        "anchor_right_mult":      float(gap.get("right_mult", 0.0)),
                        "round_event_id":         ev_id,
                        "player_count_peak":      "",
                        "player_count_at_crash":  "",
                        "player_count_final":     "",
                        "total_win_peak_kes":     "",
                        "total_win_at_crash_kes": "",
                        "total_bets_placed":      "",
                        "bets_lost":              "",
                        "bets_won":               "",
                        "bets_count_raw_last":    "",
                        "bets_list_sample":       [],
                        "bets_sample_size":       0,
                    }
                    if save_round(record):
                        _JOURNAL.counters.reconciled_interior += 1
                        _JOURNAL.counters.last_miss_utc = _ri_to_utc_iso(now_utc) or ""
                        _JOURNAL.write_audit("MISS_DETECTED_INTERIOR", {
                            "reconcile_fingerprint": record["reconcile_fingerprint"],
                            "missing_multiplier": float(mult),
                            "anchor_left_mult": record["anchor_left_mult"],
                            "anchor_right_mult": record["anchor_right_mult"],
                            "interpolated_end_utc": record["round_end_time"],
                            "dom_head": dom_mults[:12],
                        })
                        logger.warning(
                            f"🚨 [INTEGRITY:MISS_DETECTED] Backfilled interior missed round {mult:.2f}x "
                            f"(between {record['anchor_left_mult']:.2f}x and {record['anchor_right_mult']:.2f}x)"
                        )
            await self._emit_integrity_alert(f"Interior miss backfilled: {missing} (between {gap.get('left_mult')}x and {gap.get('right_mult')}x)")
            return

        if kind == "tail_behind":
            last_rec = last_rounds[-1]
            last_end_utc = normalize_utc_dt(last_rec.get("round_end_time") or last_rec.get("timestamp"), default_tz=_NAIROBI_TZ) or (now_utc - timedelta(seconds=10 * len(missing)))
            span = max(2.0 * len(missing), (now_utc - last_end_utc).total_seconds())
            fp = f"tail|{last_rec.get('round_number', 0)}|{'-'.join(f'{m:.2f}' for m in missing)}"
            if _JOURNAL.has_fingerprint(fp):
                return
            async with self._save_lock:
                for i, mult in enumerate(missing, start=1):
                    end_utc = last_end_utc + timedelta(seconds=span * (i / (len(missing) + 1)))
                    start_utc = end_utc - timedelta(seconds=min(span / (len(missing) + 1), max(1.5, 4.0 + 3.0 * math.log(max(mult, 1.0)))))
                    self.round_number += 1
                    rnum = int(self.round_number)
                    ev_id = compute_round_event_id(rnum, start_utc, end_utc, mult)
                    record = {
                        "round_number":           rnum,
                        "timestamp":              end_utc.astimezone(_NAIROBI_TZ).strftime("%Y%m%d_%H%M%S"),
                        "round_start_time":       _ri_to_utc_iso(start_utc),
                        "round_end_time":         _ri_to_utc_iso(end_utc),
                        "round_duration_seconds": round((end_utc - start_utc).total_seconds(), 2),
                        "crash_multiplier":       float(mult),
                        "crash_detected_source":  "reconciled_tail",
                        "integrity_status":       "RECONCILED",
                        "reconciled_gap":         True,
                        "reconcile_fingerprint":  fp if i == 1 else f"{fp}-{i}",
                        "round_event_id":         ev_id,
                        "player_count_peak":      "",
                        "player_count_at_crash":  "",
                        "player_count_final":     "",
                        "total_win_peak_kes":     "",
                        "total_win_at_crash_kes": "",
                        "total_bets_placed":      "",
                        "bets_lost":              "",
                        "bets_won":               "",
                        "bets_count_raw_last":    "",
                        "bets_list_sample":       [],
                        "bets_sample_size":       0,
                    }
                    if save_round(record):
                        _JOURNAL.counters.reconciled_tail += 1
                        _JOURNAL.counters.last_miss_utc = _ri_to_utc_iso(now_utc) or ""
                        _JOURNAL.write_audit("MISS_DETECTED_TAIL", {
                            "reconcile_fingerprint": record["reconcile_fingerprint"],
                            "missing_multiplier": float(mult),
                            "interpolated_end_utc": record["round_end_time"],
                            "dom_head": dom_mults[:12],
                        })
                        logger.warning(f"🚨 [INTEGRITY:MISS_DETECTED] Backfilled missed tail round {mult:.2f}x")
            await self._emit_integrity_alert(f"Missed tail round(s) backfilled: {missing}")

    async def _emit_integrity_alert(self, detail: str) -> None:
        now = datetime.now()
        if self._last_reconcile_alert_time and (now - self._last_reconcile_alert_time).total_seconds() < 120.0:
            return
        self._last_reconcile_alert_time = now
        _JOURNAL.counters.alerts_emitted += 1
        bm = getattr(self, "betting_manager", None)
        if bm and hasattr(bm, "send_telegram_alert"):
            try:
                await bm.send_telegram_alert(f"🛡️ *[ROUND INTEGRITY RECONCILER]*\n{detail}")
            except Exception:
                pass

    async def _continuous_sequence_reconciler(self):
        """Disabled as a writer: StripTracker is the sole authoritative round writer."""
        logger.info("ℹ️ Sequence reconciler disabled — StripTracker single-writer authority active.")
        return

    async def _on_round_end(self, crash_mult: float, source: str = "unknown", snapshot: Optional[dict] = None):
        snap = snapshot if isinstance(snapshot, dict) else self._capture_round_snapshot(crash_mult, end_time=datetime.now())
        ts_end = snap["round_end_time"]
        ts_start = snap["round_start_time"]
        rnum = int(snap["round_number"])
        srv_id = str(snap.get("server_round_id") or "").strip()
        ts_str = ts_end.strftime("%Y%m%d_%H%M%S")
        duration = (ts_end - ts_start).total_seconds() if ts_start else 0.0
        # Snapshot is captured synchronously before any await — release inflight gate immediately
        # so the next round can NEVER be blocked or overwritten by slow post-round DOM reads.
        self._round_end_inflight = False
        self._cooldown_active = False

        try:
            # Brief delay to capture final post-round elements ONLY if next round hasn't started.
            await asyncio.sleep(0.45)
            total_win = 0.0
            bets_list = []
            final_pc = int(snap["player_count_final"] or 0)
            if not self.round_active:
                total_win = await safe_frame_eval(self.game_frame, JS_GET_TOTAL_WIN, default=0.0)
                bets_list = await safe_frame_eval(self.game_frame, JS_GET_BETS_LIST, default=[])
                eval_pc = await safe_frame_eval(self.game_frame, JS_GET_PLAYER_COUNT, default=0)
                if eval_pc > 0:
                    final_pc = int(eval_pc)

            calculated_total_bets = int(snap["total_bets_placed"] or 0)
            calculated_bets_lost = int(snap["bets_lost"] or 0)
            calculated_bets_won = max(0, calculated_total_bets - calculated_bets_lost)
            round_event_id = compute_round_event_id(
                rnum, ts_start, ts_end, crash_mult, server_round_id=srv_id
            )

            async with self._save_lock:
                record = {
                    "round_number":            rnum,
                    "timestamp":               ts_str,
                    "round_start_time":        _to_utc_iso(ts_start),
                    "round_end_time":          _to_utc_iso(ts_end),
                    "round_duration_seconds":  round(duration, 2),
                    "crash_multiplier":        float(crash_mult),
                    "crash_detected_source":   source,
                    "integrity_status":        "LIVE",
                    "server_round_id":         srv_id,
                    "round_event_id":          round_event_id,
                    "player_count_peak":       int(snap["player_count_peak"] or 0),
                    "player_count_at_crash":   int(snap["player_count_min_after_peak"] or final_pc),
                    "player_count_final":      final_pc,
                    "total_win_peak_kes":      round(float(snap["total_win_peak_kes"] or 0.0), 2),
                    "total_win_at_crash_kes":  round(float(total_win or 0.0), 2),
                    "total_bets_placed":       calculated_total_bets,
                    "bets_lost":               calculated_bets_lost,
                    "bets_won":                calculated_bets_won,
                    "bets_count_raw_last":     snap["bets_count_raw_last"],
                    "bets_list_sample":        bets_list,
                    "bets_sample_size":        len(bets_list),
                }
                if save_round(record):
                    self._diag["rounds_persisted"] += 1

            if self.betting_manager:
                hold_betting = self._should_hold_betting_after_recovery(is_live_round=True)
                try:
                    await self.betting_manager.handle_round_end(
                        crash_mult,
                        rnum,
                        player_count=final_pc,
                        total_win=float(snap["total_win_peak_kes"] or 0.0),
                        total_bets=calculated_total_bets,
                        round_event_id=round_event_id,
                        round_timestamp=record["round_end_time"],
                    )
                except Exception as be:
                    logger.error(f"❌ Error during betting manager execution: {be}", exc_info=True)
                if hold_betting:
                    logger.debug(f"⏸️ [Recovery Gate] Round #{rnum} forwarded for settlement/state only (new bets held).")

            # Chat Rain: attempt claim only in idle gaps (never during active sequences)
            try:
                await self._maybe_claim_chat_rain()
            except Exception as rain_err:
                logger.debug(f"Chat rain tick skipped: {rain_err}")

            # --- EDGE-WEIGHTED MEMORY FLUSH (STEALTH PRESERVATION) ---
            if rnum >= getattr(self, "_next_flush_round", CFG["memory_flush_interval"]):
                is_safe_to_flush = True

                if self.betting_manager:
                    eng = self.betting_manager.engine
                    if getattr(eng, "active_bet_sequence", False):
                        is_safe_to_flush = False
                        logger.info("🧹 Memory flush deferred: Primary Martingale sequence is currently active.")
                    elif (getattr(self.betting_manager, "sec_state", "IDLE") not in ("IDLE", "COMPLETED", "FAILED")
                          or getattr(self.betting_manager, "sec_bet_in_flight", False)
                          or getattr(self.betting_manager, "_pending_recovery_stake", 0.0) > 0):
                        is_safe_to_flush = False
                        logger.info(f"🧹 Memory flush deferred: Secondary Panel is currently active/pending (State={getattr(self.betting_manager, 'sec_state', 'IDLE')}, PendingStake={getattr(self.betting_manager, '_pending_recovery_stake', 0.0):.2f} KES).")
                    elif eng.last_composite and eng.last_composite.get("action") in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE"):
                        is_safe_to_flush = False
                        logger.info("🧹 Memory flush deferred: Active high-edge Exploit regime detected.")
                    elif getattr(self.betting_manager, "last_signal", "WAIT") == "BET":
                        is_safe_to_flush = False
                        logger.info("🧹 Memory flush deferred: Upcoming round has an active BET signal.")

                if is_safe_to_flush:
                    logger.info(f"🧹 Edge-Weighted Memory Flush triggered at round #{rnum}. Executing proactive browser reload...")
                    self._next_flush_round = rnum + CFG["memory_flush_interval"]
                    asyncio.ensure_future(self._force_reload())
                else:
                    self._next_flush_round = rnum + 1
                    logger.info("🧹 Edge-weighted flush deferred to the next round to protect stealth mode and active capital.")

        except Exception as e:
            logger.error(f"_on_round_end error: {e}", exc_info=True)
        finally:
            self._last_crash_time = datetime.now()

    def _is_target_closed_error(self, exc: BaseException) -> bool:
        """True when Playwright indicates a tab, context, or browser process is dead."""
        msg = f"{type(exc).__name__}: {exc}".lower()
        return any(
            token in msg
            for token in (
                "target page, context or browser has been closed",
                "targetclosederror",
                "browser has been closed",
                "context has been closed",
                "connection closed",
                "page crashed",
                "browser disconnected",
            )
        )

    def _is_context_alive(self) -> bool:
        """Check whether the Playwright BrowserContext is genuinely usable (not a dead handle)."""
        ctx = getattr(self, "context", None)
        if ctx is None:
            return False
        if bool(getattr(self, "_browser_closed_event", False)):
            return False
        try:
            browser = getattr(ctx, "browser", None)
            if browser is not None:
                is_conn = getattr(browser, "is_connected", None)
                if callable(is_conn) and not is_conn():
                    return False
            # Accessing .pages fails on some closed handles; list check stays lightweight.
            _ = ctx.pages
            return True
        except Exception:
            return False

    def _has_unresolved_sequence_or_bets(self) -> bool:
        """True when betting manager still has an active sequence or unresolved open/pending bet."""
        bm = getattr(self, "betting_manager", None)
        if bm is None:
            return False
        eng = getattr(bm, "engine", None)
        if eng is not None:
            if getattr(eng, "active_bet_sequence", False) is True:
                return True
            raw_step = getattr(eng, "martingale_step", 0)
            if isinstance(raw_step, (int, float)) and not isinstance(raw_step, bool) and int(raw_step) > 0:
                return True
        for flag in ("_p1_bet_active", "_p1_unknown_order", "_p2_unknown_order", "_p2_bet_active"):
            if getattr(bm, flag, False) is True:
                return True
        if callable(getattr(bm, "is_recovery_rejoin_active", None)) and bm.is_recovery_rejoin_active() is True:
            return True
        rejoin_state = getattr(bm, "_recovery_rejoin", None)
        if isinstance(rejoin_state, dict) and rejoin_state.get("active") is True:
            return True
        if getattr(bm, "_rejoin_pending_after_settlement", False) is True:
            return True
        sec_state = getattr(bm, "sec_state", "IDLE")
        if isinstance(sec_state, str) and sec_state in ("BET_1_PENDING", "COMPOUNDING_PENDING"):
            return True
        return False

    def _pause_betting_for_recovery(self, reason: str, announce: bool = True) -> None:
        """Hold new live bets during recovery until fresh rounds arrive and session is verified."""
        was_paused = bool(getattr(self, "_recovery_paused_betting", False))
        self._recovery_paused_betting = True
        self._recovery_pause_reason = str(reason or "recovery")
        self._recovery_confirm_rounds = 0
        self._recovery_hold_waiting_logged = False
        if not was_paused:
            logger.warning(f"⏸️ Betting paused during browser recovery ({self._recovery_pause_reason}). Live rounds will still settle open bets; new bets are held.")
        # Always flag interrupted sequences/open bets regardless of `announce` so silent callers
        # (e.g. tab close) can never bypass the recovery safety hold.
        bm = getattr(self, "betting_manager", None)
        seq_active = self._has_unresolved_sequence_or_bets()
        if seq_active:
            self._recovery_interrupted_seq = True
            rejoin_armed = False
            if bm is not None:
                notify_fn = getattr(bm, "notify_recovery_interruption", None)
                if callable(notify_fn):
                    try:
                        res = notify_fn(reason=self._recovery_pause_reason)
                        rejoin_armed = (res is True)
                    except Exception as n_err:
                        logger.debug(f"notify_recovery_interruption skipped: {n_err}")
            if rejoin_armed:
                self._recovery_interrupted_seq_alerted = True
            elif announce and bm is not None and not getattr(self, "_recovery_interrupted_seq_alerted", False):
                self._recovery_interrupted_seq_alerted = True
                eng = getattr(bm, "engine", None)
                raw_step = getattr(eng, "martingale_step", 0) if eng is not None else 0
                step_num = int(raw_step) if isinstance(raw_step, (int, float)) and not isinstance(raw_step, bool) else 0
                msg = (
                    "🚨 *[RECOVERY SAFETY HOLD]* 🚨\n\n"
                    f"• Browser recovery triggered (`{self._recovery_pause_reason}`) while a martingale sequence or open bet was active (step={step_num}).\n"
                    "• New bets are *PAUSED* during recovery (live rounds still update state/settle open bets).\n"
                    "• If a recorded loss remains after settlement, the system will wait patiently for the equivalent trigger + depth before rejoining.\n"
                    "• Use `/rejoin_status` to monitor or `/resume_normal` to resume normal betting."
                )
                try:
                    self._spawn_background(bm.send_telegram_alert(msg))
                except Exception:
                    pass

    def release_recovery_hold(self, reason: str = "operator_resume", force: bool = False) -> bool:
        """Lift the post-recovery betting hold. Returns True if an active hold was released."""
        if not force:
            if (
                bool(getattr(self, "_reloading", False))
                or bool(getattr(self, "_recovery_in_progress", False))
                or not self._is_context_alive()
                or not bool(getattr(self, "ws_connected", False))
            ):
                logger.warning(
                    f"⚠️ [Recovery Gate] Refused to release hold ({reason}): recovery or live stream not ready."
                )
                return False
        was_held = bool(
            getattr(self, "_recovery_paused_betting", False)
            or getattr(self, "_recovery_interrupted_seq", False)
            or getattr(self, "_recovery_interrupted_seq_alerted", False)
        )
        prev_reason = str(getattr(self, "_recovery_pause_reason", "") or "recovery")
        self._recovery_paused_betting = False
        self._recovery_pause_reason = ""
        self._recovery_confirm_rounds = 0
        self._recovery_interrupted_seq = False
        self._recovery_interrupted_seq_alerted = False
        self._recovery_hold_waiting_logged = False
        if was_held:
            logger.info(
                f"✅ [Recovery Gate] Recovery hold released (cause='{prev_reason}', released_by='{reason}')."
            )
        return was_held

    def _should_hold_betting_after_recovery(self, is_live_round: bool = True) -> bool:
        """Return True while new bets must stay held during/after recovery (rounds still settle)."""
        if bool(getattr(self, "_reloading", False)) or bool(getattr(self, "_recovery_in_progress", False)):
            return True
        if not bool(getattr(self, "_recovery_paused_betting", False)):
            return False
        if not is_live_round:
            return True
        if not self._is_context_alive() or not self.ws_connected:
            self._recovery_confirm_rounds = 0
            return True
        req = max(1, int(getattr(self, "_recovery_confirm_rounds_required", 2) or 2))
        prev_confirm = int(getattr(self, "_recovery_confirm_rounds", 0) or 0)
        self._recovery_confirm_rounds = min(req, prev_confirm + 1)
        if self._recovery_confirm_rounds < req:
            logger.info(
                f"⏳ [Recovery Gate] Confirming fresh live stream before resuming betting "
                f"({self._recovery_confirm_rounds}/{req})."
            )
            return True
        reason = str(getattr(self, "_recovery_pause_reason", "") or "recovery")
        interrupted_seq = bool(
            getattr(self, "_recovery_interrupted_seq", False)
            or getattr(self, "_recovery_interrupted_seq_alerted", False)
        )
        if interrupted_seq:
            if self._has_unresolved_sequence_or_bets():
                if not getattr(self, "_recovery_hold_waiting_logged", False):
                    self._recovery_hold_waiting_logged = True
                    logger.warning(
                        f"⚠️ [Recovery Gate] Fresh stream confirmed ({req} rounds) after '{reason}', "
                        "but an interrupted sequence/open bet is still unresolved — holding new bets until it clears "
                        "or operator resumes via /run or /clear_locks."
                    )
                return True
            logger.info(
                f"✅ [Recovery Gate] Interrupted sequence cleared/settled after {req} fresh rounds ('{reason}'). "
                "Releasing recovery hold."
            )
        self._recovery_paused_betting = False
        self._recovery_pause_reason = ""
        self._recovery_confirm_rounds = 0
        self._recovery_interrupted_seq = False
        self._recovery_interrupted_seq_alerted = False
        self._recovery_hold_waiting_logged = False
        logger.info(f"✅ [Recovery Gate] Fresh stream confirmed ({req} rounds) after '{reason}'. Betting gate released.")
        bm = getattr(self, "betting_manager", None)
        if bm is not None:
            try:
                resolved_note = (
                    "\n• Interrupted sequence/open bet is now cleared."
                    if interrupted_seq else ""
                )
                self._spawn_background(bm.send_telegram_alert(
                    f"🟢 *AUTO-RECOVERY COMPLETE* 🟢\n\n"
                    f"• Cause: `{reason}`\n"
                    f"• Stream confirmed live with *{req}* fresh rounds.{resolved_note}\n"
                    f"• Automated monitoring/betting gate released."
                ))
            except Exception:
                pass
        return False

    def _on_context_closed(self, *_args):
        """Playwright BrowserContext 'close' event — schedule immediate browser relaunch."""
        self._browser_closed_event = True
        self.ws_connected = False
        self.game_frame = None
        if not self._running:
            return
        if self._reloading or self._recovery_in_progress:
            logger.info("ℹ️ Browser context closed during active recovery; supervisor will handle relaunch.")
            return
        logger.error("🚨 Browser context closed unexpectedly! Scheduling automatic relaunch (profile preserved)...")
        self._pause_betting_for_recovery("browser_context_closed")
        try:
            self._spawn_background(
                self._request_recovery("browser_context_closed", level=3, preserve_profile=True)
            )
        except Exception as e:
            logger.error(f"Failed to schedule browser relaunch on context close: {e}")

    def _on_page_closed(self, *_args):
        """Playwright Page 'close' event — escalate immediately if not intentionally closed."""
        if not self._running or getattr(self, "_intentional_page_close", False):
            return
        if self._reloading or self._recovery_in_progress:
            return
        self.ws_connected = False
        self.game_frame = None
        if not self._is_context_alive():
            self._on_context_closed()
            return
        logger.warning("⚠️ Active game tab closed unexpectedly! Scheduling tab/browser recovery...")
        self._pause_betting_for_recovery("page_closed_unexpectedly", announce=True)
        try:
            self._spawn_background(
                self._request_recovery("page_closed_unexpectedly", level=2, preserve_profile=True)
            )
        except Exception as e:
            logger.error(f"Failed to schedule recovery on page close: {e}")

    def _on_page_crashed(self, *_args):
        """Playwright Page 'crash' event — tab renderer died; recover via new tab or relaunch."""
        self.ws_connected = False
        self.game_frame = None
        if not self._running or self._reloading or self._recovery_in_progress:
            return
        logger.error("🚨 Browser tab crashed! Scheduling immediate recovery...")
        self._pause_betting_for_recovery("page_crashed")
        try:
            self._spawn_background(
                self._request_recovery("page_crashed", level=2, preserve_profile=True)
            )
        except Exception as e:
            logger.error(f"Failed to schedule recovery on page crash: {e}")

    def _bind_browser_events(self):
        """Attach close/crash/ws/response listeners once per context and page."""
        if self.context is not None:
            if not getattr(self, "_close_context_bound", False):
                try:
                    self.context.on("close", self._on_context_closed)
                    self._close_context_bound = True
                except Exception:
                    pass
            if not getattr(self, "_ws_context_bound", False):
                try:
                    self.context.on("websocket", self._on_bluebox_ws)
                    self._ws_context_bound = True
                except Exception:
                    pass
            if not self._response_context_bound:
                try:
                    self.context.on("response", self._log_bad_response)
                    self._response_context_bound = True
                except Exception:
                    pass
        if self.page is not None:
            try:
                self.page.on("close", self._on_page_closed)
                self.page.on("crash", self._on_page_crashed)
                self.page.on("websocket", self._on_bluebox_ws)
                self.page.on("framenavigated", self._on_frame_navigated)
                if not self._response_context_bound:
                    self.page.on("response", self._log_bad_response)
            except Exception:
                pass

    async def _is_browser_responsive(self) -> bool:
        """Lightweight responsiveness check to avoid aggressive false-positive reloads."""
        if not self._is_context_alive() or not self.page or self.page.is_closed():
            return False
        try:
            val = await asyncio.wait_for(self.page.evaluate("1 + 1"), timeout=4.0)
            return val == 2
        except Exception:
            return False

    async def _monitor_live_bets_counter(self):
        """Passively polls the live bets header; captures fast rounds promptly to avoid VolDrop."""
        while self._running:
            if not self._can_poll_counters():
                await asyncio.sleep(0.5)
                continue
            # Sample quickly at the start of a round so even 1.00x-1.50x crashes retain bets volume.
            sleep_sec = 0.20 if self.live_bets_peak == 0 else 0.75
            await asyncio.sleep(sleep_sec)
            if not self._can_poll_counters():
                continue
            try:
                raw_text = await safe_frame_eval(self.game_frame, JS_GET_BETS_COUNTS, default="")
                if raw_text:
                    self.last_raw_bets_string = raw_text
                    head = raw_text.split("/", 1)[0] if "/" in raw_text else raw_text
                    digits = "".join(ch for ch in head if ch.isdigit())
                    if digits:
                        numerator = int(digits)
                        if numerator > self.live_bets_peak:
                            self.live_bets_peak = numerator
                        self.live_bets_at_crash = numerator
            except Exception:
                pass

    async def _health_monitor(self):
        """Sophisticated health auditor. Rapidly detects hung browser tabs, stale rounds, and silent sockets."""
        CHECK_EVERY = 15.0
        await asyncio.sleep(15.0)
        
        while self._running:
            await asyncio.sleep(CHECK_EVERY)
            if hasattr(self, "betting_manager") and self.betting_manager:
                try:
                    self.betting_manager.ensure_telegram_bots_running()
                except Exception:
                    pass
            if self._recently_reloaded and self._reload_time:
                if (datetime.now() - self._reload_time).total_seconds() < self._reload_grace_period:
                    continue
                else:
                    self._recently_reloaded = False
            if self._reloading:
                continue
                
            now = datetime.now()
            if self._last_crash_time is None:
                self._last_crash_time = now
                
            reasons = []
            
            # Check frame detachment
            if not self.game_frame or self.game_frame.is_detached():
                reasons.append("frame detached")
                
            browser_ok = await self._is_browser_responsive()
            if not browser_ok:
                reasons.append("browser completely frozen")
            
            # 1. Health Audit: Silent websocket, disconnected stream, or no crash observed
            no_crash_limit = float(CFG.get("no_crash_reload", 90.0))
            time_since_crash = (now - self._last_crash_time).total_seconds() if self._last_crash_time else 0.0

            effective_last_activity = self._last_ws_activity
            if self._last_crash_time and (effective_last_activity is None or self._last_crash_time > effective_last_activity):
                effective_last_activity = self._last_crash_time
            effective_idle = (now - effective_last_activity).total_seconds() if effective_last_activity else time_since_crash

            if not self.round_active:
                # WebSocket dropped and stayed disconnected while no round is running
                if not self.ws_connected and effective_idle > 30.0:
                    reasons.append(f"ws disconnected for {effective_idle:.0f}s with no active round")
                # No crash received for longer than configured reload threshold (e.g. 90s)
                elif time_since_crash > no_crash_limit:
                    reasons.append(f"no crash received for {time_since_crash:.0f}s (threshold={no_crash_limit:.0f}s)")
                # Neither WebSocket frames nor StripTracker crashes observed within threshold
                elif self._last_ws_activity and effective_idle > no_crash_limit:
                    reasons.append(f"stream quiet for {effective_idle:.0f}s (no ws frames or crashes)")
            else:
                # Round active: watchdog check for hung browser or infinite round flight
                stale_limit = float(CFG.get("round_stale_after", 45.0))
                active_start = self._round_start_time or self._last_crash_time
                if active_start:
                    round_duration = (now - active_start).total_seconds()
                    ws_quiet = (now - self._last_ws_activity).total_seconds() if self._last_ws_activity else round_duration
                    # A long flight with live frames is not a stuck round
                    if round_duration > stale_limit and ws_quiet > 15.0:
                        reasons.append(f"round stuck active for {round_duration:.0f}s (exceeded limit {stale_limit:.0f}s)")
                elif time_since_crash > stale_limit:
                    reasons.append(f"round active with no crash for {time_since_crash:.0f}s")

            # Periodic mid-session fingerprint drift check (~every 5 minutes)
            if CFG.get("fingerprint_enabled", True) and CFG.get("fingerprint_drift_check", True):
                loop_now = asyncio.get_running_loop().time()
                if (loop_now - float(getattr(self, "_last_drift_check_ts", 0.0))) >= 300.0:
                    self._last_drift_check_ts = loop_now
                    try:
                        await self._fingerprint_drift_check()
                    except Exception as drift_err:
                        logger.debug("Fingerprint drift check skipped: %s", drift_err)
                    
            if reasons:
                # Two-strike rule: require consecutive failures before hard reload
                self._health_fail_streak = int(getattr(self, "_health_fail_streak", 0) or 0) + 1
                recent_crash = 0.0
                try:
                    if self._last_crash_time:
                        recent_crash = (now - self._last_crash_time).total_seconds()
                except Exception:
                    recent_crash = 999.0
                # If a crash was seen in the last 60s, treat "frozen" alone as soft — do not reload yet
                soft_only = (
                    self._health_fail_streak < 2
                    or (recent_crash < 60.0 and "browser completely frozen" in reasons and len(reasons) == 1)
                )
                if soft_only:
                    logger.warning(
                        f"⚠️ Health Auditor soft-fail #{self._health_fail_streak} "
                        f"(reasons={', '.join(reasons)}; last_crash={recent_crash:.0f}s ago). "
                        f"Deferring hard reload."
                    )
                    continue
                logger.warning(
                    f"⚠️ Health Auditor detected browser/stream stall. Reasons: ({', '.join(reasons)}). "
                    f"Triggering self-healing reload (strikes={self._health_fail_streak})..."
                )
                self._health_fail_streak = 0
                if self.round_active:
                    self._record_lost_round(reason="watchdog_stale_round")
                    self.round_active = False
                    self._round_ended = True
                await self._force_reload()
            else:
                self._health_fail_streak = 0

    def _get_recovery_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_recovery_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._recovery_lock = lock
        return lock

    async def _relaunch_browser(self, reason: str, preserve_profile: bool = True) -> bool:
        """Discard dead Playwright handles and launch a fresh browser (preserving profile on crashes)."""
        now_ts = time.monotonic()
        last_ts = float(getattr(self, "_last_browser_relaunch_ts", 0.0) or 0.0)
        if last_ts and (now_ts - last_ts) > 1800.0:
            self._browser_relaunch_count = 0
        self._browser_relaunch_count = int(getattr(self, "_browser_relaunch_count", 0) or 0) + 1
        self._last_browser_relaunch_ts = now_ts
        max_relaunch = max(3, int(CFG.get("recovery_max_retries", 3) or 3) + 2)
        if self._browser_relaunch_count > max_relaunch:
            backoff = min(300.0, 30.0 * (self._browser_relaunch_count - max_relaunch))
            logger.error(
                f"🛑 Browser relaunch attempt #{self._browser_relaunch_count} exceeded soft cap ({max_relaunch}) "
                f"for '{reason}'. Backing off {backoff:.0f}s before retrying."
            )
            bm = getattr(self, "betting_manager", None)
            if bm is not None and self._browser_relaunch_count == max_relaunch + 1:
                try:
                    self._spawn_background(bm.send_telegram_alert(
                        "🚨 *[CRITICAL: BROWSER RELAUNCH BACKOFF]* 🚨\n\n"
                        f"• Cause: `{reason}`\n"
                        f"• Relaunch attempts: *{self._browser_relaunch_count}*\n"
                        f"• Retrying automatically with backoff ({backoff:.0f}s). Check `scraper.log` for details."
                    ))
                except Exception:
                    pass
            await asyncio.sleep(backoff)

        logger.warning(
            f"🚀 Relaunching browser (attempt #{self._browser_relaunch_count}, reason={reason}, "
            f"preserve_profile={preserve_profile})..."
        )
        self._pause_betting_for_recovery(reason)
        await self._close_browser_resources()
        ok = await self._init_browser(fresh=not preserve_profile)
        if ok:
            self._browser_closed_event = False
            self._browser_relaunch_count = 0
            self._recovery_retries = 0
            self._login_submits = 0
            self._login_alert_sent = False
            self._last_crash_time = datetime.now()
            self._reload_time = datetime.now()
            self._last_ws_activity = datetime.now()
            self._last_poll_success = datetime.now()
            self._spawn_background(self._recover_missed_rounds())
            logger.info(f"✅ Browser relaunch succeeded ({reason}). Waiting for fresh rounds to release betting gate.")
        else:
            logger.error(f"❌ Browser relaunch failed ({reason}); Python process remains alive and will retry.")
        return bool(ok)

    async def _request_recovery(
        self,
        reason: str = "unspecified",
        level: int = 1,
        preserve_profile: bool = True,
        manual: bool = False,
    ) -> bool:
        """
        Single unified recovery supervisor.
        Coordinates health monitor, heartbeat monitor, round timeouts, memory flushes,
        Telegram /reload, and Playwright close/crash events under one lock.
        Escalates cleanly: L1 page reload -> L2 new tab -> L3 clean browser relaunch.
        """
        lock = self._get_recovery_lock()
        if self._reloading or self._recovery_in_progress or lock.locked():
            logger.info(f"ℹ️ Recovery request '{reason}' skipped — another recovery is already running.")
            return False

        now = datetime.now()
        context_dead = not self._is_context_alive()
        # Rate-limit soft automatic stall reloads, NEVER block a manual /reload or dead browser relaunch.
        if (
            not manual
            and not context_dead
            and level < 3
            and self._reload_time
            and (now - self._reload_time).total_seconds() < 55.0
        ):
            logger.warning(
                f"⚠️ Reload suppressed by rate-limiter (last reload was only "
                f"{(now - self._reload_time).total_seconds():.0f}s ago). Protecting session."
            )
            return False

        async with lock:
            if self._reloading or self._recovery_in_progress:
                return False
            self._reloading = True
            self._recovery_in_progress = True
            self._recently_reloaded = True
            self._reload_time = now
            self._last_reload_completed_time = now
            logger.info(
                f"🔄 [Recovery Supervisor] Handling '{reason}' (level=L{level}, "
                f"context_alive={not context_dead}, preserve_profile={preserve_profile}, manual={manual})"
            )
            try:
                if self.round_active and not self._round_ended:
                    self._record_lost_round(reason=f"recovery:{reason}")
                    self.round_active = False
                    self._round_ended = True
                    self.ws_tracker["in_round"] = False
                    self.ws_tracker["round_settled"] = True

                # Dead or missing browser context: skip straight to clean L3 browser relaunch.
                if not self._is_context_alive() or level >= 3:
                    return await self._relaunch_browser(
                        reason=reason if not self._is_context_alive() else f"L3:{reason}",
                        preserve_profile=preserve_profile,
                    )

                restored = False
                # L1: Reload existing open tab when requested.
                if level <= 1 and self.page and not self.page.is_closed():
                    try:
                        self._load_error = None
                        await asyncio.wait_for(
                            self._act("page.reload", lambda: self.page.reload(wait_until="domcontentloaded")),
                            timeout=CFG["reload_cmd_timeout"],
                        )
                        restored = await self._ensure_game_ready(timeout=30.0)
                    except Exception as e:
                        logger.warning(f"⚠️ L1 page reload failed ({e}). Escalating to L2 new tab...")
                        if self._is_target_closed_error(e) or not self._is_context_alive():
                            return await self._relaunch_browser(reason=f"L1_closed:{reason}", preserve_profile=True)

                # L2: Recreate tab inside living browser context.
                if not restored:
                    if not self._is_context_alive():
                        return await self._relaunch_browser(reason=f"context_dead_before_L2:{reason}", preserve_profile=True)
                    try:
                        await self._recreate_page(verify_ready=False)
                        restored = await self._ensure_game_ready(timeout=45.0)
                    except Exception as e:
                        logger.warning(f"⚠️ L2 _recreate_page failed ({e}). Escalating to L3 browser relaunch...")
                        return await self._relaunch_browser(reason=f"L2_failed:{reason}", preserve_profile=True)

                # L3 fallback: Context is still alive but stream didn't recover after L1+L2.
                if not restored:
                    logger.warning("⚠️ L1/L2 did not restore live stream — escalating to L3 browser relaunch (profile preserved).")
                    return await self._relaunch_browser(reason=f"L2_stream_timeout:{reason}", preserve_profile=preserve_profile)

                self._spawn_background(self._recover_missed_rounds())
                self._last_crash_time = datetime.now()
                self._reload_time = datetime.now()  # grace period starts once loaded
                self._last_ws_activity = datetime.now()
                self._last_poll_success = datetime.now()
                self._last_recovery_ts = asyncio.get_running_loop().time()
                return True
            except Exception as e:
                logger.error(f"Recovery supervisor exception ({reason}): {e}", exc_info=True)
                return False
            finally:
                self._reloading = False
                self._recovery_in_progress = False
                self._intentional_page_close = False

    async def _force_reload(self, reason: str = "force_reload", manual: bool = False):
        """Backwards-compatible entry point routed through the unified recovery supervisor."""
        is_manual = bool(manual or getattr(self, "_manual_reload_in_progress", False))
        start_level = 3 if not self._is_context_alive() else 1
        return await self._request_recovery(
            reason="manual_reload" if is_manual else reason,
            level=start_level,
            preserve_profile=True,
            manual=is_manual,
        )

    def _verify_manual_reload_live(self):
        if hasattr(self, "_manual_reload_in_progress") and self._manual_reload_in_progress:
            self._manual_reload_in_progress = False
            confirm_msg = (
                f"🟢 *MANUAL RELOAD CONFIRMED LIVE!* 🟢\n\n"
                f"• The manual reload was successful.\n"
                f"• WebSocket live stream has resumed successfully!\n"
                f"• Current Round: #{self.round_number}\n"
                f"• System is fully live, responsive, and running."
            )
            if self.betting_manager:
                asyncio.create_task(self.betting_manager.send_telegram_alert(
                    confirm_msg, 
                    target_chat_id=getattr(self, "_manual_reload_chat_id", None),
                    is_automatic=False
                ))

    async def _heartbeat_monitor(self):
        """
        Monitors system heartbeat. If the system is silent (no active round/ws updates)
        or if self-healing failed to restore the WebSocket stream, sends a Telegram alert.
        """
        await asyncio.sleep(60.0)
        
        SILENCE_THRESHOLD = 300.0 # 5 minutes of silence is a critical failure
        CHECK_INTERVAL = 30.0
        
        while self._running:
            await asyncio.sleep(CHECK_INTERVAL)
            try:
                self._dump_diagnostics(reason="heartbeat")
            except Exception:
                pass
            
            if self.system_mode in ("STOPPED", "SLEEP"):
                continue
                
            now = datetime.now()

            # A patient reload is not a failure; still alert if it runs past 15 minutes
            if self._reloading and self._reload_time and (now - self._reload_time).total_seconds() < 900.0:
                continue

            ws_idle = 0.0
            if self._last_ws_activity:
                ws_idle = (now - self._last_ws_activity).total_seconds()
            else:
                ws_idle = SILENCE_THRESHOLD + 1.0

            effective_last_activity = self._last_ws_activity
            if self._last_crash_time and (effective_last_activity is None or self._last_crash_time > effective_last_activity):
                effective_last_activity = self._last_crash_time
            effective_idle = (now - effective_last_activity).total_seconds() if effective_last_activity else ws_idle

            last_reload_ts = self._last_reload_completed_time or self._reload_time
            self_healing_failed = False
            if self._recently_reloaded and self._reload_time:
                time_since_reload = (now - self._reload_time).total_seconds()
                if time_since_reload > self._reload_grace_period:
                    if not self.ws_connected or effective_idle > 120.0:
                        self_healing_failed = True

            is_silent = (effective_idle > SILENCE_THRESHOLD) or (
                not self.ws_connected and last_reload_ts and (now - last_reload_ts).total_seconds() > SILENCE_THRESHOLD
            )

            context_dead = not self._is_context_alive()
            if context_dead or is_silent or self_healing_failed:
                # Actively feed the unified recovery supervisor instead of only alerting!
                recovery_reason = (
                    "heartbeat_browser_closed"
                    if context_dead
                    else ("heartbeat_self_healing_failed" if self_healing_failed else "heartbeat_critical_silence")
                )
                triggered_recovery = False
                if not self._reloading and not self._recovery_in_progress:
                    triggered_recovery = True
                    try:
                        self._spawn_background(
                            self._request_recovery(
                                reason=recovery_reason,
                                level=3 if context_dead else 1,
                                preserve_profile=True,
                            )
                        )
                    except Exception as _hb_rec_err:
                        logger.error(f"Heartbeat auto-recovery scheduling error: {_hb_rec_err}")

                if not self._last_heartbeat_alert_time or (now - self._last_heartbeat_alert_time).total_seconds() > 600.0:
                    self._last_heartbeat_alert_time = now

                    if context_dead:
                        status_reason = "BROWSER CLOSED / DISCONNECTED"
                    else:
                        status_reason = "SELF-HEALING FAILED" if self_healing_failed else "CRITICAL SILENCE DETECTED"
                    reload_str = last_reload_ts.strftime("%H:%M:%S") if last_reload_ts else "Never"
                    action_line = (
                        "🔄 *Auto-recovery supervisor has been triggered (preserving browser profile).*\n"
                        if triggered_recovery
                        else "⏳ *Recovery supervisor is already active — monitoring progress.*\n"
                    )
                    footer_str = (
                        "🔴 *Auto self-healing has failed to restore the stream!*\n"
                        if (self_healing_failed or last_reload_ts)
                        else "🟠 *No live rounds or WebSocket frames received recently.*\n"
                    )
                    alert_msg = (
                        f"🚨 *[SYSTEM HEARTBEAT ALERT]* 🚨\n\n"
                        f"⚠️ Status: *{status_reason}*\n"
                        f"• System Mode: `{self.system_mode}`\n"
                        f"• Browser Context Alive: *{'NO' if context_dead else 'YES'}*\n"
                        f"• Stream Connected: *{'YES' if self.ws_connected else 'NO'}*\n"
                        f"• WebSocket Idle: *{ws_idle:.0f} seconds*\n"
                        f"• Effective Stream Idle: *{effective_idle:.0f} seconds*\n"
                        f"• Last Reload: *{reload_str}*\n\n"
                        f"{footer_str}"
                        f"{action_line}"
                        f"Use `/reload` only if you want to force an immediate manual recovery."
                    )
                    logger.error(
                        f"❌ Heartbeat alert: {status_reason}. ContextAlive={not context_dead}, "
                        f"WS idle={ws_idle:.1f}s, effective idle={effective_idle:.1f}s."
                    )
                    if self.betting_manager:
                        asyncio.create_task(self.betting_manager.send_telegram_alert(alert_msg))

    async def _act(self, label: str, action):
        """Run one navigation or click at a time, spaced >= 2s apart with optional human jitter."""
        async with self._action_lock:
            loop = asyncio.get_running_loop()
            gap = (
                self.rhythm.action_spacing(2.0, 3.6)
                if CFG.get("rhythm_jitter_enabled", True)
                else 2.0
            )
            await asyncio.sleep(max(0.0, self._last_action_end + gap - loop.time()))
            logger.info(f"ACTION start: {label}")
            try:
                return await action()
            finally:
                self._last_action_end = loop.time()
                logger.info(f"ACTION end: {label}")

    def _log_bad_response(self, resp):
        try:
            status = int(getattr(resp, "status", 0) or 0)
            if status < 400:
                return
            safe_url = _redact_url(getattr(resp, "url", ""))
            req = getattr(resp, "request", None)
            resource_type = str(getattr(req, "resource_type", "") or "")
            logger.error(f"HTTP {status} [{resource_type}] {safe_url}")
            if hasattr(self, "telemetry") and self.telemetry:
                self.telemetry.record_response(status, safe_url, resource_type)
            is_game = (
                "spribegaming" in safe_url
                or "/casino/game/" in safe_url.lower()
                or safe_url.startswith(CFG["game_url"])
            )
            if is_game and resource_type == "document" and status in (403, 410, 429):
                # Preserve 410 (dead session) if a subsequent 429/403 arrives before consumption
                if self._load_error != 410 or status == 410:
                    self._load_error = status
                    self._load_error_url = safe_url
        except Exception as e:
            logger.debug("Response telemetry hook note: %s", e)

    def _is_micro_sleeping(self) -> bool:
        """True while inside a scheduled micro-sleep AND safe (no active round or betting)."""
        until = getattr(self, "_micro_sleep_until", None)
        if not until:
            return False
        if self.round_active or self._bet_busy():
            return False
        import time as _time
        if _time.time() < float(until):
            return True
        self._micro_sleep_until = None
        return False

    def _is_idle_for_maintenance(self) -> bool:
        return not (
            self._reloading
            or self.round_active
            or self._bet_busy()
            or self.system_mode in ("STOPPED", "SLEEP")
        )

    async def _graded_recovery(self, level: int, reason: str, preserve_profile: bool = False) -> bool:
        """
        Graded session recovery with re-entrancy protection and safety gates:
          L1 (mild):     reload page in same context
          L2 (moderate): close and recreate page in same context
          L3 (severe):   retire session/profile (with backup if auto-login works & not crash-recovery) + fresh context
        """
        if self._recovery_in_progress:
            logger.debug("Graded recovery L%d skipped (another recovery in progress): %s", level, reason)
            return False
        if self._reloading:
            logger.debug("Graded recovery L%d skipped (reload supervisor active): %s", level, reason)
            return False
        loop_now = asyncio.get_running_loop().time()
        min_gap = 20.0 if level < 3 else 60.0
        if self._is_context_alive() and self._last_recovery_ts and (loop_now - self._last_recovery_ts) < min_gap:
            logger.debug("Graded recovery L%d rate-limited (%s)", level, reason)
            return False

        self._recovery_in_progress = True
        self._last_recovery_ts = loop_now
        try:
            lvl = max(1, min(3, int(level)))
            if not self._is_context_alive():
                lvl = 3
            logger.warning(f"🔧 Graded recovery L{lvl}: {reason}")
            if hasattr(self, "telemetry") and self.telemetry:
                self.telemetry.record_recovery(lvl, reason)

            if lvl == 1:
                try:
                    self._load_error = None
                    await asyncio.wait_for(
                        self._act("page.reload", lambda: self.page.reload(wait_until="domcontentloaded")),
                        timeout=CFG["reload_cmd_timeout"],
                    )
                    if await self._ensure_game_ready(timeout=30.0):
                        return True
                except Exception as e:
                    logger.warning(f"L1 reload failed ({e}), escalating to L2")
                lvl = 2

            if lvl == 2:
                try:
                    await self._recreate_page(verify_ready=False)
                    if await self._ensure_game_ready(timeout=45.0):
                        return True
                except Exception as e:
                    logger.warning(f"L2 recreate_page failed ({e}), escalating to L3")
                lvl = 3

            # Level 3: never tear down mid-round or while a bet is active.
            if self._is_context_alive() and (self.round_active or self._bet_busy()):
                logger.warning("L3 recovery deferred because round/betting is currently active: %s", reason)
                return False

            should_rotate = (
                (not preserve_profile)
                and (not str(reason).startswith("browser_"))
                and self._can_auto_login()
            )
            if should_rotate:
                logger.warning("🧨 L3: rotating browser profile (backup preserved) and starting fresh session")
                self._rotate_profile(str(PROJECT_ROOT / "profile"))
                self.session_fingerprint = None
            else:
                logger.warning(
                    "🧨 L3: preserving existing browser profile cookies "
                    f"(reason={reason}, auto_login={self._can_auto_login()})."
                )

            self._recovery_retries += 1
            if self._recovery_retries > int(CFG.get("recovery_max_retries", 3)):
                logger.error("L3 recovery retry limit reached (%d); backing off.", self._recovery_retries)
                await asyncio.sleep(min(300.0, 30.0 * self._recovery_retries))
            await self._close_browser_resources()
            ok = await self._init_browser(fresh=should_rotate)
            if ok:
                self._recovery_retries = 0
                self._browser_closed_event = False
                self._login_submits = 0
                self._login_alert_sent = False
            return ok
        finally:
            self._recovery_in_progress = False

    async def _schedule_ttl_recovery(self, reason: str):
        try:
            delay = (
                self.rhythm.post_crash_delay(CFG["post_crash_delay"])
                if CFG.get("rhythm_jitter_enabled", True)
                else float(CFG["post_crash_delay"])
            ) + 1.0
            await asyncio.sleep(delay)
            if self._is_idle_for_maintenance():
                await self._graded_recovery(3, f"ttl:{reason}")
        finally:
            self._ttl_recovery_scheduled = False

    async def _recreate_page(self, verify_ready: bool = True):
        logger.warning("🧨 Executing complete browser window structural recreation...")
        self.game_frame = None
        self.ws_connected = False
        try:
            if not self._is_context_alive():
                raise RuntimeError("Browser context is unavailable; full browser re-initialization required")
            if self.page:
                self._intentional_page_close = True
                try:
                    await asyncio.wait_for(self.page.close(), timeout=8.0)
                except Exception:
                    pass
                finally:
                    self._intentional_page_close = False
            self.page = await self.context.new_page()
            if CFG.get("apply_playwright_stealth", True):
                await Stealth().apply_stealth_async(self.context)
            self._bind_browser_events()
            self._load_error = None
            self._load_error_url = None
            await self._act("page.goto", lambda: self.page.goto(CFG["game_url"], wait_until="domcontentloaded", timeout=60000))
            if verify_ready and not await self._ensure_game_ready(timeout=45.0):
                logger.error("❌ _recreate_page: game stream not ready after navigation.")
                raise RuntimeError("Game stream not ready after _recreate_page")
        except Exception as e:
            logger.error(f"_recreate_page failed: {e}")
            raise

    async def _ensure_game_frame_and_observer(self, timeout: float = 30.0) -> bool:
        start = datetime.now()
        while (datetime.now() - start).total_seconds() < timeout:
            if not self.game_frame or self.game_frame.is_detached():
                await self._find_game_frame()
            if self.game_frame and not self.game_frame.is_detached():
                if self._dom_callback_page is not self.page:
                    try:
                        await self.page.expose_function("onDomCrashValueDetected", self._on_dom_crash_value_detected)
                        self._dom_callback_page = self.page
                    except Exception as e:
                        logger.debug("DOM callback registration note: %s", e)
                
                res = await safe_frame_eval(self.game_frame, JS_INJECT_MUTATION_OBSERVER, default="failed", timeout=3.0)
                if res in ("observer_injected", "already_active"):
                    observer_state = await safe_frame_eval(
                        self.game_frame,
                        """() => ({
                            active:    !!window._crashObserverActive,
                            connected: !!(window._crashObserverTarget && window._crashObserverTarget.isConnected),
                            targetTag: window._crashObserverTarget
                                ? window._crashObserverTarget.tagName
                                : null,
                        })""",
                        default=None,
                        timeout=2.0,
                    )
                    logger.info(f"🔬 Observer verification: {observer_state}")

                    verified = (
                        isinstance(observer_state, dict)
                        and observer_state.get("active")
                        and observer_state.get("connected")
                    )

                    if not verified:
                        logger.warning(
                            f"⚠️ Observer injection returned '{res}' but verification failed: "
                            f"{observer_state}. Retrying..."
                        )
                        await asyncio.sleep(1.0)
                        continue

                    self._diag["observer_injections"] += 1
                    self._diag["observer_verified"] += 1

                    if res == "observer_injected":
                        logger.info("⚡ Fast Path DOM MutationObserver freshly integrated and verified.")
                        if self.betting_manager:
                            if hasattr(self.betting_manager, "invalidate_panels"):
                                self.betting_manager.invalidate_panels()
                            self.betting_manager.game_frame = self.game_frame
                            asyncio.create_task(self.betting_manager.handle_game_reloaded())
                    else:
                        logger.debug("⚡ Fast Path DOM MutationObserver confirmed active and verified.")
                        if self.betting_manager and self.betting_manager.game_frame != self.game_frame:
                            if hasattr(self.betting_manager, "invalidate_panels"):
                                self.betting_manager.invalidate_panels()
                            self.betting_manager.game_frame = self.game_frame
                    return True

                # Resilient fallback: Check if game DOM elements (canvas or bet control) are present
                try:
                    dom_state = await safe_frame_eval(
                        self.game_frame,
                        """() => {
                            const hasCanvas = !!document.querySelector('canvas, div.stage-canvas canvas');
                            const hasPayouts = !!document.querySelector('.payouts-block, .payouts-wrapper');
                            const hasBetControls = !!document.querySelector('app-bet-control, .bet-control');
                            const hasPlayerCount = !!document.querySelector('.player-count');
                            return { hasCanvas, hasPayouts, hasBetControls, hasPlayerCount };
                        }""",
                        default=None,
                        timeout=2.0,
                    )
                    if isinstance(dom_state, dict):
                        is_real_game = (
                            dom_state.get("hasCanvas")
                            or dom_state.get("hasPayouts")
                            or (dom_state.get("hasBetControls") and dom_state.get("hasPlayerCount"))
                        )
                        if is_real_game:
                            logger.info(
                                f"🖼️ Game Frame DOM verified (canvas/payouts/controls present; observer res='{res}')."
                            )
                            if self.betting_manager and self.betting_manager.game_frame != self.game_frame:
                                self.betting_manager.game_frame = self.game_frame
                            return True
                except Exception:
                    pass
            await asyncio.sleep(1.0)
        return False

    def _build_initial_strip_seed(self) -> list:
        """Seed StripTracker from canonical DB strip_state (fallback: DB tail, then JSONL tail)."""
        persisted = db_manager.get_strip_state()
        if persisted:
            return persisted
        db_rounds = db_manager.get_recent_rounds(limit=25)
        if db_rounds:
            return [
                float(r["crash_multiplier"])
                for r in db_rounds
                if r.get("crash_multiplier") is not None
            ]
        tail = tail_read_jsonl(JSONL_PATH, max_bytes=256 * 1024, limit=25)
        if tail:
            return [
                float(r["crash_multiplier"])
                for r in reversed(tail)
                if r.get("crash_multiplier") is not None
            ]
        return []

    async def _process_strip_rounds(
        self,
        new_rounds_chrono: list,
        strip_vals_newest_first: list,
        event_ids: list,
        prev_head: list,
    ) -> None:
        """
        Persist newly confirmed rounds from StripTracker through db_manager.ingest_round().
        - Live single round (`len == 1`): attaches WS telemetry & non-stale server_round_id,
          and triggers betting_manager.handle_round_end().
        - Multi-round catch-up (`len > 1`): tags `history_strip_catchup` / `is_catchup=True`
          and SKIPS betting_manager.handle_round_end() so live bets are NEVER placed on backlog!
        """
        is_catchup_batch = len(new_rounds_chrono) > 1
        if is_catchup_batch:
            self._last_strip_catchup_count = len(new_rounds_chrono)
            logger.warning(
                "🔄 [StripTracker] Catch-up batch of %d rounds detected (%s). Tagging as CATCHUP (betting skipped).",
                len(new_rounds_chrono),
                new_rounds_chrono,
            )

        for idx, mult in enumerate(new_rounds_chrono):
            now = datetime.now()
            now_utc = datetime.now(timezone.utc)
            ev_id = event_ids[idx] if idx < len(event_ids) else ""
            is_catchup = is_catchup_batch
            src = "history_strip_catchup" if is_catchup else "history_strip"
            integrity_status = "CATCHUP" if is_catchup else "LIVE"

            if not is_catchup:
                raw_sid = str(self._current_server_round_id or "").strip()
                if raw_sid and db_manager.has_server_round_id(raw_sid):
                    logger.warning(
                        "⚠️ [StripTracker] Clearing stale WS server_round_id=%s already committed in SQLite.",
                        raw_sid,
                    )
                    raw_sid = ""
                    self._current_server_round_id = ""
                snap = self._capture_round_snapshot(mult, end_time=now, server_round_id=raw_sid)
                srv_id = snap["server_round_id"]
                ts_start = snap["round_start_time"]
                duration = (now - ts_start).total_seconds() if ts_start else 0.0
                total_win_crash = 0.0
                bets_list = []
                final_pc = int(snap["player_count_final"] or 0)
                if not self.round_active and self.game_frame and not self.game_frame.is_detached():
                    total_win_crash = await safe_frame_eval(self.game_frame, JS_GET_TOTAL_WIN, default=0.0)
                    bets_list = await safe_frame_eval(self.game_frame, JS_GET_BETS_LIST, default=[])
                    eval_pc = await safe_frame_eval(self.game_frame, JS_GET_PLAYER_COUNT, default=0)
                    if eval_pc and eval_pc > 0:
                        final_pc = int(eval_pc)
                total_bets = int(snap["total_bets_placed"] or 0)
                bets_lost = int(snap["bets_lost"] or 0)
                bets_won = max(0, total_bets - bets_lost)
                player_peak = int(snap["player_count_peak"] or 0)
                player_crash = int(snap["player_count_min_after_peak"] or final_pc)
                total_win_peak = round(float(snap["total_win_peak_kes"] or 0.0), 2)
                raw_bets_last = snap["bets_count_raw_last"]
                self.round_active = False
                self._round_ended = True
                self._round_end_inflight = False
                self.ws_tracker["in_round"] = False
                self.ws_tracker["round_settled"] = True
                self.ws_tracker["current_max"] = 0.0
                if self._round_end_timer and not self._round_end_timer.done():
                    self._round_end_timer.cancel()
                    self._round_end_timer = None
            else:
                # Missing telemetry MUST stay None (NULL), never fabricated as 0.
                srv_id = ""
                ts_start = None
                duration = None
                total_win_crash = None
                total_win_peak = None
                bets_list = []
                final_pc = None
                player_peak = None
                player_crash = None
                total_bets = None
                bets_lost = None
                bets_won = None
                raw_bets_last = ""

            round_event_id = (
                compute_round_event_id(0, ts_start, now_utc, mult, server_round_id=srv_id)
                if srv_id
                else (ev_id or compute_round_event_id(0, ts_start, now_utc, mult))
            )

            record = {
                "timestamp": now.strftime("%Y%m%d_%H%M%S"),
                "round_start_time": _to_utc_iso(ts_start),
                "round_end_time": _ri_to_utc_iso(now_utc),
                "round_duration_seconds": round(duration, 2) if duration is not None else None,
                "crash_multiplier": float(mult),
                "crash_detected_source": src,
                "integrity_status": integrity_status,
                "is_catchup": is_catchup,
                "round_origin": "RECOVERED_CATCHUP" if is_catchup else "LIVE_VERIFIED",
                "is_recovered": bool(is_catchup),
                "telemetry_mode": "multiplier_only" if is_catchup else "full",
                "strip_event_id": ev_id or None,
                "strip_anchor": list(prev_head[:8]),
                "server_round_id": srv_id,
                "round_event_id": round_event_id,
                "player_count_peak": player_peak,
                "player_count_at_crash": player_crash,
                "player_count_final": final_pc,
                "total_win_peak_kes": total_win_peak,
                "total_win_at_crash_kes": round(float(total_win_crash), 2) if total_win_crash is not None else None,
                "total_bets_placed": total_bets,
                "bets_lost": bets_lost,
                "bets_won": bets_won,
                "bets_count_raw_last": raw_bets_last,
                "bets_list_sample": bets_list,
                "bets_sample_size": len(bets_list) if not is_catchup else None,
            }

            async with self._save_lock:
                canonical = save_round(
                    record,
                    assign_round_number=True,
                    strip_head=strip_vals_newest_first,
                )
            if canonical is None:
                continue

            assigned_rnum = int(canonical["round_number"])
            self.round_number = assigned_rnum
            self._last_dispatched_mult = float(mult)
            self._last_dispatched_time = now
            self._last_dispatched_server_round_id = srv_id
            self._last_dispatched_dom_sig = "|".join(f"{float(v):.2f}" for v in strip_vals_newest_first[:6])
            self._last_crash_time = now
            self._diag["crash_events_dispatched"] += 1
            self._diag["rounds_persisted"] += 1

            # CRITICAL: never invoke live betting logic on catch-up backlog rounds!
            # During recovery hold, still forward live rounds so open bets settle and state updates continue;
            # betting_manager suppresses new bet placement while recovery hold flags are active.
            if not is_catchup and self.betting_manager:
                hold_betting = self._should_hold_betting_after_recovery(is_live_round=True)
                try:
                    await self.betting_manager.handle_round_end(
                        float(mult),
                        assigned_rnum,
                        player_count=final_pc,
                        total_win=total_win_peak,
                        total_bets=total_bets,
                        round_event_id=canonical.get("round_event_id") or round_event_id,
                        round_timestamp=canonical.get("round_end_time"),
                    )
                except Exception as be:
                    logger.error(f"❌ Error during betting manager execution: {be}", exc_info=True)
                if hold_betting:
                    logger.debug(f"⏸️ [Recovery Gate] Live round #{assigned_rnum} forwarded for settlement/state only (new bets held).")

            if not is_catchup:
                skip_optional_action = bool(getattr(self, "_skip_next_round_action", False))
                if skip_optional_action:
                    self._skip_next_round_action = False
                    logger.info(
                        "⏭️ Optional post-round UI action skipped for round #%d (canonical round record preserved).",
                        assigned_rnum,
                    )
                else:
                    try:
                        await self._maybe_claim_chat_rain()
                    except Exception as rain_err:
                        logger.debug(f"Chat rain tick skipped: {rain_err}")

                # Non-destructive session TTL & rhythm hooks (never skip canonical DB writes)
                if self.session_manager.state and self.session_id and not self._ttl_recovery_scheduled:
                    verdict = self.session_manager.state.expired(
                        rounds_seen=assigned_rnum,
                        anomaly_count=self.telemetry.total_http_anomalies(),
                    )
                    if verdict and self._is_idle_for_maintenance() and self._can_auto_login():
                        self._ttl_recovery_scheduled = True
                        logger.info(f"🕰️ Session TTL verdict: {verdict} — scheduling L3 recovery after cooldown")
                        self._spawn_background(self._schedule_ttl_recovery(verdict))

                if CFG.get("micro_sleep_enabled", True) and self._is_idle_for_maintenance():
                    if self.rhythm.should_micro_sleep():
                        secs = self.rhythm.micro_sleep_seconds()
                        import time as _time
                        self._micro_sleep_until = _time.time() + secs
                        logger.info(f"😴 Micro-sleep scheduled for idle UI/polling: {secs:.0f}s (canonical round recording stays WS-awake)")

                if CFG.get("skip_round_enabled", False):
                    if self.rhythm.should_skip_round(enabled=True):
                        self._skip_next_round_action = True
                        logger.info("⏭️ Scheduled optional UI action skip for next round (canonical recording preserved)")

    async def _poll_dom_payouts_watchdog(self):
        """
        SOLE AUTHORITATIVE ROUND WRITER (StripTracker + db_manager.ingest_round).
        Polls the deduplicated payout history strip (and wakes immediately when the
        observer or WS detects activity). Eliminates dom_observer -> dom_observer duplicates
        while preserving genuine consecutive identical multipliers.
        """
        if self._strip_wake_event is None:
            self._strip_wake_event = asyncio.Event()
        seed = self._build_initial_strip_seed()
        tracker = StripTracker(
            seed=seed,
            min_anchor=2,
            min_overlap=8,
            max_compare=20,
            confirm_polls=2,
            gap_confirm_polls=2,
        )
        self._strip_tracker = tracker
        if seed:
            logger.info("⚓ [StripTracker] Seeded anchor from canonical DB/history (%d bubbles, head=%s).", len(seed), seed[:5])
        else:
            logger.info("⚓ [StripTracker] No prior anchor found; first valid DOM strip will seed silently.")

        last_observer_recheck = datetime.now()
        consecutive_errors = 0

        while self._running:
            try:
                now = datetime.now()
                ws_healthy = bool(self.ws_connected and self._last_ws_activity and (now - self._last_ws_activity).total_seconds() < 8.0)
                if self._is_micro_sleeping():
                    # Slow idle DOM polling during micro-sleep while still waking instantly on WS/observer events
                    wait_sec = 2.5
                else:
                    wait_sec = 0.65 if ws_healthy else 0.4
                try:
                    await asyncio.wait_for(self._strip_wake_event.wait(), timeout=wait_sec)
                    self._strip_wake_event.clear()
                    # Tiny coalesce delay so Angular finishes prepending the new bubble into the strip.
                    await asyncio.sleep(0.08)
                except asyncio.TimeoutError:
                    pass

                if not self.game_frame or self.game_frame.is_detached():
                    await self._find_game_frame()
                    if not self.game_frame or self.game_frame.is_detached():
                        await asyncio.sleep(0.5)
                    continue

                res = await safe_frame_eval(self.game_frame, JS_GET_PAYOUTS_DEDUP, default=None, timeout=2.5)
                if isinstance(res, dict) and res.get("status") == "success":
                    vals = res.get("values") or []
                    if vals:
                        self._last_poll_success = datetime.now()
                        new_chrono, gap_detected, info = tracker.update(vals)
                        if info.get("status") == "seeded_initial":
                            snap_vals = tracker.snapshot()
                            db_manager.record_strip_state(snap_vals, gap_detected=False)
                            # Stage startup history-container multipliers into the recovered_rounds holder
                            # without injecting them as unverified live duplicates into canonical `rounds`.
                            seed_utc = datetime.now(timezone.utc).isoformat(timespec="microseconds")
                            head_sig = "|".join(f"{float(v):.2f}" for v in snap_vals[:12])
                            for pos, mval in enumerate(reversed(snap_vals[:25])):
                                db_manager.record_recovered_round(
                                    float(mval),
                                    round_origin="RECOVERED_STARTUP",
                                    source="history_strip_startup",
                                    event_time_utc=seed_utc,
                                    strip_event_id=f"startup|{seed_utc[:19]}|{pos}|{float(mval):.2f}",
                                    raw_record={
                                        "crash_multiplier": float(mval),
                                        "crash_detected_source": "history_strip_startup",
                                        "round_origin": "RECOVERED_STARTUP",
                                        "is_recovered": True,
                                        "telemetry_mode": "multiplier_only",
                                        "startup_head": head_sig,
                                    },
                                )
                            rec_stats = db_manager.reconcile_recovered_holder()
                            logger.info(
                                "⚓ [StripTracker] Initial strip anchored silently: %s | staged=%d verified=%s",
                                snap_vals[:6], min(len(snap_vals), 25), rec_stats,
                            )
                        elif gap_detected:
                            db_manager.record_strip_state(tracker.snapshot(), gap_detected=True, gap_info=info)
                            logger.warning("🚨 [StripTracker] Unmatched history-strip gap detected and recorded: %s", info)
                            await self._emit_integrity_alert(
                                f"History strip gap detected. prev={info.get('prev_head')} curr={info.get('curr_head')}"
                            )
                        elif new_chrono:
                            await self._process_strip_rounds(
                                new_chrono,
                                tracker.snapshot(),
                                info.get("event_ids") or [],
                                info.get("prev_head") or [],
                            )

                ws_silent = not self.ws_connected or (self._last_ws_activity and (now - self._last_ws_activity).total_seconds() > 30.0)
                if ws_silent and (now - last_observer_recheck).total_seconds() > 30.0:
                    last_observer_recheck = now
                    await self._ensure_game_frame_and_observer(timeout=2.0)

                consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                consecutive_errors += 1
                retry_delay = min(5.0, 0.5 * (2 ** min(consecutive_errors - 1, 4)))
                logger.warning(
                    "StripTracker writer iteration failed (%s); retrying in %.1fs (consecutive=%d)",
                    e, retry_delay, consecutive_errors,
                )
                await asyncio.sleep(retry_delay)

    async def _monitor_player_count(self):
        while self._running:
            await asyncio.sleep(2.0)
            if not self._can_poll_counters():
                continue
            try:
                count = await safe_frame_eval(self.game_frame, JS_GET_PLAYER_COUNT, default=0)
                if count > 0 and self._can_poll_counters():
                    if count > self.player_count_peak:
                        self.player_count_peak           = count
                        self.peak_reached                = True
                        self.player_count_min_after_peak = count
                    if self.peak_reached and count < self.player_count_min_after_peak:
                        self.player_count_min_after_peak = count
                    self.player_count_final = count
            except Exception:
                pass

    async def _monitor_total_win(self):
        while self._running:
            await asyncio.sleep(2.0)
            if not self._can_poll_counters():
                continue
            try:
                val = await safe_frame_eval(self.game_frame, JS_GET_TOTAL_WIN, default=0.0)
                if self._can_poll_counters() and val > self.total_win_peak:
                    self.total_win_peak = val
            except Exception:
                pass

    async def _keep_alive(self):
        while self._running:
            await asyncio.sleep(45)
            try:
                if self._is_micro_sleeping() or not self._is_idle_for_maintenance():
                    continue
                if getattr(self, "idle_behavior", None) and getattr(self.idle_behavior, "_running", False):
                    continue
                if self.page:
                    viewport = self.page.viewport_size
                    if viewport:
                        x = int(viewport["width"] * 0.5) + random.randint(-80, 80)
                        y = int(viewport["height"] * 0.5) + random.randint(-80, 80)
                        await self.page.mouse.move(x, y)
            except Exception:
                pass

    async def _find_game_frame(self) -> bool:
        if not self.page:
            return False

        # Collect candidates from every page in this browser context
        candidates = []
        seen = set()
        try:
            for f in self.page.frames:
                if id(f) not in seen:
                    seen.add(id(f))
                    candidates.append(f)
        except Exception:
            pass
        try:
            if self.context:
                for p in self.context.pages:
                    try:
                        for f in p.frames:
                            if id(f) not in seen:
                                seen.add(id(f))
                                candidates.append(f)
                    except Exception:
                        pass
        except Exception:
            pass

        if not candidates:
            return False

        best_frame = None
        best_score = -999
        best_desc = ""

        for f in candidates:
            score = 0
            try:
                if self.page and f == self.page.main_frame:
                    continue
                u = (f.url or "").lower()
            except Exception:
                continue

            # Skip top-level SportPesa pages entirely
            if "ke.sportpesa.com" in u and "spribegaming" not in u:
                continue

            # ─────────────────────────────────────────────────────────────
            # DOM EVIDENCE GATE
            # ─────────────────────────────────────────────────────────────
            dom_check = None
            try:
                dom_check = await safe_frame_eval(
                    f,
                    """() => ({
                        payouts:     document.querySelectorAll('.payouts-block .payout, .payouts-wrapper .payout, .payout').length,
                        canvas:      document.querySelectorAll('.stage-canvas canvas, canvas').length,
                        controls:    document.querySelectorAll('app-bet-control, .bet-control').length,
                        playerCount: document.querySelectorAll('.player-count').length,
                    })""",
                    default=None,
                    timeout=1.5,
                )
            except Exception:
                dom_check = None

            has_evidence = False
            if isinstance(dom_check, dict):
                has_canvas    = (dom_check.get("canvas") or 0) > 0
                has_controls  = (dom_check.get("controls") or 0) > 0
                has_payouts   = (dom_check.get("payouts") or 0) > 0
                has_players   = (dom_check.get("playerCount") or 0) > 0
                has_evidence  = has_canvas and (has_controls or has_payouts or has_players)

            url_bonus = (
                (500 if "airplane-next.spribegaming.com" in u else 0)
                + (200 if "aviaport=true" in u else 0)
                + (50 if "aviaport.spribegaming.com" in u else 0)
            )
            if not has_evidence and url_bonus < 100:
                continue

            # ─────────────────────────────────────────────────────────────
            # URL HEURISTICS  (weighted for the REAL game location)
            # ─────────────────────────────────────────────────────────────
            if "airplane-next.spribegaming.com" in u:
                score += 500
                if "aviaport=true" in u:
                    score += 200
            elif "aviaport.spribegaming.com" in u:
                score += 50
            elif "launch.spribegaming.com" in u:
                score += 30
            elif "spribegaming.com" in u and "aviator" in u:
                score += 40
            elif "spribegaming.com" in u:
                score += 20
            elif "game" in u and "spribe" in u:
                score += 10

            # ─────────────────────────────────────────────────────────────
            # DOM CONTENT INSPECTION  (the ground truth)
            # ─────────────────────────────────────────────────────────────
            if isinstance(dom_check, dict):
                if (dom_check.get("canvas") or 0) > 0:         score += 200
                if (dom_check.get("controls") or 0) > 0:       score += 150
                if (dom_check.get("payouts") or 0) > 0:        score += 150
                if (dom_check.get("playerCount") or 0) > 0:    score += 50

            if score > best_score:
                best_score = score
                best_frame = f
                best_desc = u

        if best_frame:
            self._diag["frame_selections"] += 1
            if self.game_frame != best_frame:
                self.game_frame = best_frame
                if self.betting_manager:
                    self.betting_manager.game_frame = best_frame
                logger.info(
                    f"🖼️ Game Frame found & resolved (score={best_score}): {best_desc[:120]}"
                )
            return True
        return False

    def _dump_diagnostics(self, reason: str = "periodic"):
        d = self._diag
        ic = _JOURNAL.snapshot_counters()
        logger.info(
            f"📊 [DIAG:{reason}] frames={d['frame_selections']} "
            f"validated={d['frame_validations_ok']} "
            f"obs_inject={d['observer_injections']} "
            f"obs_verified={d['observer_verified']} "
            f"ws_frames={d['ws_frames_received']} "
            f"crashes={d['crash_events_dispatched']} "
            f"persisted={d['rounds_persisted']} "
            f"rec_tail={ic['reconciled_tail']} "
            f"rec_int={ic['reconciled_interior']} "
            f"dedup_srv={ic['dedup_blocked_server_id']} "
            f"same_mult_ok={ic['observer_same_mult_caught']} "
            f"round_active={self.round_active} "
            f"ws_connected={self.ws_connected}"
        )

    def _on_frame_navigated(self, frame):
        try:
            url_lower = (frame.url or "").lower()
        except Exception:
            return

        if "spribegaming.com" not in url_lower:
            return
        if "aviator" not in url_lower and "aviaport" not in url_lower and "airplane" not in url_lower:
            return

        logger.info(f"🔄 Game Frame navigated / refreshed: {frame.url}")

        if self.round_active or self.ws_tracker.get("in_round", False):
            logger.warning("🔄 Stale browser round active during navigation/refresh! Recording lost round and resetting tracker...")
            try:
                self._record_lost_round(reason="frame_navigation_reset")
            except Exception as e:
                logger.error(f"Error recording lost round during navigation reset: {e}")

            self.round_active = False
            self._round_ended = True
            self._round_end_inflight = False
            self.ws_tracker["in_round"] = False
            self.ws_tracker["round_settled"] = True
            self.ws_tracker["current_max"] = 0.0
            self._cooldown_active = False

        self.live_bets_peak = 0
        self.live_bets_at_crash = 0
        self.last_raw_bets_string = ""
        self.player_count_peak = 0
        self.player_count_min_after_peak = 999999
        self.peak_reached = False
        self.player_count_final = 0
        self.total_win_peak = 0.0

        async def setup_and_recover():
            await asyncio.sleep(1.0)
            await self._find_game_frame()
            success = await self._ensure_game_frame_and_observer(timeout=15.0)
            if success:
                logger.info("✅ Observer re-injected after frame navigation.")
                asyncio.create_task(self._recover_missed_rounds())
            else:
                logger.warning("⚠️ Observer not re-injected after frame navigation — will retry on next round end.")

        asyncio.ensure_future(setup_and_recover())

    async def _is_login_in_progress(self) -> bool:
        if not self.page or self.page.is_closed():
            return False
        try:
            curr_url = self.page.url.lower()
            if any(term in curr_url for term in ["/login", "login.", "login?", "action=login", "signin", "/auth", "authenticate"]):
                return True

            for sel in (
                '#react-login',
                '[data-testid="login-form-phone-input"]',
                '[data-testid="login-form-password-input"]',
                '[data-testid="login-form-submit-button"]',
                'input[type="password"]',
            ):
                el = await self.page.query_selector(sel)
                if el and await el.is_visible():
                    return True

            modal = await self.page.query_selector(
                '.login-modal, .auth-modal, .login-popup, #login-modal, '
                '.modal:has-text("Log In"), .modal:has-text("Login")'
            )
            if modal and await modal.is_visible():
                return True
        except Exception:
            pass
        return False

    async def _ensure_game_launched(self):
        if not self.page or self.page.is_closed():
            return
        try:
            if await self._is_login_in_progress():
                return

            if any("spribegaming" in f.url for f in self.page.frames):
                return  # game is loading or loaded: leave it alone

            current_url = self.page.url.lower()
            if "/casino/game/" in current_url or "spribegaming" in current_url:
                return  # Already on the launched Aviator game page (/casino/game/200) or Spribe frame

            if "aviator" not in current_url and "spribegaming" not in current_url:
                if not any(term in current_url for term in ["login", "signin", "auth", "register", "signup"]):
                    landing_paths = ["/sports", "/highlights", "/home", "/casino", "/games", "/live", "/jackpot", "/virtuals"]
                    is_redirect_path = any(p in current_url for p in landing_paths) or current_url.rstrip("/").endswith("ke.sportpesa.com") or current_url.rstrip("/").endswith("ke.sportpesa.com/en")
                    if is_redirect_path:
                        now = asyncio.get_running_loop().time()
                        if (now - getattr(self, "_last_redirect_nav_time", 0.0)) > 10.0:
                            self._last_redirect_nav_time = now
                            logger.info(f"🔄 Post-login redirect detected ({self.page.url}). Navigating back to Aviator: {CFG['game_url']}")
                            try:
                                await self._act("page.goto", lambda: self.page.goto(CFG['game_url'], wait_until="domcontentloaded", timeout=30000))
                                await asyncio.sleep(2)
                            except Exception as nav_err:
                                logger.debug(f"Redirect navigation note: {nav_err}")

            if ("aviator" in current_url or "casino" in current_url) and (not self.game_frame or self.game_frame.is_detached()):
                play_selectors = [
                    "#aviator-landing-page > section > div > nav > button.btn.btn-outlined.btn-large.aviator-play-btn",
                    "button.aviator-play-btn",
                    "button[onclick*='openAviatorPlay']",
                    "button[aria-label='Play Aviator game']",
                    "button:has-text('Play Now')", "a:has-text('Play Now')",
                    "button:has-text('Play for Real')", "a:has-text('Play for Real')",
                    "button.play-now", "a.play-now",
                    "[data-testid='play-button']", "[data-testid='play-now']",
                    ".game-card[data-game*='aviator'] button", ".game-item:has-text('Aviator') button",
                    "button[data-game*='aviator']"
                ]
                now = asyncio.get_running_loop().time()
                if (now - getattr(self, "_last_play_click_time", 0.0)) > 5.0:
                    for sel in play_selectors:
                        try:
                            btn = await self.page.query_selector(sel)
                            if btn and await btn.is_visible():
                                try:
                                    label = ((await btn.inner_text()) or "").strip().lower()
                                    if "demo" in label:
                                        continue
                                except Exception:
                                    pass
                                self._last_play_click_time = now
                                logger.info(f"🎮 Found Aviator Play button '{sel}'. Auto-clicking to launch the game...")
                                await self._act("btn.click", lambda: btn.click(timeout=5000))
                                await asyncio.sleep(2)
                                break
                        except Exception:
                            pass
        except Exception as e:
            logger.debug(f"_ensure_game_launched note: {e}")

    async def _ensure_game_ready(self, timeout: float = 60.0) -> bool:
        timeout = max(timeout, float(CFG.get("game_load_timeout", 300.0)))
        start = asyncio.get_running_loop().time()
        frame_ok = False
        ws_ok = False
        config_retry_detected = False

        while (asyncio.get_running_loop().time() - start) < timeout:
            if await self._is_login_in_progress():
                last = self._last_login_attempt
                submits = int(getattr(self, "_login_submits", 0) or 0)
                cooldown = 60.0 if submits < 3 else 1800.0
                if self._can_auto_login() and (not last or (datetime.now() - last).total_seconds() > cooldown):
                    await self._attempt_form_login()
                elif self._can_auto_login() and submits >= 3 and not getattr(self, "_login_alert_sent", False):
                    self._login_alert_sent = True
                    logger.error(
                        "🛑 Auto-login paused after 3 failed submissions (30-min lockout protection cooldown). "
                        "Verify SP_USERNAME/SP_PASSWORD in .env or complete login manually."
                    )
                    bm = getattr(self, "betting_manager", None)
                    if bm is not None:
                        try:
                            self._spawn_background(bm.send_telegram_alert(
                                "🛑 *[AUTO-LOGIN LOCKOUT PROTECTION]* 🛑\n\n"
                                "• 3 automated login submissions did not clear the SportPesa login screen.\n"
                                "• Retrying paused for 30 minutes to prevent account lockout.\n"
                                "• Check `SP_USERNAME` / `SP_PASSWORD` in `.env` or complete login manually in the browser."
                            ))
                        except Exception:
                            pass
                elif not self._can_auto_login():
                    now_dbg = asyncio.get_running_loop().time()
                    if (now_dbg - getattr(self, "_last_login_prompt_time", 0.0)) > 10.0:
                        reason_skip = (
                            "SP_COOKIES_JSON is set (overrides form auto-login)"
                            if os.getenv("SP_COOKIES_JSON")
                            else "SP_USERNAME/SP_PASSWORD missing from environment/.env"
                        )
                        logger.info(f"ℹ️ Auto-login skipped: {reason_skip}.")
                start = asyncio.get_running_loop().time()
                now = start
                if (now - getattr(self, "_last_login_prompt_time", 0.0)) > 10.0:
                    self._last_login_prompt_time = now
                    logger.info("🔐 [LOGIN SCREEN DETECTED] Timer paused while waiting for authentication to complete.")
                await asyncio.sleep(2)
                continue

            if self._load_error in (403, 410, 429):
                err_status = int(self._load_error)
                err_url = str(getattr(self, "_load_error_url", None) or "")
                self._load_error = None
                self._load_error_url = None
                if err_status == 410:
                    is_host_410 = bool(err_url) and "spribegaming" not in err_url
                    if is_host_410:
                        logger.error(
                            "🚨 HTTP 410 Gone on host page (%s) — site/CDN rejected the browser request "
                            "(not a Spribe game-token expiry). Check stale cookies in ./profile/, "
                            "delete session_fingerprint.json, or set apply_playwright_stealth: false if testing.",
                            err_url,
                        )
                        max_retries = int(CFG.get("recovery_max_retries", 3))
                        retries = int(getattr(self, "_recovery_retries", 0) or 0)
                        if (
                            self._can_auto_login()
                            and retries < max_retries
                            and not self._recovery_in_progress
                            and not self.round_active
                            and not self._bet_busy()
                        ):
                            ok = await self._graded_recovery(3, "http_410_host_document")
                            if ok:
                                self._login_submits = 0
                                self._login_alert_sent = False
                                return True
                        await asyncio.sleep(30.0)
                        return False
                    logger.error("🚨 HTTP 410 on game document — session credentials likely expired.")
                    if self._can_auto_login() and not self._recovery_in_progress and not self.round_active and not self._bet_busy():
                        ok = await self._graded_recovery(3, "http_410_document")
                        if ok:
                            self._login_submits = 0
                            self._login_alert_sent = False
                            return True
                    await asyncio.sleep(15.0)
                    return False
                if err_status == 403 and self.telemetry.get_counter("http_403") >= 3:
                    logger.error("🚨 HTTP 403 repeated 3x on game — attempting L3 recovery.")
                    self.telemetry.reset_counter("http_403")
                    if self._can_auto_login() and not self._recovery_in_progress and not self.round_active and not self._bet_busy():
                        ok = await self._graded_recovery(3, "http_403_repeated")
                        if ok:
                            self._login_submits = 0
                            self._login_alert_sent = False
                            return True
                pause = 60.0 if err_status == 429 else 120.0
                logger.error(f"Server answered HTTP {err_status} for the game. Waiting {pause:.0f}s before recovery.")
                await asyncio.sleep(pause)
                return False

            if self.telemetry.get_counter("http_410") >= 3:
                logger.error("🚨 410 Gone detected 3x — session credentials look expired.")
                self.telemetry.reset_counter("http_410")
                if self._can_auto_login() and not self._recovery_in_progress and not self.round_active and not self._bet_busy():
                    ok = await self._graded_recovery(3, "http_410_repeated")
                    if ok:
                        self._login_submits = 0
                        self._login_alert_sent = False
                        return True
                return False

            if self.page and not self.page.is_closed():
                try:
                    challenge = await self.page.query_selector(
                        'iframe[src*="challenges.cloudflare.com"], '
                        'div#cf-challenge-running, '
                        'div:has-text("Verify you are human")'
                    )
                    if challenge:
                        self.telemetry.record_challenge("cloudflare_or_equivalent")
                        logger.error("🚨 Challenge page detected during game readiness check.")
                        if self._can_auto_login() and not self._recovery_in_progress and not self.round_active and not self._bet_busy():
                            ok = await self._graded_recovery(3, "challenge_page")
                            if ok:
                                self._login_submits = 0
                                self._login_alert_sent = False
                                return True
                        return False
                except Exception:
                    pass

            await self._ensure_game_launched()

            if not config_retry_detected and self.page and int(asyncio.get_running_loop().time() - start) % 5 == 0:
                try:
                    err_el = await self.page.query_selector("text='Retry limit of client config exceeded'")
                    if not err_el:
                        err_el = await self.page.query_selector("text='client config exceeded'")
                    if err_el:
                        config_retry_detected = True
                        logger.error("🚨 [SPRIBE SESSION CONFLICT] Detected Spribe error: 'Retry limit of client config exceeded!'")
                        logger.warning("👉 Root Cause: Aviator session token was invalidated or request rate limit reached.")
                        logger.warning("👉 Recovery Action: Pausing 20s for Spribe rate limit to expire, then re-navigating to base game URL...")
                        await asyncio.sleep(20)
                        try:
                            await self._act("page.goto", lambda: self.page.goto(CFG['game_url'], wait_until="domcontentloaded", timeout=45000))
                        except Exception as nav_err:
                            logger.debug(f"Recovery navigation note: {nav_err}")
                        start = asyncio.get_running_loop().time()
                        continue
                except Exception:
                    pass

            if not frame_ok:
                frame_ok = await self._ensure_game_frame_and_observer(timeout=2.5)
            if not ws_ok:
                ws_ok = self.ws_connected
                if ws_ok:
                    if (timeout - (asyncio.get_running_loop().time() - start)) < 30.0:
                        start = asyncio.get_running_loop().time() - (timeout - 30.0)

            # Robust handshake adaptation:
            if ws_ok and not frame_ok:
                if not self.game_frame or self.game_frame.is_detached():
                    await self._find_game_frame()
                if self.game_frame and not self.game_frame.is_detached():
                    try:
                        has_game_dom = await safe_frame_eval(
                            self.game_frame,
                            "() => !!document.querySelector('canvas, app-game, app-stage, .stage-board, app-bet-control, .bet-control, .bet-block, [class*=\"payout\"], app-root, body')",
                            default=False,
                            timeout=2.0
                        )
                        if has_game_dom:
                            logger.info("⚡ [Handshake Adaptation] WebSocket active and Game Frame DOM verified. Proceeding with system readiness.")
                            frame_ok = True
                            if self.betting_manager and self.betting_manager.game_frame != self.game_frame:
                                self.betting_manager.game_frame = self.game_frame
                                asyncio.create_task(self.betting_manager.handle_game_reloaded())
                    except Exception:
                        pass

            if frame_ok and ws_ok:
                logger.info("🚀 Game Engine handshakes completed successfully. System ready.")
                self._login_submits = 0
                self._login_alert_sent = False
                return True
            elapsed = int(asyncio.get_running_loop().time() - start)
            if not frame_ok:
                if elapsed % 5 == 0:
                    logger.info(f"⏳ Waiting for Aviator game frame / iframe to appear... ({elapsed}s / {int(timeout)}s)")
            elif not ws_ok:
                if elapsed % 5 == 0:
                    logger.info(f"⏳ Waiting for Aviator WebSocket live stream connection... ({elapsed}s / {int(timeout)}s)")
            await asyncio.sleep(1)
        logger.error(f"❌ Game ready timeout after {timeout}s: frame_ok={frame_ok}, ws_ok={ws_ok}")
        return False

    async def _close_browser_resources(self):
        self._intentional_page_close = True
        self._browser_closed_event = True
        if self.page:
            try:
                await self.page.close()
            except Exception:
                pass
            self.page = None

        if self.context:
            try:
                await self.context.close()
            except Exception:
                pass
            self.context = None

        if self.playwright:
            try:
                await self.playwright.stop()
            except Exception:
                pass
            self.playwright = None

        self.game_frame = None
        self.ws_connected = False
        self._dom_callback_page = None
        self._ws_context_bound = False
        self._response_context_bound = False
        self._close_context_bound = False
        self._intentional_page_close = False

        await asyncio.sleep(0.2)

        import sys
        import gc
        import subprocess
        
        gc.collect()
        
        if sys.platform.startswith("linux"):
            try:
                logger.info("🧹 [Watchdog] Sweeping lingering orphaned chromium processes to reclaim memory...")
                subprocess.run(["pkill", "-f", "chrome|chromium|playwright"], capture_output=True)
            except Exception:
                pass
        elif sys.platform.startswith("win32") or os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/IM", "chrome.exe", "/FI", "WINDOWTITLE eq about:blank*"],
                    capture_output=True
                )
            except Exception:
                pass

    def _spawn_background(self, coro) -> asyncio.Task:
        """Track fire-and-forget background tasks so _cleanup cancels and awaits them."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def _fill_login_field(self, el, value: str, field_name: str) -> bool:
        """Stealth-paced, React-safe input fill that verifies the committed DOM value (never logs secrets)."""
        try:
            await el.click(timeout=5000)
        except Exception:
            pass
        try:
            await el.fill("")
        except Exception:
            pass
        try:
            delay_ms = random.randint(45, 95) if CFG.get("rhythm_jitter_enabled", True) else 60
            await el.type(value, delay=delay_ms)
        except Exception as e:
            logger.debug(f"Typing {field_name} note: {e}")

        # Verify React controlled input actually accepted the value; fallback to fill() if dropped.
        try:
            if hasattr(el, "input_value"):
                current = await el.input_value()
                if current != value:
                    logger.debug(f"{field_name} input value mismatch after typing; applying clean fill fallback.")
                    await el.fill(value)
                    current = await el.input_value()
                return current == value
        except Exception:
            pass
        return True

    async def _attempt_form_login(self) -> Optional[bool]:
        """
        Tri-state login result:
          True  = submitted AND login screen cleared (verified authenticated transition)
          False = form found and submitted/attempted but failed or remained on login screen
          None  = no login form present / skipped (cooldown NOT started)
        """
        if os.getenv("SP_COOKIES_JSON"):
            logger.info("ℹ️ SP_COOKIES_JSON is set. Skipping automated form login.")
            return None

        username = (os.getenv("SP_USERNAME") or os.getenv("AVIATOR_SITE_USER") or "").strip()
        password = (os.getenv("SP_PASSWORD") or os.getenv("AVIATOR_SITE_PASS") or "").strip()
        if not username or not password:
            logger.info("ℹ️ No SP_USERNAME/SP_PASSWORD (or AVIATOR_SITE_USER/PASS) env vars set. Skipping automated form login.")
            return None

        if not self.page or self.page.is_closed():
            return None

        user_selectors = [
            '#user',
            '[data-testid="login-form-phone-input"]',
            'input[name="user"]',
            'input[name="username"]',
            'input[name="phone"]',
            'input[placeholder*="Mobile" i]',
            'input[placeholder*="Phone" i]',
            'input[type="tel"]',
            'input[type="text"]#username',
            '#username',
            '.login-username-input',
            'input[id*="login"]',
            'input[id*="username"]',
        ]
        pass_selectors = [
            '#password',
            '[data-testid="login-form-password-input"]',
            'input[name="password"]',
            'input[type="password"]',
            'input[placeholder*="Password" i]',
            '.login-password-input',
            'input[id*="password"]',
        ]
        submit_selectors = [
            '[data-testid="login-form-submit-button"]',
            '#react-login > div > main > div > form > button',
            'button[type="submit"]',
            'input[type="submit"]',
            'button.login-btn',
            '.btn-login',
            'button:has-text("Log in")',
            'button:has-text("Login")',
            'button:has-text("LOG IN")',
            'button:has-text("Submit")',
            '#login-submit-button',
            '[data-testid="login-submit"]',
        ]

        async def _find_visible(selectors):
            for selector in selectors:
                try:
                    el = await self.page.query_selector(selector)
                    if el and await el.is_visible():
                        return el, selector
                except Exception:
                    pass
            return None, ""

        logger.info("🔐 Checking for active SportPesa login form...")
        try:
            # Wait briefly for React SPA (#react-login) to finish mounting inputs after Play click.
            user_input = None
            pass_input = None
            user_sel = ""
            pass_sel = ""
            form_deadline = asyncio.get_running_loop().time() + 10.0
            while asyncio.get_running_loop().time() < form_deadline:
                # If already inside the game frame, stop waiting for login.
                try:
                    if any("spribegaming" in f.url for f in self.page.frames):
                        return None
                except Exception:
                    pass
                user_input, user_sel = await _find_visible(user_selectors)
                pass_input, pass_sel = await _find_visible(pass_selectors)
                if user_input and pass_input:
                    break
                await asyncio.sleep(0.5)

            # Only click a modal/page login trigger if the credential inputs aren't already visible
            # AND we are NOT on the Aviator landing page with a Play button (follow Play -> Login flow!).
            pwd_already_visible = bool(pass_input)
            if not pwd_already_visible:
                play_btn_present = False
                try:
                    play_el = await self.page.query_selector(
                        "button.aviator-play-btn, button[onclick*='openAviatorPlay'], button[aria-label='Play Aviator game']"
                    )
                    play_btn_present = bool(play_el and await play_el.is_visible())
                except Exception:
                    pass

                if not play_btn_present:
                    login_trigger_selectors = [
                        "button:has-text('Log in')", "button:has-text('Login')", "button:has-text('LOG IN')",
                        "a:has-text('Log in')", "a:has-text('Login')", "a:has-text('LOG IN')",
                        ".login-btn", ".btn-login", "#login-button", "[data-testid='login-button']",
                    ]
                    for selector in login_trigger_selectors:
                        try:
                            el = await self.page.query_selector(selector)
                            if el and await el.is_visible():
                                text = (await el.inner_text()) or ""
                                if any(x in text.upper() for x in ["SUBMIT", "ENTER"]):
                                    continue
                                logger.info(f"Clicking login trigger to open credentials panel: {selector}")
                                await self._act("el.click", lambda: el.click())
                                await asyncio.sleep(1.5)
                                user_input, user_sel = await _find_visible(user_selectors)
                                pass_input, pass_sel = await _find_visible(pass_selectors)
                                break
                        except Exception:
                            pass

            if not user_input:
                try:
                    inputs = await self.page.query_selector_all('input[type="text"], input[type="tel"]')
                    for inp in inputs:
                        if await inp.is_visible():
                            user_input = inp
                            user_sel = "fallback:input[text/tel]"
                            break
                except Exception:
                    pass

            if not pass_input:
                try:
                    inputs = await self.page.query_selector_all('input[type="password"]')
                    for inp in inputs:
                        if await inp.is_visible():
                            pass_input = inp
                            pass_sel = "fallback:input[password]"
                            break
                except Exception:
                    pass

            if not user_input or not pass_input:
                logger.info("ℹ️ Login form inputs not visible yet — NOT starting login cooldown.")
                return None

            logger.info(f"Found login inputs (user={user_sel}, password={pass_sel}). Typing credentials with human pacing...")
            await asyncio.sleep(random.uniform(0.6, 1.2) if CFG.get("rhythm_jitter_enabled", True) else 0.5)

            user_ok = await self._fill_login_field(user_input, username, "phone/username")
            await asyncio.sleep(random.uniform(0.4, 0.9) if CFG.get("rhythm_jitter_enabled", True) else 0.4)
            pass_ok = await self._fill_login_field(pass_input, password, "password")
            await asyncio.sleep(random.uniform(0.4, 0.8) if CFG.get("rhythm_jitter_enabled", True) else 0.4)

            if not user_ok or not pass_ok:
                logger.warning(f"⚠️ Login input verification incomplete (user_ok={user_ok}, pass_ok={pass_ok}). Aborting submit to avoid failed attempt.")
                return False

            submit_btn, submit_sel = await _find_visible(submit_selectors)
            if not submit_btn:
                try:
                    buttons = await self.page.query_selector_all('button')
                    for btn in buttons:
                        text = (await btn.inner_text()) or ""
                        if any(x in text.upper() for x in ["LOG IN", "LOGIN", "SUBMIT", "ENTER"]):
                            if await btn.is_visible():
                                submit_btn = btn
                                submit_sel = f"fallback:button('{text.strip()}')"
                                break
                except Exception:
                    pass

            if not submit_btn:
                logger.error("❌ Login fields were filled but failed to identify the login submit button.")
                return False

            try:
                is_enabled = getattr(submit_btn, "is_enabled", None)
                if callable(is_enabled) and not await is_enabled():
                    logger.warning("⚠️ Login submit button is currently disabled; skipping click this cycle.")
                    return False
            except Exception:
                pass

            # Start lockout-protection cooldown ONLY when credentials are actually submitted.
            self._last_login_attempt = datetime.now()
            self._login_submits = int(getattr(self, "_login_submits", 0) or 0) + 1
            logger.info(
                f"🚀 Submitting login form via '{submit_sel}' (attempt #{self._login_submits}/3 before 30m backoff)..."
            )
            await self._act("submit_btn.click", lambda: submit_btn.click())

            # Confirm login outcome: wait up to 15s for login form to disappear / game frame to appear.
            confirm_deadline = asyncio.get_running_loop().time() + 15.0
            while asyncio.get_running_loop().time() < confirm_deadline:
                await asyncio.sleep(1.0)
                if not await self._is_login_in_progress():
                    logger.info("✅ Login form cleared — authentication transition confirmed.")
                    self._login_submits = 0
                    self._login_alert_sent = False
                    return True
                try:
                    if any("spribegaming" in f.url for f in self.page.frames):
                        logger.info("✅ Aviator game frame detected — login succeeded.")
                        self._login_submits = 0
                        self._login_alert_sent = False
                        return True
                except Exception:
                    pass

            logger.warning(
                f"⚠️ Login form remained visible 15s after submit (attempt #{self._login_submits}). "
                "Will respect cooldown before retrying."
            )
            return False

        except Exception as e:
            logger.error(f"❌ Automated form login execution failed: {e}")
            return False

    def _can_auto_login(self) -> bool:
        user = (os.getenv("SP_USERNAME") or os.getenv("AVIATOR_SITE_USER") or "").strip()
        password = (os.getenv("SP_PASSWORD") or os.getenv("AVIATOR_SITE_PASS") or "").strip()
        # SP_COOKIES_JSON would put the old cookies straight back
        return bool(user and password and not os.getenv("SP_COOKIES_JSON"))

    def _session_age_hours(self) -> float:
        return self.session_manager.marker_age_hours()

    def _session_reset_due(self) -> bool:
        return self.session_manager.reset_due(
            can_auto_login=self._can_auto_login(),
            failed_starts=self._failed_starts,
            min_early_reset_hours=6.0,
        )

    def _rotate_profile(self, profile_dir: str) -> bool:
        """Move the old profile aside (one backup kept) so the next login is clean."""
        self.session_manager.profile_dir = str(profile_dir)
        rotated = self.session_manager.rotate_profile(keep_backup=True)
        if rotated:
            self._failed_starts = 0
        return rotated

    def _bet_busy(self) -> bool:
        bm = getattr(self, "betting_manager", None)
        if bm is None:
            return False
        eng = getattr(bm, "engine", None)
        sec_state = str(getattr(bm, "sec_state", "IDLE") or "IDLE")
        return bool(
            getattr(eng, "active_bet_sequence", False)
            or sec_state not in ("IDLE", "COMPLETED", "FAILED")
            or getattr(bm, "sec_bet_in_flight", False)
            or str(getattr(bm, "last_signal", "WAIT")).upper() == "BET"
        )

    async def _fingerprint_selfcheck(self) -> bool:
        if not self.page or not self.session_fingerprint:
            return True
        checks = await safe_frame_eval(
            self.page,
            r"""() => ({
                webdriver: navigator.webdriver,
                plugins: navigator.plugins.length,
                languages: navigator.languages.length,
                screenW: screen.width,
                screenH: screen.height,
                hw: navigator.hardwareConcurrency,
                mem: navigator.deviceMemory || 0,
            })""",
            default=None,
            timeout=3.0,
        )
        if not checks:
            logger.debug("Fingerprint self-check skipped (page eval unavailable).")
            return True
        fp = self.session_fingerprint
        ok = (
            checks.get("webdriver") in (None, False)
            and int(checks.get("plugins", 0) or 0) > 0
            and int(checks.get("languages", 0) or 0) > 0
            and int(checks.get("screenW", 0) or 0) == int(fp["screen"]["width"])
            and int(checks.get("screenH", 0) or 0) == int(fp["screen"]["height"])
        )
        if not ok:
            logger.warning(f"⚠️ Fingerprint self-check mismatch: {checks} vs {fp.get('screen')}")
            self.telemetry.record_challenge("fingerprint_selfcheck_mismatch", str(checks))
        return ok

    async def _fingerprint_drift_check(self) -> None:
        if not self.page or self.page.is_closed() or not self.session_fingerprint:
            return
        checks = await safe_frame_eval(
            self.page,
            r"""() => ({
                ua: navigator.userAgent,
                tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
                lang: navigator.language,
                w: screen.width,
                h: screen.height,
            })""",
            default=None,
            timeout=3.0,
        )
        if not checks:
            return
        fp = self.session_fingerprint
        drift = []
        if checks.get("ua") != fp.get("user_agent"):
            drift.append("ua")
        if checks.get("tz") != fp.get("timezone"):
            drift.append("tz")
        if checks.get("lang") and fp.get("locale") and not str(checks["lang"]).startswith(str(fp["locale"]).split("-")[0]):
            drift.append("lang")
        if (checks.get("w"), checks.get("h")) != (fp["screen"]["width"], fp["screen"]["height"]):
            drift.append("screen")
        if drift:
            logger.error(f"🚨 Fingerprint drift detected mid-session: {drift}")
            self.telemetry.record_challenge(f"fingerprint_drift:{','.join(drift)}")
            if self._is_idle_for_maintenance() and self._can_auto_login() and not self._recovery_in_progress:
                self._spawn_background(self._graded_recovery(3, f"fingerprint_drift:{','.join(drift)}"))

    async def _warm_session(self) -> None:
        """One-time warm-up: visit homepage, scroll, dwell, then navigate to game URL."""
        try:
            parts = urlsplit(CFG["game_url"])
            home_url = f"{parts.scheme}://{parts.netloc}/" if parts.scheme and parts.netloc else "https://ke.sportpesa.com/"
            logger.info("🔥 Session warming: visiting homepage first (%s)", _redact_url(home_url))
            await self._act("warm.goto", lambda: self.page.goto(home_url, wait_until="domcontentloaded", timeout=45000))
            await asyncio.sleep(random.uniform(2.0, 4.5))
            await self.page.mouse.wheel(0, random.randint(200, 600))
            await asyncio.sleep(random.uniform(1.0, 2.5))
            await self.page.mouse.move(
                random.randint(200, 800),
                random.randint(200, 600),
                steps=random.randint(10, 22),
            )
            await asyncio.sleep(random.uniform(1.5, 4.0))
            logger.info("🔥 Session warming complete — navigating to game URL")
        except Exception as e:
            logger.debug("Session warming note: %s", e)
        await self._act("page.goto", lambda: self.page.goto(CFG["game_url"], wait_until="domcontentloaded", timeout=60000))

    async def _init_browser(self, fresh: bool = False) -> bool:
        profile_dir = str(PROJECT_ROOT / "profile")
        reset_requested = (
            os.getenv("RESET_BROWSER_PROFILE", "").lower() == "true"
            or str(CFG.get("reset_browser_profile", "")).lower() == "true"
            or str(CFG.get("browser", {}).get("reset_browser_profile", "")).lower() == "true"
            or str(CFG.get("bot", {}).get("reset_browser_profile", "")).lower() == "true"
        )
        if fresh and reset_requested and os.path.exists(profile_dir):
            logger.warning(f"🧹 Resetting persistent profile directory as explicitly requested by RESET_BROWSER_PROFILE / reset_browser_profile: {profile_dir}")
            self._rotate_profile(profile_dir)
            self.session_fingerprint = None
            os.environ["RESET_BROWSER_PROFILE"] = "false"
            if "browser" in CFG and isinstance(CFG["browser"], dict):
                CFG["browser"]["reset_browser_profile"] = False
        else:
            logger.info(f"📁 [Profile Safeguard] Preserving persistent browser session profile in ./{profile_dir}/ (cookies and storage intact)")
        if self.context is None and self._session_reset_due():
            self._rotate_profile(profile_dir)
            self.session_fingerprint = None
        os.makedirs(profile_dir, exist_ok=True)

        if async_playwright is None:
            logger.error("❌ Playwright is not installed in the active Python environment.")
            logger.error("👉 Please run in your terminal / virtual environment:")
            logger.error("   pip install playwright playwright-stealth")
            logger.error("   playwright install chromium")
            return False

        # Coherent per-session fingerprint metadata (matched to host OS; native headers sent by default)
        use_fp = bool(CFG.get("fingerprint_enabled", True))
        spoof_ua = bool(CFG.get("spoof_user_agent", False))
        js_override = bool(CFG.get("fingerprint_js_override", False))
        host_platform = detect_host_platform()
        if use_fp:
            if not self.session_fingerprint:
                self.session_fingerprint = choose_non_correlated_fingerprint(
                    self._last_session_fingerprint,
                    should_rotate_fn=self.session_manager.should_rotate,
                    timezone_id="Africa/Nairobi",
                    prefer_platform=host_platform,
                )
                self._last_session_fingerprint = self.session_fingerprint
                state = self.session_manager.new_session(
                    self.session_fingerprint,
                    rounds_at_start=self.round_number,
                )
                self.session_id = state.session_id
                self.session_started_at = state.started_at
                self.rhythm = BehaviorRhythm(seed=self.session_id)
                self.telemetry.start_session(
                    self.session_id,
                    meta={
                        "platform": self.session_fingerprint.get("platform"),
                        "locale": self.session_fingerprint.get("locale"),
                        "viewport": self.session_fingerprint.get("viewport"),
                        "fresh": bool(fresh),
                    },
                )
            elif not self.session_manager.state:
                state = self.session_manager.new_session(
                    self.session_fingerprint,
                    rounds_at_start=self.round_number,
                    persist_marker=False,
                )
                self.session_id = state.session_id
                self.session_started_at = state.started_at
                if self.telemetry.session_id != self.session_id:
                    self.telemetry.start_session(
                        self.session_id,
                        meta={
                            "platform": self.session_fingerprint.get("platform"),
                            "locale": self.session_fingerprint.get("locale"),
                            "viewport": self.session_fingerprint.get("viewport"),
                            "fresh": bool(fresh),
                        },
                    )
            fp = self.session_fingerprint
        else:
            fp = {
                "user_agent": None,
                "platform": host_platform,
                "locale": "en-US",
                "timezone": "Africa/Nairobi",
                "viewport": {"width": 1920, "height": 1080},
                "screen": {"width": 1920, "height": 1080},
                "hardware_concurrency": 8,
                "device_memory": 8,
            }

        try:
            logger.info("Starting Playwright browser driver...")
            self.playwright = await async_playwright().start()
        except Exception as e:
            self.playwright = None
            logger.error("Playwright driver startup failed: %s", e, exc_info=True)
            return False
        
        env_headless = os.getenv("SCRAPER_HEADLESS")
        if env_headless is not None:
            is_headless = env_headless.lower() == "true"
        elif CFG.get("headless") is not None:
            is_headless = bool(CFG["headless"])
        else:
            is_headless = not (os.name == "nt" or sys.platform == "darwin")
            
        logger.info(f"Launch parameters resolved: Headless Mode = {is_headless} (Platform: {sys.platform}, OS: {os.name})")
        
        vp = fp["viewport"]
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            f"--window-size={vp['width']},{vp['height']}",
        ]
        if not use_fp:
            launch_args.append("--start-maximized")
        if os.getenv("SCRAPER_ALLOW_NO_SANDBOX", "").lower() == "true":
            launch_args.extend(["--no-sandbox", "--disable-setuid-sandbox"])
        launch_kwargs = {
            "user_data_dir": profile_dir,
            "headless": is_headless,
            "viewport": vp,
            "locale": fp["locale"],
            "timezone_id": fp["timezone"],
            "args": launch_args,
            "ignore_https_errors": False,
        }
        if spoof_ua and fp.get("user_agent"):
            launch_kwargs["user_agent"] = fp["user_agent"]
            logger.info("Using explicit spoofed User-Agent (spoof_user_agent=True).")
        else:
            logger.info("Using browser's native User-Agent & Client Hints (spoof_user_agent=False).")

        browser_channel = str(os.getenv("F35_BROWSER_CHANNEL", CFG.get("browser_channel", "chrome")) or "").strip()
        try:
            if browser_channel and browser_channel.lower() != "chromium":
                try:
                    self.context = await self.playwright.chromium.launch_persistent_context(
                        channel=browser_channel,
                        **launch_kwargs,
                    )
                    logger.info(f"🌐 Launched system browser channel: {browser_channel}")
                except Exception as ch_err:
                    logger.warning(
                        f"⚠️ Browser channel '{browser_channel}' unavailable ({ch_err}); "
                        "falling back to Playwright bundled Chromium."
                    )
                    self.context = await self.playwright.chromium.launch_persistent_context(**launch_kwargs)
            else:
                self.context = await self.playwright.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as e:
            logger.error(f"❌ launch_persistent_context failed: {e}")
            await self._close_browser_resources()
            return False

        if not self._response_context_bound:
            try:
                self.context.on("response", self._log_bad_response)
                self._response_context_bound = True
            except Exception:
                pass

        if CFG.get("apply_playwright_stealth", True):
            stealth_config = Stealth()
            await stealth_config.apply_stealth_async(self.context)
        else:
            logger.info("playwright-stealth patches disabled by config (apply_playwright_stealth=False).")
        if use_fp and js_override:
            try:
                await self.context.add_init_script(build_stealth_init_script(fp))
            except Exception as e:
                logger.debug("Fingerprint init script note: %s", e)

        cookies_env = os.getenv("SP_COOKIES_JSON")
        if cookies_env:
            logger.info("🔑 Injecting authenticated cookies into persistent browser context...")
            try:
                cookies = json.loads(cookies_env)
                for c in cookies:
                    if "domain" not in c or not c["domain"]:
                        c["domain"] = "ke.sportpesa.com"
                await self.context.add_cookies(cookies)
                logger.info("✅ Cookie injection complete. Bypassing manual interactive logins!")
            except Exception as e:
                logger.error(f"❌ Failed to parse/inject SP_COOKIES_JSON: {e}")

        # Reuse the default tab created by launch_persistent_context to avoid an orphaned about:blank tab.
        self._browser_closed_event = False
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        self._bind_browser_events()

        # Sync stored fingerprint metadata to real native browser properties when not spoofing,
        # so self-check / drift-check never raise false mismatches against native Chrome.
        if use_fp and not spoof_ua and self.session_fingerprint:
            try:
                native = await safe_frame_eval(
                    self.page,
                    r"""() => ({
                        ua: navigator.userAgent,
                        platform: navigator.platform,
                        lang: navigator.language,
                        w: screen.width,
                        h: screen.height,
                        hw: navigator.hardwareConcurrency || 8,
                        mem: navigator.deviceMemory || 8,
                    })""",
                    default=None,
                    timeout=3.0,
                )
                if native and native.get("ua"):
                    synced = dict(self.session_fingerprint)
                    synced["user_agent"] = native["ua"]
                    if native.get("platform"):
                        synced["platform"] = native["platform"]
                    if native.get("lang"):
                        synced["locale"] = native["lang"]
                    if not js_override and native.get("w") and native.get("h"):
                        synced["screen"] = {"width": int(native["w"]), "height": int(native["h"])}
                    if not js_override:
                        synced["hardware_concurrency"] = int(native.get("hw", synced.get("hardware_concurrency", 8)))
                        synced["device_memory"] = int(native.get("mem", synced.get("device_memory", 8)))
                    self.session_fingerprint = synced
                    self._last_session_fingerprint = synced
                    fp = synced
                    self.session_manager.save_fingerprint(synced)
            except Exception as sync_err:
                logger.debug("Native fingerprint sync note: %s", sync_err)

        if use_fp and CFG.get("fingerprint_selfcheck", True):
            try:
                await self._fingerprint_selfcheck()
            except Exception as fp_err:
                logger.debug("Fingerprint self-check note: %s", fp_err)

        logger.info(f"⏳ Navigating to {CFG['game_url']} …")
        try:
            self._load_error = None
            self._load_error_url = None
            if fresh and CFG.get("session_warming", True):
                await self._warm_session()
            else:
                await self._act("page.goto", lambda: self.page.goto(CFG['game_url'], wait_until="domcontentloaded", timeout=60000))
            logger.info("✅ Base Page loaded successfully")
        except Exception as e:
            logger.error(f"❌ Page loading failed: {e}")
            await self._close_browser_resources()
            return False

        has_credentials = bool(
            (os.getenv("SP_USERNAME") or os.getenv("AVIATOR_SITE_USER") or "").strip()
            and (os.getenv("SP_PASSWORD") or os.getenv("AVIATOR_SITE_PASS") or "").strip()
        )
        # Follow the exact SportPesa site flow:
        #   1) On Aviator landing page, click PLAY first (openAviatorPlay()).
        #      - If cookies are valid, Play opens /casino/game/200 directly.
        #      - If logged out (e.g. RESET_BROWSER_PROFILE=true or cookies rejected),
        #        Play opens the #react-login form.
        #   2) ONLY AFTER the login form appears, fill credentials and submit.
        if not cookies_env:
            try:
                if not await self._is_login_in_progress():
                    play_btn = await self.page.query_selector(
                        "#aviator-landing-page > section > div > nav > button.btn.btn-outlined.btn-large.aviator-play-btn, "
                        "button.aviator-play-btn, button[onclick*='openAviatorPlay'], button[aria-label='Play Aviator game']"
                    )
                    if play_btn and await play_btn.is_visible():
                        logger.info("🎮 Following site flow: clicking Aviator PLAY button first (launches game if logged in, or opens login page if logged out)...")
                        self._last_play_click_time = asyncio.get_running_loop().time()
                        await self._act("play_btn.click", lambda: play_btn.click(timeout=5000))
                        # Give SportPesa SPA a moment to route either to /casino/game/200 or #react-login.
                        await asyncio.sleep(2.5)
                    elif not has_credentials:
                        login_btn = await self.page.query_selector("button:has-text('Log in'), button:has-text('Login'), button:has-text('LOG IN'), a:has-text('Login'), a:has-text('LOG IN'), .btn-login, .login-btn")
                        if login_btn and await login_btn.is_visible():
                            logger.info("🔐 Detected SportPesa Login button. Clicking to open the login form for you...")
                            await self._act("login_btn.click", lambda: login_btn.click())
            except Exception as flow_err:
                logger.debug(f"Initial Play-first flow note: {flow_err}")

            if has_credentials and await self._is_login_in_progress():
                login_state = await self._attempt_form_login()
                if login_state is False:
                    logger.warning("⚠️ Automated form login did not clear the login screen; _ensure_game_ready will retry within lockout-safe limits.")
            elif not has_credentials:
                if not is_headless and fresh:
                    logger.info("🔐 [LOCAL RUN] If session is not authenticated, please log in in the opened browser. Waiting for Aviator game frame...")
                elif is_headless:
                    logger.warning("⚠️ Running in headless mode without credentials/cookies. Make sure persistent profile is pre-authenticated!")

        init_timeout = float(CFG.get("game_load_timeout", 300.0)) if not is_headless else max(60.0, float(CFG.get("game_load_timeout", 300.0)))
        ready = await self._ensure_game_ready(timeout=init_timeout)
        if not ready:
            logger.error("❌ Game ready checks failed (iframe/MutationObserver was not resolved within timeout)")
            await self._close_browser_resources()
            return False

        if not self.session_id:
            state = self.session_manager.new_session(fp, rounds_at_start=self.round_number)
            self.session_id = state.session_id
            self.session_started_at = state.started_at
        if self.telemetry.session_id != self.session_id:
            self.telemetry.start_session(
                self.session_id,
                meta={
                    "platform": fp.get("platform"),
                    "locale": fp.get("locale"),
                    "viewport": fp.get("viewport"),
                    "fresh": bool(fresh),
                },
            )
        return True

    async def _cleanup(self):
        if getattr(self, "idle_behavior", None):
            try:
                await self.idle_behavior.stop()
            except Exception:
                pass
            self.idle_behavior = None
        tracked = [
            self._keep_alive_task,
            self._health_task,
            self._live_bets_task,
            self._dom_watchdog_task,
            self._reconciler_task,
            self._player_task,
            self._total_win_task,
            self._heartbeat_task,
            *list(self._background_tasks),
        ]
        for task in tracked:
            if task and not task.done():
                task.cancel()
        for task in tracked:
            if task and not task.done():
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
        self._background_tasks.clear()
        await self._close_browser_resources()
        _release_instance_lock(getattr(self, "_instance_lock_path", ""))

    async def _maybe_claim_chat_rain(self) -> None:
        """Idle-gap rain claim. Never interferes with active martingale / P2."""
        claimer = getattr(self, "chat_rain", None)
        if not claimer or not getattr(claimer, "enabled", False):
            return
        if not self.page or self.page.is_closed():
            return
        # Busy if primary sequence active or secondary in-flight
        busy = False
        bm = getattr(self, "betting_manager", None)
        if bm is not None:
            eng = getattr(bm, "engine", None)
            if eng is not None and getattr(eng, "active_bet_sequence", False):
                busy = True
            sec_state = str(getattr(bm, "sec_state", "IDLE") or "IDLE")
            if sec_state not in ("IDLE", "COMPLETED", "FAILED") or getattr(bm, "sec_bet_in_flight", False):
                busy = True
            if str(getattr(bm, "last_signal", "WAIT")).upper() == "BET":
                busy = True
        if self.system_mode in ("STOPPED", "SLEEP") or self._is_micro_sleeping():
            return
        try:
            result = await claimer.maybe_claim(self.page, busy=busy)
            if result and result.action not in ("poll_cooldown", "no_offer", "disabled", "busy", "claim_cooldown", "fail_cooldown", "locked"):
                logger.info(f"[Rain] result action={result.action} detail={result.detail}")
        except Exception as e:
            logger.debug(f"[Rain] maybe_claim error: {e}")

    async def run(self):
        if not _acquire_instance_lock(self._instance_lock_path):
            self._running = False
            return
        self._running = True
        self._strip_wake_event = asyncio.Event()
        fresh_start = True
        init_retry_delay = 15.0
        while self._running:
            try:
                is_first_attempt = fresh_start
                fresh_start = False
                if not await self._init_browser(fresh=is_first_attempt):
                    self._failed_starts += 1
                    logger.warning("Browser/game initialization did not complete; retrying in %.0fs.", init_retry_delay)
                    await asyncio.sleep(init_retry_delay)
                    init_retry_delay = min(300.0, init_retry_delay * 2.0)
                    continue
                
                init_retry_delay = 15.0
                self._failed_starts = 0
                
                self._health_task    = asyncio.create_task(self._health_monitor())
                self._dom_watchdog_task = asyncio.create_task(self._poll_dom_payouts_watchdog())
                self._keep_alive_task = asyncio.create_task(self._keep_alive())
                self._live_bets_task = asyncio.create_task(self._monitor_live_bets_counter())
                self._heartbeat_task  = asyncio.create_task(self._heartbeat_monitor())
                
                self._player_task    = asyncio.create_task(self._monitor_player_count())
                self._total_win_task = asyncio.create_task(self._monitor_total_win())

                if CFG.get("idle_behavior_enabled", True):
                    self.idle_behavior = IdleBehavior(
                        page_provider=lambda: self.page,
                        is_busy_cb=lambda: not self._is_idle_for_maintenance(),
                        rng=random.Random(self.session_id),
                        micro_error_enabled=bool(CFG.get("micro_error_enabled", False)),
                    )
                    self.idle_behavior.start()

                if hasattr(self, "betting_manager") and self.betting_manager:
                    try:
                        self.betting_manager.ensure_telegram_bots_running()
                    except Exception as tg_err:
                        logger.warning(f"⚠️ Could not ensure Telegram bot supervisor: {tg_err}")

                print(f"\n🚀 Autonomous Aviator Scraper fully operational!")
                print(f"📂 Storing round data records into ./{DATA_DIR}/")
                print("   Execution is fully unmonitored. Continuous health monitor and DOM watchdog active.\n")
                
                while self._running:
                    await asyncio.sleep(1.0)
                    if self._session_reset_due() and self._is_idle_for_maintenance():
                        break
                if not self._running:
                    break
                logger.info("Scheduled session reset: restarting the browser between rounds.")
                await self._cleanup()
                if not _acquire_instance_lock(self._instance_lock_path):
                    break
                fresh_start = True
                continue
            except KeyboardInterrupt:
                print("\n⛔ Scraper halted cleanly via keyboard interrupt.")
                self._running = False
                break
            except (PlaywrightError, Exception) as e:
                logger.error(f"Scraper encountered structural loop failure: {e}", exc_info=True)
                await self._cleanup()
                fresh_start = False
                logger.warning("Scraper loop recovery will retry in %.0fs.", init_retry_delay)
                await asyncio.sleep(init_retry_delay)
                init_retry_delay = min(300.0, init_retry_delay * 2.0)
                continue
        await self._cleanup()

# ---------------------------------------------------------------------------
# Script Entry Point
# ---------------------------------------------------------------------------
async def main():
    scraper = AviatorScraper()
    try:
        await scraper.run()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await scraper._cleanup()

if __name__ == "__main__":
    if sys.platform.startswith("win32"):
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        except Exception:
            pass
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("\n⛔ Scraper halted cleanly.")
    except Exception as e:
        if "GetQueuedCompletionStatus" not in str(e):
            logger.error(f"Top-level execution error: {e}")
