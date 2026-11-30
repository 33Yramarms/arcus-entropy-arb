"""Sprint 4B paper exchange: venue rules (TIF, price format, expiry, nonce, coi), async timing, matching. SIMULATED."""
from __future__ import annotations

from decimal import Decimal

import pytest

from conftest import A, H, L, T0, make_registry
from trader_core.clock import FakeClock
from trader_core.models import BookView, OrderLevel, Side, VenueId
from trader_core.oms import (EventKind, LegRole, OrderRequest, OrderSnapshot, OrderStatus, OrderType, TimeInForce,
                             make_client_order_id)
from trader_core.paper_exchange import ARCUS_MIN_GTT_AHEAD_MS, PaperExchange

D = Decimal
NATIVE = {A: "NVDA-USD", H: "io:NVDA", L: "NVDA"}


class Books:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.b: dict[tuple[VenueId, str], BookView] = {}
        self.n = 0
        for v in (A, H, L):
            self.set(v, [("999.9", "5"), ("999.8", "5")], [("1000.1", "1"), ("1000.2", "1"), ("1000.3", "1")])

    def set(self, v: VenueId, bids: list, asks: list) -> None:
        self.n += 1
        now = self.clock.now_ms()
        self.b[(v, "NVDA")] = BookView(v, "NVDA", NATIVE[v], tuple(OrderLevel(D(p), D(s)) for p, s in bids),
                                       tuple(OrderLevel(D(p), D(s)) for p, s in asks), self.n, None, now, now)

    def __call__(self, v: VenueId, s: str) -> BookView | None:
        return self.b.get((v, s))


class Env:
    def __init__(self, tier: str = "standard") -> None:
        self.clock = FakeClock(T0)
        self.books = Books(self.clock)
        self.ex = PaperExchange(self.clock, make_registry(tier), self.books)
        self.n = 0
        self.nonce = 0
        self.coi = 0

    def order(self, v: VenueId, side: Side, qty: str, px: str, tif: TimeInForce = TimeInForce.IOC, *,
              expiry: int | None = None, nonce: int | None = None, coi: int | None = None,
              otype: OrderType = OrderType.LIMIT) -> OrderSnapshot:
        self.n += 1
        now = self.clock.now_ms()
        if expiry is None:
            expiry = (now + ARCUS_MIN_GTT_AHEAD_MS + 86_400_000) if v is A else \
                (0 if tif is TimeInForce.IOC else now + 600_000) if v is L else 0
        r = OrderRequest(f"i{self.n}", f"g{self.n}", LegRole.PRIMARY, 0, 0, v, "NVDA", NATIVE[v], side, D(qty), D(px),
                         otype, tif, risk_ref=f"i{self.n}", expiry_ms=expiry)
        if v is L:
            self.nonce += 1
            self.coi += 1
        o = OrderSnapshot(make_client_order_id(r), r, OrderStatus.SUBMITTING, D(0), D(0), D(0), now, now, now,
                          client_order_index=(coi if coi is not None else self.coi) if v is L else None,
                          nonce=(nonce if nonce is not None else self.nonce) if v is L else None)
        self.ex.submit(o)
        return o

    def until(self, t: int) -> list:
        self.clock.set(T0 + t)
        return self.ex.poll(self.clock.now_ms())


def kinds(evs: list) -> list[tuple[str, str]]:
    return [(e.kind.value, e.reason) for e in evs]


# ------------------------------------------------------------------ TIF / type rules
@pytest.mark.parametrize("v", [H, L])
def test_fok_is_rejected_on_hl_and_lighter(v: VenueId) -> None:
    e = Env()
    e.order(v, Side.BUY, "0.5", "1000.1", TimeInForce.FOK)
    evs = e.until(5_000)
    assert [x.kind for x in evs] == [EventKind.REJECT] and "FOK" in evs[0].reason


