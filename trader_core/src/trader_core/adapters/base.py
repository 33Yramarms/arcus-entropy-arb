"""Common adapter contract.

Every venue adapter is a PURE state machine: ``handle(msg, recv_ms)`` consumes one decoded frame (Decimal numbers,
see ``trader_core.dec.loads``) and returns a :class:`FeedResult` (books changed / invalidated, client control frames to
send, reconnect request, events). No adapter opens a socket, reads the clock or touches anything outside itself; the
transport (a later sprint) owns the connection and passes ``recv_ms`` from the injected clock. Each adapter keeps its
own per-symbol book state, so a fault on one venue (or one market) can never corrupt another.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable

from trader_core.dec import D, ZERO
from trader_core.models import BookView, OrderLevel, VenueId


class BookIntegrityError(Exception):
    """Malformed / inconsistent book data (non-positive price, negative size, crossed book, bad index ...)."""


@dataclass(frozen=True)
class KeepAlivePolicy:
    """How the transport must keep the connection alive (documented per venue)."""
    native_ping_interval_s: int | None      # websocket-protocol ping frames (None = library default disabled)
    json_ping_interval_ms: int | None       # application-level ping message (None = NEVER send one)
    json_ping_message: str | None
    watchdog_ms: int                        # no frame at all for this long -> reconnect
    note: str = ""


@dataclass(frozen=True)
class FeedResult:
    updated: tuple[str, ...] = ()            # native symbols whose BookView changed / was re-proven
    invalidated: tuple[str, ...] = ()        # native symbols whose book is no longer usable
    outgoing: tuple[dict[str, Any], ...] = ()  # control frames (subscribe / unsubscribe) for the transport
    reconnect: bool = False                  # the whole connection must be rebuilt
    events: tuple[tuple[str, str | None, str], ...] = ()   # (kind, native_symbol, detail)
    error: bool = False                      # this frame counted as an error (consecutive-error accounting)
    funding: tuple[tuple[str, Decimal, str], ...] = ()   # (native_symbol, hourly fraction, source field)
    oracle: tuple[tuple[str, Decimal, str], ...] = ()    # (native_symbol, oracle / index price, source field)


def merge(results: Iterable[FeedResult]) -> FeedResult:
    rs = list(results)
    return FeedResult(updated=tuple(x for r in rs for x in r.updated),
                      invalidated=tuple(x for r in rs for x in r.invalidated),
                      outgoing=tuple(x for r in rs for x in r.outgoing), reconnect=any(r.reconnect for r in rs),
                      events=tuple(x for r in rs for x in r.events), error=any(r.error for r in rs),
                      funding=tuple(x for r in rs for x in r.funding), oracle=tuple(x for r in rs for x in r.oracle))


class LocalBook:
    """Mutable local L2 book (Decimal) for one market; published as an immutable :class:`BookView`."""

    def __init__(self, venue: VenueId, native_symbol: str) -> None:
        self.venue, self.native_symbol = venue, native_symbol
        self.bids: dict[Decimal, Decimal] = {}
        self.asks: dict[Decimal, Decimal] = {}
        self.seq: int | None = None
        self.valid = False
        self.provisional = False            # Arcus: baselined but not yet proven by a contiguous delta
        self.exchange_ts_ms: int | None = None
        self.recv_ms: int | None = None
        self.confirmed_ms: int | None = None

    @property
    def ready(self) -> bool:
        return self.valid and not self.provisional

    def sorted_bids(self) -> list[tuple[Decimal, Decimal]]:
        return sorted(self.bids.items(), key=lambda kv: kv[0], reverse=True)

    def sorted_asks(self) -> list[tuple[Decimal, Decimal]]:
        return sorted(self.asks.items(), key=lambda kv: kv[0])

    def invalidate(self) -> None:
        self.bids.clear()
        self.asks.clear()
        self.seq = None
        self.valid = False
        self.provisional = False
        self.confirmed_ms = None

    def replace(self, bids: Iterable[tuple[Decimal, Decimal]], asks: Iterable[tuple[Decimal, Decimal]]) -> None:
        self.bids = {p: s for p, s in bids if s > ZERO}
        self.asks = {p: s for p, s in asks if s > ZERO}

    def upsert(self, side: dict[Decimal, Decimal], price: Decimal, size: Decimal) -> None:
        if price <= ZERO or size < ZERO:
            raise BookIntegrityError(f"bad level price={price} size={size}")
        if size == ZERO:
            side.pop(price, None)
        else:
            side[price] = size

    def truncate(self, n: int) -> None:
        if len(self.bids) > n:
            self.bids = dict(self.sorted_bids()[:n])
        if len(self.asks) > n:
            self.asks = dict(self.sorted_asks()[:n])

    def check_not_crossed(self) -> None:
        if self.bids and self.asks and max(self.bids) >= min(self.asks):
            raise BookIntegrityError(f"crossed book bid {max(self.bids)} >= ask {min(self.asks)}")

    def view(self, canonical_symbol: str) -> BookView | None:
        if not self.ready or self.recv_ms is None or self.confirmed_ms is None:
            return None
        return BookView(venue=self.venue, canonical_symbol=canonical_symbol, native_symbol=self.native_symbol,
                        bids=tuple(OrderLevel(p, s) for p, s in self.sorted_bids()),
                        asks=tuple(OrderLevel(p, s) for p, s in self.sorted_asks()),
                        seq=self.seq, exchange_ts_ms=self.exchange_ts_ms, recv_ms=self.recv_ms,
                        confirmed_ms=self.confirmed_ms)


def level(price: Any, size: Any) -> tuple[Decimal, Decimal]:
    """Validated (price, size): price > 0 and size >= 0 on EVERY path (snapshot and incremental)."""
    p, s = D(price), D(size)
    if p <= ZERO or s < ZERO:
        raise BookIntegrityError(f"bad level price={price!r} size={size!r}")
    return p, s


class VenueFeedAdapter(ABC):
    """Uniform read-only adapter interface (one instance per venue connection)."""

    venue: VenueId
    keepalive: KeepAlivePolicy

    def __init__(self) -> None:
        self.connected = False
        self.last_frame_ms: int | None = None
        self.consecutive_errors = 0
        self.total_errors = 0

    @abstractmethod
    def subscribe_messages(self) -> list[dict[str, Any]]:
        """Client frames to send right after (re)connecting."""

    @abstractmethod
    def _handle(self, msg: dict[str, Any], recv_ms: int) -> FeedResult:
        ...

    @abstractmethod
    def books(self) -> dict[str, LocalBook]:
        """native symbol -> local book."""

    def handle(self, msg: dict[str, Any], recv_ms: int) -> FeedResult:
        self.last_frame_ms = recv_ms
        res = self._handle(msg, recv_ms)
        if res.error:
            self.consecutive_errors += 1
            self.total_errors += 1
        elif res.updated:
            self.consecutive_errors = 0
        return res

    def on_connected(self, now_ms: int) -> list[dict[str, Any]]:
        self.connected = True
        self.last_frame_ms = now_ms
        return self.subscribe_messages()

    def on_disconnected(self) -> tuple[str, ...]:
        """Connection lost: every book of this venue becomes unusable (fresh snapshots after reconnect)."""
        self.connected = False
        for b in self.books().values():
            b.invalidate()
        return tuple(self.books())

    def on_tick(self, now_ms: int) -> FeedResult:
        """Periodic housekeeping called by the transport (>= once a second). Default: nothing (Sprint 5A: Arcus
        per-market silence detection overrides it)."""
        return FeedResult()

    def silence_ms(self, now_ms: int) -> int | None:
        return None if self.last_frame_ms is None else now_ms - self.last_frame_ms

    def book_view(self, native_symbol: str, canonical_symbol: str) -> BookView | None:
        b = self.books().get(native_symbol)
        return None if b is None else b.view(canonical_symbol)
