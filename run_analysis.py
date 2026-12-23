# -*- coding: utf-8 -*-
"""
=============================================================================
RUN COMPREHENSIVE STRATEGY COMPARISON & CALIBRATION HARNESS
=============================================================================
Replays identical crash sequences across multiple strategy architectures
to objectively quantify total PnL, win rates, Sharpe ratios, and max drawdown.
"""
from __future__ import annotations
import os
import sys
import json
import hashlib
import logging
import argparse
from typing import Any, Dict, List, Optional, Tuple

from backtest_harness import BacktestHarness, BacktestReport
from strategies_martingale import MartingaleStrategy, MartingaleConfig
from strategies_benchmarks import FlatStrategy, FlatConfig, KellyStrategy, KellyConfig

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("RunAnalysis")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_floats(values: List[float]) -> str:
    h = hashlib.sha256()
    for v in values:
        h.update(f"{v:.6f}\n".encode("utf-8"))
    return h.hexdigest()


ADJUDICATION_RULES: Dict[str, str] = {
    "exact_duplicate": "Keep first canonical occurrence; exclude subsequent byte/value-identical rows for same (source_id, round_number, timestamp, crash).",
    "conflicting_round_id": "Exclude conflicting row from primary replay and record full before/after values in quarantine artifact (NO silent last-write-wins).",
    "invalid_multiplier": "Exclude non-numeric, null, or <1.0 multiplier rows from primary replay and record in quarantine artifact.",
    "json_parse_error": "Exclude malformed JSON lines and record row index in quarantine artifact.",
    "promotion_gate": "Block promotion whenever conflict_rate > max_conflict_rate (default 0.0: zero un-adjudicated conflicts permitted).",
}


def _git_commit_sha() -> str:
    try:
        import subprocess
        out = subprocess.check_output(["git", "rev-parse", "HEAD"], stderr=subprocess.DEVNULL, timeout=3)
        return out.decode("utf-8").strip()
    except Exception:
        return "unknown"


def write_quarantine_artifact(provenance: Dict[str, Any], output_path: str) -> str:
    """Persist complete machine-readable conflict/quarantine artifact (B6 — never truncated to 50 rows)."""
    parent = os.path.dirname(os.path.abspath(output_path)) or "."
    os.makedirs(parent, exist_ok=True)
    artifact = {
        "schema_version": 1,
        "commit_sha": provenance.get("commit_sha", _git_commit_sha()),
        "source_type": provenance.get("source_type"),
        "source_path": provenance.get("source_path"),
        "dataset_sha256": provenance.get("sha256"),
        "total_rows_seen": int(provenance.get("total_rows_seen", provenance.get("valid_count", 0))),
        "valid_count": int(provenance.get("valid_count", 0)),
        "exact_duplicate_count": int(provenance.get("exact_duplicate_count", 0)),
        "conflict_count": int(provenance.get("conflict_count", 0)),
        "invalid_count": int(provenance.get("invalid_count", 0)),
        "conflict_rate": float(provenance.get("conflict_rate", 0.0)),
        "max_conflict_rate": float(provenance.get("max_conflict_rate", 0.0)),
        "promotion_blocked": bool(provenance.get("promotion_blocked", False)),
        "adjudication_rules": dict(provenance.get("adjudication_rules", ADJUDICATION_RULES)),
        "quarantine_total_count": len(provenance.get("quarantine_records") or []),
        "quarantine_records": list(provenance.get("quarantine_records") or []),
    }
    tmp_path = output_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(artifact, f, indent=2, sort_keys=True)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp_path, output_path)
    return os.path.abspath(output_path)


