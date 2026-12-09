"""Dual-leg execution coordinator (PURE orchestration: no network, no clock reads besides the injected Clock).

Every order goes through the RiskEngine BEFORE the OMS (the OMS itself refuses an order without a fresh, approved,
matching ``RiskDecision`` — ``OrderManager.reserve`` raises ``RiskNotApproved``):
* opening a pair: ``RiskEngine.evaluate(intent, aggregator_state, portfolio_state, peg_state)`` (all 3 layers);
* hedge / repair / emergency-flatten / close orders: ``RiskEngine.evaluate_risk_reducing(...)`` — approved only if
  the order strictly reduces the group's signed exposure without crossing zero (never over-hedge) and the venue leg
  is not UNHEALTHY. It is deliberately NOT blocked by the kill switch / pair pause / exposure limits: blocking a
  risk-reducing order would leave a naked leg.

Flows:
1. ``DUAL_IOC`` — both legs IOC at the same time, limit = touch ± ``taker_limit_slippage_bps`` (bounded). When both
   legs are terminal, any imbalance (partial fills) is REPAIRED with an IOC on the lagging venue; if the repair is
   impossible (venue unhealthy, slippage bound, reject) the excess is flattened (EMERGENCY, reduce-only) on the
   leading venue.
2. ``MAKER_TAKER`` — post-only primary at the maker venue's touch; every CONFIRMED primary fill triggers an IOC hedge on
   the other venue; the primary is cancelled after ``maker_timeout_ms`` (or at once if the hedge venue turns
   unhealthy / the kill switch engages). Fills that arrive inside a cancel window (Lighter Standard: 300 ms cancel
   speed bump) are hedged as soon as they are confirmed.

Hard invariant "never over-hedge" (checked on every order, :class:`HedgeInvariantViolation` otherwise)::

    exposure E = Σ_primary sign × confirmed_filled  +  Σ_hedge/repair/emergency sign × (filled + still-open qty)
    next hedge qty = floor_to_lot(|E|)  ==  confirmed_primary_filled − already_hedged (in base units)
    E never changes sign because of our own orders (|E_after| < |E_before|, same sign or zero)

i.e. a 40 % primary fill followed by a cancel is hedged with exactly that 40 %; open primary quantity is never hedged;
in-flight hedges count as already hedged (no double hedge after a timeout or a crash restart). A remainder smaller than
one lot of the hedge venue (or below its minimum notional) is reported as dust and flattened reduce-only on the
primary venue when the group finalises.

One-leg failure (hedge REJECTED / CANCELED with a remainder / not found / slippage bound exceeded / hedge venue
unhealthy): the group goes EMERGENCY → the primary is cancelled, the unhedged quantity is flattened reduce-only IOC on
the primary venue with the wider ``emergency_limit_slippage_bps`` bound, the pair is PAUSED in the RiskEngine
(``PAIR_PAUSED`` for new opens). The global KillSwitch is engaged when the flatten itself fails / is refused, or when
``max_hedge_failures`` one-leg failures have happened. A hedge proven never to have reached the venue (reconciled
"not found") is retried once with a new attempt id instead (zero duplicates: it provably does not exist).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal
from enum import StrEnum
from typing import Callable

from trader_core.aggregator import AggregatorState
from trader_core.clock import Clock
from trader_core.dec import BPS, ONE, TWO, ZERO, floor_to_step
from trader_core.evaluator import vwap_for_base
from trader_core.hl_format import format_price, format_size
from trader_core.models import (ExecutionMode, Opportunity, Pair, RiskDecision, Side, TradeIntent, VenueHealth,
                                VenueId)
from trader_core.oms import (ARCUS_MIN_GTT_AHEAD_MS, GroupRecord, LIGHTER_MIN_ORDER_EXPIRY_PERIOD_MS,
                             LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS, LegRole, OrderManager, OrderRequest, OrderSnapshot,
                             OrderStatus, OrderType, TimeInForce, lighter_order_expiry)
from trader_core.registry import InstrumentRegistry
from trader_core.risk import PortfolioState, RiskEngine, RoundTripResult, StablecoinPegState



def _maker_cancel_reason(
    drift: Decimal | None,
    theoretical_net_bps: Decimal,
    max_drift_bps: Decimal | None,
    min_keep_net_bps: Decimal | None,
) -> str | None:
    if max_drift_bps is None and min_keep_net_bps is None:
        return None
    if drift is None:
        return "hedge depth insufficient"
    if max_drift_bps is not None and drift > max_drift_bps:
        return f"hedge drift {drift.quantize(Decimal('0.01'))} bps > {max_drift_bps} bps"
    if min_keep_net_bps is not None:
        live_net = theoretical_net_bps - drift
        if live_net < min_keep_net_bps:
            return (f"live net {live_net.quantize(Decimal('0.01'))} bps < {min_keep_net_bps} bps "
                    f"(drift {drift.quantize(Decimal('0.01'))} bps)")
    return None


class Flow(StrEnum):
    DUAL_IOC = "DUAL_IOC"
    MAKER_TAKER = "MAKER_TAKER"


class GroupStatus(StrEnum):
    OPENING = "OPENING"          # primary leg(s) working
    OPEN = "OPEN"                # hedged pair (delta neutral up to dust)
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"
    ABORTED = "ABORTED"          # nothing filled
    EMERGENCY = "EMERGENCY"      # one-leg failure being flattened
    FLATTENED = "FLATTENED"      # emergency finished, no residual pair position


ACTIVE = frozenset({GroupStatus.OPENING, GroupStatus.CLOSING, GroupStatus.EMERGENCY})


class HedgeInvariantViolation(AssertionError):
    pass


@dataclass(frozen=True)
class CoordinatorConfig:
    taker_limit_slippage_bps: Decimal = Decimal(10)     # IOC worst price vs the touch at decision time
    hedge_max_slippage_bps: Decimal = Decimal(10)       # hedge VWAP vs the opportunity's hedge price
    maker_cancel_drift_bps: Decimal | None = None       # cancel resting maker if hedge leg drifts adversely
    maker_min_keep_net_bps: Decimal | None = None       # cancel resting maker if (theoretical_net - drift) < floor
    emergency_limit_slippage_bps: Decimal = Decimal(50)
    maker_timeout_ms: int = 10_000
    max_hedge_failures: int = 2
    max_close_rounds: int = 3
    lighter_expiry_ahead_ms: int = 600_000
    arcus_gtt_ahead_ms: int = ARCUS_MIN_GTT_AHEAD_MS + 5 * 86_400_000
    close_mode: str = "dual_taker"   # "dual_taker" | "maker_first" (Arcus POST_ONLY, timeout -> taker + Lighter hedge)

    def __post_init__(self) -> None:
        if self.close_mode not in ("dual_taker", "maker_first"):
            raise ValueError("close_mode must be 'dual_taker' or 'maker_first'")
        if not (LIGHTER_MIN_ORDER_EXPIRY_PERIOD_MS
                <= self.lighter_expiry_ahead_ms
                <= LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS):
            raise ValueError(
                "lighter_expiry_ahead_ms must be in the coordinator safe window "
                "[5 min, 28 days] (official max is 30 days; 28d is the WASM default)"
            )


@dataclass
class _Group:
    group_id: str
    intent_id: str
    symbol: str
    pair: Pair
    flow: Flow
    buy_venue: VenueId
    sell_venue: VenueId
    primary_venue: VenueId | None
    hedge_venue: VenueId | None
    target_qty: Decimal
    status: GroupStatus
    created_ms: int
    updated_ms: int
    hedge_ref: Decimal = ZERO                 # expected hedge price (opportunity VWAP of the taker venue)
    maker_deadline_ms: int = 0
    theoretical_spread_bps: Decimal = ZERO    # evaluator open spread at decision time (THEORETICAL)
    theoretical_net_bps: Decimal = ZERO
    attempts: int = 0
    close_rounds: int = 0
    close_phase: str = ""          # maker_first: "" | "maker" | "taker_fallback"
    close_deadline_ms: int = 0
    close_hedge_ref: Decimal = ZERO
    close_soft: bool = False
    notes: list[str] = field(default_factory=list)
    dust: Decimal = ZERO


@dataclass(frozen=True)
class OpenResult:
    approved: bool
    decision: RiskDecision
    group_id: str | None = None
    reason: str = ""


class PairCoordinator:
    def __init__(self, oms: OrderManager, risk: RiskEngine, registry: InstrumentRegistry, clock: Clock,
                 state_fn: Callable[[], AggregatorState], config: CoordinatorConfig | None = None,
                 peg_fn: Callable[[], StablecoinPegState | None] | None = None) -> None:
        self.oms, self.risk, self.registry, self.clock = oms, risk, registry, clock
        self.state_fn = state_fn
        self.config = config or CoordinatorConfig()
        self.peg_fn = peg_fn or (lambda: None)
        self.groups: dict[str, _Group] = {}
        self.events: list[tuple[int, str, str, str]] = []           # (ts, group, kind, detail)
        self.rejected: list[RiskDecision] = []
        self.hedge_failures = 0
        self.consecutive_losses = 0
        self._marks: dict[tuple[VenueId, str], Decimal] = {}
        self._n = 0
        # price the decision assumed for each order (opportunity VWAP / hedge ref / book VWAP at placement) — used
        # only to measure SIMULATED slippage in paper reports
        self.expected_px: dict[str, Decimal] = {}

    # ------------------------------------------------------------------ helpers
    def _log(self, g: _Group | None, kind: str, detail: str = "") -> None:
        self.events.append((self.clock.now_ms(), g.group_id if g else "-", kind, detail))
        if g is not None:
            g.notes.append(f"{kind}: {detail}" if detail else kind)

    def _persist(self, g: _Group) -> None:
        g.updated_ms = self.clock.now_ms()
        detail = f"hedge_ref={g.hedge_ref};deadline={g.maker_deadline_ms};spread={g.theoretical_spread_bps};" \
                 f"net={g.theoretical_net_bps};attempts={g.attempts};close_rounds={g.close_rounds};pair={g.pair.a.value}" \
                 f",{g.pair.b.value}"
        self.oms.persist_group(GroupRecord(g.group_id, g.intent_id, g.symbol, g.flow.value, g.buy_venue, g.sell_venue,
                                           g.primary_venue, g.hedge_venue, g.target_qty, g.status.value, g.created_ms,
                                           g.updated_ms, detail))

    def _set(self, g: _Group, status: GroupStatus, why: str = "") -> None:
        if g.status is not status:
            self._log(g, f"group {g.status.value}->{status.value}", why)
            g.status = status
            self._persist(g)
            if status in (GroupStatus.CLOSED, GroupStatus.FLATTENED):
                # Sprint 5A/5B: the loss streak / wear budget lives in the RiskEngine (NET PnL after fees)
                gross, fees = self.group_pnl_breakdown(g)
                legs = [o for o in self._orders(g) if o.request.role is not LegRole.CLOSE]
                notional = sum((o.filled_notional for o in legs), ZERO) / TWO
                rt = RoundTripResult(g.group_id, gross, fees, entry_notional_usd=notional)
                streak = self.risk.record_round_trip(rt, now_ms=self.clock.now_ms())
                self.consecutive_losses = streak
                self._log(g, "round_trip", f"gross={gross} fees={fees} net={gross - fees} "
                                           f"wear_bps={rt.wear_bps} loss_streak={streak}")

    def group_pnl_breakdown(self, g: _Group) -> tuple[Decimal, Decimal]:
        """(gross price PnL, explicit fees) of a group, USD: gross = Σ sell notional − Σ buy notional."""
        gross = fees = ZERO
        for o in self._orders(g):
            gross += -Decimal(o.request.side.sign) * o.filled_notional
            fees += o.fees_usd
        return gross, fees

    def group_realized_pnl(self, g: _Group) -> Decimal:
        """SIMULATED NET realised PnL of a FLAT group: Σ sell notional − Σ buy notional − explicit fees (USD)."""
        gross, fees = self.group_pnl_breakdown(g)
        return gross - fees

    def marks(self, state: AggregatorState | None = None) -> dict[tuple[VenueId, str], Decimal]:
        st = state or self.state_fn()
        for (v, s), b in st.books.items():
            if b.best_bid is not None and b.best_ask is not None:
                self._marks[(v, s)] = (b.best_bid + b.best_ask) / TWO
        return dict(self._marks)

    def portfolio(self, state: AggregatorState | None = None) -> PortfolioState:
        return self.oms.positions.portfolio_state(self.marks(state), max(self.consecutive_losses,
                                                                          self.risk.consecutive_losses))

    def _expiry(self, venue: VenueId, tif: TimeInForce, now: int) -> int:
        if venue is VenueId.LIGHTER:
            # IOC stays NilOrderExpiry (0). Non-IOC is now+ahead, with ahead in [5 min, 28 d].
            return lighter_order_expiry(TimeInForce.IOC if tif is TimeInForce.IOC else TimeInForce.GTT, now,
                                        self.config.lighter_expiry_ahead_ms)
        if venue is VenueId.ARCUS:
            return now + self.config.arcus_gtt_ahead_ms          # goodTilTime required for every TIF
        return 0                                                  # HL: no expiry field on plain orders

    def _price(self, venue: VenueId, symbol: str, px: Decimal, side: Side) -> Decimal:
        """Round a protective limit onto the venue grid, never beyond the bound (buy down, sell up)."""
        lst = self.registry.listing(venue, symbol)
        assert lst is not None
        if venue is VenueId.HYPERLIQUID:
            szd = _decimals_of(lst.lot_size)
            return format_price(px, szd, rounding=ROUND_DOWN if side is Side.BUY else ROUND_CEILING)
        q = px / lst.tick_size
        steps = q.to_integral_value(rounding=ROUND_FLOOR if side is Side.BUY else ROUND_CEILING)
        return steps * lst.tick_size

    def _qty(self, venue: VenueId, symbol: str, qty: Decimal) -> Decimal:
        lst = self.registry.listing(venue, symbol)
        assert lst is not None
        if venue is VenueId.HYPERLIQUID:
            return format_size(qty, _decimals_of(lst.lot_size))
        return floor_to_step(qty, lst.lot_size)

    def _limit(self, venue: VenueId, symbol: str, side: Side, bps: Decimal, state: AggregatorState) -> Decimal | None:
        b = state.book(venue, symbol)
        if b is None or b.best_ask is None or b.best_bid is None:
            return None
        if side is Side.BUY:
            return max(b.best_ask, self._price(venue, symbol, b.best_ask * (ONE + bps / BPS), side))
        return min(b.best_bid, self._price(venue, symbol, b.best_bid * (ONE - bps / BPS), side))

    def _native(self, venue: VenueId, symbol: str) -> str:
        lst = self.registry.listing(venue, symbol)
        assert lst is not None
        return lst.native_symbol

    def _place(self, g: _Group, *, role: LegRole, leg: int, venue: VenueId, side: Side, qty: Decimal, price: Decimal,
               tif: TimeInForce, decision: RiskDecision, reduce_only: bool = False,
               order_type: OrderType = OrderType.LIMIT, submit: bool = True,
               expected_px: Decimal | None = None) -> OrderSnapshot | None:
        now = self.clock.now_ms()
        req = OrderRequest(intent_id=g.intent_id, group_id=g.group_id, role=role, leg=leg, attempt=g.attempts,
                           venue=venue, canonical_symbol=g.symbol, native_symbol=self._native(venue, g.symbol),
                           side=side, qty=qty, price=price, order_type=order_type, tif=tif,
                           risk_ref=decision.intent_id, reduce_only=reduce_only,
                           expiry_ms=self._expiry(venue, tif, now))
        res = self.oms.reserve(req, decision)
        if not res.ok or res.order is None:
            self._log(g, "reserve_failed", res.reason)
            return None
        if res.existing:
            return res.order
        self.expected_px[res.order.client_order_id] = expected_px if expected_px is not None else price
        if submit and not self.oms.submit(res.order.client_order_id):
            self.oms.abandon(res.order.client_order_id, "submit not durable")
            self._log(g, "submit_failed", res.order.client_order_id)
            return None
        return self.oms.get(res.order.client_order_id)

    # ------------------------------------------------------------------ exposure / invariant
    def _orders(self, g: _Group) -> tuple[OrderSnapshot, ...]:
        return self.oms.orders_for_group(g.group_id)

    def exposure(self, g: _Group) -> Decimal:
        """Signed base exposure E (see module docstring): confirmed primary fills + committed non-primary orders."""
        e = ZERO
        for o in self._orders(g):
            s = Decimal(o.request.side.sign)
            if o.request.role is LegRole.PRIMARY:
                e += s * o.filled_qty
            else:
                e += s * (o.filled_qty + o.open_qty)
        return e

    def confirmed_position(self, g: _Group, venue: VenueId) -> Decimal:
        return sum((Decimal(o.request.side.sign) * o.filled_qty for o in self._orders(g) if o.venue is venue), ZERO)

    def unrealized_close_bps(self, group_id: str, state: AggregatorState) -> Decimal | None:
        """Estimated round-trip net bps if closed now (Arcus maker touch when maker_first, else taker VWAP)."""
        g = self.groups.get(group_id)
        if g is None or g.status is not GroupStatus.OPEN:
            return None
        orders = self._orders(g)
        entry_cf = sum((-Decimal(o.request.side.sign) * o.filled_notional for o in orders), ZERO)
        entry_fees = sum((o.fees_usd for o in orders), ZERO)
        leg_notional = sum((o.filled_notional for o in orders), ZERO) / TWO
        if leg_notional <= ZERO:
            return None
        close_cf = ZERO
        for v in (g.buy_venue, g.sell_venue):
            pos = self.confirmed_position(g, v)
            if pos == ZERO:
                continue
            book = state.book(v, g.symbol)
            if book is None:
                return None
            side = Side.SELL if pos > ZERO else Side.BUY
            if self._close_uses_maker_first(g) and v is VenueId.ARCUS:
                px = book.best_ask if side is Side.SELL else book.best_bid
                if px is None:
                    return None
            else:
                walk = vwap_for_base(book.bids if side is Side.SELL else book.asks, abs(pos))
                if walk is None:
                    return None
                px = walk.vwap
            close_cf += -Decimal(side.sign) * abs(pos) * px
        return (entry_cf + close_cf - entry_fees) / leg_notional * BPS

    def hedge_accounting(self, g: _Group) -> tuple[Decimal, Decimal]:
        """(confirmed primary filled, already hedged incl. in-flight) for MAKER_TAKER groups."""
        prim = sum((o.filled_qty for o in self._orders(g) if o.request.role is LegRole.PRIMARY), ZERO)
        hedged = sum((o.filled_qty + o.open_qty for o in self._orders(g)
                      if o.request.role in (LegRole.HEDGE, LegRole.EMERGENCY)), ZERO)
        return prim, hedged

    def _check_invariant(self, g: _Group, before: Decimal, delta: Decimal) -> None:
        after = before + delta
        if before == ZERO or abs(after) >= abs(before) or (after != ZERO and (after > ZERO) != (before > ZERO)):
            raise HedgeInvariantViolation(f"{g.group_id}: exposure {before} + order {delta} = {after} (over-hedge)")
        if g.flow is Flow.MAKER_TAKER:
            prim, hedged = self.hedge_accounting(g)
            if hedged + abs(delta) > prim:
                raise HedgeInvariantViolation(f"{g.group_id}: hedged {hedged} + {abs(delta)} > confirmed {prim}")

    def _reduce(self, g: _Group, role: LegRole, venue: VenueId, qty: Decimal, slip_bps: Decimal,
                state: AggregatorState, *, reduce_only: bool, ref: Decimal | None = None) -> OrderSnapshot | None:
        """Place a risk-reducing IOC that moves E toward zero (hedge / repair / emergency / close)."""
        e = self.exposure(g) if role is not LegRole.CLOSE else self._close_exposure(g, venue)
        side = Side.SELL if e > ZERO else Side.BUY
        q = self._qty(venue, g.symbol, min(qty, abs(e)))
        if q <= ZERO:
            g.dust = abs(e)
            return None
        delta = Decimal(side.sign) * q
        if role is not LegRole.CLOSE:
            self._check_invariant(g, e, delta)
        dec = self.risk.evaluate_risk_reducing(f"{g.group_id}:{role.value}:{len(self._orders(g))}", venue=venue,
                                               symbol=g.symbol, exposure_before=e, delta=delta,
                                               aggregator_state=state)
        if not dec.approved:
            self._log(g, f"{role.value.lower()}_refused", ",".join(dec.reject_reasons))
            return None
        if ref is not None:
            lim = self._price(venue, g.symbol, ref * (ONE + slip_bps / BPS) if side is Side.BUY
                              else ref * (ONE - slip_bps / BPS), side)
        else:
            lim = self._limit(venue, g.symbol, side, slip_bps, state)
        if lim is None:
            self._log(g, f"{role.value.lower()}_no_book", venue.name)
            return None
        g.attempts += 1
        book = state.book(venue, g.symbol)
        walk = None if book is None else vwap_for_base(book.asks if side is Side.BUY else book.bids, q)
        exp = ref if ref is not None else (walk.vwap if walk is not None else lim)
        return self._place(g, role=role, leg=len(self._orders(g)), venue=venue, side=side, qty=q, price=lim,
                           tif=TimeInForce.IOC, decision=dec, reduce_only=reduce_only, expected_px=exp)

    def _close_exposure(self, g: _Group, venue: VenueId) -> Decimal:
        pos = ZERO
        for o in self._orders(g):
            if o.venue is venue:
                pos += Decimal(o.request.side.sign) * (o.filled_qty + (o.open_qty if o.request.role is not
                                                                       LegRole.PRIMARY else ZERO))
        return pos

    # ------------------------------------------------------------------ opening
    def open(self, opp: Opportunity, flow: Flow | None = None) -> OpenResult:
        now = self.clock.now_ms()
        state = self.state_fn()
        self._n += 1
        intent_id = f"{opp.canonical_symbol}:{opp.pair.a.value}-{opp.pair.b.value}:{now}:{self._n}"
        intent = TradeIntent.from_opportunity(opp, intent_id, now)
        flow = flow or (Flow.DUAL_IOC if opp.execution_mode is ExecutionMode.DUAL_TAKER else Flow.MAKER_TAKER)
        decision = self.risk.evaluate(intent, state, self.portfolio(state), self.peg_fn())
        if not decision.approved:
            self.rejected.append(decision)
            self._log(None, "risk_reject", f"{intent_id}: {','.join(decision.reject_reasons)}")
            return OpenResult(False, decision, reason=",".join(decision.reject_reasons))
        maker = opp.execution_mode.maker_venue(opp.pair) if flow is Flow.MAKER_TAKER else None
        if flow is Flow.MAKER_TAKER and maker is None:
            raise ValueError("MAKER_TAKER needs a maker execution mode")
        hedge = None if maker is None else opp.pair.other(maker)
        hedge_ref = ZERO
        if hedge is not None:
            hedge_ref = opp.open_sell_vwap if hedge is opp.sell_venue else opp.open_buy_vwap  # type: ignore[assignment]
        g = _Group(f"g-{intent_id}", intent_id, opp.canonical_symbol, opp.pair, flow, opp.buy_venue, opp.sell_venue,
                   maker, hedge, opp.base_qty, GroupStatus.OPENING, now, now, hedge_ref=hedge_ref or ZERO,
                   theoretical_spread_bps=opp.open_spread_bps or ZERO, theoretical_net_bps=opp.net_bps or ZERO)
        if flow is Flow.MAKER_TAKER:
            g.maker_deadline_ms = now + self.config.maker_timeout_ms
        self.groups[g.group_id] = g
        self._persist(g)
        orders = self._open_orders(g, opp, decision, state)
        if orders is None:
            self._set(g, GroupStatus.ABORTED, "could not reserve every leg (nothing sent)")
            return OpenResult(False, decision, g.group_id, "reserve failed")
        for o in orders:                                  # every leg durable first, then send
            if not self.oms.submit(o.client_order_id):
                self.oms.abandon(o.client_order_id, "submit not durable")
        self._log(g, "opened", f"{flow.value} qty={opp.base_qty}")
        return OpenResult(True, decision, g.group_id)

    def _open_orders(self, g: _Group, opp: Opportunity, decision: RiskDecision,
                     state: AggregatorState) -> list[OrderSnapshot] | None:
        legs: list[tuple[VenueId, Side, Decimal, TimeInForce, Decimal | None]] = []
        if g.flow is Flow.DUAL_IOC:
            for v, side, exp in ((opp.buy_venue, Side.BUY, opp.open_buy_vwap),
                                 (opp.sell_venue, Side.SELL, opp.open_sell_vwap)):
                lim = self._limit(v, g.symbol, side, self.config.taker_limit_slippage_bps, state)
                if lim is None:
                    return None
                legs.append((v, side, lim, TimeInForce.IOC, exp))
        else:
            assert g.primary_venue is not None
            v = g.primary_venue
            side = Side.BUY if v is opp.buy_venue else Side.SELL
            b = state.book(v, g.symbol)
            if b is None or b.best_bid is None or b.best_ask is None:
                return None
            px = b.best_bid if side is Side.BUY else b.best_ask
            legs.append((v, side, px, TimeInForce.POST_ONLY, px))
        placed: list[OrderSnapshot] = []
        for i, (v, side, px, tif, exp) in enumerate(legs):
            o = self._place(g, role=LegRole.PRIMARY, leg=i, venue=v, side=side, qty=opp.base_qty, price=px, tif=tif,
                            decision=decision, submit=False, expected_px=exp)
            if o is None:
                for p in placed:
                    self.oms.abandon(p.client_order_id, "sibling leg reserve failed")
                return None
            placed.append(o)
        return placed

    # ------------------------------------------------------------------ closing
    def close(self, group_id: str, *, soft: bool = False) -> bool:
        g = self.groups[group_id]
        if g.status is not GroupStatus.OPEN:
            return False
        g.close_soft = soft
        self._set(g, GroupStatus.CLOSING, "soft close requested" if soft else "close requested")
        self._close_round(g, self.state_fn())
        return True

    def _close_uses_maker_first(self, g: _Group) -> bool:
        return self.config.close_mode == "maker_first" and VenueId.ARCUS in (g.buy_venue, g.sell_venue)

    def _close_round(self, g: _Group, state: AggregatorState) -> None:
        g.close_rounds += 1
        if self._close_uses_maker_first(g) and g.close_phase != "taker_fallback":
            self._close_round_maker_first(g, state)
            return
        for v in (g.buy_venue, g.sell_venue):
            pos = self._close_exposure(g, v)
            if pos != ZERO:
                self._reduce(g, LegRole.CLOSE, v, abs(pos), self.config.taker_limit_slippage_bps, state,
                             reduce_only=True)

    def _close_round_maker_first(self, g: _Group, state: AggregatorState) -> None:
        """Post a reduce-only POST_ONLY close on Arcus; Lighter is hedged synchronously off confirmed fills."""
        pos = self._close_exposure(g, VenueId.ARCUS)
        if pos == ZERO:
            # only the other venue still has residual — taker it
            other = g.pair.other(VenueId.ARCUS)
            opos = self._close_exposure(g, other)
            if opos != ZERO:
                self._reduce(g, LegRole.CLOSE, other, abs(opos), self.config.taker_limit_slippage_bps, state,
                             reduce_only=True)
            return
        side = Side.SELL if pos > ZERO else Side.BUY
        book = state.book(VenueId.ARCUS, g.symbol)
        if book is None or book.best_bid is None or book.best_ask is None:
            # cannot post a maker — fall back immediately
            g.close_phase = "taker_fallback"
            self._close_round(g, state)
            return
        px = book.best_ask if side is Side.SELL else book.best_bid
        q = self._qty(VenueId.ARCUS, g.symbol, abs(pos))
        if q <= ZERO:
            g.dust = abs(pos)
            return
        delta = Decimal(side.sign) * q
        dec = self.risk.evaluate_risk_reducing(f"{g.group_id}:CLOSE_MAKER:{len(self._orders(g))}",
                                               venue=VenueId.ARCUS, symbol=g.symbol, exposure_before=pos,
                                               delta=delta, aggregator_state=state)
        if not dec.approved:
            self._log(g, "close_maker_refused", ",".join(dec.reject_reasons))
            g.close_phase = "taker_fallback"
            self._close_round(g, state)
            return
        g.attempts += 1
        other = g.pair.other(VenueId.ARCUS)
        obook = state.book(other, g.symbol)
        hedge_side = Side.BUY if side is Side.SELL else Side.SELL
        owalk = None if obook is None else vwap_for_base(
            obook.bids if hedge_side is Side.SELL else obook.asks, q)
        g.close_hedge_ref = ZERO if owalk is None else owalk.vwap
        o = self._place(g, role=LegRole.CLOSE, leg=len(self._orders(g)), venue=VenueId.ARCUS, side=side,
                        qty=q, price=px, tif=TimeInForce.POST_ONLY, decision=dec, reduce_only=True,
                        expected_px=px)
        if o is None:
            g.close_phase = "taker_fallback"
            self._close_round(g, state)
            return
        g.close_phase = "maker"
        g.close_deadline_ms = self.clock.now_ms() + self.config.maker_timeout_ms
        self._log(g, "close_maker", f"Arcus {side.value} {q} @ {px}")

    # ------------------------------------------------------------------ main loop step
    def step(self) -> None:
        """One deterministic iteration at the clock's now: apply venue events, timeouts, reconcile, drive groups."""
        self.oms.pump()
        self.oms.check_timeouts()
        for o in list(self.oms.open_orders()):
            if o.status is OrderStatus.UNKNOWN_RECONCILING:
                self.oms.reconcile(o.client_order_id)
        state = self.state_fn()
        self.marks(state)
        for g in list(self.groups.values()):
            if g.status in ACTIVE:
                self._drive(g, state)

    def _hedge_failure(self, g: _Group, why: str, state: AggregatorState) -> None:
        self.hedge_failures += 1
        self._log(g, "one_leg_failure", why)
        self.risk.pause_pair(g.pair, f"{g.group_id}: {why}", symbol=g.symbol)
        if self.hedge_failures >= self.config.max_hedge_failures:
            self.risk.kill_switch.engage(f"{self.hedge_failures} one-leg failures (last: {why})")
        self._set(g, GroupStatus.EMERGENCY, why)
        for o in self._orders(g):
            if o.request.role is LegRole.PRIMARY and o.status in (OrderStatus.ACKED, OrderStatus.PARTIALLY_FILLED):
                self.oms.request_cancel(o.client_order_id, "emergency")
        self._flatten(g, state)

    def _flatten(self, g: _Group, state: AggregatorState) -> None:
        e = self.exposure(g)
        if e == ZERO:
            return
        venue = self._excess_venue(g, e)
        o = self._reduce(g, LegRole.EMERGENCY, venue, abs(e), self.config.emergency_limit_slippage_bps, state,
                         reduce_only=True)
        if o is None and self._qty(venue, g.symbol, abs(e)) > ZERO:
            self.risk.kill_switch.engage(f"{g.group_id}: emergency flatten on {venue.name} refused")
            self._log(g, "kill_switch", "emergency flatten refused")

    def _excess_venue(self, g: _Group, e: Decimal) -> VenueId:
        if g.flow is Flow.MAKER_TAKER:
            assert g.primary_venue is not None
            return g.primary_venue
        return g.buy_venue if e > ZERO else g.sell_venue

    def _drive(self, g: _Group, state: AggregatorState) -> None:
        orders = self._orders(g)
        open_orders = [o for o in orders if not o.terminal]
        now = self.clock.now_ms()
        if g.status is GroupStatus.EMERGENCY:
            for o in orders:
                if o.request.role is LegRole.EMERGENCY and o.terminal and o.remaining_qty > ZERO \
                        and o.client_order_id not in g.notes:
                    g.notes.append(o.client_order_id)
                    self.risk.kill_switch.engage(f"{g.group_id}: emergency flatten {o.status.value} with remainder")
            if not any(o.request.role is LegRole.EMERGENCY and not o.terminal for o in orders):
                if self.exposure(g) != ZERO and not self.risk.kill_switch.engaged:
                    self._flatten(g, state)               # late primary fills (cancel race) are flattened too
            if not open_orders and self.exposure(g) == ZERO:
                hedged = any(self.confirmed_position(g, v) != ZERO for v in (g.buy_venue, g.sell_venue))
                self._set(g, GroupStatus.OPEN if hedged else GroupStatus.FLATTENED, "emergency complete")
            return
        if g.status is GroupStatus.OPENING and g.flow is Flow.MAKER_TAKER:
            self._drive_maker_taker(g, state, orders, now)
        elif g.status is GroupStatus.OPENING:
            self._drive_dual(g, state, orders)
        elif g.status is GroupStatus.CLOSING:
            self._drive_close(g, state, orders)

    def _failed_hedges(self, g: _Group, orders: tuple[OrderSnapshot, ...]) -> list[OrderSnapshot]:
        return [o for o in orders if o.request.role in (LegRole.HEDGE, LegRole.REPAIR) and o.terminal
                and o.remaining_qty > ZERO and o.client_order_id not in g.notes]

    def _drive_maker_taker(self, g: _Group, state: AggregatorState, orders: tuple[OrderSnapshot, ...],
                           now: int) -> None:
        assert g.hedge_venue is not None and g.primary_venue is not None
        prim = [o for o in orders if o.request.role is LegRole.PRIMARY]
        for f in self._failed_hedges(g, orders):
            g.notes.append(f.client_order_id)
            if f.status is OrderStatus.REJECTED and f.reason.startswith("not found") and f.filled_qty == ZERO \
                    and not any(n.startswith("retried:") for n in g.notes):
                g.notes.append(f"retried:{f.client_order_id}")
                self._log(g, "hedge_retry", "hedge proven absent at venue; retry once")
                continue
            self._hedge_failure(g, f"hedge {f.status.value}: {f.reason}", state)
            return
        hedge_health = state.leg_health(g.hedge_venue, g.symbol)
        for p in prim:
            if p.status in (OrderStatus.ACKED, OrderStatus.PARTIALLY_FILLED):
                if now >= g.maker_deadline_ms:
                    self.oms.request_cancel(p.client_order_id, "maker timeout")
                elif self.risk.kill_switch.engaged:
                    self.oms.request_cancel(p.client_order_id, "kill switch")
                elif hedge_health is not VenueHealth.HEALTHY:
                    self.oms.request_cancel(p.client_order_id, f"hedge venue {hedge_health.value}")
                elif (self.config.maker_cancel_drift_bps is not None
                      or self.config.maker_min_keep_net_bps is not None) and g.hedge_ref > ZERO:
                    hedge_side = Side.BUY if p.request.side is Side.SELL else Side.SELL
                    book = state.book(g.hedge_venue, g.symbol)
                    rem = p.remaining_qty if p.remaining_qty > ZERO else g.target_qty
                    walk = None if book is None else vwap_for_base(
                        book.bids if hedge_side is Side.SELL else book.asks, rem)
                    drift = None if walk is None else (
                        (g.hedge_ref - walk.vwap) / g.hedge_ref * BPS if hedge_side is Side.SELL
                        else (walk.vwap - g.hedge_ref) / g.hedge_ref * BPS)
                    why = _maker_cancel_reason(
                        drift, g.theoretical_net_bps,
                        self.config.maker_cancel_drift_bps,
                        self.config.maker_min_keep_net_bps,
                    )
                    if why is not None:
                        self.oms.request_cancel(p.client_order_id, why)
        e = self.exposure(g)
        if e != ZERO:
            qty = self._qty(g.hedge_venue, g.symbol, abs(e))
            lst = self.registry.listing(g.hedge_venue, g.symbol)
            assert lst is not None
            if qty > ZERO and qty * g.hedge_ref >= lst.min_notional:
                hedge_side = Side.SELL if e > ZERO else Side.BUY
                book = state.book(g.hedge_venue, g.symbol)
                if state.leg_health(g.hedge_venue, g.symbol) is VenueHealth.UNHEALTHY or book is None:
                    self._hedge_failure(g, f"hedge venue {g.hedge_venue.name} unavailable", state)
                    return
                walk = vwap_for_base(book.bids if hedge_side is Side.SELL else book.asks, qty)
                slip = None if walk is None else (
                    (g.hedge_ref - walk.vwap) / g.hedge_ref * BPS if hedge_side is Side.SELL
                    else (walk.vwap - g.hedge_ref) / g.hedge_ref * BPS)
                if slip is None or slip > self.config.hedge_max_slippage_bps:
                    self._hedge_failure(g, f"hedge slippage {slip.quantize(Decimal('0.01'))} bps > "
                                          f"{self.config.hedge_max_slippage_bps} bps"
                                        if slip is not None else "hedge depth insufficient", state)
                    return
                o = self._reduce(g, LegRole.HEDGE, g.hedge_venue, qty, self.config.hedge_max_slippage_bps, state,
                                 reduce_only=False, ref=g.hedge_ref)
                if o is None:                               # refused by risk / no durable reservation
                    self._hedge_failure(g, "hedge refused", state)
                    return
            elif qty > ZERO or e != ZERO:
                g.dust = abs(e)
        orders = self._orders(g)
        if all(o.terminal for o in orders):
            e = self.exposure(g)
            if e != ZERO:                                   # dust / below-minimum remainder: flatten reduce-only
                self._log(g, "dust_flatten", str(e))
                self._set(g, GroupStatus.EMERGENCY, f"residual {e} below hedge lot / min notional")
                self._flatten(g, state)
                return
            filled = any(o.filled_qty > ZERO for o in orders if o.request.role is LegRole.PRIMARY)
            self._set(g, GroupStatus.OPEN if filled else GroupStatus.ABORTED,
                      "hedged" if filled else "primary not filled")

    def _drive_dual(self, g: _Group, state: AggregatorState, orders: tuple[OrderSnapshot, ...]) -> None:
        if any(not o.terminal for o in orders):
            return
        for f in self._failed_hedges(g, orders):
            g.notes.append(f.client_order_id)
            self._hedge_failure(g, f"repair {f.status.value}: {f.reason}", state)
            return
        e = self.exposure(g)
        if e == ZERO:
            filled = any(o.filled_qty > ZERO for o in orders)
            self._set(g, GroupStatus.OPEN if filled else GroupStatus.ABORTED,
                      "balanced" if filled else "no fill on either leg")
            return
        lag = g.sell_venue if e > ZERO else g.buy_venue          # top up the lagging leg
        if state.leg_health(lag, g.symbol) is not VenueHealth.HEALTHY or g.attempts > 2:
            self._hedge_failure(g, f"repair impossible on {lag.name}", state)
            return
        o = self._reduce(g, LegRole.REPAIR, lag, abs(e), self.config.hedge_max_slippage_bps, state,
                         reduce_only=False)
        if o is None:
            self._hedge_failure(g, "repair refused", state)

    def _close_residual(self, g: _Group) -> Decimal:
        """Signed residual = Σ confirmed venue positions (target 0 when flat / delta-neutral)."""
        return self.confirmed_position(g, g.buy_venue) + self.confirmed_position(g, g.sell_venue)

    def _inflight_close(self, g: _Group, venue: VenueId) -> Decimal:
        return sum((Decimal(o.request.side.sign) * o.open_qty for o in self._orders(g)
                    if o.venue is venue and o.request.role is LegRole.CLOSE and not o.terminal), ZERO)

    def _drive_close(self, g: _Group, state: AggregatorState, orders: tuple[OrderSnapshot, ...]) -> None:
        if self._close_uses_maker_first(g) and g.close_phase == "maker":
            self._drive_close_maker_first(g, state, orders)
            return
        if any(not o.terminal for o in orders):
            return
        pa, pb = self.confirmed_position(g, g.buy_venue), self.confirmed_position(g, g.sell_venue)
        if pa == ZERO and pb == ZERO:
            self._set(g, GroupStatus.CLOSED, "flat")
            return
        if g.close_rounds >= self.config.max_close_rounds:
            self.risk.pause_pair(g.pair, f"{g.group_id}: close incomplete", symbol=g.symbol)
            self._set(g, GroupStatus.EMERGENCY, f"close incomplete after {g.close_rounds} rounds")
            self._flatten(g, state)
            return
        self._close_round(g, state)

    def _drive_close_maker_first(self, g: _Group, state: AggregatorState, orders: tuple[OrderSnapshot, ...]) -> None:
        """Hedge Lighter off confirmed Arcus close fills (never over-hedge); timeout -> taker fallback."""
        now = self.clock.now_ms()
        makers = [o for o in orders if o.request.role is LegRole.CLOSE and o.venue is VenueId.ARCUS
                  and o.request.tif is TimeInForce.POST_ONLY and not o.terminal]
        other_v = g.pair.other(VenueId.ARCUS)
        for o in makers:
            if now >= g.close_deadline_ms:
                self.oms.request_cancel(o.client_order_id, "maker timeout")
            elif self.config.maker_cancel_drift_bps is not None and g.close_hedge_ref > ZERO:
                hedge_side = Side.BUY if o.request.side is Side.SELL else Side.SELL
                obook = state.book(other_v, g.symbol)
                rem = o.remaining_qty if o.remaining_qty > ZERO else o.request.qty
                walk = None if obook is None else vwap_for_base(
                    obook.bids if hedge_side is Side.SELL else obook.asks, rem)
                drift = None if walk is None else (
                    (g.close_hedge_ref - walk.vwap) / g.close_hedge_ref * BPS if hedge_side is Side.SELL
                    else (walk.vwap - g.close_hedge_ref) / g.close_hedge_ref * BPS)
                if drift is None or drift > self.config.maker_cancel_drift_bps:
                    why = (f"close hedge drift {drift.quantize(Decimal('0.01'))} bps > "
                           f"{self.config.maker_cancel_drift_bps} bps"
                           if drift is not None else "close hedge depth insufficient")
                    self.oms.request_cancel(o.client_order_id, why)
        # residual after confirmed fills: close the other venue (Lighter, or HL) by the same amount
        other = g.pair.other(VenueId.ARCUS)
        residual = self.confirmed_position(g, VenueId.ARCUS) + self.confirmed_position(g, other)
        residual += self._inflight_close(g, other)
        if residual != ZERO:
            qty = self._qty(other, g.symbol, abs(residual))
            if qty > ZERO:
                # exposure_before for risk-reducing is the other venue's position
                o = self._reduce(g, LegRole.CLOSE, other, qty, self.config.taker_limit_slippage_bps, state,
                                 reduce_only=True)
                if o is None and state.leg_health(other, g.symbol) is VenueHealth.UNHEALTHY:
                    self._log(g, "close_hedge_unavailable", other.name)
        # once every live order is done, either finish, fallback, or start another maker round
        if any(not o.terminal for o in self._orders(g)):
            return
        pa, pb = self.confirmed_position(g, g.buy_venue), self.confirmed_position(g, g.sell_venue)
        if pa == ZERO and pb == ZERO:
            self._set(g, GroupStatus.CLOSED, "flat")
            return
        # soft take-profit close canceled with 0 close fills -> revert to OPEN instead of taker fallback
        if g.close_soft and not any(o.filled_qty > ZERO for o in self._orders(g) if o.request.role is LegRole.CLOSE):
            g.close_soft = False
            g.close_rounds = max(0, g.close_rounds - 1)
            self._set(g, GroupStatus.OPEN, "soft close canceled without fill")
            return
        # maker timed out or was canceled with remainder — taker the rest (and the matching other-venue size)
        if g.close_rounds >= self.config.max_close_rounds:
            self.risk.pause_pair(g.pair, f"{g.group_id}: close incomplete", symbol=g.symbol)
            self._set(g, GroupStatus.EMERGENCY, f"close incomplete after {g.close_rounds} rounds")
            self._flatten(g, state)
            return
        self._log(g, "close_taker_fallback", "Arcus maker done with residual; IOC remainder")
        g.close_phase = "taker_fallback"
        self._close_round(g, state)

    # ------------------------------------------------------------------ recovery
    def recover(self) -> None:
        """Rebuild groups from the OMS store after a restart (hedge needs are recomputed from persisted orders)."""
        for rec in self.oms.groups.values():
            kv = dict(x.split("=", 1) for x in rec.detail.split(";") if "=" in x)
            a, b = (VenueId(x) for x in kv["pair"].split(","))
            g = _Group(rec.group_id, rec.intent_id, rec.canonical_symbol, Pair(a, b), Flow(rec.flow), rec.buy_venue,
                       rec.sell_venue, rec.primary_venue, rec.hedge_venue, rec.target_qty, GroupStatus(rec.status),
                       rec.created_ms, rec.updated_ms, hedge_ref=Decimal(kv["hedge_ref"]),
                       maker_deadline_ms=int(kv["deadline"]), theoretical_spread_bps=Decimal(kv["spread"]),
                       theoretical_net_bps=Decimal(kv["net"]), attempts=int(kv["attempts"]),
                       close_rounds=int(kv["close_rounds"]))
            self.groups[g.group_id] = g
            self._n = max(self._n, len(self.groups))
        self._log(None, "recovered", f"{len(self.groups)} groups, {len(self.oms.open_orders())} open orders")


def _decimals_of(step: Decimal) -> int:
    exp = step.normalize().as_tuple().exponent
    assert isinstance(exp, int)
    return max(0, -exp)


__all__ = ["ACTIVE", "CoordinatorConfig", "Flow", "GroupStatus", "HedgeInvariantViolation", "OpenResult",
           "PairCoordinator"]
