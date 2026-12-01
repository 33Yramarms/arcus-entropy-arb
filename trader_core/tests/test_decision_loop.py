"""Sprint 5B: DecisionLoop is the single evaluate/open/close cadence; regression log is stable."""
from __future__ import annotations

from decimal import Decimal

from conftest import World
from trader_core.coordinator import CoordinatorConfig, PairCoordinator
from trader_core.decision_loop import DecisionLoop, DecisionLoopConfig
from trader_core.evaluator import EvaluatorConfig
from trader_core.models import PAIR_ARCUS_LIGHTER, ExecutionMode
from trader_core.oms import MemoryOmsStore, OmsConfig, OrderManager
from trader_core.paper_exchange import PaperExchange, default_rules
from trader_core.presets import green_poke_1
from trader_core.replay import ReplayMetrics
from trader_core.risk import RiskEngine, RiskLimits
from trader_core.evaluator import evaluate_all
from trader_core.models import OpportunityStatus

D = Decimal


def _loop(world: World, cfg: DecisionLoopConfig | None = None, ev: EvaluatorConfig | None = None) -> DecisionLoop:
    cfg = cfg or DecisionLoopConfig(policy="low-wear", q_usd=D(500), hold_ms=4_000, every_ms=6_000,
                                    warmup_ms=1_000, decide_ms=1_000, basis_min_samples=1)
    ev = ev or EvaluatorConfig(execution_modes=(ExecutionMode.DUAL_TAKER,))
    store = MemoryOmsStore()
    ex = PaperExchange(world.clock, world.registry, world.agg.book, default_rules(world.registry))
    oms = OrderManager(store, world.clock, ex, OmsConfig())
    risk = RiskEngine(RiskLimits(), world.registry)
    co = PairCoordinator(oms, risk, world.registry, world.clock, world.agg.state,
                         CoordinatorConfig(close_mode=cfg.close_mode))
    return DecisionLoop(world.clock, world.registry, world.agg, ev_cfg=ev, risk=risk, oms=oms, co=co,
                        cfg=cfg, metrics=ReplayMetrics(source="test", mode="dual", policy=cfg.policy))


def test_decision_loop_sets_risk_policy() -> None:
    w = World()
    loop = _loop(w, DecisionLoopConfig(policy="low-wear", warmup_ms=0, basis_min_samples=1, q_usd=D(500)))
    assert loop.risk.policy == "low-wear"
    loop2 = _loop(w, DecisionLoopConfig(policy="arbitrage", warmup_ms=0, basis_min_samples=1, q_usd=D(500)))
    assert loop2.risk.policy == "arbitrage"


def test_green_poke_1_modes_all_prefers_arcus_maker_lighter_standard_taker() -> None:
    """Calibrated latency 0.0025: modes=all ranks Arcus Maker + Lighter Standard Taker first on A↔L."""
    p = green_poke_1("standard")
    ev = p.evaluator
    ev = EvaluatorConfig(network_latency_ms=ev.network_latency_ms, latency_bps_per_ms=ev.latency_bps_per_ms,
                         execution_modes=tuple(ExecutionMode))
    w = World()
    # warm the books
    w.tick_arcus(); w.tick_hl(); w.tick_lighter()
    from trader_core.evaluator import BasisStats
    from trader_core.models import ALL_PAIRS
    basis = {(s, q): BasisStats(D(0), D(0), 50) for s in w.registry.symbols() for q in ALL_PAIRS}
    res = evaluate_all(w.agg.state(), p.apply_tier(w.registry), [D(500)], basis, ev)
    ranked = [o for o in res.low_wear_hedge if o.status in (OpportunityStatus.OK, OpportunityStatus.BASIS_WARMUP)
              and o.net_bps is not None]
    assert ranked, "expected at least one low-wear candidate"
    # Best overall may be any pair; the A↔L winner must be MAKER_A_TAKER_B (Arcus maker + Lighter taker)
    al = [o for o in ranked if o.pair == PAIR_ARCUS_LIGHTER]
    assert al, "expected an Arcus↔Lighter candidate"
    assert al[0].execution_mode is ExecutionMode.MAKER_A_TAKER_B
    # And with modes=all the first A↔L pick is also the kind DecisionLoop would take if that pair is selected
    first_al = next(o for o in res.low_wear_hedge if o.pair == PAIR_ARCUS_LIGHTER and o.net_bps is not None)
    assert first_al.execution_mode is ExecutionMode.MAKER_A_TAKER_B


def test_decision_loop_event_log_is_identical_on_a_second_pass() -> None:
    def run() -> list[tuple]:
        w = World()
        loop = _loop(w, DecisionLoopConfig(policy="low-wear", q_usd=D(500), hold_ms=4_000, every_ms=6_000,
                                           warmup_ms=1_000, decide_ms=1_000, basis_min_samples=1,
                                           pairs=(PAIR_ARCUS_LIGHTER,)))
        end = w.clock.now_ms() + 20_000
        last = w.clock.now_ms()
        while w.clock.now_ms() < end + 5_000:
            now = w.clock.now_ms()
            if now - last >= 250:
                w.tick_arcus(); w.tick_hl(); w.tick_lighter()
                last = now
            if now >= end and not loop.draining:
                loop.begin_drain()
            loop.step(horizon_ms=end)
            if loop.draining and loop.drained():
                break
            w.clock.advance(5)
        return [(e.now_ms, e.action, e.symbol, e.pair, e.mode, e.approved, e.reject_codes) for e in loop.events]

    a, b = run(), run()
    assert a == b
    assert any(e[1] == "evaluate" for e in a)
