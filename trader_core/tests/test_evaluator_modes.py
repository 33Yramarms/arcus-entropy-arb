"""Sprint 4B evaluator: execution modes, per-venue maker/taker fees, hedge-only latency penalty."""
from __future__ import annotations

from decimal import Decimal
from types import MappingProxyType

import pytest

from conftest import A, H, L, World
from trader_core.evaluator import BasisStats, EvaluatorConfig, evaluate_all
from trader_core.models import ALL_PAIRS, PAIR_ARCUS_LIGHTER, ExecutionMode, Opportunity, VenueId
from trader_core.presets import GREEN_POKE_1_NETWORK_MS

D = Decimal
DT, MA, MB = ExecutionMode.DUAL_TAKER, ExecutionMode.MAKER_A_TAKER_B, ExecutionMode.MAKER_B_TAKER_A
BASIS = MappingProxyType({(s, p): BasisStats(D(0), D(0), 50) for s in ("BTC", "NVDA") for p in ALL_PAIRS})


def _all(w: World, **kw) -> tuple[Opportunity, ...]:  # noqa: ANN003
    cfg = EvaluatorConfig(execution_modes=tuple(ExecutionMode), network_latency_ms=GREEN_POKE_1_NETWORK_MS, **kw)
    return evaluate_all(w.agg.state(), w.registry, [D(500)], BASIS, cfg).opportunities


def _pick(opps, mode: ExecutionMode, buy: VenueId = A, sym: str = "NVDA", pair=PAIR_ARCUS_LIGHTER) -> Opportunity:  # noqa: ANN001
    return next(o for o in opps if o.execution_mode is mode and o.buy_venue is buy and o.canonical_symbol == sym
                and o.pair == pair)


def test_default_config_is_dual_taker_only_backward_compatible() -> None:
    w = World()
    res = evaluate_all(w.agg.state(), w.registry, [D(500)], BASIS, EvaluatorConfig())
    assert {o.execution_mode for o in res.opportunities} == {DT}
    with pytest.raises(ValueError):
        EvaluatorConfig(execution_modes=())
    with pytest.raises(TypeError):
        EvaluatorConfig(maker_fee_bps={A: 0.1})  # type: ignore[dict-item]


def test_arcus_maker_plus_lighter_standard_taker_is_zero_fee() -> None:
    opps = _all(World("standard"))
    mk = _pick(opps, MA)                       # Arcus equity maker 0 bps + Lighter Standard taker 0 bps
    assert mk.fees_bps == D(0)
    assert _pick(opps, DT).fees_bps == D("4.5")   # dual taker: 2 × Arcus taker 2.25
    assert _pick(opps, MB).fees_bps == D("4.5")   # Lighter maker 0 + Arcus TAKER 2.25, both round-trip trades


def test_maker_leg_prices_at_its_own_touch_and_taker_walks_depth() -> None:
    w = World()
    mk = _pick(_all(w), MA, buy=A)             # maker BUY on Arcus: open at Arcus bid, close at Arcus ask
    ab = w.agg.state().book(A, "NVDA")
    lb = w.agg.state().book(L, "NVDA")
    assert (mk.open_buy_vwap, mk.close_sell_vwap) == (ab.best_bid, ab.best_ask)
    assert (mk.open_sell_vwap, mk.close_buy_vwap) == (lb.best_bid, lb.best_ask)   # Lighter taker side
    ms = _pick(_all(w), MA, buy=L)             # maker SELL on Arcus: open at Arcus ask, close at Arcus bid
    assert (ms.open_sell_vwap, ms.close_buy_vwap) == (ab.best_ask, ab.best_bid)
    dt = _pick(_all(w), DT, buy=A)
    assert mk.open_spread_bps > dt.open_spread_bps    # maker earns the spread instead of paying it


@pytest.mark.parametrize("tier,dual,ma,mb", [("standard", "9.40", "9.40", "3.40"), ("premium", "6.20", "6.20", "3.40")])
def test_latency_penalty_counts_only_hedge_taker_exposure(tier: str, dual: str, ma: str, mb: str) -> None:
    """dual: Σ 4 taker trades (bump + network); maker-taker: 2 hedges × (maker network + taker bump + taker network)."""
    opps = _all(World(tier))
    assert _pick(opps, DT).latency_penalty_bps == D(dual)     # 0.01 × (2×17 + 2×(bump+153))
    assert _pick(opps, MA).latency_penalty_bps == D(ma)       # 0.01 × 2×(17 + bump + 153)
    assert _pick(opps, MB).latency_penalty_bps == D(mb)       # Lighter maker, Arcus hedge: 0.01 × 2×(153 + 0 + 17)
    assert "latency_ms=" in _pick(opps, MB).detail


def test_per_venue_overrides_fee_slippage_and_latency_coefficient() -> None:
    w = World()
    opps = _all(w, maker_fee_bps={A: D("0.3")}, taker_fee_bps={L: D("1")},
                maker_adverse_bps_per_trade={A: D(2)}, latency_bps_per_ms_by_venue={L: D("0.02")})
    o = _pick(opps, MA)
    assert o.fees_bps == D(2) * (D("0.3") + D(1))
    assert o.slippage_bps == D(2) * (D(2) + D("0.5"))         # maker adverse 2 + Lighter taker slippage 0.5
    assert o.latency_penalty_bps == D("0.02") * D(2 * (17 + 300 + 153))
    assert o.round_trip_wear_bps == o.open_cross_bps + o.close_cross_bps + o.fees_bps + o.slippage_bps + \
        o.latency_penalty_bps


def test_low_wear_view_keeps_the_best_route_per_mode() -> None:
    w = World()
    cfg = EvaluatorConfig(execution_modes=tuple(ExecutionMode), network_latency_ms=GREEN_POKE_1_NETWORK_MS)
    res = evaluate_all(w.agg.state(), w.registry, [D(500)], BASIS, cfg)
    keys = [(o.canonical_symbol, o.pair, o.q_usd, o.execution_mode) for o in res.low_wear_hedge]
    assert len(keys) == len(set(keys))
    assert {o.execution_mode for o in res.low_wear_hedge if o.canonical_symbol == "NVDA"
            and o.pair == PAIR_ARCUS_LIGHTER} == set(ExecutionMode)
    wears = [o.round_trip_wear_bps for o in res.low_wear_hedge]
    assert wears == sorted(wears)


def test_standard_vs_premium_maker_taker_ranking_is_fee_minus_latency() -> None:
    """Arcus maker + Lighter taker: Premium pays 2×2.8 bps taker fee but saves 2×160 ms of bump (3.2 bps)."""
    std = _pick(_all(World("standard")), MA)
    pre = _pick(_all(World("premium")), MA)
    assert pre.round_trip_wear_bps - std.round_trip_wear_bps == D("5.6") - D("3.2")
    assert std.round_trip_wear_bps < pre.round_trip_wear_bps


def test_hl_pairs_get_maker_modes_too() -> None:
    opps = _all(World())
    for mode in ExecutionMode:
        o = next(o for o in opps if o.execution_mode is mode and o.pair.contains(H) and o.canonical_symbol == "BTC")
        assert o.net_bps is not None
