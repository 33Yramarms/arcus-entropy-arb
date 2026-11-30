"""Deterministic paper exchange for the three venues (PURE simulation on an injected FakeClock; no network).

It implements :class:`trader_core.oms.ExchangeGateway` and is the ONLY gateway implementation in the package
(static guard). Everything it produces is SIMULATED: fills are matched against the replayed / synthetic visible
book, never against a venue. Nothing here is a statement about real execution quality or real profit.

Timing model (``PaperVenueRules``; all integer ms, FakeClock):
  request leaves the client at ``t``  ->  reaches the venue at ``t + latency_ms``  ->  executes at
  ``arrival + speed bump`` (Lighter only; per-API-key FIFO: a tx never executes before an earlier tx on the same key,
  core-concepts docs)  ->  every report (ack / fill / cancel / reject) reaches the client ``latency_ms`` after the
  venue produced it. Results are only ever delivered through :meth:`poll` (asynchronous, never a synchronous
  confirmation of a fill).

Venue rules (defaults; sources = docs snapshots in phase0_probe/docs_snapshot + /docs fetched in Sprint 4B):
* Arcus — latency 10 ms one-way (≈ 20 ms round trip, operator spec); order types LIMIT / MARKET; TIF GTT / IOC / FOK /
  ALO(= POST_ONLY) (place-order ``TimeInForce`` enum). ``goodTilTime`` is REQUIRED for every order incl. IOC / FOK and
  must be ≥ ~1 month ahead (place-order docs) — modelled as ``expiry_ms >= arrival + 30 days`` (exact month length:
  TODO: VERIFY_FROM_DOCS). Answer = 202 Accepted (ACK) then stream events; post-only that would cross ->
  REJECT ``POST_ONLY_WOULD_CROSS``; FOK not fully fillable -> CANCELED ``FOK_FAILED``; IOC remainder -> CANCELED.
* Hyperliquid — latency 420 ms one-way (green-poke-1 measured); TIF Alo / Ioc / Gtc only (exchange-endpoint docs):
  FOK is REJECTED; every price must already satisfy the 5-significant-figure / ``6 − szDecimals`` rule
  (``hl_format.is_valid_price``; integers always valid) and sizes ``szDecimals`` — otherwise REJECTED (the coordinator
  formats with ``hl_format.format_price`` before sending). The response carries the immediate result: ACK + fills.
* Lighter — latency 153 ms one-way (green-poke-1 measured) + account-tier speed bump from the registry tier
  (Standard: taker 300 ms, cancel/modify 300 ms, post-only 0 ms; Premium: taker 140 ms, cancel 0 ms, post-only 0 ms;
  account-types docs). TIF IOC / GTT / POST_ONLY; FOK REJECTED. ``orderExpiry``: IOC / MARKET must be ``0``;
  GTT / POST_ONLY must be a Unix-ms timestamp 5 min .. 30 days ahead (order-parameters table), else REJECTED.
  ``client_order_index`` must be 1 .. 2^48 − 1 and not belong to a live order (error 21728 "client order index
  already exists"). Nonce: the API accepts only ``expected_nonce`` (= previous + 1); a wrong nonce is rejected
  WITHOUT consuming it; once accepted the nonce is consumed. The API answer (ACK = "tx accepted") arrives after one
  round trip, BEFORE the bumped execution; fills / cancels come later (async). A cancel is a tx: own nonce, cancel
  bump, FIFO behind the create.
* Tick / lot alignment and the registry ``min_notional`` (not for reduce-only) are checked on every venue.

Matching (visible depth only, no queue model, the replay book is NOT depleted by our own fills — optimistic for
repeated orders, fine for orders far smaller than the visible depth):
* taker (IOC / MARKET / FOK / crossing part of GTT): walk the opposite side up to the limit (= worst acceptable)
  price, one fill per level, taker fee; partial fills when the depth inside the limit is short.
* resting (GTT / POST_ONLY): fills as maker at ITS OWN price when the opposite touch trades through it (buy: best ask
  <= limit; sell: best bid >= limit), at most the depth available at or through the limit, once per new book
  CONTENT version (a heartbeat re-proof of the same levels is not new liquidity); or by explicit
  :meth:`force_fill` (chaos tests). Maker fee.
Fees: registry fee tier (Lighter tier aware), USD = qty × price × bps / 10⁴.

Fault injection (deterministic): ``drop_next_requests`` (request lost before the venue), ``drop_reports_for`` (venue
executes, every report for that order is lost), ``reject_next`` (venue rejects), ``duplicate_fill_reports`` (each fill
report delivered N times), ``set_down`` (venue disconnected: requests and reports lost while down).
"""
from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable

