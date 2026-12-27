# F-35 Cockpit Dashboard Audit, Refinement, Performance Optimisation & Launch Readiness Report

**System:** THE COCKPIT — F-35 Aviator Automation System (`https://github.com/thecockpitf35/f35`)  
**Work Order Type:** Enhancement & integration refinement (NOT a dashboard redevelopment)  
**Config Integrity:** `config_enhanced.yaml` **unmodified** (`sha256: 8ee8ef23b4985909a342ec782008e8dce0515a0dcc31615296ddb8d833a86c72`)  
**Scope Preserved:** Existing layouts, F-35 Tactical Radar HUD, dual-panel flight deck, audio/TTS, Telegram broadcast modal, 6 lower gauges, AGM Analytics charts, Live Operations Dash, SSE streaming, single-flight state cache, ring buffers, coalescing scheduler, RBAC/security, and dry-run isolation remain intact.

---

## 0. Helper-Agent Review Reconciliation (Commit `7f0da5ab`)

The attached helper-agent review (`Paste_December_27__2026_-_12_22PM`) evaluated GitHub commit **`7f0da5abc3298e3fa8bc655edec8884f728dff3f`** and recommended executing the Configuration Reconciliation & Backtest Fidelity Rejoinder.

| Item from Helper-Agent Review | Current Workspace Status |
|---|---|
| Secondary-panel dry-run rejection semantics | **Already pushed & CI green** on commit `7f0da5ab`. |
| Config Reconciliation & Backtest Fidelity Rejoinder (`betting_manager.py`, `config_validator.py`, `backtest_a4.py`, `backtest_harness.py`, `backtest_governor.py`, `test_config_and_backtest_fidelity.py`, `docs/CONFIG_RECONCILIATION_REPORT.md`, `docs/BACKTEST_FIDELITY_REPORT.md`) | **Implemented & verified locally (uncommitted)** in the immediately preceding turn; included in this turn's regression pass (**96/96** combined + **7/7** `test_dashboard_reliability`). |
| `config_enhanced.yaml` edits (`CFG-TM-003`, `CFG-SOLV-001/002`, `CFG-TM-004/005`, `CFG-UNIT-001`, `CFG-SCALE-001`, `CFG-SIZE-002`) | **Pending explicit user approval** — file deliberately left untouched (`Valid: True`, 0 ERROR / 8 WARN / 1 INFO). |
| Full historical replay (`210k`/`116k` datasets), `test_capital_risk_harmony` (requires `flask`), Git commit & push | **Requires Windows `.venv` / local repository** — no `.git` directory, `flask`, `dash`, `plotly`, `numpy`, `pandas`, `yaml`, or production `round_data/all_rounds.jsonl` exist in this container. |

---

## 1. Reconciliation Table — Previous Audit Claims & Newly Discovered Defects

Classifications: `Confirmed defect`, `Partially addressed`, `Already resolved`, `Not reproducible`, `Architectural limitation`, `Requires live-runtime verification`.

