# TheCockpit_f35 — Remediation Certification & Open Cards (Issues 1–29 & `issues2.txt`)

> **Scope & Honesty Note:** This container runs pure Python 3.11 stdlib only (`flask`, `yaml`, `numpy`, `pandas`, `pytest` are absent) and does **not** contain the production 210k+ history (`aviator_data.db` / `round_data/all_rounds.jsonl`) or a remote GitHub Actions runner. All code-level changes were verified offline with `python3 -m py_compile`, the exact CI `compileall` regex and static enforcement guards, `config_validator.py`, and the 26-test pure-stdlib regression suite `test_remediation_suite.py` (**26/26 PASS, 1.614s**, zero vacuous assertions). No live profitability, real-data replay, Flask runtime trace, or remote GitHub Actions CI pass claims are fabricated. `/research/phase1b/` (holdout looks = `0`) and `/config_enhanced.yaml` were left untouched.

## Active Specialist Roles Used
- **Temporal Systems Architect** (R01, R02, R06, R16, R24)
- **Ledger & Persistence Engineer** (R05, R09, R20, R21, R22, R24)
- **Boundary & Security Engineer** (R03, R07, R14, R18, R19)
- **ML Integrity & Calibration Engineer** (R04, R09, R10, R11, R12, R22, R23, R29)
- **Verification & CI Engineer** (R25, R26, R27, R28)

---

## 16-Item Remediation Tracker (`issues2.txt` Fixes A–H)

