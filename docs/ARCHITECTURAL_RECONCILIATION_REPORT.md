# Architectural Reconciliation, Virtual-Capital Isolation & Dry-Run Deployment Report

Date: 2026-12-26  
Project: **THE COCKPIT — F-35**  
Reported Baseline Commit: `93456ebb11f5b83d9dab9b5eb61f88b839532010`  
Container Git Status: **No `.git` directory present in `/app/applet`** — commit SHA and push must be executed from the synced Windows checkout.  
Protected Files Untouched: `config_enhanced.yaml` (sha256 prefix `8ee8ef23b4985909`, validator hash `a95783a1e8023834`), `research/phase1b/`.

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
- **Alert & UI Separation:** Telegram placement alerts, `save_status()`, and `dashboard_server.py` explicitly surface `mode` (`DRY_RUN_VIRTUAL` vs `LIVE_REAL`), `virtual_ledger`, and `unified_runtime`.
- **Residual Operational Note:** Because `dry_run` mode never triggers real Playwright clicks, live DOM click-failure behavior (`UNKNOWN` post-click lock) must still be tested once in the Windows `.venv` dry-run harness.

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

### Container Verification Boundaries (Not Run Here)
- `test_capital_risk_harmony.py` & `test_balance_and_lifecycle_audit.py`: blocked by missing `flask` in container Python (`ModuleNotFoundError: No module named 'flask'`).
- Live Playwright browser DOM soak, SportPesa session authentication, and Flask `dashboard_server.py` HTTP smoke test: must run in Windows `.venv`.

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

# 7. Commit and push verified changes from Windows checkout (no .git exists in container)
git status
git diff --stat
git add stake_policy.py capital_authorization.py bet_lifecycle_ledger.py execution_adapter.py round_event_processor.py final_stake_injector.py boxcar_recovery_engine.py heavy_tail_engine.py pbdrm_shadow_engine.py system_health_monitor.py adaptive_governor.py dashboard_server.py betting_manager.py test_p0_upgrade_roadmap.py docs/
git commit -m "Complete F01-F10 reconciliation, unified UNKNOWN reconcile, and isolated dry-run lifecycle"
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
- **Untouched protected files:** `config_enhanced.yaml`, `research/phase1b/`
- **Git status note:** No `.git` directory exists in `/app/applet`; no commit SHA can be minted in this container.
