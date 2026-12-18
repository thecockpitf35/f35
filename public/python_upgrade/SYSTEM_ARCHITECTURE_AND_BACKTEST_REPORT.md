# Aviator Dual-Panel System Architecture & Empirical Backtest Report

**Document Scope & Audited Artifacts:**  
This report documents the system architecture, causality invariants, Panel 1 Martingale math, Panel 2 sniper state machine, live cockpit configuration alignment, mid-chain protections, and cross-script forensic discrepancies across:
- **Core Repository Modules (`/public/python_upgrade/`):** `dual_panel_sniper.py`, `cockpit_config.py`, `config_enhanced.yaml`, `config.json`, and `chartpro995.py`
- **Attached Backtest & Forensics Artifacts (`/public/assets/aistudio/`):**
  - `reconciled_system_backtest_e17738f9.py` (`reconciled_system_backtest.py`)
  - `reconciled_system_backtest_79531a07.json` (`reconciled_system_backtest.json`)
  - `post_stop_cold_depth_10stops_ce43338f.py` (`post_stop_cold_depth_10stops.py`)
  - `replay_depth_exposure_comparison_9a7a5556.json` (output of `replay_depth_exposure_audit.py`)
  - `ceilingstop_e75f3933.txt` (CLI output of `p1_ceiling_stops_audit.py` (`ceilingstop.txt`))

> **Note on Remaining Local-PC Assets:** `round_data\all_rounds.jsonl` (`116,260` rounds), `replay_depth_exposure_audit.py`, and `p1_ceiling_stops_audit.py` themselves reside on `C:\Users\HP\Desktop\f-16` and were not attached separately, whereas the exact outputs they produced (`replay_depth_exposure_comparison_9a7a5556.json`, `ceilingstop_e75f3933.txt`, `reconciled_system_backtest_79531a07.json`) and both Python scripts (`reconciled_system_backtest_e17738f9.py`, `post_stop_cold_depth_10stops_ce43338f.py`) are inspected directly here.

---

## 1. System Architecture & Core Invariants (`dual_panel_sniper.py`)

`dual_panel_sniper.py` implements an isolated two-panel execution simulator (`DualPanelExecutionEngine`) built on three non-negotiable invariants (`lines 7–16`):

1. **Strict Causality (`<= t-1`):** Every `MA(20)`, `MACD(12, 26, 9)`, crossover trigger, rolling telemetry quantile regime, and `DynamicTargetLocker` posterior EV estimate consumes exclusively settled outcomes prior to round `t`.
2. **Memorylessness:** Neither stake sizing nor retry bounds ever escalate because a multiplier appears "overdue." Panel 2 retries remain strictly capped (`t_cap_up = 1`, `t_cap_dn = 2`, validated at `lines 340–343`).
3. **Win-Compounded Reloads:** Panel 2 waits in `IDLE_SCANNING` across separate market signals and reloads unlocked net profit exclusively across discrete *winning* sniper chains up to `p2_compound_depth_target` (`1..10`), sweeping protected surplus to `p2_vault_kes`.

### 1.1 Causal Feature Engine (`CausalSignalFeatureEngine`, lines 428–621)

- **Gap Censoring (`gap_censor_sec = 180.0`):** In `observe()` (`lines 485–488`), whenever `(ts_epoch - self._last_ts) > self.gap_censor_sec`, `_gap_breaks` increments and `_reset_segment_indicators()` (`lines 461–475`) wipes `_seg_len`, `_crashes_20`, `_ema12`, `_ema26`, `_macd_count`, `_macd_sig`, `_prev_*` / `_cur_*` pointers, and `_cold_streak` so outage boundaries never inject artificial crossovers or false cold streaks.
- **Indicators & Warmup (`lines 492–523`):**
  - `MA(20)`: `_crashes_20 = deque(maxlen=20)`; returns `None` until `len(_crashes_20) == 20` (`lines 503–505`).
  - `MACD(12, 26, 9)`: Exponential alphas `a12 = 2/13`, `a26 = 2/27`, `a9 = 2/10`; `_cur_macd = _ema12 - _ema26` activates at `_seg_len >= 26`, and `_cur_sig` activates at `_macd_count >= 9` (requiring `34` contiguous post-gap rounds).
