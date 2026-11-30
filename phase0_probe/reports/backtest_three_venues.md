# Sprint 3A — three-pair 30-day hourly funding walk-forward (Arcus / Entropy-HL / Lighter)

Data cache:backtest_three_venues_cache.json · generated 2026-11-30T12:17:27-05:00 · window 2026-10-31T13:01:00-04:00 → 2026-11-30T12:01:00-05:00 (ET). Aligned hourly payments only; READ-ONLY, Decimal only.

Engine = PR #1.7 `backtest.py` unchanged (decision for payment i sees diff[0..i−1] only; open earns i onward; close at i forfeits i; half the round trip at open, half at close; forced close at data end). Walk-forward: chronological 50/50 split per symbol; the portfolio-ROE-best grid point of the FIRST half (2 strategies × K∈{1,3} × entry∈{12,18,25,35}% × exit∈{0,4}%; strategy B = Arcus off-hours window, Arcus pairs only) is the only set run on the SECOND half. Capital per $1 notional per leg = (IMF_A + IMF_B) × 1.5 (Arcus off-hours IMF, HL 1/maxLeverage, Lighter min IMF). ROE annualized over each symbol's own sample, equal capital, always allocated. Reversals = consecutive trades with opposite direction. Breakeven h = round trip ÷ realised in-position carry per hour (median over symbols).

## Coverage (aligned hours per pair)

| Sym | Arcus ↔ Lighter | Entropy(HL) ↔ Lighter | Arcus ↔ Entropy (control) |
|---|---|---|---|
| BTC | 720h | 720h | 720h |
| ETH | 720h | 720h | 720h |
| SOL | 720h | 720h | 720h |
| AAPL | 720h | 671h | 671h |
| CRCL | 720h | 649h | 649h |
| DRAM | 720h | 720h | 720h |
| GOOGL | 720h | 146h | 146h |
| INTC | 720h | 314h | 314h |
| META | 720h | 290h | 290h |
| MU | 720h | 242h | 242h |
| NBIS | 720h | 720h | 720h |
| NVDA | 720h | 720h | 720h |
| SNDK | 242h | 242h | 712h (gaps 8h) |

## Walk-forward summary

