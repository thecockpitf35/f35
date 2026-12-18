# Right-Triangle >=100x Geometry & Panel 2 Upgrade Research Report

- **Generated (UTC)**: `2026-12-14T09:52:24.078508+00:00`
- **Data Source**: `STANDALONE FALLBACK (fair, 3000 rounds; round_data/all_rounds.jsonl not found)` (3,000 rounds, 37 `>=100x` peaks, 37 isolated triangles, 0 back-to-back echoes, empirical rate `1.233%` vs theory `0.970%`)
- **Integrity Guard**: `1` outage gaps (`>180s`) censored; `0` raw `round_idx` jumps logged; `67` Bets Vol dropouts masked
- **Axis Normalization**: `1x X-unit = 20 rounds`, `1x Y-unit = 2.0 log10 decades (1x->100x)`, `1x T-unit = 300s`
- **Kill-Switch Verdict**: **`LOCKED_SHADOW_ONLY`** — 0/7 triangle signals & 0/40 cashout sweep cells cleared BH-FDR q<0.05 & Wilson LCB > break-even; live weight locked at 0.00

## 1. Height Band (`H*`) Consistency & Arrival Span Summary

| Height H | n | Share % | Next-1r >=100x | Next-5r >=100x | 5r Lift | p-val | Span Mean (r) | Span SD | Span SE | CV | Consistency |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 2x | 1446 | 48.20% | 0.0145 | 0.0616 | 1.00x | 0.9982 | 79.8 | 72.7 | 2.00 | 0.911 | 0.15102 |
| 3x | 925 | 30.83% | 0.0140 | 0.0541 | 0.88x | 0.2531 | 80.4 | 72.5 | 2.49 | 0.902 | 0.13397 |
| 5x | 556 | 18.53% | 0.0144 | 0.0630 | 1.02x | 0.8798 | 78.7 | 70.9 | 3.12 | 0.901 | 0.15618 |
| 10x | 250 | 8.33% | 0.0040 | 0.0440 | 0.71x | 0.2276 | 77.4 | 69.6 | 4.62 | 0.899 | 0.07737 |
| 20x | 105 | 3.50% | 0.0000 | 0.0476 | 0.77x | 0.5452 | 83.4 | 74.4 | 7.56 | 0.893 | 0.05466 |
| 50x | 32 | 1.07% | 0.0000 | 0.0312 | 0.51x | 0.4733 | 73.2 | 63.8 | 11.64 | 0.871 | 0.02030 |
| 100x | 37 | 1.23% | 0.0000 | 0.0541 | 0.88x | 0.8484 | 71.9 | 79.2 | 13.39 | 1.101 | 0.02985 |
| 200x | 21 | 0.70% | 0.0000 | 0.0476 | 0.77x | 0.7897 | 81.8 | 86.7 | 19.89 | 1.059 | 0.02060 |
| 500x | 9 | 0.30% | 0.0000 | 0.0000 | 0.00x | 0.4416 | 66.9 | 73.3 | 25.93 | 1.097 | 0.00000 |

> **Top-Ranked Sub-100x Band (`H*`)**: `5x` (n=556, 5r lift=1.02x, p=0.8798, sig=False) — NOT statistically significant (p=0.8798 >= 0.05, lift=1.023x); do NOT treat as predictive entry edge.

## 2. Isolated Triangle Archetype & Adjacent-Span Frequency Table (`valley_w20` Anchor)