| ID / Area | Claim / Issue | Classification | Evidence & Current Status |
|---|---|---|---|
| `DASH-001` | AGM feed health, failure/stale tracking, recovery (`chartpro995.py`) | **Already resolved** (enhanced) | `_FeedHealthTracker` verified by `test_dash001_feed_health_failure_stale_and_recovery` (pass). Further enhanced with `runtime_paths.status_path` resolution & `>45s` / `>20s` staleness gating. |
| `DASH-002` | Row/render bounds & callback telemetry (`chartpro995.py`) | **Already resolved** | `_clamp_period`, `_clamp_points_limit`, `_CallbackTelemetry` verified by `test_dash002_bounds_and_callback_telemetry` (pass). |
| `DASH-003` | Coalescing refresh scheduler (`chartpro995.py`) | **Already resolved** | `_CoalescingScheduler` verified by `test_dash003_coalescing_scheduler_runs_single_followup_at_latest_version` (pass). |
| `DASH-004` | SSE monotonic IDs, no-buffer headers, resync, diagnostic `/` (`dashboard_server.py`) | **Already resolved** (enhanced) | Verified 7/7 in `test_dashboard_reliability` (with `dist/` temporarily absent for diagnostic-root check). SSE `push_key` now also tracks `health_state`, `lifecycle_state`, `actionable`, `decision_id`, `effective_p1_action`, `effective_p2_action`. |
| `DASH-005` | Single-flight state cache avoiding stampede (`dashboard_server.py`) | **Already resolved** | Verified by `test_dash005_single_flight_no_stampede_and_timeout_stale` (pass). |
| `DASH-006` | Fail-fast dependency check & smoke override (`chartpro995.py`) | **Already resolved** | Verified by `test_dash006_startup_fails_fast_without_deps_and_flags_smoke_override` (pass). |
| `DASH-OC-001..005` | Open remediation cards (Live Dash `/healthz`, full browser smoke, live soak, AGM/Cockpit parity) | **Partially addressed / Requires live-runtime verification** | Unified decision contract, staleness gating, preview relabeling, and startup URL/dry-run posture printing are implemented. Live Operations (`8050`) still lacks a dedicated `/healthz` endpoint (documented below as P2 follow-up), and real Flask/Dash browser soak requires Windows `.venv`. |
| `NEW-P0-01` | `betting_manager.py` published `BET` BEFORE balance protection check, panel check, and final execution gate | **Confirmed defect → Fixed** | Pre-execution publish now emits `STANDBY` / `EVALUATING_NEXT_ROUND` / `CAPITAL_AUTHORIZED`. Final authoritative `save_status()` executes post-gate at end of `_handle_round_end_background()`. |
| `NEW-P0-02` | `betting_manager.py` called `publish_signal()` 3× per `save_status()` with fake `1.0` fallback stake on `STANDBY` | **Confirmed defect → Fixed** | Unified into **one** atomic `build_authoritative_decision_snapshot()` embedded in `betting_status.json` and passed once to `publish_signal()`. |
| `NEW-P0-03` | `dashboard_server.py` had contradictory thresholds: `SIGNAL_FRESH_SECONDS = 120.0` vs `SIGNAL_STALE_SECONDS = 20.0` | **Confirmed defect → Fixed** | Both aligned to `DEFAULT_SIGNAL_STALE_SECONDS` (`20.0s`) via shared `decision_contract.py`. |
| `NEW-P0-04` | `dashboard_server.py` allowed stale `signal_state.json` `BET` to override `betting_status.json` `WAIT` | **Confirmed defect → Fixed** | `_build_state_uncached()` blocks stale and `manual_test_ingest` overrides; `evaluate_dashboard_freshness()` forces `WAIT` when non-actionable. Verified in integration test. |
| `NEW-P0-05` | `dashboard_server.py` `/api/rounds` POST test ingest overwrote live `signal_state.json` | **Confirmed defect → Fixed** | Writes isolated `test_signal_state.json` tagged `"source": "manual_test_ingest", "simulated": True`. Verified in integration test. |
| `NEW-P0-06` | `dashboard_server.py` `/api/ack` accepted missing/stale `decision_id` with minimal validation | **Confirmed defect → Fixed** | Replaced with `validate_and_build_ack_record(..., require_actionable=True)` checking `panel`, `decision_id`, `target_round`, actionability, and `actual_stake`; emits `operator_ack_reported` audit event; added `GET /api/acks`. |
| `NEW-P0-07` | `chartpro995.py` ignored `F35_SIGNAL_PATH`, omitted staleness gate, and framed forecasts like live directives | **Confirmed defect → Fixed** | `update_status()` and `_update_hunter_banner()` resolve paths via `runtime_paths.status_path`, enforce `>45s` / `>20s` staleness gating (`WAIT (STALE)`), default `dry_run=True`, and explicitly label previews `Analytical Preview (Not a Wager Directive)` / `SHADOW PREVIEW` / `NOT A DIRECTIVE`. |
| `NEW-P1-01` | `F35CockpitDashboard.tsx` had hardcoded `currentRound=1042`, fake `multCurve`, shared `ackPlaced`, optimistic ack ignoring errors, fake `LOGGED TO LEDGER` copy, stale closures, local balance mutation on live telemetry, hardcoded `(>15s)` banner, and visible test controls | **Confirmed defect → Fixed** | Replaced with authoritative `decision_contract` fields, separated `COMPLETED #X → TARGET #Y`, `Decision Evidence & Safety Audit` panel, independent `p1Ack`/`p2Ack` confirmed only on HTTP 200 (`OPERATOR ACK RECORDED (UNVERIFIED)`), optional actual stake input, ref-safe event handler, dynamic `staleThresholdSec`, and collapsed Dev/Test controls labeled `SIMULATION ONLY`. |
| `NEW-P1-02` | `App.tsx` duplicated `/api/rounds?limit=250` polling on `f35` tab, ignored `freshness.actionable`, flipped `dryRun` optimistically in `catch`, exposed misleading local-only `AUTO-BET` toggle & global simulation bar | **Confirmed defect → Fixed** | Skips `/api/rounds` polling when `activeTab === 'f35'`, throttles header `/api/state` poll to `10s` on `f35` (`2.5s` elsewhere), honors `freshness.actionable`, reports server errors instead of flipping `dryRun`, renders read-only `ENGINE AUTO-BET: ON/OFF` when connected to live backend, gates simulation bar behind toggle, and labels simulator Telegram replies `[LOCAL SIMULATOR — NOT SENT TO BOT]`. |
| `NEW-P2-01` | Live Operations Dash (`8050`) does not expose a dedicated `/healthz` endpoint | **Architectural limitation** | Noted in `cockpit_launcher.py` startup output; port readiness check remains active. Can be added in a future Flask-server route hook on `live_telemetry_dash.py` when Dash runtime is available for verification. |
| `NEW-P2-02` | `test_dashboard_reliability.py` diagnostic-root test expects `dist/` to be absent | **Not reproducible when `dist/` unbuilt; expected once `npm run build` runs** | When `dist/index.html` exists, `/` correctly serves the built React app instead of the 503 missing-build diagnostic page. Verified 7/7 pass with `dist/` moved aside temporarily, then restored `dist/`. |

---

## 2. Files Created / Modified

- **New:**
  - `decision_contract.py` — Pure-stdlib shared authoritative decision snapshot builder, SHA-256 integrity hash, consistency validator, centralised 6-state freshness/fail-safe evaluator, independent manual operator acknowledgement validator, and AGM preview formatter.
  - `test_dashboard_contract_and_freshness.py` — 9-test stdlib unit, integration, source-contract, and latency micro-benchmark suite.
  - `docs/DASHBOARD_AUDIT_AND_LAUNCH_REPORT.md` — This report.
