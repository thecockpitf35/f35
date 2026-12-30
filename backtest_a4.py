#!/usr/bin/env python3
"""
backtest_a4.py
--------------
Config-faithful Strategy A4 & Dual-Panel walk-forward backtester,
dual-mode (Gap-Aware + Continuous Single-Session) stress tester, and
runtime-continuity / data-integrity auditor.

Fixes over legacy backtest_a4.py:
  1. Vault lock accounting bug FIXED: skims `vault_lock_ratio` strictly from
     *net cycle profit* (`payout - cycle_spent`), never from single-round
     `payout - stake` (which drained liquid capital into vault on every
     martingale recovery win and triggered false SOLVENCY_LIQUID_DEPLETED aborts).
  2. Live entry trigger (`T`) & survival depth (`M`) alignment FIXED: reads
     `strategy.T` / `base_T`, `strategy.M` / `base_M`, `strategy.hist_max_cold`,
     `strategy.min_multiplier_target`, `bot.dry_run_balance`, `control.p1_to_vault_fraction`,
     `control.initial_reserved_profit` (no fake 15% initial vault split!),
     `capital_risk_authority.freeze_drawdown`, `capital_risk_authority.abort_active_on_high`,
     and `governor.gap_threshold_seconds` directly from `config_enhanced.yaml`.
  3. Idle-gated drawdown / stop-loss protection: respects `abort_active_on_high: false`
     so live recovery sequences are never prematurely killed mid-chain.
  4. Loss-free non-2.0x stake schedule matching `dual_panel_sniper.compute_p1_unit_schedule`.
  5. Dual-Mode Replay: runs BOTH
       - Gap-Aware Session Mode (resets indicators/streaks/ladders across offline gaps)
       - Continuous Single-Session Mode (treats all ~210k saved rounds as one
         uninterrupted random stream without session-break resets)
     side-by-side by default (`--mode both`).
  6. Full Integrity & Anomaly Audit: double-entry conservation identity check,
     max cold-streak observed vs configured survival depth (`T + M`), conditional
     `P(win | cold >= T)` vs baseline `P(win)` z-score, stuck-DOM identical multiplier
     burst detection, fast-interval burst detection, and negative-dt / duplicate audit.
  7. Merges THE COCKPIT Dual-Panel comparison matrix (`dual_panel_sniper.py`),
     24h window ledger, target physics, 5-fold walk-forward, and branded SVG
     executive reports (JSON, Markdown, HTML) with bounded equity curve sampling.
"""

from __future__ import annotations

import argparse
import base64
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import math
import mimetypes
from pathlib import Path
import random
import sqlite3
import statistics
from typing import Any, Sequence

try:
    from zoneinfo import ZoneInfo

    _NAIROBI_TZ = ZoneInfo("Africa/Nairobi")
except Exception:
    _NAIROBI_TZ = timezone(timedelta(hours=3))

try:
    from runtime_paths import config_path as _default_config_path
    from runtime_paths import effective_config_hash as _effective_config_hash
    from runtime_paths import rounds_path as _default_rounds_path
except Exception:
    _default_config_path = None
    _effective_config_hash = None
    _default_rounds_path = None

try:
    from dual_panel_sniper import (
        DualPanelExecutionEngine,
        DualPanelSniperConfig,
        compute_p1_unit_schedule as _dps_unit_schedule,
    )

    _HAS_DUAL_PANEL = True
except Exception:
    DualPanelExecutionEngine = None  # type: ignore[assignment]
    DualPanelSniperConfig = None  # type: ignore[assignment]
    _dps_unit_schedule = None
    _HAS_DUAL_PANEL = False

try:
    from stake_policy import finalise_stake_int as _finalise_stake_int
    from capital_risk_authority import CapitalRiskAuthority as _CapitalRiskAuthority
    from capital_authorization import (
        CapitalAuthorizationService as _CapitalAuthorizationService,
        CRADowngradePolicy as _CRADowngradePolicy,
    )
    from bet_lifecycle_ledger import BetLifecycleLedger as _BetLifecycleLedger
    from intelligence_policy import (
        AuthoritativeTMPolicy as _AuthoritativeTMPolicy,
        IntelligencePolicy as _IntelligencePolicy,
        TMProposal as _TMProposal,
    )

    _HAS_PROD_ENGINES = True
except Exception:
    _finalise_stake_int = None  # type: ignore[assignment]
    _CapitalRiskAuthority = None  # type: ignore[assignment]
    _CRADowngradePolicy = None  # type: ignore[assignment]
    _CapitalAuthorizationService = None  # type: ignore[assignment]
    _BetLifecycleLedger = None  # type: ignore[assignment]
    _AuthoritativeTMPolicy = None  # type: ignore[assignment]
    _IntelligencePolicy = None  # type: ignore[assignment]
    _TMProposal = None  # type: ignore[assignment]
    _HAS_PROD_ENGINES = False

HERE = Path(__file__).resolve().parent


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_git_commit_sha(repo_root: Path | None = None) -> str:
    root = repo_root or HERE
    git_dir = root / ".git"
    head_file = git_dir / "HEAD"
    if not head_file.is_file():
        return "UNKNOWN_NO_GIT"
    try:
        head = head_file.read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref_path = git_dir / head[5:].strip()
            if ref_path.is_file():
                return ref_path.read_text(encoding="utf-8").strip()
            packed = git_dir / "packed-refs"
            if packed.is_file():
                ref_name = head[5:].strip()
                for line in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("#") or " " not in line:
                        continue
                    sha, ref = line.split(" ", 1)
                    if ref.strip() == ref_name:
                        return sha.strip()
        elif len(head) >= 7:
            return head
    except Exception:
        pass
    return "UNKNOWN_GIT_READ_ERROR"

DEFAULT_TS_KEYS: tuple[str, ...] = (
    "round_end_time",
    "ts_epoch",
    "ts",
    "timestamp",
    "created_at",
    "time",
    "round_start_time",
)
DEFAULT_MULT_KEYS: tuple[str, ...] = (
    "crash_multiplier",
    "multiplier",
    "crash",
    "crash_point",
    "mult",
    "outcome",
    "bust",
    "result",
    "odds",
)
DEFAULT_ROUND_KEYS: tuple[str, ...] = (
    "round_number",
    "r",
    "round",
    "round_id",
    "id",
)

MIN_VALID_EPOCH = 1_546_300_800.0  # 2019-01-01 UTC
MAX_VALID_EPOCH = 2_051_222_400.0  # 2035-01-01 UTC


# =============================================================================
# Utility & Formatting Helpers
# =============================================================================
def _format_duration(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, s = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}h {minutes:02d}m {s:02d}s"
    if hours > 0:
        return f"{hours}h {minutes:02d}m {s:02d}s"
    if minutes > 0:
        return f"{minutes}m {s:02d}s"
    return f"{s}s"


