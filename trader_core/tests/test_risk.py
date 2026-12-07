"""(5) Three-layer pre-trade RiskEngine: every reject code, all-at-once accounting, KillSwitch hard veto."""
from __future__ import annotations

from decimal import Decimal
from types import MappingProxyType

import pytest

from conftest import A, H, L, T0, World
from trader_core.evaluator import evaluate_all
from trader_core.evaluator import BasisStats
from trader_core.models import ALL_PAIRS, PAIR_ARCUS_HL, PAIR_ARCUS_LIGHTER, RiskDecision, TradeIntent
from trader_core.risk import LAYER, KillSwitch, PortfolioState, RejectCode, RiskEngine, RiskLimits

D = Decimal


def _intent(pair=PAIR_ARCUS_LIGHTER, buy=A, sell=L, notional="500", slip="2", ts=T0, sym="BTC",
            sell_notional=None) -> TradeIntent:
    return TradeIntent("i-1", sym, pair, buy, sell, D(notional), D(sell_notional or notional), D(slip), D(1), ts)


def _engine(w: World, **kw) -> RiskEngine:
    return RiskEngine(RiskLimits(**kw), w.registry)


def _flat() -> PortfolioState:
    return PortfolioState()


def test_clean_intent_is_approved(world: World) -> None:
    d = _engine(world).evaluate(_intent(), world.agg.state(), _flat())
    assert d == RiskDecision("i-1", True, (), T0, ())


def test_intent_from_evaluator_opportunity_is_approved(world: World) -> None:
    basis = {(s, p): BasisStats(D(0), D(0), 50) for s in ("BTC", "NVDA") for p in ALL_PAIRS}
    opp = evaluate_all(world.agg.state(), world.registry, [D(500)], basis).arbitrage[0]
    it = TradeIntent.from_opportunity(opp, "opp-1", T0)
    assert _engine(world).evaluate(it, world.agg.state(), _flat()).approved


def test_kill_switch_is_a_hard_veto(world: World) -> None:
    ks = KillSwitch()
    eng = RiskEngine(RiskLimits(), world.registry, ks)
    ks.engage("operator: manual stop")
    ks.engage("second reason ignored")
    d = eng.evaluate(_intent(), world.agg.state(), _flat())
    assert not d.approved and d.reject_reasons == ("KILL_SWITCH",) and "manual stop" in d.details[0]
    ks.release()
    assert eng.evaluate(_intent(), world.agg.state(), _flat()).approved


@pytest.mark.parametrize("case,code", [
    ("not_ready", RejectCode.VENUE_NOT_READY),
    ("stale", RejectCode.VENUE_STALE),
    ("unhealthy", RejectCode.VENUE_UNHEALTHY),
    ("error_streak", RejectCode.VENUE_ERROR_STREAK),
])
def test_venue_layer_codes(case: str, code: RejectCode) -> None:
    w = World(max_staleness_ms=60_000)                      # feed-level staleness lenient: risk applies its own
    eng = _engine(w, max_staleness_ms=2_000, max_consecutive_venue_errors=1)
    if case == "not_ready":
        w.agg.on_message(L, {"channel": "order_book:1", "type": "update/order_book",
                             "order_book": {"code": 0, "bids": [], "asks": [], "nonce": 5, "begin_nonce": 4}})
    elif case == "stale":
        w.clock.advance(2_001)
        w.tick_arcus()
        w.tick_hl()
        w.agg.on_message(L, {"channel": "trade:1", "type": "update/trade"})
    elif case == "unhealthy":
        w.agg.on_disconnected(L)
    else:
        for _ in range(2):
            w.agg.on_message(L, {"error": {"code": 30005, "message": "x"}})
    d = eng.evaluate(_intent(), w.agg.state(), _flat())
    assert not d.approved and code.value in d.reject_reasons
    assert LAYER[code] == "venue"
    ok = eng.evaluate(_intent(pair=PAIR_ARCUS_HL, buy=A, sell=H), w.agg.state(), _flat())
    assert ok.approved, ok.reject_reasons                              # Arcus↔HL unaffected by the Lighter fault


def test_pair_layer_codes(world: World) -> None:
    eng = _engine(world, max_notional_per_trade_usd=D(1_000), max_expected_slippage_bps=D(3))
    world.registry.update_oracle_prices("BTC", {A: D(60_000), L: D(61_000)}, T0)        # 165 bps
    d = eng.evaluate(_intent(notional="1500", slip="4"), world.agg.state(), _flat())
    assert set(d.reject_reasons) == {"SPEC_MISMATCH", "NOTIONAL_LIMIT", "SLIPPAGE_LIMIT"}
    assert all(LAYER[RejectCode(c)] == "pair" for c in d.reject_reasons)


def test_insufficient_depth_rechecked_on_state_books(world: World) -> None:
    eng = RiskEngine(RiskLimits(max_notional_per_trade_usd=D(10) ** 12, max_venue_position_usd=D(10) ** 12,
                                max_gross_exposure_usd=D(10) ** 12), world.registry)
    d = eng.evaluate(_intent(notional="100000000"), world.agg.state(), _flat())        # $100M > visible depth
    assert d.reject_reasons == ("INSUFFICIENT_DEPTH",)
    eng2 = RiskEngine(RiskLimits(depth_coverage=D(100_000)), world.registry)           # demand 100 000× coverage
    d2 = eng2.evaluate(_intent(notional="900"), world.agg.state(), _flat())             # needs $90M > ~$15M visible
    assert d2.reject_reasons == ("INSUFFICIENT_DEPTH",) and len(d2.details) == 2        # both legs short