| Pair | group | cost tier | RT bps (median) | IS params | IS ROE %/yr | OOS ROE %/yr | OOS net bps (mean) | OOS trades | OOS avg hold h | OOS reversals | OOS breakeven h | sym>0 OOS |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Arcus ↔ Lighter | all | a) A-maker+L-std +2.0bp slip | 2.00 | A K=3 entry=35% exit=0% | -0.10 | -17.76 | -15.30 | 161 | 6.3 | 94 | 15.5 | 1/13 |
| Arcus ↔ Lighter | all | a) A-maker+L-std +4.0bp slip | 4.00 | B K=3 entry=35% exit=0% | -17.03 | -41.01 | -39.64 | 142 | 4.5 | 88 | 43.0 | 0/13 |
| Arcus ↔ Lighter | all | c) A-maker+L-prem-maker +2.0bp | 2.80 | A K=3 entry=35% exit=0% | -7.40 | -27.67 | -25.21 | 161 | 6.3 | 94 | 21.7 | 1/13 |
| Arcus ↔ Lighter | all | c) A-maker+L-prem-taker +2.0bp | 7.60 | B K=3 entry=35% exit=0% | -41.38 | -79.72 | -78.96 | 142 | 4.5 | 88 | 81.6 | 0/13 |
| Arcus ↔ Lighter | crypto | a) A-maker+L-std +2.0bp slip | 5.00 | A K=3 entry=25% exit=0% | -3.33 | -3.05 | -0.17 | 6 | 29.8 | 1 | 29.0 | 1/3 |
| Arcus ↔ Lighter | crypto | a) A-maker+L-std +4.0bp slip | 7.00 | A K=3 entry=25% exit=0% | -5.73 | -12.66 | -4.17 | 6 | 29.8 | 1 | 40.5 | 0/3 |
| Arcus ↔ Lighter | crypto | c) A-maker+L-prem-maker +2.0bp | 5.80 | A K=3 entry=25% exit=0% | -4.29 | -6.89 | -1.77 | 6 | 29.8 | 1 | 33.6 | 1/3 |
| Arcus ↔ Lighter | crypto | c) A-maker+L-prem-taker +2.0bp | 10.60 | A K=3 entry=25% exit=0% | -10.06 | -29.96 | -11.37 | 6 | 29.8 | 1 | 61.4 | 0/3 |
| Arcus ↔ Lighter | equity | a) A-maker+L-std +2.0bp slip | 2.00 | A K=3 entry=35% exit=0% | 1.59 | -23.64 | -20.20 | 159 | 6.0 | 94 | 13.0 | 0/10 |
| Arcus ↔ Lighter | equity | a) A-maker+L-std +4.0bp slip | 4.00 | B K=3 entry=35% exit=0% | -19.70 | -53.13 | -51.43 | 140 | 4.1 | 88 | 43.0 | 0/10 |
| Arcus ↔ Lighter | equity | c) A-maker+L-prem-maker +2.0bp | 2.80 | A K=3 entry=35% exit=0% | -7.62 | -36.22 | -32.92 | 159 | 6.0 | 94 | 18.2 | 0/10 |
| Arcus ↔ Lighter | equity | c) A-maker+L-prem-taker +2.0bp | 7.60 | B K=3 entry=35% exit=0% | -50.05 | -102.17 | -101.83 | 140 | 4.1 | 88 | 81.6 | 0/10 |
| Entropy(HL) ↔ Lighter | all | b) HL-maker+L-std +2.0bp | 2.60 | A K=3 entry=35% exit=4% | -2.32 | -35.35 | -15.17 | 109 | 6.0 | 68 | 20.7 | 1/13 |
| Entropy(HL) ↔ Lighter | all | b) HL-taker+L-std +2.0bp | 3.80 | A K=3 entry=35% exit=4% | -20.19 | -56.29 | -25.60 | 109 | 6.0 | 68 | 33.0 | 0/13 |
| Entropy(HL) ↔ Lighter | all | b) HL-taker+L-std +4.0bp | 5.80 | A K=3 entry=35% exit=4% | -49.97 | -90.08 | -42.37 | 109 | 6.0 | 68 | 50.4 | 0/13 |
| Entropy(HL) ↔ Lighter | all | c) HL-maker+L-prem-taker +2.0bp | 8.20 | A K=3 entry=35% exit=4% | -85.71 | -129.97 | -62.12 | 109 | 6.0 | 68 | 50.6 | 0/13 |
| Entropy(HL) ↔ Lighter | crypto | b) HL-maker+L-std +2.0bp | 5.00 | A K=3 entry=35% exit=0% | 0.00 | 0.15 | 0.08 | 1 | 32.0 | 0 | 30.5 | 1/3 |
| Entropy(HL) ↔ Lighter | crypto | b) HL-taker+L-std +2.0bp | 11.00 | A K=3 entry=35% exit=0% | 0.00 | -3.45 | -1.92 | 1 | 32.0 | 0 | 67.0 | 0/3 |
| Entropy(HL) ↔ Lighter | crypto | b) HL-taker+L-std +4.0bp | 13.00 | A K=3 entry=35% exit=0% | 0.00 | -4.66 | -2.58 | 1 | 32.0 | 0 | 79.2 | 0/3 |
| Entropy(HL) ↔ Lighter | crypto | c) HL-maker+L-prem-taker +2.0bp | 10.60 | A K=3 entry=35% exit=0% | 0.00 | -3.21 | -1.78 | 1 | 32.0 | 0 | 64.6 | 0/3 |
| Entropy(HL) ↔ Lighter | equity | b) HL-maker+L-std +2.0bp | 2.60 | A K=3 entry=35% exit=4% | -3.02 | -46.00 | -19.75 | 108 | 5.9 | 68 | 22.6 | 0/10 |
| Entropy(HL) ↔ Lighter | equity | b) HL-taker+L-std +2.0bp | 3.80 | A K=3 entry=35% exit=4% | -26.25 | -72.15 | -32.71 | 108 | 5.9 | 68 | 33.0 | 0/10 |
| Entropy(HL) ↔ Lighter | equity | b) HL-taker+L-std +4.0bp | 5.80 | A K=3 entry=35% exit=4% | -64.96 | -115.72 | -54.31 | 108 | 5.9 | 68 | 50.4 | 0/10 |
| Entropy(HL) ↔ Lighter | equity | c) HL-maker+L-prem-taker +2.0bp | 8.20 | A K=3 entry=35% exit=4% | -111.42 | -168.01 | -80.23 | 108 | 5.9 | 68 | 71.2 | 0/10 |
| Arcus ↔ Entropy (control) | all | ctl) A-maker+HL-taker +2.0bp | 3.80 | B K=3 entry=35% exit=0% | 1.78 | -11.67 | -6.87 | 33 | 6.2 | 11 | 13.2 | 1/13 |
| Arcus ↔ Entropy (control) | all | ctl) PR#1.7 optimistic 2.8bp | 2.80 | B K=3 entry=35% exit=0% | 5.92 | -5.27 | -2.76 | 33 | 6.2 | 11 | 9.8 | 2/13 |
| Arcus ↔ Entropy (control) | all | ctl) PR#1.7 conservative 8.3bp | 8.30 | B K=3 entry=35% exit=0% | -9.82 | -24.71 | -16.72 | 33 | 6.2 | 11 | 28.9 | 1/13 |
| Arcus ↔ Entropy (control) | crypto | ctl) A-maker+HL-taker +2.0bp | 14.00 | A K=3 entry=35% exit=0% | -7.18 | -15.14 | -8.36 | 2 | 10.0 | 0 | 103.4 | 0/3 |
| Arcus ↔ Entropy (control) | crypto | ctl) PR#1.7 optimistic 2.8bp | 2.80 | A K=3 entry=35% exit=0% | -1.12 | -1.51 | -0.90 | 2 | 10.0 | 0 | 20.7 | 0/3 |
| Arcus ↔ Entropy (control) | crypto | ctl) PR#1.7 conservative 8.3bp | 8.30 | A K=3 entry=35% exit=0% | -4.10 | -8.20 | -4.56 | 2 | 10.0 | 0 | 61.3 | 0/3 |
| Arcus ↔ Entropy (control) | equity | ctl) A-maker+HL-taker +2.0bp | 3.80 | B K=3 entry=35% exit=0% | 4.47 | -10.45 | -6.33 | 31 | 6.1 | 11 | 13.0 | 1/10 |
| Arcus ↔ Entropy (control) | equity | ctl) PR#1.7 optimistic 2.8bp | 2.80 | B K=3 entry=35% exit=0% | 8.03 | -6.22 | -3.23 | 31 | 6.1 | 11 | 9.6 | 2/10 |
| Arcus ↔ Entropy (control) | equity | ctl) PR#1.7 conservative 8.3bp | 8.30 | B K=3 entry=35% exit=0% | -11.53 | -29.48 | -20.28 | 31 | 6.1 | 11 | 28.4 | 1/10 |

