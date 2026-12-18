# Deep Cold Ceiling Break & Loss-Free Recovery Forensics

- **Source Mode (Historical Archive)**: `REAL_ARCHIVE` (108,367 rounds)
- **Terminal Log Attached**: `True` (`2129674` lines parsed; paths=`['C:\\Users\\HP\\Desktop\\f-16\\scraper.log']`)
- **Empirical `>= 2.0x` Hit Rate**: `0.48870` (`q = 0.51130`)
- **Max Consecutive `< 2.0x` Observed**: `17` (Geometric IID E[max] = `16.22`)
- **12+ Cold Events**: `16` observed vs `16.91` IID expected (`z=-0.22`); histogram = `{'12': 3, '13': 9, '14': 1, '15': 2, '17': 1}`
- **Radar Continuity Audit**: `last_12plus_round_idx=103794`, `rounds_since_12plus=4573`, active gaps `n=15` (within-segment `n=3`)

## 13-Spike & Continuity Research Protocol (Checks A / B / C)

- **Check A (Gap & Desync)**: archive=`108367`, log_crashes=`110720`, diff=`2353`, discontinuities=`52020`, 12+ bordering discont=`9`
- **Check B (Contract & Boundary)**: `count(12)=3`, `count(13)=9`, `count(14)=1`, conditional z=`+3.01`
- **Check C (Split-Sample 50/50)**: Half 1=`{'count_12': 3, 'count_13': 7, '13_gt_12': True}`, Half 2=`{'count_12': 0, 'count_13': 2, '13_gt_12': True}`, stable_in_both=`True`

## Verified Scraper Terminal Log Forensics