def test_global_layer_codes(world: World) -> None:
    eng = _engine(world, max_venue_position_usd=D(2_000), max_gross_exposure_usd=D(5_000),
                  max_unhedged_net_usd=D(100), max_consecutive_losses=3)
    pf = PortfolioState(venue_gross_usd=MappingProxyType({A: D(1_800), H: D(2_000), L: D(900)}),
                        net_unhedged_usd=D(90), consecutive_losses=3)
    d = eng.evaluate(_intent(notional="500", sell_notional="480"), world.agg.state(), pf)
    assert set(d.reject_reasons) == {"VENUE_POSITION_LIMIT", "GROSS_EXPOSURE_LIMIT", "NET_EXPOSURE_LIMIT",
                                     "MAX_CONSECUTIVE_LOSSES"}
    assert all(LAYER[RejectCode(c)] == "global" for c in d.reject_reasons)


def test_every_reject_code_at_once_including_kill_switch() -> None:
    w = World(max_staleness_ms=60_000)
    ks = KillSwitch()
    ks.engage("drawdown")
    eng = RiskEngine(RiskLimits(max_staleness_ms=1_000, max_consecutive_venue_errors=0,
                                max_notional_per_trade_usd=D(100), max_expected_slippage_bps=D(1),
                                depth_coverage=D(10) ** 9, max_venue_position_usd=D(1), max_gross_exposure_usd=D(1),
                                max_unhedged_net_usd=D(1), max_consecutive_losses=1,
                                require_peg_data=True), w.registry, ks)       # Sprint 4A: no peg -> STABLECOIN_DEPEG
    w.registry.update_oracle_prices("BTC", {A: D(60_000), H: D(60_000), L: D(61_000)}, T0)
    w.clock.advance(1_500)                                     # Arcus leg STALE for the risk limit (1 s)
    w.agg.on_message(A, {"type": "error", "message": "x"})     # 1 Arcus error > 0 allowed
    w.agg.on_disconnected(L)                                   # Lighter leg UNHEALTHY
    pf = PortfolioState(MappingProxyType({A: D(10)}), D(500), 5)
    eng.pause_pair(PAIR_ARCUS_LIGHTER, "hedge leg rejected", symbol="BTC")       # Sprint 4B: PAIR_PAUSED
    eng.block_venue_opens(A, "dead man's switch renewal failed twice")           # Sprint 5A: VENUE_OPENS_BLOCKED
    it = _intent(pair=PAIR_ARCUS_LIGHTER, buy=A, sell=L, notional="200", sell_notional="150", slip="3",
                 ts=w.clock.now_ms() + 1)
    d = eng.evaluate(it, w.agg.state(), pf)
    assert d.reject_reasons[0] == "KILL_SWITCH" and not d.approved
    # All codes except VENUE_NOT_READY, order-level NOT_RISK_REDUCING, and the two Sprint 5B low-wear-only
    # wear-budget codes (covered in tests/test_low_wear_budget.py). Policy here is the default "arbitrage".
    low_wear_only = {"MAX_SINGLE_ROUND_TRIP_WEAR", "MAX_DAILY_WEAR_BUDGET"}
    # Sprint 6B: CROSS_VENUE_MID_DIVERGENCE needs diverged books (covered in tests/test_cross_venue_mid_divergence.py).
    divergence = {"CROSS_VENUE_MID_DIVERGENCE"}
    assert set(d.reject_reasons) == ({c.value for c in RejectCode} - {"VENUE_NOT_READY", "NOT_RISK_REDUCING"}
                                     - low_wear_only - divergence)
    w.agg.on_message(H, {"channel": "l2", "data": {"s": {"coin": "BTC", "time": 1, "levels": [
        [{"px": "0", "sz": "1"}], [{"px": "2", "sz": "1"}]]}}})                          # HL BTC -> NOT_READY
    d2 = eng.evaluate(_intent(pair=PAIR_ARCUS_HL, buy=H, sell=A, ts=w.clock.now_ms()), w.agg.state(), pf)
    assert "VENUE_NOT_READY" in d2.reject_reasons and "KILL_SWITCH" in d2.reject_reasons
    d3 = eng.evaluate_risk_reducing("h-1", venue=A, symbol="BTC", exposure_before=D(1), delta=D(2),
                                    aggregator_state=w.agg.state())              # Sprint 4B order-level gate
    assert d3.reject_reasons == ("NOT_RISK_REDUCING",)
    assert set(d.reject_reasons) | set(d2.reject_reasons) | set(d3.reject_reasons) == ({c.value for c in RejectCode} - low_wear_only
                                                                                     - divergence)
    assert {LAYER[RejectCode(c)] for c in d.reject_reasons} == {"global", "input", "venue", "pair"}


def test_not_ready_code_on_missing_book() -> None:
    w = World()
    w.agg.on_message(A, {"type": "channel_data", "channel": "l2OrderbookUpdates", "id": "BTC-USD",
                         "contents": {"bids": [], "asks": [], "lastSequenceId": 10_000}})       # gap -> rebuild
    d = _engine(w).evaluate(_intent(), w.agg.state(), _flat())
    assert d.reject_reasons == ("VENUE_NOT_READY",)


def test_invalid_intent_and_decision_invariants(world: World) -> None:
    d = _engine(world).evaluate(_intent(ts=T0 + 5), world.agg.state(), _flat())
    assert d.reject_reasons == ("INVALID_INTENT",)
    with pytest.raises(ValueError):
        RiskDecision("x", True, ("KILL_SWITCH",), 0)
    with pytest.raises(ValueError):
        RiskDecision("x", False, (), 0)
