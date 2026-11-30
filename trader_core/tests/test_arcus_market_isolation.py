"""Sprint 5A (1d): Arcus per-market fault isolation. An integrity failure (gap / heartbeat mismatch / stall /
silence) rebuilds ONLY that market in place (unsubscribe -> subscribe, documented envelopes); a full reconnect only
after > ARCUS_MARKET_RESUB_LIMIT rebuilds of one market (or > ARCUS_CONN_RESUB_LIMIT on the connection) inside
ARCUS_RESUB_WINDOW_MS. Other symbols keep their books throughout. Offline."""
from __future__ import annotations

import asyncio
import json
import random
from typing import Any

import pytest

from conftest import A, H, L, T0, World, arcus_book, arcus_delta, arcus_hb, ladder, make_registry
from trader_core import live_transport as lt
from trader_core.adapters import ArcusAdapter
from trader_core.adapters.arcus import (ARCUS_CONN_RESUB_LIMIT, ARCUS_MARKET_RESUB_LIMIT, ARCUS_MARKET_SILENCE_MS,
                                        ARCUS_RESUB_WINDOW_MS, ARCUS_STALL_MS)
from trader_core.aggregator import MultiVenueAggregator
from trader_core.clock import FakeClock, SystemClock
from trader_core.live_transport import Backoff, LiveTransport
from trader_core.models import VenueHealth


def _unsub_sub(mid: str, depth: int = 100) -> list[dict[str, Any]]:
    return [{"type": "unsubscribe", "channel": "l2OrderbookUpdates", "id": mid},
            {"type": "unsubscribe", "channel": "l2Orderbook", "id": mid},
            {"type": "subscribe", "channel": "l2OrderbookUpdates", "id": mid, "nLevels": depth},
            {"type": "subscribe", "channel": "l2Orderbook", "id": mid, "nLevels": depth}]


def _w() -> World:
    return World(max_staleness_ms=120_000)


def _gap(w: World, mk: str = "BTC-USD"):  # noqa: ANN202
    w.arcus_seq[mk] += 5
    return w.agg.on_message(A, arcus_delta(mk, w.arcus_seq[mk]))


def _rebuild(w: World, mk: str = "BTC-USD") -> None:
    """Server answer to the re-subscribe: a fresh snapshot + contiguous delta."""
    w.arcus_seq[mk] += 10
    seq = w.arcus_seq[mk]
    w.agg.on_message(A, arcus_book(mk, seq, ladder("59999", "1"), ladder("60001", "1", down=False))
                     if mk == "BTC-USD" else arcus_book(mk, seq, ladder("999.99", "0.01"),
                                                        ladder("1000.01", "0.01", down=False)))
    w.arcus_seq[mk] = seq + 1
    w.agg.on_message(A, arcus_delta(mk, seq + 1))


def _assert_others_fine(w: World) -> None:
    st = w.agg.state()
    assert st.book(A, "NVDA") is not None and st.leg_health(A, "NVDA") is VenueHealth.HEALTHY
    for v in (H, L):
        assert st.leg_health(v, "BTC") is VenueHealth.HEALTHY and st.leg_health(v, "NVDA") is VenueHealth.HEALTHY


def test_gap_rebuilds_that_market_only() -> None:
    w = _w()
    res = _gap(w)
    assert res.invalidated == ("BTC-USD",) and not res.reconnect
    assert list(res.outgoing) == _unsub_sub("BTC-USD")
    assert w.arcus.markets["BTC-USD"].resubscribes == 1 and w.arcus.markets["NVDA-USD"].resubscribes == 0
    assert w.agg.state().book(A, "BTC") is None
    _assert_others_fine(w)
    w.tick_arcus()                                       # NVDA keeps streaming normally during BTC's rebuild
    _assert_others_fine(w)
    _rebuild(w)
    assert w.agg.state().leg_health(A, "BTC") is VenueHealth.HEALTHY


