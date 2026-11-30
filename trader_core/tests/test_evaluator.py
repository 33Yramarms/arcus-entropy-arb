"""(4) Three-pair VWAP net edge, cost terms, rankings and Lighter Standard(300 ms) vs Premium(140 ms) switch."""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from conftest import A, H, L, T0, World
from trader_core.evaluator import (BasisStats, BasisTracker, EvaluatorConfig, View, base_for_notional, evaluate_all,
                                   evaluate_all_async, vwap_for_base)
from trader_core.models import (ALL_PAIRS, PAIR_ARCUS_HL, PAIR_ARCUS_LIGHTER, PAIR_HL_LIGHTER, OpportunityStatus,
                                OrderLevel, VenueId)

D = Decimal
Q = [D(500)]
ZERO_BASIS = {(s, p): BasisStats(D(0), D(0), 100) for s in ("BTC", "NVDA") for p in ALL_PAIRS}


def test_vwap_walks_depth_never_mid() -> None:
    asks = (OrderLevel(D(100), D(1)), OrderLevel(D(102), D(2)))
    f = vwap_for_base(asks, D(2))
    assert f is not None and f.vwap == D(101) and f.levels_used == 2           # (100 + 102) / 2, not the touch
    assert vwap_for_base(asks, D(4)) is None                                    # depth 3 < 4
    g = base_for_notional(asks, D(304))                                          # 100 + 204 = all of it
    assert g is not None and g.base_qty == D(3) and g.vwap == D(304) / D(3)
    assert base_for_notional(asks, D(305)) is None


def _nvda_world(tier: str) -> World:
    # Arcus 1000.00, HL +20 bps, Lighter +34 bps (tight 0.1-bp spreads, deep): see module docstring of evaluator.py
    return World(lighter_tier=tier, nv_px={A: "1000", H: "1002", L: "1003.4"})


def _row(res, pair, buy, sym="NVDA"):
    return next(o for o in res.opportunities if o.canonical_symbol == sym and o.pair == pair and o.buy_venue is buy)


def test_cost_terms_per_lighter_tier_are_exact() -> None:
    cfg = EvaluatorConfig(latency_bps_per_ms=D("0.01"))
    w = _nvda_world("standard")
    std = _row(evaluate_all(w.agg.state(), w.registry, Q, ZERO_BASIS, cfg), PAIR_ARCUS_LIGHTER, A)
    assert std.fees_bps == D("4.5")                       # 2 × (Arcus equity taker 2.25 + Lighter Standard 0)
    assert std.latency_penalty_bps == D("6.00")           # 0.01 bps/ms × 2 × 300 ms
    assert std.slippage_bps == D("2.0")                   # 2 × (0.5 + 0.5)
    w.registry.set_lighter_tier("premium")
    prem = _row(evaluate_all(w.agg.state(), w.registry, Q, ZERO_BASIS, cfg), PAIR_ARCUS_LIGHTER, A)
    assert prem.fees_bps == D("10.1")                     # 2 × (2.25 + 2.8)
    assert prem.latency_penalty_bps == D("2.80")          # 0.01 × 2 × 140
    hl = _row(evaluate_all(w.agg.state(), w.registry, Q, ZERO_BASIS, cfg), PAIR_ARCUS_HL, A)
    assert hl.fees_bps == D("6.3") and hl.latency_penalty_bps == D(0)   # io 0.90 taker, no speed bump
    # VWAP prices, never mids: buying Arcus lifts the 1000.01 ask; selling Lighter hits the 1003.39 bid
    assert std.open_buy_vwap == D("1000.01") and std.open_sell_vwap == D("1003.39")
    assert std.close_sell_vwap == D("999.99") and std.close_buy_vwap == D("1003.41")
    # identity: net = (basis_now − centre) − wear  (to Decimal precision)
    assert abs(std.net_bps - (std.basis_now_bps - std.basis_center_bps - std.round_trip_wear_bps)) < D("1e-6")


def test_ranking_switches_between_standard_and_premium() -> None:
    cfg = EvaluatorConfig(latency_bps_per_ms=D("0.03"))
    w = _nvda_world("standard")
    st = w.agg.state()
    r_std = evaluate_all(st, w.registry, Q, ZERO_BASIS, cfg)
    r_prem = evaluate_all(st, w.registry.copy_with_lighter_tier("premium"), Q, ZERO_BASIS, cfg)
    top_std = [o for o in r_std.arbitrage if o.canonical_symbol == "NVDA"][0]
    top_prem = [o for o in r_prem.arbitrage if o.canonical_symbol == "NVDA"][0]
    assert (top_std.pair, top_std.buy_venue, top_std.sell_venue) == (PAIR_ARCUS_HL, A, H)
    assert (top_prem.pair, top_prem.buy_venue, top_prem.sell_venue) == (PAIR_ARCUS_LIGHTER, A, L)
    assert w.registry.lighter_tier == "standard"                       # what-if copy did not mutate the live registry
    # at the default 0.01 bps/ms Standard is cheaper for Arcus↔Lighter (break-even 5.6 bps / 320 ms = 0.0175 bps/ms)
    d_std = _row(evaluate_all(st, w.registry, Q, ZERO_BASIS), PAIR_ARCUS_LIGHTER, A)
    d_prem = _row(evaluate_all(st, w.registry.copy_with_lighter_tier("premium"), Q, ZERO_BASIS), PAIR_ARCUS_LIGHTER, A)
    assert d_std.net_bps > d_prem.net_bps
    be = EvaluatorConfig(latency_bps_per_ms=D("0.0175"))
    b_std = _row(evaluate_all(st, w.registry, Q, ZERO_BASIS, be), PAIR_ARCUS_LIGHTER, A)
    b_prem = _row(evaluate_all(st, w.registry.copy_with_lighter_tier("premium"), Q, ZERO_BASIS, be),
                  PAIR_ARCUS_LIGHTER, A)
    assert b_std.net_bps == b_prem.net_bps


