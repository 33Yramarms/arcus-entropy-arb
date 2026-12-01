# Sprint 5C2 — Arcus Testnet public mid / specs (verified 2026-12-02)

Fetched this turn from official docs (`https://docs.arcus.xyz`, raw markdown) and
**public unauthenticated** Testnet endpoints. Times below are Asia/Kuala_Lumpur
(UTC+8). Box UTC of the live GET was 2026-12-01 21:50, which is 2026-12-02 05:50
in Asia/Kuala_Lumpur.

## Verified (official docs + live HTTP 200 / WS first frame on testnet)

Hosts (already in `arcus_hosts_and_auth_20261202.md`):

- REST: `https://api.testnet.arcus.xyz`
- WS: `wss://api.testnet.arcus.xyz/v1/ws`
- Mainnet `api.arcus.xyz` is never used as a book or mid source.

### REST — official paths (docs + live 200)

| Method | Official path | Status on api.testnet.arcus.xyz |
| - | - | - |
| GET | `/v1/markets` and `/v1/markets?market=BTC-USD` | 200 |
| GET | `/v1/bbo/{market}` e.g. `/v1/bbo/BTC-USD` | 200 |
| GET | `/v1/l2OrderBook/{market}?nLevels=` e.g. `/v1/l2OrderBook/BTC-USD?nLevels=5` | 200 |
| GET | `/v1/prices` | 200 (oracle/mark only; **not** used as book mid) |

Snapshots in this directory:

- `arcus_get_markets_20261202.md`
- `arcus_get_bbo_20261202.md`
- `arcus_get_l2OrderBook_20261202.md`
- `arcus_websocket_20261202.md`
- `arcus_ws_l2OrderbookUpdates_20261202.md`
- `arcus_testnet_markets_full_20261202.json` (full `/v1/markets` body)
- `arcus_testnet_bbo_BTC-USD_20261202.json`
- `arcus_testnet_ws_l2OrderbookUpdates_BTC-USD_first_frame_20261202.json`

### BTC-USD fields actually present on `/v1/markets` (used for specs)

Verified live values (strings unless noted):

- `marketDisplayName` = `"BTC-USD"`
- `marketId` = `1` (integer)
- `status` = `"ONLINE"`
- `baseAsset` = `"BTC"`, `quoteAsset` = `"USD"`
- `tickSize` = `"0.1"`
- `stepSize` = `"0.00000001"`  (lot / size step)
- `minOrderNotional` = `"5"`
- `minOrderSize` = `"0.0001"`
- `maxOrderSize` = `"10000"`
- `type` = `"PERPETUAL"`, `category` = `"CRYPTO"`
- also present (parsed into `LiveSpec.extra` when useful, not used as mid):
  `tickTiers`, fee ppm fields, `fullAssetName`

Also present on the live body and **not used as a mid or as a src book input**:
`oraclePrice`, `markPrice`, and a last-trade tape field. Mid is always
`(best bid + best ask) / 2` from the official BBO or the L2 / WS baseline book.

### Official BBO field names (GET `/v1/bbo/BTC-USD`)

- `bestBid.price`, `bestBid.size` (strings; `bestBid` may be null)
- `bestAsk.price`, `bestAsk.size` (strings; `bestAsk` may be null)
- `lastSequenceId`, `globalSequenceId`, `timestamp` (epoch microseconds)

Live sample this turn (wide testnet book, not a bug in the client):
`bestBid.price="60460.5"`, `bestAsk.price="61152.6"`.

### Official L2 snapshot field names (GET `/v1/l2OrderBook/{market}`)

- `bids` / `asks`: arrays of `[price, size]` **strings**
- `lastSequenceId`, `globalSequenceId`, `timestamp`

Top of book matched the BBO on the same fetch.

### Official public WS (no auth) — first-frame baseline

Subscribe (docs `l2Orderbook` / `l2OrderbookUpdates`):

```json
{"type":"subscribe","channel":"l2OrderbookUpdates","id":"BTC-USD","nLevels":5}
```

Verified this turn on `wss://api.testnet.arcus.xyz/v1/ws`:

1. `{"type":"connected","connection_id":...}`
2. `{"type":"subscribed","channel":"l2OrderbookUpdates","id":"BTC-USD","contents":{...}}`

`contents` has the same shape as the REST L2 snapshot (`bids`, `asks`,
`lastSequenceId`, `globalSequenceId`, `timestamp`). That first `subscribed`
frame is the official baseline book. Mid = `(bids[0][0] + asks[0][0]) / 2`.

Smoke `--fetch-public-books` and live phases 2/3 use this WS baseline first,
and fall back to official `GET /v1/bbo/{market}` if the WS handshake fails.
Both are Testnet-only (EnvironmentGuard). There is **no mainnet fallback**.

## Confirmed 404s — not official paths (do not invent or silently use)

These were tried on green-poke-1 / this box and returned HTTP 404
`{"error":"Not found"}`. They are **not** the documented public book paths:

- `GET /v1/orderbook`
- `GET /v1/markets/BTC-USD/orderbook`
- `GET /v1/markets/BTC-USD` (no query string; the official filter is
  `GET /v1/markets?market=BTC-USD`)

## Unverified / out of scope

- Authenticated / private REST and any order/cancel path (not called from this box).
- Whether a thinner BBO appears later in the testnet day (the wide spread above
  is a real public book snapshot, used as-is).
- `GET /v1/prices` oracle/mark are documented but are not the book mid.

## Offline fixtures

Sanitized copies (spec + BBO/WS shape only; tape fields omitted) live in
`trader_core/tests/fixtures/arcus_testnet_*_sanitized.json` for `--dry-run-sign`
without `--fetch-public-books`.
