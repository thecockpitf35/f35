# Phase 1B Pre-Registration Specification

**Status:** LOCKED BEFORE EXECUTION  
**Created:** 2026-12-22  
**Random Seed (Default):** `20261222`  
**Scope:** Empirical evidence suite under `research/phase1b/` — zero edits to existing source, config, or database.

Do **not** modify any threshold, hypothesis, split rule, or pass rule below after seeing real-data results. Log any post-hoc deviation in the **Deviation Log** at the bottom of this file.

---

## 1. Data Access, Read-Only Guarantees & Exclusions

- **Sources (priority order):**
  1. Explicit `--db <path>` or `--jsonl <path>` CLI argument.
  2. `F35_DB_PATH` / `aviator_data.db` opened strictly via SQLite read-only URI `file:<abs_path>?mode=ro` (no writes, no schema migration, no WAL checkpoint).
  3. `F35_ROUNDS_FILE` / `AVIATOR_JSONL_PATH` / `round_data/all_rounds.jsonl` opened strictly with `"r"` / `"rb"`.
- **Untestable inputs explicitly excluded (no unlabelled proxies):**
  - `GEX` (options gamma exposure)
  - `order-book / traded delta`
  - `footprint absorption`
- **Ordering:** SQLite rows ordered by `rowid` (preserving ingestion order when `round_number` resets); JSONL lines ordered by file line order. Both are audited for non-monotonic `round_number` and timestamps.
- **Exclusion rules (recorded verbatim in `section_a_soundness.json`):**
  1. Decoding error (unparseable JSON line / non-dict record).
  2. Missing or non-numeric `crash_multiplier`, `NaN`, `Inf`, or `crash_multiplier < 1.0`.
  3. Exact duplicate identity: repeated non-empty `server_round_id`, repeated non-empty `round_event_id`, or duplicate `(round_number, timestamp, crash_multiplier)`.
- **Segment breaks (NOT excluded, used to reset causal state):**
  - `gap_sec > 180.0` between consecutive retained timestamps, **or**
  - `round_number` decreases (`r_i <= r_{i-1}`, i.e. reset/rewind), **or**
  - `round_number` jumps forward by `> 1` (`r_i - r_{i-1} > 1`, missing round gap).
- **Time-ordered train/test split:**
  - **Discovery / tuning split:** first **70%** of retained rounds (`0 .. floor(0.70 * N) - 1`).
  - **Held-out validation split:** last **30%** of retained rounds (`floor(0.70 * N) .. N - 1`), executed **once** with thresholds locked from pre-registration / discovery.
  - Note: a segment break is forced at the discovery→holdout boundary for fresh indicator/pattern evaluation, or noted transparently when running continuous causal replay for production engines (`TriangleACDController`, `TriangleShadowScorer`). Both continuous-state-at-boundary and cold-reset holdout metrics are not double-counted; primary holdout reporting uses the causal state carried strictly from `< split_idx` with zero future leakage.

---

## 2. Canonical Definitions & Targets

- **Targets evaluated:** `T = 1.95` and `T = 2.00`.
- **Break-even hit rates (`1 / T`):**
  - At `T = 2.00`: **`0.500000`** (`50.0%`).
  - At `T = 1.95`: **`0.512821`** (`51.28%`, rounded `51.3%` in brief).
- **Hit indicator at round `t`:** `hit_T[t] = 1` if `crash[t] >= T` else `0`.
- **Implied house edge:** `1 - T * P(crash >= T)` (also theoretical Aviator `~0.03` / `3%` reference reported alongside observed).
- **Canonical 18 chart patterns (deduplicated from Attachment 1):**
  1. `bearish_double_top`
  2. `bearish_head_and_shoulders`
  3. `bearish_rising_wedge`
  4. `bearish_expanding_triangle`
  5. `bearish_triple_top`
  6. `bullish_double_bottom`
  7. `bullish_inverted_head_and_shoulders`
  8. `bullish_falling_wedge`
  9. `bullish_expanding_triangle`
  10. `bullish_triple_bottom`
  11. `bullish_flag`
  12. `bullish_pennant`
  13. `ascending_triangle`
  14. `symmetrical_triangle`
  15. `bearish_flag`
  16. `bearish_pennant`
  17. `descending_triangle`
  18. `symmetrical_expanding_triangle`
