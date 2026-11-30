"""(3) Core three-venue fault isolation: one venue down/stale masks exactly the 2 pairs containing it."""
from __future__ import annotations

import warnings
from decimal import Decimal

import pytest

from conftest import A, H, L, World, lighter_upd
from trader_core.evaluator import evaluate_all
from trader_core.models import PAIR_ARCUS_HL, PAIR_ARCUS_LIGHTER, PAIR_HL_LIGHTER, ALL_PAIRS, VenueHealth, VenueId

Q = [Decimal(500)]
LIGHTER_PAIRS = {PAIR_ARCUS_LIGHTER, PAIR_HL_LIGHTER}


def _pairs_out(w: World, sym: str) -> frozenset:
    return evaluate_all(w.agg.state(), w.registry, Q).pairs_with_output(sym)


def test_all_three_pairs_produce_when_all_venues_healthy(world: World) -> None:
    for sym in ("BTC", "NVDA"):
        assert _pairs_out(world, sym) == frozenset(ALL_PAIRS)
        assert set(world.agg.active_pairs(sym)) == set(ALL_PAIRS)


@pytest.mark.parametrize("failure", ["disconnect", "stale", "forced", "error_streak", "adapter_exception"])
def test_lighter_failure_masks_only_lighter_pairs(failure: str) -> None:
    w = World(max_staleness_ms=2_000)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        if failure == "disconnect":
            w.agg.on_disconnected(L, "socket closed")
            expected = VenueHealth.UNHEALTHY
        elif failure == "stale":
            w.clock.advance(2_500)
            w.tick_arcus()
            w.tick_hl()                                     # Arcus + HL re-proven, Lighter silent on its books
            w.agg.on_message(L, {"channel": "trade:1", "type": "update/trade", "trades": []})   # alive, not proven
            expected = VenueHealth.STALE
        elif failure == "forced":
            w.agg.force_unhealthy(L, "operator")
            expected = VenueHealth.UNHEALTHY
        elif failure == "error_streak":
            for i in range(5):
                n = w.lighter_nonce[1]
                w.agg.on_message(L, {"error": {"code": 30005, "message": f"x{i}"}})
            expected = VenueHealth.UNHEALTHY
            assert n == w.lighter_nonce[1]
        else:
            def boom(msg: dict, recv_ms: int) -> None:
                raise RuntimeError("adapter bug")
            w.lighter.handle = boom                          # type: ignore[method-assign]
            res = w.agg.on_message(L, lighter_upd(1, 1, 2))   # must NOT raise
            assert res.reconnect and res.error
            expected = VenueHealth.NOT_READY
        st = w.agg.state()
        for sym in ("BTC", "NVDA"):
            assert st.leg_health(L, sym) is expected
            assert st.leg_health(A, sym) is VenueHealth.HEALTHY and st.leg_health(H, sym) is VenueHealth.HEALTHY
            res = evaluate_all(st, w.registry, Q)
            assert res.pairs_with_output(sym) == frozenset({PAIR_ARCUS_HL})          # ARCUS↔HL keeps producing
            masked = {p for s, p, _why in res.masked if s == sym}
            assert masked == LIGHTER_PAIRS                                            # exactly the 2 Lighter pairs
            assert all(o.net_bps is not None for o in res.opportunities if o.canonical_symbol == sym)
            assert set(w.agg.active_pairs(sym)) == {PAIR_ARCUS_HL}


def test_recovery_after_reconnect_and_fresh_snapshot() -> None:
    w = World()
    w.agg.on_disconnected(L, "drop")
    assert _pairs_out(w, "BTC") == frozenset({PAIR_ARCUS_HL})
    w.agg.on_connected(L)
    w.lighter_nonce = {1: 9_000, 110: 9_001}
    w._snapshots()                                   # fresh snapshots on every venue (Arcus duplicate frames ignored)
    assert _pairs_out(w, "BTC") == frozenset(ALL_PAIRS)


@pytest.mark.parametrize("down", [VenueId.ARCUS, VenueId.HYPERLIQUID])
def test_isolation_is_symmetric_for_every_venue(down: VenueId) -> None:
    w = World()
    w.agg.on_disconnected(down)
    survivors = frozenset(p for p in ALL_PAIRS if not p.contains(down))
    assert len(survivors) == 1
    for sym in ("BTC", "NVDA"):
        assert _pairs_out(w, sym) == survivors


def test_single_market_gap_on_lighter_masks_only_that_symbol() -> None:
    w = World()
    res = w.agg.on_message(L, lighter_upd(1, 12345, 12350))            # BTC gap only
    assert res.outgoing and res.invalidated == ("BTC",)
    assert _pairs_out(w, "BTC") == frozenset({PAIR_ARCUS_HL})
    assert _pairs_out(w, "NVDA") == frozenset(ALL_PAIRS)
