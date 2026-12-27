#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
F-35 TACTICAL COCKPIT TELEGRAM BROADCASTER (PRODUCTION-GRADE)
=============================================================
Independent live signal broadcasting daemon for the 3rd Telegram channel.
Architectural Boundary:
- Runs as an isolated read-only subscriber to signal_state.json and config_enhanced.yaml.
- Broadcasts formatted live signals, tactical manual-bet orders, cashouts, and dashboard link.
- Has ZERO interference with scraper loop, betting execution, SQLite DB, or Governor.

Hardening & Fixes:
- Non-blocking 429 rate limit backoff: never blocks the main daemon loop with sleep()
- Bounded retry queue (deque maxlen=200, max 3 attempts) for sustained 429 / network resilience
- Config validation with loud terminal diagnostics and early alerts
- Channel ID sanitizer rejecting dummy/placeholder/0 values
- Full consumption of multi-channel audience tiers (VIP live + Free delayed)
- Dynamic DelayedQueue scheduling for public tiers
- Token bucket rate limiter tuned to 25 msgs/sec
- Case-insensitive event filtering
- Dynamic next_stake extraction in loss recovery messages
- Staleness checking (skips broadcasting if signal is older than 15 seconds)
- Dual-panel combined signal formatting (Panel 1 AGM & Panel 2 Compounding)
- Graceful shutdown signal handling with clean HTTP health server shutdown
- Cross-platform Windows UTF-8 and SSL truststore compatibility
"""

import os
import sys
import json
import time
import signal
import threading
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timezone
from collections import deque
from typing import Dict, Any, Optional, List, Tuple
from http.server import BaseHTTPRequestHandler, HTTPServer


def _redact_token(msg: Any, token: str = "") -> str:
    txt = str(msg or "")
    if token:
        txt = txt.replace(token, "<REDACTED>")
    return txt


def _parse_signal_age_seconds(ts: Any, now_utc: Optional[datetime] = None) -> Optional[float]:
    """Parse ISO timestamp safely across naive and timezone-aware formats."""
    if not ts:
        return None
    raw = str(ts).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    ref = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    return max(0.0, (ref - dt).total_seconds())

# Cross-platform Windows UTF-8 console fix
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Optional SSL truststore injection
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

try:
    import yaml
except ImportError:
    yaml = None

CONFIG_PATH = "config_enhanced.yaml"
SIGNAL_FILE = "signal_state.json"
STATE_FILE = "betting_status.json"
SIGNAL_STALE_MAX_AGE = 15.0

_health_server: Optional[HTTPServer] = None

def _sanitize_bot_token(raw: Any) -> str:
    if not raw:
        return ""
    tok = str(raw).strip().strip('"').strip("'").replace("\\", "").strip()
    if not tok or tok.lower() in ("dummy", "placeholder", "none", "null", "false", "your_bot_token"):
        return ""
    if ":" not in tok:
        return ""
    bot_id, secret = tok.split(":", 1)
    if not bot_id.isdigit() or len(secret.strip()) < 10:
        return ""
    return tok


def is_valid_channel_id(cid: Any) -> bool:
    """Sanitizes channel ID to ensure it's not a dummy, placeholder, zero, escaped quotes, or empty."""
    if not cid:
        return False
    val = str(cid).strip().strip('"').strip("'").replace("\\", "").strip().lower()
    return val not in ("dummy", "placeholder", "none", "0", "null", "false", "")

def load_config() -> Dict[str, Any]:
    if os.path.exists(CONFIG_PATH):
        try:
            if yaml is not None:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    return yaml.safe_load(f) or {}
            else:
                cfg = {}
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    in_f35 = False
                    f35_dict = {}
                    for line in f:
                        if line.startswith("f35_cockpit_broadcast:"):
                            in_f35 = True
                            continue
                        elif in_f35 and line and not line.startswith(" ") and not line.startswith("\t"):
                            break
                        elif in_f35 and ":" in line:
                            k, v = line.strip().split(":", 1)
                            v = v.split("#")[0].strip().strip('"').strip("'")
                            if v.lower() == "true": v = True
                            elif v.lower() == "false": v = False
                            f35_dict[k.strip()] = v
                    if f35_dict:
                        cfg["f35_cockpit_broadcast"] = f35_dict
                return cfg
        except Exception as e:
            print(f"[Broadcaster] Config read error: {e}")
    return {}