| Ascent Pattern | Adjacent Bucket | n | Share % | Δx Mean (r) | Δx Med | Δx Mode | Δx SD | Δx SE | p10-p90 (r) | θ Mean (°) | Slope (dec/r) | Vol Green % |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|
| SINGLE_STEP_SPRINGBOARD | 1-5r (Ultra-Compact) | 8 | 21.6% | 3.2 | 3.5 | 2.0 | 1.2 | 0.41 | 2-4 | 81.9° | 0.8311 | 51.0% |
| DOUBLING_LADDER (>=2 steps ~2x) | 11-20r (Tight Swing) | 8 | 21.6% | 13.8 | 13.0 | 12.0 | 2.5 | 0.90 | 12-17 | 59.8° | 0.1778 | 52.4% |
| STEPWISE_CLIMB (>=2 intermediate highs) | 11-20r (Tight Swing) | 5 | 13.5% | 16.8 | 16.0 | 16.0 | 2.3 | 1.02 | 15-19 | 58.7° | 0.1710 | 49.0% |
| DOUBLING_LADDER (>=2 steps ~2x) | 6-10r (Compact) | 4 | 10.8% | 8.2 | 8.5 | 9.0 | 1.0 | 0.48 | 7-9 | 70.4° | 0.2866 | 45.4% |
| SINGLE_STEP_SPRINGBOARD | 11-20r (Tight Swing) | 3 | 8.1% | 18.3 | 18.0 | 17.0 | 1.5 | 0.88 | 17-20 | 57.1° | 0.1583 | 51.0% |
| SINGLE_STEP_SPRINGBOARD | 6-10r (Compact) | 3 | 8.1% | 7.7 | 7.0 | 6.0 | 2.1 | 1.20 | 6-9 | 72.3° | 0.3261 | 52.4% |
| DIRECT_IMPULSE_SPIKE | 1-5r (Ultra-Compact) | 3 | 8.1% | 1.0 | 1.0 | 1.0 | 0.0 | 0.00 | 1-1 | 87.4° | 2.2916 | 66.7% |
| STEPWISE_CLIMB (>=2 intermediate highs) | 6-10r (Compact) | 2 | 5.4% | 10.0 | 10.0 | 10.0 | 0.0 | 0.00 | 10-10 | 64.7° | 0.2117 | 55.0% |
| DOUBLING_LADDER (>=2 steps ~2x) | 1-5r (Ultra-Compact) | 1 | 2.7% | 4.0 | 4.0 | 4.0 | 0.0 | 0.00 | 4-4 | 82.5° | 0.7597 | 50.0% |

## 3. Purged Walk-Forward OOS Validation & BH-FDR Kill-Switch Audit

| Causal Signal | Target | OOS Bets | Hits | OOS WR | Break-Even | Wilson LCB | OOS EV/u | p-val | BH-FDR q | Approved |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `TRI_COMPACT_STEP_T100` | 100x | 362 | 3 | 0.0083 | 0.0100 | 0.0028 | -0.1713 | 0.6348 | 0.9768 | NO (LOCKED) |
| `TRI_DOUBLING_ASCENT_T100` | 100x | 578 | 7 | 0.0121 | 0.0100 | 0.0059 | +0.2111 | 0.8378 | 0.9768 | NO (LOCKED) |
| `TRI_VOL_GREEN_MOMENTUM_T100` | 100x | 62 | 0 | 0.0000 | 0.0100 | 0.0000 | -1.0000 | 0.4046 | 0.9768 | NO (LOCKED) |
| `TRI_SHTC_OVERDUE_CONFLUENCE_T100` | 100x | 329 | 4 | 0.0122 | 0.0100 | 0.0047 | +0.2158 | 0.8643 | 0.9768 | NO (LOCKED) |
| `P2_SPRINGBOARD_2X` | 2x | 1304 | 618 | 0.4739 | 0.5000 | 0.4469 | -0.0522 | 0.6196 | 0.9768 | NO (LOCKED) |
| `P2_TRIANGLE_3X` | 3x | 488 | 144 | 0.2951 | 0.3333 | 0.2563 | -0.1148 | 0.5602 | 0.9768 | NO (LOCKED) |
| `P2_TRIANGLE_5X` | 5x | 1336 | 248 | 0.1856 | 0.2000 | 0.1657 | -0.0719 | 0.9768 | 0.9768 | NO (LOCKED) |

## 4. Post-100x Decay & Sub-2x Snapback Audit

- **Immediate `+1r` Post-100x (n=37)**: sub-2x=51.4%, echo>=10x=2.70%, echo>=100x=0.00%
- **Post-100x `+1..5r` Window (n=185)**: sub-2x=51.4%, echo>=10x=7.57%, echo>=100x=1.08%
- **Full Archive Baseline (n=3000)**: sub-2x=50.5%, echo>=10x=9.57%, echo>=100x=1.23%

## 5. Point-Level Telemetry (`t-1` Pre-Peak vs Non-100x Baseline)

- **Pre-100x (n=37)**: RSI(14)=49.02, MACD_hist=-0.516, Slope=0.0888, VolGreen(valid)=59.5%, Sub2xGrind=13.5%, GapZ=0.01, DoublingStep=32.4%
- **Non-100x (n=2958)**: RSI(14)=49.72, MACD_hist=0.007, Slope=0.1002, VolGreen(valid)=50.0%, Sub2xGrind=11.5%, GapZ=0.18, DoublingStep=35.4%

## 6. Pattern-Miner & Panel 2 (Live + Shadow Mode) Upgrade Design

