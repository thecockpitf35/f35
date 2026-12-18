# Phase-1 Panel 1 Sweetspot Quantitative Audit
- **Total Rounds:** 113,288
- **Initial P1 Bankroll:** 20000.00
- **Phase-2 Decision:** `NO_GO_KEEP_BASELINE`

## Pillar A: Causal Signal Physics (`<= t-1`, Gap-Censored)
- **Unconditional `>=2.0x` rate:** 0.48904

| Signal | Triggers | % Ready | Next >=2x | Lift | BH-FDR q | W20 >=2x | W20 P(cold>=10) | W40 P(cold>=10) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `S1_RAW_EMA20_X2_RSI_VOL` | 399 | 0.37% | 0.46366 | -0.02539 | 0.6208 | 0.48221 | 0.01527 | 0.02577 |
| `S2_LOG2_EMA20_X2_RSI_VOL` | 2635 | 2.44% | 0.49070 | +0.00166 | 0.8648 | 0.48283 | 0.00955 | 0.02048 |
| `S3_TROUGH_HOOK_MACD_FLAT_VOL` | 1255 | 1.16% | 0.48446 | -0.00458 | 0.8648 | 0.48048 | 0.01935 | 0.02794 |
| `S4_VOL_CONTRACT_ONLY` | 51559 | 47.79% | 0.48558 | -0.00346 | 0.4378 | 0.48693 | 0.00790 | 0.01846 |
| `S5_RAW_MA20_X2_ONLY` | 434 | 0.40% | 0.47235 | -0.01669 | 0.7299 | 0.48220 | 0.01415 | 0.02392 |
| `S6_RSI_UP_CROSS_ONLY` | 28554 | 26.46% | 0.49335 | +0.00430 | 0.4378 | 0.48921 | 0.00689 | 0.01886 |

## Pillar B & C: Baseline vs Top Sweetspot Candidates
| Variant | Mode | Net PnL | Delta | Med24h | MaxDD% | Calmar | ScaleX | Turbo W/S | WF Folds | MC P(Prof) | Gate |
|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---|
| `P1_BASELINE_T5_M10` | `BASELINE` | 576.00 | 0.00 | 1039.00 | 22.97% | 0.124 | 1.00x | 0/0 | 3/5 | 0.558 | BASELINE |
| `S3_MODB_T1_M5_W25` | `MODE_B_CUSHION_CARTRIDGE` | -2771.00 | -3347.00 | 9.50 | 45.91% | -0.229 | 5.88x | 663/23 | 1/5 | 0.388 | FAIL |
| `S2_MODB_T1_M5_W25` | `MODE_B_CUSHION_CARTRIDGE` | -3454.00 | -4030.00 | 9.50 | 47.92% | -0.296 | 4.30x | 884/26 | 3/5 | 0.347 | FAIL |
| `S2_MODC_HM_T3_M8_W40` | `MODE_C_HOUSE_MONEY` | -2741.00 | -3317.00 | 689.50 | 35.61% | -0.380 | 1.78x | 1879/33 | 1/5 | 0.327 | FAIL |
| `S2_MODC_HM_T2_M9_W45` | `MODE_C_HOUSE_MONEY` | -2906.00 | -3482.00 | 977.00 | 37.45% | -0.383 | 0.92x | 3352/34 | 0/5 | 0.294 | FAIL |
| `S3_MODC_HM_T2_M7_W35` | `MODE_C_HOUSE_MONEY` | -3696.00 | -4272.00 | -97.50 | 38.06% | -0.480 | 4.68x | 813/18 | 1/5 | 0.315 | FAIL |
| `S2_MODB_T2_M6_W35` | `MODE_B_CUSHION_CARTRIDGE` | -6064.00 | -6640.00 | 65.50 | 53.80% | -0.488 | 3.34x | 1365/21 | 1/5 | 0.275 | FAIL |
| `S3_MODC_HM_T2_M6_W35` | `MODE_C_HOUSE_MONEY` | -4882.00 | -5458.00 | 240.00 | 49.20% | -0.490 | 9.91x | 277/7 | 1/5 | 0.338 | FAIL |
| `S1_MODB_T1_M5_W25` | `MODE_B_CUSHION_CARTRIDGE` | -6381.00 | -6957.00 | 8.00 | 51.80% | -0.511 | 6.00x | 651/23 | 2/5 | 0.231 | FAIL |
| `S1_MODC_HM_T3_M8_W40` | `MODE_C_HOUSE_MONEY` | -3253.00 | -3829.00 | 42.00 | 28.79% | -0.558 | 1.89x | 677/12 | 3/5 | 0.289 | FAIL |
| `S1_MODB_T3_M8_W40` | `MODE_B_CUSHION_CARTRIDGE` | -4273.00 | -4849.00 | 415.00 | 36.26% | -0.578 | 1.18x | 627/12 | 2/5 | 0.176 | FAIL |
