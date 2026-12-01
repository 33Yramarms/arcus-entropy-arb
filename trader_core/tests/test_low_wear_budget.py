"""Sprint 5B: low-wear wear-budget breakers; MAX_CONSECUTIVE_LOSSES stays arbitrage-only."""
from __future__ import annotations

from decimal import Decimal

from conftest import T0, World
from trader_core.clock import utc_yyyymmdd
from trader_core.models import PAIR_ARCUS_LIGHTER, TradeIntent, VenueId
from trader_core.risk import PortfolioState, RejectCode, RiskEngine, RiskLimits, RoundTripResult

D = Decimal
A, L = VenueId.ARCUS, VenueId.LIGHTER


def _intent(ts: int = T0) -> TradeIntent:
    return TradeIntent("i-1", "BTC", PAIR_ARCUS_LIGHTER, A, L, D(500), D(500), D(2), D(1), ts)


def _trip(gid: str, net: str, notional: str = "1000") -> RoundTripResult:
    return RoundTripResult(gid, gross_pnl_usd=D(net), explicit_fees_usd=D(0), entry_notional_usd=D(notional))


def test_utc_yyyymmdd_is_integer_ms_and_utc() -> None:
    assert utc_yyyymmdd(0) == "1970-01-01"
    assert utc_yyyymmdd(1_704_067_200_000) == "2024-01-01"          # 2024-01-01 00:00:00 UTC
    assert utc_yyyymmdd(1_704_067_200_000 - 1) == "2023-12-31"


def test_consecutive_losses_ignored_in_low_wear_but_applied_in_arbitrage() -> None:
    w = World()
    lim = RiskLimits(max_consecutive_losses=3)
    arb = RiskEngine(lim, w.registry)
    assert arb.policy == "arbitrage"
    for i in range(3):
        arb.record_round_trip(_trip(f"a{i}", "-1"), now_ms=T0)
    d = arb.evaluate(_intent(), w.agg.state(), PortfolioState())
    assert not d.approved and RejectCode.MAX_CONSECUTIVE_LOSSES.value in d.reject_reasons

    low = RiskEngine(lim, w.registry)
    low.policy = "low-wear"
    for i in range(5):
        low.record_round_trip(_trip(f"l{i}", "-1", "1000"), now_ms=T0)  # 10 bps wear, under the 15 bps cap
    d2 = low.evaluate(_intent(), w.agg.state(), PortfolioState())
    assert d2.approved
    assert RejectCode.MAX_CONSECUTIVE_LOSSES.value not in d2.reject_reasons


def test_single_round_trip_wear_latches() -> None:
    w = World()
    eng = RiskEngine(RiskLimits(max_single_round_trip_wear_bps=D(15)), w.registry)
    eng.policy = "low-wear"
    # 20 USD wear on 1000 notional = 200 bps > 15
    eng.record_round_trip(_trip("big", "-20", "1000"), now_ms=T0)
    d = eng.evaluate(_intent(), w.agg.state(), PortfolioState())
    assert not d.approved and RejectCode.MAX_SINGLE_ROUND_TRIP_WEAR.value in d.reject_reasons
    eng.record_round_trip(_trip("ok", "1", "1000"), now_ms=T0)
    d2 = eng.evaluate(_intent(), w.agg.state(), PortfolioState())
    assert not d2.approved and RejectCode.MAX_SINGLE_ROUND_TRIP_WEAR.value in d2.reject_reasons


def test_daily_wear_budget_rolls_on_utc_midnight() -> None:
    w = World()
    eng = RiskEngine(RiskLimits(max_daily_wear_budget_usd=D(50),
                                max_single_round_trip_wear_bps=D(10_000)), w.registry)
    eng.policy = "low-wear"
    eng.record_round_trip(_trip("x", "-50", "1000"), now_ms=w.clock.now_ms())
    assert not eng.evaluate(_intent(), w.agg.state(), PortfolioState()).approved
    w.clock.advance(86_400_000)
    w.tick_arcus(); w.tick_hl(); w.tick_lighter()
    assert eng.evaluate(_intent(), w.agg.state(), PortfolioState()).approved