class RateLimiter:
    """Token bucket rate limiter tuned to Telegram limits (~25 msgs/sec max burst)."""
    def __init__(self, rate: int = 25, per_seconds: float = 1.0):
        self.rate = rate
        self.window = per_seconds
        self.tokens = float(rate)
        self.last_refill = time.monotonic()
        self.lock = threading.Lock()

    def acquire(self) -> bool:
        with self.lock:
            now = time.monotonic()
            elapsed = now - self.last_refill
            refill = (elapsed / self.window) * self.rate
            self.tokens = min(float(self.rate), self.tokens + refill)
            self.last_refill = now
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False

class DelayedQueue:
    """Queue for delayed public broadcast tier."""
    def __init__(self):
        self.items = deque()
        self.lock = threading.Lock()

    def enqueue(self, deliver_at: float, token: str, channel_id: str, text: str):
        with self.lock:
            self.items.append((deliver_at, token, channel_id, text))
            self.items = deque(sorted(self.items, key=lambda x: x[0]))

    def drain_ready(self) -> List[tuple]:
        now = time.time()
        ready = []
        with self.lock:
            while self.items and self.items[0][0] <= now:
                ready.append(self.items.popleft())
        return ready

def send_telegram_msg(token: str, chat_id: str, text: str) -> Tuple[bool, Optional[int]]:
    """
    Sends message to Telegram.
    Returns: (success: bool, retry_after: Optional[int])
    Does NOT block with sleep on HTTP 429, allowing non-blocking backoff handling.
    """
    if not token or not is_valid_channel_id(chat_id) or token.lower() in ("dummy", "placeholder", "none", ""):
        return False, None
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": str(chat_id),
        "text": text,
        "parse_mode": "Markdown",
        "disable_web_page_preview": False
    }
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=8) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            return bool(res.get("ok")), None
    except urllib.error.HTTPError as he:
        if he.code == 429:
            try:
                body = json.loads(he.read().decode("utf-8"))
                retry_after = int(body.get("parameters", {}).get("retry_after", 5))
                return False, retry_after
            except Exception:
                return False, 5
        if he.code == 400:
            try:
                err_body = he.read().decode("utf-8", errors="ignore").lower()
            except Exception:
                err_body = ""
            if "parse entities" in err_body or "markdown" in err_body:
                try:
                    plain_payload = {
                        "chat_id": str(chat_id),
                        "text": text.replace("*", "").replace("`", "").replace("_", ""),
                        "disable_web_page_preview": False
                    }
                    data = json.dumps(plain_payload).encode("utf-8")
                    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
                    with urllib.request.urlopen(req, timeout=8) as resp:
                        res = json.loads(resp.read().decode("utf-8"))
                        return bool(res.get("ok")), None
                except Exception:
                    return False, None
        return False, None
    except Exception:
        return False, None

