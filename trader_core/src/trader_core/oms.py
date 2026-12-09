"""Single-writer order management system (PURE state machine; persistence through an injected :class:`OmsStore`).

No network, no keys, no transaction capability: the OMS talks to an abstract :class:`ExchangeGateway`. In Sprint 4B
the ONLY implementation in this package is ``paper_exchange.PaperExchange`` (static guard).

Order states (``OrderStatus``) — 10 PERSISTED states + 1 transient in-memory pre-state:

  PENDING_RESERVE      in memory only, while the write-ahead RESERVED row is being committed (never on disk: if the
                       commit fails the record is rolled back and the order never existed)
  RESERVED             write-ahead row durable (client_order_id + Lighter client_order_index allocated); not sent yet
  SUBMITTING           durable BEFORE the request leaves (Lighter nonce allocated in the same transaction); sent
  ACKED                venue accepted the request (Arcus 202/200, HL response, Lighter tx accepted)
  PARTIALLY_FILLED     0 < filled < qty, still working
  FILLED               filled == qty                                                     (terminal)
  CANCELING            cancel requested (Lighter: cancel speed bump window — fills may still arrive)
  CANCELED             venue cancelled the rest (IOC remainder / user cancel / post-only cross)   (terminal)
  REJECTED             venue rejected it, or reconciliation proved it never reached the venue    (terminal)
  EXPIRED              venue expired it (GTT / orderExpiry passed)                                (terminal)
  UNKNOWN_RECONCILING  outcome unknown (ack / cancel timeout, lost connection, crash recovery of SUBMITTING):
                       NEVER re-sent blindly — the OMS queries the venue first (``reconcile``) and decides; "not
                       found" is only accepted after ``not_found_grace_ms`` since sending (the request may still
                       be in flight), and for Lighter only while the venue ``nextNonce`` shows our nonce unconsumed

Legal transitions (``LEGAL_TRANSITIONS``; anything else raises :class:`IllegalTransition`)::

  PENDING_RESERVE     -> RESERVED
  RESERVED            -> SUBMITTING | CANCELED (abandoned before sending)
  SUBMITTING          -> ACKED | PARTIALLY_FILLED | FILLED | CANCELED | REJECTED | EXPIRED | UNKNOWN_RECONCILING
  ACKED               -> PARTIALLY_FILLED | FILLED | CANCELING | CANCELED | REJECTED | EXPIRED | UNKNOWN_RECONCILING
  PARTIALLY_FILLED    -> PARTIALLY_FILLED | FILLED | CANCELING | CANCELED | EXPIRED | UNKNOWN_RECONCILING
  CANCELING           -> CANCELING (fill inside the cancel window) | FILLED (cancel lost the race) | CANCELED |
                         EXPIRED | UNKNOWN_RECONCILING
  UNKNOWN_RECONCILING -> ACKED | PARTIALLY_FILLED | FILLED | CANCELING | CANCELED | REJECTED | EXPIRED
  FILLED / CANCELED / REJECTED / EXPIRED -> (terminal, nothing)

(SUBMITTING -> FILLED etc. exist because venues report asynchronously: an IOC fill report can overtake the ack.
ACKED -> REJECTED exists because a Lighter tx accepted by the API server can still be rejected by the sequencer.)

Write-ahead + rollback: ``reserve`` builds the record in PENDING_RESERVE, allocates ids, and commits RESERVED + the
allocator cursors in ONE store transaction; ``submit`` commits SUBMITTING (+ the Lighter nonce cursor) in one
transaction BEFORE calling the gateway. Any store failure -> the transaction is rolled back, the in-memory record /
cursors are restored and the call returns a failure: NOTHING is sent.

Ids:
* ``client_order_id`` is DETERMINISTIC: sha256(intent_id | role | leg | attempt | venue) -> Arcus ``clientId``
  "tc" + 32 hex (≤ 36 chars, place-order schema ``clientId maxLength 36``), Hyperliquid ``cloid`` "0x" + 32 hex
  (128-bit hex, exchange-endpoint docs), Lighter internal key "lt" + 32 hex. Re-reserving the same request returns
  the existing order (idempotent, never a second order).
* Lighter ``client_order_index``: strictly increasing persisted cursor, 1 ≤ index ≤ 2^48 − 1 (Lighter integration
  guide, "Order parameters" table: "uint48, ≤ 2^48−1, unique across all markets"; 0 = front-end orders, never used).
* Lighter ``nonce``: per API key, ``new = previous + 1`` (core-concepts docs), allocated at SUBMITTING (create) and at
  CANCELING (a Lighter cancel is a transaction too) and persisted before the request leaves. It is never re-used
  automatically; :meth:`NonceAllocator.rewind_to` (venue ``nextNonce`` after a rejection that did NOT consume the
  nonce) is refused while any transaction with a nonce ≥ the target is still in flight / unknown.

Idempotent fills: a fill is applied iff ``(venue, trade_id)`` is new (store UNIQUE key, inserted in the same
transaction as the order update); replays never add ``filled_qty`` or position twice.

Recovery: :meth:`OrderManager.recover_from_store` rebuilds every order, the fill keys, the positions (re-derived
from the fills table), the coordinator groups and both allocator cursors; orders that were SUBMITTING / CANCELING at
the crash become UNKNOWN_RECONCILING (we cannot know whether the request left the box) and must be reconciled.

Single writer: one ``OrderManager`` owns one store; every mutating call asserts it runs on the owner thread, and the
SQLite store opens its connection with ``check_same_thread=True``. Concurrency is by message passing to that owner
(the coordinator loop), never by sharing the store.
"""
from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Callable, Mapping, Protocol, Sequence

