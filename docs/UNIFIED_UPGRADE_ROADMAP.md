# Unified Upgrade Roadmap — Runtime Wiring & Operations Status

Updated: 2026-12-26  
See also: [`DEFECT_CLOSURE_REGISTER.md`](./DEFECT_CLOSURE_REGISTER.md) and [`RESEARCH_IMPLEMENTATION_MATRIX.md`](./RESEARCH_IMPLEMENTATION_MATRIX.md).

## Canonical Call Graph (Runtime-Wired)

```text
Round End Event
  └─ _handle_round_end_background() [RoundEnd lock + fail-safe diagnostics]
       └─ _process_round_end()
            ├─ RoundEventProcessor.begin()          [persists PROCESSING immediately, F03]
            ├─ P1/P2 Settlement
            │    ├─ BetLifecycleLedger.settle()     [ACCEPTED only, idempotent, F02/F07]
            │    ├─ CapitalAuthorizationService.release()  [F01/F06]
            │    └─ ExecutionAdapter.mark_outcome(SETTLED) [F09]
            ├─ Shadow Engines (BETTING_PERMISSION = False, F10)
            │    ├─ BoxcarRecoveryEngine.update()   [right-censored non-recoveries]
            │    ├─ HeavyTailEngine.update()        [classical vs robust dispersion]
            │    └─ PBDRMShadowEngine.update()      [correlational-only player context]
            ├─ SystemHealthMonitor / DiagnosticEventManager [Level 1/2/3, F10]
            └─ RoundEventProcessor.commit()         [watermark advances ONLY on success, F03]

Next Entry Signal
  └─ run_primary_task() / run_secondary_task()
       ├─ UNKNOWN Lock Check: _p1/_p2_unknown_order + ExecutionAdapter.can_prepare() [F05/F09]
       ├─ BetLifecycleLedger.propose()              [F02]
       ├─ _final_execution_gate()
       │    └─ CapitalAuthorizationService.authorize_panel() [Decimal ROUND_DOWN, durable, no dup overwrite, F01/F06/F08]
       ├─ execute_bet()                             [NO detached retry, NO fallback 2nd click, F04]
       │    ├─ verify_exact_dom_stake()             [exact equality only]
       │    ├─ ExecutionAdapter.verify_and_begin_submit() [persists SUBMITTING before click, F09]
       │    └─ Outcome: ACCEPTED | SIMULATED_PLACED (dry-run) | REJECTED | UNKNOWN (retains pending/reserve/injector)
       └─ Settlement / Explicit Resolve (resolve_unknown with evidence) [F07]
```

## Durable State Directory (`<data_dir>/p0_state/`)
- `capital_auth.json` — Active & `UNKNOWN` capital reservations across P1/P2/injector
- `bet_lifecycle_ledger.json` — Immutable event-ID lifecycle ledger & Decimal conservation totals
- `execution_adapter.json` — Order state machine & restart-persistent `UNKNOWN` panel locks
- `round_event_processor.json` — Post-commit watermark, `PROCESSING`/`FAILED_RETRYABLE`/`QUARANTINED` records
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
