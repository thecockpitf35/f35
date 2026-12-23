# Phase 1B Pre-Registration Specification

**Status:** LOCKED BEFORE EXECUTION (Reconciled to Deviation Log D-01 through D-25)  
**Created:** 2026-12-22  
**Revised (pre-run, holdout looks = 0):** 2026-12-22 (Round 2 review)  
**Random Seed (Default):** `20261222`  
**Scope:** Empirical evidence suite under `research/phase1b/` — zero edits to existing source, config, or database.

Do **not** modify any threshold, hypothesis, split rule, or pass rule below after seeing real-data results. Every revision below was made **strictly before any run on the production database** (**holdout looks = `0`**).

---

## 1. Data Access, Source Policy, Non-`LIVE` Policy & Exclusions

- **Sources & mismatch guard:**
  1. Explicit `--db <path>` or `--jsonl <path>` CLI argument opens that source strictly read-only (`file:<abs_path>?mode=ro` via `Path.as_uri()` for SQLite; `"r"`/`"rb"` for JSONL).
  2. When no explicit source flag is passed, `compare_available_sources(repo_root)` checks both `aviator_data.db` (or `F35_DB_PATH`) and `round_data/all_rounds.jsonl` (or `F35_ROUNDS_FILE` / `AVIATOR_JSONL_PATH`).
  3. **If both exist and their row counts differ**, the runner **stops with exit code `4`** and asks the user to pass `--db` or `--jsonl` explicitly (unless `--allow-source-mismatch` is passed to accept `recommended_primary`).
  4. When counts match (or only one source exists), the runner follows `recommended_primary`.
- **SQLite columns loaded (when present in `PRAGMA table_info(rounds)`):**
  `round_number`, `timestamp`, `crash_multiplier`, `round_end_time`, `total_bets_placed`, `player_count_final`, `player_count_peak`, `round_event_id`, `server_round_id`, `source`, `integrity_status`, **`crash_detected_source`**, **`reconciled_gap`**.
- **Untestable inputs explicitly excluded (no unlabelled proxies):**
  - `GEX` (options gamma exposure)
  - `order-book / traded delta`
  - `footprint absorption`
- **Ordering:** Sorted **chronologically by parsed UTC timestamp** with raw ingestion order as tie-breaker (`reordered_from_raw_order_count`, `raw_timestamp_rewinds_before_sort`, and `timestamp_rewinds_after_sort` all reported separately from `gap > 180s`).
- **Exclusion rules (recorded verbatim in `section_a_soundness.json`):**
  1. Decoding error (unparseable JSON line / non-dict record).
  2. Missing or non-numeric `crash_multiplier`, `NaN`, `Inf`, or `crash_multiplier < 1.0`.
  3. Exact duplicate identity: repeated non-empty `server_round_id`, repeated non-empty `round_event_id`, or duplicate `(round_number, timestamp, crash_multiplier)`.
- **Non-`LIVE` rows policy (explicit decision):**
  - **Primary dataset:** `LIVE`-only (+ `UNSPECIFIED` rows where the source omits `integrity_status`). Explicitly tagged non-`LIVE` rows (`RECONCILED`, `recovery_salvage`, `reconciled_interior`, `reconciled_tail`, etc.) are **excluded** from the primary run, and `gap_sec`, `is_gap_break`, `segment_id`, and `seq_idx` are recomputed so causal engines never bridge across removed rows.
  - **Sensitivity analysis:** Whenever `flagged_non_live_retained > 0`, an all-rows sensitivity pass (LIVE + non-`LIVE`) is executed and reported side-by-side (`p_ge_2`, memoryless null rejections, `M_global`, total PASS, total abstain). When `0` non-`LIVE` rows exist, `REPORT.md` states primary and sensitivity are identical.
- **Overlapping records:** Same-second `(timestamp, crash_multiplier)` pairs across distinct `round_number` or source are counted separately as `overlapping_same_second_ts_crash_count`.
- **Segment breaks (NOT excluded; used to reset causal state):**
  - `gap_sec > 180.0`, **or** timestamp rewind (`gap_sec < 0`), **or** `round_number` reset/stall (`r_i <= r_{i-1}`), **or** missing-round jump (`r_i - r_{i-1} > 1`).
- **Time-ordered train/test split:**
  - **Discovery split:** first **70%** of retained primary rounds (`0 .. floor(0.70 * N) - 1`).
  - **Held-out validation split:** last **30%** of retained primary rounds (`floor(0.70 * N) .. N - 1`), evaluated **once**.
