"""(2) BookView immutability + per-venue book validation: Arcus seq+1 / baseline, HL multi-coin routing and
snapshot+diff price/size validation, Lighter begin_nonce continuity (incl. live-capture replay)."""
from __future__ import annotations

import base64
import dataclasses
import json
import pathlib
import zlib
from decimal import Decimal

import pytest

from conftest import (A, H, L, T0, World, arcus_book, arcus_delta, arcus_hb, hl_diff, hl_snap, lighter_snap,
                      lighter_upd)
from trader_core.adapters import ArcusAdapter, HyperliquidAdapter, LighterAdapter
from trader_core.dec import loads
from trader_core.models import BookView, OrderLevel, VenueHealth, VenueId

D = Decimal
LIVE_SAMPLE = pathlib.Path(__file__).resolve().parents[2] / "phase0_probe" / "tests" / "fixtures" / \
    "lighter_ws_sample_trimmed.jsonl"


# ------------------------------------------------------------------------------------------------ immutability
def _view() -> BookView:
    return BookView(VenueId.LIGHTER, "BTC", "BTC", (OrderLevel(D(100), D(1)), OrderLevel(D(99), D(2))),
                    (OrderLevel(D(101), D(1)),), 5, T0, T0, T0)


def test_bookview_is_frozen_and_deeply_immutable() -> None:
    v = _view()
    with pytest.raises(dataclasses.FrozenInstanceError):
        v.bids = ()                                                   # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        v.bids[0].price = D(1)                                        # type: ignore[misc]
    assert isinstance(v.bids, tuple) and v.best_bid == D(100) and v.best_ask == D(101)
    assert v.depth_usd("bid") == D(298) and hash(v.bids[0]) == hash(OrderLevel(D(100), D(1)))


def test_bookview_rejects_inconsistent_books() -> None:
    with pytest.raises(ValueError):                                   # crossed
        BookView(VenueId.ARCUS, "X", "X", (OrderLevel(D(101), D(1)),), (OrderLevel(D(101), D(1)),), 1, 0, 0, 0)
    with pytest.raises(ValueError):                                   # bids not descending
        BookView(VenueId.ARCUS, "X", "X", (OrderLevel(D(99), D(1)), OrderLevel(D(100), D(1))), (), 1, 0, 0, 0)
    with pytest.raises(ValueError):
        OrderLevel(D(0), D(1))
    with pytest.raises(ValueError):
        OrderLevel(D(1), D(0))
    with pytest.raises(TypeError):
        OrderLevel("1", D(1))                                         # type: ignore[arg-type]


def test_adapter_views_are_snapshots_not_live_references(world: World) -> None:
    before = world.agg.state().book(L, "BTC")
    world.agg.on_message(L, lighter_upd(1, world.lighter_nonce[1], world.lighter_nonce[1] + 1, bids=[("59999", "0")]))
    after = world.agg.state().book(L, "BTC")
    assert before.best_bid == D(59999) and after.best_bid == D(59998)   # old view untouched


# ------------------------------------------------------------------------------------------------ Arcus
def _arcus() -> ArcusAdapter:
    a = ArcusAdapter(["BTC-USD"])
    a.on_connected(T0)
    a.handle(arcus_book("BTC-USD", 10, [("100", "1")], [("101", "1")]), T0)
    return a


def test_arcus_baseline_is_provisional_until_a_contiguous_delta() -> None:
    a = _arcus()
    assert a.books()["BTC-USD"].valid and not a.books()["BTC-USD"].ready
    assert a.book_view("BTC-USD", "BTC") is None                    # NOT_READY while provisional
    r = a.handle(arcus_delta("BTC-USD", 11, [("100", "2")]), T0 + 1)
    assert r.updated == ("BTC-USD",) and a.books()["BTC-USD"].ready
    assert a.book_view("BTC-USD", "BTC").bids[0] == OrderLevel(D(100), D(2))


