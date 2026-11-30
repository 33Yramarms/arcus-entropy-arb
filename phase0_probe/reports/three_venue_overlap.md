# Sprint 3A — Arcus × Entropy(HL core + io) × Lighter: overlap & contract-spec alignment

Snapshot 2026-11-30T12:15:34-05:00 (ET, session `RTH`), REST window 922 ms. READ-ONLY, zero keys, Decimal only. Exact-symbol matching; rows whose oracle prices differ by > 1000 bps are excluded as probable different underlying / contract size.

Listed perps: Arcus ONLINE 80, HL core 179, Entropy io 20, Lighter active 209 (of 246). Lighter on Robinhood Chain active perps: 71.

## Pairwise overlaps (clean)

| Set | total | crypto | US equity / ETF / index | other RWA |
|---|---|---|---|---|
| Arcus ∩ Lighter | 66 | 32 | 34 | 0 |
| HL(core ∪ io) ∩ Lighter | 106 | 93 | 12 | 1 |
| HL core ∩ Lighter | 93 | 92 | 0 | 1 |
| Entropy io ∩ Lighter | 13 | 1 | 12 | 0 |
| Arcus ∩ HL ∩ Lighter | 42 | 32 | 10 | 0 |
| Arcus ∩ HL (control) | 45 | | | |

**Arcus ∩ Lighter** — crypto: AAVE, ADA, ARB, AVAX, BNB, BTC, CASHCAT, DOGE, DYDX, ENA, ETH, FARTCOIN, HYPE, LINK, LIT, NEAR, ONDO, PENGU, PONS, PUMP, SOL, STRK, SUI, TAO, UNI, USELESS, WLD, WLFI, XPL, XRP, ZEC, ZRO; US equity/ETF/index: AAPL, AMD, AMZN, ANT, BABA, BE, BOT, CBRS, COIN, CRCL, CRWV, DRAM, GME, GOOGL, HOOD, INTC, META, MRNA, MRVL, MSFT, MSTR, MU, NBIS, NVDA, ORCL, PLTR, QQQ, RKLB, SKHY, SNDK, SPCX, SPY, TSLA, WDC; other RWA: —

**HL(core ∪ io) ∩ Lighter** — crypto: 0G, 2Z, AAVE, ADA, AERO, APEX, APT, ARB, ASTER, AVAX, AVNT, AXS, AZTEC, BCH, BERA, BIO, BNB, BTC, CASHCAT, CC, CHIP, CRV, DASH, DOGE, DOT, DYDX, EIGEN, ENA, ETH, ETHFI, FARTCOIN, FIL, GMX, GRAM, GRASS, HBAR, HYPE, ICP, JTO, JUP, KAITO, LDO, LINEA, LINK, LIT, LTC, MEGA, MET, MNT, MON, MORPHO, NEAR, ONDO, OP, PAXG, PENDLE, PENGU, POL, PONS, POPCAT, PRL, PUMP, PYTH, S, SEI, SKR, SKY, SOL, SPX, STABLE, STBL, STRK, SUI, SYRUP, TAO, TIA, TRUMP, TRX, UNI, USELESS, VIRTUAL, VVV, WIF, WLD, WLFI, XLM, XMR, XPL, XRP, ZEC, ZK, ZORA, ZRO; US equity/ETF/index: AAPL, CRCL, DRAM, EWY, GOOGL, INTC, META, MU, NBIS, NVDA, SNDK, XIAOMI; other RWA: XTEN

**HL core ∩ Lighter** — crypto: 0G, 2Z, AAVE, ADA, AERO, APEX, APT, ARB, ASTER, AVAX, AVNT, AXS, AZTEC, BCH, BERA, BIO, BNB, BTC, CASHCAT, CC, CHIP, CRV, DASH, DOGE, DOT, DYDX, EIGEN, ENA, ETH, ETHFI, FARTCOIN, FIL, GMX, GRAM, GRASS, HBAR, HYPE, ICP, JTO, JUP, KAITO, LDO, LINEA, LINK, LIT, LTC, MEGA, MET, MNT, MON, MORPHO, NEAR, ONDO, OP, PAXG, PENDLE, PENGU, POL, PONS, POPCAT, PUMP, PYTH, S, SEI, SKR, SKY, SOL, SPX, STABLE, STBL, STRK, SUI, SYRUP, TAO, TIA, TRUMP, TRX, UNI, USELESS, VIRTUAL, VVV, WIF, WLD, WLFI, XLM, XMR, XPL, XRP, ZEC, ZK, ZORA, ZRO; US equity/ETF/index: —; other RWA: XTEN