from trader_core.clock import Clock
from trader_core.dec import ZERO, require_decimal
from trader_core.models import RiskDecision, Side, VenueId
from trader_core.positions import PositionBook

LIGHTER_MAX_CLIENT_ORDER_INDEX = 2 ** 48 - 1          # Lighter "Order parameters" table: uint48, ≤ 2^48−1
LIGHTER_MAX_NONCE = 2 ** 48 - 1                       # core-concepts docs: absolute nonce cap 2^48 − 1
# Arcus goodTilTime must be "at least one month ahead" (place-order docs). TODO: VERIFY_FROM_DOCS exact month length
ARCUS_MIN_GTT_AHEAD_MS = 30 * 86_400_000
CURSOR_LIGHTER_COI = "lighter.client_order_index"
CURSOR_LIGHTER_NONCE = "lighter.nonce"                # last USED nonce (next = +1)


class OrderStatus(StrEnum):
    PENDING_RESERVE = "PENDING_RESERVE"
    RESERVED = "RESERVED"
    SUBMITTING = "SUBMITTING"
    ACKED = "ACKED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELING = "CANCELING"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    UNKNOWN_RECONCILING = "UNKNOWN_RECONCILING"


S = OrderStatus
TERMINAL: frozenset[OrderStatus] = frozenset({S.FILLED, S.CANCELED, S.REJECTED, S.EXPIRED})
PERSISTED_STATES: frozenset[OrderStatus] = frozenset(OrderStatus) - {S.PENDING_RESERVE}
LEGAL_TRANSITIONS: Mapping[OrderStatus, frozenset[OrderStatus]] = MappingProxyType({
    S.PENDING_RESERVE: frozenset({S.RESERVED}),
    S.RESERVED: frozenset({S.SUBMITTING, S.CANCELED}),
    S.SUBMITTING: frozenset({S.ACKED, S.PARTIALLY_FILLED, S.FILLED, S.CANCELED, S.REJECTED, S.EXPIRED,
                             S.UNKNOWN_RECONCILING}),
    S.ACKED: frozenset({S.PARTIALLY_FILLED, S.FILLED, S.CANCELING, S.CANCELED, S.REJECTED, S.EXPIRED,
                        S.UNKNOWN_RECONCILING}),
    S.PARTIALLY_FILLED: frozenset({S.PARTIALLY_FILLED, S.FILLED, S.CANCELING, S.CANCELED, S.EXPIRED,
                                   S.UNKNOWN_RECONCILING}),
    S.CANCELING: frozenset({S.CANCELING, S.FILLED, S.CANCELED, S.EXPIRED, S.UNKNOWN_RECONCILING}),
    S.UNKNOWN_RECONCILING: frozenset({S.ACKED, S.PARTIALLY_FILLED, S.FILLED, S.CANCELING, S.CANCELED, S.REJECTED,
                                      S.EXPIRED}),
    S.FILLED: frozenset(), S.CANCELED: frozenset(), S.REJECTED: frozenset(), S.EXPIRED: frozenset(),
})


class IllegalTransition(RuntimeError):
    pass


class RiskNotApproved(RuntimeError):
    """Raised when anything tries to put an order into the OMS without an approved, fresh, matching RiskDecision."""


class PersistError(RuntimeError):
    """Store failure; the store has rolled the transaction back."""


class SingleWriterViolation(RuntimeError):
    pass


class OrderType(StrEnum):
    LIMIT = "LIMIT"
    MARKET = "MARKET"


class TimeInForce(StrEnum):
    """Venue-neutral TIF. Venue mapping (docs): Arcus GTT / IOC / FOK / ALO (POST_ONLY); Hyperliquid Gtc / Ioc / Alo
    (NO FOK); Lighter timeInForce 0 IOC / 1 GTT / 2 post-only (NO FOK)."""
    GTT = "GTT"
    IOC = "IOC"
    FOK = "FOK"
    POST_ONLY = "POST_ONLY"


class LegRole(StrEnum):
    PRIMARY = "PRIMARY"          # first leg (maker leg in maker/taker, either leg in dual IOC)
    HEDGE = "HEDGE"              # taker hedge of confirmed primary fills
    REPAIR = "REPAIR"            # dual-IOC imbalance top-up on the lagging venue
    EMERGENCY = "EMERGENCY"      # reduce-only flatten of an unhedged remainder
    CLOSE = "CLOSE"              # reduce-only unwind of a hedged pair