def test_arcus_strict_seq_plus_one_duplicate_ignored_gap_rebuilds_market() -> None:
    a = _arcus()
    a.handle(arcus_delta("BTC-USD", 11), T0)
    dup = a.handle(arcus_delta("BTC-USD", 11, [("100", "9")]), T0)
    assert dup.updated == () and a.books()["BTC-USD"].bids[D(100)] == D(1)   # never applied twice
    gap = a.handle(arcus_delta("BTC-USD", 13), T0)
    # Sprint 5A: a gap rebuilds ONLY that market in place (unsubscribe -> subscribe), no full reconnect
    assert not gap.reconnect and gap.error and gap.invalidated == ("BTC-USD",)
    assert [m["type"] for m in gap.outgoing] == ["unsubscribe", "unsubscribe", "subscribe", "subscribe"]
    assert not a.books()["BTC-USD"].valid and a.markets["BTC-USD"].gaps == 1


def test_arcus_first_delta_skip_rebuilds_from_l2orderbook_with_buffer() -> None:
    a = _arcus()
    r = a.handle(arcus_delta("BTC-USD", 13, [("99", "1")]), T0 + 1)          # live 2026-11-27: first delta skips ids
    assert not r.reconnect and r.invalidated == ("BTC-USD",) and a.markets["BTC-USD"].baseline_gaps == 1
    a.handle(arcus_delta("BTC-USD", 14, [("98", "1")]), T0 + 2)              # buffered
    r = a.handle(arcus_hb("BTC-USD", 12, [("100", "1")], [("101", "1")]), T0 + 3)   # snapshot at 12 -> 13,14 apply
    assert r.updated == ("BTC-USD",) and a.books()["BTC-USD"].ready and a.books()["BTC-USD"].seq == 14
    assert set(a.books()["BTC-USD"].bids) == {D(100), D(99), D(98)}


def test_arcus_heartbeat_mismatch_invalidates_and_rebuilds_market() -> None:
    a = _arcus()
    a.handle(arcus_delta("BTC-USD", 11), T0)
    r = a.handle(arcus_hb("BTC-USD", 11, [("100", "5")], [("101", "1")]), T0 + 1)
    assert not r.reconnect and r.outgoing and not a.books()["BTC-USD"].valid and a.markets["BTC-USD"].hb_mismatch == 1


def test_arcus_rejects_bad_levels_on_both_paths() -> None:
    a = ArcusAdapter(["BTC-USD"])
    r = a.handle(arcus_book("BTC-USD", 1, [("-1", "1")], [("101", "1")]), T0)
    assert r.invalidated == ("BTC-USD",) and r.outgoing and not a.books()["BTC-USD"].valid
    a = _arcus()
    r = a.handle(arcus_delta("BTC-USD", 11, [("100", "-2")]), T0)
    assert r.invalidated == ("BTC-USD",) and r.outgoing and not a.books()["BTC-USD"].valid


# ------------------------------------------------------------------------------------------------ Hyperliquid
def _hl() -> HyperliquidAdapter:
    h = HyperliquidAdapter(["BTC", "io:NVDA"])
    h.on_connected(T0)
    h.handle(hl_snap("BTC", [("100", "1")], [("101", "1")]), T0)
    h.handle(hl_snap("io:NVDA", [("150", "1")], [("151", "1")]), T0)
    return h


def test_hl_single_connection_subscribes_every_coin_and_uses_json_ping() -> None:
    h = HyperliquidAdapter(["BTC", "io:NVDA"])
    subs = h.on_connected(T0)
    l2 = [m["subscription"] for m in subs if m["subscription"]["type"] == "l2"]
    assert l2 == [{"type": "l2", "c": "BTC"}, {"type": "l2", "c": "io:NVDA"}]
    assert h.keepalive.json_ping_message == '{"method": "ping"}' and h.keepalive.watchdog_ms == 15_000


def test_hl_multiplex_routes_snapshots_and_diffs_by_coin() -> None:
    h = _hl()
    r = h.handle(hl_diff("io:NVDA", T0 + 1, bids=[("150.5", "3")]), T0 + 1)
    assert "io:NVDA" in r.updated
    assert h.books()["io:NVDA"].bids == {D(150): D(1), D("150.5"): D(3)}
    assert h.books()["BTC"].bids == {D(100): D(1)}                    # untouched
    diff = {"c": "BTC", "t": T0 + 2, "l": [[{"p": "100", "s": "7"}], []], "r": [[], []]}
    co = zlib.compressobj(wbits=-15)
    payload = base64.b64encode(co.compress(json.dumps(diff).encode()) + co.flush()).decode()
    h.handle({"channel": "l2", "data": {"c": payload}}, T0 + 2)        # compressed: routed after decoding
    assert h.books()["BTC"].bids[D(100)] == D(7) and h.books()["io:NVDA"].bids[D(150)] == D(1)
    r = h.handle(hl_diff("ETH", T0 + 3, bids=[("1", "1")]), T0 + 3)
    assert h.unrouted == 1 and r.events[0][0] == "unrouted"


