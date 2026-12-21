#!/usr/bin/env python3
"""
backtest_a4.py
--------------
Config-faithful walk-forward backtester and runtime-continuity auditor for
Strategy A4.

Key capabilities:
  - Supports JSONL round archives and SQLite databases (.db/.sqlite/.sqlite3)
  - Defaults cleanly to runtime_paths (all_rounds.jsonl / config_enhanced.yaml)
  - Loads YAML or JSON configs strictly (PyYAML or fixed indentation-safe
    fallback parser) and derives faithful effective parameters from
    config_enhanced.yaml when no explicit `a4` / `a3` section is provided
  - Normalizes UTC and naive Africa/Nairobi timestamps across ISO-8601,
    SQLite space format, compact YYYYMMDD_HHMMSS, and epoch (s/ms/us/ns)
  - Rejects corrupt multipliers (< 1.0 or non-finite), skips & counts malformed
    JSONL lines, and deduplicates by round_number (preferring real timestamps,
    populated bets, and latest entry)
  - Detects runtime discontinuations / offline time gaps (default from
    governor.gap_threshold_seconds = 180s), resets active martingale depth &
    rescue counters across outages (logging `discontinued_sequences` cleanly
    instead of fabricating fake ceiling stops or carrying step escalation over
    offline downtime), and tracks per-session and per-fold continuity stats
  - Emits JSON, Markdown, and HTML executive reports with embedded SVG equity
    charts marking every detected runtime discontinuation
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import math
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from zoneinfo import ZoneInfo

    _NAIROBI_TZ = ZoneInfo("Africa/Nairobi")
except Exception:
    _NAIROBI_TZ = timezone(timedelta(hours=3))

try:
    from runtime_paths import config_path as _default_config_path
    from runtime_paths import rounds_path as _default_rounds_path
except Exception:
    _default_config_path = None
    _default_rounds_path = None


DEFAULT_TS_KEYS: tuple[str, ...] = (
    "round_end_time",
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
)
DEFAULT_ROUND_KEYS: tuple[str, ...] = (
    "round_number",
    "r",
    "round",
    "round_id",
    "id",
)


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


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    """Indentation-aware YAML subset parser (fixed stack pop semantics)."""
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
            items = [x.strip().strip("\"'") for x in val[1:-1].split(",") if x.strip()]
            parent[key] = items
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
            if math.isfinite(val) and val >= 1.0:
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


@dataclass
class A4Config:
    initial_liquid: float = 10000.0
    initial_vault: float = 2000.0
    base_unit: float = 50.0
    step_multiplier: float = 1.5
    max_depth: int = 5
    target_mult: float = 1.85
    walk_forward_folds: int = 5
    vault_lock_ratio: float = 0.15
    vault_rescue_floor: float = 250.0
    vault_reserve_floor: float = 1000.0
    max_rescues_per_streak: int = 2
    max_total_drawdown_pct: float = 0.45
    solvency_min_liquid: float = 1.0
    gap_threshold_seconds: float = 180.0
    dedup_by_round: bool = True
    bets_key: str = "total_bets_placed"
    ts_keys: tuple[str, ...] = DEFAULT_TS_KEYS
    mult_keys: tuple[str, ...] = DEFAULT_MULT_KEYS
    round_keys: tuple[str, ...] = DEFAULT_ROUND_KEYS
    config_source: str = "defaults"

    @classmethod
    def from_dict(cls, cfg: dict[str, Any]) -> "A4Config":
        cra = cfg.get("capital_risk_authority") if isinstance(cfg.get("capital_risk_authority"), dict) else {}
        gov = cfg.get("governor") if isinstance(cfg.get("governor"), dict) else {}
        default_dd_pct = float(cra.get("freeze_drawdown", 0.45))
        default_gap = float(gov.get("gap_threshold_seconds", 180.0))

        if isinstance(cfg.get("a4"), dict):
            section = cfg["a4"]
            source = "a4"
        elif isinstance(cfg.get("a3"), dict):
            section = cfg["a3"]
            source = "a3"
        elif any(isinstance(cfg.get(k), dict) for k in ("bot", "strategy", "control")):
            bot = cfg.get("bot") if isinstance(cfg.get("bot"), dict) else {}
            strat = cfg.get("strategy") if isinstance(cfg.get("strategy"), dict) else {}
            ctrl = cfg.get("control") if isinstance(cfg.get("control"), dict) else {}
            total_bal = float(bot.get("dry_run_balance", 12000.0))
            init_vault = float(ctrl.get("initial_reserved_profit", 0.0))
            if init_vault <= 0.0 and total_bal > 0:
                init_vault = round(total_bal * 0.15, 2)
                init_liquid = round(total_bal - init_vault, 2)
            else:
                init_liquid = total_bal
            eff_target = max(1.01, float(strat.get("min_multiplier_target", 2.0)))
            section = {
                "initial_liquid": init_liquid,
                "initial_vault": init_vault,
                "base_unit": strat.get("base_stake", bot.get("start_bet_amount", 11.0)),
                "step_multiplier": eff_target / (eff_target - 1.0),
                "max_depth": max(1, int(strat.get("M", strat.get("base_M", 6)))),
                "target_mult": eff_target,
                "vault_lock_ratio": ctrl.get("p1_to_vault_fraction", ctrl.get("profit_retain_fraction", 0.50)),
                "vault_rescue_floor": bot.get("bare_min_balance", 100.0),
                "vault_reserve_floor": round(init_vault * 0.50, 2),
                "max_total_drawdown_pct": default_dd_pct,
                "solvency_min_liquid": bot.get("min_stake", 1.0),
                "gap_threshold_seconds": default_gap,
            }
            source = "config_enhanced"
        else:
            section = cfg
            source = "root"

        def req_float(key: str, default: float) -> float:
            val = section.get(key, default)
            fval = float(val)
            if not math.isfinite(fval):
                raise ValueError(f"Non-finite float for {source}.{key}: {val}")
            return fval

        def req_int(key: str, default: int) -> int:
            return int(section.get(key, default))

        return cls(
            initial_liquid=max(0.0, req_float("initial_liquid", 10000.0)),
            initial_vault=max(0.0, req_float("initial_vault", 2000.0)),
            base_unit=max(0.0, req_float("base_unit", 50.0)),
            step_multiplier=max(1.0, req_float("step_multiplier", 1.5)),
            max_depth=max(1, req_int("max_depth", 5)),
            target_mult=max(1.01, req_float("target_mult", 1.85)),
            walk_forward_folds=max(1, req_int("walk_forward_folds", 5)),
            vault_lock_ratio=min(1.0, max(0.0, req_float("vault_lock_ratio", 0.15))),
            vault_rescue_floor=max(0.0, req_float("vault_rescue_floor", 250.0)),
            vault_reserve_floor=max(0.0, req_float("vault_reserve_floor", 1000.0)),
            max_rescues_per_streak=max(0, req_int("max_rescues_per_streak", 2)),
            max_total_drawdown_pct=min(1.0, max(0.0, req_float("max_total_drawdown_pct", default_dd_pct))),
            solvency_min_liquid=max(0.0, req_float("solvency_min_liquid", 1.0)),
            gap_threshold_seconds=max(10.0, req_float("gap_threshold_seconds", default_gap)),
            dedup_by_round=bool(section.get("dedup_by_round", True)),
            bets_key=str(section.get("bets_key", cls.bets_key)),
            ts_keys=tuple(section.get("ts_keys", cls.ts_keys)),
            mult_keys=tuple(section.get("mult_keys", cls.mult_keys)),
            round_keys=tuple(section.get("round_keys", cls.round_keys)),
            config_source=source,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_source": self.config_source,
            "initial_liquid": self.initial_liquid,
            "initial_vault": self.initial_vault,
            "base_unit": self.base_unit,
            "step_multiplier": round(self.step_multiplier, 4),
            "max_depth": self.max_depth,
            "target_mult": self.target_mult,
            "walk_forward_folds": self.walk_forward_folds,
            "vault_lock_ratio": self.vault_lock_ratio,
            "vault_rescue_floor": self.vault_rescue_floor,
            "vault_reserve_floor": self.vault_reserve_floor,
            "max_rescues_per_streak": self.max_rescues_per_streak,
            "max_total_drawdown_pct": self.max_total_drawdown_pct,
            "solvency_min_liquid": self.solvency_min_liquid,
            "gap_threshold_seconds": self.gap_threshold_seconds,
            "dedup_by_round": self.dedup_by_round,
        }


@dataclass
class A4BacktestResult:
    config: dict[str, Any] = field(default_factory=dict)
    pre_audit: dict[str, Any] = field(default_factory=dict)
    runtime_continuity: dict[str, Any] = field(default_factory=dict)
    overall: dict[str, Any] = field(default_factory=dict)
    folds: list[dict[str, Any]] = field(default_factory=list)
    sessions: list[dict[str, Any]] = field(default_factory=list)
    time_gaps: list[dict[str, Any]] = field(default_factory=list)
    gap_events: list[dict[str, Any]] = field(default_factory=list)
    equity_curve: list[dict[str, Any]] = field(default_factory=list)
    solvency_events: list[dict[str, Any]] = field(default_factory=list)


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

        has_real_ts = ts is not None and 0 <= ts <= 4_102_444_800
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
        enriched = dict(row)
        enriched["_ts"] = ts if has_real_ts else float(row["_line_no"])
        enriched["_has_real_ts"] = has_real_ts
        enriched["_mult"] = mult
        enriched["_round_id"] = round_id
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

    if all(r["_has_real_ts"] for r in cleaned):
        cleaned.sort(key=lambda r: (r["_ts"], _parse_int_round_id(r["_round_id"]) or 0, r["_line_no"]))
    else:
        cleaned.sort(key=lambda r: (0 if r["_has_real_ts"] else 1, r["_ts"], r["_line_no"]))

    sessions, time_gaps, continuity = _segment_runtime(cleaned, cfg.gap_threshold_seconds)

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


def simulate_segment(
    rounds: list[dict[str, Any]],
    cfg: A4Config,
    start_liquid: float,
    start_vault: float,
    global_step_offset: int = 0,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[int, dict[str, Any]]]:
    liquid = start_liquid
    vault = start_vault

    peak_liquid = liquid
    peak_vault = vault
    peak_total = liquid + vault

    max_liquid_dd = 0.0
    max_vault_dd = 0.0
    max_total_dd = 0.0

    depth = 0
    rescues_in_streak = 0
    ceiling_stops = 0
    discontinued_sequences = 0
    gap_breaks = 0
    total_gap_downtime_sec = 0.0
    vault_rescues = 0
    blocked_rescues_reserve = 0
    blocked_rescues_cap = 0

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

    for idx, row in enumerate(rounds, start=1):
        step_num = global_step_offset + idx
        mult = float(row["_mult"])
        round_id = row.get("_round_id") if row.get("_round_id") is not None else step_num
        sid = int(row.get("_session_id", 1))
        is_gap = bool(row.get("_gap_break", False)) and idx > 1
        gap_sec = float(row.get("_gap_sec", 0.0)) if is_gap else 0.0

        sm = ensure_sess_metrics(sid, liquid + vault)

        # 0. Runtime discontinuation handling: never carry martingale depth or rescue
        #    counters across offline outages.
        if is_gap:
            gap_breaks += 1
            total_gap_downtime_sec += gap_sec
            reset_depth = depth
            reset_rescues = rescues_in_streak
            if depth > 0:
                discontinued_sequences += 1
                sm["discontinued_sequences"] += 1
            depth = 0
            rescues_in_streak = 0
            gap_events.append({
                "step": step_num,
                "session_id": sid,
                "round_id": round_id,
                "ts_utc": _epoch_to_utc_iso(row["_ts"]) if row.get("_has_real_ts") else None,
                "downtime_sec": round(gap_sec, 2),
                "downtime_human": _format_duration(gap_sec),
                "depth_reset_from": reset_depth,
                "rescues_reset_from": reset_rescues,
                "equity_at_resume": round(liquid + vault, 2),
            })

        sm["replayed_rounds"] += 1

        # 1. Hard peak-to-trough total-equity stop-loss before any rescue or new stake
        current_total = liquid + vault
        if peak_total > 0 and cfg.max_total_drawdown_pct > 0:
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

        # 2. Reserve-protected vault rescue with per-streak rescue cap
        if liquid < cfg.vault_rescue_floor:
            available_vault = max(0.0, vault - cfg.vault_reserve_floor)
            if available_vault <= 0.0:
                blocked_rescues_reserve += 1
            elif cfg.max_rescues_per_streak > 0 and rescues_in_streak >= cfg.max_rescues_per_streak:
                blocked_rescues_cap += 1
            else:
                needed = cfg.vault_rescue_floor - liquid
                rescue = min(available_vault, needed)
                if rescue > 0.0:
                    vault -= rescue
                    liquid += rescue
                    vault_rescues += 1
                    rescues_in_streak += 1
                    sm["vault_rescues"] += 1

        # 3. Solvency check: abort if liquid is exhausted and no distributable rescue remains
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

        # 4. Stake sizing and settlement
        stake = min(liquid, cfg.base_unit * (cfg.step_multiplier ** depth))
        if stake > 0:
            bets += 1
            sm["bets"] += 1
            liquid -= stake
            if mult >= cfg.target_mult:
                payout = stake * cfg.target_mult
                profit = payout - stake
                liquid += payout
                wins += 1
                sm["wins"] += 1
                depth = 0
                rescues_in_streak = 0
                if profit > 0 and cfg.vault_lock_ratio > 0:
                    locked = profit * cfg.vault_lock_ratio
                    liquid -= locked
                    vault += locked
            else:
                losses += 1
                sm["losses"] += 1
                depth += 1
                if depth >= cfg.max_depth:
                    ceiling_stops += 1
                    sm["ceiling_stops"] += 1
                    depth = 0
                    rescues_in_streak = 0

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

        curve.append({
            "step": step_num,
            "session_id": sid,
            "round_id": round_id,
            "ts_utc": _epoch_to_utc_iso(row["_ts"]) if row.get("_has_real_ts") else None,
            "gap_break": is_gap,
            "gap_sec": round(gap_sec, 2) if is_gap else 0.0,
            "liquid": round(liquid, 2),
            "vault": round(vault, 2),
            "total": round(total, 2),
            "liquid_dd": round(liquid_dd, 2),
            "vault_dd": round(vault_dd, 2),
            "total_dd": round(total_dd, 2),
        })

    start_total = start_liquid + start_vault
    end_total = liquid + vault
    stats = {
        "start_liquid": round(start_liquid, 2),
        "start_vault": round(start_vault, 2),
        "start_total": round(start_total, 2),
        "final_liquid": round(liquid, 2),
        "final_vault": round(vault, 2),
        "final_total": round(end_total, 2),
        "net_pnl": round(end_total - start_total, 2),
        "max_liquid_drawdown": round(max_liquid_dd, 2),
        "max_vault_drawdown": round(max_vault_dd, 2),
        "max_total_drawdown": round(max_total_dd, 2),
        "bets": bets,
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / bets, 4) if bets else 0.0,
        "ceiling_stops": ceiling_stops,
        "discontinued_sequences": discontinued_sequences,
        "gap_breaks": gap_breaks,
        "downtime_sec": round(total_gap_downtime_sec, 2),
        "downtime_human": _format_duration(total_gap_downtime_sec),
        "vault_rescues": vault_rescues,
        "blocked_rescues_reserve": blocked_rescues_reserve,
        "blocked_rescues_cap": blocked_rescues_cap,
        "solvency_aborted": solvency_aborted,
        "abort_type": abort_type,
        "abort_reason": abort_reason,
    }
    return stats, curve, solvency_events, gap_events, sess_metrics


def run_backtest_a4(
    rounds: list[dict[str, Any]],
    cfg: A4Config,
    pre_audit: dict[str, Any],
    sessions: list[dict[str, Any]] | None = None,
    time_gaps: list[dict[str, Any]] | None = None,
    continuity: dict[str, Any] | None = None,
) -> A4BacktestResult:
    overall, curve, solvency_events, gap_events, sess_metrics = simulate_segment(
        rounds=rounds,
        cfg=cfg,
        start_liquid=cfg.initial_liquid,
        start_vault=cfg.initial_vault,
        global_step_offset=0,
    )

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

    folds: list[dict[str, Any]] = []
    n = len(rounds)
    if n > 0:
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
            )
            f_stats["fold"] = f_idx + 1
            f_stats["rounds_range"] = f"{lo + 1}..{hi}"
            f_stats["session_count"] = len({int(r.get("_session_id", 1)) for r in chunk})
            f_ts = [r["_ts"] for r in chunk if r.get("_has_real_ts")]
            f_stats["start_utc"] = _epoch_to_utc_iso(min(f_ts)) if f_ts else None
            f_stats["end_utc"] = _epoch_to_utc_iso(max(f_ts)) if f_ts else None
            folds.append(f_stats)

    return A4BacktestResult(
        config=cfg.to_dict(),
        pre_audit=pre_audit,
        runtime_continuity=continuity or {},
        overall=overall,
        folds=folds,
        sessions=enriched_sessions,
        time_gaps=time_gaps or [],
        gap_events=gap_events,
        equity_curve=curve,
        solvency_events=solvency_events,
    )


def build_svg_equity_chart(curve: list[dict[str, Any]], width: int = 880, height: int = 300) -> str:
    if not curve:
        return "<svg width='880' height='120'><text x='20' y='60' fill='#94a3b8'>No equity curve points</text></svg>"

    max_pts = 400
    if len(curve) <= max_pts:
        sampled = list(enumerate(curve))
    else:
        step = max(1, len(curve) // max_pts)
        kept = set(range(0, len(curve), step))
        kept.add(len(curve) - 1)
        for i, pt in enumerate(curve):
            if pt.get("gap_break"):
                kept.add(i)
        sampled = [(i, curve[i]) for i in sorted(kept)]

    totals = [p["total"] for _, p in sampled]
    liquids = [p["liquid"] for _, p in sampled]
    min_y = min(totals + liquids)
    max_y = max(totals + liquids)
    span_y = (max_y - min_y) if max_y > min_y else 1.0

    pad_l, pad_r, pad_t, pad_b = 68, 22, 30, 38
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
    for idx, p in enumerate(curve):
        if p.get("gap_break"):
            x = round(pad_l + (idx / n_total) * plot_w, 2)
            gap_lines.append(
                f'<line x1="{x}" y1="{pad_t}" x2="{x}" y2="{pad_t + plot_h}" '
                f'stroke="#f43f5e" stroke-width="1" stroke-dasharray="3,3" opacity="0.75">'
                f'<title>Runtime break ({_format_duration(float(p.get("gap_sec", 0.0)))}) at round {html.escape(str(p.get("round_id")))}</title>'
                f'</line>'
            )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}">'
        f'<rect width="{width}" height="{height}" fill="#0f172a" rx="8"/>'
        f'<text x="{pad_l}" y="19" fill="#e2e8f0" font-size="13" font-family="sans-serif">'
        f'Strategy A4 Equity (Total vs. Liquid) | Min: {min_y:.2f} | Max: {max_y:.2f}</text>'
        f'<line x1="{pad_l}" y1="{pad_t}" x2="{pad_l}" y2="{pad_t + plot_h}" stroke="#475569" stroke-width="1"/>'
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{pad_l + plot_w}" y2="{pad_t + plot_h}" stroke="#475569" stroke-width="1"/>'
        f'{"".join(gap_lines)}'
        f'<polyline fill="none" stroke="#38bdf8" stroke-width="2" points="{total_pts}"/>'
        f'<polyline fill="none" stroke="#f59e0b" stroke-width="1.5" stroke-dasharray="4,3" points="{liquid_pts}"/>'
        f'<text x="{pad_l}" y="{height - 12}" fill="#94a3b8" font-size="11" font-family="sans-serif">'
        f'Solid Blue: Total Equity | Dashed Amber: Liquid Balance | Dashed Rose: Runtime Discontinuation ({len(gap_lines)})</text>'
        f"</svg>"
    )


def write_outputs(result: A4BacktestResult, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "backtest_a4_report.json"
    md_path = out_dir / "backtest_a4_report.md"
    html_path = out_dir / "backtest_a4_report.html"

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "config": result.config,
        "pre_audit": result.pre_audit,
        "runtime_continuity": result.runtime_continuity,
        "overall": result.overall,
        "folds": result.folds,
        "sessions": result.sessions,
        "time_gaps": result.time_gaps,
        "gap_events": result.gap_events,
        "solvency_events": result.solvency_events,
        "equity_curve": result.equity_curve,
    }
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    o = result.overall
    pa = result.pre_audit
    rc = result.runtime_continuity
    md_lines = [
        "# Strategy A4 Walk-Forward Backtest & Continuity Report",
        "",
        f"- Config source: `{result.config.get('config_source', 'defaults')}`",
        f"- Target: `{result.config.get('target_mult')}` | Max depth: `{result.config.get('max_depth')}` | Base unit: `{result.config.get('base_unit')}` | Step mult: `{result.config.get('step_multiplier')}` | Gap threshold: `{rc.get('gap_threshold_seconds', 180.0)}s`",
        "",
        "## Pre-Audit Data Quality",
        f"- Source format: `{pa.get('source_format', 'jsonl')}`",
        f"- Raw rows: `{pa['raw_rows']}`",
        f"- Malformed JSONL lines skipped: `{pa.get('malformed_json_lines', 0)}`",
        f"- Exact duplicates removed: `{pa['exact_duplicates_removed']}`",
        f"- Round number duplicates collapsed: `{pa['round_number_duplicates_collapsed']}`",
        f"- Missing / invalid multipliers skipped: `{pa['missing_multiplier_skipped']}` / `{pa.get('invalid_multiplier_skipped', 0)}`",
        f"- Missing / outlier timestamps: `{pa.get('missing_timestamp_count', 0)}` / `{pa['timestamp_outliers_flagged']}`",
        f"- Replayed rounds: `{pa['replayed_rounds']}`",
        "",
        "## Runtime Continuity & Discontinuations",
        f"- Data span (UTC): `{rc.get('data_start_utc') or 'N/A'}` → `{rc.get('data_end_utc') or 'N/A'}`",
        f"- Contiguous sessions: `{rc.get('session_count', 0)}` ({rc.get('time_gap_count', 0)} runtime breaks)",
        f"- Active runtime / Downtime / Wall-clock: `{rc.get('active_runtime_human', '0s')}` / `{rc.get('total_downtime_human', '0s')}` / `{rc.get('total_wall_clock_human', '0s')}` (Uptime: `{rc.get('uptime_pct', 0.0):.2f}%`)",
        f"- Longest outage: `{rc.get('longest_gap_human', '0s')}` | Median active round interval: `{rc.get('median_round_interval_sec', 0.0):.2f}s`",
        f"- Forward round-number skips: `{rc.get('forward_round_number_gaps', 0)}` (`{rc.get('total_missing_round_numbers', 0)}` missing round numbers)",
        f"- Active martingale sequences cleanly reset on breaks: `{o.get('discontinued_sequences', 0)}`",
        "",
        "## Overall Performance & Risk",
        f"- Initial Total: `{o['start_total']:.2f}` (Liquid: `{o['start_liquid']:.2f}`, Vault: `{o['start_vault']:.2f}`)",
        f"- Final Total: `{o['final_total']:.2f}` (Liquid: `{o['final_liquid']:.2f}`, Vault: `{o['final_vault']:.2f}`)",
        f"- Net PnL: `{o['net_pnl']:+.2f}`",
        f"- Max Liquid / Vault / Total Drawdown: `{o['max_liquid_drawdown']:.2f}` / `{o['max_vault_drawdown']:.2f}` / `{o['max_total_drawdown']:.2f}`",
        f"- Bets / Wins / Losses: `{o['bets']}` / `{o['wins']}` / `{o['losses']}` (Win rate: `{o['win_rate']:.2%}`)",
        f"- Ceiling Stops: `{o['ceiling_stops']}` | Discontinued Sequences: `{o.get('discontinued_sequences', 0)}` | Vault Rescues: `{o['vault_rescues']}`",
        f"- Solvency Aborted: `{o['solvency_aborted']}` ({o['abort_reason'] or 'None'})",
    ]
    if result.folds:
        md_lines += [
            "",
            "## Walk-Forward Folds",
            "| Fold | Rounds | Sessions | Gap Breaks | Resets | Net PnL | Max DD | Stops | Aborted |",
            "|---:|---|---:|---:|---:|---:|---:|---:|---|",
        ]
        for f in result.folds:
            md_lines.append(
                f"| {f['fold']} | {f['rounds_range']} | {f.get('session_count', 1)} | {f.get('gap_breaks', 0)} "
                f"| {f.get('discontinued_sequences', 0)} | {f['net_pnl']:+.2f} | {f['max_total_drawdown']:.2f} "
                f"| {f['ceiling_stops']} | {f['solvency_aborted']} |"
            )
    if result.sessions:
        md_lines += [
            "",
            "## Session Breakdown (Continuous Run Windows)",
            "| Session | Start (UTC) | End (UTC) | Rounds | Active | Gap Before | Session PnL | Stops | Resets |",
            "|---:|---|---|---:|---|---|---:|---:|---:|",
        ]
        for sess in result.sessions:
            md_lines.append(
                f"| {sess['session_id']} | {sess.get('start_utc') or 'N/A'} | {sess.get('end_utc') or 'N/A'} "
                f"| {sess.get('replayed_rounds', sess['rounds_count'])} | {sess.get('duration_human', '0s')} "
                f"| {sess.get('gap_before_human', '0s')} | {sess.get('session_pnl', 0.0):+.2f} "
                f"| {sess.get('ceiling_stops', 0)} | {sess.get('discontinued_sequences', 0)} |"
            )
    if result.gap_events:
        md_lines += [
            "",
            "## Runtime Discontinuation Events",
            "| Step | Session | Resume Round | Resume (UTC) | Downtime | Depth Reset | Rescues Reset |",
            "|---:|---:|---:|---|---|---:|---:|",
        ]
        for ge in result.gap_events:
            md_lines.append(
                f"| {ge['step']} | {ge['session_id']} | {ge['round_id']} | {ge.get('ts_utc') or 'N/A'} "
                f"| {ge['downtime_human']} | {ge['depth_reset_from']} | {ge['rescues_reset_from']} |"
            )
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    fold_rows_html = "".join(
        f"<tr><td>{f['fold']}</td><td>{html.escape(f['rounds_range'])}</td><td>{f.get('session_count', 1)}</td>"
        f"<td>{f.get('gap_breaks', 0)}</td><td>{f.get('discontinued_sequences', 0)}</td>"
        f"<td>{f['net_pnl']:+.2f}</td><td>{f['max_total_drawdown']:.2f}</td>"
        f"<td>{f['ceiling_stops']}</td><td>{f['solvency_aborted']}</td></tr>"
        for f in result.folds
    )
    session_rows_html = "".join(
        f"<tr><td>{sess['session_id']}</td><td>{html.escape(str(sess.get('start_utc') or 'N/A'))}</td>"
        f"<td>{html.escape(str(sess.get('end_utc') or 'N/A'))}</td>"
        f"<td>{sess.get('replayed_rounds', sess['rounds_count'])}</td>"
        f"<td>{html.escape(sess.get('duration_human', '0s'))}</td>"
        f"<td>{html.escape(sess.get('gap_before_human', '0s'))}</td>"
        f"<td>{sess.get('session_pnl', 0.0):+.2f}</td>"
        f"<td>{sess.get('ceiling_stops', 0)}</td><td>{sess.get('discontinued_sequences', 0)}</td></tr>"
        for sess in result.sessions
    )

    svg = build_svg_equity_chart(result.equity_curve)
    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>Strategy A4 Executive Report</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; background: #0b1120; color: #e2e8f0; margin: 24px; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; margin: 16px 0; }}
    .card {{ background: #1e293b; padding: 14px; border-radius: 8px; border: 1px solid #334155; }}
    .label {{ font-size: 12px; color: #94a3b8; }}
    .val {{ font-size: 19px; font-weight: 700; margin-top: 4px; }}
    .chart {{ margin: 20px 0; overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; margin: 12px 0 24px; font-size: 13px; }}
    th, td {{ border: 1px solid #334155; padding: 8px 10px; text-align: left; }}
    th {{ background: #1e293b; color: #cbd5e1; }}
  </style>
</head>
<body>
  <h1>Strategy A4 Walk-Forward &amp; Runtime Continuity Report</h1>
  <div class="grid">
    <div class="card"><div class="label">Final Total Equity</div><div class="val">{o['final_total']:.2f}</div></div>
    <div class="card"><div class="label">Net PnL</div><div class="val">{o['net_pnl']:+.2f}</div></div>
    <div class="card"><div class="label">Max Total DD</div><div class="val">{o['max_total_drawdown']:.2f}</div></div>
    <div class="card"><div class="label">Runtime Sessions</div><div class="val">{rc.get('session_count', 0)} ({rc.get('time_gap_count', 0)} breaks)</div></div>
    <div class="card"><div class="label">Active Uptime</div><div class="val">{rc.get('uptime_pct', 0.0):.2f}%</div></div>
    <div class="card"><div class="label">Discontinued Seqs</div><div class="val">{o.get('discontinued_sequences', 0)}</div></div>
  </div>
  <div class="chart">{svg}</div>
  <h2>Walk-Forward Folds</h2>
  <table>
    <thead><tr><th>Fold</th><th>Rounds</th><th>Sessions</th><th>Gap Breaks</th><th>Seq Resets</th><th>Net PnL</th><th>Max DD</th><th>Stops</th><th>Aborted</th></tr></thead>
    <tbody>{fold_rows_html}</tbody>
  </table>
  <h2>Continuous Run Sessions</h2>
  <table>
    <thead><tr><th>#</th><th>Start (UTC)</th><th>End (UTC)</th><th>Rounds</th><th>Active</th><th>Gap Before</th><th>PnL</th><th>Stops</th><th>Seq Resets</th></tr></thead>
    <tbody>{session_rows_html}</tbody>
  </table>
</body>
</html>
"""
    html_path.write_text(html_doc, encoding="utf-8")


