# THE COCKPIT / F-35 — Unified Master Upgrade Roadmap

Merged from:
- `upgrade_final1_ed4ce43d.txt` (System-wide 5-responsibility architecture, live-evolution deployment, 3-level diagnostic/correction framework, PBDRM/boxcar/heavy-tail/Turbo/Panel 1 integration)
- `upgrade_final2_8a0fe1c1.txt` (P0 release blockers, canonical `stake_policy.py` with `ROUND_DOWN`, harmonized L0–L5 Fear Bank, PBDRM shadow gate, source-tree drift guard)

---

## 1. Core Operating Principles

1. **Continuous operation with continuous verification** — do not freeze the system indefinitely waiting for theoretical certainty, *and* do not tolerate silent capital miscalculation.
2. **Non-negotiable execution invariants**:
   - No unauthorized stake
   - No upward rounding (`math.ceil` / `ROUND_HALF_UP` eliminated from execution paths)
   - No accidental duplicate order or blind re-click on `UNKNOWN` state
   - No phantom settlement on refused/rejected bets
   - No unexplained accounting discrepancy (`ending_equity == starting_equity + realized_pnl + net_transfers`)
3. **One canonical source tree** — root modules are authoritative. See Section 4 for the verified `public/python_upgrade/` drift inventory.
4. **Shadow-gated intelligence** — PBDRM, boxcar/19-round recovery, and unproven new signals run strictly in shadow (`BETTING_PERMISSION = False`) until out-of-sample (70/15/15 chronological split + walk-forward + block-bootstrap nulls) lift is demonstrated.

---

## 2. The 5 Core Responsibilities & Harmonized L0–L5 Fear Bank

| Layer / Responsibility | Module | Fear Governed / Contract | Status |
|---|---|---|---|
| **1. `RoundEventProcessor`** (L1) | `round_event_processor.py` | `RECEIVED -> VALIDATED -> PROCESSING -> PROCESSED` (+ `QUARANTINED`, `FAILED_RETRYABLE`, `FAILED_TERMINAL`, `REPLAYED`); watermark commits **only** after success | **Implemented (P0)** |
| **2. `Intelligence & Research Layer`** (L2–L4) | `triangle_acd.py`, `cold_prehit_monitor.py`, `oscillation_engine.py`, PBDRM (shadow) | Cold/shock hard vetoes (L2), controlled Turbo/sieve (L3), PBDRM/boxcar/recovery shadow-only (L4, `BETTING_PERMISSION = False`) | **Existing + Shadow Gate** |
| **3. `BettingOrchestrator`** | `betting_manager.py` (orchestrated incrementally) | Coordinates P1 (locked T/M contract per sequence) and P2 (isolated allocation + explicit CRA-downgrade `REDUCE`/`HALT`) | **P0 Hardened** |
| **4. `CapitalAuthorizationService`** (L0) | `stake_policy.py`, `capital_authorization.py`, `final_stake_injector.py` | Single Decimal `ROUND_DOWN` whole-KES authority; shared P1+P2+injector+unknown reservation pool; CRA ceiling **before** injector commit | **Implemented (P0)** |
| **5. `ExecutionAdapter` & `BetLifecycleLedger`** (L5) | `execution_adapter.py`, `bet_lifecycle_ledger.py` | Exact DOM stake equality (rejects underfills, overfills, unparseable readbacks); no blind retry on `UNKNOWN`; immutable event-ID ledger; idempotent settlement | **Implemented (P0)** |

---

## 3. Verified P0 Findings Fixed in This Upgrade

| # | Bug Found in Workspace | Location | Fix Applied |
|---|---|---|---|
| 1 | Phantom P1 settlement after gate refusal | `betting_manager.py:10713–10771` (`_pending_p1_stake` & `sg_register_place` set *before* `_final_execution_gate()`) | Gate now runs *before* registering pending stake; refusal clears `_pending_p1_stake`, `_p1_bet_active`, `last_stake`, `last_base_stake`, `last_injection_stake`, rolls back `active_seq_drawdown` injection delta, and aborts any pre-committed injector bet |
| 2 | Upward rounding / ceiling breach | `betting_manager.py:4034, 4973, 10404, 10427, 10610, 10709`; `final_stake_injector.py:49` (`ROUND_HALF_UP`) | Replaced with `stake_policy.finalise_stake_int()` / `ROUND_DOWN` Decimal floor rounding across all execution routes |
| 3 | Injector committed before CRA ceiling & unreserved fallback bypass | `betting_manager.py:10567–10704`; `final_stake_injector.py:535` | CRA/balance ceiling applied *before* committing injection; fallback injector now routes through `commit_injection()` (no unreserved bypass); `settle()` reconciles actual vs. committed injection |
| 4 | Panel 2 missing identical final stake gate | `betting_manager.py:10825–10944` | `run_secondary_task()` now passes through `_final_execution_gate()` deducting P1's committed stake so P1 + P2 never double-spend capital |
| 5 | Permissive DOM readback (`> 1.5x` only, silent parse catch) & blind re-click | `betting_manager.py:4063–4128` | Replaced with `execution_adapter.verify_exact_dom_stake()` (exact equality; rejects underfill, overfill, missing/unparseable) and suppresses blind duplicate clicks on ambiguous post-click states |
| 6 | Premature round-event watermark commit | `betting_manager.py:7624, 7658` | Moved `_last_processed_round_no` and `processed_event_ids[event_key]` commit to **after** round processing succeeds (retryable on error) |

