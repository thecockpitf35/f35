#!/usr/bin/env python3
"""
analyze_system2.py
------------------
Config-faithful replay and audit engine for System 2 (compounding hunter /
threshold-driven staking over round archives).

Aligns with honest_live_backtest.py semantics:
  - Loads YAML or JSON configs strictly without silent stubbing
  - Emits pre-audit telemetry including round_number deduplication
    (preferring non-empty total_bets_placed and latest ts)
  - Tracks liquid balance, vault balance, total equity, liquid/vault drawdowns,
    and solvency-abort events
  - Generates JSON, Markdown, and HTML executive reports with embedded SVG
    equity charts
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def load_config_file(path: Path) -> dict[str, Any]:
    """Loads a JSON or YAML configuration file without silent stubbing."""
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    raw_text = path.read_text(encoding="utf-8-sig")
    suffix = path.suffix.lower()

    if suffix == ".json":
        data = json.loads(raw_text)
    elif suffix in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "PyYAML is required to load .yaml/.yml config files. "
                "Install pyyaml or pass a .json config."
            ) from exc
        data = yaml.safe_load(raw_text)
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
                try:
                    return float(s)
                except ValueError:
                    try:
                        if s.endswith("Z"):
                            s = s[:-1] + "+00:00"
                        return datetime.fromisoformat(s).timestamp()
                    except ValueError:
                        continue
    return None


def has_populated_bets(record: dict[str, Any], bets_key: str) -> int:
    """Returns 1 when total_bets_placed is non-empty/present, else 0."""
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
    """Ranks duplicate round entries: non-empty bets first, then latest ts, then latest line."""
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
class System2Config:
    initial_liquid: float = 10000.0
    initial_vault: float = 0.0
    base_stake: float = 100.0
    max_stake_fraction: float = 0.25
    target_mult: float = 2.0
    cold_streak_trigger: int = 3
    cold_mult_ceiling: float = 1.95
    vault_sweep_profit_pct: float = 0.20
    vault_rescue_threshold: float = 500.0
    solvency_min_liquid: float = 1.0
    dedup_by_round: bool = True
    bets_key: str = "total_bets_placed"
    ts_keys: tuple[str, ...] = ("ts", "timestamp", "created_at", "time")
    mult_keys: tuple[str, ...] = ("crash_multiplier", "multiplier", "crash", "crash_point", "mult", "outcome")
    round_keys: tuple[str, ...] = ("round_number", "r", "round", "round_id", "id")

    @classmethod
    def from_dict(cls, cfg: dict[str, Any]) -> "System2Config":
        s2 = cfg.get("system2", cfg)
        if not isinstance(s2, dict):
            raise ValueError("Invalid 'system2' configuration section")

        def req_float(key: str, default: float) -> float:
            val = s2.get(key, default)
            fval = float(val)
            if not math.isfinite(fval):
                raise ValueError(f"Non-finite float for system2.{key}: {val}")
            return fval

        def req_int(key: str, default: int) -> int:
            return int(s2.get(key, default))

        return cls(
            initial_liquid=req_float("initial_liquid", 10000.0),
            initial_vault=req_float("initial_vault", 0.0),
            base_stake=req_float("base_stake", 100.0),
            max_stake_fraction=req_float("max_stake_fraction", 0.25),
            target_mult=req_float("target_mult", 2.0),
            cold_streak_trigger=req_int("cold_streak_trigger", 3),
            cold_mult_ceiling=req_float("cold_mult_ceiling", 1.95),
            vault_sweep_profit_pct=req_float("vault_sweep_profit_pct", 0.20),
            vault_rescue_threshold=req_float("vault_rescue_threshold", 500.0),
            solvency_min_liquid=req_float("solvency_min_liquid", 1.0),
            dedup_by_round=bool(s2.get("dedup_by_round", True)),
            bets_key=str(s2.get("bets_key", cls.bets_key)),
            ts_keys=tuple(s2.get("ts_keys", cls.ts_keys)),
            mult_keys=tuple(s2.get("mult_keys", cls.mult_keys)),
            round_keys=tuple(s2.get("round_keys", cls.round_keys)),
        )


@dataclass
class ReplayReport:
    pre_audit: dict[str, Any] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)
    equity_curve: list[dict[str, Any]] = field(default_factory=list)
    solvency_events: list[dict[str, Any]] = field(default_factory=list)


def run_pre_audit(rows: list[dict[str, Any]], cfg: System2Config) -> tuple[list[dict[str, Any]], dict[str, Any]]:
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


def replay_system2(rounds: list[dict[str, Any]], cfg: System2Config, pre_audit: dict[str, Any]) -> ReplayReport:
    liquid = cfg.initial_liquid
    vault = cfg.initial_vault
    peak_liquid = liquid
    peak_vault = vault
    peak_total = liquid + vault

    max_liquid_dd = 0.0
    max_vault_dd = 0.0
    max_total_dd = 0.0

    cold_streak = 0
    bets_placed = 0
    wins = 0
    losses = 0
    vault_rescues = 0
    solvency_aborted = False
    abort_reason: str | None = None

    equity_curve: list[dict[str, Any]] = []
    solvency_events: list[dict[str, Any]] = []

    for idx, row in enumerate(rounds, start=1):
        mult = float(row["_mult"])
        round_id = row.get("_round_id") if row.get("_round_id") is not None else idx

        if liquid < cfg.vault_rescue_threshold and vault > 0:
            needed = min(vault, cfg.vault_rescue_threshold - liquid)
            vault -= needed
            liquid += needed
            vault_rescues += 1

        if liquid < cfg.solvency_min_liquid and vault <= 0:
            solvency_aborted = True
            abort_reason = (
                f"Liquid ({liquid:.2f}) below min ({cfg.solvency_min_liquid:.2f}) "
                f"with empty vault at round {round_id}"
            )
            solvency_events.append({
                "step": idx,
                "round_id": round_id,
                "liquid": round(liquid, 2),
                "vault": round(vault, 2),
                "reason": abort_reason,
            })
            break

        engaged = cold_streak >= cfg.cold_streak_trigger
        if engaged:
            max_allowed = liquid * cfg.max_stake_fraction
            stake = min(liquid, max(0.0, min(cfg.base_stake, max_allowed)))
            if stake > 0:
                bets_placed += 1
                liquid -= stake
                if mult >= cfg.target_mult:
                    payout = stake * cfg.target_mult
                    profit = payout - stake
                    liquid += payout
                    wins += 1
                    cold_streak = 0
                    if profit > 0 and cfg.vault_sweep_profit_pct > 0:
                        sweep = profit * cfg.vault_sweep_profit_pct
                        liquid -= sweep
                        vault += sweep
                else:
                    losses += 1
                    cold_streak += 1

        if mult < cfg.cold_mult_ceiling:
            cold_streak += 1
        else:
            cold_streak = 0

        total_equity = liquid + vault
        peak_liquid = max(peak_liquid, liquid)
        peak_vault = max(peak_vault, vault)
        peak_total = max(peak_total, total_equity)

        liquid_dd = peak_liquid - liquid
        vault_dd = peak_vault - vault
        total_dd = peak_total - total_equity

        max_liquid_dd = max(max_liquid_dd, liquid_dd)
        max_vault_dd = max(max_vault_dd, vault_dd)
        max_total_dd = max(max_total_dd, total_dd)

        equity_curve.append({
            "step": idx,
            "round_id": round_id,
            "liquid": round(liquid, 2),
            "vault": round(vault, 2),
            "total": round(total_equity, 2),
            "liquid_dd": round(liquid_dd, 2),
            "vault_dd": round(vault_dd, 2),
            "total_dd": round(total_dd, 2),
        })

    final_total = liquid + vault
    initial_total = cfg.initial_liquid + cfg.initial_vault
    summary = {
        "initial_liquid": round(cfg.initial_liquid, 2),
        "initial_vault": round(cfg.initial_vault, 2),
        "initial_total": round(initial_total, 2),
        "final_liquid": round(liquid, 2),
        "final_vault": round(vault, 2),
        "final_total": round(final_total, 2),
        "net_pnl": round(final_total - initial_total, 2),
        "max_liquid_drawdown": round(max_liquid_dd, 2),
        "max_vault_drawdown": round(max_vault_dd, 2),
        "max_total_drawdown": round(max_total_dd, 2),
        "bets_placed": bets_placed,
        "wins": wins,
        "losses": losses,
        "win_rate": round((wins / bets_placed), 4) if bets_placed else 0.0,
        "vault_rescues": vault_rescues,
        "solvency_aborted": solvency_aborted,
        "abort_reason": abort_reason,
    }
    return ReplayReport(
        pre_audit=pre_audit,
        summary=summary,
        equity_curve=equity_curve,
        solvency_events=solvency_events,
    )


def build_svg_equity_chart(curve: list[dict[str, Any]], width: int = 860, height: int = 280) -> str:
    if not curve:
        return "<svg width='860' height='120'><text x='20' y='60'>No equity curve points</text></svg>"

    sampled = curve if len(curve) <= 400 else curve[:: max(1, len(curve) // 400)]
    totals = [p["total"] for p in sampled]
    liquids = [p["liquid"] for p in sampled]
    min_y = min(totals + liquids)
    max_y = max(totals + liquids)
    span_y = (max_y - min_y) if max_y > min_y else 1.0

    pad_l, pad_r, pad_t, pad_b = 64, 20, 28, 36
    plot_w = max(10, width - pad_l - pad_r)
    plot_h = max(10, height - pad_t - pad_b)

    def to_xy(idx: int, val: float) -> tuple[float, float]:
        x = pad_l + (idx / max(1, len(sampled) - 1)) * plot_w
        y = pad_t + plot_h - ((val - min_y) / span_y) * plot_h
        return round(x, 2), round(y, 2)

    total_pts = " ".join(f"{x},{y}" for i, p in enumerate(sampled) for x, y in [to_xy(i, p["total"])])
    liquid_pts = " ".join(f"{x},{y}" for i, p in enumerate(sampled) for x, y in [to_xy(i, p["liquid"])])

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}">'
        f'<rect width="{width}" height="{height}" fill="#0f172a" rx="8"/>'
        f'<text x="{pad_l}" y="18" fill="#e2e8f0" font-size="13" font-family="sans-serif">'
        f'System 2 Equity (Total vs. Liquid) | Min: {min_y:.2f} | Max: {max_y:.2f}</text>'
        f'<line x1="{pad_l}" y1="{pad_t}" x2="{pad_l}" y2="{pad_t + plot_h}" stroke="#475569" stroke-width="1"/>'
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{pad_l + plot_w}" y2="{pad_t + plot_h}" stroke="#475569" stroke-width="1"/>'
        f'<polyline fill="none" stroke="#38bdf8" stroke-width="2" points="{total_pts}"/>'
        f'<polyline fill="none" stroke="#f59e0b" stroke-width="1.5" stroke-dasharray="4,3" points="{liquid_pts}"/>'
        f'<text x="{pad_l}" y="{height - 10}" fill="#94a3b8" font-size="11" font-family="sans-serif">'
        f'Solid Blue: Total Equity | Dashed Amber: Liquid Balance</text>'
        f"</svg>"
    )


def write_outputs(report: ReplayReport, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "system2_report.json"
    md_path = out_dir / "system2_report.md"
    html_path = out_dir / "system2_report.html"

    json_payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "pre_audit": report.pre_audit,
        "summary": report.summary,
        "solvency_events": report.solvency_events,
        "equity_curve": report.equity_curve,
    }
    json_path.write_text(json.dumps(json_payload, indent=2), encoding="utf-8")

    s = report.summary
    pa = report.pre_audit
    md_lines = [
        "# System 2 Backtest & Audit Report",
        "",
        "## Pre-Audit Telemetry",
        f"- Raw rows: `{pa['raw_rows']}`",
        f"- Exact duplicates removed: `{pa['exact_duplicates_removed']}`",
        f"- Round number duplicates collapsed: `{pa['round_number_duplicates_collapsed']}`",
        f"- Missing multiplier skipped: `{pa['missing_multiplier_skipped']}`",
        f"- Timestamp outliers flagged: `{pa['timestamp_outliers_flagged']}`",
        f"- Negative dt in raw order: `{pa['negative_dt_in_raw_order']}`",
        f"- Replayed rounds: `{pa['replayed_rounds']}`",
        "",
        "## Performance & Risk Summary",
        f"- Initial Total: `{s['initial_total']:.2f}` (Liquid: `{s['initial_liquid']:.2f}`, Vault: `{s['initial_vault']:.2f}`)",
        f"- Final Total: `{s['final_total']:.2f}` (Liquid: `{s['final_liquid']:.2f}`, Vault: `{s['final_vault']:.2f}`)",
        f"- Net PnL: `{s['net_pnl']:.2f}`",
        f"- Max Liquid Drawdown: `{s['max_liquid_drawdown']:.2f}`",
        f"- Max Vault Drawdown: `{s['max_vault_drawdown']:.2f}`",
        f"- Max Total Drawdown: `{s['max_total_drawdown']:.2f}`",
        f"- Bets / Wins / Losses: `{s['bets_placed']}` / `{s['wins']}` / `{s['losses']}` (Win rate: `{s['win_rate']:.2%}`)",
        f"- Vault Rescues: `{s['vault_rescues']}`",
        f"- Solvency Aborted: `{s['solvency_aborted']}` ({s['abort_reason'] or 'None'})",
    ]
    md_path.write_text("\n".join(md_lines), encoding="utf-8")

    svg = build_svg_equity_chart(report.equity_curve)
    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>System 2 Executive Report</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; background: #0b1120; color: #e2e8f0; margin: 24px; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; margin: 16px 0; }}
    .card {{ background: #1e293b; padding: 14px; border-radius: 8px; border: 1px solid #334155; }}
    .label {{ font-size: 12px; color: #94a3b8; }}
    .val {{ font-size: 20px; font-weight: 700; margin-top: 4px; }}
    .chart {{ margin: 20px 0; }}
  </style>
</head>
<body>
  <h1>System 2 Executive Backtest Report</h1>
  <div class="grid">
    <div class="card"><div class="label">Final Total Equity</div><div class="val">{s['final_total']:.2f}</div></div>
    <div class="card"><div class="label">Net PnL</div><div class="val">{s['net_pnl']:.2f}</div></div>
    <div class="card"><div class="label">Max Liquid DD</div><div class="val">{s['max_liquid_drawdown']:.2f}</div></div>
    <div class="card"><div class="label">Max Vault DD</div><div class="val">{s['max_vault_drawdown']:.2f}</div></div>
    <div class="card"><div class="label">Solvency Aborted</div><div class="val">{s['solvency_aborted']}</div></div>
  </div>
  <div class="chart">{svg}</div>
</body>
</html>
"""
    html_path.write_text(html_doc, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Config-faithful replay and audit for System 2.")
    parser.add_argument("--rounds", required=True, type=Path, help="Path to rounds JSONL archive")
    parser.add_argument("--config", required=True, type=Path, help="Path to YAML or JSON config file")
    parser.add_argument("--out-dir", default=Path("reports/system2"), type=Path, help="Output directory")
    parser.add_argument("--no-dedup-round", action="store_true", help="Disable round_number deduplication")
    args = parser.parse_args()

    raw_cfg = load_config_file(args.config)
    cfg = System2Config.from_dict(raw_cfg)
    if args.no_dedup_round:
        cfg.dedup_by_round = False
    raw_rows = load_rounds(args.rounds)
    cleaned_rows, pre_audit = run_pre_audit(raw_rows, cfg)
    report = replay_system2(cleaned_rows, cfg, pre_audit)
    write_outputs(report, args.out_dir)
    print(json.dumps({"pre_audit": report.pre_audit, "summary": report.summary}, indent=2))


if __name__ == "__main__":
    main()