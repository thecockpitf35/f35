# TheCockpit_f35 — Remediation Status & Open Cards (Issues 1–29)

> **Scope & Honesty Note:** Real 210k+ scraped history (`aviator_data.db` / `round_data/all_rounds.jsonl`) and `flask`/`yaml` runtime packages are **not** present in this container. All edits were verified with `python3 -m py_compile`, `config_validator.py`, and the pure-stdlib deterministic integration suite `test_remediation_suite.py`. No live profitability or real-data replay numbers are fabricated here. `research/phase1b/` was left completely untouched (holdout looks = `0`).

## Active Specialist Roles Used
- **Temporal Systems Architect** (Issues #1, #2, #6, #16, #24)
- **Boundary & Security Engineer** (Issues #3, #18, #19, #20)
- **ML Integrity Engineer** (Issues #4, #9, #10, #11, #12, #22, #23, #29)
- **Ledger & Replay Engineer** (Issues #5, #21, #25, #26)
- **Configuration & Integration Engineer** (Issues #7, #8, #14, #15, #17, #27, #28)

---

## Issues 1–29 Matrix

| # | Priority | Issue | Status | Notes / Files |
|---|---|---|---|---|
| 1 | P0 | Outcome leakage in online intelligence calibration | **CONFIRMED & FIXED** | `prediction_ledger.py` + `betting_manager.py`: immutable round-keyed `PredictionRecord` frozen before outcome; `_intel_observe_settlement` consumes strictly via `consume_for_settlement()`, zero fallback to `_last_fusion`. |
| 2 | P0 | Replay/backtest lookahead (`backtest_governor.py`, `frozen_opportunity_tournament.py`) | **CONFIRMED & FIXED** | `backtest_governor.py` uses `prior_p1_streak` & removes current `crash` from P2 `market_state`. `frozen_opportunity_tournament.py` refactored to 4-phase causal loop; `[PROVENANCE] POST_FIX_CAUSAL_REPLAY` banner added. Real-data rankings must be regenerated on Windows. |
| 3 | P0 | Fusion shadow mode can affect CRA / soft knobs | **CONFIRMED & FIXED** | `intelligence_policy.py` (`IntelligencePolicy`, `decision_fusion_packet`), `module_fusion.py`, `capital_risk_authority.py`, `betting_manager.py`: shadow always beats `apply_*` flags; raw fusion isolated from CRA & `_compute_soft_knobs`. |
| 4 | P0 | Unverified wiring of 284+ feature NRO | **CONFIRMED & FIXED (NEEDS LIVE RUNTIME TRACE)** | `betting_manager.py` previously read nonexistent `engine.last_nro` / `self.nro.last_output`. Rewired to `neural_optimizer.last_output` (fresh & unquarantined only). `chartpro995.py` reordered `record_state()` before `update_moving_averages()`. |
| 5 | P0 | Realized performance accounting vs settlement | **CONFIRMED & FIXED** | `backtest_harness.py`: authoritative `settlement_ledger` records `bankroll_before`, `delta`, `bankroll_after`, `discrepancy`; metrics derived directly from `round_pnl`. `frozen_opportunity_tournament.py`: missing `total_extracted` now fails invariant check. |
| 6 | P0 | NRO threshold heads mutable `_last_feature_for_heads` | **CONFIRMED & FIXED** | `neural_optimizer.py`: replaced with round-keyed `pending_head_rounds`, `settled_head_rounds`, `record_head_outcome()` with duplicate guard; `chartpro995.py` passes `round_no` and avoids double `build_features()`. |
| 7 | P0 | Fusion evidence completeness & freshness | **CONFIRMED & FIXED** | `module_fusion.py`: rejects `NaN`/`Inf` before clamping, checks freshness & rejects future lookahead, emits `manifest` (`accepted`, `missing`, `stale`, `rejected`, `shadow_only`, `disabled`). |
| 8 | P1 | Configured fusion modules not all proven to contribute | **CONFIRMED & FIXED** | `intelligence_policy.py`: `CANONICAL_EVIDENCE_SCHEMA` maps all 11 IDs. `A6_WHALE`, `A9_P2_QUALITY`, `A10_EV` marked `wired_in_live_manager=False` / `DISABLED`. |
| 9 | P1 | Fusion probability `p_hat` not proven calibrated | **OPEN CARD (CODE HARDENED)** | `module_fusion.py` explicitly labels `calibration_status="uncalibrated_sigmoid_heuristic"`. `online_calibrator.py` now computes Brier, log loss, and reliability bins. Requires untouched 210k+ chronological data evaluation. |
| 10 | P1 | Online calibration & auto-promotion safeguards | **CONFIRMED & FIXED** | Fixed inverted `or len(recent) < self.promote_min_rounds` bug in `online_calibrator.py`; added `min_total_samples`, round dedup, finite `p_hat` check, frozen OOS candidate gate, `shadow_mode` + `auto_promote=False` guard, bounded simplex projection, rollback backup, and atomic writes. |
| 11 | P1 | NRO feature integrity & runtime schema | **CONFIRMED & FIXED** | `neural_optimizer.py`: order-sensitive SHA-256 hash, tracks `last_non_finite_count`, refuses locking schema when non-finite values are present. |
| 12 | P1 | NRO separate outputs downstream authority | **FIXED (DOC + STRUCTURED OUTPUT)** | `neural_optimizer.py` exposes structured `last_output` with `t_adj`, `m_adj`, `p_ge_2x`, `schema_hash`, `model_version`, `fresh`, `quarantined`. |
| 13 | P1 | Module influence & duplicate evidence measurement | **OPEN CARD** | Needs pairwise correlation and module ablation run on the real 210k+ history (unavailable in container). |
| 14 | P1 | Configuration precedence & contradictions | **OPEN CARD (VALIDATOR BUILT)** | Built `config_validator.py` (stdlib, non-destructive). Detects `CFG-TM-001/002`, `CFG-UNIT-001`, `CFG-SIZE-001/002`, `CFG-SHAD-001`, `CFG-FUS-001/002/003`, `CFG-SEC-001`. Requires explicit user sign-off before editing `config_enhanced.yaml`. |
| 15 | P1 | Positive EV not enforced as universal entry rule | **CONFIRMED & FIXED (EXPLICIT LABELING)** | `opportunity_engine.py`: every decision tags `ev_authorizing_rule` (`positive_ev` vs `negative_ev_policy_exception_gt_-0.06` vs `hold`), `ev_payout_basis`, `ev_estimate`, `ev_uncertainty`, `ev_calibrated=False`. Also fixed 3 `opp.score` -> `opp.opportunity_score` typo bugs in `betting_manager.py`. |
| 16 | P1 | Final decision precedence formal contract | **CONFIRMED & FIXED** | `intelligence_policy.py`: `PRECEDENCE_STAGES` (7-step contract) + `validate_precedence_order()`. |
| 17 | P1 | T/M adjustments & ladder coverage consistency | **CONFIRMED & FIXED** | `intelligence_policy.py`: `AuthoritativeTMPolicy` reconciles proposals, enforces full cover, forbids mid-sequence `M` shrinkage. |
| 18 | P1 | CRA independence from predictive confidence | **CONFIRMED & FIXED** | `capital_risk_authority.py`: `_safe_finite()` fails closed on `NaN`/`Inf` critical inputs; clamps `max_stake` to `[0, ceiling]`; shadow fusion neutralized. |
| 19 | P1 | Recovery & secondary-panel combined risk accounting | **CONFIRMED & FIXED (CRA LEVEL)** | `capital_risk_authority.py` checks `combined_proposed_stake` against `absolute_balance_ceiling` and enforces `reserve_floor`. |
| 20 | P1 | Synthetic fallback contaminating real-history analysis | **CONFIRMED & FIXED** | `run_analysis.py` fails closed (`FileNotFoundError`) unless `--synthetic` is passed; emits provenance, SHA-256 hash, duplicate/invalid counts, and aligns synthetic comment (`0.03`). `frozen_opportunity_tournament.py` similarly gated on `force_synthetic=True`. |
| 21 | P1 | Round identity & full-history reconciliation | **OPEN CARD (AUDITOR BUILT)** | Built read-only `full_history_audit.py`. Must be run on Windows against actual `round_data/all_rounds.jsonl` / `aviator_data.db`. |
| 22 | P1 | Model persistence & restart recovery | **CONFIRMED & FIXED** | Added atomic `save()`/`load()` on `PredictionLedger`, atomic `save_checkpoint()`/`load_checkpoint()` with schema checks on `neural_optimizer.py`, and atomic writes in `module_fusion.py` and `online_calibrator.py`. |
| 23 | P1 | Training health monitoring & quarantine policy | **CONFIRMED & FIXED** | `neural_optimizer.py`: `quarantined`, `quarantine_reason`, `_quarantine()`, `_capture_last_good_checkpoint()`, `restore_last_good_checkpoint()`. Halts updates/inference on quarantine or non-finite state. |
| 24 | P1 | Unified live decision audit trail | **CONFIRMED & FIXED** | `betting_manager.py`: `_persist_decision_trace` upgraded to `schema_version: 2` with `trace_id`, `feature_schema_hash`, `model_version`, `proposed_stake`, `fusion_shadow_telemetry`, and `fusion_decision_packet`. |
| 25 | P1 | Candidate selection overfitting / repeated testing | **OPEN CARD** | Requires chronological train/validation/untouched-holdout execution on the real 210k+ dataset (aligned with Phase 1B holdout discipline; holdout looks currently = `0`). |
| 26 | P1 | Signal diagnostics mistaken for full performance | **CONFIRMED & FIXED** | `analyze_entry_signals.py` emits `"diagnostic_only": true`, `"not_for_promotion": true`, and explicit `excludes`. |
| 27 | P1 | Automated integration tests | **CONFIRMED & FIXED** | `test_remediation_suite.py` (pure stdlib) exercises all remediated contracts deterministically. |
| 28 | P1 | Runtime performance & failure isolation | **OPEN CARD (MICRO-BENCHMARKED)** | `test_remediation_suite.py` benchmarks `fusion + ledger + cra` over 200 rounds. Full Flask/live-manager load latency, disk I/O contention, and queue bounds must be measured on Windows runtime. |
| 29 | P1 | Online learning promotion gating | **CONFIRMED & FIXED** | `online_calibrator.py` separates online observation from promotion (`auto_promote=False` default, frozen OOS candidate, rollback checkpoint). |

---

## Open Cards

### OC-09 — Fusion Probability Calibration
- **ID:** `OC-09`
- **File/Symbol:** `module_fusion.py:FusionResult.p_hat`, `online_calibrator.py:OnlineCalibrator.calibration_metrics`
- **Observed:** `p_hat` is produced by a sigmoid over weighted module scores (`uncalibrated_sigmoid_heuristic`).
- **Unknown:** Out-of-sample Brier skill score, log loss, and reliability curve on the real 210k+ rounds.
- **Risk:** Treating an uncalibrated score as a true probability biases EV and stake/entry gating.
- **Safe Fail-Closed Default:** Keep `intelligence.fusion.shadow_mode: true` and `ev_calibrated: false`.

### OC-13 — Signal Correlation & Ablation
- **ID:** `OC-13`
- **File/Symbol:** `module_fusion.py` (`A1_SPELL`, `A3_NRO`, `A4_HAZARD`, `A5_TRAJECTORY`, `A7_OVERLOAD`, `A11_GAP_OVERDUE`, `A12_MARKOV`, `A13_TAIL_RENEWAL`)
- **Observed:** Multiple modules summarize related streak/gap/cold-risk features.
- **Unknown:** Pairwise correlation matrix and incremental out-of-sample lift per module.
- **Risk:** Correlated modules can double-count the same streak information.
- **Safe Fail-Closed Default:** Keep fusion in shadow mode; exclude unwired modules (`A6_WHALE`, `A9_P2_QUALITY`, `A10_EV`).

### OC-14 — Config Policy Contradictions Requiring User Decision
- **ID:** `OC-14`
- **File/Symbol:** `config_enhanced.yaml` (validated by `config_validator.py`)
- **Observed:**
  - `strategy.M: 10` vs `strategy.base_M: 11` vs `M_cover_rule: "max(6, hist_max_cold - T + 1)"` (yields `11` at `T=5`, header comment `15-T` yields `10`).
  - `bot.start_bet_amount: 11.0` & `strategy.base_stake: 11.0` vs `strategy.base_unit: 1.0`.
  - `precision_intelligence.allow_upsize: true` with `max_multiplier: 1.0` and dampen-only header lock.
  - `intelligence.precision.size_mult_max: 1.05` and `whale_size_mult: 1.04` (> 1.0 despite dampen-only lock).
  - `intelligence.spell.shadow_mode: true` alongside `apply_to_injector: true` & `apply_t_floor_hint: true`.
  - `intelligence.fusion.weights` sum to `1.03`, include unwired `A6_WHALE`/`A9_P2_QUALITY`/`A10_EV`, and omit `A13_TAIL_RENEWAL`.
  - `secondary_telegram.open_registration: true` (security blocker before any Turbo command).
- **Unknown:** Which side of each contradiction reflects intended live policy.
- **Risk:** Silent runtime drift between comments, YAML settings, and operator expectations.
- **Safe Fail-Closed Default:** Do not mutate `config_enhanced.yaml` silently; `IntelligencePolicy` enforces shadow-beats-apply, and `AuthoritativeTMPolicy` enforces full cover and sequence lock.

### OC-21 — Full-History Production Data Audit
- **ID:** `OC-21`
- **File/Symbol:** `full_history_audit.py`
- **Observed:** Real `aviator_data.db` / `round_data/all_rounds.jsonl` is absent from this workspace.
- **Unknown:** Exact row count, duplicate rate, gap segments, order rewinds, parse failures, and dataset SHA-256.
- **Risk:** Replaying unaudited duplicates/gaps distorts streak frequencies and cold-depth tails.
- **Safe Fail-Closed Default:** Run `python full_history_audit.py --input round_data/all_rounds.jsonl --output reports/history_audit.json` locally before any live tuning.

### OC-25 — Multiple-Testing & Holdout Discipline
- **ID:** `OC-25`
- **File/Symbol:** `frozen_opportunity_tournament.py`, `run_analysis.py`
- **Observed:** Lookahead is fixed, but repeated parameter sweeps on the same history still risk selection bias.
- **Unknown:** Untouched holdout results across all candidate strategies.
- **Risk:** Overfit T/M or signal threshold selection.
- **Safe Fail-Closed Default:** Keep Phase 1B holdout untouched (`holdout looks = 0`) until `run_phase1b.ps1` completes; log candidate counts and use chronological splits.

### OC-28 — Live Runtime Latency & Failure Isolation
- **ID:** `OC-28`
- **File/Symbol:** `betting_manager.py` (full runtime with Flask/Playwright/disk I/O)
- **Observed:** Pure-logic `fusion + ledger + cra` micro-benchmark measured in `test_remediation_suite.py`.
- **Unknown:** End-to-end live tick latency including 284-feature NRO build, disk writes, locks, and browser polling.
- **Risk:** Blocking I/O or slow diagnostics delaying execution near round start.
- **Safe Fail-Closed Default:** Profile live Windows runtime under representative load before promoting any module out of shadow.

---

## Definition of Done (10/10 Tracking Checklist)

- [x] **1. Round lifecycle:** Pre-round immutable `PredictionRecord` enforced (`prediction_ledger.py`, `betting_manager.py`, `backtest_governor.py`, `frozen_opportunity_tournament.py`). *(Re-verify on full Windows runtime.)*
- [x] **2. Learning alignment:** Round-keyed settlement pairing & threshold-head ledger (`prediction_ledger.py`, `neural_optimizer.py`, `online_calibrator.py`).
- [ ] **3. Neural integrity:** Code-level wiring & schema hash fixed (`CODE_READY / PENDING_LIVE_RUNTIME_TRACE` — requires Flask/live engine run).
- [x] **4. Fusion integrity:** `CANONICAL_EVIDENCE_SCHEMA` + `manifest` (`accepted`/`missing`/`stale`/`rejected`/`shadow_only`/`disabled`) enforced.
- [x] **5. Shadow isolation:** Verified via `test_remediation_suite.py` (`IntelligencePolicy` + `decision_fusion_packet` + `CapitalRiskAuthority`).
- [x] **6. Risk invariants:** Finite-input fail-closed checks, combined exposure ceiling, reserve floor, and mid-sequence lock verified.
- [x] **7. Accounting:** `BacktestHarness` authoritative settlement ledger reconciles `start + sum(deltas) == end`.
- [ ] **8. Replay validity:** Code lookahead removed (`CODE_READY / PENDING_REAL_DATA_RUN` — must regenerate reports on real 210k+ DB).
- [x] **9. Model promotion:** `OnlineCalibrator` defaults to `auto_promote=False`, enforces sample minimums, frozen OOS eval, and rollback backup.
- [x] **10. Recovery:** NRO quarantine + last-good checkpoint + atomic JSON persistence implemented and tested.