def test_heartbeat_mismatch_rebuilds_that_market_only() -> None:
    w = _w()
    seq = w.arcus_seq["BTC-USD"]
    res = w.agg.on_message(A, arcus_hb("BTC-USD", seq, ladder("50000", "1"), ladder("70000", "1", down=False)))
    assert res.invalidated == ("BTC-USD",) and list(res.outgoing) == _unsub_sub("BTC-USD") and not res.reconnect
    assert w.arcus.markets["BTC-USD"].hb_mismatch == 1
    _assert_others_fine(w)


def test_delta_stall_rebuilds_that_market_only() -> None:
    w = _w()
    seq = w.arcus_seq["BTC-USD"]
    hb = (ladder("59999", "1"), ladder("60001", "1", down=False))
    w.agg.on_message(A, arcus_hb("BTC-USD", seq + 3, *hb))
    w.clock.advance(ARCUS_STALL_MS)
    # NVDA keeps receiving deltas; BTC deltas never arrive while its heartbeat seq advances
    w.arcus_seq["NVDA-USD"] += 1
    w.agg.on_message(A, arcus_delta("NVDA-USD", w.arcus_seq["NVDA-USD"]))
    res = w.agg.on_message(A, arcus_hb("BTC-USD", seq + 9, *hb))
    assert res.invalidated == ("BTC-USD",) and not res.reconnect and w.arcus.markets["BTC-USD"].stall_rebuilds == 1
    _assert_others_fine(w)


def test_silent_market_rebuilt_on_tick_while_others_stream() -> None:
    w = _w()
    assert ARCUS_MARKET_SILENCE_MS == 10_000
    for _ in range(11):                                  # NVDA streams every second; BTC is silent
        w.clock.advance(1_000)
        w.arcus_seq["NVDA-USD"] += 1
        w.agg.on_message(A, arcus_delta("NVDA-USD", w.arcus_seq["NVDA-USD"]))
        res = w.agg.on_tick(A)
        if res.invalidated:
            break
    assert res.invalidated == ("BTC-USD",) and list(res.outgoing) == _unsub_sub("BTC-USD")
    assert w.arcus.markets["BTC-USD"].silence_rebuilds == 1 and w.arcus.markets["NVDA-USD"].silence_rebuilds == 0
    _assert_others_fine(w)
    assert not w.agg.on_tick(A).invalidated              # the rebuild restarted BTC's silence clock


def test_no_silence_check_while_disconnected() -> None:
    w = _w()
    w.agg.on_disconnected(A)
    w.clock.advance(ARCUS_MARKET_SILENCE_MS * 3)
    assert w.agg.on_tick(A).outgoing == ()


def test_degraded_subscribe_answer_needs_no_action() -> None:
    w = _w()
    res = w.agg.on_message(A, {"type": "degraded", "channel": "l2OrderbookUpdates", "id": "BTC-USD",
                               "reason": "snapshot_stale"})
    assert not res.invalidated and not res.outgoing and w.arcus.markets["BTC-USD"].degraded == 1
    _assert_others_fine(w)


def test_repeated_failures_of_one_market_escalate_to_reconnect() -> None:
    w = _w()
    for i in range(ARCUS_MARKET_RESUB_LIMIT):
        res = _gap(w)
        assert not res.reconnect and res.outgoing, i
        _rebuild(w)
        w.clock.advance(1_000)
    res = _gap(w)
    assert res.reconnect and any(e[0] == "integrity_reconnect" for e in res.events) and res.outgoing == ()


