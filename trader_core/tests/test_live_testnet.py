"""Sprint 6A: testnet live runner engine (live_testnet.TestnetLiveSession) — OFFLINE: FakeClock, scripted books
(conftest.World) and stub executors. Nothing here touches the network or a venue."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

import pytest

from conftest import A, L, World
from trader_core.dead_man_switch import DeadManSwitchManager, DmsEventKind, DmsVenueConfig, lighter_dms_config
from trader_core.decision_loop import DecisionLoopConfig
from trader_core.evaluator import EvaluatorConfig
from trader_core.exec_base import (BusinessRejectError, DeadManAck, EnvironmentGuard, EnvironmentViolation,
                                   VenuePosition)
from trader_core.live_testnet import (EXIT_FLATTEN_FAILED, EXIT_HALTED, EXIT_OK, NOT_FOUND_GRACE_MS, Q_USD_MAX,
                                      LiveConfigError, LiveGateway, SessionLimits, ShadowExecution, ShadowGateway,
                                      ShadowSubmitRefused, TestnetLiveSession, check_mode_flags, check_q_usd,
                                      check_registry_testnet, check_slippage_bps, check_testnet_urls, to_markdown)
from trader_core.models import PAIR_ARCUS_LIGHTER, ExecutionMode, VenueId
from trader_core.oms import (FillReport, MemoryOmsStore, OrderStatus, QueryResult, TimeInForce, VenueOrderState)
from trader_core.risk import RiskEngine, RiskLimits

D = Decimal
ARCUS_TESTNET_WS = "wss://api.testnet.arcus.xyz/v1/ws"
LIGHTER_TESTNET_WS = "wss://api.rh-testnet.lighter.xyz/stream?readonly=true"


# ------------------------------------------------------------------ stubs
class StubExec:
    """Stub execution adapter: IOC orders fill completely at their limit (unless told not to)."""

    environment = "testnet"

    def __init__(self, venue: VenueId, clock: Any, native: str, *, fill: bool = True,
                 fill_reduce_only: bool = True, fill_lag_ms: int = 0, feed_fills: bool = True) -> None:
        self.venue, self.clock, self.native = venue, clock, native
        self.fill, self.fill_reduce_only, self.fill_lag_ms, self.feed_fills = fill, fill_reduce_only, fill_lag_ms, \
            feed_fills
        self.orders: dict[str, Any] = {}
        self.sent_ms: dict[str, int] = {}
        self.fills: list[FillReport] = []
        self.pos = D(0)
        self.submits = self.cancels = 0
        self.dms_calls: list[int | None] = []
        self.dms_fail = False
        self.reject_next = False

    def _key(self, o: Any) -> str:
        return str(o.client_order_index) if self.venue is L else "x-" + o.client_order_id

    async def submit_order(self, order: Any) -> None:
        self.submits += 1
        if self.reject_next:
            self.reject_next = False
            raise BusinessRejectError(self.venue, "stub reject")
        self.orders[order.client_order_id] = order
        self.sent_ms[order.client_order_id] = self.clock.now_ms()
        does_fill = self.fill_reduce_only if order.request.reduce_only and order.request.role.value == "EMERGENCY" \
            else self.fill
        if does_fill:
            self.pos += D(order.request.side.sign) * order.request.qty
            self.fills.append(FillReport(self.venue, f"t{len(self.fills)}-{self.venue.value}", self._key(order),
                                         order.request.qty, order.request.price, D("0.01"), "taker",
                                         self.clock.now_ms()))
            object.__setattr__(order, "_stub_filled", True)

    async def cancel_order(self, order: Any) -> None:
        self.cancels += 1

    async def query_order(self, client_order_id: str) -> QueryResult:
        o = self.orders.get(client_order_id)
        if o is None or self.clock.now_ms() - self.sent_ms[client_order_id] < self.fill_lag_ms:
            return QueryResult(found=None, next_nonce=None)
        filled = getattr(o, "_stub_filled", False)
        st = OrderStatus.FILLED if filled else OrderStatus.CANCELED
        return QueryResult(found=VenueOrderState(client_order_id, st, o.request.qty if filled else D(0), (),
                                                 exchange_order_id="x-" + client_order_id))

    async def poll_events(self, now_ms: int) -> list[Any]:
        return []

    async def query_positions(self) -> tuple[VenuePosition, ...]:
        return (VenuePosition(self.venue, self.native, self.pos),)

    async def query_balances(self) -> tuple[Any, ...]:
        return ()

    async def set_dead_man_switch(self, deadline_ms: int | None) -> DeadManAck:
        self.dms_calls.append(deadline_ms)
        if self.dms_fail:
            raise RuntimeError("stub DMS failure")
        return DeadManAck(self.venue, deadline_ms, self.clock.now_ms())

    async def fill_source(self) -> list[FillReport]:
        return list(self.fills) if self.feed_fills else []


def _world() -> World:
    return World(max_staleness_ms=60_000)


def _session(w: World, mode: str, *, stubs: dict[VenueId, StubExec] | None = None, dms: bool = True,
             limits: SessionLimits | None = None, **cfg: Any) -> TestnetLiveSession:
    stubs = stubs if stubs is not None else {A: StubExec(A, w.clock, "BTC-USD"), L: StubExec(L, w.clock, "BTC")}
    lc = DecisionLoopConfig(**{"q_usd": D(20), "hold_ms": 4_000, "every_ms": 6_000, "warmup_ms": 1_000,
                               "basis_min_samples": 1, "pairs": (PAIR_ARCUS_LIGHTER,), **cfg})
    risk = RiskEngine(RiskLimits(max_staleness_ms=60_000, max_single_round_trip_wear_bps=D(10_000),
                                 max_daily_wear_budget_usd=D(1_000)), w.registry)
    mgr = None
    if dms:
        mgr = DeadManSwitchManager(w.clock, dict(stubs), risk,
                                   {A: DmsVenueConfig(A), L: lighter_dms_config(dms_key_slot=4, order_key_slot=4)})
    return TestnetLiveSession(w.clock, w.registry, w.agg, MemoryOmsStore(), mode=mode, adapters=stubs,
                              fill_sources={v: s.fill_source for v, s in stubs.items()}, dms=mgr, risk=risk,
                              evaluator=EvaluatorConfig(execution_modes=(ExecutionMode.DUAL_TAKER,)), loop_cfg=lc,
                              limits=limits or SessionLimits(duration_ms=60_000, reconcile_ms=500,
                                                             terminal_poll_ms=2_000, drain_timeout_ms=5_000))


def _sleeper(w: World, hook: Any = None) -> Any:
    async def sleep(ms: int) -> None:
        w.clock.advance(ms)
        w.tick_arcus()
        w.tick_hl()
        w.tick_lighter()
        if hook is not None:
            hook()
    return sleep


def _run(s: TestnetLiveSession, w: World, stop: asyncio.Event | None = None, hook: Any = None) -> str:
    async def go() -> str:
        ev = stop or asyncio.Event()
        return await s.run(ev, _sleeper(w, hook))
    return asyncio.run(go())


# ------------------------------------------------------------------ limits / guards
def test_limit_checks_refuse_out_of_range_values() -> None:
    assert check_q_usd(20) == D(20) and check_q_usd("50") == Q_USD_MAX
    for bad in (51, "50.01", 0, -1):
        with pytest.raises(LiveConfigError):
            check_q_usd(bad)
    assert check_slippage_bps(50) == D(50) and check_slippage_bps(500) == D(500)
    for bad in (501, -1, True):
        with pytest.raises(LiveConfigError):
            check_slippage_bps(bad)
    with pytest.raises(LiveConfigError):
        SessionLimits(q_usd=D(60))
    with pytest.raises(LiveConfigError):
        SessionLimits(max_cycles=0)


def test_live_requires_the_explicit_flag() -> None:
    assert check_mode_flags(live=False, i_understand=False) == "shadow"
    assert check_mode_flags(live=True, i_understand=True) == "live"
    with pytest.raises(LiveConfigError, match="i-understand-testnet-live"):
        check_mode_flags(live=True, i_understand=False)


def test_guard_refuses_mainnet_hosts_and_chain_304() -> None:
    g = EnvironmentGuard("testnet")
    ok = check_testnet_urls(g, {A: ARCUS_TESTNET_WS, L: LIGHTER_TESTNET_WS})
    assert ok[L].endswith("?readonly=true")
    with pytest.raises(EnvironmentViolation):
        check_testnet_urls(g, {A: "wss://api.arcus.xyz/v1/ws"})
    with pytest.raises(EnvironmentViolation):
        check_testnet_urls(g, {L: "wss://mainnet.zklighter.elliot.ai/stream?readonly=true"})
    with pytest.raises(EnvironmentViolation):
        check_testnet_urls(g, {L: LIGHTER_TESTNET_WS}, lighter_chain_id=304)


def test_registry_with_a_mainnet_lighter_market_id_is_refused() -> None:
    w = _world()
    assert w.registry.listing(L, "BTC").market_id == 1          # conftest uses the mainnet-like id
    with pytest.raises(EnvironmentViolation, match="4096"):
        check_registry_testnet(w.registry, "BTC")


def test_live_mode_needs_adapters_and_dms() -> None:
    w = _world()
    with pytest.raises(LiveConfigError):
        _session(w, "live", dms=False)
    with pytest.raises(LiveConfigError):
        _session(w, "live", stubs={A: StubExec(A, w.clock, "BTC-USD")})


# ------------------------------------------------------------------ shadow
def test_shadow_execution_refuses_without_touching_inner() -> None:
    w = _world()
    inner = StubExec(A, w.clock, "BTC-USD")
    sx = ShadowExecution(A, inner, allow_dms=True)

    class _O:
        client_order_id = "tc1"

    async def go() -> None:
        with pytest.raises(ShadowSubmitRefused):
            await sx.submit_order(_O())  # type: ignore[arg-type]
        with pytest.raises(ShadowSubmitRefused):
            await sx.cancel_order(_O())  # type: ignore[arg-type]
        ack = await sx.set_dead_man_switch(123)              # --arm-dms passes through
        assert ack.deadline_ms == 123
    asyncio.run(go())
    assert inner.submits == 0 and inner.cancels == 0 and inner.dms_calls == [123] and sx.refused == 2


def test_shadow_session_logs_intended_orders_and_submits_nothing() -> None:
    w = _world()
    stubs = {A: StubExec(A, w.clock, "BTC-USD"), L: StubExec(L, w.clock, "BTC")}
    s = _session(w, "shadow", stubs=stubs, dms=False,
                 limits=SessionLimits(duration_ms=15_000, reconcile_ms=500, terminal_poll_ms=2_000))
    assert isinstance(s.gateway, ShadowGateway)
    assert all(isinstance(a, ShadowExecution) for a in s.adapters.values())
    reason = _run(s, w)
    rep = s.report()
    assert reason in ("timeout", "max_cycles")
    assert stubs[A].submits == 0 and stubs[L].submits == 0 and stubs[A].dms_calls == []
    assert rep["venue_orders_submitted"] == 0 and rep["exit_code"] == EXIT_OK
    assert len(rep["intended_orders"]) >= 2
    legs = {(r["venue"], r["side"], r["tif"]) for r in rep["intended_orders"]}
    assert {r[0] for r in legs} == {"arcus", "lighter"} and all(r[2] == TimeInForce.IOC.value for r in legs)
    assert rep["cycles"]["opens"] >= 1 and rep["cycles"]["ABORTED"] >= 1
    assert rep["flatten"]["ok"] is True and rep["flatten"]["attempted"] is False
    assert "shadow" in to_markdown(rep)


def test_shadow_with_arm_dms_renews_and_disarms_without_orders() -> None:
    w = _world()
    stubs = {A: StubExec(A, w.clock, "BTC-USD"), L: StubExec(L, w.clock, "BTC")}
    wrapped = {v: ShadowExecution(v, s, allow_dms=True) for v, s in stubs.items()}
    risk = RiskEngine(RiskLimits(max_staleness_ms=60_000), w.registry)
    mgr = DeadManSwitchManager(w.clock, wrapped, risk,
                               {A: DmsVenueConfig(A), L: lighter_dms_config(dms_key_slot=4, order_key_slot=4)})
    s = TestnetLiveSession(w.clock, w.registry, w.agg, MemoryOmsStore(), mode="shadow", adapters=wrapped, dms=mgr,
                           risk=risk, evaluator=EvaluatorConfig(execution_modes=(ExecutionMode.DUAL_TAKER,)),
                           loop_cfg=DecisionLoopConfig(q_usd=D(20), warmup_ms=1_000, basis_min_samples=1,
                                                       pairs=(PAIR_ARCUS_LIGHTER,)),
                           limits=SessionLimits(duration_ms=50_000, max_cycles=2))
    _run(s, w)
    assert stubs[A].submits == 0 and stubs[L].submits == 0
    a_calls = stubs[A].dms_calls
    assert len(a_calls) >= 3 and a_calls[-1] is None                 # arm + 20 s renewals + disarm
    assert all(d is not None for d in a_calls[:-1]) and a_calls[:-1] == sorted(a_calls[:-1])
    assert stubs[L].dms_calls[0] is not None and stubs[L].dms_calls[-1] is None
    kinds = [e.kind for e in mgr.events]
    assert DmsEventKind.ARMED in kinds and DmsEventKind.RENEWED in kinds and DmsEventKind.DISARMED in kinds


# ------------------------------------------------------------------ live (stub executors)
def test_live_cycles_run_to_max_cycles_and_end_flat() -> None:
    w = _world()
    s = _session(w, "live")
    reason = _run(s, w)
    rep = s.report()
    assert reason == "max_cycles", rep["notes"]
    assert rep["cycles"]["opens"] == 2 and rep["cycles"]["CLOSED"] == 2
    assert rep["venue_orders_submitted"] == 8                         # 2 x (2 open legs + 2 close legs)
    assert rep["flatten"]["ok"] is True and rep["flatten"]["orders"] == []
    assert rep["flatten"]["after"] == {"arcus": "0", "lighter": "0"}
    assert rep["exit_code"] == EXIT_OK and rep["synthesized_fills"] == []
    fees = sum(D(g["fees_usd"]) for g in rep["groups"])
    assert fees == D("0.08")                                          # fill-feed fees reached the OMS
    assert all(o["status"] == "FILLED" for o in s.order_rows())
    a_dms = s.dms.adapters[A].dms_calls                               # type: ignore[union-attr]
    assert a_dms[0] is not None and a_dms[-1] is None


def test_sigint_flattens_open_pair_to_zero() -> None:
    w = _world()
    stop = asyncio.Event()
    s = _session(w, "live", hold_ms=600_000)

    def hook() -> None:
        if any(g.status.value == "OPEN" for g in s.co.groups.values()):
            stop.set()
    reason = _run(s, w, stop, hook)
    rep = s.report()
    assert reason == "signal"
    fl = rep["flatten"]
    assert fl["attempted"] and fl["ok"] and len(fl["orders"]) == 2
    assert fl["before"]["arcus"] != "0" and fl["after"] == {"arcus": "0", "lighter": "0"}
    flat_rows = [o for o in s.order_rows() if o["group_id"] == "shutdown-flatten"]
    assert all(o["reduce_only"] and o["tif"] == "IOC" and o["status"] == "FILLED" for o in flat_rows)
    assert rep["exit_code"] == EXIT_OK and rep["kill_switch"].startswith("shutdown")


def test_flatten_failure_is_loud_and_nonzero() -> None:
    w = _world()
    stop = asyncio.Event()
    stubs = {A: StubExec(A, w.clock, "BTC-USD", fill_reduce_only=False), L: StubExec(L, w.clock, "BTC")}
    s = _session(w, "live", stubs=stubs, hold_ms=600_000)

    def hook() -> None:
        if any(g.status.value == "OPEN" for g in s.co.groups.values()):
            stop.set()
    _run(s, w, stop, hook)
    rep = s.report()
    assert rep["exit_code"] == EXIT_FLATTEN_FAILED and rep["flatten"]["ok"] is False
    assert rep["flatten"]["after"]["arcus"] != "0"
    assert "FLATTEN VERIFICATION FAILED" in to_markdown(rep)


def test_dms_renewal_failures_halt_cancel_and_flatten() -> None:
    w = _world()
    stubs = {A: StubExec(A, w.clock, "BTC-USD"), L: StubExec(L, w.clock, "BTC")}
    s = _session(w, "live", stubs=stubs, hold_ms=600_000)

    def hook() -> None:
        if w.clock.now_ms() - s.start_ms >= 10_000:
            stubs[A].dms_fail = True
    reason = _run(s, w, hook=hook)
    rep = s.report()
    assert reason == "dms_halt" and "arcus" in rep["halted"]
    kinds = [e["kind"] for e in rep["dms_events"]]
    assert kinds.count("RENEW_FAILED") >= 2 and "ALERT_OPENS_BLOCKED" in kinds
    halt_ms = min(e["ts_ms"] for e in rep["dms_events"] if e["kind"] == "ALERT_OPENS_BLOCKED")
    assert not [d for d in rep["decisions"] if d["action"] == "open" and d["now_ms"] >= halt_ms]
    assert rep["flatten"]["ok"] is True and rep["exit_code"] == EXIT_HALTED
    assert w.clock.now_ms() - s.start_ms < 40_000                     # halted at ~25 s, not at the 60 s timeout


def test_dms_arm_failure_blocks_all_trading() -> None:
    w = _world()
    stubs = {A: StubExec(A, w.clock, "BTC-USD"), L: StubExec(L, w.clock, "BTC")}
    stubs[L].dms_fail = True
    s = _session(w, "live", stubs=stubs)
    reason = _run(s, w)
    assert reason == "dms_halt" and stubs[A].submits == 0 and stubs[L].submits == 0
    assert s.exit_code == EXIT_HALTED


def test_lagging_fill_feed_falls_back_to_flagged_synthetic_fill() -> None:
    w = _world()
    stubs = {A: StubExec(A, w.clock, "BTC-USD"), L: StubExec(L, w.clock, "BTC", feed_fills=False)}
    s = _session(w, "live", stubs=stubs)
    _run(s, w)
    rep = s.report()
    assert rep["synthesized_fills"] and all(r["venue"] == "lighter" and r["fee_usd"] == "0"
                                            for r in rep["synthesized_fills"])
    assert rep["flatten"]["ok"] is True
    assert any(o["synthesized_fill"] for o in s.order_rows())


def test_business_reject_becomes_oms_reject_and_group_aborts() -> None:
    w = _world()
    stubs = {A: StubExec(A, w.clock, "BTC-USD"), L: StubExec(L, w.clock, "BTC")}
    stubs[A].reject_next = True
    s = _session(w, "live", stubs=stubs, limits=SessionLimits(duration_ms=60_000, max_cycles=1, reconcile_ms=500,
                                                             terminal_poll_ms=2_000, drain_timeout_ms=5_000))
    _run(s, w)
    rows = {o["venue"]: o for o in s.order_rows() if o["role"] == "PRIMARY"}
    assert rows["arcus"]["status"] == "REJECTED"
    assert s.report()["flatten"]["ok"] is True                         # lighter leg flattened by the coordinator


def test_live_gateway_query_hides_terminal_until_fills_are_applied() -> None:
    w = _world()
    gw = LiveGateway(w.clock, {})
    vs = VenueOrderState("c1", OrderStatus.CANCELED, D("0.001"), ())
    gw.remember("c1", QueryResult(found=vs), covered=False)
    assert gw.query(A, "c1").found.status is OrderStatus.ACKED      # type: ignore[union-attr]
    gw.remember("c1", QueryResult(found=vs), covered=True)
    assert gw.query(A, "c1").found.status is OrderStatus.CANCELED   # type: ignore[union-attr]
    assert NOT_FOUND_GRACE_MS > 20_000
