"""Sprint 4A: stablecoin depeg circuit breaker (RiskEngine) and the green-poke-1 calibrated preset."""
from __future__ import annotations

from decimal import Decimal
from types import MappingProxyType

import pytest

from conftest import A, H, L, T0, World
from trader_core.evaluator import BasisStats, EvaluatorConfig, evaluate_all
from trader_core.models import ALL_PAIRS, PAIR_ARCUS_HL, PAIR_ARCUS_LIGHTER, PAIR_HL_LIGHTER, TradeIntent
from trader_core.presets import GREEN_POKE_1_NETWORK_MS, PRESETS, green_poke_1
from trader_core.registry import VENUE_COLLATERAL, SpecError
from trader_core.risk import LAYER, PortfolioState, RejectCode, RiskEngine, RiskLimits, StablecoinPegState

D = Decimal


def _intent(pair=PAIR_ARCUS_LIGHTER, buy=A, sell=L, opens=True) -> TradeIntent:
    return TradeIntent("i-peg", "BTC", pair, buy, sell, D(500), D(500), D(2), D(1), T0, opens_position=opens)


def _peg(usdg: str, usdc: str = "1", ts: int = T0) -> StablecoinPegState:
    return StablecoinPegState(MappingProxyType({"USDG": D(usdg), "USDC": D(usdc)}), ts, "test")


def _eng(w: World, **kw) -> RiskEngine:
    return RiskEngine(RiskLimits(**kw), w.registry)


def test_collateral_map_and_layer() -> None:
    assert dict(VENUE_COLLATERAL) == {A: "USDG", H: "USDC", L: "USDC"}
    assert LAYER[RejectCode.STABLECOIN_DEPEG] == "global"


@pytest.mark.parametrize("usdg,usdc,blocked", [
    ("1.0000", "1.0000", False), ("0.9951", "1", False), ("1.0049", "0.9999", False),
    ("0.9940", "1", True),            # USDG 60 bps off peg > 50
    ("1", "0.9930", True),            # USDC off peg
    ("1.0030", "0.9970", True),       # each 30 bps off (< 50) but 60 bps apart
])
def test_cross_stablecoin_open_blocked_above_threshold(world: World, usdg: str, usdc: str, blocked: bool) -> None:
    d = _eng(world).evaluate(_intent(), world.agg.state(), PortfolioState(), _peg(usdg, usdc))
    assert d.approved is not blocked
    if blocked:
        assert d.reject_reasons == ("STABLECOIN_DEPEG",) and "bps" in d.details[0]


def test_threshold_is_configurable_and_inclusive(world: World) -> None:
    st = world.agg.state()
    # USDG 1.0060: exactly 60 bps off peg (not > 60), 59.8 bps from USDC -> allowed at 60, blocked at 59
    assert _eng(world, max_stablecoin_depeg_bps=D(60)).evaluate(_intent(), st, PortfolioState(), _peg("1.0060")).approved
    assert not _eng(world, max_stablecoin_depeg_bps=D(59)).evaluate(_intent(), st, PortfolioState(),
                                                                      _peg("1.0060")).approved


def test_same_stablecoin_pair_and_closing_intents_are_exempt(world: World) -> None:
    st, bad = world.agg.state(), _peg("0.90")
    eng = _eng(world, require_peg_data=True)
    assert eng.evaluate(_intent(PAIR_HL_LIGHTER, H, L), st, PortfolioState(), bad).approved      # USDC ↔ USDC
    assert eng.evaluate(_intent(PAIR_HL_LIGHTER, H, L), st, PortfolioState(), None).approved
    assert eng.evaluate(_intent(opens=False), st, PortfolioState(), bad).approved                # reduce-only unwind
    assert not eng.evaluate(_intent(PAIR_ARCUS_HL, H, A), st, PortfolioState(), bad).approved   # either direction


def test_missing_or_stale_peg_fails_closed_only_when_required(world: World) -> None:
    st = world.agg.state()
    lax, strict = _eng(world), _eng(world, require_peg_data=True, max_peg_age_ms=60_000)
    assert lax.evaluate(_intent(), st, PortfolioState()).approved                 # backward compatible default
    d = strict.evaluate(_intent(), st, PortfolioState())
    assert d.reject_reasons == ("STABLECOIN_DEPEG",) and "missing" in d.details[0]
    old = _peg("1", ts=T0 - 60_001)
    assert "age 60001 ms" in strict.evaluate(_intent(), st, PortfolioState(), old).details[0]
    partial = StablecoinPegState(MappingProxyType({"USDC": D(1)}), T0)
    assert not strict.evaluate(_intent(), st, PortfolioState(), partial).approved
    assert strict.evaluate(_intent(), st, PortfolioState(), _peg("1.0001")).approved


