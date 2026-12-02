# Official Lighter accountActiveOrders / accountInactiveOrders / Order id fields

Fetched 2026-12-02 00:43 UTC (08:43 Asia/Kuala_Lumpur) from official docs.lighter.xyz
and the already-pinned OpenAPI extract
`lighter_openapi_account_orders_extract_20261202.txt` (elliottech/lighter-python
`openapi.json` at commit `daf237b7e181b600c2a5fc2743c3a14731b5f2d9`).

Sources:

* https://docs.lighter.xyz/api/orders/accountactiveorders.md
* https://docs.lighter.xyz/api/orders/accountinactiveorders.md
* Full official markdown snapshots beside this file:
  `lighter_accountActiveOrders_official_20261202.md`,
  `lighter_accountInactiveOrders_official_20261202.md`

No authenticated request and no real account was queried from this box.

## GET /api/v1/accountActiveOrders

Official: "Get account active orders. `auth` can be generated using the SDK."

| name | in | required | schema | notes |
|---|---|---|---|---|
| `authorization` | header | **yes** | string | Auth token |
| `account_index` | query | **yes** | int64 | |
| `market_id` | query | **no** | int16, **default 255** | Official description: "If not specified, returns active orders for all markets." 255 is the documented all-markets default (same numeric value as `NilMarketIndex` / cancel-all sentinel; not a real RH market id such as BTC 4096). |
| `market_type` | query | no | enum `all`/`spot`/`perp`, default `all` | |

**`market_id` is NOT required.** The Sprint 5C conclusion already recorded this;
this re-fetch of the official page confirms it. The adapter still **passes
`market_id` when the in-memory map knows it** (narrower, and RH books are
per-market). For an unknown id it first queries the official default 255 (all
markets), then walks registered market ids if that returns no match — so a
deployment that ignored the 255 default would still be searched.

## GET /api/v1/accountInactiveOrders

Official: "Get account inactive orders. `auth` can be generated using the SDK."

| name | in | required | schema | notes |
|---|---|---|---|---|
| `authorization` | header | **yes** | string | Auth token |
| `account_index` | query | **yes** | int64 | |
| `limit` | query | **yes** | int64, **minimum 1, maximum 100** | Maximum number of records to return. |
| `market_id` | query | **no** | int16, default 255 | "Public market identifier returned by orderBooks or events." |
| `ask_filter` | query | no | int8, default -1 | -1 both, 0 bids/buys, 1 asks/sells |
| `between_timestamps` | query | no | string | inclusive start-end Unix **seconds**, hyphen-separated |
| `cursor` | query | no | string | opaque pagination cursor |
| `market_type` | query | no | enum `all`/`spot`/`perp`, default `all` | |

The adapter always sends the required `account_index` and `limit=100` (official
maximum, already `INACTIVE_ORDERS_LIMIT`). Optional `ask_filter` /
`between_timestamps` / `cursor` are omitted unless a caller pages further
(this `query_order` path does not). `market_id` is passed the same way as for
active orders.

## Official `Order` id fields

From the pinned OpenAPI extract (`SCHEMA Order`):

* `client_order_index`: **integer (int64)**, required
* `client_order_id`: **string**, required
* `order_index`: integer (int64), required
* `order_id`: string, required

`sign_create` sends the integer `client_order_index`. The venue `Order` echoes
that integer in `client_order_index` and its string form in `client_order_id`
(user live observation; official types allow exactly that). It is **not** the
OMS `lt…` hash. `find_order` already matches `str(client_order_id)`,
`str(client_order_index)`, and `order_id`. The adapter now maintains an
in-memory `client_order_id → (client_order_index, market_id)` map registered
in `sign_create` / `submit_order`, accepts either the OMS id or a decimal-int
string, matches on `str(client_order_index)` (and the official
`client_order_id` field), and stamps the returned `VenueOrderState.client_order_id`
with the **caller's** OMS id.