- **Zero-Lookahead Telemetry Regimes (`lines 524–547`):** Uses `total_bets` (falling back to `player_count`) in `metric_buf = deque(maxlen=200)`. Once `len(metric_buf) >= 20`, computes `q33 = _percentile(sorted(metric_buf), 0.33)` and `q67 = _percentile(sorted(metric_buf), 0.67)` **before** calling `metric_buf.append(metric_val)` at `line 546`, assigning `"LOW_TRAFFIC"`, `"MID_TRAFFIC"`, or `"HIGH_TRAFFIC"` strictly causally.
- **Crossovers (`get_causal_features`, `lines 550–621`):** Emits `active_signals` over `VALID_SIGNAL_NAMES` (`lines 42–49`): `ma_cross_macd_up`, `ma_cross_macd_dn`, `ma20_below_2x`, `ma20_dip_below_2x`, `sig_cross_macd_from_above`, and `sig_cross_macd_from_below`.

### 1.2 Target Selector (`DynamicTargetLocker`, lines 638–749)

- Maintains counts `_counts[(signal, regime)]` and hit maps `_hits[(signal, regime)][T]` over `candidate_targets = (1.5, 1.75, 2.0, 2.25, 2.5, 3.0)` (`line 287`), ingested strictly post-settlement via `observe_outcome()` (`lines 652–665`).
- **Empirical-Bayes Shrinkage (`_estimate_bucket_ev`, `lines 667–679`):**
  $$\hat{p}(T) = \frac{\text{hits}_T + w_0 \cdot p_0}{n_{\text{obs}} + w_0}, \qquad p_0 = \min\!\left(0.95,\frac{0.99}{T}\right), \qquad \widehat{\text{EV}}(T) = \hat{p}(T)\cdot T - 1$$
  where $w_0 = \text{prior\_strength} = 80.0$ pulls small samples toward a `-1%` house-edge prior.
- **Override Gating (`select_and_lock`, `lines 681–748`):** Selects `(signal_name, regime)` when `regime != "UNKNOWN"` and `n_reg >= min_sample_n (40)` (else `(signal_name, "ALL")`). Overrides `default_target = 2.0` (`<= max_compound_target = 2.0`) only when `n_use >= 40` and `best_t` clears both `best_ev >= 0.015` (`min_ev_edge`) and `(best_ev - ev_def) >= 0.015`.

### 1.3 Exact Per-Round Execution Flow (`step_round`, lines 1324–1340)

On each round `t`, `step_round(crash_multiplier, ts_epoch, total_bets, player_count)` executes in strict causal sequence:

1. **`decide_before_round(ts_epoch)` (`lines 902–1097`):**
   - Pulls `feat = self.features.get_causal_features()` (`<= t-1`) and caches `_prev_signals_for_outcome` and `_prev_regime_for_outcome` (`lines 907–909`). Calling this method twice before `settle_round` is idempotent (`peek_snapshot`, `lines 1406–1425`, supports non-mutating UI reads).
   - Evaluates panel-isolated rolling 24h drawdown brakes (`p1_dd_brake`, `p2_dd_brake`, `lines 911–915`).
   - Resolves `p1_stake` (`_p1_pending_bet`, `lines 921–977`) and Panel 2 sniper state/stake (`_p2_pending_bet`, `lines 982–1087`).