def test_hl_snapshot_non_positive_price_is_blocked_for_that_coin_only() -> None:
    h = _hl()
    r = h.handle(hl_snap("BTC", [("0", "1")], [("101", "1")]), T0 + 1)
    assert r.invalidated == ("BTC",) and r.error and not h.books()["BTC"].valid
    assert r.outgoing == ({"method": "unsubscribe", "subscription": {"type": "l2", "c": "BTC"}},
                          {"method": "subscribe", "subscription": {"type": "l2", "c": "BTC"}})
    assert h.books()["io:NVDA"].ready                                  # other coin on the same socket unaffected
    for bad in ([("-5", "1")], [("100", "-1")], [("100", "0")]):
        h2 = _hl()
        h2.handle(hl_snap("BTC", bad, [("101", "1")]), T0 + 1)
        assert not h2.books()["BTC"].valid


def test_hl_diff_validation_and_resync_drops_until_snapshot() -> None:
    h = _hl()
    r = h.handle(hl_diff("BTC", T0 + 1, asks=[("-101", "1")]), T0 + 1)
    assert r.invalidated == ("BTC",) and not h.books()["BTC"].valid
    assert h.books()["BTC"].bids == {}                                 # never half-applied
    h.handle(hl_diff("BTC", T0 + 2, bids=[("100", "3")]), T0 + 2)      # dropped while awaiting the snapshot
    assert h.coins["BTC"].dropped_while_resyncing == 1 and not h.books()["BTC"].valid
    h.handle(hl_snap("BTC", [("100", "1")], [("101", "1")]), T0 + 3)
    assert h.books()["BTC"].ready
    for bad in (hl_diff("BTC", T0 + 4, bids=[("100", "-1")]), hl_diff("BTC", T0 + 4, rb=[5]),
                hl_diff("BTC", T0 + 4, bids=[("102", "1")])):          # negative size / bad index / crossed
        h3 = _hl()
        assert h3.handle(bad, T0 + 4).invalidated == ("BTC",)


def test_hl_diff_remove_by_index_then_upsert() -> None:
    h = _hl()
    h.handle(hl_diff("BTC", T0 + 1, bids=[("99", "2"), ("98", "1")]), T0 + 1)
    h.handle(hl_diff("BTC", T0 + 2, rb=[0], bids=[("99", "0")]), T0 + 2)   # remove best (100), delete 99 by size 0
    assert h.books()["BTC"].bids == {D(98): D(1)}


def test_hl_activeassetctx_funding_and_oracle_are_decimal() -> None:
    h = _hl()
    r = h.handle({"channel": "activeAssetCtx", "data": {"coin": "BTC", "ctx": {"funding": "-0.0000003407",
                                                                               "oraclePx": "60010.5"}}}, T0)
    assert r.funding == (("BTC", D("-0.0000003407"), "hl.activeAssetCtx.funding"),)
    assert r.oracle == (("BTC", D("60010.5"), "hl.activeAssetCtx.oraclePx"),)


# ------------------------------------------------------------------------------------------------ Lighter
def _lt() -> LighterAdapter:
    lt = LighterAdapter({1: "BTC", 110: "NVDA"})
    lt.on_connected(T0)
    lt.handle(lighter_snap(1, 100, [("100", "1")], [("101", "1")]), T0)
    lt.handle(lighter_snap(110, 200, [("150", "1")], [("151", "1")]), T0)
    return lt


def test_lighter_native_ping_only_never_json_ping() -> None:
    lt = _lt()
    assert lt.keepalive.native_ping_interval_s == 20 and lt.keepalive.json_ping_message is None
    assert lt.keepalive.json_ping_interval_ms is None
    lt.handle(lighter_upd(1, 999, 1_000), T0)                          # gap -> resubscribe frames
    assert all(m["type"] in ("subscribe", "unsubscribe") for m in lt.sent_messages)
    assert not any("ping" in json.dumps(m) for m in lt.sent_messages)


