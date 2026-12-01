"""Sprint 5A (4): DeadManSwitchManager with an injectable clock and MOCK venues (no network, no keys)."""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from conftest import A, H, L, T0, World
from trader_core.clock import FakeClock
from trader_core.dead_man_switch import (DMS_REFRESH_MS, DMS_WINDOW_MS, DeadManSwitchManager, DmsConfigError,
                                         DmsEventKind, DmsVenueConfig, lighter_dms_config)
from trader_core.exec_base import DeadManAck, ExecutionAdapter, QueryResult, RetryableNetworkError
from trader_core.models import PAIR_ARCUS_HL, PAIR_HL_LIGHTER, TradeIntent, VenueId
from trader_core.risk import PortfolioState, RejectCode, RiskEngine, RiskLimits

D = Decimal


class MockVenue:
    """Venue-side model of the switch: resting orders are cancelled once ``now > deadline`` (checked by ``advance``).
    ``fail`` = number of upcoming arm calls that raise."""

    environment = "testnet"

    def __init__(self, venue: VenueId, clock: FakeClock) -> None:
        self.venue, self.clock = venue, clock
        self.deadline: int | None = None
        self.resting = {"c-1", "c-2"}
        self.cancelled_at: int | None = None
        self.fail = 0
        self.calls: list[int | None] = []

    def venue_time_passes(self) -> None:
        if self.deadline is not None and self.clock.now_ms() >= self.deadline and self.resting:
            self.resting.clear()
            self.cancelled_at = self.clock.now_ms()

    async def set_dead_man_switch(self, deadline_ms: int | None) -> DeadManAck:
        self.calls.append(deadline_ms)
        if self.fail:
            self.fail -= 1
            raise RetryableNetworkError(self.venue, "timeout")
        if deadline_ms is not None and deadline_ms < self.clock.now_ms() + 5_000:
            raise ValueError("lead < 5 s")
        self.deadline = deadline_ms
        return DeadManAck(self.venue, deadline_ms, self.clock.now_ms())

    async def submit_order(self, order) -> None: ...  # noqa: ANN001

    async def cancel_order(self, order) -> None: ...  # noqa: ANN001

    async def query_order(self, client_order_id: str) -> QueryResult:
        return QueryResult(None)

    async def poll_events(self, now_ms: int) -> list:
        return []

    async def query_positions(self) -> tuple:
        return ()

    async def query_balances(self) -> tuple:
        return ()