| # | Phase | Item | Status | Verification / File Evidence |
|---|---|---|---|---|
| 1 | P1 | Canonical temporal identity (`RoundContext`, `PredictionKey(panel, event_id)`) | **PASS_OFFLINE** | `prediction_ledger.py` keyed on `(panel, event_id)`; provider ID resets (`100,101,1,2,1,2`) verified zero-collision (`test_03`). |
| 2 | P1 | Future & missing-watermark rejection before staleness math | **PASS_OFFLINE** | `intelligence_policy.py` (`validate_evidence`, `decision_fusion_packet`); rejects missing metadata, `ev >= target_round`, and `ev > expected_round` (`test_01`, `test_02`). |
| 3 | P1 | Producer watermark preservation (spell/hazard/trajectory/overload/nro) | **PASS_OFFLINE** | `module_fusion.py` (`_extract_watermark`, `require_fresh_metadata=True`); `betting_manager.py` stops stamping `round_no` onto cached dicts (`test_02`). |
| 4 | P1 | Durable `PredictionLedger` restart persistence & checksum validation | **CODE_READY / PASS_OFFLINE** | `prediction_ledger.py` (`SCHEMA_VERSION=2`, SHA-256 `checksum`, atomic commit); wired into `betting_manager.py` `__init__`, freeze, score, settlement, `stop()` (`test_07`). Live Flask restart trace pending Windows runtime. |
| 5 | P1 | Strict idempotent freeze/settlement vs hard conflict errors | **PASS_OFFLINE** | `freeze_once()` & `consume_and_settle_atomically()` distinguish identical retry from conflicting payload (`ValueError` + mismatch log) (`test_04`, `test_05`). |
| 6 | P1 | Decouple all-round prediction scoring from wager settlement | **CODE_READY / PASS_OFFLINE** | `prediction_ledger.py` (`consume_for_scoring` independent stream); `betting_manager.py` (`_intel_score_prediction` runs for HOLD/no-bet rounds before `_intel_tick`, `_intel_observe_settlement` for actual wagers only) (`test_06`). |
| 7 | P2 | Shadow-mode isolation & uncalibrated `p_hat` boundary | **PASS_OFFLINE** | `module_fusion.py` emits `probability_semantics="uncalibrated_sigmoid_heuristic"`; `decision_fusion_packet(..., require_calibrated_probability=True)` blocks uncalibrated probabilities (`test_09`, `test_uncalibrated_p_hat_rejected_when_required`). |
| 8 | P2 | Startup-blocking config validator gate | **PASS_OFFLINE** | `intelligence_policy.py:startup_gate()`; wired into `betting_manager.py:validate_startup_config()` (blocks live mode on ERROR findings). Confirmed raises `RuntimeError` on current `config_enhanced.yaml` (`test_10`). |
| 9 | P2 | Central `AuthoritativeTMPolicy` routing in manager | **CODE_READY (PY_COMPILE)** | `betting_manager.py:_apply_authoritative_tm()` routes spell `T` floor, Governor `M`, AGM bypass `M`, Cold Monitor `T`, and Auto-backtest `T/M`. Full manager unit execution pending Flask env on Windows. |
| 10 | P2 | Canonical ordered 284-feature manifest & full SHA-256 hash | **PASS_OFFLINE** | `neural_optimizer.py` (`build_feature_manifest`, `canonical_schema_hash`); 284 slots match `build_features()` (`cls_Z_w20_freq_ratio`..`cls_P_w100_dec`), full 64-char SHA-256 (`test_08`). |
| 11 | P2 | Fail-closed checkpoint integrity (checksum, head names, no partial load) | **PASS_OFFLINE** | `neural_optimizer.py` (`checkpoint_version=2`, `output_head_names`, `checkpoint_checksum`, atomic commit after full validation). Rejects bad checksum, mismatched live schema, mismatched head names, and corrupt JSON with zero partial mutation (`test_08`). |
| 12 | P3 | Real rollback check (vacuous `or True` removed) | **PASS_OFFLINE** | `test_remediation_suite.py` (`test_08`) asserts exact restoration of weights, biases, running means/stds, `schema_hash`, `output_head_names`, and `quarantined is False` after NaN injection, plus `False` when no snapshot exists. |
| 13 | P3 | History ingestion conflict vs exact-duplicate quarantine | **PASS_OFFLINE** | `run_analysis.py` keys round IDs by `(source_id, round_number)` with canonical SHA-256 fingerprint; separates `exact_duplicate_count` from `conflict_count` and quarantines conflicts (no silent last-write-wins) (`test_12`). |
| 14 | P3 | Explicit evaluation mode & promotion gate | **PASS_OFFLINE** | `intelligence_policy.py` (`EvaluationMode`: `DIAGNOSTIC`/`VALIDATION`/`FINAL_OOS`, `EvaluationReport`, `promotion_eligible()`); rejects non-OOS or incomplete reports (`test_14`). |
| 15 | P4 | Regression matrix, release-blocker tests & perf/memory benchmark | **PASS_OFFLINE** | `test_remediation_suite.py`: **26/26 PASS in 1.614s**. Benchmark (`fusion + ledger + cra`, 200 rounds with `tracemalloc`): `mean=1.442ms`, `p95=1.697ms`, `peak_mem=78.9KiB`. |
| 16 | P4 | Offline deterministic GitHub Actions CI workflow | **CODE_READY / PENDING_REMOTE_CI** | `.github/workflows/ci.yml` fixed (`re.compile(...)` for `compileall`) + static guard checking no `F35_ALLOW_CONFIG_ERRORS` and no vacuous boolean fallback; `test_remediation_suite` required (no `continue-on-error`). Remote 3.11/3.12 run pending push to GitHub. |

---

## Commit `72d6c177` Release-Blocker Closure Table (B1–B6)

