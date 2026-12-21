#!/usr/bin/env python3
"""Stream round JSONL and report schema, timestamp, and numeric-quality issues."""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from runtime_paths import PROJECT_ROOT, rounds_path

try:
    from zoneinfo import ZoneInfo
    _NAIROBI_TZ = ZoneInfo("Africa/Nairobi")
except Exception:
    _NAIROBI_TZ = timezone(timedelta(hours=3))


NUMERIC_FIELDS = (
    "round_number", "crash_multiplier", "round_duration_seconds", "bets_won", "bets_lost",
    "total_bets_placed", "total_win_at_crash_kes", "total_win_peak_kes",
    "player_count_at_crash", "player_count_final", "player_count_peak",
)
TIMESTAMP_FIELDS = ("round_end_time", "timestamp", "round_start_time")


def parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        seconds = float(value) / 1000.0 if abs(float(value)) > 10**11 else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(iso)
        return parsed.replace(tzinfo=_NAIROBI_TZ).astimezone(timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y%m%d_%H%M%S", "%Y%m%d%H%M%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=_NAIROBI_TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def numeric_value(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(str(value).replace(",", "").replace("_", "").strip())
        return parsed if math.isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def analyze(path: Path) -> dict[str, Any]:
    field_presence: Counter[str] = Counter()
    field_types: dict[str, Counter[str]] = {}
    numeric_strings: Counter[str] = Counter()
    invalid_numeric: Counter[str] = Counter()
    missing_numeric: Counter[str] = Counter()
    sentinels: Counter[str] = Counter()
    round_counts: Counter[str] = Counter()
    duplicate_round_samples: list[dict[str, Any]] = []
    event_counts: Counter[tuple[str, str, str]] = Counter()
    duplicate_event_samples: list[dict[str, Any]] = []
    timestamp_counts: Counter[str] = Counter()
    duplicate_rounds = 0
    timestamp_parse: Counter[str] = Counter()
    parseable_ts = 0
    invalid_ts = 0
    non_monotonic_ts = 0
    non_monotonic_samples: list[dict[str, Any]] = []
    round_number_regressions = 0
    round_number_forward_gaps = 0
    total_missing_round_numbers = 0
    round_number_gap_samples: list[dict[str, Any]] = []
    previous_round_number: float | None = None
    first_ts = last_ts = None
    previous_ts = None
    row_count = valid_records = malformed_records = non_object_records = 0
    crash_min = crash_max = None
    crash_below_one = 0

    with path.open("r", encoding="utf-8-sig", errors="replace") as stream:
        for line_no, raw in enumerate(stream, 1):
            if not raw.strip():
                continue
            row_count += 1
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:
                malformed_records += 1
                continue
            if not isinstance(row, dict):
                non_object_records += 1
                continue
            valid_records += 1
            for key, value in row.items():
                field_presence[key] += 1
                field_types.setdefault(key, Counter())[type(value).__name__] += 1

            round_id = row.get("round_number", row.get("round_id"))
            if round_id is not None:
                key = str(round_id)
                round_counts[key] += 1
                if round_counts[key] > 1:
                    duplicate_rounds += 1
                    if len(duplicate_round_samples) < 20:
                        duplicate_round_samples.append({
                            "round_id": key,
                            "timestamp": row.get("timestamp"),
                            "crash_multiplier": row.get("crash_multiplier"),
                        })
                parsed_round_id = numeric_value(round_id)
                if parsed_round_id is not None:
                    if previous_round_number is not None:
                        if parsed_round_id < previous_round_number:
                            round_number_regressions += 1
                        elif parsed_round_id > previous_round_number + 1:
                            missing = int(parsed_round_id - previous_round_number - 1)
                            round_number_forward_gaps += 1
                            total_missing_round_numbers += max(0, missing)
                            if len(round_number_gap_samples) < 20:
                                round_number_gap_samples.append({
                                    "line": line_no,
                                    "previous_round_id": previous_round_number,
                                    "round_id": parsed_round_id,
                                    "missing_count": missing,
                                })
                    previous_round_number = parsed_round_id

            for field in NUMERIC_FIELDS:
                if field not in row or row[field] is None or row[field] == "":
                    missing_numeric[field] += 1
                    continue
                value = row[field]
                if isinstance(value, str):
                    stripped = value.strip()
                    if stripped.lower() in {"na", "n/a", "null", "none", "nan", "-", "unknown"}:
                        sentinels[field] += 1
                        continue
                    numeric_strings[field] += 1
                parsed = numeric_value(value)
                if parsed is None:
                    invalid_numeric[field] += 1
                    continue
                if field == "crash_multiplier":
                    crash_min = parsed if crash_min is None else min(crash_min, parsed)
                    crash_max = parsed if crash_max is None else max(crash_max, parsed)
                    if parsed < 1.0:
                        crash_below_one += 1

            timestamp = None
            timestamp_value = None
            for field in TIMESTAMP_FIELDS:
                if field in row and row[field] not in (None, ""):
                    timestamp_value = row[field]
                    timestamp = parse_timestamp(timestamp_value)
                    timestamp_parse[field] += 1 if timestamp else 0
                    break
            if timestamp is None:
                invalid_ts += 1
            else:
                parseable_ts += 1
                if previous_ts is not None and timestamp < previous_ts:
                    non_monotonic_ts += 1
                    if len(non_monotonic_samples) < 20:
                        non_monotonic_samples.append({
                            "line": line_no,
                            "previous_timestamp": previous_ts.isoformat(),
                            "timestamp": timestamp.isoformat(),
                            "round_id": round_id,
                        })
                previous_ts = timestamp
                first_ts = timestamp if first_ts is None else first_ts
                last_ts = timestamp
                timestamp_counts[timestamp.isoformat()] += 1
            fingerprint = (
                str(round_id or ""),
                timestamp.isoformat() if timestamp else str(timestamp_value or ""),
                str(row.get("crash_multiplier", "")),
            )
            event_counts[fingerprint] += 1
            if event_counts[fingerprint] > 1 and len(duplicate_event_samples) < 20:
                duplicate_event_samples.append({
                    "round_id": fingerprint[0],
                    "timestamp": fingerprint[1],
                    "crash_multiplier": fingerprint[2],
                })

    return {
        "input_file": str(path),
        "size_bytes": path.stat().st_size,
        "non_empty_lines": row_count,
        "valid_object_records": valid_records,
        "malformed_json_lines": malformed_records,
        "non_object_json_records": non_object_records,
        "duplicate_round_ids": duplicate_rounds,
        "duplicate_round_id_samples": duplicate_round_samples,
        "round_number_regressions_in_file_order": round_number_regressions,
        "round_number_forward_gaps": round_number_forward_gaps,
        "total_missing_round_numbers": total_missing_round_numbers,
        "round_number_forward_gap_samples": round_number_gap_samples,
        "exact_round_event_duplicates": sum(count - 1 for count in event_counts.values() if count > 1),
        "exact_round_event_duplicate_samples": duplicate_event_samples,
        "duplicate_timestamps": sum(count - 1 for count in timestamp_counts.values() if count > 1),
        "timestamp_records_parsed": parseable_ts,
        "timestamp_records_invalid_or_missing": invalid_ts,
        "timestamp_parse_by_field": dict(timestamp_parse),
        "non_monotonic_timestamps": non_monotonic_ts,
        "non_monotonic_timestamp_samples": non_monotonic_samples,
        "timestamp_range_utc": {
            "first": first_ts.isoformat() if first_ts else None,
            "last": last_ts.isoformat() if last_ts else None,
        },
        "crash_multiplier": {"min": crash_min, "max": crash_max, "below_1x": crash_below_one},
        "field_presence": dict(sorted(field_presence.items())),
        "field_types": {key: dict(sorted(value.items())) for key, value in sorted(field_types.items())},
        "missing_numeric_fields": dict(sorted(missing_numeric.items())),
        "numeric_string_fields": dict(sorted(numeric_strings.items())),
        "invalid_numeric_fields": dict(sorted(invalid_numeric.items())),
        "recognized_sentinel_values": dict(sorted(sentinels.items())),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=None, help="JSONL rounds file (read-only)")
    parser.add_argument(
        "--output", type=Path,
        default=PROJECT_ROOT / "analysis_report" / "round_data_quality.json",
        help="Summary JSON destination (default: analysis_report/round_data_quality.json)",
    )
    args = parser.parse_args()
    source = (args.input or rounds_path()).expanduser().resolve()
    if not source.is_file():
        parser.error(f"Input JSONL does not exist: {source}")
    report = analyze(source)
    destination = args.output.expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in (
        "input_file", "size_bytes", "valid_object_records", "malformed_json_lines",
        "duplicate_round_ids", "round_number_regressions_in_file_order",
        "round_number_forward_gaps", "total_missing_round_numbers",
        "exact_round_event_duplicates",
        "duplicate_timestamps", "timestamp_records_parsed", "timestamp_records_invalid_or_missing",
        "non_monotonic_timestamps", "numeric_string_fields", "invalid_numeric_fields",
    )}, indent=2, ensure_ascii=False))
    print(f"Report: {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
