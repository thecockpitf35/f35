# TheCockpit_f35 — Remediation Certification & Open Cards (Issues 1–29 & `issues2.txt`)

> **Scope & Honesty Note:** This container runs pure Python 3.11 stdlib only (`flask`, `yaml`, `numpy`, `pandas`, `pytest` are absent) and does **not** contain the production 210k+ history (`aviator_data.db` / `round_data/all_rounds.jsonl`) or a remote GitHub Actions runner. All code-level changes were verified offline with `python3 -m py_compile`, `config_validator.py`, and the 21-test pure-stdlib regression suite `test_remediation_suite.py` (**21/21 PASS, 0.491s**, zero vacuous assertions). No live profitability, real-data replay, or remote CI claims are fabricated. `/research/phase1b/` (holdout looks = `0`) and `/config_enhanced.yaml` were left untouched.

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
| 15 | P4 | 15-case deterministic regression matrix & perf/memory benchmark | **PASS_OFFLINE** | `test_remediation_suite.py`: 21/21 PASS in `0.491s`. Benchmark (`fusion + ledger + cra`, 200 rounds with `tracemalloc`): `mean=1.605ms`, `p95=2.823ms`, `peak_mem=77.6KiB`. |
| 16 | P4 | Offline deterministic GitHub Actions CI workflow | **CODE_READY / PENDING_REMOTE_CI** | `.github/workflows/ci.yml` created (Python 3.11 & 3.12, `compileall`, `test_remediation_suite`, informational `config_validator`). Remote execution pending push to GitHub. |

---

## Release Gates 1–5

| Gate | Requirement | Status | Blocking Item(s) |
|---|---|---|---|
| **Gate 1: Offline Integrity** | `py_compile`, canonical identity, ledger conflict/restart checks, NRO manifest/checksum/head checks, shadow isolation, config contradiction detection, 15-case regression suite (zero vacuous tests) | **PASS** | None (21/21 tests pass offline). |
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
- **`OC-28` — Full Live Runtime Latency:** Pure-logic `fusion + ledger + cra` micro-benchmark is `p95=2.823ms` / `77.6KiB` (with `tracemalloc`). End-to-end Flask + Playwright + disk I/O latency must be profiled on Windows.

## Verification Log (Offline Container)
- `python3 -m py_compile prediction_ledger.py intelligence_policy.py module_fusion.py betting_manager.py neural_optimizer.py run_analysis.py config_validator.py full_history_audit.py test_remediation_suite.py` -> **exit 0**
- `python3 -m unittest test_remediation_suite -v` -> **Ran 21 tests in 0.491s — OK** (`[BENCHMARK #28] mean=1.605ms p95=2.823ms peak_mem=77.6KiB`)
- `python3 config_validator.py --config config_enhanced.yaml` -> **Valid: False** (expected: 2 `ERROR`, 9 `WARN`, 1 `INFO`; hash `24acf5a2510cba92`)
