# Backtest Fidelity & Historical Replay Audit Report

**Audit Date:** 2026-12-26  
**Execution Mode:** `DRY_RUN_VIRTUAL` (zero real capital exposure)  
**Config File:** `config_enhanced.yaml` (SHA-256: `8ee8ef23b4985909a342ec782008e8dce0515a0dcc31615296ddb8d833a86c72`, untouched)  
**Git Commit SHA:** `UNKNOWN_NO_GIT` (`.git` absent in container workspace)

---

## 1. Dataset Availability Statement (No Fabricated Numbers)

Neither `round_data/all_rounds.jsonl` nor any historical SQLite `.db` archive exists in this container workspace (`/app/applet`). Accordingly, **no historical ~210k-round performance figures are fabricated or reported here**. All verification executed in this environment ran against deterministic synthetic fixtures (`test_config_and_backtest_fidelity.py`).

### Exact Windows Command to Produce the Full-Dataset Report

From the synced Windows checkout (inside `.venv`):

```powershell
python backtest_a4.py `
  --rounds round_data\all_rounds.jsonl `
  --config config_enhanced.yaml `
  --mode both `
  --production-replay `
  --warmup-frac 0.20 `
  --out-dir reports\a4_full
```

If replaying from SQLite:

```powershell
python backtest_a4.py `
  --rounds round_data\rounds.db `
  --config config_enhanced.yaml `
  --mode both `
  --production-replay `
  --out-dir reports\a4_sqlite