2. **`settle_round(crash_multiplier, ts_epoch, total_bets, player_count)` (`lines 1099–1322`):**
   - Checks UTC day boundary (`int(ts_epoch // 86400.0)`) to reset `_daily_target_locked` (`lines 1113–1117`).
   - Settles Panel 1 (`_p1_pending_bet`, `lines 1123–1169`), updates `_p1_cooldown_left`, resets `_p1_streak` on outage gaps (`gap_broken`), then updates `_p1_streak = 0 if c >= 2.0 else (_p1_streak + 1)`.
   - Settles Panel 2 (`_p2_pending_bet`, `lines 1173–1268`).
   - **Post-Settlement Causality Barrier (`lines 1271–1274`):** Invokes `self.target_locker.observe_outcome(...)` and `self.features.observe(...)` **after** both panels settle round `t`.
   - Updates total-equity and panel-isolated monotonic-peak deques (`_eq_24h_q`, `_p1_eq_24h_q`, `_p2_eq_24h_q`, `lines 1286–1309`) with an `86,400.0`-second sliding eviction window.
3. **Accounting Invariant (`verify_conservation`, `lines 1341–1345`):** Verified `true` with `conservation_error: 0.0` in `reconciled_system_backtest_79531a07.json`:
   $$\left|\text{total\_equity}() - (\text{initial\_bankroll} + \text{p1\_realized\_pnl} + \text{p2\_realized\_pnl})\right| \le 10^{-4}$$

### 1.4 24h Windowing, Walk-Forward & Bootstrap Evaluators

- **`slice_24h_windows` (`lines 173–229`):** Checks whether $\ge 80\%$ of records carry valid timestamps (else slices fixed `3,600`-round chunks). Steps monotonically across `window_sec = 86400.0` while skipping minor backward timestamp jitter (`if t_cur < t0: end_idx += 1; continue`, `lines 217–220`). On `116,260` rounds in `reconciled_system_backtest_79531a07.json`, this yields **`windows_24h: 4`** (Windows 2–4 account for all `22` stops; Window 1 produced `0` stops).
- **`block_bootstrap_monte_carlo` (`lines 1498–1586`):** Precomputes `(b_sum, max_drop)` across overlapping `block_len = 50` round blocks and runs `n_paths = 1000` seeded (`20261216`) Moving Block Bootstrap paths.
- **`run_dual_panel_validation` (`lines 1589–1713`):** Evaluates 11 strategy arms across full archive (`_simulate_stream`), 5 chronological walk-forward folds (`n_folds = 5`), and 1,000-path MBB.

---

## 2. Panel 1 (P1) Martingale Ladder, Stake Sizing & Vault Mechanics

### 2.1 Verified Effective Configuration (`reconciled_system_backtest_79531a07.json`)

| Parameter | Value (`config_enhanced.yaml:860–869` & `DualPanelSniperConfig:259–269`) | Verified Role |
|---|---|---|
| `initial_bankroll` | `20,388.00` | Split `80%` P1 (`16,310.40`) / `20%` P2 (`4,077.60`) |
| `m_base` | `9` | Reference dyadic denominator $2^9 - 1 = 511$ units |
| `p1_base_t` | `6` | Entry trigger: waits for `_p1_streak >= 6` consecutive `< 2.0x` rounds |
| `p1_t_cap` | `5` | Hard ceiling on P1 recovery steps (`effective_p1_eff_cap = 5`) |
| `p1_target_mult` | `1.95` | Auto-cashout target (`net_edge = 0.95`) |
| `p1_vault_share` | `0.50` | `50%` of winning cycle net profit skimmed into `p1_vault_kes` |
| `p1_vault_equity_weight` | `0.75` | `ref_eq = p1_bankroll + 0.75 * p1_vault_kes` |
| `p1_post_stop_cooldown` | `10` | `10`-round cooldown triggered after each ceiling stop |
| `p1_integer_stakes` | `True` | Integer `math.ceil` stakes when liquid bankroll clears threshold |

### 2.2 Exact `compute_p1_unit_schedule(1.95, cap)` Stake & Capital Math (`lines 235–253`)

