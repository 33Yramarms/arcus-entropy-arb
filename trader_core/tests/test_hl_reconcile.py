"""Sprint 5A (1c): Hyperliquid 60 s REST ``l2Book`` reconciliation against the top-10 local levels (time-aligned).
Mismatch -> invalidate + unsubscribe/subscribe of that coin only. Offline: no network anywhere."""
from __future__ import annotations

import asyncio
import json
import random
from typing import Any

import pytest

from conftest import H, T0, hl_diff, hl_snap, ladder, make_registry
from trader_core import live_transport as lt
from trader_core.adapters import HyperliquidAdapter
from trader_core.adapters.hyperliquid import (HL_RECONCILE_EVERY_MS, HL_RECONCILE_LEVELS,
                                              HL_RECONCILE_PENDING_MAX_MS)
from trader_core.aggregator import MultiVenueAggregator
from trader_core.clock import FakeClock, SystemClock
from trader_core.live_transport import Backoff, LiveTransport, RestReconcile
from trader_core.models import VenueHealth

BIDS, ASKS = ladder("60000", "1", n=15), ladder("60001", "1", n=15, down=False)
NV_B, NV_A = ladder("999.99", "0.01"), ladder("1000.01", "0.01", down=False)


def rest(coin: str, bids: list[tuple[str, str]], asks: list[tuple[str, str]], t: int) -> dict[str, Any]:
    """Documented info ``l2Book`` shape: {coin, time, levels: [[{px, sz, n}], [...]]} (max 20 per side)."""
    return {"coin": coin, "time": t, "levels": [[{"px": p, "sz": s, "n": 2} for p, s in bids[:20]],
                                                [{"px": p, "sz": s, "n": 2} for p, s in asks[:20]]]}


class HW:
    def __init__(self) -> None:
        self.clock = FakeClock(T0)
        self.hl = HyperliquidAdapter(["BTC", "io:NVDA"], with_ctx=False)
        self.agg = MultiVenueAggregator(self.clock, make_registry(), {H: self.hl})
        self.agg.on_connected(H)
        self.agg.on_message(H, hl_snap("BTC", BIDS, ASKS, t=T0))
        self.agg.on_message(H, hl_snap("io:NVDA", NV_B, NV_A, t=T0))

    @property
    def btc(self):  # noqa: ANN201
        return self.hl.coins["BTC"]


def test_constants_match_the_brief() -> None:
    assert HL_RECONCILE_EVERY_MS == 60_000 and HL_RECONCILE_LEVELS == 10


def test_matching_snapshot_is_counted_and_harmless() -> None:
    w = HW()
    res = w.agg.on_rest_snapshot(H, "BTC", rest("BTC", BIDS, ASKS, T0))
    assert not res.invalidated and not res.outgoing and w.btc.reconcile_matches == 1 and w.btc.reconcile_checks == 1
    assert w.agg.state().leg_health(H, "BTC") is VenueHealth.HEALTHY


def test_difference_beyond_top10_is_ignored() -> None:
    w = HW()
    other = BIDS[:HL_RECONCILE_LEVELS] + [(p, "7") for p, _s in BIDS[HL_RECONCILE_LEVELS:]]
    assert not w.agg.on_rest_snapshot(H, "BTC", rest("BTC", other, ASKS, T0)).invalidated
    assert w.btc.reconcile_matches == 1


@pytest.mark.parametrize("mutate", ["size", "price", "missing_level", "extra_level"])
def test_mismatch_invalidates_and_resubscribes_that_coin_only(mutate: str) -> None:
    w = HW()
    bids = list(BIDS)
    if mutate == "size":
        bids[3] = (bids[3][0], "0.5")
    elif mutate == "price":
        bids[0] = ("59999.5", bids[0][1])
    elif mutate == "missing_level":
        del bids[2]
    else:
        bids.insert(1, ("59999.5", "1"))
    res = w.agg.on_rest_snapshot(H, "BTC", rest("BTC", bids, ASKS, T0))
    assert res.invalidated == ("BTC",) and not res.reconnect
    assert list(res.outgoing) == [{"method": "unsubscribe", "subscription": {"type": "l2", "c": "BTC"}},
                                  {"method": "subscribe", "subscription": {"type": "l2", "c": "BTC"}}]
    assert any(e[0] == "reconcile_mismatch" for e in res.events)
    assert w.btc.reconcile_mismatches == 1 and w.btc.resyncs == 1 and w.btc.awaiting_snapshot
    st = w.agg.state()
    assert st.book(H, "BTC") is None and st.leg_health(H, "BTC") is not VenueHealth.HEALTHY
    assert st.leg_health(H, "NVDA") is VenueHealth.HEALTHY and st.book(H, "NVDA") is not None   # isolation
    w.agg.on_message(H, hl_diff("BTC", T0 + 5, [("59990", "1")]))         # diffs before the new snapshot dropped
    assert w.btc.dropped_while_resyncing == 1
    w.agg.on_message(H, hl_snap("BTC", bids, ASKS, t=T0 + 10))            # resync snapshot -> healthy again
    assert w.agg.state().leg_health(H, "BTC") is VenueHealth.HEALTHY


