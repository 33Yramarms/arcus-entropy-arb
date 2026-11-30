# trader_core — multi-venue core (Arcus × Entropy/Hyperliquid × Lighter)

Independent package next to `phase0_probe/` (which is untouched). **Read-only by construction**: no keys, no
transaction code, no signing libraries. All money / price / size / fee / slippage values are `decimal.Decimal`;
system time is read only by `clock.SystemClock` (`time.time_ns`).

**Sans-I/O boundary (static guard `tests/test_static_guard.py`)**: `adapters/` are pure synchronous state machines fed
with already-decoded frames; `models`, `registry`, `registry_sync`, `evaluator`, `risk`, `hl_format`, `presets`,
`aggregator` never import a network library. Since Sprint 4A the ONLY module that opens sockets is
`live_transport.py` (websockets + aiohttp, public endpoints only).

```
cd trader_core && uv sync && uv run pytest -q && uv run pyflakes src tests scripts
uv run python scripts/sync_registry.py                 # startup spec check vs live REST (exit 1 on CRITICAL)
uv run python scripts/smoke_live_adapters.py           # 180 s live read-only smoke, NVDA,BTC,SNDK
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
| `live_transport.py` | **Sprint 4A** — the only network module: one websocket per venue (`VenueSession`) driving the adapters through the aggregator, adapter keepalive policy (native ping for Arcus / Lighter, `{"method":"ping"}` for HL), watchdog, Sprint 2 backoff (1 s → 30 s cap, jitter, reset after 60 s), per-venue isolation, events → `AsyncStore`; public REST spec fetch |
| `registry_sync.py` | **Sprint 4A** — pure REST spec parsers (Arcus `/v1/markets`, HL `metaAndAssetCtxs` + `spotMeta`, Lighter `orderBookDetails`), `compare()` + `ensure_consistent()` fail-fast, config build / load (`config/instruments.json`) |
| `instruments.py` | **Sprint 4A** — default universe (names only, no contract numbers) |
| `hl_format.py` | **Sprint 4A** — HL price (≤ 5 significant figures, ≤ `6 − szDecimals` decimals, integers always valid) and size (`szDecimals`) formatter, explicit rounding |
| `presets.py` | **Sprint 4A** — `green-poke-1` (Tokyo) preset: network ms Arcus 17 / Lighter 153 / HL 420 + Lighter tier bump |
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

## Sprint 4A live verification (US box, 2026-12-01 03:51 MYT, US RTH, `reports/smoke_live_us_box_180s/summary.md`)

* HL single-socket multiplex: 5 coins × (`l2` + `activeAssetCtx`) on one socket, 181 s: 0 errors / 0 unrouted /
  0 resyncs; active coins diff every ~545 ms (p99 ≈ 1.1 s). **No empty diffs** (0 / 1 068); quiet io books were
  silent up to 49.8 s -> book currency must come from connection-level frames (pong / ctx), as implemented.
* HL `activeAssetCtx.ctx.oraclePx`: 885 / 885 frames parsed (100 %). Arcus `oraclePrices`: 2 084 / 2 084 rows (100 %),
  structure as documented plus `marketId`, `markPrice`, `oracleEpoch` (µs), `markEpochNanos`.
* Readiness: HL / Lighter 100 % HEALTHY, Arcus 99.4 % (first sample before the first contiguous delta).

## Unverified / TODO

* HL minimum order value is not published (REST / docs): `$10` kept as working value — `TODO: VERIFY_FROM_DOCS`.
* Lighter `multiplier` meaning (all 1) — `# TODO: VERIFY_FROM_DOCS`; registry requires multiplier == 1.
* Stablecoin peg source (USDG / USDC quote feed) — the risk engine takes `StablecoinPegState` from the caller.
* Arcus books on ONE socket for all markets (Sprint 2 used one per market): clean in the 181 s smoke, longer runs TBD.
* Latency penalty coefficient, slippage per trade and risk limits are placeholders until calibrated.