## Per-symbol OOS (first cost tier of each pair, group = all)

**Arcus ↔ Lighter** — tier `a) A-maker+L-std +2.0bp slip`, params `A K=3 entry=35% exit=0%`

| Sym | IS h | OOS h | IS ROE %/yr | OOS ROE %/yr | OOS gross bps | OOS cost bps | OOS trades | reversals | avg hold h | breakeven h | capital/$1 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| BTC | 360 | 360 | 0.00 | 0.00 | 0.00 | 0.00 | 0 | 0 | – | – | 0.0675 |
| ETH | 360 | 360 | 0.00 | 0.00 | 0.00 | 0.00 | 0 | 0 | – | – | 0.0900 |
| SOL | 360 | 360 | -17.18 | 5.47 | 13.04 | 10.00 | 2 | 0 | 29.0 | 22.2 | 0.1350 |
| NVDA | 360 | 360 | -0.66 | -33.78 | 15.97 | 42.00 | 21 | 14 | 6.3 | 16.7 | 0.1875 |
| SNDK | 121 | 121 | 91.14 | -84.25 | -10.91 | 24.00 | 12 | 9 | 3.3 | – | 0.3000 |
| DRAM | 360 | 360 | -9.40 | -14.73 | 21.83 | 40.00 | 20 | 12 | 6.9 | 12.6 | 0.3000 |
| MU | 360 | 360 | -29.78 | -28.16 | 7.28 | 42.00 | 21 | 18 | 5.3 | 30.8 | 0.3000 |
| NBIS | 360 | 360 | -8.79 | -9.47 | 26.65 | 50.00 | 25 | 14 | 6.3 | 11.8 | 0.6000 |
| CRCL | 360 | 360 | 6.33 | -5.89 | 22.92 | 32.00 | 16 | 10 | 7.6 | 10.6 | 0.3750 |
| INTC | 360 | 360 | -6.23 | -12.25 | 11.11 | 30.00 | 15 | 10 | 6.9 | 18.7 | 0.3750 |
| AAPL | 360 | 360 | -4.93 | -11.26 | 5.32 | 14.00 | 7 | 1 | 4.7 | 12.4 | 0.1875 |
| GOOGL | 360 | 360 | -9.08 | -18.59 | 9.68 | 24.00 | 12 | 4 | 6.2 | 15.5 | 0.1875 |
| META | 360 | 360 | -12.74 | -17.97 | 6.16 | 20.00 | 10 | 2 | 4.0 | 13.0 | 0.1875 |

**Entropy(HL) ↔ Lighter** — tier `b) HL-maker+L-std +2.0bp`, params `A K=3 entry=35% exit=4%`