@dataclass(frozen=True)
class OrderRequest:
    intent_id: str               # TradeIntent / group intent this order belongs to
    group_id: str
    role: LegRole
    leg: int                     # 0 / 1 within the group (+ n for repairs / hedges)
    attempt: int
    venue: VenueId
    canonical_symbol: str
    native_symbol: str
    side: Side
    qty: Decimal
    price: Decimal               # limit price; for MARKET / IOC the WORST acceptable price (protective bound)
    order_type: OrderType
    tif: TimeInForce
    risk_ref: str                # RiskDecision.intent_id that approved this order
    reduce_only: bool = False
    expiry_ms: int = 0           # Lighter orderExpiry semantics: 0 for IOC / MARKET; GTT / post-only: future ms

    def __post_init__(self) -> None:
        require_decimal("OrderRequest.qty", self.qty, positive=True)
        require_decimal("OrderRequest.price", self.price, positive=True)
        if not isinstance(self.expiry_ms, int) or isinstance(self.expiry_ms, bool) or self.expiry_ms < 0:
            raise ValueError("expiry_ms must be a non-negative int")


def make_client_order_id(req: OrderRequest) -> str:
    h = hashlib.sha256(f"{req.intent_id}|{req.role.value}|{req.leg}|{req.attempt}|{req.venue.value}".encode()).hexdigest()
    prefix = {VenueId.ARCUS: "tc", VenueId.HYPERLIQUID: "0x", VenueId.LIGHTER: "lt"}[req.venue]
    return prefix + h[:32]


@dataclass(frozen=True)
class OrderSnapshot:
    client_order_id: str
    request: OrderRequest
    status: OrderStatus
    filled_qty: Decimal
    filled_notional: Decimal
    fees_usd: Decimal
    created_ms: int
    updated_ms: int
    submitted_ms: int | None = None
    client_order_index: int | None = None        # Lighter only
    nonce: int | None = None                     # Lighter create nonce
    cancel_nonce: int | None = None              # Lighter cancel nonce
    exchange_order_id: str | None = None
    reason: str = ""

    @property
    def venue(self) -> VenueId:
        return self.request.venue

    @property
    def remaining_qty(self) -> Decimal:
        return self.request.qty - self.filled_qty

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL

    @property
    def avg_fill_price(self) -> Decimal | None:
        return None if self.filled_qty == ZERO else self.filled_notional / self.filled_qty

    @property
    def open_qty(self) -> Decimal:
        """Quantity that may still fill (0 once terminal)."""
        return ZERO if self.terminal else self.remaining_qty


@dataclass(frozen=True)
class FillReport:
    venue: VenueId
    trade_id: str
    client_order_id: str
    qty: Decimal
    price: Decimal
    fee_usd: Decimal
    liquidity: str               # "maker" / "taker"
    ts_ms: int

    def __post_init__(self) -> None:
        require_decimal("FillReport.qty", self.qty, positive=True)
        require_decimal("FillReport.price", self.price, positive=True)
        require_decimal("FillReport.fee_usd", self.fee_usd)


class EventKind(StrEnum):
    ACK = "ACK"
    REJECT = "REJECT"
    FILL = "FILL"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"
    CANCEL_REJECTED = "CANCEL_REJECTED"          # e.g. order already filled when the (bumped) cancel executed


@dataclass(frozen=True)
class ExchangeEvent:
    kind: EventKind
    venue: VenueId
    client_order_id: str
    ts_ms: int
    fill: FillReport | None = None
    exchange_order_id: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class VenueOrderState:
    """Answer of a status query (Lighter: tx / order lookup + ``nextNonce``; Arcus: order status; HL: orderStatus)."""
    client_order_id: str
    status: OrderStatus          # venue-side view mapped to OMS states (ACKED = resting / working)
    filled_qty: Decimal
    fills: tuple[FillReport, ...]
    exchange_order_id: str | None = None
    reason: str = ""
    avg_fill_price: Decimal | None = None


@dataclass(frozen=True)
class QueryResult:
    found: VenueOrderState | None
    next_nonce: int | None = None                # Lighter only: venue nextNonce for the API key


class ExchangeGateway(Protocol):
    """Abstract venue access used by the OMS. Results are ASYNCHRONOUS: ``submit`` / ``cancel`` return nothing and
    every outcome arrives later as :class:`ExchangeEvent` from :meth:`poll` (Lighter's tx submission is accepted
    first and executed after the speed bump; Arcus place-order answers 202 Accepted; fills come by stream)."""

    def submit(self, order: OrderSnapshot) -> None: ...

    def cancel(self, order: OrderSnapshot) -> None: ...

    def query(self, venue: VenueId, client_order_id: str) -> QueryResult: ...

    def poll(self, now_ms: int) -> list[ExchangeEvent]: ...


# ---------------------------------------------------------------------------------------------- persistence API
@dataclass(frozen=True)
class GroupRecord:
    """Coordinator pair group (persisted so recovery can recompute hedge needs without re-hedging)."""
    group_id: str
    intent_id: str
    canonical_symbol: str
    flow: str                    # "DUAL_IOC" / "MAKER_TAKER"
    buy_venue: VenueId
    sell_venue: VenueId
    primary_venue: VenueId | None
    hedge_venue: VenueId | None
    target_qty: Decimal
    status: str
    created_ms: int
    updated_ms: int
    detail: str = ""


@dataclass(frozen=True)
class StoredState:
    orders: tuple[OrderSnapshot, ...]
    fills: tuple[FillReport, ...]
    cursors: Mapping[str, int]
    groups: tuple[GroupRecord, ...]