**Entropy io ∩ Lighter** — crypto: PRL; US equity/ETF/index: AAPL, CRCL, DRAM, EWY, GOOGL, INTC, META, MU, NBIS, NVDA, SNDK, XIAOMI; other RWA: —

**Arcus ∩ HL ∩ Lighter** — crypto: AAVE, ADA, ARB, AVAX, BNB, BTC, CASHCAT, DOGE, DYDX, ENA, ETH, FARTCOIN, HYPE, LINK, LIT, NEAR, ONDO, PENGU, PONS, PUMP, SOL, STRK, SUI, TAO, UNI, USELESS, WLD, WLFI, XPL, XRP, ZEC, ZRO; US equity/ETF/index: AAPL, CRCL, DRAM, GOOGL, INTC, META, MU, NBIS, NVDA, SNDK; other RWA: —

Excluded (oracle mismatch > 1000 bps): QNT. Class conflicts (crypto on one venue, RWA on another): PRL, QNT, XTEN.

## Core symbols — quote, oracle deviation, leverage, fees, funding

Oracle = Arcus `oraclePrice`, HL `oraclePx`, Lighter `index_price` (same REST window). Fees maker/taker bps (Arcus tier 0 of the market schedule; HL base tier × HIP-3 scale; Lighter Standard 0/0). Funding = current hourly rate annualized (Arcus `fundingRate`, HL ctx `funding`, Lighter WS `current_funding_rate`).

