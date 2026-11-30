# Dead man's switch — venue docs excerpts (fetched 2026-12-01, read-only reference; NO client code for these calls
# exists in this repo — Sprint 5B will implement them behind exec_base.ExecutionAdapter + EnvironmentGuard)

## Arcus — "Schedule cancel-all (dead man's switch)" (docs.arcus.xyz/api-reference/exchange/schedule-cancel-all-dead-mans-switch.md)
- Arm, refresh, or disarm a per-subaccount dead man's switch. If the deadline passes without a refresh, the gateway
  fires cancelAllOrders for the subaccount (account-wide).
- Each refresh is a full re-arm with an updated ABSOLUTE epoch MICROSECONDS `time` (typically now + 60 s). Reusing a
  past deadline, or letting `time` elapse, does not extend the previous arm. Omit `time` (or null) to disarm.
- Minimum lead 5 seconds; maximum lead 5 minutes. Successful auto-fires capped at 10 per UTC day per subaccount
  (429 when exceeded; after the 10th fire every arm / refresh returns 429 "schedule cancel trigger limit reached
  (10 per UTC day)" until the next UTC day — api-reference_rate-limits.md).
- Testnet websocket: `wss://api.testnet.arcus.xyz/v1/ws` (api-reference_websocket.md).

## Hyperliquid — exchange endpoint "Schedule cancel (dead man's switch)"
- action `{"type": "scheduleCancel", "time": number (optional)}`; not including time removes the scheduled cancel.
- The time must be at least 5 seconds after the current time. Once the time comes, all open orders are canceled and
  a trigger count is incremented. Max 10 triggers per day, reset at 00:00 UTC. (time in ms — TODO: VERIFY_FROM_DOCS)
- Testnet websocket: `wss://api.hyperliquid-testnet.xyz/ws` (hl_for-developers_api_websocket.md).

## Lighter (phase0_probe/docs_snapshot/lighter/*)
- Mainnet REST `https://mainnet.zklighter.elliot.ai`, L2 chain ID 304; Testnet REST `https://api.testnet.lighter.xyz`,
  ws `wss://api.testnet.lighter.xyz/stream`, chain ID 300; Robinhood-chain Lighter `api.rh.lighter.xyz`, chain 466324.
- TxTypeL2CancelAllOrders = 16; errors 21712 "account has a queued cancel all orders request", 21713 "invalid cancel
  all time in force", 21714 "invalid cancel all time", 21122 "dead man's switch should be triggered".
- 71003 "api key with a market whitelist can only trade in its markets" -> the dead man's switch must use its OWN
  API key slot (no market whitelist), never the market-whitelisted order key. Exact scheduled-cancel-all
  parameters: TODO: VERIFY_FROM_DOCS.