class OmsStore(Protocol):
    def load(self) -> StoredState: ...

    def commit(self, *, orders: Sequence[OrderSnapshot] = (), cursors: Mapping[str, int] | None = None,
               events: Sequence[tuple[str, int, str, str, str]] = (), groups: Sequence[GroupRecord] = ()) -> None:
        """Atomically persist; raise :class:`PersistError` after rolling back on any failure."""

    def commit_fill(self, fill: FillReport, order: OrderSnapshot,
                    events: Sequence[tuple[str, int, str, str, str]] = ()) -> bool:
        """Atomically insert the fill (UNIQUE (venue, trade_id)) and the updated order. Returns False — and writes
        NOTHING — when the fill key already exists (duplicate report)."""


class MemoryOmsStore:
    """In-memory store with the same transactional contract (unit tests / fault injection)."""

    def __init__(self) -> None:
        self.orders: dict[str, OrderSnapshot] = {}
        self.fills: dict[tuple[str, str], FillReport] = {}
        self.cursors: dict[str, int] = {}
        self.groups: dict[str, GroupRecord] = {}
        self.events: list[tuple[str, int, str, str, str]] = []
        self.fail_next: int = 0                    # fault injection: number of upcoming commits that fail

    def load(self) -> StoredState:
        return StoredState(tuple(self.orders.values()), tuple(self.fills.values()), MappingProxyType(dict(self.cursors)),
                           tuple(self.groups.values()))

    def _maybe_fail(self) -> None:
        if self.fail_next > 0:
            self.fail_next -= 1
            raise PersistError("injected store failure (rolled back)")

    def commit(self, *, orders: Sequence[OrderSnapshot] = (), cursors: Mapping[str, int] | None = None,
               events: Sequence[tuple[str, int, str, str, str]] = (), groups: Sequence[GroupRecord] = ()) -> None:
        self._maybe_fail()
        for o in orders:
            self.orders[o.client_order_id] = o
        self.cursors.update(cursors or {})
        self.events += list(events)
        for g in groups:
            self.groups[g.group_id] = g

    def commit_fill(self, fill: FillReport, order: OrderSnapshot,
                    events: Sequence[tuple[str, int, str, str, str]] = ()) -> bool:
        key = (fill.venue.value, fill.trade_id)
        if key in self.fills:
            return False
        self._maybe_fail()
        self.fills[key] = fill
        self.orders[order.client_order_id] = order
        self.events += list(events)
        return True


# ---------------------------------------------------------------------------------------------- allocators
class MonotonicAllocator:
    """Strictly increasing integer allocator with a hard cap; ``peek_next`` does NOT consume (the caller commits the
    new cursor in its write-ahead transaction, then calls :meth:`confirm`)."""

    def __init__(self, name: str, last: int, cap: int) -> None:
        if last < 0 or last > cap:
            raise ValueError(f"{name} cursor {last} outside [0, {cap}]")
        self.name, self.last, self.cap = name, last, cap

    def peek_next(self) -> int:
        nxt = self.last + 1
        if nxt > self.cap:
            raise OverflowError(f"{self.name} exhausted (cap {self.cap})")
        return nxt

    def confirm(self, value: int) -> None:
        if value <= self.last:
            raise ValueError(f"{self.name} must strictly increase ({value} <= {self.last})")
        self.last = value


class NonceAllocator(MonotonicAllocator):
    """Lighter per-API-key nonce: ``next = last_used + 1``. Never re-used automatically."""

    def __init__(self, last_used: int) -> None:
        super().__init__(CURSOR_LIGHTER_NONCE, last_used, LIGHTER_MAX_NONCE)

    def rewind_to(self, venue_next_nonce: int, in_flight_nonces: Sequence[int]) -> bool:
        """Accept the venue's ``nextNonce`` after a rejection that did NOT consume our nonce (docs: re-sign from the
        current ``nextNonce``). Refused (False) if any in-flight / unknown tx holds a nonce >= the target — re-using
        it could execute the same order twice."""
        if any(n >= venue_next_nonce for n in in_flight_nonces):
            return False
        self.last = venue_next_nonce - 1
        return True


# ---------------------------------------------------------------------------------------------- OMS
@dataclass(frozen=True)
class OmsConfig:
    ack_timeout_ms: int = 2_000          # SUBMITTING without any venue answer -> UNKNOWN_RECONCILING
    cancel_timeout_ms: int = 3_000       # CANCELING without a terminal answer -> UNKNOWN_RECONCILING
    max_decision_age_ms: int = 1_000     # a RiskDecision older than this cannot authorise an order
    not_found_grace_ms: int = 5_000      # "not found" only counts once the request had time to arrive anywhere
    lighter_nonce_start: int = 0         # last used nonce at first start (live: nextNonce − 1)
    lighter_coi_start: int = 0           # last used client_order_index at first start


@dataclass(frozen=True)
class OrderUpdate:
    """What changed (for the coordinator): new snapshot, and the fill if this update applied one."""
    order: OrderSnapshot
    previous: OrderStatus
    fill: FillReport | None = None
    duplicate_fill: bool = False
    note: str = ""


@dataclass(frozen=True)
class ReserveResult:
    ok: bool
    order: OrderSnapshot | None
    reason: str = ""
    existing: bool = False