- **Section A confirmation threshold:** `A_data_soundness` is marked `confirmed` only when `retained_rounds >= 200,000` and `decode_errors == 0`; otherwise `inconclusive`.

---

## 2. Canonical Definitions, Targets & Production Parity

- **Cash-out targets evaluated (all 6):** `T in {1.5, 1.95, 2.0, 3.0, 5.0, 10.0}`.
  - **Break-even hit rate per target:** `1 / T` (`0.666667`, `0.512821`, `0.500000`, `0.333333`, `0.200000`, `0.100000`).
- **Hit indicator:** `hit_T[t] = 1` if `crash[t] >= T` else `0`.
- **Production parity (enforced; run ABORTS with exit code `3` on failure):**
  - Config loaded via `cockpit_config.get_config_manager()` (`config_enhanced.yaml` when present), matching `chartpro995.py:57`.
  - `base_u`: `config_enhanced.yaml:46` sets `bot.start_bet_amount: 11.0` (`strategy.base_unit: 1.0` on line 84 is NOT what production passes to `AGMEngine`); `chartpro995.py:4626,4632` passes `_base = float(_CONFIG_MGR.live.start_bet_amount)` as `base_unit`; `chartpro995.py:1206` computes `_acd_u = float(kwargs["acd_base_u"]) if ... else max(1.0, float(base_unit))`; `chartpro995.py:1264-1267` passes `base_u=_acd_u` into `TriangleACDController`; `triangle_acd.py:262,290` stores `self.base_u = max(1.0, float(base_u))` as the KES unit stake scaling ladder caps and recommended target stakes (`triangle_acd.py:666-776`).
  - `run_parity_checks` explicitly asserts `abs(acd.base_u - max(1.0, float(cfg.start_bet_amount))) < 1e-12`, all other live kwargs, required `TriangleACDController.get_state()` keys (`continuity_guard_active`, `ema_slope_prev`, `hit_w24`, `ma20_sieve_active`, `cur_cold_prev`, `square_state`, `regime_state`), **100% of replayed rounds** matching `TriangleACDController._classify_with_square()`, and a full `step=0..5` ladder + `require_net_positive=False` bypass check mirroring `chartpro995.py:3000-3018` for both `T=1.95` and `T=2.0`.
- **Canonical 18 chart patterns (deduplicated from Attachment 1):**
  1. `bearish_double_top`, 2. `bearish_head_and_shoulders`, 3. `bearish_rising_wedge`, 4. `bearish_expanding_triangle`, 5. `bearish_triple_top`, 6. `bullish_double_bottom`, 7. `bullish_inverted_head_and_shoulders`, 8. `bullish_falling_wedge`, 9. `bullish_expanding_triangle`, 10. `bullish_triple_bottom`, 11. `bullish_flag`, 12. `bullish_pennant`, 13. `ascending_triangle`, 14. `symmetrical_triangle`, 15. `bearish_flag`, 16. `bearish_pennant`, 17. `descending_triangle`, 18. `symmetrical_expanding_triangle`.
  - Excluded duplicates: second occurrences of *Bearish Rising Wedge* and *Bullish Falling Wedge*.
- **Pattern geometry & breakout rules:**
  - Patterns 1–6 (double/triple tops & bottoms, H&S & inverted H&S) require neckline cross and fire **once** per pivot tuple.
  - Patterns 7–18 (wedges, triangles, flags, pennants) require geometric convergence (`w_end < 0.92 * w_start`), divergence (`w_end > 1.08 * w_start`), or parallel channel consistency (`0.75 * w_start <= w_end <= 1.25 * w_start`), prior impulse pole check for flags/pennants, an actual trendline cross/breakout on bar `i`, and fire **once** per `(pattern_name, pivot_indices)` tuple.
- **Series tested (deduplicated per target):**
  1. `cumulative_winloss_walk`: `+1` / `-1` per round vs `T=2.0`, reset at segment breaks.
  2. `log2_multiplier`: `log2(max(1.0, crash[t]))`.
  3. `cumulative_flat_profit_T{T}`: `+(T - 1)` / `-1` per round for each **`T != 2.0`** (excluded at `T = 2.0`, where it is mathematically identical to `cumulative_winloss_walk`).
