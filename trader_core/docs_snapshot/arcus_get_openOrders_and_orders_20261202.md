# Official Arcus GET /v1/openOrders and GET /v1/orders (order history)

Fetched 2026-12-02 00:43 UTC (08:43 Asia/Kuala_Lumpur) from official docs.arcus.xyz.
No live account address was queried. Fixtures below are built from the official
schema + the user-described response shape (HTTP 200, array of orders with
`status` OPEN / CANCELED / FILLED, fields consistent with `/v1/openOrders`,
newest `sequenceNumber` first), sanitized to a clearly fake address
`0x0000000000000000000000000000000000000001`.

Sources:

* https://docs.arcus.xyz/api-reference/public/get-open-orders.md
  (OpenAPI path `GET /v1/openOrders`, spec version `openapi-2026.12.01`)
* https://docs.arcus.xyz/api-reference/public/get-order-history.md
  (OpenAPI path `GET /v1/orders`, same spec)
* https://docs.arcus.xyz/api-reference/public/get-order-status.md
  (`GET /v1/order/{orderId}` — by exchange `orderId`, not `clientId`; not used
  as the primary `query_order` path)

## Auth

Official prose on both list endpoints: **No authentication header is required.**
These are public, account-scoped reads keyed by the required `address` query
parameter (same model as `GET /v1/fills`, `/v1/positions`, `/v1/account`,
already noted in `arcus_websocket_20261202.md`). The OpenAPI `AddressQuery`
component text also mentions API-key / address mismatch → 403; that language
is shared with write endpoints. The endpoint-specific prose is authoritative
for these GETs: unauthenticated `?address=` is sufficient.

This box must not GET any real user address. Tests use sanitized fixtures only.

## GET /v1/openOrders

Returns open orders for the requested account address, **newest-first by
placement time (`createdAt`)**.

Parameters (official OpenAPI):

| name | in | required | schema | notes |
|---|---|---|---|---|
| `address` | query | **yes** | Ethereum address hex | owning account |
| `accountIndex` | query | no | integer 0–9, default 0 | subaccount |
| `market` | query | no | string (display name or numeric id) | single market; omit = all |
| `status` | query | no | array of enum (repeat or comma list) | on this endpoint only `OPEN` and `UNTRIGGERED` can match; terminal values are accepted but match nothing (they belong to `GET /v1/orders`) |
| `limit` | query | no | integer 1–1000, **default 1000** (max also 1000; above max silently clamped) | |
| `from` | query | no | int64, min `1e14` | start of window on **`createdAt`**, epoch **microseconds**, inclusive |
| `to` | query | no | int64, min `1e14` | end of window on **`createdAt`**, epoch **microseconds**, inclusive |

**There is no `clientId` query filter.**

Pagination (official prose): at most 1000 orders per response (also the default).
The matching engine allows up to 10,000 live `clientId`s, so an account can hold
more open orders than fit in one page. Walk backwards through `createdAt`
windows: first page with no `to` (newest 1000); take the **oldest** `createdAt`
in the response and send it verbatim as `to` on the next request; repeat until a
response contains fewer than 1000 orders. **Deduplicate by `orderId`**: `to` is
inclusive and closes over the whole microsecond, so the last order(s) of one
page reappear at the top of the next.

## GET /v1/orders (Get order history)

Returns order history (**open, filled, canceled, rejected**) for the requested
account address, **newest-first by event time**. Official prose matches the
user's live observation that this endpoint returns a complete order array
including `OPEN` and `CANCELED` (and `FILLED`, `REJECTED`, …) with the same
unified `order` schema as `/v1/openOrders`.

Parameters (official OpenAPI):

| name | in | required | schema | notes |
|---|---|---|---|---|
| `address` | query | **yes** | Ethereum address hex | owning account |
| `accountIndex` | query | no | integer 0–9, default 0 | subaccount |
| `market` | query | no | string | single market; omit = all |
| `side` | query | no | `BUY` / `SELL` | |
| `status` | query | no | array of enum (repeat or comma list) | matches **current** status; values: `OPEN`, `UNTRIGGERED`, `FILLED`, `CANCELED`, `REJECTED`, `LIQUIDATED`, `ADL`. `MARGIN_CANCELED` and TPSL cancel variants are recorded as `CANCELED`. |
| `limit` | query | no | integer 1–1000, **default and max 1000** | |
| `from` | query | no | int64, min `1e14` | start of window on **`updatedAt`**, epoch **microseconds**, inclusive. When omitted, defaults to **30 days** before `to` (or before now). A `status` filter of only `OPEN` / `UNTRIGGERED` bypasses the time window. |
| `to` | query | no | int64, min `1e14` | end of window on **`updatedAt`**, epoch **microseconds**, inclusive; page boundaries overlap by design — deduplicate by id. |

**There is no `clientId` query filter.** Callers must scan pages and match
`row.clientId` locally. Optional `status` / `market` / `side` filters exist but
are not a `clientId` lookup.

Pagination: same 1000-row cap; walk backwards with `to` = oldest `updatedAt`
from the previous page; stop when a page has fewer than `limit` rows. Default
unbounded window is the last 30 days.

Response wrapper: `{ "orders": [order, ...], "total": <page length, not the full set> }`.

## Unified `order` schema (official, required / relevant fields)

Required: `orderId` (string), `marketDisplayName`, `marketId`, `side`, `status`,
`price` (decimal string), `originalSize` (decimal string), `remainingSize`
(decimal string), `updatedAt` (int64, epoch **microseconds**).

Relevant optional fields:

* `clientId` — string, maxLength **36**. Optional client-provided id. A slot is
  freed when the order reaches `FILLED`, `CANCELED`, or `REJECTED`.
* `filledSize` — decimal string, computed as `originalSize − remainingSize`.
  **This is the official filled-qty field.** The earlier adapter key `filledQty`
  is not in the official schema; the adapter now prefers `filledSize`, then
  `filledQty` if a body still carries it, then `originalSize - remainingSize`.
* `avgFillPrice` — decimal string, present when anything has filled.
* `createdAt` — placement time (used as the `/v1/openOrders` window key).
* `sequenceNumber` — uint64, per-account sequence of the engine event that last
  wrote this order (same counter as `AccountUpdate.sequenceNumber`). Official
  text: present on streaming `orders` updates and WebSocket `OrdersSnapshot`
  rows; **omitted on REST when unset**. The user reported live REST
  `/v1/orders` rows carrying `sequenceNumber` and arriving in descending
  sequence order; we use the field when present and fall back to `updatedAt`.

Status enum: `OPEN`, `UNTRIGGERED`, `FILLED`, `CANCELED`, `REJECTED`,
`LIQUIDATED`, `ADL`. (We also accept `CANCELLED` / `PARTIALLY_FILLED` if a body
still uses those spellings.)

## Adapter design (this change)

`ArcusExecution.query_order(client_order_id)`:

1. `GET /v1/openOrders?address=&accountIndex=&limit=1000`, page on `createdAt`
   until a `clientId` match or a short page / page cap (10 pages).
2. If no match, fall back to `GET /v1/orders?address=&accountIndex=&limit=1000`,
   page on `updatedAt` the same way.
3. Match `row.get("clientId") == client_order_id`. If several rows share that
   `clientId`, pick `max(sequenceNumber, updatedAt)` (missing `sequenceNumber`
   sorts as -1).
4. Map `OPEN` → ACKED, `CANCELED`/`CANCELLED` → CANCELED, `FILLED` → FILLED,
   etc., and read filled qty as above.

No `clientId` query param is sent (the official API does not define one).