- **Excluded duplicates (not double-counted):** second occurrences of *Bearish Rising Wedge* and *Bullish Falling Wedge* on Attachment 1.
- **Series tested for Section E patterns:**
  1. `cumulative_winloss_walk`: `S[t] = S[t-1] + (+1 if crash[t] >= 2.0 else -1)`, reset to `0.0` at segment breaks.
  2. `cumulative_flat_profit`: `P[t] = P[t-1] + ((2.0 - 1.0) if crash[t] >= 2.0 else -1.0)` (identical increment on `T=2.0`, separately implemented for `T=1.95`: `+(1.95 - 1.0)` vs `-1.0`), reset to `0.0` at segment breaks.
  3. `log2_multiplier`: `L[t] = log2(max(1.0, crash[t]))`.
- **Causal swing pivot definition (`k in {2, 3, 5}`):**
  - Evaluated strictly inside each continuous segment.
  - A candidate index `p` is a **pivot high** iff `y[p] > max(y[p-k..p-1])` and `y[p] >= max(y[p+1..p+k])` (strictly left, weak right to avoid ties creating dual pivots; symmetric for **pivot low**).
  - Crucially, pivot `p` is **only revealed and usable at decision round `t >= p + k + 1`** (when forecasting `round[t]`, rounds `0..t-1` are known, so `p + k <= t - 1`).
- **Fib retracement levels (second-hand AI summary of video):**
  - After a confirmed pivot low → pivot high up-structure swing `[low_val, high_val]` with range `R = high_val - low_val > 0`:
    - Retracement depth `d = (high_val - y[t-1]) / R`.
    - `fib_705_zone`: `0.665 <= d < 0.746` (centered on `0.705`)
    - `fib_788_zone`: `0.746 <= d < 0.837` (centered on `0.788`)
    - `fib_886_zone`: `0.837 <= d <= 0.886` (centered on `0.886`)
    - `fib_invalidated`: `d > 0.886`
  - Tolerance boundaries are the midpoints between `0.705`, `0.788`, `0.886` (symmetric `±0.04` around `0.705`).
- **Direction hypothesis for each pattern / indicator:**
  - All signals are evaluated for predicting **next-round `crash[t] >= T`** (two-sided vs baseline for descriptive stats; **one-sided LCB > break-even** for the Pass Rule).

---

## 3. Section-by-Section Test Definitions

### Section A — Data Soundness
Report exact raw count, retained count, date range (min/max timestamp), decoding errors, impossible values, duplicates by key, missing round numbers, gaps `> 180.0s`, `round_idx` resets/stalls, volume/player valid coverage, and full exclusion table.

### Section B — Baseline & Memoryless Checks
- `P(crash >= T)` and 95% Wilson CI for `T = 1.95` and `T = 2.00`, implied house edge.
- Autocorrelation `r_k` for lags `k = 1..20` on `hit_2.0`, `hit_1.95`, and `log2(crash)` + Ljung-Box `Q(20)` p-value.
- Wald-Wolfowitz runs test on `hit_2.0` and `hit_1.95` (continuous segments only, pooled Z).
- Markov order 1–5 transition contingency tests (G-test / chi-square with exact `df = 2^m - 1`, continuous segments only) on binary `hit_2.0`.
- Cold-streak (`< 2.0x`) and hot-streak (`>= 2.0x`) length distributions vs geometric `p*(1-p)^(L-1)` (chi-square goodness-of-fit pooling expected `< 5`, plus max CDF discrepancy KS-like metric).
- Drift across hour-of-day (0–23 UTC/local as stored), day-of-week (0–6), and calendar month (`YYYY-MM`) via Pearson chi-square homogeneity test.

### Section C — Production Engines Replay (Separately)
Import **real** `triangle_acd.TriangleACDController`, `triangle_acd.DeepColdRadar`, and `backbone_guardian.TriangleShadowScorer`.
- Keep `triangle_acd_shadow_mode = True`.
- Record state/score **strictly before** calling `observe()` / `observe_and_score()` on round `t` (forecasting `t` from `< t`).
- `TriangleACDController` states: `square_state` in `("x0", "x1", "x2", "x3", "xp")` (**`x3` evaluated separately!**) and `regime_state`. Also compute `x3 vs x2` two-proportion difference z-test to decide whether data can distinguish them.
- `TriangleShadowScorer` bands on `shadow_confidence` and `per_target_score[2.0]`: `[0.0, 0.25)`, `[0.25, 0.45)`, `[0.45, 0.65)`, `[0.65, 0.85)`, `[0.85, 1.0]`.
- Per state/band: `n`, `hits`, `hit_rate`, 95% Wilson CI, corrected Wilson CI, `diff_vs_baseline`, `z_vs_baseline`, `p_vs_baseline`, `bh_q`, and Pass-Rule status.