1. **Pattern-Miner Feature Extension (`PreCursorPatternTracker` & `AGMEngine`)**: Append normalized causal triangle telemetry (`dx_tilde`, `slope_log`, `hyp_norm`, `doubling_steps`, masked `vol_green_share`) computed strictly on `<= t` inside the current continuous segment.
2. **Panel 2 Live Execution (`select_secondary_panel_cashout`)**: Triangle weights remain **0.00** whenever `CausalSignalCalibrator.shtc_signal_active == False`, `TriangleShadowScorer.research_kill_switch_locked == True`, `BackboneGuardian` posture is `CAUTIOUS/DEFENSIVE/STAND-DOWN`, or `WaveSessionTracker.phase == 'SUB2X_GRIND'`.
3. **Panel 2 Ambitious Shadow Mode (`TriangleShadowScorer`)**: Independently scores and logs candidate Panel 2 entries & targets (`2x, 3x, 5x, 10x, 20x, 50x, 100x`) to `logs/panel2_shadow_log.jsonl`, enforcing joint BH-FDR (`q < 0.05`) across all targets before promotion.

## 7. Causal Cashout Threshold EV Sweep (`1.5x..100x`, Purged OOS)

| Signal / Regime | Target | Bets | Hits | OOS WR | Break-Even | Wilson LCB | EV/u | BH-FDR q | Approved |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `SWEEP_SUB2X_STREAK_GE5_T100` | 100x | 69 | 1 | 0.0145 | 0.0100 | 0.0026 | +0.4493 | 1.0000 | NO |
| `SWEEP_SUB2X_STREAK_GE5_T10` | 10x | 69 | 9 | 0.1304 | 0.1000 | 0.0702 | +0.3044 | 1.0000 | NO |
| `SWEEP_SHTC_OVERDUE_Z125_T100` | 100x | 336 | 4 | 0.0119 | 0.0100 | 0.0046 | +0.1905 | 1.0000 | NO |
| `SWEEP_UNCONDITIONAL_ALL_OOS_T100` | 100x | 1895 | 21 | 0.0111 | 0.0100 | 0.0073 | +0.1082 | 1.0000 | NO |
| `SWEEP_SUB2X_STREAK_GE5_T5` | 5x | 69 | 15 | 0.2174 | 0.2000 | 0.1364 | +0.0870 | 1.0000 | NO |
| `SWEEP_SUB2X_STREAK_GE5_T3` | 3x | 69 | 24 | 0.3478 | 0.3333 | 0.2462 | +0.0435 | 1.0000 | NO |
| `SWEEP_SHTC_OVERDUE_Z125_T50` | 50x | 336 | 7 | 0.0208 | 0.0200 | 0.0101 | +0.0417 | 1.0000 | NO |
| `SWEEP_POST_100X_WITHIN_5R_T2` | 2x | 104 | 52 | 0.5000 | 0.5000 | 0.4056 | +0.0000 | 1.0000 | NO |
| `SWEEP_SHTC_OVERDUE_Z125_T1.5` | 1.5x | 336 | 222 | 0.6607 | 0.6667 | 0.6085 | -0.0089 | 1.0000 | NO |
| `SWEEP_SUB2X_STREAK_GE5_T2` | 2x | 69 | 34 | 0.4928 | 0.5000 | 0.3783 | -0.0145 | 1.0000 | NO |
| `SWEEP_SHTC_OVERDUE_Z125_T2` | 2x | 336 | 163 | 0.4851 | 0.5000 | 0.4321 | -0.0298 | 1.0000 | NO |
| `SWEEP_UNCONDITIONAL_ALL_OOS_T2` | 2x | 1895 | 915 | 0.4829 | 0.5000 | 0.4604 | -0.0343 | 1.0000 | NO |
| `SWEEP_UNCONDITIONAL_ALL_OOS_T1.5` | 1.5x | 1895 | 1216 | 0.6417 | 0.6667 | 0.6198 | -0.0375 | 1.0000 | NO |
| `SWEEP_POST_100X_WITHIN_5R_T100` | 100x | 104 | 1 | 0.0096 | 0.0100 | 0.0017 | -0.0385 | 1.0000 | NO |
| `SWEEP_POST_100X_WITHIN_5R_T50` | 50x | 104 | 2 | 0.0192 | 0.0200 | 0.0053 | -0.0385 | 1.0000 | NO |
| `SWEEP_POST_100X_WITHIN_5R_T1.5` | 1.5x | 104 | 66 | 0.6346 | 0.6667 | 0.5388 | -0.0481 | 1.0000 | NO |
