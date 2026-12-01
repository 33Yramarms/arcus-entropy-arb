# Sprint 5B — verification of the four Sprint 5A protocol TODOs

Fetched 2026-12-02 from official docs (read-only). Nothing below is guessed. Items the official
prose does not state are marked **UNVERIFIED** (still `# TODO: VERIFY_FROM_DOCS` in code where we
cannot cite a primary source).

Testnet hosts named by the user, checked against official docs (no silent change):

| Venue | User-named host | Official docs | Match? |
|---|---|---|---|
| Arcus testnet | `api.testnet.arcus.xyz` | docs.arcus.xyz introduction: REST `https://api.testnet.arcus.xyz`, WS `wss://api.testnet.arcus.xyz/v1/ws` | YES |
| Hyperliquid testnet | `api.hyperliquid-testnet.xyz` | official SDK `TESTNET_API_URL = "https://api.hyperliquid-testnet.xyz"`; gitbook websocket.md: `wss://api.hyperliquid-testnet.xyz/ws` | YES |
| Lighter testnet | `api.testnet.lighter.xyz` | docs.lighter.xyz environments: REST `https://api.testnet.lighter.xyz`, WS `wss://api.testnet.lighter.xyz/stream`, chain ID **300** | YES |

Mainnet (denied by EnvironmentGuard, unchanged): `api.arcus.xyz`, `api.hyperliquid.xyz`, `mainnet.zklighter.elliot.ai` chain 304; Robinhood-chain Lighter `api.rh.lighter.xyz` chain 466324.

---

## 1. Lighter testnet (chain 300) scheduled cancel-all

**Verified (official docs.lighter.xyz):**

* Transaction type `TxTypeL2CancelAllOrders = 16` (data-structures-constants-and-errors.md).
* `SignCancelAllOrders(timeInForce, time, cancelAllMarketIndex, skipNonce, nonce, apiKeyIndex, accountIndex)` (wasm-signer.md).
* `timeInForce`: `0` immediate · `1` scheduled (at `time`, **milliseconds**) · `2` abort a scheduled cancel.
* `cancelAllMarketIndex`: a market ID, or `255` for all markets. **Per-market cancel must be immediate** (cannot schedule a per-market cancel-all).
* Scope of a scheduled switch: account-wide when `cancelAllMarketIndex = 255`.
* Error 21712 "account has a queued cancel all orders request"; 21713 "invalid cancel all time in force"; 21714 "invalid cancel all time"; 21122 "dead man's switch should be triggered".
* **A non-whitelisted, separate key IS required.** API keys.md, Market whitelist:

  > Every other transaction fails with `71003`, including withdrawals, transfers, cancel-all across all markets, and scheduled cancel-all. A key with a market whitelist therefore cannot set or abort a dead man's switch. Use a separate key for that.

  71003 message: "api key with a market whitelist can only trade in its markets".

**Verified from official SDK source, but NOT stated in gitbook prose:**

* `elliottech/lighter-go` `types/txtypes/constants.go` (header: "Keep this in sync with sequencer types/tx.go"):

      MinOrderCancelAllPeriod = 1000 * 60 * 5            // 5 minutes
      MaxOrderCancelAllPeriod = 1000 * 60 * 60 * 24 * 15 // 15 days

  The gitbook ask-API (2026-12-02) confirms the prose pages do **not** document these two names or the 5-minute / 15-day window. We adopt the official SDK/sequencer constants for `DmsVenueConfig` Lighter bounds and label the gitbook gap as **UNVERIFIED-IN-PROSE** / cited from official source.

Implications: the 5A default 60 s window is **invalid** on Lighter. Lighter configs must use `window_ms >= 300_000` (we default Lighter to 360 s window / 120 s refresh so two missed refreshes still land before expiry).

Official signer: the Python SDK "uses a binary for the signer; the code is in the lighter-go public repo" and "the same signer ships as a C shared library (`.so` / `.dylib` / `.dll`)". This is **not** a pure-Python Ed25519. Sprint 5B does **not** bundle it (static-guard no-`.so` rule stays). `exec_lighter.py` talks to an injectable `LighterSigner` protocol.

---

## 2. Hyperliquid testnet `scheduleCancel` time unit and limits

**Verified (official gitbook exchange-endpoint.md, fetched 2026-12-02):**

