"""Sprint 5A (1a): MAX_CONSECUTIVE_LOSSES is judged on NET realised PnL after explicit fees (never gross)."""
from __future__ import annotations

from decimal import Decimal

import pytest

from conftest import A, L, T0, World
from paper_harness import H, Rig
from trader_core.coordinator import GroupStatus
from trader_core.models import PAIR_ARCUS_HL, PAIR_ARCUS_LIGHTER, TradeIntent
from trader_core.risk import PortfolioState, RejectCode, RiskEngine, RiskLimits, RoundTripResult

D = Decimal


def _intent() -> TradeIntent:
    return TradeIntent("i-1", "BTC", PAIR_ARCUS_LIGHTER, A, L, D(500), D(500), D(2), D(1), T0)


def test_gross_winner_net_loser_counts_as_a_loss() -> None:
    r = RoundTripResult("g1", gross_pnl_usd=D("0.40"), explicit_fees_usd=D("0.55"))
    assert r.gross_pnl_usd > 0 and r.net_pnl_usd == D("-0.15") and r.is_loss


@pytest.mark.parametrize("gross,fees,loss", [("1", "0.5", False), ("0.5", "0.5", False), ("0.5", "0.51", True),
                                             ("-1", "-2", False), ("-1", "0", True), ("0", "-0.01", False)])
def test_loss_is_net_strictly_negative(gross: str, fees: str, loss: bool) -> None:
    assert RoundTripResult("g", D(gross), D(fees)).is_loss is loss          # break-even net = not a loss; rebates count


def test_round_trip_result_refuses_float() -> None:
    with pytest.raises(TypeError):
        RoundTripResult("g", 0.4, D(0))                                    # type: ignore[arg-type]
    with pytest.raises(TypeError):
        RoundTripResult("g", D(0), D("NaN"))


def test_streak_counts_net_losses_and_resets_on_net_non_negative(world: World) -> None:
    eng = RiskEngine(RiskLimits(max_consecutive_losses=2), world.registry)
    assert eng.record_round_trip(RoundTripResult("a", D("0.40"), D("0.55"))) == 1     # gross>0, net<0 → loss
    assert eng.evaluate(_intent(), world.agg.state(), PortfolioState()).approved
    assert eng.record_round_trip(RoundTripResult("b", D("0.10"), D("0.20"))) == 2
    d = eng.evaluate(_intent(), world.agg.state(), PortfolioState())
    assert not d.approved and d.reject_reasons == (RejectCode.MAX_CONSECUTIVE_LOSSES.value,)
    assert eng.record_round_trip(RoundTripResult("c", D("0.30"), D("0.30"))) == 0      # net 0 → streak reset
    assert eng.evaluate(_intent(), world.agg.state(), PortfolioState()).approved
    assert [x.group_id for x in eng.round_trips] == ["a", "b", "c"]
    eng.record_round_trip(RoundTripResult("d", D("-1"), D("0")))
    eng.reset_loss_streak()
    assert eng.consecutive_losses == 0


def test_gross_only_accounting_would_have_missed_the_streak(world: World) -> None:
    """Regression: three gross winners eaten by fees trip the breaker (a gross-based counter would stay at 0)."""
    eng = RiskEngine(RiskLimits(max_consecutive_losses=3), world.registry)
    trips = [RoundTripResult(f"g{i}", D("0.25"), D("0.60")) for i in range(3)]
    for t in trips:
        eng.record_round_trip(t)
    assert sum(1 for t in trips if t.gross_pnl_usd < 0) == 0 and eng.consecutive_losses == 3
    assert RejectCode.MAX_CONSECUTIVE_LOSSES.value in eng.evaluate(_intent(), world.agg.state(),
                                                                   PortfolioState()).reject_reasons


def test_portfolio_streak_and_engine_streak_take_the_max(world: World) -> None:
    eng = RiskEngine(RiskLimits(max_consecutive_losses=2), world.registry)
    assert not eng.evaluate(_intent(), world.agg.state(), PortfolioState(consecutive_losses=2)).approved
    eng.record_round_trip(RoundTripResult("a", D(1), D(2)))
    eng.record_round_trip(RoundTripResult("b", D(1), D(2)))
    assert not eng.evaluate(_intent(), world.agg.state(), PortfolioState(consecutive_losses=0)).approved


def _round_trip(r: Rig) -> object:
    gid = r.co.open(r.opp("BTC", PAIR_ARCUS_HL, H)).group_id
    r.run(2_000)
    assert r.co.close(gid)
    r.run(3_000)
    g = r.co.groups[gid]
    assert g.status is GroupStatus.CLOSED
    return g


def test_coordinator_records_net_round_trip_into_risk_engine() -> None:
    r = Rig()
    g = _round_trip(r)
    gross, fees = r.co.group_pnl_breakdown(g)
    assert fees > 0 and r.co.group_realized_pnl(g) == gross - fees
    assert len(r.risk.round_trips) == 1
    rt = r.risk.round_trips[0]
    assert rt.group_id == g.group_id and rt.gross_pnl_usd == gross and rt.explicit_fees_usd == fees
    assert r.risk.consecutive_losses == (1 if gross - fees < 0 else 0) == r.co.consecutive_losses
    assert r.co.portfolio().consecutive_losses == r.risk.consecutive_losses
    rows = [e for e in r.co.events if e[2] == "round_trip" and e[1] == g.group_id]
    assert len(rows) == 1 and f"net={gross - fees}" in rows[0][3]


def test_coordinator_gross_positive_net_negative_trips_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    r = Rig(limits=RiskLimits(max_consecutive_losses=1))
    monkeypatch.setattr(r.co, "group_pnl_breakdown", lambda g: (D("0.40"), D("0.55")))
    _round_trip(r)
    assert r.risk.consecutive_losses == 1 and r.risk.round_trips[-1].gross_pnl_usd > 0
    res = r.co.open(r.opp("BTC", PAIR_ARCUS_HL, H))
    assert not res.approved and RejectCode.MAX_CONSECUTIVE_LOSSES.value in res.reason


def test_coordinator_net_winner_resets_streak(monkeypatch: pytest.MonkeyPatch) -> None:
    r = Rig(limits=RiskLimits(max_consecutive_losses=5))
    r.risk.record_round_trip(RoundTripResult("old", D(0), D(1)))
    monkeypatch.setattr(r.co, "group_pnl_breakdown", lambda g: (D("0.60"), D("0.55")))
    _round_trip(r)
    assert r.risk.consecutive_losses == 0 and r.co.consecutive_losses == 0