- **Modified:**
  - `betting_manager.py` — Crash-detection timing stamps, unified single atomic `build_authoritative_decision_snapshot()` publish in `save_status()`, pre-execution `EVALUATING_NEXT_ROUND` guard, final post-gate `save_status()` call.
  - `dashboard_server.py` — Aligned `20.0s` thresholds, unified `freshness`/`decision`/`decision_validation`/`completed_round_number`/`target_round_number` in `/api/state`, fail-closed `/healthz`, isolated `test_signal_state.json` on `/api/rounds` POST, validated `/api/ack` + new `GET /api/acks`, extended SSE `push_key`.
  - `live_telemetry_dash.py` — Consumes authoritative `freshness` & `decision`, displays `AUTHORITATIVE DECISION · ID · COMPLETED → TARGET`, forces `WAIT · <health_state>` when non-actionable, surfaces blocking reasons.
  - `chartpro995.py` — `runtime_paths.status_path` resolution, staleness gates, preview-only relabeling (`Analytical Preview (Not a Wager Directive)` / `SHADOW PREVIEW` / `NOT A DIRECTIVE`).
  - `cockpit_launcher.py` — Prints explicit `/healthz` URLs and `F35_ALLOW_LIVE_MODE` dry-run lock posture at startup.
  - `src/F35CockpitDashboard.tsx` — Authoritative contract consumption, 6 health states & 4 lifecycle states, Completed vs Target round display, crash-to-publish & publish-to-display latency, Decision Evidence & Safety Audit panel, independent HTTP-200-verified `p1Ack`/`p2Ack` with optional actual stake, closure-safe refs, dynamic staleness limit, gated local dev controls.
  - `src/App.tsx` — Eliminated duplicate `/api/rounds` polling on `f35` tab, aligned `isSignalCurrent` with `freshness.actionable`, fixed optimistic `dryRun` catch flip, read-only `ENGINE AUTO-BET` when live, gated Test/Sim Bar, `[LOCAL SIMULATOR — NOT SENT TO BOT]` replies.

---

## 3. Verification Results (Executed in This Environment)

| Check | Command | Result |
|---|---|---|
| Python syntax compile | `python3 -m py_compile decision_contract.py betting_manager.py dashboard_server.py live_telemetry_dash.py chartpro995.py cockpit_launcher.py test_dashboard_contract_and_freshness.py` | **Exit 0** |
| Combined stdlib regression suite | `python3 -m unittest test_dashboard_contract_and_freshness test_module_fusion_contract test_remediation_suite test_config_and_backtest_fidelity test_p0_upgrade_roadmap` | **96/96 OK** (5.484s) |
| Existing dashboard reliability suite (with `dist/` temporarily absent for diagnostic-root assertion, then restored) | `python3 -m unittest test_dashboard_reliability -v` | **7/7 OK** (0.462s) |
| Total offline Python tests passing | Combined above | **103/103 OK** |
| Strict config validation | `python3 config_validator.py --config config_enhanced.yaml --strict` | **Exit 0 — Valid: True** (0 ERROR, 8 WARN, 1 INFO) |
| Protected config SHA-256 | `sha256sum config_enhanced.yaml` | `8ee8ef23b4985909a342ec782008e8dce0515a0dcc31615296ddb8d833a86c72` (**unchanged**) |
| TypeScript check | `npm run lint` (`tsc --noEmit`) | **Exit 0 — 0 errors** |
| Production frontend build | `npm run build` (`vite build`) | **Exit 0** — built `dist/assets/index-DHN35qC9.js` (588.11 kB, gzip 166.34 kB) in 1.34s |

---

## 4. Performance Measurements

- **`decision_contract` snapshot build + freshness evaluation micro-benchmark (1,000 iterations, Python 3.11 stdlib):**
  - `mean = 0.0818 ms` | `p50 = 0.0693 ms` | `p95 = 0.1361 ms` | `p99 = 0.2624 ms` | `max = 0.5216 ms`
  - Well under the `5.0 ms` p95 assertion in `test_contract_latency_micro_benchmark`.
- **Previous fusion+ledger+CRA 200-round benchmark (`test_module_fusion_contract`):**
  - `mean = 2.181 ms` | `p95 = 2.741 ms` | `peak_mem = 79.5 KiB`
- **Frontend request reduction (`App.tsx` on `f35` tab):**
  - Removed duplicate `/api/rounds?limit=250` fetch on `f35` tab (previously fired every `5s` alongside `F35CockpitDashboard` SSE).
  - Reduced redundant `/api/state` header poll interval on `f35` tab from `5000 ms` → `10000 ms` (`2500 ms` on non-`f35` tabs).
- **Frontend bundle note:** Vite reports one non-fatal chunk-size advisory (`588.11 kB > 500 kB`). Code-splitting can be considered later if needed.

---

## 5. Open P0 / P1 / P2 Status & Limitations

- **P0 (Launch Blockers):** **0 open code defects.** All 7 backend P0 findings (`NEW-P0-01`..`07`) are fixed and covered by offline tests.
- **P1 (Operational Safety / UX):** **0 open code defects.** `NEW-P1-01` and `NEW-P1-02` are fixed and TypeScript/Vite verified.
- **P2 (Follow-ups / Environment-dependent verification):**
  1. Live Flask/Dash runtime verification in Windows `.venv` (real SSE reconnect, multi-tab focus, `test_capital_risk_harmony`, full 210k/116k dataset backtest replay, 24h–72h dry-run soak).
  2. Optional `/healthz` endpoint on `live_telemetry_dash.py` (port `8050`).
  3. Approve or decline the 8 WARN items in `config_enhanced.yaml` (documented in `docs/CONFIG_RECONCILIATION_REPORT.md`).
  4. Optional Vite code-splitting for the 588 kB bundle warning.