def _epoch_to_utc_iso(ts: float | None) -> str | None:
    if ts is None or not math.isfinite(ts):
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def _classify_gap(downtime_sec: float) -> str:
    if downtime_sec < 900:
        return "SHORT_RESTART"
    if downtime_sec < 21600:
        return "EXTENDED_PAUSE"
    return "OFFLINE_BREAK"


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    n = len(sorted_vals)
    if n == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, float(q))) * float(n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - float(lo)
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def _config_hash(raw_cfg: dict[str, Any]) -> str:
    if _effective_config_hash is not None:
        try:
            return str(_effective_config_hash(raw_cfg))[:16]
        except Exception:
            pass

    def _scrub(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {
                str(k): ("<redacted>" if any(w in str(k).lower() for w in ("token", "password", "secret", "api_key", "cookie")) and v else _scrub(v))
                for k, v in obj.items()
            }
        if isinstance(obj, (list, tuple)):
            return [_scrub(x) for x in obj]
        return obj

    encoded = json.dumps(_scrub(raw_cfg), sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def compute_unit_schedule(target_mult: float, max_depth: int) -> tuple[float, ...]:
    """Exact per-step unit multipliers so winning at step k yields >= +1 base unit net."""
    if _dps_unit_schedule is not None:
        return _dps_unit_schedule(target_mult, max_depth)
    cap = max(1, int(max_depth))
    tgt = float(target_mult)
    if abs(tgt - 2.0) < 1e-9:
        return tuple(float(2 ** k) for k in range(cap))
    net_edge = max(0.05, tgt - 1.0)
    mults: list[float] = []
    spent = 0.0
    for _ in range(cap):
        raw_s = (spent + 1.0) / net_edge
        s_val = max(1.0, round(raw_s, 4))
        mults.append(s_val)
        spent += s_val
    return tuple(mults)


# =============================================================================
# Config Loading (Strict YAML / JSON)
# =============================================================================
def _parse_simple_yaml(text: str) -> dict[str, Any]:
    """Indentation-aware YAML subset parser (no silent stubbing)."""
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("- "):
            continue
        in_quote: str | None = None
        cleaned_chars: list[str] = []
        for ch in raw_line:
            if ch in ('"', "'"):
                if in_quote is None:
                    in_quote = ch
                elif in_quote == ch:
                    in_quote = None
            elif ch == "#" and in_quote is None:
                break
            cleaned_chars.append(ch)
        line = "".join(cleaned_chars).rstrip()
        if not line.strip() or ":" not in line:
            continue
        indent = len(line) - len(line.lstrip(" "))
        key, val = line.lstrip(" ").split(":", 1)
        key = key.strip()
        val = val.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if val == "":
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        elif val.lower() in ("null", "none", "~"):
            parent[key] = None
        elif val.startswith("[") and val.endswith("]"):
            items_out: list[Any] = []
            for raw_item in val[1:-1].split(","):
                it = raw_item.strip().strip("\"'")
                if not it:
                    continue
                try:
                    items_out.append(int(it))
                except ValueError:
                    try:
                        items_out.append(float(it))
                    except ValueError:
                        items_out.append(it)
            parent[key] = items_out
        elif val.lower() in ("true", "false"):
            parent[key] = val.lower() == "true"
        else:
            cleaned = val.strip("\"'")
            try:
                parent[key] = int(cleaned)
            except ValueError:
                try:
                    parent[key] = float(cleaned)
                except ValueError:
                    parent[key] = cleaned
    return root


def load_config_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    raw_text = path.read_text(encoding="utf-8-sig")
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(raw_text)
    elif suffix in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore

            data = yaml.safe_load(raw_text)
        except ImportError:
            data = _parse_simple_yaml(raw_text)
    else:
        raise ValueError(f"Unsupported config format '{suffix}' for {path}")
    if not isinstance(data, dict):
        raise ValueError(f"Config root must be a mapping/object in {path}")
    return data


# =============================================================================
# Record Parsing, Sanitization & Archive Loader
# =============================================================================
def _normalize_numeric_epoch(val: float) -> float | None:
    if not math.isfinite(val):
        return None
    if abs(val) >= 1e17:
        return val / 1e9
    if abs(val) >= 1e14:
        return val / 1e6
    if abs(val) >= 1e11:
        return val / 1e3
    return val


def parse_mult(record: dict[str, Any], keys: tuple[str, ...]) -> tuple[float | None, str]:
    saw_value = False
    for k in keys:
        if k not in record or record[k] is None:
            continue
        raw = record[k]
        if isinstance(raw, bool):
            saw_value = True
            continue
        if isinstance(raw, str) and not raw.strip():
            continue
        saw_value = True
        try:
            cleaned = str(raw).replace(",", "").replace("_", "").strip().rstrip("xX")
            val = float(cleaned)
            if math.isfinite(val) and 1.0 <= val <= 1_000_000.0:
                return val, "ok"
        except (TypeError, ValueError):
            continue
    return None, ("invalid" if saw_value else "missing")


def parse_ts(record: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        if k not in record or record[k] is None:
            continue
        v = record[k]
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            ep = _normalize_numeric_epoch(float(v))
            if ep is not None:
                return ep
            continue
        if isinstance(v, str):
            s = v.strip()
            if not s or s.lower() in ("none", "null", "nan"):
                continue
            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            try:
                dt = datetime.fromisoformat(iso)
                aware = dt.replace(tzinfo=_NAIROBI_TZ) if dt.tzinfo is None else dt
                return aware.astimezone(timezone.utc).timestamp()
            except ValueError:
                pass
            for fmt in (
                "%Y%m%d_%H%M%S_%f",
                "%Y%m%d_%H%M%S",
                "%Y%m%dT%H%M%S",
                "%Y%m%d%H%M%S",
                "%Y-%m-%d %H:%M:%S.%f",
                "%Y-%m-%d %H:%M:%S",
            ):
                try:
                    dt = datetime.strptime(s, fmt).replace(tzinfo=_NAIROBI_TZ)
                    return dt.astimezone(timezone.utc).timestamp()
                except ValueError:
                    continue
            if "_" not in s and "-" not in s and ":" not in s:
                try:
                    ep = _normalize_numeric_epoch(float(s))
                    if ep is not None:
                        return ep
                except ValueError:
                    continue
    return None


def _parse_int_round_id(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        s = str(val).strip()
        if not s:
            return None
        f = float(s)
        if math.isfinite(f) and f.is_integer():
            return int(f)
    except (TypeError, ValueError):
        return None
    return None


def _parse_optional_number(record: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        if k not in record or record[k] is None or isinstance(record[k], bool):
            continue
        try:
            v = float(str(record[k]).replace(",", "").strip())
            if math.isfinite(v) and v >= 0.0:
                return v
        except (TypeError, ValueError):
            continue
    return None


def has_populated_bets(record: dict[str, Any], bets_key: str) -> int:
    if bets_key not in record:
        return 0
    val = record.get(bets_key)
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, str):
        s = val.strip()
        if not s or s.lower() in ("none", "null", "nan"):
            return 0
        return 1
    return 1


def round_dedup_rank(record: dict[str, Any], bets_key: str) -> tuple[int, int, float, int]:
    return (
        1 if record.get("_has_real_ts") else 0,
        has_populated_bets(record, bets_key),
        float(record["_ts"]),
        int(record.get("_line_no", 0)),
    )


def record_digest(record: dict[str, Any]) -> str:
    payload = {k: v for k, v in record.items() if not k.startswith("_")}
    encoded = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _summarize_round_origins(rows: list[dict[str, Any]]) -> dict[str, Any]:
    origin_counts: dict[str, int] = {}
    recovered = 0
    mult_only = 0
    try:
        import db_manager as _dbm  # optional local helper
        classify = _dbm.classify_round_origin
    except Exception:
        classify = None
    for row in rows:
        if classify is not None:
            info = classify(row)
            origin = str(info["round_origin"])
            is_rec = bool(info["is_recovered"])
            tmode = str(info["telemetry_mode"])
        else:
            src = str(row.get("crash_detected_source") or row.get("source") or "").strip()
            is_rec = bool(row.get("is_recovered") or row.get("is_catchup") or "salvage" in src or "catchup" in src or src.startswith("reconciled"))
            has_tel = any(row.get(k) not in (None, "") for k in ("player_count_peak", "player_count_final", "total_bets_placed"))
            tmode = "multiplier_only" if not has_tel else "partial"
            origin = str(row.get("round_origin") or ("RECOVERED_MULT_ONLY" if is_rec else "LIVE_VERIFIED"))
        row.setdefault("round_origin", origin)
        row.setdefault("is_recovered", is_rec)
        row.setdefault("telemetry_mode", tmode)
        origin_counts[origin] = origin_counts.get(origin, 0) + 1
        if is_rec:
            recovered += 1
        if tmode == "multiplier_only":
            mult_only += 1
    return {
        "recovered_rounds": recovered,
        "multiplier_only_rounds": mult_only,
        "origin_counts": origin_counts,
    }


def load_rounds_with_stats(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"Rounds archive not found: {path}")

    suffix = path.suffix.lower()
    rows: list[dict[str, Any]] = []
    malformed_lines = 0
    dataset_sha256 = _file_sha256(path)
    dataset_size_bytes = path.stat().st_size

    if suffix in (".db", ".sqlite", ".sqlite3"):
        conn = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "rounds" not in tables:
                raise ValueError(f"SQLite database {path} does not contain a 'rounds' table.")
            cursor = conn.execute("SELECT * FROM rounds ORDER BY round_number ASC")
            for idx, sql_row in enumerate(cursor, start=1):
                obj = dict(sql_row)
                obj["_line_no"] = idx
                rows.append(obj)
        finally:
            conn.close()
        return rows, {
            "source_format": "sqlite",
            "source_path": str(path),
            "dataset_sha256": dataset_sha256,
            "dataset_size_bytes": dataset_size_bytes,
            "malformed_json_lines": 0,
            **_summarize_round_origins(rows),
        }

    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
        if isinstance(data, dict):
            for key in ("rounds", "crashes", "data", "results"):
                if key in data and isinstance(data[key], list):
                    data = data[key]
                    break
        if isinstance(data, list):
            for idx, item in enumerate(data, start=1):
                if isinstance(item, dict):
                    obj = dict(item)
                    obj["_line_no"] = idx
                    rows.append(obj)
                else:
                    try:
                        rows.append({"crash_multiplier": float(item), "_line_no": idx})
                    except (TypeError, ValueError):
                        malformed_lines += 1
        return rows, {
            "source_format": "json",
            "source_path": str(path),
            "dataset_sha256": dataset_sha256,
            "dataset_size_bytes": dataset_size_bytes,
            "malformed_json_lines": malformed_lines,
            **_summarize_round_origins(rows),
        }

    with path.open("r", encoding="utf-8-sig", errors="replace") as f:
        for line_no, raw_line in enumerate(f, start=1):
            s = raw_line.replace("\x00", "").strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                malformed_lines += 1
                continue
            if not isinstance(obj, dict):
                malformed_lines += 1
                continue
            obj["_line_no"] = line_no
            rows.append(obj)
    return rows, {
        "source_format": "jsonl",
        "source_path": str(path),
        "dataset_sha256": dataset_sha256,
        "dataset_size_bytes": dataset_size_bytes,
        "malformed_json_lines": malformed_lines,
        **_summarize_round_origins(rows),
    }


def load_rounds(path: Path) -> list[dict[str, Any]]:
    rows, _ = load_rounds_with_stats(path)
    return rows


# =============================================================================
# Configuration Model (Config-Faithful Live Mapping)
# =============================================================================
@dataclass
class A4Config:
    initial_liquid: float = 20100.0
    initial_vault: float = 0.0
    base_unit: float = 11.0
    entry_cold_trigger: int = 5
    step_multiplier: float = 2.0
    max_depth: int = 10
    target_mult: float = 2.0
    hist_max_cold: int = 15
    post_stop_cooldown: int = 0
    integer_stakes: bool = False
    walk_forward_folds: int = 5
    vault_lock_ratio: float = 0.50
    vault_equity_weight: float = 0.0
    vault_rescue_floor: float = 100.0
    vault_reserve_floor: float = 0.0
    max_rescues_per_streak: int = 0  # 0 = unrestricted (allow rescuing principal from vault)
    max_total_drawdown_pct: float = 0.45
    abort_active_on_high: bool = False
    solvency_min_liquid: float = 1.0
    gap_threshold_seconds: float = 180.0
    dedup_by_round: bool = True
    p2_shadow_mode: bool = True
    p1_allocation_pct: float = 0.80
    p2_allocation_pct: float = 0.20
    bets_key: str = "total_bets_placed"
    ts_keys: tuple[str, ...] = DEFAULT_TS_KEYS
    mult_keys: tuple[str, ...] = DEFAULT_MULT_KEYS
    round_keys: tuple[str, ...] = DEFAULT_ROUND_KEYS
    config_source: str = "defaults"
    config_hash: str = ""
    applied_fields: list[str] = field(default_factory=list)

    @property
    def total_cold_rounds_survived(self) -> int:
        return int(self.entry_cold_trigger) + int(self.max_depth)

    @classmethod
    def from_dict(cls, cfg: dict[str, Any]) -> "A4Config":
        cra = cfg.get("capital_risk_authority") if isinstance(cfg.get("capital_risk_authority"), dict) else {}
        gov = cfg.get("governor") if isinstance(cfg.get("governor"), dict) else {}
        bot = cfg.get("bot") if isinstance(cfg.get("bot"), dict) else {}
        strat = cfg.get("strategy") if isinstance(cfg.get("strategy"), dict) else {}
        ctrl = cfg.get("control") if isinstance(cfg.get("control"), dict) else {}
        dps = cfg.get("dual_panel_sniper") if isinstance(cfg.get("dual_panel_sniper"), dict) else {}
        p2h = cfg.get("p2_hunter") if isinstance(cfg.get("p2_hunter"), dict) else {}

        default_dd_pct = float(cra.get("freeze_drawdown", 0.45))
        default_abort_active = bool(cra.get("abort_active_on_high", False))
        default_gap = float(gov.get("gap_threshold_seconds", 180.0))
        applied: list[str] = []

        if isinstance(cfg.get("a4"), dict):
            section = cfg["a4"]
            source = "a4"
            applied = sorted(section.keys())
        elif isinstance(cfg.get("a3"), dict):
            section = cfg["a3"]
            source = "a3"
            applied = sorted(section.keys())
        elif dps or any(isinstance(cfg.get(k), dict) for k in ("bot", "strategy", "control")):
            total_bal = float(dps.get("initial_bankroll", bot.get("dry_run_balance", 20100.0)))
            init_vault = float(ctrl.get("initial_reserved_profit", 0.0))
            init_liquid = max(0.0, total_bal)
            # Do NOT invent a fake 15% initial vault split! Keep real config split.
            eff_target = max(
                1.01,
                float(dps.get("p1_target_mult", strat.get("min_multiplier_target", 2.0))),
            )
            eff_t = int(dps.get("p1_base_t", strat.get("T", strat.get("base_T", 5))))
            eff_m = int(dps.get("m_base", strat.get("M", strat.get("base_M", 10))))
            eff_cap = int(dps["p1_t_cap"]) if dps.get("p1_t_cap") is not None else eff_m
            eff_vault_ratio = float(
                dps.get(
                    "p1_vault_share",
                    ctrl.get("p1_to_vault_fraction", ctrl.get("profit_retain_fraction", 0.50)),
                )
            )
            eff_eq_w = float(dps.get("p1_vault_equity_weight", 0.0))
            eff_cd = int(dps.get("p1_post_stop_cooldown", 0))
            eff_p2_shadow = bool(dps.get("p2_shadow_mode", p2h.get("shadow_mode", True)))
            section = {
                "initial_liquid": init_liquid,
                "initial_vault": init_vault,
                "base_unit": strat.get("base_stake", bot.get("start_bet_amount", 11.0)),
                "entry_cold_trigger": max(0, eff_t),
                "step_multiplier": eff_target / max(0.05, eff_target - 1.0),
                "max_depth": max(1, eff_cap),
                "target_mult": eff_target,
                "hist_max_cold": int(strat.get("hist_max_cold", 15)),
                "post_stop_cooldown": max(0, eff_cd),
                "integer_stakes": bool(bot.get("integer_stakes_only", False)),
                "vault_lock_ratio": eff_vault_ratio,
                "vault_equity_weight": eff_eq_w,
                "vault_rescue_floor": float(bot.get("bare_min_balance", 100.0)),
                "vault_reserve_floor": 0.0,
                "max_rescues_per_streak": 0,
                "max_total_drawdown_pct": default_dd_pct,
                "abort_active_on_high": default_abort_active,
                "solvency_min_liquid": float(bot.get("min_stake", 1.0)),
                "gap_threshold_seconds": float(dps.get("gap_censor_sec", default_gap)),
                "p2_shadow_mode": eff_p2_shadow,
                "p1_allocation_pct": float(dps.get("p1_allocation_pct", 0.80)),
                "p2_allocation_pct": float(dps.get("p2_allocation_pct", 0.20)),
            }
            source = "config_enhanced+dual_panel" if dps else "config_enhanced"
            applied = [
                "bot.dry_run_balance",
                "bot.start_bet_amount",
                "bot.bare_min_balance",
                "bot.min_stake",
                "strategy.T",
                "strategy.M",
                "strategy.hist_max_cold",
                "strategy.min_multiplier_target",
                "control.p1_to_vault_fraction",
                "control.initial_reserved_profit",
                "capital_risk_authority.freeze_drawdown",
                "capital_risk_authority.abort_active_on_high",
                "governor.gap_threshold_seconds",
            ]
            if dps:
                applied.append("dual_panel_sniper.*")
        else:
            section = cfg
            source = "root"
            applied = sorted(cfg.keys())

        def req_float(key: str, default: float) -> float:
            val = section.get(key, default)
            fval = float(val)
            if not math.isfinite(fval):
                raise ValueError(f"Non-finite float for {source}.{key}: {val}")
            return fval

        def req_int(key: str, default: int) -> int:
            return int(section.get(key, default))

        return cls(
            initial_liquid=max(0.0, req_float("initial_liquid", 20100.0)),
            initial_vault=max(0.0, req_float("initial_vault", 0.0)),
            base_unit=max(0.0, req_float("base_unit", 11.0)),
            entry_cold_trigger=max(0, req_int("entry_cold_trigger", 5)),
            step_multiplier=max(1.0, req_float("step_multiplier", 2.0)),
            max_depth=max(1, req_int("max_depth", 10)),
            target_mult=max(1.01, req_float("target_mult", 2.0)),
            hist_max_cold=max(1, req_int("hist_max_cold", 15)),
            post_stop_cooldown=max(0, req_int("post_stop_cooldown", 0)),
            integer_stakes=bool(section.get("integer_stakes", False)),
            walk_forward_folds=max(1, req_int("walk_forward_folds", 5)),
            vault_lock_ratio=min(1.0, max(0.0, req_float("vault_lock_ratio", 0.50))),
            vault_equity_weight=min(1.0, max(0.0, req_float("vault_equity_weight", 0.0))),
            vault_rescue_floor=max(0.0, req_float("vault_rescue_floor", 100.0)),
            vault_reserve_floor=max(0.0, req_float("vault_reserve_floor", 0.0)),
            max_rescues_per_streak=max(0, req_int("max_rescues_per_streak", 0)),
            max_total_drawdown_pct=min(1.0, max(0.0, req_float("max_total_drawdown_pct", default_dd_pct))),
            abort_active_on_high=bool(section.get("abort_active_on_high", default_abort_active)),
            solvency_min_liquid=max(0.0, req_float("solvency_min_liquid", 1.0)),
            gap_threshold_seconds=max(10.0, req_float("gap_threshold_seconds", default_gap)),
            dedup_by_round=bool(section.get("dedup_by_round", True)),
            p2_shadow_mode=bool(section.get("p2_shadow_mode", True)),
            p1_allocation_pct=min(1.0, max(0.0, req_float("p1_allocation_pct", 0.80))),
            p2_allocation_pct=min(1.0, max(0.0, req_float("p2_allocation_pct", 0.20))),
            bets_key=str(section.get("bets_key", cls.bets_key)),
            ts_keys=tuple(section.get("ts_keys", cls.ts_keys)),
            mult_keys=tuple(section.get("mult_keys", cls.mult_keys)),
            round_keys=tuple(section.get("round_keys", cls.round_keys)),
            config_source=source,
            config_hash=_config_hash(cfg),
            applied_fields=applied,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_source": self.config_source,
            "config_hash": self.config_hash,
            "initial_liquid": round(self.initial_liquid, 2),
            "initial_vault": round(self.initial_vault, 2),
            "initial_total": round(self.initial_liquid + self.initial_vault, 2),
            "base_unit": self.base_unit,
            "entry_cold_trigger": self.entry_cold_trigger,
            "step_multiplier": round(self.step_multiplier, 4),
            "max_depth": self.max_depth,
            "total_cold_rounds_survived": self.total_cold_rounds_survived,
            "hist_max_cold": self.hist_max_cold,
            "target_mult": self.target_mult,
            "post_stop_cooldown": self.post_stop_cooldown,
            "integer_stakes": self.integer_stakes,
            "walk_forward_folds": self.walk_forward_folds,
            "vault_lock_ratio": self.vault_lock_ratio,
            "vault_equity_weight": self.vault_equity_weight,
            "vault_rescue_floor": self.vault_rescue_floor,
            "vault_reserve_floor": self.vault_reserve_floor,
            "max_rescues_per_streak": self.max_rescues_per_streak,
            "max_total_drawdown_pct": self.max_total_drawdown_pct,
            "abort_active_on_high": self.abort_active_on_high,
            "solvency_min_liquid": self.solvency_min_liquid,
            "gap_threshold_seconds": self.gap_threshold_seconds,
            "dedup_by_round": self.dedup_by_round,
            "p2_shadow_mode": self.p2_shadow_mode,
            "p1_allocation_pct": self.p1_allocation_pct,
            "p2_allocation_pct": self.p2_allocation_pct,
            "applied_fields": list(self.applied_fields),
        }


# =============================================================================
# Pre-Audit, Time-Break Segmentation & Archive Anomaly Forensics
# =============================================================================
def _segment_runtime(
    cleaned: list[dict[str, Any]],
    gap_threshold_seconds: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    if not cleaned:
        return [], [], {
            "gap_threshold_seconds": gap_threshold_seconds,
            "session_count": 0,
            "time_gap_count": 0,
            "data_start_utc": None,
            "data_end_utc": None,
            "total_wall_clock_sec": 0.0,
            "total_wall_clock_human": "0s",
            "active_runtime_sec": 0.0,
            "active_runtime_human": "0s",
            "total_downtime_sec": 0.0,
            "total_downtime_human": "0s",
            "uptime_pct": 0.0,
            "longest_gap_sec": 0.0,
            "longest_gap_human": "0s",
            "median_round_interval_sec": 0.0,
            "forward_round_number_gaps": 0,
            "total_missing_round_numbers": 0,
            "round_number_resets": 0,
        }

    session_id = 1
    sessions: list[dict[str, Any]] = []
    time_gaps: list[dict[str, Any]] = []
    active_intervals: list[float] = []
    forward_rnum_gaps = 0
    total_missing_rnums = 0
    round_number_resets = 0
    total_downtime_sec = 0.0
    longest_gap_sec = 0.0

    def start_session(row: dict[str, Any], sid: int, gap_before_sec: float, missed_before: int) -> dict[str, Any]:
        return {
            "session_id": sid,
            "start_ts": row["_ts"] if row["_has_real_ts"] else None,
            "end_ts": row["_ts"] if row["_has_real_ts"] else None,
            "start_utc": _epoch_to_utc_iso(row["_ts"]) if row["_has_real_ts"] else None,
            "end_utc": _epoch_to_utc_iso(row["_ts"]) if row["_has_real_ts"] else None,
            "start_round": row.get("_round_id"),
            "end_round": row.get("_round_id"),
            "rounds_count": 1,
            "gap_before_sec": round(gap_before_sec, 2),
            "gap_before_human": _format_duration(gap_before_sec),
            "missed_round_numbers_before": missed_before,
        }

    cleaned[0]["_session_id"] = session_id
    cleaned[0]["_gap_break"] = False
    cleaned[0]["_gap_sec"] = 0.0
    cleaned[0]["_round_num_gap"] = 0
    cur_sess = start_session(cleaned[0], session_id, 0.0, 0)

    prev = cleaned[0]
    for row in cleaned[1:]:
        dt_sec = 0.0
        is_gap = False
        if prev["_has_real_ts"] and row["_has_real_ts"]:
            dt_sec = max(0.0, float(row["_ts"]) - float(prev["_ts"]))
            if dt_sec > gap_threshold_seconds:
                is_gap = True
            else:
                active_intervals.append(dt_sec)

        prev_rn = _parse_int_round_id(prev.get("_round_id"))
        cur_rn = _parse_int_round_id(row.get("_round_id"))
        rnum_gap = 0
        if prev_rn is not None and cur_rn is not None:
            if cur_rn > prev_rn + 1:
                rnum_gap = cur_rn - prev_rn - 1
                forward_rnum_gaps += 1
                total_missing_rnums += rnum_gap
            elif cur_rn < prev_rn:
                round_number_resets += 1

        row["_gap_break"] = is_gap
        row["_gap_sec"] = dt_sec if is_gap else 0.0
        row["_round_num_gap"] = rnum_gap

        if is_gap:
            sessions.append(cur_sess)
            total_downtime_sec += dt_sec
            longest_gap_sec = max(longest_gap_sec, dt_sec)
            gap_idx = len(time_gaps) + 1
            next_sid = session_id + 1
            time_gaps.append({
                "gap_index": gap_idx,
                "from_session": session_id,
                "to_session": next_sid,
                "after_round": prev.get("_round_id"),
                "before_round": row.get("_round_id"),
                "off_utc": _epoch_to_utc_iso(prev["_ts"]),
                "on_utc": _epoch_to_utc_iso(row["_ts"]),
                "downtime_sec": round(dt_sec, 2),
                "downtime_human": _format_duration(dt_sec),
                "round_number_gap": rnum_gap,
                "classification": _classify_gap(dt_sec),
            })
            session_id = next_sid
            row["_session_id"] = session_id
            cur_sess = start_session(row, session_id, dt_sec, rnum_gap)
        else:
            row["_session_id"] = session_id
            cur_sess["rounds_count"] += 1
            cur_sess["end_round"] = row.get("_round_id")
            if row["_has_real_ts"]:
                if cur_sess["start_ts"] is None:
                    cur_sess["start_ts"] = row["_ts"]
                    cur_sess["start_utc"] = _epoch_to_utc_iso(row["_ts"])
                cur_sess["end_ts"] = row["_ts"]
                cur_sess["end_utc"] = _epoch_to_utc_iso(row["_ts"])
        prev = row

    sessions.append(cur_sess)

    real_ts_vals = [r["_ts"] for r in cleaned if r["_has_real_ts"]]
    total_wall = (max(real_ts_vals) - min(real_ts_vals)) if len(real_ts_vals) >= 2 else 0.0
    active_runtime = 0.0
    for s in sessions:
        if s["start_ts"] is not None and s["end_ts"] is not None:
            dur = max(0.0, float(s["end_ts"]) - float(s["start_ts"]))
        else:
            dur = 0.0
        s["duration_sec"] = round(dur, 2)
        s["duration_human"] = _format_duration(dur)
        s["avg_round_sec"] = round(dur / max(1, s["rounds_count"] - 1), 2) if s["rounds_count"] > 1 else 0.0
        active_runtime += dur
        s.pop("start_ts", None)
        s.pop("end_ts", None)

    uptime_pct = (active_runtime / total_wall * 100.0) if total_wall > 0 else (100.0 if cleaned else 0.0)
    median_interval = 0.0
    if active_intervals:
        srt = sorted(active_intervals)
        mid = len(srt) // 2
        median_interval = srt[mid] if len(srt) % 2 == 1 else (srt[mid - 1] + srt[mid]) / 2.0

    continuity = {
        "gap_threshold_seconds": gap_threshold_seconds,
        "session_count": len(sessions),
        "time_gap_count": len(time_gaps),
        "data_start_utc": _epoch_to_utc_iso(min(real_ts_vals)) if real_ts_vals else None,
        "data_end_utc": _epoch_to_utc_iso(max(real_ts_vals)) if real_ts_vals else None,
        "total_wall_clock_sec": round(total_wall, 2),
        "total_wall_clock_human": _format_duration(total_wall),
        "active_runtime_sec": round(active_runtime, 2),
        "active_runtime_human": _format_duration(active_runtime),
        "total_downtime_sec": round(total_downtime_sec, 2),
        "total_downtime_human": _format_duration(total_downtime_sec),
        "uptime_pct": round(uptime_pct, 2),
        "longest_gap_sec": round(longest_gap_sec, 2),
        "longest_gap_human": _format_duration(longest_gap_sec),
        "median_round_interval_sec": round(median_interval, 2),
        "forward_round_number_gaps": forward_rnum_gaps,
        "total_missing_round_numbers": total_missing_rnums,
        "round_number_resets": round_number_resets,
    }
    return sessions, time_gaps, continuity


def compute_archive_physics_and_anomalies(
    cleaned: list[dict[str, Any]],
    target_mult: float,
    cold_trigger: int,
    continuous: bool = False,
) -> dict[str, Any]:
    """
    Audits target hit physics, max cold streaks (with exact coordinates),
    conditional win rate after `cold_streak >= T` vs unconditional baseline
    (flags stuck-DOM duplicates / anomalous clusters!), identical multiplier
    bursts, and fast-interval (<3s) bursts.
    """
    n = len(cleaned)
    if n == 0:
        return {"total_rounds": 0, "target_physics": [], "anomalies": {}}

    targets = (1.50, 1.75, 1.90, 1.95, 2.00, 2.25, 2.50, 3.00)
    hits_by_t = {t: 0 for t in targets}

    cur_cold_2x = 0
    max_cold_2x = 0
    max_cold_2x_info: dict[str, Any] = {}
    cur_cold_2x_start: Any = None

    cur_cold_tgt = 0
    max_cold_tgt = 0
    max_cold_tgt_info: dict[str, Any] = {}
    cur_cold_tgt_start: Any = None

    # Conditional win-rate audit (catches serial bias / stuck-DOM loops)
    cond_bets = 0
    cond_wins = 0
    base_wins_tgt = 0
    cur_streak_for_cond = 0

    # Identical consecutive multiplier bursts
    prev_m: float | None = None
    ident_run = 0
    max_ident_run = 0
    ident_bursts_ge5 = 0
    max_ident_val = 0.0
    max_ident_round: Any = None

    # Fast-interval bursts (dt < 3s)
    prev_ts: float | None = None
    fast_dt_count = 0
    valid_bets_count = 0

    for idx, row in enumerate(cleaned, start=1):
        m = float(row["_mult"])
        rid = row.get("_round_id", idx)
        ts = row["_ts"] if row.get("_has_real_ts") else None
        gap_break = bool(row.get("_gap_break", False)) and (not continuous)

        if row.get("_total_bets") is not None and float(row["_total_bets"]) > 0:
            valid_bets_count += 1

        if gap_break:
            cur_cold_2x = 0
            cur_cold_tgt = 0
            cur_streak_for_cond = 0

        if prev_ts is not None and ts is not None and not gap_break:
            dt = ts - prev_ts
            if 0.0 <= dt < 3.0:
                fast_dt_count += 1
        if ts is not None:
            prev_ts = ts

        for t in targets:
            if m >= t:
                hits_by_t[t] += 1

        won_tgt = m >= target_mult
        if won_tgt:
            base_wins_tgt += 1
        if cur_streak_for_cond >= cold_trigger:
            cond_bets += 1
            if won_tgt:
                cond_wins += 1
        cur_streak_for_cond = 0 if won_tgt else (cur_streak_for_cond + 1)

        if m < 2.0:
            if cur_cold_2x == 0:
                cur_cold_2x_start = rid
            cur_cold_2x += 1
            if cur_cold_2x > max_cold_2x:
                max_cold_2x = cur_cold_2x
                max_cold_2x_info = {
                    "length": cur_cold_2x,
                    "start_round": cur_cold_2x_start,
                    "end_round": rid,
                    "end_utc": _epoch_to_utc_iso(ts) if ts is not None else None,
                    "session_id": int(row.get("_session_id", 1)),
                }
        else:
            cur_cold_2x = 0

        if m < target_mult:
            if cur_cold_tgt == 0:
                cur_cold_tgt_start = rid
            cur_cold_tgt += 1
            if cur_cold_tgt > max_cold_tgt:
                max_cold_tgt = cur_cold_tgt
                max_cold_tgt_info = {
                    "length": cur_cold_tgt,
                    "start_round": cur_cold_tgt_start,
                    "end_round": rid,
                    "end_utc": _epoch_to_utc_iso(ts) if ts is not None else None,
                    "session_id": int(row.get("_session_id", 1)),
                }
        else:
            cur_cold_tgt = 0

        if prev_m is not None and abs(m - prev_m) < 1e-9:
            ident_run += 1
        else:
            if ident_run >= 5:
                ident_bursts_ge5 += 1
            ident_run = 1
        if ident_run > max_ident_run:
            max_ident_run = ident_run
            max_ident_val = m
            max_ident_round = rid
        prev_m = m

    if ident_run >= 5:
        ident_bursts_ge5 += 1

    target_physics: list[dict[str, Any]] = []
    for t in targets:
        p_hit = hits_by_t[t] / float(n)
        ev_unit = p_hit * t - 1.0
        target_physics.append({
            "target_mult": t,
            "hits": hits_by_t[t],
            "hit_rate_pct": round(100.0 * p_hit, 3),
            "theoretical_fair_pct": round(100.0 / t, 3),
            "ev_per_unit_pct": round(100.0 * ev_unit, 3),
            "implied_house_edge_pct": round(-100.0 * ev_unit, 3),
        })

    base_wr = base_wins_tgt / float(n)
    cond_wr = (cond_wins / float(cond_bets)) if cond_bets > 0 else 0.0
    se = math.sqrt(max(1e-9, base_wr * (1.0 - base_wr) / max(1, cond_bets))) if cond_bets > 0 else 0.0
    z_score = ((cond_wr - base_wr) / se) if se > 0 else 0.0

    flags: list[str] = []
    if cond_bets >= 100 and abs(z_score) >= 3.5:
        flags.append(
            f"CONDITIONAL_WINRATE_ANOMALY (z={z_score:+.2f}: P(>={target_mult}x | cold>={cold_trigger})="
            f"{cond_wr:.2%} vs baseline {base_wr:.2%} — inspect archive for duplicated/stuck low-multiplier bursts)"
        )
    if max_ident_run >= 6:
        flags.append(
            f"IDENTICAL_MULTIPLIER_BURST ({max_ident_run}x consecutive {max_ident_val:.2f}x ending at round {max_ident_round})"
        )
    if n > 0 and (fast_dt_count / float(n)) > 0.05:
        flags.append(f"FAST_INTERVAL_BURSTS ({fast_dt_count} transitions with dt < 3.0s)")

    return {
        "mode": "continuous" if continuous else "gap_aware",
        "total_rounds": n,
        "valid_volume_records": valid_bets_count,
        "vol_coverage_pct": round(100.0 * valid_bets_count / float(n), 2),
        "max_cold_streak_lt_2x": max_cold_2x,
        "max_cold_streak_lt_2x_detail": max_cold_2x_info,
        "max_cold_streak_lt_target": max_cold_tgt,
        "max_cold_streak_lt_target_detail": max_cold_tgt_info,
        "baseline_win_rate_pct": round(100.0 * base_wr, 3),
        "conditional_trigger_bets": cond_bets,
        "conditional_trigger_wins": cond_wins,
        "conditional_win_rate_pct": round(100.0 * cond_wr, 3),
        "conditional_vs_baseline_z": round(z_score, 2),
        "target_physics": target_physics,
        "anomalies": {
            "max_identical_multiplier_run": max_ident_run,
            "max_identical_multiplier_value": max_ident_val,
            "max_identical_multiplier_end_round": max_ident_round,
            "identical_bursts_ge5": ident_bursts_ge5,
            "fast_dt_under_3s_count": fast_dt_count,
            "flags": flags,
        },
    }


def run_pre_audit(
    rows: list[dict[str, Any]],
    cfg: A4Config,
    load_stats: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    raw_count = len(rows)
    seen_hashes: set[str] = set()
    exact_dups = 0
    neg_dt_count = 0
    zero_dt_count = 0
    outlier_ts_count = 0
    missing_ts_count = 0
    missing_mult_count = 0
    invalid_mult_count = 0
    prev_ts: float | None = None
    enriched_list: list[dict[str, Any]] = []

    for row in rows:
        h = record_digest(row)
        if h in seen_hashes:
            exact_dups += 1
            continue
        seen_hashes.add(h)
        ts = parse_ts(row, cfg.ts_keys)
        mult, mult_status = parse_mult(row, cfg.mult_keys)
        if mult is None:
            if mult_status == "invalid":
                invalid_mult_count += 1
            else:
                missing_mult_count += 1
            continue

        has_real_ts = ts is not None and MIN_VALID_EPOCH <= ts <= MAX_VALID_EPOCH
        if ts is None:
            missing_ts_count += 1
        elif not has_real_ts:
            outlier_ts_count += 1
        else:
            if prev_ts is not None:
                dt = ts - prev_ts
                if dt < 0:
                    neg_dt_count += 1
                elif dt == 0:
                    zero_dt_count += 1
            prev_ts = ts

        round_id = next(
            (row[k] for k in cfg.round_keys if k in row and row[k] is not None and str(row[k]).strip() != ""),
            None,
        )
        enriched = {
            "_line_no": int(row.get("_line_no", 0)),
            "_ts": ts if has_real_ts else None,
            "_has_real_ts": has_real_ts,
            "_mult": mult,
            "_round_id": round_id,
            "_total_bets": _parse_optional_number(row, ("total_bets_placed", "total_bets", "bets")),
            "_player_peak": _parse_optional_number(row, ("player_count_peak", "player_count")),
            "_is_recovered": bool(row.get("is_recovered") or row.get("is_catchup")),
            "_round_origin": str(row.get("round_origin") or "UNKNOWN"),
            "_telemetry_mode": str(row.get("telemetry_mode") or "unknown"),
            "_raw_digest": h,
        }
        # Preserve original bets_key presence for dedup ranking
        if cfg.bets_key in row:
            enriched[cfg.bets_key] = row[cfg.bets_key]
        enriched_list.append(enriched)

    # Reset-safe round deduplication:
    # Never collapse two rows that share a round_number purely by ID if they belong
    # to different timestamps/outage windows or disagree on crash multiplier.
    round_dups_collapsed = 0
    ambiguous_round_id_collisions = 0
    dedup_window_sec = min(120.0, max(30.0, float(cfg.gap_threshold_seconds)))
    if cfg.dedup_by_round:
        by_round: dict[Any, list[dict[str, Any]]] = {}
        cleaned: list[dict[str, Any]] = []
        for item in enriched_list:
            rk = _parse_int_round_id(item["_round_id"])
            dedup_key = rk if rk is not None else item["_round_id"]
            if dedup_key is None:
                cleaned.append(item)
                continue
            existing_list = by_round.get(dedup_key)
            if not existing_list:
                by_round[dedup_key] = [item]
                cleaned.append(item)
                continue

            matched_idx: int | None = None
            for idx_e, prev_item in enumerate(existing_list):
                same_mult = abs(float(item["_mult"]) - float(prev_item["_mult"])) <= 1e-6
                if item["_has_real_ts"] and prev_item["_has_real_ts"]:
                    ts_diff = abs(float(item["_ts"]) - float(prev_item["_ts"]))
                    if ts_diff <= dedup_window_sec and same_mult:
                        matched_idx = idx_e
                        break
                elif (not item["_has_real_ts"]) and (not prev_item["_has_real_ts"]):
                    if same_mult and abs(int(item["_line_no"]) - int(prev_item["_line_no"])) <= 200:
                        matched_idx = idx_e
                        break

            if matched_idx is not None:
                round_dups_collapsed += 1
                prev_item = existing_list[matched_idx]
                if round_dedup_rank(item, cfg.bets_key) > round_dedup_rank(prev_item, cfg.bets_key):
                    existing_list[matched_idx] = item
                    for pos in range(len(cleaned) - 1, -1, -1):
                        if cleaned[pos] is prev_item:
                            cleaned[pos] = item
                            break
            else:
                ambiguous_round_id_collisions += 1
                existing_list.append(item)
                cleaned.append(item)
    else:
        cleaned = list(enriched_list)

    # Chronological ordering fix:
    # - All rows have real UTC timestamps: global UTC chronological sort.
    # - Mixed real + missing timestamps: NEVER shove all timestamped rows before
    #   all missing-timestamp rows. Preserve raw file order across mixed boundaries,
    #   sorting chronologically ONLY within contiguous timestamped blocks so
    #   missing-timestamp rows stay anchored between their actual neighbors.
    # - No rows have real timestamps: preserve raw file line order.
    real_ts_rows = sum(1 for r in cleaned if r["_has_real_ts"])
    mixed_ts_blocks = 0
    if cleaned and real_ts_rows == len(cleaned):
        ordering_method = "utc_timestamp"
        cleaned.sort(key=lambda r: (float(r["_ts"]), _parse_int_round_id(r["_round_id"]) or 0, int(r["_line_no"])))
    elif real_ts_rows == 0:
        ordering_method = "file_line_order"
        cleaned.sort(key=lambda r: int(r["_line_no"]))
    else:
        ordering_method = "anchored_file_order"
        cleaned.sort(key=lambda r: int(r["_line_no"]))
        reordered: list[dict[str, Any]] = []
        ts_block: list[dict[str, Any]] = []
        for r in cleaned:
            if r["_has_real_ts"]:
                ts_block.append(r)
            else:
                if ts_block:
                    ts_block.sort(
                        key=lambda x: (float(x["_ts"]), _parse_int_round_id(x["_round_id"]) or 0, int(x["_line_no"]))
                    )
                    reordered.extend(ts_block)
                    mixed_ts_blocks += 1
                    ts_block = []
                reordered.append(r)
        if ts_block:
            ts_block.sort(
                key=lambda x: (float(x["_ts"]), _parse_int_round_id(x["_round_id"]) or 0, int(x["_line_no"]))
            )
            reordered.extend(ts_block)
            mixed_ts_blocks += 1
        cleaned = reordered

    # Ensure downstream callers expecting numeric _ts never crash on None
    for r in cleaned:
        if not r["_has_real_ts"]:
            r["_ts"] = None

    sessions, time_gaps, continuity = _segment_runtime(cleaned, cfg.gap_threshold_seconds)

    # Post-sort negative dt verification (measured across adjacent timestamped rows)
    post_sort_neg_dt = 0
    prev_t: float | None = None
    for r in cleaned:
        if r["_has_real_ts"] and r["_ts"] is not None:
            if prev_t is not None and float(r["_ts"]) < prev_t:
                post_sort_neg_dt += 1
            prev_t = float(r["_ts"])

    recovered_in_replayed = sum(1 for r in cleaned if r.get("_is_recovered"))
    mult_only_in_replayed = sum(1 for r in cleaned if r.get("_telemetry_mode") == "multiplier_only")

    pre_audit = {
        "source_format": (load_stats or {}).get("source_format", "jsonl"),
        "source_path": (load_stats or {}).get("source_path"),
        "dataset_sha256": (load_stats or {}).get("dataset_sha256", ""),
        "dataset_size_bytes": (load_stats or {}).get("dataset_size_bytes", 0),
        "raw_rows": raw_count,
        "malformed_json_lines": (load_stats or {}).get("malformed_json_lines", 0),
        "exact_duplicates_removed": exact_dups,
        "missing_multiplier_skipped": missing_mult_count,
        "invalid_multiplier_skipped": invalid_mult_count,
        "missing_timestamp_count": missing_ts_count,
        "timestamp_outliers_flagged": outlier_ts_count,
        "ordering_method": ordering_method,
        "mixed_timestamp_blocks_sorted": mixed_ts_blocks,
        "negative_dt_in_raw_order": neg_dt_count,
        "negative_dt_after_sort": post_sort_neg_dt,
        "zero_dt_in_raw_order": zero_dt_count,
        "dedup_by_round": cfg.dedup_by_round,
        "round_number_duplicates_collapsed": round_dups_collapsed,
        "ambiguous_round_id_collisions": ambiguous_round_id_collisions,
        "round_number_resets": continuity.get("round_number_resets", 0),
        "recovered_rounds": (load_stats or {}).get("recovered_rounds", recovered_in_replayed),
        "recovered_rounds_replayed": recovered_in_replayed,
        "multiplier_only_rounds": (load_stats or {}).get("multiplier_only_rounds", mult_only_in_replayed),
        "replayed_rounds": len(cleaned),
        "time_gap_count": continuity["time_gap_count"],
        "session_count": continuity["session_count"],
        "forward_round_number_gaps": continuity["forward_round_number_gaps"],
        "total_missing_round_numbers": continuity["total_missing_round_numbers"],
        "data_quality_report": {
            "chronology_verified": post_sort_neg_dt == 0,
            "ordering_method": ordering_method,
            "mixed_timestamps_present": 0 < real_ts_rows < len(cleaned),
            "round_number_resets_detected": continuity.get("round_number_resets", 0),
            "ambiguous_round_id_collisions_preserved": ambiguous_round_id_collisions,
            "verified_round_duplicates_collapsed": round_dups_collapsed,
            "recovered_rounds_replayed": recovered_in_replayed,
            "multiplier_only_rounds_replayed": mult_only_in_replayed,
            "invalid_or_missing_multipliers_dropped": missing_mult_count + invalid_mult_count,
            "timestamp_outliers_flagged": outlier_ts_count,
            "outage_breaks": continuity["time_gap_count"],
            "sessions": continuity["session_count"],
        },
    }
    return cleaned, pre_audit, sessions, time_gaps, continuity


# =============================================================================
# Core Strategy A4 Simulation (FIXED Net-Profit Vault Lock + Entry Trigger T)
# =============================================================================
def _downsample_curve(
    curve: list[dict[str, Any]],
    max_pts: int = 2000,
) -> list[dict[str, Any]]:
    n = len(curve)
    if n <= max_pts or max_pts <= 2:
        return curve
    step = max(1, n // max_pts)
    kept: set[int] = set(range(0, n, step))
    kept.add(0)
    kept.add(n - 1)
    for i, pt in enumerate(curve):
        if pt.get("gap_break") or pt.get("ceiling_stop"):
            kept.add(i)
    # Cap ultra-dense gap marks gracefully if archive had thousands
    if len(kept) > max_pts * 2:
        idxs = sorted(kept)
        stride = max(1, len(idxs) // (max_pts * 2))
        kept = {idxs[k] for k in range(0, len(idxs), stride)} | {0, n - 1}
    return [curve[i] for i in sorted(kept)]


def simulate_segment(
    rounds: list[dict[str, Any]],
    cfg: A4Config,
    start_liquid: float,
    start_vault: float,
    global_step_offset: int = 0,
    continuous_mode: bool = False,
    max_curve_points: int = 2000,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[int, dict[str, Any]]]:
    """
    Config-faithful Strategy A4 ladder simulator:
      - Waits for `entry_cold_trigger` (`T`) consecutive rounds `< target_mult`
        before arming a recovery sequence (0 = bet every round).
      - Uses exact loss-free unit schedule (`compute_unit_schedule(target, max_depth)`).
      - Tracks `cycle_spent` and skims `vault_lock_ratio` STRICTLY from NET CYCLE
        PROFIT (`payout - cycle_spent > 0`), eliminating phantom principal drain.
      - Respects `abort_active_on_high: false` (drawdown abort checks only when idle).
      - In `gap_aware` mode (`continuous_mode=False`), resets cold streak, active
        ladder depth, and rescue counters across gaps > `gap_threshold_seconds`.
      - In `continuous` mode (`continuous_mode=True`), treats the entire sequence
        as one uninterrupted session with zero time-gap resets.
      - Verifies exact double-entry accounting:
          `start_total + sum(round_pnl) == final_liquid + final_vault`.
    """
    liquid = float(start_liquid)
    vault = float(start_vault)
    start_total = liquid + vault

    peak_liquid = liquid
    peak_vault = vault
    peak_total = start_total
    max_liquid_dd = 0.0
    max_vault_dd = 0.0
    max_total_dd = 0.0

    unit_sched = compute_unit_schedule(cfg.target_mult, cfg.max_depth)
    total_sched_units = sum(unit_sched)
    is_non_2x = abs(cfg.target_mult - 2.0) > 1e-9

    cold_streak = 0
    in_cycle = False
    depth = 0
    cycle_spent = 0.0
    cycle_unit = float(cfg.base_unit)
    cooldown_left = 0
    rescues_in_streak = 0

    realized_pnl_sum = 0.0
    total_turnover = 0.0
    total_gross_payout = 0.0
    total_vault_locked_net = 0.0
    total_rescued_kes = 0.0
    cycles_won = 0
    ceiling_stops = 0
    silent_solvency_halted_cycles = 0
    discontinued_sequences = 0
    streaks_reset_by_gap = 0
    gap_breaks = 0
    total_gap_downtime_sec = 0.0
    vault_rescues = 0
    blocked_rescues_reserve = 0
    blocked_rescues_cap = 0

    max_step_reached = 0
    max_cold_observed = 0
    max_stake_seen = 0.0
    step_win_histogram: dict[int, int] = {}

    bets = 0
    wins = 0
    losses = 0
    solvency_aborted = False
    abort_type: str | None = None
    abort_reason: str | None = None

    curve: list[dict[str, Any]] = []
    solvency_events: list[dict[str, Any]] = []
    gap_events: list[dict[str, Any]] = []
    sess_metrics: dict[int, dict[str, Any]] = {}

    def ensure_sess_metrics(sid: int, start_eq: float) -> dict[str, Any]:
        if sid not in sess_metrics:
            sess_metrics[sid] = {
                "start_equity": start_eq,
                "end_equity": start_eq,
                "peak_equity": start_eq,
                "max_drawdown": 0.0,
                "bets": 0,
                "wins": 0,
                "losses": 0,
                "ceiling_stops": 0,
                "discontinued_sequences": 0,
                "vault_rescues": 0,
                "replayed_rounds": 0,
            }
        return sess_metrics[sid]

    def record_abort(step_num: int, sid: int, round_id: Any, kind: str, reason: str) -> None:
        nonlocal solvency_aborted, abort_type, abort_reason
        solvency_aborted = True
        abort_type = kind
        abort_reason = reason
        solvency_events.append({
            "step": step_num,
            "session_id": sid,
            "round_id": round_id,
            "abort_type": kind,
            "liquid": round(liquid, 2),
            "vault": round(vault, 2),
            "total": round(liquid + vault, 2),
            "depth": depth,
            "rescues_in_streak": rescues_in_streak,
            "reason": reason,
        })

    n_rounds = len(rounds)
    sample_stride = 1 if n_rounds <= max_curve_points else max(1, n_rounds // max_curve_points)

    for idx, row in enumerate(rounds, start=1):
        step_num = global_step_offset + idx
        mult = float(row["_mult"])
        round_id = row.get("_round_id") if row.get("_round_id") is not None else step_num
        sid = 1 if continuous_mode else int(row.get("_session_id", 1))
        is_gap = (not continuous_mode) and bool(row.get("_gap_break", False)) and idx > 1
        gap_sec = float(row.get("_gap_sec", 0.0)) if is_gap else 0.0
        sm = ensure_sess_metrics(sid, liquid + vault)

        # 0. Gap handling (only in gap-aware mode)
        if is_gap:
            gap_breaks += 1
            total_gap_downtime_sec += gap_sec
            reset_depth = depth
            reset_rescues = rescues_in_streak
            reset_cold = cold_streak
            if in_cycle or depth > 0:
                discontinued_sequences += 1
                sm["discontinued_sequences"] += 1
            if cold_streak > 0:
                streaks_reset_by_gap += 1
            in_cycle = False
            depth = 0
            cycle_spent = 0.0
            cold_streak = 0
            rescues_in_streak = 0
            gap_events.append({
                "step": step_num,
                "session_id": sid,
                "round_id": round_id,
                "ts_utc": _epoch_to_utc_iso(row["_ts"]) if row.get("_has_real_ts") else None,
                "downtime_sec": round(gap_sec, 2),
                "downtime_human": _format_duration(gap_sec),
                "depth_reset_from": reset_depth,
                "cold_streak_reset_from": reset_cold,
                "rescues_reset_from": reset_rescues,
                "equity_at_resume": round(liquid + vault, 2),
            })

        sm["replayed_rounds"] += 1
        current_total = liquid + vault

        # 1. Peak-to-trough total-equity stop-loss (idle-gated unless abort_active_on_high=True)
        can_check_dd = cfg.abort_active_on_high or (not in_cycle)
        if can_check_dd and peak_total > 0 and cfg.max_total_drawdown_pct > 0:
            dd_pct = (peak_total - current_total) / peak_total
            if dd_pct >= cfg.max_total_drawdown_pct:
                record_abort(
                    step_num,
                    sid,
                    round_id,
                    "STOP_LOSS_DRAWDOWN",
                    (
                        f"Drawdown abort at round {round_id} (session {sid}): "
                        f"dd={dd_pct * 100:.2f}% >= {cfg.max_total_drawdown_pct * 100:.2f}% "
                        f"(liquid={liquid:.2f}, vault={vault:.2f}, total={current_total:.2f})"
                    ),
                )
                break

        # 2. Decide whether to enter/continue a betting cycle
        stopped_this_round = False
        ceiling_stop_marker = False
        if not in_cycle:
            if cooldown_left == 0 and cold_streak >= cfg.entry_cold_trigger:
                in_cycle = True
                depth = 0
                cycle_spent = 0.0
                cycle_unit = float(cfg.base_unit)

        if in_cycle:
            raw_stake = cycle_unit * unit_sched[depth]
            if cfg.integer_stakes:
                if _finalise_stake_int is not None:
                    _ap = _finalise_stake_int(
                        raw_stake,
                        limits=(liquid,),
                        minimum_kes=max(1, int(math.floor(cfg.solvency_min_liquid))),
                    )
                    desired_stake = float(_ap.approved_int)
                else:
                    desired_stake = float(math.floor(raw_stake))
            else:
                desired_stake = raw_stake

            # Rescue from vault BEFORE betting if liquid cannot cover the next ladder step
            if liquid < max(desired_stake, cfg.vault_rescue_floor) and vault > cfg.vault_reserve_floor:
                available_vault = max(0.0, vault - cfg.vault_reserve_floor)
                if available_vault <= 0.0:
                    blocked_rescues_reserve += 1
                elif cfg.max_rescues_per_streak > 0 and rescues_in_streak >= cfg.max_rescues_per_streak:
                    blocked_rescues_cap += 1
                else:
                    target_liquid = max(desired_stake, cfg.vault_rescue_floor)
                    needed = max(0.0, target_liquid - liquid)
                    rescue = min(available_vault, needed)
                    if rescue > 0.0:
                        vault -= rescue
                        liquid += rescue
                        total_rescued_kes += rescue
                        vault_rescues += 1
                        rescues_in_streak += 1
                        sm["vault_rescues"] += 1

            # Solvency check
            if liquid < cfg.solvency_min_liquid:
                available_vault = max(0.0, vault - cfg.vault_reserve_floor)
                if available_vault <= 0.0 or (
                    cfg.max_rescues_per_streak > 0 and rescues_in_streak >= cfg.max_rescues_per_streak
                ):
                    reason_tag = "reserve_protected" if available_vault <= 0.0 else "streak_rescue_cap"
                    record_abort(
                        step_num,
                        sid,
                        round_id,
                        "SOLVENCY_LIQUID_DEPLETED",
                        (
                            f"Solvency abort at round {round_id} (session {sid}, {reason_tag}): "
                            f"liquid={liquid:.2f}, vault={vault:.2f} (reserve_floor={cfg.vault_reserve_floor:.2f})"
                        ),
                    )
                    break

            stake = min(liquid, desired_stake)
            if stake >= cfg.solvency_min_liquid and stake > 0.0:
                bets += 1
                sm["bets"] += 1
                liquid -= stake
                cycle_spent += stake
                total_turnover += stake
                max_stake_seen = max(max_stake_seen, stake)
                max_step_reached = max(max_step_reached, depth + 1)

                if mult >= cfg.target_mult:
                    payout = stake * cfg.target_mult
                    round_net = payout - stake
                    cycle_net_profit = payout - cycle_spent  # TRUE net cycle profit!
                    liquid += payout
                    total_gross_payout += payout
                    realized_pnl_sum += round_net
                    wins += 1
                    cycles_won += 1
                    sm["wins"] += 1
                    win_step = depth + 1
                    step_win_histogram[win_step] = step_win_histogram.get(win_step, 0) + 1

                    # FIXED: Lock ONLY a fraction of TRUE NET CYCLE PROFIT into vault
                    if cycle_net_profit > 0.0 and cfg.vault_lock_ratio > 0.0:
                        locked = min(liquid, cycle_net_profit * cfg.vault_lock_ratio)
                        liquid -= locked
                        vault += locked
                        total_vault_locked_net += locked

                    in_cycle = False
                    depth = 0
                    cycle_spent = 0.0
                    rescues_in_streak = 0
                else:
                    realized_pnl_sum -= stake
                    losses += 1
                    sm["losses"] += 1
                    depth += 1
                    if depth >= cfg.max_depth:
                        ceiling_stops += 1
                        sm["ceiling_stops"] += 1
                        ceiling_stop_marker = True
                        in_cycle = False
                        depth = 0
                        cycle_spent = 0.0
                        rescues_in_streak = 0
                        if cfg.post_stop_cooldown > 0:
                            cooldown_left = cfg.post_stop_cooldown
                            stopped_this_round = True
            else:
                silent_solvency_halted_cycles += 1
                in_cycle = False
                depth = 0
                cycle_spent = 0.0
                rescues_in_streak = 0

        if (not stopped_this_round) and (not in_cycle) and cooldown_left > 0:
            cooldown_left -= 1

        # Update cold streak strictly post-settlement
        if mult < cfg.target_mult:
            cold_streak += 1
            if cold_streak > max_cold_observed:
                max_cold_observed = cold_streak
        else:
            cold_streak = 0

        total = liquid + vault
        peak_liquid = max(peak_liquid, liquid)
        peak_vault = max(peak_vault, vault)
        peak_total = max(peak_total, total)

        liquid_dd = peak_liquid - liquid
        vault_dd = peak_vault - vault
        total_dd = peak_total - total

        max_liquid_dd = max(max_liquid_dd, liquid_dd)
        max_vault_dd = max(max_vault_dd, vault_dd)
        max_total_dd = max(max_total_dd, total_dd)

        sm["end_equity"] = total
        sm["peak_equity"] = max(sm["peak_equity"], total)
        sm["max_drawdown"] = max(sm["max_drawdown"], sm["peak_equity"] - total)

        if idx == 1 or idx == n_rounds or is_gap or ceiling_stop_marker or (idx % sample_stride == 0):
            curve.append({
                "step": step_num,
                "session_id": sid,
                "round_id": round_id,
                "ts_utc": _epoch_to_utc_iso(row["_ts"]) if row.get("_has_real_ts") else None,
                "gap_break": is_gap,
                "gap_sec": round(gap_sec, 2) if is_gap else 0.0,
                "ceiling_stop": ceiling_stop_marker,
                "liquid": round(liquid, 2),
                "vault": round(vault, 2),
                "total": round(total, 2),
                "liquid_dd": round(liquid_dd, 2),
                "vault_dd": round(vault_dd, 2),
                "total_dd": round(total_dd, 2),
            })

    end_total = liquid + vault
    expected_total = start_total + realized_pnl_sum
    conservation_err = abs(end_total - expected_total)
    net_pnl = end_total - start_total
    ladder_full_cost = cfg.base_unit * total_sched_units
    margin_pct = (100.0 * net_pnl / total_turnover) if total_turnover > 0 else 0.0
    max_total_dd_pct = (100.0 * max_total_dd / peak_total) if peak_total > 0 else 0.0

    # Clear human-readable verdict explaining WHY net PnL is positive or negative
    survival_cap = cfg.total_cold_rounds_survived
    if solvency_aborted:
        verdict = (
            f"ABORTED ({abort_type}) before archive end — "
            f"check abort_reason; configured survival T+M={cfg.entry_cold_trigger}+{cfg.max_depth}={survival_cap} "
            f"vs max observed streak={max_cold_observed}."
        )
    elif ceiling_stops > 0:
        verdict = (
            f"CEILING_STOPS_HIT ({ceiling_stops}): observed cold streak ({max_cold_observed}) "
            f"exceeded configured survival T+M ({cfg.entry_cold_trigger}+{cfg.max_depth}={survival_cap})."
        )
    elif start_total < ladder_full_cost:
        verdict = (
            f"UNDERFUNDED_LADDER: start capital ({start_total:.2f}) < full {cfg.max_depth}-step cost "
            f"({ladder_full_cost:.2f}) at base_unit={cfg.base_unit}."
        )
    elif net_pnl >= 0:
        verdict = (
            f"SURVIVED_AND_PROFITABLE: max cold streak observed ({max_cold_observed}) <= "
            f"T+M ({survival_cap}), 0 ceiling stops, accounting delta={conservation_err:.6f}."
        )
    else:
        verdict = (
            f"NEGATIVE_WITH_0_STOPS: open/halted cycle or stake rounding drag "
            f"(silent_halted={silent_solvency_halted_cycles}, max_streak={max_cold_observed}, T+M={survival_cap})."
        )

    stats = {
        "mode": "continuous" if continuous_mode else "gap_aware",
        "start_liquid": round(start_liquid, 2),
        "start_vault": round(start_vault, 2),
        "start_total": round(start_total, 2),
        "final_liquid": round(liquid, 2),
        "final_vault": round(vault, 2),
        "final_total": round(end_total, 2),
        "net_pnl": round(net_pnl, 2),
        "roi_pct": round(100.0 * net_pnl / max(1e-9, start_total), 2),
        "total_turnover": round(total_turnover, 2),
        "gross_payout": round(total_gross_payout, 2),
        "profitability_margin_pct": round(margin_pct, 4),
        "vault_locked_from_net_profit": round(total_vault_locked_net, 2),
        "vault_rescued_kes": round(total_rescued_kes, 2),
        "max_liquid_drawdown": round(max_liquid_dd, 2),
        "max_vault_drawdown": round(max_vault_dd, 2),
        "max_total_drawdown": round(max_total_dd, 2),
        "max_total_drawdown_pct": round(max_total_dd_pct, 2),
        "rounds_total": n_rounds,
        "bets": bets,
        "wins": wins,
        "losses": losses,
        "cycles_won": cycles_won,
        "win_rate": round(wins / bets, 4) if bets else 0.0,
        "configured_entry_T": cfg.entry_cold_trigger,
        "configured_max_depth_M": cfg.max_depth,
        "configured_total_survival_T_plus_M": survival_cap,
        "ladder_full_cost_kes": round(ladder_full_cost, 2),
        "max_cold_streak_observed": max_cold_observed,
        "max_step_reached": max_step_reached,
        "max_stake_seen": round(max_stake_seen, 2),
        "step_win_histogram": {str(k): v for k, v in sorted(step_win_histogram.items())},
        "ceiling_stops": ceiling_stops,
        "silent_solvency_halted_cycles": silent_solvency_halted_cycles,
        "discontinued_sequences": discontinued_sequences,
        "streaks_reset_by_gap": streaks_reset_by_gap,
        "gap_breaks": gap_breaks,
        "downtime_sec": round(total_gap_downtime_sec, 2),
        "downtime_human": _format_duration(total_gap_downtime_sec),
        "vault_rescues": vault_rescues,
        "blocked_rescues_reserve": blocked_rescues_reserve,
        "blocked_rescues_cap": blocked_rescues_cap,
        "solvency_aborted": solvency_aborted,
        "abort_type": abort_type,
        "abort_reason": abort_reason,
        "double_entry_conserved": conservation_err <= 1e-4,
        "conservation_error": round(conservation_err, 6),
        "verdict": verdict,
    }
    return stats, _downsample_curve(curve, max_pts=max_curve_points), solvency_events, gap_events, sess_metrics


# =============================================================================
# Dual-Panel Live Architecture Comparison Suite (Merged from analyze_system1/backtest_a2)
# =============================================================================
def _run_dual_panel_matrix(
    cleaned: list[dict[str, Any]],
    cfg: A4Config,
    continuous_mode: bool,
) -> dict[str, Any]:
    if not _HAS_DUAL_PANEL or DualPanelExecutionEngine is None or DualPanelSniperConfig is None:
        return {"available": False, "reason": "dual_panel_sniper.py not importable", "arms": {}}

    init_bal = max(100.0, cfg.initial_liquid + cfg.initial_vault)
    gap_sec = 1e12 if continuous_mode else cfg.gap_threshold_seconds

    base_d = DualPanelSniperConfig(
        initial_bankroll=init_bal,
        p1_allocation_pct=cfg.p1_allocation_pct,
        p2_allocation_pct=cfg.p2_allocation_pct,
        m_base=max(4, min(18, cfg.max_depth)),
        p1_base_t=max(1, min(12, cfg.entry_cold_trigger if cfg.entry_cold_trigger >= 1 else 5)),
        p1_t_cap=min(max(1, min(18, cfg.max_depth)), 5),
        p1_target_mult=1.95,
        p1_vault_share=0.50,
        p1_vault_equity_weight=0.75,
        p1_post_stop_cooldown=10,
        p2_shadow_mode=cfg.p2_shadow_mode,
        gap_censor_sec=gap_sec,
    ).to_dict()

    def _mk(**ov: Any) -> Any:
        d = dict(base_d)
        d.update(ov)
        return DualPanelSniperConfig.from_dict(d)

    arm_specs = [
        {
            "id": "P1_CONFIG_T_M_FULL",
            "label": f"P1 Live Config (T={cfg.entry_cold_trigger}, M={min(18, cfg.max_depth)}, {cfg.target_mult:.2f}x)",
            "cfg": _mk(
                p1_allocation_pct=1.0,
                p2_allocation_pct=0.0,
                p1_base_t=max(1, min(12, cfg.entry_cold_trigger or 5)),
                m_base=max(4, min(18, cfg.max_depth)),
                p1_t_cap=max(4, min(18, cfg.max_depth)),
                p1_target_mult=max(1.06, cfg.target_mult),
                p1_vault_share=cfg.vault_lock_ratio,
                p1_vault_equity_weight=cfg.vault_equity_weight,
                p1_post_stop_cooldown=cfg.post_stop_cooldown,
                p2_shadow_mode=True,
            ),
            "p1": True,
            "p2": False,
            "fixed_t": max(1.06, cfg.target_mult),
        },
        {
            "id": "P1_PROMOTED_T6M9C5_195X",
            "label": "P1 Promoted Workhorse (T=6, M=9, cap=5, 1.95x, Eq75, CD=10)",
            "cfg": _mk(
                p1_allocation_pct=1.0,
                p2_allocation_pct=0.0,
                p1_base_t=6,
                m_base=9,
                p1_t_cap=5,
                p1_target_mult=1.95,
                p1_vault_share=0.50,
                p1_vault_equity_weight=0.75,
                p1_post_stop_cooldown=10,
                p2_shadow_mode=True,
            ),
            "p1": True,
            "p2": False,
            "fixed_t": 2.0,
        },
        {
            "id": "DUAL_LIVE_80_20",
            "label": "Dual-Panel 80/20 (P1 Promoted + P2 Dynamic Target Locker)",
            "cfg": _mk(
                p1_allocation_pct=0.80,
                p2_allocation_pct=0.20,
                p1_base_t=6,
                m_base=9,
                p1_t_cap=5,
                p1_target_mult=1.95,
                p2_shadow_mode=cfg.p2_shadow_mode,
            ),
            "p1": True,
            "p2": True,
            "fixed_t": None,
        },
        {
            "id": "DUAL_FIXED2X_80_20",
            "label": "Dual-Panel 80/20 (P1 Promoted + P2 Fixed 2.0x)",
            "cfg": _mk(
                p1_allocation_pct=0.80,
                p2_allocation_pct=0.20,
                p1_base_t=6,
                m_base=9,
                p1_t_cap=5,
                p1_target_mult=1.95,
                dynamic_target_enabled=False,
                p2_shadow_mode=cfg.p2_shadow_mode,
            ),
            "p1": True,
            "p2": True,
            "fixed_t": 2.0,
        },
        {
            "id": "P2_SNIPER_ISOLATED",
            "label": "P2 Dynamic Sniper Isolated (100% P2, D=5)",
            "cfg": _mk(
                p1_allocation_pct=0.0,
                p2_allocation_pct=1.0,
                p2_shadow_mode=False,
            ),
            "p1": False,
            "p2": True,
            "fixed_t": None,
        },
    ]

    arms_out: dict[str, Any] = {}
    for spec in arm_specs:
        eng = DualPanelExecutionEngine(
            cfg=spec["cfg"],
            enable_p1=spec["p1"],
            enable_p2=spec["p2"],
            force_fixed_target=spec["fixed_t"],
        )
        for row in cleaned:
            ts_ep = row["_ts"] if (not continuous_mode and row.get("_has_real_ts")) else None
            eng.step_round(
                float(row["_mult"]),
                ts_epoch=ts_ep,
                total_bets=row.get("_total_bets"),
                player_count=row.get("_player_peak"),
            )
        s = eng.summary()
        s["label"] = spec["label"]
        s["p2_shadow_mode"] = bool(spec["cfg"].p2_shadow_mode)
        arms_out[spec["id"]] = s

    return {
        "available": True,
        "mode": "continuous" if continuous_mode else "gap_aware",
        "arms": arms_out,
    }


# =============================================================================
# Full Backtest Orchestrator (Gap-Aware + Continuous Single-Session)
# =============================================================================
@dataclass
class A4BacktestResult:
    config: dict[str, Any] = field(default_factory=dict)
    mode_requested: str = "both"
    execution_mode: str = "DRY_RUN_VIRTUAL"
    git_commit_sha: str = "UNKNOWN_NO_GIT"
    pre_audit: dict[str, Any] = field(default_factory=dict)
    runtime_continuity: dict[str, Any] = field(default_factory=dict)
    physics_gap_aware: dict[str, Any] = field(default_factory=dict)
    physics_continuous: dict[str, Any] = field(default_factory=dict)
    overall: dict[str, Any] = field(default_factory=dict)
    continuous_overall: dict[str, Any] = field(default_factory=dict)
    folds: list[dict[str, Any]] = field(default_factory=list)
    continuous_folds: list[dict[str, Any]] = field(default_factory=list)
    sequential_walk_forward: dict[str, Any] = field(default_factory=dict)
    production_replay: dict[str, Any] = field(default_factory=dict)
    sessions: list[dict[str, Any]] = field(default_factory=list)
    time_gaps: list[dict[str, Any]] = field(default_factory=list)
    gap_events: list[dict[str, Any]] = field(default_factory=list)
    equity_curve: list[dict[str, Any]] = field(default_factory=list)
    continuous_equity_curve: list[dict[str, Any]] = field(default_factory=list)
    solvency_events: list[dict[str, Any]] = field(default_factory=list)
    continuous_solvency_events: list[dict[str, Any]] = field(default_factory=list)
    dual_panel_gap_aware: dict[str, Any] = field(default_factory=dict)
    dual_panel_continuous: dict[str, Any] = field(default_factory=dict)
    time_break_policy: dict[str, str] = field(default_factory=dict)


def _run_walk_forward(
    rounds: list[dict[str, Any]],
    cfg: A4Config,
    continuous_mode: bool,
) -> list[dict[str, Any]]:
    """Independent segment stress tests (resets capital and streak state at every segment)."""
    folds: list[dict[str, Any]] = []
    n = len(rounds)
    if n == 0:
        return folds
    fold_size = max(1, n // cfg.walk_forward_folds)
    for f_idx in range(cfg.walk_forward_folds):
        lo = f_idx * fold_size
        hi = n if f_idx == cfg.walk_forward_folds - 1 else min(n, (f_idx + 1) * fold_size)
        if lo >= n:
            break
        chunk = rounds[lo:hi]
        f_stats, _, _, _, _ = simulate_segment(
            rounds=chunk,
            cfg=cfg,
            start_liquid=cfg.initial_liquid,
            start_vault=cfg.initial_vault,
            global_step_offset=lo,
            continuous_mode=continuous_mode,
            max_curve_points=200,
        )
        f_stats["fold"] = f_idx + 1
        f_stats["evaluation_type"] = "independent_segment_stress_reset_per_fold"
        f_stats["rounds_range"] = f"{lo + 1}..{hi}"
        f_stats["session_count"] = 1 if continuous_mode else len({int(r.get("_session_id", 1)) for r in chunk})
        f_ts = [float(r["_ts"]) for r in chunk if r.get("_has_real_ts") and r["_ts"] is not None]
        f_stats["start_utc"] = _epoch_to_utc_iso(min(f_ts)) if f_ts else None
        f_stats["end_utc"] = _epoch_to_utc_iso(max(f_ts)) if f_ts else None
        folds.append(f_stats)
    return folds


def _run_sequential_walk_forward(
    rounds: list[dict[str, Any]],
    cfg: A4Config,
    continuous_mode: bool = False,
    warmup_frac: float = 0.20,
    n_oos_folds: int | None = None,
) -> dict[str, Any]:
    """
    True sequential chronological out-of-sample (OOS) walk-forward evaluation.

    1. Warm-up window `[0, warmup_end)` ONLY populates past-only cold streak / gap state
       with zero betting.
    2. OOS folds run strictly sequentially while preserving liquid capital, vault,
       cold streak, active ladder depth, cycle spent, rescue counts, and cooldown
       across every fold boundary (NO artificial per-fold resets).
    """
    n = len(rounds)
    k_folds = max(1, int(n_oos_folds or cfg.walk_forward_folds))
    if n == 0:
        return {"evaluation_type": "sequential_stateful_oos", "warmup_rounds": 0, "folds": []}

    warmup_frac = max(0.0, min(0.5, float(warmup_frac)))
    warmup_end = int(round(n * warmup_frac))
    if warmup_end >= n:
        warmup_end = max(0, n - 1)

    cold_streak = 0
    for i in range(warmup_end):
        row = rounds[i]
        is_gap = (not continuous_mode) and bool(row.get("_gap_break", False)) and i > 0
        if is_gap:
            cold_streak = 0
        if float(row["_mult"]) < cfg.target_mult:
            cold_streak += 1
        else:
            cold_streak = 0

    oos_len = n - warmup_end
    fold_size = max(1, oos_len // k_folds)
    unit_sched = compute_unit_schedule(cfg.target_mult, cfg.max_depth)

    liquid = float(cfg.initial_liquid)
    vault = float(cfg.initial_vault)
    in_cycle = False
    depth = 0
    cycle_spent = 0.0
    cycle_unit = float(cfg.base_unit)
    cooldown_left = 0
    rescues_in_streak = 0
    aborted = False
    abort_reason: str | None = None

    peak_total = liquid + vault
    folds_out: list[dict[str, Any]] = []

    for f_idx in range(k_folds):
        lo = warmup_end + f_idx * fold_size
        hi = n if f_idx == k_folds - 1 else min(n, warmup_end + (f_idx + 1) * fold_size)
        if lo >= n:
            break

        f_start_total = liquid + vault
        f_start_liquid = liquid
        f_start_vault = vault
        f_carried_cold = cold_streak
        f_carried_depth = depth
        f_carried_in_cycle = in_cycle
        f_peak = f_start_total
        f_max_dd = 0.0
        f_bets = 0
        f_wins = 0
        f_losses = 0
        f_stops = 0
        f_max_cold = cold_streak
        f_turnover = 0.0
        f_realized_pnl = 0.0
        f_gap_breaks = 0

        if not aborted:
            for idx in range(lo, hi):
                row = rounds[idx]
                mult = float(row["_mult"])
                is_gap = (not continuous_mode) and bool(row.get("_gap_break", False)) and idx > 0
                if is_gap:
                    f_gap_breaks += 1
                    in_cycle = False
                    depth = 0
                    cycle_spent = 0.0
                    cold_streak = 0
                    rescues_in_streak = 0

                cur_total = liquid + vault
                can_check_dd = cfg.abort_active_on_high or (not in_cycle)
                if can_check_dd and peak_total > 0 and cfg.max_total_drawdown_pct > 0:
                    if (peak_total - cur_total) / peak_total >= cfg.max_total_drawdown_pct:
                        aborted = True
                        abort_reason = f"STOP_LOSS_DRAWDOWN at fold {f_idx + 1} round {idx + 1}"
                        break

                stopped_this_round = False
                if not in_cycle and cooldown_left == 0 and cold_streak >= cfg.entry_cold_trigger:
                    in_cycle = True
                    depth = 0
                    cycle_spent = 0.0
                    cycle_unit = float(cfg.base_unit)

                if in_cycle:
                    raw_stake = cycle_unit * unit_sched[depth]
                    if cfg.integer_stakes and _finalise_stake_int is not None:
                        desired = float(
                            _finalise_stake_int(
                                raw_stake,
                                limits=(liquid,),
                                minimum_kes=max(1, int(math.floor(cfg.solvency_min_liquid))),
                            ).approved_int
                        )
                    elif cfg.integer_stakes:
                        desired = float(math.floor(raw_stake))
                    else:
                        desired = raw_stake

                    if liquid < max(desired, cfg.vault_rescue_floor) and vault > cfg.vault_reserve_floor:
                        avail = max(0.0, vault - cfg.vault_reserve_floor)
                        rescue = min(avail, max(0.0, max(desired, cfg.vault_rescue_floor) - liquid))
                        if rescue > 0 and (cfg.max_rescues_per_streak == 0 or rescues_in_streak < cfg.max_rescues_per_streak):
                            vault -= rescue
                            liquid += rescue
                            rescues_in_streak += 1

                    stake = min(liquid, desired)
                    if stake >= cfg.solvency_min_liquid and stake > 0.0:
                        f_bets += 1
                        f_turnover += stake
                        liquid -= stake
                        cycle_spent += stake
                        if mult >= cfg.target_mult:
                            payout = stake * cfg.target_mult
                            rnet = payout - stake
                            cnet = payout - cycle_spent
                            liquid += payout
                            f_realized_pnl += rnet
                            f_wins += 1
                            if cnet > 0.0 and cfg.vault_lock_ratio > 0.0:
                                locked = min(liquid, cnet * cfg.vault_lock_ratio)
                                liquid -= locked
                                vault += locked
                            in_cycle = False
                            depth = 0
                            cycle_spent = 0.0
                            rescues_in_streak = 0
                        else:
                            f_realized_pnl -= stake
                            f_losses += 1
                            depth += 1
                            if depth >= cfg.max_depth:
                                f_stops += 1
                                in_cycle = False
                                depth = 0
                                cycle_spent = 0.0
                                rescues_in_streak = 0
                                if cfg.post_stop_cooldown > 0:
                                    cooldown_left = cfg.post_stop_cooldown
                                    stopped_this_round = True
                    else:
                        in_cycle = False
                        depth = 0
                        cycle_spent = 0.0
                        rescues_in_streak = 0
                        aborted = True
                        abort_reason = f"SOLVENCY_LIQUID_DEPLETED at fold {f_idx + 1} round {idx + 1}"
                        break

                if (not stopped_this_round) and (not in_cycle) and cooldown_left > 0:
                    cooldown_left -= 1

                if mult < cfg.target_mult:
                    cold_streak += 1
                    f_max_cold = max(f_max_cold, cold_streak)
                else:
                    cold_streak = 0

                tot = liquid + vault
                peak_total = max(peak_total, tot)
                f_peak = max(f_peak, tot)
                f_max_dd = max(f_max_dd, f_peak - tot)

        f_end_total = liquid + vault
        f_pnl = f_end_total - f_start_total
        f_err = abs((f_start_total + f_realized_pnl) - f_end_total)
        chunk = rounds[lo:hi]
        f_ts = [float(r["_ts"]) for r in chunk if r.get("_has_real_ts") and r["_ts"] is not None]
        folds_out.append({
            "fold": f_idx + 1,
            "evaluation_type": "sequential_stateful_oos",
            "rounds_range": f"{lo + 1}..{hi}",
            "start_utc": _epoch_to_utc_iso(min(f_ts)) if f_ts else None,
            "end_utc": _epoch_to_utc_iso(max(f_ts)) if f_ts else None,
            "carried_cold_streak_in": f_carried_cold,
            "carried_depth_in": f_carried_depth,
            "carried_in_cycle": f_carried_in_cycle,
            "start_liquid": round(f_start_liquid, 2),
            "start_vault": round(f_start_vault, 2),
            "start_total": round(f_start_total, 2),
            "end_liquid": round(liquid, 2),
            "end_vault": round(vault, 2),
            "end_total": round(f_end_total, 2),
            "net_pnl": round(f_pnl, 2),
            "turnover": round(f_turnover, 2),
            "max_total_drawdown": round(f_max_dd, 2),
            "bets": f_bets,
            "wins": f_wins,
            "losses": f_losses,
            "win_rate": round(f_wins / f_bets, 4) if f_bets else 0.0,
            "ceiling_stops": f_stops,
            "gap_breaks": f_gap_breaks,
            "max_cold_streak_observed": f_max_cold,
            "double_entry_conserved": f_err <= 1e-4,
            "conservation_error": round(f_err, 6),
            "aborted_state": aborted,
        })

    return {
        "evaluation_type": "sequential_stateful_oos",
        "mode": "continuous" if continuous_mode else "gap_aware",
        "warmup_rounds": warmup_end,
        "oos_rounds": n - warmup_end,
        "start_total": round(cfg.initial_liquid + cfg.initial_vault, 2),
        "end_total": round(liquid + vault, 2),
        "total_oos_pnl": round((liquid + vault) - (cfg.initial_liquid + cfg.initial_vault), 2),
        "aborted": aborted,
        "abort_reason": abort_reason,
        "folds": folds_out,
    }


def run_production_replay(
    rounds: list[dict[str, Any]],
    raw_cfg: dict[str, Any],
    *,
    continuous_mode: bool = False,
    max_rounds: int | None = None,
) -> dict[str, Any]:
    """
    Production-engine faithful dry-run replay reusing:
      - IntelligencePolicy.from_config(raw_cfg)
      - AuthoritativeTMPolicy (single T/M reconciliation authority)
      - CapitalRiskAuthority(raw_cfg)
      - CapitalAuthorizationService (reserve floor, single balance reservation, P2 downgrade)
      - BetLifecycleLedger (propose -> authorize -> reserve -> mark_simulated_submitted
        -> mark_simulated / mark_simulated_rejected -> settle_simulated + verify_conservation)
      - stake_policy.finalise_stake_int (canonical whole-KES ROUND_DOWN)

    Strict causality: decision at round `t` sees ONLY outcomes from `0 .. t-1`.
    Panel 1 and Panel 2 accounting are strictly separated. Rejected and capital-blocked
    decisions NEVER contribute hypothetical winnings to realized P&L. Shadow-only
    signals are recorded separately and never touch virtual cash or orders.
    """
    if not _HAS_PROD_ENGINES:
        return {
            "available": False,
            "reason": "One or more production P0 modules could not be imported.",
        }

    bot_cfg = raw_cfg.get("bot") if isinstance(raw_cfg.get("bot"), dict) else {}
    strat_cfg = raw_cfg.get("strategy") if isinstance(raw_cfg.get("strategy"), dict) else {}
    ctrl_cfg = raw_cfg.get("control") if isinstance(raw_cfg.get("control"), dict) else {}
    cra_cfg = raw_cfg.get("capital_risk_authority") if isinstance(raw_cfg.get("capital_risk_authority"), dict) else {}
    p2h_cfg = raw_cfg.get("p2_hunter") if isinstance(raw_cfg.get("p2_hunter"), dict) else {}

    ipolicy = _IntelligencePolicy.from_config(raw_cfg)
    t_range = strat_cfg.get("T_range", [2, 7])
    m_range = strat_cfg.get("M_range", [6, 12])
    base_T = int(strat_cfg.get("T", strat_cfg.get("base_T", 5)))
    base_M = int(strat_cfg.get("M", strat_cfg.get("base_M", 10)))
    hist_max_cold = int(strat_cfg.get("hist_max_cold", 15))
    require_full_cover = bool(strat_cfg.get("require_full_cover", True))
    lock_during_seq = bool(strat_cfg.get("lock_during_sequence", True))
    tm_policy = _AuthoritativeTMPolicy(
        base_T=base_T,
        base_M=base_M,
        t_range=(int(t_range[0]), int(t_range[1])),
        m_range=(int(m_range[0]), int(m_range[1])),
        hist_max_cold=hist_max_cold,
        require_full_cover=require_full_cover,
        lock_during_sequence=lock_during_seq,
    )
    cra = _CapitalRiskAuthority(raw_cfg)
    reserve_floor = float(cra_cfg.get("reserve_floor_kes", 5.0))
    min_stake_int = max(1, int(math.floor(float(bot_cfg.get("min_stake", 1.0)))))
    max_bet_amount = float(bot_cfg.get("max_bet_amount", 11253.0))
    base_unit = float(strat_cfg.get("base_stake", bot_cfg.get("start_bet_amount", 11.0)))
    target_mult = max(1.01, float(strat_cfg.get("min_multiplier_target", 2.0)))
    vault_lock_ratio = max(0.0, min(1.0, float(ctrl_cfg.get("p1_to_vault_fraction", 0.50))))
    panel2_enabled = bool(ctrl_cfg.get("panel2_enabled", True))
    p2_live_hunter = ipolicy.hunter_a_live_enabled or ipolicy.hunter_b_live_enabled
    p2_shadow_mode = bool(p2h_cfg.get("shadow_mode", True)) or (not p2_live_hunter)
    p2_target_mult = max(1.10, float(ctrl_cfg.get("sec_target_min", 2.0)))

    initial_liquid = max(0.0, float(bot_cfg.get("dry_run_balance", 20100.0)))
    initial_vault = max(0.0, float(ctrl_cfg.get("initial_reserved_profit", 0.0)))
    liquid = initial_liquid
    vault = initial_vault
    start_total = initial_liquid + initial_vault

    cas = _CapitalAuthorizationService(
        reserve_floor_kes=reserve_floor,
        minimum_stake_kes=min_stake_int,
        p2_downgrade_policy=_CRADowngradePolicy.HALT,
    )
    ledger = _BetLifecycleLedger(starting_equity=start_total)

    # Reconcile authoritative T/M once at boot
    boot_tm = tm_policy.reconcile(
        current_T=base_T,
        current_M=base_M,
        proposals=[],
        active_sequence=False,
    )
    eff_T = int(boot_tm.final_T)
    eff_M = int(boot_tm.final_M)
    unit_sched = compute_unit_schedule(target_mult, eff_M)

    def _new_panel_bucket(panel_id: str) -> dict[str, Any]:
        return {
            "panel_id": panel_id,
            "bets_placed": 0,
            "bets_rejected": 0,
            "capital_blocked": 0,
            "wins": 0,
            "losses": 0,
            "turnover": 0.0,
            "gross_payout": 0.0,
            "net_pnl": 0.0,
            "current_losing_streak": 0,
            "max_losing_streak": 0,
            "max_step_reached": 0,
        }

    p1_stats = _new_panel_bucket("P1")
    p2_stats = _new_panel_bucket("P2")
    shadow_stats = {
        "p2_shadow_signals": 0,
        "p2_shadow_would_win": 0,
        "p2_shadow_would_lose": 0,
        "p2_shadow_flat_pnl_kes": 0.0,
        "spell_shadow_signals": 0,
        "fusion_shadow_signals": 0,
    }

    replay_slice = rounds[:max_rounds] if max_rounds is not None else rounds
    cold_streak = 0
    in_cycle = False
    depth = 0
    cycle_spent = 0.0
    ceiling_stops = 0
    solvency_failures = 0
    vault_locked_total = 0.0
    vault_rescued_total = 0.0
    peak_total = start_total
    max_dd_kes = 0.0
    max_dd_pct = 0.0
    peak_utilization_pct = 0.0
    max_cold_observed = 0
    recent_mults: deque[float] = deque(maxlen=60)

    for idx, row in enumerate(replay_slice, start=1):
        mult = float(row["_mult"])
        r_id = _parse_int_round_id(row.get("_round_id")) or idx
        is_gap = (not continuous_mode) and bool(row.get("_gap_break", False)) and idx > 1
        if is_gap:
            in_cycle = False
            depth = 0
            cycle_spent = 0.0
            cold_streak = 0
            recent_mults.clear()

        # STRICT CAUSALITY: everything before settlement uses ONLY `cold_streak`, `recent_mults`, `liquid`, `vault`.
        cur_total = liquid + vault
        dd_pct = ((peak_total - cur_total) / peak_total) if peak_total > 0 else 0.0

        # Shadow recommendation telemetry (never touches virtual cash or orders)
        if len(recent_mults) >= 20:
            low_frac = sum(1 for m in recent_mults if m < 2.0) / float(len(recent_mults))
            if low_frac >= 0.65:
                shadow_stats["spell_shadow_signals"] += 1
            if ipolicy.soft_knobs_use_shadow_fusion and cold_streak >= max(2, eff_T - 1):
                shadow_stats["fusion_shadow_signals"] += 1

        p2_signal = panel2_enabled and cold_streak >= max(2, eff_T - 1) and len(recent_mults) >= 10
        if p2_signal and p2_shadow_mode:
            shadow_stats["p2_shadow_signals"] += 1
            if mult >= p2_target_mult:
                shadow_stats["p2_shadow_would_win"] += 1
                shadow_stats["p2_shadow_flat_pnl_kes"] += round(base_unit * (p2_target_mult - 1.0), 2)
            else:
                shadow_stats["p2_shadow_would_lose"] += 1
                shadow_stats["p2_shadow_flat_pnl_kes"] -= round(base_unit, 2)

        # Panel 1 entry decision
        if not in_cycle and cold_streak >= eff_T:
            in_cycle = True
            depth = 0
            cycle_spent = 0.0

        p1_active_round_stake = 0.0
        p2_active_round_stake = 0.0
        round_ledger_events: list[tuple[str, str, int, float, dict[str, Any]]] = []

        if in_cycle and depth < eff_M:
            raw_p1_stake = base_unit * unit_sched[depth]
            # Vault rescue strictly before checking CAS balance if liquid < desired
            if liquid < raw_p1_stake and vault > 0.0:
                rescue = min(vault, raw_p1_stake - liquid)
                if rescue > 0.0:
                    vault -= rescue
                    liquid += rescue
                    vault_rescued_total += rescue

            cra_dec = cra.evaluate({
                "balance": liquid,
                "peak_balance": peak_total,
                "drawdown_pct": dd_pct,
                "current_step": depth + 1,
                "active_sequence": depth > 0,
                "proposed_stake": raw_p1_stake,
                "secondary_proposed_stake": 0.0,
                "injector_proposed_stake": 0.0,
            })

            entry = ledger.propose(
                round_id=r_id,
                panel_id="P1",
                strategy_id="A4_PROD_REPLAY",
                proposed_base=raw_p1_stake,
                proposed_injection=0,
                target_multiplier=f"{target_mult:.2f}",
                event_id=f"prod_r{idx}_p1",
            )
            cra_cap = min(max_bet_amount, float(cra_dec.max_stake)) if cra_dec.max_stake is not None else max_bet_amount
            cra_act_name = str(cra_dec.action.name).upper()
            cra_is_blocked = cra_act_name in ("BLOCK", "FREEZE", "HALT", "PAUSE") or (not cra_dec.allow_new_sequence and depth == 0)
            cra_is_downgraded = cra_act_name in ("DOWNGRADE", "REDUCE")
            auth = cas.authorize_panel(
                reservation_id=entry.event_id,
                panel_id="P1",
                proposed_base=raw_p1_stake,
                authoritative_balance=liquid,
                cra_max_stake=cra_cap,
                cra_blocked=cra_is_blocked,
                cra_downgraded=cra_is_downgraded,
                commit_reservation=True,
            )
            if not auth.approved or auth.approved_int < min_stake_int:
                ledger.mark_simulated_rejected(entry.event_id, note=str(auth.reason))
                p1_stats["bets_rejected"] += 1
                if "INSUFFICIENT" in str(auth.reason).upper() or "RESERVE" in str(auth.reason).upper():
                    p1_stats["capital_blocked"] += 1
                    solvency_failures += 1
                elif cra_is_blocked:
                    p1_stats["capital_blocked"] += 1
                in_cycle = False
                depth = 0
                cycle_spent = 0.0
            else:
                # Canonical integer rounding via stake_policy (already applied in CAS)
                p1_stake_int = int(auth.approved_int)
                ledger.authorize(entry.event_id, approved_combined_int=p1_stake_int, reason=str(auth.reason))
                ledger.reserve(entry.event_id, note="virtual_reserved")
                ledger.mark_simulated_submitted(entry.event_id, p1_stake_int, note="dry_run_submit")
                ledger.mark_simulated(entry.event_id, p1_stake_int, note="dry_run_virtual_placed")
                p1_active_round_stake = float(p1_stake_int)
                p1_stats["bets_placed"] += 1
                p1_stats["turnover"] += p1_active_round_stake
                p1_stats["max_step_reached"] = max(p1_stats["max_step_reached"], depth + 1)
                round_ledger_events.append((entry.event_id, "P1", p1_stake_int, target_mult, p1_stats))

        # Optional live P2 execution (ONLY if shadow_mode is False and hunter live is enabled)
        if p2_signal and (not p2_shadow_mode):
            raw_p2 = base_unit
            cra_dec2 = cra.evaluate({
                "balance": liquid,
                "peak_balance": peak_total,
                "drawdown_pct": dd_pct,
                "current_step": 1,
                "active_sequence": False,
                "proposed_stake": p1_active_round_stake,
                "secondary_proposed_stake": raw_p2,
                "injector_proposed_stake": 0.0,
            })
            e2 = ledger.propose(
                round_id=r_id,
                panel_id="P2",
                strategy_id="P2_HUNTER_LIVE",
                proposed_base=raw_p2,
                proposed_injection=0,
                target_multiplier=f"{p2_target_mult:.2f}",
                event_id=f"prod_r{idx}_p2",
            )
            cra_cap2 = min(max_bet_amount, float(cra_dec2.max_stake)) if cra_dec2.max_stake is not None else max_bet_amount
            cra2_act_name = str(cra_dec2.action.name).upper()
            cra2_blocked = cra2_act_name in ("BLOCK", "FREEZE", "HALT", "PAUSE") or (not cra_dec2.allow_secondary)
            cra2_downgraded = cra2_act_name in ("DOWNGRADE", "REDUCE")
            auth2 = cas.authorize_panel(
                reservation_id=e2.event_id,
                panel_id="P2",
                proposed_base=raw_p2,
                authoritative_balance=liquid,
                cra_max_stake=cra_cap2,
                cra_blocked=cra2_blocked,
                cra_downgraded=cra2_downgraded,
                commit_reservation=True,
            )
            if not auth2.approved or auth2.approved_int < min_stake_int:
                ledger.mark_simulated_rejected(e2.event_id, note=str(auth2.reason))
                p2_stats["bets_rejected"] += 1
                if "INSUFFICIENT" in str(auth2.reason).upper() or "RESERVE" in str(auth2.reason).upper() or cra2_blocked:
                    p2_stats["capital_blocked"] += 1
            else:
                p2_stake_int = int(auth2.approved_int)
                ledger.authorize(e2.event_id, approved_combined_int=p2_stake_int, reason=str(auth2.reason))
                ledger.reserve(e2.event_id, note="virtual_reserved")
                ledger.mark_simulated_submitted(e2.event_id, p2_stake_int, note="dry_run_submit")
                ledger.mark_simulated(e2.event_id, p2_stake_int, note="dry_run_virtual_placed")
                p2_active_round_stake = float(p2_stake_int)
                p2_stats["bets_placed"] += 1
                p2_stats["turnover"] += p2_active_round_stake
                p2_stats["max_step_reached"] = max(p2_stats["max_step_reached"], 1)
                round_ledger_events.append((e2.event_id, "P2", p2_stake_int, p2_target_mult, p2_stats))

        total_stake_round = p1_active_round_stake + p2_active_round_stake
        if liquid > 0 and total_stake_round > 0:
            peak_utilization_pct = max(peak_utilization_pct, 100.0 * total_stake_round / liquid)

        # Settlement (strictly post-decision using actual round `t` crash multiplier)
        for ev_id, pid, stake_int, tgt, bucket in round_ledger_events:
            won = mult >= tgt
            ok_settle, delta = ledger.settle_simulated(
                ev_id,
                won=won,
                payout_multiplier=f"{tgt:.4f}",
            )
            cas.release(ev_id)
            delta_f = float(delta)
            liquid += delta_f
            bucket["net_pnl"] += delta_f
            if won:
                payout = float(stake_int) * tgt
                bucket["gross_payout"] += payout
                bucket["wins"] += 1
                bucket["current_losing_streak"] = 0
                if pid == "P1":
                    cycle_spent += float(stake_int)
                    cnet = payout - cycle_spent
                    if cnet > 0.0 and vault_lock_ratio > 0.0:
                        locked = min(liquid, cnet * vault_lock_ratio)
                        liquid -= locked
                        vault += locked
                        vault_locked_total += locked
                    in_cycle = False
                    depth = 0
                    cycle_spent = 0.0
            else:
                bucket["losses"] += 1
                bucket["current_losing_streak"] += 1
                bucket["max_losing_streak"] = max(bucket["max_losing_streak"], bucket["current_losing_streak"])
                if pid == "P1":
                    cycle_spent += float(stake_int)
                    depth += 1
                    if depth >= eff_M:
                        ceiling_stops += 1
                        in_cycle = False
                        depth = 0
                        cycle_spent = 0.0

        # Update post-round causal history
        recent_mults.append(mult)
        if mult < target_mult:
            cold_streak += 1
            max_cold_observed = max(max_cold_observed, cold_streak)
        else:
            cold_streak = 0

        tot = liquid + vault
        peak_total = max(peak_total, tot)
        dd_kes = peak_total - tot
        max_dd_kes = max(max_dd_kes, dd_kes)
        if peak_total > 0:
            max_dd_pct = max(max_dd_pct, 100.0 * dd_kes / peak_total)

    def _finalize_bucket(b: dict[str, Any]) -> dict[str, Any]:
        placed = b["bets_placed"]
        turnover = b["turnover"]
        return {
            "panel_id": b["panel_id"],
            "bets_placed": placed,
            "bets_rejected": b["bets_rejected"],
            "capital_blocked": b["capital_blocked"],
            "wins": b["wins"],
            "losses": b["losses"],
            "win_rate": round(b["wins"] / placed, 4) if placed else 0.0,
            "turnover": round(turnover, 2),
            "gross_payout": round(b["gross_payout"], 2),
            "net_pnl": round(b["net_pnl"], 2),
            "roi_on_turnover_pct": round(100.0 * b["net_pnl"] / turnover, 4) if turnover > 0 else 0.0,
            "max_losing_streak": b["max_losing_streak"],
            "max_step_reached": b["max_step_reached"],
        }

    p1_out = _finalize_bucket(p1_stats)
    p2_out = _finalize_bucket(p2_stats)
    combined_total = liquid + vault
    phys_conserved, phys_delta, ledger_meta = ledger.verify_conservation()
    v_sum = ledger.virtual_summary()
    v_pnl = float(v_sum["virtual_realized_pnl"])
    expected_virtual_total = start_total + v_pnl
    virtual_delta = abs(expected_virtual_total - combined_total)
    virtual_conserved = (virtual_delta <= 0.02) and bool(phys_conserved)
    sh_sig = shadow_stats["p2_shadow_signals"]
    shadow_out = {
        **shadow_stats,
        "p2_shadow_mode": p2_shadow_mode,
        "p2_shadow_flat_pnl_kes": round(shadow_stats["p2_shadow_flat_pnl_kes"], 2),
        "p2_shadow_win_rate": round(shadow_stats["p2_shadow_would_win"] / sh_sig, 4) if sh_sig else 0.0,
        "isolated_from_virtual_cash": True,
    }

    return {
        "available": True,
        "execution_mode": "DRY_RUN_VIRTUAL",
        "mode": "continuous" if continuous_mode else "gap_aware",
        "rounds_replayed": len(replay_slice),
        "engines_reused": [
            "IntelligencePolicy",
            "AuthoritativeTMPolicy",
            "CapitalRiskAuthority",
            "CapitalAuthorizationService",
            "BetLifecycleLedger",
            "stake_policy.finalise_stake_int",
        ],
        "effective_tm": {
            "base_T": base_T,
            "base_M": base_M,
            "reconciled_T": eff_T,
            "reconciled_M": eff_M,
            "require_full_cover": require_full_cover,
            "lock_during_sequence": lock_during_seq,
        },
        "intelligence_modes": {
            "fusion_live": ipolicy.fusion_live_enabled,
            "hunter_a_live": ipolicy.hunter_a_live_enabled,
            "hunter_b_live": ipolicy.hunter_b_live_enabled,
            "spell_live": ipolicy.spell_live_enabled,
            "online_learning_live": ipolicy.online_learning_live_enabled,
            "p2_shadow_mode": p2_shadow_mode,
        },
        "start_total": round(start_total, 2),
        "final_liquid": round(liquid, 2),
        "final_vault": round(vault, 2),
        "final_total": round(combined_total, 2),
        "net_pnl": round(combined_total - start_total, 2),
        "roi_pct": round(100.0 * (combined_total - start_total) / max(1e-9, start_total), 2),
        "max_drawdown_kes": round(max_dd_kes, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "peak_capital_utilization_pct": round(peak_utilization_pct, 2),
        "vault_locked_net_profit": round(vault_locked_total, 2),
        "vault_rescued_kes": round(vault_rescued_total, 2),
        "ceiling_stops": ceiling_stops,
        "solvency_failures": solvency_failures,
        "max_cold_streak_observed": max_cold_observed,
        "panel_1": p1_out,
        "panel_2": p2_out,
        "shadow_recommendations": shadow_out,
        "virtual_capital_conserved": bool(virtual_conserved),
        "conservation_delta": round(virtual_delta, 6),
        "physical_ledger_untouched": bool(phys_conserved) and float(phys_delta) == 0.0,
        "ledger_virtual_summary": v_sum,
        "ledger_check_detail": ledger_meta,
    }


def run_backtest_a4(
    rounds: list[dict[str, Any]],
    cfg: A4Config,
    pre_audit: dict[str, Any],
    sessions: list[dict[str, Any]] | None = None,
    time_gaps: list[dict[str, Any]] | None = None,
    continuity: dict[str, Any] | None = None,
    mode: str = "both",
    include_dual_panel: bool = True,
    max_curve_points: int = 2000,
    raw_cfg: dict[str, Any] | None = None,
    include_production_replay: bool = False,
    warmup_frac: float = 0.20,
) -> A4BacktestResult:
    run_gap = mode in ("both", "gap-aware")
    run_cont = mode in ("both", "continuous")

    overall: dict[str, Any] = {}
    curve: list[dict[str, Any]] = []
    solv_events: list[dict[str, Any]] = []
    gap_events: list[dict[str, Any]] = []
    sess_metrics: dict[int, dict[str, Any]] = {}
    folds: list[dict[str, Any]] = []
    phys_gap: dict[str, Any] = {}
    dp_gap: dict[str, Any] = {}
    seq_wf: dict[str, Any] = {}
    prod_rep: dict[str, Any] = {}

    if run_gap:
        overall, curve, solv_events, gap_events, sess_metrics = simulate_segment(
            rounds=rounds,
            cfg=cfg,
            start_liquid=cfg.initial_liquid,
            start_vault=cfg.initial_vault,
            global_step_offset=0,
            continuous_mode=False,
            max_curve_points=max_curve_points,
        )
        folds = _run_walk_forward(rounds, cfg, continuous_mode=False)
        phys_gap = compute_archive_physics_and_anomalies(
            rounds, cfg.target_mult, cfg.entry_cold_trigger, continuous=False
        )
        if include_dual_panel:
            dp_gap = _run_dual_panel_matrix(rounds, cfg, continuous_mode=False)

    cont_overall: dict[str, Any] = {}
    cont_curve: list[dict[str, Any]] = []
    cont_solv: list[dict[str, Any]] = []
    cont_folds: list[dict[str, Any]] = []
    phys_cont: dict[str, Any] = {}
    dp_cont: dict[str, Any] = {}

    if run_cont:
        cont_overall, cont_curve, cont_solv, _, _ = simulate_segment(
            rounds=rounds,
            cfg=cfg,
            start_liquid=cfg.initial_liquid,
            start_vault=cfg.initial_vault,
            global_step_offset=0,
            continuous_mode=True,
            max_curve_points=max_curve_points,
        )
        cont_folds = _run_walk_forward(rounds, cfg, continuous_mode=True)
        phys_cont = compute_archive_physics_and_anomalies(
            rounds, cfg.target_mult, cfg.entry_cold_trigger, continuous=True
        )
        if include_dual_panel:
            dp_cont = _run_dual_panel_matrix(rounds, cfg, continuous_mode=True)

    # Keep `overall` populated for backwards-compat even in `--mode continuous`
    if not run_gap and run_cont:
        overall = cont_overall
        curve = cont_curve
        solv_events = cont_solv
        folds = cont_folds
        phys_gap = phys_cont

    enriched_sessions: list[dict[str, Any]] = []
    for s in (sessions or []):
        sid = int(s["session_id"])
        item = dict(s)
        m = sess_metrics.get(sid)
        if m:
            item.update({
                "replayed_rounds": m["replayed_rounds"],
                "start_equity": round(m["start_equity"], 2),
                "end_equity": round(m["end_equity"], 2),
                "session_pnl": round(m["end_equity"] - m["start_equity"], 2),
                "max_drawdown": round(m["max_drawdown"], 2),
                "bets": m["bets"],
                "wins": m["wins"],
                "losses": m["losses"],
                "win_rate": round(m["wins"] / m["bets"], 4) if m["bets"] else 0.0,
                "ceiling_stops": m["ceiling_stops"],
                "discontinued_sequences": m["discontinued_sequences"],
                "vault_rescues": m["vault_rescues"],
            })
        enriched_sessions.append(item)

    policy = {
        "negative_dt_handling": (
            "Raw out-of-order timestamps are counted in pre_audit.negative_dt_in_raw_order, "
            "then stably sorted chronologically by UTC epoch + round_number + line_no "
            "(verified by negative_dt_after_sort == 0)."
        ),
        "duplicate_handling": (
            "Exact payload SHA-256 duplicates removed first; duplicate round_numbers collapsed "
            "keeping real timestamp -> populated total_bets_placed -> latest timestamp -> latest line."
        ),
        "gap_aware_mode": (
            f"Any timestamp jump > {cfg.gap_threshold_seconds:.0f}s marks a runtime break: "
            "cold streaks, active martingale depth, and rescue counters reset cleanly "
            "(logged as discontinued_sequences) so offline downtime never creates fake ceiling stops."
        ),
        "continuous_single_session_mode": (
            "All cleaned rounds are replayed as ONE uninterrupted chronological session with zero "
            "gap resets — stress-testing full strategy capabilities unbiased across the archive."
        ),
        "vault_lock_accounting": (
            "Vault locking applies STRICTLY to TRUE net cycle profit (payout - cycle_spent > 0), "
            "never single-round payout - stake, preserving double-entry equity conservation."
        ),
    }

    seq_wf = _run_sequential_walk_forward(
        rounds,
        cfg,
        continuous_mode=not run_gap,
        warmup_frac=warmup_frac,
    )
    if include_production_replay and raw_cfg is not None:
        prod_rep = run_production_replay(
            rounds,
            raw_cfg,
            continuous_mode=not run_gap,
        )

    return A4BacktestResult(
        config=cfg.to_dict(),
        mode_requested=mode,
        execution_mode="DRY_RUN_VIRTUAL",
        git_commit_sha=_resolve_git_commit_sha(),
        pre_audit=pre_audit,
        runtime_continuity=continuity or {},
        physics_gap_aware=phys_gap,
        physics_continuous=phys_cont,
        overall=overall,
        continuous_overall=cont_overall,
        folds=folds,
        continuous_folds=cont_folds,
        sequential_walk_forward=seq_wf,
        production_replay=prod_rep,
        sessions=enriched_sessions,
        time_gaps=time_gaps or [],
        gap_events=gap_events,
        equity_curve=curve,
        continuous_equity_curve=cont_curve,
        solvency_events=solv_events,
        continuous_solvency_events=cont_solv,
        dual_panel_gap_aware=dp_gap,
        dual_panel_continuous=dp_cont,
        time_break_policy=policy,
    )


# =============================================================================
# Brand Assets & SVG Charts
# =============================================================================
def _resolve_brand_assets(assets_dir: Path) -> dict[str, str]:
    badge_uri = ""
    bg_uri = ""

    def _to_uri(p: Path) -> str:
        mime, _ = mimetypes.guess_type(str(p))
        return f"data:{mime or 'image/png'};base64,{base64.b64encode(p.read_bytes()).decode('ascii')}"

    img_exts = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif"}
    search_dirs = [assets_dir]
    for fallback_dir in (
        HERE / "public" / "assets" / "images",
        HERE / "src" / "assets" / "images",
        HERE / "dist" / "assets" / "images",
    ):
        if fallback_dir not in search_dirs:
            search_dirs.append(fallback_dir)
    for d in search_dirs:
        if not d.is_dir():
            continue
        files = sorted(
            [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in img_exts],
            key=lambda p: p.name.lower(),
        )
        for p in files:
            low = p.stem.lower()
            if not badge_uri and any(k in low for k in ("badge", "logo", "emblem", "crest", "icon", "cockpit")):
                badge_uri = _to_uri(p)
            elif not bg_uri and any(k in low for k in ("bg", "background", "banner", "hero", "wallpaper")):
                bg_uri = _to_uri(p)
        if badge_uri and bg_uri:
            break
    if not badge_uri:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            '<polygon points="32,4 58,18 58,46 32,60 6,46 6,18" fill="#0f172a" stroke="#38bdf8" stroke-width="3"/>'
            '<path d="M20 38 L32 18 L44 38 L32 33 Z" fill="#38bdf8"/>'
            '<circle cx="32" cy="43" r="3" fill="#f8fafc"/></svg>'
        )
        badge_uri = "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")
    if not bg_uri:
        svg_bg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 220">'
            '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
            '<stop offset="0%" stop-color="#070f20"/><stop offset="100%" stop-color="#102544"/>'
            '</linearGradient></defs><rect width="1200" height="220" fill="url(#g)"/>'
            '<circle cx="1040" cy="110" r="160" fill="none" stroke="#38bdf8" stroke-opacity="0.16"/></svg>'
        )
        bg_uri = "data:image/svg+xml;base64," + base64.b64encode(svg_bg.encode("utf-8")).decode("ascii")
    return {"badge_uri": badge_uri, "bg_uri": bg_uri}


def build_svg_equity_chart(
    curve: list[dict[str, Any]],
    title: str = "Strategy A4 Equity (Total vs. Liquid)",
    width: int = 900,
    height: int = 290,
) -> str:
    if not curve:
        return "<svg width='900' height='90'><text x='20' y='50' fill='#94a3b8'>No equity curve points</text></svg>"

    max_pts = 400
    if len(curve) <= max_pts:
        sampled = list(enumerate(curve))
    else:
        step = max(1, len(curve) // max_pts)
        kept = set(range(0, len(curve), step)) | {0, len(curve) - 1}
        for i, pt in enumerate(curve):
            if pt.get("gap_break") or pt.get("ceiling_stop"):
                kept.add(i)
        sampled = [(i, curve[i]) for i in sorted(kept)]

    totals = [p["total"] for _, p in sampled]
    liquids = [p["liquid"] for _, p in sampled]
    min_y = min(totals + liquids)
    max_y = max(totals + liquids)
    span_y = (max_y - min_y) if max_y > min_y else 1.0

    pad_l, pad_r, pad_t, pad_b = 72, 22, 30, 38
    plot_w = max(10, width - pad_l - pad_r)
    plot_h = max(10, height - pad_t - pad_b)
    n_total = max(1, len(curve) - 1)

    def to_xy(raw_idx: int, val: float) -> tuple[float, float]:
        x = pad_l + (raw_idx / n_total) * plot_w
        y = pad_t + plot_h - ((val - min_y) / span_y) * plot_h
        return round(x, 2), round(y, 2)

    total_pts = " ".join(f"{x},{y}" for idx, p in sampled for x, y in [to_xy(idx, p["total"])])
    liquid_pts = " ".join(f"{x},{y}" for idx, p in sampled for x, y in [to_xy(idx, p["liquid"])])

    gap_lines = []
    stop_dots = []
    for idx, p in enumerate(curve):
        x = round(pad_l + (idx / n_total) * plot_w, 2)
        if p.get("gap_break"):
            gap_lines.append(
                f'<line x1="{x}" y1="{pad_t}" x2="{x}" y2="{pad_t + plot_h}" '
                f'stroke="#f43f5e" stroke-width="0.9" stroke-dasharray="3,3" opacity="0.55"/>'
            )
        if p.get("ceiling_stop"):
            _, sy = to_xy(idx, p["total"])
            stop_dots.append(f'<circle cx="{x}" cy="{sy}" r="3.5" fill="#ef4444"/>')

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="100%" style="max-height:{height}px;display:block">'
        f'<rect width="{width}" height="{height}" fill="#0f172a" rx="8"/>'
        f'<text x="{pad_l}" y="19" fill="#e2e8f0" font-size="13" font-family="sans-serif">'
        f'{html.escape(title)} | Min: {min_y:,.2f} | Max: {max_y:,.2f}</text>'
        f'<line x1="{pad_l}" y1="{pad_t}" x2="{pad_l}" y2="{pad_t + plot_h}" stroke="#475569" stroke-width="1"/>'
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{pad_l + plot_w}" y2="{pad_t + plot_h}" stroke="#475569" stroke-width="1"/>'
        f'{"".join(gap_lines)}'
        f'<polyline fill="none" stroke="#38bdf8" stroke-width="2" points="{total_pts}"/>'
        f'<polyline fill="none" stroke="#f59e0b" stroke-width="1.5" stroke-dasharray="4,3" points="{liquid_pts}"/>'
        f'{"".join(stop_dots)}'
        f'<text x="{pad_l}" y="{height - 12}" fill="#94a3b8" font-size="11" font-family="sans-serif">'
        f'Solid Blue: Total Equity | Dashed Amber: Liquid | Rose Lines: Gaps ({len(gap_lines)}) | Red Dots: Ceiling Stops ({len(stop_dots)})</text>'
        f"</svg>"
    )


# =============================================================================
# Report Writers (JSON + Markdown + Branded HTML)
# =============================================================================
def _md_summary_row(label: str, s: dict[str, Any]) -> str:
    if not s:
        return ""
    return (
        f"| {label} | {s['start_total']:,.2f} | {s['final_total']:,.2f} ({s['final_liquid']:,.2f} / {s['final_vault']:,.2f}) "
        f"| {s['net_pnl']:+,.2f} | {s['roi_pct']:+.2f}% | {s['max_total_drawdown']:,.2f} ({s['max_total_drawdown_pct']:.2f}%) "
        f"| {s['bets']} ({s['win_rate']:.2%}) | {s['ceiling_stops']} | {s['max_cold_streak_observed']} / {s['configured_total_survival_T_plus_M']} "
        f"| `{s['double_entry_conserved']}` |"
    )


def _md_dp_table(title: str, dp: dict[str, Any]) -> list[str]:
    if not dp or not dp.get("available") or not dp.get("arms"):
        return []
    lines = [
        "",
        f"### {title}",
        "| Arm | Net PnL (KES) | ROC % | Margin % | Max DD % | P1 W/S | P2 W/S | P2 Shadow | Conserved |",
        "|---|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for arm_id, s in dp["arms"].items():
        lines.append(
            f"| `{arm_id}` | {s['net_profit']:+,.2f} | {s['roi_pct']:+.2f}% | "
            f"{s['profitability_margin_pct']:+.4f}% | {s['max_dd_pct']:.2f}% | "
            f"{s['p1_cycles_won']}/{s['p1_ceiling_stops']} | {s['p2_shots_won']}/{s['p2_shots_stopped']} | "
            f"`{s['p2_shadow_mode']}` | `{s['double_entry_conserved']}` |"
        )
    return lines


def write_outputs(result: A4BacktestResult, out_dir: Path, assets_dir: Path | None = None) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "backtest_a4_report.json"
    md_path = out_dir / "backtest_a4_report.md"
    html_path = out_dir / "backtest_a4_report.html"

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "execution_mode": result.execution_mode,
        "git_commit_sha": result.git_commit_sha,
        "dataset_sha256": result.pre_audit.get("dataset_sha256", ""),
        "mode_requested": result.mode_requested,
        "config": result.config,
        "time_break_policy": result.time_break_policy,
        "pre_audit": result.pre_audit,
        "data_quality_report": result.pre_audit.get("data_quality_report", {}),
        "runtime_continuity": result.runtime_continuity,
        "physics_gap_aware": result.physics_gap_aware,
        "physics_continuous": result.physics_continuous,
        "overall": result.overall,
        "continuous_overall": result.continuous_overall,
        "folds": result.folds,
        "continuous_folds": result.continuous_folds,
        "segment_stress_folds": result.folds,
        "sequential_walk_forward": result.sequential_walk_forward,
        "production_replay": result.production_replay,
        "sessions": result.sessions,
        "time_gaps": result.time_gaps,
        "gap_events": result.gap_events,
        "solvency_events": result.solvency_events,
        "continuous_solvency_events": result.continuous_solvency_events,
        "dual_panel_gap_aware": result.dual_panel_gap_aware,
        "dual_panel_continuous": result.dual_panel_continuous,
        "equity_curve": result.equity_curve,
        "continuous_equity_curve": result.continuous_equity_curve,
    }
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    o = result.overall
    co = result.continuous_overall
    pa = result.pre_audit
    rc = result.runtime_continuity
    cfg = result.config
    phys = result.physics_continuous or result.physics_gap_aware

    md_lines = [
        "# THE COCKPIT — Strategy A4 Backtest, Continuous Stress & Continuity Report",
        "",
        f"- **Config source:** `{cfg.get('config_source')}` (hash: `{cfg.get('config_hash')}`)",
        f"- **Execution Mode:** `{result.execution_mode}` | **Dataset SHA-256:** `{pa.get('dataset_sha256') or 'N/A'}` | **Git Commit:** `{result.git_commit_sha}`",
        f"- **Mode:** `{result.mode_requested}` | **Target:** `{cfg.get('target_mult')}` | **Entry Trigger T:** `{cfg.get('entry_cold_trigger')}` | **Max Depth M:** `{cfg.get('max_depth')}` | **Survival T+M:** `{cfg.get('total_cold_rounds_survived')}` rounds",
        f"- **Base Unit:** `{cfg.get('base_unit')}` | **Vault Lock (Net Cycle Profit):** `{cfg.get('vault_lock_ratio')}` | **Abort Active on DD:** `{cfg.get('abort_active_on_high')}` | **Gap Threshold:** `{rc.get('gap_threshold_seconds', 180.0)}s`",
        "",
        "## 1. Side-by-Side Comparison: Gap-Aware vs Continuous Single-Session",
        "",
        "| Mode | Start | Final (Liquid / Vault) | Net PnL | ROC % | Max DD | Bets (WR) | Stops | Max Streak / T+M | Conserved |",
        "|---|---:|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    if result.mode_requested in ("both", "gap-aware") and o:
        md_lines.append(_md_summary_row("Gap-Aware Sessions", o))
    if result.mode_requested in ("both", "continuous") and co:
        md_lines.append(_md_summary_row("Continuous Single-Session", co))
    md_lines.append("")
    if o:
        md_lines.append(f"- **Primary Verdict:** `{o.get('verdict')}`")
    if co and result.mode_requested == "both":
        md_lines.append(f"- **Continuous Single-Session Verdict:** `{co.get('verdict')}`")

    md_lines += [
        "",
        "## 2. Time-Break & Integrity Policy",
        f"- **Negative dt:** {result.time_break_policy.get('negative_dt_handling', '')}",
        f"- **Duplicates:** {result.time_break_policy.get('duplicate_handling', '')}",
        f"- **Gap-Aware:** {result.time_break_policy.get('gap_aware_mode', '')}",
        f"- **Continuous Single-Session:** {result.time_break_policy.get('continuous_single_session_mode', '')}",
        f"- **Vault Lock Accounting:** {result.time_break_policy.get('vault_lock_accounting', '')}",
        "",
        "## 3. Pre-Audit Data Quality",
        f"- Source format: `{pa.get('source_format')}` | Raw rows: `{pa.get('raw_rows')}` | Replayed rounds: `{pa.get('replayed_rounds')}`",
        f"- Malformed JSONL skipped: `{pa.get('malformed_json_lines', 0)}` | Exact dups removed: `{pa.get('exact_duplicates_removed', 0)}` | Round-number dups collapsed: `{pa.get('round_number_duplicates_collapsed', 0)}`",
        f"- Missing / invalid multipliers skipped: `{pa.get('missing_multiplier_skipped', 0)}` / `{pa.get('invalid_multiplier_skipped', 0)}`",
        f"- Missing / outlier timestamps: `{pa.get('missing_timestamp_count', 0)}` / `{pa.get('timestamp_outliers_flagged', 0)}`",
        f"- Negative dt raw -> after sort: `{pa.get('negative_dt_in_raw_order', 0)}` -> **`{pa.get('negative_dt_after_sort', 0)}`** | Zero dt raw: `{pa.get('zero_dt_in_raw_order', 0)}`",
        "",
        "## 4. Runtime Continuity & Discontinuations",
        f"- Data span (UTC): `{rc.get('data_start_utc') or 'N/A'}` → `{rc.get('data_end_utc') or 'N/A'}`",
        f"- Contiguous sessions: `{rc.get('session_count', 0)}` ({rc.get('time_gap_count', 0)} runtime breaks)",
        f"- Active runtime / Downtime / Wall-clock: `{rc.get('active_runtime_human', '0s')}` / `{rc.get('total_downtime_human', '0s')}` / `{rc.get('total_wall_clock_human', '0s')}` (Uptime: `{rc.get('uptime_pct', 0.0):.2f}%`)",
        f"- Longest outage: `{rc.get('longest_gap_human', '0s')}` | Median active round interval: `{rc.get('median_round_interval_sec', 0.0):.2f}s`",
        f"- Forward round-number skips: `{rc.get('forward_round_number_gaps', 0)}` (`{rc.get('total_missing_round_numbers', 0)}` missing round numbers)",
    ]

    if phys:
        an = phys.get("anomalies", {})
        md_lines += [
            "",
            f"## 5. Archive Physics & Anomaly Audit ({phys.get('mode')})",
            f"- Max `< 2.00x` cold streak: `{phys.get('max_cold_streak_lt_2x', 0)}` (`{phys.get('max_cold_streak_lt_2x_detail', {})}`)",
            f"- Max `< {cfg.get('target_mult')}x` cold streak: `{phys.get('max_cold_streak_lt_target', 0)}` (`{phys.get('max_cold_streak_lt_target_detail', {})}`)",
            f"- Baseline `P(>={cfg.get('target_mult')}x)`: `{phys.get('baseline_win_rate_pct', 0):.3f}%` | Conditional `P(>={cfg.get('target_mult')}x | cold>={cfg.get('entry_cold_trigger')})`: `{phys.get('conditional_win_rate_pct', 0):.3f}%` (`{phys.get('conditional_trigger_wins', 0)}/{phys.get('conditional_trigger_bets', 0)}`, z=`{phys.get('conditional_vs_baseline_z', 0):+.2f}`)",
            f"- Max identical consecutive multiplier run: `{an.get('max_identical_multiplier_run', 0)}x` (`{an.get('max_identical_multiplier_value', 0)}x` at round `{an.get('max_identical_multiplier_end_round')}`) | Fast dt<3s: `{an.get('fast_dt_under_3s_count', 0)}`",
        ]
        for fl in an.get("flags", []):
            md_lines.append(f"- **WARNING:** {fl}")
        if phys.get("target_physics"):
            md_lines += [
                "",
                "| Target | Hits | Hit Rate % | Fair % | Flat EV % | Implied House Edge % |",
                "|---:|---:|---:|---:|---:|---:|",
            ]
            for tp in phys["target_physics"]:
                md_lines.append(
                    f"| {tp['target_mult']:.2f}x | {tp['hits']:,} | {tp['hit_rate_pct']:.3f}% | "
                    f"{tp['theoretical_fair_pct']:.3f}% | {tp['ev_per_unit_pct']:+.3f}% | {tp['implied_house_edge_pct']:.3f}% |"
                )

    if result.dual_panel_gap_aware or result.dual_panel_continuous:
        md_lines += ["", "## 6. Live Dual-Panel Architecture Comparison"]
        md_lines += _md_dp_table("Gap-Aware Mode", result.dual_panel_gap_aware)
        md_lines += _md_dp_table("Continuous Single-Session Mode", result.dual_panel_continuous)

    if result.sequential_walk_forward and result.sequential_walk_forward.get("folds"):
        swf = result.sequential_walk_forward
        md_lines += [
            "",
            f"## 7. Sequential Stateful Walk-Forward OOS ({swf.get('mode')}, warmup={swf.get('warmup_rounds')} rounds)",
            f"- Start Total: `{swf.get('start_total', 0):,.2f}` | End Total: `{swf.get('end_total', 0):,.2f}` | OOS Net PnL: `{swf.get('total_oos_pnl', 0):+,.2f}` | Aborted: `{swf.get('aborted', False)}`",
            "| Fold | Rounds | Carried Cold/Depth | Start Equity | End Equity | Fold PnL | Max DD | Bets (WR) | Stops | Conserved |",
            "|---:|---|---|---:|---:|---:|---:|---:|---:|---|",
        ]
        for f in swf["folds"]:
            md_lines.append(
                f"| {f['fold']} | {f['rounds_range']} | {f['carried_cold_streak_in']}/{f['carried_depth_in']} "
                f"| {f['start_total']:,.2f} | {f['end_total']:,.2f} | {f['net_pnl']:+,.2f} "
                f"| {f['max_total_drawdown']:,.2f} | {f['bets']} ({f['win_rate']:.2%}) | {f['ceiling_stops']} "
                f"| `{f.get('double_entry_conserved', True)}` |"
            )

    if result.production_replay and result.production_replay.get("available"):
        pr = result.production_replay
        p1, p2, sh = pr["panel_1"], pr["panel_2"], pr["shadow_recommendations"]
        md_lines += [
            "",
            "## 7b. Production-Engine Faithful Replay (DRY_RUN_VIRTUAL)",
            f"- Reused engines: `{', '.join(pr.get('engines_reused', []))}`",
            f"- Effective T/M: `{pr.get('effective_tm', {})}` | Virtual Capital Conserved: `{pr.get('virtual_capital_conserved')}` (delta=`{pr.get('conservation_delta')}`)",
            f"- Combined Net PnL: `{pr.get('net_pnl', 0):+,.2f}` ({pr.get('roi_pct', 0):+.2f}%) | Max DD: `{pr.get('max_drawdown_kes', 0):,.2f}` (`{pr.get('max_drawdown_pct', 0):.2f}%`) | Peak Utilization: `{pr.get('peak_capital_utilization_pct', 0):.2f}%`",
            "",
            "| Bucket | Placed | Rejected | Blocked | Wins/Losses | WR | Turnover | Net PnL | ROI/Turnover % | Max Lose Run |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            f"| Panel 1 (Executed) | {p1['bets_placed']} | {p1['bets_rejected']} | {p1['capital_blocked']} | {p1['wins']}/{p1['losses']} | {p1['win_rate']:.2%} | {p1['turnover']:,.2f} | {p1['net_pnl']:+,.2f} | {p1['roi_on_turnover_pct']:+.4f}% | {p1['max_losing_streak']} |",
            f"| Panel 2 (Executed) | {p2['bets_placed']} | {p2['bets_rejected']} | {p2['capital_blocked']} | {p2['wins']}/{p2['losses']} | {p2['win_rate']:.2%} | {p2['turnover']:,.2f} | {p2['net_pnl']:+,.2f} | {p2['roi_on_turnover_pct']:+.4f}% | {p2['max_losing_streak']} |",
            f"| Shadow P2 (Isolated) | {sh['p2_shadow_signals']} | 0 | 0 | {sh['p2_shadow_would_win']}/{sh['p2_shadow_would_lose']} | {sh['p2_shadow_win_rate']:.2%} | N/A | {sh['p2_shadow_flat_pnl_kes']:+,.2f} (hypo) | N/A | N/A |",
        ]

    if result.folds:
        md_lines += [
            "",
            "## 7c. Independent Segment Stress Tests (Reset-Per-Segment, Gap-Aware)",
            "| Fold | Rounds | Sessions | Breaks | Resets | Net PnL | Max DD | Stops | Max Streak | Conserved |",
            "|---:|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for f in result.folds:
            md_lines.append(
                f"| {f['fold']} | {f['rounds_range']} | {f.get('session_count', 1)} | {f.get('gap_breaks', 0)} "
                f"| {f.get('discontinued_sequences', 0)} | {f['net_pnl']:+,.2f} | {f['max_total_drawdown']:,.2f} "
                f"| {f['ceiling_stops']} | {f.get('max_cold_streak_observed', 0)} | `{f.get('double_entry_conserved', True)}` |"
            )

    if result.continuous_folds:
        md_lines += [
            "",
            "## 8. Walk-Forward Folds (Continuous Single-Session)",
            "| Fold | Rounds | Net PnL | Max DD | Bets (WR) | Stops | Max Streak | Conserved |",
            "|---:|---|---:|---:|---:|---:|---:|---|",
        ]
        for f in result.continuous_folds:
            md_lines.append(
                f"| {f['fold']} | {f['rounds_range']} | {f['net_pnl']:+,.2f} | {f['max_total_drawdown']:,.2f} "
                f"| {f['bets']} ({f['win_rate']:.2%}) | {f['ceiling_stops']} | {f.get('max_cold_streak_observed', 0)} | `{f.get('double_entry_conserved', True)}` |"
            )

    if result.sessions:
        md_lines += [
            "",
            "## 9. Session Breakdown (First 60 Continuous Windows)",
            "| Session | Start (UTC) | End (UTC) | Rounds | Active | Gap Before | Session PnL | Stops | Resets |",
            "|---:|---|---|---:|---|---|---:|---:|---:|",
        ]
        for sess in result.sessions[:60]:
            md_lines.append(
                f"| {sess['session_id']} | {sess.get('start_utc') or 'N/A'} | {sess.get('end_utc') or 'N/A'} "
                f"| {sess.get('replayed_rounds', sess['rounds_count'])} | {sess.get('duration_human', '0s')} "
                f"| {sess.get('gap_before_human', '0s')} | {sess.get('session_pnl', 0.0):+,.2f} "
                f"| {sess.get('ceiling_stops', 0)} | {sess.get('discontinued_sequences', 0)} |"
            )

    md_lines += ["", "---", "**THE COCKPIT** | Email: `thecockpitf35@gmail.com` | WhatsApp: `@LINTY90`", ""]
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    # Branded HTML
    assets = _resolve_brand_assets(assets_dir or (HERE / "assets"))
    svg_gap = build_svg_equity_chart(result.equity_curve, title="Strategy A4 — Gap-Aware Session Mode")
    svg_cont = (
        build_svg_equity_chart(result.continuous_equity_curve, title="Strategy A4 — Continuous Single-Session Mode")
        if result.continuous_equity_curve
        else ""
    )

    def _html_dp(dp: dict[str, Any], label: str) -> str:
        if not dp or not dp.get("available") or not dp.get("arms"):
            return ""
        rows = "".join(
            f"<tr><td><code>{html.escape(aid)}</code></td>"
            f"<td class='num' style='color:{'#10b981' if s['net_profit'] >= 0 else '#ef4444'};font-weight:700'>{s['net_profit']:+,.2f}</td>"
            f"<td class='num'>{s['roi_pct']:+.2f}%</td>"
            f"<td class='num'>{s['profitability_margin_pct']:+.4f}%</td>"
            f"<td class='num'>{s['max_dd_pct']:.2f}%</td>"
            f"<td class='num'>{s['p1_cycles_won']}/{s['p1_ceiling_stops']}</td>"
            f"<td class='num'>{s['p2_shots_won']}/{s['p2_shots_stopped']}</td>"
            f"<td class='num'>{'PASS' if s['double_entry_conserved'] else 'FAIL'}</td></tr>"
            for aid, s in dp["arms"].items()
        )
        return (
            f"<h3>{html.escape(label)}</h3><table><thead><tr>"
            f"<th>Arm</th><th class='num'>Net PnL</th><th class='num'>ROC %</th><th class='num'>Margin %</th>"
            f"<th class='num'>Max DD %</th><th class='num'>P1 W/S</th><th class='num'>P2 W/S</th><th class='num'>Ledger</th>"
            f"</tr></thead><tbody>{rows}</tbody></table>"
        )

    fold_rows_html = "".join(
        f"<tr><td>{f['fold']}</td><td>{html.escape(f['rounds_range'])}</td><td>{f.get('session_count', 1)}</td>"
        f"<td class='num'>{f.get('gap_breaks', 0)}</td><td class='num'>{f['net_pnl']:+,.2f}</td>"
        f"<td class='num'>{f['max_total_drawdown']:,.2f}</td><td class='num'>{f['ceiling_stops']}</td>"
        f"<td class='num'>{f.get('max_cold_streak_observed', 0)}</td>"
        f"<td class='num'>{'PASS' if f.get('double_entry_conserved', True) else 'FAIL'}</td></tr>"
        for f in result.folds
    )

    anom_flags_html = ""
    if phys and phys.get("anomalies", {}).get("flags"):
        anom_flags_html = "<div class='warn-box'>" + "<br/>".join(
            html.escape(fl) for fl in phys["anomalies"]["flags"]
        ) + "</div>"

    primary_pnl = o.get("net_pnl", 0.0) if o else 0.0
    cont_pnl = co.get("net_pnl", 0.0) if co else 0.0
    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>THE COCKPIT — Strategy A4 Backtest &amp; Continuity Report</title>
<style>
  :root {{ --bg:#070d1a; --card:#0f172a; --border:#1e293b; --text:#e5e7eb; --muted:#94a3b8; --accent:#38bdf8; }}
  * {{ box-sizing:border-box; }}
  body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); margin:0; padding:24px; }}
  .wrap {{ max-width:1280px; margin:0 auto; }}
  .hero {{ border-radius:14px; border:1px solid #1e3a5f; padding:24px 28px; margin-bottom:20px; background-image:linear-gradient(125deg,rgba(7,13,26,0.92) 15%,rgba(15,23,42,0.82) 60%,rgba(7,13,26,0.94) 100%),url('{assets["bg_uri"]}'); background-size:cover; background-position:center; }}
  .brand-row {{ display:flex; align-items:center; gap:14px; margin-bottom:8px; }}
  .badge {{ width:50px; height:50px; border-radius:10px; background:rgba(15,23,42,0.85); border:1px solid rgba(56,189,248,0.45); padding:4px; object-fit:contain; }}
  .brand-name {{ font-size:24px; font-weight:900; letter-spacing:0.14em; color:#f8fafc; }}
  .brand-tag {{ font-size:11px; letter-spacing:0.08em; color:var(--accent); text-transform:uppercase; font-weight:600; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(195px,1fr)); gap:12px; margin:16px 0 20px; }}
  .card {{ background:var(--card); padding:14px; border-radius:10px; border:1px solid var(--border); }}
  .label {{ font-size:11px; color:var(--muted); text-transform:uppercase; }}
  .val {{ font-size:20px; font-weight:800; margin-top:4px; }}
  .sub {{ font-size:11px; color:var(--muted); margin-top:3px; }}
  .chart {{ margin:18px 0; background:var(--card); padding:12px; border-radius:10px; border:1px solid var(--border); }}
  .warn-box {{ margin:14px 0; padding:12px 16px; border-radius:8px; background:rgba(245,158,11,0.12); border:1px solid #f59e0b; color:#fde68a; font-size:13px; }}
  table {{ width:100%; border-collapse:collapse; margin:12px 0 22px; font-size:13px; background:var(--card); border:1px solid var(--border); }}
  th, td {{ border-bottom:1px solid var(--border); padding:8px 10px; text-align:left; }}
  th {{ background:#0b1324; color:var(--muted); font-size:11px; text-transform:uppercase; }}
  td.num, th.num {{ text-align:right; font-variant-numeric:tabular-nums; }}
  code {{ background:#0b1324; padding:2px 5px; border-radius:4px; color:#7dd3fc; font-size:12px; }}
  .footer {{ margin-top:24px; padding:14px 18px; border-radius:10px; background:var(--card); border:1px solid var(--border); display:flex; justify-content:space-between; flex-wrap:wrap; font-size:12.5px; color:var(--muted); }}
</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <div class="brand-row">
      <img class="badge" src="{assets['badge_uri']}" alt="THE COCKPIT"/>
      <div>
        <div class="brand-name">THE COCKPIT</div>
        <div class="brand-tag">Strategy A4 Walk-Forward, Continuous Stress &amp; Continuity Report</div>
      </div>
    </div>
    <div class="sub" style="color:#cbd5e1">
      Config: <code>{html.escape(str(cfg.get('config_source')))}</code> ({html.escape(str(cfg.get('config_hash')))}) |
      Rounds: <strong>{pa.get('replayed_rounds', 0):,}</strong> |
      T={cfg.get('entry_cold_trigger')} M={cfg.get('max_depth')} (Survival={cfg.get('total_cold_rounds_survived')}) |
      Target={cfg.get('target_mult')}x | Unit={cfg.get('base_unit')} |
      Neg-dt Raw-&gt;Sorted: {pa.get('negative_dt_in_raw_order', 0)}-&gt;{pa.get('negative_dt_after_sort', 0)}
    </div>
  </header>

  {anom_flags_html}

  <div class="grid">
    <div class="card"><div class="label">Gap-Aware Net PnL</div><div class="val" style="color:{'#10b981' if primary_pnl >= 0 else '#ef4444'}">{primary_pnl:+,.2f}</div><div class="sub">Final: {o.get('final_total', 0):,.2f} | Stops: {o.get('ceiling_stops', 0)}</div></div>
    <div class="card"><div class="label">Continuous Net PnL</div><div class="val" style="color:{'#10b981' if cont_pnl >= 0 else '#ef4444'}">{cont_pnl:+,.2f}</div><div class="sub">Final: {co.get('final_total', 0):,.2f} | Stops: {co.get('ceiling_stops', 0)}</div></div>
    <div class="card"><div class="label">Max Streak / T+M</div><div class="val">{o.get('max_cold_streak_observed', 0)} / {cfg.get('total_cold_rounds_survived')}</div><div class="sub">Active Uptime: {rc.get('uptime_pct', 0.0):.2f}%</div></div>
    <div class="card"><div class="label">Runtime Sessions</div><div class="val">{rc.get('session_count', 0)}</div><div class="sub">{rc.get('time_gap_count', 0)} gaps &gt; {rc.get('gap_threshold_seconds', 180)}s</div></div>
    <div class="card"><div class="label">Double-Entry Check</div><div class="val" style="color:{'#10b981' if o.get('double_entry_conserved', True) else '#ef4444'}">{'PASS' if o.get('double_entry_conserved', True) else 'FAIL'}</div><div class="sub">Delta: {o.get('conservation_error', 0):.6f}</div></div>
    <div class="card"><div class="label">Cond. Win Rate</div><div class="val">{(phys or {}).get('conditional_win_rate_pct', 0):.2f}%</div><div class="sub">Base: {(phys or {}).get('baseline_win_rate_pct', 0):.2f}% (z={(phys or {}).get('conditional_vs_baseline_z', 0):+.2f})</div></div>
  </div>

  <div class="chart">{svg_gap}</div>
  {f'<div class="chart">{svg_cont}</div>' if svg_cont else ''}

  <h2>Live Dual-Panel Architecture Comparison</h2>
  {_html_dp(result.dual_panel_gap_aware, 'Gap-Aware Mode')}
  {_html_dp(result.dual_panel_continuous, 'Continuous Single-Session Mode')}

  <h2>Walk-Forward Folds (Gap-Aware)</h2>
  <table>
    <thead><tr><th>Fold</th><th>Rounds</th><th>Sessions</th><th class="num">Breaks</th><th class="num">Net PnL</th><th class="num">Max DD</th><th class="num">Stops</th><th class="num">Max Streak</th><th class="num">Ledger</th></tr></thead>
    <tbody>{fold_rows_html}</tbody>
  </table>

  <footer class="footer">
    <div><strong style="color:#f8fafc">THE COCKPIT</strong> &mdash; Quantitative Execution Telemetry</div>
    <div>Email: thecockpitf35@gmail.com | WhatsApp: @LINTY90</div>
  </footer>
</div>
</body>
</html>
"""
    html_path.write_text(html_doc, encoding="utf-8")


# =============================================================================
# CLI Entry Point
# =============================================================================
def _resolve_default(kind: str) -> Path:
    if kind == "rounds":
        return Path(_default_rounds_path()) if _default_rounds_path else Path("round_data/all_rounds.jsonl")
    return Path(_default_config_path()) if _default_config_path else Path("config_enhanced.yaml")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Config-faithful Strategy A4 & Dual-Panel backtester (gap-aware + continuous single-session)."
    )
    parser.add_argument("--rounds", type=Path, default=None, help="Path to rounds JSONL archive, JSON, or SQLite DB")
    parser.add_argument("--config", type=Path, default=None, help="Path to YAML or JSON config file")
    parser.add_argument("--out-dir", default=Path("reports/a4"), type=Path, help="Output directory")
    parser.add_argument("--assets-dir", default=None, type=Path, help="Optional brand assets directory")
    parser.add_argument(
        "--mode",
        choices=("both", "gap-aware", "continuous"),
        default="both",
        help="Run gap-aware sessions, continuous single-session, or both side-by-side (default: both)",
    )
    parser.add_argument("--continuous", action="store_true", help="Shortcut for --mode continuous")
    parser.add_argument("--gap-seconds", type=float, default=None, help="Offline discontinuity threshold in seconds")
    parser.add_argument("--no-dedup-round", action="store_true", help="Disable round_number deduplication")
    parser.add_argument("--entry-t", type=int, default=None, help="Override cold-streak entry trigger T")
    parser.add_argument("--max-depth", type=int, default=None, help="Override max martingale recovery depth M")
    parser.add_argument("--target", type=float, default=None, help="Override cashout multiplier target")
    parser.add_argument("--base-unit", type=float, default=None, help="Override base stake unit")
    parser.add_argument("--initial-balance", type=float, default=None, help="Override initial liquid capital")
    parser.add_argument("--vault-lock", type=float, default=None, help="Override net-profit vault lock ratio [0..1]")
    parser.add_argument("--stop-loss-dd", type=float, default=None, help="Override max total drawdown abort pct (0=off)")
    parser.add_argument("--p2-live", action="store_true", help="Force Panel 2 active in Dual-Panel matrix")
    parser.add_argument("--p2-shadow", action="store_true", help="Force Panel 2 shadowed in Dual-Panel matrix")
    parser.add_argument("--skip-dual-panel", action="store_true", help="Skip Dual-Panel comparison matrix")
    parser.add_argument("--production-replay", action="store_true", help="Run production-engine faithful replay (CRA, CAS, Ledger, TM, stake_policy)")
    parser.add_argument("--warmup-frac", type=float, default=0.20, help="Warm-up fraction for sequential stateful walk-forward OOS")
    parser.add_argument("--max-curve-points", type=int, default=2000, help="Downsampled equity points saved in JSON")
    args = parser.parse_args()

    mode = "continuous" if args.continuous else args.mode
    rounds_file = args.rounds or _resolve_default("rounds")
    cfg_file = args.config or _resolve_default("config")

    raw_cfg = load_config_file(cfg_file)
    cfg = A4Config.from_dict(raw_cfg)
    if args.gap_seconds is not None and args.gap_seconds >= 10.0:
        cfg.gap_threshold_seconds = float(args.gap_seconds)
    if args.no_dedup_round:
        cfg.dedup_by_round = False
    if args.entry_t is not None:
        cfg.entry_cold_trigger = max(0, int(args.entry_t))
    if args.max_depth is not None:
        cfg.max_depth = max(1, int(args.max_depth))
    if args.target is not None:
        cfg.target_mult = max(1.01, float(args.target))
        cfg.step_multiplier = cfg.target_mult / max(0.05, cfg.target_mult - 1.0)
    if args.base_unit is not None:
        cfg.base_unit = max(0.0, float(args.base_unit))
    if args.initial_balance is not None:
        cfg.initial_liquid = max(0.0, float(args.initial_balance))
        cfg.initial_vault = 0.0
    if args.vault_lock is not None:
        cfg.vault_lock_ratio = min(1.0, max(0.0, float(args.vault_lock)))
    if args.stop_loss_dd is not None:
        cfg.max_total_drawdown_pct = min(1.0, max(0.0, float(args.stop_loss_dd)))
    if args.p2_live:
        cfg.p2_shadow_mode = False
    elif args.p2_shadow:
        cfg.p2_shadow_mode = True

    raw_rows, load_stats = load_rounds_with_stats(rounds_file)
    cleaned_rows, pre_audit, sessions, time_gaps, continuity = run_pre_audit(raw_rows, cfg, load_stats=load_stats)
    result = run_backtest_a4(
        cleaned_rows,
        cfg,
        pre_audit,
        sessions=sessions,
        time_gaps=time_gaps,
        continuity=continuity,
        mode=mode,
        include_dual_panel=not args.skip_dual_panel,
        max_curve_points=max(100, int(args.max_curve_points)),
        raw_cfg=raw_cfg,
        include_production_replay=bool(args.production_replay),
        warmup_frac=float(args.warmup_frac),
    )
    write_outputs(result, args.out_dir, assets_dir=args.assets_dir)
    print(json.dumps({
        "execution_mode": result.execution_mode,
        "git_commit_sha": result.git_commit_sha,
        "mode_requested": mode,
        "config_source": cfg.config_source,
        "config_hash": cfg.config_hash,
        "pre_audit": result.pre_audit,
        "runtime_continuity": result.runtime_continuity,
        "overall": result.overall,
        "continuous_overall": result.continuous_overall,
        "sequential_walk_forward_summary": {
            "warmup_rounds": result.sequential_walk_forward.get("warmup_rounds", 0),
            "total_oos_pnl": result.sequential_walk_forward.get("total_oos_pnl", 0.0),
            "aborted": result.sequential_walk_forward.get("aborted", False),
        },
        "production_replay_summary": (
            {
                "net_pnl": result.production_replay.get("net_pnl"),
                "virtual_capital_conserved": result.production_replay.get("virtual_capital_conserved"),
                "panel_1": result.production_replay.get("panel_1"),
                "panel_2": result.production_replay.get("panel_2"),
                "shadow_recommendations": result.production_replay.get("shadow_recommendations"),
            }
            if result.production_replay
            else None
        ),
        "anomalies": (result.physics_continuous or result.physics_gap_aware).get("anomalies", {}),
    }, indent=2))


if __name__ == "__main__":
    main()