| Sym | class | HL leg | oracle A−L bps | oracle H−L bps | oracle A−H bps | mark A−L | mark H−L | maxLev A (off) | maxLev H | maxLev L | fee A | fee H | fee L std | fund APR A % | H % | L % |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| BTC | crypto | hl_core | -13.5 | -0.2 | -13.3 | -13.9 | -1.9 | 40 (40.0) | 40 | 50 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 9.87 | 10.51 |
| ETH | crypto | hl_core | -14.6 | -3.3 | -11.4 | -15.5 | -2.9 | 25 (25.0) | 25 | 50 | 1.50/4.50 | 1.50/4.50 | 0/0 | 7.59 | 10.95 | 10.51 |
| SOL | crypto | hl_core | -11.1 | 1.2 | -12.3 | -11.6 | -0.8 | 20 (20.0) | 20 | 25 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| NVDA | equity | hl_io | -1.6 | 1.7 | -3.3 | -11.9 | -8.6 | 20 (13.3) | 25 | 20 | 0.00/2.25 | 0.30/0.90 | 0/0 | -12.39 | 24.17 | 25.40 |
| SNDK | equity | hl_io | -3.3 | 0.0 | -3.3 | -12.2 | -6.7 | 10 (6.7) | 15 | 20 | 0.00/2.25 | 0.30/0.90 | 0/0 | -6.29 | 51.63 | 3.50 |
| DRAM | etf_index | hl_io | 1.2 | 1.5 | -0.2 | -6.8 | -6.6 | 10 (6.7) | 25 | 20 | 0.00/2.25 | 0.30/0.90 | 0/0 | 4.63 | 53.52 | 11.39 |
| MU | equity | hl_io | 1.0 | 1.9 | -0.9 | -7.3 | -6.0 | 10 (6.7) | 15 | 20 | 0.00/2.25 | 0.30/0.90 | 0/0 | 4.54 | 5.48 | 10.51 |
| NBIS | equity | hl_io | -4.1 | 0.0 | -4.1 | -13.2 | -8.1 | 5 (3.3) | 15 | 10 | 0.00/2.25 | 0.30/0.90 | 0/0 | 2.96 | 8.12 | 19.27 |
| CRCL | equity | hl_io | -7.0 | -1.4 | -5.6 | -19.2 | -11.5 | 10 (6.7) | 15 | 10 | 0.00/2.25 | 0.30/0.90 | 0/0 | 4.54 | 37.23 | 25.40 |
| INTC | equity | hl_io | -5.7 | 1.0 | -6.8 | -15.9 | -5.7 | 10 (6.7) | 15 | 10 | 0.00/2.25 | 0.30/0.90 | 0/0 | -6.41 | 25.92 | 17.52 |
| AAPL | equity | hl_io | -0.4 | 1.8 | -2.3 | 0.0 | 2.3 | 20 (13.3) | 25 | 20 | 0.00/2.25 | 0.30/0.90 | 0/0 | -1.37 | 5.48 | 3.50 |
| AAVE | crypto | hl_core | -13.9 | -0.5 | -13.4 | -12.9 | 3.8 | 10 (10.0) | 10 | 10 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | -8.76 |
| ADA | crypto | hl_core | -8.3 | 2.1 | -10.3 | -8.3 | 1.5 | 10 (10.0) | 10 | 10 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 2.63 |
| ARB | crypto | hl_core | 5.5 | 7.3 | -1.8 | 2.8 | 9.2 | 10 (10.0) | 10 | 15 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| AVAX | crypto | hl_core | -12.6 | -0.2 | -12.4 | -16.7 | -0.5 | 10 (10.0) | 10 | 10 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 0.92 | 10.51 |
| BNB | crypto | hl_core | -12.8 | -1.4 | -11.4 | -6.2 | -4.8 | 10 (10.0) | 10 | 20 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 2.21 | 10.51 |
| CASHCAT | crypto | hl_core | -0.2 | -1.8 | 1.6 | 2.5 | 0.4 | 5 (5.0) | 3 | 3 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| DOGE | crypto | hl_core | -12.0 | -0.5 | -11.5 | -12.0 | 0.9 | 10 (10.0) | 10 | 15 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 1.31 | 10.51 |
| DYDX | crypto | hl_core | -5.6 | 8.4 | -14.1 | -16.9 | 1.4 | 5 (5.0) | 5 | 5 | 1.50/4.50 | 1.50/4.50 | 0/0 | -3.25 | 10.95 | 10.51 |
| ENA | crypto | hl_core | -1.0 | 3.6 | -4.6 | -11.0 | -1.0 | 10 (10.0) | 10 | 10 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| FARTCOIN | crypto | hl_core | -11.2 | 5.0 | -16.2 | -17.5 | 8.7 | 10 (10.0) | 10 | 10 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| GOOGL | equity | hl_io | -0.7 | 1.7 | -2.4 | -11.0 | -5.5 | 20 (13.3) | 25 | 20 | 0.00/2.25 | 0.30/0.90 | 0/0 | 4.54 | 43.81 | 27.16 |
| HYPE | crypto | hl_core | -19.6 | 4.4 | -24.0 | -18.4 | -13.8 | 10 (10.0) | 10 | 20 | 1.50/4.50 | 1.50/4.50 | 0/0 | 9.13 | -24.56 | 10.51 |
| LINK | crypto | hl_core | -10.9 | 1.1 | -12.0 | -15.0 | 0.2 | 10 (10.0) | 10 | 10 | 1.50/4.50 | 1.50/4.50 | 0/0 | 9.44 | 10.92 | 8.76 |
| LIT | crypto | hl_core | -8.1 | 3.0 | -11.1 | -28.5 | -16.2 | 5 (5.0) | 5 | 5 | 1.50/4.50 | 1.50/4.50 | 0/0 | 8.69 | -17.24 | 68.33 |
| META | equity | hl_io | 0.3 | 1.1 | -0.8 | -4.8 | -2.4 | 20 (13.3) | 25 | 20 | 0.00/2.25 | 0.30/0.90 | 0/0 | 4.54 | 11.53 | 3.50 |
| NEAR | crypto | hl_core | -12.4 | -0.8 | -11.7 | -20.1 | 2.6 | 10 (10.0) | 10 | 15 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| ONDO | crypto | hl_core | -10.5 | 0.4 | -10.8 | -12.6 | 8.7 | 10 (10.0) | 10 | 10 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| PENGU | crypto | hl_core | -9.1 | 2.3 | -11.4 | -27.3 | 0.0 | 5 (5.0) | 5 | 8 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| PONS | crypto | hl_core | -17.0 | 1.9 | -18.9 | -27.9 | -8.5 | 4 (4.0) | 3 | 3 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| PUMP | crypto | hl_core | -14.9 | 3.7 | -18.6 | -22.4 | -3.7 | 10 (10.0) | 10 | 10 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| STRK | crypto | hl_core | -10.4 | 3.5 | -13.8 | -6.9 | 3.5 | 5 (5.0) | 5 | 5 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| SUI | crypto | hl_core | -4.1 | 0.5 | -4.6 | -12.2 | 1.4 | 10 (10.0) | 10 | 10 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 6.19 | 7.01 |
| TAO | crypto | hl_core | -12.5 | -1.6 | -10.8 | -18.0 | -2.2 | 5 (5.0) | 5 | 5 | 1.50/4.50 | 1.50/4.50 | 0/0 | -20.14 | 10.95 | 10.51 |
| UNI | crypto | hl_core | -13.7 | -0.9 | -12.8 | -15.6 | -2.8 | 10 (10.0) | 10 | 15 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| USELESS | crypto | hl_core | -11.3 | 3.5 | -14.9 | -18.9 | -10.1 | 10 (10.0) | 3 | 3 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| WLD | crypto | hl_core | -10.2 | -0.4 | -9.8 | -7.0 | -0.8 | 10 (10.0) | 10 | 10 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | -1.08 | 10.51 |
| WLFI | crypto | hl_core | -3.1 | 3.9 | -7.0 | -7.0 | -15.6 | 5 (5.0) | 5 | 5 | 1.50/4.50 | 1.50/4.50 | 0/0 | -502.40 | -464.38 | -329.38 |
| XPL | crypto | hl_core | -11.1 | -1.1 | -10.0 | -8.8 | -4.4 | 10 (10.0) | 10 | 10 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| XRP | crypto | hl_core | -11.2 | 0.6 | -11.8 | -11.6 | 0.2 | 20 (20.0) | 20 | 20 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| ZEC | crypto | hl_core | -22.3 | -2.8 | -19.5 | -28.3 | -1.5 | 10 (10.0) | 10 | 20 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 10.51 |
| ZRO | crypto | hl_core | -19.3 | -4.5 | -14.8 | -30.5 | -20.5 | 5 (5.0) | 5 | 5 | 1.50/4.50 | 1.50/4.50 | 0/0 | 10.95 | 10.95 | 64.82 |

