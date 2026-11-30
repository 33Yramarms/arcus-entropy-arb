"""(1) FakeClock-driven staleness / timeout decisions."""
from __future__ import annotations

import pytest

from conftest import A, H, L, T0, World, arcus_hb
from trader_core.clock import Clock, FakeClock, SystemClock
from trader_core.models import VenueHealth


def test_fake_clock_is_deterministic_and_monotonic() -> None:
    c = FakeClock(T0)
    assert isinstance(c, Clock) and isinstance(SystemClock(), Clock)
    assert c.now_ms() == T0 and c.advance(250) == T0 + 250
    with pytest.raises(ValueError):
        c.set(T0)                                  # backwards
    with pytest.raises(ValueError):
        c.advance(-1)
    s = SystemClock().now_ms()
    assert isinstance(s, int) and s > 1_700_000_000_000


def test_book_goes_stale_exactly_after_max_staleness_and_recovers_on_proof() -> None:
    w = World(max_staleness_ms=2_000)
    assert w.agg.health(L, "BTC") is VenueHealth.HEALTHY
    w.clock.advance(2_000)
    assert w.agg.health(L, "BTC") is VenueHealth.HEALTHY            # boundary: age == limit is still fresh
    w.clock.advance(1)
    assert w.agg.health(L, "BTC") is VenueHealth.STALE
    w.tick_lighter()                                                 # contiguous update proves the book again
    assert w.agg.health(L, "BTC") is VenueHealth.HEALTHY
    assert w.agg.state().book(L, "BTC").age_ms(w.clock.now_ms()) == 0


def test_watchdog_silence_marks_venue_unhealthy() -> None:
    w = World(max_staleness_ms=60_000)
    w.clock.advance(w.lighter.keepalive.watchdog_ms)                 # 30 s: not yet
    assert w.agg.health(L, "BTC") is VenueHealth.HEALTHY
    w.clock.advance(1)
    assert w.agg.health(L, "BTC") is VenueHealth.UNHEALTHY
    assert "silent" in (w.agg.venue_unhealthy_reason(L) or "")
    w.clock.advance(1)
    w.tick_hl()                                                      # HL pong refreshes only HL
    assert w.agg.health(H, "BTC") is VenueHealth.HEALTHY
    assert w.agg.health(A, "BTC") is VenueHealth.UNHEALTHY           # Arcus watchdog 15 s also expired


def test_arcus_behind_heartbeats_do_not_refresh_and_stall_rebuilds_after_5s() -> None:
    w = World(max_staleness_ms=2_000)
    seq = w.arcus_seq["BTC-USD"]
    book = [("59999", "50")], [("60001", "50")]
    for i in range(1, 20):                                          # heartbeat AHEAD of the book every 250 ms
        w.clock.advance(250)
        w.tick_hl()
        w.tick_lighter()
        res = w.agg.on_message(A, arcus_hb("BTC-USD", seq + i, *book))
        assert not res.reconnect
    assert w.agg.health(A, "BTC") is VenueHealth.STALE              # 4.75 s unproven
    w.clock.advance(500)
    res = w.agg.on_message(A, arcus_hb("BTC-USD", seq + 30, *book))  # 5 s behind + seq advancing -> rebuild
    assert not res.reconnect and "BTC-USD" in res.invalidated and res.outgoing    # Sprint 5A: market rebuild
    assert w.agg.health(A, "BTC") is VenueHealth.NOT_READY
    assert w.arcus.markets["BTC-USD"].stall_rebuilds == 1
    assert w.agg.health(A, "NVDA") is VenueHealth.STALE              # not proven either, but not rebuilt


def test_matching_heartbeat_proves_arcus_book_current() -> None:
    w = World()
    seq = w.arcus_seq["BTC-USD"]
    w.clock.advance(1_500)
    b = w.agg.state().book(A, "BTC")
    bids = [(str(x.price), str(x.size)) for x in b.bids]
    asks = [(str(x.price), str(x.size)) for x in b.asks]
    w.agg.on_message(A, arcus_hb("BTC-USD", seq, bids, asks))
    assert w.agg.state().book(A, "BTC").confirmed_ms == w.clock.now_ms()
    w.clock.advance(1_000)
    assert w.agg.health(A, "BTC") is VenueHealth.HEALTHY and w.agg.health(A, "NVDA") is VenueHealth.STALE
