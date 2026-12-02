// Source: github.com/elliottech/lighter-go @ c2986f02

	TWAPSubOrder     = 7
	LiquidationOrder = 8

	ApiMaxOrderType = TWAPOrder
)

// Order Time-In-Force
const (
	ImmediateOrCancel = iota
	GoodTillTime      = 1
	PostOnly          = 2
)

// Grouping Type
const (
	GroupingType                                = 0

// ----- create_order.go Validate excerpt -----
		return ErrIsAskInvalid
	}

	// Type
	if txInfo.TimeInForce != ImmediateOrCancel && txInfo.TimeInForce != GoodTillTime && txInfo.TimeInForce != PostOnly {
		return ErrOrderTimeInForceInvalid
	}

	// ReduceOnly
	// Note: Legacy market IDs were range-partitioned by type: [0, 255) for perp markets and [2048, 4096) for spot markets.
	// New market IDs no longer guarantee this split, so any code that derives the market type from the ID
	// (e.g. `if marketId > 300 { spot } else { perp }`) is broken.
	// Consequently, the SDK cannot verify that a TX targets the correct market type.
	if txInfo.ReduceOnly != 0 && txInfo.ReduceOnly != 1 {
		return ErrOrderReduceOnlyInvalid
	}

	// OrderExpiry
	if (txInfo.OrderExpiry < MinOrderExpiry || txInfo.OrderExpiry > MaxOrderExpiry) && txInfo.OrderExpiry != NilOrderExpiry {
		return ErrOrderExpiryInvalid
	}

	switch txInfo.Type {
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
	case StopLossOrder, TakeProfitOrder:
