#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(0, root)]
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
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
            stack.append((indent + 2, child))
        else:
            if val.startswith("[") and val.endswith("]"):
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


def parse_mult(record: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        if k in record and record[k] is not None:
            try:
                val = float(record[k])
                if math.isfinite(val) and val > 0:
                    return val
            except (TypeError, ValueError):
                continue
    return None


def parse_ts(record: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        if k in record and record[k] is not None:
            v = record[k]
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                f = float(v)
                if not math.isfinite(f):
                    return None
                if abs(f) >= 1e17:
                    return f / 1e9
                if abs(f) >= 1e14:
                    return f / 1e6
                if abs(f) >= 1e11:
                    return f / 1e3
                return f
            if isinstance(v, str):
                s = v.strip()
                if not s:
                    continue
                for fmt in ("%Y%m%d_%H%M%S", "%Y%m%dT%H%M%S", "%Y%m%d_%H%M%S_%f"):
                    try:
                        return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc).timestamp()
                    except ValueError:
                        continue
                try:
                    if s.endswith("Z"):
                        s = s[:-1] + "+00:00"
                    return datetime.fromisoformat(s).timestamp()
                except ValueError:
                    pass
                if "_" not in s:
                    try:
                        f = float(s)
                        if math.isfinite(f):
                            if abs(f) >= 1e17:
                                return f / 1e9
                            if abs(f) >= 1e14:
                                return f / 1e6
                            if abs(f) >= 1e11:
                                return f / 1e3
                            return f
                    except ValueError:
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


def round_dedup_rank(record: dict[str, Any], bets_key: str) -> tuple[int, float, int]:
    return (
        has_populated_bets(record, bets_key),
        float(record["_ts"]),
        int(record.get("_line_no", 0)),
    )


def record_digest(record: dict[str, Any]) -> str:
    payload = {k: v for k, v in record.items() if not k.startswith("_")}
    encoded = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def load_rounds(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"Rounds archive not found: {path}")
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig", errors="replace") as f:
        for line_no, raw_line in enumerate(f, start=1):
            s = raw_line.replace("\x00", "").strip()
            if not s:
                continue
            obj = json.loads(s)
            if not isinstance(obj, dict):
                raise ValueError(f"Expected JSON object on line {line_no} of {path}")
            obj["_line_no"] = line_no
            rows.append(obj)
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
    dedup_by_round: bool = True
    bets_key: str = "total_bets_placed"
    ts_keys: tuple[str, ...] = ("ts", "timestamp", "created_at", "time")
    mult_keys: tuple[str, ...] = ("crash_multiplier", "multiplier", "crash", "crash_point", "mult", "outcome")
    round_keys: tuple[str, ...] = ("round_number", "r", "round", "round_id", "id")

    @classmethod
    def from_dict(cls, cfg: dict[str, Any]) -> "A4Config":
        section = cfg.get("a4")
        if not isinstance(section, dict):
            section = cfg.get("a3")
        if not isinstance(section, dict):
            section = cfg

        def req_float(key: str, default: float) -> float:
            val = section.get(key, default)
            fval = float(val)
            if not math.isfinite(fval):
                raise ValueError(f"Non-finite float for config.{key}: {val}")
            return fval

        def req_int(key: str, default: int) -> int:
            return int(section.get(key, default))

        cra = cfg.get("capital_risk_authority") if isinstance(cfg.get("capital_risk_authority"), dict) else {}
        default_dd_pct = float(cra.get("freeze_drawdown", 0.45))

        return cls(
            initial_liquid=req_float("initial_liquid", 10000.0),
            initial_vault=req_float("initial_vault", 2000.0),
            base_unit=req_float("base_unit", 50.0),
            step_multiplier=req_float("step_multiplier", 1.5),
            max_depth=max(1, req_int("max_depth", 5)),
            target_mult=req_float("target_mult", 1.85),
            walk_forward_folds=max(1, req_int("walk_forward_folds", 5)),
            vault_lock_ratio=req_float("vault_lock_ratio", 0.15),
            vault_rescue_floor=req_float("vault_rescue_floor", 250.0),
            vault_reserve_floor=max(0.0, req_float("vault_reserve_floor", 1000.0)),
            max_rescues_per_streak=max(0, req_int("max_rescues_per_streak", 2)),
            max_total_drawdown_pct=min(1.0, max(0.0, req_float("max_total_drawdown_pct", default_dd_pct))),
            solvency_min_liquid=req_float("solvency_min_liquid", 1.0),
            dedup_by_round=bool(section.get("dedup_by_round", True)),
            bets_key=str(section.get("bets_key", cls.bets_key)),
            ts_keys=tuple(section.get("ts_keys", cls.ts_keys)),
            mult_keys=tuple(section.get("mult_keys", cls.mult_keys)),
            round_keys=tuple(section.get("round_keys", cls.round_keys)),
        )


@dataclass
class A4BacktestResult:
    pre_audit: dict[str, Any] = field(default_factory=dict)
    overall: dict[str, Any] = field(default_factory=dict)
    folds: list[dict[str, Any]] = field(default_factory=list)
    equity_curve: list[dict[str, Any]] = field(default_factory=list)
    solvency_events: list[dict[str, Any]] = field(default_factory=list)


def run_pre_audit(rows: list[dict[str, Any]], cfg: A4Config) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw_count = len(rows)
    seen_hashes: set[str] = set()
    exact_dups = 0
    neg_dt_count = 0
    zero_dt_count = 0
    outlier_ts_count = 0
    missing_mult_count = 0
    prev_ts: float | None = None
    enriched_list: list[dict[str, Any]] = []

    for row in rows:
        h = record_digest(row)
        if h in seen_hashes:
            exact_dups += 1
            continue
        seen_hashes.add(h)
        ts = parse_ts(row, cfg.ts_keys)
        mult = parse_mult(row, cfg.mult_keys)
        if mult is None:
            missing_mult_count += 1
            continue
        if ts is not None:
            if ts < 0 or ts > 4_102_444_800:
                outlier_ts_count += 1
            if prev_ts is not None:
                dt = ts - prev_ts
                if dt < 0:
                    neg_dt_count += 1
                elif dt == 0:
                    zero_dt_count += 1
            prev_ts = ts
        round_id = next((row[k] for k in cfg.round_keys if k in row and row[k] is not None), None)
        enriched = dict(row)
        enriched["_ts"] = ts if ts is not None else float(row["_line_no"])
        enriched["_mult"] = mult
        enriched["_round_id"] = round_id
        enriched_list.append(enriched)

    round_dups_collapsed = 0
    if cfg.dedup_by_round:
        by_round: dict[Any, dict[str, Any]] = {}
        unkeyed: list[dict[str, Any]] = []
        for item in enriched_list:
            rk = item["_round_id"]
            if rk is None:
                unkeyed.append(item)
                continue
            if rk not in by_round:
                by_round[rk] = item
            else:
                round_dups_collapsed += 1
                if round_dedup_rank(item, cfg.bets_key) > round_dedup_rank(by_round[rk], cfg.bets_key):
                    by_round[rk] = item
        cleaned = list(by_round.values()) + unkeyed
    else:
        cleaned = enriched_list

    cleaned.sort(key=lambda r: (r["_ts"], r["_line_no"]))
    pre_audit = {
        "raw_rows": raw_count,
        "exact_duplicates_removed": exact_dups,
        "missing_multiplier_skipped": missing_mult_count,
        "timestamp_outliers_flagged": outlier_ts_count,
        "negative_dt_in_raw_order": neg_dt_count,
        "zero_dt_in_raw_order": zero_dt_count,
        "dedup_by_round": cfg.dedup_by_round,
        "round_number_duplicates_collapsed": round_dups_collapsed,
        "replayed_rounds": len(cleaned),
    }
    return cleaned, pre_audit


def simulate_segment(
    rounds: list[dict[str, Any]],
    cfg: A4Config,
    start_liquid: float,
    start_vault: float,
    global_step_offset: int = 0,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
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

    def record_abort(step_num: int, round_id: Any, kind: str, reason: str) -> None:
        nonlocal solvency_aborted, abort_type, abort_reason
        solvency_aborted = True
        abort_type = kind
        abort_reason = reason
        solvency_events.append({
            "step": step_num,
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

        # 1. Hard peak-to-trough total-equity stop-loss before any rescue or new stake
        current_total = liquid + vault
        if peak_total > 0 and cfg.max_total_drawdown_pct > 0:
            dd_pct = (peak_total - current_total) / peak_total
            if dd_pct >= cfg.max_total_drawdown_pct:
                record_abort(
                    step_num,
                    round_id,
                    "STOP_LOSS_DRAWDOWN",
                    (
                        f"Drawdown abort at round {round_id}: "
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

        # 3. Solvency check: abort if liquid is exhausted and no distributable rescue remains
        if liquid < cfg.solvency_min_liquid:
            available_vault = max(0.0, vault - cfg.vault_reserve_floor)
            if available_vault <= 0.0 or (
                cfg.max_rescues_per_streak > 0 and rescues_in_streak >= cfg.max_rescues_per_streak
            ):
                reason_tag = "reserve_protected" if available_vault <= 0.0 else "streak_rescue_cap"
                record_abort(
                    step_num,
                    round_id,
                    "SOLVENCY_LIQUID_DEPLETED",
                    (
                        f"Solvency abort at round {round_id} ({reason_tag}): "
                        f"liquid={liquid:.2f}, vault={vault:.2f} (reserve_floor={cfg.vault_reserve_floor:.2f})"
                    ),
                )
                break

        # 4. Stake sizing and settlement
        stake = min(liquid, cfg.base_unit * (cfg.step_multiplier ** depth))
        if stake > 0:
            bets += 1
            liquid -= stake
            if mult >= cfg.target_mult:
                payout = stake * cfg.target_mult
                profit = payout - stake
                liquid += payout
                wins += 1
                depth = 0
                rescues_in_streak = 0
                if profit > 0 and cfg.vault_lock_ratio > 0:
                    locked = profit * cfg.vault_lock_ratio
                    liquid -= locked
                    vault += locked
            else:
                losses += 1
                depth += 1
                if depth >= cfg.max_depth:
                    ceiling_stops += 1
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

        curve.append({
            "step": step_num,
            "round_id": round_id,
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
        "ceiling_stops": ceiling_stops,
        "vault_rescues": vault_rescues,
        "blocked_rescues_reserve": blocked_rescues_reserve,
        "blocked_rescues_cap": blocked_rescues_cap,
        "solvency_aborted": solvency_aborted,
        "abort_type": abort_type,
        "abort_reason": abort_reason,
    }
    return stats, curve, solvency_events


def run_backtest_a4(rounds: list[dict[str, Any]], cfg: A4Config, pre_audit: dict[str, Any]) -> A4BacktestResult:
    overall, curve, solvency_events = simulate_segment(
        rounds=rounds,
        cfg=cfg,
        start_liquid=cfg.initial_liquid,
        start_vault=cfg.initial_vault,
        global_step_offset=0,
    )
    folds: list[dict[str, Any]] = []
    n = len(rounds)
    if n > 0:
        fold_size = max(1, n // cfg.walk_forward_folds)
        for f_idx in range(cfg.walk_forward_folds):
            lo = f_idx * fold_size
            hi = n if f_idx == cfg.walk_forward_folds - 1 else min(n, (f_idx + 1) * fold_size)
            if lo >= n:
                break
            f_stats, _, _ = simulate_segment(
                rounds=rounds[lo:hi],
                cfg=cfg,
                start_liquid=cfg.initial_liquid,
                start_vault=cfg.initial_vault,
                global_step_offset=lo,
            )
            f_stats["fold"] = f_idx + 1
            f_stats["rounds_range"] = f"{lo + 1}..{hi}"
            folds.append(f_stats)
    return A4BacktestResult(
        pre_audit=pre_audit,
        overall=overall,
        folds=folds,
        equity_curve=curve,
        solvency_events=solvency_events,
    )


def write_outputs(result: A4BacktestResult, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "backtest_a4_report.json"
    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "pre_audit": result.pre_audit,
        "overall": result.overall,
        "folds": result.folds,
        "solvency_events": result.solvency_events,
        "equity_curve": result.equity_curve,
    }
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Config-faithful walk-forward backtester for Strategy A4.")
    parser.add_argument("--rounds", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--out-dir", default=Path("reports/a4"), type=Path)
    parser.add_argument("--no-dedup-round", action="store_true")
    args = parser.parse_args()

    raw_cfg = load_config_file(args.config)
    cfg = A4Config.from_dict(raw_cfg)
    if args.no_dedup_round:
        cfg.dedup_by_round = False
    raw_rows = load_rounds(args.rounds)
    cleaned_rows, pre_audit = run_pre_audit(raw_rows, cfg)
    result = run_backtest_a4(cleaned_rows, cfg, pre_audit)
    write_outputs(result, args.out_dir)
    print(json.dumps({"pre_audit": result.pre_audit, "overall": result.overall}, indent=2))


if __name__ == "__main__":
    main()