def test_failures_spread_beyond_the_window_never_escalate() -> None:
    w = _w()
    for _ in range(ARCUS_MARKET_RESUB_LIMIT * 3):
        res = _gap(w)
        assert not res.reconnect
        _rebuild(w)
        w.clock.advance(ARCUS_RESUB_WINDOW_MS // ARCUS_MARKET_RESUB_LIMIT + 1)
        w.tick_arcus()


def test_connection_wide_limit_escalates() -> None:
    clock = FakeClock(T0)
    mkts = [f"M{i}-USD" for i in range(ARCUS_CONN_RESUB_LIMIT + 1)]
    ad = ArcusAdapter(mkts, with_oracle=False, with_funding=False)
    ad.on_connected(T0)
    results = []
    for i, m in enumerate(mkts):                         # one failure per market, all inside the window
        ad.handle(arcus_book(m, 10, ladder("99", "1"), ladder("101", "1", down=False)), clock.now_ms())
        ad.handle(arcus_delta(m, 11), clock.now_ms())
        results.append(ad.handle(arcus_delta(m, 20), clock.now_ms()))
        clock.advance(100)
    assert all(not r.reconnect for r in results[:ARCUS_CONN_RESUB_LIMIT])
    assert results[-1].reconnect and "connection" in " ".join(e[2] for e in results[-1].events)


def test_reconnect_clears_the_windows() -> None:
    w = _w()
    for _ in range(ARCUS_MARKET_RESUB_LIMIT):
        _gap(w)
        _rebuild(w)
    w.agg.on_disconnected(A)
    w.agg.on_connected(A)
    w.arcus_seq = {"BTC-USD": 900, "NVDA-USD": 950}
    _rebuild(w, "BTC-USD")
    _rebuild(w, "NVDA-USD")
    assert not _gap(w).reconnect


def test_sent_messages_audit_trail() -> None:
    w = _w()
    _gap(w)
    assert w.arcus.sent_messages == _unsub_sub("BTC-USD")


# ------------------------------------------------------------------ transport: frames sent, no reconnect
class FakeWS:
    def __init__(self, frames: list[Any]) -> None:
        self.frames, self.sent = list(frames), []

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def recv(self) -> str:
        if self.frames:
            return json.dumps(self.frames.pop(0))
        await asyncio.sleep(3600)
        raise AssertionError


class FakeConnect:
    def __init__(self, frames: list[Any]) -> None:
        self.frames, self.sockets = frames, []

    def __call__(self, url: str, **kw: Any):  # noqa: ANN204
        outer = self

        class Ctx:
            async def __aenter__(self) -> FakeWS:
                ws = FakeWS(outer.frames if not outer.sockets else [])
                outer.sockets.append(ws)
                return ws

            async def __aexit__(self, *a: Any) -> None:
                return None
        return Ctx()


def test_transport_sends_per_market_resubscribe_without_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = [arcus_book("BTC-USD", 10, ladder("59999", "1"), ladder("60001", "1", down=False)),
              arcus_delta("BTC-USD", 11),
              arcus_book("NVDA-USD", 20, ladder("999.99", "0.01"), ladder("1000.01", "0.01", down=False)),
              arcus_delta("NVDA-USD", 21),
              arcus_delta("BTC-USD", 40),                # gap on BTC only
              arcus_delta("NVDA-USD", 22)]
    fc = FakeConnect(frames)
    monkeypatch.setattr(lt.websockets, "connect", fc)
    monkeypatch.setattr(lt, "RECV_POLL_MS", 10)
    clock = SystemClock()
    ad = ArcusAdapter(["BTC-USD", "NVDA-USD"], with_oracle=False, with_funding=False)
    agg = MultiVenueAggregator(clock, make_registry(), {A: ad})
    tr = LiveTransport(agg, clock, venues=(A,),
                       backoff_factory=lambda: Backoff(base_ms=5, cap_ms=20, stable_ms=60_000, rng=random.Random(1)))
    seen: list[Any] = []

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(tr.run(stop))
        await asyncio.sleep(0.2)
        seen.append(agg.state())
        stop.set()
        await asyncio.wait_for(task, 5)
    asyncio.run(go())
    sent = [json.loads(m) for m in fc.sockets[0].sent]
    assert sent[-4:] == _unsub_sub("BTC-USD")
    assert not any(m["type"] == "unsubscribe" and m["id"] == "NVDA-USD" for m in sent)
    assert tr.sessions[A].stats.connects == 1 and tr.sessions[A].stats.adapter_reconnects == 0 and len(fc.sockets) == 1
    assert seen[0].book(A, "NVDA") is not None and seen[0].book(A, "BTC") is None
    assert ad.markets["NVDA-USD"].resubscribes == 0 and ad.markets["BTC-USD"].resubscribes == 1