Each step $k$ solves $s_k = \max(1.0, \operatorname{round}((\text{spent}_{k-1} + 1.0)/0.95, 4))$ with geometric expansion factor $r = 1.95/0.95 \approx 2.05263$:

| Step $k$ | Unit Multiplier $s_k$ | Cumulative Units | Compare Dyadic ($2.0\text{x}$) | Empirical Integer Stakes in `reconciled_system_backtest_79531a07.json` |
|---:|---:|---:|---:|---|
| 1 | `1.0526` | `1.0526` | `1` (cum `1`) | At `u=27`: `29` \| At `u=28`: `30` \| At `u=30`: `32` |
| 2 | `2.1606` | `3.2132` | `2` (cum `3`) | At `u=27`: `59` \| At `u=28`: `61` \| At `u=30`: `65` |
| 3 | `4.4349` | `7.6481` | `4` (cum `7`) | At `u=27`: `120` \| At `u=28`: `125` \| At `u=30`: `134` |
| 4 | `9.1033` | `16.7514` | `8` (cum `15`) | At `u=27`: `246` \| At `u=28`: `255` \| At `u=30`: `274` |
| **5 (`cap=5`)** | **`18.6857`** | **`35.4371`** | **`16` (cum `31`)** | **Cum 5-step stop: `-959` (`u=27`), `-995` (`u=28`), `-1,066` (`u=30`, max stake `561.0`)** |
| 6 | `38.3548` | `73.7919` | `32` (cum `63`) | Cumulative burden `+17.1%` above dyadic `63` |
| 7 | `78.7283` | `152.5202` | `64` (cum `127`) | Cumulative burden `+20.1%` above dyadic `127` |
| 8 | `161.6002` | `314.1204` | `128` (cum `255`) | Cumulative burden `+23.2%` above dyadic `255` |
| **9 (`cap=9`)** | **`331.7057`** | **`645.8261`** | **`256` (cum `511`)** | **Cumulative burden `+26.4%` above dyadic `511`** |
| **10 (`cap=10`)** | **`680.8696`** | **`1,326.6957`** | **`512` (cum `1,023`)** | **Cumulative burden `+29.7%` above dyadic `1,023`** |
| 11 | `1,397.5744` | `2,724.2701` | `1,024` (cum `2,047`) | Exponential tail risk begins |
| 12 | `2,868.7054` | `5,592.9755` | `2,048` (cum `4,095`) | — |
| 13 | `5,888.3953` | `11,481.3708` | `4,096` (cum `8,191`) | Hit under `--uncap-p1` (`T=4` + `13` steps on `17`-cold streak) |
| **14 (`cap=14`)** | **`12,086.7061`** | **`23,568.0769`** | **`8,192` (cum `16,383`)** | **Cumulative burden `+43.86%` above dyadic `16,383`** |

Every single stop in `reconciled_system_backtest_79531a07.json` reconciles down to exact integer `math.ceil(u * s_k)` arithmetic:
- **Stop #1 (`round 604`, `u=28`):** `30 + 61 + 125 + 255 + 524 = 995.00` $\rightarrow$ **`loss: -995.0`**
- **Stop #2 (`round 2296`, `u=27`):** `29 + 59 + 120 + 246 + 505 = 959.00` $\rightarrow$ **`loss: -959.0`**
- **Stop #21 & #22 (`rounds 102503, 105968`, `u=30`):** `32 + 65 + 134 + 274 + 561 = 1,066.00` $\rightarrow$ **`worst_ceiling_stop_loss: -1066.0`**, **`max_stake_seen: 561.0`**.

### 2.3 Why `p1_t_cap = 5` Produced All `22` Stops (`+6,439.80 KES`) While `--uncap-p1` Lost `-5,951.32 KES` With `0` Stops