from trader_core.clock import Clock
from trader_core.dec import BPS, ZERO
from trader_core.hl_format import is_valid_price, is_valid_size
from trader_core.models import BookView, Side, VenueId
from trader_core.oms import (ARCUS_MIN_GTT_AHEAD_MS, LIGHTER_MAX_CLIENT_ORDER_INDEX, EventKind, ExchangeEvent, FillReport, OrderSnapshot,
                             OrderStatus, OrderType, QueryResult, TimeInForce, VenueOrderState)
from trader_core.registry import LIGHTER_TIERS, InstrumentRegistry

LIGHTER_MIN_EXPIRY_AHEAD_MS = 5 * 60_000             # order-parameters table: 5 minutes .. 30 days ahead
LIGHTER_MAX_EXPIRY_AHEAD_MS = 30 * 86_400_000
BookFn = Callable[[VenueId, str], "BookView | None"]


@dataclass(frozen=True)
class PaperVenueRules:
    venue: VenueId
    latency_ms: int                                  # one-way client <-> venue
    taker_bump_ms: int = 0
    maker_bump_ms: int = 0
    cancel_bump_ms: int = 0
    tifs: frozenset[TimeInForce] = frozenset(TimeInForce)
    order_types: frozenset[OrderType] = frozenset(OrderType)
    keyed_fifo: bool = False                         # Lighter: tx queue per API key


def default_rules(registry: InstrumentRegistry, latency_ms: dict[VenueId, int] | None = None) -> dict[VenueId,
                                                                                                     PaperVenueRules]:
    lat = {VenueId.ARCUS: 10, VenueId.HYPERLIQUID: 420, VenueId.LIGHTER: 153}
    lat.update(latency_ms or {})
    lt = LIGHTER_TIERS[registry.lighter_tier]
    T = TimeInForce
    return {
        VenueId.ARCUS: PaperVenueRules(VenueId.ARCUS, lat[VenueId.ARCUS], tifs=frozenset({T.GTT, T.IOC, T.FOK, T.POST_ONLY})),
        VenueId.HYPERLIQUID: PaperVenueRules(VenueId.HYPERLIQUID, lat[VenueId.HYPERLIQUID],
                                             tifs=frozenset({T.GTT, T.IOC, T.POST_ONLY})),
        VenueId.LIGHTER: PaperVenueRules(VenueId.LIGHTER, lat[VenueId.LIGHTER], taker_bump_ms=lt.taker_latency_ms,
                                         maker_bump_ms=lt.maker_latency_ms, cancel_bump_ms=lt.cancel_latency_ms,
                                         tifs=frozenset({T.GTT, T.IOC, T.POST_ONLY}), keyed_fifo=True),
    }


@dataclass
class _PaperOrder:
    snap: OrderSnapshot
    arrival_ms: int
    exchange_order_id: str
    filled: Decimal = ZERO
    fills: list[FillReport] = field(default_factory=list)
    state: str = "pending"                         # pending -> resting / done
    final: OrderStatus | None = None
    reason: str = ""
    last_book_key: tuple[int, int] | None = None
    reports_dropped: bool = False
    cancel_sent_ms: int | None = None              # Sprint 5A: client sent a cancel (cancel window starts)

    @property
    def remaining(self) -> Decimal:
        return self.snap.request.qty - self.filled