| Sym | IS h | OOS h | IS ROE %/yr | OOS ROE %/yr | OOS gross bps | OOS cost bps | OOS trades | reversals | avg hold h | breakeven h | capital/$1 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| BTC | 360 | 360 | 0.00 | 0.00 | 0.00 | 0.00 | 0 | 0 | – | – | 0.0675 |
| ETH | 360 | 360 | 0.00 | 0.00 | 0.00 | 0.00 | 0 | 0 | – | – | 0.0900 |
| SOL | 360 | 360 | 0.00 | 0.55 | 5.31 | 5.00 | 1 | 0 | 22.0 | 20.7 | 0.1350 |
| NVDA | 360 | 360 | -21.50 | -76.74 | 14.62 | 57.20 | 22 | 14 | 5.8 | 22.6 | 0.1350 |
| SNDK | 121 | 121 | 107.45 | -114.29 | -6.83 | 20.80 | 8 | 5 | 4.5 | – | 0.1750 |
| DRAM | 360 | 360 | -25.39 | -53.88 | 24.71 | 54.60 | 21 | 13 | 7.1 | 15.7 | 0.1350 |
| MU | 121 | 121 | -56.35 | -97.19 | -0.09 | 23.40 | 9 | 7 | 5.4 | – | 0.1750 |
| NBIS | 360 | 360 | -11.18 | -38.64 | 20.10 | 59.80 | 23 | 18 | 5.4 | 16.0 | 0.2500 |
| CRCL | 324 | 325 | 60.76 | -15.31 | 22.20 | 36.40 | 14 | 8 | 4.9 | 8.1 | 0.2500 |
| INTC | 157 | 157 | -23.85 | -27.92 | 3.09 | 15.60 | 6 | 3 | 7.5 | 37.8 | 0.2500 |
| AAPL | 335 | 336 | -42.35 | -6.24 | 4.57 | 7.80 | 3 | 0 | 8.0 | 13.7 | 0.1350 |
| GOOGL | 73 | 73 | 26.22 | -21.33 | 0.20 | 2.60 | 1 | 0 | 4.0 | 51.8 | 0.1350 |
| META | 145 | 145 | -44.03 | -8.51 | 0.70 | 2.60 | 1 | 0 | 10.0 | 37.2 | 0.1350 |

**Arcus ↔ Entropy (control)** — tier `ctl) A-maker+HL-taker +2.0bp`, params `B K=3 entry=35% exit=0%`

| Sym | IS h | OOS h | IS ROE %/yr | OOS ROE %/yr | OOS gross bps | OOS cost bps | OOS trades | reversals | avg hold h | breakeven h | capital/$1 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| BTC | 360 | 360 | 0.00 | 0.00 | 0.00 | 0.00 | 0 | 0 | – | – | 0.0750 |
| ETH | 360 | 360 | 0.00 | -25.41 | 1.47 | 14.00 | 1 | 0 | 14.0 | 133.3 | 0.1200 |
| SOL | 360 | 360 | -21.54 | -21.83 | 0.54 | 14.00 | 1 | 0 | 4.0 | 103.4 | 0.1500 |
| NVDA | 360 | 360 | -9.48 | -15.47 | 8.03 | 19.00 | 5 | 4 | 5.6 | 13.2 | 0.1725 |
| SNDK | 356 | 356 | -9.42 | 4.40 | 9.62 | 3.80 | 1 | 0 | 24.0 | 9.5 | 0.3250 |
| DRAM | 360 | 360 | -4.87 | -5.73 | 12.28 | 19.00 | 5 | 2 | 8.4 | 13.0 | 0.2850 |
| MU | 121 | 121 | -4.36 | -39.33 | 1.34 | 19.00 | 5 | 2 | 3.6 | 50.9 | 0.3250 |
| NBIS | 360 | 360 | -2.60 | -4.69 | 12.19 | 22.80 | 6 | 2 | 4.8 | 9.0 | 0.5500 |
| CRCL | 324 | 325 | 49.17 | -2.92 | 4.08 | 7.60 | 2 | 0 | 6.0 | 11.2 | 0.3250 |
| INTC | 157 | 157 | -4.46 | -0.22 | 3.67 | 3.80 | 1 | 0 | 8.0 | 8.3 | 0.3250 |
| AAPL | 335 | 336 | -6.13 | -21.04 | 1.28 | 15.20 | 4 | 1 | 3.0 | 35.6 | 0.1725 |
| GOOGL | 73 | 73 | 36.86 | 0.00 | 0.00 | 0.00 | 0 | 0 | – | – | 0.1725 |
| META | 145 | 145 | 0.00 | -19.48 | 2.04 | 7.60 | 2 | 0 | 7.5 | 28.0 | 0.1725 |