- **Causal swing pivot definition (`k in {2, 3, 5}`):** strict left extremum, weak right extremum inside each continuous segment; pivot `p` is observable only at decision round `i >= p + k` (forecasting `i + 1`).
- **Fib retracement levels (second-hand summary):** `fib_705_zone` (`0.665 <= d < 0.746`), `fib_788_zone` (`0.746 <= d < 0.837`), `fib_886_zone` (`0.837 <= d <= 0.886`), `fib_invalidated` (`d > 0.886`).
- **Swing-high take-profit (money terms, `unit_stake = 100.0`, `horizon = 20`):**
  - On `cumulative_winloss_walk` (`k in {2, 3, 5}`), enter once per confirmed `(last_low, last_high)` up-structure pullback (`last_low < values[i] < last_high`).
  - Exit at `last_high` (TP: `+(last_high - entry) * 100`), `last_low` (SL: `-(entry - last_low) * 100`), or mark-to-market at `min(seg_end, i + 20)`.
  - Compare against **matched random entries** with identical `(tp_dist, sl_dist, horizon=20)` inside continuous segments (seed `20261222 + k`).
  - **Pass rule (separate family of 3 tests, `alpha_corr = 0.05 / 3`):** `n_trades >= 30`, `mean_money_pnl > 0`, lower bound of corrected CI `mean - z_corr * se > 0`, AND beats matched random-entry mean PnL (`mean_money_pnl > random_mean` and two-sided `p_vs_random < 0.05 / 3`). `rejected` only when `n_trades >= 30` and `ci_hi <= 0`; else `inconclusive`.

---

## 3. Section-by-Section Specifications

- **Section A — Data Soundness:** raw/retained/excluded counts, source & integrity counts, non-`LIVE` policy & sensitivity comparison, chronological reorder & rewind counts, overlapping same-second tuples, DB-vs-JSONL comparison, date range, gaps `> 180s`, missing-round jumps, resets/stalls, telemetry coverage.
- **Section B — Memoryless Null Checks (`B_memoryless_null`):** across ALL 6 targets, BH-FDR over binary autocorrelation `Q(20)`, `log2(crash)` `Q(20)` (at `T=2.0`), Wald-Wolfowitz runs, Markov orders 1–5, **cold AND hot streak lengths vs geometric**, and hour/weekday/month chi-square homogeneity drift. Verdict labels: **`confirmed_memoryless`** (null NOT rejected after BH-FDR), **`departed_from_memoryless`** (null rejected), or **`inconclusive`** (`n < 1000`).
- **Section C — Production Engines Replay (Separately, `shadow_mode=True`):** `TriangleACDController` (`x0, x1, x2, x3, xp` with `x3` separate + `x3 vs x2` test), `DeepColdRadar`, `TriangleShadowScorer` confidence & target-2 bands. Strictly causal (read state before `observe()`).
- **Section D — Cost of Phase 1 Audit Findings:** (D1) missing `ts_epoch`/`gap_sec`, (D2) `round_idx` stall skips, (D3) `ema_slope_prev > 0.0` vs `> -0.05`, (D4) walk-forward train vs OOS climatology p-values, (D5) rolling-window base-vertex eviction jumps.
- **Section E — Patterns, Combined Method, Indicators & Abstain Candidates:**
  - 18 canonical patterns × distinct series × `k in {2, 3, 5}` (if `--skip-patterns`, `REPORT.md` explicitly states **patterns NOT tested**).
  - Combined method (`env_bull + fib discount zone + confirm_ok`) plus individual layers and pairwise combos. `TriangleACDController.get_state()` required keys asserted explicitly (no silent defaults).
  - Causal indicators (`MACD(12,26,9)`, `Wilder RSI(14)`, `BB(20,2.0)`, volume & player MA(20) ratios), `ma20_sieve_active`, `cur_cold_prev` buckets, `DeepColdRadar` warning levels.
  - Symmetric `abstain_candidate` detection for states reliably worse than baseline.
- **Section F — Calibration & Controls (5 seeds each, full Section E path + 70/30 holdout):**
  - Shuffled negative control (5 seeds, full Section E path).
  - Simulated i.i.d. memoryless negative control (full Section E path).
  - Cold-depth positive controls (`small_0.525`, `medium_0.555`, `large_0.620`) run through **full Section E** (including patterns when enabled) with 70/30 holdout split & full signal family.
  - Planted `bullish_double_bottom` breakout positive controls (`medium_0.560`, `large_0.650`, stochastic post-breakout draw — no extra hardcoded trailing win) run through **full Section E** with 70/30 holdout split & full signal family (NO family-of-1 shortcut).
  - MDE table at 80% power across sample sizes `50..60,000`.