def test_peg_state_refuses_float_and_non_positive() -> None:
    with pytest.raises(TypeError):
        StablecoinPegState({"USDC": 1.0}, T0)                     # type: ignore[dict-item]
    with pytest.raises(TypeError):
        StablecoinPegState({"USDC": D(0)}, T0)
    p = _peg("1.0025", "0.9995")
    assert p.depeg_bps("USDG") == D(25) and p.depeg_bps("DAI") is None
    assert p.relative_bps("USDG", "USDC").quantize(D("0.01")) == D("29.97")


def test_depeg_combines_with_other_codes(world: World) -> None:
    d = _eng(world, max_notional_per_trade_usd=D(100)).evaluate(_intent(), world.agg.state(), PortfolioState(),
                                                                  _peg("0.95"))
    assert set(d.reject_reasons) == {"NOTIONAL_LIMIT", "STABLECOIN_DEPEG"}


# ------------------------------------------------------------------------------------------------ preset
def test_green_poke_1_preset_values() -> None:
    assert PRESETS["green-poke-1"] is green_poke_1
    std, prem = green_poke_1("standard"), green_poke_1("premium")
    assert dict(GREEN_POKE_1_NETWORK_MS) == {A: 17, L: 153, H: 420}
    assert dict(std.evaluator.network_latency_ms) == {A: 17, L: 153, H: 420}
    assert std.effective_taker_latency_ms(L) == 453 and prem.effective_taker_latency_ms(L) == 293
    assert std.effective_taker_latency_ms(A) == 17 and std.effective_taker_latency_ms(H) == 420
    assert std.risk.require_peg_data and std.risk.max_stablecoin_depeg_bps == D(30)
    assert green_poke_1("plus").effective_taker_latency_ms(L) == 453
    with pytest.raises(SpecError):
        green_poke_1("vip")


def _penalties(world: World, tier: str) -> dict:
    p = green_poke_1(tier)
    reg = p.apply_tier(world.registry)
    basis = {(s, q): BasisStats(D(0), D(0), 50) for s in ("BTC", "NVDA") for q in ALL_PAIRS}
    res = evaluate_all(world.agg.state(), reg, [D(500)], basis, p.evaluator)
    return {o.pair: o.latency_penalty_bps for o in res.opportunities if o.canonical_symbol == "NVDA"}


def test_preset_drives_the_evaluator_latency_penalty(world: World) -> None:
    std, prem = _penalties(world, "standard"), _penalties(world, "premium")
    # Sprint 5B: green-poke-1 latency_bps_per_ms calibrated 0.01 -> 0.0025 (values are 1/4 of the 0.01 figures).
    assert std == {PAIR_ARCUS_LIGHTER: D("2.35"), PAIR_HL_LIGHTER: D("4.365"), PAIR_ARCUS_HL: D("2.185")}
    assert prem == {PAIR_ARCUS_LIGHTER: D("1.55"), PAIR_HL_LIGHTER: D("3.565"), PAIR_ARCUS_HL: D("2.185")}
    assert world.registry.lighter_tier == "standard"                 # apply_tier never mutates the live registry
    base = evaluate_all(world.agg.state(), world.registry, [D(500)],
                        {(s, q): BasisStats(D(0), D(0), 50) for s in ("BTC", "NVDA") for q in ALL_PAIRS},
                        EvaluatorConfig())
    assert {o.latency_penalty_bps for o in base.opportunities if o.pair == PAIR_ARCUS_HL} == {D(0)}


def test_preset_risk_limits_fail_closed_on_peg(world: World) -> None:
    eng = RiskEngine(green_poke_1().risk, world.registry)
    assert eng.evaluate(_intent(), world.agg.state(), PortfolioState()).reject_reasons == ("STABLECOIN_DEPEG",)
    assert eng.evaluate(_intent(), world.agg.state(), PortfolioState(), _peg("1.0002", "0.9999")).approved