**Honesty boundary:** No live browser session, Flask server, Dash server, Telegram API, broker DOM, or production `all_rounds.jsonl` dataset was executed in this container.

---

## 6. Windows PowerShell Launch & Verification Commands

Run from your project root with `.venv` active (keeps `dry_run: true` and `F35_ALLOW_LIVE_MODE` locked off):

```powershell
# 1. Activate venv & confirm strict config + dry-run lock
.\.venv\Scripts\Activate.ps1
$env:F35_ALLOW_LIVE_MODE = "false"
python config_validator.py --config config_enhanced.yaml --strict

# 2. Run full offline + Flask test suites (including test_capital_risk_harmony)
python -m unittest test_dashboard_contract_and_freshness test_module_fusion_contract test_remediation_suite test_config_and_backtest_fidelity test_p0_upgrade_roadmap test_capital_risk_harmony -v

# 3. Run dashboard_reliability (only when verifying missing-dist diagnostic check, skip if dist/ already built)
# python -m unittest test_dashboard_reliability -v

# 4. Build UI (if source changed) and launch all local dashboards
npm run build
python cockpit_launcher.py --open

# 5. Optional: launch with browser scraper in dry-run mode
python cockpit_launcher.py --with-scraper --open

# 6. Health checks (in a second PowerShell window)
Invoke-RestMethod http://127.0.0.1:5000/healthz | ConvertTo-Json -Depth 4
Invoke-RestMethod http://127.0.0.1:8051/healthz | ConvertTo-Json -Depth 4

# 7. Graceful authenticated shutdown
python cockpit_launcher.py --stop
```

---

## 7. Dashboard URLs, Health Checks & Log Locations

| Service | Default URL | Health Endpoint | Log File |
|---|---|---|---|
| F-35 Tactical Cockpit (UI + API + SSE) | `http://127.0.0.1:5000` | `http://127.0.0.1:5000/healthz` | `logs\dashboard_server.log` |
| Live Operations Dash | `http://127.0.0.1:8050` | Port check only (no `/healthz` yet) | `logs\live_telemetry_dash.log` |
| AGM Analytics (`chartpro995`) | `http://127.0.0.1:8051` | `http://127.0.0.1:8051/healthz` | `logs\chartpro995.log` |
| Round Scraper (optional `--with-scraper`) | — | — | `logs\scraper_rebuilt.log` |

**Key Runtime Files & Audit Logs:**
- `betting_status.json` — authoritative engine status containing embedded `"decision"` snapshot (`f35.decision.v1`).
- `signal_state.json` — atomic signal mirror synchronized to the same `decision_id`.
- `test_signal_state.json` — isolated manual test-ingest preview (never read as live directive).
- `acks_ledger.jsonl` (served by `GET /api/acks`) — independent P1/P2 operator-reported acknowledgements (`verification_status: "operator_reported"`).
- `.security\launcher.json` — managed launcher PID manifest.
- Security audit trail — emits `operator_ack_reported` events via `security_manager.audit_event`.

---

## 8. 12-Point Launch Handover Checklist

1. **Files changed:** Listed in Section 2.
2. **Verified previous audit findings:** Reconciled in Section 1 (`DASH-001..006`, `DASH-OC-001..005`).
3. **New issues uncovered:** `NEW-P0-01..07`, `NEW-P1-01..02`, `NEW-P2-01..02`.
4. **Fixes applied:** Authoritative decision contract, fail-safe freshness gate, round causality separation, Decision Evidence panel, independent HTTP-200 operator acks, isolated test ingest, AGM preview labeling, polling de-duplication, closure fixes.
5. **Preserved functionality:** All existing HUD/radar, dual panels, audio/TTS, Telegram modal, 6 gauges, Dash charts, SSE, single-flight cache, ring buffers, coalescing scheduler, RBAC, and dry-run lock preserved.
6. **Test results:** **103/103** Python tests passing (96/96 combined + 7/7 `test_dashboard_reliability`), `config_validator.py --strict` Valid: True, `npm run lint` 0 errors, `npm run build` OK.
7. **Performance measurements:** `decision_contract` mean `0.0818 ms`, p95 `0.1361 ms` (1,000 iters); fusion+ledger+CRA p95 `2.741 ms`; duplicate `/api/rounds` polling removed on `f35` tab.
8. **Limitations:** Offline container lacks Flask/Dash/Plotly/NumPy/pandas/YAML, `.git`, and production `all_rounds.jsonl`; live-browser soak and `test_capital_risk_harmony` must run in Windows `.venv`.
9. **P0 / P1 / P2 status:** 0 open P0, 0 open P1, 4 tracked P2/runtime follow-ups (Section 5).
10. **Windows PowerShell commands:** Exact commands in Section 6.
11. **URLs & health checks:** Exact endpoints in Section 7.
12. **Monitoring & log locations:** Exact paths in Section 7.

---

## 9. Final Take-Off Gate — Authoritative Safety Authorization Audit

**Status:** Offline safety-authorization hardening **PASS**; **NOT launch-ready** until live dry-run browser testing and Windows `.venv` runtime tests complete.