| Blocker | Priority | Status | Root Cause & Fix | Offline Verification Evidence |
|---|---|---|---|---|
| **B1** | P0 | **CLOSED_OFFLINE (PENDING_REMOTE_CI)** | `.github/workflows/ci.yml` passed a raw `str` to `compileall.compile_dir(..., rx=...)`, throwing `AttributeError: 'str' object has no attribute 'search'` on Python 3.11/3.12. Fixed to `re.compile(r"(node_modules|\.git|__pycache__)")` and added static enforcement guards. | Local `compileall` snippet -> `COMPILEALL_OK`; `STATIC_GUARDS_OK`; `test_b1_compileall_uses_compiled_regex` **PASS**. Remote GitHub Actions run still pending push. |
| **B2** | P0 | **CLOSED_OFFLINE** | Silent ledger error swallowing replaced with `_record_ledger_fault(stage, error_msg)`, `get_ledger_health()`, `_ledger_faults` counters (`load`/`save`/`freeze`/`score`/`settle`), and `_ledger_healthy` flag. `_save_prediction_ledger()` returns `bool`; freeze/score/settle fail closed on fault or save failure without updating calibration or falling back to latest prediction. | `test_b2_b5_production_scoring_settlement_interleaving_and_faults` **PASS** (save fault marks `healthy=False`, increments `faults["save"] >= 1`, leaves `n` unchanged). |
| **B3** | P0 | **CLOSED_OFFLINE** | Removed all direct `T`/`M` fallback bypasses in `betting_manager.py` (Spell `T`-floor `sug`, Governor `gov_params.M`, AGM bypass `eff_M`, Cold Monitor `advised_t`, Auto-backtest `new_T`/`new_M`) and routed Telegram `/set_t`, `/set_m`, `/lock` through `_apply_authoritative_tm()`. Missing policy fails closed (`logger.error`, retains current T/M). | `test_b3_no_silent_env_override_or_tm_fallback_writes` **PASS** + full `grep` audit below. |
| **B4** | P0 | **CLOSED_OFFLINE** | Removed `F35_ALLOW_CONFIG_ERRORS` env override completely from `betting_manager.py`. Added `live_execution_gate()` in `intelligence_policy.py` and wired `can_execute_live_order()` into `_execute_bet_internal()`. Blocks live orders when `dry_run=True`, ledger unhealthy, or config has ERRORs (unless non-expired, hash-bound, ticketed override authorization is provided; never overrides hard shadow-isolation/CRA invariants). | `STATIC_GUARDS_OK` (`F35_ALLOW_CONFIG_ERRORS` count = 0); `test_b4_live_execution_gate_blocks_dry_run_errors_and_bad_overrides` **PASS**. |
| **B5** | P1 | **CLOSED_OFFLINE** | AST-extracted actual production `BettingManager` methods (`_record_ledger_fault`, `get_ledger_health`, `_save_prediction_ledger`, `_apply_authoritative_tm`, `can_execute_live_order`, `_intel_score_prediction`, `_intel_observe_settlement`) into `_BMHarness` and verified score-first, settle-first, duplicate delivery, repeated provider round IDs + restart recovery (`cal_state.json` persisted `n=2` -> `n=3`), missing predictions, and save faults. | `test_b2_b5_production_scoring_settlement_interleaving_and_faults` **PASS**. Full Flask runtime trace remains pending on Windows. |
| **B6** | P1 | **CLOSED_OFFLINE** | Removed 50-row cap from `run_analysis.py` conflict collection (`quarantine_records` stores all conflicts alongside 50-row `quarantine_sample` and `quarantine_total_count`). Added `ADJUDICATION_RULES`, `total_rows_seen`, `conflict_rate`, `max_conflict_rate`, `promotion_blocked`, `commit_sha`, `write_quarantine_artifact()`, and CLI flags `--quarantine-out`, `--max-conflict-rate`, `--fail-on-conflict` (exit code `2`). | `test_b6_full_uncapped_quarantine_artifact_and_promotion_block` **PASS** (75 conflicts > old 50-row cap, CLI exits `2`). |

---

## Audited `current_T` / `current_M` Write Inventory

- **`betting_manager.py` (all remaining direct assignments audited via `grep`):**
  - `1466–1467`: inside `_apply_authoritative_tm()` (single authoritative arbiter)
  - `2263–2264`: startup status restore (`strat.get(...)`)
  - `3086`: dry-run capital hierarchy init prior to startup autocal
  - `3127–3128`: preserving in-flight `_pre_T` / `_pre_M` across startup autocal
  - `3176–3178`: post-autocal sync
  - `6778–6780`: `apply_scaled_calibration` (`p["base_T"]`, `p["base_M"]`)
  - `7136`: `_lock_sequence_contract` hard defensive clamp to `_sequence_M_contract`
- **`chartpro995.py` (internal engine lifecycle writes, unchanged outside remediation scope):**
  - `1387–1388`, `2588–2589`, `2598`, `2613–2614`, `2618`, `2656`, `3037`, `3503–3504`, `3612`, `3660`, `3663`, `3720`, `4080`, `4369`, `4374`.

---

## Release Gates 1–5

