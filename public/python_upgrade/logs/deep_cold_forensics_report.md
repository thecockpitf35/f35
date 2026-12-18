# Deep Cold Ceiling Break & Loss-Free Recovery Forensics

- **Source Mode (Historical Archive)**: `CALIBRATED_FALLBACK_STRESS_SYNTHETIC` (8,500 rounds)
- **Terminal Log Attached**: `False` (`0` lines parsed; paths=`['C:\\Users\\HP\\Desktop\\f-16\\scraper.log', '/mnt/c/Users/HP/Desktop/f-16/scraper.log', '/root/Desktop/f-16/scraper.log', 'scraper.log', 'logs/scraper.log', 'depth_ceiling_break.txt']`)
- **Empirical `>= 2.0x` Hit Rate**: `0.48165` (`q = 0.51835`)
- **Max Consecutive `< 2.0x` Observed**: `21` (Geometric IID E[max] = `12.66`)
- **12+ Cold Events**: `5` observed vs `1.54` IID expected (`z=+2.79`); histogram = `{'15': 1, '17': 1, '18': 1, '20': 1, '21': 1}`
- **Radar Continuity Audit**: `last_12plus_round_idx=7420`, `rounds_since_12plus=1080`, active gaps `n=4` (within-segment `n=3`)

## Before vs. After Architecture Walk-Forward Stress Comparison

| Metric | Arm A (Legacy T=4/M=12 + Dampen + Gross Skim) | Arm B (Hardened T=4/M=16) | Arm B+ (Hardened T=5 + 24h Brake + Tiered Shield) |
| --- | ---: | ---: | ---: |
| Initial Principal (KES) | 80,000.00 | 80,000.00 | 80,000.00 |
| Ending Equity (KES) | 66,330.00 | 14,691.00 | 80,114.00 |
| Ceiling Breaks | 4 | 1 | 0 |
| Winning Steps Settling at Net Loss | 20 (-869.00 KES) | 0 | 0 |
| Profit-Driven Stake Upsizes | 0 | 0 | 0 |
| Max Equity Drawdown (KES) | 13,779.00 | 65,538.00 | 32,767.00 |
| Principal Shield Locked | N/A | active=False (0.00 KES) | active=False [NONE] (0.00 KES) |
| Retained Profit Floor (24h / Perm) | 0.00 | 0.00 KES | 85.50 KES (24h=85.50) |
| Total Protected Floor | 0.00 | 0.00 KES | 85.50 KES |

## Capital-Gated M=16 / 17 / 18 Solvency Matrix (1u = 1.0 KES)

- **M=16 Required (`2^16 - 1`)**: `65,535.00 KES` -> 80k Arm B+ M=16 uses=`114`, M=17+=`0`
- **M=17 Required (`2^17 - 1`)**: `131,071.00 KES` -> 150k tier M=17 uses=`114`, ending=`150,114.00 KES`
- **M=18 Required (`2^18 - 1`)**: `262,143.00 KES` -> 285k tier M=18 uses=`114`, ending=`285,114.00 KES`