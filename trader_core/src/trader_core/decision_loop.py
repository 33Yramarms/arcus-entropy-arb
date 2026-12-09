"""Shared decision / risk / coordinator cadence (Sprint 5B) — PURE, no network, no file I/O.

``run_live_paper.py``, ``run_paper_replay.py`` and ``scripts/run_testnet_smoke.py`` all drive
:class:`DecisionLoop` so evaluate / hold / open / close / peak-exposure / oracle updates stay in one place.
Regression tests replay recorded fixtures through the loop and assert a stable :class:`DecisionEvent` log.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from trader_core.aggregator import MultiVenueAggregator
from trader_core.clock import Clock
from trader_core.coordinator import ACTIVE, CoordinatorConfig, GroupStatus, PairCoordinator
from trader_core.dec import ZERO
from trader_core.evaluator import BasisTracker, EvaluatorConfig, evaluate_all
from trader_core.models import Opportunity, OpportunityStatus, Pair, VenueId
from trader_core.oms import OrderManager
from trader_core.registry import InstrumentRegistry
from trader_core.replay import ReplayMetrics
from trader_core.risk import RiskEngine


@dataclass(frozen=True)
class DecisionLoopConfig:
    policy: str = "low-wear"                  # "low-wear" | "arbitrage"
    q_usd: Decimal = Decimal(500)
    hold_ms: int = 20_000
    every_ms: int = 30_000                    # low-wear open cadence
    decide_ms: int = 1_000
    warmup_ms: int = 5_000
    min_net_bps: Decimal = ZERO               # arbitrage policy threshold (risk-adjusted net bps)
    basis_window_ms: int = 3_600_000
    basis_min_samples: int = 10
    pairs: tuple[Pair, ...] | None = None     # None = every pair of the registry
    close_mode: str = "dual_taker"            # forwarded to CoordinatorConfig when the caller does not pass one
    take_profit_bps: Decimal | None = None    # early close when live unrealized close bps >= threshold
    open_confirm_ticks: int = 1               # consecutive qualifying ticks in same direction before opening

    def __post_init__(self) -> None:
        if self.policy not in ("low-wear", "arbitrage"):
            raise ValueError("policy must be 'low-wear' or 'arbitrage'")
        if self.close_mode not in ("dual_taker", "maker_first"):
            raise ValueError("close_mode must be 'dual_taker' or 'maker_first'")
        if not isinstance(self.q_usd, Decimal) or self.q_usd <= ZERO:
            raise ValueError("q_usd must be a positive Decimal")


@dataclass(frozen=True)
class DecisionEvent:
    """One evaluate-tick outcome, recorded for DecisionLoop regression tests."""
    now_ms: int
    action: str                               # "evaluate" | "open" | "reject" | "close"
    group_id: str | None = None
    symbol: str | None = None
    pair: str | None = None
    mode: str | None = None
    approved: bool | None = None
    reject_codes: tuple[str, ...] = ()
    net_bps: str | None = None
    wear_bps: str | None = None


class DecisionLoop:
    """Evaluate-on-cadence, open the best candidate, close after hold_ms. Mutates coordinator / metrics."""

    def __init__(self, clock: Clock, registry: InstrumentRegistry, agg: MultiVenueAggregator, *,
                 ev_cfg: EvaluatorConfig, risk: RiskEngine, oms: OrderManager, co: PairCoordinator,
                 cfg: DecisionLoopConfig, metrics: ReplayMetrics) -> None:
        self.clock, self.registry, self.agg = clock, registry, agg
        self.ev_cfg, self.risk, self.oms, self.co, self.cfg, self.m = ev_cfg, risk, oms, co, cfg, metrics
        self.risk.policy = cfg.policy
        self.basis = BasisTracker(window_ms=cfg.basis_window_ms, min_samples=cfg.basis_min_samples)
        self.start_ms = clock.now_ms()
        self.next_decision_ms = self.start_ms + cfg.warmup_ms
        self.last_open_ms = -10 ** 18
        self.opened_at: dict[str, int] = {}
        self.draining = False
        self.events: list[DecisionEvent] = []

    def pair_allowed(self, pair: Pair) -> bool:
        return self.cfg.pairs is None or pair in self.cfg.pairs

    def update_peak_exposure(self) -> None:
        st = self.agg.state()
        marks = self.co.marks(st)
        expo = ZERO
        for s in self.oms.positions.symbols():
            ms = [marks[(v, s)] for v in VenueId if (v, s) in marks]
            if ms:
                expo += abs(self.oms.positions.net_base(s) * (sum(ms) / len(ms)))
        self.m.peak_net_exposure_usd = max(self.m.peak_net_exposure_usd, expo)

    def _update_oracles(self, now: int) -> None:
        st = self.agg.state()
        for s in self.registry.symbols():
            prices = {v: st.oracle[(v, s)] for v in VenueId if (v, s) in st.oracle}
            if len(prices) >= 2:
                self.registry.update_oracle_prices(s, prices, now)

    def pick_candidate(self, now: int) -> Opportunity | None:
        st = self.agg.state()
        res = evaluate_all(st, self.registry, [self.cfg.q_usd], self.basis.snapshot(now), self.ev_cfg)
        self.basis.observe(st, self.registry, self.cfg.q_usd)
        busy = {g.symbol for g in self.co.groups.values() if g.status in ACTIVE or g.status is GroupStatus.OPEN}
        if self.cfg.policy == "arbitrage":
            for o in res.arbitrage:
                if o.status is OpportunityStatus.OK and self.pair_allowed(o.pair) \
                        and (o.risk_adjusted_net_bps or ZERO) > self.cfg.min_net_bps \
                        and o.canonical_symbol not in busy:
                    return o
            return None
        if now - self.last_open_ms < self.cfg.every_ms:
            return None
        for o in res.low_wear_hedge:
            if o.status in (OpportunityStatus.OK, OpportunityStatus.BASIS_WARMUP) and o.net_bps is not None \
                    and self.pair_allowed(o.pair) and o.canonical_symbol not in busy:
                return o
        return None

    def maybe_decide(self, *, horizon_ms: int | None = None) -> None:
        """If on cadence and not draining (and, for replay, still inside the feed horizon), evaluate / close / open."""
        now = self.clock.now_ms()
        if self.draining or now < self.next_decision_ms:
            return
        if horizon_ms is not None and now >= horizon_ms:
            return
        self.next_decision_ms = now + self.cfg.decide_ms
        self._update_oracles(now)
        self.m.decisions += 1
        self.events.append(DecisionEvent(now, "evaluate"))
        for gid, t0 in list(self.opened_at.items()):
            g = self.co.groups[gid]
            if g.status is not GroupStatus.OPEN:
                if g.status not in ACTIVE:
                    self.opened_at.pop(gid, None)
                continue
            tp = self.cfg.take_profit_bps
            mtm = None if tp is None else self.co.unrealized_close_bps(gid, self.agg.state())
            hard_due = now - t0 >= self.cfg.hold_ms
            if hard_due or (mtm is not None and mtm >= tp):
                self.co.close(gid, soft=not hard_due)
                if hard_due:
                    self.opened_at.pop(gid, None)
                self.events.append(DecisionEvent(now, "close", group_id=gid,
                                                 net_bps=None if mtm is None else str(mtm)))
        cand = self.pick_candidate(now)
        if cand is None:
            return
        r = self.co.open(cand)
        self.last_open_ms = now
        ev = DecisionEvent(
            now, "open" if r.approved else "reject",
            group_id=r.group_id if r.approved else None,
            symbol=cand.canonical_symbol,
            pair=cand.pair.label,
            mode=cand.execution_mode.value if cand.execution_mode is not None else None,
            approved=r.approved,
            reject_codes=tuple(r.decision.reject_reasons) if not r.approved else (),
            net_bps=str(cand.net_bps) if cand.net_bps is not None else None,
            wear_bps=str(cand.round_trip_wear_bps) if cand.round_trip_wear_bps is not None else None,
        )
        self.events.append(ev)
        if r.approved:
            self.m.intents_approved += 1
            self.m.theoretical_open_spread_bps_sum += cand.open_spread_bps or ZERO
            self.m.theoretical_net_bps_sum += cand.net_bps or ZERO
            self.m.theoretical_wear_bps_sum += cand.round_trip_wear_bps or ZERO
            if r.group_id is not None:
                self.opened_at[r.group_id] = now
        else:
            self.m.intents_rejected += 1
            for c in r.decision.reject_reasons:
                self.m.reject_codes[c] = self.m.reject_codes.get(c, 0) + 1

    def step(self, *, horizon_ms: int | None = None) -> None:
        self.co.step()
        self.update_peak_exposure()
        self.maybe_decide(horizon_ms=horizon_ms)

    def begin_drain(self) -> None:
        self.draining = True
        for gid in list(self.opened_at):
            if self.co.groups[gid].status is GroupStatus.OPEN:
                self.co.close(gid)
        for g in self.co.groups.values():
            if g.status is GroupStatus.OPEN:
                self.co.close(g.group_id)

    def drained(self) -> bool:
        return not any(g.status in ACTIVE for g in self.co.groups.values()) and not self.oms.open_orders()


def default_coordinator_config(cfg: DecisionLoopConfig) -> CoordinatorConfig:
    return CoordinatorConfig(close_mode=cfg.close_mode)


__all__ = ["DecisionEvent", "DecisionLoop", "DecisionLoopConfig", "default_coordinator_config"]
