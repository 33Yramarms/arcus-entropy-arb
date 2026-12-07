# lighter-signer (local official-source bridge)

Minimal HTTP / Unix-socket service that signs Lighter create/cancel/cancel-all (TxType 16)
transactions and `CreateAuthToken` using official open-source [`lighter-go`](https://github.com/elliottech/lighter-go)
(pinned in `go.mod`, Apache-2.0). No prebuilt shared-object is vendored.

Listens only on `127.0.0.1` or a Unix socket. Chain id is locked to testnet `300`
(rejects `304` and `466324`). Startup still refuses reserved indexes (`0–3`,
`157`, `255`). Keys are read from the environment and are never logged.

Single-key mode: omit `LIGHTER_SIGNER_DMS_SK` (and the DMS index), or set the
DMS index equal to the trade index with the same key material. The trade slot
then signs create, cancel, cancel-all, and auth. `/health` reports
`singleKeyMode: true`. Operator precondition (official 71003): that one key
must not be market-whitelisted.

Dual-slot mode: provide a distinct DMS index and key. Routing stays strict —
create/cancel (TxType 14/15) only on the trade slot; TxType 16 only on the DMS
slot. `CreateAuthToken` may use either loaded slot; omitted index defaults to
the trade slot.

Refuse startup when a DMS index is set without key material (and differs from
the trade index), or when the same index is given with two different keys.

Full green-poke-1 build, run, `.env`, and smoke commands are in
[`../../trader_core/README.md`](../../trader_core/README.md) (Sprint 5C2 section).

## Environments (Sprint 6B)

`LIGHTER_SIGNER_ENV` selects the environment. It defaults to `testnet`, and only the exact values `testnet` or `mainnet` are accepted.

| env | locked chain | refused chains | key mode | key variables |
|---|---|---|---|---|
| `testnet` (default) | 300 | 304, 466324 | single-key or dual-slot | `LIGHTER_SIGNER_*` / `LIGHTER_TESTNET_*` (any `LIGHTER_MAINNET_*` key var set → refuse) |
| `mainnet` | 304 | 300, 466324 | dual-slot only (single-key refused) | `LIGHTER_MAINNET_TRADE_SK`, `LIGHTER_MAINNET_TRADE_KEY_INDEX`, `LIGHTER_MAINNET_DMS_SK`, `LIGHTER_MAINNET_DMS_KEY_INDEX` (any testnet key var set → refuse) |

In mainnet both indexes must be in 4–156 or 158–254 and must differ, and the two key materials must differ too. `LIGHTER_SIGNER_ACCOUNT_INDEX` (or `LIGHTER_MAINNET_ACCOUNT_INDEX`) is required. Chain 466324 (Lighter on Robinhood Chain) is refused in every env.

`GET /health` now includes `"env"`: `{"ok":true,"env":"mainnet","chainId":304,"singleKeyMode":false,"tradeKeyIndex":N,"dmsKeyIndex":M}`.
The Python `LighterExecution` in mainnet mode will not sign or send any verb until this health payload matches its own key indexes.