def load_crashes_with_provenance(
    path: Optional[str] = None,
    *,
    allow_synthetic: bool = False,
    max_conflict_rate: float = 0.0,
) -> Tuple[List[float], Dict[str, Any]]:
    """
    Loads historical crashes from a file, directory (.json, .jsonl),
    or SQLite database (aviator_data.db) with full provenance metadata.

    Fails closed (raises FileNotFoundError) if no valid real history is found
    and allow_synthetic is False.
    Records FULL uncapped quarantine_records (B6) and sets promotion_blocked=True
    whenever conflict_rate > max_conflict_rate (default 0.0).
    """
    def _extract_mult(obj: Dict[str, Any]) -> Optional[float]:
        for k in ("crash", "crash_point", "multiplier", "crash_multiplier"):
            if k in obj and obj[k] is not None:
                try:
                    return float(obj[k])
                except (TypeError, ValueError):
                    return None
        return None

    def _extract_rid(obj: Dict[str, Any]) -> Optional[Any]:
        for k in ("round_number", "round_id", "round_no"):
            if k in obj and obj[k] is not None:
                return obj[k]
        return None

    def _canonical_rec_fp(source_id: str, rid: Any, ts: Any, val: float) -> str:
        raw = json.dumps(
            {"source_id": source_id, "round_number": rid, "timestamp": ts, "crash": round(val, 6)},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _load_file(fpath: str) -> Tuple[List[float], int, int, int, List[Dict[str, Any]]]:
        crashes: List[float] = []
        exact_dup_count = 0
        conflict_count = 0
        invalid_count = 0
        quarantine_records: List[Dict[str, Any]] = []
        seen_exact: Dict[Tuple[str, Any], str] = {}
        # Map (source_id, round_number) -> (canonical_fp, first_val, first_ts)
        seen_round_ids: Dict[Tuple[str, Any], Tuple[str, float, Any]] = {}
        default_source = os.path.basename(fpath)

        def _quarantine(entry: Dict[str, Any]) -> None:
            quarantine_records.append(entry)

        def _ingest_dict(obj: Dict[str, Any], row_idx: int) -> None:
            nonlocal exact_dup_count, conflict_count, invalid_count
            val = _extract_mult(obj)
            if val is None or val < 1.0:
                invalid_count += 1
                _quarantine({"row": row_idx, "reason": "invalid_multiplier", "round_number": _extract_rid(obj)})
                return
            source_id = str(obj.get("source_id") or obj.get("provider") or default_source)
            rid = _extract_rid(obj)
            ts = obj.get("timestamp")
            fp = _canonical_rec_fp(source_id, rid, ts, val)
            if rid is not None:
                key = (source_id, rid)
                prev = seen_round_ids.get(key)
                if prev is not None:
                    prev_fp, prev_val, prev_ts = prev
                    if fp == prev_fp:
                        exact_dup_count += 1
                        _quarantine({"row": row_idx, "reason": "exact_duplicate", "source_id": source_id, "round_number": rid})
                        return
                    conflict_count += 1
                    _quarantine({
                        "row": row_idx,
                        "reason": "conflicting_round_id",
                        "source_id": source_id,
                        "round_number": rid,
                        "first_value": prev_val,
                        "conflict_value": val,
                        "first_ts": prev_ts,
                        "conflict_ts": ts,
                    })
                    return
                seen_round_ids[key] = (fp, val, ts)
            else:
                # No round_number: still deduplicate identical (source_id, timestamp, crash) records
                if ts is not None:
                    ek = (source_id, ts)
                    if seen_exact.get(ek) == fp:
                        exact_dup_count += 1
                        _quarantine({"row": row_idx, "reason": "exact_duplicate_no_id", "source_id": source_id, "timestamp": ts})
                        return
                    seen_exact[ek] = fp
            crashes.append(val)

        if fpath.endswith((".json", ".jsonl")):
            with open(fpath, "r", encoding="utf-8") as f:
                content = f.read().strip()
            parsed_list = None
            if content.startswith("[") or content.startswith("{"):
                try:
                    data = json.loads(content)
                    if isinstance(data, list):
                        parsed_list = data
                except Exception:
                    parsed_list = None
            if parsed_list is not None:
                for idx, item in enumerate(parsed_list, 1):
                    if isinstance(item, (int, float)):
                        val = float(item)
                        if val >= 1.0:
                            crashes.append(val)
                        else:
                            invalid_count += 1
                            _quarantine({"row": idx, "reason": "invalid_multiplier"})
                    elif isinstance(item, dict):
                        _ingest_dict(item, idx)
                    else:
                        invalid_count += 1
                        _quarantine({"row": idx, "reason": "invalid_row_type"})
            else:
                with open(fpath, "r", encoding="utf-8") as f:
                    for idx, line in enumerate(f, 1):
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            invalid_count += 1
                            _quarantine({"row": idx, "reason": "json_parse_error"})
                            continue
                        if not isinstance(obj, dict):
                            invalid_count += 1
                            _quarantine({"row": idx, "reason": "non_object_row"})
                            continue
                        _ingest_dict(obj, idx)
            return crashes, exact_dup_count, conflict_count, invalid_count, quarantine_records

        if fpath.endswith((".db", ".sqlite", ".sqlite3")):
            import sqlite3
            con = sqlite3.connect(f"file:{fpath}?mode=ro", uri=True)
            try:
                cur = con.cursor()
                col_info = [c[1] for c in cur.execute("PRAGMA table_info(rounds);").fetchall()]
                mult_col = "crash_multiplier" if "crash_multiplier" in col_info else ("crash" if "crash" in col_info else None)
                id_col = "round_number" if "round_number" in col_info else ("round_id" if "round_id" in col_info else None)
                ts_col = "timestamp" if "timestamp" in col_info else None
                src_col = "source_id" if "source_id" in col_info else None
                if mult_col:
                    sel = ", ".join([
                        id_col if id_col else "NULL",
                        ts_col if ts_col else "NULL",
                        src_col if src_col else "NULL",
                        mult_col,
                    ])
                    rows = cur.execute(f"SELECT {sel} FROM rounds ORDER BY rowid ASC;").fetchall()
                    for idx, r in enumerate(rows, 1):
                        rid, ts, src, raw_v = r[0], r[1], r[2], r[3]
                        if raw_v is None:
                            invalid_count += 1
                            _quarantine({"row": idx, "reason": "invalid_multiplier", "round_number": rid})
                            continue
                        _ingest_dict({
                            "source_id": src or default_source,
                            "round_number": rid,
                            "timestamp": ts,
                            "crash_multiplier": raw_v,
                        }, idx)
            finally:
                con.close()
            return crashes, exact_dup_count, conflict_count, invalid_count, quarantine_records

        return [], 0, 0, 0, []

    def _build_prov(source_type: str, source_path: str, sha: str, valid_n: int, ed: int, cf: int, inv: int, q_recs: List[Dict[str, Any]]) -> Dict[str, Any]:
        total_seen = valid_n + ed + cf + inv
        c_rate = float(cf) / max(1, total_seen)
        return {
            "commit_sha": _git_commit_sha(),
            "source_type": source_type,
            "source_path": source_path,
            "sha256": sha,
            "total_rows_seen": total_seen,
            "valid_count": valid_n,
            "duplicate_count": ed,
            "exact_duplicate_count": ed,
            "conflict_count": cf,
            "invalid_count": inv,
            "conflict_rate": c_rate,
            "max_conflict_rate": float(max_conflict_rate),
            "promotion_blocked": bool(c_rate > float(max_conflict_rate)),
            "adjudication_rules": dict(ADJUDICATION_RULES),
            "quarantine_total_count": len(q_recs),
            "quarantine_sample": q_recs[:50],
            "quarantine_records": q_recs,
        }

    def _try_path(p: str) -> Optional[Tuple[List[float], Dict[str, Any]]]:
        if os.path.isdir(p):
            canonical = os.path.join(p, "all_rounds.jsonl")
            if os.path.isfile(canonical):
                res = _try_path(canonical)
                if res is not None:
                    return res
            all_crashes: List[float] = []
            exact_dups = 0
            conflicts = 0
            invalids = 0
            q_records: List[Dict[str, Any]] = []
            for fname in sorted(os.listdir(p)):
                if not (fname.startswith("round_") and fname.endswith(".json")):
                    continue
                subpath = os.path.join(p, fname)
                if os.path.isfile(subpath):
                    cs, ed, cf, inv, qr = _load_file(subpath)
                    all_crashes.extend(cs)
                    exact_dups += ed
                    conflicts += cf
                    invalids += inv
                    q_records.extend(qr)
            if all_crashes:
                prov = _build_prov(
                    "real_history",
                    os.path.abspath(p),
                    _sha256_floats(all_crashes),
                    len(all_crashes),
                    exact_dups,
                    conflicts,
                    invalids,
                    q_records,
                )
                logger.info(
                    f"Loaded {len(all_crashes):,} crashes from directory '{p}' "
                    f"(exact_dups={exact_dups}, conflicts={conflicts}, invalid={invalids}, "
                    f"conflict_rate={prov['conflict_rate']:.6f}, promotion_blocked={prov['promotion_blocked']})"
                )
                return all_crashes, prov
            return None

        if os.path.isfile(p):
            try:
                cs, ed, cf, inv, qr = _load_file(p)
            except Exception as exc:
                logger.warning(f"Failed to read history '{p}': {exc}")
                return None
            if cs:
                prov = _build_prov(
                    "real_history",
                    os.path.abspath(p),
                    _sha256_file(p),
                    len(cs),
                    ed,
                    cf,
                    inv,
                    qr,
                )
                logger.info(
                    f"Loaded {len(cs):,} crashes from '{p}' "
                    f"(exact_dups={ed}, conflicts={cf}, invalid={inv}, "
                    f"conflict_rate={prov['conflict_rate']:.6f}, promotion_blocked={prov['promotion_blocked']})"
                )
                return cs, prov
        return None

    if path:
        found = _try_path(path)
        if found is not None:
            return found
        if not allow_synthetic:
            raise FileNotFoundError(
                f"Historical crash data not found or empty at '{path}'. "
                "Refusing silent synthetic fallback (pass --synthetic explicitly for synthetic testing)."
            )

    if not path:
        candidates: List[str] = []
        try:
            from runtime_paths import rounds_path
            candidates.append(str(rounds_path()))
        except Exception:
            pass
        candidates.extend([
            "round_data/all_rounds.jsonl",
            "round_data",
            "aviator_data.db",
            "rounds.json",
            "crashes.json",
        ])
        for c in candidates:
            if os.path.exists(c):
                found = _try_path(c)
                if found is not None:
                    return found

    if not allow_synthetic:
        raise FileNotFoundError(
            "No valid historical crash data found. "
            "Refusing silent synthetic fallback (pass --synthetic explicitly for synthetic testing)."
        )

    logger.warning("[SYNTHETIC] Generating 3,000 synthetic Aviator rounds (--synthetic enabled; NOT real history).")
    import random
    random.seed(42)
    simulated: List[float] = []
    # Explicit synthetic test distribution: 3.0% instant house bust (1.00x),
    # otherwise 0.97 / (1 - U * 0.97) capped at 100.0x.
    for _ in range(3000):
        if random.random() < 0.03:
            simulated.append(1.00)
        else:
            u = random.random()
            val = round(max(1.00, 0.97 / (1.0 - u * 0.97)), 2)
            simulated.append(min(val, 100.0))
    prov = _build_prov(
        "synthetic",
        "synthetic:seed=42:instant_bust=0.03",
        _sha256_floats(simulated),
        len(simulated),
        0,
        0,
        0,
        [],
    )
    return simulated, prov


def load_crashes(path: Optional[str] = None, *, allow_synthetic: bool = False) -> List[float]:
    """Backward-compatible wrapper returning crashes only; fails closed unless allow_synthetic=True."""
    crashes, _ = load_crashes_with_provenance(path, allow_synthetic=allow_synthetic)
    return crashes


def run_comparative_backtest(
    crashes: List[float],
    starting_bankroll: float = 5000.0,
    provenance: Optional[Dict[str, Any]] = None,
) -> Dict[str, BacktestReport]:
    prov = provenance or {"source_type": "unspecified", "sha256": _sha256_floats(crashes), "valid_count": len(crashes)}
    harness = BacktestHarness(
        crashes=crashes,
        starting_bankroll=starting_bankroll,
        data_provenance=str(prov.get("source_type", "unspecified")),
    )

    base_rates = {
        8: sum(1 for c in crashes if c >= 8) / len(crashes),
        9: sum(1 for c in crashes if c >= 9) / len(crashes),
        10: sum(1 for c in crashes if c >= 10) / len(crashes),
    }

    strategies = [
        MartingaleStrategy(MartingaleConfig(
            name="1. Baseline Martingale (M=10, T=7, unmitigated)",
            base_stake=1.0, T=7, M=10, injector_enabled=False, cold_gate_enabled=False,
        )),
        MartingaleStrategy(MartingaleConfig(
            name="2. Martingale + Injector (M=10, T=7, turbo)",
            base_stake=1.0, T=7, M=10, injector_enabled=True, cold_gate_enabled=False,
        )),
        MartingaleStrategy(MartingaleConfig(
            name="3. Martingale + Cold Overload Gate (M=10, T=7)",
            base_stake=1.0, T=7, M=10, injector_enabled=False, cold_gate_enabled=True, base_rates=base_rates,
        )),
        MartingaleStrategy(MartingaleConfig(
            name="4. Martingale + Stratified T (T_hot=5, T_norm=7, T_cold=9)",
            base_stake=1.0, T=7, M=10, stratified_t_enabled=True, cold_gate_enabled=True, base_rates=base_rates,
        )),
        MartingaleStrategy(MartingaleConfig(
            name="5. Dual-Panel Harmonic (Martingale + Working Compounding + Stratified T)",
            base_stake=1.0, T=7, M=10, injector_enabled=False, cold_gate_enabled=True,
            stratified_t_enabled=True, compound_enabled=True, compound_target_depth=3, base_rates=base_rates,
        )),
        FlatStrategy(FlatConfig(name="6. Flat Betting (1% bankroll, T=7)", stake_fraction=0.01, T=7)),
        KellyStrategy(KellyConfig(name="7. Fractional Kelly (25% Kelly, T=7)", fractional_kelly=0.25, T=7)),
    ]

    reports = {}
    banner = "SYNTHETIC DATA - NOT REAL HISTORY" if prov.get("source_type") == "synthetic" else "PROVENANCE VERIFIED"
    print("\n" + "=" * 80)
    print(f"[{banner}] source={prov.get('source_type')} path={prov.get('source_path')}")
    print(f"sha256={prov.get('sha256')} valid={prov.get('valid_count')} dups={prov.get('duplicate_count', 0)} invalid={prov.get('invalid_count', 0)}")
    print(f"RUNNING COMPARATIVE SIMULATION ACROSS {len(crashes):,} ROUNDS (Starting Bankroll: {starting_bankroll:.2f} KES)")
    print("=" * 80)

    for strat in strategies:
        rep = harness.run(strat)
        reports[strat.name] = rep
        print(rep.summary())

    return reports


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Aviator Strategy Comparison Harness")
    parser.add_argument("--history", type=str, default=None, help="Path to JSON/JSONL/SQLite history file or directory")
    parser.add_argument("--bankroll", type=float, default=5000.0, help="Starting bankroll in KES")
    parser.add_argument("--synthetic", action="store_true", help="Explicitly allow synthetic test data when no history is present")
    parser.add_argument("--quarantine-out", type=str, default=None, help="Path to write full machine-readable quarantine JSON artifact")
    parser.add_argument("--max-conflict-rate", type=float, default=0.0, help="Predeclared conflict rate tolerance before blocking promotion")
    parser.add_argument("--fail-on-conflict", action="store_true", help="Exit non-zero if conflict_rate exceeds --max-conflict-rate")
    args = parser.parse_args()

    crashes, prov = load_crashes_with_provenance(
        args.history,
        allow_synthetic=args.synthetic,
        max_conflict_rate=args.max_conflict_rate,
    )
    if args.quarantine_out:
        out_path = write_quarantine_artifact(prov, args.quarantine_out)
        logger.info(f"Wrote full quarantine artifact ({prov['quarantine_total_count']} records) -> {out_path}")
    if prov.get("promotion_blocked"):
        logger.error(
            f"[PROMOTION BLOCKED] conflict_count={prov['conflict_count']} "
            f"conflict_rate={prov['conflict_rate']:.6f} > tolerance={prov['max_conflict_rate']:.6f}"
        )
        if args.fail_on_conflict:
            raise SystemExit(2)
    run_comparative_backtest(crashes, starting_bankroll=args.bankroll, provenance=prov)