### Section D — Cost of Audit Findings
1. **Missing `ts_epoch`/`gap_sec` in `chartpro995.py:2854–2862`:** replay `TriangleShadowScorer` with real `(ts_epoch, gap_sec)` vs without them; count rounds where internal segment/buffer/score differs (`|delta_conf| > 1e-9` or `dx` differs).
2. **`round_idx` stall (`triangle_acd.py:495–500`):** replay `TriangleACDController` with raw `round_number` vs strictly monotonic synthetic sequence index; count rounds silently skipped and state mismatches.
3. **Docstring vs code (`ema_slope_prev > 0.0` vs `> -0.05`):** count rounds where `_classify_with_square()` changes state/regime under `> 0.0` vs `> -0.05`, and compare hit rates on the disagreement slice.
4. **OOS-fold climatology quirk (`triangle_acd.py:1821–1823`):** compare `two_proportion_z_pvalue` using `mean_train_clim` (current code) vs OOS-fold unconditional hit rate across expanding walk-forward folds (5 folds, `purge=250`).
5. **Sliding-window base-vertex jumps (`backbone_guardian.py:1499`):** count consecutive continuous rounds where `base_round_idx = r_idx - dx` changes while neither a new lower low occurred nor a gap break occurred (pure rolling-window eviction jump).

### Section E — Patterns, Retracements & Indicators
Evaluate strictly causally inside continuous segments on both Discovery (70%) and Holdout (30%):
- All 18 canonical patterns × 3 series × `k in {2, 3, 5}` (`18 × 3 × 3 = 162` pattern signals, active on the round immediately following pattern completion / breakout trigger).
- Fib retracements (`705`, `788`, `886`, `invalidated`) on `cumulative_winloss_walk` and `log2_multiplier` (`k in {2, 3, 5}`).
- MA20 sieve (`ma20_sieve_active` from `TriangleACDController`), plus standalone mean-reversion flags.
- Standard `chart_indicators.py` (or exact stdlib mirror when `numpy`/`pandas` unavailable):
  - `MACD(12, 26, 9)`: `macd_above_signal`, `macd_below_signal`, `hist_bull_cross`, `hist_bear_cross`, `macd_positive`, `macd_negative`
  - `Wilder RSI(14)`: `<30`, `30-45`, `45-55`, `55-70`, `>70`
  - `Bollinger Bands(20, 2.0)`: `below_lower`, `inside`, `above_upper`
  - `Volume (total_bets_placed) vs MA(20)` (dropout-safe): `<0.8x`, `0.8-1.2x`, `>1.2x`, `>1.5x`
  - `Player count vs MA(20)` (dropout-safe): `<0.8x`, `0.8-1.2x`, `>1.2x`, `>1.5x`
- Cold-depth monitors: `cur_cold_prev` buckets (`0, 1, 2, 3, 4, 5, 6-8, 9-11, 12+`) and `DeepColdRadar` warning levels (`NONE`, `ELEVATED_12PLUS`, `EXTREME_15PLUS`, `CEILING_BREAK_RISK`).

### Section F — Pipeline Trust / Calibration
- **Negative control 1 (Shuffled):** Fisher-Yates shuffle of retained crash values (seed `20261222`); re-run key Section B/C/E tests; report empirical false-positive rate at raw `p < 0.05` and BH-FDR `q < 0.05`.
- **Negative control 2 (Simulated Memoryless):** i.i.d. draws calibrated to observed `P(crash >= 2.0)` / Pareto-like Aviator multiplier distribution (fixed seed `20261222 + 1`); verify null false-positive control.
- **Positive control (Planted Signal):** synthetic sequence with baseline `p = 0.485`, elevated to `p = 0.62` immediately after a 3-round cold streak (clearly observable, beats break-even `0.50`/`0.513` by `+10.7%–13.5%`); confirm the pipeline detects it AND passes the holdout break-even Pass Rule.
- **Multiple testing & MDE:**
  - Benjamini-Hochberg FDR (`q < 0.05`) across the full family of tested signals (`M_tests`).
  - Bonferroni-corrected two-sided Wilson CI using `alpha_corr = 0.05 / M_tests` (equivalently `z_corr = Phi^{-1}(1 - alpha_corr / 2)`).
  - Minimum detectable effect (MDE) above break-even at 80% power, two-sided `alpha = 0.05` (and corrected `alpha_corr`), tabulated for `n in {50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000, 60000}`.

