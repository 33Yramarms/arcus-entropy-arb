# trader_core — multi-venue core (Arcus × Entropy/Hyperliquid × Lighter)

Independent package next to `phase0_probe/` (which is untouched). **No live order path by construction**: no keys,
no venue transaction code, no signing libraries. Since Sprint 4B there is an OMS + coordinator, but it talks to an
abstract `ExchangeGateway` whose ONLY implementation is the deterministic `PaperExchange` (static guard). All money / price / size / fee / slippage values are `decimal.Decimal`;
system time is read only by `clock.SystemClock` (`time.time_ns`).

**Sans-I/O boundary (static guard `tests/test_static_guard.py`)**: `adapters/` are pure synchronous state machines fed
with already-decoded frames; `models`, `registry`, `registry_sync`, `evaluator`, `risk`, `hl_format`, `presets`,
`aggregator` never import a network library. Since Sprint 4A the ONLY module that opens sockets is
`live_transport.py` (websockets + aiohttp, public endpoints only).

```
cd trader_core && uv sync && uv run pytest -q && uv run pyflakes src tests scripts
uv run python scripts/sync_registry.py                 # startup spec check vs live REST (exit 1 on CRITICAL)
uv run python scripts/smoke_live_adapters.py           # 180 s live read-only smoke, NVDA,BTC,SNDK
uv run python scripts/run_paper_replay.py --sqlite reports/<smoke dir>/smoke.sqlite \
    --preset green-poke-1 --lighter-tier premium --modes all --policy low-wear   # OFFLINE paper replay (SIMULATED)
uv run python scripts/run_paper_replay.py --synthetic --duration-s 600            # synthetic L2, no data needed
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
| `oms.py` | **Sprint 4B** — `OrderManager`: 10 persisted states + transient `PENDING_RESERVE`, legal transition table, write-ahead `RESERVED` before any send, `SUBMITTING` durable before the gateway call, deterministic `client_order_id`, Lighter `client_order_index` (≤ 2^48−1) + nonce allocators, idempotent fills on `(venue, trade_id)`, ack / cancel timeouts → `UNKNOWN_RECONCILING` → query-first reconcile, `recover_from_store()`; refuses any order without a fresh approved `RiskDecision` |
| `oms_store.py` | **Sprint 4B** — `SqliteOmsStore` (separate DB): WAL, `synchronous=FULL`, `busy_timeout ≤ 2000`, `BEGIN IMMEDIATE` + explicit `ROLLBACK` → `PersistError` (caller refuses to send), `schema_version`, `quick_check` |
| `positions.py` | **Sprint 4B** — average-cost `PositionBook` from de-duplicated fills (realised PnL and fees kept apart), exposures → `PortfolioState` |
| `coordinator.py` | **Sprint 4B** — `PairCoordinator`: `RiskEngine.evaluate` before every open, `evaluate_risk_reducing` for hedge / repair / flatten / close; flows `DUAL_IOC` (+ repair) and `MAKER_TAKER` (post-only primary, IOC hedge per confirmed fill, maker timeout cancel, hedge slippage bound); never-over-hedge invariant; one-leg failure → emergency flatten + pair pause, KillSwitch on flatten failure / repeated failures |
| `paper_exchange.py` | **Sprint 4B** — deterministic paper venues (FakeClock): latency, Lighter tier speed bumps + per-key FIFO, async ACK / fills via `poll`, venue rules (HL / Lighter no FOK, HL 5-sig-fig prices, Lighter `orderExpiry` / nonce / client order index, Arcus `goodTilTime`), partial fills, post-only crossing, fault injection |
| `replay.py` | **Sprint 4B** — pure replay pieces: `ReplayAdapter` (feeds reconstructed books through the real aggregator), L1-anchored ladder from 4A summaries, synthetic L2, `ReplayMetrics` + disclaimer |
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

## Sprint 4B execution model (PAPER ONLY)

* Evaluator execution modes per pair: `DUAL_TAKER` (Sprint 3B/4A model, default), `MAKER_A_TAKER_B`,
  `MAKER_B_TAKER_A` (A/B = canonical pair legs). Maker leg prices at its own touch and pays the maker fee +
  `maker_adverse_bps_per_trade` (placeholder 0.5); the latency penalty counts only the 2 hedge taker trades:
  `2 × (maker network ms + taker speed bump + taker network ms)`. Per-venue `maker_fee_bps` / `taker_fee_bps` /
  `latency_bps_per_ms_by_venue` overrides (measured values) fall back to the registry fee tier.
* HL STALE = connection freshness: every `activeAssetCtx` frame (≈1 Hz) and pong re-proves all HL books; an idle book
  never goes STALE while the connection is alive (> 2 s silence → STALE, > 15 s → UNHEALTHY).
* Paper replay reports separate `theoretical_*` (evaluator at decision time) from `simulated_*` (paper fills) and
  always carry the disclaimer: **simulated results are not live PnL and not expected profit.** 4A smoke DBs store
  only L1 + total depth per ~5 s, so the replay rebuilds an L1-anchored synthetic ladder (depth × haircut 0.1) and
  holds each sample until the next.

## Sprint 5A — live-book paper, feed hardening, testnet safety base (still ZERO keys / ZERO orders)

* `scripts/run_live_paper.py`: live read-only WS → Aggregator → Evaluator → RiskEngine → Coordinator → OMS →
  PaperExchange matching against the CURRENT live L2 books (engine: `src/trader_core/live_paper.py`, pure). Output =
  the 4B files (`paper_report.md/.json`, `orders.jsonl`, `coordinator_events.jsonl`, `paper_oms.sqlite`), labelled
  **LIVE-BOOK PAPER / SIMULATED**; `theoretical_*` vs `simulated_*` kept separate; extra `live_book_stats`
  (partial-fill rate, maker timeout-cancel rate, Lighter cancel-race counts). `--record-frames` + `--from-recording`
  replay a session offline (FakeClock). Smoke: `reports/live_paper_us_box_100s_smoke/` (US box, 100 s, after US RTH).
* MAX_CONSECUTIVE_LOSSES is judged by the RiskEngine on NET realised PnL after explicit fees (`RoundTripResult`).
* Peg feed: Kraken public `Ticker` (USDCUSD / USDTZUSD / USDGUSD, mid of best bid/ask, 30 s) → `PegFeed` (pure) →
  RiskEngine `max_stablecoin_depeg_bps`; failure → DEGRADED + WARNING, last good snapshot ages out (fail closed).
* HL: 60 s REST `l2Book` reconciliation of the top 10 levels, time-aligned to the diff stream; mismatch →
  invalidate + unsubscribe/subscribe of that coin. Arcus: integrity failures rebuild ONE market
  (unsubscribe → subscribe); full reconnect only after > 3 rebuilds of a market (or > 8 on the connection) in 60 s.
* `exec_base.py`: async `ExecutionAdapter` Protocol (no implementation), error taxonomy, `EnvironmentGuard`
  (testnet only; mainnet hosts / chain 304 / 466324 hard-denied), log `RedactingFilter`.
* `dead_man_switch.py`: `DeadManSwitchManager` (20 s refresh, 60 s window, 2 consecutive failures → RiskEngine
  `VENUE_OPENS_BLOCKED` for that venue, risk-reducing orders still allowed; Lighter needs its own `dms_key_slot`).

## Unverified / TODO

* HL minimum order value is not published (REST / docs): `$10` kept as working value — `TODO: VERIFY_FROM_DOCS`.
* Lighter `multiplier` meaning (all 1) — `# TODO: VERIFY_FROM_DOCS`; registry requires multiplier == 1.
* Stablecoin peg source: Kraken public Ticker (Sprint 5A); a single reference venue — second source TBD.
* Sprint 5A: HL REST `time` vs WsL2Diff `t` on one clock; Arcus 10 s per-market silence threshold; Lighter scheduled
  cancel-all parameters / bounds and whether the DMS key must be non-whitelisted; HL schedule-cancel time unit;
  per-venue rate-limit codes — all `TODO: VERIFY_FROM_DOCS` / [待实测确认].