* Action `{ "type": "scheduleCancel", "time": number (optional) }`. Omitting `time` removes the scheduled cancel.
* "The time must be at least **5 seconds** after the current time."
* "Once the time comes, all open orders will be canceled and a trigger count will be incremented. The max number of triggers per day is **10**. This trigger count is reset at 00:00 UTC."
* `nonce` is "Recommended to use the current timestamp in **milliseconds**"; `expiresAfter` is "Timestamp in **milliseconds**".

**Time unit of `time`:** the official prose does **not** literally say "milliseconds" next to `scheduleCancel.time`. Official Python SDK (`examples/basic_schedule_cancel.py`, hyperliquid-dex/hyperliquid-python-sdk):

```
cancel_time = get_timestamp_ms() + 10000  # 10 seconds from now
print(exchange.schedule_cancel(cancel_time))
```

plus `TESTNET_API_URL = "https://api.hyperliquid-testnet.xyz"`. All other HL timestamps in the same endpoint are Unix ms. **Conclusion: `time` is Unix milliseconds.** We treat this as verified via the official SDK + consistent endpoint convention; the gitbook sentence is implicit rather than explicit.

No documented maximum lead (unlike Arcus 5 minutes). Minimum interval between *refreshes* is not documented beyond "time must be at least 5 seconds after the current time".

---

## 3. Arcus + Hyperliquid rate-limit error codes → `exec_base` taxonomy

**Arcus (verified, docs.arcus.xyz api-reference/rate-limits.md + schedule-cancel):**

* HTTP **429** with `Retry-After` (and `retryAfterMs` on an order write, millisecond precision).
* After 10 schedule-cancel auto-fires per UTC day, every arm/refresh returns **429** `"schedule cancel trigger limit reached (10 per UTC day)"` until the next UTC day.
* WS: outbound subscribe/unsubscribe/ping/malformed frames are rate-limited; well-formed trading `post` RPCs are bounded by trading pools + in-flight cap. No additional *numeric business code* for rate limits is documented (the `reason` field names the bucket).
* Mapping: HTTP 429 (and a 429 body with that schedule-cancel message) → `RATE_LIMIT`. `RATE_LIMIT_CODES[ARCUS]` stays empty; classification is by HTTP status (already in `classify_failure`).

**Hyperliquid (verified, official rate-limits-and-user-limits.md):**

* When address-rate-limited, "an address is allowed one request every 10 seconds." The official page does **not** publish a venue numeric business code. Industry / SDK practice is HTTP **429**.
* Mapping: HTTP 429 → `RATE_LIMIT`. No additional documented HL business codes. `RATE_LIMIT_CODES[HYPERLIQUID]` stays empty.
* **UNVERIFIED:** exact WS error frame / JSON body when a WS post is rate-limited (no official schema found). 5B parsers treat HTTP 429 and a message containing a rate-limit indication as `RATE_LIMIT`; anything else stays `TODO: VERIFY_FROM_DOCS`.

**Lighter (already in 5A):** 21506, 23000, 23001, 23003 → `RATE_LIMIT`.

---

## 4. HL REST `l2Book.time` vs WS diff `t` clock

**Official docs:**

* REST `POST /info` `{ "type": "l2Book", "coin": ... }` response includes integer `time` (examples in the info-endpoint docs are Unix-ms magnitude, e.g. `1754450974231`).
* WS l2 snapshot (`WsBook`) has `time`; compact diffs (`WsL2Diff`) have `t`. Both are integers of the same magnitude.

The official prose does **not** contain the sentence "REST `time` and WS `t` are the same exchange clock."

**Empirical (not a doc claim, recorded):** Tokyo `green-poke-1` 30-minute mid-RTH live paper (user t36u): HL REST reconciliation **87/87 matches, 0 mismatches** under the 5A time-alignment algorithm that compares the REST book at `T` with the last local state whose exchange time is `<= T`. A clock mismatch of more than the 2 s pending window would have produced mismatches.

**Conclusion we record:** treat REST `time` and WS `t` as the same exchange clock in Unix milliseconds. The identity is **empirically confirmed** and **consistent with official field examples**, but **not explicitly asserted** in official prose — the 5A `TODO: VERIFY_FROM_DOCS` comment is updated to this conclusion rather than silently deleted.

---
