# Architectural Reconciliation, Virtual-Capital Isolation & Dry-Run Deployment Report

Date: 2026-12-26  
Project: **THE COCKPIT — F-35**  
Historical Baseline Commit: `93456ebb11f5b83d9dab9b5eb61f88b839532010`  
Latest Reconciled Commit (pushed to `main`): `10e380f541966b9dc4b6a004c6fe4bfa6664571c`  
Latest Verified CI Run: GitHub Actions [Run #13](https://github.com/thecockpitf35/f35/actions/runs/52073273446) (**success**)  
Protected Files Untouched: `config_enhanced.yaml` (sha256 prefix `8ee8ef23b4985909`, validator hash `a95783a1e8023834`), `research/phase1b/`.  
Follow-up Workspace Note: The secondary-panel dry-run rejection fix and this documentation reconciliation were applied in `/app/applet` (which has no `.git` directory); commit/push of *this follow-up diff* must be performed from the synced Windows checkout.

---

## 1. Architectural Reconciliation Against Base System

| Area / Finding | Base Architecture Already Present | Integration / Extension Applied | Alternative Retained / Avoided Duplication |
|---|---|---|---|
| **Single-Process Concurrency** | Single `asyncio` event loop wrapping Playwright DOM automation | `threading.RLock()` + atomic temp-file `os.replace()` JSON persistence | Avoided distributed locks / external brokers unnecessary for a single-host runtime |
| **F01/F06 Capital & Risk Pool** | `CapitalRiskAuthority` (CRA), `_final_execution_gate()`, `FinalStakeInjector` | Unified P1, P2, and `UNKNOWN` reservations in persisted `CapitalAuthorizationService`; tracked `actual_injection_stake` separately in `PendingBet` | Retained CRA & `FinalStakeInjector` logic intact; avoided duplicating a second risk engine |
| **F02/F07 Lifecycle & Virtual Isolation** | `dry_run_balance` and `dry_run_opening_balance` in `betting_manager.py` | Strict `SIMULATED_SUBMITTED → SIMULATED_PLACED → SIMULATED_SETTLED / SIMULATED_REJECTED` lane inside `BetLifecycleLedger` + `ExecutionAdapter`, isolated `virtual_realized_pnl`, `_active_p1/_p2_event_id` tracking in dry-run | Prevented illegal `SUBMITTED → SIMULATED_PLACED` cross-lane transition; avoided creating a separate virtual ledger service |
| **F03 Round Event Durability** | `_process_round_end()` lock + SQLite round inserts | Wired `RoundEventProcessor` persisting `PROCESSING` immediately inside `begin()`; stale `PROCESSING` promotes to `FAILED_RETRYABLE` on restart without advancing watermark | Retained existing SQLite persistence & round-end handler structure |
| **F05/F09 Unified `UNKNOWN` Reconciliation** | Individual `reconcile_unknown()` / `resolve_unknown()` / `manual_resolve()` hooks + panel lock flags | Single authoritative `BettingManager.reconcile_unknown_order()` + Telegram `/reconcile_unknown` (`/reconcile`) coordinating `ExecutionAdapter`, `BetLifecycleLedger`, `CapitalAuthorizationService`, `FinalStakeInjector`, and `_p1/_p2_unknown_order` locks atomically (with restart recovery from `exec_adapter.get_unresolved_for_panel()`) | Preserved fail-closed panel locks and existing `/injector_resolve` command |
| **F10 Research & Governor Integration** | `AdaptiveGovernor` (CSG/HSG), `dashboard_server.py`, `save_status()`, 9 scraper metadata fields | Added durable JSON persistence to `BoxcarRecoveryEngine`, `HeavyTailEngine`, `PBDRMShadowEngine` (`BETTING_PERMISSION = False`); expanded PBDRM context to all 9 scraper fields + derived `cashout_ratio`; added read-only `AdaptiveGovernor.attach_research_snapshot()`; exposed `mode`, `virtual_ledger`, `unified_runtime` via `save_status()` and `dashboard_server.py` | Zero change to CSG/HSG betting governance or Panel 1 / Turbo core entry rules |
| **Panel 1 vs Turbo Reconciliation** | Existing Panel 1 AGM primary loop + secondary/Turbo compounding states | Both lanes route through `_final_execution_gate()`, `CapitalAuthorizationService`, `ExecutionAdapter`, and `BetLifecycleLedger` with identical `Decimal` `ROUND_DOWN` rounding | Did not merge or alter strategy semantics — preserved both strategies while enforcing uniform execution safety |

---

## 2. Disconnected, Duplicated & Orphaned Inventory

| Path / Component | Classification | Status / Action |
|---|---|---|
| `public/python_upgrade/*.py` (19 files: `analyze_data.py`, `backbone_guardian.py`, `backtest_a.py`, `build_desktop_app.py`, `chart_indicators.py`, `chartpro995.py`, `cockpit_config.py`, `cockpit_launcher.py`, `deep_cold_forensics.py`, `drawing_tools.py`, `dual_panel_sniper.py`, `feed_reliability.py`, `network_guardian.py`, `p1_sweetspot_audit.py`, `p1_yield_optimizer.py`, `signal_hit_timing.py`, `triangle_100x_research.py`, `triangle_acd.py`, `verify_suite.py`) | **Non-runtime duplicates** | Intentionally **left untouched**; canonical runtime source tree is repository root (`/app/applet`). Should be archived or removed in a dedicated cleanup commit on Windows after confirming no tooling references them. |
| `betting_manager.py` Telegram P1/P2 placement alerts | **Defect found & fixed** | Previously sent `🚀 *Real Bet Placed*` (and P2 `PLACED`) even when `self.dry_run=True`. Fixed to display `🧪 *[DRY RUN / VIRTUAL] Simulated Bet Placed*` and `Virtual Balance`. |
| `betting_manager.py` `run_primary_task()` / `run_secondary_task()` dry-run lane | **Defect found & fixed** | Previously called `mark_submitted()` before `execute_bet()` in dry-run (illegal `SUBMITTED -> SIMULATED_PLACED` transition) and omitted `_active_p1/_p2_event_id` on `SIMULATED_PLACED` (preventing virtual round-end settlement). Fixed cleanly. |
| `real_bet_placed_in_current_round` flag | **Semantic caveat (retained)** | Retained for backward compatibility with existing round progression logic; in dry-run mode it denotes a round-local simulated bet, never a real-money order. |

---

## 3. Virtual-Capital Isolation & Safety Report

- **Execution Boundary Enforcement:** `ExecutionAdapter.verify_and_begin_submit(order_id, dom_text, dry_run=True)` refuses physical `OrderState.SUBMITTING`, keeps `click_count == 0`, transitions valid DOM matches to `SIMULATED_SUBMITTED`, and rejects mismatches to `SIMULATED_REJECTED`.
- **Ledger Isolation:** `BetLifecycleLedger.settle()` strictly requires `LifecycleStatus.ACCEPTED` (refusing `SIMULATED_PLACED` and `UNKNOWN`); `settle_simulated()` strictly requires `SIMULATED_PLACED` and updates only `virtual_realized_pnl` (never `realized_pnl` or `ending_equity`).
- **Cross-Lane Block:** `_ALLOWED_TRANSITIONS[LifecycleStatus.SUBMITTED]` excludes `SIMULATED_PLACED`, preventing accidental cross-lane contamination.
- **Secondary-Panel Dry-Run Rejection Semantics (follow-up fix):** In `betting_manager.py`, `run_secondary_task()` previously converted any `execute_bet(1, ...) -> False` during dry-run into `SIMULATED_PLACED` (`"dry_run_fallback_sim"`), which could mask DOM stake mismatches, readback errors, verification aborts, or invalid button states. It now tracks `_last_exec_reason` on every `execute_bet()` / `_execute_bet_internal()` return path, marks dry-run pre-submit failures as `OrderState.SIMULATED_REJECTED` inside `ExecutionAdapter`, and restricts virtual missing-panel fallback strictly to unavailable panels when `_is_secondary_missing_panel_sim_authorized()` is explicitly `True` (default `False`). All genuine failures and unauthorized missing panels record `SIMULATED_REJECTED`, release `capital_auth`, clear `_active_p2_event_id`/`_active_p2_order_id`/`_pending_p2_stake`, skip `consume_p2_generation()`, and keep virtual counts, virtual P&L, and real equity strictly unchanged.
- **Alert & UI Separation:** Telegram placement alerts, `save_status()`, and `dashboard_server.py` explicitly surface `mode` (`DRY_RUN_VIRTUAL` vs `LIVE_REAL`), `virtual_ledger`, and `unified_runtime`.
- **Residual Operational Note:** Because `dry_run` mode never triggers real Playwright clicks, live DOM click-failure behavior (`UNKNOWN` post-click lock) must still be exercised in the Windows `.venv` dry-run harness.

---

## 4. Test & Initial Operational Monitoring Report

### Automated Verification (Container `/usr/bin/python3`, stdlib only)
- `python3 -m py_compile` (14 modified/new modules): **exit 0**
- `python3 -m unittest test_p0_upgrade_roadmap.py test_step6_injector_intelligence.py test_ma_wave_study.py test_remediation_suite.py test_module_fusion_contract.py -q`: **Ran 84 tests in 14.742s — OK** (includes new `TestRejoinderFinalIntegration` covering virtual lifecycle isolation, `ExecutionAdapter` dry-run guard, 3-engine restart persistence + 9-field PBDRM context, `AdaptiveGovernor` read-only snapshot, end-to-end `reconcile_unknown_order()` coordination, and dashboard/Telegram static wiring)
- `python3 config_validator.py --strict`: **`Valid: True`** (Hash `a95783a1e8023834`, 2 pre-existing warnings `CFG-UNIT-001`, `CFG-SIZE-002`)
- Benchmark emitted during regression suite: `fusion+ledger+cra over 200 rounds: mean=2.112ms p95=2.511ms peak_mem=75.8KiB`

### 50-Round Isolated Virtual-Money Dry-Run Soak (With Restart Reload)
| Metric | Observed Value |
|---|---|
| Rounds processed (`RoundEventProcessor`) | `50` |
| Virtual settled (wins / losses) | `15` (`3` wins / `12` losses) |
| Virtual DOM-mismatch rejected (round 30 injected mismatch) | `1` (`SIMULATED_REJECTED`) |
| `virtual_realized_pnl` (isolated) | `-90.00` |
| `real_realized_pnl` / `real_ending_equity` | `0` / `1000.00` |
| Real ledger conservation (`verify_conservation()`) | `True` (diff `0.00`) |
| Total physical DOM clicks (`click_count` sum) | `0` |
| `UNKNOWN` orders after restart | `0` |
| `BoxcarRecoveryEngine` (completed plateaus / right-censored) | `8` / `1` |
| `HeavyTailEngine` persisted sample size | `30` (window cap) |
| `PBDRMShadowEngine` (`shadow_p_ge_target` / `calibration_brier`) | `0.2812` / `0.1955` |
| `SystemHealthMonitor` overall status | `HEALTHY` |
| `AdaptiveGovernor.snapshot()["research_context"]` populated | `True` |

### Verified CI vs. Remaining Environment Boundaries
- **Completed in GitHub CI:** Commit `10e380f541966b9dc4b6a004c6fe4bfa6664571c` is pushed to `main` and passed GitHub Actions [Run #13](https://github.com/thecockpitf35/f35/actions/runs/52073273446). *(Historical note: prior pre-push runs inside the isolated container Python lacked `flask`, so `test_capital_risk_harmony.py` and `test_balance_and_lifecycle_audit.py` were originally deferred there.)*
- **Genuinely outstanding:** Live Playwright browser DOM soak, SportPesa session authentication, live Flask `dashboard_server.py` HTTP smoke test, and live Telegram test-bot verification in Windows `.venv`.

---

## 5. Windows `.venv` Startup, DB Verification & Dry-Run Deployment Steps

Run inside PowerShell from `C:\Users\LINTY\Documents\the_cockpit\f35-main` (or your active Windows checkout):

```powershell
# 1. Confirm syntax compilation on canonical root modules
python -m py_compile stake_policy.py capital_authorization.py bet_lifecycle_ledger.py execution_adapter.py round_event_processor.py final_stake_injector.py boxcar_recovery_engine.py heavy_tail_engine.py pbdrm_shadow_engine.py system_health_monitor.py adaptive_governor.py dashboard_server.py betting_manager.py test_p0_upgrade_roadmap.py

# 2. Run FULL test suite including Flask-dependent tests unavailable in container
python -m unittest test_p0_upgrade_roadmap.py test_step6_injector_intelligence.py test_ma_wave_study.py test_capital_risk_harmony.py test_balance_and_lifecycle_audit.py test_remediation_suite.py test_module_fusion_contract.py -q

# 3. Verify config integrity (do NOT modify config_enhanced.yaml without explicit sign-off)
python config_validator.py --strict

# 4. Inspect SQLite DB integrity & recent rounds before launching dry-run
python -c "import sqlite3; c=sqlite3.connect('aviator_data.db'); print('integrity:', c.execute('PRAGMA integrity_check').fetchone()); print('tables:', [r[0] for r in c.execute(\"SELECT name FROM sqlite_master WHERE type='table'\")])"

# 5. Launch in continuous VIRTUAL / DRY-RUN mode (confirm dry_run=true in active runtime config)
python cockpit_launcher.py --with-scraper --open

# 6. Verify /healthz and dashboard payload expose mode=DRY_RUN_VIRTUAL, virtual_ledger, unified_runtime
#    Telegram operator commands during dry-run / future live ops:
#      /reconcile_unknown P1 accepted "bet_history_id_123"
#      /reconcile_unknown P1 rejected "not_in_history"

# 7. Commit and push this follow-up reconciliation diff from Windows checkout
#    (Base F01-F10 + Telegram hardening is already pushed in 10e380f541966b9dc4b6a004c6fe4bfa6664571c / CI Run #13)
git status
git diff --stat
git add betting_manager.py test_p0_upgrade_roadmap.py docs/TELEGRAM_SUBSYSTEM_REPORT.md docs/ARCHITECTURAL_RECONCILIATION_REPORT.md
git commit -m "Fix secondary dry-run rejection semantics and reconcile report status"
git push origin main
```

---

## 6. Remaining Non-Blocking Enhancements
1. **Archive/remove `public/python_upgrade/` duplicates** once Windows checkout confirms no scripts import from it.
2. **UI rendering panel for `virtual_ledger` & `unified_runtime`:** `dashboard_server.py` already exposes the JSON fields; adding dedicated front-end cards in the HTML/JS template can follow after initial dry-run observation.
3. **Out-of-sample research calibration:** Run `boxcar_recovery_engine`, `heavy_tail_engine`, and `pbdrm_shadow_engine` offline across the complete Windows `round_data\all_rounds.jsonl` archive before reviewing any hypothesis for promotion.
4. **Live `CFG-UNIT-001` & `CFG-SIZE-002` review:** Two pre-existing `config_validator.py` warnings remain intentional until explicit user approval to edit `config_enhanced.yaml`.

---

## 7. Changed Files Summary
- **Modified in this rejoinder pass:**
  - `bet_lifecycle_ledger.py` — isolated `SIMULATED_*` lifecycle + `virtual_realized_pnl` + `settle_simulated()` + `virtual_summary()`
  - `execution_adapter.py` — `SIMULATED_*` states + `verify_and_begin_submit(..., dry_run=True)` (`click_count == 0`)
  - `boxcar_recovery_engine.py`, `heavy_tail_engine.py`, `pbdrm_shadow_engine.py` — atomic JSON persistence + 9 scraper-available PBDRM fields & derived `cashout_ratio`
  - `adaptive_governor.py` — read-only `attach_research_snapshot()` + `"research_context"` in `snapshot()`
  - `betting_manager.py` — `reconcile_unknown_order()`, Telegram `/reconcile_unknown` (`/reconcile`), dry-run `mark_simulated_submitted()`/`mark_simulated_rejected()` lane split + `_active_p1/_p2_event_id` tracking, dry-run Telegram alert fix, persisted shadow engine paths, governor read-only feed, `mode`/`virtual_ledger`/`unified_runtime` in `save_status()`
  - `dashboard_server.py` — exposes `mode`, `virtual_ledger`, and `unified_runtime` in `account` dict
  - `test_p0_upgrade_roadmap.py` — added `TestRejoinderFinalIntegration` (84/84 total tests passing)
  - `docs/DEFECT_CLOSURE_REGISTER.md`, `docs/RESEARCH_IMPLEMENTATION_MATRIX.md`, `docs/UNIFIED_UPGRADE_ROADMAP.md`, `docs/ARCHITECTURAL_RECONCILIATION_REPORT.md`
- **Modified in this follow-up reconciliation pass (pending Windows commit/push):**
  - `betting_manager.py` — structured `_last_exec_reason`, dry-run `OrderState.SIMULATED_REJECTED` on pre-submit failures, explicit `_is_secondary_missing_panel_sim_authorized()` (default `False`), removed unconditional `"dry_run_fallback_sim"` masking in `run_secondary_task()`
  - `test_p0_upgrade_roadmap.py` — added `TestSecondaryDryRunRejectionSemantics` (6 AST-extracted behavioral regression tests)
  - `docs/TELEGRAM_SUBSYSTEM_REPORT.md`, `docs/ARCHITECTURAL_RECONCILIATION_REPORT.md` — reconciled to commit `10e380f541966b9dc4b6a004c6fe4bfa6664571c` and GitHub Actions Run #13
- **Untouched protected files:** `config_enhanced.yaml`, `research/phase1b/`
- **Git status note:** Reconciled baseline `10e380f541966b9dc4b6a004c6fe4bfa6664571c` is already pushed to `main` (CI [Run #13](https://github.com/thecockpitf35/f35/actions/runs/52073273446) green). No `.git` directory exists in `/app/applet`, so this follow-up diff must be committed and pushed from the synced Windows checkout.
