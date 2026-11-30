"""Sprint 4B: Hyperliquid STALE is driven by connection / activeAssetCtx freshness, never by an idle order book.

A quiet HL book (no l2 diff for 30 s+) stays HEALTHY while ~1 Hz ``activeAssetCtx`` frames (or pongs) keep proving
the connection; only connection silence makes it STALE (> max_staleness 2 s) and then UNHEALTHY (> 15 s watchdog).
"""
from __future__ import annotations

from conftest import H, World
from trader_core.models import VenueHealth


def _ctx(coin: str) -> dict:
    return {"channel": "activeAssetCtx", "data": {"coin": coin, "ctx": {"funding": "0.0000125", "oraclePx": "1000.5"}}}


def test_quiet_book_with_ctx_frames_stays_healthy_for_30s() -> None:
    w = World()
    for _ in range(35):                                  # 35 s, no l2 frame at all, one ctx frame per coin per second
        w.clock.advance(1_000)
        w.agg.on_message(H, _ctx("BTC"))
        w.agg.on_message(H, _ctx("io:NVDA"))
        assert w.agg.health(H, "BTC") is VenueHealth.HEALTHY
        assert w.agg.health(H, "NVDA") is VenueHealth.HEALTHY
    assert w.agg.state().book(H, "BTC") is not None


def test_ctx_for_one_coin_proves_the_whole_connection() -> None:
    """The proof is per CONNECTION (HL multiplexes every coin on one socket): a ctx frame for BTC re-proves NVDA."""
    w = World()
    for _ in range(10):
        w.clock.advance(1_000)
        w.agg.on_message(H, _ctx("BTC"))
    assert w.agg.health(H, "NVDA") is VenueHealth.HEALTHY


def test_connection_silence_goes_stale_then_unhealthy() -> None:
    w = World()
    w.clock.advance(2_001)                               # > max_staleness 2 s with no frame of any kind
    assert w.agg.health(H, "BTC") is VenueHealth.STALE
    w.agg.on_message(H, _ctx("BTC"))                     # connection proven again -> fresh
    assert w.agg.health(H, "BTC") is VenueHealth.HEALTHY
    w.clock.advance(15_001)                              # > 15 s watchdog
    assert w.agg.health(H, "BTC") is VenueHealth.UNHEALTHY


def test_pong_also_proves_connection_but_ctx_is_the_1hz_source() -> None:
    w = World()
    w.clock.advance(1_900)
    w.agg.on_message(H, {"channel": "pong"})
    w.clock.advance(1_900)
    assert w.agg.health(H, "BTC") is VenueHealth.HEALTHY
