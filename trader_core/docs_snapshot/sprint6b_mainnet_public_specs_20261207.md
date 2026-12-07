# Sprint 6B: mainnet public spec observations (2026-12-07, keyless GETs)

Read with plain unauthenticated GETs from the box. No key, header credential or order request was used.
Sanitized BTC rows are in `tests/fixtures/arcus_mainnet_markets_BTC-USD_sanitized.json` and
`tests/fixtures/lighter_mainnet_orderBookDetails_BTC_sanitized.json`.

## Arcus mainnet `GET https://api.arcus.xyz/v1/markets`
- HTTP 200, `{"markets": [...]}`, 92 rows, all `type = PERPETUAL`.
- `BTC-USD`: `marketId` 1, `status` ONLINE, `tickSize` 0.1, `stepSize` 0.00000001, `minOrderNotional` 5,
  `minOrderSize` 0.0001, `effectiveMakerFeePpm` 150, `effectiveTakerFeePpm` 450, `category` CRYPTO.
- Same field names as the testnet body that `registry_sync.parse_arcus_specs` already parses.
- WS `wss://api.arcus.xyz/v1/ws` (`l2OrderbookUpdates`) delivered a snapshot, baseline and deltas in the 20 s smoke.

## Lighter mainnet `GET https://mainnet.zklighter.elliot.ai/api/v1/orderBookDetails`
- HTTP 200, `order_book_details` (254 rows) + `spot_order_book_details` (12 rows).
- `BTC` perp: `market_id` 1 (the RH testnet id 4096 is NOT a mainnet id), `price_decimals` 1, `size_decimals` 5,
  `min_base_amount` 0.00007, `min_quote_amount` 10, `status` active.
- WS `wss://mainnet.zklighter.elliot.ai/stream?readonly=true` (`order_book/{market_id}`) delivered a snapshot in the smoke.

## Consequences in code
- `mainnet_shadow.py` takes every market id from these bodies each run and refuses a registry that disagrees,
  and refuses 4096 for Lighter BTC on mainnet. No mainnet market id is hard-coded.
- Mainnet fee fields for Lighter (`maker_fee`/`taker_fee` raw 0.0000 here) are carried as `*_raw` only;
  tier fees stay from the registry config. TODO: VERIFY_FROM_DOCS for mainnet fee semantics before any live phase.
- Chain ids: Lighter mainnet 304 (profile), RH testnet 300, RH mainnet 466324 (banned in both modes).