---

## 4. Phase 0 Source-Tree Audit (`public/python_upgrade/` vs. Root)

- **Git metadata note:** This workspace snapshot has no `.git` directory; remote commit reconciliation (`f3b07dce1c2f64e0c6dba4512e9d0cc4c43d31a9` vs. `f3b07d62a7c1185af1d74ecf2d444d796ff2f6dc`) must be pinned on the connected Git repo before live deployment.
- **Canonical tree rule:** Root `/app/applet` files are authoritative.
- **Divergent duplicates in `public/python_upgrade/` (5 files — do not edit as runtime):**
  `analyze_data.py`, `chartpro995.py`, `cockpit_launcher.py`, `config_enhanced.yaml`, `feed_reliability.py`
- **Identical duplicates (9 files):**
  `SYSTEM_ARCHITECTURE_AND_BACKTEST_REPORT.md`, `backbone_guardian.py`, `chart_indicators.py`, `cockpit_config.py`, `drawing_tools.py`, `dual_panel_sniper.py`, `network_guardian.py`, `signal_hit_timing.py`, `triangle_acd.py`
- **Only in `public/python_upgrade/` (10 files — archive/research):**
  `SETUP_README.md`, `backtest_a.py`, `build_desktop_app.py`, `cockpit_setup.iss`, `config.json`, `deep_cold_forensics.py`, `p1_sweetspot_audit.py`, `p1_yield_optimizer.py`, `triangle_100x_research.py`, `verify_suite.py`

---

## 5. Phased Execution Sequence

- **Phase 0 (Baseline & Tree Lock — P0):** Pin authoritative Git commit on remote, snapshot DB/JSONL & `config_enhanced.yaml`, enforce single canonical root tree, keep `dry_run=true`.
- **Phase 1 (Stake Policy & Rounding — P0):** `stake_policy.py` + `ROUND_DOWN` everywhere + P1/P2 identical final gate + phantom settlement fix + injector ordering/reconciliation fix. *(Done in code; regression tested.)*
- **Phase 2 (Lifecycle, CRA & Ledger — P0):** `capital_authorization.py`, `execution_adapter.py`, `bet_lifecycle_ledger.py`, `round_event_processor.py` integrated with live runtime, restart recovery, and `UNKNOWN` reconciliation. *(Core modules built + wired into `betting_manager.py` critical paths + tested.)*
- **Phase 3 (Research Integration & Consolidation — P1):** Integrate boxcar detection/recovery (tracking censored non-recovery, not treating ~19 rounds as a countdown), heavy-tail/dispersion, Panel 1, Turbo, PBDRM (`BETTING_PERMISSION = False`), player-context variables (tested as contextual predictors), and continuous adaptive calibration/drift tracking under `intelligence_policy.py`.
- **Phase 4 (Diagnostic & Health Framework — P1):** Add `SystemHealthMonitor` and `DiagnosticEventManager` (Level 1 auto-recovery, Level 2 versioned/reversible model adaptation, Level 3 patch + test review).
- **Phase 5 (Observability — P1):** Expose all lifecycle, capital reservation, injector reserve, unknown-order, round-processing health, and model drift fields in Dashboard + event-driven Telegram alerts (no alert spam).
- **Phase 6 (Soak, Replay & Controlled Release — P0 Gate):** Full test suite on target Python env (`flask` + `playwright`), chronological 70/15/15 + walk-forward + block-bootstrap replay, Windows dry-run soak, failure/restart injection, and operator sign-off before any live capital opt-in.

---

## 6. Acceptance Criteria Checklist

- [x] `stake_policy.finalise_stake_int()` enforces `0 <= approved_int <= floor(min(proposed, *limits))`
- [x] Zero `math.ceil` / `ROUND_HALF_UP` in stake execution paths (`betting_manager.py`, `final_stake_injector.py`)
- [x] Refused P1 bet clears `_pending_p1_stake`, aborts pre-committed injection, and produces zero phantom settlement on next round
- [x] P2 enforces identical `_final_execution_gate()` accounting for P1's committed stake
- [x] Exact DOM stake readback rejects underfills, overfills, and unparseable values
- [x] No blind duplicate click when button state is ambiguous after submit
- [x] Round-event watermark only advances after processing succeeds
- [x] `BetLifecycleLedger` enforces idempotent settlement and exact Decimal equity conservation
- [ ] Pin remote Git commit hash and resolve the 5 divergent `public/python_upgrade/` copies on GitHub
- [ ] Run full 27-file CI + Windows Playwright dry-run soak (requires `flask`/browser runtime env)
- [ ] Complete PBDRM / boxcar / Turbo OOS shadow evaluation (70/15/15 + block bootstrap)
