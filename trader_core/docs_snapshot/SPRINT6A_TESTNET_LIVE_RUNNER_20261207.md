# Sprint 6A — Arcus + Lighter RH testnet live runner (evidence + design)

Public, unauthenticated reads only (no account address, no key). Fetched 2026-12-02 20:25 UTC
(2026-12-03 05:25 Asia/Tokyo) from the box.

## Lighter RH testnet `GET https://api.rh-testnet.lighter.xyz/api/v1/orderBookDetails?market_id=4096`

Response keys: `code`, `order_book_details[]`, `spot_order_book_details[]` (empty). BTC perp row (fields the
registry reads in **bold**; values are public market metadata):

| field | value | used by |
|---|---|---|
| **symbol** | `BTC` | `parse_lighter_specs` key |
| **market_id** | `4096` | registry `market_id`; runner asserts == 4096 (never mainnet `1`) |
| **market_type** | `perp` | filter |
| **status** | `active` | filter |
| **is_frozen** | `false` | filter |
| **price_decimals** / supported_price_decimals | `1` / `1` | tick 0.1 |
| **size_decimals** / supported_size_decimals | `5` / `5` | lot 0.00001 |
| **min_base_amount** | `0.00020` | extra min base |
| **min_quote_amount** | `10.000000` | min notional |
| **multiplier** | `1.000000000000000000` | |
| taker_fee / maker_fee | `0.0000` / `0.0000` | fee rate string (trades use the 1e-6 scale, see 5C5) |
| mark_price / index_price | decimal strings | smoke mid fallback |
| supported_quote_decimals, quote_multiplier, order_quote_limit, liquidation_fee, margin fractions, open_interest*, daily_*, market_config{…}, funding_* | present | not used |

`last_trade_price` and the `daily_*` numbers are JSON numbers (not strings); they are not read
(`test_no_last_trade_price_inputs`).

## Arcus testnet `GET https://api.testnet.arcus.xyz/v1/markets?market=BTC-USD`

`marketDisplayName=BTC-USD`, `marketId=1`, `status=ONLINE`, `tickSize=0.1`, `stepSize=0.00000001`,
`minOrderSize=0.0001`, `minOrderNotional=5`, `effectiveTakerFeePpm=450`, `effectiveMakerFeePpm=150`
(fields already covered by `arcus_get_markets_20261202.md`).

## Arcus `GET /v1/fills` (official docs.arcus.xyz `api-reference/public/get-fills.md`, openapi-2026.12.01)

* "No authentication header is required." Required query `address`; optional `accountIndex` (0–9), `market`
  (display name or id), `role` (MAKER/TAKER), `side` (BUY/SELL), `limit` (1–1000, default = max = 1000, silently
  clamped), `from` / `to` (epoch **microseconds** on `createdAt`, min 1e14, inclusive; default window 30 days).
* `GetFillsResponse` = `{fills: fill[], total}`. Unified `fill` schema **required**: `tradeId`, `orderId`,
  `marketDisplayName`, `marketId`, `side`, `originalSize`, `size`, `price`, `fee`, `role`, `createdAt`.
  Optional: `address`, `accountIndex`, `closedPnl`, `positionEffect`, `sequenceNumber`, and — **streaming only** —
  `clientId`, `remainingSize`.
* `parse_arcus_fills` reads only `tradeId`, `orderId`, `size`, `price`, `fee`, `role`, `createdAt`; REST fills
  have no `clientId`, so the session maps `orderId` (learned from `query_order`) back to the OMS id.

## Market-data endpoints (guarded)

* Arcus: `wss://api.testnet.arcus.xyz/v1/ws` (`l2OrderbookUpdates` via `ArcusAdapter`).
* Lighter RH: `wss://api.rh-testnet.lighter.xyz/stream?readonly=true` (the documented read-only stream, same
  pattern as the mainnet paper transport); `LighterAdapter({4096: "BTC"})` subscribes `order_book/4096`.
* Both go through `EnvironmentGuard("testnet").check_endpoint`; Lighter chain id via `check_chain_id(300)`
  (304 / 466324 refused).

## Box shadow smoke (public only, no keys, no orders, no DMS)

`run_testnet_live.py --shadow --duration-s 20`: Arcus 495 frames, Lighter 77 frames, 1 approved low-wear open
logged as 2 intended IOC orders (Arcus BUY / Lighter SELL 0.00043 BTC), `venue_orders_submitted=0`,
flatten not needed (verified from OMS), exit 0.

## Open TODOs

* `# TODO: VERIFY_FROM_DOCS` Lighter `AccountPosition.sign` convention (unchanged from 5C3).
* Lighter REST rate limits for the reconcile cadence (default `--reconcile-ms 3000`, ~3 GETs per open order).
* Arcus private WS `orders` / `userFills` are not connected; fills come from REST `/v1/fills`.
