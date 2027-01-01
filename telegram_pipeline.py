#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Dedicated Telegram Command Priority Pipeline & Outbound Dispatcher (pure stdlib).

Architecture:
  1. BatchReconciler:
       - Deduplicates incoming Telegram update_ids across outages/repolls.
       - Enforces per-command-class TTL expiry against Telegram's `message.date`.
       - Resolves contradicting / mutually-exclusive commands inside bursts:
           * Safety-halt commands veto conflicting risk-increasing commands in the same batch.
           * Ambiguous relative toggles (/toggle, arg-less /panel1|/panel2|/recovery|/dryrun|/turbo)
             are blocked in multi-command bursts or when stale to prevent blind state flips.
           * High-risk destructive commands (/master_reset) are blocked inside multi-command bursts.
           * Latest non-vetoed command per conflict group wins (supersedes earlier duplicates).
           * Identical read-only commands coalesce into a single execution.
       - Emits one concise reconciliation digest instead of spamming individual rejections.
  2. TelegramCommandPipeline:
       - Lane 0: CRITICAL_SAFETY  (dedicated preemptive lane; sets immediate halt/abort epochs)
       - Lane 1: TURBO_PRIORITY   (dedicated fast lane; never waits behind control or telemetry)
       - Lane 2: CONTROL          (serialized single-flight state mutator lane)
       - Lane 3: READ_ONLY        (bounded concurrent worker pool)
     Re-checks TTL and safety-halt epoch immediately prior to execution.
  3. TelegramOutboundDispatcher:
       - 4-tier priority queue (EXPRESS=0, HIGH=1, NORMAL=2, LOW=3).
       - EXPRESS (safety halts & turbo commands) never waits behind NORMAL/LOW alerts and is never dropped.
       - Bounded queue sheds LOW -> NORMAL under saturation.
       - Non-blocking per-token HTTP 429 retry_after handling.
       - Short-window duplicate suppression for automated NORMAL/LOW alerts.
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger("AviatorTelegramPipeline")


def _bot_key_hash(token: str) -> str:
    """Return a non-reversible fingerprint for a bot token (never persist raw tokens)."""
    raw = (token or "").strip()
    if not raw:
        return "unknown"
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:12]


class CommandJournalState(str, enum.Enum):
    RECEIVED = "RECEIVED"
    AUTHORIZED = "AUTHORIZED"
    QUEUED = "QUEUED"
    EXECUTING = "EXECUTING"
    COMPLETED = "COMPLETED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    AMBIGUOUS_RESTART = "AMBIGUOUS_RESTART"