* Arcus books on ONE socket for all markets (Sprint 2 used one per market): clean in the 181 s smoke, longer runs TBD.
* Latency penalty coefficient, slippage per trade and risk limits are placeholders until calibrated.
* Sprint 4B: Arcus `goodTilTime` "≥ 1 month" modelled as 30 days; Lighter GTT taker bump assumed = taker bump; min
  notional not enforced for reduce-only orders; Arcus `clientId` charset; maker adverse-selection 0.5 bps placeholder;
  paper engine has no queue model and does not deplete the book — all `TODO: VERIFY_FROM_DOCS` / calibration.


## Sprint 5B (testnet execution)

Branch work: shared `DecisionLoop`, low-wear wear-budget breakers, `close_mode=maker_first`,
and three **testnet-only** execution adapters (`exec_arcus.py`, `exec_hyperliquid.py`, `exec_lighter.py`).

* EnvironmentGuard hard-denies mainnet hosts and Lighter chain 304 / 466324. It applies to
  **execution / authenticated** paths. The 5A live-paper runner still uses public **mainnet**
  market-data websockets (read-only); putting the guard on `live_transport` would break green-poke-1 paper.
* Credentials: copy `.env.example` to `.env` (gitignored). Never commit secrets.
* Lighter official signer is a C shared library / WASM from lighter-go and is **not bundled**.
  Inject a `LighterSigner`. The static guard's no-`.so` / no-`ctypes` / no-`cffi` rule stays.