- **Timestamps**: `2026-10-24 23:37:08` .. `2026-12-16 03:16:07` | **Rounds**: `[27, 110678]` (`110,720` crashes logged, max cold `17`)
- **Sequence Contracts Locked**: `3407` contracts
- **Net-Loss Win Cycles**: `15`
- **Ceiling Break Cycles**: `1`
- **ChaosStepAdv Dampens**: `2929` | **Injector Max-Bet Blocks**: `35`
- **Phantom Vault/P2/ProfitCushion Skims While in Deficit**: `143` events (`15,366.00 KES`)
- **Overload Gate Active Mentions**: `67300` (`class 8 ratio = [5.0, 124.12]`)

  - Cycle #1 (`WON_NET_POS`, T=4, M=11, N=13): 5 steps (`#65738..#65742`), Lost Prior=213.00 KES, Win Payout=252.00 KES, Net Cycle PnL=+39.00 KES, Skims={'vault': 126.0, 'p2_gen': 63.0, 'profit_cushion': 1925.65}
  - Cycle #2 (`WON_NET_POS`, T=4, M=11, N=3): 2 steps (`#69877..#69878`), Lost Prior=13.00 KES, Win Payout=28.00 KES, Net Cycle PnL=+15.00 KES, Skims={'vault': 14.0, 'p2_gen': 7.0, 'profit_cushion': 9.8}
  - Cycle #3 (`WON_NET_POS`, T=4, M=11, N=13): 2 steps (`#69937..#69938`), Lost Prior=13.00 KES, Win Payout=28.00 KES, Net Cycle PnL=+15.00 KES, Skims={'vault': 14.0, 'p2_gen': 7.0, 'profit_cushion': 9.8}
  - Cycle #4 (`WON_NET_POS`, T=4, M=11, N=13): 1 steps (`#69944..#69944`), Lost Prior=0.00 KES, Win Payout=13.00 KES, Net Cycle PnL=+13.00 KES, Skims={'vault': 6.5, 'p2_gen': 3.25, 'profit_cushion': 4.55}
  - Cycle #5 (`WON_NET_POS`, T=4, M=11, N=13): 2 steps (`#69993..#69994`), Lost Prior=13.00 KES, Win Payout=28.00 KES, Net Cycle PnL=+15.00 KES, Skims={'vault': 14.0, 'p2_gen': 7.0, 'profit_cushion': 9.8}
  - Cycle #6 (`WON_NET_POS`, T=4, M=11, N=13): 6 steps (`#70007..#70012`), Lost Prior=465.00 KES, Win Payout=554.00 KES, Net Cycle PnL=+89.00 KES, Skims={'vault': 277.0, 'p2_gen': 138.5, 'profit_cushion': 193.9}
  - Cycle #7 (`WON_NET_POS`, T=2, M=13, N=13): 2 steps (`#70061..#70062`), Lost Prior=3.00 KES, Win Payout=7.00 KES, Net Cycle PnL=+4.00 KES, Skims={'vault': 3.5, 'p2_gen': 1.75, 'profit_cushion': 2.45}
  - Cycle #8 (`WON_NET_POS`, T=2, M=13, N=3): 1 steps (`#70078..#70078`), Lost Prior=0.00 KES, Win Payout=3.00 KES, Net Cycle PnL=+3.00 KES, Skims={'vault': 1.5, 'p2_gen': 0.75, 'profit_cushion': 1.05}
  - Cycle #9 (`WON_NET_POS`, T=2, M=13, N=3): 1 steps (`#70109..#70109`), Lost Prior=0.00 KES, Win Payout=3.00 KES, Net Cycle PnL=+3.00 KES, Skims={'vault': 1.5, 'p2_gen': 0.75, 'profit_cushion': 1.05}
  - Cycle #10 (`WON_NET_POS`, T=2, M=13, N=3): 2 steps (`#70112..#70113`), Lost Prior=3.00 KES, Win Payout=7.00 KES, Net Cycle PnL=+4.00 KES, Skims={'vault': 3.5, 'p2_gen': 1.75, 'profit_cushion': 2.45}
  - Cycle #11 (`WON_NET_POS`, T=4, M=11, N=3): 1 steps (`#70134..#70134`), Lost Prior=0.00 KES, Win Payout=12.00 KES, Net Cycle PnL=+12.00 KES, Skims={'vault': 6.0, 'p2_gen': 3.0, 'profit_cushion': 4.2}
  - Cycle #12 (`WON_NET_POS`, T=4, M=11, N=14): 3 steps (`#70139..#70141`), Lost Prior=40.00 KES, Win Payout=59.00 KES, Net Cycle PnL=+19.00 KES, Skims={'vault': 29.5, 'p2_gen': 14.75, 'profit_cushion': 20.65}
  - Cycle #13 (`WON_NET_POS`, T=4, M=12, N=14): 2 steps (`#70181..#70182`), Lost Prior=7.00 KES, Win Payout=16.00 KES, Net Cycle PnL=+9.00 KES, Skims={'vault': 8.0, 'p2_gen': 4.0, 'profit_cushion': 5.6}
  - Cycle #14 (`WON_NET_POS`, T=4, M=12, N=7): 1 steps (`#70194..#70194`), Lost Prior=0.00 KES, Win Payout=7.00 KES, Net Cycle PnL=+7.00 KES, Skims={'vault': 3.5, 'p2_gen': 1.75, 'profit_cushion': 2.45}
  - Cycle #15 (`WON_NET_POS`, T=4, M=12, N=7): 1 steps (`#70221..#70221`), Lost Prior=0.00 KES, Win Payout=7.00 KES, Net Cycle PnL=+7.00 KES, Skims={'vault': 3.5, 'p2_gen': 1.75, 'profit_cushion': 2.45}
  - Cycle #16 (`WON_NET_POS`, T=2, M=14, N=7): 1 steps (`#70232..#70232`), Lost Prior=0.00 KES, Win Payout=1.00 KES, Net Cycle PnL=+1.00 KES, Skims={'vault': 0.5, 'p2_gen': 0.25, 'profit_cushion': 0.0}
  - Cycle #17 (`WON_NET_POS`, T=2, M=14, N=1): 1 steps (`#70238..#70238`), Lost Prior=0.00 KES, Win Payout=1.00 KES, Net Cycle PnL=+1.00 KES, Skims={'vault': 0.5, 'p2_gen': 0.25, 'profit_cushion': 0.0}
  - Cycle #18 (`WON_NET_POS`, T=4, M=12, N=1): 2 steps (`#70260..#70261`), Lost Prior=6.00 KES, Win Payout=14.00 KES, Net Cycle PnL=+8.00 KES, Skims={'vault': 7.0, 'p2_gen': 3.5, 'profit_cushion': 4.9}
  - Cycle #19 (`WON_NET_POS`, T=4, M=12, N=7): 1 steps (`#70287..#70287`), Lost Prior=0.00 KES, Win Payout=6.00 KES, Net Cycle PnL=+6.00 KES, Skims={'vault': 3.0, 'p2_gen': 1.5, 'profit_cushion': 2.1}
  - Cycle #20 (`WON_NET_POS`, T=2, M=14, N=7): 2 steps (`#70330..#70331`), Lost Prior=1.00 KES, Win Payout=3.00 KES, Net Cycle PnL=+2.00 KES, Skims={'vault': 1.5, 'p2_gen': 0.75, 'profit_cushion': 1.05}
  - Cycle #21 (`WON_NET_POS`, T=2, M=14, N=1): 1 steps (`#70337..#70337`), Lost Prior=0.00 KES, Win Payout=1.00 KES, Net Cycle PnL=+1.00 KES, Skims={'vault': 0.5, 'p2_gen': 0.25, 'profit_cushion': 0.0}
  - Cycle #22 (`WON_NET_POS`, T=2, M=14, N=1): 1 steps (`#70340..#70340`), Lost Prior=0.00 KES, Win Payout=1.00 KES, Net Cycle PnL=+1.00 KES, Skims={'vault': 0.5, 'p2_gen': 0.25, 'profit_cushion': 0.0}
  - Cycle #23 (`WON_NET_POS`, T=2, M=14, N=1): 2 steps (`#70344..#70345`), Lost Prior=1.00 KES, Win Payout=3.00 KES, Net Cycle PnL=+2.00 KES, Skims={'vault': 1.5, 'p2_gen': 0.75, 'profit_cushion': 1.05}
  - Cycle #24 (`WON_NET_POS`, T=4, M=12, N=1): 3 steps (`#70362..#70364`), Lost Prior=20.00 KES, Win Payout=29.00 KES, Net Cycle PnL=+9.00 KES, Skims={'vault': 14.5, 'p2_gen': 7.25, 'profit_cushion': 10.15}
  - Cycle #25 (`WON_NET_POS`, T=4, M=12, N=7): 1 steps (`#70410..#70410`), Lost Prior=0.00 KES, Win Payout=7.00 KES, Net Cycle PnL=+7.00 KES, Skims={'vault': 3.5, 'p2_gen': 1.75, 'profit_cushion': 2.45}

