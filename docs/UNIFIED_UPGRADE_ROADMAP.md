# Unified Upgrade Roadmap — Runtime Wiring & Operations Status

Updated: 2026-12-26  
See also: [`DEFECT_CLOSURE_REGISTER.md`](./DEFECT_CLOSURE_REGISTER.md) and [`RESEARCH_IMPLEMENTATION_MATRIX.md`](./RESEARCH_IMPLEMENTATION_MATRIX.md).

## Canonical Call Graph (Runtime-Wired)

```text
Round End Event
  └─ _handle_round_end_background() [RoundEnd lock + fail-safe diagnostics]
       └─ _process_round_end()
            ├─ RoundEventProcessor.begin()          [persists PROCESSING immediately, F03]
            ├─ P1/P2 Settlement (strictly lane-isolated)
            │    ├─ Virtual lane (SIMULATED_PLACED)
            │    │    ├─ BetLifecycleLedger.settle_simulated()  [updates ONLY virtual_realized_pnl]
            │    │    └─ ExecutionAdapter.mark_outcome(SIMULATED_SETTLED)
            │    └─ Live lane (ACCEPTED only)
            │         ├─ BetLifecycleLedger.settle()            [idempotent, updates real equity]
            │         ├─ CapitalAuthorizationService.release()  [F01/F06]
            │         └─ ExecutionAdapter.mark_outcome(SETTLED) [F09]
            ├─ Shadow Engines (BETTING_PERMISSION = False, persisted JSON, F10)
            │    ├─ BoxcarRecoveryEngine.update()   [right-censored non-recoveries]
            │    ├─ HeavyTailEngine.update()        [classical vs robust dispersion]
            │    └─ PBDRMShadowEngine.update()      [9 scraper fields + cashout_ratio, correlational-only]
            ├─ AdaptiveGovernor.attach_research_snapshot() [read-only research_context]
            ├─ SystemHealthMonitor / DiagnosticEventManager [Level 1/2/3, F10]
            ├─ save_status() → dashboard_server.py  [exposes mode, virtual_ledger, unified_runtime]
            └─ RoundEventProcessor.commit()         [watermark advances ONLY on success, F03]

Next Entry Signal
  └─ run_primary_task() / run_secondary_task()
       ├─ UNKNOWN Lock Check: _p1/_p2_unknown_order + ExecutionAdapter.can_prepare() [F05/F09]
       ├─ BetLifecycleLedger.propose()              [F02]
       ├─ _final_execution_gate()
       │    └─ CapitalAuthorizationService.authorize_panel() [Decimal ROUND_DOWN, durable, no dup overwrite, F01/F06/F08]
       ├─ Lane Split:
       │    ├─ dry_run=True  → BetLifecycleLedger.mark_simulated_submitted()
       │    │                  → execute_bet() → ExecutionAdapter.verify_and_begin_submit(dry_run=True) [click_count=0]
       │    │                  → SIMULATED_PLACED (records _active_p1/_p2 IDs) | SIMULATED_REJECTED
       │    └─ dry_run=False → BetLifecycleLedger.mark_submitted()
       │                       → execute_bet() → verify_exact_dom_stake()
       │                       → ExecutionAdapter.verify_and_begin_submit(dry_run=False) [persists SUBMITTING before 1 click]
       │                       → ACCEPTED | REJECTED | UNKNOWN (retains pending/reserve/injector)
       └─ Unified Reconciliation: reconcile_unknown_order() / Telegram /reconcile_unknown
            └─ Coordinates ExecutionAdapter + BetLifecycleLedger + CapitalAuthorizationService + FinalStakeInjector + panel locks
```

## Durable State Directory (`<data_dir>/p0_state/`)
- `capital_auth.json` — Active & `UNKNOWN` capital reservations across P1/P2/injector
- `bet_lifecycle_ledger.json` — Immutable event-ID lifecycle ledger, real equity conservation, & isolated `virtual_realized_pnl`
- `execution_adapter.json` — Order state machine & restart-persistent `UNKNOWN` panel locks
- `round_event_processor.json` — Post-commit watermark, `PROCESSING`/`FAILED_RETRYABLE`/`QUARANTINED` records
- `boxcar_recovery.json` — Plateau buffer, active plateau, history, and pending downward recoveries
- `heavy_tail.json` — Rolling buffer, extreme interarrivals, and cluster counters
- `pbdrm_shadow.json` — Beta(1,1) baseline calibration, Brier score, and 9-field player-context correlations
- `diagnostic_events.jsonl` — Structured Level 1/2/3 diagnostic event log

## Windows `.venv` Verification & Migration Commands (PowerShell)

```powershell
# 1. Confirm syntax compilation on canonical root modules
python -m py_compile stake_policy.py capital_authorization.py bet_lifecycle_ledger.py execution_adapter.py round_event_processor.py final_stake_injector.py boxcar_recovery_engine.py heavy_tail_engine.py pbdrm_shadow_engine.py system_health_monitor.py betting_manager.py test_p0_upgrade_roadmap.py

# 2. Run full P0 + existing regression suite (including Flask-dependent tests unavailable in container)
python -m unittest test_p0_upgrade_roadmap.py test_step6_injector_intelligence.py test_ma_wave_study.py test_capital_risk_harmony.py test_balance_and_lifecycle_audit.py test_remediation_suite.py test_module_fusion_contract.py -q

# 3. Run config strict validation (do not edit config_enhanced.yaml without explicit approval)
python config_validator.py --strict

# 4. Dry-run soak before any live betting session
python cockpit_launcher.py --with-scraper --open
```

## Promotion Gates (Must Pass Before Live Enablement)
1. **Zero** executable `math.ceil()` calls in stake execution paths (`F08` — done).
2. All `test_p0_upgrade_roadmap.py` tests passing (`F01–F10`).
3. Full Flask + Playwright dry-run soak in Windows `.venv` verifying:
   - Forced click timeout enters `UNKNOWN`, locks panel, persists across restart, and blocks next entry until reconciled.
   - Zero duplicate BET clicks.
   - `get_unified_runtime_status()` reports `conservation_ok: true` and `overall_status: HEALTHY`.
4. `PBDRMShadowEngine` remains `LOCKED_SHADOW_ONLY` (`BETTING_PERMISSION = False`) until pre-registered out-of-sample evidence justifies review.