def test_time_alignment_compares_with_the_state_at_rest_time() -> None:
    """REST taken at T0+100 (between diff t=T0+50 and t=T0+200) is compared with the book after the T0+50 diff."""
    w = HW()
    w.clock.advance(50)
    w.agg.on_message(H, hl_diff("BTC", T0 + 50, bids=[("60000", "2")]))
    w.clock.advance(150)
    w.agg.on_message(H, hl_diff("BTC", T0 + 200, bids=[("60000", "3")]))
    after50 = [("60000", "2")] + BIDS[1:]
    res = w.agg.on_rest_snapshot(H, "BTC", rest("BTC", after50, ASKS, T0 + 100))
    assert not res.invalidated and w.btc.reconcile_matches == 1
    # the CURRENT book (size 3) would have been a false mismatch without alignment
    res2 = w.agg.on_rest_snapshot(H, "BTC", rest("BTC", after50, ASKS, T0 + 200))
    assert res2.invalidated == ("BTC",)


def test_rest_newer_than_every_diff_waits_for_next_diff() -> None:
    w = HW()
    good = rest("BTC", BIDS, ASKS, T0 + 500)
    res = w.agg.on_rest_snapshot(H, "BTC", good)
    assert not res.invalidated and w.btc.pending_rest is not None and w.btc.reconcile_checks == 0
    w.clock.advance(600)
    w.agg.on_message(H, hl_diff("BTC", T0 + 600, bids=[("59000", "1")]))   # later diff -> compare BEFORE applying
    assert w.btc.pending_rest is None and w.btc.reconcile_matches == 1
    assert w.agg.state().leg_health(H, "BTC") is VenueHealth.HEALTHY


def test_pending_rest_with_same_t_diff_compares_after_applying() -> None:
    w = HW()
    after = [("60000", "4")] + BIDS[1:]
    w.agg.on_rest_snapshot(H, "BTC", rest("BTC", after, ASKS, T0 + 300))
    w.clock.advance(300)
    w.agg.on_message(H, hl_diff("BTC", T0 + 300, bids=[("60000", "4")]))
    assert w.btc.reconcile_matches == 1 and w.btc.pending_rest is None


def test_pending_rest_mismatch_detected_on_next_diff() -> None:
    w = HW()
    w.agg.on_rest_snapshot(H, "BTC", rest("BTC", [("60000", "9")] + BIDS[1:], ASKS, T0 + 500))
    w.clock.advance(600)
    res = w.agg.on_message(H, hl_diff("BTC", T0 + 600, bids=[("59000", "1")]))
    assert res.invalidated == ("BTC",) and w.btc.reconcile_mismatches == 1


def test_pending_resolved_by_tick_after_quiet_window() -> None:
    w = HW()
    w.agg.on_rest_snapshot(H, "BTC", rest("BTC", BIDS, ASKS, T0 + 500))
    w.clock.advance(HL_RECONCILE_PENDING_MAX_MS - 1)
    w.agg.on_tick(H)
    assert w.btc.pending_rest is not None
    w.clock.advance(1)
    w.agg.on_tick(H)
    assert w.btc.pending_rest is None and w.btc.reconcile_matches == 1


def test_quiet_window_mismatch_via_tick() -> None:
    w = HW()
    w.agg.on_rest_snapshot(H, "BTC", rest("BTC", BIDS, [("60001", "0.1")] + ASKS[1:], T0 + 500))
    w.clock.advance(HL_RECONCILE_PENDING_MAX_MS)
    res = w.agg.on_tick(H)
    assert res.invalidated == ("BTC",) and len(res.outgoing) == 2


def test_snapshot_older_than_history_is_skipped() -> None:
    w = HW()
    res = w.agg.on_rest_snapshot(H, "BTC", rest("BTC", [("1", "1")], [("2", "1")], T0 - 1))
    assert not res.invalidated and w.btc.reconcile_skipped == 1


