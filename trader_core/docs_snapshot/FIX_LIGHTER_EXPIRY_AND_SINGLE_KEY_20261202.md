# Lighter orderExpiry bounds and single-key 71003 precondition (2026-12-02)

Times are Asia/Kuala_Lumpur (UTC+8). Sources: pinned `lighter-go`
`c2986f02a14e0689461655e5686ca911c7854ea2` and official docs.lighter.xyz.

## Verified orderExpiry constants

From `types/txtypes/constants.go` (milliseconds, int64):

| Name | Value | Units | Meaning |
| - | - | - | - |
| `NilOrderExpiry` | `0` | — | Required for IOC / market orders |
| `MinOrderExpiry` | `1` | unix ms (absolute) | Smallest non-nil expiry *value* (not a lead time) |
| `MaxOrderExpiry` | `math.MaxInt64` | unix ms (absolute) | Largest expiry *value* |
| `MinOrderExpiryPeriod` | `1000 * 60 * 5` = **300_000** | ms | **5 minutes** lead |
| `MaxOrderExpiryPeriod` | `1000 * 60 * 60 * 24 * 30` = **2_592_000_000** | ms | **30 days** lead |

`30 * 86_400_000` equals `MaxOrderExpiryPeriod`.

The Period constants are **not** applied in `create_order.go` `Validate()` (that
function only requires `0` for IOC and a non-zero absolute timestamp for
limit GTT / post-only). The period window is enforced by the API/sequencer as
official error **`21711 AppErrInvalidOrderExpiry` ("invalid expiry")**.

Official signing-transactions.md and agent-instructions.md:

> `orderExpiry` is a Unix **ms** timestamp, between 5 minutes and 30 days ahead.
> `0` for IOC orders.

Inclusivity: treated as **inclusive** on both ends (`now + 5 min` and
`now + 30 days` are legal), matching the Min/Max names and the existing
`lighter_order_expiry` helper (`300_000 <= ahead_ms <= 30 days`). This is
consistent with official “between 5 minutes and 30 days ahead”.

IOC / market: `OrderExpiry` must be `NilOrderExpiry` (`0`).
Limit post-only / GTT: `OrderExpiry` must not be `0` and must fall in the period
window above.

The official WASM / shared-library signer, when `orderExpiry == -1`, defaults to
**now + 28 days** (inside the 30-day max). Smoke and the coordinator therefore
use a **28-day safe cap**; `exec_lighter.sign_create` guards the official
`[now+5min, now+30d]` window so a 40-day value is rejected locally before sendTx.

## Single-key mode and official 71003

Official rule (api-keys.md / error 71003): a **market-whitelisted** API key
cannot cancel account-wide or set/abort a dead-man's switch. Dual-slot mode
keeps a dedicated non-whitelisted DMS index for TxType 16.

Single-key mode (one registered key, trade index == DMS index) **does not
remove that rule**. It implies the **operator precondition** that this one key
is **not** market-whitelisted. If it is whitelisted, Phase 1 `scheduleCancel`
will still fail with 71003. Documented in README, `.env.example`, and the
signer `/health` + startup log (`singleKeyMode`, no secrets).
