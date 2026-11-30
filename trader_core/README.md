# trader_core — Sprint 3B multi-venue core (Arcus × Entropy/Hyperliquid × Lighter)

Independent package next to `phase0_probe/` (which is untouched). **Read-only by construction**: no keys, no
transaction code, no signing libraries, and in this sprint **no network I/O at all** — adapters are pure state
machines fed with already-decoded frames; a transport layer is a later sprint. All money / price / size / fee /
slippage values are `decimal.Decimal`; system time is read only by `clock.SystemClock` (`time.time_ns`).

```
cd trader_core && uv sync && uv run pytest -q && uv run pyflakes src tests
```

| module | role |
|---|---|
| `clock.py` | `Clock` protocol, `SystemClock`, `FakeClock` (deterministic, never backwards) |
| `models.py` | `VenueId`, `VenueHealth`, frozen `OrderLevel` / `BookView` / `FundingQuote` / `FeeTier` / `VenueInstrument` / `CanonicalInstrument` / `Pair` / `Opportunity` / `TradeIntent` / `RiskDecision` |
| `registry.py` | canonical ↔ native symbol map, specs, fee + speed-bump tiers (Lighter Standard / Premium / Plus switch), `SPEC_MISMATCH` (structural + oracle deviation > 100 bps) |
| `adapters/` | `VenueFeedAdapter` ABC + `ArcusAdapter` (seq+1, provisional baseline, heartbeat checksum, 5 s delta-stall), `HyperliquidAdapter` (one socket, many coins, routed by coin; price > 0 / size ≥ 0 on snapshot AND diff), `LighterAdapter` (`begin_nonce == prev nonce`, unsubscribe+subscribe resync, native ping only) |
| `aggregator.py` | `MultiVenueAggregator`: `(venue, symbol)` → latest immutable `BookView` + leg health; pair masking; adapter exceptions isolated |
| `evaluator.py` | pure three-pair VWAP evaluator, `ARBITRAGE` / `LOW_WEAR_HEDGE` views, `BasisTracker` (rolling median / MAD, no look-ahead), async concurrent variant |
| `risk.py` | `RiskEngine.evaluate(intent, aggregator_state, portfolio_state)`: venue / pair / global layers, `KillSwitch` |
| `storage.py` | `AsyncStore`: long tables + `schema_version`, WAL / `synchronous=NORMAL` / `busy_timeout=2000`, `asyncio.Queue` + `asyncio.to_thread` batch writer, flush + `wal_checkpoint(TRUNCATE)` on close |

## Formulas (bps)

* Prices are VWAPs through visible depth for a base sized by spending exactly `Q` on the buy venue's asks (floored
  to the coarser lot); a mid is never used as a fill price.
* `fees = 2 × (taker_buy + taker_sell)`; `slippage = 2 × (slip_buy + slip_sell)` (default 0.5 bps / trade).
* `latency_penalty = latency_bps_per_ms × Σ_4 taker trades (speed bump ms + configured network ms)`;
  default 0.01 bps/ms → Lighter Standard 6.0 bps, Premium 2.8 bps per round trip. Arcus↔Lighter break-even between
  Standard and Premium: 5.6 bps / 320 ms = 0.0175 bps/ms. **[待标定]** from Tokyo latency + adverse-selection data.
* `basis = (fair_sell − fair_buy) / mean`, `fair` = (ask VWAP + bid VWAP)/2 at the same base (Q-depth midpoint,
  reference only). `basis_center` = rolling median (default 1 h window, ≥ 30 samples strictly before now).
* `net = open_spread − close_cross − basis_center − fees − slippage − latency_penalty`;
  `risk_adjusted = net − risk_aversion × basis_MAD`;
  `round_trip_wear = open_cross + close_cross + fees + slippage + latency_penalty` (net ≈ basis − centre − wear).

## Unverified / TODO

* HL: several `l2` subscriptions on ONE socket (documented, Sprint 2 used one socket per coin) — [待实测确认];
  `activeAssetCtx.ctx.oraclePx` read from the documented `PerpsAssetCtx` type, not yet observed live.
* HL: whether `l2` emits empty diffs on a quiet book (the book is proven current by any frame on a healthy socket).
* Arcus `oraclePrices` channel (`prices[].marketDisplayName` / `price`) — documented, not yet observed live.
* Lighter `multiplier` meaning (all 1) — `# TODO: VERIFY_FROM_DOCS`; registry requires multiplier == 1.
* USDG (Arcus collateral) vs USDC peg is not modelled (`QUOTE_EQUIVALENT`).
* Latency penalty coefficient, slippage per trade and risk limits are placeholders until calibrated.
