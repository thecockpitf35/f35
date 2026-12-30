#!/usr/bin/env python3
"""
analyze_system3.py
------------------
Config-faithful System 3 & Live Dual-Panel architecture analyzer, dual-mode
(Gap-Aware + Continuous Single-Session) replay engine, archive anomaly
forensics suite, and THE COCKPIT branded executive report generator.

Upgrades over legacy analyze_system3.py:
  1. Separates THREE explicit views so flat-bet diagnostics are NEVER confused
     with the live strategy engine:
       (a) System 3 Live P1 Ladder + Net-Profit Vault Replay (exact T+M,
           loss-free non-2.0x unit schedule, vault lock strictly on NET cycle
           profit `payout - cycle_spent > 0`, idle-gated drawdown abort).
       (b) Live Dual-Panel Architecture Matrix (`dual_panel_sniper.py`):
           P1_LIVE_CONFIG_T_M, P1_LEGACY_T5_M10_2X,
           P1_PROMOTED_T6M9C5_EQ75_195X_CD10, DUAL_FIXED2X_80_20,
           DUAL_LIVE_80_20, and P2_SNIPER_ONLY_DYN_D5 with 24h window ledger,
           5-fold walk-forward, and O(n) Moving Block Bootstrap Monte Carlo.
       (c) Legacy Flat-Bet Cold-Trigger Diagnostic (strictly diagnostic to
           audit conditional win-rate physics per session — NOT live betting).
  2. Dual-Mode Replay (`--mode both|gap-aware|continuous`, default `both`, plus
     `--continuous` shortcut) comparing gap-reset sessions against one
     uninterrupted ~210k-round random stream side-by-side.
  3. Full Time-Break Policy & Archive Anomaly Forensics: UTC sort eliminating
     negative `dt`, SHA-256 + round_number deduplication, target physics
     (1.50x..3.00x), conditional `P(win | cold >= T)` vs baseline z-score,
     identical consecutive multiplier bursts, fast-interval (<3s) bursts,
     top-5 worst cold-streak segments, and per-session anomaly flagging.
  4. Double-entry accounting conservation verification (`delta <= 1e-4`) across
     every engine arm and walk-forward fold, bounded memory equity curves
     (`--max-curve-points`), and inline SVG THE COCKPIT HTML/MD/JSON reports.
  5. Preserves backwards-compatible `System2Config`, `replay_system2`, and
     CLI flags (`--rounds`, `--config`, `--out-dir`, `--gap-seconds`,
     `--no-dedup-round`).
"""

from __future__ import annotations

import argparse
import base64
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

HERE = Path(__file__).resolve().parent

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
                str(k): (
                    "<redacted>"
                    if any(w in str(k).lower() for w in ("token", "password", "secret", "api_key", "cookie")) and v
                    else _scrub(v)
                )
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
    """Indentation-aware YAML subset parser used only if PyYAML is unavailable."""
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
# Record Parsing, Sanitization & Loader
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