class PaperExchange:
    def __init__(self, clock: Clock, registry: InstrumentRegistry, book_fn: BookFn,
                 rules: dict[VenueId, PaperVenueRules] | None = None, *, lighter_next_nonce: int = 1) -> None:
        self.clock, self.registry, self.book_fn = clock, registry, book_fn
        self.rules = rules or default_rules(registry)
        self._heap: list[tuple[int, int, str, object]] = []
        self._seq = 0
        self._orders: dict[str, _PaperOrder] = {}
        self._outbox: list[ExchangeEvent] = []
        self._trade_n = 0
        self._oid_n = 0
        self.lighter_expected_nonce = lighter_next_nonce
        self._key_free_ms = 0                          # Lighter per-key FIFO: earliest next execution
        # fault injection
        self._drop_requests: dict[VenueId, int] = {}
        self._reject_next: dict[VenueId, list[str]] = {}
        self._drop_reports: set[str] = set()
        self._drop_reports_next: dict[VenueId, int] = {}
        self.queries = 0
        self.duplicate_fill_reports = 1
        self._down: set[VenueId] = set()
        # stats
        self.received: dict[VenueId, int] = {v: 0 for v in VenueId}
        self.accepted: dict[VenueId, int] = {v: 0 for v in VenueId}
        self.rejections: list[tuple[VenueId, str, str]] = []
        self.all_fills: list[FillReport] = []
        self.cancels_lost_race = 0
        # Sprint 5A live-book stats, per venue: cancels that executed after the order was already done (lost the
        # race), and maker fills that happened inside the cancel window (cancel sent, not yet executed — Lighter
        # Standard: 300 ms cancel speed bump + latency)
        self.cancel_race_lost_by_venue: dict[VenueId, int] = {v: 0 for v in VenueId}
        self.fills_in_cancel_window_by_venue: dict[VenueId, int] = {v: 0 for v in VenueId}

    # ------------------------------------------------------------------ fault injection
    def drop_next_requests(self, venue: VenueId, n: int = 1) -> None:
        self._drop_requests[venue] = self._drop_requests.get(venue, 0) + n

    def drop_reports_for(self, client_order_id: str) -> None:
        self._drop_reports.add(client_order_id)

    def drop_reports_next(self, venue: VenueId, n: int = 1) -> None:
        """The next ``n`` requests on ``venue`` reach the venue and execute, but every report for them is lost."""
        self._drop_reports_next[venue] = self._drop_reports_next.get(venue, 0) + n

    def reject_next(self, venue: VenueId, reason: str, n: int = 1) -> None:
        self._reject_next.setdefault(venue, []).extend([reason] * n)

    def set_down(self, venue: VenueId, down: bool = True) -> None:
        (self._down.add if down else self._down.discard)(venue)

    # ------------------------------------------------------------------ scheduling
    def _at(self, ts: int, kind: str, payload: object) -> None:
        self._seq += 1
        heapq.heappush(self._heap, (ts, self._seq, kind, payload))

    def next_event_ms(self) -> int | None:
        return self._heap[0][0] if self._heap else None

    def _report(self, venue: VenueId, produced_ms: int, ev: ExchangeEvent, coid: str) -> None:
        if coid in self._drop_reports:
            po = self._orders.get(coid)
            if po is not None:
                po.reports_dropped = True
            return
        n = self.duplicate_fill_reports if ev.kind is EventKind.FILL else 1
        for _ in range(n):
            self._at(produced_ms + self.rules[venue].latency_ms, "deliver", ev)

    # ------------------------------------------------------------------ gateway API
    def submit(self, order: OrderSnapshot) -> None:
        v = order.venue
        self.received[v] += 1
        now = self.clock.now_ms()
        if v in self._down:
            return
        if self._drop_requests.get(v, 0) > 0:
            self._drop_requests[v] -= 1
            return
        if self._drop_reports_next.get(v, 0) > 0:
            self._drop_reports_next[v] -= 1
            self._drop_reports.add(order.client_order_id)
        self._at(now + self.rules[v].latency_ms, "arrive", order)

    def cancel(self, order: OrderSnapshot) -> None:
        v = order.venue
        po = self._orders.get(order.client_order_id)
        if po is not None and po.cancel_sent_ms is None:
            po.cancel_sent_ms = self.clock.now_ms()
        if v in self._down:
            return
        self._at(self.clock.now_ms() + self.rules[v].latency_ms, "cancel_arrive", order)

    def query(self, venue: VenueId, client_order_id: str) -> QueryResult:
        self.queries += 1
        nn = self.lighter_expected_nonce if venue is VenueId.LIGHTER else None
        po = self._orders.get(client_order_id)
        if po is None or venue in self._down:
            return QueryResult(None, nn)
        if po.state == "done":
            st = po.final or OrderStatus.CANCELED
        else:
            st = OrderStatus.PARTIALLY_FILLED if po.filled > ZERO else OrderStatus.ACKED
        return QueryResult(VenueOrderState(client_order_id, st, po.filled, tuple(po.fills), po.exchange_order_id,
                                           po.reason), nn)

    def poll(self, now_ms: int) -> list[ExchangeEvent]:
        while self._heap and self._heap[0][0] <= now_ms:
            ts, _s, kind, payload = heapq.heappop(self._heap)
            getattr(self, f"_on_{kind}")(ts, payload)
        self._check_resting(now_ms)
        while self._heap and self._heap[0][0] <= now_ms:          # reports produced by resting fills at now
            ts, _s, kind, payload = heapq.heappop(self._heap)
            getattr(self, f"_on_{kind}")(ts, payload)
        out, self._outbox = self._outbox, []
        return out

    def force_fill(self, client_order_id: str, qty: Decimal, price: Decimal | None = None) -> None:
        """Chaos / synthetic replay: the resting order is hit for ``qty`` at the venue's current time."""
        po = self._orders[client_order_id]
        if po.state != "resting":
            raise ValueError(f"{client_order_id} is not resting ({po.state})")
        self._fill(po, min(qty, po.remaining), price or po.snap.request.price, "maker", self.clock.now_ms())

    # ------------------------------------------------------------------ handlers
    def _on_deliver(self, ts: int, ev: object) -> None:
        assert isinstance(ev, ExchangeEvent)
        if ev.venue in self._down:
            return
        self._outbox.append(ev)

    def _reject(self, po_or_snap: OrderSnapshot, ts: int, reason: str) -> None:
        coid = po_or_snap.client_order_id
        self.rejections.append((po_or_snap.venue, coid, reason))
        self._report(po_or_snap.venue, ts, ExchangeEvent(EventKind.REJECT, po_or_snap.venue, coid, ts, reason=reason),
                     coid)

    def _validate(self, o: OrderSnapshot, ts: int) -> str | None:
        r, rules = o.request, self.rules[o.venue]
        if r.order_type not in rules.order_types:
            return f"unsupported order type {r.order_type.value}"
        if r.tif not in rules.tifs:
            return f"unsupported time in force {r.tif.value}"
        if r.order_type is OrderType.MARKET and r.tif is not TimeInForce.IOC and o.venue is not VenueId.ARCUS:
            return "market orders must be IOC"
        lst = self.registry.listing(o.venue, r.canonical_symbol)
        if lst is None:
            return "unknown market"
        if o.venue is VenueId.HYPERLIQUID:
            szd = _decimals_of(lst.lot_size)
            if not is_valid_price(r.price, szd):
                return f"invalid HL price {r.price} (5 significant figures / {6 - szd} decimals)"
            if not is_valid_size(r.qty, szd):
                return f"invalid HL size {r.qty} (szDecimals {szd})"
        else:
            if (r.price / lst.tick_size) % 1 != 0:
                return f"Tick: price {r.price} not a multiple of {lst.tick_size}"
            if (r.qty / lst.lot_size) % 1 != 0:
                return f"Tick: size {r.qty} not a multiple of {lst.lot_size}"
        if not r.reduce_only and r.qty * r.price < lst.min_notional:
            return f"below min notional {lst.min_notional}"
        if o.venue is VenueId.ARCUS and r.expiry_ms < ts + ARCUS_MIN_GTT_AHEAD_MS:
            return "goodTilTime must be at least one month ahead"
        if o.venue is VenueId.LIGHTER:
            idx = o.client_order_index
            if idx is None or not 1 <= idx <= LIGHTER_MAX_CLIENT_ORDER_INDEX:
                return "21727 invalid client order index"
            if r.tif is TimeInForce.IOC or r.order_type is OrderType.MARKET:
                if r.expiry_ms != 0:
                    return "21711 invalid expiry (IOC / market orderExpiry must be 0)"
            elif not ts + LIGHTER_MIN_EXPIRY_AHEAD_MS <= r.expiry_ms <= ts + LIGHTER_MAX_EXPIRY_AHEAD_MS:
                return "21711 invalid expiry (GTT / post-only orderExpiry must be 5 min .. 30 days ahead)"
        return None

    def _on_arrive(self, ts: int, order: object) -> None:
        assert isinstance(order, OrderSnapshot)
        o, v, rules = order, order.venue, self.rules[order.venue]
        if o.client_order_id in self._orders:
            self._reject(o, ts, "DUPLICATE_CLIENT_ID")
            return
        forced = self._reject_next.get(v)
        if forced:
            self._reject(o, ts, forced.pop(0))
            return
        if v is VenueId.LIGHTER:
            if o.nonce != self.lighter_expected_nonce:      # API server: wrong nonce, NOT consumed
                self._reject(o, ts, f"21104 invalid nonce {o.nonce} (expected {self.lighter_expected_nonce})")
                return
        why = self._validate(o, ts)
        if why is not None:
            if v is VenueId.LIGHTER:
                self.lighter_expected_nonce += 1           # sequencer-level reject consumes the nonce (no-op tx)
            self._reject(o, ts, why)
            return
        if v is VenueId.LIGHTER:
            live = {p.snap.client_order_index for p in self._orders.values()
                    if p.snap.venue is VenueId.LIGHTER and p.state != "done"}
            self.lighter_expected_nonce += 1
            if o.client_order_index in live:
                self._reject(o, ts, "21728 client order index already exists")
                return
        self._oid_n += 1
        po = _PaperOrder(o, ts, f"{v.value[:2]}-oid-{self._oid_n}")
        self._orders[o.client_order_id] = po
        self.accepted[v] += 1
        self._report(v, ts, ExchangeEvent(EventKind.ACK, v, o.client_order_id, ts, exchange_order_id=po.exchange_order_id),
                     o.client_order_id)
        bump = rules.maker_bump_ms if o.request.tif is TimeInForce.POST_ONLY else rules.taker_bump_ms
        exec_ms = ts + bump
        if rules.keyed_fifo:
            exec_ms = max(exec_ms, self._key_free_ms)
            self._key_free_ms = exec_ms
        self._at(exec_ms, "execute", po)

    def _on_execute(self, ts: int, po: object) -> None:
        assert isinstance(po, _PaperOrder)
        r, v = po.snap.request, po.snap.venue
        book = self.book_fn(v, r.canonical_symbol)
        crosses = book is not None and _crosses(book, r.side, r.price)
        if r.tif is TimeInForce.POST_ONLY:
            if crosses:
                if v is VenueId.ARCUS:
                    self._done(po, ts, OrderStatus.REJECTED, "POST_ONLY_WOULD_CROSS", EventKind.REJECT)
                else:
                    self._done(po, ts, OrderStatus.CANCELED, "post-only would cross", EventKind.CANCELED)
                return
            po.state = "resting"
            po.last_book_key = _book_key(book)
            return
        avail = _walk(book, r.side, r.price) if book is not None else []
        if r.tif is TimeInForce.FOK and sum((q for _p, q in avail), ZERO) < po.remaining:
            self._done(po, ts, OrderStatus.CANCELED, "FOK_FAILED", EventKind.CANCELED)
            return
        for px, q in avail:
            if po.remaining == ZERO:
                break
            self._fill(po, min(q, po.remaining), px, "taker", ts)
        if po.remaining == ZERO:
            self._done(po, ts, OrderStatus.FILLED, "filled", None)
        elif r.tif in (TimeInForce.IOC, TimeInForce.FOK) or r.order_type is OrderType.MARKET:
            self._done(po, ts, OrderStatus.CANCELED, "IOC remainder canceled" if po.filled else "IOC_CANCELED",
                       EventKind.CANCELED)
        else:
            po.state = "resting"
            po.last_book_key = _book_key(book)

    def _on_cancel_arrive(self, ts: int, order: object) -> None:
        assert isinstance(order, OrderSnapshot)
        rules = self.rules[order.venue]
        if order.venue is VenueId.LIGHTER:
            if order.cancel_nonce != self.lighter_expected_nonce:
                self._report(order.venue, ts, ExchangeEvent(EventKind.CANCEL_REJECTED, order.venue,
                                                            order.client_order_id, ts,
                                                            reason=f"21104 invalid nonce {order.cancel_nonce}"),
                             order.client_order_id)
                return
            self.lighter_expected_nonce += 1
        exec_ms = ts + rules.cancel_bump_ms
        if rules.keyed_fifo:
            exec_ms = max(exec_ms, self._key_free_ms)
            self._key_free_ms = exec_ms
        self._at(exec_ms, "cancel_execute", order.client_order_id)

    def _on_cancel_execute(self, ts: int, coid: object) -> None:
        assert isinstance(coid, str)
        po = self._orders.get(coid)
        if po is None or po.state == "pending":
            venue = po.snap.venue if po is not None else VenueId.ARCUS
            self._report(venue, ts, ExchangeEvent(EventKind.CANCEL_REJECTED, venue, coid, ts, reason="unknown order"),
                         coid)
            return
        if po.state == "done":
            self.cancels_lost_race += 1
            self.cancel_race_lost_by_venue[po.snap.venue] += 1
            self._report(po.snap.venue, ts, ExchangeEvent(EventKind.CANCEL_REJECTED, po.snap.venue, coid, ts,
                                                          reason=f"order already {po.final.value if po.final else 'done'}"),
                         coid)
            return
        self._done(po, ts, OrderStatus.CANCELED, "canceled by user", EventKind.CANCELED)

    # ------------------------------------------------------------------ matching helpers
    def _fill(self, po: _PaperOrder, qty: Decimal, price: Decimal, liquidity: str, ts: int) -> None:
        if qty <= ZERO:
            return
        r, v = po.snap.request, po.snap.venue
        tier = self.registry.fee_tier(v, r.canonical_symbol)
        bps = tier.maker_bps if liquidity == "maker" else tier.taker_bps
        self._trade_n += 1
        f = FillReport(v, f"{v.value[:2]}-t{self._trade_n}", po.snap.client_order_id, qty, price,
                       qty * price * bps / BPS, liquidity, ts)
        po.filled += qty
        po.fills.append(f)
        if po.cancel_sent_ms is not None and liquidity == "maker":
            self.fills_in_cancel_window_by_venue[v] += 1
        self.all_fills.append(f)
        self._report(v, ts, ExchangeEvent(EventKind.FILL, v, po.snap.client_order_id, ts, fill=f), po.snap.client_order_id)
        if po.remaining == ZERO and po.state == "resting":
            self._done(po, ts, OrderStatus.FILLED, "filled", None)

    def _done(self, po: _PaperOrder, ts: int, status: OrderStatus, reason: str, kind: EventKind | None) -> None:
        po.state, po.final, po.reason = "done", status, reason
        if kind is not None:
            self._report(po.snap.venue, ts, ExchangeEvent(kind, po.snap.venue, po.snap.client_order_id, ts, reason=reason),
                         po.snap.client_order_id)

    def _check_resting(self, now: int) -> None:
        for po in list(self._orders.values()):
            if po.state != "resting":
                continue
            r = po.snap.request
            if r.expiry_ms and po.snap.venue is VenueId.LIGHTER and now >= r.expiry_ms:
                self._done(po, now, OrderStatus.EXPIRED, "orderExpiry passed", EventKind.EXPIRED)
                continue
            book = self.book_fn(po.snap.venue, r.canonical_symbol)
            key = _book_key(book)
            if book is None or key == po.last_book_key:
                continue
            po.last_book_key = key
            if _crosses(book, r.side, r.price):
                avail = sum((q for _p, q in _walk(book, r.side, r.price)), ZERO)
                self._fill(po, min(avail, po.remaining), r.price, "maker", now)

    # ------------------------------------------------------------------ introspection
    def resting(self) -> list[str]:
        return [c for c, p in self._orders.items() if p.state == "resting"]

    def venue_order(self, client_order_id: str) -> _PaperOrder | None:
        return self._orders.get(client_order_id)


