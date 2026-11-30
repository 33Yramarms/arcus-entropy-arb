"""Sprint 4A: the thin transport, tested OFFLINE with a scripted fake websocket (no network in the test suite).

Covers: frames drive the Sans-I/O adapters through the aggregator; adapter control frames are sent back; keepalive
follows each adapter's policy (HL JSON ping, Lighter/Arcus native ping only); adapter reconnect requests and
connection errors reconnect with backoff; a venue whose connection keeps failing never affects the others; events
reach the async SQLite store; Backoff bounds."""
from __future__ import annotations

import asyncio
import json
import random
import sqlite3
from typing import Any

import pytest

from conftest import (A, H, L, arcus_book, arcus_delta, hl_snap, ladder, lighter_snap, lighter_upd, make_registry)
from trader_core import live_transport as lt
from trader_core.adapters import ArcusAdapter, HyperliquidAdapter, LighterAdapter
from trader_core.aggregator import MultiVenueAggregator
from trader_core.clock import SystemClock
from trader_core.live_transport import Backoff, LiveTransport
from trader_core.models import PAIR_ARCUS_HL, PAIR_ARCUS_LIGHTER, PAIR_HL_LIGHTER, VenueHealth
from trader_core.storage import AsyncStore


class FakeWS:
    def __init__(self, frames: list[Any], hold: bool = True) -> None:
        self.frames = list(frames)
        self.sent: list[str] = []
        self.hold = hold

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def recv(self) -> str:
        if self.frames:
            f = self.frames.pop(0)
            if isinstance(f, BaseException):
                raise f
            return f if isinstance(f, str) else json.dumps(f)
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")


class FakeConnect:
    """Replacement for ``websockets.connect``: hands out scripted sockets per URL, records the kwargs."""

    def __init__(self, scripts: dict[str, list[Any]]) -> None:
        self.scripts = scripts
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.sockets: dict[str, list[FakeWS]] = {}

    def __call__(self, url: str, **kw: Any) -> "FakeConnect._Ctx":
        self.calls.append((url, kw))
        nxt = self.scripts[url].pop(0) if self.scripts[url] else OSError("no more scripted sessions")
        return FakeConnect._Ctx(self, url, nxt)

    class _Ctx:
        def __init__(self, outer: "FakeConnect", url: str, nxt: Any) -> None:
            self.outer, self.url, self.nxt = outer, url, nxt

        async def __aenter__(self) -> FakeWS:
            if isinstance(self.nxt, BaseException):
                raise self.nxt
            ws = FakeWS(self.nxt)
            self.outer.sockets.setdefault(self.url, []).append(ws)
            return ws

        async def __aexit__(self, *exc: Any) -> None:
            return None


def _world():
    reg = make_registry()
    adapters = {A: ArcusAdapter(["BTC-USD", "NVDA-USD"], with_oracle=False, with_funding=False),
                H: HyperliquidAdapter(["BTC", "io:NVDA"], with_ctx=False),
                L: LighterAdapter({1: "BTC", 110: "NVDA"}, with_stats=False)}
    clock = SystemClock()
    return clock, reg, MultiVenueAggregator(clock, reg, adapters)


def _healthy_scripts(lighter_extra: list[Any] | None = None) -> dict[str, list[Any]]:
    arcus = [arcus_book("BTC-USD", 10, ladder("59999", "1"), ladder("60001", "1", down=False)),
             arcus_delta("BTC-USD", 11, [("59990", "1")])]
    hl = [hl_snap("BTC", ladder("60000", "1"), ladder("60002", "1", down=False))]
    lighter = [lighter_snap(1, 100, ladder("60000", "1"), ladder("60002", "1", down=False))] + (lighter_extra or [])
    return {lt.ARCUS_WS: [arcus], lt.HL_WS: [hl], lt.LIGHTER_WS: [lighter]}


def _fast_backoff() -> Backoff:
    return Backoff(base_ms=5, cap_ms=20, stable_ms=60_000, rng=random.Random(1))


async def _run_for(transport: LiveTransport, ms: int) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(transport.run(stop))
    await asyncio.sleep(ms / 1000)
    stop.set()
    await asyncio.wait_for(task, timeout=5)


