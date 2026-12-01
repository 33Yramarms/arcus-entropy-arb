# Sprint 5C — official-doc verification conclusions

Fetched 2026-12-02 (box-local / Asia/Kuala_Lumpur). Official pages were saved alongside this note.
Public unauthenticated GET: `https://api.rh-testnet.lighter.xyz/api/v1/orderBookDetails` (and a
shape-check GET of `/api/v1/orderBookOrders`). No authenticated request and no order was sent.

## Sources

| Snapshot / extract | Official source |
| --- | --- |
| `lighter_rh_overview_20261202.md` | https://docs.lighter.xyz/developers/robinhood-chain/overview.md |
| `lighter_environments_rh_20261202.md` | https://docs.lighter.xyz/developers/getting-started/environments.md |
| `lighter_api_keys_rh_20261202.md` | https://docs.lighter.xyz/developers/integration-guides/api-keys.md |
| `lighter_account_data_20261202.md` | https://docs.lighter.xyz/developers/integration-guides/account-data.md |
| `lighter_openapi_account_orders_extract_20261202.txt` | Official OpenAPI bundled in elliottech/lighter-python `openapi.json` at commit `daf237b7e181b600c2a5fc2743c3a14731b5f2d9` (2026-11-24 UTC), paths `/api/v1/account`, `accountActiveOrders`, `accountInactiveOrders`, `trades`, `orderBookDetails` and schemas `DetailedAccount`, `AccountPosition`, `AccountAsset`, `Order`, `Trade` |
| Auth-token rules | same api-keys page, section "Authentication" / "Read-only Authentication" |
| Index 255 meaning | OpenAPI `GET /api/v1/apikeys`: "Set `api_key_index` to 255 to retrieve all api keys" |
| lighter-go pin | https://github.com/elliottech/lighter-go commit `c2986f02a14e0689461655e5686ca911c7854ea2` (main as of this snapshot); license Apache-2.0; `go.mod` retracts `v1.0.1` (weak API keys) |

## Verified

### Endpoints and chain IDs

Official environments + Robinhood Chain overview still list **both** testnets. We did **not** drop
the classic testnet profile. Default for this sprint is RH testnet.

| Profile | REST | WS | Chain ID | Status in official docs |
| --- | --- | --- | --- | --- |
| Lighter RH Testnet (NEW DEFAULT) | `https://api.rh-testnet.lighter.xyz` | `wss://api.rh-testnet.lighter.xyz/stream` | 300 | Documented. Matches the user-specified hosts exactly (prefix `/api/v1/`). |
| Lighter classic Testnet (kept) | `https://api.testnet.lighter.xyz` | `wss://api.testnet.lighter.xyz/stream` | 300 | Still documented (signup is reported paused; docs were not withdrawn). |
| Lighter mainnet | `https://mainnet.zklighter.elliot.ai` | (same host family) | 304 | Denied (already in 5A/5B). |
| Lighter on Robinhood Chain mainnet | `https://api.rh.lighter.xyz` | `wss://api.rh.lighter.xyz/stream` | 466324 | Denied. Host `api.rh.lighter.xyz` was already on the 5A/5B deny list; Sprint 5C makes the WSS URL explicit in comments and tests. `is_mainnet_host` matches the host of that WSS URL. |

Chain ID **300 is shared** by classic testnet and RH testnet. Official docs and the Python SDK
`EndpointProfile` bind `(url, chain_id)` together. EnvironmentGuard therefore requires a named
deployment profile and refuses a mixed pair (RH REST + classic WS) that would be indistinguishable
by chain id 300 alone.

User-specified RH testnet hosts / chain 300 match official docs. No silent rewrite.

### API key indexes (decode of “拒绝保留索引 0–3157255”)

The user text means reserved indexes **0–3**, **157**, and **255**; allowed **4–156** and **158–254**.
This is confirmed by official docs:

* api-keys.md: an account has indexes 0–254; **0–3 are reserved** for Lighter web/mobile; use **4–254**
  on classic Lighter.
* Robinhood Chain overview: **on Robinhood Chain, 157 is also reserved**; usable indexes are
  **4–156 or 158–254**.
* OpenAPI `GET /api/v1/apikeys`: **255** is the special “return all keys” query value, not a
  usable signing key.

Default deployment is RH testnet, so the adapter applies the RH-inclusive reserved set (including
157 and 255) on every Lighter profile. Classic (non-RH) testnet would officially still allow 157;
we refuse it anyway and record that nuance here.

`.env.example` defaults are 4 (order key) and 5 (DMS key).

### REST query paths (replace 5B TODOs)

From official account-data.md + OpenAPI (not fabricated):

