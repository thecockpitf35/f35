from pathlib import Path
#!/usr/bin/env python3
# =============================================================================
#  AUTOMATED BETTING MANAGER  –  STANDALONE PRODUCTION-GRADE EXECUTIVE MODULE
# =============================================================================

import asyncio
import logging
import math
import os
import sys
import json
import csv
import time
import urllib.request
import urllib.parse
import re
import random
from runtime_paths import config_path, data_dir, effective_config_hash, load_runtime_config, nro_checkpoint_path, resolve_path, rounds_path

from governor_state import (
    ObservationState,
    OpportunityDecision,
    RiskBudget,
    OpportunityQuality,
    RiskPermission,
    CapitalPermission,
    SequenceAccountingResolver,
    FiniteSampleStateVector
)
from rolling_metrics import RollingMetricsEngine
from oscillation_engine import OscillationEngine
from opportunity_engine import OpportunityEngine
from overload_detector import GammaOverloadDetector
from regime_persistence import RegimePersistence
from session_cooldown import SessionCooldown
from profit_cushion import ProfitCushion
from capital_reservation import CapitalReservation
from regime_t_targets import RegimeTTargets
from stake_policy import finalise_stake_int, floor_kes_int
from execution_adapter import ExecutionAdapter, OrderState, verify_exact_dom_stake
from capital_authorization import CRADowngradePolicy, CapitalAuthorizationService
from bet_lifecycle_ledger import BetLifecycleLedger, LifecycleStatus
from round_event_processor import RoundEventProcessor, build_event_id as _build_round_event_id
from boxcar_recovery_engine import BoxcarRecoveryEngine
from heavy_tail_engine import HeavyTailEngine
from pbdrm_shadow_engine import PBDRMShadowEngine
from system_health_monitor import DiagnosticSeverity, SystemHealthMonitor
try:
    from decision_contract import (
        DEFAULT_DECISION_TTL_SECONDS,
        build_authoritative_decision_snapshot as _build_decision_snapshot,
    )
except ImportError:
    DEFAULT_DECISION_TTL_SECONDS = 20.0
    _build_decision_snapshot = None
try:
    import yaml
except ImportError:
    class _SimpleYamlFallback:
        @staticmethod
        def safe_load(f_or_s):
            content = f_or_s.read() if hasattr(f_or_s, "read") else str(f_or_s)
            try:
                return json.loads(content)
            except Exception:
                lines = [line.rstrip() for line in content.splitlines() if line.strip() and not line.strip().startswith("#")]
                root = {}
                stack = [(-1, root)]
                for line in lines:
                    indent = len(line) - len(line.lstrip())
                    stmt = line.split("#")[0].strip()
                    if not stmt:
                        continue
                    while len(stack) > 1 and stack[-1][0] >= indent:
                        stack.pop()
                    curr = stack[-1][1]
                    if ":" in stmt:
                        k, v = stmt.split(":", 1)
                        k, v = k.strip(), v.strip()
                        if not v:
                            new_d = {}
                            curr[k] = new_d
                            stack.append((indent, new_d))
                        else:
                            if v.startswith("[") and v.endswith("]"):
                                try:
                                    val = json.loads(v)
                                except Exception:
                                    val = [item.strip().strip("\"'") for item in v[1:-1].split(",") if item.strip()]
                            elif v.lower() == "true": val = True
                            elif v.lower() == "false": val = False
                            elif v.lower() in ("null", "~", "none"): val = None
                            elif v.isdigit() or (v.startswith("-") and v[1:].isdigit()): val = int(v)
                            else:
                                try: val = float(v)
                                except ValueError: val = v.strip("\"'")
                            curr[k] = val
                return root
        @staticmethod
        def safe_dump(data, f, default_flow_style=False):
            json.dump(data, f, indent=2)
    yaml = _SimpleYamlFallback()
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Tuple, Any, Union
from decimal import Decimal
import db_manager
from depth_win_tracker import DepthWinTracker
from pattern_sequence_tracker import SequencePatternTracker, crash_to_class
from martingale_step_chaos_classifier import MartingaleStepChaosClassifier
from cold_prehit_monitor import ColdPreHitMonitor
from config_manager import preserve_update_yaml, update_config_file_preserving_format
from final_stake_injector import FinalStakeInjector, InjectorState
from iid_evidence_engine import IIDStreakEvidenceEngine
from sequence_hazard_engine import SequenceHazardEngine
from capital_trajectory_analyzer import CapitalTrajectoryAnalyzer
from capital_risk_authority import (
    CapitalRiskAuthority,
    CapitalAction,
    RiskLevel,
    CapitalRiskDecision,
    DecisionSnapshot,
)
# Phase 0–3 intelligence stack (additive — never replaces AGM/CRA)
try:
    from spell_engine import SpellEngine
except Exception:
    SpellEngine = None  # type: ignore
try:
    from module_fusion import ModuleFusion, GapMarkovTracker, TailRenewalTracker
except Exception:
    ModuleFusion = None  # type: ignore
    GapMarkovTracker = None  # type: ignore
    TailRenewalTracker = None  # type: ignore
try:
    from online_calibrator import OnlineCalibrator
except Exception:
    OnlineCalibrator = None  # type: ignore
try:
    from prediction_ledger import PredictionKey, PredictionLedger, RoundContext, freeze_prediction
except Exception:
    PredictionKey = None  # type: ignore
    PredictionLedger = None  # type: ignore
    RoundContext = None  # type: ignore
    freeze_prediction = None  # type: ignore
try:
    from intelligence_policy import (
        AuthoritativeTMPolicy,
        IntelligencePolicy,
        TMProposal,
        decision_fusion_packet,
        live_execution_gate,
        startup_gate,
    )
except Exception:
    AuthoritativeTMPolicy = None  # type: ignore
    IntelligencePolicy = None  # type: ignore
    TMProposal = None  # type: ignore
    decision_fusion_packet = None  # type: ignore
    live_execution_gate = None  # type: ignore
    startup_gate = None  # type: ignore
try:
    from config_validator import validate_config as _validate_runtime_config
except Exception:
    _validate_runtime_config = None  # type: ignore
try:
    from runtime_paths import status_path as _rp_status_path
except Exception:
    _rp_status_path = None  # type: ignore


# SHTC — Signal–Hit Timing Calibrator (additive soft HOLD/ADVANCE)
try:
    from signal_hit_timing import get_shtc
    _BM_SHTC = get_shtc({"shadow_mode": True, "enabled": True})
except Exception:
    _BM_SHTC = None

logger = logging.getLogger("AviatorBettingManager")
_file_lock = threading.Lock()

def safe_atomic_write(filepath: str, data, is_json: bool = False, is_yaml: bool = False):
    """
    Writes data atomically by writing to a unique temporary file in the same directory
    and then renaming it to the target file. Wrapped in a thread-safe Lock with Windows retry
    and fallback handling to prevent [WinError 5] Access is denied / sharing violations.
    Preserves all comments, docstrings, formatting, and key order when writing YAML.
    """
    dir_name = os.path.dirname(filepath) or "."
    try:
        os.makedirs(dir_name, exist_ok=True)
    except Exception:
        pass
    unique_suffix = f"{os.getpid()}_{threading.get_ident()}_{time.time_ns()}"
    temp_filepath = os.path.join(dir_name, f".{os.path.basename(filepath)}.{unique_suffix}.tmp")
    yaml_content = None
    try:
        with _file_lock:
            with open(temp_filepath, "w", encoding="utf-8") as f:
                if is_json:
                    json.dump(data, f, indent=4, ensure_ascii=False)
                elif is_yaml:
                    if os.path.exists(filepath):
                        try:
                            with open(filepath, "r", encoding="utf-8") as rf:
                                orig_yaml = rf.read()
                            yaml_content = preserve_update_yaml(orig_yaml, data)
                            f.write(yaml_content)
                        except Exception:
                            yaml.safe_dump(data, f, default_flow_style=False)
                    else:
                        yaml.safe_dump(data, f, default_flow_style=False)
                else:
                    f.write(str(data))
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass

            # Atomic replace with retry mechanism (crucial on Windows where readers cause transient WinError 5)
            replaced = False
            last_err = None
            for attempt in range(12):
                try:
                    os.replace(temp_filepath, filepath)
                    replaced = True
                    break
                except (PermissionError, OSError) as pe:
                    last_err = pe
                    time.sleep(0.03 * (1.5 ** attempt))

            if not replaced:
                # Direct overwrite fallback if atomic rename was blocked by Windows reader lock
                for fb_attempt in range(5):
                    try:
                        if is_json:
                            with open(filepath, "w", encoding="utf-8") as f:
                                json.dump(data, f, indent=4, ensure_ascii=False)
                        elif is_yaml:
                            with open(filepath, "w", encoding="utf-8") as f:
                                if yaml_content is not None:
                                    f.write(yaml_content)
                                else:
                                    yaml.safe_dump(data, f, default_flow_style=False)
                        else:
                            with open(filepath, "w", encoding="utf-8") as f:
                                f.write(str(data))
                        replaced = True
                        break
                    except (PermissionError, OSError) as fb_err:
                        last_err = fb_err
                        time.sleep(0.04 * (fb_attempt + 1))

                if not replaced and last_err:
                    logger.warning(f"⚠️ [safe_atomic_write] All replace and direct write retries failed for {filepath}: {last_err}")
                    raise last_err
    finally:
        # Clean up temp file safely
        if os.path.exists(temp_filepath):
            try:
                os.remove(temp_filepath)
            except Exception:
                pass

async def async_safe_atomic_write(filepath: str, data, is_json: bool = False, is_yaml: bool = False):
    """Asynchronously writes data to a file without blocking the asyncio event loop or crashing background tasks."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(None, safe_atomic_write, filepath, data, is_json, is_yaml)
    except Exception as e:
        logger.warning(f"⚠️ [Safe Atomic Write Warning] Could not asynchronously persist {filepath}: {e}")

def get_process_memory_mb() -> float:
    """
    Returns current process Resident Set Size (RSS) memory in Megabytes.
    Uses /proc/self/status on Linux, falling back to resource.getrusage.
    """
    try:
        if os.path.exists("/proc/self/status"):
            with open("/proc/self/status", "r") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            return round(float(parts[1]) / 1024.0, 2)
        import resource
        rusage = resource.getrusage(resource.RUSAGE_SELF)
        if sys.platform.startswith("darwin"):
            return round(rusage.ru_maxrss / (1024.0 * 1024.0), 2)
        return round(rusage.ru_maxrss / 1024.0, 2)
    except Exception:
        return 0.0

class HealthServer:
    """
    Lightweight asynchronous HTTP server for external monitoring and system health auditing.
    Responds to GET /health or GET / with structured JSON telemetry.
    """
    def __init__(self, host: str, port: int, status_provider_fn):
        self.host = host
        self.port = port
        self.status_provider_fn = status_provider_fn
        self.server = None

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not request_line:
                writer.close()
                await writer.wait_closed()
                return
            
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                if not line or line in (b"\r\n", b"\n", b""):
                    break
            
            try:
                data = self.status_provider_fn()
                if asyncio.iscoroutine(data):
                    data = await data
                payload = json.dumps(data, indent=2).encode("utf-8")
                status_code = "200 OK"
            except Exception as e:
                payload = json.dumps({"status": "error", "error": str(e)}).encode("utf-8")
                status_code = "500 Internal Server Error"
            
            headers = (
                f"HTTP/1.1 {status_code}\r\n"
                f"Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(payload)}\r\n"
                f"Access-Control-Allow-Origin: *\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("utf-8")
            
            writer.write(headers + payload)
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def start(self):
        try:
            self.server = await asyncio.start_server(self.handle_client, self.host, self.port)
            logger.info(f"🩺 Health Monitoring HTTP Server running on http://{self.host}:{self.port}/health")
            async with self.server:
                await self.server.serve_forever()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"⚠️ Health Server failed to start on port {self.port}: {e}")

    async def stop(self):
        if self.server:
            try:
                self.server.close()
                await self.server.wait_closed()
            except Exception:
                pass

# Load .env file manually to support environments without python-dotenv
def load_dotenv_manually(filepath=".env"):
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        if "=" in line:
                            key, val = line.split("=", 1)
                            key = key.strip()
                            val = val.strip().strip('"').strip("'")
                            if key:
                                os.environ.setdefault(key, val)
        except Exception:
            pass

load_dotenv_manually()
load_dotenv_manually(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

# Optional Windows/System TLS trust store injection (matches f35_telegram_broadcaster.py
# and requirements.txt truststore>=0.9.0) so urllib calls to api.telegram.org work on
# systems whose Python CA bundle fails TLS verification.
_TRUSTSTORE_ACTIVE = False
try:
    import truststore as _truststore
    _truststore.inject_into_ssl()
    _TRUSTSTORE_ACTIVE = True
except Exception:
    _TRUSTSTORE_ACTIVE = False

_TG_DIAG_CACHE: Dict[str, Any] = {"sig": None, "last_alert_skip_ts": 0.0, "last_net_err_ts": 0.0}

try:
    from telegram_pipeline import (
        CommandLane,
        IncomingCommand,
        OutboundPriority,
        TelegramCommandPipeline,
        TelegramOutboundDispatcher,
        classify_command,
    )
except Exception:
    CommandLane = None  # type: ignore
    IncomingCommand = None  # type: ignore
    OutboundPriority = None  # type: ignore
    TelegramCommandPipeline = None  # type: ignore
    TelegramOutboundDispatcher = None  # type: ignore
    classify_command = None  # type: ignore


def _redact_telegram_secret(text: Any, token: str = "") -> str:
    """Strip bot tokens from error/log strings before printing."""
    s = str(text or "")
    if token:
        s = s.replace(token, "<redacted_token>")
    s = re.sub(r"\bbot\d+:[A-Za-z0-9_-]{8,}\b", "bot<redacted>", s)
    s = re.sub(r"\b\d{6,}:[A-Za-z0-9_-]{10,}\b", "<redacted_token>", s)
    return s


def _normalize_telegram_id_list(raw: Any) -> List[str]:
    """Safely normalize admin_user_ids / allowed_chat_ids from YAML list, int, comma-string, or None."""
    if raw is None:
        return []
    items: List[Any]
    if isinstance(raw, (list, tuple, set)):
        items = list(raw)
    elif isinstance(raw, str):
        items = [part.strip() for part in raw.split(",")]
    else:
        items = [raw]
    out: List[str] = []
    for item in items:
        cid = _sanitize_telegram_chat_id(item)
        if cid and cid not in out:
            out.append(cid)
    return out


def _is_telegram_markdown_error(desc: str) -> bool:
    dl = str(desc or "").lower()
    return any(k in dl for k in ("can't parse", "parse entities", "unmatched", "entity"))


def _telegram_token_rejection_reason(raw: Any) -> str:
    """Return a non-secret explanation if a token is malformed, or '' if empty/valid."""
    if raw is None:
        return ""
    tok = str(raw).strip().strip('"').strip("'").replace("\\", "").strip()
    if not tok:
        return ""
    if tok.lower() in ("dummy", "placeholder", "none", "null", "your_bot_token", "changeme"):
        return "placeholder_value"
    if ":" not in tok:
        return "missing_colon"
    bot_id, secret = tok.split(":", 1)
    if not bot_id.isdigit():
        return "bot_id_not_numeric"
    if len(secret.strip()) < 10:
        return "secret_too_short"
    return ""


def _sanitize_telegram_token(raw: Any) -> str:
    """Cleanly validate and normalize a Telegram Bot API token (<bot_id>:<secret>)."""
    if raw is None:
        return ""
    tok = str(raw).strip().strip('"').strip("'").replace("\\", "").strip()
    if _telegram_token_rejection_reason(tok):
        return ""
    return tok


def _sanitize_telegram_chat_id(raw: Any) -> str:
    if raw is None:
        return ""
    cid = str(raw).strip().strip('"').strip("'").replace("\\", "").strip()
    if not cid or cid.lower() in ("12345", "0", "dummy", "placeholder", "none", "null", "your_chat_id"):
        return ""
    return cid


# Helper function for asynchronous Telegram API calls using urllib inside an executor
def send_telegram_request(token, method, data=None):
    url = f"https://api.telegram.org/bot{token}/{method}"
    _log = logging.getLogger("AviatorBettingManager")
    try:
        if data is not None:
            # Check for large text payload and split if necessary (Telegram limit is 4096)
            text_payload = data.get("text")
            if method == "sendMessage" and isinstance(text_payload, str) and len(text_payload) > 3900:
                chunks = []
                remaining = text_payload
                while len(remaining) > 3800:
                    split_idx = remaining.rfind("\n", 0, 3800)
                    if split_idx == -1:
                        split_idx = 3800
                    chunks.append(remaining[:split_idx])
                    remaining = remaining[split_idx:].lstrip("\n")
                if remaining:
                    chunks.append(remaining)

                last_res = None
                for chk in chunks:
                    chunk_data = dict(data)
                    chunk_data["text"] = chk
                    req_data = json.dumps(chunk_data).encode("utf-8")
                    req = urllib.request.Request(url, data=req_data, headers={"Content-Type": "application/json"}, method="POST")
                    try:
                        with urllib.request.urlopen(req, timeout=10) as response:
                            last_res = json.loads(response.read().decode("utf-8"))
                    except urllib.error.HTTPError as he:
                        err_body = ""
                        err_json = None
                        try:
                            err_body = he.read().decode("utf-8", errors="replace")
                            err_json = json.loads(err_body)
                        except Exception:
                            pass
                        desc = (err_json or {}).get("description", err_body or he.reason)
                        if he.code == 400 and chunk_data.get("parse_mode") and _is_telegram_markdown_error(desc):
                            try:
                                chunk_data.pop("parse_mode", None)
                                req_data = json.dumps(chunk_data).encode("utf-8")
                                req = urllib.request.Request(url, data=req_data, headers={"Content-Type": "application/json"}, method="POST")
                                with urllib.request.urlopen(req, timeout=10) as retry_resp:
                                    last_res = json.loads(retry_resp.read().decode("utf-8"))
                                    continue
                            except Exception as retry_err:
                                _log.warning(f"⚠️ Telegram chunk plaintext retry failed ({method}): {_redact_telegram_secret(retry_err, token)}")
                        _log.warning(f"⚠️ Telegram chunk HTTP {he.code} ({method}): {_redact_telegram_secret(desc, token)}")
                        last_res = err_json if isinstance(err_json, dict) else {"ok": False, "error_code": he.code, "description": _redact_telegram_secret(desc, token)}
                return last_res

            headers = {"Content-Type": "application/json"}
            req_data = json.dumps(data).encode("utf-8")
            req = urllib.request.Request(url, data=req_data, headers=headers, method="POST")
        else:
            req = urllib.request.Request(url, method="GET")

        with urllib.request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as he:
        err_body = ""
        err_json = None
        try:
            err_body = he.read().decode("utf-8", errors="replace")
            err_json = json.loads(err_body)
        except Exception:
            pass
        desc = (err_json or {}).get("description", err_body or he.reason)
        # Only strip parse_mode and retry on HTTP 400 entity/Markdown parse errors
        # (never double-send on 401/403/404/429).
        if (
            he.code == 400
            and data
            and isinstance(data, dict)
            and data.get("parse_mode")
            and _is_telegram_markdown_error(desc)
        ):
            try:
                fallback_data = dict(data)
                fallback_data.pop("parse_mode", None)
                fb_req = urllib.request.Request(
                    url,
                    data=json.dumps(fallback_data).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )
                with urllib.request.urlopen(fb_req, timeout=10) as fb_resp:
                    return json.loads(fb_resp.read().decode("utf-8"))
            except Exception as fb_err:
                _log.warning(f"⚠️ Telegram plaintext fallback failed ({method}): {_redact_telegram_secret(fb_err, token)}")
        if isinstance(err_json, dict):
            return err_json
        safe_desc = _redact_telegram_secret(desc, token)
        _log.warning(f"⚠️ Telegram HTTP {he.code} ({method}): {safe_desc}")
        return {"ok": False, "error_code": he.code, "description": safe_desc}
    except Exception as e:
        safe_err = f"{type(e).__name__}: {_redact_telegram_secret(e, token)}"
        now_t = time.time()
        if now_t - float(_TG_DIAG_CACHE.get("last_net_err_ts", 0.0)) >= 30.0:
            _TG_DIAG_CACHE["last_net_err_ts"] = now_t
            _log.warning(f"⚠️ Telegram request transport error ({method}, truststore={_TRUSTSTORE_ACTIVE}): {safe_err}")
        return {"ok": False, "error_code": 0, "description": safe_err, "transport_error": True}


async def async_telegram_request(token, method, data=None):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, send_telegram_request, token, method, data)

# Import AGMEngine directly from the analyzer to reuse the math/strategy
from chartpro995 import AGMEngine, run_backtest_sweep, backtest_single_run

logger = logging.getLogger("AviatorBettingManager")
if not any(isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", "").endswith("scraper.log") for h in logging.root.handlers + logger.handlers):
    try:
        fh = logging.FileHandler("scraper.log", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] [%(name)s] %(message)s"))
        logger.addHandler(fh)
    except Exception:
        pass

BETTING_ERRORS_PATH = "betting_errors.csv"
BETTING_STATUS_PATH = (os.environ.get("F35_STATUS_PATH") or os.environ.get("F35_STATUS_FILE") or "").strip() or "betting_status.json"
SECONDARY_SUBSCRIBERS_PATH = "secondary_subscribers.json"
F35_SIGNAL_PATH = (os.environ.get("F35_SIGNAL_PATH") or os.environ.get("F35_SIGNAL_FILE") or "").strip() or "signal_state.json"
TAIL_LOCK_ALERT_PATH = (os.environ.get("F35_TAIL_LOCK_FILE") or "").strip() or "tail_lock_alert.json"

# Optional realtime broadcaster hook (set by BettingManager on init)
_F35_BROADCAST_HOOK = None


def register_f35_broadcast_hook(fn):
    """Register async/sync callable(payload: dict) for channel broadcast."""
    global _F35_BROADCAST_HOOK
    _F35_BROADCAST_HOOK = fn


def publish_signal(action: str, panel: int = 1, **kwargs):
    """
    Publishes an atomic cockpit signal for the F-35 Tactical Cockpit and 3rd Telegram Broadcaster.
    Maintains dual-panel state schema:
    {
      "schema_version": 1,
      "timestamp": "...",
      "round_number": ...,
      "panel": 1,
      "action": "BET"|"WIN"|"LOSS"|"STANDBY",
      "panel1": { "action": "...", "stake": ..., "target": ..., "step": ... },
      "panel2": { "action": "...", "stake": ..., "target": ..., "step": ... }
    }
    """
    try:
        existing = {}
        if os.path.exists(F35_SIGNAL_PATH):
            try:
                with open(F35_SIGNAL_PATH, "r", encoding="utf-8") as f:
                    existing = json.load(f)
            except Exception:
                existing = {}

        p1 = existing.get("panel1") or {
            "action": "STANDBY", "stake": 1.0, "target": 2.00, "step": 0, "profit": 0.0
        }
        p2 = existing.get("panel2") or {
            "action": "STANDBY", "stake": 1.0, "target": 2.00, "step": 0, "profit": 0.0
        }

        default_next_stake = float(kwargs.get("next_stake", float(kwargs.get("stake", 1.0)) * 2 if action == "LOSS" else float(kwargs.get("stake", 1.0))))
        updated_panel_data = {
            "action": action,
            "stake": float(kwargs.get("stake", 1.0)),
            "next_stake": default_next_stake,
            "target": float(kwargs.get("target", 2.00)),
            "step": int(kwargs.get("step", 0)),
            "profit": float(kwargs.get("profit", 0.0)),
            "round_number": int(kwargs.get("round_number", 0))
        }

        hunter = existing.get("hunter") or {
            "action": "STANDBY", "stake": 0.0, "target": 10.0, "step": 0,
            "tier": "A", "score": 0.0, "state": "IDLE", "profit": 0.0,
            "transition": "", "clock": "", "shadow": True
        }
        if panel == 2:
            p2 = updated_panel_data
        elif panel == 3 or str(panel).upper() in ("H", "HUNTER", "P2H", "3"):
            hunter = dict(updated_panel_data)
            for k in ("tier", "score", "state", "transition", "clock", "shadow", "arm_reason", "budget_a", "budget_b"):
                if k in kwargs and kwargs[k] is not None:
                    hunter[k] = kwargs[k]
            panel = 3
        else:
            p1 = updated_panel_data

        next_stk = float(kwargs.get("next_stake", p1.get("next_stake", p1.get("stake", 1.0) * 2)))

        # Phase 0: structured reasons[] + optional fusion packet (additive)
        reasons = kwargs.get("reasons")
        if reasons is None:
            single = kwargs.get("reason") or kwargs.get("last_reason")
            reasons = [str(single)] if single else []
        elif isinstance(reasons, str):
            reasons = [reasons]
        else:
            try:
                reasons = [str(r) for r in list(reasons)[:32]]
            except Exception:
                reasons = []

        # Protect active Panel 1 BET signals when Panel 2/3 emits STANDBY
        effective_panel = panel
        effective_action = action
        effective_stake = float(kwargs.get("stake", p1.get("stake", 1.0)))
        effective_next_stake = next_stk
        effective_target = float(kwargs.get("target", p1.get("target", 2.00)))
        effective_step = int(kwargs.get("step", p1.get("step", 0)))
        effective_profit = float(kwargs.get("profit", p1.get("profit", 0.0)))

        if panel in (2, 3) and str(action).upper() == "STANDBY" and str(p1.get("action", "")).upper() == "BET":
            effective_panel = 1
            effective_action = p1.get("action", "BET")
            effective_stake = float(p1.get("stake", 1.0))
            effective_next_stake = float(p1.get("next_stake", effective_stake * 2))
            effective_target = float(p1.get("target", 2.00))
            effective_step = int(p1.get("step", 0))
            effective_profit = float(p1.get("profit", 0.0))
        elif panel == 2:
            effective_stake = float(kwargs.get("stake", p2.get("stake", 1.0)))
            effective_target = float(kwargs.get("target", p2.get("target", 2.00)))
            effective_step = int(kwargs.get("step", p2.get("step", 0)))
            effective_profit = float(kwargs.get("profit", p2.get("profit", 0.0)))
        elif panel == 3:
            effective_stake = float(kwargs.get("stake", hunter.get("stake", 0.0)))
            effective_target = float(kwargs.get("target", hunter.get("target", 10.0)))
            effective_step = int(kwargs.get("step", hunter.get("step", 0)))
            effective_profit = float(kwargs.get("profit", hunter.get("profit", 0.0)))

        tail_lock_data = (
            kwargs.get("tail_lock")
            if isinstance(kwargs.get("tail_lock"), dict)
            else (existing.get("tail_lock") if isinstance(existing.get("tail_lock"), dict) else None)
        )
        if tail_lock_data is not None:
            try:
                safe_atomic_write(TAIL_LOCK_ALERT_PATH, tail_lock_data, is_json=True)
            except Exception:
                pass

        fusion_data = (
            kwargs.get("fusion")
            if isinstance(kwargs.get("fusion"), dict)
            else existing.get("fusion")
        )
        intel_data = (
            kwargs.get("intelligence")
            if isinstance(kwargs.get("intelligence"), dict)
            else existing.get("intelligence")
        )
        if not reasons and isinstance(existing.get("reasons"), list):
            reasons = list(existing.get("reasons") or [])[:32]

        decision_data = (
            kwargs.get("decision")
            if isinstance(kwargs.get("decision"), dict)
            else existing.get("decision")
        )
        if isinstance(decision_data, dict):
            d_p1 = decision_data.get("panel1")
            d_p2 = decision_data.get("panel2")
            d_h = decision_data.get("hunter")
            if isinstance(d_p1, dict):
                p1 = {
                    "action": str(d_p1.get("action") or "WAIT"),
                    "stake": float(d_p1.get("approved_stake", 0.0) or 0.0),
                    "next_stake": float(p1.get("next_stake", d_p1.get("proposed_stake", 0.0)) or 0.0),
                    "target": float(d_p1.get("target_multiplier", 2.0) or 2.0),
                    "step": int(d_p1.get("step", 0) or 0),
                    "profit": float(p1.get("profit", 0.0) or 0.0),
                    "round_number": int(decision_data.get("target_round_number", 0) or 0),
                }
            if isinstance(d_p2, dict):
                p2 = {
                    "action": str(d_p2.get("action") or "WAIT"),
                    "stake": float(d_p2.get("approved_stake", 0.0) or 0.0),
                    "next_stake": float(p2.get("next_stake", d_p2.get("proposed_stake", 0.0)) or 0.0),
                    "target": float(d_p2.get("target_multiplier", 2.0) or 2.0),
                    "step": int(d_p2.get("step", 0) or 0),
                    "profit": float(p2.get("profit", 0.0) or 0.0),
                    "round_number": int(decision_data.get("target_round_number", 0) or 0),
                }
            if isinstance(d_h, dict):
                hunter = {
                    "action": str(d_h.get("action") or "WAIT"),
                    "stake": float(d_h.get("stake", 0.0) or 0.0),
                    "target": float(d_h.get("target_multiplier", 10.0) or 10.0),
                    "step": int(hunter.get("step", 0) or 0),
                    "tier": str(d_h.get("tier") or "A"),
                    "score": float(d_h.get("score", 0.0) or 0.0),
                    "state": str(d_h.get("state") or "IDLE"),
                    "profit": float(hunter.get("profit", 0.0) or 0.0),
                    "transition": str(hunter.get("transition") or ""),
                    "clock": str(hunter.get("clock") or ""),
                    "shadow": bool(d_h.get("shadow_only", True)),
                }
        now_iso = datetime.now(timezone.utc).isoformat()
        payload = {
            "schema_version": 2,
            "timestamp": now_iso,
            "published_at_utc": now_iso,
            "round_number": int(kwargs.get("round_number", p1.get("round_number", 0))),
            "completed_round_number": int(kwargs.get("completed_round_number", (decision_data or {}).get("completed_round_number", existing.get("completed_round_number", 0)) or 0)),
            "target_round_number": int(kwargs.get("target_round_number", (decision_data or {}).get("target_round_number", kwargs.get("round_number", p1.get("round_number", 0))) or 0)),
            "lifecycle_state": str(kwargs.get("lifecycle_state", (decision_data or {}).get("lifecycle_state", "DECISION_READY"))),
            "authorization_stage": str(kwargs.get("authorization_stage", (decision_data or {}).get("authorization_stage", "FINAL_MANUAL_DIRECTIVE"))),
            "panel": effective_panel,
            "action": effective_action,
            "stake": effective_stake,
            "next_stake": effective_next_stake,
            "target": effective_target,
            "step": effective_step,
            "profit": effective_profit,
            "panel1": p1,
            "panel2": p2,
            "hunter": hunter,
            "source": str(kwargs.get("source", "betting_manager")),
            "reasons": reasons,
            "fusion": fusion_data if isinstance(fusion_data, dict) else None,
            "intelligence": intel_data if isinstance(intel_data, dict) else None,
            "tail_lock": tail_lock_data,
            "decision": decision_data if isinstance(decision_data, dict) else None,
        }
        safe_atomic_write(F35_SIGNAL_PATH, payload, is_json=True)
        # Mirror next to status file so dashboard path search finds the newest copy
        try:
            status_dir = os.path.dirname(os.path.abspath(BETTING_STATUS_PATH)) or os.getcwd()
            mirror = os.path.join(status_dir, "signal_state.json")
            if os.path.abspath(mirror) != os.path.abspath(F35_SIGNAL_PATH):
                safe_atomic_write(mirror, payload, is_json=True)
        except Exception:
            pass
        # Realtime F-35 channel broadcast (BET / WIN / LOSS / STANDBY)
        try:
            if _F35_BROADCAST_HOOK is not None and str(payload.get("action", "")).upper() in (
                "BET", "WIN", "LOSS", "STOP", "ARMED", "SHADOW_BET", "HUNTER_BET"
            ):
                _F35_BROADCAST_HOOK(payload)
        except Exception as bc_err:
            logger.debug(f"[F35 Broadcast] hook error: {bc_err}")
    except Exception as err:
        logger.debug(f"[F35 SignalPublish] Non-critical signal publish error: {err}")

class BettingManager:
    """
    Standalone Betting Manager for Aviator.
    Handles locating the dual betting panels, activating Auto Tab, Auto Cash Out,
    inputting stake/target multipliers, and placing/cancelling bets safely.
    Additionally monitors the Bet UI and logs detailed betting errors.
    """
    def __init__(self, game_frame=None, config: dict = None, engine_params: dict = None):
        if config is None:
            config = {}
        self.game_frame = game_frame
        self.config = config
        # Sanity check and enforce valid dict structure for config
        if not isinstance(config, dict):
            config = {}
        self.config = config
        
        # Safe extraction of config sections
        bot_cfg = config.get("bot") or {}
        if not isinstance(bot_cfg, dict):
            bot_cfg = {}
        strat_cfg = config.get("strategy") or {}
        if not isinstance(strat_cfg, dict):
            strat_cfg = {}
            
        self.auto_bet_enabled = bot_cfg.get("auto_bet", False)
        self.dry_run = bool(bot_cfg.get("dry_run", True))
        # Stake auto-scale switch (ON = proportional growth; OFF = locked config base_stake)
        self.auto_scale_stake = bool(bot_cfg.get("auto_scale_stake", True))
        self.auto_scale_max_units = int(bot_cfg.get("auto_scale_max_units", 32) or 32)
        self.auto_scale_reference = float(bot_cfg.get("auto_scale_reference", 0.0) or 0.0)
        self.auto_scale_max_start = float(bot_cfg.get("auto_scale_max_start", 0.0) or 0.0)

        # Sequence-level Kelly (P1 unit only) — steady growth under ladder solvency
        kelly_cfg = config.get("kelly") if isinstance(config.get("kelly"), dict) else {}
        self.kelly_enabled = bool(kelly_cfg.get("enabled", True))
        self.kelly_fraction = float(kelly_cfg.get("fractional_kelly", 0.25) or 0.25)
        self.kelly_edge_prior = float(kelly_cfg.get("edge_prior", 0.04) or 0.04)
        self.kelly_edge_source = str(kelly_cfg.get("edge_source", "blend") or "blend").lower()
        self.kelly_edge_cap = float(kelly_cfg.get("edge_cap", 0.10) or 0.10)
        self.kelly_pf_window = int(kelly_cfg.get("live_pf_window_sequences", 50) or 50)
        self.kelly_blend_prior_weight = float(kelly_cfg.get("blend_prior_weight", 20.0) or 20.0)
        self.kelly_ladder_coverage = float(kelly_cfg.get("ladder_coverage", 0.92) or 0.92)
        self.kelly_min_unit = float(kelly_cfg.get("min_unit", 1.0) or 1.0)
        self.kelly_allow_entry_defensive = bool(kelly_cfg.get("allow_entry_defensive_scale", True))
        self.kelly_entry_defensive_floor = float(kelly_cfg.get("entry_defensive_floor", 0.70) or 0.70)
        # Live sequence PnL tracker for edge blend (gross win/loss on completed P1 sequences)
        self._kelly_seq_pnl_window = []  # list of float net PnL per completed P1 sequence

        self.min_stake = float(bot_cfg.get("min_stake", strat_cfg.get("min_stake", 1.0)))
        self.memory_limit_mb = float(bot_cfg.get("memory_limit_mb", 1200.0))
        self.enable_health_server = bool(bot_cfg.get("enable_health_server", True))
        self.health_port = int(bot_cfg.get("health_port", 8080))
        self.auto_reload_config = bool(bot_cfg.get("auto_reload_config", True))
        self.health_server = None
        self.health_server_task = None
        
        # Initialize AGMEngine with custom or default parameters
        ep = engine_params or {}
        base_unit = float(bot_cfg.get("start_bet_amount", ep.get("base_unit", max(self.min_stake, 1.0))))
        base_T = strat_cfg.get("T", ep.get("base_T", 5))
        base_M = strat_cfg.get("M", ep.get("base_M", 11))
        pure_martingale = strat_cfg.get("pure_martingale", True)
        nro_dynamic_t_m = strat_cfg.get("nro_dynamic_t_m", True)
        profit_target = strat_cfg.get("profit_target", ep.get("profit_target", 50.0))
        stop_loss = strat_cfg.get("stop_loss", ep.get("stop_loss", -100.0))
        adjuster_locked = strat_cfg.get("adjuster_locked", False)
        
        # Enforce valid dictionary structures in self.config for mutation
        if "bot" not in self.config or not isinstance(self.config["bot"], dict):
            self.config["bot"] = {}
        if "strategy" not in self.config or not isinstance(self.config["strategy"], dict):
            self.config["strategy"] = {}
            
        self.config["bot"]["min_stake"] = self.min_stake
        self.config["bot"]["memory_limit_mb"] = self.memory_limit_mb
        self.config["bot"]["enable_health_server"] = self.enable_health_server
        self.config["bot"]["health_port"] = self.health_port

        # Save them to config if not present
        if "profit_target" not in self.config["strategy"]:
            self.config["strategy"]["profit_target"] = profit_target
        if "stop_loss" not in self.config["strategy"]:
            self.config["strategy"]["stop_loss"] = stop_loss
        if "nro_dynamic_t_m" not in self.config["strategy"]:
            self.config["strategy"]["nro_dynamic_t_m"] = nro_dynamic_t_m
        if "adjuster_locked" not in self.config["strategy"]:
            self.config["strategy"]["adjuster_locked"] = adjuster_locked
            
        # Control settings – load from config if present
        control_cfg = config.get("control") or {}
        if not isinstance(control_cfg, dict):
            control_cfg = {}
        if "control" not in self.config or not isinstance(self.config["control"], dict):
            self.config["control"] = {}

        self.recovery_enabled = bool(control_cfg.get("recovery_enabled", True))
        self.panel1_enabled = bool(control_cfg.get("panel1_enabled", True))
        self.panel2_enabled = bool(control_cfg.get("panel2_enabled", True))
        self.secondary_target_mode = str(control_cfg.get("secondary_target_mode", "dynamic")).lower()
        self.sec_target_min = float(control_cfg.get("sec_target_min", 1.5))
        self.sec_target_max = float(control_cfg["sec_target_max"]) if control_cfg.get("sec_target_max") is not None else (3.0 if self.secondary_target_mode in ("3x", "3") else (2.0 if self.secondary_target_mode in ("2x", "2") else None))
        self._pending_recovery_stake = 0.0  # holds lost secondary stake waiting for an intelligent layer verified signal
        self.sec_cooldown_rounds = 0
        self.sec_consecutive_hits = 0
        self.sec_loss_cooldown_rounds = int(control_cfg.get("sec_loss_cooldown_rounds", 5))
        self.sec_consecutive_hits_required = int(control_cfg.get("sec_consecutive_hits_required", 2))
        self.sec_requalify_window = int(control_cfg.get("sec_requalify_window", 5))
        self.sec_requalify_hits = int(control_cfg.get("sec_requalify_hits", 3))
        self.sec_min_strength = float(control_cfg.get("sec_min_strength", 0.45))
        self.sec_block_on_overload = bool(control_cfg.get("sec_block_on_overload", True))
        self.sec_max_cold_in_window = int(control_cfg.get("sec_max_cold_in_window", 3))
        self.sec_cold_window = int(control_cfg.get("sec_cold_window", 5))
        self.sec_min_rounds_between_chains = int(control_cfg.get("sec_min_rounds_between_chains", 4))
        self.sec_pending_recovery_cap_units = float(control_cfg.get("sec_pending_recovery_cap_units", 3.0))
        # P0 precision: P2 compound + Near-T recovery harmony
        p2c = control_cfg.get("p2_compounding") if isinstance(control_cfg.get("p2_compounding"), dict) else {}
        p2r = control_cfg.get("p2_recovery") if isinstance(control_cfg.get("p2_recovery"), dict) else {}
        self.p2_chain_mode = str(p2c.get("chain_mode", "quality_gated") or "quality_gated").lower()
        self.p2_compound_extra_hits = int(p2c.get("compound_extra_hits_required", p2c.get("compound_require_extra_hits", 1)) or 1)
        self.p2_compound_min_sma5 = float(p2c.get("compound_min_sma5", 1.35) or 1.35)
        # Aligned with 2.0x target — prior default 3.0 skipped compounds on 2.x wins
        self.p2_compound_min_crash = float(p2c.get("compound_min_crash", 2.0) or 2.0)
        # P0: depth-1 compound (one leg only) — closes step-2 bleed
        self.p2_fixed_depth = int(p2c.get("fixed_depth", 2) or 2)
        # Log-audit Dec 2026: allow depth 1–2 (bet1 + optional one compound after win)
        self.p2_fixed_depth = max(1, min(2, self.p2_fixed_depth))
        self.p2_allow_compound_after_win = bool(p2c.get("allow_compound_after_win", True))
        self.p2_waiting_timeout_rounds = int(p2c.get("waiting_timeout_rounds", 12) or 12)
        self.p2_unit_cap_frac = float(p2c.get("p2_unit_cap_fraction_of_p1", 0.50) or 0.50)
        self.p2_unit_max = float(p2c.get("p2_unit_max", 5.0) or 5.0)
        self.near_t_enabled = bool(p2r.get("near_t_enabled", True))
        self.near_t_min_pending_units = float(p2r.get("near_t_min_pending_units", 2.0) or 2.0)
        self.max_absorb_frac_unit = float(p2r.get("max_absorb_fraction_of_unit", 0.50) or 0.50)
        self.max_absorb_frac_step0 = float(p2r.get("max_absorb_fraction_step0", 0.50) or 0.50)
        self._sec_last_chain_round = 0
        self._sec_loss_lock_until_round = 0
        self.sec_require_primary_idle = bool(control_cfg.get("sec_require_primary_idle", False))
        self.sec_max_primary_step_allowed = int(control_cfg.get("sec_max_primary_step_allowed", 3))
        self.sec_primary_active_stake_mult = float(control_cfg.get("sec_primary_active_stake_mult", 0.50))
        self.sec_profit_retain_fraction = float(control_cfg.get("sec_profit_retain_fraction", 0.50))
        self.sec_force_override = False
        self.balance_reconcile_delay = float(control_cfg.get("balance_reconcile_delay", 2.5))
        self.authoritative_balance = None

        # --- Sequence Entry Context (for DepthWinTracker conditional Bayesian learning) ---
        self._seq_entry_T = None
        self._seq_entry_streak = None
        self._seq_trigger_reason = None
        self._seq_entry_disparity = None

        self.depth_tracker = DepthWinTracker(storage_path="depth_win_history.json")
        self.seq_pattern_tracker = SequencePatternTracker(storage_path="sequence_patterns.json")
        self.seq_pattern_tracker.bootstrap_from_db()
        self.chaos_step_classifier = MartingaleStepChaosClassifier(storage_path="step_chaos_patterns.json")
        self.chaos_step_classifier.bootstrap_from_db()
        self.cold_monitor = ColdPreHitMonitor(
            config=self.config.get("cold_monitor", {}),
            storage_path=self.config.get("cold_monitor", {}).get("storage_path", "cold_streak_model.json")
        )
        self.cold_monitor.bootstrap_from_db()
        self.recent_classes = deque(maxlen=40)
        self.iid_engine = IIDStreakEvidenceEngine(baseline_p_cold=0.51)
        self.hazard_engine = SequenceHazardEngine(p_cold=0.51)
        init_dry_bal = float(bot_cfg.get("dry_run_balance", 1000.0) or 1000.0)
        self.trajectory_analyzer = CapitalTrajectoryAnalyzer(initial_balance=init_dry_bal)

        self.config["control"]["recovery_enabled"] = self.recovery_enabled
        self.config["control"]["panel1_enabled"] = self.panel1_enabled
        self.config["control"]["panel2_enabled"] = self.panel2_enabled
        self.config["control"]["secondary_target_mode"] = self.secondary_target_mode
        self.config["control"]["sec_target_min"] = self.sec_target_min
        self.config["control"]["sec_target_max"] = self.sec_target_max
        self.config["control"]["sec_loss_cooldown_rounds"] = self.sec_loss_cooldown_rounds
        self.config["control"]["sec_consecutive_hits_required"] = self.sec_consecutive_hits_required
        self.config["control"]["sec_requalify_window"] = self.sec_requalify_window
        self.config["control"]["sec_requalify_hits"] = self.sec_requalify_hits
        self.config["control"]["sec_require_primary_idle"] = self.sec_require_primary_idle
        self.config["control"]["sec_max_primary_step_allowed"] = self.sec_max_primary_step_allowed
        self.config["control"]["sec_primary_active_stake_mult"] = self.sec_primary_active_stake_mult
        self.config["control"]["sec_profit_retain_fraction"] = self.sec_profit_retain_fraction
        self.config["control"]["balance_reconcile_delay"] = self.balance_reconcile_delay

        self.bare_min_balance = float(bot_cfg.get("bare_min_balance", 64.0))
        self.base_capital_unit = float(bot_cfg.get("base_capital_unit", 64.0))
        self.max_start_stake_cap = float(bot_cfg.get("max_start_stake", 50.0))

        if isinstance(game_frame, AGMEngine):
            self.engine = game_frame
            self.engine.profit_target = profit_target
            self.engine.stop_loss = stop_loss
        else:
            agm_kwargs = {
                "base_unit": base_unit,
                "base_T": base_T,
                "base_M": base_M,
                "profit_target": profit_target,
                "stop_loss": stop_loss,
                "pure_martingale": pure_martingale,
                "nro_dynamic_t_m": nro_dynamic_t_m,
            }
            # Add min_stake if supported by AGMEngine.__init__ signature
            try:
                import inspect
                sig = inspect.signature(AGMEngine.__init__)
                if "min_stake" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                    agm_kwargs["min_stake"] = self.min_stake
            except Exception:
                pass

            try:
                self.engine = AGMEngine(**agm_kwargs)
            except TypeError:
                agm_kwargs.pop("min_stake", None)
                self.engine = AGMEngine(**agm_kwargs)
        self.engine.profit_target = profit_target
        self.engine.stop_loss = stop_loss
        self.configured_stop_loss = stop_loss if (stop_loss is not None and stop_loss < 0) else None
        self.engine.configured_stop_loss = self.configured_stop_loss
        self.engine.bare_min_balance = self.bare_min_balance
        self.engine.base_capital_unit = self.base_capital_unit
        self.engine.max_start_stake_cap = self.max_start_stake_cap
        self.lock_dynamic_adjustment = adjuster_locked
        self.engine.adjuster_locked = adjuster_locked
        
        self.panels = []
        self.last_signal = "WAIT"
        self.last_stake = 0.0
        self.last_reason = "Initialized"
        self.rounds_since_cashout_check = 0
        self.bypass_agm_signal = False

        # Virtual / Dry-Run Balance Management
        self.dry_run_balance = float(bot_cfg.get("dry_run_balance", 1000.0))
        self.dry_run_initial_balance = self.dry_run_balance
        self.dry_run_opening_balance = self.dry_run_balance
        self.dry_run_peak_balance = self.dry_run_balance
        self.real_balance = None
        self.real_opening_balance = None
        self.settled_balance = None
        self._pending_p1_stake = 0.0
        self._pending_p2_stake = 0.0
        self._p1_bet_active = False
        self._p2_bet_active = False
        self._round_in_progress = False
        self.config["bot"]["dry_run_balance"] = self.dry_run_balance

        # Capital, Balance & Equity Telemetry Tracking
        ctrl_cfg = self.config.get("control") or {}
        self.reserved_profits_banked = float(ctrl_cfg.get("initial_reserved_profit", 0.0))
        self.total_external_deposits = 0.0
        self.total_external_withdrawals = 0.0
        self._last_checked_balance = None
        self._expected_betting_delta_since_check = 0.0
        self._last_balance_event_type = "BASELINE_INITIALIZED"
        self._last_external_delta = 0.0
        self._last_external_event_time = None
        self.spike_detection_threshold = float(ctrl_cfg.get("spike_detection_threshold", 25.0))
        self.balance_spike_threshold = float(ctrl_cfg.get("balance_spike_threshold", 0.25))
        self._peak_balance = float(bot_cfg.get("dry_run_balance", 1000.0)) if self.dry_run else 0.0

        # Realized Profit Retention & Session Target Locking System
        self.profit_retain_fraction = float(ctrl_cfg.get("profit_retain_fraction", 0.50))
        # Panel-1 capital generator → Panel-2: fraction of each P1 net win ring-fenced
        # into vault AND credited to P2 generation budget (fuels secondary entries).
        self.p1_to_vault_fraction = float(ctrl_cfg.get("p1_to_vault_fraction", 0.50))
        self.p1_to_p2_fraction = float(ctrl_cfg.get("p1_to_p2_fraction", 0.25))
        self.p2_generation_budget = float(ctrl_cfg.get("p2_generation_budget", 0.0))
        self._p2_bootstrapped = False
        self.auto_roll_forward = bool(ctrl_cfg.get("auto_roll_forward", False))
        self.is_profit_target_locked = False
        self.is_stop_loss_locked = False
        self.session_lock_reason = ""
        self.total_realized_profit_locked = 0.0
        self.last_profit_target_hit_amount = 0.0
        self.total_profit_retention_cycles = 0

        # Capital Growth, Compounding & Defensive Protection State Tracking
        self.tripling_anchor_balance = float(bot_cfg.get("dry_run_balance", 1000.0)) if self.dry_run else 2500.0
        self.tripling_count = 0
        self.tripling_step_counter = 0
        self.chaos_enabled = True
        self.soft_double_enabled = True
        self.soft_double_min_step = 4
        self.soft_double_multiplier = 0.70
        self._drawdown_alert_active = False

        if self.dry_run:
            self.current_balance = self.dry_run_balance
            self.opening_balance = self.dry_run_opening_balance
            self.engine.current_balance = self.dry_run_balance
            self._last_checked_balance = self.dry_run_balance
            # Sync auto-scale switch onto engine (dry + live share one path)
            try:
                self.engine.auto_scale_stake = bool(getattr(self, "auto_scale_stake", True))
                self.engine.auto_scale_max_units = int(getattr(self, "auto_scale_max_units", 32))
                self.engine.auto_scale_reference = float(getattr(self, "auto_scale_reference", 0.0) or 0.0)
                self.engine.auto_scale_max_start = float(getattr(self, "auto_scale_max_start", 0.0) or 0.0)
                self.engine.manual_base_stake = float(
                    bot_cfg.get("start_bet_amount")
                    or (self.config.get("strategy") or {}).get("base_stake")
                    or getattr(self.engine, "min_stake", 1.0)
                    or 1.0
                )
                self.engine.base_stake = self.engine.manual_base_stake
            except Exception as _as_err:
                logger.debug(f"auto_scale sync note: {_as_err}")

        # Seed Panel-2 operating capital immediately (do not wait for P1 profits)
        try:
            self.bootstrap_panel2_capital(reason="init")
            self._p2_bootstrapped = True
            try:
                _hbal = float(
                    self.get_ledger_balance()
                    if hasattr(self, "get_ledger_balance")
                    else (
                        self.dry_run_balance
                        if self.dry_run
                        else (self.current_balance or 0.0)
                    )
                )
                self.hunter_bootstrap_budget(_hbal)
            except Exception as _hb:
                logger.debug(f"hunter bootstrap note: {_hb}")
            try:
                if hasattr(self.engine, "allocate_system_capital"):
                    al = self.engine.allocate_system_capital(float(self.get_wagerable_balance() if hasattr(self, "get_wagerable_balance") else (self.dry_run_balance if self.dry_run else (self.current_balance or 0.0))))
                    if not al.get("panel2_enabled", True):
                        self.panel2_enabled = False
                        logger.info("🧬 [Capital Hierarchy] P2 disabled — bankroll below P1+P2 threshold")
                    if hasattr(self, "injector") and self.injector and not al.get("injector_enabled", False):
                        try:
                            self.injector.enabled = False
                        except Exception:
                            pass
                        logger.info("🧬 [Capital Hierarchy] Injector disabled — bankroll below full-system threshold")
                    logger.info(f"🧬 [Capital Hierarchy] mode={al.get('mode')} T={al.get('T')} M={al.get('M')} p1_cost={al.get('p1_full_cost')}")
            except Exception as _ch:
                logger.debug(f"capital hierarchy note: {_ch}")

        except Exception as _p2b:
            logger.debug(f"P2 bootstrap init note: {_p2b}")
        else:
            self.opening_balance = None
            self.current_balance = None

        self.has_sent_startup_warning = False
        self.real_bet_placed_in_current_round = False
        self.auto_cashout_configured = False
        self.auto_cashout_configured_sec = False
        self.setup_lock = asyncio.Lock()
        self._round_end_lock = asyncio.Lock()
        
        # Secondary panel compounding (parlay) strategy state machine
        
        # Canonical Opportunity & Metrics Architecture (v1.0)
        self.rolling_metrics = RollingMetricsEngine()
        self.oscillation_engine = OscillationEngine()
        alerts_cfg = self.config.get("alerts") if isinstance(self.config.get("alerts"), dict) else {}
        self.opportunity_engine = OpportunityEngine(
            min_opportunity_score=0.52,
            min_confidence_cutoff=0.50,
            circuit_breaker_misses=int(
                alerts_cfg.get("tail_risk_breaker_misses", strat_cfg.get("tail_risk_breaker_misses", 6))
            )
        )
        self.last_opportunity_decision = None

        # =====================================================================
        # CENTRAL CAPITAL RISK AUTHORITY (CRA v2.0)
        # =====================================================================
        cra_cfg = (
            self.config.get("capital_risk_authority", {})
            if isinstance(self.config.get("capital_risk_authority", {}), dict)
            else {}
        )
        try:
            self.capital_risk = CapitalRiskAuthority(cra_cfg)
            logger.info(
                f"🧠 [CapitalRiskAuthority] Initialized | "
                f"Policy={self.capital_risk.POLICY_VERSION} | "
                f"Enabled={self.capital_risk.enabled} | "
                f"ShadowMode={self.capital_risk.shadow_mode}"
            )
        except Exception as cra_err:
            logger.error(f"❌ [CapitalRiskAuthority] Initialization failed: {cra_err}", exc_info=True)
            self.capital_risk = CapitalRiskAuthority({"enabled": False})

        self.last_capital_risk_decision = None
        self.last_decision_snapshot = None
        # Harmony provenance
        self._last_reason_code = ""
        self._last_gate = ""
        self.last_reason_code = ""
        self._agm_signal_at_observe = "WAIT"
        self._agm_stake_at_observe = 0.0
        self._latest_iid_state = {}
        self._latest_trajectory_state = {}

        # Immutable sequence risk contract
        self._sequence_M_contract = None
        self._sequence_T_contract = None
        self._sequence_contract_round = None
        self.sec_state = "IDLE"
        self.sec_base_stake = 0.0
        self.sec_current_stake = 0.0
        self.sec_target_rounds = int(getattr(self, "p2_fixed_depth", 1) or 1)
        self.sec_compound_step = 0
        self.sec_bet_round_no = 0
        self.sec_target_multiplier = 2.0
        self.sec_configured_multiplier = None
        # Exact post-gate authorized stakes from the most recent _final_execution_gate run.
        # None = gate has not overridden this round; 0.0 = gate suppressed; >0 = exact authorized KES.
        self._last_p1_authorized_stake: Optional[float] = None
        self._last_p2_authorized_stake: Optional[float] = None

        # Harmonic Intelligence & Safety Engines (v2)
        self.overload_detector = GammaOverloadDetector(self.engine)
        self.regime_persistence = RegimePersistence(confirm_rounds=2, release_rounds=2)
        self.session_cooldown = SessionCooldown(cooldown_rounds=25, min_confirming_hits=2)
        self.profit_cushion = ProfitCushion(
            primary_bank_fraction=float(strat_cfg.get("profit_retain_fraction", 0.35)),
            secondary_bank_fraction=float(strat_cfg.get("sec_profit_retain_fraction", 0.50))
        )
        self.capital_reservation = CapitalReservation(panel1_fraction=0.55, panel2_fraction=0.15)
        self.t_targets = RegimeTTargets(base_T=int(getattr(self.engine, "base_T", 7)), min_T=int(getattr(self.engine, "min_T", 2) or 2))

        # Compound observability counters (v2)
        self._compound_chains_started = 0
        self._compound_chains_completed = 0
        self._compound_chains_aborted_hard = 0
        self._compound_chains_aborted_soft = 0
        self._compound_total_profit = 0.0
        
        # Final Stake Injector (Deep-Martingale Turbo Exploit)
        self.last_base_stake = 0.0
        self.last_injection_stake = 0.0
        inj_cfg = self.config.get("injector", {})
        try:
            self.injector = FinalStakeInjector(inj_cfg)
        except Exception as e:
            logger.error(f"💉 [Injector] Failed to initialize FinalStakeInjector: {e}")
            self.injector = None

        # P0 unified authorities + strictly shadow-gated research/health stack
        self._p0_initialized = False
        self._ensure_p0_authorities()

        # ── Phase 0–3 intelligence stack (spell + fusion + online learning) ──
        # Additive only: AGM owns sequences; CRA owns capital veto.
        self.spell_engine = None
        self.module_fusion = None
        self.online_calibrator = None
        self.gap_markov = None
        self.tail_renewal = None
        self._last_fusion = None
        self._last_fusion_decision = None
        self._last_spell_advice = None
        self._last_gap_packet = None
        self._last_trace_id = ""
        self._intel_reasons: list = []
        self.prediction_ledger = PredictionLedger() if PredictionLedger is not None else None
        self.prediction_ledger_path = (
            str(_rp_status_path("prediction_ledger.json", env_names=("F35_PREDICTION_LEDGER_FILE",)))
            if _rp_status_path is not None
            else os.path.join("analysis_report", "prediction_ledger.json")
        )
        self._ledger_faults: dict = {"load": 0, "save": 0, "freeze": 0, "score": 0, "settle": 0}
        self._ledger_last_error: str = ""
        self._ledger_healthy: bool = True
        self._live_override_authorization: Optional[dict] = None
        if self.prediction_ledger is not None:
            try:
                _loaded = self.prediction_ledger.load(self.prediction_ledger_path)
                if _loaded:
                    logger.info(
                        f"📒 [PredictionLedger] Restored pending={len(self.prediction_ledger.pending)} "
                        f"watermark_seq={self.prediction_ledger.watermark_sequence} from {self.prediction_ledger_path}"
                    )
                elif os.path.isfile(self.prediction_ledger_path):
                    self._record_ledger_fault("load", f"load_returned_false:{self.prediction_ledger_path}")
            except Exception as _pl_load_err:
                self._record_ledger_fault("load", str(_pl_load_err))
        self._event_sequence = int(getattr(self.prediction_ledger, "watermark_sequence", 0) or 0)
        self._current_round_context = None
        self._next_target_event_id = ""
        self._next_target_sequence = 0
        self.intelligence_policy = (
            IntelligencePolicy.from_config(self.config) if IntelligencePolicy is not None else None
        )
        _strat_cfg = self.config.get("strategy") if isinstance(self.config.get("strategy"), dict) else {}
        _t_rng = _strat_cfg.get("T_range") if isinstance(_strat_cfg.get("T_range"), (list, tuple)) and len(_strat_cfg.get("T_range")) == 2 else (2, 7)
        _m_rng = _strat_cfg.get("M_range") if isinstance(_strat_cfg.get("M_range"), (list, tuple)) and len(_strat_cfg.get("M_range")) == 2 else (6, 12)
        self.authoritative_tm_policy = (
            AuthoritativeTMPolicy(
                base_T=int(_strat_cfg.get("base_T", _strat_cfg.get("T", 5)) or 5),
                base_M=int(_strat_cfg.get("base_M", _strat_cfg.get("M", 11)) or 11),
                t_range=(int(_t_rng[0]), int(_t_rng[1])),
                m_range=(int(_m_rng[0]), int(_m_rng[1])),
                hist_max_cold=int(_strat_cfg.get("hist_max_cold", 15) or 15),
                require_full_cover=bool((self.config.get("t_regime_policy") or {}).get("require_full_cover", True)),
                lock_during_sequence=True,
            )
            if AuthoritativeTMPolicy is not None
            else None
        )
        # Validate configuration contradictions at startup — NO silent env override allowed (B4).
        if startup_gate is not None and _validate_runtime_config is not None:
            _is_dry_cfg = bool((self.config.get("bot") or {}).get("dry_run", True))
            _block_cfg = not _is_dry_cfg
            _gate_res = self.validate_startup_config(block_on_errors=_block_cfg)
            self._effective_config_hash = _gate_res.get("effective_config_hash", "")
            self._startup_config_error_ids = list(_gate_res.get("error_ids") or [])
            if _gate_res.get("error_count", 0) > 0:
                logger.error(
                    f"🛑 [StartupGate] {_gate_res['error_count']} config ERROR(s) present in dry-run "
                    f"(ids={self._startup_config_error_ids}, hash={self._effective_config_hash}); "
                    f"real order execution is BLOCKED at the execution boundary."
                )
        self._seq_size_mult = None  # LOCK size mult for active sequence
        self._post_deep_cold_left = 0
        self._t_soft_delay = 0
        self._p2_deny_reason = None
        self._last_stake_advice = 0.0
        self._last_dampen_tier = "none"
        self._last_bet1_crash = 0.0
        # ── P2-Hunter (high-odds, budget-capped, max-3 compound) ────────────
        self._hunter_init_from_config()
        try:
            intel_cfg = self.config.get("intelligence") if isinstance(self.config.get("intelligence"), dict) else {}
            spell_cfg = dict(intel_cfg.get("spell") or {})
            spell_cfg.setdefault("data_dir", self.config.get("data_dir", "round_data"))
            if SpellEngine is not None and bool(intel_cfg.get("enabled", True)):
                self.spell_engine = SpellEngine(spell_cfg)
            if ModuleFusion is not None and bool(intel_cfg.get("enabled", True)):
                self.module_fusion = ModuleFusion(intel_cfg.get("fusion") or {})
            if OnlineCalibrator is not None and bool(intel_cfg.get("enabled", True)):
                self.online_calibrator = OnlineCalibrator(intel_cfg.get("online_learning") or {})
            # Phase 4: Live/Expected + Markov soft tracker
            if GapMarkovTracker is not None and bool(intel_cfg.get("enabled", True)):
                gm_cfg = dict(intel_cfg.get("gap_markov") or {})
                self.gap_markov = GapMarkovTracker(gm_cfg)
                tr_cfg = dict(intel_cfg.get("tail_renewal") or {})
                if TailRenewalTracker is not None and bool(tr_cfg.get("enabled", True)):
                    self.tail_renewal = TailRenewalTracker(tr_cfg)

            logger.info(
                f"🧠 [Intelligence] spell={bool(self.spell_engine)} "
                f"fusion={bool(self.module_fusion)} calibrator={bool(self.online_calibrator)} "
                f"gap_markov={bool(self.gap_markov)} tail_renewal={bool(self.tail_renewal)}"
            )
        except Exception as intel_err:
            logger.warning(f"🧠 [Intelligence] init skipped: {intel_err}")

        # Autonomous Adaptive Risk Governor (v3 — CSG / HSG Meta-Supervisor)
        self.governor = None
        gov_cfg = self.config.get("governor", {})
        if gov_cfg.get("enabled", True):
            try:
                from adaptive_governor import AdaptiveGovernor
                init_bankroll = float(self.dry_run_balance if self.dry_run else (self.current_balance or self.real_balance or 2500.0))
                def _tg_alert_bridge(event_type, payload):
                    try:
                        loop = asyncio.get_event_loop()
                        if loop.is_running():
                            loop.create_task(self._handle_governor_alert(event_type, payload))
                    except Exception:
                        pass
                self.governor = AdaptiveGovernor(
                    base_config=self.config,
                    bankroll=init_bankroll,
                    telegram_hook=_tg_alert_bridge,
                )
                logger.info("🛡️ [Governor] Autonomous Adaptive Risk Governor v3 initialized.")
            except Exception as e:
                logger.error(f"🛡️ [Governor] Failed to initialize AdaptiveGovernor: {e}")
                self.governor = None

        # Init files
        self._init_error_log()

        # Configuration File Tracking & Drift Detection
        self.config_file_path = str(config_path())
        try:
            self._last_config_mtime = os.path.getmtime(self.config_file_path) if os.path.exists(self.config_file_path) else None
        except Exception:
            self._last_config_mtime = None
        self._last_drift_alert_time = 0.0
        self._config_drift_detected = False
        
        # Warm-start from previous rounds if they exist
        self._warm_start_from_history()
        
        # Load saved status from status file to recover transient active martingale states across reloads
        self._load_status_from_file()

        # Synchronize injector with restored balance & reconcile pending bets
        if self.injector:
            init_bal = self.dry_run_balance if self.dry_run else (self.current_balance or self.real_balance)
            if init_bal is not None:
                try:
                    self.injector.initialize_from_balance(Decimal(str(init_bal)))
                except Exception as e:
                    logger.warning(f"💉 [Injector] Initial balance sync failed: {e}")

            # Restore saved injector status from betting_status.json if local state file was missing/IDLE
            saved_inj = getattr(self, "_saved_injector_status", None)
            if (
                saved_inj
                and self.injector.state == InjectorState.IDLE
                and getattr(self.engine, "active_bet_sequence", False)
            ):
                if hasattr(self.injector, "restore_from_dict"):
                    try:
                        self.injector.restore_from_dict(saved_inj)
                    except Exception as e:
                        logger.warning(f"💉 [Injector] restore_from_dict failed: {e}")

            self._reconcile_injector_pending_bet()

            # Defensive re-arm: engine restored an active sequence mid-run but injector state is still IDLE
            if (
                getattr(self.engine, "active_bet_sequence", False)
                and self.injector.enabled
                and self.injector.state == InjectorState.IDLE
                and init_bal is not None
            ):
                try:
                    bal_dec = Decimal(str(init_bal))
                    if bal_dec >= self.injector.min_balance_required:
                        saved_seq_id = (saved_inj or {}).get("sequence_id") or None
                        if saved_inj and "allow_stop_loss_widening" in saved_inj:
                            self.injector.allow_stop_loss_widening = bool(saved_inj["allow_stop_loss_widening"])
                        rearmed = self.injector.start_sequence(bal_dec, sequence_id=saved_seq_id)
                        if rearmed:
                            logger.info(
                                f"💉 [Injector] Defensively re-armed injector (state={self.injector.state.value}) "
                                f"for restored active sequence (martingale_step={getattr(self.engine, 'martingale_step', 0)}, "
                                f"seq_id={self.injector.sequence_id}, widening={self.injector.allow_stop_loss_widening})."
                            )
                except Exception as e:
                    logger.warning(f"💉 [Injector] Defensive re-arm failed: {e}")
        
        # Save initial status
        self.save_status(panels_info=[])

        # Telemetry: Log active dual-panel, capital scaling, and secondary gating parameters
        mode_str = getattr(self, "mode", "LIVE" if not self.dry_run else "DRY_RUN")
        logger.info(
            f"🚀 [System Initialization Complete] "
            f"Mode={mode_str} | AutoBet={self.auto_bet_enabled} | DryRun={self.dry_run} | "
            f"BareMin={self.bare_min_balance:.2f} KES | BaseUnit={self.base_capital_unit:.2f} KES | "
            f"MaxStartCap={self.max_start_stake_cap:.2f} KES | "
            f"StakeScaling={'ON' if getattr(self.engine, 'stake_scaling_enabled', True) else 'OFF'} "
            f"(MaxScaledCap={getattr(self.engine, 'max_scaled_stake', 50.0):.2f} KES) | "
            f"SecPanel: RequireIdle={self.sec_require_primary_idle} | MaxPrimaryStepAllowed={self.sec_max_primary_step_allowed} | "
            f"PrimaryActiveMult={self.sec_primary_active_stake_mult:.2f} | HitsRequired={self.sec_consecutive_hits_required} | "
            f"CooldownRounds={self.sec_loss_cooldown_rounds} | ProfitRetain={self.sec_profit_retain_fraction:.2f}"
        )

        # Initialize Secondary Telegram dynamic subscriber registry
        self.secondary_subscribers = self._load_secondary_subscribers()
        try:
            self.register_f35_realtime_broadcast()
        except Exception as _f35e:
            logger.debug(f"F35 broadcast register note: {_f35e}")

        # Spawn Telegram Bot Remote & Alert Services if an event loop is running
        self.telegram_bot_task = None
        self.secondary_telegram_bot_task = None
        self.telegram_hourly_task = None
        self.daily_summary_task = None
        self.auto_backtest_task = None
        self.health_server_task = None

        try:
            loop = asyncio.get_running_loop()
            if loop and loop.is_running():
                self.ensure_telegram_bots_running()
                self.register_f35_realtime_broadcast()

                # Spawn Health Server if enabled
                if self.enable_health_server:
                    try:
                        self.health_server = HealthServer("0.0.0.0", self.health_port, self.get_health_status_data)
                        self.health_server_task = asyncio.create_task(self.health_server.start())
                    except Exception as hs_err:
                        logger.warning(f"⚠️ Could not start Health Server task: {hs_err}")
        except RuntimeError:
            # No running event loop in current thread
            pass

    async def stop(self):
        """Cleanly cancels background tasks and shuts down the health server."""
        for task in [
            getattr(self, "telegram_bot_task", None),
            getattr(self, "secondary_telegram_bot_task", None),
            getattr(self, "telegram_hourly_task", None),
            getattr(self, "daily_summary_task", None),
            getattr(self, "auto_backtest_task", None),
            getattr(self, "health_server_task", None),
        ]:
            if task and not task.done():
                task.cancel()
        for task in [
            getattr(self, "telegram_bot_task", None),
            getattr(self, "secondary_telegram_bot_task", None),
            getattr(self, "telegram_hourly_task", None),
            getattr(self, "daily_summary_task", None),
            getattr(self, "auto_backtest_task", None),
            getattr(self, "health_server_task", None),
        ]:
            if task:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
        if self.health_server:
            await self.health_server.stop()
        if getattr(self, "_tg_pipeline", None) is not None:
            try:
                await self._tg_pipeline.stop()
            except Exception:
                pass
        if getattr(self, "_tg_outbound", None) is not None:
            try:
                await self._tg_outbound.stop()
            except Exception:
                pass
        self._save_prediction_ledger()

    def validate_startup_config(self, *, block_on_errors: bool = True) -> dict:
        """Run config_validator + shadow/CRA invariants; raises RuntimeError on ERROR findings when blocking."""
        if startup_gate is None or _validate_runtime_config is None:
            raise RuntimeError("config_validator or intelligence_policy.startup_gate unavailable")
        return startup_gate(
            self.config,
            _validate_runtime_config,
            getattr(self, "intelligence_policy", None),
            source_path="runtime",
            block_on_errors=block_on_errors,
        )

    def _record_ledger_fault(self, stage: str, error_msg: str) -> None:
        """Structured causal-ledger fault tracking (B2) — never silently swallowed."""
        faults = getattr(self, "_ledger_faults", None)
        if not isinstance(faults, dict):
            faults = {"load": 0, "save": 0, "freeze": 0, "score": 0, "settle": 0}
            self._ledger_faults = faults
        faults[stage] = int(faults.get(stage, 0)) + 1
        self._ledger_last_error = f"{stage}:{error_msg}"
        self._ledger_healthy = False
        ledger = getattr(self, "prediction_ledger", None)
        if ledger is not None and hasattr(ledger, "mismatches"):
            try:
                ledger.mismatches.append({
                    "kind": f"ledger_fault_{stage}",
                    "error": str(error_msg),
                    "ts": time.time(),
                })
            except Exception:
                pass
        logger.error(f"🛑 [PredictionLedger:{stage}] FAULT #{faults[stage]}: {error_msg} (ledger marked unhealthy)")

    def get_ledger_health(self) -> dict:
        ledger = getattr(self, "prediction_ledger", None)
        return {
            "healthy": bool(getattr(self, "_ledger_healthy", True)),
            "faults": dict(getattr(self, "_ledger_faults", {})),
            "last_error": str(getattr(self, "_ledger_last_error", "")),
            "pending_count": len(ledger.pending) if ledger is not None else 0,
            "watermark_sequence": int(getattr(ledger, "watermark_sequence", 0) or 0) if ledger is not None else 0,
            "watermark_event_id": str(getattr(ledger, "watermark_event_id", "") or "") if ledger is not None else "",
        }

    def can_execute_live_order(self, panel_index: int = 0, stake: float = 0.0) -> Tuple[bool, str]:
        """Execution-boundary safety gate enforced immediately before real order clicks (B4)."""
        if self.dry_run:
            return False, "dry_run_blocks_real_order"
        if live_execution_gate is None or _validate_runtime_config is None:
            return False, "live_execution_gate_unavailable"
        ok, reason, meta = live_execution_gate(
            self.config,
            _validate_runtime_config,
            dry_run=bool(self.dry_run),
            policy=getattr(self, "intelligence_policy", None),
            ledger_healthy=bool(getattr(self, "_ledger_healthy", True)),
            override_authorization=getattr(self, "_live_override_authorization", None),
            source_path="execute_bet_boundary",
        )
        if not ok:
            logger.error(f"🛑 [LiveGate] BLOCKED panel=#{panel_index + 1} stake={stake:.2f}: {reason}")
        elif meta.get("override_used"):
            logger.warning(f"⚠️ [LiveGate] Auditable override used: {meta.get('override_audit')}")
        return ok, reason

    def _save_prediction_ledger(self) -> bool:
        ledger = getattr(self, "prediction_ledger", None)
        path = getattr(self, "prediction_ledger_path", "")
        if ledger is None or not path:
            return False
        try:
            ledger.save(path)
            return True
        except Exception as _pl_err:
            self._record_ledger_fault("save", f"{path}: {_pl_err}")
            return False

    def _apply_authoritative_tm(self, proposals: list, *, reason: str = "") -> Optional[Any]:
        """Single live T/M transition boundary delegating to AuthoritativeTMPolicy (R17, B3)."""
        pol = getattr(self, "authoritative_tm_policy", None)
        eng = getattr(self, "engine", None)
        if pol is None or eng is None:
            logger.error(f"🛑 [AuthTM:{reason}] AuthoritativeTMPolicy unavailable — retaining current T/M (fail-closed)")
            return None
        cur_T = int(getattr(eng, "current_T", getattr(eng, "base_T", 5)) or 5)
        cur_M = int(getattr(eng, "current_M", getattr(eng, "base_M", 11)) or 11)
        seq_active = bool(getattr(eng, "active_bet_sequence", False))
        locked_T = getattr(self, "_seq_entry_T", cur_T) if seq_active else None
        locked_M = getattr(self, "_sequence_M_contract", cur_M) if seq_active else None
        dec = pol.reconcile(
            current_T=cur_T,
            current_M=cur_M,
            proposals=list(proposals or []),
            active_sequence=seq_active,
            locked_T=(int(locked_T) if locked_T is not None else None),
            locked_M=(int(locked_M) if locked_M is not None else None),
        )
        eng.current_T = int(dec.final_T)
        eng.current_M = int(dec.final_M)
        self._last_tm_decision = dec.to_dict()
        if dec.rejected_changes:
            logger.info(f"🛡️ [AuthTM:{reason}] final=({dec.final_T},{dec.final_M}) rejected={dec.rejected_changes}")
        return dec

    @staticmethod
    def _task_done_callback(task: asyncio.Task):
        """Global callback to log any unhandled background task exceptions."""
        try:
            if not task.cancelled():
                exc = task.exception()
                if exc:
                    logger.error(f"⚠️ [BackgroundTask] Unhandled exception in task: {exc}", exc_info=exc)
        except (asyncio.CancelledError, Exception):
            pass

    def _safe_create_task(self, coro):
        """Safely dispatches an async task if an event loop is running, attaching an unhandled error logger."""
        try:
            loop = asyncio.get_running_loop()
            if loop and loop.is_running():
                task = asyncio.create_task(coro)
                task.add_done_callback(self._task_done_callback)
                return task
        except RuntimeError:
            pass
        if hasattr(coro, "close"):
            coro.close()
        return None




    def _cap_p2_unit(self, proposed: float) -> float:
        """R4: P2 seed scales with P1 unit (ratio≥0.35), hard-capped — no orphan 1–3 KES when N is large."""
        min_s = float(getattr(self, "min_stake", 1.0) or 1.0)
        # Prefer live P1 start stake, else base_unit
        unit_p1 = float(
            getattr(self.engine, "martingale_start_stake", 0)
            or getattr(self.engine, "base_unit", 0)
            or getattr(self, "min_stake", 1.0)
            or 1.0
        )
        unit_p1 = max(min_s, unit_p1)
        prec = self._precision_cfg() if hasattr(self, "_precision_cfg") else {}
        frac = float(prec.get("p2_unit_ratio", getattr(self, "p2_unit_cap_frac", 0.35)) or 0.35)
        frac = max(0.25, min(1.0, frac))
        hard = float(prec.get("p2_max_seed", getattr(self, "p2_unit_max", 50.0)) or 50.0)
        # Floor seed at ratio * P1 so P2 tracks economic unit
        target = max(min_s, unit_p1 * frac)
        prop = float(proposed or target)
        # If proposed is tiny vs P1, lift toward target; never exceed hard / balance-safe cap
        capped = min(hard, max(prop, target))
        return float(max(min_s, round(capped, 2)))

    def _p2_compound_quality_ok(self) -> tuple:
        """
        After Bet-1 win: decide whether to enter compound leg.
        Returns (ok: bool, reason: str).
        Phase 2: require Bet-1 crash ≥ compound_min_crash (default 3.0) to stop
        compounding after marginal 2.0x cashouts into residual turbulence.
        """
        mode = str(getattr(self, "p2_chain_mode", "quality_gated") or "quality_gated").lower()
        if mode in ("bet1_only", "bet1", "no_compound"):
            return False, "chain_mode=bet1_only"
        if mode == "full_chain":
            return True, "chain_mode=full_chain"
        # quality_gated
        crashes = list(getattr(self.engine, "recent_crashes", []) or [])
        # Phase 2: Bet-1 crash must clear compound_min_crash (config default 3.0)
        try:
            p2c = {}
            if isinstance(getattr(self, "config", None), dict):
                ctrl = self.config.get("control") or {}
                p2c = ctrl.get("p2_compounding") if isinstance(ctrl.get("p2_compounding"), dict) else {}
            # Default 2.0 aligns with fixed_target; override via control.p2_compounding.compound_min_crash
            min_crash = float(p2c.get("compound_min_crash", getattr(self, "p2_compound_min_crash", 2.0)) or 2.0)
            bet1_crash = float(getattr(self, "_last_bet1_crash", 0.0) or 0.0)
            if bet1_crash <= 0 and crashes:
                bet1_crash = float(crashes[-1])
            if bet1_crash > 0 and bet1_crash < min_crash:
                return False, f"bet1_crash={bet1_crash:.2f}<{min_crash:.2f}"
        except Exception:
            pass
        # Exclude the just-settled win if present as last element — still count it as a hit
        if len(crashes) >= 5:
            sma5 = sum(float(c) for c in crashes[-5:]) / 5.0
        else:
            sma5 = sum(float(c) for c in crashes) / max(1, len(crashes)) if crashes else 1.0
        min_sma = float(getattr(self, "p2_compound_min_sma5", 1.40) or 1.40)
        if sma5 < min_sma:
            return False, f"sma5={sma5:.2f}<{min_sma:.2f}"
        # Extra hits in last 4 prior rounds (not counting only the current win)
        window = crashes[-5:-1] if len(crashes) >= 5 else crashes[:-1]
        hits = sum(1 for c in window if float(c) >= 2.0)
        need = int(getattr(self, "p2_compound_extra_hits", 2) or 2)
        if hits < need:
            return False, f"extra_hits={hits}<{need}"
        # Local cold density — stricter (max 2 colds in 5)
        if len(crashes) >= 5:
            cold_n = sum(1 for c in crashes[-5:] if float(c) < 2.0)
            if cold_n >= 2:
                return False, f"cold_in_window={cold_n}/5"
        # Primary sequence depth: avoid compound when deep in P1 ladder
        try:
            if bool(getattr(self.engine, "active_bet_sequence", False)):
                step = int(getattr(self.engine, "martingale_step", 0) or 0)
                if step >= 2:
                    return False, f"p1_step={step}>=2"
        except Exception:
            pass
        return True, f"quality_ok sma5={sma5:.2f} hits={hits}"

    def compute_p2_recovery_injection(
        self,
        *,
        martingale_step: int,
        current_M: int,
        start_stake: float,
        doubling_stake: float,
        seq_drawdown: float,
        balance: float,
        pending: float,
    ) -> dict:
        """
        Harmonious P2-loss recovery via Panel 1.

        P2 losses sit in `_pending_recovery_stake`. On each P1 BET we fold as much
        as is safe into the current stake so a 2.00x win produces extra net profit
        equal to the absorbed amount (classic martingale base already covers
        sequence drawdown).

        Constraints:
          • Never size so a loss leaves remaining depth unfundable (protect M).
          • Absorb more on early steps; taper near the end of the ladder.
        """
        R = max(0.0, float(pending or 0.0))
        if R <= 0 or not getattr(self, "recovery_enabled", True):
            return {
                "absorbed": 0.0,
                "new_stake": float(doubling_stake),
                "new_pending": R,
                "reason": "none",
                "max_affordable": float(doubling_stake),
                "full_clear_stake": float(doubling_stake),
            }

        step = max(0, int(martingale_step))
        M = max(1, int(current_M))
        base = max(1.0, float(doubling_stake or start_stake or 1.0))
        bal = max(0.0, float(balance or 0.0))

        # 2.00x net ≈ stake; base recovers sequence DD; +R recovers P2 losses (canonical ROUND_DOWN floor)
        full_clear = float(max(1, floor_kes_int(base + R)))

        remaining_after_loss = max(0, M - step - 1)
        depth_factor = (2 ** (remaining_after_loss + 1)) - 1
        max_x = (bal * 0.85) / max(1.0, float(depth_factor))
        max_x = max(base, max_x)

        steps_left_including = max(1, M - step)
        if step == 0:
            frac = 1.0
        elif steps_left_including <= 2:
            frac = 0.35
        elif steps_left_including <= 4:
            frac = 0.60
        else:
            frac = 0.80

        target_stake = min(full_clear, max_x)
        extra = max(0.0, target_stake - base)
        absorbed = min(extra, R * frac, R)
        unit = max(1.0, float(getattr(self.engine, "base_unit", getattr(self, "min_stake", 1.0)) or 1.0))
        # P0: hard cap absorb as fraction of unit (harmony with Kelly unit / pure double)
        # Keep ladder near pure double — heavy absorb was inflating depth cost (log: +8/step)
        if step == 0:
            abs_cap = unit * float(getattr(self, "max_absorb_frac_step0", 0.25) or 0.25)
        elif step <= 2:
            abs_cap = unit * float(getattr(self, "max_absorb_frac_unit", 0.25) or 0.25)
        else:
            # Deep steps: minimal absorb so remaining ladder stays fundable
            abs_cap = min(unit * 0.15, float(getattr(self, "max_absorb_frac_unit", 0.25) or 0.25) * unit)
        absorbed = min(absorbed, abs_cap)
        if absorbed < 1.0 and R >= 1.0 and (base + 1.0) <= max_x + 1e-9:
            absorbed = min(R, unit, abs_cap)
        absorbed = float(max(0.0, math.floor(absorbed)))
        new_stake = float(max(base, base + absorbed))
        if new_stake > max_x + 1e-9:
            new_stake = float(max(base, math.floor(max_x)))
            absorbed = max(0.0, new_stake - base)
        new_pending = round(max(0.0, R - absorbed), 2)
        reason = (
            f"step={step}/{M} base={base:.0f} absorb={absorbed:.0f} "
            f"stake={new_stake:.0f} pending {R:.0f}→{new_pending:.0f} "
            f"max_x={max_x:.0f} frac={frac:.2f}"
        )
        return {
            "absorbed": absorbed,
            "new_stake": new_stake,
            "new_pending": new_pending,
            "reason": reason,
            "max_affordable": max_x,
            "full_clear_stake": full_clear,
        }

    def compute_intelligent_injection_trigger(
        self,
        martingale_step: int,
        current_M: int,
        start_stake: float,
        balance: float,
    ) -> dict:
        """
        Dynamic injection point: lower (inject earlier) when remaining ladder may exceed
        affordable capital; raise (inject later) when bankroll is abundant.

        Config (injector section):
          trigger_after_losses / trigger_min / trigger_max
          injection_budget_fraction (default 0.15 of balance as soft injector envelope)
        """
        inj_cfg = self.config.get("injector") if isinstance(self.config.get("injector"), dict) else {}
        base_trig = int(inj_cfg.get("trigger_after_losses", 4) or 4)
        t_min = int(inj_cfg.get("trigger_min", inj_cfg.get("intelligence", {}).get("trigger_min", 2) if isinstance(inj_cfg.get("intelligence"), dict) else 2) or 2)
        t_max = int(inj_cfg.get("trigger_max", inj_cfg.get("intelligence", {}).get("trigger_max", 8) if isinstance(inj_cfg.get("intelligence"), dict) else 8) or 8)
        # Prefer nested intelligence block if present
        intel = inj_cfg.get("intelligence") if isinstance(inj_cfg.get("intelligence"), dict) else {}
        if intel.get("trigger_min") is not None:
            t_min = int(intel.get("trigger_min", t_min))
        if intel.get("trigger_max") is not None:
            t_max = int(intel.get("trigger_max", t_max))
        t_min = max(1, min(t_min, 12))
        t_max = max(t_min, min(t_max, 15))
        base_trig = max(t_min, min(t_max, base_trig))

        step = max(0, int(martingale_step))
        M = max(1, int(current_M))
        S = max(1.0, float(start_stake or 1.0))
        bal = max(0.0, float(balance or 0.0))

        # Cost to finish remaining depth from NEXT loss (step already counts losses in sequence)
        remaining = max(0, M - step)
        # next stake = S * 2^step ; sum of next `remaining` stakes = next * (2^remaining - 1)
        next_stake = S * (2 ** step)
        remaining_cost = next_stake * ((2 ** remaining) - 1) if remaining > 0 else 0.0

        # Injector envelope from capital hierarchy / config
        inj_budget = 0.0
        try:
            if hasattr(self.engine, "allocate_system_capital"):
                al = self.engine.allocate_system_capital(bal)
                inj_budget = float(al.get("injector", 0.0) or 0.0)
        except Exception:
            pass
        frac = float(inj_cfg.get("injection_budget_fraction", 0.15) or 0.15)
        if inj_budget <= 0:
            inj_budget = bal * frac

        # Headroom after keeping a full P1 ladder buffer
        try:
            al2 = self.engine.allocate_system_capital(bal) if hasattr(self.engine, "allocate_system_capital") else {}
            p1_need = float(al2.get("p1_full_cost", S * ((2 ** M) - 1)) or 0.0)
        except Exception:
            p1_need = S * ((2 ** M) - 1)
        free_headroom = max(0.0, bal - p1_need * 0.5)

        # Decision: lower inject trigger when ladder is deepening / capital pressure rises.
        # Do not wait for hist-max cold — mid-sequence path support is intentional.
        pressure = remaining_cost / max(1.0, free_headroom + inj_budget)
        inj_cfg_p = inj_cfg  # noqa: local alias
        p_hi = float(inj_cfg.get("pressure_threshold", 0.75) or 0.75)
        if pressure >= max(1.0, p_hi + 0.25) or (step >= 2 and pressure >= p_hi):
            trigger = t_min
            reason = (
                f"early-path: step={step} rem_cost={remaining_cost:.0f} "
                f"headroom+inj={free_headroom+inj_budget:.0f} pressure={pressure:.2f}"
            )
        elif pressure >= max(0.55, p_hi - 0.15) or step >= 3:
            trigger = max(t_min, base_trig - 1)
            reason = f"advance: pressure={pressure:.2f} step={step}"
        elif bal >= p1_need * 8 and step < 2:
            # Very rich and still early — can wait one extra loss
            trigger = min(t_max, base_trig + 1)
            reason = f"defer: abundant capital bal={bal:.0f}"
        else:
            trigger = base_trig
            reason = f"base: pressure={pressure:.2f}"

        trigger = max(t_min, min(t_max, int(trigger)))
        return {
            "trigger": trigger,
            "trigger_min": t_min,
            "trigger_max": t_max,
            "base": base_trig,
            "remaining_cost": round(remaining_cost, 2),
            "injector_budget": round(inj_budget, 2),
            "pressure": round(pressure, 3),
            "reason": reason,
        }

    def _sync_injector_balance(self):
        """Synchronizes current balance to FinalStakeInjector to refresh eligibility without resetting ongoing sequences."""
        if not getattr(self, "injector", None):
            return
        if self.dry_run:
            bal = self.dry_run_balance
        else:
            bal = self.current_balance if self.current_balance is not None else self.real_balance
        if bal is None or bal <= 0:
            return
        try:
            self.injector.refresh_eligibility(Decimal(str(bal)))
        except Exception as e:
            logger.debug(f"💉 [Injector] Balance sync failed: {e}")

    def _reconcile_injector_pending_bet(self):
        """Reconciles an un-settled injection bet across container restarts or startup."""
        if not getattr(self, "injector", None):
            return
        pending = self.injector.pending_bet
        if not pending or pending.status != "submitted":
            return
        try:
            r_num = int(pending.round_number)
            recent_rounds = db_manager.get_recent_rounds(limit=10)
            target = next(
                (
                    r for r in recent_rounds
                    if int(r.get("round_number", r.get("round_no", -1))) == r_num
                    and (r.get("crash_multiplier") is not None or r.get("crash_point") is not None)
                ),
                None
            )
            if target:
                crash_val = float(target.get("crash_multiplier", target.get("crash_point", 0.0)))
                won = (crash_val >= 2.0)
                inj_amt = Decimal(pending.injection_stake)
                logger.info(f"💉 [Injector] Startup reconciliation for round #{r_num}: crash={crash_val:.2f}x -> {'WON' if won else 'LOST'}")
                self.injector.settle("win" if won else "loss", injected_amount=inj_amt, bet_id=pending.bet_id)
            else:
                logger.warning(f"💉 [Injector] Pending bet for round #{r_num} could not be resolved from DB rounds.")
        except Exception as e:
            logger.error(f"💉 [Injector] Pending bet reconciliation error: {e}")

    def get_health_status_data(self) -> dict:
        """Generates comprehensive structured JSON telemetry for the health check endpoint."""
        now_ts = datetime.utcnow().isoformat()
        mem_mb = get_process_memory_mb()
        db_healthy = True
        try:
            conn = db_manager.get_db_connection()
            c = conn.cursor()
            c.execute("SELECT 1")
        except Exception:
            db_healthy = False

        # Check configuration file drift
        drift_detected, _ = self.check_config_drift(notify_telegram=False)

        cur_bal = self.current_balance or 0.0
        open_bal = self.opening_balance or cur_bal
        res_prof = float(getattr(self, "reserved_profits_banked", 0.0))
        # Equity = ledger only; vault is ring-fenced subset (never bal+vault)
        equity = float(cur_bal or 0.0)
        wagerable = max(0.0, round(equity - res_prof, 2))
        pk_bal = float(getattr(self, "_peak_balance", cur_bal))
        drawdown_kes = max(0.0, pk_bal - cur_bal)
        drawdown_pct = (drawdown_kes / pk_bal * 100.0) if pk_bal > 0 else 0.0
        sl_advisor = self.engine.get_stop_loss_advisor_metrics(cur_bal) if hasattr(self.engine, "get_stop_loss_advisor_metrics") else {}

        status = {
            "status": "healthy" if db_healthy else "degraded",
            "timestamp": now_ts,
            "version": str(self.config.get("bot", {}).get("version", "15.2.0")),
            "operating_mode": "DRY_RUN" if self.dry_run else "LIVE",
            "auto_bet_enabled": bool(self.auto_bet_enabled),
            "memory_usage_mb": mem_mb,
            "memory_limit_mb": self.memory_limit_mb,
            "config_drift_detected": bool(drift_detected),
            "config_file": str(self.config_file_path),
            "balance": {
                "opening": self.opening_balance,
                "current": self.current_balance,
                "reserved_profits_banked": res_prof,
                "wagerable": wagerable,
                "p2_generation_budget": float(getattr(self, "p2_generation_budget", 0.0) or 0.0),
                "total_equity": equity,
                "peak_balance": pk_bal,
                "drawdown_kes": round(drawdown_kes, 2),
                "drawdown_pct": round(drawdown_pct, 2),
                "last_balance_event": getattr(self, "_last_balance_event_type", "BASELINE_INITIALIZED"),
                "total_external_deposits": getattr(self, "total_external_deposits", 0.0),
                "total_external_withdrawals": getattr(self, "total_external_withdrawals", 0.0),
            },
            "reserved_profits_banked": res_prof,
            "total_equity": equity,
            "peak_balance": pk_bal,
            "drawdown_kes": round(drawdown_kes, 2),
            "drawdown_pct": round(drawdown_pct, 2),
            "database_healthy": db_healthy,
            "panels_detected": len(self.panels),
            "strategy": {
                "base_unit": float(self.engine.base_unit),
                "min_stake": float(self.min_stake),
                "current_streak": int(self.engine.current_streak),
                "current_T": int(self.engine.current_T),
                "current_M": int(self.engine.current_M),
                "active_sequence": bool(self.engine.active_bet_sequence),
                "martingale_step": int(self.engine.martingale_step),
                "profit": float(self.engine.profit),
                "last_signal": str(self.last_signal),
                "last_stake": float(self.last_stake),
                "last_reason": str(self.last_reason),
                "stop_loss_advisor": sl_advisor,
            },
            "recovery": {
                "enabled": bool(self.recovery_enabled),
                "pending_stake": float(self._pending_recovery_stake),
            },
            "session_lock": {
                "is_profit_target_locked": bool(getattr(self, "is_profit_target_locked", False)),
                "is_stop_loss_locked": bool(getattr(self, "is_stop_loss_locked", False)),
                "session_active": bool(getattr(self.engine, "session_active", True)),
                "session_lock_reason": str(getattr(self, "session_lock_reason", "")),
                "profit_retain_fraction": float(getattr(self, "profit_retain_fraction", 0.50)),
                "auto_roll_forward": bool(getattr(self, "auto_roll_forward", False)),
                "total_realized_profit_locked": float(getattr(self, "total_realized_profit_locked", 0.0)),
                "last_profit_target_hit_amount": float(getattr(self, "last_profit_target_hit_amount", 0.0)),
            },
            "depth_win_tracker": self.depth_tracker.get_summary() if hasattr(self, "depth_tracker") and self.depth_tracker else {},
            "sequence_pattern_tracker": self.seq_pattern_tracker.get_summary() if hasattr(self, "seq_pattern_tracker") and self.seq_pattern_tracker else {},
            "chaos_step_classifier": self.chaos_step_classifier.get_summary() if hasattr(self, "chaos_step_classifier") and self.chaos_step_classifier else {},
            "cold_prehit_monitor": self.cold_monitor.get_summary() if hasattr(self, "cold_monitor") and self.cold_monitor else {},
            "iid_evidence_engine": {
                "empirical_p_cold": getattr(self.iid_engine, "p_cold", 0.51),
                "total_samples": getattr(self.iid_engine, "total_samples", 0),
            } if hasattr(self, "iid_engine") and self.iid_engine else {},
            "sequence_hazard_engine": {
                "p_cold": getattr(self.hazard_engine, "p_cold", 0.51),
            } if hasattr(self, "hazard_engine") and self.hazard_engine else {},
            "capital_trajectory_analyzer": (
                self.trajectory_analyzer.get_trajectory_diagnosis()
                if hasattr(self, "trajectory_analyzer") and self.trajectory_analyzer
                else {}
            ),
            "injector_intelligence": (
                self.injector.advisor.get_summary()
                if getattr(self, "injector", None) is not None and getattr(self.injector, "advisor", None) is not None
                else {}
            ),
            "telegram_health": (
                self.get_telegram_health_status()
                if hasattr(self, "get_telegram_health_status")
                else {}
            ),
        }
        return status

    get_status_dict = get_health_status_data

    def _init_error_log(self):
        """Creates the betting error CSV log with appropriate headers if it doesn't exist."""
        if not os.path.exists(BETTING_ERRORS_PATH):
            try:
                with open(BETTING_ERRORS_PATH, "w", newline="", encoding="utf-8") as f:
                    writer = csv.writer(f)
                    writer.writerow([
                        "timestamp", "round_id", "panel_index", "action", 
                        "error_type", "message", "stake", "target_multiplier"
                    ])
                logger.info(f"📁 Created new betting error log file at {BETTING_ERRORS_PATH}")
            except Exception as e:
                logger.error(f"❌ Failed to initialize betting error log: {e}")

    def log_error(self, action: str, error_type: str, message: str, panel_index: int = -1, stake: float = 0.0, target_mult: float = 0.0):
        """Logs a betting error to the dedicated CSV log."""
        timestamp = datetime.utcnow().isoformat()
        round_id = getattr(self, "current_round_no", 0)
        logger.error(f"🚨 Betting Error [{error_type}] during '{action}' on Panel #{panel_index + 1}: {message}")
        try:
            with _file_lock:
                with open(BETTING_ERRORS_PATH, "a", newline="", encoding="utf-8") as f:
                    writer = csv.writer(f)
                    writer.writerow([
                        timestamp, round_id, panel_index, action, 
                        error_type, message, round(stake, 2), round(target_mult, 2)
                    ])
        except Exception as e:
            logger.error(f"❌ Failed to append to betting error log: {e}")

    def get_calibrated_win_probability(self, signal: str = "BET") -> float:
        """
        Computes calibrated empirical win probability from recent SQLite bet outcomes.
        Uses Laplace smoothing against baseline p_hit and configured prior weight.
        """
        try:
            kelly_cfg = self.config.get("kelly") if isinstance(self.config.get("kelly"), dict) else {}
            prior_p = float(kelly_cfg.get("baseline_hit_prob", 0.485))
            prior_weight = float(kelly_cfg.get("calibration_prior_weight", 20.0))

            conn = db_manager.get_db_connection()
            c = conn.cursor()
            c.execute('''
                SELECT outcome FROM bets 
                WHERE outcome IN ('win', 'loss') 
                ORDER BY id DESC LIMIT 200
            ''')
            rows = c.fetchall()
            if not rows:
                return prior_p
            wins = sum(1 for r in rows if r['outcome'] == 'win')
            total = len(rows)
            calibrated_p = (wins + prior_p * prior_weight) / (total + prior_weight)
            return max(0.35, min(0.65, calibrated_p))
        except Exception as e:
            logger.warning(f"⚠️ Could not compute calibrated probability: {e}")
            return 0.485

    def run_walk_forward_validation(self) -> float:
        """
        Performs walk-forward validation on past prediction logs in SQLite.
        Returns rolling BET signal precision over recent rounds and activates defensive posture if precision drops.
        """
        try:
            val_cfg = self.config.get("validation") if isinstance(self.config.get("validation"), dict) else {}
            wf_window = int(val_cfg.get("walk_forward_window", 300))
            min_samples = int(val_cfg.get("min_samples", 30))
            defensive_threshold = float(val_cfg.get("defensive_precision_threshold", 0.42))

            conn = db_manager.get_db_connection()
            c = conn.cursor()
            c.execute('''
                SELECT p.signal, b.outcome, p.disparity
                FROM predictions p
                JOIN bets b ON p.round_number = b.round_number
                WHERE b.outcome IN ('win', 'loss')
                ORDER BY p.id DESC LIMIT ?
            ''', (wf_window,))
            val_rows = c.fetchall()
            if len(val_rows) >= min_samples:
                bet_rows = [r for r in val_rows if r['signal'] == 'BET']
                if bet_rows:
                    precision = sum(1 for r in bet_rows if r['outcome'] == 'win') / float(len(bet_rows))
                    logger.info(f"📊 [Walk-Forward Signal Validation] Precision={precision*100:.1f}% over {len(bet_rows)} BET signals")
                    
                    if precision < defensive_threshold:
                        self.defensive_mode = True
                        logger.warning(
                            f"⚠️ [Walk-Forward Alert] Rolling BET signal precision ({precision*100:.1f}%) "
                            f"is below defensive threshold ({defensive_threshold*100:.1f}%). Defensive mode ENABLED."
                        )
                    else:
                        self.defensive_mode = False
                    return precision
            self.defensive_mode = False
            return 0.50
        except Exception as e:
            logger.debug(f"Walk-forward validation check skipped: {e}")
            self.defensive_mode = False
            return 0.50

    def _evaluate_panel_authorizations(self, *, panels_info: list = None) -> Dict[str, Any]:
        """
        Single authoritative evaluation of every mandatory Panel 1 and Panel 2
        execution safety gate before publishing betting_status.json / signal_state.json.

        Guarantees:
        - A panel can NEVER report BET or approved_stake > 0 unless it passed every
          mandatory gate applicable to it.
        - A blocking restriction recorded in risk_restrictions can NEVER coexist
          with an actionable BET for the affected panel(s).
        - Approved stake is the exact whole-KES post-gate authorized stake (never
          an un-gated proposed or cached stake).
        - Informational tags (e.g. dry_run_virtual_mode) and absent advisory
          research engines (fusion/hunter/missing tail_lock) never block valid BETs.
        """
        sg_enabled = bool(getattr(self, "_sg_enabled", True))
        sg_frozen = bool(getattr(self, "_sg_freeze_new", False)) and sg_enabled
        profit_locked = bool(getattr(self, "is_profit_target_locked", False))
        stop_loss_locked = bool(getattr(self, "is_stop_loss_locked", False))
        session_active = bool(getattr(getattr(self, "engine", None), "session_active", True))
        tail_lock_status = getattr(self, "_last_tail_lock_pub", None)
        tail_lock_active = bool(isinstance(tail_lock_status, dict) and tail_lock_status.get("active"))
        auto_bet = bool(getattr(self, "auto_bet_enabled", False))
        dry_run = bool(getattr(self, "dry_run", True))
        scraper = getattr(self, "scraper", None)
        sys_mode = str(getattr(scraper, "system_mode", "RUNNING") or "RUNNING").upper() if scraper is not None else "RUNNING"
        eff_panels = panels_info if panels_info is not None else list(getattr(self, "panels", None) or [])
        panels_count = len(eff_panels)

        p1_enabled = bool(getattr(self, "panel1_enabled", True))
        p2_enabled = bool(getattr(self, "panel2_enabled", True))
        p1_unknown = bool(getattr(self, "_p1_unknown_order", False))
        p2_unknown = bool(getattr(self, "_p2_unknown_order", False))
        exec_adapter = getattr(self, "exec_adapter", None)

        def _check_panel_adapter_readiness(adapter: Any, panel_id: str) -> Dict[str, Any]:
            """Stateless, fail-closed execution-adapter readiness check for a single panel.

            Never caches or reuses prior results, never swallows exceptions, requires an
            exact 2-tuple/list with a strict bool first element, and logs only exception
            class names so sensitive runtime data or credentials are never exposed.
            """
            prefix = "p1" if panel_id == "P1" else "p2"
            can_prepare_fn = getattr(adapter, "can_prepare", None) if adapter is not None else None
            if not callable(can_prepare_fn):
                logger.error(
                    f"🛑 [ADAPTER READINESS] {panel_id} execution adapter unavailable; failing closed."
                )
                return {
                    "ready": False,
                    "block_code": f"{prefix}_adapter_unavailable",
                    "status": "UNAVAILABLE",
                    "detail": "adapter_missing_or_no_can_prepare",
                }
            try:
                resp = can_prepare_fn(panel_id)
            except Exception as exc:
                exc_type = type(exc).__name__
                logger.error(
                    f"🛑 [ADAPTER READINESS] {panel_id} can_prepare raised {exc_type}; failing closed."
                )
                return {
                    "ready": False,
                    "block_code": f"{prefix}_adapter_check_failed",
                    "status": "EXCEPTION",
                    "detail": f"exception:{exc_type}",
                }
            if not isinstance(resp, (tuple, list)) or len(resp) != 2 or not isinstance(resp[0], bool):
                resp_type = type(resp).__name__
                logger.error(
                    f"🛑 [ADAPTER READINESS] {panel_id} can_prepare returned malformed response ({resp_type}); failing closed."
                )
                return {
                    "ready": False,
                    "block_code": f"{prefix}_adapter_check_failed",
                    "status": "INVALID_RESPONSE",
                    "detail": f"invalid_response_type:{resp_type}",
                }
            can_prep, prep_why = resp[0], resp[1]
            if can_prep is False:
                why_text = str(prep_why or "").strip()
                if "UNKNOWN" in why_text.upper():
                    logger.warning(
                        f"🛑 [ADAPTER READINESS] {panel_id} blocked by UNKNOWN order state."
                    )
                    return {
                        "ready": False,
                        "block_code": f"{prefix}_unknown_order_lock",
                        "status": "UNKNOWN_ORDER",
                        "detail": "panel_blocked_unknown_order",
                    }
                logger.warning(
                    f"🛑 [ADAPTER READINESS] {panel_id} denied preparation by execution adapter."
                )
                return {
                    "ready": False,
                    "block_code": f"{prefix}_adapter_not_ready",
                    "status": "DENIED",
                    "detail": "adapter_denied_prepare",
                }
            return {
                "ready": True,
                "block_code": "",
                "status": "READY",
                "detail": "OK",
            }

        p1_adapter_readiness = _check_panel_adapter_readiness(exec_adapter, "P1")
        p2_adapter_readiness = _check_panel_adapter_readiness(exec_adapter, "P2")

        # Extract CRA state (honoring shadow_mode so shadow CRA never falsely vetoes)
        cra_obj = getattr(self, "last_capital_risk_decision", None)
        cra_dict = cra_obj.to_dict() if (cra_obj is not None and hasattr(cra_obj, "to_dict")) else None
        cra_shadow = bool(getattr(getattr(self, "capital_risk", None), "shadow_mode", False))
        cra_action = ""
        cra_risk_level = ""
        cra_max_stake: Optional[float] = None
        cra_budget_frac: Optional[float] = None
        cra_allow_secondary = True
        if cra_obj is not None:
            raw_act = getattr(cra_obj, "action", None)
            cra_action = str(getattr(raw_act, "value", raw_act) or "").upper()
            raw_rl = getattr(cra_obj, "risk_level", None)
            cra_risk_level = str(getattr(raw_rl, "value", raw_rl) or "").upper()
            raw_ms = getattr(cra_obj, "max_stake", None)
            if raw_ms is not None:
                try:
                    ms_val = float(raw_ms)
                    cra_max_stake = ms_val if math.isfinite(ms_val) else 0.0
                except (TypeError, ValueError):
                    cra_max_stake = 0.0
            raw_bf = getattr(cra_obj, "risk_budget_fraction", None)
            if raw_bf is not None:
                try:
                    bf_val = float(raw_bf)
                    cra_budget_frac = bf_val if math.isfinite(bf_val) else None
                except (TypeError, ValueError):
                    cra_budget_frac = None
            if hasattr(cra_obj, "allow_secondary"):
                cra_allow_secondary = bool(getattr(cra_obj, "allow_secondary"))
        elif isinstance(cra_dict, dict):
            cra_action = str(cra_dict.get("action") or "").upper()
            cra_risk_level = str(cra_dict.get("risk_level") or "").upper()

        # Raw strategy signals
        p1_raw_sig = str(getattr(self, "last_signal", "WAIT") or "WAIT").upper()
        p1_raw_act = (
            "BET" if p1_raw_sig == "BET"
            else ("STOP" if p1_raw_sig == "STOP"
                  else ("UNKNOWN_RECONCILE" if p1_raw_sig == "UNKNOWN_RECONCILE"
                        else ("FAILED_CLICK" if p1_raw_sig == "FAILED_CLICK" else "WAIT")))
        )
        p1_proposed_stake = float(getattr(self, "last_stake", 0.0) or 0.0) if p1_raw_act == "BET" else 0.0
        p2_state_str = str(getattr(self, "sec_state", "IDLE") or "IDLE")
        p2_wants_bet = p2_state_str in ("WAITING_BET_1", "BET_1_PENDING", "COMPOUNDING", "COMPOUNDING_PENDING")
        p2_raw_act = "BET" if p2_wants_bet else "WAIT"
        p2_proposed_stake = float(getattr(self, "sec_current_stake", 0.0) or 0.0) if p2_wants_bet else 0.0

        # Canonical stake / reserve parameters
        min_stake = max(1, int(getattr(self, "min_stake", 1) or 1))
        bare_min = float(getattr(self, "bare_min_balance", 0.0) or 0.0)
        bal_known = getattr(self, "current_balance", None) is not None
        cur_b = float(self.current_balance) if bal_known else 0.0
        res_b = float(getattr(self, "reserved_profits_banked", 0.0) or 0.0)
        wagerable = max(0.0, cur_b - res_b)

        # Build canonical risk_restrictions list
        restrictions: List[str] = []
        global_blocks: List[str] = []
        p1_blocks: List[str] = []
        p2_blocks: List[str] = []

        if dry_run:
            restrictions.append("dry_run_virtual_mode")
        if sg_frozen:
            global_blocks.append("settlement_guard_frozen")
        if profit_locked:
            global_blocks.append("profit_target_locked")
        if stop_loss_locked:
            global_blocks.append("stop_loss_locked")
        if not session_active:
            global_blocks.append("session_inactive")
        if tail_lock_active:
            global_blocks.append("tail_lock_active")
        if auto_bet and sys_mode != "RUNNING":
            global_blocks.append("system_mode_not_running")
        if auto_bet and panels_count == 0:
            global_blocks.append("panels_unavailable")
        if cra_obj is not None and not cra_shadow:
            if cra_action in ("STOP", "FREEZE", "BLOCK", "DENY", "HOLD"):
                global_blocks.append("cra_blocked")
            elif cra_max_stake is not None and cra_max_stake <= 0:
                global_blocks.append("cra_zero_max_stake")

        # Panel 1 mandatory gates
        if not p1_enabled:
            p1_blocks.append("panel1_disabled")
        if p1_unknown:
            p1_blocks.append("p1_unknown_order_lock")
        if not p1_adapter_readiness["ready"]:
            _p1_ac = p1_adapter_readiness["block_code"]
            if _p1_ac and _p1_ac not in p1_blocks:
                p1_blocks.append(_p1_ac)
        if cra_obj is not None and not cra_shadow and cra_action == "NO_NEW_SEQUENCE":
            if not bool(getattr(getattr(self, "engine", None), "active_bet_sequence", False)):
                p1_blocks.append("p1_cra_no_new_sequence")
        if auto_bet and panels_count == 1 and not p2_enabled:
            pass
        elif auto_bet and panels_count < 1:
            p1_blocks.append("p1_panel_unavailable")

        p1_post_gate = getattr(self, "_last_p1_authorized_stake", None)
        p1_cand_stake = float(p1_post_gate) if p1_post_gate is not None else p1_proposed_stake
        if not math.isfinite(p1_cand_stake) or p1_cand_stake < 0:
            p1_cand_stake = 0.0
        p1_approved_int = float(math.floor(p1_cand_stake + 1e-9)) if p1_cand_stake > 0 else 0.0
        if cra_obj is not None and not cra_shadow and cra_max_stake is not None and cra_max_stake > 0:
            p1_approved_int = float(math.floor(min(p1_approved_int, cra_max_stake) + 1e-9))

        if p1_raw_act == "BET":
            if p1_post_gate is not None and float(p1_post_gate) <= 0:
                p1_blocks.append("p1_below_min_stake")
            elif p1_approved_int < min_stake:
                p1_blocks.append("p1_below_min_stake")
            elif bal_known:
                headroom_p1 = wagerable - 5.0
                if cur_b < bare_min or cur_b < p1_approved_int or (p1_post_gate is None and p1_approved_int > headroom_p1):
                    p1_blocks.append("p1_insufficient_capital")

        # Panel 1 effective result
        all_p1_blocks = list(dict.fromkeys(global_blocks + p1_blocks))
        p1_authorized = bool(
            p1_raw_act == "BET"
            and p1_approved_int >= min_stake
            and len(all_p1_blocks) == 0
        )
        p1_effective_action = "BET" if p1_authorized else (p1_raw_act if p1_raw_act != "BET" else "WAIT")
        p1_approved_stake = p1_approved_int if p1_authorized else 0.0

        # Panel 2 mandatory gates
        if not p2_enabled:
            p2_blocks.append("panel2_disabled")
        if p2_unknown:
            p2_blocks.append("p2_unknown_order_lock")
        if not p2_adapter_readiness["ready"]:
            _p2_ac = p2_adapter_readiness["block_code"]
            if _p2_ac and _p2_ac not in p2_blocks:
                p2_blocks.append(_p2_ac)
        if cra_obj is not None and not cra_shadow:
            if (
                cra_risk_level in ("HIGH", "EXTREME")
                or (cra_budget_frac is not None and cra_budget_frac < 0.50)
                or (not cra_allow_secondary)
                or cra_action == "WAIT"
            ):
                p2_blocks.append("p2_cra_denied")
        if auto_bet and panels_count < 2 and p2_wants_bet and not bool(getattr(self, "dry_run", True)):
            p2_blocks.append("p2_panel_unavailable")

        p2_post_gate = getattr(self, "_last_p2_authorized_stake", None)
        p2_cand_stake = float(p2_post_gate) if p2_post_gate is not None else p2_proposed_stake
        if not math.isfinite(p2_cand_stake) or p2_cand_stake < 0:
            p2_cand_stake = 0.0
        p2_approved_int = float(math.floor(p2_cand_stake + 1e-9)) if p2_cand_stake > 0 else 0.0
        if cra_obj is not None and not cra_shadow and cra_max_stake is not None and cra_max_stake > 0:
            p2_cra_cap = max(0.0, cra_max_stake - p1_approved_stake)
            p2_approved_int = float(math.floor(min(p2_approved_int, p2_cra_cap) + 1e-9))

        if p2_raw_act == "BET":
            if p2_post_gate is not None and float(p2_post_gate) <= 0:
                p2_blocks.append("p2_below_min_stake")
            elif p2_approved_int < min_stake:
                p2_blocks.append("p2_below_min_stake")
            elif bal_known:
                headroom_p2 = wagerable - 5.0 - p1_approved_stake
                if (
                    cur_b < bare_min
                    or cur_b < (p1_approved_stake + p2_approved_int)
                    or (p2_post_gate is None and p2_approved_int > headroom_p2)
                ):
                    p2_blocks.append("p2_insufficient_capital")

        all_p2_blocks = list(dict.fromkeys(global_blocks + p2_blocks))
        p2_authorized = bool(
            p2_raw_act == "BET"
            and p2_approved_int >= min_stake
            and len(all_p2_blocks) == 0
        )
        p2_effective_action = "BET" if p2_authorized else "WAIT"
        p2_approved_stake = p2_approved_int if p2_authorized else 0.0

        # Consolidate all restrictions for risk_restrictions field (deduped)
        for code in global_blocks + p1_blocks + p2_blocks:
            if code not in restrictions:
                restrictions.append(code)

        disagreements: List[str] = []
        fusion_snap = getattr(self, "_last_fusion", None)
        if isinstance(fusion_snap, dict) and fusion_snap.get("decision_eligible") is False:
            disagreements.append("fusion_not_decision_eligible")
        if ("cra_blocked" in global_blocks or "cra_zero_max_stake" in global_blocks) and p1_raw_sig == "BET":
            disagreements.append(f"cra_blocked_strategy_bet:{(cra_dict or {}).get('reason', '')}")
        if p1_raw_act == "BET" and not p1_authorized:
            disagreements.append(f"p1_safety_suppressed:{','.join(all_p1_blocks)}")
        if p2_raw_act == "BET" and not p2_authorized:
            disagreements.append(f"p2_safety_suppressed:{','.join(all_p2_blocks)}")

        return {
            "sg_frozen": sg_frozen,
            "sg_enabled": sg_enabled,
            "tail_lock_status": tail_lock_status,
            "cra_dict": cra_dict,
            "restrictions": restrictions,
            "global_blocks": global_blocks,
            "p1_blocks": all_p1_blocks,
            "p2_blocks": all_p2_blocks,
            "p1_adapter_readiness": p1_adapter_readiness,
            "p2_adapter_readiness": p2_adapter_readiness,
            "disagreements": disagreements,
            "p1_raw_sig": p1_raw_sig,
            "p1_raw_act": p1_raw_act,
            "p1_proposed_stake": p1_proposed_stake,
            "p1_action": p1_effective_action,
            "p1_approved_stake": p1_approved_stake,
            "p1_authorized": p1_authorized,
            "p2_state_str": p2_state_str,
            "p2_raw_act": p2_raw_act,
            "p2_proposed_stake": p2_proposed_stake,
            "p2_action": p2_effective_action,
            "p2_approved_stake": p2_approved_stake,
            "p2_authorized": p2_authorized,
            "lifecycle_state": "DECISION_READY" if (p1_authorized or p2_authorized) else "WAIT_BLOCKED",
            "authorization_stage": (
                "AUTO_EXECUTION" if (auto_bet and (p1_authorized or p2_authorized))
                else ("FINAL_MANUAL_DIRECTIVE" if (p1_authorized or p2_authorized) else "BLOCKED")
            ),
        }

    def save_status(self, panels_info: list = None):
        """Saves current Betting Manager state & UI Monitor results to a JSON file."""
        try:
            cur_b = float(self.current_balance) if self.current_balance is not None else 0.0
            res_b = float(getattr(self, "reserved_profits_banked", 0.0))
            pk_b = float(getattr(self, "_peak_balance", cur_b))
            intel_snap = self.get_intelligence_snapshot() if hasattr(self, "get_intelligence_snapshot") else None
            sg_pending = len(getattr(self, "_sg_pending_credits", []) or [])
            sg_gap = float(getattr(self, "_sg_cumulative_gap", 0.0) or 0.0)
            hunter_status = {
                "state": str(getattr(self, "hunter_state", "IDLE") or "IDLE"),
                "tier": str(getattr(self, "hunter_tier", "A") or "A"),
                "target": float(getattr(self, "hunter_target", 10.0) or 10.0),
                "stake": float(getattr(self, "hunter_current_stake", 0.0) or 0.0),
                "step": int(getattr(self, "hunter_step", 0) or 0),
                "score": float(getattr(self, "hunter_last_score", 0.0) or 0.0),
                "shadow": bool(getattr(self, "hunter_shadow", True)),
                "budget_a": float(getattr(self, "hunter_budget_remaining", 0.0) or 0.0),
                "budget_b": float(getattr(self, "hunter_budget_b_remaining", 0.0) or 0.0),
                "transition": str(getattr(self, "_hc_last_transition", "") or ""),
                "arm_reason": str(getattr(self, "hunter_arm_reason", "") or ""),
            }
            auth_eval = self._evaluate_panel_authorizations(panels_info=panels_info)
            sg_frozen = auth_eval["sg_frozen"]
            tail_lock_status = auth_eval["tail_lock_status"]
            cra_dict = auth_eval["cra_dict"]
            restrictions = auth_eval["restrictions"]
            disagreements = auth_eval["disagreements"]
            p1_raw_sig = auth_eval["p1_raw_sig"]
            p1_act = auth_eval["p1_action"]
            p1_stk = auth_eval["p1_approved_stake"]
            p1_authorized = auth_eval["p1_authorized"]
            p2_state_str = auth_eval["p2_state_str"]
            p2_act = auth_eval["p2_action"]
            p2_stk = auth_eval["p2_approved_stake"]
            p2_authorized = auth_eval["p2_authorized"]
            lc_state = auth_eval["lifecycle_state"]
            auth_stage = auth_eval["authorization_stage"]
            r_num = int(getattr(getattr(self, "scraper", None), "round_number", 0) or 0)
            comp_r = int(getattr(self, "_last_completed_round_number", r_num) or 0)
            targ_r = comp_r + 1 if comp_r > 0 else (r_num + 1 if r_num > 0 else 0)
            p1_step = int(getattr(self.engine, "martingale_step", 0))
            p1_max_step = int(getattr(self.engine, "current_M", getattr(self.engine, "base_M", 0)) or 0)
            p2_tgt = float(getattr(self, "sec_target_multiplier", 2.0) or 2.0)
            p2_step = int(getattr(self, "sec_compound_step", 0) or 0)
            p2_max_step = int(getattr(self, "sec_target_rounds", 0) or 0)
            fusion_snap = getattr(self, "_last_fusion", None)
            authoritative_decision = None
            if _build_decision_snapshot is not None:
                authoritative_decision = _build_decision_snapshot(
                    completed_round_number=comp_r,
                    target_round_number=targ_r,
                    last_crash_multiplier=getattr(self, "_last_crash_multiplier", None),
                    completed_at_utc=getattr(self, "_last_completed_at_utc", None),
                    crash_detected_epoch=getattr(self, "_last_crash_detected_epoch", None),
                    dry_run=bool(self.dry_run),
                    auto_bet_enabled=bool(self.auto_bet_enabled),
                    lifecycle_state=lc_state,
                    authorization_stage=auth_stage,
                    panel1={
                        "action": p1_act,
                        "approved_stake": p1_stk,
                        "proposed_stake": auth_eval["p1_proposed_stake"],
                        "target_multiplier": 2.00,
                        "step": p1_step,
                        "max_step": p1_max_step,
                        "state": p1_raw_sig,
                        "authorized": p1_authorized,
                        "shadow_only": False,
                        "blocking_reasons": auth_eval["p1_blocks"],
                        "reason": str(getattr(self, "last_reason", "") or ""),
                    },
                    panel2={
                        "action": p2_act,
                        "approved_stake": p2_stk,
                        "proposed_stake": auth_eval["p2_proposed_stake"],
                        "target_multiplier": p2_tgt,
                        "step": p2_step,
                        "max_step": p2_max_step,
                        "state": p2_state_str,
                        "authorized": p2_authorized,
                        "shadow_only": False,
                        "blocking_reasons": auth_eval["p2_blocks"],
                        "reason": f"sec_state={p2_state_str}",
                    },
                    hunter=hunter_status,
                    tm_policy={
                        "current_T": int(getattr(self.engine, "current_T", 0) or 0),
                        "current_M": int(getattr(self.engine, "current_M", 0) or 0),
                        "base_T": int(getattr(self.engine, "base_T", 0) or 0),
                        "base_M": int(getattr(self.engine, "base_M", 0) or 0),
                        "current_streak": int(getattr(self.engine, "current_streak", 0) or 0),
                        "sequence_contract_T": getattr(self, "_sequence_T_contract", None),
                        "sequence_contract_M": getattr(self, "_sequence_M_contract", None),
                    },
                    strategy_recommendation={
                        "raw_signal": p1_raw_sig,
                        "reason": str(getattr(self, "last_reason", "") or ""),
                        "reason_code": str(getattr(self, "_last_reason_code", getattr(self, "last_reason_code", "")) or ""),
                        "last_gate": str(getattr(self, "_last_gate", "") or ""),
                    },
                    capital_authorization=cra_dict or {"available": False, "action": "UNKNOWN", "risk_level": "UNKNOWN", "max_stake": None},
                    risk_restrictions=restrictions,
                    decision_evidence={
                        "primary_strategy": str(getattr(self.engine, "strategy_name", "AGM_MARTINGALE")),
                        "nro": (intel_snap.get("nro") if isinstance(intel_snap, dict) else None),
                        "fusion": fusion_snap if isinstance(fusion_snap, dict) else None,
                        "precision_intelligence": intel_snap if isinstance(intel_snap, dict) else None,
                        "cra": cra_dict,
                        "safety_blocks": restrictions,
                        "p1_authority": {
                            "enabled": bool(getattr(self, "panel1_enabled", True)),
                            "authorized": p1_authorized,
                            "approved_stake": p1_stk,
                            "blocking_reasons": auth_eval["p1_blocks"],
                            "adapter_readiness": auth_eval["p1_adapter_readiness"],
                        },
                        "p2_authority": {
                            "enabled": bool(getattr(self, "panel2_enabled", True)),
                            "state": p2_state_str,
                            "authorized": p2_authorized,
                            "approved_stake": p2_stk,
                            "blocking_reasons": auth_eval["p2_blocks"],
                            "adapter_readiness": auth_eval["p2_adapter_readiness"],
                            "shadow_only": False,
                        },
                        "disagreements": disagreements,
                    },
                    shadow_status={
                        "fusion_shadow_only": bool(not isinstance(fusion_snap, dict) or fusion_snap.get("operating_mode", "SHADOW") != "LIVE"),
                        "hunter_shadow_only": bool(hunter_status.get("shadow", True)),
                        "p2_shadow_only": False,
                    },
                    final_reason=str(getattr(self, "last_reason", "") or ""),
                    source="betting_manager.save_status",
                    ttl_seconds=DEFAULT_DECISION_TTL_SECONDS,
                )

            # Never emit a contradictory legacy last_signal/last_stake when P1 is blocked
            status_last_signal = p1_act if p1_raw_sig == "BET" else self.last_signal
            status_last_stake = float(p1_stk) if p1_authorized else (0.0 if p1_raw_sig == "BET" else float(self.last_stake))

            status_data = {
                "last_updated": datetime.now(timezone.utc).isoformat(),
                "auto_bet_enabled": self.auto_bet_enabled,
                "dry_run": self.dry_run,
                "dry_run_balance": float(self.dry_run_balance),
                "dry_run_opening_balance": float(self.dry_run_opening_balance),
                "dry_run_peak_balance": float(self.dry_run_peak_balance),
                "real_balance": float(self.real_balance) if self.real_balance is not None else None,
                "real_opening_balance": float(self.real_opening_balance) if self.real_opening_balance is not None else None,
                "reserved_profits_banked": res_b,
                "wagerable_balance": max(0.0, round(cur_b - res_b, 2)),
                "p2_generation_budget": float(getattr(self, "p2_generation_budget", 0.0) or 0.0),
                "total_equity": cur_b,  # vault is subset of ledger — never bal+vault
                "peak_balance": pk_b,
                "total_external_deposits": float(getattr(self, "total_external_deposits", 0.0)),
                "total_external_withdrawals": float(getattr(self, "total_external_withdrawals", 0.0)),
                "last_balance_event_type": str(getattr(self, "_last_balance_event_type", "BASELINE_INITIALIZED")),
                "last_external_delta": float(getattr(self, "_last_external_delta", 0.0)),
                "panels_count": len(self.panels),
                "last_signal": status_last_signal,
                "last_stake": status_last_stake,
                "last_reason": self.last_reason,
                "decision": authoritative_decision,
                "control": {
                    "recovery_enabled": bool(self.recovery_enabled),
                    "panel1_enabled": bool(self.panel1_enabled),
                    "panel2_enabled": bool(self.panel2_enabled),
                    "secondary_target_mode": str(self.secondary_target_mode),
                    "sec_target_min": float(getattr(self, "sec_target_min", 1.5)),
                    "sec_target_max": float(self.sec_target_max) if getattr(self, "sec_target_max", None) is not None else None,
                    "pending_recovery_stake": float(self._pending_recovery_stake)
                },
                "strategy": {
                    "current_streak": int(self.engine.current_streak),
                    "base_T": int(self.engine.base_T),
                    "base_M": int(self.engine.base_M),
                    "current_T": int(self.engine.current_T),
                    "current_M": int(self.engine.current_M),
                    "martingale_step": int(self.engine.martingale_step),
                    "martingale_start_stake": float(self.engine.martingale_start_stake),
                    "active_bet_sequence": bool(self.engine.active_bet_sequence),
                    "profit": float(self.engine.profit),
                    "session_active": bool(getattr(self.engine, "session_active", True)),
                    "profit_target": float(getattr(self.engine, "profit_target", 50.0)),
                    "stop_loss": float(getattr(self.engine, "stop_loss", -100.0)),
                    "is_profit_target_locked": bool(getattr(self, "is_profit_target_locked", False)),
                    "is_stop_loss_locked": bool(getattr(self, "is_stop_loss_locked", False)),
                    "session_lock_reason": str(getattr(self, "session_lock_reason", "")),
                    "profit_retain_fraction": float(getattr(self, "profit_retain_fraction", 0.50)),
                    "auto_roll_forward": bool(getattr(self, "auto_roll_forward", False)),
                    "total_realized_profit_locked": float(getattr(self, "total_realized_profit_locked", 0.0)),
                    "last_profit_target_hit_amount": float(getattr(self, "last_profit_target_hit_amount", 0.0)),
                    "adjuster_locked": bool(getattr(self.engine, "adjuster_locked", False)),
                    "sec_state": str(getattr(self, "sec_state", "IDLE")),
                    "sec_target_multiplier": float(getattr(self, "sec_target_multiplier", 2.0)),
                    "sec_base_stake": float(getattr(self, "sec_base_stake", 0.0)),
                    "sec_current_stake": float(getattr(self, "sec_current_stake", 0.0)),
                    "sec_compound_step": int(getattr(self, "sec_compound_step", 0)),
                    "sec_target_rounds": int(getattr(self, "sec_target_rounds", 0)),
                    "p2_generation_budget": float(getattr(self, "p2_generation_budget", 0.0) or 0.0),
                    "wagerable_balance": float(self.get_wagerable_balance()) if hasattr(self, "get_wagerable_balance") else 0.0,
                },
                "capital_risk_authority": cra_dict,
                "sequence_contract": {
                    "M_contract": self._sequence_M_contract,
                    "T_contract": self._sequence_T_contract,
                    "round_locked": self._sequence_contract_round,
                },
                "injector": self.injector.get_status_dict() if getattr(self, "injector", None) is not None else None,
                "fusion": fusion_snap,
                "intelligence": intel_snap,
                "hunter": hunter_status,
                "tail_lock": tail_lock_status,
                "settlement_guard": {
                    "enabled": bool(getattr(self, "_sg_enabled", True)),
                    "frozen": sg_frozen,
                    "pending_credits": sg_pending,
                    "cumulative_gap": sg_gap,
                    "identity_fails": int(getattr(self, "_sg_identity_fails", 0) or 0),
                },
                "mode": "DRY_RUN_VIRTUAL" if self.dry_run else "LIVE_REAL",
                "virtual_ledger": (
                    self.bet_ledger.virtual_summary()
                    if getattr(self, "bet_ledger", None) is not None
                    else {"isolated_from_real_equity": True}
                ),
                "unified_runtime": (
                    self.get_unified_runtime_status()
                    if hasattr(self, "get_unified_runtime_status")
                    else None
                ),
                "panels": panels_info or []
            }
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(async_safe_atomic_write(BETTING_STATUS_PATH, status_data, is_json=True))
            except RuntimeError:
                safe_atomic_write(BETTING_STATUS_PATH, status_data, is_json=True)

            # Publish unified atomic signal snapshot synchronized with the exact same decision_id
            try:
                publish_signal(
                    action="BET" if p1_authorized else "STANDBY",
                    panel=1,
                    stake=p1_stk if p1_authorized else 0.0,
                    target=2.00,
                    step=p1_step,
                    round_number=targ_r or r_num,
                    completed_round_number=comp_r,
                    target_round_number=targ_r or r_num,
                    lifecycle_state=lc_state,
                    authorization_stage=auth_stage,
                    reason=str(getattr(self, "last_reason", "") or ""),
                    fusion=fusion_snap,
                    intelligence=intel_snap,
                    tail_lock=tail_lock_status,
                    decision=authoritative_decision,
                )
            except Exception:
                pass
        except Exception as e:
            logger.error(f"❌ Failed to save betting status: {e}")

    def _load_status_from_file(self):
        """Loads state from betting_status.json to recover transient martingale/session parameters."""
        if not os.path.exists(BETTING_STATUS_PATH):
            logger.info("ℹ️ No saved betting status found. Starting fresh.")
            return

        try:
            with _file_lock:
                with open(BETTING_STATUS_PATH, "r", encoding="utf-8") as f:
                    status_data = json.load(f)
            
            # Restore TG-triggered AGM bypass logic state or general last stats
            self.last_signal = status_data.get("last_signal", "WAIT")
            self.last_stake = float(status_data.get("last_stake", 0.0))
            self.last_reason = status_data.get("last_reason", "")

            # Restore virtual and real balances if saved
            if "dry_run_balance" in status_data:
                self.dry_run_balance = float(status_data["dry_run_balance"])
            if "dry_run_opening_balance" in status_data:
                self.dry_run_opening_balance = float(status_data["dry_run_opening_balance"])
            if "dry_run_peak_balance" in status_data:
                self.dry_run_peak_balance = float(status_data["dry_run_peak_balance"])
            if "real_balance" in status_data and status_data["real_balance"] is not None:
                self.real_balance = float(status_data["real_balance"])
            if "real_opening_balance" in status_data and status_data["real_opening_balance"] is not None:
                self.real_opening_balance = float(status_data["real_opening_balance"])
            if "reserved_profits_banked" in status_data:
                self.reserved_profits_banked = float(status_data["reserved_profits_banked"])
                logger.info(
                    f"🏦 [Status Restore] vault={self.reserved_profits_banked:.2f} "
                    f"ledger_dry={float(status_data.get('dry_run_balance', 0) or 0):.2f} "
                    f"(vault is ring-fence inside ledger, not extra cash)"
                )
            if "peak_balance" in status_data:
                self._peak_balance = float(status_data["peak_balance"])
            if "total_external_deposits" in status_data:
                self.total_external_deposits = float(status_data["total_external_deposits"])
            if "total_external_withdrawals" in status_data:
                self.total_external_withdrawals = float(status_data["total_external_withdrawals"])
            if "last_balance_event_type" in status_data:
                self._last_balance_event_type = str(status_data["last_balance_event_type"])
            if "last_external_delta" in status_data:
                self._last_external_delta = float(status_data["last_external_delta"])

            if self.dry_run:
                self.current_balance = self.dry_run_balance
                self.opening_balance = self.dry_run_opening_balance
                self.authoritative_balance = self.dry_run_balance
                self.engine.current_balance = self.dry_run_balance
            elif self.real_balance is not None:
                self.current_balance = self.real_balance
                self.opening_balance = self.real_opening_balance
                self.authoritative_balance = self.real_balance
                self.engine.current_balance = self.real_balance
            
            # Restore panel and recovery control flags if saved
            ctrl = status_data.get("control", {})
            if ctrl:
                if "recovery_enabled" in ctrl:
                    self.recovery_enabled = bool(ctrl["recovery_enabled"])
                if "panel1_enabled" in ctrl:
                    self.panel1_enabled = bool(ctrl["panel1_enabled"])
                if "panel2_enabled" in ctrl:
                    self.panel2_enabled = bool(ctrl["panel2_enabled"])
                if "secondary_target_mode" in ctrl:
                    self.secondary_target_mode = str(ctrl["secondary_target_mode"]).lower()
                if "sec_target_min" in ctrl:
                    self.sec_target_min = float(ctrl["sec_target_min"])
                if "sec_target_max" in ctrl:
                    self.sec_target_max = float(ctrl["sec_target_max"]) if ctrl["sec_target_max"] is not None else None
                if "pending_recovery_stake" in ctrl:
                    self._pending_recovery_stake = float(ctrl["pending_recovery_stake"])
            
            strat = status_data.get("strategy", {})
            if strat:
                # Recover martingale state in the engine
                self.engine.current_streak = int(strat.get("current_streak", self.engine.current_streak))
                if "base_T" in strat:
                    self.engine.base_T = int(strat["base_T"])
                if "min_T" in strat:
                    try:
                        self.engine.min_T = int(strat["min_T"])
                    except Exception:
                        pass
                if "max_T" in strat:
                    try:
                        self.engine.max_T = int(strat["max_T"])
                    except Exception:
                        pass
                if "base_M" in strat:
                    self.engine.base_M = int(strat["base_M"])
                self.engine.current_T = int(strat.get("current_T", self.engine.current_T))
                self.engine.current_M = int(strat.get("current_M", self.engine.current_M))
                # Check if saved status is from a previous calendar day
                saved_ts_str = status_data.get("last_updated")
                is_stale_day = False
                if saved_ts_str:
                    try:
                        saved_dt = datetime.fromisoformat(saved_ts_str)
                        if saved_dt.date() < datetime.now().date():
                            is_stale_day = True
                    except Exception:
                        pass
                
                self.engine.martingale_step = int(strat.get("martingale_step", 0))
                if is_stale_day:
                    logger.info("🌅 Saved betting status is from a previous day. Resetting daily session locks and profit counters for fresh session.")
                    self.engine.profit = 0.0
                    self.engine.session_active = True
                    self.is_profit_target_locked = False
                    self.is_stop_loss_locked = False
                    self.session_lock_reason = ""
                else:
                    self.engine.profit = float(strat.get("profit", 0.0))
                    self.engine.session_active = bool(strat.get("session_active", True))
                    if "is_profit_target_locked" in strat:
                        self.is_profit_target_locked = bool(strat["is_profit_target_locked"])
                    if "is_stop_loss_locked" in strat:
                        self.is_stop_loss_locked = bool(strat["is_stop_loss_locked"])
                    if "session_lock_reason" in strat:
                        self.session_lock_reason = str(strat["session_lock_reason"])
                if "profit_retain_fraction" in strat:
                    self.profit_retain_fraction = float(strat["profit_retain_fraction"])
                if "auto_roll_forward" in strat:
                    self.auto_roll_forward = bool(strat["auto_roll_forward"])
                if "total_realized_profit_locked" in strat:
                    self.total_realized_profit_locked = float(strat["total_realized_profit_locked"])
                if "last_profit_target_hit_amount" in strat:
                    self.last_profit_target_hit_amount = float(strat["last_profit_target_hit_amount"])
                if "adjuster_locked" in strat:
                    locked_state = bool(strat["adjuster_locked"])
                    self.engine.adjuster_locked = locked_state
                    self.lock_dynamic_adjustment = locked_state
                
                # Check if we had an active bet sequence
                self.engine.active_bet_sequence = strat.get("active_bet_sequence", self.engine.martingale_step > 0)
                self.engine.martingale_start_stake = float(strat.get("martingale_start_stake", self.engine.base_unit))
                
                # Recover secondary panel state
                if "sec_state" in strat:
                    self.sec_state = strat["sec_state"]
                if "sec_target_multiplier" in strat:
                    self.sec_target_multiplier = float(strat["sec_target_multiplier"])
                if "sec_base_stake" in strat:
                    self.sec_base_stake = float(strat["sec_base_stake"])
                if "sec_current_stake" in strat:
                    self.sec_current_stake = float(strat["sec_current_stake"])
                if "sec_compound_step" in strat:
                    self.sec_compound_step = int(strat["sec_compound_step"])
                if "sec_target_rounds" in strat:
                    self.sec_target_rounds = int(strat["sec_target_rounds"])

                if "injector" in status_data and isinstance(status_data["injector"], dict):
                    self._saved_injector_status = status_data["injector"]
                else:
                    self._saved_injector_status = None
                
                logger.info(
                    f"🔄 Restored active Martingale state from {BETTING_STATUS_PATH}: "
                    f"Step={self.engine.martingale_step}, Active={self.engine.active_bet_sequence}, "
                    f"Start Stake={self.engine.martingale_start_stake:.2f}, Streak={self.engine.current_streak}, "
                    f"T={self.engine.current_T}, M={self.engine.current_M}, Locked={getattr(self.engine, 'adjuster_locked', False)}"
                )
                # Ghost place identity: status may still say BET from a prior process that never
                # committed _pending_p1_stake in THIS process. Clear unless mid-sequence.
                try:
                    _step = int(getattr(self.engine, "martingale_step", 0) or 0)
                    _active = bool(getattr(self.engine, "active_bet_sequence", False))
                    if (not _active and _step <= 0) or float(getattr(self, "_pending_p1_stake", 0) or 0) <= 0:
                        if str(getattr(self, "last_signal", "") or "") == "BET":
                            logger.info(
                                "🧹 [Status Restore] Clearing ghost last_signal=BET "
                                "(no in-process committed place)"
                            )
                        self.last_signal = "WAIT"
                        self.last_stake = 0.0
                        self.last_base_stake = 0.0
                        self.last_injection_stake = 0.0
                        self._pending_p1_stake = 0.0
                        self._p1_bet_active = False
                        self.real_bet_placed_in_current_round = False
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"❌ Failed to load betting status: {e}", exc_info=True)

    @staticmethod
    def _read_recent_round_records(jsonl_path: str, limit: int) -> list[dict[str, Any]]:
        """Read only the last bounded JSONL records instead of parsing all history."""
        chunks: list[bytes] = []
        size = os.path.getsize(jsonl_path)
        cursor = size
        newline_count = 0
        chunk_size = 256 * 1024
        while cursor > 0 and newline_count <= limit:
            start = max(0, cursor - chunk_size)
            with open(jsonl_path, "rb") as stream:
                stream.seek(start)
                chunk = stream.read(cursor - start)
            if not chunk:
                break
            chunks.append(chunk)
            newline_count += chunk.count(b"\n")
            cursor = start

        payload = b"".join(reversed(chunks))
        if cursor > 0:
            boundary = payload.find(b"\n")
            payload = payload[boundary + 1:] if boundary >= 0 else b""
        lines = payload.splitlines()[-limit:]
        records = []
        for raw in lines:
            if not raw.strip():
                continue
            try:
                record = json.loads(raw.decode("utf-8"))
                crash = float(record.get("crash_multiplier"))
                if math.isfinite(crash) and crash > 0:
                    record["crash_multiplier"] = crash
                    records.append(record)
            except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, AttributeError):
                continue
        return records

    def _warm_start_from_history(self):
        """Warm start from a bounded recent tail of the canonical round file."""
        jsonl_path = str(rounds_path(self.config))

        if not os.path.exists(jsonl_path):
            logger.info("ℹ️ No historical rounds found for warm-start. Starting fresh.")
            return

        try:
            try:
                warm_start_limit = int(os.environ.get("F35_AGM_WARM_START_ROUNDS", "1500"))
            except ValueError:
                warm_start_limit = 1500
            warm_start_limit = max(100, min(5000, warm_start_limit))
            recent_records = self._read_recent_round_records(jsonl_path, warm_start_limit)
            crashes = [record["crash_multiplier"] for record in recent_records]
            
            if crashes:
                crashes_subset = crashes
                warm_started_at = time.perf_counter()
                logger.info(f"🔄 Warm-starting AGMEngine with {len(crashes_subset)} recent rounds (limit={warm_start_limit}, from {jsonl_path})...")
                self.engine.warm_start(crashes_subset)
                logger.info(f"✅ AGMEngine warm-started in {time.perf_counter() - warm_started_at:.1f}s. Current Streak: {self.engine.current_streak}, T: {self.engine.current_T}, M: {self.engine.current_M}")
                # Restore persisted NRO weights + verified skill history (fail-closed if missing/mismatched)
                if os.environ.get("F35_DISABLE_NRO_CHECKPOINT", "").lower() != "true":
                    _nro = getattr(self.engine, "neural_optimizer", None)
                    _ckpt = str(nro_checkpoint_path())
                    if _nro is not None and os.path.isfile(_ckpt):
                        try:
                            if _nro.load_checkpoint(_ckpt):
                                _sk = _nro.get_skill_diagnostics()
                                logger.info(
                                    f"🧠 [NRO] Restored checkpoint from {_ckpt} "
                                    f"(skill_gate_verified={_sk.get('skill_gate_verified')}, "
                                    f"n_oos={_sk.get('n_oos')}, n_streaks={_sk.get('n_streaks')}, "
                                    f"verdict={_sk.get('verdict')})"
                                )
                        except Exception as _ckpt_err:
                            logger.warning(f"🧠 [NRO] Checkpoint restore skipped: {_ckpt_err}")
                
                # Calibrate pattern tracker immediately on session start
                if hasattr(self.engine, "pattern_tracker") and self.engine.pattern_tracker:
                    try:
                        calib_res = self.engine.pattern_tracker.calibrate_from_recent_buffer()
                        p_thresh = calib_res.get("calibrated_threshold", 0.70)
                        prec = calib_res.get("best_precision", 0.0)
                        logger.info(f"🧠 [Pattern Tracker Warm-Start Calibration] Initial calibration completed: {calib_res}")
                    except Exception as e:
                        logger.debug(f"Pattern tracker warm-start calibration note: {e}")

                # Warm start Chaos Step Classifier & bootstrap recent classes buffer
                if hasattr(self, "chaos_step_classifier") and self.chaos_step_classifier:
                    try:
                        self.chaos_step_classifier.warm_start(crashes_subset, base_T=self.engine.current_T)
                        logger.info(f"🦋 [Chaos Classifier Warm-Start] Bootstrapped chaos classifier from historical crashes.")
                    except Exception as chaos_ws_err:
                        logger.debug(f"Chaos classifier warm-start note: {chaos_ws_err}")

                # Warm start Cold Pre-Hit Monitor
                if hasattr(self, "cold_monitor") and self.cold_monitor:
                    try:
                        class _DummyEngine:
                            def __init__(self, eng):
                                self.last_composite = getattr(eng, "last_composite", None) or {"action": "STANDARD", "quadrant": "Q1_NORMAL_COLD"}
                                self.total_rounds = 0
                        d_eng = _DummyEngine(self.engine)
                        for idx, c_val in enumerate(crashes_subset):
                            d_eng.total_rounds = idx + 1
                            self.cold_monitor.observe_round(idx + 1, c_val, d_eng)
                        logger.info(f"❄️ [Cold Pre-Hit Monitor Warm-Start] Ingested {len(crashes_subset)} historical crashes.")
                    except Exception as cold_ws_err:
                        logger.debug(f"Cold monitor warm-start note: {cold_ws_err}")

                # Warm start IID Evidence Engine
                if hasattr(self, "iid_engine") and self.iid_engine:
                    try:
                        self.iid_engine.update_baseline(crashes_subset)
                        logger.info(f"📊 [IID Evidence Engine] Baseline initialized with {len(crashes_subset)} rounds (empirical p_cold={self.iid_engine.p_cold:.4f}).")
                    except Exception as iid_ws_err:
                        logger.debug(f"IID evidence engine warm-start note: {iid_ws_err}")

                # Seed recent classes
                if hasattr(self, "recent_classes"):
                    from martingale_step_chaos_classifier import crash_to_class
                    for c_val in crashes_subset[-40:]:
                        self.recent_classes.append(crash_to_class(c_val))

                # Warm start Adaptive Governor v3
                if hasattr(self, "governor") and self.governor:
                    try:
                        # Share this bounded recent slice with the engine warm-up.
                        # Scanning every JSONL row, SQLite row, and per-round artifact
                        # here made scraper startup scale with the entire archive.
                        hist_rounds = [
                            {
                                "round_number": int(record.get("round_number") or record.get("round_id") or idx + 1),
                                "timestamp": record.get("timestamp") or record.get("round_end_time") or "",
                                "crash_multiplier": float(record["crash_multiplier"]),
                                "player_count_peak": record.get("player_count_peak"),
                                "player_count_at_crash": record.get("player_count_at_crash"),
                                "player_count_final": record.get("player_count_final"),
                                "total_bets_placed": record.get("total_bets_placed"),
                                "total_win_peak_kes": record.get("total_win_peak_kes"),
                            }
                            for idx, record in enumerate(recent_records)
                        ]
                        if hist_rounds:
                            self.governor.startup(hist_rounds, recent_crashes=crashes)
                            logger.info(f"🛡️ [Governor Warm-Start] Ingested {len(hist_rounds)} deduplicated historical rounds into Adaptive Governor.")
                    except Exception as gov_ws_err:
                        logger.debug(f"Governor warm-start note: {gov_ws_err}")
        except Exception as e:
            logger.error(f"❌ Failed to warm-start AGMEngine: {e}", exc_info=True)

    def invalidate_panels(self):
        """
        Invalidates cached panel handles and auto-cashout configuration on page/frame reload.
        Forces clean re-discovery and re-configuration of betting panels.
        """
        logger.info("🔄 [BettingManager] Invalidation of cached panel handles requested (page/frame reload).")
        self.panels = []
        self.auto_cashout_configured = False
        self.auto_cashout_configured_sec = False
        self.real_bet_placed_in_current_round = False
        self._p1_bet_active = False
        self._p2_bet_active = False

    async def ensure_fresh_panels(self, force_verify: bool = False) -> bool:
        """
        Validates if current panels are attached and functional.
        If they are stale or detached, or if there are no panels,
        attempts to re-sync game_frame from scraper and re-locate panels.
        Returns True if panels are successfully resolved, False otherwise.
        """
        # 0. Check if existing game_frame is detached
        if self.game_frame and hasattr(self.game_frame, "is_detached") and self.game_frame.is_detached():
            logger.warning("⚠️ [BettingManager] Cached game_frame is detached. Clearing panels for re-discovery.")
            self.invalidate_panels()
            self.game_frame = None

        # 1. Update game_frame from scraper if possible
        if hasattr(self, "scraper") and self.scraper and getattr(self.scraper, "game_frame", None):
            if self.game_frame != self.scraper.game_frame:
                logger.info("🔄 Synced game_frame from scraper...")
                self.game_frame = self.scraper.game_frame
                self.invalidate_panels()

        # 2. If we have panels, do a quick validity check
        if self.panels and not force_verify:
            try:
                # Test query selector on panel 0 to verify it's still attached to active DOM
                btn = await self.panels[0].query_selector("button.bet")
                if btn is not None:
                    return True
            except Exception as pe:
                logger.warning(f"⚠️ [BettingManager] Panel handle threw exception ({pe}), marking invalid.")
                self.invalidate_panels()

        # 3. If we get here, panels are invalid – rediscover
        logger.info("🔍 Refreshing and re-discovering betting panels...")
        success = await self.find_betting_panels()
        if success:
            logger.info(f"🎯 Successfully re-discovered {len(self.panels)} betting panels.")
            return True
        else:
            logger.error("❌ Failed to re-discover betting panels!")
            return False

    async def find_betting_panels(self) -> bool:
        """
        Locates the dual betting panels inside the game frame using resilient selectors.
        """
        # Synchronize game_frame from scraper or active page frames if missing or detached
        if not self.game_frame or (hasattr(self.game_frame, "is_detached") and self.game_frame.is_detached()):
            if hasattr(self, "scraper") and self.scraper:
                if getattr(self.scraper, "game_frame", None) and not self.scraper.game_frame.is_detached():
                    self.game_frame = self.scraper.game_frame
                elif hasattr(self.scraper, "_find_game_frame"):
                    try:
                        await self.scraper._find_game_frame()
                        if getattr(self.scraper, "game_frame", None):
                            self.game_frame = self.scraper.game_frame
                    except Exception:
                        pass
                
                if (not self.game_frame or self.game_frame.is_detached()) and getattr(self.scraper, "page", None) and not self.scraper.page.is_closed():
                    best_f = None
                    best_s = -999
                    for f in self.scraper.page.frames:
                        if f == self.scraper.page.main_frame:
                            continue
                        u = f.url.lower()
                        s = 0
                        if "airplane-next.spribegaming.com" in u:
                            s += 500
                            if "aviaport=true" in u:
                                s += 200
                        elif "aviaport" in u or "aviator-next" in u:
                            s += 80
                        elif "spribegaming.com" in u and "aviator" in u:
                            s += 40
                        elif "spribegaming.com" in u:
                            s += 20
                        if "launch." in u or "launcher." in u:
                            s -= 30
                        if s > best_s:
                            best_s = s
                            best_f = f
                    if best_f:
                        self.game_frame = best_f
                        self.scraper.game_frame = best_f

        if not self.game_frame:
            logger.warning("⚠️ Cannot locate panels: Game frame is not initialized.")
            return False

        try:
            # Query standard angular bet-control component or panels
            panels = await self.game_frame.query_selector_all("app-bet-control")
            if not panels:
                panels = await self.game_frame.query_selector_all(".bet-control")
            if not panels:
                panels = await self.game_frame.query_selector_all(".bet-block")
            if not panels:
                panels = await self.game_frame.query_selector_all(".bet-controls > div")
            if not panels:
                # Fallback: Trace buttons with class "bet" or text "BET" up to their closest control container
                buttons = await self.game_frame.query_selector_all("button.bet, button:has-text('BET')")
                found_panels = []
                for btn in buttons:
                    parent = await self.game_frame.evaluate_handle(
                        "el => el.closest('app-bet-control') || el.closest('.bet-control') || el.closest('.bet-block') || el.parentElement",
                        btn
                    )
                    if parent:
                        # Convert JSHandle to ElementHandle
                        el = parent.as_element()
                        if el and el not in found_panels:
                            found_panels.append(el)
                panels = found_panels

            if panels:
                if len(panels) == 1:
                    logger.info("ℹ️ Only 1 betting panel detected. Attempting to locate and click 'Add Panel' (+) button to reveal the secondary panel...")
                    add_btn = await self.game_frame.query_selector("button.add-btn, .add-btn, button:has-text('+'), button:has-text('Add')")
                    if add_btn:
                        logger.info("➕ Found 'Add Panel' button! Clicking to open the second betting panel...")
                        try:
                            await add_btn.click(timeout=1500, force=True, no_wait_after=True)
                        except Exception as click_err:
                            logger.warning(f"⚠️ Direct click on Add Panel button failed: {click_err}. Trying standard click fallback...")
                            await add_btn.click(timeout=2000, no_wait_after=True)
                        await asyncio.sleep(0.5)  # Wait for animation/DOM update
                        
                        # Re-query panels to verify if second panel is now present
                        new_panels = await self.game_frame.query_selector_all("app-bet-control")
                        if not new_panels:
                            new_panels = await self.game_frame.query_selector_all(".bet-control")
                        if not new_panels:
                            new_panels = await self.game_frame.query_selector_all(".bet-block")
                        if new_panels and len(new_panels) > 1:
                            panels = new_panels
                            logger.info(f"🎯 Successfully initialized and revealed secondary betting panel. Total panels: {len(panels)}.")

                self.panels = panels
                logger.info(f"🎯 Successfully located {len(panels)} betting panel(s) in the game DOM.")
                return True
            else:
                self.log_error("find_betting_panels", "DOM_NOT_FOUND", "Could not locate betting panels in DOM")
                logger.warning("⚠️ No betting panels found. Betting interface might not be loaded yet.")
                return False
        except Exception as e:
            self.log_error("find_betting_panels", "EXCEPTION", f"Error while locating betting panels: {str(e)}")
            logger.error(f"❌ Error while locating betting panels: {e}")
            return False

    async def maximize_and_optimize_layout(self):
        """
        Maximizes and optimizes the layout of the game by hiding headers/navigation
        bars on the parent SportPesa page, scrolling the iframe into view, and
        ensuring the iframe is sized perfectly to utilize 100% of the viewport height.
        This prevents any betting panels from being cut off at the bottom.
        """
        if not self.game_frame:
            return
        
        try:
            page = self.game_frame.page
            if not page:
                return
            
            # Hide headers, banners, and footer elements on the parent SportPesa page
            # Also resize the iframe container so that it fills exactly 100vh of the browser.
            await page.evaluate(r"""() => {
                // 1. Select common headers, navigation, footers, or promotion banners
                const selectors = [
                    'header', '.header', '#header', 'app-header', '.nav-bar', '.top-bar', 
                    '.navigation', '.main-header', '.footer', 'footer', '#footer', 
                    '.sportpesa-header', '.header-container', '.top-banner', '.promo-banner'
                ];
                
                selectors.forEach(selector => {
                    document.querySelectorAll(selector).forEach(el => {
                        el.style.setProperty('display', 'none', 'important');
                    });
                });
                
                // 2. Locate the game iframe
                const iframe = document.querySelector('iframe[src*="spribegaming.com"], iframe[src*="aviator"]');
                if (iframe) {
                    // Reset margins and paddings on the body/html to ensure edge-to-edge rendering
                    document.documentElement.style.setProperty('margin', '0', 'important');
                    document.documentElement.style.setProperty('padding', '0', 'important');
                    document.documentElement.style.setProperty('overflow', 'hidden', 'important');
                    document.body.style.setProperty('margin', '0', 'important');
                    document.body.style.setProperty('padding', '0', 'important');
                    document.body.style.setProperty('overflow', 'hidden', 'important');
                    
                    // Make the iframe parent container take up the full screen
                    let parent = iframe.parentElement;
                    while (parent && parent !== document.body) {
                        parent.style.setProperty('margin', '0', 'important');
                        parent.style.setProperty('padding', '0', 'important');
                        parent.style.setProperty('height', '100vh', 'important');
                        parent.style.setProperty('max-height', '100vh', 'important');
                        parent.style.setProperty('min-height', '100vh', 'important');
                        parent = parent.parentElement;
                    }
                    
                    // Force the iframe to fill 100% of the viewport
                    iframe.style.setProperty('position', 'fixed', 'important');
                    iframe.style.setProperty('top', '0', 'important');
                    iframe.style.setProperty('left', '0', 'important');
                    iframe.style.setProperty('width', '100vw', 'important');
                    iframe.style.setProperty('height', '100vh', 'important');
                    iframe.style.setProperty('z-index', '999999', 'important');
                    iframe.style.setProperty('border', 'none', 'important');
                    
                    iframe.scrollIntoView({ block: 'start' });
                    console.log("📜 Executed CSS override to maximize Aviator iframe layout.");
                }
            }""")
        except Exception as e:
            logger.debug(f"Non-critical issue applying layout optimizations: {e}")

    async def fetch_balance_from_ui(self) -> Optional[float]:
        """
        Scrapes the live account balance from the page or game iframe.
        """
        if not self.game_frame:
            return None
        
        try:
            # 1. Try evaluating in the game frame first
            balance_val = await self.game_frame.evaluate(r"""() => {
                const selectors = [
                    '.header__balance span',
                    '.header__balance',
                    'app-balance',
                    'span.balance-amount',
                    '.balance-amount',
                    '.balance',
                    '.user-balance',
                    '.account-balance',
                    '.header-balance'
                ];
                
                for (const sel of selectors) {
                    const elements = document.querySelectorAll(sel);
                    for (const el of elements) {
                        if (!el) continue;
                        
                        // We must ignore elements that are part of betting inputs, quick stake buttons, or navigation
                        if (el.tagName === 'INPUT' || el.tagName === 'BUTTON') continue;
                        const parent = el.closest('.bet-block, .bet-controls, .input-holder, .buttons-block, .navigation, .navigation-wrap, .bet-blocks, .bet-control, app-bet-control, .first-row, .second-row');
                        if (parent) continue; // skip elements inside betting panels
                        
                        let text = el.innerText || el.textContent || "";
                        text = text.replace(/,/g, '').trim();
                        // Find first decimal number in the text (e.g. 123.45 KES or 123.45)
                        const m = text.match(/([\d\.]+)/);
                        if (m) {
                            const val = parseFloat(m[1]);
                            if (!isNaN(val) && val > 0) {
                                return val;
                            }
                        }
                    }
                }
                return null;
            }""")
            if balance_val is not None:
                return float(balance_val)
        except Exception as e:
            logger.debug(f"Could not fetch balance from game_frame: {e}")

        try:
            # 2. Try evaluating in the main page (if accessible via game_frame.page)
            page = self.game_frame.page
            if page:
                balance_val = await page.evaluate(r"""() => {
                    const selectors = [
                        '.header__balance span',
                        '.header__balance',
                        '.user-balance',
                        '#balance',
                        '.balance-value',
                        '.balance-amount',
                        '.balance',
                        '.account-balance'
                    ];
                    
                    for (const sel of selectors) {
                        const elements = document.querySelectorAll(sel);
                        for (const el of elements) {
                            if (!el) continue;
                            
                            // Skip any inputs, buttons or betting panels
                            if (el.tagName === 'INPUT' || el.tagName === 'BUTTON') continue;
                            const parent = el.closest('.bet-block, .bet-controls, .input-holder, .buttons-block, .navigation, .navigation-wrap, .bet-blocks, .bet-control, app-bet-control, .first-row, .second-row');
                            if (parent) continue;
                            
                            let text = el.innerText || el.textContent || "";
                            text = text.replace(/,/g, '').trim();
                            const m = text.match(/([\d\.]+)/);
                            if (m) {
                                const val = parseFloat(m[1]);
                                if (!isNaN(val) && val > 0) {
                                    return val;
                                }
                            }
                        }
                    }
                    return null;
                }""")
                if balance_val is not None:
                    return float(balance_val)
        except Exception as e:
            logger.debug(f"Could not fetch balance from page: {e}")

        return None

    async def _reconcile_ui_balance_background(self, round_no: int, implied_settled: float):
        """
        Audit-only. The implied ledger produced by _process_round_end is authoritative.
        DOM scrape is used for logging/verification only; external cash-flow reconciliation
        is handled exclusively by update_balance()'s spike detector.
        """
        try:
            await asyncio.sleep(max(2.5, getattr(self, "balance_reconcile_delay", 2.5)))
            if (
                getattr(self, "_round_in_progress", False)
                or getattr(self, "_p1_bet_active", False)
                or getattr(self, "_p2_bet_active", False)
                or getattr(self, "real_bet_placed_in_current_round", False)
            ):
                return
            scraped_bal = await self.fetch_balance_from_ui()
            if scraped_bal is None:
                return
            diff = round(scraped_bal - implied_settled, 2)
            if abs(diff) >= max(50.0, implied_settled * 0.05):
                await asyncio.sleep(0.6)
                scraped_bal2 = await self.fetch_balance_from_ui()
                if scraped_bal2 is not None:
                    diff = round(scraped_bal2 - implied_settled, 2)
                    scraped_bal = scraped_bal2
            if abs(diff) > 0.01:
                logger.info(
                    f"💰 [Background Balance Audit] Round #{round_no} | "
                    f"Implied={implied_settled:.2f} KES vs UI DOM={scraped_bal:.2f} KES "
                    f"({diff:+.2f}) — audit only, ledger untouched."
                )
            # INTENTIONALLY no assignments to settled_balance / current_balance /
            # real_balance / authoritative_balance. Ledger is owned by _process_round_end.
        except Exception as e:
            logger.debug(f"Background balance reconciliation note: {e}")

    async def _update_balance_bounded(self, timeout: float = 2.5):
        """Best-effort balance refresh for Telegram commands so browser stalls never hang replies."""
        try:
            return await asyncio.wait_for(self.update_balance(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.debug(f"Telegram command balance refresh timed out after {timeout:.1f}s; using cached balance.")
        except Exception as exc:
            logger.debug(f"Telegram command balance refresh skipped: {exc}")
        return self.dry_run_balance if self.dry_run else (self.current_balance or self.settled_balance)

    async def update_balance(self, new_bal_override: Optional[float] = None):
        """
        Retrieves the latest balance and updates tracking.
        Also calculates survival cycles on first fetch and warns on startup if low.
        When dry_run is active, uses virtual demo balance for all engine operations.
        Intelligently detects balance spikes caused by deposits or withdrawals vs gameplay PnL
        to protect against false alerts and improper system recalibration.
        """
        # Guard: If bets are active/pending or round is in progress, do not scrape raw un-deducted DOM balance!
        if getattr(self, "_round_in_progress", False) or getattr(self, "_p1_bet_active", False) or getattr(self, "_p2_bet_active", False):
            cur = self.dry_run_balance if self.dry_run else (self.current_balance or self.settled_balance)
            return cur

        new_bal = new_bal_override if new_bal_override is not None else await self.fetch_balance_from_ui()
        if new_bal is not None:
            new_bal_float = float(new_bal)
            self.real_balance = new_bal_float
            self.settled_balance = new_bal_float
            if self.real_opening_balance is None:
                self.real_opening_balance = new_bal_float
                logger.info(f"💰 Registered Live Account Opening Balance: {self.real_opening_balance:.2f} KES")

            # Intelligent Balance Spike & External Flow Detector
            # Differentiates between trading-related balance outcomes and external account events (deposits / withdrawals)
            if self._last_checked_balance is not None:
                actual_delta = round(new_bal_float - self._last_checked_balance, 2)
                expected_delta = round(getattr(self, "_expected_betting_delta_since_check", 0.0), 2)
                unexplained_delta = round(actual_delta - expected_delta, 2)
                
                # Check if discrepancy exceeds spike threshold (combining fixed floor and proportional threshold)
                prev_bal = float(self._last_checked_balance or 0.0)
                dyn_spike_threshold = max(self.spike_detection_threshold, prev_bal * 0.05) if prev_bal > 0 else self.spike_detection_threshold
                if abs(unexplained_delta) >= dyn_spike_threshold or (prev_bal > 0 and abs(unexplained_delta) / prev_bal >= self.balance_spike_threshold):
                    if getattr(self, "dry_run", False):
                        logger.info(
                            f"🧪 [Dry-Run] Ignoring live DOM external flow Δ={unexplained_delta:+.2f} KES "
                            f"(virtual ledger={float(getattr(self, 'dry_run_balance', 0) or 0):.2f} KES; vault preserved)"
                        )
                        self._last_checked_balance = new_bal_float
                        self._expected_betting_delta_since_check = 0.0
                    elif unexplained_delta > 0:
                        now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
                        self._last_external_delta = unexplained_delta
                        self._last_external_event_time = now_str
                        # External Deposit Detected
                        self._last_balance_event_type = "EXTERNAL_DEPOSIT"
                        self.total_external_deposits = getattr(self, "total_external_deposits", 0.0) + unexplained_delta
                        logger.info(
                            f"💳 [Deposit Detected] Balance jumped by +{unexplained_delta:.2f} KES "
                            f"(Actual Δ: {actual_delta:+.2f}, Expected Bets Δ: {expected_delta:+.2f}). "
                            f"Adjusting session baselines to preserve true trading PnL and prevent false recalibration."
                        )
                        
                        # Adjust opening balance and engine baseline up so session profit is NOT falsely inflated
                        if self.real_opening_balance is not None:
                            self.real_opening_balance += unexplained_delta
                        if self.dry_run_opening_balance is not None:
                            self.dry_run_opening_balance += unexplained_delta
                        if self.opening_balance is not None:
                            self.opening_balance += unexplained_delta
                        if hasattr(self.engine, "initial_session_balance") and self.engine.initial_session_balance is not None:
                            self.engine.initial_session_balance += unexplained_delta
                        if hasattr(self.engine, "tripling_anchor_balance") and self.engine.tripling_anchor_balance is not None:
                            self.engine.tripling_anchor_balance += unexplained_delta
                        
                        # Reset banked reserves, peak balance, and peak drawdown to prevent false drawdown alerts or equity inflation
                        old_dep_res = float(getattr(self, "reserved_profits_banked", 0.0))
                        self.reserved_profits_banked = 0.0
                        self._peak_balance = new_bal_float
                        self.cumulative_peak_drawdown = 0.0
                        if hasattr(self, "max_drawdown"):
                            self.max_drawdown = 0.0
                        if hasattr(self.engine, "max_drawdown"):
                            self.engine.max_drawdown = 0.0
                        if self.dry_run:
                            self.dry_run_peak_balance = new_bal_float
                        self._drawdown_alert_active = False
                        self.engine.stake_multiplier_override = 1.0

                        # Dynamic Auto-Recalibration on External Inflow
                        cal_note = ""
                        if (not self.dry_run) and (
                            prev_bal <= 0
                            or (abs(unexplained_delta) / prev_bal >= self.balance_spike_threshold)
                            or (new_bal_float >= 7500.0 and prev_bal < 7500.0)
                            or (new_bal_float >= 2500.0 and prev_bal < 2500.0)
                        ):
                            p = self.apply_scaled_calibration(
                                new_bal_float,
                                persist_config=True,
                                is_master_reset=False,
                                source="EXTERNAL_DEPOSIT_AUTOCALIBRATION"
                            )
                            cal_note = (
                                f"\n• *Dynamic Auto-Recalibration:* Staking calibrated to new bankroll (*{p['tier_name']}* | "
                                f"Base Stake: `{p['start_stake']:.2f} KES` | T={p['base_T']}, M={p['base_M']} | Immunity: {p['total_immunity']} rounds)"
                            )

                        dep_msg = (
                            f"💳 *EXTERNAL DEPOSIT DETECTED* 💳\n\n"
                            f"• Detected Inflow: *+{unexplained_delta:.2f} KES*\n"
                            f"• Previous Checked: *{self._last_checked_balance:.2f} KES*\n"
                            f"• New Balance: *{new_bal_float:.2f} KES*\n"
                            f"• Betting Delta: *{expected_delta:+.2f} KES*\n"
                            f"• *Reserves & Equity Re-anchored:* Banked reserves reset to `0.00 KES` (was `+{old_dep_res:.2f} KES`). Peak balance synced to `{new_bal_float:.2f} KES` (Drawdown: `0.0%`).\n"
                            f"• *Recalibration Defense:* System baselines adjusted. Session PnL protected against false profit-target trigger.{cal_note}"
                        )
                        asyncio.create_task(self.send_telegram_alert(dep_msg))
                    else:
                        # External Withdrawal Detected
                        now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
                        self._last_external_delta = unexplained_delta
                        self._last_external_event_time = now_str
                        self._last_balance_event_type = "EXTERNAL_WITHDRAWAL"
                        self.total_external_withdrawals = getattr(self, "total_external_withdrawals", 0.0) + abs(unexplained_delta)
                        logger.info(
                            f"💸 [Withdrawal Detected] Balance dropped by {unexplained_delta:.2f} KES "
                            f"(Actual Δ: {actual_delta:+.2f}, Expected Bets Δ: {expected_delta:+.2f}). "
                            f"Adjusting session baselines to preserve true trading PnL and prevent false drawdown recalibration."
                        )
                        
                        # Reset banked reserves, peak balance, and peak drawdown down to the new balance so withdrawal does NOT register as trading drawdown or inflate equity
                        old_wdr_res = float(getattr(self, "reserved_profits_banked", 0.0))
                        self.reserved_profits_banked = 0.0
                        self._peak_balance = new_bal_float
                        self.cumulative_peak_drawdown = 0.0
                        if hasattr(self, "max_drawdown"):
                            self.max_drawdown = 0.0
                        if hasattr(self.engine, "max_drawdown"):
                            self.engine.max_drawdown = 0.0
                        if self.dry_run:
                            self.dry_run_peak_balance = new_bal_float
                        self._drawdown_alert_active = False
                        self.engine.stake_multiplier_override = 1.0

                        # Adjust opening balance and engine baseline down so session loss is NOT falsely inflated
                        if self.real_opening_balance is not None:
                            self.real_opening_balance = max(1.0, self.real_opening_balance + unexplained_delta)
                        if self.dry_run_opening_balance is not None and not self.dry_run:
                            self.dry_run_opening_balance = max(1.0, self.dry_run_opening_balance + unexplained_delta)
                        if self.opening_balance is not None:
                            self.opening_balance = max(1.0, self.opening_balance + unexplained_delta)
                        if hasattr(self.engine, "initial_session_balance") and self.engine.initial_session_balance is not None:
                            self.engine.initial_session_balance = max(1.0, self.engine.initial_session_balance + unexplained_delta)
                        if hasattr(self.engine, "tripling_anchor_balance") and self.engine.tripling_anchor_balance is not None:
                            self.engine.tripling_anchor_balance = max(1.0, self.engine.tripling_anchor_balance + unexplained_delta)

                        # Dynamic Auto-Recalibration on External Outflow to prevent depth-exhaustion
                        cal_note = ""
                        if (not self.dry_run) and (
                            prev_bal <= 0
                            or (abs(unexplained_delta) / prev_bal >= self.balance_spike_threshold)
                            or (new_bal_float < 7500.0 and prev_bal >= 7500.0)
                            or (new_bal_float < 2500.0 and prev_bal >= 2500.0)
                            or (new_bal_float < 1250.0)
                        ):
                            p = self.apply_scaled_calibration(
                                new_bal_float,
                                persist_config=True,
                                is_master_reset=False,
                                source="EXTERNAL_WITHDRAWAL_AUTOCALIBRATION"
                            )
                            cal_note = (
                                f"\n• *Defensive Auto-Recalibration:* Staking calibrated to new bankroll (*{p['tier_name']}* | "
                                f"Base Stake: `{p['start_stake']:.2f} KES` | T={p['base_T']}, M={p['base_M']} | Immunity: {p['total_immunity']} rounds)"
                            )

                        wdr_msg = (
                            f"💸 *EXTERNAL WITHDRAWAL DETECTED* 💸\n\n"
                            f"• Detected Outflow: *{unexplained_delta:.2f} KES*\n"
                            f"• Previous Checked: *{self._last_checked_balance:.2f} KES*\n"
                            f"• New Balance: *{new_bal_float:.2f} KES*\n"
                            f"• Betting Delta: *{expected_delta:+.2f} KES*\n"
                            f"• *Reserves & Equity Re-anchored:* Banked reserves reset to `0.00 KES` (was `+{old_wdr_res:.2f} KES`). Peak balance synced to `{new_bal_float:.2f} KES` (Drawdown: `0.0%`).\n"
                            f"• *Recalibration Defense:* Session baselines adjusted. Prevented false stop-loss trigger or false drawdown dampening.{cal_note}"
                        )
                        asyncio.create_task(self.send_telegram_alert(wdr_msg))
                else:
                    self._last_balance_event_type = "BETTING_RECONCILED"
            
            self._last_checked_balance = new_bal_float
            self._expected_betting_delta_since_check = 0.0
            if self._last_balance_event_type not in ("EXTERNAL_WITHDRAWAL", "EXTERNAL_DEPOSIT"):
                self._peak_balance = max(getattr(self, "_peak_balance", new_bal_float), new_bal_float)
            else:
                self._peak_balance = new_bal_float

            # Capital Protection Guard: If live balance < bare_min_balance, enforce dry-run simulation mode
            if self.real_balance < self.bare_min_balance:
                if not self.dry_run:
                    self.dry_run = True
                    if "bot" in self.config:
                        self.config["bot"]["dry_run"] = True
                    self.current_balance = self.dry_run_balance
                    self.opening_balance = self.dry_run_opening_balance
                    self.authoritative_balance = self.dry_run_balance
                    self.engine.current_balance = self.dry_run_balance
                    self.save_status()
                    prot_msg = (
                        f"🛡️ *CAPITAL PROTECTION ENGAGED: LIVE BALANCE < {self.bare_min_balance:.2f} KES* 🛡️\n\n"
                        f"• Live Account Balance: *{self.real_balance:.2f} KES*\n"
                        f"• Bare Minimum Required: *{self.bare_min_balance:.2f} KES*\n"
                        f"• Virtual Demo Balance: *{self.dry_run_balance:.2f} KES*\n"
                        f"• *Action Taken:* Live wagering suspended. System automatically switched to *DRY RUN* simulation mode with virtual demo bankroll."
                    )
                    logger.warning(prot_msg.replace("*", ""))
                    asyncio.create_task(self.send_telegram_alert(prot_msg))

        # Reconcile active operating balance
        if self.dry_run:
            self.current_balance = self.dry_run_balance
            # Guard: live-withdrawal deltas must never collapse dry-run opening to ~1 KES
            # (that path previously forced T=13 via T=17-M and zero bets forever)
            if (
                self.dry_run_opening_balance is None
                or float(self.dry_run_opening_balance) < max(50.0, float(self.dry_run_balance or 0) * 0.25)
            ):
                self.dry_run_opening_balance = float(self.dry_run_balance or 1000.0)
            self.opening_balance = self.dry_run_opening_balance
            self.authoritative_balance = self.dry_run_balance
            self.engine.current_balance = self.dry_run_balance
            active_bal = float(self.get_wagerable_balance()) if hasattr(self, "get_wagerable_balance") else float(self.dry_run_balance)
            # Calibrate on WAGERABLE capital (ledger − vault ring-fence)
            active_open = float(self.dry_run_balance or self.dry_run_opening_balance or 1000.0)
            # Same capital hierarchy as live — wagerable drives allocate_system_capital
            try:
                if hasattr(self.engine, "allocate_system_capital"):
                    _al = self.engine.allocate_system_capital(float(active_bal))
                    self.engine.current_M = int(_al.get("M", self.engine.current_M))
                    logger.info(
                        f"🧬 [Dry-Run Capital Hierarchy] mode={_al.get('mode')} "
                        f"T={_al.get('T')} M={_al.get('M')} bal={active_bal:.2f}"
                    )
            except Exception as _dh:
                logger.debug(f"dry-run hierarchy note: {_dh}")
        else:
            if self.real_balance is not None:
                self.current_balance = self.real_balance
                self.authoritative_balance = self.real_balance
                self.engine.current_balance = self.real_balance
                self.engine.auto_scale_stake = bool(getattr(self, "auto_scale_stake", True))
                self.engine.auto_scale_max_units = int(getattr(self, "auto_scale_max_units", 32) or 32)
                self.engine.manual_base_stake = float(getattr(self, "start_bet_amount", 1.0) or 1.0)
                active_bal = self.real_balance
                active_open = self.real_opening_balance or self.real_balance
            else:
                active_bal = self.current_balance
                active_open = self.opening_balance

        if active_open is not None and not self.has_sent_startup_warning:
            # Startup Auto-Calibration ordering:
            # 1) If mid-sequence restore → scale units/targets only; keep locked T/M/step
            # 2) Else full scaled T/M/unit calibration
            # 3) Always rebaseline ledger opening so (balance - opening) == session profit
            _pre_active = bool(getattr(self.engine, "active_bet_sequence", False))
            _pre_step = int(getattr(self.engine, "martingale_step", 0) or 0)
            _pre_T = int(getattr(self.engine, "current_T", 5) or 5)
            _pre_M = int(getattr(self.engine, "current_M", 10) or 10)
            _preserve_seq = _pre_active or _pre_step > 0

            p = self.apply_scaled_calibration(
                active_open,
                persist_config=True,
                is_master_reset=False,
                source="STARTUP_AUTOCALIBRATION",
            )
            if _preserve_seq:
                # Do not smash an in-flight ladder with autocal T/M
                try:
                    self.engine.current_T = _pre_T
                    self.engine.current_M = _pre_M
                    self.engine.active_bet_sequence = True
                    self.engine.martingale_step = _pre_step
                    logger.info(
                        f"🔒 [Startup Autocal] Preserved in-flight sequence "
                        f"T={_pre_T} M={_pre_M} step={_pre_step}; units/targets scaled only"
                    )
                except Exception:
                    pass
            else:
                # Fresh session: clear any residual place identity after autocal
                self.last_signal = "WAIT"
                self.last_stake = 0.0
                self.last_base_stake = 0.0
                self.last_injection_stake = 0.0
                self._pending_p1_stake = 0.0
                self._p1_bet_active = False
                self.real_bet_placed_in_current_round = False

            # Ledger invariant rebaseline (fixes +4193-class drift after restore/autocal)
            try:
                self._rebaseline_ledger_invariant(reason="STARTUP_AUTOCALIBRATION")
            except Exception as _rb:
                logger.debug(f"ledger rebaseline note: {_rb}")

            base_unit = self.engine.base_unit
            T = self.engine.current_T
            M = self.engine.current_M
            
            # Compute comprehensive survival metrics using 64,294 empirical rounds baseline
            audit = self.engine.compute_capital_survival_audit(active_open, base_unit) if hasattr(self.engine, "compute_capital_survival_audit") else {}
            max_m_surv = audit.get("max_survivable_m", M)
            max_streak_surv = audit.get("max_survivable_cold_streak", T + max_m_surv)
            tier_badge = f"🟢 {p['tier_name']}" if active_open >= 1250.0 else "🟡 SUB-CAPITAL"
            tier_desc = f"Immunity: {p['total_immunity']} cold rounds. Buffer: {p['safety_buffer']:.2f} KES."
            rec_bulletproof = 2500.0
            rec_standard = 1250.0
            
            logger.info(
                f"🛡️ [Startup Dynamic Calibration] Opening={active_open:.2f} KES | Tier={p['tier_name']} | BaseUnit={base_unit:.2f} KES | "
                f"T={T}, M={M} | TotalImmunity={p['total_immunity']} rounds | SafetyBuffer={p['safety_buffer']:.2f} KES | "
                f"ProfitTarget=+{p['profit_target']:.2f} KES | StopLoss={p['stop_loss']:.2f} KES"
            )

            self.has_sent_startup_warning = True
            # Audit: single-writer lock for current_T/M after autocal (avoid T race)
            try:
                if getattr(self, "engine", None) is not None:
                    self.engine.current_T = int(T)
                    self.engine.base_T = int(T)
                    self.engine.current_M = int(M)
                    self.engine.base_M = int(M)
                    self.engine._post_autocal_T = int(T)
                    logger.info(
                        f"🔒 [T/M Sync] post-autocal engine.current_T={self.engine.current_T} "
                        f"current_M={self.engine.current_M}"
                    )
            except Exception as _te:
                logger.debug(f"T/M sync note: {_te}")
            
            # Determine if undercapitalized warning or informational startup audit alert is sent
            if not self.dry_run and active_open < 1250.0:
                warn_msg = (
                    f"🚨 *STARTUP SOLVENCY ALERT: LOW CAPITAL SURVIVABILITY* 🚨\n\n"
                    f"• *Active Bankroll:* *{active_open:.2f} KES*\n"
                    f"• *Calibrated Starting Stake:* *{base_unit:.2f} KES*\n"
                    f"• *Strategy Trigger:* Target T=*_{T}_*, Depth M=*_{M}_*\n"
                    f"• *Capital Tier:* *{p['tier_name']}*\n"
                    f"• *Cold Streak Survival Capacity:* *{p['total_immunity']} consecutive cold rounds*\n"
                    f"• *Max Sequence Cost:* `{p['max_seq_cost']:.2f} KES`\n\n"
                    f"⚠️ *RISK NOTICE:* Your bankroll is below half of recommended capital (2,500 KES). "
                    f"The system has engaged defensive survival calibration (`T={T}, M={M}`). Recommended capital for bulletproof performance: *{rec_bulletproof:.2f} KES*."
                )
                asyncio.create_task(self.send_telegram_alert(warn_msg))
            else:
                boot_msg = (
                    f"🚀 *STARTUP AUTO-CALIBRATION & SOLVENCY AUDIT* 🚀\n\n"
                    f"• *Mode:* `{'🧪 DRY RUN (Virtual)' if self.dry_run else '⚡ LIVE MONEY'}`\n"
                    f"• *Active Bankroll:* *{active_open:.2f} KES*\n"
                    f"• *Capital Tier:* *{p['tier_name']}*\n"
                    f"• *Starting Stake:* *{base_unit:.2f} KES* (Max: *{p['max_start_stake']:.2f} KES*)\n"
                    f"• *Strategy Trigger:* `T = {T}`, `M = {M}`\n"
                    f"• *Total Cold Streak Immunity:* 🛡️ *{p['total_immunity']} CONSECUTIVE ROUNDS* (`T={T} + M={M}`)\n"
                    f"• *Safety Buffer Capital:* `{p['safety_buffer']:.2f} KES`\n"
                    f"• *Session Targets:* Profit `+{p['profit_target']:.2f} KES` | Stop Loss `{p['stop_loss']:.2f} KES`\n"
                    f"• *Assessment:* _{tier_desc}_"
                )
                asyncio.create_task(self.send_telegram_alert(boot_msg))

        # Synchronize FinalStakeInjector balance and reconcile any pending bets
        self._sync_injector_balance()
        try:
            self._reconcile_injector_pending_bet()
        except Exception:
            pass

    async def monitor_ui_state(self) -> list:
        """
        Polls the live UI state of both betting panels to compile visual dashboard telemetry.
        """
        if not self.game_frame or not self.panels:
            return []

        panels_info = []
        for i, panel in enumerate(self.panels):
            try:
                # Active Tab
                active_tab_el = await panel.query_selector("button.tab.active, .tab.active")
                active_tab = await active_tab_el.inner_text() if active_tab_el else "Bet"
                
                # Auto Cashout Switch Status
                switchers = await panel.query_selector_all("app-ui-switcher, .input-switch")
                cashout_toggle = "UNKNOWN"
                if len(switchers) >= 2:
                    cashout_switcher = switchers[1]
                    inner_div = await cashout_switcher.query_selector("div.input-switch")
                    if inner_div:
                        classes = await inner_div.get_attribute("class") or ""
                        cashout_toggle = "OFF" if "off" in classes else "ON"
                
                # Cashout Point Value
                spinners = await panel.query_selector_all("app-spinner, .spinner")
                cashout_val = "1.10"
                if len(spinners) >= 2:
                    inp = await spinners[1].query_selector("input")
                    if inp:
                        cashout_val = await inp.input_value()
                else:
                    inputs = await panel.query_selector_all("input")
                    if len(inputs) >= 2:
                        cashout_val = await inputs[1].input_value()

                # Stake Value
                stake_val = "1.00"
                if spinners:
                    inp = await spinners[0].query_selector("input")
                    if inp:
                        stake_val = await inp.input_value()
                else:
                    inputs = await panel.query_selector_all("input")
                    if inputs:
                        stake_val = await inputs[0].input_value()

                # Bet Button State and text
                btn_state, _ = await self.get_button_state_and_el(i)
                btn_el = await panel.query_selector("button.bet")
                btn_text = await btn_el.inner_text() if btn_el else ""
                # Replace multiple whitespace and newlines for clean display
                btn_text_clean = " ".join(btn_text.split())

                panels_info.append({
                    "panel_index": i,
                    "active_tab": active_tab.strip(),
                    "cashout_toggle": cashout_toggle,
                    "cashout_multiplier": cashout_val,
                    "stake": stake_val,
                    "button_state": btn_state,
                    "button_text": btn_text_clean
                })
            except Exception as e:
                logger.debug(f"Could not extract full status for Panel #{i+1}: {e}")
                panels_info.append({
                    "panel_index": i,
                    "active_tab": "ERROR",
                    "cashout_toggle": "ERROR",
                    "cashout_multiplier": "ERROR",
                    "stake": "ERROR",
                    "button_state": "ERROR",
                    "button_text": f"Read failed: {str(e)}"
                })
        
        self.save_status(panels_info)
        return panels_info

    async def setup_auto_cashout(self, panel_index: int = 0, target_multiplier: float = 2.00) -> bool:
        """
        Sets up the panel at panel_index to run Auto Cash Out at target_multiplier.
        Steps:
        1. Select "Auto" Tab.
        2. Toggle "Auto Cash Out" Switch to ON if it's OFF.
        3. Clear default cashout input (usually 1.10) and type the target multiplier.

        FIXED: Lock acquired immediately; skip if already configured.
        """
        async with self.setup_lock:
            # Ensure panels are fresh (only if needed)
            await self.ensure_fresh_panels()
            if len(self.panels) <= panel_index:
                logger.warning(f"⚠️ Panel index {panel_index} out of bounds. Available panels: {len(self.panels)}")
                return False

            # Quick check: if already set to target, skip
            panel = self.panels[panel_index]
            try:
                spinners = await panel.query_selector_all("app-spinner")
                if not spinners:
                    spinners = await panel.query_selector_all(".spinner")
                cashout_input = None
                if len(spinners) >= 2:
                    cashout_input = await spinners[1].query_selector("input")
                else:
                    inputs = await panel.query_selector_all("input")
                    if len(inputs) >= 2:
                        cashout_input = inputs[1]
                if cashout_input:
                    current_val = await cashout_input.input_value()
                    if self._matches_numeric_value(current_val, target_multiplier):
                        logger.info(f"🎯 Auto cashout point on panel #{panel_index + 1} is already set to {current_val} (matches {target_multiplier:.2f}x).")
                        return True
            except Exception:
                pass

            try:
                return await self._setup_auto_cashout_internal(panel_index, target_multiplier)
            except Exception as e:
                err_str = str(e).lower()
                if "detached" in err_str or "context" in err_str or "target closed" in err_str:
                    logger.warning(f"⚠️ Detached frame/element during setup_auto_cashout: {e}. Retrying with fresh panels...")
                    self.panels = []
                    resolved = await self.ensure_fresh_panels()
                    if resolved and len(self.panels) > panel_index:
                        try:
                            return await self._setup_auto_cashout_internal(panel_index, target_multiplier)
                        except Exception as retry_err:
                            logger.error(f"❌ Retry setup_auto_cashout failed: {retry_err}")
                else:
                    self.log_error("setup_auto_cashout", "EXCEPTION", str(e), panel_index, target_mult=target_multiplier)
                return False

    @staticmethod
    def _matches_numeric_value(raw_val: str, target: float, tolerance: float = 0.001) -> bool:
        """
        Safely checks if a string representation in the DOM matches the target numeric value.
        Handles formatting differences like '4.00', '4.0', '4', '1.00', ' 1 ', etc.
        """
        if raw_val is None:
            return False
        try:
            cleaned = re.sub(r"[^\d.]", "", str(raw_val).strip())
            if not cleaned:
                return False
            return abs(float(cleaned) - float(target)) < tolerance
        except Exception:
            return False

    async def _set_input_field_value(self, input_el, target_str: str, target_val: float = None) -> bool:
        """
        Atomically sets an input field's value without leaving any prepended, appended, or remnant digits.
        Works across frameworks (Angular, React, Vue) by combining native HTMLInputElement property setter,
        complete DOM select/clear, Playwright native fill, and synthetic event cascade.
        """
        if target_val is None:
            try:
                target_val = float(re.sub(r"[^\d.]", "", target_str))
            except Exception:
                target_val = 0.0

        try:
            # Step 1: Focus and click the element
            await input_el.focus()
            try:
                await input_el.click(force=True, timeout=1000)
            except Exception:
                pass
            await asyncio.sleep(0.02)

            # Step 2: Native Descriptor Setter & Event Cascade (Bypasses framework wrappers & prevents character appending)
            await input_el.evaluate(
                "(el, val) => {"
                "  el.focus();"
                "  if (el.select) el.select();"
                "  const nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set;"
                "  if (nativeSetter) {"
                "    nativeSetter.call(el, val);"
                "  } else {"
                "    el.value = val;"
                "  }"
                "  el.dispatchEvent(new Event('input', { bubbles: true, cancelable: true }));"
                "  el.dispatchEvent(new Event('change', { bubbles: true, cancelable: true }));"
                "  el.dispatchEvent(new Event('blur', { bubbles: true, cancelable: true }));"
                "}",
                target_str
            )
            await asyncio.sleep(0.03)

            # Check if Step 2 succeeded
            current_val = await input_el.input_value()
            if self._matches_numeric_value(current_val, target_val):
                return True

            # Step 3: Playwright native fill (clears existing value completely before typing)
            await input_el.fill("")
            await asyncio.sleep(0.02)
            await input_el.fill(target_str)
            await asyncio.sleep(0.02)
            await input_el.press("Enter")

            current_val = await input_el.input_value()
            if self._matches_numeric_value(current_val, target_val):
                return True

            # Step 4: Total Keyboard Wipe Fallback (select-all with Backspace and Delete)
            await input_el.focus()
            await input_el.evaluate("el => { el.focus(); if (el.select) el.select(); }")
            await input_el.press("Control+A")
            await input_el.press("Meta+A")
            await input_el.press("Backspace")
            await input_el.press("Delete")
            await asyncio.sleep(0.02)
            await input_el.fill(target_str)
            await asyncio.sleep(0.02)
            await input_el.press("Enter")

            final_val = await input_el.input_value()
            return self._matches_numeric_value(final_val, target_val)

        except Exception as e:
            logger.warning(f"⚠️ _set_input_field_value encountered exception: {e}")
            return False

    async def _setup_auto_cashout_internal(self, panel_index: int = 0, target_multiplier: float = 2.00) -> bool:
        """
        Performs the actual DOM configuration for auto cashout.
        Assumes lock is already held and panels are valid.
        """
        if len(self.panels) <= panel_index:
            logger.warning(f"⚠️ Panel index {panel_index} out of bounds during lock execution. Available panels: {len(self.panels)}")
            return False
        panel = self.panels[panel_index]
        try:
            # 1. Select the "Auto" Tab / Button
            auto_tab = await panel.query_selector("button.tab:has-text('Auto'), .tab:has-text('Auto'), button:has-text('Auto')")
            if auto_tab:
                classes = await auto_tab.get_attribute("class") or ""
                if "active" not in classes:
                    if not await auto_tab.is_enabled():
                        logger.warning(f"⚠️ 'Auto' tab on panel #{panel_index + 1} is currently disabled/locked. Skipping configuration.")
                        return False
                    logger.info(f"🔘 Clicking 'Auto' tab on betting panel #{panel_index + 1}...")
                    try:
                        await auto_tab.click(timeout=1500, force=True, no_wait_after=True)
                    except Exception as click_err:
                        logger.warning(f"⚠️ Direct click on Auto tab failed: {click_err}. Trying standard click fallback...")
                        await auto_tab.click(timeout=2000, no_wait_after=True)
                    await asyncio.sleep(random.uniform(0.3, 0.7))
            else:
                self.log_error("setup_auto_cashout", "ELEMENT_MISSING", "Could not find Auto Tab button", panel_index)

            # 2. Toggle "Auto Cash Out" switcher ON and "Auto Bet" switcher OFF
            switchers = await panel.query_selector_all("app-ui-switcher")
            if not switchers:
                switchers = await panel.query_selector_all(".input-switch")

            if len(switchers) >= 2:
                # 2a. Force "Auto Bet" (switchers[0]) OFF to prevent native auto wagers
                autobet_switcher = switchers[0]
                inner_autobet_div = await autobet_switcher.query_selector("div.input-switch")
                is_autobet_on = False
                if inner_autobet_div:
                    classes = await inner_autobet_div.get_attribute("class") or ""
                    is_autobet_on = "off" not in classes
                else:
                    classes = await autobet_switcher.get_attribute("class") or ""
                    is_autobet_on = "off" not in classes

                if is_autobet_on:
                    if await autobet_switcher.is_enabled():
                        logger.info(f"🎛️ Deactivating game's native 'Auto Bet' switcher on panel #{panel_index + 1}...")
                        try:
                            await autobet_switcher.click(timeout=1500, force=True, no_wait_after=True)
                        except Exception as click_err:
                            logger.warning(f"⚠️ Direct click on Autobet switcher failed: {click_err}. Trying standard click fallback...")
                            await autobet_switcher.click(timeout=2000, no_wait_after=True)
                        await asyncio.sleep(random.uniform(0.3, 0.6))

                # 2b. Force "Auto Cash Out" (switchers[1]) ON
                cashout_switcher = switchers[1]
                inner_div = await cashout_switcher.query_selector("div.input-switch")
                is_off = False
                if inner_div:
                    classes = await inner_div.get_attribute("class") or ""
                    is_off = "off" in classes
                else:
                    classes = await cashout_switcher.get_attribute("class") or ""
                    is_off = "off" in classes or "ng-untouched" in classes

                if is_off:
                    if not await cashout_switcher.is_enabled():
                        logger.warning(f"⚠️ 'Auto Cash Out' switcher on panel #{panel_index + 1} is currently disabled/locked. Skipping toggle.")
                        return False
                    logger.info(f"🎛️ Activating 'Auto Cash Out' switcher on panel #{panel_index + 1}...")
                    try:
                        await cashout_switcher.click(timeout=1500, force=True, no_wait_after=True)
                    except Exception as click_err:
                        logger.warning(f"⚠️ Direct click on cashout switcher failed: {click_err}. Trying standard click fallback...")
                        await cashout_switcher.click(timeout=2000, no_wait_after=True)
                    await asyncio.sleep(random.uniform(0.5, 0.9))
            else:
                self.log_error("setup_auto_cashout", "SWITCHER_MISSING", f"Could not locate toggle switchers (found {len(switchers)})", panel_index)

            # 3. Enter target cashout multiplier (e.g. 2.00)
            spinners = await panel.query_selector_all("app-spinner")
            if not spinners:
                spinners = await panel.query_selector_all(".spinner")

            cashout_input = None
            if len(spinners) >= 2:
                cashout_input = await spinners[1].query_selector("input")
            else:
                inputs = await panel.query_selector_all("input")
                if len(inputs) >= 2:
                    cashout_input = inputs[1]

            if cashout_input:
                for attempt in range(5):
                    if await cashout_input.is_enabled():
                        break
                    logger.info(f"⏳ Waiting for cashout multiplier input to become enabled (attempt {attempt + 1}/5)...")
                    await asyncio.sleep(0.3)

                current_val = ""
                try:
                    current_val = await cashout_input.input_value()
                except Exception:
                    pass
                target_str = f"{target_multiplier:.2f}"
                if not self._matches_numeric_value(current_val, target_multiplier):
                    if not await cashout_input.is_enabled():
                        logger.warning(f"⚠️ Cashout input on panel #{panel_index + 1} is currently disabled/locked. Skipping multiplier update.")
                        return False
                    logger.info(f"✏️ Setting target cashout multiplier on panel #{panel_index + 1} to {target_str}x (was '{current_val}')...")
                    set_ok = await self._set_input_field_value(cashout_input, target_str, target_val=target_multiplier)
                    if set_ok:
                        logger.info(f"🎯 Auto cashout point verified & set to {target_str} on panel #{panel_index + 1}.")
                    else:
                        final_val = await cashout_input.input_value()
                        logger.warning(f"⚠️ Auto cashout input shows '{final_val}' (target: {target_str}x) on panel #{panel_index + 1}.")
                else:
                    logger.info(f"🎯 Auto cashout point on panel #{panel_index + 1} is already set to {current_val} (matches {target_str}x).")
            else:
                self.log_error("setup_auto_cashout", "INPUT_MISSING", "Could not find cashout multiplier input", panel_index)

            return True
        except Exception as e:
            self.log_error("setup_auto_cashout", "EXCEPTION", str(e), panel_index, target_mult=target_multiplier)
            return False

    async def get_button_state_and_el(self, panel_index: int = 0):
        """
        Retrieves the betting button element and its current label state (BET, CANCEL, CASHOUT, UNKNOWN).
        FIXED: No redundant ensure_fresh_panels; retry once on detachment.
        """
        if len(self.panels) <= panel_index:
            return "UNKNOWN", None

        try:
            panel = self.panels[panel_index]
            btn = await panel.query_selector("button.bet")
            if not btn:
                return "UNKNOWN", None
            text = await btn.inner_text()
            text_lower = text.lower()
            if "cancel" in text_lower:
                return "CANCEL", btn
            elif "cash" in text_lower or "out" in text_lower:
                return "CASHOUT", btn
            elif "bet" in text_lower:
                return "BET", btn
            return "UNKNOWN", btn
        except Exception as e:
            err_str = str(e).lower()
            if "detached" in err_str or "context" in err_str or "target closed" in err_str:
                logger.warning(f"⚠️ Detached frame/element in get_button_state_and_el: {e}. Retrying with fresh panels...")
                await self.ensure_fresh_panels(force_verify=True)
                if len(self.panels) > panel_index:
                    try:
                        panel = self.panels[panel_index]
                        btn = await panel.query_selector("button.bet")
                        if btn:
                            text = await btn.inner_text()
                            text_lower = text.lower()
                            if "cancel" in text_lower:
                                return "CANCEL", btn
                            elif "cash" in text_lower or "out" in text_lower:
                                return "CASHOUT", btn
                            elif "bet" in text_lower:
                                return "BET", btn
                            return "UNKNOWN", btn
                    except Exception:
                        pass
            return "UNKNOWN", None

    def is_secondary_requalified(self) -> bool:
        """
        Strict requalification for Panel-2 after a loss (precision sieve):
          • force override always passes
          • consecutive >=2.00x hits >= sec_consecutive_hits_required (default 2)
          • OR rolling window: >= sec_requalify_hits in last sec_requalify_window
          • NO soft "any of last 3" pass (was causing over-firing)
          • cold-start only when < 3 crashes observed
        """
        if getattr(self, "sec_force_override", False):
            return True

        hits_req = max(2, int(getattr(self, "sec_consecutive_hits_required", 2) or 2))
        if int(getattr(self, "sec_consecutive_hits", 0) or 0) >= hits_req:
            return True

        window_sz = max(3, int(getattr(self, "sec_requalify_window", 5) or 5))
        target_hits = max(2, int(getattr(self, "sec_requalify_hits", 3) or 3))
        recent = list(getattr(self.engine, "recent_crashes", []) or [])

        if len(recent) < 3:
            return True  # true cold-start only

        if len(recent) >= window_sz:
            sub = recent[-window_sz:]
            hits_in_window = sum(1 for c in sub if float(c) >= 2.0)
            if hits_in_window >= target_hits:
                return True
        return False

    def are_secondary_metrics_aligned(self) -> bool:
        """
        Precision sieve for Panel-2 Bet-1 entry.
        Blocks cold patches, overload/cluster, weak STANDARD strength, and rate-limit spam.
        """
        if getattr(self, "sec_force_override", False):
            logger.info("⚡ [Secondary Metrics Audit] Forced Aligned=True via /sec_force override.")
            return True

        # Rate limit: min rounds between new chains
        try:
            rno = int(getattr(self.engine, "last_round_no", 0) or getattr(self, "_last_processed_round", 0) or 0)
        except Exception:
            rno = 0
        min_gap = int(getattr(self, "sec_min_rounds_between_chains", 4) or 4)
        last_chain = int(getattr(self, "_sec_last_chain_round", 0) or 0)
        if last_chain > 0 and rno > 0 and (rno - last_chain) < min_gap:
            logger.info(
                f"📊 [Secondary Metrics Audit] Rate-limit: only {rno - last_chain} rounds since last chain "
                f"(need {min_gap}). Aligned=False"
            )
            return False
        loss_lock = int(getattr(self, "_sec_loss_lock_until_round", 0) or 0)
        if loss_lock > 0 and rno > 0 and rno < loss_lock:
            logger.info(f"📊 [Secondary Metrics Audit] Post-loss lock until round {loss_lock}. Aligned=False")
            return False

        comp = getattr(self.engine, "last_composite", None) or {}
        action = str(comp.get("action", "STANDARD") or "STANDARD")
        sig_strength = float(comp.get("signal_strength", 0.0) or 0.0)

        # Overload / cluster gate (shared risk family with P1)
        if bool(getattr(self, "sec_block_on_overload", True)):
            try:
                pred = getattr(self.engine, "last_prediction", None) or {}
                overload = float(pred.get("overload", comp.get("overload", 0.0)) or 0.0)
                cluster = bool(pred.get("cluster", comp.get("cluster", False)))
                thr = float(
                    (self.config.get("strategy") or {}).get("overload_entry_threshold", 0.85)
                    if isinstance(self.config, dict) else 0.85
                )
                if cluster or overload >= thr:
                    logger.info(
                        f"📊 [Secondary Metrics Audit] Overload/cluster block "
                        f"(overload={overload:.2f} thr={thr:.2f} cluster={cluster}). Aligned=False"
                    )
                    return False
            except Exception:
                pass

        crashes = list(getattr(self.engine, "recent_crashes", []) or [])
        cold_win = int(getattr(self, "sec_cold_window", 5) or 5)
        max_cold = int(getattr(self, "sec_max_cold_in_window", 3) or 3)
        if len(crashes) >= cold_win:
            sub = crashes[-cold_win:]
            cold_n = sum(1 for c in sub if float(c) < 2.0)
            if cold_n >= max_cold:
                logger.info(
                    f"📊 [Secondary Metrics Audit] Local cold patch {cold_n}/{cold_win} <2.00x. Aligned=False"
                )
                return False

        min_str = float(getattr(self, "sec_min_strength", 0.45) or 0.45)

        # EXPLOIT path: higher bar for precision (no free pass on mild strength alone)
        if action == "EXPLOIT_AGGRESSIVE" and sig_strength >= 0.55:
            logger.info(
                f"📊 [Secondary Metrics Audit] EXPLOIT_AGGRESSIVE aligned "
                f"(Strength={sig_strength:.2f})"
            )
            return True
        if action == "EXPLOIT_MILD" and sig_strength >= max(0.55, float(getattr(self, "sec_min_strength", 0.45) or 0.45)):
            # Still require non-cold SMA5
            if len(crashes) >= 5:
                sma5 = sum(float(c) for c in crashes[-5:]) / 5.0
                if sma5 < 1.35:
                    logger.info(
                        f"📊 [Secondary Metrics Audit] EXPLOIT_MILD blocked SMA5={sma5:.2f}<1.35"
                    )
                    return False
            logger.info(
                f"📊 [Secondary Metrics Audit] EXPLOIT_MILD aligned "
                f"(Strength={sig_strength:.2f})"
            )
            return True

        # Pattern tracker — soft signal only (cannot alone force P2 alignment; research: no predictive edge)
        pi = self.config.get("precision_intelligence") if isinstance(self.config.get("precision_intelligence"), dict) else {}
        if bool(pi.get("p2_pattern_hard_pass", False)):
            if hasattr(self.engine, "pattern_tracker") and self.engine.pattern_tracker:
                try:
                    cur_w = self.engine.get_current_window() if hasattr(self.engine, "get_current_window") else None
                    if cur_w is not None:
                        adv = self.engine.pattern_tracker.get_best_target_advice(cur_w, regime_action=action)
                        soft_min = float(pi.get("p2_pattern_soft_min_confidence", 0.60) or 0.60)
                        if adv.get("advised", False) and float(adv.get("confidence", 0) or 0) >= soft_min:
                            logger.info(
                                f"📊 [Secondary Metrics Audit] Pattern soft-pass "
                                f"(Confidence={float(adv.get('confidence', 0)):.2f})"
                            )
                            return True
                except Exception:
                    pass
        else:
            # Log pattern score for diagnostics without granting alignment
            try:
                if hasattr(self.engine, "pattern_tracker") and self.engine.pattern_tracker:
                    cur_w = self.engine.get_current_window() if hasattr(self.engine, "get_current_window") else None
                    if cur_w is not None:
                        adv = self.engine.pattern_tracker.get_best_target_advice(cur_w, regime_action=action)
                        if adv:
                            logger.info(
                                f"📊 [Secondary Metrics Audit] Pattern advisory only "
                                f"(advised={adv.get('advised')} conf={float(adv.get('confidence', 0) or 0):.2f}) — not a hard pass"
                            )
            except Exception:
                pass

        if len(crashes) < 8:
            # Not enough history — require at least mild strength
            ok = sig_strength >= min_str or action.startswith("EXPLOIT")
            logger.info(
                f"📊 [Secondary Metrics Audit] Short history strength={sig_strength:.2f} "
                f"min={min_str:.2f} | Aligned={ok}"
            )
            return bool(ok)

        sma5 = sum(float(c) for c in crashes[-5:]) / 5.0
        # STANDARD needs both strength and non-cold SMA
        if action == "STANDARD":
            aligned = (sig_strength >= min_str) and (sma5 >= 1.40)
        elif action in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE"):
            aligned = sma5 >= 1.25 or sig_strength >= 0.40
        else:
            aligned = (sig_strength >= min_str) and (sma5 >= 1.35)

        logger.info(
            f"📊 [Secondary Metrics Audit] SMA5={sma5:.2f} action={action} "
            f"strength={sig_strength:.2f} | Aligned={aligned}"
        )
        if not aligned:
            return False

        # Tier-3 soft probability gate (never raises stake; can only block)
        try:
            nro = getattr(self.engine, "neural_optimizer", None)
            if nro is not None and hasattr(nro, "panel2_soft_eligibility"):
                tgt = float(getattr(self, "sec_target_multiplier", 2.0) or 2.0)
                gate = nro.panel2_soft_eligibility(self.engine, higher_target=tgt)
                if not gate.get("eligible", True):
                    logger.info(
                        f"📊 [Secondary Metrics Audit] Tier-3 soft gate BLOCK "
                        f"({gate.get('reason')}). Aligned=False"
                    )
                    return False
                logger.info(
                    f"📊 [Secondary Metrics Audit] Tier-3 soft gate OK ({gate.get('reason')})"
                )
        except Exception as e:
            logger.debug(f"Tier-3 soft gate note: {e}")

        return True

    def select_conservative_secondary_target(self, min_target: float = 1.5, max_target: Optional[float] = None) -> float:
        """
        Dynamically selects a conservative target cashout multiplier for Panel 2 based on
        current regime state, ETI, and pattern advice.
        Enforces prudent ceilings (e.g. <= 2.0x in standard/mild regimes unless strong empirical edge).
        """
        comp = getattr(self.engine, "last_composite", None) or {}
        action = comp.get("action", "STANDARD")
        eti_val = comp.get("eti", {}).get("eti", 0.0) if isinstance(comp.get("eti"), dict) else 0.0
        
        # Base ceiling determined by regime
        if action == "EXPLOIT_AGGRESSIVE":
            regime_cap = 3.0
        elif action == "EXPLOIT_MILD":
            regime_cap = 2.5
        else:
            regime_cap = 2.0
            
        # Modulate cap with ETI
        if eti_val < -30.0:
            regime_cap += 0.5
        elif eti_val > 10.0:
            regime_cap = min(regime_cap, 2.0)
            
        # Respect user configured max_target bound
        effective_max = min(regime_cap, max_target) if max_target is not None else regime_cap
        effective_max = max(min_target, effective_max)

        # Tier-4: tighten cap using nested threshold probs (never raises above regime/user cap)
        try:
            nro = getattr(self.engine, "neural_optimizer", None)
            if nro is not None and hasattr(nro, "advise_secondary_target_cap"):
                adv = nro.advise_secondary_target_cap(
                    self.engine, regime_cap=effective_max, min_target=min_target
                )
                tightened = float(adv.get("target_cap", effective_max))
                if tightened < effective_max - 1e-9:
                    logger.info(
                        f"🎯 [Tier-4 Target Tighten] {effective_max:.2f}x → {tightened:.2f}x "
                        f"({adv.get('reason')})"
                    )
                effective_max = max(min_target, min(effective_max, tightened))
        except Exception as e:
            logger.debug(f"Tier-4 target tighten note: {e}")
        
        # Query engine's pattern & delay selector within this bounded range
        selected = self.engine.select_secondary_panel_cashout(
            min_target=min_target,
            max_target=effective_max
        )
        
        final_target = max(min_target, min(selected, effective_max))
        logger.info(f"🎯 [Target Capping Sieve] Regime={action} (ETI={eti_val:.1f}) | Cap={effective_max:.2f}x | Selected={final_target:.2f}x")
        return final_target

    async def _delayed_balance_reconcile(self, delay_seconds: float = 2.5):
        """Deprecated: Replaced by centralized round-end settlement and implied ledger."""
        pass

    def _ensure_p0_authorities(self) -> None:
        """Lazily initialize durable P0 authorities & strictly shadow-gated engines."""
        if getattr(self, "_p0_initialized", False) and getattr(self, "exec_adapter", None) is not None:
            return
        try:
            _cfg = getattr(self, "config", None) or {}
            _ddir = str(data_dir(_cfg))
        except Exception:
            _ddir = "."
        _p0_dir = os.path.join(_ddir, "p0_state")

        if getattr(self, "capital_auth", None) is None:
            self.capital_auth = CapitalAuthorizationService(
                reserve_floor_kes=5.0,
                minimum_stake_kes=max(1, int(getattr(self, "min_stake", 1) or 1)),
                p2_downgrade_policy=CRADowngradePolicy.HALT,
                state_path=os.path.join(_p0_dir, "capital_auth.json"),
            )
        if getattr(self, "bet_ledger", None) is None:
            _opening = getattr(self, "opening_balance", None) or getattr(self, "dry_run_balance", 0.0) or 0.0
            self.bet_ledger = BetLifecycleLedger(
                starting_equity=_opening,
                state_path=os.path.join(_p0_dir, "bet_lifecycle_ledger.json"),
            )
        if getattr(self, "exec_adapter", None) is None:
            self.exec_adapter = ExecutionAdapter(
                state_path=os.path.join(_p0_dir, "execution_adapter.json"),
            )
        if getattr(self, "round_processor", None) is None:
            self.round_processor = RoundEventProcessor(
                state_path=os.path.join(_p0_dir, "round_event_processor.json"),
            )
        if getattr(self, "health_monitor", None) is None:
            self.health_monitor = SystemHealthMonitor(
                log_path=os.path.join(_p0_dir, "diagnostic_events.jsonl"),
            )
        if getattr(self, "boxcar_engine", None) is None:
            self.boxcar_engine = BoxcarRecoveryEngine(
                state_path=os.path.join(_p0_dir, "boxcar_recovery.json"),
            )
        if getattr(self, "heavy_tail_engine", None) is None:
            self.heavy_tail_engine = HeavyTailEngine(
                state_path=os.path.join(_p0_dir, "heavy_tail.json"),
            )
        if getattr(self, "pbdrm_shadow", None) is None:
            self.pbdrm_shadow = PBDRMShadowEngine(
                state_path=os.path.join(_p0_dir, "pbdrm_shadow.json"),
            )

        # Sync restored UNKNOWN panel locks immediately (fail-closed across restarts)
        self._p1_unknown_order = bool(self.exec_adapter.has_unknown_order("P1")) or bool(getattr(self, "_p1_unknown_order", False))
        self._p2_unknown_order = bool(self.exec_adapter.has_unknown_order("P2")) or bool(getattr(self, "_p2_unknown_order", False))
        if not hasattr(self, "_active_p1_event_id"):
            self._active_p1_event_id = None
        if not hasattr(self, "_active_p2_event_id"):
            self._active_p2_event_id = None
        if not hasattr(self, "_active_p1_order_id"):
            self._active_p1_order_id = None
        if not hasattr(self, "_active_p2_order_id"):
            self._active_p2_order_id = None
        if not hasattr(self, "_last_exec_outcome"):
            self._last_exec_outcome = "IDLE"
        if not hasattr(self, "_last_exec_reason"):
            self._last_exec_reason = "IDLE"
        if not hasattr(self, "_last_exec_order_id"):
            self._last_exec_order_id = ""
        self._p0_initialized = True

    def _is_secondary_missing_panel_sim_authorized(self) -> bool:
        """
        Explicit authorization gate for simulating a secondary (P2) bet when the
        second DOM panel is unavailable during dry-run. Defaults to False (fail-closed)
        so genuine failures or unexpected missing panels never silently book SIMULATED_PLACED.
        """
        if not bool(getattr(self, "dry_run", False)):
            return False
        explicit_attr = getattr(self, "allow_missing_secondary_panel_sim", None)
        if isinstance(explicit_attr, bool):
            return explicit_attr
        cfg = getattr(self, "config", None)
        if not isinstance(cfg, dict):
            return False
        bot_cfg = cfg.get("bot") if isinstance(cfg.get("bot"), dict) else {}
        if "dry_run_allow_missing_panel_sim" in bot_cfg:
            return bool(bot_cfg.get("dry_run_allow_missing_panel_sim"))
        sec_cfg = cfg.get("secondary_betting") if isinstance(cfg.get("secondary_betting"), dict) else {}
        if "allow_missing_panel_sim" in sec_cfg:
            return bool(sec_cfg.get("allow_missing_panel_sim"))
        sec_nested = cfg.get("secondary") if isinstance(cfg.get("secondary"), dict) else {}
        if "allow_missing_panel_sim" in sec_nested:
            return bool(sec_nested.get("allow_missing_panel_sim"))
        return False

    def reconcile_unknown_order(
        self,
        panel_id: str,
        *,
        order_was_accepted: bool,
        evidence: str,
        actual_stake_int: Optional[int] = None,
        settle_won: Optional[bool] = None,
        payout_multiplier: Optional[float] = None,
    ) -> dict:
        """
        Single authoritative operational reconciliation workflow for UNKNOWN orders.
        Coordinates ExecutionAdapter, BetLifecycleLedger, CapitalAuthorizationService,
        FinalStakeInjector, and panel lock flags atomically.
        """
        self._ensure_p0_authorities()
        pid = str(panel_id or "").strip().upper()
        if pid not in ("P1", "P2"):
            return {"ok": False, "error": f"Invalid panel_id {panel_id!r} (expected P1 or P2)"}
        ev = str(evidence or "").strip()
        if not ev:
            return {"ok": False, "error": "Non-empty confirmation evidence is required"}

        oid = getattr(self, "_active_p1_order_id" if pid == "P1" else "_active_p2_order_id", None)
        eid = getattr(self, "_active_p1_event_id" if pid == "P1" else "_active_p2_event_id", None)
        if not oid:
            # Recover from durable ExecutionAdapter state after restart
            unresolved = [o for o in self.exec_adapter.get_unresolved_for_panel(pid) if o.state == OrderState.UNKNOWN]
            if unresolved:
                oid = unresolved[0].order_id
                eid = eid or oid
        if not oid:
            return {"ok": False, "error": f"No UNKNOWN order found for panel {pid}"}

        # 1. ExecutionAdapter: UNKNOWN -> ACCEPTED or REJECTED
        rec = self.exec_adapter.reconcile_unknown(oid, order_was_accepted=bool(order_was_accepted), reason=ev)

        # 2. BetLifecycleLedger: UNKNOWN -> ACCEPTED or REJECTED (+ optional settlement)
        settled_now = False
        pnl_delta = "0.00"
        if eid and self.bet_ledger.get_entry(eid) is not None:
            entry = self.bet_ledger.get_entry(eid)
            if entry.placement_status == LifecycleStatus.UNKNOWN:
                self.bet_ledger.resolve_unknown(eid, accepted=bool(order_was_accepted), evidence=ev)
            if order_was_accepted and settle_won is not None:
                ok_s, d_pnl = self.bet_ledger.settle(
                    eid,
                    won=bool(settle_won),
                    payout_multiplier=payout_multiplier,
                    note=f"reconcile_settle: {ev}",
                )
                if ok_s:
                    settled_now = True
                    pnl_delta = str(d_pnl)
                    self.exec_adapter.mark_outcome(oid, OrderState.SETTLED, f"reconcile_settled: {ev}")

        # 3. CapitalAuthorizationService: reconcile amount or release reservation
        if order_was_accepted and not settled_now:
            self.capital_auth.reconcile_reservation(
                eid or oid,
                actual_amount_int=actual_stake_int,
                note=f"reconcile_accepted: {ev}",
            )
        else:
            self.capital_auth.release(eid or oid)

        # 4. FinalStakeInjector (P1 only): resolve FROZEN state consistently
        if pid == "P1" and getattr(self, "injector", None) is not None and getattr(self.injector, "state", None) == InjectorState.FROZEN:
            try:
                if not order_was_accepted:
                    self.injector.manual_resolve("void")
                elif settle_won is not None:
                    self.injector.manual_resolve("win" if settle_won else "loss")
            except Exception as inj_rec_err:
                self._emit_diag(DiagnosticSeverity.LEVEL_2_DEGRADED, "injector", "RECONCILE_NOTE", str(inj_rec_err), panel_id=pid)

        # 5. Clear panel UNKNOWN lock ONLY after all authorities are reconciled
        if pid == "P1":
            self._p1_unknown_order = bool(self.exec_adapter.has_unknown_order("P1"))
            if not order_was_accepted or settled_now:
                self._pending_p1_stake = 0.0
                self._p1_bet_active = False
                self._active_p1_event_id = None
                self._active_p1_order_id = None
        else:
            self._p2_unknown_order = bool(self.exec_adapter.has_unknown_order("P2"))
            if not order_was_accepted or settled_now:
                self._pending_p2_stake = 0.0
                self._p2_bet_active = False
                self._active_p2_event_id = None
                self._active_p2_order_id = None

        self._emit_diag(
            DiagnosticSeverity.LEVEL_1_INFO,
            "reconciliation",
            "UNKNOWN_ORDER_RECONCILED",
            f"panel={pid} order={oid} accepted={order_was_accepted} settled={settled_now} pnl={pnl_delta} evidence={ev}",
            panel_id=pid,
        )
        return {
            "ok": True,
            "panel_id": pid,
            "order_id": oid,
            "event_id": eid,
            "order_state": rec.state.value,
            "order_was_accepted": bool(order_was_accepted),
            "settled": settled_now,
            "realized_pnl": pnl_delta,
            "panel_lock_cleared": not bool(self.exec_adapter.has_unknown_order(pid)),
        }

    def get_unified_runtime_status(self) -> dict:
        """Read-only status snapshot of P0 authorities, shadow engines, and health."""
        self._ensure_p0_authorities()
        try:
            cons_ok, cons_diff, cons_detail = self.bet_ledger.verify_conservation()
        except Exception as e:
            cons_ok, cons_diff, cons_detail = False, None, {"error": str(e)}
        rp_status = self.round_processor.get_status()
        exec_status = self.exec_adapter.get_status()
        unknown_n = len(exec_status.get("unknown_orders", []))
        health = self.health_monitor.evaluate(
            unknown_orders=unknown_n,
            conservation_ok=cons_ok,
            retryable_rounds=int(rp_status.get("status_counts", {}).get("FAILED_RETRYABLE", 0) or 0),
            quarantined_rounds=int(rp_status.get("total_quarantined", 0) or 0),
        )
        return {
            "mode": "DRY_RUN_VIRTUAL" if getattr(self, "dry_run", True) else "LIVE_REAL",
            "health": health,
            "capital_auth": self.capital_auth.snapshot(),
            "execution_adapter": exec_status,
            "round_processor": rp_status,
            "virtual_ledger": self.bet_ledger.virtual_summary(),
            "ledger_conservation": {
                "ok": cons_ok,
                "discrepancy": str(cons_diff) if cons_diff is not None else None,
                "detail": cons_detail,
            },
            "shadow_engines": {
                "boxcar_recovery": self.boxcar_engine.get_status(),
                "heavy_tail": self.heavy_tail_engine.get_status(),
                "pbdrm_shadow": self.pbdrm_shadow.get_status(),
            },
        }

    def _emit_diag(self, severity: DiagnosticSeverity, component: str, code: str, message: str, *, round_no=None, panel_id=None) -> None:
        try:
            self._ensure_p0_authorities()
            self.health_monitor.record(severity, component, code, message, round_no=round_no, panel_id=panel_id)
        except Exception:
            logger.debug(f"[{component}:{code}] {message}")

    async def execute_bet(self, panel_index: int, stake: float, *, order_id: str = "") -> bool:
        """
        Reconciliation-first bet execution wrapper (P0).
        NEVER retries after an execution exception or ambiguous click — transitions
        to durable UNKNOWN and blocks subsequent orders on that panel until reconciled.
        """
        self._ensure_p0_authorities()
        panel_id = "P1" if panel_index == 0 else "P2"
        self._last_exec_outcome = "REJECTED"
        self._last_exec_reason = "REJECTED"

        if self.is_profit_target_locked or self.is_stop_loss_locked or not getattr(self.engine, "session_active", True):
            logger.info(f"🛡️ [Session Locked] Refusing to place bet on panel #{panel_index + 1}: {self.session_lock_reason or 'Session is locked'}")
            self._last_exec_reason = "SESSION_LOCKED"
            return False

        # P0 F05: Durable UNKNOWN-order lock check BEFORE touching DOM
        if (panel_index == 0 and getattr(self, "_p1_unknown_order", False)) or (
            panel_index != 0 and getattr(self, "_p2_unknown_order", False)
        ):
            msg = f"Panel {panel_id} blocked by unresolved UNKNOWN order — reconcile before next entry."
            logger.error(f"🛑 [UNKNOWN LOCK] {msg}")
            self._last_exec_outcome = "UNKNOWN"
            self._last_exec_reason = "PANEL_UNKNOWN_LOCK"
            self._emit_diag(DiagnosticSeverity.LEVEL_3_CRITICAL, "execution", "PANEL_UNKNOWN_LOCK", msg, panel_id=panel_id)
            return False

        try:
            _adapter_resp = self.exec_adapter.can_prepare(panel_id)
        except Exception as _ap_err:
            _exc_type = type(_ap_err).__name__
            logger.error(f"🛑 [EXECUTION ADAPTER LOCK] Panel {panel_id} can_prepare raised {_exc_type}; failing closed.")
            self._last_exec_outcome = "REJECTED"
            self._last_exec_reason = "ADAPTER_CHECK_FAILED"
            self._emit_diag(
                DiagnosticSeverity.LEVEL_3_CRITICAL,
                "execution",
                "ADAPTER_CHECK_FAILED",
                f"Panel {panel_id} adapter readiness check failed ({_exc_type}).",
                panel_id=panel_id,
            )
            return False
        if (
            not isinstance(_adapter_resp, (tuple, list))
            or len(_adapter_resp) != 2
            or not isinstance(_adapter_resp[0], bool)
        ):
            _resp_type = type(_adapter_resp).__name__
            logger.error(f"🛑 [EXECUTION ADAPTER LOCK] Panel {panel_id} can_prepare returned malformed response ({_resp_type}); failing closed.")
            self._last_exec_outcome = "REJECTED"
            self._last_exec_reason = "ADAPTER_CHECK_FAILED"
            self._emit_diag(
                DiagnosticSeverity.LEVEL_3_CRITICAL,
                "execution",
                "ADAPTER_CHECK_FAILED",
                f"Panel {panel_id} adapter readiness returned invalid response ({_resp_type}).",
                panel_id=panel_id,
            )
            return False
        can_prep, prep_why = _adapter_resp[0], str(_adapter_resp[1] or "")
        if not can_prep:
            logger.error(f"🛑 [EXECUTION ADAPTER LOCK] Panel {panel_id} cannot prepare new order.")
            self._last_exec_outcome = "UNKNOWN" if "UNKNOWN" in prep_why.upper() else "REJECTED"
            self._last_exec_reason = "ADAPTER_PREPARE_BLOCKED"
            self._emit_diag(DiagnosticSeverity.LEVEL_3_CRITICAL, "execution", "ADAPTER_PREPARE_BLOCKED", f"Panel {panel_id} prepare denied", panel_id=panel_id)
            return False

        if len(self.panels) <= panel_index:
            logger.warning(f"⚠️ Panel #{panel_index + 1} is not available.")
            self._last_exec_reason = "PANEL_UNAVAILABLE"
            return False

        try:
            return await self._execute_bet_internal(panel_index, stake, order_id=order_id)
        except Exception as e:
            # P0 F04: NEVER retry _execute_bet_internal after an exception — a click may have landed!
            active_oid = getattr(self, "_last_exec_order_id", "") or order_id
            rec = self.exec_adapter.get_order(active_oid) if active_oid else None
            if rec is not None and rec.state == OrderState.SUBMITTING:
                self.exec_adapter.mark_outcome(active_oid, OrderState.UNKNOWN, f"EXCEPTION_POST_CLICK: {e}")
                if panel_index == 0:
                    self._p1_unknown_order = True
                else:
                    self._p2_unknown_order = True
                self._last_exec_outcome = "UNKNOWN"
                self._last_exec_reason = "EXCEPTION_POST_CLICK"
                self._emit_diag(
                    DiagnosticSeverity.LEVEL_3_CRITICAL,
                    "execution",
                    "EXCEPTION_POST_CLICK_UNKNOWN",
                    f"Order {active_oid} marked UNKNOWN after post-click exception (NO RETRY): {e}",
                    panel_id=panel_id,
                )
            elif rec is not None and rec.state == OrderState.PREPARED:
                _pre_state = OrderState.SIMULATED_REJECTED if self.dry_run else OrderState.REJECTED
                self.exec_adapter.mark_outcome(active_oid, _pre_state, f"EXCEPTION_PRE_CLICK: {e}")
                self._last_exec_outcome = _pre_state.value
                self._last_exec_reason = "EXCEPTION_PRE_CLICK"
                self._emit_diag(DiagnosticSeverity.LEVEL_2_DEGRADED, "execution", "EXCEPTION_PRE_CLICK", str(e), panel_id=panel_id)
            else:
                self._last_exec_reason = "EXCEPTION"
                self.log_error("execute_bet", "EXCEPTION", str(e), panel_index, stake)
                self._emit_diag(DiagnosticSeverity.LEVEL_2_DEGRADED, "execution", "EXCEPTION", str(e), panel_id=panel_id)
            return False

    async def _execute_bet_internal(self, panel_index: int, stake: float, *, order_id: str = "") -> bool:
        self._ensure_p0_authorities()
        panel_id = "P1" if panel_index == 0 else "P2"
        if self.is_profit_target_locked or self.is_stop_loss_locked or not getattr(self.engine, "session_active", True):
            logger.info(f"🛡️ [Session Locked] Refusing to place bet on panel #{panel_index + 1}: {self.session_lock_reason or 'Session is locked'}")
            self._last_exec_outcome = "SIMULATED_REJECTED" if self.dry_run else "REJECTED"
            self._last_exec_reason = "SESSION_LOCKED"
            return False

        if len(self.panels) <= panel_index:
            logger.warning(f"⚠️ Panel index {panel_index} out of bounds during bet execution. Available panels: {len(self.panels)}")
            self._last_exec_outcome = "SIMULATED_REJECTED" if self.dry_run else "REJECTED"
            self._last_exec_reason = "PANEL_UNAVAILABLE"
            return False

        # Canonical P0 stake policy: WHOLE KES floored DOWN (never inflate)
        _exec_approval = finalise_stake_int(
            stake,
            (),
            minimum_kes=max(1, int(getattr(self, "min_stake", 1) or 1)),
        )
        if not _exec_approval.approved:
            logger.warning(f"🛡️ [Stake Policy] Refusing bet on panel #{panel_index + 1}: {_exec_approval.reason} (proposed={stake})")
            self.log_error("execute_bet", "STAKE_POLICY_REJECTED", _exec_approval.reason, panel_index, stake)
            self._last_exec_outcome = "SIMULATED_REJECTED" if self.dry_run else "REJECTED"
            self._last_exec_reason = "STAKE_POLICY_REJECTED"
            return False
        stake_int = _exec_approval.approved_int
        actual_stake = float(stake_int)
        stake = actual_stake
        stake_str = str(stake_int)

        rno_cur = int(getattr(self, "current_round_no", 0) or 0) + 1
        oid = str(order_id or f"ord_{panel_id}_{rno_cur}_{int(time.time() * 1000)}")
        self.exec_adapter.prepare(oid, panel_id, rno_cur, stake_int)
        self._last_exec_order_id = oid

        panel = self.panels[panel_index]
        # 1. Input stake amount
        spinners = await panel.query_selector_all("app-spinner, .spinner")
        stake_input = None
        if spinners:
            stake_input = await spinners[0].query_selector("input")
        else:
            stake_input = await panel.query_selector("input")

        verified_dom_val = ""
        if stake_input:
            current_val = ""
            try:
                current_val = await stake_input.input_value()
            except Exception:
                pass

            _cur_ok, _, _ = verify_exact_dom_stake(current_val, stake_int)
            is_already_set = _cur_ok

            if not is_already_set:
                logger.info(f"💵 Inputting stake amount: {stake_str} KES (was '{current_val}') on panel #{panel_index + 1}...")
                await self._set_input_field_value(stake_input, stake_str, target_val=float(stake_int))

                # Exact numeric DOM stake verification (P0): rejects underfill, overfill, missing & unparseable readbacks.
                try:
                    final_val = await stake_input.input_value()
                except Exception as read_err:
                    logger.error(f"🚨 [DOM VERIFICATION ABORT] Failed to read stake input on panel #{panel_index + 1}: {read_err}")
                    self.log_error("execute_bet", "STAKE_READBACK_ERROR", str(read_err), panel_index, stake)
                    _rej_state = OrderState.SIMULATED_REJECTED if self.dry_run else OrderState.REJECTED
                    self.exec_adapter.mark_outcome(oid, _rej_state, f"STAKE_READBACK_ERROR: {read_err}")
                    self._last_exec_outcome = _rej_state.value
                    self._last_exec_reason = "STAKE_READBACK_ERROR"
                    return False
                _dom_ok, _dom_num, _dom_reason = verify_exact_dom_stake(final_val, stake_int)
                if not _dom_ok:
                    logger.error(
                        f"🚨 [STAKE VERIFICATION ABORT] DOM holds '{final_val}' != intended {stake_int} KES "
                        f"({_dom_reason}). Aborting bet placement."
                    )
                    self.log_error("execute_bet", "STAKE_CORRUPTION_ABORT", f"{_dom_reason} (dom={final_val!r})", panel_index, stake)
                    _rej_state = OrderState.SIMULATED_REJECTED if self.dry_run else OrderState.REJECTED
                    self.exec_adapter.mark_outcome(oid, _rej_state, f"{_dom_reason} (dom={final_val!r})")
                    self._last_exec_outcome = _rej_state.value
                    self._last_exec_reason = "STAKE_CORRUPTION_ABORT"
                    return False
                verified_dom_val = final_val
                logger.info(f"⚡ Verified EXACT stake input on panel #{panel_index + 1}: '{final_val.strip()}' == {stake_str} KES")
            else:
                verified_dom_val = current_val
                logger.info(f"💵 Stake on panel #{panel_index + 1} is already set to '{current_val.strip()}' (exact match {stake_str} KES). Skipping input.")
        else:
            self.log_error("execute_bet", "INPUT_MISSING", "Could not find stake input field", panel_index, stake)
            _rej_state = OrderState.SIMULATED_REJECTED if self.dry_run else OrderState.REJECTED
            self.exec_adapter.mark_outcome(oid, _rej_state, "INPUT_MISSING")
            self._last_exec_outcome = _rej_state.value
            self._last_exec_reason = "INPUT_MISSING"
            return False

        # 2. Click the "BET" button (single click ONLY — no fallback second click)
        state, btn = await self.get_button_state_and_el(panel_index)
        if state == "BET" and btn:
            stake_str = f"{stake:.2f}"
            if self.dry_run:
                # Final execution boundary guard: ExecutionAdapter enforces dry_run=True
                sub_ok, sub_why = self.exec_adapter.verify_and_begin_submit(oid, verified_dom_val, dry_run=True)
                if not sub_ok:
                    self._last_exec_outcome = "SIMULATED_REJECTED"
                    self._last_exec_reason = "DRY_RUN_VERIFY_FAILED"
                    self.log_error("execute_bet", "DRY_RUN_VERIFY_FAILED", sub_why, panel_index, stake)
                    return False
                logger.info(f"🛡️ [DRY RUN] Simulation mode: Would click 'BET' button on panel #{panel_index + 1} with {stake_str} KES (no DOM click).")
                self.exec_adapter.mark_outcome(oid, OrderState.SIMULATED_PLACED, "DRY_RUN_SIMULATED_ONLY")
                self._last_exec_outcome = "SIMULATED_PLACED"
                self._last_exec_reason = "DRY_RUN_SIMULATED_ONLY"
                sim_bal_str = f"{self.dry_run_balance:.2f} KES"
                alert_msg = (
                    f"🧪 *[DRY RUN / VIRTUAL] Bet Simulated* on Panel #{panel_index + 1}\n"
                    f"• Virtual Stake: *{stake:.2f} KES*\n"
                    f"• Martingale Step: *{self.engine.martingale_step + 1}/{self.engine.current_M}*\n"
                    f"• Virtual Balance: *{sim_bal_str}* (Isolated Virtual Bankroll)"
                )
                asyncio.create_task(self.send_telegram_alert(alert_msg))
                return True
            else:
                _live_ok, _live_reason = self.can_execute_live_order(panel_index=panel_index, stake=stake)
                if not _live_ok:
                    self.log_error("execute_bet", "LIVE_GATE_BLOCKED", _live_reason, panel_index, stake)
                    self.exec_adapter.mark_outcome(oid, OrderState.REJECTED, f"LIVE_GATE_BLOCKED: {_live_reason}")
                    self._last_exec_outcome = "REJECTED"
                    return False

                # Persist SUBMITTING with click_count=1 BEFORE physical click (fail-closed crash safety, F04/F09)
                sub_ok, sub_why = self.exec_adapter.verify_and_begin_submit(oid, verified_dom_val, dry_run=False)
                if not sub_ok:
                    self.log_error("execute_bet", "PRE_SUBMIT_VERIFY_FAILED", sub_why, panel_index, stake)
                    self._last_exec_outcome = "REJECTED"
                    return False

                logger.info(f"🚀 CLICKING 'BET' BUTTON on panel #{panel_index + 1} with {stake_str} KES! (order={oid})")
                try:
                    await btn.click(timeout=1500, force=True, no_wait_after=True)
                except Exception as click_err:
                    # P0 F04: Single click attempt ONLY — exception after submit enters durable UNKNOWN!
                    logger.error(
                        f"🚨 [NO FALLBACK CLICK] Direct click raised on {panel_id} order {oid}: {click_err}. "
                        f"Marking UNKNOWN for reconciliation (suppressing duplicate click)."
                    )
                    self.exec_adapter.mark_outcome(oid, OrderState.UNKNOWN, f"CLICK_EXCEPTION: {click_err}")
                    if panel_index == 0:
                        self._p1_unknown_order = True
                    else:
                        self._p2_unknown_order = True
                    self._last_exec_outcome = "UNKNOWN"
                    self.log_error("execute_bet", "CLICK_EXCEPTION_UNKNOWN", str(click_err), panel_index, stake)
                    self._emit_diag(
                        DiagnosticSeverity.LEVEL_3_CRITICAL,
                        "execution",
                        "CLICK_EXCEPTION_UNKNOWN",
                        f"Order {oid} UNKNOWN after click exception: {click_err}",
                        panel_id=panel_id,
                    )
                    return False

                # 1st Polling Phase: Wait up to 0.6s (4 x 0.15s) for state to change to CANCEL or CASHOUT
                success = False
                new_state = "BET"
                for _ in range(4):
                    await asyncio.sleep(0.15)
                    new_state, _ = await self.get_button_state_and_el(panel_index)
                    if new_state in ("CANCEL", "CASHOUT"):
                        success = True
                        break

                # Reconciliation-first rule (P0): NEVER blindly click BET a second time after an ambiguous click.
                if not success:
                    logger.warning(
                        f"⚠️ [NO BLIND RETRY] Button state did not transition to CANCEL/CASHOUT after click "
                        f"(got {new_state}). Marking order {oid} UNKNOWN for reconciliation — suppressing duplicate click."
                    )
                    self.exec_adapter.mark_outcome(oid, OrderState.UNKNOWN, f"AMBIGUOUS_POST_CLICK_STATE({new_state})")
                    if panel_index == 0:
                        self._p1_unknown_order = True
                    else:
                        self._p2_unknown_order = True
                    self._last_exec_outcome = "UNKNOWN"
                    self.log_error("execute_bet", "STATE_UNKNOWN_RECONCILE", f"Post-click state ambiguous: {new_state} (no blind retry)", panel_index, stake)
                    self._emit_diag(
                        DiagnosticSeverity.LEVEL_3_CRITICAL,
                        "execution",
                        "POST_CLICK_UNKNOWN",
                        f"Order {oid} ambiguous state={new_state}",
                        panel_id=panel_id,
                    )
                    alert_msg = f"⚠️ *Bet Placement UNKNOWN (No Blind Retry)* on Panel #{panel_index + 1} (got {new_state}) — reconcile before next entry!"
                    asyncio.create_task(self.send_telegram_alert(alert_msg))
                else:
                    self.exec_adapter.mark_outcome(oid, OrderState.ACCEPTED, f"DOM_STATE_{new_state}")
                    if panel_index == 0:
                        self._p1_unknown_order = False
                    else:
                        self._p2_unknown_order = False
                    self._last_exec_outcome = "ACCEPTED"
                    logger.info(f"✅ Bet placed successfully on panel #{panel_index + 1} for stake {stake:.2f} KES (order={oid}).")
                return success
        elif state == "CANCEL":
            self.exec_adapter.mark_outcome(oid, OrderState.ACCEPTED, "ALREADY_CANCEL_STATE")
            self._last_exec_outcome = "ACCEPTED"
            self._last_exec_reason = "ALREADY_CANCEL_STATE"
            logger.info(f"ℹ️ Bet already placed on panel #{panel_index + 1} (button is in CANCEL state).")
            return True
        else:
            _rej_state = OrderState.SIMULATED_REJECTED if self.dry_run else OrderState.REJECTED
            self.exec_adapter.mark_outcome(oid, _rej_state, f"INVALID_BUTTON_STATE({state})")
            self._last_exec_outcome = _rej_state.value
            self._last_exec_reason = "INVALID_BUTTON_STATE"
            self.log_error("execute_bet", "INVALID_BUTTON_STATE", f"Bet button is in invalid state to place bet: {state}", panel_index, stake)
            alert_msg = f"⚠️ *Bet Placement Blocked* on Panel #{panel_index + 1} (button is in invalid state: {state})!"
            asyncio.create_task(self.send_telegram_alert(alert_msg))
            return False

    async def cancel_pending_bet(self, panel_index: int = 0) -> bool:
        """
        Cancels any active or pending bet by clicking the CANCEL button if it's active.
        FIXED: No redundant ensure_fresh_panels; retry once on detachment.
        """
        if len(self.panels) <= panel_index:
            return False

        try:
            return await self._cancel_pending_bet_internal(panel_index)
        except Exception as e:
            err_str = str(e).lower()
            if "detached" in err_str or "context" in err_str or "target closed" in err_str:
                logger.warning(f"⚠️ Detached frame/element in cancel_pending_bet: {e}. Retrying with fresh panels...")
                await self.ensure_fresh_panels(force_verify=True)
                if len(self.panels) > panel_index:
                    try:
                        return await self._cancel_pending_bet_internal(panel_index)
                    except Exception as retry_err:
                        logger.error(f"❌ Retry cancel_pending_bet failed: {retry_err}")
            else:
                logger.error(f"Error in cancel_pending_bet: {e}")
        return False

    async def _cancel_pending_bet_internal(self, panel_index: int = 0) -> bool:
        state, btn = await self.get_button_state_and_el(panel_index)
        if state == "CANCEL" and btn:
            if self.dry_run:
                logger.info(f"🛡️ [DRY RUN] Simulation mode: Would click 'CANCEL' button on panel #{panel_index + 1}.")
                return True
            else:
                logger.info(f"🛑 CLICKING 'CANCEL' to abort bet on panel #{panel_index + 1}!")
                try:
                    await btn.click(timeout=1500, force=True, no_wait_after=True)
                except Exception as click_err:
                    logger.warning(f"⚠️ Direct click on CANCEL button failed: {click_err}. Trying standard click fallback...")
                    try:
                        await btn.click(timeout=2000, no_wait_after=True)
                    except Exception as fallback_err:
                        logger.error(f"❌ Fallback click on CANCEL button failed: {fallback_err}")
                await asyncio.sleep(0.5)
                new_state, _ = await self.get_button_state_and_el(panel_index)
                logger.info(f"🔄 Button state post-cancel: {new_state}")
                if new_state != "BET":
                    self.log_error("cancel_pending_bet", "CANCEL_FAILED", f"Expected button state BET but got {new_state}", panel_index)
                return new_state == "BET"
        return False

    async def handle_game_reloaded(self):
        """Re-locates panels and sets up auto-cashout configuration when browser reloads."""
        # Reset the cashout configuration flags on browser reload
        self.auto_cashout_configured = False
        self.auto_cashout_configured_sec = False

        # Always update account balance upon game load
        await self.update_balance()

        if not self.auto_bet_enabled:
            logger.info("ℹ️ Automated betting is disabled. Skipping panel layout refresh setup.")
            return
        logger.info("🔄 Scraper layout refreshed. Re-establishing betting panels and auto-cashout parameters...")
        success = await self.find_betting_panels()
        if success:
            # Set up auto cash out on the primary panel
            config_success = await self.setup_auto_cashout(0, target_multiplier=2.00)
            if config_success:
                self.auto_cashout_configured = True
            self.rounds_since_cashout_check = 0
            await self.monitor_ui_state()
        else:
            logger.warning("⚠️ Failed to locate panels during layout refresh. Will retry on next round end.")

    # =========================================================================
    # PROFIT RESERVE VAULT (real ring-fence, not cosmetic)
    # =========================================================================
    # Design:
    #   ledger balance  = cash on account / dry-run balance
    #   reserved_profits_banked = portion of ledger that must NOT be re-wagered
    #   wagerable = ledger - reserved  (used for all stake sizing)
    #   total equity = ledger (reserves are a subset, never ledger+reserves)
    # Panel-1 mandate: generate capital → vault + P2 budget.
    # Panel-2 mandate: compound using P2 budget / dual-panel share of wagerable.
    # =========================================================================

    def get_ledger_balance(self) -> float:
        if getattr(self, "dry_run", False):
            return float(getattr(self, "dry_run_balance", 0.0) or 0.0)
        return float(getattr(self, "current_balance", 0.0) or 0.0)

    def get_wagerable_balance(self) -> float:
        """Cash available for new risk after vault ring-fence."""
        bal = self.get_ledger_balance()
        res = float(getattr(self, "reserved_profits_banked", 0.0) or 0.0)
        if res > bal + 1e-9:
            # Invariant repair: vault cannot exceed ledger cash
            self.reserved_profits_banked = round(max(0.0, bal), 2)
            res = self.reserved_profits_banked
        return max(0.0, round(bal - res, 2))

    def get_total_equity(self) -> float:
        """True equity = ledger cash only (vault is subset of ledger)."""
        return round(self.get_ledger_balance(), 2)

    def bank_to_reserve(self, amount: float, source: str = "unspecified") -> float:
        """
        Ring-fence `amount` of already-realized ledger profit into the vault.
        Does not move exchange cash — reduces wagerable capital only.
        Returns actual amount banked (capped by headroom).
        """
        try:
            amt = max(0.0, round(float(amount or 0.0), 2))
        except Exception:
            amt = 0.0
        if amt <= 0:
            return 0.0
        bal = self.get_ledger_balance()
        res = float(getattr(self, "reserved_profits_banked", 0.0) or 0.0)
        headroom = max(0.0, round(bal - res, 2))
        amt = min(amt, headroom)
        if amt <= 0:
            return 0.0
        self.reserved_profits_banked = round(res + amt, 2)
        logger.info(
            f"🏦 [Vault Bank] +{amt:.2f} KES from {source} | "
            f"vault={self.reserved_profits_banked:.2f} | "
            f"wagerable={self.get_wagerable_balance():.2f} | ledger={bal:.2f}"
        )
        return amt

    def credit_p2_generation(self, amount: float, source: str = "panel1") -> float:
        """Credit Panel-2 generation budget from Panel-1 profits."""
        try:
            amt = max(0.0, round(float(amount or 0.0), 2))
        except Exception:
            amt = 0.0
        if amt <= 0:
            return 0.0
        self.p2_generation_budget = round(float(getattr(self, "p2_generation_budget", 0.0) or 0.0) + amt, 2)
        logger.info(
            f"🧬 [P1→P2 Generator] +{amt:.2f} KES from {source} | "
            f"p2_budget={self.p2_generation_budget:.2f}"
        )
        return amt

    def consume_p2_generation(self, amount: float) -> float:
        """Spend from P2 generation budget when placing secondary bets. Returns consumed."""
        try:
            need = max(0.0, round(float(amount or 0.0), 2))
        except Exception:
            need = 0.0
        have = float(getattr(self, "p2_generation_budget", 0.0) or 0.0)
        take = min(need, have)
        self.p2_generation_budget = round(max(0.0, have - take), 2)
        return take

    def on_panel1_profit(self, net_profit: float) -> dict:
        """
        Panel-1 capital-generator mandate:
          - vault_frac  (default 50%) of net win → reserved_profits_banked
          - p2_frac     (default 25%) of net win → p2_generation_budget
          - remainder stays in wagerable working capital
        """
        try:
            profit = max(0.0, float(net_profit or 0.0))
        except Exception:
            profit = 0.0
        if profit <= 0:
            return {"vault": 0.0, "p2": 0.0, "working": 0.0}
        vault_frac = float(getattr(self, "p1_to_vault_fraction", 0.50) or 0.50)
        p2_frac = float(getattr(self, "p1_to_p2_fraction", 0.25) or 0.25)
        vault_frac = min(1.0, max(0.0, vault_frac))
        p2_frac = min(1.0 - vault_frac, max(0.0, p2_frac))
        to_vault = round(profit * vault_frac, 2)
        to_p2 = round(profit * p2_frac, 2)
        banked = self.bank_to_reserve(to_vault, source="panel1_win")
        credited = self.credit_p2_generation(to_p2, source="panel1_win")
        working = round(profit - banked - credited, 2)
        return {"vault": banked, "p2": credited, "working": working}


    def _intel_tick(self, crash_val: float, round_no: int = 0, *, round_context: Optional[Any] = None) -> None:
        """Phase 1–2: update spell engine and fuse module evidence (additive, fresh-metadata enforced)."""
        evidences = []
        # A1 Spell — just updated for this exact round_no, so watermark is truthful
        if getattr(self, "spell_engine", None) is not None:
            try:
                self.spell_engine.update(float(crash_val), round_no=int(round_no))
                pkt = self.spell_engine.as_module_evidence()
                self._last_spell_advice = self.spell_engine.get_advice()
                if ModuleFusion is not None:
                    ev_sp = ModuleFusion.evidence_from_spell(pkt)
                    if ev_sp.round_no is None and round_no:
                        ev_sp.round_no = int(round_no)
                    evidences.append(ev_sp)
                else:
                    evidences.append(pkt)
                # Soft injector path: pass urgency into kwargs path without forcing
                if self._last_spell_advice and self.injector is not None:
                    urg = float(self._last_spell_advice.get("inject_urgency") or 0.0)
                    if urg > 0 and hasattr(self.injector, "path_support_enabled"):
                        # Shadow ALWAYS wins over apply_to_injector (Issue #3)
                        intel = self.config.get("intelligence") if isinstance(self.config.get("intelligence"), dict) else {}
                        spell_cfg = intel.get("spell") or {}
                        _spell_live = (
                            self.intelligence_policy.spell_live_enabled
                            if getattr(self, "intelligence_policy", None) is not None
                            else (not bool(spell_cfg.get("shadow_mode", True)))
                        )
                        if bool(spell_cfg.get("apply_to_injector", False)) and _spell_live:
                            if urg >= 0.5 and self._last_spell_advice.get("would_inject"):
                                # nudge early step temporarily (does not change budget)
                                try:
                                    self.injector._spell_urgency = urg  # type: ignore[attr-defined]
                                except Exception:
                                    pass
                        elif self._last_spell_advice.get("would_inject"):
                            logger.info(
                                f"🧠 [Spell:shadow] would_inject dry={self._last_spell_advice.get('reason')} "
                                f"urgency={urg:.2f}"
                            )
            except Exception as e:
                logger.debug(f"[Spell] update fail: {e}")

        # Optional system feeds → fusion evidence
        if ModuleFusion is not None:
            try:
                # Hazard
                haz = {}
                if hasattr(self, "hazard_engine") and self.hazard_engine:
                    try:
                        haz = getattr(self, "_last_hazard", None) or {}
                        if not haz and hasattr(self.hazard_engine, "last_result"):
                            haz = self.hazard_engine.last_result or {}
                    except Exception:
                        haz = {}
                if haz:
                    # Preserve producer's real watermark — do NOT stamp current round onto cached dict (R07)
                    ev_h = ModuleFusion.evidence_from_hazard(haz if isinstance(haz, dict) else {})
                    evidences.append(ev_h)
                # Trajectory
                traj = {}
                if hasattr(self, "trajectory_analyzer") and self.trajectory_analyzer:
                    try:
                        traj = getattr(self, "_last_trajectory", None) or {}
                    except Exception:
                        traj = {}
                if traj:
                    ev_t = ModuleFusion.evidence_from_trajectory(traj if isinstance(traj, dict) else {})
                    evidences.append(ev_t)
                # Overload
                ov = {}
                if hasattr(self, "overload_detector") and self.overload_detector:
                    try:
                        if hasattr(self.overload_detector, "get_status"):
                            ov = self.overload_detector.get_status() or {}
                        elif hasattr(self.overload_detector, "last"):
                            ov = self.overload_detector.last or {}
                    except Exception:
                        ov = {}
                if ov:
                    ev_o = ModuleFusion.evidence_from_overload(ov if isinstance(ov, dict) else {})
                    evidences.append(ev_o)
                # NRO soft — wired strictly to live RealTimeNeuralOptimizer.last_output (no legacy last_nro fallback)
                nro = {}
                try:
                    nro_obj = getattr(getattr(self, "engine", None), "neural_optimizer", None) or getattr(self, "nro", None)
                    if nro_obj is not None:
                        _out = getattr(nro_obj, "last_output", None) or {}
                        if isinstance(_out, dict) and _out.get("fresh") and not _out.get("quarantined"):
                            nro = dict(_out)
                except Exception:
                    nro = {}
                if nro and nro.get("p_ge_2x") is not None:
                    ev_n = ModuleFusion.evidence_from_nro(nro)
                    evidences.append(ev_n)
            except Exception as e:
                logger.debug(f"[Fusion] evidence collect: {e}")

        # Phase 4: Live/Expected + Markov soft features (no hard T override)
        if getattr(self, "gap_markov", None) is not None:
            try:
                self.gap_markov.update(float(crash_val), round_no=int(round_no or 0))
                self._last_gap_packet = self.gap_markov.live_expected_packet()
                if ModuleFusion is not None:
                    for _ev in self.gap_markov.as_evidences():
                        _ev.round_no = int(round_no) if round_no else None
                        evidences.append(_ev)
            except Exception as e:
                logger.debug(f"[GapMarkov] update fail: {e}")

        # Phase 5: extreme-mult inter-arrival (renewal) — soft fusion only
        if getattr(self, "tail_renewal", None) is not None:
            try:
                self._last_tail_packet = self.tail_renewal.update(
                    float(crash_val), round_no=int(round_no or 0)
                )
                if ModuleFusion is not None:
                    for _ev in self.tail_renewal.as_evidences():
                        _ev.round_no = int(round_no) if round_no else None
                        evidences.append(_ev)
            except Exception as e:
                logger.debug(f"[TailRenewal] update fail: {e}")

        if getattr(self, "module_fusion", None) is not None and evidences:
            try:
                if IntelligencePolicy is not None:
                    self.intelligence_policy = IntelligencePolicy.from_config(self.config)
                _cur_seq_pre = int(getattr(self, "_event_sequence", 0) or 0)
                _next_seq_pre = _cur_seq_pre + 1
                _pre_event_id = f"seq-{_next_seq_pre}|tgt-{int(round_no) + 1}" if round_no else None
                _req_crit = (
                    bool(getattr(self.intelligence_policy, "require_critical_evidence", True))
                    if getattr(self, "intelligence_policy", None) is not None
                    else True
                )
                result = self.module_fusion.fuse(
                    evidences,
                    round_no=int(round_no) if round_no else None,
                    event_id=_pre_event_id,
                    policy=getattr(self, "intelligence_policy", None),
                    require_critical=_req_crit,
                    require_fresh_metadata=True,
                )
                self._last_fusion = result.to_dict()
                self._last_fusion_decision = (
                    decision_fusion_packet(
                        self._last_fusion,
                        self.intelligence_policy,
                        expected_round=int(round_no) if round_no else None,
                        target_round=(int(round_no) + 1) if round_no else None,
                    )
                    if (decision_fusion_packet is not None and getattr(self, "intelligence_policy", None) is not None)
                    else None
                )
                self._intel_reasons = list(result.reasons or [])

                # Freeze immutable pre-round prediction packet keyed by canonical (panel, event_id).
                # Uses monotonic internal sequence so reused provider round numbers never collide!
                if freeze_prediction is not None and getattr(self, "prediction_ledger", None) is not None and round_no:
                    try:
                        _nro_obj = getattr(getattr(self, "engine", None), "neural_optimizer", None)
                        _schema_hash = str(getattr(_nro_obj, "schema_hash", "unknown") or "unknown")
                        _model_ver = str(getattr(_nro_obj, "schema_version", "unknown") or "unknown")
                        _target_round = int(round_no) + 1
                        _cur_seq = int(getattr(self, "_event_sequence", 0) or 0)
                        _next_seq = _cur_seq + 1
                        _next_event_id = f"seq-{_next_seq}|tgt-{_target_round}"
                        _rctx = (
                            RoundContext(
                                event_id=_next_event_id,
                                sequence=_next_seq,
                                provider_round_id=str(_target_round),
                                observed_through_sequence=_cur_seq,
                            )
                            if RoundContext is not None
                            else None
                        )
                        _rec = freeze_prediction(
                            target_round=_target_round,
                            observed_through_round=int(round_no),
                            fusion=self._last_fusion,
                            panel=1,
                            feature_schema_hash=_schema_hash,
                            model_version=_model_ver,
                            fusion_version="module_fusion_v2",
                            target_event="crash>=2.0x",
                            fusion_active=bool(
                                getattr(self, "intelligence_policy", None)
                                and self.intelligence_policy.fusion_live_enabled
                            ),
                            round_context=_rctx,
                            probability_semantics=str(
                                self._last_fusion.get("probability_semantics", "uncalibrated_sigmoid_heuristic")
                            ),
                            action_taken=str(getattr(self, "last_signal", "WAIT") or "WAIT"),
                        )
                        self.prediction_ledger.freeze_once(_rec)
                        self._next_target_event_id = _next_event_id
                        self._next_target_sequence = _next_seq
                        self._last_trace_id = _rec.trace_id
                        if not self._save_prediction_ledger():
                            # Fail closed on persistence failure — clear target pointer so nothing settles against unpersisted freeze
                            self._next_target_event_id = ""
                            self._next_target_sequence = 0
                            self._last_trace_id = ""
                    except Exception as _fr_err:
                        self._next_target_event_id = ""
                        self._next_target_sequence = 0
                        self._last_trace_id = ""
                        self._record_ledger_fault("freeze", f"round={round_no}: {_fr_err}")

                # Soft renewal arm eval each fused round (no-op unless due+structure)
                try:
                    self.hunter_on_renewal(int(round_no or 0), float(crash_val))
                except Exception as _tr2:
                    logger.debug(f"tail renewal tick: {_tr2}")
                # Soft T floor hint — strictly blocked while spell shadow_mode is True (Issue #3)
                intel = self.config.get("intelligence") if isinstance(self.config.get("intelligence"), dict) else {}
                spell_cfg = intel.get("spell") or {}
                _spell_live = (
                    self.intelligence_policy.spell_live_enabled
                    if getattr(self, "intelligence_policy", None) is not None
                    else (not bool(spell_cfg.get("shadow_mode", True)))
                )
                if (
                    self._last_spell_advice
                    and self._last_spell_advice.get("would_lower_t")
                    and bool(spell_cfg.get("apply_t_floor_hint", False))
                    and _spell_live
                ):
                    floor = self._last_spell_advice.get("suggested_t_floor")
                    if floor is not None and hasattr(self, "engine"):
                        try:
                            min_t = int(getattr(self.engine, "min_T", 2) or 2)
                            cur = int(getattr(self.engine, "current_T", 5) or 5)
                            sug = max(min_t, int(floor))
                            if sug < cur:
                                if TMProposal is not None and getattr(self, "authoritative_tm_policy", None) is not None:
                                    _tm_dec = self._apply_authoritative_tm(
                                        [TMProposal(source="SPELL_HINT", proposed_T=sug, reason="spell_t_floor_hint")],
                                        reason="spell_t_floor_hint",
                                    )
                                    if _tm_dec is not None and _tm_dec.final_T != cur:
                                        logger.info(f"🧠 [Spell] AuthTM T floor hint applied T→{_tm_dec.final_T}")
                                else:
                                    logger.error(
                                        f"🛑 [Spell] AuthTM unavailable — refusing direct T mutation ({cur}->{sug}); retaining T={cur}"
                                    )
                        except Exception as _sp_tm_err:
                            logger.error(f"🛑 [Spell] T floor hint policy error: {_sp_tm_err}")
            except Exception as e:
                logger.error(f"🛑 [Fusion] fuse fail: {e}")

    def _intel_score_prediction(
        self,
        *,
        crash_val: float,
        round_no: int = 0,
        event_id: Optional[str] = None,
        sequence: Optional[int] = None,
        panel: int = 1,
    ) -> Optional[dict]:
        """
        Decoupled all-round prediction scoring (R09):
        Evaluates EVERY eligible frozen prediction (including HOLD/no-bet rounds)
        against crash>=2.0x independently of wager settlement.
        """
        cal = getattr(self, "online_calibrator", None)
        ledger = getattr(self, "prediction_ledger", None)
        if cal is None or ledger is None:
            return None
        outcome = {"crash_val": float(crash_val), "hit_2x": bool(crash_val >= 2.0), "round_no": int(round_no)}
        pred = ledger.consume_for_scoring(
            int(round_no),
            event_id=event_id,
            sequence=sequence,
            panel=int(panel),
            outcome=outcome,
            require_p_hat=True,
            pop_pending=False,
        )
        if pred is None:
            return None
        _eff_eid = event_id or pred.event_id
        already_settled = (int(panel), str(_eff_eid)) in getattr(ledger, "settled_keys", set())
        if not self._save_prediction_ledger():
            return None
        if already_settled:
            # _intel_observe_settlement already scored this event — avoid double-scoring
            return {"skipped": True, "reason": "already_scored_by_settlement", "event_id": _eff_eid}
        contribs = pred.contributions_as_dicts()
        weights = dict(pred.weights) or (
            getattr(self.module_fusion, "weights", None) if getattr(self, "module_fusion", None) else None
        )
        out = cal.observe_settlement(
            won=bool(crash_val >= 2.0),
            p_hat=float(pred.p_hat),
            contributions=contribs,
            fusion_weights=weights,
            panel=int(panel),
            round_no=int(pred.sequence if pred.sequence > 0 else round_no),
            stake=0.0,
        )
        _ol_live = (
            self.intelligence_policy.online_learning_live_enabled
            if getattr(self, "intelligence_policy", None) is not None
            else False
        )
        if out.get("promoted") and _ol_live and getattr(self, "module_fusion", None) is not None:
            try:
                self.module_fusion._load_weights_file()
            except Exception as _lw_err:
                logger.error(f"🛑 [ModuleFusion] reload after promotion failed: {_lw_err}")
        return out

    def _intel_observe_settlement(
        self,
        *,
        won: bool,
        panel: int = 1,
        round_no: int = 0,
        stake: float = 0.0,
        event_id: Optional[str] = None,
        sequence: Optional[int] = None,
        crash_val: Optional[float] = None,
    ) -> None:
        """
        Phase 3 wager-settlement pairing keyed on canonical (panel, event_id).
        Does NOT double-score OnlineCalibrator if _intel_score_prediction already evaluated this event.
        """
        cal = getattr(self, "online_calibrator", None)
        if cal is None:
            return
        ledger = getattr(self, "prediction_ledger", None)
        if ledger is None:
            self._record_ledger_fault("settle", "PredictionLedger unavailable — skipping calibration update")
            return
        _eff_eid = event_id or getattr(self, "_active_target_event_id", None)
        _outcome = {
            "won": bool(won),
            "round_no": int(round_no),
            "stake": float(stake),
            "crash_val": (float(crash_val) if crash_val is not None else None),
        }
        already_scored = (
            _eff_eid is not None and (int(panel), str(_eff_eid)) in getattr(ledger, "scored_keys", set())
        )
        pred = ledger.consume_for_settlement(
            int(round_no),
            panel=int(panel),
            event_id=_eff_eid,
            sequence=sequence,
            outcome=_outcome,
            require_p_hat=True,
        )
        if pred is None:
            logger.warning(
                f"🧠 [OnlineCalibrator] Skipped settlement round={round_no} event={_eff_eid} panel={panel}: "
                f"no matching frozen pre-round prediction (never falling back to latest fusion)"
            )
            self._save_prediction_ledger()
            return
        if not self._save_prediction_ledger():
            return
        if already_scored:
            return
        p_hat = float(pred.p_hat)
        contribs = pred.contributions_as_dicts()
        weights = dict(pred.weights) or (
            getattr(self.module_fusion, "weights", None) if getattr(self, "module_fusion", None) else None
        )
        out = cal.observe_settlement(
            won=bool(won),
            p_hat=p_hat,
            contributions=contribs,
            fusion_weights=weights,
            panel=int(panel),
            round_no=int(pred.sequence if pred.sequence > 0 else round_no),
            stake=float(stake),
        )
        _ol_live = (
            self.intelligence_policy.online_learning_live_enabled
            if getattr(self, "intelligence_policy", None) is not None
            else False
        )
        if out.get("promoted") and _ol_live:
            logger.info(
                f"🧠 [OnlineCalibrator] weights promoted acc={out.get('accuracy_estimate')} "
                f"brier={out.get('last_brier')} updates={out.get('weight_updates')}"
            )
            # Reload fusion weights only when online learning is explicitly promoted live
            try:
                if getattr(self, "module_fusion", None) is not None:
                    self.module_fusion._load_weights_file()
                    self.module_fusion._normalize_weights()
            except Exception:
                pass

    def get_intelligence_snapshot(self) -> dict:
        """Dashboard / Telegram helper — never blocks betting."""
        snap = {
            "spell": None,
            "fusion": getattr(self, "_last_fusion", None),
            "reasons": list(getattr(self, "_intel_reasons", []) or []),
            "calibrator": None,
            "precision": {
                "size_mult_locked": getattr(self, "_seq_size_mult", None),
                "post_deep_cold_left": int(getattr(self, "_post_deep_cold_left", 0) or 0),
                "t_soft_delay": int(getattr(self, "_t_soft_delay", 0) or 0),
                "p2_denied_reason": getattr(self, "_p2_deny_reason", None),
            },
        }
        try:
            if getattr(self, "spell_engine", None) is not None:
                snap["spell"] = self.spell_engine.to_dict()
        except Exception:
            pass
        try:
            if getattr(self, "online_calibrator", None) is not None:
                snap["calibrator"] = self.online_calibrator.to_dict()
        except Exception:
            pass
        return snap

    def _precision_cfg(self) -> dict:
        cfg = self.config if isinstance(self.config, dict) else {}
        intel = cfg.get("intelligence") if isinstance(cfg.get("intelligence"), dict) else {}
        prec = cfg.get("precision") if isinstance(cfg.get("precision"), dict) else {}
        # merge precision under intelligence.precision or top-level precision
        nested = intel.get("precision") if isinstance(intel.get("precision"), dict) else {}
        out = {**nested, **prec}
        return out

    def _compute_soft_knobs(self) -> dict:
        """
        Phase C: map fusion/NRO → three soft knobs only.
        Never aborts active sequences; size mult capped ≤ 1.0 in phase-1.
        """
        prec = self._precision_cfg()
        knobs = {
            "t_soft_delay": 0,
            "size_mult": 1.0,
            "p2_allow": True,
            "reasons": [],
        }
        if not bool(prec.get("knobs_enabled", True)):
            return knobs

        _pol = getattr(self, "intelligence_policy", None)
        if decision_fusion_packet is not None and _pol is not None:
            _exp_r = getattr(self, "current_round_no", None)
            fusion = decision_fusion_packet(
                getattr(self, "_last_fusion", None),
                _pol,
                expected_round=(int(_exp_r) if _exp_r else None),
            )
        else:
            raw_f = getattr(self, "_last_fusion", None) or {}
            fusion = raw_f if (isinstance(raw_f, dict) and raw_f.get("enabled") is True and not raw_f.get("shadow_mode", False)) else {}
        p_hat = float(fusion.get("p_hat", 0.5) if fusion.get("p_hat") is not None else 0.5)
        score = float(fusion.get("action_score", 0.0) or 0.0)
        veto = bool(fusion.get("veto", False))

        # Enforce dampen-only lock unless precision_intelligence.allow_upsize is explicitly True
        cfg_root = self.config if isinstance(self.config, dict) else {}
        pi_cfg = cfg_root.get("precision_intelligence") if isinstance(cfg_root.get("precision_intelligence"), dict) else {}
        conf_cfg = cfg_root.get("confidence") if isinstance(cfg_root.get("confidence"), dict) else {}
        allow_upsize = bool(pi_cfg.get("allow_upsize", conf_cfg.get("allow_upsize", False)))
        policy_max_m = float(pi_cfg.get("max_multiplier", conf_cfg.get("max_multiplier", 1.0)) or 1.0)
        hard_size_cap = min(1.08, max(1.0, policy_max_m)) if allow_upsize else 1.0

        # size mult ∈ [size_lo, hard_size_cap] — strictly <= 1.0 under dampen-only lock
        size_lo = float(prec.get("size_mult_min", 0.85) or 0.85)
        raw_size_hi = float(prec.get("size_mult_max", 1.00) or 1.00)
        size_hi = min(hard_size_cap, max(size_lo, raw_size_hi))
        if not allow_upsize:
            size_hi = min(1.0, size_hi)
        if score <= -0.35 or p_hat < 0.42:
            knobs["size_mult"] = max(size_lo, min(size_hi, 0.85))
            knobs["reasons"].append(f"size↓ p_hat={p_hat:.2f}")
        elif score >= 0.25 and p_hat >= 0.55:
            knobs["size_mult"] = min(size_hi, 1.0)
            knobs["reasons"].append(f"size=1.0 p_hat={p_hat:.2f}")
        else:
            knobs["size_mult"] = min(size_hi, 1.0)
        # Phase 4: Markov soft size hint (never skips M cover)
        try:
            if getattr(self, "gap_markov", None) is not None:
                hint = float(self.gap_markov.size_mult_hint())
                if hint < knobs["size_mult"]:
                    knobs["size_mult"] = max(size_lo, hint)
                    knobs["reasons"].append(f"markov_size={hint:.2f}")
        except Exception:
            pass

        # Multi-whale soft confirm — strictly capped at 1.0 under dampen-only lock
        try:
            if bool(prec.get("whale_soft_enabled", True)):
                wc = int(getattr(self, "_whale_count", 0) or getattr(self, "last_whale_count", 0) or 0)
                wmin = int(prec.get("whale_min_count", 2) or 2)
                if wc >= wmin:
                    raw_wmult = float(prec.get("whale_size_mult", 1.04) or 1.04)
                    wmult = max(1.0, min(hard_size_cap, raw_wmult)) if allow_upsize else 1.0
                    knobs["size_mult"] = min(hard_size_cap, max(knobs["size_mult"], wmult))
                    knobs["reasons"].append(f"whale×{wc} size={knobs['size_mult']:.2f}")
        except Exception:
            pass

        if not allow_upsize:
            knobs["size_mult"] = min(1.0, float(knobs["size_mult"]))

        # T soft delay +0/+1 only when not in active sequence (caller enforces)
        if (score <= -0.40 or p_hat < 0.40) and bool(prec.get("t_soft_delay_enabled", True)):
            knobs["t_soft_delay"] = 1
            knobs["reasons"].append("Tsoft=+1")

        # P2 allow/deny
        # Log-audit: mean live p_hat~0.45; hard deny only below soft floor
        p2_min = float(prec.get("p2_min_p_hat", 0.42) or 0.42)
        p2_hard = float(prec.get("p2_hard_min_p_hat", max(0.35, p2_min - 0.06)) or max(0.35, p2_min - 0.06))
        if veto or p_hat < p2_hard:
            knobs["p2_allow"] = False
            knobs["reasons"].append(f"P2deny p_hat={p_hat:.2f}<{p2_hard:.2f}")
        elif p_hat < p2_min:
            # Soft zone: allow place but shrink size (don't zero out P2)
            knobs["size_mult"] = min(float(knobs.get("size_mult", 1.0) or 1.0), 0.90)
            knobs["reasons"].append(f"P2soft p_hat={p_hat:.2f}<{p2_min:.2f}")
        if int(getattr(self, "_post_deep_cold_left", 0) or 0) > 0:
            knobs["p2_allow"] = False
            knobs["reasons"].append("P2deny post_deep_cold")

        # Mid-ladder P1 exclusion for P2 (step >= 2)
        try:
            if bool(getattr(self.engine, "active_bet_sequence", False)):
                step = int(getattr(self.engine, "martingale_step", 0) or 0)
                if step >= int(prec.get("p2_block_primary_step", 2) or 2):
                    knobs["p2_allow"] = False
                    knobs["reasons"].append(f"P2deny p1_step={step}")
        except Exception:
            pass

        self._t_soft_delay = int(knobs["t_soft_delay"])
        self._p2_deny_reason = None if knobs["p2_allow"] else ",".join(
            r for r in knobs["reasons"] if "P2" in r
        )
        return knobs


    def _scale_unit_if_solvency(self, proposed_start: float, balance: float, T: int = None, M: int = None) -> float:
        """
        P1 data-driven: unstick unit when equity funds full cover-15 ladder.
        Steps unit up on a small grid when balance >= kappa * unit * (2^M - 1).
        Never shrinks M; CRA still clamps. Additive — returns proposed_start if unsafe.
        """
        try:
            import math
            prec = self._precision_cfg() if hasattr(self, "_precision_cfg") else {}
            if not bool(prec.get("unit_scale_enabled", True)):
                return float(proposed_start)
            bal = float(balance or 0.0)
            unit = max(float(getattr(self, "min_stake", 1.0) or 1.0), float(proposed_start or 1.0))
            if T is None:
                T = int(getattr(self.engine, "current_T", 5) or 5)
            if M is None:
                M = int(getattr(self.engine, "current_M", 11) or 11)
            hist = int(getattr(self.engine, "hist_max_cold_streak", 15) or 15)
            # Enforce cover-safe M
            need_M = max(6, hist - int(T) + 1)
            M = max(int(M), need_M)
            kappa = float(prec.get("unit_scale_kappa", 1.05) or 1.05)
            ladder_cost = unit * ((2 ** max(1, M)) - 1) * kappa
            spend = bal * float(prec.get("unit_scale_balance_frac", 0.85) or 0.85)
            if ladder_cost > spend:
                return float(max(1.0, math.floor(unit))) if unit >= 1 else float(unit)
            # Grid step-up while still covering
            grid = prec.get("unit_scale_grid") or [1, 2, 3, 5, 8, 11, 13, 17, 20, 24, 30, 40, 50]
            try:
                grid = sorted(set(float(x) for x in grid if float(x) >= 1.0))
            except Exception:
                grid = [1, 2, 3, 5, 8, 11, 17, 20, 24]
            floor_u = float(prec.get("unit_scale_floor", unit) or unit)
            cap = float(getattr(self, "max_start_stake_cap", 50.0) or 50.0)
            best = unit
            for g in grid:
                if g < floor_u - 1e-9:
                    continue
                if g > cap + 1e-9:
                    break
                cost = g * ((2 ** max(1, M)) - 1) * kappa
                if cost <= spend + 1e-9:
                    best = g
            return float(max(1.0, math.floor(best))) if best >= 1 else float(best)
        except Exception:
            return float(proposed_start)

    def _t2_unit_recovery(self, proposed_start: float, balance: float) -> float:
        """
        Phase B: when T<=2 and full cover holds, raise unit off toy 2 KES.
        Never exceeds max_start / ladder solvency.
        """
        prec = self._precision_cfg()
        if not bool(prec.get("t2_unit_recovery", True)):
            return float(proposed_start)
        try:
            T = int(getattr(self.engine, "current_T", 5) or 5)
            M = int(getattr(self.engine, "current_M", 10) or 10)
            hist = int(getattr(self.engine, "hist_max_cold", 15) or 15)
        except Exception:
            return float(proposed_start)
        if T > int(prec.get("t2_max_T", 2) or 2):
            return float(proposed_start)
        if T + M < hist:
            return float(proposed_start)

        unit = max(float(getattr(self, "min_stake", 1.0) or 1.0), float(proposed_start or 1.0))
        # Target floor for low-T frequency with capital
        floor_u = float(prec.get("t2_unit_floor", 5.0) or 5.0)
        frac = float(prec.get("t2_unit_fraction", 1.0) or 1.0)
        # dual-panel unit when available
        try:
            if hasattr(self.engine, "compute_dual_panel_parameters"):
                p1_s, *_ = self.engine.compute_dual_panel_parameters(float(balance))
                if p1_s and p1_s > 0:
                    unit = max(unit, float(p1_s) * frac)
        except Exception:
            pass
        unit = max(unit, floor_u)
        cap = float(getattr(self, "max_start_stake_cap", 50.0) or 50.0)
        unit = min(unit, cap)

        # solvency: unit * (2^M - 1) * kappa <= balance * spend_frac
        kappa = float(prec.get("t2_cover_kappa", 1.05) or 1.05)
        ladder = unit * ((2 ** max(1, M)) - 1) * kappa
        spend = float(balance) * float(prec.get("t2_max_balance_frac", 0.85) or 0.85)
        if ladder > spend and unit > 1.0:
            # scale down to fit
            max_u = spend / max(1.0, ((2 ** max(1, M)) - 1) * kappa)
            unit = max(float(getattr(self, "min_stake", 1.0) or 1.0), min(unit, max_u))
        return float(max(1.0, math.floor(unit))) if unit >= 1.0 else float(unit)

    def _finalize_place_stake(self, stake: float, floor: float = 1.0) -> float:
        """Canonical P0 integerization at end of chain using Decimal ROUND_DOWN (place == settle basis)."""
        min_req = max(1, int(floor) if floor is not None and floor >= 1 else 1)
        if bool((self.config or {}).get("bot", {}).get("integer_stakes_only", True)):
            approval = finalise_stake_int(stake, (), minimum_kes=min_req)
            return float(approval.approved_int)
        try:
            s = float(stake)
        except Exception:
            return 0.0
        if not math.isfinite(s) or s < float(floor):
            return 0.0
        return s

    def _note_post_deep_cold(self, depth_experienced: int, ended_streak: int) -> None:
        """Record last cold depth for injector residual bias (audit)."""
        try:
            d = max(int(depth_experienced or 0), int(ended_streak or 0))
            self._last_cold_depth = d
            if getattr(self, "engine", None) is not None:
                self.engine._last_cold_depth = d
                self.engine.last_ended_streak_len = d
        except Exception:
            pass
        """Phase C: after deep cold ≥7, block P2 and boost injector urgency for N rounds."""
        prec = self._precision_cfg()
        thr = int(prec.get("post_deep_cold_depth", 7) or 7)
        n = int(prec.get("post_deep_cold_rounds", 4) or 4)
        depth = max(int(depth_experienced or 0), int(ended_streak or 0))
        if depth >= thr:
            self._post_deep_cold_left = n
            # injector urgency nudge
            if getattr(self, "injector", None) is not None:
                try:
                    self.injector._spell_urgency = max(
                        float(getattr(self.injector, "_spell_urgency", 0) or 0),
                        float(prec.get("post_deep_inject_urgency", 0.7) or 0.7),
                    )
                except Exception:
                    pass
            logger.info(
                f"🧠 [PostDeepCold] depth={depth} ≥ {thr} → P2 block {n}r, injector urgency↑"
            )

    def _tick_post_deep_cold(self) -> None:
        left = int(getattr(self, "_post_deep_cold_left", 0) or 0)
        if left > 0:
            self._post_deep_cold_left = left - 1

    def _append_decision_ledger(self, row: dict) -> None:
        """Phase E: append-only decision CSV for OOS / KPI splits."""
        try:
            path = str(resolve_path(self._precision_cfg().get("ledger_path") or "analysis_report/decision_ledger.csv"))
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            import csv
            fieldnames = [
                "ts", "round", "panel", "T", "M", "step", "stake_advice", "size_mult",
                "stake_place", "dampen_tier", "regime", "mae", "p_hat", "spell_sigma",
                "p2_allowed", "injected", "outcome", "depth_at_break", "session_pnl",
                "near3_cluster", "p2_skip_reason", "break_len", "break_mult",
                "hunter_state", "injector_block",
            ]
            exists = os.path.isfile(path)
            with open(path, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
                if not exists:
                    w.writeheader()
                w.writerow(row)
        except Exception as e:
            logger.debug(f"decision ledger note: {e}")

    def format_intel_heartbeat(self) -> str:
        """Phase A/4: compact intel line for Telegram / signal (incl. gap L/E)."""
        try:
            fusion = getattr(self, "_last_fusion", None) or {}
            spell = {}
            if getattr(self, "spell_engine", None) is not None:
                st = self.spell_engine.get_stats()
                adv = self.spell_engine.get_advice()
                spell = {
                    "sigma": getattr(st, "deviation_sigma", 0),
                    "would_inject": adv.get("would_inject"),
                }
            p_hat = float(fusion.get("p_hat", 0.5) or 0.5)
            reasons = list(fusion.get("reasons") or getattr(self, "_intel_reasons", []) or [])[:2]
            kn = self._compute_soft_knobs()
            gap_bit = ""
            try:
                pkt = getattr(self, "_last_gap_packet", None) or {}
                cold = pkt.get("cold") if isinstance(pkt.get("cold"), dict) else {}
                max_r, tag = 0.0, ""
                for k, meta in (cold or {}).items():
                    r = float((meta or {}).get("live_expected_ratio", 0) or 0)
                    if r > max_r:
                        max_r, tag = r, f"C{k}"
                if max_r > 0:
                    gap_bit = f" L/E={max_r:.2f}x({tag})"
            except Exception:
                gap_bit = ""
            return (
                f"Intel σ={float(spell.get('sigma') or 0):.2f} "
                f"p_hat={p_hat:.2f} inj?={1 if spell.get('would_inject') else 0} "
                f"Tsoft=+{kn.get('t_soft_delay', 0)} size={float(kn.get('size_mult', 1)):.2f} "
                f"P2={'allow' if kn.get('p2_allow') else 'deny'}{gap_bit} | "
                + " | ".join(str(r)[:40] for r in reasons)
            )
        except Exception:
            return "Intel (warming up)"


    # =========================================================================
    # P2-HUNTER v2 — scored dual-tier (A: 5–10x precision, B: 20/50x tail)
    # Geometric / heavy-tail aware. Soft clock (hour 14–19, minute 40–48).
    # Depth band 6–9 (peak 7–8). Isolated purse. Additive; never steals P1.
    # =========================================================================
    def _hunter_cfg(self) -> dict:
        cfg = self.config if isinstance(getattr(self, "config", None), dict) else {}
        ctrl = cfg.get("control") if isinstance(cfg.get("control"), dict) else {}
        h = ctrl.get("p2_hunter") if isinstance(ctrl.get("p2_hunter"), dict) else {}
        if not h:
            h = cfg.get("p2_hunter") if isinstance(cfg.get("p2_hunter"), dict) else {}
        return h or {}

    def _hunter_init_from_config(self) -> None:
        h = {}
        try:
            h = self._hunter_cfg()
        except Exception:
            h = {}
        self.hunter_enabled = bool(h.get("enabled", True))
        self.hunter_shadow = bool(h.get("shadow_mode", True))
        # States: IDLE|ARMED|BET_PENDING|COMPOUND_1|COMPOUND_2|COMPOUND_3|COOLDOWN
        self.hunter_state = "IDLE"
        self.hunter_budget_remaining = 0.0
        self.hunter_budget_initial = 0.0
        self.hunter_budget_b_remaining = 0.0
        self.hunter_budget_b_initial = 0.0
        self.hunter_unit = float(h.get("unit", 10.0) or 10.0)
        self.hunter_unit_b = float(h.get("hunter_b_unit", max(1.0, float(h.get("unit", 10.0) or 10.0) * 0.5)) or 5.0)
        self.hunter_current_stake = 0.0
        self.hunter_target = float(h.get("target_min", 5.0) or 5.0)
        self.hunter_tier = "A"  # A = 5–10x precision, B = 20/50x ambitious
        self.hunter_step = 0
        self.hunter_cooldown = 0
        self.hunter_last_entry_round = 0
        self.hunter_probes = 0
        self.hunter_wins = 0
        self.hunter_chain_wins = 0
        self.hunter_session_pnl = 0.0
        self.hunter_pending_round = 0
        self.hunter_arm_reason = ""
        self.hunter_last_score = 0.0
        self.hunter_last_score_parts = {}
        self.hunter_fires_session = 0
        self.hunter_b_fires_session = 0
        self.hunter_b_enabled = bool(h.get("hunter_b_enabled", True))
        self.hunter_b_shadow = bool(h.get("hunter_b_shadow_mode", True))
        # Context from stream
        self._last_break_len = 0
        self._last_break_mult = 0.0
        self._hunter_depth_now = 0
        self._near3_cluster = 0
        self._near3_cluster_T = 0
        self._near3_last_round = 0
        self._near3_armed_round = 0
        self._last_p2_skip_reason = ""
        self._last_injector_block_reason = ""
        self._hc_last_label = ""
        self._hc_last_transition = ""
        self._hc_transition_hist = {"H_H": 0, "H_L": 0, "L_H": 0, "L_L": 0}
        self._hc_label_seq = []
        self._hc_ge50_flags = []
        self._hc_ge50_ma = 0.0
        self._hc_last_h_round = 0
        self._hc_last_h_gap = None
        self._hc_h_gaps = []
        self._hc_last_mult = 0.0
        self._hc_last_round = 0
        self._last_hunter_shadow_line = ""
        # Adaptive Density Peak Tracker (ADPT) — soft calendar prior, not a hard gate
        self._density_round_i = 0
        self._density_last_hit = {10.0: -10**9, 20.0: -10**9, 50.0: -10**9}
        self._density_min_hist = {10.0: [0]*60, 20.0: [0]*60, 50.0: [0]*60}
        self._density_hour_hist = {10.0: [0]*24, 20.0: [0]*24, 50.0: [0]*24}
        self._density_gaps = {10.0: [], 20.0: [], 50.0: []}
        self._density_last_score = 0.0
        self._density_last_detail = "density_init"
        self._hunter_last_threshold_pkt = {}

    def _shtc(self):
        try:
            return _BM_SHTC
        except Exception:
            return None

    def _shtc_open(self, source: str, target: float, round_no: int, streak: int = 0, p_hat: float = 0.5, meta=None) -> None:
        s = self._shtc()
        if s is None:
            return
        try:
            s.open_episode(source, float(target), int(round_no or 0), streak=int(streak or 0),
                           p_hat=float(p_hat or 0.5), meta=meta or {})
        except Exception:
            pass

    def _shtc_observe(self, crash_val: float, round_no: int) -> None:
        s = self._shtc()
        if s is None:
            return
        try:
            s.observe_crash(float(crash_val or 0.0), int(round_no or 0))
        except Exception:
            pass

    def _shtc_advice(self, source: str, target: float, round_no: int = 0, geo_overdue: bool = False) -> dict:
        s = self._shtc()
        if s is None:
            return {"action": "NOMINAL", "shadow": True, "score_bias": 0.0, "reasons": ["no_shtc"]}
        try:
            return s.advice(source, float(target), round_no=int(round_no or 0), geo_overdue=bool(geo_overdue))
        except Exception:
            return {"action": "NOMINAL", "shadow": True, "score_bias": 0.0, "reasons": ["shtc_err"]}

    def _near3_cfg(self) -> dict:
        try:
            cfg = getattr(self, "config", {}) or {}
            ctrl = cfg.get("control") if isinstance(cfg.get("control"), dict) else {}
            n = ctrl.get("p2_near3_cluster") if isinstance(ctrl.get("p2_near3_cluster"), dict) else {}
            return n if isinstance(n, dict) else {}
        except Exception:
            return {}

    def _note_near_threshold(self, streak: int, T: int, round_no: int = 0) -> None:
        """Track consecutive NEAR (streak == T-1) for soft P2 context."""
        ncfg = self._near3_cfg()
        if not bool(ncfg.get("enabled", True)):
            return
        try:
            s, t = int(streak), int(T)
        except Exception:
            return
        if t <= 1:
            return
        if s == t - 1:
            if int(getattr(self, "_near3_cluster_T", 0) or 0) == t:
                self._near3_cluster = int(getattr(self, "_near3_cluster", 0) or 0) + 1
            else:
                self._near3_cluster = 1
                self._near3_cluster_T = t
            self._near3_last_round = int(round_no or 0)
        elif s == 0 or s >= t:
            self._near3_cluster = 0

    def _hunter_current_depth(self) -> int:
        """Best-effort cold depth / streak for arm banding."""
        for attr in ("_hunter_depth_now", "_last_break_len"):
            try:
                v = int(getattr(self, attr, 0) or 0)
                if v > 0:
                    return v
            except Exception:
                pass
        try:
            eng = getattr(self, "engine", None)
            if eng is not None:
                for a in ("current_streak", "cold_streak", "streak"):
                    v = int(getattr(eng, a, 0) or 0)
                    if v > 0:
                        return v
        except Exception:
            pass
        return 0

    def _density_peak_update(self, crash_val: float, round_no: int = 0, ts=None) -> None:
        """Online adaptive density of >=10/20/50 spikes by minute/hour + inter-arrival gaps."""
        try:
            from datetime import datetime
            h = self._hunter_cfg()
            dp = h.get("density_peak") if isinstance(h.get("density_peak"), dict) else {}
            if not bool(dp.get("enabled", True)):
                return
            if ts is None:
                ts = datetime.utcnow()
            hour = int(getattr(ts, "hour", 0) or 0) % 24
            minute = int(getattr(ts, "minute", 0) or 0) % 60
            self._density_round_i = int(getattr(self, "_density_round_i", 0) or 0) + 1
            ri = int(self._density_round_i)
            c = float(crash_val or 0.0)
            for thr in (10.0, 20.0, 50.0):
                if c < thr:
                    continue
                mh = getattr(self, "_density_min_hist", {}).get(thr)
                hh = getattr(self, "_density_hour_hist", {}).get(thr)
                if not isinstance(mh, list) or len(mh) != 60:
                    mh = [0] * 60
                    self._density_min_hist[thr] = mh
                if not isinstance(hh, list) or len(hh) != 24:
                    hh = [0] * 24
                    self._density_hour_hist[thr] = hh
                mh[minute] = int(mh[minute]) + 1
                hh[hour] = int(hh[hour]) + 1
                last = int((getattr(self, "_density_last_hit", {}) or {}).get(thr, -10**9) or -10**9)
                gap = max(0, ri - last) if last > -10**8 else 0
                if gap > 0:
                    gaps = list((getattr(self, "_density_gaps", {}) or {}).get(thr) or [])
                    gaps.append(float(gap))
                    self._density_gaps[thr] = gaps[-int(dp.get("gap_window", 200) or 200):]
                if not hasattr(self, "_density_last_hit") or not isinstance(self._density_last_hit, dict):
                    self._density_last_hit = {10.0: -10**9, 20.0: -10**9, 50.0: -10**9}
                self._density_last_hit[thr] = ri
        except Exception:
            pass

    def _density_peak_score(self, ts=None) -> tuple:
        """
        Adaptive density prior in [0,1] + detail.
        Combines minute/hour lift vs uniform and overdue z vs empirical gaps.
        Never a hard gate — tertiary tilt only.
        """
        import math
        h = self._hunter_cfg()
        dp = h.get("density_peak") if isinstance(h.get("density_peak"), dict) else {}
        if not bool(dp.get("enabled", True)):
            return 0.0, "density_off"
        try:
            from datetime import datetime
            if ts is None:
                ts = datetime.utcnow()
            hour = int(ts.hour) % 24
            minute = int(ts.minute) % 60
        except Exception:
            return 0.0, "density_na"
        alpha = float(dp.get("dirichlet_alpha", 1.0) or 1.0)
        peak_min = 0.0
        peak_hour = 0.0
        overdue = 0.0
        best_thr = 10.0
        detail_bits = []
        ri = int(getattr(self, "_density_round_i", 0) or 0)
        for thr in (10.0, 20.0, 50.0):
            mh = (getattr(self, "_density_min_hist", {}) or {}).get(thr) or [0] * 60
            hh = (getattr(self, "_density_hour_hist", {}) or {}).get(thr) or [0] * 24
            if not isinstance(mh, list) or len(mh) != 60:
                mh = [0] * 60
            if not isinstance(hh, list) or len(hh) != 24:
                hh = [0] * 24
            tot_m = float(sum(mh)) + alpha * 60.0
            tot_h = float(sum(hh)) + alpha * 24.0
            dens_m = (float(mh[minute]) + alpha) / tot_m
            dens_h = (float(hh[hour]) + alpha) / tot_h
            lift_m = dens_m / (1.0 / 60.0)
            lift_h = dens_h / (1.0 / 24.0)
            # map lift→[0,1] with soft log
            lm = max(0.0, min(1.0, math.log(max(lift_m, 1e-6)) / math.log(float(dp.get("lift_cap", 4.0) or 4.0))))
            lh = max(0.0, min(1.0, math.log(max(lift_h, 1e-6)) / math.log(float(dp.get("lift_cap", 4.0) or 4.0))))
            if lm >= peak_min:
                peak_min = lm
                best_thr = thr
            peak_hour = max(peak_hour, lh)
            # overdue vs empirical mean gap
            gaps = list((getattr(self, "_density_gaps", {}) or {}).get(thr) or [])
            last = int((getattr(self, "_density_last_hit", {}) or {}).get(thr, -10**9) or -10**9)
            live_gap = max(0, ri - last) if last > -10**8 else 0
            prior = {10.0: 10.3, 20.0: 35.0, 50.0: 100.0}.get(thr, 50.0)
            if len(gaps) >= int(dp.get("min_gap_samples", 8) or 8):
                mu = sum(gaps) / len(gaps)
                var = sum((g - mu) ** 2 for g in gaps) / max(1, len(gaps))
                sd = max(1.0, var ** 0.5)
            else:
                mu, sd = prior, max(5.0, prior * 0.5)
            z = (float(live_gap) - float(mu)) / sd if sd > 1e-9 else 0.0
            z0 = float(dp.get("z_soft", 1.0) or 1.0)
            # sigmoid overdue
            od = 1.0 / (1.0 + math.exp(-(z - z0)))
            overdue = max(overdue, od)
            detail_bits.append(f"{int(thr)}x:Lm={lift_m:.2f}/od={od:.2f}")
        w_m = float(dp.get("w_minute", 0.45) or 0.45)
        w_h = float(dp.get("w_hour", 0.25) or 0.25)
        w_o = float(dp.get("w_overdue", 0.30) or 0.30)
        score = max(0.0, min(1.0, w_m * peak_min + w_h * peak_hour + w_o * overdue))
        # Optional static bootstrap blend (small) so cold-start is not blank
        if bool(dp.get("static_bootstrap", True)):
            try:
                h0 = int(h.get("soft_hour_start", 14) or 14)
                h1 = int(h.get("soft_hour_end", 19) or 19)
                m0 = int(h.get("soft_minute_lo", 40) or 40)
                m1 = int(h.get("soft_minute_hi", 48) or 48)
                boot = 0.0
                if h0 <= hour <= h1 and m0 <= minute <= m1:
                    boot = 0.35
                elif h0 <= hour <= h1:
                    boot = 0.15
                score = max(score, min(1.0, 0.7 * score + 0.3 * boot))
            except Exception:
                pass
        detail = f"dens={score:.2f} @{hour:02d}:{minute:02d} thr~{int(best_thr)}|" + ",".join(detail_bits[:3])
        self._density_last_score = float(score)
        self._density_last_detail = detail
        return float(score), detail

    def _hunter_threshold_packet(self) -> dict:
        """Read nested P(>=2/3/5/10) from NRO threshold heads when available."""
        pkt = {
            "p2": 0.5, "p3": 0.4, "p5": 0.25, "p10": 0.12,
            "seen": 0, "calibrated": False, "ok": False,
        }
        try:
            nro = getattr(self, "nro", None) or getattr(self, "neural_optimizer", None)
            eng = getattr(self, "engine", None)
            if nro is None and eng is not None:
                nro = getattr(eng, "nro", None) or getattr(eng, "neural_optimizer", None)
            if nro is None:
                self._hunter_last_threshold_pkt = pkt
                return pkt
            pred = None
            if hasattr(nro, "predict_threshold_probabilities"):
                pred = nro.predict_threshold_probabilities(eng)
            # ModelPrediction or dict-like
            if pred is not None:
                if hasattr(pred, "p_ge_2"):
                    pkt["p2"] = float(getattr(pred, "p_ge_2", pkt["p2"]) or pkt["p2"])
                    pkt["p3"] = float(getattr(pred, "p_ge_3", pkt["p3"]) or pkt["p3"])
                    pkt["p5"] = float(getattr(pred, "p_ge_5", pkt["p5"]) or pkt["p5"])
                    pkt["p10"] = float(getattr(pred, "p_ge_10", pkt["p10"]) or pkt["p10"])
                    pkt["ok"] = True
                elif isinstance(pred, dict):
                    pkt["p2"] = float(pred.get("p2", pred.get("p_2", pkt["p2"])) or pkt["p2"])
                    pkt["p3"] = float(pred.get("p3", pred.get("p_3", pkt["p3"])) or pkt["p3"])
                    pkt["p5"] = float(pred.get("p5", pred.get("p_5", pkt["p5"])) or pkt["p5"])
                    pkt["p10"] = float(pred.get("p10", pred.get("p_10", pkt["p10"])) or pkt["p10"])
                    pkt["ok"] = True
                elif isinstance(pred, (list, tuple)) and len(pred) >= 4:
                    pkt["p2"], pkt["p3"], pkt["p5"], pkt["p10"] = [float(x) for x in pred[:4]]
                    pkt["ok"] = True
            heads = getattr(nro, "threshold_heads", None)
            if heads is not None:
                pkt["seen"] = int(getattr(heads, "seen", 0) or 0)
                pkt["calibrated"] = bool(getattr(heads, "calibrated", False))
                try:
                    br = heads.base_rates() if hasattr(heads, "base_rates") else {}
                    pkt["base_rates"] = {float(k): float(v) for k, v in (br or {}).items()}
                except Exception:
                    pass
            # Monotone repair
            p2, p3, p5, p10 = pkt["p2"], pkt["p3"], pkt["p5"], pkt["p10"]
            p10 = min(p10, p5, p3, p2)
            p5 = min(max(p5, p10), p3, p2)
            p3 = min(max(p3, p5), p2)
            p2 = max(p2, p3)
            pkt["p2"], pkt["p3"], pkt["p5"], pkt["p10"] = p2, p3, p5, p10
        except Exception:
            pass
        self._hunter_last_threshold_pkt = pkt
        return pkt

    def _hunter_clock_soft(self, ts=None) -> tuple:
        """
        Soft calendar prior for hunter only (never hard gate).
        Prefer Adaptive Density Peak Tracker; fall back to static hour/minute bands.
        """
        h = self._hunter_cfg()
        if not bool(h.get("soft_clock_enabled", True)):
            return 0.0, "clock_off"
        dp = h.get("density_peak") if isinstance(h.get("density_peak"), dict) else {}
        if bool(dp.get("enabled", True)):
            try:
                return self._density_peak_score(ts=ts)
            except Exception:
                pass
        # Static bootstrap fallback
        try:
            from datetime import datetime
            if ts is None:
                ts = datetime.utcnow()
            hour = int(ts.hour)
            minute = int(ts.minute)
        except Exception:
            return 0.0, "clock_na"
        h0 = int(h.get("soft_hour_start", 14) or 14)
        h1 = int(h.get("soft_hour_end", 19) or 19)
        m0 = int(h.get("soft_minute_lo", 40) or 40)
        m1 = int(h.get("soft_minute_hi", 48) or 48)
        in_hour = h0 <= hour <= h1
        in_min = m0 <= minute <= m1
        if in_hour and in_min:
            return 1.0, f"clock={hour:02d}:{minute:02d} peak"
        if in_hour:
            return 0.45, f"clock={hour:02d}:{minute:02d} hour"
        if in_min:
            return 0.25, f"clock={hour:02d}:{minute:02d} min"
        return 0.0, f"clock={hour:02d}:{minute:02d}"

    def _hunter_microstructure(self) -> dict:
        """Soft dist_ma / RSI / bet_surge from last fusion or engine telemetry."""
        out = {"dist_ma": 0.0, "rsi14": 50.0, "bet_surge": 1.0}
        try:
            fusion = getattr(self, "_last_fusion", None) or {}
            feats = fusion.get("features") if isinstance(fusion.get("features"), dict) else {}
            for k in ("dist_ma", "rsi14", "bet_surge"):
                if k in feats and feats[k] is not None:
                    out[k] = float(feats[k])
        except Exception:
            pass
        try:
            pkt = getattr(self, "_last_gap_packet", None) or {}
            if "rsi14" in pkt:
                out["rsi14"] = float(pkt["rsi14"])
        except Exception:
            pass
        return out

    def _hunter_renewal_strength(self) -> tuple:
        """Spell / gap-z renewal strength in [0,1]."""
        z = 0.0
        try:
            if getattr(self, "spell_engine", None) is not None:
                adv = self.spell_engine.get_advice() or {}
                z = float(adv.get("inject_urgency") or adv.get("z") or 0)
                if adv.get("would_inject"):
                    z = max(z, 1.0)
        except Exception:
            pass
        try:
            pkt = getattr(self, "_last_gap_packet", None) or {}
            cold = pkt.get("cold") if isinstance(pkt.get("cold"), dict) else {}
            max_r = 0.0
            for _k, meta in (cold or {}).items():
                r = float((meta or {}).get("live_expected_ratio", 0) or 0)
                max_r = max(max_r, r)
            if max_r > 0:
                z = max(z, min(2.5, max_r) / 2.0)
        except Exception:
            pass
        return max(0.0, min(1.0, z / 1.75)), z

    def _hunter_fusion_p(self) -> float:
        try:
            fusion = getattr(self, "_last_fusion", None) or {}
            return float(fusion.get("p_hat", 0.5) or 0.5)
        except Exception:
            return 0.5

    def hunter_score(self, tier: str = "A", ended_streak_len: int = 0) -> dict:
        """
        Multi-factor causal score for Hunter A (5–10x) or B (20/50x).
        Primary: renewal + depth band + fusion.
        Secondary: microstructure.
        Tertiary: soft clock (never hard gate).
        """
        h = self._hunter_cfg()
        parts = {}
        depth = int(ended_streak_len or self._hunter_current_depth() or 0)
        d0 = int(h.get("arm_cold_depth_min", 6) or 6)
        d1 = int(h.get("arm_cold_depth_max", 9) or 9)
        prefer = h.get("prefer_depth_peak") or h.get("prefer_break_lens") or [7, 8]
        try:
            prefer = [int(x) for x in prefer]
        except Exception:
            prefer = [7, 8]

        # Depth band score
        if depth in prefer:
            depth_s = 1.15
        elif d0 <= depth <= d1:
            depth_s = 1.0
        elif depth >= 5 and bool(h.get("allow_deep_break_arm", True)):
            depth_s = 0.55 if depth <= 13 else 0.25
        elif depth > 0:
            depth_s = 0.2
        else:
            depth_s = 0.0
        parts["depth"] = depth_s
        parts["depth_raw"] = depth

        ren_s, ren_z = self._hunter_renewal_strength()
        parts["renewal"] = ren_s
        parts["renewal_z"] = ren_z

        p_hat = self._hunter_fusion_p()
        parts["p_hat"] = p_hat
        # Map p_hat ~0.45–0.65 into 0–1
        fusion_s = max(0.0, min(1.0, (p_hat - 0.42) / 0.25))
        parts["fusion"] = fusion_s

        micro = self._hunter_microstructure()
        dist = float(micro.get("dist_ma") or 0)
        rsi = float(micro.get("rsi14") or 50)
        surge = float(micro.get("bet_surge") or 1.0)
        dist_s = max(0.0, min(1.0, 0.5 + dist / 20.0))  # mild
        rsi_s = max(0.0, min(1.0, (rsi - 40.0) / 25.0))
        surge_s = max(0.0, min(1.0, 1.0 - abs(surge - 1.0)))  # prefer ~1, penalize extremes
        # Phase-2: elevated surge slightly negative
        if surge > 1.15:
            surge_s *= 0.7
        parts["dist_ma"] = dist_s
        parts["rsi"] = rsi_s
        parts["bet_surge"] = surge_s

        clock_s, clock_detail = self._hunter_clock_soft()
        parts["clock"] = clock_s
        parts["clock_detail"] = clock_detail

        # Threshold-head confidence (p5/p10 vs break-even) — soft only
        thr_s = 0.0
        try:
            pkt = self._hunter_threshold_packet()
            p5 = float(pkt.get("p5", 0) or 0)
            p10 = float(pkt.get("p10", 0) or 0)
            # break-even 5x => 0.20, 10x => 0.10
            c5 = max(0.0, min(1.0, (p5 - 0.20) / 0.15)) if pkt.get("ok") else 0.0
            c10 = max(0.0, min(1.0, (p10 - 0.10) / 0.10)) if pkt.get("ok") else 0.0
            thr_s = max(c5, 0.75 * c10)
            parts["thr_p5"] = p5
            parts["thr_p10"] = p10
            parts["thr_conf"] = thr_s
        except Exception:
            parts["thr_conf"] = 0.0

        # Weights from config (defaults match research report)
        w_ren = float(h.get("w_renewal", 0.40) or 0.40)
        w_fus = float(h.get("w_fusion", 0.25) or 0.25)
        w_dep = float(h.get("w_depth_band", 0.20) or 0.20)
        w_dist = float(h.get("w_dist_ma", 0.15) or 0.15)
        w_rsi = float(h.get("w_rsi", 0.10) or 0.10)
        w_surge = float(h.get("w_bet_surge", -0.10) or -0.10)
        w_clock = float(h.get("soft_clock_weight", 0.08) or 0.08)

        w_thr = float(h.get("w_threshold", 0.12) or 0.12)
        # SHTC soft score bias (shadow HOLD negative / ADVANCE positive) — never hard veto here
        try:
            adv = self._shtc_advice(
                "hunter",
                float(getattr(self, "hunter_target", 5.0) or 5.0),
                round_no=int(getattr(self, "_hc_last_round", 0) or 0),
                geo_overdue=float(ren_s) >= 0.6,
            )
            shtc_bias = float(adv.get("score_bias", 0.0) or 0.0)
            parts["shtc_action"] = str(adv.get("action", "NOMINAL"))
            parts["shtc_bias"] = shtc_bias
        except Exception:
            shtc_bias = 0.0
            parts["shtc_action"] = "NA"
        score = (
            w_ren * ren_s
            + w_fus * fusion_s
            + w_dep * min(1.0, depth_s)
            + w_dist * dist_s
            + w_rsi * rsi_s
            + abs(w_surge) * surge_s * (1.0 if w_surge >= 0 else 1.0)
            + w_thr * float(thr_s)
        )
        # Apply surge as penalty when weight negative
        if w_surge < 0 and surge > 1.1:
            score += w_surge * min(1.0, (surge - 1.0))
        score += w_clock * clock_s
        try:
            score += float(shtc_bias)
        except Exception:
            pass

        # High-crash transition geometry (H/H, L/H, ...)
        try:
            trans_s = float(self._hunter_transition_score())
        except Exception:
            trans_s = 0.35
        w_trans = float(h.get("w_transition", 0.12) or 0.12)
        score += w_trans * trans_s
        parts["transition"] = getattr(self, "_hc_last_transition", "")
        parts["transition_score"] = trans_s
        parts["ge50_ma"] = float(getattr(self, "_hc_ge50_ma", 0) or 0)

        # Tier B is stricter
        if str(tier).upper() == "B":
            score *= float(h.get("hunter_b_score_scale", 0.92) or 0.92)
            if depth_s < 0.9:
                score *= 0.85
            # B requires non-dead transition geometry
            if trans_s < float(h.get("hunter_b_min_trans_score", 0.30) or 0.30):
                score *= 0.80

        score = float(max(0.0, min(1.5, score)))
        parts["score"] = score
        parts["tier"] = str(tier).upper()
        return parts


    def note_high_crash_transition(self, crash_val: float, round_no: int = 0) -> dict:
        """
        Track geometric ordering of high crashes for Hunter intelligence.
        Labels each print H if >= hi_threshold (default 50), else L (for the
        high-crash stream we only record transitions when at least one side is H,
        and also maintain a rolling binary series of ge50 events vs ordinary).
        Transitions: H_H, L_L, H_L, L_H on the ge50-marked stream.
        """
        try:
            self._density_peak_update(float(crash_val or 0.0), int(round_no or 0))
        except Exception:
            pass
        try:
            self._shtc_observe(float(crash_val or 0.0), int(round_no or 0))
        except Exception:
            pass
        h = self._hunter_cfg()
        thr = float(h.get("high_crash_threshold", 50.0) or 50.0)
        mid = float(h.get("mid_crash_threshold", 25.0) or 25.0)
        label = "H" if float(crash_val) >= thr else ("M" if float(crash_val) >= mid else "L")
        prev = str(getattr(self, "_hc_last_label", "") or "")
        trans = ""
        if prev in ("H", "L", "M") and label in ("H", "L", "M"):
            # Collapse M into L for binary transition KPI (H vs not-H)
            a = "H" if prev == "H" else "L"
            b = "H" if label == "H" else "L"
            trans = f"{a}_{b}"
            self._hc_last_transition = trans
            hist = getattr(self, "_hc_transition_hist", None)
            if not isinstance(hist, dict):
                hist = {"H_H": 0, "H_L": 0, "L_H": 0, "L_L": 0}
            hist[trans] = int(hist.get(trans, 0) or 0) + 1
            self._hc_transition_hist = hist
            # Rolling window of last N labels (H/L only at ge25+ samples optional)
            seq = list(getattr(self, "_hc_label_seq", []) or [])
            seq.append(label)
            self._hc_label_seq = seq[-int(h.get("transition_window", 32) or 32):]
        self._hc_last_label = label
        self._hc_last_mult = float(crash_val)
        self._hc_last_round = int(round_no or 0)
        # Simple moving average of ge50 indicators (1/0) over window
        flags = list(getattr(self, "_hc_ge50_flags", []) or [])
        flags.append(1 if float(crash_val) >= thr else 0)
        w = int(h.get("hc_ma_window", 20) or 20)
        flags = flags[-w:]
        self._hc_ge50_flags = flags
        ma = sum(flags) / len(flags) if flags else 0.0
        self._hc_ge50_ma = ma
        # Inter-arrival rounds since last H
        if label == "H":
            last_h = int(getattr(self, "_hc_last_h_round", 0) or 0)
            gap = (int(round_no) - last_h) if last_h > 0 and int(round_no) > last_h else None
            self._hc_last_h_gap = gap
            self._hc_last_h_round = int(round_no or 0)
            gaps = list(getattr(self, "_hc_h_gaps", []) or [])
            if gap is not None:
                gaps.append(gap)
                self._hc_h_gaps = gaps[-50:]
        return {
            "label": label,
            "transition": getattr(self, "_hc_last_transition", ""),
            "ge50_ma": round(float(getattr(self, "_hc_ge50_ma", 0) or 0), 4),
            "last_h_gap": getattr(self, "_hc_last_h_gap", None),
            "hist": dict(getattr(self, "_hc_transition_hist", {}) or {}),
        }

    def _hunter_transition_score(self) -> float:
        """Soft score 0–1 from recent H/L geometry (favor L_H and moderate H_H)."""
        trans = str(getattr(self, "_hc_last_transition", "") or "")
        ma = float(getattr(self, "_hc_ge50_ma", 0) or 0)
        s = 0.35
        if trans == "L_H":
            s = 0.85  # recovery into high after quiet — classic renewal
        elif trans == "H_H":
            s = 0.70  # cluster continuation
        elif trans == "H_L":
            s = 0.25  # just exited high
        elif trans == "L_L":
            s = 0.45  # still quiet; wait for renewal
        # MA enrichment: mild highs in window support hunter; extreme clustering caution
        if 0.05 <= ma <= 0.25:
            s = min(1.0, s + 0.10)
        elif ma > 0.40:
            s = max(0.0, s - 0.15)
        return float(max(0.0, min(1.0, s)))

    def _publish_hunter_signal(self, action: str, round_no: int = 0) -> None:
        """Push hunter A/B state to signal_state + Telegram-capable broadcast."""
        try:
            tier = str(getattr(self, "hunter_tier", "A") or "A")
            stake = float(getattr(self, "hunter_current_stake", 0) or 0)
            target = float(getattr(self, "hunter_target", 10) or 10)
            score = float(getattr(self, "hunter_last_score", 0) or 0)
            state = str(getattr(self, "hunter_state", "IDLE") or "IDLE")
            shadow = bool(self.hunter_shadow) if tier == "A" else bool(getattr(self, "hunter_b_shadow", True))
            parts = getattr(self, "hunter_last_score_parts", {}) or {}
            pub_action = action
            if shadow and action == "BET":
                pub_action = "SHADOW_BET"
            publish_signal(
                action=pub_action,
                panel=3,
                stake=stake,
                target=target,
                step=int(getattr(self, "hunter_step", 0) or 0),
                round_number=int(round_no or 0),
                tier=tier,
                score=score,
                state=state,
                transition=str(getattr(self, "_hc_last_transition", "") or ""),
                clock=str(parts.get("clock_detail", "") or ""),
                shadow=shadow,
                arm_reason=str(getattr(self, "hunter_arm_reason", "") or ""),
                budget_a=float(getattr(self, "hunter_budget_remaining", 0) or 0),
                budget_b=float(getattr(self, "hunter_budget_b_remaining", 0) or 0),
                reason=str(getattr(self, "hunter_arm_reason", "") or ""),
                intelligence={
                    "hunter_tier": tier,
                    "hunter_score": score,
                    "hunter_state": state,
                    "transition": getattr(self, "_hc_last_transition", ""),
                    "ge50_ma": getattr(self, "_hc_ge50_ma", 0),
                    "hc_hist": getattr(self, "_hc_transition_hist", {}),
                },
            )
        except Exception as e:
            logger.debug(f"hunter signal publish: {e}")

    def hunter_bootstrap_budget(self, balance: float = 0.0) -> dict:
        """Allocate Hunter A + optional B purses from free capital after P1 cover."""
        h = self._hunter_cfg()
        if not bool(h.get("enabled", True)):
            self.hunter_enabled = False
            return {"enabled": False}
        self.hunter_enabled = True
        self.hunter_shadow = bool(h.get("shadow_mode", True))
        self.hunter_b_enabled = bool(h.get("hunter_b_enabled", True))
        self.hunter_b_shadow = bool(h.get("hunter_b_shadow_mode", True))
        bal = float(balance or 0.0)
        if bal <= 0:
            try:
                bal = float(self.get_wagerable_balance())
            except Exception:
                bal = float(getattr(self, "dry_run_balance", 0) or 0)
        frac = float(h.get("budget_frac", 0.03) or 0.03)
        cap = float(h.get("budget_absolute_cap", 1000.0) or 1000.0)
        try:
            M = int(getattr(self.engine, "current_M", 10) or 10)
            u = float(getattr(self.engine, "base_unit", 1) or 1)
            p1_need = u * ((2 ** max(1, min(M, 14))) - 1)
        except Exception:
            p1_need = 0.0
        free = max(0.0, bal - p1_need * 0.5)
        budget = min(cap, bal * frac, free if free > 0 else bal * frac)
        unit = float(h.get("unit", 10.0) or 10.0)
        if bool(h.get("scale_unit_with_balance", True)) and bal > 0:
            try:
                ref = float(h.get("scale_reference", 2500.0) or 2500.0)
                unit = max(
                    unit,
                    min(
                        float(h.get("unit_cap", 50.0) or 50.0),
                        unit * (bal / max(ref, 1.0)) ** 0.5 * 0.25 + unit * 0.75,
                    ),
                )
                unit = float(max(1, int(round(unit))))
            except Exception:
                pass
        self.hunter_unit = unit
        self.hunter_budget_initial = float(max(0.0, budget))
        self.hunter_budget_remaining = float(self.hunter_budget_initial)
        # Hunter B: smaller isolated tail purse
        b_frac = float(h.get("hunter_b_budget_frac", 0.01) or 0.01)
        b_cap = float(h.get("hunter_b_budget_cap", 400.0) or 400.0)
        b_budget = min(b_cap, bal * b_frac, max(0.0, free - budget) * 0.5 + bal * b_frac * 0.25)
        self.hunter_budget_b_initial = float(max(0.0, b_budget))
        self.hunter_budget_b_remaining = float(self.hunter_budget_b_initial)
        self.hunter_unit_b = float(
            h.get("hunter_b_unit")
            or max(1.0, min(unit * 0.5, float(h.get("hunter_b_unit_cap", 25.0) or 25.0)))
        )
        if bool(h.get("scale_unit_with_balance", True)) and bal > 0:
            try:
                self.hunter_unit_b = float(
                    max(1, int(round(min(float(h.get("hunter_b_unit_cap", 25.0) or 25.0), self.hunter_unit_b))))
                )
            except Exception:
                pass
        logger.info(
            f"🎯 [P2-Hunter] bootstrap A_budget={self.hunter_budget_remaining:.2f} unit={self.hunter_unit:.2f} "
            f"B_budget={self.hunter_budget_b_remaining:.2f} unit_b={self.hunter_unit_b:.2f} "
            f"shadow_A={self.hunter_shadow} shadow_B={self.hunter_b_shadow} bal={bal:.2f}"
        )
        return {
            "enabled": True,
            "budget": self.hunter_budget_remaining,
            "budget_b": self.hunter_budget_b_remaining,
            "unit": self.hunter_unit,
            "unit_b": self.hunter_unit_b,
            "shadow": self.hunter_shadow,
            "shadow_b": self.hunter_b_shadow,
        }

    def _hunter_pick_target(self, tier: str, depth: int, score: float) -> float:
        """
        Dynamic target chooser.
        Primary: threshold-head EV grid (P*T - 1) when NRO heads available.
        Fallback: legacy score/depth auto bands. Fixed mode unchanged.
        """
        import math
        h = self._hunter_cfg()
        ti = h.get("threshold_intel") if isinstance(h.get("threshold_intel"), dict) else {}
        use_thr = bool(ti.get("enabled", True))
        tier_u = str(tier).upper()

        if tier_u == "B":
            mode = str(h.get("hunter_b_target_mode", "auto") or "auto").lower()
            tmin = float(h.get("hunter_b_target_min", h.get("hunter_b_target_20", 20.0)) or 20.0)
            tmax = float(h.get("hunter_b_target_max", h.get("hunter_b_target_50", 50.0)) or 50.0)
            if tmax < tmin:
                tmin, tmax = tmax, tmin
            fixed = float(h.get("hunter_b_target_fixed", tmin) or tmin)
            if mode == "fixed":
                return float(max(tmin, min(tmax, fixed)))
            grid = ti.get("grid_b") or h.get("grid_b") or [20.0, 25.0, 30.0, 50.0]
            try:
                grid = [float(x) for x in grid if tmin - 1e-9 <= float(x) <= tmax + 1e-9]
            except Exception:
                grid = [20.0, 25.0, 30.0, 50.0]
            if not grid:
                grid = [tmin, tmax]
        else:
            mode = str(h.get("target_mode", "auto") or "auto").lower()
            tmin = float(h.get("target_min", 5.0) or 5.0)
            tmax = float(h.get("target_max", 10.0) or 10.0)
            if tmax < tmin:
                tmin, tmax = tmax, tmin
            if mode == "fixed":
                return float(max(tmin, min(tmax, float(h.get("target_fixed", tmin) or tmin))))
            grid = ti.get("grid_a") or h.get("grid_a") or [5.0, 6.0, 7.0, 8.0, 10.0]
            try:
                grid = [float(x) for x in grid if tmin - 1e-9 <= float(x) <= tmax + 1e-9]
            except Exception:
                grid = [5.0, 6.0, 7.0, 8.0, 10.0]
            if not grid:
                grid = [tmin]

        # --- Threshold EV path ---
        if use_thr and mode != "fixed":
            pkt = self._hunter_threshold_packet()
            min_seen = int(ti.get("min_seen", 500) or 500)
            trust = 1.0 if (pkt.get("ok") and int(pkt.get("seen", 0) or 0) >= min_seen) else (
                0.55 if pkt.get("ok") else 0.0
            )
            # Geometry core must exist for step-up; density is soft
            dens = float(getattr(self, "_density_last_score", 0.0) or 0.0)
            geo = max(0.0, min(1.0, 0.55 * min(1.0, float(score)) + 0.25 * dens
                               + (0.20 if int(depth or 0) in (5, 6, 7, 8, 9) else 0.0)))
            w_ev = float(ti.get("w_ev", 0.40) or 0.40)
            w_conf = float(ti.get("w_conf", 0.25) or 0.25)
            w_geo = float(ti.get("w_geo", 0.30) or 0.30)
            w_risk = float(ti.get("w_risk", 0.15) or 0.15)
            margin = float(ti.get("dominance_margin", 0.05) or 0.05)
            edge_floor = float(ti.get("edge_floor", -0.05) or -0.05)
            require_cal = bool(ti.get("require_calibrated_for_stepup", True))

            p2 = float(pkt.get("p2", 0.5) or 0.5)
            p5 = float(pkt.get("p5", 0.25) or 0.25)
            p10 = float(pkt.get("p10", 0.12) or 0.12)
            br = pkt.get("base_rates") if isinstance(pkt.get("base_rates"), dict) else {}

            def _p_at(T: float) -> float:
                T = float(T)
                if T <= 5.0:
                    raw = p5
                elif T <= 10.0:
                    a = (T - 5.0) / 5.0
                    raw = (1.0 - a) * p5 + a * p10
                else:
                    # conservative tail from p10
                    raw = p10 * max(0.15, min(1.0, 10.0 / T))
                    # mild overdue boost from density tracker for 20/50
                    raw = min(0.25, raw * (1.0 + 0.15 * dens))
                prior = float(br.get(T, br.get(float(T), 1.0 / max(T, 1.0))) or (1.0 / max(T, 1.0)))
                if trust <= 0:
                    return prior
                return trust * raw + (1.0 - trust) * prior

            best_T, best_U = float(grid[0]), -1e9
            ranked = []
            for T in grid:
                pT = max(1e-6, min(0.99, _p_at(T)))
                edge = pT * T - 1.0
                conf = max(0.0, min(1.0, (pT - 1.0 / T) / max(1e-6, 1.0 / T)))
                # risk grows with target
                risk = math.log(max(T, 2.0) / 5.0) if T >= 5 else 0.0
                if tier_u == "B":
                    risk = math.log(max(T, 10.0) / 10.0)
                # soft sigmoid on edge
                ev_s = 1.0 / (1.0 + math.exp(-(edge) / 0.05))
                U = w_ev * ev_s + w_conf * conf + w_geo * geo - w_risk * min(1.5, risk)
                # Depth bias: short breaks prefer lower T; deep prefer stretch
                if int(depth or 0) in (5, 6) and T <= 7.0:
                    U += 0.04
                if int(depth or 0) in (7, 8, 9) and T >= 8.0:
                    U += 0.04
                ranked.append((U, edge, T, pT))
                if U > best_U:
                    best_U, best_T = U, T

            ranked.sort(key=lambda x: -x[0])
            # Dominance margin vs next — avoid jitter
            if len(ranked) >= 2 and (ranked[0][0] - ranked[1][0]) < margin:
                # prefer lower target when nearly tied
                best_T = min(ranked[0][2], ranked[1][2])
            # Gate step-up above tmin if uncalibrated
            if require_cal and not bool(pkt.get("calibrated")) and best_T > tmin + 1e-9:
                if int(pkt.get("seen", 0) or 0) < min_seen:
                    best_T = tmin
            # Edge floor: if best edge too weak, stay at tmin (still may arm on geo)
            best_edge = next((e for U, e, T, p in ranked if abs(T - best_T) < 1e-9), -1.0)
            if best_edge < edge_floor:
                best_T = tmin
            self._hunter_last_target_meta = {
                "tier": tier_u, "T": best_T, "U": best_U, "edge": best_edge,
                "p5": p5, "p10": p10, "trust": trust, "geo": geo, "dens": dens,
            }
            return float(max(tmin, min(tmax, round(float(best_T), 2))))

        # --- Legacy fallback ---
        if tier_u == "B":
            s = max(0.0, min(1.0, (float(score) - 0.55) / 0.40))
            target = tmin + s * (tmax - tmin)
            trans = str(getattr(self, "_hc_last_transition", "") or "")
            if trans in ("L_H", "H_H"):
                target = min(tmax, target * float(h.get("hunter_b_trans_boost", 1.12) or 1.12))
            elif trans in ("H_L",):
                target = max(tmin, target * float(h.get("hunter_b_trans_cut", 0.90) or 0.90))
            if depth >= 9:
                target = min(tmax, target + 0.15 * (tmax - tmin))
            for nice in (20.0, 25.0, 30.0, 40.0, 50.0, 75.0, 100.0):
                if tmin <= nice <= tmax and abs(target - nice) <= max(3.0, 0.08 * target):
                    target = nice
                    break
            return float(max(tmin, min(tmax, round(target, 2))))
        if score >= 0.75 and depth in (7, 8):
            return tmax
        if score >= 0.60:
            return float(min(tmax, max(tmin, (tmin + tmax) * 0.5)))
        return tmin


    def hunter_on_cold_break(self, ended_streak_len: int, crash_val: float, round_no: int) -> None:
        """Arm Hunter A/B on qualified cold-break using scored gates."""
        if not getattr(self, "hunter_enabled", False):
            return
        st = getattr(self, "hunter_state", "IDLE")
        if st in ("BET_PENDING", "COMPOUND_1", "COMPOUND_2", "COMPOUND_3"):
            return
        h = self._hunter_cfg()
        depth = int(ended_streak_len or 0)
        self._last_break_len = depth
        self._last_break_mult = float(crash_val or 0)
        self._hunter_depth_now = depth

        min_len = int(h.get("min_cold_break_len", 5) or 5)
        d0 = int(h.get("arm_cold_depth_min", 6) or 6)
        d1 = int(h.get("arm_cold_depth_max", 9) or 9)
        prefer = h.get("prefer_depth_peak") or [7, 8]
        try:
            prefer = [int(x) for x in prefer]
        except Exception:
            prefer = [7, 8]

        if depth < min_len and depth not in prefer:
            return
        # Spacing
        min_gap = int(h.get("min_rounds_between_entries", 5) or 5)
        if int(round_no or 0) - int(getattr(self, "hunter_last_entry_round", 0) or 0) < min_gap:
            if getattr(self, "hunter_state", "IDLE") == "ARMED":
                return

        # Score tier A first
        parts_a = self.hunter_score(tier="A", ended_streak_len=depth)
        score_a = float(parts_a.get("score") or 0)
        thr_a = float(h.get("score_threshold", 0.55) or 0.55)
        # Slightly lower threshold on peak depth 7–8
        if depth in prefer:
            thr_a = float(h.get("score_threshold_peak_depth", thr_a - 0.04) or (thr_a - 0.04))
        p_hat = float(parts_a.get("p_hat") or 0.5)
        min_p = float(h.get("min_p_hat", 0.45) or 0.45)
        if depth <= 5:
            min_p = float(h.get("min_p_hat_break5", min_p) or min_p)
        if not bool(h.get("arm_without_fusion", True)) and p_hat < min_p:
            logger.info(f"🎯 [P2-Hunter] skip arm fusion p_hat={p_hat:.3f}<{min_p}")
            return

        armed = False
        tier = "A"
        if score_a >= thr_a and (d0 <= depth <= d1 or depth in prefer or (depth >= min_len and bool(h.get("allow_deep_break_arm", True)))):
            self.hunter_tier = "A"
            self.hunter_target = self._hunter_pick_target("A", depth, score_a)
            try:
                self._shtc_open(
                    "hunter", float(self.hunter_target), int(round_no or 0),
                    streak=int(depth or 0),
                    p_hat=float(p_hat or 0.5),
                    meta={"tier": "A", "score": float(score_a)},
                )
            except Exception:
                pass
            self.hunter_current_stake = float(self.hunter_unit)
            self.hunter_last_score = score_a
            self.hunter_last_score_parts = parts_a
            self.hunter_arm_reason = (
                f"A score={score_a:.3f} depth={depth} target={self.hunter_target:.1f}x "
                f"p_hat={p_hat:.2f} ren={parts_a.get('renewal', 0):.2f} {parts_a.get('clock_detail', '')}"
            )
            self.hunter_state = "ARMED"
            armed = True
            tier = "A"

        # Hunter B (ambitious): stricter score, optional parallel arm if A not taken or B-only mode
        if getattr(self, "hunter_b_enabled", True) and depth >= int(h.get("hunter_b_min_depth", 7) or 7):
            parts_b = self.hunter_score(tier="B", ended_streak_len=depth)
            score_b = float(parts_b.get("score") or 0)
            thr_b = float(h.get("hunter_b_score_threshold", 0.72) or 0.72)
            max_b_fires = int(h.get("hunter_b_max_fires_per_session", 4) or 4)
            if score_b >= thr_b and int(getattr(self, "hunter_b_fires_session", 0) or 0) < max_b_fires:
                # Prefer B only when score clearly stronger or config says promote_b_over_a
                promote_b = bool(h.get("promote_b_over_a", False)) or score_b >= score_a + 0.08
                if promote_b or not armed:
                    self.hunter_tier = "B"
                    self.hunter_target = self._hunter_pick_target("B", depth, score_b)
                    self.hunter_current_stake = float(getattr(self, "hunter_unit_b", self.hunter_unit) or self.hunter_unit)
                    self.hunter_last_score = score_b
                    self.hunter_last_score_parts = parts_b
                    self.hunter_arm_reason = (
                        f"B score={score_b:.3f} depth={depth} target={self.hunter_target:.1f}x "
                        f"p_hat={parts_b.get('p_hat', 0):.2f} {parts_b.get('clock_detail', '')}"
                    )
                    self.hunter_state = "ARMED"
                    armed = True
                    tier = "B"

        if not armed:
            logger.debug(
                f"🎯 [P2-Hunter] no arm depth={depth} score_a={score_a:.3f} thr={thr_a:.3f}"
            )
            return

        _mode = "SHADOW" if (
            (tier == "A" and self.hunter_shadow) or (tier == "B" and getattr(self, "hunter_b_shadow", True))
        ) else "LIVE"
        logger.info(f"🎯 [P2-Hunter ARMED {_mode}] {self.hunter_arm_reason}")
        try:
            self._publish_hunter_signal("ARMED", int(round_no or 0))
        except Exception:
            pass
        try:
            if bool(h.get("telegram_shadow", True)):
                import asyncio
                asyncio.create_task(self.send_telegram_alert(
                    f"🎯 *P2-HUNTER ARMED ({_mode} {tier})*\n• {self.hunter_arm_reason}\n"
                    f"• Budget A: `{getattr(self, 'hunter_budget_remaining', 0):.2f}` "
                    f"B: `{getattr(self, 'hunter_budget_b_remaining', 0):.2f}`"
                ))
        except Exception:
            pass

    def hunter_tick_cooldown(self) -> None:
        if int(getattr(self, "hunter_cooldown", 0) or 0) > 0:
            self.hunter_cooldown = int(self.hunter_cooldown) - 1
            if self.hunter_cooldown <= 0 and getattr(self, "hunter_state", "") == "COOLDOWN":
                self.hunter_state = "IDLE"

    def hunter_on_renewal(self, round_no: int, crash_val: float = 0.0) -> None:
        """Soft arm from tail-renewal / spell when configured (still scored)."""
        if not getattr(self, "hunter_enabled", False):
            return
        h = self._hunter_cfg()
        if not bool(h.get("renewal_enabled", True)):
            return
        st = getattr(self, "hunter_state", "IDLE")
        if st not in ("IDLE", "COOLDOWN"):
            return
        ren_s, ren_z = self._hunter_renewal_strength()
        z_min = float(h.get("renewal_z_min", 1.25) or 1.25)
        if ren_z < z_min and ren_s < 0.6:
            return
        depth = self._hunter_current_depth()
        if depth <= 0 and not bool(h.get("renewal_allow_without_break", False)):
            # Use last break recency
            if int(getattr(self, "_last_break_len", 0) or 0) <= 0:
                return
            depth = int(self._last_break_len)
        parts = self.hunter_score(tier="A", ended_streak_len=depth)
        thr = float(h.get("score_threshold", 0.55) or 0.55)
        if float(parts.get("score") or 0) < thr:
            return
        # Renewal path defaults to A; shadow if renewal_shadow_only
        self.hunter_tier = "A"
        self.hunter_target = self._hunter_pick_target("A", depth, float(parts["score"]))
        self.hunter_current_stake = float(self.hunter_unit)
        self.hunter_last_score = float(parts["score"])
        self.hunter_last_score_parts = parts
        self.hunter_arm_reason = (
            f"renewal z={ren_z:.2f} score={parts['score']:.3f} depth={depth} "
            f"target={self.hunter_target:.1f}x {parts.get('clock_detail', '')}"
        )
        self.hunter_state = "ARMED"
        if bool(h.get("renewal_shadow_only", True)):
            # Force shadow behavior on pure renewal arms
            self._hunter_renewal_shadow_force = True
        logger.info(f"🎯 [P2-Hunter RENEWAL ARM] {self.hunter_arm_reason}")

    def hunter_try_place(self, round_no: int, primary_step: int = 0) -> tuple:
        """
        Returns (action, stake, target) action in {NONE,BET}.
        Respects shadow per tier, P1 step block, purse, yield_to_base_p2.
        """
        self.hunter_tick_cooldown()
        if not getattr(self, "hunter_enabled", False):
            return "NONE", 0.0, 0.0
        st = getattr(self, "hunter_state", "IDLE")
        ready = st in ("ARMED", "COMPOUND_1", "COMPOUND_2", "COMPOUND_3") and (
            int(getattr(self, "hunter_cooldown", 0) or 0) <= 0
        )
        if not ready:
            return "NONE", 0.0, 0.0
        h = self._hunter_cfg()
        if primary_step >= int(h.get("block_if_p1_step", 3) or 3):
            return "NONE", 0.0, 0.0
        # SHTC HOLD (shadow logs only unless shadow_mode False on calibrator)
        try:
            adv = self._shtc_advice(
                "hunter",
                float(getattr(self, "hunter_target", 5.0) or 5.0),
                round_no=int(round_no or 0),
                geo_overdue=False,
            )
            if str(adv.get("action")) == "HOLD":
                if bool(adv.get("shadow", True)):
                    logger.info(
                        f"⏱️ [SHTC SHADOW HOLD] would_hold hunter T={float(getattr(self, 'hunter_target', 0) or 0):.1f} "
                        f"| {', '.join(adv.get('reasons') or [])}"
                    )
                else:
                    logger.info(
                        f"⏱️ [SHTC HOLD] hunter entry suppressed | {', '.join(adv.get('reasons') or [])}"
                    )
                    return "NONE", 0.0, 0.0
        except Exception:
            pass
        # Yield to classic P2 seat
        if bool(h.get("yield_to_base_p2", True)):
            try:
                if getattr(self, "_pending_p2_stake", 0) or str(getattr(self, "secondary_state", "")).upper() in (
                    "BET", "ACTIVE", "COMPOUND"
                ):
                    return "NONE", 0.0, 0.0
            except Exception:
                pass

        tier = str(getattr(self, "hunter_tier", "A") or "A").upper()
        max_fires = int(h.get("max_fires_per_session", 12) or 12)
        if int(getattr(self, "hunter_fires_session", 0) or 0) >= max_fires and tier == "A":
            self.hunter_state = "IDLE"
            return "NONE", 0.0, 0.0

        stake = float(self.hunter_current_stake or (self.hunter_unit_b if tier == "B" else self.hunter_unit))
        if tier == "B":
            purse = float(getattr(self, "hunter_budget_b_remaining", 0) or 0)
        else:
            purse = float(getattr(self, "hunter_budget_remaining", 0) or 0)
        if stake > purse + 1e-9:
            self.hunter_state = "IDLE"
            logger.info(f"🎯 [P2-Hunter] {tier} budget exhausted — IDLE")
            return "NONE", 0.0, 0.0

        shadow = bool(self.hunter_shadow) if tier == "A" else bool(getattr(self, "hunter_b_shadow", True))
        if getattr(self, "_hunter_renewal_shadow_force", False):
            shadow = True
            self._hunter_renewal_shadow_force = False

        target = float(self.hunter_target or 5.0)
        if shadow:
            line = (
                f"🎯 [P2-Hunter SHADOW {tier}] would_place stake={stake:.2f} "
                f"target={target:.2f}x step={self.hunter_step} score={getattr(self, 'hunter_last_score', 0):.3f} "
                f"| {self.hunter_arm_reason}"
            )
            logger.info(line)
            self._last_hunter_shadow_line = line
            try:
                if bool(h.get("telegram_shadow", True)):
                    import asyncio
                    asyncio.create_task(self.send_telegram_alert(
                        f"🎯 *P2-HUNTER SHADOW would_place ({tier})*\n"
                        f"• Stake: `{stake:.2f}` → target `{target:.2f}x`\n"
                        f"• Score: `{getattr(self, 'hunter_last_score', 0):.3f}`\n"
                        f"• {self.hunter_arm_reason}"
                    ))
            except Exception:
                pass
            self.hunter_state = "COOLDOWN"
            self.hunter_cooldown = int(h.get("shadow_cooldown_rounds", 3) or 3)
            return "NONE", 0.0, 0.0

        # Live / dry place
        self.hunter_pending_round = int(round_no) + 1
        self.hunter_last_entry_round = int(round_no)
        self.hunter_probes = int(getattr(self, "hunter_probes", 0) or 0) + 1
        self.hunter_fires_session = int(getattr(self, "hunter_fires_session", 0) or 0) + 1
        if tier == "B":
            self.hunter_b_fires_session = int(getattr(self, "hunter_b_fires_session", 0) or 0) + 1
        if st == "ARMED":
            self.hunter_step = 1
        self.hunter_state = "BET_PENDING"
        try:
            self._publish_hunter_signal("BET", int(round_no or 0))
        except Exception:
            pass
        # Reserve purse
        if tier == "B":
            self.hunter_budget_b_remaining = max(0.0, purse - stake)
        else:
            self.hunter_budget_remaining = max(0.0, purse - stake)
        try:
            self.sg_register_place("P2H", stake)
        except Exception:
            pass
        return "BET", float(stake), float(target)

    def hunter_on_settle(self, crash_val: float, round_no: int) -> None:
        """Settle hunter ticket if pending this round."""
        if not getattr(self, "hunter_enabled", False):
            return
        st = getattr(self, "hunter_state", "IDLE")
        if st not in ("BET_PENDING", "COMPOUND_1", "COMPOUND_2", "COMPOUND_3"):
            return
        pending_r = int(getattr(self, "hunter_pending_round", 0) or 0)
        if pending_r and abs(int(round_no) - pending_r) > 2:
            return
        h = self._hunter_cfg()
        stake = float(self.hunter_current_stake or 0)
        target = float(self.hunter_target or 5.0)
        tier = str(getattr(self, "hunter_tier", "A") or "A").upper()
        max_depth = int(h.get("max_compound_depth", 1) or 1)
        if tier == "B":
            max_depth = int(h.get("hunter_b_max_compound_depth", 1) or 1)
        won = float(crash_val) >= target
        try:
            self.sg_register_settle("P2H", stake, won)
        except Exception:
            pass

        if won:
            profit = stake * (target - 1.0)
            self.hunter_session_pnl = float(getattr(self, "hunter_session_pnl", 0) or 0) + profit
            self.hunter_wins = int(getattr(self, "hunter_wins", 0) or 0) + 1
            self.hunter_chain_wins = int(getattr(self, "hunter_chain_wins", 0) or 0) + 1
            # Return stake+profit handling: purse already debited stake at place;
            # credit full return into the same purse
            credit = stake + profit
            if tier == "B":
                self.hunter_budget_b_remaining = float(getattr(self, "hunter_budget_b_remaining", 0) or 0) + credit
            else:
                self.hunter_budget_remaining = float(getattr(self, "hunter_budget_remaining", 0) or 0) + credit
            logger.info(
                f"🎯 [P2-Hunter WIN {tier}] step={self.hunter_step} crash={crash_val:.2f}>={target:.2f} "
                f"profit={profit:.2f}"
            )
            if int(self.hunter_step) >= max_depth or max_depth <= 1:
                self.hunter_state = "COOLDOWN"
                self.hunter_cooldown = int(h.get("cooldown_after_full_chain", 24) or 24)
                self.hunter_step = 0
                self.hunter_chain_wins = 0
                self.hunter_current_stake = float(
                    self.hunter_unit_b if tier == "B" else self.hunter_unit
                )
                try:
                    import asyncio
                    asyncio.create_task(self.send_telegram_alert(
                        f"🏆 *P2-HUNTER FULL CHAIN ({tier})*\n• Target `{target:.2f}x`\n"
                        f"• Session hunter PnL: `{self.hunter_session_pnl:.2f}`\n"
                        f"• Budget A/B: `{getattr(self, 'hunter_budget_remaining', 0):.2f}` / "
                        f"`{getattr(self, 'hunter_budget_b_remaining', 0):.2f}`"
                    ))
                except Exception:
                    pass
            else:
                mode = str(h.get("compound_mode", "full_win") or "full_win")
                if mode == "full_win":
                    next_stake = stake * target
                else:
                    next_stake = stake + profit
                base_u = float(self.hunter_unit_b if tier == "B" else self.hunter_unit)
                next_stake = float(max(base_u, next_stake))
                self.hunter_current_stake = next_stake
                self.hunter_step = int(self.hunter_step) + 1
                self.hunter_state = f"COMPOUND_{min(self.hunter_step, max_depth)}"
                self.hunter_cooldown = int(h.get("compound_gap_rounds", 3) or 3)
                logger.info(
                    f"🎯 [P2-Hunter] compound arm step={self.hunter_step} "
                    f"next_stake={next_stake:.2f} gap={self.hunter_cooldown}"
                )
        else:
            self.hunter_session_pnl = float(getattr(self, "hunter_session_pnl", 0) or 0) - stake
            logger.info(
                f"🎯 [P2-Hunter LOSS {tier}] step={self.hunter_step} "
                f"crash={crash_val:.2f}<{target:.2f} stake={stake:.2f}"
            )
            base_u = float(self.hunter_unit_b if tier == "B" else self.hunter_unit)
            self.hunter_current_stake = base_u
            self.hunter_step = 0
            self.hunter_chain_wins = 0
            self.hunter_state = "COOLDOWN"
            self.hunter_cooldown = int(h.get("cooldown_after_loss", 12) or 12)
            if tier == "B":
                self.hunter_cooldown = int(h.get("hunter_b_cooldown_after_loss", 20) or 20)
        self.hunter_pending_round = 0


    def bootstrap_panel2_capital(self, reason: str = "startup") -> dict:
        """
        Allocate Panel-2 operating capital at startup / recalibrate / vault top-up.

        Design:
          • P2 is NOT blocked waiting for Panel-1 profits.
          • Dual-panel share of wagerable balance seeds P2 immediately.
          • p1→p2 fraction is a RUNTIME top-up path when P2 budget is depleted
            by consecutive losses — not a startup gate.
        """
        try:
            wag = float(self.get_wagerable_balance()) if hasattr(self, "get_wagerable_balance") else float(self.current_balance or 0.0)
        except Exception:
            wag = float(getattr(self, "current_balance", 0.0) or 0.0)
        min_s = float(getattr(self, "min_stake", 1.0) or 1.0)
        sec_rounds = int(getattr(self.engine, "sec_reserve_rounds", 10) if hasattr(self, "engine") else 10)
        # Seed budget = at least sec_reserve_rounds * unit, capped to ~15% of wagerable
        unit = max(min_s, float(getattr(self.engine, "base_unit", 1.0) if hasattr(self, "engine") else 1.0))
        seed = max(unit * max(3, min(sec_rounds, 10)), unit * 5)
        seed = min(seed, max(unit, round(wag * 0.15, 2)))
        # Prefer dual-panel p2 start if available
        try:
            if hasattr(self, "engine") and hasattr(self.engine, "compute_dual_panel_parameters"):
                p1_s, p2_s, *_ = self.engine.compute_dual_panel_parameters(wag)
                if p2_s and p2_s > 0:
                    seed = max(seed, float(p2_s) * max(3, min(sec_rounds // 2, 5)))
                    self.sec_base_stake = float(p2_s)
                elif p1_s and p1_s > 0:
                    self.sec_base_stake = float(p1_s)
        except Exception as e:
            logger.debug(f"P2 dual-panel seed note: {e}")
        if float(getattr(self, "sec_base_stake", 0.0) or 0.0) <= 0:
            self.sec_base_stake = unit
        self.sec_base_stake = self._cap_p2_unit(float(self.sec_base_stake))
        # Ensure generation budget is at least seed so P2 can fire without P1 wins
        cur_budget = float(getattr(self, "p2_generation_budget", 0.0) or 0.0)
        if cur_budget < seed:
            self.p2_generation_budget = round(seed, 2)
        # Clear sticky FAILED after bootstrap so panel can arm
        if getattr(self, "sec_state", "") == "FAILED":
            self.sec_state = "IDLE"
            self.sec_cooldown_rounds = 0
            self.sec_consecutive_hits = max(int(getattr(self, "sec_consecutive_hits", 0) or 0), 1)
        logger.info(
            f"🧬 [P2 Bootstrap:{reason}] budget={self.p2_generation_budget:.2f} "
            f"base_stake={self.sec_base_stake:.2f} state={self.sec_state} wagerable={wag:.2f}"
        )
        return {
            "p2_generation_budget": self.p2_generation_budget,
            "sec_base_stake": self.sec_base_stake,
            "sec_state": self.sec_state,
        }

    def maybe_topup_p2_from_profits(self) -> float:
        """When P2 budget is exhausted, reallocate a slice of session profit / vault headroom."""
        budget = float(getattr(self, "p2_generation_budget", 0.0) or 0.0)
        min_s = float(getattr(self, "min_stake", 1.0) or 1.0)
        if budget >= min_s * 3:
            return 0.0
        # Prefer session profit, else a thin slice of wagerable (not vault)
        try:
            sess = max(0.0, float(getattr(self.engine, "profit", 0.0) or 0.0))
        except Exception:
            sess = 0.0
        try:
            wag = float(self.get_wagerable_balance())
        except Exception:
            wag = 0.0
        need = max(min_s * 5, float(getattr(self, "sec_base_stake", min_s) or min_s) * 5)
        take = 0.0
        if sess > 0:
            take = min(need - budget, sess * 0.25)
        if take < min_s and wag > need * 2:
            take = min(need - budget, wag * 0.05)
        take = max(0.0, round(take, 2))
        if take >= min_s:
            self.p2_generation_budget = round(budget + take, 2)
            logger.info(f"🧬 [P2 Top-Up] +{take:.2f} → budget={self.p2_generation_budget:.2f} (depleted recovery)")
        return take

    def evaluate_session_limits_and_profit_retention(self, round_no: int, crash_val: float) -> bool:
        """
        Evaluates session profit and stop loss boundaries.
        When take-profit target is reached:
          1. Retains profit_retain_fraction (default 50%) of realized session profit,
             transferring it into self.reserved_profits_banked (protected from subsequent wagering).
          2. Updates total_realized_profit_locked and records last_profit_target_hit_amount.
          3. Sets self.is_profit_target_locked = True and self.engine.session_active = False.
          4. Halts all active primary Martingale sequence and secondary compounding states.
          5. Checks auto_roll_forward:
             - If True: calls recalibrate_session_with_available_returns() to automatically transition
               to the next session leg with available balance.
             - If False: locks the session and sends high-priority Telegram alert.
        When stop loss is reached:
          1. Sets self.is_stop_loss_locked = True and self.engine.session_active = False.
          2. Halts all wagering and alerts Telegram.
        Returns True if the session is locked (preventing further bet actions on this round).
        """
        p_target = float(getattr(self.engine, "profit_target", 50.0))
        s_loss = float(getattr(self.engine, "stop_loss", -100.0))
        session_profit = float(getattr(self.engine, "profit", 0.0))

        # Check Take-Profit Target
        if session_profit >= p_target and p_target > 0:
            if not self.is_profit_target_locked:
                retain_rate = float(getattr(self, "profit_retain_fraction", 0.50))
                banked_portion = round(max(0.0, session_profit * retain_rate), 2)
                banked_portion = self.bank_to_reserve(banked_portion, source="session_take_profit")
                self.total_realized_profit_locked = round(getattr(self, "total_realized_profit_locked", 0.0) + banked_portion, 2)
                self.last_profit_target_hit_amount = session_profit
                self.total_profit_retention_cycles = getattr(self, "total_profit_retention_cycles", 0) + 1
                self.is_profit_target_locked = True
                self.engine.session_active = False
                self.session_lock_reason = (
                    f"Take-Profit Target Hit (+{session_profit:.2f} KES >= +{p_target:.2f} KES). "
                    f"Retained {retain_rate*100:.0f}% (+{banked_portion:.2f} KES) in banked reserves."
                )

                # Safely terminate any in-flight sequences
                self.engine.active_bet_sequence = False
                self.engine.martingale_step = 0
                self.engine.martingale_start_stake = 0.0
                self.sec_state = "IDLE"
                self.sec_compound_step = 0
                self.sec_configured_multiplier = None
                self.last_signal = "STOP"
                self.last_stake = 0.0
                self.last_reason = self.session_lock_reason
                if getattr(self, "injector", None) is not None and (self.injector.is_active_sequence() or getattr(self.injector, "state", None) != InjectorState.IDLE):
                    logger.info("💉 [Injector] Take-profit reached & session locked. Resetting active injector sequence.")
                    self.injector.reset_on_primary_cycle_complete(won=True)

                cur_bal = self.dry_run_balance if self.dry_run else (self.current_balance or 0.0)
                open_bal = self.dry_run_opening_balance if self.dry_run else (self.opening_balance or cur_bal)
                total_equity = cur_bal  # vault is subset of ledger

                logger.info(
                    f"🎉 [PROFIT TARGET HIT & LOCKED] Round #{round_no}: Profit={session_profit:+.2f} KES (Target={p_target:.2f} KES) | "
                    f"Banked {retain_rate*100:.0f}%={banked_portion:.2f} KES (Total Banked Reserves: {self.reserved_profits_banked:.2f} KES) | "
                    f"Active Bankroll={cur_bal:.2f} KES | Total Equity={total_equity:.2f} KES"
                )

                if self.auto_roll_forward:
                    logger.info("⚡ [Auto Roll-Forward Active] Automatically recalibrating parameters for next session leg...")
                    recal_msg = self.recalibrate_session_with_available_returns(round_no=round_no)
                    alert_msg = (
                        f"🏆 *PROFIT TARGET HIT & AUTO-RECALIBRATED* 🏆\n\n"
                        f"• Round: *#{round_no}* crashed at *{crash_val:.2f}x*\n"
                        f"• Session Profit Realized: `+{session_profit:.2f} KES` (Target: `{p_target:.2f} KES`)\n"
                        f"• 🔒 *Secured Vault Retention:* `+{banked_portion:.2f} KES` (`{retain_rate*100:.0f}%` banked)\n"
                        f"• 🏦 *Cumulative Banked Reserves:* `+{self.reserved_profits_banked:.2f} KES`\n"
                        f"• 💎 *Total Account Equity:* `{total_equity:.2f} KES`\n"
                        f"• 💰 *Working Bankroll for Next Leg:* `{cur_bal:.2f} KES`\n\n"
                        f"{recal_msg}"
                    )
                    self._safe_create_task(self.send_telegram_alert(alert_msg, is_automatic=True))
                    return False
                else:
                    self.save_status([])
                    alert_msg = (
                        f"🎯 *TAKE-PROFIT TARGET HIT: SESSION LOCKED* 🎯\n\n"
                        f"• Round: *#{round_no}* crashed at *{crash_val:.2f}x*\n"
                        f"• Session Profit Realized: `+{session_profit:.2f} KES` (Target: `{p_target:.2f} KES`)\n"
                        f"• 🔒 *Secured Vault Retention:* `+{banked_portion:.2f} KES` (`{retain_rate*100:.0f}%` retained)\n"
                        f"• 🏦 *Cumulative Banked Reserves:* `+{self.reserved_profits_banked:.2f} KES`\n"
                        f"• 💎 *Total Account Equity:* `{total_equity:.2f} KES` (Opening: `{open_bal:.2f} KES`)\n"
                        f"• 💰 *Available Working Returns:* `{cur_bal:.2f} KES`\n\n"
                        f"🛡️ *Wagering Protection:* Session is now **LOCKED**. No further bets will be placed on either panel.\n\n"
                        f"💡 *Next Steps:*\n"
                        f"  • Send `/resume` or `/recalibrate` to start the next leg with available returns (`{cur_bal:.2f} KES`).\n"
                        f"  • Send `/set_profit <target>` to configure a new target.\n"
                        f"  • Send `/auto_roll on` if you want future legs to roll forward automatically."
                    )
                    self._safe_create_task(self.send_telegram_alert(alert_msg, is_automatic=True))
                    return True
            return True

        # Check Stop-Loss Limit
        # For maximum survival, do not abort an active sequence mid-flight if sequence is within depth M and solvent
        is_seq_active = getattr(self.engine, "active_bet_sequence", False)
        if not is_seq_active and session_profit <= s_loss and s_loss < 0:
            if not self.is_stop_loss_locked:
                self.is_stop_loss_locked = True
                self.engine.session_active = False
                self.session_lock_reason = (
                    f"Stop-Loss Limit Reached ({session_profit:.2f} KES <= {s_loss:.2f} KES). Wagering suspended."
                )

                # Safely terminate any in-flight sequences
                self.engine.active_bet_sequence = False
                self.engine.martingale_step = 0
                self.engine.martingale_start_stake = 0.0
                self.sec_state = "IDLE"
                self.sec_compound_step = 0
                self.sec_configured_multiplier = None
                self.last_signal = "STOP"
                self.last_stake = 0.0
                self.last_reason = self.session_lock_reason
                if getattr(self, "injector", None) is not None and (self.injector.is_active_sequence() or getattr(self.injector, "state", None) != InjectorState.IDLE):
                    logger.warning("💉 [Injector] Stop-loss reached & session locked. Aborting orphaned injector sequence.")
                    self.injector.abort_sequence("session_locked_by_stop_loss")

                cur_bal = self.dry_run_balance if self.dry_run else (self.current_balance or 0.0)
                open_bal = self.dry_run_opening_balance if self.dry_run else (self.opening_balance or cur_bal)
                total_equity = cur_bal  # vault is subset of ledger

                logger.warning(
                    f"🛑 [STOP-LOSS HIT & LOCKED] Round #{round_no}: Profit={session_profit:+.2f} KES (StopLoss={s_loss:.2f} KES) | "
                    f"Active Bankroll={cur_bal:.2f} KES | Total Equity={total_equity:.2f} KES"
                )

                self.save_status([])
                alert_msg = (
                    f"🛑 *STOP-LOSS LIMIT HIT: SESSION LOCKED* 🛑\n\n"
                    f"• Round: *#{round_no}* crashed at *{crash_val:.2f}x*\n"
                    f"• Session Loss: `{session_profit:.2f} KES` (Stop Loss Limit: `{s_loss:.2f} KES`)\n"
                    f"• 💰 *Remaining Bankroll:* `{cur_bal:.2f} KES` (Opening: `{open_bal:.2f} KES`)\n"
                    f"• 🏦 *Banked Profit Reserves Intact:* `+{self.reserved_profits_banked:.2f} KES`\n"
                    f"• 💎 *Total Account Equity:* `{total_equity:.2f} KES`\n\n"
                    f"🛡️ *Capital Defense:* Session is **LOCKED**. All wagering has been suspended to prevent catastrophic drawdown.\n\n"
                    f"💡 *Action:* Send `/resume` or `/recalibrate` to recalibrate staking on remaining bankroll, or `/dryrun on` to switch to virtual testing."
                )
                self._safe_create_task(self.send_telegram_alert(alert_msg, is_automatic=True))
                return True
            return True

        return False


    def record_p1_sequence_pnl(self, net_pnl: float) -> None:
        """Track completed P1 sequence net PnL for live Kelly edge blend."""
        try:
            window = int(getattr(self, "kelly_pf_window", 50) or 50)
            arr = getattr(self, "_kelly_seq_pnl_window", None)
            if arr is None:
                self._kelly_seq_pnl_window = []
                arr = self._kelly_seq_pnl_window
            arr.append(float(net_pnl or 0.0))
            if len(arr) > max(10, window):
                del arr[: len(arr) - window]
        except Exception:
            pass

    def _estimate_sequence_edge(self) -> float:
        """
        Conservative turnover-edge estimate for sequence-level Kelly.
        Prior from leak-proof OOS (~0.04). Optional blend with live sequence PnL.
        Never uses rolling hit-rate (poorly calibrated).
        """
        prior = float(getattr(self, "kelly_edge_prior", 0.04) or 0.04)
        cap = float(getattr(self, "kelly_edge_cap", 0.10) or 0.10)
        source = str(getattr(self, "kelly_edge_source", "blend") or "blend").lower()
        live = prior
        arr = list(getattr(self, "_kelly_seq_pnl_window", []) or [])
        if len(arr) >= 8:
            # Proxy: mean sequence PnL / typical sequence wager (~2-4 units on wins early)
            mean_pnl = sum(arr) / len(arr)
            # Normalize roughly by base unit exposure scale
            unit = max(1.0, float(getattr(self, "start_bet_amount", 1.0) or 1.0))
            # Assume ~3 units average exposure per sequence attempt
            live = mean_pnl / max(unit * 3.0, 1.0)
            live = max(-0.05, min(cap, live))
        if source == "prior":
            e = prior
        elif source == "live_pf":
            e = live if len(arr) >= 8 else prior
        else:  # blend
            w = float(getattr(self, "kelly_blend_prior_weight", 20.0) or 20.0)
            n = float(len(arr))
            e = (w * prior + n * live) / max(w + n, 1.0)
        return float(max(0.0, min(cap, e)))

    def _kelly_p1_unit(
        self,
        wagerable: float,
        base_unit: float,
        M: int,
        max_units: int = 32,
    ) -> Dict[str, float]:
        """
        Fractional Kelly for P1 sequence *unit* only.
        Hard-capped by ladder coverage so a full M-step martingale remains fundable.
        Returns unit and diagnostics; never used mid-ladder.
        """
        W = max(0.0, float(wagerable or 0.0))
        base = max(float(getattr(self, "kelly_min_unit", 1.0) or 1.0), float(base_unit or 1.0))
        M = max(4, int(M or 10))
        ladder_mult = float((2 ** M) - 1)
        coverage = float(getattr(self, "kelly_ladder_coverage", 0.92) or 0.92)
        coverage = min(1.0, max(0.75, coverage))

        if not bool(getattr(self, "kelly_enabled", True)):
            # Ladder-only unit
            max_by_ladder = max(base, (W * coverage) / ladder_mult) if ladder_mult > 0 else base
            unit = min(base * max_units, max(base, math.floor(max_by_ladder / base) * base)) if W > 0 else base
            unit = max(base, min(unit, base * max_units))
            while unit > base and unit * ladder_mult > W * coverage:
                unit = max(base, unit - base)
            return {"unit": float(unit), "edge": 0.0, "f_star": 0.0, "kelly_raw": 0.0, "ladder_cap": float(max_by_ladder if W > 0 else base)}

        edge = self._estimate_sequence_edge()
        fk = float(getattr(self, "kelly_fraction", 0.25) or 0.25)
        fk = min(0.50, max(0.10, fk))
        # f* ≈ fk * edge on bankroll; stake unit = f* * W (sequence capital share)
        f_star = fk * edge
        kelly_raw = f_star * W
        # Convert continuous kelly capital into discrete base_unit multiples
        if kelly_raw < base:
            unit_k = base
        else:
            n = max(1, int(math.floor(kelly_raw / base)))
            n = min(int(max_units), n)
            unit_k = base * float(n)

        max_by_ladder = (W * coverage) / ladder_mult if ladder_mult > 0 else base
        unit = min(unit_k, max(base, math.floor(max_by_ladder / base) * base if max_by_ladder >= base else base))
        unit = max(base, unit)
        while unit > base and unit * ladder_mult > W * coverage + 1e-9:
            unit = max(base, unit - base)
        # If cannot fund even 1 unit ladder, keep unit=base and let compressed-M path handle
        return {
            "unit": float(round(unit, 2)),
            "edge": float(round(edge, 5)),
            "f_star": float(round(f_star, 5)),
            "kelly_raw": float(round(kelly_raw, 2)),
            "ladder_cap": float(round(max_by_ladder, 2)),
        }


    def get_scaled_parameters(self, balance: float) -> Dict[str, Any]:
        """
        Calibration for dry-run and live.

        auto_scale ON + Kelly ON:
          unit = min(fractional_kelly(wagerable, edge), ladder_max_unit)
          → steady growth only when capital AND estimated edge support it.
        auto_scale OFF:
          unit locked to config base_stake.
        M stays paired to hist_max_cold - T (prefer full 15-cold cover).
        """
        # Prefer wagerable (vault ring-fenced) when available
        try:
            wag = float(self.get_wagerable_balance()) if hasattr(self, "get_wagerable_balance") else float(balance or 0.0)
        except Exception:
            wag = float(balance or 0.0)
        bal = float(balance) if balance is not None and balance > 0 else max(wag, 2500.0)
        if wag <= 0:
            wag = bal

        hist = 15
        min_t, max_t = 4, 7
        try:
            hist = int(getattr(self.engine, "hist_max_cold_streak", 15) or 15)
            min_t = int(getattr(self.engine, "min_T", 2) or 4)
            max_t = int(getattr(self.engine, "max_T", 7) or 7)
        except Exception:
            pass
        hist = max(12, min(20, hist))

        base_T = max(min_t, min(max_t, 5))
        base_M = max(6, hist - base_T)
        _bot_cfg = self.config.get("bot") if isinstance(self.config.get("bot"), dict) else {}
        _strat_cfg = self.config.get("strategy") if isinstance(self.config.get("strategy"), dict) else {}
        base_unit = float(
            _strat_cfg.get("base_stake")
            or _bot_cfg.get("start_bet_amount")
            or getattr(self, "min_stake", 1.0)
            or 1.0
        )
        base_unit = max(float(getattr(self, "kelly_min_unit", 1.0) or 1.0), base_unit)
        auto_scale = bool(getattr(self, "auto_scale_stake", True))
        max_units = int(getattr(self, "auto_scale_max_units", 20) or 20)
        ref_p1 = float((2 ** base_M) - 1)
        ref_full = float(getattr(self, "auto_scale_reference", 0.0) or 0.0)
        if ref_full <= 0:
            ref_full = float(ref_p1 + 150.0 + 254.0 + 254.0)

        kelly_meta = {"edge": 0.0, "f_star": 0.0, "kelly_raw": 0.0, "ladder_cap": 0.0}
        if not auto_scale:
            N = 1
            start_stake = base_unit
        else:
            # Sequence-level fractional Kelly on wagerable, hard-capped by ladder
            k = self._kelly_p1_unit(wag, base_unit, base_M, max_units=max_units)
            kelly_meta = k
            start_stake = float(k["unit"])
            N = max(1, int(round(start_stake / base_unit)))
            # Also respect legacy pack reference as an additional soft ceiling
            if ref_full > 0 and wag >= ref_full:
                n_pack = max(1, min(max_units, int(math.floor(wag / ref_full))))
                N = min(N, n_pack)
                start_stake = base_unit * float(N)
            # Final ladder fit on wagerable
            while N > 1 and start_stake * ((2 ** base_M) - 1) > wag * float(getattr(self, "kelly_ladder_coverage", 0.92) or 0.92):
                N -= 1
                start_stake = base_unit * float(N)

        max_start_cfg = float(getattr(self, "auto_scale_max_start", 0.0) or 0.0)
        if max_start_cfg > 0:
            start_stake = min(start_stake, max_start_cfg)
            N = max(1, int(round(start_stake / base_unit)))
        if not auto_scale:
            cfg_max = float(getattr(self, "max_start_stake", start_stake) or start_stake)
            if cfg_max > 0:
                start_stake = min(start_stake, cfg_max)

        max_seq_cost = start_stake * ((2 ** base_M) - 1)
        # Compressed M only if even unit=base cannot fund policy M
        if wag < max_seq_cost and start_stake <= base_unit + 1e-9:
            while base_M > 4 and start_stake * ((2 ** base_M) - 1) > wag * 0.90:
                base_M -= 1
            max_seq_cost = start_stake * ((2 ** base_M) - 1)

        p1_full = base_unit * ((2 ** max(6, hist - base_T)) - 1)
        if auto_scale and N > 1:
            tier_name = f"KELLY-SCALE N={N} e={kelly_meta.get('edge', 0):.3f}"
        elif wag >= p1_full:
            tier_name = "P1 FULL (N=1)" if auto_scale else "MANUAL LOCK"
        else:
            tier_name = f"COMPRESSED M={base_M}"

        safety_buffer = max(0.0, wag - max_seq_cost)
        profit_target = round(max(20.0, bal * 0.50), 2)
        stop_loss = -round(max(max_seq_cost, min(bal * 0.40, max(10.0, bal - 50.0))), 2)
        max_start_stake = start_stake
        if max_start_cfg > 0:
            max_start_stake = min(max_start_stake, max_start_cfg)

        return {
            "balance": bal,
            "wagerable": float(wag),
            "scale_factor": float(N),
            "start_stake": float(start_stake),
            "min_stake": 1.0,
            "max_start_stake": float(max_start_stake),
            "max_scaled_stake": float(max_start_stake),
            "max_bet_amount": float(max(1024.0, start_stake * ((2 ** base_M) - 1))),
            "base_T": int(base_T),
            "base_M": int(base_M),
            "total_immunity": int(base_T + base_M),
            "max_seq_cost": float(max_seq_cost),
            "safety_buffer": float(safety_buffer),
            "profit_target": float(profit_target),
            "stop_loss": float(stop_loss),
            "bare_min_balance": 50.0 if bal < 1250 else 100.0,
            "base_capital_unit": float(64.0 * N),
            "tier_name": tier_name,
            "auto_scale": auto_scale,
            "scale_N": int(N),
            "kelly_edge": float(kelly_meta.get("edge", 0.0) or 0.0),
            "kelly_f_star": float(kelly_meta.get("f_star", 0.0) or 0.0),
            "kelly_raw": float(kelly_meta.get("kelly_raw", 0.0) or 0.0),
        }


    def _rebaseline_ledger_invariant(self, reason: str = "") -> None:
        """
        Make (balance - opening_balance) == engine.profit hold exactly.
        Used after status restore / startup autocal so drift is not a false alarm.
        Does not change wagerable balance or vault.
        """
        try:
            profit = float(getattr(self.engine, "profit", 0.0) or 0.0)
        except Exception:
            profit = 0.0
        if bool(getattr(self, "dry_run", False)):
            bal = float(getattr(self, "dry_run_balance", 0.0) or 0.0)
            opening = round(bal - profit, 2)
            self.dry_run_opening_balance = opening
            self.opening_balance = opening
        else:
            bal = float(
                getattr(self, "current_balance", None)
                if getattr(self, "current_balance", None) is not None
                else (getattr(self, "real_balance", None) or 0.0)
            )
            opening = round(bal - profit, 2)
            self.opening_balance = opening
            if getattr(self, "real_opening_balance", None) is not None:
                # Keep real_opening_balance as true cash open; only session opening tracks profit
                pass
        try:
            if hasattr(self.engine, "initial_session_balance"):
                self.engine.initial_session_balance = float(
                    self.dry_run_opening_balance if self.dry_run else (self.opening_balance or bal)
                )
        except Exception:
            pass
        logger.info(
            f"📐 [Ledger Rebaseline] reason={reason or 'n/a'} "
            f"bal={bal:.2f} profit={profit:.2f} opening={opening:.2f}"
        )

    def apply_scaled_calibration(
        self,
        balance: float,
        persist_config: bool = True,
        is_master_reset: bool = False,
        source: str = "AUTO"
    ) -> Dict[str, Any]:
        """
        Applies scaled calibration settings across BettingManager and AGMEngine,
        ensuring complete mathematical synchronization with the current bankroll.
        """
        p = self.get_scaled_parameters(balance)
        # Hard safety: never lock strategy into unfireable T (> max_T)
        try:
            max_t = int(getattr(self.engine, "max_T", 8) or 8)
            min_t = int(getattr(self.engine, "min_T", 2) or 5)
        except Exception:
            max_t, min_t = 8, 5
        p["base_T"] = max(min_t, min(max_t, int(p.get("base_T", 7))))
        p["total_immunity"] = int(p["base_T"] + p["base_M"])

        # 1. Update Manager Parameters
        self.start_bet_amount = p["start_stake"]
        self.min_stake = p["min_stake"]
        self.max_start_stake = p["max_start_stake"]
        # Never re-clamp auto-scale to a tiny config ceiling (e.g. 2.0) after calibration
        _cap = float(p["max_start_stake"])
        if bool(getattr(self, "auto_scale_stake", True)):
            _cap = max(_cap, float(p.get("start_stake", 1.0) or 1.0), 50.0)
        self.max_start_stake_cap = _cap
        self.max_scaled_stake = p["max_scaled_stake"]
        self.max_bet_amount = p["max_bet_amount"]
        self.daily_profit_target = p["profit_target"]
        self.max_daily_loss = p["stop_loss"]
        self.bare_min_balance = p["bare_min_balance"]
        self.base_capital_unit = p["base_capital_unit"]
        self.sec_base_stake = p["start_stake"]
        self.sec_current_stake = p["start_stake"]

        # 2. Update AGMEngine Strategy Parameters
        self.engine.base_stake = p["start_stake"]
        self.engine.base_unit = p["start_stake"]
        self.engine.min_stake = p["min_stake"]
        self.engine.base_T = p["base_T"]
        self.engine.current_T = p["base_T"]
        self.engine.base_M = p["base_M"]
        self.engine.current_M = p["base_M"]
        # If T was previously locked at an unfireable value, clear the lock so adapt() can run
        if int(p["base_T"]) <= int(getattr(self.engine, "max_T", 8)) and getattr(self.engine, "adjuster_locked", False):
            # Keep explicit user lock from config; only auto-clear pathological lock from bad calibration
            if int(getattr(self.engine, "base_T", 0) or 0) >= 10 or int(p["base_T"]) <= 8:
                # Prefer config truth
                cfg_lock = bool((self.config.get("strategy") or {}).get("adjuster_locked", False))
                self.engine.adjuster_locked = cfg_lock
        self.engine.profit_target = p["profit_target"]
        self.engine.stop_loss = p["stop_loss"]
        self.engine.max_start_stake_cap = p["max_start_stake"]
        self.engine.max_scaled_stake = p["max_scaled_stake"]
        self.engine.bare_min_balance = p["bare_min_balance"]
        self.engine.base_capital_unit = p["base_capital_unit"]
        self.engine.stake_multiplier_override = 1.0

        # Synchronize tripling state, step counters, and growth anchors across Manager & AGMEngine
        # This guarantees that calibration's scale_factor overrides the engine's tripling mechanism and prevents double scaling
        self.tripling_anchor_balance = p["balance"]
        self.tripling_count = 0
        self.tripling_step_counter = 0
        if hasattr(self.engine, "tripling_anchor_balance"):
            self.engine.tripling_anchor_balance = p["balance"]
        if hasattr(self.engine, "tripling_count"):
            self.engine.tripling_count = 0
        if hasattr(self.engine, "initial_session_balance"):
            self.engine.initial_session_balance = p["balance"]

        if is_master_reset:
            self.engine.profit = 0.0
            self.engine.gross_loss = 0.0
            self.engine.session_active = True
            self.engine.active_bet_sequence = False
            self.engine.martingale_step = 0
            self.engine.martingale_start_stake = 0.0
            self.sec_state = "IDLE"
            self.sec_compound_step = 0
            self.sec_loss_cooldown = 0
            self.is_profit_target_locked = False
            self.is_stop_loss_locked = False
            self.session_lock_reason = ""
            self._drawdown_alert_active = False
            self.reserved_profits_banked = 0.0
            self.chaos_enabled = True
            self.soft_double_enabled = True
            self.soft_double_min_step = 4
            self.soft_double_multiplier = 0.70
            if hasattr(self, "cold_monitor") and self.cold_monitor:
                self.cold_monitor.enabled = True
            if getattr(self, "injector", None) is not None:
                try:
                    self.injector.abort_sequence("master_reset")
                    self.injector.reset_on_primary_cycle_complete(won=False)
                    self._sync_injector_balance()
                except Exception as e:
                    logger.debug(f"💉 [Injector] Master reset injector note: {e}")

        # 3. Update internal config dict
        if "bot" not in self.config or not isinstance(self.config["bot"], dict):
            self.config["bot"] = {}
        self.config["bot"]["start_bet_amount"] = p["start_stake"]
        self.config["bot"]["min_stake"] = p["min_stake"]
        self.config["bot"]["max_start_stake"] = p["max_start_stake"]
        self.config["bot"]["max_scaled_stake"] = p["max_scaled_stake"]
        self.config["bot"]["max_bet_amount"] = p["max_bet_amount"]
        self.config["bot"]["daily_profit_target"] = p["profit_target"]
        self.config["bot"]["max_daily_loss"] = p["stop_loss"]
        self.config["bot"]["bare_min_balance"] = p["bare_min_balance"]
        self.config["bot"]["base_capital_unit"] = p["base_capital_unit"]

        if "strategy" not in self.config or not isinstance(self.config["strategy"], dict):
            self.config["strategy"] = {}
        self.config["strategy"]["T"] = p["base_T"]
        self.config["strategy"]["M"] = p["base_M"]
        self.config["strategy"]["base_stake"] = p["start_stake"]
        self.config["strategy"]["profit_target"] = p["profit_target"]
        self.config["strategy"]["stop_loss"] = p["stop_loss"]

        if is_master_reset:
            if "chaos" not in self.config or not isinstance(self.config["chaos"], dict):
                self.config["chaos"] = {}
            self.config["chaos"]["enabled"] = True
            self.config["chaos"]["soft_double_enabled"] = True
            self.config["chaos"]["soft_double_min_step"] = 4
            self.config["chaos"]["soft_double_multiplier"] = 0.70

            if "cold_monitor" not in self.config or not isinstance(self.config["cold_monitor"], dict):
                self.config["cold_monitor"] = {}
            self.config["cold_monitor"]["enabled"] = True

        if persist_config:
            self.save_config_file()
            self.save_status([])

        logger.info(
            f"⚙️ [DYNAMIC CALIBRATION APPLIED ({source})] Balance={p['balance']:.2f} KES | Tier={p['tier_name']} | "
            f"StartStake={p['start_stake']:.2f} KES (Max={p['max_start_stake']:.2f} KES) | "
            f"T={p['base_T']}, M={p['base_M']} (Immunity={p['total_immunity']} rounds, MaxCost={p['max_seq_cost']:.2f} KES) | "
            f"ProfitTarget=+{p['profit_target']:.2f} KES, StopLoss={p['stop_loss']:.2f} KES"
        )
        return p

    def recalibrate_session_with_available_returns(self, round_no: int = 0) -> str:
        """
        Recalibrates the system to start a fresh session leg sized intelligently on available returns
        while preserving all previously banked profit reserves in self.reserved_profits_banked.
        1. Determines available returns (cur_bal).
        2. Resets session profit counter (self.engine.profit = 0.0, gross_loss = 0.0).
        3. Re-anchors opening balance and capital scale.
        4. Dynamically recomputes dual-panel staking parameters (P1 base unit, P2 stake, M depth).
        5. Dynamically updates dynamic stop-loss with solvency headroom.
        6. Clears all session lock barriers and re-engages normal betting.
        """
        cur_bal = self.current_balance if self.current_balance is not None else (self.dry_run_balance if self.dry_run else 2500.0)
        
        # 1. Reset session counters
        self.engine.profit = 0.0
        self.engine.gross_loss = 0.0
        self.engine.session_active = True
        self.is_profit_target_locked = False
        self.is_stop_loss_locked = False
        self.session_lock_reason = ""
        self.engine.active_bet_sequence = False
        self.engine.martingale_step = 0
        self.engine.martingale_start_stake = 0.0
        self.sec_state = "IDLE"
        self.sec_compound_step = 0
        self.sec_configured_multiplier = None

        # Reset injector to clear any stale state from a locked session
        if getattr(self, "injector", None) is not None:
            try:
                self.injector.abort_sequence("session_recalibrated")
                self.injector.reset_on_primary_cycle_complete(won=False)
                self._sync_injector_balance()
            except Exception as e:
                logger.debug(f"💉 [Injector] Recalibration reset note: {e}")

        # 2. Re-anchor opening balance baseline to current available returns
        if self.dry_run:
            self.dry_run_balance = cur_bal
            self.dry_run_opening_balance = cur_bal
            self.opening_balance = cur_bal
            self.current_balance = cur_bal
            self.authoritative_balance = cur_bal
        else:
            self.real_balance = cur_bal
            self.real_opening_balance = cur_bal
            self.opening_balance = cur_bal
            self.current_balance = cur_bal
            self.authoritative_balance = cur_bal
        
        self.engine.initial_session_balance = cur_bal
        self.engine.current_balance = cur_bal
        self.tripling_anchor_balance = cur_bal
        self._peak_balance = max(getattr(self, "_peak_balance", cur_bal), cur_bal)

        # 3. Apply scaled dynamic calibration
        p = self.apply_scaled_calibration(cur_bal, persist_config=True, is_master_reset=False, source="RECALIBRATE")

        self.last_signal = "WAIT"
        self.last_stake = 0.0
        self.last_reason = f"Session recalibrated on available returns ({cur_bal:.2f} KES). Banked vault: {self.reserved_profits_banked:.2f} KES."

        summary_text = (
            f"🔄 *INTELLIGENT RECALIBRATION COMPLETE* 🔄\n\n"
            f"• *Working Bankroll:* `{cur_bal:.2f} KES`\n"
            f"• *Capital Tier:* *{p['tier_name']}*\n"
            f"• *Banked Profit Reserves (Protected):* `+{self.reserved_profits_banked:.2f} KES`\n"
            f"• *Total Account Equity:* `{cur_bal:.2f} KES` (vault ring-fenced `{self.reserved_profits_banked:.2f}`)\n"
            f"• *Session Profit Counter:* Reset to `0.00 KES`\n\n"
            f"⚙️ *Recalibrated Parameters:*\n"
            f"  • Starting Stake (Base Unit): `{self.engine.base_unit:.2f} KES` (Max Ceiling: `{self.max_start_stake:.2f} KES`)\n"
            f"  • Secondary Base Stake: `{self.sec_base_stake:.2f} KES`\n"
            f"  • Trigger Threshold T: `T = {self.engine.current_T}`\n"
            f"  • Maximum Martingale Depth M: `M = {self.engine.current_M}` steps\n"
            f"  • Total Cold Streak Immunity: 🛡️ *{p['total_immunity']} CONSECUTIVE ROUNDS* (`T={self.engine.current_T} + M={self.engine.current_M}`)\n"
            f"  • Effective Dynamic Stop-Loss: `{self.engine.stop_loss:.2f} KES`\n"
            f"  • Session Profit Target: `+{self.engine.profit_target:.2f} KES`\n"
            f"  • Session Lock: 🟢 *UNLOCKED (Normal Active)*\n\n"
            f"🚀 *System is primed and ready to trade with available returns!*"
        )
        return summary_text

    def master_reset_bulletproof(self, target_balance: Optional[float] = None) -> str:
        """
        Executes a Master Reset to return the system to full bulletproof default configuration,
        recalibrating dynamically based on the current scraped live balance or specified target balance:
        - Starting Capital: 2500.0 KES (dry run and advised starting balance) or live scraped balance
        - Dynamic scaling: Automatically scales settings based on ratio of real balance to recommended balance (2500 KES)
        - For balance < 1250 KES (half recommended): Assigned default standard values with low-balance survival M/T
        - For balance >= 7500 KES (3x recommended): Doubles starting stake (to 2 KES) and max stake (to 4 KES)
        - Restores all bulletproof protections: Soft-doubling, ColdPreHitMonitor, Chaos step classifier
        - Resets all session locks, active sequences, tripling steps, and banked profit counters.
        - Persists full default config file to config_enhanced.yaml.
        """
        if target_balance is not None and target_balance > 0:
            bal = float(target_balance)
        else:
            if not self.dry_run and self.real_balance is not None and self.real_balance > 0:
                bal = float(self.real_balance)
            else:
                bal = float(self.dry_run_balance if self.dry_run_balance > 0 else 2500.0)

        # 1. Reset balances
        if self.dry_run:
            self.dry_run_balance = bal
            self.dry_run_opening_balance = bal
        else:
            self.real_balance = bal
            self.real_opening_balance = bal
        self.opening_balance = bal
        self.current_balance = bal
        self.authoritative_balance = bal
        self._peak_balance = bal

        # 2. Apply scaled dynamic calibration and persist to config
        p = self.apply_scaled_calibration(bal, persist_config=True, is_master_reset=True, source="MASTER_RESET")

        report = (
            f"🛡️ *MASTER RESET COMPLETE — DYNAMIC BULLETPROOF PROFILE ACTIVE* 🛡️\n\n"
            f"• *Working Capital Baseline:* `{bal:.2f} KES`\n"
            f"• *Capital Tier:* *{p['tier_name']}*\n"
            f"• *Starting Stake (Base Unit):* `{p['start_stake']:.2f} KES` (Hard Floor: `{p['min_stake']:.2f} KES`)\n"
            f"• *Max Starting Stake Ceiling:* `{p['max_start_stake']:.2f} KES`\n"
            f"• *Max Scaled Stake Cap:* `{p['max_scaled_stake']:.2f} KES`\n"
            f"• *Primary Cold Threshold T:* `T = {p['base_T']}` (< 2.00x cold rounds before entry)\n"
            f"• *Martingale Depth M:* `M = {p['base_M']}` steps (Max Sequence Cost: `{p['max_seq_cost']:.2f} KES`)\n"
            f"• *Total Cold Streak Immunity:* 🛡️ *{p['total_immunity']} CONSECUTIVE ROUNDS* (`T={p['base_T']} + M={p['base_M']}`)\n"
            f"• *Safety Buffer Capital:* `{p['safety_buffer']:.2f} KES` unencumbered reserve\n\n"
            f"🎯 *Targets & Safety Guards:*\n"
            f"  • *Session Profit Target:* `+{p['profit_target']:.2f} KES` (+50.0% bankroll growth milestone)\n"
            f"  • *Session Stop-Loss:* `{p['stop_loss']:.2f} KES` (Defensive risk preservation limit)\n"
            f"  • *Bare Min Reserve Floor:* `{p['bare_min_balance']:.2f} KES`\n"
            f"  • *Defensive Soft-Doubling:* 🟢 *Active* (Step ≥ 4, multiplier 0.70x)\n"
            f"  • *Cold Pre-Hit Intelligence Monitor:* 🟢 *Active & Guarding Trajectories*\n"
            f"  • *Chaos Step Classifier:* 🟢 *Active*\n"
            f"  • *Session State:* 🟢 *UNLOCKED & READY*\n\n"
            f"💡 *All parameters have been synced to `config_enhanced.yaml` and live engine memory.*"
        )
        return report

    # =========================================================================
    #  HARMONIC INTELLIGENCE & CAPITAL RISK AUTHORITY INTEGRATION HELPERS
    # =========================================================================

    def _get_authoritative_balance(self) -> float:
        """Returns the canonical authoritative balance across live or dry-run modes."""
        if self.dry_run:
            return float(self.dry_run_balance or 0.0)
        return float(self.authoritative_balance if self.authoritative_balance is not None else (self.current_balance or self.real_balance or 1000.0))

    def _get_peak_balance(self, current_bal: float = 0.0) -> float:
        """Returns the session peak balance."""
        if self.dry_run:
            peak = getattr(self, "dry_run_peak_balance", current_bal) or current_bal
        else:
            peak = getattr(self, "_peak_balance", current_bal) or current_bal
        return max(float(peak), float(current_bal))

    def _get_drawdown_pct(self, current_bal: float, peak_bal: float) -> float:
        """Computes current drawdown fraction relative to peak balance."""
        if peak_bal <= 0.0:
            return 0.0
        return max(0.0, (peak_bal - current_bal) / peak_bal)

    def _safe_hazard_evaluation(self, primary_step: int = 0) -> dict:
        """Central Sequence Hazard Engine evaluator for both Primary and Secondary channels."""
        if not getattr(self, "hazard_engine", None):
            return {
                "hazard_level": "NORMAL",
                "prob_sequence_failure": 0.0,
                "capital_coverage_ratio": 999.0,
                "recommended_action": "CONTINUE",
            }
        try:
            curr_bank = self._get_authoritative_balance()
            base_u = float(getattr(self.engine, "base_unit", 1.0))
            max_m = int(getattr(self.engine, "current_M", 8))
            t_val = int(getattr(self.engine, "current_T", 8))
            streak_val = int(getattr(self.engine, "current_streak", 0))
            return self.hazard_engine.compute_hazard(
                current_step=primary_step,
                current_streak=streak_val,
                bankroll=curr_bank,
                base_unit=base_u,
                max_allowed_steps=max_m,
                target_T=t_val,
            )
        except Exception as hz_err:
            logger.debug(f"[Harmonic Hazard] Evaluation note: {hz_err}")
            return {
                "hazard_level": "NORMAL",
                "prob_sequence_failure": 0.0,
                "capital_coverage_ratio": 999.0,
                "recommended_action": "CONTINUE",
            }

    def _safe_iid_state(self, ended_streak_len: int = 0) -> dict:
        """Normalizes IID streak evidence output into the common risk schema."""
        if not getattr(self, "iid_engine", None):
            return {"state": "NORMAL", "evidence": 0.0, "severity": "NORMAL"}
        try:
            if hasattr(self, "_latest_iid_state") and self._latest_iid_state:
                return dict(self._latest_iid_state)
            if ended_streak_len >= 5:
                eval_res = self.iid_engine.evaluate_cold_streak(ended_streak_len)
                severity = str(eval_res.get("severity", "NORMAL")).upper()
                return {
                    "state": severity,
                    "evidence": float(eval_res.get("evidence", 0.0) or 0.0),
                    "severity": severity,
                }
        except Exception as iid_err:
            logger.debug(f"[Harmonic IID] State extraction note: {iid_err}")
        return {"state": "NORMAL", "evidence": 0.0, "severity": "NORMAL"}

    def _safe_trajectory_state(self, balance: float) -> dict:
        """Normalizes CapitalTrajectoryAnalyzer output into the common risk schema."""
        if not getattr(self, "trajectory_analyzer", None):
            return {"state": "NORMAL", "risk_score": 0.0}
        try:
            if hasattr(self, "_latest_trajectory_state") and self._latest_trajectory_state:
                return dict(self._latest_trajectory_state)
            diag = getattr(self.trajectory_analyzer, "last_diagnostics", None)
            if isinstance(diag, dict):
                res = dict(diag)
                res_risk = float(res.get("risk_score", res.get("trajectory_risk", 0.0)) or 0.0)
                res_state = str(res.get("state", res.get("regime", res.get("zone", "NORMAL")))).upper()
                return {"state": res_state, "risk_score": res_risk}
        except Exception as tr_err:
            logger.debug(f"[Harmonic Trajectory] State extraction note: {tr_err}")
        return {"state": "NORMAL", "risk_score": 0.0}

    def _lock_sequence_contract(self):
        """
        Freeze the risk contract at the moment a new primary sequence begins.
        T and M may be recalculated for the NEXT sequence, but the currently
        active sequence receives an immutable maximum depth.
        """
        if not getattr(self.engine, "active_bet_sequence", False):
            return
        if self._sequence_M_contract is None:
            self._sequence_M_contract = int(getattr(self.engine, "current_M", 1))
            self._sequence_T_contract = int(getattr(self.engine, "current_T", 1))
            self._sequence_contract_round = int(getattr(self, "current_round_no", 0))
            logger.info(
                f"🔒 [Sequence Contract] Locked T={self._sequence_T_contract}, "
                f"M={self._sequence_M_contract} at round #{self._sequence_contract_round}"
            )
        # Never permit runtime expansion of M during an active sequence
        if self.engine.current_M > self._sequence_M_contract:
            logger.warning(
                f"🛡️ [Sequence Contract] Prevented M expansion "
                f"{self.engine.current_M} -> {self._sequence_M_contract}"
            )
            self.engine.current_M = self._sequence_M_contract

    def _release_sequence_contract(self):
        """Release the contract only after the sequence has actually ended."""
        if not getattr(self.engine, "active_bet_sequence", False):
            if self._sequence_M_contract is not None or self._sequence_T_contract is not None:
                logger.info("🔓 [Sequence Contract] Released after sequence completion.")
            self._sequence_M_contract = None
            self._sequence_T_contract = None
            self._sequence_contract_round = None

    def _sync_sequence_contract(self):
        """Keep sequence contract synchronized with actual engine lifecycle."""
        if getattr(self.engine, "active_bet_sequence", False):
            self._lock_sequence_contract()
        else:
            self._release_sequence_contract()

    def _precision_mult_bounds(self) -> tuple:
        """Return (min_mult, max_mult) from precision_intelligence / confidence policy."""
        pi = self.config.get("precision_intelligence") if isinstance(self.config.get("precision_intelligence"), dict) else {}
        conf = self.config.get("confidence") if isinstance(self.config.get("confidence"), dict) else {}
        allow_up = bool(pi.get("allow_upsize", conf.get("allow_upsize", False)))
        max_m = float(pi.get("max_multiplier", conf.get("max_multiplier", 1.0)) or 1.0)
        min_m = float(pi.get("min_multiplier", conf.get("min_multiplier", 0.70)) or 0.70)
        if not allow_up:
            max_m = min(max_m, 1.0)
        return (max(0.50, min_m), max(1.0, max_m) if allow_up else min(1.0, max_m))

    def _apply_intelligence_multiplier(
        self,
        stake: float,
        multiplier: float,
        label: str,
        minimum: float = 0.0,
    ) -> float:
        """
        Apply an intelligence multiplier under precision policy.
        Default: defensive only (mult <= 1.0). Never unbounded upsize.
        """
        try:
            mult = float(multiplier)
        except Exception:
            mult = 1.0
        min_m, max_m = self._precision_mult_bounds()
        bounded_mult = max(min_m, min(max_m, mult))
        # Always enforce hard ceiling 1.0 unless allow_upsize
        pi = self.config.get("precision_intelligence") if isinstance(self.config.get("precision_intelligence"), dict) else {}
        if not bool(pi.get("allow_upsize", False)):
            bounded_mult = min(1.0, bounded_mult)
        old_stake = float(stake)
        new_stake = max(minimum, round(old_stake * bounded_mult, 2))
        if abs(bounded_mult - mult) > 1e-9:
            logger.info(
                f"🧠 [{label}] Precision-clamped mult {mult:.2f}x → {bounded_mult:.2f}x: "
                f"{old_stake:.2f} → {new_stake:.2f} KES"
            )
        return new_stake

    def _defensive_stake_only(self, proposed: float, baseline: float, minimum: float, label: str) -> float:
        """Never raise stake above baseline from intelligence advisors."""
        try:
            prop = float(proposed)
            base = float(baseline)
        except Exception:
            return float(baseline)
        if prop > base + 1e-9:
            logger.info(f"🛡️ [{label}] Blocked upsize {base:.2f} → {prop:.2f}; kept baseline")
            return max(minimum, base)
        return max(minimum, prop)

    def _tag_reason(self, code: str, human: str) -> str:
        """Harmony: attach a machine-readable reason code to human reason text."""
        self._last_reason_code = str(code)
        self._last_gate = str(code).split("_")[0] if code else ""
        if not human:
            return f"[{code}]"
        if human.startswith("[") and "]" in human[:48]:
            return human
        return f"[{code}] {human}"

    def _final_execution_gate(
        self,
        signal: str,
        stake: float,
        *,
        other_panel_reserved: float = 0.0,
        panel_id: str = "P1",
        reservation_id: str = "",
        commit_reservation: bool = False,
    ) -> Tuple[str, float, str]:
        """
        Absolute last gate before physical execution (shared identically by P1 & P2).
        Enforces canonical Decimal ROUND_DOWN whole-KES floor rounding via
        CapitalAuthorizationService (including active + UNKNOWN reservations).
        No downstream module is allowed to bypass this.
        """
        if signal != "BET":
            return signal, 0.0, self._tag_reason("FINAL_NON_BET", "non-BET signal")

        self._ensure_p0_authorities()
        balance = self._get_authoritative_balance()
        reserved = max(0.0, float(other_panel_reserved or 0.0))
        cra_blocked = False
        cra_downgraded = False
        cra_max = None

        cra = getattr(self, "last_capital_risk_decision", None)
        if cra is not None:
            cra_shadow = getattr(self.capital_risk, "shadow_mode", False)
            if not cra_shadow:
                if cra.action in (CapitalAction.STOP, CapitalAction.FREEZE):
                    code = getattr(cra, "reason_code", f"CRA_{cra.action.value}")
                    return "WAIT", 0.0, self._tag_reason(
                        code, f"CRA action is {cra.action.value} ({cra.reason})"
                    )
                if cra.action == CapitalAction.NO_NEW_SEQUENCE and not getattr(self.engine, "active_bet_sequence", False):
                    code = getattr(cra, "reason_code", "CRA_HIGH_NO_NEW_SEQUENCE")
                    return "WAIT", 0.0, self._tag_reason(
                        code, f"CRA blocked new sequence ({cra.reason})"
                    )
                if cra.max_stake <= 0:
                    code = getattr(cra, "reason_code", "CRA_ZERO_MAX_STAKE")
                    return "WAIT", 0.0, self._tag_reason(
                        code, f"CRA permitted max stake is 0.00 ({cra.reason})"
                    )
                cra_max = max(0.0, float(cra.max_stake) - reserved)
                cra_downgraded = bool(cra_max < float(stake or 0.0))

        # Subtract explicit other_panel_reserved only when not already held in capital_auth
        held_total = float(self.capital_auth.total_reserved)
        effective_bal = max(0.0, balance - max(0.0, reserved - held_total))
        rid = str(reservation_id or f"gate_{panel_id}_{int(time.time() * 1000)}")
        self.capital_auth.minimum_stake_kes = max(1, int(getattr(self, "min_stake", 1) or 1))
        auth = self.capital_auth.authorize_panel(
            reservation_id=rid,
            panel_id=panel_id,
            proposed_base=stake,
            authoritative_balance=effective_bal,
            cra_max_stake=cra_max,
            cra_blocked=cra_blocked,
            cra_downgraded=cra_downgraded if str(panel_id).upper() == "P2" else False,
            commit_reservation=commit_reservation,
        )
        if not auth.approved:
            code = "FINAL_BELOW_MIN_STAKE" if "BELOW_MIN" in auth.reason else "FINAL_INVALID_STAKE"
            return "WAIT", 0.0, self._tag_reason(
                code, f"Stake rejected ({auth.reason}; binding={auth.binding_limit_name}:{auth.binding_ceiling})"
            )

        if float(auth.approved_int) < float(stake or 0.0):
            logger.info(
                f"🛡️ [Final Execution Gate] Stake floored/capped: "
                f"{stake:.2f} -> {auth.approved_int} KES (binding={auth.binding_limit_name})"
            )

        return "BET", float(auth.approved_int), self._tag_reason("FINAL_AUTHORIZED", "authorized")

    def _persist_decision_snapshot(self, snapshot: Optional[DecisionSnapshot] = None):
        """Persists the complete immutable decision state for forensic audit and replay."""
        snap = snapshot or getattr(self, "last_decision_snapshot", None)
        if snap is None:
            return
        try:
            payload = snap.to_dict()
            snap_path = str(data_dir(self.config) / "decision_snapshots.jsonl")
            os.makedirs(os.path.dirname(snap_path), exist_ok=True)
            with _file_lock:
                with open(snap_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception as snap_err:
            logger.debug(f"Decision snapshot persistence error: {snap_err}")

    def _persist_decision_trace(self, observed_round: int, observed_crash: float) -> None:
        """Append the causal input and final decision envelope used for replay audits."""
        def json_safe(value):
            if value is None or isinstance(value, (str, bool, int)):
                return value
            if isinstance(value, float):
                return value if math.isfinite(value) else None
            if isinstance(value, dict):
                return {str(k): json_safe(v) for k, v in value.items()}
            if isinstance(value, (list, tuple, deque)):
                return [json_safe(v) for v in value]
            if hasattr(value, "value"):
                return json_safe(value.value)
            if hasattr(value, "to_dict"):
                try:
                    return json_safe(value.to_dict())
                except Exception:
                    pass
            if hasattr(value, "__dict__"):
                return json_safe(vars(value))
            return str(value)

        try:
            engine = self.engine
            opportunity = getattr(self, "last_opportunity_decision", None)
            risk = getattr(self, "last_capital_risk_decision", None)
            _nro_obj = getattr(engine, "neural_optimizer", None)
            _pol = getattr(self, "intelligence_policy", None)
            _fusion_raw = getattr(self, "_last_fusion", None)
            _fusion_dec = (
                decision_fusion_packet(_fusion_raw, _pol, expected_round=int(observed_round))
                if (decision_fusion_packet is not None and _pol is not None)
                else None
            )
            trace = {
                "schema_version": 2,
                "trace_id": str(getattr(self, "_last_trace_id", "") or ""),
                "decision_time_utc": datetime.now(timezone.utc).isoformat(),
                "observed_through_round": int(observed_round),
                "target_round": int(observed_round + 1),
                "round_event_id": getattr(self, "_current_round_event_id", None),
                "round_timestamp": getattr(self, "_current_round_timestamp", None),
                "observed_crash_multiplier": float(observed_crash),
                "feature_schema_hash": str(getattr(_nro_obj, "schema_hash", "unknown") or "unknown"),
                "model_version": str(getattr(_nro_obj, "schema_version", "unknown") or "unknown"),
                "causal_inputs": {
                    "recent_crashes": list(getattr(engine, "recent_crashes", []) or [])[-100:],
                    "cold_streak": int(getattr(engine, "current_streak", 0) or 0),
                    "hot_streak": int(getattr(self, "sec_consecutive_hits", 0) or 0),
                    "T": int(getattr(engine, "current_T", getattr(engine, "base_T", 0)) or 0),
                    "M": int(getattr(engine, "current_M", getattr(engine, "base_M", 0)) or 0),
                    "sequence_active": bool(getattr(engine, "active_bet_sequence", False)),
                    "sequence_step": int(getattr(engine, "martingale_step", 0) or 0),
                },
                "decision": {
                    "raw_signal": str(getattr(self, "_agm_signal_at_observe", "")),
                    "final_action": str(getattr(self, "last_signal", "WAIT")),
                    "proposed_stake": float(getattr(self, "_agm_stake_at_observe", 0.0) or 0.0),
                    "stake": float(getattr(self, "last_stake", 0.0) or 0.0),
                    "reason": str(getattr(self, "last_reason", "")),
                    "reason_code": str(getattr(self, "_last_reason_code", "")),
                    "last_gate": str(getattr(self, "_last_gate", "")),
                    "opportunity": json_safe(opportunity),
                    "capital_risk": json_safe(risk),
                    "fusion_shadow_telemetry": json_safe(_fusion_raw),
                    "fusion_decision_packet": json_safe(_fusion_dec),
                    "intel_reasons": json_safe(list(getattr(self, "_intel_reasons", []) or [])[:24]),
                },
                "mode": "dry_run" if bool(getattr(self, "dry_run", True)) else "live",
                "config_sha256": effective_config_hash(getattr(self, "config", {}) or {}),
            }
            path = data_dir(getattr(self, "config", {}) or {}) / "decision_traces.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with _file_lock, path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(trace, ensure_ascii=False, allow_nan=False) + "\n")
        except Exception as trace_err:
            logger.error("Decision trace persistence failed: %s", trace_err, exc_info=True)

    def get_harmonic_intelligence_status(self) -> dict:
        """Returns unified telemetry across all intelligence layers."""
        cra = getattr(self, "last_capital_risk_decision", None)
        opp = getattr(self, "last_opportunity_decision", None)
        bal = self._get_authoritative_balance()
        peak = self._get_peak_balance(bal)
        dd = self._get_drawdown_pct(bal, peak)
        return {
            "round": int(getattr(self, "current_round_no", 0)),
            "capital": {
                "balance": round(bal, 2),
                "peak": round(peak, 2),
                "drawdown_pct": round(dd, 4),
            },
            "sequence_contract": {
                "active": bool(getattr(self.engine, "active_bet_sequence", False)),
                "M_contract": self._sequence_M_contract,
                "T_contract": self._sequence_T_contract,
                "round_locked": self._sequence_contract_round,
            },
            "capital_risk_authority": cra.to_dict() if cra else None,
            "opportunity": {
                "selected_target": getattr(opp, "selected_target", 2.0) if opp else None,
                "fire": getattr(opp, "fire", False) if opp else False,
                "quality": getattr(opp, "quality", None).value if (opp and hasattr(opp.quality, "value")) else str(getattr(opp, "quality", None)),
                "score": getattr(opp, "score", 0.50) if opp else None,
            } if opp else None,
            "governor": {
                "posture": getattr(self.governor, "current_posture", "BASELINE") if getattr(self, "governor", None) else "BASELINE",
            },
        }

    async def handle_round_end(
        self, crash_val: float, round_no: int, player_count=None, total_win=None,
        round_event_id: Optional[str] = None, round_timestamp: Optional[str] = None,
        total_bets=None,
    ):
        """
        Triggered when a round crashes.
        Dispatches processing to a background task so that the scraper event loop is never blocked,
        ensuring perfect real-time synchronization with the casino's rounds.

        NOTE: This coroutine returns as soon as the task is *scheduled*. The scraper must not
        assume settle/decision work has finished when await handle_round_end(...) returns.
        Failures surface via _task_done_callback / logs, not via the await.
        """
        self._last_completed_round_number = int(round_no or 0)
        self._last_crash_multiplier = float(crash_val or 0.0)
        self._last_crash_detected_epoch = time.time()
        self._last_completed_at_utc = str(round_timestamp or datetime.now(timezone.utc).isoformat())
        t = self._safe_create_task(
            self._handle_round_end_background(
                crash_val, round_no, player_count, total_win, round_event_id, round_timestamp, total_bets=total_bets
            )
        )
        if t is None:
            # No running loop (shouldn't happen in production) — process inline as last resort
            try:
                await self._handle_round_end_background(
                    crash_val, round_no, player_count, total_win, round_event_id, round_timestamp, total_bets=total_bets
                )
            except Exception as inline_err:
                logger.error(
                    f"⚠️ [RoundEnd] Inline process failed for #{round_no}: {inline_err}",
                    exc_info=True,
                )
        else:
            # Keep a short ring of recent tasks for diagnostics (no strong retain forever)
            try:
                if not hasattr(self, "_round_end_tasks"):
                    self._round_end_tasks = []
                self._round_end_tasks = [x for x in self._round_end_tasks if not x.done()][-8:]
                self._round_end_tasks.append(t)
            except Exception:
                pass

    async def _handle_round_end_background(
        self, crash_val: float, round_no: int, player_count=None, total_win=None,
        round_event_id: Optional[str] = None, round_timestamp: Optional[str] = None,
        total_bets=None,
    ):
        """
        Serialized round-end worker. Lock ensures one martingale/observe pipeline at a time.
        Outer try/except prevents a single subsystem fault from becoming an unhandled task death
        that skips the rest of the intelligence stack for that round.
        """
        async with self._round_end_lock:
            try:
                await self._process_round_end(
                    crash_val, round_no, player_count, total_win, round_event_id, round_timestamp, total_bets=total_bets
                )
            except Exception as proc_err:
                _ev_key = str(round_event_id or "").strip()
                if not _ev_key and round_timestamp:
                    try:
                        _ev_key = f"{round_no}|{round_timestamp}|{float(crash_val):.6f}"
                    except Exception:
                        _ev_key = ""
                if _ev_key and getattr(self, "_in_flight_round_event_ids", None) is not None:
                    self._in_flight_round_event_ids.discard(_ev_key)
                try:
                    self._ensure_p0_authorities()
                    _rp_eid = getattr(self, "_current_rp_event_id", None)
                    if _rp_eid:
                        self.round_processor.fail(_rp_eid, repr(proc_err))
                    self._emit_diag(
                        DiagnosticSeverity.LEVEL_2_DEGRADED,
                        "round_end",
                        "ROUND_END_EXCEPTION",
                        f"round={round_no} crash={crash_val} err={proc_err}",
                        round_no=round_no,
                    )
                except Exception:
                    pass
                logger.error(
                    f"⚠️ [RoundEnd] _process_round_end failed for #{round_no} "
                    f"(crash={crash_val}): {proc_err}",
                    exc_info=True,
                )
                # Do not re-raise: task completes "successfully" after logging so the event
                # loop stays clean; failed event stays retryable because watermark was NOT committed.

    async def _process_round_end(
        self, crash_val: float, round_no: int, player_count=None, total_win=None,
        round_event_id: Optional[str] = None, round_timestamp: Optional[str] = None,
        total_bets=None,
    ):
        self._ensure_p0_authorities()
        # Prefer a stable event identity because provider round numbers can repeat.
        event_key = str(round_event_id or "").strip()
        if not event_key and round_timestamp:
            event_key = f"{round_no}|{round_timestamp}|{float(crash_val):.6f}"
        processed_event_ids = getattr(self, "_processed_round_event_ids", None)
        if processed_event_ids is None:
            processed_event_ids = {}
            self._processed_round_event_ids = processed_event_ids
        previous_round_no = getattr(self, "_last_processed_round_no", None)
        if event_key:
            if event_key in processed_event_ids:
                logger.warning("[Deduplication] Round event %s was already processed; skipping duplicate.", event_key)
                return
            if previous_round_no is not None and round_no < previous_round_no:
                logger.warning(
                    "Round number regressed from %s to %s for a new event; keeping the new event in arrival order.",
                    previous_round_no, round_no,
                )
        elif previous_round_no is not None and round_no <= previous_round_no:
            logger.warning(
                "[Deduplication] Round #%s was already processed (last processed: #%s); skipping without an event ID.",
                round_no, previous_round_no,
            )
            return
        in_flight_event_ids = getattr(self, "_in_flight_round_event_ids", None)
        if in_flight_event_ids is None:
            in_flight_event_ids = set()
            self._in_flight_round_event_ids = in_flight_event_ids
        if event_key and event_key in in_flight_event_ids:
            logger.warning("[Deduplication] Round event %s is currently in-flight; skipping concurrent duplicate.", event_key)
            return
        # P0 F03: Persist durable PROCESSING record BEFORE running handler side effects!
        _rp_admit, _rp_rec, _rp_why = self.round_processor.begin(
            round_no,
            crash_val,
            round_event_id=round_event_id,
            round_timestamp=round_timestamp,
        )
        if not _rp_admit:
            logger.warning("[RoundEventProcessor] Skipping round #%s: %s", round_no, _rp_why)
            return
        self._current_rp_event_id = _rp_rec.event_id
        if event_key:
            in_flight_event_ids.add(event_key)
        # Detect forward round-number gaps without disturbing active bet sequences.
        if previous_round_no is not None:
            try:
                _gap = int(round_no) - int(previous_round_no) - 1
            except (TypeError, ValueError):
                _gap = 0
            if _gap > 0:
                self._last_round_gap = _gap
                self._total_missed_rounds = int(getattr(self, "_total_missed_rounds", 0) or 0) + _gap
                _eng = getattr(self, "engine", None)
                _seq_active = bool(
                    _eng is not None
                    and (
                        getattr(_eng, "active_bet_sequence", False)
                        or int(getattr(_eng, "martingale_step", 0) or 0) > 0
                    )
                )
                if _seq_active:
                    logger.warning(
                        "[Continuity] Forward round gap #%s -> #%s (%s missed round(s)) during active sequence; preserving sequence state.",
                        previous_round_no, round_no, _gap,
                    )
                else:
                    logger.warning(
                        "[Continuity] Forward round gap #%s -> #%s (%s missed round(s)); resetting passive streak counters.",
                        previous_round_no, round_no, _gap,
                    )
                    if _eng is not None and hasattr(_eng, "current_streak"):
                        _eng.current_streak = 0
                    if hasattr(self, "sec_consecutive_hits"):
                        self.sec_consecutive_hits = 0
        self._current_round_event_id = event_key or None
        self._current_round_timestamp = round_timestamp
        self.current_round_no = round_no

        # Update Canonical Observation and Metrics Engine
        self.rolling_metrics.observe(crash_val)
        cycle_state = self.oscillation_engine.observe(crash_val)
        
        # Build Pre-round Observation Snapshot
        gov_posture = getattr(self.governor, "current_posture", "BASELINE") if hasattr(self, "governor") and self.governor else "BASELINE"
        obs_state = ObservationState(
            round_no=round_no,
            last_crash=crash_val,
            recent_crashes=list(self.engine.recent_crashes)[-100:] if hasattr(self.engine, "recent_crashes") else [],
            cold_streak_len=getattr(self.engine, "current_streak", 0),
            hot_streak_len=getattr(self, "sec_consecutive_hits", 0),
            governor_posture=gov_posture
        )
        self.last_opportunity_decision = self.opportunity_engine.evaluate_opportunity(
            obs_state, self.rolling_metrics, self.oscillation_engine.as_signal_record()
        )
        logger.info(f"🎯 [OpportunityEngine] Round #{round_no}: Target={self.last_opportunity_decision.selected_target:.2f}x | Fire={self.last_opportunity_decision.fire} | Quality={self.last_opportunity_decision.quality.value}")
        logger.info(f"💥 BettingManager received round #{round_no} crash: {crash_val:.2f}x")

        # Advance canonical internal event sequence (monotonic across provider round-ID resets)
        self._event_sequence = int(getattr(self, "_event_sequence", 0) or 0) + 1
        _active_target_eid = getattr(self, "_next_target_event_id", "") or event_key or f"seq-{self._event_sequence}|tgt-{round_no}"
        self._active_target_event_id = _active_target_eid

        # Score the frozen pre-round prediction for THIS arrived round BEFORE _intel_tick freezes round+1.
        # Runs for ALL eligible rounds (including HOLD/no-bet rounds) to avoid selection bias (R09).
        try:
            self._intel_score_prediction(
                crash_val=float(crash_val),
                round_no=int(round_no),
                event_id=_active_target_eid,
                sequence=int(self._event_sequence),
                panel=1,
            )
        except Exception as _sc_e:
            self._record_ledger_fault("score", f"round={round_no} event={_active_target_eid}: {_sc_e}")

        # ── Phase 1–2: Spell update + multi-module fusion (shadow-safe) ──────
        try:
            self._intel_tick(crash_val=crash_val, round_no=round_no)
        except Exception as _intel_e:
            logger.debug(f"[Intelligence] tick error: {_intel_e}")
        try:
            self._tick_post_deep_cold()
        except Exception:
            pass
        
        # Step down secondary cooldown timer
        if self.sec_cooldown_rounds > 0:
            self.sec_cooldown_rounds = max(0, self.sec_cooldown_rounds - 1)
            if self.sec_cooldown_rounds == 0 and getattr(self, "sec_state", "") == "FAILED":
                self.sec_state = "IDLE"
                logger.info("♻️ [P2] Cooldown complete: FAILED→IDLE (ready to requalify)")
            if not getattr(self, "_p2_bootstrapped", False):
                try:
                    self.bootstrap_panel2_capital(reason="first_round")
                    self._p2_bootstrapped = True
                except Exception:
                    pass

            logger.info(f"⏳ [Secondary Cooldown] Decremented cooldown counter: {self.sec_cooldown_rounds} rounds remaining.")

        # Track consecutive >= 2.00x hits for secondary panel re-qualification gate
        if crash_val >= 2.0:
            self.sec_consecutive_hits += 1
        else:
            self.sec_consecutive_hits = 0
        
        # Capture current state before state machine updates
        ended_streak_len = self.engine.current_streak
        current_T_target = self.engine.current_T
        
        # P2-Hunter settle (independent of P1)
        try:
            self.note_high_crash_transition(float(crash_val), int(round_no))
            self.hunter_on_settle(float(crash_val), int(round_no))
        except Exception as _hs:
            logger.debug(f"hunter settle note: {_hs}")

        # 1. Settle previous round bet only if a real place was committed this process.
        # Phantom fix: dry_run alone + restored last_signal=BET must NOT invent a settle.
        was_physically_placed = bool(getattr(self, "real_bet_placed_in_current_round", False))
        _pending_p1 = float(getattr(self, "_pending_p1_stake", 0.0) or 0.0)
        _p1_active = bool(getattr(self, "_p1_bet_active", False))
        had_active_bet = (
            str(getattr(self, "last_signal", "") or "") == "BET"
            and float(getattr(self, "last_stake", 0.0) or 0.0) > 0
            and (
                was_physically_placed
                or _pending_p1 > 0
                or (bool(getattr(self, "dry_run", False)) and _p1_active)
            )
        )
        won = False
        profit_change = 0.0
        payout = 0.0
        settled_p1_stake = 0.0
        actual_settle = 0.0
        if had_active_bet:
            won = (crash_val >= 2.0)
            # Prefer committed place stake (post-injector) over any later mutation of last_stake
            _committed = float(getattr(self, "_pending_p1_stake", 0.0) or 0.0)
            if _committed <= 0:
                _committed = float(self.last_stake or 0.0)
            settled_p1_stake = _committed
            actual_settle = _committed
            base_settle   = float(getattr(self, "last_base_stake", 0.0) or actual_settle)
            inj_settle    = float(getattr(self, "last_injection_stake", 0.0) or 0.0)

            # Settlement guard: place/settle identity + latency-tolerant credit confirm
            try:
                _sg = self.sg_validate_settle(
                    panel="P1",
                    settle_stake=float(actual_settle),
                    won=bool(won),
                    crash_val=float(crash_val),
                    round_no=int(round_no),
                )
                actual_settle = float(_sg.get("accounting_stake") or actual_settle)
                settled_p1_stake = actual_settle
                if _sg.get("flags"):
                    logger.warning(f"🛡️ [SG] P1 settle flags: {_sg.get('flags')} credit={_sg.get('credit_status')}")
            except Exception as _sg_err:
                logger.debug(f"SG validate note: {_sg_err}")

            # Phase 3: online learning from settled outcome (bounded, non-breaking)
            try:
                self._intel_observe_settlement(
                    won=bool(won),
                    panel=1,
                    round_no=int(round_no),
                    stake=float(actual_settle),
                    event_id=getattr(self, "_active_target_event_id", None),
                    sequence=int(getattr(self, "_event_sequence", 0) or 0) or None,
                    crash_val=float(crash_val),
                )
            except Exception as _ol_e:
                self._record_ledger_fault("settle", f"round={round_no}: {_ol_e}")

            # Phase E: decision ledger row
            try:
                fusion = getattr(self, "_last_fusion", None) or {}
                spell_sig = 0.0
                if getattr(self, "spell_engine", None) is not None:
                    spell_sig = float(self.spell_engine.get_stats().deviation_sigma or 0)
                mae = 0.0
                try:
                    mae = float((getattr(self.engine, "last_composite", None) or {}).get("mae") or 0)
                except Exception:
                    pass
                self._append_decision_ledger({
                    "ts": datetime.now().isoformat(),
                    "round": int(round_no),
                    "panel": 1,
                    "T": int(getattr(self.engine, "current_T", 0) or 0),
                    "M": int(getattr(self.engine, "current_M", 0) or 0),
                    "step": int(getattr(self.engine, "martingale_step", 0) or 0),
                    "stake_advice": float(getattr(self, "_last_stake_advice", actual_settle) or actual_settle),
                    "size_mult": float(getattr(self, "_seq_size_mult", 1.0) or 1.0),
                    "stake_place": float(actual_settle),
                    "dampen_tier": str(getattr(self, "_last_dampen_tier", "none")),
                    "regime": str((getattr(self.engine, "last_composite", None) or {}).get("action", "")),
                    "mae": mae,
                    "p_hat": float(fusion.get("p_hat", 0.5) or 0.5),
                    "spell_sigma": spell_sig,
                    "p2_allowed": 1 if getattr(self, "_p2_deny_reason", None) is None else 0,
                    "injected": float(getattr(self, "last_injection_stake", 0) or 0),
                    "outcome": "WON" if won else "LOST",
                    "depth_at_break": int(getattr(self, "_last_break_len", 0) or 0),
                    "session_pnl": float(getattr(self, "session_profit", 0) or 0),
                    "near3_cluster": int(getattr(self, "_near3_cluster", 0) or 0),
                    "p2_skip_reason": str(getattr(self, "_last_p2_skip_reason", "") or ""),
                    "break_len": int(getattr(self, "_last_break_len", 0) or 0),
                    "break_mult": float(getattr(self, "_last_break_mult", 0) or 0),
                    "hunter_state": str(getattr(self, "hunter_state", "IDLE") or "IDLE"),
                    "injector_block": str(getattr(self, "_last_injector_block_reason", "") or ""),
                })
            except Exception as _led:
                logger.debug(f"ledger note: {_led}")

            if won:
                self._seq_size_mult = None

            profit_change = round(actual_settle * (2.0 - 1.0), 2) if won else -round(actual_settle, 2)
            payout = round(actual_settle * 2.0, 2) if won else 0.0
            bet_depth = self.engine.martingale_step + 1  # 1-indexed step for DepthWinTracker

            # Settle primary engine with mathematically isolated base_stake for martingale progression ladder,
            # and actual_stake for true session profit/loss
            try:
                self.engine.settle(won, base_settle, round_no, actual_stake=actual_settle)
            except TypeError:
                self.engine.settle(won, base_settle, round_no)

            # Settle FinalStakeInjector
            if getattr(self, "injector", None) is not None:
                try:
                    pending = self.injector.pending_bet
                    settled_bet_id = pending.bet_id if pending else None
                    if settled_bet_id:
                        self.injector.settle(
                            outcome="win" if won else "loss",
                            injected_amount=Decimal(str(inj_settle)),
                            bet_id=settled_bet_id,
                        )
                    # Synchronize injector lifecycle when primary sequence completes/resets
                    if not getattr(self.engine, "active_bet_sequence", False):
                        if getattr(self.injector, "state", None) != InjectorState.IDLE:
                            logger.info(f"💉 [Injector] Primary sequence completed (won={won}, M reached/reset). Resetting injector.")
                            self.injector.reset_on_primary_cycle_complete(won=won)
                except Exception as inj_err:
                    logger.error(f"💉 [Injector] Settlement error: {inj_err}", exc_info=True)

            # Feed empirical bet outcome ONLY for real settled places (was wrongly under else:)
            if hasattr(self.engine, "pattern_tracker") and self.engine.pattern_tracker:
                try:
                    self.engine.pattern_tracker.record_bet_outcome(2.0, won)
                except Exception as pt_err:
                    logger.debug(f"Could not record primary bet outcome in pattern tracker: {pt_err}")

            if hasattr(self, "depth_tracker") and self.depth_tracker:
                try:
                    comp = getattr(self.engine, "last_composite", None) or {}
                    eti_val = comp.get("eti", {}).get("eti", 0.0) if isinstance(comp.get("eti"), dict) else 0.0
                    crashes = list(self.engine.recent_crashes)
                    sma5_val = sum(crashes[-5:]) / 5.0 if len(crashes) >= 5 else 1.5
                    action_val = str(comp.get("action", "STANDARD"))
                    self.depth_tracker.record_outcome(
                        bet_depth, won, eti_val, sma5_val, action_val,
                        entry_T=self._seq_entry_T,
                        entry_streak=self._seq_entry_streak,
                        trigger_reason=self._seq_trigger_reason,
                        entry_disparity=self._seq_entry_disparity
                    )
                except Exception as dt_err:
                    logger.debug(f"Could not record depth win outcome: {dt_err}")

            # Reset sequence entry context when sequence finishes (win or stop loss reached)
            if not getattr(self.engine, "active_bet_sequence", False):
                self._seq_entry_T = None
                self._seq_entry_streak = None
                self._seq_trigger_reason = None
                self._seq_entry_disparity = None

            if hasattr(self, "seq_pattern_tracker") and self.seq_pattern_tracker:
                try:
                    classes_seq = list(self.recent_classes)
                    if classes_seq:
                        self.seq_pattern_tracker.add_sequence_outcome(classes_seq, bet_depth, won)
                except Exception as spt_err:
                    logger.debug(f"Could not record sequence pattern outcome: {spt_err}")

            if hasattr(self, "chaos_step_classifier") and self.chaos_step_classifier:
                try:
                    classes_seq = list(self.recent_classes)
                    comp = getattr(self.engine, "last_composite", None) or {}
                    eti_val = comp.get("eti", {}).get("eti", 0.0) if isinstance(comp.get("eti"), dict) else 0.0
                    crashes = list(self.engine.recent_crashes)
                    sma5_val = sum(crashes[-5:]) / 5.0 if len(crashes) >= 5 else 1.5
                    action_val = str(comp.get("action", "STANDARD"))
                    if classes_seq:
                        self.chaos_step_classifier.record_step_outcome(
                            classes_seq=classes_seq,
                            step=bet_depth,
                            won=won,
                            round_no=round_no,
                            eti=eti_val,
                            sma5=sma5_val,
                            action=action_val
                        )
                except Exception as csc_err:
                    logger.debug(f"Could not record chaos step outcome: {csc_err}")

            try:
                db_manager.update_bet_outcome(round_no, "win" if won else "loss", profit_change)
            except Exception as db_err:
                logger.error(f"Failed to update primary bet outcome in SQLite: {db_err}")

            if hasattr(self, "governor") and self.governor:
                try:
                    self.governor.observe_bot_bet(
                        step=bet_depth,
                        outcome="win" if won else "loss",
                        stake=float(actual_settle),
                        profit=float(profit_change)
                    )
                except Exception as gb_err:
                    logger.debug(f"Governor observe primary bet error: {gb_err}")

            # Log BEFORE clearing place identity (was showing Stake=0.0 always)
            logger.info(
                f"💰 Settled bet for round #{round_no}: Outcome={'WON' if won else 'LOST'} | "
                f"Stake={float(actual_settle):.2f} KES | ΔProfit={float(profit_change):+.2f} KES | "
                f"SessionProfit={float(getattr(self.engine, 'profit', 0.0) or 0.0):.2f} KES"
            )

            # Panel-1 capital generator: ring-fence vault + feed P2 budget on net wins
            if won:
                try:
                    net_p1 = float(profit_change) if float(profit_change) > 0 else 0.0
                    if net_p1 > 0:
                        gen = self.on_panel1_profit(net_p1)
                        logger.info(
                            f"🏭 [P1 Generator] net=+{net_p1:.2f} → vault={gen.get('vault', 0):.2f} "
                            f"p2_budget={gen.get('p2', 0):.2f} working={gen.get('working', 0):.2f}"
                        )
                except Exception as gen_err:
                    logger.debug(f"P1 generator hook error: {gen_err}")
                try:
                    if hasattr(self, "record_p1_sequence_pnl"):
                        seq_net = float(getattr(self.engine, "active_seq_realized_pnl", 0.0) or 0.0)
                        if abs(seq_net) < 1e-9:
                            seq_net = float(profit_change or 0.0)
                        self.record_p1_sequence_pnl(seq_net)
                except Exception:
                    pass

            # Publish explicit settlement event to F-35 Cockpit and 3rd Telegram Broadcaster
            try:
                if won:
                    publish_signal(
                        action="WIN",
                        panel=1,
                        stake=float(actual_settle),
                        profit=float(profit_change),
                        target=2.00,
                        step=0,
                        round_number=int(round_no)
                    )
                else:
                    actual_start = float(getattr(self.engine, "martingale_start_stake", 1.0))
                    calc_step = int(self.engine.martingale_step)
                    next_stk_pred = round(actual_start * (2 ** calc_step), 2)
                    publish_signal(
                        action="LOSS",
                        panel=1,
                        stake=float(actual_settle),
                        next_stake=next_stk_pred,
                        profit=float(profit_change),
                        target=2.00,
                        step=calc_step,
                        round_number=int(round_no)
                    )
            except Exception:
                pass

            # P0 F02/F06/F07: Settle active P1 ledger entry strictly within its real vs virtual lane
            try:
                _p1_eid = getattr(self, "_active_p1_event_id", None)
                _p1_oid = getattr(self, "_active_p1_order_id", None)
                if _p1_eid and not getattr(self, "_p1_unknown_order", False):
                    _p1_entry = self.bet_ledger.get_entry(_p1_eid)
                    if _p1_entry is not None and _p1_entry.placement_status == LifecycleStatus.SIMULATED_PLACED:
                        _ap_v, _ = self.bet_ledger.settle_simulated(
                            _p1_eid, won=bool(won), payout_multiplier=2.0, note=f"dry_round_{round_no}"
                        )
                        if _ap_v:
                            if _p1_oid and self.exec_adapter.get_order(_p1_oid):
                                self.exec_adapter.mark_outcome(_p1_oid, OrderState.SIMULATED_SETTLED, f"dry_round_{round_no}_{'WIN' if won else 'LOSS'}")
                            self._active_p1_event_id = None
                            self._active_p1_order_id = None
                    else:
                        _applied, _pnl_d = self.bet_ledger.settle(
                            _p1_eid, won=bool(won), payout_multiplier=2.0, note=f"round_{round_no}"
                        )
                        if _applied:
                            self.capital_auth.release(_p1_eid)
                            if _p1_oid:
                                self.exec_adapter.mark_outcome(_p1_oid, OrderState.SETTLED, f"round_{round_no}_{'WIN' if won else 'LOSS'}")
                            self._active_p1_event_id = None
                            self._active_p1_order_id = None
            except Exception as _p1_settle_err:
                self._emit_diag(DiagnosticSeverity.LEVEL_2_DEGRADED, "P1_ledger", "SETTLE_ERROR", str(_p1_settle_err), round_no=round_no, panel_id="P1")

            self.last_signal = "WAIT"
            self.last_stake = 0.0
            self.last_base_stake = 0.0
            self.last_injection_stake = 0.0
            self.real_bet_placed_in_current_round = False
            if not getattr(self, "_p1_unknown_order", False):
                self._p1_bet_active = False
        else:
            # No committed place this process — do not invent outcomes or settle logs
            self.real_bet_placed_in_current_round = False
            if str(getattr(self, "last_signal", "") or "") == "BET" and float(getattr(self, "last_stake", 0) or 0) > 0:
                if float(getattr(self, "_pending_p1_stake", 0) or 0) <= 0 and not bool(getattr(self, "_p1_bet_active", False)):
                    logger.info(
                        f"🧹 [Phantom BET cleared] last_signal=BET stake={float(self.last_stake):.2f} "
                        f"but no committed place — forcing WAIT (round #{round_no})"
                    )
                    self.last_signal = "WAIT"
                    self.last_stake = 0.0
                    self.last_base_stake = 0.0
                    self.last_injection_stake = 0.0

        # Settle previous round secondary panel compounding bet if active.
        # Use >= so delayed/skipped round numbers still settle (was: exact match only → BET_1_PENDING stuck forever).
        had_active_sec = False
        if self.sec_state in ("BET_1_PENDING", "COMPOUNDING_PENDING"):
            _bet_r = int(getattr(self, "sec_bet_round_no", 0) or 0)
            if _bet_r <= 0 or int(round_no) >= _bet_r:
                had_active_sec = True
            elif _bet_r > 0 and int(round_no) > _bet_r + 3:
                # Stale pending (missed >3 rounds) — force settle on current crash
                had_active_sec = True
                logger.warning(
                    f"♻️ [P2 Settlement] Stale {self.sec_state} bet_round={_bet_r} current={round_no} — force settle"
                )
        won_sec = False
        payout_earned = 0.0
        profit_earned = 0.0
        target_mult = 2.00
        stake_sec = 0.0
        if had_active_sec:
            target_mult = float(self.sec_target_multiplier) if self.sec_state == "BET_1_PENDING" else 2.00
            won_sec = (crash_val >= target_mult)
            stake_sec = self.sec_current_stake
            
            # Feed secondary panel empirical outcome to Pre-Cursor Pattern Tracker
            if hasattr(self.engine, "pattern_tracker") and self.engine.pattern_tracker and float(stake_sec or 0) > 0.01:
                try:
                    self.engine.pattern_tracker.record_bet_outcome(target_mult, won_sec)
                except Exception as pt_err:
                    logger.debug(f"Could not record secondary bet outcome in pattern tracker: {pt_err}")

            if won_sec:
                payout_earned = round(stake_sec * target_mult, 2)
                profit_earned = round(payout_earned - stake_sec, 2)
                self.engine.profit += profit_earned
            else:
                payout_earned = 0.0
                profit_earned = -stake_sec
                self.engine.profit -= stake_sec
                self.engine.gross_loss += stake_sec

            if hasattr(self, "governor") and self.governor:
                try:
                    self.governor.observe_bot_bet(
                        step=int(getattr(self, "sec_compound_step", 1)),
                        outcome="win" if won_sec else "loss",
                        stake=float(stake_sec),
                        profit=float(profit_earned)
                    )
                except Exception as gb_err:
                    logger.debug(f"Governor observe sec bet error: {gb_err}")

            # Publish secondary panel settlement event to F-35 Cockpit and 3rd Telegram Broadcaster
            try:
                publish_signal(
                    action="WIN" if won_sec else "LOSS",
                    panel=2,
                    stake=float(stake_sec),
                    profit=float(profit_earned),
                    target=float(target_mult),
                    step=int(getattr(self, "sec_compound_step", 0)),
                    round_number=int(round_no)
                )
            except Exception:
                pass

        # --- Centralized Round-End Balance Settlement & DOM Reconciliation ---
        p1_delta = profit_change if had_active_bet else 0.0
        p2_delta = profit_earned if had_active_sec else 0.0
        round_delta = round(p1_delta + p2_delta, 2)
        self._expected_betting_delta_since_check = getattr(self, "_expected_betting_delta_since_check", 0.0) + round_delta

        if self.dry_run:
            # SOLE dry-ledger authority: place path must NOT pre-debit dry_run_balance.
            # Convention (matches engine.profit / session P&L):
            #   win  → round_delta = +stake
            #   loss → round_delta = -stake
            # Live mode: scraped bank balance remains authoritative (see branch below).
            self.dry_run_balance = max(0.0, round(float(self.dry_run_balance) + float(round_delta), 2))
            self.current_balance = self.dry_run_balance
            self.authoritative_balance = self.dry_run_balance
            self.engine.current_balance = self.dry_run_balance
            self.dry_run_peak_balance = max(getattr(self, "dry_run_peak_balance", self.dry_run_balance), self.dry_run_balance)
            self.settled_balance = self.dry_run_balance
            logger.info(
                f"💰 [DRY LEDGER] Δ={round_delta:+.2f} → balance={self.dry_run_balance:.2f} "
                f"(p1={p1_delta:+.2f} p2={p2_delta:+.2f})"
            )
        else:
            base_prev = self.settled_balance if self.settled_balance is not None else (self.current_balance or 1000.0)
            implied_settled = max(0.0, round(base_prev + round_delta, 2))
            
            # Instantly update ledger using mathematically exact implied balance to avoid eating into the bet window
            self.settled_balance = implied_settled
            self.current_balance = implied_settled
            self.real_balance = implied_settled
            self.authoritative_balance = implied_settled
            self.engine.current_balance = implied_settled
            self._last_checked_balance = implied_settled
            self._expected_betting_delta_since_check = 0.0
            self._peak_balance = max(getattr(self, "_peak_balance", implied_settled), implied_settled)

            # Reconcile with UI balance asynchronously in the background once animations finish
            asyncio.create_task(self._reconcile_ui_balance_background(round_no, implied_settled))

        # Update Capital Trajectory Analyzer with settled balance
        if hasattr(self, "trajectory_analyzer") and self.trajectory_analyzer:
            try:
                curr_b = self.current_balance if self.current_balance is not None else (self.dry_run_balance if self.dry_run else 1000.0)
                curr_st = getattr(self.engine, "martingale_step", 0)
                traj_diag = self.trajectory_analyzer.update_balance(curr_b, round_no, current_step=curr_st)
                if isinstance(traj_diag, dict):
                    traj_risk = float(traj_diag.get("risk_score", traj_diag.get("trajectory_risk", 0.0)) or 0.0)
                    traj_state = str(traj_diag.get("state", traj_diag.get("regime", traj_diag.get("zone", "NORMAL")))).upper()
                    self._latest_trajectory_state = {
                        "risk_score": max(0.0, min(1.0, traj_risk)),
                        "state": traj_state,
                        "raw": traj_diag
                    }
                if traj_diag.get("stagnation_detected") and round_no % 30 == 0:
                    logger.info(f"📈 [Capital Trajectory Forensics] Stagnation diagnosed: {traj_diag.get('message')}")
            except Exception as traj_err:
                logger.debug(f"Capital trajectory update note: {traj_err}")

        # Clear in-flight flags ONLY for panels without unresolved UNKNOWN orders (P0 F05)
        if not getattr(self, "_p1_unknown_order", False):
            self._pending_p1_stake = 0.0
            self._p1_bet_active = False
        if not getattr(self, "_p2_unknown_order", False):
            _p2_eid = getattr(self, "_active_p2_event_id", None)
            _p2_oid = getattr(self, "_active_p2_order_id", None)
            if _p2_eid:
                try:
                    _p2_entry = self.bet_ledger.get_entry(_p2_eid)
                    if _p2_entry and _p2_entry.placement_status == LifecycleStatus.SIMULATED_PLACED:
                        _p2_t = float(getattr(self, "sec_target_multiplier", 2.0) or 2.0)
                        _p2_won = float(crash_val) >= _p2_t
                        _ap2v, _ = self.bet_ledger.settle_simulated(_p2_eid, won=_p2_won, payout_multiplier=_p2_t, note=f"dry_round_{round_no}")
                        if _ap2v:
                            if _p2_oid and self.exec_adapter.get_order(_p2_oid):
                                self.exec_adapter.mark_outcome(_p2_oid, OrderState.SIMULATED_SETTLED, f"dry_round_{round_no}_{'WIN' if _p2_won else 'LOSS'}")
                            self._active_p2_event_id = None
                            self._active_p2_order_id = None
                    elif _p2_entry and _p2_entry.placement_status == LifecycleStatus.ACCEPTED:
                        _p2_t = float(getattr(self, "sec_target_multiplier", 2.0) or 2.0)
                        _p2_won = float(crash_val) >= _p2_t
                        _ap2, _ = self.bet_ledger.settle(_p2_eid, won=_p2_won, payout_multiplier=_p2_t, note=f"round_{round_no}")
                        if _ap2:
                            self.capital_auth.release(_p2_eid)
                            if _p2_oid:
                                self.exec_adapter.mark_outcome(_p2_oid, OrderState.SETTLED, f"round_{round_no}_{'WIN' if _p2_won else 'LOSS'}")
                            self._active_p2_event_id = None
                            self._active_p2_order_id = None
                except Exception as _p2_settle_err:
                    self._emit_diag(DiagnosticSeverity.LEVEL_2_DEGRADED, "P2_ledger", "SETTLE_ERROR", str(_p2_settle_err), round_no=round_no, panel_id="P2")
            self._pending_p2_stake = 0.0
            self._p2_bet_active = False
        self._round_in_progress = False

        # --- Send Primary Bet Outcome Telegram Alert ---
        if had_active_bet:
            outcome_str = "🟢 *WON*" if won else "🔴 *LOST*"
            placement_status = "✅ Physically Placed" if was_physically_placed else "⚠️ Untracked/Failed Click (Assumed)"
            if self.dry_run or not self.auto_bet_enabled:
                placement_status = "⚙️ Dry Run / Manual Mode"
                
            if self.dry_run:
                bal_line = f"• *Virtual Balance:* *{self.dry_run_balance:.2f} KES* (Demo Bankroll)"
            else:
                live_bal_str = f"{self.current_balance:.2f} KES" if self.current_balance is not None else "N/A"
                bal_line = f"• *Live Balance:* *{live_bal_str}*"

            dyn_sl = float(getattr(self.engine, "stop_loss", -100.0))
            current_loss = abs(min(0.0, self.engine.profit))
            sl_headroom = max(0.0, abs(dyn_sl) - current_loss) if dyn_sl < 0 else 9999.0
            scale_mult = getattr(self.engine, "sl_scale_multiplier", 1.0)
            
            alert_msg = (
                f"🎰 *Round #{round_no} Result* 🎰\n"
                f"• Crash Multiplier: *{crash_val:.2f}x*\n"
                f"• Bet Outcome: {outcome_str}\n"
                f"• Stake: *{settled_p1_stake:.2f} KES* (Step {self.engine.martingale_step}/{self.engine.current_M})\n"
                f"• Profit/Loss: *{profit_change:+.2f} KES*\n"
                f"• Session Profit: *{self.engine.profit:+.2f} KES*\n"
                f"{bal_line}\n"
                f"• Dynamic Stop Loss: *{dyn_sl:.2f} KES* (Headroom: *{sl_headroom:.2f} KES* | Scale: *{scale_mult:.1f}x*)\n"
                f"• Placement: {placement_status}"
            )
            primary_alert_type = "win" if won else "loss"
            asyncio.create_task(self.send_telegram_alert(alert_msg, alert_type=primary_alert_type, profit=profit_change if won else 0.0))

            # Auto-bank primary sequence profit into the protected profit cushion
            if won and profit_change > 0:
                try:
                    if hasattr(self, "profit_cushion") and self.profit_cushion:
                        self.profit_cushion.bank_primary(profit_change)
                except Exception as pc_err:
                    logger.debug(f"Profit cushion primary note: {pc_err}")

            # Check if stop loss was hit (depth M broken)
            was_stop_loss_hit = (had_active_bet and not won and not self.engine.active_bet_sequence)
            if was_stop_loss_hit:
                try:
                    if hasattr(self, "record_p1_sequence_pnl"):
                        ruined_net = float(getattr(self.engine, "active_seq_realized_pnl", 0.0) or 0.0)
                        if abs(ruined_net) < 1e-9:
                            ruined_net = float(profit_change or 0.0)
                        self.record_p1_sequence_pnl(ruined_net)
                except Exception:
                    pass
                sl_alert = (
                    f"🚨 *STOP LOSS ALERT: DEPTH M BROKEN!* 🚨\n\n"
                    f"• Round: *#{round_no}*\n"
                    f"• Crash: *{crash_val:.2f}x*\n"
                    f"• Concluded Step: *{self.engine.current_M} / {self.engine.current_M}*\n"
                    f"• Outcome: Stop-loss depth has been broken! Wagering sequence has been aborted to protect the remaining bankroll."
                )
                asyncio.create_task(self.send_telegram_alert(sl_alert, alert_type="stop_loss"))

                # Trigger mandatory Session Cooldown to prevent immediate catastrophic re-entry
                try:
                    if hasattr(self, "session_cooldown") and self.session_cooldown:
                        self.session_cooldown.trigger(
                            reason=f"Primary Martingale Depth M={self.engine.current_M} Exhausted at round #{round_no}",
                            current_round=round_no
                        )
                except Exception as sc_err:
                    logger.debug(f"Session cooldown trigger note: {sc_err}")

        # --- Handle Secondary Panel Outcome & Alerts ---
        if had_active_sec:
            bal_str = f"{self.current_balance:.2f} KES" if self.current_balance is not None else "N/A"
            if won_sec:
                logger.info(f"🎉 [Secondary Bet WON] Round #{round_no}: State={self.sec_state} | Won at target {target_mult:.2f}x (Crash: {crash_val:.2f}x) | Stake={stake_sec} KES | Payout={payout_earned} KES | Profit={profit_earned} KES")
                if self.sec_state == "BET_1_PENDING":
                    retain_frac = float(getattr(self, "sec_profit_retain_fraction", 0.50))
                    profit_portion = max(0.0, float(profit_earned))
                    # Phase 2: record Bet-1 crash for compound_min_crash gate
                    try:
                        self._last_bet1_crash = float(crash_val)
                    except Exception:
                        self._last_bet1_crash = 0.0
                    compound_ok, cq_reason = self._p2_compound_quality_ok()
                    # Log-audit: if depth>=2 and allow_compound_after_win, only hard-skip on hazard/cooldown
                    if (
                        int(getattr(self, "p2_fixed_depth", 1) or 1) >= 2
                        and bool(getattr(self, "p2_allow_compound_after_win", True))
                        and float(crash_val or 0) >= float(getattr(self, "sec_target_multiplier", 2.0) or 2.0)
                    ):
                        if not compound_ok and "hazard" not in str(cq_reason).lower():
                            compound_ok, cq_reason = True, "audit_depth2_after_win"
                    if not compound_ok:
                        # PRECISION: bank full Bet-1 profit, skip compound leg (closes main leak)
                        try:
                            self._last_p2_skip_reason = str(cq_reason or "")
                        except Exception:
                            self._last_p2_skip_reason = "skip"
                        self.bank_to_reserve(profit_portion, source="p2_bet1_only")
                        self.sec_state = "COMPLETED"
                        self.sec_compound_step = 0
                        self.sec_current_stake = 0.0
                        self.sec_configured_multiplier = None
                        self.auto_cashout_configured_sec = False
                        self.sec_cooldown_rounds = max(int(getattr(self, "sec_cooldown_rounds", 0) or 0), 2)
                        logger.info(
                            f"🛡️ [P2 Bet-1 Only] Compound skipped ({cq_reason}) | "
                            f"banked full profit={profit_portion:.2f} | state=COMPLETED"
                        )
                        alert_msg = (
                            f"🎉 *SECONDARY PANEL BET 1 WIN (NO COMPOUND)* 🎉\n"
                            f"• Round: *#{round_no}* crashed at *{crash_val:.2f}x*\n"
                            f"• Target Hit: *{target_mult:.2f}x*\n"
                            f"• Stake: *{stake_sec:.2f} KES*\n"
                            f"• Net Profit: *+{profit_earned:.2f} KES* (fully banked)\n"
                            f"• Compound: *SKIPPED* ({cq_reason})\n"
                            f"• Action: Precision gate — chain closed without compound leg."
                        )
                        asyncio.create_task(self.send_telegram_alert(alert_msg, alert_type="win", profit=profit_earned))
                    else:
                        self.sec_state = "SKIPPING_ROUND"
                        # P0_DEPTH1: only one compound leg by default (fixed_depth)
                        self.sec_target_rounds = int(getattr(self, "p2_fixed_depth", 1) or 1)
                        banked_profit = round(profit_portion * retain_frac, 2)
                        reinvest_profit = round(profit_portion - banked_profit, 2)
                        self.bank_to_reserve(banked_profit, source="p2_bet1_win")
                        seed = float(self.sec_base_stake) if self.sec_base_stake > 0 else float(stake_sec)
                        seed = self._cap_p2_unit(seed)
                        self.sec_current_stake = max(getattr(self, "min_stake", 1.0), round(seed + reinvest_profit, 2))
                        # Cap compound stake growth
                        self.sec_current_stake = min(
                            self.sec_current_stake,
                            self._cap_p2_unit(seed) * 3.0,
                        )
                        self.sec_target_multiplier = 2.00
                        self.sec_compound_step = 0
                        self.sec_configured_multiplier = None
                        self.auto_cashout_configured_sec = False
                        logger.info(
                            f"🏦 [BET_1 → Compound Seed] quality={cq_reason} profit={profit_portion:.2f} "
                            f"banked={banked_profit:.2f} reinvest={reinvest_profit:.2f} "
                            f"next_stake={self.sec_current_stake:.2f}"
                        )
                    
                    if self.sec_state == "SKIPPING_ROUND":
                        alert_msg = (
                            f"🎉 *SECONDARY PANEL BET 1 WIN!* 🎉\n"
                            f"• Round: *#{round_no}* crashed at *{crash_val:.2f}x*\n"
                            f"• Target Hit: *{target_mult:.2f}x*\n"
                            f"• Stake: *{stake_sec:.2f} KES*\n"
                            f"• Net Profit: *+{profit_earned:.2f} KES*\n"
                            f"• Compound seed stake: *{self.sec_current_stake:.2f} KES*\n"
                            f"• Current Balance: *{bal_str}*\n"
                            f"• Action: *Next round SKIPPED*, then 2.00x compounding starts."
                        )
                        asyncio.create_task(self.send_telegram_alert(alert_msg, alert_type="win", profit=profit_earned))
                    
                elif self.sec_state == "COMPOUNDING_PENDING":
                    self.sec_compound_step += 1
                    if self.sec_compound_step >= self.sec_target_rounds:
                        self.sec_state = "COMPLETED"
                        self.sec_configured_multiplier = None
                        self.sec_cooldown_rounds = max(getattr(self, "sec_cooldown_rounds", 0), 2)  # Phase 2.6: Post-chain cool-down (2 rounds)
                        self._compound_chains_completed += 1
                        if hasattr(self, "opportunity_engine") and self.opportunity_engine:
                            self.opportunity_engine.record_settlement(won=True)
                        total_compound_payout = stake_sec * 2.0
                        total_compound_profit = total_compound_payout - self.sec_base_stake
                        self._compound_total_profit += total_compound_profit
                        self.bank_to_reserve(total_compound_profit, source="p2_chain_complete")
                        try:
                            if hasattr(self, "profit_cushion") and self.profit_cushion:
                                self.profit_cushion.bank_secondary(total_compound_profit)
                        except Exception as pc_sec_err:
                            logger.debug(f"Profit cushion secondary final note: {pc_sec_err}")

                        logger.info(
                            f"🏆 [Compound Complete] Chain finished! Total completed={self._compound_chains_completed} / "
                            f"{self._compound_chains_started} started ({self._compound_chains_completed / max(1, self._compound_chains_started) * 100:.1f}%) | "
                            f"Profit banked={total_compound_profit:.2f} KES | 2-round market breather enforced."
                        )
                        
                        alert_msg = (
                            f"🏆 *SECONDARY COMPOUNDING TARGET HIT!* 🏆\n"
                            f"• Round: *#{round_no}* crashed at *{crash_val:.2f}x*\n"
                            f"• Compound Step: *{self.sec_compound_step} / {self.sec_target_rounds}* completed at 2.00x!\n"
                            f"• Ending Stake: *{stake_sec:.2f} KES*\n"
                            f"• Total Session Profit: *{self.engine.profit:+.2f} KES*\n"
                            f"• Total Reserved Profits Banked: *{self.reserved_profits_banked:.2f} KES*\n"
                            f"• Current Balance: *{bal_str}*\n"
                            f"• Action: *Target Hit! Secondary panel betting paused for 2 rounds*."
                        )
                        asyncio.create_task(self.send_telegram_alert(alert_msg, alert_type="win", profit=total_compound_profit))
                    else:
                        profit_portion = stake_sec * (2.00 - 1.0)
                        retain_frac = getattr(self, "sec_profit_retain_fraction", 0.50)
                        banked_profit = round(profit_portion * retain_frac, 2)
                        reinvest_profit = round(profit_portion - banked_profit, 2)
                        self.bank_to_reserve(banked_profit, source="p2_compound_step")
                        next_stake = round(stake_sec + reinvest_profit, 2)
                        self.sec_current_stake = next_stake
                        self.sec_state = "COMPOUNDING"

                        # Phase 2.4: Structured audit log for banking verification
                        logger.info(
                            f"🏦 [Compound Bank] Step {self.sec_compound_step}/{self.sec_target_rounds} | "
                            f"profit={profit_portion:.2f} | banked={banked_profit:.2f} ({retain_frac*100:.0f}%) | "
                            f"reinvested={reinvest_profit:.2f} | next_stake={next_stake:.2f} | "
                            f"cumulative_reserve={self.reserved_profits_banked:.2f}"
                        )
                        
                        alert_msg = (
                            f"📈 *SECONDARY COMPOUND SUCCESS (Profit-Secured)* 📈\n"
                            f"• Round: *#{round_no}* crashed at *{crash_val:.2f}x*\n"
                            f"• Compound Step: *{self.sec_compound_step} / {self.sec_target_rounds}* completed at 2.00x!\n"
                            f"• Banked Profit (50%): *+{banked_profit:.2f} KES* (Total Banked: *{self.reserved_profits_banked:.2f} KES*)\n"
                            f"• Next Stake (Re-investing 50%): *{next_stake:.2f} KES*\n"
                            f"• Target Multiplier: *2.00x*\n"
                            f"• Current Balance: *{bal_str}*\n"
                            f"• Action: Continuing compounding sequence on next round."
                        )
                        asyncio.create_task(self.send_telegram_alert(alert_msg, alert_type="win", profit=banked_profit))
            else:
                logger.warning(f"😭 [Secondary Bet LOST] Round #{round_no}: State={self.sec_state} | Target={target_mult:.2f}x | Stake={stake_sec} KES | Loss=-{stake_sec} KES (Balance: {self.current_balance:.2f} KES)")
                self.sec_state = "FAILED"
                self.sec_configured_multiplier = None
                self.sec_cooldown_rounds = getattr(self, "sec_loss_cooldown_rounds", 3)
                if hasattr(self, "opportunity_engine") and self.opportunity_engine:
                    self.opportunity_engine.record_settlement(won=False)
                self.sec_consecutive_hits = 0
                
                alert_msg = (
                    f"😭 *SECONDARY PANEL BET LOST* 😭\n"
                    f"• Round: *#{round_no}* crashed at *{crash_val:.2f}x* (Target: {target_mult:.2f}x)\n"
                    f"• State during loss: *{self.sec_state}*\n"
                    f"• Stake lost: *{stake_sec:.2f} KES*\n"
                    f"• Current Balance: *{bal_str}*\n"
                    f"• Cooldown Enforced: *{self.sec_cooldown_rounds} rounds lockout* + 2 consecutive >=2.00x hits re-qualification.\n"
                    f"• Action: *Secondary betting STOPPED*. Pending recovery stake queued for Intelligent Layer confirmation."
                )
                asyncio.create_task(self.send_telegram_alert(alert_msg, alert_type="loss"))
                
                if self.recovery_enabled:
                    self._pending_recovery_stake += stake_sec
                    ctrl_cfg = self.config.get("control", {}) if isinstance(self.config.get("control"), dict) else {}
                    unit = max(1.0, float(getattr(self.engine, "base_unit", getattr(self, "min_stake", 1.0)) or 1.0))
                    cap_units = float(getattr(self, "sec_pending_recovery_cap_units", 3.0) or 3.0)
                    max_rec_cap = float(ctrl_cfg.get("max_recovery_stake", 0) or 0) or max(unit * cap_units, 30.0)
                    # Prefer dynamic unit*cap_units when auto-scaled
                    max_rec_cap = max(max_rec_cap, unit * cap_units)
                    if self._pending_recovery_stake > max_rec_cap:
                        logger.info(f"🛡️ [Recovery Cap] Pending recovery stake capped from {self._pending_recovery_stake:.2f} KES to maximum ceiling {max_rec_cap:.2f} KES.")
                        self._pending_recovery_stake = max_rec_cap
                    logger.info(f"⏳ [Intelligent Recovery Buffer] Queued lost secondary stake of {stake_sec:.2f} KES into pending recovery (Total Pending: {self._pending_recovery_stake:.2f} KES). Awaiting high-confidence verified BET signal from Intelligent Layer.")
                else:
                    logger.info(f"ℹ️ [Recovery Disabled] Recovery is disabled by user command. Lost stake of {stake_sec:.2f} KES will not be absorbed into Martingale.")
                # Hygiene: FAILED is terminal for this chain — move to IDLE so flush/activation not blocked
                self.sec_state = "IDLE"
                self.sec_bet_round_no = 0
                self.sec_current_stake = 0.0
                logger.info(f"♻️ [P2 Loss Hygiene] FAILED→IDLE | cooldown={self.sec_cooldown_rounds} lock_until={getattr(self, '_sec_loss_lock_until_round', 0)} pending_rec={self._pending_recovery_stake:.2f}")

        elif self.sec_state == "SKIPPING_ROUND":
            # Advance after the bet-1 round (any later round_no — was exact +1 only → stuck forever)
            _bet_r = int(getattr(self, "sec_bet_round_no", 0) or 0)
            if _bet_r <= 0 or int(round_no) > _bet_r:
                self.sec_state = "COMPOUNDING"
                logger.info(f"📈 [P2] SKIPPING_ROUND → COMPOUNDING (round {round_no} > bet_round {_bet_r})")
            self.sec_compound_step = 0
            logger.info("⏭️ Skipped round ended. Ready to start compounding phase on the next round.")

        # --- 1b. Check Session Profit Targets, Profit Retention & Stop-Loss Locks ---
        session_locked = self.evaluate_session_limits_and_profit_retention(round_no, crash_val)

        # 2. Update Strategy Model & Sequential Class Trajectory
        if hasattr(self, "recent_classes"):
            self.recent_classes.append(crash_to_class(crash_val))

        if hasattr(self, "cold_monitor") and self.cold_monitor:
            try:
                self.cold_monitor.observe_round(round_no, crash_val, self.engine)
            except Exception as cm_err:
                logger.debug(f"ColdPreHitMonitor observe_round error: {cm_err}")

        # Ingest crash into IID Evidence and Sequence Hazard Engines
        if hasattr(self, "iid_engine") and self.iid_engine:
            try:
                self.iid_engine.record_crash(crash_val)
            except Exception as _iid_e:
                logger.debug(f"IID record_crash note: {_iid_e}")
        if hasattr(self, "hazard_engine") and self.hazard_engine:
            try:
                if hasattr(self.hazard_engine, "record_outcome"):
                    self.hazard_engine.record_outcome(crash_val)
                elif hasattr(self.hazard_engine, "evaluate"):
                    self.hazard_engine.evaluate(
                        depth=int(getattr(self.engine, "current_streak", 0) or 0),
                        cold_streak=int(getattr(self.engine, "current_streak", 0) or 0),
                    )
            except Exception as _hz_e:
                logger.debug(f"Hazard record_outcome note: {_hz_e}")

        # Statistical Skepticism: Evaluate cold streak via empirical IID null model
        if hasattr(self, "iid_engine") and self.iid_engine and ended_streak_len >= 5:
            try:
                iid_eval = self.iid_engine.evaluate_cold_streak(ended_streak_len)
                severity = str(iid_eval.get("severity", "NORMAL")).upper()
                iid_strength_map = {
                    "NORMAL": 0.0,
                    "INFO": 0.10,
                    "WARNING": 0.50,
                    "CRITICAL": 1.0,
                }
                self._latest_iid_state = {
                    "state": severity,
                    "evidence": float(iid_eval.get("evidence", iid_strength_map.get(severity, 0.0)) or 0.0),
                    "message": iid_eval.get("message", ""),
                    "severity": severity,
                }
                if iid_eval.get("severity") in ("WARNING", "CRITICAL"):
                    logger.warning(f"📊 [IID Evidence Alert] {iid_eval['message']}")
                else:
                    logger.info(f"📊 [IID Evidence] {iid_eval['message']}")
            except Exception as iid_err:
                logger.debug(f"IID evidence evaluation note: {iid_err}")

        # Autonomous Adaptive Risk Governor Observation & Posture Realignment
        gov_params = None
        if hasattr(self, "governor") and self.governor:
            try:
                curr_bank = float(getattr(self, "current_balance", None) or getattr(self, "dry_run_balance", None) or 2500.0)
                self.governor.set_bankroll(curr_bank)
                self.governor.observe_round({
                    "round_number": round_no,
                    "crash_multiplier": crash_val,
                    "timestamp": datetime.utcnow().isoformat(),
                    "player_count_peak": player_count,
                    "total_win_peak_kes": total_win,
                })
                gov_params = self.governor.effective_params()
                if gov_params.posture == "DEFENSIVE":
                    # Defensive posture can restrict the NEXT sequence
                    if not getattr(self.engine, "active_bet_sequence", False):
                        if self.engine.current_M > gov_params.M:
                            old_m = self.engine.current_M
                            if TMProposal is not None and getattr(self, "authoritative_tm_policy", None) is not None:
                                self._apply_authoritative_tm(
                                    [TMProposal(source="GOVERNOR_DEFENSIVE", proposed_M=int(gov_params.M), reason="defensive_posture")],
                                    reason="governor_defensive",
                                )
                            else:
                                logger.error(f"🛑 [Governor] AuthTM unavailable — refusing direct M mutation ({old_m}->{gov_params.M})")
                            logger.info(f"🛡️ [Governor] Defensive M check {old_m} -> {self.engine.current_M}")
                    self.panel2_enabled = False
                    if getattr(self, "injector", None) is not None and self.injector.is_active_sequence():
                        self.injector.abort_sequence("governor_defensive_posture")
                elif gov_params.posture == "AGGRESSIVE":
                    self.panel2_enabled = True
                    # AGGRESSIVE posture is NOT permitted to dynamically expand current_M
                    logger.debug("🛡️ [Governor] AGGRESSIVE posture: Panel 2 enabled; primary M expansion strictly barred.")
                elif gov_params.posture == "BASELINE":
                    ctrl_cfg = self.config.get("control", {}) if isinstance(self.config.get("control"), dict) else {}
                    self.panel2_enabled = bool(ctrl_cfg.get("panel2_enabled", True))
            except Exception as gov_eval_err:
                logger.debug(f"AdaptiveGovernor round observation error: {gov_eval_err}")

        # Compute Central Sequence Hazard before decision making
        primary_step = self.engine.martingale_step + 1 if (getattr(self.engine, "active_bet_sequence", False) or self.engine.martingale_step > 0) else 0
        seq_hazard = self._safe_hazard_evaluation(primary_step=primary_step)
        hazard_level = str(seq_hazard.get("hazard_level", "NORMAL")).upper()
        hazard_failure_probability = float(seq_hazard.get("prob_sequence_failure", 0.0) or 0.0)
        hazard_coverage = float(seq_hazard.get("capital_coverage_ratio", 999.0) or 999.0)
        # Align with CRA: idle soft underfund is NOT a hard gate. Critical only when
        # level=CRITICAL with material fail_prob, or mid-ladder coverage collapse.
        _hz_active = bool(
            getattr(self.engine, "active_bet_sequence", False)
            or int(getattr(self.engine, "martingale_step", 0) or 0) > 0
        )
        is_seq_hazard_critical = (
            (hazard_level == "CRITICAL" and hazard_failure_probability >= 0.05)
            or (_hz_active and hazard_coverage > 0 and hazard_coverage < 1.0)
        )
        if is_seq_hazard_critical:
            logger.info(
                f"🛡️ [Sequence Hazard Gate Active] {seq_hazard.get('recommended_action')} "
                f"(Coverage={hazard_coverage:.2f}, RuinProb={hazard_failure_probability:.2%})"
            )
        elif hazard_level in ("HIGH", "ELEVATED") or (
            hazard_coverage > 0 and hazard_coverage < 1.20 and not _hz_active
        ):
            logger.info(
                f"🛡️ [Sequence Hazard Advisory] level={hazard_level} "
                f"cov={hazard_coverage:.2f} ruin={hazard_failure_probability:.2%} "
                f"action={seq_hazard.get('recommended_action')} (idle-soft, not blocking entry)"
            )

        self.engine.current_balance = getattr(self, "current_balance", None) or 10000.0
        stake_floor = getattr(self, "min_stake", 1.0)
        try:
            sig, stake, reason = self.engine.observe(
                crash_val, round_no, player_count=player_count, total_win=total_win, total_bets=total_bets
            )
        except TypeError:
            sig, stake, reason = self.engine.observe(crash_val, round_no, player_count=player_count, total_win=total_win)
        # Periodically persist NRO checkpoint (weights + skill history) during live runs
        if (
            int(round_no or 0) > 0
            and int(round_no) % 50 == 0
            and not getattr(self.engine, "_is_backtesting", False)
            and os.environ.get("F35_DISABLE_NRO_CHECKPOINT", "").lower() != "true"
        ):
            _nro_save = getattr(self.engine, "neural_optimizer", None)
            if _nro_save is not None:
                try:
                    _nro_save.save_checkpoint(str(nro_checkpoint_path()))
                except Exception:
                    pass

        # --- FORCE_ACTIVE_SEQUENCE_CONTINUATION ---
        # Live bugfix: mid-sequence WAIT / gate overrides aborted martingale steps.
        # While active_bet_sequence is True, always continue BET until win, frozen M, or hard STOP.
        try:
            if bool(getattr(self.engine, "active_bet_sequence", False)) and str(sig).upper() not in ("BET", "STOP"):
                seq_M = int(getattr(self.engine, "active_seq_M", 0) or getattr(self.engine, "current_M", 10) or 10)
                step = int(getattr(self.engine, "martingale_step", 0) or 0)
                if step < seq_M:
                    actual_start = float(
                        getattr(self.engine, "active_seq_actual_start_stake", 0.0)
                        or getattr(self.engine, "martingale_start_stake", 0.0)
                        or getattr(self.engine, "base_unit", 1.0)
                        or 1.0
                    )
                    doubling = round(actual_start * (2 ** step), 2)
                    dd = float(getattr(self.engine, "active_seq_drawdown", 0.0) or 0.0)
                    target_p = float(getattr(self.engine, "active_seq_target_profit", actual_start) or actual_start)
                    recovery = float(__import__("math").ceil(dd + max(1.0, target_p)))
                    cont_stake = max(doubling, recovery, float(getattr(self, "min_stake", 1.0) or 1.0))
                    sig = "BET"
                    stake = cont_stake
                    reason = (
                        f"[SEQ_LOCK] Forced continuation Step {step + 1}/{seq_M} "
                        f"stake={cont_stake:.2f} (was non-BET mid-sequence)"
                    )
                    logger.warning(
                        f"🔒 [Sequence Lock] Overrode mid-sequence non-BET → BET "
                        f"step={step + 1}/{seq_M} stake={cont_stake:.2f}"
                    )
        except Exception as _seq_lock_err:
            logger.debug(f"Sequence lock continuation note: {_seq_lock_err}")

        # If session is locked by Profit Target or Stop-Loss, override signal and suppress bets
        if session_locked or self.is_profit_target_locked or self.is_stop_loss_locked or not getattr(self.engine, "session_active", True):
            sig = "STOP"
            stake = 0.0
            reason = self.session_lock_reason or "Session is locked."
            self.last_signal = "STOP"
            self.last_stake = 0.0
            self.last_reason = reason
            self.sec_state = "IDLE"
            if getattr(self, "injector", None) is not None and self.injector.is_active_sequence():
                logger.warning("💉 [Injector] Session locked or inactive but injector active. Aborting orphaned sequence.")
                self.injector.abort_sequence("session_locked_or_inactive")
            logger.info(f"🛑 [Session Lock Guard] Signal locked to STOP: {reason}")

        # Synchronize sequence contract if sequence is active
        self._sync_sequence_contract()

        # =====================================================================
        # CAPITAL RISK AUTHORITY — PRIMARY DECISION FUSION
        # =====================================================================
        cra_decision = None
        try:
            cra_bal = self._get_authoritative_balance()
            cra_peak = self._get_peak_balance(cra_bal)
            cra_dd = self._get_drawdown_pct(cra_bal, cra_peak)
            cra_context = {
                "balance": cra_bal,
                "peak_balance": cra_peak,
                "drawdown_pct": cra_dd,
                "current_step": primary_step,
                "active_sequence": bool(getattr(self.engine, "active_bet_sequence", False)),
                "proposed_stake": float(stake),
                "hazard": seq_hazard,
                "iid": self._safe_iid_state(ended_streak_len),
                "trajectory": self._safe_trajectory_state(cra_bal),
                "opportunity": (
                    {
                        "selected_target": getattr(self.last_opportunity_decision, "selected_target", 2.0),
                        "fire": bool(getattr(self.last_opportunity_decision, "fire", False)),
                        "quality": getattr(
                            self.last_opportunity_decision.quality, "value",
                            str(getattr(self.last_opportunity_decision, "quality", "NONE")),
                        ),
                        "score": float(getattr(self.last_opportunity_decision, "opportunity_score", 0.0) or 0.0),
                    }
                    if self.last_opportunity_decision
                    else {
                        "selected_target": 2.0,
                        "fire": False,
                        "quality": "NONE",
                        "score": 0.0,
                    }
                ),
                "governor_posture": getattr(self.governor, "current_posture", "BASELINE") if getattr(self, "governor", None) else "BASELINE",
            }
            cra_decision = self.capital_risk.evaluate(cra_context)
            self.last_capital_risk_decision = cra_decision
        except Exception as cra_eval_err:
            logger.error(f"❌ [CapitalRiskAuthority] Evaluation error: {cra_eval_err}", exc_info=True)
            cra_decision = None

        # =====================================================================
        # CAPITAL AUTHORITY — EARLY PASS (telemetry + catastrophic safety only)
        # Harmony: admission / budget clamps deferred until AFTER stake-shaping.
        # =====================================================================
        self._agm_signal_at_observe = sig
        self._agm_stake_at_observe = float(stake) if stake else 0.0
        if cra_decision is not None:
            cra_action = cra_decision.action
            logger.info(
                f"🧪 [CRA EARLY/TELEMETRY] Action={cra_decision.action.value} | "
                f"MaxStake={cra_decision.max_stake:.2f} KES | "
                f"Risk={cra_decision.risk_level.value} | "
                f"Code={getattr(cra_decision, 'reason_code', '')} | "
                f"Reason: {cra_decision.reason}"
            )
            if getattr(self.engine, "active_bet_sequence", False):
                if cra_action in (CapitalAction.STOP, CapitalAction.FREEZE):
                    sig = "STOP"
                    stake = 0.0
                    reason = self._tag_reason(
                        getattr(cra_decision, "reason_code", f"CRA_{cra_action.value}"),
                        f"CAPITAL_AUTHORITY_{cra_action.value}: {cra_decision.reason}",
                    )
                    logger.warning(
                        f"🛑 [Capital Authority EARLY] Blocked active-sequence exposure: "
                        f"{cra_decision.reason}"
                    )

        # --- Capture Sequence Entry Context when a new Martingale sequence starts ---
        if sig == "BET" and stake > 0 and getattr(self.engine, "martingale_step", 0) == 0:
            self._seq_entry_T = self.engine.current_T
            self._seq_entry_streak = self.engine.current_streak
            self._seq_entry_disparity = getattr(self.engine, "last_disparity", 0.0)
            if getattr(self.engine, "is_exploitation_shift", False):
                self._seq_trigger_reason = "exploitation_shift"
            elif self._pending_recovery_stake > 0 and abs(stake - getattr(self.engine, "base_unit", 1.0)) > 0.01:
                self._seq_trigger_reason = "recovery"
            elif getattr(self, "bypass_agm_signal", False):
                self._seq_trigger_reason = "bypass"
            else:
                self._seq_trigger_reason = "T_reached"

        # Update persistent regime state & session cooldown
        comp_raw = getattr(self.engine, "last_composite", None) or {}
        raw_action = comp_raw.get("action", "STANDARD")
        raw_strength = float(comp_raw.get("signal_strength", 0.0))
        if hasattr(self, "regime_persistence") and self.regime_persistence:
            self.regime_persistence.observe(raw_action, raw_strength, round_no)
        if hasattr(self, "session_cooldown") and self.session_cooldown:
            self.session_cooldown.observe_round(crash_val, round_no)

        # Quick-fire Secondary Panel activation for sustained hot regimes with strict safety gates
        comp_action = comp_raw.get("action", "STANDARD")
        comp_strength = raw_strength
        
        primary_step = self.engine.martingale_step + 1 if (getattr(self.engine, "active_bet_sequence", False) or self.engine.martingale_step > 0) else 0
        max_allowed_step = getattr(self, "sec_max_primary_step_allowed", 2)
        require_idle = getattr(self, "sec_require_primary_idle", False)
        primary_allowed = (primary_step == 0) or (primary_step <= max_allowed_step and not require_idle)
        # P2 quality: block new P2 seed when P1 mid-ladder beyond configured step (data: P2 EV weak mid-ladder)
        try:
            prec = self._precision_cfg() if hasattr(self, "_precision_cfg") else {}
            block_at = int(prec.get("p2_block_primary_step", 2) or 2)
            if primary_step >= max(1, block_at + 1):
                primary_allowed = False
        except Exception:
            pass
        
        is_cooldown_cleared = (self.sec_cooldown_rounds == 0)
        is_requalified = self.is_secondary_requalified()
        is_forced = getattr(self, "sec_force_override", False)

        # Evaluate Gamma-Poisson overload and session cooldown gates
        overload_report = self.overload_detector.evaluate() if hasattr(self, "overload_detector") and self.overload_detector else None
        is_overloaded = overload_report.is_overloaded if overload_report else False

        # Phase 1.2: Direct tail gap ratio hard circuit-breaker (ratio >= 5.0)
        _fast_ratio_overload = False
        _fast_ratio_diag = ""
        try:
            _ratios = {}
            for _k in (8, 9, 10):
                _exp = self.engine.expected_gap(_k) if hasattr(self.engine, "expected_gap") else 0.0
                _live = self.engine.live_cold_gap(_k) if hasattr(self.engine, "live_cold_gap") else 0.0
                if _exp and _exp > 0:
                    _ratios[_k] = _live / _exp
            _max_ratio = max(_ratios.values()) if _ratios else 0.0
            if _max_ratio >= 5.0:
                _fast_ratio_overload = True
                _worst_k = max(_ratios, key=_ratios.get)
                _fast_ratio_diag = f"max gap ratio {_max_ratio:.2f} (class {_worst_k})"
        except Exception as _oe:
            logger.debug(f"[Overload Gate] Ratio probe note: {_oe}")

        if _fast_ratio_overload:
            is_overloaded = True

        is_sess_cooldown = self.session_cooldown.is_active if hasattr(self, "session_cooldown") and self.session_cooldown else False

        if is_overloaded:
            diag_reason = _fast_ratio_diag if _fast_ratio_overload else (overload_report.reason if overload_report else "Overload")
            logger.info(f"🛡️ [Overload Gate Active] Tail drought alert: {diag_reason}")
            if self.sec_state in ("WAITING_BET_1",):
                self.sec_state = "IDLE"
            self.engine.is_exploitation_shift = False

        if is_sess_cooldown:
            logger.info(f"⏳ [Session Cooldown Active] Halting secondary arming: {self.session_cooldown.state.reason} ({self.session_cooldown.state.rounds_remaining} rounds remaining)")

        # Central Capital Authority Gate for Secondary Panel
        secondary_capital_allowed = True
        if self.last_capital_risk_decision is not None:
            secondary_capital_allowed = (
                self.last_capital_risk_decision.risk_level not in (RiskLevel.HIGH, RiskLevel.EXTREME)
                and self.last_capital_risk_decision.risk_budget_fraction >= 0.50
                and self.last_capital_risk_decision.allow_secondary
            )
        if not secondary_capital_allowed:
            logger.info("🛡️ [Secondary Capital Gate] Secondary panel denied by CapitalRiskAuthority.")
            if self.sec_state in ("WAITING_BET_1",):
                self.sec_state = "IDLE"

        # Secondary Panel arming: requires confirmed persistent regime, clear overload / session gates, non-critical hazard, and CRA permission
        persistent_exploit = self.regime_persistence.is_exploit() if hasattr(self, "regime_persistence") and self.regime_persistence else (comp_action in ("EXPLOIT_MILD", "EXPLOIT_AGGRESSIVE"))
        # Auto-heal sticky FAILED once cooldown has elapsed
        if self.sec_state == "FAILED" and is_cooldown_cleared:
            self.sec_state = "IDLE"
            logger.info("♻️ [P2 Auto-Heal] FAILED → IDLE after cooldown cleared")
            try:
                self.maybe_topup_p2_from_profits()
            except Exception:
                pass

        # Soft requalify: if rolling window has any >=2x OR consecutive hits, treat as ready
        soft_requal = is_requalified
        if not soft_requal and is_cooldown_cleared:
            recent = list(getattr(self.engine, "recent_crashes", []) or [])
            if recent and any(c >= 2.0 for c in recent[-3:]):
                soft_requal = True

        # Activation paths:
        #   A) Forced override
        #   B) Exploit regime (legacy high-confidence)
        #   C) Steady-state: IDLE + cooldown clear + soft requal + capital OK
        #      (P2 compounds independently of T-gate; does not wait for P1 profits)
        # P2 is small independent capital — mild overload/cluster must NOT silence compounding.
        # Hard-block P2 only on extreme hazard / CRA denial / session cooldown.
        _p2_hard_overload = False
        try:
            if overload_report is not None:
                _sev = str(getattr(overload_report, "severity", "") or getattr(overload_report, "level", "") or "").upper()
                _score = float(getattr(overload_report, "score", 0.0) or getattr(overload_report, "overload_score", 0.0) or 0.0)
                _p2_hard_overload = (_sev in ("EXTREME", "CRITICAL", "HIGH") and _score >= 1.5) or _score >= 2.5
        except Exception:
            _p2_hard_overload = False

        steady_ok = (
            is_cooldown_cleared
            and soft_requal
            and primary_allowed
            and not _p2_hard_overload
            and not is_sess_cooldown
            and not is_seq_hazard_critical
            and secondary_capital_allowed
            and self.panel2_enabled
        )
        exploit_ok = (
            persistent_exploit
            and comp_strength > 0.45
            and steady_ok
        )
        if (
            (is_forced and secondary_capital_allowed and not is_seq_hazard_critical and self.panel2_enabled)
            or exploit_ok
            or (steady_ok and self.sec_state in ("IDLE", "COMPLETED", "FAILED"))
        ):
            if self.sec_state in ("IDLE", "COMPLETED", "FAILED"):
                if is_forced or primary_allowed:
                    # Ensure capital exists before arming
                    try:
                        if float(getattr(self, "p2_generation_budget", 0.0) or 0.0) < float(getattr(self, "min_stake", 1.0)):
                            self.bootstrap_panel2_capital(reason="pre_arm")
                    except Exception:
                        pass
                    self.engine.is_exploitation_shift = True
                    self.sec_state = "WAITING_BET_1"
                    self._compound_chains_started = int(getattr(self, "_compound_chains_started", 0) or 0) + 1
                    try:
                        self._sec_last_chain_round = int(round_no)
                    except Exception:
                        pass
                    logger.info(
                        f"🔥 [Secondary Activation] regime={comp_action} strength={comp_strength:.2f} "
                        f"primary_step={primary_step} budget={getattr(self, 'p2_generation_budget', 0):.2f} "
                        f"→ WAITING_BET_1 (chains={self._compound_chains_started})"
                    )
                else:
                    logger.info(
                        f"⏳ [Secondary Gated] cooldown={self.sec_cooldown_rounds} "
                        f"requal={soft_requal} primary_step={primary_step} allowed={primary_allowed}"
                    )

        # Periodic Auto-Calibration of Pattern Tracker every 500 rounds
        if round_no % 500 == 0:
            if hasattr(self.engine, "pattern_tracker") and self.engine.pattern_tracker:
                try:
                    calib_res = self.engine.pattern_tracker.calibrate_from_recent_buffer()
                    p_thresh = calib_res.get("calibrated_threshold", 0.70)
                    prec = calib_res.get("best_precision", 0.0)
                    stats = calib_res.get("stats", {})
                    logger.info(f"🧠 [Auto-Calibration] Periodic pattern tracker calibration at round #{round_no}: {calib_res}")
                    asyncio.create_task(self.send_telegram_alert(
                        f"🧠 *PERIODIC PATTERN TRACKER CALIBRATION (Round #{round_no})* 🧠\n\n"
                        f"• *Optimal Similarity Threshold:* `{p_thresh:.2f}`\n"
                        f"• *Validation Precision:* `{prec*100:.1f}%`\n"
                        f"• *Historical Sample Bets:* `{stats.get('bets', 0)}` (Wins: `{stats.get('wins', 0)}`)\n"
                        f"• *Status:* Actively calibrated and applied."
                    ))
                except Exception as e:
                    logger.debug(f"Auto-calibration note: {e}")

        # Rolling Drawdown Protection Monitor with Configurable Thresholds & Alerts
        if not hasattr(self, "_peak_balance"):
            self._peak_balance = self.current_balance or 1000.0
        if self.current_balance and self.current_balance > self._peak_balance:
            self._peak_balance = self.current_balance
            if getattr(self, "_drawdown_alert_active", False):
                self._drawdown_alert_active = False
                logger.info(f"🎉 [Drawdown Guard] Balance recovered to new peak ({self._peak_balance:.2f} KES). Drawdown alert cleared.")

        # Configuration Drift Check (Periodically every 5 rounds or upon changes)
        if round_no % 5 == 0:
            self.check_config_drift(notify_telegram=True)
        
        current_bal = self.current_balance or 1000.0
        ctrl_cfg = self.config.get("control", {}) if isinstance(self.config.get("control"), dict) else {}
        dd_threshold = float(ctrl_cfg.get("drawdown_threshold", 0.15))
        dd_scale = float(ctrl_cfg.get("drawdown_scale", 0.80))
        
        if self._peak_balance > 0:
            dd_pct = (self._peak_balance - current_bal) / self._peak_balance
            if dd_pct > dd_threshold:
                # Scale down base stake during severe drawdown to protect capital
                self.engine.stake_multiplier_override = min(getattr(self.engine, "stake_multiplier_override", 1.0), dd_scale)
                logger.info(f"🛡️ [Drawdown Guard] Drawdown={dd_pct*100:.1f}% > {dd_threshold*100:.1f}%. Applied {dd_scale:.2f}x stake dampener for capital protection.")
                if hasattr(self, "trajectory_analyzer") and self.trajectory_analyzer:
                    try:
                        self.trajectory_analyzer.record_dampener_activation(
                            round_number=round_no,
                            step=getattr(self.engine, "martingale_step", 0),
                            stake_before=float(getattr(self.engine, "base_unit", 1.0)),
                            stake_after=float(getattr(self.engine, "base_unit", 1.0)) * dd_scale,
                            balance=current_bal,
                            reason="drawdown_guard_dampener"
                        )
                    except Exception:
                        pass
                
                # Send alert once per drawdown event cycle
                if not getattr(self, "_drawdown_alert_active", False):
                    self._drawdown_alert_active = True
                    asyncio.create_task(self.send_telegram_alert(
                        f"🛡️ *CAPITAL PROTECTION ALERT: DRAWDOWN TRIGGERED* 🛡️\n\n"
                        f"• *Current Drawdown:* `{dd_pct*100:.1f}%` (Threshold: `{dd_threshold*100:.1f}%`)\n"
                        f"• *Current Balance:* `{current_bal:.2f} KES` (Peak: `{self._peak_balance:.2f} KES`)\n"
                        f"• *Safety Measure:* Base stake scaled by `{dd_scale:.2f}x` dampener to preserve bankroll."
                    ))
            elif dd_pct <= dd_threshold * 0.5:
                self._drawdown_alert_active = False

        # Record prediction into SQLite
        try:
            db_manager.insert_prediction(
                round_no=round_no,
                signal=sig,
                stake=stake,
                reason=reason,
                T=self.engine.current_T,
                M=self.engine.current_M,
                disparity=getattr(self.engine, "last_disparity", 0.0)
            )
        except Exception as db_err:
            logger.error(f"Failed to insert prediction into SQLite: {db_err}")
        
        # 2.5 Harmonic Panel Independence:
        # Note: Concurrent hot bet override that previously forced Primary Panel into Martingale Step 1
        # at streak 0 during secondary panel activation has been eliminated.
        # Primary Panel exclusively triggers when its statistical streak >= dynamic T condition is satisfied,
        # while Secondary Panel independently exploits hot surges and compounding.
        
        # Apply Telegram-triggered AGM bypass logic if enabled
        if self.bypass_agm_signal and not self.engine.active_bet_sequence and self.engine.current_streak >= self.engine.current_T:
            balance = getattr(self, "current_balance", None) or getattr(self.engine, "current_balance", 10000.0)
            start_stake, eff_M, intel_reason = self.engine.compute_intelligent_martingale_parameters(
                balance=balance
            )
            if start_stake >= stake_floor and eff_M >= 1:
                if TMProposal is not None and getattr(self, "authoritative_tm_policy", None) is not None:
                    self._apply_authoritative_tm(
                        [TMProposal(source="AGM_BYPASS", proposed_M=int(eff_M), reason="bypass_entry")],
                        reason="agm_bypass",
                    )
                else:
                    logger.error(f"🛑 [AGM Bypass] AuthTM unavailable — refusing direct M mutation (retaining M={self.engine.current_M})")
                self.engine.active_bet_sequence = True
                self.engine.martingale_step = 0
                self.engine.martingale_start_stake = start_stake
                self._seq_entry_T = self.engine.current_T
                self._seq_entry_streak = self.engine.current_streak
                self._seq_entry_disparity = getattr(self.engine, "last_disparity", 0.0)
                self._seq_trigger_reason = "bypass"
                
                sig = "BET"
                stake = self.engine.martingale_start_stake
                reason = f"🚀 AGM Bypass Active! Streak {self.engine.current_streak} >= T={self.engine.current_T} | Bypassing AGM signals | Step 1/{self.engine.current_M} | {intel_reason}"
                
                self.engine.last_signal = sig
                self.engine.last_reason = reason
                logger.info(f"⚡ [BYPASS TRIGGERED] Bypassed AGM signal with forced BET. Stake: {stake:.2f} KES.")

        # --- VATAR Signal Confirmation Hierarchy: Persistence Filter & Class J Trend Confirmation ---
        vatar_cfg = self.config.get("vatar") if isinstance(self.config.get("vatar"), dict) else {}
        vatar_enabled = bool(vatar_cfg.get("enabled", False))
        if vatar_enabled:
            persistence_required = int(vatar_cfg.get("persistence_required", 2))
            persistence_window = int(vatar_cfg.get("persistence_window", 3))
            class_j_min_freq = float(vatar_cfg.get("class_j_min_freq", 0.10))

            if not hasattr(self, "_signal_history") or self._signal_history.maxlen != persistence_window:
                self._signal_history = deque(maxlen=persistence_window)
            self._signal_history.append(sig)

            if sig == "BET" and not self.engine.active_bet_sequence and getattr(self, "sg_blocks_new_sequence", lambda: False)():
                sig = "WAIT"
                stake = 0.0
                reason = (reason + " | " if reason else "") + "[SG_FREEZE] Settlement guard freeze — reconcile bank vs ledger (/sg_clear)"
            if sig == "BET" and not self.engine.active_bet_sequence:
                # 1. Multi-Stage Persistence Confirmation
                recent_bets_count = sum(1 for s in self._signal_history if s == "BET")
                if recent_bets_count < persistence_required:
                    sig = "WAIT"
                    stake = 0.0
                    reason = self._tag_reason("VATAR_PERSISTENCE", f"Persistence filter: {recent_bets_count}/{persistence_window} BET signals, awaiting confirmation")
                    logger.info(f"🛑 [Signal Persistence Filter] Overrode BET to WAIT: {recent_bets_count}/{persistence_window} active BET signals")

                # 2. Class J (2.0x-3.0x) Short-Term Trend Confirmation / Veto
                recent_crashes_list = list(self.engine.recent_crashes)
                if sig == "BET" and len(recent_crashes_list) >= 20 and hasattr(self.engine, "get_class"):
                    recent_20 = recent_crashes_list[-20:]
                    classes_20 = [self.engine.get_class(c) for c in recent_20]
                    j_count = sum(1 for cls_name in classes_20 if cls_name == "J")
                    j_freq = j_count / 20.0
                    if j_freq < class_j_min_freq:
                        sig = "WAIT"
                        stake = 0.0
                        reason = self._tag_reason("VATAR_CLASS_J_DROUGHT", f"Class J drought veto: freq={j_freq*100:.1f}% < {class_j_min_freq*100:.1f}%")
                        logger.info(f"🛑 [Class J Trend Veto] Overrode BET to WAIT due to Class J drought ({j_freq*100:.1f}% < {class_j_min_freq*100:.1f}%)")

        # --- Multi-Strategy Ensemble Confirmator (Adaptive EMA Crossover with Volatility Outlier Capping) ---
        ens_cfg = self.config.get("ensemble") if isinstance(self.config.get("ensemble"), dict) else {}
        ens_enabled = bool(ens_cfg.get("enabled", False))
        # Never veto active Martingale sequences, recovery bets, or pure Martingale mode
        if sig == "BET" and ens_enabled and not getattr(self.engine, "pure_martingale", False) and self._pending_recovery_stake == 0 and not self.engine.active_bet_sequence:
            fast_window = int(ens_cfg.get("fast_window", 5))
            slow_window = int(ens_cfg.get("slow_window", 20))

            # Dynamic Volatility-Adaptive Outlier Cap:
            # Scale cap dynamically using the rolling 90th percentile of recent crash distribution
            # bounded between 3.0x (safe floor) and 15.0x (volatility ceiling)
            if len(recent_crashes_list) >= 30:
                sample_p90 = sorted(recent_crashes_list[-50:])
                idx = int(len(sample_p90) * 0.90)
                dynamic_cap = max(3.0, min(15.0, float(sample_p90[min(idx, len(sample_p90) - 1)])))
            else:
                dynamic_cap = float(ens_cfg.get("outlier_cap", 5.0))

            # Cap outliers using dynamic volatility threshold
            recent_capped = [min(c, dynamic_cap) for c in recent_crashes_list]
            if len(recent_capped) >= slow_window:
                # Exponential Moving Average (EMA) computation for lower lag & faster regime reaction
                alpha_fast = 2.0 / (fast_window + 1.0)
                alpha_slow = 2.0 / (slow_window + 1.0)

                # Initialize EMA with initial seed value
                ema_fast = recent_capped[-slow_window]
                ema_slow = recent_capped[-slow_window]
                for val in recent_capped[-slow_window:]:
                    ema_fast = (val * alpha_fast) + (ema_fast * (1.0 - alpha_fast))
                    ema_slow = (val * alpha_slow) + (ema_slow * (1.0 - alpha_slow))

                if ema_fast <= ema_slow:
                    sig = "WAIT"
                    stake = 0.0
                    reason = f"Ensemble EMA veto: fast EMA ({ema_fast:.2f}, w={fast_window}) <= slow EMA ({ema_slow:.2f}, w={slow_window}) [Cap: {dynamic_cap:.1f}x]"
                    logger.info(f"🛑 Ensemble EMA veto applied: {reason}")

        # --- Walk-Forward Validation Defensive Adjustment ---
        if sig == "BET" and getattr(self, "defensive_mode", False) and not self.engine.active_bet_sequence:
            # Scale stake defensively by 0.7x when walk-forward precision is low
            stake = max(stake_floor, round(stake * 0.70, 2))
            reason += " (Walk-forward defensive scaling 0.70x)"
            logger.info(f"🛡️ [Defensive Posture] Scaled stake down to {stake} KES due to low walk-forward precision")

        # --- Entry defensive scale only (no upscale from rolling p — ECE is poor) ---
        # Sequence unit already set by fractional Kelly in get_scaled_parameters.
        # Mid-ladder stakes must remain pure doubles — never touch active sequences.
        if sig == "BET" and stake > 0 and not self.engine.active_bet_sequence:
            if bool(getattr(self, "kelly_allow_entry_defensive", True)):
                try:
                    cal_prob = float(self.get_calibrated_win_probability("BET") or 0.0)
                except Exception:
                    cal_prob = 0.5
                baseline_prob = float((self.config.get("kelly") or {}).get("baseline_hit_prob", 0.485) or 0.485)
                floor_m = float(getattr(self, "kelly_entry_defensive_floor", 0.70) or 0.70)
                if cal_prob < 0.42:
                    kelly_multiplier = max(floor_m, 1.0 - 0.25 * ((baseline_prob - cal_prob) / max(baseline_prob, 1e-6)))
                    old_s = stake
                    stake = max(stake_floor, round(stake * kelly_multiplier, 2))
                    if stake < old_s - 1e-9:
                        reason += f" (Kelly defensive p={cal_prob:.3f}, mult={kelly_multiplier:.2f})"

        # --- Depth-Win & Sequence Pattern Empirical Confidence Adjustment ---
        depth_conf_mult = 1.0
        if sig == "BET" and stake > 0 and not self.engine.active_bet_sequence:
            try:
                comp = getattr(self.engine, "last_composite", None) or {}
                eti_val = comp.get("eti", {}).get("eti", 0.0) if isinstance(comp.get("eti"), dict) else 0.0
                crashes = list(self.engine.recent_crashes)
                sma5_val = sum(crashes[-5:]) / 5.0 if len(crashes) >= 5 else 1.5
                action_val = str(comp.get("action", "STANDARD"))
                conf_cfg = self.config.get("confidence", {}) if isinstance(self.config.get("confidence"), dict) else {}
                
                # 1. Depth-win Bayesian confidence multiplier
                depth_conf_mult = self.depth_tracker.get_stake_multiplier(
                    1, eti_val, sma5_val, action_val, cfg=conf_cfg,
                    entry_T=self._seq_entry_T,
                    trigger_reason=self._seq_trigger_reason
                )
                
                # 2. Sequential class pattern recommendation for initial entry (Step 0)
                seq_mult = 1.0
                if hasattr(self, "seq_pattern_tracker") and self.seq_pattern_tracker and len(self.recent_classes) >= self.seq_pattern_tracker.min_ngram:
                    seq_rec = self.seq_pattern_tracker.get_stake_scale_recommendation(
                        list(self.recent_classes),
                        depth=1,
                        step_in_martingale=0,
                        cfg=conf_cfg
                    )
                    seq_mult = float(seq_rec.get("multiplier", 1.0))
                    if seq_mult != 1.0:
                        logger.info(f"🧩 [Sequence Pattern] {seq_rec.get('explanation')}")

                combined_conf_mult = round(float(depth_conf_mult) * float(seq_mult), 2)
                # PRECISION: defensive only — never upsize entry from depth/seq confidence
                if combined_conf_mult > 1.0:
                    logger.info(
                        f"🛡️ [Pattern Intelligence] Upsize blocked {combined_conf_mult:.2f}x → 1.00x "
                        f"(Depth={depth_conf_mult:.2f}, Seq={seq_mult:.2f})"
                    )
                    combined_conf_mult = 1.0
                if combined_conf_mult < 1.0 - 1e-9:
                    old_stk = stake
                    bounded_stake = self._apply_intelligence_multiplier(
                        stake, combined_conf_mult, "Pattern Intelligence", minimum=stake_floor
                    )
                    stake = min(float(getattr(self, "max_start_stake_cap", bounded_stake) or bounded_stake), bounded_stake)
                    reason += f" | PatternDefend {combined_conf_mult:.2f}x (Depth: {depth_conf_mult:.2f}x, Seq: {seq_mult:.2f}x) [{old_stk}->{stake} KES]"
                    logger.info(
                        f"🧠 [Pattern Intelligence] Defensive mult {combined_conf_mult:.2f}x: "
                        f"stake {old_stk}->{stake} KES (Action: {action_val}, ETI: {eti_val:.1f}, SMA5: {sma5_val:.2f})"
                    )
            except Exception as dt_mult_err:
                logger.debug(f"Depth/Sequence tracker multiplier calculation note: {dt_mult_err}")

        # --- Chaos Step 1 Attractor & Butterfly Catalyst Intelligence ---
        if sig == "BET" and stake > 0 and not self.engine.active_bet_sequence:
            try:
                comp = getattr(self.engine, "last_composite", None) or {}
                eti_val = comp.get("eti", {}).get("eti", 0.0) if isinstance(comp.get("eti"), dict) else 0.0
                crashes = list(self.engine.recent_crashes)
                sma5_val = sum(crashes[-5:]) / 5.0 if len(crashes) >= 5 else 1.5
                action_val = str(comp.get("action", "STANDARD"))
                conf_cfg = {
                    **(self.config.get("confidence", {}) if isinstance(self.config.get("confidence"), dict) else {}),
                    **(self.config.get("chaos", {}) if isinstance(self.config.get("chaos"), dict) else {})
                }
                round_no = getattr(self, "current_round_no", 0)

                if hasattr(self, "chaos_step_classifier") and self.chaos_step_classifier and len(self.recent_classes) >= self.chaos_step_classifier.min_ngram:
                    chaos_advice = self.chaos_step_classifier.advise_step_stake(
                        step=1,
                        proposed_stake=stake,
                        available_balance=self.current_balance,
                        base_unit=self.engine.base_unit,
                        max_M=self.engine.current_M,
                        classes_seq=list(self.recent_classes),
                        current_round=round_no,
                        eti=eti_val,
                        sma5=sma5_val,
                        action=action_val,
                        stake_floor=stake_floor,
                        max_start_stake_cap=self.max_start_stake_cap,
                        cfg=conf_cfg,
                        locked_mult=getattr(self, "_seq_size_mult", None),
                    )
                    adv_stake = float(chaos_advice.get("advised_stake", stake))
                    self._last_dampen_tier = str(chaos_advice.get("tier") or chaos_advice.get("mode") or "none")
                    if adv_stake != stake:
                        old_stk = stake
                        stake = self._defensive_stake_only(adv_stake, stake, stake_floor, "Chaos Step Advisor")
                        if stake < old_stk - 1e-9:
                            # Lock graded mult for the rest of this sequence (place/settle identity)
                            try:
                                self._seq_size_mult = float(chaos_advice.get("multiplier") or 1.0)
                            except Exception:
                                self._seq_size_mult = None
                            reason += f" | {chaos_advice.get('mode')} [{old_stk}->{stake} KES]"
                            logger.info(f"🦋 [Chaos Step Advisor] {chaos_advice.get('explanation')}")
            except Exception as chaos_err:
                logger.debug(f"Chaos step 1 advice note: {chaos_err}")

        # --- Cold Pre-Hit Metrics & Deep Pattern Trap Intelligence ---
        if sig == "BET" and stake > 0 and not self.engine.active_bet_sequence:
            try:
                if hasattr(self, "cold_monitor") and self.cold_monitor and self.cold_monitor.enabled:
                    cold_adv = self.cold_monitor.advise_entry_and_staking(
                        engine=self.engine,
                        proposed_stake=stake,
                        available_balance=self.current_balance,
                        base_T=self.engine.base_T,
                        current_T=self.engine.current_T,
                        base_M=self.engine.base_M,
                        current_M=self.engine.current_M,
                        stake_floor=stake_floor,
                        max_start_stake_cap=self.max_start_stake_cap
                    )
                    cold_adv_stake = float(cold_adv.get("advised_stake", stake))
                    cold_t_adj = int(cold_adv.get("t_adjustment", 0))

                    if cold_adv_stake != stake:
                        old_stk = stake
                        stake = self._defensive_stake_only(
                            cold_adv_stake, stake, stake_floor, "Cold Pre-Hit Advisor"
                        )
                        if stake < old_stk - 1e-9:
                            reason += f" | {cold_adv.get('risk_tier')} [{old_stk}->{stake} KES]"
                            logger.info(f"❄️ [Cold Pre-Hit Advisor] {cold_adv.get('explanation')}")

                    if cold_t_adj != 0:
                        old_t = self.engine.current_T
                        # Only permit cold monitor to defensively raise T or maintain it; never lower authoritative dynamic T
                        advised_t = int(cold_adv.get("advised_T", old_t))
                        if advised_t > old_t:
                            if TMProposal is not None and getattr(self, "authoritative_tm_policy", None) is not None:
                                self._apply_authoritative_tm(
                                    [TMProposal(source="COLD_MONITOR", proposed_T=advised_t, reason="defensive_t_raise")],
                                    reason="cold_monitor",
                                )
                            else:
                                logger.error(f"🛑 [Cold Monitor] AuthTM unavailable — refusing direct T mutation ({old_t}->{advised_t})")
                            reason += f" | T Adjusted {old_t}->{self.engine.current_T}"
                            logger.info(f"❄️ [Cold Monitor T Adjustment] Authoritative T raised from {old_t} to {self.engine.current_T} ({cold_adv.get('risk_tier')})")
                        else:
                            logger.info(f"❄️ [Cold Monitor T Advisory] Suggested T={advised_t} <= current {old_t}; preserved authoritative dynamic T={old_t}")
            except Exception as cold_adv_err:
                logger.debug(f"Cold pre-hit advisor note: {cold_adv_err}")

        # --- Secondary panel: NEVER force-on from depth confidence (precision policy) ---
        # P2 entry only via IDLE→WAITING through normal sieve (are_secondary_metrics_aligned).
        if sig == "BET" and not self.engine.active_bet_sequence and self.panel2_enabled:
            pi = self.config.get("precision_intelligence") if isinstance(self.config.get("precision_intelligence"), dict) else {}
            if bool(pi.get("p2_force_on_depth_conf", False)):
                if getattr(self, "sec_state", "IDLE") in ("IDLE", "COMPLETED", "FAILED"):
                    if depth_conf_mult >= 1.20:
                        logger.info(
                            f"🔥 [High-Confidence Primary Step] P2 force enabled by config "
                            f"(DepthConf={depth_conf_mult:.2f}x)"
                        )
                        self.engine.is_exploitation_shift = True
                        self.sec_state = "WAITING_BET_1"
            elif depth_conf_mult >= 1.20:
                logger.info(
                    f"🛡️ [Precision] P2 force-on suppressed (DepthConf={depth_conf_mult:.2f}x) — "
                    f"secondary must pass sieve independently"
                )

        # --- Balance & Drawdown Scaling ---
        if sig == "BET" and stake > 0 and not self.engine.active_bet_sequence and self.current_balance is not None and self.opening_balance is not None and self.opening_balance > 0:
            drawdown_pct = (self.opening_balance - self.current_balance) / self.opening_balance
            
            # Read drawdown scaling settings from config
            dd_cfg = self.config.get("drawdown") if isinstance(self.config.get("drawdown"), dict) else (
                self.config.get("strategy", {}).get("drawdown", {}) if isinstance(self.config.get("strategy", {}).get("drawdown"), dict) else {}
            )
            dd_threshold = float(dd_cfg.get("threshold", 0.10))
            min_scale = float(dd_cfg.get("min_scale", 0.50))
            dd_multiplier = float(dd_cfg.get("multiplier", 2.0))

            if drawdown_pct > dd_threshold:
                scale_factor = max(min_scale, 1.0 - drawdown_pct * dd_multiplier)
                stake = max(stake_floor, round(stake * scale_factor, 2))
                reason += f" (scaled by {scale_factor:.2f} due to drawdown {drawdown_pct*100:.1f}%)"
                logger.info(f"💸 Stake scaled to {stake} KES due to drawdown {drawdown_pct*100:.1f}% (min_scale={min_scale}, mult={dd_multiplier})")

        # --- Active Martingale Sequence Doubling Progression & Chaos Step Advisor Modulation ---
        if sig == "BET" and self.engine.active_bet_sequence:
            actual_start = getattr(self.engine, "active_seq_actual_start_stake", 0.0) or self.engine.martingale_start_stake
            doubling_stake = round(actual_start * (2 ** self.engine.martingale_step), 2)
            seq_drawdown = getattr(self.engine, "active_seq_drawdown", 0.0)
            target_p = getattr(self.engine, "active_seq_target_profit", max(1.0, float(self.engine.base_unit)))
            # Recovery floor: canonical ROUND_DOWN whole-KES floor (never math.ceil)
            min_recovery_floor = float(max(1, floor_kes_int(seq_drawdown + max(1.0, target_p / 2.0))))
            full_recovery_stake = float(max(1, floor_kes_int(seq_drawdown + max(1.0, target_p))))
            nominal_step_stake = max(doubling_stake, full_recovery_stake)
            expected_step_stake = nominal_step_stake

            # Deep Step Intelligent Secondary Recovery Injection:
            # During deep ongoing steps (step >= 2), if balance allows, inject secondary loss directly into sequence drawdown
            if self._pending_recovery_stake > 0 and self.recovery_enabled and self.panel1_enabled:
                avail_bal = float(
                    self.dry_run_balance if self.dry_run
                    else (self.current_balance or self.real_balance or 0.0)
                )
                _rec = self.compute_p2_recovery_injection(
                    martingale_step=int(self.engine.martingale_step),
                    current_M=int(self.engine.current_M),
                    start_stake=float(getattr(self.engine, "martingale_start_stake", doubling_stake) or doubling_stake),
                    doubling_stake=float(doubling_stake),
                    seq_drawdown=float(seq_drawdown),
                    balance=avail_bal,
                    pending=float(self._pending_recovery_stake),
                )
                absorbed_rec = float(_rec.get("absorbed", 0.0) or 0.0)
                if absorbed_rec >= 1.0:
                    self._pending_recovery_stake = float(_rec["new_pending"])
                    self.engine.active_seq_drawdown = round(
                        getattr(self.engine, "active_seq_drawdown", 0.0) + absorbed_rec, 2
                    )
                    seq_drawdown = self.engine.active_seq_drawdown
                    expected_step_stake = float(_rec["new_stake"])
                    nominal_step_stake = expected_step_stake
                    min_recovery_floor = float(max(1, floor_kes_int(seq_drawdown + max(1.0, target_p / 2.0))))
                    full_recovery_stake = float(_rec.get("full_clear_stake", expected_step_stake))
                    reason += f" | P2Rec +{absorbed_rec:.0f} KES [{_rec.get('reason','')}]"
                    logger.info(
                        f"🚀 [P2→P1 Recovery] Deep-step absorbed {absorbed_rec:.2f} KES | "
                        f"stake→{expected_step_stake:.2f} | pending→{self._pending_recovery_stake:.2f} | "
                        f"{_rec.get('reason','')}"
                    )

            # 1. Chaos Step Intelligence & Attractor Modulation (Steps 2, 3, ...)
            active_step_num = self.engine.martingale_step + 1
            if hasattr(self, "chaos_step_classifier") and self.chaos_step_classifier and len(self.recent_classes) >= self.chaos_step_classifier.min_ngram:
                try:
                    comp = getattr(self.engine, "last_composite", None) or {}
                    eti_val = comp.get("eti", {}).get("eti", 0.0) if isinstance(comp.get("eti"), dict) else 0.0
                    crashes = list(self.engine.recent_crashes)
                    sma5_val = sum(crashes[-5:]) / 5.0 if len(crashes) >= 5 else 1.5
                    action_val = str(comp.get("action", "STANDARD"))
                    conf_cfg = {
                        **(self.config.get("confidence", {}) if isinstance(self.config.get("confidence"), dict) else {}),
                        **(self.config.get("chaos", {}) if isinstance(self.config.get("chaos"), dict) else {})
                    }
                    round_no = getattr(self, "current_round_no", 0)

                    chaos_advice = self.chaos_step_classifier.advise_step_stake(
                        step=active_step_num,
                        proposed_stake=expected_step_stake,
                        available_balance=self.current_balance,
                        base_unit=self.engine.base_unit,
                        max_M=self.engine.current_M,
                        classes_seq=list(self.recent_classes),
                        current_round=round_no,
                        eti=eti_val,
                        sma5=sma5_val,
                        action=action_val,
                        stake_floor=min_recovery_floor,
                        max_start_stake_cap=self.max_bet_amount,
                        cfg=conf_cfg,
                        recovery_floor=min_recovery_floor,
                        locked_mult=getattr(self, "_seq_size_mult", None),
                    )
                    adv_stake = float(chaos_advice.get("advised_stake", expected_step_stake))
                    self._last_dampen_tier = str(chaos_advice.get("tier") or chaos_advice.get("mode") or "none")
                    if adv_stake != expected_step_stake:
                        old_stk = expected_step_stake
                        # PRECISION: never raise above pure-double path; soft-double may reduce only
                        pure = float(doubling_stake)
                        capped = min(float(adv_stake), pure) if adv_stake > pure else float(adv_stake)
                        expected_step_stake = max(min_recovery_floor, capped)
                        if getattr(self, "_seq_size_mult", None) is None:
                            try:
                                self._seq_size_mult = float(chaos_advice.get("multiplier") or 1.0)
                            except Exception:
                                pass
                        reason += f" | ChaosStepAdv {chaos_advice.get('mode')} [{old_stk}->{expected_step_stake} KES]"
                        logger.info(f"🦋 [Chaos Step Advisor] Step {active_step_num}: {chaos_advice.get('explanation')}")
                except Exception as csc_adv_err:
                    logger.debug(f"Chaos active step modulation note: {csc_adv_err}")
            
            # 2. Sequential Pattern Soft-Doubling Fallback Check
            elif hasattr(self, "seq_pattern_tracker") and self.seq_pattern_tracker and len(self.recent_classes) >= self.seq_pattern_tracker.min_ngram:
                try:
                    conf_cfg = self.config.get("confidence", {}) if isinstance(self.config.get("confidence"), dict) else {}
                    seq_rec = self.seq_pattern_tracker.get_stake_scale_recommendation(
                        list(self.recent_classes),
                        depth=self.engine.martingale_step + 1,
                        step_in_martingale=self.engine.martingale_step,
                        cfg=conf_cfg
                    )
                    if seq_rec.get("mode") == "SOFT_DOUBLE_HALF_STEP":
                        soft_mult = float(seq_rec.get("multiplier", 0.75))
                        old_stk = expected_step_stake
                        soft_stake = max(min_recovery_floor, round(expected_step_stake * soft_mult, 2))
                        if float(self.engine.base_unit).is_integer():
                            soft_stake = float(max(int(min_recovery_floor), floor_kes_int(soft_stake)))
                        expected_step_stake = soft_stake
                        reason += f" | SoftDouble {soft_mult:.2f}x (p={seq_rec.get('probability', 0.0):.2f}, n={seq_rec.get('samples', 0)})"
                        logger.info(f"🧠 [Sequential Pattern Intelligence] Applied Soft-Doubling ({soft_mult:.2f}x): stake {old_stk}->{expected_step_stake} KES (Floor={min_recovery_floor} KES)")
                except Exception as seq_err:
                    logger.debug(f"Sequential soft-doubling calculation note: {seq_err}")

            stake = expected_step_stake

        elif sig == "BET" and not self.engine.active_bet_sequence:
            # Check if pending secondary recovery can be absorbed into Step 1 entry
            if self._pending_recovery_stake > 0 and self.recovery_enabled and self.panel1_enabled:
                avail_bal = float(
                    self.dry_run_balance if self.dry_run
                    else (self.current_balance or self.real_balance or 0.0)
                )
                _rec = self.compute_p2_recovery_injection(
                    martingale_step=0,
                    current_M=int(self.engine.current_M),
                    start_stake=float(stake),
                    doubling_stake=float(stake),
                    seq_drawdown=0.0,
                    balance=avail_bal,
                    pending=float(self._pending_recovery_stake),
                )
                absorbed_recovery = float(_rec.get("absorbed", 0.0) or 0.0)
                if absorbed_recovery >= 1.0:
                    self._pending_recovery_stake = float(_rec["new_pending"])
                    stake = float(_rec["new_stake"])
                    reason += f" (P2 recovery +{absorbed_recovery:.0f} KES → stake {stake:.0f})"
                    logger.info(
                        f"🚀 [P2→P1 Recovery] Entry absorbed {absorbed_recovery:.2f} KES | "
                        f"start stake→{stake:.2f} | pending→{self._pending_recovery_stake:.2f} | "
                        f"{_rec.get('reason','')}"
                    )

            # Anchor starting invariants for the new sequence
            self.engine.active_bet_sequence = True
            self.engine.martingale_step = 0
            self.engine.martingale_start_stake = stake
            self.engine.active_seq_actual_start_stake = stake
            self.engine.active_seq_target_profit = max(1.0, stake)
            self.engine.active_seq_drawdown = 0.0
            self._seq_entry_T = self.engine.current_T
            self._seq_entry_streak = self.engine.current_streak
            self._seq_entry_disparity = getattr(self.engine, "last_disparity", 0.0)
            self._seq_trigger_reason = "normal" if self._pending_recovery_stake == 0 else "recovery_entry"

        elif self._pending_recovery_stake > 0:
            if not self.recovery_enabled:
                logger.info(f"ℹ️ Recovery is disabled by user (/recovery_off). Purging pending recovery stake of {self._pending_recovery_stake:.2f} KES.")
                self._pending_recovery_stake = 0.0
            elif not self.panel1_enabled:
                logger.info(f"ℹ️ Panel 1 is disabled (/panel1_off). Holding pending recovery stake of {self._pending_recovery_stake:.2f} KES in buffer.")
            else:
                # Near-T assist (P0 gated): only when pending is material and risk is clear
                near_t_fired = False
                try:
                    if not bool(getattr(self, "near_t_enabled", True)):
                        raise RuntimeError("near_t_disabled")
                    streak = int(getattr(self.engine, "current_streak", 0) or 0)
                    T = int(getattr(self.engine, "current_T", 5) or 5)
                    pred = getattr(self.engine, "last_prediction", None) or {}
                    overload = float(pred.get("overload", 0.0) or 0.0)
                    cluster = bool(pred.get("cluster", False))
                    thr = float((self.config.get("strategy") or {}).get("overload_entry_threshold", 0.85) if isinstance(self.config, dict) else 0.85)
                    unit = max(1.0, float(getattr(self.engine, "base_unit", getattr(self, "min_stake", 1.0)) or 1.0))
                    min_pending = unit * float(getattr(self, "near_t_min_pending_units", 2.0) or 2.0)
                    pending_now = float(self._pending_recovery_stake or 0.0)
                    if (
                        sig == "WAIT"
                        and streak >= max(1, T - 1)
                        and streak < T  # only the single step before T — not earlier
                        and not cluster
                        and overload < thr
                        and pending_now >= min_pending
                        and not bool(getattr(self.engine, "active_bet_sequence", False))
                    ):
                        _rec = self.compute_p2_recovery_injection(
                            martingale_step=0,
                            current_M=int(getattr(self.engine, "current_M", 10) or 10),
                            start_stake=unit,
                            doubling_stake=unit,
                            seq_drawdown=0.0,
                            balance=float(self.get_wagerable_balance()),
                            pending=pending_now,
                        )
                        absorbed = float(_rec.get("absorbed", 0.0) or 0.0)
                        # Require meaningful absorb; else wait for full T
                        if absorbed < 1.0:
                            logger.info(
                                f"⏳ [Near-T] pending={pending_now:.0f} but absorb=0 — wait for full T={T}"
                            )
                        else:
                            stake = float(_rec.get("new_stake", unit) or unit)
                            self._pending_recovery_stake = float(_rec.get("new_pending", pending_now))
                            sig = "BET"
                            reason = (
                                f"[P2Rec Near-T] streak={streak} T={T} absorb={absorbed:.0f} "
                                f"stake={stake:.0f} pending→{self._pending_recovery_stake:.0f}"
                            )
                            self.engine.active_bet_sequence = True
                            self.engine.martingale_step = 0
                            self.engine.martingale_start_stake = stake
                            self.engine.active_seq_actual_start_stake = stake
                            self.engine.active_seq_drawdown = 0.0
                            near_t_fired = True
                            logger.info(f"🚀 [P2→P1 Near-T Recovery] {reason}")
                    elif sig == "WAIT" and pending_now > 0 and streak >= max(1, T - 1):
                        logger.info(
                            f"⏳ [Near-T gated] pending={pending_now:.0f} need>={min_pending:.0f} "
                            f"streak={streak} T={T} cluster={cluster} — hold for full T or larger pending"
                        )
                except Exception as nt_err:
                    logger.debug(f"Near-T recovery note: {nt_err}")
                if not near_t_fired:
                    logger.info(
                        f"⏳ [Intelligent Recovery Gated] Holding pending recovery stake of "
                        f"{self._pending_recovery_stake:.2f} KES in buffer. Awaiting verified BET signal."
                    )

        # =====================================================================
        # PRECISION CHAIN A–C: T2 unit recovery · soft knobs · single finalize
        # =====================================================================
        if sig == "BET" and stake > 0:
            try:
                self._last_stake_advice = float(stake)
            except Exception:
                self._last_stake_advice = stake
            # Soft T delay: hold one more cold only when NOT already in a sequence
            try:
                kn = self._compute_soft_knobs()
                if (
                    int(kn.get("t_soft_delay", 0) or 0) > 0
                    and not bool(getattr(self.engine, "active_bet_sequence", False))
                    and int(getattr(self.engine, "martingale_step", 0) or 0) == 0
                ):
                    # Require streak >= T+1 instead of T this round
                    if int(getattr(self.engine, "current_streak", 0) or 0) < int(
                        getattr(self.engine, "current_T", 5) or 5
                    ) + 1:
                        sig = "WAIT"
                        stake = 0.0
                        reason = (reason or "") + " | Tsoft=+1 hold"
                        logger.info("🧠 [Precision] T soft delay — WAIT one more cold")
            except Exception as _ts_err:
                logger.debug(f"T soft delay note: {_ts_err}")

        if sig == "BET" and stake > 0:
            # T≤2 unit recovery (entry step only)
            try:
                if not bool(getattr(self.engine, "active_bet_sequence", False)) or int(
                    getattr(self.engine, "martingale_step", 0) or 0
                ) == 0:
                    bal_u = float(
                        self.dry_run_balance if self.dry_run else (
                            self.current_balance or self.real_balance or 0.0
                        )
                    )
                    recovered = self._t2_unit_recovery(float(stake), bal_u)
                    # P1: solvency grid scale (unstick unit when cover-15 funded)
                    try:
                        recovered = self._scale_unit_if_solvency(
                            float(recovered),
                            bal_u,
                            T=int(getattr(self.engine, "current_T", 5) or 5),
                            M=int(getattr(self.engine, "current_M", 11) or 11),
                        )
                    except Exception:
                        pass
                    if recovered > float(stake) + 1e-9:
                        reason += f" | UnitScale {stake:.0f}→{recovered:.0f}"
                        stake = recovered
                        logger.info(f"🧠 [T2 Unit Recovery] start stake → {stake:.2f} KES")
            except Exception as _t2e:
                logger.debug(f"T2 unit recovery note: {_t2e}")

            # Soft size mult (≤1.0); lock for sequence
            try:
                kn = self._compute_soft_knobs()
                sm = float(kn.get("size_mult", 1.0) or 1.0)
                sm = max(0.90, min(1.0, sm))
                if bool(getattr(self.engine, "active_bet_sequence", False)) and getattr(
                    self, "_seq_size_mult", None
                ) is not None:
                    sm = float(self._seq_size_mult)
                elif sm < 1.0 - 1e-9:
                    old = float(stake)
                    stake = max(float(getattr(self, "min_stake", 1.0) or 1.0), round(stake * sm, 2))
                    if getattr(self, "_seq_size_mult", None) is None:
                        self._seq_size_mult = sm
                    reason += f" | SizeKnob {sm:.2f}x [{old}->{stake}]"
            except Exception as _sk:
                logger.debug(f"size knob note: {_sk}")

            # Single integerization — place basis == settle basis
            stake = self._finalize_place_stake(stake, floor=float(getattr(self, "min_stake", 1.0) or 1.0))

        # Clear sequence size lock when sequence ends (no active BET path)
        if sig != "BET" and not bool(getattr(self.engine, "active_bet_sequence", False)):
            self._seq_size_mult = None

        # =====================================================================
        # CAPITAL RISK AUTHORITY — AUTHORITATIVE LATE PASS (Harmony)
        # =====================================================================
        try:
            cra_bal = self._get_authoritative_balance()
            cra_peak = self._get_peak_balance(cra_bal)
            cra_dd = self._get_drawdown_pct(cra_bal, cra_peak)
            late_context = {
                "balance": cra_bal,
                "peak_balance": cra_peak,
                "drawdown_pct": cra_dd,
                "current_step": int(getattr(self.engine, "martingale_step", 0) or 0),
                "active_sequence": bool(getattr(self.engine, "active_bet_sequence", False)),
                "proposed_stake": float(stake) if stake else 0.0,
                "hazard": seq_hazard if isinstance(seq_hazard, dict) else {},
                "iid": self._safe_iid_state(ended_streak_len),
                "trajectory": self._safe_trajectory_state(cra_bal),
                "fusion": (
                    decision_fusion_packet(
                        getattr(self, "_last_fusion", None),
                        self.intelligence_policy,
                        expected_round=int(round_no),
                    )
                    if (decision_fusion_packet is not None and getattr(self, "intelligence_policy", None) is not None)
                    else {}
                ),
                "opportunity": (
                    {
                        "selected_target": getattr(self.last_opportunity_decision, "selected_target", 2.0),
                        "fire": bool(getattr(self.last_opportunity_decision, "fire", False)),
                        "quality": getattr(
                            self.last_opportunity_decision.quality, "value",
                            str(getattr(self.last_opportunity_decision, "quality", "NONE")),
                        ),
                        "score": float(getattr(self.last_opportunity_decision, "opportunity_score", 0.0) or 0.0),
                    }
                    if self.last_opportunity_decision
                    else {"selected_target": 2.0, "fire": False, "quality": "NONE", "score": 0.0}
                ),
                "governor_posture": getattr(self.governor, "current_posture", "BASELINE")
                if getattr(self, "governor", None) else "BASELINE",
            }
            cra_decision = self.capital_risk.evaluate(late_context)
            self.last_capital_risk_decision = cra_decision

            cra_shadow = getattr(self.capital_risk, "shadow_mode", False)
            if cra_shadow:
                logger.info(
                    f"🧪 [CRA LATE SHADOW] WouldAction={cra_decision.action.value} | "
                    f"WouldMaxStake={cra_decision.max_stake:.2f} | "
                    f"Code={getattr(cra_decision, 'reason_code', '')} | "
                    f"{cra_decision.reason}"
                )
            else:
                cra_action = cra_decision.action
                if getattr(self.engine, "active_bet_sequence", False):
                    if cra_action in (CapitalAction.STOP, CapitalAction.FREEZE):
                        sig = "STOP"
                        stake = 0.0
                        reason = self._tag_reason(
                            getattr(cra_decision, "reason_code", f"CRA_{cra_action.value}"),
                            f"CAPITAL_AUTHORITY_{cra_action.value}: {cra_decision.reason}",
                        )
                        logger.warning(
                            f"🛑 [Capital Authority LATE] Blocked active-sequence: {cra_decision.reason}"
                        )
                    elif cra_decision.max_stake > 0 and stake > cra_decision.max_stake:
                        logger.info(
                            f"🛡️ [Capital Authority LATE] Capped active stake: "
                            f"{stake:.2f} -> {cra_decision.max_stake:.2f} KES"
                        )
                        stake = cra_decision.max_stake
                        reason = self._tag_reason(
                            getattr(cra_decision, "reason_code", "CRA_STAKE_CAP"),
                            reason,
                        )
                else:
                    if (
                        not cra_decision.allow_new_sequence
                        or cra_action in (
                            CapitalAction.NO_NEW_SEQUENCE,
                            CapitalAction.FREEZE,
                            CapitalAction.STOP,
                            CapitalAction.WAIT,
                        )
                    ):
                        if sig == "BET":
                            sig = "WAIT"
                            stake = 0.0
                            reason = self._tag_reason(
                                getattr(cra_decision, "reason_code", f"CRA_{cra_action.value}"),
                                f"CAPITAL_AUTHORITY_{cra_action.value}: {cra_decision.reason}",
                            )
                            logger.info(
                                f"🛡️ [Capital Authority LATE] Gated new sequence: {cra_decision.reason}"
                            )
                    elif cra_decision.max_stake > 0 and stake > cra_decision.max_stake:
                        logger.info(
                            f"🛡️ [Capital Authority LATE] Scaled entry stake: "
                            f"{stake:.2f} -> {cra_decision.max_stake:.2f} KES"
                        )
                        stake = cra_decision.max_stake
                        reason = self._tag_reason(
                            getattr(cra_decision, "reason_code", "CRA_STAKE_CAP"),
                            reason,
                        )
        except Exception as late_cra_err:
            logger.error(f"❌ [CapitalRiskAuthority LATE] Evaluation error: {late_cra_err}", exc_info=True)

        if sig == "WAIT" and not str(reason).startswith("["):
            streak_now = int(getattr(self.engine, "current_streak", 0) or 0)
            t_now = int(getattr(self.engine, "current_T", 0) or 0)
            if streak_now < t_now:
                reason = self._tag_reason(
                    "AGM_T_GATE",
                    reason or f"Streak {streak_now} < T={t_now}",
                )

        old_sig = self.last_signal
        self.last_signal = sig
        self.last_stake = stake
        # NOTE: Do NOT sg_register_place here — injector / dual-panel path may still
        # mutate primary_stake afterward. Final register happens at committed place.
        self.last_reason = reason
        self.last_reason_code = getattr(self, "_last_reason_code", "")
        
        if sig != old_sig:
            try:
                # Gather metrics for the state change alert
                comp = self.engine.last_composite or {}
                system_regime = comp.get("label", "⚖️ Dynamic Equilibrium")
                quadrant = comp.get("quadrant", "Q1_NORMAL_COLD")
                target_action = comp.get("action", "STANDARD")
                advisor_directive = reason
                
                # Regime Disparity from DL
                _, _, disparity = self.engine.neural_optimizer.get_optimal_adjustment(self.engine)
                
                # Network MAE
                mae_list = list(self.engine.neural_optimizer.mae_history)
                net_mae = sum(mae_list) / len(mae_list) if mae_list else 0.0
                
                # Dynamic Adjustments
                t_adj = self.engine.current_T - self.engine.base_T
                m_adj = self.engine.current_M - self.engine.base_M
                dyn_adj = f"T={self.engine.current_T} ({t_adj:+.0f}), M={self.engine.current_M} ({m_adj:+.0f})"
                if getattr(self.engine, "intelligent_layer_active", False):
                    dyn_adj += f"\n  • _Intelligent Layer:_ {self.engine.intelligent_layer_reason}"
                
                # Live expected ratios for k > 5
                pre_ratios = []
                post_ratios = []
                for k in range(6, 11):
                    exp_cold = self.engine.expected_gap(k)
                    live_cold = self.engine.live_cold_gap(k)
                    ratio_cold = live_cold / exp_cold if exp_cold > 0 else 0.0
                    pre_ratios.append(f"k={k}: {ratio_cold:.2f}")
                    
                    exp_hot = self.engine.expected_hot_gap(k)
                    live_hot = self.engine.live_hot_gap(k)
                    ratio_hot = live_hot / exp_hot if exp_hot > 0 else 0.0
                    post_ratios.append(f"k={k}: {ratio_hot:.2f}")
                    
                pre_ratio_str = ", ".join(pre_ratios)
                post_ratio_str = ", ".join(post_ratios)
                
                # Multi time scale ETI
                eti_multi = self.engine.eti_multi_window(list(self.engine.recent_crashes))
                eti_short = eti_multi.get("short", {}).get("eti", 0.0) if isinstance(eti_multi.get("short"), dict) else 0.0
                eti_medium = eti_multi.get("medium", {}).get("eti", 0.0) if isinstance(eti_multi.get("medium"), dict) else 0.0
                eti_long = eti_multi.get("long", {}).get("eti", 0.0) if isinstance(eti_multi.get("long"), dict) else 0.0
                eti_phase_short = eti_multi.get("short", {}).get("phase", "EQUILIBRIUM") if isinstance(eti_multi.get("short"), dict) else "EQUILIBRIUM"
                eti_phase_medium = eti_multi.get("medium", {}).get("phase", "EQUILIBRIUM") if isinstance(eti_multi.get("medium"), dict) else "EQUILIBRIUM"
                eti_phase_long = eti_multi.get("long", {}).get("phase", "EQUILIBRIUM") if isinstance(eti_multi.get("long"), dict) else "EQUILIBRIUM"
                
                eti_status_str = (
                    f"15r: {eti_short:+.1f}% ({eti_phase_short}) | "
                    f"30r: {eti_medium:+.1f}% ({eti_phase_medium}) | "
                    f"60r: {eti_long:+.1f}% ({eti_phase_long})"
                )
                
                alert_text = (
                    f"🔄 *ACTIVE SIGNAL STATE CHANGE* 🔄\n"
                    f"• Signal transitioned from *{old_sig}* ➡️ *{sig}*\n\n"
                    f"📊 *Current Engine Metrics:*\n"
                    f"  • *System Regime:* {system_regime}\n"
                    f"  • *Quadrant:* `{quadrant}`\n"
                    f"  • *Target Action:* `{target_action}`\n"
                    f"  • *Advisor Directive:* _{advisor_directive}_\n"
                    f"  • *Regime Disparity:* `{disparity:+.3f}`\n"
                    f"  • *Network MAE:* `{net_mae:.4f}`\n"
                    f"  • *Dynamic Adjustments:* {dyn_adj}\n"
                    f"  • *Pre-Hit Gaps Ratio (>5):* `{pre_ratio_str}`\n"
                    f"  • *Post-Hit Gaps Ratio (>5):* `{post_ratio_str}`\n"
                    f"  • *Multi-timescale ETI (15/30/60):* `{eti_status_str}`"
                )
                asyncio.create_task(self.send_telegram_alert(alert_text))
            except Exception as e:
                logger.error(f"❌ Failed to send state change alert: {e}", exc_info=True)
        
        logger.info(f"🔮 DECISION FOR ROUND #{round_no + 1}: Signal={sig} | Stake={stake} | Reason={reason}")

        # Build and Persist Immutable DecisionSnapshot linking all forensic layers
        try:
            opp = getattr(self, "last_opportunity_decision", None)
            cra_dec = getattr(self, "last_capital_risk_decision", None)
            iid_st = self._safe_iid_state(ended_streak_len)
            traj_st = self._safe_trajectory_state(self._get_authoritative_balance())
            gov_m_limit = getattr(gov_params, "M", self.engine.current_M) if gov_params else self.engine.current_M

            self.last_decision_snapshot = self.capital_risk.build_snapshot(
                round_no=int(round_no + 1),
                balance=self._get_authoritative_balance(),
                peak_balance=self._get_peak_balance(self._get_authoritative_balance()),
                cold_streak=int(getattr(self.engine, "current_streak", 0)),
                hot_streak=int(getattr(self, "sec_consecutive_hits", 0)),
                T=int(getattr(self.engine, "current_T", 8)),
                M=int(getattr(self.engine, "current_M", 8)),
                sequence_step=int(primary_step),
                opportunity_score=float(getattr(opp, "opportunity_score", 0.50) if opp else 0.50),
                opportunity_quality=str(getattr(opp.quality, "value", str(getattr(opp, "quality", "MEDIUM")))) if opp else "MEDIUM",
                iid_state=str(iid_st.get("state", "NORMAL")),
                iid_evidence=float(iid_st.get("evidence", 0.0)),
                hazard_level=str(seq_hazard.get("hazard_level", "NORMAL")),
                hazard_failure_probability=float(seq_hazard.get("prob_sequence_failure", 0.0)),
                hazard_coverage=float(seq_hazard.get("capital_coverage_ratio", 999.0)),
                trajectory_state=str(traj_st.get("state", "NORMAL")),
                trajectory_risk=float(traj_st.get("risk_score", 0.0)),
                governor_posture=str(getattr(self.governor, "current_posture", "BASELINE") if getattr(self, "governor", None) else "BASELINE"),
                governor_M_limit=int(gov_m_limit),
                agm_proposed_stake=float(stake),
                injector_proposed_stake=float(getattr(self, "last_injection_stake", 0.0)),
                cra_max_stake=float(cra_dec.max_stake if cra_dec else stake),
                final_stake=float(stake),
                agm_signal=str(getattr(self, "_agm_signal_at_observe", sig)),
                cra_action=str(cra_dec.action.value if cra_dec else "ALLOW"),
                final_action=str(sig),
                reason=str(reason),
                reason_code=str(getattr(self, "_last_reason_code", getattr(self, "last_reason_code", ""))),
                last_gate=str(getattr(self, "_last_gate", "")),
            )
            self._persist_decision_snapshot(self.last_decision_snapshot)
            self._persist_decision_trace(round_no, crash_val)
        except Exception as snap_err:
            logger.debug(f"Snapshot build/persist note: {snap_err}")

        # Publish live BET or STANDBY directive to F-35 Cockpit and 3rd Telegram Broadcaster
        try:
            _reasons = []
            if reason:
                _reasons.append(str(reason))
            _reasons.extend(list(getattr(self, "_intel_reasons", []) or [])[:12])
            try:
                _hb = self.format_intel_heartbeat()
                if _hb:
                    _reasons.append(_hb)
            except Exception:
                pass
            # Always publish pre-gate snapshot as EVALUATING_NEXT_ROUND / STANDBY (stake=0.0)
            # so NO un-gated BET can leak into signal_state.json in auto OR manual mode;
            # save_status() at end of handle_round_end publishes the final authorized decision.
            publish_signal(
                action="STANDBY",
                panel=1,
                stake=0.0,
                target=2.00,
                step=int(getattr(self.engine, "martingale_step", 0)),
                round_number=int(round_no + 1),
                completed_round_number=int(round_no),
                target_round_number=int(round_no + 1),
                lifecycle_state="EVALUATING_NEXT_ROUND",
                authorization_stage="CAPITAL_AUTHORIZED",
                reasons=_reasons,
                reason=str(reason or ""),
                fusion=getattr(self, "_last_fusion", None),
                intelligence=self.get_intelligence_snapshot() if hasattr(self, "get_intelligence_snapshot") else None,
            )
            # Optional compact Telegram intel on BET
            try:
                if sig == "BET" and stake > 0 and bool(self._precision_cfg().get("telegram_intel", True)):
                    asyncio.create_task(
                        self.send_telegram_alert(f"🧠 `{self.format_intel_heartbeat()}`")
                    )
            except Exception:
                pass
        except Exception:
            pass

        # Any >=2x break clears NEAR-3 resistance cluster (streak reset)
        if crash_val >= 2.0 and ended_streak_len >= 1:
            try:
                self._last_break_len = int(ended_streak_len)
                self._last_break_round = int(round_no)
                self._last_break_mult = float(crash_val)
                self._reset_near3_cluster("cold_break")
            except Exception:
                pass

        # Send Telegram alert if a significant cold streak ends
        if crash_val >= 2.0 and ended_streak_len >= 5:
            depth_experienced = max(0, ended_streak_len - current_T_target)
            try:
                self._note_post_deep_cold(depth_experienced, ended_streak_len)
            except Exception:
                pass
            try:
                self.hunter_on_cold_break(int(ended_streak_len), float(crash_val), int(round_no))
            except Exception as _h_arm:
                logger.debug(f"hunter arm note: {_h_arm}")
            try:
                # Renewal can also arm on non-break rounds; safe no-op if not due
                self.hunter_on_renewal(int(round_no), float(crash_val))
            except Exception as _tr:
                logger.debug(f"tail renewal arm note: {_tr}")
            end_alert_msg = (
                f"🎉 *COLD STREAK BROKEN* 🎉\n"
                f"• Round: *#{round_no}* crashed at *{crash_val:.2f}x*\n"
                f"• Ended Streak Length: *{ended_streak_len}* rounds < 2.00x\n"
                f"• Target T: *{current_T_target}*\n"
                f"• Martingale Depth Experienced: *{depth_experienced}* steps"
            )
            asyncio.create_task(self.send_telegram_alert(end_alert_msg))

        # Send Telegram warnings for Threshold levels
        if self.engine.current_streak == self.engine.current_T:
            planned_stk = 1.0
            try:
                p1_s, _, _, _, _, _ = self.engine.compute_dual_panel_parameters(self.get_wagerable_balance())
                planned_stk = float(floor_kes_int(p1_s, minimum_kes=1)) if p1_s > 0 else float(floor_kes_int(self.engine.base_unit, minimum_kes=1))
            except Exception:
                planned_stk = float(floor_kes_int(getattr(self.engine, "base_unit", 1.0), minimum_kes=1))
            alert_msg = (
                f"⚠️ *AGM THRESHOLD REACHED* ⚠️\n"
                f"• Current Cold Streak: *{self.engine.current_streak}* consecutive rounds < 2.00x\n"
                f"• Target T: *{self.engine.current_T}*\n"
                f"• Action: Core engine is priming for *IMMEDIATE BET PLACEMENT* on the next round.\n"
                f"• Planned Stake: *{planned_stk:.2f} KES*"
            )
            asyncio.create_task(self.send_telegram_alert(alert_msg))
            # Threshold reached — clear NEAR-3 resistance cluster
            try:
                self._reset_near3_cluster("threshold_reached")
            except Exception:
                pass
        elif self.engine.current_streak > 0 and self.engine.current_streak == self.engine.current_T - 1:
            alert_msg = (
                f"⚡ *AGM NEAR-THRESHOLD WARNING* ⚡\n"
                f"• Current Streak: *{self.engine.current_streak}* (Target T: {self.engine.current_T})\n"
                f"• Status: 1 more cold round required to trigger active wagering sequence."
            )
            asyncio.create_task(self.send_telegram_alert(alert_msg))
            # Track resistance clusters (streak repeatedly dies at T-1 before entry)
            try:
                self._note_near_threshold(
                    int(self.engine.current_streak),
                    int(self.engine.current_T),
                    int(round_no),
                )
            except Exception as _n3:
                logger.debug(f"near3 note: {_n3}")

        if self.engine.active_bet_sequence and self.engine.martingale_step >= self.engine.current_M - 1:
            alert_msg = (
                f"🚨 *CRITICAL STOP-LOSS WARNING* 🚨\n"
                f"• Martingale Step: *{self.engine.martingale_step + 1} / {self.engine.current_M}*\n"
                f"• Sequence is approaching maximum depth! Next round loss will trigger a hard reset to protect bankroll."
            )
            asyncio.create_task(self.send_telegram_alert(alert_msg))

        # Ensure panels are located and configured ONLY if auto bet is enabled
        if self.auto_bet_enabled:
            if not self.panels:
                await self.ensure_fresh_panels()
            
            if self.panels and not self.auto_cashout_configured:
                logger.info("🔄 [INITIAL RUN / RELOAD] Configuring primary betting panel Auto Cash Out settings...")
                config_success = await self.setup_auto_cashout(0, target_multiplier=2.00)
                if config_success:
                    self.auto_cashout_configured = True
        
        if self.auto_bet_enabled and not self.panels:
            self.log_error("handle_round_end", "PANELS_MISSING", "Cannot execute betting action: Betting panels are not available.")
            self.save_status([])
            return

        # ---------------------------------------------------------------------
        # 3. Decision Logic for Primary and Secondary Panels
        # ---------------------------------------------------------------------
        primary_action = "WAIT"  # "BET", "WAIT", or "CANCEL"
        primary_stake = 0.0

        mode = "RUNNING"
        if hasattr(self, "scraper") and self.scraper:
            mode = getattr(self.scraper, "system_mode", "RUNNING")

        is_betting_active = self.auto_bet_enabled and mode == "RUNNING"

        # Balance Protection Check on Primary Stake
        if is_betting_active and sig == "BET" and stake > 0:
            if self.current_balance is not None:
                bare_min = getattr(self, "bare_min_balance", 64.0)
                resulting_balance = self.current_balance - stake
                if resulting_balance < 5.0 or self.current_balance < bare_min or self.current_balance < stake:
                    logger.warning(f"🚨 [BALANCE PROTECTION] Aborting planned bet of {stake:.2f} KES! Current balance: {self.current_balance:.2f} KES, bare min: {bare_min:.2f} KES, resulting balance: {resulting_balance:.2f} KES.")
                    self.log_error(
                        "execute_bet", 
                        "BALANCE_LIMIT", 
                        f"Aborted bet of {stake:.2f} KES because balance {self.current_balance:.2f} KES is < bare_min {bare_min:.2f} KES or resulting balance {resulting_balance:.2f} KES is < 5.00 KES limit",
                        0,
                        stake
                    )
                    
                    # Only terminate sequence on true insolvency (cannot fund min stake + reserve)
                    _min_st = float(getattr(self, "min_stake", 1.0) or 1.0)
                    _bal = float(self.current_balance or 0.0)
                    if getattr(self.engine, "active_bet_sequence", False) and _bal < (_min_st + 5.0):
                        self.engine.active_bet_sequence = False
                        self.engine.martingale_step = 0
                        self.engine.martingale_start_stake = 0.0
                        self.engine.active_seq_drawdown = 0.0
                        self.engine.active_seq_actual_start_stake = 0.0
                        setattr(self.engine, "active_seq_M", 0)
                        self.engine.current_streak = 0
                        self.engine.in_cooldown = True
                        self.engine.cooldown_remaining = max(self.engine.current_T + 1, 10)
                        logger.warning("🚨 [BALANCE PROTECTION] True insolvency — sequence terminated")
                    elif getattr(self.engine, "active_bet_sequence", False):
                        # Keep sequence alive; skip this round only (balance glitch / stake too large)
                        logger.warning(
                            "🚨 [BALANCE PROTECTION] Skipped stake this round but sequence LOCK retained "
                            f"(step={getattr(self.engine, 'martingale_step', 0)}, bal={_bal:.2f})"
                        )
                        sig = "WAIT"
                        stake = 0.0

                    # Abort injector sequence if running
                    if getattr(self, "injector", None) is not None and self.injector.is_active_sequence():
                        try:
                            self.injector.abort_sequence("balance_limit_aborted")
                        except Exception as inj_ab_err:
                            logger.warning(f"💉 [Injector] Abort on BALANCE_LIMIT failed: {inj_ab_err}")

                    self._seq_entry_T = None
                    self._seq_entry_streak = None
                    self._seq_trigger_reason = None
                    self._seq_entry_disparity = None

                    # Automatically enforce dry-run mode to protect capital
                    self.dry_run = True
                    self.auto_bet_enabled = False
                    if "bot" in self.config:
                        self.config["bot"]["dry_run"] = True
                        self.config["bot"]["auto_bet"] = False
                    self.save_config_file()
                    self.save_status()

                    # Alert Telegram
                    alert_msg = (
                        f"🚨 *BALANCE PROTECTION TRIGGERED: SWITCHED TO DRY RUN* 🚨\n\n"
                        f"• Planned Bet: *{stake:.2f} KES* (Martingale Step: *{self.engine.martingale_step + 1}*)\n"
                        f"• Current Balance: *{self.current_balance:.2f} KES*\n"
                        f"• Bare Min Required: *{bare_min:.2f} KES* | Reserve Floor: *5.00 KES*\n\n"
                        f"⚠️ *ACTION:* The bet was **CANCELLED**, the sequence **SAFELY TERMINATED**, and the system switched to **DRY-RUN** mode to protect remaining bankroll!"
                    )
                    asyncio.create_task(self.send_telegram_alert(alert_msg))
                    
                    sig = "WAIT"
                    stake = 0.0
                    reason = f"Cancelled & switched to DRY RUN to preserve capital (Balance: {self.current_balance:.2f} KES < {bare_min:.2f} KES)"
                    self.last_signal = sig
                    self.last_stake = stake
                    self.last_base_stake = 0.0
                    self.last_injection_stake = 0.0
                    self.last_reason = reason
                    self.real_bet_placed_in_current_round = False

        # ─────────────────────────────────────────────────────────────────
        # Phase 1.5 — Pre-Flight Observability Log & Stratified T Status
        # Records the full gate state on every round where an entry is considered.
        # ─────────────────────────────────────────────────────────────────
        if sig == "BET" and stake > 0:
            try:
                _pre_ratios = {}
                for _k in (8, 9, 10):
                    _exp = self.engine.expected_gap(_k) if hasattr(self.engine, "expected_gap") else 0.0
                    _live = self.engine.live_cold_gap(_k) if hasattr(self.engine, "live_cold_gap") else 0.0
                    if _exp and _exp > 0:
                        _pre_ratios[_k] = round(_live / _exp, 2)
                _pre_overload = any(r >= 5.0 for r in _pre_ratios.values())
                logger.info(
                    f"🧭 [Pre-Flight] Round #{round_no} | signal={sig} stake={stake:.2f} KES | "
                    f"T={self.engine.current_T} streak={self.engine.current_streak} | "
                    f"ratios={_pre_ratios} | overload={'YES' if _pre_overload else 'no'} | "
                    f"step={self.engine.martingale_step + 1}/{self.engine.current_M}"
                )
            except Exception as _pfe:
                logger.debug(f"[Pre-Flight] Log skipped: {_pfe}")

        if is_betting_active:
            if not self.panel1_enabled:
                logger.info("ℹ️ [Panel 1 Blocked] Betting on primary panel is disabled by user command (/panel1_off).")
                primary_action = "CANCEL"
            elif sig == "BET" and stake > 0:
                # Capital Reservation & Solvency Check
                alloc = self.capital_reservation.allocate(self.current_balance or 0.0) if hasattr(self, "capital_reservation") and self.capital_reservation else None
                if alloc and not self.capital_reservation.can_panel1_bet(alloc, stake):
                    logger.warning(
                        f"🛡️ [CapitalReservation] Panel 1 bet refused: stake {stake:.2f} KES "
                        f"exceeds safe cushion headroom ({alloc.total_balance - 5.0:.2f} KES)."
                    )
                    primary_action = "CANCEL"
                else:
                    primary_action = "BET"
                    primary_stake = stake
            else:
                primary_action = "CANCEL"
        else:
            if not self.auto_bet_enabled:
                logger.info("ℹ️ Automated betting is disabled in configuration. Skipping physical bet execution.")
            else:
                logger.info(f"ℹ️ Automated betting is suspended in system mode '{mode}'. Skipping physical bet execution.")

        # Check if a fresh exploitation shift is detected for the Secondary Panel
        if (getattr(self.engine, "is_exploitation_shift", False) or getattr(self, "sec_force_override", False)) and self.sec_state in ("IDLE", "COMPLETED", "FAILED"):
            primary_step = self.engine.martingale_step + 1 if (getattr(self.engine, "active_bet_sequence", False) or self.engine.martingale_step > 0) else 0
            max_allowed_step = getattr(self, "sec_max_primary_step_allowed", 2)
            require_idle = getattr(self, "sec_require_primary_idle", False)
            primary_blocked = (primary_step > 0 and require_idle) or (primary_step > max_allowed_step)
            is_forced = getattr(self, "sec_force_override", False)

            if primary_blocked and not is_forced:
                logger.info(f"🛡️ [Primary Sequence Exclusion] Secondary Panel activation blocked (Primary Martingale active: Step {primary_step}/{self.engine.current_M} > max allowed step {max_allowed_step}).")
                self.sec_state = "IDLE"
                self.engine.is_exploitation_shift = False
            elif (self.sec_cooldown_rounds > 0 or not self.is_secondary_requalified()) and not is_forced:
                logger.info(f"⏳ [Secondary Activation Gated] Cooldown ({self.sec_cooldown_rounds} rounds left) or requalification not met (Hits: {self.sec_consecutive_hits}/{getattr(self, 'sec_consecutive_hits_required', 1)}, WindowHits: {getattr(self, 'sec_requalify_hits', 2)}/{getattr(self, 'sec_requalify_window', 5)}).")
                self.sec_state = "IDLE"
                self.engine.is_exploitation_shift = False
            else:
                shift_reason = "FORCED via /sec_force" if is_forced else "Exploitation Shift Detected"
                logger.info(f"🔥 [{shift_reason}] Resetting secondary panel state machine to WAITING_BET_1...")
                self.sec_state = "WAITING_BET_1"
                
                # Synchronize secondary panel start stake using dual-panel staking engine
                if hasattr(self.engine, "compute_dual_panel_parameters"):
                    p1_s, p2_s, _, _, p2_res, rat = self.engine.compute_dual_panel_parameters(self.get_wagerable_balance())
                    self.sec_base_stake = p2_s if p2_s > 0 else max(self.min_stake, float(self.engine.base_unit))
                    # Prefer Panel-1 generated budget for secondary seed when available
                    p2_budget = float(getattr(self, "p2_generation_budget", 0.0) or 0.0)
                    if p2_budget >= getattr(self, "min_stake", 1.0):
                        boosted = min(p2_budget, max(self.sec_base_stake, getattr(self, "min_stake", 1.0) * 2))
                        if boosted > self.sec_base_stake:
                            self.sec_base_stake = round(boosted, 2)
                    try:
                        _al = self.engine.allocate_system_capital(self.get_wagerable_balance()) if hasattr(self.engine, "allocate_system_capital") else {}
                        _N = int(round(float(_al.get("unit", self.sec_base_stake) or 1.0) / max(1.0, float(getattr(self.engine, "manual_base_stake", 1.0) or 1.0))))
                    except Exception:
                        _N, _al = 1, {}
                    logger.info(
                        f"💎 [Dual-Panel Staking Synced] P1={p1_s:.2f} KES, P2 Start={self.sec_base_stake:.2f} KES "
                        f"(N≈{_N}, mode={_al.get('mode','?')}, Reserve={p2_res:.2f} KES, P2Budget={p2_budget:.2f}) | "
                        f"wagerable={self.get_wagerable_balance():.2f} | {rat}"
                    )
                else:
                    self.sec_base_stake = max(self.min_stake, float(self.engine.base_unit))
                
                # Adjust stake when primary sequence is active
                if primary_step > 0:
                    stake_factor = getattr(self, "sec_primary_active_stake_mult", 0.50)
                    self.sec_base_stake = max(self.min_stake, round(self.sec_base_stake * stake_factor, 2))
                    logger.info(f"⚡ [Concurrent Secondary Sizing] Primary active at Step {primary_step} -> Scaled secondary stake to {self.sec_base_stake:.2f} KES ({stake_factor*100:.0f}%)")

                self.sec_current_stake = self.sec_base_stake
                self.sec_compound_step = 0
                
                # --- Dynamic Range Target Selection for Bet 1 with Conservative Ceiling ---
                min_target = getattr(self, "sec_target_min", 1.5)
                max_target = getattr(self, "sec_target_max", None)
                
                if self.secondary_target_mode in ("2x", "2", "2.0", "2.0x"):
                    min_target = 1.5
                    max_target = 2.0
                elif self.secondary_target_mode in ("3x", "3", "3.0", "3.0x"):
                    min_target = 1.5
                    max_target = 3.0
                elif self.secondary_target_mode in ("auto", "dynamic", "all", "open"):
                    min_target = 1.5
                    max_target = 100.0
                elif self.secondary_target_mode.endswith("x") and self.secondary_target_mode[:-1].replace(".", "", 1).isdigit():
                    min_target = 1.5
                    max_target = float(self.secondary_target_mode[:-1])

                self.sec_target_multiplier = max(1.5, self.select_conservative_secondary_target(
                    min_target=min_target,
                    max_target=max_target
                ))
                logger.info(f"🎯 [Secondary Panel] Evaluated range [{min_target:.2f}x - {max_target or 100.0:.2f}x] ➡️ Selected Target: {self.sec_target_multiplier:.2f}x")
                self.sec_configured_multiplier = None
                self.auto_cashout_configured_sec = False
                
                # ---------------------------------------------------------------------
                # Dynamic Compounding Depth (v2 — calibrated against 89K round baseline)
                # ---------------------------------------------------------------------
                T_target = self.sec_target_multiplier

                # Base depth: 2 for ~2x target, 3 for 3-5x, 4 for 5-10x, 5 for >10x
                if T_target <= 2.5:
                    base_depth = 2
                elif T_target <= 5.0:
                    base_depth = 3
                elif T_target <= 10.0:
                    base_depth = 4
                else:
                    base_depth = 5

                # Trailing-window evidence: recent 2x hit rate
                recent_crashes = list(getattr(self.engine, "recent_crashes", []))[-12:]
                recent_2x_hits = sum(1 for c in recent_crashes[-8:] if c >= 2.0)
                recent_2x_rate = recent_2x_hits / max(1, len(recent_crashes[-8:]))

                if recent_2x_rate >= 0.60:
                    depth_bonus = +1
                    depth_reason = f"hot trailing window ({recent_2x_rate*100:.0f}% >=2x)"
                elif recent_2x_rate >= 0.45:
                    depth_bonus = 0
                    depth_reason = f"neutral trailing window ({recent_2x_rate*100:.0f}% >=2x)"
                else:
                    depth_bonus = -1
                    depth_reason = f"cold trailing window ({recent_2x_rate*100:.0f}% >=2x)"

                comp = getattr(self.engine, "last_composite", None) or {}
                action = comp.get("action", "STANDARD")
                if action == "EXPLOIT_AGGRESSIVE":
                    regime_bonus = +1
                elif action == "EXPLOIT_MILD":
                    regime_bonus = 0
                else:
                    regime_bonus = -1

                # Combined depth: clamp strictly to [2, 5]
                raw_depth = base_depth + depth_bonus + regime_bonus
                computed_depth = max(2, min(5, raw_depth))
                # Phase 2.3: In confirmed aggressive exploit, guarantee target at least 3 for middle compound banking
                if action == "EXPLOIT_AGGRESSIVE" and computed_depth < 3:
                    computed_depth = 3
                self.sec_target_rounds = computed_depth

                logger.info(
                    f"🎯 [Compounding Depth v2] target={T_target:.2f}x | base={base_depth} | "
                    f"regime_bonus={regime_bonus:+d} | depth_bonus={depth_bonus:+d} | "
                    f"final={self.sec_target_rounds} | {depth_reason} | regime={action}"
                )

        secondary_action = "NONE"  # "BET" or "NONE"
        secondary_stake = 0.0

        # Enforce Primary Sequence Exclusion on active secondary betting states with early-step tolerance
        primary_step = self.engine.martingale_step + 1 if (getattr(self.engine, "active_bet_sequence", False) or self.engine.martingale_step > 0) else 0
        max_allowed_step = getattr(self, "sec_max_primary_step_allowed", 2)
        require_idle = getattr(self, "sec_require_primary_idle", False)
        primary_blocked = (primary_step > 0 and require_idle) or (primary_step > max_allowed_step)

        is_forced = getattr(self, "sec_force_override", False)

        if self.sec_state == "WAITING_BET_1":
            if primary_blocked and not is_forced:
                logger.info(f"🛡️ [Primary Sequence Exclusion] Secondary Panel Bet 1 locked out (Primary Martingale active: Step {primary_step}/{self.engine.current_M} > max allowed step {max_allowed_step}).")
                self.sec_state = "IDLE"
            elif (self.sec_cooldown_rounds > 0 or not self.is_secondary_requalified()) and not is_forced:
                logger.info(f"⏳ [Secondary Panel Gate] Secondary Bet 1 blocked by cooldown ({self.sec_cooldown_rounds} rounds left) or requalification (Hits: {self.sec_consecutive_hits}/{getattr(self, 'sec_consecutive_hits_required', 1)}, WindowHits: {getattr(self, 'sec_requalify_hits', 2)}/{getattr(self, 'sec_requalify_window', 5)}).")
                self.sec_state = "IDLE"
            # Check if all metrics align
            elif self.are_secondary_metrics_aligned():
                # Phase C: fusion / post-deep-cold quality gate
                try:
                    kn = self._compute_soft_knobs()
                    if not kn.get("p2_allow", True):
                        logger.info(
                            f"🛡️ [P2 Quality Gate] Denied: {getattr(self, '_p2_deny_reason', kn.get('reasons'))}"
                        )
                        # Stay WAITING_BET_1 for a few rounds so recovery/pending is not wiped
                        self._p2_wait_ticks = int(getattr(self, "_p2_wait_ticks", 0) or 0) + 1
                        _wto = int(getattr(self, "p2_waiting_timeout_rounds", 12) or 12)
                        if self._p2_wait_ticks >= _wto:
                            self.sec_state = "IDLE"
                            self._p2_wait_ticks = 0
                            logger.info(f"⏳ [P2 Wait Timeout] WAITING_BET_1 → IDLE after {_wto} denies")
                        # skip placement this round
                        raise RuntimeError("p2_quality_gate_deny")
                    else:
                        self._p2_wait_ticks = 0
                except RuntimeError:
                    pass
                except Exception as _p2g:
                    logger.debug(f"P2 gate note: {_p2g}")

                if self.sec_state == "WAITING_BET_1":
                    p1_s = float(getattr(self.engine, "base_unit", 1.0) or 1.0)
                    p2_s = 0.0
                    # Re-sync stake to live bankroll before wager placement
                    if hasattr(self.engine, "compute_dual_panel_parameters"):
                        try:
                            p1_s, p2_s, _, _, _, _ = self.engine.compute_dual_panel_parameters(
                                self.get_wagerable_balance()
                            )
                        except Exception:
                            p2_s = 0.0
                        if p2_s and p2_s > 0:
                            self.sec_base_stake = p2_s
                            self.sec_current_stake = p2_s
                    # Scale P2 seed as fraction of P1 unit (not orphan 2 KES)
                    try:
                        prec = self._precision_cfg()
                        ratio = float(prec.get("p2_unit_ratio", 0.35) or 0.35)
                        p1u = float(p1_s or getattr(self.engine, "base_unit", 1.0) or 1.0)
                        scaled = max(float(self.min_stake), round(p1u * ratio, 2))
                        p2_cap = float(prec.get("p2_max_seed", 50.0) or 50.0)
                        self.sec_current_stake = min(
                            p2_cap, max(float(self.sec_current_stake or 0), scaled)
                        )
                        self.sec_base_stake = self.sec_current_stake
                    except Exception:
                        pass

                    # Apply scaling factor if primary sequence is running concurrently in early step
                    if primary_step > 0:
                        stake_factor = getattr(self, "sec_primary_active_stake_mult", 0.50)
                        self.sec_current_stake = max(
                            self.min_stake, round(self.sec_current_stake * stake_factor, 2)
                        )

                    logger.info(
                        f"⚡ [Secondary Panel] Metrics align! Preparing to place Bet 1 "
                        f"(Stake={self.sec_current_stake:.2f} KES, Primary Step={primary_step}) "
                        f"targeting dynamic {self.sec_target_multiplier:.2f}x..."
                    )

                    # Balance protection — use dry-run ledger / wagerable
                    can_place_sec = True
                    _p2_bal = float(self.get_wagerable_balance())
                    if _p2_bal - float(self.sec_current_stake) < 5.0:
                        logger.warning(
                            f"🚨 [BALANCE PROTECTION] Cannot place secondary bet 1 of "
                            f"{self.sec_current_stake} KES. Wagerable {_p2_bal:.2f} KES is insufficient."
                        )
                        can_place_sec = False
                        self.sec_state = "IDLE"

                    if can_place_sec:
                        if not self.panel2_enabled:
                            logger.info(
                                "ℹ️ [Panel 2 Blocked] Secondary panel betting is disabled "
                                "by user command (/panel2_off)."
                            )
                        elif is_betting_active:
                            secondary_action = "BET"
                            secondary_stake = self._finalize_place_stake(
                                float(self.sec_current_stake),
                                floor=float(self.min_stake or 1.0),
                            )
                            self.sec_current_stake = secondary_stake
                        else:
                            logger.info(
                                f"ℹ️ Automated betting is disabled. Simulated placement of "
                                f"secondary panel Bet 1 (Target: {self.sec_target_multiplier:.2f}x):"
                            )
                            self.sec_state = "BET_1_PENDING"
                            self.sec_bet_round_no = round_no + 1
            else:
                logger.info("⏳ [Secondary Panel] Shift detected but metrics do not align yet. Waiting...")

        elif self.sec_state == "COMPOUNDING":
            # ─────────────────────────────────────────────────────────────────
            # Phase 2.1 — Compound survival logic.
            # Panel 2 compound chain runs with its dedicated capital budget.
            # It does NOT abort on shallow Panel 1 steps (Step 2, 3, 4, 5).
            # Hard abort: Panel 1 enters catastrophic late stages (Step >= 6 of 10).
            # Soft abort: Trailing 8-round >=2x hit-rate collapses below 20%.
            # ─────────────────────────────────────────────────────────────────
            primary_step_now = self.engine.martingale_step + 1 if (getattr(self.engine, "active_bet_sequence", False) or self.engine.martingale_step > 0) else 0
            hard_block = primary_step_now >= 6

            recent_crashes = list(getattr(self.engine, "recent_crashes", []))[-12:]
            recent_2x_rate = (
                sum(1 for c in recent_crashes[-8:] if c >= 2.0)
                / max(1, len(recent_crashes[-8:]))
            )
            # Soft-block only after at least one compound step has been placed.
            soft_block = (recent_2x_rate < 0.20) and (int(getattr(self, "sec_compound_step", 0) or 0) >= 1)

            if hard_block or soft_block:
                if hard_block:
                    self._compound_chains_aborted_hard += 1
                if soft_block:
                    self._compound_chains_aborted_soft += 1

                abort_reason = (
                    f"hard_block={hard_block} (P1 step {primary_step_now}/6) | "
                    f"soft_block={soft_block} (trailing 2x rate {recent_2x_rate*100:.0f}% < 20%)"
                )
                logger.info(f"⚠️ [Secondary Panel Compound Abort] {abort_reason}")
                self.sec_state = "IDLE"
                self.sec_configured_multiplier = None
                abort_msg = (
                    f"⚠️ *SECONDARY COMPOUND ABORTED* ⚠️\n"
                    f"• Reason: {abort_reason}\n"
                    f"• Stopped at Step: *{self.sec_compound_step} / {self.sec_target_rounds}*"
                )
                asyncio.create_task(self.send_telegram_alert(abort_msg))
            else:
                logger.info(
                    f"📈 [Compound Continue] Step {self.sec_compound_step + 1}/{self.sec_target_rounds} | "
                    f"stake={self.sec_current_stake:.2f} KES | P1_step={primary_step_now} | 2x_rate={recent_2x_rate*100:.0f}%"
                )
                
                # Balance protection check
                can_place_sec = True
                _p2_bal = float(self.get_wagerable_balance())
                if _p2_bal - float(self.sec_current_stake) < 5.0:
                    logger.warning(
                        f"🚨 [BALANCE PROTECTION] Cannot place secondary compound bet of {self.sec_current_stake} KES. "
                        f"Wagerable {_p2_bal:.2f} KES is insufficient."
                    )
                    can_place_sec = False
                    self.sec_state = "IDLE"
                
                if can_place_sec:
                    if not self.panel2_enabled:
                        logger.info("ℹ️ [Panel 2 Blocked] Secondary panel betting is disabled by user command (/panel2_off).")
                    elif is_betting_active:
                        secondary_action = "BET"
                        secondary_stake = self.sec_current_stake
                    else:
                        logger.info(f"ℹ️ Automated betting is disabled. Simulated placement of secondary compounding step {self.sec_compound_step + 1}:")
                        self.sec_state = "COMPOUNDING_PENDING"
                        self.sec_bet_round_no = round_no + 1

        # Floor stakes to whole KES (canonical P0 policy — never round up!)
        if primary_action == "BET" and primary_stake > 0:
            _p1_floor = finalise_stake_int(primary_stake, (), minimum_kes=max(1, int(getattr(self, "min_stake", 1) or 1)))
            if _p1_floor.approved:
                primary_stake = float(_p1_floor.approved_int)
            else:
                primary_action = "WAIT"
                primary_stake = 0.0
        # P2-Hunter: if base P2 idle, try high-odds hunter ticket (non-shadow)
        if secondary_action != "BET":
            try:
                _h_act, _h_stk, _h_tgt = self.hunter_try_place(
                    int(round_no),
                    primary_step=int(primary_step),
                )
                if _h_act == "BET" and _h_stk > 0:
                    secondary_action = "BET"
                    secondary_stake = float(_h_stk)
                    self.sec_target_multiplier = float(_h_tgt)
                    self.sec_current_stake = secondary_stake
                    # Mark so settlement path can distinguish if needed
                    self._hunter_ticket_active = True
                    logger.info(
                        f"🎯 [P2-Hunter] placing stake={secondary_stake:.2f} "
                        f"target={_h_tgt:.2f}x step={getattr(self, 'hunter_step', 1)}"
                    )
            except Exception as _hp:
                logger.debug(f"hunter place note: {_hp}")

        if secondary_action == "BET" and secondary_stake > 0:
            _p2_floor = finalise_stake_int(secondary_stake, (), minimum_kes=max(1, int(getattr(self, "min_stake", 1) or 1)))
            if _p2_floor.approved:
                secondary_stake = float(_p2_floor.approved_int)
                self.sec_current_stake = secondary_stake
            else:
                secondary_action = "NONE"
                secondary_stake = 0.0
                self.sec_current_stake = 0.0

        # ---------------------------------------------------------------------
        # 3.45 Final Stake Injector (Deep-Martingale Turbo Exploit) Evaluation
        # ---------------------------------------------------------------------
        inj_amount = Decimal("0")
        inj_preview = None
        avail_bal: Optional[float] = None
        if primary_action == "BET" and getattr(self, "injector", None) is not None:
            # Ensure injector sequence is armed whenever P1 is in an active martingale
            try:
                if (
                    getattr(self.injector, "enabled", True)
                    and bool(getattr(self.engine, "active_bet_sequence", False) or self.engine.martingale_step > 0)
                    and not self.injector.is_active_sequence()
                ):
                    _ibal = self.dry_run_balance if self.dry_run else (self.current_balance or self.real_balance or 0.0)
                    _ibal_d = Decimal(str(max(0.0, float(_ibal))))
                    # Soften min balance for dry-run / scaled bankrolls
                    try:
                        if _ibal_d < getattr(self.injector, "min_balance_required", Decimal("999999")):
                            if self.dry_run or _ibal_d >= Decimal("100"):
                                self.injector.min_balance_required = min(
                                    getattr(self.injector, "min_balance_required", Decimal("500")),
                                    Decimal(str(max(100.0, float(_ibal) * 0.05))),
                                )
                    except Exception:
                        pass
                    _sid = f"p1-{int(round_no)}-{int(self.engine.martingale_step)}"
                    try:
                        self.injector.start_sequence(_ibal_d, sequence_id=_sid)
                        logger.info(f"💉 [Injector] Sequence armed for P1 step {self.engine.martingale_step + 1} (sid={_sid})")
                    except Exception as _se:
                        logger.debug(f"injector start_sequence note: {_se}")
            except Exception as _arm_err:
                logger.debug(f"injector arm note: {_arm_err}")
            try:
                avail_bal = self.dry_run_balance if self.dry_run else (self.current_balance or self.real_balance or 0.0)
                sec_res_needed = Decimal(str(secondary_stake)) if (secondary_action == "BET" and secondary_stake > 0) else Decimal("0")

                # CapitalRiskAuthority ceiling:
                # - max_stake==0 and not in active ladder → cancel (NO_NEW / FREEZE)
                # - active ladder: max_stake may include inject headroom; base stake must
                #   not expand into that headroom (reserved for FinalStakeInjector only)
                injector_cap = None
                if self.last_capital_risk_decision is not None and not getattr(self.capital_risk, "shadow_mode", False):
                    injector_cap = float(self.last_capital_risk_decision.max_stake)
                    _cra_action = str(getattr(self.last_capital_risk_decision, "action", "") or "")
                    _active_seq = bool(getattr(self.engine, "active_bet_sequence", False)) or int(
                        getattr(self.engine, "martingale_step", 0) or 0
                    ) > 0
                    if injector_cap <= 0 and not _active_seq:
                        primary_action = "CANCEL"
                        primary_stake = 0.0
                        self._last_injector_block_reason = f"CRA_{_cra_action}_max_stake=0"
                    elif injector_cap > 0:
                        primary_stake = min(float(primary_stake), float(injector_cap))

                # Extract live intelligence signals safely
                _depth_conf: Optional[float] = None
                _seq_prob: Optional[float] = None
                _chaos_conf: Optional[float] = None
                _cold_risk: Optional[float] = None
                try:
                    comp = getattr(self.engine, "last_composite", None) or {}
                    eti_val = comp.get("eti", {}).get("eti", 0.0) if isinstance(comp.get("eti"), dict) else 0.0
                    crashes = list(self.engine.recent_crashes)
                    sma5_val = sum(crashes[-5:]) / 5.0 if len(crashes) >= 5 else 1.5
                    action_val = str(comp.get("action", "STANDARD"))
                    if hasattr(self, "depth_tracker") and self.depth_tracker:
                        _depth_conf = self.depth_tracker.get_confidence(1, eti_val, sma5_val, action_val)
                    if hasattr(self, "seq_pattern_tracker") and self.seq_pattern_tracker and len(self.recent_classes) >= self.seq_pattern_tracker.min_ngram:
                        _seq_prob = self.seq_pattern_tracker.get_win_rate_for_sequence(list(self.recent_classes))
                    if hasattr(self, "chaos_step_classifier") and self.chaos_step_classifier:
                        _c_sum = self.chaos_step_classifier.get_summary()
                        if _c_sum and "confidence" in _c_sum:
                            _chaos_conf = float(_c_sum["confidence"])
                    if hasattr(self, "cold_monitor") and self.cold_monitor:
                        _cold_sum = self.cold_monitor.get_summary()
                        if _cold_sum and "risk_score" in _cold_sum:
                            _cold_risk = float(_cold_sum["risk_score"])
                except Exception as sig_err:
                    logger.debug(f"💉 [Injector] Signal probe note: {sig_err}")

                # Intelligent injection point (capital-aware early/late trigger)
                try:
                    if getattr(self, "injector", None) is not None and bool(getattr(self.injector, "enabled", True)):
                        _it = self.compute_intelligent_injection_trigger(
                            martingale_step=int(self.engine.martingale_step),
                            current_M=int(self.engine.current_M),
                            start_stake=float(getattr(self.engine, "martingale_start_stake", primary_stake) or primary_stake),
                            balance=float(avail_bal),
                        )
                        _old_trig = int(getattr(self.injector, "trigger_after_losses", 4) or 4)
                        if int(_it["trigger"]) != _old_trig:
                            self.injector.trigger_after_losses = int(_it["trigger"])
                            logger.info(
                                f"💉 [Injector Trigger] {_old_trig} → {_it['trigger']} | {_it['reason']}"
                            )
                except Exception as _trig_err:
                    logger.debug(f"injector trigger note: {_trig_err}")

                try:
                    inj_preview = self.injector.preview_injection(
                        base_stake=Decimal(str(primary_stake)),
                        martingale_step=int(self.engine.martingale_step),
                        active_sequence=bool(getattr(self.engine, "active_bet_sequence", False)),
                        available_balance=Decimal(str(avail_bal)),
                        other_exposure=sec_res_needed,
                        engine=self.engine,
                        depth_confidence=_depth_conf,
                        seq_pattern_prob=_seq_prob,
                        chaos_confidence=_chaos_conf,
                        cold_risk_score=_cold_risk,
                        entry_T=getattr(self, "_seq_entry_T", None) or getattr(self.engine, "current_T", None),
                    )
                except TypeError:
                    # Graceful backwards-compatibility fallback if local final_stake_injector.py is an older version
                    inj_preview = self.injector.preview_injection(
                        base_stake=Decimal(str(primary_stake)),
                        martingale_step=int(self.engine.martingale_step),
                        active_sequence=bool(getattr(self.engine, "active_bet_sequence", False)),
                        available_balance=Decimal(str(avail_bal)),
                        other_exposure=sec_res_needed,
                    )
                _inj_amt_chk = inj_preview.get("injection_stake", Decimal("0")) or Decimal("0")
                try:
                    _inj_amt_chk = Decimal(str(_inj_amt_chk))
                except Exception:
                    _inj_amt_chk = Decimal("0")
                if inj_preview.get("inject", False) or _inj_amt_chk >= Decimal("1"):
                    inj_amount = _inj_amt_chk if _inj_amt_chk >= Decimal("1") else inj_preview.get("injection_stake", Decimal("0"))
                    # Canonical P0 ordering: apply CRA / balance ceiling BEFORE committing injector reserve!
                    _pre_base = float(floor_kes_int(primary_stake, minimum_kes=1))
                    _cand_combined = _pre_base + float(inj_amount)
                    _cra_ceil = (
                        float(self.last_capital_risk_decision.max_stake)
                        if (self.last_capital_risk_decision is not None and not getattr(self.capital_risk, "shadow_mode", False))
                        else _cand_combined
                    )
                    _bal_ceil = max(0.0, float(avail_bal or 0.0) - 5.0 - float(sec_res_needed or 0))
                    _comb_ok = finalise_stake_int(
                        _cand_combined,
                        (),
                        named_limits={"cra_ceiling": _cra_ceil, "balance_ceiling": _bal_ceil},
                        minimum_kes=1,
                    )
                    effective_injection_int = max(0, _comb_ok.approved_int - int(_pre_base)) if _comb_ok.approved else 0
                    if effective_injection_int < float(inj_amount):
                        logger.warning(
                            f"🛡️ [Injector] Ceiling reduced injection BEFORE commit: "
                            f"{inj_amount} -> {effective_injection_int} KES (binding={_comb_ok.binding_limit_name})"
                        )
                    inj_amount = Decimal(str(effective_injection_int))
                    committed_id = ""
                    if inj_amount >= Decimal("1"):
                        _dec = inj_preview.get("decision")
                        _override_stk = getattr(_dec, "effective_stake", None) if _dec is not None else None
                        _override_res = getattr(_dec, "effective_reserve_ceiling", None) if _dec is not None else inj_preview.get("effective_reserve_ceiling")
                        try:
                            try:
                                committed_id = self.injector.commit_injection(
                                    base_stake=Decimal(str(int(_pre_base))),
                                    injection_stake=inj_amount,
                                    round_number=int(round_no + 1),
                                    balance=Decimal(str(avail_bal)),
                                    override_start_stake=_override_stk,
                                    override_reserve_ceiling=_override_res,
                                )
                            except TypeError:
                                committed_id = self.injector.commit_injection(
                                    base_stake=Decimal(str(int(_pre_base))),
                                    injection_stake=inj_amount,
                                    round_number=int(round_no + 1),
                                    balance=Decimal(str(avail_bal)),
                                )
                        except Exception as c_err:
                            logger.error(f"💉 [Injector] Pre-commit error: {c_err}", exc_info=True)
                            committed_id = ""

                    if committed_id:
                        _committed_inj_f = float(inj_amount)
                        primary_stake = _pre_base
                        logger.info(
                            f"💉 [Injector Activated] Deep-Martingale Boost: Injected +{_committed_inj_f:.0f} KES "
                            f"on top of Base {primary_stake:.2f} KES -> Total Stake: "
                            f"{primary_stake + _committed_inj_f:.2f} KES "
                            f"({inj_preview.get('reason', '')})"
                        )
                        self.last_base_stake = primary_stake
                        self.last_injection_stake = _committed_inj_f
                        primary_stake = primary_stake + _committed_inj_f

                        # Defer active_seq_drawdown mutation until physical placement succeeds (tracked for rollback).
                        self._pending_inj_drawdown_delta = _committed_inj_f
                        self.engine.active_seq_drawdown = round(
                            getattr(self.engine, "active_seq_drawdown", 0.0) + _committed_inj_f, 2
                        )
                    else:
                        self.last_base_stake = primary_stake
                        self.last_injection_stake = 0.0
                        refusal_reason = inj_preview.get("reason", "no reason provided")
                        self._last_injector_block_reason = str(refusal_reason)
                        logger.info(
                            f"💉 [Injector] Preview suggested +{inj_amount} KES but commit was refused "
                            f"({refusal_reason}); holding physical stake at {primary_stake:.2f} KES."
                        )
                elif inj_preview.get("abort_sequence", False):
                    self.injector.abort_sequence(inj_preview.get("reason", "preview abort"))
                    self.last_base_stake = primary_stake
                    self.last_injection_stake = 0.0
                    self._last_injector_block_reason = str(inj_preview.get("reason", "preview abort"))
                else:
                    self.last_base_stake = primary_stake
                    self.last_injection_stake = 0.0
                    _blk = str(inj_preview.get("reason", "") or "")
                    if _blk:
                        self._last_injector_block_reason = _blk
                    # Telemetry when ladder is active but injector stayed silent
                    try:
                        _step = int(getattr(self.engine, "martingale_step", 0) or 0)
                        if _step >= 2 and _blk and primary_action == "BET":
                            logger.info(f"💉 [Injector SILENT] step={_step} reason={_blk}")
                    except Exception:
                        pass
            except Exception as inj_err:
                logger.error(f"💉 [Injector] Preview error: {inj_err}", exc_info=True)
                self.last_base_stake = primary_stake
                self.last_injection_stake = 0.0
                self._last_injector_block_reason = f"preview_error:{inj_err}"
        else:
            self.last_base_stake = primary_stake if primary_action == "BET" else 0.0
            self.last_injection_stake = 0.0


        # Fallback turbo inject when module is silent but capital hierarchy has injector budget
        try:
            if (
                primary_action == "BET"
                and primary_stake > 0
                and float(inj_amount or 0) <= 0
                and bool(getattr(self.engine, "active_bet_sequence", False) or self.engine.martingale_step > 0)
            ):
                _trig = self.compute_intelligent_injection_trigger(
                    martingale_step=int(self.engine.martingale_step),
                    current_M=int(self.engine.current_M),
                    start_stake=float(getattr(self.engine, "martingale_start_stake", primary_stake) or primary_stake),
                    balance=float(self.dry_run_balance if self.dry_run else (self.current_balance or 0.0)),
                )
                _step1 = int(self.engine.martingale_step) + 1  # human step
                if _step1 >= int(_trig.get("trigger", 3)):
                    _inj_budget = float(_trig.get("injector_budget", 0) or 0)
                    _base = float(getattr(self.engine, "martingale_start_stake", primary_stake) or primary_stake)
                    _inj_cfg = self.config.get("injector") if isinstance(self.config.get("injector"), dict) else {}
                    _relief = float(_inj_cfg.get("shortfall_relief_fraction", 0.35) or 0.35)
                    _frac = float(_inj_cfg.get("max_inject_frac_of_next_stake", 0.40) or 0.40)
                    _path_frac = float(_inj_cfg.get("path_support_frac", 0.20) or 0.20)
                    _pressure = float(_trig.get("pressure", 0) or 0)
                    _rem = float(_trig.get("remaining_cost", 0) or 0)
                    _p_thr = float(_inj_cfg.get("pressure_threshold", 0.75) or 0.75)
                    _early = int(_inj_cfg.get("inject_early_step", 2) or 2)
                    # Path-support OR classic pressure — do not wait for ruin-level shortfall
                    if _rem > 0 and (_pressure >= _p_thr or _step1 >= max(3, _early + 1)):
                        _scale = _relief if _pressure >= 1.0 else _path_frac
                        _add = min(
                            max(_base, 1.0),
                            max(1.0, _inj_budget * _scale),
                            primary_stake * min(_frac, max(_path_frac, 0.15)),
                            _inj_budget,
                        )
                        _add = float(max(0, int(math.floor(_add))))
                        if _add >= 1 and _inj_budget >= _add and getattr(self, "injector", None) is not None:
                            # Never bypass injector lifecycle: commit fallback injection through commit_injection()
                            _fb_bal = Decimal(str(self.dry_run_balance if self.dry_run else (self.current_balance or 0.0)))
                            _fb_cid = self.injector.commit_injection(
                                base_stake=Decimal(str(int(floor_kes_int(primary_stake, minimum_kes=1)))),
                                injection_stake=Decimal(str(int(_add))),
                                round_number=int(round_no + 1),
                                balance=_fb_bal,
                            )
                            if _fb_cid:
                                primary_stake = float(primary_stake + _add)
                                inj_amount = Decimal(str(int(_add)))
                                self.last_injection_stake = _add
                                self._pending_inj_drawdown_delta = _add
                                logger.info(
                                    f"💉 [Injector Fallback Committed] step={_step1} trigger={_trig.get('trigger')} "
                                    f"+{_add:.0f} KES → stake {primary_stake:.0f} | p={_pressure:.2f} | {_trig.get('reason')}"
                                )
        except Exception as _fb_err:
            logger.debug(f"injector fallback note: {_fb_err}")

        if primary_action == "BET" and primary_stake > 0:
            _final_p1_app = finalise_stake_int(primary_stake, (), minimum_kes=max(1, int(getattr(self, "min_stake", 1) or 1)))
            if _final_p1_app.approved:
                primary_stake = float(_final_p1_app.approved_int)
                self.last_stake = primary_stake
            else:
                primary_action = "WAIT"
                primary_stake = 0.0
                self.last_stake = 0.0
            # P0 FIX: Do NOT set _pending_p1_stake or call sg_register_place BEFORE _final_execution_gate() approves!

        # ---------------------------------------------------------------------
        # 3.5 Real-Time Dual-Panel Combined Solvency Margin Guard
        # ---------------------------------------------------------------------
        # Verify that combined total capital exposure (Primary Stake + Secondary Stake + 5.00 KES Reserve)
        # does not exceed the current available account balance.
        total_planned_exposure = (primary_stake if primary_action == "BET" else 0.0) + (secondary_stake if secondary_action == "BET" else 0.0)
        if is_betting_active and self.current_balance is not None and total_planned_exposure > 0:
            reserve_floor = 5.00
            if self.current_balance - total_planned_exposure < reserve_floor:
                logger.warning(
                    f"🚨 [COMBINED SOLVENCY GUARD] Total planned exposure ({total_planned_exposure:.2f} KES = "
                    f"Primary: {primary_stake:.2f} + Secondary: {secondary_stake:.2f}) leaves balance "
                    f"({self.current_balance - total_planned_exposure:.2f} KES) < {reserve_floor:.2f} KES reserve."
                )
                # First priority: Preserve primary Martingale sequence, cancel secondary bet
                if secondary_action == "BET" and (self.current_balance - primary_stake >= reserve_floor):
                    logger.info(f"🛡️ [Solvency Guard] De-escalating secondary panel bet ({secondary_stake:.2f} KES) to protect Primary Martingale sequence.")
                    secondary_action = "NONE"
                    secondary_stake = 0.0
                    self.sec_state = "IDLE"
                else:
                    # If even primary alone breaches reserve, abort both safely
                    primary_action = "CANCEL"
                    primary_stake = 0.0
                    secondary_action = "NONE"
                    secondary_stake = 0.0
                    if getattr(self.engine, "active_bet_sequence", False):
                        self.engine.active_bet_sequence = False
                        self.engine.martingale_step = 0
                        self.engine.martingale_start_stake = 0.0
                    self.sec_state = "IDLE"

        # ---------------------------------------------------------------------
        # 4. Concurrent Execution of Primary and Secondary Panel Actions
        # ---------------------------------------------------------------------
        p1_placed = False
        p2_placed = False
        target_to_configure = 2.00
        # Reset post-gate stake trackers before executing P1/P2 for this round
        self._last_p1_authorized_stake = None
        self._last_p2_authorized_stake = None

        async def run_primary_task():
            nonlocal p1_placed, primary_action, primary_stake
            if primary_action == "BET":
                self._ensure_p0_authorities()
                _p1_rid = f"P1_r{int(round_no) + 1}_{int(time.time() * 1000)}"
                # P0 F05: Refuse to prepare/place P1 while an unresolved UNKNOWN order exists
                _p1_can, _p1_why = self.exec_adapter.can_prepare("P1")
                if getattr(self, "_p1_unknown_order", False) or not _p1_can:
                    logger.error(f"🛑 [P1 UNKNOWN LOCK] Retaining prior state & blocking new P1 bet: {_p1_why}")
                    self._last_p1_authorized_stake = 0.0
                    self.last_stake = 0.0
                    self._emit_diag(DiagnosticSeverity.LEVEL_3_CRITICAL, "P1", "UNKNOWN_LOCK_HOLD", _p1_why, round_no=round_no + 1, panel_id="P1")
                    return

                _p1_entry = self.bet_ledger.propose(
                    round_id=int(round_no) + 1,
                    panel_id="P1",
                    strategy_id="AGM_PRIMARY",
                    proposed_base=primary_stake,
                    proposed_injection=float(getattr(self, "last_injection_stake", 0.0) or 0.0),
                    target_multiplier=2.0,
                    event_id=_p1_rid,
                )
                # Final Execution Gate: absolute last safety barrier + durable reservation
                gate_sig, gate_stake, gate_reason = self._final_execution_gate(
                    primary_action,
                    primary_stake,
                    panel_id="P1",
                    reservation_id=_p1_rid,
                    commit_reservation=True,
                )
                if gate_sig != "BET":
                    logger.info(f"⏸️ [FINAL EXECUTION GATE] Physical bet suppressed: {gate_reason}")
                    self.bet_ledger.authorize(_p1_entry.event_id, approved_combined_int=0, reason=gate_reason)
                    self.capital_auth.release(_p1_rid)
                    # P0 FIX: Clear all pending P1 state & roll back pre-committed injection so Round N+1 cannot phantom-settle!
                    self.real_bet_placed_in_current_round = False
                    p1_placed = False
                    self._p1_bet_active = False
                    self._pending_p1_stake = 0.0
                    self._last_p1_authorized_stake = 0.0
                    self.last_signal = "WAIT"
                    self.last_stake = 0.0
                    self.last_base_stake = 0.0
                    self.last_injection_stake = 0.0
                    _dd_delta = float(getattr(self, "_pending_inj_drawdown_delta", 0.0) or 0.0)
                    if _dd_delta > 0:
                        self.engine.active_seq_drawdown = round(
                            max(0.0, float(getattr(self.engine, "active_seq_drawdown", 0.0) or 0.0) - _dd_delta), 2
                        )
                        self._pending_inj_drawdown_delta = 0.0
                    if getattr(self, "injector", None) is not None and self.injector.pending_bet is not None:
                        try:
                            self.injector.abort_sequence(f"Final execution gate suppressed: {gate_reason}")
                        except Exception:
                            pass
                    return
                primary_stake = gate_stake
                self._last_p1_authorized_stake = float(primary_stake)
                self.last_stake = float(primary_stake)
                self.bet_ledger.authorize(
                    _p1_entry.event_id,
                    approved_combined_int=int(primary_stake),
                    actual_injection_int=int(floor_kes_int(getattr(self, "last_injection_stake", 0.0) or 0.0)),
                    reason=gate_reason,
                )
                self.bet_ledger.reserve(_p1_entry.event_id, "capital_auth_reserved")
                if self.dry_run:
                    self.bet_ledger.mark_simulated_submitted(_p1_entry.event_id, int(primary_stake), f"dry_order={_p1_rid}")
                else:
                    self.bet_ledger.mark_submitted(_p1_entry.event_id, int(primary_stake), f"order={_p1_rid}")

                logger.info(f"🎯 Placer: Signal is BET! Initiating bet execution for stake {primary_stake:.2f} KES on panel #1...")
                success = await self.execute_bet(0, primary_stake, order_id=_p1_rid)
                _exec_out = str(getattr(self, "_last_exec_outcome", "REJECTED"))
                if success:
                    if self.dry_run or _exec_out == "SIMULATED_PLACED":
                        self.bet_ledger.mark_simulated(_p1_entry.event_id, int(primary_stake), "dry_run_p1")
                        self.capital_auth.release(_p1_rid)
                        self._active_p1_event_id = _p1_entry.event_id
                        self._active_p1_order_id = _p1_rid
                    else:
                        self.bet_ledger.mark_placement(_p1_entry.event_id, LifecycleStatus.ACCEPTED, "confirmed_dom")
                        self._active_p1_event_id = _p1_entry.event_id
                        self._active_p1_order_id = _p1_rid
                    logger.info("✅ Bet placed successfully on panel #1!")
                    self.real_bet_placed_in_current_round = True
                    p1_placed = True
                    self._p1_bet_active = True
                    self._pending_p1_stake = float(primary_stake)
                    self._pending_inj_drawdown_delta = 0.0
                    # Register SG identity ONLY after gate approval AND successful placement (source of truth)
                    try:
                        self.sg_register_place("P1", float(primary_stake), int(round_no + 1))
                    except Exception:
                        pass
                    try:
                        db_manager.insert_bet(
                            round_no=round_no + 1,
                            panel_index=0,
                            stake=primary_stake,
                            target_multiplier=2.00,
                            outcome="pending",
                            profit=0.0,
                            step=self.engine.martingale_step + 1
                        )
                    except Exception as db_err:
                        logger.error(f"Failed to record primary bet into SQLite: {db_err}")
                elif _exec_out == "UNKNOWN" or getattr(self, "_p1_unknown_order", False):
                    # P0 F05: Retain pending stake, reservation, order ID, and injector pending_bet until reconciled!
                    logger.error(
                        f"🧊 [P1 UNKNOWN PRESERVED] Retaining pending stake={primary_stake:.2f}, "
                        f"order={_p1_rid}, capital reservation, and injector state until manual reconcile."
                    )
                    self.bet_ledger.mark_placement(_p1_entry.event_id, LifecycleStatus.UNKNOWN, "ambiguous_click_retained")
                    self.capital_auth.mark_unknown(_p1_rid, "ambiguous_p1_click")
                    self._active_p1_event_id = _p1_entry.event_id
                    self._active_p1_order_id = _p1_rid
                    self._p1_bet_active = True
                    self._pending_p1_stake = float(primary_stake)
                    self.last_signal = "UNKNOWN_RECONCILE"
                    self._last_p1_authorized_stake = 0.0
                    if getattr(self, "injector", None) is not None and self.injector.pending_bet is not None:
                        try:
                            self.injector.settle("unknown", bet_id=self.injector.pending_bet.bet_id)
                        except Exception:
                            pass
                else:
                    logger.error("❌ Failed to place bet on panel #1 (explicitly rejected pre-click).")
                    if self.dry_run:
                        self.bet_ledger.mark_simulated_rejected(_p1_entry.event_id, "dry_run_execution_rejected")
                    else:
                        self.bet_ledger.mark_placement(_p1_entry.event_id, LifecycleStatus.REJECTED, "execution_rejected")
                    self.capital_auth.release(_p1_rid)
                    self.real_bet_placed_in_current_round = False
                    p1_placed = False
                    self._p1_bet_active = False
                    self._pending_p1_stake = 0.0
                    self._last_p1_authorized_stake = 0.0
                    self.last_signal = "FAILED_CLICK"
                    self.last_stake = 0.0
                    self.last_base_stake = 0.0
                    self.last_injection_stake = 0.0
                    _dd_delta = float(getattr(self, "_pending_inj_drawdown_delta", 0.0) or 0.0)
                    if _dd_delta > 0:
                        self.engine.active_seq_drawdown = round(
                            max(0.0, float(getattr(self.engine, "active_seq_drawdown", 0.0) or 0.0) - _dd_delta), 2
                        )
                        self._pending_inj_drawdown_delta = 0.0
                    # Roll back the pre-committed injection ONLY on explicit rejection (never UNKNOWN)
                    if getattr(self, "injector", None) is not None and self.injector.pending_bet is not None:
                        try:
                            self.injector.abort_sequence("Execution explicitly rejected on panel #1")
                        except Exception:
                            pass
            elif primary_action == "CANCEL":
                logger.info("⏳ Placer: Signal is WAIT/STOP. Ensuring no pending bet is active on panel #1...")
                cancelled = await self.cancel_pending_bet(0)
                if cancelled:
                    logger.info("🛑 Pending bet cancelled successfully on panel #1!")
                self._p1_bet_active = False
                self._pending_p1_stake = 0.0

        async def run_secondary_task():
            nonlocal p2_placed, target_to_configure, secondary_stake
            if secondary_action == "BET":
                self._ensure_p0_authorities()
                _p2_rid = f"P2_r{int(round_no) + 1}_{int(time.time() * 1000)}"
                # P0 F05: Refuse P2 entry while an unresolved UNKNOWN order exists
                _p2_can, _p2_why = self.exec_adapter.can_prepare("P2")
                if getattr(self, "_p2_unknown_order", False) or not _p2_can:
                    logger.error(f"🛑 [P2 UNKNOWN LOCK] Blocking new P2 bet: {_p2_why}")
                    self._last_p2_authorized_stake = 0.0
                    self._emit_diag(DiagnosticSeverity.LEVEL_3_CRITICAL, "P2", "UNKNOWN_LOCK_HOLD", _p2_why, round_no=round_no + 1, panel_id="P2")
                    return

                _p2_entry = self.bet_ledger.propose(
                    round_id=int(round_no) + 1,
                    panel_id="P2",
                    strategy_id="P2_COMPOUND",
                    proposed_base=secondary_stake,
                    target_multiplier=float(self.sec_target_multiplier) if self.sec_state == "WAITING_BET_1" else 2.00,
                    event_id=_p2_rid,
                )
                # P0 FIX: Panel 2 MUST pass the identical last-mile Final Execution Gate,
                # accounting for P1's committed stake so P1 + P2 never double-spend capital.
                _p1_reserved = float(primary_stake) if p1_placed else 0.0
                _p2_gate_sig, _p2_gate_stake, _p2_gate_reason = self._final_execution_gate(
                    secondary_action,
                    secondary_stake,
                    other_panel_reserved=_p1_reserved,
                    panel_id="P2",
                    reservation_id=_p2_rid,
                    commit_reservation=True,
                )
                if _p2_gate_sig != "BET":
                    logger.info(f"⏸️ [FINAL EXECUTION GATE P2] Secondary bet suppressed: {_p2_gate_reason}")
                    self.bet_ledger.authorize(_p2_entry.event_id, approved_combined_int=0, reason=_p2_gate_reason)
                    self.capital_auth.release(_p2_rid)
                    p2_placed = False
                    self._p2_bet_active = False
                    self._pending_p2_stake = 0.0
                    self._last_p2_authorized_stake = 0.0
                    self.sec_current_stake = 0.0
                    self.sec_state = "IDLE" if self.sec_state == "WAITING_BET_1" else "IDLE"
                    return
                secondary_stake = _p2_gate_stake
                self._last_p2_authorized_stake = float(secondary_stake)
                self.sec_current_stake = secondary_stake
                self.bet_ledger.authorize(_p2_entry.event_id, approved_combined_int=int(secondary_stake), reason=_p2_gate_reason)
                self.bet_ledger.reserve(_p2_entry.event_id, "capital_auth_reserved")

                if len(self.panels) < 2:
                    logger.info("🔍 Locating panels to ensure panel #2 is available...")
                    await self.find_betting_panels()

                if len(self.panels) >= 2:
                    target_to_configure = float(self.sec_target_multiplier) if self.sec_state == "WAITING_BET_1" else 2.00

                    # Adaptive Auto Cash Out configuration: Reconfigures when multiplier target changes
                    if getattr(self, "sec_configured_multiplier", None) != target_to_configure or not getattr(self, "auto_cashout_configured_sec", False):
                        logger.info(f"⚙️ Configuring secondary betting panel Auto Cash Out to {target_to_configure:.2f}x...")
                        config_sec_ok = await self.setup_auto_cashout(1, target_multiplier=target_to_configure)
                        if config_sec_ok:
                            self.auto_cashout_configured_sec = True
                            self.sec_configured_multiplier = target_to_configure
                        else:
                            logger.error("❌ Failed to configure Auto Cash Out on panel #2.")
                            if self.dry_run:
                                logger.info("🧪 [P2 SIM] Skipping cashout config failure in dry-run — continuing.")
                                self.sec_configured_multiplier = target_to_configure
                            else:
                                self.bet_ledger.mark_placement(_p2_entry.event_id, LifecycleStatus.REJECTED, "cashout_config_failed")
                                self.capital_auth.release(_p2_rid)
                                self.sec_state = "IDLE"
                                return

                    if self.dry_run:
                        self.bet_ledger.mark_simulated_submitted(_p2_entry.event_id, int(secondary_stake), f"dry_order={_p2_rid}")
                    else:
                        self.bet_ledger.mark_submitted(_p2_entry.event_id, int(secondary_stake), f"order={_p2_rid}")
                    logger.info(f"🚀 Placing secondary panel bet of {secondary_stake:.2f} KES on panel #2 (Target: {target_to_configure:.2f}x)...")
                    sec_ok = await self.execute_bet(1, secondary_stake, order_id=_p2_rid)
                    _sec_out = str(getattr(self, "_last_exec_outcome", "REJECTED"))
                    if sec_ok:
                        if self.dry_run or _sec_out == "SIMULATED_PLACED":
                            self.bet_ledger.mark_simulated(_p2_entry.event_id, int(secondary_stake), "dry_run_p2")
                            self.capital_auth.release(_p2_rid)
                            self._active_p2_event_id = _p2_entry.event_id
                            self._active_p2_order_id = _p2_rid
                        else:
                            self.bet_ledger.mark_placement(_p2_entry.event_id, LifecycleStatus.ACCEPTED, "confirmed_dom")
                            self._active_p2_event_id = _p2_entry.event_id
                            self._active_p2_order_id = _p2_rid
                        logger.info(f"✅ Secondary panel bet placed successfully at target {target_to_configure:.2f}x!")
                        p2_placed = True
                        self._p2_bet_active = True
                        self._pending_p2_stake = secondary_stake
                        try:
                            self.sg_register_place("P2", float(secondary_stake), int(round_no + 1))
                        except Exception:
                            pass
                        # Draw down P1→P2 generation budget when secondary capital is deployed
                        try:
                            consumed = self.consume_p2_generation(secondary_stake)
                            if consumed > 0:
                                logger.info(
                                    f"🧬 [P2 Budget Deployed] consumed={consumed:.2f} | "
                                    f"remaining_budget={getattr(self, 'p2_generation_budget', 0):.2f}"
                                )
                        except Exception:
                            pass
                        try:
                            db_manager.insert_bet(
                                round_no=round_no + 1,
                                panel_index=1,
                                stake=secondary_stake,
                                target_multiplier=target_to_configure,
                                outcome="pending",
                                profit=0.0,
                                step=self.sec_compound_step + 1
                            )
                        except Exception as db_err:
                            logger.error(f"Failed to record secondary bet into SQLite: {db_err}")
                        if self.sec_state == "WAITING_BET_1":
                            self.sec_state = "BET_1_PENDING"
                            self.sec_bet_round_no = round_no + 1
                        elif self.sec_state == "COMPOUNDING":
                            self.sec_state = "COMPOUNDING_PENDING"
                            self.sec_bet_round_no = round_no + 1
                    elif _sec_out == "UNKNOWN" or getattr(self, "_p2_unknown_order", False):
                        logger.error(f"🧊 [P2 UNKNOWN PRESERVED] Retaining stake={secondary_stake:.2f}, order={_p2_rid} until reconcile.")
                        self.bet_ledger.mark_placement(_p2_entry.event_id, LifecycleStatus.UNKNOWN, "ambiguous_p2_click_retained")
                        self.capital_auth.mark_unknown(_p2_rid, "ambiguous_p2_click")
                        self._active_p2_event_id = _p2_entry.event_id
                        self._active_p2_order_id = _p2_rid
                        self._p2_bet_active = True
                        self._pending_p2_stake = secondary_stake
                        self._last_p2_authorized_stake = 0.0
                    else:
                        _sec_reason = str(getattr(self, "_last_exec_reason", "EXECUTION_REJECTED") or "EXECUTION_REJECTED")
                        if self.dry_run:
                            if _sec_reason == "PANEL_UNAVAILABLE" and self._is_secondary_missing_panel_sim_authorized():
                                logger.info(
                                    "🧪 [P2 SIM] Secondary panel unavailable under explicit simulation authorization "
                                    "— booking SIMULATED_PLACED (never ACCEPTED)."
                                )
                                self.bet_ledger.mark_simulated(_p2_entry.event_id, int(secondary_stake), "dry_run_panel_unavailable_authorized")
                                self.capital_auth.release(_p2_rid)
                                self._active_p2_event_id = _p2_entry.event_id
                                self._active_p2_order_id = _p2_rid
                                p2_placed = True
                                self._p2_bet_active = True
                                self._pending_p2_stake = secondary_stake
                                try:
                                    self.consume_p2_generation(secondary_stake)
                                except Exception:
                                    pass
                                if self.sec_state == "WAITING_BET_1":
                                    self.sec_state = "BET_1_PENDING"
                                    self.sec_bet_round_no = round_no + 1
                                elif self.sec_state == "COMPOUNDING":
                                    self.sec_state = "COMPOUNDING_PENDING"
                                    self.sec_bet_round_no = round_no + 1
                            else:
                                logger.error(
                                    f"❌ [P2 DRY-RUN REJECTED] Secondary execute_bet failed ({_sec_reason}) "
                                    f"— recording SIMULATED_REJECTED (never SIMULATED_PLACED)."
                                )
                                self.bet_ledger.mark_simulated_rejected(
                                    _p2_entry.event_id, f"dry_run_execution_rejected:{_sec_reason}"
                                )
                                self.capital_auth.release(_p2_rid)
                                self._active_p2_event_id = None
                                self._active_p2_order_id = None
                                p2_placed = False
                                self._p2_bet_active = False
                                self._pending_p2_stake = 0.0
                                self._last_p2_authorized_stake = 0.0
                                self.sec_current_stake = 0.0
                                if self.sec_state == "WAITING_BET_1":
                                    self.sec_state = "IDLE"
                                else:
                                    self.sec_state = "FAILED"
                        else:
                            logger.error("❌ Failed to place secondary panel bet.")
                            self.bet_ledger.mark_placement(_p2_entry.event_id, LifecycleStatus.REJECTED, f"execution_rejected:{_sec_reason}")
                            self.capital_auth.release(_p2_rid)
                            self._active_p2_event_id = None
                            self._active_p2_order_id = None
                            p2_placed = False
                            self._p2_bet_active = False
                            self._pending_p2_stake = 0.0
                            self._last_p2_authorized_stake = 0.0
                            self.sec_current_stake = 0.0
                            if self.sec_state == "WAITING_BET_1":
                                self.sec_state = "IDLE"
                            else:
                                self.sec_state = "FAILED"
                else:
                    # Only simulate missing secondary panel when dry-run fallback is explicitly authorized
                    if self._is_secondary_missing_panel_sim_authorized():
                        logger.info(
                            f"🧪 [P2 SIM] Panels < 2 on screen (explicitly authorized) — booking SIMULATED_PLACED "
                            f"{secondary_stake:.2f} KES (state={self.sec_state})"
                        )
                        self.bet_ledger.mark_simulated(_p2_entry.event_id, int(secondary_stake), "dry_run_panels_missing_authorized")
                        self.capital_auth.release(_p2_rid)
                        self._active_p2_event_id = _p2_entry.event_id
                        self._active_p2_order_id = _p2_rid
                        p2_placed = True
                        self._p2_bet_active = True
                        self._pending_p2_stake = secondary_stake
                        try:
                            self.consume_p2_generation(secondary_stake)
                        except Exception:
                            pass
                        if self.sec_state == "WAITING_BET_1":
                            self.sec_state = "BET_1_PENDING"
                            self.sec_bet_round_no = round_no + 1
                        elif self.sec_state == "COMPOUNDING":
                            self.sec_state = "COMPOUNDING_PENDING"
                            self.sec_bet_round_no = round_no + 1
                    elif self.dry_run:
                        logger.warning(
                            "⚠️ [P2 DRY-RUN REJECTED] Less than 2 panels available and missing-panel simulation "
                            "fallback is not explicitly authorized — recording SIMULATED_REJECTED."
                        )
                        self.bet_ledger.mark_simulated_rejected(_p2_entry.event_id, "dry_run_panels_missing_unauthorized")
                        self.capital_auth.release(_p2_rid)
                        self._active_p2_event_id = None
                        self._active_p2_order_id = None
                        p2_placed = False
                        self._p2_bet_active = False
                        self._pending_p2_stake = 0.0
                        if self.sec_state == "WAITING_BET_1":
                            self.sec_state = "IDLE"
                        else:
                            self.sec_state = "FAILED"
                    else:
                        logger.warning("⚠️ Cannot place secondary bet: Less than 2 panels available on screen.")
                        self.bet_ledger.mark_placement(_p2_entry.event_id, LifecycleStatus.REJECTED, "panels_missing")
                        self.capital_auth.release(_p2_rid)
                        self._active_p2_event_id = None
                        self._active_p2_order_id = None
                        p2_placed = False
                        self._p2_bet_active = False
                        self._pending_p2_stake = 0.0
                        if self.sec_state == "WAITING_BET_1":
                            self.sec_state = "IDLE"
                        else:
                            self.sec_state = "FAILED"

        # Execute both tasks SERIALLY with human-like randomized spacing (never concurrent asyncio.gather)
        if is_betting_active:
            await run_primary_task()
            if secondary_action == "BET":
                # Add human-like natural delay between interacting with panel 1 and panel 2
                await asyncio.sleep(random.uniform(0.3, 0.7))
                await run_secondary_task()

        # Centralized Implied Balance Ledger & Sequenced Telegram Alerts:
        # Upon placing bets, compute implied balance from the balance scraped during previous round end.
        # Send Panel 1 alert first with balance after Panel 1 stake deduction.
        # Send Panel 2 alert second with balance after both deductions (or Panel 2 deduction if only Panel 2 placed).
        if self.dry_run:
            base_bal = self.dry_run_balance
        else:
            base_bal = (
                self.real_balance
                if self.real_balance is not None
                else (self.current_balance or 1000.0)
            )
        bal_after_p1 = base_bal
        bal_after_p2 = base_bal

        if p1_placed:
            bal_after_p1 = max(0.0, round(base_bal - primary_stake, 2))
            # DISPLAY-ONLY implied balance for Telegram (post-stake preview).
            # Do NOT commit debit to dry_run_balance / live ledger here.
            # Dry: settlement applies net PnL (+stake win / -stake loss) once.
            # Live: scraped bank balance is authoritative after each round.
            if not self.dry_run:
                # Optimistic UI only — next scrape overwrites
                self.current_balance = bal_after_p1
            logger.info(
                f"💰 [Implied Ledger] Panel #1 stake reserved (display): "
                f"{base_bal:.2f} KES ➡️ {bal_after_p1:.2f} KES (-{primary_stake:.2f} KES) "
                f"[dry={self.dry_run}; commit deferred to settlement]"
            )
            
            # Send Telegram Alert for Panel #1 (strictly distinguish virtual dry-run from real money)
            bal_str = f"{bal_after_p1:.2f} KES"
            _p1_hdr = "🧪 *[DRY RUN / VIRTUAL] Simulated Bet Placed* on Panel #1" if self.dry_run else "🚀 *Real Bet Placed* on Panel #1"
            _bal_lbl = "Virtual Balance" if self.dry_run else "Current Balance"
            alert_msg = (
                f"{_p1_hdr}\n"
                f"• Stake: *{primary_stake:.2f} KES*\n"
                f"• Martingale Step: *{self.engine.martingale_step + 1}*\n"
                f"• {_bal_lbl}: *{bal_str}*"
            )
            asyncio.create_task(self.send_telegram_alert(alert_msg))
            # Feed live stake into chat-rain qualification window (no-op if module absent)
            try:
                if not self.dry_run:
                    cr = getattr(self, "chat_rain", None)
                    if cr is not None and hasattr(cr, "record_wager"):
                        cr.record_wager(float(primary_stake))
            except Exception:
                pass

        if p2_placed:
            prev_for_p2 = bal_after_p1 if p1_placed else base_bal
            bal_after_p2 = max(0.0, round(prev_for_p2 - secondary_stake, 2))
            # DISPLAY-ONLY — settlement commits dry/live ledger
            if not self.dry_run:
                self.current_balance = bal_after_p2
            logger.info(f"💰 [Implied Ledger] Panel #2 stake deducted: {prev_for_p2:.2f} KES ➡️ {bal_after_p2:.2f} KES (-{secondary_stake:.2f} KES)")

            # Send Telegram Alert for Panel #2 (strictly distinguish virtual dry-run from real money)
            bal_str = f"{bal_after_p2:.2f} KES"
            _p2_mode = "🧪 [DRY RUN / VIRTUAL] " if self.dry_run else ""
            _p2_bal_lbl = "Virtual Balance" if self.dry_run else "Current Balance"
            if self.sec_state == "BET_1_PENDING":
                sec_alert_msg = (
                    f"{_p2_mode}🔥 *EXPLOITATION SHIFT TRIGGERED* 🔥\n"
                    f"• Action: *Secondary Panel Bet 1 {'SIMULATED' if self.dry_run else 'PLACED'}!*\n"
                    f"• Target Multiplier: *{target_to_configure:.2f}x* (Dynamic Class)\n"
                    f"• Stake: *{secondary_stake:.2f} KES*\n"
                    f"• Planned Compounding Depth: *{self.sec_target_rounds}* rounds (at 2.00x)\n"
                    f"• {_p2_bal_lbl}: *{bal_str}*"
                )
            else:
                sec_alert_msg = (
                    f"{_p2_mode}📈 *SECONDARY PANEL COMPOUND BET {'SIMULATED' if self.dry_run else 'PLACED'}* 📈\n"
                    f"• Step: *{self.sec_compound_step + 1} / {self.sec_target_rounds}*\n"
                    f"• Target Multiplier: *2.00x* (Flat)\n"
                    f"• Stake: *{secondary_stake:.2f} KES*\n"
                    f"• {_p2_bal_lbl}: *{bal_str}*"
                )
            asyncio.create_task(self.send_telegram_alert(sec_alert_msg))
            try:
                if not self.dry_run:
                    cr = getattr(self, "chat_rain", None)
                    if cr is not None and hasattr(cr, "record_wager"):
                        cr.record_wager(float(secondary_stake))
            except Exception:
                pass

        if p1_placed or p2_placed:
            self._round_in_progress = True

        # Invariant check: (balance - opening) should equal session profit
        if self.dry_run:
            _ob = float(self.dry_run_opening_balance if self.dry_run_opening_balance is not None else self.dry_run_balance or 0.0)
            _bal = float(self.dry_run_balance or 0.0)
            _drift = round((_bal - _ob) - float(getattr(self.engine, "profit", 0.0) or 0.0), 2)
        else:
            _ob = float(self.opening_balance if self.opening_balance is not None else (self.current_balance or 0.0))
            _bal = float(self.current_balance or 0.0)
            _drift = round((_bal - _ob) - float(getattr(self.engine, "profit", 0.0) or 0.0), 2) if self.current_balance else 0.0
        if abs(_drift) > 0.50:
            # Auto-heal once per large residual (status restore / external flow); avoid spam
            _heal_n = int(getattr(self, "_ledger_drift_heals", 0) or 0)
            if _heal_n < 2 and abs(_drift) > 5.0:
                try:
                    self._rebaseline_ledger_invariant(reason=f"auto_heal_round_{round_no}")
                    self._ledger_drift_heals = _heal_n + 1
                    logger.warning(
                        f"🧮 [Ledger Invariant] drift={_drift:+.2f} KES at round #{round_no} — "
                        f"rebaselined opening (heal #{self._ledger_drift_heals})"
                    )
                except Exception:
                    logger.warning(f"🧮 [Ledger Invariant] drift={_drift:+.2f} KES at round #{round_no} — investigate.")
            else:
                logger.warning(f"🧮 [Ledger Invariant] drift={_drift:+.2f} KES at round #{round_no} — investigate.")

        # Re-synchronize sequence contract lifecycle
        self._sync_sequence_contract()

        # P0 F10: Update strictly read-only / shadow-gated research engines (zero execution authority)
        _rec_meta = getattr(self, "_last_round_metadata", None)
        _rec_meta = _rec_meta if isinstance(_rec_meta, dict) else {}
        _player_ctx = {
            "player_count": player_count,
            "player_count_peak": _rec_meta.get("player_count_peak", player_count),
            "player_count_at_crash": _rec_meta.get("player_count_at_crash"),
            "player_count_final": _rec_meta.get("player_count_final"),
            "total_bets_placed": _rec_meta.get("total_bets_placed"),
            "total_stake": _rec_meta.get("total_stake"),
            "total_win": total_win,
            "total_win_peak_kes": _rec_meta.get("total_win_peak_kes", total_win),
        }
        try:
            _ts_num = float(_player_ctx["total_stake"]) if _player_ctx.get("total_stake") is not None else 0.0
            _tw_num = float(_player_ctx["total_win_peak_kes"]) if _player_ctx.get("total_win_peak_kes") is not None else 0.0
            if _ts_num > 0 and _tw_num >= 0:
                _player_ctx["cashout_ratio"] = _tw_num / _ts_num
        except (TypeError, ValueError):
            pass

        for _eng_name, _fn in (
            ("boxcar_engine", lambda: self.boxcar_engine.update(round_no, crash_val)),
            ("heavy_tail_engine", lambda: self.heavy_tail_engine.update(round_no, crash_val)),
            ("pbdrm_shadow", lambda: self.pbdrm_shadow.update(round_no, crash_val, player_context=_player_ctx)),
        ):
            try:
                _fn()
            except Exception as _sh_err:
                self._emit_diag(
                    DiagnosticSeverity.LEVEL_2_DEGRADED,
                    _eng_name,
                    "SHADOW_UPDATE_FAILED",
                    str(_sh_err),
                    round_no=round_no,
                )

        # Feed read-only shadow research + health snapshot to Adaptive Governor (zero execution change)
        try:
            if getattr(self, "governor", None) is not None and hasattr(self.governor, "attach_research_snapshot"):
                self.governor.attach_research_snapshot({
                    "round_no": round_no,
                    "boxcar": self.boxcar_engine.get_status(),
                    "heavy_tail": self.heavy_tail_engine.get_status(),
                    "pbdrm": self.pbdrm_shadow.get_status(),
                })
        except Exception as _gov_feed_err:
            self._emit_diag(
                DiagnosticSeverity.LEVEL_2_DEGRADED,
                "adaptive_governor",
                "RESEARCH_FEED_ERROR",
                str(_gov_feed_err),
                round_no=round_no,
            )

        # P0 F03: Advance durable watermark & mark event PROCESSED ONLY after round pipeline succeeds!
        self._last_processed_round_no = round_no
        self._last_processed_round_event_id = event_key or None
        if event_key:
            processed_event_ids[event_key] = True
            if len(processed_event_ids) > 10000:
                processed_event_ids.pop(next(iter(processed_event_ids)))
            if getattr(self, "_in_flight_round_event_ids", None) is not None:
                self._in_flight_round_event_ids.discard(event_key)
        _rp_eid_done = getattr(self, "_current_rp_event_id", None)
        if _rp_eid_done:
            self.round_processor.commit(_rp_eid_done)
            self._current_rp_event_id = None

        # Emit final post-gate, post-execution authoritative decision snapshot
        # (syncing betting_status.json and signal_state.json under one decision_id).
        try:
            self.save_status()
        except Exception as _ss_err:
            logger.debug(f"Post-round authoritative status publish note: {_ss_err}")

        # Update Live Telemetry for UI Monitor asynchronously
        asyncio.create_task(self.monitor_ui_state())

    # =========================================================================
    #  TELEGRAM BOT REMOTE CONTROL & ALERT SERVICES
    # =========================================================================


    def get_f35_broadcast_config(self) -> dict:
        """Load F-35 cockpit Telegram channel broadcast settings."""
        cfg = self.config.get("f35_cockpit_broadcast")
        if not isinstance(cfg, dict):
            cfg = {}
        return cfg

    def _f35_channel_targets(self) -> list:
        """
        Resolve broadcast destinations.
        Supports top-level channel_id/bot_token and channels[] list.
        Env fallbacks: F35_BROADCAST_BOT_TOKEN, F35_BROADCAST_CHANNEL_ID
        """
        cfg = self.get_f35_broadcast_config()
        if not bool(cfg.get("enabled", False)):
            return []

        targets = []
        channels = cfg.get("channels")
        if isinstance(channels, list) and channels:
            for ch in channels:
                if not isinstance(ch, dict):
                    continue
                token = (
                    _sanitize_telegram_token(ch.get("bot_token"))
                    or _sanitize_telegram_token(os.environ.get("F35_BROADCAST_BOT_TOKEN"))
                    or _sanitize_telegram_token(cfg.get("bot_token"))
                    or _sanitize_telegram_token(os.environ.get("TELEGRAM_BOT_TOKEN"))
                )
                cid = _sanitize_telegram_chat_id(ch.get("channel_id"))
                if not token or not cid:
                    continue
                targets.append({
                    "name": str(ch.get("name") or cid),
                    "bot_token": token,
                    "channel_id": cid,
                    "delay_seconds": float(ch.get("delay_seconds", 0) or 0),
                    "events": [str(e).upper() for e in (ch.get("events") or ["BET", "WIN", "LOSS"])],
                    "min_stake_to_broadcast": float(ch.get("min_stake_to_broadcast", 0) or 0),
                    "include_dashboard_url": bool(ch.get("include_dashboard_url", cfg.get("include_dashboard_url", True))),
                })
        # Legacy single-channel top-level
        token = (
            _sanitize_telegram_token(os.environ.get("F35_BROADCAST_BOT_TOKEN"))
            or _sanitize_telegram_token(cfg.get("bot_token"))
            or _sanitize_telegram_token(os.environ.get("TELEGRAM_BOT_TOKEN"))
        )
        cid = (
            _sanitize_telegram_chat_id(os.environ.get("F35_BROADCAST_CHANNEL_ID"))
            or _sanitize_telegram_chat_id(cfg.get("channel_id"))
        )
        if token and cid:
            # Avoid duplicate if already in channels list
            if not any(x["channel_id"] == cid for x in targets):
                events = []
                if cfg.get("broadcast_live_bets", True):
                    events.append("BET")
                if cfg.get("broadcast_wins", True):
                    events.append("WIN")
                if cfg.get("broadcast_losses", True):
                    events.append("LOSS")
                if not events:
                    events = ["BET", "WIN", "LOSS"]
                targets.append({
                    "name": "primary",
                    "bot_token": token,
                    "channel_id": cid,
                    "delay_seconds": 0.0,
                    "events": events,
                    "min_stake_to_broadcast": 0.0,
                    "include_dashboard_url": bool(cfg.get("include_dashboard_url", True)),
                })
        return targets

    def format_f35_broadcast_message(self, payload: dict) -> str:
        """Format a tactical cockpit Telegram message for channel broadcast."""
        action = str(payload.get("action") or "WAIT").upper()
        panel = int(payload.get("panel") or 1)
        stake = float(payload.get("stake") or 0)
        target = float(payload.get("target") or 2.0)
        step = int(payload.get("step") or 0)
        profit = float(payload.get("profit") or 0)
        rnd = int(payload.get("round_number") or 0)
        ts = str(payload.get("timestamp") or datetime.now().isoformat(timespec="seconds"))

        if action == "BET":
            emoji, title = "🎯", "LIVE SIGNAL — BET"
        elif action == "WIN":
            emoji, title = "✅", "WIN LOCKED"
        elif action == "LOSS":
            emoji, title = "❌", "LOSS"
        elif action == "STOP":
            emoji, title = "🛑", "STOP"
        else:
            emoji, title = "📡", action

        mode = "🧪 DRY RUN" if getattr(self, "dry_run", True) else "⚡ LIVE"
        lines = [
            f"{emoji} *F-35 COCKPIT · {title}*",
            f"• Panel: *#{panel}*",
            f"• Action: *{action}*",
            f"• Stake: *{stake:.2f} KES*",
            f"• Target: *{target:.2f}x*",
            f"• Step: *{step}*",
        ]
        if rnd:
            lines.append(f"• Round: *#{rnd}*")
        if action in ("WIN", "LOSS") and abs(profit) > 1e-9:
            lines.append(f"• P/L: *{profit:+.2f} KES*")
        lines.append(f"• Mode: {mode}")
        lines.append(f"• Time: `{ts.replace('T', ' ')[:19]}`")

        cfg = self.get_f35_broadcast_config()
        dash = str(cfg.get("dashboard_web_url") or "").strip()
        if dash and cfg.get("include_dashboard_url", True):
            lines.append(f"• Cockpit: {dash}")
        link = str(cfg.get("channel_link") or "").strip()
        if link:
            lines.append(f"• Channel: {link}")
        return "\n".join(lines)

    def _dispatch_f35_broadcast(self, payload: dict) -> None:
        """
        Canonical integrated F-35 broadcast publisher (registered via publish_signal hook).
        Verifies Telegram API 'ok' response, handles HTTP 429 & transient errors with bounded retries,
        prevents duplicate delivery per channel/round/action, and records per-channel delivery telemetry.
        """
        try:
            action = str(payload.get("action") or "").upper()
            if action not in ("BET", "WIN", "LOSS", "STOP"):
                return
            stake = float(payload.get("stake") or 0)
            # Anti-spam: ignore zero-stake noise and pure STANDBY echoes
            if action in ("LOSS", "WIN", "BET") and stake < 0.01 and action != "STOP":
                return
            if action == "STANDBY":
                return
            round_no = payload.get("round_number")
            panel = payload.get("panel")
            _key = f"{panel}:{action}:{int(stake)}:{round_no}"
            _now = time.time()
            _last = getattr(self, "_f35_last_broadcast", {})
            if not isinstance(_last, dict):
                _last = {}
            if _now - float(_last.get(_key, 0)) < 2.5:
                return
            _last[_key] = _now
            if len(_last) > 50:
                _last = {k: v for k, v in _last.items() if _now - v < 60}
            self._f35_last_broadcast = _last

            targets = self._f35_channel_targets()
            if not targets:
                return
            msg = self.format_f35_broadcast_message(payload)

            if not hasattr(self, "_f35_broadcast_stats") or not isinstance(self._f35_broadcast_stats, dict):
                self._f35_broadcast_stats = {
                    "owner": "betting_manager_hook_canonical",
                    "attempted": 0,
                    "delivered": 0,
                    "failed": 0,
                    "rate_limited_429": 0,
                    "retried": 0,
                    "deduped": 0,
                    "last_delivery_ts": None,
                    "last_error": None,
                    "per_channel": {},
                }
            if not hasattr(self, "_f35_sent_delivery_keys") or not isinstance(self._f35_sent_delivery_keys, dict):
                self._f35_sent_delivery_keys = {}

            async def _send_to_target(tgt: dict):
                if action not in tgt["events"]:
                    return
                if stake < float(tgt.get("min_stake_to_broadcast") or 0):
                    return
                ch_id = str(tgt["channel_id"])
                ch_name = str(tgt.get("name") or ch_id)
                tok = str(tgt["bot_token"])
                stats = self._f35_broadcast_stats
                per_ch = stats["per_channel"].setdefault(ch_id, {
                    "name": ch_name, "attempted": 0, "delivered": 0, "failed": 0,
                    "rate_limited_429": 0, "last_delivery_ts": None, "last_error": None,
                })
                delivery_key = f"{ch_id}|{round_no}|{action}|{int(stake)}"
                prev_sent = self._f35_sent_delivery_keys.get(delivery_key)
                if prev_sent is not None and (time.time() - prev_sent) < 300.0:
                    stats["deduped"] += 1
                    return

                delay = float(tgt.get("delay_seconds") or 0)
                if delay > 0:
                    await asyncio.sleep(delay)

                max_attempts = 3
                for attempt in range(1, max_attempts + 1):
                    stats["attempted"] += 1
                    per_ch["attempted"] += 1
                    try:
                        resp = await async_telegram_request(
                            tok,
                            "sendMessage",
                            {
                                "chat_id": ch_id,
                                "text": msg,
                                "parse_mode": "Markdown",
                                "disable_web_page_preview": True,
                            },
                        )
                    except Exception as e:
                        resp = {
                            "ok": False,
                            "error_code": 0,
                            "description": _redact_telegram_secret(f"{type(e).__name__}: {e}", tok),
                            "transport_error": True,
                        }

                    if isinstance(resp, dict) and resp.get("ok") is True:
                        now_ok = time.time()
                        stats["delivered"] += 1
                        stats["last_delivery_ts"] = now_ok
                        per_ch["delivered"] += 1
                        per_ch["last_delivery_ts"] = now_ok
                        per_ch["last_error"] = None
                        self._f35_sent_delivery_keys[delivery_key] = now_ok
                        if len(self._f35_sent_delivery_keys) > 500:
                            cutoff = now_ok - 600.0
                            self._f35_sent_delivery_keys = {
                                k: v for k, v in self._f35_sent_delivery_keys.items() if v >= cutoff
                            }
                        logger.info(
                            f"📡 [F35 Broadcast] DELIVERED {action} → {ch_name} ({ch_id}) "
                            f"stake={stake:.2f} delay={delay:.0f}s attempt={attempt}"
                        )
                        return

                    err_code = int((resp or {}).get("error_code") or 0) if isinstance(resp, dict) else 0
                    raw_desc = (resp or {}).get("description", "empty_or_invalid_response") if isinstance(resp, dict) else "empty_or_invalid_response"
                    desc = _redact_telegram_secret(str(raw_desc), tok)
                    is_transport = bool(isinstance(resp, dict) and resp.get("transport_error"))

                    if err_code == 429:
                        stats["rate_limited_429"] += 1
                        per_ch["rate_limited_429"] += 1
                        if attempt < max_attempts:
                            retry_after = float(((resp or {}).get("parameters") or {}).get("retry_after", 2.0) or 2.0)
                            retry_after = min(30.0, max(1.0, retry_after))
                            stats["retried"] += 1
                            await asyncio.sleep(retry_after)
                            continue
                    elif (is_transport or err_code >= 500) and attempt < max_attempts:
                        stats["retried"] += 1
                        await asyncio.sleep(min(8.0, 1.0 * (2 ** (attempt - 1))))
                        continue

                    stats["failed"] += 1
                    stats["last_error"] = f"{ch_name} code={err_code}: {desc[:160]}"
                    per_ch["failed"] += 1
                    per_ch["last_error"] = f"code={err_code}: {desc[:160]}"
                    logger.warning(
                        f"📡 [F35 Broadcast] FAILED {action} → {ch_name} ({ch_id}) "
                        f"code={err_code} attempt={attempt}/{max_attempts}: {desc}"
                    )
                    return

            async def _send_all():
                await asyncio.gather(*(_send_to_target(t) for t in targets), return_exceptions=True)

            try:
                loop = asyncio.get_running_loop()
                loop.create_task(_send_all())
            except RuntimeError:
                import threading
                def _run():
                    try:
                        asyncio.run(_send_all())
                    except Exception as e:
                        logger.debug(f"F35 broadcast thread: {e}")
                threading.Thread(target=_run, daemon=True).start()
        except Exception as e:
            logger.debug(f"F35 dispatch note: {e}")

    def register_f35_realtime_broadcast(self) -> None:
        """Wire publish_signal → Telegram channel(s) for realtime cockpit stream."""
        try:
            register_f35_broadcast_hook(self._dispatch_f35_broadcast)
            n = len(self._f35_channel_targets())
            logger.info(f"📡 [F35 Broadcast] Realtime channel hook armed ({n} target(s))")
        except Exception as e:
            logger.warning(f"📡 [F35 Broadcast] register failed: {e}")

    def get_secondary_telegram_config(self) -> dict:
        """
        Retrieves configuration dictionary for the secondary (guest/limited) Telegram bot.
        Checks top-level 'secondary_telegram' then nested 'telegram.secondary'.
        """
        sec_cfg = self.config.get("secondary_telegram")
        if not isinstance(sec_cfg, dict):
            tg_cfg = self.config.get("telegram")
            if isinstance(tg_cfg, dict) and isinstance(tg_cfg.get("secondary"), dict):
                sec_cfg = tg_cfg.get("secondary")
            else:
                sec_cfg = {}
        return sec_cfg

    def get_primary_telegram_credentials(self) -> tuple:
        """
        Returns (token, chat_id, enabled) for the primary telegram bot.
        Sanitizes dummy/placeholder values and falls back only within primary settings
        (alert_chat_id, admin_user_ids, or env overrides) — never cross-borrows the
        secondary bot token or chat ID. Logs non-secret diagnostics when env vars
        override config_enhanced.yaml or when credentials fail validation.
        """
        tg_cfg = self.config.get("telegram")
        if not isinstance(tg_cfg, dict):
            tg_cfg = {}

        env_tok_raw = os.environ.get("TELEGRAM_BOT_TOKEN")
        cfg_tok_raw = tg_cfg.get("bot_token")
        env_tok = _sanitize_telegram_token(env_tok_raw)
        cfg_tok = _sanitize_telegram_token(cfg_tok_raw)
        token_source = "none"
        if env_tok:
            token = env_tok
            token_source = "env:TELEGRAM_BOT_TOKEN"
        elif cfg_tok:
            token = cfg_tok
            token_source = "yaml:telegram.bot_token"
        else:
            token = ""

        env_cid_raw = os.environ.get("TELEGRAM_CHAT_ID")
        cfg_cid_raw = tg_cfg.get("chat_id")
        env_cid = _sanitize_telegram_chat_id(env_cid_raw)
        cfg_cid = _sanitize_telegram_chat_id(cfg_cid_raw)
        chat_source = "none"
        if env_cid:
            chat_id = env_cid
            chat_source = "env:TELEGRAM_CHAT_ID"
        elif cfg_cid:
            chat_id = cfg_cid
            chat_source = "yaml:telegram.chat_id"
        else:
            chat_id = ""

        if not chat_id:
            alert_cid = _sanitize_telegram_chat_id(tg_cfg.get("alert_chat_id"))
            admin_ids = _normalize_telegram_id_list(tg_cfg.get("admin_user_ids"))
            if alert_cid:
                chat_id = alert_cid
                chat_source = "yaml:telegram.alert_chat_id"
            elif admin_ids:
                chat_id = admin_ids[0]
                chat_source = "yaml:telegram.admin_user_ids[0]"

        cfg_enabled = bool(tg_cfg.get("enabled", True))
        enabled = cfg_enabled
        env_enabled_raw = os.environ.get("TELEGRAM_ENABLED")
        env_overrides_enabled = False
        if env_enabled_raw is not None and str(env_enabled_raw).strip() != "":
            enabled = str(env_enabled_raw).strip().lower() in ("true", "1", "yes")
            env_overrides_enabled = (enabled != cfg_enabled)

        env_tok_reject = _telegram_token_rejection_reason(env_tok_raw)
        cfg_tok_reject = _telegram_token_rejection_reason(cfg_tok_raw)
        diag_sig = (
            token_source,
            chat_source,
            bool(token),
            bool(chat_id),
            enabled,
            env_overrides_enabled,
            bool(env_tok and cfg_tok and env_tok != cfg_tok),
            bool(env_cid and cfg_cid and env_cid != cfg_cid),
            env_tok_reject,
            cfg_tok_reject,
        )
        if diag_sig != _TG_DIAG_CACHE.get("sig"):
            _TG_DIAG_CACHE["sig"] = diag_sig
            if env_overrides_enabled:
                logger.warning(
                    f"⚠️ [Telegram Config] TELEGRAM_ENABLED env/.env override active (env={enabled}, config_enhanced.yaml={cfg_enabled})."
                )
            if env_tok and cfg_tok and env_tok != cfg_tok:
                logger.warning(
                    "⚠️ [Telegram Config] TELEGRAM_BOT_TOKEN in env/.env is overriding telegram.bot_token in config_enhanced.yaml."
                )
            if env_cid and cfg_cid and env_cid != cfg_cid:
                logger.warning(
                    "⚠️ [Telegram Config] TELEGRAM_CHAT_ID in env/.env is overriding telegram.chat_id in config_enhanced.yaml."
                )
            if env_tok_reject:
                logger.warning(f"⚠️ [Telegram Config] env TELEGRAM_BOT_TOKEN rejected ({env_tok_reject}).")
            if cfg_tok_reject:
                logger.warning(f"⚠️ [Telegram Config] config_enhanced.yaml telegram.bot_token rejected ({cfg_tok_reject}).")
            if enabled and (not token or not chat_id):
                logger.warning(
                    f"⚠️ [Telegram Config] Primary Telegram enabled but incomplete: token_set={bool(token)} ({token_source}), "
                    f"chat_id_set={bool(chat_id)} ({chat_source}), truststore={_TRUSTSTORE_ACTIVE}."
                )
            elif enabled:
                logger.info(
                    f"📡 [Telegram Config] Primary resolved: token_src={token_source}, chat_src={chat_source}, "
                    f"truststore={_TRUSTSTORE_ACTIVE}."
                )

        return token, chat_id, enabled

    def get_telegram_credentials(self) -> tuple:
        """Alias for get_primary_telegram_credentials."""
        return self.get_primary_telegram_credentials()

    def _resolve_outbound_priority(self, alert_type: str, is_automatic: bool, explicit_priority: Any = None) -> Any:
        if OutboundPriority is None:
            return None
        if explicit_priority is not None:
            if isinstance(explicit_priority, OutboundPriority):
                return explicit_priority
            if isinstance(explicit_priority, int):
                try:
                    return OutboundPriority(explicit_priority)
                except ValueError:
                    pass
            if isinstance(explicit_priority, str):
                name = explicit_priority.strip().upper()
                if name in OutboundPriority.__members__:
                    return OutboundPriority[name]
        at = str(alert_type or "general").lower()
        if at in ("safety", "safety_halt", "turbo", "turbo_action", "turbo_abort", "critical", "stop_loss"):
            return OutboundPriority.EXPRESS
        if not is_automatic:
            return OutboundPriority.HIGH
        if at in ("hourly_status", "daily_summary", "heartbeat", "info", "digest_low"):
            return OutboundPriority.LOW
        return OutboundPriority.NORMAL

    def _resolve_primary_admin_ids(self, chat_id: str = "") -> List[str]:
        """Resolve validated primary administrator IDs (fail-closed: malformed/empty => [])."""
        curr_tg = self.config.get("telegram") if isinstance(getattr(self, "config", None), dict) else {}
        if not isinstance(curr_tg, dict):
            return []
        raw_admins = curr_tg.get("admin_user_ids")
        if raw_admins is not None and not isinstance(raw_admins, (list, tuple, set, str, int)):
            return []
        # Reject booleans which are subclasses of int in Python
        if isinstance(raw_admins, bool):
            return []
        admin_ids = []
        for aid in _normalize_telegram_id_list(raw_admins):
            s = str(aid).strip()
            if s.isdigit() and int(s) > 0 and s not in admin_ids:
                admin_ids.append(s)
        cid_s = str(chat_id or "").strip()
        if cid_s and cid_s.lstrip("-").isdigit() and cid_s not in ("0", "-0") and cid_s not in admin_ids:
            admin_ids.append(cid_s)
        return admin_ids

    def _tg_health_bucket(self) -> dict:
        bucket = getattr(self, "_tg_health", None)
        if not isinstance(bucket, dict):
            bucket = {
                "primary_polling": False,
                "primary_last_api_ok_ts": None,
                "primary_last_delivery_ts": None,
                "primary_last_error": None,
                "primary_last_update_id": None,
                "primary_restarts": 0,
                "secondary_polling": False,
                "secondary_last_api_ok_ts": None,
                "secondary_last_delivery_ts": None,
                "secondary_last_error": None,
                "secondary_last_update_id": None,
                "secondary_restarts": 0,
                "failed_delivery_count": 0,
                "recovery_state": "IDLE",
            }
            self._tg_health = bucket
        return bucket

    def get_telegram_health_status(self) -> dict:
        """
        Comprehensive Telegram runtime health distinguishing disabled, misconfigured,
        degraded, and operational states (process liveness alone never implies healthy).
        """
        prim_tok, prim_chat, prim_en = self.get_primary_telegram_credentials()
        sec_tok, sec_chat, sec_en = self.get_secondary_telegram_credentials()
        admin_ids = self._resolve_primary_admin_ids(prim_chat)
        hb = self._tg_health_bucket()
        pl = getattr(self, "_tg_pipeline", None)
        ob = getattr(self, "_tg_outbound", None)
        pl_status = pl.get_status() if pl is not None else {"running": False}
        ob_status = ob.get_status() if ob is not None else {"running": False}
        b_stats = getattr(self, "_f35_broadcast_stats", None) or {
            "owner": "betting_manager_hook_canonical",
            "attempted": 0, "delivered": 0, "failed": 0, "rate_limited_429": 0,
            "retried": 0, "deduped": 0, "last_delivery_ts": None, "last_error": None,
        }

        def _bot_state(enabled: bool, token: str, polling: bool, last_err: Any, last_ok: Any) -> str:
            if not enabled:
                return "DISABLED"
            if not token:
                return "MISCONFIGURED"
            if last_err and (not last_ok or (time.time() - float(last_ok)) > 120.0):
                return "DEGRADED"
            if polling and last_ok:
                return "OPERATIONAL"
            if polling:
                return "STARTING"
            return "STOPPED"

        prim_state = _bot_state(prim_en, prim_tok, bool(hb.get("primary_polling")), hb.get("primary_last_error"), hb.get("primary_last_api_ok_ts"))
        if prim_en and prim_tok and not admin_ids:
            prim_state = "MISCONFIGURED_NO_ADMIN"
        sec_state = _bot_state(sec_en, sec_tok, bool(hb.get("secondary_polling")), hb.get("secondary_last_error"), hb.get("secondary_last_api_ok_ts"))

        states = [s for s in (prim_state, sec_state) if s != "DISABLED"]
        if not states:
            overall = "DISABLED"
        elif any(s.startswith("MISCONFIGURED") for s in states):
            overall = "MISCONFIGURED"
        elif any(s in ("DEGRADED", "STOPPED") for s in states):
            overall = "DEGRADED"
        elif all(s == "OPERATIONAL" for s in states):
            overall = "OPERATIONAL"
        else:
            overall = "STARTING"

        p_task = getattr(self, "telegram_bot_task", None)
        s_task = getattr(self, "secondary_telegram_bot_task", None)
        return {
            "overall_status": overall,
            "primary": {
                "state": prim_state,
                "enabled": bool(prim_en),
                "configured": bool(prim_tok),
                "admin_count": len(admin_ids),
                "polling": bool(hb.get("primary_polling")),
                "task_alive": bool(p_task and not p_task.done()),
                "last_api_ok_ts": hb.get("primary_last_api_ok_ts"),
                "last_delivery_ts": hb.get("primary_last_delivery_ts"),
                "last_update_id": hb.get("primary_last_update_id"),
                "last_error": hb.get("primary_last_error"),
                "restarts": int(hb.get("primary_restarts", 0)),
            },
            "secondary": {
                "state": sec_state,
                "enabled": bool(sec_en),
                "configured": bool(sec_tok),
                "polling": bool(hb.get("secondary_polling")),
                "task_alive": bool(s_task and not s_task.done()),
                "last_api_ok_ts": hb.get("secondary_last_api_ok_ts"),
                "last_delivery_ts": hb.get("secondary_last_delivery_ts"),
                "last_update_id": hb.get("secondary_last_update_id"),
                "last_error": hb.get("secondary_last_error"),
                "restarts": int(hb.get("secondary_restarts", 0)),
            },
            "failed_delivery_count": int(hb.get("failed_delivery_count", 0)),
            "recovery_state": hb.get("recovery_state", "IDLE"),
            "pipeline": pl_status,
            "outbound": ob_status,
            "broadcaster": b_stats,
        }

    def _ensure_telegram_pipeline(self):
        """Lazily initializes and starts the priority command pipeline, durable journal & outbound dispatcher."""
        if TelegramCommandPipeline is None or TelegramOutboundDispatcher is None:
            return None, None
        outbound = getattr(self, "_tg_outbound", None)
        if outbound is None:
            outbound = TelegramOutboundDispatcher(
                send_fn=async_telegram_request,
                max_queue_size=300,
                dedup_window_seconds=15.0,
                normal_chat_spacing=0.35,
            )
            self._tg_outbound = outbound
        outbound.ensure_started()

        pipeline = getattr(self, "_tg_pipeline", None)
        if pipeline is None:
            async def _dispatch_cmd(ic: Any):
                await self.process_telegram_command(
                    cmd_text=ic.cmd_text,
                    chat_id=ic.chat_id,
                    token=ic.token,
                    is_secondary=ic.is_secondary,
                )

            async def _notify_cmd(tok: str, cid: str, text: str, prio: Any):
                await self.send_telegram_alert(
                    text,
                    target_chat_id=cid,
                    is_automatic=False,
                    custom_token=tok,
                    priority=prio,
                )

            _cfg_p = str(getattr(self, "config_file_path", "") or "")
            _ddir = os.path.dirname(os.path.abspath(_cfg_p)) if _cfg_p else os.getcwd()
            _journal_path = os.path.join(_ddir, "p0_state", "telegram_command_journal.json")

            pipeline = TelegramCommandPipeline(
                execute_fn=_dispatch_cmd,
                notify_fn=_notify_cmd,
                readonly_workers=2,
                journal_path=_journal_path,
            )
            self._tg_pipeline = pipeline
        pipeline.ensure_started()
        return pipeline, outbound

    def register_turbo_command_handler(self, handler):
        """Register an async callback(command, args, chat_id, token) for dedicated Turbo Boost commands."""
        self._turbo_command_handler = handler

    def get_telegram_pipeline_status(self) -> dict:
        """Return live telemetry for command lanes, reconciliation stats, and outbound queues."""
        pl = getattr(self, "_tg_pipeline", None)
        ob = getattr(self, "_tg_outbound", None)
        return {
            "commands": pl.get_status() if pl is not None else {"running": False},
            "outbound": ob.get_status() if ob is not None else {"running": False},
        }

    def ensure_telegram_bots_running(self):
        """Ensures primary/secondary Telegram bots, priority pipeline, outbound dispatcher, and scheduled loops are active."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        if not loop or not loop.is_running():
            return

        # Keep dedicated priority command & outbound pipelines alive whenever the loop runs
        try:
            self._ensure_telegram_pipeline()
        except Exception as pl_err:
            logger.warning(f"⚠️ Could not ensure Telegram priority pipeline: {pl_err}")

        hb = getattr(self, "_tg_health", None)
        token, chat_id, enabled = self.get_primary_telegram_credentials()
        if enabled and token:
            p_prev = getattr(self, "telegram_bot_task", None)
            if not p_prev or p_prev.done():
                if p_prev is not None and p_prev.done() and not p_prev.cancelled() and isinstance(hb, dict):
                    hb["primary_restarts"] = int(hb.get("primary_restarts", 0)) + 1
                    hb["recovery_state"] = "PRIMARY_RESTARTED"
                self.telegram_bot_task = asyncio.create_task(self.run_telegram_bot())
                logger.info("🚀 Primary Telegram Bot remote task spawned/verified.")

        sec_token, sec_chat, sec_enabled = self.get_secondary_telegram_credentials()
        if sec_enabled and sec_token and sec_token != token:
            s_prev = getattr(self, "secondary_telegram_bot_task", None)
            if not s_prev or s_prev.done():
                if s_prev is not None and s_prev.done() and not s_prev.cancelled() and isinstance(hb, dict):
                    hb["secondary_restarts"] = int(hb.get("secondary_restarts", 0)) + 1
                    hb["recovery_state"] = "SECONDARY_RESTARTED"
                self.secondary_telegram_bot_task = asyncio.create_task(self.run_secondary_telegram_bot())
                logger.info("🚀 Dedicated Secondary Telegram Bot task spawned/verified.")

        # Ensure scheduled reporting & tuning loops run even if BettingManager was constructed
        # before the asyncio event loop started or if a task exited unexpectedly.
        if not getattr(self, "telegram_hourly_task", None) or self.telegram_hourly_task.done():
            self.telegram_hourly_task = asyncio.create_task(self.telegram_hourly_loop())
        if not getattr(self, "daily_summary_task", None) or self.daily_summary_task.done():
            self.daily_summary_task = asyncio.create_task(self.send_daily_summary())
        if not getattr(self, "auto_backtest_task", None) or self.auto_backtest_task.done():
            self.auto_backtest_task = asyncio.create_task(self.auto_backtest_loop())

    def get_secondary_telegram_credentials(self) -> tuple:
        """
        Returns (token, chat_id, enabled) for the secondary telegram bot.
        Checks environment variables first, then configuration.
        """
        sec_cfg = self.get_secondary_telegram_config()
        token = (
            _sanitize_telegram_token(os.environ.get("SECONDARY_TELEGRAM_BOT_TOKEN"))
            or _sanitize_telegram_token(os.environ.get("TELEGRAM_BOT_TOKEN_2"))
            or _sanitize_telegram_token(sec_cfg.get("bot_token"))
        )

        chat_id = (
            _sanitize_telegram_chat_id(os.environ.get("SECONDARY_TELEGRAM_CHAT_ID"))
            or _sanitize_telegram_chat_id(os.environ.get("TELEGRAM_CHAT_ID_2"))
            or _sanitize_telegram_chat_id(sec_cfg.get("chat_id"))
        )

        enabled = bool(sec_cfg.get("enabled", False))
        if os.environ.get("SECONDARY_TELEGRAM_ENABLED"):
            enabled = os.environ.get("SECONDARY_TELEGRAM_ENABLED", "").lower() in ("true", "1", "yes")

        return token, chat_id, enabled

    def _load_secondary_subscribers(self) -> set:
        """Loads all authorized / registered subscriber chat IDs for the secondary bot."""
        subscribers = set()
        try:
            # 1. Configured chat_id (can be comma-separated or single)
            sec_cfg = self.get_secondary_telegram_config()
            cfg_chat = str(
                os.environ.get("SECONDARY_TELEGRAM_CHAT_ID") or 
                os.environ.get("TELEGRAM_CHAT_ID_2") or 
                sec_cfg.get("chat_id") or ""
            ).strip().strip('"').strip("'")
            if cfg_chat:
                for cid in cfg_chat.split(","):
                    cid = cid.strip()
                    if cid:
                        subscribers.add(cid)

            # 2. Configured allowed_chat_ids list in config
            cfg_allowed = sec_cfg.get("allowed_chat_ids", [])
            if isinstance(cfg_allowed, list):
                for cid in cfg_allowed:
                    cid = str(cid).strip()
                    if cid:
                        subscribers.add(cid)
            elif isinstance(cfg_allowed, (str, int)):
                for cid in str(cfg_allowed).split(","):
                    cid = cid.strip()
                    if cid:
                        subscribers.add(cid)

            # 3. Persisted dynamic subscribers file
            if os.path.exists(SECONDARY_SUBSCRIBERS_PATH):
                try:
                    with open(SECONDARY_SUBSCRIBERS_PATH, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if isinstance(data, list):
                            for cid in data:
                                cid = str(cid).strip()
                                if cid:
                                    subscribers.add(cid)
                        elif isinstance(data, dict) and "subscribers" in data:
                            for cid in data["subscribers"]:
                                cid = str(cid).strip()
                                if cid:
                                    subscribers.add(cid)
                except Exception as e:
                    logger.debug(f"Could not load {SECONDARY_SUBSCRIBERS_PATH}: {e}")
        except Exception as err:
            logger.error(f"Error loading secondary subscribers: {err}")

        return subscribers

    def _save_secondary_subscribers(self):
        """Persists secondary subscriber chat IDs to disk."""
        try:
            if hasattr(self, "secondary_subscribers") and isinstance(self.secondary_subscribers, set):
                with open(SECONDARY_SUBSCRIBERS_PATH, "w", encoding="utf-8") as f:
                    json.dump(sorted(list(self.secondary_subscribers)), f, indent=2)
        except Exception as e:
            logger.error(f"Failed to persist secondary subscribers: {e}")

    def register_secondary_subscriber(self, chat_id: str) -> bool:
        """Registers a new observer subscriber if not already added."""
        cid = str(chat_id).strip()
        if not cid:
            return False
        if not hasattr(self, "secondary_subscribers") or self.secondary_subscribers is None:
            self.secondary_subscribers = self._load_secondary_subscribers()
        if cid not in self.secondary_subscribers:
            self.secondary_subscribers.add(cid)
            self._save_secondary_subscribers()
            logger.info(f"👥 [Guest Monitor] Registered new secondary Telegram subscriber: {cid} (Total observers: {len(self.secondary_subscribers)})")
            return True
        return False

    def unregister_secondary_subscriber(self, chat_id: str) -> bool:
        """Unregisters an observer subscriber."""
        cid = str(chat_id).strip()
        if not cid or not hasattr(self, "secondary_subscribers"):
            return False
        if cid in self.secondary_subscribers:
            self.secondary_subscribers.remove(cid)
            self._save_secondary_subscribers()
            logger.info(f"👥 [Guest Monitor] Unregistered secondary Telegram subscriber: {cid}")
            return True
        return False

    def _should_forward_to_secondary(self, alert_type: str, text: str, profit: float = None) -> bool:
        """
        Determines whether a given alert message is permitted to be forwarded to the
        secondary (guest) Telegram bot based on 'secondary_telegram.allowed_alerts'.
        """
        sec_cfg = self.get_secondary_telegram_config()
        allowed_alerts = sec_cfg.get("allowed_alerts")
        if not isinstance(allowed_alerts, dict):
            allowed_alerts = {
                "wins_only": True,
                "losses": False,
                "take_profit": True,
                "stop_loss": False,
                "daily_summary": True,
                "hourly_status": False,
                "system_status": True,
                "min_win_profit": 0.0
            }

        # Resolve effective alert type if generic
        eff_type = alert_type
        if eff_type == "general":
            text_upper = text.upper()
            if "WON" in text_upper or "WIN!" in text_upper or "COMPOUND SUCCESS" in text_upper:
                eff_type = "win"
            elif "LOST" in text_upper:
                eff_type = "loss"
            elif "TAKE-PROFIT" in text_upper:
                eff_type = "take_profit"
            elif "STOP-LOSS" in text_upper or "STOP LOSS" in text_upper:
                eff_type = "stop_loss"
            elif "DAILY AUTOMATIC PERFORMANCE SUMMARY" in text_upper:
                eff_type = "daily_summary"
            elif "HOURLY STATUS REPORT" in text_upper:
                eff_type = "hourly_status"
            elif "ONLINE!" in text_upper or "STANDBY" in text_upper or "ARMAGEDDON SUPREME BOT REMOTE" in text_upper or "GUEST MONITOR" in text_upper:
                eff_type = "system_status"

        if eff_type == "win":
            wins_allowed = bool(allowed_alerts.get("wins_only", True) or allowed_alerts.get("wins", True))
            if not wins_allowed:
                return False
            min_p = float(allowed_alerts.get("min_win_profit", 0.0))
            if profit is not None and profit < min_p:
                return False
            return True

        elif eff_type == "loss":
            if allowed_alerts.get("wins_only", True) and not allowed_alerts.get("losses", False):
                return False
            return bool(allowed_alerts.get("losses", False))

        elif eff_type == "take_profit":
            return bool(allowed_alerts.get("take_profit", True))

        elif eff_type == "stop_loss":
            return bool(allowed_alerts.get("stop_loss", False))

        elif eff_type == "daily_summary":
            return bool(allowed_alerts.get("daily_summary", True))

        elif eff_type == "hourly_status":
            return bool(allowed_alerts.get("hourly_status", False))

        elif eff_type == "system_status":
            return bool(allowed_alerts.get("system_status", True))

        return bool(allowed_alerts.get("general", False))

    async def _dispatch_secondary_telegram_alert(self, text: str, alert_type: str = "general", profit: float = None):
        """Forwards an authorized alert to all registered subscribers of the secondary Telegram bot."""
        try:
            token, chat_id, enabled = self.get_secondary_telegram_credentials()
            if not enabled or not token:
                return
            if not self._should_forward_to_secondary(alert_type, text, profit):
                return

            if not hasattr(self, "secondary_subscribers") or not self.secondary_subscribers:
                self.secondary_subscribers = self._load_secondary_subscribers()

            prim_token, prim_chat_id, _ = self.get_primary_telegram_credentials()
            recipients = set(self.secondary_subscribers)
            if chat_id and chat_id not in recipients:
                recipients.add(chat_id)
            # Avoid sending duplicate alert to primary account if tokens match
            if prim_chat_id and prim_chat_id in recipients and (not token or token == prim_token):
                recipients.discard(prim_chat_id)

            if not recipients:
                return

            async def send_to_subscriber(r_id: str):
                try:
                    payload = {
                        "chat_id": str(r_id),
                        "text": text,
                        "parse_mode": "Markdown"
                    }
                    res = await async_telegram_request(token, "sendMessage", payload)
                    if res and not res.get("ok"):
                        err_desc = res.get("description", "")
                        if "bot was blocked by the user" in err_desc or "chat not found" in err_desc or "user is deactivated" in err_desc:
                            logger.info(f"👥 Removing invalid/blocked secondary subscriber {r_id}: {err_desc}")
                            self.unregister_secondary_subscriber(r_id)
                except Exception as send_err:
                    logger.debug(f"Secondary alert dispatch error for {r_id}: {send_err}")

            await asyncio.gather(*(send_to_subscriber(r) for r in recipients), return_exceptions=True)
        except Exception as e:
            logger.debug(f"Secondary Telegram alert broadcast error: {e}")

    async def _handle_governor_alert(self, event_type: str, payload: dict):
        """Dispatches proactive Telegram notifications on Governor posture & gate shifts."""
        try:
            if event_type == "posture_change":
                posture = payload.get("posture", "BASELINE")
                r_num = payload.get("round", 0)
                pe = {"BASELINE": "⚪", "DEFENSIVE": "🔴", "AGGRESSIVE": "🟢", "BOTH": "🟣"}.get(posture, "⚪")
                msg = (
                    f"{pe} *[GOVERNOR POSTURE CHANGE]* {pe}\n\n"
                    f"• New Posture: *{posture}*\n"
                    f"• Round: #{r_num}\n"
                    f"• Parameters re-aligned automatically to preserve capital."
                )
                await self.send_telegram_alert(msg, is_automatic=True)
            elif event_type == "csg_fire":
                msg = f"🔴 *[COLD STREAK GOVERNOR FIRED]* 🔴\n\nReason: {payload.get('reason', '')}\nEntering DEFENSIVE posture."
                await self.send_telegram_alert(msg, is_automatic=True)
            elif event_type == "csg_release":
                msg = f"⚪ *[COLD STREAK GOVERNOR RELEASED]* ⚪\n\nRegime normalized. Returning to baseline safety."
                await self.send_telegram_alert(msg, is_automatic=True)
            elif event_type == "hsg_fire":
                msg = f"🟢 *[HOT STREAK GOVERNOR FIRED]* 🟢\n\nReason: {payload.get('reason', '')}\nEntering AGGRESSIVE posture."
                await self.send_telegram_alert(msg, is_automatic=True)
            elif event_type == "hsg_release":
                msg = f"⚪ *[HOT STREAK GOVERNOR RELEASED]* ⚪\n\nHot run subsided. Returning to baseline posture."
                await self.send_telegram_alert(msg, is_automatic=True)
        except Exception as e:
            logger.debug(f"Governor alert bridge error: {e}")

    async def send_telegram_alert(
        self, 
        text: str, 
        target_chat_id: str = None, 
        is_automatic: bool = True,
        alert_type: str = "general",
        profit: float = None,
        custom_token: str = None,
        priority: Any = None,
        wait_for_delivery: bool = False,
    ):
        """Sends a markdown formatted message via the priority outbound dispatcher (with direct fallback)."""
        mode = "RUNNING"
        if hasattr(self, "scraper") and self.scraper:
            mode = getattr(self.scraper, "system_mode", "RUNNING")
            
        # If this is an automatic/scheduled alert and system is in SLEEP or STOPPED mode, skip sending it to prevent spam
        if is_automatic and mode in ("SLEEP", "STOPPED"):
            return

        base_token, base_chat_id, prim_enabled = self.get_primary_telegram_credentials()
        sec_token = ""
        _sec_chat_id = ""
        if custom_token:
            sec_token, _sec_chat_id, sec_enabled = (
                self.get_secondary_telegram_credentials()
                if hasattr(self, "get_secondary_telegram_credentials")
                else ("", "", False)
            )
            token = _sanitize_telegram_token(custom_token)
            if token and sec_token and token == sec_token:
                enabled = bool(sec_enabled)
            elif token and base_token and token == base_token:
                enabled = bool(prim_enabled)
            else:
                enabled = bool(token)
        else:
            token = base_token
            enabled = bool(prim_enabled)
        if target_chat_id:
            chat_id = _sanitize_telegram_chat_id(target_chat_id)
        elif custom_token and sec_token and token == sec_token:
            chat_id = _sec_chat_id
        else:
            chat_id = base_chat_id

        if enabled and token and chat_id:
            outbound = getattr(self, "_tg_outbound", None)
            if outbound is not None and outbound.is_running() and OutboundPriority is not None:
                eff_prio = self._resolve_outbound_priority(alert_type, is_automatic, priority)
                resp = await outbound.enqueue(
                    token=token,
                    chat_id=str(chat_id),
                    text=text,
                    priority=eff_prio,
                    parse_mode="Markdown",
                    alert_type=alert_type,
                    wait=bool(wait_for_delivery),
                )
            else:
                data = {
                    "chat_id": str(chat_id),
                    "text": text,
                    "parse_mode": "Markdown"
                }
                resp = await async_telegram_request(token, "sendMessage", data)
            hb = getattr(self, "_tg_health", None)
            if resp is None:
                if isinstance(hb, dict):
                    hb["failed_delivery_count"] = int(hb.get("failed_delivery_count", 0)) + 1
                logger.warning(f"⚠️ Telegram alert delivery returned no response for chat {chat_id} (alert_type={alert_type}).")
            elif not resp.get("ok"):
                if isinstance(hb, dict):
                    hb["failed_delivery_count"] = int(hb.get("failed_delivery_count", 0)) + 1
                desc = _redact_telegram_secret(resp.get("description", "unknown error"), token)
                err_code = resp.get("error_code")
                logger.warning(f"⚠️ Telegram alert delivery failed to {chat_id} (code={err_code}, alert_type={alert_type}): {desc}")
            elif isinstance(hb, dict):
                if custom_token and base_token != token:
                    hb["secondary_last_delivery_ts"] = time.time()
                else:
                    hb["primary_last_delivery_ts"] = time.time()
        else:
            now_t = time.time()
            if now_t - float(_TG_DIAG_CACHE.get("last_alert_skip_ts", 0.0)) >= 60.0:
                _TG_DIAG_CACHE["last_alert_skip_ts"] = now_t
                logger.warning(
                    f"⚠️ Telegram alert skipped (alert_type={alert_type}): enabled={enabled}, "
                    f"token_set={bool(token)}, chat_id_set={bool(chat_id)}."
                )

        # Broadcast to Secondary Telegram Bot if this is an automatic system alert (not a targeted command reply)
        if target_chat_id is None and not custom_token:
            await self._dispatch_secondary_telegram_alert(text, alert_type=alert_type, profit=profit)

    async def send_telegram_document(
        self, 
        file_path: str, 
        caption: str = None, 
        target_chat_id: str = None,
        custom_token: str = None
    ) -> dict:
        """Sends a document file (e.g. PDF report) directly to Telegram."""
        try:
            from report_pdf_generator import send_telegram_pdf
            loop = asyncio.get_event_loop()
            res = await loop.run_in_executor(
                None,
                lambda: send_telegram_pdf(
                    pdf_path=file_path,
                    caption=caption,
                    config=self.config,
                    target_chat_id=target_chat_id,
                    custom_token=custom_token
                )
            )
            return res
        except Exception as e:
            logger.error(f"Failed to send Telegram document: {e}")
            return {"ok": False, "error": str(e)}

    async def telegram_hourly_loop(self):
        """Sends a system status update every 1 hour (3600 seconds)."""
        await asyncio.sleep(60) # Warm-start wait
        while True:
            try:
                status_msg = self.get_telemetry_status_markdown("Hourly Status Report")
                await self.send_telegram_alert(status_msg, alert_type="hourly_status")
            except Exception as e:
                logger.error(f"Error in telegram hourly loop: {e}")
            await asyncio.sleep(3600)

    async def send_daily_summary(self):
        """Sends an automatic daily performance summary at midnight UTC."""
        await asyncio.sleep(60)  # Initial boot delay
        while True:
            try:
                now = datetime.utcnow()
                next_midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                wait_seconds = (next_midnight - now).total_seconds()
                await asyncio.sleep(wait_seconds)

                summary = db_manager.get_performance_summary(days=1)
                total_b = summary.get('total_bets', 0)
                wins_b = summary.get('wins', 0)
                losses_b = summary.get('losses', 0)
                wr = (wins_b / total_b * 100.0) if total_b > 0 else 0.0
                profit_b = summary.get('total_profit', 0.0) or 0.0
                avg_p = summary.get('avg_profit', 0.0) or 0.0

                msg = (
                    f"📊 *Daily Automatic Performance Summary ({datetime.utcnow().strftime('%Y-%m-%d')})* 📊\n\n"
                    f"• *Total Wagers:* `{total_b}`\n"
                    f"• *Wins:* `{wins_b}` | *Losses:* `{losses_b}`\n"
                    f"• *Win Rate:* `{wr:.1f}%`\n"
                    f"• *Net Profit:* `{profit_b:+.2f} KES`\n"
                    f"• *Avg Profit / Bet:* `{avg_p:+.2f} KES`\n\n"
                    f"🔄 *Midnight Session Reset:* Daily session locks released & profit baseline reset for fresh day."
                )
                await self.send_telegram_alert(msg, alert_type="daily_summary")

                # Automatic Midnight Session Reset
                logger.info("🕛 [Midnight Task] Executing automatic session reset for new calendar day...")
                self.engine.profit = 0.0
                self.engine.session_active = True
                self.is_profit_target_locked = False
                self.is_stop_loss_locked = False
                self.session_lock_reason = ""
                self.save_status()
            except Exception as e:
                logger.error(f"Error in send_daily_summary task: {e}")
                await asyncio.sleep(3600)

    async def auto_backtest_loop(self):
        """Periodically sweeps recent crash history from SQLite to auto-tune base_T and base_M."""
        await asyncio.sleep(300)  # Initial wait (5 mins)
        while True:
            # Respect configured backtest interval (default 6 hours = 21600 seconds)
            timing_cfg = self.config.get("timing", {}) if isinstance(self.config.get("timing"), dict) else {}
            interval_hours = float(timing_cfg.get("backtest_interval_hours", 6.0))
            await asyncio.sleep(max(3600.0, interval_hours * 3600.0))
            try:
                crashes = db_manager.get_recent_crashes(limit=1000)
                bt_cfg = self.config.get("backtest", {}) if isinstance(self.config.get("backtest"), dict) else {}
                min_history = int(bt_cfg.get("min_history", 200))

                if len(crashes) >= min_history:
                    from chartpro995 import run_backtest_sweep, backtest_single_run
                    t_cfg = bt_cfg.get("T_range", [4, 9])
                    m_cfg = bt_cfg.get("M_range", [12, 15, 18])

                    if isinstance(t_cfg, list) and len(t_cfg) == 2:
                        T_range = range(t_cfg[0], t_cfg[1])
                    elif isinstance(t_cfg, range):
                        T_range = t_cfg
                    elif isinstance(t_cfg, (list, tuple)):
                        T_range = range(min(t_cfg), max(t_cfg) + 1)
                    else:
                        T_range = range(4, 9)

                    if isinstance(m_cfg, (list, tuple)):
                        M_range = tuple(m_cfg)
                    else:
                        M_range = (12, 15, 18)

                    results = run_backtest_sweep(crashes, T_range=T_range, M_range=M_range)
                    if results:
                        best = results[0]
                        new_T = best.get('base_T', self.engine.base_T)
                        new_M = best.get('base_M', self.engine.base_M)
                        net_p = best.get('net_profit', 0.0)
                        backtest_win_rate = best.get('win_rate', 0.0)

                        # Benchmark current baseline parameters on the exact same crash sequence
                        curr_bt = backtest_single_run(crashes, base_T=self.engine.base_T, base_M=self.engine.base_M)
                        curr_win_rate = curr_bt.get('win_rate', 0.0)
                        curr_net_p = curr_bt.get('net_profit', 0.0)

                        profit_diff = net_p - curr_net_p
                        win_rate_diff = backtest_win_rate - curr_win_rate

                        base_adoption_margin = float(bt_cfg.get("adoption_margin", 10.0))
                        ctrl_cfg = self.config.get("control", {}) if isinstance(self.config.get("control"), dict) else {}
                        adoption_margin_rel = float(bt_cfg.get("adoption_margin_rel", ctrl_cfg.get("adoption_margin_rel", 0.05)))
                        effective_adoption_margin = max(base_adoption_margin, abs(curr_net_p) * adoption_margin_rel)

                        # Check adoption criteria:
                        # 1. Sufficient historical sample size (>= min_history rounds)
                        # 2. Backtest profit outperforms current engine baseline by at least effective_adoption_margin
                        # 3. Win rate improves or matches current baseline
                        if len(crashes) >= min_history and net_p > curr_net_p + effective_adoption_margin and backtest_win_rate >= curr_win_rate:
                            old_T = self.engine.base_T
                            old_M = self.engine.base_M

                            if TMProposal is not None and getattr(self, "authoritative_tm_policy", None) is not None:
                                _ad_dec = self._apply_authoritative_tm(
                                    [TMProposal(source="AUTO_BACKTEST", proposed_T=new_T, proposed_M=new_M, reason="backtest_adopt")],
                                    reason="auto_backtest_adopt",
                                )
                                if _ad_dec is not None:
                                    new_T, new_M = int(_ad_dec.final_T), int(_ad_dec.final_M)
                                    self.engine.base_T = new_T
                                    self.engine.base_M = new_M
                                else:
                                    logger.error("🛑 [Auto-Backtest] AuthTM returned None — aborting adoption")
                                    continue
                            else:
                                logger.error("🛑 [Auto-Backtest] AuthTM unavailable — aborting direct T/M adoption")
                                continue

                            if "strategy" not in self.config or not isinstance(self.config["strategy"], dict):
                                self.config["strategy"] = {}
                            self.config["strategy"]["T"] = new_T
                            self.config["strategy"]["M"] = new_M
                            self.save_config_file()
                            self.save_status()
                            logger.info(
                                f"🔁 Auto-backtest adopted new baseline parameters! "
                                f"Old T/M: {old_T}/{old_M} ➡️ New T/M: {new_T}/{new_M} | "
                                f"Profit: {curr_net_p:.2f} KES ➡️ {net_p:.2f} KES (Diff: {profit_diff:+.2f} KES) | "
                                f"Win Rate: {curr_win_rate*100:.1f}% ➡️ {backtest_win_rate*100:.1f}% (Diff: {win_rate_diff*100:+.1f}%) | "
                                f"History: {len(crashes)} rounds"
                            )
                            await self.send_telegram_alert(
                                f"🔄 *Auto-Optimization Alert*: Adopted new baseline T={new_T} (was {old_T}), M={new_M} (was {old_M}) "
                                f"based on recent backtesting over {len(crashes)} rounds!\n"
                                f"• *Profit:* `{curr_net_p:+.2f}` ➡️ `{net_p:+.2f} KES` (`{profit_diff:+.2f} KES`)\n"
                                f"• *Win Rate:* `{curr_win_rate*100:.1f}%` ➡️ `{backtest_win_rate*100:.1f}%` (`{win_rate_diff*100:+.1f}%`)"
                            )
                        else:
                            logger.info(
                                f"ℹ️ Auto-backtest sweep completed over {len(crashes)} rounds. "
                                f"Top candidate T={new_T}, M={new_M} (Profit={net_p:.2f}, WR={backtest_win_rate*100:.1f}%) "
                                f"did not meet adoption thresholds over current T={self.engine.base_T}, M={self.engine.base_M} "
                                f"(Curr BT Profit={curr_net_p:.2f}, WR={curr_win_rate*100:.1f}%)."
                            )
                
                # Execute walk-forward validation check
                self.run_walk_forward_validation()

                # Execute Pre-Cursor Pattern Tracker Auto-Calibration
                if hasattr(self.engine, "pattern_tracker") and self.engine.pattern_tracker:
                    try:
                        calib_res = self.engine.pattern_tracker.calibrate_from_recent_buffer()
                        if calib_res.get("best_precision", 0) > 0:
                            logger.info(
                                f"🧠 [Auto-Calibration] Pre-Cursor Pattern Tracker updated: "
                                f"Optimal Similarity Thresh={calib_res.get('calibrated_threshold'):.2f}, "
                                f"Precision={calib_res.get('best_precision')*100:.1f}%"
                            )
                    except Exception as pt_err:
                        logger.debug(f"Pattern auto-calibration skipped: {pt_err}")
            except Exception as e:
                logger.error(f"Error in auto_backtest_loop: {e}")

    def get_telemetry_status_markdown(self, header: str) -> str:
        status_text = "🟢 *ACTIVE AUTO-BET*" if self.auto_bet_enabled else "🔴 *INACTIVE/OFF*"
        mode_text = "🧪 *DRY RUN SIMULATION*" if self.dry_run else "⚡ *LIVE MONEY MODE*"
        time_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
        
        system_mode = "RUNNING"
        if hasattr(self, "scraper") and self.scraper:
            system_mode = getattr(self.scraper, "system_mode", "RUNNING")
            
        cur_bal = self.dry_run_balance if self.dry_run else (self.current_balance or 0.0)
        open_bal = self.dry_run_opening_balance if self.dry_run else (self.opening_balance or cur_bal)
        res_prof = float(getattr(self, "reserved_profits_banked", 0.0) or 0.0)
        # Vault is a RING-FENCE inside ledger — never Balance+Vault (that inflated equity on Telegram)
        if res_prof > float(cur_bal) + 1e-9:
            self.reserved_profits_banked = round(max(0.0, float(cur_bal)), 2)
            res_prof = float(self.reserved_profits_banked)
        equity = float(cur_bal)
        wagerable = max(0.0, round(float(cur_bal) - res_prof, 2))
        pk_bal = float(getattr(self, "_peak_balance", cur_bal))
        drawdown_kes = max(0.0, pk_bal - cur_bal)
        drawdown_pct = (drawdown_kes / pk_bal * 100.0) if pk_bal > 0 else 0.0
        retain_pct = float(getattr(self, "profit_retain_fraction", getattr(self, "sec_profit_retain_fraction", 0.50)) or 0.50) * 100.0

        if self.dry_run:
            bal_str = f"*{self.dry_run_balance:.2f} KES* (Virtual Demo)"
            open_bal_str = f"_{self.dry_run_opening_balance:.2f} KES_"
            bal_line = f"• *Virtual Balance:* {bal_str} (Opening: {open_bal_str})"
            if self.real_balance is not None:
                bal_line += f"\n• *Live Account Balance:* `_{self.real_balance:.2f} KES_` (Wagering Suspended)"
        else:
            bal_str = f"*{self.current_balance:.2f} KES*" if self.current_balance is not None else "*N/A*"
            open_bal_str = f"_{self.opening_balance:.2f} KES_" if self.opening_balance is not None else "_N/A_"
            bal_line = f"• *Account Balance:* {bal_str} (Opening: {open_bal_str})"

        equity_line = (
            f"• *Account Equity:* *{equity:.2f} KES* (ledger cash; vault is inside, not added on top)\n"
            f"• *Wagerable Capital:* *{wagerable:.2f} KES* (Equity {equity:.2f} − Vault {res_prof:.2f})\n"
            f"• *Profit Vault (ring-fence):* *{res_prof:.2f} KES* (Retain ~{retain_pct:.0f}% of wins — not a second bank account)\n"
            f"• *Peak & Drawdown:* Peak: *{pk_bal:.2f} KES* | Drawdown: *{drawdown_kes:.2f} KES* (`{drawdown_pct:.1f}%`)"
        )
        
        # Stop loss advisor telemetry
        sl_adv = self.engine.get_stop_loss_advisor_metrics(cur_bal) if hasattr(self.engine, "get_stop_loss_advisor_metrics") else {}
        if sl_adv:
            eff_sl = sl_adv.get("effective_stop_loss", -100.0)
            nom_sl = sl_adv.get("configured_stop_loss", -100.0)
            headroom = sl_adv.get("capital_headroom", 0.0)
            sl_clamped = sl_adv.get("is_solvency_clamped", False)
            sl_clamp_note = " ⚠️ [Clamped to Solvency]" if sl_clamped else ""
            sl_line = f"• *Effective Stop Loss:* *{eff_sl:.2f} KES*{sl_clamp_note} (Nominal: {nom_sl:.2f} KES | Headroom: {headroom:.2f} KES)"
        else:
            dyn_sl = float(getattr(self.engine, "stop_loss", -100.0))
            current_loss = abs(min(0.0, self.engine.profit))
            sl_headroom = max(0.0, abs(dyn_sl) - current_loss) if dyn_sl < 0 else 9999.0
            sl_line = f"• *Dynamic Stop Loss:* *{dyn_sl:.2f} KES* (Headroom: *{sl_headroom:.2f} KES*)"

        # External flow and balance event line
        last_evt = getattr(self, "_last_balance_event_type", "BASELINE_INITIALIZED")
        tot_dep = getattr(self, "total_external_deposits", 0.0)
        tot_wdr = getattr(self, "total_external_withdrawals", 0.0)
        flow_line = f"• *Balance Health:* Last Event: `{last_evt}` | External Flows: `+{tot_dep:.2f} / -{tot_wdr:.2f} KES`"
        
        # Determine if the session is locked due to stop-loss or profit-target hit
        session_lock_status = "🔴 *LOCKED* (Limit reached)" if not getattr(self.engine, "session_active", True) else "🟢 *UNLOCKED (Normal)*"
        adjuster_lock_status = "🔒 *LOCKED* (Base T/M Fixed)" if getattr(self.engine, "adjuster_locked", False) else "🟢 *UNLOCKED* (Active Class 7+ Defense)"
        p_target = getattr(self.engine, "profit_target", 50.0)
        
        # Capital survival and solvency audit telemetry
        surv_audit = self.engine.compute_capital_survival_audit(cur_bal, self.engine.base_unit) if hasattr(self.engine, "compute_capital_survival_audit") else {}
        if surv_audit:
            tier_badge = surv_audit.get("solvency_tier", "🟡 HIGH SAFETY")
            max_cold_surv = surv_audit.get("max_survivable_cold_streak", 15)
            max_m_surv = surv_audit.get("max_survivable_m", 6)
            surv_line = f"• *Capital Survival Audit:* {tier_badge} (Max Survivable Streak: *{max_cold_surv}* rounds vs Hist Max *15* | Depth M=*{max_m_surv}*)"
        else:
            surv_line = ""

        # Adaptive Governor telemetry
        gov_line = ""
        if hasattr(self, "governor") and self.governor:
            try:
                g_stat = self.governor.get_status()
                posture = g_stat.get("posture", "BASELINE")
                csg_f = "🔴 FIRED" if g_stat.get("csg", {}).get("is_fired") else "⚪ Clear"
                hsg_f = "🟢 FIRED" if g_stat.get("hsg", {}).get("is_fired") else "⚪ Clear"
                gov_line = f"• *Adaptive Governor:* Posture=*{posture}* | CSG={csg_f} | HSG={hsg_f}\n"
            except Exception:
                pass

        msg = (
            f"📋 *{header.upper()}* 📋\n\n"
            f"• *System Mode:* `{system_mode}`\n"
            f"• *Status:* {status_text}\n"
            f"• *Mode:* {mode_text}\n"
            f"{bal_line}\n"
            f"{equity_line}\n"
            f"{surv_line}\n"
            f"{gov_line}"
            f"• *Current Streak:* *{self.engine.current_streak}* (Target T={self.engine.current_T})\n"
            f"• *Martingale Step:* *Step {self.engine.martingale_step} / Depth {self.engine.current_M}*\n"
            f"• *T & M Adjuster Lock:* {adjuster_lock_status}\n"
            f"• *Session Profit:* *{self.engine.profit:+.2f} KES*\n"
            f"• *Profit Target:* *{p_target:.2f} KES*\n"
            f"{sl_line}\n"
            f"{flow_line}\n"
            f"• *Session Lock:* {session_lock_status}\n"
            f"• *Last Signal:* *{self.last_signal}*\n"
            f"• *Next Stake:* *{self.last_stake:.2f} KES*\n"
            f"• *Reason:* _{self.last_reason}_\n"
            f"• *Panel Controls:* Panel 1: {'🟢 ON' if self.panel1_enabled else '🔴 OFF'} | Panel 2: {'🟢 ON' if self.panel2_enabled else '🔴 OFF'} | Recovery: {'🟢 ON' if self.recovery_enabled else '🔴 OFF'}\n"
            f"• *Secondary Mode:* *{self.secondary_target_mode.upper()}* | Range: `[{getattr(self, 'sec_target_min', 1.5):.2f}x - {getattr(self, 'sec_target_max', 100.0) or 100.0:.2f}x]` (Pending Recovery: {self._pending_recovery_stake:.2f} KES)\n"
            f"• *Secondary Panel:* *{getattr(self, 'sec_state', 'IDLE')}* (Target: {getattr(self, 'sec_target_multiplier', 2.0):.2f}x | Step: {getattr(self, 'sec_compound_step', 0)}/{getattr(self, 'sec_target_rounds', 0)})\n"
            f"• *Active Panels:* *{len(self.panels)} detected*\n"
            f"• *Time:* `{time_str}`"
        )
        return msg

    def get_capital_survival_report_markdown(self) -> str:
        """
        Generates a comprehensive Capital Solvency, Risk Modeling, and Minimum Requirement Audit Report.
        Evaluates active balance against the 64,294 empirical rounds database.
        """
        cur_bal = self.dry_run_balance if self.dry_run else (self.current_balance or 0.0)
        base_stake = float(getattr(self.engine, "base_unit", 1.0) or 1.0)
        T_val = int(getattr(self.engine, "current_T", getattr(self.engine, "base_T", 6)))
        M_val = int(getattr(self.engine, "current_M", getattr(self.engine, "base_M", 8)))
        
        audit = self.engine.compute_capital_survival_audit(cur_bal, base_stake) if hasattr(self.engine, "compute_capital_survival_audit") else {}
        
        max_m = audit.get("max_survivable_m", 0)
        max_streak = audit.get("max_survivable_cold_streak", T_val + max_m)
        hist_max = audit.get("max_historical_cold_streak", 15)
        safety_margin = audit.get("safety_margin_rounds", max_streak - hist_max)
        tier_badge = audit.get("solvency_tier", "🟡 HIGH SAFETY")
        tier_desc = audit.get("solvency_description", "")
        cost_m = audit.get("cost_target_m", base_stake * ((2 ** M_val) - 1))
        cost_15 = audit.get("cost_for_15_streak", 511.0)
        p2_res = audit.get("p2_reserve", 10.0)
        rec_std = audit.get("recommended_standard_capital", 562.0)
        rec_bulletproof = audit.get("recommended_bulletproof_capital", 2148.0)
        rec_start_stake = audit.get("rec_start_stake_for_current_bal", 1.0)
        
        # Step-by-step Martingale ladder breakdown for base stake
        ladder_lines = []
        cum_cost = 0.0
        for step in range(1, min(13, max_m + 3)):
            s_cost = base_stake * (2 ** (step - 1))
            cum_cost += s_cost
            cov_streak = T_val + step
            surv_badge = "✅" if cum_cost <= cur_bal else "❌ [Liquidated]"
            ladder_lines.append(f"  • Step {step:2d} (Cold {cov_streak:2d}): Stake `{s_cost:6.2f} KES` | Cum: `{cum_cost:7.2f} KES` {surv_badge}")
        ladder_str = "\n".join(ladder_lines)

        report = (
            f"🛡️ *CAPITAL SOLVENCY & COLD STREAK SURVIVAL AUDIT* 🛡️\n\n"
            f"• *Solvency Rating:* {tier_badge}\n"
            f"• *Current Active Balance:* `{cur_bal:.2f} KES`\n"
            f"• *Starting Stake Unit:* `{base_stake:.2f} KES` (T=`{T_val}`, M=`{M_val}`)\n"
            f"• *Max Cold Streak Survivable:* *{max_streak} consecutive rounds*\n"
            f"• *Historical Cold Streak Limit (64k Rounds):* *{hist_max} rounds* (Safety Margin: *{safety_margin:+d} rounds*)\n"
            f"• *Max Survivable Martingale Depth M:* *Step {max_m}*\n\n"
            f"📊 *Empirical Capital Requirements for {base_stake:.2f} KES Start Stake:*\n"
            f"  • *Level 1 (Standard 15-Round Defense):* `{rec_std:.2f} KES` (Covers 100% of 64k history)\n"
            f"  • *Level 2 (Bulletproof 17-Round Fortress):* `{rec_bulletproof:.2f} KES` (0.000% bust risk + P2 reserves)\n"
            f"  • *Panel 2 Flat Reserve Allocation:* `{p2_res:.2f} KES` ({getattr(self.engine, 'sec_reserve_rounds', 10)} rounds)\n"
            f"  • *Recommended Starting Stake for Current Balance:* `{rec_start_stake:.2f} KES`\n\n"
            f"🪜 *Martingale Progression & Streak Exposure Ladder:*\n"
            f"{ladder_str}\n\n"
            f"💡 *Fast Doubling Blueprint (Minimal Risk):*\n"
            f"  1. Start with **{rec_bulletproof:.0f} KES** capital & **{base_stake:.2f} KES** base stake.\n"
            f"  2. Enable Growth Scaling (`/stake_scaling on`) to double unit stake upon 3x bankroll growth.\n"
            f"  3. Retain 50–100% of secondary compound profits in Vault (`/set_retain 50` or `100`).\n"
            f"  4. Expect ~80-120 profitable cycles/day (+150 to +300 KES daily yield at near-zero risk)."
        )
        return report

    def get_profit_time_forecast_report(self, balance: Optional[float] = None, target_profit: Optional[float] = None) -> str:
        """
        Generates an empirical Profit Accumulation Roadmap & Time-to-Target Forecast
        derived from the 68,277 rounds backtest dataset.
        Equips the user with realistic timeframes across capital levels (2.5k to 50k KES)
        and operational archetypes (Extra Cautious, Normal, Profit-Driven) to prevent over-leverage.
        """
        cur_bal = float(balance) if (balance is not None and balance > 0) else (self.dry_run_balance if self.dry_run else (self.current_balance or 2500.0))
        target_p = float(target_profit) if (target_profit is not None and target_profit > 0) else float(getattr(self.engine, "profit_target", 500.0))
        
        # Scaling calculation: scale_factor = 2 ** floor(log3(balance / 2500))
        rec_bal = 2500.0
        if cur_bal >= 7500.0:
            scale_step = int(math.floor(math.log(cur_bal / rec_bal, 3.0)))
            cur_scale = float(2 ** scale_step)
        else:
            cur_scale = 1.0
            
        cur_stake = float(cur_scale * 1.0)
        
        # Empirical net profit rates per 1.0 KES base stake per hour (~180 rounds/hr)
        # Extra Cautious: 14.8 KES/hr/unit (0.082 KES/round)
        # Normal (Balanced): 35.2 KES/hr/unit (0.195 KES/round)
        # Profit-Driven: 68.4 KES/hr/unit (0.380 KES/round)
        rate_ec = 14.8 * cur_scale
        rate_norm = 35.2 * cur_scale
        rate_pd = 68.4 * cur_scale
        
        hrs_ec = target_p / rate_ec if rate_ec > 0 else 0
        hrs_norm = target_p / rate_norm if rate_norm > 0 else 0
        hrs_pd = target_p / rate_pd if rate_pd > 0 else 0
        
        def fmt_hrs(h):
            if h < 1.0:
                return f"{int(h * 60)} mins"
            elif h < 48.0:
                return f"{h:.1f} hrs"
            else:
                days = h / 24.0
                return f"{days:.1f} days ({h:.0f}h)"

        # Matrix for capital doubling grid from 2.5k to 50k KES for 10k, 20k, 50k profit
        cap_grid = [
            (2500, 1.0),
            (5000, 1.0),
            (10000, 2.0),
            (25000, 4.0),
            (50000, 8.0),
        ]
        
        table_rows = []
        for cap, scale in cap_grid:
            n_rate = 35.2 * scale
            t_10k = fmt_hrs(10000.0 / n_rate)
            t_25k = fmt_hrs(25000.0 / n_rate)
            t_50k = fmt_hrs(50000.0 / n_rate)
            table_rows.append(f"  • `{cap:5,d} KES` ({scale:.0f}x unit): 10k ➔ `{t_10k}` | 25k ➔ `{t_25k}` | 50k ➔ `{t_50k}`")
            
        cap_matrix_str = "\n".join(table_rows)

        report = (
            f"⏱️ *PROFIT ACCUMULATION ROADMAP & TIME FORECAST* ⏱️\n\n"
            f"• *Current Active Capital:* `{cur_bal:,.2f} KES`\n"
            f"• *Calibrated Base Unit:* `{cur_stake:.2f} KES` (Multiplier: `{cur_scale:.0f}x`)\n"
            f"• *Target Profit Horizon:* `+{target_p:,.2f} KES`\n\n"
            f"📊 *Time-to-Target Forecast for Current Balance ({cur_bal:,.0f} KES):*\n"
            f"  🛡️ *Extra Cautious:* `{fmt_hrs(hrs_ec)}` (Rate: `~{rate_ec:.1f} KES/hr` | ~0.00% Risk)\n"
            f"  ⚖️ *Normal (Balanced):* `{fmt_hrs(hrs_norm)}` (Rate: `~{rate_norm:.1f} KES/hr` | ~0.00% Risk)\n"
            f"  ⚡ *Profit-Driven:* `{fmt_hrs(hrs_pd)}` (Rate: `~{rate_pd:.1f} KES/hr` | Panel 2 Aim: 1.5-20x)\n\n"
            f"📈 *Strategic Capital vs Time Horizon Matrix (Balanced Mode):*\n"
            f"{cap_matrix_str}\n\n"
            f"💡 *Capital Scaling Guidance for User:*\n"
            f"  1. **Do not over-leverage risk settings** to chase faster profits.\n"
            f"  2. To double or quadruple profit accumulation speed, **scale up starting capital** rather than tightening trigger T or raising start stake manually.\n"
            f"  3. Starting with **25,000 KES** (4x stake unit) accumulates +10,000 KES in just **~71 operational hours** with 17-round cold immunity.\n"
            f"  4. Use `/report_pdf` or `/backtest full` to receive the vector-rendered PDF growth roadmap."
        )
        return report

    def check_config_drift(self, notify_telegram: bool = True, auto_reload: bool = None) -> tuple:
        """
        Checks if the configuration file on disk has been modified externally
        since system startup or last memory configuration save.
        If auto_reload is True, automatically syncs disk settings into memory.
        """
        if auto_reload is None:
            auto_reload = bool(self.config.get("bot", {}).get("auto_reload_config", True))
        cfg_path = getattr(self, "config_file_path", "config_enhanced.yaml")
        if not os.path.exists(cfg_path):
            return False, ""
        try:
            current_mtime = os.path.getmtime(cfg_path)
            last_mtime = getattr(self, "_last_config_mtime", None)
            
            if last_mtime is not None and abs(current_mtime - last_mtime) > 0.5:
                self._config_drift_detected = True
                mtime_str = datetime.fromtimestamp(current_mtime).strftime("%Y-%m-%d %H:%M:%S")
                
                if auto_reload:
                    success, reload_msg = self.reload_config_from_disk()
                    if success:
                        self._config_drift_detected = False
                        logger.info(f"🔄 [Auto-Reload Config] Automatically hot-reloaded {cfg_path} into memory on disk modification.")
                        if notify_telegram:
                            auto_msg = f"🔄 *[AUTO CONFIG RELOAD]* 🔄\n\nDisk modification detected at `{mtime_str}`. Successfully synchronized new configuration into memory automatically."
                            try:
                                asyncio.create_task(self.send_telegram_alert(auto_msg, is_automatic=False))
                            except Exception:
                                pass
                        return True, f"Auto-reloaded config successfully from {cfg_path}."
                
                msg = (
                    f"⚠️ *[CONFIGURATION DRIFT DETECTED]* ⚠️\n\n"
                    f"• *File:* `{cfg_path}`\n"
                    f"• *Disk Modified Time:* `{mtime_str}`\n"
                    f"• *Notice:* The configuration file has been modified on disk without an in-memory reload or process restart.\n"
                    f"• *Action:* Use `/reload_config` to apply new disk settings or restart the system to prevent parameter discrepancies."
                )
                now_t = time.time()
                last_alert = getattr(self, "_last_drift_alert_time", 0.0)
                if notify_telegram and (now_t - last_alert > 600.0):
                    self._last_drift_alert_time = now_t
                    logger.warning(f"⚠️ [Configuration Drift] {cfg_path} modified on disk at {mtime_str} without restart.")
                    try:
                        asyncio.create_task(self.send_telegram_alert(msg, is_automatic=False))
                    except Exception:
                        pass
                return True, msg
            else:
                self._config_drift_detected = False
                return False, ""
        except Exception as e:
            logger.debug(f"Config drift check exception: {e}")
            return False, ""

    def reload_config_from_disk(self) -> tuple:
        """
        Reloads configuration variables from config_enhanced.yaml into memory without restarting.
        """
        cfg_path = getattr(self, "config_file_path", "config_enhanced.yaml")
        if not os.path.exists(cfg_path):
            return False, f"❌ Config file `{cfg_path}` not found."
        try:
            new_cfg = load_runtime_config()
            if not isinstance(new_cfg, dict):
                return False, "❌ Invalid YAML structure in config file."
            
            self.config = new_cfg
            bot_cfg = self.config.get("bot") or {}
            strat_cfg = self.config.get("strategy") or {}
            control_cfg = self.config.get("control") or {}

            # Update core parameters
            self.min_stake = float(bot_cfg.get("min_stake", strat_cfg.get("min_stake", self.min_stake)))
            self.memory_limit_mb = float(bot_cfg.get("memory_limit_mb", self.memory_limit_mb))
            self.bare_min_balance = float(bot_cfg.get("bare_min_balance", self.bare_min_balance))
            self.base_capital_unit = float(bot_cfg.get("base_capital_unit", self.base_capital_unit))
            self.max_start_stake_cap = float(bot_cfg.get("max_start_stake", self.max_start_stake_cap))
            
            self.recovery_enabled = bool(control_cfg.get("recovery_enabled", self.recovery_enabled))
            self.panel1_enabled = bool(control_cfg.get("panel1_enabled", self.panel1_enabled))
            self.panel2_enabled = bool(control_cfg.get("panel2_enabled", self.panel2_enabled))
            self.sec_loss_cooldown_rounds = int(control_cfg.get("sec_loss_cooldown_rounds", self.sec_loss_cooldown_rounds))
            self.sec_consecutive_hits_required = int(control_cfg.get("sec_consecutive_hits_required", self.sec_consecutive_hits_required))
            self.sec_requalify_window = int(control_cfg.get("sec_requalify_window", self.sec_requalify_window))
            self.sec_requalify_hits = int(control_cfg.get("sec_requalify_hits", self.sec_requalify_hits))
            self.sec_require_primary_idle = bool(control_cfg.get("sec_require_primary_idle", self.sec_require_primary_idle))
            self.sec_max_primary_step_allowed = int(control_cfg.get("sec_max_primary_step_allowed", self.sec_max_primary_step_allowed))
            
            # Sync engine
            self.engine.min_stake = self.min_stake
            self.engine.bare_min_balance = self.bare_min_balance
            self.engine.base_capital_unit = self.base_capital_unit
            self.engine.max_start_stake_cap = self.max_start_stake_cap
            self.engine.profit_target = float(strat_cfg.get("profit_target", self.engine.profit_target))
            self.engine.stop_loss = float(strat_cfg.get("stop_loss", self.engine.stop_loss))
            self.engine.base_T = int(strat_cfg.get("T", self.engine.base_T))
            self.engine.base_M = int(strat_cfg.get("M", self.engine.base_M))

            # Reload injector config
            if hasattr(self, "injector") and self.injector:
                inj_cfg = self.config.get("injector", {})
                self.injector.enabled = self.injector._as_bool(inj_cfg.get("enabled", False))
                self.injector.trigger_after_losses = self.injector._clamp_int(inj_cfg.get("trigger_after_losses", 5), 0, 15)
                self.injector.start_stake_base = self.injector._as_decimal(inj_cfg.get("start_stake", 25.0), min_v=Decimal("1"))
                self.injector.max_injection_bets = self.injector._clamp_int(inj_cfg.get("max_injection_bets", 6), 1, 12)
                self.injector.scale_with_balance = self.injector._as_bool(inj_cfg.get("scale_with_balance", True))
                self.injector.min_balance_required = self.injector._as_decimal(inj_cfg.get("min_balance_required", 2040.0), min_v=Decimal("0"))
                self.injector.safety_buffer = self.injector._as_decimal(inj_cfg.get("safety_buffer", 5.0), min_v=Decimal("0"))
                self.injector.allow_stop_loss_widening = self.injector._as_bool(inj_cfg.get("allow_stop_loss_widening", False))
                if hasattr(self.injector, "advisor") and self.injector.advisor:
                    self.injector.advisor.reload_config(inj_cfg.get("intelligence", {}))
                self._sync_injector_balance()

            self._last_config_mtime = os.path.getmtime(cfg_path)
            self._config_drift_detected = False
            self.save_status()

            # Ensure all configured Telegram bot tasks are active and healthy
            self.ensure_telegram_bots_running()

            inj_st = "🟢 ON" if getattr(self.injector, "enabled", False) else "🔴 OFF"
            logger.info(f"🔄 [Config Reload] Successfully reloaded {cfg_path} into memory.")
            return True, (
                f"✅ *Success:* Configuration reloaded from `{cfg_path}`!\n"
                f"• BaseUnit: `{self.base_capital_unit:.2f} KES` | BareMin: `{self.bare_min_balance:.2f} KES`\n"
                f"• Panels: P1=`{'ON' if self.panel1_enabled else 'OFF'}` | P2=`{'ON' if self.panel2_enabled else 'OFF'}`\n"
                f"• Injector: `{inj_st}` (Trigger: `{getattr(self.injector, 'trigger_after_losses', 5)}` losses, Start: `{getattr(self.injector, 'start_stake_base', 25.0)}` KES)\n"
                f"• Secondary Requalification: `{self.sec_requalify_hits} hits in {self.sec_requalify_window} rounds` (or `{self.sec_consecutive_hits_required}` consecutive)"
            )
        except Exception as e:
            logger.error(f"❌ Failed to reload config from disk: {e}")
            return False, f"❌ *Error reloading config:* `{e}`"

    def save_config_file(self):
        """Saves current memory configuration variables back to config_enhanced.yaml."""
        try:
            cfg_path = getattr(self, "config_file_path", "config_enhanced.yaml")
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(async_safe_atomic_write(cfg_path, self.config, is_yaml=True))
            except RuntimeError:
                safe_atomic_write(cfg_path, self.config, is_yaml=True)
            self._last_config_mtime = os.path.getmtime(cfg_path) if os.path.exists(cfg_path) else time.time()
            self._config_drift_detected = False
            logger.info(f"💾 Successfully saved configurations back to {cfg_path}")
        except Exception as e:
            logger.error(f"❌ Failed to save config file: {e}")

    def _delete_telegram_webhook(self, token: str) -> bool:
        """Clears any active webhook on the Telegram bot so getUpdates polling functions smoothly."""
        try:
            url = f"https://api.telegram.org/bot{token}/deleteWebhook?drop_pending_updates=false"
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("ok"):
                    logger.info("🧹 Successfully cleared Telegram webhook on bot token.")
                    return True
                logger.warning(f"⚠️ Telegram deleteWebhook returned not ok: {_redact_telegram_secret(data.get('description', ''), token)}")
                return False
        except Exception as e:
            logger.warning(f"⚠️ Failed to clear Telegram webhook (truststore={_TRUSTSTORE_ACTIVE}): {type(e).__name__}: {_redact_telegram_secret(e, token)}")
            return False

    def _get_telegram_updates(self, token: str, offset: int, timeout: int = 5) -> dict:
        url = f"https://api.telegram.org/bot{token}/getUpdates?offset={offset}&timeout={timeout}"
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout + 5) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as he:
            err_text = ""
            err_json = None
            try:
                err_text = he.read().decode("utf-8", errors="replace")
                err_json = json.loads(err_text)
            except Exception:
                pass
            desc = _redact_telegram_secret((err_json or {}).get("description", err_text or he.reason), token)
            if he.code == 409:
                if "webhook" in desc.lower():
                    logger.warning("⚠️ Active Telegram webhook conflict detected. Automatically clearing webhook...")
                    if self._delete_telegram_webhook(token):
                        try:
                            req = urllib.request.Request(url, method="GET")
                            with urllib.request.urlopen(req, timeout=timeout + 5) as response:
                                return json.loads(response.read().decode("utf-8"))
                        except Exception as retry_err:
                            logger.warning(f"⚠️ Telegram getUpdates retry after deleteWebhook failed: {type(retry_err).__name__}: {_redact_telegram_secret(retry_err, token)}")
                else:
                    logger.warning(f"⚠️ Telegram getUpdates conflict (409): {desc}. Another instance may be polling on this token.")
            elif he.code in (401, 404):
                logger.error(f"❌ Telegram getUpdates auth error ({he.code}): {desc}")
            return err_json if isinstance(err_json, dict) else {"ok": False, "error_code": he.code, "description": desc}
        except Exception as e:
            return {
                "ok": False,
                "error_code": 0,
                "description": f"{type(e).__name__}: {_redact_telegram_secret(e, token)}",
                "transport_error": True,
            }

    async def run_telegram_bot(self):
        """Background loop to poll for updates from Telegram and process incoming commands."""
        # Warm start wait to let scraper and dependencies fully initialize
        await asyncio.sleep(4)
        
        token, chat_id, enabled = self.get_primary_telegram_credentials()
        
        if not enabled or not token or token.lower() in ("dummy", "placeholder", "none"):
            logger.warning("⚠️ Primary Telegram Bot Token not configured or disabled. Bot Remote control and alerts will be inactive.")
            return

        # Proactively clear any active webhook on the bot token to prevent 409 Conflict
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._delete_telegram_webhook, token)

        logger.info(f"🤖 Starting Primary Telegram Remote Control Bot Service (Chat ID: {chat_id or 'Auto-Detect'}, truststore={_TRUSTSTORE_ACTIVE})...")
        hb = self._tg_health_bucket() if hasattr(self, "_tg_health_bucket") else None
        offset = 0
        try:
            _init_pl, _ = self._ensure_telegram_pipeline() if hasattr(self, "_ensure_telegram_pipeline") else (None, None)
            if _init_pl is not None and getattr(_init_pl, "journal", None) is not None:
                offset = _init_pl.journal.get_offset(token)
                _unfin = _init_pl.journal.get_unfinished()
                _ambig = _init_pl.journal.get_ambiguous()
                if _unfin or _ambig:
                    logger.warning(
                        f"📬 [TG Recovery] Found {len(_unfin)} unfinished and {len(_ambig)} AMBIGUOUS_RESTART command(s) in journal (will NOT blindly replay)."
                    )
        except Exception:
            pass
        
        # Send initial boot notification if chat_id is known
        if chat_id:
            boot_msg = (
                f"🟢 *Armageddon Supreme Bot Remote Online!* 🟢\n"
                f"• Version: *{self.config.get('bot', {}).get('version', '15.2.0')}*\n"
                f"• Mode: *{'DRY RUN' if self.dry_run else 'LIVE MONEY'}*\n"
                f"• Auto-Betting: *{'ENABLED' if self.auto_bet_enabled else 'DISABLED'}*\n"
                f"• Chat ID: `{chat_id}`\n\n"
                f"Type `/help` to see list of remote control commands."
            )
            await self.send_telegram_alert(boot_msg, target_chat_id=chat_id, is_automatic=False, custom_token=token)
        
        consecutive_errors = 0
        while True:
            try:
                token, chat_id, enabled = self.get_primary_telegram_credentials()
                if not enabled or not token:
                    if isinstance(hb, dict):
                        hb["primary_polling"] = False
                    await asyncio.sleep(5.0)
                    continue
                if isinstance(hb, dict):
                    hb["primary_polling"] = True

                loop = asyncio.get_running_loop()
                updates = await loop.run_in_executor(
                    None, 
                    self._get_telegram_updates, 
                    token, 
                    offset
                )
                
                if updates and updates.get("ok"):
                    consecutive_errors = 0
                    if isinstance(hb, dict):
                        hb["primary_last_api_ok_ts"] = time.time()
                        hb["primary_last_error"] = None
                    pipeline, _ = self._ensure_telegram_pipeline()
                    batch_cmds = []
                    for update in (updates.get("result") or []):
                        offset = update["update_id"] + 1
                        if isinstance(hb, dict):
                            hb["primary_last_update_id"] = int(update["update_id"])
                        message = update.get("message")
                        if not message:
                            continue
                        
                        sender_chat = message.get("chat", {})
                        sender_id = str(sender_chat.get("id", "")).strip()
                        from_user = message.get("from", {})
                        from_id = str(from_user.get("id", "")).strip()
                        first_name = from_user.get("first_name", "User")
                        text = message.get("text", "").strip()
                        msg_date = message.get("date")

                        if not text:
                            continue
                        
                        admin_ids = (
                            self._resolve_primary_admin_ids(chat_id)
                            if hasattr(self, "_resolve_primary_admin_ids")
                            else []
                        )

                        # P0 FAIL-CLOSED: empty/malformed admin_ids MUST deny admin access!
                        is_admin = bool(admin_ids) and (
                            (sender_id and sender_id in admin_ids) or
                            (from_id and from_id in admin_ids)
                        )
                        if not admin_ids:
                            logger.error("🔒 [P0 FAIL-CLOSED] Primary Telegram admin_user_ids is empty/malformed — denying command.")

                        if is_admin:
                            if text.startswith("/"):
                                if pipeline is not None:
                                    batch_cmds.append(pipeline.build_incoming(
                                        update_id=update["update_id"],
                                        cmd_text=text,
                                        chat_id=sender_id,
                                        from_id=from_id,
                                        first_name=first_name,
                                        token=token,
                                        is_secondary=False,
                                        message_date=msg_date,
                                    ))
                                else:
                                    logger.info(f"📨 Executing Admin Telegram command '{text}' from {sender_id} ({first_name})")
                                    try:
                                        await self.process_telegram_command(text, sender_id, token, is_secondary=False)
                                    except Exception as cmd_err:
                                        logger.error(f"❌ Error processing Admin Telegram command '{text}': {cmd_err}")
                                        err_msg = f"❌ *Command Error:* Failed to execute `{text}`: `{cmd_err}`"
                                        await self.send_telegram_alert(err_msg, target_chat_id=sender_id, is_automatic=False, custom_token=token)
                        else:
                            # Check if secondary guest/observer access is enabled
                            sec_token, sec_chat, sec_enabled = self.get_secondary_telegram_credentials()
                            if sec_enabled:
                                sec_cfg = self.get_secondary_telegram_config()
                                open_reg = bool(sec_cfg.get("open_registration", False))
                                if not hasattr(self, "secondary_subscribers") or not self.secondary_subscribers:
                                    self.secondary_subscribers = self._load_secondary_subscribers()

                                is_guest = (
                                    (sender_id and sender_id in self.secondary_subscribers) or 
                                    (from_id and from_id in self.secondary_subscribers) or 
                                    (sec_chat and ((sender_id and sender_id == str(sec_chat)) or (from_id and from_id == str(sec_chat))))
                                )
                                if not is_guest and open_reg and sender_id:
                                    self.register_secondary_subscriber(sender_id)
                                    is_guest = True
                                    logger.info(f"👥 [Guest Auto-Registration] Auto-registered {first_name} ({sender_id}) as secondary observer.")

                                if is_guest and text.startswith("/"):
                                    if pipeline is not None:
                                        batch_cmds.append(pipeline.build_incoming(
                                            update_id=update["update_id"],
                                            cmd_text=text,
                                            chat_id=sender_id,
                                            from_id=from_id,
                                            first_name=first_name,
                                            token=token,
                                            is_secondary=True,
                                            message_date=msg_date,
                                        ))
                                    else:
                                        logger.info(f"📨 Executing Guest Telegram command '{text}' from {sender_id} ({first_name})")
                                        try:
                                            await self.process_telegram_command(text, sender_id, token, is_secondary=True)
                                        except Exception as cmd_err:
                                            logger.error(f"❌ Error processing Guest Telegram command '{text}': {cmd_err}")
                                            err_msg = f"❌ *Command Error:* Failed to execute `{text}`: `{cmd_err}`"
                                            await self.send_telegram_alert(err_msg, target_chat_id=sender_id, is_automatic=False, custom_token=token)
                                elif not is_guest:
                                    if pipeline is not None and getattr(pipeline, "journal", None) is not None:
                                        try:
                                            pipeline.journal.record_receipt(
                                                token=token, update_id=update["update_id"],
                                                chat_id=sender_id, from_id=from_id,
                                                command=text.split()[0].lower() if text else "",
                                                cmd_text=text, authorized=False, is_secondary=False,
                                                message_date=msg_date, result_summary="unauthorized_denied",
                                            )
                                        except Exception:
                                            pass
                                    logger.warning(f"🔒 Unauthorized access attempt from Chat ID: {sender_id} (From: {from_id}). Text: {text}")
                            else:
                                if pipeline is not None and getattr(pipeline, "journal", None) is not None:
                                    try:
                                        pipeline.journal.record_receipt(
                                            token=token, update_id=update["update_id"],
                                            chat_id=sender_id, from_id=from_id,
                                            command=text.split()[0].lower() if text else "",
                                            cmd_text=text, authorized=False, is_secondary=False,
                                            message_date=msg_date, result_summary="unauthorized_denied",
                                        )
                                    except Exception:
                                        pass
                                logger.warning(f"🔒 Unauthorized access attempt from Chat ID: {sender_id} (From: {from_id}). Text: {text}")

                    if batch_cmds and pipeline is not None:
                        await pipeline.submit_batch(batch_cmds)
                    elif pipeline is not None and getattr(pipeline, "journal", None) is not None and offset > 0:
                        try:
                            pipeline.journal.advance_offset(token, offset)
                        except Exception:
                            pass
                    await asyncio.sleep(0.25)
                    continue

                elif not updates or not updates.get("ok"):
                    desc = _redact_telegram_secret((updates or {}).get("description", "empty response"), token)
                    err_code = (updates or {}).get("error_code")
                    if isinstance(hb, dict):
                        hb["primary_last_error"] = f"code={err_code}: {desc[:160]}"
                    if "conflict" in desc.lower():
                        logger.warning(f"⚠️ Telegram conflict in polling loop: {desc}")
                        await asyncio.sleep(5.0)
                        continue
                    elif err_code in (401, 404):
                        consecutive_errors += 1
                        if consecutive_errors == 1 or consecutive_errors % 10 == 0:
                            logger.error(
                                f"❌ Telegram Bot Token rejected ({err_code}: {desc}). "
                                "Verify telegram.bot_token in config_enhanced.yaml (or TELEGRAM_BOT_TOKEN in .env) via @BotFather. Backing off 60s."
                            )
                        await asyncio.sleep(60.0)
                        continue
                    else:
                        consecutive_errors += 1
                        if consecutive_errors == 1 or consecutive_errors % 10 == 0:
                            logger.warning(
                                f"⚠️ Telegram polling error #{consecutive_errors} (code={err_code}, truststore={_TRUSTSTORE_ACTIVE}): {desc}"
                            )
                        if consecutive_errors >= 3:
                            await asyncio.sleep(min(30.0, 2.0 * consecutive_errors))
                            continue
                            
            except asyncio.CancelledError:
                logger.info("🛑 Primary Telegram Bot task cancelled.")
                break
            except Exception as e:
                logger.error(f"Error in Telegram polling loop: {_redact_telegram_secret(e, token)}")
                
            await asyncio.sleep(2.0)

    def _get_secondary_telegram_help_menu(self, allowed_cmds: List[str], sender_id: str = None, first_name: str = None) -> str:
        """Generates a tailored help menu for the secondary (guest) Telegram bot."""
        cmd_descriptions = {
            "/status": "Current detailed system telemetry, balance & round status",
            "/stats": "Real-time Aviator crash statistics, streaks, moving averages & RSI",
            "/summary": "Daily performance summary, win rates & historical net profit",
            "/forecast": "Profit accumulation roadmap & estimated time-to-target forecast",
            "/roadmap": "Capital growth roadmap across 2.5k -> 50k KES tiers",
            "/solvency": "Capital solvency, risk modeling & 64k survival audit",
            "/equity": "Bankroll equity, banked profit reserves & drawdown metrics",
            "/sl_advisor": "Dynamic stop-loss advisor & capital headroom audit",
            "/balance_audit": "Balance health, expected vs actual deltas & external flows",
            "/health": "Real-time system health, RAM footprint & database audit",
            "/dual_panel": "Dual-panel synchronized staking & reserve telemetry",
            "/help": "Show this guest access command menu",
            "/start": "Show guest access command menu"
        }

        user_greeting = f"👋 Hello, *{first_name}*!" if first_name else "🤖 *Armageddon Supreme Guest Monitor*"
        id_info = f" (Chat ID: `{sender_id}`)" if sender_id else ""

        menu_lines = [
            f"{user_greeting}",
            f"*Access Level:* 👁️ Authorized Observer / Read-Only Telemetry{id_info}",
            f"*Alert Feed:* 🟢 Subscribed to real-time winning bet alerts & milestones",
            "",
            "You have authorized access to view real-time system performance:",
        ]

        for cmd in allowed_cmds:
            desc = cmd_descriptions.get(cmd, "View system metrics")
            menu_lines.append(f"  • `{cmd}` - {desc}")

        menu_lines.extend([
            "",
            "🔒 *Administrative controls (/toggle, /stop, /set_*, /bypass, etc.) are restricted to the Primary Administrator.*"
        ])
        return "\n".join(menu_lines)

    async def run_secondary_telegram_bot(self):
        """
        Background loop to poll for updates from the Secondary Telegram Bot (Guest / Observer Access).
        Enforces strict whitelisting:
          - Only executes commands explicitly listed in 'secondary_telegram.allowed_commands'
          - Blocks all administrative/control commands (/toggle, /stop, /set_base_unit, etc.)
          - Responds exclusively through the secondary bot's token
          - Automatically registers guests who send /start or commands to deliver real-time winning alerts
        """
        await asyncio.sleep(6)  # Warm start wait
        
        token, chat_id, enabled = self.get_secondary_telegram_credentials()
        prim_token, _, prim_enabled = self.get_primary_telegram_credentials()

        if not enabled or not token or token.lower() in ("dummy", "placeholder", "none"):
            logger.info("ℹ️ Secondary Telegram Bot (Guest Access) is disabled or unconfigured.")
            return

        if prim_enabled and prim_token and token == prim_token:
            logger.info("ℹ️ Secondary Telegram Bot shares token with Primary Bot. Polling delegated to unified Primary loop to prevent 409 Conflict.")
            return

        # Proactively clear any active webhook on the secondary bot token to prevent 409 Conflict
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self._delete_telegram_webhook, token)

        if not hasattr(self, "secondary_subscribers") or not self.secondary_subscribers:
            self.secondary_subscribers = self._load_secondary_subscribers()

        sec_cfg = self.get_secondary_telegram_config()
        poll_int = float(sec_cfg.get("poll_interval", 2.0))
        open_reg = bool(sec_cfg.get("open_registration", False))
        allowed_cmds = [
            c.lower().strip() for c in sec_cfg.get(
                "allowed_commands", 
                ["/status", "/stats", "/summary", "/forecast", "/roadmap", "/help", "/start", "/forensic"]
            )
        ]

        logger.info(f"🤖 Starting Secondary Telegram Bot Service (Observers: {len(self.secondary_subscribers)}, Open Reg: {open_reg}, Allowed: {len(allowed_cmds)} commands)...")
        hb = self._tg_health_bucket() if hasattr(self, "_tg_health_bucket") else None
        offset = 0
        try:
            _init_pl, _ = self._ensure_telegram_pipeline() if hasattr(self, "_ensure_telegram_pipeline") else (None, None)
            if _init_pl is not None and getattr(_init_pl, "journal", None) is not None:
                offset = _init_pl.journal.get_offset(token)
        except Exception:
            pass

        # Send initial boot alert if system_status alert is permitted
        if self._should_forward_to_secondary("system_status", "Online"):
            boot_msg = (
                f"🟢 *Armageddon Supreme Guest Monitor Online* 🟢\n"
                f"• Access Level: *Observer / Read-Only Telemetry*\n"
                f"• Version: *{self.config.get('bot', {}).get('version', '15.2.0')}*\n"
                f"• Operating Mode: *{'DRY RUN (Virtual)' if self.dry_run else 'LIVE MONEY'}*\n"
                f"• Allowed Commands: `{', '.join(allowed_cmds)}`\n\n"
                f"Type `/help` to view available information commands."
            )
            recipients = set(self.secondary_subscribers)
            if chat_id:
                recipients.add(chat_id)
            for r_id in recipients:
                try:
                    data = {
                        "chat_id": str(r_id),
                        "text": boot_msg,
                        "parse_mode": "Markdown"
                    }
                    await async_telegram_request(token, "sendMessage", data)
                except Exception as b_err:
                    logger.debug(f"Secondary bot boot alert failed for {r_id}: {b_err}")

        sec_consecutive_errors = 0
        while True:
            try:
                # Re-check credentials in case of hot reload
                token, chat_id, enabled = self.get_secondary_telegram_credentials()
                if not enabled or not token:
                    if isinstance(hb, dict):
                        hb["secondary_polling"] = False
                    await asyncio.sleep(10.0)
                    continue
                if isinstance(hb, dict):
                    hb["secondary_polling"] = True

                sec_cfg = self.get_secondary_telegram_config()
                poll_int = float(sec_cfg.get("poll_interval", 2.0))
                open_reg = bool(sec_cfg.get("open_registration", False))
                allowed_cmds = [
                    c.lower().strip() for c in sec_cfg.get(
                        "allowed_commands", 
                        ["/status", "/stats", "/summary", "/forecast", "/roadmap", "/help", "/start", "/forensic"]
                    )
                ]

                loop = asyncio.get_running_loop()
                updates = await loop.run_in_executor(
                    None, 
                    self._get_telegram_updates, 
                    token, 
                    offset
                )

                if updates and updates.get("ok"):
                    sec_consecutive_errors = 0
                    if isinstance(hb, dict):
                        hb["secondary_last_api_ok_ts"] = time.time()
                        hb["secondary_last_error"] = None
                    pipeline, _ = self._ensure_telegram_pipeline()
                    sec_batch_cmds = []
                    for update in (updates.get("result") or []):
                        offset = update["update_id"] + 1
                        if isinstance(hb, dict):
                            hb["secondary_last_update_id"] = int(update["update_id"])
                        message = update.get("message")
                        if not message:
                            continue

                        sender_chat = message.get("chat", {})
                        sender_id = str(sender_chat.get("id", "")).strip()
                        from_user = message.get("from", {})
                        from_id = str(from_user.get("id", "")).strip()
                        first_name = from_user.get("first_name", "Friend")
                        text = message.get("text", "").strip()
                        msg_date = message.get("date")

                        if not hasattr(self, "secondary_subscribers") or not self.secondary_subscribers:
                            self.secondary_subscribers = self._load_secondary_subscribers()

                        # Check if user is known / authorized (never match empty sender/from IDs)
                        is_known = (
                            (sender_id and sender_id in self.secondary_subscribers) or 
                            (from_id and from_id in self.secondary_subscribers) or 
                            (chat_id and ((sender_id and sender_id == str(chat_id)) or (from_id and from_id == str(chat_id))))
                        )

                        if not is_known:
                            # P0 FIX: open_registration must be explicitly True; empty chat_id NEVER grants access!
                            if open_reg and sender_id:
                                self.register_secondary_subscriber(sender_id)
                                is_known = True
                                logger.info(f"👥 [Guest Auto-Registration] Auto-registered {first_name} (Chat ID: {sender_id}) as secondary observer.")
                            else:
                                if pipeline is not None and getattr(pipeline, "journal", None) is not None:
                                    try:
                                        pipeline.journal.record_receipt(
                                            token=token, update_id=update["update_id"],
                                            chat_id=sender_id, from_id=from_id,
                                            command=text.split()[0].lower() if text else "",
                                            cmd_text=text, authorized=False, is_secondary=True,
                                            message_date=msg_date, result_summary="closed_registration_denied",
                                        )
                                    except Exception:
                                        pass
                                logger.warning(f"🔒 Unauthorized access attempt to Secondary Bot from Chat ID: {sender_id} (From: {from_id}). Text: {text}")
                                try:
                                    unauth_msg = (
                                        "🔒 *Observer Access Restricted*\n\n"
                                        f"Hello *{first_name}*! This secondary telemetry bot is private.\n"
                                        f"• Your Telegram Chat ID: `{sender_id}`\n\n"
                                        "Please ask the bot owner/administrator to authorize your Chat ID."
                                    )
                                    await self.send_telegram_alert(unauth_msg, target_chat_id=sender_id, is_automatic=False, custom_token=token)
                                except Exception:
                                    pass
                                continue
                        else:
                            # Keep subscriber set current
                            if sender_id and sender_id not in self.secondary_subscribers:
                                self.register_secondary_subscriber(sender_id)

                        if text.startswith("/"):
                            cmd_raw = text.split()[0].lower().split("@")[0]
                            
                            # Check whitelist
                            if cmd_raw in allowed_cmds or (cmd_raw in ("/start", "/help") and "/help" in allowed_cmds):
                                if cmd_raw in ("/help", "/start"):
                                    help_text = self._get_secondary_telegram_help_menu(allowed_cmds, sender_id=sender_id, first_name=first_name)
                                    await self.send_telegram_alert(
                                        help_text, 
                                        target_chat_id=sender_id, 
                                        is_automatic=False, 
                                        custom_token=token
                                    )
                                elif pipeline is not None:
                                    sec_batch_cmds.append(pipeline.build_incoming(
                                        update_id=update["update_id"],
                                        cmd_text=text,
                                        chat_id=sender_id,
                                        from_id=from_id,
                                        first_name=first_name,
                                        token=token,
                                        is_secondary=True,
                                        message_date=msg_date,
                                    ))
                                else:
                                    logger.info(f"📨 Executing Secondary Telegram command '{text}' from {sender_id} ({first_name})")
                                    try:
                                        await self.process_telegram_command(
                                            cmd_text=text, 
                                            chat_id=sender_id, 
                                            token=token,
                                            is_secondary=True
                                        )
                                    except Exception as cmd_err:
                                        logger.error(f"❌ Error processing Secondary Telegram command '{text}': {cmd_err}")
                                        err_msg = f"❌ *Command Error:* Failed to execute `{text}`: `{cmd_err}`"
                                        await self.send_telegram_alert(
                                            err_msg, 
                                            target_chat_id=sender_id, 
                                            is_automatic=False, 
                                            custom_token=token
                                        )
                            else:
                                # Not allowed! Reject politely
                                reject_msg = (
                                    f"⛔ *Access Denied: Administrative Command Restricted* ⛔\n\n"
                                    f"You do not have permission to execute `{cmd_raw}`.\n"
                                    f"This secondary channel operates with **Guest / Read-Only** privileges.\n\n"
                                    f"📋 *Permitted Commands:*\n"
                                    f"  {', '.join([f'`{c}`' for c in allowed_cmds])}\n\n"
                                    f"💡 Type `/help` for the guest command menu."
                                )
                                await self.send_telegram_alert(
                                    reject_msg, 
                                    target_chat_id=sender_id, 
                                    is_automatic=False, 
                                    custom_token=token
                                )

                    if sec_batch_cmds and pipeline is not None:
                        await pipeline.submit_batch(sec_batch_cmds)

                elif not updates or not updates.get("ok"):
                    desc = _redact_telegram_secret((updates or {}).get("description", "empty response"), token)
                    err_code = (updates or {}).get("error_code")
                    if "conflict" in desc.lower():
                        logger.warning(f"⚠️ Secondary Telegram conflict in polling loop: {desc}")
                        await asyncio.sleep(5.0)
                        continue
                    elif err_code in (401, 404):
                        sec_consecutive_errors += 1
                        if sec_consecutive_errors == 1 or sec_consecutive_errors % 10 == 0:
                            logger.error(
                                f"❌ Secondary Telegram Bot Token rejected ({err_code}: {desc}). "
                                "Verify secondary_telegram.bot_token in config_enhanced.yaml (or SECONDARY_TELEGRAM_BOT_TOKEN in .env) via @BotFather. Backing off 60s."
                            )
                        await asyncio.sleep(60.0)
                        continue
                    else:
                        sec_consecutive_errors += 1
                        if sec_consecutive_errors == 1 or sec_consecutive_errors % 10 == 0:
                            logger.warning(
                                f"⚠️ Secondary Telegram polling error #{sec_consecutive_errors} (code={err_code}, truststore={_TRUSTSTORE_ACTIVE}): {desc}"
                            )
                        if sec_consecutive_errors >= 3:
                            await asyncio.sleep(min(30.0, 2.0 * sec_consecutive_errors))
                            continue

            except asyncio.CancelledError:
                logger.info("🛑 Secondary Telegram Bot task cancelled.")
                break
            except Exception as e:
                logger.error(f"Error in Secondary Telegram polling loop: {_redact_telegram_secret(e, token)}")

            await asyncio.sleep(poll_int)
 
    def get_stats_report_markdown(self) -> str:
        """
        Computes real-time statistical metrics based on game history (up to past 100 crashes).
        Includes:
          - Last 10 crash points
          - Current & longest cold / hot streaks in the past 100 crashes
          - Pre-hit and post-hit moving averages
          - RSI (14-period) & simple moving average
        """
        recent_list = list(self.engine.recent_crashes)
        if not recent_list:
            return "⚠️ *Stats Report:* No rounds recorded in memory yet."
        
        # Take the past 100 crashes
        subset = recent_list[-100:]
        
        # Last 10 crash points
        last_10 = recent_list[-10:]
        last_10_str = ", ".join([f"{v:.2f}x" for v in last_10])
        
        # Calculate streaks
        cold_streaks = []
        hot_streaks = []
        curr_cold = 0
        curr_hot = 0
        
        for val in subset:
            if val < 2.0:
                curr_cold += 1
                if curr_hot > 0:
                    hot_streaks.append(curr_hot)
                    curr_hot = 0
            else:
                curr_hot += 1
                if curr_cold > 0:
                    cold_streaks.append(curr_cold)
                    curr_cold = 0
                    
        # Add final in-progress streaks
        if curr_cold > 0:
            cold_streaks.append(curr_cold)
        if curr_hot > 0:
            hot_streaks.append(curr_hot)
            
        longest_cold = max(cold_streaks) if cold_streaks else 0
        longest_hot = max(hot_streaks) if hot_streaks else 0
        
        # Pre-hit (cold) and Post-hit (hot) moving averages
        cold_crashes = [c for c in subset if c < 2.0]
        hot_crashes = [c for c in subset if c >= 2.0]
        
        pre_hit_ma = sum(cold_crashes) / len(cold_crashes) if cold_crashes else 0.0
        post_hit_ma = sum(hot_crashes) / len(hot_crashes) if hot_crashes else 0.0
        
        # 14-period Moving Average
        ma_14_subset = subset[-14:]
        ma_14 = sum(ma_14_subset) / len(ma_14_subset) if ma_14_subset else 0.0
        
        # RSI (14-period)
        def calc_rsi(values, period=14):
            if len(values) < period + 1:
                return 50.0
            gains = []
            losses = []
            for i in range(len(values) - period, len(values)):
                diff = values[i] - values[i-1]
                if diff > 0:
                    gains.append(diff)
                    losses.append(0.0)
                else:
                    gains.append(0.0)
                    losses.append(abs(diff))
            avg_gain = sum(gains) / period
            avg_loss = sum(losses) / period
            if avg_loss == 0:
                return 100.0
            rs = avg_gain / avg_loss
            return 100.0 - (100.0 / (1.0 + rs))
            
        rsi_14 = calc_rsi(subset, 14)
        
        bal_str = f"*{self.current_balance:.2f} KES*" if self.current_balance is not None else "*N/A*"
        open_bal_str = f"_{self.opening_balance:.2f} KES_" if self.opening_balance is not None else "_N/A_"

        # Format report
        report = (
            f"📊 *AVIATOR LIVE GAME STATS (Past 100 Rounds)* 📊\n\n"
            f"💰 *Balance Status:*\n"
            f"  • Current Balance: {bal_str}\n"
            f"  • Opening Balance: {open_bal_str}\n\n"
            f"• *Last 10 Crashes:* `[{last_10_str}]`\n\n"
            f"📈 *Streak Analytics (Past 100):*\n"
            f"  • Current Cold Streak: *{self.engine.current_streak}* (Target T={self.engine.current_T})\n"
            f"  • Longest Cold Streak: *{longest_cold}* rounds\n"
            f"  • Current Hot Streak: *{self.engine.current_hot_streak}*\n"
            f"  • Longest Hot Streak: *{longest_hot}* rounds\n\n"
            f"🧠 *Moving Averages & Indicators:*\n"
            f"  • Pre-Hit (Cold < 2.0) MA: *{pre_hit_ma:.3f}x*\n"
            f"  • Post-Hit (Hot >= 2.0) MA: *{post_hit_ma:.3f}x*\n"
            f"  • 14-Round Moving Avg (SMA): *{ma_14:.3f}x*\n"
            f"  • 14-Round RSI Indicator: *{rsi_14:.1f}* "
            f"{'⚠️ OVERBOUGHT (>70)' if rsi_14 > 70 else '⚡ OVERSOLD (<30)' if rsi_14 < 30 else '🟢 NEUTRAL'}\n\n"
            f"🤖 *Bypass Status:* {'🟢 ACTIVE (Bypassing AGM limits)' if self.bypass_agm_signal else '🔴 INACTIVE (Safe Mode)'}"
        )
        return report




    # =========================================================================
    # SETTLEMENT GUARDRAIL — place/settle identity + balance-confirm-before-credit
    # Latency-tolerant: soft pending confirm, no freeze on single scrape lag.
    # =========================================================================
    def _sg_init(self) -> None:
        if getattr(self, "_sg_ready", False):
            return
        cfg = {}
        try:
            cfg = (self.config.get("settlement_guard") or {}) if isinstance(self.config, dict) else {}
        except Exception:
            cfg = {}
        self._sg_ready = True
        self._sg_enabled = bool(cfg.get("enabled", True))
        self._sg_stake_tol_abs = float(cfg.get("stake_tolerance_kes", 0.5) or 0.5)
        self._sg_stake_tol_pct = float(cfg.get("stake_tolerance_pct", 0.05) or 0.05)
        self._sg_bal_tol_abs = float(cfg.get("balance_tolerance_kes", 1.0) or 1.0)
        self._sg_bal_tol_pct = float(cfg.get("balance_tolerance_pct", 0.25) or 0.25)
        self._sg_confirm_rounds = int(cfg.get("credit_confirm_max_rounds", 3) or 3)
        self._sg_freeze_gap = float(cfg.get("freeze_gap_kes", 50.0) or 50.0)
        self._sg_freeze_after = int(cfg.get("freeze_after_unconfirmed", 3) or 3)
        self._sg_strict_dry = bool(cfg.get("strict_on_dry_run", False))
        self._sg_tickets = {}          # panel -> place ticket
        self._sg_pending_credits = []  # list of unconfirmed WIN credits
        self._sg_anomaly_log = []
        self._sg_identity_fails = 0
        self._sg_unconfirmed_count = 0
        self._sg_freeze_new = False
        self._sg_cumulative_gap = 0.0

    def _sg_balance_snapshot(self) -> float:
        try:
            if getattr(self, "dry_run", False):
                return float(getattr(self, "dry_run_balance", 0.0) or 0.0)
            for attr in ("current_balance", "authoritative_balance", "real_balance", "settled_balance"):
                v = getattr(self, attr, None)
                if v is not None:
                    try:
                        return float(v)
                    except Exception:
                        pass
        except Exception:
            pass
        return 0.0

    def sg_register_place(self, panel: str, stake: float, round_no: int = 0) -> None:
        """Call at physical/dry place time."""
        self._sg_init()
        if not self._sg_enabled:
            return
        try:
            stake = float(stake or 0.0)
        except Exception:
            stake = 0.0
        if stake <= 0:
            return
        panel = str(panel or "P1").upper()
        bal = self._sg_balance_snapshot()
        self._sg_tickets[panel] = {
            "place_stake": round(stake, 2),
            "placed_at_round": int(round_no or 0),
            "balance_at_place": bal,
            # Prefer post-debit snapshot when place message already reflects debit
            "balance_post_place": bal,
        }
        logger.info(
            f"🛡️ [SG] PLACE registered panel={panel} stake={stake:.2f} bal={bal:.2f} round={round_no}"
        )

    def sg_validate_settle(
        self,
        panel: str,
        settle_stake: float,
        won: bool,
        crash_val: float,
        round_no: int = 0,
    ) -> dict:
        """
        Validate place/settle identity and (on live WIN) schedule/check balance credit.
        Returns dict:
          ok: bool — if False, do not book claimed profit (use adjusted stake / hold credit)
          accounting_stake: float — stake to use for P/L
          flags: list[str]
          credit_status: CONFIRMED | PENDING | FAILED | N/A | SKIPPED
        """
        self._sg_init()
        panel = str(panel or "P1").upper()
        try:
            settle_stake = float(settle_stake or 0.0)
        except Exception:
            settle_stake = 0.0
        flags = []
        ticket = self._sg_tickets.pop(panel, None)
        place_stake = float(ticket["place_stake"]) if ticket else settle_stake
        accounting_stake = settle_stake if settle_stake > 0 else place_stake

        # --- Identity check ---
        if ticket and place_stake > 0 and settle_stake > 0:
            tol = max(self._sg_stake_tol_abs, abs(place_stake) * self._sg_stake_tol_pct)
            if abs(settle_stake - place_stake) > tol:
                flags.append(
                    f"STAKE_IDENTITY_FAIL place={place_stake:.2f} settle={settle_stake:.2f} tol={tol:.2f}"
                )
                self._sg_identity_fails += 1
                # Prefer place_stake for accounting (what was intended at click)
                accounting_stake = place_stake
                try:
                    asyncio.create_task(self.send_telegram_alert(
                        f"🛡️ *SETTLEMENT GUARD — STAKE IDENTITY*\n"
                        f"• Panel: `{panel}` Round: `#{round_no}`\n"
                        f"• Place stake: `{place_stake:.2f}` vs Settle: `{settle_stake:.2f}`\n"
                        f"• Action: Accounting with place stake; profit not inflated.\n"
                        f"• Crash: `{float(crash_val):.2f}x` won={won}",
                        alert_type="settlement_guard",
                    ))
                except Exception:
                    pass

        credit_status = "N/A"
        ok = True
        is_live = not bool(getattr(self, "dry_run", False))
        strict = is_live or self._sg_strict_dry

        # --- Balance confirm (live WIN only; latency-tolerant pending) ---
        if won and strict and accounting_stake > 0:
            bal_now = self._sg_balance_snapshot()
            bal_ref = float(ticket["balance_post_place"]) if ticket else bal_now
            # Expected: net +stake from post-place (2x payout minus stake already out)
            # Also accept +2*stake if balance_at_place was pre-debit
            expected_net = accounting_stake
            expected_gross = 2.0 * accounting_stake
            tol_b = max(self._sg_bal_tol_abs, accounting_stake * self._sg_bal_tol_pct)
            delta = bal_now - bal_ref
            # Pre-debit reference path
            delta_pre = bal_now - float(ticket.get("balance_at_place", bal_ref) if ticket else bal_ref)

            confirmed = (
                abs(delta - expected_net) <= tol_b
                or abs(delta - expected_gross) <= tol_b
                or abs(delta_pre - expected_net) <= tol_b
                or abs(delta_pre - expected_gross) <= tol_b
                or delta >= expected_net - tol_b  # balance rose at least ~net
            )
            # Dry virtual ledger may already include delta — treat as confirmed when dry_run and not strict
            if not is_live and not self._sg_strict_dry:
                confirmed = True
                credit_status = "SKIPPED"
            elif confirmed:
                credit_status = "CONFIRMED"
            else:
                # Latency path: do not hard-fail; pending confirmation
                credit_status = "PENDING"
                flags.append(
                    f"WIN_CREDIT_PENDING expected~+{expected_net:.2f} delta={delta:.2f} bal={bal_now:.2f}"
                )
                self._sg_pending_credits.append({
                    "panel": panel,
                    "round": int(round_no or 0),
                    "stake": accounting_stake,
                    "expected_net": expected_net,
                    "bal_ref": bal_ref,
                    "remaining_rounds": int(self._sg_confirm_rounds),
                    "booked": True,  # sequence continues; we verify after
                })
                self._sg_unconfirmed_count += 1
                try:
                    asyncio.create_task(self.send_telegram_alert(
                        f"🛡️ *SETTLEMENT GUARD — CREDIT PENDING*\n"
                        f"• Panel: `{panel}` Round: `#{round_no}`\n"
                        f"• Stake: `{accounting_stake:.2f}` Crash: `{float(crash_val):.2f}x`\n"
                        f"• Balance Δ: `{delta:.2f}` (expect ~+{expected_net:.2f})\n"
                        f"• Status: Soft-pending ({self._sg_confirm_rounds} rounds). "
                        f"Not freezing — possible scrape latency.",
                        alert_type="settlement_guard",
                    ))
                except Exception:
                    pass

        # Age pending credits each settle call
        self._sg_poll_pending_credits(int(round_no or 0))

        if flags:
            self._sg_anomaly_log.append({
                "round": int(round_no or 0),
                "panel": panel,
                "won": won,
                "flags": list(flags),
                "place": place_stake,
                "settle": settle_stake,
                "accounting_stake": accounting_stake,
                "credit_status": credit_status,
            })
            # Cap log
            if len(self._sg_anomaly_log) > 200:
                self._sg_anomaly_log = self._sg_anomaly_log[-200:]

        return {
            "ok": ok,
            "accounting_stake": float(accounting_stake),
            "flags": flags,
            "credit_status": credit_status,
            "freeze_new": bool(self._sg_freeze_new),
        }

    def _sg_poll_pending_credits(self, round_no: int = 0) -> None:
        """Resolve or expire pending WIN credit confirmations (latency window)."""
        self._sg_init()
        if not self._sg_pending_credits:
            return
        bal_now = self._sg_balance_snapshot()
        still = []
        for p in self._sg_pending_credits:
            exp = float(p.get("expected_net") or 0.0)
            ref = float(p.get("bal_ref") or 0.0)
            tol_b = max(self._sg_bal_tol_abs, abs(exp) * self._sg_bal_tol_pct)
            delta = bal_now - ref
            if delta >= exp - tol_b:
                logger.info(
                    f"🛡️ [SG] CREDIT CONFIRMED panel={p.get('panel')} round={p.get('round')} "
                    f"delta={delta:.2f} expected={exp:.2f}"
                )
                self._sg_unconfirmed_count = max(0, self._sg_unconfirmed_count - 1)
                continue
            p["remaining_rounds"] = int(p.get("remaining_rounds", 1)) - 1
            if p["remaining_rounds"] > 0:
                still.append(p)
                continue
            # Expired — real anomaly
            gap = max(0.0, exp - delta)
            self._sg_cumulative_gap = round(self._sg_cumulative_gap + gap, 2)
            flags = f"WIN_CREDIT_FAILED panel={p.get('panel')} round={p.get('round')} stake={p.get('stake')} gap={gap:.2f}"
            logger.error(f"🛡️ [SG] {flags}")
            try:
                asyncio.create_task(self.send_telegram_alert(
                    f"🚨 *SETTLEMENT GUARD — CREDIT NOT CONFIRMED*\n"
                    f"• Panel: `{p.get('panel')}` Round: `#{p.get('round')}`\n"
                    f"• Stake: `{p.get('stake')}` expected +`{exp:.2f}`\n"
                    f"• Observed Δ from ref: `{delta:.2f}`\n"
                    f"• Cumulative unconfirmed gap: `{self._sg_cumulative_gap:.2f}` KES\n"
                    f"• Action: Flagged. New-sequence freeze if gap exceeds threshold.",
                    alert_type="settlement_guard",
                ))
            except Exception:
                pass
            self._sg_anomaly_log.append({
                "round": p.get("round"),
                "panel": p.get("panel"),
                "flags": [flags],
                "credit_status": "FAILED",
            })
            if (
                self._sg_cumulative_gap >= self._sg_freeze_gap
                or self._sg_unconfirmed_count >= self._sg_freeze_after
            ):
                self._sg_freeze_new = True
                try:
                    asyncio.create_task(self.send_telegram_alert(
                        f"🛑 *SETTLEMENT GUARD — NEW BETS FROZEN*\n"
                        f"• Unconfirmed gap `{self._sg_cumulative_gap:.2f}` ≥ `{self._sg_freeze_gap:.2f}` "
                        f"or fails ≥ {self._sg_freeze_after}\n"
                        f"• Active martingale sequences are NOT aborted.\n"
                        f"• Use `/sg_clear` after reconciling bank vs bot ledger.",
                        alert_type="settlement_guard",
                    ))
                except Exception:
                    pass
        self._sg_pending_credits = still

    def sg_blocks_new_sequence(self) -> bool:
        self._sg_init()
        return bool(self._sg_enabled and self._sg_freeze_new)

    def sg_clear_freeze(self) -> str:
        self._sg_init()
        self._sg_freeze_new = False
        self._sg_cumulative_gap = 0.0
        self._sg_unconfirmed_count = 0
        self._sg_pending_credits = []
        return "🛡️ Settlement guard freeze cleared. Pending credits reset."

    def sg_status_report(self) -> str:
        self._sg_init()
        mode = "DRY" if getattr(self, "dry_run", False) else "LIVE"
        bal = self._sg_balance_snapshot()
        tickets = self._sg_tickets or {}
        ticket_lines = []
        for pan, tk in tickets.items():
            ticket_lines.append(
                f"  • `{pan}` stake=`{tk.get('place_stake')}` "
                f"round=`{tk.get('placed_at_round')}` bal@place=`{tk.get('balance_at_place')}`"
            )
        pending = self._sg_pending_credits or []
        pend_lines = []
        for p in pending[:5]:
            pend_lines.append(
                f"  • `{p.get('panel')}` r#`{p.get('round')}` stake=`{p.get('stake')}` "
                f"left=`{p.get('remaining_rounds')}`r expect=+`{p.get('expected_net')}`"
            )
        recent = (self._sg_anomaly_log or [])[-5:]
        recent_lines = []
        for a in recent:
            recent_lines.append(
                f"  • r#`{a.get('round')}` `{a.get('panel')}` "
                f"{', '.join(a.get('flags') or [str(a.get('credit_status') or '')])}"
            )
        lines = [
            "🛡️ *SETTLEMENT GUARD STATUS*",
            "",
            f"• *Enabled:* `{self._sg_enabled}`",
            f"• *Mode:* `{mode}`",
            f"• *Ledger snapshot:* `{bal:.2f}` KES",
            f"• *Freeze new sequences:* `{'YES 🛑' if self._sg_freeze_new else 'NO 🟢'}`",
            f"• *Identity fails (session):* `{self._sg_identity_fails}`",
            f"• *Unconfirmed count:* `{self._sg_unconfirmed_count}`",
            f"• *Cumulative gap:* `{self._sg_cumulative_gap:.2f}` KES "
            f"(freeze≥`{self._sg_freeze_gap:.2f}`)",
            f"• *Stake tol:* `{self._sg_stake_tol_abs}` KES / `{int(self._sg_stake_tol_pct * 100)}%`",
            f"• *Credit pending window:* `{self._sg_confirm_rounds}` rounds",
            "",
            f"*Open place tickets:* `{len(tickets)}`",
        ]
        lines.extend(ticket_lines if ticket_lines else ["  • none"])
        lines.append("")
        lines.append(f"*Pending credit confirms:* `{len(pending)}`")
        lines.extend(pend_lines if pend_lines else ["  • none"])
        lines.append("")
        lines.append("*Recent flags:*")
        lines.extend(recent_lines if recent_lines else ["  • none"])
        lines.append("")
        lines.append("_Commands: `/sg_status` · `/sg_clear` (unfreeze after bank reconcile)_")
        return "\n".join(lines)

    def run_forensic_audit_report(self, hist_max: int = 15) -> str:
        """
        Telegram /forensic — cold-depth & loss-coverage audit.
        Fully self-contained (no hard dependency on forensic_loss_audit import path).
        Always returns a user-visible string; never raises to the command loop.
        """
        try:
            from pathlib import Path as _Path
            import json as _json
            from datetime import datetime, timezone

            hist_max = int(max(8, min(30, int(hist_max or 15))))

            # Resolve project root / data dir
            root = _Path(getattr(self, "project_root", None) or _Path.cwd())
            try:
                data_dir = _Path(str(self.config.get("data_dir", "round_data") or "round_data"))
            except Exception:
                data_dir = _Path("round_data")
            if not data_dir.is_absolute():
                data_dir = root / data_dir

            candidates = [
                data_dir / "all_rounds.jsonl",
                data_dir / "rounds.jsonl",
                root / "round_data" / "all_rounds.jsonl",
                root / "round_data" / "rounds.jsonl",
                root / "rounds.json",
                data_dir / "rounds.json",
            ]
            # Also scan data_dir for any *.jsonl with "round" in name
            try:
                if data_dir.is_dir():
                    for p in sorted(data_dir.glob("*.jsonl"))[:12]:
                        if p not in candidates:
                            candidates.append(p)
            except Exception:
                pass

            mults = []
            sources_used = []
            for p in candidates:
                try:
                    if not p.exists() or not p.is_file():
                        continue
                    if p.suffix == ".jsonl":
                        n_before = len(mults)
                        with p.open("r", encoding="utf-8", errors="replace") as f:
                            for line in f:
                                line = line.strip()
                                if not line:
                                    continue
                                try:
                                    o = _json.loads(line)
                                except Exception:
                                    continue
                                m = o.get("multiplier", o.get("crash", o.get("crash_multiplier", o.get("bust"))))
                                if m is None:
                                    continue
                                try:
                                    mf = float(m)
                                except Exception:
                                    continue
                                if mf >= 1.0:
                                    mults.append(mf)
                        if len(mults) > n_before:
                            sources_used.append(p.name)
                    elif p.suffix == ".json":
                        raw = _json.loads(p.read_text(encoding="utf-8", errors="replace"))
                        items = raw if isinstance(raw, list) else raw.get("rounds", []) if isinstance(raw, dict) else []
                        n_before = len(mults)
                        for o in items:
                            if not isinstance(o, dict):
                                continue
                            m = o.get("multiplier", o.get("crash", o.get("crash_multiplier")))
                            if m is None:
                                continue
                            try:
                                mf = float(m)
                            except Exception:
                                continue
                            if mf >= 1.0:
                                mults.append(mf)
                        if len(mults) > n_before:
                            sources_used.append(p.name)
                except Exception:
                    continue

            # Fallback: in-memory engine crash history
            if not mults:
                eng = getattr(self, "engine", None)
                for attr in ("crash_history", "recent_crashes", "multipliers", "round_history"):
                    hist = getattr(eng, attr, None) if eng else None
                    if not hist:
                        hist = getattr(self, attr, None)
                    if not hist:
                        continue
                    try:
                        for x in list(hist)[-5000:]:
                            if isinstance(x, (int, float)):
                                if float(x) >= 1.0:
                                    mults.append(float(x))
                            elif isinstance(x, dict):
                                m = x.get("multiplier", x.get("crash"))
                                if m is not None and float(m) >= 1.0:
                                    mults.append(float(m))
                        if mults:
                            sources_used.append(f"memory:{attr}")
                            break
                    except Exception:
                        continue

            # Cold runs (< 2.00x)
            runs = []
            i, n = 0, len(mults)
            while i < n:
                if mults[i] < 2.0:
                    j = i
                    while j < n and mults[j] < 2.0:
                        j += 1
                    runs.append({
                        "start_idx": i,
                        "end_idx": j - 1,
                        "length": j - i,
                        "break_mult": mults[j] if j < n else None,
                    })
                    i = j
                else:
                    i += 1
            runs_sorted = sorted(runs, key=lambda r: -r["length"])
            max_cold = int(runs_sorted[0]["length"]) if runs_sorted else 0
            gt_hist = sum(1 for r in runs if r["length"] > hist_max)
            ge13 = sum(1 for r in runs if r["length"] >= 13)
            ge10 = sum(1 for r in runs if r["length"] >= 10)

            eng = getattr(self, "engine", None)
            cur_T = 5
            cur_M = 10
            active = False
            step = 0
            if eng is not None:
                try:
                    cur_T = int(getattr(eng, "current_T", getattr(eng, "base_T", 5)) or 5)
                    cur_M = int(getattr(eng, "current_M", getattr(eng, "base_M", 10)) or 10)
                    active = bool(getattr(eng, "active_bet_sequence", False))
                    step = int(getattr(eng, "martingale_step", 0) or 0)
                except Exception:
                    pass

            loss_steps_need = max(0, max_cold - cur_T + 1) if max_cold else 0
            cover_ok = (loss_steps_need <= cur_M) if max_cold else True

            top_lines = []
            for r in runs_sorted[:5]:
                bm = r.get("break_mult")
                try:
                    bm_s = f"{float(bm):.2f}x" if bm is not None else "n/a"
                except Exception:
                    bm_s = "n/a"
                top_lines.append(
                    f"  • len=`{r['length']}`  idx=[{r['start_idx']},{r['end_idx']}]  break={bm_s}"
                )
            top_block = "\n".join(top_lines) if top_lines else "  • No cold runs in loaded history."

            # Balance snapshot
            dry = bool(getattr(self, "dry_run", False))
            try:
                if dry:
                    bal = float(getattr(self, "dry_run_balance", 0.0) or 0.0)
                else:
                    bal = float(getattr(self, "current_balance", 0.0) or 0.0)
            except Exception:
                bal = 0.0
            try:
                peak = float(getattr(self, "peak_balance", bal) or bal)
            except Exception:
                peak = bal
            dd = ((peak - bal) / peak * 100.0) if peak > 1e-9 else 0.0

            sources = ", ".join(sources_used[:4]) if sources_used else "none found"
            status_icon = "🟢" if cover_ok and max_cold <= hist_max else ("🟡" if cover_ok else "🔴")
            mode = "DRY" if dry else "LIVE"

            # Coverage table for T=4/5/6
            cov_lines = []
            for T_try in (4, 5, 6):
                need = max(0, max_cold - T_try + 1) if max_cold else 0
                ok = need <= cur_M
                cov_lines.append(
                    f"  • T={T_try}: need_M≥`{need}`  "
                    f"{'OK' if ok else 'SHORT'} vs live M=`{cur_M}`"
                )
            cov_block = "\n".join(cov_lines)

            msg = (
                f"🔬 *FORENSIC COLD / LOSS AUDIT* 🔬\n\n"
                f"• *Rounds loaded:* `{len(mults)}`\n"
                f"• *Sources:* `{sources}`\n"
                f"• *Max cold <2.00x:* `{max_cold}` (hist_max=`{hist_max}`)\n"
                f"• *Runs > hist_max:* `{gt_hist}` | *≥10:* `{ge10}` | *≥13:* `{ge13}`\n\n"
                f"📐 *Live coverage:*\n"
                f"  • T=`{cur_T}` M=`{cur_M}` active=`{active}` step=`{step}`\n"
                f"  • Loss-steps on max cold: `{loss_steps_need}`\n"
                f"  • Ladder: {status_icon} `{'OK' if cover_ok else 'INSUFFICIENT M'}`\n"
                f"{cov_block}\n\n"
                f"🏦 *Session:* bal=`{bal:.2f}` peak=`{peak:.2f}` dd=`{dd:.1f}%` mode=`{mode}`\n\n"
                f"📊 *Top cold runs:*\n{top_block}\n\n"
                f"_Tip: place round_data/all_rounds.jsonl next to the bot for full history._"
            )

            # Sidecar JSON (best-effort)
            try:
                out_dir = root / "analysis_report"
                out_dir.mkdir(parents=True, exist_ok=True)
                payload = {
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "rounds": len(mults),
                    "sources": sources_used,
                    "max_cold": max_cold,
                    "hist_max": hist_max,
                    "gt_hist": gt_hist,
                    "ge10": ge10,
                    "ge13": ge13,
                    "cur_T": cur_T,
                    "cur_M": cur_M,
                    "active": active,
                    "step": step,
                    "loss_steps_need": loss_steps_need,
                    "cover_ok": cover_ok,
                    "top5": runs_sorted[:5],
                    "balance": bal,
                    "peak": peak,
                    "drawdown_pct": round(dd, 3),
                    "mode": mode,
                }
                (out_dir / "forensic_telegram_last.json").write_text(
                    _json.dumps(payload, indent=2), encoding="utf-8"
                )
            except Exception:
                pass

            return msg
        except Exception as e:
            return (
                f"❌ *Forensic audit failed:* `{type(e).__name__}: {e}`\n"
                f"Ensure `round_data` is readable and try `/forensic` again."
            )


    async def process_telegram_command(self, cmd_text: str, chat_id: str, token: str, is_secondary: bool = False):
        parts = cmd_text.split()
        command = parts[0].lower().split("@")[0]
        args = parts[1:]
        
        response_text = ""

        # Enforce strict secondary / guest bot command restrictions
        if is_secondary:
            sec_cfg = self.get_secondary_telegram_config()
            allowed_cmds = [
                c.lower().strip() for c in sec_cfg.get(
                    "allowed_commands", 
                    ["/status", "/stats", "/summary", "/forecast", "/roadmap", "/solvency", "/equity", "/help", "/start", "/forensic", "/sg_status"]
                )
            ]
            if command not in allowed_cmds:
                reject_msg = (
                    f"⛔ *Access Denied: Command Restricted* ⛔\n\n"
                    f"You do not have authorization to execute `{command}`.\n"
                    f"This bot operates in **Guest / Read-Only** mode with limited privileges.\n\n"
                    f"📋 *Permitted Commands:*\n"
                    f"  {', '.join([f'`{c}`' for c in allowed_cmds])}\n\n"
                    f"💡 Send `/help` to see the observer menu."
                )
                await self.send_telegram_alert(reject_msg, target_chat_id=chat_id, is_automatic=False, custom_token=token)
                return reject_msg
            
            # If guest runs /help or /start, return customized guest menu
            if command in ("/help", "/start"):
                response_text = self._get_secondary_telegram_help_menu(allowed_cmds)
                await self.send_telegram_alert(response_text, target_chat_id=chat_id, is_automatic=False, custom_token=token)
                return response_text
        
        # Autonomous Adaptive Risk Governor commands
        gov_cmds = ("/gov", "/posture", "/risk", "/metrics", "/next_cold", "/next_hot", "/warm", "/session", "/transitions", "/gateway", "/csg", "/hsg")
        if command in gov_cmds:
            if hasattr(self, "governor") and self.governor:
                try:
                    from telegram_governor_handlers import handle_governor_command
                    gov_res = handle_governor_command(command, args, self.governor)
                    if gov_res:
                        await self.send_telegram_alert(gov_res, target_chat_id=chat_id, is_automatic=False, custom_token=token)
                        return gov_res
                except Exception as g_err:
                    err_msg = f"❌ *Governor Command Error:* `{g_err}`"
                    await self.send_telegram_alert(err_msg, target_chat_id=chat_id, is_automatic=False, custom_token=token)
                    return err_msg

        # Dedicated Turbo Boost command lane hook (EXPRESS priority, zero queue wait behind normal traffic)
        if command.startswith("/turbo") or command == "/boost":
            turbo_handler = getattr(self, "_turbo_command_handler", None)
            if callable(turbo_handler):
                try:
                    t_res = turbo_handler(command, args, chat_id, token)
                    if asyncio.iscoroutine(t_res):
                        t_res = await t_res
                    if t_res:
                        await self.send_telegram_alert(
                            str(t_res), target_chat_id=chat_id, is_automatic=False,
                            custom_token=token, alert_type="turbo",
                        )
                        return str(t_res)
                except Exception as t_err:
                    err_msg = f"❌ *Turbo Command Error:* `{t_err}`"
                    await self.send_telegram_alert(
                        err_msg, target_chat_id=chat_id, is_automatic=False,
                        custom_token=token, alert_type="turbo_abort",
                    )
                    return err_msg
            pl_status = self.get_telegram_pipeline_status()
            cmd_st = pl_status.get("commands", {})
            ob_st = pl_status.get("outbound", {})
            sub = args[0].lower() if args else ""
            if command in ("/turbo_off", "/turbo_abort", "/turbo_exit", "/turbo_halt") or sub in ("off", "abort", "exit", "stop", "halt"):
                pl = getattr(self, "_tg_pipeline", None)
                if pl is not None:
                    pl.turbo_abort_epoch += 1
                msg = (
                    "🛑 *TURBO PRIORITY ABORT ACKNOWLEDGED*\n\n"
                    "• Priority lane: `EXPRESS (zero-wait)`\n"
                    "• Queued turbo actions invalidated immediately.\n"
                    "• Note: Dedicated Turbo Mode handler is not yet attached; baseline engine remains untouched."
                )
            else:
                msg = (
                    "⚡ *TURBO BOOST DEDICATED PIPELINE — READY*\n\n"
                    f"• Lane Active: `{'YES' if cmd_st.get('running') else 'NO'}` (`TURBO_PRIORITY`, TTL=`20s`)\n"
                    f"• Turbo Queue Depth: `{cmd_st.get('queue_depths', {}).get('TURBO_PRIORITY', 0)}`\n"
                    f"• Outbound Express Queue: `{ob_st.get('queue_depths', {}).get('EXPRESS', 0)}`\n"
                    f"• Abort Epoch: `{cmd_st.get('turbo_abort_epoch', 0)}` | Safety Epoch: `{cmd_st.get('safety_halt_epoch', 0)}`\n"
                    "• Hook: Use `register_turbo_command_handler()` when activating Turbo Mode controls."
                )
            await self.send_telegram_alert(
                msg, target_chat_id=chat_id, is_automatic=False,
                custom_token=token, alert_type="turbo",
            )
            return msg

        if command in ("/help", "/start"):
            response_text = (
                f"🤖 *Armageddon Supreme Remote Command Menu* 🤖\n\n"
                f"🛡️ *Adaptive Risk Governor (v3 CSG/HSG) Commands:*\n"
                f"  • `/posture` - View current risk posture (DEFENSIVE/AGGRESSIVE/BASELINE)\n"
                f"  • `/risk` - View tri-window cold/hot risk composite scores\n"
                f"  • `/metrics` - Raw rolling statistics across 100/500/5000 windows\n"
                f"  • `/next_cold` - Geometric arrival forecasts for cold streaks (Class 8+, 10+, 13+)\n"
                f"  • `/next_hot` - Arrival forecasts for consecutive hot multipliers (2x, 5x)\n"
                f"  • `/warm` - Warm-start calibration and anchor status\n"
                f"  • `/session` - Session loss acceleration & consecutive sequence counter\n"
                f"  • `/transitions` - Recent posture & gate transitions log\n"
                f"  • `/gateway reset` - Reset all governor gates to cold start\n"
                f"  • `/gov set <param> <val>` - Configure governor thresholds\n\n"
                f"⚙️ *System & Operating Mode Commands:*\n"
                f"  • `/help` - Show this full command menu\n"
                f"  • `/status` - Current detailed system state & telemetry\n"
                f"  • `/sg_status` - Settlement guard status\n  • `/sg_clear` - Clear SG freeze after reconcile\n  • `/forensic [hist_max]` - Cold-depth / loss forensic audit (rounds DB)\n"

                f"  • `/solvency` - Capital Solvency, Risk Modeling & 64k Cold Streak Survival Audit\n"
                f"  • `/equity` - Bankroll equity, banked profit reserves & drawdown telemetry\n"
                f"  • `/sl_advisor` - Dynamic Stop-Loss Auto-Setting Advisor & solvency audit\n"
                f"  • `/balance_audit` - Audit balance health, expected vs actual deltas & external flows\n"
                f"  • `/health` - Real-time system health, RAM footprint & database audit\n"
                f"  • `/toggle` - Turn Automated Betting ON or OFF\n"
                f"  • `/dryrun [on/off]` - Switch between DRY RUN (Virtual) and LIVE modes\n"
                f"  • `/set_dry_balance <value>` - Set virtual demo balance (e.g. 1000 KES)\n"
                f"  • `/reset_dry_balance` - Reset virtual demo balance to configured baseline\n"
                f"  • `/reload` - Force-reload browser and verify stream live status\n"
                f"  • `/run` - Resume full scraper, health audit, and auto betting\n"
                f"  • `/stop` - Stop scraper stream scans and disable auto betting\n"
                f"  • `/sleep` - Enter low-power standby (suspend scans, disable betting, silence alerts)\n"
                f"  • `/scrape_only` - Scraping statistics only (no physical bet placement)\n\n"
                f"🎛️ *Panel & Recovery Control Commands:*\n"
                f"  • `/recovery [on/off]` - Turn secondary bet loss recovery ON or OFF\n"
                f"  • `/test_recovery [amount|clear]` - Test simulation mode for intelligent loss recovery\n"
                f"  • `/panel1 [on/off]` - Turn Panel #1 (Primary) betting ON or OFF\n"
                f"  • `/panel2 [on/off]` - Turn Panel #2 (Secondary) betting ON or OFF\n"
                f"  • `/sec_force [on/off]` - Force-override secondary panel gates (cooldown & requalification)\n"
                f"  • `/block_panel <1|2|both>` - Block betting on Panel 1, Panel 2, or both\n"
                f"  • `/unblock_panel <1|2|both>` - Unblock betting on Panel 1, Panel 2, or both\n"
                f"  • `/set_sec_target <3x|5x|auto>` - Dynamic range target (e.g. 3x evaluates 1.5x-3.0x)\n"
                f"  • `/set_sec_range <min> <max>` - Custom min and max bounds (e.g. 1.5 3.0)\n\n"
                f"🚀 *Compounding & Capital Doubling Commands:*\n"
                f"  • `/stake_scaling [on/off]` - Toggle automatic stake doubling upon balance tripling\n"
                f"  • `/set_max_scaled_stake <value>` - Set maximum allowed starting stake cap (e.g. 50.0 KES)\n"
                f"  • `/reset_growth` - Reset tripling step counter and re-anchor growth to current balance\n\n"
                f"📊 *Dual-Panel & Analytical Commands:*\n"
                f"  • `/dual_panel` - Dual-panel synchronized staking & reserve audit\n"
                f"  • `/set_bare_min <value>` - Set bare minimum balance required (e.g. 100.0 KES)\n"
                f"  • `/set_sec_reserve <rounds>` - Set secondary reserve rounds (e.g. 10)\n"
                f"  • `/set_base_unit <value>` - Set primary base capital unit (e.g. 64.0 KES)\n"
                f"  • `/stats` - Real-time statistics, streaks, pre/post MAs & RSI\n"
                f"  • `/summary` - Daily performance summary from SQLite DB\n"
                f"  • `/forecast` - Profit Accumulation Roadmap & Time-to-Target Forecast across capital tiers\n"
                f"  • `/report_pdf` - Generate and upload comprehensive PDF forensic backtest report\n"
                f"  • `/bypass [on/off]` - Toggle or set AGM signal safety bypass\n"
                f"  • `/lock [on/off]` - Lock dynamic T/M adjuster to hold base T and M fixed\n"
                f"  • `/nro [on/off]` - Toggle or set Neural Optimizer adjustments (T and M)\n"
                f"  • `/set_t <value>` - Configure the base streak threshold T\n"
                f"  • `/set_m <value>` - Configure Martingale depth limit M\n"
                f"  • `/set_stake <value>` - Set AGM base stake wager in KES\n"
                f"  • `/set_min_stake <value>` - Set platform minimum stake floor (e.g. 1.0 KES)\n"
                f"  • `/set_mem_limit <mb>` - Set RAM ceiling in MB before edge-weighted browser recycle\n"
                f"  • `/set_limits <profit> <stop_loss>` - Set session profit and stop-loss targets in KES\n"
                f"  • `/set_profit <value>` - Set session profit target in KES\n"
                f"  • `/set_stop_loss <value>` - Set session stop-loss limit in KES\n"
                f"  • `/set_retain <pct>` - Set profit retention fraction banked on target hit (e.g. 50%)\n"
                f"  • `/auto_roll [on/off]` - Toggle automatic recalibration after banking profit\n"
                f"  • `/lock_session` - Manually lock betting session and bank realized profits\n"
                f"  • `/master_reset [balance]` - 🛡️ Master Reset to Bulletproof defaults (2500 KES bankroll, 1-2 KES stake, T=6, M=11 17-round cold immunity)\n"
                f"  • `/recalibrate` - Recalibrate session, unlock wagering, and start new leg with available returns\n"
                f"  • `/reset` - Recalibrate & reset session limits, locks, and start fresh trading leg\n"
                f"  • `/reset_drawdown` - Reset peak balance & remove capital protection stake dampener\n\n"
                f"🦋 *Chaos & Soft-Doubling Intelligence Commands:*\n"
                f"  • `/chaos_config` - View active Chaos Intelligence & Soft-Doubling settings\n"
                f"  • `/chaos [on/off]` - Turn Chaos Step Classifier & dynamic staking ON or OFF\n"
                f"  • `/soft_double [on/off]` - Toggle Defensive Soft-Doubling (0.75x half-step progression)\n"
                f"  • `/set_soft_double_mult <mult>` - Set soft-doubling multiplier (e.g. 0.75)\n"
                f"  • `/set_soft_double_step <step>` - Set minimum Martingale step for soft-doubling (e.g. 3)\n"
                f"  • `/set_chaos_boost <pct>` - Set max Alpha Boost percentage for Step 1/2 (e.g. 0.35)\n"
                f"  • `/set_chaos_thresholds <hi> <med> <def>` - Set confidence classification cutoffs\n"
                f"  • `/set_chaos_dampen <mult>` - Set Step 1/2 low-confidence dampener (e.g. 0.85)\n"
                f"  • `/chaos_stats` - Martingale step win rates & butterfly catalysts telemetry\n"
                f"  • `/chaos_attractors` - Mined phase-space attractor trajectories for Step 1 & 2\n"
                f"  • `/recalibrate_chaos` - Force offline re-indexing of chaos attractors & catalysts\n"
                f"  • `/depth_stats` - Martingale depth win statistics & empirical probabilities\n"
                f"  • `/recalibrate_depth` - Force recalibration of the DepthWinTracker model\n"
                f"  • `/seq_stats` - Sequence Pattern Tracker n-gram win rates & sample counts\n"
                f"  • `/recalibrate_seq` - Force recalibration of the SequencePatternTracker model\n"
                f"  • `/pattern_stats` - Pre-Cursor Pattern Mining Tracker accuracy & statistics\n"
                f"  • `/calibrate_patterns` - Run offline calibration over learned trajectories\n"
                f"  • `/cold_stats` - Cold Pre-Hit streak distributions, risk probabilities & trap alarms\n"
                f"  • `/cold_advice` - Current real-time cold/hot streak risk assessment & dynamic T advisory\n"
                f"  • `/recalibrate_cold` - Force offline re-indexing of cold streak patterns & precursor models\n"
                f"  • `/injector [on/off]` - Toggle deep-Martingale final stake injector\n"
                f"  • `/injector_status` - Full injector state, reserve ledger, and pending bet audit\n"
                f"  • `/set_injector_trigger <losses>` - Losses before first injection (e.g. 5)\n"
                f"  • `/set_injector_stake <amount>` - Base starting injection stake (e.g. 25 KES)\n"
                f"  • `/set_injector_depth <bets>` - Max consecutive injection wagers (e.g. 6)\n"
                f"  • `/injector_resolve <win|loss|void>` - Manually resolve frozen injection bet\n"
                f"  • `/intel [on/off]` - Toggle Injector Intelligence self-correcting advisor\n"
                f"  • `/intel_status` - Full intelligence advisor report, weights, calibration, and signals\n"
                f"  • `/intel_trigger [on/off]` - Toggle Tier 1 adaptive entry timing\n"
                f"  • `/intel_boost [on/off]` - Toggle Tier 2 geometric-mean stake boost\n"
                f"  • `/intel_reserve [on/off]` - Toggle Tier 3 reserve headroom modulation\n"
                f"  • `/set_intel_bounds <t_min> <t_max> [b_min] [b_mid] [b_max] [e_min] [e_max]` - Configure advisor clamps\n"
                f"  • `/set_intel_weights key=val ...` - Configure advisor signal importance weights\n"
                f"  • `/intel_recalibrate` - Recalibrate Bayesian likelihood over injector telemetry\n"
                f"  • `/intel_telemetry` - View recent injector advisor decisions and telemetry ledger\n"
                f"  • `/set_nro_range <t_min> <t_max> <m_min> <m_max>` - Set NRO bounds for T and M\n"
                f"  • `/reload_config` - Hot-reload configuration file from disk into memory\n"
                f"  • `/check_config` - Check configuration drift between disk and live memory\n"
                f"  • `/backtest` - Manually trigger backtest sweep over recent SQLite crash history"
            )
        elif command == "/health":
            await self._update_balance_bounded()
            h_data = self.get_health_status_data()
            mem_mb = h_data.get("memory_usage_mb", 0.0)
            mem_lim = h_data.get("memory_limit_mb", 1200.0)
            mem_pct = (mem_mb / mem_lim * 100.0) if mem_lim > 0 else 0.0
            db_st = "🟢 OK" if h_data.get("database_healthy") else "🔴 ERROR"
            drift_st = "⚠️ DRIFT DETECTED (use /reload_config)" if h_data.get("config_drift_detected") else "🟢 IN SYNC"
            health_port_str = f"http://0.0.0.0:{self.health_port}/health" if self.enable_health_server else "Disabled"
            response_text = (
                f"🩺 *SYSTEM HEALTH & TELEMETRY AUDIT* 🩺\n\n"
                f"• *System Health Status:* `{'🟢 HEALTHY' if h_data.get('status') == 'healthy' else '🔴 DEGRADED'}`\n"
                f"• *Database Connection:* {db_st}\n"
                f"• *Configuration File Sync:* {drift_st}\n"
                f"• *Process Memory (RSS):* `{mem_mb:.1f} MB` / `{mem_lim:.0f} MB` ({mem_pct:.1f}%)\n"
                f"• *Health Endpoint:* `{health_port_str}`\n"
                f"• *Operating Mode:* `{h_data.get('operating_mode')}` | Auto-Bet: `{'ON' if h_data.get('auto_bet_enabled') else 'OFF'}`\n"
                f"• *Panels Detected:* `{h_data.get('panels_detected')}`\n"
                f"• *Min Stake Floor:* `{self.min_stake:.2f} KES`\n"
                f"• *Active Sequence:* `{'Step ' + str(self.engine.martingale_step + 1) if self.engine.active_bet_sequence else 'Idle'}`\n"
                f"• *Pending Recovery Stake:* `{self._pending_recovery_stake:.2f} KES` (Enabled: {'🟢' if self.recovery_enabled else '🔴'})\n"
                f"• *Session Profit:* `{self.engine.profit:+.2f} KES`"
            )
        elif command == "/status":
            await self._update_balance_bounded()
            response_text = self.get_telemetry_status_markdown("Remote Status Check")
        elif command == "/stats":
            response_text = self.get_stats_report_markdown()
        elif command in ("/summary", "/daily_summary"):
            summary = db_manager.get_performance_summary(days=1)
            total_b = summary.get('total_bets', 0)
            wins_b = summary.get('wins', 0)
            losses_b = summary.get('losses', 0)
            wr = (wins_b / total_b * 100.0) if total_b > 0 else 0.0
            profit_b = summary.get('total_profit', 0.0) or 0.0
            avg_p = summary.get('avg_profit', 0.0) or 0.0
            response_text = (
                f"📈 *Daily Performance Summary (Last 24 Hours)* 📈\n\n"
                f"• *Total Wagers Placed:* `{total_b}`\n"
                f"• *Wins:* `{wins_b}` | *Losses:* `{losses_b}`\n"
                f"• *Win Rate:* `{wr:.1f}%`\n"
                f"• *Net Profit:* `{profit_b:+.2f} KES`\n"
                f"• *Avg Profit / Bet:* `{avg_p:+.2f} KES`\n"
            )
        elif command in ("/backtest", "/run_backtest", "/report_pdf", "/send_report"):
            # Check if user requested full comprehensive / deep backtest report
            is_full = any(a.lower() in ("full", "deep", "pdf", "comprehensive") for a in args) or command in ("/report_pdf", "/send_report")
            
            if is_full:
                response_text = "⏳ *Initiating Comprehensive Backtest & PDF Report Generation...*\nThis performs holistic ML & parameter simulation. The full PDF report will be uploaded upon completion."
                async def run_full_bg():
                    try:
                        from analyze_data import run_unified_analysis
                        loop = asyncio.get_event_loop()
                        await loop.run_in_executor(
                            None,
                            lambda: run_unified_analysis(
                                mode="comprehensive",
                                apply_best=False,
                                initial_bankroll=self.current_balance or 2500.0,
                                send_telegram=False
                            )
                        )
                        pdf_candidate = "betting_deep_analysis_report.pdf"
                        if not os.path.exists(pdf_candidate):
                            pdf_candidate = os.path.join("analysis_report", "backtest_comprehensive_report.pdf")
                        
                        if os.path.exists(pdf_candidate):
                            caption = "📊 *ARMAGEDDON SUPREME v15.2 - FULL BACKTEST & ML AUDIT REPORT (PDF)* 📊\n\nFull forensic report generated on-demand."
                            await self.send_telegram_document(pdf_candidate, caption=caption, target_chat_id=chat_id, custom_token=token)
                        else:
                            await self.send_telegram_alert("⚠️ Backtest finished but PDF report file could not be located.", target_chat_id=chat_id, is_automatic=False, custom_token=token)
                    except Exception as e:
                        logger.error(f"Error running full backtest in background: {e}")
                        await self.send_telegram_alert(f"❌ *Backtest Error:* `{e}`", target_chat_id=chat_id, is_automatic=False, custom_token=token)
                
                asyncio.create_task(run_full_bg())
            else:
                crashes = db_manager.get_recent_crashes(limit=1000)
                if len(crashes) < 50:
                    response_text = f"⚠️ *Backtest Warning:* Insufficient crash history in DB ({len(crashes)} rounds < 50 minimum required)."
                else:
                    from chartpro995 import run_backtest_sweep
                    bt_cfg = self.config.get("backtest", {}) if isinstance(self.config.get("backtest"), dict) else {}
                    t_cfg = bt_cfg.get("T_range", [4, 9])
                    m_cfg = bt_cfg.get("M_range", [12, 15, 18])
                    T_range = range(t_cfg[0], t_cfg[1]) if (isinstance(t_cfg, list) and len(t_cfg) == 2) else range(4, 9)
                    M_range = tuple(m_cfg) if isinstance(m_cfg, (list, tuple)) else (12, 15, 18)

                    results = run_backtest_sweep(crashes, T_range=T_range, M_range=M_range)
                    if results:
                        best = results[0]
                        b_T = best.get('base_T', self.engine.base_T)
                        b_M = best.get('base_M', self.engine.base_M)
                        b_profit = best.get('net_profit', 0.0)
                        b_winrate = best.get('win_rate', 0.0)
                        b_bets = best.get('total_bets', 0)

                        # Check for existing PDF report and dispatch if available
                        pdf_candidate = "betting_deep_analysis_report.pdf"
                        if not os.path.exists(pdf_candidate):
                            pdf_candidate = os.path.join("analysis_report", "backtest_comprehensive_report.pdf")

                        if os.path.exists(pdf_candidate):
                            asyncio.create_task(self.send_telegram_document(
                                pdf_candidate,
                                caption=f"📊 *Latest Full PDF Report* (T={b_T}, M={b_M} | WinRate={b_winrate:.1f}%)",
                                target_chat_id=chat_id,
                                custom_token=token
                            ))

                        response_text = (
                            f"🔬 *MANUAL BACKTEST SWEEP RESULTS ({len(crashes)} Rounds)* 🔬\n\n"
                            f"• *Optimal Parameters:* T=`{b_T}`, M=`{b_M}`\n"
                            f"• *Simulated Net Profit:* `{b_profit:+.2f} KES`\n"
                            f"• *Simulated Win Rate:* `{b_winrate:.1f}%` ({b_bets} bets)\n"
                            f"• *Current Live Baseline:* T=`{self.engine.base_T}`, M=`{self.engine.base_M}`\n\n"
                            f"💡 *Tip:* Use `/backtest full` or `/report_pdf` to trigger full deep backtesting with a newly compiled PDF attachment."
                        )
                    else:
                        response_text = "❌ *Backtest Error:* No valid backtest sweep results generated."
        elif command == "/bypass":
            if args:
                arg_val = args[0].lower()
                if arg_val in ("on", "enable", "true", "1"):
                    self.bypass_agm_signal = True
                elif arg_val in ("off", "disable", "false", "0"):
                    self.bypass_agm_signal = False
                else:
                    self.bypass_agm_signal = not self.bypass_agm_signal
            else:
                self.bypass_agm_signal = not self.bypass_agm_signal
            
            status_str = "🟢 *ACTIVE (Forcing bets when streak >= T)*" if self.bypass_agm_signal else "🔴 *INACTIVE (Relying fully on AGM safety signals)*"
            response_text = f"🔄 *AGM Bypass Status Updated*\nBypass state is now: {status_str}"
        elif command == "/toggle":
            self.auto_bet_enabled = not self.auto_bet_enabled
            if "bot" in self.config:
                self.config["bot"]["auto_bet"] = self.auto_bet_enabled
            self.save_config_file()
            self.save_status()
            
            status_str = "🟢 *ENABLED*" if self.auto_bet_enabled else "🔴 *DISABLED*"
            response_text = f"🔄 *Auto Betting State Updated*\nAutomated Bet Placement is now {status_str}."
        elif command in ("/mode", "/dryrun", "/dry_run", "/simulation", "/demo"):
            if args:
                arg_val = args[0].lower()
                if arg_val in ("on", "enable", "true", "1", "dry", "demo", "sim", "virtual"):
                    self.dry_run = True
                elif arg_val in ("off", "disable", "false", "0", "live", "real"):
                    self.dry_run = False
                else:
                    self.dry_run = not self.dry_run
            else:
                self.dry_run = not self.dry_run
                
            if "bot" not in self.config or not isinstance(self.config["bot"], dict):
                self.config["bot"] = {}
            self.config["bot"]["dry_run"] = self.dry_run
            
            if self.dry_run:
                self.current_balance = self.dry_run_balance
                self.opening_balance = self.dry_run_opening_balance
                self.authoritative_balance = self.dry_run_balance
                self.engine.current_balance = self.dry_run_balance
                self.engine.initial_session_balance = self.dry_run_opening_balance
                self._peak_balance = getattr(self, "dry_run_peak_balance", self.dry_run_balance) or self.dry_run_balance
                self.cumulative_peak_drawdown = 0.0
                self._drawdown_alert_active = False
                self.engine.stake_multiplier_override = 1.0
            else:
                self.current_balance = self.real_balance if self.real_balance is not None else self.current_balance
                self.opening_balance = self.real_opening_balance if self.real_opening_balance is not None else self.opening_balance
                self.authoritative_balance = self.current_balance
                self.engine.current_balance = self.current_balance
                self.engine.initial_session_balance = self.opening_balance
                self._peak_balance = getattr(self, "real_peak_balance", self.current_balance) or self.current_balance
                self.cumulative_peak_drawdown = 0.0
                self._drawdown_alert_active = False
                self.engine.stake_multiplier_override = 1.0
                
            self.save_config_file()
            self.save_status()
            
            mode_str = "🧪 *DRY RUN (Virtual Bankroll Active)*" if self.dry_run else "⚡ *LIVE MONEY (Real Bankroll Active)*"
            response_text = (
                f"🔄 *Operating Mode Updated*\n\n"
                f"• *Mode:* {mode_str}\n"
                f"• *Active Ledger Balance:* `{self.current_balance:.2f} KES`\n"
                f"• *Virtual Demo Balance:* `{self.dry_run_balance:.2f} KES`\n"
                f"• *Real Scraped Balance:* `{self.real_balance:.2f} KES`"
            )
        
        elif command in ("/scale_on", "/autoscale_on"):
            self.auto_scale_stake = True
            if getattr(self, "engine", None):
                self.engine.auto_scale_stake = True
            try:
                self.config.setdefault("bot", {})["auto_scale_stake"] = True
                self.save_config_file()
            except Exception:
                pass
            bal = self.dry_run_balance if self.dry_run else (self.current_balance or 0)
            response_text = (
                f"✅ *Stake Auto-Scale ENABLED*\n"
                f"• Start stake will grow with bankroll (N = floor(bal / ref))\n"
                f"• Active balance: `{float(bal or 0):.2f} KES`\n"
                f"• Use `/scale_off` to lock manual config stake."
            )
        elif command in ("/scale_off", "/autoscale_off"):
            self.auto_scale_stake = False
            if getattr(self, "engine", None):
                self.engine.auto_scale_stake = False
            try:
                self.config.setdefault("bot", {})["auto_scale_stake"] = False
                self.save_config_file()
            except Exception:
                pass
            base = float(getattr(self, "start_bet_amount", 1.0) or 1.0)
            response_text = (
                f"🔒 *Stake Auto-Scale DISABLED*\n"
                f"• Start stake locked to config base: `{base:.2f} KES`\n"
                f"• Profits protected from stake inflation.\n"
                f"• Use `/scale_on` to re-enable proportional scaling."
            )
        elif command in ("/scale_status", "/autoscale"):
            on = bool(getattr(self, "auto_scale_stake", True))
            bal = self.dry_run_balance if self.dry_run else (self.current_balance or 0)
            ref = float(getattr(self, "auto_scale_reference", 1682.0) or 1682.0)
            N = max(1, int(float(bal or 0) // ref)) if on and bal else 1
            response_text = (
                f"📊 *Stake Auto-Scale Status*\n"
                f"• Mode: `{'ON — proportional' if on else 'OFF — manual lock'}`\n"
                f"• Balance: `{float(bal or 0):.2f} KES`\n"
                f"• Reference pack: `{ref:.0f} KES`\n"
                f"• Scale N: `{N}` → start ≈ `{N * float(getattr(self,'start_bet_amount',1) or 1):.2f} KES`\n"
                f"• Commands: `/scale_on` · `/scale_off` · `/scale_status`"
            )

        elif command in ("/set_dry_balance", "/set_demo_balance", "/set_virtual_balance", "/set_balance"):
            if not args:
                response_text = (
                    f"💳 *Virtual / Demo Balance Configuration*\n\n"
                    f"• *Current Dry Run Balance:* `{self.dry_run_balance:.2f} KES`\n"
                    f"• *Real Scraped Balance:* `{self.real_balance:.2f} KES`\n"
                    f"• *Active Operating Mode:* `{'DRY RUN (Virtual)' if self.dry_run else 'LIVE MONEY'}`\n\n"
                    f"Usage: `/set_dry_balance <amount>` (e.g. `/set_dry_balance 1000`)"
                )
            else:
                try:
                    val = float(args[0])
                    if val < 0.0 or val > 10000000.0:
                        response_text = "❌ *Error:* Balance must be between 0.0 and 10,000,000.0 KES."
                    else:
                        self.dry_run_balance = val
                        self.dry_run_opening_balance = val
                        self.dry_run_peak_balance = val
                        if "bot" not in self.config or not isinstance(self.config["bot"], dict):
                            self.config["bot"] = {}
                        self.config["bot"]["dry_run_balance"] = val
                        if self.dry_run:
                            self.current_balance = val
                            self.opening_balance = val
                            self.authoritative_balance = val
                            self.engine.current_balance = val
                            self.engine.initial_session_balance = val
                            self.engine.profit = 0.0
                        self.save_config_file()
                        self.save_status()
                        response_text = (
                            f"✅ *Virtual Demo Balance Updated to `{val:.2f} KES`!*\n\n"
                            f"• *Dry Run Balance:* `{self.dry_run_balance:.2f} KES`\n"
                            f"• *Active Bankroll in Engine:* `{self.current_balance:.2f} KES`\n"
                            f"• *Operating Mode:* `{'🧪 DRY RUN' if self.dry_run else '⚡ LIVE MONEY'}`"
                        )
                except ValueError:
                    response_text = "❌ *Error:* Value must be a valid number."
        elif command in ("/reset_dry_balance", "/reset_demo_balance", "/reset_balance"):
            cfg_default = float(self.config.get("bot", {}).get("dry_run_balance", 1000.0))
            self.dry_run_balance = cfg_default
            self.dry_run_opening_balance = cfg_default
            self.dry_run_peak_balance = cfg_default
            if self.dry_run:
                self.current_balance = cfg_default
                self.opening_balance = cfg_default
                self.authoritative_balance = cfg_default
                self.engine.current_balance = cfg_default
                self.engine.initial_session_balance = cfg_default
                self.engine.profit = 0.0
            self.save_status()
            response_text = (
                f"🔄 *Virtual Demo Balance Reset to Config Baseline `{cfg_default:.2f} KES`!* 🔄\n\n"
                f"• *Active Balance:* `{self.current_balance:.2f} KES`\n"
                f"• *Operating Mode:* `{'🧪 DRY RUN' if self.dry_run else '⚡ LIVE MONEY'}`\n"
                f"• *Session P/L:* `{self.engine.profit:+.2f} KES`"
            )
        elif command == "/set_t":
            if not args:
                response_text = "❌ *Usage:* `/set_t <integer_value>`\nExample: `/set_t 5`"
            else:
                try:
                    val = int(args[0])
                    if val < 1 or val > 15:
                        response_text = "❌ *Error:* Threshold T must be between 1 and 15."
                    else:
                        if TMProposal is None or getattr(self, "authoritative_tm_policy", None) is None:
                            response_text = "❌ *Blocked:* AuthoritativeTMPolicy unavailable — refusing direct T mutation."
                        else:
                            _tm_dec = self._apply_authoritative_tm(
                                [TMProposal(source="TELEGRAM_SET_T", proposed_T=val, reason="manual_set_t")],
                                reason="telegram_set_t",
                            )
                            if _tm_dec is None:
                                response_text = "❌ *Blocked:* T change rejected by AuthoritativeTMPolicy."
                            elif _tm_dec.active_sequence and _tm_dec.final_T != val:
                                response_text = f"🔒 *Locked:* Active sequence forbids changing T (kept *{_tm_dec.final_T}*)."
                            else:
                                eff_t = int(_tm_dec.final_T)
                                eff_m = int(_tm_dec.final_M)
                                self.engine.base_T = eff_t
                                self.engine.base_M = eff_m
                                if "strategy" not in self.config or not isinstance(self.config["strategy"], dict):
                                    self.config["strategy"] = {}
                                self.config["strategy"]["T"] = eff_t
                                self.config["strategy"]["M"] = eff_m
                                self.save_config_file()
                                self.save_status()
                                response_text = f"✅ *Success:* Threshold T updated via AuthTM to *{eff_t}* (M={eff_m}) and saved to config!"
                except ValueError:
                    response_text = "❌ *Error:* Value must be an integer."
        elif command == "/set_m":
            if not args:
                response_text = "❌ *Usage:* `/set_m <integer_value>`\nExample: `/set_m 12`"
            else:
                try:
                    val = int(args[0])
                    if val < 1 or val > 20:
                        response_text = "❌ *Error:* Martingale depth M must be between 1 and 20."
                    else:
                        if TMProposal is None or getattr(self, "authoritative_tm_policy", None) is None:
                            response_text = "❌ *Blocked:* AuthoritativeTMPolicy unavailable — refusing direct M mutation."
                        else:
                            _tm_dec = self._apply_authoritative_tm(
                                [TMProposal(source="TELEGRAM_SET_M", proposed_M=val, reason="manual_set_m")],
                                reason="telegram_set_m",
                            )
                            if _tm_dec is None:
                                response_text = "❌ *Blocked:* M change rejected by AuthoritativeTMPolicy."
                            elif _tm_dec.active_sequence and _tm_dec.final_M != val:
                                response_text = f"🔒 *Locked:* Active sequence forbids changing M (kept *{_tm_dec.final_M}*)."
                            else:
                                eff_t = int(_tm_dec.final_T)
                                eff_m = int(_tm_dec.final_M)
                                self.engine.base_T = eff_t
                                self.engine.base_M = eff_m
                                if "strategy" not in self.config or not isinstance(self.config["strategy"], dict):
                                    self.config["strategy"] = {}
                                self.config["strategy"]["T"] = eff_t
                                self.config["strategy"]["M"] = eff_m
                                self.save_config_file()
                                self.save_status()
                                response_text = f"✅ *Success:* Martingale limit M updated via AuthTM to *{eff_m}* (T={eff_t}) and saved to config!"
                except ValueError:
                    response_text = "❌ *Error:* Value must be an integer."
        elif command in ("/set_stake", "/set_start_stake"):
            if not args:
                response_text = f"❌ *Usage:* `{command} <decimal_value>`\nExample: `{command} 10.0`"
            else:
                try:
                    val = float(args[0])
                    if val < getattr(self, "min_stake", 1.0) or val > 5000.0:
                        response_text = f"❌ *Error:* Stake must be between {getattr(self, 'min_stake', 1.0):.2f} KES and 5,000.0 KES."
                    else:
                        self.engine.base_unit = val
                        if "bot" not in self.config:
                            self.config["bot"] = {}
                        self.config["bot"]["start_bet_amount"] = val
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Success:* Base starting stake unit updated to *{val:.2f} KES* and saved to config!"
                except ValueError:
                    response_text = "❌ *Error:* Value must be a valid float."
        elif command in ("/set_min_stake", "/min_stake"):
            if not args:
                response_text = f"ℹ️ *Current Min Stake Floor:* `{self.min_stake:.2f} KES`\nUsage: `/set_min_stake <value>` (e.g. `/set_min_stake 1.0`)"
            else:
                try:
                    val = float(args[0])
                    if val <= 0 or val > 1000.0:
                        response_text = "❌ *Error:* Minimum stake floor must be between 0.1 and 1000.0 KES."
                    else:
                        self.min_stake = val
                        if hasattr(self.engine, "min_stake"):
                            self.engine.min_stake = val
                        if "bot" not in self.config:
                            self.config["bot"] = {}
                        self.config["bot"]["min_stake"] = val
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Success:* Platform minimum stake floor updated to *{val:.2f} KES* and saved to config!"
                except ValueError:
                    response_text = "❌ *Error:* Value must be a valid float."
        elif command in ("/set_mem_limit", "/set_memory_limit", "/mem_limit"):
            if not args:
                cur_mem = get_process_memory_mb()
                response_text = f"ℹ️ *Memory Ceiling:* `{self.memory_limit_mb:.0f} MB` (Current Process RSS: `{cur_mem:.1f} MB`)\nUsage: `/set_mem_limit <mb>` (e.g. `/set_mem_limit 1200`)"
            else:
                try:
                    val = float(args[0])
                    if val < 200.0 or val > 8000.0:
                        response_text = "❌ *Error:* Memory limit must be between 200 MB and 8000 MB."
                    else:
                        self.memory_limit_mb = val
                        if hasattr(self, "scraper") and self.scraper:
                            self.scraper.memory_limit_mb = val
                        if "bot" not in self.config:
                            self.config["bot"] = {}
                        self.config["bot"]["memory_limit_mb"] = val
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Success:* Memory limit updated to *{val:.0f} MB* and saved to config!"
                except ValueError:
                    response_text = "❌ *Error:* Value must be a valid number."
        elif command in ("/lock", "/lock_adjuster", "/lock_tm", "/lock_t_m", "/unlock"):
            if command == "/unlock":
                locked = False
            elif args:
                arg_val = args[0].lower()
                if arg_val in ("on", "lock", "true", "1", "enable"):
                    locked = True
                elif arg_val in ("off", "unlock", "false", "0", "disable"):
                    locked = False
                else:
                    locked = not getattr(self.engine, "adjuster_locked", False)
            else:
                locked = not getattr(self.engine, "adjuster_locked", False)
                
            self.engine.adjuster_locked = locked
            if "strategy" not in self.config:
                self.config["strategy"] = {}
            self.config["strategy"]["adjuster_locked"] = locked
            self.save_config_file()
            self.save_status()
            
            if locked:
                if TMProposal is not None and getattr(self, "authoritative_tm_policy", None) is not None:
                    self._apply_authoritative_tm(
                        [TMProposal(source="TELEGRAM_LOCK", proposed_T=int(self.engine.base_T), proposed_M=int(self.engine.base_M), reason="manual_lock")],
                        reason="telegram_lock",
                    )
                else:
                    logger.error("🛑 [Telegram /lock] AuthTM unavailable — refusing direct T/M mutation")
                self.engine.intelligent_layer_active = False
                self.engine.intelligent_layer_reason = "T & M Adjuster is LOCKED by user command."
                status_str = f"🔒 *LOCKED* (Target T=*{self.engine.current_T}*, Depth M=*{self.engine.current_M}*). Dynamic T/M adjustments frozen."
            else:
                status_str = "🔓 *UNLOCKED* (Dynamic T/M adjuster active with Class 7+ cold streak verification)."
                
            response_text = f"⚙️ *T/M Adjuster Lock State Updated*\nAdjuster is now {status_str}"
        elif command in ("/nro", "/nro_dynamic", "/dynamic_t"):
            if args:
                arg_val = args[0].lower()
                if arg_val in ("on", "enable", "true", "1"):
                    enabled = True
                elif arg_val in ("off", "disable", "false", "0"):
                    enabled = False
                else:
                    enabled = not getattr(self.engine, "nro_dynamic_t_m", True)
            else:
                enabled = not getattr(self.engine, "nro_dynamic_t_m", True)
            
            self.engine.nro_dynamic_t_m = enabled
            if "strategy" not in self.config:
                self.config["strategy"] = {}
            self.config["strategy"]["nro_dynamic_t_m"] = enabled
            self.save_config_file()
            self.save_status()
            
            status_str = "🟢 *ENABLED (NRO dynamically adjusts target T and depth M)*" if enabled else "🔴 *DISABLED (NRO deactivated, following only set targets)*"
            response_text = f"🔄 *NRO Dynamic Adjustment Updated*\nDynamic T/M adjustments are now {status_str}."
        elif command == "/set_nro_range":
            if len(args) < 4:
                response_text = (
                    "❌ *Usage:* `/set_nro_range <t_min> <t_max> <m_min> <m_max>`\n"
                    "Example: `/set_nro_range -3 3 -2 2`"
                )
            else:
                try:
                    t_min = int(args[0])
                    t_max = int(args[1])
                    m_min = int(args[2])
                    m_max = int(args[3])
                    
                    if t_min > t_max or m_min > m_max:
                        response_text = "❌ *Error:* Min bounds cannot be greater than max bounds."
                    else:
                        if "strategy" not in self.config:
                            self.config["strategy"] = {}
                        self.config["strategy"]["nro_t_min"] = t_min
                        self.config["strategy"]["nro_t_max"] = t_max
                        self.config["strategy"]["nro_m_min"] = m_min
                        self.config["strategy"]["nro_m_max"] = m_max
                        
                        self.save_config_file()
                        
                        # Dynamically update the engine's neural optimizer properties
                        if hasattr(self.engine, "neural_optimizer") and self.engine.neural_optimizer is not None:
                            self.engine.neural_optimizer.set_range(t_min, t_max, m_min, m_max)
                        
                        response_text = (
                            f"✅ *Success:* NRO movement ranges updated and saved to config!\n"
                            f"• T Adjustment Range: `[{t_min}, {t_max}]`\n"
                            f"• M Adjustment Range: `[{m_min}, {m_max}]`"
                        )
                except ValueError:
                    response_text = "❌ *Error:* All bounds must be valid integers."
        elif command in ("/set_hot_mode", "/hot_mode"):
            if not args:
                response_text = (
                    "❌ *Usage:* `/set_hot_mode <aggressive|mild|off>`\n\n"
                    "• `aggressive` - Force aggressive exploit mode and activate secondary panel immediately\n"
                    "• `mild` - Force mild exploit mode and activate secondary panel\n"
                    "• `off` - Revert to automatic statistical regime detection"
                )
            else:
                mode_arg = args[0].lower()
                if mode_arg in ("aggressive", "exploit_aggressive", "agg"):
                    if not hasattr(self.engine, "last_composite") or self.engine.last_composite is None:
                        self.engine.last_composite = {}
                    self.engine.last_composite["action"] = "EXPLOIT_AGGRESSIVE"
                    self.engine.last_composite["signal_strength"] = 0.85
                    self.engine.is_exploitation_shift = True
                    self.sec_state = "WAITING_BET_1"
                    response_text = "🔥 *HOT MODE ACTIVATED (AGGRESSIVE)* 🔥\n• Regime override: `EXPLOIT_AGGRESSIVE`\n• Secondary panel primed to `WAITING_BET_1`."
                elif mode_arg in ("mild", "exploit_mild"):
                    if not hasattr(self.engine, "last_composite") or self.engine.last_composite is None:
                        self.engine.last_composite = {}
                    self.engine.last_composite["action"] = "EXPLOIT_MILD"
                    self.engine.last_composite["signal_strength"] = 0.65
                    self.engine.is_exploitation_shift = True
                    self.sec_state = "WAITING_BET_1"
                    response_text = "🔥 *HOT MODE ACTIVATED (MILD)* 🔥\n• Regime override: `EXPLOIT_MILD`\n• Secondary panel primed to `WAITING_BET_1`."
                elif mode_arg in ("off", "auto", "reset"):
                    self.engine.is_exploitation_shift = False
                    response_text = "🔄 *HOT MODE OVERRIDE CLEARED*\n• Reverted to automatic statistical regime detection."
                else:
                    response_text = "❌ *Invalid Mode.* Options: `aggressive`, `mild`, `off`."
        elif command == "/set_limits":
            if len(args) < 2:
                response_text = "❌ *Usage:* `/set_limits <profit_target> <stop_loss>`\nExample: `/set_limits 500.0 -1000.0`"
            else:
                try:
                    p_target = float(args[0])
                    s_loss = float(args[1])
                    if p_target <= 0:
                        response_text = "❌ *Error:* Profit target must be greater than 0."
                    elif s_loss >= 0:
                        response_text = "❌ *Error:* Stop loss must be less than 0 (negative value representing loss boundary)."
                    else:
                        self.engine.profit_target = p_target
                        self.engine.stop_loss = s_loss
                        
                        if "strategy" not in self.config:
                            self.config["strategy"] = {}
                        self.config["strategy"]["profit_target"] = p_target
                        self.config["strategy"]["stop_loss"] = s_loss
                        
                        self.save_config_file()
                        self.save_status()
                        
                        response_text = (
                            f"✅ *Success:* Session limits updated and saved!\n"
                            f"• Profit Target: *{p_target:.2f} KES*\n"
                            f"• Stop Loss: *{s_loss:.2f} KES*"
                        )
                except ValueError:
                    response_text = "❌ *Error:* Target values must be valid floats."
        elif command == "/set_profit":
            if not args:
                response_text = "❌ *Usage:* `/set_profit <value>`\nExample: `/set_profit 500.0`"
            else:
                try:
                    p_target = float(args[0])
                    if p_target <= 0:
                        response_text = "❌ *Error:* Profit target must be greater than 0."
                    else:
                        self.engine.profit_target = p_target
                        if "strategy" not in self.config:
                            self.config["strategy"] = {}
                        self.config["strategy"]["profit_target"] = p_target
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Success:* Profit target updated to *{p_target:.2f} KES* and saved!"
                except ValueError:
                    response_text = "❌ *Error:* Value must be a valid float."
        elif command == "/set_stop_loss":
            if not args:
                response_text = "❌ *Usage:* `/set_stop_loss <value>`\nExample: `/set_stop_loss -1000.0`"
            else:
                try:
                    s_loss = float(args[0])
                    if s_loss >= 0:
                        response_text = "❌ *Error:* Stop loss must be less than 0 (negative value representing loss boundary)."
                    else:
                        self.engine.stop_loss = s_loss
                        if "strategy" not in self.config:
                            self.config["strategy"] = {}
                        self.config["strategy"]["stop_loss"] = s_loss
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Success:* Stop loss target updated to *{s_loss:.2f} KES* and saved!"
                except ValueError:
                    response_text = "❌ *Error:* Value must be a valid float."
        elif command in ("/lock_session", "/pause_session", "/lock_profits"):
            # Lock the active betting session and bank retained profits immediately
            await self.update_balance()
            cur_bal = self.dry_run_balance if self.dry_run else (self.current_balance or 0.0)
            cur_profit = float(getattr(self.engine, "profit", 0.0))
            retain_frac = float(getattr(self, "profit_retain_fraction", 0.50))
            
            retained_addition = 0.0
            if cur_profit > 0.0:
                retained_addition = cur_profit * retain_frac
                self.reserved_profits_banked += retained_addition
            
            self.is_profit_target_locked = True
            self.session_lock_reason = "Session locked manually by user command (/lock_session)."
            self.engine.session_active = False
            self.last_signal = "STOP"
            self.last_stake = 0.0
            self.last_reason = self.session_lock_reason
            self.sec_state = "IDLE"
            self.save_status()
            
            response_text = (
                f"🔒 *BETTING SESSION MANUALLY LOCKED* 🔒\n\n"
                f"• *Status:* 🔴 LOCKED (All wagers paused)\n"
                f"• *Current Balance:* `{cur_bal:.2f} KES`\n"
                f"• *Session Profit:* `{cur_profit:+.2f} KES`\n"
                f"• *Profits Retained & Banked:* `+{retained_addition:.2f} KES` ({retain_frac*100:.0f}%)\n"
                f"• *Total Banked Reserves:* `{self.reserved_profits_banked:.2f} KES`\n\n"
                f"💡 Use `/recalibrate` or `/unlock_session` to re-anchor bankroll and start a new trading leg."
            )
        elif command in ("/master_reset", "/bulletproof_reset", "/factory_reset", "/reset_master"):
            target_bal = None
            if args:
                try:
                    target_bal = float(args[0])
                except ValueError:
                    target_bal = None
            await self.update_balance()
            master_report = self.master_reset_bulletproof(target_balance=target_bal)
            response_text = master_report
        elif command in ("/unlock_session", "/resume_session", "/recalibrate", "/recalibrate_session", "/reset", "/reset_limits", "/reset_locks", "/reset_session"):
            await self.update_balance()
            recal_report = self.recalibrate_session_with_available_returns()
            response_text = recal_report
        elif command in ("/set_retain", "/set_retain_fraction", "/set_profit_retain"):
            if not args:
                cur_frac = getattr(self, "profit_retain_fraction", 0.50)
                response_text = (
                    f"🏦 *Profit Retention Configuration*\n\n"
                    f"• *Current Retain Fraction:* `{cur_frac*100:.0f}%` (`{cur_frac:.2f}`)\n"
                    f"• *Total Banked Reserves:* `{self.reserved_profits_banked:.2f} KES`\n\n"
                    f"Usage: `/set_retain <fraction_or_percentage>` (e.g. `/set_retain 0.50` or `/set_retain 50%`)"
                )
            else:
                try:
                    raw_val = args[0].replace("%", "").strip()
                    val = float(raw_val)
                    if val > 1.0:
                        val = val / 100.0
                    if val < 0.0 or val > 1.0:
                        response_text = "❌ *Error:* Retention fraction must be between 0.0 (0%) and 1.0 (100%)."
                    else:
                        self.profit_retain_fraction = val
                        if "strategy" not in self.config or not isinstance(self.config["strategy"], dict):
                            self.config["strategy"] = {}
                        self.config["strategy"]["profit_retain_fraction"] = val
                        self.save_config_file()
                        self.save_status()
                        response_text = (
                            f"✅ *Profit Retention Rate Updated!* 🏦\n\n"
                            f"• *Retain Fraction:* `{val*100:.0f}%` (`{val:.2f}`)\n"
                            f"• *Behavior:* Upon hitting session profit targets, {val*100:.0f}% of gains will be automatically locked & banked to protect capital."
                        )
                except ValueError:
                    response_text = "❌ *Error:* Value must be a valid number or percentage (e.g. 50% or 0.50)."
        elif command in ("/auto_roll", "/auto_roll_forward", "/auto_recalibrate"):
            if args:
                arg_val = args[0].lower()
                if arg_val in ("on", "enable", "true", "1", "yes"):
                    self.auto_roll_forward = True
                elif arg_val in ("off", "disable", "false", "0", "no"):
                    self.auto_roll_forward = False
                else:
                    self.auto_roll_forward = not getattr(self, "auto_roll_forward", False)
            else:
                self.auto_roll_forward = not getattr(self, "auto_roll_forward", False)
            
            if "strategy" not in self.config or not isinstance(self.config["strategy"], dict):
                self.config["strategy"] = {}
            self.config["strategy"]["auto_roll_forward"] = self.auto_roll_forward
            self.save_config_file()
            self.save_status()
            
            st_text = "🟢 *ENABLED (Auto-recalibrates & starts fresh leg with returns after banking profit)*" if self.auto_roll_forward else "🔴 *DISABLED (Locks session on profit target hit until manually unlocked)*"
            response_text = (
                f"🔄 *Auto Roll-Forward & Recalibration Updated*\n\n"
                f"• *Status:* {st_text}\n"
                f"• *Retain Fraction:* `{self.profit_retain_fraction*100:.0f}%` banked per target hit."
            )
        elif command in ("/reset_telegram", "/reset_drawdown", "/unlock_drawdown", "/reset_reserves", "/reset_equity"):
            cur_bal = self.current_balance or (self.dry_run_balance if self.dry_run else 1000.0)
            self._peak_balance = cur_bal
            self.reserved_profits_banked = 0.0
            self.cumulative_peak_drawdown = 0.0
            if hasattr(self, "max_drawdown"):
                self.max_drawdown = 0.0
            if hasattr(self.engine, "max_drawdown"):
                self.engine.max_drawdown = 0.0
            self._drawdown_alert_active = False
            self.engine.stake_multiplier_override = 1.0
            self.engine.initial_session_balance = cur_bal
            self.engine.profit = 0.0
            self.opening_balance = cur_bal
            self.save_status()
            response_text = (
                "🔄 *System Equity & Drawdown Telemetry Reset* 🔄\n\n"
                f"• *Banked Reserves Figure:* Reset to `0.00 KES` (prevents equity inflation)\n"
                f"• *Peak Drawdown:* Reset to `0.00 KES (0.00%)` (cleared historical high-water mark)\n"
                f"• *Peak Balance Benchmark:* Reset to current balance (`{cur_bal:.2f} KES`)\n"
                f"• *Session Base Balance:* Recalibrated to `{cur_bal:.2f} KES`\n"
                "• *Drawdown Alert Flag:* Cleared (normal unconstrained staking resumed)\n"
                "• *Stake Dampener:* Cleared (`1.0x` standard)"
            )
        elif command in ("/subscribers", "/guests", "/observers"):
            if not hasattr(self, "secondary_subscribers") or not self.secondary_subscribers:
                self.secondary_subscribers = self._load_secondary_subscribers()
            sec_cfg = self.get_secondary_telegram_config()
            open_reg = bool(sec_cfg.get("open_registration", False))
            sub_list = sorted(list(self.secondary_subscribers))
            sub_str = "\n".join([f"  • `{cid}`" for cid in sub_list]) if sub_list else "  • No registered observers yet."
            response_text = (
                f"👥 *Secondary Bot Observers & Subscribers* 👥\n\n"
                f"• *Open Registration:* `{'🟢 ENABLED' if open_reg else '🔴 RESTRICTED'}`\n"
                f"• *Total Observers:* `{len(sub_list)}`\n\n"
                f"*Registered Chat IDs:*\n{sub_str}\n\n"
                f"Commands: `/add_guest <chat_id>`, `/remove_guest <chat_id>`"
            )
        elif command in ("/add_guest", "/add_subscriber"):
            if not args:
                response_text = "❌ *Usage:* `/add_guest <chat_id>`\nExample: `/add_guest 123456789`"
            else:
                cid = str(args[0]).strip()
                if self.register_secondary_subscriber(cid):
                    response_text = f"✅ *Success:* Registered Chat ID `{cid}` as an authorized secondary bot observer! They will now receive real-time winning alerts."
                else:
                    response_text = f"ℹ️ Chat ID `{cid}` is already registered as an observer."
        elif command in ("/remove_guest", "/remove_subscriber"):
            if not args:
                response_text = "❌ *Usage:* `/remove_guest <chat_id>`\nExample: `/remove_guest 123456789`"
            else:
                cid = str(args[0]).strip()
                if self.unregister_secondary_subscriber(cid):
                    response_text = f"✅ *Success:* Removed Chat ID `{cid}` from secondary bot observers."
                else:
                    response_text = f"ℹ️ Chat ID `{cid}` was not found in registered observers."
        elif command in ("/depth_stats", "/depth_win_stats", "/depth_tracker"):
            if hasattr(self, "depth_tracker") and self.depth_tracker:
                summary = self.depth_tracker.get_summary()
                depth_lines = []
                for d_name, wr in summary.get("global_win_rates", {}).items():
                    depth_lines.append(f"  • *{d_name.replace('_', ' ').title()}*: Win Rate = `{wr*100:.1f}%`")
                
                depth_details = "\n".join(depth_lines) if depth_lines else "  • No depth records accumulated yet."
                response_text = (
                    f"🧠 *DEPTH-WIN PATTERN TRACKER TELEMETRY* 🧠\n\n"
                    f"• *Total Completed Sequences:* `{summary.get('total_records', 0)}`\n"
                    f"• *Total Sequence Wins:* `{summary.get('total_wins', 0)}`\n"
                    f"• *Overall Empirical Win Rate:* `{summary.get('overall_win_rate', 0.0)*100:.1f}%`\n"
                    f"• *Tracked Depths:* `{summary.get('active_depths', 0)}`\n\n"
                    f"*Empirical Win Rates by Step:*\n{depth_details}"
                )
            else:
                response_text = "❌ *Error:* DepthWinTracker not initialized on BettingManager."
        elif command in ("/recalibrate_depth", "/recalibrate_depth_model"):
            if hasattr(self, "depth_tracker") and self.depth_tracker:
                self.depth_tracker.recalibrate()
                summary = self.depth_tracker.get_summary()
                response_text = (
                    f"🎯 *DEPTH-WIN MODEL RECALIBRATED* 🎯\n\n"
                    f"• *Total Records Synced:* `{summary.get('total_records', 0)}`\n"
                    f"• *Overall Win Rate:* `{summary.get('overall_win_rate', 0.0)*100:.1f}%`\n"
                    f"• *Status:* Model state saved to `depth_win_history.json` and actively serving live predictions."
                )
            else:
                response_text = "❌ *Error:* DepthWinTracker not initialized on BettingManager."
        elif command in ("/pattern_stats", "/pattern_status", "/patterns"):
            if hasattr(self.engine, "pattern_tracker") and self.engine.pattern_tracker:
                summary = self.engine.pattern_tracker.get_status_summary()
                cls_lines = []
                for c_name, c_info in summary.get("classes", {}).items():
                    cnt = c_info.get("count", 0)
                    wr = c_info.get("win_rate", "0.0%")
                    bets = c_info.get("pattern_bets", 0)
                    avg_c = c_info.get("avg_convergence_prior_round", "N/A")
                    proto_icon = "🟢" if c_info.get("has_prototype") else "⚪"
                    cls_lines.append(
                        f"{proto_icon} *{c_name}*: Samples=`{cnt}` | Bets=`{bets}` | WR=`{wr}` | Convergence=`{avg_c}` rounds prior"
                    )
                
                response_text = (
                    f"🧠 *PRE-CURSOR PATTERN MINING TRACKER* 🧠\n\n"
                    f"• *Global Similarity Threshold:* `{summary.get('similarity_threshold', 0.70):.2f}`\n"
                    f"• *Min Confidence Cutoff:* `{summary.get('min_confidence_to_bet', 0.60):.2f}`\n\n"
                    f"*Target Multiplier Prototypes:*\n" + "\n".join(cls_lines)
                )
            else:
                response_text = "❌ *Error:* Pattern tracker not initialized on engine."
        elif command in ("/calibrate_patterns", "/pattern_calibrate"):
            if hasattr(self.engine, "pattern_tracker") and self.engine.pattern_tracker:
                calib = self.engine.pattern_tracker.calibrate_from_recent_buffer()
                p_thresh = calib.get("calibrated_threshold", 0.70)
                prec = calib.get("best_precision", 0.0)
                stats = calib.get("stats", {})
                response_text = (
                    f"🎯 *PATTERN TRACKER CALIBRATION COMPLETE* 🎯\n\n"
                    f"• *Optimal Similarity Threshold:* `{p_thresh:.2f}`\n"
                    f"• *Validation Precision:* `{prec*100:.1f}%`\n"
                    f"• *Simulated Sample Bets:* `{stats.get('bets', 0)}` (Wins: `{stats.get('wins', 0)}`)\n"
                    f"• *Status:* Saved and actively applied to live secondary targeting sieve."
                )
            else:
                response_text = "❌ *Error:* Pattern tracker not initialized on engine."
        elif command in ("/seq_stats", "/sequence_stats", "/seq_tracker"):
            if hasattr(self, "seq_pattern_tracker") and self.seq_pattern_tracker:
                summary = self.seq_pattern_tracker.get_summary()
                top_seqs = summary.get("top_patterns", [])
                top_lines = []
                for p in top_seqs[:8]:
                    top_lines.append(f"  • `{p.get('pattern')}` (Depth {p.get('depth')}): WR=`{p.get('win_rate')*100:.1f}%` (n={p.get('samples')})")
                top_details = "\n".join(top_lines) if top_lines else "  • No frequent patterns accumulated yet."
                
                response_text = (
                    f"🧬 *SEQUENCE PATTERN TRACKER TELEMETRY* 🧬\n\n"
                    f"• *Unique Patterns Tracked:* `{summary.get('unique_patterns', 0)}`\n"
                    f"• *Total Sequence Samples:* `{summary.get('total_samples', 0)}`\n"
                    f"• *Average Bayesian Win Rate:* `{summary.get('average_smoothed_win_rate', 0.0)*100:.1f}%`\n\n"
                    f"*Top Frequent N-Gram Sequences:*\n{top_details}"
                )
            else:
                response_text = "❌ *Error:* SequencePatternTracker not initialized on BettingManager."
        elif command in ("/recalibrate_seq", "/recalibrate_sequence"):
            if hasattr(self, "seq_pattern_tracker") and self.seq_pattern_tracker:
                self.seq_pattern_tracker.recalibrate()
                summary = self.seq_pattern_tracker.get_summary()
                response_text = (
                    f"🎯 *SEQUENCE PATTERN MODEL RECALIBRATED* 🎯\n\n"
                    f"• *Patterns Processed:* `{summary.get('unique_patterns', 0)}`\n"
                    f"• *Total Empirical Samples:* `{summary.get('total_samples', 0)}`\n"
                    f"• *Status:* Saved to `sequence_patterns.json` and active."
                )
            else:
                response_text = "❌ *Error:* SequencePatternTracker not initialized on BettingManager."
        elif command in ("/chaos_stats", "/chaos_tracker", "/chaos_intelligence"):
            if hasattr(self, "chaos_step_classifier") and self.chaos_step_classifier:
                summary = self.chaos_step_classifier.get_summary()
                breakdown = summary.get("step_breakdown", {})
                bd_lines = []
                for s_k, s_v in breakdown.items():
                    bd_lines.append(f"  • *{s_k.upper()}*: WR=`{s_v.get('win_rate')*100:.1f}%` (Wins: `{s_v.get('wins')}` / `{s_v.get('total')}`)")
                bd_str = "\n".join(bd_lines) if bd_lines else "  • No step outcomes recorded yet."
                
                response_text = (
                    f"🦋 *MARTINGALE STEP CHAOS CLASSIFIER* 🦋\n\n"
                    f"• *Total Empirical Records:* `{summary.get('total_records', 0)}`\n"
                    f"• *Overall Empirical Win Rate:* `{summary.get('overall_win_rate', 0.0)*100:.1f}%`\n"
                    f"• *Butterfly Catalysts Identified:* `{summary.get('butterfly_catalysts_identified', 0)}`\n"
                    f"• *Tracked Martingale Steps:* `{summary.get('tracked_steps', [])}`\n\n"
                    f"*Step-Level Breakdown:*\n{bd_str}"
                )
            else:
                response_text = "❌ *Error:* MartingaleStepChaosClassifier not initialized on BettingManager."
        elif command in ("/chaos_attractors", "/attractors", "/butterfly_flaps"):
            if hasattr(self, "chaos_step_classifier") and self.chaos_step_classifier:
                summary = self.chaos_step_classifier.get_summary()
                top_attractors = summary.get("top_attractors", [])
                att_lines = []
                for att in top_attractors[:8]:
                    cat_badge = "🦋 [CATALYST]" if att.get("is_catalyst") else "⚡ [ATTRACTOR]"
                    att_lines.append(
                        f"  • {cat_badge} Step `{att.get('step')}` | `{att.get('pattern')}`: WR=`{att.get('win_rate')*100:.1f}%` (n=`{att.get('total')}`)"
                    )
                att_str = "\n".join(att_lines) if att_lines else "  • No frequent attractors mined yet."
                
                response_text = (
                    f"🌀 *STEP 1 & 2 SUCCESS ATTRACTORS* 🌀\n\n"
                    f"Mined phase-space attractor trajectories leading to instant Step 1/2 snap-back hits:\n\n"
                    f"{att_str}"
                )
            else:
                response_text = "❌ *Error:* MartingaleStepChaosClassifier not initialized on BettingManager."
        elif command in ("/recalibrate_chaos", "/recalibrate_attractors"):
            if hasattr(self, "chaos_step_classifier") and self.chaos_step_classifier:
                self.chaos_step_classifier.recalibrate()
                summary = self.chaos_step_classifier.get_summary()
                response_text = (
                    f"🎯 *CHAOS STEP ATTRACTOR MODEL RECALIBRATED* 🎯\n\n"
                    f"• *Historical Records Re-indexed:* `{summary.get('total_records', 0)}`\n"
                    f"• *Butterfly Catalysts Extracted:* `{summary.get('butterfly_catalysts_identified', 0)}`\n"
                    f"• *Status:* Saved to `step_chaos_patterns.json` and active."
                )
            else:
                response_text = "❌ *Error:* MartingaleStepChaosClassifier not initialized on BettingManager."
        elif command in ("/chaos_config", "/chaos_settings", "/get_chaos_config"):
            c_cfg = self.config.get("chaos", {}) if isinstance(self.config.get("chaos"), dict) else {}
            enabled_st = "🟢 ENABLED" if c_cfg.get("enabled", True) else "🔴 DISABLED"
            sd_st = "🟢 ENABLED" if c_cfg.get("soft_double_enabled", True) else "🔴 DISABLED"
            response_text = (
                f"🦋 *CHAOS & ATTRACTOR STAKING CONFIGURATION* 🦋\n\n"
                f"• *Chaos Classifier Staking Advisory:* {enabled_st}\n"
                f"• *Max Step 1/2 Alpha Boost:* `+{float(c_cfg.get('max_boost_pct', 0.35))*100:.0f}%`\n"
                f"• *High-Confidence Boost Cutoff:* `{float(c_cfg.get('boost_threshold_high', 0.65))*100:.0f}%`\n"
                f"• *Mild-Confidence Boost Cutoff:* `{float(c_cfg.get('boost_threshold_med', 0.56))*100:.0f}%`\n"
                f"• *Defensive Divergence Cutoff:* `< {float(c_cfg.get('defend_threshold', 0.42))*100:.0f}%`\n"
                f"• *Step 1/2 Low Conf Dampener:* `{float(c_cfg.get('step_dampen_multiplier', 0.85)):.2f}x`\n\n"
                f"🛡️ *Active Martingale Soft-Doubling Modulation:*\n"
                f"• *Status:* {sd_st}\n"
                f"• *Activation Step:* Step `>= {int(c_cfg.get('soft_double_min_step', 3))}`\n"
                f"• *Soft Multiplier:* `{float(c_cfg.get('soft_double_multiplier', 0.75)):.2f}x` (Half-step +50% vs full +100%)\n"
                f"• *Capital Invariant Theorem:* 🟢 *Active (guarantees balance covers all remaining steps)*"
            )
        elif command in ("/set_soft_double_mult", "/set_soft_mult", "/soft_double_mult"):
            if not args:
                cur_m = float(self.config.get("chaos", {}).get("soft_double_multiplier", 0.75))
                response_text = f"⚙️ *Current Soft-Doubling Multiplier:* `{cur_m:.2f}x`\nUsage: `/set_soft_double_mult <0.50 - 0.95>` (e.g. `/set_soft_double_mult 0.75`)"
            else:
                try:
                    mult = float(args[0])
                    if mult < 0.50 or mult > 0.95:
                        response_text = "❌ *Error:* Multiplier must be between 0.50 and 0.95 (0.75 = half-step doubling)."
                    else:
                        if "chaos" not in self.config or not isinstance(self.config["chaos"], dict):
                            self.config["chaos"] = {}
                        self.config["chaos"]["soft_double_multiplier"] = mult
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Soft-Doubling Multiplier updated to `{mult:.2f}x`!* Deep Martingale steps will scale by `{mult:.2f}x` during chaotic divergence."
                except ValueError:
                    response_text = "❌ *Error:* Multiplier must be a valid number (e.g. 0.75)."
        elif command in ("/set_soft_double_step", "/soft_double_step"):
            if not args:
                cur_s = int(self.config.get("chaos", {}).get("soft_double_min_step", 3))
                response_text = f"⚙️ *Current Soft-Doubling Minimum Step:* Step `{cur_s}`\nUsage: `/set_soft_double_step <step>` (e.g. `/set_soft_double_step 3`)"
            else:
                try:
                    s_num = int(args[0])
                    if s_num < 2 or s_num > 10:
                        response_text = "❌ *Error:* Minimum step must be between 2 and 10."
                    else:
                        if "chaos" not in self.config or not isinstance(self.config["chaos"], dict):
                            self.config["chaos"] = {}
                        self.config["chaos"]["soft_double_min_step"] = s_num
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Soft-Doubling Minimum Step updated to Step `{s_num}`!* Steps >= {s_num} will evaluate chaotic divergence."
                except ValueError:
                    response_text = "❌ *Error:* Step must be a valid integer."
        elif command in ("/soft_double", "/toggle_soft_double", "/soft_doubling", "/soft_step"):
            if args:
                arg_val = args[0].lower()
                if arg_val in ("on", "enable", "true", "1"):
                    enabled = True
                elif arg_val in ("off", "disable", "false", "0"):
                    enabled = False
                else:
                    enabled = not bool(self.config.get("chaos", {}).get("soft_double_enabled", True))
            else:
                enabled = not bool(self.config.get("chaos", {}).get("soft_double_enabled", True))

            if "chaos" not in self.config or not isinstance(self.config["chaos"], dict):
                self.config["chaos"] = {}
            self.config["chaos"]["soft_double_enabled"] = enabled
            self.save_config_file()
            self.save_status()
            st_str = "🟢 *ENABLED (0.75x half-step progression during chaotic divergence)*" if enabled else "🔴 *DISABLED (Standard full doublings only)*"
            response_text = f"🛡️ *Defensive Soft-Doubling Modulation:* {st_str}"
        elif command in ("/set_chaos_boost", "/set_chaos_boost_pct", "/chaos_boost"):
            if not args:
                cur_b = float(self.config.get("chaos", {}).get("max_boost_pct", 0.35))
                response_text = f"⚙️ *Current Max Chaos Alpha Boost:* `+{cur_b*100:.0f}%`\nUsage: `/set_chaos_boost <pct>` (e.g. `/set_chaos_boost 0.35` or `/set_chaos_boost 35`)"
            else:
                try:
                    val = float(args[0].replace("%", ""))
                    if val > 1.0:
                        val = val / 100.0
                    if val < 0.05 or val > 0.60:
                        response_text = "❌ *Error:* Max boost must be between 0.05 (+5%) and 0.60 (+60%)."
                    else:
                        if "chaos" not in self.config or not isinstance(self.config["chaos"], dict):
                            self.config["chaos"] = {}
                        self.config["chaos"]["max_boost_pct"] = round(val, 2)
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Max Chaos Alpha Boost updated to `+{val*100:.0f}%`!* Step 1 & 2 attractor hits will scale up to +{val*100:.0f}%."
                except ValueError:
                    response_text = "❌ *Error:* Value must be a valid number (e.g. 0.35 or 35%)."
        elif command in ("/set_chaos_thresholds", "/chaos_thresholds"):
            if len(args) < 3:
                response_text = (
                    "❌ *Usage:* `/set_chaos_thresholds <high_cutoff> <med_cutoff> <defend_cutoff>`\n"
                    "Example: `/set_chaos_thresholds 0.65 0.56 0.42`"
                )
            else:
                try:
                    h_th = float(args[0].replace("%", ""))
                    m_th = float(args[1].replace("%", ""))
                    d_th = float(args[2].replace("%", ""))
                    if h_th > 1.0:
                        h_th /= 100.0
                    if m_th > 1.0:
                        m_th /= 100.0
                    if d_th > 1.0:
                        d_th /= 100.0

                    if not (0.0 < d_th < m_th < h_th <= 1.0):
                        response_text = "❌ *Error:* Thresholds must satisfy `0.0 < defend < med < high <= 1.0`."
                    else:
                        if "chaos" not in self.config or not isinstance(self.config["chaos"], dict):
                            self.config["chaos"] = {}
                        self.config["chaos"]["boost_threshold_high"] = round(h_th, 2)
                        self.config["chaos"]["boost_threshold_med"] = round(m_th, 2)
                        self.config["chaos"]["defend_threshold"] = round(d_th, 2)
                        self.save_config_file()
                        self.save_status()
                        response_text = (
                            f"✅ *Chaos Confidence Thresholds Updated & Saved!*\n"
                            f"• High Boost Cutoff: `{h_th*100:.0f}%`\n"
                            f"• Mild Boost Cutoff: `{m_th*100:.0f}%`\n"
                            f"• Defensive Cutoff: `{d_th*100:.0f}%`"
                        )
                except ValueError:
                    response_text = "❌ *Error:* All threshold values must be valid numbers."
        elif command in ("/set_chaos_dampen", "/set_chaos_dampen_mult", "/chaos_dampen"):
            if not args:
                cur_d = float(self.config.get("chaos", {}).get("step_dampen_multiplier", 0.85))
                response_text = f"⚙️ *Current Step 1/2 Dampener:* `{cur_d:.2f}x`\nUsage: `/set_chaos_dampen <multiplier>` (e.g. `/set_chaos_dampen 0.85`)"
            else:
                try:
                    d_mult = float(args[0])
                    if d_mult < 0.50 or d_mult > 1.00:
                        response_text = "❌ *Error:* Dampener multiplier must be between 0.50 and 1.00."
                    else:
                        if "chaos" not in self.config or not isinstance(self.config["chaos"], dict):
                            self.config["chaos"] = {}
                        self.config["chaos"]["step_dampen_multiplier"] = round(d_mult, 2)
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Step 1/2 Dampener Multiplier updated to `{d_mult:.2f}x`!*"
                except ValueError:
                    response_text = "❌ *Error:* Multiplier must be a valid number."
        elif command in ("/chaos", "/toggle_chaos", "/chaos_classifier"):
            if args:
                arg_val = args[0].lower()
                if arg_val in ("on", "enable", "true", "1"):
                    enabled = True
                elif arg_val in ("off", "disable", "false", "0"):
                    enabled = False
                else:
                    enabled = not bool(self.config.get("chaos", {}).get("enabled", True))
            else:
                enabled = not bool(self.config.get("chaos", {}).get("enabled", True))

            if "chaos" not in self.config or not isinstance(self.config["chaos"], dict):
                self.config["chaos"] = {}
            self.config["chaos"]["enabled"] = enabled
            self.save_config_file()
            self.save_status()
            st_str = "🟢 *ENABLED (Phase-space trajectory classifier & dynamic stake advisor active)*" if enabled else "🔴 *DISABLED (Standard staking progression only)*"
            response_text = f"🦋 *Chaos Step Classifier & Dynamic Staking:* {st_str}"
        elif command in ("/sg_status", "/settlement_guard", "/sg"):
            response_text = self.sg_status_report()
        elif command in ("/sg_clear", "/sg_reset", "/sg_unfreeze"):
            response_text = self.sg_clear_freeze()
        elif command in ("/forensic", "/forensic_audit", "/loss_audit", "/cold_forensic"):
            # Optional hist_max override: /forensic 15
            hist_max = 15
            if args:
                try:
                    hist_max = max(8, min(30, int(float(args[0]))))
                except Exception:
                    hist_max = 15
            try:
                response_text = self.run_forensic_audit_report(hist_max=hist_max)
            except Exception as _fe:
                response_text = f"❌ *Forensic audit error:* `{_fe}`"
        elif command in ("/cold_stats", "/cold_streak_stats", "/cold_tracker"):
            if hasattr(self, "cold_monitor") and self.cold_monitor:
                summary = self.cold_monitor.get_summary()
                status_rep = summary.get("status", {})
                risk_profile = summary.get("risk_profile", {})
                precursor_summary = summary.get("precursor_summary", {})
                traps = summary.get("traps_detected", {})

                dist = status_rep.get("streak_distribution", {})
                dist_str = f"Short(<6): `{dist.get('short', 0)}` | Med(6-8): `{dist.get('medium', 0)}` | Long(9-11): `{dist.get('long', 0)}` | Extreme(12+): `{dist.get('extreme', 0)}`"

                response_text = (
                    f"❄️ *COLD PRE-HIT METRICS & PATTERN MINING* ❄️\n\n"
                    f"• *Historical Cold Streaks Indexed:* `{status_rep.get('total_streaks_recorded', 0)}`\n"
                    f"• *Current In-Flight Cold Streak:* `{status_rep.get('current_in_flight_cold_streak', 0)} rounds`\n"
                    f"• *Current Hot Surge Track:* `{status_rep.get('current_hot_surge_hits', 0)} consecutive hits`\n"
                    f"• *Distribution:* {dist_str}\n\n"
                    f"📊 *Learned Transition Probabilities:*\n"
                    f"  • P(Class 6+ Cold): `{risk_profile.get('p_class_6_plus', 0.0)*100:.1f}%`\n"
                    f"  • P(Class 9+ Cold): `{risk_profile.get('p_class_9_plus', 0.0)*100:.1f}%`\n"
                    f"  • P(Class 12+ Catastrophe): `{risk_profile.get('p_class_12_plus', 0.0)*100:.1f}%`\n\n"
                    f"🛡️ *Pre-Cursor Traps & Safety Alarms:*\n"
                    f"  • False Flag Traps Detected: `{traps.get('false_flag_traps', 0)}`\n"
                    f"  • Catastrophic Pre-cursors: `{traps.get('catastrophic_traps', 0)}`\n"
                    f"  • Active Precursor Patterns: `{precursor_summary.get('patterns_recorded', 0)}` (Evaluations: `{precursor_summary.get('total_evaluations', 0)}`)\n"
                    f"  • Safe Dynamic T Range: `{self.cold_monitor.min_safe_t} <= T <= {self.cold_monitor.max_safe_t}`"
                )
            else:
                response_text = "❌ *Error:* ColdPreHitMonitor not initialized on BettingManager."
        elif command in ("/cold_advice", "/streak_advice", "/cold_recommendation"):
            if hasattr(self, "cold_monitor") and self.cold_monitor:
                adv = self.cold_monitor.advise_entry_and_staking(
                    engine=self.engine,
                    proposed_stake=self.engine.base_unit if hasattr(self.engine, "base_unit") else 1.0,
                    available_balance=self.current_balance,
                    base_T=self.engine.base_T,
                    current_T=self.engine.current_T,
                    base_M=self.engine.base_M,
                    current_M=self.engine.current_M,
                    stake_floor=getattr(self, "min_stake", 1.0),
                    max_start_stake_cap=self.max_start_stake_cap
                )
                response_text = (
                    f"❄️ *COLD & HOT STREAK INTELLIGENCE ADVISORY* ❄️\n\n"
                    f"• *Risk Tier:* `{adv.get('risk_tier')}`\n"
                    f"• *Advised Stake:* `{adv.get('advised_stake'):.2f} KES` (Multiplier: `{adv.get('stake_multiplier'):.2f}x`)\n"
                    f"• *Dynamic T Recommendation:* `T = {adv.get('advised_T')}` (Adjustment: `{adv.get('t_adjustment'):+d}`)\n"
                    f"• *Solvency Invariant Gate Passed:* `{'🟢 YES' if adv.get('solvency_verified') else '🔴 NO'}`\n\n"
                    f"📝 *Diagnostic Analysis:*\n{adv.get('explanation')}"
                )
            else:
                response_text = "❌ *Error:* ColdPreHitMonitor not initialized on BettingManager."
        elif command in ("/recalibrate_cold", "/recalibrate_cold_monitor", "/retrain_cold"):
            if hasattr(self, "cold_monitor") and self.cold_monitor:
                self.cold_monitor.recalibrate()
                summary = self.cold_monitor.get_summary()
                status_rep = summary.get("status", {})
                precursor_summary = summary.get("precursor_summary", {})
                response_text = (
                    f"🎯 *COLD PRE-HIT MODEL RECALIBRATED* 🎯\n\n"
                    f"• *Total Cold Streaks Re-indexed:* `{status_rep.get('total_streaks_recorded', 0)}`\n"
                    f"• *Precursor Trajectories Mined:* `{precursor_summary.get('patterns_recorded', 0)}`\n"
                    f"• *Status:* Saved to `cold_streak_model.json` and active."
                )
            else:
                response_text = "❌ *Error:* ColdPreHitMonitor not initialized on BettingManager."
        elif command in ("/cold_monitor", "/toggle_cold_monitor"):
            if hasattr(self, "cold_monitor") and self.cold_monitor:
                if args:
                    arg_val = args[0].lower()
                    if arg_val in ("on", "enable", "true", "1"):
                        self.cold_monitor.enabled = True
                    elif arg_val in ("off", "disable", "false", "0"):
                        self.cold_monitor.enabled = False
                    else:
                        self.cold_monitor.enabled = not self.cold_monitor.enabled
                else:
                    self.cold_monitor.enabled = not self.cold_monitor.enabled

                if "cold_monitor" not in self.config or not isinstance(self.config["cold_monitor"], dict):
                    self.config["cold_monitor"] = {}
                self.config["cold_monitor"]["enabled"] = self.cold_monitor.enabled
                self.save_config_file()
                self.save_status()
                st_str = "🟢 *ENABLED*" if self.cold_monitor.enabled else "🔴 *DISABLED*"
                response_text = f"❄️ *Cold Pre-Hit Monitor & Dynamic T Advisor:* {st_str}"
            else:
                response_text = "❌ *Error:* ColdPreHitMonitor not initialized on BettingManager."
        elif command in ("/reload_config", "/hot_reload_config", "/load_config"):
            success, msg = self.reload_config_from_disk()
            response_text = msg
        elif command in ("/check_config", "/config_drift", "/drift"):
            drift, msg = self.check_config_drift(notify_telegram=False)
            if drift:
                response_text = msg
            else:
                cfg_path = getattr(self, "config_file_path", "config_enhanced.yaml")
                last_mt = getattr(self, "_last_config_mtime", None)
                mt_str = datetime.fromtimestamp(last_mt).strftime("%Y-%m-%d %H:%M:%S") if last_mt else "Startup"
                response_text = (
                    f"🟢 *CONFIGURATION IN SYNC* 🟢\n\n"
                    f"• *File:* `{cfg_path}`\n"
                    f"• *Last Synced:* `{mt_str}`\n"
                    f"• *Status:* Live memory parameters match disk configuration file exactly."
                )
        elif command in ("/reset_flows", "/clear_flows", "/reset_external_flows"):
            self.total_external_deposits = 0.0
            self.total_external_withdrawals = 0.0
            self._last_external_delta = 0.0
            self._last_external_event_time = None
            self._last_balance_event_type = "INITIALIZED"
            self.save_status()
            response_text = (
                "🧹 *EXTERNAL FLOW COUNTERS RESET* 🧹\n\n"
                "• *External Deposits:* `0.00 KES`\n"
                "• *External Withdrawals:* `0.00 KES`\n"
                "• *Status:* Flow discrepancy tracking cleared and synchronized to current ledger balance."
            )
        elif command in ("/reload", "/trigger_reload", "/force_reload"):
            if hasattr(self, "scraper") and self.scraper:
                self.scraper._manual_reload_in_progress = True
                self.scraper._manual_reload_chat_id = chat_id
                asyncio.create_task(self.scraper._force_reload())
                response_text = (
                    "🔄 *MANUAL RELOAD INITIATED!* 🔄\n\n"
                    "• Force-reloaded the browser/game environment.\n"
                    "• Re-initializing target environment layout...\n"
                    "• System is waiting for the WebSocket live stream response to confirm it is live."
                )
            else:
                response_text = "❌ *Error:* Scraper instance is not connected to BettingManager."

        elif command in ("/injector", "/toggle_injector", "/final_stake_injector"):
            if not hasattr(self, "injector") or not self.injector:
                response_text = "❌ *Error:* FinalStakeInjector is not initialized on BettingManager."
            else:
                if args:
                    arg_val = args[0].lower()
                    if arg_val in ("on", "enable", "true", "1"):
                        enabled = True
                    elif arg_val in ("off", "disable", "false", "0"):
                        enabled = False
                    else:
                        enabled = not bool(self.injector.enabled)
                else:
                    enabled = not bool(self.injector.enabled)

                self.injector.enabled = enabled
                if "injector" not in self.config or not isinstance(self.config["injector"], dict):
                    self.config["injector"] = {}
                self.config["injector"]["enabled"] = enabled
                self.save_config_file()
                self.save_status()
                st_str = "🟢 *ENABLED (Deep-Martingale Turbo Profit Exploit Active)*" if enabled else "🔴 *DISABLED (Standard staking progression only)*"
                response_text = (
                    f"💉 *FINAL STAKE INJECTOR MODULE*\n\n"
                    f"• *Status:* {st_str}\n"
                    f"• *Trigger:* `>= {self.injector.trigger_after_losses}` primary consecutive losses\n"
                    f"• *Start Stake:* `{self.injector.start_stake_base}` KES (Scaled: `{self.injector.start_stake_scaled}` KES)\n"
                    f"• *Max Bets:* `{self.injector.max_injection_bets}` consecutive wagers\n"
                    f"• *Min Balance Floor:* `{self.injector.min_balance_required}` KES"
                )

        elif command in ("/injector_status", "/injector_audit", "/injector_telemetry"):
            if hasattr(self, "injector") and self.injector:
                bal = self.dry_run_balance if self.dry_run else (self.current_balance or self.real_balance or 0.0)
                response_text = self.injector.format_telegram_status(available_balance=Decimal(str(bal)))
            else:
                response_text = "❌ *Error:* FinalStakeInjector is not initialized on BettingManager."

        elif command in ("/set_injector_trigger", "/injector_trigger"):
            if not hasattr(self, "injector") or not self.injector:
                response_text = "❌ *Error:* FinalStakeInjector is not initialized."
            elif not args:
                cur_t = self.injector.trigger_after_losses
                response_text = f"⚙️ *Current Injector Trigger:* `>= {cur_t}` losses\nUsage: `/set_injector_trigger <losses>` (e.g. `/set_injector_trigger 5`)"
            else:
                try:
                    val = int(args[0])
                    if val < 0 or val > 15:
                        response_text = "❌ *Error:* Trigger after losses must be between 0 and 15."
                    else:
                        self.injector.trigger_after_losses = val
                        if "injector" not in self.config or not isinstance(self.config["injector"], dict):
                            self.config["injector"] = {}
                        self.config["injector"]["trigger_after_losses"] = val
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Injector Trigger updated!* Injection activates after `{val}` consecutive primary losses."
                except ValueError:
                    response_text = "❌ *Error:* Losses must be a valid integer."

        elif command in ("/set_injector_stake", "/injector_stake"):
            if not hasattr(self, "injector") or not self.injector:
                response_text = "❌ *Error:* FinalStakeInjector is not initialized."
            elif not args:
                cur_s = self.injector.start_stake_base
                response_text = f"⚙️ *Current Base Injection Stake:* `{cur_s}` KES\nUsage: `/set_injector_stake <amount>` (e.g. `/set_injector_stake 25`)"
            else:
                try:
                    val = float(args[0])
                    if val < 1.0 or val > 1000.0:
                        response_text = "❌ *Error:* Stake must be between 1.0 and 1,000.0 KES."
                    else:
                        self.injector.start_stake_base = Decimal(str(val))
                        if "injector" not in self.config or not isinstance(self.config["injector"], dict):
                            self.config["injector"] = {}
                        self.config["injector"]["start_stake"] = val
                        self._sync_injector_balance()
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Injector Base Stake updated to `{val:.2f} KES`!* (Scaled stake: `{self.injector.start_stake_scaled}` KES)"
                except ValueError:
                    response_text = "❌ *Error:* Amount must be a valid number."

        elif command in ("/set_injector_depth", "/injector_depth", "/set_injector_bets"):
            if not hasattr(self, "injector") or not self.injector:
                response_text = "❌ *Error:* FinalStakeInjector is not initialized."
            elif not args:
                cur_d = self.injector.max_injection_bets
                response_text = f"⚙️ *Current Max Injection Bets:* `{cur_d}` bets\nUsage: `/set_injector_depth <bets>` (e.g. `/set_injector_depth 6`)"
            else:
                try:
                    val = int(args[0])
                    if val < 1 or val > 12:
                        response_text = "❌ *Error:* Max injection bets must be between 1 and 12."
                    else:
                        self.injector.max_injection_bets = val
                        if "injector" not in self.config or not isinstance(self.config["injector"], dict):
                            self.config["injector"] = {}
                        self.config["injector"]["max_injection_bets"] = val
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Max Injection Bets updated to `{val}`!*"
                except ValueError:
                    response_text = "❌ *Error:* Value must be a valid integer."

        elif command in ("/injector_resolve", "/resolve_injector"):
            if not hasattr(self, "injector") or not self.injector:
                response_text = "❌ *Error:* FinalStakeInjector is not initialized."
            elif not args:
                response_text = "❌ *Usage:* `/injector_resolve <win|loss|void|reset>`"
            else:
                outcome_arg = args[0].lower()
                if outcome_arg == "reset":
                    self.injector.abort_sequence("Manually reset by user")
                    self.save_status()
                    response_text = "✅ *Injector State Manually Reset to ABORTED/IDLE!*"
                elif outcome_arg not in ("win", "loss", "void"):
                    response_text = "❌ *Error:* Outcome must be 'win', 'loss', 'void', or 'reset'."
                else:
                    if getattr(self.injector, "state", None) == InjectorState.FROZEN:
                        ok, msg = self.injector.manual_resolve(outcome=outcome_arg)
                    else:
                        pending_id = self.injector.pending_bet.bet_id if self.injector.pending_bet else None
                        inj_amt = Decimal(self.injector.pending_bet.injection_stake) if self.injector.pending_bet else Decimal("0")
                        self.injector.settle(outcome=outcome_arg, injected_amount=inj_amt, bet_id=pending_id)
                        ok, msg = True, f"Manual resolution '{outcome_arg}' applied."
                    self.save_status()
                    response_text = f"✅ *Injector State Manually Resolved!* {msg}"

        elif command in ("/reconcile_unknown", "/reconcile"):
            if len(args) < 2:
                response_text = "❌ *Usage:* `/reconcile_unknown <P1|P2> <accepted|rejected> [evidence]`"
            else:
                pid = args[0].upper()
                verdict = args[1].lower()
                if verdict not in ("accepted", "rejected"):
                    response_text = "❌ *Error:* Verdict must be `accepted` or `rejected`."
                else:
                    ev = " ".join(args[2:]).strip() or f"telegram_manual_{verdict}"
                    res = self.reconcile_unknown_order(
                        pid,
                        order_was_accepted=(verdict == "accepted"),
                        evidence=ev,
                    )
                    self.save_status()
                    if res.get("ok"):
                        response_text = (
                            f"✅ *UNKNOWN Order Reconciled*\n"
                            f"• Panel: `{res['panel_id']}` | Order: `{res['order_id']}`\n"
                            f"• State: `{res['order_state']}` | Lock Cleared: `{res['panel_lock_cleared']}`"
                        )
                    else:
                        response_text = f"❌ *Reconcile failed:* {res.get('error')}"

        elif command in ("/intel", "/toggle_intel", "/intelligence"):
            if not hasattr(self, "injector") or not self.injector:
                response_text = "❌ *Error:* FinalStakeInjector is not initialized."
            elif not hasattr(self.injector, "advisor") or not self.injector.advisor:
                response_text = "❌ *Error:* InjectorIntelligenceAdvisor is not initialized."
            elif not args:
                cur = bool(self.injector.advisor.enabled)
                nxt = not cur
                self.injector.advisor.enabled = nxt
                if "injector" not in self.config or not isinstance(self.config["injector"], dict):
                    self.config["injector"] = {}
                if "intelligence" not in self.config["injector"] or not isinstance(self.config["injector"]["intelligence"], dict):
                    self.config["injector"]["intelligence"] = {}
                self.config["injector"]["intelligence"]["enabled"] = nxt
                self.save_config_file()
                self.save_status()
                st_str = "🟢 *ENABLED*" if nxt else "🔴 *DISABLED*"
                response_text = f"🧠 *Injector Intelligence Advisor is now {st_str}!*"
            else:
                sub = args[0].lower()
                if sub in ("on", "1", "true", "enable", "enabled"):
                    self.injector.advisor.enabled = True
                    st = True
                elif sub in ("off", "0", "false", "disable", "disabled"):
                    self.injector.advisor.enabled = False
                    st = False
                else:
                    st = not self.injector.advisor.enabled
                    self.injector.advisor.enabled = st
                if "injector" not in self.config or not isinstance(self.config["injector"], dict):
                    self.config["injector"] = {}
                if "intelligence" not in self.config["injector"] or not isinstance(self.config["injector"]["intelligence"], dict):
                    self.config["injector"]["intelligence"] = {}
                self.config["injector"]["intelligence"]["enabled"] = st
                self.save_config_file()
                self.save_status()
                st_str = "🟢 *ENABLED*" if st else "🔴 *DISABLED*"
                response_text = f"🧠 *Injector Intelligence Advisor is now {st_str}!*"

        elif command in ("/intel_status", "/intel_report"):
            if not hasattr(self, "injector") or not self.injector or not getattr(self.injector, "advisor", None):
                response_text = "❌ *Error:* InjectorIntelligenceAdvisor is not available."
            else:
                adv = self.injector.advisor
                summ = adv.get_summary()
                st_str = "🟢 ENABLED" if summ.get("enabled") else "🔴 DISABLED"
                t1 = "🟢 ON" if summ.get("adaptive_trigger_enabled") else "🔴 OFF"
                t2 = "🟢 ON" if summ.get("adaptive_boost_enabled") else "🔴 OFF"
                t3 = "🟢 ON" if summ.get("adaptive_reserve_enabled") else "🔴 OFF"
                tb = summ.get("bounds", {}).get("trigger", [3, 8])
                bb = summ.get("bounds", {}).get("boost", [0.85, 1.20, 1.50])
                eb = summ.get("bounds", {}).get("envelope", [0.85, 1.30])
                weights = summ.get("weights", {})
                w_lines = "\n".join([f"    • `{k}`: {v*100:.1f}%" for k, v in weights.items()])
                
                response_text = (
                    f"🧠 *Injector Intelligence Advisor Report* 🧠\n\n"
                    f"• *Status:* `{st_str}`\n"
                    f"• *Tier 1 (Adaptive Trigger):* `{t1}` (Range: `{tb[0]}-{tb[1]}` losses)\n"
                    f"• *Tier 2 (Stake Boost):* `{t2}` (Min: `{bb[0]}x`, Mid: `{bb[1]}x`, Max: `{bb[2]}x`)\n"
                    f"• *Tier 3 (Reserve Headroom):* `{t3}` (Envelope: `{eb[0]}x - {eb[1]}x`)\n"
                    f"• *Telemetry Count:* `{summ.get('telemetry_count', 0)}` records (Win Rate: `{summ.get('win_rate', 0.0)*100:.1f}%`)\n"
                    f"• *Calibrated Multipliers:* `{len(summ.get('calibrated_multipliers', {}))}` regime-buckets active\n\n"
                    f"📊 *Signal Weight Allocation:*\n{w_lines}\n\n"
                    f"💡 *Commands:* `/intel_trigger`, `/intel_boost`, `/intel_reserve`, `/set_intel_bounds`, `/intel_recalibrate`"
                )

        elif command in ("/intel_trigger", "/intel_tier1"):
            if not hasattr(self, "injector") or not self.injector or not getattr(self.injector, "advisor", None):
                response_text = "❌ *Error:* Injector Advisor is not initialized."
            elif not args:
                nxt = not self.injector.advisor.adaptive_trigger_enabled
                self.injector.advisor.adaptive_trigger_enabled = nxt
                st_str = "🟢 *ENABLED*" if nxt else "🔴 *DISABLED*"
                response_text = f"⚡ *Tier 1 Adaptive Trigger is now {st_str}!*"
            else:
                sub = args[0].lower()
                st = sub in ("on", "1", "true", "enable")
                self.injector.advisor.adaptive_trigger_enabled = st
                st_str = "🟢 *ENABLED*" if st else "🔴 *DISABLED*"
                response_text = f"⚡ *Tier 1 Adaptive Trigger is now {st_str}!*"

        elif command in ("/intel_boost", "/intel_tier2"):
            if not hasattr(self, "injector") or not self.injector or not getattr(self.injector, "advisor", None):
                response_text = "❌ *Error:* Injector Advisor is not initialized."
            elif not args:
                nxt = not self.injector.advisor.adaptive_boost_enabled
                self.injector.advisor.adaptive_boost_enabled = nxt
                st_str = "🟢 *ENABLED*" if nxt else "🔴 *DISABLED*"
                response_text = f"🚀 *Tier 2 Adaptive Boost is now {st_str}!*"
            else:
                sub = args[0].lower()
                st = sub in ("on", "1", "true", "enable")
                self.injector.advisor.adaptive_boost_enabled = st
                st_str = "🟢 *ENABLED*" if st else "🔴 *DISABLED*"
                response_text = f"🚀 *Tier 2 Adaptive Boost is now {st_str}!*"

        elif command in ("/intel_reserve", "/intel_tier3"):
            if not hasattr(self, "injector") or not self.injector or not getattr(self.injector, "advisor", None):
                response_text = "❌ *Error:* Injector Advisor is not initialized."
            elif not args:
                nxt = not self.injector.advisor.adaptive_reserve_enabled
                self.injector.advisor.adaptive_reserve_enabled = nxt
                st_str = "🟢 *ENABLED*" if nxt else "🔴 *DISABLED*"
                response_text = f"🛡️ *Tier 3 Reserve Modulation is now {st_str}!*"
            else:
                sub = args[0].lower()
                st = sub in ("on", "1", "true", "enable")
                self.injector.advisor.adaptive_reserve_enabled = st
                st_str = "🟢 *ENABLED*" if st else "🔴 *DISABLED*"
                response_text = f"🛡️ *Tier 3 Reserve Modulation is now {st_str}!*"

        elif command in ("/set_intel_bounds", "/intel_bounds"):
            if not hasattr(self, "injector") or not self.injector or not getattr(self.injector, "advisor", None):
                response_text = "❌ *Error:* Injector Advisor is not initialized."
            elif len(args) < 2:
                adv = self.injector.advisor
                response_text = (
                    f"⚙️ *Current Intel Bounds:*\n"
                    f"  • Trigger: `{adv.trigger_min} - {adv.trigger_max}` losses\n"
                    f"  • Boost: `{adv.boost_min}x / {adv.boost_mid}x / {adv.boost_max}x`\n"
                    f"  • Envelope: `{adv.envelope_min}x - {adv.envelope_max}x`\n\n"
                    f"Usage: `/set_intel_bounds <t_min> <t_max> [b_min] [b_mid] [b_max] [e_min] [e_max]`\n"
                    f"Example: `/set_intel_bounds 3 7 0.85 1.25 1.50 0.85 1.30`"
                )
            else:
                try:
                    t_min = int(args[0])
                    t_max = int(args[1])
                    b_min = float(args[2]) if len(args) > 2 else None
                    b_mid = float(args[3]) if len(args) > 3 else None
                    b_max = float(args[4]) if len(args) > 4 else None
                    e_min = float(args[5]) if len(args) > 5 else None
                    e_max = float(args[6]) if len(args) > 6 else None
                    self.injector.advisor.set_bounds(
                        trigger_min=t_min,
                        trigger_max=t_max,
                        boost_min=b_min,
                        boost_mid=b_mid,
                        boost_max=b_max,
                        envelope_min=e_min,
                        envelope_max=e_max,
                    )
                    adv = self.injector.advisor
                    response_text = (
                        f"✅ *Injector Intelligence Bounds Updated!*\n"
                        f"  • Trigger: `{adv.trigger_min} - {adv.trigger_max}`\n"
                        f"  • Boost: `{adv.boost_min}x / {adv.boost_mid}x / {adv.boost_max}x`\n"
                        f"  • Envelope: `{adv.envelope_min}x - {adv.envelope_max}x`"
                    )
                except Exception as b_err:
                    response_text = f"❌ *Error setting bounds:* {b_err}"

        elif command in ("/set_intel_weights", "/intel_weights"):
            if not hasattr(self, "injector") or not self.injector or not getattr(self.injector, "advisor", None):
                response_text = "❌ *Error:* Injector Advisor is not initialized."
            elif not args:
                w = self.injector.advisor.weights
                w_str = "\n".join([f"  • `{k}`: {v*100:.1f}%" for k, v in w.items()])
                response_text = (
                    f"📊 *Current Injector Signal Weights:*\n{w_str}\n\n"
                    f"Usage: `/set_intel_weights key=val key2=val2 ...`\n"
                    f"Example: `/set_intel_weights composite_strength=0.30 nro_disparity=0.25`"
                )
            else:
                try:
                    upd = {}
                    for a in args:
                        if "=" in a:
                            k, v = a.split("=", 1)
                            upd[k.strip()] = float(v.strip())
                    if not upd:
                        response_text = "❌ *Usage:* `/set_intel_weights key=val ...`"
                    else:
                        new_w = self.injector.advisor.set_weights(upd)
                        w_str = "\n".join([f"  • `{k}`: {v*100:.1f}%" for k, v in new_w.items()])
                        response_text = f"✅ *Injector Signal Weights Updated:*\n{w_str}"
                except Exception as w_err:
                    response_text = f"❌ *Error setting weights:* {w_err}"

        elif command in ("/intel_recalibrate", "/intel_recal"):
            if not hasattr(self, "injector") or not self.injector or not getattr(self.injector, "advisor", None):
                response_text = "❌ *Error:* Injector Advisor is not initialized."
            else:
                cnt, cal = self.injector.advisor.recalibrate()
                response_text = (
                    f"🔄 *Injector Intelligence Advisor Recalibrated!*\n\n"
                    f"• *Evaluated Telemetry Records:* `{cnt}`\n"
                    f"• *Active Calibrated Buckets:* `{len(cal)}`\n"
                    f"• *Sample Calibration Multipliers:*\n"
                    + "\n".join([f"  • `{k}`: {v:.3f}x" for k, v in list(cal.items())[:6]])
                )

        elif command in ("/intel_telemetry", "/intel_log"):
            if not hasattr(self, "injector") or not self.injector or not getattr(self.injector, "advisor", None):
                response_text = "❌ *Error:* Injector Advisor is not initialized."
            else:
                limit = int(args[0]) if args and args[0].isdigit() else 5
                recs = self.injector.advisor.get_recent_telemetry(limit=min(20, limit))
                if not recs:
                    response_text = "ℹ️ *No injector telemetry records recorded yet.*"
                else:
                    lines = []
                    for r in recs:
                        won_sym = "✅ WIN" if r.get("won") else "❌ LOSS"
                        ts = r.get("timestamp", "")[:19].replace("T", " ")
                        stk = r.get("effective_stake", 0)
                        mult = r.get("stake_multiplier", 1.0)
                        trig = r.get("adaptive_trigger", 0)
                        lines.append(f"• `{ts}` | {won_sym} | Trigger: `{trig}` | Mult: `{mult:.2f}x` ({stk} KES)")
                    response_text = f"📋 *Last {len(recs)} Injector Telemetry Decisions:*\n\n" + "\n".join(lines)
        
        elif command in ("/run", "/start_app"):
            if hasattr(self, "scraper") and self.scraper:
                self.scraper.system_mode = "RUNNING"
                self.auto_bet_enabled = True
                self.is_stop_loss_locked = False
                self.is_profit_target_locked = False
                self.session_lock_reason = ""
                self.engine.session_active = True
                if "bot" not in self.config:
                    self.config["bot"] = {}
                self.config["bot"]["auto_bet"] = True
                self.save_config_file()
                self.save_status()
                response_text = (
                    "🟢 *System Mode: RUNNING* 🟢\n\n"
                    "• Scraper stream scanning is *ACTIVE*.\n"
                    "• Health auditing and heartbeats are *ACTIVE*.\n"
                    "• Session locks cleared / reset.\n"
                    "• Automated Betting is **ENABLED**."
                )
            else:
                response_text = "❌ *Error:* Scraper instance is not connected."

        elif command in ("/unlock", "/reset_session", "/reset_locks", "/clear_locks"):
            self.is_stop_loss_locked = False
            self.is_profit_target_locked = False
            self.session_lock_reason = ""
            self.engine.session_active = True
            self.engine.profit = 0.0
            self.engine.martingale_step = 0
            self.engine.active_bet_sequence = False
            self.auto_bet_enabled = True
            if "bot" in self.config:
                self.config["bot"]["auto_bet"] = True
            self.last_signal = "WAIT"
            self.last_reason = "Session locks manually reset via command."
            self.save_config_file()
            self.save_status()
            response_text = (
                "🔓 *SESSION LOCKS CLEARED & RESET* 🔓\n\n"
                "• Stop-Loss Lock: *RELEASED*\n"
                "• Profit-Target Lock: *RELEASED*\n"
                "• Session Active: *TRUE*\n"
                "• Session Profit: `0.00 KES` (Reset)\n"
                "• Auto-Betting: *ENABLED*\n"
                "• Sequence Step: `0` (Idle)\n"
                "• Ready for fresh betting operations."
            )

        elif command in ("/stop", "/stop_app"):
            if hasattr(self, "scraper") and self.scraper:
                self.scraper.system_mode = "STOPPED"
                self.auto_bet_enabled = False
                if "bot" not in self.config:
                    self.config["bot"] = {}
                self.config["bot"]["auto_bet"] = False
                self.save_config_file()
                self.save_status()
                response_text = (
                    "🔴 *System Mode: STOPPED* 🔴\n\n"
                    "• Scraper stream scanning is suspended.\n"
                    "• Automated Betting is **DISABLED**."
                )
            else:
                response_text = "❌ *Error:* Scraper instance is not connected."

        elif command == "/sleep":
            if hasattr(self, "scraper") and self.scraper:
                self.scraper.system_mode = "SLEEP"
                self.auto_bet_enabled = False
                if "bot" not in self.config:
                    self.config["bot"] = {}
                self.config["bot"]["auto_bet"] = False
                self.save_config_file()
                self.save_status()
                response_text = (
                    "💤 *System Mode: SLEEP (Standby)* 💤\n\n"
                    "• Scraper stream scanning and health checks are suspended.\n"
                    "• Automated Betting is **DISABLED**.\n"
                    "• All automatic Telegram alerts/notifications are silenced.\n"
                    "• Send `/run` to wake up the system."
                )
            else:
                response_text = "❌ *Error:* Scraper instance is not connected."

        elif command in ("/scrape_only", "/scraping_only"):
            if hasattr(self, "scraper") and self.scraper:
                self.scraper.system_mode = "SCRAPING_ONLY"
                self.auto_bet_enabled = False
                if "bot" not in self.config:
                    self.config["bot"] = {}
                self.config["bot"]["auto_bet"] = False
                self.save_config_file()
                self.save_status()
                response_text = (
                    "📊 *System Mode: SCRAPING ONLY* 📊\n\n"
                    "• Scraper stream scanning is *ACTIVE* and collecting statistics.\n"
                    "• Automated Betting is **DISABLED**."
                )
            else:
                response_text = "❌ *Error:* Scraper instance is not connected."

        elif command in ("/recovery", "/recovery_toggle", "/toggle_recovery", "/recovery_on", "/recovery_off"):
            if command == "/recovery_on":
                self.recovery_enabled = True
            elif command == "/recovery_off":
                self.recovery_enabled = False
            elif args:
                self.recovery_enabled = args[0].lower() in ("on", "true", "1", "enable", "enabled")
            else:
                self.recovery_enabled = not self.recovery_enabled

            if "control" not in self.config:
                self.config["control"] = {}
            self.config["control"]["recovery_enabled"] = self.recovery_enabled
            self.save_config_file()
            self.save_status()
            
            st_text = "🟢 *ENABLED*" if self.recovery_enabled else "🔴 *DISABLED*"
            response_text = (
                f"🎛️ *Recovery Betting Status:* {st_text}\n\n"
                f"• *Recovery Mode:* {'Active (Gated by Intelligent Layer)' if self.recovery_enabled else 'Blocked (Lost secondary stakes will not be absorbed)'}\n"
                f"• *Pending Recovery Stake:* `{self._pending_recovery_stake:.2f} KES`"
            )

        elif command in ("/test_recovery", "/simulate_recovery"):
            # Simulate a secondary panel loss and queue into pending recovery buffer without real money
            base_u = getattr(self.engine, "base_unit", 1.0)
            test_amount = min(10.0, 2.0 * base_u)
            if args and args[0].lower() in ("clear", "reset", "0"):
                self._pending_recovery_stake = 0.0
                self.save_status()
                response_text = "🔄 *Recovery Test Buffer Cleared:* Pending recovery stake reset to `0.00 KES`."
            else:
                if args:
                    try:
                        test_amount = max(1.0, float(args[0]))
                    except ValueError:
                        pass
                
                self._pending_recovery_stake += test_amount
                ctrl_cfg = self.config.get("control", {}) if isinstance(self.config.get("control"), dict) else {}
                max_rec_cap = float(ctrl_cfg.get("max_recovery_stake", max(5.0 * base_u, 50.0)))
                if self._pending_recovery_stake > max_rec_cap:
                    self._pending_recovery_stake = max_rec_cap
                self.save_status()

                response_text = (
                    f"🧪 *RECOVERY TEST MODE SIMULATION* 🧪\n\n"
                    f"• *Simulated Lost Stake:* `+{test_amount:.2f} KES`\n"
                    f"• *Total Pending Recovery Stake:* `{self._pending_recovery_stake:.2f} KES`\n"
                    f"• *Hard Cap Ceiling:* `{max_rec_cap:.2f} KES`\n"
                    f"• *Recovery Status:* `{'🟢 ENABLED' if self.recovery_enabled else '🔴 DISABLED'}`\n"
                    f"• *Gating Logic:* Waiting for verified BET signal from Intelligent Layer.\n"
                    f"• *Staging Rule:* Injections > `{3.0 * base_u:.2f} KES` will absorb 50% per verified win.\n\n"
                    f"💡 *Tip:* Send `/test_recovery clear` to reset the test buffer to 0.00 KES."
                )

        elif command in ("/panel1", "/panel1_toggle", "/toggle_panel1", "/panel1_on", "/panel1_off"):
            if command == "/panel1_on":
                self.panel1_enabled = True
            elif command == "/panel1_off":
                self.panel1_enabled = False
            elif args:
                self.panel1_enabled = args[0].lower() in ("on", "true", "1", "enable", "enabled")
            else:
                self.panel1_enabled = not self.panel1_enabled

            if "control" not in self.config:
                self.config["control"] = {}
            self.config["control"]["panel1_enabled"] = self.panel1_enabled
            self.save_config_file()
            self.save_status()

            st_text = "🟢 *ACTIVE*" if self.panel1_enabled else "🔴 *BLOCKED/MUTED*"
            response_text = (
                f"🎛️ *Primary Panel (#1) Status:* {st_text}\n\n"
                f"• *Panel #1 Wagers:* {'Will execute when AGM BET signal triggers' if self.panel1_enabled else 'Blocked from placing wagers'}\n"
                f"• *Current Streak:* `{self.engine.current_streak}` (T={self.engine.current_T})"
            )

        elif command in ("/panel2", "/panel2_toggle", "/toggle_panel2", "/panel2_on", "/panel2_off"):
            if command == "/panel2_on":
                self.panel2_enabled = True
            elif command == "/panel2_off":
                self.panel2_enabled = False
            elif args:
                self.panel2_enabled = args[0].lower() in ("on", "true", "1", "enable", "enabled")
            else:
                self.panel2_enabled = not self.panel2_enabled

            if "control" not in self.config:
                self.config["control"] = {}
            self.config["control"]["panel2_enabled"] = self.panel2_enabled
            self.save_config_file()
            self.save_status()

            st_text = "🟢 *ACTIVE*" if self.panel2_enabled else "🔴 *BLOCKED/MUTED*"
            response_text = (
                f"🎛️ *Secondary Panel (#2) Status:* {st_text}\n\n"
                f"• *Panel #2 Wagers:* {'Will execute upon regime shifts / compounding' if self.panel2_enabled else 'Blocked from placing wagers'}\n"
                f"• *Secondary State:* `{getattr(self, 'sec_state', 'IDLE')}` (Target Mode: `{self.secondary_target_mode.upper()}`)"
            )

        elif command in ("/block_panel", "/shut_panel", "/disable_panel"):
            if not args:
                response_text = "⚠️ *Usage:* `/block_panel <1 | 2 | both>` (e.g. `/block_panel 2` or `/block_panel both`)"
            else:
                target = args[0].lower()
                if target in ("1", "p1", "panel1", "primary"):
                    self.panel1_enabled = False
                    msg = "🔴 *Panel #1 (Primary) has been BLOCKED.*"
                elif target in ("2", "p2", "panel2", "secondary"):
                    self.panel2_enabled = False
                    msg = "🔴 *Panel #2 (Secondary) has been BLOCKED.*"
                elif target in ("both", "all", "1,2", "1&2"):
                    self.panel1_enabled = False
                    self.panel2_enabled = False
                    msg = "🔴 *BOTH Panels (Panel #1 and Panel #2) have been BLOCKED.*"
                else:
                    msg = "⚠️ *Invalid panel specification.* Use `1`, `2`, or `both`."

                if "control" not in self.config:
                    self.config["control"] = {}
                self.config["control"]["panel1_enabled"] = self.panel1_enabled
                self.config["control"]["panel2_enabled"] = self.panel2_enabled
                self.save_config_file()
                self.save_status()
                response_text = f"{msg}\n\n• Panel 1: {'🟢 ON' if self.panel1_enabled else '🔴 OFF'} | Panel 2: {'🟢 ON' if self.panel2_enabled else '🔴 OFF'}"

        elif command in ("/unblock_panel", "/enable_panel"):
            if not args:
                response_text = "⚠️ *Usage:* `/unblock_panel <1 | 2 | both>`"
            else:
                target = args[0].lower()
                if target in ("1", "p1", "panel1", "primary"):
                    self.panel1_enabled = True
                    msg = "🟢 *Panel #1 (Primary) has been UNBLOCKED.*"
                elif target in ("2", "p2", "panel2", "secondary"):
                    self.panel2_enabled = True
                    msg = "🟢 *Panel #2 (Secondary) has been UNBLOCKED.*"
                elif target in ("both", "all", "1,2", "1&2"):
                    self.panel1_enabled = True
                    self.panel2_enabled = True
                    msg = "🟢 *BOTH Panels have been UNBLOCKED.*"
                else:
                    msg = "⚠️ *Invalid panel specification.* Use `1`, `2`, or `both`."

                if "control" not in self.config:
                    self.config["control"] = {}
                self.config["control"]["panel1_enabled"] = self.panel1_enabled
                self.config["control"]["panel2_enabled"] = self.panel2_enabled
                self.save_config_file()
                self.save_status()
                response_text = f"{msg}\n\n• Panel 1: {'🟢 ON' if self.panel1_enabled else '🔴 OFF'} | Panel 2: {'🟢 ON' if self.panel2_enabled else '🔴 OFF'}"

        elif command in ("/set_secondary_target", "/set_sec_target", "/sec_target", "/set_sec_range", "/sec_range"):
            if not args:
                cur_min = getattr(self, "sec_target_min", 1.5)
                cur_max = getattr(self, "sec_target_max", None)
                max_str = f"{cur_max:.2f}x" if cur_max is not None else "100.0x (Open Dynamic)"
                response_text = (
                    f"🎯 *Secondary Panel Dynamic Target Configuration* 🎯\n\n"
                    f"• *Current Mode:* `{self.secondary_target_mode.upper()}`\n"
                    f"• *Active Evaluation Range:* `[{cur_min:.2f}x - {max_str}]`\n"
                    f"• *Current Target:* `{self.sec_target_multiplier:.2f}x`\n\n"
                    f"💡 *How to configure:*\n"
                    f"  • `/set_sec_target 3x` - Targets all classes from 1.5x to 3.0x dynamically\n"
                    f"  • `/set_sec_target 5x` - Targets all classes from 1.5x to 5.0x dynamically\n"
                    f"  • `/set_sec_range 1.5 3.0` - Custom min and max bounds\n"
                    f"  • `/set_sec_range 2.0 5.0` - Targets classes between 2.0x and 5.0x\n"
                    f"  • `/set_sec_target auto` - Open range (1.5x to 100.0x based on Neural Sieve)"
                )
            else:
                success = False
                # Case 1: Two numeric args passed (e.g. `/set_sec_range 1.5 3.0` or `/sec_target 1.5 5`)
                if len(args) >= 2:
                    try:
                        raw_min = args[0].lower().replace("x", "")
                        raw_max = args[1].lower().replace("x", "")
                        min_v = float(raw_min)
                        max_v = float(raw_max)
                        if min_v < 1.1 or max_v < min_v:
                            response_text = "❌ *Error:* Invalid range bounds. Min must be >= 1.1x and Max must be >= Min."
                        else:
                            self.sec_target_min = round(min_v, 2)
                            self.sec_target_max = round(max_v, 2)
                            self.secondary_target_mode = f"{self.sec_target_min:.1f}x-{self.sec_target_max:.1f}x"
                            success = True
                    except ValueError:
                        response_text = "❌ *Error:* Range bounds must be numeric multipliers."
                else:
                    raw_arg = args[0].lower().strip()
                    # Case 2: Range with hyphen (e.g. `1.5-3` or `1.5x-5x`)
                    if "-" in raw_arg:
                        parts = raw_arg.split("-")
                        try:
                            min_v = float(parts[0].replace("x", ""))
                            max_v = float(parts[1].replace("x", ""))
                            if min_v < 1.1 or max_v < min_v:
                                response_text = "❌ *Error:* Invalid range bounds. Min must be >= 1.1x and Max must be >= Min."
                            else:
                                self.sec_target_min = round(min_v, 2)
                                self.sec_target_max = round(max_v, 2)
                                self.secondary_target_mode = f"{self.sec_target_min:.1f}x-{self.sec_target_max:.1f}x"
                                success = True
                        except ValueError:
                            response_text = "❌ *Error:* Hyphenated range must contain valid numeric multipliers."
                    # Case 3: 'auto' or 'dynamic' or 'open'
                    elif raw_arg in ("auto", "dynamic", "open", "system", "all"):
                        self.sec_target_min = 1.5
                        self.sec_target_max = None
                        self.secondary_target_mode = "dynamic"
                        success = True
                    # Case 4: Single target ceiling (e.g. `3x`, `2x`, `5x`, `3`, `5`) -> sets min=1.5 and max=target
                    else:
                        clean_num = raw_arg.replace("x", "")
                        try:
                            target_val = float(clean_num)
                            if target_val < 1.5:
                                self.sec_target_min = target_val
                                self.sec_target_max = target_val
                                self.secondary_target_mode = f"{target_val:.1f}x"
                            else:
                                self.sec_target_min = 1.5
                                self.sec_target_max = target_val
                                self.secondary_target_mode = f"1.5x-{target_val:.1f}x"
                            success = True
                        except ValueError:
                            response_text = "⚠️ *Invalid input.* Use `3x`, `1.5-3.0`, `1.5 5.0`, or `auto`."

                if success:
                    # Select immediate preview target using the new range
                    self.sec_target_multiplier = max(
                        self.sec_target_min,
                        self.engine.select_secondary_panel_cashout(
                            min_target=self.sec_target_min,
                            max_target=self.sec_target_max
                        )
                    )
                    
                    if "control" not in self.config:
                        self.config["control"] = {}
                    self.config["control"]["secondary_target_mode"] = self.secondary_target_mode
                    self.config["control"]["sec_target_min"] = self.sec_target_min
                    self.config["control"]["sec_target_max"] = self.sec_target_max
                    self.save_config_file()
                    self.save_status()

                    all_classes = [1.5, 2.0, 2.5, 3.0, 5.0, 10.0, 20.0, 50.0, 100.0]
                    eff_max = self.sec_target_max or 100.0
                    in_range_classes = [f"{c:.1f}x" for c in all_classes if self.sec_target_min - 1e-4 <= c <= eff_max + 1e-4]
                    classes_str = ", ".join(in_range_classes) if in_range_classes else f"{self.sec_target_min:.1f}x - {eff_max:.1f}x"

                    response_text = (
                        f"🎯 *Secondary Panel Range Target Updated!* 🎯\n\n"
                        f"• *Mode / Setting:* `{self.secondary_target_mode.upper()}`\n"
                        f"• *Target Evaluation Range:* `[{self.sec_target_min:.2f}x - {eff_max:.2f}x]`\n"
                        f"• *Candidate Classes Monitored:* `{classes_str}`\n"
                        f"• *Current Best Candidate:* `{self.sec_target_multiplier:.2f}x` (Dynamically chosen by Pattern Sieve)\n"
                        f"• *Compounding Bets:* Flat 2.00x"
                    )

        elif command in ("/dual_panel", "/dual_panel_status", "/dual"):
            await self.update_balance()
            bal = self.current_balance if self.current_balance is not None else 10000.0
            p1_s, p2_s, eff_m, dyn_sl, p2_res, rat = self.engine.compute_dual_panel_parameters(bal)
            p1_cost = p1_s * ((2 ** eff_m) - 1)
            total_req = p1_cost + p2_res
            bare_min = getattr(self.engine, "bare_min_balance", 100.0)
            base_u = getattr(self.engine, "base_capital_unit", 64.0)
            sec_rounds = getattr(self.engine, "sec_reserve_rounds", 10)

            response_text = (
                f"⚖️ *DUAL-PANEL SELF-AWARE STAKING AUDIT* ⚖️\n\n"
                f"• *Current Account Balance:* `{bal:.2f} KES`\n"
                f"• *Configured Minimum Balance:* `{bare_min:.2f} KES`\n"
                f"• *Primary Unit Cost (Base 64):* `{base_u:.2f} KES`\n"
                f"• *Secondary Reserve Setting:* `{sec_rounds} rounds` ({p2_res:.2f} KES)\n\n"
                f"📊 *Panel #1 (Primary Martingale):*\n"
                f"  • Start Stake: `{p1_s:.2f} KES`\n"
                f"  • Max Depth M: `{eff_m}` steps\n"
                f"  • Sequence Max Cost: `{p1_cost:.2f} KES`\n"
                f"  • Dynamic Stop-Loss: `{dyn_sl:+.2f} KES`\n\n"
                f"📈 *Panel #2 (Secondary Exploitation):*\n"
                f"  • Start Stake (Synced to P1): `{p2_s:.2f} KES`\n"
                f"  • Dedicated Reserve ({sec_rounds} rounds): `{p2_res:.2f} KES`\n"
                f"  • Current Status: `{getattr(self, 'sec_state', 'IDLE')}`\n"
                f"  • Current Target: `{getattr(self, 'sec_target_multiplier', 2.0):.2f}x`\n\n"
                f"🛡️ *Capital Allocation:* Total Reserved: `{total_req:.2f} KES` | Buffer: `{max(0.0, bal - total_req):.2f} KES`\n"
                f"📝 *Mathematical Engine Rationale:*\n_{rat}_"
            )

        elif command in ("/set_bare_min_balance", "/set_bare_min", "/bare_min"):
            if not args:
                cur_bm = getattr(self.engine, "bare_min_balance", 100.0)
                response_text = f"⚙️ *Current Bare Minimum Balance:* `{cur_bm:.2f} KES`\nUsage: `/set_bare_min <amount>` (e.g. `/set_bare_min 100`)"
            else:
                try:
                    new_bm = float(args[0])
                    if new_bm < 10.0:
                        response_text = "❌ *Error:* Bare minimum balance must be at least 10.0 KES."
                    else:
                        self.engine.bare_min_balance = new_bm
                        if "bot" not in self.config or not isinstance(self.config["bot"], dict):
                            self.config["bot"] = {}
                        self.config["bot"]["bare_min_balance"] = new_bm
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Bare Minimum Balance updated to `{new_bm:.2f} KES`!* Staking engine re-synchronized."
                except ValueError:
                    response_text = "❌ *Error:* Invalid amount. Please enter a valid number."

        elif command in ("/set_sec_reserve_rounds", "/set_sec_reserve", "/sec_reserve"):
            if not args:
                cur_sr = getattr(self.engine, "sec_reserve_rounds", 10)
                response_text = f"⚙️ *Current Secondary Reserve Rounds:* `{cur_sr}` rounds\nUsage: `/set_sec_reserve <rounds>` (e.g. `/set_sec_reserve 10`)"
            else:
                try:
                    new_sr = int(args[0])
                    if new_sr < 1:
                        response_text = "❌ *Error:* Secondary reserve rounds must be at least 1."
                    else:
                        self.engine.sec_reserve_rounds = new_sr
                        if "bot" not in self.config or not isinstance(self.config["bot"], dict):
                            self.config["bot"] = {}
                        self.config["bot"]["sec_reserve_rounds"] = new_sr
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Secondary Reserve Rounds updated to `{new_sr}` rounds!* Reserve buffer re-calculated."
                except ValueError:
                    response_text = "❌ *Error:* Invalid integer value."

        elif command in ("/set_base_capital_unit", "/set_base_unit", "/base_unit"):
            if not args:
                cur_bu = getattr(self.engine, "base_capital_unit", 64.0)
                response_text = f"⚙️ *Current Base Capital Unit:* `{cur_bu:.2f} KES`\nUsage: `/set_base_unit <amount>` (e.g. `/set_base_unit 64`)"
            else:
                try:
                    new_bu = float(args[0])
                    if new_bu < 1.0:
                        response_text = "❌ *Error:* Base capital unit must be at least 1.0 KES."
                    else:
                        self.engine.base_capital_unit = new_bu
                        if "bot" not in self.config or not isinstance(self.config["bot"], dict):
                            self.config["bot"] = {}
                        self.config["bot"]["base_capital_unit"] = new_bu
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Base Capital Unit updated to `{new_bu:.2f} KES`!* Primary ratio unit re-scaled."
                except ValueError:
                    response_text = "❌ *Error:* Invalid amount. Please enter a valid number."

        elif command in ("/stake_scaling", "/toggle_stake_scaling", "/capital_doubling", "/doubling"):
            if args:
                arg_val = args[0].lower()
                if arg_val in ("on", "enable", "true", "1"):
                    enabled = True
                elif arg_val in ("off", "disable", "false", "0"):
                    enabled = False
                else:
                    enabled = not getattr(self.engine, "stake_scaling_enabled", True)
            else:
                enabled = not getattr(self.engine, "stake_scaling_enabled", True)

            self.engine.stake_scaling_enabled = enabled
            if "bot" not in self.config or not isinstance(self.config["bot"], dict):
                self.config["bot"] = {}
            self.config["bot"]["stake_scaling_enabled"] = enabled
            self.save_config_file()
            self.save_status()

            st_str = "🟢 *ENABLED (Doubles base starting stake upon 3x, 9x, 27x balance growth)*" if enabled else "🔴 *DISABLED (Fixed starting stake based on base capital unit)*"
            response_text = (
                f"🚀 *Capital Growth Scaling Updated*\n\n"
                f"• *Status:* {st_str}\n"
                f"• *Tripling Step Count:* `{getattr(self.engine, 'tripling_count', 0)}` (Growth Multiplier: `{2 ** getattr(self.engine, 'tripling_count', 0)}x`)\n"
                f"• *Anchor Balance:* `{getattr(self.engine, 'tripling_anchor_balance', self.current_balance or 1000.0):.2f} KES`\n"
                f"• *Max Scaled Stake Cap:* `{getattr(self.engine, 'max_scaled_stake', 50.0):.2f} KES`"
            )

        elif command in ("/set_max_scaled_stake", "/set_max_stake_cap", "/max_scaled_stake"):
            if not args:
                cur_cap = getattr(self.engine, "max_scaled_stake", 50.0)
                response_text = f"⚙️ *Current Max Scaled Stake Cap:* `{cur_cap:.2f} KES`\nUsage: `/set_max_scaled_stake <amount>` (e.g. `/set_max_scaled_stake 50`)"
            else:
                try:
                    new_cap = float(args[0])
                    if new_cap < 1.0 or new_cap > 5000.0:
                        response_text = "❌ *Error:* Max scaled stake cap must be between 1.0 KES and 5,000.0 KES."
                    else:
                        self.engine.max_scaled_stake = new_cap
                        if "bot" not in self.config or not isinstance(self.config["bot"], dict):
                            self.config["bot"] = {}
                        self.config["bot"]["max_scaled_stake"] = new_cap
                        self.save_config_file()
                        self.save_status()
                        response_text = f"✅ *Max Scaled Stake Cap updated to `{new_cap:.2f} KES`!* Ceiling protected."
                except ValueError:
                    response_text = "❌ *Error:* Invalid amount. Please enter a valid number."

        elif command in ("/reset_growth", "/reset_tripling", "/reset_anchor"):
            cur_b = self.current_balance or 1000.0
            self.engine.tripling_count = 0
            self.engine.tripling_anchor_balance = cur_b
            self.engine.initial_session_balance = cur_b
            self.save_status()
            response_text = (
                f"🔄 *Capital Growth Progression Reset* 🔄\n\n"
                f"• Tripling counter reset to `0`.\n"
                f"• Growth anchor balance re-calibrated to current balance: `{cur_b:.2f} KES`.\n"
                f"• Next stake doubling threshold: `{cur_b * 3.0:.2f} KES` (3x)."
            )

        elif command in ("/sec_force", "/force_sec", "/force_secondary", "/sec_override"):
            if args:
                arg_val = args[0].lower()
                if arg_val in ("on", "enable", "true", "1"):
                    forced = True
                elif arg_val in ("off", "disable", "false", "0"):
                    forced = False
                else:
                    forced = not getattr(self, "sec_force_override", False)
            else:
                forced = not getattr(self, "sec_force_override", False)

            self.sec_force_override = forced
            if forced:
                self.sec_cooldown_rounds = 0
                self.sec_state = "WAITING_BET_1"
                self.engine.is_exploitation_shift = True
            
            st_str = "🟢 *ENABLED (Bypassing cooldown, hit qualification & priming WAITING_BET_1)*" if forced else "🔴 *DISABLED (Standard dynamic gating active)*"
            response_text = (
                f"⚡ *Secondary Panel Force Override Updated*\n\n"
                f"• *Status:* {st_str}\n"
                f"• *Secondary State:* `{self.sec_state}`\n"
                f"• *Cooldown Remaining:* `{self.sec_cooldown_rounds}` rounds\n"
                f"• *Consecutive Hits:* `{self.sec_consecutive_hits}/{getattr(self, 'sec_consecutive_hits_required', 1)}`"
            )

        elif command in ("/equity", "/reserves", "/banked_profits", "/profit_reserves"):
            await self.update_balance()
            cur_bal = self.dry_run_balance if self.dry_run else (self.current_balance or 0.0)
            open_bal = self.dry_run_opening_balance if self.dry_run else (self.opening_balance or cur_bal)
            res_prof = float(getattr(self, "reserved_profits_banked", 0.0))
            equity = float(cur_bal)  # vault is subset of ledger
            pk_bal = float(getattr(self, "_peak_balance", cur_bal))
            drawdown_kes = max(0.0, pk_bal - cur_bal)
            drawdown_pct = (drawdown_kes / pk_bal * 100.0) if pk_bal > 0 else 0.0
            retain_pct = float(getattr(self, "sec_profit_retain_fraction", 0.50)) * 100.0
            mode_str = "🧪 *DRY RUN (Virtual)*" if self.dry_run else "⚡ *LIVE MONEY*"

            response_text = (
                f"🏦 *ACCOUNT BALANCE & EQUITY TELEMETRY* 🏦\n\n"
                f"• *Operating Mode:* {mode_str}\n"
                f"• *Active Bankroll Balance:* `{cur_bal:.2f} KES`\n"
                f"• *Banked Profit Reserves:* `{res_prof:.2f} KES`\n"
                f"• *Total Account Equity:* `{equity:.2f} KES`\n"
                f"• *Opening Capital Baseline:* `{open_bal:.2f} KES`\n"
                f"• *Session Trading PnL:* `{self.engine.profit:+.2f} KES`\n\n"
                f"📈 *Reserve & Compounding Metrics:*\n"
                f"  • Profit Retain Rate: `{retain_pct:.0f}%` of secondary compound profits secured\n"
                f"  • Secondary Reserve Rounds: `{getattr(self.engine, 'sec_reserve_rounds', 10)} rounds`\n"
                f"  • Secondary State: `{getattr(self, 'sec_state', 'IDLE')}`\n\n"
                f"🛡️ *Drawdown & High-Water Mark:*\n"
                f"  • Peak Bankroll: `{pk_bal:.2f} KES`\n"
                f"  • Current Drawdown: `{drawdown_kes:.2f} KES` (`{drawdown_pct:.1f}%`)\n"
                f"  • Drawdown Dampener: `{'ENGAGED' if getattr(self, '_drawdown_alert_sent', False) else 'CLEAR (1.0x)'}`"
            )

        elif command in ("/solvency", "/survival", "/capital_audit", "/solvency_audit", "/risk_audit"):
            await self.update_balance()
            response_text = self.get_capital_survival_report_markdown()

        elif command in ("/sl_advisor", "/stop_loss_advisor", "/sl_health"):
            await self.update_balance()
            cur_bal = self.dry_run_balance if self.dry_run else (self.current_balance or 0.0)
            sl_metrics = self.engine.get_stop_loss_advisor_metrics(cur_bal) if hasattr(self.engine, "get_stop_loss_advisor_metrics") else {}
            
            eff_sl = sl_metrics.get("effective_stop_loss", -100.0)
            nom_sl = sl_metrics.get("configured_stop_loss", -100.0)
            headroom = sl_metrics.get("capital_headroom", 0.0)
            sl_budget = sl_metrics.get("target_p1_sl_budget", 0.0)
            max_m = sl_metrics.get("max_survivable_M", 1)
            is_clamped = sl_metrics.get("is_solvency_clamped", False)
            scale_mult = sl_metrics.get("sl_scale_multiplier", 1.0)
            p1_cost = sl_metrics.get("panel1_sequence_cost", 0.0)
            p2_res = sl_metrics.get("sec_reserve_allocated", 0.0)
            total_req = sl_metrics.get("total_capital_required", 0.0)

            clamp_badge = "⚠️ *SOLVENCY CLAMPED (Protected from balance blowout)*" if is_clamped else "🟢 *OPTIMAL (Nominal target fully solvent)*"

            response_text = (
                f"🎯 *DYNAMIC STOP-LOSS AUTO-SETTING ADVISOR* 🎯\n\n"
                f"• *Status:* {clamp_badge}\n"
                f"• *Current Account Balance:* `{cur_bal:.2f} KES`\n"
                f"• *Effective Dynamic Stop-Loss:* `{eff_sl:.2f} KES`\n"
                f"• *Nominal Configured Stop-Loss:* `{nom_sl:.2f} KES` (Scale: `{scale_mult:.1f}x`)\n"
                f"• *P1 Allocation Budget:* `{sl_budget:.2f} KES`\n"
                f"• *Capital Headroom to SL Wipeout:* `{headroom:.2f} KES`\n\n"
                f"📊 *Solvency & Sequence Protection:*\n"
                f"  • Maximum Survivable Depth M: `{max_m}` steps\n"
                f"  • Panel #1 Sequence Cost: `{p1_cost:.2f} KES`\n"
                f"  • Panel #2 Secondary Reserve: `{p2_res:.2f} KES`\n"
                f"  • Total Capital Allocated: `{total_req:.2f} KES`\n"
                f"  • Unallocated Bankroll Cushion: `{max(0.0, cur_bal - total_req):.2f} KES`"
            )

        elif command in ("/forecast", "/profit_roadmap", "/time_to_profit", "/scaling_guide", "/roadmap"):
            await self._update_balance_bounded()
            target_p = None
            if args:
                try:
                    target_p = float(args[0])
                except ValueError:
                    pass
            response_text = self.get_profit_time_forecast_report(target_profit=target_p)

        elif command in ("/balance_audit", "/balance_health", "/delta_audit", "/flows"):
            await self._update_balance_bounded()
            cur_bal = self.dry_run_balance if self.dry_run else (self.current_balance or 0.0)
            last_chk = getattr(self, "_last_checked_balance", cur_bal)
            exp_delta = getattr(self, "_expected_betting_delta_since_check", 0.0)
            last_evt = getattr(self, "_last_balance_event_type", "BASELINE_INITIALIZED")
            last_ext_d = getattr(self, "_last_external_delta", 0.0)
            last_ext_t = getattr(self, "_last_external_event_time", "None")
            tot_dep = getattr(self, "total_external_deposits", 0.0)
            tot_wdr = getattr(self, "total_external_withdrawals", 0.0)
            spike_th = getattr(self, "spike_detection_threshold", 25.0)

            response_text = (
                f"🔍 *BALANCE RECONCILIATION & SPIKE AUDIT* 🔍\n\n"
                f"• *Current Active Balance:* `{cur_bal:.2f} KES`\n"
                f"• *Last Reconciled Check:* `{last_chk:.2f} KES`\n"
                f"• *Expected Betting Delta Since Check:* `{exp_delta:+.2f} KES`\n"
                f"• *Spike Sensitivity Threshold:* `{spike_th:.2f} KES`\n\n"
                f"💳 *External Flow Tracking (Deposits / Withdrawals):*\n"
                f"  • Total External Inflows (Deposits): `+{tot_dep:.2f} KES`\n"
                f"  • Total External Outflows (Withdrawals): `-{tot_wdr:.2f} KES`\n"
                f"  • Last External Flow Event: `{last_evt}` (`{last_ext_d:+.2f} KES` at {last_ext_t})\n\n"
                f"🛡️ *Recalibration Protection Defense:*\n"
                f"  • Baseline Adjustment: Active (External deposits/withdrawals shift baseline to preserve true session PnL)\n"
                f"  • False Alert Immunity: Protected against false profit-target and false stop-loss triggers caused by external cash flows."
            )
        else:
            response_text = "❓ *Unknown Command.* Type `/help` for a list of valid commands."
            
        reply_alert_type = "general"
        if classify_command is not None:
            try:
                _pol = classify_command(cmd_text)
                if _pol.outbound_priority == OutboundPriority.EXPRESS:
                    reply_alert_type = "safety" if _pol.safety_halt else "turbo"
            except Exception:
                pass
        await self.send_telegram_alert(
            response_text, target_chat_id=chat_id, is_automatic=False,
            custom_token=token, alert_type=reply_alert_type,
        )
        return response_text