def test_arcus_fok_all_or_nothing() -> None:
    e = Env()
    ok = e.order(A, Side.BUY, "2", "1000.2", TimeInForce.FOK)          # 2 available inside 1000.2
    bad = e.order(A, Side.BUY, "2.5", "1000.2", TimeInForce.FOK)
    evs = e.until(100)
    fills = [x for x in evs if x.kind is EventKind.FILL]
    assert {f.client_order_id for f in fills} == {ok.client_order_id}
    assert ("CANCELED", "FOK_FAILED") in kinds(evs) and e.ex.venue_order(bad.client_order_id).filled == 0


def test_hl_price_must_satisfy_5_significant_figures() -> None:
    e = Env()
    bad = e.order(H, Side.BUY, "0.5", "1000.11")
    good = e.order(H, Side.BUY, "0.5", "1000.1")
    evs = e.until(1_000)
    rej = [x for x in evs if x.kind is EventKind.REJECT]
    assert [x.client_order_id for x in rej] == [bad.client_order_id] and "invalid HL price" in rej[0].reason
    assert any(x.kind is EventKind.FILL and x.client_order_id == good.client_order_id for x in evs)


def test_tick_lot_min_notional_and_arcus_good_til_time() -> None:
    e = Env()
    e.order(A, Side.BUY, "0.5", "1000.105")                               # off tick (0.01)
    e.order(A, Side.BUY, "0.001", "1000.1")                               # 1 USD < min notional 5
    e.order(A, Side.BUY, "0.5", "1000.1", expiry=T0 + 86_400_000)        # goodTilTime only 1 day ahead
    reasons = [x.reason for x in e.until(100)]
    assert any(r.startswith("Tick: price") for r in reasons)
    assert any("min notional" in r for r in reasons)
    assert any("goodTilTime" in r for r in reasons)


# ------------------------------------------------------------------ Lighter specifics
def test_lighter_order_expiry_rules() -> None:
    e = Env()
    e.order(L, Side.BUY, "0.5", "1000.1", expiry=T0 + 600_000)           # IOC must carry 0
    e.order(L, Side.BUY, "0.5", "999", TimeInForce.POST_ONLY, expiry=T0 + 60_000)   # < 5 min ahead
    e.order(L, Side.BUY, "0.5", "999", TimeInForce.POST_ONLY)             # 10 min ahead: valid
    evs = e.until(1_000)
    assert sum("21711" in x.reason for x in evs if x.kind is EventKind.REJECT) == 2
    assert e.ex.lighter_expected_nonce == 4                               # sequencer rejects consume their nonce


def test_lighter_wrong_nonce_is_rejected_without_consuming() -> None:
    e = Env()
    e.order(L, Side.BUY, "0.5", "1000.1", nonce=7)
    evs = e.until(1_000)
    assert "21104" in evs[0].reason and e.ex.lighter_expected_nonce == 1
    e.nonce = 0
    e.order(L, Side.BUY, "0.5", "1000.1")
    assert [x.kind for x in e.until(2_000)][:2] == [EventKind.ACK, EventKind.FILL]
    assert e.ex.lighter_expected_nonce == 2


def test_lighter_duplicate_live_client_order_index_rejected() -> None:
    e = Env()
    e.order(L, Side.BUY, "0.5", "999", TimeInForce.POST_ONLY, coi=5)
    e.order(L, Side.BUY, "0.5", "998", TimeInForce.POST_ONLY, coi=5)
    e.order(L, Side.BUY, "0.5", "998", TimeInForce.POST_ONLY, coi=2 ** 48)
    reasons = [x.reason for x in e.until(1_000) if x.kind is EventKind.REJECT]
    assert any("21728" in r for r in reasons) and any("21727" in r for r in reasons)


@pytest.mark.parametrize("tier,fill_at", [("standard", 606), ("premium", 446)])
def test_lighter_async_ack_then_bumped_fill(tier: str, fill_at: int) -> None:
    """ACK = tx accepted after one round trip (306 ms); the taker executes after the tier bump and its fill arrives
    one-way later: 153 + bump + 153."""
    e = Env(tier)
    e.order(L, Side.BUY, "0.5", "1000.1")
    assert e.until(305) == []
    assert [x.kind for x in e.until(306)] == [EventKind.ACK]
    assert e.until(fill_at - 1) == []
    evs = e.until(fill_at)
    assert [x.kind for x in evs] == [EventKind.FILL] and evs[0].fill.liquidity == "taker"


