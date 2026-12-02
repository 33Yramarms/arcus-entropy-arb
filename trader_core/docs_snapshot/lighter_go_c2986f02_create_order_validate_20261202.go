# Official lighter-go c2986f02 CreateOrder.Validate OrderType switch
# Source: github.com/elliottech/lighter-go@c2986f02a14e0689461655e5686ca911c7854ea2
# file types/txtypes/create_order.go (Apache-2.0). Copied 2026-12-02.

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
		if txInfo.TimeInForce != ImmediateOrCancel {
			return ErrOrderTimeInForceInvalid
		} else if txInfo.TriggerPrice == NilOrderTriggerPrice {
			return ErrOrderTriggerPriceInvalid
		} else if txInfo.OrderExpiry == NilOrderExpiry {
			return ErrOrderExpiryInvalid
		}
	case StopLossLimitOrder, TakeProfitLimitOrder:
		if txInfo.TriggerPrice == NilOrderTriggerPrice {
			return ErrOrderTriggerPriceInvalid
		} else if txInfo.OrderExpiry == NilOrderExpiry {
			return ErrOrderExpiryInvalid
		}
	case TWAPOrder:
		if txInfo.TimeInForce != GoodTillTime {
			return ErrOrderTimeInForceInvalid
		} else if txInfo.TriggerPrice != NilOrderTriggerPrice {
			return ErrOrderTriggerPriceInvalid
		} else if txInfo.OrderExpiry == NilOrderExpiry {
			return ErrOrderExpiryInvalid
		}
	default:
		return ErrOrderTypeInvalid
	}