def _resolve_default(kind: str) -> Path:
    if kind == "rounds":
        return Path(_default_rounds_path()) if _default_rounds_path else Path("round_data/all_rounds.jsonl")
    return Path(_default_config_path()) if _default_config_path else Path("config_enhanced.yaml")


def main() -> None:
    parser = argparse.ArgumentParser(description="Config-faithful walk-forward backtester and continuity auditor for Strategy A4.")
    parser.add_argument("--rounds", type=Path, default=None, help="Path to rounds JSONL archive or SQLite DB")
    parser.add_argument("--config", type=Path, default=None, help="Path to YAML or JSON config file")
    parser.add_argument("--out-dir", default=Path("reports/a4"), type=Path, help="Output directory")
    parser.add_argument("--gap-seconds", type=float, default=None, help="Offline discontinuity threshold in seconds")
    parser.add_argument("--no-dedup-round", action="store_true", help="Disable round_number deduplication")
    args = parser.parse_args()

    rounds_file = args.rounds or _resolve_default("rounds")
    cfg_file = args.config or _resolve_default("config")

    raw_cfg = load_config_file(cfg_file)
    cfg = A4Config.from_dict(raw_cfg)
    if args.gap_seconds is not None and args.gap_seconds >= 10.0:
        cfg.gap_threshold_seconds = float(args.gap_seconds)
    if args.no_dedup_round:
        cfg.dedup_by_round = False

    raw_rows, load_stats = load_rounds_with_stats(rounds_file)
    cleaned_rows, pre_audit, sessions, time_gaps, continuity = run_pre_audit(raw_rows, cfg, load_stats=load_stats)
    result = run_backtest_a4(cleaned_rows, cfg, pre_audit, sessions=sessions, time_gaps=time_gaps, continuity=continuity)
    write_outputs(result, args.out_dir)
    print(json.dumps({
        "config_source": cfg.config_source,
        "pre_audit": result.pre_audit,
        "runtime_continuity": result.runtime_continuity,
        "overall": result.overall,
    }, indent=2))


if __name__ == "__main__":
    main()