class F35CockpitBroadcaster:
    """
    Subscribes to signal_state.json in read-only mode and broadcasts
    actionable orders to the 3rd Telegram channel.
    """
    def __init__(self):
        self.config = load_config()
        self.last_signal_timestamp = None
        self.last_action = None
        self.last_round_number = None
        self.started_at = time.time()
        self.total_broadcasts = 0
        self.failed_broadcasts = 0
        self.last_delivery_ts: Optional[float] = None
        self.last_error: Optional[str] = None
        self._sent_keys: Dict[str, float] = {}
        self.rate_limiter = RateLimiter(rate=25, per_seconds=1.0)
        self.delayed_queue = DelayedQueue()
        self.retry_queue: deque = deque(maxlen=200)
        self.backoff_until = 0.0
        self.running = True
        self.validation_errors = self.validate_config()

    def get_broadcast_config(self) -> Dict[str, Any]:
        if not hasattr(self, "config") or not self.config:
            self.config = load_config()
        b_cfg = self.config.get("f35_cockpit_broadcast", {})
        return b_cfg if isinstance(b_cfg, dict) else {}

    def validate_config(self) -> List[str]:
        """Validates configuration on startup and prints warnings if credentials are missing."""
        errors = []
        b_cfg = self.get_broadcast_config()
        if not b_cfg:
            errors.append("Missing 'f35_cockpit_broadcast' section in config_enhanced.yaml")
            return errors

        if b_cfg.get("enabled", True):
            token, channels = self.resolve_active_channels()
            if not token:
                errors.append("⚠️ No valid bot_token found (f35_cockpit_broadcast.bot_token or F35_BROADCAST_BOT_TOKEN is empty/dummy)")
            if not channels:
                errors.append("⚠️ No valid channels configured (channel_id is empty or dummy in f35_cockpit_broadcast and channels list)")
        return errors

    def resolve_token(self) -> str:
        b_cfg = self.get_broadcast_config()
        token = (
            _sanitize_bot_token(os.environ.get("F35_BROADCAST_BOT_TOKEN"))
            or _sanitize_bot_token(b_cfg.get("bot_token"))
        )
        if not token:
            sec_cfg = self.config.get("secondary_telegram", {})
            token = (
                _sanitize_bot_token(os.environ.get("SECONDARY_TELEGRAM_BOT_TOKEN"))
                or _sanitize_bot_token(sec_cfg.get("bot_token"))
            )
        if not token:
            token = (
                _sanitize_bot_token(os.environ.get("TELEGRAM_BOT_TOKEN"))
                or _sanitize_bot_token(self.config.get("telegram", {}).get("bot_token"))
            )
        return token

    def resolve_active_channels(self) -> tuple:
        """
        Resolves the bot token and list of destination channels from config.
        Sanitizes channels to reject dummy/placeholder entries.
        """
        b_cfg = self.get_broadcast_config()
        token = self.resolve_token()

        channels_list = []
        configured_channels = b_cfg.get("channels")

        if isinstance(configured_channels, list) and configured_channels:
            for ch in configured_channels:
                cid = str(ch.get("channel_id") or "").strip()
                if is_valid_channel_id(cid):
                    channels_list.append({
                        "name": ch.get("name", "unnamed"),
                        "channel_id": cid,
                        "bot_token": ch.get("bot_token") or token,
                        "delay_seconds": int(ch.get("delay_seconds", 0)),
                        "events": ch.get("events", ["BET", "WIN", "LOSS"]),
                        "min_stake": float(ch.get("min_stake_to_broadcast", 0.0)),
                        "include_url": bool(ch.get("include_dashboard_url", True))
                    })

        # Fallback to top-level channel_id if channels array is empty or unpopulated
        if not channels_list:
            top_cid = str(b_cfg.get("channel_id") or os.environ.get("F35_BROADCAST_CHANNEL_ID") or "").strip()
            if is_valid_channel_id(top_cid):
                channels_list.append({
                    "name": "default",
                    "channel_id": top_cid,
                    "bot_token": token,
                    "delay_seconds": 0,
                    "events": ["BET", "WIN", "LOSS"],
                    "min_stake": 0.0,
                    "include_url": bool(b_cfg.get("include_dashboard_url", True))
                })

        return token, channels_list

    def format_dual_panel_bet_message(self, sig: Dict[str, Any], channel_link: str, dashboard_url: str, include_url: bool = True) -> str:
        p1 = sig.get("panel1") or {}
        p2 = sig.get("panel2") or {}
        r_num = sig.get("round_number", p1.get("round_number", 0))
        
        p1_stk = float(p1.get("stake", 1.0))
        p1_tgt = float(p1.get("target", 2.0))
        p1_step = int(p1.get("step", 0))
        p1_act = p1.get("action", "STANDBY")

        p2_stk = float(p2.get("stake", 1.0))
        p2_tgt = float(p2.get("target", 2.0))
        p2_act = p2.get("action", "STANDBY")

        p1_desc = f"*BET NOW* (`KES {p1_stk:.2f}` @ `{p1_tgt:.2f}x` | Step {p1_step}/6)" if p1_act == "BET" else "`STANDBY (Scanning)`"
        p2_desc = f"*BET NOW* (`KES {p2_stk:.2f}` @ `{p2_tgt:.2f}x`)" if p2_act == "BET" else "`STANDBY (Waiting)`"

        hud_stream = f"🖥️ *Live Cockpit Stream:* [Open F-35 HUD Dashboard]({dashboard_url})\n" if include_url else ""

        return (
            f"🎯 *[F-35 COCKPIT // TACTICAL BET DIRECTIVE]* 🎯\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• *Mission Round:* `#{r_num}`\n"
            f"• *Windscreen 1 (AGM):* {p1_desc}\n"
            f"• *Windscreen 2 (Sieve):* {p2_desc}\n"
            f"• *Execution Mode:* Manual Observer Copy\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"{hud_stream}"
            f"📡 *Broadcasting Channel:* [Join Live Feed]({channel_link})\n"
            f"🦅 _\"WE LOCK. WE STRIKE. IT NEVER ESCAPES.\"_"
        )

    def format_win_message(self, sig: Dict[str, Any], channel_link: str, dashboard_url: str, include_url: bool = True) -> str:
        panel = sig.get("panel", 1)
        profit = float(sig.get("profit", sig.get("stake", 1.0)))
        target = float(sig.get("target", 2.0))
        r_num = sig.get("round_number", 0)
        hud_stream = f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n🖥️ *Live Radar Stream:* [View F-35 HUD]({dashboard_url})" if include_url else ""
        return (
            f"💥 *[TARGET DESTROYED // CASHOUT SUCCESS]* 💥\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• *Status:* `MISSION ACCOMPLISHED`\n"
            f"• *Panel:* `Windscreen #{panel}`\n"
            f"• *Round:* `#{r_num}`\n"
            f"• *Cash-Out Point:* `{target:.2f}x`\n"
            f"• *Net Profit:* `+{profit:.2f} KES`\n"
            f"• *Next Step:* `Reset to Baseline (Step 0)`\n"
            f"{hud_stream}"
        )

    def format_loss_message(self, sig: Dict[str, Any], channel_link: str, dashboard_url: str, include_url: bool = True) -> str:
        panel = sig.get("panel", 1)
        next_step = int(sig.get("step", 0)) + 1
        # Extract precise planned next_stake or fall back to 2x calculation
        next_stake = float(sig.get("next_stake") or (float(sig.get("stake", 1.0)) * 2))
        r_num = sig.get("round_number", 0)
        hud_stream = f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n🖥️ *Cockpit Monitor:* [Open Live HUD]({dashboard_url})" if include_url else ""
        return (
            f"⚠️ *[TARGET ESCAPED // RE-ENGAGING]* ⚠️\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• *Status:* `TACTICAL RETREAT & RE-ARM`\n"
            f"• *Panel:* `Windscreen #{panel}`\n"
            f"• *Round:* `#{r_num}`\n"
            f"• *Advancing To:* `Martingale Step {next_step}/6`\n"
            f"• *Next Recommended Stake:* `KES {next_stake:.2f}`\n"
            f"• *Capital Safety:* `Bounded Risk Active`\n"
            f"{hud_stream}"
        )

    def _drain_retry_queue(self):
        """Processes bounded retry queue without blocking the loop."""
        now = time.time()
        if now < self.backoff_until:
            return

        retained = deque(maxlen=200)
        while self.retry_queue:
            item = self.retry_queue.popleft()
            deliver_at, attempts, ch_tok, ch_id, msg, action = item
            if now < deliver_at:
                retained.append(item)
                continue

            if not self.rate_limiter.acquire():
                retained.append(item)
                continue

            ok, retry_after = send_telegram_msg(ch_tok, ch_id, msg)
            if ok:
                self.total_broadcasts += 1
                self.last_delivery_ts = time.time()
                self.last_error = None
                print(f"📡 [F35 Retry Succeeded] Delivered queued signal ({action}) to channel {ch_id}")
            elif retry_after:
                self.backoff_until = now + retry_after
                self.last_error = f"HTTP 429 retry_after={retry_after}s"
                print(f"[Telegram 429 Backoff] Backing off sending for {retry_after}s")
                retained.append((now + retry_after + 1.0, attempts + 1, ch_tok, ch_id, msg, action))
                break
            else:
                if attempts + 1 <= 3:
                    retained.append((now + 3.0, attempts + 1, ch_tok, ch_id, msg, action))
                else:
                    self.failed_broadcasts += 1
                    self.last_error = f"retry_exhausted:{action}:{ch_id}"
                    print(f"⚠️ [F35 Retry Dropped] Signal ({action}) to {ch_id} exceeded max 3 retry attempts.")
        self.retry_queue = retained

    def poll_and_broadcast(self):
        b_cfg = self.get_broadcast_config()
        if not b_cfg.get("enabled", True):
            return

        default_token, active_channels = self.resolve_active_channels()
        channel_link = b_cfg.get("channel_link", "https://t.me/f35_cockpit_signals")
        dashboard_url = b_cfg.get("dashboard_web_url", "http://localhost:5000")

        # 1. Non-blocking drain of retry queue
        self._drain_retry_queue()

        now = time.time()
        if now < self.backoff_until:
            return

        # 2. Drain and deliver ready messages from the DelayedQueue (NEVER drop on rate-limit or failure!)
        ready_delayed = self.delayed_queue.drain_ready()
        for idx, (del_time, d_tok, d_chan, d_txt) in enumerate(ready_delayed):
            if not self.rate_limiter.acquire():
                # Re-enqueue unconsumed ready item + remaining items so nothing is silently dropped
                for rem_time, rem_tok, rem_chan, rem_txt in ready_delayed[idx:]:
                    self.delayed_queue.enqueue(max(rem_time, time.time() + 0.5), rem_tok, rem_chan, rem_txt)
                break
            ok, retry_after = send_telegram_msg(d_tok, d_chan, d_txt)
            if ok:
                self.total_broadcasts += 1
                self.last_delivery_ts = time.time()
                self.last_error = None
            elif retry_after:
                self.backoff_until = time.time() + retry_after
                self.last_error = f"HTTP 429 retry_after={retry_after}s"
                self.retry_queue.append((time.time() + retry_after + 1.0, 1, d_tok, d_chan, d_txt, "DELAYED"))
                for rem_time, rem_tok, rem_chan, rem_txt in ready_delayed[idx + 1:]:
                    self.delayed_queue.enqueue(max(rem_time, self.backoff_until + 0.5), rem_tok, rem_chan, rem_txt)
                break
            else:
                self.retry_queue.append((time.time() + 2.0, 1, d_tok, d_chan, d_txt, "DELAYED"))

        if not active_channels:
            return

        if not os.path.exists(SIGNAL_FILE):
            return

        try:
            with open(SIGNAL_FILE, "r", encoding="utf-8") as f:
                sig = json.load(f)
        except Exception:
            return

        ts = sig.get("timestamp")
        action = str(sig.get("action", "")).upper()
        r_num = sig.get("round_number")
        stake = float(sig.get("stake", 1.0))

        # Staleness check (UTC-safe across naive & timezone-aware timestamps; fail-closed on unparseable timestamp)
        if ts:
            try:
                age = _parse_signal_age_seconds(ts)
                if age is None or age > SIGNAL_STALE_MAX_AGE:
                    return
            except Exception as ts_err:
                self.last_error = f"invalid_signal_timestamp:{type(ts_err).__name__}"
                return

        if ts and (ts != self.last_signal_timestamp or action != self.last_action):
            self.last_signal_timestamp = ts
            self.last_action = action
            self.last_round_number = r_num

            # Broadcast across all active audience tiers
            for ch in active_channels:
                ch_token = ch.get("bot_token") or default_token
                ch_id = ch.get("channel_id")
                if not ch_token or not ch_id:
                    continue

                allowed_events = [str(e).upper() for e in ch.get("events", ["BET", "WIN", "LOSS"])]
                if action not in allowed_events:
                    continue

                min_stk = ch.get("min_stake", 0.0)
                if stake < min_stk:
                    continue

                inc_url = ch.get("include_url", True)
                delay_sec = ch.get("delay_seconds", 0)

                msg = None
                if action == "BET" and b_cfg.get("broadcast_live_bets", True):
                    msg = self.format_dual_panel_bet_message(sig, channel_link, dashboard_url, include_url=inc_url)
                elif action == "WIN" and b_cfg.get("broadcast_wins", True):
                    msg = self.format_win_message(sig, channel_link, dashboard_url, include_url=inc_url)
                elif action == "LOSS" and b_cfg.get("broadcast_losses", True):
                    msg = self.format_loss_message(sig, channel_link, dashboard_url, include_url=inc_url)

                if msg:
                    dedup_key = f"{ch_id}|{r_num}|{action}|{int(stake)}"
                    prev_sent = self._sent_keys.get(dedup_key)
                    if prev_sent is not None and (time.time() - prev_sent) < 300.0:
                        continue
                    if delay_sec > 0:
                        deliver_at = time.time() + delay_sec
                        self._sent_keys[dedup_key] = time.time()
                        self.delayed_queue.enqueue(deliver_at, ch_token, ch_id, msg)
                        print(f"⏳ [DelayedQueue] Enqueued signal ({action}) for channel {ch_id} (deliver in {delay_sec}s)")
                    else:
                        if self.rate_limiter.acquire():
                            ok, retry_after = send_telegram_msg(ch_token, ch_id, msg)
                            if ok:
                                self.total_broadcasts += 1
                                self.last_delivery_ts = time.time()
                                self.last_error = None
                                self._sent_keys[dedup_key] = self.last_delivery_ts
                                print(f"📡 [F35 Broadcast] Sent live signal ({action}) to channel {ch_id} ({ch.get('name')})")
                            elif retry_after:
                                self.backoff_until = time.time() + retry_after
                                self.last_error = f"HTTP 429 retry_after={retry_after}s"
                                print(f"[Telegram 429 Backoff] Backing off sending for {retry_after}s")
                                if action in ("BET", "WIN", "LOSS"):
                                    self.retry_queue.append((time.time() + retry_after + 1.0, 1, ch_token, ch_id, msg, action))
                                break
                            else:
                                if action in ("BET", "WIN", "LOSS"):
                                    self.retry_queue.append((time.time() + 2.0, 1, ch_token, ch_id, msg, action))
                        else:
                            self.retry_queue.append((time.time() + 0.5, 1, ch_token, ch_id, msg, action))
                    if len(self._sent_keys) > 500:
                        cutoff = time.time() - 600.0
                        self._sent_keys = {k: v for k, v in self._sent_keys.items() if v >= cutoff}

    def run_forever(self):
        print("=" * 68)
        print("  F-35 TACTICAL COCKPIT 3RD TELEGRAM BROADCASTER ONLINE")
        print("  Subscribing to signal_state.json with dual-panel awareness...")
        print("  Rate limit: 25 msgs/sec | Staleness window: <15 seconds")
        print("  Resilience: Non-blocking 429 backoff + Bounded Retry Queue (3x max)")
        if self.validation_errors:
            print("-" * 68)
            print("  ⚠️ STARTUP CONFIGURATION NOTICES:")
            for err in self.validation_errors:
                print(f"    • {err}")
            print("  Note: To send live Telegram alerts, specify a real bot_token")
            print("  and channel_id in config_enhanced.yaml under f35_cockpit_broadcast.")
            print("-" * 68)
        else:
            _, channels = self.resolve_active_channels()
            print(f"  Active Broadcast Channels: {len(channels)} configured and ready.")
        print("=" * 68)

        while self.running:
            try:
                self.poll_and_broadcast()
            except Exception as e:
                print(f"[Broadcaster] Loop error: {e}")
            time.sleep(0.35)

