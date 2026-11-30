"""Three-pair net-edge evaluator and opportunity ranking (PURE: no account / risk gating, no I/O, no clock reads).

For every canonical symbol, every pair in {ARCUS↔LIGHTER, HYPERLIQUID↔LIGHTER, ARCUS↔HYPERLIQUID} whose two legs
are HEALTHY (aggregator state) and not SPEC_MISMATCH (registry), and both directions (buy X / sell Y):

Sizing and prices (never a mid as an execution price):
* ``base`` = base quantity bought by spending exactly ``Q`` (USD) on X's asks (VWAP walk by notional), floored to the
  coarser lot size of the two legs; both legs trade the same ``base`` (delta-neutral in base units).
* ``open_buy`` = VWAP of buying ``base`` on X asks, ``open_sell`` = VWAP of selling ``base`` on Y bids,
  ``close_sell`` = VWAP of selling ``base`` on X bids, ``close_buy`` = VWAP of buying ``base`` on Y asks.
  Any leg that the visible depth cannot fill -> ``INSUFFICIENT_DEPTH``; below a venue ``min_notional`` ->
  ``BELOW_MIN_NOTIONAL``.

Cost terms (all bps):
* ``fair_V`` = (bid VWAP + ask VWAP) / 2 for ``base`` on venue V (the Q-depth "fair" price; used only as a reference
  for basis and crossing cost, never as a fill price).
* ``open_spread`` = (open_sell − open_buy) / ref, ref = (open_sell + open_buy) / 2.
* ``open_cross`` = ((open_buy − fair_X)/fair_X + (fair_Y − open_sell)/fair_Y) × 10⁴; ``close_cross`` likewise for the
  unwind (fair_X − close_sell, close_buy − fair_Y).
* ``fees`` = 2 × (taker_X + taker_Y) (open + close, both legs taker; Lighter tier from the registry).
* ``slippage`` = 2 × (slip_X + slip_Y), ``slip_V`` = configured expected execution slippage per trade (default 0.5 bps
  -> 2.0 bps per round trip of a pair, the Sprint 3A "conservative 2.0 bps" assumption).
* ``latency_penalty`` = ``latency_bps_per_ms`` × Σ over the 4 taker trades of (venue taker speed bump ms + configured
  network latency ms). Linear adverse-move cost of the time a taker order is exposed before it reaches the book.
  Default 0.01 bps/ms (Lighter Standard: 2 × 300 ms = 6 bps; Premium: 2 × 140 ms = 2.8 bps).
  [待标定] — calibrate from the Tokyo latency probe + Sprint 3B/RTH adverse-selection data.
* ``basis_now`` = (fair_Y − fair_X) / mean(fair_X, fair_Y) × 10⁴; ``basis_center`` = rolling median of that basis
  (supplied by :class:`BasisTracker` — samples strictly before ``now``), sign-aligned to the direction.
  ``basis_dispersion`` = rolling median absolute deviation (MAD) of the basis.

Results:
* ``net_bps`` = open_spread − close_cross − basis_center − fees − slippage − latency_penalty
  (the edge is only the deviation of the CURRENT basis from its rolling centre; a persistent structural offset —
  e.g. Arcus crypto oracle ≈ −13 bps vs HL/Lighter — is not profit).
* ``risk_adjusted_net_bps`` = net_bps − ``risk_aversion`` × basis_dispersion.
* ``round_trip_wear_bps`` = open_cross + close_cross + fees + slippage + latency_penalty (direction-free cost of
  opening AND closing a delta-neutral hedge; identity: net ≈ (basis_now − basis_center) − wear).

Views: ``ARBITRAGE`` = status OK, sorted by risk_adjusted_net_bps DESC; ``LOW_WEAR_HEDGE`` = best (lowest-wear)
direction per (symbol, pair, Q, execution mode) among OK / BASIS_WARMUP rows, sorted by round_trip_wear_bps ASC.

Execution modes (Sprint 4B, ``EvaluatorConfig.execution_modes``; default ``(DUAL_TAKER,)`` = the model above):

* ``DUAL_TAKER`` — both legs taker on open and on close (4 taker trades), as above.
* ``MAKER_A_TAKER_B`` / ``MAKER_B_TAKER_A`` — the maker venue (canonical leg ``a`` / ``b`` of the pair) rests a
  post-only order AT ITS OWN TOUCH (maker buy at its best bid / maker sell at its best ask, on open and on close); the
  other venue hedges with a taker order only after the maker fill is confirmed. Per round trip: 2 maker trades +
  2 taker trades. Then
  - prices: maker legs = touch price (a resting order fills at its own limit, never a VWAP walk); taker legs = VWAP
    of ``base`` through visible depth (as above). ``base`` = Q / maker best bid (maker buys) or the taker ask walk
    (taker buys), floored to the coarser lot;
  - ``fees`` = 2 × (maker_fee(maker venue) + taker_fee(taker venue)); fee rates come from the registry tier unless
    overridden by measured values in ``maker_fee_bps`` / ``taker_fee_bps`` (e.g. Arcus equity maker 0 + Lighter
    Standard taker 0 = 0 bps explicit);
  - ``slippage`` = 2 × (maker_adverse_bps(maker venue) + slip(taker venue)) — a resting fill pays no crossing
    slippage but suffers adverse selection; ``maker_adverse_bps_per_trade`` default 0.5 bps is a PLACEHOLDER
    [待标定] (RTH adverse-selection recording, Sprint 3B plan);
  - ``latency_penalty`` = Σ over the 2 HEDGE taker trades of coef(taker venue) × (maker-venue fill-report latency =
    its network ms + taker-venue speed bump + taker-venue network ms). Only taker trades carry a speed bump; the
    maker leg's own bump (Lighter maker/post-only = 0 ms on every tier) delays queue entry only and is not charged.
    ``coef`` = ``latency_bps_per_ms_by_venue[taker venue]`` if configured (measured), else ``latency_bps_per_ms``.
* In ``DUAL_TAKER`` the per-venue coefficient applies to each venue's two taker trades in the same way.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Iterable, Mapping, Sequence

from trader_core.aggregator import AggregatorState
from trader_core.dec import BPS, TWO, ZERO, floor_to_step
from trader_core.models import (BookView, ExecutionMode, FeeTier, OpportunityStatus, OrderLevel, Opportunity, Pair,
                                VenueId)
from trader_core.registry import InstrumentRegistry


class View(StrEnum):
    ARBITRAGE = "ARBITRAGE"
    LOW_WEAR_HEDGE = "LOW_WEAR_HEDGE"


@dataclass(frozen=True)
class EvaluatorConfig:
    slippage_bps_per_trade: Mapping[VenueId, Decimal] = field(default_factory=lambda: MappingProxyType(
        {v: Decimal("0.5") for v in VenueId}))
    network_latency_ms: Mapping[VenueId, int] = field(default_factory=lambda: MappingProxyType(
        {v: 0 for v in VenueId}))
    latency_bps_per_ms: Decimal = Decimal("0.01")
    risk_aversion: Decimal = Decimal(1)
    # ---- Sprint 4B: execution modes + measured per-venue overrides (empty mapping = registry / global default)
    execution_modes: tuple[ExecutionMode, ...] = (ExecutionMode.DUAL_TAKER,)
    maker_fee_bps: Mapping[VenueId, Decimal] = field(default_factory=lambda: MappingProxyType({}))
    taker_fee_bps: Mapping[VenueId, Decimal] = field(default_factory=lambda: MappingProxyType({}))
    maker_adverse_bps_per_trade: Mapping[VenueId, Decimal] = field(default_factory=lambda: MappingProxyType(
        {v: Decimal("0.5") for v in VenueId}))
    latency_bps_per_ms_by_venue: Mapping[VenueId, Decimal] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not self.execution_modes or not all(isinstance(m, ExecutionMode) for m in self.execution_modes):
            raise ValueError("execution_modes must be a non-empty tuple of ExecutionMode")
        for name in ("maker_fee_bps", "taker_fee_bps", "maker_adverse_bps_per_trade", "latency_bps_per_ms_by_venue",
                     "slippage_bps_per_trade"):
            for v, x in getattr(self, name).items():
                if not isinstance(x, Decimal) or not x.is_finite():
                    raise TypeError(f"EvaluatorConfig.{name}[{v}] must be a finite Decimal")

    def maker_fee(self, venue: VenueId, tier_bps: Decimal) -> Decimal:
        return self.maker_fee_bps.get(venue, tier_bps)

    def taker_fee(self, venue: VenueId, tier_bps: Decimal) -> Decimal:
        return self.taker_fee_bps.get(venue, tier_bps)

    def latency_coef(self, venue: VenueId) -> Decimal:
        return self.latency_bps_per_ms_by_venue.get(venue, self.latency_bps_per_ms)


@dataclass(frozen=True)
class BasisStats:
    center_bps: Decimal | None            # rolling median of (fair_b − fair_a) / ref for pair (a, b) — pair order
    dispersion_bps: Decimal | None        # rolling MAD
    samples: int


class BasisTracker:
    """Rolling median / MAD of the Q-depth fair basis per (symbol, pair), samples strictly before the query time
    (no look-ahead). Stateful helper OUTSIDE the pure evaluator; its frozen :meth:`snapshot` is an evaluator input."""

    def __init__(self, window_ms: int = 3_600_000, min_samples: int = 30) -> None:
        self.window_ms, self.min_samples = window_ms, min_samples
        self._items: dict[tuple[str, Pair], deque[tuple[int, Decimal]]] = {}

    def push(self, symbol: str, pair: Pair, ts_ms: int, basis_bps: Decimal) -> None:
        dq = self._items.setdefault((symbol, pair), deque())
        dq.append((ts_ms, basis_bps))
        while dq and dq[0][0] <= ts_ms - self.window_ms:
            dq.popleft()

    def observe(self, state: AggregatorState, registry: InstrumentRegistry, q_usd: Decimal) -> None:
        """Push the current fair basis of every active pair (call AFTER evaluating at ``state.now_ms``)."""
        for sym in registry.symbols():
            for pair in registry.pairs_for(sym):
                if not state.pair_active(sym, pair):
                    continue
                ba, bb = state.book(pair.a, sym), state.book(pair.b, sym)
                if ba is None or bb is None:
                    continue
                spend = base_for_notional(ba.asks, q_usd)          # common base: what Q buys on leg a
                if spend is None:
                    continue
                fa, fb = fair_at_base(ba, spend.base_qty), fair_at_base(bb, spend.base_qty)
                if fa is not None and fb is not None:
                    self.push(sym, pair, state.now_ms, (fb - fa) / ((fa + fb) / TWO) * BPS)

    def stats(self, symbol: str, pair: Pair, now_ms: int) -> BasisStats:
        vals = sorted(v for t, v in self._items.get((symbol, pair), ()) if now_ms - self.window_ms < t < now_ms)
        if len(vals) < self.min_samples:
            return BasisStats(None, None, len(vals))
        med = _median(vals)
        mad = _median(sorted(abs(v - med) for v in vals))
        return BasisStats(med, mad, len(vals))

    def snapshot(self, now_ms: int) -> Mapping[tuple[str, Pair], BasisStats]:
        return MappingProxyType({k: self.stats(k[0], k[1], now_ms) for k in self._items})


def _median(vals: Sequence[Decimal]) -> Decimal:
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / TWO


@dataclass(frozen=True)
class Fill:
    vwap: Decimal
    base_qty: Decimal
    notional: Decimal
    levels_used: int


def vwap_for_base(levels: Iterable[OrderLevel], base_qty: Decimal) -> Fill | None:
    """VWAP to fill ``base_qty`` walking ``levels`` best first; None if the visible depth is insufficient."""
    if base_qty <= ZERO:
        raise ValueError("base_qty must be positive")
    remaining, cost, used = base_qty, ZERO, 0
    for lv in levels:
        take = lv.size if lv.size < remaining else remaining
        cost += take * lv.price
        remaining -= take
        used += 1
        if remaining == ZERO:
            return Fill(cost / base_qty, base_qty, cost, used)
    return None


def base_for_notional(levels: Iterable[OrderLevel], q_usd: Decimal) -> Fill | None:
    """Walk ``levels`` spending exactly ``q_usd`` of quote; returns the base obtained (None if depth < Q)."""
    if q_usd <= ZERO:
        raise ValueError("q_usd must be positive")
    remaining, base, used = q_usd, ZERO, 0
    for lv in levels:
        take_usd = lv.notional if lv.notional < remaining else remaining
        base += take_usd / lv.price
        remaining -= take_usd
        used += 1
        if remaining == ZERO:
            return Fill(q_usd / base, base, q_usd, used)
    return None


def fair_at_base(book: BookView, base_qty: Decimal) -> Decimal | None:
    """Q-depth midpoint for a given base: (ask VWAP + bid VWAP) / 2 (a reference, never a fill price)."""
    a, b = vwap_for_base(book.asks, base_qty), vwap_for_base(book.bids, base_qty)
    return None if a is None or b is None else (a.vwap + b.vwap) / TWO


def fair_price(book: BookView, q_usd: Decimal) -> Decimal | None:
    """Q-depth midpoint: mean of the ask VWAP and bid VWAP for the base that ``q_usd`` buys on the asks."""
    f = base_for_notional(book.asks, q_usd)
    if f is None:
        return None
    bid = vwap_for_base(book.bids, f.base_qty)
    return None if bid is None else (f.vwap + bid.vwap) / TWO


@dataclass(frozen=True)
class EvaluationResult:
    ts_ms: int
    opportunities: tuple[Opportunity, ...]
    arbitrage: tuple[Opportunity, ...]
    low_wear_hedge: tuple[Opportunity, ...]
    masked: tuple[tuple[str, Pair, str], ...]          # (symbol, pair, reason): unhealthy leg / SPEC_MISMATCH

    def view(self, v: View) -> tuple[Opportunity, ...]:
        return self.arbitrage if v is View.ARBITRAGE else self.low_wear_hedge

    def pairs_with_output(self, symbol: str) -> frozenset[Pair]:
        return frozenset(o.pair for o in self.opportunities if o.canonical_symbol == symbol)


def evaluate_direction(*, symbol: str, pair: Pair, buy: VenueId, buy_book: BookView, sell_book: BookView,
                       registry: InstrumentRegistry, q_usd: Decimal, basis: BasisStats, config: EvaluatorConfig,
                       ts_ms: int, mode: ExecutionMode = ExecutionMode.DUAL_TAKER) -> Opportunity:
    sell = pair.other(buy)
    maker = mode.maker_venue(pair)
    common = dict(canonical_symbol=symbol, pair=pair, buy_venue=buy, sell_venue=sell, q_usd=q_usd, ts_ms=ts_ms,
                  execution_mode=mode)
    lb, ls = registry.listing(buy, symbol), registry.listing(sell, symbol)
    assert lb is not None and ls is not None
    lot = max(lb.lot_size, ls.lot_size)
    if maker is buy:                                       # maker BUY rests at its own best bid
        if not buy_book.bids or not buy_book.asks:
            return Opportunity(status=OpportunityStatus.INSUFFICIENT_DEPTH, detail=f"{buy.name} touch missing",
                               **common)
        base = floor_to_step(q_usd / buy_book.bids[0].price, lot)
    else:
        spend = base_for_notional(buy_book.asks, q_usd)
        if spend is None:
            return Opportunity(status=OpportunityStatus.INSUFFICIENT_DEPTH, detail=f"{buy.name} asks < Q", **common)
        base = floor_to_step(spend.base_qty, lot)
    if base <= ZERO:
        return Opportunity(status=OpportunityStatus.BELOW_MIN_NOTIONAL, detail="Q below one lot", **common)
    legs = {"open_buy": vwap_for_base(buy_book.asks, base), "open_sell": vwap_for_base(sell_book.bids, base),
            "close_sell": vwap_for_base(buy_book.bids, base), "close_buy": vwap_for_base(sell_book.asks, base)}
    short = [k for k, f in legs.items() if f is None]
    if short:
        return Opportunity(status=OpportunityStatus.INSUFFICIENT_DEPTH, base_qty=base,
                           detail="depth short on " + ",".join(short), **common)
    t_ob, t_os, t_cs, t_cb = (legs[k].vwap for k in ("open_buy", "open_sell", "close_sell", "close_buy"))  # type: ignore[union-attr]
    fair_x, fair_y = (t_ob + t_cs) / TWO, (t_os + t_cb) / TWO          # Q-depth references (mode independent)
    ob, os_, cs, cb = t_ob, t_os, t_cs, t_cb
    if maker is buy:                                       # maker on the buy venue: open at bid, close at ask
        ob, cs = buy_book.bids[0].price, buy_book.asks[0].price
    elif maker is sell:                                    # maker on the sell venue: open at ask, close at bid
        os_, cb = sell_book.asks[0].price, sell_book.bids[0].price
    if base * ob < lb.min_notional or base * os_ < ls.min_notional:
        return Opportunity(status=OpportunityStatus.BELOW_MIN_NOTIONAL, base_qty=base, **common)
    ref = (ob + os_) / TWO
    open_spread = (os_ - ob) / ref * BPS
    open_cross = ((ob - fair_x) / fair_x + (fair_y - os_) / fair_y) * BPS
    close_cross = ((fair_x - cs) / fair_x + (cb - fair_y) / fair_y) * BPS
    basis_now = (fair_y - fair_x) / ((fair_x + fair_y) / TWO) * BPS
    tier_b, tier_s = registry.fee_tier(buy, symbol), registry.fee_tier(sell, symbol)
    net_ms = config.network_latency_ms

    def fee(v: VenueId, tier: FeeTier) -> Decimal:
        return config.maker_fee(v, tier.maker_bps) if v is maker else config.taker_fee(v, tier.taker_bps)

    def slip_of(v: VenueId) -> Decimal:
        if v is maker:
            return config.maker_adverse_bps_per_trade.get(v, ZERO)
        return config.slippage_bps_per_trade.get(v, ZERO)

    fees = TWO * (fee(buy, tier_b) + fee(sell, tier_s))
    slip = TWO * (slip_of(buy) + slip_of(sell))
    if maker is None:
        lat_parts = [(buy, tier_b.taker_latency_ms + net_ms.get(buy, 0)),
                     (sell, tier_s.taker_latency_ms + net_ms.get(sell, 0))]
    else:
        taker = pair.other(maker)
        t_tier = tier_b if taker is buy else tier_s
        lat_parts = [(taker, net_ms.get(maker, 0) + t_tier.taker_latency_ms + net_ms.get(taker, 0))]
    latency_ms = sum(2 * ms for _v, ms in lat_parts)
    lat_pen = sum((config.latency_coef(v) * Decimal(2 * ms) for v, ms in lat_parts), ZERO)
    wear = open_cross + close_cross + fees + slip + lat_pen
    # rolling centre is stored in pair order (b − a); flip it when we buy b / sell a
    sign = Decimal(1) if buy is pair.a else Decimal(-1)
    center = None if basis.center_bps is None else sign * basis.center_bps
    center_used = ZERO if center is None else center
    net = open_spread - close_cross - center_used - fees - slip - lat_pen
    disp = basis.dispersion_bps
    risk_adj = net - config.risk_aversion * (ZERO if disp is None else disp)
    status = OpportunityStatus.OK if center is not None else OpportunityStatus.BASIS_WARMUP
    return Opportunity(status=status, base_qty=base, open_buy_vwap=ob, open_sell_vwap=os_, close_sell_vwap=cs,
                       close_buy_vwap=cb, open_spread_bps=open_spread, basis_now_bps=basis_now,
                       basis_center_bps=center, basis_dispersion_bps=disp, open_cross_bps=open_cross,
                       close_cross_bps=close_cross, fees_bps=fees, slippage_bps=slip, latency_penalty_bps=lat_pen,
                       round_trip_wear_bps=wear, net_bps=net, risk_adjusted_net_bps=risk_adj,
                       detail=f"mode={mode.value} latency_ms={latency_ms} lighter_tier={registry.lighter_tier}",
                       **common)


def _pair_task(symbol: str, pair: Pair, state: AggregatorState, registry: InstrumentRegistry,
               q_values: Sequence[Decimal], basis: Mapping[tuple[str, Pair], BasisStats],
               config: EvaluatorConfig) -> tuple[list[Opportunity], tuple[str, Pair, str] | None]:
    reason = registry.spec_mismatch_reason(symbol, pair)
    if reason is not None:
        return [], (symbol, pair, f"SPEC_MISMATCH: {reason}")
    mask = state.mask_reason(symbol, pair)
    if mask is not None:
        return [], (symbol, pair, mask)
    ba, bb = state.book(pair.a, symbol), state.book(pair.b, symbol)
    assert ba is not None and bb is not None
    stats = basis.get((symbol, pair), BasisStats(None, None, 0))
    out = []
    for q in q_values:
        for mode in config.execution_modes:
            for buy, bbook, sbook in ((pair.a, ba, bb), (pair.b, bb, ba)):
                out.append(evaluate_direction(symbol=symbol, pair=pair, buy=buy, buy_book=bbook, sell_book=sbook,
                                              registry=registry, q_usd=q, basis=stats, config=config,
                                              ts_ms=state.now_ms, mode=mode))
    return out, None


def _rank(opps: list[Opportunity], masked: list[tuple[str, Pair, str]], ts: int) -> EvaluationResult:
    arb = sorted((o for o in opps if o.status is OpportunityStatus.OK),
                 key=lambda o: (-(o.risk_adjusted_net_bps or ZERO), o.canonical_symbol, o.pair.label, o.buy_venue.value,
                                o.q_usd, o.execution_mode.value))
    best: dict[tuple[str, Pair, Decimal, ExecutionMode], Opportunity] = {}
    for o in opps:
        if o.status not in (OpportunityStatus.OK, OpportunityStatus.BASIS_WARMUP) or o.round_trip_wear_bps is None:
            continue
        k = (o.canonical_symbol, o.pair, o.q_usd, o.execution_mode)
        cur = best.get(k)
        if cur is None or (o.round_trip_wear_bps, o.buy_venue.value) < (cur.round_trip_wear_bps, cur.buy_venue.value):
            best[k] = o
    wear = sorted(best.values(), key=lambda o: (o.round_trip_wear_bps, o.canonical_symbol, o.pair.label, o.q_usd,
                                                o.execution_mode.value))
    return EvaluationResult(ts, tuple(opps), tuple(arb), tuple(wear), tuple(masked))


def evaluate_all(state: AggregatorState, registry: InstrumentRegistry, q_values: Sequence[Decimal],
                 basis: Mapping[tuple[str, Pair], BasisStats] | None = None,
                 config: EvaluatorConfig | None = None) -> EvaluationResult:
    cfg = config or EvaluatorConfig()
    bs = basis or {}
    opps: list[Opportunity] = []
    masked: list[tuple[str, Pair, str]] = []
    for sym in registry.symbols():
        for pair in registry.pairs_for(sym):
            o, m = _pair_task(sym, pair, state, registry, q_values, bs, cfg)
            opps += o
            if m:
                masked.append(m)
    return _rank(opps, masked, state.now_ms)


async def evaluate_all_async(state: AggregatorState, registry: InstrumentRegistry, q_values: Sequence[Decimal],
                             basis: Mapping[tuple[str, Pair], BasisStats] | None = None,
                             config: EvaluatorConfig | None = None) -> EvaluationResult:
    """Concurrent variant: one task per (symbol, pair) over the same immutable state; identical result to
    :func:`evaluate_all` (deterministic ordering after the gather)."""
    cfg = config or EvaluatorConfig()
    bs = basis or {}
    keys = [(sym, pair) for sym in registry.symbols() for pair in registry.pairs_for(sym)]

    async def one(sym: str, pair: Pair) -> tuple[list[Opportunity], tuple[str, Pair, str] | None]:
        return _pair_task(sym, pair, state, registry, q_values, bs, cfg)

    results = await asyncio.gather(*(one(s, p) for s, p in keys))
    opps = [o for r, _m in results for o in r]
    masked = [m for _r, m in results if m]
    return _rank(opps, masked, state.now_ms)