### 9.1 Authorization Inconsistencies Found & Fixed
1. **Unchecked execution gates in `betting_manager.py` `save_status()`**: `risk_restrictions` previously listed `profit_target_locked`, `stop_loss_locked`, `tail_lock_active`, and `settlement_guard_frozen`, yet `p1_authorized` omitted `panel1_enabled`, `is_profit_target_locked`, `is_stop_loss_locked`, `session_active`, `tail_lock_active`, `exec_adapter.can_prepare("P1")`, CRA `STOP`/`FREEZE`/`NO_NEW_SEQUENCE`/`max_stake<=0`, solvency/`min_stake`, and exact post-gate stake clamping; `p2_authorized` omitted `is_profit_target_locked`, `is_stop_loss_locked`, `session_active`, `tail_lock_active`, `exec_adapter.can_prepare("P2")`, CRA secondary denials (`HIGH`/`EXTREME`/`risk_budget_fraction < 0.50`/`allow_secondary=False`/`WAIT`), combined P1+P2 solvency, `min_stake`, and exact post-gate stake clamping.
2. **Legacy `status_data["last_signal"]` / `last_stake` contradiction**: `save_status()` previously wrote raw `self.last_signal` / `self.last_stake` even when a safety gate suppressed P1 to `WAIT`. Now synced to `p1_action` / `p1_approved_stake` when P1 is blocked (raw signal preserved in `decision.strategy_recommendation.raw_signal`).
3. **Post-gate stale state in `run_primary_task()` / `run_secondary_task()`**: Gate rejection and `UNKNOWN` lock paths did not clear `self.last_signal` / `self.sec_current_stake` or record exact post-gate stakes. Added `_last_p1_authorized_stake` and `_last_p2_authorized_stake` (`None` = not overridden this round; `0.0` = suppressed; `>0` = exact whole-KES authorized stake) and cleared stale state on every rejection/UNKNOWN path.
4. **Pre-execution manual-mode leak**: Line `10558` previously published `BET` / `DECISION_READY` before safety gates ran when `auto_bet_enabled=False`. Now unconditionally publishes `STANDBY` / `stake=0.0` / `EVALUATING_NEXT_ROUND` until `save_status()` publishes the final gated decision.
5. **Missing blocking-restriction enforcement in `decision_contract.py`**: `build_authoritative_decision_snapshot()`, `validate_decision_consistency()`, `evaluate_dashboard_freshness()`, and `validate_and_build_ack_record()` did not enforce canonical blocking codes inside `risk_restrictions`. Added single-source-of-truth tuples (`INFORMATIONAL_RESTRICTIONS`, `GLOBAL_BLOCKING_RESTRICTIONS`, `PANEL1_BLOCKING_RESTRICTIONS`, `PANEL2_BLOCKING_RESTRICTIONS`) so no blocking restriction can coexist with an actionable `BET`, while keeping `"dry_run_virtual_mode"` and absent advisory engines (`fusion`, `hunter`, missing/inactive `tail_lock`) non-blocking.
6. **Per-panel actionability & blocking visibility**: `evaluate_dashboard_freshness()` and `dashboard_server.py` now emit `p1_actionable`, `p2_actionable`, `p1_blocking_reasons`, `p2_blocking_reasons`, and `global_safety_blocks`; `src/F35CockpitDashboard.tsx` displays per-panel blocking reasons on each windscreen when independently blocked to `WAIT`.

### 9.2 Exact Files Changed
- `/decision_contract.py` — Canonical blocking vs informational restriction tuples, `classify_blocking_restrictions()`, `risk_restrictions` included in `compute_decision_integrity_hash()`, fail-safe enforcement in snapshot builder / validator / freshness evaluator / ack validator, per-panel `blocking_reasons` and `p1_actionable`/`p2_actionable`.
- `/betting_manager.py` — Added `_last_p1_authorized_stake` / `_last_p2_authorized_stake`, extracted single-source `_evaluate_panel_authorizations()`, wired `save_status()` to it, prevented legacy `last_signal`/`last_stake` contradictions, prevented pre-gate manual-mode `BET` leak, and cleared stale state on P1/P2 gate suppression & `UNKNOWN` paths.
- `/dashboard_server.py` — Propagated `p1_actionable` and `p2_actionable` in cached and uncached state responses.
- `/src/F35CockpitDashboard.tsx` — Displayed per-panel `blocking_reasons` in Panel 1 and Panel 2 `WAIT` banners.
- `/test_safety_authorization_gate.py` — New pure-stdlib regression suite exercising the real extracted `BettingManager._evaluate_panel_authorizations` and `save_status` methods plus `decision_contract.py` across every mandatory gate independently, multi-gate combinations, stake flooring/capping, and dry-run/advisory isolation.
- `/docs/DASHBOARD_AUDIT_AND_LAUNCH_REPORT.md` — Added this Section 9.

`config_enhanced.yaml` was **not modified** (SHA-256 verified unchanged: `8ee8ef23b4985909a342ec782008e8dce0515a0dcc31615296ddb8d833a86c72`). Strategy logic, T/M policy, capital-allocation policy, and dry-run isolation are preserved; real-money execution remains disabled.

### 9.3 Offline Verification Results
- `python3 -m py_compile decision_contract.py betting_manager.py dashboard_server.py test_safety_authorization_gate.py test_dashboard_contract_and_freshness.py` — **exit 0**
- `python3 -m unittest test_safety_authorization_gate test_dashboard_contract_and_freshness test_module_fusion_contract test_remediation_suite test_config_and_backtest_fidelity test_p0_upgrade_roadmap -v` — **108/108 OK** (`5.638s`)
- `python3 -m unittest test_dashboard_reliability -v` (with `dist/` temporarily moved aside for the diagnostic-root assertion, then restored) — **7/7 OK** (`0.454s`)
- Total offline Python tests passing: **115/115**
- `python3 config_validator.py --config config_enhanced.yaml --strict` — **Valid: True** (`0 ERROR / 8 WARN / 1 INFO`, unchanged pre-existing warnings)
- `sha256sum config_enhanced.yaml` — `8ee8ef23b4985909a342ec782008e8dce0515a0dcc31615296ddb8d833a86c72`
- `tsc --noEmit` (`lint_applet`) — **0 errors**
- Production frontend build (`compile_applet`) — **Build succeeded**

