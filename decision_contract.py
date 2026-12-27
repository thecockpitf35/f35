#!/usr/bin/env python3
"""
decision_contract.py — Shared authoritative decision snapshot contract,
centralised freshness/fail-safe policy, consistency validator, and manual
operator acknowledgement validator for THE COCKPIT (F-35).

Pure Python 3.11+ stdlib only so betting_manager.py, dashboard_server.py,
live_telemetry_dash.py, chartpro995.py, and offline tests share ONE exact
definition without Flask, Dash, Plotly, pandas, NumPy, or YAML dependencies.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = "f35.decision.v1"

# Single authoritative freshness thresholds (seconds).
DEFAULT_SIGNAL_STALE_SECONDS = 20.0
DEFAULT_STATUS_STALE_SECONDS = 45.0
DEFAULT_ROUND_FEED_STALE_SECONDS = 90.0
DEFAULT_DECISION_TTL_SECONDS = 20.0

HEALTH_STATES = (
    "CONNECTING",
    "LIVE",
    "DEGRADED",
    "STALE",
    "OFFLINE",
    "RECOVERING",
)

LIFECYCLE_STATES = (
    "PROCESSING_PREVIOUS_ROUND",
    "EVALUATING_NEXT_ROUND",
    "DECISION_READY",
    "WAIT_BLOCKED",
)

AUTHORIZATION_STAGES = (
    "PROPOSAL",
    "INTELLIGENCE_RECOMMENDATION",
    "CAPITAL_AUTHORIZED",
    "FINAL_MANUAL_DIRECTIVE",
    "AUTO_EXECUTION",
    "BLOCKED",
)

ACTION_VALUES = ("BET", "WAIT", "STOP", "WIN", "LOSS", "FAILED_CLICK", "UNKNOWN_RECONCILE")

# Informational execution-mode tags that may appear in risk_restrictions
# without blocking simulated/valid BET directives.
INFORMATIONAL_RESTRICTIONS = (
    "dry_run_virtual_mode",
)

# Blocking safety restrictions shared as a single source of truth between
# betting_manager.py and decision_contract.py.
GLOBAL_BLOCKING_RESTRICTIONS = (
    "settlement_guard_frozen",
    "profit_target_locked",
    "stop_loss_locked",
    "session_inactive",
    "tail_lock_active",
    "system_mode_not_running",
    "cra_blocked",
    "cra_zero_max_stake",
    "panels_unavailable",
    "insufficient_capital",
)

PANEL1_BLOCKING_RESTRICTIONS = (
    "panel1_disabled",
    "p1_unknown_order_lock",
    "p1_adapter_unavailable",
    "p1_adapter_check_failed",
    "p1_adapter_not_ready",
    "p1_cra_blocked",
    "p1_cra_no_new_sequence",
    "p1_insufficient_capital",
    "p1_below_min_stake",
    "p1_panel_unavailable",
)

PANEL2_BLOCKING_RESTRICTIONS = (
    "panel2_disabled",
    "p2_unknown_order_lock",
    "p2_adapter_unavailable",
    "p2_adapter_check_failed",
    "p2_adapter_not_ready",
    "p2_cra_blocked",
    "p2_cra_denied",
    "p2_insufficient_capital",
    "p2_below_min_stake",
    "p2_panel_unavailable",
)

ALL_BLOCKING_RESTRICTIONS = frozenset(
    GLOBAL_BLOCKING_RESTRICTIONS + PANEL1_BLOCKING_RESTRICTIONS + PANEL2_BLOCKING_RESTRICTIONS
)


def classify_blocking_restrictions(
    risk_restrictions: Optional[List[str]],
) -> Dict[str, List[str]]:
    """Split risk_restrictions into global, P1-specific, and P2-specific blocking codes."""
    raw = [str(r).strip() for r in (risk_restrictions or []) if r and str(r).strip()]
    global_set = set(GLOBAL_BLOCKING_RESTRICTIONS)
    p1_set = set(PANEL1_BLOCKING_RESTRICTIONS)
    p2_set = set(PANEL2_BLOCKING_RESTRICTIONS)
    g_blocks: List[str] = []
    p1_blocks: List[str] = []
    p2_blocks: List[str] = []
    for code in raw:
        if code in global_set and code not in g_blocks:
            g_blocks.append(code)
            if code not in p1_blocks:
                p1_blocks.append(code)
            if code not in p2_blocks:
                p2_blocks.append(code)
        elif code in p1_set and code not in p1_blocks:
            p1_blocks.append(code)
        elif code in p2_set and code not in p2_blocks:
            p2_blocks.append(code)
    return {
        "global": g_blocks,
        "panel1": p1_blocks,
        "panel2": p2_blocks,
    }


def utc_now_iso(timespec: str = "milliseconds") -> str:
    return datetime.now(timezone.utc).isoformat(timespec=timespec)


def parse_ts_epoch(value: Any) -> Optional[float]:
    """Parse ISO-8601, compact YYYYMMDD_HHMMSS, or numeric epoch into UTC float seconds."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        if math.isfinite(float(value)) and float(value) > 0:
            return float(value)
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        norm = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y%m%d_%H%M%S"):
        try:
            dt = datetime.strptime(s[:26], fmt).replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            continue
    return None


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        f = float(value)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def normalize_directive_action(raw: Any) -> str:
    """Map engine action aliases onto a canonical directive label."""
    s = str(raw or "WAIT").strip().upper()
    if s in ACTION_VALUES:
        return s
    if s in ("STANDBY", "IDLE", "NONE", "HOLD", ""):
        return "WAIT"
    if s in ("ALLOW", "ALLOW_REDUCED"):
        return "BET"
    if s == "SHADOW_BET":
        return "WAIT"
    return "WAIT"