## Before vs. After Architecture Walk-Forward Stress Comparison

| Metric | Arm A (Legacy T=4/M=12 + Dampen + Gross Skim) | Arm B (Hardened T=4/M=16) | Arm B+ (Hardened T=5 + 24h Brake + Tiered Shield) |
| --- | ---: | ---: | ---: |
| Initial Principal (KES) | 80,000.00 | 80,000.00 | 80,000.00 |
| Ending Equity (KES) | 79,495.00 | 83,481.00 | 81,808.00 |
| Ceiling Breaks | 1 | 0 | 0 |
| Winning Steps Settling at Net Loss | 257 (-869.00 KES) | 0 | 0 |
| Profit-Driven Stake Upsizes | 0 | 0 | 0 |
| Deficit Skims / Stop-Loss Overshoot | N/A | 0 / 0.00 | 0 / 0.00 |
| False 24h Brake % / `[SHIELD_LEDGER]` % | N/A | 0.00% / 100.0% | 0.00% / 100.0% |
| Max Equity Drawdown (KES) | 3,493.00 | 8,191.00 | 4,095.00 |
| Principal Shield Locked | N/A | active=False (0.00 KES) | active=False [NONE] (0.00 KES) |
| Retained Profit Floor (24h / Perm) | 0.00 | 91.50 KES | 1,356.00 KES (24h=48.00) |
| Total Protected Floor | 0.00 | 91.50 KES | 1,356.00 KES |

## Capital-Gated M=16 / 17 / 18 Solvency Matrix (1u = 1.0 KES)

