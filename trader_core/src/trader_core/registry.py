"""Canonical instrument registry: cross-venue symbol mapping, contract specs, fee / speed-bump tiers and the
cross-venue oracle sanity check (``SPEC_MISMATCH``).

Fee schedules (bps of notional; Sprint 2 / Sprint 3A, sources in phase0_probe/reports/lighter_field_verification.md
and phase0_probe/reports/three_venue_overlap.md):

* Arcus: equities 0 / 2.25, crypto 1.5 / 4.5 (live ``effectiveMakerFeePpm`` / ``effectiveTakerFeePpm``). No speed bump
  documented -> 0 ms.
* Hyperliquid core: 1.5 / 4.5 (base tier). Entropy HIP-3 dex ``io``: 0.30 / 0.90 (growth-mode deployer fee scale).
* Lighter (trading/trading-fees.md + developers/reference/account-types.md, 2026-12-01):
  Standard 0 / 0, taker 300 ms, maker 0 ms, cancel/modify 300 ms;
  Premium 0.4 / 2.8 (0 staked LIT), taker 140 ms, maker 0 ms, cancel/modify 0 ms (post-only no extra latency);
  Plus 0.5 / 0.5, taker 300 ms, maker 0 ms, cancel/modify 300 ms.

Quote currency: Arcus prices in USD with USDG collateral; HL / Lighter USDC. They are treated as quote-equivalent
(``QUOTE_EQUIVALENT``) for pricing; the USDG/USDC peg is guarded by the risk engine's ``STABLECOIN_DEPEG`` breaker
(Sprint 4A, ``risk.StablecoinPegState``) using ``VENUE_COLLATERAL``.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Mapping

from trader_core.dec import BPS, ONE, TWO, ZERO
from trader_core.models import ALL_PAIRS, CanonicalInstrument, FeeTier, Pair, VenueId, VenueInstrument

DEFAULT_ORACLE_MISMATCH_BPS = Decimal(100)
# Settlement / collateral stablecoin per venue (Sprint 3A overlap report + Sprint 4A REST: HL core and dex "io"
# ``meta.collateralToken`` = 0 = spotMeta token "USDC"; Lighter docs: USDC; Arcus: USD-quoted, USDG collateral).
VENUE_COLLATERAL: Mapping[VenueId, str] = MappingProxyType(
    {VenueId.ARCUS: "USDG", VenueId.HYPERLIQUID: "USDC", VenueId.LIGHTER: "USDC"})
QUOTE_EQUIVALENT = frozenset({"USD", "USDC"})      # Arcus "USD" (USDG collateral) ~ USDC; see module docstring

_ARCUS_FEES = {
    "equity": FeeTier("arcus_equity", Decimal(0), Decimal("2.25"), source="Arcus effective*FeePpm 0/225"),
    "crypto": FeeTier("arcus_crypto", Decimal("1.5"), Decimal("4.5"), source="Arcus effective*FeePpm 150/450"),
}
_HL_FEES = {
    "core": FeeTier("hl_core", Decimal("1.5"), Decimal("4.5"), source="HL base tier"),
    "io": FeeTier("hl_io", Decimal("0.30"), Decimal("0.90"), source="Entropy io growth mode"),
}
LIGHTER_TIERS: Mapping[str, FeeTier] = MappingProxyType({
    "standard": FeeTier("lighter_standard", Decimal(0), Decimal(0), taker_latency_ms=300, maker_latency_ms=0,
                        cancel_latency_ms=300, source="trading-fees.md / account-types.md"),
    "premium": FeeTier("lighter_premium", Decimal("0.4"), Decimal("2.8"), taker_latency_ms=140, maker_latency_ms=0,
                       cancel_latency_ms=0, source="trading-fees.md / account-types.md (0 staked LIT)"),
    "plus": FeeTier("lighter_plus", Decimal("0.5"), Decimal("0.5"), taker_latency_ms=300, maker_latency_ms=0,
                    cancel_latency_ms=300, source="trading-fees.md / account-types.md"),
})


class SpecError(ValueError):
    pass


@dataclass(frozen=True)
class SpecCheck:
    """Result of the cross-venue sanity check for ONE canonical symbol."""
    canonical_symbol: str
    ts_ms: int
    pair_deviation_bps: Mapping[Pair, Decimal]        # |pa − pb| / ((pa + pb) / 2) in bps, for pairs with both prices
    mismatched_pairs: frozenset[Pair]
    reasons: Mapping[Pair, str]

    def ok(self, pair: Pair) -> bool:
        return pair not in self.mismatched_pairs


def oracle_deviation_bps(pa: Decimal, pb: Decimal) -> Decimal:
    """Symmetric deviation: |pa − pb| / mean(pa, pb) × 10 000 (does not depend on which venue is 'reference')."""
    if pa <= ZERO or pb <= ZERO:
        raise SpecError("oracle prices must be positive")
    return abs(pa - pb) / ((pa + pb) / TWO) * BPS


def check_oracle_deviation(canonical_symbol: str, oracle_prices: Mapping[VenueId, Decimal], ts_ms: int,
                           threshold_bps: Decimal = DEFAULT_ORACLE_MISMATCH_BPS) -> SpecCheck:
    """Flag every venue pair whose oracle prices for the same canonical symbol deviate by MORE than ``threshold_bps``
    (default 100 bps) as ``SPEC_MISMATCH`` -> that pair is excluded from pair evaluation. Pairs with a missing price are
    not judged here (the structural check / health gates cover them)."""
    dev: dict[Pair, Decimal] = {}
    bad: set[Pair] = set()
    why: dict[Pair, str] = {}
    for pair in ALL_PAIRS:
        pa, pb = oracle_prices.get(pair.a), oracle_prices.get(pair.b)
        if pa is None or pb is None:
            continue
        d = oracle_deviation_bps(pa, pb)
        dev[pair] = d
        if d > threshold_bps:
            bad.add(pair)
            why[pair] = f"oracle deviation {d:.2f} bps > {threshold_bps} bps"
    return SpecCheck(canonical_symbol, ts_ms, MappingProxyType(dev), frozenset(bad), MappingProxyType(why))


class InstrumentRegistry:
    """Mapping canonical symbol <-> per-venue listing, fee tiers and SPEC_MISMATCH state.

    Structural rules checked at registration (any failure -> the affected pairs are SPEC_MISMATCH for that symbol):
    quote currency in ``QUOTE_EQUIVALENT``; ``multiplier == 1`` (a non-unit multiplier would make the base quantities of
    the two legs non-equivalent; Lighter ``multiplier`` semantics are TODO: VERIFY_FROM_DOCS, observed 1 everywhere)."""

    def __init__(self, lighter_tier: str = "standard",
                 oracle_threshold_bps: Decimal = DEFAULT_ORACLE_MISMATCH_BPS) -> None:
        if lighter_tier not in LIGHTER_TIERS:
            raise SpecError(f"unknown Lighter tier {lighter_tier!r}")
        self._lighter_tier = lighter_tier
        self.oracle_threshold_bps = oracle_threshold_bps
        self._instruments: dict[str, CanonicalInstrument] = {}
        self._native: dict[tuple[VenueId, str], str] = {}
        self._market_id: dict[tuple[VenueId, int], str] = {}
        self._structural_bad: dict[tuple[str, Pair], str] = {}
        self._oracle_checks: dict[str, SpecCheck] = {}

    # ------------------------------------------------------------------ instruments
    def register(self, inst: CanonicalInstrument) -> None:
        sym = inst.canonical_symbol
        if sym in self._instruments:
            raise SpecError(f"{sym} already registered")
        for lst in inst.listings:
            key = (lst.venue, lst.native_symbol)
            if key in self._native:
                raise SpecError(f"{lst.venue.name} native {lst.native_symbol} already mapped to {self._native[key]}")
        self._instruments[sym] = inst
        for lst in inst.listings:
            self._native[(lst.venue, lst.native_symbol)] = sym
            if lst.market_id is not None:
                self._market_id[(lst.venue, lst.market_id)] = sym
            problem = None
            if lst.quote_currency.upper() not in QUOTE_EQUIVALENT:
                problem = f"{lst.venue.name} quote {lst.quote_currency} not in {sorted(QUOTE_EQUIVALENT)}"
            elif lst.multiplier != ONE:
                problem = f"{lst.venue.name} multiplier {lst.multiplier} != 1"
            if problem:
                for pair in ALL_PAIRS:
                    if pair.contains(lst.venue):
                        self._structural_bad[(sym, pair)] = problem

    def get(self, canonical_symbol: str) -> CanonicalInstrument:
        try:
            return self._instruments[canonical_symbol]
        except KeyError as exc:
            raise SpecError(f"unknown canonical symbol {canonical_symbol}") from exc

    def symbols(self) -> tuple[str, ...]:
        return tuple(sorted(self._instruments))

    def canonical_for(self, venue: VenueId, native_symbol: str) -> str | None:
        return self._native.get((venue, native_symbol))

    def canonical_for_market_id(self, venue: VenueId, market_id: int) -> str | None:
        return self._market_id.get((venue, market_id))

    def listing(self, venue: VenueId, canonical_symbol: str) -> VenueInstrument | None:
        inst = self._instruments.get(canonical_symbol)
        return None if inst is None else inst.on(venue)

    def pairs_for(self, canonical_symbol: str) -> tuple[Pair, ...]:
        venues = self.get(canonical_symbol).venues
        return tuple(p for p in ALL_PAIRS if p.a in venues and p.b in venues)

    # ------------------------------------------------------------------ fees / tiers
    @property
    def lighter_tier(self) -> str:
        return self._lighter_tier

    def set_lighter_tier(self, tier: str) -> None:
        if tier not in LIGHTER_TIERS:
            raise SpecError(f"unknown Lighter tier {tier!r}")
        self._lighter_tier = tier

    def fee_tier(self, venue: VenueId, canonical_symbol: str) -> FeeTier:
        lst = self.listing(venue, canonical_symbol)
        if lst is None:
            raise SpecError(f"{canonical_symbol} not listed on {venue.name}")
        if venue is VenueId.LIGHTER:
            return LIGHTER_TIERS[self._lighter_tier]
        table = _ARCUS_FEES if venue is VenueId.ARCUS else _HL_FEES
        if lst.fee_class not in table:
            raise SpecError(f"{venue.name} has no fee class {lst.fee_class!r} (known: {sorted(table)})")
        return table[lst.fee_class]

    # ------------------------------------------------------------------ SPEC_MISMATCH
    def update_oracle_prices(self, canonical_symbol: str, oracle_prices: Mapping[VenueId, Decimal],
                             ts_ms: int) -> SpecCheck:
        chk = check_oracle_deviation(canonical_symbol, oracle_prices, ts_ms, self.oracle_threshold_bps)
        self._oracle_checks[canonical_symbol] = chk
        return chk

    def spec_mismatch_reason(self, canonical_symbol: str, pair: Pair) -> str | None:
        """None = the pair may be evaluated; otherwise the SPEC_MISMATCH reason (structural or oracle)."""
        if canonical_symbol not in self._instruments:
            return "unknown symbol"
        venues = self._instruments[canonical_symbol].venues
        if pair.a not in venues or pair.b not in venues:
            return "pair not listed on both venues"
        s = self._structural_bad.get((canonical_symbol, pair))
        if s:
            return s
        chk = self._oracle_checks.get(canonical_symbol)
        if chk is not None and not chk.ok(pair):
            return chk.reasons[pair]
        return None

    def copy_with_lighter_tier(self, tier: str) -> "InstrumentRegistry":
        """Same instruments / checks, different Lighter tier (what-if ranking without mutating the live registry)."""
        other = InstrumentRegistry(tier, self.oracle_threshold_bps)
        other._instruments = dict(self._instruments)
        other._native = dict(self._native)
        other._market_id = dict(self._market_id)
        other._structural_bad = dict(self._structural_bad)
        other._oracle_checks = dict(self._oracle_checks)
        return other


def hl_steps(sz_decimals: int, is_spot: bool = False) -> tuple[Decimal, Decimal]:
    """(tick_size, lot_size) bound for a Hyperliquid perp from ``szDecimals`` (hl tick-and-lot-size.md): prices allow
    at most ``6 − szDecimals`` decimals (and 5 significant figures, which is price-dependent and NOT captured by a
    fixed tick); lot = 10^-szDecimals."""
    max_dec = (8 if is_spot else 6) - sz_decimals
    return ONE.scaleb(-max_dec), ONE.scaleb(-sz_decimals)


__all__ = ["DEFAULT_ORACLE_MISMATCH_BPS", "LIGHTER_TIERS", "QUOTE_EQUIVALENT", "VENUE_COLLATERAL", "InstrumentRegistry", "SpecCheck",
           "SpecError", "check_oracle_deviation", "hl_steps", "oracle_deviation_bps"]