def _decimals_of(step: Decimal) -> int:
    exp = step.normalize().as_tuple().exponent
    assert isinstance(exp, int)
    return max(0, -exp)


def _book_key(book: BookView | None) -> tuple | None:
    """Book CONTENT version (levels, not timestamps): a re-proof / heartbeat of an unchanged book is not new liquidity,
    so a resting order is not filled again by the same visible depth."""
    return None if book is None else (book.seq, book.bids[:20], book.asks[:20])


def _crosses(book: BookView, side: Side, limit: Decimal) -> bool:
    if side is Side.BUY:
        return book.best_ask is not None and book.best_ask <= limit
    return book.best_bid is not None and book.best_bid >= limit


def _walk(book: BookView | None, side: Side, limit: Decimal) -> list[tuple[Decimal, Decimal]]:
    if book is None:
        return []
    if side is Side.BUY:
        return [(lv.price, lv.size) for lv in book.asks if lv.price <= limit]
    return [(lv.price, lv.size) for lv in book.bids if lv.price >= limit]


__all__ = ["ARCUS_MIN_GTT_AHEAD_MS", "LIGHTER_MAX_EXPIRY_AHEAD_MS", "LIGHTER_MIN_EXPIRY_AHEAD_MS", "PaperExchange",
           "PaperVenueRules", "default_rules"]