* Smoke (offline):

      set -a && source .env && set +a   # optional; --dry-run-sign can synthesize throwaway keys
      uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --dry-run-sign
      uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --dry-run-sign --test-dms-kill

  `--test-dms-kill` wait is **derived from each venue's configured window + 5 s**, not a hard 65 s.
  Lighter's official minimum lead is 5 minutes (default window 360 s → wait 365 s).

## Sprint 5C (Lighter RH Testnet + REST queries + local Go signer)

Default Lighter execution profile is official **RH Testnet**:

* REST `https://api.rh-testnet.lighter.xyz` (prefix `/api/v1/`)
* WS `wss://api.rh-testnet.lighter.xyz/stream`
* L2 chain id `300`

Classic testnet (`api.testnet.lighter.xyz`, also chain 300) is still documented and kept as the
`lighter_testnet` profile. Do not mix RH and classic URLs; EnvironmentGuard binds
`(base_url, ws_url, chain_id)` as one deployment profile. Mainnet deny includes
`api.rh.lighter.xyz` and `wss://api.rh.lighter.xyz/stream` (plus the existing
`mainnet.zklighter.elliot.ai` / chain 304 / 466324).

Usable API key indexes: **4–156 or 158–254** (reserved 0–3, 157, 255). `.env.example` defaults
are `LIGHTER_TESTNET_API_KEY_INDEX=4` and `LIGHTER_TESTNET_DMS_KEY_INDEX=5`.

`query_order` / `query_positions` / `query_balances` use official
`GET /api/v1/account`, `accountActiveOrders`, `accountInactiveOrders` (and `nextNonce`).
Parsers live in Sans-I/O `lighter_rest.py`.

### green-poke-1: build and run the local Go signer

The official signer is **not** bundled as a C shared library. On the operator host, build
`tools/lighter_signer_go` from official open-source `lighter-go` (pinned in that module's
`go.mod`; Apache-2.0; do not use retracted `v1.0.1`). The process listens only on
`127.0.0.1` or a Unix socket and is locked to chain id `300`.

