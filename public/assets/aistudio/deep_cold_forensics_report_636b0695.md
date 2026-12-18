# Deep Cold Ceiling Break & Loss-Free Recovery Forensics

- **Source Mode (Historical Archive)**: `REAL_ARCHIVE` (104,706 rounds)
- **Terminal Log Attached**: `True` (`2053216` lines parsed; paths=`['C:\\Users\\HP\\Desktop\\f-16\\scraper.log']`)
- **Empirical `>= 2.0x` Hit Rate**: `0.48903` (`q = 0.51097`)
- **Max Consecutive `< 2.0x` Observed**: `17` (Geometric IID E[max] = `16.15`)
- **12+ Cold Events**: `16` observed vs `16.22` IID expected (`z=-0.06`); histogram = `{'12': 3, '13': 9, '14': 1, '15': 2, '17': 1}`
- **Radar Continuity Audit**: `last_12plus_round_idx=103794`, `rounds_since_12plus=912`, active gaps `n=15` (within-segment `n=3`)

## Verified Scraper Terminal Log Forensics

- **Timestamps**: `2026-10-24 23:37:08` .. `2026-12-14 09:30:55` | **Rounds**: `[27, 106836]` (`106,880` crashes logged, max cold `17`)
- **Sequence Contracts Locked**: `3298` contracts
- **Net-Loss Win Cycles**: `15`
- **Ceiling Break Cycles**: `1`
- **ChaosStepAdv Dampens**: `2929` | **Injector Max-Bet Blocks**: `35`
- **Phantom Vault/P2/ProfitCushion Skims While in Deficit**: `119` events (`15,343.25 KES`)
- **Overload Gate Active Mentions**: `63463` (`class 8 ratio = [5.0, 118.61]`)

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
| Ending Equity (KES) | 79,386.00 | 83,458.00 | 81,113.00 |
| Ceiling Breaks | 1 | 0 | 0 |
| Winning Steps Settling at Net Loss | 250 (-869.00 KES) | 0 | 0 |
| Profit-Driven Stake Upsizes | 0 | 0 | 0 |
| Max Equity Drawdown (KES) | 3,493.00 | 8,191.00 | 2,047.00 |
| Principal Shield Locked | N/A | active=False (0.00 KES) | active=False [NONE] (0.00 KES) |
| Retained Profit Floor (24h / Perm) | 0.00 | 117.75 KES | 834.75 KES (24h=54.75) |
| Total Protected Floor | 0.00 | 117.75 KES | 834.75 KES |

## Capital-Gated M=16 / 17 / 18 Solvency Matrix (1u = 1.0 KES)

- **M=16 Required (`2^16 - 1`)**: `65,535.00 KES` -> 80k Arm B+ M=16 uses=`1113`, M=17+=`0`
- **M=17 Required (`2^17 - 1`)**: `131,071.00 KES` -> 150k tier M=17 uses=`1112`, ending=`151,112.00 KES`
- **M=18 Required (`2^18 - 1`)**: `262,143.00 KES` -> 285k tier M=18 uses=`1112`, ending=`286,112.00 KES`