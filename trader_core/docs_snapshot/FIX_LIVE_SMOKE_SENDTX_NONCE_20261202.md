# Live-smoke sendTx / nonce / CancelAllMarketIndex — official verification (2026-12-02)

Times are Asia/Kuala_Lumpur (UTC+8). Sources: official docs.lighter.xyz markdown
(OpenAPI embedded on each API page), core-concepts, error list, and pinned
`lighter-go` `c2986f02a14e0689461655e5686ca911c7854ea2`.

The user's proposed three fixes were checked against those sources **before**
coding. Nothing below silently contradicts the proposed fix.

## 1. POST `/api/v1/sendTx` — CONFIRMS the proposed form-urlencoded fix

Official OpenAPI on https://docs.lighter.xyz/api/transactions/sendtx.md
and the signing-transactions helper:

- Content-Type: **`application/x-www-form-urlencoded`** (not JSON).
- Required fields (snake_case): **`tx_type`** (uint8), **`tx_info`** (string —
  the signer JSON, passed unchanged).
- Optional: **`price_protection`** (boolean, **default `true`**). Omitted in our
  POST so the official default applies. We do not invent a value.
- Response (JSON): required `code`, `tx_hash`, `predicted_execution_time_ms`.
  `code: 200` means accepted, not executed.

The live `code:20001 invalid param` is explained by posting
`json={"txType", "txInfo"}` instead of form `tx_type` / `tx_info`. Official
`20001` is `AppErrInvalidParam`, not a nonce error.

Note: a third-party generated typings file (`lighter-ts-sdk` openapi.d.ts)
lists sendTx requestBody as `multipart/form-data`. That is **not** the official
docs.openapi embedded in sendtx.md, which is `application/x-www-form-urlencoded`.
We follow official docs + the user's proposed `data={...}` call, not the typings.

Snapshot: `lighter_sendtx_20261202.md`.

## 2. GET `/api/v1/nextNonce` — CONFIRMS the proposed query; response field is `nonce`

Official OpenAPI on https://docs.lighter.xyz/api/api-keys/nextnonce.md:

- Query (both required): `account_index` (int64), `api_key_index` (uint8).
- 200 schema `NextNonce`: required **`code`**, **`nonce`** (int64). Optional `message`.
- Official field name is **`nonce`**, not `next_nonce`.

Core concepts: "Get the next nonce: GET /api/v1/nextNonce?account_index=…&api_key_index=…".
Nonces are **per API key** and must increase by 1 (unless `skipNonce=1`, which we
do not use). Serialize sends per key.

The previous Sans-I/O parser looked for `next_nonce`, which is **not** the
official field. The allocator fix reads official `nonce` first. An unofficial
`next_nonce` alias is accepted only so older local fixtures keep parsing; it
is not documented by Lighter.

Nonce-class sendTx codes (official error list): **21101**, **21104**, **21105**.
API-server rejection including wrong nonce does **not** consume the nonce;
unknown outcome after a dropped `sendTx` must re-query `nextNonce`.

Snapshot: `lighter_nextnonce_20261202.md`, `lighter_core_concepts_20261202.md`,
`lighter_errors_nonce_extract_20261202.md`.

## 3. CancelAllMarketIndex = 255 — CONFIRMED as the all-markets sentinel on RH

Pinned `lighter-go` `c2986f02` `types/txtypes/constants.go`:

```go
MinMarketIndex      int64 = 0
MaxMarketIndex      int64 = (1 << 48) - 1
// 255 matches the legacy nil market slot so legacy cancel-all signatures
// (8-bit market index, nil = 255) stay valid and are interpreted as a nil
// market index. 255 is never assignable as a real market index.
NilMarketIndex int64 = 255
```

- Type width: **`int64`** (`CancelAllMarketIndex *int64` on `L2TxAttributes`).
- Range for a *specific* market is `0 .. 2^48-1`, so RH BTC `market_id=4096` is
  a **real** market index, not in conflict with the 255 sentinel.
- `255` is reserved (`NilMarketIndex`) and means **all markets**.
- Scheduled cancel-all (TIF 1, our DMS path) **must** use `NilMarketIndex`
  (`ErrCancelAllMarketIndexCantBeScheduled` if a specific market is set).

Official signing-transactions.md example also passes `255` to
`SignCancelAllOrders`. **Keep 255.** This agrees with the current code and
does not require a change for market 4096.

Snapshot: `lighter_go_c2986f02_constants_cancel_all_20261202.go`.
