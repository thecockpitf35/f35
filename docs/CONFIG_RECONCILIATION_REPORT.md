# Configuration Reconciliation Report (`config_enhanced.yaml`)

**Audit Date:** 2026-12-26  
**Target File:** `config_enhanced.yaml` (NOT modified — SHA-256 unchanged: `8ee8ef23b4985909a342ec782008e8dce0515a0dcc31615296ddb8d833a86c72`)  
**Validator Hash:** `a95783a1e8023834` | **Strict Status:** `Valid: True` (0 ERROR, 8 WARN, 2 INFO)  
**Git Commit SHA:** `UNKNOWN_NO_GIT` (`.git` directory is absent in this container workspace; commit/push must be executed from the synced Windows checkout).

---

## 1. Executive Summary

A full configuration-to-runtime consumer audit of `config_enhanced.yaml` (618 leaf keys traced across 104 non-test `.py` modules) surfaced:

- **3 Runtime Code Fixes Applied:**
  1. `betting_manager.py:814`: Missing `bot.dry_run` previously defaulted to `False` (contradicting `runtime_paths.py:125` which defaults to `True`). Fixed to `bool(bot_cfg.get("dry_run", True))`.
  2. `betting_manager.py:1146–1154`: `OpportunityEngine(..., circuit_breaker_misses=...)` read `strategy.tail_risk_breaker_misses` instead of `alerts.tail_risk_breaker_misses`. Fixed to read `alerts.tail_risk_breaker_misses` first with fallback.
  3. `betting_manager.py:5213–5254`: `_compute_soft_knobs()` allowed `size_hi` and `whale_size_mult` above `1.0` (e.g., `1.04–1.05`) even when `precision_intelligence.allow_upsize=false` and `max_multiplier=1.0`. Enforced dampen-only lock (`<= 1.0`) directly inside `_compute_soft_knobs()`.
  4. `betting_manager.py:7147–7156`: `_resolve_auto_scale_pack()` now resolves `base_unit` from `strategy.base_stake` OR `bot.start_bet_amount` (fallback `min_stake`).
- **4 Material Conflicts Documented (requiring explicit approval before editing `config_enhanced.yaml`):**
  1. **T/M & Solvency contradiction (`CFG-TM-003`, `CFG-SOLV-001`, `CFG-SOLV-002`, `CFG-TM-004`, `CFG-TM-005`)**
  2. **Stake-unit duplication & unused `strategy.base_unit` (`CFG-UNIT-001`)**
  3. **Auto-scale flag vs static ceiling (`CFG-SCALE-001`)**
  4. **Raw precision upsize keys vs dampen-only lock (`CFG-SIZE-002`)**
- **64 Zero-Reference Leaf Keys Identified (`CFG-UNUSED-001`)** via `python3 config_validator.py --strict --audit-consumers`.

---

## 2. T/M Coverage & Solvency Matrix

Parameters audited from `config_enhanced.yaml`:
- `bot.start_bet_amount = 11.0` KES
- `bot.dry_run_balance = 20,100.0` KES
- `bot.max_bet_amount = 11,253.0` KES (**equals exactly `11 × (2^10 − 1)` = `M = 10`**)
- `bot.max_daily_loss = -11,253.0` KES / `strategy.stop_loss = -11,253.0` KES
- `strategy.T = 5`, `strategy.M = 11`, `strategy.base_M = 11`, `strategy.hist_max_cold = 15`
- `strategy.M_cover_rule = "max(6, hist_max_cold - T + 1)"` (gives **`M = 11`** at `T=5`)
- YAML header comment says `M = max(6, 15 - T)` (gives **`M = 10`** at `T=5`), matching `betting_manager.py:7153` & `7203` (`max(6, hist - base_T)`), whereas `cockpit_config.py:977` & `intelligence_policy.py:428` enforce `max(6, hist - T + 1)`.

