# Sprint 5C3: Lighter account fields, collateral naming, order status, TIF (2026-12-02)

Times are Asia/Kuala_Lumpur (UTC+8). Sources: official OpenAPI extract
`lighter_openapi_account_orders_extract_20261202.txt`, official
docs.lighter.xyz (signing-transactions, robinhood-chain/overview, api/orders/trades),
pinned lighter-go `c2986f02`, and a public unauthenticated GET of
`https://api.rh-testnet.lighter.xyz/api/v1/account?by=index&value=244`
(200; `/account` is a public read). Sanitized fixture:
`tests/fixtures/lighter_rh_testnet_account_244_sanitized.json`.

## Official DetailedAccount field names (verified)

From OpenAPI `DetailedAccount` (required includes these) and the live body:

| Field | Type | Live RH testnet example (account 244, sanitized) |
| - | - | - |
| `collateral` | string | `"500.000000"` — perp margin **total** |
| `available_balance` | string | `"500.000000"` — perp margin **available** |
| `total_asset_value` | string | `"500"` |
| `cross_asset_value` | string | `"500"` |
| `cancel_all_time` | int64 | live was a Unix-ms deadline (DMS armed); fixture zeros it |
| `positions[]` | AccountPosition | `market_id`, `symbol`, `sign`, `position`, `avg_entry_price`, `position_value`, `unrealized_pnl`, `realized_pnl`, `allocated_margin`, … |
| `assets[]` | AccountAsset | `symbol`, `asset_id`, `balance`, `locked_balance`, `margin_mode`, `margin_balance`, `multiplier` |

Live `assets[]` on this RH testnet account: ETH, **USDG** (spot `balance` `"0.000000"`, `margin_mode` `"enabled"`, `margin_balance` `"500.000000"`), rhNVDA, rhGOOGL, rhSPY, rhQQQ. There is **no** `USDC` row in `assets[]`. The perp margin lives at the top-level `collateral` / `available_balance`, not in `assets[].balance`.

## Collateral naming decision

- Repo convention (`registry.VENUE_COLLATERAL[LIGHTER]`, OMS / risk / peg): Lighter settlement is **`USDC`**. Arcus is `USDG`. `QUOTE_EQUIVALENT` and the depeg breaker are built around that pair.
- Official Lighter **RH** (docs.lighter.xyz robinhood-chain/overview): main collateral is **USDG** (6 decimals), not USDC (USDC is Lighter mainnet / classic).
- Naming the parsed perp-margin row `USDG` would **collide** with the `assets[]` USDG *spot* row (`balance` 0). Parent instruction: do not collide with `assets[]` symbols like USDG.
- Decision: always emit a first-class balance row from top-level `collateral` (total) and `available_balance` (available), labelled **`USDC`** so it matches `VENUE_COLLATERAL[LIGHTER]` and does not overwrite the USDG spot asset. If `assets[]` already contains a `USDC` row, that spot row is skipped (top-level perp margin wins). Other `assets[]` rows (ETH, USDG, rh*) are kept with `total=balance`, `available=balance-locked_balance`. `margin_balance` is **not** treated as spot total.
- RH official settlement being USDG is documented here; we do not retarget the peg map to USDG in this sprint (that would make Arcus–Lighter a same-collateral pair and disable the USDG/USDC depeg check). Operators should know the RH token is USDG even though the risk key is `USDC`.

## Official Order.status enum (scheduled cancel-all)

From `sprint5c_doc_conclusions_20261202.md` / OpenAPI `Order.status`:

`in-progress`, `pending`, `open` → OMS ACKED (or PARTIALLY_FILLED if filled_qty > 0).

`filled` → FILLED.

`canceled`, `canceled-post-only`, `canceled-reduce-only`, `canceled-position-not-allowed`,
`canceled-margin-not-allowed`, `canceled-too-much-slippage`, `canceled-not-enough-liquidity`,
`canceled-self-trade`, `canceled-oco`, `canceled-child`, `canceled-liquidation`,
`canceled-invalid-balance` → CANCELED.

`canceled-expired` → EXPIRED.

There is **no** dedicated official value such as `canceled-scheduled-cancel-all` or `canceled-dms`.
A venue-side dead-man's-switch / TxType 16 cancel-all is expected to show as `canceled` (or another
`canceled-*` except `canceled-expired`) on `accountInactiveOrders`. `--test-dms-kill` asserts the
mapped OMS status is `CANCELED` and `filled_qty == 0`.

Arcus official lifecycle names: `OPEN`, `FILLED`, `CANCELED` (also accept `CANCELLED`).
`exec_arcus` already maps `OPEN` → ACKED and `CANCELED`/`CANCELLED` → CANCELED.

## Lighter IOC / reduce_only encodings (lighter-go c2986f02)

`types/txtypes/constants.go`: `ImmediateOrCancel = 0`, `GoodTillTime = 1`, `PostOnly = 2`.
`create_order.go` Validate: `ReduceOnly` must be `0` or `1`; IOC requires `OrderExpiry == NilOrderExpiry` (0).
`exec_lighter` already wires `TIF_WIRE[IOC]=0` and `reduce_only=1 if request.reduce_only else 0`.

## Arcus IOC / reduce-only (existing docs + exec_arcus)

Wire payload `t`: GTT=0, FOK=1, **IOC=2**, ALO/POST_ONLY=3. REST `timeInForce` is `"IOC"`.
Reduce-only: wire `r` is `1` or `0`; REST body sets `reduceOnly: true` only when requested.
`goodTilTime` is required for every TIF (expiry still sent on IOC).

## Trades / fee scale

Official `GET /api/v1/trades` (`docs.lighter.xyz/api/orders/trades.md`): **auth is required**
for master and sub-accounts. Query: `account_index`, optional `market_id`, required `sort_by`
(`block_height`|`timestamp`|`trade_id`), optional `limit`. Schema `Trade.taker_fee` / `maker_fee`
are official **int32**; unit/scale is still not in the extract
(`# TODO: VERIFY_FROM_DOCS`). Phase 3 prints sanitized raw fields plus candidate divisors;
we do **not** hardcode a scale into `parse_trades` (`fee_usd` stays 0). Fallback if trades
fails: `GET /api/v1/accountInactiveOrders` (auth; official Order fields, not `taker_fee`).

## DMS disarm after --test-dms-kill

After the kill assertions (and in `finally` with fallback `cancel_order`), the smoke path
calls `set_dead_man_switch(None)` on each venue (Arcus/HL abort the schedule; Lighter TxType 16
TIF=2 abort). Leaving an armed deadline would cancel later Phase 3 / later-session orders.