def test_lighter_snapshot_seeds_nonce_and_begin_nonce_chain_with_skips() -> None:
    lt = _lt()
    assert lt.books()["BTC"].seq == 100
    r = lt.handle(lighter_upd(1, 100, 137, bids=[("100", "4")]), T0 + 1)  # nonce jumps (global counter): fine
    assert r.updated == ("BTC",) and lt.books()["BTC"].bids[D(100)] == D(4) and lt.books()["BTC"].seq == 137
    lt.handle(lighter_upd(1, 137, 150, asks=[("101", "0"), ("102", "2")]), T0 + 2)
    assert lt.books()["BTC"].asks == {D(102): D(2)}


def test_lighter_begin_nonce_gap_invalidates_only_that_market_and_resubscribes() -> None:
    lt = _lt()
    r = lt.handle(lighter_upd(1, 101, 120, bids=[("100", "9")]), T0 + 1)  # begin 101 != previous nonce 100
    assert r.invalidated == ("BTC",) and r.error and not r.reconnect
    assert r.outgoing == ({"type": "unsubscribe", "channel": "order_book/1"},
                          {"type": "subscribe", "channel": "order_book/1"})
    assert not lt.books()["BTC"].valid and lt.markets[1].gaps == 1
    assert lt.books()["NVDA"].ready                                     # other market untouched
    lt.handle(lighter_upd(1, 120, 130), T0 + 2)                         # dropped until the new snapshot
    assert lt.markets[1].dropped_while_resyncing == 1
    lt.handle(lighter_snap(1, 500, [("100", "1")], [("101", "1")]), T0 + 3)
    assert lt.books()["BTC"].ready and lt.books()["BTC"].seq == 500


def test_lighter_resubscribe_storm_requests_reconnect() -> None:
    lt = _lt()
    res = None
    for i in range(6):
        lt.handle(lighter_snap(1, 100, [("100", "1")], [("101", "1")]), T0 + i)
        res = lt.handle(lighter_upd(1, 1, 2), T0 + i)
    assert res is not None and res.reconnect


def test_lighter_malformed_and_crossed_updates_resync() -> None:
    for bad in (lighter_upd(1, 100, 101, bids=[("102", "1")]), lighter_upd(1, 100, 101, asks=[("101", "-1")]),
                {**lighter_upd(1, 100, 101), "order_book": {**lighter_upd(1, 100, 101)["order_book"], "nonce": "x"}}):
        lt = _lt()
        r = lt.handle(bad, T0 + 1)
        assert r.invalidated == ("BTC",) and not lt.books()["BTC"].valid


def test_lighter_market_stats_percent_funding_and_index_price() -> None:
    lt = _lt()
    r = lt.handle({"channel": "market_stats:1", "type": "update/market_stats",
                   "market_stats": {"index_price": "60001.2", "mark_price": "60003.0",
                                    "current_funding_rate": "0.0012"}}, T0)
    assert r.funding == (("BTC", D("0.000012"), "lighter.market_stats.current_funding_rate"),)
    assert r.oracle == (("BTC", D("60001.2"), "lighter.market_stats.index_price"),)


@pytest.mark.skipif(not LIVE_SAMPLE.exists(), reason="phase0 live capture fixture not present")
def test_lighter_replay_of_live_capture_has_zero_gaps() -> None:
    """Read-only replay of the Sprint 3A live capture (2026-12-01, BTC=1 / NVDA=110)."""
    msgs = [loads(json.loads(line)["raw"]) for line in LIVE_SAMPLE.read_text().splitlines() if line.strip()]
    lt = LighterAdapter({1: "BTC", 110: "NVDA"})
    lt.on_connected(T0)
    out = []
    for i, m in enumerate(msgs):
        out += list(lt.handle(m, T0 + i).outgoing)
    assert out == []
    for st in lt.markets.values():
        assert st.gaps == 0 and st.updates > 50 and st.book.ready and st.index_price is not None
        assert max(st.book.bids) < min(st.book.asks)


def test_world_fixture_all_healthy(world: World) -> None:
    st = world.agg.state()
    assert all(h is VenueHealth.HEALTHY for h in st.health.values()) and len(st.health) == 6
    assert {v for v, _s in st.books} == {A, H, L}