def compute_decision_integrity_hash(decision: Dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 prefix over the decision's core authority fields."""
    core = {
        "schema_version": decision.get("schema_version"),
        "decision_id": decision.get("decision_id"),
        "completed_round_number": decision.get("completed_round_number"),
        "target_round_number": decision.get("target_round_number"),
        "execution_mode": decision.get("execution_mode"),
        "authorization_stage": decision.get("authorization_stage"),
        "lifecycle_state": decision.get("lifecycle_state"),
        "panel1": {
            "action": (decision.get("panel1") or {}).get("action"),
            "approved_stake": (decision.get("panel1") or {}).get("approved_stake"),
            "target_multiplier": (decision.get("panel1") or {}).get("target_multiplier"),
            "step": (decision.get("panel1") or {}).get("step"),
            "authorized": (decision.get("panel1") or {}).get("authorized"),
        },
        "panel2": {
            "action": (decision.get("panel2") or {}).get("action"),
            "approved_stake": (decision.get("panel2") or {}).get("approved_stake"),
            "target_multiplier": (decision.get("panel2") or {}).get("target_multiplier"),
            "step": (decision.get("panel2") or {}).get("step"),
            "authorized": (decision.get("panel2") or {}).get("authorized"),
        },
        "risk_restrictions": list(decision.get("risk_restrictions") or []),
        "created_at_utc": decision.get("created_at_utc"),
        "expires_at_utc": decision.get("expires_at_utc"),
    }
    blob = json.dumps(core, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def build_authoritative_decision_snapshot(
    *,
    completed_round_number: int = 0,
    target_round_number: int = 0,
    last_crash_multiplier: Optional[float] = None,
    completed_at_utc: Optional[str] = None,
    crash_detected_epoch: Optional[float] = None,
    execution_mode: str = "DRY_RUN_VIRTUAL",
    dry_run: bool = True,
    auto_bet_enabled: bool = False,
    lifecycle_state: str = "DECISION_READY",
    authorization_stage: str = "FINAL_MANUAL_DIRECTIVE",
    panel1: Optional[Dict[str, Any]] = None,
    panel2: Optional[Dict[str, Any]] = None,
    hunter: Optional[Dict[str, Any]] = None,
    tm_policy: Optional[Dict[str, Any]] = None,
    strategy_recommendation: Optional[Dict[str, Any]] = None,
    capital_authorization: Optional[Dict[str, Any]] = None,
    risk_restrictions: Optional[List[str]] = None,
    decision_evidence: Optional[Dict[str, Any]] = None,
    shadow_status: Optional[Dict[str, Any]] = None,
    final_reason: str = "",
    source: str = "betting_manager",
    ttl_seconds: float = DEFAULT_DECISION_TTL_SECONDS,
    now_ts: Optional[float] = None,
    decision_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a versioned, timestamped, integrity-hashed authoritative decision snapshot."""
    ts = float(now_ts if now_ts is not None else time.time())
    eff_ttl = max(1.0, float(ttl_seconds or DEFAULT_DECISION_TTL_SECONDS))
    created_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    expires_dt = datetime.fromtimestamp(ts + eff_ttl, tz=timezone.utc)
    created_iso = created_dt.isoformat(timespec="milliseconds")
    expires_iso = expires_dt.isoformat(timespec="milliseconds")

    comp_r = max(0, _safe_int(completed_round_number, 0))
    targ_r = max(0, _safe_int(target_round_number, 0))
    if targ_r == 0 and comp_r > 0:
        targ_r = comp_r + 1

    lc = str(lifecycle_state or "DECISION_READY").upper()
    if lc not in LIFECYCLE_STATES:
        lc = "WAIT_BLOCKED"

    stage = str(authorization_stage or "FINAL_MANUAL_DIRECTIVE").upper()
    if stage not in AUTHORIZATION_STAGES:
        stage = "BLOCKED"

    p1_in = panel1 if isinstance(panel1, dict) else {}
    p2_in = panel2 if isinstance(panel2, dict) else {}
    h_in = hunter if isinstance(hunter, dict) else {}

    restrictions = [str(r) for r in (risk_restrictions or []) if r]
    # Deduplicate preserving order
    seen_r = set()
    restrictions_dedup: List[str] = []
    for r in restrictions:
        if r not in seen_r:
            seen_r.add(r)
            restrictions_dedup.append(r)

    classified_blocks = classify_blocking_restrictions(restrictions_dedup)
    p1_in_blocks = [str(b) for b in (p1_in.get("blocking_reasons") or []) if b]
    p2_in_blocks = [str(b) for b in (p2_in.get("blocking_reasons") or []) if b]
    p1_blocking = list(dict.fromkeys(classified_blocks["panel1"] + p1_in_blocks))
    p2_blocking = list(dict.fromkeys(classified_blocks["panel2"] + p2_in_blocks))

    p1_action = normalize_directive_action(p1_in.get("action"))
    p2_action = normalize_directive_action(p2_in.get("action"))
    p1_stake = round(max(0.0, _safe_float(p1_in.get("approved_stake", p1_in.get("stake")), 0.0)), 2)
    p2_stake = round(max(0.0, _safe_float(p2_in.get("approved_stake", p2_in.get("stake")), 0.0)), 2)

    p1_authorized = bool(p1_in.get("authorized", p1_action == "BET" and p1_stake > 0))
    p2_authorized = bool(p2_in.get("authorized", p2_action == "BET" and p2_stake > 0 and not p2_in.get("shadow_only", False)))

    # Enforce fail-safe: unauthorized BET or any applicable blocking restriction
    # CANNOT appear as an actionable BET in the authoritative decision contract.
    if p1_action == "BET" and (
        not p1_authorized
        or p1_stake <= 0
        or bool(p1_blocking)
        or lc in ("PROCESSING_PREVIOUS_ROUND", "EVALUATING_NEXT_ROUND", "WAIT_BLOCKED")
    ):
        p1_effective_action = "WAIT"
        if not p1_blocking and not p1_authorized:
            p1_blocking.append("p1_not_authorized")
    else:
        p1_effective_action = p1_action
    if p2_action == "BET" and (
        not p2_authorized
        or p2_stake <= 0
        or bool(p2_in.get("shadow_only", False))
        or bool(p2_blocking)
        or lc in ("PROCESSING_PREVIOUS_ROUND", "EVALUATING_NEXT_ROUND", "WAIT_BLOCKED")
    ):
        p2_effective_action = "WAIT"
        if not p2_blocking and not p2_authorized:
            p2_blocking.append("p2_not_authorized")
    else:
        p2_effective_action = p2_action

    p1_final_auth = bool(p1_authorized and p1_effective_action == "BET" and not p1_blocking)
    p2_final_auth = bool(p2_authorized and p2_effective_action == "BET" and not p2_blocking)

    # Reconcile lifecycle_state & authorization_stage with actual panel authorizations.
    if classified_blocks["global"]:
        lc = "WAIT_BLOCKED"
        stage = "BLOCKED"
    elif lc == "DECISION_READY" and not (p1_final_auth or p2_final_auth):
        lc = "WAIT_BLOCKED"
        if stage in ("FINAL_MANUAL_DIRECTIVE", "AUTO_EXECUTION"):
            stage = "BLOCKED"

    p1_reason = str(p1_in.get("reason") or "")
    if p1_action == "BET" and p1_effective_action == "WAIT" and p1_blocking:
        block_tag = f"Blocked: {', '.join(p1_blocking)}"
        p1_reason = f"{block_tag} | {p1_reason}" if p1_reason else block_tag

    p2_reason = str(p2_in.get("reason") or "")
    if p2_action == "BET" and p2_effective_action == "WAIT" and p2_blocking:
        block_tag = f"Blocked: {', '.join(p2_blocking)}"
        p2_reason = f"{block_tag} | {p2_reason}" if p2_reason else block_tag

    p1_obj = {
        "panel": 1,
        "action": p1_effective_action,
        "raw_action": p1_action,
        "approved_stake": p1_stake if p1_final_auth else 0.0,
        "proposed_stake": round(max(0.0, _safe_float(p1_in.get("proposed_stake", p1_stake), 0.0)), 2),
        "target_multiplier": round(max(1.0, _safe_float(p1_in.get("target_multiplier", p1_in.get("target")), 2.0)), 2),
        "step": max(0, _safe_int(p1_in.get("step"), 0)),
        "max_step": max(0, _safe_int(p1_in.get("max_step"), 0)),
        "state": str(p1_in.get("state") or p1_effective_action),
        "authorized": p1_final_auth,
        "shadow_only": bool(p1_in.get("shadow_only", False)),
        "blocking_reasons": p1_blocking,
        "reason": p1_reason,
    }

    p2_obj = {
        "panel": 2,
        "action": p2_effective_action,
        "raw_action": p2_action,
        "approved_stake": p2_stake if p2_final_auth else 0.0,
        "proposed_stake": round(max(0.0, _safe_float(p2_in.get("proposed_stake", p2_stake), 0.0)), 2),
        "target_multiplier": round(max(1.0, _safe_float(p2_in.get("target_multiplier", p2_in.get("target")), 2.0)), 2),
        "step": max(0, _safe_int(p2_in.get("step"), 0)),
        "max_step": max(0, _safe_int(p2_in.get("max_step"), 0)),
        "state": str(p2_in.get("state") or p2_effective_action),
        "authorized": p2_final_auth,
        "shadow_only": bool(p2_in.get("shadow_only", False)),
        "blocking_reasons": p2_blocking,
        "reason": p2_reason,
    }

    h_obj = {
        "panel": 3,
        "action": str(h_in.get("action") or "WAIT").upper(),
        "state": str(h_in.get("state") or "IDLE"),
        "tier": str(h_in.get("tier") or "A"),
        "stake": round(max(0.0, _safe_float(h_in.get("stake"), 0.0)), 2),
        "target_multiplier": round(max(1.0, _safe_float(h_in.get("target_multiplier", h_in.get("target")), 10.0)), 2),
        "score": round(_safe_float(h_in.get("score"), 0.0), 4),
        "shadow_only": bool(h_in.get("shadow_only", h_in.get("shadow", True))),
    }

    crash_to_pub_ms: Optional[float] = None
    if crash_detected_epoch is not None and crash_detected_epoch > 0:
        delta_ms = (ts - float(crash_detected_epoch)) * 1000.0
        if 0.0 <= delta_ms <= 600_000.0:
            crash_to_pub_ms = round(delta_ms, 1)

    if not decision_id:
        seed = f"{targ_r}|{comp_r}|{int(ts * 1000)}|{p1_obj['action']}|{p1_obj['approved_stake']}|{p2_obj['action']}|{p2_obj['approved_stake']}|{stage}"
        suffix = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
        decision_id = f"F35-R{targ_r}-{int(ts * 1000)}-{suffix}"

    eff_final_reason = str(final_reason or "")
    if classified_blocks["global"]:
        g_tag = f"Blocked by global safety lock(s): {', '.join(classified_blocks['global'])}"
        eff_final_reason = f"{g_tag} | {eff_final_reason}" if eff_final_reason else g_tag

    shadow_obj = dict(shadow_status or {})
    shadow_obj.setdefault("fusion_shadow_only", True)
    shadow_obj.setdefault("hunter_shadow_only", bool(h_obj["shadow_only"]))
    shadow_obj.setdefault("p2_shadow_only", bool(p2_obj["shadow_only"]))

    decision: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "decision_id": str(decision_id),
        "source": str(source),
        "execution_mode": "DRY_RUN_VIRTUAL" if dry_run else str(execution_mode or "LIVE_REAL"),
        "dry_run": bool(dry_run),
        "auto_bet_enabled": bool(auto_bet_enabled),
        "lifecycle_state": lc,
        "authorization_stage": stage,
        "completed_round_number": comp_r,
        "target_round_number": targ_r,
        "last_crash_multiplier": (
            round(float(last_crash_multiplier), 2)
            if last_crash_multiplier is not None and _safe_float(last_crash_multiplier, 0.0) > 0
            else None
        ),
        "completed_at_utc": completed_at_utc,
        "created_at_utc": created_iso,
        "published_at_utc": created_iso,
        "expires_at_utc": expires_iso,
        "ttl_seconds": round(eff_ttl, 1),
        "crash_to_publish_ms": crash_to_pub_ms,
        "panel1": p1_obj,
        "panel2": p2_obj,
        "hunter": h_obj,
        "tm_policy": dict(tm_policy or {}),
        "strategy_recommendation": dict(strategy_recommendation or {}),
        "capital_authorization": dict(capital_authorization or {}),
        "risk_restrictions": restrictions_dedup,
        "decision_evidence": dict(decision_evidence or {}),
        "shadow_status": shadow_obj,
        "final_reason": eff_final_reason,
    }
    decision["integrity_hash"] = compute_decision_integrity_hash(decision)
    return decision


def validate_decision_consistency(
    decision: Optional[Dict[str, Any]],
    *,
    status_data: Optional[Dict[str, Any]] = None,
    now_ts: Optional[float] = None,
    max_decision_age_seconds: float = DEFAULT_DECISION_TTL_SECONDS,
) -> Dict[str, Any]:
    """Validate schema integrity, round causality, expiry, and cross-file agreement."""
    now = float(now_ts if now_ts is not None else time.time())
    issues: List[str] = []

    if not isinstance(decision, dict) or not decision:
        return {
            "present": False,
            "consistent": False,
            "expired": True,
            "age_seconds": None,
            "issues": ["decision_snapshot_missing"],
        }

    if decision.get("schema_version") != SCHEMA_VERSION:
        issues.append(f"unexpected_schema_version:{decision.get('schema_version')}")

    dec_id = str(decision.get("decision_id") or "").strip()
    if not dec_id:
        issues.append("missing_decision_id")

    expected_hash = decision.get("integrity_hash")
    if expected_hash:
        actual_hash = compute_decision_integrity_hash(decision)
        if str(expected_hash) != actual_hash:
            issues.append("decision_integrity_hash_mismatch")

    comp_r = _safe_int(decision.get("completed_round_number"), 0)
    targ_r = _safe_int(decision.get("target_round_number"), 0)
    if comp_r > 0 and targ_r > 0 and targ_r <= comp_r:
        issues.append(f"invalid_round_causality:target={targ_r}<=completed={comp_r}")

    created_ts = parse_ts_epoch(decision.get("created_at_utc") or decision.get("published_at_utc"))
    expires_ts = parse_ts_epoch(decision.get("expires_at_utc"))
    age_sec: Optional[float] = None
    expired = False
    if created_ts is None:
        issues.append("missing_decision_timestamp")
        expired = True
    else:
        age_sec = round(max(0.0, now - created_ts), 2)
        if created_ts > now + 5.0:
            issues.append("decision_timestamp_in_future")
            expired = True
        if expires_ts is not None and now > expires_ts:
            expired = True
            issues.append(f"decision_expired:age={age_sec:.1f}s")
        elif age_sec > float(max_decision_age_seconds):
            expired = True
            issues.append(f"decision_age_exceeded:{age_sec:.1f}s>{max_decision_age_seconds:.1f}s")

    # Enforce hard safety-lock invariant inside decision snapshot itself
    classified_blocks = classify_blocking_restrictions(decision.get("risk_restrictions"))
    for p_key, p_lbl in (("panel1", "p1"), ("panel2", "p2")):
        p_obj = decision.get(p_key) if isinstance(decision.get(p_key), dict) else {}
        p_act = normalize_directive_action(p_obj.get("action"))
        p_stake = _safe_float(p_obj.get("approved_stake"), 0.0)
        p_auth = bool(p_obj.get("authorized", False))
        p_blocks = list(dict.fromkeys(
            classified_blocks[p_key] + [str(b) for b in (p_obj.get("blocking_reasons") or []) if b]
        ))
        if p_act == "BET" and p_blocks:
            issues.append(f"blocking_restriction_coexists_with_{p_lbl}_bet:{','.join(p_blocks)}")
        if p_stake > 0 and p_blocks:
            issues.append(f"blocking_restriction_coexists_with_{p_lbl}_stake:{','.join(p_blocks)}")
        if p_act == "BET" and not p_auth:
            issues.append(f"unauthorized_{p_lbl}_bet")
        if p_act == "BET" and p_stake <= 0:
            issues.append(f"zero_stake_{p_lbl}_bet")

    # Cross-check against betting_status.json if supplied
    if isinstance(status_data, dict) and status_data:
        st_dec = status_data.get("decision")
        if isinstance(st_dec, dict) and st_dec.get("decision_id"):
            st_dec_id = str(st_dec.get("decision_id")).strip()
            if dec_id and st_dec_id != dec_id:
                st_ts = parse_ts_epoch(st_dec.get("created_at_utc"))
                if st_ts is not None and created_ts is not None and abs(st_ts - created_ts) > 2.0:
                    issues.append(f"decision_id_mismatch:signal={dec_id}|status={st_dec_id}")
        if "dry_run" in status_data and "dry_run" in decision:
            if bool(status_data.get("dry_run")) != bool(decision.get("dry_run")):
                issues.append("execution_mode_mismatch_between_decision_and_status")
        st_last_sig = normalize_directive_action(status_data.get("last_signal"))
        dec_p1_act = normalize_directive_action((decision.get("panel1") or {}).get("action"))
        if st_last_sig == "WAIT" and dec_p1_act == "BET":
            # Status says WAIT while decision still proposes BET — fail closed!
            issues.append("contradictory_p1_directive:status=WAIT|decision=BET")

    return {
        "present": True,
        "consistent": len(issues) == 0,
        "expired": expired,
        "age_seconds": age_sec,
        "issues": issues,
    }


def evaluate_dashboard_freshness(
    *,
    data_source: str,
    status_age_seconds: Optional[float],
    signal_age_seconds: Optional[float],
    signal_stale_flag: bool,
    status_stale_flag: bool,
    cache_stale: bool = False,
    stale_reason: str = "",
    build_in_progress: bool = False,
    data_integrity: Optional[Dict[str, Any]] = None,
    decision: Optional[Dict[str, Any]] = None,
    status_data: Optional[Dict[str, Any]] = None,
    raw_p1_action: str = "WAIT",
    raw_p2_action: str = "WAIT",
    round_feed_age_seconds: Optional[float] = None,
    consecutive_errors: int = 0,
    recovering: bool = False,
    signal_stale_threshold: float = DEFAULT_SIGNAL_STALE_SECONDS,
    status_stale_threshold: float = DEFAULT_STATUS_STALE_SECONDS,
    round_feed_stale_threshold: float = DEFAULT_ROUND_FEED_STALE_SECONDS,
    decision_ttl_seconds: float = DEFAULT_DECISION_TTL_SECONDS,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Centralised freshness & fail-safe health evaluator shared across all dashboards.

    Guarantee: `actionable` is True ONLY when health_state == "LIVE" and EVERY
    mandatory source is present, fresh, valid, and consistent. Otherwise
    `effective_p1_action` and `effective_p2_action` are forced to "WAIT".
    """
    ds = str(data_source or "unknown").strip().lower()
    di = data_integrity if isinstance(data_integrity, dict) else {}
    di_status = str(di.get("status") or "unknown").strip().lower()

    blocking_reasons: List[str] = []
    warnings: List[str] = []

    # ── Mandatory sources ──
    status_ok = ds == "live" and not status_stale_flag and (
        status_age_seconds is None or float(status_age_seconds) <= status_stale_threshold
    )
    if ds in ("building", "connecting"):
        blocking_reasons.append("Telemetry backend is still initializing.")
    elif ds in ("no_status_file", "offline"):
        blocking_reasons.append("Engine status file is unavailable (offline).")
    elif ds == "status_unreadable":
        blocking_reasons.append("Engine status file could not be read.")
    elif ds == "live_stale" or status_stale_flag:
        age_lbl = f"{status_age_seconds:.1f}s" if status_age_seconds is not None else "unknown age"
        blocking_reasons.append(f"Engine status is stale ({age_lbl} > {status_stale_threshold:.0f}s).")
    elif status_age_seconds is not None and float(status_age_seconds) > status_stale_threshold:
        blocking_reasons.append(f"Engine status age {status_age_seconds:.1f}s exceeds {status_stale_threshold:.0f}s limit.")

    signal_ok = not signal_stale_flag and (
        signal_age_seconds is not None and float(signal_age_seconds) <= signal_stale_threshold
    )
    if signal_stale_flag or signal_age_seconds is None:
        age_lbl = f"{signal_age_seconds:.1f}s" if signal_age_seconds is not None else "missing"
        blocking_reasons.append(f"Signal feed is stale or missing ({age_lbl}; limit {signal_stale_threshold:.0f}s).")
    elif float(signal_age_seconds) > signal_stale_threshold:
        blocking_reasons.append(f"Signal age {signal_age_seconds:.1f}s exceeds {signal_stale_threshold:.0f}s limit.")

    cache_ok = not cache_stale
    if cache_stale:
        blocking_reasons.append(f"Dashboard state cache is stale ({stale_reason or 'cache_stale'}).")

    integrity_ok = di_status not in ("unavailable", "error", "corrupt", "degraded", "indexing")
    if di_status in ("unavailable", "error", "corrupt"):
        blocking_reasons.append(f"Round data integrity is {di_status}.")
    elif di_status == "degraded":
        blocking_reasons.append("Round data integrity is degraded (DB/JSONL mismatch or fault).")
    elif di_status == "indexing":
        blocking_reasons.append("Round data integrity check is still initializing.")
    elif di_status == "unknown":
        warnings.append("Round data integrity status has not been reported.")

    if round_feed_age_seconds is not None and float(round_feed_age_seconds) > round_feed_stale_threshold:
        blocking_reasons.append(
            f"Round feed has no recent crash ({round_feed_age_seconds:.1f}s > {round_feed_stale_threshold:.0f}s)."
        )

    dec_check = validate_decision_consistency(
        decision,
        status_data=status_data,
        now_ts=now_ts,
        max_decision_age_seconds=decision_ttl_seconds,
    )
    decision_ok = bool(dec_check["present"] and dec_check["consistent"] and not dec_check["expired"])
    if not dec_check["present"]:
        # Legacy compatibility warning if live status exists without v1 decision object — still fail closed on BET!
        blocking_reasons.append("Authoritative decision snapshot is missing; waiting for versioned decision.")
    else:
        for issue in dec_check["issues"]:
            blocking_reasons.append(f"Decision contract issue: {issue}.")

    global_safety_blocks: List[str] = []
    p1_panel_blocks: List[str] = []
    p2_panel_blocks: List[str] = []

    if isinstance(decision, dict):
        dec_cls = classify_blocking_restrictions(decision.get("risk_restrictions"))
        for code in dec_cls["global"]:
            if code not in global_safety_blocks:
                global_safety_blocks.append(code)
                blocking_reasons.append(f"Global safety lock active: {code}.")
        for code in dec_cls["panel1"]:
            if code not in dec_cls["global"] and code not in p1_panel_blocks:
                p1_panel_blocks.append(code)
        for code in dec_cls["panel2"]:
            if code not in dec_cls["global"] and code not in p2_panel_blocks:
                p2_panel_blocks.append(code)
        p1_dec_blocks = (decision.get("panel1") or {}).get("blocking_reasons") if isinstance(decision.get("panel1"), dict) else None
        p2_dec_blocks = (decision.get("panel2") or {}).get("blocking_reasons") if isinstance(decision.get("panel2"), dict) else None
        for code in (p1_dec_blocks or []):
            s = str(code)
            if s and s not in global_safety_blocks and s not in p1_panel_blocks:
                p1_panel_blocks.append(s)
        for code in (p2_dec_blocks or []):
            s = str(code)
            if s and s not in global_safety_blocks and s not in p2_panel_blocks:
                p2_panel_blocks.append(s)

    if isinstance(status_data, dict):
        sg = status_data.get("settlement_guard")
        if isinstance(sg, dict) and sg.get("frozen") and sg.get("enabled", True):
            if "settlement_guard_frozen" not in global_safety_blocks:
                global_safety_blocks.append("settlement_guard_frozen")
            blocking_reasons.append("Settlement guard is frozen pending reconciliation.")
        strat = status_data.get("strategy") if isinstance(status_data.get("strategy"), dict) else {}
        if strat.get("is_profit_target_locked"):
            if "profit_target_locked" not in global_safety_blocks:
                global_safety_blocks.append("profit_target_locked")
            blocking_reasons.append("Profit target lock is active.")
        if strat.get("is_stop_loss_locked"):
            if "stop_loss_locked" not in global_safety_blocks:
                global_safety_blocks.append("stop_loss_locked")
            blocking_reasons.append("Stop-loss lock is active.")
        if "session_active" in strat and strat.get("session_active") is False:
            if "session_inactive" not in global_safety_blocks:
                global_safety_blocks.append("session_inactive")
            blocking_reasons.append("Trading session is inactive.")
        tl_st = status_data.get("tail_lock")
        if isinstance(tl_st, dict) and tl_st.get("active"):
            if "tail_lock_active" not in global_safety_blocks:
                global_safety_blocks.append("tail_lock_active")
            blocking_reasons.append("Tail-risk lock is active.")
        ctrl = status_data.get("control") if isinstance(status_data.get("control"), dict) else {}
        if "panel1_enabled" in ctrl and ctrl.get("panel1_enabled") is False:
            if "panel1_disabled" not in p1_panel_blocks:
                p1_panel_blocks.append("panel1_disabled")
        if "panel2_enabled" in ctrl and ctrl.get("panel2_enabled") is False:
            if "panel2_disabled" not in p2_panel_blocks:
                p2_panel_blocks.append("panel2_disabled")
        cra = status_data.get("capital_risk_authority")
        if cra is None and ds == "live":
            warnings.append("Capital Risk Authority decision payload is unavailable.")
        elif isinstance(cra, dict) and not bool(cra.get("shadow_mode", False)):
            cra_act = str(cra.get("action") or "").upper()
            if cra_act in ("STOP", "FREEZE", "BLOCK", "DENY", "HOLD"):
                if "cra_blocked" not in global_safety_blocks:
                    global_safety_blocks.append("cra_blocked")
                blocking_reasons.append(f"Capital Risk Authority blocked wagering ({cra_act}).")
            elif cra.get("max_stake") is not None and _safe_float(cra.get("max_stake"), 0.0) <= 0:
                if "cra_zero_max_stake" not in global_safety_blocks:
                    global_safety_blocks.append("cra_zero_max_stake")
                blocking_reasons.append("Capital Risk Authority max_stake is 0.00.")

    # Check lifecycle readiness if decision is present
    lifecycle_state = "WAIT_BLOCKED"
    if isinstance(decision, dict) and decision.get("lifecycle_state") in LIFECYCLE_STATES:
        lifecycle_state = str(decision["lifecycle_state"])
        if lifecycle_state in ("PROCESSING_PREVIOUS_ROUND", "EVALUATING_NEXT_ROUND"):
            blocking_reasons.append(f"Round evaluation in progress ({lifecycle_state}).")
        elif lifecycle_state == "WAIT_BLOCKED":
            reason = str(decision.get("final_reason") or "").strip()
            blocking_reasons.append(reason or "Decision is WAIT / BLOCKED by engine safety policy.")
    elif not blocking_reasons:
        lifecycle_state = "DECISION_READY"

    if global_safety_blocks:
        lifecycle_state = "WAIT_BLOCKED"

    # ── Determine canonical health state ──
    if ds in ("building", "connecting") or (build_in_progress and not status_ok):
        health_state = "CONNECTING"
    elif ds in ("no_status_file", "offline") or (consecutive_errors >= 3):
        health_state = "OFFLINE"
    elif recovering:
        health_state = "RECOVERING"
    elif ds == "status_unreadable" or not integrity_ok or (dec_check["present"] and not dec_check["consistent"] and not dec_check["expired"]):
        health_state = "DEGRADED"
    elif not status_ok or not signal_ok or cache_stale or (dec_check["present"] and dec_check["expired"]):
        health_state = "STALE"
    elif not dec_check["present"]:
        health_state = "DEGRADED"
    else:
        health_state = "LIVE"

    base_actionable = bool(
        health_state == "LIVE"
        and status_ok
        and signal_ok
        and cache_ok
        and integrity_ok
        and decision_ok
        and lifecycle_state == "DECISION_READY"
        and len(blocking_reasons) == 0
        and len(global_safety_blocks) == 0
    )

    norm_p1 = normalize_directive_action(raw_p1_action)
    norm_p2 = normalize_directive_action(raw_p2_action)
    p1_dec_auth = bool((decision.get("panel1") or {}).get("authorized", norm_p1 == "BET")) if isinstance(decision, dict) else (norm_p1 == "BET")
    p2_dec_auth = bool((decision.get("panel2") or {}).get("authorized", norm_p2 == "BET")) if isinstance(decision, dict) else (norm_p2 == "BET")
    p1_dec_stake = _safe_float((decision.get("panel1") or {}).get("approved_stake"), 0.0) if isinstance(decision, dict) else 0.0
    p2_dec_stake = _safe_float((decision.get("panel2") or {}).get("approved_stake"), 0.0) if isinstance(decision, dict) else 0.0

    p1_blocked_list = list(dict.fromkeys(global_safety_blocks + p1_panel_blocks))
    p2_blocked_list = list(dict.fromkeys(global_safety_blocks + p2_panel_blocks))

    p1_actionable = bool(base_actionable and not p1_blocked_list and norm_p1 == "BET" and p1_dec_auth and (p1_dec_stake > 0 if isinstance(decision, dict) else True))
    p2_actionable = bool(base_actionable and not p2_blocked_list and norm_p2 == "BET" and p2_dec_auth and (p2_dec_stake > 0 if isinstance(decision, dict) else True))

    eff_p1 = "BET" if p1_actionable else ("WAIT" if norm_p1 == "BET" else (norm_p1 if base_actionable and not global_safety_blocks else "WAIT"))
    eff_p2 = "BET" if p2_actionable else ("WAIT" if norm_p2 == "BET" else (norm_p2 if base_actionable and not global_safety_blocks else "WAIT"))
    actionable = bool(base_actionable and (p1_actionable or p2_actionable))

    # Advisory sources never independently block or authorize BETs.
    status_dict = status_data if isinstance(status_data, dict) else {}
    fusion_obj = status_dict.get("fusion") if isinstance(status_dict.get("fusion"), dict) else {}
    hunter_obj = status_dict.get("hunter") if isinstance(status_dict.get("hunter"), dict) else {}
    tl_obj = status_dict.get("tail_lock") if isinstance(status_dict.get("tail_lock"), dict) else {}
    advisory_sources = {
        "fusion": {
            "available": bool(fusion_obj),
            "shadow_only": bool(fusion_obj.get("operating_mode", "SHADOW") != "LIVE" or fusion_obj.get("shadow_mode", True)),
            "mandatory": False,
        },
        "hunter": {
            "available": bool(hunter_obj),
            "shadow_only": bool(hunter_obj.get("shadow", True)),
            "mandatory": False,
        },
        "tail_lock": {
            "available": bool(tl_obj),
            "active": bool(tl_obj.get("active", False)),
            "mandatory": False,
        },
    }

    mandatory_sources = {
        "status_file": {
            "ok": status_ok,
            "age_seconds": status_age_seconds,
            "threshold_seconds": status_stale_threshold,
            "source": ds,
            "mandatory": True,
        },
        "signal_file": {
            "ok": signal_ok,
            "age_seconds": signal_age_seconds,
            "threshold_seconds": signal_stale_threshold,
            "stale_flag": bool(signal_stale_flag),
            "mandatory": True,
        },
        "decision_contract": {
            "ok": decision_ok,
            "present": bool(dec_check["present"]),
            "consistent": bool(dec_check["consistent"]),
            "expired": bool(dec_check["expired"]),
            "age_seconds": dec_check["age_seconds"],
            "issues": list(dec_check["issues"]),
            "mandatory": True,
        },
        "round_feed_integrity": {
            "ok": integrity_ok,
            "status": di_status,
            "parity_status": str(di.get("parity_status") or "unknown"),
            "mandatory": True,
        },
        "state_cache": {
            "ok": cache_ok,
            "stale": bool(cache_stale),
            "reason": str(stale_reason or ""),
            "mandatory": True,
        },
    }

    return {
        "health_state": health_state,
        "lifecycle_state": lifecycle_state,
        "actionable": actionable,
        "p1_actionable": p1_actionable,
        "p2_actionable": p2_actionable,
        "effective_p1_action": eff_p1,
        "effective_p2_action": eff_p2,
        "p1_blocking_reasons": p1_blocked_list,
        "p2_blocking_reasons": p2_blocked_list,
        "global_safety_blocks": global_safety_blocks,
        "blocking_reasons": blocking_reasons,
        "warnings": warnings,
        "thresholds": {
            "signal_stale_seconds": float(signal_stale_threshold),
            "status_stale_seconds": float(status_stale_threshold),
            "round_feed_stale_seconds": float(round_feed_stale_threshold),
            "decision_ttl_seconds": float(decision_ttl_seconds),
        },
        "mandatory_sources": mandatory_sources,
        "advisory_sources": advisory_sources,
    }


def validate_and_build_ack_record(
    payload: Dict[str, Any],
    *,
    current_decision: Optional[Dict[str, Any]],
    freshness: Optional[Dict[str, Any]],
    operator: str = "anonymous",
    operator_role: str = "user",
    observer_ip: str = "",
    require_actionable: bool = True,
    now_ts: Optional[float] = None,
) -> Tuple[bool, Dict[str, Any], int]:
    """
    Validate a manual operator acknowledgement against the authoritative decision.
    Returns (ok, record_or_error_dict, http_status).
    Never falsely labels an operator click as a verified broker/ledger placement.
    """
    if not isinstance(payload, dict):
        return False, {"status": "error", "error": "Invalid acknowledgement JSON payload."}, 400

    panel = _safe_int(payload.get("panel"), 0)
    if panel not in (1, 2):
        return False, {"status": "error", "error": "panel must be 1 or 2."}, 400

    dec_id = str(payload.get("decision_id") or "").strip()
    target_round = _safe_int(payload.get("target_round", payload.get("round_number")), 0)
    if target_round <= 0:
        return False, {"status": "error", "error": "target_round (or round_number) must be a positive integer."}, 400

    approved_stake_raw = payload.get("approved_stake")
    approved_stake = _safe_float(approved_stake_raw, -1.0) if approved_stake_raw is not None else -1.0
    actual_stake_val: Optional[float] = None
    if payload.get("actual_stake") is not None and str(payload.get("actual_stake")).strip() != "":
        try:
            cand = float(payload["actual_stake"])
            if not math.isfinite(cand) or cand < 0:
                raise ValueError("negative or non-finite")
            actual_stake_val = round(cand, 2)
        except (TypeError, ValueError):
            return False, {"status": "error", "error": "actual_stake must be a non-negative finite number."}, 400

    target_mult = _safe_float(payload.get("target_multiplier", payload.get("target")), 2.0)
    if target_mult < 1.0:
        return False, {"status": "error", "error": "target_multiplier must be >= 1.00."}, 400

    panel_key = f"panel{panel}"
    cur_dec = current_decision if isinstance(current_decision, dict) else {}
    cur_dec_id = str(cur_dec.get("decision_id") or "").strip()
    cur_panel = cur_dec.get(panel_key) if isinstance(cur_dec.get(panel_key), dict) else {}
    cur_panel_act = normalize_directive_action(cur_panel.get("action"))
    cur_approved_stake = round(_safe_float(cur_panel.get("approved_stake"), 0.0), 2)
    cur_target_round = _safe_int(cur_dec.get("target_round_number"), 0)

    fr = freshness if isinstance(freshness, dict) else {}
    if require_actionable:
        if not bool(fr.get("actionable", False)):
            reasons = "; ".join(fr.get("blocking_reasons") or ["Telemetry is not actionable."])
            return False, {
                "status": "rejected",
                "error": f"Cannot acknowledge Panel {panel}: directive is not actionable ({reasons}).",
                "health_state": fr.get("health_state", "UNKNOWN"),
            }, 409
        if not dec_id:
            return False, {
                "status": "rejected",
                "error": "decision_id is required to acknowledge an actionable directive.",
            }, 400
        if cur_dec_id and dec_id != cur_dec_id:
            return False, {
                "status": "rejected",
                "error": f"Stale decision_id ({dec_id}); current authoritative decision is {cur_dec_id}.",
                "current_decision_id": cur_dec_id,
            }, 409
        if cur_target_round > 0 and target_round != cur_target_round:
            return False, {
                "status": "rejected",
                "error": f"target_round mismatch ({target_round} != authoritative {cur_target_round}).",
            }, 409
        if cur_panel_act != "BET":
            return False, {
                "status": "rejected",
                "error": f"Panel {panel} directive is {cur_panel_act}, not BET.",
            }, 409
        panel_act_flag = f"p{panel}_actionable"
        if panel_act_flag in fr and not bool(fr.get(panel_act_flag)):
            p_reasons = "; ".join(fr.get(f"p{panel}_blocking_reasons") or fr.get("blocking_reasons") or [f"Panel {panel} is blocked."])
            return False, {
                "status": "rejected",
                "error": f"Cannot acknowledge Panel {panel}: panel is not actionable ({p_reasons}).",
                "health_state": fr.get("health_state", "UNKNOWN"),
            }, 409
        cur_blocks = classify_blocking_restrictions(cur_dec.get("risk_restrictions"))[panel_key]
        cur_panel_blocks = [str(b) for b in (cur_panel.get("blocking_reasons") or []) if b]
        all_p_blocks = list(dict.fromkeys(cur_blocks + cur_panel_blocks))
        if all_p_blocks:
            return False, {
                "status": "rejected",
                "error": f"Cannot acknowledge Panel {panel}: blocking safety restriction(s) active ({', '.join(all_p_blocks)}).",
            }, 409

    final_approved_stake = round(cur_approved_stake if cur_approved_stake > 0 else max(0.0, approved_stake), 2)
    ts = float(now_ts if now_ts is not None else time.time())
    ack_iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="milliseconds")
    ack_id = hashlib.sha256(f"{dec_id}|{panel}|{target_round}|{operator}|{int(ts*1000)}".encode("utf-8")).hexdigest()[:12]

    record = {
        "ack_id": f"ACK-{ack_id}",
        "status": "acknowledged",
        "decision_id": dec_id or cur_dec_id or None,
        "target_round": target_round,
        "round_number": target_round,
        "panel": panel,
        "panel_action": cur_panel_act or "BET",
        "approved_stake": final_approved_stake,
        "actual_stake": actual_stake_val,
        "target_multiplier": round(target_mult, 2),
        "acknowledged_at_utc": ack_iso,
        "ack_timestamp": ack_iso,
        "operator": str(operator or "anonymous"),
        "operator_role": str(operator_role or "user"),
        "observer_ip": str(observer_ip or ""),
        "verification_status": "operator_reported",
        "execution_mode": str(cur_dec.get("execution_mode") or "UNKNOWN"),
        "note": "Operator reported manual placement. Not verified by broker/ledger settlement.",
    }
    return True, record, 200


def format_agm_preview_banner(raw_signal: str, raw_stake: float, *, stale: bool = False) -> Dict[str, Any]:
    """Ensure AGM Analytics forecasts are explicitly labeled as analytical previews, never wagering directives."""
    act = normalize_directive_action(raw_signal)
    return {
        "label": "ANALYTICAL PREVIEW — NOT A WAGER DIRECTIVE",
        "preview_signal": "WAIT (STALE)" if stale else act,
        "preview_stake": 0.0 if stale or act != "BET" else round(max(0.0, _safe_float(raw_stake, 0.0)), 2),
        "authoritative_source": "F-35 Tactical Cockpit (decision_id verified)",
        "stale": bool(stale),
    }