### 9.4 Mandatory Remaining Verification (Cannot Run in This Container)
This offline container lacks Windows `.venv` dependencies (`Flask`, `Dash`, `Plotly`, `NumPy`, `pandas`, `PyYAML`, browser/Selenium driver), `.git`, and the production `round_data/all_rounds.jsonl` dataset. **Do NOT treat offline unit tests as launch approval.** Before launch, execute in Windows `.venv`:
1. `test_capital_risk_harmony` and full historical dataset replay against `round_data/all_rounds.jsonl`.
2. Live Flask/Dash runtime startup and SSE latency check.
3. End-to-end **live dry-run browser test** covering crash detection → decision generation → dashboard display → independent P1/P2 operator acknowledgement (and verifying blocked-panel ack returns HTTP `409`).
4. Review the 8 pre-existing `config_validator.py --strict` warnings (`CFG-TM-003`, `CFG-SOLV-001`, `CFG-SOLV-002`, `CFG-TM-004`, `CFG-TM-005`, `CFG-UNIT-001`, `CFG-SCALE-001`, `CFG-SIZE-002`) before any real-money transition.

---

## 10. Final Safety Hardening — Fail-Closed Execution Adapter Readiness

**Status:** Execution-adapter fail-closed hardening **PASS** offline; **NO TAKE-OFF clearance** until Windows `.venv` dependencies, full test suite, and live dry-run browser checks pass.

### 10.1 Original Defect & Cause
In `betting_manager.py`, `_evaluate_panel_authorizations()` previously:
1. Wrapped `exec_adapter.can_prepare("P1")` and `exec_adapter.can_prepare("P2")` in `except Exception: pass`, silently continuing as ready if the adapter raised.
2. Skipped readiness checks entirely whenever `exec_adapter` was `None` or lacked a callable `can_prepare`.
3. Accepted truthy non-boolean or malformed return shapes without rejecting them.
4. Conflated non-`UNKNOWN` adapter denials (e.g. `PANEL_ORDER_IN_FLIGHT`) into `p1_unknown_order_lock` / `p2_unknown_order_lock`.
5. In `execute_bet()`, `self.exec_adapter.can_prepare(panel_id)` lacked structured exception/shape guarding and logged raw adapter reason text.

Interface verified in `/execution_adapter.py`: `ExecutionAdapter.can_prepare(panel_id: str) -> Tuple[bool, str]` returns `(True, "OK")` when clear, `(False, "PANEL_BLOCKED_UNKNOWN_ORDER(...)")` for `UNKNOWN` orders, or `(False, "PANEL_ORDER_IN_FLIGHT(...)")` for in-flight orders. State is independently keyed per panel (`"P1"` vs `"P2"`) inside `_active_by_panel`.

### 10.2 Exact Fail-Closed Correction
- **`/betting_manager.py` (`_evaluate_panel_authorizations`):** Replaced silent `try/except pass` with stateless inner helper `_check_panel_adapter_readiness(adapter, panel_id)` called fresh on every evaluation (zero caching / zero reuse of prior success):
  - Missing adapter or non-callable `can_prepare` → `ready=False`, `p{1,2}_adapter_unavailable`, `status="UNAVAILABLE"`.
  - Any exception from `can_prepare()` → `ready=False`, `p{1,2}_adapter_check_failed`, `status="EXCEPTION"`, logging **only** `type(exc).__name__` (never `str(exc)` secrets/credentials).
  - Malformed / non-2-tuple / non-strict-`bool` first element → `ready=False`, `p{1,2}_adapter_check_failed`, `status="INVALID_RESPONSE"`.
  - Explicit `(False, reason)` → `ready=False`, `p{1,2}_unknown_order_lock` if `"UNKNOWN"` in reason (preserving backward compatibility), else `p{1,2}_adapter_not_ready`, without echoing raw reason text in logs or payloads.
  - Strictly `(True, ...)` → `ready=True`, `status="READY"`.
  - Structured `adapter_readiness` metadata attached to `decision_evidence.p1_authority` and `decision_evidence.p2_authority`.
- **`/betting_manager.py` (`execute_bet`):** Wrapped `self.exec_adapter.can_prepare(panel_id)` with the same exception/shape fail-closed check (`ADAPTER_CHECK_FAILED`), safe class-name logging, and diagnostic event emission.
- **`/decision_contract.py`:** Added `p1_adapter_unavailable`, `p1_adapter_check_failed`, `p1_adapter_not_ready` to `PANEL1_BLOCKING_RESTRICTIONS` and `p2_adapter_unavailable`, `p2_adapter_check_failed`, `p2_adapter_not_ready` to `PANEL2_BLOCKING_RESTRICTIONS` so `build_authoritative_decision_snapshot()`, `validate_decision_consistency()`, `evaluate_dashboard_freshness()`, and `validate_and_build_ack_record()` all reject `BET` / non-zero `approved_stake` whenever adapter readiness is unestablished.