class TelegramCommandJournal:
    """
    Lightweight durable JSON journal for Telegram update receipts, authorization decisions,
    execution lifecycle, and per-bot polling offsets.

    Guarantees:
      - Never stores raw bot tokens (stores SHA-256[:12] fingerprint only).
      - Atomic temp-file + os.replace() writes under RLock.
      - Permanently deduplicates previously seen update_ids across restarts.
      - On reload, any entry stuck in EXECUTING is promoted to AMBIGUOUS_RESTART
        and MUST NOT be blindly replayed.
      - Persistence failures raise RuntimeError instead of failing open.
    """

    def __init__(self, state_path: str, *, max_entries: int = 2000):
        self.state_path = str(state_path)
        self.max_entries = max(100, int(max_entries))
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, Dict[str, Any]] = OrderedDict()
        self._offsets: Dict[str, int] = {}
        self._load_error: Optional[str] = None
        self._last_save_error: Optional[str] = None
        self._load()

    @staticmethod
    def _entry_key(bot_key: str, update_id: int) -> str:
        return f"{bot_key}:{int(update_id)}"

    def _load(self) -> None:
        if not self.state_path or not os.path.exists(self.state_path):
            return
        with self._lock:
            try:
                with open(self.state_path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if not isinstance(data, dict):
                    raise ValueError("journal root must be a JSON object")
                offsets = data.get("offsets")
                if isinstance(offsets, dict):
                    self._offsets = {str(k): int(v) for k, v in offsets.items()}
                raw_entries = data.get("entries")
                promoted = 0
                if isinstance(raw_entries, list):
                    for item in raw_entries:
                        if not isinstance(item, dict) or "bot_key" not in item or "update_id" not in item:
                            continue
                        key = self._entry_key(str(item["bot_key"]), int(item["update_id"]))
                        if item.get("state") == CommandJournalState.EXECUTING.value:
                            item["state"] = CommandJournalState.AMBIGUOUS_RESTART.value
                            item["error"] = item.get("error") or "process_restarted_during_execution"
                            item["completed_at"] = item.get("completed_at") or time.time()
                            promoted += 1
                        self._entries[key] = item
                if promoted > 0:
                    logger.warning(f"🧊 [TG Journal] Promoted {promoted} in-flight EXECUTING command(s) to AMBIGUOUS_RESTART (will not replay).")
                    self._save_locked()
            except Exception as exc:
                self._load_error = f"{type(exc).__name__}: {exc}"
                logger.error(f"❌ [TG Journal] Failed loading {self.state_path}: {self._load_error}")

    def _save_locked(self) -> None:
        if not self.state_path:
            return
        try:
            parent = os.path.dirname(os.path.abspath(self.state_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            payload = {
                "schema_version": 1,
                "updated_at": time.time(),
                "offsets": dict(self._offsets),
                "entries": list(self._entries.values()),
            }
            tmp_path = f"{self.state_path}.{os.getpid()}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.state_path)
            self._last_save_error = None
        except Exception as exc:
            self._last_save_error = f"{type(exc).__name__}: {exc}"
            logger.error(f"❌ [TG Journal] Atomic persist failed for {self.state_path}: {self._last_save_error}")
            raise RuntimeError(f"telegram_command_journal_persist_failed: {self._last_save_error}") from exc

    def has_seen(self, token: str, update_id: int) -> bool:
        bkey = _bot_key_hash(token)
        key = self._entry_key(bkey, update_id)
        with self._lock:
            return key in self._entries

    def get_entry(self, token: str, update_id: int) -> Optional[Dict[str, Any]]:
        bkey = _bot_key_hash(token)
        key = self._entry_key(bkey, update_id)
        with self._lock:
            item = self._entries.get(key)
            return dict(item) if item is not None else None

    def get_offset(self, token: str) -> int:
        bkey = _bot_key_hash(token)
        with self._lock:
            return int(self._offsets.get(bkey, 0))

    def advance_offset(self, token: str, next_offset: int) -> None:
        bkey = _bot_key_hash(token)
        with self._lock:
            curr = int(self._offsets.get(bkey, 0))
            if int(next_offset) > curr:
                self._offsets[bkey] = int(next_offset)
                self._save_locked()

    def record_receipt(
        self,
        *,
        token: str,
        update_id: int,
        chat_id: str,
        from_id: str,
        command: str,
        cmd_text: str,
        authorized: bool,
        is_secondary: bool,
        message_date: Optional[float] = None,
        state: Optional[CommandJournalState] = None,
        result_summary: str = "",
        error: str = "",
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Persist incoming Telegram update receipt.
        Returns (is_new, record). Raises RuntimeError on persistence failure (fail-closed).
        """
        bkey = _bot_key_hash(token)
        key = self._entry_key(bkey, update_id)
        now = time.time()
        init_state = state or (CommandJournalState.AUTHORIZED if authorized else CommandJournalState.REJECTED)
        with self._lock:
            if key in self._entries:
                return False, dict(self._entries[key])
            rec = {
                "bot_key": bkey,
                "update_id": int(update_id),
                "chat_id": str(chat_id),
                "from_id": str(from_id),
                "command": str(command),
                "cmd_text": str(cmd_text)[:256],
                "authorized": bool(authorized),
                "is_secondary": bool(is_secondary),
                "receipt_ts": now,
                "message_date": float(message_date) if message_date is not None else now,
                "state": init_state.value,
                "completed_at": now if init_state in (CommandJournalState.REJECTED, CommandJournalState.COMPLETED, CommandJournalState.FAILED) else None,
                "result_summary": str(result_summary)[:256],
                "error": str(error)[:256],
            }
            self._entries[key] = rec
            if int(update_id) + 1 > int(self._offsets.get(bkey, 0)):
                self._offsets[bkey] = int(update_id) + 1
            self._save_locked()
            return True, dict(rec)

    def transition(
        self,
        *,
        token: str,
        update_id: int,
        state: CommandJournalState,
        result_summary: Optional[str] = None,
        error: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        bkey = _bot_key_hash(token)
        key = self._entry_key(bkey, update_id)
        with self._lock:
            rec = self._entries.get(key)
            if rec is None:
                return None
            rec["state"] = state.value
            if state in (
                CommandJournalState.COMPLETED,
                CommandJournalState.REJECTED,
                CommandJournalState.FAILED,
                CommandJournalState.AMBIGUOUS_RESTART,
            ):
                rec["completed_at"] = time.time()
            if result_summary is not None:
                rec["result_summary"] = str(result_summary)[:256]
            if error is not None:
                rec["error"] = str(error)[:256]
            self._save_locked()
            return dict(rec)

    def get_unfinished(self) -> List[Dict[str, Any]]:
        unfinished_states = {
            CommandJournalState.RECEIVED.value,
            CommandJournalState.AUTHORIZED.value,
            CommandJournalState.QUEUED.value,
        }
        with self._lock:
            return [dict(v) for v in self._entries.values() if v.get("state") in unfinished_states]

    def get_ambiguous(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self._entries.values() if v.get("state") == CommandJournalState.AMBIGUOUS_RESTART.value]

    def get_status(self) -> Dict[str, Any]:
        counts: Dict[str, int] = {}
        with self._lock:
            for v in self._entries.values():
                st = str(v.get("state") or "UNKNOWN")
                counts[st] = counts.get(st, 0) + 1
            return {
                "path": self.state_path,
                "total_entries": len(self._entries),
                "offsets": dict(self._offsets),
                "state_counts": counts,
                "unfinished_count": len(self.get_unfinished()),
                "ambiguous_count": len(self.get_ambiguous()),
                "load_error": self._load_error,
                "last_save_error": self._last_save_error,
            }


class CommandLane(enum.IntEnum):
    CRITICAL_SAFETY = 0
    TURBO_PRIORITY = 1
    CONTROL = 2
    READ_ONLY = 3


class OutboundPriority(enum.IntEnum):
    EXPRESS = 0  # Safety halts, turbo commands/acks, critical execution alerts
    HIGH = 1     # Interactive command replies, batch reconciliation digests
    NORMAL = 2   # Trade alerts, wins/losses, governor posture shifts, TP/SL
    LOW = 3      # Hourly status reports, daily summaries, heartbeats


# Default per-class TTL expiry windows (seconds, measured from Telegram message.date)
DEFAULT_TTLS: Dict[str, float] = {
    "safety_halt": 900.0,        # 15 min: recent emergency stops still apply after brief outage
    "turbo_action": 20.0,        # 20 sec: ultra-strict — never fire stale turbo boost
    "turbo_read": 60.0,          # 60 sec: turbo status query
    "risk_exposure": 30.0,       # 30 sec: live money, auto-bet, stake/limit raises, overrides
    "control_safe": 60.0,        # 60 sec: non-risk-increasing config/state updates
    "control_heavy": 90.0,       # 90 sec: backtests, recalibration, PDF reports
    "read_only": 120.0,          # 120 sec: status/stats/forensic queries
}

# Conflict groups vetoed when a global system halt (/stop, /sleep, /halt, /panic, /kill) is in batch
_GLOBAL_HALT_VETO_GROUPS: Set[str] = {
    "mode",
    "dry_run",
    "turbo_state",
    "turbo_config",
    "auto_bet",
    "panel1",
    "panel2",
    "panel_block_1",
    "panel_block_2",
    "panel_block_both",
    "injector",
    "sec_force",
    "bypass",
    "sg_clear",
    "session_lock",
    "master_reset",
    "recovery",
}

# Targeted safety-halt group veto rules: halt_group -> additional groups it cancels
_TARGETED_HALT_VETOES: Dict[str, Set[str]] = {
    "dry_run": {"turbo_state", "turbo_config"},
    "panel_block_both": {"panel_block_1", "panel_block_2", "panel1", "panel2"},
}


@dataclass(frozen=True)
class CommandPolicy:
    command: str
    lane: CommandLane
    ttl_seconds: float
    risk_increasing: bool = False
    safety_halt: bool = False
    is_global_halt: bool = False
    is_turbo_abort: bool = False
    is_relative_toggle: bool = False
    requires_fresh_single: bool = False
    conflict_group: Optional[str] = None
    coalesce_key: Optional[str] = None
    outbound_priority: OutboundPriority = OutboundPriority.HIGH
    category: str = "read_only"


@dataclass
class IncomingCommand:
    update_id: int
    cmd_text: str
    command: str
    args: Tuple[str, ...]
    chat_id: str
    from_id: str
    first_name: str
    token: str
    is_secondary: bool
    message_date: float
    received_at: float
    policy: CommandPolicy
    coalesced_count: int = 1
    enqueued_safety_epoch: int = 0
    enqueued_turbo_abort_epoch: int = 0
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def age_seconds(self) -> float:
        return max(0.0, time.time() - self.message_date)


@dataclass
class BatchDisposition:
    update_id: int
    command: str
    cmd_text: str
    chat_id: str
    token: str
    reason: str  # "expired" | "vetoed_by_safety" | "superseded" | "ambiguous_toggle" | "requires_fresh_single" | "coalesced"
    detail: str
    message_date: float
    is_safety_related: bool = False


@dataclass
class ReconciliationResult:
    to_execute: List[IncomingCommand] = field(default_factory=list)
    dropped: List[BatchDisposition] = field(default_factory=list)
    duplicate_count: int = 0
    is_burst: bool = False

    def build_digest_by_chat(self) -> Dict[Tuple[str, str], Tuple[str, OutboundPriority]]:
        """Build at most one concise reconciliation digest per (token, chat_id)."""
        if not self.dropped:
            return {}
        grouped: Dict[Tuple[str, str], List[BatchDisposition]] = {}
        for d in self.dropped:
            grouped.setdefault((d.token, d.chat_id), []).append(d)

        digests: Dict[Tuple[str, str], Tuple[str, OutboundPriority]] = {}
        for key, items in grouped.items():
            # Skip noisy digest for pure single-command coalescing (never happens anyway)
            counts: Dict[str, int] = {}
            samples: Dict[str, List[str]] = {}
            has_safety_veto = False
            for d in items:
                counts[d.reason] = counts.get(d.reason, 0) + 1
                samples.setdefault(d.reason, [])
                if len(samples[d.reason]) < 4 and d.cmd_text not in samples[d.reason]:
                    samples[d.reason].append(d.cmd_text)
                if d.reason == "vetoed_by_safety" or d.is_safety_related:
                    has_safety_veto = True

            # Build readable message
            label_map = {
                "vetoed_by_safety": "🛑 *Vetoed by safety halt*",
                "expired": "⏱ *Expired (stale before processing)*",
                "superseded": "🔁 *Superseded by newer command*",
                "ambiguous_toggle": "⚠️ *Blocked ambiguous toggle in burst*",
                "requires_fresh_single": "🔒 *Blocked destructive command in burst*",
                "coalesced": "🧩 *Coalesced duplicate read-only*",
            }
            lines = ["📬 *Telegram Command Reconciliation Summary*"]
            if self.to_execute:
                exec_names = [f"`{c.cmd_text}`" for c in self.to_execute if (c.token, c.chat_id) == key][:6]
                if exec_names:
                    extra = len([c for c in self.to_execute if (c.token, c.chat_id) == key]) - len(exec_names)
                    suffix = f" (+{extra} more)" if extra > 0 else ""
                    lines.append(f"• *Accepted:* {', '.join(exec_names)}{suffix}")
            for reason in ("vetoed_by_safety", "ambiguous_toggle", "requires_fresh_single", "expired", "superseded", "coalesced"):
                if reason in counts:
                    sample_str = ", ".join(f"`{s}`" for s in samples[reason])
                    lines.append(f"• {label_map[reason]} ({counts[reason]}): {sample_str}")
            if "ambiguous_toggle" in counts:
                lines.append("_Tip: Send explicit states (`/run`, `/stop`, `/dryrun on|off`, `/panel1 on|off`, `/turbo on|off`)._")
            if "expired" in counts or "vetoed_by_safety" in counts:
                lines.append("_Resend any intended live/turbo command fresh as a single message._")

            prio = OutboundPriority.EXPRESS if has_safety_veto else OutboundPriority.HIGH
            digests[key] = ("\n".join(lines), prio)
        return digests


def _parse_cmd_and_args(cmd_text: str) -> Tuple[str, Tuple[str, ...]]:
    parts = (cmd_text or "").strip().split()
    if not parts:
        return "", ()
    command = parts[0].lower().split("@")[0]
    args = tuple(parts[1:])
    return command, args


def _arg_is_on(arg: str) -> bool:
    return arg.lower().strip() in ("on", "true", "1", "yes", "enable", "enabled", "start", "live")


def _arg_is_off(arg: str) -> bool:
    return arg.lower().strip() in ("off", "false", "0", "no", "disable", "disabled", "stop", "halt", "abort", "exit", "dry", "sim", "simulation", "demo")


# Explicit static command classifications covering betting_manager.py handlers
_GLOBAL_HALT_CMDS = {"/stop", "/stop_app", "/halt", "/panic", "/kill", "/estop"}
_SLEEP_CMDS = {"/sleep"}
_TURBO_ABORT_CMDS = {"/turbo_off", "/turbo_abort", "/turbo_exit", "/turbo_halt"}
_TURBO_ACTIVATE_CMDS = {"/turbo_on", "/turbo_boost", "/turbo_arm", "/turbo_activate", "/boost"}
_TURBO_CONFIG_CMDS = {"/turbo_set", "/turbo_exit_target", "/turbo_target", "/turbo_config"}
_TURBO_READ_CMDS = {"/turbo_status", "/turbo_info", "/turbo_state", "/turbo_check", "/turbo_history"}

_RISK_PARAM_CMDS = {
    "/set_stake", "/set_start_stake",
    "/set_max_scaled_stake", "/set_max_stake_cap", "/max_scaled_stake",
    "/set_base_capital_unit", "/set_base_unit", "/base_unit",
    "/set_stop_loss", "/set_profit", "/set_limits",
    "/set_t", "/set_m", "/set_nro_range",
    "/set_min_stake", "/min_stake",
    "/set_bare_min_balance", "/set_bare_min", "/bare_min",
    "/set_dry_balance", "/set_demo_balance", "/set_virtual_balance", "/set_balance",
    "/reset_dry_balance", "/reset_demo_balance", "/reset_balance",
    "/set_hot_mode", "/hot_mode",
    "/set_soft_double_mult", "/set_soft_mult", "/soft_double_mult",
    "/set_soft_double_step",
    "/set_chaos_boost", "/set_chaos_boost_pct", "/chaos_boost",
    "/set_intel_bounds", "/intel_bounds",
    "/set_intel_weights", "/intel_weights",
    "/intel_boost", "/intel_tier2", "/intel_trigger", "/intel_tier1",
    "/set_injector_depth", "/injector_depth", "/set_injector_bets",
    "/set_injector_stake", "/injector_stake",
    "/set_injector_trigger", "/injector_trigger",
    "/injector_resolve", "/resolve_injector",
    "/soft_double", "/toggle_soft_double", "/soft_doubling", "/soft_step",
    "/stake_scaling", "/toggle_stake_scaling", "/capital_doubling", "/doubling",
    "/chaos", "/toggle_chaos", "/chaos_classifier",
    "/cold_monitor", "/toggle_cold_monitor",
    "/intel", "/toggle_intel", "/intelligence",
    "/nro", "/nro_dynamic", "/dynamic_t",
}

_SAFE_CONTROL_CMDS = {
    "/set_retain", "/set_retain_fraction", "/set_profit_retain",
    "/set_sec_reserve_rounds", "/set_sec_reserve", "/sec_reserve",
    "/set_secondary_target", "/set_sec_target", "/sec_target",
    "/set_sec_range", "/sec_range",
    "/set_mem_limit", "/set_memory_limit", "/mem_limit",
    "/set_chaos_dampen", "/set_chaos_dampen_mult", "/chaos_dampen",
    "/set_chaos_thresholds", "/chaos_thresholds",
    "/intel_reserve", "/intel_tier3",
    "/reset_flows", "/clear_flows", "/reset_external_flows",
    "/reset_growth", "/reset_tripling", "/reset_anchor",
    "/reset_telegram", "/reset_drawdown", "/unlock_drawdown", "/reset_reserves", "/reset_equity",
    "/add_guest", "/add_subscriber", "/remove_guest", "/remove_subscriber",
    "/test_recovery", "/simulate_recovery",
    "/lock", "/lock_adjuster", "/lock_tm", "/lock_t_m",
    "/reload", "/trigger_reload", "/force_reload",
    "/reload_config", "/hot_reload_config", "/load_config",
    "/scrape_only", "/scraping_only",
}

_HEAVY_CONTROL_CMDS = {
    "/auto_roll", "/auto_roll_forward", "/auto_recalibrate",
    "/calibrate_patterns", "/pattern_calibrate",
    "/recalibrate_chaos", "/recalibrate_attractors",
    "/recalibrate_cold", "/recalibrate_cold_monitor", "/retrain_cold",
    "/recalibrate_depth", "/recalibrate_depth_model",
    "/recalibrate_seq", "/recalibrate_sequence",
    "/intel_recalibrate", "/intel_recal",
    "/backtest", "/run_backtest", "/report_pdf", "/send_report",
}

_DESTRUCTIVE_RESET_CMDS = {
    "/master_reset", "/bulletproof_reset", "/factory_reset", "/reset_master", "/halt_reset",
}

_SESSION_UNLOCK_CMDS = {
    "/unlock_session", "/resume_session", "/recalibrate", "/recalibrate_session",
    "/reset", "/reset_limits", "/reset_locks", "/clear_locks", "/reset_session", "/unlock",
}

_READ_ONLY_CMDS = {
    "/help", "/start", "/status", "/stats", "/summary", "/daily_summary",
    "/forecast", "/profit_roadmap", "/time_to_profit", "/scaling_guide", "/roadmap",
    "/solvency", "/survival", "/capital_audit", "/solvency_audit", "/risk_audit",
    "/equity", "/reserves", "/banked_profits", "/profit_reserves",
    "/sl_advisor", "/stop_loss_advisor", "/sl_health",
    "/balance_audit", "/balance_health", "/delta_audit", "/flows",
    "/health", "/dual_panel", "/dual_panel_status", "/dual",
    "/forensic", "/forensic_audit", "/loss_audit", "/cold_forensic",
    "/sg_status", "/settlement_guard", "/sg",
    "/injector_status", "/injector_audit", "/injector_telemetry",
    "/intel_status", "/intel_report", "/intel_telemetry", "/intel_log",
    "/chaos_attractors", "/attractors", "/butterfly_flaps",
    "/chaos_config", "/chaos_settings", "/get_chaos_config",
    "/chaos_stats", "/chaos_tracker", "/chaos_intelligence",
    "/cold_advice", "/streak_advice", "/cold_recommendation",
    "/cold_stats", "/cold_streak_stats", "/cold_tracker",
    "/depth_stats", "/depth_win_stats", "/depth_tracker",
    "/pattern_stats", "/pattern_status", "/patterns",
    "/seq_stats", "/sequence_stats", "/seq_tracker",
    "/check_config", "/config_drift", "/drift",
    "/scale_status", "/autoscale",
    "/subscribers", "/guests", "/observers",
    "/posture", "/risk", "/metrics", "/next_cold", "/next_hot",
    "/warm", "/session", "/transitions", "/csg", "/hsg",
}


def classify_command(cmd_text: str, ttls: Optional[Dict[str, float]] = None) -> CommandPolicy:
    """Classify any Telegram command string into lane, TTL, safety flags, and conflict group."""
    t = dict(DEFAULT_TTLS)
    if ttls:
        t.update(ttls)

    cmd, args = _parse_cmd_and_args(cmd_text)
    a0 = args[0].lower().strip() if args else ""

    # ── Lane 0: Global safety halts ──────────────────────────────────────────
    if cmd in _GLOBAL_HALT_CMDS:
        return CommandPolicy(
            command=cmd, lane=CommandLane.CRITICAL_SAFETY, ttl_seconds=t["safety_halt"],
            safety_halt=True, is_global_halt=True, is_turbo_abort=True,
            conflict_group="mode", outbound_priority=OutboundPriority.EXPRESS, category="safety_halt",
        )
    if cmd in _SLEEP_CMDS:
        return CommandPolicy(
            command=cmd, lane=CommandLane.CRITICAL_SAFETY, ttl_seconds=t["safety_halt"],
            safety_halt=True, is_global_halt=True, is_turbo_abort=True,
            conflict_group="mode", outbound_priority=OutboundPriority.EXPRESS, category="safety_halt",
        )

    # ── Lane 1: Dedicated Turbo Boost pipeline (plus Lane 0 abort/off) ───────
    if cmd in _TURBO_ABORT_CMDS or (cmd == "/turbo" and _arg_is_off(a0)):
        return CommandPolicy(
            command=cmd, lane=CommandLane.CRITICAL_SAFETY, ttl_seconds=t["safety_halt"],
            safety_halt=True, is_turbo_abort=True,
            conflict_group="turbo_state", outbound_priority=OutboundPriority.EXPRESS, category="safety_halt",
        )
    if cmd in _TURBO_READ_CMDS or (cmd == "/turbo" and a0 in ("status", "info", "state", "help", "check", "history")):
        return CommandPolicy(
            command=cmd, lane=CommandLane.TURBO_PRIORITY, ttl_seconds=t["turbo_read"],
            coalesce_key="turbo_status", outbound_priority=OutboundPriority.EXPRESS, category="turbo_read",
        )
    if cmd in _TURBO_ACTIVATE_CMDS or (cmd == "/turbo" and a0 in ("on", "boost", "arm", "start", "activate", "live")):
        return CommandPolicy(
            command=cmd, lane=CommandLane.TURBO_PRIORITY, ttl_seconds=t["turbo_action"],
            risk_increasing=True, conflict_group="turbo_state",
            outbound_priority=OutboundPriority.EXPRESS, category="turbo_action",
        )
    if cmd == "/turbo":
        return CommandPolicy(
            command=cmd, lane=CommandLane.TURBO_PRIORITY, ttl_seconds=t["turbo_action"],
            risk_increasing=True, is_relative_toggle=True, conflict_group="turbo_state",
            outbound_priority=OutboundPriority.EXPRESS, category="turbo_action",
        )
    if cmd in _TURBO_CONFIG_CMDS:
        return CommandPolicy(
            command=cmd, lane=CommandLane.TURBO_PRIORITY, ttl_seconds=t["turbo_action"],
            risk_increasing=True, conflict_group="turbo_config",
            outbound_priority=OutboundPriority.EXPRESS, category="turbo_action",
        )

    # ── Dry-run / mode switches ──────────────────────────────────────────────
    if cmd in ("/mode", "/dryrun", "/dry_run", "/simulation", "/demo"):
        if a0 in ("on", "true", "1", "yes", "dry", "dryrun", "dry_run", "sim", "simulation", "demo"):
            return CommandPolicy(
                command=cmd, lane=CommandLane.CRITICAL_SAFETY, ttl_seconds=t["safety_halt"],
                safety_halt=True, is_turbo_abort=True, conflict_group="dry_run",
                outbound_priority=OutboundPriority.EXPRESS, category="safety_halt",
            )
        if a0 in ("off", "false", "0", "no", "live", "real"):
            return CommandPolicy(
                command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
                risk_increasing=True, conflict_group="dry_run",
                outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
            )
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
            risk_increasing=True, is_relative_toggle=True, conflict_group="dry_run",
            outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
        )

    # ── Run / scrape_only / toggle ───────────────────────────────────────────
    if cmd in ("/run", "/start_app"):
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
            risk_increasing=True, conflict_group="mode",
            outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
        )
    if cmd in ("/scrape_only", "/scraping_only"):
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["control_safe"],
            safety_halt=True, conflict_group="mode",
            outbound_priority=OutboundPriority.HIGH, category="control_safe",
        )
    if cmd == "/toggle":
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
            risk_increasing=True, is_relative_toggle=True, conflict_group="auto_bet",
            outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
        )

    # ── Panel & recovery explicit/toggle commands ────────────────────────────
    for prefix, group in (
        ("/panel1", "panel1"),
        ("/panel2", "panel2"),
        ("/recovery", "recovery"),
    ):
        if cmd == f"{prefix}_off":
            return CommandPolicy(
                command=cmd, lane=CommandLane.CRITICAL_SAFETY, ttl_seconds=t["safety_halt"],
                safety_halt=True, conflict_group=group,
                outbound_priority=OutboundPriority.EXPRESS, category="safety_halt",
            )
        if cmd == f"{prefix}_on":
            return CommandPolicy(
                command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
                risk_increasing=True, conflict_group=group,
                outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
            )
        if cmd in (prefix, f"{prefix}_toggle", f"/toggle_{prefix.lstrip('/')}"):
            if _arg_is_off(a0):
                return CommandPolicy(
                    command=cmd, lane=CommandLane.CRITICAL_SAFETY, ttl_seconds=t["safety_halt"],
                    safety_halt=True, conflict_group=group,
                    outbound_priority=OutboundPriority.EXPRESS, category="safety_halt",
                )
            if _arg_is_on(a0):
                return CommandPolicy(
                    command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
                    risk_increasing=True, conflict_group=group,
                    outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
                )
            return CommandPolicy(
                command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
                risk_increasing=True, is_relative_toggle=True, conflict_group=group,
                outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
            )

    if cmd in ("/block_panel", "/shut_panel", "/disable_panel"):
        target = "both" if a0 in ("both", "all", "") else a0
        grp = f"panel_block_{target}" if target in ("1", "2") else "panel_block_both"
        return CommandPolicy(
            command=cmd, lane=CommandLane.CRITICAL_SAFETY, ttl_seconds=t["safety_halt"],
            safety_halt=True, conflict_group=grp,
            outbound_priority=OutboundPriority.EXPRESS, category="safety_halt",
        )
    if cmd in ("/unblock_panel", "/enable_panel"):
        target = "both" if a0 in ("both", "all", "") else a0
        grp = f"panel_block_{target}" if target in ("1", "2") else "panel_block_both"
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
            risk_increasing=True, conflict_group=grp,
            outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
        )

    # ── Session lock/unlock, scale off, sec_force, injector, bypass, sg_clear ─
    if cmd in ("/lock_session", "/pause_session", "/lock_profits"):
        return CommandPolicy(
            command=cmd, lane=CommandLane.CRITICAL_SAFETY, ttl_seconds=t["safety_halt"],
            safety_halt=True, conflict_group="session_lock",
            outbound_priority=OutboundPriority.EXPRESS, category="safety_halt",
        )
    if cmd in _SESSION_UNLOCK_CMDS:
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
            risk_increasing=True, conflict_group="session_lock",
            outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
        )
    if cmd in ("/scale_off", "/autoscale_off"):
        return CommandPolicy(
            command=cmd, lane=CommandLane.CRITICAL_SAFETY, ttl_seconds=t["safety_halt"],
            safety_halt=True, conflict_group="scale",
            outbound_priority=OutboundPriority.EXPRESS, category="safety_halt",
        )
    if cmd in ("/scale_on", "/autoscale_on"):
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
            risk_increasing=True, conflict_group="scale",
            outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
        )
    if cmd in ("/sec_force", "/force_sec", "/force_secondary", "/sec_override"):
        if _arg_is_off(a0):
            return CommandPolicy(
                command=cmd, lane=CommandLane.CRITICAL_SAFETY, ttl_seconds=t["safety_halt"],
                safety_halt=True, conflict_group="sec_force",
                outbound_priority=OutboundPriority.EXPRESS, category="safety_halt",
            )
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
            risk_increasing=True, is_relative_toggle=(not _arg_is_on(a0)),
            conflict_group="sec_force", outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
        )
    if cmd in ("/injector", "/toggle_injector", "/final_stake_injector"):
        if _arg_is_off(a0):
            return CommandPolicy(
                command=cmd, lane=CommandLane.CRITICAL_SAFETY, ttl_seconds=t["safety_halt"],
                safety_halt=True, conflict_group="injector",
                outbound_priority=OutboundPriority.EXPRESS, category="safety_halt",
            )
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
            risk_increasing=True, is_relative_toggle=(not _arg_is_on(a0)),
            conflict_group="injector", outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
        )
    if cmd == "/bypass":
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
            risk_increasing=True, conflict_group="bypass",
            outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
        )
    if cmd in ("/sg_clear", "/sg_reset", "/sg_unfreeze"):
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
            risk_increasing=True, conflict_group="sg_clear",
            outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
        )

    # ── Destructive factory/master reset ─────────────────────────────────────
    if cmd in _DESTRUCTIVE_RESET_CMDS:
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
            risk_increasing=True, requires_fresh_single=True, conflict_group="master_reset",
            outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
        )

    # ── Governor sub-commands (/gov set, /gateway reset vs reads) ────────────
    if cmd == "/gov":
        if a0 == "set":
            return CommandPolicy(
                command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
                risk_increasing=True, conflict_group=f"gov_set_{args[1].lower() if len(args) > 1 else 'param'}",
                outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
            )
        return CommandPolicy(
            command=cmd, lane=CommandLane.READ_ONLY, ttl_seconds=t["read_only"],
            coalesce_key="gov_read", outbound_priority=OutboundPriority.HIGH, category="read_only",
        )
    if cmd == "/gateway":
        if a0 == "reset":
            return CommandPolicy(
                command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
                risk_increasing=True, conflict_group="gateway_reset",
                outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
            )
        return CommandPolicy(
            command=cmd, lane=CommandLane.READ_ONLY, ttl_seconds=t["read_only"],
            coalesce_key="gateway_read", outbound_priority=OutboundPriority.HIGH, category="read_only",
        )

    # ── Parameter & safe control commands ────────────────────────────────────
    if cmd in _RISK_PARAM_CMDS:
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["risk_exposure"],
            risk_increasing=True, conflict_group=f"param:{cmd}",
            outbound_priority=OutboundPriority.HIGH, category="risk_exposure",
        )
    if cmd in _SAFE_CONTROL_CMDS:
        grp = (
            "config_reload" if cmd in ("/reload_config", "/hot_reload_config", "/load_config")
            else "browser_reload" if cmd in ("/reload", "/trigger_reload", "/force_reload")
            else "adjuster_lock" if cmd in ("/lock", "/lock_adjuster", "/lock_tm", "/lock_t_m")
            else f"ctrl:{cmd}"
        )
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["control_safe"],
            conflict_group=grp, outbound_priority=OutboundPriority.HIGH, category="control_safe",
        )
    if cmd in _HEAVY_CONTROL_CMDS:
        return CommandPolicy(
            command=cmd, lane=CommandLane.CONTROL, ttl_seconds=t["control_heavy"],
            conflict_group=f"heavy:{cmd}", outbound_priority=OutboundPriority.HIGH, category="control_heavy",
        )

    # ── Read-only & unknown fallback ─────────────────────────────────────────
    if cmd in _READ_ONLY_CMDS:
        return CommandPolicy(
            command=cmd, lane=CommandLane.READ_ONLY, ttl_seconds=t["read_only"],
            coalesce_key=f"ro:{cmd}:{' '.join(args)}", outbound_priority=OutboundPriority.HIGH, category="read_only",
        )
    return CommandPolicy(
        command=cmd, lane=CommandLane.READ_ONLY, ttl_seconds=60.0,
        coalesce_key=f"unk:{cmd}", outbound_priority=OutboundPriority.HIGH, category="read_only",
    )


class BatchReconciler:
    """Deduplicates, expires, resolves conflicts, and coalesces a batch of incoming commands."""

    def __init__(self, max_seen_ids: int = 2000, ttls: Optional[Dict[str, float]] = None, journal: Optional[TelegramCommandJournal] = None):
        self._max_seen = max(200, int(max_seen_ids))
        self._seen_update_ids: OrderedDict[Tuple[str, int], float] = OrderedDict()
        self.journal = journal
        self.ttls = dict(DEFAULT_TTLS)
        if ttls:
            self.ttls.update(ttls)

    def _is_duplicate(self, token: str, update_id: int) -> bool:
        key = (token, int(update_id))
        if key in self._seen_update_ids:
            return True
        if self.journal is not None and self.journal.has_seen(token, int(update_id)):
            self._seen_update_ids[key] = time.time()
            return True
        self._seen_update_ids[key] = time.time()
        while len(self._seen_update_ids) > self._max_seen:
            self._seen_update_ids.popitem(last=False)
        return False

    def reconcile(self, raw_commands: Sequence[IncomingCommand], *, now: Optional[float] = None) -> ReconciliationResult:
        now_ts = time.time() if now is None else float(now)
        res = ReconciliationResult()

        # 1. Deduplicate by (token, update_id)
        deduped: List[IncomingCommand] = []
        for ic in raw_commands:
            if self._is_duplicate(ic.token, ic.update_id):
                res.duplicate_count += 1
                continue
            deduped.append(ic)

        if not deduped:
            return res

        # 2. Enforce per-class TTL expiry against Telegram's message.date
        fresh: List[IncomingCommand] = []
        for ic in deduped:
            age = max(0.0, now_ts - float(ic.message_date or now_ts))
            if age > ic.policy.ttl_seconds:
                res.dropped.append(BatchDisposition(
                    update_id=ic.update_id, command=ic.command, cmd_text=ic.cmd_text,
                    chat_id=ic.chat_id, token=ic.token, reason="expired",
                    detail=f"age={age:.0f}s > ttl={ic.policy.ttl_seconds:.0f}s",
                    message_date=ic.message_date, is_safety_related=ic.policy.safety_halt,
                ))
            else:
                fresh.append(ic)

        if not fresh:
            return res

        res.is_burst = len(fresh) >= 2

        # 3. Block ambiguous relative toggles & destructive resets inside bursts (or stale >20s)
        gated: List[IncomingCommand] = []
        for ic in fresh:
            age = max(0.0, now_ts - float(ic.message_date or now_ts))
            if ic.policy.requires_fresh_single and (res.is_burst or age > 20.0):
                res.dropped.append(BatchDisposition(
                    update_id=ic.update_id, command=ic.command, cmd_text=ic.cmd_text,
                    chat_id=ic.chat_id, token=ic.token, reason="requires_fresh_single",
                    detail="destructive command blocked inside burst/delayed batch",
                    message_date=ic.message_date,
                ))
                continue
            if ic.policy.is_relative_toggle and (res.is_burst or age > 20.0):
                res.dropped.append(BatchDisposition(
                    update_id=ic.update_id, command=ic.command, cmd_text=ic.cmd_text,
                    chat_id=ic.chat_id, token=ic.token, reason="ambiguous_toggle",
                    detail="relative toggle blocked in burst/delayed batch",
                    message_date=ic.message_date,
                ))
                continue
            gated.append(ic)

        # 4. Global & targeted safety-halt veto pass (safety beats stale risk-increasing commands
        #    even if the risk command arrived slightly later inside the same offline burst!)
        global_halt_keys: Set[Tuple[str, str]] = set()
        targeted_veto_groups: Dict[Tuple[str, str], Set[str]] = {}
        for ic in gated:
            ck = (ic.token, ic.chat_id)
            if ic.policy.is_global_halt:
                global_halt_keys.add(ck)
            elif ic.policy.safety_halt and ic.policy.conflict_group:
                vg = targeted_veto_groups.setdefault(ck, set())
                vg.add(ic.policy.conflict_group)
                vg.update(_TARGETED_HALT_VETOES.get(ic.policy.conflict_group, set()))

        after_veto: List[IncomingCommand] = []
        for ic in gated:
            ck = (ic.token, ic.chat_id)
            grp = ic.policy.conflict_group
            vetoed = False
            veto_detail = ""
            if ic.policy.risk_increasing:
                if ck in global_halt_keys and (grp in _GLOBAL_HALT_VETO_GROUPS or (grp or "").startswith("param:") or (grp or "").startswith("gov_set_")):
                    vetoed = True
                    veto_detail = "vetoed by global safety halt in same batch"
                elif grp and grp in targeted_veto_groups.get(ck, set()):
                    vetoed = True
                    veto_detail = f"vetoed by safety halt on {grp}"
            if vetoed:
                res.dropped.append(BatchDisposition(
                    update_id=ic.update_id, command=ic.command, cmd_text=ic.cmd_text,
                    chat_id=ic.chat_id, token=ic.token, reason="vetoed_by_safety",
                    detail=veto_detail, message_date=ic.message_date, is_safety_related=True,
                ))
            else:
                after_veto.append(ic)

        # 5. Mutually-exclusive conflict-group resolution (latest wins per (token, chat_id, group))
        winners_by_group: Dict[Tuple[str, str, str], IncomingCommand] = {}
        ordered_ungrouped: List[IncomingCommand] = []
        for ic in sorted(after_veto, key=lambda x: (x.message_date, x.update_id)):
            grp = ic.policy.conflict_group
            if grp:
                gkey = (ic.token, ic.chat_id, grp)
                prev = winners_by_group.get(gkey)
                if prev is not None:
                    # Never let a weaker command supersede a global safety halt in the same burst
                    if prev.policy.is_global_halt and not ic.policy.is_global_halt:
                        res.dropped.append(BatchDisposition(
                            update_id=ic.update_id, command=ic.command, cmd_text=ic.cmd_text,
                            chat_id=ic.chat_id, token=ic.token, reason="vetoed_by_safety",
                            detail=f"global safety halt {prev.cmd_text} takes precedence",
                            message_date=ic.message_date, is_safety_related=True,
                        ))
                        continue
                    res.dropped.append(BatchDisposition(
                        update_id=prev.update_id, command=prev.command, cmd_text=prev.cmd_text,
                        chat_id=prev.chat_id, token=prev.token, reason="superseded",
                        detail=f"superseded by {ic.cmd_text}", message_date=prev.message_date,
                    ))
                winners_by_group[gkey] = ic
            else:
                ordered_ungrouped.append(ic)

        # 6. Coalesce identical read-only commands per (token, chat_id, coalesce_key)
        coalesced_ro: Dict[Tuple[str, str, str], IncomingCommand] = {}
        final_items: List[IncomingCommand] = list(winners_by_group.values())
        for ic in ordered_ungrouped:
            ck = ic.policy.coalesce_key
            if ck:
                rkey = (ic.token, ic.chat_id, ck)
                prev = coalesced_ro.get(rkey)
                if prev is not None:
                    ic.coalesced_count = prev.coalesced_count + 1
                    res.dropped.append(BatchDisposition(
                        update_id=prev.update_id, command=prev.command, cmd_text=prev.cmd_text,
                        chat_id=prev.chat_id, token=prev.token, reason="coalesced",
                        detail=f"merged into latest {ic.command}", message_date=prev.message_date,
                    ))
                coalesced_ro[rkey] = ic
            else:
                final_items.append(ic)
        final_items.extend(coalesced_ro.values())

        # 7. Deterministic lane ordering: CRITICAL_SAFETY -> TURBO_PRIORITY -> CONTROL -> READ_ONLY
        final_items.sort(key=lambda x: (int(x.policy.lane), x.message_date, x.update_id))
        res.to_execute = final_items
        return res


@dataclass(order=True)
class _OutboundItem:
    priority: int
    seq: int
    token: str = field(compare=False)
    chat_id: str = field(compare=False)
    text: str = field(compare=False)
    parse_mode: Optional[str] = field(compare=False, default="Markdown")
    alert_type: str = field(compare=False, default="general")
    future: Optional[asyncio.Future] = field(compare=False, default=None)
    created_at: float = field(compare=False, default_factory=time.time)
    attempts: int = field(compare=False, default=0)


class TelegramOutboundDispatcher:
    """Priority outbound sender with EXPRESS fast-pass, bounded shedding, dedup, and non-blocking 429 backoff."""

    def __init__(
        self,
        send_fn: Callable[[str, str, Dict[str, Any]], Awaitable[Optional[Dict[str, Any]]]],
        *,
        max_queue_size: int = 300,
        dedup_window_seconds: float = 15.0,
        normal_chat_spacing: float = 0.35,
    ):
        self._send_fn = send_fn
        self._max_queue_size = max(50, int(max_queue_size))
        self._dedup_window = float(dedup_window_seconds)
        self._normal_chat_spacing = float(normal_chat_spacing)

        self._items: List[_OutboundItem] = []
        self._wake = asyncio.Event()
        self._seq = 0
        self._worker_task: Optional[asyncio.Task] = None
        self._stopped = False

        self._token_cooldown_until: Dict[str, float] = {}
        self._chat_last_sent: Dict[Tuple[str, str], float] = {}
        self._recent_hashes: OrderedDict[str, float] = OrderedDict()

        self.stats: Dict[str, int] = {
            "enqueued": 0,
            "sent": 0,
            "dropped_saturation": 0,
            "deduped": 0,
            "errors": 0,
            "rate_limited_429": 0,
            "express_sent": 0,
        }
        self.last_delivery_ts: Optional[float] = None
        self.last_error: Optional[str] = None
        self.last_error_ts: Optional[float] = None

    def is_running(self) -> bool:
        return self._worker_task is not None and not self._worker_task.done()

    def ensure_started(self) -> None:
        if self.is_running():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if loop and loop.is_running():
            self._stopped = False
            self._worker_task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stopped = True
        self._wake.set()
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        # Resolve any waiting futures so callers never hang on shutdown
        for item in self._items:
            if item.future and not item.future.done():
                item.future.set_result({"ok": False, "error_code": 0, "description": "dispatcher_stopped"})
        self._items.clear()

    def _is_duplicate_alert(self, token: str, chat_id: str, text: str, priority: OutboundPriority) -> bool:
        # Never suppress EXPRESS (safety/turbo) or HIGH (direct command replies)
        if priority in (OutboundPriority.EXPRESS, OutboundPriority.HIGH):
            return False
        now = time.time()
        # Prune expired
        while self._recent_hashes:
            k, ts = next(iter(self._recent_hashes.items()))
            if now - ts > self._dedup_window:
                self._recent_hashes.popitem(last=False)
            else:
                break
        digest = hashlib.sha1(f"{token}|{chat_id}|{text}".encode("utf-8", errors="replace")).hexdigest()
        if digest in self._recent_hashes:
            return True
        self._recent_hashes[digest] = now
        while len(self._recent_hashes) > 256:
            self._recent_hashes.popitem(last=False)
        return False

    def _shed_for_capacity(self, incoming_priority: OutboundPriority) -> bool:
        """Drop oldest LOW first, then NORMAL, then HIGH (only for EXPRESS). Never drop EXPRESS."""
        if incoming_priority == OutboundPriority.EXPRESS:
            shed_order: Tuple[OutboundPriority, ...] = (OutboundPriority.LOW, OutboundPriority.NORMAL, OutboundPriority.HIGH)
        elif incoming_priority == OutboundPriority.HIGH:
            shed_order = (OutboundPriority.LOW, OutboundPriority.NORMAL)
        elif incoming_priority == OutboundPriority.NORMAL:
            shed_order = (OutboundPriority.LOW,)
        else:
            shed_order = (OutboundPriority.LOW,)

        while len(self._items) >= self._max_queue_size:
            drop_idx = None
            for target_prio in shed_order:
                candidates = [i for i, it in enumerate(self._items) if it.priority == int(target_prio)]
                if candidates:
                    drop_idx = min(candidates, key=lambda idx: self._items[idx].seq)
                    break
            if drop_idx is None:
                if incoming_priority == OutboundPriority.EXPRESS:
                    return True
                return False
            dropped = self._items.pop(drop_idx)
            self.stats["dropped_saturation"] += 1
            if dropped.future and not dropped.future.done():
                dropped.future.set_result({"ok": False, "error_code": 0, "description": "dropped_saturation"})
        return True

    async def enqueue(
        self,
        token: str,
        chat_id: str,
        text: str,
        *,
        priority: OutboundPriority = OutboundPriority.NORMAL,
        parse_mode: Optional[str] = "Markdown",
        alert_type: str = "general",
        wait: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if not self.is_running():
            self.ensure_started()
        if not self.is_running():
            # Fallback if called outside a live dispatcher lifecycle (e.g. direct unit test)
            payload: Dict[str, Any] = {"chat_id": str(chat_id), "text": text}
            if parse_mode:
                payload["parse_mode"] = parse_mode
            return await self._send_fn(token, "sendMessage", payload)

        if self._is_duplicate_alert(token, str(chat_id), text, priority):
            self.stats["deduped"] += 1
            return {"ok": True, "deduped": True}

        if not self._shed_for_capacity(priority):
            self.stats["dropped_saturation"] += 1
            return {"ok": False, "error_code": 0, "description": "outbound_queue_full"}

        fut = asyncio.get_running_loop().create_future() if wait else None
        self._seq += 1
        item = _OutboundItem(
            priority=int(priority),
            seq=self._seq,
            token=token,
            chat_id=str(chat_id),
            text=text,
            parse_mode=parse_mode,
            alert_type=alert_type,
            future=fut,
        )
        self._items.append(item)
        self._items.sort()
        self.stats["enqueued"] += 1
        self._wake.set()
        if wait and fut is not None:
            return await fut
        return {"ok": True, "queued": True, "priority": priority.name}

    def _pop_next_ready(self) -> Tuple[Optional[_OutboundItem], float]:
        now = time.monotonic()
        next_wait = 0.5
        best_idx = None
        for idx, item in enumerate(self._items):
            cd_until = self._token_cooldown_until.get(item.token, 0.0)
            if now < cd_until:
                next_wait = min(next_wait, cd_until - now)
                continue
            if item.priority >= int(OutboundPriority.NORMAL):
                last_sent = self._chat_last_sent.get((item.token, item.chat_id), 0.0)
                gap = (last_sent + self._normal_chat_spacing) - now
                if gap > 0:
                    next_wait = min(next_wait, gap)
                    continue
            best_idx = idx
            break
        if best_idx is not None:
            return self._items.pop(best_idx), 0.0
        return None, max(0.05, next_wait)

    async def _run_loop(self) -> None:
        while not self._stopped:
            try:
                if not self._items:
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                item, wait_sec = self._pop_next_ready()
                if item is None:
                    self._wake.clear()
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=wait_sec)
                    except asyncio.TimeoutError:
                        pass
                    continue

                payload: Dict[str, Any] = {"chat_id": item.chat_id, "text": item.text}
                if item.parse_mode:
                    payload["parse_mode"] = item.parse_mode

                item.attempts += 1
                try:
                    resp = await self._send_fn(item.token, "sendMessage", payload)
                except Exception as exc:
                    resp = {"ok": False, "error_code": 0, "description": f"{type(exc).__name__}: {exc}", "transport_error": True}

                now_mono = time.monotonic()
                if isinstance(resp, dict) and resp.get("ok"):
                    self.stats["sent"] += 1
                    self.last_delivery_ts = time.time()
                    if item.priority == int(OutboundPriority.EXPRESS):
                        self.stats["express_sent"] += 1
                    self._chat_last_sent[(item.token, item.chat_id)] = now_mono
                    if item.future and not item.future.done():
                        item.future.set_result(resp)
                    continue

                # Handle HTTP 429 non-blockingly per token
                err_code = resp.get("error_code") if isinstance(resp, dict) else None
                is_transport_err = bool(
                    isinstance(resp, dict) and (err_code == 0 or resp.get("transport_error"))
                )
                raw_desc = str((resp or {}).get("description", "unknown_error")) if isinstance(resp, dict) else "empty_response"
                if item.token:
                    raw_desc = raw_desc.replace(item.token, "<REDACTED>")

                if err_code == 429:
                    self.stats["rate_limited_429"] += 1
                    retry_after = float(((resp or {}).get("parameters") or {}).get("retry_after", 3.0) or 3.0)
                    retry_after = min(60.0, max(1.0, retry_after))
                    self._token_cooldown_until[item.token] = now_mono + retry_after
                    max_attempts = 5 if item.priority == int(OutboundPriority.EXPRESS) else 3
                    if item.attempts < max_attempts:
                        self._items.append(item)
                        self._items.sort()
                        logger.warning(f"⚠️ [TG Outbound] HTTP 429 — requeued {item.alert_type} (prio={item.priority}) for {retry_after:.1f}s cooldown.")
                        continue

                if is_transport_err and item.priority <= int(OutboundPriority.HIGH) and item.attempts < 2:
                    self._token_cooldown_until[item.token] = now_mono + 0.5
                    self._items.append(item)
                    self._items.sort()
                    logger.warning(
                        f"⚠️ [TG Outbound] Transient transport error on {item.alert_type} "
                        f"(prio={item.priority}, attempt={item.attempts}/2): {raw_desc[:140]} — retrying."
                    )
                    await asyncio.sleep(0.5)
                    continue

                self.stats["errors"] += 1
                self.last_error_ts = time.time()
                self.last_error = f"code={err_code}: {raw_desc[:180]}"
                logger.warning(
                    f"❌ [TG Outbound] Delivery failed for {item.alert_type} "
                    f"(chat={item.chat_id}, prio={item.priority}, code={err_code}, attempts={item.attempts}): {raw_desc[:180]}"
                )
                if item.future and not item.future.done():
                    item.future.set_result(resp)
            except asyncio.CancelledError:
                break
            except Exception as loop_err:
                self.stats["errors"] += 1
                self.last_error_ts = time.time()
                self.last_error = f"{type(loop_err).__name__}"
                logger.error(f"Error in TelegramOutboundDispatcher loop: {loop_err}")
                await asyncio.sleep(0.25)

    def get_status(self) -> Dict[str, Any]:
        counts = {"EXPRESS": 0, "HIGH": 0, "NORMAL": 0, "LOW": 0}
        for it in self._items:
            name = OutboundPriority(it.priority).name
            counts[name] = counts.get(name, 0) + 1
        return {
            "running": self.is_running(),
            "queue_depths": counts,
            "total_pending": len(self._items),
            "last_delivery_ts": self.last_delivery_ts,
            "last_error": self.last_error,
            "last_error_ts": self.last_error_ts,
            "stats": dict(self.stats),
        }


class TelegramCommandPipeline:
    """
    Four-lane async command execution engine:
      - Lane 0: CRITICAL_SAFETY  (preemptive, sets immediate halt/abort epochs)
      - Lane 1: TURBO_PRIORITY   (dedicated fast-lane, never waits behind control/telemetry)
      - Lane 2: CONTROL          (serialized single-flight state mutators)
      - Lane 3: READ_ONLY        (bounded concurrent telemetry pool)
    """

    def __init__(
        self,
        execute_fn: Callable[[IncomingCommand], Awaitable[Any]],
        notify_fn: Callable[[str, str, str, OutboundPriority], Awaitable[Any]],
        *,
        ttls: Optional[Dict[str, float]] = None,
        readonly_workers: int = 2,
        journal_path: Optional[str] = None,
    ):
        self._execute_fn = execute_fn
        self._notify_fn = notify_fn
        self.journal: Optional[TelegramCommandJournal] = (
            TelegramCommandJournal(journal_path) if journal_path else None
        )
        self.reconciler = BatchReconciler(ttls=ttls, journal=self.journal)
        self._readonly_workers = max(1, int(readonly_workers))
        self.last_processed_update_id: Optional[int] = None
        self.last_error: Optional[str] = None

        self._safety_q: Optional[asyncio.Queue] = None
        self._turbo_q: Optional[asyncio.Queue] = None
        self._control_q: Optional[asyncio.Queue] = None
        self._readonly_q: Optional[asyncio.Queue] = None
        self._workers: List[asyncio.Task] = []

        self.safety_halt_epoch: int = 0
        self.turbo_abort_epoch: int = 0
        self._last_safety_halt_ts: float = 0.0
        self._last_turbo_abort_ts: float = 0.0

        self.stats: Dict[str, int] = {
            "batches": 0,
            "received": 0,
            "duplicates": 0,
            "expired": 0,
            "vetoed_by_safety": 0,
            "superseded": 0,
            "ambiguous_toggle": 0,
            "requires_fresh_single": 0,
            "coalesced": 0,
            "executed_safety": 0,
            "executed_turbo": 0,
            "executed_control": 0,
            "executed_readonly": 0,
            "aborted_inflight": 0,
            "errors": 0,
        }

    def is_running(self) -> bool:
        return bool(self._workers) and any(not t.done() for t in self._workers)

    def ensure_started(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if not loop or not loop.is_running():
            return
        if self.is_running() and self._safety_q is not None:
            return

        self._safety_q = asyncio.Queue()
        self._turbo_q = asyncio.Queue()
        self._control_q = asyncio.Queue()
        self._readonly_q = asyncio.Queue()
        self._workers = [
            asyncio.create_task(self._worker_loop("safety", self._safety_q)),
            asyncio.create_task(self._worker_loop("turbo", self._turbo_q)),
            asyncio.create_task(self._worker_loop("control", self._control_q)),
        ]
        for idx in range(self._readonly_workers):
            self._workers.append(asyncio.create_task(self._worker_loop(f"readonly-{idx + 1}", self._readonly_q)))

    async def stop(self) -> None:
        for t in self._workers:
            if not t.done():
                t.cancel()
        for t in self._workers:
            try:
                await t
            except asyncio.CancelledError:
                pass
        self._workers.clear()

    def build_incoming(
        self,
        *,
        update_id: int,
        cmd_text: str,
        chat_id: str,
        from_id: str,
        first_name: str,
        token: str,
        is_secondary: bool,
        message_date: Optional[float],
        extra: Optional[Dict[str, Any]] = None,
    ) -> IncomingCommand:
        now = time.time()
        cmd, args = _parse_cmd_and_args(cmd_text)
        policy = classify_command(cmd_text, ttls=self.reconciler.ttls)
        msg_ts = float(message_date) if (message_date is not None and float(message_date) > 0) else now
        return IncomingCommand(
            update_id=int(update_id),
            cmd_text=cmd_text.strip(),
            command=cmd,
            args=args,
            chat_id=str(chat_id),
            from_id=str(from_id),
            first_name=str(first_name or "User"),
            token=token,
            is_secondary=bool(is_secondary),
            message_date=msg_ts,
            received_at=now,
            policy=policy,
            extra=dict(extra or {}),
        )

    async def submit_batch(self, raw_commands: Sequence[IncomingCommand], *, now: Optional[float] = None) -> ReconciliationResult:
        self.ensure_started()
        self.stats["batches"] += 1
        self.stats["received"] += len(raw_commands)

        result = self.reconciler.reconcile(raw_commands, now=now)
        self.stats["duplicates"] += result.duplicate_count
        for d in result.dropped:
            if d.reason in self.stats:
                self.stats[d.reason] += 1

        # Stamp epochs BEFORE enqueueing; bump halt/abort epochs immediately for express preemption
        for ic in result.to_execute:
            if ic.policy.is_global_halt:
                self.safety_halt_epoch += 1
                self._last_safety_halt_ts = time.time()
            if ic.policy.is_turbo_abort:
                self.turbo_abort_epoch += 1
                self._last_turbo_abort_ts = time.time()

        # Persist dropped/rejected dispositions and mark accepted commands QUEUED (fail-closed on persist error)
        if self.journal is not None:
            for d in result.dropped:
                try:
                    self.journal.record_receipt(
                        token=d.token,
                        update_id=d.update_id,
                        chat_id=d.chat_id,
                        from_id=d.chat_id,
                        command=d.command,
                        cmd_text=d.cmd_text,
                        authorized=True,
                        is_secondary=False,
                        message_date=d.message_date,
                        state=CommandJournalState.REJECTED,
                        result_summary=d.reason,
                        error=d.detail,
                    )
                except Exception as j_err:
                    self.stats["errors"] += 1
                    self.last_error = str(j_err)
                    raise

        for ic in result.to_execute:
            if self.journal is not None:
                try:
                    is_new, _ = self.journal.record_receipt(
                        token=ic.token,
                        update_id=ic.update_id,
                        chat_id=ic.chat_id,
                        from_id=ic.from_id,
                        command=ic.command,
                        cmd_text=ic.cmd_text,
                        authorized=True,
                        is_secondary=ic.is_secondary,
                        message_date=ic.message_date,
                        state=CommandJournalState.QUEUED,
                    )
                    if not is_new:
                        self.stats["duplicates"] += 1
                        continue
                except Exception as j_err:
                    self.stats["errors"] += 1
                    self.last_error = str(j_err)
                    logger.error(f"❌ [TG Pipeline] Refusing command '{ic.cmd_text}' due to journal persist error: {j_err}")
                    continue

            ic.enqueued_safety_epoch = self.safety_halt_epoch
            ic.enqueued_turbo_abort_epoch = self.turbo_abort_epoch
            if self._safety_q is None:
                await self._execute_one("inline", ic)
                continue
            if ic.policy.lane == CommandLane.CRITICAL_SAFETY:
                await self._safety_q.put(ic)
            elif ic.policy.lane == CommandLane.TURBO_PRIORITY:
                await self._turbo_q.put(ic)
            elif ic.policy.lane == CommandLane.CONTROL:
                await self._control_q.put(ic)
            else:
                await self._readonly_q.put(ic)

        # Emit at most one concise reconciliation digest per (token, chat_id)
        for (tok, cid), (digest_text, prio) in result.build_digest_by_chat().items():
            try:
                await self._notify_fn(tok, cid, digest_text, prio)
            except Exception as exc:
                logger.debug(f"Reconciliation digest notify note: {exc}")

        return result

    async def _worker_loop(self, lane_name: str, queue: asyncio.Queue) -> None:
        while True:
            try:
                ic: IncomingCommand = await queue.get()
                try:
                    await self._execute_one(lane_name, ic)
                finally:
                    queue.task_done()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.stats["errors"] += 1
                self.last_error = f"{lane_name}:{type(exc).__name__}"
                logger.error(f"Telegram pipeline worker '{lane_name}' error: {exc}")

    async def _execute_one(self, lane_name: str, ic: IncomingCommand) -> None:
        # 1. Re-check TTL immediately before execution (guards against event-loop stalls)
        age = max(0.0, time.time() - float(ic.message_date))
        if age > ic.policy.ttl_seconds:
            self.stats["expired"] += 1
            if self.journal is not None:
                try:
                    self.journal.transition(
                        token=ic.token, update_id=ic.update_id,
                        state=CommandJournalState.REJECTED,
                        result_summary="expired_pre_exec",
                        error=f"age={age:.1f}s > ttl={ic.policy.ttl_seconds:.0f}s",
                    )
                except Exception:
                    pass
            logger.warning(
                f"⏱ [TG Pipeline:{lane_name}] Dropped stale command '{ic.cmd_text}' "
                f"(age={age:.1f}s > ttl={ic.policy.ttl_seconds:.0f}s)."
            )
            await self._notify_fn(
                ic.token,
                ic.chat_id,
                f"⏱ *Command Expired:* `{ic.cmd_text}` was not executed (age `{age:.0f}s` > limit `{ic.policy.ttl_seconds:.0f}s`). Please resend fresh.",
                OutboundPriority.HIGH,
            )
            return

        # 2. Preemptive abort check if a safety halt or turbo abort fired while queued
        if ic.policy.risk_increasing:
            if self.safety_halt_epoch > ic.enqueued_safety_epoch:
                self.stats["aborted_inflight"] += 1
                if self.journal is not None:
                    try:
                        self.journal.transition(
                            token=ic.token, update_id=ic.update_id,
                            state=CommandJournalState.REJECTED,
                            result_summary="aborted_by_safety_halt",
                        )
                    except Exception:
                        pass
                logger.warning(f"🛑 [TG Pipeline:{lane_name}] Aborted '{ic.cmd_text}' — safety halt arrived while queued.")
                await self._notify_fn(
                    ic.token,
                    ic.chat_id,
                    f"🛑 *Command Aborted:* `{ic.cmd_text}` cancelled because a safety halt fired while it was queued.",
                    OutboundPriority.EXPRESS,
                )
                return
            if ic.policy.lane == CommandLane.TURBO_PRIORITY and self.turbo_abort_epoch > ic.enqueued_turbo_abort_epoch:
                self.stats["aborted_inflight"] += 1
                if self.journal is not None:
                    try:
                        self.journal.transition(
                            token=ic.token, update_id=ic.update_id,
                            state=CommandJournalState.REJECTED,
                            result_summary="aborted_by_turbo_abort",
                        )
                    except Exception:
                        pass
                logger.warning(f"🛑 [TG Pipeline:{lane_name}] Aborted turbo command '{ic.cmd_text}' — turbo abort fired while queued.")
                await self._notify_fn(
                    ic.token,
                    ic.chat_id,
                    f"🛑 *Turbo Command Aborted:* `{ic.cmd_text}` cancelled by safety/turbo abort.",
                    OutboundPriority.EXPRESS,
                )
                return

        # 3. Persist EXECUTING before running handler (crash during execution -> AMBIGUOUS_RESTART on reload)
        if self.journal is not None:
            try:
                self.journal.transition(
                    token=ic.token, update_id=ic.update_id,
                    state=CommandJournalState.EXECUTING,
                )
            except Exception as j_err:
                self.stats["errors"] += 1
                self.last_error = str(j_err)
                logger.error(f"❌ [TG Pipeline:{lane_name}] Refusing execution of '{ic.cmd_text}' — journal transition failed: {j_err}")
                return

        try:
            logger.info(
                f"📨 [TG:{ic.policy.lane.name}] Executing '{ic.cmd_text}' "
                f"(age={age:.1f}s, coalesced={ic.coalesced_count}, from={ic.chat_id})"
            )
            await self._execute_fn(ic)
            self.last_processed_update_id = max(int(self.last_processed_update_id or 0), int(ic.update_id))
            if self.journal is not None:
                try:
                    self.journal.transition(
                        token=ic.token, update_id=ic.update_id,
                        state=CommandJournalState.COMPLETED,
                        result_summary="ok",
                    )
                except Exception as j_err:
                    logger.error(f"❌ [TG Pipeline:{lane_name}] Failed marking COMPLETED in journal: {j_err}")
            if ic.policy.lane == CommandLane.CRITICAL_SAFETY:
                self.stats["executed_safety"] += 1
            elif ic.policy.lane == CommandLane.TURBO_PRIORITY:
                self.stats["executed_turbo"] += 1
            elif ic.policy.lane == CommandLane.CONTROL:
                self.stats["executed_control"] += 1
            else:
                self.stats["executed_readonly"] += 1
        except Exception as cmd_err:
            self.stats["errors"] += 1
            self.last_error = f"{ic.command}:{type(cmd_err).__name__}"
            if self.journal is not None:
                try:
                    self.journal.transition(
                        token=ic.token, update_id=ic.update_id,
                        state=CommandJournalState.FAILED,
                        error=f"{type(cmd_err).__name__}: {cmd_err}",
                    )
                except Exception:
                    pass
            logger.error(f"❌ [TG Pipeline:{lane_name}] Error executing '{ic.cmd_text}': {cmd_err}")
            err_prio = OutboundPriority.EXPRESS if ic.policy.lane in (CommandLane.CRITICAL_SAFETY, CommandLane.TURBO_PRIORITY) else OutboundPriority.HIGH
            await self._notify_fn(
                ic.token,
                ic.chat_id,
                f"❌ *Command Error:* Failed to execute `{ic.cmd_text}`: `{cmd_err}`",
                err_prio,
            )

    def get_status(self) -> Dict[str, Any]:
        alive_workers = sum(1 for t in self._workers if not t.done())
        return {
            "running": self.is_running(),
            "alive_workers": alive_workers,
            "total_workers": len(self._workers),
            "queue_depths": {
                "CRITICAL_SAFETY": self._safety_q.qsize() if self._safety_q else 0,
                "TURBO_PRIORITY": self._turbo_q.qsize() if self._turbo_q else 0,
                "CONTROL": self._control_q.qsize() if self._control_q else 0,
                "READ_ONLY": self._readonly_q.qsize() if self._readonly_q else 0,
            },
            "last_processed_update_id": self.last_processed_update_id,
            "last_error": self.last_error,
            "safety_halt_epoch": self.safety_halt_epoch,
            "turbo_abort_epoch": self.turbo_abort_epoch,
            "journal": self.journal.get_status() if self.journal is not None else None,
            "stats": dict(self.stats),
        }
