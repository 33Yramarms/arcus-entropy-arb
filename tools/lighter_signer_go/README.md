# lighter-signer (local official-source bridge)

Minimal HTTP / Unix-socket service that signs Lighter create/cancel/cancel-all (TxType 16)
transactions and `CreateAuthToken` using official open-source [`lighter-go`](https://github.com/elliottech/lighter-go)
(pinned in `go.mod`, Apache-2.0). No prebuilt shared-object is vendored.

Listens only on `127.0.0.1` or a Unix socket. Chain id is locked to testnet `300`
(rejects `304` and `466324`). One process loads two key slots (trade + DMS);
startup refuses reserved indexes (`0–3`, `157`, `255`) and equal indexes. Keys
are read from the environment and are never logged.

Routing: request `api_key_index` selects the slot. Create/cancel order (TxType
14/15) is only allowed on the trade slot; TxType 16 cancel-all is only allowed
on the DMS slot. `CreateAuthToken` may use either loaded slot (official token
is bound to that API key index); omitted index defaults to the trade slot.

Full green-poke-1 build, run, `.env`, and smoke commands are in
[`../../trader_core/README.md`](../../trader_core/README.md) (Sprint 5C2 section).