* `GET /api/v1/account?by=index&value=<account_index>` — **public** snapshot. `DetailedAccounts.accounts[]`
  has `available_balance` and `collateral` (strings), `positions[]` (`AccountPosition`: `market_id`,
  `symbol`, `sign`, `position`, `avg_entry_price`, …) and `assets[]` (`AccountAsset`: `symbol`,
  `balance`, `locked_balance`, …).
* `GET /api/v1/accountActiveOrders` — **Authorization required**. Query: `account_index` (required),
  `market_id` (optional, default 255 = all), `market_type` (optional). Response: `Orders`.
* `GET /api/v1/accountInactiveOrders` — **Authorization required**. Query: `account_index`, required
  `limit` (1–100), optional `market_id` / `cursor` / `between_timestamps` / `ask_filter` / `market_type`.
  Response: `Orders`.
* `GET /api/v1/trades` — Authorization **optional**. Required `sort_by` and `limit` (1–100). Optional
  `account_index`, `order_index`, `market_id`, cursor, filters. Response: `Trades`.
* `GET /api/v1/orderBookDetails` — public. Live RH testnet (2026-12-01 20:57:47 UTC /
  2026-12-02 04:57:47 Asia/Kuala_Lumpur): perp **ETH market_id 4095**, **BTC 4096**, **SOL 4097**
  (these are **not** mainnet ids 0/1/…). Official schema types `mark_price` / `index_price` as strings.
  `last_trade_price` appeared as a JSON number in the live body; we **do not** parse or use it
  (static rule: no `last_trade_price` inputs). Smoke/precision uses `market_id`, `size_decimals`,
  `price_decimals`, `min_base_amount`, `min_quote_amount`, and `mark_price`. Live book mid can also
  be taken from public `GET /api/v1/orderBookOrders` (`bids[].price` / `asks[].price` strings).
* `GET /api/v1/nextNonce?account_index=&api_key_index=` — public (no auth in OpenAPI).
* Official `Order.status` enum: `in-progress`, `pending`, `open`, `filled`, `canceled`,
  `canceled-post-only`, `canceled-reduce-only`, `canceled-position-not-allowed`,
  `canceled-margin-not-allowed`, `canceled-too-much-slippage`, `canceled-not-enough-liquidity`,
  `canceled-self-trade`, `canceled-expired`, `canceled-oco`, `canceled-child`,
  `canceled-liquidation`, `canceled-invalid-balance`.

### Auth tokens

* `CreateAuthToken` / Python `create_auth_token_with_expiry()` / Go `TxClient.GetAuthToken` /
  `types.ConstructAuthToken`.
* API-key-signed token max expiry **8 hours**. Structure:
  `{expiry_unix}:{account_index}:{api_key_index}:{signature_hex}`
  (docs also describe the preimage as `{expiry_unix}:{account_index}:{api_key_index}:{random_hex}`
  before signing; the Go implementation signs `expiry:account:apiKey` and appends the signature —
  we call official `ConstructAuthToken` rather than reimplementing).
* Private REST (accountActiveOrders, accountInactiveOrders, pnl, history) and private WS channels
  use header `Authorization: <authToken>` (account-data.md).
* Read-only `ro:` tokens (max 10 years, min 5 minutes, `read.*` only) are documented; this sprint’s
  signer exposes API-key-signed `CreateAuthToken`, not `ro:` issuance.

## Unverified / remaining `# TODO: VERIFY_FROM_DOCS`

* `AccountPosition.sign` numeric convention is not spelled out in the pages we snapshotted
  (field is official `int32`). Parser treats `qty = Decimal(sign) * Decimal(position)` with
  `sign ∈ {-1, 0, 1}`. Other `sign` values are refused rather than guessed.
* When `assets[]` is missing/empty, account-level `collateral` / `available_balance` are emitted
  as a single `VenueBalance` with `asset="collateral"` (official asset symbol is not present at
  that layer; classic docs say USDC, RH spot quotes USDG — we do not invent a token code).
* `Trade.taker_fee` / `maker_fee` are official **integers**; the unit/scale is not in the extract.
  Fill reports from trades therefore use fee `0` and record the raw integers in `reason` rather
  than guessing a scale.
* Arcus public REST path for a testnet mid/BBO (to anchor phase 2/3 far orders) was **not** in the
  snapshots used for this sprint. Live smoke fetches Lighter RH `orderBookOrders` / `mark_price`
  and official HL testnet `allMids`; Arcus mid stays TODO and must not fall back to mainnet.
* HL WS rate-limit frame schema remains the 5B unverified item (unchanged).

## User host/path vs official docs

No difference that required a silent change. RH testnet REST/WS/chain 300, RH mainnet deny hosts,
`/api/v1/account`, `accountActiveOrders`, `accountInactiveOrders`, `trades`, and `orderBookDetails`
all match official docs.
