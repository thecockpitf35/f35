"""Merge round-history JSONL sources into one chronological, append-ready file.

Source files are read-only. Records are staged in a temporary SQLite database,
deduplicated by second-resolution event time plus crash multiplier, and written
atomically with unique chronological round numbers for the app's SQLite key.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from zoneinfo import ZoneInfo
    _NAIROBI_TZ = ZoneInfo("Africa/Nairobi")
except Exception:
    _NAIROBI_TZ = timezone(timedelta(hours=3))


DEFAULT_DESTINATION = Path(__file__).resolve().parent / "round_data" / "all_rounds.jsonl"


def parse_timestamp(record: dict[str, Any]) -> datetime | None:
    for field in ("round_end_time", "timestamp", "round_start_time"):
        raw = record.get(field)
        if raw is None or str(raw).strip() == "":
            continue
        value = str(raw).strip()
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
            for fmt in ("%Y%m%d_%H%M%S", "%Y%m%dT%H%M%S", "%Y%m%d%H%M%S"):
                try:
                    parsed = datetime.strptime(value, fmt)
                    break
                except ValueError:
                    pass
        if parsed is None:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_NAIROBI_TZ)
        return parsed.astimezone(timezone.utc)
    return None


def event_identity(record: dict[str, Any], event_time: datetime, crash: float) -> str:
    # Use whole seconds because the legacy files only recorded second precision.
    # Keep multiplier precision to three decimals to normalize serialization noise.
    payload = f"{int(event_time.timestamp())}|{crash:.3f}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def richness(record: dict[str, Any]) -> int:
    score = 0
    for key, value in record.items():
        if value is None or value == "" or value == [] or value == {}:
            continue
        score += 1
        if isinstance(value, list):
            score += min(len(value), 100)
    return score


def clean_json_values(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: clean_json_values(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean_json_values(item) for item in value]
    return value


def inspect_and_stage(sources: list[Path], db: sqlite3.Connection) -> dict[str, Any]:
    stats: list[dict[str, Any]] = []
    fields: Counter[str] = Counter()
    db.execute("CREATE TABLE events (event_key TEXT PRIMARY KEY, epoch REAL NOT NULL, tie_key TEXT NOT NULL, record_json TEXT NOT NULL, quality INTEGER NOT NULL, source_rank INTEGER NOT NULL, source_line INTEGER NOT NULL)")
    db.execute("CREATE TABLE rejects (source TEXT NOT NULL, line_no INTEGER NOT NULL, reason TEXT NOT NULL, raw_line TEXT NOT NULL)")

    for rank, source in enumerate(sources):
        source_stat: Counter[str] = Counter()
        if not source.is_file():
            raise FileNotFoundError(f"Source round file not found: {source}")
        with source.open("r", encoding="utf-8-sig") as stream:
            for line_no, raw in enumerate(stream, 1):
                source_stat["lines"] += 1
                if not raw.strip():
                    source_stat["blank_lines"] += 1
                    continue
                try:
                    record = json.loads(raw)
                except json.JSONDecodeError:
                    source_stat["malformed_json"] += 1
                    db.execute("INSERT INTO rejects VALUES (?, ?, ?, ?)", (str(source), line_no, "malformed_json", raw.rstrip("\r\n")))
                    continue
                if not isinstance(record, dict):
                    source_stat["non_object_json"] += 1
                    db.execute("INSERT INTO rejects VALUES (?, ?, ?, ?)", (str(source), line_no, "non_object_json", raw.rstrip("\r\n")))
                    continue
                fields.update(record.keys())
                try:
                    crash = float(record.get("crash_multiplier"))
                    if not (crash >= 1.0 and crash < float("inf")):
                        raise ValueError
                except (TypeError, ValueError):
                    source_stat["invalid_multiplier"] += 1
                    db.execute("INSERT INTO rejects VALUES (?, ?, ?, ?)", (str(source), line_no, "invalid_multiplier", raw.rstrip("\r\n")))
                    continue
                parsed = parse_timestamp(record)
                if parsed is None:
                    source_stat["invalid_timestamp"] += 1
                    db.execute("INSERT INTO rejects VALUES (?, ?, ?, ?)", (str(source), line_no, "invalid_timestamp", raw.rstrip("\r\n")))
                    continue

                source_stat["valid_records"] += 1
                key = event_identity(record, parsed, crash)
                existing = db.execute("SELECT quality, source_rank FROM events WHERE event_key=?", (key,)).fetchone()
                record = clean_json_values(record)
                serialized = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                score = richness(record)
                tie_key = f"{rank:04d}:{line_no:012d}"
                if existing is None:
                    db.execute(
                        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (key, parsed.timestamp(), tie_key, serialized, score, rank, line_no),
                    )
                else:
                    source_stat["duplicate_events"] += 1
                    if score > existing[0] or (score == existing[0] and rank > existing[1]):
                        db.execute(
                            "UPDATE events SET record_json=?, quality=?, source_rank=?, source_line=? WHERE event_key=?",
                            (serialized, score, rank, line_no, key),
                        )
        db.commit()
        stats.append({"source": str(source), **source_stat})

    unique_count = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    rejected_count = db.execute("SELECT COUNT(*) FROM rejects").fetchone()[0]
    valid_input_count = sum(item.get("valid_records", 0) for item in stats)
    duplicate_count = sum(item.get("duplicate_events", 0) for item in stats)
    return {
        "sources": stats,
        "valid_input_records": valid_input_count,
        "duplicate_event_rows_removed": duplicate_count,
        "unique_valid_events": unique_count,
        "rejected_records": rejected_count,
        "observed_fields": sorted(fields),
        "deduplication_key": "UTC event timestamp to whole seconds + crash_multiplier rounded to 0.001; round_number is not used as identity",
        "duplicate_selection": "Keep the most complete record; ties prefer later source in the supplied order",
    }


def write_outputs(db: sqlite3.Connection, destination: Path, manifest_path: Path, report: dict[str, Any]) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    rejected_path = destination.parent / "round_data_rejected.jsonl"
    if destination.exists():
        raise FileExistsError(f"Refusing to overwrite existing destination: {destination}")
    if manifest_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing manifest: {manifest_path}")
    if rejected_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing rejected-records file: {rejected_path}")

    fd, temp_name = tempfile.mkstemp(prefix="all_rounds_", suffix=".jsonl.tmp", dir=destination.parent)
    temp_path = Path(temp_name)
    count = 0
    rejects_tmp = rejected_path.with_suffix(rejected_path.suffix + ".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
            for event_key, record_json in db.execute("SELECT event_key, record_json FROM events ORDER BY epoch ASC, tie_key ASC"):
                record = json.loads(record_json)
                original_number = record.get("round_number", record.get("round_id"))
                if original_number is not None:
                    record["source_round_number"] = original_number
                record.pop("round_id", None)
                record["round_number"] = count + 1
                record["round_event_id"] = event_key
                output.write(json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
                count += 1
            output.flush()
            os.fsync(output.fileno())
        with rejects_tmp.open("w", encoding="utf-8", newline="\n") as rejected:
            for source, line_no, reason, raw_line in db.execute("SELECT source, line_no, reason, raw_line FROM rejects ORDER BY source, line_no"):
                rejected.write(json.dumps({"source": source, "line": line_no, "reason": reason, "raw": raw_line}, ensure_ascii=False) + "\n")
            rejected.flush()
            os.fsync(rejected.fileno())
        report["output"] = str(destination.resolve())
        report["output_records"] = count
        report["rejected_records_file"] = str(rejected_path.resolve())
        report["rejected_by_reason"] = {reason: n for reason, n in db.execute("SELECT reason, COUNT(*) FROM rejects GROUP BY reason")}
        report["round_number_policy"] = "Renumbered 1..N in chronological order for uniqueness; original round_number/round_id retained as source_round_number when available."
        report["sort_order"] = "Parsed timestamp ascending; source order breaks timestamp ties."
        report["appending"] = "Output is JSONL at the project's configured round_data/all_rounds.jsonl path; scraper can append subsequent events there."
        manifest_tmp = manifest_path.with_suffix(manifest_path.suffix + ".tmp")
        with manifest_tmp.open("w", encoding="utf-8", newline="\n") as mf:
            mf.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
            mf.flush()
            os.fsync(mf.fileno())
        os.replace(rejects_tmp, rejected_path)
        os.replace(temp_path, destination)
        os.replace(manifest_tmp, manifest_path)
    except Exception:
        try:
            temp_path.unlink(missing_ok=True)
            rejects_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="append", type=Path, required=True, help="Input JSONL file; may be repeated")
    parser.add_argument("--destination", type=Path, default=DEFAULT_DESTINATION)
    parser.add_argument("--manifest", type=Path, default=None)
    args = parser.parse_args()
    sources = [path.expanduser().resolve() for path in args.source]
    destination = args.destination.expanduser().resolve()
    manifest_path = (args.manifest or destination.parent / "round_data_merge_manifest.json").expanduser().resolve()

    fd, staging_name = tempfile.mkstemp(prefix="f35_round_merge_", suffix=".sqlite", dir=destination.parent if destination.parent.exists() else None)
    os.close(fd)
    try:
        with sqlite3.connect(staging_name) as db:
            db.execute("PRAGMA journal_mode=OFF")
            db.execute("PRAGMA synchronous=OFF")
            db.execute("PRAGMA temp_store=FILE")
            report = inspect_and_stage(sources, db)
            write_outputs(db, destination, manifest_path, report)
        print(json.dumps({"output": str(destination), "records": report["output_records"], "rejected": report["rejected_records"], "manifest": str(manifest_path)}, indent=2))
    finally:
        try:
            Path(staging_name).unlink(missing_ok=True)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