## Quote / collateral currency

| Venue | price quote | collateral |
|---|---|---|
| Arcus | `quoteAsset` = USD | USDG (settlement stablecoin, docs concepts/onboarding.md) |
| HL core | USDT-denominated oracle for most perps (quanto) | USDC |
| Entropy io | [待实测确认] oracle denomination | USDC (collateralToken) |
| Lighter | USD index (`index_price`) | USDC |

## Lighter fee tiers (docs trading/trading-fees.md, account-types.md)

| Tier | maker bps | taker bps | taker latency | maker latency | cancel/modify latency | note |
|---|---|---|---|---|---|---|
| standard | 0.00 | 0.00 | 300 ms | 0 ms | 300 ms | default account; 1 bp on TWAP/advanced orders and RFQ |
| premium | 0.40 | 2.80 | 140 ms | 0 ms | 0 ms | 0 staked LIT row; cancels + post-only have no extra latency; staking discounts up to 30 % (0.28/1.96 bps at 500k LIT) |
| plus | 0.50 | 0.50 | 300 ms | 0 ms | 300 ms | 0.5 bp maker/taker, higher rate limits |

## Lighter on Robinhood Chain (metadata only)

Active perps 71; overlap with Lighter mainnet 56, with Arcus 46, with HL 31, with Arcus ∩ HL 28 (AAPL, AAVE, BTC, CASHCAT, CRCL, ENA, ETH, GOOGL, HYPE, INTC, LINK, LIT, META, MU, NEAR, NVDA, PONS, PUMP, SNDK, SOL, SUI, UNI, USELESS, WLD, XPL, XRP, ZEC, ZRO). Only on RH: AMC, ASTS, CLSK, LUNR, MCD, QBTS, RGTI, SGOV, SLV, SMCI, SOFI, UBER, USAR, USO, WULF.

## Name-variant candidates (NOT merged)

- 1000BONK ['lighter'] vs KBONK ['arcus', 'hl_core']: price ratio 1.0012 — not merged — confirm underlying / contract size [待实测确认]
- 1000PEPE ['lighter'] vs KPEPE ['arcus', 'hl_core']: price ratio 1.0014 — not merged — confirm underlying / contract size [待实测确认]
- 1000SHIB ['lighter'] vs KSHIB ['hl_core']: price ratio 0.9995 — not merged — confirm underlying / contract size [待实测确认]
- 1000FLOKI ['lighter'] vs KFLOKI ['hl_core']: price ratio 0.9999 — not merged — confirm underlying / contract size [待实测确认]
- TENCENT ['lighter'] vs TCNT ['hl_io']: price ratio 0.9904 — not merged — confirm underlying / contract size [待实测确认]
- OPENAI ['lighter'] vs OAI ['hl_io']: price ratio 1.0471 — not merged — confirm underlying / contract size [待实测确认]