broadcaster = F35CockpitBroadcaster()

# Optional Health Server on Port 5001 for uptime monitoring
class BroadcasterHealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        uptime = round(time.time() - broadcaster.started_at, 1)
        b_cfg = broadcaster.get_broadcast_config()
        _, active_channels = broadcaster.resolve_active_channels()
        if not b_cfg.get("enabled", False):
            svc_status = "disabled"
        elif broadcaster.validation_errors or not active_channels:
            svc_status = "misconfigured"
        elif broadcaster.last_error or time.time() < broadcaster.backoff_until:
            svc_status = "degraded"
        elif broadcaster.last_delivery_ts is not None:
            svc_status = "operational"
        else:
            svc_status = "standby_unverified"
        resp = {
            "status": svc_status,
            "service": "f35_telegram_broadcaster",
            "ownership": "optional_standalone_fallback_not_auto_started",
            "uptime_seconds": uptime,
            "last_signal_timestamp": broadcaster.last_signal_timestamp,
            "last_delivery_ts": broadcaster.last_delivery_ts,
            "total_broadcasts": broadcaster.total_broadcasts,
            "failed_broadcasts": broadcaster.failed_broadcasts,
            "last_error": _redact_token(broadcaster.last_error or "", broadcaster.resolve_token()),
            "active_channels_count": len(active_channels),
            "delayed_queue_size": len(broadcaster.delayed_queue.items),
            "retry_queue_size": len(broadcaster.retry_queue),
            "backoff_active": time.time() < broadcaster.backoff_until,
            "config_warnings": broadcaster.validation_errors,
        }
        self.wfile.write(json.dumps(resp).encode("utf-8"))

    def log_message(self, format, *args):
        pass # Silence health server request logging

def run_health_server(port=5001, host="127.0.0.1"):
    global _health_server
    try:
        _health_server = HTTPServer((host, port), BroadcasterHealthHandler)
        _health_server.serve_forever()
    except Exception:
        pass

def handle_shutdown(signum, frame):
    global _health_server
    print("\n[F35 Broadcaster] Graceful shutdown requested. Halting...")
    if _health_server:
        try:
            threading.Thread(target=_health_server.shutdown, daemon=True).start()
        except Exception:
            pass
    broadcaster.running = False
    sys.exit(0)

signal.signal(signal.SIGINT, handle_shutdown)
signal.signal(signal.SIGTERM, handle_shutdown)

if __name__ == "__main__":
    threading.Thread(target=run_health_server, daemon=True).start()
    broadcaster.run_forever()
