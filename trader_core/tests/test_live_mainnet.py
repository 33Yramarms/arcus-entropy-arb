"""Sprint 6C: mainnet controlled-live admission engine (live_mainnet), OFFLINE: FakeClock, scripted books
(conftest.World) and stub executors. Nothing here touches the network, a key or a venue."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

import pytest

from conftest import A, L, World
from test_live_testnet import StubExec, _sleeper
from trader_core.dead_man_switch import DeadManSwitchManager
from trader_core.decision_loop import DecisionLoopConfig
from trader_core.exec_base import EnvironmentGuard, EnvironmentViolation, VenueBalance, VenuePosition
from trader_core.live_mainnet import (ARCUS_DMS_WINDOW_MS, LIGHTER_DMS_WINDOW_MS, MainnetLiveLimits, PreflightResult,
                                      build_live_session, check_live_flags, check_signer_health, mainnet_dms_configs,
                                      mainnet_live_report, preflight, to_markdown)
from trader_core.live_testnet import EXIT_FLATTEN_FAILED, EXIT_HALTED, EXIT_OK, LiveConfigError, LiveGateway
from trader_core.mainnet_shadow import mainnet_guard, parse_modes
from trader_core.models import PAIR_ARCUS_LIGHTER, ExecutionMode
from trader_core.oms import MemoryOmsStore, OrderStatus, QueryResult, VenueOrderState
from trader_core.presets import mainnet_evaluator
from trader_core.risk import RiskEngine, RiskLimits

D = Decimal
GOOD = {"ok": True, "env": "mainnet", "chainId": 304, "singleKeyMode": False, "tradeKeyIndex": 4, "dmsKeyIndex": 5}


class MainStub(StubExec):
    environment = "mainnet"

    def __init__(self, *a: Any, available: str = "1000", init_pos: str = "0", other_pos: str = "0",
                 **k: Any) -> None:
        super().__init__(*a, **k)
        self.available = D(available)
        self.pos = D(init_pos)
        self.other = D(other_pos)
        self.balance_calls = self.position_calls = 0
        self.cancelled: set[str] = set()

    async def cancel_order(self, order: Any) -> None:
        self.cancels += 1
        self.cancelled.add(order.client_order_id)

    async def query_order(self, client_order_id: str) -> Any:
        """Unfilled orders REST on the book (ACKED) until we cancel them (a resting post-only maker)."""
        o = self.orders.get(client_order_id)
        if o is not None and not getattr(o, "_stub_filled", False) and client_order_id not in self.cancelled:
            return QueryResult(found=VenueOrderState(client_order_id, OrderStatus.ACKED, D(0), (),
                                                     exchange_order_id="x-" + client_order_id))
        return await super().query_order(client_order_id)

    async def query_positions(self) -> tuple[VenuePosition, ...]:
        self.position_calls += 1
        rows = [VenuePosition(self.venue, self.native, self.pos)]
        if self.other != 0:
            rows.append(VenuePosition(self.venue, "ETH", self.other))
        return tuple(rows)

    async def query_balances(self) -> tuple[VenueBalance, ...]:
        self.balance_calls += 1
        return (VenueBalance(self.venue, "USDC", self.available, self.available),)


def _stubs(w: World, **k: Any) -> dict:
    ka = {x[2:]: v for x, v in k.items() if x.startswith("a_")}
    kl = {x[2:]: v for x, v in k.items() if x.startswith("l_")}
    return {A: MainStub(A, w.clock, "BTC-USD", **ka), L: MainStub(L, w.clock, "BTC", **kl)}


def _risk(w: World) -> RiskEngine:
    return RiskEngine(RiskLimits(max_staleness_ms=60_000, max_single_round_trip_wear_bps=D(10_000),
                                 max_daily_wear_budget_usd=D(1_000)), w.registry)


def _dms(w: World, stubs: dict, risk: RiskEngine) -> DeadManSwitchManager:
    return DeadManSwitchManager(w.clock, dict(stubs), risk, mainnet_dms_configs(trade_key_index=4, dms_key_index=5))


def _pre(w: World, stubs: dict, health: Any = None, q: str = "15") -> tuple[PreflightResult, DeadManSwitchManager]:
    risk = _risk(w)
    dms = _dms(w, stubs, risk)
    h = health if health is not None else (lambda: dict(GOOD))
    return asyncio.run(preflight(guard=mainnet_guard(), adapters=stubs, health=h, dms=dms, q_usd=D(q))), dms


def _no_orders(stubs: dict) -> bool:
    return all(s.submits == 0 and s.cancels == 0 for s in stubs.values())


# ------------------------------------------------------------------ flags / caps
def test_live_needs_both_flags() -> None:
    check_live_flags(live=True, i_understand=True)
    for live, iu in ((False, False), (True, False), (False, True)):
        with pytest.raises(LiveConfigError):
            check_live_flags(live=live, i_understand=iu)


def test_caps_and_defaults() -> None:
    lim = MainnetLiveLimits()
    assert (lim.q_usd, lim.max_cycles, lim.duration_s) == (D(15), 1, 180)
    MainnetLiveLimits(q_usd="30", max_cycles=3, duration_s=600)
    for kw in ({"q_usd": "30.01"}, {"q_usd": "31"}, {"q_usd": "0"}, {"q_usd": "-1"}, {"max_cycles": 4},
               {"max_cycles": 0}, {"duration_s": 601}, {"duration_s": 0}, {"slippage_bps": "501"},
               {"q_usd": True}, {"max_cycles": True}):
        with pytest.raises(LiveConfigError):
            MainnetLiveLimits(**kw)
    assert lim.session_limits().q_usd == D(15)


def test_dms_configs_are_60s_arcus_360s_lighter_and_refuse_single_key() -> None:
    c = mainnet_dms_configs(trade_key_index=4, dms_key_index=5)
    assert c[A].window_ms == ARCUS_DMS_WINDOW_MS == 60_000 and c[L].window_ms == LIGHTER_DMS_WINDOW_MS == 360_000
    assert c[L].dms_key_slot == 5 and c[L].order_key_slot == 4
    with pytest.raises(LiveConfigError):
        mainnet_dms_configs(trade_key_index=4, dms_key_index=4)


# ------------------------------------------------------------------ pre-flight gate
def test_signer_health_check() -> None:
    check_signer_health(GOOD)
    for bad in ({**GOOD, "ok": False}, {**GOOD, "ok": "true"}, {**GOOD, "env": "testnet"}, {**GOOD, "chainId": 300},
                {**GOOD, "chainId": 466324}, {**GOOD, "chainId": "304"}, {**GOOD, "singleKeyMode": True},
                {**GOOD, "dmsKeyIndex": 4}, {k: v for k, v in GOOD.items() if k != "env"}, [], None):
        with pytest.raises(EnvironmentViolation):
            check_signer_health(bad)


def test_preflight_passes_and_arms_both_switches() -> None:
    w = World()
    stubs = _stubs(w)
    res, dms = _pre(w, stubs)
    assert res.ok, res.to_dict()
    assert [c.name for c in res.checks] == ["environment", "signer_health", "positions_zero", "margin", "dms_armed"]
    assert dms.deadline(A) is not None and dms.deadline(L) is not None and _no_orders(stubs)


@pytest.mark.parametrize("health,why", [
    ({**GOOD, "env": "testnet", "chainId": 300}, "testnet signer"),
    ({**GOOD, "singleKeyMode": True, "dmsKeyIndex": 4}, "single key"),
])
def test_preflight_refuses_testnet_or_single_key_signer(health: dict, why: str) -> None:
    w = World()
    stubs = _stubs(w)
    res, dms = _pre(w, stubs, health=lambda: health)
    assert not res.ok and res.checks[-1].name == "signer_health", why
    assert all(not s.dms_calls for s in stubs.values()) and _no_orders(stubs)
    assert all(s.position_calls == 0 for s in stubs.values())               # stopped at the first failure


def test_preflight_refuses_when_health_call_raises() -> None:
    w = World()
    stubs = _stubs(w)

    def boom() -> Any:
        raise EnvironmentViolation("signer unreachable")
    res, _ = _pre(w, stubs, health=boom)
    assert not res.ok and "signer unreachable" in res.checks[-1].detail and _no_orders(stubs)


@pytest.mark.parametrize("kw", [{"a_init_pos": "0.001"}, {"l_init_pos": "-0.002"}, {"l_other_pos": "1"}])
def test_preflight_refuses_any_initial_position(kw: dict) -> None:
    w = World()
    stubs = _stubs(w, **kw)
    res, _ = _pre(w, stubs)
    assert not res.ok and res.checks[-1].name == "positions_zero" and "external" in res.checks[-1].detail
    assert all(not s.dms_calls for s in stubs.values()) and _no_orders(stubs)


@pytest.mark.parametrize("kw", [{"a_available": "44.99"}, {"l_available": "10"}])
def test_preflight_refuses_insufficient_margin(kw: dict) -> None:
    w = World()
    stubs = _stubs(w, **kw)
    res, _ = _pre(w, stubs, q="15")                                           # needs >= 45 on both
    assert not res.ok and res.checks[-1].name == "margin" and _no_orders(stubs)
    ok, _ = _pre(World(), _stubs(World(), a_available="45", l_available="45"), q="15")
    assert ok.ok


@pytest.mark.parametrize("venue", [A, L])
def test_preflight_refuses_when_a_dms_arm_fails_and_disarms_the_other(venue: Any) -> None:
    w = World()
    stubs = _stubs(w)
    stubs[venue].dms_fail = True
    res, dms = _pre(w, stubs)
    assert not res.ok and res.checks[-1].name == "dms_armed" and _no_orders(stubs)
    other = L if venue is A else A
    assert stubs[other].dms_calls[-1] is None and dms.deadline(other) is None   # disarmed again


def test_preflight_refuses_testnet_guard_or_testnet_adapter() -> None:
    w = World()
    stubs = _stubs(w)
    risk = _risk(w)
    res = asyncio.run(preflight(guard=EnvironmentGuard(), adapters=stubs, health=lambda: GOOD,
                                dms=_dms(w, stubs, risk), q_usd=D(15)))
    assert not res.ok and res.checks[-1].name == "environment"
    mixed = {A: stubs[A], L: StubExec(L, w.clock, "BTC")}                     # environment == "testnet"
    res = asyncio.run(preflight(guard=mainnet_guard(), adapters=mixed, health=lambda: GOOD,
                                dms=_dms(w, mixed, risk), q_usd=D(15)))
    assert not res.ok and res.checks[-1].name == "environment" and _no_orders(stubs)


# ------------------------------------------------------------------ live session (stub executors)
def _live(w: World, stubs: dict, modes: str = "dual_taker", **lim: Any) -> Any:
    risk = _risk(w)
    dms = _dms(w, stubs, risk)
    res = asyncio.run(preflight(guard=mainnet_guard(), adapters=stubs, health=lambda: GOOD, dms=dms, q_usd=D(15)))
    assert res.ok
    lc = DecisionLoopConfig(q_usd=D(15), hold_ms=lim.pop("hold_ms", 4_000), every_ms=6_000, warmup_ms=1_000,
                            basis_min_samples=1, pairs=(PAIR_ARCUS_LIGHTER,))
    limits = MainnetLiveLimits(duration_s=lim.pop("duration_s", 60), maker_timeout_ms=lim.pop("maker_timeout_ms",
                                                                                                10_000), **lim)
    s = build_live_session(w.clock, w.registry, w.agg, MemoryOmsStore(), guard=mainnet_guard(), adapters=stubs,
                           dms=dms, fill_sources={v: x.fill_source for v, x in stubs.items()}, limits=limits,
                           risk=risk, evaluator=mainnet_evaluator(parse_modes(modes)), loop_cfg=lc,
                           preflight_result=res)
    s.lim = s.lim.__class__(**{**s.lim.__dict__, "reconcile_ms": 500, "terminal_poll_ms": 2_000,
                               "drain_timeout_ms": 5_000})
    return s, res


def _run(s: Any, w: World, stop: asyncio.Event | None = None, hook: Any = None) -> str:
    async def go() -> str:
        return await s.run(stop or asyncio.Event(), _sleeper(w, hook))
    return asyncio.run(go())


def test_build_live_session_refuses_without_a_passed_preflight() -> None:
    w = World()
    stubs = _stubs(w)
    risk = _risk(w)
    lc = DecisionLoopConfig(q_usd=D(15), pairs=(PAIR_ARCUS_LIGHTER,))
    with pytest.raises(EnvironmentViolation):
        build_live_session(w.clock, w.registry, w.agg, MemoryOmsStore(), guard=mainnet_guard(), adapters=stubs,
                           dms=_dms(w, stubs, risk), fill_sources={}, limits=MainnetLiveLimits(), risk=risk,
                           evaluator=mainnet_evaluator(parse_modes("dual_taker")), loop_cfg=lc,
                           preflight_result=PreflightResult())


def test_one_dual_taker_cycle_opens_closes_and_exits_zero() -> None:
    w = World()
    stubs = _stubs(w)
    s, pf = _live(w, stubs, "dual_taker")
    assert isinstance(s.gateway, LiveGateway)
    reason = _run(s, w)
    rep = mainnet_live_report(s, mainnet_guard(), preflight_result=pf, modes=parse_modes("dual_taker"),
                              limits=MainnetLiveLimits())
    assert reason == "max_cycles" and rep["exit_code"] == EXIT_OK and rep["flatten"]["ok"] is True
    assert rep["cycles"]["opens"] == 1 and rep["cycles"]["CLOSED"] == 1
    assert stubs[A].pos == 0 and stubs[L].pos == 0
    assert rep["environment"] == "mainnet" and rep["preflight"]["ok"] is True
    assert all(s_.dms_calls[-1] is None for s_ in stubs.values())               # disarm_all at shutdown
    assert "Mainnet live report" in to_markdown(rep)


def test_one_maker_a_taker_b_cycle_posts_arcus_post_only_then_hedges_on_lighter() -> None:
    w = World()
    stubs = _stubs(w)
    s, pf = _live(w, stubs, "maker_a_taker_b")
    reason = _run(s, w)
    assert reason == "max_cycles" and s.exit_code == EXIT_OK
    rows = s.order_rows()
    opens = [r for r in rows if not r.get("reduce_only")]
    arcus_open = [r for r in opens if r["venue"] == "arcus"]
    lighter_open = [r for r in opens if r["venue"] == "lighter"]
    assert arcus_open and all(r["tif"] == "POST_ONLY" for r in arcus_open)
    assert lighter_open and all(r["tif"] == "IOC" for r in lighter_open)
    assert min(r["ts_ms"] for r in lighter_open) >= min(r["ts_ms"] for r in arcus_open)
    assert stubs[A].pos == 0 and stubs[L].pos == 0
    groups = list(s.co.groups.values())
    assert groups and groups[0].flow.value == "MAKER_TAKER"


def test_unfilled_maker_is_cancelled_on_timeout_and_never_hedged() -> None:
    w = World()
    stubs = _stubs(w, a_fill=False)                                              # Arcus maker never fills
    s, _ = _live(w, stubs, "maker_a_taker_b", maker_timeout_ms=3_000, duration_s=20)
    _run(s, w)
    assert stubs[L].submits == 0                                                 # no hedge without an Arcus fill
    assert stubs[A].submits >= 1 and stubs[A].cancels >= 1 and s.exit_code == EXIT_OK
    assert all(r["status"] in ("CANCELED", "EXPIRED") for r in s.order_rows() if r["venue"] == "arcus")


def test_dms_renewal_failure_halts_with_exit_3() -> None:
    w = World()
    stubs = _stubs(w)
    s, _ = _live(w, stubs, "dual_taker", hold_ms=600_000, max_cycles=1, duration_s=120)

    def hook() -> None:
        if w.clock.now_ms() - s.start_ms >= 10_000:
            stubs[A].dms_fail = True
    reason = _run(s, w, hook=hook)
    assert reason == "dms_halt" and s.exit_code == EXIT_HALTED and s.flatten is not None and s.flatten.ok


def test_flatten_failure_exits_2() -> None:
    w = World()
    stop = asyncio.Event()
    stubs = _stubs(w, a_fill_reduce_only=False)
    s, _ = _live(w, stubs, "dual_taker", hold_ms=600_000)

    def hook() -> None:
        if any(g.status.value == "OPEN" for g in s.co.groups.values()):
            stop.set()
    _run(s, w, stop, hook)
    assert s.exit_code == EXIT_FLATTEN_FAILED and s.flatten is not None and s.flatten.ok is False


def test_refused_report_has_zero_orders() -> None:
    rep = mainnet_live_report(None, mainnet_guard(), preflight_result=PreflightResult(),
                              modes=(ExecutionMode.MAKER_A_TAKER_B,), limits=MainnetLiveLimits())
    assert rep["exit_code"] == 1 and rep["venue_orders_submitted"] == 0 and rep["preflight"]["ok"] is False
    assert "Refused before any order call" in to_markdown(rep)