```bash
# 1. Install a Go toolchain (>= 1.26; 1.27 is fine) if needed:
#    https://go.dev/dl/  or: sudo snap install go --classic
go version

# 2. From the repo root (never commit the resulting binary):
cd tools/lighter_signer_go
go test ./...
go vet ./...
go build -o /tmp/lighter-signer .

# 3a. Single-key mode (one registered, NON-WHITELISTED key — official 71003 precondition).
#     Omit LIGHTER_SIGNER_DMS_SK and LIGHTER_SIGNER_DMS_KEY_INDEX (or set the index
#     equal to the trade index). /health reports "singleKeyMode": true.
#     Keys from the environment only; never log them. Index must be outside 0-3 / 157 / 255.
#     Copy trader_core/.env.example to trader_core/.env and fill real testnet secrets locally.
set -a && source ../../trader_core/.env && set +a
export LIGHTER_SIGNER_API_SK="$LIGHTER_TESTNET_API_SK"
export LIGHTER_SIGNER_API_KEY_INDEX="${LIGHTER_TESTNET_API_KEY_INDEX:-4}"
unset LIGHTER_SIGNER_DMS_SK LIGHTER_TESTNET_DMS_SK
unset LIGHTER_SIGNER_DMS_KEY_INDEX LIGHTER_TESTNET_DMS_KEY_INDEX
export LIGHTER_SIGNER_ACCOUNT_INDEX="$LIGHTER_TESTNET_ACCOUNT_INDEX"
export LIGHTER_SIGNER_CHAIN_ID=300          # optional; anything but 300 (incl. 304 / 466324) is refused
export LIGHTER_SIGNER_LISTEN=127.0.0.1:18080
/tmp/lighter-signer
# curl -s http://127.0.0.1:18080/health
#   -> {"ok":true,"chainId":300,"dmsKeyIndex":4,"singleKeyMode":true,"tradeKeyIndex":4}

# 3b. Dual-slot mode (trade index 4 + a distinct NON-WHITELISTED DMS index 5):
# export LIGHTER_SIGNER_DMS_SK="$LIGHTER_TESTNET_DMS_SK"
# export LIGHTER_SIGNER_DMS_KEY_INDEX="${LIGHTER_TESTNET_DMS_KEY_INDEX:-5}"
# /tmp/lighter-signer

# Unix socket alternative:
#   export LIGHTER_SIGNER_LISTEN=unix:///tmp/lighter-signer.sock
#   /tmp/lighter-signer
#   export LIGHTER_SIGNER_URL=unix:///tmp/lighter-signer.sock

# 4. Point the Python adapter at the loopback server (in the same .env or the shell):
export LIGHTER_SIGNER_URL=http://127.0.0.1:18080
```

In single-key mode the trade slot also signs create, cancel, cancel-all, and auth.
The one key must not be market-whitelisted or official 71003 will reject TxType 16.
In dual-slot mode requests are routed by `api_key_index`: TxType 16 is hard-refused
on the trade slot; create/cancel order is hard-refused on the DMS slot. `CreateAuthToken`
may be minted on either loaded slot (the official token is bound to that API key index);
when the request omits `api_key_index` the trade slot is the default. The smoke path
uses `LIGHTER_TESTNET_API_KEY_INDEX` for phases 1/2/3 and `LIGHTER_TESTNET_DMS_KEY_INDEX`
(defaulting to the trade index when unset) for `--test-dms-kill` / scheduleCancel, via
`LocalHttpLighterSigner` when `LIGHTER_SIGNER_URL` is set.

### Smoke on green-poke-1

```bash
cd trader_core
uv sync
# optional: set -a && source .env && set +a

# Offline (bundled sanitized RH orderBookDetails fixture; zero sockets; market_id 4096 for BTC):
uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --dry-run-sign
uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --dry-run-sign --test-dms-kill

# Dry-run signatures but pull *public* TESTNET books (no keys, no orders).
# Arcus mid comes from the official public WS first-frame baseline (or GET /v1/bbo/{market}).
uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --dry-run-sign --fetch-public-books
# Optional Hyperliquid public mid (testnet allMids) in the same dry-run:
uv run python scripts/run_testnet_smoke.py --venues arcus,lighter,hyperliquid --symbol BTC --q-usd 20 --dry-run-sign --fetch-public-books

# LIVE (operator only). Start the Go signer first (single-key or dual-slot) and export LIGHTER_SIGNER_URL.
# Phase 2/3 far prices are tick-aligned (buy floor / sell ceil) from each venue's TESTNET book
# (Lighter RH orderBookOrders; Arcus WS baseline or official BBO; Hyperliquid testnet allMids).
# Never a mainnet fallback.
uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase 1
uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase 2
uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase 2 --test-dms-kill
uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase 3
uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase all --test-dms-kill
```

`--test-dms-kill` is a real venue-side auto-cancel E2E (far post-only, no immediate cancel; arm once;
staged wait of **window + 5 s** — Arcus/HL 65 s then Lighter 365 s; assert `CANCELED` and `filled_qty == 0`;
fallback `cancel_order` and `set_dead_man_switch(None)` in `finally`). `--phase 3` is a real per-venue
`$20` IOC open / reduce-only IOC close (50 bps protective limit, tick/lot aligned) with OMS updates,
flat-position asserts, a safety flatten if anything remains, and a sanitized Lighter fee-field print
(no hardcoded fee scale). `--dry-run-sign` does not load `.env`, does not sleep, and does not send a live order.
