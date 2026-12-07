"""Sprint 6B: cross-venue mid divergence hard breaker (frozen / halted venue book -> fake arbitrage signal)."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest

from conftest import A, H, L, T0, World
from trader_core.models import PAIR_ARCUS_LIGHTER, TradeIntent
from trader_core.risk import LAYER, PortfolioState, RejectCode, RiskEngine, RiskLimits


def _intent(**kw) -> TradeIntent:
    it = TradeIntent("i-1", "BTC", PAIR_ARCUS_LIGHTER, A, L, D(500), D(500), D(2), D(1), T0)
    return replace(it, **kw) if kw else it


def _mid_diff_bps(a: D, b: D) -> D:
    return abs(a - b) / ((a + b) / 2) * 10_000


def test_default_limit_is_100_bps_and_validated() -> None:
    assert RiskLimits().max_cross_venue_mid_diff_bps == D(100)
    for bad in (D(0), D(-1), D("NaN"), D("Infinity")):
        with pytest.raises(ValueError):
            RiskLimits(max_cross_venue_mid_diff_bps=bad)
    with pytest.raises(ValueError):
        RiskLimits(max_cross_venue_mid_diff_bps=100)          # type: ignore[arg-type]  (int, not Decimal)
    assert RiskLimits(max_cross_venue_mid_diff_bps=D("250")).max_cross_venue_mid_diff_bps == D(250)


def test_frozen_leg_divergence_rejects_new_open() -> None:
    w = World(px={A: "60000", H: "60000", L: "60800"})       # Lighter book frozen ~132 bps away
    eng = RiskEngine(RiskLimits(), w.registry)
    d = eng.evaluate(_intent(), w.agg.state(), PortfolioState())
    assert not d.approved and "CROSS_VENUE_MID_DIVERGENCE" in d.reject_reasons
    assert LAYER[RejectCode.CROSS_VENUE_MID_DIVERGENCE] == "pair"
    assert _mid_diff_bps(D(60000), D(60800)) > 100
    assert any("bps > 100 bps" in x for x in d.details)


def test_within_limit_is_approved_and_formula_is_exact() -> None:
    w = World(px={A: "60000", H: "60000", L: "60500"})       # ~83 bps
    eng = RiskEngine(RiskLimits(), w.registry)
    assert eng.evaluate(_intent(), w.agg.state(), PortfolioState()).approved
    # exact boundary: the check is strictly ">" with diff = |mid_a - mid_b| / ((mid_a + mid_b) / 2) * 10000
    exact = _mid_diff_bps(D(60000), D(60500))
    assert eng.check_opportunity("BTC", A, L, w.agg.state()) is None
    at = RiskEngine(RiskLimits(max_cross_venue_mid_diff_bps=exact), w.registry)
    assert at.check_opportunity("BTC", A, L, w.agg.state()) is None
    below = RiskEngine(RiskLimits(max_cross_venue_mid_diff_bps=exact - D("0.0001")), w.registry)
    assert below.check_opportunity("BTC", A, L, w.agg.state()) is not None


def test_closing_intent_is_never_blocked_by_divergence() -> None:
    w = World(px={A: "60000", H: "60000", L: "70000"})
    eng = RiskEngine(RiskLimits(), w.registry)
    d = eng.evaluate(_intent(opens_position=False), w.agg.state(), PortfolioState())
    assert "CROSS_VENUE_MID_DIVERGENCE" not in d.reject_reasons
    rr = eng.evaluate_risk_reducing("c-1", venue=L, symbol="BTC", exposure_before=D(1), delta=D(-1),
                                    aggregator_state=w.agg.state())
    assert "CROSS_VENUE_MID_DIVERGENCE" not in rr.reject_reasons


def test_configurable_limit_admits_wider_basis() -> None:
    w = World(px={A: "60000", H: "60000", L: "60800"})
    eng = RiskEngine(RiskLimits(max_cross_venue_mid_diff_bps=D(200)), w.registry)
    assert "CROSS_VENUE_MID_DIVERGENCE" not in eng.evaluate(_intent(), w.agg.state(), PortfolioState()).reject_reasons
