"""Usage: python check_20x_and_latency.py round_data/all_rounds.jsonl
Is the 20x spacing more regular than chance?  Read-only."""
import json
import math
import statistics as st
import sys
from datetime import datetime, timedelta, timezone
from typing import List, Optional

try:
    from zoneinfo import ZoneInfo
    _NAIROBI_TZ = ZoneInfo("Africa/Nairobi")
except Exception:
    _NAIROBI_TZ = timezone(timedelta(hours=3))


def _parse_utc_epoch(rec: dict) -> Optional[float]:
    raw_end = str(rec.get("round_end_time") or "").strip()
    raw_legacy = str(rec.get("timestamp") or "").strip()
    raw = raw_end or raw_legacy
    if not raw:
        return None
    dt: Optional[datetime] = None
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(iso)
    except ValueError:
        try:
            dt = datetime.strptime(raw, "%Y%m%d_%H%M%S")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc if raw_end else _NAIROBI_TZ)
    return dt.astimezone(timezone.utc).timestamp()


def report(mults: List[float], epochs: Optional[List[float]] = None) -> None:
    if not mults:
        print("No valid rounds found.")
        return
    hits = [i for i, m in enumerate(mults) if m >= 20.0]
    gaps = [b - a for a, b in zip(hits, hits[1:])]
    if len(gaps) < 30:
        print(f"Not enough 20x+ rounds to judge (rounds={len(mults)}, 20x+={len(hits)}, gaps={len(gaps)}).")
        return
    p = len(hits) / len(mults)
    mean = st.mean(gaps)
    print(f"rounds={len(mults)} 20x+={len(hits)} rate={p:.4f} mean_gap={mean:.1f} median={st.median(gaps)}")
    # Independent rounds give geometric gaps: stdev/mean = sqrt(1-p)
    obs_cv = (st.pstdev(gaps) / mean) if mean > 0 else 0.0
    print(f"gap spread: observed {obs_cv:.3f}, chance {(1.0 - p) ** 0.5:.3f}")
    for k in (5, 10, 20, 40, 60):
        obs = sum(g <= k for g in gaps) / len(gaps)
        chance = 1.0 - (1.0 - p) ** k
        print(f"  gap<={k:>2}: observed {obs:.3f}  chance {chance:.3f}")
    if epochs and len(epochs) >= 2:
        dts = [b - a for a, b in zip(epochs, epochs[1:]) if 0.0 < (b - a) <= 180.0]
        if dts:
            dts_sorted = sorted(dts)
            p95 = dts_sorted[min(len(dts_sorted) - 1, int(0.95 * len(dts_sorted)))]
            print(
                f"round cadence (<=180s): n={len(dts)} median={st.median(dts):.1f}s "
                f"p95={p95:.1f}s max={max(dts):.1f}s"
            )


def load_rounds(path: str) -> tuple[List[float], List[float]]:
    mults: List[float] = []
    epochs: List[float] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
                if not isinstance(rec, dict):
                    continue
                val = float(rec["crash_multiplier"])
                if not math.isfinite(val) or val <= 0.0:
                    continue
                mults.append(val)
                ep = _parse_utc_epoch(rec)
                if ep is not None:
                    epochs.append(ep)
            except (ValueError, KeyError, TypeError):
                pass
    return mults, epochs


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python check_20x_and_latency.py round_data/all_rounds.jsonl", file=sys.stderr)
        sys.exit(2)
    mults_out, epochs_out = load_rounds(sys.argv[1])
    report(mults_out, epochs_out)