| T | M (`hist - T + 1`) | Cost (`11*(2^M-1)`) | Step-M Stake | Solvent vs 20,100 & 11,253? | M (Header `15-T`) | Cost (Header) | Solvent (Header)? |
|---:|---:|---:|---:|---|---:|---:|---|
| 2 | 14 | 180,213 | 90,112 | NO (insolvent, >CRA max 12) | 13 | 90,101 | NO |
| 3 | 13 | 90,101 | 45,056 | NO (insolvent, >CRA max 12) | 12 | 45,045 | NO |
| 4 | 12 | 45,045 | 22,528 | NO (insolvent) | 11 | 22,517 | NO |
| **5** | **11** | **22,517** | **11,264** | **NO (+2,417 over bal, +11 over max_bet)** | **10** | **11,253** | **YES (exact match to limits)** |
| 6 | 10 | 11,253 | 5,632 | YES | 9 | 5,621 | YES |
| 7 | 9 | 5,621 | 2,816 | YES | 8 | 2,805 | YES |

**NRO Dynamic Adjustment Risk (`CFG-TM-005`):**
With `nro_t_min=-2, nro_t_max=2, nro_m_min=-1, nro_m_max=1`, the following deltas yield `T + M < hist_max_cold + 1 (16)`:
- `(dT=-2, dM=-1)`, `(dT=-2, dM=0)`, `(dT=-2, dM=+1)`, `(dT=0, dM=-1)`.
Keep `require_full_cover: true` in `AuthoritativeTMPolicy` so NRO cannot silently reduce combined cold-streak coverage.

---

## 3. Stake-Unit Roles (`CFG-UNIT-001`, `CFG-SCALE-001`)

| Key | Current Value | Actual Runtime Consumers | Status |
|---|---:|---|---|
| `bot.start_bet_amount` | `11.0` | `betting_manager.py:847`, `cockpit_config.py:923`, `betting_manager.py:7155` (fallback) | Active live base stake |
| `strategy.base_stake` | `11.0` | `betting_manager.py:7155`, `backtest_a4.py:627`, `adaptive_governor.py:1084` | Active (matches `start_bet_amount`) |
| `strategy.base_unit` | `1.0` | `config_validator.py:225` and tests only | **NOT consumed by live sizing** |
| `bot.auto_scale_stake` | `true` | Auto-scale pack logic | **Contradicts `max_start_stake: 11.0` & `max_scaled_stake: 11.0`** |

---

## 4. Precision Sizing Dampen-Only Policy (`CFG-SIZE-002`)

- Raw YAML currently has `intelligence.precision.size_mult_max: 1.05` and `intelligence.precision.whale_size_mult: 1.04`.
- Effective runtime policy after our `betting_manager.py:_compute_soft_knobs()` fix enforces `size_mult <= 1.0` whenever `precision_intelligence.allow_upsize=false` and `max_multiplier=1.0` (verified by unit test `TestDampenOnlyCap.test_compute_soft_knobs_enforces_dampen_only_cap`).
- Downstream P1 clamping (`betting_manager.py:10079`) also enforces `[0.90, 1.0]`.

---

## 5. New Architecture & Telegram Coverage

- **Dry-run default:** Effective `True` (`bot.dry_run: true`, runtime fallback fixed to `True`).
- **Virtual/real isolation:** `BetLifecycleLedger.settle_simulated()` updates `virtual_realized_pnl` only; physical `realized_pnl` and `ending_equity` remain untouched.
- **Explicit missing-panel simulation auth:** `missing_panel_sim_auth=False` (no silent fallback masquerading as placement).
- **P0 authorities:** `betting_manager.py:4046–4081` (`_ensure_p0_authorities`) hardcodes `reserve_floor_kes=5.0` and `p2_downgrade_policy=CRADowngradePolicy.HALT`. Recommend exposing these keys explicitly in YAML for transparency.
- **Telegram env vars & health (`CFG-TG-001`):** `get_telegram_health_status()` (`betting_manager.py:12389–12472`) supports `DISABLED`, `MISCONFIGURED`, `MISCONFIGURED_NO_ADMIN`, `DEGRADED`, `STOPPED`, `STARTING`, `OPERATIONAL`. Required env vars (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) are absent in this container (INFO only; supply via local `.env` or OS env vars).

