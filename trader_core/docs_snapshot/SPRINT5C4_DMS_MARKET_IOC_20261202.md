# Sprint 5C4: Lighter MARKET+IOC constraints, error 62007, and DMS canceled-expired

Fetched / verified 2026-12-02 (box clock UTC; reported in America/Los_Angeles).
Sources are official; no authenticated request and no real account was queried.

## Official ORDER_TYPE_MARKET constraints

Pinned official `lighter-go` commit `c2986f02a14e0689461655e5686ca911c7854ea2`
(`v1.0.14-0.20261119110527-c2986f02a14e`), Apache-2.0.

Order type / TIF / nil constants (`types/txtypes/constants.go`):

```go
// Order Type
const (
	// User set order types
	LimitOrder           = iota  // 0
	MarketOrder          = 1
	StopLossOrder        = 2
	StopLossLimitOrder   = 3
	TakeProfitOrder      = 4
	TakeProfitLimitOrder = 5
	TWAPOrder            = 6
	// ...
)

// Order Time-In-Force
const (
	ImmediateOrCancel = iota  // 0
	GoodTillTime      = 1
	PostOnly          = 2
)
```

Also: `NilOrderExpiry int64 = 0`, `NilOrderTriggerPrice uint32 = 0`.
`Price` is still a required unsigned bound (`MinOrderPrice` … `MaxOrderPrice`);
for a market / IOC taker this is the protection (worst acceptable) price.

`L2CreateOrderTxInfo.Validate()` (`types/txtypes/create_order.go`) for
`MarketOrder`:

```go
	case MarketOrder:
		if txInfo.TimeInForce != ImmediateOrCancel {
			return ErrOrderTimeInForceInvalid
		} else if txInfo.OrderExpiry != NilOrderExpiry {
			return ErrOrderExpiryInvalid
		} else if txInfo.TriggerPrice != NilOrderTriggerPrice {
			return ErrOrderTriggerPriceInvalid
		}
	case LimitOrder:
		if txInfo.TriggerPrice != NilOrderTriggerPrice {
			return ErrOrderTriggerPriceInvalid
		} else if txInfo.TimeInForce == ImmediateOrCancel && txInfo.OrderExpiry != NilOrderExpiry {
			return ErrOrderExpiryInvalid
		} else if txInfo.TimeInForce != ImmediateOrCancel && txInfo.OrderExpiry == NilOrderExpiry {
			return ErrOrderExpiryInvalid
		}
```

So official MARKET constraints are:

* TIF **must** be `ImmediateOrCancel` (0)
* `OrderExpiry` **must** be `NilOrderExpiry` (0)
* `TriggerPrice` **must** be `NilOrderTriggerPrice` (0)
* `Price` is still required (protection / worst price)
* `ReduceOnly` may be 0 or 1 (the general ReduceOnly check; no Market-specific
  ban). `BaseAmount` may be `NilOrderBaseAmount` only when `ReduceOnly == 1`.

`LimitOrder` + `ImmediateOrCancel` + `NilOrderExpiry` is **also valid** in the
signer. The official "standard" protected IOC taker combo used on RH after the
`62007` live miss is `MarketOrder + ImmediateOrCancel + NilOrderExpiry +
NilOrderTriggerPrice` with an aligned protection price.

Official trading docs (https://docs.lighter.xyz/trading/order-types-and-matching.md,
fetched 2026-12-02): a Market Order "executes immediately against the best
available prices", "takes liquidity", and supports the **Reduce-Only**
execution option. "Immediate or Cancel" is documented under Limit Orders as
automatically canceling if not immediately filled and not being placed as a
maker order.

## Official error 62007

Found. Official
https://docs.lighter.xyz/developers/reference/data-structures-constants-and-errors.md
(fetched 2026-12-02; already snapshotted in
`lighter_errors_full_20261202.md`):

```
AppErrMakerOnlyKeyNonMakerTx = NewBusinessError(62007, "maker-only api key can only send 0ms delay transactions")
```

It is **not** a CreateOrder field-validation error in `lighter-go` (LIMIT+IOC
passes `Validate()`). Official meaning is a **maker-only API key** rejecting a
non-0ms-delay / non-maker transaction.

Live green-poke-1 observation (operator): account 244, key index 4 is **not**
in `getMakerOnlyApiKeys` (returned `[]`) and `key_type=0`, but
`ORDER_TYPE_LIMIT(0) + TIF=IOC(0)` was still rejected with `62007` on RH
Testnet. Official code meaning and that live reject do not line up; we record
both and do not invent a second meaning. The adapter fix is to send the
official MARKET+IOC taker combo, which is also how a 0ms-delay taker is
normally represented.

## DMS `canceled-expired` (empirically verified 2026-12-02, RH testnet)

Official OpenAPI `Order.status` includes `canceled-expired`. The general
mapper (`map_order_status`) keeps `canceled-expired` → OMS `EXPIRED` (that is
the official expiry spelling; GTT book expiry is expected to use this value;
existing OMS tests depend on it).

Sprint 5C3 assumed a DMS / TxType 16 cancel would appear as plain `canceled`.
**That assumption is falsified** by the following live order, which wins for
the DMS acceptance path:

* Lighter RH testnet order `844424928870747`
* `OrderExpiry` = 28d (so a +363s cancel is not a 28-day GTT expiry)
* DMS armed for 360s
* Venue auto-canceled at **+363s**
* `accountInactiveOrders` status = **`canceled-expired`** (not `canceled`)
* `transaction_time` landed on the read API at **+375.9s** (~13s after the
  cancel). The previous 5s margin + 8s poll window ended at +373s, **3s
  early**, and the smoke timed out.

Decision: keep the general mapper (`canceled-expired` → `EXPIRED`) for OMS
semantics. DMS acceptance (`is_dms_canceled_unfilled`) treats
`{CANCELED, EXPIRED-from-canceled-expired}` with `filled_qty == 0` as a
successful unfilled DMS cancel. The post-window poll timeout is **30s**
(interval still 0.5s) so a ~13s read-API lag still fits.

This box did not re-query that order or any real account.