def test_frames_drive_adapters_and_keepalive_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    fc = FakeConnect(_healthy_scripts())
    monkeypatch.setattr(lt.websockets, "connect", fc)
    monkeypatch.setattr(lt, "RECV_POLL_MS", 20)
    clock, reg, agg = _world()
    seen: list[tuple[str, str]] = []
    tr = LiveTransport(agg, clock, frame_tap=lambda v, t, raw, msg: seen.append((v.value, raw[:20])),
                       backoff_factory=_fast_backoff)
    states: list[Any] = []

    async def main() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(tr.run(stop))
        await asyncio.sleep(0.2)
        states.append(agg.state())
        stop.set()
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(main())
    st = states[0]
    for v in (A, H, L):
        assert st.leg_health(v, "BTC") is VenueHealth.HEALTHY, (v, st.leg_health(v, "BTC"))
    assert all(st.pair_active("BTC", p) for p in (PAIR_ARCUS_HL, PAIR_ARCUS_LIGHTER, PAIR_HL_LIGHTER))
    kw = {url: k for url, k in fc.calls}
    assert kw[lt.ARCUS_WS]["ping_interval"] == 20 and kw[lt.LIGHTER_WS]["ping_interval"] == 20
    assert kw[lt.HL_WS]["ping_interval"] is None                 # HL: application ping instead
    assert lt.LIGHTER_WS.endswith("?readonly=true")
    lighter_sent = fc.sockets[lt.LIGHTER_WS][0].sent
    assert lighter_sent and all(json.loads(m)["type"] == "subscribe" for m in lighter_sent)   # never a JSON ping
    assert {json.loads(m)["subscription"]["c"] for m in fc.sockets[lt.HL_WS][0].sent
            if json.loads(m).get("method") == "subscribe"} == {"BTC", "io:NVDA"}            # one socket, many coins
    assert {v for v, _ in seen} == {"arcus", "hyperliquid", "lighter"}
    assert not any(a.connected for a in agg.adapters.values())          # clean shutdown marks venues disconnected


def test_hl_json_ping_is_sent_on_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    fc = FakeConnect({lt.HL_WS: [[]]})
    monkeypatch.setattr(lt.websockets, "connect", fc)
    monkeypatch.setattr(lt, "RECV_POLL_MS", 10)
    clock, reg, agg = _world()
    hl = agg.adapters[H]
    from dataclasses import replace
    hl.keepalive = replace(hl.keepalive, json_ping_interval_ms=30, watchdog_ms=60_000)
    tr = LiveTransport(agg, clock, venues=(H,), backoff_factory=_fast_backoff)
    asyncio.run(_run_for(tr, 200))
    pings = [m for m in fc.sockets[lt.HL_WS][0].sent if m == json.dumps({"method": "ping"})]
    assert len(pings) >= 3 and tr.sessions[H].stats.json_pings == len(pings)


def test_lighter_gap_sends_resubscribe_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    scripts = _healthy_scripts([lighter_upd(1, 999, 1_005)])      # begin_nonce 999 != previous nonce 100 -> gap
    fc = FakeConnect(scripts)
    monkeypatch.setattr(lt.websockets, "connect", fc)
    monkeypatch.setattr(lt, "RECV_POLL_MS", 20)
    clock, reg, agg = _world()
    tr = LiveTransport(agg, clock, venues=(L,), backoff_factory=_fast_backoff)
    asyncio.run(_run_for(tr, 150))
    sent = [json.loads(m) for m in fc.sockets[lt.LIGHTER_WS][0].sent]
    assert {"type": "unsubscribe", "channel": "order_book/1"} in sent
    assert sent[-1] == {"type": "subscribe", "channel": "order_book/1"}
    assert agg.adapters[L].markets[1].gaps == 1 and tr.sessions[L].stats.connects == 1   # no full reconnect