### 10.3 P1 / P2 Independence Guarantees
- `_check_panel_adapter_readiness()` executes separately for `"P1"` and `"P2"` with no shared readiness flag or cache.
- A P1 adapter failure (`UNAVAILABLE`, `EXCEPTION`, `INVALID_RESPONSE`, `DENIED`, `UNKNOWN_ORDER`) produces `WAIT`, `approved_stake=0.0`, `p1_actionable=False`, and HTTP `409` on P1 ack, while P2 remains eligible (`BET`) if P2's own adapter check and every other mandatory gate pass — and vice versa.
- Missing/unavailable `exec_adapter` blocks both panels independently (`p1_adapter_unavailable` + `p2_adapter_unavailable`).
- Advisory engines (`fusion`, `hunter`, missing/inactive `tail_lock`) remain non-mandatory, and `dry_run_virtual_mode` remains non-blocking.

### 10.4 Exact Files Changed
- `/decision_contract.py`
- `/betting_manager.py`
- `/test_safety_authorization_gate.py` (added `TestAdapterReadinessFailClosed` with 10 new test methods)
- `/docs/DASHBOARD_AUDIT_AND_LAUNCH_REPORT.md`

`config_enhanced.yaml` is byte-for-byte unchanged (`sha256: 8ee8ef23b4985909a342ec782008e8dce0515a0dcc31615296ddb8d833a86c72`). No git repository (`.git`) is present in this container, so no commit hash was created.

### 10.5 Verification Results (Exact & Honest)
**Passed in this container (228/228 unittest cases across 12 files):**
- `py_compile` on `decision_contract.py`, `betting_manager.py`, `execution_adapter.py`, `dashboard_server.py`, `test_safety_authorization_gate.py`, `test_dashboard_contract_and_freshness.py` — **exit 0**
- Core safety & dashboard suite (`test_safety_authorization_gate`, `test_dashboard_contract_and_freshness`, `test_module_fusion_contract`, `test_remediation_suite`, `test_config_and_backtest_fidelity`, `test_p0_upgrade_roadmap`) — **118/118 OK** (`7.685s`)
- `test_dashboard_reliability` (with `dist/` temporarily moved aside for the diagnostic-root assertion, then restored) — **7/7 OK** (`0.493s`)
- Additional offline unittest files: `test_double_entry_and_db_center` (**33**), `test_step6_injector_intelligence` (**11**), `test_step6_tier3_and_frozen_abort` (**7**), `test_telegram_health` (**34**), `test_telegram_pipeline` (**18**) — **103/103 OK**
- `config_validator.py --config config_enhanced.yaml --strict` — **Valid: True** (`0 ERROR / 8 WARN / 1 INFO`, unchanged pre-existing warnings)
- `sha256sum config_enhanced.yaml` — `8ee8ef23b4985909a342ec782008e8dce0515a0dcc31615296ddb8d833a86c72`
- `tsc --noEmit` (`lint_applet`) — **0 errors**
- Production frontend build (`compile_applet`) — **Build succeeded**

**Not run / blocked in this container (must run in Windows `.venv`):**
- **Missing `flask` (`ModuleNotFoundError: No module named 'flask'`):** `test_balance_and_lifecycle_audit.py`, `test_bulletproof_5kes_setup.py`, `test_capital_risk_harmony.py`, `test_chaos_step_intelligence.py`, `test_freeze_and_config_fixes.py`, `test_merged_cockpit_and_guards.py`, `test_profit_retention_and_locking.py`, `test_statistical_skepticism_suite.py`, `test_system_upgrades.py`.
- **Script-style / standalone harnesses (0 unittest cases discovered):** `test_agm.py`, `test_e_investigation.py`, `test_forensic_suite.py`, `test_governor.py`, `test_p2_compounding.py`, `test_p2_opportunistic.py`, `test_production_readiness_audit.py`, `test_ratio_staking.py`.
- **Timeout (>10s):** `test_ma_wave_study.py`.
- **Live runtime checks:** Live Flask/Dash startup, full `round_data/all_rounds.jsonl` replay, and end-to-end live dry-run browser test (crash detection → decision → dashboard display → independent P1/P2 acknowledgement & HTTP `409` on blocked panel).

---

## 11. Final Windows Ground Test — Environment Status, Resolved Items & Remaining Runbook

**Launch Decision:** **NO TAKE-OFF CLEARANCE** from this container. This workspace runs in an offline Linux gVisor container (`Linux localhost 4.19.0-gvisor x86_64`, Python `3.11.2`, stdlib-only, no `pip`, no `.venv`, no `.git`, empty `round_data/` — no `all_rounds.jsonl`, no Python `flask`/`dash`/`plotly`/`pandas`/`numpy`/`yaml`/`scipy`/`playwright`). All checks executable in this environment were run and recorded honestly below; mandatory Windows `.venv`, full historical replay, live Flask/Dash startup, and live dry-run browser checks remain **BLOCKED** and must be executed on the actual Windows workstation.