- **Section G — Turbo Mode Risk Grid (`T in {1.95, 2.0}`, `t in 1..5`, `m in 3..8`, `r in {20, 50}`, `w = 5`, `s = 100`):**
  - Plain doubling vs real `compute_loss_free_step_stake`.
  - **End-of-session rule:** a trigger firing on the final round `r` with **no bet yet placed** does **NOT** open a sequence. Any sequence that already entered before round `r` (at least one bet placed on round `<= r`) **must finish** (win or bust). At `p=0.485, t=1, m=6, r=20, w=5`, exact DP depth-loss probability is **`0.083956` (`8.40%`)**.
  - `REPORT.md` table includes `Capital Req`, `Step-6 Win Net`, `Theo Bust %`, `Emp Bust %`, **`Mean Net`**, `Truncated`, and `Worst DD`.

---

## 4. ONE Primary Pass Rule & Global Multiple-Testing Correction

- **ONE primary pass rule (Full-Family Global Holdout):**
  Pool **all** holdout signal hypotheses across **all 6 targets** and **all signal-testing sections (`C:acd_square`, `C:acd_regime`, `C:scorer_conf`, `C:scorer_t2`, and `E:signals`)** into ONE global family of size **`M_global`**.
  Apply Benjamini-Hochberg FDR (`q < 0.05`) and Bonferroni-corrected two-sided Wilson CI (`z = Phi^{-1}(1 - 0.05 / (2 * M_global))`) globally across all `M_global` records.
- **3-way signal status (NO MDE rejection shortcut!):**
  - **`PASS`:** `n >= 30` AND global BH `q < 0.05` AND `diff_vs_baseline > 0` AND `corr_wilson_lo > 1/T`.
  - **`rejected`:** NOT `PASS` AND `n >= 30` AND **`corr_wilson_hi <= 1/T`** (never reject a profitable-looking signal whose CI still straddles `1/T`, e.g., 52% at `n=2,500` or 53% at `n=3,000` in a 300-test family).
  - **`inconclusive`:** otherwise.
- **Symmetric `abstain_candidate`:** `n >= 30` AND global BH `q < 0.05` AND `diff_vs_baseline < 0` AND `corr_wilson_hi < baseline_p`.
- **Sensitivity analysis only:** Discovery shortlist (`n >= 30` and raw `p < 0.05` on discovery 70%, re-evaluated on holdout 30%) is reported strictly as **`sensitivity_only`** and never overrides the primary pass rule.
- **`REPORT.md` mandatory tables:** every `PASS` signal, every `abstain_candidate` signal, discovery shortlist (`sensitivity_only`) results, swing-high TP money-terms table vs random, and Turbo table with `Mean Net`.

---

## 5. Deviation Log (ALL Logged Pre-Run — Holdout Looks = `0`)

