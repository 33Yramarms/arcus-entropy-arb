"""Shared Sprint 4B harness: World (3 healthy venues, FakeClock) + RiskEngine + OMS + PaperExchange + coordinator."""
from __future__ import annotations

from decimal import Decimal
from types import MappingProxyType

from conftest import A, H, L, World
from trader_core.coordinator import CoordinatorConfig, PairCoordinator
from trader_core.evaluator import BasisStats, EvaluatorConfig, evaluate_all
from trader_core.models import ALL_PAIRS, ExecutionMode, Opportunity, Pair, VenueId
from trader_core.oms import MemoryOmsStore, OmsConfig, OrderManager
from trader_core.paper_exchange import PaperExchange
from trader_core.risk import RiskEngine, RiskLimits

D = Decimal


class Rig:
    def __init__(self, lighter_tier: str = "standard", store=None, limits: RiskLimits | None = None,  # noqa: ANN001
                 cfg: CoordinatorConfig | None = None, world: World | None = None,
                 exchange: PaperExchange | None = None) -> None:
        self.w = world or World(lighter_tier=lighter_tier)
        self.store = store if store is not None else MemoryOmsStore()
        self.ex = exchange or PaperExchange(self.w.clock, self.w.registry, self.book)
        self.risk = RiskEngine(limits or RiskLimits(), self.w.registry)
        self.oms = OrderManager(self.store, self.w.clock, self.ex, OmsConfig())
        self.co = PairCoordinator(self.oms, self.risk, self.w.registry, self.w.clock, self.w.agg.state,
                                  cfg or CoordinatorConfig())
        self._last_tick = self.w.clock.now_ms()

    def book(self, venue: VenueId, symbol: str):  # noqa: ANN201
        return self.w.agg.state().book(venue, symbol)

    def tick_feeds(self, skip: set[VenueId] | None = None) -> None:
        skip = skip or set()
        if A not in skip:
            self.w.tick_arcus()
        if H not in skip:
            self.w.tick_hl()
        if L not in skip:
            self.w.tick_lighter()

    def run(self, ms: int, step: int = 1, skip: set[VenueId] | None = None) -> None:
        """Advance ``ms`` of FakeClock time event by event (no sleep), keeping feeds proven every 500 ms."""
        end = self.w.clock.now_ms() + ms
        while True:
            now = self.w.clock.now_ms()
            nxt = self.ex.next_event_ms()
            t = min(x for x in (end, nxt if nxt is not None and nxt > now else end, now + step) if x is not None)
            t = min(max(t, now), end)
            self.w.clock.set(t)
            if t - self._last_tick >= 500:
                self.tick_feeds(skip)
                self._last_tick = t
            self.co.step()
            if t >= end:
                break

    def opp(self, symbol: str, pair: Pair, buy: VenueId, mode: ExecutionMode = ExecutionMode.DUAL_TAKER,
            q: str = "500", ev: EvaluatorConfig | None = None) -> Opportunity:
        basis = {(s, p): BasisStats(D(0), D(0), 50) for s in ("BTC", "NVDA") for p in ALL_PAIRS}
        cfg = ev or EvaluatorConfig(execution_modes=tuple(ExecutionMode))
        res = evaluate_all(self.w.agg.state(), self.w.registry, [D(q)], MappingProxyType(basis), cfg)
        for o in res.opportunities:
            if o.canonical_symbol == symbol and o.pair == pair and o.buy_venue is buy and o.execution_mode is mode:
                return o
        raise LookupError((symbol, pair, buy, mode))


__all__ = ["A", "H", "L", "Rig"]