### Section G — Turbo Mode Risk Grid
Parameters:
- `t in {1, 2, 3, 4, 5}` (entry trigger: consecutive `< T` rounds before entering)
- `m in {3, 4, 5, 6, 7, 8}` (max martingale depth)
- `r in {20, 50}` (max session rounds)
- `w = 5` (max winning sequences / cycle cap per session)
- `s = 100` (base stake unit, integer stakes)
- Targets: `T in {1.95, 2.00}`
- Sizing methods:
  1. `plain_doubling`: `stake_step = s * 2**step`
  2. `compute_loss_free_step_stake`: calling the real `cockpit_config.compute_loss_free_step_stake(cum_seq_spent, nominal_stake, target_mult=T, min_target_profit=s, min_stake=s, integer_stakes_only=True, require_net_positive=True)`
- Metrics per cell `(T, sizing, t, m, r, w)`:
  - Exact theoretical probability of hitting a depth-`m` loss in a single sequence (`q^m`, where `q = 1 - p`), theoretical expected value per sequence, exact theoretical probability of ≥1 depth-`m` loss across `w` sequences (`1 - (1 - q^m)^w`) and approximate per `r`-round non-overlapping window.
  - Empirical non-overlapping continuous-segment windows of length `r` (respecting `gap > 180s` breaks; stopping at `w` winning sequences, depth-`m` loss, or `r` rounds): `n_windows`, `depth_m_loss_rate`, net PnL distribution (`mean, median, p5, p25, p75, p95, min, max`), `worst_drawdown`, `capital_required_single_seq` (cumulative sum of stakes `step 0..m-1`), and `step_m_win_net` (explicitly flagging negative step-`m` recoveries such as plain doubling at `1.95x`, `m=6`, `s=100` → `-60`).

---

## 4. Pass Rule (Strict)

A signal **PASSES** if and only if, on the **30% held-out set** (evaluated once):
1. Its sample size is `n >= 30`, **AND**
2. Benjamini-Hochberg adjusted `q < 0.05` (vs baseline, in the positive direction), **AND**
3. The **lower bound of its Bonferroni-corrected Wilson confidence interval** (`z = Phi^{-1}(1 - 0.05 / (2 * M_tests))`) for hit rate `P(crash >= T)` is strictly **above break-even**:
   - `> 0.500000` at `T = 2.00`
   - `> 1 / 1.95 = 0.512821` at `T = 1.95`

Beating the baseline alone is **NOT** sufficient. Every signal that fails any condition above is labelled **`descriptive_only`**.

---

## 5. Verdict Taxonomy (REPORT.md)

Each question A–G receives exactly one verdict:
- **`confirmed`**: hypothesis supported with held-out statistical evidence meeting pre-registered criteria.
- **`rejected`**: hypothesis contradicted or fails to beat null / break-even with adequate power.
- **`inconclusive`**: insufficient data, missing input file, or underpowered sample preventing confirmation or rejection.

---

## 6. Deviation Log

All entries below were logged **strictly BEFORE any run on the production database** (holdout looks = `0`).

