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

# ---------------------------------------------------------------------------
# Logging Configuration (Configured first so module initializations are visible)
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(str(PROJECT_ROOT / "scraper.log"), encoding="utf-8"),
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
from round_integrity import (
    DurableRoundJournal,
    compute_round_event_id,
    extract_ws_event,
    find_payout_gap,
    is_duplicate_crash_event,
    normalize_utc_dt,
    tail_read_jsonl,
    to_utc_iso as _ri_to_utc_iso,
)

# Initialize SQLite database and auto-sync historical rounds from JSONL if needed
db_manager.init_db()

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
    const el = document.querySelector('span.bets-count');
    return el ? el.innerText.trim() : '';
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
        const target = document.querySelector(
            '.payouts-block, app-payouts-block, .payouts-wrapper, .bubble-multiplier-wrapper, ' +
            'app-bubble-multiplier, .payouts, div.payouts, app-stats-widget, .stats-widget, ' +
            '.payouts-slider, .payout-list, .result-history, [class*="payout"], [class*="bubble-multiplier"]'
        ) || document.querySelector('app-game, app-stage, .stage-board, .game-container, app-root') || document.body;
        
        if (!target) return "target_not_found";
        
        // If observer is already active and attached to the currently connected DOM target, keep it
        if (window._crashObserver && window._crashObserverTarget === target && target.isConnected) {
            return "already_active";
        }
        
        // If target was replaced/detached by framework re-render, cleanly disconnect old observer
        if (window._crashObserver) {
            try { window._crashObserver.disconnect(); } catch (e) {}
            window._crashObserver = null;
        }
        
        window._crashObserverTarget = target;
        window._lastDetectedPayoutStr = "";
        window._lastDetectedPayoutEl = null;
        window._lastDetectedPayoutSig = "";
        
        const notifyCallback = (valStr, sig) => {
            if (!valStr) return;
            const cb = window.onDomCrashValueDetected || 
                       (window.top && window.top.onDomCrashValueDetected) || 
                       (window.parent && window.parent.onDomCrashValueDetected);
            if (typeof cb === 'function') {
                try { cb(valStr, sig || ''); } catch (e) {}
            }
        };

        const observer = new MutationObserver((mutations) => {
            try {
                const nodes = Array.from(document.querySelectorAll(
                    '.payouts-block .payout, app-payouts-block .payout, .payouts-wrapper .payout, ' +
                    'app-bubble-multiplier, .bubble-multiplier, [class*="payout-item"]'
                ));
                if (nodes.length === 0) return;
                const nodeSet = new Set(nodes);
                const topNodes = nodes.filter((el) => {
                    let p = el.parentElement;
                    while (p) {
                        if (nodeSet.has(p)) return false;
                        p = p.parentElement;
                    }
                    return true;
                });
                const firstPayout = topNodes[0];
                if (!firstPayout) return;
                const valStr = String(firstPayout.innerText || '').trim();
                if (!valStr) return;
                const normVals = topNodes.slice(0, 5).map((n) => {
                    const t = String(n.innerText || n.textContent || '').replace(/x/gi, '').trim();
                    const v = parseFloat(t);
                    return (!isNaN(v) && v >= 1.0 && v <= 1000000) ? v.toFixed(2) : t;
                });
                const sig = normVals.join('|');
                const nodeChanged = (firstPayout !== window._lastDetectedPayoutEl);
                const valChanged = (valStr !== window._lastDetectedPayoutStr);
                const sigChanged = (sig !== window._lastDetectedPayoutSig);
                if (valChanged || nodeChanged || sigChanged) {
                    window._lastDetectedPayoutStr = valStr;
                    window._lastDetectedPayoutEl = firstPayout;
                    window._lastDetectedPayoutSig = sig;
                    notifyCallback(valStr, sig);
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
def save_round(record: dict) -> bool:
    """Persist a round durably (dedup + flush + fsync) to JSONL and non-destructively to SQLite."""
    rnum = record.get("round_number", 0)
    try:
        written, skip_reason = _JOURNAL.append_round_durable(record)
        if not written:
            logger.debug(f"⏭️ Skipped duplicate Round #{rnum} ({skip_reason})")
            return False
    except Exception as e:
        logger.error(f"Failed to append JSONL: {e}")
        return False

    try:
        db_manager.insert_round(record)
    except Exception as e:
        logger.error(f"Failed to insert round into SQLite: {e}")

    logger.info(f"✅ Round #{rnum} processed successfully → Crash: {record['crash_multiplier']}x | Saved → {JSONL_PATH}")
    return True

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

        # Initialize round number from history if exists to maintain sequential continuity
        last_round = _get_last_recorded_round()
        if last_round:
            self.round_number = last_round.get("round_number", 0)
            logger.info(f"📈 Initialized round number from history: #{self.round_number}")
        else:
            self.round_number = 0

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
        self._recently_reloaded = False
        self._reload_time = None
        self._reload_grace_period = 240.0 # High grace period for cloud environments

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
        return snap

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

        # Fast-path explicit server crash event (only on explicit crash/end keys, never on climb ticks)
        if is_crash and mult >= 1.0:
            effective_sid = srv_id or self._current_server_round_id
            if is_duplicate_crash_event(
                crash_val=mult,
                now=now,
                last_dispatched_mult=self._last_dispatched_mult,
                last_dispatched_time=self._last_dispatched_time,
                last_server_round_id=self._last_dispatched_server_round_id,
                new_server_round_id=effective_sid,
            ):
                return
            _JOURNAL.counters.ws_crash_fastpath += 1
            if not self.round_active:
                self._spawn_background(self._salvage_missed_round(mult, server_round_id=effective_sid, source="ws_crash_fastpath"))
            else:
                self._dispatch_round_end(mult, source="ws_crash_fastpath", server_round_id=effective_sid)
            return

        tracker = self.ws_tracker
        in_round = bool(tracker.get("in_round", False))
        if mult >= 1.0:
            # Never drop real frames for a new round during slow post-round work; only guard sub-second bounce.
            if not in_round and self._in_bounce_guard(now):
                if not srv_id or srv_id == self._last_dispatched_server_round_id:
                    return

            if not in_round:
                if self._round_end_timer and not self._round_end_timer.done():
                    self._round_end_timer.cancel()
                    self._round_end_timer = None
                self._active_round_id += 1
                self._current_round_id = self._active_round_id
                self._current_server_round_id = srv_id
                self._round_ended = False
                self._round_end_inflight = False
                self.round_active = True
                self._round_start_time = now

                # Reset metrics cleanly for the new round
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
                self.round_number += 1
                logger.info(
                    f"🛫 Round #{self.round_number} initiated"
                    f"{f' (srv={srv_id})' if srv_id else ''}. Multiplier starting to climb..."
                )
                self._round_end_timer = asyncio.ensure_future(
                    self._round_end_timeout_handler()
                )
            else:
                if srv_id and not self._current_server_round_id:
                    self._current_server_round_id = srv_id
                if mult > tracker.get("current_max", 0.0):
                    tracker["current_max"] = mult
            tracker["last_value"] = mult
            return
        tracker["last_value"] = mult

    # ---------------------------------------------------------------------------
    # Exposed DOM Callback – Instantly executed when MutationObserver fires
    # ---------------------------------------------------------------------------
    def _on_dom_crash_value_detected(self, val_str: str, dom_sig: str = ""):
        """Highly responsive callback mapped directly into Chrome's window context."""
        try:
            val = float(str(val_str).replace("x", "").strip())
            if 1.0 <= val <= 1_000_000:
                now = datetime.now()
                sig_str = str(dom_sig or "").strip()
                dom_sig_changed = bool(sig_str and sig_str != self._last_dispatched_dom_sig)
                same_mult_back_to_back = (
                    self._last_dispatched_mult is not None
                    and abs(self._last_dispatched_mult - val) < 0.005
                    and dom_sig_changed
                )
                if is_duplicate_crash_event(
                    crash_val=val,
                    now=now,
                    last_dispatched_mult=self._last_dispatched_mult,
                    last_dispatched_time=self._last_dispatched_time,
                    last_server_round_id=self._last_dispatched_server_round_id,
                    new_server_round_id=self._current_server_round_id,
                    dom_sig_changed=dom_sig_changed,
                    last_dom_sig=self._last_dispatched_dom_sig,
                    new_dom_sig=sig_str,
                ):
                    logger.debug(f"⚡ DOM Crash Event @ {val:.2f}x matches recent dispatch. Skipping duplicate.")
                    return

                if same_mult_back_to_back:
                    _JOURNAL.counters.observer_same_mult_caught += 1
                    logger.info(f"⚡ Caught back-to-back identical crash @ {val:.2f}x via DOM bubble signature shift")
                self._last_dom_sig_seen = sig_str
                logger.info(f"💥 DOM Crash Event Intercepted (Fast Path) @ {val:.2f}x")
                self._last_crash_time = now
                if not self.round_active:
                    # Never drop a genuinely new bubble during slow post-round work!
                    self._spawn_background(
                        self._salvage_missed_round(val, dom_sig=sig_str, source="dom_salvage")
                    )
                else:
                    self._dispatch_round_end(val, source="dom_observer", dom_sig=sig_str)
        except Exception as e:
            logger.debug(f"Parsing DOM mutation string failed: {val_str} ({e})")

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
        now = datetime.now()
        dom_sig_changed = bool(dom_sig and dom_sig != self._last_dispatched_dom_sig)
        if is_duplicate_crash_event(
            crash_val=crash_val,
            now=now,
            last_dispatched_mult=self._last_dispatched_mult,
            last_dispatched_time=self._last_dispatched_time,
            last_server_round_id=self._last_dispatched_server_round_id,
            new_server_round_id=server_round_id,
            dom_sig_changed=dom_sig_changed,
            last_dom_sig=self._last_dispatched_dom_sig,
            new_dom_sig=dom_sig,
        ):
            logger.debug(f"⚡ Salvage skipped: {crash_val:.2f}x matches recent dispatch.")
            return
        if self._round_end_inflight:
            # Wait briefly for the previous dispatch snapshot to complete rather than dropping this round.
            for _ in range(10):
                await asyncio.sleep(0.05)
                if not self._round_end_inflight:
                    break
        if self.round_active:
            # A live round already claimed the state — dispatch cleanly against it.
            self._dispatch_round_end(crash_val, source=source, server_round_id=server_round_id, dom_sig=dom_sig)
            return
        self.round_number += 1
        self._round_start_time = now
        self._current_server_round_id = str(server_round_id or "").strip()
        self.round_active = True
        self._current_round_id = self._active_round_id + 1
        self._active_round_id = self._current_round_id
        self._round_ended = False
        self._round_end_inflight = False

        self.player_count_peak = 0
        self.player_count_min_after_peak = 999999
        self.peak_reached = False
        self.player_count_final = 0
        self.total_win_peak = 0.0

        self.ws_tracker["in_round"] = True
        self.ws_tracker["round_settled"] = False
        self.ws_tracker["current_max"] = crash_val
        logger.warning(f"🔄 Salvaging missed round #{self.round_number} (crash={crash_val:.2f}x, src={source})")
        self._dispatch_round_end(crash_val, source=source, server_round_id=server_round_id, dom_sig=dom_sig)

    async def _recover_missed_rounds(self):
        """
        Queries the DOM payouts block to detect any missed rounds during reloads/restarts,
        matching them against the last recorded sequence in JSONL to ensure zero gaps and data integrity.
        
        Ensures the game has fully loaded, the WebSocket is connected, and the payouts block is 
        visible and populated with multipliers before initiating the check, retrying if necessary.
        """
        if self._recovery_in_progress:
            logger.info("ℹ️ Missed rounds recovery already in progress. Skipping duplicate invocation.")
            return
        self._recovery_in_progress = True

        logger.info("🔍 Initiating missed rounds recovery check (waiting for game to fully load and settle)...")

        max_wait = 20.0
        check_interval = 2.0
        elapsed = 0.0
        dom_mults = []
        last_frame_revalidate = 0.0

        try:
            while elapsed < max_wait:
                if not self._running:
                    self._recovery_in_progress = False
                    return

                if not self.game_frame:
                    logger.info("⏳ Missed rounds recovery waiting: Game frame not yet resolved...")
                    await asyncio.sleep(check_interval)
                    elapsed += check_interval
                    continue

                if self.game_frame.is_detached():
                    logger.info("⏳ Missed rounds recovery waiting: Game frame is currently detached...")
                    await asyncio.sleep(check_interval)
                    elapsed += check_interval
                    continue

                if self._reloading:
                    logger.info("⏳ Missed rounds recovery waiting: Scraper is currently reloading...")
                    await asyncio.sleep(check_interval)
                    elapsed += check_interval
                    continue

                if not self.ws_connected:
                    logger.info("⏳ Missed rounds recovery waiting: WebSocket handshake not yet completed...")
                    await asyncio.sleep(check_interval)
                    elapsed += check_interval
                    continue

                JS_GET_PAYOUTS_LIST = r"""() => {
                    const container = document.querySelector(
                        '.payouts-block, app-payouts-block, .payouts-wrapper, .bubble-multiplier-wrapper, ' +
                        'app-bubble-multiplier, .payouts, div.payouts, app-stats-widget, .stats-widget, ' +
                        '.payouts-slider, .payout-list, .result-history, [class*="payout"], [class*="bubble-multiplier"]'
                    ) || document.body;
                    if (!container) return { status: 'no_container' };
                    
                    const elList = container.querySelectorAll(
                        '.payout, app-bubble-multiplier, [class*="payout-item"], [class*="bubble-multiplier"] div, ' +
                        '.bubble-multiplier-wrapper div, .payouts div.payout, .bubble-multiplier'
                    );
                    if (elList.length === 0) return { status: 'empty_container' };
                    
                    const values = [];
                    for (const el of elList) {
                        const txt = el.innerText.replace('x', '').trim();
                        const val = parseFloat(txt);
                        if (!isNaN(val) && val >= 1.0) {
                            values.push(val);
                        }
                    }
                    return { status: 'success', values: values };
                }"""

                res = await safe_frame_eval(self.game_frame, JS_GET_PAYOUTS_DEDUP, default={"status": "eval_failed"})

                if isinstance(res, dict):
                    status = res.get("status")
                    if status == "success":
                        dom_mults = res.get("values", [])
                        if dom_mults:
                            logger.info(f"✅ Missed rounds recovery: Payouts container is visible and has {len(dom_mults)} historical multipliers!")
                            break
                        else:
                            logger.info("⏳ Missed rounds recovery waiting: payouts block found but no multiplier values extracted...")
                    elif status == "no_container":
                        logger.info("⏳ Missed rounds recovery waiting: .payouts-block container not found in DOM...")
                    elif status == "empty_container":
                        logger.info("⏳ Missed rounds recovery waiting: .payouts-block is present but contains 0 .payout elements...")
                    else:
                        logger.info(f"⏳ Missed rounds recovery waiting: DOM query returned status '{status}'...")
                else:
                    logger.info("⏳ Missed rounds recovery waiting: DOM query failed or returned invalid type...")

                # Revalidate the frame reference every ~6 seconds.
                if elapsed - last_frame_revalidate >= 6.0:
                    last_frame_revalidate = elapsed
                    logger.debug("🔬 Recovery: revalidating game frame reference...")
                    try:
                        await self._find_game_frame()
                    except Exception as _e:
                        logger.debug(f"Recovery frame revalidation note: {_e}")

                await asyncio.sleep(check_interval)
                elapsed += check_interval

            if not dom_mults:
                logger.warning(f"⚠️ Missed rounds recovery aborted: Timed out waiting {max_wait}s for .payouts-block to be populated.")
                return

            # 1. Bounded O(1) tail read of JSONL (avoids loading 100MB+ files into RAM!)
            last_rounds = tail_read_jsonl(JSONL_PATH, max_bytes=512 * 1024, limit=25)
            logger.info(f"📊 DOM historical multipliers (last {len(dom_mults)}): {dom_mults[:10]}...")

            missed_mults = []
            match_index = -1
            now_utc = datetime.now(timezone.utc)

            if last_rounds:
                recorded_mults = [float(r["crash_multiplier"]) for r in last_rounds if "crash_multiplier" in r]
                logger.info(f"⚓ Last recorded multipliers: {recorded_mults[-5:]}")

                gap = find_payout_gap(dom_mults, recorded_mults, tol=0.01, max_anchor=6)
                if gap is not None and gap.get("kind") == "interior_gap":
                    await self._apply_reconciled_gap(gap, last_rounds, dom_mults)
                    return
                if gap is not None and gap.get("kind") == "tail_behind":
                    match_index = int(gap["dom_idx"])
                    missed_mults = list(gap["missing"])
                    logger.info(f"✅ Anchored sequence match found at DOM index {match_index} with anchor length {gap['anchor_len']}!")
                else:
                    # Check if tail already matched cleanly (gap is None)
                    tail_matched = (
                        len(recorded_mults) >= 1
                        and len(dom_mults) >= 1
                        and abs(dom_mults[0] - recorded_mults[-1]) <= 0.01
                    )
                    if tail_matched:
                        logger.info("✨ Recovery check complete: No missed rounds found.")
                        _JOURNAL.counters.last_integrity_ok_utc = _ri_to_utc_iso(now_utc) or ""
                        return

                    last_rec = last_rounds[-1]
                    last_end_utc = normalize_utc_dt(last_rec.get("round_end_time") or last_rec.get("timestamp"), default_tz=_NAIROBI_TZ)
                    if last_end_utc is not None:
                        gap_sec = (now_utc - last_end_utc).total_seconds()
                        logger.warning(f"⚠️ Gap is {gap_sec:.0f}s. No sequence match found in payouts container.")
                        if gap_sec > 1800:
                            missed_mults = list(reversed(dom_mults))
                            logger.info(f"🚨 Large gap detected (>30 min). Salvaging all {len(missed_mults)} rounds from payouts block.")
                        else:
                            logger.warning("⚠️ Small gap but no sequence match. Skipping salvage to avoid duplicate contamination.")
                            return
                    else:
                        return
            else:
                missed_mults = list(reversed(dom_mults))
                logger.info(f"🆕 Fresh launch. Seeding database with {len(missed_mults)} historical rounds from payouts block.")

            if not missed_mults:
                logger.info("✨ Recovery check complete: No missed rounds found.")
                return

            logger.info(f"🛠️ Recovering {len(missed_mults)} missed rounds chronologically: {missed_mults}")

            start_rnum = (int(last_rounds[-1].get("round_number", 0)) + 1) if last_rounds else 1
            last_end_utc = (
                normalize_utc_dt(last_rounds[-1].get("round_end_time") or last_rounds[-1].get("timestamp"), default_tz=_NAIROBI_TZ)
                if last_rounds
                else None
            )

            base_grace = 12.5
            raw_durations = [base_grace + (8.0 * math.log(m) if m > 1.0 else 0.0) for m in missed_mults]
            total_raw = sum(raw_durations)

            if last_end_utc is not None and 0 < (now_utc - last_end_utc).total_seconds() < 3600:
                total_gap = (now_utc - last_end_utc).total_seconds()
                scale = max(0.4, min(3.0, total_gap / total_raw)) if total_raw > 0 else 1.0
                estimated_durations = [d * scale for d in raw_durations]
                estimated_end_times = []
                cursor = last_end_utc
                for dur in estimated_durations:
                    cursor = cursor + timedelta(seconds=dur)
                    estimated_end_times.append(cursor)
            else:
                estimated_durations = raw_durations
                reversed_times = []
                cursor = now_utc
                for dur in reversed(raw_durations):
                    reversed_times.append(cursor)
                    cursor = cursor - timedelta(seconds=dur)
                estimated_end_times = list(reversed(reversed_times))

            async with self._save_lock:
                for i, mult in enumerate(missed_mults):
                    rnum = start_rnum + i
                    end_utc = estimated_end_times[i]
                    dur = estimated_durations[i]
                    start_utc = end_utc - timedelta(seconds=dur)
                    ts_str = end_utc.astimezone(_NAIROBI_TZ).strftime("%Y%m%d_%H%M%S")
                    ev_id = compute_round_event_id(rnum, start_utc, end_utc, mult)
                    record = {
                        "round_number":            rnum,
                        "timestamp":               ts_str,
                        "round_start_time":        _ri_to_utc_iso(start_utc),
                        "round_end_time":          _ri_to_utc_iso(end_utc),
                        "round_duration_seconds":  round(dur, 2),
                        "crash_multiplier":        float(mult),
                        "crash_detected_source":   "recovery_salvage",
                        "integrity_status":        "RECONCILED",
                        "reconciled_gap":          True,
                        "round_event_id":          ev_id,
                        "player_count_peak":       "",
                        "player_count_at_crash":   "",
                        "player_count_final":      "",
                        "total_win_peak_kes":      "",
                        "total_win_at_crash_kes":  "",
                        "total_bets_placed":       "",
                        "bets_lost":               "",
                        "bets_won":                "",
                        "bets_count_raw_last":     "",
                        "bets_list_sample":        [],
                        "bets_sample_size":        0,
                    }
                    save_round(record)
                    _JOURNAL.write_audit("RECOVERY_SALVAGE", {
                        "round_number": rnum,
                        "crash_multiplier": float(mult),
                        "round_end_time": record["round_end_time"],
                    })

                self.round_number = max(self.round_number, start_rnum + len(missed_mults) - 1)
                _JOURNAL.counters.reconciled_tail += len(missed_mults)
                logger.info(f"🔥 Missed rounds recovery complete. Adjusted scraper round number to #{self.round_number}.")
        except Exception as e:
            logger.error(f"❌ Error during missed rounds recovery: {e}", exc_info=True)
        finally:
            self._recovery_in_progress = False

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
        """
        Layer 1 continuous read-only reconciler.
        Compares the deduplicated DOM payout strip against the JSONL tail every 4s.
        Requires 2 consecutive identical detections before backfilling so in-flight
        live writes never race into duplicate records.
        """
        await asyncio.sleep(8.0)
        while self._running:
            try:
                await asyncio.sleep(4.0)
                if self._reloading or self._recovery_in_progress:
                    continue
                if not self.game_frame or self.game_frame.is_detached():
                    continue
                res = await safe_frame_eval(self.game_frame, JS_GET_PAYOUTS_DEDUP, default=None, timeout=2.5)
                if not isinstance(res, dict) or res.get("status") != "success":
                    continue
                dom_mults = res.get("values") or []
                if len(dom_mults) < 5:
                    continue
                last_rounds = tail_read_jsonl(JSONL_PATH, max_bytes=256 * 1024, limit=25)
                rec_mults = [float(r["crash_multiplier"]) for r in last_rounds if "crash_multiplier" in r]
                if len(rec_mults) < 4:
                    continue

                gap = find_payout_gap(dom_mults, rec_mults, tol=0.01, max_anchor=6)
                if gap is None:
                    self._pending_reconcile_key = ""
                    self._pending_reconcile_hits = 0
                    _JOURNAL.counters.last_integrity_ok_utc = _ri_to_utc_iso(datetime.now(timezone.utc)) or ""
                    continue

                # Avoid racing a live crash dispatch currently saving
                if self._round_end_inflight:
                    continue
                if gap.get("kind") == "tail_behind" and self._last_dispatched_time:
                    if (datetime.now() - self._last_dispatched_time).total_seconds() < 4.5:
                        continue

                key = f"{gap.get('kind')}|{'-'.join(f'{float(m):.2f}' for m in gap.get('missing', []))}|{gap.get('left_mult', '')}|{gap.get('right_mult', '')}"
                if key == self._pending_reconcile_key:
                    self._pending_reconcile_hits += 1
                else:
                    self._pending_reconcile_key = key
                    self._pending_reconcile_hits = 1
                    continue

                if self._pending_reconcile_hits >= 2:
                    self._pending_reconcile_key = ""
                    self._pending_reconcile_hits = 0
                    await self._apply_reconciled_gap(gap, last_rounds, dom_mults)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(f"Sequence reconciler iteration note: {exc}")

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
                try:
                    await self.betting_manager.handle_round_end(
                        crash_mult,
                        rnum,
                        player_count=final_pc,
                        total_win=float(snap["total_win_peak_kes"] or 0.0),
                        round_event_id=round_event_id,
                        round_timestamp=record["round_end_time"],
                    )
                except Exception as be:
                    logger.error(f"❌ Error during betting manager execution: {be}", exc_info=True)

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

    async def _is_browser_responsive(self) -> bool:
        """Lightweight responsiveness check to avoid aggressive false-positive reloads."""
        if not self.page:
            return False
        try:
            val = await asyncio.wait_for(self.page.evaluate("1 + 1"), timeout=4.0)
            return val == 2
        except Exception:
            return False

    async def _monitor_live_bets_counter(self):
        """Passively polls the live bets header; captures fast rounds promptly to avoid VolDrop."""
        while self._running:
            if not self.round_active:
                await asyncio.sleep(0.5)
                continue
            # Sample quickly at the start of a round so even 1.00x-1.50x crashes retain bets volume.
            sleep_sec = 0.35 if self.live_bets_peak == 0 else 0.85
            await asyncio.sleep(sleep_sec)
            if not self.round_active:
                continue
            try:
                raw_text = await safe_frame_eval(self.game_frame, JS_GET_BETS_COUNTS, default="")
                if raw_text and "/" in raw_text:
                    self.last_raw_bets_string = raw_text
                    numerator = int(raw_text.split("/")[0].replace(",", "").strip())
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
                    self._reload_time = None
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

            if not self.round_active:
                # WebSocket dropped and stayed disconnected while no round is running
                if not self.ws_connected and time_since_crash > 30.0:
                    reasons.append(f"ws disconnected for {time_since_crash:.0f}s with no active round")
                # No crash received for longer than configured reload threshold (e.g. 90s)
                elif time_since_crash > no_crash_limit:
                    reasons.append(f"no crash received for {time_since_crash:.0f}s (threshold={no_crash_limit:.0f}s)")
                # WebSocket idle for longer than threshold
                elif self._last_ws_activity:
                    ws_idle = (now - self._last_ws_activity).total_seconds()
                    if ws_idle > no_crash_limit:
                        reasons.append(f"ws stream quiet for {ws_idle:.0f}s")
            else:
                # Round active: watchdog check for hung browser or infinite round flight
                stale_limit = float(CFG.get("round_stale_after", 45.0))
                active_start = self._round_start_time or self._last_crash_time
                if active_start:
                    round_duration = (now - active_start).total_seconds()
                    if round_duration > stale_limit:
                        reasons.append(f"round stuck active for {round_duration:.0f}s (exceeded limit {stale_limit:.0f}s)")
                elif time_since_crash > stale_limit:
                    reasons.append(f"round active with no crash for {time_since_crash:.0f}s")
                    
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

    async def _force_reload(self):
        if self._reloading:
            return
        now = datetime.now()
        if self._reload_time and (now - self._reload_time).total_seconds() < 55.0:
            logger.warning(f"⚠️ Reload suppressed by rate-limiter (last reload was only {(now - self._reload_time).total_seconds():.0f}s ago). Protecting session.")
            return
        self._reloading = True
        self._recently_reloaded = True
        self._reload_time = now
        logger.info("🔄 Re-initializing target environment layout...")
        try:
            if self.context is None:
                logger.warning("⚠️ Browser context is None during reload — restarting browser via _init_browser(fresh=False)...")
                await self._init_browser(fresh=False)
                return

            if self.page and not self.page.is_closed():
                try:
                    await asyncio.wait_for(
                        self.page.reload(wait_until="domcontentloaded"),
                        timeout=CFG["reload_cmd_timeout"],
                    )
                except Exception as e:
                    logger.warning(f"⚠️ Page reload threw error: {e}. Escalating to page recreation...")
                    await self._recreate_page()
                    if not await self._ensure_game_ready(timeout=45.0):
                        logger.warning("⚠️ _recreate_page did not restore stream – restarting browser.")
                        await self._close_browser_resources()
                        await self._init_browser(fresh=False)
                    return
            else:
                await self._recreate_page()

            if not await self._ensure_game_ready(timeout=30.0):
                logger.warning("⚠️ WebSocket did not reconnect after reload – recreating page...")
                try:
                    await self._recreate_page()
                except Exception as e:
                    logger.error(f"Recreating page failed: {e}")

                if not await self._ensure_game_ready(timeout=45.0):
                    logger.warning("⚠️ _recreate_page failed to restore stream – restarting browser.")
                    await self._close_browser_resources()
                    await self._init_browser(fresh=False)
                    return

            self._spawn_background(self._recover_missed_rounds())
            self._last_crash_time = datetime.now()
            self._last_ws_activity = datetime.now()
            self._last_poll_success = datetime.now()
            if self.round_active and not self._round_ended:
                self._record_lost_round(reason="reload_override")
                self.round_active = False
                self._round_ended = True
                self.ws_tracker["in_round"] = False
                self.ws_tracker["round_settled"] = True

        except Exception as e:
            logger.error(f"Reload system exception: {e}", exc_info=True)
        finally:
            self._reloading = False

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
            
            ws_idle = 0.0
            if self._last_ws_activity:
                ws_idle = (now - self._last_ws_activity).total_seconds()
            else:
                ws_idle = SILENCE_THRESHOLD + 1.0
                
            self_healing_failed = False
            if self._recently_reloaded and self._reload_time:
                time_since_reload = (now - self._reload_time).total_seconds()
                if time_since_reload > self._reload_grace_period:
                    if not self.ws_connected or ws_idle > 120.0:
                        self_healing_failed = True
                        
            is_silent = (ws_idle > SILENCE_THRESHOLD) or (not self.ws_connected and self._reload_time and (now - self._reload_time).total_seconds() > SILENCE_THRESHOLD)
            
            if is_silent or self_healing_failed:
                if not self._last_heartbeat_alert_time or (now - self._last_heartbeat_alert_time).total_seconds() > 600.0:
                    self._last_heartbeat_alert_time = now
                    
                    status_reason = "SELF-HEALING FAILED" if self_healing_failed else "CRITICAL SILENCE DETECTED"
                    alert_msg = (
                        f"🚨 *[SYSTEM HEARTBEAT ALERT]* 🚨\n\n"
                        f"⚠️ Status: *{status_reason}*\n"
                        f"• System Mode: `{self.system_mode}`\n"
                        f"• Stream Connected: *{'YES' if self.ws_connected else 'NO'}*\n"
                        f"• WebSocket Idle: *{ws_idle:.0f} seconds*\n"
                        f"• Last Reload: *{self._reload_time.strftime('%H:%M:%S') if self._reload_time else 'Never'}*\n\n"
                        f"🔴 *Auto self-healing has failed to restore the stream!*\n"
                        f"Please trigger a manual recovery reload using the `/reload` Telegram command."
                    )
                    logger.error(f"❌ Heartbeat alert: {status_reason}. WS idle for {ws_idle:.1f}s.")
                    if self.betting_manager:
                        asyncio.create_task(self.betting_manager.send_telegram_alert(alert_msg))

    async def _recreate_page(self):
        logger.warning("🧨 Executing complete browser window structural recreation...")
        self.game_frame = None
        self.ws_connected = False
        try:
            if self.context is None:
                raise RuntimeError("Browser context is unavailable; full browser re-initialization required")
            if self.page:
                try:
                    await asyncio.wait_for(self.page.close(), timeout=8.0)
                except Exception:
                    pass
            self.page = await self.context.new_page()
            await Stealth().apply_stealth_async(self.context)
            if not self._ws_context_bound:
                try:
                    self.context.on("websocket", self._on_bluebox_ws)
                    self._ws_context_bound = True
                except Exception:
                    pass
            self.page.on("websocket", self._on_bluebox_ws)
            self.page.on("framenavigated", self._on_frame_navigated)
            await self.page.goto(CFG["game_url"], wait_until="domcontentloaded", timeout=60000)
            if not await self._ensure_game_ready(timeout=45.0):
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

    async def _poll_dom_payouts_watchdog(self):
        """
        Active DOM Payout Watchdog.
        Checks fast (0.5s) when WebSocket is silent/disconnected, and gently (2.5s) even
        when WebSocket is healthy so a missed MutationObserver event never slips by.
        """
        last_sig = None
        last_observer_recheck = datetime.now()
        consecutive_errors = 0

        while self._running:
            try:
                now = datetime.now()
                ws_healthy = bool(self.ws_connected and self._last_ws_activity and (now - self._last_ws_activity).total_seconds() < 8.0)
                await asyncio.sleep(2.5 if ws_healthy else 0.5)

                if not self.game_frame or self.game_frame.is_detached():
                    await self._find_game_frame()
                    if not self.game_frame or self.game_frame.is_detached():
                        await asyncio.sleep(0.5)
                    continue

                res = await safe_frame_eval(self.game_frame, JS_GET_PAYOUTS_DEDUP, default=None, timeout=2.5)
                if isinstance(res, dict) and res.get("status") == "success":
                    vals = res.get("values") or []
                    sig = str(res.get("sig") or "")
                    if vals and sig and sig != last_sig:
                        is_initial = (last_sig is None)
                        last_sig = sig
                        if not is_initial:
                            val = float(vals[0])
                            now_check = datetime.now()
                            dom_sig_changed = (sig != self._last_dispatched_dom_sig)
                            if is_duplicate_crash_event(
                                crash_val=val,
                                now=now_check,
                                last_dispatched_mult=self._last_dispatched_mult,
                                last_dispatched_time=self._last_dispatched_time,
                                last_server_round_id=self._last_dispatched_server_round_id,
                                new_server_round_id=self._current_server_round_id,
                                dom_sig_changed=dom_sig_changed,
                                last_dom_sig=self._last_dispatched_dom_sig,
                                new_dom_sig=sig,
                            ):
                                continue
                            # Save previous crash time BEFORE updating _last_crash_time!
                            prev_crash_time = self._last_crash_time or datetime.min
                            time_since_prev_crash = (now_check - prev_crash_time).total_seconds()
                            self._last_poll_success = now_check
                            self._last_crash_time = now_check
                            if not self.round_active:
                                if time_since_prev_crash > 0.8 or not self.ws_connected or dom_sig_changed:
                                    logger.info(
                                        f"⚡ [DOM Watchdog] Detected fresh crash @ {val:.2f}x "
                                        f"(WS Connected: {self.ws_connected}, prev={time_since_prev_crash:.1f}s). Salvaging round..."
                                    )
                                    self._spawn_background(
                                        self._salvage_missed_round(val, dom_sig=sig, source="dom_poll_watchdog")
                                    )
                            else:
                                self._dispatch_round_end(val, source="dom_poll_watchdog", dom_sig=sig)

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
                    "DOM watchdog iteration failed (%s); retrying in %.1fs (consecutive=%d)",
                    e, retry_delay, consecutive_errors,
                )
                await asyncio.sleep(retry_delay)

    async def _monitor_player_count(self):
        while self._running:
            await asyncio.sleep(2.0)
            if not self.round_active:
                continue
            try:
                count = await safe_frame_eval(self.game_frame, JS_GET_PLAYER_COUNT, default=0)
                if count > 0 and self.round_active:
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
            if not self.round_active:
                continue
            try:
                val = await safe_frame_eval(self.game_frame, JS_GET_TOTAL_WIN, default=0.0)
                if self.round_active and val > self.total_win_peak:
                    self.total_win_peak = val
            except Exception:
                pass

    async def _keep_alive(self):
        while self._running:
            await asyncio.sleep(45)
            try:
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

            pwd = await self.page.query_selector('input[type="password"]')
            if pwd and await pwd.is_visible():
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

            current_url = self.page.url.lower()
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
                                await self.page.goto(CFG['game_url'], wait_until="domcontentloaded", timeout=30000)
                                await asyncio.sleep(2)
                            except Exception as nav_err:
                                logger.debug(f"Redirect navigation note: {nav_err}")

            if ("aviator" in current_url or "casino" in current_url) and (not self.game_frame or self.game_frame.is_detached()):
                play_selectors = [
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
                                self._last_play_click_time = now
                                logger.info(f"🎮 Found Aviator launch trigger '{sel}'. Auto-clicking to launch the game...")
                                await btn.click(timeout=2000)
                                await asyncio.sleep(2)
                                break
                        except Exception:
                            pass
        except Exception as e:
            logger.debug(f"_ensure_game_launched note: {e}")

    async def _ensure_game_ready(self, timeout: float = 60.0) -> bool:
        start = asyncio.get_running_loop().time()
        frame_ok = False
        ws_ok = False
        config_retry_detected = False

        while (asyncio.get_running_loop().time() - start) < timeout:
            if await self._is_login_in_progress():
                start = asyncio.get_running_loop().time()
                now = start
                if (now - getattr(self, "_last_login_prompt_time", 0.0)) > 10.0:
                    self._last_login_prompt_time = now
                    logger.info("🔐 [MANUAL LOGIN DETECTED] Active login form/page detected. Timer paused — take your time typing your username & password.")
                await asyncio.sleep(2)
                continue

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
                            await self.page.goto(CFG['game_url'], wait_until="domcontentloaded", timeout=45000)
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
        self._dom_callback_page = None
        self._ws_context_bound = False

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

    async def _attempt_form_login(self) -> Optional[bool]:
        """Tri-state login result: True=submitted, False=failed, None=no login form / skipped."""
        username = os.getenv("SP_USERNAME") or os.getenv("AVIATOR_SITE_USER")
        password = os.getenv("SP_PASSWORD") or os.getenv("AVIATOR_SITE_PASS")
        if not username or not password:
            logger.info("ℹ️ No SP_USERNAME/SP_PASSWORD (or AVIATOR_SITE_USER/PASS) env vars set. Skipping automated form login.")
            return None

        logger.info("🔐 Attempting automated form login with credentials...")
        try:
            await asyncio.sleep(2.5)

            login_trigger_selectors = [
                "button:has-text('Login')", "button:has-text('LOG IN')", 
                "a:has-text('Login')", "a:has-text('LOG IN')",
                ".login-btn", ".btn-login", "#login-button", "[data-testid='login-button']"
            ]
            for selector in login_trigger_selectors:
                try:
                    el = await self.page.query_selector(selector)
                    if el and await el.is_visible():
                        text = await el.inner_text()
                        if text and any(x in text.upper() for x in ["SUBMIT", "ENTER"]):
                            continue
                        logger.info(f"Clicking login trigger to open credentials panel: {selector}")
                        await el.click()
                        await asyncio.sleep(1.5)
                        break
                except Exception:
                    pass

            user_selectors = [
                'input[name="username"]', 'input[name="phone"]', 'input[placeholder*="Mobile"]', 
                'input[placeholder*="Phone"]', 'input[type="tel"]', 'input[type="text"]#username', 
                '#username', '.login-username-input', 'input[id*="login"]', 'input[id*="username"]'
            ]
            user_input = None
            for selector in user_selectors:
                try:
                    el = await self.page.query_selector(selector)
                    if el and await el.is_visible():
                        user_input = el
                        logger.info(f"Found username input field via: {selector}")
                        break
                except Exception:
                    pass

            if not user_input:
                try:
                    inputs = await self.page.query_selector_all('input[type="text"], input[type="tel"]')
                    for inp in inputs:
                        if await inp.is_visible():
                            user_input = inp
                            logger.info("Fallback: Selected first visible text/tel input for username.")
                            break
                except Exception:
                    pass

            pass_selectors = [
                'input[name="password"]', 'input[type="password"]', 'input[placeholder*="Password"]',
                'input[placeholder*="password"]', '#password', '.login-password-input', 'input[id*="password"]'
            ]
            pass_input = None
            for selector in pass_selectors:
                try:
                    el = await self.page.query_selector(selector)
                    if el and await el.is_visible():
                        pass_input = el
                        logger.info(f"Found password input field via: {selector}")
                        break
                except Exception:
                    pass

            if not pass_input:
                try:
                    inputs = await self.page.query_selector_all('input[type="password"]')
                    for inp in inputs:
                        if await inp.is_visible():
                            pass_input = inp
                            logger.info("Fallback: Selected first visible password input.")
                            break
                except Exception:
                    pass

            if not user_input or not pass_input:
                logger.info("ℹ️ Could not find visible username/password inputs. Returning None (unverified session state).")
                return None

            await user_input.fill("")
            await user_input.type(username, delay=60)
            await asyncio.sleep(0.4)
            
            await pass_input.fill("")
            await pass_input.type(password, delay=60)
            await asyncio.sleep(0.4)

            submit_selectors = [
                'button[type="submit"]', 'input[type="submit"]', 'button.login-btn', '.btn-login',
                'button:has-text("Login")', 'button:has-text("LOG IN")', 'button:has-text("Submit")',
                '#login-submit-button', '[data-testid="login-submit"]'
            ]
            submit_btn = None
            for selector in submit_selectors:
                try:
                    el = await self.page.query_selector(selector)
                    if el and await el.is_visible():
                        submit_btn = el
                        logger.info(f"Found submit login button via: {selector}")
                        break
                except Exception:
                    pass

            if not submit_btn:
                try:
                    buttons = await self.page.query_selector_all('button')
                    for btn in buttons:
                        text = await btn.inner_text()
                        if text and any(x in text.upper() for x in ["LOG IN", "LOGIN", "SUBMIT", "ENTER"]):
                            if await btn.is_visible():
                                submit_btn = btn
                                logger.info(f"Fallback: Selected button containing text '{text}' for login submit.")
                                break
                except Exception:
                    pass

            if submit_btn:
                await submit_btn.click()
                logger.info("🚀 Login details submitted. Waiting 6 seconds for routing and authentication checks...")
                await asyncio.sleep(6)
                return True
            else:
                logger.error("❌ Login fields were filled but failed to identify the login submit button.")
                return False

        except Exception as e:
            logger.error(f"❌ Automated form login execution failed: {e}")
            return False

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
            shutil.rmtree(profile_dir, ignore_errors=True)
            os.environ["RESET_BROWSER_PROFILE"] = "false"
            if "browser" in CFG and isinstance(CFG["browser"], dict):
                CFG["browser"]["reset_browser_profile"] = False
        else:
            logger.info(f"📁 [Profile Safeguard] Preserving persistent browser session profile in ./{profile_dir}/ (cookies and storage intact)")
        os.makedirs(profile_dir, exist_ok=True)

        if async_playwright is None:
            logger.error("❌ Playwright is not installed in the active Python environment.")
            logger.error("👉 Please run in your terminal / virtual environment:")
            logger.error("   pip install playwright playwright-stealth")
            logger.error("   playwright install chromium")
            return False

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
        
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--window-size=1920,1080",
            "--start-maximized",
        ]
        if os.getenv("SCRAPER_ALLOW_NO_SANDBOX", "").lower() == "true":
            launch_args.extend(["--no-sandbox", "--disable-setuid-sandbox"])
        try:
            self.context = await self.playwright.chromium.launch_persistent_context(
                user_data_dir=profile_dir,
                headless=is_headless,
                viewport={"width": 1920, "height": 1080},
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
                locale="en-US",
                timezone_id="Africa/Nairobi",
                args=launch_args,
                ignore_https_errors=False,
            )
        except Exception as e:
            logger.error(f"❌ launch_persistent_context failed: {e}")
            await self._close_browser_resources()
            return False

        stealth_config = Stealth()
        await stealth_config.apply_stealth_async(self.context)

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

        self.page = await self.context.new_page()
        if not self._ws_context_bound:
            try:
                self.context.on("websocket", self._on_bluebox_ws)
                self._ws_context_bound = True
            except Exception:
                pass
        self.page.on("websocket",       self._on_bluebox_ws)
        self.page.on("framenavigated",  self._on_frame_navigated)

        logger.info(f"⏳ Navigating to {CFG['game_url']} …")
        try:
            await self.page.goto(CFG['game_url'], wait_until="domcontentloaded", timeout=60000)
            logger.info("✅ Base Page loaded successfully")
        except Exception as e:
            logger.error(f"❌ Page loading failed: {e}")
            await self._close_browser_resources()
            return False

        has_credentials = bool(
            (os.getenv("SP_USERNAME") or os.getenv("AVIATOR_SITE_USER"))
            and (os.getenv("SP_PASSWORD") or os.getenv("AVIATOR_SITE_PASS"))
        )
        if not cookies_env and has_credentials:
            login_state = await self._attempt_form_login()
            if login_state is False:
                logger.warning("⚠️ Automated form login did not complete; waiting for manual login or authenticated session.")

        if not cookies_env and not has_credentials:
            try:
                login_btn = await self.page.query_selector("button:has-text('Login'), button:has-text('LOG IN'), a:has-text('Login'), a:has-text('LOG IN'), .btn-login, .login-btn")
                if login_btn and await login_btn.is_visible():
                    logger.info("🔐 Detected SportPesa Login button. Clicking to open the login form for you...")
                    await login_btn.click()
            except Exception:
                pass

            if not is_headless and fresh:
                logger.info("🔐 [LOCAL RUN] If session is not authenticated, please log in in the opened browser. Waiting for Aviator game frame...")
            elif is_headless:
                logger.warning("⚠️ Running in headless mode without credentials/cookies. Make sure persistent profile is pre-authenticated!")

        init_timeout = 300.0 if not is_headless else 60.0
        ready = await self._ensure_game_ready(timeout=init_timeout)
        if not ready:
            logger.error("❌ Game ready checks failed (iframe/MutationObserver was not resolved within timeout)")
            await self._close_browser_resources()
            return False

        return True

    async def _cleanup(self):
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
        if self.system_mode in ("STOPPED", "SLEEP"):
            return
        try:
            result = await claimer.maybe_claim(self.page, busy=busy)
            if result and result.action not in ("poll_cooldown", "no_offer", "disabled", "busy", "claim_cooldown", "fail_cooldown", "locked"):
                logger.info(f"[Rain] result action={result.action} detail={result.detail}")
        except Exception as e:
            logger.debug(f"[Rain] maybe_claim error: {e}")

    async def run(self):
        self._running = True
        fresh_start = True
        init_retry_delay = 5.0
        while self._running:
            try:
                is_first_attempt = fresh_start
                fresh_start = False
                if not await self._init_browser(fresh=is_first_attempt):
                    logger.warning("Browser/game initialization did not complete; retrying in %.0fs.", init_retry_delay)
                    await asyncio.sleep(init_retry_delay)
                    init_retry_delay = min(60.0, init_retry_delay * 2.0)
                    continue
                
                init_retry_delay = 5.0
                self._spawn_background(self._recover_missed_rounds())
                
                self._health_task    = asyncio.create_task(self._health_monitor())
                self._dom_watchdog_task = asyncio.create_task(self._poll_dom_payouts_watchdog())
                self._reconciler_task = asyncio.create_task(self._continuous_sequence_reconciler())
                self._keep_alive_task = asyncio.create_task(self._keep_alive())
                self._live_bets_task = asyncio.create_task(self._monitor_live_bets_counter())
                self._heartbeat_task  = asyncio.create_task(self._heartbeat_monitor())
                
                self._player_task    = asyncio.create_task(self._monitor_player_count())
                self._total_win_task = asyncio.create_task(self._monitor_total_win())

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
                break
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
                init_retry_delay = min(60.0, init_retry_delay * 2.0)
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