def test_arbitrage_desc_and_low_wear_asc_views() -> None:
    w = _nvda_world("standard")
    res = evaluate_all(w.agg.state(), w.registry, Q, ZERO_BASIS)
    arb = [o.risk_adjusted_net_bps for o in res.view(View.ARBITRAGE)]
    assert arb == sorted(arb, reverse=True) and len(arb) == 12
    wear = res.view(View.LOW_WEAR_HEDGE)
    assert [o.round_trip_wear_bps for o in wear] == sorted(o.round_trip_wear_bps for o in wear)
    assert len(wear) == 6 and len({(o.canonical_symbol, o.pair) for o in wear}) == 6   # one row per (symbol, pair)
    nv = [o for o in wear if o.canonical_symbol == "NVDA"]
    assert nv[0].pair == PAIR_ARCUS_HL                                  # 6.3 fees + 0 bump beats the Lighter pairs


def test_basis_center_and_dispersion_feed_net_and_risk_adjustment() -> None:
    w = _nvda_world("standard")
    st = w.agg.state()
    base = _row(evaluate_all(st, w.registry, Q, ZERO_BASIS), PAIR_ARCUS_HL, A)
    shifted = dict(ZERO_BASIS)
    shifted[("NVDA", PAIR_ARCUS_HL)] = BasisStats(D(20), D(3), 100)      # HL usually +20 bps over Arcus
    s = _row(evaluate_all(st, w.registry, Q, shifted), PAIR_ARCUS_HL, A)
    assert s.net_bps == base.net_bps - D(20) and s.risk_adjusted_net_bps == s.net_bps - D(3)
    rev = _row(evaluate_all(st, w.registry, Q, shifted), PAIR_ARCUS_HL, H)  # buying HL: centre sign flips
    assert rev.basis_center_bps == D(-20)


def test_basis_warmup_and_no_lookahead() -> None:
    w = _nvda_world("standard")
    res = evaluate_all(w.agg.state(), w.registry, Q)                     # no basis history at all
    assert res.arbitrage == () and all(o.status is OpportunityStatus.BASIS_WARMUP for o in res.opportunities)
    assert len(res.low_wear_hedge) == 6                                   # wear view does not need the centre
    bt = BasisTracker(window_ms=60_000, min_samples=3)
    for i in range(3):
        bt.push("NVDA", PAIR_ARCUS_HL, T0 + i, D(i))
    assert bt.stats("NVDA", PAIR_ARCUS_HL, T0 + 2).center_bps is None    # sample at t is NOT visible at t
    s = bt.stats("NVDA", PAIR_ARCUS_HL, T0 + 3)
    assert s.center_bps == D(1) and s.dispersion_bps == D(1) and s.samples == 3
    bt2 = BasisTracker(min_samples=1)
    bt2.observe(w.agg.state(), w.registry, D(500))
    st = bt2.stats("NVDA", PAIR_ARCUS_HL, T0 + 1)
    assert st.center_bps is not None and D(19) < st.center_bps < D(21)  # HL ≈ +20 bps over Arcus


def test_insufficient_depth_and_below_min_notional_are_flagged() -> None:
    w = _nvda_world("standard")
    res = evaluate_all(w.agg.state(), w.registry, [D(1_000_000_000)], ZERO_BASIS)
    assert all(o.status is OpportunityStatus.INSUFFICIENT_DEPTH for o in res.opportunities)
    assert res.arbitrage == ()
    res = evaluate_all(w.agg.state(), w.registry, [D(1)], ZERO_BASIS)    # < 1 lot / < $10 minimum
    assert all(o.status is OpportunityStatus.BELOW_MIN_NOTIONAL for o in res.opportunities)


def test_spec_mismatch_excludes_pairs_from_evaluation() -> None:
    w = _nvda_world("standard")
    chk = w.registry.update_oracle_prices("NVDA", {A: D(1000), H: D(1002), L: D("1015")}, T0)
    assert chk.mismatched_pairs == {PAIR_ARCUS_LIGHTER, PAIR_HL_LIGHTER}  # 149 bps / 129 bps > 100 bps
    res = evaluate_all(w.agg.state(), w.registry, Q, ZERO_BASIS)
    assert res.pairs_with_output("NVDA") == frozenset({PAIR_ARCUS_HL})
    assert all(why.startswith("SPEC_MISMATCH") for s, _p, why in res.masked if s == "NVDA")
    assert res.pairs_with_output("BTC") == frozenset(ALL_PAIRS)


def test_async_concurrent_evaluation_equals_sync() -> None:
    w = _nvda_world("standard")
    st = w.agg.state()
    a = asyncio.run(evaluate_all_async(st, w.registry, [D(500), D(2_000)], ZERO_BASIS))
    s = evaluate_all(st, w.registry, [D(500), D(2_000)], ZERO_BASIS)
    assert a == s and len(s.opportunities) == 24


@pytest.mark.parametrize("venue", list(VenueId))
def test_evaluator_is_pure(venue: VenueId) -> None:
    w = _nvda_world("standard")
    st = w.agg.state()
    r1 = evaluate_all(st, w.registry, Q, ZERO_BASIS)
    r2 = evaluate_all(st, w.registry, Q, ZERO_BASIS)
    assert r1 == r2 and st.book(venue, "NVDA") is w.agg.state().book(venue, "NVDA")