class OrderManager:
    def __init__(self, store: OmsStore, clock: Clock, gateway: ExchangeGateway, config: OmsConfig | None = None,
                 positions: PositionBook | None = None, *, _recovering: bool = False) -> None:
        self.store, self.clock, self.gateway = store, clock, gateway
        self.config = config or OmsConfig()
        self.positions = positions or PositionBook()
        self._owner = threading.get_ident()
        self._orders: dict[str, OrderSnapshot] = {}
        self._fill_keys: set[tuple[str, str]] = set()
        self.groups: dict[str, GroupRecord] = {}
        self.listeners: list[Callable[[OrderUpdate], None]] = []
        self.submit_calls = 0
        self.anomalies: list[str] = []
        self.coi = MonotonicAllocator(CURSOR_LIGHTER_COI, self.config.lighter_coi_start, LIGHTER_MAX_CLIENT_ORDER_INDEX)
        self.nonce = NonceAllocator(self.config.lighter_nonce_start)
        if not _recovering:
            self._load(store.load(), fresh=True)

    # ------------------------------------------------------------------ recovery
    @classmethod
    def recover_from_store(cls, store: OmsStore, clock: Clock, gateway: ExchangeGateway,
                           config: OmsConfig | None = None) -> OrderManager:
        """Crash restart: rebuild orders, fill keys, positions (from fills), groups and both Lighter cursors.
        SUBMITTING / CANCELING orders become UNKNOWN_RECONCILING (persisted) and must be reconciled."""
        oms = cls(store, clock, gateway, config, _recovering=True)
        oms._load(store.load(), fresh=False)
        return oms

    def _load(self, st: StoredState, fresh: bool) -> None:
        self._orders = {o.client_order_id: o for o in st.orders}
        self.groups = {g.group_id: g for g in st.groups}
        self._fill_keys = {(f.venue.value, f.trade_id) for f in st.fills}
        self.coi = MonotonicAllocator(CURSOR_LIGHTER_COI, st.cursors.get(CURSOR_LIGHTER_COI, self.config.lighter_coi_start),
                                      LIGHTER_MAX_CLIENT_ORDER_INDEX)
        self.nonce = NonceAllocator(st.cursors.get(CURSOR_LIGHTER_NONCE, self.config.lighter_nonce_start))
        self.positions = PositionBook()
        for f in sorted(st.fills, key=lambda f: (f.ts_ms, f.venue.value, f.trade_id)):
            o = self._orders.get(f.client_order_id)
            if o is None:
                self.anomalies.append(f"fill {f.trade_id} for unknown order {f.client_order_id}")
                continue
            self.positions.apply_fill(f.venue, o.request.canonical_symbol, o.request.side, f.qty, f.price, f.fee_usd)
        if fresh:
            return
        now = self.clock.now_ms()
        moved = []
        for o in self._orders.values():
            if o.status in (S.SUBMITTING, S.CANCELING):
                moved.append(replace(o, status=S.UNKNOWN_RECONCILING, updated_ms=now,
                                     reason=f"recovered from {o.status.value}"))
            elif o.status is S.PENDING_RESERVE:            # cannot exist on disk; defensive
                self.anomalies.append(f"{o.client_order_id} persisted in PENDING_RESERVE")
        if moved:
            self.store.commit(orders=moved, events=[(o.client_order_id, now, "RECOVER", o.status.value, o.reason)
                                                    for o in moved])
            for o in moved:
                self._orders[o.client_order_id] = o

    # ------------------------------------------------------------------ guards / helpers
    def _writer(self) -> None:
        if threading.get_ident() != self._owner:
            raise SingleWriterViolation("OrderManager mutated from a non-owner thread (single-writer design)")

    @staticmethod
    def check_transition(src: OrderStatus, dst: OrderStatus) -> None:
        if dst not in LEGAL_TRANSITIONS[src]:
            raise IllegalTransition(f"{src.value} -> {dst.value}")

    def _notify(self, upd: OrderUpdate) -> None:
        for cb in list(self.listeners):
            cb(upd)

    def get(self, client_order_id: str) -> OrderSnapshot | None:
        return self._orders.get(client_order_id)

    def orders(self) -> tuple[OrderSnapshot, ...]:
        return tuple(self._orders.values())

    def open_orders(self) -> tuple[OrderSnapshot, ...]:
        return tuple(o for o in self._orders.values() if not o.terminal)

    def orders_for_group(self, group_id: str) -> tuple[OrderSnapshot, ...]:
        return tuple(o for o in self._orders.values() if o.request.group_id == group_id)

    def in_flight_nonces(self) -> list[int]:
        out = []
        for o in self._orders.values():
            if o.status in (S.SUBMITTING, S.UNKNOWN_RECONCILING) and o.nonce is not None:
                out.append(o.nonce)
            if o.status in (S.CANCELING, S.UNKNOWN_RECONCILING) and o.cancel_nonce is not None:
                out.append(o.cancel_nonce)
        return out

    def persist_group(self, group: GroupRecord) -> None:
        self._writer()
        self.store.commit(groups=[group])
        self.groups[group.group_id] = group

    # ------------------------------------------------------------------ reserve (write-ahead)
    def reserve(self, req: OrderRequest, decision: RiskDecision) -> ReserveResult:
        self._writer()
        now = self.clock.now_ms()
        if not isinstance(decision, RiskDecision) or not decision.approved:
            raise RiskNotApproved(f"{req.intent_id}: no approved RiskDecision")
        if decision.intent_id != req.risk_ref:
            raise RiskNotApproved(f"decision {decision.intent_id!r} does not cover risk_ref {req.risk_ref!r}")
        if now - decision.ts_ms > self.config.max_decision_age_ms or decision.ts_ms > now:
            raise RiskNotApproved(f"decision {decision.intent_id!r} age {now - decision.ts_ms} ms not fresh")
        coid = make_client_order_id(req)
        if coid in self._orders:
            return ReserveResult(True, self._orders[coid], "already reserved (idempotent)", existing=True)
        rec = OrderSnapshot(coid, req, S.PENDING_RESERVE, ZERO, ZERO, ZERO, now, now)
        cursors: dict[str, int] = {}
        if req.venue is VenueId.LIGHTER:
            try:
                idx = self.coi.peek_next()
            except OverflowError as exc:
                return ReserveResult(False, None, f"refused: {exc}")
            rec = replace(rec, client_order_index=idx)
            cursors[CURSOR_LIGHTER_COI] = idx
        self.check_transition(rec.status, S.RESERVED)
        durable = replace(rec, status=S.RESERVED)
        try:
            self.store.commit(orders=[durable], cursors=cursors,
                              events=[(coid, now, S.PENDING_RESERVE.value, S.RESERVED.value, req.role.value)])
        except PersistError as exc:
            # explicit rollback: the store rolled back its transaction; nothing in memory changed, cursor untouched
            return ReserveResult(False, None, f"persist_failed (rolled back, NOT sent): {exc}")
        if rec.client_order_index is not None:
            self.coi.confirm(rec.client_order_index)
        self._orders[coid] = durable
        return ReserveResult(True, durable)

    # ------------------------------------------------------------------ submit
    def submit(self, client_order_id: str) -> bool:
        self._writer()
        o = self._orders[client_order_id]
        if o.status is not S.RESERVED:
            raise IllegalTransition(f"submit needs RESERVED, order is {o.status.value}")
        now = self.clock.now_ms()
        cursors: dict[str, int] = {}
        nxt = replace(o, status=S.SUBMITTING, updated_ms=now, submitted_ms=now)
        if o.venue is VenueId.LIGHTER:
            n = self.nonce.peek_next()
            nxt = replace(nxt, nonce=n)
            cursors[CURSOR_LIGHTER_NONCE] = n
        self.check_transition(o.status, nxt.status)
        try:
            self.store.commit(orders=[nxt], cursors=cursors,
                              events=[(o.client_order_id, now, o.status.value, nxt.status.value, "")])
        except PersistError as exc:
            self.anomalies.append(f"{client_order_id}: SUBMITTING not durable ({exc}); not sent")
            return False
        if nxt.nonce is not None:
            self.nonce.confirm(nxt.nonce)
        self._orders[client_order_id] = nxt
        self.submit_calls += 1
        self.gateway.submit(nxt)
        return True

    def abandon(self, client_order_id: str, reason: str) -> OrderSnapshot:
        """RESERVED but never sent (e.g. kill switch between reserve and submit) -> CANCELED."""
        o = self._orders[client_order_id]
        return self._transition(o, S.CANCELED, reason)

    # ------------------------------------------------------------------ cancel
    def request_cancel(self, client_order_id: str, reason: str = "") -> bool:
        self._writer()
        o = self._orders[client_order_id]
        if o.status not in (S.ACKED, S.PARTIALLY_FILLED):
            return False
        now = self.clock.now_ms()
        nxt = replace(o, status=S.CANCELING, updated_ms=now, reason=reason)
        cursors: dict[str, int] = {}
        if o.venue is VenueId.LIGHTER:                        # a Lighter cancel is its own tx with its own nonce
            n = self.nonce.peek_next()
            nxt = replace(nxt, cancel_nonce=n)
            cursors[CURSOR_LIGHTER_NONCE] = n
        try:
            self.store.commit(orders=[nxt], cursors=cursors,
                              events=[(o.client_order_id, now, o.status.value, S.CANCELING.value, reason)])
        except PersistError as exc:
            self.anomalies.append(f"{client_order_id}: CANCELING not durable ({exc}); cancel not sent")
            return False
        if nxt.cancel_nonce is not None:
            self.nonce.confirm(nxt.cancel_nonce)
        self._orders[client_order_id] = nxt
        self._notify(OrderUpdate(nxt, o.status))
        self.gateway.cancel(nxt)
        return True

    # ------------------------------------------------------------------ transitions
    def _transition(self, o: OrderSnapshot, dst: OrderStatus, reason: str = "", **changes: Any) -> OrderSnapshot:
        self._writer()
        self.check_transition(o.status, dst)
        now = self.clock.now_ms()
        nxt = replace(o, status=dst, updated_ms=now, reason=reason or o.reason, **changes)
        self.store.commit(orders=[nxt], events=[(o.client_order_id, now, o.status.value, dst.value, reason)])
        self._orders[o.client_order_id] = nxt
        self._notify(OrderUpdate(nxt, o.status))
        return nxt

    def _status_after_fill(self, o: OrderSnapshot, filled: Decimal) -> OrderStatus:
        if filled == o.request.qty:
            return S.FILLED
        if o.status in (S.CANCELING, S.UNKNOWN_RECONCILING):
            return S.CANCELING if o.status is S.CANCELING else S.PARTIALLY_FILLED
        return S.PARTIALLY_FILLED

    def apply_fill(self, fill: FillReport) -> OrderUpdate | None:
        """Idempotent fill accounting (dedupe on (venue, trade_id); store + memory)."""
        self._writer()
        o = self._orders.get(fill.client_order_id)
        if o is None:
            self.anomalies.append(f"fill {fill.trade_id} for unknown order {fill.client_order_id}")
            return None
        key = (fill.venue.value, fill.trade_id)
        if key in self._fill_keys:
            return OrderUpdate(o, o.status, None, duplicate_fill=True, note="duplicate fill ignored")
        filled = o.filled_qty + fill.qty
        if filled > o.request.qty:
            self.anomalies.append(f"{o.client_order_id}: fill {fill.trade_id} overfills ({filled} > {o.request.qty})")
            raise IllegalTransition(f"overfill on {o.client_order_id}")
        if o.terminal:
            # a fill after a terminal state would be a venue / OMS inconsistency: account for reality, flag it
            self.anomalies.append(f"{o.client_order_id}: fill {fill.trade_id} after terminal {o.status.value}")
            dst = o.status
        else:
            dst = self._status_after_fill(o, filled)
            self.check_transition(o.status, dst)
        now = self.clock.now_ms()
        nxt = replace(o, status=dst, filled_qty=filled, filled_notional=o.filled_notional + fill.qty * fill.price,
                      fees_usd=o.fees_usd + fill.fee_usd, updated_ms=now)
        inserted = self.store.commit_fill(fill, nxt, events=[(o.client_order_id, now, o.status.value, dst.value,
                                                             f"fill {fill.trade_id} {fill.qty}@{fill.price}")])
        if not inserted:                                      # store already had it (e.g. after recovery)
            self._fill_keys.add(key)
            return OrderUpdate(o, o.status, None, duplicate_fill=True, note="duplicate fill (store)")
        self._fill_keys.add(key)
        self._orders[o.client_order_id] = nxt
        self.positions.apply_fill(fill.venue, o.request.canonical_symbol, o.request.side, fill.qty, fill.price,
                                  fill.fee_usd)
        upd = OrderUpdate(nxt, o.status, fill)
        self._notify(upd)
        return upd

    def on_event(self, ev: ExchangeEvent) -> OrderUpdate | None:
        self._writer()
        if ev.kind is EventKind.FILL:
            assert ev.fill is not None
            return self.apply_fill(ev.fill)
        o = self._orders.get(ev.client_order_id)
        if o is None:
            self.anomalies.append(f"{ev.kind.value} for unknown order {ev.client_order_id}")
            return None
        if o.terminal:
            return None                                        # late duplicate of a terminal answer: ignore
        prev = o.status
        if ev.kind is EventKind.ACK:
            if o.status in (S.SUBMITTING, S.UNKNOWN_RECONCILING):
                o = self._transition(o, S.ACKED, "ack", exchange_order_id=ev.exchange_order_id)
            elif ev.exchange_order_id and not o.exchange_order_id:      # ack after an early fill: keep the id only
                o = replace(o, exchange_order_id=ev.exchange_order_id)
                self.store.commit(orders=[o])
                self._orders[o.client_order_id] = o
            return OrderUpdate(o, prev)
        if ev.kind is EventKind.REJECT:
            return OrderUpdate(self._transition(o, S.REJECTED, ev.reason or "rejected"), prev)
        if ev.kind is EventKind.CANCELED:
            dst = S.FILLED if o.filled_qty == o.request.qty else S.CANCELED
            return OrderUpdate(self._transition(o, dst, ev.reason or "canceled"), prev)
        if ev.kind is EventKind.EXPIRED:
            return OrderUpdate(self._transition(o, S.EXPIRED, ev.reason or "expired"), prev)
        if ev.kind is EventKind.CANCEL_REJECTED:
            # cancel lost the race (already filled) or unknown at venue: the fills / terminal event decide; if the
            # order is not done yet, it is working again
            if o.status is S.CANCELING and o.filled_qty < o.request.qty:
                return OrderUpdate(self._transition(o, S.UNKNOWN_RECONCILING, f"cancel rejected: {ev.reason}"), prev)
            return OrderUpdate(o, prev, note=f"cancel rejected: {ev.reason}")
        raise ValueError(f"unknown event kind {ev.kind}")

    def pump(self) -> list[OrderUpdate]:
        """Drain the gateway's due events at the clock's now and apply them in order."""
        out = []
        for ev in self.gateway.poll(self.clock.now_ms()):
            u = self.on_event(ev)
            if u is not None:
                out.append(u)
        return out

    # ------------------------------------------------------------------ timeouts / reconciliation
    def check_timeouts(self) -> list[OrderSnapshot]:
        self._writer()
        now = self.clock.now_ms()
        moved = []
        for o in list(self._orders.values()):
            if o.status is S.SUBMITTING and now - (o.submitted_ms or o.updated_ms) > self.config.ack_timeout_ms:
                moved.append(self._transition(o, S.UNKNOWN_RECONCILING, "ack timeout"))
            elif o.status is S.CANCELING and now - o.updated_ms > self.config.cancel_timeout_ms:
                moved.append(self._transition(o, S.UNKNOWN_RECONCILING, "cancel timeout"))
        return moved

    def reconcile(self, client_order_id: str) -> OrderSnapshot:
        """Query FIRST, then decide. Never re-sends anything itself."""
        self._writer()
        o = self._orders[client_order_id]
        if o.status is not S.UNKNOWN_RECONCILING:
            return o
        q = self.gateway.query(o.venue, client_order_id)
        if q.found is None:
            sent = o.submitted_ms if o.submitted_ms is not None else o.updated_ms
            if self.clock.now_ms() - sent < self.config.not_found_grace_ms:
                return o                                   # may still be in flight: ask again later, never resend
            if o.venue is VenueId.LIGHTER and o.nonce is not None and q.next_nonce is not None \
                    and q.next_nonce > o.nonce:
                # nonce consumed but order unknown: cannot prove it never executed -> stay UNKNOWN (escalate)
                self.anomalies.append(f"{client_order_id}: not found but nonce {o.nonce} consumed")
                return o
            nxt = self._transition(o, S.REJECTED, "not found on venue after timeout (never reached it)")
            if o.venue is VenueId.LIGHTER and q.next_nonce is not None:
                self.nonce.rewind_to(q.next_nonce, [n for n in self.in_flight_nonces()])
                self.store.commit(cursors={CURSOR_LIGHTER_NONCE: self.nonce.last})
            return nxt
        vs = q.found
        for f in vs.fills:                                     # dedupe makes this safe to replay
            self.apply_fill(f)
        o = self._orders[client_order_id]
        if o.terminal:
            return o
        if vs.status in TERMINAL:
            if vs.status is S.FILLED and o.filled_qty != o.request.qty:
                # venue says FILLED but the fills we hold do not add up: never invent a status — stay UNKNOWN until
                # the missing fills arrive (escalated via anomalies)
                self.anomalies.append(f"{client_order_id}: venue FILLED but only {o.filled_qty}/{o.request.qty} known")
                return o
            dst = S.FILLED if o.filled_qty == o.request.qty else vs.status
            return self._transition(o, dst, f"reconciled: {vs.reason or vs.status.value}",
                                    exchange_order_id=vs.exchange_order_id or o.exchange_order_id)
        dst = S.PARTIALLY_FILLED if o.filled_qty > ZERO else S.ACKED
        return self._transition(o, dst, "reconciled: working", exchange_order_id=vs.exchange_order_id)