```

Every run writes `backtest_a4_report.json`, `backtest_a4_report.md`, and `backtest_a4_report.html` stamped with:
- `dataset_sha256` (streamed SHA-256 of the source file)
- `config_hash`
- `git_commit_sha`
- `execution_mode: "DRY_RUN_VIRTUAL"`
- `data_quality_report`
- `sequential_walk_forward` (stateful OOS) vs `segment_stress_folds` (independent reset-per-segment)
- `production_replay` (isolated P1, P2, and shadow-only telemetry)

---

## 2. Backtest Architecture & Production Engine Call-Path

| Backtest Path | Production Modules Reused | Shadow-Only / Isolated | Substitutes / Known Gaps |
|---|---|---|---|
| `backtest_a4.run_production_replay()` (NEW) | `IntelligencePolicy.from_config`, `AuthoritativeTMPolicy`, `CapitalRiskAuthority`, `CapitalAuthorizationService`, `BetLifecycleLedger` (`propose -> authorize -> reserve -> mark_simulated_submitted -> mark_simulated / mark_simulated_rejected -> settle_simulated`), `stake_policy.finalise_stake_int` | `p2_hunter`, `spell`, `fusion` shadow signals tracked purely in `shadow_recommendations` (isolated from virtual cash & orders) | Uses simplified cold-streak entry trigger + unit ladder rather than full DOM/Telegram loop in `betting_manager.py` |
| `backtest_a4.simulate_segment()` (FIXED) | `stake_policy.finalise_stake_int` (`ROUND_DOWN` when `integer_stakes=True`), `dual_panel_sniper.compute_p1_unit_schedule` | N/A | Standalone P1 ladder; now uses canonical `ROUND_DOWN` instead of `math.ceil` |
| `backtest_a4._run_dual_panel_matrix()` | `DualPanelExecutionEngine`, `DualPanelSniperConfig` | P2 shadow mode honored | Uses `DualPanelExecutionEngine` internal ledger (not `BetLifecycleLedger`) |
| `backtest_harness.BacktestHarness` (FIXED) | Authoritative `strategy.settle()` delta reconciliation | Caller-defined | Extended with `panel_metrics`, `rejected_decisions`, `capital_blocked_decisions`, `config_hash`, `dataset_sha256` |
| `backtest_governor.load_config()` (FIXED) | Optional real YAML/JSON config loader | N/A | Legacy zero-arg defaults (`T=7, M=10, base_stake=1.0`) kept for backwards compatibility; pass `"config_enhanced.yaml"` for real settings |

---

## 3. Defects Found & Fixed

### 3.1 Mixed-Timestamp Ordering Bug (`backtest_a4.py:run_pre_audit`)
- **Before:** When any row lacked a valid timestamp, `cleaned.sort(key=lambda r: (0 if r["_has_real_ts"] else 1, r["_ts"], r["_line_no"]))` pushed **all timestamped rows before all untimestamped rows**, scrambling chronology and mixing `_line_no` with epoch floats.
- **After:**
  - All real timestamps → `utc_timestamp` global sort.
  - No real timestamps → `file_line_order`.
  - Mixed → `anchored_file_order`: preserves raw file order across mixed boundaries and sorts chronologically **only within contiguous timestamped blocks**, keeping missing-timestamp rows anchored strictly between their true neighbors.

### 3.2 Reset-Unsafe Round Deduplication (`backtest_a4.py:run_pre_audit`)
- **Before:** `dedup_by_round` collapsed any rows sharing an integer `round_id`, silently erasing distinct rounds after a game/scraper round-number reset.
- **After:** Collapses duplicates **only** when timestamps are within `min(120s, max(30s, gap_threshold_seconds))` AND crash multipliers match (or both lack timestamps with matching multiplier within 200 lines). Distinct rounds sharing a reset `round_id` are preserved and counted under `ambiguous_round_id_collisions`, alongside `round_number_resets` in `_segment_runtime()`.

### 3.3 `math.ceil` Stake Inflation (`backtest_a4.py:simulate_segment`)
- **Before:** Non-2x integer stakes used `math.ceil(raw_stake)`, inflating stakes above canonical P0 execution.
- **After:** Reuses `stake_policy.finalise_stake_int()` (`ROUND_DOWN`, whole-KES).

### 3.4 Walk-Forward State Reset (`backtest_a4.py`)
- **Before:** `_run_walk_forward()` reset bankroll, vault, cold streak, active ladder depth, and cooldown at every fold boundary.
- **After:** Explicitly separated into:
  - **Sequential Stateful Walk-Forward OOS (`_run_sequential_walk_forward`)**: runs a past-only warm-up window (`warmup_frac`, default `0.20`), then carries liquid capital, vault, cold streak, active ladder depth, cycle spent, rescue counts, and cooldown continuously across every OOS fold boundary.
  - **Independent Segment Stress Tests (`_run_walk_forward` / `segment_stress_folds`)**: explicitly labeled `independent_segment_stress_reset_per_fold`.

### 3.5 Virtual vs Physical Ledger Conservation (`backtest_a4.py:run_production_replay`)
- `BetLifecycleLedger.settle_simulated()` updates `virtual_realized_pnl` exclusively and leaves physical `realized_pnl` / `ending_equity` untouched.
- `run_production_replay()` verifies **both**:
  1. Virtual equity conservation: `abs((start_total + virtual_realized_pnl) - (liquid + vault)) <= 0.02`.
  2. Physical ledger untouched: `ledger.verify_conservation()` returns `True` with `discrepancy == 0.00`.

---

## 4. Data-Quality Report Schema

Emitted inside `pre_audit.data_quality_report` and top-level JSON `data_quality_report` prior to replay:
- `chronology_verified` (`negative_dt_after_sort == 0`)
- `ordering_method` (`utc_timestamp` | `anchored_file_order` | `file_line_order`)
- `mixed_timestamps_present`
- `round_number_resets_detected`
- `ambiguous_round_id_collisions_preserved`
- `verified_round_duplicates_collapsed`
- `recovered_rounds_replayed`
- `multiplier_only_rounds_replayed`
- `invalid_or_missing_multipliers_dropped`
- `timestamp_outliers_flagged`
- `outage_breaks`
- `sessions`

---

## 5. Accounting Isolation Guarantees

Verified by regression tests in `test_config_and_backtest_fidelity.py`:
- **Strict causality:** Mutating outcomes at round `t` or later cannot change round `t` decisions (`test_production_replay_strict_causality_and_isolation`).
- **Rejected orders never win:** Orders blocked by `CapitalAuthorizationService` reserve floor or `CapitalRiskAuthority` record `bets_rejected`/`capital_blocked` and contribute exactly `0.0` to realized P&L (`test_production_replay_rejected_orders_never_win`).
- **Panel 1 / Panel 2 isolation:** Combined net P&L equals `panel_1.net_pnl + panel_2.net_pnl` with separate win rates, turnover, ROI/turnover %, max losing streak, and max ladder step.
- **Shadow isolation:** Shadow P2/SPELL/Fusion recommendations are recorded under `shadow_recommendations` with `isolated_from_virtual_cash: true` and never mutate virtual capital or order state.