def generate_synthetic_rounds(count: int = 5000, seed: int = 20261222) -> list[dict[str, Any]]:
    """Generates a deterministic synthetic crash stream ONLY when --synthetic is explicitly requested."""
    rng = random.Random(seed)
    base_ts = 1_760_000_000.0
    cur_ts = base_ts
    rows: list[dict[str, Any]] = []
    for i in range(1, max(10, count) + 1):
        # Simulate two short offline outages to exercise continuity segmentation
        if i in (count // 3, (2 * count) // 3):
            cur_ts += 600.0
        else:
            cur_ts += rng.uniform(12.0, 22.0)
        u = rng.random()
        mult = 1.00 if u < 0.03 else min(500.0, max(1.00, round(0.97 / max(1e-9, 1.0 - u), 2)))
        rows.append({
            "round_number": i,
            "crash_multiplier": mult,
            "round_end_time": cur_ts,
            "total_bets_placed": rng.randint(1800, 4200),
            "player_count_peak": rng.randint(900, 2200),
            "_line_no": i,
        })
    return rows


def load_rounds_with_stats(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"Rounds archive not found: {path}")

    suffix = path.suffix.lower()
    rows: list[dict[str, Any]] = []
    malformed_lines = 0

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
        return rows, {"source_format": "sqlite", "malformed_json_lines": 0}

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
        return rows, {"source_format": "json", "malformed_json_lines": malformed_lines}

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
    return rows, {"source_format": "jsonl", "malformed_json_lines": malformed_lines}


def load_rounds(path: Path) -> list[dict[str, Any]]:
    rows, _ = load_rounds_with_stats(path)
    return rows


# =============================================================================
# Configuration Model (Config-Faithful Live Mapping)
# =============================================================================
@dataclass
class System3Config:
    initial_liquid: float = 20100.0
    initial_vault: float = 0.0
    base_stake: float = 11.0
    entry_cold_trigger: int = 5
    max_depth: int = 10
    target_mult: float = 2.0
    cold_streak_trigger: int = 5  # kept for backwards compatibility (mirrors entry_cold_trigger)
    cold_mult_ceiling: float = 2.0
    hist_max_cold: int = 15
    post_stop_cooldown: int = 0
    integer_stakes: bool = False
    walk_forward_folds: int = 5
    max_stake_fraction: float = 0.25  # used only in legacy flat-bet diagnostic
    vault_sweep_profit_pct: float = 0.50
    vault_equity_weight: float = 0.0
    vault_rescue_threshold: float = 100.0
    vault_reserve_floor: float = 0.0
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
    def from_dict(cls, cfg: dict[str, Any]) -> "System3Config":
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

        if isinstance(cfg.get("system3"), dict):
            s = cfg["system3"]
            source = "system3"
            applied = sorted(s.keys())
        elif isinstance(cfg.get("system2"), dict):
            s = cfg["system2"]
            source = "system2"
            applied = sorted(s.keys())
        elif dps or any(isinstance(cfg.get(k), dict) for k in ("bot", "strategy", "control", "governor")):
            eff_target = max(
                1.01,
                float(dps.get("p1_target_mult", strat.get("min_multiplier_target", 2.0))),
            )
            eff_t = int(dps.get("p1_base_t", strat.get("T", strat.get("base_T", 5))))
            eff_m = int(dps.get("m_base", strat.get("M", strat.get("base_M", 10))))
            eff_cap = int(dps["p1_t_cap"]) if dps.get("p1_t_cap") is not None else eff_m
            eff_vault_pct = float(
                dps.get(
                    "p1_vault_share",
                    ctrl.get("p1_to_vault_fraction", ctrl.get("profit_retain_fraction", 0.50)),
                )
            )
            s = {
                "initial_liquid": float(dps.get("initial_bankroll", bot.get("dry_run_balance", 20100.0))),
                "initial_vault": float(ctrl.get("initial_reserved_profit", 0.0)),
                "base_stake": float(strat.get("base_stake", bot.get("start_bet_amount", 11.0))),
                "entry_cold_trigger": max(0, eff_t),
                "cold_streak_trigger": max(0, eff_t),
                "max_depth": max(1, eff_cap),
                "target_mult": eff_target,
                "cold_mult_ceiling": eff_target,
                "hist_max_cold": int(strat.get("hist_max_cold", 15)),
                "post_stop_cooldown": max(0, int(dps.get("p1_post_stop_cooldown", 0))),
                "integer_stakes": bool(bot.get("integer_stakes_only", False)),
                "max_stake_fraction": 0.25,
                "vault_sweep_profit_pct": eff_vault_pct,
                "vault_equity_weight": float(dps.get("p1_vault_equity_weight", 0.0)),
                "vault_rescue_threshold": float(bot.get("bare_min_balance", 100.0)),
                "vault_reserve_floor": 0.0,
                "max_total_drawdown_pct": default_dd_pct,
                "abort_active_on_high": default_abort_active,
                "solvency_min_liquid": float(bot.get("min_stake", 1.0)),
                "gap_threshold_seconds": float(dps.get("gap_censor_sec", default_gap)),
                "p2_shadow_mode": bool(dps.get("p2_shadow_mode", p2h.get("shadow_mode", True))),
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
            s = cfg
            source = "root"
            applied = sorted(cfg.keys())

        def req_float(key: str, default: float) -> float:
            val = s.get(key, default)
            fval = float(val)
            if not math.isfinite(fval):
                raise ValueError(f"Non-finite float for {source}.{key}: {val}")
            return fval

        def req_int(key: str, default: int) -> int:
            return int(s.get(key, default))

        eff_entry_t = max(0, req_int("entry_cold_trigger", req_int("cold_streak_trigger", 5)))
        return cls(
            initial_liquid=max(0.0, req_float("initial_liquid", 20100.0)),
            initial_vault=max(0.0, req_float("initial_vault", 0.0)),
            base_stake=max(0.0, req_float("base_stake", 11.0)),
            entry_cold_trigger=eff_entry_t,
            max_depth=max(1, req_int("max_depth", 10)),
            target_mult=max(1.01, req_float("target_mult", 2.0)),
            cold_streak_trigger=eff_entry_t,
            cold_mult_ceiling=max(1.01, req_float("cold_mult_ceiling", req_float("target_mult", 2.0))),
            hist_max_cold=max(1, req_int("hist_max_cold", 15)),
            post_stop_cooldown=max(0, req_int("post_stop_cooldown", 0)),
            integer_stakes=bool(s.get("integer_stakes", False)),
            walk_forward_folds=max(1, req_int("walk_forward_folds", 5)),
            max_stake_fraction=min(1.0, max(0.0, req_float("max_stake_fraction", 0.25))),
            vault_sweep_profit_pct=min(1.0, max(0.0, req_float("vault_sweep_profit_pct", 0.50))),
            vault_equity_weight=min(1.0, max(0.0, req_float("vault_equity_weight", 0.0))),
            vault_rescue_threshold=max(0.0, req_float("vault_rescue_threshold", 100.0)),
            vault_reserve_floor=max(0.0, req_float("vault_reserve_floor", 0.0)),
            max_total_drawdown_pct=min(1.0, max(0.0, req_float("max_total_drawdown_pct", default_dd_pct))),
            abort_active_on_high=bool(s.get("abort_active_on_high", default_abort_active)),
            solvency_min_liquid=max(0.0, req_float("solvency_min_liquid", 1.0)),
            gap_threshold_seconds=max(10.0, req_float("gap_threshold_seconds", default_gap)),
            dedup_by_round=bool(s.get("dedup_by_round", True)),
            p2_shadow_mode=bool(s.get("p2_shadow_mode", True)),
            p1_allocation_pct=min(1.0, max(0.0, req_float("p1_allocation_pct", 0.80))),
            p2_allocation_pct=min(1.0, max(0.0, req_float("p2_allocation_pct", 0.20))),
            bets_key=str(s.get("bets_key", cls.bets_key)),
            ts_keys=tuple(s.get("ts_keys", cls.ts_keys)),
            mult_keys=tuple(s.get("mult_keys", cls.mult_keys)),
            round_keys=tuple(s.get("round_keys", cls.round_keys)),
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
            "base_stake": self.base_stake,
            "entry_cold_trigger": self.entry_cold_trigger,
            "cold_streak_trigger": self.cold_streak_trigger,
            "max_depth": self.max_depth,
            "total_cold_rounds_survived": self.total_cold_rounds_survived,
            "hist_max_cold": self.hist_max_cold,
            "target_mult": self.target_mult,
            "cold_mult_ceiling": self.cold_mult_ceiling,
            "post_stop_cooldown": self.post_stop_cooldown,
            "integer_stakes": self.integer_stakes,
            "walk_forward_folds": self.walk_forward_folds,
            "vault_sweep_profit_pct": self.vault_sweep_profit_pct,
            "vault_equity_weight": self.vault_equity_weight,
            "vault_rescue_threshold": self.vault_rescue_threshold,
            "vault_reserve_floor": self.vault_reserve_floor,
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


# Backwards-compatible alias
System2Config = System3Config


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
        }

    session_id = 1
    sessions: list[dict[str, Any]] = []
    time_gaps: list[dict[str, Any]] = []
    active_intervals: list[float] = []
    forward_rnum_gaps = 0
    total_missing_rnums = 0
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
        if prev_rn is not None and cur_rn is not None and cur_rn > prev_rn + 1:
            rnum_gap = cur_rn - prev_rn - 1
            forward_rnum_gaps += 1
            total_missing_rnums += rnum_gap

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
    }
    return sessions, time_gaps, continuity


def compute_archive_physics_and_anomalies(
    cleaned: list[dict[str, Any]],
    target_mult: float,
    cold_trigger: int,
    continuous: bool = False,
) -> dict[str, Any]:
    """
    Target physics (1.50x..3.00x), conditional win-rate z-score after `cold >= T`,
    top-5 worst cold-streak segments, identical consecutive multiplier runs, and
    fast-interval (<3s) bursts.
    """
    n = len(cleaned)
    if n == 0:
        return {"total_rounds": 0, "target_physics": [], "top_cold_streaks": [], "anomalies": {}}

    targets = (1.50, 1.75, 1.90, 1.95, 2.00, 2.25, 2.50, 3.00)
    hits_by_t = {t: 0 for t in targets}

    cur_cold_2x = 0
    max_cold_2x = 0
    max_cold_2x_info: dict[str, Any] = {}
    cur_cold_2x_start: Any = None

    cur_cold_tgt = 0
    cur_cold_tgt_start: Any = None
    cur_cold_tgt_start_utc: str | None = None
    cur_cold_tgt_sid = 1
    completed_streaks: list[dict[str, Any]] = []

    cond_bets = 0
    cond_wins = 0
    base_wins_tgt = 0
    cur_streak_for_cond = 0

    prev_m: float | None = None
    ident_run = 0
    max_ident_run = 0
    ident_bursts_ge5 = 0
    max_ident_val = 0.0
    max_ident_round: Any = None

    prev_ts: float | None = None
    fast_dt_count = 0
    valid_bets_count = 0

    def _flush_tgt_streak(end_rid: Any, end_ts: float | None) -> None:
        nonlocal cur_cold_tgt
        if cur_cold_tgt >= 8:
            completed_streaks.append({
                "length": cur_cold_tgt,
                "start_round": cur_cold_tgt_start,
                "end_round": end_rid,
                "start_utc": cur_cold_tgt_start_utc,
                "end_utc": _epoch_to_utc_iso(end_ts) if end_ts is not None else None,
                "session_id": cur_cold_tgt_sid,
            })
        cur_cold_tgt = 0

    last_rid: Any = None
    last_ts: float | None = None
    for idx, row in enumerate(cleaned, start=1):
        m = float(row["_mult"])
        rid = row.get("_round_id", idx)
        ts = row["_ts"] if row.get("_has_real_ts") else None
        sid = 1 if continuous else int(row.get("_session_id", 1))
        gap_break = bool(row.get("_gap_break", False)) and (not continuous)

        if row.get("_total_bets") is not None and float(row["_total_bets"]) > 0:
            valid_bets_count += 1

        if gap_break:
            _flush_tgt_streak(last_rid, last_ts)
            cur_cold_2x = 0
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
                    "session_id": sid,
                }
        else:
            cur_cold_2x = 0

        if m < target_mult:
            if cur_cold_tgt == 0:
                cur_cold_tgt_start = rid
                cur_cold_tgt_start_utc = _epoch_to_utc_iso(ts) if ts is not None else None
                cur_cold_tgt_sid = sid
            cur_cold_tgt += 1
        else:
            _flush_tgt_streak(last_rid, last_ts)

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
        last_rid = rid
        last_ts = ts

    _flush_tgt_streak(last_rid, last_ts)
    if ident_run >= 5:
        ident_bursts_ge5 += 1

    top_streaks = sorted(completed_streaks, key=lambda x: (-x["length"], str(x["start_round"])))[:5]
    max_cold_tgt = top_streaks[0]["length"] if top_streaks else 0
    max_cold_tgt_info = top_streaks[0] if top_streaks else {}
    # Ensure short streaks (<8) are still reflected accurately if none reached 8
    if not top_streaks:
        scan = 0
        for row in cleaned:
            if (not continuous) and row.get("_gap_break"):
                scan = 0
            scan = scan + 1 if float(row["_mult"]) < target_mult else 0
            if scan > max_cold_tgt:
                max_cold_tgt = scan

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
            f"{cond_wr:.2%} vs baseline {base_wr:.2%} — inspect archive for stuck-DOM/duplicated low-multiplier bursts)"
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
        "top_cold_streaks": top_streaks,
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
    cfg: System3Config,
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
            "_ts": ts if has_real_ts else float(row.get("_line_no", 0)),
            "_has_real_ts": has_real_ts,
            "_mult": mult,
            "_round_id": round_id,
            "_total_bets": _parse_optional_number(row, ("total_bets_placed", "total_bets", "bets")),
            "_player_peak": _parse_optional_number(row, ("player_count_peak", "player_count")),
        }
        if cfg.bets_key in row:
            enriched[cfg.bets_key] = row[cfg.bets_key]
        enriched_list.append(enriched)

    round_dups_collapsed = 0
    if cfg.dedup_by_round:
        by_round: dict[Any, dict[str, Any]] = {}
        unkeyed: list[dict[str, Any]] = []
        for item in enriched_list:
            rk = _parse_int_round_id(item["_round_id"])
            dedup_key = rk if rk is not None else item["_round_id"]
            if dedup_key is None:
                unkeyed.append(item)
                continue
            if dedup_key not in by_round:
                by_round[dedup_key] = item
            else:
                round_dups_collapsed += 1
                if round_dedup_rank(item, cfg.bets_key) > round_dedup_rank(by_round[dedup_key], cfg.bets_key):
                    by_round[dedup_key] = item
        cleaned = list(by_round.values()) + unkeyed
    else:
        cleaned = enriched_list

    # Chronological UTC sort eliminates negative dt across out-of-order rows
    if all(r["_has_real_ts"] for r in cleaned):
        cleaned.sort(key=lambda r: (r["_ts"], _parse_int_round_id(r["_round_id"]) or 0, r["_line_no"]))
    else:
        cleaned.sort(key=lambda r: (0 if r["_has_real_ts"] else 1, r["_ts"], r["_line_no"]))

    sessions, time_gaps, continuity = _segment_runtime(cleaned, cfg.gap_threshold_seconds)

    post_sort_neg_dt = 0
    prev_t: float | None = None
    for r in cleaned:
        if r["_has_real_ts"]:
            if prev_t is not None and r["_ts"] < prev_t:
                post_sort_neg_dt += 1
            prev_t = r["_ts"]

    pre_audit = {
        "source_format": (load_stats or {}).get("source_format", "jsonl"),
        "raw_rows": raw_count,
        "malformed_json_lines": (load_stats or {}).get("malformed_json_lines", 0),
        "exact_duplicates_removed": exact_dups,
        "missing_multiplier_skipped": missing_mult_count,
        "invalid_multiplier_skipped": invalid_mult_count,
        "missing_timestamp_count": missing_ts_count,
        "timestamp_outliers_flagged": outlier_ts_count,
        "negative_dt_in_raw_order": neg_dt_count,
        "negative_dt_after_sort": post_sort_neg_dt,
        "zero_dt_in_raw_order": zero_dt_count,
        "dedup_by_round": cfg.dedup_by_round,
        "round_number_duplicates_collapsed": round_dups_collapsed,
        "replayed_rounds": len(cleaned),
        "time_gap_count": continuity["time_gap_count"],
        "session_count": continuity["session_count"],
        "forward_round_number_gaps": continuity["forward_round_number_gaps"],
        "total_missing_round_numbers": continuity["total_missing_round_numbers"],
    }
    return cleaned, pre_audit, sessions, time_gaps, continuity