- **D-01 (2026-12-22):** Exclude mathematically duplicate `cumulative_flat_profit` at `T=2.0`; compute distinct per-target series for `T != 2.0`.
- **D-02 (2026-12-22):** Patterns 7–18 require convergence/divergence/parallel geometry, prior impulse pole for flags/pennants, actual trendline breakout cross, and fire-once deduplication.
- **D-03 (2026-12-22):** Initial Turbo open-sequence completion fix (later refined in **D-18** for final-round trigger with no bet yet placed).
- **D-04 (2026-12-22):** Rename `B_baseline_memoryless` → `B_memoryless_null` with unambiguous labels (`confirmed_memoryless` / `departed_from_memoryless` / `inconclusive`), adding hot streaks, `log2` autocorr, drift, and BH-FDR.
- **D-05 (2026-12-22):** Initial 3-way status + `--skip-patterns` honesty (MDE rejection branch removed in **D-14**).
- **D-06 (2026-12-22):** Data audit completeness (source/integrity counts, chronological sort, separate rewinds, DB vs JSONL count comparison, `>= 200,000` gate for Section A).
- **D-07 (2026-12-22):** Expand cash-out targets to `(1.5, 1.95, 2.0, 3.0, 5.0, 10.0)` and add swing-high take-profit (upgraded to money terms + random baseline + pass rule in **D-22**).
- **D-08 (2026-12-22):** Add combined method (`env + discount + confirm`) plus individual layers and pairwise combos.
- **D-09 (2026-12-22):** Add symmetric negative-edge `abstain_candidate` test.
- **D-10 (2026-12-22):** Add discovery shortlist (demoted to `sensitivity_only` in **D-19**).
- **D-11 (2026-12-22):** Multi-seed controls + planted double-bottom control (upgraded to full Section E path + holdout split in **D-17**).
- **D-12 (2026-12-22):** Initial parity check helper (upgraded in **D-15**).
- **D-13 (2026-12-22):** Non-vacuous divergent-future causality tests on patterns and production engines.
- **D-14 (2026-12-22 — Round 2 #1):** Remove `mde_corr <= 0.05` rejection branch from `apply_pass_rule`; mark `rejected` **only** when `corr_wilson_hi <= 1/T`, else `inconclusive`.
- **D-15 (2026-12-22 — Round 2 #2):** Load live config via `get_config_manager()` (`config_enhanced.yaml`), derive `base_u = max(1.0, float(cfg.start_bet_amount))` (`11.0`, citing `chartpro995.py:4626,1206,1264-1267 -> triangle_acd.py:262,290`), assert `base_u` in `kw_matches`, check mirror classifier on **100% of rounds**, check full `step=0..5` ladder + bypass for `compute_loss_free_step_stake` (`chartpro995.py:3000-3018`), and **abort run (exit code `3`) if parity fails**.
- **D-16 (2026-12-22 — Round 2 #3):** Assert required keys (`continuity_guard_active`, `ema_slope_prev`, `hit_w24`, `ma20_sieve_active`, `cur_cold_prev`, `square_state`, `regime_state`) exist on real `TriangleACDController.get_state()` with zero silent defaults.
- **D-17 (2026-12-22 — Round 2 #4):** Run both cold-depth (`0.525, 0.555, 0.620`) and planted `bullish_double_bottom` (`0.560, 0.650`, removing extra trailing hardcoded win) positive controls through the **full Section E path** with 70/30 holdout split and full signal family (no family-of-1 shortcut, no skipping patterns when enabled).
- **D-18 (2026-12-22 — Round 2 #5):** Fix Turbo DP & simulator so a trigger on the final round `r` with no bet yet placed does NOT open a sequence (`p=0.485, t=1, m=6, r=20, w=5` → **`0.083956` = `8.40%`**, not `8.56%`).
- **D-19 (2026-12-22 — Round 2 #6):** Designate full-family global holdout as the **ONE primary pass rule**; mark discovery shortlist strictly **`sensitivity_only`**.
- **D-20 (2026-12-22 — Round 2 #7):** Implement `apply_global_multiplicity(sec_c, sec_e)` pooling all holdout tests across **all 6 targets** and **Sections C + E** into one `M_global` BH-FDR + Bonferroni-Wilson family.
- **D-21 (2026-12-22 — Round 2 #8):** `REPORT.md` now lists every `PASS` signal, every `abstain_candidate`, discovery shortlist (`sensitivity_only`) results, and restores **`Mean Net`** in the Turbo table.
- **D-22 (2026-12-22 — Round 2 #9):** Upgrade `evaluate_swing_high_take_profit` to money terms (`unit_stake=100`, TP/SL/mark-to-market), matched random-entry comparison over the same `(tp_dist, sl_dist, horizon=20)`, and explicit pass rule (`alpha_corr = 0.05/3`).
- **D-23 (2026-12-22 — Round 2 #10):** Runner honors `recommended_primary` and **stops with exit code `4`** if both DB and JSONL exist with differing row counts (unless explicitly overridden). SQLite loader now also selects `crash_detected_source` and `reconciled_gap`.
- **D-24 (2026-12-22 — Round 2 #11):** Explicit non-`LIVE` policy: **primary = LIVE-only (+ UNSPECIFIED)** with clean re-segmentation via `filter_rounds_live_only`; when non-`LIVE` rows exist, run and report all-rows sensitivity alongside primary.
- **D-25 (2026-12-22 — Round 2 #12):** Restore & add unit tests covering indicator look-ahead, impossible/duplicate row exclusions, beats-baseline-but-not-break-even non-pass, `apply_pass_rule` MDE regression (`52%@2500`, `53%@3000` in 300-test family), full parity/abort, combined-method keys, Turbo `8.40%`, positive/negative control assertions, swing-high money TP + random baseline, source mismatch stop + SQLite extra columns, non-`LIVE` primary vs sensitivity, global multiplicity, and `REPORT.md` sections.
