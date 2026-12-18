# Deep Cold Ceiling Break & Loss-Free Recovery Forensics

- **Source Mode (Historical Archive)**: `REAL_ARCHIVE` (104,706 rounds)
- **Terminal Log Attached**: `False` (`0` lines parsed)
- **Empirical `>= 2.0x` Hit Rate**: `0.48903` (`q = 0.51097`)
- **Max Consecutive `< 2.0x` Observed**: `17`
- **12+ Cold Histogram**: `{'12': 3, '13': 9, '14': 1, '15': 2, '17': 1}`

## Before vs. After Architecture Walk-Forward Stress Comparison

| Metric | Arm A (Legacy T=4/M=12 + Dampen + Gross Skim + Rescale) | Arm B (Hardened M=16/17/18 + Loss-Free + Pure Surplus + Shield + 24h) |
| --- | ---: | ---: |
| Initial Principal (KES) | 80,000.00 | 80,000.00 |
| Ending Equity (KES) | 79,386.00 | 83,458.00 |
| Ceiling Breaks | 1 | 0 |
| Winning Steps Settling at Net Loss | 250 (-869.00 KES worst) | 0 |
| Profit-Driven Stake Upsizes | 0 | 0 |
| Max Equity Drawdown (KES) | 3,493.00 | 8,191.00 |
| Break-Even Principal Shield | N/A | active=False (0.00 KES) |
| Rolling 24h Retained Floor | 0.00 | 117.75 KES |