- **M=16 Required (`2^16 - 1`)**: `65,535.00 KES` -> 80k Arm B+ M=16 uses=`1808`, M=17+=`0`
- **M=17 Required (`2^17 - 1`)**: `131,071.00 KES` -> 150k tier M=17 uses=`1784`, ending=`151,784.00 KES`
- **M=18 Required (`2^18 - 1`)**: `262,143.00 KES` -> 285k tier M=18 uses=`1784`, ending=`286,784.00 KES`
- **Promotion Gates (Arm B+)**: `accounting=True`, `brake_and_gate=True`

## Cartridge Partitioning Matrix

- **micro_13k_survival**: budget=`13,000`, u=`1.0`, M=`13`, runway=`8,191`, ending=`14,808.00`, DD=`4,095.00`, brake%=`0.00%`
- **micro_13k_high_yield**: budget=`13,000`, u=`4.0`, M=`11`, runway=`8,188`, ending=`11,911.00`, DD=`4,650.00`, brake%=`4.73%`
- **ring_fenced_25k**: budget=`25,000`, u=`2.0`, M=`13`, runway=`16,382`, ending=`28,615.00`, DD=`8,190.00`, brake%=`0.00%`
- **full_80k_baseline**: budget=`80,000`, u=`2.0`, M=`15`, runway=`65,534`, ending=`83,615.00`, DD=`8,190.00`, brake%=`0.00%`
- **Invalid Contract Check (`u=8, M=11` on `13k`)**: accepted=`False` (`REJECTED_RUNWAY_OVERFLOW(16376.00 > 13000.00)`)

## Dyadic ACD (`2..1024`), MA(20) Dip Sieve & Square Progression Mining (`n_causal = 106,301`, baseline `P(>=2x) = 0.4882`, 95% Wilson CI `[0.4852, 0.4912]`)

| Pattern / Level | Tier / Shoulder | n | P(>= 2.0x) | Wilson 95% CI | z-stat | BH-FDR q | q < 0.05 |
| --- | --- | ---: | ---: | --- | ---: | ---: | --- |
| Dyadic `ACD 2` | `LOW_2_16` (`S=1`) | 78,282 | 0.4870 | [0.4835, 0.4905] | -0.498 | 0.87376 | `False` |
| Dyadic `ACD 4` | `LOW_2_16` (`S=2`) | 17,423 | 0.4867 | [0.4793, 0.4941] | -0.359 | 0.87376 | `False` |
| Dyadic `ACD 8` | `LOW_2_16` (`S=4`) | 2,751 | 0.4973 | [0.4786, 0.5160] | +0.942 | 0.87158 | `False` |
| Dyadic `ACD 16` | `LOW_2_16` (`S=8`) | 387 | 0.4987 | [0.4491, 0.5483] | +0.414 | 0.87376 | `False` |
| Dyadic `ACD 32` | `MID_32_128` (`S=16`) | 44 | 0.5682 | [0.4222, 0.7032] | +1.061 | 0.87158 | `False` |
| Dyadic `ACD 64` | `MID_32_128` (`S=32`) | 13 | 0.6154 | [0.3552, 0.8229] | +0.917 | 0.87158 | `False` |
| Dyadic `ACD 128` | `MID_32_128` (`S=64`) | 3 | 0.3333 | [0.0615, 0.7923] | -0.537 | 0.87376 | `False` |
| Dyadic `ACD 256` | `HIGH_256_1024` (`S=128`) | 0 | 0.0000 | [0.0000, 1.0000] | +0.000 | 1.00000 | `False` |
| Dyadic `ACD 512` | `HIGH_256_1024` (`S=256`) | 0 | 0.0000 | [0.0000, 1.0000] | +0.000 | 1.00000 | `False` |
| Dyadic `ACD 1024` | `HIGH_256_1024` (`S=512`) | 0 | 0.0000 | [0.0000, 1.0000] | +0.000 | 1.00000 | `False` |
| `MA(20) <= 2.0 Dip-Hook` | `SIEVE` | 9,294 | 0.4805 | [0.4704, 0.4907] | -1.416 | 0.87158 | `False` |
| `MA(20) 100x-Plateau Filtered` | `SIEVE` | 12,632 | 0.4857 | [0.4770, 0.4944] | -0.533 | 0.87376 | `False` |
| Square `x0` | `SQUARE_PROGRESSION` | 67,246 | 0.4856 | [0.4819, 0.4894] | -1.033 | 0.87158 | `False` |
| Square `x1` | `SQUARE_PROGRESSION` | 1,213 | 0.4806 | [0.4526, 0.5088] | -0.523 | 0.87376 | `False` |
| Square `x2` | `SQUARE_PROGRESSION` | 19,379 | 0.4898 | [0.4828, 0.4969] | +0.417 | 0.87376 | `False` |
| Square `x3` | `SQUARE_PROGRESSION` | 3,605 | 0.5068 | [0.4905, 0.5231] | +2.199 | 0.47381 | `False` |
| Square `xp` | `SQUARE_PROGRESSION` | 14,858 | 0.4937 | [0.4856, 0.5017] | +1.255 | 0.87158 | `False` |

