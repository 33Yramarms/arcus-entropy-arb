"""Independent three-layer pre-trade risk engine with hard veto.

``RiskEngine.evaluate(intent, aggregator_state, portfolio_state) -> RiskDecision``: ALL rules are evaluated (no
short-circuit) so a rejection lists every reason; ``approved`` is True only when the list is empty. The engine never
trusts the evaluator: depth and venue health are re-checked against the aggregator state it is given.

Reject codes (``RejectCode``):

Venue layer (each leg of the intent):
  VENUE_NOT_READY        leg health NOT_READY (no proven book)
  VENUE_STALE            leg health STALE, or book age > ``max_staleness_ms`` (RiskLimits, independent of the feed)
  VENUE_UNHEALTHY        leg health UNHEALTHY (disconnected / watchdog / forced)
  VENUE_ERROR_STREAK     venue consecutive errors > ``max_consecutive_venue_errors``
Pair layer:
  SPEC_MISMATCH          registry structural / oracle-deviation mismatch for (symbol, pair)
  NOTIONAL_LIMIT         intent notional > ``max_notional_per_trade_usd``
  SLIPPAGE_LIMIT         expected slippage > ``max_expected_slippage_bps``
  INSUFFICIENT_DEPTH     visible depth on a leg < ``depth_coverage`` × leg notional (re-walked on the state books)
Global layer:
  VENUE_POSITION_LIMIT   projected gross position on a venue > ``max_venue_position_usd``
  GROSS_EXPOSURE_LIMIT   projected total gross exposure > ``max_gross_exposure_usd``
  NET_EXPOSURE_LIMIT     projected |unhedged net| > ``max_unhedged_net_usd``
  MAX_CONSECUTIVE_LOSSES consecutive losing round trips >= ``max_consecutive_losses``. Sprint 5A: a round trip is a
                         LOSS iff its NET realised PnL (gross price PnL − explicit fees) is < 0 — recorded through
                         :meth:`RiskEngine.record_round_trip` (:class:`RoundTripResult`); a gross winner that the fees
                         turn negative IS a loss, a net-zero / positive round trip resets the streak. The engine uses
                         max(its own streak, ``PortfolioState.consecutive_losses``).
  STABLECOIN_DEPEG       (Sprint 4A) a NEW cross-stablecoin open (legs settle in different stablecoins, e.g. Arcus
                         USDG vs Hyperliquid / Lighter USDC — ``registry.VENUE_COLLATERAL``) while either stablecoin is
                         more than ``max_stablecoin_depeg_bps`` away from 1 USD, or the two deviate from each other by
                         more than that; with ``require_peg_data`` also when the peg snapshot is missing / older than
                         ``max_peg_age_ms`` (fail closed). Closing intents (``opens_position=False``) are never
                         blocked by this rule (they reduce exposure). Same-stablecoin pairs (HL↔Lighter) are exempt.
  KILL_SWITCH            global kill switch engaged (hard stop, checked first)
Venue layer (Sprint 5A):
  VENUE_OPENS_BLOCKED    NEW opens touching a venue whose dead man's switch could not be renewed
                         (:mod:`trader_core.dead_man_switch`: 2 consecutive renewal failures -> :meth:`block_venue_opens`;
                         a later successful renewal -> :meth:`unblock_venue_opens`). Closing intents and every
                         :meth:`evaluate_risk_reducing` order stay allowed (they reduce exposure).
Pair layer (Sprint 4B):
  PAIR_PAUSED            the (symbol, pair) — or the pair for every symbol — was paused by the coordinator after a
                         one-leg failure (hedge rejected / timed out / slippage bound exceeded); manual resume only
Risk-reducing orders (Sprint 4B, :meth:`RiskEngine.evaluate_risk_reducing`):
  NOT_RISK_REDUCING      a hedge / repair / emergency / close order that would not strictly move the exposure toward
                         zero (wrong side, larger than the exposure = over-hedge, or nothing to reduce)

Peg input: :class:`StablecoinPegState` is passed EXPLICITLY as the optional 4th argument of ``evaluate``. Sprint 5A: the
live source is :mod:`trader_core.peg_feed` (pure parser + degraded-state machine for the PUBLIC Kraken ``Ticker``
endpoint, pairs USDCUSD / USDTUSD / USDGUSD, mid of best bid / ask, polled every 30 s by
``live_transport.PegPoller``); offline replays still pass an explicit 1.0 assumption that is labelled in the report.
It is not part of the aggregator state because no venue feed carries it.
Input sanity:
  INVALID_INTENT         non-positive notional / stale intent timestamp in the future
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Mapping

from trader_core.aggregator import AggregatorState
from trader_core.clock import utc_yyyymmdd
from trader_core.dec import BPS, ONE, TWO, ZERO
from trader_core.models import BookView, Pair, RiskDecision, TradeIntent, VenueHealth, VenueId
from trader_core.registry import VENUE_COLLATERAL, InstrumentRegistry


class RejectCode(StrEnum):
    KILL_SWITCH = "KILL_SWITCH"
    INVALID_INTENT = "INVALID_INTENT"
    VENUE_NOT_READY = "VENUE_NOT_READY"
    VENUE_STALE = "VENUE_STALE"
    VENUE_UNHEALTHY = "VENUE_UNHEALTHY"
    VENUE_ERROR_STREAK = "VENUE_ERROR_STREAK"
    SPEC_MISMATCH = "SPEC_MISMATCH"
    NOTIONAL_LIMIT = "NOTIONAL_LIMIT"
    SLIPPAGE_LIMIT = "SLIPPAGE_LIMIT"
    INSUFFICIENT_DEPTH = "INSUFFICIENT_DEPTH"
    VENUE_POSITION_LIMIT = "VENUE_POSITION_LIMIT"
    GROSS_EXPOSURE_LIMIT = "GROSS_EXPOSURE_LIMIT"
    NET_EXPOSURE_LIMIT = "NET_EXPOSURE_LIMIT"
    MAX_CONSECUTIVE_LOSSES = "MAX_CONSECUTIVE_LOSSES"
    STABLECOIN_DEPEG = "STABLECOIN_DEPEG"
    PAIR_PAUSED = "PAIR_PAUSED"
    NOT_RISK_REDUCING = "NOT_RISK_REDUCING"
    VENUE_OPENS_BLOCKED = "VENUE_OPENS_BLOCKED"
    MAX_SINGLE_ROUND_TRIP_WEAR = "MAX_SINGLE_ROUND_TRIP_WEAR"   # low-wear only
    MAX_DAILY_WEAR_BUDGET = "MAX_DAILY_WEAR_BUDGET"             # low-wear only
    CROSS_VENUE_MID_DIVERGENCE = "CROSS_VENUE_MID_DIVERGENCE"   # Sprint 6B: frozen / halted leg guard


LAYER = {RejectCode.KILL_SWITCH: "global", RejectCode.INVALID_INTENT: "input",
         RejectCode.VENUE_NOT_READY: "venue", RejectCode.VENUE_STALE: "venue", RejectCode.VENUE_UNHEALTHY: "venue",
         RejectCode.VENUE_ERROR_STREAK: "venue", RejectCode.SPEC_MISMATCH: "pair", RejectCode.NOTIONAL_LIMIT: "pair",
         RejectCode.SLIPPAGE_LIMIT: "pair", RejectCode.INSUFFICIENT_DEPTH: "pair",
         RejectCode.VENUE_POSITION_LIMIT: "global", RejectCode.GROSS_EXPOSURE_LIMIT: "global",
         RejectCode.NET_EXPOSURE_LIMIT: "global", RejectCode.MAX_CONSECUTIVE_LOSSES: "global",
         RejectCode.STABLECOIN_DEPEG: "global", RejectCode.PAIR_PAUSED: "pair",
         RejectCode.NOT_RISK_REDUCING: "order", RejectCode.VENUE_OPENS_BLOCKED: "venue",
         RejectCode.MAX_SINGLE_ROUND_TRIP_WEAR: "global", RejectCode.MAX_DAILY_WEAR_BUDGET: "global",
         RejectCode.CROSS_VENUE_MID_DIVERGENCE: "pair"}


@dataclass(frozen=True)
class RiskLimits:
    max_staleness_ms: int = 2_000
    max_consecutive_venue_errors: int = 3
    max_notional_per_trade_usd: Decimal = Decimal(1_000)
    max_expected_slippage_bps: Decimal = Decimal(5)
    depth_coverage: Decimal = Decimal(1)             # visible depth must cover this multiple of the leg notional
    max_venue_position_usd: Decimal = Decimal(5_000)
    max_gross_exposure_usd: Decimal = Decimal(10_000)
    max_unhedged_net_usd: Decimal = Decimal(250)
    max_consecutive_losses: int = 3
    max_stablecoin_depeg_bps: Decimal = Decimal(50)  # |price − 1 USD| per stablecoin and |USDG − USDC| relative, bps
    max_peg_age_ms: int = 300_000                    # older peg snapshot = missing
    require_peg_data: bool = False                   # True = fail closed (green-poke-1 preset); False = backward compat
    max_single_round_trip_wear_bps: Decimal = Decimal(15)   # low-wear: one trip above this latches a breaker
    max_daily_wear_budget_usd: Decimal = Decimal(50)        # low-wear: cumulative -min(net,0) per UTC day
    # Sprint 6B: |mid_a - mid_b| / ((mid_a + mid_b) / 2) * 10000 above this rejects a NEW open
    # (a frozen / halted venue book produces a fake cross-venue "arbitrage" signal).
    max_cross_venue_mid_diff_bps: Decimal = Decimal(100)

    def __post_init__(self) -> None:
        v = self.max_cross_venue_mid_diff_bps
        if not isinstance(v, Decimal) or not v.is_finite() or v <= ZERO:
            raise ValueError("max_cross_venue_mid_diff_bps must be a positive finite Decimal")


@dataclass(frozen=True)
class StablecoinPegState:
    """USD price of each settlement stablecoin (e.g. ``{"USDC": Decimal("0.9999"), "USDG": Decimal("1.0002")}``) at
    ``ts_ms``. Supplied by the caller from a read-only source; ``source`` is kept for the audit trail."""
    prices_usd: Mapping[str, Decimal]
    ts_ms: int
    source: str = ""

    def __post_init__(self) -> None:
        for coin, px in self.prices_usd.items():
            if not isinstance(px, Decimal) or not px.is_finite() or px <= ZERO:
                raise TypeError(f"peg price of {coin} must be a positive finite Decimal")

    def depeg_bps(self, coin: str) -> Decimal | None:
        px = self.prices_usd.get(coin)
        return None if px is None else abs(px - ONE) * BPS

    def relative_bps(self, a: str, b: str) -> Decimal | None:
        pa, pb = self.prices_usd.get(a), self.prices_usd.get(b)
        if pa is None or pb is None:
            return None
        return abs(pa - pb) / ((pa + pb) / TWO) * BPS


@dataclass(frozen=True)
class PortfolioState:
    """Account-level exposure snapshot (USD notional). ``venue_gross_usd`` = Σ|position notional| per venue;
    ``net_unhedged_usd`` = signed Σ over venues (long +, short −) — ideally ~0 for delta-neutral books."""
    venue_gross_usd: Mapping[VenueId, Decimal] = field(default_factory=lambda: MappingProxyType({}))
    net_unhedged_usd: Decimal = ZERO
    consecutive_losses: int = 0


@dataclass(frozen=True)
class RoundTripResult:
    """Outcome of one finished pair group (CLOSED / FLATTENED), USD. ``gross_pnl_usd`` = Σ sell notional − Σ buy
    notional (price PnL only); ``explicit_fees_usd`` = Σ venue fees charged on its fills (rebates negative)."""
    group_id: str
    gross_pnl_usd: Decimal
    explicit_fees_usd: Decimal
    entry_notional_usd: Decimal = ZERO   # Σ open-leg filled notional / 2 (for wear bps)

    def __post_init__(self) -> None:
        for name in ("gross_pnl_usd", "explicit_fees_usd", "entry_notional_usd"):
            v = getattr(self, name)
            if not isinstance(v, Decimal) or not v.is_finite():
                raise TypeError(f"RoundTripResult.{name} must be a finite Decimal")
        if self.entry_notional_usd < ZERO:
            raise TypeError("RoundTripResult.entry_notional_usd must be >= 0")

    @property
    def net_pnl_usd(self) -> Decimal:
        return self.gross_pnl_usd - self.explicit_fees_usd

    @property
    def is_loss(self) -> bool:
        """Loss = NET realised PnL after explicit fees < 0 (never judged on gross)."""
        return self.net_pnl_usd < ZERO

    @property
    def wear_usd(self) -> Decimal:
        """Positive realised cost of the trip (0 if net >= 0)."""
        return -self.net_pnl_usd if self.net_pnl_usd < ZERO else ZERO

    @property
    def wear_bps(self) -> Decimal | None:
        if self.entry_notional_usd <= ZERO:
            return None
        return self.wear_usd / self.entry_notional_usd * BPS


class KillSwitch:
    """Global hard stop. Thread-safe; engaging it is idempotent and keeps the first reason."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._engaged = False
        self.reason = ""

    def engage(self, reason: str) -> None:
        with self._lock:
            if not self._engaged:
                self._engaged, self.reason = True, reason

    def release(self) -> None:
        with self._lock:
            self._engaged, self.reason = False, ""

    @property
    def engaged(self) -> bool:
        with self._lock:
            return self._engaged