class Rig:
    def __init__(self, venues=(A, H, L)) -> None:  # noqa: ANN001
        self.w = World(max_staleness_ms=10 ** 9)
        self.clock = self.w.clock
        self.risk = RiskEngine(RiskLimits(), self.w.registry)
        self.venues = {v: MockVenue(v, self.clock) for v in venues}
        cfg = {v: lighter_dms_config(dms_key_slot=3, order_key_slot=2) if v is L else DmsVenueConfig(v)
               for v in venues}
        self.m = DeadManSwitchManager(self.clock, self.venues, self.risk, cfg)

    def advance(self, ms: int) -> None:
        """Advance time keeping the (unrelated) market-data feeds alive, so only the DMS state varies."""
        for _ in range(ms // 1_000):
            self.clock.advance(1_000)
            self.w.tick_arcus()
            self.w.tick_hl()
            self.w.tick_lighter()

    def run(self, ms: int, step: int = 1_000, alive: bool = True) -> None:
        end = self.clock.now_ms() + ms
        while self.clock.now_ms() < end:
            if alive:
                asyncio.run(self.m.tick())
            self.advance(step)
            for v in self.venues.values():
                v.venue_time_passes()

    def kinds(self, venue: VenueId) -> list[DmsEventKind]:
        return [e.kind for e in self.m.events if e.venue is venue]


def _open(buy: VenueId = A, sell: VenueId = H) -> TradeIntent:
    pair = PAIR_ARCUS_HL if {buy, sell} == {A, H} else PAIR_HL_LIGHTER
    return TradeIntent("i-dms", "BTC", pair, buy, sell, D(500), D(500), D(2), D(1), T0)


def test_mock_venue_conforms_to_protocol() -> None:
    assert isinstance(MockVenue(A, FakeClock(0)), ExecutionAdapter)


def test_defaults_match_the_brief() -> None:
    assert DMS_REFRESH_MS == 20_000 and DMS_WINDOW_MS == 60_000


def test_normal_renewal_cadence_and_strictly_later_deadlines() -> None:
    r = Rig()
    r.run(61_000)
    for v in (A, H):
        mv = r.venues[v]
        assert mv.calls == [T0 + 60_000, T0 + 80_000, T0 + 100_000, T0 + 120_000], (v, mv.calls)
        assert r.kinds(v) == [DmsEventKind.ARMED] + [DmsEventKind.RENEWED] * 3
        assert mv.resting == {"c-1", "c-2"} and mv.cancelled_at is None
    # Lighter legal window is 360 s / 120 s refresh (5 min official minimum) — not yet renewed at +61 s
    assert r.venues[L].calls == [T0 + 360_000] and r.kinds(L) == [DmsEventKind.ARMED]
    assert r.m.deadline(A) == T0 + 120_000 and r.m.deadline(L) == T0 + 360_000
    assert r.risk.blocked_venues == {}
    assert r.m.next_due_ms() == T0 + 80_000


def test_two_consecutive_failures_block_opens_but_not_risk_reducing() -> None:
    r = Rig()
    asyncio.run(r.m.tick())                               # armed at T0 (Lighter window 360 s)
    r.venues[L].fail = 2
    r.advance(120_000)
    asyncio.run(r.m.tick())                               # failure 1 -> retry in 30 s, not blocked yet
    assert r.risk.venue_block_reason(L) is None and r.m.state(L).consecutive_failures == 1
    r.advance(30_000)
    ev = asyncio.run(r.m.tick())                          # failure 2 -> block + ALERT
    assert [e.kind for e in ev if e.venue is L] == [DmsEventKind.RENEW_FAILED, DmsEventKind.ALERT_OPENS_BLOCKED]
    alert = ev[-1]
    assert alert.level == "ALERT" and alert.venue is L and "2x" in alert.detail
    assert r.clock.now_ms() < r.m.deadline(L)             # blocked BEFORE the venue-side deadline expires
    st = r.w.agg.state()
    d = r.risk.evaluate(_open(H, L), st, PortfolioState())
    assert not d.approved and d.reject_reasons == (RejectCode.VENUE_OPENS_BLOCKED.value,)
    assert r.risk.evaluate(_open(A, H), st, PortfolioState()).approved           # other venues unaffected
    rr = r.risk.evaluate_risk_reducing("hedge-1", venue=L, symbol="BTC", exposure_before=D("0.01"),
                                       delta=D("-0.01"), aggregator_state=st)
    assert rr.approved                                                           # hedge / flatten still allowed


def test_single_failure_does_not_block() -> None:
    r = Rig()
    asyncio.run(r.m.tick())
    r.venues[A].fail = 1
    r.run(60_000)
    assert r.risk.blocked_venues == {} and DmsEventKind.ALERT_OPENS_BLOCKED not in r.kinds(A)
    assert r.venues[A].resting                                                   # never lapsed


def test_recovery_unblocks() -> None:
    r = Rig()
    asyncio.run(r.m.tick())
    r.venues[H].fail = 3
    r.run(40_000)
    assert DmsEventKind.RECOVERED in r.kinds(H) and r.risk.venue_block_reason(H) is None
    i = r.kinds(H).index(DmsEventKind.ALERT_OPENS_BLOCKED)
    assert r.kinds(H)[i:i + 4] == [DmsEventKind.ALERT_OPENS_BLOCKED, DmsEventKind.RENEW_FAILED,
                                   DmsEventKind.RENEWED, DmsEventKind.RECOVERED]
    assert r.risk.evaluate(_open(A, H), r.w.agg.state(), PortfolioState()).approved
    assert r.m.state(H).consecutive_failures == 0 and r.venues[H].resting


def test_block_keeps_first_reason_and_counts_failures() -> None:
    r = Rig((A,))
    asyncio.run(r.m.tick())
    r.venues[A].fail = 5
    r.run(50_000)
    assert r.kinds(A).count(DmsEventKind.ALERT_OPENS_BLOCKED) == 1 and r.m.state(A).failures == 5


def test_process_stop_venue_auto_cancels_after_60s_not_before() -> None:
    r = Rig()
    r.run(30_000)                                         # A/H: armed T0, renewed T0+20 s -> deadline T0+80 s
    assert r.m.deadline(A) == T0 + 80_000 and r.m.deadline(H) == T0 + 80_000
    assert r.m.deadline(L) == T0 + 360_000                 # Lighter not yet refreshed
    stop = r.clock.now_ms()                               # process dies at T0+30 s (no tick, no disarm)
    r.run(49_000, alive=False)
    assert all(r.venues[v].resting for v in (A, H, L))    # T0+79 s: A/H still resting; Lighter far from 360 s
    r.run(1_000, alive=False)
    for v in (A, H):
        mv = r.venues[v]
        assert not mv.resting and mv.cancelled_at == T0 + 80_000
        assert mv.cancelled_at - stop <= DMS_WINDOW_MS    # within 60 s of the last heartbeat window
    assert r.venues[L].resting                            # Lighter deadline still in the future


def test_clean_disarm_sends_none() -> None:
    r = Rig()
    asyncio.run(r.m.tick())
    r.venues[A].fail = 1
    asyncio.run(r.m.disarm_all())
    assert r.venues[H].calls[-1] is None and r.m.deadline(H) is None
    assert DmsEventKind.DISARM_FAILED in r.kinds(A) and r.m.deadline(A) is not None
    r.run(120_000, alive=False)
    assert r.venues[H].resting and not r.venues[A].resting   # disarmed venue keeps orders; failed disarm expires


def test_deadline_always_strictly_increases() -> None:
    r = Rig((A,))
    asyncio.run(r.m.renew(A))
    asyncio.run(r.m.renew(A))                             # same ms: must still be later
    assert r.venues[A].calls == [T0 + 60_000, T0 + 60_001]


# ------------------------------------------------------------------ config validation
def test_lighter_allows_shared_or_distinct_dms_key_slot() -> None:
    legal = dict(window_ms=360_000, refresh_ms=120_000, retry_ms=30_000)
    with pytest.raises(DmsConfigError, match="dms_key_slot"):
        DmsVenueConfig(L, **legal)                         # missing dms_key_slot
    shared = DmsVenueConfig(L, dms_key_slot=4, order_key_slot=4, **legal)
    assert shared.dms_key_slot == shared.order_key_slot == 4
    assert lighter_dms_config(dms_key_slot=4, order_key_slot=4).dms_key_slot == 4
    assert lighter_dms_config(dms_key_slot=4, order_key_slot=2).dms_key_slot == 4
    with pytest.raises(DmsConfigError):
        lighter_dms_config(dms_key_slot=-1, order_key_slot=2)
    with pytest.raises(DmsConfigError, match="outside"):
        DmsVenueConfig(L, dms_key_slot=4, order_key_slot=2)   # default 60 s window is below the 5 min official min


@pytest.mark.parametrize("kw", [{"refresh_ms": 60_000}, {"refresh_ms": 30_000}, {"retry_ms": 25_000},
                                {"window_ms": 400_000, "refresh_ms": 20_000}, {"refresh_ms": 0},
                                {"window_ms": 4_000, "refresh_ms": 1_000, "retry_ms": 500}])
def test_bad_timing_refused(kw: dict) -> None:
    with pytest.raises(DmsConfigError):
        DmsVenueConfig(A, **kw)


def test_manager_requires_config_per_adapter() -> None:
    clock = FakeClock(T0)
    w = World()
    with pytest.raises(DmsConfigError):
        DeadManSwitchManager(clock, {A: MockVenue(A, clock)}, RiskEngine(RiskLimits(), w.registry), {})
    with pytest.raises(DmsConfigError):
        DeadManSwitchManager(clock, {A: MockVenue(A, clock)}, RiskEngine(RiskLimits(), w.registry),
                             {A: DmsVenueConfig(H)})