## Triangle ACD 5-Fold Purged Walk-Forward (`purge = 250`, Cartridge = `14,466 KES`, `x12_m` = `[5, 6, 7]`)

| Variant | x12_m | 24h PnL (KES) | Mean k_win | Early k<=3 | Vol ROI % | Max DD (KES) | Max 24h DD (KES) | X12 Stops | Ceil Breaks | BH-FDR q | Brier |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `arm1_baseline_defensive` | 15 | +127.65 | 2.027 | 86.1% | +6.1094% | 8,190.00 | 8,190.00 | 0 | 0 | 0.81725 | 0.250535 |
| `arm2_acd_m5_capped_15x_let_finish` | 5 | +70.45 | 1.812 | 90.3% | +1.8951% | 8,190.00 | 8,190.00 | 10 | 0 | 0.81725 | 0.249924 |
| `arm2_acd_m5_capped_20x_let_finish` | 5 | +58.33 | 1.812 | 90.3% | +1.3457% | 8,190.00 | 8,190.00 | 10 | 0 | 0.81725 | 0.249924 |
| `arm2_acd_m5_cartridge_max_let_finish` | 5 | -457.81 | 1.812 | 90.3% | -1.4951% | 34,778.00 | 25,138.00 | 10 | 0 | 0.81725 | 0.249924 |
| `arm2_acd_m6_capped_15x_let_finish` | 6 | -7.27 | 1.872 | 89.0% | -0.1736% | 8,840.00 | 8,190.00 | 6 | 0 | 0.81725 | 0.249915 |
| `arm2_acd_m6_capped_20x_let_finish` | 6 | -47.08 | 1.872 | 89.0% | -0.9524% | 9,130.00 | 8,190.00 | 6 | 0 | 0.81725 | 0.249915 |
| `arm2_acd_m6_cartridge_max_let_finish` | 6 | -799.48 | 1.872 | 89.0% | -4.1591% | 26,420.00 | 16,932.00 | 6 | 0 | 0.81725 | 0.249915 |
| `arm2_acd_capped_15x_let_finish` | 7 | +165.38 | 1.940 | 87.8% | +3.4750% | 8,190.00 | 8,190.00 | 2 | 0 | 0.81725 | 0.250004 |
| `arm2_acd_capped_15x_exit_on_descent` | 7 | +80.48 | 1.515 | 100.0% | +3.2321% | 4,224.00 | 4,224.00 | 47 | 0 | 0.81725 | 0.250344 |
| `arm2_acd_capped_20x_let_finish` | 7 | +180.96 | 1.940 | 87.8% | +3.1854% | 8,190.00 | 8,190.00 | 2 | 0 | 0.81725 | 0.250004 |
| `arm2_acd_capped_20x_exit_on_descent` | 7 | +74.43 | 1.515 | 100.0% | +2.6244% | 4,274.00 | 4,274.00 | 47 | 0 | 0.81725 | 0.250365 |
| `arm2_acd_cartridge_max_let_finish` | 7 | +294.68 | 1.940 | 87.8% | +2.3747% | 15,473.00 | 15,473.00 | 2 | 0 | 0.81725 | 0.250004 |
| `arm2_acd_cartridge_max_exit_on_descent` | 7 | +28.91 | 1.515 | 100.0% | +0.5379% | 4,639.00 | 4,639.00 | 47 | 0 | 0.81725 | 0.250356 |