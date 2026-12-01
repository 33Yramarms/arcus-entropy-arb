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
