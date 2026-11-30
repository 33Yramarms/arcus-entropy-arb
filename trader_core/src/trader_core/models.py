"""Strongly typed, immutable domain model (``frozen=True`` dataclasses, Decimal only).

Validation happens in ``__post_init__``: a model instance can only exist in a consistent state (positive prices,
non-negative sizes, sorted non-crossed book sides, Decimal-typed money fields). Collections are tuples, so a frozen
instance is also deeply immutable.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum, StrEnum

from trader_core.dec import ZERO, require_decimal


class VenueId(Enum):
    ARCUS = "arcus"
    HYPERLIQUID = "hyperliquid"          # Hyperliquid core dex "" and the Entropy HIP-3 dex "io" (native "io:XXX")
    LIGHTER = "lighter"


class VenueHealth(StrEnum):
    HEALTHY = "HEALTHY"
    NOT_READY = "NOT_READY"              # connected, but no proven book for this symbol (no snapshot / resync / gap)
    STALE = "STALE"                      # book exists but has not been proven current for > max_staleness_ms
    UNHEALTHY = "UNHEALTHY"              # disconnected, watchdog silence, or consecutive-error limit reached


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1

    @property
    def opposite(self) -> "Side":
        return Side.SELL if self is Side.BUY else Side.BUY


class AssetClass(StrEnum):
    CRYPTO = "crypto"
    US_EQUITY_ETF = "us_equity_etf"
    OTHER_RWA = "other_rwa"


@dataclass(frozen=True)
class OrderLevel:
    price: Decimal
    size: Decimal

    def __post_init__(self) -> None:
        require_decimal("OrderLevel.price", self.price, positive=True)
        require_decimal("OrderLevel.size", self.size, positive=True)      # zero-size levels are removals, never kept

    @property
    def notional(self) -> Decimal:
        return self.price * self.size


@dataclass(frozen=True)
class BookView:
    """Immutable snapshot of one venue's proven local book for one canonical symbol.

    ``bids`` best (highest) first, ``asks`` best (lowest) first. ``confirmed_ms`` = local time at which the book was
    last PROVEN current (applied contiguous update / matching checksum / healthy connection frame, per venue rules);
    staleness is always ``now − confirmed_ms`` with an injected clock."""
    venue: VenueId
    canonical_symbol: str
    native_symbol: str
    bids: tuple[OrderLevel, ...]
    asks: tuple[OrderLevel, ...]
    seq: int | None                      # Arcus lastSequenceId / Lighter nonce / HL None (no sequence on HL l2)
    exchange_ts_ms: int | None
    recv_ms: int
    confirmed_ms: int

    def __post_init__(self) -> None:
        if not isinstance(self.venue, VenueId):
            raise TypeError("venue must be a VenueId")
        for name, side in (("bids", self.bids), ("asks", self.asks)):
            if not isinstance(side, tuple) or not all(isinstance(x, OrderLevel) for x in side):
                raise TypeError(f"BookView.{name} must be a tuple of OrderLevel")
        if any(self.bids[i].price <= self.bids[i + 1].price for i in range(len(self.bids) - 1)):
            raise ValueError("bids must be strictly descending")
        if any(self.asks[i].price >= self.asks[i + 1].price for i in range(len(self.asks) - 1)):
            raise ValueError("asks must be strictly ascending")
        if self.bids and self.asks and self.bids[0].price >= self.asks[0].price:
            raise ValueError(f"crossed book: bid {self.bids[0].price} >= ask {self.asks[0].price}")
        if self.confirmed_ms > self.recv_ms:
            raise ValueError("confirmed_ms cannot be after recv_ms")

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0].price if self.asks else None

    def age_ms(self, now_ms: int) -> int:
        return now_ms - self.confirmed_ms

    def is_stale(self, now_ms: int, max_staleness_ms: int) -> bool:
        return self.age_ms(now_ms) > max_staleness_ms

    def depth_usd(self, side: str) -> Decimal:
        levels = self.bids if side == "bid" else self.asks
        return sum((lv.notional for lv in levels), ZERO)


@dataclass(frozen=True)
class FundingQuote:
    """Hourly funding as a FRACTION (positive = longs pay). All three venues settle hourly (Sprint 3A)."""
    venue: VenueId
    canonical_symbol: str
    hourly_rate: Decimal
    ts_ms: int
    source: str                          # e.g. "lighter.market_stats.current_funding_rate"

    def __post_init__(self) -> None:
        require_decimal("FundingQuote.hourly_rate", self.hourly_rate)


@dataclass(frozen=True)
class FeeTier:
    """Fee + speed-bump profile of one venue account tier. Fees in bps of notional (negative = rebate)."""
    name: str
    maker_bps: Decimal
    taker_bps: Decimal
    taker_latency_ms: int = 0            # Lighter "speed bump" on taker orders
    maker_latency_ms: int = 0
    cancel_latency_ms: int = 0           # cancel / modify bump
    source: str = ""

    def __post_init__(self) -> None:
        require_decimal("FeeTier.maker_bps", self.maker_bps)
        require_decimal("FeeTier.taker_bps", self.taker_bps)
        for n in ("taker_latency_ms", "maker_latency_ms", "cancel_latency_ms"):
            v = getattr(self, n)
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                raise ValueError(f"FeeTier.{n} must be a non-negative int")


@dataclass(frozen=True)
class VenueInstrument:
    venue: VenueId
    native_symbol: str                   # Arcus "NVDA-USD", HL "BTC" / "io:NVDA", Lighter symbol (market_id separate)
    quote_currency: str                  # "USD" (Arcus, USDG collateral) / "USDC" (HL, Lighter)
    multiplier: Decimal                  # contract multiplier (1 everywhere observed; Lighter meaning TODO)
    tick_size: Decimal
    lot_size: Decimal
    min_notional: Decimal
    market_id: int | None = None         # Lighter market_index / Arcus marketId (routing only)
    fee_class: str = "default"           # registry key for the fee schedule ("equity"/"crypto"/"core"/"io"/...)

    def __post_init__(self) -> None:
        require_decimal("multiplier", self.multiplier, positive=True)
        require_decimal("tick_size", self.tick_size, positive=True)
        require_decimal("lot_size", self.lot_size, positive=True)
        require_decimal("min_notional", self.min_notional, non_negative=True)
        if not self.native_symbol:
            raise ValueError("native_symbol required")


@dataclass(frozen=True)
class CanonicalInstrument:
    canonical_symbol: str
    asset_class: AssetClass
    listings: tuple[VenueInstrument, ...]

    def __post_init__(self) -> None:
        venues = [x.venue for x in self.listings]
        if len(set(venues)) != len(venues):
            raise ValueError(f"{self.canonical_symbol}: duplicate venue listing")

    def on(self, venue: VenueId) -> VenueInstrument | None:
        return next((x for x in self.listings if x.venue is venue), None)

    @property
    def venues(self) -> frozenset[VenueId]:
        return frozenset(x.venue for x in self.listings)


_VENUE_ORDER = {VenueId.ARCUS: 0, VenueId.HYPERLIQUID: 1, VenueId.LIGHTER: 2}


@dataclass(frozen=True)
class Pair:
    """Unordered venue pair, stored canonically (ARCUS < HYPERLIQUID < LIGHTER)."""
    a: VenueId
    b: VenueId

    def __post_init__(self) -> None:
        if self.a is self.b:
            raise ValueError("a pair needs two different venues")
        if _VENUE_ORDER[self.a] > _VENUE_ORDER[self.b]:
            first, second = self.b, self.a
            object.__setattr__(self, "a", first)
            object.__setattr__(self, "b", second)

    def contains(self, venue: VenueId) -> bool:
        return venue is self.a or venue is self.b

    def other(self, venue: VenueId) -> VenueId:
        if venue is self.a:
            return self.b
        if venue is self.b:
            return self.a
        raise ValueError(f"{venue} not in {self.label}")

    @property
    def label(self) -> str:
        return f"{self.a.name}↔{self.b.name}"


PAIR_ARCUS_LIGHTER = Pair(VenueId.ARCUS, VenueId.LIGHTER)
PAIR_HL_LIGHTER = Pair(VenueId.HYPERLIQUID, VenueId.LIGHTER)
PAIR_ARCUS_HL = Pair(VenueId.ARCUS, VenueId.HYPERLIQUID)
ALL_PAIRS: tuple[Pair, ...] = (PAIR_ARCUS_LIGHTER, PAIR_HL_LIGHTER, PAIR_ARCUS_HL)


class ExecutionMode(StrEnum):
    """How the two legs of a pair are executed (Sprint 4B). ``A`` / ``B`` are the CANONICAL pair legs
    (``Pair.a`` < ``Pair.b`` in ARCUS < HYPERLIQUID < LIGHTER order), e.g. for ARCUS↔LIGHTER ``MAKER_A_TAKER_B`` =
    Arcus post-only maker + Lighter taker hedge."""
    DUAL_TAKER = "DUAL_TAKER"
    MAKER_A_TAKER_B = "MAKER_A_TAKER_B"
    MAKER_B_TAKER_A = "MAKER_B_TAKER_A"

    def maker_venue(self, pair: "Pair") -> "VenueId | None":
        if self is ExecutionMode.MAKER_A_TAKER_B:
            return pair.a
        if self is ExecutionMode.MAKER_B_TAKER_A:
            return pair.b
        return None


class OpportunityStatus(StrEnum):
    OK = "OK"
    BASIS_WARMUP = "BASIS_WARMUP"              # priced, but no rolling basis centre yet -> not in the ARBITRAGE view
    INSUFFICIENT_DEPTH = "INSUFFICIENT_DEPTH"  # visible levels cannot absorb Q on some leg (open or close)
    BELOW_MIN_NOTIONAL = "BELOW_MIN_NOTIONAL"


@dataclass(frozen=True)
class Opportunity:
    """One (symbol, pair, direction, Q) evaluation. Direction = BUY on ``buy_venue``, SELL on ``sell_venue``.
    All ``*_bps`` are bps of the leg reference price; every price is a VWAP through visible depth (never a mid)."""
    canonical_symbol: str
    pair: Pair
    buy_venue: VenueId
    sell_venue: VenueId
    q_usd: Decimal
    status: OpportunityStatus
    ts_ms: int
    base_qty: Decimal = ZERO
    open_buy_vwap: Decimal | None = None
    open_sell_vwap: Decimal | None = None
    close_sell_vwap: Decimal | None = None     # unwind the long on buy_venue
    close_buy_vwap: Decimal | None = None      # unwind the short on sell_venue
    open_spread_bps: Decimal | None = None
    basis_now_bps: Decimal | None = None       # (fair_sell − fair_buy) / ref, fair = Q-depth VWAP midpoint
    basis_center_bps: Decimal | None = None    # rolling median of the same basis (direction-signed)
    basis_dispersion_bps: Decimal | None = None
    open_cross_bps: Decimal | None = None
    close_cross_bps: Decimal | None = None
    fees_bps: Decimal | None = None
    slippage_bps: Decimal | None = None
    latency_penalty_bps: Decimal | None = None
    round_trip_wear_bps: Decimal | None = None
    net_bps: Decimal | None = None
    risk_adjusted_net_bps: Decimal | None = None
    detail: str = ""
    execution_mode: ExecutionMode = ExecutionMode.DUAL_TAKER   # Sprint 4B (default = the Sprint 3B/4A model)

    def __post_init__(self) -> None:
        require_decimal("Opportunity.q_usd", self.q_usd, positive=True)
        if not isinstance(self.execution_mode, ExecutionMode):
            raise TypeError("execution_mode must be an ExecutionMode")
        if not self.pair.contains(self.buy_venue) or self.pair.other(self.buy_venue) is not self.sell_venue:
            raise ValueError("buy/sell venues must be the two legs of the pair")


@dataclass(frozen=True)
class TradeIntent:
    """A PROPOSAL handed to the risk engine. Not an order: this package contains no transaction capability."""
    intent_id: str
    canonical_symbol: str
    pair: Pair
    buy_venue: VenueId
    sell_venue: VenueId
    buy_notional_usd: Decimal
    sell_notional_usd: Decimal
    expected_slippage_bps: Decimal
    expected_net_bps: Decimal
    ts_ms: int
    opens_position: bool = True          # False = reduce-only unwind (exempt from the stablecoin depeg breaker)

    def __post_init__(self) -> None:
        require_decimal("buy_notional_usd", self.buy_notional_usd)
        require_decimal("sell_notional_usd", self.sell_notional_usd)
        require_decimal("expected_slippage_bps", self.expected_slippage_bps)
        require_decimal("expected_net_bps", self.expected_net_bps)
        if not self.pair.contains(self.buy_venue) or self.pair.other(self.buy_venue) is not self.sell_venue:
            raise ValueError("buy/sell venues must be the two legs of the pair")

    @property
    def notional_usd(self) -> Decimal:
        return max(self.buy_notional_usd, self.sell_notional_usd)

    @classmethod
    def from_opportunity(cls, opp: Opportunity, intent_id: str, ts_ms: int) -> TradeIntent:
        if opp.open_buy_vwap is None or opp.open_sell_vwap is None or opp.slippage_bps is None \
                or opp.net_bps is None:
            raise ValueError(f"opportunity {opp.status} has no executable prices")
        return cls(intent_id=intent_id, canonical_symbol=opp.canonical_symbol, pair=opp.pair,
                   buy_venue=opp.buy_venue, sell_venue=opp.sell_venue,
                   buy_notional_usd=opp.base_qty * opp.open_buy_vwap,
                   sell_notional_usd=opp.base_qty * opp.open_sell_vwap,
                   expected_slippage_bps=opp.slippage_bps, expected_net_bps=opp.net_bps, ts_ms=ts_ms)


@dataclass(frozen=True)
class RiskDecision:
    intent_id: str
    approved: bool
    reject_reasons: tuple[str, ...]      # RejectCode values (risk.py), deterministic order
    ts_ms: int
    details: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.approved and self.reject_reasons:
            raise ValueError("an approved decision cannot carry reject reasons")
        if not self.approved and not self.reject_reasons:
            raise ValueError("a rejection needs at least one reject reason")
