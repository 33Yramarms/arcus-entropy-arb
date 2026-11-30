"""Shared builders: registry with BTC / NVDA on all three venues and frame builders using the VERIFIED field names
(Arcus l2OrderbookUpdates / l2Orderbook, HL l2 WsBook / WsL2Diff, Lighter order_book). Spec numbers below are test
fixtures (Arcus BTC/NVDA values mirror phase0_probe tests; Lighter BTC 5/1 decimals and $10 minimum are live-verified).
Sprint 4A: the Lighter NVDA spec is the LIVE-MEASURED one (orderBookDetails 2026-12-01: price_decimals 3 -> tick 0.001,
size_decimals 3 -> lot 0.001, min_quote_amount 10, market_id 110; see config/instruments.json and
tests/fixtures/rest_specs_trimmed.json) — the Sprint 3B fabricated tick 0.01 is gone. Arcus NVDA market_id 9 below is a
TEST-ONLY routing id (live: 28); the production registry is built from config/instruments.json."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from trader_core.adapters import ArcusAdapter, HyperliquidAdapter, LighterAdapter
from trader_core.aggregator import MultiVenueAggregator, VenueRuntimeConfig
from trader_core.clock import FakeClock
from trader_core.models import AssetClass, CanonicalInstrument, VenueId, VenueInstrument
from trader_core.registry import InstrumentRegistry, hl_steps

D = Decimal
A, H, L = VenueId.ARCUS, VenueId.HYPERLIQUID, VenueId.LIGHTER
T0 = 1_800_000_000_000


def make_registry(lighter_tier: str = "standard") -> InstrumentRegistry:
    reg = InstrumentRegistry(lighter_tier)
    btc_tick, btc_lot = hl_steps(5)
    nv_tick, nv_lot = hl_steps(3)
    reg.register(CanonicalInstrument("BTC", AssetClass.CRYPTO, (
        VenueInstrument(A, "BTC-USD", "USD", D(1), D("0.1"), D("0.00000001"), D(5), market_id=1, fee_class="crypto"),
        VenueInstrument(H, "BTC", "USDC", D(1), btc_tick, btc_lot, D(10), fee_class="core"),
        VenueInstrument(L, "BTC", "USDC", D(1), D("0.1"), D("0.00001"), D(10), market_id=1),
    )))
    reg.register(CanonicalInstrument("NVDA", AssetClass.US_EQUITY_ETF, (
        VenueInstrument(A, "NVDA-USD", "USD", D(1), D("0.01"), D("0.0000001"), D(5), market_id=9, fee_class="equity"),
        VenueInstrument(H, "io:NVDA", "USDC", D(1), nv_tick, nv_lot, D(10), fee_class="io"),
        VenueInstrument(L, "NVDA", "USDC", D(1), D("0.001"), D("0.001"), D(10), market_id=110),   # live 2026-12-01
    )))
    return reg


# ------------------------------------------------------------------------------------------------ frame builders
def arcus_book(market: str, seq: int, bids: list[tuple[str, str]], asks: list[tuple[str, str]], *,
               typ: str = "subscribed", channel: str = "l2OrderbookUpdates", ts_us: int = T0 * 1000) -> dict[str, Any]:
    return {"type": typ, "channel": channel, "id": market,
            "contents": {"bids": [[p, s] for p, s in bids], "asks": [[p, s] for p, s in asks],
                         "lastSequenceId": seq, "timestamp": ts_us}}


def arcus_delta(market: str, seq: int, bids: list[tuple[str, str]] | None = None,
                asks: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    return arcus_book(market, seq, bids or [], asks or [], typ="channel_data")


def arcus_hb(market: str, seq: int, bids: list[tuple[str, str]], asks: list[tuple[str, str]]) -> dict[str, Any]:
    return arcus_book(market, seq, bids, asks, typ="channel_data", channel="l2Orderbook")


def hl_snap(coin: str, bids: list[tuple[str, str]], asks: list[tuple[str, str]], t: int = T0) -> dict[str, Any]:
    return {"channel": "l2", "data": {"s": {"coin": coin, "time": t, "levels": [
        [{"px": p, "sz": s, "n": 1} for p, s in bids], [{"px": p, "sz": s, "n": 1} for p, s in asks]]}}}


def hl_diff(coin: str, t: int, bids: list[tuple[str, str]] | None = None, asks: list[tuple[str, str]] | None = None,
            rb: list[int] | None = None, ra: list[int] | None = None) -> dict[str, Any]:
    return {"channel": "l2", "data": {"u": {"c": coin, "t": t, "l": [[{"p": p, "s": s} for p, s in bids or []],
                                                                     [{"p": p, "s": s} for p, s in asks or []]],
                                            "r": [rb or [], ra or []]}}}


def lt_levels(rows: list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"price": p, "size": s} for p, s in rows]


def lighter_snap(mid: int, nonce: int, bids: list[tuple[str, str]], asks: list[tuple[str, str]]) -> dict[str, Any]:
    return {"channel": f"order_book:{mid}", "type": "subscribed/order_book", "timestamp": T0,
            "order_book": {"code": 0, "bids": lt_levels(bids), "asks": lt_levels(asks), "offset": 5, "nonce": nonce,
                           "begin_nonce": 0, "last_updated_at": T0 * 1000}}


def lighter_upd(mid: int, begin: int, nonce: int, bids: list[tuple[str, str]] | None = None,
                asks: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    return {"channel": f"order_book:{mid}", "type": "update/order_book", "timestamp": T0,
            "order_book": {"code": 0, "bids": lt_levels(bids or []), "asks": lt_levels(asks or []), "offset": 7,
                           "nonce": nonce, "begin_nonce": begin, "last_updated_at": T0 * 1000}}


DEEP = "50"


def ladder(best: str, step: str, n: int = 5, size: str = DEEP, down: bool = True) -> list[tuple[str, str]]:
    b, s = D(best), D(step)
    return [(str(b - s * i if down else b + s * i), size) for i in range(n)]


class World:
    """Three venues connected and fed with healthy books for BTC and NVDA (FakeClock)."""

    def __init__(self, lighter_tier: str = "standard", px: dict[VenueId, str] | None = None,
                 nv_px: dict[VenueId, str] | None = None, max_staleness_ms: int = 2_000) -> None:
        self.clock = FakeClock(T0)
        self.registry = make_registry(lighter_tier)
        self.arcus = ArcusAdapter(["BTC-USD", "NVDA-USD"])
        self.hl = HyperliquidAdapter(["BTC", "io:NVDA"])
        self.lighter = LighterAdapter({1: "BTC", 110: "NVDA"})
        cfg = {v: VenueRuntimeConfig(max_staleness_ms=max_staleness_ms) for v in VenueId}
        self.agg = MultiVenueAggregator(self.clock, self.registry, {A: self.arcus, H: self.hl, L: self.lighter}, cfg)
        for v in VenueId:
            self.agg.on_connected(v)
        self.btc = px or {A: "60000", H: "60000", L: "60000"}
        self.nv = nv_px or {A: "1000", H: "1000", L: "1000"}
        self.arcus_seq = {"BTC-USD": 100, "NVDA-USD": 500}
        self.lighter_nonce = {1: 1_000, 110: 1_001}
        self._snapshots()

    def _snapshots(self) -> None:
        for mk, sym_px, step in (("BTC-USD", self.btc, "1"), ("NVDA-USD", self.nv, "0.01")):
            mid = D(sym_px[A])
            seq = self.arcus_seq[mk]
            self.agg.on_message(A, arcus_book(mk, seq, ladder(str(mid - D(step)), step),
                                              ladder(str(mid + D(step)), step, down=False)))
            self.arcus_seq[mk] = seq + 1
            self.agg.on_message(A, arcus_delta(mk, seq + 1, [(str(mid - D(step) * 10), "1")]))   # proves baseline
        for coin, sym_px, step in (("BTC", self.btc, "1"), ("io:NVDA", self.nv, "0.01")):
            mid = D(sym_px[H])
            self.agg.on_message(H, hl_snap(coin, ladder(str(mid - D(step)), step),
                                           ladder(str(mid + D(step)), step, down=False)))
        for mid_id, sym_px, step in ((1, self.btc, "1"), (110, self.nv, "0.01")):
            mid = D(sym_px[L])
            self.agg.on_message(L, lighter_snap(mid_id, self.lighter_nonce[mid_id], ladder(str(mid - D(step)), step),
                                                ladder(str(mid + D(step)), step, down=False)))

    def tick_arcus(self) -> None:
        """One contiguous no-op-ish delta per Arcus market (proves the books current at clock now)."""
        for mk in self.arcus_seq:
            self.arcus_seq[mk] += 1
            self.agg.on_message(A, arcus_delta(mk, self.arcus_seq[mk]))

    def tick_hl(self) -> None:
        self.agg.on_message(H, {"channel": "pong"})

    def tick_lighter(self) -> None:
        for mid_id in self.lighter_nonce:
            n = self.lighter_nonce[mid_id]
            self.lighter_nonce[mid_id] = n + 7                     # global engine counter: per-market numbers skip
            self.agg.on_message(L, lighter_upd(mid_id, n, n + 7))


@pytest.fixture
def world() -> World:
    return World()