def test_hl_ack_and_fill_arrive_together_after_round_trip() -> None:
    e = Env()
    e.order(H, Side.SELL, "0.5", "999.9")
    assert e.until(839) == []
    assert [x.kind for x in e.until(840)] == [EventKind.ACK, EventKind.FILL]


def test_lighter_per_key_fifo() -> None:
    e = Env("standard")
    e.order(L, Side.BUY, "0.5", "1000.1")                                  # taker: executes at 153 + 300 = 453
    e.clock.set(T0 + 1)
    po = e.order(L, Side.BUY, "0.5", "999", TimeInForce.POST_ONLY)        # arrives 154, maker bump 0 -> FIFO 453
    e.until(452)
    assert e.ex.venue_order(po.client_order_id).state == "pending"
    e.until(453)
    assert e.ex.venue_order(po.client_order_id).state == "resting"


# ------------------------------------------------------------------ matching
def test_ioc_partial_then_remainder_canceled() -> None:
    e = Env()
    o = e.order(A, Side.BUY, "2.5", "1000.2")                             # only 2 inside the limit
    evs = e.until(100)
    fills = [x.fill for x in evs if x.kind is EventKind.FILL]
    assert [f.qty for f in fills] == [D(1), D(1)] and [f.price for f in fills] == [D("1000.1"), D("1000.2")]
    assert ("CANCELED", "IOC remainder canceled") in kinds(evs)
    assert e.ex.venue_order(o.client_order_id).filled == D(2)


def test_post_only_cross_arcus_rejects_others_cancel() -> None:
    e = Env()
    e.order(A, Side.BUY, "0.5", "1000.1", TimeInForce.POST_ONLY)
    e.order(L, Side.BUY, "0.5", "1000.1", TimeInForce.POST_ONLY)
    evs = e.until(1_000)
    assert ("REJECT", "POST_ONLY_WOULD_CROSS") in kinds(evs)
    assert ("CANCELED", "post-only would cross") in kinds(evs)


def test_resting_order_fills_as_maker_once_per_book_content() -> None:
    e = Env()
    o = e.order(A, Side.BUY, "3", "1000", TimeInForce.POST_ONLY)
    e.until(50)
    assert e.ex.venue_order(o.client_order_id).state == "resting"
    e.books.set(A, [("999.9", "5")], [("1000", "1"), ("1000.1", "1")])   # ask trades down to our bid
    assert e.until(60) == []                                               # fill produced at 60 ...
    evs = e.until(70)                                                      # ... reaches the client 10 ms later
    fills = [x.fill for x in evs if x.kind is EventKind.FILL]
    assert [(f.qty, f.price, f.liquidity) for f in fills] == [(D(1), D(1000), "maker")]
    assert fills[0].fee_usd == D(0)                                        # Arcus equity maker fee 0
    e.until(500)                                                           # same content: no second fill
    assert e.ex.venue_order(o.client_order_id).filled == D(1)


def test_cancel_lost_race_reports_cancel_rejected() -> None:
    e = Env("standard")
    o = e.order(L, Side.BUY, "0.5", "999", TimeInForce.POST_ONLY)
    evs = e.until(400)
    assert EventKind.ACK in [x.kind for x in evs]
    e.ex.force_fill(o.client_order_id, D("0.5"))
    snap = OrderSnapshot(o.client_order_id, o.request, OrderStatus.CANCELING, D(0), D(0), D(0), T0, T0, T0,
                         client_order_index=o.client_order_index, nonce=o.nonce, cancel_nonce=2)
    e.ex.cancel(snap)
    evs = e.until(2_000)
    assert ("CANCEL_REJECTED", "order already FILLED") in kinds(evs) and e.ex.cancels_lost_race == 1
