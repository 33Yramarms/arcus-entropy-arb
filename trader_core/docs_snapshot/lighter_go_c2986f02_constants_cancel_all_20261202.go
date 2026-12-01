// Source: github.com/elliottech/lighter-go @ c2986f02a14e0689461655e5686ca911c7854ea2
// files: types/txtypes/constants.go (NilMarketIndex / market index width)
//        types/txtypes/tx_attributes.go (CancelAllMarketIndex range)
//        types/txtypes/cancel_all_orders.go (scheduled cancel-all must use NilMarketIndex)
//        types/tx_request.go (CancelAllMarketIndex *int64)


// ----- types/txtypes/constants.go (excerpt) -----

	MinMarketIndex      int64 = 0
	MaxMarketIndex      int64 = (1 << 48) - 1
	MinPerpsMarketIndex int64 = 0
	// 255 matches the legacy nil market slot so legacy cancel-all signatures (8-bit market index, nil = 255)
	// stay valid and are interpreted as a nil market index. 255 is never assignable as a real market index.
	NilMarketIndex int64 = 255



// ----- types/txtypes/tx_attributes.go (excerpt) -----
 {
		ByteSize:          6,
		MinValue:          int64(MinPerpsMarketIndex),
		MaxValue:          int64(MaxMarketIndex),
		NilValue:          int64(NilMarketIndex),
		InvalidRangeError: ErrCancelAllMarketIndexInvalidRange,
	},
	AttributeTypeSelfTradeBehaviorMode: {
		ByteSize:          1,
		MinValue:          SelfTradeBehaviorExpireMaker,
		MaxValue:          SelfTradeBehaviorReduce,
		NilValue:          SelfTradeBehaviorExpireMaker,
		InvalidRangeError: ErrSelfTradeBehaviorModeInvalidRange,
	},
	AttributeTypeSelfTradeEqualityMode: {
		ByteSize:          1,
		MinValue:          SelfTradeEqualit

// ----- types/txtypes/cancel_all_orders.go Validate excerpt -----
var _ TxInfo = (*L2CancelAllOrdersTxInfo)(nil)
type L2CancelAllOrdersTxInfo struct {
	TimeInForce uint8
func (txInfo *L2CancelAllOrdersTxInfo) GetTxType() uint8 {
	return TxTypeL2CancelAllOrders
func (txInfo *L2CancelAllOrdersTxInfo) GetTxInfo() (string, error) {
func (txInfo *L2CancelAllOrdersTxInfo) GetTxHash() string {
func (txInfo *L2CancelAllOrdersTxInfo) Validate() error {
	// CancelAll for market index (it can't be scheduled)
	cancelMarketIndex, exist := txInfo.L2TxAttributes[AttributeTypeCancelAllMarketIndex]
	if exist && txInfo.TimeInForce != ImmediateCancelAll && cancelMarketIndex != int64(NilMarketIndex) {
		return ErrCancelAllMarketIndexCantBeScheduled
	// TimeInForce and Time
	switch txInfo.TimeInForce {
	case ImmediateCancelAll:
			return ErrCancelAllTimeisNotNill
	case ScheduledCancelAll:
			return ErrCancelAllTimeIsNotInRange
	case AbortScheduledCancelAll:
			return ErrCancelAllTimeisNotNill