# Official lighter-go c2986f02 types/txtypes/constants.go (ms). Inclusive period window.
# SDK Validate() only checks NilOrderExpiry vs non-nil; the API/sequencer enforces the period
# (error 21711 AppErrInvalidOrderExpiry). WASM defaults orderExpiry==-1 to now+28 days.
LIGHTER_NIL_ORDER_EXPIRY = 0
LIGHTER_MIN_ORDER_EXPIRY_PERIOD_MS = 300_000                 # MinOrderExpiryPeriod: 5 minutes
LIGHTER_MAX_ORDER_EXPIRY_PERIOD_MS = 30 * 86_400_000         # MaxOrderExpiryPeriod: 30 days
LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS = 28 * 86_400_000        # official WASM default; coordinator/smoke cap


def lighter_order_expiry(tif: TimeInForce, now_ms: int, ahead_ms: int = 600_000) -> int:
    """Lighter ``orderExpiry``: 0 (``NilOrderExpiry``) for IOC / market; otherwise Unix-ms in the official
    inclusive window ``now + 5 min`` .. ``now + 30 days``. Default 10 minutes ahead."""
    if tif is TimeInForce.IOC:
        return LIGHTER_NIL_ORDER_EXPIRY
    if not LIGHTER_MIN_ORDER_EXPIRY_PERIOD_MS <= ahead_ms <= LIGHTER_MAX_ORDER_EXPIRY_PERIOD_MS:
        raise ValueError("Lighter orderExpiry must be 5 min .. 30 days ahead")
    return now_ms + ahead_ms


__all__ = ["ARCUS_MIN_GTT_AHEAD_MS", "CURSOR_LIGHTER_COI", "LIGHTER_MAX_ORDER_EXPIRY_PERIOD_MS", "LIGHTER_MIN_ORDER_EXPIRY_PERIOD_MS", "LIGHTER_NIL_ORDER_EXPIRY", "LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS", "CURSOR_LIGHTER_NONCE", "EventKind", "ExchangeEvent", "ExchangeGateway", "FillReport",
           "GroupRecord", "IllegalTransition", "LEGAL_TRANSITIONS", "LIGHTER_MAX_CLIENT_ORDER_INDEX", "LegRole",
           "MemoryOmsStore", "MonotonicAllocator", "NonceAllocator", "OmsConfig", "OmsStore", "OrderManager",
           "OrderRequest", "OrderSnapshot", "OrderStatus", "OrderType", "OrderUpdate", "PERSISTED_STATES",
           "PersistError", "QueryResult", "ReserveResult", "RiskNotApproved", "SingleWriterViolation", "StoredState",
           "TERMINAL", "TimeInForce", "VenueOrderState", "lighter_order_expiry", "make_client_order_id"]