# =============================================================================
# 24h Window Slicing & O(n) Moving Block Bootstrap Monte Carlo
# =============================================================================
def slice_24h_windows(records: Sequence[dict[str, Any]], window_sec: float = 86400.0) -> list[tuple[int, int, float]]:
    n = len(records)
    if n == 0:
        return []
    ts_list = [r["_ts"] if r.get("_has_real_ts") else None for r in records]
    if sum(1 for t in ts_list if t is not None) < max(2, n // 4):
        step = max(1, int(round(window_sec / 24.0)))
        out: list[tuple[int, int, float]] = []
        s = 0
        while s < n:
            e = min(n, s + step)
            out.append((s, e, (e - s) * 24.0 / 3600.0))
            s = e
        return out
    windows: list[tuple[int, int, float]] = []
    start_idx = 0
    start_ts: float | None = None
    for i, ts in enumerate(ts_list):
        if ts is None:
            continue
        if start_ts is None:
            start_ts = ts
            start_idx = i
            continue
        if (ts - start_ts) >= window_sec:
            span_hr = (ts - start_ts) / 3600.0
            windows.append((start_idx, i, span_hr))
            start_idx = i
            start_ts = ts
    if start_idx < n:
        last_ts = next((t for t in reversed(ts_list[start_idx:]) if t is not None), start_ts)
        span_hr = ((last_ts - start_ts) / 3600.0) if (last_ts is not None and start_ts is not None) else 0.0
        windows.append((start_idx, n, span_hr))
    return windows


def block_bootstrap_monte_carlo(
    round_pnls: Sequence[float],
    initial_bankroll: float,
    n_paths: int = 500,
    block_len: int = 50,
    seed: int = 20261222,
) -> dict[str, Any]:
    """O(n) Moving Block Bootstrap over realized per-round PnL."""
    n = len(round_pnls)
    if n < 20 or n_paths <= 0:
        return {
            "enabled": False,
            "paths": 0,
            "block_len": block_len,
            "prob_profitable_pct": 0.0,
            "prob_ruin_50dd_pct": 0.0,
            "median_net_pnl": 0.0,
            "p5_net_pnl": 0.0,
            "p95_net_pnl": 0.0,
            "p95_max_dd_pct": 0.0,
        }
    bl = max(5, min(int(block_len), n // 4))
    n_blocks = max(1, n // bl)
    max_start = n - bl

    # Precompute block sums & intrablock min/max prefix sums for O(n_blocks) simulation per path
    block_sum: list[float] = []
    block_min_pre: list[float] = []
    block_max_pre: list[float] = []
    for s in range(0, max_start + 1):
        running = 0.0
        b_min = 0.0
        b_max = 0.0
        for v in round_pnls[s : s + bl]:
            running += v
            if running < b_min:
                b_min = running
            if running > b_max:
                b_max = running
        block_sum.append(running)
        block_min_pre.append(b_min)
        block_max_pre.append(b_max)

    rng = random.Random(seed)
    finals: list[float] = []
    max_dds: list[float] = []
    ruin_50 = 0
    for _ in range(n_paths):
        eq = initial_bankroll
        peak = eq
        worst_dd_pct = 0.0
        for _ in range(n_blocks):
            idx = rng.randint(0, len(block_sum) - 1)
            lo_eq = eq + block_min_pre[idx]
            hi_eq = eq + block_max_pre[idx]
            if lo_eq < peak and peak > 0:
                dd_pct = (peak - lo_eq) / peak
                if dd_pct > worst_dd_pct:
                    worst_dd_pct = dd_pct
            if hi_eq > peak:
                peak = hi_eq
            eq += block_sum[idx]
        finals.append(eq - initial_bankroll)
        max_dds.append(100.0 * worst_dd_pct)
        if worst_dd_pct >= 0.50:
            ruin_50 += 1

    finals.sort()
    max_dds.sort()
    prof_cnt = sum(1 for v in finals if v > 0.0)
    return {
        "enabled": True,
        "paths": n_paths,
        "block_len": bl,
        "prob_profitable_pct": round(100.0 * prof_cnt / n_paths, 2),
        "prob_ruin_50dd_pct": round(100.0 * ruin_50 / n_paths, 2),
        "median_net_pnl": round(_percentile(finals, 0.50), 2),
        "p5_net_pnl": round(_percentile(finals, 0.05), 2),
        "p95_net_pnl": round(_percentile(finals, 0.95), 2),
        "p95_max_dd_pct": round(_percentile(max_dds, 0.95), 2),
    }


def _downsample_curve(curve: list[dict[str, Any]], max_pts: int = 2000) -> list[dict[str, Any]]:
    n = len(curve)
    if n <= max_pts or max_pts <= 2:
        return curve
    step = max(1, n // max_pts)
    kept: set[int] = set(range(0, n, step)) | {0, n - 1}
    for i, pt in enumerate(curve):
        if pt.get("gap_break") or pt.get("ceiling_stop"):
            kept.add(i)
    if len(kept) > max_pts * 2:
        idxs = sorted(kept)
        stride = max(1, len(idxs) // (max_pts * 2))
        kept = {idxs[k] for k in range(0, len(idxs), stride)} | {0, n - 1}
    return [curve[i] for i in sorted(kept)]


# =============================================================================
# Engine View 1: System 3 Live P1 Ladder + Net-Profit Vault Replay
# =============================================================================
def replay_system3_live_ladder(
    rounds: list[dict[str, Any]],
    cfg: System3Config,
    continuous_mode: bool = False,
    max_curve_points: int = 2000,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Config-faithful System 3 P1 ladder replay matching the live architecture:
      - Waits for `entry_cold_trigger` (`T`) consecutive rounds `< target_mult`.
      - Uses exact loss-free unit schedule (`compute_unit_schedule(target, M)`).
      - Locks `vault_sweep_profit_pct` STRICTLY from TRUE NET CYCLE PROFIT
        (`payout - cycle_spent > 0`), eliminating phantom principal drain.
      - Respects `abort_active_on_high: false` (drawdown abort checks when idle).
      - Double-entry conservation verified: `start_total + sum(round_pnl) == final_total`.
    """
    liquid = float(cfg.initial_liquid)
    vault = float(cfg.initial_vault)
    start_total = liquid + vault
    peak_liquid = liquid
    peak_vault = vault
    peak_total = start_total
    max_liquid_dd = 0.0
    max_vault_dd = 0.0
    max_total_dd = 0.0

    unit_sched = compute_unit_schedule(cfg.target_mult, cfg.max_depth)
    ladder_full_cost = cfg.base_stake * sum(unit_sched)
    is_non_2x = abs(cfg.target_mult - 2.0) > 1e-9

    cold_streak = 0
    in_cycle = False
    depth = 0
    cycle_spent = 0.0
    cooldown_left = 0

    realized_pnl_sum = 0.0
    total_turnover = 0.0
    total_gross_payout = 0.0
    total_vault_locked_net = 0.0
    vault_rescues = 0
    vault_rescued_kes = 0.0
    cycles_won = 0
    ceiling_stops = 0
    silent_halted = 0
    discontinued_sequences = 0
    streaks_reset_by_gap = 0
    max_cold_observed = 0
    max_step_reached = 0
    max_stake_seen = 0.0
    step_win_histogram: dict[int, int] = {}

    bets = 0
    wins = 0
    losses = 0
    solvency_aborted = False
    abort_type: str | None = None
    abort_reason: str | None = None
    solvency_events: list[dict[str, Any]] = []
    curve: list[dict[str, Any]] = []
    sess_metrics: dict[int, dict[str, Any]] = {}

    n_rounds = len(rounds)
    sample_stride = 1 if n_rounds <= max_curve_points else max(1, n_rounds // max_curve_points)

    def ensure_sm(sid: int, eq: float) -> dict[str, Any]:
        if sid not in sess_metrics:
            sess_metrics[sid] = {
                "start_equity": eq,
                "end_equity": eq,
                "peak_equity": eq,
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

    for idx, row in enumerate(rounds, start=1):
        mult = float(row["_mult"])
        round_id = row.get("_round_id") if row.get("_round_id") is not None else idx
        sid = 1 if continuous_mode else int(row.get("_session_id", 1))
        is_gap = (not continuous_mode) and bool(row.get("_gap_break", False)) and idx > 1
        gap_sec = float(row.get("_gap_sec", 0.0)) if is_gap else 0.0
        sm = ensure_sm(sid, liquid + vault)

        if is_gap:
            if in_cycle or depth > 0:
                discontinued_sequences += 1
                sm["discontinued_sequences"] += 1
            if cold_streak > 0:
                streaks_reset_by_gap += 1
            in_cycle = False
            depth = 0
            cycle_spent = 0.0
            cold_streak = 0

        sm["replayed_rounds"] += 1
        current_total = liquid + vault
        can_check_dd = cfg.abort_active_on_high or (not in_cycle)
        if can_check_dd and peak_total > 0 and cfg.max_total_drawdown_pct > 0:
            dd_pct = (peak_total - current_total) / peak_total
            if dd_pct >= cfg.max_total_drawdown_pct:
                solvency_aborted = True
                abort_type = "STOP_LOSS_DRAWDOWN"
                abort_reason = (
                    f"Drawdown abort at round {round_id} (session {sid}): "
                    f"dd={dd_pct * 100:.2f}% >= {cfg.max_total_drawdown_pct * 100:.2f}%"
                )
                solvency_events.append({
                    "step": idx, "session_id": sid, "round_id": round_id,
                    "abort_type": abort_type, "liquid": round(liquid, 2),
                    "vault": round(vault, 2), "reason": abort_reason,
                })
                break

        stopped_this_round = False
        ceiling_stop_marker = False
        if not in_cycle and cooldown_left == 0 and cold_streak >= cfg.entry_cold_trigger:
            in_cycle = True
            depth = 0
            cycle_spent = 0.0

        if in_cycle:
            raw_stake = cfg.base_stake * unit_sched[depth]
            desired_stake = float(math.ceil(raw_stake)) if (cfg.integer_stakes and is_non_2x) else raw_stake
            avail_vault = max(0.0, vault - cfg.vault_reserve_floor)
            if liquid < max(desired_stake, cfg.vault_rescue_threshold) and avail_vault > 0.0:
                needed = max(0.0, max(desired_stake, cfg.vault_rescue_threshold) - liquid)
                rescue = min(avail_vault, needed)
                if rescue > 0.0:
                    vault -= rescue
                    liquid += rescue
                    vault_rescued_kes += rescue
                    vault_rescues += 1
                    sm["vault_rescues"] += 1

            if liquid < cfg.solvency_min_liquid and max(0.0, vault - cfg.vault_reserve_floor) <= 0.0:
                solvency_aborted = True
                abort_type = "SOLVENCY_LIQUID_DEPLETED"
                abort_reason = f"Liquid ({liquid:.2f}) below min ({cfg.solvency_min_liquid:.2f}) at round {round_id}"
                solvency_events.append({
                    "step": idx, "session_id": sid, "round_id": round_id,
                    "abort_type": abort_type, "liquid": round(liquid, 2),
                    "vault": round(vault, 2), "reason": abort_reason,
                })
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
                    cycle_net_profit = payout - cycle_spent
                    liquid += payout
                    total_gross_payout += payout
                    realized_pnl_sum += round_net
                    wins += 1
                    cycles_won += 1
                    sm["wins"] += 1
                    win_step = depth + 1
                    step_win_histogram[win_step] = step_win_histogram.get(win_step, 0) + 1
                    if cycle_net_profit > 0.0 and cfg.vault_sweep_profit_pct > 0.0:
                        locked = min(liquid, cycle_net_profit * cfg.vault_sweep_profit_pct)
                        liquid -= locked
                        vault += locked
                        total_vault_locked_net += locked
                    in_cycle = False
                    depth = 0
                    cycle_spent = 0.0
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
                        if cfg.post_stop_cooldown > 0:
                            cooldown_left = cfg.post_stop_cooldown
                            stopped_this_round = True
            else:
                silent_halted += 1
                in_cycle = False
                depth = 0
                cycle_spent = 0.0

        if (not stopped_this_round) and (not in_cycle) and cooldown_left > 0:
            cooldown_left -= 1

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
        max_liquid_dd = max(max_liquid_dd, peak_liquid - liquid)
        max_vault_dd = max(max_vault_dd, peak_vault - vault)
        max_total_dd = max(max_total_dd, peak_total - total)
        sm["end_equity"] = total
        sm["peak_equity"] = max(sm["peak_equity"], total)
        sm["max_drawdown"] = max(sm["max_drawdown"], sm["peak_equity"] - total)

        if idx == 1 or idx == n_rounds or is_gap or ceiling_stop_marker or (idx % sample_stride == 0):
            curve.append({
                "step": idx,
                "session_id": sid,
                "round_id": round_id,
                "ts_utc": _epoch_to_utc_iso(row["_ts"]) if row.get("_has_real_ts") else None,
                "gap_break": is_gap,
                "gap_sec": round(gap_sec, 2) if is_gap else 0.0,
                "ceiling_stop": ceiling_stop_marker,
                "liquid": round(liquid, 2),
                "vault": round(vault, 2),
                "total": round(total, 2),
            })

    end_total = liquid + vault
    expected_total = start_total + realized_pnl_sum
    conservation_err = abs(end_total - expected_total)
    net_pnl = end_total - start_total
    survival_cap = cfg.total_cold_rounds_survived
    if solvency_aborted:
        verdict = f"ABORTED ({abort_type}) — max cold streak {max_cold_observed} vs T+M={survival_cap}."
    elif ceiling_stops > 0:
        verdict = (
            f"CEILING_STOPS_HIT ({ceiling_stops}): observed streak ({max_cold_observed}) > "
            f"T+M ({survival_cap})."
        )
    elif start_total < ladder_full_cost:
        verdict = (
            f"UNDERFUNDED_LADDER: start ({start_total:.2f}) < full {cfg.max_depth}-step cost "
            f"({ladder_full_cost:.2f}) at base_stake={cfg.base_stake}."
        )
    elif net_pnl >= 0:
        verdict = (
            f"SURVIVED_AND_PROFITABLE: max cold streak ({max_cold_observed}) <= T+M ({survival_cap}), "
            f"0 ceiling stops, ledger delta={conservation_err:.6f}."
        )
    else:
        verdict = (
            f"NEGATIVE_WITH_0_STOPS: open/halted cycle or rounding drag "
            f"(silent_halted={silent_halted}, max_streak={max_cold_observed}, T+M={survival_cap})."
        )

    summary = {
        "mode": "continuous" if continuous_mode else "gap_aware",
        "initial_liquid": round(cfg.initial_liquid, 2),
        "initial_vault": round(cfg.initial_vault, 2),
        "initial_total": round(start_total, 2),
        "final_liquid": round(liquid, 2),
        "final_vault": round(vault, 2),
        "final_total": round(end_total, 2),
        "net_pnl": round(net_pnl, 2),
        "roi_pct": round(100.0 * net_pnl / max(1e-9, start_total), 2),
        "total_turnover": round(total_turnover, 2),
        "gross_payout": round(total_gross_payout, 2),
        "profitability_margin_pct": round(100.0 * net_pnl / total_turnover, 4) if total_turnover > 0 else 0.0,
        "vault_locked_from_net_profit": round(total_vault_locked_net, 2),
        "vault_rescued_kes": round(vault_rescued_kes, 2),
        "vault_rescues": vault_rescues,
        "max_liquid_drawdown": round(max_liquid_dd, 2),
        "max_vault_drawdown": round(max_vault_dd, 2),
        "max_total_drawdown": round(max_total_dd, 2),
        "max_total_drawdown_pct": round(100.0 * max_total_dd / max(1e-9, peak_total), 2),
        "bets_placed": bets,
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
        "silent_solvency_halted_cycles": silent_halted,
        "discontinued_sequences": discontinued_sequences,
        "streaks_reset_by_gap": streaks_reset_by_gap,
        "solvency_aborted": solvency_aborted,
        "abort_type": abort_type,
        "abort_reason": abort_reason,
        "double_entry_conserved": conservation_err <= 1e-4,
        "conservation_error": round(conservation_err, 6),
        "verdict": verdict,
    }
    return summary, _downsample_curve(curve, max_curve_points), solvency_events, [
        {"session_id": sid, **{k: (round(v, 2) if isinstance(v, float) else v) for k, v in m.items()}}
        for sid, m in sorted(sess_metrics.items())
    ]


# =============================================================================
# Engine View 2: Live Dual-Panel Architecture Matrix + 24h Ledger + Bootstrap
# =============================================================================
def _simulate_dual_panel_arm(
    cleaned: list[dict[str, Any]],
    dp_cfg: Any,
    enable_p1: bool,
    enable_p2: bool,
    force_fixed_target: float | None,
    continuous_mode: bool,
    bootstrap_paths: int,
    n_folds: int,
) -> dict[str, Any]:
    eng = DualPanelExecutionEngine(
        cfg=dp_cfg,
        enable_p1=enable_p1,
        enable_p2=enable_p2,
        force_fixed_target=force_fixed_target,
    )
    n = len(cleaned)
    round_pnls: list[float] = []
    round_turns: list[float] = []
    eq_vals: list[float] = [eng.total_equity()]

    for row in cleaned:
        ts_ep = row["_ts"] if (not continuous_mode and row.get("_has_real_ts")) else None
        dec, st = eng.step_round(
            float(row["_mult"]),
            ts_epoch=ts_ep,
            total_bets=row.get("_total_bets"),
            player_count=row.get("_player_peak"),
        )
        round_turns.append(float(dec["p1_stake"]) + float(dec["p2_stake"]))
        round_pnls.append(float(st["round_pnl"]))
        eq_vals.append(float(st["total_equity"]))

    s = eng.summary()
    s["p2_shadow_mode"] = bool(dp_cfg.p2_shadow_mode)

    # 24h window ledger
    windows = slice_24h_windows(cleaned, window_sec=86400.0)
    win_pnls: list[float] = []
    for s_i, e_i, _ in windows:
        if e_i > s_i:
            win_pnls.append(sum(round_pnls[s_i:e_i]))
    win_pnls.sort()
    s["windows_24h"] = len(win_pnls)
    s["win24h_median_pnl"] = round(_percentile(win_pnls, 0.50), 2) if win_pnls else 0.0
    s["win24h_p5_pnl"] = round(_percentile(win_pnls, 0.05), 2) if win_pnls else 0.0
    s["win24h_worst_pnl"] = round(win_pnls[0], 2) if win_pnls else 0.0

    # 5-fold walk-forward
    folds: list[dict[str, Any]] = []
    if n > 0 and n_folds > 0:
        fsize = max(1, n // n_folds)
        for fi in range(n_folds):
            lo = fi * fsize
            hi = n if fi == n_folds - 1 else min(n, (fi + 1) * fsize)
            if hi <= lo:
                continue
            fe = DualPanelExecutionEngine(
                cfg=dp_cfg,
                enable_p1=enable_p1,
                enable_p2=enable_p2,
                force_fixed_target=force_fixed_target,
            )
            for row in cleaned[lo:hi]:
                ts_ep = row["_ts"] if (not continuous_mode and row.get("_has_real_ts")) else None
                fe.step_round(
                    float(row["_mult"]),
                    ts_epoch=ts_ep,
                    total_bets=row.get("_total_bets"),
                    player_count=row.get("_player_peak"),
                )
            fs = fe.summary()
            folds.append({
                "fold": fi + 1,
                "rounds": hi - lo,
                "net_profit": fs["net_profit"],
                "margin_pct": fs["profitability_margin_pct"],
                "max_dd_pct": fs["max_dd_pct"],
                "p1_stops": fs["p1_ceiling_stops"],
                "double_entry_conserved": fs["double_entry_conserved"],
            })
    s["walkforward"] = {
        "folds_evaluated": len(folds),
        "profitable_folds": sum(1 for f in folds if f["net_profit"] > 0),
        "folds": folds,
    }
    s["monte_carlo"] = block_bootstrap_monte_carlo(
        round_pnls,
        initial_bankroll=float(dp_cfg.initial_bankroll),
        n_paths=bootstrap_paths,
        block_len=50,
    )
    return s


def run_dual_panel_matrix(
    cleaned: list[dict[str, Any]],
    cfg: System3Config,
    continuous_mode: bool = False,
    bootstrap_paths: int = 500,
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
        p1_t_cap=min(max(4, min(18, cfg.max_depth)), 5),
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
            "id": "P1_LIVE_CONFIG_T_M",
            "label": f"P1 Live Config (T={cfg.entry_cold_trigger}, M={min(18, cfg.max_depth)}, {cfg.target_mult:.2f}x)",
            "cfg": _mk(
                p1_allocation_pct=1.0,
                p2_allocation_pct=0.0,
                p1_base_t=max(1, min(12, cfg.entry_cold_trigger or 5)),
                m_base=max(4, min(18, cfg.max_depth)),
                p1_t_cap=max(4, min(18, cfg.max_depth)),
                p1_target_mult=max(1.06, cfg.target_mult),
                p1_vault_share=cfg.vault_sweep_profit_pct,
                p1_vault_equity_weight=cfg.vault_equity_weight,
                p1_post_stop_cooldown=cfg.post_stop_cooldown,
                p2_shadow_mode=True,
            ),
            "p1": True, "p2": False, "fixed_t": max(1.06, cfg.target_mult),
        },
        {
            "id": "P1_LEGACY_T5_M10_2X",
            "label": "P1 Legacy Baseline (T=5, M=10, C=6, 2.00x)",
            "cfg": _mk(
                p1_allocation_pct=1.0, p2_allocation_pct=0.0,
                p1_base_t=5, m_base=10, p1_t_cap=6, p1_target_mult=2.0,
                p1_vault_share=0.50, p1_vault_equity_weight=0.0, p1_post_stop_cooldown=0,
                p2_shadow_mode=True,
            ),
            "p1": True, "p2": False, "fixed_t": 2.0,
        },
        {
            "id": "P1_PROMOTED_T6M9C5_EQ75_195X_CD10",
            "label": "P1 Promoted Workhorse (T=6, M=9, C=5, 1.95x, Eq75, CD=10)",
            "cfg": _mk(
                p1_allocation_pct=1.0, p2_allocation_pct=0.0,
                p1_base_t=6, m_base=9, p1_t_cap=5, p1_target_mult=1.95,
                p1_vault_share=0.50, p1_vault_equity_weight=0.75, p1_post_stop_cooldown=10,
                p2_shadow_mode=True,
            ),
            "p1": True, "p2": False, "fixed_t": 2.0,
        },
        {
            "id": "DUAL_FIXED2X_80_20",
            "label": "Dual 80/20 (P1 Promoted + P2 Fixed 2.0x)",
            "cfg": _mk(dynamic_target_enabled=False, p2_shadow_mode=cfg.p2_shadow_mode),
            "p1": True, "p2": True, "fixed_t": 2.0,
        },
        {
            "id": "DUAL_LIVE_80_20",
            "label": "Live Dual System (80% P1 Promoted + 20% P2 Dynamic Locker)",
            "cfg": _mk(p2_shadow_mode=cfg.p2_shadow_mode),
            "p1": True, "p2": True, "fixed_t": None,
        },
        {
            "id": "P2_SNIPER_ONLY_DYN_D5",
            "label": "P2 Dynamic Sniper Isolated (100% P2, D=5)",
            "cfg": _mk(p1_allocation_pct=0.0, p2_allocation_pct=1.0, p2_shadow_mode=False),
            "p1": False, "p2": True, "fixed_t": None,
        },
    ]

    arms_out: dict[str, Any] = {}
    for spec in arm_specs:
        s = _simulate_dual_panel_arm(
            cleaned=cleaned,
            dp_cfg=spec["cfg"],
            enable_p1=spec["p1"],
            enable_p2=spec["p2"],
            force_fixed_target=spec["fixed_t"],
            continuous_mode=continuous_mode,
            bootstrap_paths=bootstrap_paths,
            n_folds=cfg.walk_forward_folds,
        )
        s["label"] = spec["label"]
        arms_out[spec["id"]] = s

    return {
        "available": True,
        "mode": "continuous" if continuous_mode else "gap_aware",
        "bootstrap_paths": bootstrap_paths,
        "arms": arms_out,
    }


# =============================================================================
# Engine View 3: Legacy Flat-Bet Cold-Trigger Diagnostic (Backward-Compatible)
# =============================================================================
@dataclass
class ReplayReport:
    config: dict[str, Any] = field(default_factory=dict)
    mode_requested: str = "both"
    pre_audit: dict[str, Any] = field(default_factory=dict)
    runtime_continuity: dict[str, Any] = field(default_factory=dict)
    time_break_policy: dict[str, str] = field(default_factory=dict)
    physics_gap_aware: dict[str, Any] = field(default_factory=dict)
    physics_continuous: dict[str, Any] = field(default_factory=dict)
    # Primary live System 3 P1 Ladder summary
    live_ladder_gap_aware: dict[str, Any] = field(default_factory=dict)
    live_ladder_continuous: dict[str, Any] = field(default_factory=dict)
    live_ladder_curve_gap_aware: list[dict[str, Any]] = field(default_factory=list)
    live_ladder_curve_continuous: list[dict[str, Any]] = field(default_factory=list)
    # Dual-Panel Architecture Matrix
    dual_panel_gap_aware: dict[str, Any] = field(default_factory=dict)
    dual_panel_continuous: dict[str, Any] = field(default_factory=dict)
    # Legacy Flat-Bet Diagnostic (clearly separated!)
    summary: dict[str, Any] = field(default_factory=dict)
    sessions: list[dict[str, Any]] = field(default_factory=list)
    time_gaps: list[dict[str, Any]] = field(default_factory=list)
    equity_curve: list[dict[str, Any]] = field(default_factory=list)
    solvency_events: list[dict[str, Any]] = field(default_factory=list)
    anomalous_sessions: list[dict[str, Any]] = field(default_factory=list)


def replay_flat_bet_diagnostic(
    rounds: list[dict[str, Any]],
    cfg: System3Config,
    pre_audit: dict[str, Any],
    sessions: list[dict[str, Any]] | None = None,
    time_gaps: list[dict[str, Any]] | None = None,
    continuity: dict[str, Any] | None = None,
    continuous_mode: bool = False,
    max_curve_points: int = 2000,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    DIAGNOSTIC ONLY (flat stake `base_stake` on every round while `cold >= T`).
    Useful exclusively to audit conditional win-rate integrity per session — NOT
    a representation of live martingale or Dual-Panel P&L.
    """
    liquid = cfg.initial_liquid
    vault = cfg.initial_vault
    peak_total = liquid + vault
    max_total_dd = 0.0
    cold_streak = 0
    bets_placed = 0
    wins = 0
    losses = 0
    streaks_reset_by_gap = 0
    solvency_aborted = False
    abort_reason: str | None = None
    realized_pnl_sum = 0.0
    solvency_events: list[dict[str, Any]] = []
    curve: list[dict[str, Any]] = []

    sess_lookup: dict[int, dict[str, Any]] = {int(s["session_id"]): dict(s) for s in (sessions or [])}
    gap_lookup: dict[int, dict[str, Any]] = {int(g["to_session"]): g for g in (time_gaps or [])}
    sess_metrics: dict[int, dict[str, Any]] = {}

    n_rounds = len(rounds)
    sample_stride = 1 if n_rounds <= max_curve_points else max(1, n_rounds // max_curve_points)

    def ensure_sm(sid: int, eq: float) -> dict[str, Any]:
        if sid not in sess_metrics:
            sess_metrics[sid] = {
                "start_equity": eq, "end_equity": eq, "peak_equity": eq,
                "max_drawdown": 0.0, "bets": 0, "wins": 0, "losses": 0, "replayed_rounds": 0,
            }
        return sess_metrics[sid]

    for idx, row in enumerate(rounds, start=1):
        mult = float(row["_mult"])
        round_id = row.get("_round_id") if row.get("_round_id") is not None else idx
        sid = 1 if continuous_mode else int(row.get("_session_id", 1))
        gap_break = (not continuous_mode) and bool(row.get("_gap_break", False))
        gap_sec = float(row.get("_gap_sec", 0.0)) if gap_break else 0.0

        if gap_break:
            streak_before = cold_streak
            if streak_before > 0:
                streaks_reset_by_gap += 1
            cold_streak = 0
            if sid in gap_lookup:
                gap_lookup[sid]["streak_cleared"] = streak_before
                gap_lookup[sid]["equity_at_resume"] = round(liquid + vault, 2)

        sm = ensure_sm(sid, liquid + vault)
        sm["replayed_rounds"] += 1

        if liquid < cfg.vault_rescue_threshold and vault > 0:
            needed = min(vault, cfg.vault_rescue_threshold - liquid)
            vault -= needed
            liquid += needed

        if liquid < cfg.solvency_min_liquid and vault <= 0:
            solvency_aborted = True
            abort_reason = f"Flat-bet diagnostic exhausted liquid at round {round_id} (session {sid})"
            solvency_events.append({
                "step": idx, "session_id": sid, "round_id": round_id,
                "liquid": round(liquid, 2), "vault": round(vault, 2), "reason": abort_reason,
            })
            break

        if cold_streak >= cfg.cold_streak_trigger:
            stake = min(liquid, max(0.0, min(cfg.base_stake, liquid * cfg.max_stake_fraction)))
            if stake > 0:
                bets_placed += 1
                sm["bets"] += 1
                liquid -= stake
                if mult >= cfg.target_mult:
                    payout = stake * cfg.target_mult
                    profit = payout - stake
                    realized_pnl_sum += profit
                    liquid += payout
                    wins += 1
                    sm["wins"] += 1
                    if profit > 0 and cfg.vault_sweep_profit_pct > 0:
                        sweep = profit * cfg.vault_sweep_profit_pct
                        liquid -= sweep
                        vault += sweep
                else:
                    realized_pnl_sum -= stake
                    losses += 1
                    sm["losses"] += 1

        cold_streak = (cold_streak + 1) if mult < cfg.cold_mult_ceiling else 0
        total = liquid + vault
        peak_total = max(peak_total, total)
        max_total_dd = max(max_total_dd, peak_total - total)
        sm["end_equity"] = total
        sm["peak_equity"] = max(sm["peak_equity"], total)
        sm["max_drawdown"] = max(sm["max_drawdown"], sm["peak_equity"] - total)

        if idx == 1 or idx == n_rounds or gap_break or (idx % sample_stride == 0):
            curve.append({
                "step": idx, "session_id": sid, "round_id": round_id,
                "ts_utc": _epoch_to_utc_iso(row["_ts"]) if row.get("_has_real_ts") else None,
                "gap_break": gap_break, "gap_sec": round(gap_sec, 2) if gap_break else 0.0,
                "liquid": round(liquid, 2), "vault": round(vault, 2), "total": round(total, 2),
            })

    # Per-session conditional win-rate anomaly detection (catches Session 173!)
    expected_p = (wins / bets_placed) if bets_placed > 0 else (1.0 / cfg.target_mult)
    fair_p = 1.0 / cfg.target_mult
    enriched_sessions: list[dict[str, Any]] = []
    anomalous_sessions: list[dict[str, Any]] = []
    for sid in sorted(sess_lookup.keys()):
        base = sess_lookup[sid]
        m = sess_metrics.get(sid)
        if m:
            b = m["bets"]
            wr = (m["wins"] / b) if b else 0.0
            se = math.sqrt(max(1e-9, fair_p * (1.0 - fair_p) / max(1, b))) if b > 0 else 1.0
            z_vs_fair = ((wr - fair_p) / se) if b > 0 else 0.0
            is_anom = b >= 50 and z_vs_fair <= -3.0
            base.update({
                "replayed_rounds": m["replayed_rounds"],
                "start_equity": round(m["start_equity"], 2),
                "end_equity": round(m["end_equity"], 2),
                "session_pnl": round(m["end_equity"] - m["start_equity"], 2),
                "max_drawdown": round(m["max_drawdown"], 2),
                "bets": b,
                "wins": m["wins"],
                "losses": m["losses"],
                "win_rate": round(wr, 4),
                "z_vs_fair": round(z_vs_fair, 2),
                "anomaly_flag": is_anom,
            })
            if is_anom:
                anomalous_sessions.append(dict(base))
        enriched_sessions.append(base)

    final_total = liquid + vault
    initial_total = cfg.initial_liquid + cfg.initial_vault
    cons_err = abs(final_total - (initial_total + realized_pnl_sum))
    summary = {
        "note": "FLAT_BET_DIAGNOSTIC_ONLY — NOT live martingale or Dual-Panel P&L",
        "initial_liquid": round(cfg.initial_liquid, 2),
        "initial_vault": round(cfg.initial_vault, 2),
        "initial_total": round(initial_total, 2),
        "final_liquid": round(liquid, 2),
        "final_vault": round(vault, 2),
        "final_total": round(final_total, 2),
        "net_pnl": round(final_total - initial_total, 2),
        "max_total_drawdown": round(max_total_dd, 2),
        "bets_placed": bets_placed,
        "wins": wins,
        "losses": losses,
        "win_rate": round(expected_p, 4),
        "streaks_reset_by_gap": streaks_reset_by_gap,
        "solvency_aborted": solvency_aborted,
        "abort_reason": abort_reason,
        "anomalous_sessions_count": len(anomalous_sessions),
        "double_entry_conserved": cons_err <= 1e-4,
        "conservation_error": round(cons_err, 6),
    }
    return summary, enriched_sessions, anomalous_sessions, _downsample_curve(curve, max_curve_points), solvency_events


def replay_system3(
    rounds: list[dict[str, Any]],
    cfg: System3Config,
    pre_audit: dict[str, Any],
    sessions: list[dict[str, Any]] | None = None,
    time_gaps: list[dict[str, Any]] | None = None,
    continuity: dict[str, Any] | None = None,
    mode: str = "both",
    include_dual_panel: bool = True,
    bootstrap_paths: int = 500,
    max_curve_points: int = 2000,
) -> ReplayReport:
    run_gap = mode in ("both", "gap-aware")
    run_cont = mode in ("both", "continuous")

    live_gap: dict[str, Any] = {}
    curve_gap: list[dict[str, Any]] = []
    dp_gap: dict[str, Any] = {}
    phys_gap: dict[str, Any] = {}

    if run_gap:
        live_gap, curve_gap, _, _ = replay_system3_live_ladder(
            rounds, cfg, continuous_mode=False, max_curve_points=max_curve_points
        )
        phys_gap = compute_archive_physics_and_anomalies(
            rounds, cfg.target_mult, cfg.entry_cold_trigger, continuous=False
        )
        if include_dual_panel:
            dp_gap = run_dual_panel_matrix(
                rounds, cfg, continuous_mode=False, bootstrap_paths=bootstrap_paths
            )

    live_cont: dict[str, Any] = {}
    curve_cont: list[dict[str, Any]] = []
    dp_cont: dict[str, Any] = {}
    phys_cont: dict[str, Any] = {}

    if run_cont:
        live_cont, curve_cont, _, _ = replay_system3_live_ladder(
            rounds, cfg, continuous_mode=True, max_curve_points=max_curve_points
        )
        phys_cont = compute_archive_physics_and_anomalies(
            rounds, cfg.target_mult, cfg.entry_cold_trigger, continuous=True
        )
        if include_dual_panel:
            dp_cont = run_dual_panel_matrix(
                rounds, cfg, continuous_mode=True, bootstrap_paths=bootstrap_paths
            )

    diag_summary, enriched_sessions, anom_sessions, diag_curve, diag_solv = replay_flat_bet_diagnostic(
        rounds, cfg, pre_audit,
        sessions=sessions, time_gaps=time_gaps, continuity=continuity,
        continuous_mode=(not run_gap and run_cont),
        max_curve_points=max_curve_points,
    )

    policy = {
        "negative_dt_handling": (
            "Raw out-of-order timestamps counted in pre_audit.negative_dt_in_raw_order, "
            "then stably sorted by UTC epoch + round_number + line_no "
            "(verified by negative_dt_after_sort == 0)."
        ),
        "duplicate_handling": (
            "Exact SHA-256 payload duplicates removed first; duplicate round_numbers collapsed "
            "keeping real timestamp -> populated total_bets_placed -> latest timestamp -> latest line."
        ),
        "gap_aware_mode": (
            f"Timestamp jumps > {cfg.gap_threshold_seconds:.0f}s start a new session: "
            "cold streaks, active martingale depth, and rescue counters reset cleanly so "
            "offline downtime never triggers phantom bets or stops."
        ),
        "continuous_single_session_mode": (
            "All cleaned rounds are replayed as ONE uninterrupted chronological stream with zero "
            "gap resets to stress-test full system capabilities unbiased across the archive."
        ),
        "vault_lock_accounting": (
            "Live ladder locks vault_sweep_profit_pct STRICTLY from NET cycle profit "
            "(payout - cycle_spent > 0), never single-round payout - stake."
        ),
    }

    return ReplayReport(
        config=cfg.to_dict(),
        mode_requested=mode,
        pre_audit=pre_audit,
        runtime_continuity=continuity or {},
        time_break_policy=policy,
        physics_gap_aware=phys_gap or phys_cont,
        physics_continuous=phys_cont,
        live_ladder_gap_aware=live_gap or live_cont,
        live_ladder_continuous=live_cont,
        live_ladder_curve_gap_aware=curve_gap or curve_cont,
        live_ladder_curve_continuous=curve_cont,
        dual_panel_gap_aware=dp_gap,
        dual_panel_continuous=dp_cont,
        summary=diag_summary,
        sessions=enriched_sessions,
        time_gaps=time_gaps or [],
        equity_curve=diag_curve,
        solvency_events=diag_solv,
        anomalous_sessions=anom_sessions,
    )


# Backwards-compatible alias
replay_system2 = replay_system3


# =============================================================================
# Brand Assets & Inline SVG Charts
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
        for p in sorted(
            [f for f in d.iterdir() if f.is_file() and f.suffix.lower() in img_exts],
            key=lambda f: f.name.lower(),
        ):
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
    title: str = "System 3 Live P1 Ladder Equity",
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
    gap_lines = [
        f'<line x1="{round(pad_l + (idx / n_total) * plot_w, 2)}" y1="{pad_t}" '
        f'x2="{round(pad_l + (idx / n_total) * plot_w, 2)}" y2="{pad_t + plot_h}" '
        f'stroke="#f43f5e" stroke-width="0.9" stroke-dasharray="3,3" opacity="0.55"/>'
        for idx, p in enumerate(curve) if p.get("gap_break")
    ]
    stop_dots = [
        f'<circle cx="{to_xy(idx, p["total"])[0]}" cy="{to_xy(idx, p["total"])[1]}" r="3.5" fill="#ef4444"/>'
        for idx, p in enumerate(curve) if p.get("ceiling_stop")
    ]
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


def build_svg_walkforward_bar(dp: dict[str, Any], width: int = 900, height: int = 210) -> str:
    if not dp or not dp.get("available") or not dp.get("arms"):
        return ""
    arm = dp["arms"].get("P1_LIVE_CONFIG_T_M") or next(iter(dp["arms"].values()))
    folds = (arm.get("walkforward") or {}).get("folds") or []
    if not folds:
        return ""
    vals = [float(f["net_profit"]) for f in folds]
    max_abs = max(1.0, max(abs(v) for v in vals))
    pad_l, pad_r, pad_t, pad_b = 60, 20, 28, 30
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    zero_y = pad_t + plot_h / 2.0
    bw = plot_w / max(1, len(folds)) * 0.58
    bars: list[str] = []
    for i, f in enumerate(folds):
        v = float(f["net_profit"])
        cx = pad_l + (i + 0.5) * (plot_w / len(folds))
        bh = abs(v) / max_abs * (plot_h / 2.0 - 8)
        y = zero_y - bh if v >= 0 else zero_y
        color = "#10b981" if v >= 0 else "#ef4444"
        bars.append(
            f'<rect x="{cx - bw / 2:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{max(1.5, bh):.1f}" fill="{color}" rx="3"/>'
            f'<text x="{cx:.1f}" y="{height - 10}" fill="#94a3b8" font-size="11" text-anchor="middle" font-family="sans-serif">F{f["fold"]}</text>'
            f'<text x="{cx:.1f}" y="{(y - 4) if v >= 0 else (y + bh + 12):.1f}" fill="#e2e8f0" font-size="10" text-anchor="middle" font-family="sans-serif">{v:+,.0f}</text>'
        )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="100%" style="max-height:{height}px;display:block">'
        f'<rect width="{width}" height="{height}" fill="#0f172a" rx="8"/>'
        f'<text x="{pad_l}" y="18" fill="#e2e8f0" font-size="13" font-family="sans-serif">Walk-Forward Fold Net PnL — P1 Live Config ({html.escape(dp.get("mode", ""))})</text>'
        f'<line x1="{pad_l}" y1="{zero_y:.1f}" x2="{pad_l + plot_w}" y2="{zero_y:.1f}" stroke="#475569" stroke-width="1"/>'
        f'{"".join(bars)}</svg>'
    )


# =============================================================================
# Report Writers (JSON + Markdown + Branded HTML)
# =============================================================================
def _md_dp_section(title: str, dp: dict[str, Any]) -> list[str]:
    if not dp or not dp.get("available") or not dp.get("arms"):
        return []
    lines = [
        "",
        f"### {title}",
        "| Arm | Net PnL | ROC % | Margin % | Max DD % | P1 W/S | P2 W/S | Med 24h | MC P(Prof) | Conserved |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for aid, s in dp["arms"].items():
        mc = s.get("monte_carlo") or {}
        mc_txt = f"{mc.get('prob_profitable_pct', 0):.1f}%" if mc.get("enabled") else "n/a"
        lines.append(
            f"| `{aid}` | {s['net_profit']:+,.2f} | {s['roi_pct']:+.2f}% | {s['profitability_margin_pct']:+.4f}% "
            f"| {s['max_dd_pct']:.2f}% | {s['p1_cycles_won']}/{s['p1_ceiling_stops']} "
            f"| {s['p2_shots_won']}/{s['p2_shots_stopped']} | {s.get('win24h_median_pnl', 0):+,.2f} "
            f"| {mc_txt} | `{s['double_entry_conserved']}` |"
        )
    return lines


def write_outputs(report: ReplayReport, out_dir: Path, assets_dir: Path | None = None) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "system3_report.json"
    md_path = out_dir / "system3_report.md"
    html_path = out_dir / "system3_report.html"

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "mode_requested": report.mode_requested,
        "config": report.config,
        "time_break_policy": report.time_break_policy,
        "pre_audit": report.pre_audit,
        "runtime_continuity": report.runtime_continuity,
        "physics_gap_aware": report.physics_gap_aware,
        "physics_continuous": report.physics_continuous,
        "live_ladder_gap_aware": report.live_ladder_gap_aware,
        "live_ladder_continuous": report.live_ladder_continuous,
        "dual_panel_gap_aware": report.dual_panel_gap_aware,
        "dual_panel_continuous": report.dual_panel_continuous,
        "summary": report.summary,
        "anomalous_sessions": report.anomalous_sessions,
        "sessions": report.sessions,
        "time_gaps": report.time_gaps,
        "solvency_events": report.solvency_events,
        "live_ladder_curve_gap_aware": report.live_ladder_curve_gap_aware,
        "live_ladder_curve_continuous": report.live_ladder_curve_continuous,
        "equity_curve": report.equity_curve,
    }
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    lg = report.live_ladder_gap_aware
    lc = report.live_ladder_continuous
    pa = report.pre_audit
    rc = report.runtime_continuity
    cfg = report.config
    phys = report.physics_continuous or report.physics_gap_aware

    md_lines = [
        "# THE COCKPIT — System 3, Dual-Panel Architecture & Continuity Report",
        "",
        f"- **Config source:** `{cfg.get('config_source')}` (hash: `{cfg.get('config_hash')}`)",
        f"- **Mode:** `{report.mode_requested}` | **Target:** `{cfg.get('target_mult')}` | **T:** `{cfg.get('entry_cold_trigger')}` | **M:** `{cfg.get('max_depth')}` | **Survival T+M:** `{cfg.get('total_cold_rounds_survived')}` rounds",
        f"- **Base Stake:** `{cfg.get('base_stake')}` | **Vault Lock (Net Cycle Profit):** `{cfg.get('vault_sweep_profit_pct')}` | **Gap Threshold:** `{rc.get('gap_threshold_seconds', 180.0)}s`",
        "",
        "## 1. Live System 3 P1 Ladder (Gap-Aware vs Continuous Single-Session)",
        "| Mode | Start | Final (Liquid / Vault) | Net PnL | Max DD | Bets (WR) | Stops | Max Streak / T+M | Conserved |",
        "|---|---:|---|---:|---:|---:|---:|---:|---|",
    ]
    if lg:
        md_lines.append(
            f"| Gap-Aware | {lg['initial_total']:,.2f} | {lg['final_total']:,.2f} ({lg['final_liquid']:,.2f} / {lg['final_vault']:,.2f}) "
            f"| {lg['net_pnl']:+,.2f} | {lg['max_total_drawdown']:,.2f} ({lg['max_total_drawdown_pct']:.2f}%) "
            f"| {lg['bets_placed']} ({lg['win_rate']:.2%}) | {lg['ceiling_stops']} "
            f"| {lg['max_cold_streak_observed']} / {lg['configured_total_survival_T_plus_M']} | `{lg['double_entry_conserved']}` |"
        )
    if lc and report.mode_requested == "both":
        md_lines.append(
            f"| Continuous Single-Session | {lc['initial_total']:,.2f} | {lc['final_total']:,.2f} ({lc['final_liquid']:,.2f} / {lc['final_vault']:,.2f}) "
            f"| {lc['net_pnl']:+,.2f} | {lc['max_total_drawdown']:,.2f} ({lc['max_total_drawdown_pct']:.2f}%) "
            f"| {lc['bets_placed']} ({lc['win_rate']:.2%}) | {lc['ceiling_stops']} "
            f"| {lc['max_cold_streak_observed']} / {lc['configured_total_survival_T_plus_M']} | `{lc['double_entry_conserved']}` |"
        )
    if lg:
        md_lines += ["", f"- **Gap-Aware Verdict:** `{lg.get('verdict')}`"]
    if lc and report.mode_requested == "both":
        md_lines.append(f"- **Continuous Verdict:** `{lc.get('verdict')}`")

    if report.dual_panel_gap_aware or report.dual_panel_continuous:
        md_lines += ["", "## 2. Live Dual-Panel Architecture Matrix (`dual_panel_sniper.py`)"]
        md_lines += _md_dp_section("Gap-Aware Mode", report.dual_panel_gap_aware)
        md_lines += _md_dp_section("Continuous Single-Session Mode", report.dual_panel_continuous)

    md_lines += [
        "",
        "## 3. Legacy Flat-Bet Cold-Trigger Diagnostic *(Diagnostic Only — NOT Live Strategy)*",
        f"- Note: `{report.summary.get('note')}`",
        f"- Flat Bets / Wins / Losses: `{report.summary['bets_placed']}` / `{report.summary['wins']}` / `{report.summary['losses']}` (WR: `{report.summary['win_rate']:.2%}`) | Flat PnL: `{report.summary['net_pnl']:+,.2f}` | Anomalous sessions flagged: `{report.summary.get('anomalous_sessions_count', 0)}`",
        "",
        "## 4. Time-Break Policy & Pre-Audit",
        f"- **Negative dt:** {report.time_break_policy.get('negative_dt_handling', '')}",
        f"- **Duplicates:** {report.time_break_policy.get('duplicate_handling', '')}",
        f"- **Gap-Aware:** {report.time_break_policy.get('gap_aware_mode', '')}",
        f"- **Continuous:** {report.time_break_policy.get('continuous_single_session_mode', '')}",
        f"- Raw rows: `{pa.get('raw_rows')}` | Replayed: `{pa.get('replayed_rounds')}` | Exact dups: `{pa.get('exact_duplicates_removed', 0)}` | Round dups: `{pa.get('round_number_duplicates_collapsed', 0)}` | Negative dt raw->sorted: `{pa.get('negative_dt_in_raw_order', 0)}` -> **`{pa.get('negative_dt_after_sort', 0)}`**",
        f"- Sessions: `{rc.get('session_count', 0)}` ({rc.get('time_gap_count', 0)} gaps > `{rc.get('gap_threshold_seconds', 180)}s`) | Uptime: `{rc.get('uptime_pct', 0):.2f}%` | Forward round-number skips: `{rc.get('forward_round_number_gaps', 0)}`",
    ]

    if phys:
        an = phys.get("anomalies", {})
        md_lines += [
            "",
            f"## 5. Archive Physics & Anomaly Forensics ({phys.get('mode')})",
            f"- Max `<2.00x` cold streak: `{phys.get('max_cold_streak_lt_2x', 0)}` | Max `<{cfg.get('target_mult')}x` cold streak: `{phys.get('max_cold_streak_lt_target', 0)}`",
            f"- Baseline `P(>={cfg.get('target_mult')}x)`: `{phys.get('baseline_win_rate_pct', 0):.3f}%` | Conditional `P(>={cfg.get('target_mult')}x | cold>={cfg.get('entry_cold_trigger')})`: `{phys.get('conditional_win_rate_pct', 0):.3f}%` (`{phys.get('conditional_trigger_wins', 0)}/{phys.get('conditional_trigger_bets', 0)}`, z=`{phys.get('conditional_vs_baseline_z', 0):+.2f}`)",
            f"- Max identical consecutive multiplier run: `{an.get('max_identical_multiplier_run', 0)}x` (`{an.get('max_identical_multiplier_value', 0)}x` at round `{an.get('max_identical_multiplier_end_round')}`) | Fast dt<3s: `{an.get('fast_dt_under_3s_count', 0)}`",
        ]
        for fl in an.get("flags", []):
            md_lines.append(f"- **WARNING:** {fl}")
        if phys.get("top_cold_streaks"):
            md_lines += [
                "",
                "### Top Worst Cold Streaks (`< target_mult`)",
                "| Length | Session | Start Round | End Round | Start UTC | End UTC |",
                "|---:|---:|---|---|---|---|",
            ]
            for st in phys["top_cold_streaks"]:
                md_lines.append(
                    f"| {st['length']} | {st['session_id']} | {st['start_round']} | {st['end_round']} "
                    f"| {st.get('start_utc') or 'N/A'} | {st.get('end_utc') or 'N/A'} |"
                )

    if report.anomalous_sessions:
        md_lines += [
            "",
            "### Flagged Anomalous Sessions (`bets >= 50` and `z_vs_fair <= -3.0`)",
            "| Session | Start UTC | End UTC | Avg Round (s) | Bets (W/L) | WR | z vs Fair |",
            "|---:|---|---|---:|---|---:|---:|",
        ]
        for s in sorted(report.anomalous_sessions, key=lambda x: x["z_vs_fair"])[:15]:
            md_lines.append(
                f"| {s['session_id']} | {s.get('start_utc') or 'N/A'} | {s.get('end_utc') or 'N/A'} "
                f"| {s.get('avg_round_sec', 0):.2f} | {s['bets']} ({s['wins']}/{s['losses']}) "
                f"| {s['win_rate']:.2%} | {s['z_vs_fair']:+.2f} |"
            )

    md_lines += ["", "---", "**THE COCKPIT** | Email: `thecockpitf35@gmail.com` | WhatsApp: `@LINTY90`", ""]
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    assets = _resolve_brand_assets(assets_dir or (HERE / "assets"))
    svg_gap = build_svg_equity_chart(report.live_ladder_curve_gap_aware, title="System 3 Live P1 Ladder — Gap-Aware Mode")
    svg_cont = (
        build_svg_equity_chart(report.live_ladder_curve_continuous, title="System 3 Live P1 Ladder — Continuous Single-Session")
        if report.live_ladder_curve_continuous
        else ""
    )
    svg_wf = build_svg_walkforward_bar(report.dual_panel_gap_aware or report.dual_panel_continuous)

    def _html_dp(dp: dict[str, Any], title: str) -> str:
        if not dp or not dp.get("available") or not dp.get("arms"):
            return ""
        rows = "".join(
            f"<tr><td><code>{html.escape(aid)}</code></td>"
            f"<td class='num' style='color:{'#10b981' if s['net_profit'] >= 0 else '#ef4444'};font-weight:700'>{s['net_profit']:+,.2f}</td>"
            f"<td class='num'>{s['roi_pct']:+.2f}%</td>"
            f"<td class='num'>{s['profitability_margin_pct']:+.4f}%</td>"
            f"<td class='num'>{s['max_dd_pct']:.2f}%</td>"
            f"<td class='num'>{s['p1_cycles_won']}/{s['p1_ceiling_stops']}</td>"
            f"<td class='num'>{s.get('win24h_median_pnl', 0):+,.2f}</td>"
            f"<td class='num'>{(s.get('monte_carlo') or {}).get('prob_profitable_pct', 0):.1f}%</td>"
            f"<td class='num'>{'PASS' if s['double_entry_conserved'] else 'FAIL'}</td></tr>"
            for aid, s in dp["arms"].items()
        )
        return (
            f"<h3>{html.escape(title)}</h3><table><thead><tr>"
            f"<th>Arm</th><th class='num'>Net PnL</th><th class='num'>ROC %</th><th class='num'>Margin %</th>"
            f"<th class='num'>Max DD %</th><th class='num'>P1 W/S</th><th class='num'>Med 24h</th>"
            f"<th class='num'>MC P(Prof)</th><th class='num'>Ledger</th></tr></thead><tbody>{rows}</tbody></table>"
        )

    warn_html = ""
    if phys and phys.get("anomalies", {}).get("flags"):
        warn_html = "<div class='warn-box'>" + "<br/>".join(
            html.escape(fl) for fl in phys["anomalies"]["flags"]
        ) + "</div>"

    primary_pnl = lg.get("net_pnl", 0.0) if lg else 0.0
    cont_pnl = lc.get("net_pnl", 0.0) if lc else 0.0
    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>THE COCKPIT — System 3 &amp; Dual-Panel Report</title>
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
        <div class="brand-tag">System 3 Live P1 Ladder, Dual-Panel Matrix &amp; Anomaly Audit</div>
      </div>
    </div>
    <div class="sub" style="color:#cbd5e1">
      Config: <code>{html.escape(str(cfg.get('config_source')))}</code> ({html.escape(str(cfg.get('config_hash')))}) |
      Rounds: <strong>{pa.get('replayed_rounds', 0):,}</strong> |
      T={cfg.get('entry_cold_trigger')} M={cfg.get('max_depth')} (Survival={cfg.get('total_cold_rounds_survived')}) |
      Neg-dt Raw-&gt;Sorted: {pa.get('negative_dt_in_raw_order', 0)}-&gt;{pa.get('negative_dt_after_sort', 0)}
    </div>
  </header>

  {warn_html}

  <div class="grid">
    <div class="card"><div class="label">Live Ladder (Gap-Aware)</div><div class="val" style="color:{'#10b981' if primary_pnl >= 0 else '#ef4444'}">{primary_pnl:+,.2f}</div><div class="sub">Stops: {(lg or {}).get('ceiling_stops', 0)} | Ledger: {'PASS' if (lg or {}).get('double_entry_conserved', True) else 'FAIL'}</div></div>
    <div class="card"><div class="label">Live Ladder (Continuous)</div><div class="val" style="color:{'#10b981' if cont_pnl >= 0 else '#ef4444'}">{cont_pnl:+,.2f}</div><div class="sub">Stops: {(lc or {}).get('ceiling_stops', 0)} | Single Session</div></div>
    <div class="card"><div class="label">Max Streak / T+M</div><div class="val">{(lg or {}).get('max_cold_streak_observed', 0)} / {cfg.get('total_cold_rounds_survived')}</div><div class="sub">Uptime: {rc.get('uptime_pct', 0):.2f}% ({rc.get('session_count', 0)} sessions)</div></div>
    <div class="card"><div class="label">Cond. Win Rate</div><div class="val">{(phys or {}).get('conditional_win_rate_pct', 0):.2f}%</div><div class="sub">Base: {(phys or {}).get('baseline_win_rate_pct', 0):.2f}% (z={(phys or {}).get('conditional_vs_baseline_z', 0):+.2f})</div></div>
    <div class="card"><div class="label">Anomalous Sessions</div><div class="val" style="color:{'#f59e0b' if report.anomalous_sessions else '#10b981'}">{len(report.anomalous_sessions)}</div><div class="sub">z &lt;= -3.0 vs fair odds</div></div>
    <div class="card"><div class="label">Flat-Bet Diagnostic</div><div class="val">{report.summary.get('net_pnl', 0):+,.2f}</div><div class="sub">Diagnostic only (WR {report.summary.get('win_rate', 0):.2%})</div></div>
  </div>

  <div class="chart">{svg_gap}</div>
  {f'<div class="chart">{svg_cont}</div>' if svg_cont else ''}
  {f'<div class="chart">{svg_wf}</div>' if svg_wf else ''}

  <h2>Live Dual-Panel Architecture Matrix</h2>
  {_html_dp(report.dual_panel_gap_aware, 'Gap-Aware Mode')}
  {_html_dp(report.dual_panel_continuous, 'Continuous Single-Session Mode')}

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
        description="Config-faithful System 3 & Dual-Panel analyzer (gap-aware + continuous single-session)."
    )
    parser.add_argument("--rounds", type=Path, default=None, help="Path to rounds JSONL, JSON, or SQLite DB")
    parser.add_argument("--config", type=Path, default=None, help="Path to YAML or JSON config file")
    parser.add_argument("--out-dir", default=Path("reports/system3"), type=Path, help="Output directory")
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
    parser.add_argument("--bootstrap-paths", type=int, default=500, help="Block bootstrap MC paths (0 to skip)")
    parser.add_argument("--entry-t", type=int, default=None, help="Override cold-streak entry trigger T")
    parser.add_argument("--max-depth", type=int, default=None, help="Override max martingale depth M")
    parser.add_argument("--target", type=float, default=None, help="Override cashout multiplier target")
    parser.add_argument("--base-unit", type=float, default=None, help="Override base stake unit")
    parser.add_argument("--initial-balance", type=float, default=None, help="Override initial liquid capital")
    parser.add_argument("--vault-lock", type=float, default=None, help="Override net-profit vault lock ratio [0..1]")
    parser.add_argument("--stop-loss-dd", type=float, default=None, help="Override max total drawdown abort pct (0=off)")
    parser.add_argument("--p2-live", action="store_true", help="Force Panel 2 active in Dual-Panel matrix")
    parser.add_argument("--p2-shadow", action="store_true", help="Force Panel 2 shadowed in Dual-Panel matrix")
    parser.add_argument("--skip-dual-panel", action="store_true", help="Skip Dual-Panel comparison matrix")
    parser.add_argument("--synthetic", type=int, default=0, help="Generate N synthetic rounds (testing only)")
    parser.add_argument("--max-curve-points", type=int, default=2000, help="Downsampled equity points saved in JSON")
    args = parser.parse_args()

    mode = "continuous" if args.continuous else args.mode
    cfg_file = args.config or _resolve_default("config")
    raw_cfg = load_config_file(cfg_file)
    cfg = System3Config.from_dict(raw_cfg)

    if args.gap_seconds is not None and args.gap_seconds >= 10.0:
        cfg.gap_threshold_seconds = float(args.gap_seconds)
    if args.no_dedup_round:
        cfg.dedup_by_round = False
    if args.entry_t is not None:
        cfg.entry_cold_trigger = max(0, int(args.entry_t))
        cfg.cold_streak_trigger = cfg.entry_cold_trigger
    if args.max_depth is not None:
        cfg.max_depth = max(1, int(args.max_depth))
    if args.target is not None:
        cfg.target_mult = max(1.01, float(args.target))
        cfg.cold_mult_ceiling = cfg.target_mult
    if args.base_unit is not None:
        cfg.base_stake = max(0.0, float(args.base_unit))
    if args.initial_balance is not None:
        cfg.initial_liquid = max(0.0, float(args.initial_balance))
        cfg.initial_vault = 0.0
    if args.vault_lock is not None:
        cfg.vault_sweep_profit_pct = min(1.0, max(0.0, float(args.vault_lock)))
    if args.stop_loss_dd is not None:
        cfg.max_total_drawdown_pct = min(1.0, max(0.0, float(args.stop_loss_dd)))
    if args.p2_live:
        cfg.p2_shadow_mode = False
    elif args.p2_shadow:
        cfg.p2_shadow_mode = True

    if args.synthetic and args.synthetic > 0:
        raw_rows = generate_synthetic_rounds(int(args.synthetic))
        load_stats = {"source_format": "synthetic", "malformed_json_lines": 0}
    else:
        rounds_file = args.rounds or _resolve_default("rounds")
        raw_rows, load_stats = load_rounds_with_stats(rounds_file)

    cleaned_rows, pre_audit, sessions, time_gaps, continuity = run_pre_audit(
        raw_rows, cfg, load_stats=load_stats
    )
    report = replay_system3(
        cleaned_rows,
        cfg,
        pre_audit,
        sessions=sessions,
        time_gaps=time_gaps,
        continuity=continuity,
        mode=mode,
        include_dual_panel=not args.skip_dual_panel,
        bootstrap_paths=max(0, int(args.bootstrap_paths)),
        max_curve_points=max(100, int(args.max_curve_points)),
    )
    write_outputs(report, args.out_dir, assets_dir=args.assets_dir)
    print(json.dumps({
        "mode_requested": mode,
        "config_source": cfg.config_source,
        "config_hash": cfg.config_hash,
        "pre_audit": report.pre_audit,
        "runtime_continuity": report.runtime_continuity,
        "live_ladder_gap_aware": report.live_ladder_gap_aware,
        "live_ladder_continuous": report.live_ladder_continuous,
        "flat_bet_diagnostic": report.summary,
        "anomalous_sessions_count": len(report.anomalous_sessions),
        "anomalies": (report.physics_continuous or report.physics_gap_aware).get("anomalies", {}),
    }, indent=2))


if __name__ == "__main__":
    main()