---

## 6. Unreferenced Config Keys (64 keys, `CFG-UNUSED-001`)

Full list reported by `python3 config_validator.py --strict --audit-consumers`:
- `alerts.{balance_update_interval_rounds, cold_streak_threshold, depth_alert_threshold, high_win_threshold}`
- `bot.post_round_delay`
- `chaos.{dampen_high_mult, dampen_low_mult, dampen_med_mult, lock_mult_in_sequence}`
- `chat_rain.{claim_cooldown_s, close_chat_after, fail_cooldown_s, min_wager_5m, observe_only, open_chat_if_needed, poll_cooldown_s, require_live_stakes, stealth_max_ms, stealth_min_ms}`
- `cold_monitor.class5_signal`
- `confidence.recovery.{absorb_high_pct, absorb_medium_pct, absorb_threshold_high, absorb_threshold_medium}`
- `control.{deep_sequence_alert_threshold, min_win_prob_for_entry, panel2_mode}`
- `control.p2_compounding.{early_take_profit_on_deterioration, min_confidence_to_continue, skip_on_mild_hazard}`
- `control.p2_near3_cluster.{apply_when_T_in, budget_stake_mult, min_cluster, soft_arm_p2}`
- `control.tail_momentum.{cluster_size, governor_risk_gated, standalone_queue}`
- `dashboard.prefer_live_status`
- `f35_cockpit_broadcast.broadcast_session_resets`
- `injector.{path_support_min_remaining, residual_after_high_depth, residual_min_step, residual_preferred_max_step, residual_pressure_threshold, residual_trigger_enabled, residual_trigger_k, t_low_early_step, t_low_max_T, t_low_path_frac}`
- `intelligence.gap_markov.{markov_size_mult_high, markov_size_mult_low}`
- `intelligence.precision.{log_gap_markov, p2_prefer_recent_break, se_soft_near_t, se_soft_streak_margin, t2_forbid_if_unfunded}`
- `logging.save_rounds_json`
- `nro.{soft_panel2_gate, tier3_enabled, tier4_enabled}`
- `p2_hunter.{hunter_b_target_50_score, renewal_break_recency, renewal_z_strong, shadow_log_would_win}`

---

## 7. Proposed `config_enhanced.yaml` Edits (Awaiting Approval — NOT Applied)

```yaml
# Option A (RECOMMENDED — matches existing 11,253.0 limits & 20,100.0 balance):
# Reconcile to M = max(6, 15 - T) = 10 at T=5 (or move T=6 if keeping +1 rule).
strategy:
  T: 6                    # Alternative if keeping M_cover_rule (+1): T=6, M=10 costs 11,253.0 (solvent)
  M: 10                   # Matches max_bet_amount: 11253.0 and max_daily_loss: -11253.0
  base_M: 10
  # Keep base_unit documented as minimum unit divisor OR align to 11.0 to eliminate confusion:
  base_unit: 11.0

bot:
  auto_scale_stake: false # Eliminates conflict with static max_start_stake: 11.0 / max_scaled_stake: 11.0

intelligence:
  precision:
    size_mult_max: 1.0    # Align raw YAML with dampen-only runtime lock
    whale_size_mult: 1.0  # Align raw YAML with dampen-only runtime lock

# Option B (if strictly keeping T=5 and M=11 under +1 rule):
# bot.dry_run_balance >= 22517.0, bot.max_bet_amount >= 11264.0,
# bot.max_daily_loss <= -22517.0, strategy.stop_loss <= -22517.0
```

Also recommended for follow-up code alignment once Option A or B is approved: align `betting_manager.py:7153` and `7203` (`max(6, hist - base_T)`) to match the chosen canonical `M_cover_rule`.