- **D-01 (2026-12-22 — Duplicate series fix):** `cumulative_flat_profit` is now constructed per cash-out target `T` (`+(T-1)` vs `-1`). At `T = 2.0`, where it is mathematically identical to `cumulative_winloss_walk`, `cumulative_flat_profit` is excluded from scanning so test counts are exact and zero duplicate hypotheses enter BH-FDR.
- **D-02 (2026-12-22 — Pattern breakouts & fire-once):** Patterns 7–18 (wedges, triangles, flags, pennants) now require (a) geometric convergence (`width_end < 0.92 * width_start`), divergence (`width_end > 1.08 * width_start`), or parallel channel consistency, (b) an actual trendline cross/breakout on bar `i` (`prev` inside line, `cur` outside line), and (c) fire-once-per-formation deduplication keyed by `(pattern_name, pivot_indices)`.
- **D-03 (2026-12-22 — Turbo open-sequence completion):** Both `_simulate_turbo_window` and `exact_window_depth_loss_prob` now finish any open martingale sequence after round `r` until it wins or hits depth-`m` loss (matching the brief's mid-sequence rule; at `p=0.485, t=1, m=6, r=20, w=5`, theoretical depth-loss probability is `~8.56%` rather than truncated `~6.90%`). Windows whose trailing open sequence hits a continuous-segment end are counted explicitly as `n_truncated_at_segment_end`.
- **D-04 (2026-12-22 — Unambiguous memoryless verdict labels):** `B_baseline_memoryless` renamed to `B_memoryless_null` with explicit verdicts `confirmed_memoryless` (null NOT rejected after BH-FDR across autocorr binary+log2, runs, Markov 1–5, cold AND hot streaks vs geometric, and hour/weekday/month drift), `departed_from_memoryless` (null rejected, listing offending sub-tests), or `inconclusive`.
- **D-05 (2026-12-22 — 3-way signal verdict & `--skip-patterns` honesty):** Section E signals now classify as `PASS` (passes strict break-even gate), `rejected` (fails to pass AND adequately powered: `mde_corr_80pct <= 0.05` OR `corr_wilson_hi <= 1/T`), or `inconclusive` (underpowered). When `--skip-patterns` is enabled, `REPORT.md` explicitly states patterns were NOT tested.
- **D-06 (2026-12-22 — Data audit completeness):** `data_loader.py` now groups and reports counts by `source` and `integrity_status`, flags non-`LIVE` rows, sorts chronologically by parsed timestamp (reporting `reordered_from_rowid_count`), counts timestamp rewinds separately from `gap > 180s`, compares row counts of both `aviator_data.db` and `round_data/all_rounds.jsonl` when present, and marks Section A `inconclusive` below `200,000` retained rounds unless explicitly explained.
- **D-07 (2026-12-22 — Expanded cash-out targets & swing-high take-profit):** Targets expanded from `(1.95, 2.0)` to **`(1.5, 1.95, 2.0, 3.0, 5.0, 10.0)`** (break-even `1/T`). Added previous-confirmed-swing-high take-profit test (next `H=20` continuous rounds: hit prior pivot high before prior pivot low).
- **D-08 (2026-12-22 — Combined method):** Added explicit `combined_env_discount_confirm` evaluation (`environment: ema_slope_prev > 0 AND hit_w24 >= 0.50 AND cur_cold < 6 AND not CG` + `discount: fib_705/788/886 zone` + `confirmation: ma20_sieve_active OR macd_hist_bull_cross OR bar_bounce_up`) alongside individual layers and pairwise combos.
- **D-09 (2026-12-22 — Premium / abstain testing):** All states/bands/patterns/indicators are also evaluated symmetrically for negative edge (`abstain_candidate`: `n >= 30`, BH `q < 0.05`, `diff_vs_baseline < 0`, Bonferroni-Wilson UCB `< baseline_p`).
- **D-10 (2026-12-22 — Explicit discovery→holdout shortlist protocol):** Discovery (70%) freezes a shortlist of candidates (`n >= 30`, raw `p < 0.05` vs baseline). Holdout (30%) reports both (a) shortlist-corrected results (`K_short`) and (b) full-family sensitivity results (`M_all`).
- **D-11 (2026-12-22 — Multi-seed controls & chart-pattern planted edge):** Shuffle negative control runs across 5 seeds. Positive controls test small (`+4 pp`), medium (`+7 pp`), and large (`+13.5 pp`) cold-depth planted edges across 5 seeds each, plus a planted `bullish_double_bottom` breakout signal detected by the real `patterns.py` scanner across 5 seeds.
- **D-12 (2026-12-22 — Production parity alignment & assertion):** `_make_acd_controller()` updated from `base_M=15, base_u=2.0` to live `LiveDynamicConfig` / `config_enhanced.yaml` defaults (`base_M=11, base_u=1.0`). Added runtime parity assertions verifying `_classify_with_slope_thr(-0.05)` matches `TriangleACDController._classify_with_square()` on 100% of replayed rounds, engine kwargs match `LiveDynamicConfig`, and `compute_loss_free_step_stake` kwargs match `chartpro995.py:3010–3018`.
- **D-13 (2026-12-22 — Non-vacuous causality tests):** Unit tests updated to feed genuinely divergent futures into full un-truncated scans (`patterns.py` and `TriangleACDController` / `TriangleShadowScorer`) and compare all past outputs `<= t`.