class RiskEngine:
    def __init__(self, limits: RiskLimits, registry: InstrumentRegistry, kill_switch: KillSwitch | None = None) -> None:
        self.limits, self.registry = limits, registry
        self.kill_switch = kill_switch or KillSwitch()
        self._paused: dict[tuple[str | None, Pair], str] = {}
        self._venue_blocks: dict[VenueId, str] = {}
        self._loss_streak = 0
        self.round_trips: list[RoundTripResult] = []
        # Sprint 5B: policy switches which breakers apply. Default "arbitrage" keeps 5A consecutive-loss
        # tests unchanged; DecisionLoop sets "low-wear" for the calibrated hedge sessions.
        self.policy: str = "arbitrage"
        self._wear_day: str = ""
        self._daily_wear_usd = ZERO
        self._single_wear_tripped = False
        self._single_wear_reason = ""

    # ---- Sprint 5A: net-of-fees loss streak
    def record_round_trip(self, result: RoundTripResult, *, now_ms: int | None = None) -> int:
        """Record a finished round trip; returns the consecutive-loss streak (judged on NET PnL after fees).

        In ``low-wear`` policy the streak is still updated (for the audit trail) but is NOT a pre-trade
        breaker; instead a single trip whose wear bps exceeds ``max_single_round_trip_wear_bps`` latches
        :attr:`RejectCode.MAX_SINGLE_ROUND_TRIP_WEAR`, and realised wear (``-min(net, 0)``) accumulates
        toward ``max_daily_wear_budget_usd`` for the UTC day of ``now_ms`` (or the trip is dated later
        by :meth:`evaluate`).
        """
        self.round_trips.append(result)
        self._loss_streak = self._loss_streak + 1 if result.is_loss else 0
        if now_ms is not None:
            self._roll_wear_day(now_ms)
        if result.wear_usd > ZERO:
            self._daily_wear_usd += result.wear_usd
        bps = result.wear_bps
        cap = self.limits.max_single_round_trip_wear_bps
        if bps is not None and bps > cap and not self._single_wear_tripped:
            self._single_wear_tripped = True
            self._single_wear_reason = (f"round trip {result.group_id} wear {bps:.2f} bps > "
                                        f"{cap} bps (net {result.net_pnl_usd} on {result.entry_notional_usd})")
        return self._loss_streak

    def _roll_wear_day(self, now_ms: int) -> None:
        day = utc_yyyymmdd(now_ms)
        if day != self._wear_day:
            self._wear_day, self._daily_wear_usd = day, ZERO

    @property
    def daily_wear_usd(self) -> Decimal:
        return self._daily_wear_usd

    def reset_wear_breakers(self) -> None:
        self._single_wear_tripped = False
        self._single_wear_reason = ""
        self._daily_wear_usd = ZERO
        self._wear_day = ""

    @property
    def consecutive_losses(self) -> int:
        return self._loss_streak

    def reset_loss_streak(self) -> None:
        self._loss_streak = 0

    # ---- Sprint 5A: per-venue open block (dead man's switch renewal failures)
    def block_venue_opens(self, venue: VenueId, reason: str) -> None:
        """Block NEW opens touching ``venue`` (idempotent, first reason kept). Risk-reducing orders stay allowed."""
        self._venue_blocks.setdefault(venue, reason)

    def unblock_venue_opens(self, venue: VenueId) -> None:
        self._venue_blocks.pop(venue, None)

    def venue_block_reason(self, venue: VenueId) -> str | None:
        return self._venue_blocks.get(venue)

    @property
    def blocked_venues(self) -> Mapping[VenueId, str]:
        return MappingProxyType(dict(self._venue_blocks))

    # ---- Sprint 4B: pair circuit breaker (set by the coordinator after a one-leg failure)
    def pause_pair(self, pair: Pair, reason: str, symbol: str | None = None) -> None:
        """Pause NEW opens on ``pair`` for ``symbol`` (None = every symbol). Idempotent; first reason kept."""
        self._paused.setdefault((symbol, pair), reason)

    def resume_pair(self, pair: Pair, symbol: str | None = None) -> None:
        self._paused.pop((symbol, pair), None)

    def pair_pause_reason(self, symbol: str, pair: Pair) -> str | None:
        return self._paused.get((symbol, pair)) or self._paused.get((None, pair))

    @property
    def paused_pairs(self) -> Mapping[tuple[str | None, Pair], str]:
        return MappingProxyType(dict(self._paused))

    def evaluate_risk_reducing(self, decision_id: str, *, venue: VenueId, symbol: str, exposure_before: Decimal,
                               delta: Decimal, aggregator_state: AggregatorState) -> RiskDecision:
        """Gate for hedge / repair / emergency / close orders (every order goes through the RiskEngine).

        ``exposure_before`` = the signed base exposure this order is meant to reduce, INCLUDING orders already in
        flight (hedge: symbol net base after in-flight hedges; flatten / close: the venue position after in-flight
        reduce-only orders); ``delta`` = signed base change of this order (buy +, sell −). Approved iff the order
        moves the exposure toward zero WITHOUT crossing it: ``exposure_before != 0``, opposite sign, and
        ``|delta| <= |exposure_before|`` — the risk-engine side of the "never over-hedge" invariant.
        Deliberately NOT blocked by the kill switch, pair pause, exposure / loss limits or the depeg breaker: those
        stop NEW risk; blocking a risk-reducing order would leave a naked leg. Blocked when the venue leg is
        UNHEALTHY (disconnected / watchdog — the order cannot be trusted to arrive; the coordinator escalates)."""
        now = aggregator_state.now_ms
        codes: list[RejectCode] = []
        details: list[str] = []
        if aggregator_state.leg_health(venue, symbol) is VenueHealth.UNHEALTHY:
            codes.append(RejectCode.VENUE_UNHEALTHY)
            details.append(f"VENUE_UNHEALTHY: {venue.name} {symbol}")
        reduces = exposure_before != ZERO and delta != ZERO and (exposure_before > ZERO) != (delta > ZERO) \
            and abs(delta) <= abs(exposure_before)
        if not reduces:
            codes.append(RejectCode.NOT_RISK_REDUCING)
            details.append(f"NOT_RISK_REDUCING: exposure {exposure_before} delta {delta}")
        return RiskDecision(intent_id=decision_id, approved=not codes, reject_reasons=tuple(c.value for c in codes),
                            ts_ms=now, details=tuple(details))

    def check_opportunity(self, symbol: str, venue_a: VenueId, venue_b: VenueId,
                          aggregator_state: AggregatorState) -> str | None:
        """Sprint 6B cross-venue mid divergence breaker for a NEW open on ``symbol`` across two venues.

        ``mid = (best_bid + best_ask) / 2`` per leg from the live aggregator books;
        ``diff_bps = |mid_a - mid_b| / ((mid_a + mid_b) / 2) * 10000``. Returns a reason string when
        ``diff_bps > max_cross_venue_mid_diff_bps`` (reject), else ``None``. A missing book / touch is
        left to the venue layer (VENUE_NOT_READY) and is not reported here.
        """
        mids: list[Decimal] = []
        for v in (venue_a, venue_b):
            b = aggregator_state.book(v, symbol)
            if b is None or b.best_bid is None or b.best_ask is None:
                return None
            mids.append((b.best_bid + b.best_ask) / TWO)
        mid_a, mid_b = mids
        avg = (mid_a + mid_b) / TWO
        if avg <= ZERO:
            return None
        diff_bps = abs(mid_a - mid_b) / avg * BPS
        lim = self.limits.max_cross_venue_mid_diff_bps
        if diff_bps > lim:
            return (f"{venue_a.name} mid {mid_a} vs {venue_b.name} mid {mid_b}: {diff_bps:.2f} bps > {lim} bps "
                    f"(frozen / halted leg?)")
        return None

    def evaluate(self, intent: TradeIntent, aggregator_state: AggregatorState,
                 portfolio_state: PortfolioState, peg_state: StablecoinPegState | None = None) -> RiskDecision:
        L, st, pf = self.limits, aggregator_state, portfolio_state
        codes: list[RejectCode] = []
        details: list[str] = []

        def rej(code: RejectCode, why: str) -> None:
            if code not in codes:
                codes.append(code)
            details.append(f"{code.value}: {why}")

        # ---- global hard stop first
        if self.kill_switch.engaged:
            rej(RejectCode.KILL_SWITCH, self.kill_switch.reason or "engaged")
        if intent.buy_notional_usd <= ZERO or intent.sell_notional_usd <= ZERO:
            rej(RejectCode.INVALID_INTENT, "non-positive leg notional")
        if intent.ts_ms > st.now_ms:
            rej(RejectCode.INVALID_INTENT, f"intent ts {intent.ts_ms} after state ts {st.now_ms}")

        # ---- venue layer
        sym = intent.canonical_symbol
        books: dict[VenueId, BookView | None] = {}
        for v in (intent.buy_venue, intent.sell_venue):
            h = st.leg_health(v, sym)
            b = st.book(v, sym)
            books[v] = b
            if h is VenueHealth.UNHEALTHY:
                rej(RejectCode.VENUE_UNHEALTHY, v.name)
            elif h is VenueHealth.NOT_READY or b is None:
                rej(RejectCode.VENUE_NOT_READY, v.name)
            elif h is VenueHealth.STALE or b.age_ms(st.now_ms) > L.max_staleness_ms:
                rej(RejectCode.VENUE_STALE, f"{v.name} age {b.age_ms(st.now_ms)} ms > {L.max_staleness_ms} ms")
            blocked = self._venue_blocks.get(v)
            if blocked is not None and intent.opens_position:
                rej(RejectCode.VENUE_OPENS_BLOCKED, f"{v.name}: {blocked}")
            errs = st.consecutive_errors.get(v, 0)
            if errs > L.max_consecutive_venue_errors:
                rej(RejectCode.VENUE_ERROR_STREAK, f"{v.name} {errs} > {L.max_consecutive_venue_errors}")

        # ---- pair layer
        why = self.registry.spec_mismatch_reason(sym, intent.pair)
        if why is not None:
            rej(RejectCode.SPEC_MISMATCH, why)
        if intent.opens_position:
            div = self.check_opportunity(sym, intent.buy_venue, intent.sell_venue, st)
            if div is not None:
                rej(RejectCode.CROSS_VENUE_MID_DIVERGENCE, div)
        paused = self.pair_pause_reason(sym, intent.pair)
        if paused is not None and intent.opens_position:
            rej(RejectCode.PAIR_PAUSED, paused)
        if intent.notional_usd > L.max_notional_per_trade_usd:
            rej(RejectCode.NOTIONAL_LIMIT, f"{intent.notional_usd} > {L.max_notional_per_trade_usd}")
        if intent.expected_slippage_bps > L.max_expected_slippage_bps:
            rej(RejectCode.SLIPPAGE_LIMIT, f"{intent.expected_slippage_bps} > {L.max_expected_slippage_bps} bps")
        for v, side, need in ((intent.buy_venue, "ask", intent.buy_notional_usd),
                              (intent.sell_venue, "bid", intent.sell_notional_usd)):
            b = books[v]
            if b is not None and b.depth_usd(side) < need * L.depth_coverage:
                rej(RejectCode.INSUFFICIENT_DEPTH, f"{v.name} {side} depth {b.depth_usd(side)} < "
                                                   f"{need * L.depth_coverage}")

        # ---- global layer (projected after the intent fills on both legs)
        for v, add in ((intent.buy_venue, intent.buy_notional_usd), (intent.sell_venue, intent.sell_notional_usd)):
            after = pf.venue_gross_usd.get(v, ZERO) + add
            if after > L.max_venue_position_usd:
                rej(RejectCode.VENUE_POSITION_LIMIT, f"{v.name} {after} > {L.max_venue_position_usd}")
        gross_after = sum(pf.venue_gross_usd.values(), ZERO) + intent.buy_notional_usd + intent.sell_notional_usd
        if gross_after > L.max_gross_exposure_usd:
            rej(RejectCode.GROSS_EXPOSURE_LIMIT, f"{gross_after} > {L.max_gross_exposure_usd}")
        net_after = pf.net_unhedged_usd + intent.buy_notional_usd - intent.sell_notional_usd
        if abs(net_after) > L.max_unhedged_net_usd:
            rej(RejectCode.NET_EXPOSURE_LIMIT, f"|{net_after}| > {L.max_unhedged_net_usd}")
        if self.policy == "arbitrage":
            streak = max(pf.consecutive_losses, self._loss_streak)
            if streak >= L.max_consecutive_losses:
                rej(RejectCode.MAX_CONSECUTIVE_LOSSES, f"{streak} net-of-fee losses >= {L.max_consecutive_losses}")
        elif self.policy == "low-wear" and intent.opens_position:
            self._roll_wear_day(st.now_ms)
            if self._single_wear_tripped:
                rej(RejectCode.MAX_SINGLE_ROUND_TRIP_WEAR, self._single_wear_reason)
            if self._daily_wear_usd >= L.max_daily_wear_budget_usd:
                rej(RejectCode.MAX_DAILY_WEAR_BUDGET,
                    f"daily wear {self._daily_wear_usd} USD >= {L.max_daily_wear_budget_usd} USD "
                    f"(UTC day {self._wear_day})")
        self._check_depeg(intent, st.now_ms, peg_state, rej)

        return RiskDecision(intent_id=intent.intent_id, approved=not codes,
                            reject_reasons=tuple(c.value for c in codes), ts_ms=st.now_ms, details=tuple(details))

    def _check_depeg(self, intent: TradeIntent, now_ms: int, peg: StablecoinPegState | None, rej: Any) -> None:
        """Stablecoin depeg circuit breaker for NEW cross-stablecoin opens (see module docstring)."""
        if not intent.opens_position:
            return
        cb, cs = VENUE_COLLATERAL[intent.buy_venue], VENUE_COLLATERAL[intent.sell_venue]
        if cb == cs:
            return
        L = self.limits
        coins = (cb, cs)
        if peg is None or any(c not in peg.prices_usd for c in coins) or now_ms - peg.ts_ms > L.max_peg_age_ms:
            if L.require_peg_data:
                age = "missing" if peg is None else f"age {now_ms - peg.ts_ms} ms"
                rej(RejectCode.STABLECOIN_DEPEG, f"no usable peg data for {cb}/{cs} ({age}; fail closed)")
            return
        for c in coins:
            d = peg.depeg_bps(c)
            if d is not None and d > L.max_stablecoin_depeg_bps:
                rej(RejectCode.STABLECOIN_DEPEG, f"{c} {peg.prices_usd[c]} USD = {d:.2f} bps off peg > "
                                                 f"{L.max_stablecoin_depeg_bps} bps")
        r = peg.relative_bps(cb, cs)
        if r is not None and r > L.max_stablecoin_depeg_bps:
            rej(RejectCode.STABLECOIN_DEPEG, f"{cb}/{cs} relative {r:.2f} bps > {L.max_stablecoin_depeg_bps} bps")
