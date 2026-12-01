// Source: https://github.com/elliottech/lighter-go/blob/master/types/txtypes/constants.go
// fetched 2026-12-02 (read-only). File header comment: "Keep this in sync with sequencer types/tx.go".

	TxTypeL2CancelAllOrders    = 16

// Cancel All Orders Time-In-Force
const (
	ImmediateCancelAll      = iota
	ScheduledCancelAll      = 1
	AbortScheduledCancelAll = 2
)

	// 255 matches the legacy nil market slot so legacy cancel-all signatures (8-bit market index, nil = 255)
	// stay valid and are interpreted as a nil market index. 255 is never assignable as a real market index.
	NilMarketIndex int64 = 255

	MinOrderCancelAllPeriod int64 = 1000 * 60 * 5            // 5 minutes
	MaxOrderCancelAllPeriod int64 = 1000 * 60 * 60 * 24 * 15 // 15 days

// Additional official tx type constants from the same lighter-go types/txtypes/constants.go
// (Keep this in sync with sequencer types/tx.go). Copied 2026-12-02.
const (
	TxTypeL2CreateOrder     = 14
	TxTypeL2CancelOrder     = 15
	TxTypeL2CancelAllOrders = 16
	TxTypeL2ModifyOrder     = 17
)
