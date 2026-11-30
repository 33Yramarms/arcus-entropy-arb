"""Multi-venue aggregator with strict single-venue fault isolation.

State is keyed by ``(VenueId, canonical_symbol)``: the latest immutable :class:`BookView`, plus per-venue connection
health. Health of one leg (venue, symbol) at time ``now`` (injected clock) is, in priority order:

1. ``UNHEALTHY`` — venue disconnected, forced unhealthy (operator / transport), watchdog silence (no frame for the
   adapter's ``keepalive.watchdog_ms``) or ``consecutive_errors >= max_consecutive_errors``;
2. ``NOT_READY`` — no proven book (no snapshot yet, resync / gap / provisional baseline);
3. ``STALE`` — book not proven current for more than ``max_staleness_ms`` (``now − confirmed_ms``);
4. ``HEALTHY``.

A pair is ACTIVE for a symbol only if BOTH legs are HEALTHY; otherwise it is masked with the reason. Because health
is evaluated per leg, a failing venue masks exactly the 2 pairs that contain it and the third pair keeps producing.
Every adapter call is wrapped: an unexpected exception from one venue's adapter marks that venue's error streak and
invalidates its books, and is never propagated to the caller (zero cross-venue impact).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Mapping

from trader_core.adapters.base import FeedResult, VenueFeedAdapter
from trader_core.clock import Clock
from trader_core.models import ALL_PAIRS, BookView, FundingQuote, Pair, VenueHealth, VenueId
from trader_core.registry import InstrumentRegistry

log = logging.getLogger("trader_core.aggregator")


@dataclass(frozen=True)
class VenueRuntimeConfig:
    max_staleness_ms: int = 2_000
    max_consecutive_errors: int = 5


@dataclass(frozen=True)
class AggregatorState:
    """Immutable point-in-time view handed to the evaluator and the risk engine."""
    now_ms: int
    books: Mapping[tuple[VenueId, str], BookView]
    health: Mapping[tuple[VenueId, str], VenueHealth]
    consecutive_errors: Mapping[VenueId, int]
    oracle: Mapping[tuple[VenueId, str], Decimal]
    funding: Mapping[tuple[VenueId, str], FundingQuote]
    max_staleness_ms: Mapping[VenueId, int] = field(default_factory=lambda: MappingProxyType({}))

    def book(self, venue: VenueId, symbol: str) -> BookView | None:
        return self.books.get((venue, symbol))

    def leg_health(self, venue: VenueId, symbol: str) -> VenueHealth:
        return self.health.get((venue, symbol), VenueHealth.NOT_READY)

    def pair_active(self, symbol: str, pair: Pair) -> bool:
        return all(self.leg_health(v, symbol) is VenueHealth.HEALTHY for v in (pair.a, pair.b))

    def mask_reason(self, symbol: str, pair: Pair) -> str | None:
        bad = [f"{v.name}={self.leg_health(v, symbol).value}" for v in (pair.a, pair.b)
               if self.leg_health(v, symbol) is not VenueHealth.HEALTHY]
        return ", ".join(bad) if bad else None


class MultiVenueAggregator:
    def __init__(self, clock: Clock, registry: InstrumentRegistry, adapters: Mapping[VenueId, VenueFeedAdapter],
                 config: Mapping[VenueId, VenueRuntimeConfig] | None = None) -> None:
        self.clock, self.registry = clock, registry
        self.adapters = dict(adapters)
        for v, a in self.adapters.items():
            if a.venue is not v:
                raise ValueError(f"adapter for {v.name} reports venue {a.venue.name}")
        self.config = {v: (config or {}).get(v, VenueRuntimeConfig()) for v in VenueId}
        self._books: dict[tuple[VenueId, str], BookView] = {}
        self._oracle: dict[tuple[VenueId, str], Decimal] = {}
        self._funding: dict[tuple[VenueId, str], FundingQuote] = {}
        self._forced_unhealthy: dict[VenueId, str] = {}
        self._crash_errors: dict[VenueId, int] = {v: 0 for v in VenueId}
        self.events: list[tuple[int, VenueId, str | None, str, str]] = []    # (ts, venue, symbol, kind, detail)

    # ------------------------------------------------------------------ transport hooks
    def on_connected(self, venue: VenueId) -> list[dict[str, Any]]:
        self._forced_unhealthy.pop(venue, None)
        return self.adapters[venue].on_connected(self.clock.now_ms())

    def on_disconnected(self, venue: VenueId, reason: str = "") -> None:
        natives = self.adapters[venue].on_disconnected()
        self._drop(venue, natives)
        self._event(venue, None, "disconnected", reason)

    def force_unhealthy(self, venue: VenueId, reason: str) -> None:
        self._forced_unhealthy[venue] = reason
        self._event(venue, None, "forced_unhealthy", reason)

    def clear_forced(self, venue: VenueId) -> None:
        self._forced_unhealthy.pop(venue, None)

    def on_message(self, venue: VenueId, msg: dict[str, Any]) -> FeedResult:
        """Feed one decoded frame of ``venue``. Never raises; returns the adapter result (control frames etc.)."""
        return self._guarded(venue, lambda a, now: a.handle(msg, now))

    def on_tick(self, venue: VenueId) -> FeedResult:
        """Sprint 5A: periodic adapter housekeeping (Arcus per-market silence, HL pending reconciliation)."""
        return self._guarded(venue, lambda a, now: a.on_tick(now))

    def on_rest_snapshot(self, venue: VenueId, native: str, body: Any) -> FeedResult:
        """Sprint 5A: a read-only REST book snapshot for reconciliation (HL ``l2Book``). Adapters without a
        ``reconcile_snapshot`` method ignore it."""
        def call(a: VenueFeedAdapter, now: int) -> FeedResult:
            fn = getattr(a, "reconcile_snapshot", None)
            return FeedResult() if fn is None else fn(native, body, now)
        return self._guarded(venue, call)

    def _guarded(self, venue: VenueId, call: Any) -> FeedResult:
        now = self.clock.now_ms()
        adapter = self.adapters.get(venue)
        if adapter is None:
            return FeedResult()
        try:
            res = call(adapter, now)
        except Exception as exc:                      # noqa: BLE001 — isolation boundary: never leak to other venues
            self._crash_errors[venue] += 1
            adapter.consecutive_errors += 1
            natives = tuple(adapter.books())
            for b in adapter.books().values():
                b.invalidate()
            self._drop(venue, natives)
            self._event(venue, None, "adapter_exception", f"{type(exc).__name__}: {exc}")
            log.warning("%s adapter exception isolated: %r", venue.name, exc)
            return FeedResult(invalidated=natives, reconnect=True, error=True)
        self._apply(venue, adapter, res, now)
        return res

    # ------------------------------------------------------------------ internals
    def _canonical(self, venue: VenueId, native: str) -> str | None:
        return self.registry.canonical_for(venue, native)

    def _drop(self, venue: VenueId, natives: tuple[str, ...]) -> None:
        for n in natives:
            sym = self._canonical(venue, n)
            if sym is not None:
                self._books.pop((venue, sym), None)

    def _apply(self, venue: VenueId, adapter: VenueFeedAdapter, res: FeedResult, now: int) -> None:
        self._drop(venue, res.invalidated)
        for n in res.updated:
            sym = self._canonical(venue, n)
            if sym is None:
                continue
            view = adapter.book_view(n, sym)
            if view is None:
                self._books.pop((venue, sym), None)
            else:
                self._books[(venue, sym)] = view
        for n, px, _src in res.oracle:
            sym = self._canonical(venue, n)
            if sym is not None:
                self._oracle[(venue, sym)] = px
        for n, rate, src in res.funding:
            sym = self._canonical(venue, n)
            if sym is not None:
                self._funding[(venue, sym)] = FundingQuote(venue, sym, rate, now, src)
        for kind, n, detail in res.events:
            self._event(venue, None if n is None else (self._canonical(venue, n) or n), kind, detail)

    def _event(self, venue: VenueId, symbol: str | None, kind: str, detail: str) -> None:
        self.events.append((self.clock.now_ms(), venue, symbol, kind, detail))
        if len(self.events) > 10_000:
            del self.events[:5_000]

    def set_oracle_price(self, venue: VenueId, symbol: str, price: Decimal) -> None:
        """Manual / REST-sourced oracle price (e.g. from a read-only REST poll in a later sprint)."""
        if not isinstance(price, Decimal) or price <= 0:
            raise ValueError("oracle price must be a positive Decimal")
        self._oracle[(venue, symbol)] = price

    def book(self, venue: VenueId, symbol: str) -> BookView | None:
        """Latest published book (no state snapshot built) — Sprint 5A live paper matching."""
        return self._books.get((venue, symbol))

    # ------------------------------------------------------------------ health
    def venue_unhealthy_reason(self, venue: VenueId, now: int | None = None) -> str | None:
        now = self.clock.now_ms() if now is None else now
        a = self.adapters.get(venue)
        if a is None:
            return "no adapter"
        if venue in self._forced_unhealthy:
            return f"forced: {self._forced_unhealthy[venue]}"
        if not a.connected:
            return "disconnected"
        sil = a.silence_ms(now)
        if sil is not None and sil > a.keepalive.watchdog_ms:
            return f"silent {sil} ms > watchdog {a.keepalive.watchdog_ms} ms"
        if a.consecutive_errors >= self.config[venue].max_consecutive_errors:
            return f"consecutive errors {a.consecutive_errors}"
        return None

    def health(self, venue: VenueId, symbol: str, now: int | None = None) -> VenueHealth:
        now = self.clock.now_ms() if now is None else now
        if self.venue_unhealthy_reason(venue, now) is not None:
            return VenueHealth.UNHEALTHY
        view = self._books.get((venue, symbol))
        if view is None:
            return VenueHealth.NOT_READY
        if view.is_stale(now, self.config[venue].max_staleness_ms):
            return VenueHealth.STALE
        return VenueHealth.HEALTHY

    def active_pairs(self, symbol: str) -> tuple[Pair, ...]:
        st = self.state()
        return tuple(p for p in self.registry.pairs_for(symbol) if st.pair_active(symbol, p))

    def state(self) -> AggregatorState:
        now = self.clock.now_ms()
        health: dict[tuple[VenueId, str], VenueHealth] = {}
        for sym in self.registry.symbols():
            for v in self.registry.get(sym).venues:
                health[(v, sym)] = self.health(v, sym, now)
        errors = {v: (self.adapters[v].consecutive_errors if v in self.adapters else 0) for v in VenueId}
        return AggregatorState(now_ms=now, books=MappingProxyType(dict(self._books)),
                               health=MappingProxyType(health), consecutive_errors=MappingProxyType(errors),
                               oracle=MappingProxyType(dict(self._oracle)),
                               funding=MappingProxyType(dict(self._funding)),
                               max_staleness_ms=MappingProxyType({v: c.max_staleness_ms
                                                                  for v, c in self.config.items()}))


__all__ = ["ALL_PAIRS", "AggregatorState", "MultiVenueAggregator", "VenueRuntimeConfig"]