1. **Exact Mechanism of the `22` Ceiling Stops (`reconciled_system_backtest_79531a07.json`):**
   - `p1_base_t = 6` skips rounds `1..6` of any `<2.0x` streak, and `p1_t_cap = 5` triggers `self.p1_ceiling_stops += 1` deterministically at step 5 (`settle_round`, `lines 1149–1159`) whenever `_p1_step >= p1_eff_cap` (cold round `11`), immediately invoking `_p1_cooldown_left = 10`.
   - Even though `max_cold_streak_lt_target` and `max_cold_streak_lt_2` both reached **`17`** rounds during the `116,260`-round archive, P1 never touches rounds `12..17`—hence `settling_depth_freq == {"5": 22}`, `max_step_seen == 5`, `total_ceiling_stop_loss = -19,166.0`, `p1_cycles_won = 1,041 / 1,063` (`97.93%`), `p1_profit_factor = 1.336`, `p1_vault_kes = 12,802.90`, `p1_ending_bankroll = 9,947.30`, and `final_TOT = 26,827.80` (**`+6,439.80 KES`**, `ROI +31.59%`, `margin +4.6291%`, `max_dd_pct = 18.23%`, `idle_stop_loss_breaches = 0`).
   - Notice the vault asymmetry: liquid `p1_bankroll` actually declined from `16,310.40` to `9,947.30` because `50%` of winning net (`12,802.90 KES`) was swept out to `p1_vault_kes` (`lines 1135–1138`), yet `ref_eq = p1_bankroll + 0.75 * p1_vault_kes` (`line 929`) grew from `16,310` to `19,549`—automatically stepping base unit `u` up from `22` (at the Stop #13 low `p1_bankroll = 8,968.98` / `TOT = 16,941.15`) back up to **`u = 30`** (`-1,066.0`) by Stops #21–22.

2. **Why `--uncap-p1` (`M=14, T=4, cap=14`) Collapsed to `14,436.68 KES` (`-5,951.32`) with `max_step = 13` and `0` Stops:**
   - **Silent Integer-to-Fractional Collapse (`line 931`):** `p1_t_cap = None` sets `_p1_eff_cap = m_base = 14`, pushing `_p1_total_sched_units` to **`23,568.0769`**. The integer mode gate `self.p1_bankroll >= max(45.0, 23568.08 + 14) = 23,582.08` evaluates **`False`** against `16,310.40 KES`, dropping `u_p1` down to **`0.6921 KES/cycle`** (`39x` lower earn rate per win!).
   - **Full Tail Exposure (`T=4`):** Entering 2 rounds earlier (`4 + 13 = 17`) carries losing cycles all the way to step `13` on `17`-round streaks (`11,481.37 * 0.6921 = 7,946.26 KES` sunk in one cycle).
   - **Silent Solvency Halt Bug (`lines 970–976`):** At step `14` (`12,086.71 * 0.6921 = 8,365.21 KES` required), prior vault skims leave liquid `p1_bankroll < cand_s`, causing `decide_before_round()` (`lines 973–976`) to abort the active sequence (`_p1_active = False`, `_p1_step = 0`, `_p1_spent = 0.0`) **without incrementing `p1_ceiling_stops`**, producing `stops = 0` alongside `-5,951.32 KES` loss.

---

## 3. Panel 2 (P2) Sniper State Machine, Target Locker & Root Cause of `0` Shots

### 3.1 State Machine Mechanics (`dual_panel_sniper.py:36–40, 881–900, 982–1087, 1173–1268`)

$$\text{IDLE\_SCANNING} \xrightarrow{\text{signal armed}} \text{SIGNAL\_ARMED} \xrightarrow{\text{immediate}} \text{IN\_SHOT} \longrightarrow \begin{cases} \text{HIT\_RELOADED} \to \text{IDLE\_SCANNING} & (c \ge T_{\text{locked}}) \\ \text{STOP\_RESET} \to \text{IDLE\_SCANNING} & (\text{attempt} \ge t_{\text{cap}} \text{ or } p_2\text{\_stake} \le 0) \end{cases}$$

- **Signal & Retry Bounds (`lines 1031–1036`):** `ma_cross_macd_dn` uses `m_low=5, t_cap=2`; `ma_cross_macd_up` uses `m_low=5, t_cap=1`.
- **Entry Guards (`lines 1012–1019`):** Requires `not p2_dd_brake` (`<25%`), `not _daily_target_locked`, `_p2_cooldown_left == 0`, `p2_consecutive_stops < 4`, `_p2_idle_rounds >= 0`, and `p2_active_bankroll >= 0.05`.
- **Compounding & Vault Sweep (`lines 1045–1063, 1191–1240`):** Splits pure cycle wins `75%` reload / `25%` vault; once `p2_compound_step >= lock_after_compound_step (5)`, ratchets `p2_chain_locked_profit >= 0.50 * p2_chain_net_profit` and sweeps excess above `p2_seed_bankroll` to `p2_vault_kes`, resetting `compound_step = 0`. Exhausting `t_cap` increments `p2_shots_stopped` & `p2_consecutive_stops` (`>= 4` triggers `stop_cooldown_rounds = 20`) and resets `compound_step = 0`.

### 3.2 Proven Root Cause in `reconciled_system_backtest_79531a07.json`

`reconciled_system_backtest_e17738f9.py` calls `_load_yaml_config("config_enhanced.yaml")` and explicitly populates `DualPanelSniperConfig` with `"p2_shadow_mode"` (listed in `reconciled_system_backtest_79531a07.json` under `config_meta.applied_from_yaml`, `line 33`), where **`config_enhanced.yaml:881` sets `p2_shadow_mode: true`**.

Because **`dual_panel_sniper.py:982`** gates the entire Panel 2 engine behind:
```python
if self.enable_p2 and (not self.cfg.p2_shadow_mode):
```
all of Panel 2 (`lines 983–1086`, including `target_locker.select_and_lock()` at `line 1038`) was skipped on every single round of the `116,260`-round replay—producing the exact observed zeros in `reconciled_system_backtest_79531a07.json`:
- `p2_active_bankroll: 4077.6` (`20,388.0 * 0.20 = 4,077.60 KES` completely untouched),
- `p2_realized_pnl: 0.0`, `p2_turnover: 0.0`, `p2_shots_armed: 0`,
- `target_locker_total_locks: 0`, `target_locker_overrides: 0`.

---

## 4. Live Cockpit Configuration Reconciliation & Mid-Chain Stop-Loss Semantics

| Live Cockpit Metric | Exact Origin in Repo | Mathematical Derivation |
|---|---|---|
| Total Equity `20,388.00 KES` | Live wagerable + vault | `19,657.00 + 731.00 = 20,388.00 KES` |
| `Effective Stop Loss: -8,500.00 KES` | `config_enhanced.yaml:58,92` $\rightarrow$ `cockpit_config.py:994–996` $\rightarrow$ `chartpro995.py:4141–4158` | `min(abs(-8500.0), 19657.0 - bare_min) = 8,500.00 KES` |
| `UNLOCKED` (Class 7+ Defense) | `config_enhanced.yaml:94` (`adjuster_locked: false`) | Permits `compute_dynamic_T()` (`chartpro995.py:2404–2495`) & `adapt()` (`line 2565`) |
| `Target T=4` | `config_enhanced.yaml:112` (`normal_floor: 4`) + `chartpro995.py:2423–2495` | Class-5/6 / exploit regime steps `T` from anchor `5` down to `4` |
| `Depth M=14` | `cockpit_config.resolve_adaptive_m_ceiling(19657.0, 1.0, obs_max_cold=20, T_entry=4)` (`lines 1555–1603`) | $\lfloor \log_2(1 + 19657) \rfloor = 14$ ($16,383 \le 19,657 < 32,767 \implies$ `M=14`, `PRIORITIZED_M14`) |
| `18` rounds survivability | `chartpro995.compute_capital_survival_audit()` (`line 4221`) | `T_entry + max_m_surv = 4 + 14 = 18` rounds |

### Mid-Chain Protection & Stop-Loss Semantics

1. **Active Sequence `M` Freeze (`chartpro995.py:2572–2582` & `3009–3013`):** While `active_bet_sequence` is `True`, `adapt()` returns early and preserves `current_M = active_seq_M`.
2. **CRA Protection (`config_enhanced.yaml:556`, `cockpit_config.py:1090`):** `cra_abort_active_on_high: false` ensures elevated CRA states never terminate live recovery sequences.
3. **Idle-Gated Session Stop-Loss (`chartpro995.py:3236–3240`):** `if self.profit <= self.stop_loss: self.session_active = False` only runs when `active_bet_sequence` is `False` (matching `reconciled_system_backtest_e17738f9.py:267`, which only checks nominal stop-loss breach `if (not eng._p1_active)`).
4. **Allowed Pre-Submission Mid-Chain Halts (`chartpro995.py:3061–3223`):** Only (a) `martingale_step >= seq_M`, (b) X12 Triangle ACD exit (`line 3061`), (c) `check_pre_step_solvency_and_stop_loss()` (`cockpit_config.py:1722–1765`, `chartpro995.py:3078–3192` allowing compression only if strictly net-positive), and (d) `NetworkGuardian` connectivity gating (`line 3211`).
5. **Simulator Risk Controls (`dual_panel_sniper.py`):** `max_24h_drawdown_pct = 0.25` (`lines 911–928, 1013`) and `max_consecutive_stops = 4` / `stop_cooldown_rounds = 20` (`lines 1015–1016, 1250–1252`) only block new P1/P2 chain entries.

---

## 5. Forensic Reconciliation Across `reconciled_system_backtest`, `replay_depth_exposure_audit`, `ceilingstop.txt` & `post_stop_cold_depth_10stops`

Inspecting all five attached files side-by-side exposes why earlier audit runs produced contradictory numbers (`336` stops / `depth=2/5` / `max_observed_p1_step=0` / identical results for depth `5, 9, 10`) compared to the reconciled run (`22` stops / `depth=5` / `+6,439.80 KES`):

| Discrepancy | Exact Proof in Attached Files | Impact on Numbers |
|---|---|---|
| **1. `replay_depth_exposure_audit` mutated the WRONG attribute (`p2_compound_depth_target`, NOT `p1_t_cap`)** | `replay_depth_exposure_comparison_9a7a5556.json` (`lines 96, 118, 140`) explicitly records `"cap_attrs_set": "p2_compound_depth_target"` for all three runs (`depth_cap = 5, 9, 10`). | `p1_t_cap` stayed locked at `5` across all three runs! Thus `depth_cap = 5, 9, 10` all produced the exact same `total_stops: 336`, `total_stop_loss: -44977.0`, `worst_single_stop_loss: -585.0`, `min_TOT: 15348.39`, and `max_observed_p1_stake: 561.0` (`final_TOT` shifted slightly from `24334.77` to `24282.39` solely from P2 compounding depth!). |
| **2. `step_round()` return dict lacks `"p1_step"`** | `dual_panel_sniper.py:1315–1322` returns `round_pnl, p1_pnl_delta, p2_pnl_delta, total_equity, p2_state, p2_compound_step` — no `p1_step`. | `replay_depth_exposure_comparison_9a7a5556.json` reported `"max_observed_p1_step": 0` across all three runs despite `"max_observed_p1_stake": 561.0`. `reconciled_system_backtest_e17738f9.py:211–213` fixes this by reading `eng._p1_active`, `eng._p1_step`, `eng._p1_spent` directly. |
| **3. Hardcoded dyadic `2.0x` exposure tables in `replay_depth_exposure_comparison_9a7a5556.json`** | `exposure_schedules` (`lines 193–393`) assumes `29 * 2^(k-1)` (`29, 58, 116, 232, 464`, sum `899` at depth 5; `14,819` at depth 9; `29,667` at depth 10). | Actual engine runs at **`p1_target_mult = 1.95`** (`compute_p1_unit_schedule(1.95, 5)`), where stakes at `u=27` are `29, 59, 120, 246, 505` (sum `959`), at `u=28` are `30..524` (sum `995` = Stop #1), and at `u=30` reach `561.0` (sum `1,066` = Stops #21–22), NOT `464`. |
| **4. Phantom `2/5` & multi-round split stops in `ceilingstop_e75f3933.txt` (`336` stops vs real `22`)** | Compare `ceilingstop_e75f3933.txt` `#1 r=601 (from 600, depth=2/5, -88.0)` and `#2 r=603 (from 602, d_rounds=2, -366.0)` against real `reconciled_system_backtest_79531a07.json` Stop #1 (`stop_round=604, from_round=600, depth=5, -995.0`). Also `#15=6113 (-85)`, `#16=6115 (-353)`, `#17=6255 (from 6116, -512)` vs real Stop #3 (`stop_round=6116, from_round=6112, -924.0`). | `p1_ceiling_stops_audit.py` did **not** read `eng.p1_ceiling_stops` (`reconciled_system_backtest` only hit `22` stops across all `116,260` rounds). Instead, its stop detector fractured single real 5-step P1 chains into multiple 2-step losses (`29+59=88`, `120+246=366`) plus `10` long-span artifacts whose `from_round` (`6116, 6404, 23306, 26091, 32299, 34309, 64688, 71459, 82734, 105968`) matches exact real P1 stop rounds (`#3, #4, #8, #10, #11, #13, #17, #18, #19, #22` in `reconciled_system_backtest_79531a07.json`), inflated by idle/P2 drawdown because P2 wasn't shadowed in that audit (`20,000` without `config_enhanced.yaml`). |
| **5. `post_stop_cold_depth_10stops.py` mixes default P2 config with `ceilingstop.txt` coordinates** | `post_stop_cold_depth_10stops_ce43338f.py:19–30, 62–65` hardcodes `TARGET_10_STOPS` from `ceilingstop.txt` (`stop_round = 6255, 6417, ...`) and initializes `DualPanelSniperConfig(initial_bankroll=20000.0, p2_compound_depth_target=5)` without `config_enhanced.yaml`. | Evaluates post-stop streaks from the phantom `stop_round` (`6255, 6417`) rather than the actual P1 ceiling-stop completion round (`6116, 6404`), and runs live P2 (`p2_shadow_mode=False`) unlike `reconciled_system_backtest`. |
| **6. `p2_shadow_mode` split (`YAML` vs `config.json` vs `chartpro995.py`) & YAML fallback stub** | `config_enhanced.yaml:881` sets `p2_shadow_mode: true`, whereas `config.json:25` sets `false` and `chartpro995.py:1320` hardcodes `p2_shadow_mode=False`. Meanwhile `reconciled_system_backtest_e17738f9.py:34–38` stubs `_fallback_parse_simple_yaml` to `{}` if `PyYAML` is absent (silently falling back to dataclass defaults with `p2_shadow_mode=False` on environments lacking `PyYAML`). | Causes backtest results to diverge dramatically (`p2_shots_armed = 0` vs active P2 compounding) across environments and scripts. |
| **7. Uncounted solvency halts & low-`u` `ceil` drift in `dual_panel_sniper.py`** | `lines 970–976` close P1 when liquid `p1_bankroll < cand_s` without incrementing `p1_ceiling_stops`; `lines 944, 967` apply raw `math.ceil()` without `cockpit_config.compute_loss_free_step_stake` (turning steps `3..14` net-negative if forced at `u=1` with `1.95x`). | Explains why `--uncap-p1` reports `p1_ceiling_stops = 0` despite `-5,951.32 KES` loss at step `13/14`. |