| Gate | Requirement | Status | Blocking Item(s) |
|---|---|---|---|
| **Gate 1: Offline Integrity** | `py_compile`, `compileall` regex, static guards, canonical identity, ledger conflict/restart/fault checks, NRO manifest/checksum/head checks, shadow isolation, live execution gate, uncapped quarantine artifact, 26-test regression suite (zero vacuous tests) | **PASS_OFFLINE** | None (26/26 tests pass offline). |
| **Gate 2: Config Authority** | Resolve `config_enhanced.yaml` contradictions (`CFG-TM-002` ERROR, `CFG-SHAD-001` ERROR, `CFG-SEC-001` `open_registration: true`, `CFG-SIZE-001/002`, `CFG-FUS-001/002`) | **BLOCKED (USER DECISION)** | User must choose intended policy in `config_enhanced.yaml` before live startup gate passes. |
| **Gate 3: Full-History Data Audit** | Run `full_history_audit.py` read-only on production 210k+ dataset and record checksum, gaps, rewinds, conflicts | **PENDING_LIVE_DATA** | Real `aviator_data.db` / `round_data/all_rounds.jsonl` absent from container. |
| **Gate 4: Live Runtime Trace & OOS Evaluation** | Windows Flask runtime trace of `BettingManager` (`_intel_tick`, `_intel_score_prediction`, restart recovery, 284-feature NRO build latency) + untouched chronological `FINAL_OOS` evaluation (`OC-09`, `OC-13`, `OC-25`, `OC-28`) | **PENDING_WINDOWS_RUNTIME** | Requires local `.venv` with Flask + real dataset. |
| **Gate 5: Remote CI Green** | `.github/workflows/ci.yml` passing on GitHub Actions (`3.11` & `3.12`) | **PENDING_REMOTE_CI** | Requires pushing commits to remote repository. |

---

## Open Cards Retained (Unchanged Fail-Closed Defaults)

- **`OC-09` — Fusion Probability Calibration:** `p_hat` remains explicitly labeled `uncalibrated_sigmoid_heuristic`. Keep `intelligence.fusion.shadow_mode: true` and `require_calibrated_probability=True` on any EV/calibration boundary until validated OOS on real 210k+ rounds.
- **`OC-13` — Signal Correlation & Ablation:** Pairwise correlation and module ablation require real 210k+ rounds. Unwired modules (`A6_WHALE`, `A9_P2_QUALITY`, `A10_EV`) remain disabled.
- **`OC-14` — `config_enhanced.yaml` Contradictions:** Still intentionally unedited pending operator confirmation (`CFG-TM-002` ERROR `M=10 < 11`, `CFG-SHAD-001` ERROR `shadow_mode=True` with `apply_*=True`, `CFG-SEC-001` `open_registration=True`, `CFG-UNIT-001`, `CFG-SIZE-001/002`, `CFG-FUS-001/002/003`).
- **`OC-21` — Full-History Production Data Audit:** Run `python full_history_audit.py --input round_data/all_rounds.jsonl --output reports/history_audit.json` locally on Windows before real-data replay.
- **`OC-25` — Multiple-Testing & Holdout Discipline:** Phase 1B holdout remains untouched (`holdout looks = 0`).
- **`OC-28` — Full Live Runtime Latency:** Pure-logic `fusion + ledger + cra` micro-benchmark is `mean=1.442ms` / `p95=1.697ms` / `78.9KiB` (with `tracemalloc`). End-to-end Flask + Playwright + disk I/O latency must be profiled on Windows.

## Verification Log (Offline Container)
- `python3 -m py_compile prediction_ledger.py intelligence_policy.py module_fusion.py betting_manager.py neural_optimizer.py run_analysis.py config_validator.py full_history_audit.py test_remediation_suite.py` -> **PY_COMPILE_OK (exit 0)**
- `compileall.compile_dir(".", quiet=1, rx=re.compile(r"(node_modules|\.git|__pycache__)"))` -> **COMPILEALL_OK (exit 0)**
- CI static guards (`F35_ALLOW_CONFIG_ERRORS` absent from `betting_manager.py`; vacuous `"or True"` absent from `test_remediation_suite.py`) -> **STATIC_GUARDS_OK (exit 0)**
- `python3 -m unittest test_remediation_suite -v` -> **Ran 26 tests in 1.614s — OK** (`[BENCHMARK #28] fusion+ledger+cra over 200 rounds: mean=1.442ms p95=1.697ms peak_mem=78.9KiB`)
- `python3 config_validator.py --config config_enhanced.yaml` -> **Valid: False** (expected: 2 `ERROR`, 9 `WARN`, 1 `INFO`; hash `24acf5a2510cba92`; `EXIT=0`)
