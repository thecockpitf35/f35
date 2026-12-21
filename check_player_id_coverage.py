#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Quick diagnostic: is player_id present in bets_list_sample?

Usage:
  python check_player_id_coverage.py
  python check_player_id_coverage.py --data round_data/all_rounds.jsonl --tail 5000
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def discover(path: str | None) -> Path:
    if path:
        p = Path(path)
        if p.exists():
            return p
        raise SystemExit(f"Not found: {p}")
    candidates = [
        Path("round_data/all_rounds.jsonl"),
        Path("round_data/rounds.jsonl"),
        Path("all_rounds.jsonl"),
    ]
    for c in candidates:
        if c.exists() and c.stat().st_size > 0:
            return c
    raise SystemExit("No round_data/all_rounds.jsonl found — pass --data PATH")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=None)
    ap.add_argument("--tail", type=int, default=3000, help="Only scan last N lines (0 = all)")
    ap.add_argument("--min-stake", type=float, default=0.0, help="Only count bets >= this")
    args = ap.parse_args()

    path = discover(args.data)
    print(f"File: {path.resolve()} ({path.stat().st_size:,} bytes)")

    # Efficient tail read
    lines: list[str]
    if args.tail and args.tail > 0:
        # read last ~tail lines without loading entire multi-GB file into complex structures
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            block = 1024 * 256
            data = b""
            while size > 0 and data.count(b"\n") <= args.tail:
                step = min(block, size)
                size -= step
                f.seek(size)
                data = f.read(step) + data
            text = data.decode("utf-8-sig", errors="replace")
            lines = [ln for ln in text.splitlines() if ln.strip()][-args.tail :]
    else:
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()

    n_rounds = 0
    n_with_sample = 0
    n_bets = 0
    n_with_pid = 0
    n_pid_nonempty = 0
    n_whale = 0
    n_whale_with_pid = 0
    sample_with: list[dict] = []
    sample_without: list[dict] = []
    keys_seen: set[str] = set()

    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            o = json.loads(ln)
        except Exception:
            continue
        n_rounds += 1
        sample = o.get("bets_list_sample") or o.get("bets_list") or []
        if not isinstance(sample, list) or not sample:
            continue
        n_with_sample += 1
        for b in sample:
            if not isinstance(b, dict):
                continue
            keys_seen.update(b.keys())
            stake = float(b.get("bet") or b.get("stake") or 0)
            if stake < args.min_stake:
                continue
            n_bets += 1
            has_key = "player_id" in b or "player" in b or "username" in b
            pid = b.get("player_id") or b.get("player") or b.get("username") or b.get("name")
            nonempty = isinstance(pid, str) and bool(pid.strip())
            if has_key:
                n_with_pid += 1
            if nonempty:
                n_pid_nonempty += 1
            if stake >= 30000:
                n_whale += 1
                if nonempty:
                    n_whale_with_pid += 1
            # keep a few examples
            if nonempty and len(sample_with) < 5:
                sample_with.append(
                    {
                        "round": o.get("round_number"),
                        "ts": o.get("timestamp") or o.get("round_end_time"),
                        "bet": stake,
                        "player_id": pid,
                        "cashout_mult": b.get("cashout_mult"),
                        "keys": sorted(b.keys()),
                    }
                )
            if not nonempty and len(sample_without) < 3:
                sample_without.append(
                    {
                        "round": o.get("round_number"),
                        "ts": o.get("timestamp") or o.get("round_end_time"),
                        "bet": stake,
                        "keys": sorted(b.keys()),
                        "raw": {k: b.get(k) for k in list(b.keys())[:6]},
                    }
                )

    def pct(a, b):
        return round(100.0 * a / b, 2) if b else 0.0

    print(f"Scanned rounds:          {n_rounds}")
    print(f"Rounds with bet sample:  {n_with_sample}")
    print(f"Bets counted:            {n_bets}  (min_stake={args.min_stake})")
    print(f"Bet object keys seen:    {sorted(keys_seen)}")
    print(f"Rows with player_id key: {n_with_pid}  ({pct(n_with_pid, n_bets)}%)")
    print(f"Rows with non-empty id:  {n_pid_nonempty}  ({pct(n_pid_nonempty, n_bets)}%)")
    print(f"Whale bets (>=30k):      {n_whale}")
    print(f"Whale bets with id:      {n_whale_with_pid}  ({pct(n_whale_with_pid, n_whale)}%)")
    print()
    if n_pid_nonempty == 0:
        print("RESULT: player_id is NOT being saved (0 non-empty).")
        print("  -> Scraper patch not deployed, wrong frame selectors, or only old history scanned.")
        print("  -> Re-run with --tail 500 after bot has played new rounds post-patch.")
    else:
        print("RESULT: player_id IS present in newer samples.")
    print()
    print("--- examples WITH player_id ---")
    for s in sample_with:
        print(s)
    print("--- examples WITHOUT player_id ---")
    for s in sample_without:
        print(s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