def test_adapter_reconnect_request_and_connection_errors_reconnect_with_backoff(monkeypatch) -> None:
    # Sprint 5A: a single gap only rebuilds the market; > ARCUS_MARKET_RESUB_LIMIT (3) rebuilds of the same market
    # inside 60 s escalate to a full reconnect
    storm = [arcus_delta("BTC-USD", 50)]                           # live book seq 11 -> 50: gap -> rebuild 1
    for i in range(3):
        base = 100 * (i + 1)
        storm += [arcus_book("BTC-USD", base, ladder("59999", "1"), ladder("60001", "1", down=False)),
                  arcus_delta("BTC-USD", base + 1), arcus_delta("BTC-USD", base + 9)]    # rebuilds 2..4
    s = _healthy_scripts()
    s[lt.ARCUS_WS] = [s[lt.ARCUS_WS][0] + storm, OSError("connection refused"),
                      [arcus_book("BTC-USD", 60, ladder("59999", "1"), ladder("60001", "1", down=False)),
                       arcus_delta("BTC-USD", 61)]]
    fc = FakeConnect(s)
    monkeypatch.setattr(lt.websockets, "connect", fc)
    monkeypatch.setattr(lt, "RECV_POLL_MS", 20)
    clock, reg, agg = _world()
    tr = LiveTransport(agg, clock, venues=(A,), backoff_factory=_fast_backoff)
    states = []

    async def main() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(tr.run(stop))
        await asyncio.sleep(0.4)
        states.append(agg.state())
        stop.set()
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(main())
    st = tr.sessions[A].stats
    assert st.adapter_reconnects == 1 and st.conn_errors == 1 and st.connects == 2
    assert states[0].leg_health(A, "BTC") is VenueHealth.HEALTHY     # rebuilt on the third connection attempt
    assert states[0].book(A, "BTC").seq == 61                       # (books are invalidated again at stop)


def test_one_dead_venue_never_affects_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _healthy_scripts()
    s[lt.LIGHTER_WS] = [OSError("HTTP 400 restricted jurisdiction")] * 50
    fc = FakeConnect(s)
    monkeypatch.setattr(lt.websockets, "connect", fc)
    monkeypatch.setattr(lt, "RECV_POLL_MS", 20)
    clock, reg, agg = _world()
    tr = LiveTransport(agg, clock, backoff_factory=_fast_backoff)
    states = []

    async def main() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(tr.run(stop))
        await asyncio.sleep(0.3)
        states.append(agg.state())
        stop.set()
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(main())
    st = states[0]
    assert tr.sessions[L].stats.conn_errors >= 3 and tr.sessions[L].stats.connects == 0
    assert st.leg_health(L, "BTC") is VenueHealth.UNHEALTHY
    assert st.pair_active("BTC", PAIR_ARCUS_HL)
    assert not st.pair_active("BTC", PAIR_ARCUS_LIGHTER) and not st.pair_active("BTC", PAIR_HL_LIGHTER)


def test_session_crash_inside_adapter_is_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _healthy_scripts()
    s[lt.HL_WS][0].append("{not json")                              # decode error: counted, connection kept
    fc = FakeConnect(s)
    monkeypatch.setattr(lt.websockets, "connect", fc)
    monkeypatch.setattr(lt, "RECV_POLL_MS", 20)
    clock, reg, agg = _world()

    def boom(msg, recv):
        raise RuntimeError("adapter bug")

    monkeypatch.setattr(agg.adapters[L], "_handle", boom)
    tr = LiveTransport(agg, clock, backoff_factory=_fast_backoff)
    states = []

    async def main() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(tr.run(stop))
        await asyncio.sleep(0.25)
        states.append(agg.state())
        stop.set()
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(main())
    assert tr.sessions[H].stats.decode_errors == 1 and tr.sessions[H].stats.connects == 1
    assert tr.sessions[L].stats.adapter_reconnects >= 1
    assert states[0].pair_active("BTC", PAIR_ARCUS_HL)


def test_events_reach_the_async_store(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    fc = FakeConnect(_healthy_scripts())
    monkeypatch.setattr(lt.websockets, "connect", fc)
    monkeypatch.setattr(lt, "RECV_POLL_MS", 20)
    clock, reg, agg = _world()
    db = str(tmp_path / "live.sqlite")

    async def main() -> None:
        store = await AsyncStore(db, clock).open()
        tr = LiveTransport(agg, clock, store=store, backoff_factory=_fast_backoff)
        await _run_for(tr, 150)
        store.record_books(agg.state())
        await store.close()

    asyncio.run(main())
    con = sqlite3.connect(db)
    kinds = {(v, k) for v, k in con.execute("SELECT venue, kind FROM system_event")}
    assert {("arcus", "connected"), ("hyperliquid", "connected"), ("lighter", "connected"),
            ("lighter", "disconnected")} <= kinds
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_backoff_bounds_and_reset() -> None:
    b = Backoff(rng=random.Random(7))
    delays = [b.next_delay_ms(0) for _ in range(12)]
    assert all(1_000 <= d <= 30_000 for d in delays) and delays[-1] >= 27_000
    b.connected(0)
    assert b.next_delay_ms(60_000) <= 1_200                         # stable >= 60 s -> back to the base