### 11.1 Complete Re-Investigation of Previously Timed-Out & Script-Style Tests
- **`test_ma_wave_study.py` (previously timed out at 10s):** **PASS — 6/6 OK (`12.976s` / `13.10s` wall, exit 0)** when executed with a 60s timeout. It was not hung; 10s was simply below its normal runtime.
- **8 script-style test files executed individually:**
  - `test_agm.py` — **PASS** (`exit=0`, `0.12s`).
  - `test_e_investigation.py` — **PASS (synthetic data only)** (`exit=0`, `1.64s`; generated an 89,587-round synthetic Aviator population — does **not** use `round_data/all_rounds.jsonl`).
  - `test_forensic_suite.py` — **PASS (synthetic fallback only)** (`exit=0`, `9.47s`; loaded `0` historical rounds and fell back to `generate_synthetic_stress_stream(n_rounds=1500, seed=42)`).
  - `test_p2_opportunistic.py` — **PASS** (`exit=0`, `0.07s`).
  - `test_ratio_staking.py` — **PASS** (`exit=0`, `0.14s`).
  - `test_p2_compounding.py` — **DEFECT FOUND & FIXED, then PASS (empty historical / synthetic stress):** Originally exited `1` (`0.11s`) with `KeyError: 'bootstrap_p_value'` at line 634 because `paired_bootstrap_test()` returned `{"median_delta": 0.0, "ci_95": (0.0, 0.0), "p_value": 1.0}` for `n < 2` instead of the normal schema containing `observed_mean_delta`, `bootstrap_median_delta`, `ci_95`, and `bootstrap_p_value`. Fixed line 86 of `/test_p2_compounding.py`; re-ran `python3 test_p2_compounding.py --stress-test` → **`exit=0`** (0 historical rounds in 7-point suite + 10,000-round synthetic stress test).
  - `test_governor.py` — **BLOCKED (missing dataset)** (`exit=1`, `0.05s`; `FATAL: No rounds loaded` — requires `round_data/all_rounds.jsonl`).
  - `test_production_readiness_audit.py` — **BLOCKED (missing `flask`)** (`exit=1`, `0.09s`; `ModuleNotFoundError: No module named 'flask'` via `security_manager.py:26`).

### 11.2 Previously Blocked Flask-Dependent Unittest Files (Confirmed Exact Errors)
All 9 remain **BLOCKED** in this container with `ModuleNotFoundError: No module named 'flask'`:
- `test_balance_and_lifecycle_audit.py` (`exit=1`, `0.33s`)
- `test_bulletproof_5kes_setup.py` (`exit=1`, `0.16s`)
- `test_capital_risk_harmony.py` (`exit=1`, `0.40s`)
- `test_chaos_step_intelligence.py` (`exit=1`, `0.36s`)
- `test_freeze_and_config_fixes.py` (`exit=1`, `0.39s`)
- `test_merged_cockpit_and_guards.py` (`exit=1`, `0.38s`)
- `test_profit_retention_and_locking.py` (`exit=1`, `0.22s`)
- `test_statistical_skepticism_suite.py` (`exit=1`, `0.35s`)
- `test_system_upgrades.py` (`exit=1`, `0.16s`)

### 11.3 Offline Soak Baseline (Stdlib-Only)
Command: `python3 scripts/dashboard_soak_harness.py --duration-sec 3 --clients 4 --inject-faults`
- `mode`: `offline_stdlib_baseline` (`3.03s`, `4` concurrent clients)
- `state_requests`: `549` (`4` builds, `545` cache hits, `0` single-flight timeouts, `0` errors)
- `state_latency_ms`: p50 `0.773`, p95 `2.662`, p99 `5.446` (`slo_api_state_p95_under_250ms: true`)
- `store_latency_ms`: p50 `0.663`, p95 `3.288`, p99 `3.728`
- `faults_injected`: `6` / `fault_recoveries`: `6`
- `memory_delta_kb`: `2415.46`, `memory_peak_kb`: `2624.99`, `thread_delta`: `0`

### 11.4 Changes Made & Integrity Check
- Only file edited during this ground-test pass: `/test_p2_compounding.py` (lines 85–91, schema mismatch fix in `paired_bootstrap_test()` when `n < 2`) and this report (`/docs/DASHBOARD_AUDIT_AND_LAUNCH_REPORT.md`).
- Zero changes to architecture, strategy, capital allocation, dashboard design, or `config_enhanced.yaml` (`sha256: 8ee8ef23b4985909a342ec782008e8dce0515a0dcc31615296ddb8d833a86c72`, unchanged).
- No `.git` directory exists in this container — **no commit hash or push performed**.

### 11.5 Mandatory Windows `.venv` Checks Still Blocked (Not Run Here)
1. **Dependencies & full test suite:** Activate `.venv` (`.\.venv\Scripts\Activate.ps1`), install only missing entries from `requirements.txt`, run the 9 Flask-blocked unittest files plus `test_production_readiness_audit.py` and `test_governor.py`.
2. **Full historical replay:** Run against the real `round_data/all_rounds.jsonl` using `backtest_a4.py --rounds round_data/all_rounds.jsonl --config config_enhanced.yaml --out-dir reports/a4` (and `test_governor.py` / `test_p2_compounding.py` on the real dataset), recording dataset size, coverage, rejected records, accounting, and capital reconciliation.
3. **Live cockpit startup & dashboards:** Launch via `python cockpit_launcher.py --open` (dry-run only; do not enable real-money execution), verify Flask (`:5000`) and Dash terminals load, SSE reconnects / HTTP fallback work, last completed crash and next target round remain separated, and authoritative decisions/stakes agree across all dashboards.
4. **End-to-end safety tests (backend + browser, dry-run only):** Verify adapter unavailable / exception / denial → `WAIT` and `approved_stake = 0.0`, independent P1/P2 blocking, HTTP `409` on blocked-panel ack, independent persisted acks (not represented as actual wagers), and stale-decision clearing on new crash.
5. **Sustained live soak:** Run `python scripts/dashboard_soak_harness.py --url http://127.0.0.1:5000 --duration-sec 3600 --clients 6 --output reports/soak_ground_test.json` alongside browser monitoring (latency, CPU/RAM, console errors, Flask/Dash exceptions, SSE disconnects/recoveries).