@pytest.mark.parametrize("body", [None, {"coin": "ETH", "time": T0, "levels": [[], []]},
                                  {"coin": "BTC", "time": "x", "levels": [[], []]},
                                  {"coin": "BTC", "time": T0, "levels": [[]]},
                                  {"coin": "BTC", "time": T0, "levels": [[{"px": "1"}], []]}])
def test_bad_body_is_skipped_never_resyncs(body) -> None:  # noqa: ANN001
    w = HW()
    res = w.agg.on_rest_snapshot(H, "BTC", body)
    assert not res.invalidated and w.btc.reconcile_skipped == 1 and w.btc.book.ready


def test_not_ready_or_unknown_coin() -> None:
    w = HW()
    assert any(e[0] == "reconcile_unrouted" for e in w.agg.on_rest_snapshot(H, "ETH", rest("ETH", [], [], T0)).events)
    w.agg.on_disconnected(H)
    assert w.agg.on_rest_snapshot(H, "BTC", rest("BTC", BIDS, ASKS, T0)).invalidated == ()
    assert w.btc.reconcile_skipped == 1


# ------------------------------------------------------------------ transport wiring (fake socket + fake fetch)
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
        self.frames, self.sockets, self.calls = frames, [], 0

    def __call__(self, url: str, **kw: Any):  # noqa: ANN204
        self.calls += 1
        outer = self

        class Ctx:
            async def __aenter__(self) -> FakeWS:
                ws = FakeWS(outer.frames if outer.calls == 1 else [])
                outer.sockets.append(ws)
                return ws

            async def __aexit__(self, *a: Any) -> None:
                return None
        return Ctx()


def _transport_run(monkeypatch: pytest.MonkeyPatch, fetch) -> tuple[FakeConnect, LiveTransport, Any]:  # noqa: ANN001
    clock = SystemClock()
    t = clock.now_ms()
    fc = FakeConnect([hl_snap("BTC", BIDS, ASKS, t=t)])
    monkeypatch.setattr(lt.websockets, "connect", fc)
    monkeypatch.setattr(lt, "RECV_POLL_MS", 10)
    hl = HyperliquidAdapter(["BTC"], with_ctx=False)
    agg = MultiVenueAggregator(clock, make_registry(), {H: hl})
    rr = RestReconcile(("BTC",), fetch=lambda coin: fetch(coin, t), every_ms=40)
    tr = LiveTransport(agg, clock, venues=(H,), reconcile={H: rr},
                       backoff_factory=lambda: Backoff(base_ms=5, cap_ms=20, stable_ms=60_000, rng=random.Random(1)))

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(tr.run(stop))
        await asyncio.sleep(0.3)
        stop.set()
        await asyncio.wait_for(task, 5)
    asyncio.run(go())
    return fc, tr, hl


def test_transport_rest_reconcile_match_keeps_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch(coin: str, t: int) -> dict:
        return rest(coin, BIDS, ASKS, t)
    fc, tr, hl = _transport_run(monkeypatch, fetch)
    assert tr.sessions[H].stats.rest_reconciles >= 2 and hl.coins["BTC"].reconcile_matches >= 2
    assert hl.coins["BTC"].reconcile_mismatches == 0 and fc.calls == 1


def test_transport_rest_reconcile_mismatch_sends_unsub_sub_no_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch(coin: str, t: int) -> dict:
        return rest(coin, [("60000", "0.001")] + BIDS[1:], ASKS, t)
    fc, tr, hl = _transport_run(monkeypatch, fetch)
    sent = [json.loads(m) for m in fc.sockets[0].sent]
    assert {"method": "unsubscribe", "subscription": {"type": "l2", "c": "BTC"}} in sent
    assert sent.count({"method": "subscribe", "subscription": {"type": "l2", "c": "BTC"}}) >= 2   # initial + resync
    assert hl.coins["BTC"].reconcile_mismatches == 1 and fc.calls == 1                  # no full reconnect


def test_transport_rest_fetch_failure_is_a_warning_only(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch(coin: str, t: int) -> dict:
        raise OSError("connection refused")
    fc, tr, hl = _transport_run(monkeypatch, fetch)
    rr = tr.sessions[H].reconcile
    assert rr is not None and rr.errors >= 2 and fc.calls == 1 and hl.coins["BTC"].resyncs == 0
