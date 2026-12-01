# Lighter error codes relevant to sendTx / nonce (official extract)

Source: https://docs.lighter.xyz/developers/reference/data-structures-constants-and-errors.md
Fetched 2026-12-02 (Asia/Kuala_Lumpur). Full page also snapshotted as
`lighter_errors_full_20261202.md` is omitted due to size; this extract is the
nonce / invalid-param slice used by the live allocator.

## Official nonce-class business codes (full error list, Go constants)

```go
AppErrInvalidParam                                           = NewBusinessError(20001, "invalid param ")
AppErrAccountNonceNotFound                                   = NewBusinessError(21101, "account nonce not found")
AppErrInvalidNonce                                           = NewBusinessError(21104, "invalid nonce")
AppErrNonIncreasingNonce                                     = NewBusinessError(21105, "batch transaction nonce is not increasing")
```

- `20001` is **not** a nonce error. It is a generic invalid parameter (the live
  `code:20001 invalid param` on green-poke-1 was caused by posting JSON
  `txType`/`txInfo` instead of form-urlencoded `tx_type`/`tx_info`).
- Nonce-class codes used to invalidate the per-slot cache: `21101`, `21104`, `21105`.

## When a rejected transaction consumes its nonce

From official core-concepts.md (same fetch):

- API server (`sendTx` returns an error code), including wrong nonce: **nonce is NOT consumed**.
- Sequencer, before the tx is applied, including wrong nonce: **nonce is NOT consumed**.
- After `code: 200` with unknown outcome (timeout / dropped connection): do not
  re-sign blindly; re-check `GET /api/v1/nextNonce` (and tx status) first.

This is why the allocator increments only after a successful `code: 200`, and
invalidates the slot cache on nonce-class errors or unknown/network errors
(next use re-fetches `nextNonce`).
