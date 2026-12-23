"""Causal, file-order evaluation of cold-streak T/M entry candidates.

This is a descriptive replay tool. It does not infer an edge from overlapping
signals and does not modify the live strategy or its configuration.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Iterator


def iter_events(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    """Yield valid rows in source order; drop only exact event duplicates."""
    seen: set[tuple[Any, ...]] = set()
    with path.open("r", encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            try:
                crash = float(record.get("crash_multiplier"))
            except (TypeError, ValueError):
                continue
            if crash <= 0:
                continue
            identity = (
                record.get("round_number"),
                record.get("timestamp"),
                crash,
            )
            if identity in seen:
                continue
            seen.add(identity)
            yield line_number, {"crash": crash, "identity": identity}


def evaluate(crashes: list[float], target: float, t_values: list[int], m_values: list[int]) -> dict[str, Any]:
    cold_streaks: list[tuple[int, int]] = []
    run_start = None
    for i, crash in enumerate(crashes):
        if crash < target:
            if run_start is None:
                run_start = i
        elif run_start is not None:
            cold_streaks.append((run_start, i - run_start))
            run_start = None
    if run_start is not None:
        cold_streaks.append((run_start, len(crashes) - run_start))

    output = []
    for t in t_values:
        for m in m_values:
            signals = wins = expired = censored = 0
            opportunities = 0
            sequence_pnl = 0.0
            for start, length in cold_streaks:
                if length < t:
                    continue
                trigger = start + t
                if trigger >= len(crashes):
                    censored += 1
                    continue
                signals += 1
                end = min(len(crashes), trigger + m)
                outcomes = crashes[trigger:end]
                recovery_index = next((i for i, value in enumerate(outcomes) if value >= target), None)
                if recovery_index is not None:
                    wins += 1
                    attempts = recovery_index + 1
                    opportunities += attempts
                    sequence_pnl += (target - 1.0) - recovery_index
                elif end - trigger < m:
                    censored += 1
                    opportunities += len(outcomes)
                    sequence_pnl -= len(outcomes)
                else:
                    expired += 1
                    opportunities += m
                    sequence_pnl -= m
            output.append({
                "T": t,
                "M": m,
                "signals": signals,
                "recovered_within_M": wins,
                "expired_without_recovery": expired,
                "right_censored_at_file_end": censored,
                "signal_recovery_rate": round(wins / signals, 6) if signals else None,
                "unconditional_round_hit_rate": round(sum(c >= target for c in crashes) / len(crashes), 6) if crashes else None,
                "flat_stake_sequence_pnl_per_trigger": round(sequence_pnl / signals, 6) if signals else None,
                "flat_stake_pnl_total_per_unit_stake": round(sequence_pnl, 4),
                "flat_stake_attempts_per_trigger": round(opportunities / signals, 6) if signals else None,
                "unconditional_flat_stake_pnl_per_bet": round((sum(c >= target for c in crashes) / len(crashes)) * (target - 1.0) - (1 - sum(c >= target for c in crashes) / len(crashes)), 6) if crashes else None,
                "causal_note": "One signal per completed cold streak; bet flat 1 unit on each of the next M source-order rounds until the first >= target result. PnL excludes fees, stake ladder, slippage, dependence and bankroll constraints; the right-censored last sequence includes only observed attempts.",
            })
    return {"target_multiplier": target, "valid_unique_events": len(crashes), "candidate_results": output}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="Rounds JSONL file")
    parser.add_argument("--output", type=Path, required=True, help="Output JSON report")
    parser.add_argument("--target", type=float, default=2.0)
    parser.add_argument("--t", default="3,4,5,6,7")
    parser.add_argument("--m", default="6,8,10,11,12")
    args = parser.parse_args()
    crashes = [event["crash"] for _, event in iter_events(args.input)]
    report = {
        "diagnostic_only": True,
        "not_for_promotion": True,
        "excludes": ["stake_ladder", "bankroll", "compounding", "settlement", "fees", "slippage"],
        "validation_note": "Descriptive screening only. Validate shortlisted T/M candidates via full event-driven replay with authoritative settlement ledger before promotion.",
        "source": str(args.input.resolve()),
        "source_order_preserved": True,
        "exact_duplicate_identity": ["round_number", "timestamp", "crash_multiplier"],
        "result": evaluate(crashes, args.target, [int(x) for x in args.t.split(",")], [int(x) for x in args.m.split(",")]),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"[DIAGNOSTIC ONLY] Analyzed {len(crashes):,} unique events; wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
